"""Round-trip: реестр каталога → временная Postgres → отпечаток реестра.

Доказывает, что `docs/catalog/ktm-profile-register.json` — не отчёт, а
восстанавливаемый артефакт:

1. `scripts/restore-catalog-from-register.py --emit-sql` собирает SQL из
   реестра (и сам сверяет пересчёт с `db_fingerprint`).
2. SQL поднимает каталог в одноразовой БД `ktm_mig_<10 hex>`.
3. Число артикулов, длин, размеров и пар совпадает с реестром.
4. `scripts/build-profile-register.py --check` считает по восстановленной БД
   тот же отпечаток, что записан в реестре.

Живую БД берём из тестового Postgres (`TEST_DATABASE_URL`). Если он
недоступен — модуль скипается с явной причиной, а не зеленеет молча. Проверку
через `build-profile-register.py` дополнительно требуем только при живом
`ktm2000-postgres-test`: скрипт ходит в БД через `docker exec`, а в CI docker
нет. Без docker round-trip всё равно доказан прямым SQL-запросом отпечатка.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from tests.helpers.mig_db import (
    alembic_env,
    create_migration_db,
    drop_migration_db,
    migration_db_reachable,
    migration_db_url,
    run_alembic,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTER = REPO_ROOT / "docs" / "catalog" / "ktm-profile-register.json"
REGISTER_META = REPO_ROOT / "docs" / "catalog" / "ktm-profile-register.meta.json"
RESTORE_SCRIPT = REPO_ROOT / "scripts" / "restore-catalog-from-register.py"
REGISTER_SCRIPT = REPO_ROOT / "scripts" / "build-profile-register.py"
TEST_CONTAINER = os.environ.get("KTM_TEST_CONTAINER", "ktm2000-postgres-test")

#: Те же строки, что кладёт `app/seeds/dimension_types.py`; реестр ссылается
#: на id 1/2/4, поэтому в тестовой БД справочник должен существовать до restore.
DIMENSION_TYPES_SEED = """
INSERT INTO dimension_types (id, code, name, unit, value_type)
OVERRIDING SYSTEM VALUE VALUES
    (1, 'length_mm', 'Длина', 'мм', 'number'),
    (2, 'width_mm', 'Ширина', 'мм', 'number'),
    (3, 'thickness_mm', 'Толщина', 'мм', 'number'),
    (4, 'height_mm', 'Высота', 'мм', 'number')
ON CONFLICT (code) DO NOTHING;
SELECT setval(pg_get_serial_sequence('dimension_types', 'id'), (SELECT max(id) FROM dimension_types));
"""


def _plain_dsn(url: str) -> str:
    """asyncpg не понимает SQLAlchemy-суффикс драйвера."""
    return url.replace("postgresql+asyncpg://", "postgresql://")


def _db_user() -> str:
    return make_url(migration_db_url()).username or "ktm2000_user"


def _register() -> dict:
    return json.loads(REGISTER.read_text(encoding="utf-8"))


def _restore_module() -> ModuleType:
    """Модуль скрипта (имя с дефисом не импортируется обычным `import`)."""
    spec = importlib.util.spec_from_file_location("restore_catalog_from_register", RESTORE_SCRIPT)
    assert spec is not None and spec.loader is not None, f"не удалось загрузить {RESTORE_SCRIPT}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _expected_counts(document: dict) -> dict[str, int]:
    """Счётчики берём из самого реестра: тест не дублирует магические числа."""
    pair_keys = {
        tuple(sorted((relation["from_sku"], relation["to_sku"])))
        for relation in document.get("relations") or []
        if relation.get("relation") == "pair_with"
    }
    return {
        "products": len(document["products"]),
        "lengths": sum(len(product["lengths"]) for product in document["products"]),
        "dimensions": sum(len(product["dimensions"]) for product in document["products"]),
        "pairs": len(pair_keys),
        "codes": sum(len(product["1c_codes"]) for product in document["products"]),
        "source_names": sum(len(product["source_names"]) for product in document["products"]),
        "drawings": sum(1 for product in document["products"] if product["drawing_full"]),
    }


def _run_restore(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(RESTORE_SCRIPT), *args],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


async def _seed_dimension_types(url: str) -> None:
    conn = await asyncpg.connect(_plain_dsn(url))
    try:
        await conn.execute(DIMENSION_TYPES_SEED)
    finally:
        await conn.close()


async def _apply_sql(url: str, sql_text: str) -> None:
    conn = await asyncpg.connect(_plain_dsn(url))
    try:
        await conn.execute(sql_text)
    finally:
        await conn.close()


async def _fetch_counts(url: str) -> dict[str, int]:
    conn = await asyncpg.connect(_plain_dsn(url))
    try:
        row = await conn.fetchrow(
            """
            select
              (select count(*) from products) as products,
              (select count(*) from product_lengths) as lengths,
              (select count(*) from product_dimensions) as dimensions,
              (select count(*) from product_pairs) as pairs,
              (select count(*) from product_1c_codes) as codes,
              (select count(*) from product_source_names) as source_names,
              (select count(*) from products
                where drawing_full is not null and drawing_full <> '') as drawings
            """
        )
    finally:
        await conn.close()
    assert row is not None
    return {
        key: int(row[key])
        for key in ("products", "lengths", "dimensions", "pairs", "codes", "source_names", "drawings")
    }


async def _fetch_product_rows(url: str, sql: str) -> list[dict]:
    conn = await asyncpg.connect(_plain_dsn(url))
    try:
        raw = await conn.fetchval(sql)
    finally:
        await conn.close()
    return json.loads(raw)


def _docker_container() -> str | None:
    """Имя живого контейнера для `build-profile-register.py --check`, или None."""
    try:
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", TEST_CONTAINER],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or result.stdout.strip() != "true":
        return None
    return TEST_CONTAINER


@pytest.fixture(scope="module")
def restored_catalog(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """Одноразовая БД с миграциями и каталогом, восстановленным из реестра."""
    if not migration_db_reachable():
        pytest.skip(
            "тестовый Postgres недоступен (TEST_DATABASE_URL / localhost:5441): "
            "живой round-trip не проверен"
        )
    workdir = tmp_path_factory.mktemp("catalog-restore")
    db_name, target_url = asyncio.run(create_migration_db())
    try:
        run_alembic(("upgrade", "head"), alembic_env(target_url, workdir))
        asyncio.run(_seed_dimension_types(target_url))
        sql_path = workdir / "catalog.sql"
        emitted = _run_restore(["--emit-sql", str(sql_path)])
        assert emitted.returncode == 0, emitted.stderr or emitted.stdout
        asyncio.run(_apply_sql(target_url, sql_path.read_text(encoding="utf-8")))
        yield {"db_name": db_name, "target_url": target_url}
    finally:
        asyncio.run(drop_migration_db(db_name))


def test_entity_counts_match_register(restored_catalog: dict[str, str]) -> None:
    expected = _expected_counts(_register())
    actual = asyncio.run(_fetch_counts(restored_catalog["target_url"]))
    assert actual == expected


def test_fingerprint_matches_register(restored_catalog: dict[str, str]) -> None:
    document = _register()
    module = _restore_module()
    rows = asyncio.run(_fetch_product_rows(restored_catalog["target_url"], module.PRODUCT_SQL))
    assert len(rows) == len(document["products"])
    assert module.fingerprint(rows) == document["db_fingerprint"]


def test_build_profile_register_check_matches_register(restored_catalog: dict[str, str]) -> None:
    container = _docker_container()
    if container is None:
        pytest.skip(
            f"контейнер {TEST_CONTAINER} не запущен: `build-profile-register.py --check` "
            "ходит в БД через docker exec, отпечаток уже проверен прямым SQL"
        )
    document = _register()
    result = subprocess.run(
        [sys.executable, str(REGISTER_SCRIPT), "--check"],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "KTM_PROD_CONTAINER": container,
            "KTM_PROD_DB": restored_catalog["db_name"],
            "KTM_PROD_USER": _db_user(),
            "PYTHONIOENCODING": "utf-8",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert document["db_fingerprint"] in result.stdout


def test_apply_path_matches_register(tmp_path: Path) -> None:
    """`--apply` (asyncpg-путь) поднимает реестр так же, как `--emit-sql`.

    Отдельный тест нужен потому, что фильтры «чужой id / чужой артикул» и
    обновление строк в SQL и в `apply` — разные реализации одного правила.
    """
    if not migration_db_reachable():
        pytest.skip("тестовый Postgres недоступен (TEST_DATABASE_URL / localhost:5441)")
    db_name, target_url = asyncio.run(create_migration_db())
    try:
        run_alembic(("upgrade", "head"), alembic_env(target_url, tmp_path))
        asyncio.run(_seed_dimension_types(target_url))
        module = _restore_module()
        plan = module.build_plan(REGISTER, REGISTER_META)
        asyncio.run(module.apply(_plain_dsn(target_url), plan))
        rows = asyncio.run(_fetch_product_rows(target_url, module.PRODUCT_SQL))
        assert module.fingerprint(rows) == _register()["db_fingerprint"]
    finally:
        asyncio.run(drop_migration_db(db_name))


def _register_copy_with_drawing(tmp_path: Path, product_id: int) -> Path:
    """Копия реестра с чертежом у одного артикула и честным отпечатком."""
    module = _restore_module()
    document = _register()
    for product in document["products"]:
        if int(product["id"]) == product_id:
            product["drawing_full"] = "products/probe_drawing.png"
            product["visual_origin"] = "own"
    meta = json.loads((REPO_ROOT / "docs" / "catalog" / "ktm-profile-register.meta.json").read_text(encoding="utf-8"))
    overrides = meta.get("alias_overrides") or {}
    rows = [
        module.raw_row(product, set((overrides.get(product["sku"]) or {}).get("add") or []))
        for product in document["products"]
    ]
    document["db_fingerprint"] = module.fingerprint(rows)
    target = tmp_path / "register-with-drawing.json"
    target.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return target


async def _seed_dependent_state(url: str, product_id: int) -> None:
    """Строка вне каталога, связанная с products внешним ключом.

    Раньше пробой служила строка `product_1c_codes`, но теперь коды 1С — часть
    реестра и восстанавливаются вместе с ним. Отдельная таблица доказывает
    ровно то, что нужно: `TRUNCATE products ... CASCADE` снёс бы её, а явный
    `DELETE` каталоговых таблиц — нет.
    """
    conn = await asyncpg.connect(_plain_dsn(url))
    try:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS restore_probe ("
            " id bigserial PRIMARY KEY,"
            " product_id bigint NOT NULL REFERENCES products(id) ON DELETE CASCADE)"
        )
        await conn.execute("DELETE FROM restore_probe")
        await conn.execute("INSERT INTO restore_probe (product_id) VALUES ($1)", product_id)
    finally:
        await conn.close()


async def _dependent_state(url: str, product_id: int) -> tuple[int, str | None, str | None]:
    conn = await asyncpg.connect(_plain_dsn(url))
    try:
        row = await conn.fetchrow(
            "SELECT (SELECT count(*) FROM restore_probe"
            "  WHERE product_id = $1) AS probe,"
            " drawing_full, visual_origin FROM products WHERE id = $1",
            product_id,
        )
    finally:
        await conn.close()
    assert row is not None
    return int(row["probe"]), row["drawing_full"], row["visual_origin"]


def test_restore_keeps_dependents_and_carries_drawing_slots(
    restored_catalog: dict[str, str], tmp_path: Path
) -> None:
    """Ломает ровно два бага: `TRUNCATE ... CASCADE` и потерю `drawing_full`.

    Пробой служит таблица вне реестра, связанная с `products` внешним ключом:
    восстановление чистит только каталоговые таблицы, поэтому строка обязана
    пережить прогон. Тест последний в модуле: он меняет строку каталога в общей
    БД фикстуры, поэтому отпечаток из соседних тестов должен быть снят до него.
    """
    url = restored_catalog["target_url"]
    product_id = int(_register()["products"][0]["id"])
    sql_path = tmp_path / "catalog-drawing.sql"
    emitted = _run_restore(
        [
            "--register",
            str(_register_copy_with_drawing(tmp_path, product_id)),
            "--emit-sql",
            str(sql_path),
        ]
    )
    assert emitted.returncode == 0, emitted.stderr or emitted.stdout

    asyncio.run(_seed_dependent_state(url, product_id))
    asyncio.run(_apply_sql(url, sql_path.read_text(encoding="utf-8")))

    probe, drawing, origin = asyncio.run(_dependent_state(url, product_id))
    assert probe == 1, "строка вне каталога исчезла — это CASCADE, а не каталог"
    assert drawing == "products/probe_drawing.png"
    assert origin == "own"
