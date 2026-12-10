import asyncio
import sqlite3
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from openpyxl import Workbook
from sqlalchemy import String, cast, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.types import ARRAY

from app.api.deps import REFERENCES_WRITER_ROLES, require_role
from app.api.routes.products import (
    _enforce_bidirectional_aliases,
    _sync_boolean_flag,
    _sync_lengths,
)
from app.core.config import settings
from app.core.database import get_db
from app.models.dimension import DimensionType, ProductDimension
from app.models.product import (
    DimensionState,
    Product,
    ProductLength,
    ProductPair,
    ProductType,
    _length_key,
)
from app.services.catalog_excel_import import (
    DIMENSION_STATE_LABELS,
    TEMPLATE_HEADERS,
    ParsedCatalogRow,
    build_quantity_dict,
    diff_catalog_row,
    effective_lengths,
    format_lengths_cell,
    format_quantities_cell,
    format_raw_lengths_cell,
    parse_catalog_excel,
    resolve_raw_lengths,
    validate_row_counts,
)
from app.services.dimension_state import (
    migrate_dimensions_for_state,
    set_dimension_defaults,
)
from app.services.hanger_quantity_calc import (
    DEFAULT_HANGER_SETTINGS,
    HangerConfigError,
    compute_hanger_quantity,
)
from app.services.import_normalization import sku_loose, sku_loose_sql
from app.services.photo_copy import copy_photo_if_changed
from app.services.photo_slots import PhotoKind, photo_slot_name
from app.services.position_route_snapshot import refresh_product_route_snapshots

router = APIRouter(prefix="/catalog-import", tags=["catalog-import"])


def _parse_profile_type(sku: str) -> str | None:
    prefix = sku.split("-")[0] if "-" in sku else sku[:3]
    mapping = {
        "ЮП": "универсальный профиль",
        "АТ": "анодированный трубный",
        "ALS": "светодиодный профиль",
        "СРЛ": "светодиодный линейный",
        "МС": "модульный светильник",
        "ПП": "подвесной профиль",
        "ПТ": "профиль трубчатый",
        "Круг": "круглый трубный",
    }
    return mapping.get(prefix, prefix)


def _normalize_photo_path(path: str | None) -> str | None:
    if not path:
        return None
    normalized = path.replace("\\", "/")
    return normalized


async def _store_zip_photo(
    product_id: int, sku: str, kind: PhotoKind, source: Path | None
) -> str | None:
    """Скопировать фото из архива ZIP в слот ``<safe sku>_<id>_<kind>.jpg``.

    `product_id` в имени обязателен: артикулы из ZIP могут различаться только
    символом, который санитайзер заменяет на ``_`` (``Ш-15,6*8,8*6`` и
    ``Ш-15,6_8,8_6``), и без id они писали бы в один файл.
    """
    if source is None:
        return None
    destination = Path(settings.PRODUCT_PHOTO_DIR) / photo_slot_name(
        sku, product_id, kind, "jpg"
    )
    # #404: неизменённое фото не перезаписываем — его mtime/версия остаются
    # прежними, кэш не сбрасывается. Чтение файлов уводим из event loop.
    await asyncio.to_thread(copy_photo_if_changed, source, destination)
    return _normalize_photo_path(
        str(destination.relative_to(Path(settings.PRODUCT_PHOTO_DIR).parent))
    )


def _zip_should_update_length(product: Product, length: float | None) -> bool:
    """ZIP heals empty registries and owns only its single imported length."""
    if length is None:
        return False
    if not product.lengths:
        return True
    return (
        product.source == "ekranchik_catalog"
        and product.is_catalog_item
        and len(product.lengths) == 1
        and _length_key(product.lengths[0].length_mm) != _length_key(length)
    )


@router.post("/upload-zip")
async def import_catalog_from_zip(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Upload static.zip and import/update catalog items.

    ZIP structure:
        profiles.db
        images/
            SKU-thumb.jpg
            SKU.jpg
    """
    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="Допускаются только .zip-файлы")

    photo_dir = Path(settings.PRODUCT_PHOTO_DIR)
    # mkdir блокирует event loop воркера, поэтому уходит в поток (#267).
    await asyncio.to_thread(photo_dir.mkdir, parents=True, exist_ok=True)

    with TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        zip_path = tmp_path / "catalog.zip"

        content = await file.read()
        zip_path.write_bytes(content)

        # Extract
        extract_dir = tmp_path / "extracted"
        extract_dir.mkdir()
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(str(extract_dir))

        # Find profiles.db
        db_file = extract_dir / "profiles.db"
        if not db_file.exists():
            # Maybe it's inside a subfolder
            for sub in extract_dir.iterdir():
                if sub.is_dir() and (sub / "profiles.db").exists():
                    db_file = sub / "profiles.db"
                    extract_dir = sub
                    break

        if not db_file.exists():
            raise HTTPException(status_code=400, detail="Файл profiles.db не найден в архиве ZIP")

        images_dir = extract_dir / "images"

        conn = sqlite3.connect(str(db_file))
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name, quantity_per_hanger, length, notes, photo_thumb, photo_full FROM profiles"
        )
        rows = cursor.fetchall()
        conn.close()

        imported = 0
        updated = 0
        skipped = 0
        errors = []
        # Новые продукты + их длина и исходники фото: строки product_lengths и
        # имена слотов заводятся после flush, когда известен product.id.
        new_products: list[tuple[Product, float | None, dict[PhotoKind, Path]]] = []

        for row in rows:
            sku, qty, length, notes, photo_thumb, photo_full = row

            existing, ambiguous = await _find_product_for_zip(db, sku)
            if ambiguous:
                errors.append(
                    f"{sku}: артикул отличается только дефисом от нескольких карточек — уточните написание"
                )
                skipped += 1
                continue

            # Prepare photo paths
            photo_sources: dict[PhotoKind, Path] = {}
            if photo_thumb:
                src_thumb = images_dir / Path(photo_thumb).name
                if src_thumb.exists():
                    photo_sources["thumb"] = src_thumb
            if photo_full:
                src_full = images_dir / Path(photo_full).name
                if src_full.exists():
                    photo_sources["full"] = src_full

            new_thumb = None
            new_full = None
            if existing:
                try:
                    new_thumb = await _store_zip_photo(
                        existing.id, existing.sku, "thumb", photo_sources.get("thumb")
                    )
                    new_full = await _store_zip_photo(
                        existing.id, existing.sku, "full", photo_sources.get("full")
                    )
                except (OSError, ValueError) as e:
                    # Копирование фото — best-effort: `copy_photo_if_changed`
                    # бросает `OSError` (нет файла/прав), `relative_to` —
                    # `ValueError`. Строка импорта не должна падать из-за фото.
                    errors.append(f"{sku}: photo copy failed - {e}")

            if existing:
                # Update existing
                changed = False
                if existing.type != ProductType.component:
                    existing.type = ProductType.component
                    changed = True
                if existing.name != sku:
                    existing.name = sku
                    changed = True
                if existing.quantity_per_hanger != qty:
                    existing.quantity_per_hanger = qty
                    changed = True
                if _zip_should_update_length(existing, length):
                    # Пустой реестр heals; единственная длина импортёра
                    # обновляется, ручной реестр остаётся авторитетным.
                    if existing.lengths:
                        existing.lengths[0].length_mm = length
                    else:
                        existing.lengths.append(
                            ProductLength(
                                length_mm=length,
                                is_primary=True,
                            )
                        )
                    changed = True
                if new_thumb and existing.photo_thumb != new_thumb:
                    existing.photo_thumb = new_thumb
                    changed = True
                if new_full and existing.photo_full != new_full:
                    existing.photo_full = new_full
                    changed = True
                if existing.profile_type != _parse_profile_type(sku):
                    existing.profile_type = _parse_profile_type(sku)
                    changed = True
                if changed:
                    updated += 1
                else:
                    skipped += 1
            else:
                # Create new
                product = Product(
                    sku=sku,
                    name=sku,
                    type=ProductType.component,
                    unit="шт",
                    is_active=True,
                    notes=notes or None,
                    profile_type=_parse_profile_type(sku),
                    quantity_per_hanger=qty,
                    photo_thumb=new_thumb,
                    photo_full=new_full,
                    source="ekranchik_catalog",
                    is_catalog_item=True,
                )
                db.add(product)
                new_products.append((product, length, photo_sources))
                imported += 1

        # id новых продуктов нужен для строк длин и имён слотов фото — flush
        # после цикла: имя слота содержит product_id и не может быть угадано.
        await db.flush()
        for product, length, photo_sources in new_products:
            if length is not None:
                db.add(ProductLength(product_id=product.id, length_mm=length, is_primary=True))
            try:
                product.photo_thumb = await _store_zip_photo(
                    product.id, product.sku, "thumb", photo_sources.get("thumb")
                )
                product.photo_full = await _store_zip_photo(
                    product.id, product.sku, "full", photo_sources.get("full")
                )
            except (OSError, ValueError) as e:
                errors.append(f"{product.sku}: photo copy failed - {e}")
        await db.commit()

    return {
        "imported": imported,
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
        "total_in_zip": len(rows),
    }


def _read_zip_profiles(extract_dir: Path):
    """Extract profiles.db rows and image dir from extracted ZIP."""
    db_file = extract_dir / "profiles.db"
    if not db_file.exists():
        for sub in extract_dir.iterdir():
            if sub.is_dir() and (sub / "profiles.db").exists():
                db_file = sub / "profiles.db"
                extract_dir = sub
                break

    if not db_file.exists():
        return None, None

    images_dir = extract_dir / "images"

    conn = sqlite3.connect(str(db_file))
    cursor = conn.cursor()
    cursor.execute(
        "SELECT name, quantity_per_hanger, length, notes, photo_thumb, photo_full FROM profiles"
    )
    rows = cursor.fetchall()
    conn.close()

    return rows, images_dir


@router.post("/preview-zip")
async def preview_catalog_from_zip(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Upload ZIP and return preview of import changes without writing to DB."""
    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="Допускаются только .zip-файлы")

    with TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        zip_path = tmp_path / "catalog.zip"

        content = await file.read()
        zip_path.write_bytes(content)

        extract_dir = tmp_path / "extracted"
        extract_dir.mkdir()
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(str(extract_dir))

        rows, images_dir = _read_zip_profiles(extract_dir)
        if rows is None:
            raise HTTPException(status_code=400, detail="Файл profiles.db не найден в архиве ZIP")

        items = []
        stats = {"total": 0, "create": 0, "update": 0, "skip": 0}

        for row in rows:
            sku, qty, length, _notes, photo_thumb, photo_full = row
            stats["total"] += 1

            existing, ambiguous = await _find_product_for_zip(db, sku)
            if ambiguous:
                # Два товара отличаются только дефисом: не угадываем (#474).
                stats["skip"] += 1
                items.append({
                    "sku": sku,
                    "name": sku,
                    "profile_type": _parse_profile_type(sku),
                    "length_mm": length,
                    "quantity_per_hanger": qty,
                    "has_photo": False,
                    "action": "skip",
                })
                continue

            # Check if photos exist in ZIP
            has_photo = False
            if images_dir:
                if photo_thumb and (images_dir / Path(photo_thumb).name).exists():
                    has_photo = True
                if photo_full and (images_dir / Path(photo_full).name).exists():
                    has_photo = True

            if existing:
                # Determine if anything would change
                would_change = (
                    existing.type != ProductType.component
                    or existing.name != sku
                    or existing.quantity_per_hanger != qty
                    or _zip_should_update_length(existing, length)
                    or existing.profile_type != _parse_profile_type(sku)
                )
                action = "update" if would_change else "skip"
                if action == "update":
                    stats["update"] += 1
                else:
                    stats["skip"] += 1
            else:
                action = "create"
                stats["create"] += 1

            items.append({
                "sku": sku,
                "name": sku,
                "profile_type": _parse_profile_type(sku),
                "length_mm": length,
                "quantity_per_hanger": qty,
                "has_photo": has_photo,
                "action": action,
            })

        return {"items": items, "stats": stats}


# ─── Импорт справочника сырья из Excel (#63) ────────────────────────────────


async def _find_product_for_zip(db: AsyncSession, sku: str) -> tuple[Product | None, bool]:
    """Товар для профиля ZIP: точный SKU/алиас, иначе единственное дефисное совпадение.

    Возвращает ``(product, ambiguous)``. Две карточки, отличающиеся только
    дефисом, — неоднозначность: не угадываем, строка получает ошибку (#474).
    """
    existing = await db.scalar(
        select(Product)
        .options(selectinload(Product.lengths))
        .where(
            (Product.sku == sku) | (Product.aliases.op("@>")(cast([sku], ARRAY(String))))
        )
    )
    if existing is not None:
        return existing, False
    candidates = (
        await db.execute(
            select(Product)
            .options(selectinload(Product.lengths))
            .where(sku_loose_sql(Product.sku) == sku_loose(sku))
        )
    ).scalars().all()
    if len(candidates) == 1:
        return candidates[0], False
    return None, len(candidates) > 1


async def _load_products_by_sku(
    db: AsyncSession, skus: list[str]
) -> tuple[dict[str, Product], set[str]]:
    """Товары по артикулам файла: точный SKU, иначе единственное дефисное совпадение.

    Ключ словаря — артикул из файла, чтобы вызывающий не зависел от написания
    в справочнике. Возвращает ``(products, ambiguous_skus)``: несколько
    карточек с тем же ``sku_loose`` — неоднозначность, строку нельзя ни
    обновлять, ни создавать (#474).
    """
    if not skus:
        return {}, set()
    unique_skus = list(dict.fromkeys(skus))
    stmt = (
        select(Product)
        .options(selectinload(Product.lengths), selectinload(Product.processing_flags))
        .where(Product.sku.in_(unique_skus))
    )
    items = (await db.execute(stmt)).scalars().all()
    by_sku: dict[str, Product] = {product.sku: product for product in items}

    missing = [sku for sku in unique_skus if sku not in by_sku]
    if not missing:
        return by_sku, set()
    loose_targets = {sku_loose(sku) for sku in missing}
    loose_rows = (
        await db.execute(
            select(Product)
            .options(selectinload(Product.lengths), selectinload(Product.processing_flags))
            .where(sku_loose_sql(Product.sku).in_(loose_targets))
        )
    ).scalars().all()
    by_loose: dict[str, list[Product]] = {}
    for product in loose_rows:
        if product.sku:
            by_loose.setdefault(sku_loose(product.sku), []).append(product)

    ambiguous: set[str] = set()
    for sku in missing:
        matches = by_loose.get(sku_loose(sku), [])
        if len(matches) == 1:
            by_sku[sku] = matches[0]
        elif len(matches) > 1:
            ambiguous.add(sku)
    return by_sku, ambiguous


def _row_count_errors(
    row: ParsedCatalogRow,
    existing_lengths: list[float] | None,
    dimension_state: str | None = None,
    dimension_values: dict[str, float | None] | None = None,
) -> list[dict]:
    return [
        {"row": row.row, "sku": row.sku, "message": message}
        for message in validate_row_counts(
            row, existing_lengths, dimension_state, dimension_values
        )
    ]


async def _sync_raw_lengths(
    db: AsyncSession,
    product_id: int,
    raw_by_normal: dict[float, float | None],
) -> None:
    """Replace the complete raw mapping, including explicit NULL segments."""
    await db.execute(
        update(ProductLength)
        .where(ProductLength.product_id == product_id)
        .values(raw_length_mm=None)
    )
    for normal, raw in raw_by_normal.items():
        await db.execute(
            update(ProductLength)
            .where(
                ProductLength.product_id == product_id,
                ProductLength.length_mm == normal,
            )
            .values(raw_length_mm=raw)
        )


@dataclass(slots=True)
class _ImportBatch:
    """Общий контекст preview/apply: строки файла + загруженные артикулы."""

    rows: list[ParsedCatalogRow]
    errors: list[dict]
    products: dict[str, Product]
    partners_by_sku: dict[str, Product]
    existing_pairs: set[tuple[int, int]]
    total_data_rows: int
    # Артикулы файла, которым соответствует несколько карточек, различающихся
    # только дефисом: строку нельзя ни обновлять, ни создавать (#474).
    ambiguous_skus: set[str]
    # То же для колонки «Парный профиль»: потерять их значило бы соврать
    # «не найден» вместо «неоднозначен».
    ambiguous_partners: set[str]
    # Текущие значения полей размерности: product_id → {код: default_value} (#87).
    # Один запрос на весь файл — иначе diff считал бы каждую строку отдельно.
    dimension_values: dict[int, dict[str, float | None]]


def _effective_raw_lengths(
    row: ParsedCatalogRow, product: Product | None, lengths: list[float] | None
) -> list[float | None] | None:
    if "raw_lengths_mm" in row.fields:
        return resolve_raw_lengths(row, lengths)
    if product is None or not lengths:
        return None
    raw_by_normal = {length.length_mm: length.raw_length_mm for length in product.lengths}
    return [raw_by_normal.get(length) for length in lengths]


def _preview_length_records(
    product: Product | None,
    lengths: list[float] | None,
    raw_lengths: list[float | None] | None,
) -> list[dict[str, float | bool | None]]:
    """Публичный preview-контракт пар normal/raw с сохранением primary."""
    existing = {
        float(length.length_mm): length
        for length in (product.lengths if product is not None else [])
    }
    normal_values = [float(length) for length in lengths or []]
    previous_primary = next(
        (
            float(length.length_mm)
            for length in existing.values()
            if length.is_primary
        ),
        None,
    )
    primary = (
        previous_primary
        if previous_primary in normal_values
        else normal_values[0] if normal_values else None
    )
    return [
        {
            "length_mm": length,
            "raw_length_mm": (
                raw_lengths[index]
                if raw_lengths is not None and index < len(raw_lengths)
                else None
            ),
            "is_primary": length == primary,
        }
        for index, length in enumerate(normal_values)
    ]


def _row_dimension_state(fields: dict) -> DimensionState:
    """Размерность строки файла; пустая колонка — 1D, как и у новых артикулов."""
    raw = fields.get("dimension_state")
    return DimensionState(raw) if raw else DimensionState.length


def _dimension_values(fields: dict, lengths: list[float]) -> dict[str, float]:
    """Значения полей размерности из строки: длина из «Длины, мм» + габариты.

    Длина 2D/3D приходит тем же списком длин, но валидация строки требует
    ровно одно значение — значит, оно и есть `length_mm`.
    """
    values: dict[str, float] = {}
    if lengths:
        values["length_mm"] = float(lengths[0])
    for key in ("width_mm", "thickness_mm", "height_mm"):
        value = fields.get(key)
        if value is not None:
            values[key] = float(value)
    return values

async def _create_product_from_row(db: AsyncSession, row: ParsedCatalogRow) -> None:
    fields = row.fields
    lengths = fields.get("lengths_mm") or []
    quantities = fields.get("quantities")
    raw_lengths = fields.get("raw_lengths_mm") or []
    # Размерность строки (#87): 1D по умолчанию, 2D/3D — когда мастер указал.
    # У 2D/3D длина уходит в product_dimensions, а ProductLength не заводится.
    dimension_state = _row_dimension_state(fields)
    draft = not lengths
    product = Product(
        sku=row.sku,
        name=fields.get("name") or row.sku,
        type=ProductType.component,
        unit="шт",
        is_active=not draft,
        notes=fields.get("notes"),
        aliases=list(fields.get("aliases") or []),
        source="excel_catalog_import",
        dimension_state=dimension_state,
    )
    if fields.get("perimeter_mm") is not None:
        product.perimeter_mm = fields["perimeter_mm"]
    if fields.get("mount_width_mm") is not None:
        product.mount_width_mm = fields["mount_width_mm"]
    # Режим подвеса (#127): новый артикул получает режим по данным строки
    # (периметр И габарит → auto, иначе manual) — то же правило, что в
    # миграции существующих данных. Импорт пишет только ручные значения;
    # режим существующих артикулов при обновлении не меняется.
    product.hanger_mode = (
        "auto"
        if fields.get("perimeter_mm") is not None and fields.get("mount_width_mm") is not None
        else "manual"
    )
    # Нормы подвеса у 2D/3D не настраиваются (ADR-0012): колонка «Кол-во на
    # подвесе» для них не применяется, о чём говорим мастеру предупреждением.
    hanger_applicable = dimension_state == DimensionState.length
    if quantities is not None and not hanger_applicable:
        row.warnings.append(
            "Кол-во на подвесе: не применяется для размерности "
            f"{DIMENSION_STATE_LABELS[dimension_state.value]} (ADR-0012)"
        )
    if hanger_applicable and (quantities is not None or product.hanger_mode == "auto"):
        if not lengths:
            row.warnings.append(
                "Кол-во на подвесе: не сохранено — добавьте нормальную длину"
            )
        else:
            qph = build_quantity_dict(
                lengths,
                quantities if quantities is not None else [None] * len(lengths),
            )
            if product.hanger_mode == "auto":
                # В авто-режиме значение должно существовать сразу — считаем
                # движком по effective raw, как в products API. Несовместимые
                # габариты — auto остаётся null (ошибку покажет валидация).
                for index, length in enumerate(lengths):
                    effective_raw_length = (
                        raw_lengths[index]
                        if index < len(raw_lengths) and raw_lengths[index] is not None
                        else length
                    )
                    try:
                        calc = compute_hanger_quantity(
                            perimeter_mm=fields["perimeter_mm"],
                            mount_width_mm=fields["mount_width_mm"],
                            length_mm=effective_raw_length,
                            hanger=DEFAULT_HANGER_SETTINGS,
                        )
                    except HangerConfigError:
                        continue
                    if calc.is_calculable:
                        qph[_length_key(length)]["auto"] = calc.total
            product.quantity_per_hanger = qph
    db.add(product)
    await db.flush()

    # Длины 2D/3D живут в product_dimensions, а не в product_lengths: у плоского
    # и объёмного изделия длина единственная и является габаритом (#87).
    if dimension_state == DimensionState.length:
        for index, length in enumerate(lengths):
            db.add(ProductLength(
                product_id=product.id,
                length_mm=length,
                raw_length_mm=raw_lengths[index] if index < len(raw_lengths) else None,
                is_primary=index == 0,
            ))
    else:
        await migrate_dimensions_for_state(db, product.id, dimension_state)
        await set_dimension_defaults(db, product.id, _dimension_values(fields, lengths))
    if fields.get("skip_shot_blast") is not None:
        await _sync_boolean_flag(db, product.id, "skip_shot_blast", fields["skip_shot_blast"])
    if fields.get("is_laminated") is not None:
        await _sync_boolean_flag(db, product.id, "is_laminated", fields["is_laminated"])
    if fields.get("aliases"):
        await _enforce_bidirectional_aliases(db, product.id, fields["aliases"], old_aliases=[])
    await db.flush()


#: Поля строки каталога, которые читает резолв маршрута (правила и сборка):
#: только по ним массовая правка пересчитывает материализованный «Маршрут».
_ROUTING_CATALOG_FIELDS = frozenset({"name", "is_active", "skip_shot_blast", "is_laminated"})


async def _update_product_from_row(
    db: AsyncSession,
    product: Product,
    row: ParsedCatalogRow,
    *,
    current_dimension_values: dict[str, float | None] | None = None,
) -> tuple[bool, bool]:
    """Применить строку каталога: ``(обновлено, задет резолв маршрута)``."""
    changes = diff_catalog_row(
        product, row, current_dimension_values=current_dimension_values
    )
    if not changes:
        return False, False

    # Пары заводятся фазой 2 apply (колонка «Парный профиль»); флаг
    # is_paired_profile по-прежнему выведенный (ADR-0023, #146).
    for key in ("name", "notes"):
        if key in changes:
            setattr(product, key, changes[key])
    if "is_active" in changes:
        product.is_active = changes["is_active"]
    for key in ("perimeter_mm", "mount_width_mm"):
        if key in changes:
            setattr(product, key, changes[key])
    # Размерность строки (#87). Объявленная в файле имеет приоритет над текущей:
    # колонка «Размерность» — это и есть способ перевести артикул в 2D/3D.
    declared_state = row.fields.get("dimension_state")
    if declared_state and declared_state != product.dimension_state.value:
        product.dimension_state = DimensionState(declared_state)

    previous_raw = {
        length.length_mm: length.raw_length_mm
        for length in product.lengths
    }
    if product.dimension_state in (DimensionState.area, DimensionState.volume):
        # Длина 2D/3D — поле размерности, а не запись реестра длин: реестр
        # чистим, а значения кладём в связи, ровно как карточка (ADR-0012).
        await _sync_lengths(db, product.id, [])
        await migrate_dimensions_for_state(db, product.id, product.dimension_state)
        if not await set_dimension_defaults(
            db, product.id, _dimension_values(row.fields, row.fields.get("lengths_mm") or [])
        ):
            row.warnings.append(
                "Значения размерности не применены: у артикула нет связей полей размерности"
            )
    else:
        if "lengths_mm" in changes:
            await _sync_lengths(db, product.id, changes["lengths_mm"])
            await db.flush()
        if "raw_lengths_mm" in changes:
            raw_by_normal = dict(zip(
                changes["lengths_mm"] if "lengths_mm" in changes else [length.length_mm for length in product.lengths],
                changes["raw_lengths_mm"],
                strict=True,
            ))
            await _sync_raw_lengths(db, product.id, raw_by_normal)
        elif "lengths_mm" in changes:
            await _sync_raw_lengths(
                db,
                product.id,
                {length: previous_raw.get(length) for length in changes["lengths_mm"]},
            )
    if "quantity_per_hanger" in changes:
        product.quantity_per_hanger = changes["quantity_per_hanger"]
    if "skip_shot_blast" in changes:
        await _sync_boolean_flag(db, product.id, "skip_shot_blast", changes["skip_shot_blast"])
    if "is_laminated" in changes:
        await _sync_boolean_flag(db, product.id, "is_laminated", changes["is_laminated"])
    if "aliases" in changes:
        old_aliases = list(product.aliases or [])
        product.aliases = changes["aliases"]
        await _enforce_bidirectional_aliases(db, product.id, changes["aliases"], old_aliases=old_aliases)
    await db.flush()
    # Резолв маршрута читает имя, активность и флаги обработки артикула:
    # массовая правка каталога — точка инвалидации материализованного
    # «Маршрута» (#548). Второе значение возврата — тронут ли резолв.
    return True, bool(_ROUTING_CATALOG_FIELDS & set(changes))


def _pair_plan(
    row: ParsedCatalogRow, batch: _ImportBatch
) -> tuple[list[str], list[dict], list[str]]:
    """Партнёры строки: резолв против БД и того же файла, строгое наличие.

    Возвращает (wanted, errors, new_links): new_links — партнёры без
    существующей пары (кандидаты на создание). Пара симметричная, без нормы
    в импорте: N считает движок, правится вручную через pairs-API.
    """
    wanted = row.fields.get("pair_partners")
    if not wanted:
        return [], [], []
    batch_skus = {r.sku for r in batch.rows}
    errors: list[dict] = []
    partner_ids: dict[str, int | None] = {}
    for sku in wanted:
        if sku in batch.ambiguous_partners:
            errors.append({
                "row": row.row,
                "sku": row.sku,
                "message": (
                    f"Артикул партнёра {sku} неоднозначен — несколько карточек "
                    "отличаются только дефисом"
                ),
            })
            continue
        partner = batch.partners_by_sku.get(sku)
        if partner is not None:
            partner_ids[sku] = partner.id
        elif sku in batch_skus and sku != row.sku:
            same = batch.products.get(sku)
            partner_ids[sku] = same.id if same is not None else None
        else:
            errors.append({
                "row": row.row,
                "sku": row.sku,
                "message": f"Парный профиль {sku} не найден в справочнике",
            })
    if errors:
        return [], errors, []
    product = batch.products.get(row.sku)
    new_links = []
    for sku in wanted:
        partner_id = partner_ids[sku]
        if product is not None and partner_id is not None:
            key = (min(product.id, partner_id), max(product.id, partner_id))
            if key not in batch.existing_pairs:
                new_links.append(sku)
        else:
            new_links.append(sku)
    for sku in new_links:
        if not _pair_lengths(row, batch, sku):
            row.warnings.append(f"Пара с {sku}: нет общих длин — расчёт невозможен")
    return wanted, [], new_links


def _pair_lengths(
    row: ParsedCatalogRow, batch: _ImportBatch, partner_sku: str
) -> set[float]:
    """Пересечение длин строки и партнёра (БД или тот же файл)."""
    if row.fields.get("lengths_mm"):
        own = set(row.fields["lengths_mm"])
    elif batch.products.get(row.sku) is not None:
        own = {length.length_mm for length in batch.products[row.sku].lengths}
    else:
        own = set()
    partner = batch.partners_by_sku.get(partner_sku)
    if partner is not None:
        other = {length.length_mm for length in partner.lengths}
    else:
        other = set()
        for other_row in batch.rows:
            if other_row.sku == partner_sku and other_row.fields.get("lengths_mm"):
                other = set(other_row.fields["lengths_mm"])
    return own & other


async def _existing_pair_keys(db: AsyncSession, product_ids: list[int]) -> set[tuple[int, int]]:
    """Канонические ключи (min, max) всех пар с участием артикулов."""
    if not product_ids:
        return set()
    pair_rows = (
        await db.execute(
            select(ProductPair).where(
                ProductPair.product_a_id.in_(product_ids)
                | ProductPair.product_b_id.in_(product_ids)
            )
        )
    ).scalars().all()
    return {(p.product_a_id, p.product_b_id) for p in pair_rows}


async def _load_dimension_values(
    db: AsyncSession, product_ids: list[int]
) -> dict[int, dict[str, float | None]]:
    """Текущие значения полей размерности по артикулам — один запрос (#87)."""
    if not product_ids:
        return {}
    rows = (
        await db.execute(
            select(
                ProductDimension.product_id,
                DimensionType.code,
                ProductDimension.default_value,
            )
            .join(DimensionType, ProductDimension.dimension_type_id == DimensionType.id)
            .where(ProductDimension.product_id.in_(product_ids))
        )
    ).all()
    values: dict[int, dict[str, float | None]] = {}
    for product_id, code, default_value in rows:
        values.setdefault(product_id, {})[code] = default_value
    return values


async def _prepare_excel_import(file: UploadFile, db: AsyncSession) -> _ImportBatch:
    """Общая часть preview/apply: парсинг файла + загрузка артикулов."""
    content = await file.read()
    try:
        rows, errors, total_data_rows = parse_catalog_excel(content, file.filename or "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    products, ambiguous_skus = await _load_products_by_sku(db, [row.sku for row in rows])
    errors.extend(
        {
            "row": row.row,
            "sku": row.sku,
            "message": "Артикул отличается только дефисом от нескольких карточек — уточните написание",
        }
        for row in rows
        if row.sku in ambiguous_skus
    )
    partner_skus = sorted({sku for row in rows for sku in row.fields.get("pair_partners", [])})
    partners_by_sku, ambiguous_partners = await _load_products_by_sku(db, partner_skus)
    involved_ids = sorted({p.id for p in list(products.values()) + list(partners_by_sku.values())})
    existing_pairs = await _existing_pair_keys(db, involved_ids)
    return _ImportBatch(
        rows=rows,
        errors=errors,
        products=products,
        partners_by_sku=partners_by_sku,
        existing_pairs=existing_pairs,
        total_data_rows=total_data_rows,
        ambiguous_skus=ambiguous_skus,
        ambiguous_partners=ambiguous_partners,
        dimension_values=await _load_dimension_values(
            db, [product.id for product in products.values()]
        ),
    )


@router.post("/preview-excel")
async def preview_catalog_from_excel(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Предпросмотр импорта справочника сырья из Excel без записи в БД (#63)."""
    batch = await _prepare_excel_import(file, db)
    rows, errors = batch.rows, batch.errors
    items = []
    stats = {"total": batch.total_data_rows, "create": 0, "update": 0, "skip": 0}
    error_rows: set[int] = {err["row"] for err in errors}

    for row in rows:
        if row.sku in batch.ambiguous_skus:
            # Строка уже в списке ошибок. Карточку выбрать нельзя, поэтому в
            # таблице не может быть ни «создать», ни «обновить»: иначе
            # предпросмотр обещал бы запись, которую apply обязан отклонить.
            continue
        product = batch.products.get(row.sku)
        is_new = product is None
        existing_lengths = sorted(length.length_mm for length in product.lengths) if product else None
        count_errors = _row_count_errors(
            row,
            existing_lengths,
            product.dimension_state.value if product else "length",
            batch.dimension_values.get(product.id) if product else None,
        )
        if count_errors:
            errors.extend(count_errors)
            error_rows.add(row.row)
            continue
        wanted_partners, pair_errors, new_links = _pair_plan(row, batch)
        if pair_errors:
            errors.extend(pair_errors)
            error_rows.add(row.row)
            if product is None:
                continue
            wanted_partners, new_links = [], []
        if product is None:
            action = "create"
        else:
            action = (
                "update"
                if diff_catalog_row(
                    product,
                    row,
                    current_dimension_values=batch.dimension_values.get(product.id),
                )
                else "skip"
            )
        stats[action] += 1
        lengths = effective_lengths(row, existing_lengths)
        raw_lengths = _effective_raw_lengths(row, product, lengths)
        quantities = row.fields.get("quantities")
        new_set = set(new_links)
        # Размерность и оси 2D/3D в предпросмотре (#87): мастер должен видеть
        # в файле то же, что уйдёт в карточку, а не только счётчики длин.
        dimension_state = _row_dimension_state(row.fields) if row.fields.get("dimension_state") else (
            product.dimension_state if product else DimensionState.length
        )
        dimension_values = _dimension_values(row.fields, row.fields.get("lengths_mm") or [])
        if dimension_state == DimensionState.length:
            dimension_values = {}
        items.append({
            "row": row.row,
            "sku": row.sku,
            "name": row.fields.get("name") or (product.name if product else row.sku),
            "lengths": _preview_length_records(product, lengths, raw_lengths),
            "quantity_per_hanger": quantities[0] if quantities else (product.quantity_per_hanger if product else None),
            "quantities_per_hanger": quantities,
            "draft": is_new and not lengths,
            "dimension_state": dimension_state.value,
            "dimension_label": DIMENSION_STATE_LABELS[dimension_state.value],
            "dimensions": dimension_values,
            "pairs": [{"sku": sku, "create": sku in new_set} for sku in wanted_partners],
            "has_photo": False,
            "action": action,
            "warnings": row.warnings,
        })

    stats["errors"] = len(error_rows)
    return {"items": items, "errors": errors, "stats": stats}


@router.post(
    "/apply-excel",
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def apply_catalog_from_excel(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Применение импорта справочника сырья из Excel (#63). Файл загружается повторно.

    Запись — по правам editReferences (#154).
    """
    batch = await _prepare_excel_import(file, db)
    rows, errors = batch.rows, batch.errors
    imported = 0
    updated = 0
    skipped = 0

    failed_rows: set[int] = set()
    # Артикулы, чей резолв маршрута задет этой правкой (поля карточки или новые
    # пары): их материализованный «Маршрут» пересчитывается одной пачкой в конце.
    route_touched_product_ids: set[int] = set()
    for row in rows:
        if row.sku in batch.ambiguous_skus:
            # Ошибка строки уже лежит в ``errors`` (её добавил парсинг файла).
            # Создавать третью карточку или обновлять одну из двух наугад
            # нельзя (#474); пары для строки тоже не заводим.
            failed_rows.add(row.row)
            continue
        product = batch.products.get(row.sku)

        existing_lengths = sorted(length.length_mm for length in product.lengths) if product else None
        count_errors = _row_count_errors(
            row,
            existing_lengths,
            product.dimension_state.value if product else "length",
            batch.dimension_values.get(product.id) if product else None,
        )
        if count_errors:
            errors.extend(count_errors)
            failed_rows.add(row.row)
            continue

        _, pair_errors, _ = _pair_plan(row, batch)
        if pair_errors:
            errors.extend(pair_errors)
            failed_rows.add(row.row)
            if product is None:
                continue

        if product is None:
            await _create_product_from_row(db, row)
            imported += 1
        else:
            changed, route_touched = await _update_product_from_row(
                db,
                product,
                row,
                current_dimension_values=batch.dimension_values.get(product.id),
            )
            if changed:
                updated += 1
            else:
                skipped += 1
            if route_touched:
                route_touched_product_ids.add(product.id)

    # Фаза 2: пары — продукты уже записаны и видны в сессии.
    products_by_sku, _ambiguous_after_apply = await _load_products_by_sku(
        db,
        [row.sku for row in rows]
        + [sku for row in rows for sku in row.fields.get("pair_partners", [])],
    )
    known_pairs = await _existing_pair_keys(
        db, [p.id for p in products_by_sku.values()]
    )
    pairs_created = 0
    for row in rows:
        if row.row in failed_rows:
            continue
        wanted = row.fields.get("pair_partners")
        if not wanted:
            continue
        product = products_by_sku.get(row.sku)
        if product is None:
            continue
        for sku in wanted:
            partner = products_by_sku.get(sku)
            if partner is None or partner.id == product.id:
                continue
            key = (min(product.id, partner.id), max(product.id, partner.id))
            if key in known_pairs:
                continue
            db.add(ProductPair(
                product_a_id=key[0],
                product_b_id=key[1],
                quantity_per_hanger={},
            ))
            # Новая пара меняет выведенный `is_paired_profile` обоих артикулов,
            # а его читают правила подбора: материализованный «Маршрут» обоих
            # пересчитываем после flush (#548).
            route_touched_product_ids.update(key)
            known_pairs.add(key)
            pairs_created += 1
    await db.flush()

    if route_touched_product_ids:
        for product_id in sorted(route_touched_product_ids):
            await refresh_product_route_snapshots(db, product_id)

    await db.commit()
    return {
        "imported": imported,
        "updated": updated,
        "skipped": skipped,
        "pairs_created": pairs_created,
        "errors": errors,
    }


@router.get("/template-excel")
async def catalog_template_excel() -> Response:
    """Скачиваемый шаблон справочника сырья: только заголовки колонок (#63)."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Справочник сырья"
    sheet.append(list(TEMPLATE_HEADERS))
    buffer = BytesIO()
    workbook.save(buffer)
    return Response(
        content=buffer.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="catalog_template.xlsx"'},
    )


async def _pair_partners_by_id(db: AsyncSession) -> dict[int, list[str]]:
    """Партнёры по парам (#146): id артикула → отсортированные SKU партнёров."""
    pairs = (await db.execute(select(ProductPair))).scalars().all()
    skus = dict((await db.execute(select(Product.id, Product.sku))).all())
    partners: dict[int, list[str]] = {}
    for pair in pairs:
        left, right = skus.get(pair.product_a_id), skus.get(pair.product_b_id)
        if left is None or right is None:
            continue
        partners.setdefault(pair.product_a_id, []).append(right)
        partners.setdefault(pair.product_b_id, []).append(left)
    for values in partners.values():
        values.sort()
    return partners


@router.get("/export-excel")
async def export_catalog_excel(db: AsyncSession = Depends(get_db)) -> Response:
    """Выгрузка справочника сырья в Excel в формате импорта (#63).

    Обратная операция к ``/apply-excel``: колонки ровно ``TEMPLATE_HEADERS``
    (11) — «Фото» в выгрузке нет (#177, Q4): фото ведётся отдельным потоком
    (ZIP-импорт / карточка), в рабочем файле колонка остаётся. Выгруженный
    файл правится в Excel и загружается назад без перенастройки колонок.
    """
    products = (
        await db.execute(
            select(Product)
            .options(selectinload(Product.lengths), selectinload(Product.processing_flags))
            .order_by(Product.sku)
        )
    ).scalars().all()
    partners = await _pair_partners_by_id(db)
    # Оси 2D/3D уезжают в те же колонки, что читает импорт: без них выгрузка
    # теряла бы размерность при обратной загрузке файла (#87).
    dimension_values = await _load_dimension_values(db, [product.id for product in products])

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Справочник сырья"
    sheet.append(list(TEMPLATE_HEADERS))
    for product in products:
        length_rows = sorted(product.lengths, key=lambda length: length.length_mm)
        lengths = [length.length_mm for length in length_rows]
        raw_lengths = [length.raw_length_mm for length in length_rows]
        flag_codes = {flag.code for flag in product.processing_flags}
        # Норма без длин (#177, Q2/Q11) хранится legacy-скаляром — при пустых
        # «Длинах» выгружаем её числом, иначе round-trip потерял бы значение.
        quantities_cell = (
            format_quantities_cell(lengths, product.quantity_per_hanger_by_length)
            if lengths
            else product.quantity_per_hanger
        )
        axes = dimension_values.get(product.id, {})
        is_sheet = product.dimension_state in (DimensionState.area, DimensionState.volume)
        sheet.append([
            product.sku,
            product.name,
            product.perimeter_mm,
            product.mount_width_mm,
            # У 2D/3D длина — ось размерности, а не запись реестра длин.
            axes.get("length_mm") if is_sheet else format_lengths_cell(lengths),
            format_raw_lengths_cell(lengths, raw_lengths),
            quantities_cell,
            product.notes,
            "да" if "skip_shot_blast" in flag_codes else "",
            "да" if "is_laminated" in flag_codes else "",
            "; ".join(product.aliases or []),
            "; ".join(partners.get(product.id, [])),
            DIMENSION_STATE_LABELS[product.dimension_state.value],
            axes.get("width_mm"),
            axes.get("thickness_mm"),
            axes.get("height_mm"),
        ])

    buffer = BytesIO()
    workbook.save(buffer)
    return Response(
        content=buffer.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="final_catalog.xlsx"'},
    )
