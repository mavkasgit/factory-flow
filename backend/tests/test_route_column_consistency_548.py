"""«Маршрут»: ячейка, фильтр, сортировка и справочник читают один резолв (#548).

Подпись маршрута собирает резолвер (явное назначение, пересборка по профилю,
подбор по правилам), а фильтр `route_name`, сортировка `route` и справочник
значений читали join по сохранённому `route_id`. Позиция без назначения
показывала подобранный маршрут и не находилась фильтром по нему.

Решение владельца — материализовать резолв в позицию
(`route_resolved_*`, миграция 092). Тесты проверяют инвариант ADR-0044 на
обоих экранах и все три точки, которые меняют сохранённое значение: импорт,
ручное назначение/сброс и правка правила.

Маршрут без этапов не подбирается, а без фильтра «Маршрут» нечего проверять:
маршруты создаются с одним этапом, продукт — один на тест.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from app.models.product import Product, ProductType
from app.models.production_plan import (
    PlanChangeAction,
    PlanChangeItem,
    PlanChangeItemStatus,
    PlanChangeSet,
    PlanPosition,
    PlanPositionStatus,
    PlanPositionValidationStatus,
    PlanSourceType,
    ProductionPlan,
    ProductionPlanStatus,
)
from app.models.route import ProductionRoute, RouteSelectionRule, RouteStage
from app.models.section import Section
from app.services.position_route_snapshot import (
    refresh_position_route_snapshots,
)
from app.services.production_plan_service import apply_change_set
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

ROUTE_A = "AAA Route"
ROUTE_Z = "ZZZ Route"
SKU_AUTO = "AUTO-548"
SKU_MANUAL = "MANUAL-548"


async def _make_section(session: AsyncSession, code: str) -> Section:
    section = Section(code=code, name=code, type="production", is_active=True)
    session.add(section)
    await session.flush()
    return section


async def _make_route(
    session: AsyncSession, name: str, section: Section
) -> ProductionRoute:
    route = ProductionRoute(name=name, is_active=True)
    session.add(route)
    await session.flush()
    session.add(
        RouteStage(route_id=route.id, sequence=1, section_id=section.id, is_final=True)
    )
    await session.flush()
    return route


async def _make_product(session: AsyncSession) -> Product:
    product = Product(
        sku="FG-548",
        name="Product 548",
        type=ProductType.finished_good,
        unit="pcs",
        is_active=True,
    )
    session.add(product)
    await session.flush()
    return product


async def _make_plan(session: AsyncSession, *, status: ProductionPlanStatus) -> ProductionPlan:
    plan = ProductionPlan(
        plan_no="PLAN-548",
        name="Plan 548",
        status=status,
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 30),
    )
    session.add(plan)
    await session.flush()
    return plan


def _position(
    plan: ProductionPlan,
    product: Product,
    *,
    sku: str,
    status: PlanPositionStatus,
    route_id: int | None = None,
    row_number: int = 1,
) -> PlanPosition:
    return PlanPosition(
        production_plan_id=plan.id,
        product_id=product.id,
        source_type=PlanSourceType.manual,
        source_sku=sku,
        source_name=f"Позиция {sku}",
        quantity=Decimal(10),
        source_payload={},
        status=status,
        validation_status=PlanPositionValidationStatus.valid,
        validation_errors=[],
        period_start=plan.period_start,
        period_end=plan.period_end,
        has_pack_ops=False,
        route_id=route_id,
        source_row_number=row_number,
    )


async def _import_position(
    session: AsyncSession, plan: ProductionPlan, product: Product
) -> PlanPosition:
    """Создать позицию штатным путём импорта: `after_data` без route_id.

    Ровно как строка Excel, для которой на момент разбора маршрут не назначен:
    подбор случится при apply, и материализация обязана его сохранить.
    """
    change_set = PlanChangeSet(production_plan_id=plan.id, summary={})
    session.add(change_set)
    await session.flush()
    session.add(
        PlanChangeItem(
            change_set_id=change_set.id,
            source_row_number=1,
            source_ref="rows:1",
            change_action=PlanChangeAction.create_position,
            before_data=None,
            after_data={
                "product_id": product.id,
                "source_sku": SKU_AUTO,
                "source_name": "Позиция AUTO-548",
                "quantity": "10",
                "source_ref": "rows:1",
                "source_row_numbers": [1],
                "source_fingerprint": "a" * 64,
                "source_row_hash": "b" * 64,
                "source_payload": {},
                "has_pack_ops": False,
            },
            status=PlanChangeItemStatus.pending,
            warnings=[],
            errors=[],
        )
    )
    await session.flush()
    await apply_change_set(session, change_set.id)
    position = (
        await session.execute(
            select(PlanPosition).where(PlanPosition.source_sku == SKU_AUTO)
        )
    ).scalar_one()
    return position


async def _seed(
    session: AsyncSession,
    *,
    plan_status: ProductionPlanStatus = ProductionPlanStatus.draft,
) -> tuple[Product, ProductionRoute, ProductionRoute, Section]:
    """Два маршрута с разными этапами и правило, которое требует этап AAA.

    Без правила подбор выбрал бы маршрут по порядку id; правило делает
    «подобрано правилом» явным, как в проде.
    """
    section_a = await _make_section(session, "SEC-548-A")
    section_z = await _make_section(session, "SEC-548-Z")
    route_a = await _make_route(session, ROUTE_A, section_a)
    route_z = await _make_route(session, ROUTE_Z, section_z)
    session.add(
        RouteSelectionRule(
            code="keep-548-a",
            name="Маршрут A",
            profile_id=None,
            priority=100,
            is_active=True,
            phase="route_select",
            conditions=[],
            actions=[{"action": "require_section", "section_id": section_a.id}],
        )
    )
    product = await _make_product(session)
    await session.flush()
    return product, route_a, route_z, section_a


async def _plan_rows(client, **params) -> list[dict]:
    response = await client.get(
        "/api/production-plans/all-positions", params={"limit": 500, **params}
    )
    assert response.status_code == 200, response.text
    return response.json()["positions"]


@pytest.mark.asyncio
async def test_imported_position_without_route_is_found_by_its_selected_route(
    client, session: AsyncSession
) -> None:
    """Позиция без route_id: ячейка, фильтр, сортировка и справочник совпадают."""
    product, route_a, route_z, _ = await _seed(session)
    plan = await _make_plan(session, status=ProductionPlanStatus.draft)
    await _import_position(session, plan, product)
    # Второе сохранённое назначение — опора для сортировки: старый код ставил
    # позицию без route_id последней (NULLS LAST), новый — на её место по имени.
    session.add(
        _position(
            plan,
            product,
            sku=SKU_MANUAL,
            status=PlanPositionStatus.draft,
            route_id=route_z.id,
            row_number=2,
        )
    )
    await session.commit()

    rows = {row["source_sku"]: row for row in await _plan_rows(client)}
    assert rows[SKU_AUTO]["route_name"] == ROUTE_A
    assert rows[SKU_AUTO]["route_id"] == route_a.id

    filtered = await _plan_rows(client, route_name=ROUTE_A)
    assert [row["source_sku"] for row in filtered] == [SKU_AUTO]

    sorted_rows = await _plan_rows(client, sort="route:asc")
    assert [row["source_sku"] for row in sorted_rows] == [SKU_AUTO, SKU_MANUAL]

    values = (
        await client.get(
            "/api/production-plans/all-positions/column-values",
            params={"column": "route"},
        )
    ).json()
    assert set(values["values"]) == {ROUTE_A, ROUTE_Z}

    with_route = await _plan_rows(client, has_route="yes")
    assert {row["source_sku"] for row in with_route} == {SKU_AUTO, SKU_MANUAL}


@pytest.mark.asyncio
async def test_control_rows_read_the_same_selected_route(
    client, session: AsyncSession
) -> None:
    """Экран «Контроль»: та же материализация в ячейке, фильтре, сортировке и списке."""
    product, _, route_z, _ = await _seed(session)
    plan = await _make_plan(session, status=ProductionPlanStatus.approved)
    auto = _position(
        plan, product, sku=SKU_AUTO, status=PlanPositionStatus.approved, row_number=1
    )
    manual = _position(
        plan,
        product,
        sku=SKU_MANUAL,
        status=PlanPositionStatus.approved,
        route_id=route_z.id,
        row_number=2,
    )
    session.add_all([auto, manual])
    await session.flush()
    # Точка инвалидации пишет резолв сама; здесь позиция создана в обход
    # импорта, поэтому материализуем её тем же сервисом, что и ручки.
    await refresh_position_route_snapshots(session, [auto])
    await session.commit()

    response = await client.get("/api/production-planning/rows", params={"limit": 500})
    assert response.status_code == 200, response.text
    rows = {row["source_sku"]: row for row in response.json()["rows"]}
    assert rows[SKU_AUTO]["route_name"] == ROUTE_A

    filtered = await client.get(
        "/api/production-planning/rows", params={"route_name": ROUTE_A, "limit": 500}
    )
    assert filtered.status_code == 200, filtered.text
    assert [row["source_sku"] for row in filtered.json()["rows"]] == [SKU_AUTO]

    sorted_rows = await client.get(
        "/api/production-planning/rows", params={"sort": "route:asc", "limit": 500}
    )
    assert sorted_rows.status_code == 200, sorted_rows.text
    assert [row["source_sku"] for row in sorted_rows.json()["rows"]] == [
        SKU_AUTO,
        SKU_MANUAL,
    ]

    values = (
        await client.get(
            "/api/production-planning/rows/column-values",
            params={"column": "route"},
        )
    ).json()
    assert set(values["values"]) == {ROUTE_A, ROUTE_Z}


@pytest.mark.asyncio
async def test_route_rename_updates_materialized_name(
    auth_client, session: AsyncSession
) -> None:
    """Переименование маршрута — точка инвалидации: подпись в фильтре меняется."""
    product, route_a, _route_z, _section_a = await _seed(session)
    plan = await _make_plan(session, status=ProductionPlanStatus.draft)
    await _import_position(session, plan, product)
    await session.commit()

    renamed = await auth_client.put(
        f"/api/routes/{route_a.id}", json={"name": "AAA Route (renamed)"}
    )
    assert renamed.status_code == 200, renamed.text

    rows = {row["source_sku"]: row for row in await _plan_rows(auth_client)}
    assert rows[SKU_AUTO]["route_name"] == "AAA Route (renamed)"
    found = await _plan_rows(auth_client, route_name="AAA Route (renamed)")
    assert [row["source_sku"] for row in found] == [SKU_AUTO]


@pytest.mark.asyncio
async def test_manual_assignment_wins_over_rule_and_is_not_overwritten(
    auth_client, session: AsyncSession
) -> None:
    """Явное назначение переживает смену правил: правило не перетирает руку."""
    product, _, route_z, section_a = await _seed(session)
    plan = await _make_plan(session, status=ProductionPlanStatus.draft)
    await _import_position(session, plan, product)
    await session.commit()

    assigned = await auth_client.post(
        "/api/production-plans/positions/batch-assign-route",
        json={
            "position_ids": [await _position_id(session, SKU_AUTO)],
            "route_id": route_z.id,
        },
    )
    assert assigned.status_code == 200, assigned.text

    # Смена правила (тот же этап, другое имя — пересчёт всё равно обязан
    # пройти и не тронуть ручное назначение).
    rule = (
        await session.execute(
            select(RouteSelectionRule).where(RouteSelectionRule.code == "keep-548-a")
        )
    ).scalar_one()
    updated = await auth_client.put(
        f"/api/route-selection-rules/{rule.id}",
        json={
            "code": rule.code,
            "name": "Маршрут A (переименовано)",
            "profile_id": None,
            "priority": 100,
            "is_active": True,
            "phase": "route_select",
            "conditions": [],
            "actions": [{"action": "require_section", "section_id": section_a.id}],
        },
    )
    assert updated.status_code == 200, updated.text
    await session.commit()

    rows = {row["source_sku"]: row for row in await _plan_rows(auth_client)}
    assert rows[SKU_AUTO]["route_name"] == ROUTE_Z
    assert [row["source_sku"] for row in await _plan_rows(auth_client, route_name=ROUTE_Z)] == [
        SKU_AUTO
    ]


@pytest.mark.asyncio
async def test_rule_change_recomputes_stored_route(
    auth_client, session: AsyncSession
) -> None:
    """Правка правила обновляет сохранённый маршрут и фильтр находит новый."""
    product, _route_a, route_z, _section_a = await _seed(session)
    plan = await _make_plan(session, status=ProductionPlanStatus.draft)
    await _import_position(session, plan, product)
    await session.commit()

    rows = {row["source_sku"]: row for row in await _plan_rows(auth_client)}
    assert rows[SKU_AUTO]["route_name"] == ROUTE_A

    rule = (
        await session.execute(
            select(RouteSelectionRule).where(RouteSelectionRule.code == "keep-548-a")
        )
    ).scalar_one()
    section_z = (
        await session.execute(select(Section).where(Section.code == "SEC-548-Z"))
    ).scalar_one()
    updated = await auth_client.put(
        f"/api/route-selection-rules/{rule.id}",
        json={
            "code": rule.code,
            "name": "Маршрут Z",
            "profile_id": None,
            "priority": 100,
            "is_active": True,
            "phase": "route_select",
            "conditions": [],
            "actions": [{"action": "require_section", "section_id": section_z.id}],
        },
    )
    assert updated.status_code == 200, updated.text
    # Правило требует этап Z, а маршрут A его не содержит — подбор обязан
    # переключиться: A отсекается по missing_required.
    by_route_z = await _plan_rows(auth_client, route_name=ROUTE_Z)
    assert [row["source_sku"] for row in by_route_z] == [SKU_AUTO]

    rows = {row["source_sku"]: row for row in await _plan_rows(auth_client)}
    assert rows[SKU_AUTO]["route_id"] == route_z.id
    assert rows[SKU_AUTO]["route_name"] == ROUTE_Z


@pytest.mark.asyncio
async def test_reset_route_returns_position_to_rules(
    auth_client, session: AsyncSession
) -> None:
    """Сброс маршрута возвращает позицию правилам и обновляет сохранённое."""
    product, route_a, route_z, _ = await _seed(session)
    plan = await _make_plan(session, status=ProductionPlanStatus.draft)
    await _import_position(session, plan, product)
    await session.commit()

    position_id = await _position_id(session, SKU_AUTO)
    assigned = await auth_client.post(
        "/api/production-plans/positions/batch-assign-route",
        json={"position_ids": [position_id], "route_id": route_z.id},
    )
    assert assigned.status_code == 200, assigned.text

    reset = await auth_client.post(
        "/api/production-plans/positions/batch-assign-route",
        json={"position_ids": [position_id], "route_id": None},
    )
    assert reset.status_code == 200, reset.text
    await session.commit()

    rows = {row["source_sku"]: row for row in await _plan_rows(auth_client)}
    assert rows[SKU_AUTO]["route_id"] == route_a.id
    assert rows[SKU_AUTO]["route_name"] == ROUTE_A
    assert [row["source_sku"] for row in await _plan_rows(auth_client, route_name=ROUTE_A)] == [
        SKU_AUTO
    ]


async def _position_id(session: AsyncSession, sku: str) -> int:
    """id позиции по SKU — читаем из БД, а не из устаревшей identity map."""
    position_id = await session.scalar(
        select(PlanPosition.id).where(PlanPosition.source_sku == sku)
    )
    assert position_id is not None
    return int(position_id)
