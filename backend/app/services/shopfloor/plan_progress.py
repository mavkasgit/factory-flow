"""Прогресс открытых дневных планов: две доли одного и того же набора.

«Обзор» и доска участка показывают проценты по **открытым** дневным планам
(ADR-0081): план открыт, пока в нём есть задание не в закрытом статусе; дата
плана — не срок, отсечки по датам нет, закрытые планы из снимка исчезают.

Проценты отвечают на разные вопросы и поэтому расходятся:

* **процент по заданиям** — сколько заданий закрыто (`completed + skipped`)
  из всех позиций открытых планов; это существующий `done_percent`;
* **процент по штукам** — сколько фактически сделано из запланированного
  количества по тем же позициям.

Правило количества (продублировано в
`docs/specs/plant-overview-dashboard.md` и `GLOSSARY.md`):

* знаменатель — `WorkTask.planned_quantity` каждой позиции открытого плана,
  включая `cancelled` и ещё не закрытые задания;
* `skipped` даёт полный план: этап закрыт без работы, изделие не нужно;
* `cancelled` даёт 0: план закрыт, но изделие не сделано;
* остальные статусы дают фактический годный факт из проекции ledger
  (`completed_quantity`), но не больше плана — перевыполнение не поднимает
  процент выше 100;
* проценты — целые, округление вниз; пустой объём — 0.

Факт берётся bulk-проекцией (`StockProjectionManager.get_tasks_cache_bulk`):
один GROUP BY по ledger на все задания, без N+1.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.daily_plan import DailyPlan, DailyPlanItem
from app.models.work_task import (
    CLOSED_WORK_TASK_STATUSES,
    RESOLVED_WORK_TASK_STATUSES,
    WorkTask,
    WorkTaskStatus,
)
from app.stock.services import StockProjectionManager


def floor_percent(done: int | Decimal, total: int | Decimal) -> int:
    """Целый процент вниз; пустой объём — 0, а не деление на ноль."""
    if total <= 0:
        return 0
    return int((Decimal(done) * 100) // Decimal(total))


def empty_plan_progress() -> dict:
    """Нулевая карточка: у участка нет открытых планов."""
    return {
        "open_plans": 0,
        "newest_plan_date": None,
        "items_total": 0,
        "items_done": 0,
        "items_cancelled": 0,
        "done_percent": 0,
        "quantity_total": "0",
        "quantity_done": "0",
        "quantity_done_percent": 0,
    }


def quantity_str(value: Decimal) -> str:
    """Количество без хвостовых нулей шкалы БД: ``30.000`` → ``30``."""
    return format(value.normalize(), "f")


async def get_plan_progress_by_section(
    db: AsyncSession,
    *,
    section_ids: Sequence[int] | None = None,
) -> dict[int, dict]:
    """Две доли по открытым планам, сгруппированные по участкам.

    ``section_ids=None`` — все участки, у которых есть дневные планы. Если
    список задан, в ответе есть запись на каждый id, в том числе нулевая для
    участка без открытых планов: вызывающий не должен собирать её сам.
    """
    requested: list[int] | None = None
    if section_ids is not None:
        requested = list(dict.fromkeys(section_ids))
        if not requested:
            return {}

    # Открытость плана решается по всем его позициям, поэтому сначала агрегат
    # по плану, затем — сумма только по открытым. Закрытый план не попадает ни
    # в счётчики, ни в проценты.
    plan_stats_stmt = (
        select(
            DailyPlan.id.label("plan_id"),
            DailyPlan.section_id.label("section_id"),
            DailyPlan.plan_date.label("plan_date"),
            func.bool_or(WorkTask.status.notin_(CLOSED_WORK_TASK_STATUSES)).label(
                "is_open"
            ),
            func.count().label("items_total"),
            func.count()
            .filter(WorkTask.status.in_(RESOLVED_WORK_TASK_STATUSES))
            .label("items_done"),
            func.count()
            .filter(WorkTask.status == WorkTaskStatus.cancelled)
            .label("items_cancelled"),
        )
        .join(DailyPlanItem, DailyPlanItem.daily_plan_id == DailyPlan.id)
        .join(WorkTask, WorkTask.id == DailyPlanItem.work_task_id)
    )
    if requested is not None:
        plan_stats_stmt = plan_stats_stmt.where(DailyPlan.section_id.in_(requested))
    plan_stats = plan_stats_stmt.group_by(
        DailyPlan.id, DailyPlan.section_id, DailyPlan.plan_date
    ).subquery()

    totals_rows = (
        await db.execute(
            select(
                plan_stats.c.section_id,
                func.count().filter(plan_stats.c.is_open).label("open_plans"),
                func.max(plan_stats.c.plan_date)
                .filter(plan_stats.c.is_open)
                .label("newest_plan_date"),
                func.coalesce(
                    func.sum(plan_stats.c.items_total).filter(plan_stats.c.is_open),
                    0,
                ).label("items_total"),
                func.coalesce(
                    func.sum(plan_stats.c.items_done).filter(plan_stats.c.is_open),
                    0,
                ).label("items_done"),
                func.coalesce(
                    func.sum(plan_stats.c.items_cancelled).filter(
                        plan_stats.c.is_open
                    ),
                    0,
                ).label("items_cancelled"),
            ).group_by(plan_stats.c.section_id)
        )
    ).all()

    progress: dict[int, dict] = {
        row.section_id: {
            "open_plans": int(row.open_plans or 0),
            "newest_plan_date": row.newest_plan_date,
            "items_total": int(row.items_total or 0),
            "items_done": int(row.items_done or 0),
            "items_cancelled": int(row.items_cancelled or 0),
            "done_percent": floor_percent(
                int(row.items_done or 0), int(row.items_total or 0)
            ),
            "quantity_total": "0",
            "quantity_done": "0",
            "quantity_done_percent": 0,
        }
        for row in totals_rows
    }
    if requested is not None:
        for section_id in requested:
            progress.setdefault(section_id, empty_plan_progress())

    # Позиции открытых планов — один запрос. По ним считаем штуки; факт
    # дозакрывается bulk-проекцией ledger ниже.
    item_rows = (
        await db.execute(
            select(
                plan_stats.c.section_id,
                WorkTask.id.label("task_id"),
                WorkTask.planned_quantity,
                WorkTask.status,
            )
            .select_from(plan_stats)
            .join(DailyPlanItem, DailyPlanItem.daily_plan_id == plan_stats.c.plan_id)
            .join(WorkTask, WorkTask.id == DailyPlanItem.work_task_id)
            .where(plan_stats.c.is_open)
        )
    ).all()

    # `skipped` и `cancelled` не читают ledger: первое даёт полный план, второе —
    # ноль. Остальным нужен фактический годный факт.
    projected_task_ids = [
        int(row.task_id)
        for row in item_rows
        if row.status not in (WorkTaskStatus.skipped, WorkTaskStatus.cancelled)
    ]
    cache = (
        await StockProjectionManager().get_tasks_cache_bulk(db, projected_task_ids)
        if projected_task_ids
        else {}
    )

    quantities: dict[int, list[Decimal]] = {}
    for row in item_rows:
        bucket = quantities.setdefault(row.section_id, [Decimal(0), Decimal(0)])
        planned = Decimal(row.planned_quantity or 0)
        bucket[0] += planned
        if row.status == WorkTaskStatus.skipped:
            bucket[1] += planned
        elif row.status == WorkTaskStatus.cancelled:
            continue
        else:
            completed = Decimal(
                cache.get(int(row.task_id), {}).get("completed_quantity") or 0
            )
            bucket[1] += min(max(completed, Decimal(0)), planned)

    for section_id, card in progress.items():
        total_quantity, done_quantity = quantities.get(
            section_id, (Decimal(0), Decimal(0))
        )
        card["quantity_total"] = quantity_str(total_quantity)
        card["quantity_done"] = quantity_str(done_quantity)
        card["quantity_done_percent"] = floor_percent(done_quantity, total_quantity)

    return progress
