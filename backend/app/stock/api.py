"""FastAPI router for the Stock Ledger.

Mounted at ``/api/stock``. Read-only endpoints для сверки и будущего
UI-перехода (Этап 6). Старый ``/api/spg/*`` остаётся live до Этапа 7 —
никаких ``if legacy`` флагов, версии живут параллельно.

Endpoints:

  * ``GET /stock/balance``             — список групп эквивалентных
    артикулов на осях ``(участок, качество, размер, операции)``
    с фильтрами, поиском, сортировкой и пагинацией ``limit`` / ``offset``;
    строка несёт сумму и раскрытие ``items`` по фактическим SKU (ADR-0073).
  * ``GET /stock/balance/by-product/{product_id}`` — все балансы
    конкретного продукта по локациям.
  * ``GET /stock/transactions``        — лента StockTransaction с
    фильтрами ``product_id`` / ``transfer_id`` / ``task_id`` / ``reason``
    и пагинацией ``limit`` / ``offset``.

Все эндпоинты требуют только reader-роль: это аудит/сверка, не мутация.
Запись идёт исключительно через сервисы доменов (transfer_send и т.д.),
прямого write-API здесь нет — см. принцип «единственный путь записи» в
``app/stock/services.py::StockCommandService``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, cast, func, or_, select, text
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.types import String

from app.api.deps import READER_ROLES, WRITER_ROLES, get_current_user, require_role
from app.api.pagination import page_limit
from app.core.database import get_db
from app.core.sorting import SortClause, apply_sort, parse_sort, sort_items
from app.domain.dimensions import format_dimensions
from app.models.import_template import ImportTemplate
from app.models.product import Product
from app.models.route import SectionOperation
from app.models.section import Section
from app.models.user import User
from app.schemas.column_values import ColumnValuesOut
from app.seeds.canon.dependencies import get_plant_config
from app.seeds.canon.models import PlantConfig
from app.services import column_values
from app.services.action_journal_service import action_journal_service
from app.services.material_operations import (
    OPERATIONS_EMPTY_LABEL,
    OPERATIONS_NOT_RECORDED_LABEL,
    completed_operation_stages,
)
from app.services.plan_import_service import _get_or_create_import_file
from app.services.product_alias_groups import (
    AliasGroupCache,
    AliasGroups,
    load_alias_groups,
)
from app.stock.import_1c_osv import (
    SOURCE_KIND_1C_OSV,
    SOURCE_KIND_MANUAL_TEMPLATE,
    ParsedRemainders,
    SourceKind,
    _lookup_1c_products,
    describe_remainder_sheets,
    parse_remainders_sheet,
    resolve_1c_osv_completed_operations,
    resolve_1c_osv_quantities,
    resolve_1c_storage_section,
)
from app.stock.import_service import (
    PREVIEW_ITEMS_MAX_LIMIT,
    ImportResult,
    apply_remainders_import,
    generate_remainders_template_for_location,
    parse_remainders_clipboard,
    query_remainder_preview_items,
    resolve_completed_stages,
    resolve_operations_dictionary,
    resolve_remainder_dimensions,
    resolve_target_section,
)
from app.stock.import_service import _lookup_products as _lookup_remainder_products
from app.stock.models import (
    QualityState,
    Reason,
    StockBalance,
    StockTransaction,
)
from app.stock.preview_cache import (
    SOURCE_KIND_CLIPBOARD,
    SOURCE_KIND_FILE,
    get_cached_remainder_parsed,
    get_remainder_preview_source,
    remember_remainder_preview_source,
    store_remainder_parsed,
)
from app.stock.services import StockCommand, StockCommandService, StockValidationError

router = APIRouter(prefix="/stock", tags=["stock-ledger"])


async def _load_template_column_mapping(
    db: AsyncSession, template_id: int | None
) -> dict | None:
    """column_mapping шаблона импорта или None (→ дефолт «маппинг остатков» из JSON)."""
    if template_id is None:
        return None
    template = await db.get(ImportTemplate, template_id)
    if template is None:
        raise HTTPException(
            status_code=404, detail=f"Шаблон импорта с id={template_id} не найден"
        )
    return dict(template.column_mapping or {})


async def _parse_remainder_source_content(
    db: AsyncSession,
    *,
    content: bytes,
    source_kind: str,
    sheet_index: int,
    row_selection: str | None,
    column_mapping: dict | None = None,
) -> ParsedRemainders:
    """Разобрать остатки из уже прочитанного содержимого и обогатить ОСВ.

    ``source_kind`` — ``file`` (xlsx) или ``clipboard``. Выделено из
    ``_parse_remainder_import_source``, чтобы предпросмотр мог разбирать
    источник один раз и брать готовые строки из кэша (#472), а импорт — свой
    свежий разбор.
    """
    try:
        if source_kind == "clipboard":
            sheet_name, total_rows, items, summary = await parse_remainders_clipboard(
                content.decode("utf-8"), row_selection, column_mapping
            )
            parsed = ParsedRemainders(
                sheet_name=sheet_name,
                total_rows=total_rows,
                items=items,
                summary=summary,
                source_kind=SOURCE_KIND_MANUAL_TEMPLATE,
            )
        else:
            parsed = await parse_remainders_sheet(
                content, sheet_index, row_selection, column_mapping
            )
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if parsed.source_kind == SOURCE_KIND_1C_OSV:
        await _lookup_1c_products(db, parsed.items)
        await resolve_1c_osv_quantities(db, parsed.items)
        # Ось выполненных операций — префикс маршрута по маркерам наименования
        # (#468). Полуфабрикат получает свой участок (Склад ГП), поэтому
        # участок листа ниже ставится только строкам без собственного.
        await resolve_1c_osv_completed_operations(db, parsed.items)
        section_id, section_name = await resolve_1c_storage_section(
            db, parsed.header_rows
        )
        parsed.detected_section_id = section_id
        parsed.detected_section_name = section_name
        if section_id is not None:
            for item in parsed.items:
                if item.target_section_name is None:
                    item.target_section_id = section_id
                    item.target_section_name = section_name
    return parsed


async def _parse_remainder_import_source(
    db: AsyncSession,
    *,
    file: UploadFile | None,
    clipboard_text: str | None,
    sheet_index: int,
    row_selection: str | None,
    column_mapping: dict | None = None,
) -> ParsedRemainders:
    """Разобрать остатки из файла или буфера и обогатить строки ОСВ.

    Режим выбирается по заголовкам листа (#458, спека §6.1): ОСВ 1С сразу
    приводит строки к артикулам, нормальной длине и штукам, ручной шаблон
    идёт прежним путём (обогащение делает вызывающий).
    """
    has_file = file is not None and file.filename
    has_clipboard = bool(clipboard_text and clipboard_text.strip())

    if has_file and has_clipboard:
        raise HTTPException(
            status_code=422,
            detail="Укажите либо файл, либо данные из буфера обмена",
        )
    if not has_file and not has_clipboard:
        raise HTTPException(
            status_code=422,
            detail="Укажите файл или вставьте данные из буфера обмена",
        )

    if has_clipboard:
        content = (clipboard_text or "").encode("utf-8")
        source_kind = "clipboard"
    else:
        content = await file.read()  # type: ignore[union-attr]
        source_kind = "file"

    return await _parse_remainder_source_content(
        db,
        content=content,
        source_kind=source_kind,
        sheet_index=sheet_index,
        row_selection=row_selection,
        column_mapping=column_mapping,
    )


async def _resolve_remainder_preview_source(
    *,
    file: UploadFile | None,
    clipboard_text: str | None,
    source_token: str | None,
) -> tuple[bytes, str, str]:
    """Содержимое, род источника и токен для повторных запросов предпросмотра.

    Источник приходит один раз (файл/буфер), дальше клиент шлёт только
    ``source_token``: смена фильтра/сортировки/чипа не отправляет файл
    повторно (#472). Токен — ``sha256`` содержимого, поэтому новый файл
    естественно даёт новый ключ кэша.
    """
    has_file = file is not None and file.filename
    has_clipboard = bool(clipboard_text and clipboard_text.strip())

    if source_token:
        if has_file or has_clipboard:
            raise HTTPException(
                status_code=422,
                detail="Укажите либо файл/буфер обмена, либо source_token",
            )
        stored = get_remainder_preview_source(source_token)
        if stored is None:
            raise HTTPException(
                status_code=410,
                detail="Источник предпросмотра устарел — загрузите файл заново",
            )
        content, kind = stored
        return content, kind, source_token

    if has_file and has_clipboard:
        raise HTTPException(
            status_code=422,
            detail="Укажите либо файл, либо данные из буфера обмена",
        )
    if not has_file and not has_clipboard:
        raise HTTPException(
            status_code=422,
            detail="Укажите файл или вставьте данные из буфера обмена",
        )

    if has_clipboard:
        content = (clipboard_text or "").encode("utf-8")
        kind = SOURCE_KIND_CLIPBOARD
    else:
        content = await file.read()  # type: ignore[union-attr]
        kind = SOURCE_KIND_FILE
    token = remember_remainder_preview_source(content, kind)
    return content, kind, token


async def _load_remainder_preview_parsed(
    db: AsyncSession,
    *,
    content: bytes,
    source_kind: str,
    source_token: str,
    sheet_index: int,
    row_selection: str | None,
    template_id: int | None,
    column_mapping: dict | None,
) -> ParsedRemainders:
    """Разобранный и обогащённый лист — из кэша или разбором источника.

    Ключ — то, от чего зависит сам разбор: лист, выбор строк и шаблон. Фильтры,
    сортировка и оверрайды качества/участка к разбору не относятся — они
    применяются к готовым строкам ниже.
    """
    cache_key = (sheet_index, (row_selection or "").strip(), template_id or 0)
    cached = get_cached_remainder_parsed(source_token, cache_key)
    if cached is not None:
        return cached

    parsed = await _parse_remainder_source_content(
        db,
        content=content,
        source_kind=source_kind,
        sheet_index=sheet_index,
        row_selection=row_selection,
        column_mapping=column_mapping,
    )

    # Ручной шаблон обогащается здесь же: иначе повторный запрос предпросмотра
    # с тем же токеном вернул бы строки без артикулов и габаритов.
    if parsed.source_kind != SOURCE_KIND_1C_OSV:
        await _lookup_remainder_products(db, parsed.items)
        # Габариты: явная длина / типовой размер / invalid (ADR-0003, п. 3)
        await resolve_remainder_dimensions(db, parsed.items)

    # Resolve completed stages and target sections — тоже один раз на лист:
    # повторные запросы предпросмотра берут готовые строки из кэша.
    ops_dict = await resolve_operations_dictionary(db)
    for item in parsed.items:
        if item.completed_operations_raw and not item.completed_stages:
            item.completed_stages = await resolve_completed_stages(
                db,
                item.completed_operations_raw,
                ops_dict,
                item.errors,
            )
        if item.target_section_name:
            sec_id, _ = await resolve_target_section(
                db,
                item.target_section_name,
                item.errors,
            )
            item.target_section_id = sec_id

    store_remainder_parsed(source_token, cache_key, parsed, len(parsed.items))
    return parsed


# ─── Schemas ──────────────────────────────────────────────────────────────────


class StockBalanceCompletedStageOut(BaseModel):
    sequence: int
    section_code: str
    section_name: str
    section_icon: str | None = None
    section_icon_color: str | None = None
    operation_code: str | None
    operation_name: str
    op_icon: str | None = None
    op_icon_color: str | None = None
    is_significant: bool = True


class StockBalanceOut(BaseModel):
    id: int
    product_id: int
    product_sku: str | None = None
    location_id: int
    location_name: str | None = None
    quality_state: QualityState
    balance_qty: str  # Decimal → str для стабильной сериализации
    # Габаритная группа остатка (ADR-0001); None = legacy/безразмерные.
    dimensions: dict | None = None
    dimensions_label: str = "—"
    # Признак пройденных операций строки остатка (ADR-0055) — часть ключа,
    # поэтому отдаётся наружу: по нему UI различает строки одного участка.
    completed_operations: list[str] | None = None
    completed_stages: list[StockBalanceCompletedStageOut] = Field(default_factory=list)
    refreshed_at: str | None = None

    model_config = ConfigDict(from_attributes=True)


class StockBalanceItemOut(BaseModel):
    """Фактическая SKU-строка внутри группы эквивалентов.

    Раскрытие строки «одной кучи»: оператор видит, из каких артикулов она
    сложилась и сколько лежит по каждому. ``quantity`` — строка Decimal, как и
    ``balance_qty`` строки: фронт не должен ловить потерю точности на float.
    """

    balance_id: int
    product_id: int
    sku: str | None = None
    quantity: str


class StockBalanceGroupOut(StockBalanceOut):
    """Строка остатков = группа эквивалентов на оси ключа (спека §7–§8).

    Оси группы — ``(alias_group_key, участок, качество, размер, пройденные
    операции)``. ``balance_qty`` и ``items`` — вся куча на этих осях, даже если
    фильтр задел только одного её члена: склад — одна куча.

    Поля базовой строки сохранены для обратной совместимости: ``id`` —
    минимальный ``balance_id`` группы, ``product_id``/``product_sku`` —
    артикул-представитель (SKU с минимальным ``product_id``, канонического
    артикула нет).

    ``rows`` оставлено для совместимости прежнего контракта и всегда ``None``:
    верхний уровень «артикул + качество» отдаётся отдельной моделью
    :class:`StockBalanceArticleOut`.
    """

    alias_group_key: int
    alias_group_skus: list[str] = Field(default_factory=list)
    items: list[StockBalanceItemOut] = Field(default_factory=list)
    rows: list[StockBalanceGroupOut] | None = None


class StockBalanceArticleOut(BaseModel):
    """Верхний уровень «артикул + качество» (спека §7–§8, ADR-0083).

    Артикул — группа эквивалентов (ADR-0073) плюс качество. Полей складской
    строки (участок, размер, операции, SKU-представитель) у него нет: внутри
    артикула они разные. ``balance_qty`` — сумма по всем складским строкам,
    ``rows`` — они же.
    """

    id: int
    product_id: int
    quality_state: QualityState
    balance_qty: str
    alias_group_key: int
    alias_group_skus: list[str] = Field(default_factory=list)
    rows: list[StockBalanceGroupOut] = Field(default_factory=list)


class StockBalancesListResponse(BaseModel):
    balances: list[StockBalanceGroupOut | StockBalanceArticleOut]
    total: int
    limit: int
    offset: int


class StockTransactionsListResponse(BaseModel):
    transactions: list[StockTransactionOut]
    total: int
    limit: int
    offset: int


class StockTransactionOut(BaseModel):
    id: int
    product_id: int
    from_location_id: int | None
    from_location_name: str | None = None
    to_location_id: int | None
    to_location_name: str | None = None
    quantity: str
    dimensions: dict | None = None
    dimensions_label: str = "—"
    reason: Reason
    from_quality_state: QualityState
    to_quality_state: QualityState
    task_id: int | None
    transfer_id: int | None
    section_plan_line_id: int | None
    reverses_id: int | None
    source_ref: str | None
    idempotency_key: str | None
    comment: str | None
    created_by: int | None
    executor_user_id: int | None
    created_by_user_name: str | None
    executor_user_name: str | None
    performed_at: str | None
    accounted_at: str | None
    is_post_factum: bool
    created_at: str | None

    model_config = ConfigDict(from_attributes=True)


class StockAdjustmentIn(BaseModel):
    """Payload для ручной корректировки остатков (POST /stock/adjustment).

    ``reason`` определяет направление движения:
    * ``adjustment_in`` / ``manual_in`` — приход на ``location_id`` (to_location)
    * ``adjustment_out`` / ``manual_out`` — расход с ``location_id`` (from_location)

    ``completed_operations`` — признак пройденных операций (ADR-0055 п.3, п.12):
    группа остатка, которую оператор двигает. Списание ищет строку с тем же
    признаком, приход кладёт в него. ``None`` (поле не передано) — «состояние
    не зафиксировано»: расход ищет NULL-группу, приход кладёт в NULL-группу.
    Канонизация формы и проверка кодов по справочнику — тот же путь
    ``StockCommandService._resolve_completed_operations``, что и у плановых
    проводок: неизвестный код → 422 с ``неизвестные operation_code``.
    """

    product_id: int
    location_id: int
    quantity: float = Field(gt=0)
    reason: Reason
    quality_state: QualityState = QualityState.GOOD
    # Габарит (ADR-0001), например {"length_mm": 2700}; некорректная
    # форма → 422 (канонизация в StockCommandService.record()).
    dimensions: dict | None = None
    # Признак пройденных операций (ADR-0055): None — не зафиксировано,
    # список (в т.ч. пустой) — состояние известно.
    completed_operations: list[str] | None = None
    comment: str | None = None


class StockAdjustmentOut(BaseModel):
    id: int
    reason: Reason
    quantity: str
    created_at: str | None = None


# ─── Balance ──────────────────────────────────────────────────────────────────

# ─── Сортировка остатков (единый контракт ?sort=field:order,...) ─────────────
# Поля те же, что у контракта экрана: набор — источник истины для валидации,
# поэтому ?sort= незнакомого поля отвечает 400 (sort_items), а не молча
# откатывается на дефолт. Значения читаются из группы (см. _BalanceGroupView),
# а не из колонки StockBalance: строка ответа — группа эквивалентов, и
# сортировать её по одной случайной SKU-строке значило бы показывать не тот
# порядок, который видит оператор.
BALANCE_SORT_FIELDS = frozenset(
    {"sku", "quantity", "operations", "quality", "location", "product_id"}
)

# Article-уровень показывает только шапку: SKU, количество и качество. Участок,
# операции и product_id внутри артикула разные (или не напечатаны), поэтому
# сортировка по ним была бы сортировкой по невидимому значению.
ARTICLE_SORT_FIELDS = frozenset({"sku", "quantity", "quality"})

# Пустые значения уходят в конец в ЛЮБОМ направлении: у группы может не быть
# подписи SKU (артикул без SKU) или подписи операций (NULL/[] — оба пустых
# состояния, ADR-0055), а участок приходит из outerjoin и может отсутствовать.
BALANCE_SORT_NULLS_LAST_FIELDS = tuple(BALANCE_SORT_FIELDS)

# Без параметра сортировки порядок прежний: артикул по возрастанию.
_BALANCE_SORT_DEFAULT = SortClause("sku", "asc")


# Подписи пустых состояний оси операций (ADR-0055) живут в доменном модуле
# оси: тот же текст печатает сводка артикула, и второй набор строк разъехался
# бы с фильтром колонки.


def _balance_operations_label_expr():
    """Названия пройденных операций строки баланса, склеенные в одну строку.

    ADR-0055: признак лежит в самой строке остатка, поэтому подпись собирается
    из её кодов, а не разбирается из комментария последней приходной проводки.
    Прежний обратный разбор не мог различить две строки одного участка с
    разными операциями — обе получили бы подпись одной и той же проводки.

    Коды строки разворачиваются в элементы jsonb-массива
    (``jsonb_array_elements_text``; в PostgreSQL функция в ``FROM`` неявно
    латеральна, поэтому корреляция на ``stock_balances`` работает) и
    соединяются со справочником операций. Порядок склейки — ровно тот, что у
    ``resolve_operations_dictionary`` и, следовательно, у ``completed_stages``
    в ответе: ``(section.sort_order, section.id, operation.sort_order,
    operation.id)``, то есть маршрут читается слева направо, секции с равным
    ``sort_order`` — по ``section.id``, операции секции — по ``sort_order`` и
    ``id``. ``section.id`` здесь обязателен: без него SQL отсортировал бы
    равносекционные операции по ``operation.sort_order``, а справочник — по
    ``id`` секции, и подпись в ячейке разошлась бы с подписью в SQL. Отбор
    операций — тот же, что у ``resolve_operations_dictionary`` (значимые
    производственные): подпись колонки и ``completed_stages`` обязаны
    показывать одно и то же в одном и том же порядке — иначе фильтр по
    значению ячейки (ILIKE по этой подписи) молча вернёт ноль строк.
    """
    ops_values = (
        func.jsonb_array_elements_text(StockBalance.completed_operations)
        .table_valued("value")
        .alias("balance_ops")
    )
    # `array_agg(... ORDER BY ...)`, а не `string_agg(... ORDER BY ...)`:
    # PostgreSQL требует, чтобы ORDER BY шёл ПОСЛЕ всех обычных аргументов
    # агрегата, а разделитель у `string_agg` — второй аргумент. Порядок
    # элементов задаётся внутри `array_agg`, склейка — `array_to_string`.
    ordered_names = func.array_agg(
        aggregate_order_by(
            SectionOperation.operation_name,
            Section.sort_order,
            Section.id,
            SectionOperation.sort_order,
            SectionOperation.id,
        )
    )
    return (
        select(func.array_to_string(ordered_names, ", "))
        .select_from(SectionOperation)
        .join(Section, Section.id == SectionOperation.section_id)
        .join(ops_values, ops_values.c.value == SectionOperation.operation_code)
        .where(
            SectionOperation.is_significant.is_(True),
            SectionOperation.operation_type == "production",
        )
        .correlate(StockBalance)
        .scalar_subquery()
    )


def _balance_operations_filter(operations: str):
    """Фильтр колонки «Операции» по значению из UI.

    Два особых значения — не имена операций, а подписи пустых состояний, и
    обычный ILIKE по названиям их не найдёт: у строки с неразрешённым признаком
    просто нет названий. Поэтому «не зафиксировано» (NULL) и «без операций»
    ([]) разбираются в явные предикаты по колонке — иначе выбор такого
    значения в фильтре молча возвращал бы ноль строк.
    """
    label = operations.strip().lower()
    if label == OPERATIONS_NOT_RECORDED_LABEL:
        return or_(
            StockBalance.completed_operations.is_(None),
            StockBalance.completed_operations == text("'null'::jsonb"),
        )
    if label == OPERATIONS_EMPTY_LABEL:
        return StockBalance.completed_operations == cast([], JSONB)
    return _balance_operations_label_expr().ilike(f"%{operations}%")


def _balance_rows_stmt():
    """Строки баланса с участком (имя и код) и SKU — вход группировки.

    ``Section.code`` нужен поиску: ``?search=`` ищет и по коду участка, а
    фильтр по члену группы теперь считается в Python (см.
    :func:`_balance_group_matches`), поэтому код обязан прийти из запроса.
    """
    return (
        select(StockBalance, Section.name, Section.code, Product.sku)
        .outerjoin(Section, Section.id == StockBalance.location_id)
        .outerjoin(Product, Product.id == StockBalance.product_id)
    )


def _apply_balance_filters(
    stmt,
    *,
    product_id: int | None,
    location_id: int | None,
    location_ids: list[int] | None,
    quality_state: QualityState | None,
    search: str | None,
    sku: str | None,
    quantity: str | None,
    quality: str | None,
    location: str | None,
    operations: str | None,
):
    if product_id is not None:
        stmt = stmt.where(StockBalance.product_id == product_id)
    if location_id is not None:
        stmt = stmt.where(StockBalance.location_id == location_id)
    elif location_ids:
        stmt = stmt.where(StockBalance.location_id.in_(location_ids))
    if quality_state is not None:
        stmt = stmt.where(StockBalance.quality_state == quality_state)
    if sku is not None:
        stmt = stmt.where(Product.sku.ilike(f"%{sku}%"))
    if quantity is not None:
        stmt = stmt.where(cast(StockBalance.balance_qty, String).ilike(f"%{quantity}%"))
    if quality is not None:
        stmt = stmt.where(
            cast(StockBalance.quality_state, String).ilike(f"%{quality}%")
        )
    if location is not None:
        location_like = f"%{location}%"
        stmt = stmt.where(
            or_(
                Section.name.ilike(location_like),
                Section.code.ilike(location_like),
            )
        )
    if operations is not None:
        stmt = stmt.where(_balance_operations_filter(operations))
    if search:
        search_like = f"%{search}%"
        stmt = stmt.where(
            or_(
                Product.sku.ilike(search_like),
                cast(StockBalance.product_id, String).ilike(search_like),
                Section.name.ilike(search_like),
                Section.code.ilike(search_like),
            )
        )
    return stmt


# ─── Группа эквивалентов: read-time агрегат строк баланса ─────────────────────
#
# Почему группировка в Python, а не в SQL. Группа — транзитивное замыкание
# Product.aliases, которое строится на чтение (app/services/product_alias_groups,
# ADR-0073). Выразить его в GROUP BY значило бы либо материализовать замыкание
# (миграция — спека §8 её запрещает), либо тянуть рекурсивный CTE на каждый
# запрос экрана. Поэтому справочник читается один раз за запрос
# (AliasGroupCache), строки остатка — одним SELECT, а агрегация, фильтрация по
# члену группы, сортировка и пагинация считаются здесь, на сервере. Граница
# страниц от этого не страдает: страница режется по группам, а не по строкам
# баланса, и одна куча не может разъехаться по двум страницам.


@dataclass(slots=True)
class _BalanceSourceRow:
    """Строка StockBalance с подписанными участком и артикулом."""

    balance: StockBalance
    location_name: str | None
    location_code: str | None
    product_sku: str | None


@dataclass(slots=True)
class _BalanceGroup:
    """Сырая группа: ключ эквивалентов плюс строки одной кучи."""

    key: int
    skus: tuple[str, ...]
    rows: list[_BalanceSourceRow]


@dataclass(slots=True)
class _BalanceGroupView:
    """Группа с производными значениями — их читают фильтр, сортировка и ответ."""

    group: _BalanceGroup
    representative: _BalanceSourceRow
    total_qty: Decimal
    dimensions_key: str | None
    operations_key: tuple[str, ...] | None
    quality: str
    operations_label: str | None
    completed_stages: list[StockBalanceCompletedStageOut]
    refreshed_at: str | None


@dataclass(slots=True)
class _BalanceArticleView:
    """Верхний уровень группировки: артикул (группа эквивалентов) + качество.

    Суммы считаются по всем складским строкам артикула — участкам, размерам и
    группам операций. Годное и брак не смешиваются: качество входит в ключ.
    """

    key: int
    skus: tuple[str, ...]
    quality: str
    total_qty: Decimal
    rows: list[_BalanceGroupView]


def _quality_value(value) -> str:
    """Значение качества строкой: у ``str``-enum это ``.value``, а не ``repr``."""
    return value.value if isinstance(value, QualityState) else str(value)


def _canonical_dimensions_key(dimensions: dict | None) -> str | None:
    """Канонический ключ размера: ``None`` — отдельная группа, ключи сортируются.

    Сравнение идёт по JSONB-значению строки: Postgres уже нормализовал порядок
    ключей и числовую форму, ``sort_keys`` нужен лишь для повторяемости ключа
    между строками, пришедшими из разных запросов.
    """
    if dimensions is None:
        return None
    return json.dumps(dimensions, sort_keys=True, ensure_ascii=False, default=str)


def _canonical_operations_key(operations: list[str] | None) -> tuple[str, ...] | None:
    """Канонический ключ операций: ``None`` и ``[]`` — РАЗНЫЕ группы (ADR-0055)."""
    if operations is None:
        return None
    return tuple(sorted(str(code) for code in operations))


def _alias_identity(
    alias_groups: AliasGroups,
    product_id: int,
) -> tuple[int, tuple[str, ...]]:
    """Ключ эквивалентов и SKU группы для продукта строки."""
    group = alias_groups.group_for(product_id)
    if group is not None:
        return group.key, group.skus
    # Артикул без SKU в замыкание не попадает (product_alias_groups §2): его
    # остаток всё равно существует, и терять строку нельзя. Группа — он сам,
    # подписи SKU у неё нет.
    return int(product_id), ()


def _group_balance_rows(
    rows,
    alias_groups: AliasGroups,
) -> list[_BalanceGroup]:
    """Сложить строки в группы по ``(alias_group_key, участок, качество, размер, операции)``."""
    groups: dict[tuple, _BalanceGroup] = {}
    for balance, location_name, location_code, product_sku in rows:
        source = _BalanceSourceRow(balance, location_name, location_code, product_sku)
        group_key, skus = _alias_identity(alias_groups, balance.product_id)
        key = (
            group_key,
            balance.location_id,
            _quality_value(balance.quality_state),
            _canonical_dimensions_key(balance.dimensions),
            _canonical_operations_key(balance.completed_operations),
        )
        existing = groups.get(key)
        if existing is None:
            groups[key] = _BalanceGroup(key=group_key, skus=skus, rows=[source])
        else:
            existing.rows.append(source)
    return list(groups.values())


def _quantity_text(value: Decimal) -> str:
    """Количество в форме панели: точка, без хвостовых нулей шкалы БД."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _quantity_matches(needle: str, value: Decimal) -> bool:
    """Сравнение фильтра «Кол-во»: «1,5» и «1.5» находят одно и то же."""
    return needle.replace(",", ".").lower() in _quantity_text(value).lower()


def _balance_group_matches(
    group: _BalanceGroup,
    *,
    product_id: int | None,
    sku: str | None,
    quantity: str | None,
    search: str | None,
) -> bool:
    """Видимость группы по фильтрам уровня члена: совпал один — видна вся куча.

    Участок, качество, размер и операции — оси ключа, их фильтры применены в
    SQL (:func:`_apply_balance_filters`): они не могут зацепить одну строку
    кучи и оставить соседнюю. ``product_id``, ``sku``, ``quantity`` и
    ``search`` — свойства отдельного артикула или строки, поэтому здесь
    действует правило спеки §7: группа видна, если совпал хотя бы один её
    член, но ``balance_qty`` и ``items`` показывают всю кучу.
    """
    if product_id is not None and not any(
        row.balance.product_id == product_id for row in group.rows
    ):
        return False
    if sku is not None:
        needle = sku.lower()
        if not any(needle in (row.product_sku or "").lower() for row in group.rows):
            return False
    if quantity is not None:
        # Колонка показывает СУММУ группы, поэтому и фильтр сверяется с ней:
        # построчное совпадение вернуло бы строку с видимым числом, которого
        # нет в запросе (60 + 40 = 100, а ?quantity=100 искал бы «100» в
        # каждой из двух строк и не нашёл бы группу).
        total = sum(
            (Decimal(row.balance.balance_qty) for row in group.rows), Decimal(0)
        )
        if not _quantity_matches(quantity, total):
            return False
    if search:
        needle = search.lower()
        matched = False
        for row in group.rows:
            if (
                needle in (row.product_sku or "").lower()
                or needle in str(row.balance.product_id)
                or needle in (row.location_name or "").lower()
                or needle in (row.location_code or "").lower()
            ):
                matched = True
                break
        if not matched:
            return False
    return True


def _build_balance_group_view(
    group: _BalanceGroup,
    ops_dict: dict,
) -> _BalanceGroupView:
    """Производные значения группы: сумма, подписи, этапы, самая свежая строка."""
    representative = min(
        group.rows, key=lambda row: (row.balance.product_id, row.balance.id)
    )
    balance = representative.balance
    stages = [
        StockBalanceCompletedStageOut(**stage)
        for stage in completed_operation_stages(balance.completed_operations, ops_dict)
    ]
    # Подпись оси — имена операций в порядке справочника (тот же порядок, что
    # у completed_stages и SQL-подписи колонки). Пустое состояние (NULL или [])
    # подписи не имеет и в сортировке уходит в конец.
    operations_label = ", ".join(stage.operation_name for stage in stages) or None
    refreshed = [
        row.balance.refreshed_at for row in group.rows if row.balance.refreshed_at
    ]
    return _BalanceGroupView(
        group=group,
        representative=representative,
        total_qty=sum(
            (Decimal(row.balance.balance_qty) for row in group.rows), Decimal(0)
        ),
        dimensions_key=_canonical_dimensions_key(balance.dimensions),
        operations_key=_canonical_operations_key(balance.completed_operations),
        quality=_quality_value(balance.quality_state),
        operations_label=operations_label,
        completed_stages=stages,
        refreshed_at=max(refreshed).isoformat() if refreshed else None,
    )


# Поле ``?sort=`` → значение группы. Сортировка идёт по тому, что видит
# оператор: подпись SKU, сумма, подпись операций, качество, участок и
# артикул-представитель группы.
_BALANCE_GROUP_SORT_KEYS = {
    "sku": lambda view: ", ".join(view.group.skus) if view.group.skus else None,
    "quantity": lambda view: view.total_qty,
    "operations": lambda view: view.operations_label,
    "quality": lambda view: view.quality,
    "location": lambda view: view.representative.location_name,
    "product_id": lambda view: view.representative.balance.product_id,
}


def _balance_group_tiebreaker(view: _BalanceGroupView):
    """Полный ключ группы — стабильность порядка между страницами.

    Уровни повторяют оси ключа: артикул-представитель, участок, качество,
    размер, операции. ``None`` и ``[]`` операций не сливаются: у первого
    ключ ``("~",)``, у второго — ``("=",)``.
    """
    operations = view.operations_key
    return (
        view.representative.balance.product_id,
        view.representative.balance.location_id,
        view.quality,
        view.dimensions_key or "",
        ("~",) if operations is None else ("=", *operations),
    )


def _serialize_balance_group(view: _BalanceGroupView) -> StockBalanceGroupOut:
    """Группа → строка ответа: сумма, поля-представители и раскрытие ``items``."""
    group = view.group
    balance = view.representative.balance
    items = [
        StockBalanceItemOut(
            balance_id=row.balance.id,
            product_id=row.balance.product_id,
            sku=row.product_sku,
            quantity=str(row.balance.balance_qty),
        )
        for row in sorted(
            group.rows, key=lambda row: (row.balance.product_id, row.balance.id)
        )
    ]
    return StockBalanceGroupOut(
        # ``id`` строки — минимальный balance_id группы: стабильный ключ для
        # раскрытия на клиенте и обратная совместимость прежнего контракта.
        id=min(item.balance_id for item in items),
        product_id=balance.product_id,
        product_sku=view.representative.product_sku,
        location_id=balance.location_id,
        location_name=view.representative.location_name,
        quality_state=balance.quality_state,
        balance_qty=str(view.total_qty),
        dimensions=balance.dimensions,
        dimensions_label=format_dimensions(balance.dimensions),
        completed_operations=(
            list(view.operations_key) if view.operations_key is not None else None
        ),
        completed_stages=view.completed_stages,
        refreshed_at=view.refreshed_at,
        alias_group_key=group.key,
        alias_group_skus=list(group.skus),
        items=items,
    )


def _group_balance_articles(
    views: list[_BalanceGroupView],
) -> list[_BalanceArticleView]:
    """Свернуть складские строки в группы «артикул + качество».

    Артикул — группа эквивалентов (#394/ADR-0073): A и B на разных складах
    остаются одним артикулом. Качество — часть ключа, чтобы годное и брак
    никогда не попадали в одну сумму. Сумма — по всем осям строки (участок,
    размер, пройденные операции): это ответ на «сколько артикула всего».
    """
    articles: dict[tuple[int, str], _BalanceArticleView] = {}
    for view in views:
        key = (view.group.key, view.quality)
        existing = articles.get(key)
        if existing is None:
            articles[key] = _BalanceArticleView(
                key=view.group.key,
                skus=view.group.skus,
                quality=view.quality,
                total_qty=view.total_qty,
                rows=[view],
            )
        else:
            existing.total_qty += view.total_qty
            existing.rows.append(view)
    return list(articles.values())


# Поле ``?sort=`` → значение артикула. Только то, что напечатано в шапке:
# участок и операции внутри артикула разные, product_id не показан.
_ARTICLE_GROUP_SORT_KEYS = {
    "sku": lambda view: ", ".join(view.skus) if view.skus else None,
    "quantity": lambda view: view.total_qty,
    "quality": lambda view: view.quality,
}


def _article_group_tiebreaker(view: _BalanceArticleView):
    """Стабильный порядок артикулов между страницами: младший SKU + качество."""
    return (
        min(row.representative.balance.product_id for row in view.rows),
        view.quality,
    )


def _serialize_balance_article(view: _BalanceArticleView) -> StockBalanceArticleOut:
    """Артикул → строка ответа: сумма по всем осям и раскрытие ``rows``."""
    rows = sorted(view.rows, key=_balance_group_tiebreaker)
    serialized_rows = [_serialize_balance_group(row) for row in rows]
    return StockBalanceArticleOut(
        id=min(row.id for row in serialized_rows),
        product_id=min(row.product_id for row in serialized_rows),
        quality_state=serialized_rows[0].quality_state,
        balance_qty=str(view.total_qty),
        alias_group_key=view.key,
        alias_group_skus=list(view.skus),
        rows=serialized_rows,
    )


def _serialize_balance(
    row: StockBalance,
    location_name: str | None,
    product_sku: str | None = None,
    completed_stages: list[StockBalanceCompletedStageOut] | None = None,
) -> StockBalanceOut:
    return StockBalanceOut(
        id=row.id,
        product_id=row.product_id,
        product_sku=product_sku,
        location_id=row.location_id,
        location_name=location_name,
        quality_state=row.quality_state,
        balance_qty=str(row.balance_qty),
        dimensions=row.dimensions,
        dimensions_label=format_dimensions(row.dimensions),
        completed_operations=row.completed_operations,
        completed_stages=completed_stages or [],
        refreshed_at=row.refreshed_at.isoformat() if row.refreshed_at else None,
    )


async def _serialize_balances_with_operations(
    db: AsyncSession,
    rows: list[tuple[StockBalance, str | None, str | None]],
) -> list[StockBalanceOut]:
    """Сериализация остатков с подписью пройденных операций.

    ADR-0055: признак лежит в самой строке остатка, поэтому подпись собирается
    из её кодов. Прежний обратный разбор комментария последней приходной
    проводки не мог различить две строки одного участка с разными операциями —
    обе получили бы подпись одной и той же проводки, и в таблице «Операции»
    не осталось бы ни одного различия.

    Порядок ``completed_stages`` задаёт ``completed_operation_stages`` — позиция
    этапа в справочнике — и тем самым совпадает с SQL-подписью колонки
    (``_balance_operations_label_expr``): значение в ячейке, значение в списке
    фильтра и то, что ищет ``?operations=``, обязаны быть одной строкой.
    """
    if not rows:
        return []

    ops_dict = await resolve_operations_dictionary(db)

    result: list[StockBalanceOut] = []
    for row, location_name, product_sku in rows:
        # Код, которого нет в справочнике, в подпись не попадает: record()
        # отвергает такие на записи, он мог остаться лишь от удаления
        # справочной записи — молчаливое отбрасывание сделало бы строку
        # неотличимой от «операций не было».
        ordered = completed_operation_stages(row.completed_operations, ops_dict)
        stages_out = [StockBalanceCompletedStageOut(**stage) for stage in ordered]
        result.append(_serialize_balance(row, location_name, product_sku, stages_out))
    return result


async def _load_balance_views(
    db: AsyncSession,
    *,
    product_id: int | None,
    location_id: int | None,
    location_ids: list[int] | None,
    quality_state: QualityState | None,
    search: str | None,
    sku: str | None,
    quantity: str | None,
    quality: str | None,
    location: str | None,
    operations: str | None,
    group_by: Literal["row", "article"],
) -> tuple[list[_BalanceGroupView], list[_BalanceArticleView]]:
    """Отфильтрованные группы остатков и (в article-режиме) артикулы.

    Общий вход списка и справочника значений (#539): домен колонки обязан
    считаться по той же выборке, что и таблица, иначе выбранное значение не
    сузит список. Пагинация и сортировка сюда не входят — они меняют страницу,
    а не домен.
    """
    stmt = _balance_rows_stmt()
    # Оси ключа группы (участок, качество, размер, операции) можно резать в
    # SQL: они не «задевают» одну строку кучи, оставляя соседнюю. Фильтры
    # уровня члена (product_id, sku, quantity, search) — ниже, в Python.
    stmt = _apply_balance_filters(
        stmt,
        product_id=None,
        location_id=location_id,
        location_ids=location_ids,
        quality_state=quality_state,
        search=None,
        sku=None,
        quantity=None,
        quality=quality,
        location=location,
        operations=operations,
    )
    rows = (await db.execute(stmt)).all()

    alias_groups = await load_alias_groups(db, cache=AliasGroupCache())
    groups = _group_balance_rows(rows, alias_groups)
    visible = [
        group
        for group in groups
        if _balance_group_matches(
            group,
            product_id=product_id,
            sku=sku,
            # В article-режиме «Кол-во» — сумма артикула, а не сумма группы:
            # фильтр применяется ниже, после свёртки.
            quantity=None if group_by == "article" else quantity,
            search=search,
        )
    ]
    if not visible:
        return [], []

    ops_dict = await resolve_operations_dictionary(db)
    views = [_build_balance_group_view(group, ops_dict) for group in visible]
    articles: list[_BalanceArticleView] = []
    if group_by == "article":
        articles = _group_balance_articles(views)
        if quantity is not None:
            articles = [
                article
                for article in articles
                if _quantity_matches(quantity, article.total_qty)
            ]
    return views, articles


@router.get("/balance", response_model=StockBalancesListResponse)
async def list_balances(
    product_id: int | None = Query(default=None),
    location_id: int | None = Query(default=None),
    location_ids: list[int] | None = Query(default=None),
    quality_state: QualityState | None = Query(default=None),
    search: str | None = Query(
        default=None,
        description="Поиск по артикулу, product_id, названию участка",
    ),
    sku: str | None = Query(
        default=None,
        description="Column filter: ILIKE on product SKU",
    ),
    quantity: str | None = Query(
        default=None,
        description="Column filter: ILIKE on balance quantity",
    ),
    quality: str | None = Query(
        default=None,
        description="Column filter: ILIKE on quality_state enum value",
    ),
    location: str | None = Query(
        default=None,
        description="Column filter: ILIKE on section name or code",
    ),
    operations: str | None = Query(
        default=None,
        description=(
            "Column filter: operation name, or the empty-state labels "
            "«не зафиксировано» / «без операций» (ADR-0055)"
        ),
    ),
    sort: str = Query(
        default="sku:asc",
        description="Сортировка через запятую: field:asc|desc, например quantity:desc,location:asc",
    ),
    group_by: Literal["row", "article"] = Query(
        default="row",
        description=(
            "row — строка на оси (участок, качество, размер, операции); "
            "article — верхний уровень «артикул + качество» с суммой по всем "
            "осям и раскрытием rows. Пагинация и total — по выбранному уровню."
        ),
    ),
    limit: int = page_limit(),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_role(READER_ROLES)),
) -> StockBalancesListResponse:
    """Список остатков, сгруппированных по эквивалентным артикулам.

    Строка ответа — группа ``(alias_group_key, участок, качество, размер,
    пройденные операции)``, а не отдельная ``StockBalance`` (спека §7–§8,
    ADR-0073): склад, где A и B — один профиль, показывает одну кучу.
    ``balance_qty`` — сумма по группе, ``items`` — фактические SKU-строки.

    ``?group_by=article`` поднимает ещё один уровень: артикул (та же группа
    эквивалентов) + качество, сумма по всем участкам, размерам и группам
    операций, а складские строки уезжают в ``rows``. Качество в ключе, чтобы
    годное и брак не складывались; размеры внутри артикула суммируются — это
    тот же счёт штук, что у «свободно на складах» (#207). Пагинация, ``total``
    и сортировка считаются по уровню, который запросили.

    Группировка, фильтрация по члену группы, сортировка и пагинация считаются
    в Python на сервере: замыкание ``Product.aliases`` живёт на чтение, и
    выразить его в SQL можно только миграцией (запрещена) или рекурсивным
    CTE на каждый запрос. Справочник групп читается один раз за запрос
    (``AliasGroupCache``), строки остатка — одним SELECT. ``total``, ``limit``
    и ``offset`` считают группы, поэтому одна куча не разъезжается по
    страницам. ``GET /balance/by-product/{id}`` остаётся SKU-уровнем.

    Нулевые строки не появляются: их не хранит проекция баланса
    (``StockProjectionManager.refresh_balance``).
    """
    sort_clauses = parse_sort(sort, default=_BALANCE_SORT_DEFAULT)
    # Незнакомое поле — 400 до похода в базу: отказ не должен зависеть от того,
    # есть ли сейчас строки остатка. У article-уровня свой набор: сортировать
    # по участку или операциям, которых в шапке нет, нельзя.
    sort_fields = ARTICLE_SORT_FIELDS if group_by == "article" else BALANCE_SORT_FIELDS
    unknown_field = next(
        (clause.field for clause in sort_clauses if clause.field not in sort_fields),
        None,
    )
    if unknown_field is not None:
        raise HTTPException(
            status_code=400, detail=f"Invalid sort field: {unknown_field}"
        )

    views, articles = await _load_balance_views(
        db,
        product_id=product_id,
        location_id=location_id,
        location_ids=location_ids,
        quality_state=quality_state,
        search=search,
        sku=sku,
        quantity=quantity,
        quality=quality,
        location=location,
        operations=operations,
        group_by=group_by,
    )
    if not views:
        return StockBalancesListResponse(
            balances=[],
            total=0,
            limit=limit,
            offset=offset,
        )

    if group_by == "article":
        ordered_articles = sort_items(
            articles,
            sort_clauses,
            _ARTICLE_GROUP_SORT_KEYS,
            nulls_last=BALANCE_SORT_NULLS_LAST_FIELDS,
            tiebreaker=_article_group_tiebreaker,
        )
        total = len(ordered_articles)
        page = ordered_articles[offset : offset + limit]
        return StockBalancesListResponse(
            balances=[_serialize_balance_article(view) for view in page],
            total=total,
            limit=limit,
            offset=offset,
        )
    ordered = sort_items(
        views,
        sort_clauses,
        _BALANCE_GROUP_SORT_KEYS,
        nulls_last=BALANCE_SORT_NULLS_LAST_FIELDS,
        tiebreaker=_balance_group_tiebreaker,
    )
    total = len(ordered)
    page = ordered[offset : offset + limit]
    return StockBalancesListResponse(
        balances=[_serialize_balance_group(view) for view in page],
        total=total,
        limit=limit,
        offset=offset,
    )


def _balance_operations_value(view: _BalanceGroupView) -> str:
    """Подпись оси операций — та же, что у ячейки и фильтра (ADR-0055).

    Оба пустых состояния печатаются своими подписями: двумя одинаковыми
    прочерками в списке выбрать нельзя.
    """
    if view.operations_key is None:
        return OPERATIONS_NOT_RECORDED_LABEL
    if not view.operations_key:
        return OPERATIONS_EMPTY_LABEL
    return view.operations_label or ", ".join(view.operations_key)


def _balance_sku_values(*, views: list[_BalanceGroupView], **_kwargs: Any) -> tuple[list[str], bool]:
    # Значение списка — отдельные SKU группы, а не подпись «A, B
    # (эквиваленты)»: фильтр ищет их по строкам кучи.
    return [sku for view in views for sku in view.group.skus if sku], False


def _balance_quantity_values(
    *,
    views: list[_BalanceGroupView],
    articles: list[_BalanceArticleView],
    group_by: Literal["row", "article"],
    **_kwargs: Any,
) -> tuple[list[str], bool]:
    totals = (
        [article.total_qty for article in articles]
        if group_by == "article"
        else [view.total_qty for view in views]
    )
    rendered = [column_values.quantity_value(total) for total in totals]
    return [value for value in rendered if value is not None], True


def _balance_operations_values(
    *, views: list[_BalanceGroupView], **_kwargs: Any
) -> tuple[list[str], bool]:
    return [_balance_operations_value(view) for view in views], False


def _balance_quality_values(
    *,
    views: list[_BalanceGroupView],
    quality_labels: dict[str, str],
    **_kwargs: Any,
) -> tuple[list[str], bool]:
    return [quality_labels.get(view.quality, view.quality) for view in views], False


def _balance_location_values(
    *, views: list[_BalanceGroupView], **_kwargs: Any
) -> tuple[list[str], bool]:
    return [
        view.representative.location_name
        or f"#{view.representative.balance.location_id}"
        for view in views
    ], False


#: Таблица «колонка остатков → правило домена» (#539). Набор колонок выводится
#: отсюда: объявить колонку и не резолвить её нельзя. Колонки без фильтра на
#: экране сюда не входят — у них попапера нет.
_BALANCE_COLUMN_VALUE_VALUES: dict[
    str, Callable[..., tuple[list[str], bool]]
] = {
    "sku": _balance_sku_values,
    "quantity": _balance_quantity_values,
    "operations": _balance_operations_values,
    "quality": _balance_quality_values,
    "location": _balance_location_values,
}

BALANCE_COLUMN_VALUE_FIELDS = frozenset(_BALANCE_COLUMN_VALUE_VALUES)

#: Параметр фильтра списка, снимаемый для своей колонки: список не должен
#: схлопываться к уже выбранному значению. У остатков имена совпадают.
_BALANCE_COLUMN_VALUE_OWN_FILTERS: dict[str, str] = {
    field: field for field in BALANCE_COLUMN_VALUE_FIELDS
}


def _balance_column_value_values(
    *,
    column: str,
    views: list[_BalanceGroupView],
    articles: list[_BalanceArticleView],
    group_by: Literal["row", "article"],
    quality_labels: dict[str, str],
) -> tuple[list[str], bool]:
    """Домен колонки остатков и признак «числовая сортировка».

    Уровень ``article`` показывает сумму артикула только в «Количестве»;
    остальные колонки шапки артикула не печатают, и их список — значения
    складских строк внутри артикула (как и в таблице).
    """
    builder = _BALANCE_COLUMN_VALUE_VALUES.get(column)
    if builder is None:
        raise ValueError(f"колонка {column!r} не отдаёт справочник значений")
    return builder(
        views=views,
        articles=articles,
        group_by=group_by,
        quality_labels=quality_labels,
    )


@router.get("/balance/column-values", response_model=ColumnValuesOut)
async def balance_column_values(
    column: str = Query(
        description="Column field: sku | quantity | operations | quality | location"
    ),
    product_id: int | None = Query(default=None),
    location_id: int | None = Query(default=None),
    location_ids: list[int] | None = Query(default=None),
    quality_state: QualityState | None = Query(default=None),
    search: str | None = Query(
        default=None,
        description="Поиск по артикулу, product_id, названию участка",
    ),
    sku: str | None = Query(default=None, description="Column filter: ILIKE on product SKU"),
    quantity: str | None = Query(
        default=None, description="Column filter: matches group/article quantity"
    ),
    quality: str | None = Query(
        default=None, description="Column filter: ILIKE on quality_state enum value"
    ),
    location: str | None = Query(
        default=None, description="Column filter: ILIKE on section name or code"
    ),
    operations: str | None = Query(
        default=None,
        description=(
            "Column filter: operation name, or the empty-state labels "
            "«не зафиксировано» / «без операций» (ADR-0055)"
        ),
    ),
    group_by: Literal["row", "article"] = Query(default="row"),
    limit: int = Query(default=1000, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_role(READER_ROLES)),
    plant_config: PlantConfig = Depends(get_plant_config),
) -> ColumnValuesOut:
    """Значения колонки попапера остатков по всей выборке (#539).

    Пагинация и сортировка списка не принимаются: они меняют страницу, а не
    домен. Фильтр самой колонки снимается, чтобы список не схлопывался к уже
    выбранному значению.
    """
    if column not in BALANCE_COLUMN_VALUE_FIELDS:
        raise HTTPException(
            status_code=400,
            detail=f"колонка {column!r} не отдаёт справочник значений",
        )
    filters = {
        "product_id": product_id,
        "location_id": location_id,
        "location_ids": location_ids,
        "quality_state": quality_state,
        "search": search,
        "sku": sku,
        "quantity": quantity,
        "quality": quality,
        "location": location,
        "operations": operations,
    }
    filters[_BALANCE_COLUMN_VALUE_OWN_FILTERS[column]] = None
    views, articles = await _load_balance_views(db, group_by=group_by, **filters)
    values, numeric = _balance_column_value_values(
        column=column,
        views=views,
        articles=articles,
        group_by=group_by,
        quality_labels=plant_config.display.labels.quality_state_labels,
    )
    return ColumnValuesOut(
        **column_values.rendered_values_payload(values, limit, numeric=numeric)
    )


# Порядок строк остатка по товару. ``key`` — порядок полного ключа
# (ADR-0055 п.11, значение по умолчанию и контракт ADR); ``operations`` —
# порядок кандидатов выдачи для взятия задания в работу.
BalanceOrder = Literal["key", "operations"]


def _balance_operations_count_expr():
    """Число пройденных операций остатка — «близость» материала к выдаче.

    ``coalesce`` обязателен: ``NULL`` оси (состояние не зафиксировано)
    не «минус бесконечность операций», а отсутствие признака, и в
    ``DESC`` без него PostgreSQL поставил бы такие строки ВПЕРЁД всех —
    на ровном месте предвыбор уехал бы на неучтённый материал.
    """
    return func.coalesce(func.jsonb_array_length(StockBalance.completed_operations), 0)


@router.get("/balance/by-product/{product_id}", response_model=list[StockBalanceOut])
async def list_balances_by_product(
    product_id: int,
    quality_state: QualityState | None = Query(default=None),
    order: BalanceOrder = Query(default="key"),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_role(READER_ROLES)),
) -> list[StockBalanceOut]:
    """Все балансы конкретного продукта по локациям.

    ``order=key`` (по умолчанию) — порядок полного ключа остатка:
    ``location_id → quality_state → completed_operations NULLS LAST → id``
    (ADR-0055 п.11). Без tie-breaker'а по пятой оси строки одного участка и
    качества, различавшиеся только операциями, приходили в порядке кучи и
    менялись между прогонами.

    ``order=operations`` — порядок КАНДИДАТОВ ВЫДАЧИ: по убыванию числа
    пройденных операций, то есть подготовительный склад выше сырьевого.
    Признак операций — пятая ось ключа остатка (ADR-0055), и «больше
    операций» значит «ближе к следующему этапу маршрута», поэтому такой
    порядок и есть порядок предвыбора источника. Уровни после него —
    те же, что у ``key``: ``location_id → quality_state → id``, порядок
    линеен и не зависит от кучи в БД. Незафиксированное состояние
    (``NULL``) операций не имеет и уходит вниз, как и пустые значения в
    этой таблице.
    """
    stmt = (
        select(StockBalance, Section.name, Product.sku)
        .outerjoin(Section, Section.id == StockBalance.location_id)
        .outerjoin(Product, Product.id == StockBalance.product_id)
        .where(StockBalance.product_id == product_id)
    )
    if quality_state is not None:
        stmt = stmt.where(StockBalance.quality_state == quality_state)
    if order == "operations":
        stmt = stmt.order_by(
            _balance_operations_count_expr().desc(),
            StockBalance.location_id.asc(),
            StockBalance.quality_state.asc(),
            StockBalance.id.asc(),
        )
    else:
        stmt = stmt.order_by(
            StockBalance.location_id.asc(),
            StockBalance.quality_state.asc(),
            StockBalance.completed_operations.asc().nulls_last(),
            StockBalance.id.asc(),
        )
    result = await db.execute(stmt)
    return await _serialize_balances_with_operations(db, list(result.all()))


# ─── Transactions ─────────────────────────────────────────────────────────────


# Единая таблица «поле ?sort= → выражение SQL» для ленты транзакций. Часть
# полей приходит из алиасов секций, поэтому таблица собирается на каждый
# запрос; набор допустимых полей выводится из неё (apply_sort отвечает 400
# на поле, которого здесь нет), а не живёт отдельно.
def _transaction_sort_columns(from_section, to_section) -> dict[str, object]:
    return {
        "created_at": StockTransaction.created_at,
        "reason": StockTransaction.reason,
        "quantity": StockTransaction.quantity,
        "from_location": from_section.name,
        "to_location": to_section.name,
        "quality_state": StockTransaction.to_quality_state,
        "comment": StockTransaction.comment,
    }


# Без параметра сортировки порядок прежний: новые транзакции сверху.
_TX_SORT_DEFAULT = SortClause("created_at", "desc")

# NULLS LAST здесь намеренно не задан: так было и раньше, а пустой комментарий
# или участок не должны менять привычный порядок ленты без запроса сортировки.


def _serialize_transaction(
    tx: StockTransaction,
    *,
    from_location_name: str | None = None,
    to_location_name: str | None = None,
) -> StockTransactionOut:
    """ORM → API: Decimal и datetime в строки для стабильной JSON-сериализации."""
    return StockTransactionOut(
        id=tx.id,
        product_id=tx.product_id,
        from_location_id=tx.from_location_id,
        from_location_name=from_location_name,
        to_location_id=tx.to_location_id,
        to_location_name=to_location_name,
        quantity=str(tx.quantity),
        dimensions=tx.dimensions,
        dimensions_label=format_dimensions(tx.dimensions),
        reason=tx.reason,
        from_quality_state=tx.from_quality_state,
        to_quality_state=tx.to_quality_state,
        task_id=tx.task_id,
        transfer_id=tx.transfer_id,
        section_plan_line_id=tx.section_plan_line_id,
        reverses_id=tx.reverses_id,
        source_ref=tx.source_ref,
        idempotency_key=tx.idempotency_key,
        comment=tx.comment,
        created_by=tx.created_by,
        executor_user_id=tx.executor_user_id,
        created_by_user_name=tx.created_by_user_name,
        executor_user_name=tx.executor_user_name,
        performed_at=tx.performed_at.isoformat() if tx.performed_at else None,
        accounted_at=tx.accounted_at.isoformat() if tx.accounted_at else None,
        is_post_factum=tx.is_post_factum,
        created_at=tx.created_at.isoformat() if tx.created_at else None,
    )


def _apply_transaction_filters(
    stmt,
    *,
    from_section,
    to_section,
    product_id: int | None,
    transfer_id: int | None,
    task_id: int | None,
    reason: str | None,
    from_location: str | None,
    to_location: str | None,
    quality_state: QualityState | None,
    comment: str | None,
    location_id: int | None,
    compensating: bool | None,
    search: str | None,
    date_from: date | None,
    date_to: date | None,
):
    """Фильтры ленты движений — общие для списка и справочника значений (#539).

    Справочник обязан считать домен по той же выборке, что и лента: иначе
    выбранное значение не сузит список. Поэтому фильтры вынесены сюда, а не
    перечислены в ручке ещё раз.
    """
    if product_id is not None:
        stmt = stmt.where(StockTransaction.product_id == product_id)
    if transfer_id is not None:
        stmt = stmt.where(StockTransaction.transfer_id == transfer_id)
    if task_id is not None:
        stmt = stmt.where(StockTransaction.task_id == task_id)
    if reason is not None:
        reason_like = f"%{reason}%"
        stmt = stmt.where(cast(StockTransaction.reason, String).ilike(reason_like))
    if from_location is not None:
        from_location_like = f"%{from_location}%"
        stmt = stmt.where(
            or_(
                from_section.name.ilike(from_location_like),
                from_section.code.ilike(from_location_like),
            )
        )
    if to_location is not None:
        to_location_like = f"%{to_location}%"
        stmt = stmt.where(
            or_(
                to_section.name.ilike(to_location_like),
                to_section.code.ilike(to_location_like),
            )
        )
    if quality_state is not None:
        stmt = stmt.where(
            (StockTransaction.from_quality_state == quality_state)
            | (StockTransaction.to_quality_state == quality_state)
        )
    if comment is not None:
        stmt = stmt.where(StockTransaction.comment.ilike(f"%{comment}%"))
    if location_id is not None:
        stmt = stmt.where(
            (StockTransaction.from_location_id == location_id)
            | (StockTransaction.to_location_id == location_id)
        )
    if compensating is True:
        stmt = stmt.where(StockTransaction.reverses_id.is_not(None))
    elif compensating is False:
        stmt = stmt.where(StockTransaction.reverses_id.is_(None))
    if date_from is not None:
        stmt = stmt.where(
            StockTransaction.created_at >= datetime.combine(date_from, time.min),
        )
    if date_to is not None:
        stmt = stmt.where(
            StockTransaction.created_at <= datetime.combine(date_to, time.max),
        )
    if search:
        search_like = f"%{search}%"
        stmt = stmt.where(
            or_(
                StockTransaction.comment.ilike(search_like),
                StockTransaction.source_ref.ilike(search_like),
                cast(StockTransaction.reason, String).ilike(search_like),
                from_section.name.ilike(search_like),
                to_section.name.ilike(search_like),
            )
        )
    return stmt


@router.get("/transactions", response_model=StockTransactionsListResponse)
async def list_transactions(
    product_id: int | None = Query(default=None),
    transfer_id: int | None = Query(default=None),
    task_id: int | None = Query(default=None),
    reason: str | None = Query(
        default=None,
        description="Column filter: ILIKE on reason enum value or label",
    ),
    from_location: str | None = Query(
        default=None,
        description="Column filter: ILIKE on from section name or code",
    ),
    to_location: str | None = Query(
        default=None,
        description="Column filter: ILIKE on to section name or code",
    ),
    quality_state: QualityState | None = Query(
        default=None,
        description="Column filter: exact match on from/to quality state",
    ),
    comment: str | None = Query(
        default=None,
        description="Column filter: ILIKE on comment",
    ),
    location_id: int | None = Query(
        default=None,
        description="Фильтр по участию локации (from или to)",
    ),
    compensating: bool | None = Query(
        default=None,
        description="True — только компенсации; False — только оригиналы",
    ),
    search: str | None = Query(
        default=None,
        description="Поиск по комментарию, причине, локациям, source_ref",
    ),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    sort: str = Query(
        default="created_at:desc",
        description="Сортировка через запятую: field:asc|desc, например quantity:desc,created_at:desc",
    ),
    limit: int = page_limit(),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_role(READER_ROLES)),
) -> StockTransactionsListResponse:
    """Лента StockTransaction (append-only аудит).

    Поддерживает комбинируемые фильтры и пагинацию. По умолчанию
    последние 50 записей в порядке убывания ``id`` (т.е. новые сверху).
    """
    from_section = aliased(Section)
    to_section = aliased(Section)
    stmt = (
        select(StockTransaction, from_section.name, to_section.name)
        .outerjoin(from_section, from_section.id == StockTransaction.from_location_id)
        .outerjoin(to_section, to_section.id == StockTransaction.to_location_id)
    )
    stmt = _apply_transaction_filters(
        stmt,
        from_section=from_section,
        to_section=to_section,
        product_id=product_id,
        transfer_id=transfer_id,
        task_id=task_id,
        reason=reason,
        from_location=from_location,
        to_location=to_location,
        quality_state=quality_state,
        comment=comment,
        location_id=location_id,
        compensating=compensating,
        search=search,
        date_from=date_from,
        date_to=date_to,
    )

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar() or 0

    # Сортировка разбирается до выборки: неизвестное поле — 400, а не пустая
    # лента. Приоритеты слева направо, в конце tiebreaker по PK.
    sort_clauses = parse_sort(sort, default=_TX_SORT_DEFAULT)
    stmt = apply_sort(
        stmt,
        sort_clauses,
        _transaction_sort_columns(from_section, to_section),
        tiebreaker=StockTransaction.id,
    )

    stmt = stmt.limit(limit).offset(offset)
    result = await db.execute(stmt)
    transactions = [
        _serialize_transaction(
            tx,
            from_location_name=from_name,
            to_location_name=to_name,
        )
        for tx, from_name, to_name in result.all()
    ]
    return StockTransactionsListResponse(
        transactions=transactions,
        total=total,
        limit=limit,
        offset=offset,
    )


#: Подпись проводок импорта остатков в колонке «Причина» — та же строчка, что
#: в `formatStockReasonLabel` на фронте. `source_ref` проводки импорта несёт
#: префикс (`import_service.apply_remainders_import`), а причина — обычный
#: `manual_in`: без этой ветки список печатал бы «Ручной приход».
IMPORT_REMAINDERS_SOURCE_REF_PREFIX = "import_remainders:"
IMPORT_REMAINDERS_REASON_LABEL = "Импорт остатков"


def _transaction_reason_value_expr(labels: dict[str, str]):
    """Причина движения подписью канона; импорт остатков — отдельной подписью."""
    cases = [
        (StockTransaction.reason == reason, label)
        for reason in Reason
        if (label := labels.get(reason.value) or labels.get(reason.name))
    ]
    return case(
        (
            StockTransaction.source_ref.startswith(IMPORT_REMAINDERS_SOURCE_REF_PREFIX),
            IMPORT_REMAINDERS_REASON_LABEL,
        ),
        else_=case(*cases, else_=cast(StockTransaction.reason, String)),
    )


def _transaction_quality_label_expr(column, labels: dict[str, str]):
    cases = [
        (column == state, label)
        for state in QualityState
        if (label := labels.get(state.value) or labels.get(state.name))
    ]
    return case(*cases, else_=cast(column, String))


def _transaction_quality_value_expr(labels: dict[str, str]):
    """Качество печатается переходом, когда состояние изменилось (как ячейка)."""
    from_label = _transaction_quality_label_expr(
        StockTransaction.from_quality_state, labels
    )
    to_label = _transaction_quality_label_expr(
        StockTransaction.to_quality_state, labels
    )
    return case(
        (
            StockTransaction.from_quality_state
            == StockTransaction.to_quality_state,
            from_label,
        ),
        else_=func.concat(from_label, " → ", to_label),
    )


def _transaction_location_value_expr(section, location_column):
    """Участок подписью; отсутствие — прочерком, безымянный — «#id»."""
    missing_name = or_(section.name.is_(None), section.name == "")
    return case(
        (location_column.is_(None), "—"),
        (missing_name, func.concat("#", cast(location_column, String))),
        else_=section.name,
    )


def _transaction_reason_column_value(*, reason_labels: dict[str, str], **_kwargs: Any):
    return _transaction_reason_value_expr(reason_labels)


def _transaction_from_location_column_value(*, from_section, **_kwargs: Any):
    return _transaction_location_value_expr(
        from_section, StockTransaction.from_location_id
    )


def _transaction_to_location_column_value(*, to_section, **_kwargs: Any):
    return _transaction_location_value_expr(
        to_section, StockTransaction.to_location_id
    )


def _transaction_quality_state_column_value(
    *, quality_labels: dict[str, str], **_kwargs: Any
):
    return _transaction_quality_value_expr(quality_labels)


def _transaction_comment_column_value(**_kwargs: Any):
    return func.coalesce(StockTransaction.comment, "—")


#: Таблица «колонка ленты → выражение SQL» (#539). Набор колонок выводится
#: отсюда; колонки без фильтра («Дата», «Кол-во») в неё не входят — у них
#: попапера нет.
_TRANSACTION_COLUMN_VALUE_EXPRESSIONS: dict[str, Callable[..., Any]] = {
    "reason": _transaction_reason_column_value,
    "from_location": _transaction_from_location_column_value,
    "to_location": _transaction_to_location_column_value,
    "quality_state": _transaction_quality_state_column_value,
    "comment": _transaction_comment_column_value,
}

TRANSACTION_COLUMN_VALUE_FIELDS = frozenset(_TRANSACTION_COLUMN_VALUE_EXPRESSIONS)

#: Параметр фильтра ленты, снимаемый для своей колонки.
_TRANSACTION_COLUMN_VALUE_OWN_FILTERS: dict[str, str] = {
    field: field for field in TRANSACTION_COLUMN_VALUE_FIELDS
}


def _transaction_column_value_expr(
    column: str,
    *,
    from_section,
    to_section,
    quality_labels: dict[str, str],
    reason_labels: dict[str, str],
):
    builder = _TRANSACTION_COLUMN_VALUE_EXPRESSIONS.get(column)
    if builder is None:
        raise ValueError(f"колонка {column!r} не отдаёт справочник значений")
    return builder(
        from_section=from_section,
        to_section=to_section,
        quality_labels=quality_labels,
        reason_labels=reason_labels,
    )


@router.get("/transactions/column-values", response_model=ColumnValuesOut)
async def transaction_column_values(
    column: str = Query(
        description=(
            "Column field: reason | from_location | to_location | "
            "quality_state | comment"
        )
    ),
    product_id: int | None = Query(default=None),
    transfer_id: int | None = Query(default=None),
    task_id: int | None = Query(default=None),
    reason: str | None = Query(
        default=None,
        description="Column filter: ILIKE on reason enum value or label",
    ),
    from_location: str | None = Query(
        default=None,
        description="Column filter: ILIKE on from section name or code",
    ),
    to_location: str | None = Query(
        default=None,
        description="Column filter: ILIKE on to section name or code",
    ),
    quality_state: QualityState | None = Query(
        default=None,
        description="Column filter: exact match on from/to quality state",
    ),
    comment: str | None = Query(
        default=None, description="Column filter: ILIKE on comment"
    ),
    location_id: int | None = Query(
        default=None, description="Фильтр по участию локации (from или to)"
    ),
    compensating: bool | None = Query(
        default=None,
        description="True — только компенсации; False — только оригиналы",
    ),
    search: str | None = Query(
        default=None,
        description="Поиск по комментарию, причине, локациям, source_ref",
    ),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    limit: int = Query(default=1000, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_role(READER_ROLES)),
    plant_config: PlantConfig = Depends(get_plant_config),
) -> ColumnValuesOut:
    """Значения колонки попапера ленты по всей выборке (#539).

    Пагинация и сортировка ленты не принимаются: они меняют страницу, а не
    домен. Фильтр самой колонки снимается, чтобы список не схлопывался к уже
    выбранному значению.
    """
    if column not in TRANSACTION_COLUMN_VALUE_FIELDS:
        raise HTTPException(
            status_code=400,
            detail=f"колонка {column!r} не отдаёт справочник значений",
        )
    filters = {
        "product_id": product_id,
        "transfer_id": transfer_id,
        "task_id": task_id,
        "reason": reason,
        "from_location": from_location,
        "to_location": to_location,
        "quality_state": quality_state,
        "comment": comment,
        "location_id": location_id,
        "compensating": compensating,
        "search": search,
        "date_from": date_from,
        "date_to": date_to,
    }
    filters[_TRANSACTION_COLUMN_VALUE_OWN_FILTERS[column]] = None

    from_section = aliased(Section)
    to_section = aliased(Section)
    stmt = (
        select(StockTransaction, from_section.name, to_section.name)
        .outerjoin(from_section, from_section.id == StockTransaction.from_location_id)
        .outerjoin(to_section, to_section.id == StockTransaction.to_location_id)
    )
    stmt = _apply_transaction_filters(
        stmt,
        from_section=from_section,
        to_section=to_section,
        **filters,
    )
    labels = plant_config.display.labels
    return await column_values.get_column_values(
        db,
        stmt=stmt,
        value_expr=_transaction_column_value_expr(
            column,
            from_section=from_section,
            to_section=to_section,
            quality_labels=labels.quality_state_labels,
            reason_labels=labels.stock_reason_labels,
        ),
        limit=limit,
    )


# ─── Adjustment (write) ───────────────────────────────────────────────────────


_ADJUSTMENT_REASONS = {
    Reason.ADJUSTMENT_IN,
    Reason.ADJUSTMENT_OUT,
    Reason.MANUAL_IN,
    Reason.MANUAL_OUT,
}


@router.post("/adjustment", response_model=StockAdjustmentOut, status_code=201)
async def create_adjustment(
    payload: StockAdjustmentIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(list(WRITER_ROLES))),
) -> StockAdjustmentOut:
    """Ручная корректировка остатков (write API).

    Создаёт ``StockTransaction`` через ``StockCommandService.record()``
    с автоматическим определением ``from_/to_location_id`` по направлению
    ``reason``.

    Признак операций (ADR-0055 п.12) приходит из payload: для расхода он
    указывает, из какой группы списывать (без него ищется NULL-группа), для
    прихода — куда класть. Некорректный код или форма отклоняются тем же
    путём валидации, что и у плановых проводок (422).
    """
    if payload.reason not in _ADJUSTMENT_REASONS:
        raise HTTPException(
            status_code=422,
            detail=f"reason должен быть одним из {[r.value for r in _ADJUSTMENT_REASONS]}, получено {payload.reason.value}",
        )
    # Журнал действий (#116): ручная корректировка = Action без ref_id.
    action = await action_journal_service.log(
        db,
        action_type="manual_adjustment",
        ref_id=None,
        actor=user.full_name or user.username,
    )

    if payload.reason in (Reason.ADJUSTMENT_IN, Reason.MANUAL_IN):
        from_location_id = None
        to_location_id = payload.location_id
    else:
        from_location_id = payload.location_id
        to_location_id = None

    cmd = StockCommand(
        product_id=payload.product_id,
        quantity=payload.quantity,
        reason=payload.reason,
        from_location_id=from_location_id,
        to_location_id=to_location_id,
        dimensions=payload.dimensions,
        quality_state=payload.quality_state,
        completed_operations=payload.completed_operations,
        comment=payload.comment,
        created_by=user.id,
        created_by_user_name=user.full_name or user.username,
        action_id=action.id,
    )
    service = StockCommandService()
    try:
        tx = await service.record(db, cmd)
    except StockValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await db.commit()

    return StockAdjustmentOut(
        id=tx.id,
        reason=tx.reason,
        quantity=str(tx.quantity),
        created_at=tx.created_at.isoformat() if tx.created_at else None,
    )


# ─── Remainders Import ─────────────────────────────────────────────────────────


def _location_or_404(location_id: int, db: AsyncSession) -> None:
    """Check location exists, used as a dependency."""
    # This is a placeholder — actual validation is done inline in each endpoint.


@router.get("/import/remainders/template")
async def download_remainders_template(
    location_id: int = Query(...),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> StreamingResponse:
    """Скачать Excel-шаблон для импорта остатков на указанную локацию."""
    try:
        template_bytes = await generate_remainders_template_for_location(
            db, location_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    filename = f"import_remainders_template_{location_id}.xlsx"
    # Encode filename for Content-Disposition (RFC 5987)
    encoded_name = filename.encode("utf-8")
    return StreamingResponse(
        BytesIO(template_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name.decode('latin-1')}",
        },
    )


@router.get(
    "/import/remainders/operations",
    dependencies=[Depends(require_role(list(READER_ROLES)))],
)
async def get_remainder_import_operations(
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Справочник значимых производственных операций для UI импорта остатков.

    Возвращает список в формате ``RouteStepsDisplay``:
    ``[{sequence, section_code, section_name, section_icon, section_icon_color,
    operation_code, operation_name, op_icon, op_icon_color, is_significant}]``.
    """
    return await resolve_operations_dictionary(db)


def _parse_remainder_override_json(
    raw: str | None,
    *,
    field_name: str,
    value_parser,
) -> dict[int, object] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
        return {int(k): value_parser(v) for k, v in parsed.items()}
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Некорректный JSON в {field_name}: {exc}",
        ) from exc


async def _load_section_names(
    db: AsyncSession,
    section_ids: set[int],
) -> dict[int, str]:
    if not section_ids:
        return {}
    result = await db.execute(
        select(Section.id, Section.name).where(Section.id.in_(section_ids))
    )
    return {row.id: row.name for row in result.all()}


@router.post(
    "/import/remainders/sheets",
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def list_remainder_sheets(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Тип каждого листа файла остатков и участок ОСВ-листов (#458, спека §5.1).

    ``kind``: ``1c_osv`` (выгрузка 1С), ``manual_template`` (ручной шаблон
    ``Артикул | Кол-во``) или ``unknown``. Строки не разбираются — только
    шапка листа, чтобы вкладки диалога показали тип и склад.
    """
    from python_calamine import CalamineError

    try:
        content = await file.read()
        sheets = await describe_remainder_sheets(db, content)
    except CalamineError as exc:
        raise HTTPException(
            status_code=422, detail=f"Некорректный Excel-файл: {exc}"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "sheets": [
            {
                "index": sheet.index,
                "name": sheet.name,
                "kind": sheet.kind,
                "detected_section_id": sheet.detected_section_id,
                "detected_section_name": sheet.detected_section_name,
            }
            for sheet in sheets
        ]
    }


# ── Предпросмотр остатков: контракт ответа ───────────────────────────────────
# Модели ответа, а не «сырой dict»: форма проверяется на сервере, а не на
# клиенте. До этого `completed_stages` уходил `null`, хотя фронт объявлял
# массив, и падал весь раздел. Заодно схема попадает в OpenAPI, и добавленное
# поле нельзя молча не заметить на клиенте.


class RemainderPreviewItemOut(BaseModel):
    """Строка предпросмотра остатков (обе ветки: ОСВ и ручной шаблон)."""

    source_row_number: int
    sku: str
    product_id: int | None = None
    product_name: str | None = None
    quantity: float | None = None
    source_code: str | None = None
    source_name: str | None = None
    source_unit: str | None = None
    source_quantity_m: float | None = None
    comment: str | None = None
    status: Literal["valid", "invalid", "skipped"]
    errors: list[str] = Field(default_factory=list)
    matched_sku: str | None = None
    warnings: list[str] = Field(default_factory=list)
    raw_values: list[str] = Field(default_factory=list)
    completed_operations_raw: str | None = None
    completed_stages: list[StockBalanceCompletedStageOut] = Field(default_factory=list)
    target_section_name: str | None = None
    target_section_id: int | None = None
    quality_state_raw: str | None = None
    quality_state: QualityState
    length_raw: str | None = None
    dimensions: dict[str, Any] | None = None
    dimensions_label: str
    # ОСВ 1С (#495): позиция строки — целые штуки (`part=0`) или короткий
    # остаток метров (`part=1`, `residue=True`). Ключ позиции —
    # `(source_row_number, part)`.
    part: int = 0
    residue: bool = False
    skip_reason: str | None = None
    skip_reason_label: str | None = None
    skip_note: str | None = None


class RemainderPreviewSummaryOut(BaseModel):
    total: int
    valid: int
    skipped: int
    invalid: int
    quantity_total: float


class RemainderSectionMetaOut(BaseModel):
    source_row_number: int
    status: Literal["valid", "invalid", "skipped"]
    target_section_id: int | None = None
    target_section_name: str | None = None


class RemainderPreviewOut(BaseModel):
    """Ответ ``POST /stock/import/remainders/preview``."""

    sheet_name: str
    source_kind: SourceKind
    # Токен источника: следующие запросы предпросмотра идут без файла (#472).
    source_token: str
    detected_section_id: int | None = None
    detected_section_name: str | None = None
    total_rows: int
    summary: RemainderPreviewSummaryOut
    section_meta: list[RemainderSectionMetaOut]
    items: list[RemainderPreviewItemOut]
    items_total: int
    limit: int
    offset: int


class RemainderImportOut(BaseModel):
    """Ответ ``POST /stock/import/remainders``."""

    success: bool
    imported_count: int
    errors: list[str] = Field(default_factory=list)
    transaction_ids: list[int] = Field(default_factory=list)
    action_id: int | None = None
    batch_id: int | None = None


@router.post(
    "/import/remainders/preview",
    response_model=RemainderPreviewOut,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def preview_remainders_excel(
    location_id: int | None = Form(None),
    quality_state: QualityState = Form(QualityState.GOOD),
    target_section_overrides: str | None = Form(None),
    quality_state_overrides: str | None = Form(None),
    sheet_index: int = Form(0),
    row_selection: str | None = Form(None),
    template_id: int | None = Form(None),
    search: str | None = Form(None),
    filter_status: str = Form("all"),
    sort: str = Form("row:asc"),
    limit: int = Form(50),
    offset: int = Form(0),
    row: str | None = Form(None),
    sku: str | None = Form(None),
    quantity: str | None = Form(None),
    length: str | None = Form(None),
    operations: str | None = Form(None),
    quality: str | None = Form(None),
    section: str | None = Form(None),
    errors: str | None = Form(None),
    source_token: str | None = Form(None),
    file: UploadFile | None = File(None),
    clipboard_text: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Парсит Excel или буфер обмена и возвращает preview с валидацией, БЕЗ записи в БД.

    * ``location_id`` опционален; если передан — проверяется на существование.
    * ``quality_state`` — значение по умолчанию для строк без колонки «Статус качества».
    * ``target_section_overrides`` — опциональный JSON ``{"row_num": sec_id, ...}``
      для UI-оверрайда участка.
    * ``clipboard_text`` — TSV из буфера (копия из Excel), альтернатива ``file``.
    * ``source_token`` — токен уже загруженного источника: файл/буфер повторно
      не отправляются, сервер разбирает лист один раз (#472). Неизвестный или
      протухший токен — 410, клиент перезагружает файл.
    * ``limit`` / ``offset`` / ``items_total`` — серверная пагинация по ``items``.
    * ``search`` — поиск по SKU, product_name, коду 1С, номеру строки.
    * ``filter_status`` — ``all``, ``invalid`` или ``skipped``.
    * ``sort`` — сортировка страницы preview, ``field:order`` через запятую.
    * ``row``, ``sku``, ``quantity``, ``length``, ``operations``, ``quality``,
      ``section``, ``errors`` — column filters (partial match).

    Режим («1С ОСВ» или ручной шаблон) определяется по заголовкам листа.
    Для ОСВ ответ дополняется ``source_kind``, ``detected_section_id`` и
    ``detected_section_name``, а элементы — ``source_code``, ``source_name``,
    ``source_unit``, ``source_quantity_m`` (метры). ``source_code`` участвует
    в ``search``, но не в колоночных фильтрах (спека §5.2).

    Строки, разобранные реестром исключений (#464), приходят со статусом
    ``skipped`` и полями ``skip_reason``/``skip_reason_label``/``skip_note``;
    они не входят в ``summary.invalid`` и считаются отдельным
    ``summary.skipped``.
    """
    if location_id is not None:
        location = await db.get(Section, location_id)
        if location is None:
            raise HTTPException(
                status_code=404, detail=f"Участок с id={location_id} не найден"
            )

    if filter_status not in {"all", "invalid", "skipped"}:
        raise HTTPException(
            status_code=422,
            detail="filter_status должен быть 'all', 'invalid' или 'skipped'",
        )

    parsed_target_overrides = _parse_remainder_override_json(
        target_section_overrides,
        field_name="target_section_overrides",
        value_parser=int,
    )
    parsed_quality_overrides = _parse_remainder_override_json(
        quality_state_overrides,
        field_name="quality_state_overrides",
        value_parser=lambda value: QualityState(str(value).lower()),
    )

    (
        content,
        source_kind,
        preview_source_token,
    ) = await _resolve_remainder_preview_source(
        file=file,
        clipboard_text=clipboard_text,
        source_token=source_token,
    )

    parsed = await _load_remainder_preview_parsed(
        db,
        content=content,
        source_kind=source_kind,
        source_token=preview_source_token,
        sheet_index=sheet_index,
        row_selection=row_selection,
        template_id=template_id,
        column_mapping=await _load_template_column_mapping(db, template_id),
    )
    sheet_name = parsed.sheet_name
    total_rows = parsed.total_rows
    items = parsed.items

    # Recalculate summary after product enrichment
    valid_count = sum(1 for it in items if it.status == "valid")
    invalid_count = sum(1 for it in items if it.status == "invalid")
    skipped_count = sum(1 for it in items if it.status == "skipped")
    quantity_total = sum((it.quantity or 0) for it in items if it.status == "valid")

    section_ids: set[int] = set()
    if parsed_target_overrides:
        section_ids.update(parsed_target_overrides.values())
    for item in items:
        if item.target_section_id is not None:
            section_ids.add(item.target_section_id)
    section_names = await _load_section_names(db, section_ids)

    preview_page = query_remainder_preview_items(
        items,
        search=search,
        filter_status=filter_status,
        sort=sort,
        limit=limit,
        offset=offset,
        default_quality_state=quality_state,
        target_section_overrides=parsed_target_overrides,
        quality_state_overrides=parsed_quality_overrides,
        section_names=section_names,
        row=row,
        sku=sku,
        quantity=quantity,
        length=length,
        operations=operations,
        quality=quality,
        section=section,
        errors=errors,
    )

    return {
        "sheet_name": sheet_name,
        "source_kind": parsed.source_kind,
        "source_token": preview_source_token,
        "detected_section_id": parsed.detected_section_id,
        "detected_section_name": parsed.detected_section_name,
        "total_rows": total_rows,
        "summary": {
            "total": len(items),
            "valid": valid_count,
            "skipped": skipped_count,
            "invalid": invalid_count,
            "quantity_total": round(quantity_total, 3),
        },
        "section_meta": [
            {
                "source_row_number": meta.source_row_number,
                "status": meta.status,
                "target_section_id": meta.target_section_id,
                "target_section_name": meta.target_section_name,
            }
            for meta in preview_page.section_meta
        ],
        "items": [item.__dict__ for item in preview_page.items],
        "items_total": preview_page.items_total,
        "limit": max(1, min(limit, PREVIEW_ITEMS_MAX_LIMIT)),
        "offset": max(0, offset),
    }


@router.post(
    "/import/remainders",
    response_model=RemainderImportOut,
    dependencies=[Depends(require_role(list(WRITER_ROLES)))],
)
async def import_remainders_excel(
    location_id: int = Form(...),
    quality_state: QualityState = Form(QualityState.GOOD),
    target_section_overrides: str | None = Form(None),
    quality_state_overrides: str | None = Form(None),
    sheet_index: int = Form(0),
    row_selection: str | None = Form(None),
    template_id: int | None = Form(None),
    skip_invalid: bool = Form(True),
    clear_existing: bool = Form(False),
    file: UploadFile | None = File(None),
    clipboard_text: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Применить импорт остатков: создать ``MANUAL_IN`` транзакции.

    Параметры:
    * ``location_id`` — участок (склад).
    * ``quality_state`` — статус качества по умолчанию для пустых ячеек.
    * ``quality_state_overrides`` — опциональный JSON ``{"row_num": "scrap", ...}``.
    * ``target_section_overrides`` — опциональный JSON ``{"row_num": sec_id, ...}``
      для построчного оверрайда участка.
    * ``file`` — .xlsx файл с колонками SKU | Количество | Комментарий.
    * ``clipboard_text`` — TSV из буфера, альтернатива ``file``.
    * ``sheet_index`` — индекс листа (0=первый).
    * ``row_selection`` — опциональный фильтр строк, ``"2-10,12"``.
    * ``skip_invalid`` — пропускать строки с ошибками (True) или
      откатывать весь импорт (False).
    * ``clear_existing`` — обнулить текущие остатки по
      ``(location_id, quality_state)`` перед импортом.
    """
    # Parse target_section_overrides JSON (if provided)
    parsed_overrides: dict[int, int] | None = None
    if target_section_overrides is not None:
        try:
            raw = json.loads(target_section_overrides)
            parsed_overrides = {int(k): int(v) for k, v in raw.items()}
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Некорректный JSON в target_section_overrides: {exc}",
            )

    parsed_quality_overrides: dict[int, QualityState] | None = None
    if quality_state_overrides is not None:
        try:
            raw_quality = json.loads(quality_state_overrides)
            parsed_quality_overrides = {
                int(k): QualityState(str(v).lower()) for k, v in raw_quality.items()
            }
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Некорректный JSON в quality_state_overrides: {exc}",
            )

    # clear_existing + target_section_overrides is forbidden
    if clear_existing and target_section_overrides is not None:
        raise HTTPException(
            status_code=422,
            detail="clear_existing не поддерживается при построчном указании участков",
        )

    # Validate location
    location = await db.get(Section, location_id)
    if location is None:
        raise HTTPException(
            status_code=404, detail=f"Участок с id={location_id} не найден"
        )

    parsed = await _parse_remainder_import_source(
        db,
        file=file,
        clipboard_text=clipboard_text,
        sheet_index=sheet_index,
        row_selection=row_selection,
        column_mapping=await _load_template_column_mapping(db, template_id),
    )
    sheet_name = parsed.sheet_name
    items = parsed.items

    # Исходник сохраняем ради кнопки «Скачать» и сверки «вот ты залил не то»
    # (ADR-0052 п.9). Тот же content-addressed путь, что у импорта плана: файл
    # один на sha256 и может быть источником нескольких батчей. Из буфера
    # файла нет — тогда `file_id` остаётся NULL, и UI это показывает.
    import_file_id: int | None = None
    if file is not None and file.filename:
        # Парсер уже прочитал файл до конца, поэтому возвращаем позицию:
        # повторный read() без seek() дал бы пустой поток, и в хранилище лёг бы
        # файл нулевой длины с sha256 пустого содержимого.
        await file.seek(0)
        content = await file.read()
        extension = Path(file.filename).suffix or ".xlsx"
        stored = await _get_or_create_import_file(
            db,
            filename=file.filename,
            content=content,
            content_type=file.content_type,
            extension=extension,
            detected_format="xlsx",
            file_hash=hashlib.sha256(content).hexdigest(),
        )
        import_file_id = stored.id

    # Resolve completed stages and target sections before import
    ops_dict = await resolve_operations_dictionary(db)
    for item in items:
        if item.completed_operations_raw and not item.completed_stages:
            item.completed_stages = await resolve_completed_stages(
                db,
                item.completed_operations_raw,
                ops_dict,
                item.errors,
            )
        if item.target_section_name:
            sec_id, _ = await resolve_target_section(
                db,
                item.target_section_name,
                item.errors,
            )
            item.target_section_id = sec_id

    # If nothing to import
    if not items:
        return {
            "success": True,
            "imported_count": 0,
            "errors": [],
            "transaction_ids": [],
        }

    result: ImportResult = await apply_remainders_import(
        db=db,
        location_id=location_id,
        items=items,
        quality_state=quality_state,
        user=user,
        clear_existing=clear_existing,
        skip_invalid=skip_invalid,
        target_section_overrides=parsed_overrides,
        quality_state_overrides=parsed_quality_overrides,
        file_id=import_file_id,
        sheet_name=sheet_name,
    )

    return {
        "success": result.success,
        "imported_count": result.imported_count,
        "errors": result.errors,
        "transaction_ids": result.transaction_ids,
        "action_id": result.action_id,
        "batch_id": result.batch_id,
    }
