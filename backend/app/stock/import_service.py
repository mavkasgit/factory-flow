"""Сервис для импорта остатков из Excel в Stock Ledger.

Содержит:
* ``parse_remainders_excel`` — парсинг Excel-файла с остатками.
* ``apply_remainders_import`` — создание ``StockTransaction`` через
  ``StockCommandService``, с опцией очистки существующих остатков.
* ``generate_remainders_template_for_location`` — генерация шаблона .xlsx.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from sqlalchemy import func, or_, select

from app.core.sorting import SortClause, parse_sort, sort_items
from app.domain.dimensions import (
    DIMENSIONLESS_LABEL,
    LENGTH_MM,
    DimensionsValidationError,
    canonicalize_dimensions,
    format_dimensions,
    parse_length_m_to_mm,
)
from app.models.product import Product, Product1CCode, ProductSourceName
from app.models.product_1c_skipped import Product1CSkipped
from app.models.route import SectionOperation
from app.models.section import Section
from app.models.user import User
from app.services.action_journal_service import action_journal_service
from app.services.dimension_validation import (
    MissingDimensionsError,
    resolve_product_dimensions,
)
from app.services.excel_import import parse_row_selection
from app.services.import_column_resolver import detect_header_row, resolve_columns
from app.services.import_normalization import (
    SkuEntry,
    canonicalize_1c_code,
    canonicalize_1c_code_sql,
    match_sku_cell,
    normalize_sku,
    normalize_sku_sql,
    numeric_sku_key,
    sku_compound_parts,
    sku_entry,
    sku_loose,
    sku_loose_sql,
)
from app.services.material_operations import (
    canonicalize_completed_operations,
    format_completed_operations_label,
)
from app.services.product_alias_groups import load_alias_groups
from app.services.route_storage_classifier import (
    is_production_section,
    is_terminal_section,
)
from app.services.source_names import is_service_row, normalize_source_name
from app.stock.import_models import (
    StockImportBatch,
    StockImportBatchStatus,
    StockImportRow,
    StockImportRowStatus,
)
from app.stock.models import QualityState, Reason, StockBalance
from app.stock.services import StockCommand, StockCommandService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# Дефолтный column_mapping остатков — источник заголовков, псевдонимов и
# позиций колонок (issue #15). Живёт в JSON-файле ``remainders_columns.json``,
# а не в таблице шаблонов импорта: это системный дефолт импорта остатков,
# а не пользовательский шаблон (ADR-0003, «Обновление»). Используется, когда
# вызывающий код не передал собственный mapping (старые прямые вызовы, тесты).


@lru_cache(maxsize=1)
def load_remainders_default_mapping() -> dict:
    """Загружает дефолтный ``column_mapping`` импорта остатков из JSON."""
    path = Path(__file__).with_name("remainders_columns.json")
    return json.loads(path.read_text(encoding="utf-8"))


_REMAINDERS_DEFAULT_MAPPING: dict = load_remainders_default_mapping()

# Потолок одной страницы предпросмотра остатков. Диалог импорта показывает
# лист целиком (без клиентской пагинации), поэтому просит страницу этого
# размера: при старом потолке в 500 строк оператор видел только первую часть
# ОСВ и не мог добрать остальные. Потолок остаётся, чтобы гигантская выгрузка
# не положила браузер и ответ; строки за потолком достаются фильтром/поиском —
# они применяются до нарезки страницы.
PREVIEW_ITEMS_MAX_LIMIT = 5000


# ─── Data classes ──────────────────────────────────────────────────────────────


@dataclass
class RemainderItem:
    """Одна строка из Excel-файла с остатками после парсинга."""

    source_row_number: int
    sku: str
    quantity: float | None
    comment: str | None
    product_id: int | None
    product_name: str | None
    status: Literal["valid", "invalid", "skipped"]
    errors: list[str]
    raw_values: list[str]
    warnings: list[str] = field(default_factory=list)
    matched_sku: str | None = None
    completed_operations_raw: str | None = None
    # Резолвнутые пройденные этапы (поднабор ops_dict). Всегда список:
    # «этапов нет» — это `[]`, а `None` в ответе предпросмотра роняет клиент
    # (он читает `.length`) и смешивает «не зафиксировано» (это состояние
    # несёт `completed_operations_raw`) со списком.
    completed_stages: list[dict] = field(default_factory=list)
    # NEW: имя целевой секции из Excel
    target_section_name: str | None = None
    # NEW: ID целевой секции (None если не найдена или не указана)
    target_section_id: int | None = None
    # Сырое значение и резолвнутый статус качества из колонки «Статус качества»
    quality_state_raw: str | None = None
    quality_state: QualityState = QualityState.GOOD
    # NEW (ADR-0003, п. 3): сырое значение колонки «Длина» (метры, как в Excel)
    length_raw: str | None = None
    # NEW: габариты строки, например {"length_mm": 2700}; None = безразмерные
    dimensions: dict | None = None
    # NEW: подпись габарита для предпросмотра («2,7 м» / «—»)
    dimensions_label: str = DIMENSIONLESS_LABEL
    # ОСВ 1С (#458, спека §5.2): код номенклатуры, наименование и единица из
    # выгрузки, метры из «Конечного сальдо / Количество». У ручного шаблона
    # всё это ``None`` — источник в файле не фиксировался.
    source_code: str | None = None
    source_name: str | None = None
    source_unit: str | None = None
    source_quantity_m: float | None = None
    # Реестр исключений (#464): строка разобрана человеком и не является
    # ошибкой. `reason` — код (not_mes/purchased/no_catalog), `label` — его
    # подпись для предпросмотра, `note` — пометка из реестра. Статус такие
    # строки получают `skipped` и в импорт не попадают.
    skip_reason: str | None = None
    skip_reason_label: str | None = None
    skip_note: str | None = None
    # ОСВ 1С (#495): одна строка файла может дать две позиции — целые штуки
    # нормальной длины (``part=0``) и короткий остаток метров (``part=1``).
    # Пара ``(source_row_number, part)`` — ключ позиции: React-ключ
    # предпросмотра, связь строки истории с её проводкой. ``residue`` помечает
    # короткую позицию; обе живут только в памяти, в БД позиция — обычная
    # строка ``stock_import_rows`` со своим ``stock_transaction_id``.
    part: int = 0
    residue: bool = False


@dataclass
class SheetSummary:
    """Сводка по результатам парсинга листа Excel."""

    total: int
    valid: int
    invalid: int
    quantity_total: float
    # Разобранные строки (#464, нулевой остаток ОСВ #492) — не ошибки и не
    # импорт: причина в `skip_reason`, счётчик — в `summary.skipped`.
    skipped: int = 0


@dataclass
class ImportResult:
    """Результат применения импорта остатков."""

    success: bool
    imported_count: int
    errors: list[str]
    transaction_ids: list[int]
    # Id журнального действия (Action.import_remainders), покрывающего батч.
    action_id: int | None = None
    # Id строки реестра истории импорта (ADR-0052). Без него батч нечем
    # опознать ни в UI, ни в ссылке: наружу раньше не отдавался.
    batch_id: int | None = None


# ─── Quality value aliases (не относятся к разрешению колонок) ────────────────

_FINAL_SCRAP_ALIASES = frozenset({
    "окончательный брак",
    "оконч брак",
    "окончательный",
    "оконч",
    "final scrap",
    "final_scrap",
})
_DEFECT_SCRAP_ALIASES = frozenset({
    "брак",
    "дефект",
    "defect",
    "scrap",
})
_QUALITY_VALUE_MAP: dict[str, QualityState] = {
    "good": QualityState.GOOD,
    "годный": QualityState.GOOD,
    "годные": QualityState.GOOD,
    "г": QualityState.GOOD,
    "ok": QualityState.GOOD,
}

# Значения ячейки, означающие «значения нет»: пустая ячейка и прочерк
# (типографский или дефисный). Правило одно для всех колонок остатка
# (качество, длина, операции, участок) — иначе правка одной колонки
# расходится с остальными, а оператор получает «пусто» в одном поле и
# ошибку в соседнем. ADR-0055 п.9: для операций пустая ячейка значит
# «без операций» (`[]`), а не «не зафиксировано» (`None`); всё, что не
# сматчилось со справочником, — неизвестное состояние, угадывать запрещено
# (ADR-0021).
_EMPTY_CELL_VALUES = ("", "—", "-")

# Комментарий проводки ОСВ (спека §3 п.12): только пометка, без чисел —
# штуки живут в количестве, метры в истории импорта, и дублировать их в
# тексте проводки значило бы завести второй источник правды.
_OSV_TRANSACTION_COMMENT = "Импорт остатков из 1С"
_MANUAL_TRANSACTION_COMMENT = "Импорт остатков из Excel"


def _is_1c_osv_item(item: RemainderItem) -> bool:
    """Строка пришла из выгрузки ОСВ 1С (#458).

    Признак один — код номенклатуры: у ручного шаблона его нет, а ОСВ-строку
    без кода парсер не создаёт (итоги и пустые коды пропускаются). Такой
    строке артикул, нормальная длина и штуки уже разрешены парсером по
    коду/наименованию, поэтому повторные ``_lookup_products`` и
    ``resolve_remainder_dimensions`` не нужны и вредны: «шт»-строка
    длинномерного артикула на повторном резолве габаритов стала бы invalid,
    хотя в предпросмотре она валидна (спека §6.3, §8).
    """
    return item.source_code is not None


def _norm_hdr(value: str) -> str:
    """Normalise a header string for comparison (lowercase, collapse whitespace)."""
    return " ".join(str(value).lower().replace("\xa0", " ").strip().split())


def _resolve_remainders_indices(
    column_mapping: dict,
    header_row: list[str] | None,
) -> tuple[
    int, int | None, int | None, int | None, int | None, int | None, int | None
]:
    """Field indices из column_mapping через единый резолвер (#15).

    Возвращает ``(sku_idx, qty_idx, comment_idx, completed_ops_idx,
    target_section_idx, quality_state_idx, length_idx)``. ``sku_idx`` по
    умолчанию 0, остальные — None, если колонка не найдена.
    """
    idx_map = resolve_columns(column_mapping, header_row)
    return (
        idx_map.get("sku", 0),
        idx_map.get("quantity"),
        idx_map.get("comment"),
        idx_map.get("completed_operations"),
        idx_map.get("target_section"),
        idx_map.get("quality_state"),
        idx_map.get("length"),
    )


def parse_quality_state_cell(
    value: str | None,
    *,
    default: QualityState = QualityState.GOOD,
) -> tuple[QualityState, str | None]:
    """Resolve a spreadsheet cell to ``QualityState``.

    Empty cells use ``default``. Unknown values return an error message.
    """
    if not value or value.strip() in _EMPTY_CELL_VALUES:
        return default, None
    norm = _norm_hdr(value)
    if norm in _FINAL_SCRAP_ALIASES:
        return QualityState.FINAL_SCRAP, None
    if norm in _DEFECT_SCRAP_ALIASES:
        return QualityState.SCRAP, None
    if norm in {"rework", "переделка", "доработка"}:
        return default, "Статус «Переделка» не поддерживается при импорте"
    resolved = _QUALITY_VALUE_MAP.get(norm)
    if resolved is not None:
        return resolved, None
    return default, f"Неизвестный статус качества: '{value.strip()}'"


def _parse_qty(value: object) -> Decimal | None:
    """Try to parse a cell value as a positive Decimal quantity."""
    if value is None or value == "" or value == 0:
        return None
    try:
        if isinstance(value, Decimal):
            qty = value
        elif isinstance(value, (int, float)):
            qty = Decimal(str(value))
        else:
            norm = str(value).replace(" ", "").replace(",", ".").strip()
            if not norm:
                return None
            qty = Decimal(norm)
        return qty if qty > 0 else None
    except (InvalidOperation, ValueError):
        return None


def _cell_txt(value: object) -> str:
    """Convert a cell value to its string representation."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _rows_to_cell_grid(raw_rows: list[list]) -> list[list[str]]:
    """Normalise raw cell rows to string grid."""
    return [[_cell_txt(c) for c in row] for row in raw_rows]


def _parse_remainders_grid(
    rows: list[list],
    row_selection: str | None = None,
    *,
    header_row_idx: int | None = None,
    column_mapping: dict | None = None,
) -> tuple[list[RemainderItem], SheetSummary]:
    """Parse a 2D grid of cells into remainder items.

    ``column_mapping`` — ``column_mapping`` шаблона (данные): заголовки,
    псевдонимы и позиции колонок. ``None`` → дефолт из JSON «маппинг остатков».
    """
    cell_rows = _rows_to_cell_grid(rows)
    if not cell_rows:
        raise ValueError("Нет данных для импорта")

    mapping = column_mapping if column_mapping is not None else _REMAINDERS_DEFAULT_MAPPING

    if header_row_idx is not None:
        resolved_header_idx: int | None = header_row_idx
        use_positional = False
    else:
        resolved_header_idx = detect_header_row(cell_rows, mapping)
        use_positional = resolved_header_idx is None

    if use_positional:
        (
            sku_idx,
            qty_idx,
            comment_idx,
            completed_ops_idx,
            target_section_idx,
            quality_state_idx,
            length_idx,
        ) = _resolve_remainders_indices(mapping, None)
    else:
        headers = cell_rows[resolved_header_idx]  # type: ignore[index]
        (
            sku_idx,
            qty_idx,
            comment_idx,
            completed_ops_idx,
            target_section_idx,
            quality_state_idx,
            length_idx,
        ) = _resolve_remainders_indices(mapping, headers)

    selected_rows: set[int] | None = None
    if row_selection:
        selected_rows = parse_row_selection(row_selection)

    data_rows: list[tuple[int, list[str]]] = []
    if selected_rows is not None:
        for rn in sorted(selected_rows):
            idx_0 = rn - 1
            if 0 <= idx_0 < len(cell_rows):
                if not use_positional and idx_0 == resolved_header_idx:
                    continue
                data_rows.append((rn, cell_rows[idx_0]))
    elif use_positional:
        for i, row in enumerate(cell_rows, start=1):
            data_rows.append((i, row))
    else:
        for i, row in enumerate(
            cell_rows[resolved_header_idx + 1 :],  # type: ignore[operator]
            start=resolved_header_idx + 2,  # type: ignore[operator]
        ):
            data_rows.append((i, row))

    items: list[RemainderItem] = []
    valid_count = 0
    invalid_count = 0
    skipped_count = 0
    quantity_total = 0.0

    for row_num, row in data_rows:
        raw = list(row)

        sku_raw = row[sku_idx] if sku_idx < len(row) else ""
        qty_val = (
            row[qty_idx]
            if qty_idx is not None and qty_idx < len(row)
            else None
        )
        comment_raw = (
            row[comment_idx]
            if comment_idx is not None and comment_idx < len(row)
            else ""
        )
        # Колонки нет → None («состояние не зафиксировано», ADR-0055 п.6).
        # Колонка есть, а ячейка пуста → "": это осмысленное «операций не было»,
        # и прежний хвост `or None` его как раз и терял.
        completed_ops_raw = (
            (row[completed_ops_idx] or "")
            if completed_ops_idx is not None and completed_ops_idx < len(row)
            else None
        )
        target_section_name = (
            row[target_section_idx]
            if target_section_idx is not None and target_section_idx < len(row)
            else None
        ) or None
        quality_state_raw = (
            row[quality_state_idx]
            if quality_state_idx is not None and quality_state_idx < len(row)
            else None
        ) or None
        length_raw = (
            row[length_idx]
            if length_idx is not None and length_idx < len(row)
            else None
        ) or None

        sku = sku_raw.strip() if sku_raw else ""
        comment = comment_raw or None
        parsed_qty = _parse_qty(qty_val)
        if parsed_qty is None and sku:
            qty_missing_or_empty = (
                qty_idx is None
                or qty_idx >= len(row)
                or not _cell_txt(qty_val).strip()
            )
            if qty_idx is None or (use_positional and qty_missing_or_empty):
                parsed_qty = Decimal(1)

        has_raw_content = any(str(v).strip() for v in raw)

        # Служебная строка источника (ADR-0089 п.7): «Итого», «Всего» —
        # пропуск с причиной, а не ошибка файла. Пустая ячейка «Артикул» в
        # ручном шаблоне остаётся ошибкой: это пропущенный артикул, а не
        # итоговая строка отчёта (там итог называет себя словом).
        if sku and is_service_row(sku) and has_raw_content:
            items.append(
                RemainderItem(
                    source_row_number=row_num,
                    sku=sku,
                    # Количество итоговой строки — не остаток номенклатуры:
                    # импорт её не создаёт, а предпросмотр не должен показывать
                    # «100» рядом с прочерком в артикуле.
                    quantity=None,
                    comment=comment,
                    product_id=None,
                    product_name=None,
                    status="skipped",
                    errors=[],
                    raw_values=raw,
                    completed_operations_raw=completed_ops_raw,
                    completed_stages=[],
                    target_section_name=target_section_name,
                    target_section_id=None,
                    quality_state_raw=quality_state_raw,
                    quality_state=QualityState.GOOD,
                    length_raw=length_raw,
                    dimensions=None,
                    dimensions_label=DIMENSIONLESS_LABEL,
                    skip_reason=SKIP_REASON_SERVICE_ROW,
                    skip_reason_label=SKIP_LABEL_SERVICE_ROW,
                )
            )
            skipped_count += 1
            continue

        errors: list[str] = []
        if not sku:
            if has_raw_content:
                errors.append("Не удалось распознать артикул в строке")
            else:
                errors.append("Не указан артикул")
        if parsed_qty is None:
            errors.append("Количество отсутствует, равно нулю или не является числом")

        resolved_quality, quality_error = parse_quality_state_cell(quality_state_raw)
        if quality_error:
            errors.append(quality_error)

        # Колонка «Длина»: метры («2,7») → мм (2700); пусто/«—» = не указана,
        # мусор — invalid строка (ADR-0003, п. 3).
        row_dimensions: dict | None = None
        if length_raw is not None and length_raw.strip() not in _EMPTY_CELL_VALUES:
            try:
                row_dimensions = {LENGTH_MM: parse_length_m_to_mm(length_raw)}
            except DimensionsValidationError as exc:
                errors.append(str(exc))

        if not sku and parsed_qty is None and not comment and not has_raw_content:
            continue

        item = RemainderItem(
            source_row_number=row_num,
            sku=sku,
            quantity=float(parsed_qty) if parsed_qty is not None else None,
            comment=comment,
            product_id=None,
            product_name=None,
            status="invalid" if errors else "valid",
            errors=errors,
            raw_values=raw,
            completed_operations_raw=completed_ops_raw,
            completed_stages=[],
            target_section_name=target_section_name,
            target_section_id=None,
            quality_state_raw=quality_state_raw,
            quality_state=resolved_quality,
            length_raw=length_raw,
            dimensions=row_dimensions,
            dimensions_label=format_dimensions(row_dimensions),
        )

        if errors:
            invalid_count += 1
        else:
            valid_count += 1
            if parsed_qty is not None:
                quantity_total += float(parsed_qty)

        items.append(item)

    summary = SheetSummary(
        total=len(items),
        valid=valid_count,
        invalid=invalid_count,
        quantity_total=round(quantity_total, 3),
        skipped=skipped_count,
    )
    return items, summary


_HEADER_SPLIT_MARKERS: tuple[tuple[str, str], ...] = (
    ("артикул", "выполненные операции"),
    ("артикул", "операции"),
    ("sku", "completed_operations"),
    ("sku", "операции"),
)


def _try_split_known_header(line: str) -> list[str] | None:
    """Split a concatenated header like «АртикулВыполненные операции»."""
    lower = line.lower().replace("\xa0", " ")
    for left, right in _HEADER_SPLIT_MARKERS:
        li = lower.find(left)
        ri = lower.find(right)
        if li >= 0 and ri > li:
            return [line[:ri].strip(), line[ri:].strip()]
    return None


def _try_split_sku_ops_line(line: str, sku_prefix: str | None = None) -> list[str] | None:
    """Split a concatenated data row «ЮП-460Окно, Дробеструй» into SKU + operations."""
    if sku_prefix and line.startswith(sku_prefix):
        rest = line[len(sku_prefix) :].strip()
        if rest:
            return [sku_prefix, rest]
    # SKU обычно заканчивается цифрой, операции начинаются с заглавной буквы
    match = re.match(r"^(.+?)(?<=\d)(?=[А-ЯЁA-Z])", line)
    if match:
        rest = line[match.end() :].strip()
        if rest:
            return [match.group(1), rest]
    match = re.match(r"^([\w./-]+?)(?=[А-ЯЁA-Z][а-яёa-z,])", line)
    if match:
        rest = line[match.end() :].strip()
        if rest:
            return [match.group(1), rest]
    return None


def _clipboard_text_to_rows(text: str) -> list[list[str]]:
    """Parse TSV/CSV clipboard text into a cell grid."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise ValueError("Буфер обмена пуст")

    lines = [line for line in normalized.split("\n") if line.strip()]
    if not lines:
        raise ValueError("Буфер обмена пуст")

    has_tabs = any("\t" in line for line in lines)
    has_semicolons = any(";" in line for line in lines) and not has_tabs

    if not has_tabs and not has_semicolons:
        split_rows: list[list[str]] = []
        sku_prefix: str | None = None
        for i, line in enumerate(lines):
            if i == 0:
                header_cells = _try_split_known_header(line)
                if header_cells:
                    split_rows.append(header_cells)
                    continue
            cells = _try_split_sku_ops_line(line, sku_prefix)
            if cells:
                if sku_prefix is None:
                    sku_prefix = cells[0]
                split_rows.append(cells)
                continue
            split_rows.append([line])
        if split_rows and any(len(r) > 1 for r in split_rows):
            return split_rows

    rows: list[list[str]] = []
    for line in lines:
        if "\t" in line:
            cells = line.split("\t")
        elif ";" in line:
            cells = line.split(";")
        elif re.search(r"  +", line):
            cells = re.split(r"  +", line)
        else:
            cells = [line]
        rows.append([cell.strip() for cell in cells])
    return rows


# ─── Core functions ────────────────────────────────────────────────────────────


async def parse_remainders_clipboard(
    text: str,
    row_selection: str | None = None,
    column_mapping: dict | None = None,
) -> tuple[str, int, list[RemainderItem], SheetSummary]:
    """Parse tab-separated clipboard data copied from Excel or a spreadsheet."""
    rows = _clipboard_text_to_rows(text)
    items, summary = _parse_remainders_grid(
        rows, row_selection, column_mapping=column_mapping
    )
    return "Буфер обмена", len(rows), items, summary


async def parse_remainders_excel(
    content: bytes,
    sheet_index: int = 0,
    row_selection: str | None = None,
    column_mapping: dict | None = None,
) -> tuple[str, int, list[RemainderItem], SheetSummary]:
    """Parse an Excel file with remainders data.

    Performs basic cell-level validation (SKU not empty, quantity > 0).
    Product lookup is **not** done here — call ``_lookup_products`` separately
    or use ``apply_remainders_import`` which does it internally.

    Args:
        content: Raw bytes of the .xlsx file.
        sheet_index: 0-based sheet index.
        row_selection: Optional selection string like ``"2-10,12"``.
        column_mapping: ``column_mapping`` шаблона (заголовки/псевдонимы/
            позиции колонок); ``None`` → дефолт из JSON «маппинг остатков».

    Returns:
        ``(sheet_name, total_rows, items, summary)``.

    Raises:
        ValueError: If the sheet index is out of range or the sheet is empty.
    """
    from app.stock.import_1c_osv import parse_remainders_sheet

    parsed = await parse_remainders_sheet(
        content, sheet_index, row_selection, column_mapping=column_mapping
    )
    return parsed.sheet_name, parsed.total_rows, parsed.items, parsed.summary


# ─── Внешние наименования и точное имя артикула (#524, ADR-0089) ──────────────


def normalize_name_text(value: object) -> str:
    """Текст для сравнения с ``Product.name`` и ``product_1c_skipped.name_norm``.

    Та же форма, что у SQL-функции ниже и у ``_norm_cell`` разбора ОСВ: lower,
    NBSP → пробел, схлопывание пробелов. Нормализация внешнего наименования
    (``х``/``x`` → ``*``, запятая → точка) живёт в ``app.services.source_names``
    и сюда не дублируется.
    """
    return " ".join(str(value or "").replace("\xa0", " ").lower().split())


def normalized_product_name_sql():
    """``Product.name`` в форме :func:`normalize_name_text` (для SQL-сравнения)."""
    return func.trim(
        func.regexp_replace(
            func.lower(func.replace(Product.name, "\xa0", " ")),
            r"\s+",
            " ",
            "g",
        )
    )


async def load_products_by_exact_name(
    db: AsyncSession,
    names: set[str] | list[str],
) -> dict[str, list[Product]]:
    """Артикулы с точным (нормализованным) именем, сгруппированные по имени."""
    normalized = {normalize_name_text(name) for name in names if normalize_name_text(name)}
    if not normalized:
        return {}
    rows = (
        await db.execute(select(Product).where(normalized_product_name_sql().in_(normalized)))
    ).scalars()
    by_name: dict[str, list[Product]] = {}
    for product in rows:
        by_name.setdefault(normalize_name_text(product.name), []).append(product)
    return by_name


async def _load_source_name_products(
    db: AsyncSession,
    names: list[str | None],
) -> dict[str, int]:
    """``name_norm`` из реестра внешних наименований → ``product_id``.

    Ключ строится нормализацией T1 (``app.services.source_names``), а не
    локальным правилом: одна функция — один результат на обе стороны.
    """
    normalized = {
        norm
        for name in names
        if (norm := normalize_source_name(name or ""))
    }
    if not normalized:
        return {}
    rows = (
        await db.execute(
            select(ProductSourceName.name_norm, ProductSourceName.product_id).where(
                ProductSourceName.name_norm.in_(normalized)
            )
        )
    ).all()
    return {name_norm: int(product_id) for name_norm, product_id in rows}


async def _load_skipped_names(
    db: AsyncSession,
    names: list[str | None],
) -> dict[str, Product1CSkipped]:
    """Реестр исключений по нормализованному наименованию (форма ``_norm_cell``)."""
    normalized = {
        norm
        for name in names
        if (norm := normalize_name_text(name))
    }
    if not normalized:
        return {}
    rows = (
        await db.scalars(
            select(Product1CSkipped).where(Product1CSkipped.name_norm.in_(normalized))
        )
    ).all()
    return {row.name_norm: row for row in rows if row.name_norm}


def _mark_skipped(
    item: RemainderItem,
    reason: str,
    label: str,
    note: str | None = None,
) -> None:
    """Строка разобрана, а не сломана: ``skipped`` с причиной и без ошибок."""
    item.status = "skipped"
    item.product_id = None
    item.errors.clear()
    item.skip_reason = reason
    item.skip_reason_label = label
    item.skip_note = note


def _text_is_product_sku(text: str, product: Product) -> bool:
    """Текст ячейки дословно совпадает с артикулом (дефис — оформление)."""
    return bool(text and product.sku) and sku_loose(product.sku) == sku_loose(text)


def _product_sku_contained_in_input(input_sku: str) -> object:
    """SQL condition matching a product SKU anywhere inside an input cell."""
    return func.strpos(func.lower(input_sku), func.lower(Product.sku)) > 0


def _like_escape(value: str) -> str:
    r"""Экранирование спецсимволов LIKE: часть артикула — данные, а не шаблон."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _sku_candidate_conditions(sku: str) -> list[object]:
    """Условия выборки кандидатов справочника для одной ячейки (#347, #444).

    Вхождения SKU в текст строки недостаточно дважды. Во-первых, целая ячейка
    может отличаться от справочника только написанием («ЮП–3098» против
    «ЮП-3098»): `strpos` на таких символах ноль, и точное совпадение стало бы
    недостижимым — кандидат просто не приехал бы. Во-вторых, «ЮП-1875» не является
    подстрокой ячейки «ЮП-3658/1875», а привязывается именно её хвостом. Это
    предфильтр: окончательное решение принимает ``match_sku_cell``.

    Числовой код (#444) — надстройка того же рода: ячейка ``33`` и SKU ``033``
    не совпадают ни подстрокой, ни нормализованным равенством. Без условия
    справочник прислал бы только половину пары, и неоднозначность двух
    числовых кодов превратилась бы в молчаливый выбор того, что нашёл SQL.
    """
    normalized_sku = normalize_sku_sql(Product.sku)
    conditions = [
        _product_sku_contained_in_input(sku),
        normalized_sku == normalize_sku(sku),
        # #474: дефис между буквой и цифрой — оформление. Без этого условия
        # дефисный кандидат не доезжает до match_sku_cell, и правило loose
        # в Python не срабатывает уже никогда.
        sku_loose_sql(Product.sku) == sku_loose(sku),
        # Тот же терпимый матч для вхождения артикула в текст строки
        # («поставка ALS1103, партия A»).
        func.strpos(sku_loose(sku), sku_loose_sql(Product.sku)) > 0,
    ]
    for part in sku_compound_parts(sku):
        conditions.append(normalized_sku == part)
        conditions.append(normalized_sku.like(f"%-{_like_escape(part)}", escape="\\"))
    numeric_key = numeric_sku_key(sku)
    if numeric_key is not None:
        # ltrim срезает только ведущие нули: равенство цифровому ключу
        # оставляет в кандидатах чистые ``33``/``033``/``0033``. «0000» после
        # среза даёт пустую строку — это числовой ноль, а не отсутствие ключа.
        stripped = func.nullif(func.ltrim(normalized_sku, "0"), "")
        conditions.append(func.coalesce(stripped, "0") == numeric_key)
    return conditions


@dataclass(frozen=True, slots=True)
class _SkuRow:
    """Записка справочника для сопоставления ячейки (#347)."""

    product: Product
    entry: SkuEntry


def _sku_rows(products: list[Product]) -> list[_SkuRow]:
    return [
        _SkuRow(product=product, entry=sku_entry(product.sku or ""))
        for product in products
    ]


def _attach_remainder_product(
    item: RemainderItem,
    product: Product,
    warning: str | None,
) -> None:
    item.product_id = product.id
    item.product_name = product.name
    item.matched_sku = product.sku
    if warning is not None:
        item.warnings.append(warning)


def _attach_contained_product(item: RemainderItem, products: list[Product]) -> None:
    """Финальный fallback: SKU целиком встречается в тексте строки.

    Порядок выбора (позиция в строке, длина SKU, id) и текст предупреждения —
    прежние: на них опираются листы вида «PART-001, поставка».
    """
    input_sku = sku_loose(item.sku)
    candidates = [p for p in products if p.sku and sku_loose(p.sku) in input_sku]
    if not candidates:
        item.status = "invalid"
        item.errors.append(f"SKU '{item.sku}' not found in database")
        return
    product = min(
        candidates,
        key=lambda p: (input_sku.find(sku_loose(p.sku)), -len(p.sku), p.id),
    )
    _attach_remainder_product(
        item,
        product,
        warning=(
            "Артикул сопоставлен частично: "
            f"в строке '{item.sku}' найден SKU '{product.sku}'"
        ),
    )


async def _lookup_products(db: AsyncSession, items: list[RemainderItem]) -> None:
    """Привязать строку листа к артикулу справочника (спека §5, ADR-0089).

    Порядок ручного импорта:

    1. служебная строка → ``skipped/service_row`` (не ошибка файла);
    2. реестр исключений ``product_1c_skipped`` по имени — приоритетнее
       реестра внешних наименований: «не наше» побеждает, пока запись не
       снята явно;
    3. точный ``name_norm`` из ``product_source_names`` → артикул;
    4. точное ``products.name``, если такое имя в каталоге единственно;
    5. прежний SKU-каскад (#347, #444, ADR-0068): целая ячейка → числовой код
       без ведущих нулей → части составного артикула по «/» → вхождение SKU
       в текст строки.

    ``Product.aliases`` как написания не читаются: по ADR-0073 это
    эквивалентность пула, а соответствие «как называет источник → артикул»
    живёт в ``product_source_names``. Подсказки (вхождение имени артикула в
    текст) ничего не привязывают: строка остаётся ``invalid`` для оператора.

    Строка, у которой артикул уже найден (ОСВ 1С находит его по коду
    номенклатуры раньше, чем сюда попадает содержимое ячейки), не
    перепривязывается: SKU в ней — следствие матча, а не вход для второго.
    """
    candidates: list[RemainderItem] = []
    for item in items:
        if item.status != "valid" or item.product_id is not None:
            continue
        if item.sku and is_service_row(item.sku):
            _mark_skipped(item, SKIP_REASON_SERVICE_ROW, SKIP_LABEL_SERVICE_ROW)
            continue
        if item.sku:
            candidates.append(item)
    if not candidates:
        return

    # 2. Реестр исключений приоритетнее реестра внешних наименований.
    skipped_names = await _load_skipped_names(db, [it.sku for it in candidates])
    remaining: list[RemainderItem] = []
    for item in candidates:
        entry = skipped_names.get(normalize_name_text(item.sku))
        if entry is not None:
            _mark_skipped(item, entry.reason, SKIP_LABEL_IN_REGISTRY, entry.note)
            continue
        remaining.append(item)

    # 3. Точное внешнее наименование из реестра.
    source_products = await _load_source_name_products(
        db, [it.sku for it in remaining]
    )
    source_ids = set(source_products.values())
    products_by_id: dict[int, Product] = {}
    if source_ids:
        products_by_id = {
            product.id: product
            for product in (
                await db.scalars(select(Product).where(Product.id.in_(source_ids)))
            ).all()
        }
    still: list[RemainderItem] = []
    for item in remaining:
        product_id = source_products.get(normalize_source_name(item.sku))
        product = products_by_id.get(product_id) if product_id is not None else None
        if product is None:
            still.append(item)
            continue
        _attach_remainder_product(item, product, warning=None)
    remaining = still

    # 4. Точное имя артикула — только когда оно единственно в каталоге
    # (ADR-0089 п.3: имена карточек не уникальны). Ячейка, которая к тому же
    # дословно совпадает с артикулом, уходит в SKU-каскад ниже: имя карточки
    # по умолчанию равно SKU, и «сопоставлено по наименованию» на точном
    # артикуле было бы ложной подсказкой.
    by_name = await load_products_by_exact_name(db, [it.sku for it in remaining])
    still = []
    for item in remaining:
        matches = by_name.get(normalize_name_text(item.sku), [])
        if len(matches) == 1 and not _text_is_product_sku(item.sku, matches[0]):
            _attach_remainder_product(
                item, matches[0], warning="Сопоставлено по наименованию"
            )
            continue
        still.append(item)
    remaining = still

    # 5. Прежний SKU-каскад.
    skus = list(dict.fromkeys(it.sku for it in remaining if it.sku))
    if not skus:
        return

    result = await db.execute(
        select(Product)
        .where(
            or_(*(
                condition
                for sku in skus
                for condition in _sku_candidate_conditions(sku)
            ))
        )
        .order_by(Product.id)
    )
    rows = _sku_rows(list(result.scalars().all()))
    entries = [row.entry for row in rows]

    for item in remaining:
        if item.status != "valid" or not item.sku or item.product_id is not None:
            continue

        match = match_sku_cell(item.sku, entries)
        if match.rejected:
            ambiguous = ", ".join(
                str(rows[index].product.sku) for index in match.ambiguous_indexes
            )
            # Числовой код (#444) и часть составного артикула неоднозначны
            # по-разному: «часть «None»» оператору ничего не объясняет.
            reason = (
                f"числовой код «{match.numeric_key}»"
                if match.numeric_key is not None
                else f"часть «{match.part}»"
            )
            item.status = "invalid"
            item.errors.append(
                f"SKU '{item.sku}' неоднозначен: {reason} "
                f"подходит к {ambiguous} — уточните артикул в файле"
            )
            continue
        if match.found:
            product = rows[match.index].product
            warning = None
            if match.part is not None:
                warning = (
                    "Артикул сопоставлен по части: "
                    f"в строке '{item.sku}' найден SKU '{product.sku}'"
                )
            elif match.numeric_key is not None:
                warning = (
                    "Артикул сопоставлен по числовому коду: "
                    f"в строке '{item.sku}' найден SKU '{product.sku}'"
                )
            _attach_remainder_product(item, product, warning=warning)
            continue

        _attach_contained_product(item, [row.product for row in rows])


def _missing_dimensions_message(missing_codes: list[str]) -> str:
    """Понятная ошибка предпросмотра для обязательных измерений без значения."""
    if missing_codes == [LENGTH_MM]:
        return (
            "Не указана длина: заполните колонку «Длина» "
            "или задайте типовой размер продукта в справочнике измерений"
        )
    codes = ", ".join(missing_codes)
    return (
        f"Не указаны обязательные измерения: {codes} — заполните их в файле "
        "или задайте типовой размер продукта в справочнике измерений"
    )


async def resolve_remainder_dimensions(
    db: AsyncSession,
    items: list[RemainderItem],
) -> None:
    """Резолв габаритов строк по справочнику измерений (ADR-0003, п. 3), in-place.

    Три ветки для каждой valid-строки с найденным продуктом:
    - колонка «Длина» заполнена → берём её (уже в ``item.dimensions``);
    - пустая → типовой размер продукта (``default_value`` привязки);
    - нет ни того, ни другого, а измерение ``is_required`` → строка invalid
      с понятной ошибкой в предпросмотре.

    Продукты без привязок (крепёж и пр.) остаются безразмерными
    (``dimensions=None``), если длина не указана явно.

    ОСВ 1С пропускается: парсер уже привёл длину к нормальной (спека §8) и
    положил ``dimensions`` в строку, а у «шт»-строк длинномерных артикулов
    габарита нет по определению — повторный резолв сделал бы их invalid.
    """
    for item in items:
        if item.status != "valid" or item.product_id is None:
            continue
        if _is_1c_osv_item(item):
            continue
        try:
            resolved = await resolve_product_dimensions(
                db, item.product_id, item.dimensions
            )
            item.dimensions = canonicalize_dimensions(resolved)
        except MissingDimensionsError as exc:
            item.status = "invalid"
            item.errors.append(_missing_dimensions_message(exc.missing_codes))
            continue
        except DimensionsValidationError as exc:
            item.status = "invalid"
            item.errors.append(str(exc))
            continue
        item.dimensions_label = format_dimensions(item.dimensions)


# ─── Operations & Section resolvers ──────────────────────────────────────────


async def resolve_operations_dictionary(db: AsyncSession) -> list[dict]:
    """Return the dictionary of significant production operations.

    Returns a list of dicts in ``RouteStepsDisplay`` format:
    ``[{sequence, section_code, section_name, section_icon, section_icon_color,
    operation_code, operation_name, op_icon, op_icon_color, is_significant}]``
    Only ``is_significant=True AND operation_type='production'`` are included.
    ``sequence`` is the route-level section order (``section.sort_order``), so
    operations from different sections never appear as «совмещено» in the UI.
    Ordered by ``section.sort_order, section.id, section_operation.sort_order, section_operation.id``.
    """
    stmt = (
        select(SectionOperation, Section)
        .join(Section, Section.id == SectionOperation.section_id)
        .where(
            SectionOperation.is_significant.is_(True),
            SectionOperation.operation_type == "production",
        )
        .order_by(Section.sort_order, Section.id, SectionOperation.sort_order, SectionOperation.id)
    )
    result = await db.execute(stmt)
    return [
        {
            "sequence": section.sort_order,
            "section_code": section.code,
            "section_name": section.name,
            "section_icon": section.icon,
            "section_icon_color": section.icon_color,
            "operation_code": so.operation_code,
            "operation_name": so.operation_name,
            "op_icon": so.icon,
            "op_icon_color": so.icon_color,
            "is_significant": so.is_significant,
        }
        for so, section in result.all()
    ]


# Значения ячейки «Операции», означающие «прошёл маршрут, операций не было»
# (ADR-0055 п.6): пустая ячейка и прочерк (типографский или дефисный). Всё
# остальное, что не сматчился со справочником, — не пустой список, а
# неизвестное состояние: угадывать запрещено (ADR-0021).
_EMPTY_OPERATIONS_CELLS = ("", "—", "-")



async def resolve_completed_stages(
    db: AsyncSession,
    raw_ops_str: str | None,
    ops_dict: list[dict],
    errors: list[str] | None = None,
) -> list[dict]:
    """Parse ``raw_ops_str`` and match against ``ops_dict``.

    Splits by ``,`` / ``;`` / ``|``, trims, lowercases, and exact-matches against
    ``operation_name`` (normalised). Returns a subset of ``ops_dict`` preserving
    original order (``sequence`` from dictionary, not re-calculated).

    Edge cases:
    - Empty/``—`` input → empty list, no error.
    - Duplicate operation name in input → single match (dedup).
    - Operation not found in dictionary → optional warning appended to ``errors``,
      item is **not** invalidated.
    """
    if not raw_ops_str or raw_ops_str.strip() in _EMPTY_CELL_VALUES:
        return []

    parts = [p.strip().lower() for p in re.split(r"[,;|]+", raw_ops_str) if p.strip()]
    if not parts:
        return []

    matched: list[dict] = []
    seen_names: set[str] = set()

    for raw_name in parts:
        found = False
        for op in ops_dict:
            op_norm = op["operation_name"].strip().lower()
            if raw_name == op_norm and op_norm not in seen_names:
                matched.append(op)
                seen_names.add(op_norm)
                found = True
                break
        if not found and errors is not None:
            errors.append(f"Операция '{raw_name}' не найдена в справочнике")

    return matched


async def resolve_target_section(
    db: AsyncSession,
    name: str | None,
    item_errors: list[str] | None = None,
) -> tuple[int | None, str | None]:
    """Resolve a section name to ``(section_id, section_name)``.

    Match is case-insensitive, trimmed.  ``production``-type and ``terminal``
    sections are rejected (remainders cannot be imported there).  Allowed types:
    ``raw_stock, wip_stock, finished_stock, scrap``.

    Returns ``(None, None)`` if not found or type is ``production``/``terminal``,
    with a warning appended to ``item_errors`` (if provided).
    """
    if not name or name.strip() in _EMPTY_CELL_VALUES:
        return (None, None)

    norm_name = name.strip()
    result = await db.execute(
        select(Section).where(Section.name.ilike(norm_name))
    )
    section = result.scalar_one_or_none()

    if section is None:
        if item_errors is not None:
            item_errors.append(f"Участок '{norm_name}' не найден")
        return (None, None)

    if is_production_section(section):
        if item_errors is not None:
            item_errors.append(
                f"Участок '{norm_name}' имеет тип production, "
                f"нельзя использовать как цель импорта"
            )
        return (None, None)

    if is_terminal_section(section):
        # #136: терминальная секция вне оперативных остатков — импорт туда
        # создал бы проводки без баланса.
        if item_errors is not None:
            item_errors.append(
                f"Участок '{norm_name}' имеет тип terminal, "
                f"нельзя использовать как цель импорта остатков"
            )
        return (None, None)

    return (section.id, section.name)


def _resolve_item_quality_state(
    item: RemainderItem,
    default_quality_state: QualityState,
    quality_state_overrides: dict[int, QualityState] | None,
) -> QualityState:
    if quality_state_overrides and item.source_row_number in quality_state_overrides:
        return quality_state_overrides[item.source_row_number]
    return item.quality_state or default_quality_state



def _row_completed_operations(item: RemainderItem) -> list[str] | None:
    """Признак пройденных операций строки импорта (ADR-0055).

    Берётся из ``completed_stages`` — уже разрешённых по справочнику элементов
    колонки «Операции» (у каждого есть ``operation_code``). Колонка заполнена
    частично — неизвестные названия не резолвятся и лишь добавляют ошибку
    строке (см. ``resolve_completed_stages``), поэтому признак отражает ровно
    то, что подтверждено справочником.

    Исходы:

    * ``None`` — **колонки нет** (``completed_operations_raw is None``):
      состояние не зафиксировано (операция вне маршрута, legacy-файл без
      колонки) — группа «не зафиксировано».
    * ``[]`` — **колонка есть, ячейка пуста или прочерк**: «прошёл маршрут,
      операций не было». Ровно эту группу читает складской (транзитный) этап
      маршрута, когда забирает материал в производство: у транзитного этапа
      ``section_id = NULL``, поэтому ``completed_operations_through_stage``
      даёт ``[]``. Пока этот случай схлопывался в ``None`` вместе с отсутствием
      колонки, остаток из импорта не мог быть выдан в маршрут («Insufficient
      stock … available 0» на полном участке).
    * список кодов — колонка заполнена, имена сматчились со справочником.
    * ``None`` — в ячейке текст, который со справочником не сматчился:
      состояние неизвестно, и подставлять ``[]`` значило бы угадывать.
    """
    raw = item.completed_operations_raw
    if raw is not None and raw.strip() in _EMPTY_CELL_VALUES:
        return []
    if not item.completed_stages:
        return None
    return canonicalize_completed_operations(
        stage["operation_code"] for stage in item.completed_stages
    )


async def _resolve_1c_code_bindings(
    db: AsyncSession,
    items: list[RemainderItem],
    user: User | None,
) -> list[Product1CCode]:
    """Разобрать коды номенклатуры 1С у валидных строк ОСВ (спека §3 п.4, §7).

    Код свободен → готовится ``product_1c_codes`` для артикула строки. Код уже
    привязан к артикулу той же группы алиасов → оставляем как есть (повторный
    импорт не плодит дублей). Код привязан к другой группе → строка становится
    invalid с видимой причиной, молчаливой перепривязки нет. Свободный код,
    который в одном файле указывает на разные артикулы, — конфликт данных:
    invalid становятся все его строки, код не изучается.

    Возвращает **ещё не добавленные в сессию** записи: их пишет вызывающий
    только после решения «импорт продолжается». Так отмена батча
    (``skip_invalid=False``) не оставляет выученных кодов от отклонённого
    импорта. Вызывается до проводок: конфликт обязан отсечь строку до того,
    как она изменит остаток, и попасть в ``errors``/историю наравне с
    ошибками разбора.
    """
    rows = [
        item
        for item in items
        if item.status == "valid" and item.product_id is not None and item.source_code
    ]
    if not rows:
        return []

    codes = {
        canonical
        for item in rows
        if (canonical := canonicalize_1c_code(item.source_code))
    }
    found_bindings = (
        await db.scalars(
            select(Product1CCode).where(
                canonicalize_1c_code_sql(Product1CCode.code).in_(codes)
            )
        )
    ).all()
    bindings: dict[str, Product1CCode] = {}
    ambiguous_codes: set[str] = set()
    for binding in found_bindings:
        canonical = canonicalize_1c_code(binding.code)
        if canonical is None:
            continue
        known = bindings.setdefault(canonical, binding)
        if known.product_id != binding.product_id:
            # Один код в двух написаниях привязан к разным артикулам —
            # дефект справочника: строку не угадываем и код не изучаем.
            ambiguous_codes.add(canonical)
    groups = await load_alias_groups(db)

    def group_key(product_id: int) -> int:
        key = groups.group_key(product_id)
        return key if key is not None else product_id

    product_ids = {binding.product_id for binding in bindings.values()} | {
        item.product_id for item in rows
    }
    skus = {
        product.id: product.sku
        for product in (
            await db.scalars(select(Product).where(Product.id.in_(product_ids)))
        ).all()
    }

    pending: list[Product1CCode] = []
    free_rows: dict[str, list[RemainderItem]] = {}
    for item in rows:
        code = canonicalize_1c_code(item.source_code)
        product_id = item.product_id
        if code is None or product_id is None:  # отобрано выше; защита от мутации
            continue
        if code in ambiguous_codes:
            item.status = "invalid"
            item.errors.append(
                f"Код {code} привязан к разным артикулам в справочнике"
            )
            continue
        binding = bindings.get(code)
        if binding is None:
            free_rows.setdefault(code, []).append(item)
            continue
        if group_key(binding.product_id) == group_key(product_id):
            continue
        bound_sku = skus.get(binding.product_id) or str(binding.product_id)
        name_sku = skus.get(product_id) or str(product_id)
        item.status = "invalid"
        item.errors.append(
            f"Код {code} привязан к {bound_sku}, в наименовании {name_sku}"
        )

    # Свободный код, встретившийся у разных артикулов одного файла, — конфликт
    # данных, а не повод выбрать «первую строку»: код не изучается, invalid
    # становятся все строки с ним. Иначе код привязался бы к артикулу, которого
    # нет в остальных строках, и проводка получила бы чужой код молча.
    for code, code_rows in free_rows.items():
        code_groups = {
            group_key(item.product_id)
            for item in code_rows
            if item.product_id is not None
        }
        if len(code_groups) > 1:
            code_skus = sorted(
                {skus.get(item.product_id) or str(item.product_id) for item in code_rows}
            )
            message = (
                f"Код {code} встречается у разных артикулов в файле: "
                f"{', '.join(code_skus)}"
            )
            for item in code_rows:
                item.status = "invalid"
                item.errors.append(message)
            continue
        # Код свободен: изучение — часть успешного импорта строки. Одна запись
        # на код, сколько бы строк файла его ни повторяло (уникальный индекс
        # кода упал бы на flush).
        product_id = code_rows[0].product_id
        if product_id is None:  # pragma: no cover - отобрано выше
            continue
        pending.append(
            Product1CCode(
                code=code,
                product_id=product_id,
                source="1c_osv",
                created_by=user.id if user else None,
            )
        )
    return pending


async def apply_remainders_import(
    db: AsyncSession,
    location_id: int,
    items: list[RemainderItem],
    quality_state: QualityState = QualityState.GOOD,
    user: User | None = None,
    clear_existing: bool = False,
    skip_invalid: bool = True,
    target_section_overrides: dict[int, int] | None = None,
    quality_state_overrides: dict[int, QualityState] | None = None,
    file_id: int | None = None,
    sheet_name: str | None = None,
) -> ImportResult:

    """Apply remainders import: create ``StockTransaction`` records.

    This function:
    1. Validates the location exists.
    2. Looks up products by SKU (``_lookup_products``) and resolves per-row
       dimensions against the dimension dictionary
       (``resolve_remainder_dimensions``). Строки, у которых артикул уже
       найден (ОСВ 1С), не перепривязываются и не перерезолвятся.
    2а. Разбирает коды номенклатуры 1С (``_resolve_1c_code_bindings``):
       свободный код записывается артикулу, код другой группы алиасов делает
       строку invalid. Коды пишутся только если импорт не отменён.
    3. If ``clear_existing=True``, zeros out current balances for
       ``(location_id, quality_state)`` with ``ADJUSTMENT_OUT``.
       **Cannot** be combined with ``target_section_overrides``.
    4. Creates ``MANUAL_IN`` transactions for each valid row.
       Uses per-row ``to_location_id`` from ``target_section_overrides``
       or ``item.target_section_id`` (fallback to ``location_id``).
       If ``item.completed_stages`` is non-empty, appends operation names
       to the transaction comment.
    4а. Строки со статусом ``skipped`` — не импорт: нулевой остаток ОСВ
       (``zero_balance``, #492), служебные строки источника (``service_row``,
       ADR-0089) и позиции, разобранные реестром исключений (#464). В
       ``errors`` они не попадают: это не дефект файла. Общее число —
       ``skipped_rows`` батча; по причинам — ``summary.skipped_zero_balance``,
       ``summary.skipped_service_row`` и ``summary.skipped_registry``.
    5. Commits the database session.
    6. Writes the batch header and per-row records into the import history
       (``stock_import_batches`` / ``stock_import_rows``, ADR-0052): the
       batch is the only way to identify this import afterwards, since the
       journal node itself carries no filename and no per-row verdicts.

    Args:
        db: Database session.
        location_id: Target ``Section`` id for import.
        items: Parsed ``RemainderItem`` list (product lookup done here).
        quality_state: Default quality state for rows without a column value.
        quality_state_overrides: Optional dict mapping ``source_row_number``
            to ``QualityState`` for per-row UI override.
        user: User performing the import; used for ``created_by`` fields.
        clear_existing: If ``True``, zero existing balances for the target
            ``(location, quality_state)`` before importing.
        skip_invalid: If ``True``, skip invalid rows and continue with valid
            ones; if ``False``, abort on any invalid row.
        target_section_overrides: Optional dict mapping ``source_row_number``
            to ``section_id`` for per-row target override.  Takes precedence
            over ``item.target_section_id``.
        file_id: ``import_files.id`` of the uploaded source, or ``None`` for
            a clipboard import (there is no file to keep).
        sheet_name: Name of the source sheet, for display in the history list.

    Returns:
        ``ImportResult`` with success status, counts, errors, transaction ids,
        and ``action_id``/``batch_id`` of the written history records.
    """
    errors: list[str] = []
    transaction_ids: list[int] = []

    # --- Validate location ---------------------------------------------------
    location = await db.get(Section, location_id)
    if location is None:
        return ImportResult(
            success=False,
            imported_count=0,
            errors=[f"Location with id={location_id} not found"],
            transaction_ids=[],
        )

    # --- Look up products ----------------------------------------------------
    await _lookup_products(db, items)

    # --- Resolve dimensions (явная длина / типовой размер / invalid) ---------
    await resolve_remainder_dimensions(db, items)

    # --- Изучение кодов 1С (ОСВ): до проводок, конфликт блокирует строку ------
    new_code_bindings = await _resolve_1c_code_bindings(db, items, user)

    valid_items = [it for it in items if it.status == "valid" and it.product_id is not None]
    invalid_items = [it for it in items if it.status == "invalid"]
    # Реестр исключений (#464): разобранные строки не грузятся и не считаются
    # ошибками. Они не отменяют импорт при `skip_invalid=False` — это не дефект
    # файла, а решение каталога.
    skipped_items = [it for it in items if it.status == "skipped"]

    for it in invalid_items:
        errors.append(f"Row {it.source_row_number}: {', '.join(it.errors)} (SKU={it.sku})")

    # --- Abort if not skipping invalid ---------------------------------------
    if not skip_invalid and invalid_items:
        return ImportResult(
            success=False,
            imported_count=0,
            errors=errors,
            transaction_ids=[],
        )

    # --- Check clear_existing + per-row override incompatibility ------------
    if clear_existing and target_section_overrides is not None:
        return ImportResult(
            success=False,
            imported_count=0,
            errors=["clear_existing не поддерживается при построчном указании участков"],
            transaction_ids=[],
        )
    # Коды пишутся только у импорта, который прошёл обе проверки выше: отмена
    # (skip_invalid=False) не должна изучать коды отклонённых строк.
    db.add_all(new_code_bindings)
    svc = StockCommandService()

    # Журнал действий (#116): импорт-батч = одно действие; обе фазы
    # (очистка + заливка) несут его action_id и общий source_ref
    # (решение 5 спеки). ref_id = id самого действия (у батча нет другой
    # естественной сущности).
    action = await action_journal_service.log(db, action_type="import_remainders")
    action.ref_id = action.id
    batch_source_ref = f"import_remainders:{action.id}"

    # --- Clear existing balances if requested --------------------------------
    if clear_existing:
        qualities_to_clear = {
            _resolve_item_quality_state(item, quality_state, quality_state_overrides)
            for item in valid_items
        }
        rows = await db.execute(
            select(StockBalance).where(
                StockBalance.location_id == location_id,
                StockBalance.quality_state.in_(qualities_to_clear),
            )
        )
        for bal in rows.scalars().all():
            if bal.balance_qty > 0:
                cmd = StockCommand(
                    product_id=bal.product_id,
                    from_location_id=location_id,
                    quantity=bal.balance_qty,
                    # Гасим каждую габаритную группу и каждое состояние
                    # материала отдельно (ADR-0001, ADR-0055): строка остатка
                    # определяется обоими признаками.
                    dimensions=bal.dimensions,
                    completed_operations=bal.completed_operations,
                    reason=Reason.ADJUSTMENT_OUT,
                    quality_state=bal.quality_state,
                    comment="Очистка перед импортом остатков",
                    source_ref=batch_source_ref,
                    created_by=user.id if user else 1,
                    created_by_user_name=(
                        user.full_name
                        if (user and user.full_name)
                        else (user.username if user else "system")
                    ),
                    action_id=action.id,
                )
                tx = await svc.record(db, cmd)
                transaction_ids.append(tx.id)

    # --- Import valid items --------------------------------------------------
    imported_count = 0
    # Строка импорта → созданная ею проводка (ADR-0052 п.8). Без этой связи
    # нельзя ни объяснить пропуск строки, ни показать, что именно забирает
    # компенсация при откате. Ключ — позиция ``(строка файла, part)``: строка
    # ОСВ с остатком метров даёт две проводки, и номер строки у них общий (#495).
    tx_id_by_key: dict[tuple[int, int], int] = {}
    for item in valid_items:
        # Determine per-row to_location_id
        to_loc: int = location_id
        if target_section_overrides:
            to_loc = target_section_overrides.get(
                item.source_row_number, to_loc
            )
        if to_loc == location_id:
            to_loc = item.target_section_id or location_id

        # Build comment with completed operations
        final_comment: str | None = item.comment
        if item.completed_stages:
            ops_names = ", ".join(
                s["operation_name"] for s in item.completed_stages
            )
            sep = " | " if final_comment else ""
            final_comment = f"{final_comment or ''}{sep}операции: {ops_names}"

        # Строки с одним артикулом, участком и длиной, но разными «Выполненные
        # операции», — физически разный материал (ADR-0055), поэтому признак
        # пишется в проводку и попадает в ключ остатка. Раньше он уезжал
        # только в текст комментария, и такие строки сливались в одну.
        row_ops = _row_completed_operations(item)

        row_quality = _resolve_item_quality_state(
            item, quality_state, quality_state_overrides
        )
        cmd = StockCommand(
            product_id=item.product_id,  # type: ignore[arg-type]
            to_location_id=to_loc,
            quantity=Decimal(str(item.quantity)),
            # Габаритная группа строки (ADR-0003, п. 3); None = безразмерные.
            dimensions=item.dimensions,
            completed_operations=row_ops,
            reason=Reason.MANUAL_IN,
            quality_state=row_quality,
            # ОСВ: только пометка без чисел (спека §3 п.12). Ручной шаблон
            # сохраняет свой комментарий и подпись операций как раньше.
            comment=(
                _OSV_TRANSACTION_COMMENT
                if _is_1c_osv_item(item)
                else (final_comment or _MANUAL_TRANSACTION_COMMENT)
            ),
            source_ref=batch_source_ref,
            created_by=user.id if user else 1,
            created_by_user_name=(
                user.full_name
                if (user and user.full_name)
                else (user.username if user else "system")
            ),
            action_id=action.id,
        )
        tx = await svc.record(db, cmd)
        transaction_ids.append(tx.id)
        tx_id_by_key[(item.source_row_number, item.part)] = tx.id
        imported_count += 1

    # --- История импорта (ADR-0052) ------------------------------------------
    zero_balance_skipped = sum(
        1 for item in skipped_items if item.skip_reason == SKIP_REASON_ZERO_BALANCE
    )
    service_row_skipped = sum(
        1 for item in skipped_items if item.skip_reason == SKIP_REASON_SERVICE_ROW
    )
    batch = StockImportBatch(
        action_id=action.id,
        file_id=file_id,
        location_id=location_id,
        status=StockImportBatchStatus.APPLIED,
        legacy=False,
        clear_existing=clear_existing,
        sheet_name=sheet_name,
        total_rows=len(items),
        imported_rows=imported_count,
        # Пропущенные — и ошибки, и разобранные строки (#464, #492): «не
        # загружено» у них общее, а причина видна в предпросмотре и в summary.
        # `skipped_registry` — строки, объяснённые каталогом; `skipped_zero_balance`
        # — нулевые остатки ОСВ.
        skipped_rows=len(invalid_items) + len(skipped_items),
        summary={
            "quality_state": quality_state.value,
            "source": "clipboard" if file_id is None else "excel",
            "skipped_registry": (
                len(skipped_items) - zero_balance_skipped - service_row_skipped
            ),
            "skipped_zero_balance": zero_balance_skipped,
            "skipped_service_row": service_row_skipped,
        },
        created_by=user.id if user else None,
        created_by_name=(
            (user.full_name or user.username) if user else "system"
        ),
    )
    db.add(batch)
    await db.flush()

    for item in items:
        if item.status == "skipped":
            # Пропуск (#464, нулевой остаток #492) — не вердикт импорта: строка
            # не грузилась и не ошибка. Её число несут `skipped_rows` и
            # `summary.skipped_*`, а `valid`/`invalid` остаются тем, что
            # импорт действительно рассматривал.
            continue
        row_quality = _resolve_item_quality_state(
            item, quality_state, quality_state_overrides
        )
        is_valid = item.status == "valid" and item.product_id is not None
        # Целевой участок повторяет решение фазы заливки, иначе «посмотреть»
        # покажет склад, отличный от того, куда реально залили.
        to_loc = location_id
        if target_section_overrides:
            to_loc = target_section_overrides.get(item.source_row_number, to_loc)
        if to_loc == location_id:
            to_loc = item.target_section_id or location_id
        db.add(
            StockImportRow(
                batch_id=batch.id,
                source_row_number=item.source_row_number,
                sku=item.sku or "",
                matched_sku=item.matched_sku,
                product_id=item.product_id,
                quantity=(
                    Decimal(str(item.quantity))
                    if is_valid and item.quantity is not None
                    else None
                ),
                source_code=item.source_code,
                source_quantity_m=(
                    Decimal(str(item.source_quantity_m))
                    if item.source_quantity_m is not None
                    else None
                ),
                dimensions=item.dimensions,
                completed_operations=_row_completed_operations(item) if is_valid else None,
                target_section_id=to_loc,
                quality_state=row_quality.value,
                status=(
                    StockImportRowStatus.VALID
                    if is_valid
                    else StockImportRowStatus.INVALID
                ),
                stock_transaction_id=tx_id_by_key.get(
                    (item.source_row_number, item.part)
                ),
                errors=list(item.errors),
                warnings=list(item.warnings),
                raw_values=list(item.raw_values),
            )
        )

    await db.commit()

    return ImportResult(
        success=True,
        imported_count=imported_count,
        errors=errors,
        transaction_ids=transaction_ids,
        action_id=action.id,
        batch_id=batch.id,
    )


_TEMPLATE_SECTION_FALLBACKS: dict[str, str] = {
    "RAW_STOCK": "Склад сырья",
    "PREP_STOCK": "Склад подготовки",
    "WIP_STOCK": "Склад полуфабриката",
}
_TEMPLATE_ROW3_OPERATION_NAMES = ("Дробеструй", "Чёрный", "Стрейч")


async def _template_section_name(db: AsyncSession, code: str) -> str:
    result = await db.execute(
        select(Section.name).where(Section.code == code, Section.is_active.is_(True))
    )
    name = result.scalar_one_or_none()
    return name or _TEMPLATE_SECTION_FALLBACKS[code]


async def _template_example_row3_operations(db: AsyncSession) -> str:
    ops_dict = await resolve_operations_dictionary(db)
    known = {op["operation_name"] for op in ops_dict}
    resolved = [name for name in _TEMPLATE_ROW3_OPERATION_NAMES if name in known]
    if resolved:
        return ", ".join(resolved)
    return ", ".join(_TEMPLATE_ROW3_OPERATION_NAMES)


async def generate_remainders_template_for_location(
    db: AsyncSession,
    location_id: int,
) -> bytes:
    """Generate an Excel template (.xlsx) for remainders import.

    Те же примеры строк, что в UI модалки импорта остатков:
    ``Артикул | Кол-во | Статус качества | Операции | Участок | Коммент. | Длина``
    («Длина» — в метрах, запятая или точка: «2,7»; пусто = типовой размер).

    Args:
        db: Database session.
        location_id: Location to validate existence.

    Returns:
        Raw bytes of the .xlsx file.

    Raises:
        ValueError: If the location does not exist.
    """
    from openpyxl import Workbook

    location = await db.get(Section, location_id)
    if location is None:
        raise ValueError(f"Location with id={location_id} not found")

    raw_name = await _template_section_name(db, "RAW_STOCK")
    prep_name = await _template_section_name(db, "PREP_STOCK")
    wip_name = await _template_section_name(db, "WIP_STOCK")
    row3_ops = await _template_example_row3_operations(db)

    wb = Workbook()
    ws = wb.active
    ws.title = "Импорт остатков"

    ws.append(["Артикул", "Кол-во", "Статус качества", "Операции", "Участок", "Коммент.", "Длина"])
    ws.append(["361", 200, "Годный", "", raw_name, "", ""])
    ws.append(["ALS1289", 150, "Годный", "Дробеструй", prep_name, "Партия A", "2,7"])
    ws.append(["ЮП-2630", 80, "Окончательный брак", row3_ops, wip_name, "Срочный заказ", "1,8"])

    ws.column_dimensions["A"].width = 25
    ws.column_dimensions["B"].width = 15
    ws.column_dimensions["C"].width = 25
    ws.column_dimensions["D"].width = 18
    ws.column_dimensions["E"].width = 40
    ws.column_dimensions["F"].width = 30
    ws.column_dimensions["G"].width = 12

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()


# ─── Preview table query (server pagination / filter / sort) ───────────────────

# Порядок превью без параметра сортировки прежний: номер строки листа
# по возрастанию. Набор допустимых полей отдельно не объявляется — он
# выводится из таблицы ключей ``_preview_sort_keys`` (sort_items отвечает 400
# на поле, которого в ней нет), поэтому забыть поле невозможно.
_PREVIEW_SORT_DEFAULT = SortClause("row", "asc")

_PREVIEW_QUALITY_LABELS: dict[QualityState, str] = {
    QualityState.GOOD: "Годный",
    QualityState.SCRAP: "Брак",
    QualityState.FINAL_SCRAP: "Окончательный брак",
    QualityState.REWORK: "Переделка",
}


@dataclass
class RemainderSectionMeta:
    """Compact per-row section info for client-side override validation."""

    source_row_number: int
    status: Literal["valid", "invalid", "skipped"]
    target_section_id: int | None
    target_section_name: str | None


@dataclass
class RemainderPreviewQueryResult:
    items: list[RemainderItem]
    items_total: int
    section_meta: list[RemainderSectionMeta]


def _norm_preview_text(value: str) -> str:
    return " ".join(str(value).lower().split())


def _matches_preview_partial(haystack: str, needle: str | None) -> bool:
    if needle is None or not needle.strip():
        return True
    return _norm_preview_text(needle) in _norm_preview_text(haystack)


def _preview_has_section_in_file(item: RemainderItem) -> bool:
    name = (item.target_section_name or "").strip()
    return bool(name and name not in ("—", "-"))


def _preview_effective_section_id(
    item: RemainderItem,
    target_section_overrides: dict[int, int] | None,
) -> int | None:
    if target_section_overrides and item.source_row_number in target_section_overrides:
        return target_section_overrides[item.source_row_number]
    return item.target_section_id


def _preview_operations_label(item: RemainderItem) -> str:
    """Подпись оси операций в предпросмотре — общее правило, а не «—» (#242).

    Значение колонки обязано совпадать с тем, что печатает клиент
    (``formatCompletedOperationsLabel``), иначе выбор значения из списка
    фильтра искал бы текста, которого в ячейке нет, и молча вернул бы ноль
    строк. Ось даёт ``_row_completed_operations`` — ровно то, что уедет в
    импорт: пустая колонка пишет в баланс ``NULL`` (ADR-0055 п.6), поэтому и
    подпись её — «не зафиксировано»; имена берутся из разрешённых этапов.
    """
    return format_completed_operations_label(
        _row_completed_operations(item), item.completed_stages
    )


def _preview_quality_label(
    item: RemainderItem,
    *,
    default_quality_state: QualityState,
    quality_state_overrides: dict[int, QualityState] | None,
) -> str:
    state = _resolve_item_quality_state(item, default_quality_state, quality_state_overrides)
    return _PREVIEW_QUALITY_LABELS.get(state, state.value)


def _preview_section_label(
    item: RemainderItem,
    *,
    target_section_overrides: dict[int, int] | None,
    section_names: dict[int, str],
) -> str:
    if _preview_has_section_in_file(item) and item.target_section_name:
        return item.target_section_name
    section_id = _preview_effective_section_id(item, target_section_overrides)
    if section_id is None:
        return "—"
    return section_names.get(section_id, f"#{section_id}")


# Подпись пропуска в предпросмотре — механизм, а не категория реестра: строка
# либо уже решена в реестре исключений, либо не нашла пары (в каталоге или в
# поддерживаемых единицах). Категория и заметка остаются в реестре, оператору в
# таблице достаточно одного короткого ответа (CODING_STANDARDS п.10–11).
SKIP_LABEL_IN_REGISTRY = "есть в исключениях"
SKIP_LABEL_NO_MATCH = "нет совпадения"
#: Нулевой остаток ОСВ: строка с оборотами, но без остатка. Не реестр
#: исключений — позиция наша, проводки просто не будет (ADR-0077).
SKIP_REASON_ZERO_BALANCE = "zero_balance"
SKIP_LABEL_ZERO_BALANCE = "Нулевой остаток"
#: Служебная строка источника («Итого», «Всего», пустое наименование):
#: разобрана человеком, не позиция номенклатуры (ADR-0089 п.7).
SKIP_REASON_SERVICE_ROW = "service_row"
SKIP_LABEL_SERVICE_ROW = "Служебная строка"


def _preview_errors_label(item: RemainderItem) -> str:
    if item.status == "skipped":
        # Не ошибка: колонка объясняет строку прямо в таблице (#464), а статус и
        # его счётчик живут отдельно. Второй строки-заметки нет: она повторяла
        # подпись и удваивала высоту строки. Префикс «Пропущено: » держит e2e
        # (`remainders-import-preview.spec.ts`) и счётчик в шапке.
        label = item.skip_reason_label or SKIP_LABEL_NO_MATCH
        return f"Пропущено: {label}"
    if not item.errors:
        return "—" if item.status == "valid" else "Ошибка"
    return ", ".join(item.errors)


def _preview_cell_value(
    item: RemainderItem,
    field: str,
    *,
    default_quality_state: QualityState,
    target_section_overrides: dict[int, int] | None,
    quality_state_overrides: dict[int, QualityState] | None,
    section_names: dict[int, str],
) -> str:
    if field == "row":
        return str(item.source_row_number)
    if field == "sku":
        return item.sku
    if field == "quantity":
        return "—" if item.quantity is None else str(item.quantity)
    if field == "length":
        return item.dimensions_label
    if field == "operations":
        return _preview_operations_label(item)
    if field == "quality":
        return _preview_quality_label(
            item,
            default_quality_state=default_quality_state,
            quality_state_overrides=quality_state_overrides,
        )
    if field == "section":
        return _preview_section_label(
            item,
            target_section_overrides=target_section_overrides,
            section_names=section_names,
        )
    if field == "errors":
        return _preview_errors_label(item)
    return ""


def _preview_matches_search(item: RemainderItem, search: str | None) -> bool:
    if search is None or not search.strip():
        return True
    needle = search.strip()
    haystacks = [
        item.sku,
        item.product_name or "",
        item.source_code or "",
        str(item.source_row_number),
    ]
    return any(_matches_preview_partial(haystack, needle) for haystack in haystacks)


def _preview_matches_column_filters(
    item: RemainderItem,
    *,
    default_quality_state: QualityState,
    target_section_overrides: dict[int, int] | None,
    quality_state_overrides: dict[int, QualityState] | None,
    section_names: dict[int, str],
    column_filters: dict[str, str | None],
) -> bool:
    for field_name, needle in column_filters.items():
        if needle is None or not needle.strip():
            continue
        cell = _preview_cell_value(
            item,
            field_name,
            default_quality_state=default_quality_state,
            target_section_overrides=target_section_overrides,
            quality_state_overrides=quality_state_overrides,
            section_names=section_names,
        )
        if not _matches_preview_partial(cell, needle):
            return False
    return True


def _preview_length_mm(item: RemainderItem) -> float:
    """Числовая длина строки превью; безразмерные (—) — в начале (-1.0)."""
    length_mm = (item.dimensions or {}).get(LENGTH_MM)
    if isinstance(length_mm, (int, float)):
        return float(length_mm)
    return -1.0


def _preview_sort_keys(
    *,
    default_quality_state: QualityState,
    target_section_overrides: dict[int, int] | None,
    quality_state_overrides: dict[int, QualityState] | None,
    section_names: dict[int, str],
) -> dict[str, Callable[[RemainderItem], object]]:
    """Таблица «поле ?sort= → значение ячейки» для сортировки превью.

    Числовые поля отдают число, текстовые — casefold-подпись колонки
    (регистр на порядок не влияет, как и раньше). Пустые значения, как и
    прежде, встают в начало: количество без значения — ``-1``, длина без
    габарита — ``-1.0``; общий ``nulls_last`` здесь не применяется, иначе
    пустые поменялись бы местами с непустыми.

    Каждое поле сравнивается только со своим же типом: sort_items делает
    отдельный проход на приоритет, поэтому casefold-строка и число никогда
    не сравниваются между собой.
    """
    def _text(field: str) -> Callable[[RemainderItem], str]:
        return lambda item: _preview_cell_value(
            item,
            field,
            default_quality_state=default_quality_state,
            target_section_overrides=target_section_overrides,
            quality_state_overrides=quality_state_overrides,
            section_names=section_names,
        ).casefold()

    return {
        "row": lambda item: item.source_row_number,
        "quantity": lambda item: item.quantity if item.quantity is not None else -1,
        "length": _preview_length_mm,
        "sku": _text("sku"),
        "operations": _text("operations"),
        "quality": _text("quality"),
        "section": _text("section"),
        "errors": _text("errors"),
    }


def _preview_sort_tiebreaker(item: RemainderItem) -> int:
    """Последний уровень порядка — номер строки листа: он уникален, поэтому
    равные значения колонки сортировки не «мигают» между страницами."""
    return item.source_row_number


def build_remainder_section_meta(items: list[RemainderItem]) -> list[RemainderSectionMeta]:
    return [
        RemainderSectionMeta(
            source_row_number=item.source_row_number,
            status=item.status,
            target_section_id=item.target_section_id,
            target_section_name=item.target_section_name,
        )
        for item in items
    ]


def query_remainder_preview_items(
    items: list[RemainderItem],
    *,
    search: str | None = None,
    filter_status: str = "all",
    sort: str = "row:asc",
    limit: int = 50,
    offset: int = 0,
    default_quality_state: QualityState = QualityState.GOOD,
    target_section_overrides: dict[int, int] | None = None,
    quality_state_overrides: dict[int, QualityState] | None = None,
    section_names: dict[int, str] | None = None,
    row: str | None = None,
    sku: str | None = None,
    quantity: str | None = None,
    length: str | None = None,
    operations: str | None = None,
    quality: str | None = None,
    section: str | None = None,
    errors: str | None = None,
) -> RemainderPreviewQueryResult:
    """Filter, sort and paginate parsed remainder preview rows in memory."""
    resolved_section_names = section_names or {}
    section_meta = build_remainder_section_meta(items)

    filtered = list(items)
    if filter_status in {"invalid", "skipped"}:
        filtered = [item for item in filtered if item.status == filter_status]

    if search:
        filtered = [item for item in filtered if _preview_matches_search(item, search)]

    column_filters = {
        "row": row,
        "sku": sku,
        "quantity": quantity,
        "length": length,
        "operations": operations,
        "quality": quality,
        "section": section,
        "errors": errors,
    }
    if any(value and value.strip() for value in column_filters.values()):
        filtered = [
            item
            for item in filtered
            if _preview_matches_column_filters(
                item,
                default_quality_state=default_quality_state,
                target_section_overrides=target_section_overrides,
                quality_state_overrides=quality_state_overrides,
                section_names=resolved_section_names,
                column_filters=column_filters,
            )
        ]

    # Приоритеты слева направо, в конце tiebreaker по номеру строки листа.
    sort_clauses = parse_sort(sort, default=_PREVIEW_SORT_DEFAULT)
    filtered = sort_items(
        filtered,
        sort_clauses,
        _preview_sort_keys(
            default_quality_state=default_quality_state,
            target_section_overrides=target_section_overrides,
            quality_state_overrides=quality_state_overrides,
            section_names=resolved_section_names,
        ),
        tiebreaker=_preview_sort_tiebreaker,
    )

    items_total = len(filtered)
    safe_limit = max(1, min(limit, PREVIEW_ITEMS_MAX_LIMIT))
    safe_offset = max(0, offset)
    page_items = filtered[safe_offset: safe_offset + safe_limit]

    return RemainderPreviewQueryResult(
        items=page_items,
        items_total=items_total,
        section_meta=section_meta,
    )
