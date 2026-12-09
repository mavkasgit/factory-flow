from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditAction, AuditEntityType
from app.models.daily_plan import DailyPlan, DailyPlanItem
from app.models.work_task import CLOSED_WORK_TASK_STATUSES, WorkTask
from app.services.audit_log_service import log_action
from app.stock.services import StockProjectionManager

# Задания, которые больше нельзя ставить в дневной план и отзывать из
# него: выполненные, отменённые и пропущенные этапы (#207).
TERMINAL_TASK_STATUSES = set(CLOSED_WORK_TASK_STATUSES)


class DailyPlanConflict(Exception):
    """A task is already in another (or this) daily plan."""


class DailyPlanNotFound(Exception):
    """The daily plan or requested membership does not exist."""


def _is_closed(tasks: list[WorkTask]) -> bool:
    """Закрытый план — все его задания в терминальном статусе.

    Пустой план открыт: его только что создали, закрывать нечего. То же
    правило считает дашборд загрузки (`get_plant_overview`) — там оно
    выражено SQL-агрегатом, но опирается на тот же набор статусов
    (`CLOSED_WORK_TASK_STATUSES`), поэтому расходиться по статусам не может.
    """
    return bool(tasks) and all(task.status in TERMINAL_TASK_STATUSES for task in tasks)


async def _task_progress(db: AsyncSession, tasks: list[WorkTask]) -> dict[int, int]:
    if not tasks:
        return {}
    cache = await StockProjectionManager().get_tasks_cache_bulk(db, [task.id for task in tasks])
    result: dict[int, int] = {}
    for task in tasks:
        planned = Decimal(task.planned_quantity or 0)
        completed = Decimal(cache.get(task.id, {}).get("completed_quantity", 0))
        if planned <= 0:
            result[task.id] = 0
        else:
            result[task.id] = max(0, min(100, int(completed / planned * 100)))
    return result


async def _composition(db: AsyncSession, plan: DailyPlan) -> list[dict[str, Any]]:
    task_ids = (await db.execute(
        select(DailyPlanItem.work_task_id)
        .where(DailyPlanItem.daily_plan_id == plan.id)
        .order_by(DailyPlanItem.work_task_id)
    )).scalars().all()
    if not task_ids:
        return []

    from app.services.shopfloor.queries_sections import get_section_board

    board = await get_section_board(
        db,
        section_id=plan.section_id,
        limit=500,
        offset=0,
    )
    tasks_by_id = {task["id"]: task for task in board["tasks"]}
    items: list[dict[str, Any]] = []
    for task_id in task_ids:
        task = tasks_by_id.get(task_id)
        if task is None:
            continue
        planned = Decimal(task.get("planned_quantity", 0))
        completed = Decimal(task.get("cache", {}).get("completed_quantity", 0))
        progress = 0 if planned <= 0 else max(0, min(100, int(completed / planned * 100)))
        items.append({
            "id": f"{plan.id}:{task_id}",
            "daily_plan_id": plan.id,
            "work_task_id": task_id,
            "task": task,
            "progress_percent": progress,
        })
    return items



async def list_plans_for_section(db: AsyncSession, section_id: int) -> list[dict[str, Any]]:
    plans = (await db.execute(
        select(DailyPlan).where(DailyPlan.section_id == section_id).order_by(DailyPlan.plan_date.desc(), DailyPlan.created_at.desc())
    )).scalars().all()
    if not plans:
        return []
    rows = (await db.execute(
        select(DailyPlanItem.daily_plan_id, DailyPlanItem.work_task_id, WorkTask)
        .join(DailyPlan, DailyPlanItem.daily_plan_id == DailyPlan.id)
        .join(WorkTask, DailyPlanItem.work_task_id == WorkTask.id)
        .where(DailyPlan.section_id == section_id)
    )).all()
    by_plan: dict[int, list[WorkTask]] = {}
    for plan_id, _, task in rows:
        by_plan.setdefault(plan_id, []).append(task)
    progress: dict[int, int] = {}
    for tasks in by_plan.values():
        progress.update(await _task_progress(db, tasks))
    return [
        {
            "id": plan.id,
            "section_id": plan.section_id,
            "plan_date": plan.plan_date,
            "created_at": plan.created_at,
            "created_by": plan.created_by,
            "item_count": len(by_plan.get(plan.id, [])),
            "progress_percent": round(sum(progress.get(task.id, 0) for task in by_plan.get(plan.id, [])) / len(by_plan[plan.id])) if by_plan.get(plan.id) else 0,
            "is_closed": _is_closed(by_plan.get(plan.id, [])),
        }
        for plan in plans
    ]


async def create_plan(
    db: AsyncSession,
    *,
    section_id: int,
    plan_date: date,
    work_task_ids: list[int],
    created_by: int,
) -> dict[str, Any]:
    task_ids = list(dict.fromkeys(work_task_ids))
    tasks = (await db.execute(select(WorkTask).where(WorkTask.id.in_(task_ids)))).scalars().all() if task_ids else []
    if len(tasks) != len(task_ids):
        raise ValueError("one or more work tasks do not exist")
    if tasks and {task.section_id for task in tasks} != {section_id}:
        raise ValueError("all work tasks must belong to the selected section")
    if any(task.status in TERMINAL_TASK_STATUSES for task in tasks):
        raise ValueError("terminal work tasks cannot be added")
    if task_ids:
        existing = (await db.execute(
            select(DailyPlanItem.work_task_id, DailyPlan.plan_date)
            .join(DailyPlan, DailyPlanItem.daily_plan_id == DailyPlan.id)
            .where(DailyPlanItem.work_task_id.in_(task_ids))
            .order_by(DailyPlanItem.work_task_id)
        )).all()
        if existing:
            # 409 — страховка, а не штатный исход: в режиме создания занятые
            # задания скрыты (#301), и мастер сюда попадает только при гонке.
            # Общий текст не говорил, что именно занято; называем первое
            # конфликтное задание и план, в котором оно уже числится.
            conflicting_task_id, conflicting_plan_date = existing[0]
            raise DailyPlanConflict(
                f"задание {conflicting_task_id} уже в плане от "
                f"{conflicting_plan_date.strftime('%d.%m.%Y')}"
            )
    plan = DailyPlan(section_id=section_id, plan_date=plan_date, created_by=created_by)
    db.add(plan)
    await db.flush()
    for task_id in task_ids:
        db.add(DailyPlanItem(daily_plan_id=plan.id, work_task_id=task_id))
    await db.flush()
    progress = await _task_progress(db, tasks)
    return {
        "id": plan.id,
        "section_id": plan.section_id,
        "plan_date": plan.plan_date,
        "created_at": plan.created_at,
        "created_by": plan.created_by,
        "item_count": len(tasks),
        "progress_percent": round(sum(progress.values()) / len(tasks)) if tasks else 0,
        "is_closed": _is_closed(tasks),
    }


async def list_items(db: AsyncSession, plan_id: int) -> list[dict[str, Any]]:
    plan = await db.get(DailyPlan, plan_id)
    if plan is None:
        raise DailyPlanNotFound("daily plan not found")
    return await _composition(db, plan)


async def revoke_item(db: AsyncSession, *, plan_id: int, work_task_id: int, user: Any) -> dict[str, int]:
    plan = await db.get(DailyPlan, plan_id)
    task = await db.get(WorkTask, work_task_id)
    item = await db.scalar(select(DailyPlanItem).where(DailyPlanItem.daily_plan_id == plan_id, DailyPlanItem.work_task_id == work_task_id))
    if plan is None or item is None:
        raise DailyPlanNotFound("daily plan item not found")
    if task is not None and task.status in TERMINAL_TASK_STATUSES:
        raise ValueError("completed or cancelled work tasks cannot be revoked from a daily plan")
    await db.delete(item)
    await log_action(
        db, status="success", title="Задание исключено из дневного плана",
        message=f"Задание #{work_task_id} исключено из дневного плана #{plan_id}",
        user=user, section_id=plan.section_id, task_ids=[work_task_id],
        action=AuditAction.DELETE, entity_type=AuditEntityType.DAILY_PLAN, entity_id=plan_id,
        changes={"before": {"daily_plan_id": plan_id, "work_task_id": work_task_id}, "after": {}},
    )
    return {"plan_id": plan_id, "work_task_id": work_task_id}
