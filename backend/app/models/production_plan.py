import enum
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

LENGTH_MODEL_VERSION_CURRENT = 2
LENGTH_MODEL_VERSION_LEGACY = 1

LEGACY_PLAN_READ_ONLY_ERROR = "legacy_plan_read_only"


def require_current_length_model(plan: "ProductionPlan | None") -> None:
    if plan is None:
        return
    if plan.length_model_version != LENGTH_MODEL_VERSION_CURRENT:
        raise ValueError(LEGACY_PLAN_READ_ONLY_ERROR)


class ProductionPlanStatus(str, enum.Enum):
    draft = "draft"
    validated = "validated"
    approved = "approved"
    partially_released = "partially_released"
    released = "released"
    cancelled = "cancelled"


class PlanSourceType(str, enum.Enum):
    manual = "manual"
    excel_import = "excel_import"
    api = "api"
    integration = "integration"


class PlanPositionStatus(str, enum.Enum):
    draft = "draft"
    invalid = "invalid"
    valid = "valid"
    approved = "approved"
    released = "released"
    cancelled = "cancelled"


class PlanPositionValidationStatus(str, enum.Enum):
    pending = "pending"
    valid = "valid"
    invalid = "invalid"
    # Валидация перекрыта человеком форс-аппрувом с причиной (ADR-0048).
    # Ошибки на позиции остаются, но гейт релиза это состояние пропускает.
    overridden = "overridden"


class PlanPositionRouteOrigin(str, enum.Enum):
    auto = "auto"
    manual_confirmed = "manual_confirmed"
    legacy = "legacy"


class PlanPositionRouteMatchQuality(str, enum.Enum):
    exact = "exact"
    corrected = "corrected"
    unknown = "unknown"


class PlanPositionRouteMatchReason(str, enum.Enum):
    wildcard_rule = "wildcard_rule"
    fallback_first_active = "fallback_first_active"
    selection_rules = "selection_rules"
    no_route_candidate = "no_route_candidate"
    route_rule_conflict = "route_rule_conflict"
    legacy = "legacy"


class PlanChangeSetStatus(str, enum.Enum):
    draft = "draft"
    applied = "applied"
    cancelled = "cancelled"


class PlanChangeAction(str, enum.Enum):
    create_position = "create_position"
    update_draft_position = "update_draft_position"
    mark_possible_duplicate = "mark_possible_duplicate"
    ignore_unchanged = "ignore_unchanged"
    cancel_draft_position = "cancel_draft_position"


class PlanChangeItemStatus(str, enum.Enum):
    pending = "pending"
    warning = "warning"
    invalid = "invalid"
    applied = "applied"


class ProductionPlan(Base):
    __tablename__ = "production_plans"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    plan_no: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[ProductionPlanStatus] = mapped_column(
        Enum(ProductionPlanStatus, name="production_plan_status"),
        nullable=False,
        server_default=text("'draft'"),
        default=ProductionPlanStatus.draft,
    )
    period_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    length_model_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("2"),
        default=LENGTH_MODEL_VERSION_CURRENT,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    #: Индекс по `deleted_at` создаёт миграция `070_production_plan_archive` —
    #: модели обязаны его объявлять, иначе autogenerate предлагает удалить
    #: (тикет #261).
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    deleted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    delete_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class PlanPosition(Base):
    __tablename__ = "plan_positions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    production_plan_id: Mapped[int] = mapped_column(ForeignKey("production_plans.id"), nullable=False)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), nullable=True)
    source_type: Mapped[PlanSourceType] = mapped_column(Enum(PlanSourceType, name="plan_source_type"), nullable=False)
    source_system: Mapped[str | None] = mapped_column(String(100), nullable=True)
    source_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    external_plan_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_row_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    import_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batches.id"), nullable=True)
    source_sku: Mapped[str] = mapped_column(String(255), nullable=False)
    output_sku: Mapped[str] = mapped_column(String(255), nullable=False, server_default=text("''"))
    source_name: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    quantity: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    # Операция из группы строк упаковочного плана (ADR-0003): один вход
    # (количество заготовок + габариты) и список выходов [{quantity, dimensions}].
    # Габариты — канонический JSONB ({"length_mm": 2700}) либо NULL (безразмерные).
    input_quantity: Mapped[Decimal | None] = mapped_column(Numeric(14, 3), nullable=True)
    input_dimensions: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    outputs: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list)
    source_payload: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    customer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    priority: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("100"), default=100)
    source_row_number: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    route_id: Mapped[int | None] = mapped_column(ForeignKey("production_routes.id"), nullable=True)
    route_profile_id: Mapped[int | None] = mapped_column(ForeignKey("route_rule_profiles.id"), nullable=True)
    has_pack_ops: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    route_origin: Mapped[PlanPositionRouteOrigin | None] = mapped_column(
        Enum(PlanPositionRouteOrigin, name="plan_position_route_origin"),
        nullable=True,
    )
    route_match_quality: Mapped[PlanPositionRouteMatchQuality | None] = mapped_column(
        Enum(PlanPositionRouteMatchQuality, name="plan_position_route_match_quality"),
        nullable=True,
    )
    route_match_reason: Mapped[PlanPositionRouteMatchReason | None] = mapped_column(
        Enum(PlanPositionRouteMatchReason, name="plan_position_route_match_reason"),
        nullable=True,
    )
    route_assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    route_manual_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Материализованный итог резолва «Маршрута» (#548): ячейка, справочник
    # значений, фильтр `route_name` и сортировка `route` читают ровно это.
    # `route_id` остаётся входом резолва (явное назначение / назначение
    # импорта) и не перетирается подобранным маршрутом.
    #
    # `route_resolved_at IS NULL` — строка ещё не материализована (бэкфилл
    # 092, прямой INSERT в тестах, демо-сид): читатели падают обратно на
    # сохранённое `route_id`, как до #548. «Маршрут не подобран» — это
    # заполненный `route_resolved_at` при пустых id и имени, иначе NULL нельзя
    # отличить от «ещё не считали» и старый route_id переживёт смену правил.
    route_resolved_id: Mapped[int | None] = mapped_column(
        ForeignKey("production_routes.id", ondelete="SET NULL"), nullable=True
    )
    route_resolved_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    route_resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[PlanPositionStatus] = mapped_column(Enum(PlanPositionStatus, name="plan_position_status"), nullable=False)
    validation_status: Mapped[PlanPositionValidationStatus] = mapped_column(
        Enum(PlanPositionValidationStatus, name="plan_position_validation_status"),
        nullable=False,
    )
    validation_errors: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list)
    # Предупреждения импорта (#328): пишутся с элемента change-set при
    # применении, а не пересчитываются валидацией (ADR-0066). На
    # `validation_status` не влияют — предупреждение остаётся предупреждением.
    validation_warnings: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list)
    approved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    delete_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_plan_positions_import_row", "import_batch_id", "source_row_number", unique=True),
        Index("ix_plan_positions_import_hash", "import_batch_id", "source_row_hash", unique=True),
        # «Активные, неудалённые» позиции (#291): _active_positions_stmt
        # и фильтр «не в корзине» в /rows/board/summary. Partial — soft-deleted
        # позиции в индексе не лежат; deleted_at внутрь ключа не берём,
        # в partial он константен.
        Index(
            "ix_plan_positions_active_status",
            "status",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # list_plans / section_totals: агрегаты по плану шли seq scan'ом на
        # каждый план (2 скана × N планов, #291).
        Index("ix_plan_positions_production_plan_id", "production_plan_id"),
        # Удаление маршрута обнуляет материализованный резолв (FK SET NULL);
        # без индекса это seq scan по позициям.
        Index("ix_plan_positions_route_resolved_id", "route_resolved_id"),
    )


class PlanChangeSet(Base):
    __tablename__ = "plan_change_sets"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    production_plan_id: Mapped[int] = mapped_column(ForeignKey("production_plans.id"), nullable=False)
    import_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batches.id"), nullable=True)
    status: Mapped[PlanChangeSetStatus] = mapped_column(
        Enum(PlanChangeSetStatus, name="plan_change_set_status"),
        nullable=False,
        server_default=text("'draft'"),
        default=PlanChangeSetStatus.draft,
    )
    summary: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    #: Момент последнего применения сета; NULL у не применённых и откаченных.
    #: Определяет «последний применённый батч плана» для LIFO-отката (#172).
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PlanChangeItem(Base):
    __tablename__ = "plan_change_items"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    change_set_id: Mapped[int] = mapped_column(ForeignKey("plan_change_sets.id"), nullable=False)
    plan_position_id: Mapped[int | None] = mapped_column(ForeignKey("plan_positions.id"), nullable=True)
    source_row_number: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    change_action: Mapped[PlanChangeAction] = mapped_column(Enum(PlanChangeAction, name="plan_change_action"), nullable=False)
    before_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    after_data: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[PlanChangeItemStatus] = mapped_column(Enum(PlanChangeItemStatus, name="plan_change_item_status"), nullable=False)
    warnings: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list)
    errors: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("ix_plan_change_items_change_set", "change_set_id"),)


class PositionStatusHistory(Base):
    __tablename__ = "position_status_history"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    plan_position_id: Mapped[int] = mapped_column(ForeignKey("plan_positions.id"), nullable=False)
    from_status: Mapped[str] = mapped_column(String(20), nullable=False)
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    changed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_history_position", "plan_position_id"),
        Index("ix_history_position_status_time", "plan_position_id", "to_status", "changed_at"),
    )
