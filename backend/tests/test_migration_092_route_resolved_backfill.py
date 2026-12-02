"""Миграция 092: массовый бэкфилл материализованного «Маршрута» (#548).

Миграция добавляет ``plan_positions.route_resolved_*`` и заполняет их общим
резолвером (``resolve_position_routes_batch``), а не копией правил. Тест
поднимает схему до 091, кладёт позиции напрямую и прогоняет 092:

* позиция с сохранённым назначением получает имя маршрута;
* позиция без назначения получает маршрут, подобранный по активным маршрутам;
* позиция с архивным (``is_active = false``) назначением материализуется
  пустой, но с отметкой — «не подобрали» отличимо от «ещё не считали»;
* ``downgrade`` снимает колонки (данные производные).

База — одноразовая ``ktm_mig_*`` через общий helper ``tests/helpers/mig_db.py``.
"""

from __future__ import annotations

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

    async def insert_position(
        sku: str, row_number: int, *, route: int | None, origin: str | None
    ) -> int:
        return await conn.fetchval(
            """
            INSERT INTO plan_positions (
                production_plan_id, source_type, source_sku, quantity,
                source_payload, status, validation_status,
                route_id, route_origin, source_row_number
            )
            VALUES (
                $1, 'excel_import', $2, 10, '{}'::jsonb, 'draft', 'valid',
                $3, $4, $5
            )
            RETURNING id
            """,
            plan_id,
            sku,
            route,
            origin,
            row_number,
        )

    stored = await insert_position("MIG-092-STORED", 1, route=route_id, origin="auto")
    selected = await insert_position("MIG-092-SELECTED", 2, route=None, origin=None)
    archived = await insert_position(
        "MIG-092-ARCHIVED", 3, route=inactive_route_id, origin="auto"
    )
    return {
        "stored": stored,
        "selected": selected,
        "archived": archived,
        "route": route_id,
    }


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
            rows = {
                row["source_sku"]: row
                for row in await conn.fetch(
                    """
                    SELECT source_sku, route_resolved_id, route_resolved_name,
                           route_resolved_at
                    FROM plan_positions
                    WHERE source_sku LIKE 'MIG-092-%'
                    """
                )
            }
        finally:
            await conn.close()

        stored = rows["MIG-092-STORED"]
        assert stored["route_resolved_id"] == ids["route"]
        assert stored["route_resolved_name"] == "AAA Migration Route"
        assert stored["route_resolved_at"] is not None

        selected = rows["MIG-092-SELECTED"]
        assert selected["route_resolved_id"] == ids["route"]
        assert selected["route_resolved_name"] == "AAA Migration Route"
        assert selected["route_resolved_at"] is not None

        archived = rows["MIG-092-ARCHIVED"]
        assert archived["route_resolved_id"] is None
        assert archived["route_resolved_name"] is None
        # Отметка есть: пустой итог — ответ резолвера, а не «не считали».
        assert archived["route_resolved_at"] is not None

        # Откат схемы безопасен: колонки производные, бэкфилл их вернёт.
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
        finally:
            await conn.close()
        assert "route_resolved_id" not in columns
        assert "route_resolved_name" not in columns
        assert "route_resolved_at" not in columns
    finally:
        await drop_migration_db(db_name)
