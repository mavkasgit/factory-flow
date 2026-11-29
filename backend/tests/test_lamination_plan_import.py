"""План ламинации (#500): маршрут участка и операции строки.

Покрывает правила профиля ``lamination_plan`` на реальном пути импорта
(``preview_excel_sheet`` / ``create_excel_import_change_set``):

1. ГП: ламинация → сверловка → пила по длине → упаковка;
2. П/ф: без сверловки, пилы и упаковки;
3. пустой ``output_kind`` трактуется как ГП (маршрут с пилой и упаковкой);
4. ``normalize_hanger_quantity=False``: количество не округляется до подвеса
   и предупреждения ``hanger_quantity_not_set`` нет.

Синтетический артикул ``70`` — ламинированный порог с нормальными длинами
900/1350/1800/2700 мм.
"""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO

import pytest
from app.models.import_template import ImportTemplate
from app.models.product import ProcessingFlag, Product, ProductLength, ProductType
from app.models.production_plan import PlanChangeItem, ProductionPlan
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
from app.seeds.sections import SECTION_OPS, SECTIONS_DATA
from app.seeds.seeders.selection_rules_seeder import seed_selection_rules
from app.seeds.selection_rules import SELECTION_RULES
from app.services.plan_import_service import (
    create_excel_import_change_set,
    preview_excel_sheet,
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


def _template_mapping() -> dict:
    for template in IMPORT_TEMPLATES:
        if template["code"] == TEMPLATE_CODE:
            return template["column_mapping"]
    raise AssertionError(f"шаблон {TEMPLATE_CODE} не найден в сидах")


def _profile_seed() -> dict:
    for profile in ROUTE_RULE_PROFILES:
        if profile["code"] == PROFILE_CODE:
            return profile
    raise AssertionError(f"профиль {PROFILE_CODE} не найден в сидах")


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
    """Пустой ``output_kind`` — тот же маршрут, что у ГП: пила и упаковка есть."""
    profile = await _seed_profile(session)
    template = await _seed_template(session)
    await _make_product(session)

    item = await _import_row(
        session,
        profile,
        template,
        _row(E="дуб", G=2.7, H="сверловка", K=1.35, L=40, O=""),
    )

    assert not item.errors, f"строка невалидна: {item.errors}"
    after = item.after_data or {}
    sections, operations = await _route_composition(session, after["route_id"])

    assert sections == GP_SECTIONS
    assert operations[:3] == ["LAM_017", "DRILL", "SAW_1350"], operations


# ─── 4. Подвесы отключены ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_hanger_normalization_off_keeps_file_quantity(session) -> None:
    """``normalize_hanger_quantity=False``: количество из файла не округляется."""
    profile = await _seed_profile(session)
    await _make_product(session, quantity_per_hanger=7)

    result = await preview_excel_sheet(
        session,
        filename="План ламинации.xlsx",
        content=_workbook([_row(E="дуб", G=2.7, H="сверловка", K=0.9, L=100, O="ГП")]),
        column_mapping=_template_mapping(),
        rule_profile_id=profile.id,
        normalize_hanger_quantity=False,
    )

    item = next(
        candidate for candidate in result["items"] if candidate["source_sku"] == SKU
    )
    after = item["after_data"]
    assert Decimal(after["quantity"]) == Decimal(100), (
        "количество не должно округляться до кратности подвеса"
    )
    assert after["quantity_per_hanger"] == 7, "норма подвеса при этом известна"
    assert not any(
        str(warning).startswith("hanger_quantity_not_set")
        for warning in item["warnings"]
    )
