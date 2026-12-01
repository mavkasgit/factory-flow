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
from app.models.work_task import WorkTask, WorkTaskStatus
from app.services.shopfloor.queries_overview import get_plant_overview
from app.services.shopfloor.queries_sections import get_section_board
from app.stock.models import Reason, StockTransaction

from tests.helpers.completed_operations import build_operation_route

pytestmark = pytest.mark.asyncio


async def _add_task(
    session,
    fixture: dict,
    status: WorkTaskStatus,
    *,
    planned_quantity: Decimal = Decimal(10),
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
        planned_quantity=planned_quantity,
        status=status,
    )
    session.add(task)
    await session.flush()
    return task


async def _add_good_fact(
    session, fixture: dict, task: WorkTask, quantity: str
) -> None:
    """Записать годный факт задания в ledger.

    Проекция ``completed_quantity`` считает net по ``reason=complete`` и
    ``task_id``; локации для неё не важны, но ledger требует хотя бы одну.
    """
    section = fixture["sections"][0]
    session.add(
        StockTransaction(
            product_id=fixture["product"].id,
            from_location_id=section.id,
            to_location_id=section.id,
            quantity=Decimal(quantity),
            reason=Reason.COMPLETE,
            task_id=task.id,
            created_by=fixture["user"].id,
        )
    )
    await session.flush()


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


def _ready_item(
    *, task_id: int, section: Section, next_section: Section, quantity: str = "10"
) -> dict:
    """Строка ответа ``/transfers/ready``: откуда, куда и сколько едет."""
    return {
        "task_id": task_id,
        "section_id": section.id,
        "section_code": section.code,
        "section_name": section.name,
        "next_section_id": next_section.id,
        "next_section_code": next_section.code,
        "next_section_name": next_section.name,
        "transferable_quantity": quantity,
    }


def _patch_ready(monkeypatch, items: list[dict]) -> None:
    """Подменить готовые к передаче строки: их бюджет считает модуль передач."""

    async def fake(db, *, limit=50):
        return {"items": list(items), "total": len(items), "limit": limit, "offset": 0}

    monkeypatch.setattr(
        "app.services.shopfloor.queries_overview.list_ready_to_transfer", fake
    )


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


async def test_quantity_percent_uses_actual_good_not_planned(session) -> None:
    """Задание закрыто ≠ план выполнен: 66% заданий против 76% штук."""
    fx = await build_operation_route(
        session, sku="OV-Q", stages=[("Участок Кол", "production", ["Q_OP"])]
    )
    section = fx["sections"][0]

    completed = await _add_task(session, fx, WorkTaskStatus.completed)
    partial = await _add_task(session, fx, WorkTaskStatus.partially_completed)
    skipped = await _add_task(session, fx, WorkTaskStatus.skipped)
    await _add_good_fact(session, fx, completed, "5")
    await _add_good_fact(session, fx, partial, "8")
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[completed, partial, skipped],
    )

    overview = await get_plant_overview(session)
    card = _section_by_id(overview, section.id)

    # Задания: completed + skipped из трёх.
    assert card["items_total"] == 3
    assert card["items_done"] == 2
    assert card["done_percent"] == 66
    # Штуки: 5 факта + 8 частичного + 10 пропущенного этапа.
    assert card["quantity_total"] == "30"
    assert card["quantity_done"] == "23"
    assert card["quantity_done_percent"] == 76
    assert card["done_percent"] != card["quantity_done_percent"]

    # Итог завода на той же фикстуре: одна производственная секция.
    assert overview["plant"]["quantity_total"] == "30"
    assert overview["plant"]["quantity_done"] == "23"
    assert overview["plant"]["quantity_done_percent"] == 76


async def test_quantity_percent_caps_fact_at_planned(session) -> None:
    """Перевыполнение не даёт больше плана и не поднимает процент выше 100."""
    fx = await build_operation_route(
        session, sku="OV-CAP", stages=[("Участок Кап", "production", ["CAP_OP"])]
    )
    section = fx["sections"][0]

    overdone = await _add_task(session, fx, WorkTaskStatus.completed)
    # Нулевая открытая позиция держит план открытым, но не добавляет план в
    # знаменатель: без ограничения факта 15/10 дали бы 150%.
    holder = await _add_task(
        session, fx, WorkTaskStatus.in_progress, planned_quantity=Decimal(0)
    )
    await _add_good_fact(session, fx, overdone, "15")
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[overdone, holder],
    )

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert card["quantity_total"] == "10"
    assert card["quantity_done"] == "10"
    assert card["quantity_done_percent"] == 100


async def test_cancelled_stays_in_quantity_denominator_with_zero_done(session) -> None:
    """Отмена закрывает план, но 0 штук: она остаётся в знаменателе."""
    fx = await build_operation_route(
        session, sku="OV-R", stages=[("Участок Отм", "production", ["R_OP"])]
    )
    section = fx["sections"][0]

    completed = await _add_task(session, fx, WorkTaskStatus.completed)
    cancelled = await _add_task(session, fx, WorkTaskStatus.cancelled)
    skipped = await _add_task(session, fx, WorkTaskStatus.skipped)
    # Открытая позиция держит план открытым: иначе completed + cancelled +
    # skipped закрывают его целиком и план исчезает из снимка (ADR-0081).
    open_task = await _add_task(session, fx, WorkTaskStatus.in_progress)
    await _add_good_fact(session, fx, completed, "4")
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[completed, cancelled, skipped, open_task],
    )

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert card["items_total"] == 4
    assert card["items_done"] == 2
    assert card["items_cancelled"] == 1
    assert card["done_percent"] == 50
    # 4 фактических + 0 отмены + 10 пропуска + 0 открытого = 14 из 40.
    assert card["quantity_total"] == "40"
    assert card["quantity_done"] == "14"
    assert card["quantity_done_percent"] == 35


async def test_board_plan_progress_matches_overview_card(session) -> None:
    """Сводка доски — тот же агрегат открытых планов, что и карточка «Обзора»."""
    fx = await build_operation_route(
        session, sku="OV-S", stages=[("Участок Дск", "production", ["S_OP"])]
    )
    section = fx["sections"][0]
    completed = await _add_task(session, fx, WorkTaskStatus.completed)
    skipped = await _add_task(session, fx, WorkTaskStatus.skipped)
    open_task = await _add_task(session, fx, WorkTaskStatus.in_progress)
    await _add_good_fact(session, fx, completed, "5")
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[completed, skipped, open_task],
    )

    overview_card = _section_by_id(await get_plant_overview(session), section.id)
    board = await get_section_board(
        session, section_id=section.id, with_plan_progress=True
    )
    progress = board["plan_progress"]

    assert progress["done_percent"] == overview_card["done_percent"] == 66
    assert progress["quantity_total"] == overview_card["quantity_total"] == "30"
    assert progress["quantity_done"] == overview_card["quantity_done"] == "15"
    assert progress["quantity_done_percent"] == 50

    # Без флага внутренние вызывающие не платят за агрегат.
    plain = await get_section_board(session, section_id=section.id)
    assert "plan_progress" not in plain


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
    assert empty_card["quantity_total"] == "0"
    assert empty_card["quantity_done"] == "0"
    assert empty_card["quantity_done_percent"] == 0
    assert empty_card["off_plan_tasks"] == 0
    assert empty_card["off_plan_quantity"] == "0"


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


async def test_off_plan_task_is_not_counted_in_shares(session) -> None:
    """Открытое задание без дневного плана — отдельный срез, доли не двигает."""
    fx = await build_operation_route(
        session, sku="OV-NP", stages=[("Участок НП", "production", ["NP_OP"])]
    )
    section = fx["sections"][0]
    # Фикстура уже даёт открытое задание на 100 шт., которого нет в плане.

    overview = await get_plant_overview(session)
    card = _section_by_id(overview, section.id)

    assert card["off_plan_tasks"] == 1
    assert card["off_plan_quantity"] == "100"
    # В доли внеплановое не входит: планов и позиций нет.
    assert card["open_plans"] == 0
    assert card["items_total"] == 0
    assert card["done_percent"] == 0
    assert card["quantity_total"] == "0"
    assert overview["plant"]["off_plan_tasks"] == 1
    assert overview["plant"]["off_plan_quantity"] == "100"


async def test_task_in_open_plan_is_not_off_plan(session) -> None:
    fx = await build_operation_route(
        session, sku="OV-IP", stages=[("Участок ИП", "production", ["IP_OP"])]
    )
    section = fx["sections"][0]
    plan_task = fx["tasks"][0]
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[plan_task],
    )

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert card["items_total"] == 1
    assert card["off_plan_tasks"] == 0
    assert card["off_plan_quantity"] == "0"


async def test_closed_off_plan_tasks_are_not_counted(session) -> None:
    fx = await build_operation_route(
        session, sku="OV-NC", stages=[("Участок НЗ", "production", ["NC_OP"])]
    )
    section = fx["sections"][0]
    fx["tasks"][0].status = WorkTaskStatus.completed
    await _add_task(session, fx, WorkTaskStatus.cancelled)
    await _add_task(session, fx, WorkTaskStatus.skipped)
    await session.flush()

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert card["off_plan_tasks"] == 0
    assert card["off_plan_quantity"] == "0"


async def test_off_plan_task_of_deleted_position_is_not_counted(session) -> None:
    fx = await build_operation_route(
        session, sku="OV-NODATA", stages=[("Участок НД", "production", ["NODATA_OP"])]
    )
    section = fx["sections"][0]
    fx["position"].deleted_at = datetime.now(UTC)
    await session.flush()

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert card["off_plan_tasks"] == 0
    assert card["off_plan_quantity"] == "0"


async def test_warehouse_is_not_off_plan_and_plant_equals_cards(
    session,
) -> None:
    """Склад не входит в срез; плитка завода — ровно сумма производственных карточек."""
    fx = await build_operation_route(
        session, sku="OV-NW", stages=[("Участок НВ", "production", ["NW_OP"])]
    )
    section = fx["sections"][0]
    warehouse = Section(
        code="OV-NW-WH", name="Склад НВ", type="wip_stock", is_active=True, sort_order=0
    )
    session.add(warehouse)
    await session.flush()
    session.add(
        WorkTask(
            section_plan_line_id=fx["plan_lines"][0].id,
            section_id=warehouse.id,
            product_id=fx["product"].id,
            route_stage_id=fx["plan_lines"][0].route_stage_id,
            planned_quantity=Decimal(500),
            status=WorkTaskStatus.in_progress,
        )
    )
    await session.flush()

    overview = await get_plant_overview(session)
    card = _section_by_id(overview, section.id)

    assert card["off_plan_tasks"] == 1
    assert card["off_plan_quantity"] == "100"
    # Плитка завода — сумма карточек, и по числу заданий, и по количеству.
    assert overview["plant"]["off_plan_tasks"] == sum(
        item["off_plan_tasks"] for item in overview["sections"]
    )
    assert overview["plant"]["off_plan_quantity"] == str(
        sum(Decimal(item["off_plan_quantity"]) for item in overview["sections"])
    )


async def test_off_plan_does_not_change_share_numbers(session) -> None:
    """Внеплановые штуки не попадают ни в знаменатель, ни в числитель доли."""
    fx = await build_operation_route(
        session, sku="OV-NS", stages=[("Участок НС", "production", ["NS_OP"])]
    )
    section = fx["sections"][0]
    plan_open = fx["tasks"][0]
    done = await _add_task(session, fx, WorkTaskStatus.completed)
    await _add_task(
        session, fx, WorkTaskStatus.in_progress, planned_quantity=Decimal(999)
    )
    await _add_good_fact(session, fx, done, "5")
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[plan_open, done],
    )

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert card["items_total"] == 2
    assert card["items_done"] == 1
    assert card["done_percent"] == 50
    # 100 плана + 10 закрытого задания; 999 вне плана — только в off_plan.
    assert card["quantity_total"] == "110"
    assert card["quantity_done"] == "5"
    assert card["off_plan_tasks"] == 1
    assert card["off_plan_quantity"] == "999"


async def test_empty_overview_has_zero_off_plan(session) -> None:
    overview = await get_plant_overview(session)

    assert overview["sections"] == []
    assert overview["plant"]["off_plan_tasks"] == 0
    assert overview["plant"]["off_plan_quantity"] == "0"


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
    session, monkeypatch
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
    _patch_ready(
        monkeypatch,
        [_ready_item(task_id=task.id, section=warehouse, next_section=section)],
    )

    overview = await get_plant_overview(session)
    codes = {card["section_code"] for card in overview["sections"]}

    assert "OV-F-01" in codes
    assert "OV-WH" not in codes
    pair = overview["transfer_pairs"][0]
    assert pair["from_section_name"] == "Склад ОВ"
    assert pair["to_section_name"] == "Участок Е"
    assert pair["transfers_count"] == 1
    assert pair["transfers_quantity"] == "10"
    assert overview["plant"]["transfers_ready"] == 1
    assert _section_by_id(overview, section.id)["incoming_transfers"] == 1


async def test_transfer_pairs_group_by_direction_and_sort_desc(
    session, monkeypatch
) -> None:
    first = await build_operation_route(
        session, sku="OV-G", stages=[("Участок Ж", "production", ["G_OP"])]
    )
    second = await build_operation_route(
        session, sku="OV-H", stages=[("Участок З", "production", ["H_OP"])]
    )
    from_section = first["sections"][0]
    to_section = second["sections"][0]
    items = [
        _ready_item(
            task_id=second["tasks"][0].id,
            section=from_section,
            next_section=to_section,
        )
        for _ in range(3)
    ] + [
        _ready_item(
            task_id=first["tasks"][0].id,
            section=to_section,
            next_section=from_section,
        )
    ]
    _patch_ready(monkeypatch, items)

    overview = await get_plant_overview(session)

    assert [pair["transfers_count"] for pair in overview["transfer_pairs"]] == [3, 1]
    assert [pair["transfers_quantity"] for pair in overview["transfer_pairs"]] == ["30", "10"]
    assert overview["plant"]["transfers_ready"] == 4
    assert overview["plant"]["transfer_pairs_count"] == 2
    assert overview["plant"]["open_plans"] == 0
    assert _section_by_id(overview, to_section.id)["incoming_transfers"] == 3
    assert _section_by_id(overview, from_section.id)["incoming_transfers"] == 1


async def test_top_tasks_are_three_largest_of_open_plans(session) -> None:
    """Крупнейшие задания участка — три по плану из открытых планов, без доски."""
    fx = await build_operation_route(
        session, sku="OV-TOP", stages=[("Участок Топ", "production", ["TOP_OP"])]
    )
    section = fx["sections"][0]

    small = await _add_task(session, fx, WorkTaskStatus.in_progress, planned_quantity=Decimal(5))
    mid = await _add_task(session, fx, WorkTaskStatus.partially_completed, planned_quantity=Decimal(50))
    big = await _add_task(session, fx, WorkTaskStatus.in_progress, planned_quantity=Decimal(500))
    huge = await _add_task(session, fx, WorkTaskStatus.completed, planned_quantity=Decimal(5000))
    # Задание вне дневного плана в список не попадает, даже если оно больше.
    await _add_task(session, fx, WorkTaskStatus.in_progress, planned_quantity=Decimal(9999))
    await _add_good_fact(session, fx, mid, "10")
    await _add_good_fact(session, fx, huge, "5000")
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[small, mid, big, huge],
    )

    card = _section_by_id(await get_plant_overview(session), section.id)

    assert [task["planned_quantity"] for task in card["top_tasks"]] == [
        "5000",
        "500",
        "50",
    ]
    assert [task["product_sku"] for task in card["top_tasks"]] == ["OV-TOP", "OV-TOP", "OV-TOP"]
    # Готовое считается тем же правилом, что и доля участка: факт, не больше плана.
    assert [task["completed_quantity"] for task in card["top_tasks"]] == [
        "5000",
        "0",
        "10",
    ]


async def test_section_without_plans_has_empty_top_tasks(session) -> None:
    empty = Section(
        code="OV-TOP-EMPTY",
        name="Пустой топ",
        type="production",
        is_active=True,
        sort_order=101,
    )
    session.add(empty)
    await session.flush()

    card = _section_by_id(await get_plant_overview(session), empty.id)

    assert card["top_tasks"] == []


async def test_endpoint_serializes_overview_payload(client, session) -> None:
    """Ручка отдаёт модель, а не сырой dict: дата плана — ISO-строка, поля на месте."""
    fx = await build_operation_route(
        session, sku="OV-API", stages=[("Участок API", "production", ["API_OP"])]
    )
    section = fx["sections"][0]
    done = await _add_task(session, fx, WorkTaskStatus.completed)
    open_task = await _add_task(session, fx, WorkTaskStatus.in_progress)
    await _add_good_fact(session, fx, done, "4")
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
        "quantity_total",
        "quantity_done",
        "quantity_done_percent",
        "in_progress_tasks",
        "waiting_tasks",
        "transfers_ready",
        "transfer_pairs_count",
        "off_plan_tasks",
        "off_plan_quantity",
    }
    card = next(
        item for item in payload["sections"] if item["section_id"] == section.id
    )
    assert card["items_total"] == 2
    assert card["items_done"] == 1
    assert card["done_percent"] == 50
    assert card["quantity_total"] == "20"
    assert card["quantity_done"] == "4"
    assert card["quantity_done_percent"] == 20
    # Задание фикстуры в план не входит — это отдельный срез карточки.
    assert card["off_plan_tasks"] == 1
    assert card["off_plan_quantity"] == "100"
    assert payload["plant"]["quantity_total"] == "20"
    assert payload["plant"]["quantity_done"] == "4"
    assert payload["plant"]["quantity_done_percent"] == 20
    assert payload["plant"]["off_plan_tasks"] == 1
    assert payload["plant"]["off_plan_quantity"] == "100"
    # Крупнейшие задания едут в карточке участка: артикул и штуки.
    assert len(card["top_tasks"]) == 2
    assert set(card["top_tasks"][0]) == {
        "task_id",
        "product_sku",
        "planned_quantity",
        "completed_quantity",
    }


async def test_board_endpoint_serializes_required_plan_progress(client, session) -> None:
    """Доска отдаёт модель: ``plan_progress`` обязателен и всегда в ответе."""
    fx = await build_operation_route(
        session, sku="OV-BAPI", stages=[("Участок ДАПИ", "production", ["BAPI_OP"])]
    )
    section = fx["sections"][0]
    done = await _add_task(session, fx, WorkTaskStatus.completed)
    open_task = await _add_task(session, fx, WorkTaskStatus.in_progress)
    await _add_good_fact(session, fx, done, "5")
    await _add_plan(
        session,
        section_id=section.id,
        user_id=fx["user"].id,
        plan_date=datetime.now(UTC).date(),
        tasks=[done, open_task],
    )

    response = await client.get(f"/api/shopfloor/sections/{section.id}/board")

    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload["available_operations"], list)
    assert set(payload["plan_progress"]) == {
        "open_plans",
        "items_total",
        "items_done",
        "items_cancelled",
        "done_percent",
        "quantity_total",
        "quantity_done",
        "quantity_done_percent",
    }
    assert payload["plan_progress"]["quantity_done"] == "5"
    assert payload["plan_progress"]["quantity_done_percent"] == 25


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
