from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import READER_ROLES, WRITER_ROLES, get_current_user, require_role
from app.api.pagination import page_limit
from app.core.database import get_db
from app.domain.dimensions import (
    DIMENSIONLESS_LABEL,
    canonicalize_dimensions,
    format_dimensions,
)
from app.domain.shortage import ShortageStrategy
from app.models.internal_plan import SectionPlanLine
from app.models.product import Product
from app.models.production_plan import (
    PlanPosition,
    PlanPositionStatus,
    ProductionPlan,
    ProductionPlanStatus,
    require_current_length_model,
)
from app.models.route import ProductionRoute, RouteOperation, RouteStage
from app.models.section import Section
from app.models.spg import SpgSection, StorageProductionGroup
from app.models.transfer import Transfer
from app.models.user import User
from app.models.work_task import RESOLVED_WORK_TASK_STATUSES, WorkTask, WorkTaskStatus
from app.schemas.column_values import ColumnValuesOut
from app.seeds.canon.dependencies import get_plant_config
from app.seeds.canon.models import PlantConfig
from app.services.column_values import UnknownColumnValueField
from app.services.import_normalization import sku_loose, sku_loose_sql
from app.services.plan_generation import create_release_batch, release_batch
from app.services.plan_position_hanger import task_dimensions_for_plan_line
from app.services.position_route_batch import resolve_position_routes_batch
from app.services.production_plan_service import (
    _refresh_plan_status,
    soft_delete_cancelled_position,
)
from app.services.production_planning_rows import (
    PlanningRowsQueryParams,
    get_production_planning_column_values,
    get_production_planning_row_detail,
    list_production_planning_rows,
)
from app.services.route_matcher import resolve_position_route
from app.services.route_storage_classifier import SECTION_TYPE_PRODUCTION, STOCK_TYPES
from app.services.shopfloor_service import complete_task, final_release
from app.stock.models import StockBalance
from app.stock.services import (
    completed_operations_match_clause,
    dimensions_match_clause,
)
from app.transfers.issue_service import resolve_issue_required
from app.transfers.services import transfer_send

router = APIRouter(
    prefix="/production-planning",
    tags=["execution-control"],
    # Чтение закрыто на уровне роутера (#550): раньше `GET /rows`, `/overview` и
    # `/rows/column-values` отвечали анониму 200. Минимум раздела — `READER_ROLES`,
    # а пишущие ручки ниже объявляют свой, более узкий `WRITER_ROLES`; FastAPI
    # складывает их, поэтому общий гейт не расширяет мутации.
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
MANUAL_ROUTE_PASS_PREFIX = "manual_route_pass:"


class RemainderAllocationItem(BaseModel):
    """Выбранный оператором источник выдачи.

    ``balance_id`` — id строки ``stock_balances``. Legacy-имя ``remainder_id``
    ссылалось на удалённую ``SpgRemainder``: остаток, который оператор
    выбирает, — это строка остатка целиком, со всеми пятью осями ключа
    (ADR-0055), и по одному «номеру остатка» её не адресовать.
    """

    balance_id: int
    quantity: Decimal


class IssueSelection(BaseModel):
    """Выбор оператора в окне «Взять в работу» для автоподбора (#282).

    Порядок и количества считает сервер (``source_selection.build_issue_plan``)
    — в payload нет ни количества по складу, ни «добавленного» склада:
    можно только снять галочку (``excluded_balance_ids``) и выбрать стратегию
    недостачи. Снятая галочка живёт ровно один вызов — она не сохраняется
    ни в журнал, ни на следующую выдачу.
    """

    model_config = ConfigDict(extra="forbid")

    excluded_balance_ids: list[int] = []
    shortage_strategy: ShortageStrategy = ShortageStrategy.partial
    #: Групповой запуск: галочек нет, подбор идёт сам, итог — один общий.
    auto: bool = False
    idempotency_key: str | None = None


class IssueTransferSummary(BaseModel):
    transfer_id: int
    transfer_no: str
    from_location_name: str | None = None
    to_location_name: str | None = None
    target_sequence: int | None = None
    quantity: str


class IssueSkippedStageSummary(BaseModel):
    task_id: int
    sequence: int
    stage_name: str | None = None


class IssueSummary(BaseModel):
    """Итог выдачи для одного запуска позиции (#282).

    ``issue_no = None`` — общий итог группового запуска: там несколько выдач
    с разными номерами, и оператору показывается одна сводка по позициям.
    """

    issue_no: str | None = None
    required: str | None = None
    collected: str | None = None
    deficit: str | None = None
    transfers: list[IssueTransferSummary] = []
    skipped_stages: list[IssueSkippedStageSummary] = []


class IssuePreviewCandidate(BaseModel):
    """Одна строка списка «откуда брать» в окне «Взять в работу» (#282).

    Порядок и ``take`` считает сервер: UI обязан отобразить строки по полю
    ``order`` и не даёт оператору вводить количество или добавлять склад.
    ``remaining_after`` — ``None`` означает прочерк («не доходила очередь»
    или снята галочка), ``"0"`` — склад вычерпан целиком.
    """

    balance_id: int
    location_id: int
    location_name: str
    #: ключ группы эквивалентов: клиент агрегирует строки по нему, не меняя
    #: серверный порядок и количества (ADR-0073 §7)
    group_key: int
    #: фактический артикул строки остатка и его SKU (эквивалент — не ошибка)
    product_id: int
    sku: str | None = None
    dimensions: dict | None = None
    completed_operations: list[str] | None = None
    ops_count: int
    available: str
    take: str
    remaining_after: str | None = None
    included: bool
    target_sequence: int
    order: int


class IssuePreviewHint(BaseModel):
    """Подсказка по включённым складам: «брак» / «есть другой размер» (#282)."""

    kind: str
    location_id: int
    location_name: str
    quantity: str
    text: str


class IssuePreviewOut(BaseModel):
    """Ответ предпросмотра подбора — единственный источник порядка (#282)."""

    position_id: int
    product_id: int
    #: группа эквивалентов позиции: подпись «A, B (эквиваленты)»; для
    #: неразрешённой группы — сам артикул задания (группа из одного)
    group_key: int | None = None
    group_skus: list[str] = []
    required: str
    required_dimensions: dict | None = None
    required_dimensions_label: str | None = None
    collected: str
    deficit: str
    candidates: list[IssuePreviewCandidate] = []
    hints: list[IssuePreviewHint] = []


class IssuePreviewRequest(BaseModel):
    """Запрос предпросмотра: только снятые галочки и количество к выпуску.

    ``release_quantity`` по умолчанию равен количеству позиции — это та же
    величина, что подставляется при «Взять в работу» без изменения нормы.
    ``product_id`` — для позиции из пары компонентов; по умолчанию берётся
    эффективный артикул материала (``resolve_effective_product_ids``).
    """

    model_config = ConfigDict(extra="forbid")

    excluded_balance_ids: list[int] = []
    release_quantity: Decimal | None = None
    product_id: int | None = None


class TakeToWorkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    position_ids: list[int]
    remainder_allocation: list[RemainderAllocationItem] | None = None
    release_quantity: Decimal | None = None
    #: Автоподбор источника выдачи (#282). Для нескольких позиций — только
    #: ``auto`` (подбор без галочек); выбор склада руками принадлежит
    #: конкретной позиции, как и ``remainder_allocation``.
    issue: IssueSelection | None = None



class StatusActionIn(BaseModel):
    reason: str | None = None


class CancelBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    position_ids: list[int]
    reason: str | None = None


class RestoreBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    position_ids: list[int]
    reason: str | None = None


class BatchActionResult(BaseModel):
    position_id: int
    status: Literal["success", "failed", "skipped"]
    reason: str | None = None


class BatchActionResponse(BaseModel):
    results: list[BatchActionResult]


class ManualPassRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_route_stage_id: int | None = None
    complete_route: bool = False
    comment: str | None = None
    idempotency_key: str | None = None


class ManualPassResponse(BaseModel):
    position_id: int
    target_route_stage_id: int
    target_task_id: int
    complete_route: bool = False
    position_completed: bool = False
    tasks_created: int
    movements_created: int
    transfers_created: int
    skipped_stages: int


class TakeToWorkResult(BaseModel):
    position_id: int
    status: str  # "success" | "already_started" | "failed"
    reason: str | None = None
    release_batch_id: int | None = None
    internal_plan_id: int | None = None
    tasks_created: int | None = None
    #: Итог выдачи (#282): номер выдачи, сколько собрали и какой дефицит,
    #: сколько передач создали и какие этапы помечены пропущенными.
    issue: IssueSummary | None = None


class TakeToWorkResponse(BaseModel):
    results: list[TakeToWorkResult]
    #: Один общий итог группового запуска (#282): позиции считаются вместе,
    #: чтобы оператор видел «собрано X из Y, дефицит Z» по всему запуску.
    issue_summary: IssueSummary | None = None


class WorkTaskOut(BaseModel):
    id: int
    route_stage_id: int
    operation_name: str | None
    operation_code: str | None
    status: str
    planned_quantity: float
    completed_quantity: float
    sequence: int


class PositionProgressOut(BaseModel):
    total_steps: int
    completed_steps: int
    percent: float


class PositionOut(BaseModel):
    plan_position_id: int
    production_plan_id: int
    source_row_number: int | None
    source_sku: str
    source_name: str | None
    quantity: float
    route_id: int | None
    route_name: str | None
    route_source: str | None
    status: str
    progress: PositionProgressOut
    work_tasks: list[WorkTaskOut]


class SectionOut(BaseModel):
    section_id: int
    section_code: str
    section_name: str
    section_type: str
    positions_count: int
    ready_count: int
    in_progress_count: int
    completed_count: int
    positions: list[PositionOut]


class ProductionPlanningOverview(BaseModel):
    sections: list[SectionOut]


class PlanningRowsListResponse(BaseModel):
    rows: list["PlanningRowOut"]
    total: int
    limit: int
    offset: int


class PlanningRowOut(BaseModel):
    plan_position_id: int
    production_plan_id: int
    source_row_number: int | None
    source_sku: str
    source_name: str | None
    quantity: float
    # Полноразмерное сырьё позиции (штуки входа, ADR-0003): до пилы материал
    # считается в заготовках сырьевой длины — длины появляются только на
    # трансформирующем этапе, поэтому это первое число строки.
    input_quantity: float | None = None
    dimensions: dict | None = None
    dimensions_label: str | None = None
    # Раскрой для колонки «Размер»: {"input": "2,75", "outputs": ["0,9×50", …]}.
    cut_layout: dict | None = None
    # Количество из Excel до округления до подвесов — фронт показывает
    # «план − итог» и подсвечивает округление.
    original_quantity: str | None = None
    # N на подвес (#127): тем же резолвером, что и страница плана.
    quantity_per_hanger: int | None = None
    position_status: str
    validation_status: str
    route_id: int | None
    route_name: str | None
    route_source: str | None
    route_origin: str | None
    route_match_quality: str | None
    route_match_reason: str | None
    route_assigned_at: str | None
    route_manual_confirmed_at: str | None
    route_error: str | None
    is_released: bool
    has_tasks: bool
    is_completed: bool
    current_stage_section_id: int | None = None
    current_stage_sequence: int | None = None
    current_stage_operation: str | None = None
    current_stage_section_code: str | None = None
    current_stage_section_name: str | None = None
    current_stage_task_status: str | None = None
    route_steps: list[dict] | None = None
    # Индикатор остатка (#207): free_stock_quantity — «Свободно на
    # складах», available_remainder_quantity — «Доступно для позиции»
    # (минус чужие открытые позиции), deficit_quantity — «Дефицит
    # позиции». None = нет данных о наличии, ноль = действительно ноль.
    free_stock_quantity: float | None = None
    available_remainder_quantity: float | None = None
    deficit_quantity: float | None = None
    # Расшифровка группы эквивалентов по SKU (#394): [{product_id, sku,
    # quantity}]. Сумма quantity сходится с free_stock_quantity; для «нет
    # данных» — пустой список.
    free_stock_breakdown: list[dict] = Field(default_factory=list)


class PlanningRouteSnapshotStepOut(BaseModel):
    route_stage_id: int
    sequence: int
    section_id: int
    section_code: str
    section_name: str
    section_type: str | None
    section_icon: str | None = None
    section_icon_color: str | None = None
    operation_code: str | None
    operation_name: str


class PlanningRouteSnapshotOut(BaseModel):
    route_id: int
    route_name: str | None
    route_source: str
    route_origin: str | None = None
    route_match_quality: str | None = None
    route_match_reason: str | None = None
    route_assigned_at: str | None = None
    route_manual_confirmed_at: str | None = None
    steps: list[PlanningRouteSnapshotStepOut]


class PlanningStageOut(BaseModel):
    class FlowEventOut(BaseModel):
        step: str
        label: str
        quantity: float
        event_at: str | None = None
        task_id: int | None = None
        transfer_id: int | None = None
        from_section_name: str | None = None
        to_section_name: str | None = None
        manual_route_pass: bool = False

    route_stage_id: int
    section_id: int
    section_code: str
    section_name: str
    section_type: str | None = None
    section_icon: str | None = None
    section_icon_color: str | None = None
    sequence: int
    operation_code: str | None
    operation_name: str
    planned_quantity: float
    completed_quantity: float
    transferred_quantity: float
    rejected_quantity: float
    execution_percent: float
    transfer_percent: float
    reject_percent: float
    task_status: str
    # Пропуск этапа (#207): причина заполняется только при task_status
    # «skipped» («материал подан в готовом виде»). Без неё пропуск неотличим
    # от выполнения и не отвечает на вопрос «почему этап закрыт без работы».
    skip_reason: str | None = None
    not_started: bool
    issued_qty: float
    issued_last_at: str | None = None
    accounted_good_qty: float
    accounted_reject_qty: float
    accounted_total_qty: float
    accounted_last_at: str | None = None
    sent_qty: float
    sent_last_at: str | None = None
    accepted_by_next_qty: float
    accepted_by_next_last_at: str | None = None
    flow_events: list[FlowEventOut] = Field(default_factory=list)


class PositionStatusHistoryOut(BaseModel):
    id: int
    from_status: str
    to_status: str
    changed_by: int | None = None
    changed_at: str
    reason: str | None = None


class PlanningRowDetailOut(BaseModel):
    plan_position_id: int
    production_plan_id: int
    source_row_number: int | None
    source_sku: str
    source_name: str | None
    quantity: float
    position_status: str
    validation_status: str
    route_id: int | None
    route_name: str | None
    route_source: str | None
    route_origin: str | None
    route_match_quality: str | None
    route_match_reason: str | None
    route_assigned_at: str | None
    route_manual_confirmed_at: str | None
    route_error: str | None
    is_released: bool
    has_tasks: bool
    not_started: bool
    # Норма подвеса есть только у маршрута с анодированием (ADR-0085).
    # None — маршрут не назначен: неизвестно, а не «нет».
    route_has_anodizing: bool | None = None
    current_stage_section_id: int | None = None
    current_stage_sequence: int | None = None
    current_stage_operation: str | None = None
    current_stage_section_code: str | None = None
    current_stage_section_name: str | None = None
    current_stage_task_status: str | None = None
    route_snapshot: PlanningRouteSnapshotOut | None
    stages: list[PlanningStageOut]
    status_history: list[PositionStatusHistoryOut] = Field(default_factory=list)
    raw_excel_row: dict | None = None
    payload: dict | None = None
    free_stock_quantity: float | None = None
    available_remainder_quantity: float | None = None
    deficit_quantity: float | None = None
    free_stock_breakdown: list[dict] = Field(default_factory=list)


@router.get("/rows", response_model=PlanningRowsListResponse)
async def list_rows(
    section_id: int | None = Query(default=None),
    search: str | None = Query(default=None),
    sort: str | None = Query(
        default=None,
        description="Comma-separated sort rules: field:asc|desc, e.g. product_sku:asc,planned_qty:desc",
    ),
    limit: int = page_limit(),
    offset: int = Query(default=0, ge=0),
    plan_position_id: str | None = Query(default=None, description="Column filter: position id"),
    source_row_number: str | None = Query(default=None, description="Column filter: source row number"),
    production_plan_id: str | None = Query(default=None, description="Column filter: production plan id"),
    product_sku: str | None = Query(default=None, description="Column filter: product/source sku"),
    source_sku: str | None = Query(default=None, description="Alias for product_sku column filter"),
    source_name: str | None = Query(default=None, description="Column filter: source name"),
    quantity: str | None = Query(default=None, description="Column filter: planned quantity"),
    route_name: str | None = Query(default=None, description="Column filter: route name"),
    status: str | None = Query(default=None, description="Column filter: position status or completed"),
    current_stage_section_name: str | None = Query(
        default=None,
        description="Column filter: current stage section name",
    ),
    dimensions: str | None = Query(
        default=None,
        description='Column filter: exact JSON match on position task dimensions, e.g. {"length_mm":2700} or null',
    ),
    db: AsyncSession = Depends(get_db),
):
    from app.domain.dimensions import DimensionsValidationError, parse_dimensions_filter

    try:
        parse_dimensions_filter(dimensions)
    except DimensionsValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    params = PlanningRowsQueryParams(
        section_id=section_id,
        search=search,
        sort=sort,
        limit=limit,
        offset=offset,
        plan_position_id=plan_position_id,
        source_row_number=source_row_number,
        production_plan_id=production_plan_id,
        product_sku=product_sku,
        source_sku=source_sku,
        source_name=source_name,
        quantity=quantity,
        route_name=route_name,
        status=status,
        current_stage_section_name=current_stage_section_name,
        dimensions=dimensions,
    )
    return await list_production_planning_rows(db, params=params)


@router.get("/rows/column-values", response_model=ColumnValuesOut)
async def list_row_column_values(
    column: str = Query(
        description=(
            "Column field: plan_position_id | row | sku | name | qty | route | "
            "status | stage | dimensions"
        )
    ),
    section_id: int | None = Query(default=None),
    search: str | None = Query(default=None),
    limit: int = Query(default=1000, ge=1, le=1000),
    plan_position_id: str | None = Query(default=None, description="Column filter: position id"),
    source_row_number: str | None = Query(default=None, description="Column filter: source row number"),
    production_plan_id: str | None = Query(default=None, description="Column filter: production plan id"),
    product_sku: str | None = Query(default=None, description="Column filter: product/source sku"),
    source_sku: str | None = Query(default=None, description="Alias for product_sku column filter"),
    source_name: str | None = Query(default=None, description="Column filter: source name"),
    quantity: str | None = Query(default=None, description="Column filter: planned quantity"),
    route_name: str | None = Query(default=None, description="Column filter: route name"),
    status: str | None = Query(default=None, description="Column filter: position status or completed"),
    current_stage_section_name: str | None = Query(
        default=None,
        description="Column filter: current stage section name",
    ),
    dimensions: str | None = Query(
        default=None,
        description='Column filter: exact JSON match on position task dimensions, e.g. {"length_mm":2700} or null',
    ),
    db: AsyncSession = Depends(get_db),
):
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
    params = PlanningRowsQueryParams(
        section_id=section_id,
        search=search,
        limit=limit,
        offset=0,
        plan_position_id=plan_position_id,
        source_row_number=source_row_number,
        production_plan_id=production_plan_id,
        product_sku=product_sku,
        source_sku=source_sku,
        source_name=source_name,
        quantity=quantity,
        route_name=route_name,
        status=status,
        current_stage_section_name=current_stage_section_name,
        dimensions=dimensions,
    )
    try:
        return await get_production_planning_column_values(
            db, column=column, params=params
        )
    except UnknownColumnValueField as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/rows/{position_id}", response_model=PlanningRowDetailOut)
async def get_row_detail(
    position_id: int,
    db: AsyncSession = Depends(get_db),
):
    detail = await get_production_planning_row_detail(db, position_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Position not found")
    return detail


@router.get("/overview", response_model=ProductionPlanningOverview)
async def get_production_planning_overview(
    db: AsyncSession = Depends(get_db),
):
    """Return all approved plan positions grouped by section with work task progress."""

    # Fetch all approved and released plan positions
    positions = (
        await db.execute(
            select(PlanPosition)
            .where(PlanPosition.status.in_([PlanPositionStatus.approved, PlanPositionStatus.released]))
            .where(PlanPosition.deleted_at.is_(None))
            .order_by(PlanPosition.production_plan_id, PlanPosition.priority, PlanPosition.id)
        )
    ).scalars().all()

    if not positions:
        return ProductionPlanningOverview(sections=[])

    # Батч-резолв маршрутов (#292/#298): раньше resolve_position_route звался
    # на каждую позицию. Ключ кэша включает source_payload, поэтому почти
    # всегда уникален и мемоизация ничего не давала.
    route_info_by_position = await resolve_position_routes_batch(db, positions)
    position_route_map: dict[int, tuple[int | None, str | None, str | None]] = {
        pos.id: (
            route_info_by_position[pos.id].route_id,
            route_info_by_position[pos.id].route_name,
            route_info_by_position[pos.id].source,
        )
        for pos in positions
    }
    # Этапы маршрутов — ОДНИМ запросом по колонкам для всех уникальных
    # route_id (#303). Раньше `select(RouteStage)` звался в цикле по каждому
    # route_id, а ORM-объект RouteStage тянет за собой две selectin-связи
    # (operations и ProductionRoute.stages через backref) — на 33 маршрутах
    # это 33 × 3 ≈ 99 запросов вместо одного.
    #
    # Берём сразу всё, что нужно обоим потребителям: section_ids — для списка
    # участков, а (id, section_id, sequence) + имена операций — для ветки
    # «позиция без задач стоит в очереди». Обе выборки по колонкам, поэтому
    # selectin не срабатывает нигде.
    section_ids: set[int] = set()
    stages_by_route: dict[int, list[tuple[int, int, int]]] = {}
    route_ids = {
        route_id
        for route_id in (position_route_map[p.id][0] for p in positions)
        if route_id is not None
    }
    if route_ids:
        stage_rows = (
            await db.execute(
                select(
                    RouteStage.route_id,
                    RouteStage.id,
                    RouteStage.section_id,
                    RouteStage.sequence,
                )
                .join(Section, RouteStage.section_id == Section.id)
                .where(RouteStage.route_id.in_(route_ids))
                .where(Section.is_active == True)
                .order_by(RouteStage.route_id, RouteStage.sequence)
            )
        ).all()
        ops_by_stage: dict[int, list[tuple[str, str | None]]] = {}
        stage_ids = {row.id for row in stage_rows}
        if stage_ids:
            for op in (
                await db.execute(
                    select(
                        RouteOperation.route_stage_id,
                        RouteOperation.operation_name,
                        RouteOperation.operation_code,
                    )
                    .where(RouteOperation.route_stage_id.in_(stage_ids))
                    .order_by(RouteOperation.sequence)
                )
            ).all():
                ops_by_stage.setdefault(op.route_stage_id, []).append(
                    (op.operation_name, op.operation_code)
                )
        for row in stage_rows:
            stages_by_route.setdefault(row.route_id, []).append(
                (row.id, row.section_id, row.sequence)
            )
            section_ids.add(row.section_id)

    if not section_ids:
        return ProductionPlanningOverview(sections=[])

    # Секции — колонками, не ORM-объектами (#303): SectionOut отдаёт только
    # id/code/name/type, а ORM-объект Section тянет три selectin-связи
    # (users, operations, spg_links) — 4 запроса там, где хватает одного.
    section_rows = (
        await db.execute(
            select(Section.id, Section.code, Section.name, Section.type)
            .where(Section.id.in_(section_ids), Section.is_active == True)
            .order_by(Section.sort_order)
        )
    ).all()

    # Fetch all section plan lines and work tasks for approved positions
    position_ids = [p.id for p in positions]
    section_plan_lines = (
        await db.execute(
            select(SectionPlanLine)
            .where(SectionPlanLine.plan_position_id.in_(position_ids))
            .order_by(SectionPlanLine.sequence)
        )
    ).scalars().all()
    line_ids = [line.id for line in section_plan_lines]
    work_tasks = []
    if line_ids:
        work_tasks = (
            await db.execute(
                select(WorkTask).where(WorkTask.section_plan_line_id.in_(line_ids)).order_by(WorkTask.id)
            )
        ).scalars().all()

    # Group section plan lines by (position_id, section_id)
    pos_section_lines: dict[tuple[int, int], list[SectionPlanLine]] = {}
    for line in section_plan_lines:
        key = (line.plan_position_id, line.section_id)
        pos_section_lines.setdefault(key, []).append(line)
    line_work_tasks: dict[int, list[WorkTask]] = {}
    for wt in work_tasks:
        line_work_tasks.setdefault(wt.section_plan_line_id, []).append(wt)

    # Кэш задач и этапы — ДО цикла по секциям (#298). Раньше внутри цикла
    # `sections × positions × lines × tasks` звался scalar get_task_cache
    # (3 SQL на задачу) и db.get(RouteStage) с ленивой загрузкой operations
    # — на ~300 задачах это 900+ запросов. Теперь это два батч-вызова на всю
    # страницу. Порядок вычислений и набор полей не изменились.
    from app.stock.services import StockProjectionManager

    pm = StockProjectionManager()
    # work_tasks и section_plan_lines уже прочитаны выше — передаём их, чтобы
    # bulk не грузил те же строки повторным SELECT (identity map).
    tasks_cache_bulk = await pm.get_tasks_cache_bulk(
        db,
        [wt.id for wt in work_tasks],
        tasks=work_tasks,
        lines=section_plan_lines,
    )
    task_stage_ids = {wt.route_stage_id for wt in work_tasks}
    stages_by_id: dict[int, RouteStage] = {}
    if task_stage_ids:
        stages_by_id = {
            stage.id: stage
            for stage in (
                await db.execute(
                    select(RouteStage)
                    .options(selectinload(RouteStage.operations))
                    .where(RouteStage.id.in_(task_stage_ids))
                )
            ).scalars().all()
        }

    # Build result
    result_sections: list[SectionOut] = []

    for section_id_, section_code, section_name, section_type in section_rows:
        section_positions: list[PositionOut] = []
        ready_count = 0
        in_progress_count = 0
        completed_count = 0

        for pos in positions:
            route_id, route_name, route_source = position_route_map[pos.id]

            # Find work tasks for this position in this section
            lines = pos_section_lines.get((pos.id, section_id_), [])
            work_tasks_out: list[WorkTaskOut] = []
            total_steps = 0
            completed_steps = 0

            for line in lines:
                for wt in line_work_tasks.get(line.id, []):
                    total_steps += 1
                    if wt.status in RESOLVED_WORK_TASK_STATUSES:
                        completed_steps += 1
                    # Кэш задачи и этап берутся из батчей выше (#298).
                    wt_cache = tasks_cache_bulk.get(wt.id)
                    stage = stages_by_id.get(wt.route_stage_id)
                    if wt_cache is None:
                        # Задачи вне батча не бывает: список тот же. Молча
                        # подставлять ноль здесь нельзя — это разные вещи.
                        raise RuntimeError(
                            f"task {wt.id} missing from bulk task cache"
                        )

                    work_tasks_out.append(
                        WorkTaskOut(
                            id=wt.id,
                            route_stage_id=wt.route_stage_id,
                            operation_name=", ".join(op.operation_name for op in stage.operations) if stage and stage.operations else None,
                            operation_code=wt.selected_operation_code or (stage.operations[0].operation_code if stage and stage.operations else None),
                            status=wt.status.value if hasattr(wt.status, 'value') else wt.status,
                            planned_quantity=float(wt.planned_quantity),
                            completed_quantity=float(wt_cache["completed_quantity"]),
                            sequence=stage.sequence if stage else 0,
                        )
                    )
            if not work_tasks_out and route_id is not None:
                # No work tasks yet — position is in queue for this section
                # Show it if the route includes this section. Этапы берутся из
                # общей выборки выше, ORM-объекты не материализуются (#303).
                for stage_id, stage_section_id, stage_sequence in stages_by_route.get(
                    route_id, []
                ):
                    if stage_section_id == section_id_:
                        stage_ops = ops_by_stage.get(stage_id) or []
                        total_steps += 1
                        work_tasks_out.append(
                            WorkTaskOut(
                                id=0,
                                route_stage_id=stage_id,
                                operation_name=", ".join(name for name, _code in stage_ops),
                                operation_code=stage_ops[0][1] if stage_ops else None,
                                status="waiting",
                                planned_quantity=float(pos.quantity),
                                completed_quantity=0.0,
                                sequence=stage_sequence,
                            )
                        )

            if total_steps == 0:
                continue  # This position doesn't go through this section

            percent = (completed_steps / total_steps * 100) if total_steps > 0 else 0.0

            # Determine overall status for this position in this section
            if completed_steps == total_steps:
                completed_count += 1
            elif any(wt.status in ("ready", "in_progress") for wt in work_tasks_out):
                in_progress_count += 1
            else:
                ready_count += 1

            section_positions.append(
                PositionOut(
                    plan_position_id=pos.id,
                    production_plan_id=pos.production_plan_id,
                    source_row_number=pos.source_row_number,
                    source_sku=pos.source_sku,
                    source_name=pos.source_name,
                    quantity=float(pos.quantity),
                    route_id=route_id,
                    route_name=route_name,
                    route_source=route_source,
                    status=pos.status.value if hasattr(pos.status, 'value') else pos.status,
                    progress=PositionProgressOut(
                        total_steps=total_steps,
                        completed_steps=completed_steps,
                        percent=round(percent, 1),
                    ),
                    work_tasks=work_tasks_out,
                )
            )

        result_sections.append(
            SectionOut(
                section_id=section_id_,
                section_code=section_code,
                section_name=section_name,
                section_type=section_type,
                positions_count=len(section_positions),
                ready_count=ready_count,
                in_progress_count=in_progress_count,
                completed_count=completed_count,
                positions=section_positions,
            )
        )

    return ProductionPlanningOverview(sections=result_sections)


async def _collect_task_rows_for_position(
    db: AsyncSession,
    position_id: int,
) -> list[tuple[WorkTask, SectionPlanLine, RouteStage]]:
    return (
        await db.execute(
            select(WorkTask, SectionPlanLine, RouteStage)
            .join(SectionPlanLine, WorkTask.section_plan_line_id == SectionPlanLine.id)
            .join(RouteStage, WorkTask.route_stage_id == RouteStage.id)
            .where(SectionPlanLine.plan_position_id == position_id)
            .order_by(SectionPlanLine.sequence, WorkTask.id)
        )
    ).all()


_STOCK_SECTION_TYPES = STOCK_TYPES


async def _find_preceding_stock_line(
    db: AsyncSession,
    *,
    plan_position_id: int,
    before_sequence: int,
    product_id: int | None = None,
    dimensions: dict | None = None,
    completed_operations: list[str] | None = None,
) -> tuple[SectionPlanLine, Section] | None:
    """Складская строка плана, откуда реально можно взять материал.

    Без фильтров это был ``limit(1)`` «самая поздняя складская строка этого
    маршрута» — одна попытка, и та брала склад вслепую (#282). Теперь
    опциональные оси выбора (продукт, размер, пройденные операции) сравниваются
    со строкой ``StockBalance``: склад подходит, только если на нём есть
    остаток с этим ключом. Оси — ровно те же, по которым списание точное
    (ADR-0055), поэтому ``dimensions``/``completed_operations`` сравниваются
    теми же SQL-клаузами, что и ledger-проверки.

    ``product_id``/``dimensions``/``completed_operations`` не заданы —
    прежнее поведение (любая складская строка раньше этапа): вызовы, которым
    ось не известна, не ломаются.
    """
    query = (
        select(SectionPlanLine, Section)
        .join(Section, Section.id == SectionPlanLine.section_id)
        .where(
            SectionPlanLine.plan_position_id == plan_position_id,
            SectionPlanLine.sequence < before_sequence,
            Section.type.in_(_STOCK_SECTION_TYPES),
        )
        .order_by(SectionPlanLine.sequence.desc())
    )
    if product_id is not None:
        # Остаток должен лежать ИМЕННО на этом складе: строка плана сама по
        # себе про продукт ничего не утверждает (у складской линии product_id
        # плановый, а фактический остаток — в stock_balances).
        balance_exists = (
            select(StockBalance.id)
            .where(
                StockBalance.location_id == SectionPlanLine.section_id,
                StockBalance.product_id == product_id,
                StockBalance.balance_qty > 0,
            )
        )
        if dimensions is not None:
            balance_exists = balance_exists.where(
                dimensions_match_clause(StockBalance.dimensions, dimensions)
            )
        if completed_operations is not None:
            balance_exists = balance_exists.where(
                completed_operations_match_clause(
                    StockBalance.completed_operations, completed_operations
                )
            )
        query = query.where(balance_exists.exists())
    row = (await db.execute(query.limit(1))).first()
    if row is None:
        return None
    return row[0], row[1]


async def _get_or_create_stock_fake_task(
    db: AsyncSession,
    *,
    stock_line: SectionPlanLine,
    stock_section: Section,
    product_id: int,
) -> WorkTask:
    fake_task = await db.scalar(
        select(WorkTask)
        .where(
            WorkTask.section_plan_line_id == stock_line.id,
            WorkTask.status != WorkTaskStatus.cancelled,
        )
        .order_by(WorkTask.id.asc())
    )
    if fake_task is None:
        planned_qty = stock_line.planned_quantity or Decimal(0)
        fake_task = WorkTask(
            section_plan_line_id=stock_line.id,
            section_id=stock_section.id,
            product_id=product_id,
            route_stage_id=stock_line.route_stage_id,
            planned_quantity=planned_qty,
            status=WorkTaskStatus.ready,
            due_date=stock_line.due_date,
            dimensions=await task_dimensions_for_plan_line(db, stock_line.plan_position_id),
        )
        db.add(fake_task)
        await db.flush()
    return fake_task


async def _ensure_task_issued_via_transfer(
    db: AsyncSession,
    *,
    task: WorkTask,
    line: SectionPlanLine,
    quantity: Decimal,
    prev_task: WorkTask | None,
    actor_id: int,
    comment: str,
    source_ref: str,
    operation_key: str,
    executor_user_id: int,
    performed_at: datetime,
    accounted_at: datetime,
) -> None:
    """Ensure ``in_work > 0`` via TRANSFER_RECEIVE before ``complete_task``.

    First production stage: transfer from stock fake_task (ready-transfer pattern).
    Later stages: transfer from the previous production task when not yet received.
    """
    from app.stock.services import StockProjectionManager

    await db.refresh(task)
    pm = StockProjectionManager()
    task_cache = await pm.get_task_cache(db, task.id)
    issued_qty = task_cache["issued_quantity"]
    to_issue = quantity - issued_qty
    if to_issue <= 0:
        return

    if prev_task is not None:
        from_task_id = prev_task.id
    else:
        # Оси выбора склада (#282): продукт, размер и пройденные операции —
        # ровно тот ключ, по которому списание точное (ADR-0055). Вход этапа =
        # операции маршрута до ПРЕДЫДУЩЕГО этапа включительно.
        from app.services.material_operations import completed_operations_through_stage

        input_ops = await completed_operations_through_stage(
            db, route_id=line.route_id, through_sequence=max(line.sequence - 1, 0)
        )
        stock_pair = await _find_preceding_stock_line(
            db,
            plan_position_id=line.plan_position_id,
            before_sequence=line.sequence,
            product_id=task.product_id,
            dimensions=task.dimensions,
            completed_operations=input_ops,
        )
        if stock_pair is None:
            # Отказ по-русски и без id (#282, п.5): пользователь видит, что
            # склад-источник не найден именно по осям «размер + пройденные
            # операции», а не «вообще нет склада на маршруте».
            raise ValueError(
                "Источник выдачи: нет склада-источника с материалом нужного "
                "размера и состояния операций — передавать нечего"
            )
        stock_line, stock_section = stock_pair
        fake_task = await _get_or_create_stock_fake_task(
            db,
            stock_line=stock_line,
            stock_section=stock_section,
            product_id=task.product_id,
        )
        from_task_id = fake_task.id

    await transfer_send(
        db,
        from_task_id=from_task_id,
        to_task_id=task.id,
        quantity=to_issue,
        actor_id=actor_id,
        comment=comment,
        source_ref=source_ref,
        idempotency_key=f"{operation_key}:receive",
        executor_user_id=executor_user_id,
        performed_at=performed_at,
        accounted_at=accounted_at,
        allow_over_plan=True,
    )


async def _position_stock_transaction_source_refs(db: AsyncSession, position_id: int) -> list[str | None]:
    """Fetch StockTransaction source_refs for a position (replaces Movement check after Этап 3)."""
    from app.stock.models import StockTransaction
    return [
        row[0]
        for row in (
            await db.execute(
                select(StockTransaction.source_ref)
                .join(WorkTask, WorkTask.id == StockTransaction.task_id)
                .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
                .where(
                    SectionPlanLine.plan_position_id == position_id,
                    StockTransaction.source_ref.isnot(None),
                )
            )
        ).all()
    ]


async def _position_transfer_idempotency_keys(db: AsyncSession, position_id: int) -> list[str | None]:
    return [
        row[0]
        for row in (
            await db.execute(
                select(Transfer.idempotency_key)
                .join(WorkTask, WorkTask.id == Transfer.from_task_id)
                .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
                .where(SectionPlanLine.plan_position_id == position_id)
            )
        ).all()
    ]


async def _ensure_manual_pass_can_start_or_replay(
    db: AsyncSession,
    *,
    position_id: int,
    source_ref: str,
) -> bool:
    from app.stock.models import StockTransaction
    tx_refs = await _position_stock_transaction_source_refs(db, position_id)
    transfer_keys = await _position_transfer_idempotency_keys(db, position_id)

    # Count ALL StockTransactions (including those without source_ref)
    any_tx_count = await db.scalar(
        select(func.count(StockTransaction.id))
        .join(WorkTask, WorkTask.id == StockTransaction.task_id)
        .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
        .where(SectionPlanLine.plan_position_id == position_id)
    )
    has_any_tx = bool(any_tx_count)
    has_any_transfer = bool(transfer_keys)

    if not has_any_tx and not has_any_transfer:
        return False  # First start, no facts yet

    # All StockTransactions must have matching source_ref for replay
    all_tx_match = tx_refs and all(ref == source_ref for ref in tx_refs) and len(tx_refs) == any_tx_count
    all_transfers_match = all(key is not None and key.startswith(f"{source_ref}:") for key in transfer_keys) if transfer_keys else True

    if all_tx_match and all_transfers_match:
        return True  # Idempotent replay

    raise ValueError("Position already has execution facts; manual route pass is allowed only before execution starts")


async def _manual_pass_counts(
    db: AsyncSession,
    *,
    position_id: int,
    source_ref: str,
) -> tuple[int, int]:
    from app.stock.models import StockTransaction
    tx_count = await db.scalar(
        select(func.count(StockTransaction.id))
        .join(WorkTask, WorkTask.id == StockTransaction.task_id)
        .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
        .where(
            SectionPlanLine.plan_position_id == position_id,
            StockTransaction.source_ref == source_ref,
        )
    )
    transfer_keys = await _position_transfer_idempotency_keys(db, position_id)
    transfers_count = sum(1 for key in transfer_keys if key is not None and key.startswith(f"{source_ref}:"))
    return int(tx_count or 0), transfers_count


@router.post(
    "/rows/{position_id}/manual-pass",
    response_model=ManualPassResponse,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def manual_pass_to_stage(
    position_id: int,
    payload: ManualPassRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    plant_config: PlantConfig = Depends(get_plant_config),
) -> ManualPassResponse:
    return await _do_manual_pass(db, position_id, payload, current_user, plant_config=plant_config)


async def _do_manual_pass(
    db: AsyncSession,
    position_id: int,
    payload: ManualPassRequest,
    current_user: User,
    *,
    plant_config: PlantConfig,
) -> ManualPassResponse:
    pos = await db.get(PlanPosition, position_id)
    if pos is None or pos.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Position not found")
    require_current_length_model(await db.get(ProductionPlan, pos.production_plan_id))
    if pos.status not in {PlanPositionStatus.approved, PlanPositionStatus.released}:
        raise HTTPException(status_code=400, detail=f"Position status must be approved or released, got '{pos.status.value}'")

    base_key = (payload.idempotency_key or uuid4().hex).strip()
    if not base_key:
        base_key = uuid4().hex
    source_ref = f"{MANUAL_ROUTE_PASS_PREFIX}{base_key}"
    is_replay = False
    try:
        is_replay = await _ensure_manual_pass_can_start_or_replay(db, position_id=position_id, source_ref=source_ref)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    existing_lines = await db.scalar(
        select(func.count(SectionPlanLine.id)).where(SectionPlanLine.plan_position_id == position_id)
    )
    tasks_created = 0
    if not existing_lines:
        if pos.status not in {PlanPositionStatus.approved, PlanPositionStatus.released}:
            raise HTTPException(status_code=400, detail="Position has no tasks and cannot be released from current status")
        result = await _process_position_take_to_work(db, position_id)
        if result.status != "success":
            raise HTTPException(status_code=400, detail=result.reason or "Unable to create route tasks")
        tasks_created = int(result.tasks_created or 0)

    task_rows = await _collect_task_rows_for_position(db, position_id)
    if not task_rows:
        raise HTTPException(status_code=400, detail="Position has no route tasks")

    complete_route = bool(payload.complete_route)
    if complete_route:
        target_index = len(task_rows) - 1
        target_route_stage_id = task_rows[target_index][2].id
        stages_to_execute = len(task_rows)
    else:
        if payload.target_route_stage_id is None:
            raise HTTPException(status_code=400, detail="target_route_stage_id is required unless complete_route is true")
        target_index: int | None = None
        for idx, (_task, _line, stage) in enumerate(task_rows):
            if stage.id == payload.target_route_stage_id:
                target_index = idx
                break
        if target_index is None:
            raise HTTPException(status_code=400, detail="target_route_stage_id not found in this position route")
        target_route_stage_id = payload.target_route_stage_id
        stages_to_execute = target_index

    target_task = task_rows[target_index][0]
    if not is_replay:
        now = datetime.now(UTC)
        target_stage = task_rows[target_index][2]
        manual_comment = payload.comment or (
            "Ручной сквозной проход: полное завершение"
            if complete_route
            else f"Ручной сквозной проход до этапа #{target_stage.sequence}"
        )

        for idx in range(stages_to_execute):
            task, line, stage = task_rows[idx]
            prev_task = task_rows[idx - 1][0] if idx > 0 else None
            next_task = task_rows[idx + 1][0] if idx < len(task_rows) - 1 else None
            quantity = Decimal(str(task.planned_quantity))
            operation_key = f"{source_ref}:step:{stage.sequence}"

            try:
                await _ensure_task_issued_via_transfer(
                    db,
                    task=task,
                    line=line,
                    quantity=quantity,
                    prev_task=prev_task,
                    actor_id=current_user.id,
                    comment=manual_comment,
                    source_ref=source_ref,
                    operation_key=operation_key,
                    executor_user_id=current_user.id,
                    performed_at=now,
                    accounted_at=now,
                )

                from app.stock.services import StockProjectionManager
                pm = StockProjectionManager()
                task_cache = await pm.get_task_cache(db, task.id)
                completed_qty = task_cache["completed_quantity"] + task_cache["rejected_quantity"]
                to_complete = quantity - completed_qty
                if to_complete > 0:
                    await complete_task(
                        db,
                        task_id=task.id,
                        good_quantity=to_complete,
                        defect_quantity=Decimal(0),
                        actor_id=current_user.id,
                        comment=manual_comment,
                        source_ref=source_ref,
                        idempotency_key=f"{operation_key}:complete",
                        executor_user_id=current_user.id,
                        performed_at=now,
                        accounted_at=now,
                        scrap_policy=plant_config.production.scrap_policy,
                    )
                if next_task is not None:
                    from app.services.shopfloor.common import sections_share_spg
                    if not await sections_share_spg(db, task.section_id, next_task.section_id):
                        # transfer_send auto-accepts under the new explicit-transfer
                        # model — no separate transfer_receive call is required.
                        await transfer_send(
                            db,
                            from_task_id=task.id,
                            to_task_id=next_task.id,
                            quantity=quantity,
                            actor_id=current_user.id,
                            comment=manual_comment,
                            source_ref=source_ref,
                            idempotency_key=f"{operation_key}:transfer",
                            executor_user_id=current_user.id,
                            performed_at=now,
                            accounted_at=now,
                        )
                elif stage.is_final:
                    await final_release(
                        db,
                        task_id=task.id,
                        quantity=quantity,
                        actor_id=current_user.id,
                        comment=manual_comment,
                        idempotency_key=f"{operation_key}:final_release",
                        executor_user_id=current_user.id,
                        performed_at=now,
                        accounted_at=now,
                    )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Manual pass failed at step {stage.sequence}: {exc}") from exc

    movements_created, transfers_created = await _manual_pass_counts(db, position_id=position_id, source_ref=source_ref)
    total_tasks = await db.scalar(
        select(func.count(WorkTask.id))
        .join(SectionPlanLine, WorkTask.section_plan_line_id == SectionPlanLine.id)
        .where(SectionPlanLine.plan_position_id == position_id)
    )
    completed_tasks = await db.scalar(
        select(func.count(WorkTask.id))
        .join(SectionPlanLine, WorkTask.section_plan_line_id == SectionPlanLine.id)
        .where(
            SectionPlanLine.plan_position_id == position_id,
            WorkTask.status.in_(RESOLVED_WORK_TASK_STATUSES),
        )
    )
    position_completed = bool(total_tasks and completed_tasks == total_tasks)
    return ManualPassResponse(
        position_id=position_id,
        target_route_stage_id=target_route_stage_id,
        target_task_id=target_task.id,
        complete_route=complete_route,
        position_completed=position_completed,
        tasks_created=tasks_created,
        movements_created=movements_created,
        transfers_created=transfers_created,
        skipped_stages=stages_to_execute,
    )


@router.post(
    "/rows/{position_id}/issue-preview",
    response_model=IssuePreviewOut,
)
async def issue_source_preview(
    position_id: int,
    payload: IssuePreviewRequest,
    db: AsyncSession = Depends(get_db),
) -> IssuePreviewOut:
    """Предпросмотр автоподбора источника выдачи (#282, п.1).

    Порядок, количества и дефицит считает сервер: ответ — единственное,
    чем окно «Взять в работу» заполняет список складов. Снятая галочка
    приходит ``excluded_balance_ids`` и живёт ровно этот вызов: сервер ничего
    не запоминает, склад нельзя ни «добавить», ни пересортировать руками.
    Вызов не мутирует БД — можно дёргать при каждом изменении галочек,
    чтобы UI пересчитал «остаток после» и итог.
    """
    from app.services import product_pair_resolver
    from app.transfers.issue_service import build_issue_preview_payload

    position = await db.get(PlanPosition, position_id)
    if position is None:
        raise HTTPException(status_code=404, detail="Позиция плана не найдена")

    product_id = payload.product_id
    if product_id is None:
        effective_ids = await product_pair_resolver.resolve_effective_product_ids(db, position)
        if not effective_ids:
            raise HTTPException(
                status_code=422,
                detail="Источник выдачи: для позиции не определён артикул материала",
            )
        product_id = effective_ids[0]

    # Потребность — вход этапа-адресата, а не сумма выходов позиции: после
    # распила штук больше, чем сырья (#536).
    required = await resolve_issue_required(
        db,
        position=position,
        release_quantity=payload.release_quantity,
    )
    if required is None or required <= 0:
        raise HTTPException(status_code=422, detail="release_quantity must be > 0")

    try:
        data = await build_issue_preview_payload(
            db,
            position=position,
            product_id=product_id,
            required=Decimal(str(required)),
            excluded_balance_ids=set(payload.excluded_balance_ids),
        )
    except ValueError as exc:
        # например «у позиции динамический маршрут — подбор не применим»
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return IssuePreviewOut(**data)


@router.post("/rows/take-to-work", response_model=TakeToWorkResponse, dependencies=[Depends(require_role(list(WRITER_ROLES)))])
async def take_rows_to_work(
    payload: TakeToWorkRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TakeToWorkResponse:
    """Launch plan positions into production: create work tasks for all route stages."""
    results: list[TakeToWorkResult] = []

    allocation_dict = None
    if payload.remainder_allocation:
        allocation_dict = {item.balance_id: item.quantity for item in payload.remainder_allocation}
        # Источник выдачи — решение для конкретной позиции: у нескольких
        # позиций маршруты и планы разные, и один остаток не может быть
        # источником для всех. Раньше выбор молча уходил в никуда.
        if len(payload.position_ids) != 1:
            raise HTTPException(
                status_code=422,
                detail="remainder_allocation поддерживается только для одной позиции",
            )

    if payload.release_quantity is not None:
        if len(payload.position_ids) != 1:
            raise HTTPException(
                status_code=422,
                detail="release_quantity поддерживается только для одной позиции",
            )
        if payload.release_quantity <= 0:
            raise HTTPException(status_code=422, detail="release_quantity must be > 0")

    # Выбор склада (снятые галочки, стратегия недостачи) принадлежит конкретной
    # позиции — как remainder_allocation. Групповой запуск умеет только
    # автоподбор без галочек (`auto`), с одним общим итогом (#282).
    issue_selection = payload.issue
    if issue_selection is not None and len(payload.position_ids) != 1 and not issue_selection.auto:
        raise HTTPException(
            status_code=422,
            detail=(
                "Автоподбор источника выдачи с снятыми галочками доступен для одной "
                "позиции; для группового запуска подбор идёт без галочек (auto)"
            ),
        )
    if issue_selection is not None and payload.remainder_allocation:
        raise HTTPException(
            status_code=422,
            detail=(
                "Источник выдачи выбирается один раз: либо автоподбор (#282), "
                "либо явный выбор остатка (remainder_allocation)"
            ),
        )

    for position_id in payload.position_ids:
        selection = None
        if issue_selection is not None:
            selection = issue_selection.model_copy(
                update={
                    "idempotency_key": (
                        f"{issue_selection.idempotency_key}:{position_id}"
                        if issue_selection.idempotency_key
                        else None
                    ),
                    # Снятными галочками управляет окно одной позиции; при
                    # автоподборе (group launch) их нет вовсе.
                    "excluded_balance_ids": (
                        [] if issue_selection.auto else issue_selection.excluded_balance_ids
                    ),
                }
            )
        try:
            # Savepoint на позицию: неудачная позиция откатывается сама,
            # уже выпущенные остаются в transaksi роута (раньше db.rollback()
            # съедал и их).
            async with db.begin_nested():
                result = await _process_position_take_to_work(
                    db,
                    position_id,
                    remainder_allocation=allocation_dict if len(payload.position_ids) == 1 else None,
                    release_quantity=payload.release_quantity if len(payload.position_ids) == 1 else None,
                    issue=selection,
                    current_user_id=current_user.id,
                )
            results.append(result)
        except ValueError as exc:
            # Отказ подбора/выдачи (#282): позиция откатана savepoint'ом,
            # оператору — русский текст причины без цифровых id.
            import logging
            logging.getLogger(__name__).warning(
                "take-to-work issue refused for position %s: %s", position_id, exc
            )
            results.append(TakeToWorkResult(position_id=position_id, status="failed", reason=str(exc)))
        except Exception as exc:
            import logging
            logger = logging.getLogger(__name__)
            logger.exception(f"take-to-work failed for position {position_id}")
            # `begin_nested` уже откатил savepoint этой позиции. Откат всей
            # сессии здесь стёр бы и ранее выпущенные позиции батча, оставив
            # в ответе ложный `success` с несуществующим release_batch_id.
            # Но исключение могло возникнуть ВНЕ savepoint — например, на
            # autoflush при входе в `begin_nested`. Тогда сессия неактивна и
            # без отката следующие позиции упадут `PendingRollbackError`.
            if not db.is_active:
                await _rollback_batch_after_session_error(db, results)
            results.append(TakeToWorkResult(
                position_id=position_id,
                status="failed",
                reason=f"Internal error: {exc!s}",
            ))

    # Коммит ДО ответа: `get_db` коммитит после выхода из зависимости, а
    # FastAPI 0.106+ отдаёт ответ раньше. Без этого клиент, получив 200,
    # перечитывает строки контроля и видит позицию ещё не запущенной.
    await db.commit()
    return TakeToWorkResponse(results=results, issue_summary=_group_issue_summary(results))


async def _rollback_batch_after_session_error(
    db: AsyncSession, results: list[TakeToWorkResult]
) -> None:
    """Откатить батч, если сессия сломалась вне savepoint'а позиции.

    В этом случае откат неизбежен (иначе сессия не примет следующие
    операции), но он стирает и уже выпущенные позиции. Ответ обязан это
    отразить: помечаем их ``failed``, а не оставляем ложный ``success``.
    Позиция, на которой возникло исключение, добавляется вызывающим.
    """
    await db.rollback()
    for index, item in enumerate(results):
        if item.status == "success":
            results[index] = item.model_copy(
                update={
                    "status": "failed",
                    "reason": "Batch rolled back after session-level error",
                    "release_batch_id": None,
                    "internal_plan_id": None,
                    "tasks_created": None,
                    "issue": None,
                }
            )


def _group_issue_summary(results: list[TakeToWorkResult]) -> IssueSummary | None:
    """Один общий итог подбора по всем позициям запуска (#282).

    Групповой «Взять в работу» не показывает галочки по каждой позиции —
    вместо них сводка «собрано X из Y, дефицит Z» на весь запуск.
    """
    issued = [item.issue for item in results if item.issue is not None]
    if not issued:
        return None

    def _to_decimal(value: str | None) -> Decimal | None:
        return None if not value else Decimal(value.replace(",", "."))

    def _sum(values: list[Decimal | None]) -> Decimal:
        return sum((v for v in values if v is not None), Decimal(0))

    required = [_to_decimal(item.required) for item in issued]
    collected = _sum([_to_decimal(item.collected) for item in issued])
    deficit = _sum([_to_decimal(item.deficit) for item in issued])
    from app.services.shopfloor.common import format_quantity

    return IssueSummary(
        issue_no=None,
        required=format_quantity(_sum(required)) if any(v is not None for v in required) else None,
        collected=format_quantity(collected),
        deficit=format_quantity(deficit),
        transfers=[t for item in issued for t in item.transfers],
        skipped_stages=[s for item in issued for s in item.skipped_stages],
    )



@router.post("/rows/{position_id}/cancel", dependencies=[Depends(require_role(list(WRITER_ROLES)))])
async def cancel_position(
    position_id: int,
    payload: StatusActionIn | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Cancel an approved or released position. Moves position to cancelled status."""
    pos = await db.get(PlanPosition, position_id)
    if pos is None:
        raise HTTPException(status_code=404, detail="Position not found")
    require_current_length_model(await db.get(ProductionPlan, pos.production_plan_id))

    if pos.status not in {PlanPositionStatus.approved, PlanPositionStatus.released}:
        raise HTTPException(status_code=400, detail=f"Нельзя отменить позицию со статусом '{pos.status.value}'")

    from_status = pos.status.value
    pos.status = PlanPositionStatus.cancelled

    from app.models.audit_log import AuditAction, AuditEntityType
    from app.services.audit_log_service import log_action
    await log_action(
        db,
        status="success",
        title="Отмена позиции",
        message=f"Позиция #{position_id} отменена (предыдущий статус: '{from_status}').",
        user_id=current_user.id,
        action=AuditAction.CANCEL,
        entity_type=AuditEntityType.PLAN_POSITION,
        entity_id=position_id,
        changes={"before": {"status": from_status}, "after": {"status": PlanPositionStatus.cancelled.value}},
        comment=payload.reason if payload else None,
    )

    await _refresh_plan_status(db, pos.production_plan_id)
    await db.commit()

    return {
        "id": pos.id,
        "production_plan_id": pos.production_plan_id,
        "status": pos.status.value,
    }


@router.post(
    "/rows/cancel-batch",
    response_model=BatchActionResponse,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def cancel_positions_batch(
    payload: CancelBatchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BatchActionResponse:
    import logging
    logger = logging.getLogger(__name__)

    plan_ids: set[int] = set()
    results: list[BatchActionResult] = []
    for position_id in payload.position_ids:
        try:
            async with db.begin_nested():
                result = await _process_position_cancel(
                    db, position_id, current_user.id, payload.reason
                )
                results.append(result)
                if result.status == "success":
                    pos = await db.get(PlanPosition, position_id)
                    if pos:
                        plan_ids.add(pos.production_plan_id)
        except Exception:
            logger.exception("cancel_positions_batch: unexpected error for id %s", position_id)
            results.append(
                BatchActionResult(
                    position_id=position_id,
                    status="failed",
                    reason="Внутренняя ошибка сервера",
                )
            )
    for plan_id in plan_ids:
        await _refresh_plan_status(db, plan_id)
    return BatchActionResponse(results=results)


@router.post("/rows/{position_id}/restore", dependencies=[Depends(require_role(list(WRITER_ROLES)))])
async def restore_position(
    position_id: int,
    payload: StatusActionIn | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Restore a cancelled position to its previous status based on history."""
    pos = await db.get(PlanPosition, position_id)
    if pos is None:
        raise HTTPException(status_code=404, detail="Position not found")
    require_current_length_model(await db.get(ProductionPlan, pos.production_plan_id))

    if pos.status != PlanPositionStatus.cancelled:
        raise HTTPException(status_code=400, detail=f"Нельзя восстановить позицию со статусом '{pos.status.value}'")

    # Find last cancellation history record from audit_logs
    from sqlalchemy import select

    from app.models.audit_log import AuditAction, AuditEntityType, AuditLog
    last_cancel = (
        await db.execute(
            select(AuditLog)
            .where(
                AuditLog.entity_type == AuditEntityType.PLAN_POSITION.value,
                AuditLog.entity_id == position_id,
                AuditLog.action == AuditAction.CANCEL.value,
            )
            .order_by(AuditLog.created_at.desc())
        )
    ).scalars().first()

    if last_cancel is None or not last_cancel.changes or "before" not in last_cancel.changes:
        raise HTTPException(status_code=400, detail="Нет истории отмены — восстановление невозможно")

    target_status_value = last_cancel.changes["before"].get("status")
    if target_status_value not in {PlanPositionStatus.approved.value, PlanPositionStatus.released.value}:
        raise HTTPException(status_code=400, detail=f"Недопустимый статус для восстановления: '{target_status_value}'")

    pos.status = PlanPositionStatus(target_status_value)
    
    from app.services.audit_log_service import log_action
    await log_action(
        db,
        status="success",
        title="Восстановление позиции",
        message=f"Позиция #{position_id} восстановлена из отмененных в статус '{target_status_value}'.",
        user_id=current_user.id,
        action=AuditAction.RESTORE,
        entity_type=AuditEntityType.PLAN_POSITION,
        entity_id=position_id,
        changes={"before": {"status": PlanPositionStatus.cancelled.value}, "after": {"status": target_status_value}},
        comment=payload.reason if payload else None,
    )
    
    await _refresh_plan_status(db, pos.production_plan_id)
    await db.commit()

    return {
        "id": pos.id,
        "production_plan_id": pos.production_plan_id,
        "status": pos.status.value,
    }


@router.post(
    "/rows/restore-batch",
    response_model=BatchActionResponse,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def restore_positions_batch(
    payload: RestoreBatchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BatchActionResponse:
    import logging
    logger = logging.getLogger(__name__)

    plan_ids: set[int] = set()
    results: list[BatchActionResult] = []
    for position_id in payload.position_ids:
        try:
            async with db.begin_nested():
                result = await _process_position_restore(
                    db, position_id, current_user.id, payload.reason
                )
                results.append(result)
                if result.status == "success":
                    pos = await db.get(PlanPosition, position_id)
                    if pos:
                        plan_ids.add(pos.production_plan_id)
        except Exception:
            logger.exception("restore_positions_batch: unexpected error for id %s", position_id)
            results.append(
                BatchActionResult(
                    position_id=position_id,
                    status="failed",
                    reason="Внутренняя ошибка сервера",
                )
            )
    for plan_id in plan_ids:
        await _refresh_plan_status(db, plan_id)
    return BatchActionResponse(results=results)


# --- New bulk endpoints with savepoint isolation ----------------------------


class SoftDeleteBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    position_ids: list[int]
    reason: str | None = None


@router.post(
    "/rows/soft-delete-batch",
    response_model=BatchActionResponse,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def soft_delete_positions_batch(
    payload: SoftDeleteBatchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BatchActionResponse:
    """Soft-delete multiple cancelled positions in a single request.

    Each position is processed in a savepoint; failures on one row
    never roll back the rest of the batch.
    """
    import logging
    logger = logging.getLogger(__name__)

    results: list[BatchActionResult] = []
    for position_id in payload.position_ids:
        try:
            async with db.begin_nested():
                pos = await db.get(PlanPosition, position_id)
                if pos is None or pos.deleted_at is not None:
                    raise ValueError("Position not found")
                if pos.status != PlanPositionStatus.cancelled:
                    results.append(
                        BatchActionResult(
                            position_id=position_id,
                            status="skipped",
                            reason=f"Статус '{pos.status.value}' — можно удалять только отменённые позиции",
                        )
                    )
                    continue
                await soft_delete_cancelled_position(
                    db,
                    pos.production_plan_id,
                    position_id,
                    changed_by=current_user.id,
                    reason=payload.reason or "Удалена из списка",
                )
                results.append(BatchActionResult(position_id=position_id, status="success"))
        except ValueError as exc:
            results.append(BatchActionResult(position_id=position_id, status="failed", reason=str(exc)))
        except Exception:
            logger.exception("soft_delete_positions_batch: unexpected error for id %s", position_id)
            results.append(
                BatchActionResult(position_id=position_id, status="failed", reason="Внутренняя ошибка сервера")
            )
    return BatchActionResponse(results=results)


class ManualPassBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    position_ids: list[int]
    target_route_stage_id: int | None = None
    complete_route: bool = False
    comment: str | None = None
    idempotency_key: str | None = None


class ManualPassBatchResult(BaseModel):
    position_id: int
    status: Literal["success", "failed", "skipped"]
    reason: str | None = None
    movements_created: int | None = None
    transfers_created: int | None = None
    tasks_created: int | None = None
    position_completed: bool | None = None


class ManualPassBatchResponse(BaseModel):
    results: list[ManualPassBatchResult]


@router.post(
    "/rows/manual-pass-batch",
    response_model=ManualPassBatchResponse,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def manual_pass_positions_batch(
    payload: ManualPassBatchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    plant_config: PlantConfig = Depends(get_plant_config),
) -> ManualPassBatchResponse:
    """Run a manual through-pass for many positions in a single request.

    Each position runs in a savepoint so the failure of one position
    does not poison the others.
    """
    import logging
    logger = logging.getLogger(__name__)

    base_key = (payload.idempotency_key or uuid4().hex).strip() or uuid4().hex
    results: list[ManualPassBatchResult] = []

    for index, position_id in enumerate(payload.position_ids):
        per_position_key = f"{base_key}:{index}"
        try:
            async with db.begin_nested():
                result = await _do_manual_pass(
                    db,
                    position_id,
                    ManualPassRequest(
                        target_route_stage_id=payload.target_route_stage_id,
                        complete_route=payload.complete_route,
                        comment=payload.comment,
                        idempotency_key=per_position_key,
                    ),
                    current_user,
                    plant_config=plant_config,
                )
                results.append(
                    ManualPassBatchResult(
                        position_id=position_id,
                        status="success",
                        movements_created=result.movements_created,
                        transfers_created=result.transfers_created,
                        tasks_created=result.tasks_created,
                        position_completed=result.position_completed,
                    )
                )
        except HTTPException as exc:
            results.append(
                ManualPassBatchResult(
                    position_id=position_id,
                    status="failed",
                    reason=str(exc.detail),
                )
            )
        except ValueError as exc:
            results.append(ManualPassBatchResult(position_id=position_id, status="failed", reason=str(exc)))
        except Exception:
            logger.exception("manual_pass_positions_batch: unexpected error for id %s", position_id)
            results.append(
                ManualPassBatchResult(position_id=position_id, status="failed", reason="Внутренняя ошибка сервера")
            )
    return ManualPassBatchResponse(results=results)


async def _process_position_cancel(
    db: AsyncSession,
    position_id: int,
    current_user_id: int | None,
    reason: str | None,
) -> BatchActionResult:
    pos = await db.get(PlanPosition, position_id)
    if pos is None or pos.deleted_at is not None:
        return BatchActionResult(position_id=position_id, status="failed", reason="Position not found")
    try:
        require_current_length_model(await db.get(ProductionPlan, pos.production_plan_id))
    except ValueError as exc:
        return BatchActionResult(position_id=position_id, status="failed", reason=str(exc))
    if pos.status == PlanPositionStatus.cancelled:
        return BatchActionResult(position_id=position_id, status="skipped", reason="Position is already cancelled")
    if pos.status not in {PlanPositionStatus.approved, PlanPositionStatus.released}:
        return BatchActionResult(
            position_id=position_id,
            status="failed",
            reason=f"Нельзя отменить позицию со статусом '{pos.status.value}'",
        )

    from_status = pos.status.value
    pos.status = PlanPositionStatus.cancelled

    from app.models.audit_log import AuditAction, AuditEntityType
    from app.services.audit_log_service import log_action
    await log_action(
        db,
        status="success",
        title="Отмена позиции",
        message=f"Позиция #{position_id} отменена в пакете (предыдущий статус: '{from_status}').",
        user_id=current_user_id,
        action=AuditAction.CANCEL,
        entity_type=AuditEntityType.PLAN_POSITION,
        entity_id=position_id,
        changes={"before": {"status": from_status}, "after": {"status": PlanPositionStatus.cancelled.value}},
        comment=reason,
    )
    return BatchActionResult(position_id=position_id, status="success")



async def _process_position_restore(
    db: AsyncSession,
    position_id: int,
    current_user_id: int | None,
    reason: str | None,
) -> BatchActionResult:
    pos = await db.get(PlanPosition, position_id)
    if pos is None or pos.deleted_at is not None:
        return BatchActionResult(position_id=position_id, status="failed", reason="Position not found")
    try:
        require_current_length_model(await db.get(ProductionPlan, pos.production_plan_id))
    except ValueError as exc:
        return BatchActionResult(position_id=position_id, status="failed", reason=str(exc))
    if pos.status in {PlanPositionStatus.approved, PlanPositionStatus.released}:
        return BatchActionResult(position_id=position_id, status="skipped", reason="Position is already active")
    if pos.status != PlanPositionStatus.cancelled:
        return BatchActionResult(
            position_id=position_id,
            status="failed",
            reason=f"Нельзя восстановить позицию со статусом '{pos.status.value}'",
        )

    # Find last cancellation history record from audit_logs
    from app.models.audit_log import AuditAction, AuditEntityType, AuditLog
    last_cancel = (
        await db.execute(
            select(AuditLog)
            .where(
                AuditLog.entity_type == AuditEntityType.PLAN_POSITION.value,
                AuditLog.entity_id == position_id,
                AuditLog.action == AuditAction.CANCEL.value,
            )
            .order_by(AuditLog.created_at.desc())
        )
    ).scalars().first()

    if last_cancel is None or not last_cancel.changes or "before" not in last_cancel.changes:
        return BatchActionResult(position_id=position_id, status="failed", reason="Нет истории отмены — восстановление невозможно")

    target_status_value = last_cancel.changes["before"].get("status")
    if target_status_value not in {PlanPositionStatus.approved.value, PlanPositionStatus.released.value}:
        return BatchActionResult(
            position_id=position_id,
            status="failed",
            reason=f"Недопустимый статус для восстановления: '{target_status_value}'",
        )

    pos.status = PlanPositionStatus(target_status_value)
    
    from app.services.audit_log_service import log_action
    await log_action(
        db,
        status="success",
        title="Восстановление позиции",
        message=f"Позиция #{position_id} восстановлена из отмененных в статус '{target_status_value}' в пакете.",
        user_id=current_user_id,
        action=AuditAction.RESTORE,
        entity_type=AuditEntityType.PLAN_POSITION,
        entity_id=position_id,
        changes={"before": {"status": PlanPositionStatus.cancelled.value}, "after": {"status": target_status_value}},
        comment=reason,
    )
    return BatchActionResult(position_id=position_id, status="success")


async def _process_position_take_to_work(
    db: AsyncSession,
    position_id: int,
    remainder_allocation: dict[int, Decimal] | None = None,
    release_quantity: Decimal | None = None,
    issue: IssueSelection | None = None,
    current_user_id: int = 1,
) -> TakeToWorkResult:
    """Process a single position: validate and release into production."""
    # Check position exists
    pos = await db.get(PlanPosition, position_id)
    if pos is None:
        return TakeToWorkResult(
            position_id=position_id,
            status="failed",
            reason="Plan position not found",
        )

    # Check if already has tasks (SectionPlanLines)
    existing_lines = await db.scalar(
        select(func.count(SectionPlanLine.id)).where(SectionPlanLine.plan_position_id == position_id)
    )
    if existing_lines and existing_lines > 0:
        return TakeToWorkResult(
            position_id=position_id,
            status="already_started",
            reason="Position already has tasks created",
        )

    # Check position is approved or released
    if pos.status not in {PlanPositionStatus.approved, PlanPositionStatus.released}:
        return TakeToWorkResult(
            position_id=position_id,
            status="failed",
            reason=f"Position status is '{pos.status.value}', must be 'approved' or 'released'",
        )

    # Check parent production plan is in a launchable state. If the plan status
    # drifted out of sync with its positions (e.g. plan='released' but no
    # positions are released yet), self-heal by re-deriving the status from the
    # positions before failing.
    plan = await db.get(ProductionPlan, pos.production_plan_id)
    try:
        require_current_length_model(plan)
    except ValueError as exc:
        return TakeToWorkResult(
            position_id=position_id,
            status="failed",
            reason=str(exc),
        )
    if plan is not None and plan.status not in {
        ProductionPlanStatus.approved,
        ProductionPlanStatus.partially_released,
    }:
        await _refresh_plan_status(db, plan.id)
        await db.flush()
        await db.refresh(plan)
        if plan.status not in {
            ProductionPlanStatus.approved,
            ProductionPlanStatus.partially_released,
        }:
            return TakeToWorkResult(
                position_id=position_id,
                status="failed",
                reason=(
                    f"Production plan status is '{plan.status.value}'; "
                    "only 'approved' or 'partially_released' plans can be launched"
                ),
            )

    # Resolve route
    route_info = await resolve_position_route(db, pos)

    if route_info.route_id is None:
        return TakeToWorkResult(
            position_id=position_id,
            status="failed",
            reason=route_info.error or "No route found for this position",
        )

    # Verify route is active
    route = await db.get(ProductionRoute, route_info.route_id)
    if route is None or not route.is_active:
        return TakeToWorkResult(
            position_id=position_id,
            status="failed",
            reason="Route is not active",
        )

    # Verify route has active sections
    stages = (
        await db.execute(
            select(RouteStage)
            .where(RouteStage.route_id == route_info.route_id)
            .join(Section, RouteStage.section_id == Section.id)
            .where(Section.is_active == True)
            .order_by(RouteStage.sequence)
        )
    ).scalars().all()

    if not stages:
        return TakeToWorkResult(
            position_id=position_id,
            status="failed",
            reason="Route has no active stages",
        )

    # Create and release batch
    try:
        qty_to_release = release_quantity if release_quantity is not None else pos.quantity
        batch_summary = await create_release_batch(
            db,
            production_plan_id=pos.production_plan_id,
            positions=[{"plan_position_id": position_id, "release_quantity": str(qty_to_release)}],
        )
        release_summary = await release_batch(db, batch_summary["id"], remainder_allocation=remainder_allocation)

        result = TakeToWorkResult(
            position_id=position_id,
            status="success",
            release_batch_id=batch_summary["id"],
            internal_plan_id=release_summary.get("internal_plan_id"),
            tasks_created=release_summary.get("tasks_created"),
        )
    except ValueError as exc:
        return TakeToWorkResult(
            position_id=position_id,
            status="failed",
            reason=str(exc),
        )
    except Exception as exc:
        import logging
        logger = logging.getLogger(__name__)
        logger.exception("take-to-work failed for position %s", position_id)
        return TakeToWorkResult(
            position_id=position_id,
            status="failed",
            reason=f"Internal error: {exc!s}",
        )

    # ── Автоподбор источника выдачи (#282) ──────────────────────────────────
    # Вне блока ниже: сбой выдачи обязан ОТКАТИТЬ запуск позиции целиком
    # (savepoint вызывающего роута), а не превратиться в «failed» с уже
    # созданным релизом. Исключение уходит наружу русским текстом причины.
    if issue is not None and result.status == "success":
        # Потребность выдачи — вход этапа-адресата (после выпуска строки плана
        # уже созданы и посчитаны трансформ-осознанно), а не сумма выходов
        # позиции: иначе распил раздувает выданное количество и план задания
        # приёмника (#536).
        required = await resolve_issue_required(
            db,
            position=pos,
            release_quantity=release_quantity,
        )
        result.issue = await _execute_take_to_work_issue(
            db,
            position=pos,
            required=required,
            selection=issue,
            actor_id=current_user_id,
        )
    return result


async def _execute_take_to_work_issue(
    db: AsyncSession,
    *,
    position: PlanPosition,
    required: Decimal,
    selection: IssueSelection,
    actor_id: int,
) -> IssueSummary:
    """Подбор + выдача для одной позиции при взятии в работу (#282).

    Ключ идемпотентности — один на операцию; суффиксы шагов (``:0``,
    ``:0:stock-send`` …) наращивает ``issue_service``. Если клиент ключа не
    прислал, генерируем уникальный: повтор без ключа не должен выглядеть
    как replay.
    """
    from app.services import product_pair_resolver
    from app.transfers.issue_service import (
        execute_issue,
        issue_summary_payload,
    )

    effective_ids = await product_pair_resolver.resolve_effective_product_ids(db, position)
    if not effective_ids:
        raise ValueError("Источник выдачи: для позиции не определён артикул материала")

    base_key = selection.idempotency_key or f"take-to-work:{position.id}:{uuid4().hex}"
    result = await execute_issue(
        db,
        position=position,
        product_id=effective_ids[0],
        required=Decimal(str(required)),
        actor_id=actor_id,
        idempotency_key=base_key,
        excluded_balance_ids=set(selection.excluded_balance_ids) if not selection.auto else set(),
        shortage_strategy=selection.shortage_strategy,
    )
    return IssueSummary(**issue_summary_payload(result))


class ProductWipRemainderOut(BaseModel):
    spg_id: int
    spg_code: str
    spg_name: str
    # Сам признак оси операций (ADR-0055) и её этапы — данные, а не подпись:
    # `null` («не зафиксировано») и `[]` («без операций») клиент различает сам
    # (`formatCompletedOperationsLabel`) и не выводит состояние из текста.
    completed_operations: list[str] | None = None
    completed_stages: list[dict] = []
    spg_icon: str | None = None
    spg_icon_color: str | None = None
    dimensions: dict | None = None
    dimensions_label: str = DIMENSIONLESS_LABEL
    quantity: float
    max_completed_seq: int = 0

class ProductWipTaskOut(BaseModel):
    section_id: int
    section_code: str
    section_name: str
    operation_name: str
    section_icon: str | None = None
    section_icon_color: str | None = None
    dimensions: dict | None = None
    dimensions_label: str = DIMENSIONLESS_LABEL
    planned_qty: float
    completed_qty: float
    issued_qty: float
    active_tasks_count: int

class ProductWipComponentOut(BaseModel):
    """Компонент пары в сводке: остатки одного артикула (склад ведётся поштучно)."""

    sku: str
    product_id: int | None = None
    product_name: str
    remainders: list[ProductWipRemainderOut]


class ProductWipStatsOut(BaseModel):
    sku: str
    product_name: str
    product_id: int | None = None
    remainders: list[ProductWipRemainderOut]
    in_work: list[ProductWipTaskOut]
    # Пара — единый артикул плана (ADR-0023), но сырьё хранится поштучно:
    # остатки раскрываются покомпонентно, общей «складской пары» не бывает.
    is_pair: bool = False
    components: list[ProductWipComponentOut] = []
    # Код деградации: product_pair_not_found — строки нет в product_pairs,
    # показываем то, что нашлось по SKU-компонентам.
    warning: str | None = None


async def _product_remainders(db: AsyncSession, product_id: int) -> list[ProductWipRemainderOut]:
    """Остатки артикула на складах подготовки: СПГ + размеры + операции."""
    from app.services.material_operations import (
        canonicalize_completed_operations,
        completed_operation_stages,
    )
    from app.stock.import_service import resolve_operations_dictionary
    from app.stock.models import QualityState, StockBalance
    from app.stock.services import _dimensions_hash_key

    balances = (await db.execute(
        select(StockBalance, Section)
        .join(Section, Section.id == StockBalance.location_id)
        .where(
            StockBalance.product_id == product_id,
            StockBalance.balance_qty > 0,
            StockBalance.quality_state == QualityState.GOOD,
        )
        .order_by(StockBalance.refreshed_at)
    )).all()

    # Справочник операций — один на весь ответ: этапы оси берутся из него,
    # а подпись состояния печатает клиент по общему правилу (#242).
    operations = await resolve_operations_dictionary(db)

    # Group by location/SPG + operations + dimensions (ADR-0001, ADR-0055):
    # разные размеры одного SKU на одной секции — разные строки, в общий
    # «котёл» не сводятся, и пройденные операции — тоже ось ключа остатка.
    # Материал, прошедший пресс, и сырьё, лежащее на том же участке с тем же
    # габаритом, — два разных остатка: слитая сумма говорила бы, что это одна
    # куча (ровно дефект `13388` из ADR-0055).
    rem_grouped: dict[tuple[int, tuple[str, ...] | None, str | None], dict] = {}
    for bal, section in balances:
        spg_section = await db.scalar(
            select(SpgSection).where(SpgSection.section_id == bal.location_id).limit(1)
        )
        spg = await db.get(StorageProductionGroup, spg_section.spg_id) if spg_section else None
        spg_id = spg.id if spg else 0
        spg_code = spg.code if spg else ""
        spg_name = spg.name if spg else section.name
        spg_icon = spg.icon if spg else section.icon
        spg_icon_color = spg.icon_color if spg else section.icon_color

        # Признак берётся из самой строки остатка, а не из названия участка:
        # он и есть пятая ось ключа, и подпись обязана совпадать с ним.
        ops = canonicalize_completed_operations(bal.completed_operations)
        ops_key = tuple(ops) if ops is not None else None
        stages = completed_operation_stages(ops, operations)
        dims = canonicalize_dimensions(bal.dimensions)
        dims_key = _dimensions_hash_key(dims)
        key = (spg_id, ops_key, dims_key)
        if key not in rem_grouped:
            rem_grouped[key] = {
                "spg_id": spg_id,
                "spg_code": spg_code,
                "spg_name": spg_name,
                "spg_icon": spg_icon,
                "spg_icon_color": spg_icon_color,
                "completed_operations": ops,
                "completed_stages": stages,
                "max_completed_seq": max(
                    (stage["sequence"] for stage in stages), default=0
                ),
                "dimensions": dims,
                "dimensions_label": format_dimensions(dims),
                "quantity": 0.0,
            }
        rem_grouped[key]["quantity"] += float(bal.balance_qty or 0)

    return sorted(
        [
            ProductWipRemainderOut(
                spg_id=val["spg_id"],
                spg_code=val["spg_code"],
                spg_name=val["spg_name"],
                completed_operations=val["completed_operations"],
                completed_stages=val["completed_stages"],
                spg_icon=val["spg_icon"],
                spg_icon_color=val["spg_icon_color"],
                dimensions=val["dimensions"],
                dimensions_label=val["dimensions_label"],
                max_completed_seq=val["max_completed_seq"],
                quantity=val["quantity"],
            )
            for val in rem_grouped.values()
            if val["quantity"] != 0.0
        ],
        key=lambda r: r.max_completed_seq,
        reverse=True,
    )


async def _work_rows(
    db: AsyncSession,
    *,
    product_id: int | None = None,
    position_skus: set[str] | None = None,
) -> list:
    """Активные задачи (ready/in_progress): по продукту либо по артикулам позиций.

    Только производственные секции: у складских задач (``ready``-источники
    для Transfer, которые создают ``transfer_send`` и экран «Передачи») этап
    маршрута транзитный и операций не имеет — в «в работе» им не место,
    остатки по складам отдаёт левая колонка.
    """
    from sqlalchemy.orm import selectinload

    work_q = (
        select(WorkTask, Section, RouteStage)
        .join(Section, WorkTask.section_id == Section.id)
        .join(RouteStage, WorkTask.route_stage_id == RouteStage.id)
        .options(selectinload(RouteStage.operations))
        .where(
            WorkTask.status.in_([WorkTaskStatus.ready, WorkTaskStatus.in_progress]),
            Section.type == SECTION_TYPE_PRODUCTION,
        )
        .order_by(RouteStage.sequence)
    )
    if product_id is not None:
        work_q = work_q.where(WorkTask.product_id == product_id)
    if position_skus is not None:
        # У парной задачи product_id = product_a — это внутренняя деталь
        # резолва; «в работе» пары берём по её же позициям, а не по продукту.
        # Позиция хранит написание на момент импорта — терпимо к дефису (#474).
        work_q = (
            work_q.join(SectionPlanLine, WorkTask.section_plan_line_id == SectionPlanLine.id)
            .join(PlanPosition, SectionPlanLine.plan_position_id == PlanPosition.id)
            .where(
                or_(
                    PlanPosition.source_sku.in_(position_skus),
                    sku_loose_sql(PlanPosition.source_sku).in_(
                        {sku_loose(sku) for sku in position_skus}
                    ),
                )
            )
        )
    return (await db.execute(work_q)).all()


async def _group_work_tasks(db: AsyncSession, work_rows: list) -> list[ProductWipTaskOut]:
    """Группировка задач по секциям, операциям и размерам (ADR-0001)."""
    from app.stock.services import StockProjectionManager, _dimensions_hash_key

    pm = StockProjectionManager()
    all_wt_ids = [wt.id for wt, _, _ in work_rows]
    tasks_cache_bulk = await pm.get_tasks_cache_bulk(db, all_wt_ids)

    grouped: dict[tuple[int, str, str | None], dict] = {}
    for wt, sec, stage in work_rows:
        op_name = "Неизвестная операция"
        if wt.selected_operation_code and stage.operations:
            for op in stage.operations:
                if op.operation_code == wt.selected_operation_code:
                    op_name = op.operation_name
                    break
            else:
                op_name = stage.operations[0].operation_name
        elif stage.operations:
            op_name = stage.operations[0].operation_name

        dims = canonicalize_dimensions(wt.dimensions)
        key = (sec.id, op_name, _dimensions_hash_key(dims))
        if key not in grouped:
            grouped[key] = {
                "section_id": sec.id,
                "section_code": sec.code,
                "section_name": sec.name,
                "section_icon": sec.icon,
                "section_icon_color": sec.icon_color,
                "operation_name": op_name,
                "dimensions": dims,
                "dimensions_label": format_dimensions(dims),
                "planned_qty": 0.0,
                "completed_qty": 0.0,
                "issued_qty": 0.0,
                "active_tasks_count": 0,
            }

        wt_cache = tasks_cache_bulk.get(wt.id, {})
        grouped[key]["planned_qty"] += float(wt.planned_quantity or 0)
        grouped[key]["completed_qty"] += float(wt_cache.get("completed_quantity", 0) or 0)
        grouped[key]["issued_qty"] += float(wt_cache.get("issued_quantity", 0) or 0)
        grouped[key]["active_tasks_count"] += 1

    return [
        ProductWipTaskOut(
            section_id=val["section_id"],
            section_code=val["section_code"],
            section_name=val["section_name"],
            operation_name=val["operation_name"],
            section_icon=val["section_icon"],
            section_icon_color=val["section_icon_color"],
            dimensions=val["dimensions"],
            dimensions_label=val["dimensions_label"],
            planned_qty=val["planned_qty"],
            completed_qty=val["completed_qty"],
            issued_qty=val["issued_qty"],
            active_tasks_count=val["active_tasks_count"],
        )
        for val in grouped.values()
    ]


async def _pair_wip_stats(db: AsyncSession, sku: str) -> ProductWipStatsOut:
    """Сводка пары: покомпонентные остатки + задачи парных позиций."""
    from app.services import product_pair_resolver

    resolved_components, warning = await product_pair_resolver.resolve_pair_components_for_sku(db, sku)
    if not resolved_components or all(component.product is None for component in resolved_components):
        raise HTTPException(status_code=404, detail="Product not found")

    components = [
        ProductWipComponentOut(
            sku=component.sku,
            product_id=component.product.id if component.product is not None else None,
            product_name=component.product.name if component.product is not None else "",
            remainders=(
                await _product_remainders(db, component.product.id) if component.product is not None else []
            ),
        )
        for component in resolved_components
    ]
    # Заголовок несёт оба артикула: ненайденный показываем его SKU, не теряем.
    names = [
        component.product.name if component.product is not None else component.sku
        for component in resolved_components
    ]
    component_skus = [component.sku for component in resolved_components]
    # Позиции пишут компоненты в порядке строки Excel — проверяем оба порядка.
    position_skus = {
        sku,
        "+".join(component_skus),
        "+".join(reversed(component_skus)),
    }
    work_rows = await _work_rows(db, position_skus=position_skus)
    return ProductWipStatsOut(
        sku=sku,
        product_name=" + ".join(names) if names else sku,
        is_pair=True,
        remainders=[],
        components=components,
        in_work=await _group_work_tasks(db, work_rows),
        warning=warning,
    )


@router.get("/product-wip-stats/{sku}", response_model=ProductWipStatsOut)
async def get_product_wip_stats(
    sku: str,
    db: AsyncSession = Depends(get_db),
):
    """Сводка артикула: остатки на складах подготовки + активные задачи.

    Парная строка (составной ``A+B``, ADR-0023) раскрывается покомпонентно:
    склад ведёт сырьё поштучно, общего «остатка пары» не существует.
    """
    if "+" in sku:
        return await _pair_wip_stats(db, sku)

    # 1. Поиск продукта по артикулу. Точное написание выигрывает; дефис между
    # буквой и цифрой — оформление (#474), поэтому старый ``ALS-1103`` находит
    # канонический ``ALS1103``. Две карточки, отличающиеся только дефисом, —
    # неоднозначность: не угадываем.
    product = (
        await db.execute(select(Product).where(Product.sku == sku))
    ).scalar_one_or_none()
    if product is None:
        matches = (
            await db.execute(
                select(Product).where(sku_loose_sql(Product.sku) == sku_loose(sku))
            )
        ).scalars().all()
        product = matches[0] if len(matches) == 1 else None

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    return ProductWipStatsOut(
        sku=product.sku,
        product_name=product.name,
        product_id=product.id,
        remainders=await _product_remainders(db, product.id),
        in_work=await _group_work_tasks(db, await _work_rows(db, product_id=product.id)),
    )
