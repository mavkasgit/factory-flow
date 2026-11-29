"""
route_builder.py
================
Динамическая сборка маршрута из профиля и групп операций.

Вместо захаркоженных ProductionRoute + RouteStep, маршрут строится:
1. Из route_sections профиля (порядок участков)
2. Для каждого участка — все группы операций из SectionOperation
3. Все группы участка получают одинаковый sequence (combined execution)

exclude_section правила из route_select фазы применяются к route_sections:
участки которые попали в exclude_section удаляются из списка перед сборкой.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.product import Product
from app.models.production_plan import PlanPosition
from app.models.route import RouteRuleProfile, SectionOperation
from app.models.section import Section
from app.services.route_name_builder import build_route_name
from app.services.route_selection import (
    _evaluate_condition_with_diagnostic,
    _load_rules_by_phase,
    apply_normalize_to_payload,
    build_route_rule_context,
    load_selection_rules_for_profile,
)
from app.services.route_signature import signature_from_built_steps
from app.services.section_ref import SectionRef, load_section_refs


@dataclass
class BuiltRouteStep:
    """Один шаг динамически собранного маршрута."""
    sequence: int
    section_id: int | None
    section_code: str | None
    section_name: str | None
    section_type: str
    stage_kind: str = "production"
    storage_section_id: int | None = None
    group_code: str | None = None
    group_name: str | None = None
    operation_code: str | None = None
    operation_name: str = ""
    is_significant: bool = False
    transforms_dimensions: bool = False
    is_final: bool = False



@dataclass
class BuiltRoute:
    """Полный динамический маршрут."""
    route_sections: list[str] = field(default_factory=list)
    excluded_sections: list[str] = field(default_factory=list)
    steps: list[BuiltRouteStep] = field(default_factory=list)
    error: str | None = None
    name: str = ""
    signature: str = ""

@dataclass(slots=True)
class RouteBuildBatchCache:
    """Межстрочный кэш динамической сборки маршрута (спека §4.1, #163).
    Статика профиля на время батча: правила, участки, группы операций,
    имена операций, поля сигнатуры имени. Плюс мемоизация ``BuiltRoute``
    по сигнатуре входа сборки (derived-вход, не полный payload).
    Привязан к сессии батча.

    ``built_routes`` хранит разделяемые экземпляры ``BuiltRoute`` —
    только чтение, не мутировать (один объект на несколько строк батча).
    """
    profile_id: int | None
    rules: list = field(default_factory=list)
    sections_by_code: dict[str, SectionRef] = field(default_factory=dict)
    ops_by_section_group: dict[tuple[int, str | None], list[SectionOperation]] = field(default_factory=dict)
    operation_name_by_code: dict[str, str] = field(default_factory=dict)
    section_id_by_code: dict[str, int] = field(default_factory=dict)
    sections_by_id: dict[int, SectionRef] = field(default_factory=dict)
    payload_signature_fields: tuple[str, ...] = ()
    built_routes: dict[tuple, BuiltRoute] = field(default_factory=dict)

def _freeze_signature_value(value: Any) -> Any:
    """Хэшируемая проекция значения payload для ключа мемоизации."""
    if isinstance(value, dict):
        return tuple((key, _freeze_signature_value(value[key])) for key in sorted(value, key=str))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_signature_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return tuple(sorted((_freeze_signature_value(item) for item in value), key=repr))
    try:
        hash(value)
    except TypeError:
        return repr(value)
    return value


def collect_payload_signature_fields(rules: list) -> tuple[str, ...]:
    """Поля payload, читаемые сборкой имени после derive-фазы.
    ``output_kind``/``shot_op`` читает ``_assemble_name_values`` напрямую,
    остальные — цели записи фаз (normalize color-extraction, signatures
    set_field): их пост-значения входят в ключ мемоизации.
    """
    fields = {"output_kind", "shot_op"}
    for rule in rules or []:
        phase = rule.phase if hasattr(rule, "phase") else "route_select"
        for action in rule.actions or []:
            kind = str(action.get("action") or "")
            if phase == "normalize" and kind == "set_field_from_color_extraction":
                fields.add(str(action.get("target_field") or "color"))
            elif phase == "resolve_signatures" and kind == "set_field":
                path = str(action.get("path") or "")
                if path.startswith("payload."):
                    fields.add(path[len("payload."):])
    return tuple(sorted(fields))


async def load_route_build_batch_cache(
    db: AsyncSession,
    profile: RouteRuleProfile,
    *,
    rules: list | None = None,
    selection_cache=None,
) -> RouteBuildBatchCache:
    """Однократная загрузка статики сборки на батч (спека §4.1, #163):
    правила, участки профиля, группы операций, имена операций.
    """
    profile_id = profile.id if profile is not None else None
    if rules is None:
        if selection_cache is not None and selection_cache.profile_id == profile_id:
            rules = selection_cache.rules
        else:
            rules = await load_selection_rules_for_profile(db, profile_id=profile_id)
    if selection_cache is not None and selection_cache.profile_id == profile_id:
        section_id_by_code = dict(selection_cache.section_id_by_code)
        sections_by_id = dict(selection_cache.sections_by_id)
    else:
        sections_by_id = await load_section_refs(db)
        section_id_by_code = {section.code: section.id for section in sections_by_id.values()}
    section_codes = list(profile.route_sections or []) if profile is not None else []
    sections_by_code = {
        code: sections_by_id[sid]
        for code in section_codes
        if (sid := section_id_by_code.get(code)) is not None and sid in sections_by_id
    }
    profile_section_ids = {section.id for section in sections_by_code.values()}
    all_section_ops = (await db.execute(
        select(SectionOperation).order_by(
            SectionOperation.section_id, SectionOperation.sort_order, SectionOperation.operation_code
        )
    )).scalars().all()
    ops_by_section_group: dict = {}
    operation_name_by_code: dict[str, str] = {}
    for op in all_section_ops:
        operation_name_by_code[op.operation_code] = op.operation_name
        if op.section_id in profile_section_ids and op.group_code is not None:
            ops_by_section_group.setdefault((op.section_id, op.group_code), []).append(op)
    return RouteBuildBatchCache(
        profile_id=profile_id,
        rules=list(rules),
        sections_by_code=sections_by_code,
        ops_by_section_group=ops_by_section_group,
        operation_name_by_code=operation_name_by_code,
        section_id_by_code=section_id_by_code,
        sections_by_id=sections_by_id,
        payload_signature_fields=collect_payload_signature_fields(rules),
    )


async def build_route_from_profile(
    db: AsyncSession,
    profile: RouteRuleProfile,
    source_payload: dict[str, Any] | None = None,
    position: PlanPosition | None = None,
    *,
    product: Product | None = None,
    batch: RouteBuildBatchCache | None = None,
) -> BuiltRoute:
    """Собрать маршрут динамически из профиля.

    1. Взять route_sections из профиля
    2. Применить exclude_section правила route_select фазы
    3. Для каждого оставшегося участка: загрузить все группы из SectionOperation
    4. Все группы участка получают одинаковый sequence (combined)
    5. Вернуть BuiltRoute со шагами

    С ``batch`` (межстрочный кэш, #163): правила/участки/операции/имена
    читаются из снимка батча без SQL, а готовый ``BuiltRoute`` мемоизируется
    по сигнатуре входа сборки (derived-вход, не полный payload).
    """
    route_section_codes = profile.route_sections or []
    if not route_section_codes:
        return BuiltRoute(error="profile_has_no_route_sections")

    batch = batch if batch is not None and batch.profile_id == profile.id else None
    if batch is not None:
        rules = batch.rules
    else:
        rules = await load_selection_rules_for_profile(db, profile_id=profile.id)

    # Получить product для правил (например global_product_skip_shot).
    # Переданный product (уже загружен вызывателем) экономит перезапрос.
    if product is None:
        if position and position.product_id:
            product = (await db.execute(
                select(Product).options(selectinload(Product.processing_flags)).where(Product.id == position.product_id)
            )).scalar_one_or_none()
        elif source_payload:
            # Try to resolve product from source_payload product_id (preview path)
            payload_product_id = source_payload.get("product_id")
            if payload_product_id:
                product = (await db.execute(
                    select(Product).options(selectinload(Product.processing_flags)).where(Product.id == int(payload_product_id))
                )).scalar_one_or_none()

    # Derive-фаза (чистая при batch: только CPU, без SQL): нормализация,
    # исключаемые участки, операции, производные поля имени.
    await apply_normalize_to_payload(db, profile.id, source_payload, product, cached_rules=rules)

    # Вычислить excluded sections из route_select правил
    excluded_codes = await _compute_excluded_sections(
        db, profile.id, source_payload, product, cached_rules=rules, batch=batch
    )

    # Разрешить конкретные операции из resolve_operations правил
    resolved_ops = await _resolve_operations(db, profile.id, source_payload, product, cached_rules=rules)

    # Отфильтровать route_sections (до материализации — часть ключа мемоизации)
    filtered_section_codes = [c for c in route_section_codes if c not in excluded_codes]

    # Phase: resolve_signatures — compute derived values (output_kind, shot_op) in payload.
    await _resolve_signatures(
        db, profile.id, source_payload, product,
        filtered_section_codes, excluded_codes, cached_rules=rules,
    )

    memo_key = None
    if batch is not None:
        memo_key = (
            profile.id,
            product.id if product is not None else None,
            frozenset(excluded_codes),
            tuple(sorted(resolved_ops.items())),
            tuple(
                _freeze_signature_value(source_payload.get(field_name))
                if source_payload is not None else None
                for field_name in batch.payload_signature_fields
            ),
        )
        hit = batch.built_routes.get(memo_key)
        if hit is not None:
            return hit  # разделяемый экземпляр — только чтение (контракт кэша)

    if not filtered_section_codes:
        result = BuiltRoute(
            route_sections=route_section_codes,
            excluded_sections=sorted(excluded_codes),
            error="all_sections_excluded",
        )
        if batch is not None:
            batch.built_routes[memo_key] = result
        return result

    if batch is not None:
        sections_by_code = {
            code: batch.sections_by_code[code]
            for code in filtered_section_codes
            if code in batch.sections_by_code
        }
        ops_by_section_group = batch.ops_by_section_group
    else:
        # Загрузить все участки из filtered route_sections — колонками (#303).
        refs_by_id = await load_section_refs(db, codes=set(filtered_section_codes))
        sections_by_code = {ref.code: ref for ref in refs_by_id.values()}

        # Загрузить все SectionOperation для этих участков
        section_ids = [ref.id for ref in refs_by_id.values()]
        all_ops = (await db.execute(
            select(SectionOperation)
            .where(SectionOperation.section_id.in_(section_ids))
            .where(SectionOperation.group_code.isnot(None))  # только операции в группах
            .order_by(SectionOperation.section_id, SectionOperation.sort_order, SectionOperation.operation_code)
        )).scalars().all()

        # Сгруппировать операции по (section_id, group_code)
        ops_by_section_group = {}
        for op in all_ops:
            key = (op.section_id, op.group_code)
            ops_by_section_group.setdefault(key, []).append(op)

    # Проверить что все участки существуют
    missing = [c for c in filtered_section_codes if c not in sections_by_code]
    if missing:
        result = BuiltRoute(
            route_sections=route_section_codes,
            excluded_sections=sorted(excluded_codes),
            error=f"missing_sections: {', '.join(missing)}",
        )
        if batch is not None:
            batch.built_routes[memo_key] = result
        return result

    # Строим шаги маршрута
    steps: list[BuiltRouteStep] = []
    sequence = 0

    from app.services.route_storage_classifier import (
        infer_stage_kind,
        is_storage_section,
    )

    for section_code in filtered_section_codes:
        section = sections_by_code[section_code]

        # Если секция — склад (storage), то это transit-этап.
        # У него не может быть реальных операций, только маркер прохода.
        if is_storage_section(section):
            sequence += 1
            steps.append(BuiltRouteStep(
                sequence=sequence,
                section_id=None,
                section_code=section.code,
                section_name=section.name,
                section_type=section.type,
                stage_kind="transit",
                storage_section_id=section.id,
                operation_code=None,
                operation_name=f"Хранение: {section.name}",
                is_significant=False,
                is_final=False,
            ))
            continue

        # Найти все группы для этого участка
        section_groups: dict[str | None, list[SectionOperation]] = {}
        for (sid, gcode), ops in ops_by_section_group.items():
            if sid == section.id:
                section_groups[gcode] = ops

        if not section_groups:
            # Участок без групп — один шаг с первой операцией
            sequence += 1
            first_op = next((op for (sid, _), ops in ops_by_section_group.items() if sid == section.id for op in ops), None)
            if first_op is None:
                # Участок совсем без операций — пропускаем
                continue

            steps.append(BuiltRouteStep(
                sequence=sequence,
                section_id=section.id,
                section_code=section.code,
                section_name=section.name,
                section_type=section.type,
                stage_kind=infer_stage_kind(section=section),
                group_code=first_op.group_code,
                group_name=first_op.group_name,
                operation_code=first_op.operation_code,
                operation_name=first_op.operation_name,
                is_significant=first_op.is_significant,
                transforms_dimensions=first_op.transforms_dimensions,
                is_final=False,

            ))
        else:
            # Участок с группами — каждый шаг получает уникальный sequence
            # combined_op_group связывает шаги одного участка
            
            sorted_groups = sorted(
                section_groups.items(),
                key=lambda item: _group_sort_key(item[0], item[1]),
            )

            for group_code, group_ops in sorted_groups:
                # Если есть resolved operation для этой группы — взять только её
                key = (section_code, group_code)
                resolved_op_code = resolved_ops.get(key)

                if resolved_op_code:
                    # Взять только операцию которая соответствует resolved
                    matched_op = next((op for op in group_ops if op.operation_code == resolved_op_code), None)
                    if matched_op is None:
                        # Resolved op not found in this group - skip this group
                        import logging
                        logger = logging.getLogger(__name__)
                        logger.warning(f"Resolved op {resolved_op_code} not found in group {group_code} of section {section_code}")
                        continue
                    ops_to_add = [matched_op]
                else:
                    # Нет resolved — взять ПЕРВУЮ операцию группы (не все!)
                    ops_to_add = [group_ops[0]] if group_ops else []

                for op in ops_to_add:
                    sequence += 1  # Каждый шаг получает уникальный sequence
                    is_sig = op.is_significant
                    group_name = op.group_name

                    steps.append(BuiltRouteStep(
                        sequence=sequence,
                        section_id=section.id,
                        section_code=section.code,
                        section_name=section.name,
                        section_type=section.type,
                        stage_kind=infer_stage_kind(section=section),
                        group_code=group_code,
                        group_name=group_name,
                        operation_code=op.operation_code,
                        operation_name=op.operation_name,
                        is_significant=is_sig,
                        transforms_dimensions=op.transforms_dimensions,
                        is_final=False,
                    ))
    # Mark last step as final (determined by route structure, not section_code)
    if steps:
        steps[-1].is_final = True

    # Resolve operation names from SectionOperation reference
    name_by_code = batch.operation_name_by_code if batch is not None else None
    resolved_names = await _resolve_operation_names(db, resolved_ops, filtered_section_codes, name_by_code=name_by_code)

    # Assemble template values from resolved names and payload
    name_values = _assemble_name_values(
        resolved_names, filtered_section_codes, source_payload,
    )

    # Generate descriptive name from profile template
    pattern = profile.route_name_pattern or "{output_kind} - {operations}"
    route_name = build_route_name(pattern, name_values, fallback="Универсальный")

    result = BuiltRoute(
        route_sections=route_section_codes,
        excluded_sections=sorted(excluded_codes),
        steps=steps,
        name=route_name,
        signature=signature_from_built_steps(steps),
    )
    if batch is not None:
        batch.built_routes[memo_key] = result
    return result

async def _compute_excluded_sections(
    db: AsyncSession,
    profile_id: int | None,
    source_payload: dict[str, Any] | None,
    product: Product | None,
    cached_rules: list | None = None,
    batch: RouteBuildBatchCache | None = None,
) -> set[str]:
    """Вычислить коды участков которые нужно исключить на основе route_select правил.

    Загружает правила route_select фазы, evaluates conditions,
    и возвращает set[section_code] для exclude_section actions.

    Note: Actions store section_id (int), not section_code (string).
    We need to lookup the Section to get its code.
    """
    all_rules = cached_rules if cached_rules is not None else await load_selection_rules_for_profile(db, profile_id=profile_id)
    select_rules = _load_rules_by_phase(all_rules, "route_select")
    context = build_route_rule_context(source_payload, product)

    # Collect section_ids to exclude
    excluded_ids: set[int] = set()

    for rule in select_rules:
        conditions = list(rule.conditions or [])
        conditions_matched = True
        for condition in conditions:
            from app.services.route_selection import _evaluate_condition_with_diagnostic
            matched, _diagnostic = _evaluate_condition_with_diagnostic(context, condition)
            if not matched:
                conditions_matched = False
                break
        if not conditions_matched:
            continue

        for action in rule.actions or []:
            action_kind = str(action.get("action") or "")
            if action_kind in ("exclude_section", "require_section"):
                section_id = action.get("section_id")
                section_code = action.get("section_code")
                resolved_section_id = section_id

                # Resolve section_code to ID if needed
                if resolved_section_id is None and section_code is not None:
                    if batch is not None:
                        resolved_section_id = batch.section_id_by_code.get(section_code)
                    else:
                        from sqlalchemy import select as sa_select
                        resolved_section_id = await db.scalar(
                            sa_select(Section.id).where(Section.code == section_code).limit(1)
                        )

                if resolved_section_id is not None and action_kind == "exclude_section":
                    excluded_ids.add(int(resolved_section_id))
                    # Note: require_section is handled similarly if needed

    if not excluded_ids:
        return set()

    # Lookup section codes by ID
    if batch is not None:
        return {batch.sections_by_id[sid].code for sid in excluded_ids if sid in batch.sections_by_id}
    sections = (await db.execute(
        select(Section).where(Section.id.in_(excluded_ids))
    )).scalars().all()

    return {s.code for s in sections}


async def _resolve_operations(
    db: AsyncSession,
    profile_id: int | None,
    source_payload: dict[str, Any] | None,
    product: Product | None,
    cached_rules: list | None = None,
) -> dict[tuple[str, str], str]:
    """Вычислить конкретные операции для групп на основе resolve_operations правил.

    Возвращает dict {(section_code, group_code): operation_code}
    """
    all_rules = cached_rules if cached_rules is not None else await load_selection_rules_for_profile(db, profile_id=profile_id)
    resolve_rules = _load_rules_by_phase(all_rules, "resolve_operations")
    context = build_route_rule_context(source_payload, product)

    resolved: dict[tuple[str, str], str] = {}

    for rule in resolve_rules:
        conditions = list(rule.conditions or [])
        conditions_matched = True
        for condition in conditions:
            from app.services.route_selection import _evaluate_condition_with_diagnostic
            matched, _diagnostic = _evaluate_condition_with_diagnostic(context, condition)
            if not matched:
                conditions_matched = False
                break
        if not conditions_matched:
            continue

        for action in rule.actions or []:
            action_kind = str(action.get("action") or "")
            if action_kind == "set_operation":
                section_code = str(action.get("section_code") or "")
                group_code = str(action.get("group_code") or "")
                operation_code = str(action.get("operation_code") or "")
                if section_code and group_code and operation_code:
                    resolved[(section_code, group_code)] = operation_code
            elif action_kind == "set_operation_by_mapping":
                section_code = str(action.get("section_code") or "")
                group_code = str(action.get("group_code") or "")
                lookup_field = str(action.get("lookup_field") or "color")
                mapping = action.get("mapping") or []
                if section_code and group_code and mapping:
                    # Get the actual value from payload
                    actual_value = context.get("payload", {}).get(lookup_field) or ""
                    if isinstance(actual_value, str):
                        actual_lower = actual_value.lower()
                        # Find first matching keyword in mapping
                        for entry in mapping:
                            keyword = str(entry.get("keyword") or "").lower()
                            if keyword and keyword in actual_lower:
                                op_code = str(entry.get("operation_code") or "")
                                if op_code:
                                    resolved[(section_code, group_code)] = op_code
                                    break

    return resolved


def _group_sort_key(
    group_code: str | None,
    ops: list[SectionOperation],
) -> tuple[int, str]:
    """Sort key для групп: sort_order из первой операции, затем group_code."""
    sort_order = ops[0].sort_order if ops else 0
    return (sort_order, group_code or "")


async def _resolve_signatures(
    db: AsyncSession,
    profile_id: int | None,
    source_payload: dict[str, Any] | None,
    product: Product | None,
    included_sections: list[str],
    excluded_sections: set[str],
    cached_rules: list | None = None,
) -> None:
    """Apply resolve_signatures rules to set derived values (output_kind, shot_op) in payload."""
    if source_payload is None:
        return
    all_rules = cached_rules if cached_rules is not None else await load_selection_rules_for_profile(db, profile_id=profile_id)
    signature_rules = _load_rules_by_phase(all_rules, "resolve_signatures")
    if not signature_rules:
        return

    context = build_route_rule_context(source_payload, product)
    context["ctx"]["included_sections"] = included_sections
    context["ctx"]["excluded_sections"] = list(excluded_sections)

    for rule in signature_rules:
        conditions = list(rule.conditions or [])
        conditions_matched = True
        for condition in conditions:
            matched, _diagnostic = _evaluate_condition_with_diagnostic(context, condition)
            if not matched:
                conditions_matched = False
                break
        if not conditions_matched:
            continue

        for action in rule.actions or []:
            action_kind = str(action.get("action") or "")
            if action_kind == "set_field":
                path = str(action.get("path") or "")
                value = action.get("value")
                if path.startswith("payload."):
                    field = path[len("payload."):]
                    source_payload[field] = value

async def _resolve_operation_names(
    db: AsyncSession,
    resolved_ops: dict[tuple[str, str], str],
    included_section_codes: list[str],
    name_by_code: dict[str, str] | None = None,
) -> dict[tuple[str, str], str]:
    """Look up operation names from SectionOperation for resolved ops.

    Returns:
        {(section_code, group_code): operation_name} for each resolved op.
    """
    op_codes = list(resolved_ops.values())
    if not op_codes:
        return {}

    if name_by_code is None:
        rows = (await db.execute(
            select(SectionOperation)
            .where(SectionOperation.operation_code.in_(op_codes))
        )).scalars().all()
        name_by_code = {r.operation_code: r.operation_name for r in rows}

    result: dict[tuple[str, str], str] = {}
    for (section_code, group_code), op_code in resolved_ops.items():
        result[(section_code, group_code)] = name_by_code.get(op_code, "")

    return result


# Mapping from template variable to (section_code, group_code) in resolved_names.
# This is the only place that knows which operations feed which name slots.
_NAME_VAR_MAPPING: dict[str, tuple[str, str]] = {
    "press_op": ("PRESSING", "PRESSING"),
    "drill_op": ("DRILLING", "DRILLING"),
    # Цвет — профильный слот (#499): `_assemble_name_values` подменяет участок
    # на ANODIZING или LAMINATION в зависимости от состава маршрута. Значение
    # здесь — дефолт для маршрутов с анодированием (packaging_map_rp), чтобы
    # проверка слотов по канону видела существующую группу.
    "color": ("ANODIZING", "ANODIZING"),
    "pack_op": ("ANODIZING", "PACK"),
    # Упаковка и резка различают строки плана между собой (#226): без их
    # слотов две сборки, различающиеся только этими операциями, делили одно
    # имя маршрута — импорт видел в них конфликт сигнатур (#214). Слоты
    # адресуют базовые группы участков: правило выбирает операцию в них
    # (set_operation с operation_code вида PACK_GLUE / SAW_2700), поэтому
    # значение слота — имя операции, а не код группы.
    "packing_op": ("PACKING", "PACKING"),
    "saw_op": ("SAWING", "SAWING"),
}

#: Участки, с которых `{color}` берёт операцию цвета: анодирование важнее
#: ламинации. Отдельной `{decor}` нет — это тот же цвет.
_COLOR_SECTION_PRIORITY: tuple[str, ...] = ("ANODIZING", "LAMINATION")


def _resolve_color_section(included_sections: list[str]) -> str | None:
    """Участок, дающий слот `{color}`; ``None`` — в маршруте нет цвета."""
    for section_code in _COLOR_SECTION_PRIORITY:
        if section_code in included_sections:
            return section_code
    return None


def _assemble_name_values(
    resolved_names: dict[tuple[str, str], str],
    included_sections: list[str],
    payload: dict | None,
) -> dict[str, str]:
    """Assemble template variables for route name from resolved names and payload.

    Payload fields (output_kind, shot_op) are set by resolve_signatures rules.
    Operation display names come from resolved_names via _NAME_VAR_MAPPING.
    """
    payload = payload or {}
    values: dict[str, str] = {}

    # Payload-driven values (set by resolve_signatures seed rules)
    values["output_kind"] = payload.get("output_kind") or ""
    values["shot_op"] = payload.get("shot_op") or ""

    color_section = _resolve_color_section(included_sections)

    # Operation names from resolved_names, gated by section inclusion
    for var_name, (section_code, group_code) in _NAME_VAR_MAPPING.items():
        if var_name == "color":
            # Цвет — профильный слот (#499): анодирование или ламинация.
            values["color"] = (
                resolved_names.get((color_section, color_section), "")
                if color_section is not None
                else ""
            )
            continue
        if section_code in included_sections:
            values[var_name] = resolved_names.get((section_code, group_code), "")
        else:
            values[var_name] = ""

    # Composite "operations" for default pattern
    ops_parts = [v for k, v in values.items() if k in ("press_op", "drill_op", "color") and v]
    values["operations"] = " - ".join(ops_parts)

    return values


async def build_route_steps_for_release(
    db: AsyncSession,
    profile: RouteRuleProfile,
    source_payload: dict[str, Any] | None = None,
    position: PlanPosition | None = None,
) -> list[dict]:
    """Собрать шаги маршрута в формате для route_snapshot."""
    route = await build_route_from_profile(db, profile, source_payload, position)
    if route.error:
        raise ValueError(f"route_build_error: {route.error}")

    return [
        {
            "sequence": step.sequence,
            "section_id": step.section_id,
            "section_code": step.section_code,
            "section_name": step.section_name,
            "section_type": step.section_type,
            "group_code": step.group_code,
            "group_name": step.group_name,
            "operation_code": step.operation_code,
            "operation_name": step.operation_name,
            "is_significant": step.is_significant,
            "is_final": step.is_final,

        }
        for step in route.steps
    ]
