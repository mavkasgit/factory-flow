"""Сводка «Обзора»: загрузка участков и передачи, готовые к отправке.

Экран «Обзор» отвечает на один вопрос — что сейчас не закрыто на заводе.
Поэтому считаются только **открытые** дневные планы (в плане есть задание не в
закрытом статусе) и открытые задания доски, без отсечки по датам: дата плана —
день, к которому план относится, а не срок выполнения (GLOSSARY, ADR-0081).

Закрытый план из снимка исчезает вместе со своими заданиями: процент участка —
это доля закрытых заданий **в текущем открытом объёме**, а не KPI за период.
Отмены (`cancelled`) закрывают план, но выполненными не считаются.

У карточки две доли одного набора: `done_percent` — задания
(`completed + skipped`), `quantity_done_percent` — штуки. Правило количества
живёт в `.plan_progress` и продублировано в спеке и GLOSSARY.

Задания вне дневных планов доли не двигают (ADR-0081), но видны отдельным
срезом ``off_plan_*``: открытые задания производственного участка, у которых
нет позиции ни в одном дневном плане. Срез считается тем же агрегатом доски,
без второго запроса.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.daily_plan import DailyPlanItem
from app.models.internal_plan import SectionPlanLine
from app.models.production_plan import PlanPosition
from app.models.section import Section
from app.models.work_task import (
    CLOSED_WORK_TASK_STATUSES,
    WorkTask,
    WorkTaskStatus,
)
from app.transfers.queries import list_ready_to_transfer

from .common import format_quantity_json
from .plan_progress import floor_percent, get_plan_progress_by_section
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

    # Плановые счётчики и обе доли — из общего агрегата, чтобы доска участка
    # показывала ровно те же числа, что и карточка «Обзора».
    plan_totals = await get_plan_progress_by_section(
        db,
        section_ids=[section.id for section in production_sections],
        with_top_tasks=True,
    )

    # Счётчики доски — по всем открытым заданиям участка, как в
    # `get_sections_summary`: строки удалённых позиций не считаются.
    # Внеплановое — подмножество той же выборки: открытое задание, у которого
    # нет позиции ни в одном дневном плане. Доли оно не двигает (ADR-0081):
    # это отдельный срез, а не знаменатель процента.
    not_in_daily_plan = ~exists(
        select(DailyPlanItem.work_task_id).where(
            DailyPlanItem.work_task_id == WorkTask.id
        )
    )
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
                func.count()
                .filter(not_in_daily_plan)
                .label("off_plan_tasks"),
                func.coalesce(
                    func.sum(WorkTask.planned_quantity).filter(not_in_daily_plan), 0
                ).label("off_plan_quantity"),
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
    off_plan_tasks_total = 0
    off_plan_quantity_total = Decimal(0)
    for section in production_sections:
        plans = plan_totals[section.id]
        tasks = tasks_by_section.get(section.id)
        off_plan_tasks = int(tasks.off_plan_tasks) if tasks else 0
        off_plan_quantity = (
            Decimal(str(tasks.off_plan_quantity)) if tasks else Decimal(0)
        )
        off_plan_tasks_total += off_plan_tasks
        off_plan_quantity_total += off_plan_quantity
        sections.append(
            {
                "section_id": section.id,
                "section_code": section.code,
                "section_name": section.name,
                "sort_order": section.sort_order,
                "icon": section.icon,
                "icon_color": section.icon_color,
                **plans.as_api(),
                "in_progress_tasks": int(tasks.in_progress_tasks) if tasks else 0,
                "waiting_tasks": int(tasks.waiting_tasks) if tasks else 0,
                "off_plan_tasks": off_plan_tasks,
                "off_plan_quantity": format_quantity_json(off_plan_quantity),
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
    plan_quantity_total = sum(
        (progress.quantity_total for progress in plan_totals.values()), Decimal(0)
    )
    plan_quantity_done = sum(
        (progress.quantity_done for progress in plan_totals.values()), Decimal(0)
    )
    return {
        "plant": {
            "open_plans": sum(section["open_plans"] for section in sections),
            "items_total": plan_items_total,
            "items_done": plan_items_done,
            "items_cancelled": sum(section["items_cancelled"] for section in sections),
            "done_percent": floor_percent(plan_items_done, plan_items_total),
            "quantity_total": format_quantity_json(plan_quantity_total),
            "quantity_done": format_quantity_json(plan_quantity_done),
            "quantity_done_percent": floor_percent(
                plan_quantity_done, plan_quantity_total
            ),
            "in_progress_tasks": sum(
                section["in_progress_tasks"] for section in sections
            ),
            "waiting_tasks": sum(section["waiting_tasks"] for section in sections),
            "off_plan_tasks": off_plan_tasks_total,
            "off_plan_quantity": format_quantity_json(off_plan_quantity_total),
            "transfers_ready": sum(
                pair["transfers_count"] for pair in transfer_pairs
            ),
            "transfer_pairs_count": len(transfer_pairs),
        },
        "sections": sections,
        "transfer_pairs": transfer_pairs,
    }
