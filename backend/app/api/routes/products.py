import asyncio
import base64
import logging
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Float, Integer, case, cast, delete, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.types import String

from app.api.deps import REFERENCES_READER_ROLES, REFERENCES_WRITER_ROLES, require_role
from app.core.config import settings
from app.core.database import get_db
from app.core.sorting import SortClause, apply_sort, parse_sort
from app.models.defect import Defect
from app.models.dimension import ProductDimension
from app.models.internal_plan import SectionPlanLine
from app.models.product import (
    DEFAULT_HANGER_KEY,
    DimensionState,
    ProcessingFlag,
    Product,
    ProductComposition,
    ProductLength,
    ProductPair,
    ProductProcessingFlag,
    ProductSourceName,
    ProductType,
    _length_key,
)
from app.models.production_plan import PlanPosition
from app.models.rework_task import ReworkTask
from app.models.route import (
    ProductionRoute,
    RouteRuleProfile,
    RouteStage,
    SectionOperation,
)
from app.models.section import Section
from app.models.transfer import Transfer
from app.models.user import User
from app.models.work_task import WorkTask
from app.services.action_journal_service import action_journal_service
from app.services.dimension_state import migrate_dimensions_for_state
from app.services.hanger_quantity_calc import (
    DEFAULT_HANGER_SETTINGS,
    HangerConfigError,
    compute_hanger_quantity,
    compute_sheet_hanger_quantity,
)
from app.services.import_normalization import normalize_sku, sku_loose, sku_loose_sql
from app.services.position_route_snapshot import refresh_product_route_snapshots
from app.services.product_photo_version import (
    PhotoVersions,
    photo_file_versions,
    photo_versions_for,
)
from app.services.route_selection import select_route_for_payload
from app.services.source_names import (
    SourceNameConflictError,
    ensure_source_name,
    suggest_products,
)

router = APIRouter(prefix="/products", tags=["products"])

logger = logging.getLogger(__name__)


class ProcessingFlagOut(BaseModel):
    code: str
    name: str
    section_scope: str | None


class ProcessingFlagInfo(BaseModel):
    code: str
    name: str
    section_scope: str | None


class HangerQuantityValue(BaseModel):
    """Значение «кол-во на подвес» для одной длины (#60): авто и ручное раздельно."""

    auto: int | None = None
    manual: int | None = Field(default=None, gt=0, description="Ручное значение «кол-во на подвес» (>0)")


class ProductLengthIn(BaseModel):
    length_mm: float = Field(gt=0, allow_inf_nan=False)
    raw_length_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    is_primary: bool = False


class ProductLengthOut(BaseModel):
    length_mm: float
    raw_length_mm: float | None
    is_primary: bool


class PackSpec(BaseModel):
    """Состав комплекта стороннего заказа: например, 4 комплекта по 2 предмета.

    Ключи фиксированы: опечатка в ``attributes.pack`` не должна тихо менять
    смысл нормы. Значения — положительные штуки.
    """

    sets_per_hanger: int = Field(gt=0, description="Комплектов на подвес")
    pieces_per_set: int = Field(gt=0, description="Предметов в комплекте")
    model_config = ConfigDict(extra="forbid")


class ProductIn(BaseModel):
    sku: str
    code: str | None = None
    name: str
    type: ProductType
    unit: str = "pcs"
    is_active: bool = True
    notes: str | None = None
    profile_type: str | None = None
    alloy: str | None = None
    color: str | None = None
    anod_type: str | None = None
    weight_per_meter: float | None = None
    perimeter_mm: float | None = Field(default=None, gt=0, description="Периметр сечения, мм (>0)")
    mount_width_mm: float | None = Field(default=None, gt=0, description="Габарит профиля, мм (>0)")
    quantity_per_hanger: dict[str, HangerQuantityValue] | None = None
    hanger_mode: Literal["auto", "manual"] | None = None
    cross_section: str | None = None
    photo_thumb: str | None = None
    photo_full: str | None = None
    drawing_full: str | None = None
    visual_origin: Literal["own", "alias"] | None = None
    source: str | None = None
    is_catalog_item: bool = False
    skip_shot_blast: bool = False
    dimension_state: DimensionState = DimensionState.length
    # Сторонний заказ (T-380, спека 0003): attributes.third_party/customer/pack.
    third_party: bool = False
    customer: str | None = None
    pack: PackSpec | None = None
    lengths: list[ProductLengthIn] = []
    aliases: list[str] = []
    processing_flag_codes: list[str] = []
    is_laminated: bool = False


class ProductPatch(BaseModel):
    sku: str | None = None
    code: str | None = None
    name: str | None = None
    type: ProductType | None = None
    unit: str | None = None
    is_active: bool | None = None
    notes: str | None = None
    profile_type: str | None = None
    alloy: str | None = None
    color: str | None = None
    anod_type: str | None = None
    weight_per_meter: float | None = None
    perimeter_mm: float | None = Field(default=None, gt=0, description="Периметр сечения, мм (>0)")
    mount_width_mm: float | None = Field(default=None, gt=0, description="Габарит профиля, мм (>0)")
    quantity_per_hanger: dict[str, HangerQuantityValue] | None = None
    hanger_mode: Literal["auto", "manual"] | None = None
    cross_section: str | None = None
    photo_thumb: str | None = None
    photo_full: str | None = None
    drawing_full: str | None = None
    visual_origin: Literal["own", "alias"] | None = None
    source: str | None = None
    is_catalog_item: bool | None = None
    skip_shot_blast: bool | None = None
    dimension_state: DimensionState | None = None
    third_party: bool | None = None
    customer: str | None = None
    pack: PackSpec | None = None
    lengths: list[ProductLengthIn] | None = None
    aliases: list[str] | None = None
    processing_flag_codes: list[str] | None = None
    is_laminated: bool | None = None


#: Поля карточки, которые читает резолв маршрута позиции (правила подбора и
#: динамическая сборка): #548 пересчитывает материализованный «Маршрут» только
#: когда тронуто одно из них, иначе правка фото/нормы подвеса платила бы за
#: пересборку маршрутов впустую.
_ROUTING_PRODUCT_FIELDS = frozenset(
    {
        "sku",
        "name",
        "type",
        "is_active",
        "profile_type",
        "alloy",
        "color",
        "anod_type",
        "is_catalog_item",
        "skip_shot_blast",
        "processing_flag_codes",
        "is_laminated",
    }
)


# ─── Состав ГП (#147, #152): нормативные компоненты продукта ────────────────
# Связь «компонент (сырьё type=component) + количество», 1–2 компонента,
# по образцу BoM. Норматив/справочник — без факта и остатков (ADR-0001).
# Права (спека #145): чтение — все роли раздела /references, запись — editReferences.

class CompositionItemIn(BaseModel):
    component_product_id: int
    quantity: float = Field(gt=0, description="Количество компонента на единицу продукта")
    unit: str | None = Field(default=None, max_length=50, description="Единица измерения; по умолчанию — единица компонента")


class CompositionReplaceIn(BaseModel):
    items: list[CompositionItemIn] = Field(default_factory=list, max_length=2)


class CompositionItemOut(BaseModel):
    component_product_id: int
    sku: str
    name: str
    is_active: bool
    quantity: float
    unit: str | None


class CompositionOut(BaseModel):
    items: list[CompositionItemOut]


class ProductOut(BaseModel):
    id: int
    sku: str
    code: str | None
    name: str
    type: ProductType
    unit: str
    is_active: bool
    notes: str | None
    profile_type: str | None
    alloy: str | None
    color: str | None
    anod_type: str | None
    weight_per_meter: float | None
    perimeter_mm: float | None
    mount_width_mm: float | None
    quantity_per_hanger: dict[str, HangerQuantityValue] | None
    hanger_mode: str = "auto"
    cross_section: str | None
    photo_thumb: str | None
    photo_full: str | None
    # #463: чертёж — отдельный слот полного просмотра (ADR-0078).
    drawing_full: str | None
    # #463: own — чертёж снят для артикула, alias — взят у эквивалента.
    visual_origin: str | None
    # #404: версия конкретного файла для `?v=` в URL — full и thumb независимо.
    photo_thumb_version: str | None
    photo_full_version: str | None
    drawing_full_version: str | None
    source: str | None
    is_catalog_item: bool
    is_paired_profile: bool
    skip_shot_blast: bool
    dimension_state: DimensionState
    third_party: bool = False
    customer: str | None = None
    pack: dict[str, int] | None = None
    lengths: list[ProductLengthOut]
    aliases: list[str]
    processing_flags: list[ProcessingFlagInfo]
    is_laminated: bool
    dimensions: dict[str, float] | None = None
    composition: list[CompositionItemOut] | None = None


# ─── Сортировка справочника сырья (#76) ─────────────────────────────────────
# Единая таблица «поле ?sort= → выражение SQL». Она же — источник истины для
# валидации: apply_sort отвечает 400 на поле, которого здесь нет, поэтому
# поле нельзя забыть прописать (или, наоборот, объявить, но не резолвить).
#
# Значение — выражение SQLAlchemy для прямой колонки products либо callable
# для полей, чьё выражение строится на каждый запрос (скалярные подзапросы,
# JSONB-ключи, exists-флаги). apply_sort умеет и то, и другое.
_SORT_COLUMNS: dict[str, object] = {
    # Прямые колонки products
    "id": Product.id,
    "sku": Product.sku,
    "code": Product.code,
    "name": Product.name,
    "type": Product.type,
    "unit": Product.unit,
    "is_active": Product.is_active,
    "is_catalog_item": Product.is_catalog_item,
    "is_paired_profile": Product.is_paired_profile,
    "profile_type": Product.profile_type,
    "alloy": Product.alloy,
    "color": Product.color,
    "anod_type": Product.anod_type,
    "source": Product.source,
    "dimension_state": Product.dimension_state,
    # Длина основной длины — скалярный подзапрос по product_lengths
    "length_mm": lambda: (
        select(ProductLength.length_mm)
        .where(ProductLength.product_id == Product.id)
        .order_by(ProductLength.is_primary.desc(), ProductLength.length_mm.asc())
        .limit(1)
        .correlate(Product)
        .scalar_subquery()
    ),
    # Кол-во на подвесе для основной длины (#60, #81, #127)
    "quantity_per_hanger": lambda: _primary_length_quantity_expr(),
    # Алиасы — объединённый текст, а не массив
    "aliases": lambda: func.coalesce(func.array_to_string(Product.aliases, ","), ""),
    # Числовые атрибуты из JSONB-колонки attributes (#19)
    "weight_per_meter": lambda: Product.attributes["weight_per_meter"].as_float(),
    "perimeter_mm": lambda: Product.attributes["perimeter_mm"].as_float(),
    "mount_width_mm": lambda: Product.attributes["mount_width_mm"].as_float(),
    # Текстовый атрибут из JSONB
    "cross_section": lambda: Product.attributes["cross_section"].astext,
    # Флаги обработки (M2M product_processing_flags) — сортируются как boolean
    "skip_shot_blast": lambda: _flag_exists_expr("skip_shot_blast"),
    "is_laminated": lambda: _flag_exists_expr("is_laminated"),
}

# Курируемый набор полей сортировки: контракт для фронта. Валидация идёт по
# _SORT_COLUMNS, поэтому набор выводится из таблицы, а не живёт отдельно.
VALID_SORT_FIELDS = frozenset(_SORT_COLUMNS)

# Поля, где значение может быть пустым: необязательные колонки, отсутствующие
# ключи JSONB и подзапросы без строк. Пустые уходят в конец в ЛЮБОМ направлении
# (в Postgres DESC по умолчанию ставит NULL первым — оператор кликнул «спустить»,
# а не заполненные значения уехали наверх).
_SORT_NULLS_LAST_FIELDS = (
    "code", "profile_type", "alloy", "color", "anod_type", "source",
    "length_mm", "quantity_per_hanger",
    "weight_per_meter", "perimeter_mm", "mount_width_mm", "cross_section",
)

# Сортировка по умолчанию — артикул по возрастанию (тот же, что у Query ниже).
_SORT_DEFAULT = SortClause("sku", "asc")


def _quantity_effective_expr(entry_value):
    """Значение длины по hanger_mode (#127): manual → manual, иначе auto.

    Режим берётся из ``attributes->>'hanger_mode'``; отсутствие ключа —
    режим 'auto' (дефолт геттера). Приоритета «авто > ручное» больше нет:
    используется значение строго выбранного режима.
    """
    auto = entry_value.op("->>")("auto")
    manual = entry_value.op("->>")("manual")
    mode = Product.attributes.op("->>")("hanger_mode")
    return cast(case((mode == "manual", manual), else_=auto), Integer)


def _primary_length_quantity_expr():
    """SQL-выражение: значение для выбранной основной длины по режиму (#127).

    quantity_per_hanger (#60) — dict {length_mm: {"auto", "manual"}}. Для
    сортировки/фильтра берём значение основной длины (#81: is_primary, либо
    первая по возрастанию) строго по hanger_mode артикула. Bare-словари
    (legacy-скаляр, ключи auto/manual) дают NULL — не валидный per-length.
    """
    primary_len = (
        select(ProductLength.length_mm)
        .where(ProductLength.product_id == Product.id)
        .order_by(ProductLength.is_primary.desc(), ProductLength.length_mm.asc())
        .limit(1)
        .correlate(Product)
        .scalar_subquery()
    )
    each = func.jsonb_each(Product.attributes["quantity_per_hanger"]).table_valued("key", "value")
    numeric_key = each.c.key.op("~")("^-?[0-9]+(\\.[0-9]+)?$")
    return (
        select(_quantity_effective_expr(each.c.value))
        .select_from(each)
        .where(numeric_key, cast(each.c.key, Float) == primary_len)
        .limit(1)
        .scalar_subquery()
    )


def _any_quantity_in_range(qty_from: int | None, qty_to: int | None):
    """exists-подзапрос: хоть одна длина в per-length dict имеет значение режима в диапазоне (#127)."""
    each = func.jsonb_each(Product.attributes["quantity_per_hanger"]).table_valued("key", "value")
    value_expr = _quantity_effective_expr(each.c.value)
    conds = []
    if qty_from is not None:
        conds.append(value_expr >= qty_from)
    if qty_to is not None:
        conds.append(value_expr <= qty_to)
    if not conds:
        return None
    return exists(select(1).select_from(each).where(*conds))


class ProductsListResponse(BaseModel):
    items: list[ProductOut]
    total: int


def _validate_linear_lengths(
    lengths: list[ProductLengthIn] | list[float], *, dimension_state: DimensionState
) -> list[ProductLengthIn]:
    """Validate and normalize the canonical linear-length registry."""
    if dimension_state in (DimensionState.area, DimensionState.volume):
        if lengths:
            raise HTTPException(status_code=422, detail="Длины применимы только к линейным изделиям")
        return []

    normalized: list[ProductLengthIn] = []
    for value in lengths:
        if isinstance(value, ProductLengthIn):
            normalized.append(value)
        else:
            normalized.append(ProductLengthIn(length_mm=value))

    if not normalized:
        return []
    by_length: dict[float, ProductLengthIn] = {}
    primary_count = 0
    for value in normalized:
        length = float(value.length_mm)
        if length in by_length:
            raise HTTPException(status_code=422, detail="Значения length_mm в длинах должны быть уникальными")
        if value.is_primary:
            primary_count += 1
        by_length[length] = value
    if primary_count > 1:
        raise HTTPException(status_code=422, detail="Основной может быть только один вариант длины")
    return normalized


async def _sync_lengths(
    db: AsyncSession,
    product_id: int,
    lengths: list[ProductLengthIn] | list[float],
    *,
    dimension_state: DimensionState = DimensionState.length,
    clear_invalid_raw: bool = False,
):
    """Replace the product length registry, preserving omitted raw values on patch."""
    normalized = _validate_linear_lengths(lengths, dimension_state=dimension_state)
    existing = {
        float(row.length_mm): row
        for row in (await db.scalars(select(ProductLength).where(ProductLength.product_id == product_id))).all()
    }
    if not normalized:
        await db.execute(delete(ProductLength).where(ProductLength.product_id == product_id))
        return

    previous_primary = next((row.length_mm for row in existing.values() if row.is_primary), None)
    requested_primary = next((float(v.length_mm) for v in normalized if v.is_primary), None)
    primary = requested_primary if requested_primary is not None else (
        previous_primary if previous_primary in {float(v.length_mm) for v in normalized} else min(float(v.length_mm) for v in normalized)
    )
    await db.execute(delete(ProductLength).where(ProductLength.product_id == product_id))
    for value in normalized:
        length = float(value.length_mm)
        old = existing.get(length)
        # Pydantic distinguishes an omitted raw from explicit null.  On patch,
        # omitted means retain the current value; a changed normal length that
        # overtakes the old raw invalidates it and therefore falls back to NULL.
        raw = value.raw_length_mm
        if raw is not None and raw < length:
            if not clear_invalid_raw or "raw_length_mm" in value.model_fields_set:
                raise HTTPException(
                    status_code=422,
                    detail=f"Поле raw_length_mm должно быть больше или равно length_mm ({length})",
                )
            raw = None
        if "raw_length_mm" not in value.model_fields_set and old is not None:
            raw = old.raw_length_mm
        if raw is not None and raw < length:
            raw = None
        db.add(
            ProductLength(
                product_id=product_id,
                length_mm=length,
                raw_length_mm=raw,
                is_primary=length == primary,
            )
        )

async def _sync_processing_flags(db: AsyncSession, product_id: int, codes: list[str]) -> None:
    """Replace all processing flags for a product with the given codes."""
    await db.execute(delete(ProductProcessingFlag).where(ProductProcessingFlag.product_id == product_id))
    if not codes:
        return
    known = await db.scalars(select(ProcessingFlag.code).where(ProcessingFlag.code.in_(codes), ProcessingFlag.is_active == True))
    known_set = set(known.all())
    unknown = set(codes) - known_set
    if unknown:
        raise HTTPException(status_code=400, detail=f"Неизвестные коды флагов обработки: {', '.join(sorted(unknown))}")
    flag_ids = await db.scalars(select(ProcessingFlag.id).where(ProcessingFlag.code.in_(codes)))
    for fid in flag_ids.all():
        db.add(ProductProcessingFlag(product_id=product_id, flag_id=fid))


def _orphan_hanger_norm_keys(
    manual_by_length: dict[str, int | None] | None,
    existing: dict[str, dict[str, int | None]],
    registry_keys: set[str],
) -> list[str]:
    """Ключи ручных норм, не применимых ни к одной длине реестра (ADR-0047).

    Ключ нормы — нормальная длина артикула (ADR-0028 п. 2). Значение под
    длиной, которой нет в реестре, не применится нигде: пересборка словаря
    при PATCH его тихо выбросит, а это ручной ввод человека. Спасение одно
    из двух — оператор удаляет значение (payload приносит для этого ключа
    ``manual=null``) или вводит совпадающую длину в реестр.
    """
    values: dict[str, int | None] = {
        key: (entry.get("manual") if isinstance(entry, dict) else None)
        for key, entry in existing.items()
    }
    for key, manual in (manual_by_length or {}).items():
        values[key] = manual
    return sorted(
        (key for key, manual in values.items() if manual is not None and key not in registry_keys),
        key=float,
    )


def _reject_orphan_hanger_norms(orphan_keys: list[str]) -> None:
    """Отклонить сохранение карточки с нормой вне реестра длин (ADR-0047 п. 3)."""
    if not orphan_keys:
        return
    listed = ", ".join(f"{key} мм" for key in orphan_keys)
    raise HTTPException(
        status_code=422,
        detail=(
            f"Норма подвеса не применима ни к одной длине артикула: {listed}. "
            "Удалите значение или добавьте в реестр артикула длину, совпадающую с ключом нормы."
        ),
    )

def _build_hanger_quantity_dict(
    lengths: Sequence[ProductLengthIn | ProductLength],
    perimeter_mm: float | None,
    mount_width_mm: float | None,
    manual_by_length: dict[str, int | None] | None,
    existing: dict[str, dict[str, int | None]] | None = None,
) -> dict[str, dict[str, int | None]]:
    """Построить per-length dict {length: {auto, manual}} для артикула (#60).

    Оба поля ``perimeter_mm`` И ``mount_width_mm`` заполнены → для каждой
    длины считается ``auto`` через движок (#62); ``manual`` сохраняется
    отдельно и никогда не затирается. Если поле стёрто (None) — ``auto``
    уходит в None, ручное остаётся. Какое значение используется — решает
    явный ``hanger_mode`` артикула (#127), словарь хранит оба. Несовместимость
    ``mount_width + gap > rod_length`` → 422.
    """
    auto_mode = perimeter_mm is not None and mount_width_mm is not None
    existing = existing or {}
    result: dict[str, dict[str, int | None]] = {}
    for record in sorted(lengths, key=lambda value: value.length_mm):
        normal_length = float(record.length_mm)
        effective_raw_length = (
            float(record.raw_length_mm)
            if record.raw_length_mm is not None
            else normal_length
        )
        key = _length_key(normal_length)
        manual = manual_by_length.get(key) if manual_by_length else None
        if manual is None:
            prev = existing.get(key)
            if isinstance(prev, dict):
                manual = prev.get("manual")
        auto = None
        if auto_mode:
            try:
                calc = compute_hanger_quantity(
                    perimeter_mm=perimeter_mm,
                    mount_width_mm=mount_width_mm,
                    length_mm=effective_raw_length,
                    hanger=DEFAULT_HANGER_SETTINGS,
                )
            except HangerConfigError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            auto = calc.total if calc.is_calculable else None
        result[key] = {"auto": auto, "manual": manual}
    return result


async def _sheet_dimension_values(db: AsyncSession, product_id: int) -> dict[str, float]:
    """Значения осей листа из product_dimensions (код → default_value), только заполненные (#126)."""
    links = (
        await db.execute(
            select(ProductDimension)
            .options(selectinload(ProductDimension.dimension_type))
            .where(ProductDimension.product_id == product_id)
        )
    ).scalars().all()
    return {
        link.dimension_type.code: link.default_value
        for link in links
        if link.default_value is not None
    }


def _sheet_auto_value(dims: dict[str, float] | None, state: DimensionState) -> int | None:
    """Авто-значение листа (#126): формула листов по осям из product_dimensions.

    Толщина (2D) в расчёте не участвует; высота (3D) передаётся только для
    проверки ребра навески. Недостающие оси → None (not calculable).
    """
    dims = dims or {}
    calc = compute_sheet_hanger_quantity(
        length_mm=dims.get("length_mm"),
        width_mm=dims.get("width_mm"),
        height_mm=dims.get("height_mm") if state == DimensionState.volume else None,
    )
    return calc.total if calc.is_calculable else None


def _build_sheet_hanger_quantity_dict(
    dims: dict[str, float] | None,
    state: DimensionState,
    manual_by_length: dict[str, int | None] | None,
    existing: dict[str, dict[str, int | None]] | None = None,
    manual_default: int | None = None,
    default_provided: bool = False,
) -> dict[str, dict[str, int | None]]:
    """Словарь «кол-во на подвес» листа (#126): ровно одна запись по длине полотна.

    Ключ — ``length_mm`` типового набора из product_dimensions; ``auto``
    считается формулой листов (недостающие ширина/высота → ``auto=None``).
    Ручное значение сохраняется по тому же ключу; при смене длины полотна
    подхватывается из единственной прежней записи, чтобы не терять его.
    Без длины — запись ``default`` ручной нормы (T-380, volume без осей);
    без ручной нормы словарь пуст.
    """
    dims = dims or {}
    existing = existing or {}
    length = dims.get("length_mm")
    if length is None:
        if not default_provided:
            prev = existing.get(DEFAULT_HANGER_KEY)
            if isinstance(prev, dict):
                manual_default = prev.get("manual")
        if manual_default is None:
            return {}
        return {DEFAULT_HANGER_KEY: {"auto": None, "manual": manual_default}}
    key = _length_key(length)
    manual = manual_by_length.get(key) if manual_by_length else None
    if manual is None and manual_default is not None:
        # Ручная норма без длины ложится на единственную длину полотна:
        # у листа запись одна по определению (#126).
        manual = manual_default
    if manual is None:
        prev = existing.get(key)
        if isinstance(prev, dict):
            manual = prev.get("manual")
        elif len(existing) == 1:
            only = next(iter(existing.values()))
            if isinstance(only, dict):
                manual = only.get("manual")
    return {key: {"auto": _sheet_auto_value(dims, state), "manual": manual}}


def _sheet_hanger_quantity_out(
    product: Product,
    dimensions: dict[str, float],
) -> dict[str, HangerQuantityValue] | None:
    """quantity_per_hanger листа для вывода (#126): одна запись, auto живьём.

    ``auto`` пересчитывается из текущих осей (значения ведутся через
    product_dimensions, а не через роуты продукта — сохранённый auto мог
    устареть). Manual берётся из сохранённой записи: по точному ключу либо
    из единственной записи (длина полотна сменилась — ручное не теряем).
    """
    length = dimensions.get("length_mm")
    if length is None:
        return None
    key = _length_key(length)
    by_length = product.quantity_per_hanger_by_length or {}
    entry = by_length.get(key)
    if not isinstance(entry, dict) and len(by_length) == 1:
        entry = next(iter(by_length.values()))
    manual = entry.get("manual") if isinstance(entry, dict) else None
    auto = _sheet_auto_value(dimensions, product.dimension_state)
    return {key: HangerQuantityValue(auto=auto, manual=manual)}


def _manual_by_length_from_payload(
    quantity_per_hanger: dict[str, HangerQuantityValue] | None,
) -> dict[str, int | None] | None:
    """Извлечь manual per length из payload (auto игнорируется — считается сервером).

    Ключ ``default`` — не длина, а ручная норма безразмерного изделия (T-380);
    он разбирается отдельно :func:`_manual_default_from_payload`.
    """
    if quantity_per_hanger is None:
        return None
    return {
        _length_key(float(k)): v.manual
        for k, v in quantity_per_hanger.items()
        if isinstance(v, HangerQuantityValue) and k != DEFAULT_HANGER_KEY
    }


def _manual_default_from_payload(
    quantity_per_hanger: dict[str, HangerQuantityValue] | None,
) -> tuple[bool, int | None]:
    """Ручная норма ``default`` (T-380): (ключ пришёл в payload, значение)."""
    if quantity_per_hanger is None:
        return False, None
    entry = quantity_per_hanger.get(DEFAULT_HANGER_KEY)
    if not isinstance(entry, HangerQuantityValue):
        return False, None
    return True, entry.manual


def _validate_manual_default_key(
    provided: bool,
    *,
    dimension_state: DimensionState,
    hanger_mode: str,
    manual_default: int | None,
) -> None:
    """Ключ ``default`` применим только к объёмным изделиям (T-380).

    У ``length`` норма по длине, у ``area`` — формула листа по полотну;
    ручная норма без длины для них не определена. Ручное значение имеет
    смысл только при ``hanger_mode=manual``: при ``auto`` она молча стала бы
    ``None``, и карточка потеряла бы норму 8.
    """
    if not provided:
        return
    if dimension_state != DimensionState.volume:
        raise HTTPException(
            status_code=422,
            detail=(
                "Ручная норма с ключом default применима только к объёмным "
                "изделиям (dimension_state=volume)"
            ),
        )
    if manual_default is not None and hanger_mode != "manual":
        raise HTTPException(
            status_code=422,
            detail="Ручная норма default.manual требует hanger_mode=manual",
        )


async def _sync_boolean_flag(db: AsyncSession, product_id: int, code: str, value: bool) -> None:
    """Add or remove a single processing flag M2M link based on boolean value (#17)."""
    flag = await db.scalar(select(ProcessingFlag).where(ProcessingFlag.code == code))
    if flag is None:
        return  # Flag not seeded yet — skip silently
    existing = await db.scalar(
        select(ProductProcessingFlag).where(
            ProductProcessingFlag.product_id == product_id,
            ProductProcessingFlag.flag_id == flag.id,
        )
    )
    if value and not existing:
        db.add(ProductProcessingFlag(product_id=product_id, flag_id=flag.id))
    elif not value and existing:
        await db.delete(existing)


def _composition_out_items(product: Product) -> list[CompositionItemOut]:
    """Состав загруженного продукта (#152): требует selectinload composition.component."""
    return [
        CompositionItemOut(
            component_product_id=row.component_product_id,
            sku=row.component.sku,
            name=row.component.name,
            is_active=row.component.is_active,
            quantity=float(row.quantity),
            unit=row.unit,
        )
        for row in product.composition
    ]


def _to_product_out(
    product: Product,
    dimensions: dict[str, float] | None = None,
    composition: list[CompositionItemOut] | None = None,
    *,
    photo_versions: PhotoVersions,
) -> ProductOut:
    """Сериализовать товар. ``photo_versions`` — версии пары фото.

    Параметр обязателен и keyword-only: ``stat`` файлов не должен выполняться
    в event loop, поэтому route-эндпоинты считают версии через
    ``asyncio.to_thread`` и передают результат сюда явно.
    """
    thumb_version = photo_versions.thumb
    full_version = photo_versions.full
    drawing_version = photo_versions.drawing
    lengths = [
        ProductLengthOut(
            length_mm=float(row.length_mm),
            raw_length_mm=float(row.raw_length_mm) if row.raw_length_mm is not None else None,
            is_primary=bool(row.is_primary),
        )
        for row in sorted(product.lengths or [], key=lambda row: row.length_mm)
    ]
    flags = [
        ProcessingFlagInfo(code=f.code, name=f.name, section_scope=f.section_scope)
        for f in product.processing_flags
    ]
    flag_codes = {f.code for f in product.processing_flags}
    quantity_per_hanger = None
    has_sheet_length = (
        product.dimension_state in (DimensionState.area, DimensionState.volume)
        and bool(dimensions)
        and dimensions.get("length_mm") is not None
    )
    if has_sheet_length:
        quantity_per_hanger = _sheet_hanger_quantity_out(product, dimensions)
    else:
        if product.dimension_state == DimensionState.volume:
            # Без осей у volume остаётся ручная норма default (T-380).
            default_entry = product.hanger_default_entry()
            if default_entry is not None:
                quantity_per_hanger = {
                    DEFAULT_HANGER_KEY: HangerQuantityValue(**default_entry)
                }
        if quantity_per_hanger is None:
            by_length = product.quantity_per_hanger_by_length
            if by_length:
                quantity_per_hanger = {
                    length: HangerQuantityValue(auto=entry.get("auto"), manual=entry.get("manual"))
                    for length, entry in by_length.items()
                }
    return ProductOut(
        id=product.id,
        sku=product.sku,
        code=product.code,
        name=product.name,
        type=product.type,
        unit=product.unit,
        is_active=product.is_active,
        notes=product.notes,
        profile_type=product.profile_type,
        alloy=product.alloy,
        color=product.color,
        anod_type=product.anod_type,
        weight_per_meter=product.weight_per_meter,
        perimeter_mm=product.perimeter_mm,
        mount_width_mm=product.mount_width_mm,
        quantity_per_hanger=quantity_per_hanger,
        hanger_mode=product.hanger_mode,
        cross_section=product.cross_section,
        photo_thumb=product.photo_thumb,
        photo_full=product.photo_full,
        drawing_full=product.drawing_full,
        visual_origin=product.visual_origin,
        photo_thumb_version=thumb_version,
        photo_full_version=full_version,
        drawing_full_version=drawing_version,
        source=product.source,
        is_catalog_item=product.is_catalog_item,
        is_paired_profile=product.is_paired_profile,
        skip_shot_blast="skip_shot_blast" in flag_codes,
        dimension_state=product.dimension_state,
        third_party=product.third_party,
        customer=product.customer,
        pack=product.pack,
        lengths=lengths,
        aliases=product.aliases or [],
        processing_flags=flags,
        is_laminated="is_laminated" in flag_codes,
        dimensions=dimensions,
        composition=composition,
    )


async def _product_with_dash_only_spelling(
    db: AsyncSession, sku: str, *, exclude_id: int | None = None
) -> Product | None:
    """Продукт, артикул которого отличается от ``sku`` только дефисом (#474).

    Канон серии ALS — без дефиса: ``ALS-1103`` — написание того же артикула, а
    не второй артикул. Отличие в регистре или пробелах дефисным не считается —
    у него своё (прежнее) поведение, и подменять его этим сообщением нельзя.
    """
    statement = select(Product).where(sku_loose_sql(Product.sku) == sku_loose(sku))
    if exclude_id is not None:
        statement = statement.where(Product.id != exclude_id)
    candidates = (await db.execute(statement)).scalars().all()
    normalized = normalize_sku(sku)
    for candidate in candidates:
        if candidate.sku and normalize_sku(candidate.sku) != normalized:
            return candidate
    return None


async def _resolve_product_by_sku(db: AsyncSession, sku: str) -> Product | None:
    """Товар по точному SKU, иначе по единственному совпадению без дефиса."""
    product = await db.scalar(select(Product).where(Product.sku == sku))
    if product is not None:
        return product
    candidates = (
        await db.execute(
            select(Product).where(sku_loose_sql(Product.sku) == sku_loose(sku))
        )
    ).scalars().all()
    return candidates[0] if len(candidates) == 1 else None


async def _enforce_bidirectional_aliases(
    db: AsyncSession, product_id: int, new_aliases: list[str], old_aliases: list[str] | None = None
) -> list[str]:
    """Ensure aliases are bidirectional: if A has alias B, then B has alias A. Returns list of activated aliases."""
    current_product = await db.get(Product, product_id)
    if not current_product:
        return []

    old_set = set(old_aliases or [])
    new_alias_set = set(new_aliases)

    added = new_alias_set - old_set
    removed = old_set - new_alias_set
    activated = []

    for alias_sku in added:
        alias_product = await _resolve_product_by_sku(db, alias_sku)
        if alias_product:
            alias_list = list(set(alias_product.aliases or []) | {current_product.sku})
            alias_product.aliases = alias_list
            activated.append(alias_sku)

    for alias_sku in removed:
        alias_product = await _resolve_product_by_sku(db, alias_sku)
        if alias_product:
            alias_sku_key = sku_loose(current_product.sku)
            alias_list = [
                a for a in (alias_product.aliases or []) if sku_loose(a) != alias_sku_key
            ]
            alias_product.aliases = alias_list

    return activated


def _flag_exists_expr(code: str):
    """Коррелированный exists-подзапрос: у продукта установлен processing flag ``code``."""
    return exists().where(
        ProductProcessingFlag.product_id == Product.id,
        ProductProcessingFlag.flag_id == ProcessingFlag.id,
        ProcessingFlag.code == code,
    )



@router.get("", response_model=ProductsListResponse)
async def list_products(
    response: Response,
    db: AsyncSession = Depends(get_db),
    q: str | None = Query(None, description="Search by sku or name"),
    sku: str | None = Query(None, description="Column filter: ILIKE on Product.sku"),
    name: str | None = Query(None, description="Column filter: ILIKE on Product.name"),
    type: ProductType | None = Query(None),
    profile_type: str | None = Query(None),
    alloy: str | None = Query(None),
    color: str | None = Query(None),
    is_active: bool | None = Query(None),
    is_catalog_item: bool | None = Query(None),
    is_paired_profile: bool | None = Query(None),
    skip_shot_blast: bool | None = Query(None),
    is_laminated: bool | None = Query(None),
    length_from: float | None = Query(None),
    length_to: float | None = Query(None),
    qty_from: int | None = Query(None),
    qty_to: int | None = Query(None),
    sort: str = Query("sku:asc", description="Comma-separated sort rules: field:asc|desc, e.g. sku:asc,length_mm:desc"),
    limit: int = Query(50, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    include_composition: bool = Query(False, description="Include product composition (состав ГП) in each item (#152)"),
) -> ProductsListResponse:
    load_options = [
        selectinload(Product.lengths),
        selectinload(Product.processing_flags),
    ]
    if include_composition:
        load_options.append(
            selectinload(Product.composition).selectinload(ProductComposition.component)
        )
    stmt = select(Product).options(*load_options)

    if q:
        search = f"%{q}%"
        prefix = f"{q}%"
        # Search in sku, name, and aliases array by casting to text
        stmt = stmt.where(or_(
            Product.sku.ilike(search),
            Product.name.ilike(search),
            func.cast(Product.aliases, String).ilike(search),
        ))
        stmt = stmt.order_by((Product.sku.ilike(prefix)).desc())
    if type:
        stmt = stmt.where(Product.type == type)
    if profile_type:
        stmt = stmt.where(Product.profile_type == profile_type)
    if alloy:
        stmt = stmt.where(Product.alloy == alloy)
    if color:
        stmt = stmt.where(Product.color == color)
    if is_active is not None:
        stmt = stmt.where(Product.is_active == is_active)
    if is_catalog_item is not None:
        stmt = stmt.where(Product.is_catalog_item == is_catalog_item)
    if is_paired_profile is not None:
        stmt = stmt.where(Product.is_paired_profile == is_paired_profile)
    if skip_shot_blast is not None:
        flag_exists = _flag_exists_expr("skip_shot_blast")
        stmt = stmt.where(flag_exists if skip_shot_blast else ~flag_exists)
    if is_laminated is not None:
        flag_exists = _flag_exists_expr("is_laminated")
        stmt = stmt.where(flag_exists if is_laminated else ~flag_exists)
    if sku:
        stmt = stmt.where(Product.sku.ilike(f"%{sku}%"))
    if name:
        stmt = stmt.where(Product.name.ilike(f"%{name}%"))
    if length_from is not None or length_to is not None:
        # Одна строка длины должна попадать в диапазон целиком: два отдельных
        # EXISTS могли выполниться на разных длинах артикула, и «есть длина
        # 2000, есть 3000» отвечало на фильтр 2500±500.
        length_conditions = [ProductLength.product_id == Product.id]
        if length_from is not None:
            length_conditions.append(ProductLength.length_mm >= length_from)
        if length_to is not None:
            length_conditions.append(ProductLength.length_mm <= length_to)
        stmt = stmt.where(exists().where(*length_conditions))
    if qty_from is not None or qty_to is not None:
        qty_exists = _any_quantity_in_range(qty_from, qty_to)
        if qty_exists is not None:
            stmt = stmt.where(qty_exists)


    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar() or 0

    # Сортировка разбирается до запроса: неизвестное поле — 400, а не пустая
    # выборка. Приоритеты слева направо, в конце tiebreaker по PK.
    sort_clauses = parse_sort(sort, default=_SORT_DEFAULT)
    stmt = apply_sort(
        stmt,
        sort_clauses,
        _SORT_COLUMNS,
        tiebreaker=Product.id,
        nulls_last=_SORT_NULLS_LAST_FIELDS,
    )
    stmt = stmt.limit(limit).offset(offset)
    items = (await db.execute(stmt)).scalars().unique().all()
    response.headers["X-Total-Count"] = str(total)

    # Batch-load product dimensions for listed items
    product_ids = [i.id for i in items]
    dims_by_product: dict[int, dict[str, float]] = {}
    if product_ids:
        dim_stmt = (
            select(ProductDimension)
            .options(selectinload(ProductDimension.dimension_type))
            .where(ProductDimension.product_id.in_(product_ids))
        )
        for link in (await db.execute(dim_stmt)).scalars().all():
            if link.default_value is not None:
                dims_by_product.setdefault(link.product_id, {})[link.dimension_type.code] = link.default_value

    # #404: два stat на товар в event loop — до 2N блокировок на список.
    # Считаем версии одним вызовом в потоке и передаём в сериализатор.
    photo_versions = await asyncio.to_thread(
        photo_file_versions,
        [(i.photo_thumb, i.photo_full, i.drawing_full) for i in items],
    )
    return ProductsListResponse(
        items=[
            _to_product_out(
                i,
                dims_by_product.get(i.id) or None,
                _composition_out_items(i) if include_composition else None,
                photo_versions=photo_versions[index],
            )
            for index, i in enumerate(items)
        ],
        total=total,
    )


@router.get("/search/suggestions", response_model=list[str])
async def product_search_suggestions(
    db: AsyncSession = Depends(get_db),
    q: str = Query(..., min_length=1),
    field: str = Query("sku", pattern="^(sku|name|profile_type|alloy|color)$"),
    # Исключение из минимального размера страницы 200 (#552): автодополнение
    # поиска, а не таблица со страницами — свой потолок остаётся.
    limit: int = Query(20, ge=1, le=100),
) -> list[str]:
    """Return distinct values for autocomplete."""
    column = getattr(Product, field)
    stmt = (
        select(column)
        .where(column.ilike(f"%{q}%"))
        .distinct()
        .order_by(column)
        .limit(limit)
    )
    results = (await db.execute(stmt)).scalars().all()
    return [r for r in results if r is not None]


class AliasSuggestion(BaseModel):
    id: int
    sku: str
    name: str
    is_paired_profile: bool


@router.get("/search/products", response_model=list[AliasSuggestion])
async def search_products(
    db: AsyncSession = Depends(get_db),
    q: str = Query(..., min_length=0, description="Search query"),
    exclude_sku: str | None = Query(None, description="Exclude this SKU (current product)"),
    exclude_aliases: str | None = Query(None, description="Comma-separated alias SKUs to exclude"),
    paired_only: bool = Query(False, description="Only return paired profiles"),
    # Исключение из минимального размера страницы 200 (#552): подбор пары в
    # карточке артикула, а не таблица со страницами.
    limit: int = Query(20, ge=1, le=100),
) -> list[AliasSuggestion]:
    """Search products by SKU/name with prefix prioritization."""
    stmt = select(Product.id, Product.sku, Product.name, Product.is_paired_profile)

    if paired_only:
        stmt = stmt.where(Product.is_paired_profile == True)

    if q:
        search = f"%{q}%"
        prefix = f"{q}%"
        # Two-tier search: prefix matches first, then contains
        stmt = stmt.where(
            or_(
                Product.sku.ilike(search),
                Product.name.ilike(search),
            )
        ).order_by(
            (Product.sku.ilike(prefix)).desc(),
            Product.sku,
        )
    else:
        stmt = stmt.order_by(Product.sku)

    if exclude_sku:
        stmt = stmt.where(Product.sku != exclude_sku)

    if exclude_aliases:
        excluded = [s.strip() for s in exclude_aliases.split(",") if s.strip()]
        if excluded:
            stmt = stmt.where(~Product.sku.in_(excluded))

    stmt = stmt.limit(limit)
    rows = (await db.execute(stmt)).all()
    return [AliasSuggestion(id=r.id, sku=r.sku, name=r.name, is_paired_profile=r.is_paired_profile) for r in rows]


class SourceNameSuggestionOut(BaseModel):
    """Кандидат для сопоставления внешнего наименования (#525, спека §6)."""

    id: int
    sku: str
    name: str


@router.get(
    "/source-name-suggestions", response_model=list[SourceNameSuggestionOut]
)
async def source_name_suggestions(
    db: AsyncSession = Depends(get_db),
    text: str = Query(
        "",
        max_length=500,
        description="Текст строки источника; подсказки — вхождение имени артикула",
    ),
) -> list[SourceNameSuggestionOut]:
    """До 10 артикулов, чьё имя входит в текст, — без автоматической привязки.

    Права — как у чтения карточки: это подсказка оператору, а не изменение.
    Пустой текст даёт пустой список: подсказывать «всё подряд» бессмысленно,
    решение всё равно принимает человек (ADR-0089 п.3).
    """
    products = await suggest_products(db, text, limit=10)
    return [
        SourceNameSuggestionOut(id=product.id, sku=product.sku, name=product.name)
        for product in products
    ]


@router.post(
    "",
    response_model=ProductOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def create_product(
    payload: ProductIn,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> ProductOut:
    existing = await db.scalar(select(Product).where(Product.sku == payload.sku))
    if existing:
        raise HTTPException(status_code=409, detail="Артикул с таким SKU уже существует")
    if await _product_with_dash_only_spelling(db, payload.sku) is not None:
        raise HTTPException(
            status_code=409,
            detail="Артикул отличается только дефисом от существующего",
        )
    if payload.code:
        existing_code = await db.scalar(select(Product).where(Product.code == payload.code))
        if existing_code:
            raise HTTPException(status_code=409, detail="Артикул с таким кодом уже существует")

    # Валидацию нормы делаем до db.add/flush: 422 не должен оставлять
    # полузаписанный артикул.
    manual_by_length = _manual_by_length_from_payload(payload.quantity_per_hanger)
    default_provided, manual_default = _manual_default_from_payload(payload.quantity_per_hanger)
    _validate_manual_default_key(
        default_provided,
        dimension_state=payload.dimension_state,
        hanger_mode=payload.hanger_mode or "auto",
        manual_default=manual_default,
    )

    product_data = payload.model_dump(
        exclude={
            "lengths",
            "processing_flag_codes",
            "skip_shot_blast",
            "is_laminated",
            "quantity_per_hanger",
            "third_party",
            "customer",
            "pack",
        }
    )
    item = Product(**product_data)
    item.third_party = payload.third_party
    item.customer = payload.customer
    item.pack = payload.pack.model_dump() if payload.pack else None
    db.add(item)
    await db.flush()

    if payload.hanger_mode is None and payload.dimension_state == DimensionState.length:
        item.hanger_mode = (
            "auto"
            if payload.perimeter_mm is not None and payload.mount_width_mm is not None
            else "manual"
        )

    await _sync_lengths(
        db,
        item.id,
        payload.lengths,
        dimension_state=payload.dimension_state,
    )
    flag_codes = list(payload.processing_flag_codes)
    if payload.skip_shot_blast:
        flag_codes.append("skip_shot_blast")
    if payload.is_laminated:
        flag_codes.append("is_laminated")
    if flag_codes:
        await _sync_processing_flags(db, item.id, list(set(flag_codes)))

    if payload.dimension_state in (DimensionState.area, DimensionState.volume):
        item.quantity_per_hanger = _build_sheet_hanger_quantity_dict(
            {},
            payload.dimension_state,
            manual_by_length,
            manual_default=manual_default,
            default_provided=default_provided,
        )
    else:
        item.quantity_per_hanger = _build_hanger_quantity_dict(
            payload.lengths,
            payload.perimeter_mm,
            payload.mount_width_mm,
            manual_by_length,
        )

    if payload.aliases:
        activated = await _enforce_bidirectional_aliases(db, item.id, payload.aliases, old_aliases=[])
        if activated:
            encoded = base64.b64encode(",".join(activated).encode()).decode()
            response.headers["X-Activated-Aliases"] = encoded

    # Коммит ДО ответа (контракт `get_db`, app/core/database.py): финальный
    # коммит зависимости уходит уже после отправки ответа, поэтому клиент,
    # перечитавший список сразу после 201 (react-query refetch), видел БД без
    # созданного артикула — пустой список до F5.
    await db.commit()
    await db.refresh(item, attribute_names=["lengths", "processing_flags", "is_paired_profile"])
    photo_versions = await asyncio.to_thread(
        photo_versions_for, item.photo_thumb, item.photo_full, item.drawing_full
    )
    return _to_product_out(item, photo_versions=photo_versions)


@router.get("/processing-flags", response_model=list[ProcessingFlagOut])
async def list_processing_flags(db: AsyncSession = Depends(get_db)) -> list[ProcessingFlagOut]:
    stmt = select(ProcessingFlag).where(ProcessingFlag.is_active == True).order_by(ProcessingFlag.code)
    items = (await db.execute(stmt)).scalars().all()
    return [ProcessingFlagOut(code=f.code, name=f.name, section_scope=f.section_scope) for f in items]


async def _product_pair_count(db: AsyncSession, product_id: int) -> int:
    """Сколько пар артикула в product_pairs (#146) — для целостности удаления/деактивации."""
    return await db.scalar(
        select(func.count()).select_from(ProductPair).where(
            (ProductPair.product_a_id == product_id) | (ProductPair.product_b_id == product_id)
        )
    ) or 0


@router.get("/{product_id}", response_model=ProductOut)
async def get_product(product_id: int, db: AsyncSession = Depends(get_db)) -> ProductOut:
    stmt = select(Product).options(
        selectinload(Product.lengths),
        selectinload(Product.processing_flags),
    ).where(Product.id == product_id)
    item = (await db.execute(stmt)).scalar_one_or_none()
    if item is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")
    dimensions = None
    if item.dimension_state in (DimensionState.area, DimensionState.volume):
        dimensions = await _sheet_dimension_values(db, product_id) or None
    photo_versions = await asyncio.to_thread(
        photo_versions_for, item.photo_thumb, item.photo_full, item.drawing_full
    )
    return _to_product_out(item, dimensions, photo_versions=photo_versions)


class SourceNameOut(BaseModel):
    """Внешнее наименование в карточке артикула (#526, ADR-0089)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name_raw: str
    name_norm: str
    source: str
    created_at: datetime


@router.get(
    "/{product_id}/source-names",
    response_model=list[SourceNameOut],
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def list_product_source_names(
    product_id: int, db: AsyncSession = Depends(get_db)
) -> list[SourceNameOut]:
    item = await db.get(Product, product_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")
    rows = (
        await db.scalars(
            select(ProductSourceName)
            .where(ProductSourceName.product_id == product_id)
            .order_by(ProductSourceName.id)
        )
    ).all()
    return [SourceNameOut.model_validate(row) for row in rows]


class SourceNameIn(BaseModel):
    """Новое внешнее наименование: сырой текст, ключ считает сервис."""

    name: str = Field(min_length=1, max_length=500, description="Как называет источник")


@router.post(
    "/{product_id}/source-names",
    response_model=SourceNameOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_product_source_name(
    product_id: int,
    payload: SourceNameIn,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(list(REFERENCES_WRITER_ROLES))),
) -> SourceNameOut:
    item = await db.get(Product, product_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")

    # Повтор того же написания — идемпотентен (200 с существующей строкой),
    # создание нового ключа — 201. Признак создания отдаёт сервис: отдельный
    # SELECT ради кода ответа повторял бы его проверку (#523).
    try:
        row, created = await ensure_source_name(
            db,
            product_id,
            payload.name,
            created_by=current_user.id,
        )
    except SourceNameConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if not created:
        response.status_code = status.HTTP_200_OK
        return SourceNameOut.model_validate(row)

    await action_journal_service.log(
        db,
        action_type="product_source_name_added",
        ref_id=product_id,
        actor=current_user.username,
    )
    await db.commit()
    await db.refresh(row)
    return SourceNameOut.model_validate(row)


@router.delete(
    "/{product_id}/source-names/{source_name_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_product_source_name(
    product_id: int,
    source_name_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(list(REFERENCES_WRITER_ROLES))),
) -> Response:
    row = await db.scalar(
        select(ProductSourceName).where(
            ProductSourceName.id == source_name_id,
            ProductSourceName.product_id == product_id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Внешнее наименование не найдено")
    # Удаление привязки — тоже решение по справочнику: пишем узел до удаления,
    # чтобы журнал называл id записи, которой уже нет в таблице.
    await action_journal_service.log(
        db,
        action_type="product_source_name_removed",
        ref_id=product_id,
        actor=current_user.username,
    )
    await db.delete(row)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch(
    "/{product_id}",
    response_model=ProductOut,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def patch_product(
    product_id: int,
    payload: ProductPatch,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> ProductOut:
    item = await db.get(Product, product_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")

    # Целостность пар (ADR-0023, #146): артикул в паре нельзя деактивировать
    # до разрыва пары — явная ошибка, не каскад.
    if payload.is_active is False and item.is_active:
        pair_count = await _product_pair_count(db, product_id)
        if pair_count:
            raise HTTPException(
                status_code=409,
                detail="Нельзя деактивировать: артикул состоит в паре (разорвите пару в карточке артикула)",
            )

    old_aliases = item.aliases if payload.aliases is not None else None

    manual_by_length = _manual_by_length_from_payload(payload.quantity_per_hanger)
    default_provided, manual_default = _manual_default_from_payload(payload.quantity_per_hanger)
    _validate_manual_default_key(
        default_provided,
        dimension_state=payload.dimension_state or item.dimension_state,
        hanger_mode=payload.hanger_mode or item.hanger_mode,
        manual_default=manual_default,
    )

    patch_data = payload.model_dump(
        exclude_unset=True,
        exclude={
            "lengths",
            "processing_flag_codes",
            "skip_shot_blast",
            "is_laminated",
            "quantity_per_hanger",
            "third_party",
            "customer",
            "pack",
        },
    )
    new_code = patch_data.get("code")
    if new_code:
        duplicate_code = await db.scalar(
            select(Product).where(Product.code == new_code, Product.id != product_id)
        )
        if duplicate_code:
            raise HTTPException(status_code=409, detail="Артикул с таким кодом уже существует")
    new_sku = patch_data.pop("sku", None)
    if new_sku is not None:
        normalized_sku = new_sku.strip()
        if not normalized_sku:
            raise HTTPException(status_code=422, detail="Поле SKU не может быть пустым")
        if normalized_sku != item.sku:
            duplicate = await db.scalar(
                select(Product).where(Product.sku == normalized_sku, Product.id != product_id)
            )
            if duplicate:
                raise HTTPException(status_code=409, detail="Артикул с таким SKU уже существует")
            if await _product_with_dash_only_spelling(
                db, normalized_sku, exclude_id=product_id
            ) is not None:
                raise HTTPException(
                    status_code=409,
                    detail="Артикул отличается только дефисом от существующего",
                )
            old_sku = item.sku
            old_sku_loose = sku_loose(old_sku)
            item.sku = normalized_sku
            others = (await db.execute(select(Product).where(Product.id != product_id))).scalars().all()
            for other in others:
                if other.aliases and any(
                    sku_loose(alias) == old_sku_loose for alias in other.aliases
                ):
                    other.aliases = [
                        normalized_sku if sku_loose(alias) == old_sku_loose else alias
                        for alias in other.aliases
                    ]

    for key, value in patch_data.items():
        setattr(item, key, value)

    if "third_party" in payload.model_fields_set:
        item.third_party = payload.third_party
    if "customer" in payload.model_fields_set:
        item.customer = payload.customer
    if "pack" in payload.model_fields_set:
        item.pack = payload.pack.model_dump() if payload.pack else None

    if payload.dimension_state is not None:
        await migrate_dimensions_for_state(db, product_id, payload.dimension_state)

    if item.dimension_state in (DimensionState.area, DimensionState.volume):
        await _sync_lengths(db, product_id, [], dimension_state=item.dimension_state)

    if payload.lengths is not None:
        await _sync_lengths(
            db,
            product_id,
            payload.lengths,
            dimension_state=item.dimension_state,
            clear_invalid_raw=True,
        )
    if payload.processing_flag_codes is not None:
        await _sync_processing_flags(db, product_id, payload.processing_flag_codes)
    if payload.skip_shot_blast is not None:
        await _sync_boolean_flag(db, product_id, "skip_shot_blast", payload.skip_shot_blast)
    if payload.is_laminated is not None:
        await _sync_boolean_flag(db, product_id, "is_laminated", payload.is_laminated)

    existing = item.quantity_per_hanger_by_length or {}
    sheet_dims: dict[str, float] | None = None
    if item.dimension_state in (DimensionState.area, DimensionState.volume):
        sheet_dims = await _sheet_dimension_values(db, product_id) or None
        existing_sheet = dict(existing)
        default_entry = item.hanger_default_entry()
        if default_entry is not None:
            existing_sheet[DEFAULT_HANGER_KEY] = default_entry
        item.quantity_per_hanger = _build_sheet_hanger_quantity_dict(
            sheet_dims,
            item.dimension_state,
            manual_by_length,
            existing_sheet,
            manual_default=manual_default,
            default_provided=default_provided,
        )
    else:
        current_lengths = (
            await db.scalars(
                select(ProductLength).where(ProductLength.product_id == product_id)
            )
        ).all()
        # Ключ нормы проверяется по реестру ПОСЛЕ его синхронизации: длина,
        # введённая этим же PATCH, снимает блокировку (ADR-0047 п. 3).
        # Снятая длина — не исключение: её норма тоже была ручным вводом.
        _reject_orphan_hanger_norms(
            _orphan_hanger_norm_keys(
                manual_by_length,
                existing,
                {_length_key(float(row.length_mm)) for row in current_lengths},
            )
        )
        item.quantity_per_hanger = _build_hanger_quantity_dict(
            current_lengths,
            item.perimeter_mm,
            item.mount_width_mm,
            manual_by_length,
            existing,
        )

    if payload.aliases is not None and old_aliases is not None:
        activated = await _enforce_bidirectional_aliases(db, product_id, payload.aliases, old_aliases=list(old_aliases))
        if activated:
            encoded = base64.b64encode(",".join(activated).encode()).decode()
            response.headers["X-Activated-Aliases"] = encoded
        await db.flush()

    # Поля артикула читают правила подбора и динамическая сборка маршрута:
    # правка карточки — точка инвалидации материализованного «Маршрута» (#548).
    # Правка фотографий/нормы подвеса резолв не меняет, поэтому пересчёт —
    # только когда тронуто поле из набора выше.
    if _ROUTING_PRODUCT_FIELDS & payload.model_fields_set:
        await db.flush()
        await refresh_product_route_snapshots(db, product_id)

    # Коммит ДО ответа — см. пояснение в create_product.
    await db.commit()
    await db.refresh(item, attribute_names=["lengths", "processing_flags", "is_paired_profile"])
    photo_versions = await asyncio.to_thread(
        photo_versions_for, item.photo_thumb, item.photo_full, item.drawing_full
    )
    return _to_product_out(item, sheet_dims, photo_versions=photo_versions)


@router.delete(
    "/{product_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def delete_product(product_id: int, db: AsyncSession = Depends(get_db)):
    item = await db.get(Product, product_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")

    relations: list[str] = []

    pp_count = await db.scalar(select(func.count()).select_from(PlanPosition).where(PlanPosition.product_id == product_id))
    if pp_count:
        relations.append("позиции плана")

    wt_count = await db.scalar(select(func.count()).select_from(WorkTask).where(WorkTask.product_id == product_id))
    if wt_count:
        relations.append("рабочие задачи")

    spl_count = await db.scalar(select(func.count()).select_from(SectionPlanLine).where(SectionPlanLine.product_id == product_id))
    if spl_count:
        relations.append("линии плана участков")

    transfer_count = await db.scalar(select(func.count()).select_from(Transfer).where(Transfer.product_id == product_id))
    if transfer_count:
        relations.append("передачи")

    defect_count = await db.scalar(select(func.count()).select_from(Defect).where(Defect.product_id == product_id))
    if defect_count:
        relations.append("дефекты")

    rework_count = await db.scalar(select(func.count()).select_from(ReworkTask).where(ReworkTask.product_id == product_id))
    if rework_count:
        relations.append("задачи доработки")

    composition_usage_count = await db.scalar(
        select(func.count()).select_from(ProductComposition).where(ProductComposition.component_product_id == product_id)
    )
    if composition_usage_count:
        relations.append("состав ГП")

    # Целостность пар (ADR-0023, #146): артикул в паре нельзя удалить —
    # явная ошибка, не каскад; пара разрывается отдельно из карточки артикула.
    pair_count = await _product_pair_count(db, product_id)
    if pair_count:
        relations.append("пары артикула")

    if relations:
        raise HTTPException(status_code=409, detail=f"Нельзя удалить: используется в ({', '.join(relations)})")

    # Состав этого продукта как владельца (#147) — нормативная часть карточки,
    # удаляется вместе с продуктом (FK product_id каскадит на уровне БД).
    await db.execute(delete(ProductComposition).where(ProductComposition.product_id == product_id))

    # Remove this product from other products' aliases. Написание алиаса —
    # снимок: товар мог быть записан дефисной формой (#474), поэтому сравнение
    # терпимо к дефису между буквой и цифрой.
    removed_sku_loose = sku_loose(item.sku)
    all_products = (await db.execute(select(Product))).scalars().all()
    for p in all_products:
        if p.id != product_id and any(
            sku_loose(alias) == removed_sku_loose for alias in (p.aliases or [])
        ):
            p.aliases = [
                a for a in p.aliases if sku_loose(a) != removed_sku_loose
            ]

    await db.delete(item)
    # Коммит ДО ответа: иначе 204 уходит раньше коммита, а список артикулов
    # перечитывается клиентом сразу после удаления и может ещё отдавать
    # удалённую строку (гонка в e2e `catalog-create`, Ref #280 CI).
    await db.commit()


# ─── Состав ГП (#147): нормативные компоненты — чтение/замена ───────────────

async def _load_composition(db: AsyncSession, product_id: int) -> list[CompositionItemOut]:
    rows = (
        await db.execute(
            select(ProductComposition)
            .options(selectinload(ProductComposition.component))
            .where(ProductComposition.product_id == product_id)
            .order_by(ProductComposition.id)
        )
    ).scalars().all()
    return [
        CompositionItemOut(
            component_product_id=row.component_product_id,
            sku=row.component.sku,
            name=row.component.name,
            is_active=row.component.is_active,
            quantity=float(row.quantity),
            unit=row.unit,
        )
        for row in rows
    ]


@router.get(
    "/{product_id}/composition",
    response_model=CompositionOut,
    dependencies=[Depends(require_role(list(REFERENCES_READER_ROLES)))],
)
async def get_product_composition(
    product_id: int,
    db: AsyncSession = Depends(get_db),
) -> CompositionOut:
    product = await db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")
    return CompositionOut(items=await _load_composition(db, product_id))


@router.put(
    "/{product_id}/composition",
    response_model=CompositionOut,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def replace_product_composition(
    product_id: int,
    payload: CompositionReplaceIn,
    db: AsyncSession = Depends(get_db),
) -> CompositionOut:
    """Заменить состав продукта целиком (нормативная связь, #147)."""
    product = await db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")

    items = payload.items
    components_by_id: dict[int, Product] = {}
    component_ids = [item.component_product_id for item in items]
    if component_ids:
        if len(set(component_ids)) != len(component_ids):
            raise HTTPException(status_code=422, detail="Повторяющийся компонент в составе")
        components = (
            await db.execute(select(Product).where(Product.id.in_(component_ids)))
        ).scalars().all()
        components_by_id = {c.id: c for c in components}
        for item in items:
            if item.component_product_id == product_id:
                raise HTTPException(status_code=422, detail="Артикул не может быть своим же компонентом")
            component = components_by_id.get(item.component_product_id)
            if component is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"Компонент {item.component_product_id} не найден",
                )
            if component.type != ProductType.component:
                raise HTTPException(
                    status_code=422,
                    detail=f"Артикул {component.sku} должен быть материалом (type=component)",
                )

    await db.execute(delete(ProductComposition).where(ProductComposition.product_id == product_id))
    for item in items:
        component = components_by_id[item.component_product_id]
        db.add(ProductComposition(
            product_id=product_id,
            component_product_id=item.component_product_id,
            quantity=item.quantity,
            unit=item.unit or component.unit,
        ))
    # Коммит ДО ответа — см. пояснение в create_product.
    await db.commit()

    return CompositionOut(items=await _load_composition(db, product_id))


def _stored_photo_path(stored: str | None) -> Path | None:
    """Путь файла слота внутри storage или ``None`` для чужого/недопустимого.

    В БД (ADR-0026) путь хранится относительно ``STORAGE_ROOT``
    (``products/<файл>``). Абсолютный путь, ``..`` и внешний URL не удаляем:
    промах DSN/ручная правка не должны сносить файл мимо storage.
    """
    raw = (stored or "").strip().replace("\\", "/")
    if not raw or "://" in raw:
        return None
    relative = Path(raw)
    if relative.is_absolute() or any(part == ".." for part in relative.parts):
        logger.warning("refusing to delete photo outside storage: %r", stored)
        return None
    root = Path(settings.STORAGE_ROOT).resolve()
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        logger.warning("refusing to delete photo outside storage: %r", stored)
        return None
    return candidate


async def _remove_stored_photo(stored: str | None) -> None:
    """Удалить файл слота; сбой unlink не превращает ответ в 500.

    Слот в БД уже очищен, поэтому отсутствие файла — штатная ситуация
    (файл убрали мимо API). Ошибка доступа логируется: ответ остаётся
    успешным, иначе оператор не смог бы очистить слот из-за чужого файла.
    """
    path = _stored_photo_path(stored)
    if path is None:
        return
    try:
        await asyncio.to_thread(path.unlink, missing_ok=True)
    except OSError as exc:
        logger.warning("could not delete product photo %s: %s", path, exc)


@router.post(
    "/{product_id}/photo",
    response_model=ProductOut,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def upload_product_photo(
    product_id: int,
    file: UploadFile = File(...),
    kind: str = Query("full", pattern="^(full|thumb|drawing)$"),
    db: AsyncSession = Depends(get_db),
) -> ProductOut:
    item = await db.get(Product, product_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")

    storage_dir = Path(settings.PRODUCT_PHOTO_DIR)
    # mkdir блокирует event loop воркера, поэтому уходит в поток (#267).
    await asyncio.to_thread(storage_dir.mkdir, parents=True, exist_ok=True)

    ext = Path(file.filename or "image.jpg").suffix.lstrip(".") or "jpg"
    content = await file.read()

    if kind == "full":
        filename = f"{item.sku}_{product_id}_full.{ext}"
        full_path = storage_dir / filename
        full_path.write_bytes(content)
        item.photo_full = str(full_path.relative_to(storage_dir.parent))
    elif kind == "drawing":
        drawing_name = f"{item.sku}_{product_id}_drawing.{ext}"
        drawing_path = storage_dir / drawing_name
        drawing_path.write_bytes(content)
        item.drawing_full = str(drawing_path.relative_to(storage_dir.parent))
        # Загруженный в эту карточку чертёж — свой, а не алиаса (ADR-0078).
        item.visual_origin = "own"
    else:
        thumbname = f"{item.sku}_{product_id}_thumb.{ext}"
        thumb_path = storage_dir / thumbname
        thumb_path.write_bytes(content)
        item.photo_thumb = str(thumb_path.relative_to(storage_dir.parent))

    # Коммит ДО ответа — см. пояснение в create_product.
    await db.commit()
    await db.refresh(item, attribute_names=["lengths", "processing_flags", "is_paired_profile"])
    photo_versions = await asyncio.to_thread(
        photo_versions_for, item.photo_thumb, item.photo_full, item.drawing_full
    )
    return _to_product_out(item, photo_versions=photo_versions)


@router.delete(
    "/{product_id}/photo",
    response_model=ProductOut,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def delete_product_photo(
    product_id: int,
    kind: str = Query("full", pattern="^(full|thumb|drawing)$"),
    db: AsyncSession = Depends(get_db),
) -> ProductOut:
    """Очистить один слот изображения, не трогая соседние (#465).

    Слоты независимы: удаление чертежа оставляет ``photo_full`` и
    ``photo_thumb``, удаление фото — чертёж. Пустой слот — не ошибка:
    повторный DELETE отвечает 200 и тем же телом, чтобы двойной клик не давал
    500.
    """
    item = await db.get(Product, product_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")

    if kind == "full":
        stored = item.photo_full
        item.photo_full = None
    elif kind == "drawing":
        stored = item.drawing_full
        item.drawing_full = None
        # Происхождение описывает изображение чертежа: без файла бейдж
        # «чертёж алиаса» относился бы к пустому слоту (ADR-0078).
        item.visual_origin = None
    else:
        stored = item.photo_thumb
        item.photo_thumb = None

    # Коммит ДО удаления файла: если unlink не удался, слот уже пуст, а
    # осиротевший файл безопаснее ссылки на несуществующий.
    await db.commit()
    await _remove_stored_photo(stored)
    await db.refresh(item, attribute_names=["lengths", "processing_flags", "is_paired_profile"])
    photo_versions = await asyncio.to_thread(
        photo_versions_for, item.photo_thumb, item.photo_full, item.drawing_full
    )
    return _to_product_out(item, photo_versions=photo_versions)


class RouteOperationOut(BaseModel):
    id: int | None = None
    operation_code: str | None = None
    operation_name: str


class RouteStageOut(BaseModel):
    id: int
    sequence: int
    section_id: int
    section_code: str
    section_name: str
    is_significant: bool
    requires_acceptance: bool
    is_final: bool
    operations: list[RouteOperationOut]


@router.get("/{product_id}/route-stages", response_model=list[RouteStageOut])
async def get_product_route_stages(
    product_id: int,
    db: AsyncSession = Depends(get_db),
) -> list[RouteStageOut]:
    product = (await db.execute(
        select(Product).options(selectinload(Product.processing_flags)).where(Product.id == product_id)
    )).scalar_one_or_none()
    if product is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")

    # 1. Try to find route matching the product across all profiles
    profiles = (
        await db.execute(
            select(RouteRuleProfile)
            .where(RouteRuleProfile.is_active == True)
            .order_by(RouteRuleProfile.priority.desc(), RouteRuleProfile.id.asc())
        )
    ).scalars().all()

    matched_route = None
    for profile in profiles:
        selection = await select_route_for_payload(db, {}, product, profile_id=profile.id)
        if selection.route is not None:
            matched_route = selection.route
            break

    # 2. Fallback: try global selection without profile_id
    if not matched_route:
        selection = await select_route_for_payload(db, {}, product)
        if selection.route is not None:
            matched_route = selection.route

    # 3. Double Fallback: if still no route, try to find a route whose name/code matches product profile_type or type
    if not matched_route:
        if product.profile_type:
            matched_route = await db.scalar(
                select(ProductionRoute)
                .where(ProductionRoute.is_active == True)
                .where(ProductionRoute.name.ilike(f"%{product.profile_type}%"))
                .limit(1)
            )
        if not matched_route and product.type:
            matched_route = await db.scalar(
                select(ProductionRoute)
                .where(ProductionRoute.is_active == True)
                .where(ProductionRoute.name.ilike(f"%{product.type}%"))
                .limit(1)
            )
        if not matched_route:
            matched_route = await db.scalar(
                select(ProductionRoute)
                .where(ProductionRoute.is_active == True)
                .order_by(ProductionRoute.sort_order, ProductionRoute.id)
                .limit(1)
            )

    if not matched_route:
        raise HTTPException(status_code=404, detail="Маршрут для этого артикула не найден")

    # Load stages
    stages = (
        await db.execute(
            select(RouteStage)
            .where(RouteStage.route_id == matched_route.id)
            .order_by(RouteStage.sequence)
            .options(selectinload(RouteStage.operations))
        )
    ).scalars().all()

    section_ids = {stage.section_id for stage in stages}
    sections_dict = {}
    if section_ids:
        sec_rows = (await db.execute(select(Section).where(Section.id.in_(section_ids)))).scalars().all()
        sections_dict = {s.id: s for s in sec_rows}

    # Load section operations
    section_ops_dict = {}
    if section_ids:
        ops_rows = (
            await db.execute(
                select(SectionOperation)
                .where(SectionOperation.section_id.in_(section_ids))
                .where(SectionOperation.group_code.isnot(None))
                .order_by(SectionOperation.section_id, SectionOperation.sort_order, SectionOperation.operation_code)
            )
        ).scalars().all()
        for op in ops_rows:
            section_ops_dict.setdefault(op.section_id, []).append(op)

    out_stages = []
    for stage in stages:
        section = sections_dict.get(stage.section_id)
        if not section:
            continue

        # Determine operations
        has_specific_ops = any(op.operation_code is not None for op in stage.operations)
        ops_list = []
        if has_specific_ops:
            for op in stage.operations:
                if op.operation_code is not None:
                    # Ищем операцию в справочнике секции для определения group_code
                    sec_ops = section_ops_dict.get(stage.section_id) or []
                    ref_op = next((so for so in sec_ops if so.operation_code == op.operation_code), None)
                    
                    if ref_op and ref_op.group_code:
                        # Если операция входит в группу, добавляем все операции этой группы для данной секции
                        group_ops = [so for so in sec_ops if so.group_code == ref_op.group_code]
                        for go in group_ops:
                            if not any(added.operation_code == go.operation_code for added in ops_list):
                                ops_list.append(RouteOperationOut(
                                    id=go.id,
                                    operation_code=go.operation_code,
                                    operation_name=go.operation_name,
                                ))
                    # Если группы нет, добавляем только саму операцию
                    elif not any(added.operation_code == op.operation_code for added in ops_list):
                        ops_list.append(RouteOperationOut(
                            id=op.id,
                            operation_code=op.operation_code,
                            operation_name=op.operation_name,
                        ))
        else:
            # Fall back to section operations
            section_ops = section_ops_dict.get(stage.section_id) or []
            for op in section_ops:
                ops_list.append(RouteOperationOut(
                    id=op.id,
                    operation_code=op.operation_code,
                    operation_name=op.operation_name,
                ))

        out_stages.append(RouteStageOut(
            id=stage.id,
            sequence=stage.sequence,
            section_id=stage.section_id,
            section_code=section.code,
            section_name=section.name,
            is_significant=stage.is_significant,
            requires_acceptance=stage.requires_acceptance,
            is_final=stage.is_final,
            operations=ops_list,
        ))

    return out_stages


class LastCompletedOperationOut(BaseModel):
    section_id: int | None = None
    section_code: str | None = None
    section_name: str | None = None
    operation_code: str | None = None
    operation_name: str | None = None
    sequence: int | None = None


@router.get("/{product_id}/last-completed-operation", response_model=LastCompletedOperationOut)
async def get_product_last_completed_operation(
    product_id: int,
    db: AsyncSession = Depends(get_db),
) -> LastCompletedOperationOut:
    product = await db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Артикул не найден")

    # 1. Находим последнюю complete-транзакцию
    from app.stock.models import Reason, StockTransaction
    tx = await db.scalar(
        select(StockTransaction)
        .where(
            StockTransaction.product_id == product_id,
            StockTransaction.reason == Reason.COMPLETE,
        )
        .order_by(StockTransaction.created_at.desc(), StockTransaction.id.desc())
        .limit(1)
    )

    if not tx or not tx.task_id:
        return LastCompletedOperationOut()

    # 2. Находим задачу
    task = await db.get(WorkTask, tx.task_id)
    if not task:
        return LastCompletedOperationOut()

    # 3. Находим участок и этап маршрута
    section = await db.get(Section, task.section_id)
    stage = await db.get(RouteStage, task.route_stage_id)

    op_name = None
    if task.selected_operation_code:
        op_name = await db.scalar(
            select(SectionOperation.operation_name)
            .where(
                SectionOperation.section_id == task.section_id,
                SectionOperation.operation_code == task.selected_operation_code,
            )
            .limit(1)
        )

    return LastCompletedOperationOut(
        section_id=task.section_id,
        section_code=section.code if section else None,
        section_name=section.name if section else None,
        operation_code=task.selected_operation_code,
        operation_name=op_name,
        sequence=stage.sequence if stage else None,
    )


