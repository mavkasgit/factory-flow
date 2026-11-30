"""Сводка «Обзора»: загрузка участков и передачи, готовые к отправке.

Экран «Обзор» отвечает на один вопрос — что сейчас не закрыто на заводе.
Поэтому считаются только **открытые** дневные планы (в плане есть задание не в
закрытом статусе) и открытые задания доски, без отсечки по датам: дата плана —
день, к которому план относится, а не срок выполнения (GLOSSARY, ADR-0081).

Закрытый план из снимка исчезает вместе со своими заданиями: процент участка —
это доля закрытых заданий **в текущем открытом объёме**, а не KPI за период.
Отмены (`cancelled`) закрывают план, но выполненными не считаются.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.daily_plan import DailyPlan, DailyPlanItem
from app.models.internal_plan import SectionPlanLine
from app.models.production_plan import PlanPosition
from app.models.section import Section
from app.models.work_task import (
    CLOSED_WORK_TASK_STATUSES,
    RESOLVED_WORK_TASK_STATUSES,
    WorkTask,
    WorkTaskStatus,
)
from app.transfers.queries import list_ready_to_transfer

from .queries_sections import POSITION_NOT_DELETED

PRODUCTION_SECTION_TYPE = "production"

# «В работе» — задание уже выдано участку и может исполняться. «Ждут» —
# материал ещё не пришёл с предыдущего этапа. Вместе это вся незакрытая работа
# доски; планы — лишь та её часть, что попала в дневные планы.
IN_PROGRESS_TASK_STATUSES = frozenset(
    {
        WorkTaskStatus.ready,
        WorkTaskStatus.in_progress,
        WorkTaskStatus.partially_completed,
    }
)

_SECTION_COLUMNS = (
    Section.id,
    Section.code,
    Section.name,
    Section.type,
    Section.sort_order,
    Section.icon,
    Section.icon_color,
)


def _done_percent(done: int, total: int) -> int:
    """Целый процент закрытых заданий; пустой объём — 0, а не деление на ноль."""
    if total <= 0:
        return 0
    return done * 100 // total


async def get_plant_overview(db: AsyncSession) -> dict:
    """Снимок загрузки: итог по заводу, производственные участки, передачи."""
    section_rows = (
        await db.execute(
            select(*_SECTION_COLUMNS)
            .where(Section.is_active.is_(True))
            .order_by(Section.sort_order, Section.id)
        )
    ).all()
    production_sections = [
        row for row in section_rows if row.type == PRODUCTION_SECTION_TYPE
    ]

    # Открытость плана решается по всем его позициям, поэтому сначала агрегат
    # по плану, затем — сумма только по открытым. Закрытый план не попадает ни
    # в счётчики, ни в процент.
    plan_stats = (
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
        .group_by(DailyPlan.id, DailyPlan.section_id, DailyPlan.plan_date)
        .subquery()
    )
    plan_totals = {
        row.section_id: row
        for row in (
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
    }

    # Счётчики доски — по всем открытым заданиям участка, как в
    # `get_sections_summary`: строки удалённых позиций не считаются.
    task_rows = (
        await db.execute(
            select(
                WorkTask.section_id.label("section_id"),
                func.count()
                .filter(WorkTask.status.in_(IN_PROGRESS_TASK_STATUSES))
                .label("in_progress_tasks"),
                func.count()
                .filter(WorkTask.status == WorkTaskStatus.waiting_previous)
                .label("waiting_tasks"),
            )
            .outerjoin(
                SectionPlanLine, WorkTask.section_plan_line_id == SectionPlanLine.id
            )
            .outerjoin(
                PlanPosition, SectionPlanLine.plan_position_id == PlanPosition.id
            )
            .where(
                WorkTask.status.notin_(CLOSED_WORK_TASK_STATUSES),
                POSITION_NOT_DELETED,
            )
            .group_by(WorkTask.section_id)
        )
    ).all()
    tasks_by_section = {row.section_id: row for row in task_rows}

    # «Передачи в пути» в модели нет: ``transfer_send`` сразу авто-принимает
    # передачу, поэтому статусы ``sent``/``partially_accepted`` не сохраняются.
    # Берём тот же источник, что и страница «Передачи»: задания с бюджетом на
    # отправку (``transferable > 0``), сгруппированные по паре «откуда → куда».
    ready = await list_ready_to_transfer(db, limit=100_000)
    pairs_by_direction: dict[tuple[int, int], dict] = {}
    for item in ready["items"]:
        to_section_id = item.get("next_section_id")
        if to_section_id is None:
            continue
        from_section_id = int(item["section_id"])
        to_section_id = int(to_section_id)
        pair = pairs_by_direction.get((from_section_id, to_section_id))
        if pair is None:
            pair = pairs_by_direction[(from_section_id, to_section_id)] = {
                "from_section_id": from_section_id,
                "from_section_code": item["section_code"],
                "from_section_name": item["section_name"],
                "to_section_id": to_section_id,
                "to_section_code": item.get("next_section_code") or "",
                "to_section_name": item.get("next_section_name") or "",
                "transfers_count": 0,
                "transfers_quantity": Decimal(0),
            }
        pair["transfers_count"] += 1
        pair["transfers_quantity"] += Decimal(
            str(item.get("transferable_quantity") or 0)
        )

    for pair in pairs_by_direction.values():
        pair["transfers_quantity"] = str(pair["transfers_quantity"])

    incoming_by_section: dict[int, int] = {}
    for (_, to_section_id), pair in pairs_by_direction.items():
        incoming_by_section[to_section_id] = incoming_by_section.get(
            to_section_id, 0
        ) + pair["transfers_count"]

    sections: list[dict] = []
    for section in production_sections:
        plans = plan_totals.get(section.id)
        tasks = tasks_by_section.get(section.id)
        items_total = int(plans.items_total) if plans else 0
        items_done = int(plans.items_done) if plans else 0
        sections.append(
            {
                "section_id": section.id,
                "section_code": section.code,
                "section_name": section.name,
                "sort_order": section.sort_order,
                "icon": section.icon,
                "icon_color": section.icon_color,
                "open_plans": int(plans.open_plans) if plans else 0,
                "newest_plan_date": plans.newest_plan_date if plans else None,
                "items_total": items_total,
                "items_done": items_done,
                "items_cancelled": int(plans.items_cancelled) if plans else 0,
                "done_percent": _done_percent(items_done, items_total),
                "in_progress_tasks": int(tasks.in_progress_tasks) if tasks else 0,
                "waiting_tasks": int(tasks.waiting_tasks) if tasks else 0,
                "incoming_transfers": incoming_by_section.get(section.id, 0),
            }
        )

    transfer_pairs = list(pairs_by_direction.values())
    transfer_pairs.sort(
        key=lambda pair: (
            -pair["transfers_count"],
            pair["from_section_name"],
            pair["to_section_name"],
        )
    )

    plan_items_total = sum(section["items_total"] for section in sections)
    plan_items_done = sum(section["items_done"] for section in sections)
    return {
        "plant": {
            "open_plans": sum(section["open_plans"] for section in sections),
            "items_total": plan_items_total,
            "items_done": plan_items_done,
            "items_cancelled": sum(section["items_cancelled"] for section in sections),
            "done_percent": _done_percent(plan_items_done, plan_items_total),
            "in_progress_tasks": sum(
                section["in_progress_tasks"] for section in sections
            ),
            "waiting_tasks": sum(section["waiting_tasks"] for section in sections),
            "transfers_ready": sum(
                pair["transfers_count"] for pair in transfer_pairs
            ),
            "transfer_pairs_count": len(transfer_pairs),
        },
        "sections": sections,
        "transfer_pairs": transfer_pairs,
    }
