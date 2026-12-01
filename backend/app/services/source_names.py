"""Внешние наименования 1С: нормализация и реестр (#523, ADR-0089).

Один модуль владеет ключом сопоставления «как называет источник → артикул»:
нормализацией (спека ``external-names-1c`` §4), поиском и регистрацией.
Импорт (ручной и ОСВ) обязан звать эти функции, а не сравнивать ``aliases``
или строки своими правилами: одна функция — один результат на обе стороны
сравнения.

Авто-привязка — только точное совпадение ``name_norm``. Подсказки
(``suggest_products``) — вхождение нормализованного ``products.name`` в
нормализованный текст; они ничего не выбирают за оператора.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import Product, ProductSourceName
from app.services.import_normalization import canonicalize_1c_code

#: Неразрывный пробел из выгрузок 1С/Excel.
_NBSP = "\u00a0"
_SPACES_RE = re.compile(r"\s+")
#: Разделитель сечения между цифрами: кириллическая «х», латинская «x», «×».
_SECTION_SEPARATOR_RE = re.compile(r"(?<=\d)[хx×](?=\d)")
#: Десятичная запятая — только между цифрами, запятая в тексте не трогается.
_DECIMAL_COMMA_RE = re.compile(r"(?<=\d),(?=\d)")
#: Пробел между числом и «мм»: «20 мм» и «20мм» — один ключ.
_MM_SPACE_RE = re.compile(r"(?<=\d) мм")

#: Начала служебных строк: «Итого», «Всего» (после нормализации — в нижнем).
_SERVICE_ROW_PREFIXES = ("итог", "всего")


def normalize_source_name(raw: str) -> str:
    """Нормализованный ключ внешнего наименования (спека §4).

    ``strip`` + ``lower``, ``ё → е``; NBSP → пробел и схлопывание пробелов;
    ``х``/``x``/``×`` между цифрами → ``*``; десятичная запятая → точка;
    пробел между числом и «мм» убирается. Остальной текст не меняется:
    цифры не разбираются на сечение, толщину и длину.
    """
    text = raw.strip().lower().replace("ё", "е")
    text = text.replace(_NBSP, " ")
    text = _SPACES_RE.sub(" ", text)
    text = _SECTION_SEPARATOR_RE.sub("*", text)
    text = _DECIMAL_COMMA_RE.sub(".", text)
    text = _MM_SPACE_RE.sub("мм", text)
    return text.strip()


def is_service_row(name: str | None) -> bool:
    """Служебная строка источника: пустое имя, «Итого…», «Всего…»."""
    if name is None:
        return True
    normalized = normalize_source_name(name)
    if not normalized:
        return True
    return normalized.startswith(_SERVICE_ROW_PREFIXES)


def source_name_from_row(
    *,
    sku: str | None,
    source_code: str | None,
    raw_values: list[str] | None,
) -> str:
    """Как источник назвал позицию строки истории импорта (#525).

    Ручной шаблон (кода 1С нет): наименование источника — ячейка «Артикул»,
    история хранит её в ``sku``. ОСВ 1С: «Артикул» в истории — найденный
    артикул, а исходный текст лежит только в ``raw_values``; имя стоит сразу
    за кодом номенклатуры — той же соседней колонкой, по которой шапку
    находит ``detect_1c_osv``. Код сравнивается канонической формой
    (:func:`canonicalize_1c_code`): ведущие нули и Excel-хвост ``.0`` не
    делают ячейку другой.

    Возвращает пустую строку, когда имени в строке нет: дальше привязывать
    нечего, и вызывающий обязан отказать, а не угадывать.
    """
    if source_code is None:
        return (sku or "").strip()

    raw = [str(cell).strip() if cell is not None else "" for cell in (raw_values or [])]
    canonical = canonicalize_1c_code(source_code)
    if canonical is None:
        return ""
    for index, cell in enumerate(raw):
        if canonicalize_1c_code(cell) != canonical:
            continue
        for candidate in raw[index + 1 :]:
            if candidate:
                return candidate
        break
    return ""


class SourceNameConflictError(ValueError):
    """Наименование уже привязано к другому артикулу.

    Перепривязка — явное действие оператора (удалить запись и создать новую),
    а не молчаливая замена: иначе одна выгрузка переписывает решение человека.
    """


async def find_product_by_source_name(db: AsyncSession, name: str) -> int | None:
    """Артикул по точному нормализованному наименованию или ``None``."""
    normalized = normalize_source_name(name)
    if not normalized:
        return None
    return await db.scalar(
        select(ProductSourceName.product_id).where(
            ProductSourceName.name_norm == normalized
        )
    )


async def register_source_name(
    db: AsyncSession,
    product_id: int,
    name: str,
    *,
    source: str = "manual",
    created_by: int | None = None,
) -> ProductSourceName:
    """Зарегистрировать внешнее наименование за артикулом.

    Повтор того же наименования за тем же артикулом идемпотентен: возвращается
    существующая строка. Другой артикул на тот же ``name_norm`` —
    :class:`SourceNameConflictError`; ключ не переписывается.
    """
    normalized = normalize_source_name(name)
    if not normalized:
        raise ValueError("Внешнее наименование пустое: привязывать нечего")

    existing = await db.scalar(
        select(ProductSourceName).where(ProductSourceName.name_norm == normalized)
    )
    if existing is not None:
        if existing.product_id != product_id:
            raise SourceNameConflictError(
                f"Наименование {name!r} уже привязано к артикулу "
                f"{existing.product_id}; перепривязка — отдельное действие"
            )
        return existing

    row = ProductSourceName(
        product_id=product_id,
        name_raw=name.strip(),
        name_norm=normalized,
        source=source,
        created_by=created_by,
    )
    db.add(row)
    await db.flush()
    return row


async def suggest_products(
    db: AsyncSession, text: str, *, limit: int = 10
) -> list[Product]:
    """Подсказки оператору: имена артикулов, входящие в нормализованный текст.

    Возвращает не больше ``limit`` карточек, сначала более длинные (точные)
    имена. Ничего не привязывает и не выбирает: решение за оператором.
    """
    normalized_text = normalize_source_name(text)
    if not normalized_text or limit <= 0:
        return []

    products = (await db.scalars(select(Product))).all()
    matches: list[tuple[int, Product]] = []
    for product in products:
        normalized_name = normalize_source_name(product.name or "")
        if normalized_name and normalized_name in normalized_text:
            matches.append((len(normalized_name), product))

    matches.sort(key=lambda item: (-item[0], item[1].id))
    return [product for _, product in matches[:limit]]


__all__ = [
    "SourceNameConflictError",
    "find_product_by_source_name",
    "is_service_row",
    "normalize_source_name",
    "register_source_name",
    "source_name_from_row",
    "suggest_products",
]
