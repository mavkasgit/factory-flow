"""Внешние наименования 1С: нормализация, реестр и общий шаг каскада (#523).

Спека: ``docs/specs/external-names-1c.md`` §3–§5, ADR-0089.

Один модуль владеет ключом сопоставления «как называет источник → артикул»:
нормализацией (спека §4), реестром, реестром исключений и точным именем
каталога. Импорт (ручной и ОСВ) зовёт :class:`ExternalNameMatcher`, а не
сравнивает строки своими правилами: одна функция — один результат на обе
стороны сравнения. ``Product.aliases`` здесь не читаются — по ADR-0073 это
эквивалентность пула, а не написание.

Авто-привязка — только точное совпадение ``name_norm``. Подсказки
(``suggest_products``) — вхождение нормализованного ``products.name`` в
нормализованный текст; они ничего не выбирают за оператора.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import Product, ProductSourceName
from app.models.product_1c_skipped import Product1CSkipped
from app.services.import_normalization import (
    canonicalize_1c_code,
    canonicalize_1c_code_sql,
)

#: Откуда взялась привязка: выгрузка ОСВ, ручной импорт/карточка, миграция
#: ``Product.aliases`` (спека §3). Строка — аудит, а не ключ.
SourceNameOrigin = Literal["1c_osv", "manual", "migrated_alias"]

SOURCE_1C_OSV: SourceNameOrigin = "1c_osv"
SOURCE_MANUAL: SourceNameOrigin = "manual"

#: Неразрывный пробел из выгрузок 1С/Excel.
_NBSP = "\u00a0"
_SPACES_RE = re.compile(r"\s+")
#: Разделитель сечения между цифрами: кириллическая «х», латинская «x», «×».
_SECTION_SEPARATOR_RE = re.compile(r"(?<=\d)[хx×](?=\d)")
#: Десятичная запятая — только между цифрами, запятая в тексте не трогается.
_DECIMAL_COMMA_RE = re.compile(r"(?<=\d),(?=\d)")
#: Пробел между числом и «мм»: «20 мм» и «20мм» — один ключ.
_MM_SPACE_RE = re.compile(r"(?<=\d) мм")

# SQL-двойники правил выше. У PostgreSQL нет lookbehind, поэтому цифра перед
# разделителем входит в шаблон, а цифра после — в lookahead: соседний разряд
# не съедается и цепочка «1х2х3» нормализуется одним проходом.
_SQL_SECTION_SEPARATOR_RE = r"([0-9])[хx×](?=[0-9])"
_SQL_DECIMAL_COMMA_RE = r"([0-9]),(?=[0-9])"
_SQL_MM_SPACE_RE = r"([0-9]) мм"

#: Начала служебных строк: «Итого», «Всего» (после нормализации — в нижнем).
_SERVICE_ROW_PREFIXES = ("итог", "всего")

#: Подпись «сопоставлено по имени карточки» — общая для ручного и ОСВ.
EXACT_NAME_WARNING = "Сопоставлено по наименованию"


def normalize_source_name(raw: str | None) -> str:
    """Нормализованный ключ внешнего наименования (спека §4).

    ``strip`` + ``lower``, ``ё → е``; NBSP → пробел и схлопывание пробелов;
    ``х``/``x``/``×`` между цифрами → ``*``; десятичная запятая → точка;
    пробел между числом и «мм» убирается. Остальной текст не меняется:
    цифры не разбираются на сечение, толщину и длину.
    """
    text = (raw or "").strip().lower().replace("ё", "е")
    text = text.replace(_NBSP, " ")
    text = _SPACES_RE.sub(" ", text)
    text = _SECTION_SEPARATOR_RE.sub("*", text)
    text = _DECIMAL_COMMA_RE.sub(".", text)
    text = _MM_SPACE_RE.sub("мм", text)
    return text.strip()


def normalize_source_name_sql(column):
    """SQL-двойник :func:`normalize_source_name` для колонки PostgreSQL.

    Один двойник на обе стороны сравнения: им нормализуются ``products.name``
    и ``product_1c_skipped.name_norm`` в запросе, поэтому «Круглая труба
    20 мм» и «Круглая труба 20мм» — один ключ и в SQL, и в Python.
    """
    text = func.replace(func.lower(column), "ё", "е")
    text = func.replace(text, _NBSP, " ")
    text = func.regexp_replace(text, r"\s+", " ", "g")
    text = func.trim(text)
    text = func.regexp_replace(
        text, _SQL_SECTION_SEPARATOR_RE, r"\1*", "g"
    )
    text = func.regexp_replace(text, _SQL_DECIMAL_COMMA_RE, r"\1.", "g")
    text = func.regexp_replace(text, _SQL_MM_SPACE_RE, r"\1мм", "g")
    return text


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


@dataclass(frozen=True, slots=True)
class SkippedRegistry:
    """Реестр исключений ``product_1c_skipped`` в ключах импорта.

    Код первичен, имя — запасной ключ: код стабилен, имя ловит позицию, у
    которой в 1С сменился код. ``name_norm`` хранится в форме, какой его
    записали (исторически — без правил §4), поэтому и запрос, и ключи
    строятся через :func:`normalize_source_name_sql` /
    :func:`normalize_source_name`.
    """

    by_code: dict[str, Product1CSkipped]
    by_name: dict[str, Product1CSkipped]

    def match(
        self, *, name: str | None, code: str | None = None
    ) -> Product1CSkipped | None:
        canonical = canonicalize_1c_code(code)
        if canonical is not None:
            entry = self.by_code.get(canonical)
            if entry is not None:
                return entry
        normalized = normalize_source_name(name)
        if not normalized:
            return None
        return self.by_name.get(normalized)


async def load_skipped_registry(
    db: AsyncSession,
    *,
    names: Iterable[str | None] = (),
    codes: Iterable[str | None] = (),
) -> SkippedRegistry:
    """Реестр исключений только по ключам строк, которые могут совпасть.

    Полная выгрузка реестра на каждом предпросмотре росла бы вместе с ним, а
    строки файла дают точный набор кодов и имён. Записи читаются одним
    запросом и индексируются нормализованными ключами — второй загрузчик
    реестра не нужен ни ручному импорту, ни ОСВ.
    """
    normalized_names = {
        norm for name in names if (norm := normalize_source_name(name))
    }
    canonical_codes = {
        canonical
        for code in codes
        if (canonical := canonicalize_1c_code(code))
    }
    conditions = []
    if canonical_codes:
        conditions.append(
            canonicalize_1c_code_sql(Product1CSkipped.code).in_(canonical_codes)
        )
    if normalized_names:
        conditions.append(
            normalize_source_name_sql(Product1CSkipped.name_norm).in_(
                normalized_names
            )
        )
    if not conditions:
        return SkippedRegistry(by_code={}, by_name={})

    rows = (
        await db.scalars(select(Product1CSkipped).where(or_(*conditions)))
    ).all()
    by_code: dict[str, Product1CSkipped] = {}
    by_name: dict[str, Product1CSkipped] = {}
    for row in rows:
        canonical = canonicalize_1c_code(row.code)
        if canonical is not None:
            by_code[canonical] = row
        if row.name_norm:
            by_name[normalize_source_name(row.name_norm)] = row
    return SkippedRegistry(by_code=by_code, by_name=by_name)


async def load_registry_products(
    db: AsyncSession,
    names: Iterable[str | None],
) -> dict[str, int]:
    """``name_norm`` из реестра внешних наименований → ``product_id``.

    Ключ строится нормализацией §4 (``normalize_source_name``), а не
    локальным правилом: одна функция — один результат на обе стороны.
    """
    normalized = {
        norm for name in names if (norm := normalize_source_name(name))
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


async def load_products_by_exact_name(
    db: AsyncSession,
    names: Iterable[str | None],
) -> dict[str, list[Product]]:
    """Артикулы с точным (нормализованным) именем, сгруппированные по имени.

    Ключ строится той же нормализацией §4, что и реестр: «Круглая труба
    20 мм» и «Круглая труба 20мм» — одно имя. SQL-двойник отбирает кандидатов,
    Python-функция задаёт ключ — второго правила нет.
    """
    normalized = {
        norm for name in names if (norm := normalize_source_name(name))
    }
    if not normalized:
        return {}
    rows = (
        await db.execute(
            select(Product).where(
                normalize_source_name_sql(Product.name).in_(normalized)
            )
        )
    ).scalars()
    by_name: dict[str, list[Product]] = {}
    for product in rows:
        by_name.setdefault(normalize_source_name(product.name), []).append(product)
    return by_name


def normalize_conflict_label(sku: str | None, product_id: int) -> str:
    """Как назвать артикул в операторском тексте: SKU, а не внутренний id."""
    return sku or f"id={product_id}"


@dataclass(frozen=True, slots=True)
class RegistryMatch:
    """Результат шага «name_norm реестра → артикул»."""

    product_id: int | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ExactNameMatch:
    """Результат шага «точное ``products.name``»."""

    product_id: int | None = None
    ambiguous_ids: tuple[int, ...] = ()
    warning: str | None = None


class ExternalNameMatcher:
    """Общий шаг каскада «внешнее наименование → артикул» (§5).

    Ручной и ОСВ импорт зовут одни методы в своём порядке: реестр исключений
    первым, затем реестр внешних наименований с проверкой конфликта кода,
    затем точное имя каталога. Загрузка — батчевая, один раз на импорт;
    порядок шагов остаётся за вызывающим, потому что ОСВ ставит код 1С между
    реестром и точным именем, а ручной шаблон — SKU-каскад.
    """

    __slots__ = (
        "_db",
        "_names",
        "_registry",
        "_skipped",
        "_group_key",
        "_sku_of",
        "_exact",
    )

    def __init__(
        self,
        db: AsyncSession,
        *,
        names: Iterable[str | None],
        registry: Mapping[str, int],
        skipped: SkippedRegistry,
        group_key: Callable[[int], int] | None = None,
        sku_of: Callable[[int], str] | None = None,
    ) -> None:
        self._db = db
        self._names = [name for name in names if name]
        self._registry = registry
        self._skipped = skipped
        self._group_key = group_key or (lambda product_id: product_id)
        self._sku_of = sku_of or (lambda product_id: str(product_id))
        self._exact: dict[str, tuple[int, ...]] | None = None

    @classmethod
    async def load(
        cls,
        db: AsyncSession,
        *,
        names: Iterable[str | None],
        codes: Iterable[str | None] = (),
        group_key: Callable[[int], int] | None = None,
        sku_of: Callable[[int], str] | None = None,
    ) -> ExternalNameMatcher:
        names = list(names)
        registry = await load_registry_products(db, names)
        skipped = await load_skipped_registry(db, names=names, codes=codes)
        return cls(
            db,
            names=names,
            registry=registry,
            skipped=skipped,
            group_key=group_key,
            sku_of=sku_of,
        )

    def skipped_match(
        self, *, name: str | None, code: str | None = None
    ) -> Product1CSkipped | None:
        """«Не наше» побеждает любые матчи, пока запись не снята явно."""
        return self._skipped.match(name=name, code=code)

    def registry_match(
        self,
        *,
        name: str | None,
        code: str | None = None,
        code_product_id: int | None = None,
    ) -> RegistryMatch | None:
        """Точный ``name_norm`` реестра; расхождение с кодом 1С — ошибка."""
        product_id = self._registry.get(normalize_source_name(name))
        if product_id is None:
            return None
        if (
            code_product_id is not None
            and self._group_key(code_product_id) != self._group_key(product_id)
        ):
            return RegistryMatch(
                error=(
                    f"Код {code} привязан к {self._sku_of(code_product_id)}, "
                    f"наименование — к {self._sku_of(product_id)}: "
                    "выберите артикул вручную"
                )
            )
        return RegistryMatch(product_id=product_id)

    async def exact_match(self, name: str | None) -> ExactNameMatch | None:
        """Точное имя каталога; единственное — привязка, несколько — кандидаты."""
        if self._exact is None:
            by_name = await load_products_by_exact_name(self._db, self._names)
            self._exact = {
                key: tuple(product.id for product in products)
                for key, products in by_name.items()
            }
        ids = self._exact.get(normalize_source_name(name), ())
        if not ids:
            return None
        if len(ids) == 1:
            return ExactNameMatch(product_id=ids[0], warning=EXACT_NAME_WARNING)
        return ExactNameMatch(ambiguous_ids=ids)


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


async def ensure_source_name(
    db: AsyncSession,
    product_id: int,
    name: str,
    *,
    source: SourceNameOrigin = SOURCE_MANUAL,
    created_by: int | None = None,
) -> tuple[ProductSourceName, bool]:
    """Зарегистрировать наименование; вернуть ``(строка, создана_ли)``.

    Повтор того же наименования за тем же артикулом идемпотентен: возвращается
    существующая строка и ``False``. Другой артикул на тот же ``name_norm`` —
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
            sku = await db.scalar(
                select(Product.sku).where(Product.id == existing.product_id)
            )
            label = normalize_conflict_label(sku, existing.product_id)
            raise SourceNameConflictError(
                f"Наименование {name!r} уже привязано к артикулу {label}; "
                "перепривязка — отдельное действие"
            )
        return existing, False

    row = ProductSourceName(
        product_id=product_id,
        name_raw=name.strip(),
        name_norm=normalized,
        source=source,
        created_by=created_by,
    )
    db.add(row)
    await db.flush()
    return row, True


async def register_source_name(
    db: AsyncSession,
    product_id: int,
    name: str,
    *,
    source: SourceNameOrigin = SOURCE_MANUAL,
    created_by: int | None = None,
) -> ProductSourceName:
    """:func:`ensure_source_name` без признака создания."""
    row, _ = await ensure_source_name(
        db, product_id, name, source=source, created_by=created_by
    )
    return row


async def suggest_products(
    db: AsyncSession, text: str, *, limit: int = 10
) -> list[Product]:
    """Подсказки оператору: имена артикулов, входящие в нормализованный текст.

    Возвращает не больше ``limit`` карточек, сначала более длинные (точные)
    имена. Фильтр — тот же предикат ``strpos(text, name)``, что и в Python,
    но выполняется в SQL: каталог целиком в память не тянется, и на каждый
    ввод нормализуются только кандидаты, которые уже прошли отбор.
    """
    normalized_text = normalize_source_name(text)
    if not normalized_text or limit <= 0:
        return []

    normalized_name = normalize_source_name_sql(Product.name)
    rows = (
        await db.scalars(
            select(Product)
            .where(
                normalized_name != "",
                func.strpos(normalized_text, normalized_name) > 0,
            )
            .order_by(func.length(normalized_name).desc(), Product.id)
            .limit(limit)
        )
    ).all()
    return list(rows)


__all__ = [
    "EXACT_NAME_WARNING",
    "SOURCE_1C_OSV",
    "SOURCE_MANUAL",
    "ExactNameMatch",
    "ExternalNameMatcher",
    "RegistryMatch",
    "SkippedRegistry",
    "SourceNameConflictError",
    "SourceNameOrigin",
    "ensure_source_name",
    "find_product_by_source_name",
    "is_service_row",
    "load_products_by_exact_name",
    "load_registry_products",
    "load_skipped_registry",
    "normalize_source_name",
    "normalize_source_name_sql",
    "register_source_name",
    "source_name_from_row",
    "suggest_products",
]
