"""Каскад привязки ручного импорта остатков по внешнему наименованию (#524).

Спека: ``docs/specs/external-names-1c.md`` §5, ADR-0089.

Проверяют:
- служебная строка («Итого», пустое наименование) — ``skipped/service_row``,
  а не ``invalid``;
- точный ``name_norm`` из ``product_source_names`` ведёт к артикулу;
- точное уникальное ``products.name`` — следующий шаг, до SKU-каскада;
- неоднозначное имя не привязывается и не подменяет SKU-каскад;
- ``product_1c_skipped`` приоритетнее реестра внешних наименований;
- подсказка (вхождение имени артикула в текст) ничего не привязывает.
"""
from __future__ import annotations

from io import BytesIO

import pytest
from app.models import Product, Product1CSkipped, ProductType
from app.services.source_names import normalize_source_name, register_source_name
from app.stock.import_service import (
    RemainderItem,
    _lookup_products,
    parse_remainders_excel,
)
from openpyxl import Workbook
from sqlalchemy.ext.asyncio import AsyncSession


def _make_excel(rows: list[tuple]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Остатки"
    ws.append(["Артикул", "Количество", "Комментарий"])
    for row in rows:
        ws.append(list(row))
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def _make_product(
    session: AsyncSession,
    sku: str,
    *,
    name: str | None = None,
) -> Product:
    product = Product(
        sku=sku,
        name=name or sku,
        type=ProductType.finished_good,
        unit="pcs",
        is_active=True,
    )
    session.add(product)
    await session.flush()
    return product


async def _bind_source_name(
    session: AsyncSession,
    product: Product,
    name: str,
) -> None:
    await register_source_name(session, product.id, name)


async def _parse_items(content: bytes) -> list[RemainderItem]:
    _sheet, _total, items, _summary = await parse_remainders_excel(content)
    return items


# ─── Служебные строки ─────────────────────────────────────────────────────────


async def test_manual_service_row_is_skipped_not_invalid(
    session: AsyncSession,
) -> None:
    """«Итого» — разобранная строка источника, а не ошибка файла."""
    content = _make_excel([("Итого", 100, ""), ("IMP-SKU", 5, "")])
    _sheet, _total, items, summary = await parse_remainders_excel(content)

    service = items[0]
    assert service.sku == "Итого"
    assert service.status == "skipped"
    assert service.errors == []
    assert service.skip_reason == "service_row"
    assert service.skip_reason_label == "Служебная строка"
    assert items[1].status == "valid"
    assert summary.skipped == 1
    assert summary.invalid == 0


async def test_manual_empty_article_is_error_not_service_row(
    session: AsyncSession,
) -> None:
    """Пустая ячейка «Артикул» — ошибка шаблона, не итоговая строка отчёта.

    ``service_row`` — про строки, которые сами себя называют итогом («Итого»,
    «Всего»). В ручном шаблоне пустой артикул при количестве — пропущенный
    артикул, и прежний контракт импорта оставляет его ``invalid``.
    """
    content = _make_excel([("", 7, "остаток без артикула")])
    _sheet, _total, items, summary = await parse_remainders_excel(content)

    assert items[0].status == "invalid"
    assert items[0].skip_reason is None
    assert summary.invalid == 1
    assert summary.skipped == 0


# ─── Каскад ручного импорта ───────────────────────────────────────────────────


async def test_manual_registry_binds_external_name(session: AsyncSession) -> None:
    """Точное внешнее наименование из реестра ведёт к артикулу."""
    product = await _make_product(session, "У5050", name="Уголок 50х50")
    await _bind_source_name(session, product, "Уголок 50*50 3,0 алюминий")
    items = await _parse_items(
        _make_excel([("Уголок 50*50 3,0 алюминий", 10, "")])
    )

    await _lookup_products(session, items)

    item = items[0]
    assert item.product_id == product.id
    assert item.matched_sku == "У5050"
    assert item.status == "valid"
    assert item.errors == []


@pytest.mark.parametrize(
    ("source_name", "sku"),
    [
        ("Уголок 50*50 3,0 алюминий", "У5050"),
        ("Уголок 12*12*2 3,0", "У1212"),
        ("Круглая труба 20 мм 3,0 алюминий", "Кр.труба 20мм"),
    ],
)
async def test_manual_registry_binds_three_acceptance_names(
    session: AsyncSession,
    source_name: str,
    sku: str,
) -> None:
    """Три имени приёмки находят артикулы и в ручном импорте."""
    product = await _make_product(session, sku)
    await _bind_source_name(session, product, source_name)
    items = await _parse_items(_make_excel([(source_name, 10, "")]))

    await _lookup_products(session, items)

    assert items[0].product_id == product.id
    assert items[0].status == "valid"


async def test_manual_exact_unique_product_name_binds(session: AsyncSession) -> None:
    """Точное уникальное имя артикула — шаг между реестром и SKU-каскадом."""
    product = await _make_product(
        session, "KR-20", name="Круглая труба 20 мм 3,0 алюминий"
    )
    items = await _parse_items(
        _make_excel([("Круглая труба 20 мм 3,0 алюминий", 10, "")])
    )

    await _lookup_products(session, items)

    item = items[0]
    assert item.product_id == product.id
    assert item.status == "valid"
    assert item.warnings == ["Сопоставлено по наименованию"]


async def test_manual_non_unique_product_name_does_not_bind(
    session: AsyncSession,
) -> None:
    """Имя, которое в каталоге не единственно, автоматически не привязывается."""
    await _make_product(session, "DUP-A", name="Повторяющееся имя")
    await _make_product(session, "DUP-B", name="Повторяющееся имя")
    items = await _parse_items(_make_excel([("Повторяющееся имя", 10, "")]))

    await _lookup_products(session, items)

    item = items[0]
    assert item.product_id is None
    assert item.status == "invalid"
    assert any("not found" in error for error in item.errors)


async def test_manual_sku_cascade_still_works(session: AsyncSession) -> None:
    """Существующий SKU-каскад не сломан новыми шагами."""
    product = await _make_product(session, "IMP-SKU")
    items = await _parse_items(_make_excel([("IMP-SKU", 10, "")]))

    await _lookup_products(session, items)

    assert items[0].product_id == product.id
    assert items[0].status == "valid"


async def test_manual_skipped_registry_beats_source_name(
    session: AsyncSession,
) -> None:
    """«Не наше» побеждает реестр внешних наименований, пока запись не снята."""
    product = await _make_product(session, "IMP-SKU")
    source_name = "Упаковка пакет 40*60"
    await _bind_source_name(session, product, source_name)
    session.add(
        Product1CSkipped(
            name_norm=" ".join(source_name.lower().split()),
            reason="not_mes",
            decided_by="test",
        )
    )
    items = await _parse_items(_make_excel([(source_name, 10, "")]))

    await _lookup_products(session, items)

    item = items[0]
    assert item.status == "skipped"
    assert item.product_id is None
    assert item.errors == []
    assert item.skip_reason == "not_mes"


async def test_manual_suggestion_does_not_bind(session: AsyncSession) -> None:
    """Вхождение имени артикула в текст — подсказка, а не авто-привязка."""
    await _make_product(session, "U-50", name="Уголок 50")
    items = await _parse_items(
        _make_excel([("Уголок 50*50 3,0 алюминий", 10, "")])
    )

    await _lookup_products(session, items)

    item = items[0]
    assert item.product_id is None
    assert item.status == "invalid"


async def test_manual_registry_normalization_matches_source(
    session: AsyncSession,
) -> None:
    """Одна нормализация на обе стороны: «х»/«x», NBSP и запятая не мешают."""
    product = await _make_product(session, "U-1212", name="Уголок 12х12")
    await _bind_source_name(session, product, "Уголок 12х12х2 3,0")
    items = await _parse_items(
        _make_excel([("Уголок 12*12*2 3.0", 10, "")])
    )

    assert normalize_source_name("Уголок 12х12х2 3,0") == "уголок 12*12*2 3.0"
    await _lookup_products(session, items)

    assert items[0].product_id == product.id
