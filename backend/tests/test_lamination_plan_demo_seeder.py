"""Демо «Плана ламинации» (#491): 20 строк, 12 карточек, остатки и маршрут.

Модуль намеренно отделён от ``test_packing_plan_demo_seeder.py``: там срез
упаковочного и подготовительного планов, здесь — третий план целиком, потому
что его контракт другой (12 карточек, пред-сид сырья, четыре производственных
этапа). Один тяжёлый прогон на модуль, проверки — по свойствам.

Запуск: ``npm run test:pytest:full -- tests/test_lamination_plan_demo_seeder.py``.
"""

from __future__ import annotations

from collections import Counter
from decimal import Decimal

import pytest
import pytest_asyncio
from app.models.daily_plan import DailyPlan, DailyPlanItem
from app.models.internal_plan import SectionPlanLine
from app.models.product import ProcessingFlag, Product, ProductLength
from app.models.production_plan import PlanPosition, ProductionPlan
from app.models.route import RouteOperation, RouteStage
from app.models.section import Section
from app.models.work_task import WorkTask, WorkTaskStatus
from app.seeds.run_seed import run_full_seed
from app.seeds.seeders.packing_plan_demo_seeder import (
    DEMO_LAMINATION_SECTION_CODE,
    LAMINATION_PLAN_ROWS,
    _lamination_stock_totals,
    seed_packing_plan_demo,
)
from app.services.daily_plan_service import TERMINAL_TASK_STATUSES
from app.stock import QualityState
from app.stock.models import StockBalance
from app.stock.services import (
    StockProjectionManager,
    completed_operations_match_clause,
    dimensions_match_clause,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests import dbcleaner

DB_STRATEGY = dbcleaner.STRATEGY_NULL

CARDS = {
    "60",
    "70",
    "72",
    "80",
    "110",
    "120",
    "314",
    "318",
    "664",
    "2212",
    "3326",
    "3414",
}
ACTIVE_STATUSES = frozenset(
    {
        WorkTaskStatus.ready,
        WorkTaskStatus.in_progress,
        WorkTaskStatus.partially_completed,
    }
)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def lamination_seed(cleaner: dbcleaner.Cleaner) -> dict:
    async with cleaner.session() as db:
        await run_full_seed(db, force=True)
        return await seed_packing_plan_demo(
            db,
            reset=True,
            run_route=True,
            rows=(),
            prep_stage_rows=(),
            lamination_rows=LAMINATION_PLAN_ROWS,
        )


@pytest_asyncio.fixture
async def lamination_db(cleaner: dbcleaner.Cleaner):
    async with cleaner.session() as db:
        yield db


async def _count(session: AsyncSession, model, *where) -> int:
    statement = select(func.count()).select_from(model)
    for clause in where:
        statement = statement.where(clause)
    return await session.scalar(statement) or 0


async def _positions(session: AsyncSession) -> list[PlanPosition]:
    return list(
        (
            await session.scalars(
                select(PlanPosition).order_by(PlanPosition.source_row_number)
            )
        ).all()
    )


async def test_plan_has_twenty_positions_on_twelve_cards(
    lamination_seed: dict, lamination_db: AsyncSession
) -> None:
    assert lamination_seed["positions"] == 20
    assert await _count(lamination_db, ProductionPlan) == 1
    positions = await _positions(lamination_db)
    assert len(positions) == 20
    assert {position.source_sku for position in positions} == CARDS
    assert {position.source_sku for position in positions} == {
        str(row["sku"]) for row in LAMINATION_PLAN_ROWS
    }
    assert lamination_seed["route_progress"]["skipped"] == []


async def test_tasks_cover_every_stage_with_working_states(
    lamination_seed: dict, lamination_db: AsyncSession
) -> None:
    sections = {
        section.code: section
        for section in (
            await lamination_db.scalars(
                select(Section).where(
                    Section.code.in_(["LAMINATION", "DRILLING", "SAWING", "PACKING"])
                )
            )
        ).all()
    }
    # #555: PACKING после пилы создаётся по первому приходу. Прогон
    # останавливает позиции по кругу LAMINATION → DRILLING → SAWING →
    # PACKING; на упаковку попадают индексы 3, 7, 11, 15, 19, а последняя
    # строка — П/ф без упаковки в маршруте. Отсюда 4 задания, не 16.
    expected_total = {"LAMINATION": 20, "DRILLING": 8, "SAWING": 16, "PACKING": 4}
    for code, total in expected_total.items():
        section_id = sections[code].id
        actual = Counter(
            (
                await lamination_db.scalars(
                    select(WorkTask.status).where(WorkTask.section_id == section_id)
                )
            ).all()
        )
        assert sum(actual.values()) == total, f"{code}: заданий {sum(actual.values())}, ждали {total}"
        assert sum(actual.values()) - actual[WorkTaskStatus.waiting_previous] >= 1, (
            f"{code}: ни одно задание не дошло до участка"
        )
        assert sum(actual[status] for status in ACTIVE_STATUSES) >= 1, (
            f"{code}: нет активных заданий"
        )

    lamination_id = sections["LAMINATION"].id
    lamination_statuses = Counter(
        (
            await lamination_db.scalars(
                select(WorkTask.status).where(WorkTask.section_id == lamination_id)
            )
        ).all()
    )
    # На самой ламинации обязательны все три состояния: закрыто (материал ушёл
    # дальше), в работе (частично выполнено) и ждёт (выдано, но не начато).
    assert lamination_statuses[WorkTaskStatus.completed] >= 1
    assert lamination_statuses[WorkTaskStatus.partially_completed] >= 2
    assert lamination_statuses[WorkTaskStatus.in_progress] >= 2
    assert lamination_seed["tasks_by_section"][DEMO_LAMINATION_SECTION_CODE]["total"] == 20


async def test_routes_follow_the_lamination_profile(
    lamination_db: AsyncSession,
) -> None:
    positions = await _positions(lamination_db)
    by_row = {position.source_row_number: position for position in positions}
    for index, row in enumerate(LAMINATION_PLAN_ROWS, start=5):
        position = by_row[index]
        route_sections = list(
            (
                await lamination_db.scalars(
                    select(Section.code)
                    .join(SectionPlanLine, SectionPlanLine.section_id == Section.id)
                    .where(SectionPlanLine.plan_position_id == position.id)
                    .order_by(SectionPlanLine.sequence)
                )
            ).all()
        )
        production = [code for code in route_sections if code in {"LAMINATION", "DRILLING", "SAWING", "PACKING"}]
        assert production[0] == "LAMINATION", f"{row['sku']}: ламинация не первая"
        assert ("DRILLING" in production) == ("сверл" in str(row["operation"]).lower())
        if str(row["kind"]).upper() == "ГП":
            assert "SAWING" in production and "PACKING" in production
        else:
            assert "SAWING" not in production and "PACKING" not in production

        operation = await lamination_db.scalar(
            select(RouteOperation.operation_code)
            .join(RouteStage, RouteStage.id == RouteOperation.route_stage_id)
            .join(Section, Section.id == RouteStage.section_id)
            .join(SectionPlanLine, SectionPlanLine.route_stage_id == RouteStage.id)
            .where(
                SectionPlanLine.plan_position_id == position.id,
                Section.code == "LAMINATION",
            )
        )
        assert operation == row["lam_operation"], f"{row['sku']}: {operation}"


async def test_raw_stock_is_preseeded_and_spent_by_the_route(
    lamination_seed: dict, lamination_db: AsyncSession
) -> None:
    sections = {
        section.code: section
        for section in (
            await lamination_db.scalars(
                select(Section).where(Section.code.in_(["RAW_STOCK", "FINISHED_STOCK"]))
            )
        ).all()
    }
    raw_stock = sections["RAW_STOCK"]
    totals = _lamination_stock_totals(LAMINATION_PLAN_ROWS)
    consumed: dict[tuple[str, int], Decimal] = {}
    for row in LAMINATION_PLAN_ROWS:
        key = (str(row["sku"]), round(float(row["input_length_m"]) * 1000))
        consumed[key] = consumed.get(key, Decimal(0)) + Decimal(str(row["input_quantity"]))

    products = {
        product.sku: product
        for product in (
            await lamination_db.scalars(select(Product).where(Product.sku.in_(CARDS)))
        ).all()
    }
    for (sku, length_mm), total in totals.items():
        balance = await lamination_db.scalar(
            select(func.coalesce(func.sum(StockBalance.balance_qty), 0)).where(
                StockBalance.product_id == products[sku].id,
                StockBalance.location_id == raw_stock.id,
                StockBalance.quality_state == QualityState.GOOD,
                dimensions_match_clause(StockBalance.dimensions, {"length_mm": length_mm}),
                completed_operations_match_clause(StockBalance.completed_operations, []),
            )
        )
        assert Decimal(balance) == total - consumed[(sku, length_mm)], (
            f"{sku}/{length_mm}: остаток {balance}, ожидался {total - consumed[(sku, length_mm)]}"
        )

    # Партии не добирались через MANUAL_IN: пред-сид покрыл план с запасом.
    assert lamination_seed["lamination_raw_stock"]["items"] == len(totals)


async def test_finished_stock_showcase_and_flags(
    lamination_seed: dict, lamination_db: AsyncSession
) -> None:
    assert lamination_seed["lamination_finished_stock"]["items"] == 24
    finished = await lamination_db.scalar(
        select(Section).where(Section.code == "FINISHED_STOCK")
    )
    assert (
        await _count(
            lamination_db,
            StockBalance,
            StockBalance.location_id == finished.id,
            StockBalance.balance_qty == 120,
        )
        == 24
    )
    flag = await lamination_db.scalar(
        select(ProcessingFlag).where(ProcessingFlag.code == "is_laminated")
    )
    flagged = set(
        (
            await lamination_db.scalars(
                select(Product.sku)
                .join(Product.processing_flags)
                .where(ProcessingFlag.id == flag.id)
            )
        ).all()
    )
    assert flagged == CARDS


async def test_lamination_daily_plans_and_70_72_lengths(
    lamination_seed: dict, lamination_db: AsyncSession
) -> None:
    lamination = await lamination_db.scalar(
        select(Section).where(Section.code == "LAMINATION")
    )
    plans = list(
        (
            await lamination_db.scalars(
                select(DailyPlan).where(DailyPlan.section_id == lamination.id)
            )
        ).all()
    )
    assert plans, "у участка ламинации нет дневных планов"
    assert len(plans) <= 12
    item_ids = (
        await lamination_db.scalars(
            select(DailyPlanItem.work_task_id).where(
                DailyPlanItem.daily_plan_id.in_([plan.id for plan in plans])
            )
        )
    ).all()
    statuses = set(
        (await lamination_db.scalars(select(WorkTask.status).where(WorkTask.id.in_(item_ids)))).all()
    )
    assert WorkTaskStatus.completed in statuses, (
        "в дневных планах ламинации нет закрытых заданий — «Обзор» показывал бы 0 %"
    )
    assert statuses - TERMINAL_TASK_STATUSES, "в планах нет открытых заданий"
    assert lamination_seed["daily_plans"] == await _count(lamination_db, DailyPlan)

    for sku in ("70", "72"):
        product = await lamination_db.scalar(select(Product).where(Product.sku == sku))
        primary = await lamination_db.scalar(
            select(ProductLength).where(
                ProductLength.product_id == product.id,
                ProductLength.is_primary.is_(True),
            )
        )
        assert primary is not None and round(float(primary.length_mm)) == 2700
        assert primary.raw_length_mm is not None and round(float(primary.raw_length_mm)) == 2750


@pytest.mark.slow
async def test_no_rejected_before_last_production_task(
    lamination_seed: dict, lamination_db: AsyncSession
) -> None:
    """Брак сидера не должен списываться до последней производственной стадии (T-12).

    Терминальный partial-стоп сидера ставил ~1% брака; когда стоп-стадия не
    последняя производственная, годные уже никогда не доберут план следующей
    задачи (SAWING закрывается по processed-входу), и задача зависает с
    work_left>0 при исчерпанной выдаче. Инвариант: rejected_quantity == 0 на
    всех производственных задачах, кроме последней в маршруте позиции.
    """
    _ = lamination_seed
    positions = await _positions(lamination_db)
    offenders: list[str] = []
    checked = 0
    for index, position in enumerate(positions):
        rows = (
            await lamination_db.execute(
                select(WorkTask, Section)
                .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
                .join(Section, Section.id == WorkTask.section_id)
                .where(
                    SectionPlanLine.plan_position_id == position.id,
                    WorkTask.status != WorkTaskStatus.cancelled,
                )
                .order_by(SectionPlanLine.sequence)
            )
        ).all()
        production = [
            (task, section)
            for task, section in rows
            if section.code in {"LAMINATION", "DRILLING", "SAWING", "PACKING"}
        ]
        for task, section in production[:-1]:
            checked += 1
            cache = await StockProjectionManager().get_task_cache(lamination_db, task.id)
            rejected = Decimal(str(cache["rejected_quantity"]))
            if rejected != 0:
                offenders.append(
                    f"idx{index} {position.source_sku}#pos{position.id} {section.code}: "
                    f"rejected={rejected}"
                )
    assert checked > 0, "ни одной производственной задачи до последней не проверено"
    assert not offenders, "брак до последней производственной стадии: " + "; ".join(offenders)
