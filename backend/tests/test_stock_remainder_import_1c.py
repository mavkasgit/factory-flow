"""Разбор выгрузки 1С (ОСВ) в предпросмотре остатков (#458).

Спека: ``docs/stock-import-1c-spec.md`` §5.1–§8, §11, §13.

Проверяют:
- распознавание листа ОСВ по двухстрочной шапке и ручного шаблона;
- пропуск итогов/групповых счетов и строк с пустым количеством;
- матч «код 1С → артикул → группа алиасов», артикул в наименовании, конфликт;
- длину из наименования и приведение к нормальной ``length_mm``;
- метры → штуки, единицы м/шт/прочие;
- автоучасток по шапке листа;
- метадату листов и дополнения ответа предпросмотра.
"""
from __future__ import annotations

from io import BytesIO

import pytest
from app.models import (
    Product,
    Product1CCode,
    Product1CSkipped,
    ProductLength,
    ProductType,
    Section,
)
from app.services.source_names import (
    normalize_source_name,
    register_source_name,
)
from app.stock.import_1c_osv import (
    _lookup_1c_products,
    detect_1c_osv,
    detect_manual_template,
    parse_1c_osv_rows,
    parse_length_from_name,
    parse_pcs_length_from_name,
    parse_remainders_1c_osv,
    resolve_1c_osv_quantities,
    resolve_normal_length,
)
from app.stock.import_service import parse_remainders_excel
from httpx import AsyncClient
from openpyxl import Workbook
from sqlalchemy.ext.asyncio import AsyncSession

# async-тесты помечает pytest-asyncio сам (`asyncio_mode = auto` в pytest.ini):
# модульный маркер вешал бы asyncio на синхронные тесты длины/определения.

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Шапка реальной выгрузки: группа «Конечное сальдо» стоит в колонке 10,
# подзаголовок «Количество» — в той же колонке. Поэтому количество берётся
# из индекса 10, а не из «Начального сальдо» (индекс 4).
OSV_HEADER = (
    "Код",
    "Наименование ТМЦ",
    "Ед. изм.",
    "Цена за ед.",
    "Начальное сальдо",
    None,
    "Оборот по дебету",
    None,
    "Оборот по кредиту",
    None,
    "Конечное сальдо",
    None,
)
OSV_SUBHEADER = (
    None,
    None,
    None,
    None,
    "Количество",
    "Стоимость, руб.",
    "Количество",
    "Стоимость, руб.",
    "Количество",
    "Стоимость, руб.",
    "Количество",
    "Стоимость, руб.",
)

SECTION_HEADER = "Завод КТМ СКЛАД СЫРОЙ"


# ─── Helpers ───────────────────────────────────────────────────────────────────


def _osv_row(
    code: object,
    name: object,
    unit: object,
    quantity: object,
    *,
    start_quantity: object = None,
    debit_quantity: object = None,
    credit_quantity: object = None,
) -> list:
    """Строка ОСВ шириной 12 колонок: количество в «Конечном сальдо» (10)."""
    return [
        code,
        name,
        unit,
        None,
        start_quantity,
        None,
        debit_quantity,
        None,
        credit_quantity,
        None,
        quantity,
        None,
    ]


def _osv_rows(
    data_rows: list[list],
    *,
    header: tuple = OSV_HEADER,
    subheader: tuple = OSV_SUBHEADER,
    section_header: str = SECTION_HEADER,
    title: str = "Оборотно-сальдовая ведомость по счету 10",
) -> list[list]:
    """Семь строк шапки листа, заголовки на 8-й, подзаголовки на 9-й."""
    return [
        [title],
        [],
        [section_header],
        [],
        [],
        [],
        [],
        list(header),
        list(subheader),
        *data_rows,
    ]


def _make_workbook_sheets(
    sheets: list[tuple[str, list[list]]],
) -> BytesIO:
    wb = Workbook()
    # openpyxl всегда создаёт первый лист — переиспользуем его под первый набор,
    # чтобы порядок листов совпадал с порядком в списке.
    for position, (name, rows) in enumerate(sheets):
        ws = wb.active if position == 0 else wb.create_sheet()
        ws.title = name
        for row in rows:
            ws.append(list(row))
    buf = BytesIO()
    wb.save(buf)
    return buf


def _make_osv_workbook(data_rows: list[list]) -> BytesIO:
    return _make_workbook_sheets([("Склад сырой", _osv_rows(data_rows))])


async def _make_product(
    session: AsyncSession,
    sku: str,
    *,
    name: str | None = None,
    aliases: list[str] | None = None,
    lengths: list[tuple[float, float | None, bool]] | None = None,
) -> Product:
    product = Product(
        sku=sku,
        name=name or sku,
        type=ProductType.finished_good,
        unit="pcs",
        is_active=True,
        aliases=list(aliases or []),
    )
    session.add(product)
    await session.flush()
    for length_mm, raw_length_mm, is_primary in lengths or []:
        session.add(
            ProductLength(
                product_id=product.id,
                length_mm=length_mm,
                raw_length_mm=raw_length_mm,
                is_primary=is_primary,
            )
        )
    await session.flush()
    return product


async def _bind_1c_code(
    session: AsyncSession, product: Product, code: str
) -> Product1CCode:
    binding = Product1CCode(product_id=product.id, code=code)
    session.add(binding)
    await session.flush()
    return binding


# ─── Определение и разбор ─────────────────────────────────────────────────────


def test_detect_1c_osv_two_row_header() -> None:
    """Заголовки на 8-й строке, подзаголовки на 9-й, данные с 10-й."""
    rows = _osv_rows([_osv_row("20933", "Кант 2,70м", "м", 10)])

    layout = detect_1c_osv(rows)

    assert layout is not None
    assert layout.header_row_index == 7
    assert layout.data_start_index == 9
    assert layout.code_index == 0
    assert layout.name_index == 1
    assert layout.unit_index == 2
    assert layout.quantity_index == 10
    assert layout.debit_index == 6
    assert layout.credit_index == 8


def test_detect_1c_osv_supports_ostatok_na_konec() -> None:
    """Второе написание группы остатка: «Остаток на конец»."""
    header = (*OSV_HEADER[:10], "Остаток на конец", None)
    rows = _osv_rows([], header=header, subheader=OSV_SUBHEADER)

    layout = detect_1c_osv(rows)

    assert layout is not None
    assert layout.quantity_index == 10


def test_detect_1c_osv_rejects_manual_template() -> None:
    """Ручной шаблон (Артикул | Кол-во) режимом ОСВ не считается."""
    rows = [
        ["Артикул", "Кол-во", "Статус качества", "Операции", "Участок"],
        ["ЮП-2616", 12, "Годный", "", "Склад сырья"],
    ]

    assert detect_1c_osv(rows) is None
    assert detect_manual_template(rows) is True


async def test_parse_osv_skips_totals_group_codes_and_empty_quantities() -> None:
    """Групповые счета и пустые количества не идут; «Итого» — пропуск."""
    rows = _osv_rows([
        _osv_row("10.1", "Сырьё, группа", "м", 500),
        _osv_row("", "Итого:", None, 500),
        _osv_row("20933.0", "Кант 26мм 2,70м (ЮП-2616)", "м", 100),
        _osv_row("20934", "Кант 26мм 2,70м (ЮП-2617)", "м", None),
        _osv_row("20935", "Уголок", "шт", 7),
    ])

    _sheet, _total, items, summary = await parse_remainders_1c_osv(
        _make_workbook_sheets([("Склад сырой", rows)]).getvalue()
    )

    products = [item for item in items if item.source_code]
    assert [item.source_code for item in products] == ["20933", "20935"]
    service = next(item for item in items if item.source_name == "Итого:")
    assert service.status == "skipped"
    assert service.skip_reason == "service_row"
    assert summary.total == 3
    assert summary.skipped == 1
    assert summary.valid == 2
    assert summary.invalid == 0
    assert products[0].source_name == "Кант 26мм 2,70м (ЮП-2616)"
    assert products[0].source_unit == "м"
    assert products[0].source_quantity_m == pytest.approx(100.0)
    assert products[1].source_unit == "шт"
    # До матча артикула нет: sku заполняется только привязкой.
    assert products[0].product_id is None


async def test_parse_osv_empty_name_is_service_row() -> None:
    """Пустое наименование ОСВ — ``skipped/service_row``, а не тихий ``continue``.

    Строка 1С с кодом и количеством, но без названия — групповой счёт/итог:
    оператор должен видеть, что строка разобрана и пропущена, а не искать
    её в файле (спека §5.1).
    """
    rows = _osv_rows([
        _osv_row("10", None, "м", 500),
        _osv_row("20933", "Кант 26мм 2,70м (ЮП-2616)", "м", 100),
    ])

    _sheet, _total, items, summary = await parse_remainders_1c_osv(
        _make_workbook_sheets([("Склад сырой", rows)]).getvalue()
    )

    assert [item.source_code for item in items] == ["10", "20933"]
    service = items[0]
    assert service.status == "skipped"
    assert service.skip_reason == "service_row"
    assert service.errors == []
    assert summary.total == 2
    assert summary.skipped == 1
    assert summary.valid == 1


async def test_parse_osv_takes_quantity_from_final_balance() -> None:
    """Количество — из «Конечного сальдо», а не из «Начального»."""
    rows = _osv_rows([
        _osv_row(
            "20933",
            "Кант 2,70м",
            "м",
            100,
            start_quantity=999,
            debit_quantity=50,
            credit_quantity=20,
        ),
    ])

    _sheet, _total, items, _summary = await parse_remainders_1c_osv(
        _make_workbook_sheets([("Склад сырой", rows)]).getvalue()
    )

    assert len(items) == 1
    assert items[0].source_quantity_m == pytest.approx(100.0)


async def test_parse_osv_zero_balance_with_turnover_is_skipped() -> None:
    """«Порог алюм.» приход = расход: строка видна пропуском, а не ошибкой."""
    rows = _osv_rows([
        _osv_row(
            "33",
            "Порог алюм. 033-01 К 0,9 серебро",
            "шт",
            None,
            debit_quantity=295,
            credit_quantity=295,
        ),
        # Без остатка и без движений — не позиция, в предпросмотр не идёт.
        _osv_row("20934", "Пустая позиция", "шт", None),
        _osv_row("20935", "Уголок 7 шт", "шт", 7),
    ])

    _sheet, _total, items, summary = await parse_remainders_1c_osv(
        _make_workbook_sheets([("Склад сырой", rows)]).getvalue()
    )

    assert [item.source_code for item in items] == ["33", "20935"]
    zero = items[0]
    assert zero.status == "skipped"
    assert zero.errors == []
    assert zero.quantity is None
    assert zero.source_quantity_m is None
    assert zero.skip_reason == "zero_balance"
    assert zero.skip_reason_label == "Нулевой остаток"
    assert zero.skip_note is None
    assert summary.skipped == 1
    assert summary.valid == 1
    assert summary.invalid == 0


async def test_parse_osv_explicit_zero_balance_is_skipped() -> None:
    """Явное ``0`` в «Конечном сальдо» с оборотами — тот же нулевой остаток."""
    rows = _osv_rows([
        _osv_row("38", "Порог алюм. 031-01 Н 1,35 серебро", "шт.", 0,
                 debit_quantity=2, credit_quantity=2),
    ])

    _sheet, _total, items, summary = await parse_remainders_1c_osv(
        _make_workbook_sheets([("Склад сырой", rows)]).getvalue()
    )

    assert items[0].status == "skipped"
    assert items[0].skip_reason_label == "Нулевой остаток"
    assert summary.skipped == 1
    assert summary.invalid == 0


async def test_parse_osv_zero_balance_without_turnover_columns_is_visible() -> None:
    """Нет колонок оборотов — нулевой остаток всё равно виден, а не исчезает."""
    header = ("Код", "Наименование ТМЦ", "Ед. изм.", "Цена за ед.", "Конечное сальдо", None)
    subheader = (None, None, None, None, "Количество", None)
    rows = _osv_rows(
        [["33", "Порог алюм. 033-01 К 0,9 серебро", "шт", 19.7, None, None]],
        header=header,
        subheader=subheader,
    )

    _sheet, _total, items, summary = await parse_remainders_1c_osv(
        _make_workbook_sheets([("Склад сырой", rows)]).getvalue()
    )

    assert items[0].status == "skipped"
    assert items[0].skip_reason == "zero_balance"
    assert summary.skipped == 1
    assert summary.invalid == 0


async def test_parse_osv_canonicalizes_1c_code_without_leading_zeros() -> None:
    """``0000014471`` и ``14471`` — один код номенклатуры (ADR-0077)."""
    rows = _osv_rows([
        _osv_row("0000014471", "Профиль 2,7", "м", 10),
        _osv_row("14471.0", "Профиль 2,7", "м", 5),
    ])

    _sheet, _total, items, _summary = await parse_remainders_1c_osv(
        _make_workbook_sheets([("Склад сырой", rows)]).getvalue()
    )

    assert [item.source_code for item in items] == ["14471", "14471"]


async def test_parse_osv_negative_quantity_is_row_error() -> None:
    """Отрицательное количество — ошибка строки, а не пропуск."""
    rows = _osv_rows([_osv_row("20933", "Кант 2,70м", "м", -5)])

    _sheet, _total, items, summary = await parse_remainders_1c_osv(
        _make_workbook_sheets([("Склад сырой", rows)]).getvalue()
    )

    assert summary.total == 1
    assert items[0].status == "invalid"
    assert "Отрицательный остаток" in items[0].errors


async def test_parse_osv_ignores_extra_length_column() -> None:
    """Лишняя колонка «Длина, м.» не сдвигает количество и не задаёт длину."""
    header = (*OSV_HEADER, "Длина, м.")
    subheader = (*OSV_SUBHEADER, None)
    rows = _osv_rows(
        [_osv_row("20933", "Кант 26мм 2,70м", "м", 100) + [2.7]],
        header=header,
        subheader=subheader,
    )

    _sheet, _total, items, _summary = await parse_remainders_1c_osv(
        _make_workbook_sheets([("Склад сырой", rows)]).getvalue()
    )

    assert len(items) == 1
    assert items[0].source_quantity_m == pytest.approx(100.0)


async def test_parse_remainders_excel_autodetects_osv() -> None:
    """``parse_remainders_excel`` сам выбирает режим ОСВ (ручной путь не меняется)."""
    excel = _make_osv_workbook([
        _osv_row("20933", "Кант 26мм 2,70м", "м", 100),
    ])

    sheet_name, _total, items, _summary = await parse_remainders_excel(
        excel.getvalue()
    )

    assert sheet_name == "Склад сырой"
    assert len(items) == 1
    assert items[0].source_code == "20933"
    assert items[0].sku == ""


# ─── Длина из наименования ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "expected_mm"),
    [
        ("Плинтус 100 мм 2,55м", 2550),
        ("Профиль (ЮП-3098) 2,75м", 2750),
        ("Кант 2,7 м", 2700),
        ("Кант 2.7m", 2700),
        ("Кант 3м", 3000),
        ("Кант L=3,61 м", 3610),
        ("Профиль алюминиевый L=3000", 3000),
        ("Кв. труба 10*10 3,0 алюминий", 3000),
        ("Кант 3,0", 3000),
        ("Кант 2,7", 2700),
        ("2,7", 2700),
        ("Круглая труба 16 мм 2,75", 2750),
        ("Кабель-канал 0,18мм", None),
        ("Уголок 60*32,4", None),
        ("Кант 26мм 20*20*1,5", None),
        ("Крепёж без длины", None),
    ],
)
def test_parse_length_from_name(name: str, expected_mm: int | None) -> None:
    assert parse_length_from_name(name) == expected_mm


@pytest.mark.parametrize(
    ("name", "expected_mm"),
    [
        # Дефисные коды изделий: дробное число внутри кода («09,10») — не длина.
        ("РП-АКП-09,10 (КП5772/АТ-4892/ЮП-3077) 2,7", 2700),
        ("РП-АКП-11,12 (КП5772/АТ-4892/ЮП-3077) 2,7", 2700),
        ("РП-АКП-03,04-15 (ЮП-2011) 2,70", 2700),
    ],
)
def test_parse_length_from_name_ignores_number_inside_hyphenated_code(
    name: str, expected_mm: int | None
) -> None:
    assert parse_length_from_name(name) == expected_mm


@pytest.mark.parametrize(
    ("name", "expected_mm"),
    [
        # Штучные позиции порогов: размер задан буквой К/Н/Т/М (#492).
        ("Порог алюм. 033-01 К 0,9 м.п. серебро", 900),
        ("Порог алюм. 031-012К 0,9 дуб вайт", 900),
        ("Порог алюм. 033-06Н 1,35м шам", 1350),
        ("Порог алюм. 035-02Н 1.35н зол", 1350),
        ("Порог алюм. 031-301Т 1,8 клен северный", 1800),
        # «М», приклеенная к артикулу, — размер, а не единица «м».
        ("Порог алюм. 314-410М 2,7 дуб кантри", 2700),
        ("Порог алюм. 2212-02М 2.7м зол.", 2700),
        # Букв размера нет — это не штучная форма порога.
        ("Профиль (ЮП-3098) 2,75м", None),
        ("РП-АКП-01,02 (КП5179/ АТ-4863) 2,7", None),
        ("Кант 2,7 м", None),
    ],
)
def test_parse_pcs_length_from_name(name: str, expected_mm: int | None) -> None:
    assert parse_pcs_length_from_name(name) == expected_mm


# ─── Нормальная длина ─────────────────────────────────────────────────────────


def _lengths(*rows: tuple[float, float | None, bool]) -> list[ProductLength]:
    return [
        ProductLength(length_mm=length_mm, raw_length_mm=raw, is_primary=primary)
        for length_mm, raw, primary in rows
    ]


def test_resolve_normal_length_exact_length() -> None:
    resolved = resolve_normal_length(2500, _lengths((2500, None, True)))

    assert resolved.length_mm == 2500
    assert resolved.error is None
    assert resolved.warning is None


def test_resolve_normal_length_raw_maps_to_normal_without_warning() -> None:
    """`2,75` из наименования — сырьевая длина 2750 при нормальной 2700."""
    resolved = resolve_normal_length(2750, _lengths((2700, 2750, True)))

    assert resolved.length_mm == 2700
    assert resolved.warning is None


def test_resolve_normal_length_no_exact_match_is_error() -> None:
    """3,0 при карточке 2,7 — не «ближайшая снизу», а ошибка: это разные длины."""
    resolved = resolve_normal_length(3000, _lengths((2700, None, True)))

    assert resolved.length_mm is None
    assert resolved.warning is None
    assert resolved.error == "Длина 3,0 не совпадает с длинами артикула (2,7)"


def test_resolve_normal_length_small_deviation_beyond_allowance_is_error() -> None:
    """2,61 при карточке 2,5 — 110 мм, больше припуска: ошибка, а не подмена."""
    resolved = resolve_normal_length(2610, _lengths((2500, None, True)))

    assert resolved.length_mm is None
    assert resolved.warning is None
    assert resolved.error == "Длина 2,61 не совпадает с длинами артикула (2,5)"


@pytest.mark.parametrize(
    ("written_mm", "rows", "expected_mm"),
    [
        # Сырьевая длина без записи в карточке: заготовка выше нормальной на
        # припуск (≤ 100 мм) — это та же длина, приводится к нормальной.
        (2550, ((2500, None, True),), 2500),
        (2540, ((2500, None, True),), 2500),
        (2760, ((2700, None, True),), 2700),
        # Ближайшая меньшая, а не ближайшая вообще: 2,08 при длинах 2,0 и 3,0.
        (2080, ((2000, None, False), (3000, None, True)), 2000),
        # Объявленная сырьевая длина по-прежнему важнее припуска.
        (2780, ((2700, 2780, True),), 2700),
    ],
)
def test_resolve_normal_length_billet_maps_to_normal(
    written_mm: int,
    rows: tuple[tuple[float, float | None, bool], ...],
    expected_mm: int,
) -> None:
    resolved = resolve_normal_length(written_mm, _lengths(*rows))

    assert resolved.length_mm == expected_mm
    assert resolved.warning is None
    assert resolved.error is None



def test_resolve_normal_length_smaller_than_minimum_is_error() -> None:
    resolved = resolve_normal_length(2000, _lengths((2500, None, True)))

    assert resolved.length_mm is None
    assert resolved.error == "Длина 2,0 меньше минимальной длины артикула (2,5)"


def test_resolve_normal_length_without_product_lengths_is_error() -> None:
    """У артикула нет ни одной длины: ошибка строки, а не ``IndexError``."""
    resolved = resolve_normal_length(2700, [])

    assert resolved.length_mm is None
    assert resolved.error == "У артикула не указана длина"


def test_resolve_normal_length_without_name_and_product_lengths_is_error() -> None:
    """Ни в наименовании, ни у артикула нет длины — определить её нельзя."""
    resolved = resolve_normal_length(None, [])

    assert resolved.length_mm is None
    assert resolved.error == (
        "Длина не определена: в наименовании её нет, у артикула она не задана"
    )


def test_resolve_normal_length_without_name_uses_primary() -> None:
    resolved = resolve_normal_length(
        None, _lengths((2700, None, True), (3000, None, False))
    )

    assert resolved.length_mm == 2700


def test_resolve_normal_length_without_name_single_length() -> None:
    resolved = resolve_normal_length(None, _lengths((3050, None, False)))

    assert resolved.length_mm == 3050


def test_resolve_normal_length_without_name_several_without_primary_is_error() -> None:
    resolved = resolve_normal_length(
        None, _lengths((2700, None, False), (3000, None, False))
    )

    assert resolved.length_mm is None
    assert resolved.error == (
        "В наименовании не указана длина, у артикула несколько длин"
    )


# ─── Сопоставление с артикулом ────────────────────────────────────────────────


def _items(data_rows: list[list]) -> list:

    items, _summary = parse_1c_osv_rows(_osv_rows(data_rows))
    return items


async def test_lookup_1c_matches_by_code(session: AsyncSession) -> None:
    """Код номенклатуры 1С (20933.0 → 20933) ведёт к артикулу."""

    product = await _make_product(session, "ЮП-2616", name="Кант универсальный")
    await _bind_1c_code(session, product, "20933")
    items = _items([
        _osv_row("20933.0", "Кант 26мм 2,70м (ЮП-2616)", "м", 6391),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id == product.id
    assert items[0].sku == "ЮП-2616"
    assert items[0].product_name == "Кант универсальный"
    assert items[0].status == "valid"
    assert items[0].errors == []


async def test_lookup_1c_matches_sku_in_name_and_keeps_canon(session: AsyncSession) -> None:
    """`#033-00 (ЮП-2630)` — две записи одной группы → канон группы."""

    canon = await _make_product(session, "033", aliases=["ЮП-2630"])
    alias = await _make_product(session, "ЮП-2630")
    items = _items([
        _osv_row("22069", "#033-00 (ЮП-2630)", "м", 100),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id == canon.id
    assert items[0].product_id != alias.id
    assert items[0].status == "valid"
    assert items[0].warnings == []


async def test_lookup_1c_matches_dashless_spelling_in_name(session: AsyncSession) -> None:
    """Написание без дефиса узнаётся как тот же SKU: ALS1291 → ALS-1291."""

    product = await _make_product(session, "ALS-1291")
    items = _items([
        _osv_row(
            "21923",
            "Профиль алюминиевый под рассеивателем ALS1291, 2,75",
            "м",
            100,
        ),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id == product.id
    assert items[0].status == "valid"


async def test_lookup_1c_matches_registered_name_in_name(
    session: AsyncSession,
) -> None:
    """Написание, которого нет отдельным SKU, узнаётся через реестр (§3)."""
    product = await _make_product(session, "KANT-26")
    await register_source_name(session, product.id, "Кант (СТАРЫЙ-КОД) 2,7")
    items = _items([
        _osv_row("20999", "Кант (СТАРЫЙ-КОД) 2,7", "м", 100),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id == product.id
    assert items[0].status == "valid"


async def test_lookup_1c_aliases_are_not_spellings(session: AsyncSession) -> None:
    """``aliases`` — эквивалентность пула, а не написание: токеном не матчатся."""
    await _make_product(session, "KANT-26", aliases=["СТАРЫЙ-КОД"])
    items = _items([
        _osv_row("20999", "Кант (СТАРЫЙ-КОД) 2,7", "м", 100),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id is None
    assert items[0].status == "invalid"


async def test_lookup_1c_different_groups_is_ambiguous(session: AsyncSession) -> None:
    """Кандидаты из разных групп эквивалентов — ошибка «неоднозначно»."""

    await _make_product(session, "ALS-1103")
    await _make_product(session, "ЮП-3773")
    items = _items([
        _osv_row("16944", "Кант (ALS-1103 / ЮП-3773)", "м", 100),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id is None
    assert items[0].status == "invalid"
    assert items[0].errors == ["Артикул неоднозначен: ALS-1103, ЮП-3773"]


async def test_lookup_1c_without_match_reports_code(session: AsyncSession) -> None:
    """Ни кода, ни артикула в наименовании — ошибка с кодом из файла."""

    items = _items([
        _osv_row("16944", "Упаковка пакет 40*60", "шт", 100),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].status == "invalid"
    assert items[0].errors == [
        "Код 16944 не привязан к артикулу, в наименовании артикул не найден"
    ]


async def test_lookup_1c_code_conflicts_with_name_group(session: AsyncSession) -> None:
    """Код привязан к одной группе, наименование указывает на другую."""

    bound = await _make_product(session, "ЮП-2616")
    await _make_product(session, "АТ-7121")
    await _bind_1c_code(session, bound, "16944")
    items = _items([
        _osv_row("16944", "Кант (АТ-7121)", "м", 100),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id is None
    assert items[0].status == "invalid"
    assert items[0].errors == [
        "Код 16944 привязан к ЮП-2616, в наименовании АТ-7121"
    ]


async def test_lookup_1c_exact_name_warns(session: AsyncSession) -> None:
    """Точное наименование артикула — матч с предупреждением."""

    product = await _make_product(
        session, "KANT-26", name="Кант универсальный 26мм"
    )
    items = _items([
        _osv_row("20999", "Кант универсальный 26мм", "шт", 10),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id == product.id
    assert items[0].status == "valid"
    assert items[0].warnings == ["Сопоставлено по наименованию"]


async def test_lookup_1c_exact_name_ignores_nbsp_and_extra_spaces(
    session: AsyncSession,
) -> None:
    """Точное имя: NBSP и двойные пробелы в БД не мешают нормализованному имени."""

    product = await _make_product(
        session, "KANT-NBSP", name="Кант\u00a0универсальный  26мм"
    )
    items = _items([
        _osv_row("21007", "кант универсальный 26мм", "шт", 10),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id == product.id
    assert items[0].status == "valid"
    assert items[0].warnings == ["Сопоставлено по наименованию"]


async def test_lookup_1c_code_conflict_lists_all_group_candidates(
    session: AsyncSession,
) -> None:
    """Конфликт кода и группы перечисляет всех кандидатов, а не первого."""

    bound = await _make_product(session, "ЮП-2616")
    await _bind_1c_code(session, bound, "16944")
    # Две карточки — одна группа эквивалентов, отличная от группы кода.
    await _make_product(session, "ALS-1103", aliases=["ЮП-3773"])
    await _make_product(session, "ЮП-3773")
    items = _items([
        _osv_row("16944", "Кант (ALS-1103 / ЮП-3773)", "м", 100),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id is None
    assert items[0].status == "invalid"
    assert items[0].errors == [
        "Код 16944 привязан к ЮП-2616, в наименовании ALS-1103, ЮП-3773"
    ]


# ─── Длина и штуки ────────────────────────────────────────────────────────────


async def _resolve_quantities(session: AsyncSession, items: list) -> None:

    await _lookup_1c_products(session, items)
    await resolve_1c_osv_quantities(session, items)


async def test_resolve_quantities_meters_to_pieces_by_normal_length(
    session: AsyncSession,
) -> None:
    """5084,1 м при нормальной 2,7 м → 1883 шт (сырьевая 2,75 — точное raw)."""
    product = await _make_product(
        session, "ЮП-3098", lengths=[(2700, 2750, True)]
    )
    await _bind_1c_code(session, product, "20933")
    items = _items([
        _osv_row("20933", "Профиль (ЮП-3098) 2,75м", "м", 5084.1),
    ])

    await _resolve_quantities(session, items)

    item = items[0]
    assert item.status == "valid"
    assert item.quantity == 1883
    assert item.dimensions == {"length_mm": 2700}
    assert item.dimensions_label == "2,7 м"
    assert item.source_quantity_m == pytest.approx(5084.1)
    assert item.warnings == []


async def test_lookup_1c_padded_codes_bound_to_different_products_is_error(
    session: AsyncSession,
) -> None:
    """``0000014471`` и ``14471`` у разных артикулов — дефект, а не матч."""
    first = await _make_product(session, "PADDED-A")
    second = await _make_product(session, "PADDED-B")
    await _bind_1c_code(session, first, "0000014471")
    await _bind_1c_code(session, second, "14471")
    items = _items([_osv_row("14471", "Профиль 2,7", "м", 10)])


    await _lookup_1c_products(session, items)

    assert items[0].status == "invalid"
    assert items[0].errors == [
        "Код 14471 привязан к разным артикулам в справочнике"
    ]


async def test_resolve_quantities_length_not_in_card_is_error(
    session: AsyncSession,
) -> None:
    """2,61 при карточке 2,5: длина не подменяется, строка не импортируется."""
    product = await _make_product(session, "PLINTH-100", lengths=[(2500, None, True)])
    await _bind_1c_code(session, product, "22069")
    items = _items([
        _osv_row("22069", "Плинтус 100 мм 2,61м", "м", 5084.1),
    ])

    await _resolve_quantities(session, items)

    item = items[0]
    assert item.status == "invalid"
    assert item.quantity is None
    assert item.warnings == []
    assert item.errors == ["Длина 2,61 не совпадает с длинами артикула (2,5)"]


async def test_resolve_quantities_billet_length_counts_by_normal(
    session: AsyncSession,
) -> None:
    """2,08 у артикула с длинами 2,0/3,0: заготовка, штуки по нормальной 2,0."""
    product = await _make_product(
        session,
        "UGOLOK-15",
        lengths=[(2000, None, True), (3000, None, False)],
    )
    await _bind_1c_code(session, product, "12611")
    items = _items([
        _osv_row("12611", "Уголок 15*15 2,08 алюминий (сырье)", "м", 1098),
    ])

    await _resolve_quantities(session, items)

    item = items[0]
    assert item.status == "valid"
    assert item.quantity == 549
    assert item.dimensions == {"length_mm": 2000}
    assert item.dimensions_label == "2 м"
    assert item.warnings == []
    assert item.errors == []


async def test_resolve_quantities_without_name_length_uses_primary(
    session: AsyncSession,
) -> None:
    product = await _make_product(
        session,
        "KANT-NOLEN",
        lengths=[(2700, None, True), (3000, None, False)],
    )
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Кант 26мм алюминий", "м", 2700)])

    await _resolve_quantities(session, items)

    assert items[0].quantity == 1000
    assert items[0].dimensions == {"length_mm": 2700}
    assert items[0].warnings == [
        "Длина взята из карточки: 2,7 м (в наименовании не указана)"
    ]


async def test_resolve_quantities_without_name_length_single_length_warns(
    session: AsyncSession,
) -> None:
    product = await _make_product(session, "KANT-SINGLE", lengths=[(2500, None, False)])
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Кант 26мм алюминий", "м", 5000)])

    await _resolve_quantities(session, items)

    assert items[0].status == "valid"
    assert items[0].quantity == 2000
    assert items[0].dimensions == {"length_mm": 2500}
    assert items[0].warnings == [
        "Длина взята из карточки: 2,5 м (в наименовании не указана)"
    ]


async def test_resolve_quantities_without_name_length_and_primary_is_error(
    session: AsyncSession,
) -> None:
    product = await _make_product(
        session,
        "KANT-MANY",
        lengths=[(2700, None, False), (3000, None, False)],
    )
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Кант 26мм алюминий", "м", 2700)])

    await _resolve_quantities(session, items)

    assert items[0].status == "invalid"
    assert items[0].quantity is None
    assert "В наименовании не указана длина, у артикула несколько длин" in items[0].errors


async def test_resolve_quantities_product_without_lengths_is_error(
    session: AsyncSession,
) -> None:
    """Артикул без ``ProductLength`` и метры в файле — ошибка строки, не 500."""
    product = await _make_product(session, "KANT-NOLENGTHS")
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Кант 2,70м", "м", 5400)])

    await _resolve_quantities(session, items)

    assert items[0].status == "invalid"
    assert items[0].quantity is None
    assert items[0].errors == ["У артикула не указана длина"]


async def test_resolve_quantities_without_name_or_product_length_is_error(
    session: AsyncSession,
) -> None:
    """Строка без длины в имени и артикул без ``ProductLength``: причина видна."""
    product = await _make_product(session, "KANT-NO-NAME-LENGTH")
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Кант 26мм алюминий", "м", 5400)])

    await _resolve_quantities(session, items)

    assert items[0].status == "invalid"
    assert items[0].quantity is None
    assert items[0].errors == [
        "Длина не определена: в наименовании её нет, у артикула она не задана"
    ]


async def test_resolve_quantities_profile_10x10x10_2m_is_valid(
    session: AsyncSession,
) -> None:
    """14323: длина 2,0 м есть в имени и в реестре длин — 4200 м → 2100 шт."""
    product = await _make_product(
        session,
        "ЮП-2397",
        lengths=[(2000, None, False), (2700, 2750, True), (3000, None, False)],
    )
    await _bind_1c_code(session, product, "14323")
    items = _items([
        _osv_row("14323", "П-образный профиль 10*10*10 2,0м алюминий", "м", 4200),
    ])

    await _resolve_quantities(session, items)

    assert items[0].status == "valid", items[0].errors
    assert items[0].quantity == 2100
    assert items[0].dimensions == {"length_mm": 2000}


async def test_resolve_quantities_profile_1212_without_length_is_error(
    session: AsyncSession,
) -> None:
    """13923: длины нет ни в имени, ни у артикула — подставлять нечего."""
    product = await _make_product(session, "1212")
    await _bind_1c_code(session, product, "13923")
    items = _items([
        _osv_row("13923", "Профиль алюм.#1212-00 сер.", "м", 1533.6),
    ])

    await _resolve_quantities(session, items)

    assert items[0].status == "invalid"
    assert items[0].quantity is None
    assert items[0].errors == [
        "Длина не определена: в наименовании её нет, у артикула она не задана"
    ]


async def test_resolve_quantities_less_than_one_piece_is_short_position(
    session: AsyncSession,
) -> None:
    """2,2 м при нормальной 2,5 м — одна короткая штука, не ошибка (#495)."""
    product = await _make_product(session, "PLINTH-25", lengths=[(2500, None, True)])
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Плинтус 100 мм 2,5м", "м", 2.2)])

    await _resolve_quantities(session, items)

    assert len(items) == 1
    item = items[0]
    assert item.status == "valid"
    assert item.errors == []
    assert item.quantity == 1
    assert item.part == 0
    assert item.residue is True
    assert item.dimensions == {"length_mm": 2200}
    assert item.dimensions_label == "2,2 м"
    # Строка-источник: метры остаются «что было в файле».
    assert item.source_quantity_m == pytest.approx(2.2)
    assert item.warnings == [
        "Остаток 2,2 м короче нормальной длины 2,5 м — импортируется одной "
        "штукой 2,2 м"
    ]


async def test_resolve_quantities_tail_becomes_short_position(
    session: AsyncSession,
) -> None:
    """5,2 м при 2,5 м — 2 шт нормальной длины + 1 шт × 0,2 м (#495)."""
    product = await _make_product(session, "PLINTH-25", lengths=[(2500, None, True)])
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Плинтус 100 мм 2,5м", "м", 5.2)])

    await _resolve_quantities(session, items)

    assert len(items) == 2
    base, residue = items
    warning = (
        "Остаток 0,2 м после 2 шт × 2,5 м — импортируется одной штукой 0,2 м"
    )
    assert base.source_row_number == residue.source_row_number

    assert base.status == "valid"
    assert base.part == 0
    assert base.residue is False
    assert base.quantity == 2
    assert base.dimensions == {"length_mm": 2500}
    assert base.dimensions_label == "2,5 м"
    assert base.source_quantity_m == pytest.approx(5.2)
    assert base.warnings == [warning]

    assert residue.status == "valid"
    assert residue.part == 1
    assert residue.residue is True
    assert residue.quantity == 1
    assert residue.dimensions == {"length_mm": 200}
    assert residue.dimensions_label == "0,2 м"
    # Производная позиция метров не несёт: это не «вторая строка файла».
    assert residue.source_quantity_m is None
    assert residue.warnings == [warning]
    assert residue.errors == []


async def test_resolve_quantities_tail_keeps_early_warnings_on_both_positions(
    session: AsyncSession,
) -> None:
    """Длина из карточки + остаток: оба предупреждения на обеих позициях (#495).

    Производная короткая позиция обязана унаследовать ранние предупреждения
    строки, иначе её список разойдётся с основной, а предпросмотр считает
    высоту строки по общему номеру строки.
    """
    product = await _make_product(session, "PLINTH-25", lengths=[(2500, None, True)])
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Плинтус 100 мм", "м", 5.2)])

    await _resolve_quantities(session, items)

    card_warning = "Длина взята из карточки: 2,5 м (в наименовании не указана)"
    residue_warning = (
        "Остаток 0,2 м после 2 шт × 2,5 м — импортируется одной штукой 0,2 м"
    )
    assert len(items) == 2
    base, residue = items
    assert base.warnings == [card_warning, residue_warning]
    assert residue.warnings == base.warnings
    # Списки не общие: правка одной позиции не меняет соседнюю.
    assert residue.warnings is not base.warnings


async def test_resolve_quantities_exact_multiple_has_no_tail(
    session: AsyncSession,
) -> None:
    """5,0 м при 2,5 м — ровно две штуки, второй позиции и предупреждения нет."""
    product = await _make_product(session, "PLINTH-25", lengths=[(2500, None, True)])
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Плинтус 100 мм 2,5м", "м", 5.0)])

    await _resolve_quantities(session, items)

    assert len(items) == 1
    item = items[0]
    assert item.status == "valid"
    assert item.quantity == 2
    assert item.part == 0
    assert item.residue is False
    assert item.dimensions == {"length_mm": 2500}
    assert item.warnings == []


async def test_resolve_quantities_tail_below_millimetre_is_not_position(
    session: AsyncSession,
) -> None:
    """Хвост меньше миллиметра округляется — второй позиции не появляется."""
    product = await _make_product(session, "PLINTH-25", lengths=[(2500, None, True)])
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Плинтус 100 мм 2,5м", "м", 5.0004)])

    await _resolve_quantities(session, items)

    assert len(items) == 1
    assert items[0].quantity == 2
    assert items[0].warnings == []


async def test_resolve_quantities_residue_rounding_to_zero_creates_no_position(
    session: AsyncSession,
) -> None:
    """0,4 мм в остатке — не позиция: строка не попадает в предпросмотр."""
    product = await _make_product(session, "PLINTH-25", lengths=[(2500, None, True)])
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Плинтус 100 мм 2,5м", "м", 0.0004)])

    await _resolve_quantities(session, items)

    assert items == []


async def test_resolve_quantities_pieces_unit_keeps_quantity(
    session: AsyncSession,
) -> None:
    """`шт` — штуки как есть; длина из наименования становится осью остатка."""
    product = await _make_product(session, "UGOLOK", lengths=[(3000, None, True)])
    await _bind_1c_code(session, product, "20935")
    items = _items([_osv_row("20935", "Уголок 10*10 3,0", "шт.", 485)])

    await _resolve_quantities(session, items)

    assert items[0].status == "valid"
    assert items[0].quantity == 485
    assert items[0].dimensions == {"length_mm": 3000}
    assert items[0].dimensions_label == "3 м"
    assert items[0].warnings == []
    assert items[0].source_quantity_m is None


async def test_resolve_quantities_pcs_length_from_name(
    session: AsyncSession,
) -> None:
    """Штучная строка порога: длина из буквы размера, даже если её нет в карточке."""
    product = await _make_product(
        session,
        "ЮП-2630",
        lengths=[(1800, None, False), (2700, None, True)],
    )
    await _bind_1c_code(session, product, "102")
    items = _items([
        _osv_row(
            "102",
            "Порог алюм. 033-01 К 0,9 м.п. серебро",
            "шт",
            12,
        ),
    ])

    await _resolve_quantities(session, items)

    item = items[0]
    assert item.status == "valid"
    assert item.quantity == 12
    assert item.dimensions == {"length_mm": 900}
    assert item.dimensions_label == "0,9 м"
    assert item.warnings == [
        "Длина 0,9 м не указана в карточке артикула (1,8 м, 2,7 м) — "
        "строка импортируется по наименованию"
    ]
    assert item.errors == []


async def test_resolve_quantities_pcs_length_in_card_has_no_warning(
    session: AsyncSession,
) -> None:
    """Длина из наименования совпала с карточкой — строка без предупреждений."""
    product = await _make_product(
        session,
        "ЮП-2630",
        lengths=[(900, None, False), (2700, None, True)],
    )
    await _bind_1c_code(session, product, "102")
    items = _items([
        _osv_row("102", "Порог алюм. 033-01 К 0,9 серебро", "шт", 12),
    ])

    await _resolve_quantities(session, items)

    assert items[0].status == "valid"
    assert items[0].dimensions == {"length_mm": 900}
    assert items[0].warnings == []


async def test_resolve_quantities_pcs_raw_length_maps_to_normal(
    session: AsyncSession,
) -> None:
    """2,75 у карточки с сырьевой 2750 — нормальная 2,7 и без предупреждения."""
    product = await _make_product(
        session, "POROG-RAW", lengths=[(2700, 2750, True)]
    )
    await _bind_1c_code(session, product, "20935")
    items = _items([_osv_row("20935", "Порог алюм. 2,75 серебро", "шт", 12)])

    await _resolve_quantities(session, items)

    item = items[0]
    assert item.status == "valid"
    assert item.dimensions == {"length_mm": 2700}
    assert item.dimensions_label == "2,7 м"
    assert item.warnings == []


async def test_resolve_quantities_pcs_without_marker_uses_card_length(
    session: AsyncSession,
) -> None:
    """Без буквы размера штучная строка берёт длину карточки, как метры (#490)."""
    product = await _make_product(session, "UGOLOK", lengths=[(2700, None, True)])
    await _bind_1c_code(session, product, "20935")
    items = _items([
        _osv_row("20935", "Уголок 10*10 алюминий", "шт", 485),
    ])

    await _resolve_quantities(session, items)

    item = items[0]
    assert item.status == "valid"
    assert item.quantity == 485
    assert item.dimensions == {"length_mm": 2700}
    assert item.dimensions_label == "2,7 м"
    assert item.warnings == [
        "Длина взята из карточки: 2,7 м (в наименовании не указана)"
    ]


async def test_resolve_quantities_pcs_without_marker_and_primary_is_warning(
    session: AsyncSession,
) -> None:
    """Несколько длин без основной: штуки импортируются, но без длины."""
    product = await _make_product(
        session,
        "POROG",
        lengths=[(900, None, False), (2700, None, False)],
    )
    await _bind_1c_code(session, product, "20935")
    items = _items([
        _osv_row("20935", "Порог алюм. 033-01 серебро", "шт", 12),
    ])

    await _resolve_quantities(session, items)

    item = items[0]
    assert item.status == "valid"
    assert item.quantity == 12
    assert item.dimensions is None
    assert item.warnings == [
        "В наименовании не указана длина, у артикула несколько длин — "
        "строка импортируется без длины"
    ]
    assert item.errors == []


async def test_resolve_quantities_pcs_card_without_lengths_is_warning(
    session: AsyncSession,
) -> None:
    """У карточки нет длин: штучная строка импортируется без длины."""
    product = await _make_product(session, "POROG-EMPTY")
    await _bind_1c_code(session, product, "20935")
    items = _items([
        _osv_row("20935", "Порог алюм. 033-01 серебро", "шт", 12),
    ])

    await _resolve_quantities(session, items)

    item = items[0]
    assert item.status == "valid"
    assert item.dimensions is None
    assert item.warnings == [
        "Длина не определена: в наименовании её нет, у артикула она не задана "
        "— строка импортируется без длины"
    ]


async def test_resolve_quantities_finds_binding_for_padded_1c_code(
    session: AsyncSession,
) -> None:
    """Привязка находится и по ``14471``, и по написанию с ведущими нулями."""
    product = await _make_product(session, "YU-347", lengths=[(2700, None, True)])
    await _bind_1c_code(session, product, "14471")
    items = _items([
        _osv_row("0000014471", "Профиль (ЮП-347) 2,7", "м", 5400),
    ])

    await _resolve_quantities(session, items)

    item = items[0]
    assert item.status == "valid"
    assert item.product_id == product.id
    assert item.quantity == 2000
    assert item.errors == []


@pytest.mark.parametrize("unit", ["м", "м.п.", "п.м.", "мп"])
async def test_resolve_quantities_all_meter_unit_spellings(
    session: AsyncSession, unit: str
) -> None:
    """Все написания метров из спеки §6.3 пересчитываются в штуки."""
    product = await _make_product(session, "KANT-M", lengths=[(2700, None, True)])
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Кант 2,70м", unit, 5400)])

    await _resolve_quantities(session, items)

    assert items[0].status == "valid"
    assert items[0].quantity == 2000
    assert items[0].source_quantity_m == pytest.approx(5400.0)


async def test_resolve_quantities_unsupported_unit_is_skipped(
    session: AsyncSession,
) -> None:
    """Неподдерживаемая единица (кг, м²) — пропуск «нет совпадения», не ошибка."""
    product = await _make_product(session, "KANT-KG", lengths=[(2700, None, True)])
    await _bind_1c_code(session, product, "20933")
    items = _items([_osv_row("20933", "Кант 2,70м", "кг", 100)])

    await _resolve_quantities(session, items)

    assert items[0].status == "skipped"
    assert items[0].quantity is None
    assert items[0].errors == []
    assert items[0].skip_reason == "not_mes"
    assert items[0].skip_reason_label == "нет совпадения"
    assert items[0].skip_note == "Единица измерения 'кг' не поддерживается"


async def test_resolve_quantities_registry_explains_unsupported_unit(
    session: AsyncSession,
) -> None:
    """Единица не поддерживается, но строка из реестра — «есть в исключениях».

    Номер цвета в скобках может совпасть с чужим SKU каталога, и строка
    приезжает с найденным артикулом. Пропуск от этого не меняется (площадь не
    импортируется), но подпись обязана назвать решение каталога, а не
    «нет совпадения» рядом с записью реестра.
    """
    product = await _make_product(session, "SKU-314")
    await _bind_1c_code(session, product, "16616")
    session.add(
        _skipped_entry(
            code="16616",
            name="Пленка ПВХ 0.18мм/Шпон 3Д графит софт (314)",
            reason="not_mes",
        )
    )
    items = _items([
        _osv_row("16616", "Пленка ПВХ 0.18мм/Шпон 3Д графит софт (314)", "м2", 3.46),
    ])

    await _resolve_quantities(session, items)

    assert items[0].status == "skipped"
    assert items[0].skip_reason == "not_mes"
    assert items[0].skip_reason_label == "есть в исключениях"


# ─── Автоучасток ──────────────────────────────────────────────────────────────


async def _make_section(
    session: AsyncSession,
    code: str,
    name: str,
    *,
    section_type: str = "raw_stock",
    is_active: bool = True,
) -> Section:
    section = Section(
        code=code,
        name=name,
        type=section_type,
        is_active=is_active,
        sort_order=0,
    )
    session.add(section)
    await session.flush()
    return section


async def test_resolve_storage_section_exact_name(session: AsyncSession) -> None:
    from app.stock.import_1c_osv import resolve_1c_storage_section

    section = await _make_section(session, "RAW_STOCK", "Склад сырья")
    rows = [["Оборотно-сальдовая ведомость"], ["Склад сырья"]]

    detected = await resolve_1c_storage_section(session, rows)

    assert detected == (section.id, "Склад сырья")


async def test_resolve_storage_section_by_synonym(session: AsyncSession) -> None:
    from app.stock.import_1c_osv import resolve_1c_storage_section

    section = await _make_section(
        session, "PREP_STOCK", "Склад подготовки", section_type="wip_stock"
    )
    rows = [["Оборотно-сальдовая ведомость"], ["Подготовительный участок"]]

    detected = await resolve_1c_storage_section(session, rows)

    assert detected == (section.id, "Склад подготовки")


async def test_resolve_storage_section_two_candidates_is_no_auto(
    session: AsyncSession,
) -> None:
    """Два разных склада в шапке — автоопределения нет (ручной выбор)."""
    from app.stock.import_1c_osv import resolve_1c_storage_section

    await _make_section(session, "RAW_STOCK", "Склад сырья")
    await _make_section(
        session, "PREP_STOCK", "Склад подготовки", section_type="wip_stock"
    )
    rows = [["Завод КТМ СКЛАД СЫРОЙ"], ["Подготовительный участок"]]

    detected = await resolve_1c_storage_section(session, rows)

    assert detected == (None, None)


async def test_resolve_storage_section_ignores_inactive(session: AsyncSession) -> None:
    from app.stock.import_1c_osv import resolve_1c_storage_section

    await _make_section(session, "RAW_STOCK", "Склад сырья", is_active=False)

    detected = await resolve_1c_storage_section(session, [["Завод КТМ СКЛАД СЫРОЙ"]])

    assert detected == (None, None)


# ─── API: метадата листов и предпросмотр ──────────────────────────────────────


async def test_sheets_endpoint_reports_kinds_and_sections(
    client: AsyncClient, session: AsyncSession
) -> None:
    section = await _make_section(session, "RAW_STOCK", "Склад сырья")
    await session.commit()

    manual_rows = [
        ["Артикул", "Кол-во", "Статус качества", "Операции", "Участок"],
        ["ЮП-2616", 12, "Годный", "", "Склад сырья"],
    ]
    excel = _make_workbook_sheets([
        ("Импорт остатков", manual_rows),
        ("Склад сырой", _osv_rows([_osv_row("20933", "Кант 2,70м", "м", 100)])),
        ("Пусто", [["Ничего интересного"]]),
    ])

    resp = await client.post(
        "/api/stock/import/remainders/sheets",
        files={"file": ("osv.xlsx", excel, XLSX_MIME)},
    )

    assert resp.status_code == 200, resp.text
    sheets = resp.json()["sheets"]
    assert [sheet["kind"] for sheet in sheets] == [
        "manual_template",
        "1c_osv",
        "unknown",
    ]
    assert sheets[1]["index"] == 1
    assert sheets[1]["name"] == "Склад сырой"
    assert sheets[1]["detected_section_id"] == section.id
    assert sheets[1]["detected_section_name"] == "Склад сырья"
    assert sheets[0]["detected_section_id"] is None
    assert sheets[0]["detected_section_name"] is None


async def test_sheets_endpoint_broken_xlsx_is_422(client: AsyncClient) -> None:
    """Битый файл — 422 с понятным текстом, а не 500 из недр calamine."""
    resp = await client.post(
        "/api/stock/import/remainders/sheets",
        files={"file": ("osv.xlsx", b"definitely not a workbook", XLSX_MIME)},
    )

    assert resp.status_code == 422, resp.text
    assert "Excel" in resp.json()["detail"]


async def test_preview_osv_returns_source_fields_and_pieces(
    client: AsyncClient, session: AsyncSession
) -> None:
    section = await _make_section(session, "RAW_STOCK", "Склад сырья")
    product = await _make_product(
        session,
        "ЮП-3098",
        name="Профиль П-образный",
        lengths=[(2700, 2750, True)],
    )
    await _bind_1c_code(session, product, "20933")
    unit_product = await _make_product(
        session, "PROF-KG", lengths=[(2700, None, True)]
    )
    await _bind_1c_code(session, unit_product, "22069")
    await session.commit()

    excel = _make_osv_workbook([
        _osv_row("20933", "Профиль (ЮП-3098) 2,75м", "м", 5084.1),
        _osv_row("16944", "Упаковка пакет", "шт", 10),
        _osv_row("22069", "Другой профиль", "кг", 5),
    ])

    resp = await client.post(
        "/api/stock/import/remainders/preview",
        files={"file": ("osv.xlsx", excel, XLSX_MIME)},
        data={"sheet_index": "0"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source_kind"] == "1c_osv"
    assert body["detected_section_id"] == section.id
    assert body["detected_section_name"] == "Склад сырья"

    matched = body["items"][0]
    assert matched["source_code"] == "20933"
    assert matched["source_name"] == "Профиль (ЮП-3098) 2,75м"
    assert matched["source_unit"] == "м"
    assert matched["source_quantity_m"] == pytest.approx(5084.1)
    assert matched["sku"] == "ЮП-3098"
    assert matched["product_name"] == "Профиль П-образный"
    assert matched["quantity"] == 1883
    assert matched["dimensions"] == {"length_mm": 2700}
    assert matched["dimensions_label"] == "2,7 м"
    assert matched["target_section_id"] == section.id
    assert matched["status"] == "valid"

    unmatched = body["items"][1]
    assert unmatched["status"] == "invalid"
    assert unmatched["errors"] == [
        "Код 16944 не привязан к артикулу, в наименовании артикул не найден"
    ]

    unsupported_unit = body["items"][2]
    assert unsupported_unit["status"] == "skipped"
    assert unsupported_unit["errors"] == []
    assert unsupported_unit["skip_reason"] == "not_mes"
    assert unsupported_unit["skip_reason_label"] == "нет совпадения"
    assert unsupported_unit["skip_note"] == "Единица измерения 'кг' не поддерживается"


async def test_preview_osv_splits_tail_into_two_positions(
    client: AsyncClient, session: AsyncSession
) -> None:
    """5,2 м при 2,5 м: две позиции строки с общим номером и своими part/residue."""
    section = await _make_section(session, "RAW_STOCK", "Склад сырья")
    product = await _make_product(
        session, "PLINTH-25", name="Плинтус алюм.", lengths=[(2500, None, True)]
    )
    await _bind_1c_code(session, product, "36905")
    await session.commit()

    excel = _make_osv_workbook(
        [_osv_row("36905", "КП-3690-05 ПФ 2,5м", "м", 5.2)]
    )

    resp = await client.post(
        "/api/stock/import/remainders/preview",
        files={"file": ("osv.xlsx", excel, XLSX_MIME)},
        data={"sheet_index": "0"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    items = body["items"]
    assert len(items) == 2
    base, residue = items
    warning = (
        "Остаток 0,2 м после 2 шт × 2,5 м — импортируется одной штукой 0,2 м"
    )

    assert base["source_row_number"] == residue["source_row_number"]
    assert base["part"] == 0
    assert base["residue"] is False
    assert base["quantity"] == 2
    assert base["source_quantity_m"] == pytest.approx(5.2)
    assert base["dimensions"] == {"length_mm": 2500}
    assert base["dimensions_label"] == "2,5 м"
    assert base["warnings"] == [warning]
    assert base["target_section_id"] == section.id

    assert residue["part"] == 1
    assert residue["residue"] is True
    assert residue["quantity"] == 1
    assert residue["source_quantity_m"] is None
    assert residue["dimensions"] == {"length_mm": 200}
    assert residue["dimensions_label"] == "0,2 м"
    assert residue["warnings"] == [warning]

    # Счётчики — по позициям, строк файла по-прежнему одна.
    assert body["summary"]["total"] == 2
    assert body["summary"]["valid"] == 2
    assert body["summary"]["quantity_total"] == pytest.approx(3)
    # `total_rows` — строки листа (7 шапки + 2 заголовка + строка данных),
    # а не число позиций: счётчики позиций живут в `summary`.
    assert body["total_rows"] == 10


async def test_preview_osv_search_finds_source_code(
    client: AsyncClient, session: AsyncSession
) -> None:
    product = await _make_product(session, "ЮП-3098", lengths=[(2700, 2750, True)])
    await _bind_1c_code(session, product, "20933")
    await session.commit()

    excel = _make_osv_workbook([
        _osv_row("20933", "Профиль (ЮП-3098) 2,75м", "м", 5084.1),
        _osv_row("22069", "Другой профиль без артикула", "м", 10),
    ])

    resp = await client.post(
        "/api/stock/import/remainders/preview",
        files={"file": ("osv.xlsx", excel, XLSX_MIME)},
        data={"sheet_index": "0", "search": "20933"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["items_total"] == 1
    assert body["items"][0]["source_code"] == "20933"


async def test_preview_manual_template_reports_manual_kind(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Ручной шаблон работает как раньше и получает ``manual_template``."""
    product = await _make_product(session, "MAN-1")
    await session.commit()

    excel = _make_workbook_sheets([
        (
            "Остатки",
            [
                ["SKU", "Количество", "Комментарий"],
                ["MAN-1", 7, None],
            ],
        )
    ])

    resp = await client.post(
        "/api/stock/import/remainders/preview",
        files={"file": ("manual.xlsx", excel, XLSX_MIME)},
        data={"sheet_index": "0"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source_kind"] == "manual_template"
    assert body["detected_section_id"] is None
    assert body["detected_section_name"] is None
    item = body["items"][0]
    assert item["product_id"] == product.id
    assert item["quantity"] == 7
    assert item["source_code"] is None
    assert item["source_quantity_m"] is None


# ─── Реестр исключений (#464) ─────────────────────────────────────────────────


def _skipped_entry(
    *,
    code: str | None = None,
    name: str | None = None,
    reason: str = "not_mes",
    note: str | None = None,
) -> Product1CSkipped:
    """Запись реестра: ``name_norm`` — той же нормализацией §4, что и импорт."""
    return Product1CSkipped(
        code=code,
        name_norm=normalize_source_name(name) if name else None,
        reason=reason,
        note=note,
        decided_by="test",
    )


async def test_lookup_1c_registry_skips_by_code_with_reason(
    session: AsyncSession,
) -> None:
    """Код в реестре: строка не ошибка, статус ``skipped`` и причина в строке."""

    session.add(
        _skipped_entry(
            code="16944",
            name="Упаковка пакет 40*60",
            reason="not_mes",
            note="упаковка, не наша",
        )
    )
    items = _items([_osv_row("16944", "Упаковка пакет 40*60", "шт", 100)])

    await _lookup_1c_products(session, items)

    item = items[0]
    assert item.status == "skipped"
    assert item.product_id is None
    assert item.errors == []
    assert item.skip_reason == "not_mes"
    assert item.skip_reason_label == "есть в исключениях"
    assert item.skip_note == "упаковка, не наша"


async def test_lookup_1c_registry_skips_by_name_when_code_changed(
    session: AsyncSession,
) -> None:
    """Код в 1С сменился: позиция находится по нормализованному имени."""

    session.add(
        _skipped_entry(
            code="99999",
            name="Плёнка ПВХ MJ-502 0,16мм/Латунь",
            reason="not_mes",
        )
    )
    items = _items([
        # NBSP и двойной пробел в имени 1С не мешают реестру.
        _osv_row("12345", "Плёнка\u00a0ПВХ  MJ-502 0,16мм/Латунь", "м2", 12),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].status == "skipped"
    assert items[0].skip_reason == "not_mes"
    assert items[0].errors == []


async def test_lookup_1c_skipped_beats_catalog_match(
    session: AsyncSession,
) -> None:
    """«Не наше» побеждает и код, и найденный артикул — до любых матчей (§5.2)."""
    product = await _make_product(session, "ЮП-2616", name="Кант универсальный")
    await _bind_1c_code(session, product, "20933")
    session.add(
        _skipped_entry(code="20933", name="Кант 26мм 2,70м", reason="no_catalog")
    )
    items = _items([_osv_row("20933", "Кант 26мм 2,70м", "шт", 10)])

    await _lookup_1c_products(session, items)

    assert items[0].status == "skipped"
    assert items[0].product_id is None
    assert items[0].skip_reason == "no_catalog"
    assert items[0].errors == []


async def test_lookup_1c_skipped_beats_ambiguity(
    session: AsyncSession,
) -> None:
    """Неоднозначность каталога не перебивает «не наше»: исключение первично."""
    await _make_product(session, "ALS-1103")
    await _make_product(session, "ЮП-3773")
    session.add(
        _skipped_entry(
            code="16944", name="Кант (ALS-1103 / ЮП-3773)", reason="no_catalog"
        )
    )
    items = _items([_osv_row("16944", "Кант (ALS-1103 / ЮП-3773)", "м", 100)])

    await _lookup_1c_products(session, items)

    assert items[0].status == "skipped"
    assert items[0].skip_reason == "no_catalog"
    assert items[0].errors == []


async def test_lookup_1c_skipped_by_code_beats_name_match(
    session: AsyncSession,
) -> None:
    """Код в реестре исключений важнее артикула, найденного в наименовании."""
    await _make_product(session, "СПУТНИК-1")
    session.add(
        _skipped_entry(
            code="10107", name="Уголок 50*50 (СПУТНИК-1)", reason="not_mes"
        )
    )
    items = _items([
        _osv_row("10107", "Уголок 50*50 (СПУТНИК-1)", "шт", 10),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].status == "skipped"
    assert items[0].product_id is None
    assert items[0].skip_reason == "not_mes"


async def test_lookup_1c_registry_does_not_hide_row_errors(
    session: AsyncSession,
) -> None:
    """Отрицательный остаток остаётся ошибкой: реестр не отменяет разбор данных."""

    session.add(_skipped_entry(code="16944", name="Упаковка пакет", reason="not_mes"))
    items = _items([_osv_row("16944", "Упаковка пакет", "шт", -5)])

    await _lookup_1c_products(session, items)

    assert items[0].status == "invalid"
    assert items[0].skip_reason is None
    assert "Отрицательный остаток" in items[0].errors


async def test_preview_osv_counts_skipped_and_filters_by_it(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Предпросмотр: отдельный счётчик ``skipped``, фильтр, причина в строке.

    Реестр исключений первичен (спека §5.2): строка, записанная как «не наша»,
    остаётся ``skipped`` даже если её код успел привязаться к артикулу.
    """
    await _make_section(session, "RAW_STOCK", "Склад сырья")
    session.add_all([
        _skipped_entry(code="20933", name="Кант 2,70м", reason="no_catalog"),
        _skipped_entry(
            code="16944", name="Упаковка пакет", reason="not_mes", note="упаковка"
        ),
    ])
    await session.commit()

    excel = _make_osv_workbook([
        _osv_row("20933", "Кант 2,70м", "м", 2700),
        _osv_row("16944", "Упаковка пакет", "шт", 10),
        _osv_row("22069", "Неизвестный профиль", "м", 10),
    ])

    resp = await client.post(
        "/api/stock/import/remainders/preview",
        files={"file": ("osv.xlsx", excel, XLSX_MIME)},
        data={"sheet_index": "0"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["summary"] == {
        "total": 3,
        "valid": 0,
        "skipped": 2,
        "invalid": 1,
        "quantity_total": 0,
    }

    by_code = {item["source_code"]: item for item in body["items"]}
    assert by_code["20933"]["status"] == "skipped"
    assert by_code["20933"]["product_id"] is None
    skipped = by_code["16944"]
    assert skipped["status"] == "skipped"
    assert skipped["errors"] == []
    assert skipped["skip_reason"] == "not_mes"
    assert skipped["skip_reason_label"] == "есть в исключениях"
    assert skipped["skip_note"] == "упаковка"
    assert by_code["22069"]["status"] == "invalid"

    resp = await client.post(
        "/api/stock/import/remainders/preview",
        files={"file": ("osv.xlsx", excel, XLSX_MIME)},
        data={"sheet_index": "0", "filter_status": "skipped"},
    )

    assert resp.status_code == 200, resp.text
    filtered = resp.json()
    assert filtered["items_total"] == 2
    assert [item["source_code"] for item in filtered["items"]] == [
        "20933",
        "16944",
    ]


async def test_preview_osv_counts_zero_balance_as_skipped(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Нулевой остаток виден пропуском в предпросмотре и не создаёт проводку."""
    await _make_section(session, "RAW_STOCK", "Склад сырья")
    excel = _make_osv_workbook([
        _osv_row(
            "33",
            "Порог алюм. 033-01 К 0,9 серебро",
            "шт",
            None,
            debit_quantity=295,
            credit_quantity=295,
        ),
    ])

    resp = await client.post(
        "/api/stock/import/remainders/preview",
        files={"file": ("osv.xlsx", excel, XLSX_MIME)},
        data={"sheet_index": "0"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["summary"] == {
        "total": 1,
        "valid": 0,
        "skipped": 1,
        "invalid": 0,
        "quantity_total": 0,
    }
    item = body["items"][0]
    assert item["status"] == "skipped"
    assert item["skip_reason"] == "zero_balance"
    assert item["skip_reason_label"] == "Нулевой остаток"
    assert item["errors"] == []

    resp = await client.post(
        "/api/stock/import/remainders/preview",
        files={"file": ("osv.xlsx", excel, XLSX_MIME)},
        data={"sheet_index": "0", "filter_status": "skipped"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["items_total"] == 1


async def test_lookup_1c_matches_pf_variant_of_suffixed_sku(
    session: AsyncSession,
) -> None:
    """``ЮП-2464-01 ПФ`` узнаёт ``ЮП-2464-1``: исполнение не меняет позицию."""

    product = await _make_product(
        session, "ЮП-2464-1", lengths=[(2500.0, 2540.0, True)]
    )
    items = _items([
        _osv_row("22209", "ЮП-2464-01 ПФ 2,5м", "м", 25),
        _osv_row("22125", "ЮП-2464-05 ПФ 2,5м", "м", 42.5),
    ])

    await _lookup_1c_products(session, items)

    assert [item.product_id for item in items] == [product.id, product.id]
    assert [item.status for item in items] == ["valid", "valid"]
    assert items[0].errors == []


async def test_lookup_1c_pf_variant_ambiguous_for_two_suffixes(
    session: AsyncSession,
) -> None:
    """Две карточки на одну базу (``-1`` и ``-5``) — неоднозначность, не выбор."""

    await _make_product(session, "ЮП-2464-1")
    await _make_product(session, "ЮП-2464-5")
    items = _items([_osv_row("22209", "ЮП-2464-01 ПФ 2,5м", "м", 25)])

    await _lookup_1c_products(session, items)

    assert items[0].product_id is None
    assert items[0].status == "invalid"
    assert "неоднозначен" in items[0].errors[0]


async def test_lookup_1c_variant_base_ignores_supplier_zero_suffix(
    session: AsyncSession,
) -> None:
    """«-00» — код поставщика, а не исполнение: токен без суффикса не цепляет."""

    await _make_product(session, "ЮП-033-00")
    items = _items([_osv_row("20999", "Профиль (ЮП-033) 2,7", "м", 100)])

    await _lookup_1c_products(session, items)

    assert items[0].product_id is None
    assert items[0].status == "invalid"


async def test_lookup_1c_paren_article_does_not_fall_back_to_supplier_code(
    session: AsyncSession,
) -> None:
    """Скобки главнее: если артикул в скобках не найден, `#318-00` не спасает."""

    await _make_product(session, "318", lengths=[(2700.0, 2750.0, True)])
    items = _items([_osv_row("4073", "Профиль алюм.#318-00(ЮП-3123)", "м", 20736)])

    await _lookup_1c_products(session, items)

    assert items[0].product_id is None
    assert items[0].status == "invalid"


async def test_lookup_1c_parenthesized_article_wins_over_supplier_code(
    session: AsyncSession,
) -> None:
    """«#318-00(ЮП-3123)» — артикул в скобках, отдельный ``318`` не мешает."""

    target = await _make_product(
        session, "ЮП-3123", lengths=[(2700.0, 2750.0, True)]
    )
    await _make_product(session, "318", lengths=[(2700.0, 2750.0, True)])
    items = _items([_osv_row("4073", "Профиль алюм.#318-00(ЮП-3123)", "м", 20736)])

    await _lookup_1c_products(session, items)

    assert items[0].product_id == target.id
    assert items[0].status == "valid"
    assert items[0].errors == []


# ─── Внешние наименования 1С (#524, ADR-0089) ─────────────────────────────────


async def _bind_source_name(
    session: AsyncSession,
    product: Product,
    name: str,
) -> None:
    await register_source_name(session, product.id, name)


async def test_parse_osv_service_row_is_skipped() -> None:
    """«Итого» ОСВ видно пропуском ``service_row``, а не ошибкой импорта."""

    items, summary = parse_1c_osv_rows(_osv_rows([
        _osv_row("", "Итого:", None, 500),
        _osv_row("20933", "Кант 26мм 2,70м", "м", 100),
    ]))

    service = next(item for item in items if item.source_name == "Итого:")
    assert service.status == "skipped"
    assert service.skip_reason == "service_row"
    assert service.skip_reason_label == "Служебная строка"
    assert service.errors == []
    assert summary.skipped == 1
    assert summary.invalid == 0


@pytest.mark.parametrize(
    ("source_name", "sku"),
    [
        ("Уголок 50*50 3,0 алюминий", "У5050"),
        ("Уголок 12*12*2 3,0", "У1212"),
        ("Круглая труба 20 мм 3,0 алюминий", "Кр.труба 20мм"),
    ],
)
async def test_lookup_1c_registry_binds_three_acceptance_names(
    session: AsyncSession,
    source_name: str,
    sku: str,
) -> None:
    """Три имени приёмки находят артикулы после записи в реестр."""

    product = await _make_product(session, sku)
    await _bind_source_name(session, product, source_name)
    items = _items([
        _osv_row("10101", source_name, "шт", 10),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id == product.id
    assert items[0].status == "valid"
    assert items[0].errors == []


async def test_lookup_1c_registry_wins_over_article_in_name(
    session: AsyncSession,
) -> None:
    """Реестр внешних наименований главнее артикула, угаданного в тексте."""

    target = await _make_product(session, "У5050")
    await _make_product(session, "СПУТНИК-1")
    source_name = "Уголок 50*50 3,0 алюминий (СПУТНИК-1)"
    await _bind_source_name(session, target, source_name)
    items = _items([_osv_row("10102", source_name, "шт", 10)])

    await _lookup_1c_products(session, items)

    assert items[0].product_id == target.id
    assert items[0].status == "valid"


async def test_lookup_1c_registry_conflicts_with_code_binding(
    session: AsyncSession,
) -> None:
    """Код привязан к B, внешнее имя — к A: стоп, оба названы, перепривязки нет."""

    by_name = await _make_product(session, "У5050")
    by_code = await _make_product(session, "ЧУЖОЙ-50")
    await _bind_1c_code(session, by_code, "10103")
    source_name = "Уголок 50*50 3,0 алюминий"
    await _bind_source_name(session, by_name, source_name)
    items = _items([_osv_row("10103", source_name, "шт", 10)])

    await _lookup_1c_products(session, items)

    item = items[0]
    assert item.product_id is None
    assert item.status == "invalid"
    assert item.errors == [
        "Код 10103 привязан к ЧУЖОЙ-50, наименование — к У5050: "
        "выберите артикул вручную"
    ]


async def test_lookup_1c_registry_same_group_as_code_is_not_conflict(
    session: AsyncSession,
) -> None:
    """Код и внешнее имя в одной группе эквивалентов — это один артикул."""

    by_name = await _make_product(session, "У5050", aliases=["ЭКВ-50"])
    by_code = await _make_product(session, "ЭКВ-50")
    await _bind_1c_code(session, by_code, "10104")
    source_name = "Уголок 50*50 3,0 алюминий"
    await _bind_source_name(session, by_name, source_name)
    items = _items([_osv_row("10104", source_name, "шт", 10)])

    await _lookup_1c_products(session, items)

    item = items[0]
    assert item.status == "valid"
    assert item.product_id == min(by_name.id, by_code.id)
    assert item.errors == []


async def test_lookup_1c_skipped_registry_beats_source_name(
    session: AsyncSession,
) -> None:
    """«Не наше» побеждает реестр внешних наименований."""

    product = await _make_product(session, "У5050")
    source_name = "Уголок 50*50 3,0 алюминий"
    await _bind_source_name(session, product, source_name)
    session.add(_skipped_entry(name=source_name, reason="not_mes"))
    items = _items([_osv_row("10105", source_name, "шт", 10)])

    await _lookup_1c_products(session, items)

    item = items[0]
    assert item.status == "skipped"
    assert item.product_id is None
    assert item.skip_reason == "not_mes"
    assert item.errors == []


async def test_lookup_1c_suggestion_does_not_bind(session: AsyncSession) -> None:
    """Вхождение имени артикула в текст — кандидат для UI, не авто-матч."""
    await _make_product(session, "U-50", name="Уголок 50")
    items = _items([_osv_row("10106", "Уголок 50*50 3,0 алюминий", "шт", 10)])

    await _lookup_1c_products(session, items)

    assert items[0].product_id is None
    assert items[0].status == "invalid"


async def test_lookup_1c_exact_name_uses_source_normalization(
    session: AsyncSession,
) -> None:
    """Точное имя: «20 мм» == «20мм», «12х12» == «12*12» — правила §4."""
    product = await _make_product(
        session, "TRUBA-20", name="Круглая труба 20 мм 12х12"
    )
    items = _items([
        _osv_row("10108", "Круглая труба 20мм 12*12", "шт", 10),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].product_id == product.id
    assert items[0].status == "valid"
    assert items[0].warnings == ["Сопоставлено по наименованию"]


async def test_lookup_1c_skipped_registry_uses_source_normalization(
    session: AsyncSession,
) -> None:
    """Исключение, записанное в исторической форме, ловится нормализацией §4."""
    session.add(
        Product1CSkipped(
            name_norm="круглая труба 20 мм 12х12",
            reason="not_mes",
            decided_by="test",
        )
    )
    items = _items([
        _osv_row("10109", "Круглая труба 20мм 12*12", "шт", 10),
    ])

    await _lookup_1c_products(session, items)

    assert items[0].status == "skipped"
    assert items[0].skip_reason == "not_mes"
    assert items[0].errors == []



