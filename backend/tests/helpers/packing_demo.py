"""Общий срез демо-сидера «Участков» и выборки по нему — для обоих модулей тестов.

Read-only проверки среза живут в ``test_packing_plan_demo_seeder.py``, мутирующие
(повторный сид, approve/release/выдача незакрытых позиций) — в
``test_packing_plan_demo_mutating.py`` со своей module-scope фикстурой. Срез строк
и выборки по засеянной БД у них одни и те же, поэтому лежат здесь, а не дублем в
каждом файле: расхождение среза между модулями означало бы, что мутирующие тесты
гоняют другой датасет, чем read-only контракт.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal

from app.models.internal_plan import SectionPlanLine
from app.models.production_plan import PlanPosition, ProductionPlan
from app.models.route import RouteStage
from app.models.section import Section
from app.models.work_task import WorkTask, WorkTaskStatus
from app.seeds.seeders.packing_plan_demo_seeder import (
    ANOD_PAIR_ROWS,
    DEMO_SECTION_CODES,
    LIFECYCLE_RELEASED,
    PACKING_PLAN_ROWS,
    PAIR_ARTICLE_ROWS,
    PENDING_PLAN_ROWS,
    PREP_PLAN_ROWS,
    PREP_STAGE_PLAN_ROWS,
    UNPAIRED_PAIR_ROWS,
    _lifecycle_of,
)
from app.services.route_storage_classifier import (
    is_production_section,
    is_stock_section,
)
from app.stock import QualityState
from app.stock.models import StockBalance
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _demo_sections(session) -> dict[str, Section]:
    """Участки демо по коду; падение здесь = не засеян справочник, а не пустой тест."""
    rows = (
        await session.scalars(select(Section).where(Section.code.in_(DEMO_SECTION_CODES)))
    ).all()
    sections = {section.code: section for section in rows}
    assert set(sections) == set(DEMO_SECTION_CODES), f"не засеяны участки демо: {sorted(sections)}"
    return sections


async def _positions(session, plan_id: int) -> list[PlanPosition]:
    return list(
        (
            await session.scalars(
                select(PlanPosition)
                .where(PlanPosition.production_plan_id == plan_id)
                .order_by(PlanPosition.id)
            )
        ).all()
    )


async def _demo_plans(session) -> list[ProductionPlan]:
    """Оба набора демо-плана в порядке сида: упаковочный, затем подготовительный."""
    return list((await session.scalars(select(ProductionPlan).order_by(ProductionPlan.id))).all())


async def _slice_positions(session, plan_index: int = 0) -> list[PlanPosition]:
    """Позиции среза по индексу набора плана — готовый список для проверок."""
    return await _positions(session, (await _demo_plans(session))[plan_index].id)


async def _route_source_section_id(session: AsyncSession, position: PlanPosition) -> int:
    """Склад-источник первой производственной стадии маршрута позиции.

    Тот же поиск, что у выдачи (``_find_preceding_stock_line`` после релиза):
    последний складской этап маршрута раньше первого производственного.
    Считается из этапов маршрута, а не из ключа пре-сида сидера, — иначе
    проверка остатка повторила бы ошибку сидера (T-10).
    """
    assert position.route_id is not None, f"{position.source_sku}: у позиции нет маршрута"
    stages = list(
        (
            await session.scalars(
                select(RouteStage)
                .where(RouteStage.route_id == position.route_id)
                .order_by(RouteStage.sequence)
            )
        ).all()
    )
    section_ids = {stage.effective_section_id for stage in stages if stage.effective_section_id}
    sections = {
        section.id: section
        for section in (await session.scalars(select(Section).where(Section.id.in_(section_ids)))).all()
    }
    first_production = next(
        index
        for index, stage in enumerate(stages)
        if is_production_section(sections[stage.effective_section_id])  # type: ignore[index]
    )
    for stage in reversed(stages[:first_production]):
        section = sections[stage.effective_section_id]  # type: ignore[index]
        if is_stock_section(section):
            return section.id
    raise AssertionError(f"{position.source_sku}: перед первой стадией нет склада-источника")


async def _balance_at_key(
    session: AsyncSession,
    *,
    product_id: int | None,
    section_id: int,
    dimensions: dict | None,
    completed_operations: list[str] | None,
) -> Decimal:
    """Остаток по полному ключу баланса ``product + section + dims + ops``."""
    rows = (
        await session.scalars(
            select(StockBalance).where(
                StockBalance.product_id == product_id,
                StockBalance.location_id == section_id,
                StockBalance.quality_state == QualityState.GOOD,
            )
        )
    ).all()
    return sum(
        (
            Decimal(str(row.balance_qty))
            for row in rows
            if row.dimensions == dimensions and row.completed_operations == completed_operations
        ),
        Decimal(0),
    )


def _dimensions_key(dimensions: dict | None) -> str:
    """Габарит в виде ключа словаря: JSONB-поля не хешируются, а совпадение по
    значению должно быть точным — остаток другого размера выдаче не подойдёт."""
    return json.dumps(dimensions, sort_keys=True, ensure_ascii=False)


async def _position_production_tasks(
    session, position_id: int
) -> list[tuple[WorkTask, Section]]:
    """Производственные задания позиции в порядке этапов маршрута."""
    rows = (
        await session.execute(
            select(WorkTask, Section)
            .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
            .join(Section, Section.id == WorkTask.section_id)
            .where(
                SectionPlanLine.plan_position_id == position_id,
                WorkTask.status != WorkTaskStatus.cancelled,
            )
            .order_by(SectionPlanLine.sequence)
        )
    ).all()
    return [
        (task, section) for task, section in rows if is_production_section(section)
    ]


async def _count(session, model, *where) -> int:
    statement = select(func.count()).select_from(model)
    for clause in where:
        statement = statement.where(clause)
    return await session.scalar(statement) or 0


def _fold_rows(rows: Sequence[Mapping[str, object]]) -> list[list[Mapping[str, object]]]:
    """Свернуть строки листа в группы — так же, как это делает импорт (ADR-0003).

    Единица импорта — группа строк с объединённой ячейкой входа, а не строка:
    открывающая строка задаёт вход, а каждая следующая без своего входного
    количества становится ещё одним выходом той же позиции. Признак
    продолжения — ``input_continuation``, ровно тот же, что и в сидере.
    """
    groups: list[list[Mapping[str, object]]] = []
    for row in rows:
        if row.get("input_continuation") and groups:
            groups[-1].append(row)
        else:
            groups.append([row])
    return groups


def _opening_rows(rows: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Открывающая строка каждой группы: позиция импорта создаётся ею."""
    return [group[0] for group in _fold_rows(rows)]


#: Срез фикстуры первого плана: строки, покрывающие все виды строк —
#: сверловку, пресс (гребёнку), дробеструй, базовую упаковочную группу (пилу),
#: повтор артикула, пару анодирования, обе пары артикулов, оба незакрытых
#: состояния и непарный вариант пары. Полный датасет (107 строк) в тестах не
#: гоняется: форму защищают DB-free проверки, а доменный путь — импорт →
#: approve → release → маршрут → задания → дневные планы — срез. Порядок строк
#: внутри блока подготовки — контракт: тройка «сверловка → пресс → дробеструй»
#: расходится по участкам круговым разбором, а повторный артикул встаёт
#: четвёртым и снова попадает на сверловку — отдельным заданием.
DEMO_SLICE_ROWS: tuple[dict[str, object], ...] = (
    PREP_PLAN_ROWS[0],  # ALS1288, «сверло» → DRILLING
    PREP_PLAN_ROWS[4],  # АТ-6324, «гребенка» → PRESSING / PRESS_COMB
    PREP_PLAN_ROWS[2],  # ALS1290, пустая операция → SHOT_BLAST
    PREP_PLAN_ROWS[3],  # повторный ALS1288 → отдельное задание DRILLING
    PACKING_PLAN_ROWS[1],  # базовая упаковочная группа (ГП) → SAWING
    PACKING_PLAN_ROWS[0],  # одинокая строка артикула пары (2616, 300) → своя норма
    ANOD_PAIR_ROWS[2],  # ЮП-2974 «П/ф» → ANODIZING, своя единица по SKU → «в работе» (T-14b, не «закрыто»)
    ANOD_PAIR_ROWS[0],  # ЮП-2256 спанбонд → ANODIZING, единица «ЮП-2256» → «выдано»
    ANOD_PAIR_ROWS[1],  # ЮП-2256 стрейч → ANODIZING, та же единица «ЮП-2256» → «выдано»
    *PAIR_ARTICLE_ROWS,  # обе пары артикулов: своя норма подвеса у каждой позиции
    *PENDING_PLAN_ROWS,  # неутверждённые и утверждённые без релиза
    *UNPAIRED_PAIR_ROWS,  # непарный вариант пары: свои наименования, та же норма
)

#: Срез второго плана: по строке на каждый вариант маршрута подготовительного
#: профиля (#313) плюс обе незакрытые позиции второго листа.
DEMO_STAGE_SLICE_ROWS: tuple[dict[str, object], ...] = tuple(
    [row for row in PREP_STAGE_PLAN_ROWS if str(row["operation"]).strip()]
    + [
        row
        for row in PREP_STAGE_PLAN_ROWS
        if _lifecycle_of(row) != LIFECYCLE_RELEASED
    ]
)
