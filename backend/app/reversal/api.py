"""REST ресурс /actions — ядро Reversal (ADR-0019, тикет #114, D6).

  * GET  /actions/{id}/tree            → ActionTree
  * POST /actions/{id}/preview-reverse {cascade} → ReversalPreview + plan_token
  * POST /actions/{id}/reverse {plan_token, reason?} → ReversalResult
  * POST /actions/{id}/preview-amend {changes, cascade} → Preview + plan_token
  * POST /actions/{id}/amend {plan_token, reason?} → AmendResult   (#115)
  * POST /actions/{id}/hard-purge {dry_run, plan_token?} → HardPurgeOut (#118, admin)
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import READER_ROLES, WRITER_ROLES, get_current_user, require_role
from app.core.database import get_db
from app.core.sorting import SortClause, apply_sort, parse_sort
from app.models.action_journal import Action, ActionStatus
from app.models.user import User, UserRole
from app.reversal import errors
from app.reversal.schemas import (
    ActionNodeOut,
    ActionOut,
    ActionsListOut,
    AmendIn,
    AmendResultOut,
    BlockerOut,
    HardPurgeIn,
    HardPurgeOut,
    PreviewAmendIn,
    PreviewIn,
    PreviewOut,
    PurgePairOut,
    ReverseIn,
    ReverseResultOut,
    TreeNodeOut,
    TreeOut,
    WillReplayOut,
)
from app.reversal.service import reversal_service
from app.schemas.column_values import ColumnValuesOut
from app.services import column_values

router = APIRouter(prefix="/actions", tags=["reversal"])


#: Поля сортировки журнала: ровно те, у которых экран объявил `sortField`
#: (`frontend/src/features/reversal/lib/actionColumns.ts`). Набор выводится из
#: этой таблицы: поле вне её `apply_sort` отвергает с 400 (ADR-0034), молчаливой
#: подмены нет.
_ACTIONS_SORT_COLUMNS: dict[str, object] = {
    "id": Action.id,
    "action_type": Action.action_type,
    "ref_id": Action.ref_id,
    "actor": Action.actor,
    "status": Action.status,
    "created_at": Action.created_at,
}

#: Порядок без параметра — тот же, что был жёстко зашит до #541: свежие сверху.
_ACTIONS_SORT_DEFAULT = SortClause("id", "desc")

#: Пустые `ref_id`/`actor` уезжают в конец при любом направлении: `DESC` в
#: Postgres по умолчанию ставит NULL первым, и «спустить» показывало бы пустые
#: строки сверху.
_ACTIONS_SORT_NULLS_LAST = ("ref_id", "actor")

#: Колонки со справочником значений — ровно те, у которых на экране попапер.
#: Значение — то, что печатает ячейка: тип и статус приходят кодами и кодом же
#: фильтруют, подпись рисует `valueLabel` (ADR-0044).
_ACTION_COLUMN_VALUE_EXPRESSIONS: dict[str, object] = {
    "action_type": Action.action_type,
    "status": cast(Action.status, String),
}


def _apply_action_filters(
    stmt,
    *,
    action_type: str | None,
    status: str | None,
):
    """Фильтры списка журнала — одни для строк, счётчика и справочника."""
    if action_type:
        stmt = stmt.where(Action.action_type == action_type)
    if status:
        try:
            status_value = ActionStatus(status)
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"Неизвестный статус: {status}"
            ) from exc
        stmt = stmt.where(Action.status == status_value)
    return stmt


#: Типы действий, откат которых — отдельное право, а не обычная писательская
#: операция (ADR-0052 п.6). Откат импорта остатков меняет остатки склада
#: зеркальными компенсациями по всему батчу, поэтому его правит админ.
#: Гейт стоит здесь, а не только в эндпоинте истории импорта: иначе он
#: обходится этим же маршрутом за два клика. Второй, независимый гейт — по
#: состоянию батча (LIFO по складу) — живёт в компенсаторе.
ADMIN_ONLY_REVERSE_TYPES: frozenset[str] = frozenset({"import_remainders"})


async def _assert_reverse_allowed(
    db: AsyncSession, action_id: int, current_user: User
) -> None:
    """403, если действие откатывается не той ролью."""
    if current_user.role == UserRole.admin:
        return
    action = await db.get(Action, action_id)
    if action is not None and action.action_type in ADMIN_ONLY_REVERSE_TYPES:
        raise HTTPException(
            status_code=403,
            detail=(
                f"Откат действия {action.action_type} доступен только "
                "администратору"
            ),
        )

def _node_out(node) -> ActionNodeOut:
    return ActionNodeOut(
        id=node.id,
        action_type=node.action_type,
        ref_id=node.ref_id,
        status=node.status,
        depends_on=list(node.depends_on),
    )


def _blocker_out(b) -> BlockerOut:
    return BlockerOut(
        kind=b.kind,
        node_id=b.node_id,
        detail=b.detail,
        deficit=str(b.deficit) if b.deficit is not None else None,
        chain=list(b.chain) if b.chain is not None else None,
    )


@router.get(
    "",
    response_model=ActionsListOut,
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
async def list_actions(
    page: int = Query(1, ge=1),
    # Минимальный размер страницы — 200 (#552): журнал действий пагинируется
    # своей парой page/page_size, и 50 строк — тот же «вижу только первые 50».
    page_size: int = Query(200, ge=1, le=500),
    action_type: str | None = Query(None),
    status: str | None = Query(None),
    sort: str | None = Query(
        default=None,
        description=(
            "Comma-separated sort rules: field:asc|desc, "
            "e.g. actor:asc,created_at:desc"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> ActionsListOut:
    """Список журнала действий (тикет #117): пагинация page/page_size,
    фильтры action_type/status и общая сортировка `?sort=` (ADR-0034, #541)."""
    stmt = _apply_action_filters(
        select(Action), action_type=action_type, status=status
    )
    count_stmt = _apply_action_filters(
        select(func.count()).select_from(Action),
        action_type=action_type,
        status=status,
    )

    # Сортировка разбирается до выполнения запроса: неизвестное поле — 400, а не
    # пустая выборка. Порядок по умолчанию — прежний `id DESC`; tiebreaker по PK
    # держит страницы стабильными при равных значениях.
    stmt = apply_sort(
        stmt,
        parse_sort(sort, default=_ACTIONS_SORT_DEFAULT),
        _ACTIONS_SORT_COLUMNS,
        tiebreaker=Action.id,
        nulls_last=_ACTIONS_SORT_NULLS_LAST,
    )

    total = (await db.execute(count_stmt)).scalar_one()
    rows = (
        (
            await db.execute(
                stmt.offset((page - 1) * page_size).limit(page_size)
            )
        )
        .scalars()
        .all()
    )

    # #282: передача в журнале отмен без количества и номера выдачи —
    # «Отменить что?» по строке «Передача» не ответ. Одной пакетной
    # выборкой на страницу (N+1 сюда не тащим).
    from app.models.transfer import Transfer
    from app.transfers.queries import _fmt_qty

    transfer_ref_ids = [
        row.ref_id for row in rows if row.action_type == "transfer_send" and row.ref_id
    ]
    transfers_by_id: dict[int, tuple] = {}
    if transfer_ref_ids:
        transfers_by_id = {
            t_id: (t_no, t_qty, t_issue)
            for t_id, t_no, t_qty, t_issue in (
                await db.execute(
                    select(
                        Transfer.id, Transfer.transfer_no, Transfer.sent_quantity, Transfer.issue_no
                    ).where(Transfer.id.in_(transfer_ref_ids))
                )
            ).all()
        }

    items = []
    for row in rows:
        extra: dict[str, str | None] = {}
        tinfo = transfers_by_id.get(row.ref_id) if row.action_type == "transfer_send" else None
        if tinfo is not None:
            transfer_no, sent_quantity, issue_no = tinfo
            extra = {
                "quantity": _fmt_qty(sent_quantity),
                "transfer_no": transfer_no,
                "issue_no": issue_no,
            }
        items.append(
            ActionOut(
                id=row.id,
                action_type=row.action_type,
                ref_id=row.ref_id,
                actor=row.actor,
                status=row.status.value if hasattr(row.status, "value") else str(row.status),
                depends_on=list(row.depends_on or []),
                created_at=row.created_at.isoformat() if row.created_at else None,
                **extra,
            )
        )
    return ActionsListOut(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/column-values",
    response_model=ColumnValuesOut,
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
async def list_action_column_values(
    column: str = Query(description="Column field: action_type | status"),
    action_type: str | None = Query(None),
    status: str | None = Query(None),
    limit: int = Query(default=1000, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
) -> ColumnValuesOut:
    """Значения колонки попапера по всей выборке журнала, а не по странице.

    Пагинация и сортировка не принимаются: они меняют страницу, а не домен.
    Фильтр самой колонки снимается, чтобы список не схлопывался к уже
    выбранному значению; соседний фильтр журнала действует.
    """
    expression = _ACTION_COLUMN_VALUE_EXPRESSIONS.get(column)
    if expression is None:
        raise HTTPException(
            status_code=400,
            detail=f"колонка {column!r} не отдаёт справочник значений",
        )
    filters = {"action_type": action_type, "status": status}
    # Параметр фильтра колонки называется так же, как её поле: снимаем его.
    filters[column] = None
    stmt = _apply_action_filters(select(Action), **filters)
    values = await column_values.get_column_values(
        db,
        stmt=stmt,
        value_expr=expression,
        limit=limit,
    )
    return ColumnValuesOut(**values)


@router.get(
    "/{action_id}/tree",
    response_model=TreeOut,
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
async def get_action_tree(action_id: int, db: AsyncSession = Depends(get_db)) -> TreeOut:
    try:
        tree = await reversal_service.tree(db, action_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    def to_out(n) -> TreeNodeOut:
        return TreeNodeOut(
            id=n.id,
            action_type=n.action_type,
            ref_id=n.ref_id,
            status=n.status,
            depends_on=list(n.depends_on),
            children=[to_out(c) for c in n.children],
        )

    return TreeOut(root=to_out(tree.root), total_nodes=tree.total_nodes)


@router.post(
    "/{action_id}/preview-reverse",
    response_model=PreviewOut,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def preview_reverse(
    action_id: int,
    payload: PreviewIn | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> PreviewOut:
    await _assert_reverse_allowed(db, action_id, current_user)
    cascade = bool(payload and payload.cascade)
    try:
        preview = await reversal_service.preview_reverse(db, action_id, cascade=cascade)
    except errors.AlreadyReversed as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return PreviewOut(
        action_id=preview.action_id,
        cascade=preview.cascade,
        revert=[_node_out(n) for n in preview.revert],
        stays=[_node_out(n) for n in preview.stays],
        blockers=[_blocker_out(b) for b in preview.blockers],
        plan_token=preview.plan_token,
    )


@router.post(
    "/{action_id}/reverse",
    response_model=ReverseResultOut,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def reverse_action(
    action_id: int,
    payload: ReverseIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ReverseResultOut:
    await _assert_reverse_allowed(db, action_id, current_user)
    try:
        result = await reversal_service.reverse(
            db,
            action_id,
            plan_token=payload.plan_token,
            reason=payload.reason,
            actor=getattr(current_user, "full_name", None) or "system",
            actor_id=getattr(current_user, "id", None),
        )
    except errors.AlreadyReversed as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except errors.HasDependentActions as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": str(exc), "chain": exc.chain},
        ) from exc
    except errors.CoverageShortfall as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": str(exc), "node": exc.node, "deficit": str(exc.deficit)},
        ) from exc
    except errors.StalePlanToken as exc:
        raise HTTPException(
            status_code=409,
            detail="Мир изменился с момента preview — пересмотрите preview",
        ) from exc
    except errors.NotAllowed as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ReverseResultOut(
        action_id=result.action_id,
        reversal_action_id=result.reversal_action_id,
        reversed_action_ids=list(result.reversed_action_ids),
        compensated_tx_ids=list(result.compensated_tx_ids),
    )


@router.post(
    "/{action_id}/preview-amend",
    response_model=PreviewOut,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def preview_amend(
    action_id: int,
    payload: PreviewAmendIn,
    db: AsyncSession = Depends(get_db),
) -> PreviewOut:
    try:
        preview = await reversal_service.preview_amend(
            db, action_id, dict(payload.changes), cascade=payload.cascade
        )
    except errors.AlreadyReversed as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except errors.NotAllowed as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return PreviewOut(
        action_id=preview.action_id,
        cascade=preview.cascade,
        revert=[_node_out(n) for n in preview.revert],
        stays=[_node_out(n) for n in preview.stays],
        blockers=[_blocker_out(b) for b in preview.blockers],
        plan_token=preview.plan_token,
        will_replay=[
            WillReplayOut(
                action_id=i.node_id,
                champion_id=i.champion_id,
                action_type=i.action_type,
                ref_id=i.ref_id,
                order=i.order,
            )
            for i in preview.will_replay
        ],
    )


@router.post(
    "/{action_id}/amend",
    response_model=AmendResultOut,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def amend_action(
    action_id: int,
    payload: AmendIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AmendResultOut:
    try:
        changes = reversal_service.amend_changes_from_token(payload.plan_token)
        result = await reversal_service.amend(
            db,
            action_id,
            changes=changes,
            plan_token=payload.plan_token,
            reason=payload.reason,
            actor=getattr(current_user, "full_name", None) or "system",
            actor_id=getattr(current_user, "id", None),
        )
    except errors.AlreadyReversed as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except errors.HasDependentActions as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": str(exc), "chain": exc.chain},
        ) from exc
    except errors.CoverageShortfall as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": str(exc), "node": exc.node, "deficit": str(exc.deficit)},
        ) from exc
    except errors.StalePlanToken as exc:
        raise HTTPException(
            status_code=409,
            detail="Мир изменился с момента preview — пересмотрите preview-amend",
        ) from exc
    except errors.NotAllowed as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return AmendResultOut(
        action_id=result.action_id,
        new_action_id=result.new_action_id,
        new_ref_id=result.new_ref_id,
        compensated_tx_ids=list(result.compensated_tx_ids),
        amended_action_ids=list(result.amended_action_ids),
        reversed_action_ids=list(result.reversed_action_ids),
        replayed_action_ids=list(result.replayed_action_ids),
    )


@router.post(
    "/{action_id}/hard-purge",
    response_model=HardPurgeOut,
    dependencies=[Depends(require_role([UserRole.admin]))],  # отдельное право (ADR-0019 п.7)
)
async def hard_purge_action(
    action_id: int,
    payload: HardPurgeIn,
    db: AsyncSession = Depends(get_db),
) -> HardPurgeOut:
    """Hard-чистка скомпенсированного действия (#118): dry_run → отчёт +
    plan_token; confirm — физическое удаление пар и статус 'purged'."""
    try:
        result = await reversal_service.hard_purge(
            db,
            action_id,
            dry_run=payload.dry_run,
            plan_token=payload.plan_token,
        )
    except errors.StalePlanToken as exc:
        raise HTTPException(
            status_code=409,
            detail="Мир изменился с момента dry_run — повторите hard-purge",
        ) from exc
    except errors.NotAllowed as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return HardPurgeOut(
        action_id=result.action_id,
        total_pairs=len(result.pairs),
        pairs=[
            PurgePairOut(
                source_tx_id=p.source_tx_id,
                reverse_tx_id=p.reverse_tx_id,
                product_id=p.product_id,
                quantity=str(p.quantity),
            )
            for p in result.pairs
        ],
        plan_token=result.plan_token,
        deleted_tx_ids=list(result.deleted_tx_ids),
    )
