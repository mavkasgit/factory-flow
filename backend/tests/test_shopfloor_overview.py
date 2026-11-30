"""Сводка «Обзора»: открытые планы любых дат, доска и передачи в пути (#506).

Смысл снимка — незакрытый объём, а не KPI за период: план, все задания которого
закрыты, исчезает вместе со своими отменами (ADR-0081). Поэтому здесь отдельно
закреплены и «закрытый план не считается», и «cancelled закрывает, но не
выполняет», и «задания вне планов в процент не входят».
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from app.models.daily_plan import DailyPlan, DailyPlanItem
from app.models.section import Section
from app.models.transfer import Transfer, TransferStatus
from app.models.work_task import WorkTask, WorkTaskStatus
from app.services.shopfloor.queries_overview import get_plant_overview

from tests.helpers.completed_operations import build_operation_route

pytestmark = pytest.mark.asyncio


async def _add_task(
    session,
    fixture: dict,
    status: WorkTaskStatus,
) -> WorkTask:
    """Ещё одно задание участка на той же строке плана.

    Одна строка плана может нести несколько заданий; фикстуре это нужно, чтобы
    разложить по планам разные статусы, не строя второй маршрут.
    """
    line = fixture["plan_lines"][0]
    task = WorkTask(
        section_plan_line_id=line.id,
        section_id=line.section_id,
        product_id=fixture["product"].id,
        route_stage_id=line.route_stage_id,
        planned_quantity=Decimal(10),
        status=status,
    )
    session.add(task)
    await session.flush()
    return task


async def _add_plan(
    session,
    *,
    section_id: int,
    user_id: int,
    plan_date: date,
    tasks: list[WorkTask],
) -> DailyPlan:
    plan = DailyPlan(section_id=section_id, plan_date=plan_date, created_by=user_id)
    session.add(plan)
    await session.flush()
    for task in tasks:
        session.add(DailyPlanItem(daily_plan_id=plan.id, work_task_id=task.id))
    await session.flush()
    return plan


async def _add_transfer(
    session,
    *,
    transfer_no: str,
    from_section_id: int,
    to_section_id: int,
    to_task_id: int,
    product_id: int,
    status: TransferStatus,
) -> Transfer:
    transfer = Transfer(
        transfer_no=transfer_no,
        from_section_id=from_section_id,
        to_section_id=to_section_id,
        to_task_id=to_task_id,
        product_id=product_id,
        sent_quantity=Decimal(5),
        status=status,
    )
    session.add(transfer)
    await session.flush()
    return transfer


def _section_by_id(overview: dict, section_id: int) -> dict:
    return next(
        item for item in overview["sections"] if item["section_id"] == section_id
    )


async def test_open_plans_are_counted_for_past_and_future_dates(session) -> None:
    fx = await build_operation_route(
        session, sku="OV-A", stages=[("Участок А", "production", ["A_OP"])]
    )
    section = fx["sections"][0]
    today = datetime.now(UTC).date()

    done = await _add_task(session, fx, WorkTaskStatus.completed)
    in_work = await _add_task(session, fx, WorkTaskStatus.in_progress)
    waiting = await _add_task(session, fx, WorkTaskStatus.waiting_previous)
    closed_only = await _add_task(session, fx, WorkTaskStatus.completed)

    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=today - timedelta(days=5),
        tasks=[done, in_work],
    )
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=today + timedelta(days=3),
        tasks=[waiting],
    )
    # Все задания закрыты → плана в снимке нет.
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=today,
        tasks=[closed_only],
    )

    overview = await get_plant_overview(session)
    card = _section_by_id(overview, section.id)

    assert card["open_plans"] == 2
    assert card["newest_plan_date"] == today + timedelta(days=3)
    assert card["items_total"] == 3
    assert card["items_done"] == 1
    assert card["items_cancelled"] == 0
    assert card["done_percent"] == 33


async def test_cancelled_closes_but_is_not_done_and_skipped_is_done(session) -> None:
    fx = await build_operation_route(
        session, sku="OV-B", stages=[("Участок Б", "production", ["B_OP"])]
    )
    section = fx["sections"][0]

    skipped = await _add_task(session, fx, WorkTaskStatus.skipped)
    cancelled = await _add_task(session, fx, WorkTaskStatus.cancelled)
    in_work = await _add_task(session, fx, WorkTaskStatus.in_progress)

    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[skipped, cancelled, in_work],
    )

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert card["open_plans"] == 1
    assert card["items_total"] == 3
    assert card["items_done"] == 1
    assert card["items_cancelled"] == 1
    assert card["done_percent"] == 33


async def test_percent_rounds_down_and_empty_section_is_zero(session) -> None:
    fx = await build_operation_route(
        session, sku="OV-C", stages=[("Участок В", "production", ["C_OP"])]
    )
    section = fx["sections"][0]
    first_done = await _add_task(session, fx, WorkTaskStatus.completed)
    second_done = await _add_task(session, fx, WorkTaskStatus.skipped)
    open_task = await _add_task(session, fx, WorkTaskStatus.in_progress)
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[first_done, second_done, open_task],
    )

    card = _section_by_id(await get_plant_overview(session), section.id)
    assert card["done_percent"] == 66

    empty = Section(
        code="OV-EMPTY",
        name="Пустой участок",
        type="production",
        is_active=True,
        sort_order=99,
    )
    session.add(empty)
    await session.flush()

    empty_card = _section_by_id(await get_plant_overview(session), empty.id)
    assert empty_card["open_plans"] == 0
    assert empty_card["items_total"] == 0
    assert empty_card["done_percent"] == 0
    assert empty_card["newest_plan_date"] is None


async def test_plan_without_items_is_not_open(session) -> None:
    fx = await build_operation_route(
        session, sku="OV-EMPTY-PLAN", stages=[("Участок П", "production", ["P_OP"])]
    )
    section = fx["sections"][0]
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[],
    )

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert card["open_plans"] == 0
    assert card["items_total"] == 0
    assert card["newest_plan_date"] is None


async def test_tasks_outside_plans_count_as_workload_but_not_percent(session) -> None:
    fx = await build_operation_route(
        session, sku="OV-D", stages=[("Участок Г", "production", ["D_OP"])]
    )
    section = fx["sections"][0]
    plan_task = await _add_task(session, fx, WorkTaskStatus.in_progress)
    _waiting_task = await _add_task(session, fx, WorkTaskStatus.waiting_previous)
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[plan_task],
    )

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert card["items_total"] == 1
    assert (
        card["in_progress_tasks"] == 2
    )  # in_progress из плана + in_progress из фикстуры
    assert card["waiting_tasks"] == 1


async def test_task_of_deleted_position_is_not_workload(session) -> None:
    fx = await build_operation_route(
        session, sku="OV-E", stages=[("Участок Д", "production", ["E_OP"])]
    )
    section = fx["sections"][0]
    fx["position"].deleted_at = datetime.now(UTC)
    await session.flush()

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert card["in_progress_tasks"] == 0
    assert card["waiting_tasks"] == 0


async def test_only_production_sections_in_cards_but_warehouse_in_pairs(
    session,
) -> None:
    fx = await build_operation_route(
        session, sku="OV-F", stages=[("Участок Е", "production", ["F_OP"])]
    )
    section = fx["sections"][0]
    warehouse = Section(
        code="OV-WH", name="Склад ОВ", type="wip_stock", is_active=True, sort_order=0
    )
    session.add(warehouse)
    await session.flush()
    task = fx["tasks"][0]

    await _add_transfer(
        session,
        transfer_no="OV-T-1",
        from_section_id=warehouse.id,
        to_section_id=section.id,
        to_task_id=task.id,
        product_id=fx["product"].id,
        status=TransferStatus.sent,
    )
    await _add_transfer(
        session,
        transfer_no="OV-T-2",
        from_section_id=warehouse.id,
        to_section_id=section.id,
        to_task_id=task.id,
        product_id=fx["product"].id,
        status=TransferStatus.accepted,
    )

    overview = await get_plant_overview(session)
    codes = {card["section_code"] for card in overview["sections"]}

    assert "OV-F-01" in codes
    assert "OV-WH" not in codes
    pair = overview["transfer_pairs"][0]
    assert pair["from_section_name"] == "Склад ОВ"
    assert pair["to_section_name"] == "Участок Е"
    assert pair["transfers_count"] == 1
    assert overview["plant"]["transfers_in_flight"] == 1


async def test_transfer_pairs_group_by_direction_and_sort_desc(session) -> None:
    first = await build_operation_route(
        session, sku="OV-G", stages=[("Участок Ж", "production", ["G_OP"])]
    )
    second = await build_operation_route(
        session, sku="OV-H", stages=[("Участок З", "production", ["H_OP"])]
    )
    from_section = first["sections"][0]
    to_section = second["sections"][0]
    task = second["tasks"][0]

    for index, status in enumerate(
        [TransferStatus.sent, TransferStatus.sent, TransferStatus.partially_accepted],
        start=1,
    ):
        await _add_transfer(
            session,
            transfer_no=f"OV-G-T-{index}",
            from_section_id=from_section.id,
            to_section_id=to_section.id,
            to_task_id=task.id,
            product_id=second["product"].id,
            status=status,
        )
    await _add_transfer(
        session,
        transfer_no="OV-G-T-REV",
        from_section_id=to_section.id,
        to_section_id=from_section.id,
        to_task_id=first["tasks"][0].id,
        product_id=first["product"].id,
        status=TransferStatus.sent,
    )
    await _add_transfer(
        session,
        transfer_no="OV-G-T-CANCELLED",
        from_section_id=from_section.id,
        to_section_id=to_section.id,
        to_task_id=task.id,
        product_id=second["product"].id,
        status=TransferStatus.cancelled,
    )

    overview = await get_plant_overview(session)

    assert [pair["transfers_count"] for pair in overview["transfer_pairs"]] == [3, 1]
    assert overview["plant"]["transfers_in_flight"] == 4
    assert overview["plant"]["transfer_pairs_count"] == 2
    assert overview["plant"]["open_plans"] == 0


async def test_endpoint_serializes_overview_payload(client, session) -> None:
    """Ручка отдаёт модель, а не сырой dict: дата плана — ISO-строка, поля на месте."""
    fx = await build_operation_route(
        session, sku="OV-API", stages=[("Участок API", "production", ["API_OP"])]
    )
    section = fx["sections"][0]
    done = await _add_task(session, fx, WorkTaskStatus.completed)
    open_task = await _add_task(session, fx, WorkTaskStatus.in_progress)
    plan_date = datetime.now(UTC).date()
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=plan_date,
        tasks=[done, open_task],
    )

    response = await client.get("/api/shopfloor/overview")

    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"plant", "sections", "transfer_pairs"}
    assert set(payload["plant"]) == {
        "open_plans",
        "items_total",
        "items_done",
        "items_cancelled",
        "done_percent",
        "in_progress_tasks",
        "waiting_tasks",
        "transfers_in_flight",
        "transfer_pairs_count",
    }
    card = next(
        item for item in payload["sections"] if item["section_id"] == section.id
    )
    assert card["newest_plan_date"] == plan_date.isoformat()
    assert card["items_total"] == 2
    assert card["items_done"] == 1
    assert card["done_percent"] == 50


async def test_plant_totals_equal_sum_of_section_cards(session) -> None:
    first = await build_operation_route(
        session, sku="OV-I", stages=[("Участок И", "production", ["I_OP"])]
    )
    second = await build_operation_route(
        session, sku="OV-J", stages=[("Участок К", "production", ["J_OP"])]
    )
    first_task = await _add_task(session, first, WorkTaskStatus.completed)
    first_open = await _add_task(session, first, WorkTaskStatus.in_progress)
    first_open_second = await _add_task(session, first, WorkTaskStatus.in_progress)
    second_task = await _add_task(session, second, WorkTaskStatus.cancelled)
    # Задание второго участка из фикстуры тоже закрыто, иначе оно попадёт в
    # «в работе» и ожидание 3 станет 4.
    second["tasks"][0].status = WorkTaskStatus.cancelled
    await session.flush()
    await _add_plan(
        session,
        section_id=first["sections"][0].id,
        user_id=first["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[first_task, first_open, first_open_second],
    )
    await _add_plan(
        session,
        section_id=second["sections"][0].id,
        user_id=second["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[second_task],
    )

    # Задание склада не должно протечь в итог завода: итог считается по
    # производственным участкам, а не по всем открытым заданиям базы.
    warehouse = Section(
        code="OV-TOT-WH",
        name="Склад итогов",
        type="wip_stock",
        is_active=True,
        sort_order=0,
    )
    session.add(warehouse)
    await session.flush()
    session.add(
        WorkTask(
            section_plan_line_id=second["plan_lines"][0].id,
            section_id=warehouse.id,
            product_id=second["product"].id,
            route_stage_id=second["plan_lines"][0].route_stage_id,
            planned_quantity=Decimal(10),
            status=WorkTaskStatus.in_progress,
        )
    )
    await session.flush()

    overview = await get_plant_overview(session)
    plant = overview["plant"]

    # Ожидания заданы числом, а не суммой по ответу: иначе тест проверял бы
    # сам себя и не поймал бы склад в итоге.
    assert plant["open_plans"] == 1
    assert plant["items_total"] == 3
    assert plant["items_done"] == 1
    assert plant["items_cancelled"] == 0
    assert plant["done_percent"] == 33
    assert plant["in_progress_tasks"] == 3
    assert plant["waiting_tasks"] == 0
    assert all(card["section_code"] != "OV-TOT-WH" for card in overview["sections"])
