"""Разбор выгрузки 1С — оборотно-сальдовой ведомости (ОСВ).

Спека: ``docs/stock-import-1c-spec.md`` §6–§8, §11. Модуль отвечает за три
вещи, которых нет у ручного шаблона:

* распознавание листа ОСВ по двухстрочной шапке (``Код`` + ``Наименование``
  и группа ``Конечное сальдо`` с подзаголовком ``Количество``);
* сопоставление строки с артикулом: код номенклатуры 1С → артикул в
  наименовании → точное наименование, с приведением к канону группы алиасов;
* нормальную длину и штуки: метры из «Конечного сальдо» делятся на
  нормальную ``length_mm`` артикула.

Ручной шаблон (``Артикул | Кол-во``) этот модуль не разбирает — он живёт в
``import_service``; здесь только автоопределение, что лист — ОСВ.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import TYPE_CHECKING, Literal

from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from app.domain.dimensions import (
    LENGTH_MM,
    canonicalize_dimensions,
    format_dimensions,
    format_mm_as_meters,
)
from app.models.product import Product, Product1CCode, ProductLength
from app.models.product_1c_skipped import (
    SKIP_REASON_NOT_MES,
    Product1CSkipped,
)
from app.models.route import RouteRuleProfile
from app.models.section import Section
from app.services.import_normalization import (
    canonicalize_1c_code,
    canonicalize_1c_code_sql,
    match_sku_cell,
    normalize_sku,
    sku_entry,
)
from app.services.product_alias_groups import (
    AliasGroups,
    load_alias_groups,
)
from app.services.route_builder import (
    build_route_from_profile,
    load_route_build_batch_cache,
)
from app.services.route_storage_classifier import STOCK_TYPES
from app.services.source_names import is_service_row, normalize_source_name
from app.stock.import_1c_markers import ColorVocabulary, extract_osv_markers
from app.stock.import_service import (
    _EMPTY_CELL_VALUES,
    SKIP_LABEL_IN_REGISTRY,
    SKIP_LABEL_NO_MATCH,
    SKIP_LABEL_SERVICE_ROW,
    SKIP_LABEL_ZERO_BALANCE,
    SKIP_REASON_SERVICE_ROW,
    SKIP_REASON_ZERO_BALANCE,
    RemainderItem,
    SheetSummary,
    _attach_remainder_product,
    _load_source_name_products,
    _mark_skipped,
    _rows_to_cell_grid,
    load_products_by_exact_name,
    load_remainders_default_mapping,
    normalize_name_text,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.import_normalization import SkuEntry

SOURCE_KIND_1C_OSV = "1c_osv"
SOURCE_KIND_MANUAL_TEMPLATE = "manual_template"
SOURCE_KIND_UNKNOWN = "unknown"

SourceKind = Literal["1c_osv", "manual_template", "unknown"]

# Группы остатка в шапке, между которыми выбирается количество.
_FINAL_BALANCE_MARKERS = ("конечное сальдо", "остаток на конец")
#: Оборот по дебету/кредиту. Только полные названия групп: «Сальдо на начало,
#: Дебет» тоже содержит слово «дебет», и первое совпадение дало бы количество
#: начального сальдо вместо оборота — нулевой остаток классифицировался бы
#: неверно. Нет группы — строку неоткуда отличить, она молча пропускается.
_DEBIT_MARKERS = ("оборот по дебету",)
_CREDIT_MARKERS = ("оборот по кредиту",)


def _norm_cell(value: object) -> str:
    """Нормализация ячейки для сравнения заголовков: lowercase, без NBSP."""
    return " ".join(str(value or "").replace("\xa0", " ").lower().split())


def _cell(row: Sequence, index: int | None) -> str:
    """Текст ячейки по индексу (``None``/за границей строки — пусто)."""
    if index is None or index < 0 or index >= len(row):
        return ""
    return str(row[index] if row[index] is not None else "").strip()


# ─── Определение режима ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class OsvLayout:
    """Где в листе лежат шапка и нужные колонки ОСВ (все индексы 0-based)."""

    header_row_index: int
    data_start_index: int
    code_index: int
    name_index: int
    unit_index: int | None
    quantity_index: int
    #: Количество оборота по дебету/кредиту (``None`` — колонок нет в листе).
    #: Нужны только чтобы отличить нулевой остаток от пустой строки.
    debit_index: int | None = None
    credit_index: int | None = None


def _find_index(cells: Sequence[str], predicate) -> int | None:
    return next((index for index, cell in enumerate(cells) if predicate(cell)), None)


def _group_quantity_index(
    cells: Sequence[str],
    sub_cells: Sequence[str],
    markers: tuple[str, ...],
) -> int | None:
    """Колонка «Количество» внутри группы шапки; ``None`` — группы нет.

    Поиск ограничен колонками группы — до следующей непустой ячейки шапки.
    Иначе у группы без своего «Количества» нашлось бы количество соседней.
    """
    group_index = _find_index(
        cells, lambda cell: any(marker in cell for marker in markers)
    )
    if group_index is None:
        return None
    end = next(
        (
            index
            for index in range(group_index + 1, len(cells))
            if cells[index]
        ),
        len(cells),
    )
    return next(
        (
            index
            for index in range(group_index, min(end, len(sub_cells)))
            if sub_cells[index].startswith("количество")
        ),
        None,
    )


def detect_1c_osv(rows: Sequence[Sequence]) -> OsvLayout | None:
    """Распознать лист ОСВ по двухстрочной шапке.

    Обязательны: ячейка ``Код``, ``Наименование``/``Наименование ТМЦ`` и
    группа ``Конечное сальдо``/``Остаток на конец``, у которой в следующей
    строке есть подзаголовок ``Количество``. Возвращает ``None``, если лист
    не похож на выгрузку 1С.
    """
    for header_index, row in enumerate(rows):
        if header_index + 1 >= len(rows):
            break
        cells = [_norm_cell(value) for value in row]
        code_index = _find_index(cells, lambda cell: cell == "код")
        if code_index is None:
            continue
        name_index = _find_index(cells, lambda cell: cell.startswith("наименование"))
        if name_index is None:
            continue
        sub_cells = [_norm_cell(value) for value in rows[header_index + 1]]
        quantity_index = _group_quantity_index(
            cells, sub_cells, _FINAL_BALANCE_MARKERS
        )
        if quantity_index is None:
            continue
        unit_index = _find_index(cells, lambda cell: cell.startswith("ед"))
        return OsvLayout(
            header_row_index=header_index,
            data_start_index=header_index + 2,
            code_index=code_index,
            name_index=name_index,
            unit_index=unit_index,
            quantity_index=quantity_index,
            debit_index=_group_quantity_index(cells, sub_cells, _DEBIT_MARKERS),
            credit_index=_group_quantity_index(cells, sub_cells, _CREDIT_MARKERS),
        )
    return None


def detect_manual_template(rows: Sequence[Sequence]) -> bool:
    """Похож ли лист на ручной шаблон остатков: артикул + количество.

    Решение принимает тот же резолвер колонок, что и разбор шаблона
    (``remainders_columns.json``): заголовки ``Артикул``/``SKU`` и
    ``Кол-во``/``Количество`` — один источник правды, а не второй список
    псевдонимов.
    """
    from app.services.import_column_resolver import detect_header_row, resolve_columns

    grid = _rows_to_cell_grid(list(rows))
    if not grid:
        return False
    mapping = load_remainders_default_mapping()
    header_index = detect_header_row(grid, mapping)
    if header_index is None:
        return False
    resolved = resolve_columns(mapping, grid[header_index])
    return "sku" in resolved and "quantity" in resolved


# ─── Строки ОСВ ───────────────────────────────────────────────────────────────


def _classify_unit(raw: str) -> Literal["m", "pcs", "other"]:
    """Единица измерения по спеке §6.3: метры, штуки, всё прочее."""
    normalized = "".join(
        char for char in raw.lower().replace("\xa0", "") if not char.isspace() and char != "."
    )
    if normalized in {"м", "мп", "пм"}:
        return "m"
    if normalized == "шт":
        return "pcs"
    return "other"


def _parse_osv_quantity(raw: str) -> Decimal | None:
    """Количество из «Конечного сальдо»; ``None`` — не число."""
    text = raw.replace("\xa0", "").replace(" ", "").replace(",", ".")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _has_turnover(row: Sequence, layout: OsvLayout) -> bool:
    """Были ли по строке движения: ненулевой дебет или кредит."""
    if layout.debit_index is None and layout.credit_index is None:
        # Колонок оборотов нет (нестандартная выгрузка): отличить «приход =
        # расход» от пустой позиции нечем. Показываем нулевой остаток — его
        # подпись верна и без оборотов, а молчаливое исчезновение строки —
        # ровно тот симптом, который чинит #492.
        return True
    for index in (layout.debit_index, layout.credit_index):
        raw = _cell(row, index)
        if not raw or raw in _EMPTY_CELL_VALUES:
            continue
        value = _parse_osv_quantity(raw)
        if value is not None and value != 0:
            return True
    return False


def _zero_balance_item(
    offset: int,
    row: Sequence,
    code: str,
    name: str,
    unit_raw: str,
) -> RemainderItem:
    """Строка ОСВ с нулевым остатком: видна пропуском, проводки не создаёт."""
    return RemainderItem(
        source_row_number=offset,
        sku="",
        quantity=None,
        comment=None,
        product_id=None,
        product_name=None,
        status="skipped",
        errors=[],
        raw_values=list(row),
        source_code=code,
        source_name=name,
        source_unit=unit_raw or None,
        skip_reason=SKIP_REASON_ZERO_BALANCE,
        skip_reason_label=SKIP_LABEL_ZERO_BALANCE,
    )


def _service_row_item(
    offset: int,
    row: Sequence,
    code: str | None,
    name: str,
    unit_raw: str,
) -> RemainderItem:
    """Служебная строка листа («Итого»): не позиция, а разобранная строка.

    Количества в ней нет намеренно: итоговая сумма — не остаток номенклатуры,
    и предпросмотр не должен показывать число рядом с прочерком в артикуле.
    """
    return RemainderItem(
        source_row_number=offset,
        sku="",
        quantity=None,
        comment=None,
        product_id=None,
        product_name=None,
        status="skipped",
        errors=[],
        raw_values=list(row),
        source_code=code,
        source_name=name,
        source_unit=unit_raw or None,
        source_quantity_m=None,
        skip_reason=SKIP_REASON_SERVICE_ROW,
        skip_reason_label=SKIP_LABEL_SERVICE_ROW,
    )


def parse_1c_osv_rows(
    rows: Sequence[Sequence],
    row_selection: str | None = None,
) -> tuple[list[RemainderItem], SheetSummary]:
    """Разобрать строки листа ОСВ в ``RemainderItem`` без обращения к БД."""
    from app.services.excel_import import parse_row_selection

    layout = detect_1c_osv(rows)
    if layout is None:
        raise ValueError("Лист не похож на выгрузку 1С (ОСВ)")

    grid = _rows_to_cell_grid(list(rows))
    if not grid:
        raise ValueError("Нет данных для импорта")

    selected_rows = parse_row_selection(row_selection) if row_selection else None

    items: list[RemainderItem] = []
    valid_count = 0
    invalid_count = 0
    skipped_count = 0
    quantity_total = Decimal(0)

    for offset, row in enumerate(
        grid[layout.data_start_index :], start=layout.data_start_index + 1
    ):
        if selected_rows is not None and offset not in selected_rows:
            continue
        code = canonicalize_1c_code(_cell(row, layout.code_index))
        name = _cell(row, layout.name_index)
        if name and is_service_row(name):
            # «Итого»/«Всего» — служебная строка источника (ADR-0089 п.7).
            # Показываем пропуском с причиной, а не ошибкой и не молча теряем.
            items.append(
                _service_row_item(
                    offset, row, code, name, _cell(row, layout.unit_index)
                )
            )
            skipped_count += 1
            continue
        if code is None:
            # Итоги, групповые счета и пустые строки — не позиции номенклатуры.
            continue
        if not name:
            # Групповой счёт/итог с числовым кодом (``10``) и без названия —
            # не строка номенклатуры, в предпросмотр не попадает.
            continue
        quantity_raw = _cell(row, layout.quantity_index)
        empty_quantity = not quantity_raw or quantity_raw in _EMPTY_CELL_VALUES
        quantity = None if empty_quantity else _parse_osv_quantity(quantity_raw)
        if empty_quantity or quantity == 0:
            # Нулевой остаток: проводки не будет. С движениями по счёту это
            # разобранная позиция «приход = расход» — она видна под чипом
            # «Пропущено» с причиной «Нулевой остаток»; без движений строка
            # ни о чём не говорит и молча не попадает в предпросмотр (спека
            # §6.1, ADR-0077).
            if _has_turnover(row, layout):
                items.append(
                    _zero_balance_item(
                        offset,
                        row,
                        code,
                        name,
                        _cell(row, layout.unit_index),
                    )
                )
                skipped_count += 1
            continue

        unit_raw = _cell(row, layout.unit_index)
        unit_kind = _classify_unit(unit_raw)

        errors: list[str] = []
        if quantity is None:
            errors.append("Количество не является числом")
        elif quantity < 0:
            errors.append("Отрицательный остаток")

        item = RemainderItem(
            source_row_number=offset,
            # Артикул появится после матча; до него sku пуст.
            sku="",
            quantity=(
                float(quantity)
                if quantity is not None and quantity >= 0 and unit_kind == "pcs"
                else None
            ),
            comment=None,
            product_id=None,
            product_name=None,
            status="invalid" if errors else "valid",
            errors=errors,
            raw_values=list(row),
            source_code=code,
            source_name=name or None,
            source_unit=unit_raw or None,
            source_quantity_m=(
                float(quantity)
                if quantity is not None and quantity >= 0 and unit_kind == "m"
                else None
            ),
        )

        if errors:
            invalid_count += 1
        else:
            valid_count += 1
            if quantity is not None and unit_kind == "pcs":
                quantity_total += quantity
        items.append(item)

    summary = SheetSummary(
        total=len(items),
        valid=valid_count,
        invalid=invalid_count,
        quantity_total=float(round(quantity_total, 3)),
        skipped=skipped_count,
    )
    return items, summary


async def parse_remainders_1c_osv(
    content: bytes,
    sheet_index: int = 0,
    row_selection: str | None = None,
) -> tuple[str, int, list[RemainderItem], SheetSummary]:
    """Разобрать лист ОСВ из файла: ``(имя листа, строк, элементы, сводка)``."""
    from python_calamine import load_workbook

    workbook = load_workbook(BytesIO(content))
    if sheet_index < 0 or sheet_index >= len(workbook.sheet_names):
        raise ValueError(
            f"Sheet index {sheet_index} not found, "
            f"available sheets: {len(workbook.sheet_names)}"
        )
    sheet = workbook.get_sheet_by_index(sheet_index)
    rows = list(sheet.iter_rows())
    if not rows:
        raise ValueError("Workbook sheet is empty")
    items, summary = parse_1c_osv_rows(rows, row_selection)
    return sheet.name, len(rows), items, summary


# ─── Длина из наименования ────────────────────────────────────────────────────

_METER_SUFFIX_RE = re.compile(
    r"(?<![\d.,*x×])(\d+(?:[.,]\d+)?)\s*(м\.?п\.?|п\.?м\.?|мм|м|m)(?![а-яёa-z0-9²³])",
    re.IGNORECASE,
)
# Миллиметры — размер сечения/толщина, а не длина заготовки.
_MILLIMETRE_SIZE_RE = re.compile(
    r"(?<![\d.,*x×])\d+(?:[.,]\d+)?\s*(?:мм|mm)(?![а-яёa-z0-9²³])",
    re.IGNORECASE,
)
_EXPLICIT_LENGTH_RE = re.compile(r"l\s*=\s*(\d+(?:[.,]\d+)?)", re.IGNORECASE)
# Одиночное число с дробной частью без единицы: «10*10 3,0 алюминий».
# Число не должно примыкать к буквам, цифрам, дефису или слэшу: иначе дробь
# внутри кода изделия («РП-АКП-09,10», «03,04-15») читается как длина.
_BARE_METERS_RE = re.compile(r"(?<![\w.,*x×/-])(\d+[.,]\d+)(?![\w.,*x×/-])")


def _meters_to_mm(raw: str) -> int | None:
    try:
        meters = Decimal(raw.replace(",", "."))
    except InvalidOperation:
        return None
    if meters <= 0:
        return None
    return round(meters * 1000)


def _explicit_length_to_mm(raw: str) -> int | None:
    """Длина из ``L=…``: значение от 100 — уже миллиметры (``L=3000``)."""
    try:
        value = Decimal(raw.replace(",", "."))
    except InvalidOperation:
        return None
    if value >= 100:
        return int(value) if value == int(value) else None
    return _meters_to_mm(raw)


def parse_length_from_name(name: str | None) -> int | None:
    """Длина из наименования в миллиметрах; ``None`` — длины нет.

    Поддержаны ``2,70м``, ``2,7 м``, ``2.7m``, ``3м``, ``L=3,61 м`` и
    одиночное ``2,7``/``3,0`` без единицы. Миллиметры (``0,18мм``) и размеры
    сечений (``10*10``, ``60*32,4``, ``20*20*1,5``) длиной не считаются.
    """
    if not name:
        return None
    explicit = _EXPLICIT_LENGTH_RE.search(name)
    if explicit is not None:
        length = _explicit_length_to_mm(explicit.group(1))
        if length is not None:
            return length

    # Миллиметры — размер, а не длина заготовки: вырезаем их вместе с числом,
    # чтобы «Круглая труба 16 мм 2,75» искала 2,75, а «Кабель 0,18мм» — ничего.
    without_mm = _MILLIMETRE_SIZE_RE.sub(" ", name)
    for match in _METER_SUFFIX_RE.finditer(without_mm):
        length = _meters_to_mm(match.group(1))
        if length is not None:
            return length

    bare = _BARE_METERS_RE.search(without_mm)
    if bare is not None:
        return _meters_to_mm(bare.group(1))
    return None


#: Буква размера штучной позиции в наименовании 1С → нормальная длина, мм.
#: Формы записи: «Порог алюм. 033-01 К 0,9 серебро», «031-012К 0,9»,
#: «033-06Н 1,35м», «2212-02М 2.7м зол.». Буква — код размера, число рядом
#: повторяет его в метрах. Размер берём по букве: у 1С число пишется с
#: разными разделителями, а размеров у профиля ровно четыре (ADR-0077).
_PCS_LENGTH_MARKERS: dict[str, int] = {
    "К": 900,
    "Н": 1350,
    "Т": 1800,
    "М": 2700,
}
# Заглавная буква, приклеенная к артикулу («031-012К») или отдельная.
# Строчная «м» — единица измерения, поэтому в набор не входит.
_PCS_LENGTH_RE = re.compile(
    r"(?<![А-Яа-яЁёA-Za-z])([КНТМ])\s*\d+(?:[.,]\d+)?\s*м?(?![а-яё])"
)


def parse_pcs_length_from_name(name: str | None) -> int | None:
    """Длина штучной позиции из буквы размера К/Н/Т/М; ``None`` — буквы нет."""
    if not name:
        return None
    match = _PCS_LENGTH_RE.search(name)
    if match is None:
        return None
    return _PCS_LENGTH_MARKERS[match.group(1)]


# ─── Нормальная длина ─────────────────────────────────────────────────────────


def _format_mm_as_meters(length_mm: float) -> str:
    """Миллиметры в метры для сообщений: 2500 → «2,5», 3000 → «3,0».

    Форматирование числа — общее с габаритами (``app.domain.dimensions``);
    здесь только «хотя бы один знак после запятой», чтобы сообщение не читалось
    как целое число метров.
    """
    text = format_mm_as_meters(length_mm)
    return text if "," in text else f"{text},0"


#: Припуск сырьевой длины над нормальной, мм (спека §8.2). Заготовка длиннее
#: изделия на торцовку, и в наименовании 1С стоит именно заготовка: 2,55 при
#: нормальной 2,5, 2,08 при 2,0. Пока расхождение в этих пределах, это та же
#: длина, и она приводится к нормальной без предупреждения. Больше — уже другая
#: длина (3,0 при 2,7 — 300 мм), ошибка строки: импорт не угадывает.
RAW_LENGTH_ALLOWANCE_MM = 100


@dataclass(frozen=True)
class NormalLength:
    """Результат приведения длины к нормальной ``length_mm`` артикула."""

    length_mm: int | None
    warning: str | None = None
    error: str | None = None


def resolve_normal_length(
    written_mm: int | None,
    lengths: Sequence[ProductLength],
) -> NormalLength:
    """Привести длину из наименования к нормальной ``length_mm`` (спека §8.2).

    Точное совпадение с ``length_mm`` или ``raw_length_mm`` — эта длина.
    Длина больше нормальной не более чем на :data:`RAW_LENGTH_ALLOWANCE_MM` —
    сырьевая заготовка без записи в карточке, приводится к ближайшей меньшей
    нормальной. Дальше не подбираем: 3,0 м и 2,7 м — разные длины, и подмена
    одной другой кредитует склад не тем, что пришло из 1С. Нет подходящей
    длины — ошибка строки, а не тихая замена.
    """
    normal = sorted({round(length.length_mm) for length in lengths if length.length_mm})
    if written_mm is None:
        if len(normal) == 1:
            return NormalLength(normal[0])
        if not normal:
            # Длины нет ни в наименовании 1С, ни у артикула: подставлять
            # нечего. Ошибка называет обе причины, чтобы оператор не искал
            # длину в строке, где её действительно нет.
            return NormalLength(
                None,
                error=(
                    "Длина не определена: в наименовании её нет, "
                    "у артикула она не задана"
                ),
            )
        primary = [
            round(length.length_mm)
            for length in lengths
            if length.is_primary and length.length_mm
        ]
        if primary:
            return NormalLength(min(primary))
        return NormalLength(
            None,
            error="В наименовании не указана длина, у артикула несколько длин",
        )

    if written_mm in normal:
        return NormalLength(written_mm)
    if not normal:
        # У артикула нет ни одной ``length_mm``: приводить не к чему.
        return NormalLength(None, error="У артикула не указана длина")
    for length in lengths:
        if length.raw_length_mm is None or not length.length_mm:
            continue
        if round(length.raw_length_mm) == written_mm:
            return NormalLength(round(length.length_mm))

    # Сырьевая длина, не объявленная в карточке: заготовка выше нормальной на
    # припуск. Приводим к ближайшей меньшей нормальной, пока расхождение в
    # пределах припуска; большую разницу не угадываем (ADR-0077 п.5).
    lower = [value for value in normal if value < written_mm]
    if lower and written_mm - lower[-1] <= RAW_LENGTH_ALLOWANCE_MM:
        return NormalLength(lower[-1])

    if written_mm < normal[0]:
        return NormalLength(
            None,
            error=(
                f"Длина {_format_mm_as_meters(written_mm)} меньше минимальной "
                f"длины артикула ({_format_mm_as_meters(normal[0])})"
            ),
        )
    return NormalLength(
        None,
        error=(
            f"Длина {_format_mm_as_meters(written_mm)} не совпадает с длинами "
            f"артикула ({', '.join(_format_mm_as_meters(value) for value in normal)})"
        ),
    )


def build_length_dimensions(length_mm: int) -> dict | None:
    """Габариты строки ОСВ: ``{"length_mm": …}`` в канонической форме."""
    return canonicalize_dimensions({LENGTH_MM: length_mm})


def describe_length(length_mm: int | None) -> str:
    """Подпись габарита для предпросмотра («2,7 м» / «—»)."""
    return format_dimensions(build_length_dimensions(length_mm) if length_mm else None)


def _card_length_warning(length_mm: int) -> str:
    """Предупреждение «длина взята из карточки» — одно на метры и штуки (#490)."""
    return (
        f"Длина взята из карточки: {describe_length(length_mm)} "
        "(в наименовании не указана)"
    )


@dataclass
class ParsedRemainders:
    """Результат разбора листа: элементы, сводка и источник строк.

    ``header_rows`` — первые строки листа (до шапки), по ним определяется
    склад → участок; для ручного шаблона список пуст.
    """

    sheet_name: str
    total_rows: int
    items: list[RemainderItem]
    summary: SheetSummary
    source_kind: SourceKind
    header_rows: list[list] = field(default_factory=list)
    detected_section_id: int | None = None
    detected_section_name: str | None = None


async def parse_remainders_sheet(
    content: bytes,
    sheet_index: int = 0,
    row_selection: str | None = None,
    column_mapping: dict | None = None,
) -> ParsedRemainders:
    """Разобрать лист, сам выбрав режим: ОСВ 1С или ручной шаблон."""
    from python_calamine import load_workbook

    from app.stock.import_service import _parse_remainders_grid

    workbook = load_workbook(BytesIO(content))
    if sheet_index < 0 or sheet_index >= len(workbook.sheet_names):
        raise ValueError(
            f"Sheet index {sheet_index} not found, "
            f"available sheets: {len(workbook.sheet_names)}"
        )
    sheet = workbook.get_sheet_by_index(sheet_index)
    rows = list(sheet.iter_rows())
    if not rows:
        raise ValueError("Workbook sheet is empty")

    if detect_1c_osv(rows) is not None:
        items, summary = parse_1c_osv_rows(rows, row_selection)
        source_kind: SourceKind = SOURCE_KIND_1C_OSV
        header_rows = rows[:_SECTION_SCAN_ROWS]
    else:
        items, summary = _parse_remainders_grid(
            rows, row_selection, column_mapping=column_mapping
        )
        source_kind = (
            SOURCE_KIND_MANUAL_TEMPLATE
            if detect_manual_template(rows)
            else SOURCE_KIND_UNKNOWN
        )
        header_rows = []
    return ParsedRemainders(
        sheet_name=sheet.name,
        total_rows=len(rows),
        items=items,
        summary=summary,
        source_kind=source_kind,
        header_rows=header_rows,
    )


@dataclass(frozen=True)
class RemainderSheetInfo:
    """Метадата листа файла остатков для вкладок диалога импорта."""

    index: int
    name: str
    kind: SourceKind
    detected_section_id: int | None = None
    detected_section_name: str | None = None


async def describe_remainder_sheets(
    db: AsyncSession,
    content: bytes,
) -> list[RemainderSheetInfo]:
    """Тип каждого листа файла и участок ОСВ-листов без разбора строк."""
    from python_calamine import load_workbook

    workbook = load_workbook(BytesIO(content))
    sections = await _load_stock_sections(db)
    sheets: list[RemainderSheetInfo] = []
    for index, name in enumerate(workbook.sheet_names):
        rows = list(workbook.get_sheet_by_index(index).iter_rows())
        if detect_1c_osv(rows) is not None:
            section_id, section_name = _pick_storage_section(sections, rows)
            sheets.append(
                RemainderSheetInfo(
                    index=index,
                    name=name,
                    kind=SOURCE_KIND_1C_OSV,
                    detected_section_id=section_id,
                    detected_section_name=section_name,
                )
            )
        elif detect_manual_template(rows):
            sheets.append(
                RemainderSheetInfo(
                    index=index, name=name, kind=SOURCE_KIND_MANUAL_TEMPLATE
                )
            )
        else:
            sheets.append(
                RemainderSheetInfo(index=index, name=name, kind=SOURCE_KIND_UNKNOWN)
            )
    return sheets


# ─── Склад → участок ──────────────────────────────────────────────────────────

# Синонимы склада в шапке листа (спека §6.2) → код складского участка.
_SECTION_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("завод ктм склад сырой", "RAW_STOCK"),
    ("склад сыр", "RAW_STOCK"),
    ("подготовительный участок", "PREP_STOCK"),
    ("склад подготовки", "PREP_STOCK"),
    ("склад полуфабриката", "WIP_STOCK"),
    ("склад готовой продукции", "FINISHED_STOCK"),
    ("склад гп", "FINISHED_STOCK"),
)

# Строки шапки, в которых ищется склад (спека §6.2: первые 25 строк).
_SECTION_SCAN_ROWS = 25


async def _load_stock_sections(db: AsyncSession) -> list[Section]:
    """Активные складские участки: raw/wip/finished (без брака и терминала)."""
    rows = await db.execute(
        select(Section)
        .where(Section.is_active.is_(True), Section.type.in_(sorted(STOCK_TYPES)))
        .order_by(Section.id)
    )
    return list(rows.scalars().all())


def _pick_storage_section(
    sections: Sequence[Section],
    rows: Sequence[Sequence],
) -> tuple[int | None, str | None]:
    """Участок по имени склада в шапке; два разных кандидата — авто нет."""
    if not sections:
        return (None, None)
    by_code = {section.code: section for section in sections}
    by_name = {_norm_cell(section.name): section for section in sections}

    candidates: dict[int, Section] = {}
    for row in rows[:_SECTION_SCAN_ROWS]:
        for value in row:
            cell = _norm_cell(value)
            if not cell:
                continue
            exact = by_name.get(cell)
            if exact is not None:
                candidates[exact.id] = exact
            for marker, code in _SECTION_SYNONYMS:
                if marker in cell and (section := by_code.get(code)) is not None:
                    candidates[section.id] = section

    if len(candidates) != 1:
        return (None, None)
    section = next(iter(candidates.values()))
    return (section.id, section.name)


async def resolve_1c_storage_section(
    db: AsyncSession,
    rows: Sequence[Sequence],
) -> tuple[int | None, str | None]:
    """Автоучасток листа ОСВ по названию склада в шапке (спека §6.2)."""
    return _pick_storage_section(await _load_stock_sections(db), rows)


# ─── Матч к артикулу ──────────────────────────────────────────────────────────

# Группы в скобках: «(ЮП-2616)», «(ALS-1103, ЮП-3773)», «(033-00 / ЮП-2630)».
_PARENS_RE = re.compile(r"\(([^()]*)\)")
# Токены вида ЮП-2616 / ALS-917 / АТ-7121 / КП5096.
_SKU_TOKEN_RE = re.compile(r"[A-Za-zА-Яа-яЁё]{2,5}[-–]?\d{3,6}")
# «#033-00» → код «033» (последний сегмент — вариант поставки).
_HASH_CODE_RE = re.compile(r"#\s*(\d+)(?:-\d+)?")
# Разделители внутри скобок: «(ALS-1103, ЮП-3773)», «(033 / ЮП-2630)».
_CANDIDATE_SPLIT_RE = re.compile(r"[,/]")


def _extract_paren_candidates(name: str | None) -> list[str]:
    """Артикулы в скобках: «(ЮП-2616)», «(ALS-1103, ЮП-3773)», «(033-00 / ЮП-2630)».

    Скобки в наименованиях 1С несут авторский артикул — «Профиль алюм.
    #318-00(ЮП-3123)» означает именно ЮП-3123, а «#318-00» — код поставщика.
    """
    if not name:
        return []
    candidates: list[str] = []
    for group in _PARENS_RE.findall(name):
        for chunk in _CANDIDATE_SPLIT_RE.split(group):
            candidate = chunk.strip()
            if candidate:
                candidates.append(candidate)
    return candidates


def _extract_sku_candidates(name: str | None) -> list[str]:
    """Кандидаты-артикулы из наименования 1С (порядок: скобки, токены, ``#N``)."""
    if not name:
        return []
    candidates = _extract_paren_candidates(name)
    candidates.extend(match.group(0) for match in _SKU_TOKEN_RE.finditer(name))
    candidates.extend(match.group(1) for match in _HASH_CODE_RE.finditer(name))

    unique: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in unique:
            unique.append(candidate)
    return unique


@dataclass(frozen=True)
class _Catalog:
    """Плоский справочник артикулов для каскада ``match_sku_cell``."""

    entries: list[SkuEntry]
    product_ids: list[int]
    sku_by_id: dict[int, str]
    groups: AliasGroups
    #: База «артикул + короткое числовое исполнение» → id артикулов:
    #: ``ЮП-2464-1`` даёт ``{"юп-2464": [71]}``. 1С пишет полуфабрикат
    #: ``ЮП-2464-01 ПФ``, токен наименования обрезается до ``ЮП-2464`` —
    #: без этого индекса строка не находит артикул (см. ``variant_products``).
    variant_ids: dict[str, list[int]] = field(default_factory=dict)

    def variant_products(self, candidate: str) -> list[int]:
        """Артикулы, у которых ``candidate`` — база исполнения (``ЮП-2464``)."""
        return self.variant_ids.get(normalize_sku(candidate), [])

    def canonical_id(self, product_id: int) -> int:
        """Представитель группы алиасов (минимальный ``product_id``)."""
        group = self.groups.group_for(product_id)
        if group is None:
            return product_id
        return group.product_ids[0]

    def group_key(self, product_id: int) -> int:
        return self.groups.group_key(product_id) or product_id

    def sku(self, product_id: int) -> str:
        return self.sku_by_id.get(product_id, str(product_id))


_VARIANT_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<variant>\d{1,2})$")


def _variant_base_key(sku: str) -> str | None:
    """База артикула с коротким числовым исполнением: ``ЮП-2464-1`` → ``юп-2464``.

    Исполнение — последний сегмент из одной-двух цифр (``-1``, ``-05``).
    Четырёхзначный номер (``АТ-7121``) — это сам артикул, а не исполнение:
    иначе база ``ат`` склеила бы разные артикулы. Если на одну базу приходится
    два артикула (``МС16-20`` и ``МС16-25``), индекс отдаст оба — вызывающий
    обязан считать это неоднозначностью, а не выбирать первый.
    """
    match = _VARIANT_SUFFIX_RE.match(normalize_sku(sku))
    if match is None:
        return None
    if match.group("variant") == "00":
        # «#033-00» — код поставщика, а не исполнение: база «033» иначе
        # подхватила бы чужую карточку по токену без суффикса.
        return None
    return match.group("base")


async def _load_catalog(db: AsyncSession) -> _Catalog:
    groups = await load_alias_groups(db)
    # Алиас — это ещё одно написание артикула, поэтому он участвует в разборе
    # наименования так же, как SKU. Но только если такого SKU нет отдельной
    # записью: тогда он уже представлен собой, и его группа решает каскад.
    alias_rows = (await db.execute(select(Product.id, Product.aliases))).all()
    aliases_by_id: dict[int, set[str]] = {
        int(product_id): {
            normalize_sku(str(alias)) for alias in (aliases or ()) if alias
        }
        for product_id, aliases in alias_rows
    }
    sku_keys = {
        normalize_sku(sku) for group in groups.groups for sku in group.skus
    }
    entries: list[SkuEntry] = []
    product_ids: list[int] = []
    sku_by_id: dict[int, str] = {}
    for group in groups.groups:
        for product_id, sku in zip(group.product_ids, group.skus, strict=True):
            extra = aliases_by_id.get(product_id, set()) - sku_keys
            entries.append(sku_entry(sku, extra))
            product_ids.append(product_id)
            sku_by_id[product_id] = sku
    variant_ids: dict[str, list[int]] = {}
    for product_id, sku in sku_by_id.items():
        base = _variant_base_key(sku)
        if base is not None:
            variant_ids.setdefault(base, []).append(product_id)
    return _Catalog(
        entries=entries,
        product_ids=product_ids,
        sku_by_id=sku_by_id,
        groups=groups,
        variant_ids=variant_ids,
    )


@dataclass
class _MatchDecision:
    """Решение по строке до загрузки объекта артикула.

    ``unmatched`` — каталог не нашёл ничего (ни кода, ни артикула в
    наименовании, ни точного имени). Только такая строка может получить
    статус ``skipped`` из реестра исключений: неоднозначность и конфликт кода
    с наименованием остаются ошибками — это дефект данных, а не решение
    «строка не наша».
    """

    product_id: int | None = None
    warning: str | None = None
    errors: list[str] | None = None
    unmatched: bool = False


@dataclass
class _NameMatch:
    """Что нашлось в наименовании: группы, id кандидатов, отвергнутые id."""

    group_keys: set[int]
    product_ids: list[int]
    ambiguous_ids: list[int]

    @property
    def ambiguous(self) -> bool:
        return bool(self.ambiguous_ids)

    @property
    def found(self) -> bool:
        return bool(self.group_keys)


def _match_name_candidates(name: str | None, catalog: _Catalog) -> _NameMatch:
    """Сопоставить кандидатов из наименования через ``match_sku_cell``.

    Скобки разбираются первыми и, если дали артикул, код поставщика вне скобок
    не участвует: в «Профиль алюм.#318-00(ЮП-3123)» номер ``318`` из кода
    совпадает с отдельным артикулом ``318``, и без приоритета скобок строка
    становится ложно неоднозначной.
    """
    group_keys: set[int] = set()
    matched_ids: list[int] = []
    ambiguous_ids: list[int] = []

    def collect(candidates: list[str]) -> None:
        for candidate in candidates:
            match = match_sku_cell(candidate, catalog.entries)
            if match.rejected:
                ambiguous_ids.extend(
                    catalog.product_ids[index] for index in match.ambiguous_indexes
                )
                continue
            if match.found and match.index is not None:
                product_id = catalog.product_ids[match.index]
                group_keys.add(catalog.group_key(product_id))
                matched_ids.append(product_id)
                continue
            # Исполнение полуфабриката: токен ``ЮП-2464`` — база артикула
            # ``ЮП-2464-1``, 1С пишет ``ЮП-2464-01 ПФ``. Берём только
            # единственного кандидата: два артикула на одну базу —
            # неоднозначность, а не выбор первого по порядку справочника.
            variants = catalog.variant_products(candidate)
            if len(variants) == 1:
                product_id = variants[0]
                group_keys.add(catalog.group_key(product_id))
                matched_ids.append(product_id)
            elif len(variants) > 1:
                ambiguous_ids.extend(variants)

    paren_candidates = _extract_paren_candidates(name)
    collect(paren_candidates)
    if not group_keys and not ambiguous_ids:
        # Скобки главнее кода поставщика: если артикул в скобках не нашёлся,
        # `#318-00` не подменяет его отдельной карточкой `318` — иначе строка
        # молча уедет на чужое сечение. Токены вне скобок пробуем.
        hash_codes = (
            {match.group(1) for match in _HASH_CODE_RE.finditer(name or "")}
            if paren_candidates
            else set()
        )
        collect([
            candidate
            for candidate in _extract_sku_candidates(name)
            if candidate not in paren_candidates and candidate not in hash_codes
        ])
    return _NameMatch(
        group_keys=group_keys,
        product_ids=matched_ids,
        ambiguous_ids=ambiguous_ids,
    )


def _ambiguous_message(catalog: _Catalog, product_ids: list[int]) -> str:
    skus = sorted({catalog.sku(product_id) for product_id in product_ids})
    return f"Артикул неоднозначен: {', '.join(skus)}"


def _ambiguous_decision(catalog: _Catalog, name: _NameMatch) -> _MatchDecision:
    ids = name.ambiguous_ids or name.product_ids
    return _MatchDecision(errors=[_ambiguous_message(catalog, ids)])


def _decide_code_match(
    item: RemainderItem,
    *,
    code_product_id: int,
    name: _NameMatch,
    catalog: _Catalog,
) -> _MatchDecision:
    """Код приоритетен: расхождение с наименованием — ошибка, не перепривязка."""
    if name.ambiguous:
        return _ambiguous_decision(catalog, name)
    code_group = catalog.group_key(code_product_id)
    if name.found and name.group_keys != {code_group}:
        # Все кандидаты группы, а не первый: иначе сообщение прячет, что
        # наименование указывает на несколько карточек одной группы.
        name_skus = sorted({catalog.sku(product_id) for product_id in name.product_ids})
        return _MatchDecision(
            errors=[
                f"Код {item.source_code} привязан к {catalog.sku(code_product_id)}, "
                f"в наименовании {', '.join(name_skus)}"
            ]
        )
    return _MatchDecision(product_id=catalog.canonical_id(code_product_id))


def _decide_name_match(
    item: RemainderItem,
    *,
    name: _NameMatch,
    catalog: _Catalog,
) -> _MatchDecision | None:
    """Матч без кода: одна группа из наименования или ``None`` (нужно имя)."""
    if name.ambiguous:
        return _ambiguous_decision(catalog, name)
    if len(name.group_keys) > 1:
        return _ambiguous_decision(catalog, name)
    if name.found:
        return _MatchDecision(product_id=catalog.canonical_id(name.product_ids[0]))
    return None


@dataclass(frozen=True)
class _SkippedRegistry:
    """Прочитанный реестр исключений: код первичен, имя — запасной ключ.

    Строка ищется сначала по коду номенклатуры 1С, потом по нормализованному
    наименованию: код — стабильный ключ, имя — способ поймать позицию, у
    которой в 1С поменялся код.
    """

    by_code: dict[str, Product1CSkipped]
    by_name: dict[str, Product1CSkipped]

    def match(self, item: RemainderItem) -> Product1CSkipped | None:
        if item.source_code:
            entry = self.by_code.get(item.source_code)
            if entry is not None:
                return entry
        name_norm = _norm_cell(item.source_name)
        if not name_norm:
            return None
        return self.by_name.get(name_norm)


async def _load_skipped(
    db: AsyncSession,
    items: Sequence[RemainderItem],
) -> _SkippedRegistry:
    """Реестр исключений (#464) только по ключам строк, которые не нашлись.

    Читаются лишь записи, способные совпасть: полная выгрузка реестра на
    каждом предпросмотре росла бы вместе с ним, а строки файла дают точный
    набор кодов и имён.
    """
    codes = {item.source_code for item in items if item.source_code}
    names = {_norm_cell(item.source_name) for item in items if item.source_name}
    conditions = []
    if codes:
        conditions.append(Product1CSkipped.code.in_(codes))
    if names:
        conditions.append(Product1CSkipped.name_norm.in_(names))
    if not conditions:
        return _SkippedRegistry(by_code={}, by_name={})

    rows = (
        await db.scalars(select(Product1CSkipped).where(or_(*conditions)))
    ).all()
    by_code: dict[str, Product1CSkipped] = {}
    by_name: dict[str, Product1CSkipped] = {}
    for row in rows:
        if row.code:
            by_code[row.code] = row
        if row.name_norm:
            by_name[row.name_norm] = row
    return _SkippedRegistry(by_code=by_code, by_name=by_name)


async def _lookup_1c_products(
    db: AsyncSession,
    items: Sequence[RemainderItem],
) -> None:
    """Привязать строки ОСВ к артикулам (спека §5, ADR-0089), in-place.

    Порядок:

    1. служебная строка → ``skipped/service_row``;
    2. реестр исключений ``product_1c_skipped`` по имени приоритетнее реестра
       внешних наименований: «не наше» побеждает, пока запись не снята явно;
    3. точный ``name_norm`` из ``product_source_names`` → артикул. Если код
       1С привязан к другому артикулу (в смысле групп эквивалентов), строка
       **не** привязывается: ошибка называет оба, решает оператор;
    4. код номенклатуры 1С → артикул;
    5. артикул в наименовании (прежний разбор токенов);
    6. точное ``products.name``, если оно единственно в каталоге;
    7. иначе ``invalid``; подсказки оператору ничего не привязывают.

    Любой матч приводится к канону группы алиасов; кандидаты из разных групп —
    ошибка строки. Артикулы не создаются. Реестр исключений не глушит
    неоднозначность и конфликт двух явных привязок: это дефект данных.
    """
    rows_items = [
        item for item in items if item.source_code and item.status != "skipped"
    ]
    if not rows_items:
        return

    catalog = await _load_catalog(db)
    # Реестр исключений читается один раз: он нужен и для приоритета над
    # реестром внешних наименований, и для «каталог ничего не нашёл».
    skipped = await _load_skipped(db, rows_items)
    source_products = await _load_source_name_products(
        db, [item.source_name for item in rows_items]
    )
    codes = {
        canonical
        for item in rows_items
        if (canonical := canonicalize_1c_code(item.source_code))
    }
    code_rows = (
        await db.execute(
            select(Product1CCode.code, Product1CCode.product_id).where(
                # Код в базе может быть записан с ведущими нулями или
                # Excel-хвостом (старые привязки): «0000014471» и «14471» —
                # один код (ADR-0077).
                canonicalize_1c_code_sql(Product1CCode.code).in_(codes)
            )
        )
    ).all()
    code_products: dict[str, int] = {}
    ambiguous_codes: set[str] = set()
    for code, product_id in code_rows:
        canonical = canonicalize_1c_code(code)
        if canonical is None:
            continue
        known = code_products.setdefault(canonical, int(product_id))
        if known != int(product_id):
            # Один код в двух написаниях привязан к разным артикулам —
            # дефект справочника, а не повод выбрать последний молча.
            ambiguous_codes.add(canonical)

    decisions: dict[int, _MatchDecision] = {}
    pending: list[RemainderItem] = []
    for item in rows_items:
        if is_service_row(item.source_name):
            _mark_skipped(item, SKIP_REASON_SERVICE_ROW, SKIP_LABEL_SERVICE_ROW)
            continue
        canonical = canonicalize_1c_code(item.source_code) or ""
        if canonical in ambiguous_codes:
            decisions[id(item)] = _MatchDecision(
                errors=[
                    f"Код {item.source_code} привязан к разным артикулам "
                    "в справочнике"
                ]
            )
            continue

        source_product_id = source_products.get(
            normalize_source_name(item.source_name or "")
        )
        if source_product_id is not None and not item.errors:
            skipped_by_name = skipped.by_name.get(
                normalize_name_text(item.source_name)
            )
            if skipped_by_name is not None:
                # Реестр исключений приоритетнее соответствия (ADR-0089 п.5).
                _mark_skipped(
                    item,
                    skipped_by_name.reason,
                    SKIP_LABEL_IN_REGISTRY,
                    skipped_by_name.note,
                )
                continue
            code_product_id = code_products.get(canonical)
            if (
                code_product_id is not None
                and catalog.group_key(source_product_id)
                != catalog.group_key(code_product_id)
            ):
                # Две явные привязки расходятся: строка не привязывается,
                # сообщение называет оба артикула, перепривязки нет.
                decisions[id(item)] = _MatchDecision(
                    errors=[
                        f"Код {item.source_code} привязан к "
                        f"{catalog.sku(code_product_id)}, наименование — к "
                        f"{catalog.sku(source_product_id)}: "
                        "выберите артикул вручную"
                    ]
                )
                continue
            decisions[id(item)] = _MatchDecision(
                product_id=catalog.canonical_id(source_product_id)
            )
            continue

        name = _match_name_candidates(item.source_name, catalog)
        code_product_id = code_products.get(canonical)
        if code_product_id is not None:
            decisions[id(item)] = _decide_code_match(
                item,
                code_product_id=code_product_id,
                name=name,
                catalog=catalog,
            )
            continue
        decision = _decide_name_match(item, name=name, catalog=catalog)
        if decision is not None:
            decisions[id(item)] = decision
        else:
            pending.append(item)

    # Точное наименование — только если оно единственно в каталоге
    # (ADR-0089 п.3: имена карточек не уникальны).
    if pending:
        by_name = await load_products_by_exact_name(
            db, [item.source_name for item in pending if item.source_name]
        )
        for item in pending:
            matches = by_name.get(normalize_name_text(item.source_name), [])
            if not matches:
                decisions[id(item)] = _MatchDecision(
                    errors=[
                        f"Код {item.source_code} не привязан к артикулу, "
                        "в наименовании артикул не найден"
                    ],
                    unmatched=True,
                )
                continue
            if len(matches) > 1:
                decisions[id(item)] = _MatchDecision(
                    errors=[
                        _ambiguous_message(catalog, [product.id for product in matches])
                    ]
                )
                continue
            canonical_id = catalog.canonical_id(matches[0].id)
            decisions[id(item)] = _MatchDecision(
                product_id=canonical_id,
                warning="Сопоставлено по наименованию",
            )

    product_ids = {
        decision.product_id
        for decision in decisions.values()
        if decision.product_id is not None
    }
    by_id: dict[int, Product] = {}
    if product_ids:
        loaded = await db.execute(select(Product).where(Product.id.in_(product_ids)))
        by_id = {product.id: product for product in loaded.scalars()}

    for item in rows_items:
        decision = decisions.get(id(item))
        if decision is None:
            continue
        if decision.errors:
            entry = skipped.match(item) if decision.unmatched and not item.errors else None
            if entry is not None:
                # Разобранная строка: не ошибка и не импорт. Причина остаётся в
                # строке — в предпросмотре её видно рядом с прочерком в ошибках.
                item.status = "skipped"
                item.skip_reason = entry.reason
                item.skip_reason_label = SKIP_LABEL_IN_REGISTRY
                item.skip_note = entry.note
                continue
            item.errors.extend(decision.errors)
            item.status = "invalid"
            continue
        product = by_id.get(decision.product_id) if decision.product_id else None
        if product is None:
            continue
        _attach_remainder_product(item, product, warning=decision.warning)
        # Для ОСВ колонка «Артикул» предпросмотра — найденный артикул:
        # кода артикула в выгрузке нет, `sku` до матча пуст.
        item.sku = product.sku or ""


# ─── Метры → штуки ────────────────────────────────────────────────────────────


async def _load_lengths_by_product(
    db: AsyncSession,
    product_ids: Sequence[int],
) -> dict[int, list[ProductLength]]:
    if not product_ids:
        return {}
    rows = (
        await db.execute(
            select(ProductLength)
            .where(ProductLength.product_id.in_(list(product_ids)))
            .order_by(ProductLength.id)
        )
    ).scalars()
    by_product: dict[int, list[ProductLength]] = {}
    for length in rows:
        by_product.setdefault(length.product_id, []).append(length)
    return by_product


def _unit_error(unit_raw: str | None) -> str:
    if not unit_raw or not unit_raw.strip():
        return "Не указана единица измерения"
    return f"Единица измерения '{unit_raw.strip()}' не поддерживается"


def _residue_warning(*, total_mm: int, pieces: int, length_mm: int) -> str:
    """Предупреждение о короткой штуке — одинаковое на обеих позициях строки.

    Тексты зафиксированы грилингом 27.11.2026 (#495): оператор видит и
    нормальную длину, и сколько целых штук из неё вышло.
    """
    remainder = _format_mm_as_meters(total_mm - pieces * length_mm)
    if pieces == 0:
        return (
            f"Остаток {remainder} м короче нормальной длины "
            f"{_format_mm_as_meters(length_mm)} м — импортируется одной штукой "
            f"{remainder} м"
        )
    return (
        f"Остаток {remainder} м после {pieces} шт × "
        f"{_format_mm_as_meters(length_mm)} м — импортируется одной штукой "
        f"{remainder} м"
    )


def _split_meters_item(
    item: RemainderItem,
    *,
    total_mm: int,
    length_mm: int,
) -> list[RemainderItem]:
    """Метры строки ОСВ → позиции «целые штуки» и «короткий остаток» (#495).

    Дробных штук нет: целые — ``floor(total_mm / length_mm)``, остаток метров
    от 1 мм становится отдельной позицией ``1 шт × остаток``. Остаток меньше
    миллиметра — не позиция (округление до мм), предупреждения нет.
    """
    pieces = total_mm // length_mm
    remainder = total_mm - pieces * length_mm
    if pieces == 0:
        if remainder < 1:
            return []
        item.part = 0
        item.residue = True
        item.quantity = 1.0
        item.dimensions = build_length_dimensions(remainder)
        item.dimensions_label = describe_length(remainder)
        item.warnings.append(
            _residue_warning(total_mm=total_mm, pieces=0, length_mm=length_mm)
        )
        return [item]

    item.part = 0
    item.residue = False
    item.quantity = float(pieces)
    item.dimensions = build_length_dimensions(length_mm)
    item.dimensions_label = describe_length(length_mm)
    positions = [item]
    if remainder < 1:
        return positions

    warning = _residue_warning(
        total_mm=total_mm, pieces=pieces, length_mm=length_mm
    )
    # Предупреждение стоит на обеих позициях: строка предпросмотра у них
    # одинаковая по высоте, и оператор видит одну причину, а не половину.
    item.warnings.append(warning)
    positions.append(
        replace(
            item,
            part=1,
            residue=True,
            quantity=1.0,
            dimensions=build_length_dimensions(remainder),
            dimensions_label=describe_length(remainder),
            # Метры — «что было в файле»: производная короткая позиция их не
            # несёт, иначе аудит показал бы одно и то же дважды (#495).
            source_quantity_m=None,
            # Свой список ошибок: маркеры наименования пишут причину в каждую
            # позицию отдельно, общий список дал бы дубль текста. Предупреждения
            # наследуются целиком: к моменту replace в item.warnings уже лежит
            # и warning остатка, и ранние («длина взята из карточки»). Пустой
            # список разъехался бы с основной позицией и с предсказанной высотой
            # строки, которая считается по номеру строки.
            errors=list(item.errors),
            warnings=list(item.warnings),
        )
    )
    return positions


def _resolve_pcs_dimensions(
    item: RemainderItem,
    lengths: Sequence[ProductLength],
) -> None:
    """Длина штучной строки ОСВ (ADR-0077): из наименования, иначе из карточки.

    У штук длина — ось остатка: 0,9 м и 2,7 м не складываются. Буква размера
    К/Н/Т/М в наименовании главнее карточки. Длины может не быть в
    ``product_lengths`` — это отставание справочника, а не дефект строки:
    остаток импортируется по наименованию с предупреждением. Если буквы нет,
    берётся единственная/основная длина карточки; несколько длин без основной
    или ни одной — предупреждение, строка импортируется без длины.
    """
    registered = sorted(
        {round(length.length_mm) for length in lengths if length.length_mm}
    )
    written_mm = parse_pcs_length_from_name(item.source_name)
    if written_mm is None:
        # Обычная запись длины в метрах («Уголок 10*10 3,0 шт»). Буква размера
        # главнее, потому что «М» в артикуле порога — не единица измерения.
        written_mm = parse_length_from_name(item.source_name)
        if written_mm is not None:
            # Объявленная сырьевая длина важнее совпадения цифр: 2,75 на
            # карточке с raw 2750 — это нормальная 2,7, как и у метров (§8.3).
            resolved = resolve_normal_length(written_mm, lengths)
            if resolved.length_mm is not None:
                written_mm = resolved.length_mm
    if written_mm is not None:
        item.dimensions = build_length_dimensions(written_mm)
        item.dimensions_label = describe_length(written_mm)
        if written_mm not in registered:
            known = (
                f" ({', '.join(describe_length(value) for value in registered)})"
                if registered
                else ""
            )
            item.warnings.append(
                f"Длина {describe_length(written_mm)} не указана в карточке "
                f"артикула{known} — строка импортируется по наименованию"
            )
        return

    resolved = resolve_normal_length(None, lengths)
    if resolved.length_mm is not None:
        item.dimensions = build_length_dimensions(resolved.length_mm)
        item.dimensions_label = describe_length(resolved.length_mm)
        item.warnings.append(_card_length_warning(resolved.length_mm))
        return

    # Текст причины — тот же, что у метров: одно правило длины, а не два.
    item.warnings.append(
        f"{resolved.error} — строка импортируется без длины"
    )


async def resolve_1c_osv_quantities(
    db: AsyncSession,
    items: list[RemainderItem],
) -> None:
    """Длина, штуки и единицы строк ОСВ (спека §6.3, §8), in-place.

    Требует уже выполненного ``_lookup_1c_products``: длина приводится к
    ``length_mm`` найденного артикула, штуки — ``floor(метры / длина)``.
    Остаток метров от 1 мм становится отдельной короткой позицией строки
    (``part=1``, ``residue=True``): дробных штук не создаётся, материал не
    теряется (#495).
    """
    lengths_by_product = await _load_lengths_by_product(
        db, [item.product_id for item in items if item.product_id is not None]
    )
    # Единица не поддерживается, но артикул мог найтись ложно (номер цвета в
    # скобках совпал с чужим SKU). Если строка при этом записана в реестре
    # исключений, оператору честнее показать «есть в исключениях»: решение
    # каталога объясняет строку, а «нет совпадения» рядом с ним читается как
    # ошибка данных. Пропуск в обоих случаях одинаковый — меняется только
    # подпись.
    unit_skipped_candidates = [
        item
        for item in items
        if item.product_id is not None
        and _classify_unit(item.source_unit or "") == "other"
    ]
    skipped_registry = (
        await _load_skipped(db, unit_skipped_candidates)
        if unit_skipped_candidates
        else _SkippedRegistry(by_code={}, by_name={})
    )

    # Итерируем по снимку: одна строка может дать две позиции, и обе встают
    # на её место. `items[:]` сохраняет объект списка — на него ссылаются
    # вызывающие (ParsedRemainders, кэш предпросмотра).
    resolved_items: list[RemainderItem] = []
    for item in items:
        if item.product_id is None:
            # Артикул не найден — его ошибка уже стоит, единицы не добавляем.
            resolved_items.append(item)
            continue
        unit_kind = _classify_unit(item.source_unit or "")
        if unit_kind == "other":
            # Плёнки, м², кг и прочие единицы MES не ведёт: это не дефект
            # данных, а строка «не наша». Ошибка заставила бы разбирать её
            # руками каждый прогон; пропуск с причиной — честное решение
            # заказчика (26.11.2026), а не тихое проглатывание.
            item.status = "skipped"
            item.skip_reason = SKIP_REASON_NOT_MES
            item.skip_reason_label = (
                SKIP_LABEL_IN_REGISTRY
                if skipped_registry.match(item) is not None
                else SKIP_LABEL_NO_MATCH
            )
            item.skip_note = _unit_error(item.source_unit)
            resolved_items.append(item)
            continue
        if unit_kind == "pcs":
            # Штуки как есть, но длина остаётся осью остатка: у профилей
            # разной длины разные SKU-остатки (ADR-0077).
            _resolve_pcs_dimensions(
                item, lengths_by_product.get(item.product_id, [])
            )
            resolved_items.append(item)
            continue

        meters = item.source_quantity_m
        if meters is None:
            resolved_items.append(item)
            continue

        written_mm = parse_length_from_name(item.source_name)
        resolved = resolve_normal_length(
            written_mm, lengths_by_product.get(item.product_id, [])
        )
        if resolved.warning:
            item.warnings.append(resolved.warning)
        if resolved.error or resolved.length_mm is None:
            item.errors.append(resolved.error or "Не удалось определить длину артикула")
            item.status = "invalid"
            resolved_items.append(item)
            continue

        length_mm = resolved.length_mm
        if written_mm is None:
            # Длины в строке 1С нет: штуки считаются по длине карточки.
            # Показываем её оператору, чтобы расчёт не выглядел взятым из воздуха.
            item.warnings.append(_card_length_warning(length_mm))
        total_mm = round(Decimal(str(meters)) * 1000)
        resolved_items.extend(
            _split_meters_item(item, total_mm=total_mm, length_mm=length_mm)
        )

    items[:] = resolved_items


# ─── Выполненные операции по маркерам наименования (#468) ─────────────────────

#: Профиль маршрута, по которому собирается префикс: та же «Упаковочная карта
#: РП», что у плана. Правила цвета/пресса — данные профиля, а не константы.
_PACKAGING_PROFILE_CODE = "packaging_map_rp"
_COLOR_RULE_CODE = "anod_colors"
_PRESS_RULE_CODE = "press_types"
_ANODIZING_SECTION = "ANODIZING"
_PRESSING_SECTION = "PRESSING"
_FINISHED_STOCK_SECTION = "FINISHED_STOCK"


async def _load_packaging_profile(db: AsyncSession) -> RouteRuleProfile | None:
    return (
        await db.execute(
            select(RouteRuleProfile)
            .where(
                RouteRuleProfile.code == _PACKAGING_PROFILE_CODE,
                RouteRuleProfile.is_active.is_(True),
            )
            .limit(1)
        )
    ).scalar_one_or_none()


def _marker_vocabulary(rules, operation_names: dict[str, str]) -> ColorVocabulary:
    """Словарь цвета/пресса из правил профиля и имён операций участков.

    Ключевые слова берутся из действий ``set_operation_by_mapping``: порядок
    правила значим (составные цвета стоят раньше общих).
    """
    color_keywords: list[tuple[str, str]] = []
    press_keywords: list[tuple[str, str]] = []
    for rule in rules:
        rule_code = rule.code
        if rule_code not in {_COLOR_RULE_CODE, _PRESS_RULE_CODE}:
            continue
        target = color_keywords if rule_code == _COLOR_RULE_CODE else press_keywords
        for action in rule.actions or []:
            if str(action.get("action") or "") != "set_operation_by_mapping":
                continue
            for entry in action.get("mapping") or []:
                keyword = str(entry.get("keyword") or "").lower()
                code = str(entry.get("operation_code") or "")
                if keyword and code:
                    target.append((keyword, code))
    color_codes = {code for _, code in color_keywords}
    names = {
        code: operation_names[code]
        for code in color_codes
        if code in operation_names
    }
    return ColorVocabulary(
        color_keywords=tuple(color_keywords),
        color_names=names,
        press_keywords=tuple(press_keywords),
    )


async def _load_marker_products(
    db: AsyncSession, product_ids: set[int]
) -> tuple[dict[int, Product], dict[int, set[str]]]:
    """Продукты строк и их «якоря» — все написания группы алиасов.

    Суффикс ``-NN`` считается цветом только сразу после якоря. Якорь — SKU
    любого участника группы, а не только канона: 1С пишет ``ЮП-3473-06``, а
    канон группы — ``ЮП-2910``. Алиас, совпавший с SKU другого продукта,
    якорем не становится: он уже представлен своей карточкой (правило
    ``_load_catalog``).
    """
    groups = await load_alias_groups(db)
    expanded: set[int] = set(product_ids)
    for product_id in product_ids:
        group = groups.group_for(product_id)
        if group is not None:
            expanded.update(group.product_ids)
    products = {
        product.id: product
        for product in (
            await db.execute(
                select(Product)
                .options(selectinload(Product.processing_flags))
                .where(Product.id.in_(expanded))
            )
        ).scalars()
    }
    all_skus = {
        normalize_sku(sku)
        for sku in (await db.scalars(select(Product.sku))).all()
        if sku
    }
    anchors: dict[int, set[str]] = {}
    for product_id in product_ids:
        group = groups.group_for(product_id)
        member_ids = group.product_ids if group is not None else (product_id,)
        members = [
            products[member_id]
            for member_id in member_ids
            if member_id in products
        ]
        skus = {normalize_sku(member.sku) for member in members} - {""}
        aliases = {
            normalize_sku(alias)
            for member in members
            for alias in (member.aliases or [])
        } - all_skus - {""}
        anchors[product_id] = skus | aliases
    return products, anchors


def _prefix_steps(route, target_section: str) -> list:
    """Шаги маршрута до последнего этапа ``target_section`` включительно.

    Этап — участок целиком: у ``ANODIZING`` две группы (цвет и упаковка),
    и ``PACK_SPUNBOND``/``PACK_STRETCH`` входят в префикс вместе с цветом.
    Транспортные и незначимые операции пропускаются: ось остатка состоит из
    ``operation_code`` справочника, а не из проходов склада.
    """
    target_steps = [
        step for step in route.steps if step.section_code == target_section
    ]
    if not target_steps:
        return []
    last_sequence = max(step.sequence for step in target_steps)
    seen: set[str] = set()
    steps = []
    for step in route.steps:
        if step.sequence > last_sequence:
            continue
        if not step.operation_code or not step.is_significant:
            continue
        if step.operation_code in seen:
            continue
        seen.add(step.operation_code)
        steps.append(step)
    return steps


def _stage_entry(step, batch) -> dict:
    """Развёрнутый справочником элемент оси — как у ``resolve_completed_stages``.

    Код берётся из шага маршрута, а не подбирается по имени: у ANOD_01 и C0
    одно имя «Серебро», и разрешение по имени молча подменило бы код (ADR-0061).
    """
    section = batch.sections_by_code.get(step.section_code)
    operation = next(
        (
            op
            for ops in batch.ops_by_section_group.values()
            for op in ops
            if op.operation_code == step.operation_code
        ),
        None,
    )
    return {
        "sequence": step.sequence,
        "section_code": step.section_code,
        "section_name": step.section_name,
        "section_icon": section.icon if section is not None else None,
        "section_icon_color": section.icon_color if section is not None else None,
        "operation_code": step.operation_code,
        "operation_name": step.operation_name,
        "op_icon": operation.icon if operation is not None else None,
        "op_icon_color": operation.icon_color if operation is not None else None,
        "is_significant": step.is_significant,
    }


def _invalidate(item: RemainderItem, *messages: str) -> None:
    """Строка остаётся видимой ошибкой с причиной — не угадываем."""
    item.errors.extend(messages)
    item.status = "invalid"


async def resolve_1c_osv_completed_operations(
    db: AsyncSession,
    items: Sequence[RemainderItem],
) -> None:
    """Заполнить ось выполненных операций по маркерам наименования, in-place.

    Маршрут собирается тем же профилем, что у плана, но **не сохраняется**:
    остатку нужен только префикс операций (ADR-0055, ADR-0061). Строка без
    маркеров получает пустой список — «прошёл маршрут, операций не было», а
    не ``None``: иначе остаток не выдаётся в маршрут (ADR-0055 п.6).

    Полуфабрикат (``ПФ``) лежит на «Складе готовой продукции»: заказчик
    считает склады сырья и ГП едиными (26.11.2026), поэтому участок листа для
    таких строк не подходит.

    Без профиля маршрута разбор не выполняется: непросеянная база — это не
    дефект строки, и превращать весь предпросмотр в ошибки нельзя.
    """
    candidates = [
        item
        for item in items
        if item.status == "valid" and item.product_id is not None
    ]
    if not candidates:
        return

    profile = await _load_packaging_profile(db)
    if profile is None:
        return

    batch = await load_route_build_batch_cache(db, profile)
    vocabulary = _marker_vocabulary(batch.rules, batch.operation_name_by_code)
    if not vocabulary.color_keywords and not vocabulary.press_keywords:
        return

    finished = (
        await db.execute(
            select(Section).where(Section.code == _FINISHED_STOCK_SECTION)
        )
    ).scalar_one_or_none()

    products, anchors_by_product = await _load_marker_products(
        db, {item.product_id for item in candidates if item.product_id is not None}
    )

    for item in candidates:
        product = products.get(item.product_id)  # type: ignore[arg-type]
        if product is None:
            continue
        markers = extract_osv_markers(
            item.source_name,
            anchors=anchors_by_product.get(product.id, set()),
            vocabulary=vocabulary,
        )
        if markers.errors:
            _invalidate(item, *markers.errors)
            continue
        if markers.color_code is not None and markers.color_name is None:
            _invalidate(
                item,
                f"Цвет {markers.color_code} не найден в справочнике операций",
            )
            continue
        if not markers.has_markers:
            item.completed_operations_raw = ""
            continue
        if markers.is_semi_finished and markers.color_code is None:
            # ПФ означает анодирование, но без цвета операция неизвестна;
            # подставлять первый цвет справочника значило бы угадывать.
            _invalidate(item, "ПФ без цвета: не удалось определить цвет")
            continue
        if markers.is_semi_finished and finished is None:
            _invalidate(
                item,
                "Участок «Склад готовой продукции» не найден — "
                "полуфабрикат некуда положить",
            )
            continue

        payload = {
            "product_id": product.id,
            "source_name": item.source_name,
            # Слово важнее имени операции: у C35 и ANOD_05 одно имя «Чёрный»,
            # и маршрут по имени подменил бы код первым по порядку.
            "color": markers.color_keyword or markers.color_name,
            "operation": markers.press_keyword,
            "output_kind": "П/ф" if markers.is_semi_finished else "ГП",
        }
        route = await build_route_from_profile(
            db, profile, payload, product=product, batch=batch
        )
        if route.error:
            _invalidate(item, f"Маршрут не собран: {route.error}")
            continue

        target_section = (
            _ANODIZING_SECTION
            if markers.color_code or markers.is_semi_finished
            else _PRESSING_SECTION
        )
        prefix = _prefix_steps(route, target_section)
        if not prefix:
            _invalidate(
                item,
                f"В маршруте нет пройденных операций участка {target_section}",
            )
            continue

        # Имена — для предпросмотра и совместимости; точные коды — в
        # completed_stages, чтобы ось не зависела от неоднозначных имён.
        item.completed_operations_raw = ", ".join(
            step.operation_name for step in prefix
        )
        item.completed_stages = [_stage_entry(step, batch) for step in prefix]
        if markers.is_semi_finished and finished is not None:
            item.target_section_id = finished.id
            item.target_section_name = finished.name
