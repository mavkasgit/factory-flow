from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domain.dimensions import format_dimensions
from app.models.internal_plan import InternalPlan, SectionPlanLine
from app.models.production_plan import (
    PlanPosition,
    PlanPositionStatus,
    PlanPositionValidationStatus,
    ProductionPlan,
    ProductionPlanStatus,
    require_current_length_model,
)
from app.models.release_batch import (
    ReleaseBatch,
    ReleaseBatchPosition,
    ReleaseBatchStatus,
    ReleaseBatchType,
)
from app.models.route import (
    ProductionRoute,
    RouteOperation,
    RouteStage,
    SectionOperation,
)
from app.models.section import Section
from app.models.work_task import RESOLVED_WORK_TASK_STATUSES, WorkTask, WorkTaskStatus
from app.services import product_pair_resolver
from app.services.action_journal_service import action_journal_service
from app.services.plan_position_hanger import position_dimensions_for_task
from app.services.product_alias_groups import load_alias_groups
from app.services.production_plan_service import refresh_plan_status
from app.services.route_transform import build_transform_spec, raw_input_quantity_for
from app.stock import Reason, StockCommand, StockCommandService
from app.stock.models import QualityState, StockBalance

if TYPE_CHECKING:
    from app.models.route import RouteRuleProfile


def _reject_invalid_validation(
    selected_positions: list[tuple[PlanPosition, Decimal]],
) -> None:
    """Гейт релиза (ADR-0048): невалидная валидация в работу не уходит.

    Значение `validation_status` читается как есть, без пересчёта: ошибки
    посчитаны при импорте или утверждении. Состояние `overridden` — форс-аппрув
    с причиной — гейт пропускает, `invalid` — нет.
    """
    blocked = [
        f"#{position.id} {position.source_sku}: "
        + ("; ".join(position.validation_errors or []) or "валидация не пройдена")
        for position, _quantity in selected_positions
        if position.validation_status == PlanPositionValidationStatus.invalid
    ]
    if not blocked:
        return
    raise ValueError(
        "Гейт релиза: валидация позиции не пройдена — "
        + "; ".join(blocked)
        + ". Исправьте позицию или утвердите её с форсом и причиной."
    )


async def create_release_batch(
    db: AsyncSession,
    *,
    production_plan_id: int,
    positions: list[dict] | None = None,
    batch_type: ReleaseBatchType = ReleaseBatchType.manual,
    name: str | None = None,
) -> dict:
    plan = await db.get(ProductionPlan, production_plan_id)
    if plan is None:
        raise ValueError("Production plan not found")
    require_current_length_model(plan)
    if plan.status not in {ProductionPlanStatus.approved, ProductionPlanStatus.partially_released}:
        raise ValueError("Production plan must be approved before release")

    selected_positions = await _select_release_positions(db, production_plan_id, positions)
    if not selected_positions:
        raise ValueError("No approved positions selected")
    _reject_invalid_validation(selected_positions)

    batch = ReleaseBatch(
        batch_no=_make_batch_no(),
        production_plan_id=production_plan_id,
        name=name or f"Release {plan.plan_no}",
        batch_type=batch_type,
        horizon_start=plan.period_start,
        horizon_end=plan.period_end,
    )
    db.add(batch)
    await db.flush()

    # Локальные кэши для устранения N+1 при выпуске позиций в работу
    route_stages_cache = {}
    released_qty_cache = {}
    sections_cache = {}
    section_operations_cache = {}

    for position, release_quantity in selected_positions:
        # Position must have a persisted route_id (from import)
        if position.route_id is None:
            raise ValueError(f"Position {position.id} has no route assigned - cannot release without route")

        route = await db.get(ProductionRoute, position.route_id)
        if route is None or not route.is_active:
            raise ValueError(f"Route for position {position.id} is not active")

        steps = await _get_route_stages_with_sections(
            db, route,
            route_stages_cache=route_stages_cache,
            sections_cache=sections_cache
        )
        remaining = await _remaining_quantity(db, position, released_qty_cache)
        if release_quantity <= 0:
            raise ValueError("Release quantity must be > 0")
        if release_quantity > remaining:
            raise ValueError("Release quantity exceeds approved remaining quantity")

        section_ids = {section.id for _stage, section, _ops in steps}
        sec_ids_key = tuple(sorted(section_ids))
        if sec_ids_key in section_operations_cache:
            operation_names_by_key = section_operations_cache[sec_ids_key]
        else:
            operation_names_by_key = {
                (op.section_id, op.operation_code): op.operation_name
                for op in (
                    await db.execute(select(SectionOperation).where(SectionOperation.section_id.in_(section_ids)))
                ).scalars().all()
            }
            section_operations_cache[sec_ids_key] = operation_names_by_key

        db.add(
            ReleaseBatchPosition(
                release_batch_id=batch.id,
                plan_position_id=position.id,
                release_quantity=release_quantity,
                route_id=route.id,
                route_snapshot=await _route_snapshot(db, route, steps, position, operation_names_by_key),
            )
        )


    await db.flush()
    return await get_release_batch_summary(db, batch.id)


@dataclass(frozen=True)
class SourceIssue:
    """Выбранный оператором остаток и этап, на который его надо выдать."""

    balance: StockBalance
    step: dict
    quantity: Decimal
    #: SKU фактического источника, если он отличается от артикула задания
    source_sku: str | None = None


async def _source_balance_label(db: AsyncSession, balance: StockBalance) -> str:
    """Как показать остаток оператору: название склада + размер (#282).

    Числовые id склада/артикула в отказах выдачи не показываются — вместо
    ``«остаток #412»`` оператор читает ``«на Хранилище Б, 3,00 м»``.
    """
    from app.services.shopfloor.common import get_section_name

    location = await get_section_name(db, balance.location_id)
    if balance.dimensions is not None:
        return f"«{location}», {format_dimensions(balance.dimensions)}"
    return f"«{location}»"


async def resolve_source_issues(
    db: AsyncSession,
    *,
    route_id: int | None,
    steps: list[dict],
    product_id: int,
    allocation: dict[int, Decimal],
) -> list[SourceIssue]:
    """Разрешает выбор оператора в остатки и адресата выдачи (ADR-0055).

    Ключ выбора — ``stock_balances.id``: остаток целиком определяется
    пятью осями (товар, участок, качество, габарит, операции), и оператор
    выбирает одну конкретную строку, а не «тип остатка».

    Адресат выдачи — этап, **вход** которого совпадает с признаком
    операций остатка: материал лежит в группе предыдущего этапа
    (ADR-0055 п.7), поэтому сырьё со склада уходит на первый
    производственный этап, а материал, прошедший пресс, — на следующий.
    Несовпадение — не «выдать куда-нибудь», а отказ с внятной причиной:
    списание идёт точное (ADR-0055 п.3), и выдача в чужую группу
    превратилась бы в минус на участке получателя.
    """
    from app.services.material_operations import completed_operations_through_stage
    from app.services.route_storage_classifier import is_production_section

    if not allocation:
        return []
    if route_id is None:
        raise ValueError(
            "Источник выдачи: у позиции динамический маршрут — выбрать остаток нельзя"
        )

    # Группа эквивалентов — один раз на вызов (ADR-0073): остаток любого её
    # члена законен, чужой артикул — нет.
    alias_groups = await load_alias_groups(db, {product_id})
    group = alias_groups.group_for(product_id)
    member_ids = set(group.product_ids) if group is not None else {int(product_id)}
    sku_by_id = (
        dict(zip(group.product_ids, group.skus)) if group is not None else {}
    )

    rows = (
        await db.execute(
            select(StockBalance).where(StockBalance.id.in_(list(allocation.keys())))
        )
    ).scalars().all()
    by_id = {row.id: row for row in rows}

    # Этапы-получатели: производственные секции маршрута, по возрастанию
    # sequence. Складские этапы пропускаются: на них заданий нет (#: raw_stock).
    targets: list[tuple[int, dict, list[str]]] = []
    previous: int | None = None
    for step in steps:
        sec_meta = await db.get(Section, step["section_id"])
        if sec_meta is not None and is_production_section(sec_meta):
            inputs = await completed_operations_through_stage(
                db, route_id=route_id, through_sequence=previous
            )
            targets.append((step["sequence"], step, inputs))
        previous = step["sequence"]

    issues: list[SourceIssue] = []
    for balance_id, requested in allocation.items():
        balance = by_id.get(balance_id)
        if balance is None:
            raise ValueError("Источник выдачи: выбранный складской остаток не найден")
        label = await _source_balance_label(db, balance)
        if balance.product_id not in member_ids:
            raise ValueError(
                f"Источник выдачи: материал на {label} — не из группы эквивалентов"
            )
        if balance.completed_operations is None:
            raise ValueError(
                f"Источник выдачи: на {label} состояние операций не зафиксировано — "
                "списать этот материал на данный маршрут нельзя"
            )
        available = Decimal(balance.balance_qty)
        if available <= 0:
            raise ValueError(f"Источник выдачи: на {label} материал закончился")
        match = next(
            (step for _seq, step, inputs in targets
             if sorted(balance.completed_operations) == inputs),
            None,
        )
        if match is None:
            ops = sorted(balance.completed_operations)
            raise ValueError(
                f"Источник выдачи: материал на {label} "
                f"(пройдено: {', '.join(ops) if ops else 'ничего'}) "
                "не подходит маршруту позиции"
            )
        issues.append(SourceIssue(
            balance=balance,
            step=match,
            # Заказано больше, чем лежит, — выдаём что есть: остаток плана
            # закроется обычной выдачей, минус на складе означал бы продажу
            # несуществующего материала (ADR-0055 п.3).
            quantity=min(requested, available),
            source_sku=sku_by_id.get(balance.product_id),
        ))
    return issues


async def release_batch(
    db: AsyncSession,
    release_batch_id: int,
    remainder_allocation: dict[int, Decimal] | None = None,
) -> dict:
    batch = await db.get(ReleaseBatch, release_batch_id)
    if batch is None:
        raise ValueError("Release batch not found")
    plan = await db.get(ProductionPlan, batch.production_plan_id)
    if plan is None:
        raise ValueError("Production plan not found")
    require_current_length_model(plan)
    if batch.status == ReleaseBatchStatus.cancelled:
        raise ValueError("Cancelled release batch cannot be released")

    existing = await db.scalar(select(InternalPlan).where(InternalPlan.release_batch_id == release_batch_id))
    if existing is not None:
        return await get_release_batch_summary(db, release_batch_id)

    batch_positions = (
        await db.execute(
            select(ReleaseBatchPosition).where(ReleaseBatchPosition.release_batch_id == release_batch_id).order_by(ReleaseBatchPosition.id)
        )
    ).scalars().all()
    if not batch_positions:
        raise ValueError("Release batch has no positions")

    internal_plan = InternalPlan(production_plan_id=batch.production_plan_id, release_batch_id=batch.id)
    db.add(internal_plan)
    await db.flush()

    tasks_created = 0
    for batch_position in batch_positions:
        position = await db.get(PlanPosition, batch_position.plan_position_id)
        if position is None:
            raise ValueError("Plan position not found")
        if position.status not in {PlanPositionStatus.approved, PlanPositionStatus.released}:
            raise ValueError("Only approved positions can be released")
        if position.route_id is None:
            raise ValueError(f"Position #{position.id} has no route assigned")

        # Resolve product_id for paired profile positions (#148): снапшот —
        # норматив позиции, иначе пара из product_pairs → первый компонент.
        effective_ids = await product_pair_resolver.resolve_effective_product_ids(db, position)
        if not effective_ids:
            raise ValueError(f"Position #{position.id}: product pair not found in product_pairs")
        effective_product_id = effective_ids[0]

        steps = sorted(batch_position.route_snapshot.get("steps", []), key=lambda step: step["sequence"])

        # ── Выбор источника оператором (ADR-0055) ────────────────────────────
        # Остатки ведутся в StockBalance (SpgRemainder удалён), поэтому
        # выбор — это id конкретной строки остатка, а выдача идёт проводкой
        # на участок этапа, вход которого совпадает с признаком операций.
        source_issues = await resolve_source_issues(
            db,
            route_id=batch_position.route_id,
            steps=steps,
            product_id=effective_product_id,
            allocation=remainder_allocation or {},
        )
        release_quantity = batch_position.release_quantity
        remainder_max_seq: list[tuple[int, int, Decimal]] = []

        # ── Сырьё до трансформирующего этапа ─────────────────────────────────
        # До пилы длины как таковой нет: позиция идёт одним заданием на группу
        # в штуках входа (заготовки сырьевой длины). Штуки выходов действуют
        # только с трансформирующего этапа и дальше (ADR-0002), поэтому этапы
        # перед ним планируются по входу позиции, а не по сумме выходов.
        raw_quantity = raw_input_quantity_for(position, release_quantity)
        transform_seq: int | None = None
        if raw_quantity is not None:
            for step in steps:
                stage_id = step.get("route_stage_id")
                if stage_id is None:
                    continue
                stage_model = await db.get(RouteStage, stage_id)
                if stage_model is not None and stage_model.transforms_dimensions:
                    transform_seq = step["sequence"]
                    break

        # ── Create SectionPlanLines + WorkTasks ───────────────────────────────
        seen_keys: set[tuple[str, int]] = set()
        # Track the first step index with quantity > 0 for status assignment
        first_nonzero_index: int | None = None
        step_planned_quantities: list[tuple[dict, Decimal]] = []

        for step in steps:
            stage_id = step.get("route_stage_id")
            if stage_id is None:
                continue
            dedup_key = ("stage", stage_id)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            step_seq = step["sequence"]
            # planned_quantity = release_quantity - sum of remainders that cover this step
            covered_qty = sum(
                allocated_qty
                for rem, max_seq, allocated_qty in remainder_max_seq
                if max_seq >= step_seq
            )
            basis_qty = (
                raw_quantity
                if transform_seq is not None and step_seq < transform_seq
                else release_quantity
            )
            planned_qty = max(Decimal(0), basis_qty - covered_qty)
            step_planned_quantities.append((step, planned_qty))
            if planned_qty > 0 and first_nonzero_index is None:
                first_nonzero_index = len(step_planned_quantities) - 1

        line_index = 0
        created_tasks: list[WorkTask] = []
        tasks_by_seq: dict[int, WorkTask] = {}

        for idx, (step, planned_qty) in enumerate(step_planned_quantities):
            stage_id = step.get("route_stage_id")
            if stage_id is None:
                continue
            step_seq = step["sequence"]

            line = SectionPlanLine(
                internal_plan_id=internal_plan.id,
                plan_position_id=position.id,
                section_id=step["section_id"],
                product_id=effective_product_id,
                route_id=batch_position.route_id,
                route_stage_id=stage_id,
                sequence=step["sequence"],
                planned_quantity=planned_qty,
                due_date=position.due_date,
            )
            db.add(line)
            await db.flush()

            # Склады (raw_stock, wip_stock, finished_stock) — это
            # хранилища остатков в ГХП, а не реальные шаги маршрута.
            # WorkTask на них не создаём; сырьё перетекает через
            # Transfer / auto_consume.
            from app.models.section import Section as _Section
            from app.services.route_storage_classifier import is_production_section
            sec_meta = await db.get(_Section, step["section_id"])
            if sec_meta is not None and not is_production_section(sec_meta):
                # SectionPlanLine нужен (привязка к маршруту), WorkTask — нет
                continue

            # #555 (ADR-0002): после трансформирующего этапа задача не
            # предсоздаётся. Материал приходит выходами раскроя со своим
            # фактическим габаритом, и приёмника заводит первая передача
            # (``transfer_send`` → ``_ensure_receiver``). Предсозданная задача
            # несла входной габарит (2,7 м) и навсегда оставалась
            # ``waiting_previous``: 25 сирот после полного прохода демо.
            if transform_seq is not None and step_seq > transform_seq:
                continue

            if planned_qty <= 0:
                # Stage fully covered by remainders: auto-complete so chain continues
                task_status = WorkTaskStatus.completed
            elif all(t.status in RESOLVED_WORK_TASK_STATUSES for t in created_tasks):
                # First stage that actually needs work: ready
                task_status = WorkTaskStatus.ready
            else:
                task_status = WorkTaskStatus.waiting_previous

            # Трансформирующий этап (ADR-0002): задание несёт вход и
            # спецификацию выходов позиции. Маркер читается из модели
            # этапа — никаких сравнений кода секции со строкой.
            transform_fields: dict = {}
            stage_model = await db.get(RouteStage, stage_id)
            if stage_model is not None and stage_model.transforms_dimensions:
                transform_fields = build_transform_spec(position, planned_qty)

            task = WorkTask(
                section_plan_line_id=line.id,
                section_id=line.section_id,
                product_id=line.product_id,
                route_stage_id=line.route_stage_id,
                planned_quantity=planned_qty,
                status=task_status,
                due_date=line.due_date,
                dimensions=position_dimensions_for_task(position),
                **transform_fields,
            )
            db.add(task)
            await db.flush()

            if task_status == WorkTaskStatus.completed:
                from app.services.shopfloor.cache import (
                    _refresh_section_plan_line_cache,
                )
                from app.services.shopfloor.common import _get_user_snapshot_name
                actor_id = batch.released_by or batch.created_by or 1
                actor_name = await _get_user_snapshot_name(db, actor_id)
                # Журнал действий (#116): автозавершение = Action по
                # цепочке задачи (ref_id=task.id).
                action = await action_journal_service.log_task_action(
                    db,
                    action_type="plan_auto_release",
                    ref_id=task.id,
                    actor=actor_name,
                )
                svc = StockCommandService()
                await svc.record(db, StockCommand(
                    product_id=task.product_id,
                    from_location_id=None,
                    to_location_id=task.section_id,
                    quantity=batch_position.release_quantity,
                    reason=Reason.COMPLETE,
                    task_id=task.id,
                    source_ref="auto_release_remainder",
                    comment="Автозавершение при покрытии остатками ГХП",
                    created_by=actor_id,
                    performed_at=datetime.now(UTC),
                    accounted_at=datetime.now(UTC),
                    action_id=action.id,
                ))
                await _refresh_section_plan_line_cache(db, task.section_plan_line_id)
            
            tasks_by_seq[step["sequence"]] = task
            created_tasks.append(task)
            tasks_created += 1
            line_index += 1


        # ── Выдача выбранного источника ───────────────────────────────────────
        # Задание на адресата уже создано: проводка идёт после цикла, иначе
        # не на что повесить task_id. Материал списывается С ВЫБРАННОЙ
        # строки остатка и приходит на участок этапа, вход которого эта
        # строка закрывает (ADR-0055 п.7) — выбор оператора физически
        # меняет, откуда взялся материал, а не остаётся записью в payload.
        for issue in source_issues:
            target = tasks_by_seq.get(issue.step["sequence"])
            if target is None:
                raise ValueError(
                    f"Источник выдачи: этап {issue.step['sequence']} не попал в задания"
                )
            quality = QualityState(issue.balance.quality_state)
            now = datetime.now(UTC)
            # Канонизация на границе выдачи (ADR-0073 п.5): send несёт
            # фактический SKU источника, receive — артикул задания. Комментарий
            # называет источник, когда он отличается, — журнал читается без
            # цифровых id.
            source_product_id = issue.balance.product_id
            source_label = (
                f" (источник: {issue.source_sku})"
                if source_product_id != effective_product_id and issue.source_sku
                else ""
            )
            # Канонизация на участке (ADR-0073 п.5): при источнике-эквиваленте
            # send списывает только склад, а receive приходит на участок под
            # артикулом задания. Иначе остаток участка остался бы под SKU
            # источника, и следующая операция искала бы материал не под тем
            # артикулом. Для одного продукта форма прежняя (#315).
            canonicalize_on_section = source_product_id != effective_product_id
            await StockCommandService().record(db, StockCommand(
                product_id=source_product_id,
                from_location_id=issue.balance.location_id,
                to_location_id=None if canonicalize_on_section else target.section_id,
                quantity=issue.quantity,
                reason=Reason.TRANSFER_SEND,
                dimensions=issue.balance.dimensions,
                quality_state=quality,
                to_quality_state=quality,
                # task_id/transfer_id не проставляются: остаток снят со
                # склада ДО появления задания, у проводки нет ни одной из
                # этих сторон, и её нельзя приписывать ни выходу задания
                # (иначе вырастет «передано» в бюджете участка), ни
                # существующему Transfer (S1/S6 сверяют остаток по ledger).
                completed_operations=list(issue.balance.completed_operations),
                source_ref="take_to_work_source",
                comment=(
                    "Источник выбран оператором при взятии задания в работу"
                    + source_label
                ),
                created_by=batch.released_by or batch.created_by or 1,
                performed_at=now,
                accounted_at=now,
            ))
            # Вторая половина выдачи — приём на ЗАДАНИИ (#315).
            #
            # `TRANSFER_SEND` выше двигает только остаток: склада → участок.
            # Проекция задания (`stock/services.py::_compute_task_cache`)
            # считает выданным только `TRANSFER_RECEIVE` по `task_id`
            # (`effective_issued_quantity` = received), поэтому без второй
            # проводки задание оставалось с `issued = 0` и `available = 0`
            # — доска не давала завершить его никогда, маршрут вставал на
            # первом же участке. Ровно так же записывается приём обычной
            # передачи (`transfers/services.py::_record_...`): локаций нет,
            # учёт идёт по `task_id` + `section_plan_line_id`.
            #
            # Признак операций — от СВЫБРАННОГО остатка: материал пришёл с
            # prep-склада уже пройденным, и приём относится к этапу-получателю
            # (ADR-0043), как и в обычной передаче.
            await StockCommandService().record(db, StockCommand(
                product_id=effective_product_id,
                from_location_id=None,
                # Приход на участок под артикулом задания — только когда
                # источник был эквивалентом; иначе приём учётный (#315).
                to_location_id=target.section_id if canonicalize_on_section else None,
                quantity=issue.quantity,
                reason=Reason.TRANSFER_RECEIVE,
                dimensions=issue.balance.dimensions,
                quality_state=quality,
                to_quality_state=quality,
                task_id=target.id,
                section_plan_line_id=target.section_plan_line_id,
                completed_operations=list(issue.balance.completed_operations),
                source_ref="take_to_work_source",
                comment=(
                    "Источник выбран оператором: приём на задание" + source_label
                ),
                created_by=batch.released_by or batch.created_by or 1,
                performed_at=now,
                accounted_at=now,
            ))

        released_total = await _released_quantity(db, position)
        new_status = PlanPositionStatus.released if released_total >= position.quantity else PlanPositionStatus.approved
        if position.status != new_status and new_status == PlanPositionStatus.released:
            from app.models.audit_log import AuditAction, AuditEntityType
            from app.services.audit_log_service import log_action
            await log_action(
                db,
                status="success",
                title="Автовыпуск позиции",
                message=f"Позиция #{position.id} автоматически выпущена при полном покрытии партиями выпуска.",
                action=AuditAction.RELEASE,
                entity_type=AuditEntityType.PLAN_POSITION,
                entity_id=position.id,
                changes={"before": {"status": position.status.value}, "after": {"status": new_status.value}},
                user_id=batch.released_by or batch.created_by or 1,
                comment="Auto-released when fully covered by release batches",
            )
        position.status = new_status
        position.released_at = datetime.now(UTC) if position.status == PlanPositionStatus.released else None

    batch.status = ReleaseBatchStatus.released
    batch.released_at = datetime.now(UTC)
    await refresh_plan_status(db, batch.production_plan_id)
    await db.flush()
    summary = await get_release_batch_summary(db, release_batch_id)
    summary["tasks_created"] = tasks_created
    return summary


async def get_release_batch_summary(db: AsyncSession, release_batch_id: int) -> dict:
    batch = await db.get(ReleaseBatch, release_batch_id)
    if batch is None:
        raise ValueError("Release batch not found")
    positions = (
        await db.execute(
            select(ReleaseBatchPosition).where(ReleaseBatchPosition.release_batch_id == release_batch_id).order_by(ReleaseBatchPosition.id)
        )
    ).scalars().all()
    internal_plan = await db.scalar(select(InternalPlan).where(InternalPlan.release_batch_id == release_batch_id))
    task_count = 0
    if internal_plan is not None:
        task_count = await db.scalar(
            select(func.count(WorkTask.id))
            .join(SectionPlanLine, WorkTask.section_plan_line_id == SectionPlanLine.id)
            .where(SectionPlanLine.internal_plan_id == internal_plan.id)
        )
    return {
        "id": batch.id,
        "batch_no": batch.batch_no,
        "production_plan_id": batch.production_plan_id,
        "status": batch.status.value,
        "internal_plan_id": internal_plan.id if internal_plan else None,
        "positions": [
            {
                "id": position.id,
                "plan_position_id": position.plan_position_id,
                "release_quantity": str(position.release_quantity),
                "route_id": position.route_id,
                "route_snapshot": position.route_snapshot,
            }
            for position in positions
        ],
        "task_count": task_count or 0,
    }


async def _select_release_positions(
    db: AsyncSession, production_plan_id: int, requested: list[dict] | None
) -> list[tuple[PlanPosition, Decimal]]:
    if requested:
        result: list[tuple[PlanPosition, Decimal]] = []
        for item in requested:
            position = await db.get(PlanPosition, item["plan_position_id"])
            if position is None or position.production_plan_id != production_plan_id:
                raise ValueError("Selected plan position not found")
            if position.status != PlanPositionStatus.approved:
                raise ValueError("Selected plan position must be approved")
            quantity = Decimal(str(item.get("release_quantity") or position.quantity))
            result.append((position, quantity))
        return result

    positions = (
        await db.execute(
            select(PlanPosition).where(
                PlanPosition.production_plan_id == production_plan_id,
                PlanPosition.status == PlanPositionStatus.approved,
            )
        )
    ).scalars().all()
    return [(position, position.quantity) for position in positions]


async def _get_route_stages_with_sections(
    db: AsyncSession,
    route: ProductionRoute,
    *,
    route_stages_cache: dict | None = None,
    sections_cache: dict | None = None,
) -> list[tuple[RouteStage, Section, list[RouteOperation]]]:
    """Return ordered list of ``(RouteStage, Section, operations)`` for a route."""
    from app.services.route_storage_classifier import is_transit_stage

    if route_stages_cache is not None and route.id in route_stages_cache:
        return route_stages_cache[route.id]

    stages = (
        await db.execute(
            select(RouteStage)
            .options(selectinload(RouteStage.operations))
            .where(RouteStage.route_id == route.id)
            .order_by(RouteStage.sequence)
        )
    ).scalars().all()

    if not stages:
        raise ValueError("Route has no stages")

    result = []
    previous = 0
    for stage in stages:
        if stage.sequence <= previous:
            raise ValueError("Route sequence is invalid")
        previous = stage.sequence

        section_id = stage.storage_section_id if is_transit_stage(stage) else stage.section_id
        if sections_cache is not None and section_id in sections_cache:
            section = sections_cache[section_id]
        else:
            section = await db.get(Section, section_id)
            if sections_cache is not None and section is not None:
                sections_cache[section_id] = section

        if section is None or not section.is_active:
            raise ValueError("Route contains inactive section")
        result.append((stage, section, list(stage.operations)))
    for stage, _section, _ops in result:
        stage._synthetic = False  # type: ignore[attr-defined]
    
    if route_stages_cache is not None:
        route_stages_cache[route.id] = result
    return result



def _dynamic_route_snapshot(
    profile: RouteRuleProfile,
    steps: list[dict],
    position: PlanPosition | None = None,
    operation_names_by_key: dict[tuple[int, str], str] | None = None,
) -> dict:
    """Создать route_snapshot для динамического маршрута.

    steps — список dict из build_route_steps_for_release
    """
    op_names = operation_names_by_key or {}
    return {
        "route_id": None,  # Dynamic route
        "route_name": f"Dynamic: {profile.name}",
        "profile_id": profile.id,
        "profile_code": profile.code,
        "steps": [
            {
                "route_stage_id": None,  # No static RouteStage yet
                "route_stage_persisted": False,
                "sequence": step["sequence"],
                "section_id": step["section_id"],
                "section_code": step["section_code"],
                "section_name": step["section_name"],
                "section_type": step["section_type"],
                "group_code": step.get("group_code"),
                "group_name": step.get("group_name"),
                "operation_code": step["operation_code"],
                "operation_name": op_names.get(
                    (step["section_id"], step["operation_code"]),
                    step["operation_name"],
                ) if step["operation_code"] else step["operation_name"],
                "requires_acceptance": True,
                "allow_parallel": False,
                "is_final": step.get("is_final", False),
            }
            for step in steps
        ],
    }


async def _route_snapshot(
    db: AsyncSession,
    route: ProductionRoute,
    steps: list[tuple[RouteStage, Section, list[RouteOperation]]],
    position: PlanPosition | None = None,
    operation_names_by_key: dict[tuple[int, str], str] | None = None,
) -> dict:
    from app.services.route_storage_classifier import (
        SECTION_TYPE_WIP_STOCK,
        is_transit_stage,
    )

    op_names = operation_names_by_key or {}
    snapshot_steps = []
    for stage, section, operations in steps:
        primary = operations[0] if operations else None
        operation_code = primary.operation_code if primary else None
        operation_name = await _resolve_route_stage_operation_name(
            db, stage, operations, section, position, op_names
        )

        if is_transit_stage(stage):
            storage_section = await db.get(Section, stage.storage_section_id) if stage.storage_section_id else None
            section_payload = {
                "section_id": storage_section.id if storage_section else None,
                "section_code": storage_section.code if storage_section else None,
                "section_name": storage_section.name if storage_section else None,
                "section_type": storage_section.type if storage_section else SECTION_TYPE_WIP_STOCK,
            }
        else:
            section_payload = {
                "section_id": section.id,
                "section_code": section.code,
                "section_name": section.name,
                "section_type": section.type,
            }

        snapshot_steps.append({
            "route_stage_id": stage.id,
            "route_stage_persisted": True,
            "sequence": stage.sequence,
            **section_payload,
            "stage_kind": stage.stage_kind,
            "storage_section_id": stage.storage_section_id,
            "operation_code": operation_code,
            "operation_name": operation_name,
            "operations": [
                {
                    "operation_code": op.operation_code,
                    "operation_name": op.operation_name,
                    "sequence": op.sequence,
                }
                for op in operations
            ],
            "requires_acceptance": stage.requires_acceptance,
            "allow_parallel": stage.allow_parallel,
            "is_final": stage.is_final,
        })
    return {
        "route_id": route.id,
        "route_name": route.name,
        "steps": snapshot_steps,
    }


async def _resolve_route_stage_operation_name(
    db: AsyncSession,
    stage: RouteStage,
    operations: list[RouteOperation],
    section: Section,
    position: PlanPosition | None,
    operation_names_by_key: dict[tuple[int, str], str],
) -> str:
    """Return display operation name for a route stage.

    Aggregates operation names from all operations in the stage:
    "Анодирование / Стрейч".

    Для transit-этапов (storage hop) возвращает явное имя вида
    ``"Хранение: {name}"`` через классификатор.

    Для production-этапов без ``RouteOperation`` (не должно происходить
    после baseline 004_routes (storage vs production), но оставлено как defensive fallback) — возвращает
    имя цеха, помеченное суффиксом, чтобы сразу было видно аномалию.
    """
    from app.services.route_storage_classifier import (
        is_transit_stage,
        stage_display_name,
    )

    if is_transit_stage(stage):
        storage_section = await db.get(Section, stage.storage_section_id) if stage.storage_section_id else None
        return stage_display_name(stage, storage_section)

    if not operations:
        return f"{section.name} ⚠"

    names: list[str] = []
    for op in operations:
        if op.operation_code is not None:
            names.append(
                operation_names_by_key.get((section.id, op.operation_code), op.operation_name)
            )
        else:
            names.append(op.operation_name)
    return " / ".join(names)


async def _remaining_quantity(db: AsyncSession, position: PlanPosition, cache: dict | None = None) -> Decimal:
    return position.quantity - await _released_quantity(db, position, cache)


async def _released_quantity(db: AsyncSession, position: PlanPosition, cache: dict | None = None) -> Decimal:
    if cache is not None and position.id in cache:
        return cache[position.id]

    value = await db.scalar(
        select(func.coalesce(func.sum(ReleaseBatchPosition.release_quantity), 0))
        .join(ReleaseBatch, ReleaseBatch.id == ReleaseBatchPosition.release_batch_id)
        .where(
            ReleaseBatchPosition.plan_position_id == position.id,
            ReleaseBatch.status != ReleaseBatchStatus.cancelled,
        )
    )
    res = Decimal(str(value or 0))
    if cache is not None:
        cache[position.id] = res
    return res



def _make_batch_no() -> str:
    return f"RB-{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}"


async def _find_and_reserve_compatible_remainders(
    db: AsyncSession,
    *,
    product_id: int,
    position_id: int,
    route_steps: list[dict],
) -> list:
    """Stub: SpgRemainder удалена, резервация остатков не выполняется.

    Returns empty list — MRP remainder reservation was removed in Stage 7.
    """
    return []

