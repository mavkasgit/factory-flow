#!/usr/bin/env python
"""Восстановить каталог KTM из docs/catalog/ktm-profile-register.json.

Реестр профилей — логический дамп каталога: артикулы со всеми полями,
длины (включая raw_length_mm и is_primary), размеры, флаги обработки,
пары с ручными нормами, пути фото, коды 1С и внешние наименования. Скрипт
разворачивает его обратно в таблицы каталога:

  products, product_lengths, product_dimensions, product_processing_flags,
  product_pairs, product_compositions, product_1c_codes, product_source_names.

**Границы.** Скрипт восстанавливает только каталог. Планы, задания, остатки,
маршруты, импорт-историю, пользователей и прочие доменные данные он не
трогает. Строки каталога не сносятся `CASCADE`-ом: дочерние таблицы каталога
чистятся явным `DELETE`, а `products` восстанавливается upsert-ом по `id`.
Поэтому ссылки из планов, заданий и ledger остаются, а `drawing_full` /
`visual_origin` у уже существующих артикулов не обнуляются.

Артикул, которого нет в реестре, — не «мусор»: скрипт называет его и
останавливается, потому что удаление такого `products` утащило бы связанные
строки. Осознанная чистка — флаг `--allow-prune`.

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
    "drawing_full",
    "visual_origin",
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
    p.aliases, p.attributes, p.photo_full, p.photo_thumb,
    p.drawing_full, p.visual_origin, p.source, p.notes,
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
    ), '[]'::json) as composition,
    coalesce((
      select json_agg(json_build_object('code', c.code, 'source', c.source) order by c.code)
      from product_1c_codes c where c.product_id = p.id
    ), '[]'::json) as codes,
    coalesce((
      select json_agg(json_build_object(
        'name_raw', s.name_raw,
        'name_norm', s.name_norm,
        'source', s.source
      ) order by s.name_norm)
      from product_source_names s where s.product_id = p.id
    ), '[]'::json) as source_names
  from products p
) t;
"""

#: Колонки `products`, которые восстанавливаются из реестра, в порядке вставки.
#: Второй элемент — приведение типа: одно и то же и для SQL-литералов
#: (`--emit-sql`), и для параметров (`--apply`).
PRODUCT_FIELDS: tuple[tuple[str, str | None], ...] = (
    ("id", None),
    ("sku", None),
    ("code", None),
    ("name", None),
    ("type", "product_type"),
    ("unit", None),
    ("is_active", None),
    ("notes", None),
    ("profile_type", None),
    ("alloy", None),
    ("color", None),
    ("anod_type", None),
    ("photo_thumb", None),
    ("photo_full", None),
    ("drawing_full", None),
    ("visual_origin", None),
    ("source", None),
    ("is_catalog_item", None),
    ("dimension_state", "product_dimension_state"),
    ("attributes", "jsonb"),
    ("aliases", "varchar[]"),
)

#: Чистка дочерних таблиц каталога. Без `CASCADE`: `products` не сносится,
#: поэтому связанные планы, задания и ledger не задеваются.
CATALOG_CLEAR = (
    "DELETE FROM product_compositions;\n"
    "DELETE FROM product_processing_flags;\n"
    "DELETE FROM product_dimensions;\n"
    "DELETE FROM product_lengths;\n"
    "DELETE FROM product_pairs;\n"
    "DELETE FROM product_1c_codes;\n"
    "DELETE FROM product_source_names;\n"
)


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
        "drawing_full": product["drawing_full"],
        "visual_origin": product["visual_origin"],
        "source": product["source"],
        "notes": product["notes"],
        "lengths": product["lengths"],
        "dimensions": product["dimensions"],
        "processing_flags": product["processing_flags"],
        "composition": product["composition"],
        "codes": product["1c_codes"],
        "source_names": product["source_names"],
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
    codes = [(r["id"], c) for r in rows for c in r["codes"]]
    source_names = [(r["id"], s) for r in rows for s in r["source_names"]]
    all_codes = [entry["code"] for _, entry in codes]
    if len(set(all_codes)) != len(all_codes):
        raise SystemExit("в реестре повторяется код 1С: код уникален, восстановление остановлено")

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
        "codes": codes,
        "source_names": source_names,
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


def product_literal(name: str, value) -> str:
    """SQL-литерал значения колонки `products` (атрибуты — JSON, алиасы — массив)."""
    if name == "attributes":
        return sql_literal(json.dumps(value, ensure_ascii=False))
    if name == "aliases":
        return "ARRAY[" + ", ".join(sql_literal(alias) for alias in value) + "]"
    return sql_literal(value)


def product_param(name: str, value):
    """Значение для параметра `asyncpg`: jsonb уходит строкой JSON."""
    if name == "attributes":
        return json.dumps(value, ensure_ascii=False)
    return value


def upsert_products_sql(row: dict) -> str:
    """`INSERT ... ON CONFLICT (id) DO UPDATE` для одной строки реестра.

    `ON CONFLICT` — вместо `TRUNCATE`: существующая строка остаётся на месте,
    поэтому её `id` и колонки, которых нет в реестре, не теряются.
    """
    columns = ", ".join(name for name, _ in PRODUCT_FIELDS)
    values = ", ".join(
        product_literal(name, row[name]) + (f"::{cast}" if cast else "")
        for name, cast in PRODUCT_FIELDS
    )
    updates = ", ".join(
        f"{name} = EXCLUDED.{name}" for name, _ in PRODUCT_FIELDS if name != "id"
    )
    return (
        f"INSERT INTO products ({columns}) OVERRIDING SYSTEM VALUE VALUES ({values})"
        f" ON CONFLICT (id) DO UPDATE SET {updates};"
    )


PRODUCT_UPSERT_SQL = (
    "INSERT INTO products ("
    + ", ".join(name for name, _ in PRODUCT_FIELDS)
    + ") OVERRIDING SYSTEM VALUE VALUES ("
    + ", ".join(
        f"${index}" + (f"::{cast}" if cast else "")
        for index, (_, cast) in enumerate(PRODUCT_FIELDS, start=1)
    )
    + ") ON CONFLICT (id) DO UPDATE SET "
    + ", ".join(
        f"{name} = EXCLUDED.{name}" for name, _ in PRODUCT_FIELDS if name != "id"
    )
)


def prune_sql(product_ids: list[int], allow_prune: bool) -> str:
    """Убрать артикулы вне реестра — только осознанно, иначе назвать их.

    `products` — единственная таблица каталога, которую нельзя просто вычистить:
    на неё ссылаются планы, задания и ledger. Поэтому лишний артикул — остановка
    с перечнем SKU, а не `CASCADE`.
    """
    listed = ", ".join(str(product_id) for product_id in product_ids)
    if allow_prune:
        return f"DELETE FROM products WHERE id NOT IN ({listed});"
    return (
        "DO $$\nDECLARE extra text;\nBEGIN\n"
        f"  SELECT string_agg(sku, ', ' ORDER BY sku) INTO extra FROM products WHERE id NOT IN ({listed});\n"
        "  IF extra IS NOT NULL THEN\n"
        "    RAISE EXCEPTION 'в БД есть артикулы вне реестра: %; удалите их вручную или запустите с --allow-prune', extra;\n"
        "  END IF;\nEND $$;"
    )


def mismatched_sql(plan: dict) -> list[str]:
    """Строки, где `id` в БД занят другим артикулом, а не тем, что в реестре.

    Так выглядит БД, собранная миграциями: 090 заводит карточку `1212` и получает
    на пустой базе `id=1`, а в реестре `id=1` — другой артикул. Upsert по `id`
    молча переписал бы карточку и оставил бы её коды 1С чужому артикулу, поэтому
    такие строки сначала удаляются (их каталоговые дочерние строки уходят
    каскадом, а ссылка из планов/ledger роняет удаление — это и нужно).
    """
    pairs = ", ".join(f"({row['id']}, {sql_literal(row['sku'])})" for row in plan["rows"])
    join = (
        "products p JOIN (VALUES " + pairs + ") AS r(id, sku) ON r.id = p.id"
    )
    mismatch = f"SELECT p.id FROM {join} WHERE p.sku <> r.sku"
    return [
        "-- строки с другим артикулом на том же id: удаляются перед восстановлением",
        "DO $$\nDECLARE n int;\nBEGIN\n"
        f"  IF EXISTS (SELECT 1 FROM {join} WHERE p.sku <> r.sku) THEN\n"
        f"    SELECT count(*) INTO n FROM stock_import_rows WHERE product_id IN ({mismatch});\n"
        "    IF n > 0 THEN\n"
        "      RAISE EXCEPTION 'на id из реестра есть строки импорта остатков (%): эти артикулы уже в истории, восстановление остановлено', n;\n"
        "    END IF;\n"
        "  END IF;\nEND $$;",
        f"DELETE FROM products WHERE id IN ({mismatch});",
    ]


def emit_sql(plan: dict, allow_prune: bool = False) -> str:
    out = ["SET client_encoding = 'UTF8';", "BEGIN;"]
    out.extend(mismatched_sql(plan))
    out.append(prune_sql([row["id"] for row in plan["rows"]], allow_prune))
    out.append(CATALOG_CLEAR)

    for r in plan["rows"]:
        out.append(upsert_products_sql(r))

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

    for product_id, entry in plan["codes"]:
        out.append(
            "INSERT INTO product_1c_codes (product_id, code, source) VALUES ("
            f"{product_id}, {sql_literal(entry['code'])}, {sql_literal(entry['source'])});"
        )

    for product_id, entry in plan["source_names"]:
        out.append(
            "INSERT INTO product_source_names (product_id, name_raw, name_norm, source) VALUES ("
            f"{product_id}, {sql_literal(entry['name_raw'])}, "
            f"{sql_literal(entry['name_norm'])}, {sql_literal(entry['source'])});"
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


async def apply(dsn: str, plan: dict, allow_prune: bool = False) -> None:
    import asyncpg

    ids = [row["id"] for row in plan["rows"]]
    conn = await asyncpg.connect(dsn)
    try:
        extras = await conn.fetch(
            "SELECT sku FROM products WHERE id <> ALL($1::bigint[]) ORDER BY sku", ids
        )
        if extras:
            names = ", ".join(row["sku"] for row in extras)
            if not allow_prune:
                raise SystemExit(
                    f"в БД есть артикулы вне реестра: {names}. Их удаление утащило бы "
                    "связанные строки; удалите вручную или запустите с --allow-prune"
                )
            print(f"--allow-prune: удаляются артикулы вне реестра: {names}")

        mismatched = await conn.fetch(
            "SELECT p.id, p.sku FROM products p"
            " JOIN unnest($1::bigint[], $2::varchar[]) AS r(id, sku) ON r.id = p.id"
            " WHERE p.sku <> r.sku ORDER BY p.id",
            ids,
            [row["sku"] for row in plan["rows"]],
        )
        if mismatched:
            import_rows = await conn.fetchval(
                "SELECT count(*) FROM stock_import_rows WHERE product_id = ANY($1::bigint[])",
                ids,
            )
            if import_rows:
                raise SystemExit(
                    "на id из реестра есть строки импорта остатков "
                    f"({import_rows}) — артикулы уже в истории, восстановление остановлено"
                )
            print(
                "заменяются строки с другим артикулом на том же id: "
                + ", ".join(f"{row['id']}={row['sku']}" for row in mismatched)
            )
        async with conn.transaction():
            await conn.execute("SET client_encoding = 'UTF8'")
            if mismatched:
                await conn.execute(
                    "DELETE FROM products WHERE id = ANY($1::bigint[])",
                    [row["id"] for row in mismatched],
                )
            if extras:
                await conn.execute("DELETE FROM products WHERE id <> ALL($1::bigint[])", ids)
            await conn.execute(CATALOG_CLEAR)
            for r in plan["rows"]:
                await conn.execute(
                    PRODUCT_UPSERT_SQL,
                    *(product_param(name, r[name]) for name, _ in PRODUCT_FIELDS),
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
            for product_id, entry in plan["codes"]:
                await conn.execute(
                    "INSERT INTO product_1c_codes (product_id, code, source) VALUES ($1,$2,$3)",
                    product_id, entry["code"], entry["source"],
                )
            for product_id, entry in plan["source_names"]:
                await conn.execute(
                    "INSERT INTO product_source_names (product_id, name_raw, name_norm, source)"
                    " VALUES ($1,$2,$3,$4)",
                    product_id, entry["name_raw"], entry["name_norm"], entry["source"],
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
    parser.add_argument(
        "--allow-prune",
        action="store_true",
        help="удалить артикулы, которых нет в реестре (по умолчанию — остановка с перечнем)",
    )
    parser.add_argument("--dry-run", action="store_true", help="только отчёт")
    args = parser.parse_args()

    plan = build_plan(args.register, args.meta)
    rows = plan["rows"]
    if not rows:
        raise SystemExit("реестр пуст: восстанавливать нечего, а удалять каталог нельзя")
    local = fingerprint(rows)
    print(f"реестр: {args.register}")
    print(f"артикулов {len(rows)}, длин {len(plan['lengths'])}, размеров {len(plan['dimensions'])}")
    print(
        f"флагов {len(plan['flags'])}, связей флагов {len(plan['flag_links'])}, "
        f"пар {len(plan['pairs'])}, кодов 1С {len(plan['codes'])}, "
        f"внешних наименований {len(plan['source_names'])}"
    )
    print(f"отпечаток из реестра {plan['expected_fingerprint']}, пересчёт по реестру {local}")
    if local != plan["expected_fingerprint"]:
        raise SystemExit("реестр сам не сходится с собственным отпечатком — разбираться до записи")

    if args.emit_sql:
        args.emit_sql.parent.mkdir(parents=True, exist_ok=True)
        # newline="" — иначе Windows превратит \n внутри строковых значений в \r\n
        with args.emit_sql.open("w", encoding="utf-8", newline="") as fh:
            fh.write(emit_sql(plan, allow_prune=args.allow_prune))
        print(f"SQL записан: {args.emit_sql}")
        return 0
    if args.apply:
        asyncio.run(apply(dsn_from_env(args.env), plan, allow_prune=args.allow_prune))
        return 0
    print("dry-run: в БД ничего не писали; планы и задания не затрагиваются")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
