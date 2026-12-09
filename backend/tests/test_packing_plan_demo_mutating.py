"""Мутирующие тесты среза демо-сидера «Участков» — отдельно от read-only контракта.

Модуль намеренно отделён от ``test_packing_plan_demo_seeder.py``: там срез
только читается (module-scope фикстура — общее состояние модуля, тесты не должны
его мутировать, иначе результат зависит от порядка в файле), а здесь живут
тесты, которые срез реально меняют: повторный прогон сида, прод-защита на входе,
отказ ``--keep`` поверх загруженного демо (T-11), первый сид ``--keep`` на БД без
демо (T-11) и сценарий «незакрытую позицию можно взять в работу» — approve →
release → выдача (T-10).

Здесь своя module-scope фикстура среза (тот же паттерн, что у
``test_lamination_plan_demo_seeder.py``: свой seed-вызов в модуле), поэтому
мутация в этом модуле не ломает read-only проверки соседнего файла, а порядок
тестов внутри модуля не важен: каждый тест либо пересобирает срез сам, либо
работает с тем срезом, что посадила фикстура модуля, без зависимости от того,
что прошлые тесты уже успели выпустить.

Прогон: ``npm run test:pytest:full -- tests/test_packing_plan_demo_mutating.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from app.api.routes.production_planning import _ensure_task_issued_via_transfer
from app.core.config import settings
from app.models.daily_plan import DailyPlan, DailyPlanItem
from app.models.internal_plan import SectionPlanLine
from app.models.product import Product
from app.models.production_plan import PlanPosition, PlanPositionStatus, ProductionPlan
from app.models.release_batch import ReleaseBatchType
from app.models.user import User
from app.models.work_task import WorkTask, WorkTaskStatus
from app.seeds.run_seed import run_full_seed
from app.seeds.seeders.packing_plan_demo_seeder import seed_packing_plan_demo
from app.services.daily_plan_service import TERMINAL_TASK_STATUSES
from app.services.plan_generation import create_release_batch, release_batch
from app.services.plan_position_hanger import position_dimensions_for_task
from app.services.production_plan_service import approve_plan_position
from app.stock.models import StockBalance
from app.stock.services import StockProjectionManager
from app.transfers.issue_service import execute_issue
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests import dbcleaner
from tests.helpers.packing_demo import (
    DEMO_SLICE_ROWS,
    DEMO_STAGE_SLICE_ROWS,
    _balance_at_key,
    _count,
    _demo_sections,
    _fold_rows,
    _opening_rows,
    _route_source_section_id,
    _slice_positions,
)

#: Срез фикстуры этого модуля закоммичен один раз на модуль — dbcleaner'у тут
#: откатывать нечего (`Null`).
DB_STRATEGY = dbcleaner.STRATEGY_NULL

#: Дневная панель участка: девять дней истории, до двух карточек на дату
#: (тот же контракт, что в read-only модуле).
DAILY_PLANS_PER_SECTION = 12


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def demo_seed(cleaner: dbcleaner.Cleaner) -> dict:
    """Единственный тяжёлый прогон на модуль: доменный путь на срезе фикстуры.

    Сессия фикстуры коммитит по-настоящему (без внешней транзакции), поэтому
    данные видны читающим сессиям тестов. `STRATEGY_NULL` — срез живёт до
    конца модуля и ничем не откатывается: это `WithSetup` dbcleaner, а не
    данные отдельного теста.
    """
    async with cleaner.session() as db:
        await run_full_seed(db, force=True)
        return await seed_packing_plan_demo(
            db,
            reset=True,
            run_route=True,
            rows=DEMO_SLICE_ROWS,
            prep_stage_rows=DEMO_STAGE_SLICE_ROWS,
            lamination_rows=(),
        )


@pytest_asyncio.fixture
async def demo_db(cleaner: dbcleaner.Cleaner) -> AsyncSession:
    """Сессия теста к засеянному срезу (своё соединение, свой цикл)."""
    async with cleaner.session() as db:
        yield db


# ─── 1. Повторный прогон заменяет набор дневных планов ──────────────────────


@pytest.mark.slow
@pytest.mark.asyncio
async def test_slice_daily_plans_and_rerun_replaces(demo_seed: dict, demo_db: AsyncSession) -> None:
    """Дневные планы собираются из всех заданий среза, кроме отменённых: в
    открытом плане есть и закрытые позиции, поэтому «Обзор» показывает процент.
    Повторный прогон заменяет набор, не наслаивая второй."""

    def expected_plan_count(planned: int) -> int:
        if planned <= 1:
            return planned
        return min(DAILY_PLANS_PER_SECTION, planned // 2)

    first = demo_seed
    plans = list((await demo_db.scalars(select(DailyPlan))).all())
    expected_plans = {
        code: expected_plan_count(entry["planned"])
        for code, entry in first["tasks_by_section"].items()
    }
    assert len(plans) == first["daily_plans"] == sum(expected_plans.values())

    all_statuses: set[WorkTaskStatus] = set()
    sections = await _demo_sections(demo_db)
    for code, section in sections.items():
        section_plans = [plan for plan in plans if plan.section_id == section.id]
        assert len(section_plans) == expected_plans[code], f"участок {code}: {len(section_plans)} карточек"
        section_items = 0
        for plan in section_plans:
            task_ids = (
                await demo_db.scalars(
                    select(DailyPlanItem.work_task_id).where(DailyPlanItem.daily_plan_id == plan.id)
                )
            ).all()
            assert task_ids, f"карточка участка {code} осталась без заданий"
            if first["tasks_by_section"][code]["planned"] >= 2:
                assert len(task_ids) >= 2, f"карточка участка {code} из одной позиции не покажет процент"
            rows = (
                await demo_db.execute(
                    select(WorkTask.section_id, WorkTask.status).where(WorkTask.id.in_(task_ids))
                )
            ).all()
            assert {row.section_id for row in rows} == {section.id}, (
                f"в план участка {code} попало чужое задание"
            )
            all_statuses.update(row.status for row in rows)
            section_items += len(task_ids)
        assert section_items == first["tasks_by_section"][code]["planned"]

    assert WorkTaskStatus.completed in all_statuses, "в планах нет ни одного выполненного задания"
    assert any(status not in TERMINAL_TASK_STATUSES for status in all_statuses), (
        "в планах нет открытых заданий — процент снова был бы 0"
    )

    items = await _count(demo_db, DailyPlanItem)
    distinct = await demo_db.scalar(select(func.count(func.distinct(DailyPlanItem.work_task_id))))
    assert items == distinct == sum(
        entry["planned"] for entry in first["tasks_by_section"].values()
    )

    # Второй прогон тех же срезов: тот же набор, без второго датасета.
    second = await seed_packing_plan_demo(
        demo_db,
        reset=True,
        run_route=True,
        rows=DEMO_SLICE_ROWS,
        prep_stage_rows=DEMO_STAGE_SLICE_ROWS,
        lamination_rows=(),
    )
    assert second["positions"] == first["positions"]
    assert second["positions_by_status"] == first["positions_by_status"]
    assert second["tasks_by_section"] == first["tasks_by_section"]
    assert second["daily_plans"] == first["daily_plans"]
    assert second["route_progress"] == first["route_progress"]
    assert second["cleared_daily_plans"] == first["daily_plans"], "прежние карточки не снесены"
    assert second["products"] == 0, "артикулы пересозданы вместо upsert"
    assert second["product_pairs"] == 0, "пары пересозданы вместо upsert"

    skus = [str(row["sku"]) for row in DEMO_SLICE_ROWS + DEMO_STAGE_SLICE_ROWS]
    assert await _count(demo_db, ProductionPlan) == 2
    # Позиция на группу строк, а не на строку (ADR-0003): распил — одна позиция.
    assert await _count(demo_db, PlanPosition) == len(
        _fold_rows(DEMO_SLICE_ROWS)
    ) + len(_fold_rows(DEMO_STAGE_SLICE_ROWS))
    assert await _count(demo_db, DailyPlan) == first["daily_plans"]
    assert await _count(demo_db, Product, Product.sku.in_(skus)) == len(set(skus))


# ─── 2. Запрет запуска в прод-окружении ──────────────────────────────────────


@pytest.mark.parametrize("env_value", ["prod", "production", "PROD", " prod "])
@pytest.mark.asyncio
async def test_demo_seed_refuses_to_run_in_prod_env(demo_db: AsyncSession, monkeypatch, env_value: str) -> None:
    """Сид сносит планы, задания и проводки: на проде он обязан отказать, а ENV
    приходит из переменной окружения и пишется с любым регистром."""
    monkeypatch.setattr(settings, "ENV", env_value)
    with pytest.raises(RuntimeError, match="Демо-сид упаковочного плана запрещён"):
        await seed_packing_plan_demo(
            demo_db,
            reset=True,
            run_route=True,
            rows=DEMO_SLICE_ROWS,
            prep_stage_rows=DEMO_STAGE_SLICE_ROWS,
            lamination_rows=(),
        )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_slice_prod_guard_fires_before_any_write(
    demo_seed: dict, demo_db: AsyncSession, monkeypatch
) -> None:
    """Проверка окружения — до сноса: под продом засеянный срез должен остаться
    нетронутым (числа строк до и после совпадают)."""
    _ = demo_seed
    models = (ProductionPlan, PlanPosition, WorkTask, DailyPlan, DailyPlanItem, Product)
    before = [await _count(demo_db, model) for model in models]

    monkeypatch.setattr(settings, "ENV", "production")
    with pytest.raises(RuntimeError, match="Демо-сид упаковочного плана запрещён"):
        await seed_packing_plan_demo(
            demo_db,
            reset=True,
            run_route=True,
            rows=DEMO_SLICE_ROWS,
            prep_stage_rows=DEMO_STAGE_SLICE_ROWS,
            lamination_rows=(),
        )

    after = [await _count(demo_db, model) for model in models]
    assert after == before, "прод-защита сработала не на входе: демо-данные уже тронуты"
    assert before[3] > 0, "у среза не оказалось дневных планов"


# ─── 3. T-11: --keep не дублирует уже засеянное демо ────────────────────────


@pytest.mark.slow
@pytest.mark.asyncio
async def test_keep_refuses_when_demo_already_seeded(
    demo_seed: dict, demo_db: AsyncSession
) -> None:
    """Повторный ``reset=False`` поверх засеянного среза — громкий отказ, а не дубль (T-11).

    B6 доказал обратное на текущем коде: каждый ``--keep`` линейно плодил
    планы/позиции/задачи/дневные планы и остатки. Отказ обязан случиться до
    любых записей: счётчики планов, позиций, заданий, дневных планов и
    остатков после вызова не меняются.
    """
    _ = demo_seed
    models = (ProductionPlan, PlanPosition, WorkTask, DailyPlan, DailyPlanItem, StockBalance)
    before = [await _count(demo_db, model) for model in models]
    assert before[0] > 0 and before[2] > 0 and before[5] > 0, "срез не засеян — проверять нечего"

    with pytest.raises(RuntimeError, match="уже загружено на этой БД"):
        await seed_packing_plan_demo(
            demo_db,
            reset=False,
            run_route=True,
            rows=DEMO_SLICE_ROWS,
            prep_stage_rows=DEMO_STAGE_SLICE_ROWS,
            lamination_rows=(),
        )

    after = [await _count(demo_db, model) for model in models]
    assert after == before, "отказ --keep сработал не на входе: данные уже тронуты (дубль?)"


# ─── 4. T-10: незакрытую позицию можно взять в работу ───────────────────────


@pytest.mark.slow
@pytest.mark.asyncio
async def test_pending_positions_can_be_approved_released_and_issued(
    demo_seed: dict, demo_db: AsyncSession
) -> None:
    """Сценарий B5: draft/approved позиция после approve→release выдаётся
    первой задаче обоими путями выдачи, а остаток склада-источника падает на
    предъявленное количество (T-10).

    Тест мутирует срез этого модуля (approve/release/выдача настоящие), поэтому
    живёт здесь, а не в read-only модуле: проверки незакрытых позиций там
    читают срез до релиза, и порядок тестов между модулями не должен влиять на
    результат. Путь A — ``_ensure_task_issued_via_transfer`` (сидер/manual-pass),
    путь B — UI ``execute_issue``; каждый идёт по своей позиции, потому что
    первая выдача уже списывает предъявленное количество.
    """
    _ = demo_seed
    actor_id = await demo_db.scalar(select(User.id).order_by(User.id).limit(1))
    assert actor_id is not None, "в срезе нет пользователя-актёра"
    positions = await _slice_positions(demo_db, 0)

    def _pending(sku: str, status: PlanPositionStatus) -> PlanPosition:
        matches = [
            position
            for position in positions
            if position.source_sku == sku and position.status == status
        ]
        assert len(matches) == 1, f"{sku} в статусе {status.value}: позиций {len(matches)}"
        return matches[0]

    async def _approve_and_release(position: PlanPosition) -> tuple[WorkTask, SectionPlanLine]:
        if position.status == PlanPositionStatus.draft:
            await approve_plan_position(
                demo_db,
                position.production_plan_id,
                position.id,
                force=True,
                reason="T-10: регресс выдачи незакрытой позиции",
            )
        batch = await create_release_batch(
            demo_db,
            production_plan_id=position.production_plan_id,
            positions=[
                {"plan_position_id": position.id, "release_quantity": str(position.quantity)}
            ],
            batch_type=ReleaseBatchType.manual,
            name="T-10: регресс выдачи pending-позиции",
        )
        await release_batch(demo_db, int(batch["id"]))
        await demo_db.commit()
        row = (
            await demo_db.execute(
                select(WorkTask, SectionPlanLine)
                .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
                .where(SectionPlanLine.plan_position_id == position.id)
                .order_by(SectionPlanLine.sequence)
                .limit(1)
            )
        ).first()
        assert row is not None, f"{position.source_sku}: релиз не создал заданий"
        return row[0], row[1]

    async def _source_balance(position: PlanPosition) -> Decimal:
        return await _balance_at_key(
            demo_db,
            product_id=position.product_id,
            section_id=await _route_source_section_id(demo_db, position),
            dimensions=position_dimensions_for_task(position),
            completed_operations=[],
        )

    def _expected_quantity(position: PlanPosition) -> Decimal:
        return Decimal(
            str(position.input_quantity if position.input_quantity is not None else position.quantity)
        )

    # Путь A: draft → approve → release → _ensure_task_issued_via_transfer.
    via_transfer = _pending("ЮП-460", PlanPositionStatus.draft)
    task, line = await _approve_and_release(via_transfer)
    assert task.planned_quantity == _expected_quantity(via_transfer), (
        f"{via_transfer.source_sku}: первая задача запланирована на "
        f"{task.planned_quantity} при входном количестве {_expected_quantity(via_transfer)}"
    )
    before = await _source_balance(via_transfer)
    assert before >= task.planned_quantity, (
        f"{via_transfer.source_sku}: на складе-источнике {before} при плане задачи "
        f"{task.planned_quantity}"
    )
    now = datetime.now(UTC)
    await _ensure_task_issued_via_transfer(
        demo_db,
        task=task,
        line=line,
        quantity=task.planned_quantity,
        prev_task=None,
        actor_id=actor_id,
        comment="T-10: регресс выдачи pending-позиции",
        source_ref="T-10-test",
        operation_key=f"t10-transfer:{task.id}",
        executor_user_id=actor_id,
        performed_at=now,
        accounted_at=now,
    )
    await demo_db.commit()
    cache = await StockProjectionManager().get_task_cache(demo_db, task.id)
    assert Decimal(str(cache["issued_quantity"])) == task.planned_quantity, (
        f"{via_transfer.source_sku}: выдача не дошла до первой задачи: {cache}"
    )
    after = await _source_balance(via_transfer)
    assert before - after == task.planned_quantity, (
        f"{via_transfer.source_sku}: склад-источник изменился на {before - after} "
        f"при предъявленных {task.planned_quantity}"
    )

    # Путь B: approved → release → UI execute_issue.
    via_issue = _pending("ЮП-3485", PlanPositionStatus.approved)
    assert via_issue.product_id is not None, f"{via_issue.source_sku}: нет артикула"
    task, _line = await _approve_and_release(via_issue)
    assert task.planned_quantity == _expected_quantity(via_issue), (
        f"{via_issue.source_sku}: первая задача запланирована на "
        f"{task.planned_quantity} при входном количестве {_expected_quantity(via_issue)}"
    )
    before = await _source_balance(via_issue)
    assert before >= task.planned_quantity, (
        f"{via_issue.source_sku}: на складе-источнике {before} при плане задачи "
        f"{task.planned_quantity}"
    )
    result = await execute_issue(
        demo_db,
        position=await demo_db.get(PlanPosition, via_issue.id),  # type: ignore[arg-type]
        product_id=via_issue.product_id,
        required=task.planned_quantity,
        actor_id=actor_id,
        idempotency_key=f"t10-issue:{task.id}",
    )
    await demo_db.commit()
    assert result["collected"] == task.planned_quantity, (
        f"{via_issue.source_sku}: UI-выдача собрала {result['collected']} "
        f"при предъявленных {task.planned_quantity} (дефицит {result['deficit']})"
    )
    assert result["deficit"] == 0
    after = await _source_balance(via_issue)
    assert before - after == task.planned_quantity, (
        f"{via_issue.source_sku}: склад-источник изменился на {before - after} "
        f"при предъявленных {task.planned_quantity}"
    )


# ─── 5. T-11: --keep как первый сид на БД без демо ───────────────────────────


@pytest.mark.slow
@pytest.mark.asyncio
async def test_keep_first_seed_on_db_without_demo_passes(demo_db: AsyncSession) -> None:
    """``--keep`` (``reset=False``) на БД без демо — первый сид, он обязан пройти (T-11).

    Тест мутирует срез целиком: сначала оперативка сносится тем же путём,
    что и ``reset=True`` в сидере (``run_full_seed(force=True)`` плюс дневные
    планы — их ``clear_generated_production_data`` не трогает), и отсутствие
    демо-планов проверяется явно, а не предполагается по порядку. После этого
    ``reset=False`` — первый сид: guard молчит, срез собирается как обычно.
    Поэтому тест живёт в этом модуле: порядок тестов между модулями не важен.
    """
    await run_full_seed(demo_db, force=True)
    await demo_db.execute(delete(DailyPlan))
    await demo_db.commit()
    assert await _count(demo_db, ProductionPlan) == 0, "на БД остались демо-планы — не чистый старт"

    stats = await seed_packing_plan_demo(
        demo_db,
        reset=False,
        run_route=True,
        rows=DEMO_SLICE_ROWS,
        prep_stage_rows=DEMO_STAGE_SLICE_ROWS,
        lamination_rows=(),
    )
    assert stats["positions"] == len(_opening_rows(DEMO_SLICE_ROWS)) + len(
        _opening_rows(DEMO_STAGE_SLICE_ROWS)
    )
    assert len(stats["production_plan_ids"]) == 2
    assert stats["route_progress"]["skipped"] == []
    assert await _count(demo_db, ProductionPlan) == 2
