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
              (select count(*) from product_pairs) as pairs
            """
        )
    finally:
        await conn.close()
    assert row is not None
    return {key: int(row[key]) for key in ("products", "lengths", "dimensions", "pairs")}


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
