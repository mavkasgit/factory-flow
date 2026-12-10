#!/usr/bin/env python
"""Восстановить каталог KTM из docs/catalog/ktm-profile-register.json.

Реестр профилей — логический дамп каталога: артикулы со всеми полями,
длины (включая raw_length_mm и is_primary), размеры, флаги обработки,
пары с ручными нормами и пути фото. Скрипт разворачивает его обратно в
таблицы каталога:

  products, product_lengths, product_dimensions, product_processing_flags,
  product_pairs, product_compositions.

**Границы.** Скрипт восстанавливает только каталог. Планы, задания, остатки,
маршруты, импорт-историю, пользователей и прочие доменные данные он не
трогает: их в реестре нет, и `TRUNCATE` касается только перечисленных таблиц
каталога.

Проверка верности — отпечаток БД из реестра (`db_fingerprint`): скрипт
пересчитывает его ровно тем же запросом и тем же каноническим JSON, что и
`scripts/build-profile-register.py`. Совпал — каталог восстановлен
байт-в-байт. Round-trip доказывает
`backend/tests/test_restore_catalog_from_register.py`.

Использование (из корня репозитория):
  python scripts/restore-catalog-from-register.py --dry-run
  python scripts/restore-catalog-from-register.py --apply --env .env.dev
  python scripts/restore-catalog-from-register.py --emit-sql catalog-restore.sql

`--emit-sql` пишет один SQL-файл; его можно применить в контейнере:
  docker exec -i ktm2000-postgres-prod psql -U ktm2000_user -d ktm2000_prod \
      -v ON_ERROR_STOP=1 -f - < catalog-restore.sql

SQL-файл — временный артефакт применения, а не часть репозитория: в git
хранится сам реестр, из которого SQL всегда можно собрать заново.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTER = ROOT / "docs" / "catalog" / "ktm-profile-register.json"
META = ROOT / "docs" / "catalog" / "ktm-profile-register.meta.json"

NULLABLE_TEXT = (
    "code",
    "profile_type",
    "alloy",
    "color",
    "anod_type",
    "photo_full",
    "photo_thumb",
    "source",
    "notes",
)

PRODUCT_SQL = """
select coalesce(json_agg(row_to_json(t) order by t.id), '[]'::json)
from (
  select
    p.id, p.sku, p.code, p.name, p.type::text as type, p.unit,
    p.is_active, p.is_catalog_item, p.profile_type, p.alloy, p.color,
    p.anod_type, p.dimension_state::text as dimension_state,
    p.aliases, p.attributes, p.photo_full, p.photo_thumb, p.source, p.notes,
    coalesce((
      select json_agg(json_build_object(
        'length_mm', l.length_mm,
        'raw_length_mm', l.raw_length_mm,
        'is_primary', l.is_primary
      ) order by l.length_mm)
      from product_lengths l where l.product_id = p.id
    ), '[]'::json) as lengths,
    coalesce((
      select json_agg(json_build_object(
        'dimension_type_id', pd.dimension_type_id,
        'is_required', pd.is_required,
        'default_value', pd.default_value
      ) order by pd.dimension_type_id)
      from product_dimensions pd where pd.product_id = p.id
    ), '[]'::json) as dimensions,
    coalesce((
      select json_agg(json_build_object('code', f.code, 'name', f.name) order by f.code)
      from product_processing_flags ppf
      join processing_flags f on f.id = ppf.flag_id
      where ppf.product_id = p.id
    ), '[]'::json) as processing_flags,
    coalesce((
      select json_agg(json_build_object(
        'sku', cp.sku, 'name', cp.name,
        'quantity', pc.quantity, 'unit', pc.unit
      ) order by cp.sku)
      from product_compositions pc
      join products cp on cp.id = pc.component_product_id
      where pc.product_id = p.id
    ), '[]'::json) as composition
  from products p
) t;
"""


def fingerprint(rows) -> str:
    canonical = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def raw_row(product: dict, adds: set[str]) -> dict:
    """Сырая строка products, как её отдаёт SQL реестра.

    В JSON реестра nullable-текст нормализован в "", а алиасы — «эффективные»
    (с учётом meta.alias_overrides). Для восстановления обращаем это вспять:
    "" -> NULL, добавленные оверрайдом алиасы вычитаем.
    """
    rec = {
        "id": product["id"],
        "sku": product["sku"],
        "code": product["code"],
        "name": product["name"],
        "type": product["type"],
        "unit": product["unit"],
        "is_active": product["is_active"],
        "is_catalog_item": product["is_catalog_item"],
        "profile_type": product["profile_type_db"],
        "alloy": product["alloy"],
        "color": product["color"],
        "anod_type": product["anod_type"],
        "dimension_state": product["dimension_state"],
        "aliases": [a for a in product["aliases"] if a not in adds],
        "attributes": product["attributes_json"],
        "photo_full": product["photo_full"],
        "photo_thumb": product["photo_thumb"],
        "source": product["source"],
        "notes": product["notes"],
        "lengths": product["lengths"],
        "dimensions": product["dimensions"],
        "processing_flags": product["processing_flags"],
        "composition": product["composition"],
    }
    for key in NULLABLE_TEXT:
        if rec[key] == "":
            rec[key] = None
    return rec


def parse_pair_quantity(note: str) -> dict:
    """`... N={'2700': {'manual': 30}}` -> {2700: {'manual': 30}}."""
    marker = "N="
    if marker not in note:
        return {}
    try:
        value = ast.literal_eval(note.split(marker, 1)[1].strip())
    except (ValueError, SyntaxError):
        return {}
    return dict(value) if isinstance(value, dict) else {}


def build_plan(register_path: Path, meta_path: Path) -> dict:
    doc = json.loads(register_path.read_text(encoding="utf-8"))
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    overrides = meta.get("alias_overrides") or {}
    rows = [raw_row(p, set((overrides.get(p["sku"]) or {}).get("add") or [])) for p in doc["products"]]

    lengths = [(r["id"], length) for r in rows for length in r["lengths"]]
    dimensions = [(r["id"], dimension) for r in rows for dimension in r["dimensions"]]
    flags: dict[str, str] = {}
    flag_links = []
    for r in rows:
        for f in r["processing_flags"]:
            flags[f["code"]] = f["name"]
            flag_links.append((r["id"], f["code"]))

    pairs: dict[tuple[str, str], dict] = {}
    by_sku = {r["sku"]: r["id"] for r in rows}
    for rel in doc.get("relations") or []:
        if rel.get("relation") != "pair_with":
            continue
        a, b = rel["from_sku"], rel["to_sku"]
        if a not in by_sku or b not in by_sku:
            continue
        key = tuple(sorted((a, b)))
        pairs[key] = parse_pair_quantity(rel.get("note") or "")

    compositions = [(r["id"], c) for r in rows for c in r["composition"]]

    return {
        "rows": rows,
        "lengths": lengths,
        "dimensions": dimensions,
        "flags": flags,
        "flag_links": sorted(set(flag_links)),
        "pairs": [
            (min(by_sku[a], by_sku[b]), max(by_sku[a], by_sku[b]), qty)
            for (a, b), qty in pairs.items()
        ],
        "compositions": compositions,
        "expected_fingerprint": doc.get("db_fingerprint"),
    }


def sql_literal(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    text = str(value).replace("'", "''")
    return f"'{text}'"


def sql_json(value) -> str:
    return sql_literal(json.dumps(value, ensure_ascii=False)) + "::jsonb"


def emit_sql(plan: dict) -> str:
    out = ["SET client_encoding = 'UTF8';", "BEGIN;"]
    out.append("TRUNCATE product_compositions, product_processing_flags, product_dimensions,"
               " product_lengths, product_pairs, products RESTART IDENTITY CASCADE;")

    for r in plan["rows"]:
        aliases = "ARRAY[" + ", ".join(sql_literal(a) for a in r["aliases"]) + "]::varchar[]"
        out.append(
            "INSERT INTO products (id, sku, code, name, type, unit, is_active, notes, profile_type,"
            " alloy, color, anod_type, photo_thumb, photo_full, source, is_catalog_item,"
            " dimension_state, attributes, aliases)"
            " OVERRIDING SYSTEM VALUE VALUES ("
            + ", ".join(
                [
                    str(r["id"]),
                    sql_literal(r["sku"]),
                    sql_literal(r["code"]),
                    sql_literal(r["name"]),
                    sql_literal(r["type"]) + "::product_type",
                    sql_literal(r["unit"]),
                    sql_literal(r["is_active"]),
                    sql_literal(r["notes"]),
                    sql_literal(r["profile_type"]),
                    sql_literal(r["alloy"]),
                    sql_literal(r["color"]),
                    sql_literal(r["anod_type"]),
                    sql_literal(r["photo_thumb"]),
                    sql_literal(r["photo_full"]),
                    sql_literal(r["source"]),
                    sql_literal(r["is_catalog_item"]),
                    sql_literal(r["dimension_state"]) + "::product_dimension_state",
                    sql_json(r["attributes"]),
                    aliases,
                ]
            )
            + ");"
        )

    for product_id, entry in plan["lengths"]:
        out.append(
            "INSERT INTO product_lengths (product_id, length_mm, raw_length_mm, is_primary) VALUES ("
            f"{product_id}, {sql_literal(entry['length_mm'])}, {sql_literal(entry['raw_length_mm'])},"
            f" {sql_literal(bool(entry['is_primary']))});"
        )

    for product_id, entry in plan["dimensions"]:
        out.append(
            "INSERT INTO product_dimensions (product_id, dimension_type_id, is_required, default_value)"
            f" VALUES ({product_id}, {entry['dimension_type_id']},"
            f" {sql_literal(bool(entry['is_required']))}, {sql_literal(entry['default_value'])});"
        )

    if plan["flags"]:
        values = ", ".join(
            f"({sql_literal(code)}, {sql_literal(name)})" for code, name in sorted(plan["flags"].items())
        )
        out.append(
            "INSERT INTO processing_flags (code, name) VALUES " + values +
            " ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name;"
        )

    for product_id, code in plan["flag_links"]:
        out.append(
            "INSERT INTO product_processing_flags (product_id, flag_id)"
            f" SELECT {product_id}, id FROM processing_flags WHERE code = {sql_literal(code)}"
            " ON CONFLICT DO NOTHING;"
        )

    for product_id, component in plan["compositions"]:
        out.append(
            "INSERT INTO product_compositions (product_id, component_product_id, quantity, unit)"
            " SELECT " + f"{product_id}, p.id, {sql_literal(component['quantity'])},"
            f" {sql_literal(component['unit'])} FROM products p WHERE p.sku = {sql_literal(component['sku'])};"
        )

    for a, b, qty in plan["pairs"]:
        out.append(
            "INSERT INTO product_pairs (product_a_id, product_b_id, quantity_per_hanger) VALUES ("
            f"{a}, {b}, {sql_json(qty)});"
        )

    out.append(
        "SELECT setval(pg_get_serial_sequence('products', 'id'),"
        " (SELECT max(id) FROM products));"
    )
    out.append("COMMIT;")
    return "\n".join(out) + "\n"


def dsn_from_env(path: Path) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].replace("+asyncpg", "").strip()
    raise SystemExit(f"нет DATABASE_URL в {path}")


async def apply(dsn: str, plan: dict) -> None:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            await conn.execute("SET client_encoding = 'UTF8'")
            await conn.execute(
                "TRUNCATE product_compositions, product_processing_flags, product_dimensions,"
                " product_lengths, product_pairs, products RESTART IDENTITY CASCADE"
            )
            for r in plan["rows"]:
                await conn.execute(
                    "INSERT INTO products (id, sku, code, name, type, unit, is_active, notes,"
                    " profile_type, alloy, color, anod_type, photo_thumb, photo_full, source,"
                    " is_catalog_item, dimension_state, attributes, aliases)"
                    " OVERRIDING SYSTEM VALUE VALUES ($1,$2,$3,$4,$5::product_type,$6,$7,$8,$9,$10,"
                    "$11,$12,$13,$14,$15,$16,$17::product_dimension_state,$18::jsonb,$19)",
                    r["id"], r["sku"], r["code"], r["name"], r["type"], r["unit"], r["is_active"],
                    r["notes"], r["profile_type"], r["alloy"], r["color"], r["anod_type"],
                    r["photo_thumb"], r["photo_full"], r["source"], r["is_catalog_item"],
                    r["dimension_state"], json.dumps(r["attributes"], ensure_ascii=False),
                    r["aliases"],
                )
            for product_id, entry in plan["lengths"]:
                await conn.execute(
                    "INSERT INTO product_lengths (product_id, length_mm, raw_length_mm, is_primary)"
                    " VALUES ($1,$2,$3,$4)",
                    product_id, entry["length_mm"], entry["raw_length_mm"], bool(entry["is_primary"]),
                )
            for product_id, entry in plan["dimensions"]:
                await conn.execute(
                    "INSERT INTO product_dimensions (product_id, dimension_type_id, is_required,"
                    " default_value) VALUES ($1,$2,$3,$4)",
                    product_id, entry["dimension_type_id"], bool(entry["is_required"]),
                    entry["default_value"],
                )
            for code, name in sorted(plan["flags"].items()):
                await conn.execute(
                    "INSERT INTO processing_flags (code, name) VALUES ($1,$2)"
                    " ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name",
                    code, name,
                )
            for product_id, code in plan["flag_links"]:
                await conn.execute(
                    "INSERT INTO product_processing_flags (product_id, flag_id)"
                    " SELECT $1, id FROM processing_flags WHERE code = $2 ON CONFLICT DO NOTHING",
                    product_id, code,
                )
            for product_id, component in plan["compositions"]:
                await conn.execute(
                    "INSERT INTO product_compositions (product_id, component_product_id, quantity, unit)"
                    " SELECT $1, p.id, $2, $3 FROM products p WHERE p.sku = $4",
                    product_id, component["quantity"], component["unit"], component["sku"],
                )
            for a, b, qty in plan["pairs"]:
                await conn.execute(
                    "INSERT INTO product_pairs (product_a_id, product_b_id, quantity_per_hanger)"
                    " VALUES ($1,$2,$3::jsonb)",
                    a, b, json.dumps(qty, ensure_ascii=False),
                )
            await conn.execute(
                "SELECT setval(pg_get_serial_sequence('products', 'id'), (SELECT max(id) FROM products))"
            )
        rows = json.loads(await conn.fetchval(PRODUCT_SQL))
    finally:
        await conn.close()

    actual = fingerprint(rows)
    print(f"в БД: артикулов {len(rows)}, отпечаток {actual}")
    if plan["expected_fingerprint"] and actual != plan["expected_fingerprint"]:
        raise SystemExit(
            f"ОТПЕЧАТОК НЕ СОВПАЛ: ожидался {plan['expected_fingerprint']}, получен {actual}"
        )
    print(f"отпечаток совпал с реестром: {plan['expected_fingerprint']}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--register", type=Path, default=REGISTER)
    parser.add_argument("--meta", type=Path, default=META)
    parser.add_argument("--apply", action="store_true", help="записать в БД")
    parser.add_argument("--env", type=Path, default=ROOT / ".env.dev", help="env-файл с DATABASE_URL")
    parser.add_argument("--emit-sql", type=Path, help="записать SQL-файл вместо записи в БД")
    parser.add_argument("--dry-run", action="store_true", help="только отчёт")
    args = parser.parse_args()

    plan = build_plan(args.register, args.meta)
    rows = plan["rows"]
    local = fingerprint(rows)
    print(f"реестр: {args.register}")
    print(f"артикулов {len(rows)}, длин {len(plan['lengths'])}, размеров {len(plan['dimensions'])}")
    print(f"флагов {len(plan['flags'])}, связей флагов {len(plan['flag_links'])}, пар {len(plan['pairs'])}")
    print(f"отпечаток из реестра {plan['expected_fingerprint']}, пересчёт по реестру {local}")
    if local != plan["expected_fingerprint"]:
        raise SystemExit("реестр сам не сходится с собственным отпечатком — разбираться до записи")

    if args.emit_sql:
        args.emit_sql.parent.mkdir(parents=True, exist_ok=True)
        # newline="" — иначе Windows превратит \n внутри строковых значений в \r\n
        with args.emit_sql.open("w", encoding="utf-8", newline="") as fh:
            fh.write(emit_sql(plan))
        print(f"SQL записан: {args.emit_sql}")
        return 0
    if args.apply:
        asyncio.run(apply(dsn_from_env(args.env), plan))
        return 0
    print("dry-run: в БД ничего не писали; планы и задания не затрагиваются")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
