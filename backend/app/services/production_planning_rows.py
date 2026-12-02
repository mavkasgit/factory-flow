from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal

from sqlalchemy import String, and_, case, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.sorting import SortClause, apply_sort, parse_sort
from app.domain.dimensions import (
    format_cut_layout,
    format_dimensions,
    parse_dimensions_filter,
)
from app.models.audit_log import AuditEntityType, AuditLog
from app.models.internal_plan import SectionPlanLine
from app.models.product import Product
from app.models.production_plan import (
    PlanPosition,
    PlanPositionStatus,
    PositionStatusHistory,
)
from app.models.route import (
    ProductionRoute,
    RouteOperation,
    RouteStage,
    SectionOperation,
)
from app.models.section import Section
from app.models.transfer import Transfer
from app.models.work_task import (
    CLOSED_WORK_TASK_STATUSES,
    RESOLVED_WORK_TASK_STATUSES,
    WorkTask,
    WorkTaskStatus,
)
from app.services import column_values
from app.services.plan_position_hanger import (
    position_dimensions_for_task,
    resolve_positions_hanger,
)
from app.services.position_remainders import PositionStockFigures
from app.services.position_route_batch import resolve_position_routes_batch
from app.services.product_pair_resolver import PairResolutionCache
from app.services.route_anodizing import is_anodizing_section_code
from app.services.route_matcher import (
    ResolvedRouteInfo,
    resolve_position_route,
)
from app.stock.ledger import net_quantity_expr

MANUAL_ROUTE_PASS_PREFIX = "manual_route_pass:"

# Значения закрытых статусов задания для сравнения «по строке» (SQL-строка
# из выборки, а не Enum). Пропуск закрыт наравне с выполнением.
CLOSED_STATUS_VALUES = {status.value for status in CLOSED_WORK_TASK_STATUSES}


def _route_name_expr(route):
    """Имя маршрута — одно значение для ячейки, фильтра, сортировки и списка.

    Материализованный резолв (#548) — то же значение, что печатает ячейка.
    Строка, которую ещё не материализовали (старый INSERT, демо-сид), падает
    обратно на сохранённое назначение — поведение до #548.

    Фильтр подписывает позицию без маршрута как «Не назначен» (``coalesce``),
    но подпись — не значение сортировки: сортируем саму колонку, чтобы пустое
    место уходило в конец в любом направлении (``_ROWS_SORT_NULLS_LAST_FIELDS``).
    """
    return case(
        (PlanPosition.route_resolved_at.isnot(None), PlanPosition.route_resolved_name),
        else_=route.name,
    )


def effective_route_fields(
    position: PlanPosition, route_info: ResolvedRouteInfo
) -> tuple[int | None, str | None]:
    """``(route_id, route_name)`` для ответа: материализованный резолв.

    Ячейка обязана читать то же, что фильтр и справочник, иначе расхождение
    #548 вернётся с другой стороны. Резолвер остаётся источником диагностики
    (``route_source``/``route_error``), а пара id+имя берётся из позиции.
    """
    if position.route_resolved_at is not None:
        return position.route_resolved_id, position.route_resolved_name
    return route_info.route_id, route_info.route_name


def _sort_columns(product, route) -> dict[str, object]:
    """Единая таблица «поле ?sort= → выражение SQL» для строк плана.

    Таблица строится на запрос, потому что часть выражений завязана на алиасы
    этого запроса (sku продукта, маршрут). apply_sort сам валидирует поле по
    таблице и отвечает 400 на поле, которого здесь нет, — поэтому объявить
    поле, но не резолвить (или наоборот) нельзя.
    """
    return {
        "row_number": PlanPosition.source_row_number,
        "product_sku": func.coalesce(product.sku, PlanPosition.source_sku),
        "name": PlanPosition.source_name,
        "route": _route_name_expr(route),
        # Порядок статусов — по порядку значений в типе `plan_position_status`
        # (enum в Postgres сравнивается по нему, а не по строке): draft, invalid,
        # valid, approved, released, cancelled. Для страницы контроля это и есть
        # очередь операций — сперва утверждённые, потом то, что в работе, потом
        # отменённые. Перестановка значений в enum (нужна миграция с ALTER TYPE)
        # сломала бы и этот порядок: `test_rows_sort_by_status_queue_then_qty_desc`
        # фиксирует результат.
        "status": PlanPosition.status,
        "planned_qty": PlanPosition.quantity,
        "completed_qty": lambda: _completed_qty_subquery(),
        "due_date": PlanPosition.due_date,
        "sequence": lambda: _current_sequence_subquery(),
        "dimensions": lambda: _position_task_length_mm_expr(),
    }


# Курируемый набор полей сортировки: контракт для фронта. Валидация идёт по
# таблице выше, поэтому набор выводится из неё, а не живёт отдельно.
ROWS_SORT_FIELDS = frozenset(_sort_columns(Product, ProductionRoute))

# Ключ группировки строк по планам. Входит только в порядок по умолчанию, в
# контракт ?sort= не выведен: колонки «План» в таблице строк нет.
_GROUPING_SORT_FIELD = "production_plan_id"

# Пустые значения уходят в конец в ЛЮБОМ направлении: в Postgres DESC по
# умолчанию ставит NULL первым, и оператор, кликнувший «спустить», увидел бы
# неразмерные позиции и позиции без срока наверху. NOT NULL-колонки и
# подзапросы без NULL на этом не меняются.
_ROWS_SORT_NULLS_LAST_FIELDS = tuple(ROWS_SORT_FIELDS)

# Сортировка по умолчанию — планы новые сверху, внутри плана строки импорта по
# номеру, без номера в конце; третий ключ добавляет tiebreaker по id. Три ключа,
# а не один: строки разных планов не должны перемешиваться, а группировка по
# плану — это то, что оператор видит при первом открытии страницы.
_SORT_DEFAULT_CLAUSES = (
    SortClause(_GROUPING_SORT_FIELD, "desc"),
    SortClause("row_number", "asc"),
)

_ACTIVE_POSITION_STATUSES = (
    PlanPositionStatus.approved,
    PlanPositionStatus.released,
    PlanPositionStatus.cancelled,
)


@dataclass(frozen=True)
class PlanningRowsQueryParams:
    section_id: int | None = None
    search: str | None = None
    sort: str | None = None
    limit: int = 50
    offset: int = 0
    plan_position_id: str | None = None
    source_row_number: str | None = None
    production_plan_id: str | None = None
    product_sku: str | None = None
    source_sku: str | None = None
    source_name: str | None = None
    quantity: str | None = None
    route_name: str | None = None
    status: str | None = None
    current_stage_section_name: str | None = None
    dimensions: str | None = None


def _active_positions_stmt():
    return (
        select(PlanPosition)
        .where(PlanPosition.status.in_(_ACTIVE_POSITION_STATUSES))
        .where(PlanPosition.deleted_at.is_(None))
    )


def _operation_name_search_exists(search_like: str):
    return exists(
        select(1)
        .select_from(SectionPlanLine)
        .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
        .join(RouteStage, RouteStage.id == WorkTask.route_stage_id)
        .join(RouteOperation, RouteOperation.route_stage_id == RouteStage.id)
        .where(
            SectionPlanLine.plan_position_id == PlanPosition.id,
            RouteOperation.operation_name.ilike(search_like),
        )
    )


def _position_has_task_on_section_exists(section_id: int):
    return exists(
        select(1)
        .select_from(SectionPlanLine)
        .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
        .join(RouteStage, RouteStage.id == SectionPlanLine.route_stage_id)
        .where(
            SectionPlanLine.plan_position_id == PlanPosition.id,
            RouteStage.section_id == section_id,
            WorkTask.status.in_([WorkTaskStatus.in_progress, WorkTaskStatus.ready]),
        )
    )


def _current_stage_section_name_exists(section_name_like: str):
    return exists(
        select(1)
        .select_from(SectionPlanLine)
        .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
        .join(RouteStage, RouteStage.id == SectionPlanLine.route_stage_id)
        .join(Section, Section.id == RouteStage.section_id)
        .where(
            SectionPlanLine.plan_position_id == PlanPosition.id,
            Section.name.ilike(section_name_like),
            WorkTask.status.in_([WorkTaskStatus.in_progress, WorkTaskStatus.ready]),
        )
    )


def _position_is_completed_condition():
    # Условие повторяет агрегат ``is_completed`` списка строк: есть хотя бы
    # одно задание, все задания закрыты результатом (completed/skipped), либо
    # закрыт финальный этап. Позиция со строками плана без заданий (одни
    # склады) выполнением не считается — она не начата.
    has_work_tasks = exists(
        select(1)
        .select_from(SectionPlanLine)
        .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
        .where(SectionPlanLine.plan_position_id == PlanPosition.id)
    )
    # Отмена результатом не является (см. ``RESOLVED_WORK_TASK_STATUSES``):
    # позиция с отменённым заданием выполненной не становится.
    no_unresolved_tasks = ~exists(
        select(1)
        .select_from(SectionPlanLine)
        .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
        .where(
            SectionPlanLine.plan_position_id == PlanPosition.id,
            WorkTask.status.notin_(RESOLVED_WORK_TASK_STATUSES),
        )
    )
    final_stage_completed = exists(
        select(1)
        .select_from(SectionPlanLine)
        .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
        .join(RouteStage, RouteStage.id == SectionPlanLine.route_stage_id)
        .where(
            SectionPlanLine.plan_position_id == PlanPosition.id,
            WorkTask.status.in_(RESOLVED_WORK_TASK_STATUSES),
            RouteStage.is_final.is_(True),
        )
    )
    return or_(and_(has_work_tasks, no_unresolved_tasks), final_stage_completed)


def _completed_qty_subquery():
    return (
        select(func.coalesce(func.sum(SectionPlanLine.cached_completed_quantity), 0))
        .where(SectionPlanLine.plan_position_id == PlanPosition.id)
        .correlate(PlanPosition)
        .scalar_subquery()
    )


def _current_sequence_subquery():
    return (
        select(func.min(RouteStage.sequence))
        .select_from(SectionPlanLine)
        .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
        .join(RouteStage, RouteStage.id == SectionPlanLine.route_stage_id)
        .where(
            SectionPlanLine.plan_position_id == PlanPosition.id,
            WorkTask.status.in_([WorkTaskStatus.in_progress, WorkTaskStatus.ready]),
        )
        .correlate(PlanPosition)
        .scalar_subquery()
    )


def _position_task_length_mm_expr():
    """SQL-выражение длины задания позиции (как ``position_dimensions_for_task``).

    Источники: ``input_dimensions["length_mm"]``; при отсутствии у
    нетрансформирующей позиции (``input_quantity`` NULL) — длина единственного
    выхода ``outputs[0]["dimensions"]["length_mm"]``. ``NULL`` — безразмерные.
    """
    input_len = PlanPosition.input_dimensions["length_mm"].as_float()
    output_len = PlanPosition.outputs[0]["dimensions"]["length_mm"].as_float()
    return case(
        (input_len.isnot(None), input_len),
        (PlanPosition.input_quantity.is_(None), output_len),
        else_=None,
    )


def _position_task_dimensions_expr():
    """SQL-выражение габарита задания позиции (канонический JSONB) или NULL.

    Для фильтра точного совпадения: ``dimensions_match_clause`` сравнивает
    JSONB, поэтому оборачиваем длину в ``{"length_mm": N}``.
    """
    return case(
        (_position_task_length_mm_expr().isnot(None), func.jsonb_build_object("length_mm", _position_task_length_mm_expr())),
        else_=None,
    )


def _current_stage_section_name_expr():
    """Название текущего этапа позиции — как ``current_stage_section_name``.

    Список строк выбирает этап в Python: активное задание (``in_progress``,
    затем ``ready``) с наименьшим номером; если активных нет — первый
    незакрытый этап, а если закрыты все — последний. Справочник «Этапа»
    обязан повторять ровно это, иначе выбранное значение не сузит таблицу.
    """
    closed = WorkTask.status.in_(CLOSED_WORK_TASK_STATUSES)
    return (
        select(Section.name)
        .select_from(SectionPlanLine)
        .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
        .join(RouteStage, RouteStage.id == WorkTask.route_stage_id)
        .join(Section, Section.id == RouteStage.section_id)
        .where(SectionPlanLine.plan_position_id == PlanPosition.id)
        .order_by(
            case(
                (WorkTask.status == WorkTaskStatus.in_progress, 0),
                (WorkTask.status == WorkTaskStatus.ready, 1),
                (closed, 3),
                else_=2,
            ),
            case((closed, -RouteStage.sequence), else_=RouteStage.sequence),
        )
        .limit(1)
        .correlate(PlanPosition)
        .scalar_subquery()
    )


def _apply_planning_rows_filters(stmt, params: PlanningRowsQueryParams, *, product: Product | None = None, route: ProductionRoute | None = None):
    if product is None:
        product = Product
    if route is None:
        route = ProductionRoute

    stmt = stmt.outerjoin(product, product.id == PlanPosition.product_id)
    stmt = stmt.outerjoin(route, route.id == PlanPosition.route_id)

    if params.section_id is not None:
        stmt = stmt.where(_position_has_task_on_section_exists(params.section_id))

    if params.plan_position_id:
        stmt = stmt.where(cast(PlanPosition.id, String).ilike(f"%{params.plan_position_id}%"))

    if params.source_row_number:
        stmt = stmt.where(cast(PlanPosition.source_row_number, String).ilike(f"%{params.source_row_number}%"))

    if params.production_plan_id:
        stmt = stmt.where(cast(PlanPosition.production_plan_id, String).ilike(f"%{params.production_plan_id}%"))

    sku_filter = params.product_sku or params.source_sku
    if sku_filter:
        sku_like = f"%{sku_filter}%"
        stmt = stmt.where(
            or_(
                PlanPosition.source_sku.ilike(sku_like),
                product.sku.ilike(sku_like),
            )
        )

    if params.source_name:
        stmt = stmt.where(PlanPosition.source_name.ilike(f"%{params.source_name}%"))

    if params.quantity:
        stmt = stmt.where(cast(PlanPosition.quantity, String).ilike(f"%{params.quantity}%"))

    if params.route_name:
        route_like = f"%{params.route_name}%"
        stmt = stmt.where(
            func.coalesce(_route_name_expr(route), "Не назначен").ilike(route_like)
        )

    if params.current_stage_section_name:
        stmt = stmt.where(_current_stage_section_name_exists(f"%{params.current_stage_section_name}%"))

    if params.dimensions:
        from app.stock.services import dimensions_match_clause

        dims_active, dims = parse_dimensions_filter(params.dimensions)
        if dims_active:
            stmt = stmt.where(
                dimensions_match_clause(_position_task_dimensions_expr(), dims)
            )

    if params.status:
        if params.status == "completed":
            stmt = stmt.where(_position_is_completed_condition())
        else:
            stmt = stmt.where(cast(PlanPosition.status, String).ilike(f"%{params.status}%"))

    if params.search:
        search_like = f"%{params.search}%"
        stmt = stmt.where(
            or_(
                PlanPosition.source_sku.ilike(search_like),
                product.sku.ilike(search_like),
                cast(PlanPosition.id, String).ilike(search_like),
                _operation_name_search_exists(search_like),
            )
        )

    return stmt


@dataclass(frozen=True)
class _ColumnValueSource:
    """Выражение колонки, правило подписи и её собственные фильтры списка."""

    expression: object
    render: Callable[[object], str | None]
    #: Параметры фильтра списка, которые снимаются для этой колонки: попапер не
    #: должен схлопываться к уже выбранному значению. Пусто — фильтра нет.
    own_filters: tuple[str, ...]
    skip_empty: bool = False


def _column_value_sources(product, route) -> dict[str, _ColumnValueSource]:
    """Таблица «колонка попапера → выражение SQL» для строк плана (#538).

    Значение обязано совпадать с тем, что печатает ``ColumnSpec.cellValue``
    (``features/execution/components/execution-table-columns.ts``), иначе
    выбранное в поповере значение не сузит таблицу. Набор полей и их
    собственные фильтры выводятся из этой таблицы, а не живут отдельными
    списками: забытое поле — ошибка конструирования, а не тихо схлопнутый
    попапер.
    """
    return {
        "plan_position_id": _ColumnValueSource(
            PlanPosition.id,
            column_values.text_value,
            ("plan_position_id",),
        ),
        # Пустой номер строки печатается пустым, как `source_row_number ?? ""`.
        "row": _ColumnValueSource(
            PlanPosition.source_row_number,
            column_values.empty_text_value,
            ("source_row_number",),
        ),
        "sku": _ColumnValueSource(
            PlanPosition.source_sku,
            column_values.text_value,
            ("product_sku", "source_sku"),
        ),
        # Пустое наименование в список не попадает (`skipEmptyValues`).
        "name": _ColumnValueSource(
            PlanPosition.source_name,
            column_values.text_value,
            ("source_name",),
            skip_empty=True,
        ),
        # `fmtQty` округляет до целых, поэтому и порядок, и подпись — числовые.
        "qty": _ColumnValueSource(
            func.round(PlanPosition.quantity),
            column_values.quantity_value,
            ("quantity",),
        ),
        "route": _ColumnValueSource(
            func.coalesce(_route_name_expr(route), "Не назначен"),
            column_values.text_value,
            ("route_name",),
        ),
        # То же правило, что у фильтра `status`: завершённая позиция — это
        # `completed`, иначе её собственный статус.
        "status": _ColumnValueSource(
            case(
                (_position_is_completed_condition(), "completed"),
                else_=cast(PlanPosition.status, String),
            ),
            column_values.text_value,
            ("status",),
        ),
        "stage": _ColumnValueSource(
            # Прочерк не попадает в список: фильтр `current_stage_section_name`
            # ищет название участка и «—» не понимает — выбранное значение
            # обещало бы фильтр, которого нет. Позиции без этапа остаются в
            # таблице, но отдельным значением поповера не становятся.
            _current_stage_section_name_expr(),
            column_values.text_value,
            ("current_stage_section_name",),
        ),
        "dimensions": _ColumnValueSource(
            _position_task_dimensions_expr(),
            column_values.json_value,
            ("dimensions",),
        ),
    }


#: Колонки, для которых сервер отдаёт справочник значений. Выводится из
#: таблицы выше: объявить колонку и не резолвить её нельзя.
PLANNING_COLUMN_VALUE_FIELDS = frozenset(
    _column_value_sources(Product, ProductionRoute)
)

#: Параметры фильтра списка, которые отбрасываются для своей колонки: список
#: не должен схлопываться к уже выбранному значению. Выводится из таблицы
#: выше; «Артикул» фильтруется двумя алиасами одного параметра.
_COLUMN_VALUE_FILTER_FIELDS: dict[str, tuple[str, ...]] = {
    column: source.own_filters
    for column, source in _column_value_sources(Product, ProductionRoute).items()
    if source.own_filters
}


async def get_production_planning_column_values(
    db: AsyncSession,
    *,
    column: str,
    params: PlanningRowsQueryParams,
) -> dict:
    """Справочник значений колонки «Контроля выполнения» под фильтрами списка."""
    sources = _column_value_sources(Product, ProductionRoute)
    if column not in PLANNING_COLUMN_VALUE_FIELDS:
        raise column_values.UnknownColumnValueField(
            f"колонка {column!r} не отдаёт справочник значений"
        )
    source = sources[column]
    cleaned = replace(
        params,
        **dict.fromkeys(_COLUMN_VALUE_FILTER_FIELDS[column]),
    )
    stmt = _apply_planning_rows_filters(
        _active_positions_stmt(),
        cleaned,
        product=Product,
        route=ProductionRoute,
    )
    return await column_values.get_column_values(
        db,
        stmt=stmt,
        value_expr=source.expression,
        limit=params.limit,
        render=source.render,
        skip_empty=source.skip_empty,
    )


def _apply_planning_rows_order(stmt, params: PlanningRowsQueryParams, *, product: Product | None = None, route: ProductionRoute | None = None):
    """ORDER BY строк плана: приоритеты слева направо, в конце tiebreaker по PK.

    Tiebreaker всегда возрастающий, хотя раньше повторял направление сортировки.
    Для уникального PK это тот же результат: направление последнего ключа
    влияет только на порядок среди строк с равными значениями ВСЕХ ключей, а
    равенства по id не бывает — порядок строк не меняется.
    """
    if product is None:
        product = Product
    if route is None:
        route = ProductionRoute

    columns = _sort_columns(product, route)
    # Дефолт — три ключа, а не один: группировка по планам это часть того,
    # что оператор видит при первом открытии страницы. Пользовательский
    # ?sort= всегда стартует с его первого поля, группировка там не нужна.
    is_default_sort = params.sort is None or not params.sort.strip()
    clauses = (
        list(_SORT_DEFAULT_CLAUSES)
        if is_default_sort
        else parse_sort(params.sort, default=_SORT_DEFAULT_CLAUSES[0])
    )
    if is_default_sort:
        # Ключ группировки по плану резолвится только для дефолтного порядка.
        resolvable = {**columns, _GROUPING_SORT_FIELD: PlanPosition.production_plan_id}
    else:
        resolvable = columns
    return apply_sort(
        stmt,
        clauses,
        resolvable,
        tiebreaker=PlanPosition.id,
        nulls_last=_ROWS_SORT_NULLS_LAST_FIELDS,
    )


async def _get_stage_with_operations(db: AsyncSession, stage_id: int) -> RouteStage | None:
    return (
        await db.execute(
            select(RouteStage)
            .options(selectinload(RouteStage.operations))
            .where(RouteStage.id == stage_id)
        )
    ).scalar_one_or_none()


def _resolve_stage_operation_code(stage: RouteStage) -> str | None:
    return stage.operations[0].operation_code if stage.operations else None


def _resolve_stage_operation_name(stage: RouteStage, operation_names_by_key: dict[tuple[int, str], str]) -> str:
    op_names = []
    for op in stage.operations:
        name = operation_names_by_key.get((stage.section_id, op.operation_code), op.operation_name) if op.operation_code else op.operation_name
        op_names.append(name)
    return " / ".join(op_names) if op_names else ""


def _to_float(value: Decimal | float | None) -> float:
    if value is None:
        return 0.0
    return float(value)




def _clamp_percent(numerator: float, denominator: float) -> float:
    if denominator <= 0:
        return 0.0
    value = (numerator / denominator) * 100.0
    return round(max(0.0, min(100.0, value)), 1)


def _summarize_task_status(statuses: list[str]) -> str:
    if not statuses:
        return "not_started"
    status_set = set(statuses)
    # Пропуск виден как пропуск: «почему этап закрыт без работы» — вопрос,
    # на который должен отвечать сам прогресс, а не прятать его под
    # «выполнен» (#207). Смешанный набор (часть выполнена, часть
    # пропущена) читается как выполненный: этап закрыт результатом.
    if status_set == {"skipped"}:
        return "skipped"
    if status_set <= {"completed", "skipped"}:
        return "completed"
    if "in_progress" in status_set:
        return "in_progress"
    if "ready" in status_set:
        return "ready"
    if "waiting_previous" in status_set:
        return "waiting_previous"
    if status_set == {"cancelled"}:
        return "cancelled"
    return statuses[0]


def _resolved_route_error(route_info: ResolvedRouteInfo) -> str | None:
    if route_info.error:
        return route_info.error
    if route_info.route_id is None:
        return "route_not_found"
    return None


def _event_at_iso(*, performed_at, accounted_at, created_at) -> str | None:
    event_at = performed_at or accounted_at or created_at
    return event_at.isoformat() if event_at else None


def _is_manual_route_pass(value: str | None) -> bool:
    return bool(value and value.startswith(MANUAL_ROUTE_PASS_PREFIX))


async def _resolve_effective_product_ids(
    db: AsyncSession,
    position: PlanPosition,
    *,
    cache: PairResolutionCache | None = None,
) -> list[int]:
    """Все продукты позиции (одиночная — один, парная — оба компонента).

    Владелец логики — :mod:`product_pair_resolver` (снапшот → пара → оба
    артикула; одиночная — ``position.product_id``).

    ``cache`` — кэш на один HTTP-запрос (#292): его создаёт вызывающий
    обработчик списка и передаёт в каждый вызов, иначе резолв пар идёт
    поштучно. Без кэша поведение прежнее.
    """
    from app.services import product_pair_resolver

    return await product_pair_resolver.resolve_effective_product_ids(
        db, position, cache=cache
    )


async def _fetch_paginated_positions(
    db: AsyncSession,
    params: PlanningRowsQueryParams,
) -> tuple[list[PlanPosition], int]:
    product_alias = Product
    route_alias = ProductionRoute

    base_stmt = _active_positions_stmt()
    filtered_stmt = _apply_planning_rows_filters(
        base_stmt,
        params,
        product=product_alias,
        route=route_alias,
    )

    count_stmt = select(func.count()).select_from(filtered_stmt.subquery())
    total = (await db.execute(count_stmt)).scalar() or 0

    ordered_stmt = _apply_planning_rows_order(
        filtered_stmt,
        params,
        product=product_alias,
        route=route_alias,
    )
    page_stmt = ordered_stmt.limit(params.limit).offset(params.offset)
    positions = (await db.execute(page_stmt)).scalars().all()
    return list(positions), total


async def _build_planning_rows_for_positions(db: AsyncSession, positions: list[PlanPosition]) -> list[dict]:
    if not positions:
        return []

    position_ids = [pos.id for pos in positions]
    # Три признака позиции — «есть строки плана», «все задания закрыты
    # результатом» и «финальный этап закрыт результатом» — считаются одним
    # агрегатом. Раньше это были три отдельных SELECT'а по тем же таблицам
    # (лишние два запроса на каждый тик). LEFT JOIN сохраняет позиции без
    # заданий: ``total_tasks = 0``, а сам факт строки в результате и есть
    # «есть строки плана» — группировка идёт по строкам плана.
    task_aggregates = (
        await db.execute(
            select(
                SectionPlanLine.plan_position_id,
                func.count(WorkTask.id).label("total_tasks"),
                func.sum(
                    case(
                        (WorkTask.status.in_(RESOLVED_WORK_TASK_STATUSES), 1),
                        else_=0,
                    )
                ).label("completed_tasks"),
                func.sum(
                    case(
                        (
                            and_(
                                RouteStage.is_final.is_(True),
                                WorkTask.status.in_(RESOLVED_WORK_TASK_STATUSES),
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("final_resolved_tasks"),
            )
            .select_from(SectionPlanLine)
            .outerjoin(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
            .outerjoin(RouteStage, RouteStage.id == SectionPlanLine.route_stage_id)
            .where(SectionPlanLine.plan_position_id.in_(position_ids))
            .group_by(SectionPlanLine.plan_position_id)
        )
    ).all()
    has_tasks_set = {row.plan_position_id for row in task_aggregates}
    completed_set = {
        row.plan_position_id
        for row in task_aggregates
        if row.total_tasks > 0 and row.completed_tasks == row.total_tasks
    }
    # Позиция выполнена и тогда, когда закрыт финальный этап, даже если
    # предыдущие задания ещё открыты (#207).
    completed_set |= {
        row.plan_position_id
        for row in task_aggregates
        if row.final_resolved_tasks > 0
    }

    # Fetch current stage info: first in_progress or ready task per position
    current_stage_rows = (
        await db.execute(
            select(
                SectionPlanLine.plan_position_id,
                RouteStage.section_id,
                RouteStage.sequence,
                Section.code.label("section_code"),
                Section.name.label("section_name"),
                WorkTask.status.label("task_status"),
                RouteStage.id.label("stage_id"),
            )
            .join(RouteStage, RouteStage.id == SectionPlanLine.route_stage_id)
            .join(Section, Section.id == RouteStage.section_id)
            .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
            .where(SectionPlanLine.plan_position_id.in_(position_ids))
            .where(WorkTask.status.in_([WorkTaskStatus.in_progress, WorkTaskStatus.ready]))
            .order_by(
                SectionPlanLine.plan_position_id,
                WorkTask.status.desc(),  # in_progress before ready
                RouteStage.sequence,
            )
        )
    ).all()

    # Fallback: get first task stage for positions without in_progress/ready
    positions_without_active = [pid for pid in position_ids if pid not in {r.plan_position_id for r in current_stage_rows}]
    fallback_rows = []
    if positions_without_active:
        fallback_rows = (
            await db.execute(
                select(
                    SectionPlanLine.plan_position_id,
                    RouteStage.section_id,
                    RouteStage.sequence,
                    Section.code.label("section_code"),
                    Section.name.label("section_name"),
                    WorkTask.status.label("task_status"),
                    RouteStage.id.label("stage_id"),
                )
                .join(RouteStage, RouteStage.id == SectionPlanLine.route_stage_id)
                .join(Section, Section.id == RouteStage.section_id)
                .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
                .where(SectionPlanLine.plan_position_id.in_(positions_without_active))
                .order_by(
                    SectionPlanLine.plan_position_id,
                    RouteStage.sequence,
                )
            )
        ).all()

    # Load operation names by section/code to resolve operation names
    all_section_ids = {r.section_id for r in current_stage_rows} | {r.section_id for r in fallback_rows}
    operation_names_by_key = {}
    if all_section_ids:
        operation_names_by_key = {
            (op.section_id, op.operation_code): op.operation_name
            for op in (
                await db.execute(
                    select(SectionOperation).where(SectionOperation.section_id.in_(all_section_ids))
                )
            ).scalars().all()
        }

    # Загружаем все необходимые RouteStage с их operations одним запросом
    stage_ids = {r.stage_id for r in current_stage_rows}
    if fallback_rows:
        stage_ids |= {r.stage_id for r in fallback_rows}
    
    stages_by_id = {}
    if stage_ids:
        stages_list = (
            await db.execute(
                select(RouteStage)
                .options(selectinload(RouteStage.operations))
                .where(RouteStage.id.in_(stage_ids))
            )
        ).scalars().all()
        stages_by_id = {stage.id: stage for stage in stages_list}

    current_stage_by_position: dict[int, dict] = {}
    
    def process_row(row):
        stage = stages_by_id.get(row.stage_id)
        op_name = _resolve_stage_operation_name(stage, operation_names_by_key) if stage else ""
        op_code = _resolve_stage_operation_code(stage) if stage else None
        return {
            "current_stage_section_id": row.section_id,
            "current_stage_sequence": row.sequence,
            "current_stage_operation_name": op_name,
            "current_stage_operation_code": op_code,
            "current_stage_section_code": row.section_code,
            "current_stage_section_name": row.section_name,
            "current_stage_task_status": row.task_status.value if hasattr(row.task_status, "value") else str(row.task_status),
        }

    for row in current_stage_rows:
        if row.plan_position_id not in current_stage_by_position:
            current_stage_by_position[row.plan_position_id] = process_row(row)

    fallback_rows_by_position: dict[int, list] = {}
    for row in fallback_rows:
        fallback_rows_by_position.setdefault(row.plan_position_id, []).append(row)

    for position_id, rows in fallback_rows_by_position.items():
        if position_id in current_stage_by_position:
            continue
        chosen_row = None
        for row in rows:
            status_value = row.task_status.value if hasattr(row.task_status, "value") else str(row.task_status)
            # Пропущенный этап — закрытый, а не текущий: иначе после пропуска
            # «Пресс»/«Дробеструй» выдавались бы за текущий участок (#207).
            if status_value not in CLOSED_STATUS_VALUES:
                chosen_row = row
                break
        if chosen_row is None and rows:
            chosen_row = rows[-1]
        if chosen_row is not None:
            current_stage_by_position[position_id] = process_row(chosen_row)


    route_steps_cache: dict[int, list[dict]] = {}
    route_remainder_steps_cache: dict[int, list[dict]] = {}
    route_info_by_position = await resolve_position_routes_batch(db, positions)

    # Этапы маршрутов — для всех уникальных route_id ОДНИМ запросом по
    # колонкам. Раньше здесь грузились ORM-объекты RouteStage/Section внутри
    # цикла, а у Section три связи с lazy="selectin" (users, operations,
    # spg_links) — каждая загрузка секции стоила ещё трёх запросов. На 91
    # позиции с 33 маршрутами это давало ~165 запросов вместо двух (#297).
    unique_route_ids = {
        info.route_id for info in route_info_by_position.values()
        if info.route_id is not None
    }
    if unique_route_ids:
        stage_rows = (
            await db.execute(
                select(
                    RouteStage.route_id,
                    RouteStage.id,
                    RouteStage.sequence,
                    RouteStage.section_id,
                    Section.icon,
                    Section.icon_color,
                )
                .join(Section, RouteStage.section_id == Section.id)
                .where(RouteStage.route_id.in_(unique_route_ids))
                .where(Section.is_active == True)
                .order_by(RouteStage.route_id, RouteStage.sequence)
            )
        ).all()
        ops_by_stage: dict[int, set[str]] = {}
        stage_ids = {row.id for row in stage_rows}
        if stage_ids:
            for op in (
                await db.execute(
                    select(RouteOperation.route_stage_id, RouteOperation.operation_code)
                    .where(RouteOperation.route_stage_id.in_(stage_ids))
                )
            ).all():
                ops_by_stage.setdefault(op.route_stage_id, set()).add(op.operation_code)
        steps_by_route: dict[int, list[dict]] = {}
        remainders_by_route: dict[int, list[dict]] = {}
        for row in stage_rows:
            steps_by_route.setdefault(row.route_id, []).append({
                "section_id": row.section_id,
                "section_icon": row.icon,
                "section_icon_color": row.icon_color,
                "sequence": row.sequence,
            })
            remainders_by_route.setdefault(row.route_id, []).append({
                "sequence": row.sequence,
                "section_id": row.section_id,
                "operation_codes": ops_by_stage.get(row.id, set()),
            })
        route_steps_cache.update(steps_by_route)
        route_remainder_steps_cache.update(remainders_by_route)

    # Индикатор остатка считает по эффективным продуктам позиции (одиночная —
    # один, парная — оба компонента). Резолв идёт поштучно, но кэш пар
    # (#292) общий на запрос: без него каждая парная позиция без снапшота
    # ходит в resolve_pair_by_component_skus с SELECT * заново.
    pair_cache = PairResolutionCache()
    position_effective_product_ids: dict[int, list[int]] = {
        pos.id: await _resolve_effective_product_ids(db, pos, cache=pair_cache)
        for pos in positions
    }
    position_stock_figures: dict[int, PositionStockFigures] = {}

    # Индикатор (#207): позиция не вычитает сама себя, но чужие позиции
    # того же артикула учитываются. Позиции без маршрута получают три
    # None: данных о наличии нет, и это не то же, что ноль.
    indicator_targets: list[tuple[int, list[int], float]] = []
    for pos in positions:
        route_info = route_info_by_position[pos.id]
        remainder_steps = (
            route_remainder_steps_cache.get(route_info.route_id)
            if route_info.route_id is not None
            else None
        )
        if not remainder_steps:
            position_stock_figures[pos.id] = PositionStockFigures(None, None, None)
            continue
        indicator_targets.append(
            (
                pos.id,
                position_effective_product_ids.get(pos.id) or [],
                _to_float(pos.quantity),
            )
        )
    from app.services.position_remainders import compute_position_stock_figures

    position_stock_figures.update(
        await compute_position_stock_figures(db, indicator_targets)
    )

    # N на подвес — тем же батч-резолвером, что и страница плана (#127):
    # число подвесов на «Контроле выполнения» совпадает с планом.
    hanger_values = await resolve_positions_hanger(
        db,
        positions,
        route_ids_by_position={
            pos.id: route_info_by_position[pos.id].route_id for pos in positions
        },
    )

    result: list[dict] = []
    for pos in positions:
        route_info = route_info_by_position[pos.id]
        task_dims = position_dimensions_for_task(pos)
        hanger_value = hanger_values[pos.id]
        source_payload = pos.source_payload or {}
        original_quantity = source_payload.get("original_quantity")
        if original_quantity is not None and not isinstance(original_quantity, str):
            original_quantity = str(original_quantity)

        has_tasks = pos.id in has_tasks_set
        is_completed = pos.id in completed_set
        raw_stage_info = current_stage_by_position.get(pos.id, {})

        route_steps = route_steps_cache.get(route_info.route_id) if route_info.route_id is not None else None
        figures = position_stock_figures.get(
            pos.id, PositionStockFigures(None, None, None)
        )
        route_id, route_name = effective_route_fields(pos, route_info)
        result.append(
            {
                "plan_position_id": pos.id,
                "production_plan_id": pos.production_plan_id,
                "source_row_number": pos.source_row_number,
                "source_sku": pos.source_sku,
                "source_name": pos.source_name,
                "quantity": _to_float(pos.quantity),
                # Сырьё позиции (штуки входа): до пилы материал считается
                # заготовками сырьевой длины, длины даёт только трансформация.
                "input_quantity": _to_float(pos.input_quantity) if pos.input_quantity is not None else None,
                "dimensions": task_dims,
                "dimensions_label": format_dimensions(task_dims),
                # Единая строка раскроя: «2,75 → 0,9×50 + 1,35×100 + 1,8×50».
                "cut_layout": format_cut_layout(pos.input_dimensions, pos.outputs),
                # Количество из Excel (до округления до подвесов) — фронт
                # показывает «план − итог» и подсвечивает округление.
                "original_quantity": original_quantity,
                # N на подвес (#127) — тем же резолвером, что и страница плана.
                "quantity_per_hanger": hanger_value.quantity_per_hanger,
                "position_status": pos.status.value if hasattr(pos.status, "value") else str(pos.status),
                "validation_status": pos.validation_status.value
                if hasattr(pos.validation_status, "value")
                else str(pos.validation_status),
                "route_id": route_id,
                "route_name": route_name,
                "route_source": route_info.source,
                "route_origin": route_info.route_origin,
                "route_match_quality": route_info.route_match_quality,
                "route_match_reason": route_info.route_match_reason,
                "route_assigned_at": route_info.route_assigned_at.isoformat() if route_info.route_assigned_at else None,
                "route_manual_confirmed_at": (
                    route_info.route_manual_confirmed_at.isoformat() if route_info.route_manual_confirmed_at else None
                ),
                "route_error": _resolved_route_error(route_info),
                "is_released": bool(has_tasks or pos.status == PlanPositionStatus.released),
                "has_tasks": has_tasks,
                "is_completed": is_completed,
                "current_stage_section_id": raw_stage_info.get("current_stage_section_id"),
                "current_stage_sequence": raw_stage_info.get("current_stage_sequence"),
                "current_stage_operation": raw_stage_info.get("current_stage_operation_name"),
                "current_stage_section_code": raw_stage_info.get("current_stage_section_code"),
                "current_stage_section_name": raw_stage_info.get("current_stage_section_name"),
                "current_stage_task_status": raw_stage_info.get("current_stage_task_status"),
                "route_steps": route_steps,
                # Индикатор остатка: три числа с тремя именами (#207).
                # «Свободно на складах» — свойство склада, «Доступно для
                # позиции» — минус чужие открытые позиции, «Дефицит» — до
                # планового количества позиции.
                **figures.as_fields(),
            }
        )

    return result


async def list_production_planning_rows(
    db: AsyncSession,
    *,
    params: PlanningRowsQueryParams | None = None,
) -> dict:
    query_params = params or PlanningRowsQueryParams()
    positions, total = await _fetch_paginated_positions(db, query_params)
    rows = await _build_planning_rows_for_positions(db, positions)
    return {
        "rows": rows,
        "total": total,
        "limit": query_params.limit,
        "offset": query_params.offset,
    }


async def _load_position_status_history(db: AsyncSession, position_id: int) -> list[dict]:
    """История смен статуса позиции: legacy-таблица + аудит-логи с changes.status."""
    entries: list[dict] = []
    seen: set[tuple[str, str, str]] = set()

    legacy_rows = (
        await db.execute(
            select(PositionStatusHistory)
            .where(PositionStatusHistory.plan_position_id == position_id)
            .order_by(PositionStatusHistory.changed_at.asc())
        )
    ).scalars().all()

    for row in legacy_rows:
        changed_at = row.changed_at.isoformat() if row.changed_at else ""
        key = (row.from_status, row.to_status, changed_at)
        if key in seen:
            continue
        seen.add(key)
        entries.append(
            {
                "id": row.id,
                "from_status": row.from_status,
                "to_status": row.to_status,
                "changed_by": row.changed_by,
                "changed_at": changed_at,
                "reason": row.reason,
            }
        )

    audit_logs = (
        await db.execute(
            select(AuditLog)
            .where(
                AuditLog.entity_type == AuditEntityType.PLAN_POSITION.value,
                AuditLog.entity_id == position_id,
            )
            .order_by(AuditLog.created_at.asc())
        )
    ).scalars().all()

    for log in audit_logs:
        changes = log.changes or {}
        before = changes.get("before") or {}
        after = changes.get("after") or {}
        from_status = before.get("status")
        to_status = after.get("status")
        if not from_status or not to_status:
            continue
        changed_at = log.created_at.isoformat() if log.created_at else ""
        key = (str(from_status), str(to_status), changed_at)
        if key in seen:
            continue
        seen.add(key)
        entries.append(
            {
                "id": log.id,
                "from_status": str(from_status),
                "to_status": str(to_status),
                "changed_by": log.user_id,
                "changed_at": changed_at,
                "reason": log.comment or log.message,
            }
        )

    entries.sort(key=lambda item: item.get("changed_at") or "")
    return entries


async def get_production_planning_row_detail(db: AsyncSession, position_id: int) -> dict | None:
    pos = await db.get(PlanPosition, position_id)
    if pos is None or pos.deleted_at is not None:
        return None

    route_info = await resolve_position_route(db, pos)

    has_tasks = bool(
        await db.scalar(select(func.count(SectionPlanLine.id)).where(SectionPlanLine.plan_position_id == pos.id))
    )

    steps_data: list[dict] = []
    route_snapshot: dict | None = None

    if route_info.route_id is not None:
        stages = (
            await db.execute(
                select(RouteStage, Section)
                .options(selectinload(RouteStage.operations))
                .join(Section, RouteStage.section_id == Section.id)
                .where(RouteStage.route_id == route_info.route_id)
                .order_by(RouteStage.sequence)
            )
        ).all()
        section_ids = {section.id for _stage, section in stages}
        section_name_by_id = {section.id: section.name for _stage, section in stages}
        operation_names_by_key = {
            (operation.section_id, operation.operation_code): operation.operation_name
            for operation in (
                await db.execute(
                    select(SectionOperation).where(SectionOperation.section_id.in_(section_ids))
                )
            ).scalars().all()
        }

        planned_by_stage = {
            row.route_stage_id: _to_float(row.planned_quantity)
            for row in (
                await db.execute(
                    select(
                        SectionPlanLine.route_stage_id.label("route_stage_id"),
                        func.coalesce(func.sum(SectionPlanLine.planned_quantity), 0).label("planned_quantity"),
                    )
                    .where(SectionPlanLine.plan_position_id == pos.id)
                    .group_by(SectionPlanLine.route_stage_id)
                )
            ).all()
        }

        # Этап 4: cached_* колонки удалены, агрегация из StockTransaction
        from app.stock.models import Reason, StockTransaction

        # Get all task_ids for this position
        task_in_pos = (await db.execute(
            # skip_reason нужен в выборке, а не подгружается отдельно: без
            # него карточка позиции падала бы на пропущенном этапе (#207).
            select(
                WorkTask.id,
                WorkTask.section_plan_line_id,
                WorkTask.status,
                WorkTask.skip_reason,
            )
            .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
            .where(SectionPlanLine.plan_position_id == pos.id)
        )).all()

        # Map task_id -> route_stage_id via SectionPlanLine
        spl_ids = [r.section_plan_line_id for r in task_in_pos]
        spl_rows = (await db.execute(
            select(SectionPlanLine.id, SectionPlanLine.route_stage_id)
            .where(SectionPlanLine.id.in_(spl_ids))
        )).all()
        spl_to_stage = {r.id: r.route_stage_id for r in spl_rows}

        # StockTransaction net sums GROUP BY task_id, reason. Компенсация
        # отката вычитается и для COMPLETE/SCRAP: иначе карточка показывала
        # удвоенный факт, а кэш задания — уже нетто.
        tx_rows = (await db.execute(
            select(
                StockTransaction.task_id,
                StockTransaction.reason,
                func.sum(net_quantity_expr()).label("qty"),
            )
            .where(StockTransaction.task_id.in_([r.id for r in task_in_pos]))
            .group_by(StockTransaction.task_id, StockTransaction.reason)
        )).all()

        # Net for transfer_send/receive with compensations — canonical net
        # ledger-выражение (ADR-0018).
        net_rows = (await db.execute(
            select(
                StockTransaction.task_id,
                StockTransaction.reason,
                func.sum(net_quantity_expr()).label("net"),
            )
            .where(
                StockTransaction.task_id.in_([r.id for r in task_in_pos]),
                StockTransaction.reason.in_([Reason.TRANSFER_SEND, Reason.TRANSFER_RECEIVE]),
            )
            .group_by(StockTransaction.task_id, StockTransaction.reason)
        )).all()

        tx_sums: dict[int, dict[str, Decimal]] = {}
        for tid, reason_val, qty in tx_rows:
            tx_sums.setdefault(tid, {})[reason_val] = qty or Decimal(0)

        net_sums: dict[int, dict[str, Decimal]] = {}
        for tid, reason_val, nq in net_rows:
            net_sums.setdefault(tid, {})[reason_val] = nq or Decimal(0)

        task_aggregates_by_stage: dict[int, dict[str, float]] = {}
        task_statuses_by_stage: dict[int, list[str]] = {}
        # Причина пропуска (#207): у этапа она одна — все его задания
        # пропущены с одной причиной, иначе это разные пропуски.
        skip_reason_by_stage: dict[int, str] = {}
        for t in task_in_pos:
            stage_id = spl_to_stage.get(t.section_plan_line_id)
            if stage_id is None:
                continue
            sums = tx_sums.get(t.id, {})
            nets = net_sums.get(t.id, {})
            completed = float(sums.get(Reason.COMPLETE.value, Decimal(0)))
            transferred = float(nets.get(Reason.TRANSFER_SEND.value, Decimal(0)))
            rejected = float(sums.get(Reason.SCRAP.value, Decimal(0)))
            stage_totals = task_aggregates_by_stage.setdefault(
                stage_id,
                {"completed_quantity": 0.0, "transferred_quantity": 0.0, "rejected_quantity": 0.0},
            )
            stage_totals["completed_quantity"] += completed
            stage_totals["transferred_quantity"] += transferred
            stage_totals["rejected_quantity"] += rejected
            task_statuses_by_stage.setdefault(stage_id, []).append(
                t.status.value if hasattr(t.status, "value") else str(t.status)
            )
            if t.status == WorkTaskStatus.skipped and t.skip_reason:
                skip_reason_by_stage.setdefault(stage_id, t.skip_reason)

        flow_by_stage: dict[int, dict] = {}
        task_ids_in_pos = [t.id for t in task_in_pos]
        task_id_to_spl = {t.id: t.section_plan_line_id for t in task_in_pos}
        tx_rows = (
            await db.execute(
                select(
                    StockTransaction,
                    net_quantity_expr().label("net_qty"),
                )
                .where(StockTransaction.task_id.in_(task_ids_in_pos))
                .order_by(StockTransaction.created_at, StockTransaction.id)
            )
        ).all()

        for tx, net_qty in tx_rows:
            # Get stage_id from the task's section_plan_line_id
            spl_id = task_id_to_spl.get(tx.task_id)
            if spl_id is None:
                continue
            stage_id = spl_to_stage.get(spl_id)
            if stage_id is None:
                continue

            reason_val = tx.reason.value if hasattr(tx.reason, "value") else str(tx.reason)
            # Нетто-количество строки из ledger-примитива: компенсация снимает
            # факт исходной проводки, а не добавляет новый.
            quantity = _to_float(net_qty)
            event_sort_dt = tx.created_at
            event_at_iso = tx.created_at.isoformat() if tx.created_at else None

            entry = flow_by_stage.setdefault(
                stage_id,
                {
                    "issued_qty": 0.0,
                    "issued_last_at": None,
                    "issued_last_dt": None,
                    "accounted_good_qty": 0.0,
                    "accounted_reject_qty": 0.0,
                    "accounted_total_qty": 0.0,
                    "accounted_last_at": None,
                    "accounted_last_dt": None,
                    "sent_qty": 0.0,
                    "sent_last_at": None,
                    "sent_last_dt": None,
                    "accepted_by_next_qty": 0.0,
                    "accepted_by_next_last_at": None,
                    "accepted_by_next_last_dt": None,
                    "flow_events": [],
                },
            )

            if reason_val == Reason.TRANSFER_RECEIVE.value:
                entry["issued_qty"] += quantity
                if entry["issued_last_dt"] is None or (event_sort_dt and event_sort_dt >= entry["issued_last_dt"]):
                    entry["issued_last_dt"] = event_sort_dt
                    entry["issued_last_at"] = event_at_iso
                entry["flow_events"].append(
                    {
                        "step": "receive",
                        "label": "Принято (выдано в работу)",
                        "quantity": round(quantity, 3),
                        "event_at": event_at_iso,
                        "task_id": tx.task_id,
                        "transfer_id": tx.transfer_id,
                        "manual_route_pass": False,
                        "_sort_dt": event_sort_dt,
                        "_sort_id": tx.id,
                    }
                )
            elif reason_val == Reason.COMPLETE.value:
                entry["accounted_good_qty"] += quantity
                entry["accounted_total_qty"] += quantity
                if entry["accounted_last_dt"] is None or (event_sort_dt and event_sort_dt >= entry["accounted_last_dt"]):
                    entry["accounted_last_dt"] = event_sort_dt
                    entry["accounted_last_at"] = event_at_iso
                entry["flow_events"].append(
                    {
                        "step": "account",
                        "label": "Учтено (годное)",
                        "quantity": round(quantity, 3),
                        "event_at": event_at_iso,
                        "task_id": tx.task_id,
                        "transfer_id": tx.transfer_id,
                        "manual_route_pass": False,
                        "_sort_dt": event_sort_dt,
                        "_sort_id": tx.id,
                    }
                )
            elif reason_val == Reason.SCRAP.value:
                entry["accounted_reject_qty"] += quantity
                entry["accounted_total_qty"] += quantity
                if entry["accounted_last_dt"] is None or (event_sort_dt and event_sort_dt >= entry["accounted_last_dt"]):
                    entry["accounted_last_dt"] = event_sort_dt
                    entry["accounted_last_at"] = event_at_iso
                entry["flow_events"].append(
                    {
                        "step": "account",
                        "label": "Учтено (брак)",
                        "quantity": round(quantity, 3),
                        "event_at": event_at_iso,
                        "task_id": tx.task_id,
                        "transfer_id": tx.transfer_id,
                        "manual_route_pass": False,
                        "_sort_dt": event_sort_dt,
                        "_sort_id": tx.id,
                    }
                )
            elif reason_val == Reason.TRANSFER_SEND.value:
                entry["sent_qty"] += quantity
                if entry["sent_last_dt"] is None or (event_sort_dt and event_sort_dt >= entry["sent_last_dt"]):
                    entry["sent_last_dt"] = event_sort_dt
                    entry["sent_last_at"] = event_at_iso
                entry["flow_events"].append(
                    {
                        "step": "transfer",
                        "label": "Передача на след. этап",
                        "quantity": round(quantity, 3),
                        "event_at": event_at_iso,
                        "task_id": tx.task_id,
                        "transfer_id": tx.transfer_id,
                        "from_section_name": section_name_by_id.get(tx.from_location_id),
                        "to_section_name": section_name_by_id.get(tx.to_location_id),
                        "manual_route_pass": False,
                        "_sort_dt": event_sort_dt,
                        "_sort_id": tx.id,
                    }
                )

        transfer_accept_rows = (
            await db.execute(
                select(
                    SectionPlanLine.route_stage_id.label("route_stage_id"),
                    Transfer.id.label("transfer_id"),
                    Transfer.from_task_id.label("from_task_id"),
                    Transfer.from_section_id.label("from_section_id"),
                    Transfer.to_section_id.label("to_section_id"),
                    Transfer.accepted_quantity.label("accepted_quantity"),
                    Transfer.idempotency_key.label("idempotency_key"),
                    Transfer.accepted_at.label("accepted_at"),
                    Transfer.created_at.label("created_at"),
                )
                .join(WorkTask, WorkTask.id == Transfer.from_task_id)
                .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
                .where(SectionPlanLine.plan_position_id == pos.id)
                .order_by(Transfer.created_at, Transfer.id)
            )
        ).all()

        for row in transfer_accept_rows:
            stage_id = row.route_stage_id
            accepted_qty = _to_float(row.accepted_quantity)
            if accepted_qty <= 0:
                continue
            is_manual_route_pass = _is_manual_route_pass(row.idempotency_key)
            event_at = row.accepted_at or row.created_at
            event_at_iso = event_at.isoformat() if event_at else None
            entry = flow_by_stage.setdefault(
                stage_id,
                {
                    "issued_qty": 0.0,
                    "issued_last_at": None,
                    "issued_last_dt": None,
                    "accounted_good_qty": 0.0,
                    "accounted_reject_qty": 0.0,
                    "accounted_total_qty": 0.0,
                    "accounted_last_at": None,
                    "accounted_last_dt": None,
                    "sent_qty": 0.0,
                    "sent_last_at": None,
                    "sent_last_dt": None,
                    "accepted_by_next_qty": 0.0,
                    "accepted_by_next_last_at": None,
                    "accepted_by_next_last_dt": None,
                    "flow_events": [],
                },
            )
            entry["accepted_by_next_qty"] += accepted_qty
            if entry["accepted_by_next_last_dt"] is None or (event_at and event_at >= entry["accepted_by_next_last_dt"]):
                entry["accepted_by_next_last_dt"] = event_at
                entry["accepted_by_next_last_at"] = event_at_iso

            existing_transfer_event = next(
                (
                    event
                    for event in entry["flow_events"]
                    if event.get("step") == "transfer" and event.get("transfer_id") == row.transfer_id
                ),
                None,
            )
            transfer_from_name = section_name_by_id.get(row.from_section_id)
            transfer_to_name = section_name_by_id.get(row.to_section_id)
            if existing_transfer_event is not None:
                if is_manual_route_pass:
                    existing_transfer_event["label"] = "Ручной пропуск: передача на след. этап"
                    existing_transfer_event["manual_route_pass"] = True
                if not existing_transfer_event.get("from_section_name"):
                    existing_transfer_event["from_section_name"] = transfer_from_name
                if not existing_transfer_event.get("to_section_name"):
                    existing_transfer_event["to_section_name"] = transfer_to_name
                continue

            entry["flow_events"].append(
                {
                    "step": "transfer",
                    "label": "Ручной пропуск: передача на след. этап" if is_manual_route_pass else "Передача на след. этап",
                    "quantity": round(accepted_qty, 3),
                    "event_at": event_at_iso,
                    "task_id": row.from_task_id,
                    "transfer_id": row.transfer_id,
                    "from_section_name": transfer_from_name,
                    "to_section_name": transfer_to_name,
                    "manual_route_pass": is_manual_route_pass,
                    "_sort_dt": event_at or row.created_at,
                    "_sort_id": row.transfer_id,
                }
            )

        # Build route_snapshot steps
        snapshot_steps = []
        for stage, section in stages:
            op_code = _resolve_stage_operation_code(stage)
            op_name = _resolve_stage_operation_name(stage, operation_names_by_key)
            snapshot_steps.append({
                "route_stage_id": stage.id,
                "sequence": stage.sequence,
                "section_id": section.id,
                "section_code": section.code,
                "section_name": section.name,
                "section_type": section.type,
                "section_icon": section.icon,
                "section_icon_color": section.icon_color,
                "operation_code": op_code,
                "operation_name": op_name,
            })

        route_snapshot = {
            "route_id": route_info.route_id,
            "route_name": route_info.route_name,
            "route_source": route_info.source,
            "route_origin": route_info.route_origin,
            "route_match_quality": route_info.route_match_quality,
            "route_match_reason": route_info.route_match_reason,
            "route_assigned_at": route_info.route_assigned_at.isoformat() if route_info.route_assigned_at else None,
            "route_manual_confirmed_at": (
                route_info.route_manual_confirmed_at.isoformat() if route_info.route_manual_confirmed_at else None
            ),
            "steps": snapshot_steps,
        }

        for stage, section in stages:
            fallback_planned = _to_float(pos.quantity) if not has_tasks else 0.0
            planned_quantity = planned_by_stage.get(stage.id, fallback_planned)
            completed_quantity = task_aggregates_by_stage.get(stage.id, {}).get("completed_quantity", 0.0)
            transferred_quantity = task_aggregates_by_stage.get(stage.id, {}).get("transferred_quantity", 0.0)
            rejected_quantity = task_aggregates_by_stage.get(stage.id, {}).get("rejected_quantity", 0.0)
            task_status = _summarize_task_status(task_statuses_by_stage.get(stage.id, []))
            
            flow = flow_by_stage.get(stage.id, {})
            flow_events = list(flow.get("flow_events", []))
            flow_events.sort(
                key=lambda item: (
                    item.get("_sort_dt") is None,
                    item.get("_sort_dt"),
                    item.get("_sort_id") or 0,
                )
            )

            op_code = _resolve_stage_operation_code(stage)
            op_name = _resolve_stage_operation_name(stage, operation_names_by_key)

            steps_data.append(
                {
                    "route_stage_id": stage.id,
                    "section_id": section.id,
                    "section_code": section.code,
                    "section_name": section.name,
                    "section_type": section.type,
                    "section_icon": section.icon,
                    "section_icon_color": section.icon_color,
                    "sequence": stage.sequence,
                    "operation_code": op_code,
                    "operation_name": op_name,
                    "planned_quantity": round(planned_quantity, 3),
                    "completed_quantity": round(completed_quantity, 3),
                    "transferred_quantity": round(transferred_quantity, 3),
                    "rejected_quantity": round(rejected_quantity, 3),
                    "execution_percent": _clamp_percent(completed_quantity, planned_quantity),
                    "transfer_percent": _clamp_percent(transferred_quantity, planned_quantity),
                    "reject_percent": _clamp_percent(rejected_quantity, planned_quantity),
                    "task_status": task_status,
                    "skip_reason": skip_reason_by_stage.get(stage.id),
                    "not_started": not has_tasks,
                    "issued_qty": round(_to_float(flow.get("issued_qty")), 3),
                    "issued_last_at": flow.get("issued_last_at"),
                    "accounted_good_qty": round(_to_float(flow.get("accounted_good_qty")), 3),
                    "accounted_reject_qty": round(_to_float(flow.get("accounted_reject_qty")), 3),
                    "accounted_total_qty": round(_to_float(flow.get("accounted_total_qty")), 3),
                    "accounted_last_at": flow.get("accounted_last_at"),
                    "sent_qty": round(_to_float(flow.get("sent_qty")), 3),
                    "sent_last_at": flow.get("sent_last_at"),
                    "accepted_by_next_qty": round(_to_float(flow.get("accepted_by_next_qty")), 3),
                    "accepted_by_next_last_at": flow.get("accepted_by_next_last_at"),
                    "flow_events": [
                        {
                            "step": event["step"],
                            "label": event["label"],
                            "quantity": event["quantity"],
                            "event_at": event["event_at"],
                            "task_id": event["task_id"],
                            "transfer_id": event["transfer_id"],
                            "from_section_name": event.get("from_section_name"),
                            "to_section_name": event.get("to_section_name"),
                            "manual_route_pass": bool(event.get("manual_route_pass")),
                        }
                        for event in flow_events
                    ],
                }
            )

    # Determine current active stage
    current_stage_info: dict | None = None
    if has_tasks:
        # First try to find in_progress or ready tasks
        current_stage_row = (
            await db.execute(
                select(
                    RouteStage.section_id,
                    RouteStage.sequence,
                    Section.code.label("section_code"),
                    Section.name.label("section_name"),
                    WorkTask.status.label("task_status"),
                    RouteStage.id.label("stage_id"),
                )
                .join(SectionPlanLine, SectionPlanLine.route_stage_id == RouteStage.id)
                .join(Section, Section.id == RouteStage.section_id)
                .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
                .where(SectionPlanLine.plan_position_id == pos.id)
                .where(WorkTask.status.in_([WorkTaskStatus.in_progress, WorkTaskStatus.ready]))
                .order_by(
                    WorkTask.status.desc(),
                    RouteStage.sequence,
                )
                .limit(1)
            )
        ).first()

        # Fallback: if no in_progress/ready, pick first non-terminal stage; else last stage.
        if not current_stage_row:
            fallback_stage_rows = (
                await db.execute(
                    select(
                        RouteStage.section_id,
                        RouteStage.sequence,
                        Section.code.label("section_code"),
                        Section.name.label("section_name"),
                        WorkTask.status.label("task_status"),
                        RouteStage.id.label("stage_id"),
                    )
                    .join(SectionPlanLine, SectionPlanLine.route_stage_id == RouteStage.id)
                    .join(Section, Section.id == RouteStage.section_id)
                    .join(WorkTask, WorkTask.section_plan_line_id == SectionPlanLine.id)
                    .where(SectionPlanLine.plan_position_id == pos.id)
                    .order_by(RouteStage.sequence)
                )
            ).all()
            for row in fallback_stage_rows:
                status_value = row.task_status.value if hasattr(row.task_status, "value") else str(row.task_status)
                # Пропущенный этап — закрытый, а не текущий: иначе после пропуска
                # «Пресс»/«Дробеструй» выдавались бы за текущий участок (#207).
                if status_value not in CLOSED_STATUS_VALUES:
                    current_stage_row = row
                    break
            if not current_stage_row and fallback_stage_rows:
                current_stage_row = fallback_stage_rows[-1]

        if current_stage_row:
            stage = await _get_stage_with_operations(db, current_stage_row.stage_id)
            resolved_op_name = _resolve_stage_operation_name(stage, operation_names_by_key) if stage else ""
            current_stage_info = {
                "current_stage_section_id": current_stage_row.section_id,
                "current_stage_sequence": current_stage_row.sequence,
                "current_stage_operation": resolved_op_name,
                "current_stage_section_code": current_stage_row.section_code,
                "current_stage_section_name": current_stage_row.section_name,
                "current_stage_task_status": (
                    current_stage_row.task_status.value
                    if hasattr(current_stage_row.task_status, "value")
                    else str(current_stage_row.task_status)
                ),
            }

    # Индикатор остатка по тем же правилам, что и в списке (#207): три
    # числа с тремя именами, позиция не вычитает сама себя, брак не
    # источник, «нет данных» отличается от нуля.
    stock_figures = PositionStockFigures(None, None, None)
    if route_info.route_id is not None and stages:
        from app.services.position_remainders import compute_position_stock_figures

        effective_product_ids = await _resolve_effective_product_ids(db, pos)
        stock_figures = (
            await compute_position_stock_figures(
                db, [(pos.id, effective_product_ids, _to_float(pos.quantity))]
            )
        )[pos.id]

    route_id, route_name = effective_route_fields(pos, route_info)

    return {
        "plan_position_id": pos.id,
        "production_plan_id": pos.production_plan_id,
        "source_row_number": pos.source_row_number,
        "source_sku": pos.source_sku,
        "source_name": pos.source_name,
        "quantity": _to_float(pos.quantity),
        "position_status": pos.status.value if hasattr(pos.status, "value") else str(pos.status),
        "validation_status": pos.validation_status.value if hasattr(pos.validation_status, "value") else str(pos.validation_status),
        "route_id": route_id,
        "route_name": route_name,
        "route_source": route_info.source,
        "route_origin": route_info.route_origin,
        "route_match_quality": route_info.route_match_quality,
        "route_match_reason": route_info.route_match_reason,
        "route_assigned_at": route_info.route_assigned_at.isoformat() if route_info.route_assigned_at else None,
        "route_manual_confirmed_at": (
            route_info.route_manual_confirmed_at.isoformat() if route_info.route_manual_confirmed_at else None
        ),
        "route_error": _resolved_route_error(route_info),
        "is_released": bool(has_tasks or pos.status == PlanPositionStatus.released),
        "has_tasks": has_tasks,
        "not_started": not has_tasks,
        # Подвес — оснастка анодирования (ADR-0085): вне такого маршрута нормы
        # нет. Маршрут не назначен — неизвестно (None), а не «нет».
        "route_has_anodizing": (
            None
            if route_info.route_id is None
            else any(
                is_anodizing_section_code(step.get("section_code"))
                for step in steps_data
            )
        ),
        "route_snapshot": route_snapshot,
        "stages": steps_data,
        "current_stage_section_id": current_stage_info.get("current_stage_section_id") if current_stage_info else None,
        "current_stage_sequence": current_stage_info.get("current_stage_sequence") if current_stage_info else None,
        "current_stage_operation": current_stage_info.get("current_stage_operation") if current_stage_info else None,
        "current_stage_section_code": current_stage_info.get("current_stage_section_code") if current_stage_info else None,
        "current_stage_section_name": current_stage_info.get("current_stage_section_name") if current_stage_info else None,
        "current_stage_task_status": current_stage_info.get("current_stage_task_status") if current_stage_info else None,
        **stock_figures.as_fields(),
        "raw_excel_row": (pos.source_payload or {}).get("raw_excel_row"),
        "payload": pos.source_payload,
        "status_history": await _load_position_status_history(db, pos.id),
    }
