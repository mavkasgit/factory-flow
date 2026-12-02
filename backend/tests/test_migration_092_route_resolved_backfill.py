"""Миграция 092: массовый бэкфилл материализованного «Маршрута» (#548).

Миграция добавляет ``plan_positions.route_resolved_*`` и заполняет их общим
резолвером (``resolve_position_routes_batch``), а не копией правил. Тест
поднимает схему до 091, кладёт позиции напрямую и прогоняет 092:

* позиция с сохранённым назначением получает имя маршрута;
* позиция без назначения получает маршрут, подобранный по активным маршрутам;
* позиция с архивным (``is_active = false``) назначением материализуется
  пустой, но с отметкой — «не подобрали» отличимо от «ещё не считали»;
* мягко удалённая позиция пропускается: её материализация никому не нужна;
* пачки: позиций больше ``_BACKFILL_CHUNK``, и все получают значение —
  цикл обязан дойти до конца, а не остановиться на первой порции;
* повторный прогон (``stamp`` назад + ``upgrade head``) идемпотентен;
* ``downgrade`` снимает колонки, не трогая ``route_id``/строки.

Если бэкфилл не вызван, тест падает на первой же материализованной позиции:
пять сотен строк остались бы с ``route_resolved_at IS NULL``.

База — одноразовая ``ktm_mig_*`` через общий helper ``tests/helpers/mig_db.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import pytest

from tests.helpers.mig_db import (
    alembic_env,
    create_migration_db,
    drop_migration_db,
    migration_db_reachable,
    run_alembic,
)

REVISION_BEFORE = "091_product_source_names"

#: Позиций «под подбором» — больше одной пачки миграции (``_BACKFILL_CHUNK``
#: = 500): бэкфилл обязан пройти вторую порцию, а не остановиться на первой.
SELECTED_POSITIONS = 501

pytestmark = pytest.mark.skipif(
    not migration_db_reachable(),
    reason="PostgreSQL server not reachable for migration test",
)


def _asyncpg_dsn(target_url: str) -> str:
    return target_url.replace("postgresql+asyncpg://", "postgresql://")


async def _seed(conn: asyncpg.Connection) -> dict[str, int]:
    plan_id = await conn.fetchval(
        """
        INSERT INTO production_plans (plan_no, name, status)
        VALUES ('MIG-092-BACKFILL', 'Migration 092 backfill', 'draft')
        RETURNING id
        """
    )
    section_id = await conn.fetchval(
        """
        INSERT INTO sections (code, name, type)
        VALUES ('MIG-092-SECTION', 'Migration 092 section', 'production')
        RETURNING id
        """
    )
    route_id = await conn.fetchval(
        """
        INSERT INTO production_routes (name, is_active)
        VALUES ('AAA Migration Route', true)
        RETURNING id
        """
    )
    await conn.execute(
        """
        INSERT INTO route_stages (route_id, sequence, section_id, is_final)
        VALUES ($1, 1, $2, true)
        """,
        route_id,
        section_id,
    )
    inactive_route_id = await conn.fetchval(
        """
        INSERT INTO production_routes (name, is_active)
        VALUES ('ZZZ Archived Route', false)
        RETURNING id
        """
    )

    insert_position_sql = """
        INSERT INTO plan_positions (
            production_plan_id, source_type, source_sku, quantity,
            source_payload, status, validation_status,
            route_id, route_origin, source_row_number, deleted_at
        )
        VALUES (
            $1, 'excel_import', $2, 10, '{}'::jsonb, 'draft', 'valid',
            $3, $4, $5, $6
        )
        RETURNING id
    """

    async def insert_position(
        sku: str,
        row_number: int,
        *,
        route: int | None,
        origin: str | None,
        deleted: bool = False,
    ) -> int:
        return await conn.fetchval(
            insert_position_sql,
            plan_id,
            sku,
            route,
            origin,
            row_number,
            datetime(2026, 1, 1, tzinfo=UTC) if deleted else None,
        )

    stored = await insert_position("MIG-092-STORED", 1, route=route_id, origin="auto")
    archived = await insert_position(
        "MIG-092-ARCHIVED", 2, route=inactive_route_id, origin="auto"
    )
    deleted = await insert_position(
        "MIG-092-DELETED", 3, route=None, origin=None, deleted=True
    )
    # Пачка: строки без назначения и без импортного батча — подбор по активным
    # маршрутам, ровно тот путь, который миграция и материализует.
    await conn.executemany(
        insert_position_sql,
        [
            (
                plan_id,
                f"MIG-092-SELECTED-{index:03d}",
                None,
                None,
                index + 10,
                None,
            )
            for index in range(SELECTED_POSITIONS)
        ],
    )
    return {
        "stored": stored,
        "archived": archived,
        "deleted": deleted,
        "route": route_id,
    }


async def _materialized(conn: asyncpg.Connection) -> dict[str, asyncpg.Record]:
    rows = await conn.fetch(
        """
        SELECT source_sku, route_resolved_id, route_resolved_name,
               route_resolved_at
        FROM plan_positions
        WHERE source_sku LIKE 'MIG-092-%'
        """
    )
    return {row["source_sku"]: row for row in rows}


@pytest.mark.asyncio
async def test_migration_092_backfills_route_resolved_with_shared_resolver(
    tmp_path: Path,
) -> None:
    db_name, target_url = await create_migration_db()
    env = alembic_env(target_url, tmp_path)
    try:
        run_alembic(("upgrade", REVISION_BEFORE), env)

        conn = await asyncpg.connect(_asyncpg_dsn(target_url))
        try:
            ids = await _seed(conn)
        finally:
            await conn.close()

        run_alembic(("upgrade", "head"), env)

        conn = await asyncpg.connect(_asyncpg_dsn(target_url))
        try:
            rows = await _materialized(conn)
            route_id_of_deleted = await conn.fetchval(
                "SELECT route_resolved_at FROM plan_positions "
                "WHERE source_sku = 'MIG-092-DELETED'"
            )
        finally:
            await conn.close()

        stored = rows["MIG-092-STORED"]
        assert stored["route_resolved_id"] == ids["route"]
        assert stored["route_resolved_name"] == "AAA Migration Route"
        assert stored["route_resolved_at"] is not None

        # Вторая пачка: только конец цикла обработал эти строки.
        for index in range(SELECTED_POSITIONS):
            selected = rows[f"MIG-092-SELECTED-{index:03d}"]
            assert selected["route_resolved_id"] == ids["route"], index
            assert selected["route_resolved_name"] == "AAA Migration Route", index
            assert selected["route_resolved_at"] is not None, index

        archived = rows["MIG-092-ARCHIVED"]
        assert archived["route_resolved_id"] is None
        assert archived["route_resolved_name"] is None
        # Отметка есть: пустой итог — ответ резолвера, а не «не считали».
        assert archived["route_resolved_at"] is not None

        # Мягко удалённая позиция пропущена целиком (ни значения, ни отметки).
        assert route_id_of_deleted is None

        # Идемпотентность: stamp назад + upgrade head не падает на уже
        # существующих колонках и даёт те же значения.
        run_alembic(("stamp", REVISION_BEFORE), env)
        run_alembic(("upgrade", "head"), env)
        conn = await asyncpg.connect(_asyncpg_dsn(target_url))
        try:
            rerun_rows = await _materialized(conn)
            position_count = await conn.fetchval(
                "SELECT count(*) FROM plan_positions WHERE source_sku LIKE 'MIG-092-%'"
            )
        finally:
            await conn.close()
        assert position_count == SELECTED_POSITIONS + 3
        assert rerun_rows.keys() == rows.keys()
        for sku, row in rows.items():
            assert rerun_rows[sku]["route_resolved_id"] == row["route_resolved_id"]
            assert rerun_rows[sku]["route_resolved_name"] == row["route_resolved_name"]

        # Откат схемы с данными: колонки снимаются, сами позиции и сохранённое
        # назначение остаются (данные производные, их вернёт бэкфилл).
        run_alembic(("downgrade", REVISION_BEFORE), env)
        conn = await asyncpg.connect(_asyncpg_dsn(target_url))
        try:
            columns = {
                row["column_name"]
                for row in await conn.fetch(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_name = 'plan_positions'
                    """
                )
            }
            stored_route = await conn.fetchval(
                "SELECT route_id FROM plan_positions WHERE source_sku = 'MIG-092-STORED'"
            )
            position_count = await conn.fetchval(
                "SELECT count(*) FROM plan_positions WHERE source_sku LIKE 'MIG-092-%'"
            )
        finally:
            await conn.close()
        assert "route_resolved_id" not in columns
        assert "route_resolved_name" not in columns
        assert "route_resolved_at" not in columns
        assert stored_route == ids["route"]
        assert position_count == SELECTED_POSITIONS + 3
    finally:
        await drop_migration_db(db_name)
