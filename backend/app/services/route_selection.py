from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import Product
from app.models.route import ProductionRoute, RouteSelectionRule, RouteStage
from app.models.section import Section
from app.services.color_extraction import resolve_payload_color
from app.services.section_ref import SectionRef, load_section_refs

Condition = dict[str, Any]
Action = dict[str, Any]


@dataclass(slots=True)
class RouteCandidateDiagnostic:
    route_id: int
    route_name: str
    section_ids: list[int]
    section_codes: list[str]
    missing_required_section_ids: list[int] = field(default_factory=list)
    excluded_present_section_ids: list[int] = field(default_factory=list)
    extra_controlled_sections_count: int = 0
    matched: bool = False


@dataclass(slots=True)
class RouteSelectionResult:
    route: ProductionRoute | None
    matched_rule_ids: list[int]
    required_section_ids: list[int]
    excluded_section_ids: list[int]
    required_sections: list[dict[str, Any]]
    excluded_sections: list[dict[str, Any]]
    candidate_routes: list[RouteCandidateDiagnostic]
    route_match_reason: str
    route_match_quality: str | None = None
    error: str | None = None
    condition_diagnostics: list[dict[str, Any]] = field(default_factory=list)
    normalize_applied_actions: list[dict[str, Any]] = field(default_factory=list)
    ctx_snapshot: dict[str, Any] = field(default_factory=dict)
    route_select_matched_rule_ids: list[int] = field(default_factory=list)
    resolved_operations: dict[tuple[str, str], str] = field(default_factory=dict)  # (section_code, group_code) -> operation_code
    #: Диагностика строгого матчинга ``set_operation_by_mapping`` (#501):
    #: статус exact/partial/ambiguous/missing, совпавшие ключевые слова и
    #: операции. Пусто у профилей без ``match_mode="strict"``.
    operation_mapping_diagnostics: list[dict[str, Any]] = field(default_factory=list)
@dataclass(slots=True)
class RouteSelectionBatchCache:
    """Межстрочный кэш подбора маршрута (спека §4.1, #163).
    Снимок справочников на время батча: правила профиля, активные маршруты,
    join этапов и участки. Семантика подбора не меняется — только чтение,
    один коммит в конце как раньше. Кэш привязан к сессии батча.
    """
    profile_id: int | None
    rules: list[RouteSelectionRule] = field(default_factory=list)
    active_routes: list[ProductionRoute] = field(default_factory=list)
    route_sections: dict[int, list[tuple[int, str]]] = field(default_factory=dict)
    sections_by_id: dict[int, SectionRef] = field(default_factory=dict)
    section_id_by_code: dict[str, int] = field(default_factory=dict)
    controlled_section_ids: frozenset[int] = frozenset()

    def register_created_route(
        self, route: ProductionRoute, section_rows: list[tuple[int, str]]
    ) -> None:
        """Учесть маршрут, созданный внутри батча (динамическая сборка):
        построчные селекты видят его так же, как при живых запросах
        (порядок снимка — как в запросе: по sort_order, id).
        """
        self.route_sections[route.id] = list(section_rows)
        self.active_routes.append(route)
        self.active_routes.sort(key=lambda item: (item.sort_order, item.id))



def build_route_rule_context(source_payload: dict[str, Any] | None, product: Product | None = None) -> dict[str, Any]:
    payload = source_payload or {}
    return {
        "excel": payload.get("raw_columns") or payload.get("raw_excel_row") or {},
        "excel_meta": payload.get("raw_columns_meta") or [],
        "payload": payload,
        "product": _product_context(product),
        "ctx": {},  # mutable context for normalize phase
    }


#: Режимы действия ``set_operation_by_mapping``.
#: ``contains`` — историческое «первое подстрочное совпадение» (другие
#: профили). ``strict`` — таблица цветов ламинации (#501, спека §7.2):
#: «самый длинный матч побеждает», неоднозначность и промах видны.
MAPPING_MATCH_MODE_STRICT = "strict"

MAPPING_STATUS_LEGACY = "legacy"
MAPPING_STATUS_EXACT = "exact"
MAPPING_STATUS_PARTIAL = "partial"
MAPPING_STATUS_AMBIGUOUS = "ambiguous"
MAPPING_STATUS_MISSING = "missing"

#: Статусы строгого матчинга (``legacy`` сюда не входит: его диагностики нет).
STRICT_MAPPING_STATUSES = frozenset(
    {
        MAPPING_STATUS_EXACT,
        MAPPING_STATUS_PARTIAL,
        MAPPING_STATUS_AMBIGUOUS,
        MAPPING_STATUS_MISSING,
    }
)


def normalize_mapping_value(value: Any) -> str:
    """Нормализация значения для матчинга: lower(), ё→е, пробелы, trim.

    Код цвета, отданный Excel числом, теряет ведущие нули (``017`` → ``17``);
    значение целиком из 1–2 цифр дополняется до трёхзначного кода.
    """
    text = "" if value is None else str(value).lower().replace("ё", "е")
    normalized = " ".join(text.split())
    if normalized.isdigit() and len(normalized) <= 2:
        return normalized.zfill(3)
    return normalized


@dataclass(frozen=True, slots=True)
class OperationMappingMatch:
    """Результат подбора операции по ключевым словам маппинга."""

    status: str
    operation_code: str | None = None
    matched_keywords: tuple[str, ...] = ()
    matched_operation_codes: tuple[str, ...] = ()
    normalized_value: str = ""

    def as_diagnostic(
        self, *, section_code: str, group_code: str, lookup_field: str
    ) -> dict[str, Any]:
        return {
            "action": "set_operation_by_mapping",
            "status": self.status,
            "operation_code": self.operation_code,
            "matched": list(self.matched_operation_codes),
            "matched_keywords": list(self.matched_keywords),
            "section_code": section_code,
            "group_code": group_code,
            "lookup_field": lookup_field,
            "normalized_value": self.normalized_value,
        }


def match_operation_by_mapping(
    value: Any,
    mapping: list[Any] | None,
    *,
    match_mode: str | None = None,
) -> OperationMappingMatch:
    """Подобрать операцию по маппингу значения — один движок для обоих путей.

    ``match_mode="strict"`` (спека §7.2): ищем все ключевые слова внутри
    нормализованного значения, отбрасываем те, что являются подстрокой
    другого найденного («дуб» ⊂ «дуб натуральный»), и собираем операции:

    * ``missing`` — ничего не найдено (код операции не возвращается);
    * ``exact`` — значение целиком равно ключевому слову;
    * ``partial`` — ровно один цвет, но в значении есть лишний текст;
    * ``ambiguous`` — найденные слова указывают на разные операции.

    Любой другой режим — прежнее «первое подстрочное совпадение»: поведение
    других профилей не меняется.
    """
    normalized = normalize_mapping_value(value)

    if str(match_mode or "") != MAPPING_MATCH_MODE_STRICT:
        if not isinstance(value, str):
            return OperationMappingMatch(
                status=MAPPING_STATUS_LEGACY, normalized_value=normalized
            )
        actual_lower = value.lower()
        for entry in mapping or []:
            if not isinstance(entry, dict):
                continue
            keyword = str(entry.get("keyword") or "").lower()
            if keyword and keyword in actual_lower:
                operation_code = str(entry.get("operation_code") or "")
                if operation_code:
                    return OperationMappingMatch(
                        status=MAPPING_STATUS_LEGACY,
                        operation_code=operation_code,
                        matched_keywords=(keyword,),
                        matched_operation_codes=(operation_code,),
                        normalized_value=normalized,
                    )
        return OperationMappingMatch(
            status=MAPPING_STATUS_LEGACY, normalized_value=normalized
        )

    # Строгая ветка: нормализованные ключевые слова нужны только ей, legacy
    # работает по сырому значению — лишней работы там нет.
    entries: list[tuple[str, str]] = []
    for entry in mapping or []:
        if not isinstance(entry, dict):
            continue
        keyword = normalize_mapping_value(entry.get("keyword"))
        operation_code = str(entry.get("operation_code") or "")
        if keyword and operation_code:
            entries.append((keyword, operation_code))

    found = [(keyword, code) for keyword, code in entries if keyword in normalized]
    found_keywords = {keyword for keyword, _code in found}
    # «Самый длинный матч побеждает»: короткое слово, входящее в другое
    # найденное, — часть названия, а не отдельный цвет.
    survivors = [
        (keyword, code)
        for keyword, code in found
        if not any(keyword != other and keyword in other for other in found_keywords)
    ]
    matched_keywords = tuple(dict.fromkeys(keyword for keyword, _code in survivors))
    matched_operations = tuple(dict.fromkeys(code for _keyword, code in survivors))

    if not matched_operations:
        return OperationMappingMatch(
            status=MAPPING_STATUS_MISSING,
            matched_keywords=matched_keywords,
            normalized_value=normalized,
        )
    if len(matched_operations) > 1:
        return OperationMappingMatch(
            status=MAPPING_STATUS_AMBIGUOUS,
            matched_keywords=matched_keywords,
            matched_operation_codes=matched_operations,
            normalized_value=normalized,
        )
    return OperationMappingMatch(
        status=(
            MAPPING_STATUS_EXACT
            if normalized in matched_keywords
            else MAPPING_STATUS_PARTIAL
        ),
        operation_code=matched_operations[0],
        matched_keywords=matched_keywords,
        matched_operation_codes=matched_operations,
        normalized_value=normalized,
    )


def _normalize_template_mapping(mapping: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(mapping, dict):
        return {}
    normalized: dict[str, str] = {}
    for key, value in mapping.items():
        key_text = str(key).strip()
        if not key_text:
            continue
        header: str | None = None
        if isinstance(value, dict):
            raw_header = value.get("header")
            if raw_header is not None:
                header = str(raw_header).strip()
        elif value is not None:
            header = str(value).strip()
        if header:
            normalized[key_text] = header
    return normalized


def _set_nested(ctx: dict[str, Any], parts: list[str], value: Any) -> None:
    """Set a value in ctx at the given dotted path."""
    current = ctx
    for part in parts[:-1]:
        if part not in current or not isinstance(current[part], dict):
            current[part] = {}
        current = current[part]
    current[parts[-1]] = value


def _add_to_nested(ctx: dict[str, Any], parts: list[str], value: Any) -> None:
    """Add a value to a list in ctx at the given dotted path, creating the list if needed."""
    current = ctx
    for part in parts[:-1]:
        if part not in current or not isinstance(current[part], dict):
            current[part] = {}
        current = current[part]
    target = current.get(parts[-1])
    if target is None:
        current[parts[-1]] = []
    elif not isinstance(target, list):
        current[parts[-1]] = [target]
    current[parts[-1]].append(value)


def _remove_from_nested(ctx: dict[str, Any], parts: list[str], value: Any) -> None:
    """Remove a value from a list in ctx, or delete the key entirely."""
    current = ctx
    for part in parts[:-1]:
        if not isinstance(current, dict) or part not in current:
            return
        current = current[part]
    if not isinstance(current, dict):
        return
    target = current.get(parts[-1])
    if isinstance(target, list) and value in target:
        target.remove(value)
        if not target:
            del current[parts[-1]]
    elif target == value:
        del current[parts[-1]]


def _apply_set_field_from_color_extraction(
    context: dict[str, Any],
    action: Action,
) -> dict[str, Any] | None:
    """Set payload field from color extraction helper (normalize phase)."""
    payload = context.get("payload")
    if not isinstance(payload, dict):
        return None

    target_field = str(action.get("target_field") or "color")
    source_field = str(action.get("source_field") or "source_name")

    current_color = payload.get(target_field)
    if current_color and str(current_color).strip():
        return None

    source_value = payload.get(source_field)
    source_text = str(source_value).strip() if source_value else None
    resolved = resolve_payload_color(None, source_text)
    if not resolved:
        return None

    payload[target_field] = resolved
    return {
        "action": "set_field_from_color_extraction",
        "target_field": target_field,
        "source_field": source_field,
        "value": resolved,
    }


def _apply_dsl_action(ctx: dict[str, Any], action: Action) -> dict[str, Any] | None:
    """Apply a DSL action (set/add/remove) to ctx. Returns diagnostic record or None."""
    path = action.get("path", "")
    if not path.startswith("ctx."):
        return None
    parts = path.split(".")[1:]  # strip "ctx"
    value = action.get("value")
    action_kind = action.get("action", "")
    if action_kind == "set":
        _set_nested(ctx, parts, value)
        return {"action": "set", "path": path, "value": value}
    elif action_kind == "add":
        _add_to_nested(ctx, parts, value)
        return {"action": "add", "path": path, "value": value}
    elif action_kind == "remove":
        _remove_from_nested(ctx, parts, value)
        return {"action": "remove", "path": path, "value": value}
    return None


def _load_rules_by_phase(
    rules: list[RouteSelectionRule],
    phase: str,
) -> list[RouteSelectionRule]:
    """Filter rules by phase. Rules without phase field default to 'route_select'."""
    return [r for r in rules if (r.phase if hasattr(r, "phase") else "route_select") == phase]


def apply_normalize_phase(
    context: dict[str, Any],
    normalize_rules: list[RouteSelectionRule],
) -> list[dict[str, Any]]:
    """Apply normalize-phase rules, mutating context['payload'] and context['ctx'] in place."""
    normalize_applied_actions: list[dict[str, Any]] = []
    for rule in normalize_rules:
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
            if action_kind == "set_field_from_color_extraction":
                result = _apply_set_field_from_color_extraction(context, action)
            else:
                result = _apply_dsl_action(context["ctx"], action)
            if result is not None:
                normalize_applied_actions.append({**result, "rule_id": rule.id, "rule_code": rule.code})
    return normalize_applied_actions


async def apply_normalize_to_payload(
    db: AsyncSession,
    profile_id: int | None,
    source_payload: dict[str, Any] | None,
    product: Product | None = None,
    cached_rules: list[RouteSelectionRule] | None = None,
) -> list[dict[str, Any]]:
    """Run normalize rules against payload (mutates source_payload in place)."""
    if not source_payload:
        return []
    all_rules = cached_rules if cached_rules is not None else await load_selection_rules_for_profile(db, profile_id=profile_id)
    normalize_rules = _load_rules_by_phase(all_rules, "normalize")
    context = build_route_rule_context(source_payload, product)
    return apply_normalize_phase(context, normalize_rules)


async def select_route_for_payload(
    db: AsyncSession,
    source_payload: dict[str, Any] | None,
    product: Product | None = None,
    profile_id: int | None = None,
    template_column_mapping: dict[str, Any] | None = None,
    batch_cache: RouteSelectionBatchCache | None = None,
) -> RouteSelectionResult:
    cache = batch_cache if batch_cache is not None and batch_cache.profile_id == profile_id else None
    section_code_map = cache.section_id_by_code if cache is not None else None
    context = build_route_rule_context(source_payload, product)
    normalized_mapping = _normalize_template_mapping(template_column_mapping)
    if normalized_mapping:
        context["template_mapping"] = normalized_mapping
    all_rules = cache.rules if cache is not None else await load_selection_rules_for_profile(db, profile_id=profile_id)

    # Phase 1: normalize — apply set/add/remove actions to ctx
    normalize_rules = _load_rules_by_phase(all_rules, "normalize")
    normalize_applied_actions = apply_normalize_phase(context, normalize_rules)

    ctx = context["ctx"]

    # Phase 2: route_select — evaluate rules and collect section constraints
    select_rules = _load_rules_by_phase(all_rules, "route_select")
    matched_rule_ids: list[int] = []
    route_select_matched_rule_ids: list[int] = []
    required: set[int] = set()
    excluded: set[int] = set()
    controlled: set[int] = set()
    condition_diagnostics: list[dict[str, Any]] = []

    # Collect controlled sections from all rules (for scoring)
    if cache is not None:
        controlled = set(cache.controlled_section_ids)
    else:
        for rule in all_rules:
            for action in rule.actions or []:
                section_id = _int_or_none(action.get("section_id"))
                if section_id is not None:
                    controlled.add(section_id)

    for rule in select_rules:
        actions = list(rule.actions or [])
        for action in actions:
            section_id = _int_or_none(action.get("section_id"))
            if section_id is not None:
                controlled.add(section_id)

        conditions = list(rule.conditions or [])
        conditions_matched = True
        for condition_index, condition in enumerate(conditions):
            matched, diagnostic = _evaluate_condition_with_diagnostic(context, condition)
            diagnostic["rule_id"] = rule.id
            diagnostic["rule_code"] = rule.code
            diagnostic["rule_name"] = rule.name
            diagnostic["rule_priority"] = rule.priority
            diagnostic["condition_index"] = condition_index
            condition_diagnostics.append(diagnostic)
            if not matched:
                conditions_matched = False
        if not conditions_matched:
            continue

        matched_rule_ids.append(rule.id)
        route_select_matched_rule_ids.append(rule.id)
        for action in actions:
            action_kind = str(action.get("action") or "")
            section_id = _int_or_none(action.get("section_id"))
            section_code = action.get("section_code")

            # Resolve section_code to ID if needed
            if section_id is None and section_code is not None:
                section_id = await _section_id_by_code(db, section_code, section_id_by_code=section_code_map)
            
            if action_kind == "require_section" and section_id is not None:
                required.add(section_id)
            elif action_kind == "exclude_section" and section_id is not None:
                excluded.add(section_id)

    # Merge section constraints from ctx (set by normalize phase)
    ctx_required = ctx.get("required_sections")
    ctx_excluded = ctx.get("excluded_sections")
    if isinstance(ctx_required, list):
        required.update(ctx_required)
    if isinstance(ctx_excluded, list):
        excluded.update(ctx_excluded)

    # Phase 3: resolve_operations — determine specific operation codes per group
    resolve_rules = _load_rules_by_phase(all_rules, "resolve_operations")
    resolved_operations: dict[tuple[str, str], str] = {}
    operation_mapping_diagnostics: list[dict[str, Any]] = []
    resolve_required_codes: set[str] = set()
    resolve_excluded_codes: set[str] = set()
    for rule in resolve_rules:
        conditions = list(rule.conditions or [])
        conditions_matched = True
        for condition in conditions:
            matched, _diagnostic = _evaluate_condition_with_diagnostic(context, condition)
            if not matched:
                conditions_matched = False
                break
        if not conditions_matched:
            continue

        matched_rule_ids.append(rule.id)
        for action in rule.actions or []:
            action_kind = str(action.get("action") or "")
            if action_kind == "set_operation":
                section_code = str(action.get("section_code") or "")
                group_code = str(action.get("group_code") or "")
                operation_code = str(action.get("operation_code") or "")
                if section_code and group_code and operation_code:
                    resolved_operations[(section_code, group_code)] = operation_code
            elif action_kind == "set_operation_by_mapping":
                section_code = str(action.get("section_code") or "")
                group_code = str(action.get("group_code") or "")
                lookup_field = str(action.get("lookup_field") or "color")
                mapping = action.get("mapping") or []
                if section_code and group_code and mapping:
                    # Get the actual value from payload
                    actual_value = context.get("payload", {}).get(lookup_field) or ""
                    match = match_operation_by_mapping(
                        actual_value, mapping, match_mode=action.get("match_mode")
                    )
                    if match.status in STRICT_MAPPING_STATUSES:
                        operation_mapping_diagnostics.append(
                            match.as_diagnostic(
                                section_code=section_code,
                                group_code=group_code,
                                lookup_field=lookup_field,
                            )
                        )
                    if match.operation_code:
                        resolved_operations[(section_code, group_code)] = match.operation_code
            elif action_kind == "require_section":
                sc = str(action.get("section_code") or "")
                if sc:
                    resolve_required_codes.add(sc)
            elif action_kind == "exclude_section":
                sc = str(action.get("section_code") or "")
                if sc:
                    resolve_excluded_codes.add(sc)

    # Resolve section codes from resolve_operations phase to IDs
    for code in resolve_required_codes:
        sid = await _section_id_by_code(db, code, section_id_by_code=section_code_map)
        if sid is not None:
            required.add(sid)
    for code in resolve_excluded_codes:
        sid = await _section_id_by_code(db, code, section_id_by_code=section_code_map)
        if sid is not None:
            excluded.add(sid)

    conflict = required & excluded
    if cache is not None:
        wanted = required | excluded
        sections_by_id = {sid: section for sid, section in cache.sections_by_id.items() if sid in wanted}
    else:
        sections_by_id = await _sections_by_id(db, required | excluded)

    if conflict:
        return RouteSelectionResult(
            route=None,
            matched_rule_ids=matched_rule_ids,
            required_section_ids=sorted(required),
            excluded_section_ids=sorted(excluded),
            required_sections=_section_dicts(required, sections_by_id),
            excluded_sections=_section_dicts(excluded, sections_by_id),
            candidate_routes=[],
            route_match_reason="route_rule_conflict",
            error="route_rule_conflict",
            condition_diagnostics=condition_diagnostics,
            normalize_applied_actions=normalize_applied_actions,
            ctx_snapshot=dict(ctx),
            route_select_matched_rule_ids=route_select_matched_rule_ids,
            resolved_operations=resolved_operations,
            operation_mapping_diagnostics=operation_mapping_diagnostics,
        )

    if cache is not None:
        routes = cache.active_routes
        route_sections = cache.route_sections
    else:
        routes = (
            await db.execute(select(ProductionRoute).where(ProductionRoute.is_active.is_(True)).order_by(ProductionRoute.sort_order, ProductionRoute.id))
        ).scalars().all()
        route_sections = await load_route_sections(db, [route.id for route in routes])

    candidates: list[tuple[int, int, int, ProductionRoute, RouteCandidateDiagnostic]] = []
    diagnostics: list[RouteCandidateDiagnostic] = []
    for route in routes:
        section_rows = route_sections.get(route.id, [])
        section_ids = {section_id for section_id, _code in section_rows}
        missing_required = sorted(required - section_ids)
        excluded_present = sorted(excluded & section_ids)
        matched = not missing_required and not excluded_present
        extra_count = len((section_ids & controlled) - required)
        diagnostic = RouteCandidateDiagnostic(
            route_id=route.id,
            route_name=route.name,
            section_ids=[section_id for section_id, _code in section_rows],
            section_codes=[code for _section_id, code in section_rows],
            missing_required_section_ids=missing_required,
            excluded_present_section_ids=excluded_present,
            extra_controlled_sections_count=extra_count,
            matched=matched,
        )
        diagnostics.append(diagnostic)
        if matched:
            candidates.append((extra_count, route.sort_order, route.id, route, diagnostic))

    if not candidates:
        return RouteSelectionResult(
            route=None,
            matched_rule_ids=matched_rule_ids,
            required_section_ids=sorted(required),
            excluded_section_ids=sorted(excluded),
            required_sections=_section_dicts(required, sections_by_id),
            excluded_sections=_section_dicts(excluded, sections_by_id),
            candidate_routes=diagnostics,
            route_match_reason="no_route_candidate",
            error="no_route_candidate",
            condition_diagnostics=condition_diagnostics,
            normalize_applied_actions=normalize_applied_actions,
            ctx_snapshot=dict(ctx),
            route_select_matched_rule_ids=route_select_matched_rule_ids,
            resolved_operations=resolved_operations,
            operation_mapping_diagnostics=operation_mapping_diagnostics,
        )

    extra_count, _sort_order, _route_id, selected, _diagnostic = min(candidates, key=lambda item: (item[0], item[1], item[2]))
    return RouteSelectionResult(
        route=selected,
        matched_rule_ids=matched_rule_ids,
        required_section_ids=sorted(required),
        excluded_section_ids=sorted(excluded),
        required_sections=_section_dicts(required, sections_by_id),
        excluded_sections=_section_dicts(excluded, sections_by_id),
        candidate_routes=diagnostics,
        route_match_reason="selection_rules",
        route_match_quality="exact" if extra_count == 0 else "corrected",
        error=None,
        condition_diagnostics=condition_diagnostics,
        normalize_applied_actions=normalize_applied_actions,
        ctx_snapshot=dict(ctx),
        route_select_matched_rule_ids=route_select_matched_rule_ids,
        resolved_operations=resolved_operations,
        operation_mapping_diagnostics=operation_mapping_diagnostics,
    )


async def load_selection_rules_for_profile(
    db: AsyncSession,
    *,
    profile_id: int | None,
) -> list[RouteSelectionRule]:
    """Load active selection rules with deterministic ordering:
    global rules first, then profile rules; inside each group priority desc, id asc.
    """
    stmt = select(RouteSelectionRule).where(RouteSelectionRule.is_active.is_(True))
    if profile_id is None:
        stmt = stmt.where(RouteSelectionRule.profile_id.is_(None))
    else:
        stmt = stmt.where(
            (RouteSelectionRule.profile_id.is_(None)) | (RouteSelectionRule.profile_id == profile_id)
        )

    rules = (await db.execute(stmt)).scalars().all()
    return sorted(
        rules,
        key=lambda rule: (
            0 if rule.profile_id is None else 1,
            -rule.priority,
            rule.id,
        ),
    )


async def _sections_by_id(
    db: AsyncSession, ids: set[int]
) -> dict[int, SectionRef]:
    """Участки без батч-кэша — тоже колонками (#303): ORM-объект стоил бы
    четырёх запросов (сам Section плюс три связи с lazy="selectin")."""
    if not ids:
        return {}
    return await load_section_refs(db, ids=ids)


async def _section_id_by_code(
    db: AsyncSession, code: str, section_id_by_code: dict[str, int] | None = None
) -> int | None:
    if section_id_by_code is not None:
        return section_id_by_code.get(code)
    section = await db.scalar(select(Section).where(Section.code == code))
    return section.id if section else None


def _route_order_key(route: ProductionRoute) -> tuple[int, int]:
    """Порядок маршрутов подбора — тот же, что раньше давал SQL ORDER BY."""
    return (route.sort_order, route.id)


async def load_route_selection_batch_cache(
    db: AsyncSession,
    profile_id: int | None,
    *,
    routes: list[ProductionRoute] | None = None,
) -> RouteSelectionBatchCache:
    """Однократная загрузка снимка подбора на батч (спека §4.1, #163):
    правила, активные маршруты, join этапов, все участки. 4 запроса вместо
    ~4 на каждую из N строк (3, когда маршруты уже переданы вызывающим).

    ``routes`` — уже прочитанный вызывающим снимок маршрутов (в том числе
    неактивных, как в ``load_position_route_batch_cache``); ``None`` —
    загрузить все маршруты одним запросом. Отбор ``is_active`` и порядок
    ``sort_order, id`` задаются здесь один раз для обоих путей.
    """
    rules = await load_selection_rules_for_profile(db, profile_id=profile_id)
    if routes is None:
        routes = (await db.execute(select(ProductionRoute))).scalars().all()
    routes = sorted(
        (route for route in routes if route.is_active), key=_route_order_key
    )
    route_sections = await load_route_sections(db, [route.id for route in routes])
    sections_by_id = await load_section_refs(db)
    controlled = {
        section_id
        for rule in rules
        for action in rule.actions or []
        if (section_id := _int_or_none(action.get("section_id"))) is not None
    }
    return RouteSelectionBatchCache(
        profile_id=profile_id,
        rules=list(rules),
        active_routes=list(routes),
        route_sections=route_sections,
        sections_by_id=sections_by_id,
        section_id_by_code={section.code: section.id for section in sections_by_id.values()},
        controlled_section_ids=frozenset(controlled),
    )


async def load_route_sections(
    db: AsyncSession, route_ids: list[int]
) -> dict[int, list[tuple[int, str]]]:
    """Join этапов маршрутов: route_id -> [(section_id, section_code)].

    Транзитный этап хранит склад в ``storage_section_id`` (секция этапа
    пуста — инвариант БД), поэтому джойним по ``coalesce(section_id,
    storage_section_id)``: складской шаг маршрута так же виден подбору и
    его диагностике, как и цеховой. Иначе маршрут, собранный сидером или
    импортом, терял бы в подборе все складские шаги.
    """
    if not route_ids:
        return {}
    effective_section = func.coalesce(RouteStage.section_id, RouteStage.storage_section_id)
    rows = (
        await db.execute(
            select(RouteStage.route_id, Section.id, Section.code)
            .join(Section, Section.id == effective_section)
            .where(RouteStage.route_id.in_(route_ids))
            .order_by(RouteStage.route_id, RouteStage.sequence)
        )
    ).all()
    result: dict[int, list[tuple[int, str]]] = {}
    for route_id, section_id, section_code in rows:
        result.setdefault(route_id, []).append((section_id, section_code))
    return result


def _section_dicts(
    section_ids: set[int], sections_by_id: dict[int, SectionRef]
) -> list[dict[str, Any]]:
    result = []
    for section_id in sorted(section_ids):
        section = sections_by_id.get(section_id)
        result.append(
            {
                "id": section_id,
                "code": section.code if section else None,
                "name": section.name if section else None,
            }
        )
    return result


def _conditions_match(context: dict[str, Any], conditions: list[Condition]) -> bool:
    return all(_condition_match(context, condition) for condition in conditions)


def _condition_match(context: dict[str, Any], condition: Condition) -> bool:
    matched, _diagnostic = _evaluate_condition_with_diagnostic(context, condition)
    return matched


def _evaluate_condition_with_diagnostic(context: dict[str, Any], condition: Condition) -> tuple[bool, dict[str, Any]]:
    source = str(condition.get("source") or "payload")
    field_path = str(condition.get("field_path") or "")
    operator = str(condition.get("operator") or "equals")
    expected = condition.get("value")
    # `value_from` — ссылка на другое поле того же источника вместо литерала:
    # «выход не равен входу» литералом не выразить, а сравнение двух полей
    # строки плана нужно (рез в размер произвольной длины, #277).
    value_from = condition.get("value_from")
    if value_from:
        expected, _expected_lookup = _lookup_context_value_with_details(
            context, source, str(value_from), condition
        )
    case_sensitive = bool(condition.get("case_sensitive", False))
    actual, lookup = _lookup_context_value_with_details(context, source, field_path, condition)
    diagnostic: dict[str, Any] = {
        "source": source,
        "field_path": field_path,
        "operator": operator,
        "expected": expected,
        "expected_from": str(value_from) if value_from else None,
        "case_sensitive": case_sensitive,
        "actual": actual,
        "resolved_by": lookup.get("resolved_by"),
        "excel_column_index": lookup.get("excel_column_index"),
        "excel_column_letter": lookup.get("excel_column_letter"),
        "excel_header": lookup.get("excel_header"),
        "excel_actual_column_index": lookup.get("excel_actual_column_index"),
        "excel_actual_column_letter": lookup.get("excel_actual_column_letter"),
        "excel_actual_header": lookup.get("excel_actual_header"),
        "excel_header_match": lookup.get("excel_header_match"),
        "issues": list(lookup.get("issues") or []),
    }

    if operator == "empty":
        matched = _is_empty(actual)
        diagnostic["matched"] = matched
        return matched, diagnostic
    if operator == "not_empty":
        matched = not _is_empty(actual)
        diagnostic["matched"] = matched
        return matched, diagnostic

    actual_values = _list_values(actual)
    if operator in {"in", "not_in"}:
        expected_values = _list_values(expected)
        matched = any(_equals(actual_value, expected_value, case_sensitive=case_sensitive) for actual_value in actual_values for expected_value in expected_values)
        result = matched if operator == "in" else not matched
        diagnostic["matched"] = result
        return result, diagnostic

    if operator in {"contains", "not_contains"}:
        matched = any(_contains(actual_value, expected, case_sensitive=case_sensitive) for actual_value in actual_values)
        result = matched if operator == "contains" else not matched
        diagnostic["matched"] = result
        return result, diagnostic

    if operator in {"equals", "not_equals"}:
        matched = any(_equals(actual_value, expected, case_sensitive=case_sensitive) for actual_value in actual_values)
        result = matched if operator == "equals" else not matched
        diagnostic["matched"] = result
        return result, diagnostic

    if operator == "regex":
        flags = 0 if case_sensitive else re.IGNORECASE
        pattern = "" if expected is None else str(expected)
        try:
            matched = any(re.search(pattern, "" if value is None else str(value), flags=flags) is not None for value in actual_values)
            diagnostic["matched"] = matched
            return matched, diagnostic
        except re.error:
            diagnostic["matched"] = False
            diagnostic["issues"] = [*diagnostic["issues"], "regex_error"]
            return False, diagnostic

    diagnostic["matched"] = False
    return False, diagnostic


def _lookup_context_value(context: dict[str, Any], source: str, field_path: str) -> Any:
    value, _details = _lookup_context_value_with_details(context, source, field_path, {})
    return value


def _lookup_context_value_with_details(
    context: dict[str, Any],
    source: str,
    field_path: str,
    condition: Condition | None,
) -> tuple[Any, dict[str, Any]]:
    if source == "ctx":
        root = context.get("ctx") or {}
        current: Any = root
        for part in field_path.split("."):
            if not part:
                continue
            if isinstance(current, dict):
                current = current.get(part)
            elif isinstance(current, list) and part.isdigit():
                index = int(part)
                current = current[index] if 0 <= index < len(current) else None
            else:
                return None, {"resolved_by": "path"}
        return current, {"resolved_by": "path"}

    if source == "excel":
        return _lookup_excel_context_value(context, field_path, condition or {})

    root = context.get(source) or {}
    current: Any = root
    for part in field_path.split("."):
        if not part:
            continue
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if 0 <= index < len(current) else None
        else:
            return None, {"resolved_by": "path"}
    return current, {"resolved_by": "path"}


def _list_values(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, (tuple, set)):
        return list(value)
    if isinstance(value, str) and "," in value:
        return [part.strip() for part in value.split(",")]
    return [value]


def _equals(actual: Any, expected: Any, *, case_sensitive: bool) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return _bool_or_raw(actual) == _bool_or_raw(expected)
    actual_text = _normalize_text(actual, case_sensitive=case_sensitive)
    expected_text = _normalize_text(expected, case_sensitive=case_sensitive)
    return actual_text == expected_text


def _contains(actual: Any, expected: Any, *, case_sensitive: bool) -> bool:
    actual_text = _normalize_text(actual, case_sensitive=case_sensitive)
    expected_text = _normalize_text(expected, case_sensitive=case_sensitive)
    return expected_text in actual_text


def _normalize_text(value: Any, *, case_sensitive: bool) -> str:
    text = "" if value is None else str(value).strip()
    return text if case_sensitive else text.lower()


def _normalize_key(value: str) -> str:
    return " ".join(value.strip().lower().split())


def _lookup_excel_context_value(
    context: dict[str, Any],
    field_path: str,
    condition: Condition,
) -> tuple[Any, dict[str, Any]]:
    root = context.get("excel") or {}
    excel_meta = context.get("excel_meta") or []
    template_mapping = context.get("template_mapping") or {}

    field_path_normalized = _normalize_key(field_path) if field_path else ""
    requested_index = _int_or_none(condition.get("excel_column_index"))
    requested_letter = str(condition.get("excel_column_letter") or "").strip()
    expected_header = str(condition.get("excel_header") or "").strip()
    expected_header_normalized = _normalize_key(expected_header) if expected_header else ""

    details: dict[str, Any] = {
        "resolved_by": "header",
        "excel_column_index": requested_index,
        "excel_column_letter": requested_letter or None,
        "excel_header": expected_header or None,
        "excel_actual_column_index": None,
        "excel_actual_column_letter": None,
        "excel_actual_header": None,
        "excel_header_match": None,
        "issues": [],
    }

    # 0) Resolve field_path through template column mapping (system_key → header_name)
    if template_mapping and field_path in template_mapping:
        mapped_header = template_mapping[field_path]
        if isinstance(root, dict) and mapped_header in root:
            details["resolved_by"] = "template_mapping"
            details["excel_actual_header"] = mapped_header
            return root[mapped_header], details
        # Try normalized match
        mapped_normalized = _normalize_key(mapped_header)
        if isinstance(root, dict):
            for key, value in root.items():
                if _normalize_key(str(key)) == mapped_normalized:
                    details["resolved_by"] = "template_mapping"
                    details["excel_actual_header"] = str(key)
                    return value, details

    # 1) Prefer explicit column index binding.
    if requested_index is not None and isinstance(excel_meta, list):
        index_match = next(
            (
                column
                for column in excel_meta
                if _int_or_none(column.get("index")) == requested_index
            ),
            None,
        )
        if index_match is not None:
            actual_header = str(index_match.get("header") or "")
            details["excel_actual_column_index"] = _int_or_none(index_match.get("index"))
            details["excel_actual_column_letter"] = str(index_match.get("letter") or "") or None
            details["excel_actual_header"] = actual_header or None
            header_match = True
            if expected_header_normalized:
                header_match = _normalize_key(actual_header) == expected_header_normalized
            details["excel_header_match"] = header_match
            if not header_match:
                details["issues"] = [*details["issues"], "excel_header_mismatch"]
            if header_match:
                details["resolved_by"] = "index"
                return index_match.get("value"), details
        else:
            details["issues"] = [*details["issues"], "excel_column_missing"]

    # 2) Backward-compatible fallback by exact/normalized header (field_path).
    if isinstance(root, dict) and field_path in root:
        details["resolved_by"] = "header" if requested_index is None else "header_fallback"
        return root[field_path], details

    if isinstance(root, dict) and field_path_normalized:
        for key, value in root.items():
            if _normalize_key(str(key)) == field_path_normalized:
                details["resolved_by"] = "header" if requested_index is None else "header_fallback"
                return value, details

    # 3) Fallback by explicit excel_header when provided.
    if isinstance(root, dict) and expected_header:
        if expected_header in root:
            details["resolved_by"] = "explicit_header"
            return root[expected_header], details
        for key, value in root.items():
            if _normalize_key(str(key)) == expected_header_normalized:
                details["resolved_by"] = "explicit_header"
                return value, details

    if requested_index is not None:
        details["issues"] = [*details["issues"], "excel_fallback_not_found"]
    return None, details


def _bool_or_raw(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "да"}:
            return True
        if lowered in {"false", "0", "no", "нет"}:
            return False
    return value


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _int_or_none(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _product_flag_codes(product: Product) -> set[str]:
    """Extract processing flag codes from product.

    Requires the ``processing_flags`` relationship to be eagerly loaded
    (via selectinload). Returns empty set if not loaded.
    """
    from sqlalchemy import inspect as sa_inspect

    state = sa_inspect(product)
    if "processing_flags" in state.unloaded:
        return set()
    return {f.code for f in product.processing_flags}


def _product_is_paired(product: Product) -> bool:
    """Выведенный флаг пар (ADR-0023, #146) без обращения к лоадеру.

    ``is_paired_profile`` — column_property (EXISTS по product_pairs): у
    только что созданного (flush без refresh) объекта значения нет, а его
    чтение в async подняло бы лоадер (MissingGreenlet). Читаем из
    загруженного состояния; отсутствует → False — новый артикул не может
    уже состоять в паре.
    """
    from sqlalchemy import inspect as sa_inspect

    return bool(sa_inspect(product).dict.get("is_paired_profile", False))


#: Откуда берётся каждое поле ``product`` в контексте правил подбора: ключ
#: контекста → поле карточки (или выведенный флаг). Контракт с точками
#: инвалидации материализованного маршрута (#548): правка карточки пересчитывает
#: «Маршрут» только по этим полям (`api/routes/products.py`), поэтому новый
#: ключ контекста обязан попасть и сюда, и в `ROUTING_PRODUCT_FIELDS` — иначе
#: правило прочитает поле, которого точки инвалидации не знают.
PRODUCT_CONTEXT_FIELD_SOURCES: dict[str, str] = {
    "id": "id",
    "sku": "sku",
    "name": "name",
    "type": "type",
    "is_active": "is_active",
    "profile_type": "profile_type",
    "alloy": "alloy",
    "color": "color",
    "anod_type": "anod_type",
    "skip_shot_blast": "processing_flag_codes",
    "is_laminated": "processing_flag_codes",
    "is_catalog_item": "is_catalog_item",
    # Выведенный флаг пар (ADR-0023): в правку карточки не входит, меняется
    # через `product_pairs` — оттуда же и пересчёт.
    "is_paired_profile": "is_paired_profile",
}

#: Поля карточки, которые читает резолв маршрута. Живёт здесь, рядом с
#: контекстом правил, а не в ручке: список выводится из
#: `PRODUCT_CONTEXT_FIELD_SOURCES`, и сторож в тестах падает, если резолвер
#: прочитал поле, которого в наборе нет.
ROUTING_PRODUCT_FIELDS = frozenset(PRODUCT_CONTEXT_FIELD_SOURCES.values())


def _product_context(product: Product | None) -> dict[str, Any]:
    if product is None:
        return {}
    flag_codes = _product_flag_codes(product)
    return {
        "id": product.id,
        "sku": product.sku,
        "name": product.name,
        "type": product.type.value if hasattr(product.type, "value") else product.type,
        "is_active": product.is_active,
        "profile_type": product.profile_type,
        "alloy": product.alloy,
        "color": product.color,
        "anod_type": product.anod_type,
        "skip_shot_blast": "skip_shot_blast" in flag_codes,
        "is_laminated": "is_laminated" in flag_codes,
        "is_catalog_item": product.is_catalog_item,
        "is_paired_profile": _product_is_paired(product),
    }
