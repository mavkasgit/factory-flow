"""Справочник значений колонки «Контроля выполнения» (#538).

Поповер фильтра строился из загруженной страницы: при ``limit=50`` в списке
было 36 артикулов из 78, и значение с соседней страницы выглядело как
несуществующее. Эндпоинт ``/production-planning/rows/column-values`` отдаёт
различные значения колонки под теми же фильтрами, что и список строк, но без
фильтра самой колонки и без пагинации.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from app.models.production_plan import (
    PlanPosition,
    PlanPositionStatus,
    PlanPositionValidationStatus,
    PlanSourceType,
    ProductionPlan,
    ProductionPlanStatus,
)
from app.models.work_task import WorkTask, WorkTaskStatus
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_production_planning_rows_pagination import _make_route, _seed_positions
from tests.test_shopfloor_board_pagination import (
    _seed_board_tasks,
    _setup_two_stage_route,
)


async def _seed_status_positions(
    session: AsyncSession,
    *,
    prefix: str,
    statuses: list[PlanPositionStatus],
) -> list[PlanPosition]:
    """Позиции одного плана с разными статусами и артикулами."""
    _product, route = await _make_route(session, prefix)
    plan = ProductionPlan(
        plan_no=f"PLAN-{prefix}",
        name=f"Plan {prefix}",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    positions: list[PlanPosition] = []
    for index, status in enumerate(statuses):
        position = PlanPosition(
            production_plan_id=plan.id,
            product_id=_product.id,
            source_type=PlanSourceType.manual,
            source_sku=f"{prefix}-{index:04d}",
            source_name=f"Product {prefix}-{index:04d}",
            quantity=Decimal(10),
            source_payload={},
            status=status,
            validation_status=PlanPositionValidationStatus.valid,
            validation_errors=[],
            period_start=plan.period_start,
            period_end=plan.period_end,
            has_pack_ops=False,
            route_id=route.id,
            source_row_number=index + 1,
        )
        session.add(position)
        positions.append(position)
    await session.commit()
    return positions


async def _column_values(client, **params) -> dict:
    response = await client.get(
        "/api/production-planning/rows/column-values", params=params
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_column_values_total_counts_before_limit(client, session: AsyncSession):
    """78 различных артикулов при limit=50: total — весь домен, список — срез."""
    await _seed_positions(session, count=78, sku_prefix="CV-EXEC")

    body = await _column_values(client, column="sku", limit=50)

    assert body["total"] == 78
    assert body["truncated"] is True
    assert len(body["values"]) == 50
    assert body["values"] == sorted(body["values"])


@pytest.mark.asyncio
async def test_column_values_ignore_own_filter_but_keep_neighbour(client, session: AsyncSession):
    """Фильтр самой колонки отбрасывается, соседний (статус) — действует."""
    await _seed_status_positions(
        session,
        prefix="CV-EXEC-FILTER",
        statuses=[
            PlanPositionStatus.approved,
            PlanPositionStatus.approved,
            PlanPositionStatus.released,
        ],
    )

    # Выбранный артикул не схлопывает список до одного значения.
    own = await _column_values(
        client, column="sku", product_sku="CV-EXEC-FILTER-0000"
    )
    assert own["values"] == [
        "CV-EXEC-FILTER-0000",
        "CV-EXEC-FILTER-0001",
        "CV-EXEC-FILTER-0002",
    ]
    assert own["total"] == 3
    assert own["truncated"] is False

    # Соседний фильтр продолжает сужать домен.
    neighbour = await _column_values(client, column="sku", status="released")
    assert neighbour["values"] == ["CV-EXEC-FILTER-0002"]
    assert neighbour["total"] == 1


@pytest.mark.asyncio
async def test_column_values_status_ignores_own_filter(client, session: AsyncSession):
    """Справочник статусов не схлопывается до выбранного значения."""
    await _seed_status_positions(
        session,
        prefix="CV-EXEC-STATUS",
        statuses=[PlanPositionStatus.approved, PlanPositionStatus.released],
    )

    body = await _column_values(client, column="status", status="approved")

    assert body["values"] == ["approved", "released"]


@pytest.mark.asyncio
async def test_column_values_dimensions_match_cell_value(client, session: AsyncSession):
    """Значение «Размера» — та же JSON-строка, что печатает `cellValue`."""
    product, route = await _make_route(session, "CV-EXEC-DIM")
    plan = ProductionPlan(
        plan_no="PLAN-CV-EXEC-DIM",
        name="Plan CV EXEC DIM",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    for row_no, dimensions in enumerate(({"length_mm": 2000}, None), start=1):
        session.add(
            PlanPosition(
                production_plan_id=plan.id,
                product_id=product.id,
                source_type=PlanSourceType.manual,
                source_sku=f"CV-EXEC-DIM-{row_no:04d}",
                source_name=product.name,
                quantity=Decimal(10),
                input_dimensions=dimensions,
                source_payload={},
                status=PlanPositionStatus.approved,
                validation_status=PlanPositionValidationStatus.valid,
                validation_errors=[],
                period_start=plan.period_start,
                period_end=plan.period_end,
                has_pack_ops=False,
                route_id=route.id,
                source_row_number=row_no,
            )
        )
    await session.commit()

    body = await _column_values(client, column="dimensions")

    # Безразмерные — первыми («—» в поповере), как и в справочнике доски.
    assert body["values"] == ["null", '{"length_mm":2000}']

    rows = (
        await client.get("/api/production-planning/rows", params={"limit": 500})
    ).json()["rows"]
    printed = {
        json.dumps(row["dimensions"] if row["dimensions"] is not None else None, separators=(",", ":"))
        for row in rows
    }
    assert set(body["values"]) == printed


@pytest.mark.asyncio
async def test_column_values_route_value_gives_non_empty_selection(
    client, session: AsyncSession
):
    """Значение «Маршрут» из справочника сужает строки, а не даёт пустоту."""
    await _seed_positions(session, count=2, sku_prefix="CV-EXEC-ROUTE")

    body = await _column_values(client, column="route")
    assert body["values"] == ["Route CV-EXEC-ROUTE"]

    filtered = await client.get(
        "/api/production-planning/rows",
        params={"route_name": body["values"][0], "limit": 50},
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["total"] == 2


@pytest.mark.asyncio
async def test_column_values_stage_offers_only_filterable_values(
    client, session: AsyncSession
):
    """«—» этапа в списке нет: фильтр понимает только название участка.

    Иначе попапер обещал бы фильтр, которого нет: выбор «—» не сузил бы
    выборку. Каждое предложенное значение обязано давать непустой список.
    """
    _raw_section, target_section, route, raw_stage, target_stage = (
        await _setup_two_stage_route(session)
    )
    await _seed_board_tasks(
        session,
        target_section=target_section,
        route=route,
        raw_stage=raw_stage,
        target_stage=target_stage,
        count=3,
        sku_prefix="CV-EXEC-STAGE",
    )
    # Позиции без заданий: у них этапа нет, но отдельным значением он не
    # становится.
    await _seed_positions(session, count=2, sku_prefix="CV-EXEC-STAGE-NONE")

    body = await _column_values(client, column="stage")
    assert body["values"]
    assert "—" not in body["values"]

    for value in body["values"]:
        filtered = await client.get(
            "/api/production-planning/rows",
            params={"current_stage_section_name": value, "limit": 50},
        )
        assert filtered.status_code == 200, filtered.text
        assert filtered.json()["total"] > 0, value


@pytest.mark.asyncio
async def test_column_values_reject_unknown_column(client):
    """Колонка без справочника — 400, а не пустой список и не 422 по id."""
    response = await client.get(
        "/api/production-planning/rows/column-values", params={"column": "nope"}
    )
    assert response.status_code == 400, response.text


@pytest.mark.asyncio
async def test_column_values_limit_contract(client):
    """Лимит — 1..1000: вне границ 422, а не молчаливая нарезка."""
    too_big = await client.get(
        "/api/production-planning/rows/column-values",
        params={"column": "sku", "limit": 1001},
    )
    assert too_big.status_code == 422, too_big.text

    zero = await client.get(
        "/api/production-planning/rows/column-values",
        params={"column": "sku", "limit": 0},
    )
    assert zero.status_code == 422, zero.text


@pytest.mark.asyncio
async def test_column_values_match_list_cell_values(client, session: AsyncSession):
    """Инвариант: значение колонки = то, что печатает `ColumnSpec.cellValue`.

    Источник ожиданий — ответ списка строк, а не повтор SQL: расхождение
    справочника и таблицы и есть тот баг, ради которого заведён тикет.
    """
    _raw_section, _target_section, route, raw_stage, target_stage = (
        await _setup_two_stage_route(session)
    )
    await _seed_board_tasks(
        session,
        target_section=_target_section,
        route=route,
        raw_stage=raw_stage,
        target_stage=target_stage,
        count=3,
        sku_prefix="CV-EXEC-INV",
    )

    # Одна позиция завершена: «Статус» печатает `completed`, а не статус
    # позиции, и этап у неё берётся из закрытых заданий.
    from app.models.internal_plan import SectionPlanLine

    completed_position_id = await session.scalar(
        select(PlanPosition.id).where(
            PlanPosition.source_sku == "CV-EXEC-INV-0000"
        )
    )
    line_ids = (
        await session.execute(
            select(SectionPlanLine.id).where(
                SectionPlanLine.plan_position_id == completed_position_id
            )
        )
    ).scalars().all()
    await session.execute(
        update(WorkTask)
        .where(WorkTask.section_plan_line_id.in_(line_ids))
        .values(status=WorkTaskStatus.completed)
    )
    await session.commit()

    rows = (
        await client.get("/api/production-planning/rows", params={"limit": 500})
    ).json()["rows"]

    def cell_values(row: dict) -> dict[str, str]:
        dimensions = row["dimensions"]
        return {
            "plan_position_id": str(row["plan_position_id"]),
            "row": str(row["source_row_number"] or ""),
            "sku": row["source_sku"],
            "name": row["source_name"] or "",
            "qty": str(round(row["quantity"])),
            "route": row["route_name"] or "Не назначен",
            "status": "completed" if row["is_completed"] else row["position_status"],
            "stage": row["current_stage_section_name"] or "—",
            "dimensions": json.dumps(
                dimensions if dimensions is not None else None, separators=(",", ":")
            ),
        }

    for column in (
        "plan_position_id",
        "row",
        "sku",
        "name",
        "qty",
        "route",
        "status",
        "stage",
        "dimensions",
    ):
        body = await _column_values(client, column=column, limit=1000)
        expected = {cell_values(row)[column] for row in rows}
        if column == "name":
            # Пустое наименование в список не попадает (skipEmptyValues).
            expected.discard("")
        if column == "stage":
            # «—» (нет этапа) в справочник не попадает: фильтр понимает только
            # название участка, и выбранный прочерк не сузил бы выборку.
            expected.discard("—")
        assert set(body["values"]) == expected, column
