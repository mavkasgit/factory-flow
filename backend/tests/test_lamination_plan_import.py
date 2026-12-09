"""План ламинации (#500, #501): маршрут участка, операции и строгий цвет.

Покрывает правила профиля ``lamination_plan`` на реальном пути импорта
(``preview_excel_sheet`` / ``create_excel_import_change_set``):

1. ГП: ламинация → сверловка → пила по длине → упаковка;
2. П/ф: без сверловки, пилы и упаковки;
3. пустой ``output_kind`` трактуется как ГП (маршрут с пилой и упаковкой);
4. маршрут ламинации без ``ANODIZING``: подвесов нет (ADR-0085) — количество
   в штуках, норма null, предупреждение ``hangers_not_counted``;
5. строгий матчинг цвета (#501): exact/partial/ambiguous/missing, пустая
   колонка, коды строк и одинаковый результат обоих движков.

Синтетический артикул ``70`` — ламинированный порог с нормальными длинами
900/1350/1800/2700 мм.
"""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO

import pytest
from app.models.import_template import ImportTemplate
from app.models.product import ProcessingFlag, Product, ProductLength, ProductType
from app.models.production_plan import (
    PlanChangeItem,
    PlanChangeItemStatus,
    PlanChangeSet,
    PlanPosition,
    ProductionPlan,
)
from app.models.route import (
    RouteOperation,
    RouteRuleProfile,
    RouteStage,
    SectionOperation,
)
from app.models.section import Section
from app.seeds.canon.models import SelectionRuleDef
from app.seeds.import_templates import IMPORT_TEMPLATES
from app.seeds.route_rule_profiles import ROUTE_RULE_PROFILES
from app.seeds.sections import SECTION_OPS, SECTIONS_DATA, TRANSFORMING_SECTION_OPS
from app.seeds.seeders.selection_rules_seeder import seed_selection_rules
from app.seeds.selection_rules import SELECTION_RULES
from app.services.excel_import import parse_factory_plan_workbook
from app.services.plan_import_service import (
    create_excel_import_change_set,
    preview_excel_sheet,
)
from app.services.production_plan_service import apply_change_set
from app.services.route_builder import _resolve_operations
from app.services.route_selection import (
    load_selection_rules_for_profile,
    match_operation_by_mapping,
    select_route_for_payload,
)
from openpyxl import Workbook
from sqlalchemy import select

TEMPLATE_CODE = "plan_lamination"
PROFILE_CODE = "lamination_plan"
SKU = "70"

#: Колонки A..T полной «Упаковочной карты РП» — те же заголовки, что в сиде
#: шаблона ``plan_lamination`` (P — псевдоним «Комментарии», чтобы две колонки
#: «Примечание» не схлопнулись при резолве по заголовкам).
HEADERS = {
    "A": "Артикул",
    "B": "пополнение",
    "C": "Наименование",
    "D": "остатки сырья на КТМ",
    "E": "Цвет",
    "F": "кол-во шт. в 2,7",
    "G": "Длина, м",
    "H": "Пробивка/сверловка",
    "I": "Упаковка",
    "J": "Примечание",
    "K": "Длина после упак, м",
    "L": "кол-во штук готовой продукции",
    "M": "Запад",
    "N": "Восток",
    "O": "Вид конечного продукта",
    "P": "Комментарии",
    "Q": "",
    "R": "",
    "S": "Упаковка в 1,8",
    "T": "Добавить",
}

#: Этапы ГП: сверловка после ламинации, пила и упаковка перед складом.
GP_SECTIONS = [
    "RAW_STOCK",
    "LAMINATION",
    "DRILLING",
    "SAWING",
    "PACKING",
    "FINISHED_STOCK",
    "SHIPMENT",
    "SHIPPED",
]
#: Этапы П/ф: только ламинация, без пилы и упаковки.
PF_SECTIONS = [
    "RAW_STOCK",
    "LAMINATION",
    "FINISHED_STOCK",
    "SHIPMENT",
    "SHIPPED",
]


def _template_mapping(code: str = TEMPLATE_CODE) -> dict:
    for template in IMPORT_TEMPLATES:
        if template["code"] == code:
            return template["column_mapping"]
    raise AssertionError(f"шаблон {code} не найден в сидах")


def _profile_seed() -> dict:
    for profile in ROUTE_RULE_PROFILES:
        if profile["code"] == PROFILE_CODE:
            return profile
    raise AssertionError(f"профиль {PROFILE_CODE} не найден в сидах")


def _color_mapping() -> list[dict]:
    """Маппинг 28 цветов из правила ``lamination_color_operation`` (#500/#505)."""
    for rule in SELECTION_RULES:
        if rule["code"] != "lamination_color_operation":
            continue
        for action in rule["actions"]:
            if action.get("action") == "set_operation_by_mapping":
                return list(action["mapping"])
    raise AssertionError("правило lamination_color_operation с маппингом не найдено")


def _row(**values: object) -> dict:
    row: dict[str, object] = {"A": SKU, "C": "Порог ламинированный 70", "D": 500}
    row.update(values)
    return row


def _workbook(rows: list[dict]) -> bytes:
    """Книга в структуре ``plan_lamination``: три пустые строки, затем шапка."""
    wb = Workbook()
    ws = wb.active
    ws.title = "lamination"
    for _ in range(3):
        ws.append([])
    columns = list(HEADERS)
    ws.append([HEADERS[column] for column in columns])
    for row in rows:
        ws.append([row.get(column) for column in columns])
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


async def _seed_sections(session) -> None:
    """Участки и операции — из сида, а не из ручного дубля справочника."""
    for item in SECTIONS_DATA:
        session.add(
            Section(
                code=item["code"],
                name=item["name"],
                sort_order=item["sort_order"],
                type=item["type"],
                is_output_default=item["is_output_default"],
                is_active=True,
            )
        )
    await session.flush()

    sections = (await session.execute(select(Section))).scalars().all()
    for section in sections:
        for op in SECTION_OPS.get(section.code, []):
            group_code, group_name, sort_order, op_code, op_name, is_sig = op[:6]
            if op_code is None:
                continue
            session.add(
                SectionOperation(
                    section_id=section.id,
                    operation_code=op_code,
                    operation_name=op_name,
                    group_code=group_code,
                    group_name=group_name,
                    sort_order=sort_order,
                    is_significant=is_sig,
                    # #553: маркер резки — из канона, иначе маршрут ламинации
                    # (2,7 → 0,9) выглядит резкой без трансформирующего этапа.
                    transforms_dimensions=(section.code, op_code)
                    in TRANSFORMING_SECTION_OPS,
                )
            )
    await session.flush()


async def _seed_profile(session) -> RouteRuleProfile:
    """Профиль и его правила — из СИДОВ, как в рабочем седе."""
    await _seed_sections(session)
    seed = _profile_seed()
    profile = RouteRuleProfile(
        code=PROFILE_CODE,
        name=seed["name"],
        is_active=True,
        priority=seed["priority"],
        route_name_pattern=seed["route_name_pattern"],
        route_sections=list(seed["route_sections"]),
    )
    session.add(profile)
    await session.flush()

    sections = (await session.execute(select(Section))).scalars().all()
    section_map = {s.code: s for s in sections}
    rules = [
        SelectionRuleDef.model_validate(d)
        for d in SELECTION_RULES
        if d["profile_code"] == PROFILE_CODE
    ]
    assert rules, "правила ламинации в сидах не найдены"
    await seed_selection_rules(session, rules, profile, section_map)
    await session.commit()
    return profile


async def _seed_template(session) -> ImportTemplate:
    template = ImportTemplate(
        code=TEMPLATE_CODE,
        name="План ламинации",
        is_active=True,
        column_mapping=_template_mapping(),
    )
    session.add(template)
    await session.commit()
    return template


async def _make_product(session, *, quantity_per_hanger: int | None = None) -> Product:
    """Ламинированный артикул с четырьмя нормальными длинами."""
    attributes: dict = {}
    if quantity_per_hanger is not None:
        attributes = {
            "hanger_mode": "manual",
            "quantity_per_hanger": {"auto": None, "manual": quantity_per_hanger},
        }
    product = Product(
        sku=SKU,
        name="Порог ламинированный 70",
        type=ProductType.finished_good,
        unit="pcs",
        attributes=attributes,
    )
    product.processing_flags.append(
        ProcessingFlag(code="is_laminated", name="Ламирование")
    )
    session.add(product)
    await session.flush()
    for length_mm in (900, 1350, 1800, 2700):
        session.add(
            ProductLength(
                product_id=product.id,
                length_mm=length_mm,
                is_primary=length_mm == 2700,
            )
        )
    await session.commit()
    return product


async def _import_row(
    session,
    profile: RouteRuleProfile,
    template: ImportTemplate,
    row: dict,
    *,
    normalize_hanger_quantity: bool = True,
) -> PlanChangeItem:
    plan = ProductionPlan(plan_no="LAM-001", name="План ламинации")
    session.add(plan)
    await session.flush()

    result = await create_excel_import_change_set(
        session,
        filename="План ламинации.xlsx",
        content=_workbook([row]),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        production_plan_id=plan.id,
        template_id=template.id,
        column_mapping=_template_mapping(),
        rule_profile_id=profile.id,
        normalize_hanger_quantity=normalize_hanger_quantity,
    )

    items = (
        (
            await session.execute(
                select(PlanChangeItem)
                .where(PlanChangeItem.change_set_id == result["change_set_id"])
                .order_by(PlanChangeItem.id)
            )
        )
        .scalars()
        .all()
    )
    item = next(
        (
            candidate
            for candidate in items
            if candidate.after_data and candidate.after_data["source_sku"] == SKU
        ),
        None,
    )
    assert item is not None, (
        f"строка {SKU} не импортирована: {[i.after_data and i.after_data.get('source_sku') for i in items]}"
    )
    return item


async def _route_composition(session, route_id: int) -> tuple[list[str], list[str]]:
    """Коды участков по порядку этапов и коды операций по порядку."""
    sections = (await session.execute(select(Section))).scalars().all()
    section_by_id = {section.id: section.code for section in sections}

    stages = (
        (
            await session.execute(
                select(RouteStage)
                .where(RouteStage.route_id == route_id)
                .order_by(RouteStage.sequence)
            )
        )
        .scalars()
        .all()
    )
    section_codes = [section_by_id[stage.effective_section_id] for stage in stages]

    operation_rows = (
        (
            await session.execute(
                select(RouteOperation.operation_code)
                .join(RouteStage, RouteStage.id == RouteOperation.route_stage_id)
                .where(RouteStage.route_id == route_id)
                .order_by(RouteStage.sequence, RouteOperation.sequence)
            )
        )
        .scalars()
        .all()
    )
    return section_codes, list(operation_rows)


# ─── 1. ГП ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_gp_row_builds_laminated_drill_saw_pack_route(session) -> None:
    """ГП: RAW → LAMINATION → DRILLING → SAWING → PACKING → склады → отправка."""
    profile = await _seed_profile(session)
    template = await _seed_template(session)
    await _make_product(session)

    item = await _import_row(
        session,
        profile,
        template,
        _row(E="дуб", G=2.7, H="сверловка", K=0.9, L=100, O="ГП"),
    )

    assert not item.errors, f"строка невалидна: {item.errors}"
    after = item.after_data or {}
    assert after["route_id"], "маршрут не собран"

    sections, operations = await _route_composition(session, after["route_id"])
    assert sections == GP_SECTIONS
    assert operations[:3] == ["LAM_017", "DRILL", "SAW_0900"], operations
    assert "PACK" in operations, "упаковка получает дефолт группы"
    assert "Дуб" in after["route_name"]


# ─── 1b. Пила по длине раскроя: правила «вход ≠ выход» (§6.2) ────────────────


@pytest.mark.asyncio
async def test_gp_sawing_1800_for_input_2700_output_1800(session) -> None:
    """Вход 2,7 → выход 1,8 даёт операцию пилы ``SAW_1800``.

    Правило требует input ≠ output: длины 1800/2700 есть у продукта, поэтому
    раскрой на 1,8 м — резка, а не «вход без резки».
    """
    profile = await _seed_profile(session)
    template = await _seed_template(session)
    await _make_product(session)

    item = await _import_row(
        session,
        profile,
        template,
        _row(E="дуб", G=2.7, H="сверловка", K=1.8, L=100, O="ГП"),
    )

    assert not item.errors, f"строка невалидна: {item.errors}"
    after = item.after_data or {}
    sections, operations = await _route_composition(session, after["route_id"])

    assert "SAWING" in sections
    assert operations[:3] == ["LAM_017", "DRILL", "SAW_1800"], operations


@pytest.mark.asyncio
async def test_gp_sawing_2700_for_input_1800_output_2700(session) -> None:
    """Вход 1,8 → выход 2,7 даёт операцию пилы ``SAW_2700``."""
    profile = await _seed_profile(session)
    template = await _seed_template(session)
    await _make_product(session)

    item = await _import_row(
        session,
        profile,
        template,
        _row(E="дуб", G=1.8, H="сверловка", K=2.7, L=100, O="ГП"),
    )

    assert not item.errors, f"строка невалидна: {item.errors}"
    after = item.after_data or {}
    sections, operations = await _route_composition(session, after["route_id"])

    assert "SAWING" in sections
    assert operations[:3] == ["LAM_017", "DRILL", "SAW_2700"], operations


# ─── 2. П/ф ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pf_row_skips_drilling_sawing_and_packing(session) -> None:
    """П/ф: ламинация есть, сверловки, пилы и упаковки в маршруте нет."""
    profile = await _seed_profile(session)
    template = await _seed_template(session)
    await _make_product(session)

    item = await _import_row(
        session,
        profile,
        template,
        _row(E="018", G=1.35, K=1.35, L=50, O="П/ф"),
    )

    assert not item.errors, f"строка невалидна: {item.errors}"
    after = item.after_data or {}
    assert after["route_id"], "маршрут не собран"

    sections, operations = await _route_composition(session, after["route_id"])
    assert sections == PF_SECTIONS
    assert operations == ["LAM_018"], operations
    assert "LAM_018" in after["route_name"] or "Дуб натуральный" in after["route_name"]


# ─── 3. Пустой output_kind ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_empty_output_kind_builds_gp_route(session) -> None:
    """Пустой ``output_kind`` — маршрут как у ГП, но строка с предупреждением."""
    profile = await _seed_profile(session)
    template = await _seed_template(session)
    await _make_product(session)

    item = await _import_row(
        session,
        profile,
        template,
        _row(E="дуб", G=2.7, H="сверловка", K=1.35, L=40, O=""),
        normalize_hanger_quantity=False,
    )

    assert not item.errors, f"строка невалидна: {item.errors}"
    assert "output_kind_not_set" in item.warnings, item.warnings
    after = item.after_data or {}
    sections, operations = await _route_composition(session, after["route_id"])

    assert sections == GP_SECTIONS
    assert operations[:3] == ["LAM_017", "DRILL", "SAW_1350"], operations
    assert "SAWING" in sections and "PACKING" in sections


# ─── 4. Подвесы только на анодировании (ADR-0085) ────────────────────────────


@pytest.mark.asyncio
async def test_lamination_route_has_no_hangers_and_keeps_file_quantity(session) -> None:
    """Маршрут ламинации без ANODIZING: нормы нет, количество — в штуках.

    Даже при включённом округлении (``normalize_hanger_quantity=True``) подвеса
    в маршруте нет: количество из файла не меняется, норма — null, а строка
    несёт предупреждение «подвесы не считаются» (ADR-0085).
    """
    profile = await _seed_profile(session)
    await _make_product(session, quantity_per_hanger=7)

    result = await preview_excel_sheet(
        session,
        filename="План ламинации.xlsx",
        content=_workbook([_row(E="дуб", G=2.7, H="сверловка", K=0.9, L=100, O="ГП")]),
        column_mapping=_template_mapping(),
        rule_profile_id=profile.id,
        normalize_hanger_quantity=True,
    )

    item = next(
        candidate for candidate in result["items"] if candidate["source_sku"] == SKU
    )
    after = item["after_data"]
    assert Decimal(after["quantity"]) == Decimal(100), (
        "количество не должно округляться до кратности подвеса"
    )
    assert after["quantity_per_hanger"] is None, "у маршрута без анодирования нормы нет"
    assert after["hanger_count"] is None
    assert "hangers_not_counted" in item["warnings"], item["warnings"]
    assert not any(
        str(warning).startswith("hanger_quantity_not_set")
        for warning in item["warnings"]
    )


# ─── 5. Колонка «Цвет» — единственный источник для ламинации (спека §7) ─────

#: Токен из канона (``COLOR_TOKENS``): «анодзолото» → цвет «золото».
NAME_WITH_ANOD_TOKEN = "Порог анодзолото 70"


@pytest.mark.asyncio
async def test_lamination_template_does_not_take_color_from_name(session) -> None:
    """Пустая «Цвет» + анод-токен в наименовании — ``color_not_set``.

    Для ``plan_lamination`` колонка «Цвет» — единственный источник (спека
    §7.2.5): fallback по наименованию подставил бы цвет, которого оператор
    не писал, и строгий матчинг промолчал бы.
    """
    profile = await _seed_profile(session)
    template = await _seed_template(session)
    await _make_product(session)

    item = await _import_row(
        session,
        profile,
        template,
        _row(C=NAME_WITH_ANOD_TOKEN, E=None, G=2.7, H="сверловка", K=0.9, L=100, O="ГП"),
        normalize_hanger_quantity=False,
    )

    assert item.errors == ["color_not_set"], item.errors
    assert item.status == PlanChangeItemStatus.invalid


def test_packing_template_still_takes_color_from_name() -> None:
    """Прочие шаблоны не меняются: fallback по наименованию остаётся."""
    content = _workbook(
        [
            _row(C=NAME_WITH_ANOD_TOKEN, G=2.7, H="сверловка", K=0.9, L=100, O="ГП"),
        ]
    )

    parsed = parse_factory_plan_workbook(
        content,
        "Упаковочная карта.xlsx",
        column_mapping=_template_mapping("upakovochnaya_karta_rp"),
    )

    assert parsed.parsed_rows[0].payload["color"] == "золото"


# ─── 6. Строгий матчинг цвета (#501) ─────────────────────────────────────────
#: Группа, которую наполняет правило ``lamination_color_operation``.
LAMINATION_OP = ("LAMINATION", "LAMINATION")


@pytest.mark.parametrize(
    ("color", "status", "operation"),
    [
        ("017", "exact", "LAM_017"),
        ("012", "exact", "LAM_012"),
        ("дуб", "exact", "LAM_017"),
        ("дуб вайт", "exact", "LAM_012"),
        ("графит", "exact", "LAM_314"),
        ("вяз каньон", "exact", "LAM_621"),
        ("дуб натуральный", "exact", "LAM_018"),
        ("ясень белый", "exact", "LAM_409"),
        ("плёнка дуб", "partial", "LAM_017"),
        ("дуб 017", "partial", "LAM_017"),
        ("дуб натуральный 017", "ambiguous", None),
        ("неизвестный", "missing", None),
    ],
)
def test_strict_matcher_table(color: str, status: str, operation: str | None) -> None:
    """Чистая функция матчинга: таблица спеки §7.2 (общий движок, #501)."""
    match = match_operation_by_mapping(
        color, _color_mapping(), match_mode="strict"
    )

    assert match.status == status
    assert match.operation_code == operation
    assert match.normalized_value == " ".join(
        color.lower().replace("ё", "е").split()
    )


def test_strict_matcher_normalizes_case_and_spaces() -> None:
    """Нормализация: lower(), ё→е, схлопывание пробелов, trim."""
    match = match_operation_by_mapping(
        "  ДУБ   НАТУРАЛЬНЫЙ  ", _color_mapping(), match_mode="strict"
    )

    assert match.status == "exact"
    assert match.operation_code == "LAM_018"


@pytest.mark.parametrize(
    ("value", "operation"),
    [(17, "LAM_017"), (13, "LAM_013"), ("17", "LAM_017"), (12, "LAM_012"), (314, "LAM_314"), (621, "LAM_621")],
)
def test_numeric_color_code_restores_leading_zeros(
    value: object, operation: str
) -> None:
    """Excel отдаёт код цвета числом: ``017`` → ``17`` → строка «17».

    Без восстановления ведущих нулей код уходил в ``unknown_color``; значение
    целиком из 1–2 цифр дополняется до трёхзначного кода.
    """
    match = match_operation_by_mapping(value, _color_mapping(), match_mode="strict")

    assert match.status == "exact", match
    assert match.operation_code == operation


def test_phrase_with_number_is_not_a_color_code() -> None:
    """Дополнение нулями не превращает фразу с числом в код цвета."""
    match = match_operation_by_mapping("дуб 17", _color_mapping(), match_mode="strict")

    assert match.status == "partial", match
    assert match.operation_code == "LAM_017"
    assert match.matched_keywords == ("дуб",)


def test_default_match_mode_keeps_first_substring_match() -> None:
    """Другие профили не меняются: без ``match_mode`` — первое подстрочное."""
    legacy = match_operation_by_mapping("дуб натуральный 017", _color_mapping())
    strict = match_operation_by_mapping(
        "дуб натуральный 017", _color_mapping(), match_mode="strict"
    )

    assert legacy.operation_code == "LAM_017"
    assert legacy.status == "legacy"
    assert strict.status == "ambiguous"
    assert strict.operation_code is None


@pytest.mark.parametrize(
    ("color", "status", "operation"),
    [
        ("017", "exact", "LAM_017"),
        ("дуб натуральный", "exact", "LAM_018"),
        ("ясень белый", "exact", "LAM_409"),
        ("плёнка дуб", "partial", "LAM_017"),
        ("дуб 017", "partial", "LAM_017"),
        ("дуб натуральный 017", "ambiguous", None),
        ("неизвестный", "missing", None),
    ],
)
@pytest.mark.asyncio
async def test_strict_matching_is_the_same_in_both_engines(
    session, color: str, status: str, operation: str | None
) -> None:
    """``select_route_for_payload`` и ``_resolve_operations`` дают один результат."""
    profile = await _seed_profile(session)
    rules = await load_selection_rules_for_profile(session, profile_id=profile.id)
    payload = {"color": color}

    builder_ops = await _resolve_operations(
        session, profile.id, payload, None, cached_rules=rules
    )
    selection = await select_route_for_payload(
        session, payload, None, profile_id=profile.id
    )

    assert builder_ops.get(LAMINATION_OP) == operation
    assert selection.resolved_operations.get(LAMINATION_OP) == operation
    diagnostics = [
        diagnostic
        for diagnostic in selection.operation_mapping_diagnostics
        if diagnostic.get("lookup_field") == "color"
    ]
    assert len(diagnostics) == 1, diagnostics
    diagnostic = diagnostics[0]
    assert diagnostic["status"] == status
    assert diagnostic["operation_code"] == operation
    assert diagnostic["section_code"] == "LAMINATION"
    assert diagnostic["group_code"] == "LAMINATION"
    # «Самый длинный матч побеждает»: короткое слово не подменяет длинное.
    if color == "дуб натуральный":
        assert diagnostic["matched_keywords"] == ["дуб натуральный"]
    if color == "ясень белый":
        assert diagnostic["matched_keywords"] == ["ясень белый"]


@pytest.mark.parametrize(
    ("color", "operation", "errors", "warnings", "row_status"),
    [
        ("017", "LAM_017", [], [], PlanChangeItemStatus.pending),
        ("дуб", "LAM_017", [], [], PlanChangeItemStatus.pending),
        ("дуб натуральный", "LAM_018", [], [], PlanChangeItemStatus.pending),
        (
            "плёнка дуб",
            "LAM_017",
            [],
            ["color_partial_match"],
            PlanChangeItemStatus.warning,
        ),
        (
            "дуб 017",
            "LAM_017",
            [],
            ["color_partial_match"],
            PlanChangeItemStatus.warning,
        ),
        (
            "дуб натуральный 017",
            None,
            ["ambiguous_color"],
            [],
            PlanChangeItemStatus.invalid,
        ),
        ("неизвестный", None, ["unknown_color"], [], PlanChangeItemStatus.invalid),
        (None, None, ["color_not_set"], [], PlanChangeItemStatus.invalid),
    ],
)
@pytest.mark.asyncio
async def test_color_value_row_status(
    session, color, operation, errors, warnings, row_status
) -> None:
    """Значение «Цвет» → статус строки импорта → операция ламинации."""
    profile = await _seed_profile(session)
    template = await _seed_template(session)
    await _make_product(session)

    item = await _import_row(
        session,
        profile,
        template,
        _row(E=color, G=2.7, H="сверловка", K=0.9, L=100, O="ГП"),
        normalize_hanger_quantity=False,
    )

    assert item.errors == errors, item.errors
    assert item.warnings == warnings, item.warnings
    assert item.status == row_status
    if errors:
        return

    after = item.after_data or {}
    assert after["route_id"], "маршрут не собран"
    _sections, operations = await _route_composition(session, after["route_id"])
    assert operations[0] == operation, operations


@pytest.mark.parametrize(
    ("color", "error", "expected_operation"),
    [
        ("неизвестный", "unknown_color", None),
        ("дуб натуральный 017", "ambiguous_color", None),
        (None, "color_not_set", None),
        ("017", None, "LAM_017"),
    ],
)
@pytest.mark.asyncio
async def test_preview_route_reflects_color_mapping(
    session, color, error, expected_operation
) -> None:
    """Invalid цвет не показывает дефолт ``LAM_013`` в превью (#501/#504)."""
    profile = await _seed_profile(session)
    template = await _seed_template(session)
    await _make_product(session)

    item = await _import_row(
        session,
        profile,
        template,
        _row(E=color, G=2.7, H="сверловка", K=0.9, L=100, O="ГП"),
        normalize_hanger_quantity=False,
    )

    after = item.after_data or {}
    steps = after.get("route_steps") or []
    operation_codes = [step["operation_code"] for step in steps]

    if error is None:
        assert not item.errors, item.errors
        assert expected_operation in operation_codes, operation_codes
        assert after.get("route_name")
        return

    assert error in item.errors
    assert item.status == PlanChangeItemStatus.invalid
    # Маршрут не собран вовсе: группа без операции иначе взяла бы LAM_013.
    assert steps == [], steps
    assert "LAM_013" not in operation_codes
    assert not after.get("route_name")
    assert after.get("route_source") == "missing"


@pytest.mark.asyncio
async def test_unknown_color_row_creates_no_position_and_no_lam_013(session) -> None:
    """Неизвестный цвет: строка invalid, с применением (skip_invalid) позиции нет."""
    profile = await _seed_profile(session)
    template = await _seed_template(session)
    await _make_product(session)

    item = await _import_row(
        session,
        profile,
        template,
        _row(E="неизвестный", G=2.7, H="сверловка", K=0.9, L=100, O="ГП"),
        normalize_hanger_quantity=False,
    )
    assert item.errors == ["unknown_color"]
    assert item.status == PlanChangeItemStatus.invalid

    change_set = await session.get(PlanChangeSet, item.change_set_id)
    assert change_set is not None
    applied = await apply_change_set(session, change_set.id, skip_invalid=True)
    assert applied["skipped_invalid_positions"] == 1

    positions = (
        (
            await session.execute(
                select(PlanPosition).where(
                    PlanPosition.production_plan_id == change_set.production_plan_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert positions == [], "невалидная строка не должна создавать позицию плана"

    # Позиций нет — значит и применённой операции LAM_013 «Белый» нет.
    applied_operations = [
        operation_code
        for position in positions
        for operation_code in (
            (
                await session.execute(
                    select(RouteOperation.operation_code)
                    .join(RouteStage, RouteStage.id == RouteOperation.route_stage_id)
                    .where(RouteStage.route_id == position.route_id)
                )
            )
            .scalars()
            .all()
        )
    ]
    assert "LAM_013" not in applied_operations

