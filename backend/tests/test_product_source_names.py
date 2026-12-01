"""Реестр внешних наименований 1С (#523, спека external-names-1c §3–4).

Проверяется публичный интерфейс модуля ``app.services.source_names``:

* нормализация — одно правило на строку, остальной текст не трогается;
* служебные строки (``Итого``/``Всего``/пустое имя) распознаются до импорта;
* ``name_norm`` уникален между артикулами, удаление артикула уносит записи
  каскадом (реестр производный от карточки);
* регистрация не переписывает чужую привязку молча, а падает доменной ошибкой;
* подсказки ищут вхождение имени артикула в текст и не выбирают за оператора.
"""
from __future__ import annotations

import pytest
from app.models import Product, ProductSourceName, ProductType, User, UserRole
from app.services.source_names import (
    SourceNameConflictError,
    find_product_by_source_name,
    is_service_row,
    normalize_source_name,
    register_source_name,
    suggest_products,
)
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


def _product(sku: str, name: str | None = None) -> Product:
    return Product(
        sku=sku,
        name=name or sku,
        type=ProductType.component,
        unit="pcs",
        is_active=True,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Регистр и внешние пробелы.
        ("  Уголок 50*50 3,0 АЛЮМИНИЙ  ", "уголок 50*50 3.0 алюминий"),
        # ё → е после lower.
        ("Ёлка ЁЖ", "елка еж"),
        # NBSP → пробел, пробелы схлопываются.
        ("Профиль\u00a050\u00a0\u00a0мм", "профиль 50мм"),
        ("Труба 20   мм 3,0", "труба 20мм 3.0"),
        # Разделители сечения между цифрами: х, x, × → *.
        ("12х12", "12*12"),
        ("12x12", "12*12"),
        ("12×12", "12*12"),
        # Десятичная запятая → точка; запятая в тексте не трогается.
        ("3,0", "3.0"),
        ("серебро, матовый", "серебро, матовый"),
        # Пробел между числом и «мм» убирается.
        ("20 мм", "20мм"),
        ("20мм", "20мм"),
        # Цифры не разбираются на сечение и толщину: ключ цельный.
        ("Уголок 12*12*2 3,0", "уголок 12*12*2 3.0"),
        ("", ""),
    ],
)
def test_normalize_source_name_applies_one_rule_per_example(raw: str, expected: str) -> None:
    assert normalize_source_name(raw) == expected


@pytest.mark.parametrize(
    "name",
    [None, "", "   ", "Итого:", "ИТОГО по складу", "Всего: 12 позиций", "всего"],
)
def test_service_rows_are_skipped_not_matched(name: str | None) -> None:
    assert is_service_row(name) is True


@pytest.mark.parametrize("name", ["Уголок 50*50", "Круглая труба 20 мм", "ЮП-2464-1"])
def test_regular_names_are_not_service_rows(name: str) -> None:
    assert is_service_row(name) is False


async def test_name_norm_is_unique_across_products(session: AsyncSession) -> None:
    first = _product("SRC-UNIQ-A")
    second = _product("SRC-UNIQ-B")
    session.add_all([first, second])
    await session.flush()
    first_id = first.id
    session.add(
        ProductSourceName(
            product_id=first_id,
            name_raw="Профиль 20 мм",
            name_norm=normalize_source_name("Профиль 20 мм"),
        )
    )
    await session.commit()

    session.add(
        ProductSourceName(
            product_id=second.id,
            name_raw="профиль 20мм",
            name_norm=normalize_source_name("профиль 20мм"),
        )
    )
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()

    kept = await session.scalar(
        select(ProductSourceName).where(
            ProductSourceName.name_norm == "профиль 20мм"
        )
    )
    assert kept is not None
    assert kept.product_id == first_id


async def test_deleting_product_cascades_its_source_names(session: AsyncSession) -> None:
    product = _product("SRC-CASCADE")
    session.add(product)
    await session.flush()
    await register_source_name(session, product.id, "Внешнее имя каскада")
    await session.commit()

    await session.delete(product)
    await session.commit()

    left = (
        await session.scalars(
            select(ProductSourceName).where(ProductSourceName.product_id == product.id)
        )
    ).all()
    assert left == []


async def test_register_and_find_source_name(session: AsyncSession) -> None:
    product = _product("SRC-FIND")
    author = User(
        username="source_names_author",
        email="source_names_author@example.com",
        full_name="Автор реестра",
        role=UserRole.planner,
        is_active=True,
    )
    session.add_all([product, author])
    await session.flush()

    row = await register_source_name(
        session,
        product.id,
        "  Круглая труба 20 мм  ",
        source="1c_osv",
        created_by=author.id,
    )

    assert row.id is not None
    assert row.name_raw == "Круглая труба 20 мм"
    assert row.name_norm == "круглая труба 20мм"
    assert row.source == "1c_osv"
    assert row.created_by == author.id
    assert row.created_at is not None

    assert (
        await find_product_by_source_name(session, "КРУГЛАЯ ТРУБА 20ММ")
        == product.id
    )
    assert await find_product_by_source_name(session, "нет такого имени") is None
    assert await find_product_by_source_name(session, "   ") is None


async def test_register_same_name_for_same_product_is_idempotent(
    session: AsyncSession,
) -> None:
    product = _product("SRC-IDEMPOTENT")
    session.add(product)
    await session.flush()

    first = await register_source_name(session, product.id, "Уголок 50*50")
    again = await register_source_name(session, product.id, "уголок 50х50")

    assert again.id == first.id
    count = await session.scalar(
        select(func.count())
        .select_from(ProductSourceName)
        .where(ProductSourceName.product_id == product.id)
    )
    assert count == 1


async def test_register_does_not_silently_rebind_to_another_product(
    session: AsyncSession,
) -> None:
    first = _product("SRC-BIND-A")
    second = _product("SRC-BIND-B")
    session.add_all([first, second])
    await session.flush()
    await register_source_name(session, first.id, "Стык Т-образный 23 мм")

    with pytest.raises(SourceNameConflictError) as caught:
        await register_source_name(session, second.id, "стык т-образный 23мм")

    assert isinstance(caught.value, ValueError)
    assert await find_product_by_source_name(session, "Стык Т-образный 23 мм") == first.id


async def test_register_rejects_empty_name(session: AsyncSession) -> None:
    product = _product("SRC-EMPTY")
    session.add(product)
    await session.flush()

    with pytest.raises(ValueError):
        await register_source_name(session, product.id, "   ")


async def test_suggest_products_matches_name_inside_text(session: AsyncSession) -> None:
    narrow = _product("SRC-SUGGEST-NARROW", "Уголок 50*50")
    wide = _product("SRC-SUGGEST-WIDE", "Уголок 50*50 3,0")
    unrelated = _product("SRC-SUGGEST-OTHER", "Круглая труба 20мм")
    session.add_all([narrow, wide, unrelated])
    await session.flush()

    found = await suggest_products(session, "Уголок 50×50 3,0 алюминий")
    ids = [product.id for product in found]

    assert narrow.id in ids
    assert wide.id in ids
    assert unrelated.id not in ids
    # Подсказка без автовыбора: длинное (более точное) имя идёт первым.
    assert ids.index(wide.id) < ids.index(narrow.id)

    assert await suggest_products(session, "") == []
    assert len(await suggest_products(session, "Уголок 50×50", limit=1)) == 1
