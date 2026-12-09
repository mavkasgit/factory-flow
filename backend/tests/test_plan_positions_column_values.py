"""Справочник значений колонки «Планирования» (#539).

Поповер фильтра на «Планировании» собирался из загруженной страницы
(``buildColumnFilterValues(positions, planColumns)``): при ``limit=50`` значение
с соседней страницы выглядело как несуществующее. Ручка
``/production-plans/all-positions/column-values`` повторяет контракт #538:
значения строятся по всей отфильтрованной выборке списка, без пагинации,
сортировки и фильтра самой колонки.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from app.models.product import Product, ProductType
from app.models.production_plan import (
    PlanPosition,
    PlanPositionStatus,
    PlanPositionValidationStatus,
    PlanSourceType,
    ProductionPlan,
    ProductionPlanStatus,
)
from app.models.route import ProductionRoute
from sqlalchemy.ext.asyncio import AsyncSession


async def _make_product(session: AsyncSession, sku: str) -> Product:
    product = Product(
        sku=sku,
        name=f"Product {sku}",
        type=ProductType.finished_good,
        unit="pcs",
        is_active=True,
    )
    session.add(product)
    await session.flush()
    return product


async def _make_route(session: AsyncSession, prefix: str) -> ProductionRoute:
    route = ProductionRoute(name=f"Route {prefix}", is_active=True)
    session.add(route)
    await session.flush()
    return route


async def _seed_planning_positions(
    session: AsyncSession,
    *,
    prefix: str,
    count: int,
    statuses: list[PlanPositionStatus] | None = None,
    errors_by_index: dict[int, list[str]] | None = None,
    warnings_by_index: dict[int, list[str]] | None = None,
    dimensions_by_index: dict[int, dict | None] | None = None,
    route_every: int | None = None,
) -> list[PlanPosition]:
    """Позиции в планируемых статусах: черновики/валидные/невалидные.

    ``route_every`` задаёт шаг, с которым позиция получает назначенный маршрут;
    остальные остаются без маршрута (в списке это «Не назначен»).
    """
    product = await _make_product(session, f"{prefix}-PRODUCT")
    # Маршрут создаётся только когда он кому-то назначен: активный маршрут
    # подбирается резолвом и позициям без назначения, и тогда «Не назначен»
    # в таблице не появится.
    route = await _make_route(session, prefix) if route_every is not None else None
    plan = ProductionPlan(
        plan_no=f"PLAN-{prefix}",
        name=f"Plan {prefix}",
        status=ProductionPlanStatus.draft,
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 30),
    )
    session.add(plan)
    await session.flush()

    allowed_statuses = statuses or [
        PlanPositionStatus.draft,
        PlanPositionStatus.valid,
        PlanPositionStatus.invalid,
    ]
    positions: list[PlanPosition] = []
    for index in range(count):
        status = allowed_statuses[index % len(allowed_statuses)]
        position = PlanPosition(
            production_plan_id=plan.id,
            product_id=product.id,
            source_type=PlanSourceType.manual,
            source_sku=f"{prefix}-{index:04d}",
            source_name=f"Позиция {prefix}-{index:04d}",
            quantity=Decimal(10),
            input_dimensions=(dimensions_by_index or {}).get(index),
            source_payload={},
            status=status,
            validation_status=PlanPositionValidationStatus.valid,
            validation_errors=(errors_by_index or {}).get(index, []),
            validation_warnings=(warnings_by_index or {}).get(index, []),
            period_start=plan.period_start,
            period_end=plan.period_end,
            has_pack_ops=False,
            route_id=(
                route.id
                if route is not None and index % route_every == 0
                else None
            ),
            source_row_number=index + 1,
        )
        session.add(position)
        positions.append(position)
    await session.commit()
    return positions


async def _column_values(client, **params) -> dict:
    response = await client.get(
        "/api/production-plans/all-positions/column-values", params=params
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_column_values_total_counts_before_limit(client, session: AsyncSession):
    """60 различных артикулов при limit=50: total — весь домен, список — срез."""
    await _seed_planning_positions(session, prefix="CV-PLAN", count=60)

    body = await _column_values(client, column="source_sku", limit=50)

    assert body["total"] == 60
    assert body["truncated"] is True
    assert len(body["values"]) == 50


@pytest.mark.asyncio
async def test_column_values_ignore_own_filter_but_keep_neighbour(
    client, session: AsyncSession
):
    """Фильтр самой колонки отбрасывается, соседний (ошибки) — действует."""
    await _seed_planning_positions(
        session,
        prefix="CV-PLAN-FILTER",
        count=3,
        errors_by_index={1: ["product_not_found"]},
    )

    own = await _column_values(
        client, column="source_sku", source_sku="CV-PLAN-FILTER-0000"
    )
    assert own["values"] == [
        "CV-PLAN-FILTER-0000",
        "CV-PLAN-FILTER-0001",
        "CV-PLAN-FILTER-0002",
    ]
    assert own["total"] == 3

    neighbour = await _column_values(client, column="source_sku", has_errors="yes")
    assert neighbour["values"] == ["CV-PLAN-FILTER-0001"]
    assert neighbour["total"] == 1


@pytest.mark.asyncio
async def test_column_values_status_ignores_own_filter(client, session: AsyncSession):
    """Справочник статусов не схлопывается до выбранного значения."""
    await _seed_planning_positions(
        session,
        prefix="CV-PLAN-STATUS",
        count=2,
        statuses=[PlanPositionStatus.draft, PlanPositionStatus.valid],
    )

    body = await _column_values(client, column="status", status="draft")

    assert body["values"] == ["draft", "valid"]


@pytest.mark.asyncio
async def test_column_values_route_labels_unassigned(client, session: AsyncSession):
    """Маршрут печатается подписью «Не назначен», как в ячейке.

    Та же подпись работает фильтром: значение из справочника даёт непустую
    выборку, а не пустую таблицу.
    """
    await _seed_planning_positions(session, prefix="CV-PLAN-ROUTE", count=2)

    body = await _column_values(client, column="route")

    assert body["values"] == ["Не назначен"]

    filtered = await client.get(
        "/api/production-plans/all-positions",
        params={"route_name": "Не назначен", "limit": 50},
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["total"] == 2


@pytest.mark.asyncio
async def test_column_values_dimensions_match_cell_value(client, session: AsyncSession):
    """Значение «Размера» — та же JSON-строка, что печатает `cellValue`."""
    await _seed_planning_positions(
        session,
        prefix="CV-PLAN-DIM",
        count=2,
        dimensions_by_index={0: {"length_mm": 2000}, 1: None},
    )

    body = await _column_values(client, column="dimensions")

    # Безразмерные — первой строкой («—» в поповере).
    assert body["values"] == ["null", '{"length_mm":2000}']

    rows = (
        await client.get("/api/production-plans/all-positions", params={"limit": 500})
    ).json()["positions"]
    printed = {
        json.dumps(row["dimensions"], separators=(",", ":")) for row in rows
    }
    assert set(body["values"]) == printed


@pytest.mark.asyncio
async def test_column_values_reject_unknown_column(client):
    """Колонка без справочника — 400, а не пустой список."""
    response = await client.get(
        "/api/production-plans/all-positions/column-values",
        params={"column": "nope"},
    )
    assert response.status_code == 400, response.text


@pytest.mark.asyncio
async def test_column_values_limit_contract(client):
    """Лимит — 1..1000: вне границ 422, а не молчаливая нарезка."""
    too_big = await client.get(
        "/api/production-plans/all-positions/column-values",
        params={"column": "source_sku", "limit": 1001},
    )
    assert too_big.status_code == 422, too_big.text

    zero = await client.get(
        "/api/production-plans/all-positions/column-values",
        params={"column": "source_sku", "limit": 0},
    )
    assert zero.status_code == 422, zero.text


@pytest.mark.asyncio
async def test_column_values_match_list_cell_values(client, session: AsyncSession):
    """Инвариант: значение колонки = то, что печатает `ColumnSpec.cellValue`.

    Источник ожиданий — ответ списка позиций, а не повтор SQL: расхождение
    справочника и таблицы и есть баг, ради которого заведён тикет.
    """
    await _seed_planning_positions(
        session,
        prefix="CV-PLAN-INV",
        count=4,
        errors_by_index={2: ["product_not_found"]},
        warnings_by_index={3: ["duplicate_sku_due_date", "color_not_set"]},
        route_every=1,
    )

    rows = (
        await client.get("/api/production-plans/all-positions", params={"limit": 500})
    ).json()["positions"]

    def cell_values(row: dict) -> dict[str, str]:
        return {
            "source_row_number": str(row["source_row_number"] or ""),
            "source_sku": row["source_sku"],
            "source_name": row["source_name"] or "",
            "route": row["route_name"] or "Не назначен",
            "status": row["status"],
            "validation_status": row["validation_status"],
            "errors": str(len(row["errors"])),
            "warnings": str(len(row["validation_warnings"])),
            "dimensions": json.dumps(row["dimensions"], separators=(",", ":")),
        }

    for column in (
        "source_row_number",
        "source_sku",
        "source_name",
        "route",
        "status",
        "validation_status",
        "errors",
        "warnings",
        "dimensions",
    ):
        body = await _column_values(client, column=column, limit=1000)
        expected = {cell_values(row)[column] for row in rows}
        if column == "source_name":
            # Пустое наименование в список не попадает (skipEmptyValues).
            expected.discard("")
        assert set(body["values"]) == expected, column
