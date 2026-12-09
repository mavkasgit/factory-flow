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
`docs/specs/plant-overview-dashboard.md`, `GLOSSARY.md` и ADR-0081):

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

Агрегат отдаётся внутренним dataclass'ом с `Decimal`: вызывающий (итог
завода) складывает числа, а не разбирает уже отформатированные строки.
JSON-форма — только в :meth:`PlanProgress.as_api`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.daily_plan import DailyPlan, DailyPlanItem
from app.models.product import Product
from app.models.work_task import (
    CLOSED_WORK_TASK_STATUSES,
    RESOLVED_WORK_TASK_STATUSES,
    WorkTask,
    WorkTaskStatus,
)
from app.stock.services import StockProjectionManager

from .common import format_quantity_json


def floor_percent(done: int | Decimal, total: int | Decimal) -> int:
    """Целый процент вниз; пустой объём — 0, а не деление на ноль."""
    if total <= 0:
        return 0
    return int((Decimal(done) * 100) // Decimal(total))


@dataclass(frozen=True)
class PlanTopTask:
    """Крупнейшая позиция открытого плана участка.

    Список нужен карточке «Обзора»: артикул и ``сделано/план`` по штукам.
    Правило количества то же, что у доли участка: ``skipped`` — полный план,
    ``cancelled`` — ноль, остальные — годный факт не больше плана.
    """

    task_id: int
    product_sku: str
    planned_quantity: Decimal
    completed_quantity: Decimal

    def as_api(self) -> dict:
        return {
            "task_id": self.task_id,
            "product_sku": self.product_sku,
            "planned_quantity": format_quantity_json(self.planned_quantity),
            "completed_quantity": format_quantity_json(self.completed_quantity),
        }


@dataclass(frozen=True)
class PlanProgress:
    """Две доли открытых планов участка; количество — Decimal, не строка."""

    open_plans: int
    items_total: int
    items_done: int
    items_cancelled: int
    done_percent: int
    quantity_total: Decimal
    quantity_done: Decimal
    quantity_done_percent: int
    top_tasks: tuple[PlanTopTask, ...] = ()

    def as_api(self) -> dict:
        """JSON-форма: количества — канонические строки Decimal."""
        return {
            "open_plans": self.open_plans,
            "items_total": self.items_total,
            "items_done": self.items_done,
            "items_cancelled": self.items_cancelled,
            "done_percent": self.done_percent,
            "quantity_total": format_quantity_json(self.quantity_total),
            "quantity_done": format_quantity_json(self.quantity_done),
            "quantity_done_percent": self.quantity_done_percent,
            "top_tasks": [task.as_api() for task in self.top_tasks],
        }


def build_plan_progress(
    *,
    open_plans: int = 0,
    items_total: int = 0,
    items_done: int = 0,
    items_cancelled: int = 0,
    quantity_total: Decimal = Decimal(0),
    quantity_done: Decimal = Decimal(0),
    top_tasks: Sequence[PlanTopTask] = (),
) -> PlanProgress:
    """Единственный конструктор карточки: проценты не передаются снаружи."""
    return PlanProgress(
        open_plans=open_plans,
        items_total=items_total,
        items_done=items_done,
        items_cancelled=items_cancelled,
        done_percent=floor_percent(items_done, items_total),
        quantity_total=quantity_total,
        quantity_done=quantity_done,
        quantity_done_percent=floor_percent(quantity_done, quantity_total),
        top_tasks=tuple(top_tasks),
    )


async def get_plan_progress_by_section(
    db: AsyncSession,
    *,
    section_ids: Sequence[int] | None = None,
    with_top_tasks: bool = False,
    top_tasks_limit: int = 3,
) -> dict[int, PlanProgress]:
    """Две доли по открытым планам, сгруппированные по участкам.

    ``section_ids=None`` — все участки, у которых есть дневные планы. Если
    список задан, в ответе есть запись на каждый id, в том числе нулевая для
    участка без открытых планов: вызывающий не должен собирать её сам.

    ``with_top_tasks`` добавляет к карточке крупнейшие позиции открытых планов
    (по ``planned_quantity``, по убыванию). Доска флаг не передаёт: список
    нужен только «Обзору», а запрос тот же — отдельного чтения нет.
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
        DailyPlan.id, DailyPlan.section_id
    ).subquery()

    totals_rows = (
        await db.execute(
            select(
                plan_stats.c.section_id,
                func.count().filter(plan_stats.c.is_open).label("open_plans"),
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

    # Позиции открытых планов — один запрос. По ним считаем штуки; факт
    # дозакрывается bulk-проекцией ledger ниже.
    item_rows = (
        await db.execute(
            select(
                plan_stats.c.section_id,
                WorkTask.id.label("task_id"),
                Product.sku.label("product_sku"),
                WorkTask.planned_quantity,
                WorkTask.status,
            )
            .select_from(plan_stats)
            .join(DailyPlanItem, DailyPlanItem.daily_plan_id == plan_stats.c.plan_id)
            .join(WorkTask, WorkTask.id == DailyPlanItem.work_task_id)
            .join(Product, Product.id == WorkTask.product_id)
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
    # Готовое количество по заданию: и доля участка, и список крупнейших
    # позиций считаются по одному правилу, поэтому факт считается один раз.
    done_by_task: dict[int, Decimal] = {}
    for row in item_rows:
        bucket = quantities.setdefault(row.section_id, [Decimal(0), Decimal(0)])
        planned = Decimal(row.planned_quantity or 0)
        bucket[0] += planned
        if row.status == WorkTaskStatus.skipped:
            done = planned
        elif row.status == WorkTaskStatus.cancelled:
            done = Decimal(0)
        else:
            completed = Decimal(
                cache.get(int(row.task_id), {}).get("completed_quantity") or 0
            )
            done = min(max(completed, Decimal(0)), planned)
        done_by_task[int(row.task_id)] = done
        bucket[1] += done

    top_by_section: dict[int, list[PlanTopTask]] = {}
    if with_top_tasks:
        candidates: dict[int, list[tuple[int, str, Decimal]]] = {}
        for row in item_rows:
            planned = Decimal(row.planned_quantity or 0)
            # Нулевой план «крупнейшим» быть не может: без этого нулевые
            # позиции-держатели открытого плана вытесняли бы реальные задания.
            if planned <= 0:
                continue
            candidates.setdefault(row.section_id, []).append(
                (int(row.task_id), row.product_sku, planned)
            )
        for section_id, tasks in candidates.items():
            tasks.sort(key=lambda task: (-task[2], task[0]))
            top_by_section[section_id] = [
                PlanTopTask(
                    task_id=task_id,
                    product_sku=product_sku,
                    planned_quantity=planned,
                    completed_quantity=done_by_task[task_id],
                )
                for task_id, product_sku, planned in tasks[:top_tasks_limit]
            ]

    progress: dict[int, PlanProgress] = {}
    for row in totals_rows:
        total_quantity, done_quantity = quantities.get(
            row.section_id, (Decimal(0), Decimal(0))
        )
        progress[row.section_id] = build_plan_progress(
            open_plans=int(row.open_plans or 0),
            items_total=int(row.items_total or 0),
            items_done=int(row.items_done or 0),
            items_cancelled=int(row.items_cancelled or 0),
            quantity_total=total_quantity,
            quantity_done=done_quantity,
            top_tasks=top_by_section.get(row.section_id, ()),
        )
    if requested is not None:
        for section_id in requested:
            progress.setdefault(section_id, build_plan_progress())

    return progress
