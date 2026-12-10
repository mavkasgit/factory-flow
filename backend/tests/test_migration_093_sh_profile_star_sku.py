"""Миграция 093: SKU Ш-профиля по записи 1С — ``Ш-15,6_8,8`` → ``Ш-15,6*8,8*6``.

Проверяем ровно то, что меняет миграция: ``sku``, ``name``, ``aliases`` и
сегмент SKU в путях слотов фото (``*`` в имени файла на NTFS недопустим, поэтому
в пути идёт санитизированная форма ``Ш-15,6_8,8_6``). Схема не меняется —
данные артикула 186 в прод-каталоге.

База — изолированная ``ktm_mig_*`` через ``tests/helpers/mig_db.py``, как 083/089.
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
from pathlib import Path

import asyncpg
import pytest

from tests.helpers.mig_db import (
    BACKEND_DIR,
    alembic_command,
    alembic_env,
    create_migration_db,
    drop_migration_db,
    migration_db_reachable,
    run_alembic,
)

REVISION_BEFORE = "092_plan_position_route_resolved"
REVISION_AFTER = "093_sh_profile_star_sku"

OLD_SKU = "Ш-15,6_8,8"
NEW_SKU = "Ш-15,6*8,8*6"

MIGRATION_PATH = BACKEND_DIR / "alembic" / "versions" / "093_sh_profile_star_sku.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location("migration_093", MIGRATION_PATH)
    assert spec and spec.loader, f"не загрузился {MIGRATION_PATH}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = _load_migration()

pytestmark = pytest.mark.skipif(
    not migration_db_reachable(),
    reason="PostgreSQL server not reachable for migration test",
)


def _dsn(target_url: str) -> str:
    return target_url.replace("postgresql+asyncpg://", "postgresql://")


async def _seed_old_product(conn: asyncpg.Connection) -> int:
    product_id = await conn.fetchval(
        """
        INSERT INTO products (sku, name, type, aliases, photo_full, photo_thumb)
        VALUES ($1, 'Профиль Ш-обр 15,6*8,8', 'component', '{}'::varchar[],
                $2, $3)
        RETURNING id
        """,
        OLD_SKU,
        "products/Ш-15,6_8,8_ID_full.png",
        "products/Ш-15,6_8,8_ID_thumb.png",
    )
    await conn.execute(
        """
        UPDATE products
        SET photo_full = replace(photo_full, 'ID', id::text),
            photo_thumb = replace(photo_thumb, 'ID', id::text)
        WHERE id = $1
        """,
        product_id,
    )
    return product_id


async def _row(conn: asyncpg.Connection, product_id: int) -> dict:
    record = await conn.fetchrow(
        """
        SELECT sku, name, aliases, photo_full, photo_thumb, drawing_full
        FROM products WHERE id = $1
        """,
        product_id,
    )
    assert record is not None
    return dict(record)


@pytest.mark.asyncio
async def test_migration_093_renames_sh_profile_to_1c_sku(tmp_path: Path) -> None:
    db_name, target_url = await create_migration_db()
    env = alembic_env(target_url, tmp_path)
    conn: asyncpg.Connection | None = None
    try:
        run_alembic(("upgrade", REVISION_BEFORE), env)
        conn = await _connect(target_url)
        try:
            product_id = await _seed_old_product(conn)
        finally:
            await conn.close()

        run_alembic(("upgrade", REVISION_AFTER), env)

        conn = await _connect(target_url)
        try:
            row = await _row(conn, product_id)
            assert row["sku"] == NEW_SKU
            assert row["name"] == "Профиль Ш-обр 15,6*8,8*6"
            assert set(row["aliases"]) == {OLD_SKU, "Ш-15,6*8,8"}
            # Сегмент SKU в имени файла санитизирован, id и слот сохранены.
            assert row["photo_full"] == f"products/Ш-15,6_8,8_6_{product_id}_full.png"
            assert row["photo_thumb"] == f"products/Ш-15,6_8,8_6_{product_id}_thumb.png"
            assert row["drawing_full"] is None
        finally:
            await conn.close()

        run_alembic(("downgrade", REVISION_BEFORE), env)

        conn = await _connect(target_url)
        try:
            row = await _row(conn, product_id)
            assert row["sku"] == OLD_SKU
            assert row["name"] == "Профиль Ш-обр 15,6*8,8"
            assert "Ш-15,6*8,8" not in row["aliases"]
            assert row["photo_full"] == f"products/Ш-15,6_8,8_{product_id}_full.png"
            assert row["photo_thumb"] == f"products/Ш-15,6_8,8_{product_id}_thumb.png"
        finally:
            await conn.close()
    finally:
        if conn is not None:
            await conn.close()
        await drop_migration_db(db_name)


@pytest.mark.asyncio
async def test_migration_093_is_noop_on_empty_catalog(tmp_path: Path) -> None:
    """Свежая БД (миграции до импорта каталога): upgrade не должен падать."""
    db_name, target_url = await create_migration_db()
    env = alembic_env(target_url, tmp_path)
    try:
        run_alembic(("upgrade", REVISION_AFTER), env)
    finally:
        await drop_migration_db(db_name)


@pytest.mark.asyncio
async def test_migration_093_fails_loudly_on_target_collision(tmp_path: Path) -> None:
    """Оба SKU одновременно — не молчаливая перезапись, а остановка."""
    db_name, target_url = await create_migration_db()
    env = alembic_env(target_url, tmp_path)
    conn: asyncpg.Connection | None = None
    try:
        run_alembic(("upgrade", REVISION_BEFORE), env)
        conn = await _connect(target_url)
        try:
            await _seed_old_product(conn)
            await conn.execute(
                "INSERT INTO products (sku, name, type) VALUES ($1, $1, 'component')",
                NEW_SKU,
            )
        finally:
            await conn.close()

        result = await asyncio.to_thread(
            subprocess.run,
            alembic_command("upgrade", REVISION_AFTER),
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode != 0, "коллизия обязана ронять миграцию"
        output = f"{result.stderr}\n{result.stdout}"
        assert NEW_SKU in output, output
        assert "уже существует" in output, output

        conn = await _connect(target_url)
        try:
            skus = {
                row["sku"]
                for row in await conn.fetch(
                    "SELECT sku FROM products WHERE sku = ANY($1::varchar[])",
                    [OLD_SKU, NEW_SKU],
                )
            }
            assert skus == {OLD_SKU, NEW_SKU}, "данные не тронуты наполовину"
        finally:
            await conn.close()
    finally:
        if conn is not None:
            await conn.close()
        await drop_migration_db(db_name)


async def _connect(target_url: str) -> asyncpg.Connection:
    return await asyncpg.connect(_dsn(target_url))


def test_migration_file_token_matches_photo_slots_service() -> None:
    """Копия правила в миграции не разъезжается с `safe_sku_token`.

    Миграции не импортируют код приложения (он меняется, ревизия — нет), поэтому
    правило `* -> _` там записано литералом. Тест держит копию и сервис вместе:
    если санитайзер научится новому символу, это место покраснеет.
    """
    from app.services.photo_slots import safe_sku_token

    assert safe_sku_token(NEW_SKU) == MODULE._NEW_FILE_TOKEN
    assert safe_sku_token(OLD_SKU) == MODULE._OLD_FILE_TOKEN

