from __future__ import annotations

import asyncio
import logging
import math
import re
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.domain.dimensions import (
    LENGTH_MM,
    DimensionsValidationError,
    canonicalize_dimensions,
)
from app.models.imports import ImportBatch, ImportBatchMode, ImportFile
from app.models.product import Product, _length_key
from app.models.production_plan import (
    LENGTH_MODEL_VERSION_CURRENT,
    PlanChangeAction,
    PlanChangeItem,
    PlanChangeItemStatus,
    PlanChangeSet,
    PlanPosition,
    PlanPositionRouteMatchQuality,
    PlanPositionRouteMatchReason,
    PlanPositionRouteOrigin,
    PlanPositionStatus,
    ProductionPlan,
    require_current_length_model,
)
from app.models.route import (
    ProductionRoute,
    RouteOperation,
    RouteRuleProfile,
    RouteSelectionRule,
    RouteStage,
)
from app.models.section import Section
from app.services import product_pair_resolver
from app.services.dimension_validation import (
    MissingDimensionsError,
    resolve_product_dimensions,
)
from app.services.excel_import import (
    ParsedPlanRow,
    ParsedWorkbook,
    detect_workbook_format,
    parse_factory_plan_workbook,
    sha256_bytes,
    validate_excel_extension,
)
from app.services.hanger_quantity import adjust_quantity_to_hanger
from app.services.import_normalization import (
    SkuEntry,
    match_sku_loose,
    match_sku_numeric,
    match_sku_parts,
    sku_compound_parts,
    sku_entry,
    sku_loose,
)
from app.services.import_normalization import normalize_sku as _normalize_sku
from app.services.plan_position_hanger import (
    PositionHangerValue,
    position_length_mm,
    resolve_position_hanger,
)
from app.services.route_anodizing import has_anodizing_sections
from app.services.route_builder import (
    BuiltRoute,
    build_route_from_profile,
    load_route_build_batch_cache,
)
from app.services.route_identity import find_route_by_identity
from app.services.route_selection import (
    RouteSelectionResult,
    load_route_sections,
    load_route_selection_batch_cache,
    load_selection_rules_for_profile,
    select_route_for_payload,
)
from app.services.route_signature import auto_route_code, route_signature_conflicts
from app.services.route_storage_classifier import STAGE_KIND_TRANSIT, is_storage_section

logger = logging.getLogger(__name__)

#: Каталог кодов строк плана (спека docs/plan-import-spec.md §3, карта #157).
#: Статус строки (правило ниже, plan_import_row_status): есть errors → invalid,
#: иначе warnings → warning, иначе pending.
#:
#: Каталог — один на обе стороны (#327): импортную (plan_import_service.py,
#: excel_import.py) и валидационную (plan_validation.py, route_validation.py).
#: Классификация error/warning живёт только здесь: сторож-тест
#: tests/test_plan_import_codes.py сканирует все четыре файла и падает на
#: неклассифицированном коде. При добавлении кода обновить список + тест.
#: Имя историческое (на него ссылается docs/adr/0045): набор описывает не
#: только импорт.
PLAN_IMPORT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "product_not_found",
        "product_inactive",
        "product_pair_not_found",
        "hanger_calc_zero",
        "no_route_candidate",
        "route_rule_conflict",
        "active_route_has_no_steps",
        "route_contains_inactive_section",
        "duplicate_sku_due_date",
        "normal_length_not_found",
        "route_signature_conflict",
#: #227: значение колонки «Пробивка/сверловка» непустое, но ни одно правило
#: профиля его не узнало — раньше строка молча получала чужую операцию из
#: группы (см. _operation_value_recognized). Пустое значение ошибки не даёт.
        "route_operation_not_recognized",
#: ── Валидационная сторона (#327) ─────────────────────────────────────────
#: Эти коды добавляет валидация позиции (plan_validation.py) и проверка
#: состава маршрута (route_validation.py); класс у них тот же — error.
#: `route_not_found`/`manual_route_not_found` приходят значением
#: `ResolvedRouteInfo.error` (route_matcher.py), остальные — литералами.
        "quantity_must_be_positive",
        "route_not_found",
        "manual_route_not_found",
        "route_sequence_invalid",
        "route_missing_required_step",
        "route_contains_excluded_step",
#: ── Ламинация (#501) ──────────────────────────────────────────────────────
#: Строгий матчинг цвета (спека docs/specs/lamination-plan.md §7.2):
#: пустая колонка «Цвет», ни одного совпадения, два разных цвета.
        "color_not_set",
        "unknown_color",
        "ambiguous_color",
#: ── Баланс раскроя (#553, ADR-0091) ───────────────────────────────────────
#: Излишек метров — материал из воздуха; выход другой длины без
#: трансформирующего этапа в маршруте — резка, которой нет.
        "plan_cut_balance_overflow",
        "cut_without_transform_stage",
    }
)
#: Точные warning-коды без параметров.
PLAN_IMPORT_WARNING_CODES: frozenset[str] = frozenset(
    {
        "product_name_missing",
        "input_dimensions_unresolved",
        #: #501: цвет найден, но в значении есть лишний текст — операция
        #: назначена, строка остаётся валидной.
        "color_partial_match",
        #: #501: пустой «Вид конечного продукта» — маршрут трактуется как ГП.
        "output_kind_not_set",
        #: #518 (ADR-0085): в маршруте нет анодирования — подвесы не считаются.
        "hangers_not_counted",
    }
)
#: Warning-коды с параметрами после «:» (префикс до первого «:»).
PLAN_IMPORT_WARNING_PREFIXES: tuple[str, ...] = (
    "hanger_quantity_not_set",
    "invalid_input_length",
    "invalid_output_length",
    "paired_row_auto_included",
    "row_selection_applied",
    "row_selection_auto_included",
    #: #347 (ADR-0067): строка привязана к артикулу не целой ячейкой, а её частью
    #: по «/» — «ЮП-3658/1875» при SKU «ЮП-1875» в справочнике.
    #: Параметр — сама часть.
    "sku_matched_by_part",
    #: Дубли-алиасы (#347): части составного артикула указывают на один
    #: задвоенный артикул; параметр — SKU канонического продукта, который
    #: использован вместо несовпавшей ячейки.
    "sku_matched_by_alias",
    #: #444: числовой код без ведущих нулей нашёл несколько продуктов
    #: (``33`` и ``033``). Привязки нет — выбор по порядку справочника был бы
    #: подменой артикула; параметр — SKU всех кандидатов.
    "sku_ambiguous_numeric",
    #: #474: строка нашлась только без учёта дефиса между буквой и цифрой
    #: (``ALS-1103`` → ``ALS1103``). Параметр — канонический SKU справочника.
    "sku_dash_variant",
#: #553 (ADR-0091): вход не покрывает выходы — план теряет материал.
#: Параметры — метры входа/выхода и недостача.
    "plan_cut_balance_shortfall",
)


def _mm_as_meters(length_mm: float) -> str:
    """Формат длины для warning: 2750 → «2,75»."""
    return f"{(Decimal(str(length_mm)) / Decimal(1000)).normalize():f}".replace(".", ",")

def _plan_import_code_base(code: str) -> str:
#: База кода без параметров: «invalid_output_length:row=5» → «invalid_output_length».
    return code.split(":", 1)[0]


def classify_plan_import_code(code: str) -> str | None:
#: Классификация кода спеки §3: «error» / «warning» / None (неизвестен).
    base = _plan_import_code_base(code)
    if base in PLAN_IMPORT_ERROR_CODES:
        return "error"
    if base in PLAN_IMPORT_WARNING_CODES or base in PLAN_IMPORT_WARNING_PREFIXES:
        return "warning"
    return None


def plan_import_row_status(errors: list[str], warnings: list[str]) -> PlanChangeItemStatus:
#: Правило статуса строки (спека §3): errors → invalid, иначе warnings → warning,
#: иначе pending. Вынесено рядом с каталогом, чтобы изменение правила
#: ревьюилось вместе с классификацией.
    if errors:
        return PlanChangeItemStatus.invalid
    if warnings:
        return PlanChangeItemStatus.warning
    return PlanChangeItemStatus.pending


#: Поле payload со значением операции из колонки «Пробивка/сверловка».
_OPERATION_PAYLOAD_FIELD = "operation"


def _rule_operation_conditions(rule: RouteSelectionRule) -> list[dict]:
    """Условия правила, которые читают значение операции строки (любая фаза)."""
    return [
        condition
        for condition in (rule.conditions or [])
        if str(condition.get("field_path") or "").split(".", 1)[0] == _OPERATION_PAYLOAD_FIELD
    ]


def _rule_reads_operation(rule: RouteSelectionRule) -> bool:
    """Читает ли правило значение операции строки (любая фаза)."""
    return bool(_rule_operation_conditions(rule))


def _rule_selects_operation_value(rule: RouteSelectionRule) -> bool:
    """Различает ли правило значения операции, а не просто ловит непустое.

    ``not_empty`` (и ``not_contains`` без уточняющего условия) срабатывает на
    ЛЮБОЕ непустое значение: правило с таким условием попадает в
    ``matched_rule_ids`` всегда, поэтому признаком распознавания оно быть не
    может. Различают значение условия на конкретное слово (``contains``,
    ``equals``, ``in``, ``regex``) либо ``not_contains`` в связке с другим
    условием правила.
    """
    operators = {str(condition.get("operator") or "") for condition in _rule_operation_conditions(rule)}
    if not operators:
        return False
    if operators & {"contains", "equals", "eq", "in", "regex"}:
        return True
    # `not_contains` различает значение только рядом с другим условием по
    # операции: одиночный `not_contains` ловит всё, кроме одного слова.
    return "not_contains" in operators and len(operators) > 1


def _operation_value_recognized(
    operation_rules: list[RouteSelectionRule],
    selection: RouteSelectionResult,
) -> bool:
    """Узнало ли значение операции строки хотя бы одно правило профиля (#227).

    Правило засчитывается, только если выполнены оба условия:

    * оно РАЗЛИЧАЕТ значения операции — иначе «сработало» не значит
      «узнало» (правило с ``not_empty`` срабатывает на любой непустой
      ввод, включая опечатку);
    * оно дало по этому значению конкретный результат: ``set_operation``,
      ``require_section`` / ``exclude_section`` срабатывают детерминированно,
      а ``set_operation_by_mapping`` — только когда mapping нашёл ключевое
      слово. Именно его молчаливый промах и означает нераспознанную
      операцию: в группу операций ничего не подставлено.

    Первое условие проверяется по данным правила, а не по перечню видов
    действий: перечень рос вместе с движком, и любое новое действие у
    правила с ``not_empty`` молча отключало бы ошибку строки.

    Ключевые слова не зашиты: узнаёт ли значение операция — решают данные
    (``SELECTION_RULES``), поэтому новое правило профиля узнаёт значение без
    правок здесь.
    """
    matched_rule_ids = set(selection.matched_rule_ids)
    for rule in operation_rules:
        if rule.id not in matched_rule_ids:
            continue
        if not _rule_selects_operation_value(rule):
            continue
        for action in rule.actions or []:
            action_kind = str(action.get("action") or "")
            if action_kind in ("set_operation", "require_section", "exclude_section"):
                return True
            if action_kind == "set_operation_by_mapping":
                group_key = (
                    str(action.get("section_code") or ""),
                    str(action.get("group_code") or ""),
                )
                if group_key in selection.resolved_operations:
                    return True
    return False


#: Профиль, для которого диагностика строгого цвета становится кодами строки.
LAMINATION_PLAN_PROFILE_CODE = "lamination_plan"

#: Ошибки цвета: строка invalid, и маршрут для неё не собирается (#501/#504).
#: Иначе группа ламинации без операции взяла бы первую операцию — LAM_013
#: «Белый», и оператор увидел бы чужой цвет на невалидной строке.
LAMINATION_COLOR_ERROR_CODES = frozenset(
    {"color_not_set", "unknown_color", "ambiguous_color"}
)


def _apply_lamination_row_checks(
    payload: dict,
    selection: RouteSelectionResult,
    errors: list[str],
    warnings: list[str],
) -> None:
    """Строгий цвет ламинации в коды строки импорта (#501, спека §7.2).

    Правило ``lamination_color_operation`` с ``match_mode="strict"`` не
    подставляет операцию при промахе — группа молча взяла бы первую операцию
    («Белый»). Здесь промах и неоднозначность становятся ошибкой строки, а
    частичное совпадение — видимым предупреждением. Колонка «Цвет» пустая
    тоже ошибка: условие ``not_empty`` правило не запускает, диагностики нет.

    Проверка — только для профиля ``lamination_plan``: остальные профили
    продолжают работать без этих кодов.
    """
    color_value = payload.get("color")
    color_missing = not (isinstance(color_value, str) and color_value.strip())
    if color_missing and "color_not_set" not in errors:
        errors.append("color_not_set")

    for diagnostic in selection.operation_mapping_diagnostics:
        if diagnostic.get("lookup_field") != "color":
            continue
        status = diagnostic.get("status")
        if status == "missing" and "unknown_color" not in errors:
            errors.append("unknown_color")
        elif status == "ambiguous" and "ambiguous_color" not in errors:
            errors.append("ambiguous_color")
        elif status == "partial" and "color_partial_match" not in warnings:
            warnings.append("color_partial_match")

    output_kind = payload.get("output_kind")
    output_kind_missing = not (
        isinstance(output_kind, str) and output_kind.strip()
    )
    if output_kind_missing and "output_kind_not_set" not in warnings:
        warnings.append("output_kind_not_set")


def _row_declares_length_change(row: ParsedPlanRow) -> bool:
    """Выход объявлен другой длины, чем вход (ADR-0091).

    Сравниваются только известные длины: без входного габарита судить нечем,
    а неразобранный выход — отдельный ``invalid_output_length``.
    """
    input_length = (row.input_dimensions or {}).get(LENGTH_MM)
    if not isinstance(input_length, (int, float)):
        return False
    for entry in row.outputs:
        output_length = (entry.get("dimensions") or {}).get(LENGTH_MM)
        if isinstance(output_length, (int, float)) and output_length != input_length:
            return True
    return False


def _apply_cut_transform_check(
    row: ParsedPlanRow,
    *,
    has_transform_stage: bool,
    errors: list[str],
) -> None:
    """Резка без трансформирующего этапа — ошибка строки (#553, ADR-0091).

    У полуфабриката резки нет: выход другой длины без этапа, объявленного
    трансформирующим (``RouteStage.transforms_dimensions``), — это материал,
    который «похудел» без операции. Ядро не сравнивает код участка со строкой.
    """
    if not _row_declares_length_change(row) or has_transform_stage:
        return
    if "cut_without_transform_stage" not in errors:
        errors.append("cut_without_transform_stage")


def _drop_resolved_route(after_data: dict) -> None:
    """Снять маршрут, подобранный автоматчиком, — конфликт сигнатур (#215).

    Маршрут автоматчика при наличии профиля всё равно перекрывался бы сборкой,
    а в конфликте подставлять нечего: строка остаётся невалидной и без
    маршрута, пока оператор не приведёт существующий в соответствие.
    """
    after_data.update({
        "route_id": None,
        "route_name": None,
        "route_source": "missing",
        "route_origin": None,
        "route_assigned_at": None,
        "route_match_quality": None,
        "route_match_reason": None,
    })


def plan_import_item_is_duplicate(item: PlanChangeItem) -> bool:
    """Единый предикат дубля (спека §4.3): действие mark_possible_duplicate
    либо код duplicate_sku_due_date. Держит серверный счётчик `duplicates`
    и чип «Дубли» на фронте на одном определении."""
    if item.change_action == PlanChangeAction.mark_possible_duplicate:
        return True
    return "duplicate_sku_due_date" in (item.errors or ())




async def preview_excel_sheet(
    db: AsyncSession,
    *,
    filename: str,
    content: bytes,
    sheet_index: int = 0,
    mode: ImportBatchMode = ImportBatchMode.create_plan,
    production_plan_id: int | None = None,
    column_mapping: dict | None = None,
    row_selection: str | None = None,
    rule_profile_id: int | None = None,
    normalize_hanger_quantity: bool = True,
) -> dict:
    """Parse an Excel sheet and return full preview checks without creating DB records."""
    # Разбор — синхронный CPU-пусть (calamine + материализация строк) на десятки
    # и сотни мс: в async-ручке он держал бы event loop (#267, тот же приём,
    # что у mkdir ниже).
    parsed = await asyncio.to_thread(
        parse_factory_plan_workbook,
        content,
        filename,
        sheet_index=sheet_index,
        column_mapping=column_mapping,
        row_selection=row_selection,
        normalize_hanger_quantity=normalize_hanger_quantity,
    )
    summary = _summary(parsed.parsed_rows, parsed.warnings, parsed)

    existing_positions: list[PlanPosition] = []
    effective_plan_id = production_plan_id
    if effective_plan_id is None and mode == ImportBatchMode.append_to_plan:
        latest_plan = await db.scalar(
            select(ProductionPlan)
            .where(ProductionPlan.status.notin_(["released", "cancelled"]))
            .order_by(ProductionPlan.created_at.desc())
            .limit(1)
        )
        if latest_plan is not None:
            effective_plan_id = latest_plan.id

    if effective_plan_id is not None and mode != ImportBatchMode.create_plan:
        existing_positions = (
            await db.execute(
                select(PlanPosition).where(
                    PlanPosition.production_plan_id == effective_plan_id,
                    PlanPosition.status != PlanPositionStatus.cancelled,
                )
            )
        ).scalars().all()

    sku_index = await _load_products_by_sku(db)
    item_payloads, _route_selection_diagnostics = await _make_change_items(
        db,
        0,  # dry-run preview, no persisted change set
        parsed.parsed_rows,
        sku_index,
        mode,
        existing_positions,
        rule_profile_id,
        template_column_mapping=column_mapping,
        normalize_hanger_quantity=parsed.normalize_hanger_quantity,
    )

    # Добавляем quantity_adjusted_total в summary
    quantity_adjusted_total = sum(
        (Decimal(item.after_data.get("quantity", "0")) for item in item_payloads),
        start=Decimal(0),
    )
    summary["quantity_adjusted_total"] = str(quantity_adjusted_total)

    return {
        "sheet_name": parsed.sheet_name,
        "header_row_number": parsed.header_row_number,
        "total_rows": parsed.total_rows,
        "summary": summary,
        "items": [serialize_item(item) for item in item_payloads],
    }


async def create_excel_import_change_set(
    db: AsyncSession,
    *,
    filename: str,
    content: bytes,
    content_type: str | None,
    sheet_index: int = 0,
    mode: ImportBatchMode = ImportBatchMode.create_plan,
    production_plan_id: int | None = None,
    column_mapping: dict | None = None,
    row_selection: str | None = None,
    template_id: int | None = None,
    rule_profile_id: int | None = None,
    normalize_hanger_quantity: bool = True,
    user = None,
) -> dict:
    extension = validate_excel_extension(filename)
    file_hash = sha256_bytes(content)
    detected_format = detect_workbook_format(content, filename)
    # См. preview_excel_sheet: разбор уходит в поток, loop не блокируется.
    parsed = await asyncio.to_thread(
        parse_factory_plan_workbook,
        content,
        filename,
        sheet_index=sheet_index,
        column_mapping=column_mapping,
        row_selection=row_selection,
        normalize_hanger_quantity=normalize_hanger_quantity,
    )
    if production_plan_id is not None:
        requested_plan = await db.get(ProductionPlan, production_plan_id)
        if requested_plan is None or requested_plan.deleted_at is not None:
            raise ValueError("Production plan not found")

    import_file = await _get_or_create_import_file(
        db,
        filename=filename,
        content=content,
        content_type=content_type,
        extension=extension,
        detected_format=detected_format,
        file_hash=file_hash,
    )

    if production_plan_id is not None:
        production_plan = await db.get(ProductionPlan, production_plan_id)
        if production_plan is None:
            raise ValueError("Production plan not found")
        require_current_length_model(production_plan)
    elif mode == ImportBatchMode.append_to_plan:
        # Find latest non-released/cancelled plan, or create one
        production_plan = await db.scalar(
            select(ProductionPlan)
            .where(
                ProductionPlan.status.notin_(["released", "cancelled"]),
                ProductionPlan.deleted_at.is_(None),
                ProductionPlan.length_model_version == LENGTH_MODEL_VERSION_CURRENT,
            )
            .order_by(ProductionPlan.created_at.desc())
            .limit(1)
        )
        if production_plan is None:
            production_plan = await _create_import_plan(db, parsed.sheet_name)
    else:
        production_plan = await _create_import_plan(db, parsed.sheet_name)

    summary = _summary(parsed.parsed_rows, parsed.warnings, parsed)
    import_batch = ImportBatch(
        source_file_id=import_file.id,
        production_plan_id=production_plan.id,
        template_id=template_id,
        rule_profile_id=rule_profile_id,
        mode=mode,
        sheet_name=parsed.sheet_name,
        header_row_number=parsed.header_row_number,
        total_rows=parsed.total_rows,
        parsed_rows=len(parsed.parsed_rows),
        summary=summary,
        rules_snapshot=[],
    )
    db.add(import_batch)
    await db.flush()

    # Persist deterministic rule snapshot used for this import run.
    snapshot_rules = await load_selection_rules_for_profile(db, profile_id=rule_profile_id)
    import_batch.rules_snapshot = [
        {
            "id": rule.id,
            "code": rule.code,
            "name": rule.name,
            "profile_id": rule.profile_id,
            "priority": rule.priority,
            "is_active": rule.is_active,
            "conditions": rule.conditions or [],
            "actions": rule.actions or [],
        }
        for rule in snapshot_rules
    ]

    change_set = PlanChangeSet(
        production_plan_id=production_plan.id,
        import_batch_id=import_batch.id,
        summary=summary,
    )
    db.add(change_set)
    await db.flush()

    # Запись лога аудита (загрузка черновика импорта)
    from app.models.audit_log import AuditAction, AuditEntityType
    from app.services.audit_log_service import log_action
    await log_action(
        db,
        status="success",
        title="Импорт плана (загружен)",
        message=f"Черновик импорта из файла '{filename}' успешно создан (лист: '{parsed.sheet_name}', строк: {len(parsed.parsed_rows)}).",
        user=user,
        action=AuditAction.IMPORT,
        entity_type=AuditEntityType.IMPORT_BATCH,
        entity_id=import_batch.id,
    )

    existing_positions = []
    if production_plan_id is not None and mode != ImportBatchMode.create_plan:
        existing_positions = (
            await db.execute(
                select(PlanPosition).where(
                    PlanPosition.production_plan_id == production_plan_id,
                    PlanPosition.status != PlanPositionStatus.cancelled,
                )
            )
        ).scalars().all()

    sku_index = await _load_products_by_sku(db)
    routes_before = await db.scalar(select(func.count(ProductionRoute.id)))
    item_payloads, route_selection_diagnostics = await _make_change_items(
        db,
        change_set.id,
        parsed.parsed_rows,
        sku_index,
        mode,
        existing_positions,
        rule_profile_id,
        template_id=template_id,
        template_column_mapping=column_mapping,
        normalize_hanger_quantity=parsed.normalize_hanger_quantity,
    )
    for item in item_payloads:
        db.add(item)
    await db.flush()

    # Подготовка импорта могла создать новые маршруты (динамическая сборка).
    # Новый маршрут — новый кандидат подбора для ВСЕХ позиций, не только строк
    # этого файла: иначе материализованный «Маршрут» замер бы на старом
    # значении там, где до #548 ячейка обновлялась резолвом (#548).
    routes_after = await db.scalar(select(func.count(ProductionRoute.id)))
    if (routes_after or 0) != (routes_before or 0):
        from app.services.position_route_snapshot import (
            refresh_selection_reachable_route_snapshots,
        )

        await refresh_selection_reachable_route_snapshots(db)

    # Update batch with diagnostics
    import_batch.route_selection_diagnostics = route_selection_diagnostics

    return {
        "import_file_id": import_file.id,
        "import_batch_id": import_batch.id,
        "production_plan_id": production_plan.id,
        "change_set_id": change_set.id,
        "template_id": import_batch.template_id,
        "rule_profile_id": import_batch.rule_profile_id,
        "rules_snapshot": import_batch.rules_snapshot,
        "route_selection_diagnostics": import_batch.route_selection_diagnostics,
        "sheet_name": parsed.sheet_name,
        "header_row_number": parsed.header_row_number,
        "summary": _item_aggregates(item_payloads, summary),
        "items": [serialize_light_item(item) for item in item_payloads],
        "quantity_adjusted_total": str(sum(
            (Decimal(item.after_data.get("quantity", "0")) for item in item_payloads),
            start=Decimal(0),
        )),
    }


async def _get_or_create_import_file(
    db: AsyncSession,
    *,
    filename: str,
    content: bytes,
    content_type: str | None,
    extension: str,
    detected_format: str,
    file_hash: str,
) -> ImportFile:
    existing = await db.scalar(select(ImportFile).where(ImportFile.file_sha256 == file_hash))
    if existing is not None:
        return existing

    storage_dir = Path(settings.IMPORT_STORAGE_DIR)
    stored_path = storage_dir / f"{file_hash}{extension}"

    def _save_file() -> None:
        storage_dir.mkdir(parents=True, exist_ok=True)
        stored_path.write_bytes(content)

    await asyncio.to_thread(_save_file)

    import_file = ImportFile(
        original_filename=filename,
        stored_path=str(stored_path),
        content_type=content_type,
        file_extension=extension,
        detected_format=detected_format,
        file_sha256=file_hash,
        size_bytes=len(content),
    )
    db.add(import_file)
    await db.flush()
    return import_file


class SkuIndex(NamedTuple):
    """Снимок справочника артикулов для импорта плана (#347, ADR-0067).

    ``by_sku`` — ключи поиска → продукт; ``products`` — полный список справочника
    в порядке загрузки. Полагаться только на словарь нельзя: ключи двух артикулов
    могут совпасть («ЮП-1875» и «ЮП–1875» после нормализации — один и тот же
    текст), и один из продуктов в словаре не появится. Если бы хвосты и
    активность считались по словарю, настоящая неоднозначность превращалась бы в
    молчаливую привязку, а пропавший артикул — в ложный ``product_inactive``.
    """

    by_sku: dict[str, Product]
    products: list[Product]

    @classmethod
    def from_products(cls, products: list[Product]) -> SkuIndex:
        """Снимок справочника: ключи поиска — из каждого SKU, записи — из списка целиком."""
        by_sku: dict[str, Product] = {}
        for product in products:
            for key in _sku_lookup_keys(product.sku):
                by_sku[key] = product
        return cls(by_sku=by_sku, products=products)

    def entries(self) -> list[SkuEntry]:
        """Записи каскада по частям — по каждому продукту, без потерь.

        В ключи входят не только написания SKU, но и ``Product.aliases``:
        дубли-алиасы («ЮП-3485» ↔ «АТ-4893») должны находиться на шаге
        составного артикула, иначе выбирается первый попавшийся дубль.
        Числовой ключ (#444) считается только по SKU продукта: алиас
        не должен превращать нечисловой артикул в числовой.
        """
        entries: list[SkuEntry] = []
        for product in self.products:
            sku = product.sku or ""
            keys = set(_sku_lookup_keys(sku))
            for alias in product.aliases or []:
                keys.update(_sku_lookup_keys(alias))
            entries.append(sku_entry(sku, keys))
        return entries


async def _load_products_by_sku(db: AsyncSession) -> SkuIndex:
    products = list((await db.execute(
        select(Product).options(
            selectinload(Product.processing_flags),
            selectinload(Product.lengths),
        )
    )).scalars().all())
    return SkuIndex.from_products(products)


def _sku_lookup_keys(sku: str) -> set[str]:
    """Точные написания SKU для словаря ``by_sku`` (#347).

    Числовой ключ (#444) сюда намеренно не входит: ``by_sku`` — словарь, и
    ``33`` с ``033`` перекрыли бы друг друга молча. Числовой шаг идёт отдельно
    (``match_sku_numeric``) и требует единственного кандидата в справочнике.
    """
    raw = (sku or "").strip()
    if not raw:
        return set()

    keys = {raw.lower(), _normalize_sku(raw)}

    # Heuristic mojibake recovery for legacy CP1251/Latin-1 mismatch.
    try:
        recovered = raw.encode("latin-1").decode("cp1251")
        keys.add(recovered.lower())
        keys.add(_normalize_sku(recovered))
    except UnicodeError:
        # Строка содержит символы вне Latin-1 — восстановление невозможно.
        pass
    return {k for k in keys if k}


def _alias_keys(product: Product) -> set[str]:
    """Нормализованные alias-написания продукта."""
    return {_normalize_sku(alias) for alias in (product.aliases or []) if alias}


def _products_are_alias_duplicates(left: Product, right: Product) -> bool:
    """Один из продуктов объявляет SKU другого своим alias.

    Составной артикул из двух таких SKU — не комплект, а дубль одного
    артикула: деталь каталога задвоена, и списывать оба компонента нельзя.
    """
    left_sku = _normalize_sku(left.sku)
    right_sku = _normalize_sku(right.sku)
    return left_sku in _alias_keys(right) or right_sku in _alias_keys(left)


def _name_tokens(value: str | None) -> set[str]:
    """Слова наименования для выбора канонического дубля (без пунктуации)."""
    return {token for token in re.split(r"[^0-9a-zа-яё]+", (value or "").lower()) if len(token) > 1}


def _pick_alias_duplicate(
    candidates: list[Product],
    row_name: str | None,
    source_sku: str | None = None,
) -> Product | None:
    """Канонический продукт среди дубликатов-алиасов.

    Возвращает ``None``, если кандидаты не связаны алиасами: тогда сохраняется
    прежнее правило «неоднозначная часть — product_not_found».

    Среди связанных побеждает **первая часть ячейки** — это заказной артикул
    («ЮП-3485/АТ-4893» → «ЮП-3485»), но только если её карточка заполнена:
    активна и с настоящим именем. Пустая или выключенная карточка первого
    артикула не перебивает рабочий алиас — иначе строка уехала бы в
    ``product_inactive``/``normal_length_not_found``. Если первую часть
    выбрать нельзя, остаётся прежнее правило: активный, с содержательным
    именем и наибольшим пересечением слов с наименованием строки.
    """
    if not candidates:
        return None
    if not all(_products_are_alias_duplicates(candidates[0], other) for other in candidates[1:]):
        return None

    active = [product for product in candidates if product.is_active]
    pool = active or candidates
    meaningful = [
        product
        for product in pool
        if _normalize_sku(product.name) != _normalize_sku(product.sku)
    ]
    pool = meaningful or pool

    parts = sku_compound_parts(source_sku or "")
    if parts:
        first_part = parts[0]
        for product in pool:
            if _normalize_sku(product.sku) == first_part:
                return product

    row_tokens = _name_tokens(row_name)
    return max(pool, key=lambda product: (len(_name_tokens(product.name) & row_tokens), -product.id))


async def _make_change_items(
    db: AsyncSession,
    change_set_id: int,
    parsed_rows: list[ParsedPlanRow],
    sku_index: SkuIndex,
    mode: ImportBatchMode,
    existing_positions: list[PlanPosition],
    rule_profile_id: int | None = None,
    template_id: int | None = None,
    template_column_mapping: dict | None = None,
    normalize_hanger_quantity: bool = True,
) -> tuple[list[PlanChangeItem], dict]:
    by_fingerprint: dict[str, PlanPosition] = {}
    by_row_hash: dict[str, PlanPosition] = {}
    for pos in existing_positions:
        if pos.source_fingerprint:
            by_fingerprint[pos.source_fingerprint] = pos
        if pos.source_row_hash:
            by_row_hash[pos.source_row_hash] = pos

    # Build set of existing fingerprints for duplicate detection
    existing_fingerprints: set[str] = set()
    for pos in existing_positions:
        if pos.status == PlanPositionStatus.cancelled:
            continue
        if pos.source_fingerprint:
            existing_fingerprints.add(pos.source_fingerprint)

    items: list[PlanChangeItem] = []
    matched_fingerprints: set[str] = set()
    
    # Cache product.is_active to prevent autoflush when accessing expired objects
    product_is_active_cache: dict[int, bool] = {}
    sku_entries = sku_index.entries()
    for prod in sku_index.products:
        try:
            product_is_active_cache[prod.id] = prod.is_active
        except SQLAlchemyError:
            # Объект удалён/просрочен, либо autoflush при ленивой подгрузке
            # упал — считаем продукт неактивным, строка получит product_inactive.
            product_is_active_cache[prod.id] = False

    # Маршруты, уже найденные или созданные в этом импорте: код -> route_id.
    # Ключ — код, а не имя: одинаковый состав даёт одинаковый код при любом
    # имени, а разный состав с тем же именем обязан получить свой маршрут
    # (#230, ADR-0051).
    route_cache: dict[str, int] = {}

    # Локальные кэши для устранения N+1 запросов при сопоставлении маршрутов и пар
    pair_candidates_cache: dict[int, list[product_pair_resolver.PairLengthCandidate]] = {}
    # Позиция-компонент пары (#312): справочник пар по product_id читается
    # один раз на импорт, а не по SELECT на каждую строку.
    pair_resolver_cache = product_pair_resolver.PairResolutionCache()
    select_route_cache = {}           # tuple_key -> RouteSelectionResult
    route_stages_cache = {}           # route.id -> list[RouteStage]
    sections_by_id_cache = {}         # section_id -> Section
    sections_by_code_cache = {}       # section_code -> Section
    # Кэши поиска тождества маршрута: ``None`` под ключом — «искали, нет»
    # (find_route_by_identity), поэтому тип допускает None.
    existing_route_by_code_cache: dict[str, ProductionRoute | None] = {}  # code -> ProductionRoute
    legacy_route_by_name_cache: dict[str, ProductionRoute | None] = {}     # имя -> маршрут без кода
    typical_dimensions_cache: dict[int, dict | None] = {}  # product.id -> типовой размер либо None
    # Фактические сигнатуры маршрутов без сохранённой (#215): route_id ->
    # посчитанная по этапам. Сверка стоит четырёх запросов на маршрут, а
    # сверяется он много раз — по строке предпросмотра и записи. Живёт ровно
    # один батч импорта (см. route_signature_conflicts).
    signature_conflicts_cache: dict[int, str | None] = {}

    # Межстрочные кэши подбора/сборки маршрута (спека §4.1, #163): снимок
    # справочников на батч — правила, активные маршруты, join этапов,
    # участки, группы операций. Семантика не меняется, только чтение.
    batch_profile = await db.get(RouteRuleProfile, rule_profile_id) if rule_profile_id is not None else None
    selection_batch = await load_route_selection_batch_cache(db, rule_profile_id)
    # Правила, которые вообще читают значение операции строки (#227): снимок
    # на батч, чтобы проверка «узнала ли операция» не стоила запроса на строку.
    operation_rules = [rule for rule in selection_batch.rules if _rule_reads_operation(rule)]
    build_batch = (
        await load_route_build_batch_cache(db, batch_profile, selection_cache=selection_batch)
        if batch_profile is not None
        else None
    )

    async def signature_conflicts_with(route: ProductionRoute | None, built: BuiltRoute) -> bool:
        """Конфликт сигнатур (#215, ADR-0045): нашёлся маршрут, а тождество — нет."""
        if route is None or not built.name:
            return False
        return await route_signature_conflicts(
            db, route, built.signature, signature_cache=signature_conflicts_cache
        )

    async def resolve_route_for_build(built: BuiltRoute) -> tuple[ProductionRoute | None, bool]:
        """Маршрут импорта для собранного маршрута: (маршрут, конфликт).

        Порядок поиска — общий (#326): ``find_route_by_identity`` ищет
        сначала по коду из сигнатуры (он и есть идентичность), и лишь затем
        по имени среди строк БЕЗ кода: их создал импорт до #230, и иначе они
        стали бы недостижимыми. Маршрут, найденный по имени с кодом, — не
        наш: у него своя идентичность, и по подписи его опознавать нельзя.

        Конфликт сигнатур (ADR-0045) проверяется в обоих случаях: маршрут,
        найденный по коду, мог быть переписан руками, а найденный по имени —
        тем более, его создал старый импорт и сверить его состав необходимо,
        прежде чем подставлять.
        """
        match = await find_route_by_identity(
            db,
            code=auto_route_code(built.signature),
            name=built.name,
            code_cache=existing_route_by_code_cache,
            name_cache=legacy_route_by_name_cache,
        )
        if match is None:
            return None, False
        return match.route, await signature_conflicts_with(match.route, built)

    def make_hashable(val):
        if isinstance(val, dict):
            return tuple((k, make_hashable(v)) for k, v in sorted(val.items()))
        elif isinstance(val, list):
            return tuple(make_hashable(v) for v in val)
        return val

    # Track fingerprints within this import to detect intra-import duplicates.
    # Use row hashes (not just first row number) so real duplicates are detected
    # and repeated references to the same source row are ignored.
    import_fingerprints: dict[str, dict[str, set[str] | set[int]]] = {}

    # Строки этого импорта по «артикул + длина»: по ним решается, пришла ли
    # позиция в паре (см. ``_pair_partner_row_is_adjacent``).
    sheet_rows_by_sku_length = _sheet_rows_by_sku_length(parsed_rows)

    for row in parsed_rows:
        warnings = list(row.warnings)
        errors = list(row.errors)
        product = None
        numeric_ambiguous = False
        dash_ambiguous = False
        for key in _sku_lookup_keys(row.source_sku):
            product = sku_index.by_sku.get(key)
            if product is not None:
                break

        if product is None:
            # Целой ячейки в справочнике нет. Числовой код без ведущих нулей
            # (#444) — «33» в книге находит «033». Неоднозначность (в
            # справочнике есть и «33», и «033») останавливает каскад, как и
            # неоднозначная часть: молча выбранный артикул дороже отказа.
            numeric_match = match_sku_numeric(row.source_sku, sku_entries)
            if numeric_match.found:
                product = sku_index.products[numeric_match.index]
            elif numeric_match.rejected:
                numeric_ambiguous = True
                candidates = ", ".join(
                    str(sku_index.products[index].sku)
                    for index in numeric_match.ambiguous_indexes
                )
                warnings.append(f"sku_ambiguous_numeric:{candidates}")

        if product is None and not numeric_ambiguous:
            # Дефис между буквой и цифрой — оформление (#474): канон хранится
            # слитно (``ALS1103``), а 1С и упаковочная карта пишут ``ALS-1103``.
            # Совпадение есть, но написание отличается — оператор видит, что
            # использован артикул справочника. Две карточки, отличающиеся
            # только дефисом, — неоднозначность: не угадываем, оставляем
            # product_not_found.
            loose_match = match_sku_loose(row.source_sku, sku_entries)
            if loose_match.found:
                product = sku_index.products[loose_match.index]
                warnings.append(f"sku_dash_variant:{product.sku}")
            elif loose_match.rejected:
                dash_ambiguous = True

        if product is None and not numeric_ambiguous and not dash_ambiguous:
            # Составной артикул вида «ЮП-3658/1875» привязывается по её части
            # (#347).
            match = match_sku_parts(row.source_sku, sku_entries)
            if match.found:
                product = sku_index.products[match.index]
                warnings.append(f"sku_matched_by_part:{match.part}")
            elif match.rejected:
                # Части указывают на дубликаты-алиасы («ЮП-3485» ↔ «АТ-4893»):
                # это не комплект, а один артикул. Берём канонический дубль и
                # явно показываем оператору, какой артикул использован.
                alias_product = _pick_alias_duplicate(
                    [sku_index.products[index] for index in match.ambiguous_indexes],
                    row.source_name,
                    row.source_sku,
                )
                if alias_product is not None:
                    product = alias_product
                    warnings.append(f"sku_matched_by_alias:{alias_product.sku}")

        if product is None:
            # Неоднозначная часть (хвост подходит нескольким артикулам)
            # попадает сюда же: новый error-код не вводится, но и молча
            # выбрать первый артикул нельзя.
            errors.append("product_not_found")
        else:
            # Use cached value to avoid triggering autoflush
            is_active = product_is_active_cache.get(product.id, False)
            if not is_active:
                errors.append("product_inactive")


        payload_has_pack_ops = bool(row.payload.get("additional_pack_operations"))

        payload_key = make_hashable(row.payload)
        route_sel_key = (payload_key, product.id if product else None, rule_profile_id, make_hashable(template_column_mapping) if template_column_mapping else None)
        if route_sel_key in select_route_cache:
            selection = select_route_cache[route_sel_key]
        else:
            selection = await select_route_for_payload(
                db, row.payload, product, profile_id=rule_profile_id,
                template_column_mapping=template_column_mapping,
                batch_cache=selection_batch,
            )
            select_route_cache[route_sel_key] = selection

        # Профиль ламинации: строгий цвет даёт коды строки, а невалидный цвет
        # не должен собирать маршрут — без операции группа ламинации взяла бы
        # дефолт LAM_013 «Белый» (#501/#504).
        is_lamination_profile = (
            batch_profile is not None
            and batch_profile.code == LAMINATION_PLAN_PROFILE_CODE
        )

        if is_lamination_profile:
            _apply_lamination_row_checks(row.payload, selection, errors, warnings)

        lamination_color_invalid = is_lamination_profile and any(
            code in errors for code in LAMINATION_COLOR_ERROR_CODES
        )

        # #227: непустое значение операции обязано быть узнано хотя бы одним
        # правилом профиля. Раньше нераспознанное значение молча уезжало в
        # маршрут, а группа операций без резолва брала первую операцию группы.
        # Пустая операция легитимна (правило empty_primary), поэтому ошибки
        # не даёт. Проверка на уровне строки импорта, а не сборки маршрута:
        # строка невалидна независимо от того, собрался маршрут или нет.
        if (
            str(row.payload.get(_OPERATION_PAYLOAD_FIELD) or "").strip()
            and not _operation_value_recognized(operation_rules, selection)
        ):
            errors.append("route_operation_not_recognized")

        route = selection.route
        excel_condition_diagnostics = [
            diagnostic
            for diagnostic in selection.condition_diagnostics
            if diagnostic.get("source") == "excel"
        ]

        if route is None:
            # Only add error if we won't build a dynamic route
            if not rule_profile_id:
                errors.append(selection.error or "no_route_candidate")
        else:
            if route.id in route_stages_cache:
                stages = route_stages_cache[route.id]
            else:
                stages = (
                    await db.execute(select(RouteStage).where(RouteStage.route_id == route.id).order_by(RouteStage.sequence))
                ).scalars().all()
                route_stages_cache[route.id] = stages
            if not stages:
                errors.append("active_route_has_no_steps")
            else:
                for stage in stages:
                    effective_section_id = stage.effective_section_id
                    if effective_section_id in sections_by_id_cache:
                        section = sections_by_id_cache[effective_section_id]
                    else:
                        section = await db.get(Section, effective_section_id)
                        sections_by_id_cache[effective_section_id] = section
                    if section is None or not section.is_active:
                        errors.append("route_contains_inactive_section")
                        break
                _apply_cut_transform_check(
                    row,
                    has_transform_stage=any(
                        stage.transforms_dimensions for stage in stages
                    ),
                    errors=errors,
                )

        route_match_quality = None
        route_match_reason = None
        route_assigned_at = None
        if route is not None:
            route_assigned_at = datetime.now(UTC).isoformat()
            route_match_quality = selection.route_match_quality or PlanPositionRouteMatchQuality.exact.value
            route_match_reason = PlanPositionRouteMatchReason.selection_rules.value

        # Нормальная длина позиции: входная, иначе единственный выходной
        # габарит (ADR-0001/0002). По ней проверяется реестр длин и считается
        # норма на подвес — это отдельное значение, не сырая длина входа.
        normal_length_mm = position_length_mm(row)
        # Сырьевая длина не материализуется. Для линейного артикула длина
        # входа из Excel должна точно совпадать с нормальной длиной реестра;
        # неизвестное значение блокирует только эту позицию.
        if product is not None:
            dimension_state = getattr(product.dimension_state, "value", product.dimension_state)
            if dimension_state == "length" and normal_length_mm is not None:
                length_key = _length_key(normal_length_mm)
                lengths = list(product.lengths)
                if not any(_length_key(length.length_mm) == length_key for length in lengths):
                    # Длина из Excel может оказаться сырьевой для одной из
                    # нормальных длин карточки. Тогда лечить нужно файл, а не
                    # карточку: добавлять 2750 как нормальную нельзя (ADR-0028).
                    raw_normal_mm = next(
                        (
                            round(length.length_mm)
                            for length in lengths
                            if length.raw_length_mm is not None
                            and length.length_mm
                            and round(length.raw_length_mm) == round(normal_length_mm)
                        ),
                        None,
                    )
                    if raw_normal_mm is not None:
                        errors.append(
                            f"normal_length_not_found:raw:{_mm_as_meters(normal_length_mm)}:"
                            f"{_mm_as_meters(raw_normal_mm)}"
                        )
                    else:
                        product_type = getattr(product.type, "value", product.type)
                        kind = "raw" if product_type in {"component", "material"} else "product"
                        errors.append(
                            f"normal_length_not_found:missing:{kind}:"
                            f"{_mm_as_meters(normal_length_mm)}"
                        )

        # Округление количества до кратности подвесам
        effective_quantity = row.quantity
        original_quantity = row.quantity
        quantity_per_hanger: int | None = None
        hanger_count: int | None = None
        # Источник количества на подвес для подсветки артикула в предпросмотре:
        # missing_product — артикула (пары) нет в справочнике сырья,
        # auto — авторасчёт, manual — указано ручное значение,
        # none — артикул есть, количества нет.
        hanger_source: str | None = None

        # Входная длина нужна только для текста warning'а ниже; N считается
        # по нормальной длине позиции (normal_length_mm), а не по сырой.
        input_length_mm = (row.input_dimensions or {}).get(LENGTH_MM)
        # Подвес — оснастка ванны анодирования (ADR-0085). Маршрут строки
        # решает, существует ли норма: профиль даёт состав собираемого
        # маршрута (route_sections минус снятые правилами участки), а готовый
        # маршрут — свой фактический состав. Маршрут неизвестен (None) —
        # прежнее поведение: норма считается, ложного «нет анодирования» нет.
        route_has_anodizing: bool | None
        if batch_profile is not None:
            excluded_codes = {
                entry.get("code")
                for entry in selection.excluded_sections
                if isinstance(entry, dict)
            }
            route_has_anodizing = has_anodizing_sections(
                set(batch_profile.route_sections or []) - excluded_codes
            )
        elif route is not None:
            route_stages = route_stages_cache.get(route.id) or []
            route_has_anodizing = has_anodizing_sections(
                getattr(
                    sections_by_id_cache.get(stage.effective_section_id),
                    "code",
                    None,
                )
                for stage in route_stages
            )
        else:
            route_has_anodizing = None
        # Артикул может входить в пару: после снятия склейки (#312) пара —
        # это две отдельные позиции, но на подвесе они едут вместе, поэтому
        # норму пары берёт та позиция, которая пришла в паре (см.
        # ``_pair_partner_row_is_adjacent``). Одинокая строка артикула пары
        # («нет парного задания») считается обычной позицией по своей норме,
        # и решение импорта уезжает в payload ключом ``product_pair`` —
        # планировщик, доска и печать читают его, а не справочник пар.
        hanger_value = PositionHangerValue(None, None)
        pair_id: int | None = None
        if route_has_anodizing is not False and product is not None:
            resolved_pair = await pair_resolver_cache.resolve_pair_by_product(db, product.id)
            pair_partner_adjacent = False
            if resolved_pair is not None:
                partner_sku = (
                    resolved_pair.product_b.sku
                    if resolved_pair.product_a.id == product.id
                    else resolved_pair.product_a.sku
                )
                pair_partner_adjacent = _pair_partner_row_is_adjacent(
                    row, partner_sku, sheet_rows_by_sku_length
                )
            if resolved_pair is not None and pair_partner_adjacent:
                pair_id = resolved_pair.pair.id
                if pair_id not in pair_candidates_cache:
                    pair_candidates_cache[pair_id] = (
                        await product_pair_resolver.pair_length_candidates(db, resolved_pair)
                    )
                pair_value = await product_pair_resolver.resolve_pair_n(
                    db,
                    resolved_pair,
                    length_mm=normal_length_mm,
                    length_candidates=pair_candidates_cache[pair_id],
                )
            else:
                pair_value = None
            if pair_value is not None and not pair_value.calc_error:
                hanger_value = PositionHangerValue(
                    pair_value.quantity_per_hanger, pair_value.source
                )
                row.payload["product_pair"] = {
                    "resolved": True,
                    "reason": None,
                    "pair_id": pair_id,
                    "pair_name": f"{resolved_pair.product_a.sku}+{resolved_pair.product_b.sku}",
                    "quantity_per_hanger": pair_value.quantity_per_hanger,
                    "source": pair_value.source,
                }
            else:
                hanger_value = resolve_position_hanger(
                    product,
                    length_mm=normal_length_mm,
                    payload_quantity_per_hanger=None,
                    has_anodizing=True,
                )
                if resolved_pair is not None:
                    # Артикул в паре, но пары строк (или её нормы на этой
                    # длине) в плане нет — позиция одиночная.
                    row.payload["product_pair"] = {
                        "resolved": False,
                        "reason": (
                            "no_paired_row"
                            if not pair_partner_adjacent
                            else "pair_hanger_not_found"
                        ),
                        "pair_id": resolved_pair.pair.id,
                        "pair_name": f"{resolved_pair.product_a.sku}+{resolved_pair.product_b.sku}",
                        "quantity_per_hanger": None,
                        "source": None,
                    }
        product_hanger_qty = hanger_value.quantity_per_hanger

        # Источник для подсветки артикула в предпросмотре: значение и его
        # источник приходят из одного резолвера — того же, что в плане.
        if product is None:
            hanger_source = "missing_product"
        elif product_hanger_qty is not None and product_hanger_qty > 0 and hanger_value.source:
            hanger_source = hanger_value.source
        else:
            hanger_source = "none"
        if product_hanger_qty is not None and product_hanger_qty > 0:
            quantity_per_hanger = product_hanger_qty

            if normalize_hanger_quantity:
                adjusted = adjust_quantity_to_hanger(row.quantity, product_hanger_qty)
                if adjusted is not None:
                    effective_quantity = adjusted
                    hanger_count = math.ceil(effective_quantity / product_hanger_qty)
                else:
                    hanger_count = math.ceil(effective_quantity / product_hanger_qty)
            else:
                # Округление отключено — считаем подвесы как дробное число
                hanger_count = float(effective_quantity / product_hanger_qty)
        elif route_has_anodizing is False:
            # В маршруте нет анодирования — подвесов нет: количество в штуках,
            # округления нет (ADR-0085). Артикул не найден — прежний warning
            # точнее; иначе предупреждаем, когда норму есть чему игнорировать:
            # запрошено округление или у артикула она задана.
            if product is None:
                if normalize_hanger_quantity:
                    warnings.append("hanger_quantity_not_set:продукт не найден")
            else:
                has_suppressed_norm = (
                    resolve_position_hanger(
                        product,
                        length_mm=normal_length_mm,
                        payload_quantity_per_hanger=None,
                        has_anodizing=True,
                    ).quantity_per_hanger
                    is not None
                )
                if normalize_hanger_quantity or has_suppressed_norm:
                    warnings.append("hangers_not_counted")
        elif normalize_hanger_quantity:
            # Нормы для сырьевой длины позиции нет — не округляем (Q2=а).
            if product is None:
                warnings.append("hanger_quantity_not_set:продукт не найден")
            elif input_length_mm is not None:
                warnings.append(f"hanger_quantity_not_set:{_mm_as_meters(input_length_mm)}")
            else:
                warnings.append(
                    f"hanger_quantity_not_set:quantity_per_hanger не задан для {product.sku}"
                )
        # Габариты операции (ADR-0003): вход без длины при габаритных выходах —
        # подставляем типовой размер продукта из справочника измерений.
        # Не разрешилось — warning, импорт не падает.
        input_dimensions = row.input_dimensions
        if (
            input_dimensions is None
            and product is not None
            and any(entry.get("dimensions") for entry in row.outputs)
        ):
            if product.id in typical_dimensions_cache:
                input_dimensions = typical_dimensions_cache[product.id]
            else:
                try:
                    input_dimensions = canonicalize_dimensions(
                        await resolve_product_dimensions(db, product.id, None)
                    )
                except (MissingDimensionsError, DimensionsValidationError):
                    input_dimensions = None
                typical_dimensions_cache[product.id] = input_dimensions
            if input_dimensions is None:
                if "input_dimensions_unresolved" not in warnings:
                    warnings.append("input_dimensions_unresolved")
            else:
                input_info = dict(row.payload.get("input") or {})
                input_info["dimensions"] = input_dimensions
                input_info["inferred"] = True
                row.payload["input"] = input_info

        # Неизменяемый снимок N импорта; последующая правка карточки его не меняет.
        after_data = {
            "product_id": product.id if product else None,
            "source_sku": row.source_sku,
            "source_name": row.source_name,
            "quantity": str(effective_quantity),
            "original_quantity": str(original_quantity),
            "quantity_per_hanger": quantity_per_hanger,
            "hanger_count": hanger_count,
            "hanger_source": hanger_source,
            "input_quantity": (
                format(row.input_quantity.normalize(), "f") if row.input_quantity is not None else None
            ),
            "input_dimensions": input_dimensions,
            "outputs": row.outputs,
            "source_ref": row.source_ref,
            "source_row_numbers": row.source_row_numbers,
            "source_fingerprint": row.source_fingerprint,
            "source_row_hash": row.source_row_hash,
            "source_payload": row.payload,
            "route_id": route.id if route else None,
            "route_name": route.name if route else None,
            "route_source": "auto" if route else "missing",
            "route_origin": PlanPositionRouteOrigin.auto.value if route else None,
            "route_match_quality": route_match_quality,
            "route_match_reason": route_match_reason,
            "route_assigned_at": route_assigned_at,
            "route_manual_confirmed_at": None,
            "route_profile_id": rule_profile_id or None,
            "route_selection": {
                "matched_rule_ids": selection.matched_rule_ids,
                "required_sections": selection.required_sections,
                "excluded_sections": selection.excluded_sections,
                "selected_route_id": route.id if route else None,
                "route_match_reason": selection.route_match_reason,
                "excel_column_diagnostics": excel_condition_diagnostics,
                "normalize_applied_actions": selection.normalize_applied_actions,
                "ctx_snapshot": selection.ctx_snapshot,
                "route_select_matched_rule_ids": selection.route_select_matched_rule_ids,
            },
            "has_pack_ops": payload_has_pack_ops,
        }
        
        # Build dynamic route steps for preview
        if batch_profile is not None and not lamination_color_invalid:
            try:
                # Include product_id in payload for preview so product-based rules work
                preview_payload = row.payload
                if product is not None:
                    preview_payload = {**row.payload, "product_id": product.id}

                built_route = await build_route_from_profile(
                    db, batch_profile, preview_payload, None,
                    product=product, batch=build_batch,
                )

                if not built_route.error:
                    _apply_cut_transform_check(
                        row,
                        has_transform_stage=any(
                            step.transforms_dimensions for step in built_route.steps
                        ),
                        errors=errors,
                    )
                    after_data["route_steps"] = [
                        {
                            "sequence": step.sequence,
                            "section_code": step.section_code,
                            "section_name": step.section_name,
                            "operation_code": step.operation_code,
                            "operation_name": step.operation_name,
                            "is_significant": step.is_significant,
                        }
                        for step in built_route.steps
                    ]
                    # Use built route name and assign dynamic route.
                    # Конфликт тождества — не тождество (#215): предпросмотр
                    # показывает ту же ошибку строки, что и запись, иначе
                    # невалидность всплыла бы только после применения.
                    _preview_route, preview_conflict = await resolve_route_for_build(built_route)
                    if built_route.name and preview_conflict:
                        # Строка импорта и предпросмотра общая, а блок записи
                        # ниже отработает для того же сета — код один раз.
                        if "route_signature_conflict" not in errors:
                            errors.append("route_signature_conflict")
                        _drop_resolved_route(after_data)
                    elif built_route.name:
                        after_data["route_name"] = built_route.name
                        after_data["route_source"] = "dynamic_build"
                        after_data["route_assigned_at"] = datetime.now(UTC).isoformat()
                        after_data["route_match_quality"] = PlanPositionRouteMatchQuality.exact.value
            except Exception:
                # Предпросмотр не должен падать из-за сборки маршрута: те же
                # ошибки строка покажет после применения (путь записи ниже
                # логирует их явно), а здесь достаточно debug-трассировки.
                logger.debug(
                    "Preview route build failed for row %s", row.source_sku, exc_info=True
                )
        
        # Build dynamic route and persist as real ProductionRoute (for real import, not preview)
        logger.info(f"Route persistence check: rule_profile_id={rule_profile_id}, change_set_id={change_set_id}")
        
        if (
            batch_profile is not None
            and change_set_id != 0
            and not lamination_color_invalid
        ):
            try:
                logger.info(f"Building dynamic route for product {product.id if product else 'None'}")
                logger.info(f"Profile found: {batch_profile is not None}")
                if batch_profile is not None:
                    payload_for_route = {**row.payload, "product_id": product.id} if product else row.payload

                    built_route = await build_route_from_profile(
                        db, batch_profile, payload_for_route, None,
                        product=product, batch=build_batch,
                    )
                    
                    # Log route building result
                    logger.info(f"Built route: name={built_route.name}, error={built_route.error}, steps_count={len(built_route.steps)}")
                    if len(built_route.steps) == 0:
                        logger.warning(f"Built route has NO STEPS! route_sections={built_route.route_sections}, excluded={built_route.excluded_sections}")

                    if not built_route.error:
                        _apply_cut_transform_check(
                            row,
                            has_transform_stage=any(
                                step.transforms_dimensions for step in built_route.steps
                            ),
                            errors=errors,
                        )

                    if not built_route.error and built_route.name:
                        # Ключ кэша батча — код маршрута, то есть его
                        # тождество (#230, ADR-0051). Прежний ключ
                        # (имя + состав операций) был прокси того же самого, но
                        # прокси ненадёжный: два разных состава с одним именем
                        # в нём сливались, и имя переставало быть ключом лишь
                        # на словах. Код отличается ровно там, где отличается
                        # сигнатура, и одинаков ровно там же.
                        route_code = auto_route_code(built_route.signature)
                        cache_key = route_code or built_route.name

                        logger.info(f"Route cache key: code={route_code}")

                        # Нашёлся маршрут, а тождество — нет (#215).
                        route_conflict = False

                        # Check cache first
                        if cache_key in route_cache:
                            created_route_id = route_cache[cache_key]
                            # Use cached route - steps already exist
                        else:
                            # Поиск существующего ProductionRoute: сначала по
                            # коду, затем (для строк без кода) по имени.
                            existing_route, existing_conflict = await resolve_route_for_build(built_route)

                            if existing_conflict:
                                # Тождество то же, а маршрут другой (#215,
                                # ADR-0045): строка остаётся невалидной, чужой
                                # маршрут под неё не подставляется. Выхода из
                                # конфликта нет намеренно — маршрут, применённый
                                # к выпущенным позициям, пересборка сломала бы их.
                                if "route_signature_conflict" not in errors:
                                    errors.append("route_signature_conflict")
                                route_conflict = True
                                _drop_resolved_route(after_data)
                            elif existing_route is not None:
                                # Route already exists - it should have steps
                                created_route_id = existing_route.id
                                route_cache[cache_key] = created_route_id
                            else:
                                # Create new ProductionRoute with steps
                                created_route = ProductionRoute(
                                    # Код производная сигнатуры: тот же состав —
                                    # тот же маршрут, разный состав — свой, даже
                                    # если имя совпало (#230, ADR-0051).
                                    code=route_code,
                                    name=built_route.name,
                                    is_active=True,
                                    import_template_id=template_id,
                                    # Тождество маршрута — сигнатура из входа
                                    # сборки (#214), а не пересчёт записанных этапов.
                                    route_signature=built_route.signature,
                                )
                                db.add(created_route)
                                await db.flush()
                                # Кэшируем созданный маршрут по коду сразу: иначе
                                # следующая строка этого же импорта с тем же
                                # составом пошла бы в БД и либо нашла его сама
                                # (лишний запрос), либо попыталась создать дубль
                                # кода. По имени — только когда кода нет
                                # (маршрут без этапов, сигнатура пуста): такой
                                # маршрут ищется fallback-ом по имени.
                                if route_code is not None:
                                    existing_route_by_code_cache[route_code] = created_route
                                else:
                                    legacy_route_by_name_cache[built_route.name] = created_route

                                # Create route stages and operations with savepoint protection
                                steps_created_successfully = False
                                try:
                                    async with db.begin_nested():
                                        # Group built_route.steps by section_code
                                        groups = []
                                        current = []
                                        current_section_id = None

                                        for step in sorted(built_route.steps, key=lambda s: s.sequence):
                                            if step.section_code in sections_by_code_cache:
                                                section = sections_by_code_cache[step.section_code]
                                            else:
                                                section = await db.scalar(
                                                    select(Section).where(Section.code == step.section_code).limit(1)
                                                )
                                                sections_by_code_cache[step.section_code] = section
                                            if section is None:
                                                logger.warning(f"Section not found for code: {step.section_code}")
                                                continue


                                            same_group = (
                                                section.id == current_section_id
                                            )

                                            step_info = (step, section)
                                            if same_group:
                                                current.append(step_info)
                                            else:
                                                if current:
                                                    groups.append(current)
                                                current = [step_info]
                                                current_section_id = section.id
                                        if current:
                                            groups.append(current)

                                        if not groups:
                                            raise ValueError(f"No steps/stages added for route {built_route.name}. Built route has {len(built_route.steps)} steps.")

                                        stage_seq = 1
                                        for group in groups:
                                            primary_section = group[0][1]
                                            is_final = any(s[0].is_final for s in group)
                                            if is_storage_section(primary_section):
                                                # Склад/терминал — проход, а не цех (#178).
                                                # Тот же контракт, что у сидера: section_id
                                                # пуст, склад живёт в storage_section_id,
                                                # реальных операций у этапа нет.
                                                stage = RouteStage(
                                                    route_id=created_route.id,
                                                    sequence=stage_seq,
                                                    section_id=None,
                                                    stage_kind=STAGE_KIND_TRANSIT,
                                                    storage_section_id=primary_section.id,
                                                    is_significant=False,
                                                    transforms_dimensions=False,
                                                    requires_acceptance=False,
                                                    allow_parallel=False,
                                                    is_final=is_final,
                                                )
                                                db.add(stage)
                                                await db.flush()
                                            else:
                                                # Признаки этапа собираются из ВСЕХ
                                                # шагов группы, а не из первого: этап
                                                # значим, если значим хотя бы один шаг
                                                # (#221) — то же правило, по которому
                                                # сигнатура считает шаг этапа, поэтому
                                                # записанный этап и сигнатура маршрута
                                                # говорят одно.
                                                stage_transforms = any(
                                                    s[0].transforms_dimensions for s in group
                                                )
                                                stage_significant = any(
                                                    s[0].is_significant for s in group
                                                )
                                                stage = RouteStage(
                                                    route_id=created_route.id,
                                                    sequence=stage_seq,
                                                    section_id=primary_section.id,
                                                    is_significant=stage_significant,
                                                    transforms_dimensions=stage_transforms,
                                                    requires_acceptance=True,
                                                    allow_parallel=False,
                                                    is_final=is_final,
                                                )
                                                db.add(stage)
                                                await db.flush()

                                                for op_idx, (step, _) in enumerate(group, start=1):
                                                    op = RouteOperation(
                                                        route_stage_id=stage.id,
                                                        sequence=op_idx,
                                                        operation_code=step.operation_code,
                                                        operation_name=step.operation_name,
                                                    )
                                                    db.add(op)

                                            stage_seq += 1

                                        await db.flush()
                                        steps_created_successfully = True
                                except Exception:
                                    # Savepoint is automatically rolled back
                                    # Check if stages exist (maybe created by concurrent process)
                                    existing_stages_count = await db.scalar(
                                        select(func.count(RouteStage.id)).where(
                                            RouteStage.route_id == created_route.id
                                        )
                                    )
                                    if existing_stages_count > 0:
                                        steps_created_successfully = True
                                    else:
                                        logger.exception(f"Failed to create stages for route {built_route.name}")
                                        raise

                                if steps_created_successfully:
                                    created_route_id = created_route.id
                                    route_cache[cache_key] = created_route_id
                                    # Видимость для построчных селектов (#163):
                                    # живые запросы видели бы созданный маршрут.
                                    # Фактические строки этапов (группы могут
                                    # пропускать шаги без участка) — одним
                                    # запросом на созданный маршрут.
                                    created_section_rows = await load_route_sections(db, [created_route.id])
                                    selection_batch.register_created_route(
                                        created_route,
                                        created_section_rows.get(created_route.id, []),
                                    )

                        # Конфликтующая строка остаётся без маршрута: подставить
                        # найденный по имени чужой маршрут — значит сделать дефект
                        # тихим, а строка невалидна и ждёт решения оператора.
                        if not route_conflict:
                            # Update after_data with the created route
                            after_data["route_id"] = created_route_id
                            after_data["route_name"] = built_route.name
                            after_data["route_source"] = "dynamic_build"
                            after_data["route_origin"] = PlanPositionRouteOrigin.auto.value
                            after_data["route_assigned_at"] = datetime.now(UTC).isoformat()
                            after_data["route_match_quality"] = PlanPositionRouteMatchQuality.exact.value
            except Exception as route_error:
                # Log route building errors but don't fail the entire import
                logger.warning(f"Route building failed for row {row.source_sku}: {route_error}", exc_info=True)
        
        # Log final route_id
        logger.info(f"Final route_id for row {row.source_sku}: {after_data.get('route_id')}")

        # Detect duplicate within this import using fingerprint (full row match)
        fp = row.source_fingerprint
        if fp not in import_fingerprints:
            import_fingerprints[fp] = {"row_hashes": set(), "row_numbers": set()}
        fp_entry = import_fingerprints[fp]
        row_hashes = fp_entry["row_hashes"]
        row_numbers = fp_entry["row_numbers"]
        if isinstance(row_hashes, set):
            row_hashes.add(row.source_row_hash)
        if isinstance(row_numbers, set):
            # Use only the canonical (first) row number to avoid false positives
            # from paired profile rows which have multiple source_row_numbers.
            canonical_row = row.source_row_numbers[0] if row.source_row_numbers else row.source_row_number
            row_numbers.add(canonical_row)

        change_action = PlanChangeAction.create_position
        before_data = None
        plan_position_id = None

        existing_by_fp = None
        if mode != ImportBatchMode.create_plan:
            existing_by_fp = by_fingerprint.get(row.source_fingerprint)
            if existing_by_fp is not None:
                matched_fingerprints.add(row.source_fingerprint)
                if existing_by_fp.status == PlanPositionStatus.draft:
                    # Сравниваем по original_quantity если есть, иначе по hash
                    existing_original = existing_by_fp.source_payload.get("original_quantity", str(existing_by_fp.quantity))
                    if existing_original == str(row.quantity) and existing_by_fp.source_row_hash == row.source_row_hash:
                        change_action = PlanChangeAction.ignore_unchanged
                    else:
                        change_action = PlanChangeAction.update_draft_position
                        plan_position_id = existing_by_fp.id
                        before_data = {
                            "product_id": existing_by_fp.product_id,
                            "source_sku": existing_by_fp.source_sku,
                            "source_name": existing_by_fp.source_name,
                            "quantity": str(existing_by_fp.quantity),
                            "original_quantity": existing_by_fp.source_payload.get("original_quantity", str(existing_by_fp.quantity)),
                            "source_ref": existing_by_fp.source_ref,
                            "source_row_numbers": [existing_by_fp.source_row_number],
                            "source_fingerprint": existing_by_fp.source_fingerprint,
                            "source_row_hash": existing_by_fp.source_row_hash,
                            "source_payload": existing_by_fp.source_payload,
                            "has_pack_ops": existing_by_fp.has_pack_ops,
                        }
                elif existing_by_fp.status == PlanPositionStatus.released:
                    change_action = PlanChangeAction.mark_possible_duplicate
                    plan_position_id = existing_by_fp.id

        # Duplicate against existing data
        if (
            mode != ImportBatchMode.create_plan
            and fp in existing_fingerprints
            and "duplicate_sku_due_date" not in errors
        ):
            errors.append("duplicate_sku_due_date")

        status = plan_import_row_status(errors, warnings)
        if change_action == PlanChangeAction.mark_possible_duplicate and status == PlanChangeItemStatus.pending:
            status = PlanChangeItemStatus.warning

        items.append(
            PlanChangeItem(
                change_set_id=change_set_id,
                source_row_number=row.source_row_numbers[0],
                source_ref=row.source_ref,
                change_action=change_action,
                before_data=before_data,
                after_data=after_data,
                status=status,
                plan_position_id=plan_position_id,
                warnings=warnings,
                errors=errors,
            )
        )

    # Mark intra-import duplicates: fingerprints that appear more than once
    duplicate_pairs: dict[str, list[int]] = {}
    for fp, fp_entry in import_fingerprints.items():
        row_hashes = fp_entry["row_hashes"]
        row_numbers = fp_entry["row_numbers"]
        if isinstance(row_numbers, set) and len(row_numbers) > 1:
            duplicate_pairs[fp] = sorted(row_numbers)

    if duplicate_pairs:
        for item in items:
            if item.after_data:
                fp = item.after_data.get("source_fingerprint")
                if fp and fp in duplicate_pairs and "duplicate_sku_due_date" not in item.errors:
                    item.errors = list(item.errors) + ["duplicate_sku_due_date"]
                    item.status = PlanChangeItemStatus.invalid
                    # Store duplicate info for frontend display
                    item.after_data["duplicate_rows"] = duplicate_pairs[fp]
                    item.after_data["duplicate_type"] = "within_import"

    # Mark duplicates against existing positions with row info
    if mode != ImportBatchMode.create_plan:
        for item in items:
            if item.after_data and "duplicate_sku_due_date" in item.errors:
                # Already marked as intra-import duplicate
                if item.after_data.get("duplicate_type"):
                    continue
                # Find existing position with matching fingerprint
                fp = item.after_data.get("source_fingerprint")
                if fp and fp in existing_fingerprints:
                    # Find the existing position with matching fingerprint
                    for pos in existing_positions:
                        if pos.status == PlanPositionStatus.cancelled:
                            continue
                        if pos.source_fingerprint == fp:
                            item.after_data["duplicate_existing_id"] = pos.id
                            item.after_data["duplicate_existing_row"] = pos.source_row_number
                            item.after_data["duplicate_existing_payload"] = pos.source_payload
                            item.after_data["duplicate_type"] = "against_existing"
                            break

    if mode == ImportBatchMode.replace_draft_from_same_source:
        for fp, pos in by_fingerprint.items():
            if fp not in matched_fingerprints and pos.status == PlanPositionStatus.draft:
                items.append(
                    PlanChangeItem(
                        change_set_id=change_set_id,
                        source_row_number=pos.source_row_number,
                        source_ref=pos.source_ref,
                        change_action=PlanChangeAction.cancel_draft_position,
                        before_data={
                            "product_id": pos.product_id,
                            "source_sku": pos.source_sku,
                            "source_name": pos.source_name,
                            "quantity": str(pos.quantity),
                            "source_ref": pos.source_ref,
                            "source_row_numbers": [pos.source_row_number],
                            "source_fingerprint": pos.source_fingerprint,
                            "source_row_hash": pos.source_row_hash,
                            "source_payload": pos.source_payload,
                            "has_pack_ops": pos.has_pack_ops,
                        },
                        after_data={},
                        status=PlanChangeItemStatus.pending,
                        plan_position_id=pos.id,
                        warnings=[],
                        errors=[],
                    )
                )

    route_selection_diagnostics = {
        "template_id": template_id,
        "profile_id": rule_profile_id,
        "total_rows": len(parsed_rows),
        "matched_count": sum(1 for item in items if item.after_data and item.after_data.get("route_id")),
        "unmatched_count": sum(1 for item in items if item.after_data and not item.after_data.get("route_id")),
        "normalize_actions_count": sum(
            len((item.after_data or {}).get("route_selection", {}).get("normalize_applied_actions", []))
            for item in items
        ),
        "ctx_samples": [
            (item.after_data or {}).get("route_selection", {}).get("ctx_snapshot")
            for item in items
            if (item.after_data or {}).get("route_selection", {}).get("ctx_snapshot")
        ][:5],
        "excel_diagnostics": {
            "conditions_evaluated": sum(
                len((item.after_data or {}).get("route_selection", {}).get("excel_column_diagnostics", []))
                for item in items
            ),
            "header_mismatch_count": sum(
                1
                for item in items
                for diagnostic in ((item.after_data or {}).get("route_selection", {}).get("excel_column_diagnostics", []))
                if "excel_header_mismatch" in (diagnostic.get("issues") or [])
            ),
            "fallback_used_count": sum(
                1
                for item in items
                for diagnostic in ((item.after_data or {}).get("route_selection", {}).get("excel_column_diagnostics", []))
                if diagnostic.get("resolved_by") in {"header_fallback", "explicit_header"}
            ),
        },
    }

    return items, route_selection_diagnostics


def serialize_item(item: PlanChangeItem) -> dict:
    return {
        "id": item.id,
        "source_row_number": item.source_row_number,
        "source_ref": item.source_ref,
        "source_sku": item.after_data.get("source_sku") if item.after_data else None,
        "change_action": item.change_action.value,
        "status": item.status.value,
        "warnings": item.warnings,
        "errors": item.errors,
        "after_data": item.after_data,
        "plan_position_id": item.plan_position_id,
    }

def serialize_light_item(item: PlanChangeItem) -> dict:
    """Лёгкая строка create-ответа (спека §4.3): без after_data целиком."""
    after = item.after_data or {}
    row_numbers = after.get("source_row_numbers") or (
        [item.source_row_number] if item.source_row_number is not None else []
    )
    return {
        "item_id": item.id,
        "source_row_numbers": row_numbers,
        "source_sku": after.get("source_sku"),
        "source_name": after.get("source_name"),
        "quantity": after.get("quantity"),
        "status": item.status.value,
        "change_action": item.change_action.value,
        "codes": list(item.errors or []) + list(item.warnings or []),
        # Раздельные списки: агрегаты диалога применения (в т.ч. переприменение
        # батча из списка файлов) считают «Ошибки» только по errors, а `codes`
        # склеивает ошибки с предупреждениями.
        "errors": list(item.errors or []),
        "warnings": list(item.warnings or []),
    }


def _item_aggregates(items: list[PlanChangeItem], summary: dict) -> dict:
    """Агрегаты уровня строк поверх parse-summary (спека §4.3).

    `errors` пересчитывается по строкам: включает коды, добавленные после
    парсинга (дубли, автовключения), — именно их показывает диалог.
    `duplicates` считает все дубли, включая внутриимпортные (код
    duplicate_sku_due_date без смены change_action): серверный чип «Дубли»
    в диалоге должен совпадать с таблицей.
    """
    error_counter = Counter(code for item in items for code in (item.errors or []))
    enriched = dict(summary)
    enriched["total"] = len(items)
    enriched["valid"] = sum(1 for item in items if item.status == PlanChangeItemStatus.pending)
    enriched["warning"] = sum(1 for item in items if item.status == PlanChangeItemStatus.warning)
    enriched["invalid"] = sum(1 for item in items if item.status == PlanChangeItemStatus.invalid)
    enriched["duplicates"] = sum(1 for item in items if plan_import_item_is_duplicate(item))
    enriched["errors"] = dict(error_counter)
    return enriched


def _summary(
    rows: list[ParsedPlanRow],
    workbook_warnings: list[str],
    parsed_workbook: ParsedWorkbook | None = None,
) -> dict:
    warning_counter = Counter(warning for row in rows for warning in row.warnings)
    error_counter = Counter(error for row in rows for error in row.errors)
    summary = {
        "total_positions": len(rows),
        "paired_profile_positions": sum(1 for row in rows if row.payload.get("paired_profile")),
        "warning_count": sum(warning_counter.values()) + len(workbook_warnings),
        "error_count": sum(error_counter.values()),
        "warnings": dict(warning_counter),
        "errors": dict(error_counter),
        "workbook_warnings": workbook_warnings,
        "quantity_total": str(sum((row.quantity for row in rows), start=rows[0].quantity * 0) if rows else 0),
    }
    if parsed_workbook is not None:
        summary["row_selection"] = parsed_workbook.row_selection
        summary["selected_row_numbers"] = parsed_workbook.selected_row_numbers
        summary["auto_included_row_numbers"] = parsed_workbook.auto_included_row_numbers
    return summary


def _sheet_rows_by_sku_length(rows: list[ParsedPlanRow]) -> dict[tuple[str, str | None], list[int]]:
    """Строки листа по «нормализованный SKU + нормальная длина» → номера строк.

    По этому индексу решается, пришла ли позиция в паре: нужна строка второго
    компонента на ту же длину и соседним номером строки листа.
    """
    index: dict[tuple[str, str | None], list[int]] = {}
    for row in rows:
        length_mm = position_length_mm(row)
        key = (
            sku_loose(row.source_sku),
            _length_key(length_mm) if length_mm is not None else None,
        )
        index.setdefault(key, []).extend(row.source_row_numbers)
    return index


def _pair_partner_row_is_adjacent(
    row: ParsedPlanRow,
    partner_sku: str,
    sheet_rows: dict[tuple[str, str | None], list[int]],
) -> bool:
    """Строка второго компонента пары есть в этом же импорте и стоит рядом.

    Пара — не свойство артикула, а факт плана: на подвесе едут оба компонента,
    поэтому норму пары берёт только позиция, у которой в этом же плане есть
    парная строка — второй компонент на ту же нормальную длину, следующей или
    предыдущей строкой листа (так эта пара и записана в файле заказчика:
    2616 с наименованием и 2604 под ней). Одинокая строка артикула пары
    (первая строка месячного плана без партнёра, вторая партия без пары)
    считается обычной позицией — по собственной норме.
    """
    length_mm = position_length_mm(row)
    key = (
        sku_loose(partner_sku),
        _length_key(length_mm) if length_mm is not None else None,
    )
    partner_rows = sheet_rows.get(key) or []
    return any(
        abs(partner_row - own_row) == 1
        for own_row in row.source_row_numbers
        for partner_row in partner_rows
    )


def _make_plan_no(sheet_name: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    safe_sheet = "".join(ch for ch in sheet_name if ch.isalnum() or ch in " _-")[:30] or "Excel"
    return f"План-{safe_sheet}-{stamp}"


async def _create_import_plan(db: AsyncSession, sheet_name: str) -> ProductionPlan:
    """Новый план импорта: имя всегда «Import {лист}»."""
    plan_no = _make_plan_no(sheet_name)
    plan_name = f"Import {sheet_name}"
    production_plan = ProductionPlan(
        plan_no=plan_no,
        name=plan_name,
        length_model_version=LENGTH_MODEL_VERSION_CURRENT,
    )
    db.add(production_plan)
    await db.flush()
    return production_plan
