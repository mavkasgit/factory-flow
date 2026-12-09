"""Реестр канона: сборка + валидация PlantConfig из RAW-данных (ADR-0004).

build_plant_config() — единственная точка конструирования.
Вызывается в lifespan FastAPI, в session-scoped fixture, в CI-скрипте.
"""

from __future__ import annotations

from app.seeds.canon.models import (
    ColorsCanon,
    ColorToken,
    DisplayCanon,
    HangerRoundingRule,
    LabelsCanon,
    OperationDef,
    PlantConfig,
    ProcessingFlags,
    ProductionCanon,
    QualityCanon,
    RolesCanon,
    RouteRuleProfileDef,
    RoutingCanon,
    SectionDef,
    SelectionRuleDef,
    SPGDef,
    TransformingOpRef,
)


def build_plant_config() -> PlantConfig:
    """Собирает и валидирует PlantConfig из RAW-данных завода.

    Импортирует dict-литералы из authoring-модулей (app/seeds/*.py,
    включая sections.py) и конвертирует в typed-модели, затем запускает
    cross-ref проверки. Объект не может существовать в невалидном виде.

    Raises:
        pydantic.ValidationError: при нарушении формы данных.
        ValueError: при нарушении cross-ref правил.
    """
    # RAW-данные (dict-литералы, authoring format)
    from app.seeds.import_templates import IMPORT_TEMPLATES
    from app.seeds.plant_policies import (
        COLOR_TOKENS,
        HANGER_ROUNDING_RULE,
        PAIRED_PROCESSING_VALUE,
        STANDARD_PROCESSING_VALUE,
        VALIDATION_ERROR_MESSAGES,
    )
    from app.seeds.route_rule_profiles import ROUTE_RULE_PROFILES
    from app.seeds.sections import (
        SECTION_OPS,
        SECTIONS_DATA,
        TRANSFORMING_SECTION_OPS,
    )
    from app.seeds.selection_rules import SELECTION_RULES
    from app.seeds.spgs import SPGS_DATA

    # Конвертация в typed-модели
    color_tokens = [ColorToken.model_validate(d) for d in COLOR_TOKENS]
    hanger_rounding = HangerRoundingRule.model_validate(HANGER_ROUNDING_RULE)
    processing_flags = ProcessingFlags(
        paired=PAIRED_PROCESSING_VALUE,
        standard=STANDARD_PROCESSING_VALUE,
    )
    sections = [SectionDef.model_validate(d) for d in SECTIONS_DATA]
    ops = _convert_section_ops(SECTION_OPS)
    transforming_ops = [
        TransformingOpRef(section_code=sc, operation_code=oc)
        for sc, oc in TRANSFORMING_SECTION_OPS
    ]

    routing = _build_routing_canon(
        selection_rules=[SelectionRuleDef.model_validate(d) for d in SELECTION_RULES],
        route_rule_profiles=[RouteRuleProfileDef.model_validate(d) for d in ROUTE_RULE_PROFILES],
        spgs=[SPGDef.model_validate(d) for d in SPGS_DATA],
        import_template_codes=[t["code"] for t in IMPORT_TEMPLATES],
        section_codes=[s.code for s in sections],
        ops=ops,
    )

    quality = _build_quality_canon()
    display = _build_display_canon(color_tokens, VALIDATION_ERROR_MESSAGES)

    # Cross-ref валидация
    _validate_no_duplicate_color_tokens(color_tokens)
    _validate_required_fields_non_empty(color_tokens)
    _validate_enum_validity(hanger_rounding)
    _validate_sections_cross_ref(sections, ops, transforming_ops)

    return PlantConfig(
        production=ProductionCanon(
            hanger_rounding=hanger_rounding,
            processing_flags=processing_flags,
            sections=sections,
            ops=ops,
            transforming_ops=transforming_ops,
        ),
        routing=routing,
        quality=quality,
        display=display,
    )


def _build_display_canon(
    color_tokens: list[ColorToken],
    error_messages: dict[str, str],
) -> DisplayCanon:
    """Собирает DisplayCanon (лейблы, роли) и проверяет cross-ref правила 2, 3, 6."""
    from app.models.user import UserRole
    from app.seeds.canon.display_data import (
        ACTION_JOURNAL_LABELS,
        ACTION_LABELS,
        BACKUP_STAGE_LABELS,
        BACKUP_STORAGE_LABELS,
        BACKUP_TYPE_LABELS,
        BULK_STATUS_LABELS,
        ERROR_PHRASE_TRANSLATIONS,
        FILTER_SHORT_LABELS,
        GROUPING_CRITERION_LABELS,
        OUTPUT_KIND_LABELS,
        PRINT_COLUMN_LABELS,
        PRODUCT_TYPE_LABELS,
        QUALITY_STATE_LABELS,
        ROLE_DEFS,
        RULE_OPERATOR_LABELS,
        RULE_PHASE_LABELS,
        RULE_SOURCE_LABELS,
        SECTION_TYPE_LABELS,
        STAGE_STATUS_LABELS,
        STATUS_LABELS,
        STOCK_REASON_LABELS,
        TASK_STATUS_LABELS,
        VALIDATION_LABELS,
        WARNING_LABELS,
    )

    role_codes = [r.code.value for r in ROLE_DEFS]
    _validate_unique_codes(role_codes, "role")
    valid_role_codes = {role.value for role in UserRole}
    for role in ROLE_DEFS:
        if role.code.value not in valid_role_codes:
            raise ValueError(f"Unknown role code: {role.code!r}")
        if not role.label.strip():
            raise ValueError(f"Role '{role.code}' has blank label")

    return DisplayCanon(
        colors=ColorsCanon(tokens=color_tokens),
        labels=LabelsCanon(
            error_messages=dict(error_messages),
            status_labels=dict(STATUS_LABELS),
            output_kind_labels=dict(OUTPUT_KIND_LABELS),
            warning_labels=dict(WARNING_LABELS),
            validation_labels=dict(VALIDATION_LABELS),
            task_status_labels=dict(TASK_STATUS_LABELS),
            stage_status_labels=dict(STAGE_STATUS_LABELS),
            bulk_status_labels=dict(BULK_STATUS_LABELS),
            action_labels=dict(ACTION_LABELS),
            error_phrase_translations=dict(ERROR_PHRASE_TRANSLATIONS),
            action_journal_labels=dict(ACTION_JOURNAL_LABELS),
            quality_state_labels=dict(QUALITY_STATE_LABELS),
            stock_reason_labels=dict(STOCK_REASON_LABELS),
            section_type_labels=dict(SECTION_TYPE_LABELS),
            rule_phase_labels=dict(RULE_PHASE_LABELS),
            rule_source_labels=dict(RULE_SOURCE_LABELS),
            rule_operator_labels=dict(RULE_OPERATOR_LABELS),
            backup_storage_labels=dict(BACKUP_STORAGE_LABELS),
            backup_stage_labels=dict(BACKUP_STAGE_LABELS),
            backup_type_labels=dict(BACKUP_TYPE_LABELS),
            product_type_labels=dict(PRODUCT_TYPE_LABELS),
            print_column_labels=dict(PRINT_COLUMN_LABELS),
            grouping_criterion_labels=dict(GROUPING_CRITERION_LABELS),
            filter_short_labels=dict(FILTER_SHORT_LABELS),
        ),
        roles=RolesCanon(roles=ROLE_DEFS),
    )


def _build_quality_canon() -> QualityCanon:
    """Собирает QualityCanon и проверяет cross-ref правила 2, 3, 6."""
    from app.seeds.canon.quality_data import DEFECT_DECISION_MAP, DEFECT_TYPES

    defect_type_codes = [t.code for t in DEFECT_TYPES]
    _validate_unique_codes(defect_type_codes, "defect type")

    # Правило 6: enum-поля (decision key, status, reason) — допустимые значения
    decision_keys = {
        "scrap",
        "rework_current",
        "return_previous",
        "accept_with_deviation",
    }
    statuses = {
        "open",
        "decision_required",
        "rework_task_created",
        "scrapped",
        "returned",
        "accepted_with_deviation",
        "closed",
    }
    reasons = {"complete", "return_to_previous", "scrap", "rework"}
    for decision, entry in DEFECT_DECISION_MAP.mapping.items():
        if decision not in decision_keys:
            raise ValueError(f"Unknown defect decision code: {decision!r}")
        if entry.status not in statuses:
            raise ValueError(
                f"Defect decision '{decision}' maps to unknown status {entry.status!r}"
            )
        if entry.reason is not None and entry.reason not in reasons:
            raise ValueError(
                f"Defect decision '{decision}' maps to unknown reason {entry.reason!r}"
            )
        # Правило 3: обязательные поля не пустые
        if not entry.status.strip():
            raise ValueError(f"Defect decision '{decision}' has blank status")

    return QualityCanon(
        defect_decision_map=DEFECT_DECISION_MAP,
        defect_types=DEFECT_TYPES,
    )


def _build_routing_canon(
    *,
    selection_rules: list[SelectionRuleDef],
    route_rule_profiles: list[RouteRuleProfileDef],
    spgs: list[SPGDef],
    import_template_codes: list[str],
    section_codes: list[str],
    ops: list[OperationDef],
) -> RoutingCanon:
    """Собирает RoutingCanon и проверяет cross-ref правила 1, 2, 5, 6, 7, 9."""
    section_set = set(section_codes)

    # Правило 2: нет дублей code в каждом наборе
    _validate_unique_codes([r.code for r in selection_rules], "selection rule")
    _validate_unique_codes([p.code for p in route_rule_profiles], "route rule profile")
    _validate_unique_codes([s.code for s in spgs], "SPG")

    profile_codes = {p.code for p in route_rule_profiles}
    template_codes = set(import_template_codes)

    # Правило 5: import_template_code в профиле существует в IMPORT_TEMPLATES
    for profile in route_rule_profiles:
        if profile.import_template_code and profile.import_template_code not in template_codes:
            raise ValueError(
                f"Profile '{profile.code}' references unknown import template "
                f"'{profile.import_template_code}'"
            )
        for section_code in profile.route_sections:
            if section_code not in section_set:
                raise ValueError(
                    f"Profile '{profile.code}' references unknown section "
                    f"'{section_code}' in route_sections"
                )

    # Правило 1: profile_code в rules существует в profiles;
    # section_code в actions существует в sections
    for rule in selection_rules:
        if rule.profile_code not in profile_codes:
            raise ValueError(
                f"Selection rule '{rule.code}' references unknown profile "
                f"'{rule.profile_code}'"
            )
        for action in rule.actions:
            section_code = getattr(action, "section_code", None)
            if section_code and section_code not in section_set:
                raise ValueError(
                    f"Selection rule '{rule.code}' action '{action.action}' "
                    f"references unknown section '{section_code}'"
                )

    # Правило 9: group_code в actions существует в операциях участка
    validate_rule_group_codes(selection_rules, ops)

    # SPG: section_codes существуют в sections
    for spg in spgs:
        for section_code in spg.section_codes:
            if section_code not in section_set:
                raise ValueError(
                    f"SPG '{spg.code}' references unknown section '{section_code}'"
                )

    return RoutingCanon(
        selection_rules=selection_rules,
        route_rule_profiles=route_rule_profiles,
        spgs=spgs,
    )

def validate_rule_group_codes(
    selection_rules: list[SelectionRuleDef],
    ops: list[OperationDef],
) -> None:
    """Правило 8: ``group_code`` в действии — это группа операций участка.

    Адресация операции в ``set_operation``/``set_operation_by_mapping`` идёт
    парой ``(section_code, group_code)``. Несуществующая группа не даёт ошибки
    при разборе: правило молча резолвит код в никуда, а шаг маршрута берёт
    первую операцию группы. Позиция годами показывает чужую операцию, поэтому
    опечатку ловим здесь, на сборке канона.
    """
    groups_by_section: dict[str, set[str]] = {}
    for op in ops:
        if op.group_code:
            groups_by_section.setdefault(op.section_code, set()).add(op.group_code)

    for rule in selection_rules:
        for action in rule.actions:
            group_code = getattr(action, "group_code", None)
            section_code = getattr(action, "section_code", None)
            if not group_code or not section_code:
                continue
            if group_code not in groups_by_section.get(section_code, set()):
                raise ValueError(
                    f"Selection rule '{rule.code}' action '{action.action}' "
                    f"references unknown group '{group_code}' in section "
                    f"'{section_code}'"
                )


def _validate_unique_codes(codes: list[str], kind: str) -> None:
    """Правило 2: нет дублей code в наборе."""
    if len(codes) != len(set(codes)):
        seen: set[str] = set()
        for code in codes:
            if code in seen:
                raise ValueError(f"Duplicate {kind} code: {code!r}")
            seen.add(code)


def _convert_section_ops(
    raw: dict[str, list[tuple]],
) -> list[OperationDef]:
    """Конвертирует tuple-based SECTION_OPS в typed OperationDef."""
    result: list[OperationDef] = []
    for section_code, ops_list in raw.items():
        for tup in ops_list:
            (
                group_code,
                group_name,
                sort_order,
                op_code,
                op_name,
                is_sig,
                icon,
                icon_color,
                resolver_type,
                resolver_config,
                operation_type,
            ) = tup
            result.append(
                OperationDef(
                    section_code=section_code,
                    group_code=group_code,
                    group_name=group_name,
                    sort_order=sort_order,
                    operation_code=op_code,
                    operation_name=op_name,
                    is_significant=is_sig,
                    icon=icon,
                    icon_color=icon_color,
                    resolver_type=resolver_type,
                    resolver_config=resolver_config or {},
                    operation_type=operation_type,
                )
            )
    return result


# ─── Cross-ref проверки ───────────────────────────────────────────────────────


def _validate_no_duplicate_color_tokens(tokens: list[ColorToken]) -> None:
    """Правило 2: нет дублей code в каждом наборе."""
    seen: set[str] = set()
    for t in tokens:
        if t.token in seen:
            raise ValueError(f"Duplicate color token: {t.token!r}")
        seen.add(t.token)


def _validate_required_fields_non_empty(tokens: list[ColorToken]) -> None:
    """Правило 3: обязательные поля не пустые."""
    for t in tokens:
        if not t.token.strip():
            raise ValueError("ColorToken.token must not be blank")
        if not t.color.strip():
            raise ValueError("ColorToken.color must not be blank")


def _validate_enum_validity(rule: HangerRoundingRule) -> None:
    """Правило 6: enum-поля содержат только допустимые значения."""
    # mode уже валидирован pydantic Literal; здесь — явная проверка для CI
    if rule.mode != "round_up_to_multiple":
        raise ValueError(f"Invalid hanger rounding mode: {rule.mode!r}")


def _validate_sections_cross_ref(
    sections: list[SectionDef],
    ops: list[OperationDef],
    transforming_ops: list[TransformingOpRef],
) -> None:
    """Cross-ref: sections ↔ ops ↔ transforming_ops (правила 1, 2, 4)."""
    section_codes = {s.code for s in sections}

    # Правило 2: нет дублей code в sections
    if len(section_codes) != len(sections):
        raise ValueError("Duplicate section codes detected")

    # Правило 1: все section_code в ops существуют в sections
    for op in ops:
        if op.section_code not in section_codes:
            raise ValueError(
                f"Operation '{op.operation_code}' references unknown "
                f"section '{op.section_code}'"
            )

    # Правило 4: operation_code уникален в рамках section
    seen_ops: set[tuple[str, str]] = set()
    for op in ops:
        if op.operation_code is None:
            continue
        key = (op.section_code, op.operation_code)
        if key in seen_ops:
            raise ValueError(
                f"Duplicate operation_code '{op.operation_code}' "
                f"in section '{op.section_code}'"
            )
        seen_ops.add(key)

    # Правило 1+4: transforming_ops ссылаются на существующие (section, op)
    for ref in transforming_ops:
        if ref.section_code not in section_codes:
            raise ValueError(
                f"TransformingOpRef references unknown section '{ref.section_code}'"
            )
        if (ref.section_code, ref.operation_code) not in seen_ops:
            raise ValueError(
                f"TransformingOpRef references unknown operation "
                f"'{ref.operation_code}' in section '{ref.section_code}'"
            )
