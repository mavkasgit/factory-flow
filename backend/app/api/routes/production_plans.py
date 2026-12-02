import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, NamedTuple

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import String, cast, or_, select, text
from sqlalchemy import case as sa_case
from sqlalchemy import func as sa_func
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import PLAN_WRITER_ROLES, READER_ROLES, get_current_user, require_role
from app.api.pagination import page_limit
from app.api.routes.audit_logs import AuditLogOut
from app.core.config import settings
from app.core.database import get_db
from app.core.sorting import SortClause, apply_sort, parse_sort
from app.domain.dimensions import format_cut_layout
from app.models.audit_log import AuditLog
from app.models.imports import ImportBatch, ImportFile
from app.models.product import Product
from app.models.production_plan import (
    PlanChangeItem,
    PlanChangeSet,
    PlanPosition,
    PlanPositionRouteOrigin,
    PlanPositionStatus,
    PlanPositionValidationStatus,
    ProductionPlan,
)
from app.models.release_batch import ReleaseBatchType
from app.models.route import ProductionRoute, RouteRuleProfile, RouteStage
from app.models.section import Section
from app.models.user import User, UserRole
from app.schemas.column_values import ColumnValuesOut
from app.services import column_values
from app.services.column_values import UnknownColumnValueField
from app.services.import_batch_force_delete import (
    BatchForceDeleteBlocked,
    force_delete_import_batch,
    get_batch_force_delete_preview,
)
from app.services.import_storage import (
    collect_recorded_import_paths,
    schedule_import_file_purge,
)
from app.services.plan_generation import create_release_batch
from app.services.plan_position_hanger import resolve_positions_hanger
from app.services.plan_validation import format_validation_error
from app.services.position_remainders import PositionStockFigures
from app.services.position_route_batch import resolve_position_routes_batch
from app.services.position_route_snapshot import (
    effective_route_view,
    refresh_position_route_snapshots,
    route_name_expr,
)
from app.services.product_pair_resolver import PairResolutionCache
from app.services.production_plan_service import (
    BATCH_DELETE_SAFE_ACTION,
    BatchDeleteBlocked,
    PlanDeleteBlocked,
    _delete_batch_and_orphan_file,
    apply_change_set,
    approve_plan_position,
    cancel_plan_position,
    delete_production_plan,
    get_plan_preview,
    get_production_plan_delete_preview,
    require_mutable_plan,
    restore_plan_position,
    rollback_change_set,
    soft_delete_cancelled_position,
)
from app.services.production_plan_service import (
    delete_import_batch as delete_import_batch_service,
)
from app.services.production_plan_service import (
    hide_import_batch as hide_import_batch_service,
)
from app.services.route_matcher import (
    resolve_position_route,
)
from app.services.route_selection import select_route_for_payload
from app.services.route_signature_check import compare_position_route_signature
from app.services.route_validation import validate_route_match

router = APIRouter(prefix="/production-plans", tags=["production-plans"])


async def _reject_legacy_plan_mutation(
    db: AsyncSession,
    production_plan_id: int,
) -> None:
    await _require_visible_plan(db, production_plan_id)
    try:
        await require_mutable_plan(db, production_plan_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _require_visible_plan(
    db: AsyncSession, production_plan_id: int
) -> ProductionPlan:
    plan = await db.get(ProductionPlan, production_plan_id)
    if plan is None or plan.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Производственный план не найден")
    return plan


class PlanSummaryOut(BaseModel):
    id: int
    plan_no: str
    name: str
    status: str
    period_start: str | None
    length_model_version: int
    period_end: str | None
    total_positions: int
    draft_positions: int
    approved_positions: int
    released_positions: int
    created_at: str


@router.get("", response_model=list[PlanSummaryOut], dependencies=[Depends(require_role(list(READER_ROLES)))])
async def list_plans(db: AsyncSession = Depends(get_db)) -> list[PlanSummaryOut]:
    plans = (
        await db.execute(
            select(ProductionPlan)
            .where(ProductionPlan.deleted_at.is_(None))
            .order_by(ProductionPlan.created_at.desc())
        )
    ).scalars().all()
    # Счётчики позиций — одним GROUP BY по плану и статусу (#298). Раньше на
    # каждый план шли два скана (сводка по статусам + общий count), то есть
    # 2×N_plan SQL. Итог по плану — сумма по его статусам, поэтому отдельный
    # count не нужен: «нет ни одной позиции» и «0» дают один и тот же ответ.
    status_counts_by_plan: dict[int, dict[str, int]] = {}
    if plans:
        for plan_id, status_value, count in (
            await db.execute(
                select(
                    PlanPosition.production_plan_id,
                    PlanPosition.status,
                    sa_func.count(PlanPosition.id),
                )
                .where(PlanPosition.production_plan_id.in_([p.id for p in plans]))
                .group_by(PlanPosition.production_plan_id, PlanPosition.status)
            )
        ).all():
            status_counts_by_plan.setdefault(plan_id, {})[status_value.value] = count

    result = []
    for plan in plans:
        status_map = status_counts_by_plan.get(plan.id, {})
        total = sum(status_map.values())
        result.append(
            PlanSummaryOut(
                id=plan.id,
                plan_no=plan.plan_no,
                length_model_version=plan.length_model_version,
                name=plan.name,
                status=plan.status.value,
                period_start=plan.period_start.isoformat() if plan.period_start else None,
                period_end=plan.period_end.isoformat() if plan.period_end else None,
                total_positions=total,
                draft_positions=status_map.get("draft", 0),
                approved_positions=status_map.get("approved", 0),
                released_positions=status_map.get("released", 0),
                created_at=plan.created_at.isoformat(),
            )
        )
    return result


class ReleasePositionIn(BaseModel):
    plan_position_id: int
    release_quantity: Decimal | None = None


class ReleaseBatchCreateIn(BaseModel):
    name: str | None = None
    batch_type: ReleaseBatchType = ReleaseBatchType.manual
    positions: list[ReleasePositionIn] | None = None


class StatusActionIn(BaseModel):
    reason: str | None = None


class UpdatePositionQuantityIn(BaseModel):
    quantity: Decimal
    quantity_per_hanger: int | None = None



class PlanDeleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: str
    reason: str


@router.get("/{production_plan_id}/delete-preview")
async def preview_production_plan_delete(
    production_plan_id: int,
    db: AsyncSession = Depends(get_db),
    _current_user: User = Depends(require_role([UserRole.admin])),
) -> dict:
    try:
        preview = await get_production_plan_delete_preview(db, production_plan_id)
        preview.pop("_reversal_plans", None)
        return preview
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/{production_plan_id}", response_model=None)
async def delete_production_plan_route(
    production_plan_id: int,
    payload: PlanDeleteIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role([UserRole.admin])),
) -> dict | JSONResponse:
    try:
        return await delete_production_plan(
            db,
            production_plan_id,
            confirmation=payload.confirmation,
            reason=payload.reason,
            changed_by=current_user.id,
        )
    except PlanDeleteBlocked as exc:
        return JSONResponse(
            status_code=409,
            content={
                "code": "plan_delete_blocked",
                "detail": "Нельзя откатить все операции плана",
                "blockers": exc.blockers,
            },
        )
    except ValueError as exc:
        plan = await db.get(ProductionPlan, production_plan_id)
        if plan is None or plan.deleted_at is not None:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        raise HTTPException(status_code=400, detail=str(exc)) from exc

# Удален StatusHistoryOut, так как PositionStatusHistory удалена. История теперь читается через аудит-логи.


class RouteSignatureStepOut(BaseModel):
    stage_kind: str
    section_code: str
    operation_codes: list[str]
    is_significant: bool
    transforms_dimensions: bool
    is_final: bool
    # Подписи для человека. В тождество маршрута не входят: вердикт
    # считается по кодам. Optional — старый ответ без них остаётся валидным.
    section_name: str | None = None
    operation_names: list[str] = []


class RouteSignatureCheckOut(BaseModel):
    """Сигнатура маршрута позиции: ожидаемая, фактическая, вердикт (#214)."""

    verdict: Literal["match", "mismatch", "unknown"]
    expected: str | None = None
    expected_steps: list[RouteSignatureStepOut] = []
    actual: str | None = None
    actual_steps: list[RouteSignatureStepOut] = []


class RouteCheckOut(BaseModel):
    expected_signature: dict
    active_route_snapshot: dict | None
    match: bool
    issues: list[str]
    route_signature: RouteSignatureCheckOut


class SectionTotalsLineOut(BaseModel):
    section_id: int
    section_code: str
    section_name: str
    section_type: str | None
    positions_count: int
    planned_input_quantity: str
    planned_output_quantity: str


class SectionTotalsOut(BaseModel):
    production_plan_id: int
    totals: list[SectionTotalsLineOut]


@router.get("/{production_plan_id}/preview", dependencies=[Depends(require_role(list(READER_ROLES)))])
async def preview_production_plan(production_plan_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    await _require_visible_plan(db, production_plan_id)
    try:
        return await get_plan_preview(db, production_plan_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{production_plan_id}/change-sets/{change_set_id}/apply")
async def apply_plan_change_set(
    production_plan_id: int,
    change_set_id: int,
    skip_invalid: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role([UserRole.admin])),
) -> dict:
    await _require_visible_plan(db, production_plan_id)
    change_set = await db.get(PlanChangeSet, change_set_id)
    if change_set is None:
        raise HTTPException(status_code=404, detail="Набор изменений не найден")
    if change_set.production_plan_id != production_plan_id:
        raise HTTPException(status_code=400, detail="Набор изменений не принадлежит этому производственному плану")
    await _reject_legacy_plan_mutation(db, production_plan_id)
    try:
        preview = await apply_change_set(db, change_set_id, skip_invalid=skip_invalid, changed_by=current_user.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return preview


@router.post("/{production_plan_id}/change-sets/{change_set_id}/rollback")
async def rollback_plan_change_set(
    production_plan_id: int,
    change_set_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role([UserRole.admin])),
) -> dict:
    change_set = await db.get(PlanChangeSet, change_set_id)
    await _require_visible_plan(db, production_plan_id)
    if change_set is None:
        raise HTTPException(status_code=404, detail="Набор изменений не найден")
    if change_set.production_plan_id != production_plan_id:
        raise HTTPException(status_code=400, detail="Набор изменений не принадлежит этому производственному плану")
    try:
        return await rollback_change_set(db, change_set_id, changed_by=current_user.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{production_plan_id}/change-sets/{change_set_id}")
async def discard_plan_change_set(
    production_plan_id: int,
    change_set_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role([UserRole.admin])),
) -> dict:
    await _require_visible_plan(db, production_plan_id)
    """Discard a change set: delete pending ones directly, rollback applied ones."""
    from sqlalchemy import delete

    change_set = await db.get(PlanChangeSet, change_set_id)
    if change_set is None:
        raise HTTPException(status_code=404, detail="Набор изменений не найден")
    if change_set.production_plan_id != production_plan_id:
        raise HTTPException(status_code=400, detail="Набор изменений не принадлежит этому производственному плану")
    await _reject_legacy_plan_mutation(db, production_plan_id)

    batch_id = change_set.import_batch_id

    # Запись лога аудита (отклонение импорта). Без батча записи нет: отклонять
    # нечего, а строка с `entity_id=NULL` исказила бы реестр импортов.
    if batch_id is not None:
        from app.models.audit_log import AuditAction, AuditEntityType
        from app.services.audit_log_service import log_action
        await log_action(
            db,
            status="success",
            title="Импорт плана (отклонен)",
            message=f"Черновик пакета изменений импорта #{change_set_id} успешно отклонен и удален.",
            user=current_user,
            action=AuditAction.CANCEL,
            entity_type=AuditEntityType.IMPORT_BATCH,
            entity_id=batch_id,
        )

    if change_set.status.value == "applied":
        await rollback_change_set(db, change_set_id)

    # Delete all change items
    await db.execute(delete(PlanChangeItem).where(PlanChangeItem.change_set_id == change_set_id))
    # Delete the change set and flush so follow-up queries see the real DB state.
    await db.delete(change_set)
    await db.flush()

    # If the batch has no other change sets, delete the batch and maybe file too.
    if batch_id:
        remaining_sets_count = (
            await db.execute(select(sa_func.count(PlanChangeSet.id)).where(PlanChangeSet.import_batch_id == batch_id))
        ).scalar() or 0
        if remaining_sets_count == 0:
            await _delete_batch_and_orphan_file(db, batch_id)

    await db.commit()

    return {"deleted": True, "change_set_id": change_set_id}


@router.delete("/{production_plan_id}/batches/{batch_id}", response_model=None)
async def delete_import_batch(
    production_plan_id: int,
    batch_id: int,
    delete_drafts_only: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role([UserRole.admin])),
) -> dict | JSONResponse:
#: Удаление батча импорта (спека docs/plan-import-spec.md §4.4, тикет #167):
#: при живых downstream-данных — 409 {code, blockers, safe_action, drafts};
#: иначе полное удаление либо частичное (delete_drafts_only: только черновики,
#: released-позиции, задачи и передачи не тронуты). «Удалить всё» при блокерах
#: запрещено — флага обхода нет.

    await _require_visible_plan(db, production_plan_id)
    batch = await db.get(ImportBatch, batch_id)
#: Сверка с планом из URL: чужой батч — как отсутствующий (404), иначе можно
#: снести данные другого плана по произвольному batch_id.
    if batch is None or batch.production_plan_id != production_plan_id:
        raise HTTPException(status_code=404, detail="Партия импорта не найдена")
    try:
        return await delete_import_batch_service(
            db, batch_id, delete_drafts_only=delete_drafts_only, changed_by=current_user.id
        )
    except BatchDeleteBlocked as exc:
        return JSONResponse(
            status_code=409,
            content={
                "code": exc.code,
                "blockers": exc.blockers,
                "safe_action": BATCH_DELETE_SAFE_ACTION,
                "drafts": exc.drafts,
            },
        )


class BatchHideIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    #: Причина необязательна: UI её не спрашивает (как у остатков,
    #: ADR-0052 п.5), а сервер отвергает только слишком короткую.
    reason: str | None = None


@router.post("/{production_plan_id}/batches/{batch_id}/hide", response_model=None)
async def hide_import_batch(
    production_plan_id: int,
    batch_id: int,
    payload: BatchHideIn | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role([UserRole.admin])),
) -> dict:
#: «Убрать из списка» — скрытие батча (ADR-0056). Отдельное действие, а не
#: режим DELETE: позиции, задачи, ledger, узел журнала действий и AuditLog не
#: трогаются, статус не меняется. Физическое удаление (§4.4) и force (#231)
#: остаются на своих маршрутах. Роль — admin, как у соседних мутаций батча
#: (apply/rollback/discard/DELETE) и как у скрытия батча остатков
#: (ADR-0052 п.5): гейтить скрытие мягче сильного нельзя, а открытым оно
#: было бы вопреки ADR-0054 п.6 (роли на маршрутах батчей).
    await _require_visible_plan(db, production_plan_id)
    batch = await db.get(ImportBatch, batch_id)
#: Сверка с планом из URL: чужой батч — как отсутствующий (404), иначе можно
#: спрятать импорт другого плана по произвольному batch_id.
    if batch is None or batch.production_plan_id != production_plan_id:
        raise HTTPException(status_code=404, detail="Партия импорта не найдена")
    try:
        await hide_import_batch_service(
            db, batch_id, user=current_user, reason=payload.reason if payload else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"hidden": True, "batch_id": batch_id}


class BatchForceDeleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    #: Точное имя файла-источника: оператор подтверждает осознанно, а не кликом.
    confirmation: str
    reason: str


@router.get("/{production_plan_id}/batches/{batch_id}/force-delete-preview", response_model=None)
async def preview_batch_force_delete(
    production_plan_id: int,
    batch_id: int,
    db: AsyncSession = Depends(get_db),
    _current_user: User = Depends(require_role([UserRole.admin])),
) -> dict:
#: Превью force-удаления (см. import_batch_force_delete): оператор видит
#: цифры последствий и остатков ДО ввода причины. Admin-only: превью
#: раскрывает структуру производственных данных батча.
    await _require_visible_plan(db, production_plan_id)
    batch = await db.get(ImportBatch, batch_id)
    if batch is None or batch.production_plan_id != production_plan_id:
        raise HTTPException(status_code=404, detail="Партия импорта не найдена")
    try:
        return await get_batch_force_delete_preview(db, batch_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/{production_plan_id}/batches/{batch_id}/force", response_model=None)
async def force_delete_import_batch_route(
    production_plan_id: int,
    batch_id: int,
    payload: BatchForceDeleteIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role([UserRole.admin])),
) -> dict | JSONResponse:
#: Принудительное удаление поверх живых данных: сносит поддерево батча
#: (позиции, задания, передачи, проводки) и возвращает склад к состоянию
#: до импорта. Неоткрутимые случаи — 409 с теми же blockers, что и обычный.
    await _require_visible_plan(db, production_plan_id)
    batch = await db.get(ImportBatch, batch_id)
    if batch is None or batch.production_plan_id != production_plan_id:
        raise HTTPException(status_code=404, detail="Партия импорта не найдена")
    try:
        return await force_delete_import_batch(
            db,
            batch_id,
            confirmation=payload.confirmation,
            reason=payload.reason,
            changed_by=current_user.id,
        )
    except BatchForceDeleteBlocked as exc:
        return JSONResponse(
            status_code=409,
            content={
                "code": "batch_force_delete_blocked",
                "blockers": exc.blockers,
                "safe_action": BATCH_DELETE_SAFE_ACTION,
                "drafts": exc.drafts,
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# Тело approve-позиции — то же `StatusActionIn`, что у cancel/restore: единственное
# поле `reason`. `force` остаётся query-параметром (контракт ADR-0048), а причина
# уходит в тело: это свободный текст оператора, и в URL он попал бы в access_log,
# историю браузера и Referer.


@router.post("/{production_plan_id}/positions/{position_id}/approve")
async def approve_position(
    production_plan_id: int,
    position_id: int,
    force: bool = False,
    payload: StatusActionIn | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(list(PLAN_WRITER_ROLES))),
) -> dict:
    await _require_visible_plan(db, production_plan_id)
    logger = logging.getLogger(__name__)
    try:
        position = await approve_plan_position(
            db,
            production_plan_id,
            position_id,
            force=force,
            changed_by=current_user.id,
            reason=payload.reason if payload else None,
        )
    except ValueError as exc:
        logger.warning("approve_position rejected: %s (plan=%d, pos=%d, force=%s)", exc, production_plan_id, position_id, force)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        logger.exception("approve_position failed (plan=%d, pos=%d, force=%s)", production_plan_id, position_id, force)
        raise
    # Коммит ДО формирования ответа. `get_db` коммитит после выхода из
    # зависимости, а FastAPI 0.106+ отдаёт ответ раньше: клиент, получив 200,
    # сразу перечитывает план и видит незакоммиченный статус — кнопка
    # «Утвердить» остаётся на уже утверждённой позиции.
    await db.commit()
    return {
        "id": position.id,
        "production_plan_id": position.production_plan_id,
        "status": position.status.value,
        "validation_status": position.validation_status.value,
        "validation_errors": position.validation_errors,
        "validation_warnings": position.validation_warnings,
    }


@router.post("/{production_plan_id}/positions/{position_id}/cancel")
async def cancel_position(
    production_plan_id: int,
    position_id: int,
    payload: StatusActionIn | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(list(PLAN_WRITER_ROLES))),
) -> dict:
    await _require_visible_plan(db, production_plan_id)
    try:
        position = await cancel_plan_position(
            db, production_plan_id, position_id, changed_by=current_user.id, reason=payload.reason if payload else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Коммит ДО формирования ответа — ровно как в `approve_position` (:329).
    # `cancel_plan_position` меняет статус позиции, статус плана и пишет
    # AuditLog, но коммитит только `flush`: `get_db` коммитит уже после
    # ответа, а FastAPI 0.106+ отдаёт ответ раньше. Клиент, получив 200 и
    # сразу перечитав план, увидел бы позицию по-прежнему `approved`.
    await db.commit()
    return {
        "id": position.id,
        "production_plan_id": position.production_plan_id,
        "status": position.status.value,
    }


@router.post("/{production_plan_id}/positions/{position_id}/restore")
async def restore_position(
    production_plan_id: int,
    position_id: int,
    payload: StatusActionIn | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(list(PLAN_WRITER_ROLES))),
) -> dict:
    await _require_visible_plan(db, production_plan_id)
    try:
        position = await restore_plan_position(
            db, production_plan_id, position_id, changed_by=current_user.id, reason=payload.reason if payload else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Коммит ДО формирования ответа — см. комментарий в `cancel_position`.
    # `restore_plan_position` меняет статус позиции и плана и пишет AuditLog,
    # но только `flush` — без коммита клиент увидел бы отменённую позицию.
    await db.commit()
    return {
        "id": position.id,
        "production_plan_id": position.production_plan_id,
        "status": position.status.value,
    }


@router.get(
    "/{production_plan_id}/positions/{position_id}/history",
    response_model=list[AuditLogOut],
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
async def position_history(
    production_plan_id: int,
    position_id: int,
    db: AsyncSession = Depends(get_db),
) -> list[AuditLogOut]:
    await _require_visible_plan(db, production_plan_id)
    position = await db.get(PlanPosition, position_id)
    if position is None or position.production_plan_id != production_plan_id:
        raise HTTPException(status_code=404, detail="Позиция не найдена")

    # Получаем историю статусов из аудит-логов
    from app.models.audit_log import AuditEntityType
    logs = (
        await db.execute(
            select(AuditLog)
            .where(
                AuditLog.entity_type == AuditEntityType.PLAN_POSITION.value,
                AuditLog.entity_id == position_id,
            )
            .order_by(AuditLog.created_at.desc())
        )
    ).scalars().all()

    return [AuditLogOut.model_validate(log) for log in logs]


@router.delete("/{production_plan_id}/positions/{position_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_position(
    production_plan_id: int,
    position_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(list(PLAN_WRITER_ROLES))),
):
    await _reject_legacy_plan_mutation(db, production_plan_id)
    position = await db.get(PlanPosition, position_id)
    if position is None or position.production_plan_id != production_plan_id:
        raise HTTPException(status_code=404, detail="Позиция не найдена")

    if position.status == PlanPositionStatus.cancelled:
        # Soft-delete cancelled positions
        await soft_delete_cancelled_position(
            db, production_plan_id, position_id, changed_by=current_user.id, reason="Удалена из списка"
        )
        await db.commit()
        return

    if position.deleted_at is not None:
        raise HTTPException(status_code=400, detail="Позиция уже удалена")

    if position.status in {PlanPositionStatus.approved, PlanPositionStatus.released}:
        raise HTTPException(status_code=400, detail="Нельзя удалить утверждённую или запущенную позицию. Используйте отмену.")

    # Delete related change items to avoid FK violation
    await db.execute(
        PlanChangeItem.__table__.delete().where(
            PlanChangeItem.plan_position_id == position_id
        )
    )

    # Запись лога аудита
    from app.models.audit_log import AuditAction, AuditEntityType
    from app.services.audit_log_service import log_action
    await log_action(
        db,
        status="success",
        title="Удаление позиции (жесткое)",
        message=f"Позиция плана #{position_id} (арт. {position.source_sku}) жестко удалена из системы.",
        user=current_user,
        product_sku=position.source_sku,
        action=AuditAction.DELETE,
        entity_type=AuditEntityType.PLAN_POSITION,
        entity_id=position_id,
        changes={"before": {"status": position.status.value}, "after": None},
    )

    # Hard delete for draft/invalid/valid
    await db.delete(position)
    await db.commit()


# --- Bulk action endpoints -------------------------------------------------


class BulkActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[int]
    reason: str | None = None
    force: bool = False


class BulkActionResultItem(BaseModel):
    id: int
    status: Literal["success", "failed", "skipped"]
    reason: str | None = None
    meta: dict | None = None


class BulkActionResponse(BaseModel):
    results: list[BulkActionResultItem]


@router.post(
    "/{production_plan_id}/positions/bulk-approve",
    response_model=BulkActionResponse,
    dependencies=[Depends(require_role(list(PLAN_WRITER_ROLES)))],
)
async def bulk_approve_positions(
    production_plan_id: int,
    payload: BulkActionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BulkActionResponse:
    await _reject_legacy_plan_mutation(db, production_plan_id)
    """Approve multiple plan positions in a single request.

    Each position is processed in a savepoint so a single failure does
    not roll back the rest of the batch.
    """
    import logging
    logger = logging.getLogger(__name__)

    results: list[BulkActionResultItem] = []
    for position_id in payload.ids:
        try:
            async with db.begin_nested():
                position = await approve_plan_position(
                    db,
                    production_plan_id,
                    position_id,
                    force=payload.force,
                    changed_by=current_user.id,
                    reason=payload.reason,
                )
                results.append(
                    BulkActionResultItem(
                        id=position.id,
                        status="success",
                        meta={"production_plan_id": position.production_plan_id, "status": position.status.value},
                    )
                )
        except ValueError as exc:
            logger.warning(
                "bulk_approve_positions: position %s failed: %s", position_id, exc,
            )
            results.append(BulkActionResultItem(id=position_id, status="failed", reason=str(exc)))
        except Exception:
            logger.exception("bulk_approve_positions: unexpected error for id %s", position_id)
            results.append(
                BulkActionResultItem(id=position_id, status="failed", reason="Внутренняя ошибка сервера")
            )
    # Коммит ДО формирования ответа — ровно как в `approve_position` (:329).
    # `get_db` коммитит уже после ответа, а FastAPI 0.106+ отдаёт ответ
    # раньше: оператор видит «успешно» и сразу перечитывает план, где
    # статусы ещё не сохранены. Один коммит закрывает весь батч — включая
    # записи аудита и `validation_status`, сделанные внутри savepoint'ов.
    await db.commit()
    return BulkActionResponse(results=results)


@router.post(
    "/{production_plan_id}/positions/bulk-delete",
    response_model=BulkActionResponse,
    dependencies=[Depends(require_role(list(PLAN_WRITER_ROLES)))],
)
async def bulk_delete_positions(
    production_plan_id: int,
    payload: BulkActionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BulkActionResponse:
    """Delete multiple plan positions in a single request.

    Cancelled positions are soft-deleted; all other eligible positions
    are hard-deleted together with their related ``PlanChangeItem`` rows.

    Батч частичный (per-item ``success``/``failed``/``skipped``), но проверки
    идут ДО мутаций: одна выборка классифицирует все id, поэтому «не нашёл»
    и «нельзя удалять утверждённую» не требуют savepoint'ов. Мутации идут
    группами: soft-delete — по одному сервисному вызову (у каждой позиции
    свой аудит, пишет сервис), hard-delete — одним ``DELETE ... WHERE id IN
    (...)`` и ОДНОЙ сводной записью аудита со списком id.

    Изоляция сбоев: unexpected-исключение в soft-delete помечает только свой
    id (безопасное сообщение, текст исключения наружу не уходит). Группа
    hard-delete целиком внутри ОДНОГО savepoint: сбой группы (например,
    IntegrityError по TOCTOU между классификацией и DELETE) откатывается к
    savepoint'у, hard-id помечаются failed, а выполненные ДО него soft-delete
    переживают откат и уезжают общим коммитом.
    """
    await _reject_legacy_plan_mutation(db, production_plan_id)

    import logging
    logger = logging.getLogger(__name__)

    # Дедупликация намеренная: каждый id классифицируется ровно один раз,
    # дубль в payload не получает второй попытки и не падает как «not found».
    unique_ids = list(dict.fromkeys(payload.ids))
    results_by_id: dict[int, BulkActionResultItem] = {}
    soft_delete_ids: list[int] = []
    hard_delete_ids: list[int] = []

    if unique_ids:
        # Один SELECT вместо per-id db.get: и снапшот для аудита, и классификация.
        positions_by_id = {
            position.id: position
            for position in (
                await db.execute(
                    select(PlanPosition).where(
                        PlanPosition.id.in_(unique_ids),
                        PlanPosition.production_plan_id == production_plan_id,
                    )
                )
            ).scalars().all()
        }
        for position_id in unique_ids:
            position = positions_by_id.get(position_id)
            if position is None:
                results_by_id[position_id] = BulkActionResultItem(
                    id=position_id, status="failed", reason="Position not found"
                )
            elif position.deleted_at is not None:
                results_by_id[position_id] = BulkActionResultItem(
                    id=position_id, status="skipped", reason="Позиция уже удалена"
                )
            elif position.status == PlanPositionStatus.cancelled:
                soft_delete_ids.append(position_id)
            elif position.status in {PlanPositionStatus.approved, PlanPositionStatus.released}:
                results_by_id[position_id] = BulkActionResultItem(
                    id=position_id,
                    status="failed",
                    reason="Нельзя удалить утверждённую или запущенную позицию. Используйте отмену.",
                )
            else:
                hard_delete_ids.append(position_id)

        for position_id in soft_delete_ids:
            try:
                async with db.begin_nested():
                    await soft_delete_cancelled_position(
                        db,
                        production_plan_id,
                        position_id,
                        changed_by=current_user.id,
                        reason=payload.reason or "Удалена из списка",
                    )
                results_by_id[position_id] = BulkActionResultItem(id=position_id, status="success")
            except ValueError as exc:
                logger.warning(
                    "bulk_delete_positions: position %s failed: %s", position_id, exc,
                )
                results_by_id[position_id] = BulkActionResultItem(
                    id=position_id, status="failed", reason=str(exc)
                )
            except Exception:
                # Unexpected-ошибка (в т.ч. IntegrityError по TOCTOU): отказ
                # изолируется по id, остальной батч продолжает работу. Текст
                # исключения наружу не уходит.
                logger.exception("bulk_delete_positions: unexpected error for id %s", position_id)
                results_by_id[position_id] = BulkActionResultItem(
                    id=position_id, status="failed", reason="Внутренняя ошибка сервера"
                )

        if hard_delete_ids:
            hard_positions = [positions_by_id[position_id] for position_id in hard_delete_ids]
            try:
                # Один savepoint на всю группу: сбой группы (например, FK
                # IntegrityError из-за TOCTOU между классификацией и DELETE)
                # откатывается к savepoint'у, а soft-delete, выполненные ДО
                # него, переживают откат и уезжают общим коммитом.
                async with db.begin_nested():
                    # Связанные строки change-set'а — до удаления позиций (FK).
                    await db.execute(
                        PlanChangeItem.__table__.delete().where(
                            PlanChangeItem.plan_position_id.in_(hard_delete_ids)
                        )
                    )
                    # ОДНА сводная запись аудита на группу: id и статусы уже сняты со
                    # снапшота до DELETE. Журнал не изобретаем — тот же log_action.
                    from app.models.audit_log import AuditAction, AuditEntityType
                    from app.services.audit_log_service import log_action
                    ids_text = ", ".join(str(position_id) for position_id in hard_delete_ids)
                    await log_action(
                        db,
                        status="success",
                        title="Удаление позиций (жесткое)",
                        message=(
                            f"Из плана #{production_plan_id} жёстко удалено позиций: "
                            f"{len(hard_delete_ids)} (ids: {ids_text})."
                        ),
                        user=current_user,
                        comment=payload.reason,
                        action=AuditAction.DELETE,
                        entity_type=AuditEntityType.PRODUCTION_PLAN,
                        entity_id=production_plan_id,
                        changes={
                            "before": {
                                "position_ids": list(hard_delete_ids),
                                "statuses": {str(p.id): p.status.value for p in hard_positions},
                                "source_skus": {str(p.id): p.source_sku for p in hard_positions},
                            },
                            "after": None,
                        },
                    )
                    # Один grouped DELETE вместо per-id db.delete в цикле.
                    await db.execute(
                        PlanPosition.__table__.delete().where(PlanPosition.id.in_(hard_delete_ids))
                    )
                    # Core-DELETE не трогает identity map: снимаем снапшот сессии,
                    # иначе db.get по уже удалённой строке вернул бы устаревший объект.
                    for position in hard_positions:
                        db.expunge(position)
            except Exception:
                # Группа упала целиком: savepoint откатан, строки позиций на
                # месте. hard-id помечаем failed; текст исключения наружу не
                # уходит. Success-результаты группы не выставлялись до отката.
                logger.exception(
                    "bulk_delete_positions: hard-delete group failed for ids %s", hard_delete_ids,
                )
                for position_id in hard_delete_ids:
                    results_by_id[position_id] = BulkActionResultItem(
                        id=position_id, status="failed", reason="Внутренняя ошибка сервера"
                    )
            else:
                for position_id in hard_delete_ids:
                    results_by_id[position_id] = BulkActionResultItem(id=position_id, status="success")

    # Коммит ДО формирования ответа — ровно как в `bulk_approve_positions`.
    # `get_db` коммитит уже после ответа, а FastAPI 0.106+ отдаёт ответ
    # раньше: клиент получил бы 200 со списком успехов и перечитал план,
    # где удаления и скрытия ещё не сохранены. Один коммит закрывает весь
    # батч — включая hard-delete, `deleted_at` и записи аудита; hard-id,
    # помеченные failed после отката savepoint'а, в коммит не попадают.
    await db.commit()
    return BulkActionResponse(
        results=[results_by_id[position_id] for position_id in payload.ids]
    )


@router.post(
    "/{production_plan_id}/release-batches",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_role(list(PLAN_WRITER_ROLES)))],
)
async def create_plan_release_batch(
    production_plan_id: int,
    payload: ReleaseBatchCreateIn,
    db: AsyncSession = Depends(get_db),
) -> dict:
    await _reject_legacy_plan_mutation(db, production_plan_id)
    try:
        return await create_release_batch(
            db,
            production_plan_id=production_plan_id,
            positions=[item.model_dump() for item in payload.positions] if payload.positions else None,
            batch_type=payload.batch_type,
            name=payload.name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/{production_plan_id}/positions/{position_id}/route-check",
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
async def route_check(
    production_plan_id: int,
    position_id: int,
    db: AsyncSession = Depends(get_db),
) -> RouteCheckOut:
    await _require_visible_plan(db, production_plan_id)
    position = await db.get(PlanPosition, position_id)
    if position is None:
        raise HTTPException(status_code=404, detail="Позиция не найдена")
    if position.production_plan_id != production_plan_id:
        raise HTTPException(status_code=400, detail="Позиция не принадлежит этому производственному плану")

    import_batch = await db.get(ImportBatch, position.import_batch_id) if position.import_batch_id is not None else None
    rule_profile_id = import_batch.rule_profile_id if import_batch is not None else None
    template_id = import_batch.template_id if import_batch is not None else None

    product = (
        await db.execute(
            select(Product).options(selectinload(Product.processing_flags)).where(Product.id == position.product_id)
        )
    ).scalar_one_or_none() if position.product_id is not None else None
    selection = await select_route_for_payload(db, position.source_payload, product, profile_id=rule_profile_id)
    expected_signature = {
        "template_id": template_id,
        "rule_profile_id": rule_profile_id,
        "matched_rule_ids": selection.matched_rule_ids,
        "required_sections": selection.required_sections,
        "excluded_sections": selection.excluded_sections,
        "candidate_routes": [
            {
                "route_id": candidate.route_id,
                "route_name": candidate.route_name,
                "section_ids": candidate.section_ids,
                "section_codes": candidate.section_codes,
                "missing_required_section_ids": candidate.missing_required_section_ids,
                "excluded_present_section_ids": candidate.excluded_present_section_ids,
                "extra_controlled_sections_count": candidate.extra_controlled_sections_count,
                "matched": candidate.matched,
            }
            for candidate in selection.candidate_routes
        ],
        "selected_route_id": selection.route.id if selection.route else None,
        "route_match_reason": selection.route_match_reason,
        "condition_diagnostics": selection.condition_diagnostics,
        "excel_column_diagnostics": [
            diagnostic for diagnostic in selection.condition_diagnostics if diagnostic.get("source") == "excel"
        ],
    }

    issues = await validate_route_match(db, position)

    active_route_snapshot = None
    route_info = await resolve_position_route(db, position)
    if route_info.route_id is None:
        issues = [route_info.error or "route_not_found", *issues]
    if route_info.route_id:
        stages_result = await db.execute(
            select(RouteStage, Section)
            .join(Section, RouteStage.section_id == Section.id)
            .where(RouteStage.route_id == route_info.route_id)
            .order_by(RouteStage.sequence)
        )
        active_route_snapshot = {
            "route_id": route_info.route_id,
            "route_name": route_info.route_name,
            "route_source": route_info.source,
            "steps": [
                {
                    "sequence": stage.sequence,
                    "section_id": stage.section_id,
                    "section_code": section.code,
                    "section_name": section.name,
                    "section_type": section.type,
                    "operation_name": ", ".join(op.operation_name for op in stage.operations) if stage.operations else "",
                }
                for stage, section in stages_result.all()
            ],
            "diagnostic": {
                "error": route_info.error,
                "template_id": template_id,
                "rule_profile_id": rule_profile_id,
                "matched_rule_ids": route_info.checked_rules,
                "required_sections": route_info.required_sections,
                "excluded_sections": route_info.excluded_sections,
                "candidate_routes": [
                    {
                        "route_id": candidate.route_id,
                        "route_name": candidate.route_name,
                        "section_ids": candidate.section_ids,
                        "section_codes": candidate.section_codes,
                        "missing_required_section_ids": candidate.missing_required_section_ids,
                        "excluded_present_section_ids": candidate.excluded_present_section_ids,
                        "extra_controlled_sections_count": candidate.extra_controlled_sections_count,
                        "matched": candidate.matched,
                    }
                    for candidate in route_info.candidate_routes
                ],
                "selected_route_id": route_info.selected_route_id,
                "route_match_reason": route_info.route_match_reason,
                "condition_diagnostics": route_info.condition_diagnostics,
                "excel_column_diagnostics": [
                    diagnostic for diagnostic in route_info.condition_diagnostics if diagnostic.get("source") == "excel"
                ],
            },
        }

    signature_comparison = await compare_position_route_signature(
        db,
        position,
        profile=await db.get(RouteRuleProfile, rule_profile_id) if rule_profile_id else None,
        product=product,
        route_id=route_info.route_id,
    )

    return RouteCheckOut(
        expected_signature=expected_signature,
        active_route_snapshot=active_route_snapshot,
        match=len(issues) == 0,
        issues=issues,
        route_signature=RouteSignatureCheckOut(
            verdict=signature_comparison.verdict,
            expected=signature_comparison.expected,
            expected_steps=[
                RouteSignatureStepOut(**step.as_dict())
                for step in signature_comparison.expected_steps
            ],
            actual=signature_comparison.actual,
            actual_steps=[
                RouteSignatureStepOut(**step.as_dict())
                for step in signature_comparison.actual_steps
            ],
        ),
    )


class StageSection(NamedTuple):
    """Этап маршрута вместе с его участком для сводки по участкам."""

    section_id: int
    section_code: str
    section_name: str
    section_type: str


@router.get("/{production_plan_id}/section-totals", dependencies=[Depends(require_role(list(READER_ROLES)))])
async def section_totals(
    production_plan_id: int,
    db: AsyncSession = Depends(get_db),
) -> SectionTotalsOut:
    await _require_visible_plan(db, production_plan_id)
    positions = (
        await db.execute(
            select(PlanPosition).where(PlanPosition.production_plan_id == production_plan_id)
        )
    ).scalars().all()

    if not positions:
        return SectionTotalsOut(production_plan_id=production_plan_id, totals=[])

    totals_by_section: dict[int, dict] = {}
    # Батч-резолв маршрутов (#298): один проход вместо resolve_position_route
    # на каждую позицию. Этапы всех найденных маршрутов читаются одним
    # joined-запросом ниже.
    route_info_by_id = await resolve_position_routes_batch(db, positions)

    # Позиции, которые вообще попадут в сводку: есть продукт и есть маршрут.
    # Условие задано один раз — дальше цикл идёт по этому словарю.
    route_id_by_position = {
        position.id: route_info_by_id[position.id].route_id
        for position in positions
        if position.product_id is not None
        and route_info_by_id[position.id].route_id is not None
    }

    # Этап → участок одним запросом на все маршруты плана (#298). Проекция,
    # а не ORM-сущности: `RouteStage.operations` и связи `Section`
    # (`users`/`operations`/`spg_links`) объявлены `lazy="selectin"` и на
    # материализации тащили по пять SELECT'ов на каждый уникальный маршрут.
    # Inner join тот же, что был у per-route запроса: транзитный этап без
    # `section_id` в сводку не попадает. Порядок этапов не нужен — учёт идёт
    # множествами, а строки ответа сортируются по коду участка.
    stages_by_route: dict[int, list[StageSection]] = {}
    if route_id_by_position:
        stage_rows = (
            await db.execute(
                select(
                    RouteStage.route_id,
                    Section.id,
                    Section.code,
                    Section.name,
                    Section.type,
                )
                .join(Section, RouteStage.section_id == Section.id)
                .where(RouteStage.route_id.in_(set(route_id_by_position.values())))
            )
        ).all()
        for route_id, section_id, section_code, section_name, section_type in stage_rows:
            stages_by_route.setdefault(route_id, []).append(
                StageSection(section_id, section_code, section_name, section_type)
            )

    for position in positions:
        route_id = route_id_by_position.get(position.id)
        if route_id is None:
            continue

        for stage in stages_by_route.get(route_id, ()):
            bucket = totals_by_section.setdefault(
                stage.section_id,
                {
                    "section_id": stage.section_id,
                    "section_code": stage.section_code,
                    "section_name": stage.section_name,
                    "section_type": stage.section_type,
                    "positions": set(),
                    "input": 0,
                    "output": 0,
                },
            )
            bucket["positions"].add(position.id)
            # MVP assumes 1:1 transformation on route step level.
            bucket["input"] += position.quantity
            bucket["output"] += position.quantity

    totals = [
        SectionTotalsLineOut(
            section_id=b["section_id"],
            section_code=b["section_code"],
            section_name=b["section_name"],
            section_type=b["section_type"],
            positions_count=len(b["positions"]),
            planned_input_quantity=str(b["input"]),
            planned_output_quantity=str(b["output"]),
        )
        for b in totals_by_section.values()
    ]
    totals.sort(key=lambda item: item.section_code)
    return SectionTotalsOut(production_plan_id=production_plan_id, totals=totals)


class PlanFileInfo(BaseModel):
    batch_id: int
    file_id: int
    production_plan_id: int
    change_set_id: int | None
    filename: str
    extension: str
    size_bytes: int
    sheet_name: str
    total_rows: int
    parsed_rows: int
    status: str
    created_at: str
    applied_at: str | None
    #: Батч убран из списка (ADR-0056). Ортогонально `status`: скрытым может
    #: быть и применённый, и распознанный, и откаченный батч. Поле есть всегда,
    #: чтобы строка «помечена, а не просто исчезла» не зависела от того, каким
    #: запросом её принесли.
    hidden: bool = False


def _plan_files_query(*, include_hidden: bool = False):
    """Батч + файл + его сет: список файлов плана (`/{id}/files` и `/all-files`).

    Сет на батч ровно один, поэтому outerjoin не размножает строки, а
    неоткаченный/неприменённый батч даёт `change_set_id`/`applied_at` = NULL.

    ``include_hidden`` показывает и убранные из списка батчи (ADR-0056);
    по умолчанию они не видны — в этом и смысл `deleted_at`. Скрытость ортогональна
    статусу, поэтому фильтр не смотрит на `status`.
    """
    stmt = (
        select(ImportBatch, ImportFile, PlanChangeSet.id, PlanChangeSet.applied_at)
        .join(ImportFile, ImportBatch.source_file_id == ImportFile.id)
        .join(ProductionPlan, ImportBatch.production_plan_id == ProductionPlan.id)
        .where(ProductionPlan.deleted_at.is_(None))
        .outerjoin(PlanChangeSet, PlanChangeSet.import_batch_id == ImportBatch.id)
    )
    if not include_hidden:
        stmt = stmt.where(ImportBatch.deleted_at.is_(None))
    return stmt


def _plan_file_info(
    batch: ImportBatch,
    file: "ImportFile",
    change_set_id: int | None,
    applied_at: datetime | None,
) -> PlanFileInfo:
    """Строка списка файлов: единственная точка сборки ответа обоих роутов."""
    return PlanFileInfo(
        batch_id=batch.id,
        file_id=file.id,
        production_plan_id=batch.production_plan_id,
        change_set_id=change_set_id,
        filename=file.original_filename,
        extension=file.file_extension,
        size_bytes=file.size_bytes,
        sheet_name=batch.sheet_name,
        total_rows=batch.total_rows,
        parsed_rows=batch.parsed_rows,
        status=batch.status.value,
        created_at=batch.created_at.isoformat(),
        applied_at=applied_at.isoformat() if applied_at else None,
        hidden=batch.deleted_at is not None,
    )


@router.get("/{production_plan_id}/files", dependencies=[Depends(require_role(list(READER_ROLES)))])
async def plan_files(
    production_plan_id: int,
    include_hidden: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
) -> list[PlanFileInfo]:
    """Файлы плана; `include_hidden=true` добавляет убранные из списка (ADR-0056)."""
    await _require_visible_plan(db, production_plan_id)
    batches = (
        await db.execute(
            _plan_files_query(include_hidden=include_hidden)
            .where(ImportBatch.production_plan_id == production_plan_id)
            .order_by(ImportBatch.created_at)
        )
    ).all()
    return [_plan_file_info(batch, file, change_set_id, applied_at) for batch, file, change_set_id, applied_at in batches]


class PlanPositionOut(BaseModel):
    id: int
    production_plan_id: int
    source_sku: str
    source_name: str | None
    quantity: str
    status: str
    validation_status: str
    errors: list
    # Предупреждения, персистированные на самой позиции (#328): пишутся при
    # применении change-set и переживают любые изменения элементов сета.
    # Единственный источник предупреждений в ответе (#334): legacy-поле
    # `warnings` из PlanChangeItem больше не отдаётся — исторические строки
    # закрывает бэкфилл миграции 082.
    # Сырые коды: предупреждения переводит фронт (`warningLabels`), а
    # `format_validation_error` для `code:detail` отбрасывает базовый код.
    validation_warnings: list
    source_row_number: int | None
    source_row_numbers: list[int] | None = None
    source_ref: str | None = None
    change_action: str | None = None
    product_id: int | None = None
    route_id: int | None = None
    route_profile_id: int | None = None
    route_name: str | None = None
    route_source: str | None = None  # compatibility: "manual" | "auto" | "legacy" | "missing"
    route_origin: str | None = None  # "manual_confirmed" | "auto" | "legacy"
    route_match_quality: str | None = None  # "exact" | "corrected" | "unknown"
    route_match_reason: str | None = None
    route_assigned_at: str | None = None
    route_manual_confirmed_at: str | None = None
    route_error: str | None = None
    raw_excel_row: dict | None = None
    payload: dict | None = None
    # Индикатор остатка (#207) — три числа с тремя именами. None = «нет
    # данных о наличии» (индикатор не показывается), 0 = «действительно
    # ноль» (показывается).
    #   free_stock_quantity        — «Свободно на складах» (свойство склада)
    #   available_remainder_quantity — «Доступно для позиции» (минус чужие)
    #   deficit_quantity           — «Дефицит позиции» (до планового количества)
    free_stock_quantity: float | None = None
    available_remainder_quantity: float | None = None
    deficit_quantity: float | None = None
    # Расшифровка группы эквивалентов по SKU (#394).
    free_stock_breakdown: list[dict] = Field(default_factory=list)
    # Авторасчёт «количество на подвес» (#66): расчёт на лету по длине позиции.
    quantity_per_hanger: int | None = None
    quantity_per_hanger_source: str | None = None  # "auto" | "manual" | null
    # Норма подвеса существует только у маршрута с анодированием (ADR-0085):
    # false — UI показывает прочерк вместо нормы и не предлагает её вводить.
    # None — маршрут не назначен: неизвестно, а не «нет».
    route_has_anodizing: bool | None = None
    # Операция группы строк (ADR-0003): один вход, 1..N выходов.
    input_quantity: str | None = None
    input_dimensions: dict | None = None
    outputs: list | None = None
    # Габарит задания позиции (тикет #95): колонка «Размер» на странице плана.
    dimensions: dict | None = None
    dimensions_label: str | None = None
    # Раскрой для колонки «Размер»: {"input": "2,75", "outputs": ["0,9×50", …]} —
    # вход со стрелкой слева, распилы столбиком справа.
    cut_layout: dict | None = None


def _format_position_quantity(value) -> str:
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    text_value = str(value)
    if "." in text_value:
        text_value = text_value.rstrip("0").rstrip(".")
    return text_value


def _position_operation_fields(position: PlanPosition) -> dict:
    """Поля операции группы для PlanPositionOut, включая единую строку раскроя
    «2,75 → 0,9×50 + 1,35×100» (ADR-0003)."""
    outputs = list(position.outputs or [])
    input_quantity = (
        _format_position_quantity(position.input_quantity)
        if position.input_quantity is not None
        else None
    )
    return {
        "input_quantity": input_quantity,
        "input_dimensions": position.input_dimensions,
        "outputs": outputs or None,
        "cut_layout": format_cut_layout(position.input_dimensions, outputs),
    }


def _source_row_numbers_from_position(position: PlanPosition) -> list[int] | None:
    payload = position.source_payload or {}
    raw_row_numbers = payload.get("row_numbers")
    if isinstance(raw_row_numbers, list):
        result: list[int] = []
        for value in raw_row_numbers:
            try:
                result.append(int(value))
            except (TypeError, ValueError):
                continue
        if result:
            return result
    if position.source_row_number is not None:
        return [position.source_row_number]
    return None


async def _compute_position_stock_figures(
    db: AsyncSession,
    positions: list[PlanPosition],
    route_id_by_position: dict[int, int | None],
) -> dict[int, PositionStockFigures]:
    """Три числа индикатора остатка для списка позиций плана (#207).

    Для каждой позиции: резолвим effective_product_id, один раз на
    route_id грузим этапы, считаем «свободно на складах» / «доступно для
    позиции» / «дефицит». Позиция не вычитает сама себя, но чужие позиции
    того же артикула учитываются — поэтому считаем всё разом, без N+1.

    `route_id_by_position` — действующий маршрут строки (снимок резолва), тот
    же, что уходит в ячейку: индикатор не должен считаться по другому маршруту,
    чем показан оператору.
    """
    from sqlalchemy.orm import selectinload

    from app.services.position_remainders import compute_position_stock_figures
    from app.services.production_planning_rows import _resolve_effective_product_ids

    if not positions:
        return {}

    # Резолвим продукты для каждой позиции (включая оба компонента пары).
    # Кэш пар общий на вызов (#292/#298): без него каждая парная позиция
    # без снапшота ходит в resolve_pair_by_component_skus заново.
    pair_cache = PairResolutionCache()
    effective_products_by_id: dict[int, list[int]] = {
        p.id: await _resolve_effective_product_ids(db, p, cache=pair_cache)
        for p in positions
    }

    # Собираем уникальные route_id'ы.
    unique_route_ids = {
        route_id
        for route_id in route_id_by_position.values()
        if route_id is not None
    }
    route_steps_by_route_id: dict[int, list[dict]] = {}
    if unique_route_ids:
        rows = (
            await db.execute(
                select(RouteStage, Section)
                .options(selectinload(RouteStage.operations))
                .join(Section, RouteStage.section_id == Section.id)
                .where(RouteStage.route_id.in_(unique_route_ids))
                .where(Section.is_active == True)
                .order_by(RouteStage.route_id, RouteStage.sequence)
            )
        ).all()
        for stage, section in rows:
            route_steps_by_route_id.setdefault(stage.route_id, []).append(
                {
                    "sequence": stage.sequence,
                    "section_id": section.id,
                    "operation_codes": {op.operation_code for op in (stage.operations or [])},
                }
            )

    result: dict[int, PositionStockFigures] = {}
    indicator_targets: list[tuple[int, list[int], float]] = []
    for p in positions:
        route_id = route_id_by_position.get(p.id)
        steps = route_steps_by_route_id.get(route_id) if route_id else None
        if not steps:
            # Нет маршрута — нет и данных о наличии: индикатор не
            # показывается, а не показывается ноль (#207).
            result[p.id] = PositionStockFigures(None, None, None)
            continue
        indicator_targets.append(
            (
                p.id,
                effective_products_by_id.get(p.id) or [],
                float(p.quantity or 0),
            )
        )
    result.update(await compute_position_stock_figures(db, indicator_targets))
    return result


ALL_POSITIONS_PLANNING_STATUSES = (
    PlanPositionStatus.draft,
    PlanPositionStatus.invalid,
    PlanPositionStatus.valid,
)

# Единая таблица «поле ?sort= → выражение SQL» для списка позиций всех планов.
# Она же — источник истины для валидации: apply_sort отвечает 400 на поле,
# которого здесь нет, поэтому поле нельзя забыть прописать (или, наоборот,
# объявить, но не резолвить).
#
# Значение — выражение SQLAlchemy для прямой колонки plan_positions либо
# callable для полей, чьё выражение строится на каждый запрос (скалярный
# подзапрос длины задания, счётчик ошибок валидации).
_ALL_POSITIONS_SORT_COLUMNS: dict[str, object] = {
    "id": PlanPosition.id,
    "source_row_number": PlanPosition.source_row_number,
    "source_sku": PlanPosition.source_sku,
    "source_name": PlanPosition.source_name,
    "quantity": PlanPosition.quantity,
    # Статусы — enum, сортируем по имени значения, а не по внутреннему порядку.
    "status": lambda: cast(PlanPosition.status, String),
    "validation_status": lambda: cast(PlanPosition.validation_status, String),
    "dimensions": lambda: _position_task_length_mm_expr(),
    # Счётчик ошибок валидации — тот же, что фильтр has_errors.
    "errors": lambda: sa_func.coalesce(
        sa_func.jsonb_array_length(PlanPosition.validation_errors), 0
    ),
    # Имя маршрута — материализованный резолв позиции (тот же, что в ячейке и
    # в фильтре, #548). У позиции без маршрута значения нет, и она уходит в
    # конец (_ALL_POSITIONS_SORT_NULLS_LAST_FIELDS).
    "route": lambda: _position_route_name_expr(),
    # Счётчик предупреждений — тот же, что фильтр has_warnings.
    "warnings": lambda: sa_func.coalesce(
        sa_func.jsonb_array_length(PlanPosition.validation_warnings), 0
    ),
}

# Курируемый набор полей сортировки: контракт для фронта. Валидация идёт по
# _ALL_POSITIONS_SORT_COLUMNS, поэтому набор выводится из таблицы, а не живёт
# отдельно.
ALL_POSITIONS_SORT_FIELDS = frozenset(_ALL_POSITIONS_SORT_COLUMNS)

# Поля, где значение может быть пустым: безразмерные позиции (NULL), позиции
# без наименования и без маршрута. Пустые уходят в конец в ЛЮБОМ направлении
# (в Postgres DESC по умолчанию ставит NULL первым — оператор кликнул
# «спустить», а пустые уехали наверх).
_ALL_POSITIONS_SORT_NULLS_LAST_FIELDS = ("dimensions", "source_name", "route")

# Сортировка по умолчанию — порядок строк импорта (тот же, что был до
# перехода на общий контракт ``?sort=``).
_ALL_POSITIONS_SORT_DEFAULT = SortClause("source_row_number", "asc")


# Длина/габарит задания позиции в SQL — общий с execution-страницей:
# источники — вход позиции, fallback — единственный выход (тикет #92, #95).
def _position_task_length_mm_expr():
    from app.services.production_planning_rows import (
        _position_task_length_mm_expr as _impl,
    )
    return _impl()


def _position_task_dimensions_expr():
    from app.services.production_planning_rows import (
        _position_task_dimensions_expr as _impl,
    )
    return _impl()


class AllPlanPositionsListResponse(BaseModel):
    positions: list[PlanPositionOut]
    total: int
    limit: int
    offset: int


def _position_route_name_expr():
    """Имя «Маршрута» — одно значение для фильтра, сортировки и справочника.

    Общее выражение со страницей строк (`position_route_snapshot.route_name_expr`):
    материализованный резолв (#548) — то же, что печатает ячейка. Строка без
    материализации (старый INSERT, демо-сид) падает обратно на сохранённое
    назначение: скалярный подзапрос вместо join — фильтр, сортировка и
    справочник не должны тянуть второй join к той же таблице.
    """
    return route_name_expr(
        select(ProductionRoute.name)
        .where(ProductionRoute.id == PlanPosition.route_id)
        .scalar_subquery()
    )


def _position_route_id_expr():
    """Действующий ``route_id`` — то же, что у имени выше (для ``has_route``)."""
    return sa_case(
        (
            PlanPosition.route_resolved_at.isnot(None),
            PlanPosition.route_resolved_id,
        ),
        else_=PlanPosition.route_id,
    )


def _apply_all_positions_filters(
    stmt,
    *,
    search: str | None,
    status: str | None,
    validation_status: str | None,
    source_sku: str | None,
    source_name: str | None,
    route_name: str | None,
    has_route: str | None,
    has_errors: str | None,
    has_warnings: str | None,
    dimensions: str | None = None,
    plan_position_id: int | None = None,
):
    stmt = stmt.join(ProductionPlan, PlanPosition.production_plan_id == ProductionPlan.id).where(
        ProductionPlan.deleted_at.is_(None)
    )
    stmt = stmt.where(
        PlanPosition.status.in_(ALL_POSITIONS_PLANNING_STATUSES),
        PlanPosition.deleted_at.is_(None),
    )

    if plan_position_id is not None:
        stmt = stmt.where(PlanPosition.id == plan_position_id)

    if status:
        try:
            status_enum = PlanPositionStatus(status)
        except ValueError:
            status_enum = None
        if status_enum in ALL_POSITIONS_PLANNING_STATUSES:
            stmt = stmt.where(PlanPosition.status == status_enum)

    if validation_status:
        try:
            validation_enum = PlanPositionValidationStatus(validation_status)
        except ValueError:
            validation_enum = None
        if validation_enum is not None:
            stmt = stmt.where(PlanPosition.validation_status == validation_enum)

    if source_sku:
        stmt = stmt.where(PlanPosition.source_sku.ilike(f"%{source_sku}%"))
    if source_name:
        stmt = stmt.where(PlanPosition.source_name.ilike(f"%{source_name}%"))

    if route_name:
        # То же значение, что отдаёт справочник колонки: позиция без маршрута
        # подписана «Не назначен» (`_plan_position_column_value_sources`).
        stmt = stmt.where(
            sa_func.coalesce(_position_route_name_expr(), "Не назначен").ilike(
                f"%{route_name}%"
            )
        )

    if dimensions:
        from app.domain.dimensions import parse_dimensions_filter
        from app.stock.services import dimensions_match_clause

        dims_active, dims = parse_dimensions_filter(dimensions)
        if dims_active:
            stmt = stmt.where(
                dimensions_match_clause(_position_task_dimensions_expr(), dims)
            )

    if has_route == "yes":
        stmt = stmt.where(_position_route_id_expr().is_not(None))
    elif has_route == "no":
        stmt = stmt.where(_position_route_id_expr().is_(None))

    errors_len = sa_func.coalesce(sa_func.jsonb_array_length(PlanPosition.validation_errors), 0)
    if has_errors == "yes":
        stmt = stmt.where(errors_len > 0)
    elif has_errors == "no":
        stmt = stmt.where(errors_len == 0)

    warnings_len = sa_func.coalesce(sa_func.jsonb_array_length(PlanPosition.validation_warnings), 0)
    if has_warnings == "yes":
        stmt = stmt.where(warnings_len > 0)
    elif has_warnings == "no":
        stmt = stmt.where(warnings_len == 0)

    if search:
        search_like = f"%{search}%"
        stmt = stmt.outerjoin(Product, Product.id == PlanPosition.product_id)
        stmt = stmt.where(
            or_(
                PlanPosition.source_sku.ilike(search_like),
                PlanPosition.source_name.ilike(search_like),
                Product.sku.ilike(search_like),
                Product.name.ilike(search_like),
            )
        )

    return stmt




def _plan_position_column_value_sources() -> dict[
    str, tuple[object, Callable[[Any], str | None], bool, str | None]
]:
    """Таблица «колонка попапера → выражение, подпись, skipEmpty, фильтр».

    Значение обязано совпадать с тем, что печатает ``ColumnSpec.cellValue``
    (``features/planning/lib/planColumns.ts``), иначе выбранное в поповере
    значение не сузит таблицу. Набор колонок и параметры фильтра, снимаемые
    для своей колонки, выводятся из этой таблицы: отдельного списка нет.
    Колонки, которые фильтрует сам экран (``clientOnly``: «Id», «Строка»,
    «Кол-во»), сюда не входят — у них остаётся локальный список по загруженной
    странице.
    """
    return {
        # «Строка» на экране считается по `source_row_numbers` (клиентская
        # колонка), но контракт ручки перечисляет поле списка — отдаём его.
        # Своего фильтра у поля нет: параметра `source_row_number` в списке нет.
        "source_row_number": (
            PlanPosition.source_row_number,
            column_values.empty_text_value,
            False,
            None,
        ),
        "source_sku": (
            PlanPosition.source_sku,
            column_values.text_value,
            False,
            "source_sku",
        ),
        # Пустое наименование в список не попадает (`skipEmptyValues`).
        "source_name": (
            PlanPosition.source_name,
            column_values.text_value,
            True,
            "source_name",
        ),
        "route": (
            # Материализованный резолв позиции — тот же, что печатает ячейка и
            # читает фильтр `route_name` (#548). Динамически подобранный маршрут
            # в SQL не выразить, поэтому он сохраняется в позицию.
            sa_func.coalesce(_position_route_name_expr(), "Не назначен"),
            column_values.text_value,
            False,
            "route_name",
        ),
        "status": (
            cast(PlanPosition.status, String),
            column_values.text_value,
            False,
            "status",
        ),
        "validation_status": (
            cast(PlanPosition.validation_status, String),
            column_values.text_value,
            False,
            "validation_status",
        ),
        # Счётчик ошибок — тот же, что фильтр `has_errors` и сортировка.
        "errors": (
            sa_func.coalesce(
                sa_func.jsonb_array_length(PlanPosition.validation_errors), 0
            ),
            column_values.text_value,
            False,
            "has_errors",
        ),
        # Счётчик предупреждений — `positionWarnings(row).length` на фронте.
        "warnings": (
            sa_func.coalesce(
                sa_func.jsonb_array_length(PlanPosition.validation_warnings), 0
            ),
            column_values.text_value,
            False,
            "has_warnings",
        ),
        "dimensions": (
            _position_task_dimensions_expr(),
            column_values.json_value,
            False,
            "dimensions",
        ),
    }


#: Колонки, для которых сервер отдаёт справочник значений. Выводится из
#: таблицы выше: объявить колонку и не резолвить её нельзя.
PLAN_POSITION_COLUMN_VALUE_FIELDS = frozenset(
    _plan_position_column_value_sources()
)

#: Параметр фильтра списка, который снимается для своей колонки: список не
#: должен схлопываться к уже выбранному значению. «Маршрут» фильтруется по
#: имени (`route_name`), а значение колонки — тоже имя маршрута. Выводится из
#: таблицы выше, а не перечисляется вторым списком.
_PLAN_COLUMN_VALUE_OWN_FILTERS: dict[str, str] = {
    column: own_filter
    for column, (_, _, _, own_filter) in (
        _plan_position_column_value_sources().items()
    )
    if own_filter is not None
}


async def _all_plan_positions_column_values(
    db: AsyncSession,
    *,
    column: str,
    limit: int,
    search: str | None,
    status: str | None,
    validation_status: str | None,
    source_sku: str | None,
    source_name: str | None,
    route_name: str | None,
    has_route: str | None,
    has_errors: str | None,
    has_warnings: str | None,
    dimensions: str | None,
) -> dict:
    """Справочник значений колонки «Планирования» под фильтрами списка."""
    if column not in PLAN_POSITION_COLUMN_VALUE_FIELDS:
        raise UnknownColumnValueField(
            f"колонка {column!r} не отдаёт справочник значений"
        )
    filters = {
        "search": search,
        "status": status,
        "validation_status": validation_status,
        "source_sku": source_sku,
        "source_name": source_name,
        "route_name": route_name,
        "has_route": has_route,
        "has_errors": has_errors,
        "has_warnings": has_warnings,
        "dimensions": dimensions,
    }
    own_filter = _PLAN_COLUMN_VALUE_OWN_FILTERS.get(column)
    if own_filter is not None:
        filters[own_filter] = None
    # Маршрут читается из самой позиции (материализованный резолв, #548),
    # поэтому join к `production_routes` больше не нужен: связь 1:1 по PK
    # ничего не размножала, но была лишним чтением.
    stmt = select(PlanPosition)
    stmt = _apply_all_positions_filters(stmt, **filters)
    expression, render, skip_empty, _own_filter = (
        _plan_position_column_value_sources()[column]
    )
    return await column_values.get_column_values(
        db,
        stmt=stmt,
        value_expr=expression,
        limit=limit,
        render=render,
        skip_empty=skip_empty,
    )


def _build_plan_position_out(
    p: PlanPosition,
    route_info: Any,
    hanger_value: Any,
    figures: PositionStockFigures,
) -> PlanPositionOut:
    from app.domain.dimensions import format_dimensions
    from app.services.plan_position_hanger import position_dimensions_for_task

    task_dims = position_dimensions_for_task(p)
    # Все поля маршрута — из одного источника (#548): снимок, а без снимка —
    # живой резолв. Смешивать нельзя: при пропущенной инвалидации ячейка
    # показывала один маршрут, а подпись источника — другой.
    route_view = effective_route_view(p, route_info)
    return PlanPositionOut(
        id=p.id,
        production_plan_id=p.production_plan_id,
        source_sku=p.source_sku,
        source_name=p.source_name,
        quantity=str(p.quantity),
        status=p.status.value,
        validation_status=p.validation_status.value,
        errors=[format_validation_error(e) for e in (p.validation_errors or [])],
        validation_warnings=p.validation_warnings or [],
        source_row_number=p.source_row_number,
        source_row_numbers=_source_row_numbers_from_position(p),
        source_ref=p.source_ref,
        product_id=p.product_id,
        route_id=route_view.route_id,
        route_profile_id=p.route_profile_id,
        route_name=route_view.route_name,
        route_source=route_view.source,
        route_origin=route_view.route_origin,
        route_match_quality=route_view.route_match_quality,
        route_match_reason=route_view.route_match_reason,
        route_assigned_at=route_view.route_assigned_at.isoformat() if route_view.route_assigned_at else None,
        route_manual_confirmed_at=(
            route_view.route_manual_confirmed_at.isoformat() if route_view.route_manual_confirmed_at else None
        ),
        route_error=route_view.error,
        raw_excel_row=(p.source_payload or {}).get("raw_excel_row"),
        payload=p.source_payload,
        **figures.as_fields(),
        quantity_per_hanger=hanger_value.quantity_per_hanger,
        quantity_per_hanger_source=hanger_value.source,
        route_has_anodizing=hanger_value.applicable,
        dimensions=task_dims,
        dimensions_label=format_dimensions(task_dims),
        **_position_operation_fields(p),
    )


async def _serialize_plan_positions(
    db: AsyncSession,
    positions: list[PlanPosition],
) -> list[PlanPositionOut]:
    if not positions:
        return []

    # Батч-резолв маршрутов (#298) вместо поштучного в цикле: ключ кэша
    # включает source_payload, поэтому уникален почти всегда и мемоизация
    # не помогала. Результат тот же — по позиции.
    route_info_by_id = await resolve_position_routes_batch(db, positions)
    # Все поля маршрута ответа — из одного источника (#548): снимок, а при его
    # отсутствии — живой резолв. Индикатор остатка и норма подвеса читают тот
    # же действующий маршрут, что уйдёт в ячейку.
    route_view_by_id = {
        p.id: effective_route_view(p, route_info_by_id[p.id]) for p in positions
    }
    route_id_by_position = {
        p.id: route_view_by_id[p.id].route_id for p in positions
    }

    stock_figures_by_id = await _compute_position_stock_figures(
        db, positions, route_id_by_position
    )
    hanger_values = await resolve_positions_hanger(
        db,
        positions,
        route_ids_by_position=route_id_by_position,
    )

    result: list[PlanPositionOut] = []
    for p in positions:
        route_info = route_info_by_id[p.id]
        hanger_value = hanger_values[p.id]
        figures = stock_figures_by_id.get(
            p.id, PositionStockFigures(None, None, None)
        )
        result.append(
            _build_plan_position_out(
                p=p,
                route_info=route_info,
                hanger_value=hanger_value,
                figures=figures,
            )
        )
    return result


@router.get("/all-files", response_model=list[PlanFileInfo], dependencies=[Depends(require_role(list(READER_ROLES)))])
async def all_plan_files(
    include_hidden: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
) -> list[PlanFileInfo]:
    """Файлы всех планов; `include_hidden=true` добавляет убранные из списка (ADR-0056)."""
    batches = (
        await db.execute(
            _plan_files_query(include_hidden=include_hidden)
            .order_by(ImportBatch.created_at.desc())
        )
    ).all()
    return [_plan_file_info(batch, file, change_set_id, applied_at) for batch, file, change_set_id, applied_at in batches]


@router.get(
    "/all-positions",
    response_model=AllPlanPositionsListResponse,
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
async def all_plan_positions(
    search: str | None = Query(default=None, description="Поиск по source_sku, source_name, product sku/name"),
    status: str | None = Query(default=None, description="Фильтр статуса: draft, valid, invalid"),
    validation_status: str | None = Query(default=None, description="Фильтр validation_status"),
    source_sku: str | None = Query(default=None, description="Column filter: ILIKE по source_sku"),
    source_name: str | None = Query(default=None, description="Column filter: ILIKE по source_name"),
    route_name: str | None = Query(
        default=None,
        description="Column filter: ILIKE по имени маршрута; «Не назначен» — позиции без маршрута",
    ),
    has_route: str | None = Query(default=None, description="Фильтр маршрута: yes | no"),
    has_errors: str | None = Query(default=None, description="Фильтр ошибок валидации: yes | no"),
    has_warnings: str | None = Query(default=None, description="Фильтр предупреждений импорта: yes | no"),
    dimensions: str | None = Query(
        default=None,
        description='Column filter: exact JSON match on position task dimensions, e.g. {"length_mm":2700} or null',
    ),
    plan_position_id: int | None = Query(
        default=None,
        description="Точное совпадение по id позиции",
    ),
    sort: str | None = Query(
        default=None,
        description="Comma-separated sort rules: field:asc|desc, e.g. source_row_number:asc,id:asc",
    ),
    limit: int = page_limit(),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> AllPlanPositionsListResponse:
    """Return paginated positions from all production plans in planning stage (draft/invalid/valid)."""
    from app.domain.dimensions import DimensionsValidationError, parse_dimensions_filter

    try:
        parse_dimensions_filter(dimensions)
    except DimensionsValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    stmt = select(PlanPosition)
    stmt = _apply_all_positions_filters(
        stmt,
        search=search,
        status=status,
        validation_status=validation_status,
        source_sku=source_sku,
        source_name=source_name,
        route_name=route_name,
        has_route=has_route,
        has_errors=has_errors,
        has_warnings=has_warnings,
        dimensions=dimensions,
        plan_position_id=plan_position_id,
    )

    count_stmt = select(sa_func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar() or 0

    # Сортировка разбирается до выполнения запроса: неизвестное поле — 400, а не
    # пустая выборка. Приоритеты слева направо, в конце tiebreaker по PK.
    sort_clauses = parse_sort(sort, default=_ALL_POSITIONS_SORT_DEFAULT)
    stmt = apply_sort(
        stmt,
        sort_clauses,
        _ALL_POSITIONS_SORT_COLUMNS,
        tiebreaker=PlanPosition.id,
        nulls_last=_ALL_POSITIONS_SORT_NULLS_LAST_FIELDS,
    )
    positions = (await db.execute(stmt.limit(limit).offset(offset))).scalars().all()

    serialized = await _serialize_plan_positions(db, positions)
    return AllPlanPositionsListResponse(
        positions=serialized,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/all-positions/column-values",
    response_model=ColumnValuesOut,
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
async def all_plan_positions_column_values(
    column: str = Query(
        description=(
            "Column field: source_row_number | source_sku | source_name | route | "
            "status | validation_status | errors | warnings | dimensions"
        )
    ),
    search: str | None = Query(default=None, description="Поиск по source_sku, source_name, product sku/name"),
    status: str | None = Query(default=None, description="Фильтр статуса: draft, valid, invalid"),
    validation_status: str | None = Query(default=None, description="Фильтр validation_status"),
    source_sku: str | None = Query(default=None, description="Column filter: ILIKE по source_sku"),
    source_name: str | None = Query(default=None, description="Column filter: ILIKE по source_name"),
    route_name: str | None = Query(
        default=None,
        description="Column filter: ILIKE по имени маршрута; «Не назначен» — позиции без маршрута",
    ),
    has_route: str | None = Query(default=None, description="Фильтр маршрута: yes | no"),
    has_errors: str | None = Query(default=None, description="Фильтр ошибок валидации: yes | no"),
    has_warnings: str | None = Query(default=None, description="Фильтр предупреждений импорта: yes | no"),
    dimensions: str | None = Query(
        default=None,
        description='Column filter: exact JSON match on position task dimensions, e.g. {"length_mm":2700} or null',
    ),
    limit: int = Query(default=1000, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
) -> ColumnValuesOut:
    """Значения колонки попапера по всей выборке, а не по загруженной странице.

    Пагинация и сортировка списка сюда не принимаются: они меняют страницу, а
    не домен значений. Фильтр самой колонки отбрасывает сервис — иначе список
    схлопнулся бы к уже выбранному значению.
    """
    from app.domain.dimensions import DimensionsValidationError, parse_dimensions_filter

    try:
        parse_dimensions_filter(dimensions)
    except DimensionsValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        return await _all_plan_positions_column_values(
            db,
            column=column,
            limit=limit,
            search=search,
            status=status,
            validation_status=validation_status,
            source_sku=source_sku,
            source_name=source_name,
            route_name=route_name,
            has_route=has_route,
            has_errors=has_errors,
            has_warnings=has_warnings,
            dimensions=dimensions,
        )
    except UnknownColumnValueField as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/cancelled-positions",
    response_model=list[PlanPositionOut],
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
async def cancelled_positions(db: AsyncSession = Depends(get_db)) -> list[PlanPositionOut]:
    """Return cancelled positions (for execution history/audit view)."""
    positions = (
        await db.execute(
            select(PlanPosition)
            .join(ProductionPlan, PlanPosition.production_plan_id == ProductionPlan.id)
            .where(ProductionPlan.deleted_at.is_(None))
            .where(PlanPosition.status == PlanPositionStatus.cancelled)
            .where(PlanPosition.deleted_at.is_(None))
            .order_by(PlanPosition.source_row_number, PlanPosition.id)
        )
    ).scalars().all()

    return await _serialize_plan_positions(db, positions)


@router.get("/{production_plan_id}/all-positions", dependencies=[Depends(require_role(list(READER_ROLES)))])
async def all_positions(production_plan_id: int, db: AsyncSession = Depends(get_db)) -> list[PlanPositionOut]:
    await _require_visible_plan(db, production_plan_id)

    positions = (
        await db.execute(
            select(PlanPosition)
            .where(PlanPosition.production_plan_id == production_plan_id)
            .where(PlanPosition.status.in_([PlanPositionStatus.draft, PlanPositionStatus.invalid, PlanPositionStatus.valid]))
            .where(PlanPosition.deleted_at.is_(None))
            .order_by(PlanPosition.source_row_number, PlanPosition.id)
        )
    ).scalars().all()

    return await _serialize_plan_positions(db, positions)


class BatchAssignRouteIn(BaseModel):
    position_ids: list[int]
    route_id: int | None


class BatchAssignRouteOut(BaseModel):
    updated_count: int
    route_id: int | None
    route_name: str | None


@router.post("/positions/batch-assign-route", response_model=BatchAssignRouteOut)
async def batch_assign_route_global(
    payload: BatchAssignRouteIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(list(PLAN_WRITER_ROLES))),
) -> BatchAssignRouteOut:
    """Assign route to positions by their IDs, regardless of which plan they belong to."""
    if not payload.position_ids:
        raise HTTPException(status_code=400, detail="Поле position_ids не может быть пустым")

    route_name = None
    if payload.route_id is not None:
        route = await db.get(ProductionRoute, payload.route_id)
        if route is None:
            raise HTTPException(status_code=404, detail="Маршрут не найден")
        if not route.is_active:
            raise HTTPException(status_code=400, detail="Маршрут неактивен")
        route_name = route.name

    positions = (
        await db.execute(
            select(PlanPosition).where(
                PlanPosition.id.in_(payload.position_ids),
            )
        )
    ).scalars().all()
    for plan_id in {position.production_plan_id for position in positions}:
        await _reject_legacy_plan_mutation(db, plan_id)

    for pos in positions:
        pos.route_id = payload.route_id
        if payload.route_id is None:
            pos.route_origin = None
            pos.route_match_quality = None
            pos.route_match_reason = None
            pos.route_assigned_at = None
            pos.route_manual_confirmed_at = None
        else:
            now = datetime.now(UTC)
            pos.route_origin = PlanPositionRouteOrigin.manual_confirmed
            pos.route_match_quality = None
            pos.route_match_reason = None
            pos.route_assigned_at = now
            pos.route_manual_confirmed_at = now

    # Ячейка, фильтр, сортировка и справочник читают материализованный резолв
    # (#548). Назначение — руками; сброс (`route_id = NULL`) возвращает позицию
    # правилам, и материализация обязана это отразить здесь же.
    await refresh_position_route_snapshots(db, positions)

    # Запись лога аудита (назначение маршрута)
    from app.models.audit_log import AuditAction, AuditEntityType
    from app.services.audit_log_service import log_action
    route_details = f"маршрут '{route_name}'" if route_name else "автоматический маршрут (сброшен)"
    
    # Для группового действия логируем изменения для каждой позиции
    changes_dict = {}
    for pos in positions:
        changes_dict[str(pos.id)] = {"before": {"route_id": pos.route_id}, "after": {"route_id": payload.route_id}}
        
    await log_action(
        db,
        status="success",
        title="Назначение маршрута",
        message=f"Позициям плана [{', '.join(map(str, payload.position_ids))}] назначен {route_details}.",
        user=current_user,
        action=AuditAction.UPDATE,
        entity_type=AuditEntityType.PLAN_POSITION,
        changes=changes_dict,
    )

    await db.commit()

    return BatchAssignRouteOut(
        updated_count=len(positions),
        route_id=payload.route_id,
        route_name=route_name,
    )


@router.post("/{production_plan_id}/positions/batch-assign-route", response_model=BatchAssignRouteOut)
async def batch_assign_route(
    production_plan_id: int,
    payload: BatchAssignRouteIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(list(PLAN_WRITER_ROLES))),
) -> BatchAssignRouteOut:
    print(f"DEBUG batch_assign_route: plan_id={production_plan_id}, position_ids={payload.position_ids}, route_id={payload.route_id}")

    await _require_visible_plan(db, production_plan_id)
    await _reject_legacy_plan_mutation(db, production_plan_id)

    if not payload.position_ids:
        raise HTTPException(status_code=400, detail="Поле position_ids не может быть пустым")

    route_name = None
    if payload.route_id is not None:
        route = await db.get(ProductionRoute, payload.route_id)
        if route is None:
            raise HTTPException(status_code=404, detail="Маршрут не найден")
        if not route.is_active:
            raise HTTPException(status_code=400, detail="Маршрут неактивен")
        route_name = route.name

    positions = (
        await db.execute(
            select(PlanPosition).where(
                PlanPosition.id.in_(payload.position_ids),
                PlanPosition.production_plan_id == production_plan_id,
            )
        )
    ).scalars().all()

    if len(positions) != len(payload.position_ids):
        raise HTTPException(status_code=400, detail="Некоторые позиции не найдены или принадлежат другому плану")

    for pos in positions:
        pos.route_id = payload.route_id
        if payload.route_id is None:
            pos.route_origin = None
            pos.route_match_quality = None
            pos.route_match_reason = None
            pos.route_assigned_at = None
            pos.route_manual_confirmed_at = None
        else:
            now = datetime.now(UTC)
            pos.route_origin = PlanPositionRouteOrigin.manual_confirmed
            pos.route_match_quality = None
            pos.route_match_reason = None
            pos.route_assigned_at = now
            pos.route_manual_confirmed_at = now

    # То же, что у глобальной ручки: назначение/сброс — новая точка резолва.
    await refresh_position_route_snapshots(db, positions)

    # Запись лога аудита (назначение маршрута)
    from app.models.audit_log import AuditAction, AuditEntityType
    from app.services.audit_log_service import log_action
    route_details = f"маршрут '{route_name}'" if route_name else "автоматический маршрут (сброшен)"
    
    changes_dict = {}
    for pos in positions:
        changes_dict[str(pos.id)] = {"before": {"route_id": pos.route_id}, "after": {"route_id": payload.route_id}}

    await log_action(
        db,
        status="success",
        title="Назначение маршрута",
        message=f"Позициям плана [{', '.join(map(str, payload.position_ids))}] назначен {route_details} в плане #{production_plan_id}.",
        user=current_user,
        action=AuditAction.UPDATE,
        entity_type=AuditEntityType.PLAN_POSITION,
        changes=changes_dict,
    )

    await db.commit()

    return BatchAssignRouteOut(
        updated_count=len(positions),
        route_id=payload.route_id,
        route_name=route_name,
    )


class DuplicateGroup(BaseModel):
    source_fingerprint: str
    positions: list[dict]


@router.get(
    "/{production_plan_id}/duplicates",
    response_model=list[DuplicateGroup],
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
async def find_plan_duplicates(production_plan_id: int, db: AsyncSession = Depends(get_db)) -> list[DuplicateGroup]:
    """Find duplicate positions by unique Excel row fingerprint within a production plan."""
    await _require_visible_plan(db, production_plan_id)
    positions = (
        await db.execute(
            select(PlanPosition)
            .where(
                PlanPosition.production_plan_id == production_plan_id,
                PlanPosition.status != PlanPositionStatus.cancelled,
                PlanPosition.deleted_at.is_(None),
            )
            .order_by(PlanPosition.source_sku, PlanPosition.source_row_number)
        )
    ).scalars().all()

    from collections import defaultdict

    groups: dict[str, list[dict]] = defaultdict(list)

    for p in positions:
        key = p.source_fingerprint or p.source_row_hash or f"id:{p.id}"
        groups[key].append({
            "id": p.id,
            "source_sku": p.source_sku,
            "source_name": p.source_name,
            "quantity": str(p.quantity),
            "source_row_number": p.source_row_number,
            "status": p.status.value,
            "validation_errors": p.validation_errors or [],
            "validation_warnings": p.validation_warnings or [],
            "source_fingerprint": p.source_fingerprint,
            "source_row_hash": p.source_row_hash,
        })

    result = []
    for fp, positions_list in groups.items():
        if len(positions_list) > 1:
            result.append(
                DuplicateGroup(
                    source_fingerprint=fp,
                    positions=positions_list,
                )
            )

    return result


@router.get("/{production_plan_id}/batches/{batch_id}/preview", dependencies=[Depends(require_role(list(READER_ROLES)))])
async def batch_preview(production_plan_id: int, batch_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    await _require_visible_plan(db, production_plan_id)
    from app.models.production_plan import PlanChangeItem

    change_set = (
        await db.execute(
            select(PlanChangeSet).where(
                PlanChangeSet.production_plan_id == production_plan_id,
                PlanChangeSet.import_batch_id == batch_id,
            )
        )
    ).scalar_one_or_none()
    if change_set is None:
        raise HTTPException(status_code=404, detail="Набор изменений для партии не найден")

    items = (
        await db.execute(
            select(PlanChangeItem).where(PlanChangeItem.change_set_id == change_set.id).order_by(PlanChangeItem.source_row_number)
        )
    ).scalars().all()
    return {
        "batch_id": batch_id,
        "change_set_id": change_set.id,
        "items": [
            {
                "id": item.id,
                "change_action": item.change_action.value,
                "source_sku": (item.after_data or {}).get("source_sku", ""),
                "source_name": (item.after_data or {}).get("source_name", ""),
                "quantity": (item.after_data or {}).get("quantity", ""),
                "status": item.status.value,
                "errors": item.errors or [],
                "warnings": item.warnings or [],
                "source_payload": (item.after_data or {}).get("source_payload"),
                "after_data": item.after_data,
            }
            for item in items
        ],
    }


_TRUNCATE_ALL_PRODUCTION_DATA = text("""
    TRUNCATE TABLE
        defect_items, defect_decisions, transfer_discrepancy_defect_items,
        defects, rework_tasks, stock_balances, stock_transactions, transfers,
        work_tasks, section_plan_lines, internal_plans,
        release_batch_positions, release_batches,
        plan_change_items, plan_change_sets,
        plan_positions, import_batches, import_files,
        production_plans,
        route_selection_rules, route_rule_profiles, production_routes,
        route_stages, route_operations, route_matching_rules, route_rule_conditions,
        import_templates
    CASCADE
""")

_TRUNCATE_ATTEMPTS = 5

# Полный сброс берёт ACCESS EXCLUSIVE сразу на всех таблицах, поэтому
# сталкивается с любой транзакцией, которая ещё держит блокировку. Такие
# транзакции — норма, а не аномалия: `get_db` коммитит ПОСЛЕ ответа
# (см. докстринг там), значит запрос, чей ответ уже ушёл, ещё секунду
# держит блокировки. В E2E это давало 500 на `reset-all` и грязные данные
# в следующем тесте.
#
# `lock_timeout` обязателен: без него ожидание блокировки не имеет предела.
# `deadlock_timeout` в Postgres срабатывает только на настоящем цикле
# ожидания, а `TRUNCATE` против транзакции, которая просто держит блокировку,
# — это не цикл. Без предела запрос висел бы до бесконечности, а не
# повторялся.
_TRUNCATE_LOCK_TIMEOUT = "2s"

# SQLSTATE → что это за конфликт. Различаем по коду, а не по тексту: текст
# драйвера не контракт, «deadlock» в сообщении чужой ошибки дал бы ложный
# повтор, а настоящий дедлок с нестандартной формулировкой — пропуск.
_TRUNCATE_RETRY_CONFLICTS = {
    # lock_not_available — lock_timeout истёк, блокировку держит другая транзакция
    "55P03": "ожидание блокировки не уложилось в lock_timeout",
    # deadlock_detected — сервер сам разорвал цикл ожидания
    "40P01": "дедлок обнаружен сервером",
}


def _db_error_sqlstate(exc: BaseException) -> str | None:
    """SQLSTATE драйвера (`sqlstate` у psycopg, `pgcode` у asyncpg)."""
    orig = getattr(exc, "orig", None)
    if orig is None:
        return None
    for attr in ("sqlstate", "pgcode"):
        code = getattr(orig, attr, None)
        if code:
            return str(code).upper()
    return None


async def _truncate_all_production_data(db: AsyncSession) -> None:
    """`TRUNCATE ... CASCADE` с повтором по конфликту блокировок.

    Конфликт блокировок в Postgres — штатная транзиентная ситуация, её
    штатное лечение — повтор: откатываемся и пробуем снова. Ничего не
    маскируем: если конфликт не рассосался за `_TRUNCATE_ATTEMPTS`,
    ошибка уходит наверх.

    Вызывающий обязан снять атрибуцию аудита ДО вызова: откат здесь
    переводит ORM-объекты сессии в expired, и чтение их полей после
    повтора упало бы `MissingGreenlet`.
    """
    log = logging.getLogger(__name__)
    for attempt in range(1, _TRUNCATE_ATTEMPTS + 1):
        try:
            await db.execute(text(f"SET LOCAL lock_timeout = '{_TRUNCATE_LOCK_TIMEOUT}'"))
            # #288: TRUNCATE стирает и `import_files` — снимаем снимок путей ДО
            # него, чтобы на коммите файлы ушли вместе с записями («записи нет —
            # файла нет»). Снимок на каждую попытку: откат при конфликте
            # блокировок сбрасывает предыдущую очередь (слушатель
            # `import_storage`), а записи после отката живы — их надо заново
            # увидеть и записать.
            schedule_import_file_purge(db, await collect_recorded_import_paths(db))
            await db.execute(_TRUNCATE_ALL_PRODUCTION_DATA)
            return
        except DBAPIError as exc:
            sqlstate = _db_error_sqlstate(exc)
            conflict = _TRUNCATE_RETRY_CONFLICTS.get(sqlstate or "")
            if conflict is None or attempt == _TRUNCATE_ATTEMPTS:
                raise
            log.warning(
                "reset-all: %s (SQLSTATE %s) на попытке %d/%d, откат и повтор",
                conflict,
                sqlstate,
                attempt,
                _TRUNCATE_ATTEMPTS,
            )
            await db.rollback()
            await asyncio.sleep(0.2 * attempt)


def _require_production_reset_enabled() -> None:
    """Env-гейт полного сброса: вне dev/e2e ручки нет (issue #234).

    Отключённый флаг отвечает 404, а не 403: прод не должен подтверждать
    существование ручки. В сигнатуре маршрута эта зависимость объявлена
    ПОСЛЕ ролевой (`require_role`) — иначе аноним получал бы 404 вместо 401.
    """
    if not settings.ALLOW_PRODUCTION_RESET:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Не найдено")


@router.post("/reset-all", status_code=status.HTTP_204_NO_CONTENT)
async def reset_all_plans(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role([UserRole.admin])),
    _reset_enabled: None = Depends(_require_production_reset_enabled),
):
    """Удалить все производственные планы, связанные данные и справочники (маршруты, правила, импорты).

    Ручка — инструмент стенда: только `admin` и только при включённом
    `ALLOW_PRODUCTION_RESET` (`.env.dev`/`.env.e2e`).
    """
    # Атрибуция аудита снимается ДО сброса. Откат в цикле повтора делает
    # `current_user` expired, и чтение user.id / user.full_name после него
    # упало бы MissingGreenlet — то есть повтор, вылечивший TRUNCATE,
    # ломал эндпоинт на аудите и давал 500.
    user_id = current_user.id if current_user is not None else None
    user_name = current_user.full_name if current_user is not None else None

    await _truncate_all_production_data(db)

    # Запись лога аудита (полный сброс системы)
    from app.models.audit_log import AuditAction
    from app.services.audit_log_service import log_action
    await log_action(
        db,
        status="success",
        title="Сброс системы",
        message="Все производственные планы, связанные данные, справочники, маршруты и импорты были полностью удалены (TRUNCATE CASCADE).",
        user_id=user_id,
        user_name=user_name,
        action=AuditAction.DELETE,
    )

    await db.commit()


@router.patch("/{production_plan_id}/positions/{position_id}/quantity")
async def update_position_quantity(
    production_plan_id: int,
    position_id: int,
    payload: UpdatePositionQuantityIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(list(PLAN_WRITER_ROLES))),
) -> PlanPositionOut:
    """Update position quantity and optionally quantity_per_hanger in source_payload."""
    from app.models.production_plan import PlanPositionValidationStatus
    from app.services.plan_validation import validate_plan_position

    await _require_visible_plan(db, production_plan_id)
    position = await db.get(PlanPosition, position_id)
    if position is None or position.production_plan_id != production_plan_id:
        raise HTTPException(status_code=404, detail="Позиция не найдена")
    await _reject_legacy_plan_mutation(db, production_plan_id)

    if position.status not in (PlanPositionStatus.draft, PlanPositionStatus.invalid, PlanPositionStatus.valid):
        raise HTTPException(status_code=400, detail="Можно менять только черновики")

    if position.deleted_at is not None:
        raise HTTPException(status_code=400, detail="Позиция удалена")

    old_qty = position.quantity
    position.quantity = payload.quantity

    # Копия: JSONB не отслеживает in-place мутации, а переприсваивание того же
    # объекта SQLAlchemy считает отсутствием изменения — override не сохранился бы.
    source_payload = dict(position.source_payload or {})

    # Store original_quantity on first edit
    if "original_quantity" not in source_payload:
        source_payload["original_quantity"] = str(old_qty)

    if "quantity_per_hanger" in payload.model_fields_set:
        if payload.quantity_per_hanger is None:
            # Явный null — снятие ручного override позиции.
            source_payload.pop("quantity_per_hanger", None)
        else:
            source_payload["quantity_per_hanger"] = payload.quantity_per_hanger
    position.source_payload = source_payload

    position.validation_errors = await validate_plan_position(db, position)
    position.validation_status = (
        PlanPositionValidationStatus.valid
        if not position.validation_errors
        else PlanPositionValidationStatus.invalid
    )

    # Запись лога аудита (изменение количества)
    from app.models.audit_log import AuditAction, AuditEntityType
    from app.services.audit_log_service import log_action
    await log_action(
        db,
        status="success",
        title="Изменение количества",
        message=f"Количество в позиции плана #{position_id} (арт. {position.source_sku}) изменено с {old_qty} на {payload.quantity}.",
        user=current_user,
        product_sku=position.source_sku,
        qty_text=f"{old_qty} -> {payload.quantity}",
        action=AuditAction.UPDATE,
        entity_type=AuditEntityType.PLAN_POSITION,
        entity_id=position_id,
        changes={"before": {"quantity": str(old_qty)}, "after": {"quantity": str(payload.quantity)}},
    )

    await db.commit()
    await db.refresh(position)

    serialized = await _serialize_plan_positions(db, [position])
    return serialized[0]
