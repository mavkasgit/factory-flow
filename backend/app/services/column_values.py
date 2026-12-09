"""Справочник различных значений колонки списка (#538).

Поповер фильтра заполнялся из загруженной страницы, поэтому значение с соседней
страницы выглядело как несуществующее. Сервис берёт уже отфильтрованную выборку
списка и select-выражение колонки, а возвращает домен значений целиком:
``values`` — первые ``limit`` штук, ``total`` — сколько их до нарезки.

Фильтр самой колонки отбрасывает вызывающий: список не должен схлопываться к
уже выбранному значению. Пагинация и сортировка списка сюда не передаются —
они меняют страницу, а не домен.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import ColumnElement, Select
from sqlalchemy.ext.asyncio import AsyncSession

#: Потолок домена: столько значений попавер рисует, остальное — «показаны
#: первые N из M». Один и тот же предел у сервиса и у ручки.
MAX_COLUMN_VALUES_LIMIT = 1000


class UnknownColumnValueField(ValueError):
    """Колонка не объявила справочник значений — это 400, а не пустой список."""


def text_value(value: Any) -> str | None:
    """Текстовое значение колонки; SQL NULL значения не даёт."""
    return None if value is None else str(value)


def empty_text_value(value: Any) -> str:
    """Как ``cellValue`` с ``?? ""``: отсутствие значения печатается пусто."""
    return "" if value is None else str(value)


def quantity_number(value: Any) -> int:
    """Количество в целых штуках — как ``fmtQty`` (``Math.round``).

    Одно правило на печать значения (``quantity_value``) и на разбор значения
    из фильтра: попавер обещает, что выбранное целое найдёт строки, которые
    ячейка печатает этим же целым. Своя округлялка в фильтре разошлась бы с
    подписью на дробных количествах.
    """
    return int(Decimal(value).to_integral_value(rounding=ROUND_HALF_UP))


def quantity_value(value: Any) -> str | None:
    """Количество в целых штуках — как ``fmtQty`` (``Math.round``)."""
    if value is None:
        return None
    return str(quantity_number(value))


def json_value(value: Any) -> str:
    """Габарит в том же виде, что ``JSON.stringify(dimensions ?? null)``."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def rendered_values_payload(
    values: list[str],
    limit: int,
    *,
    numeric: bool = False,
) -> dict:
    """Домен уже отрисованных значений → ``{values, total, truncated}``.

    Нужен спискам, которые считают домен в Python (склад группирует строки
    на чтении): контракт и правило нарезки у них те же, что у SQL-справочника,
    поэтому предел и признак обрезки живут здесь, а не в ручке.
    """
    limit = min(max(limit, 1), MAX_COLUMN_VALUES_LIMIT)
    unique = set(values)
    ordered = sorted(unique, key=Decimal) if numeric else sorted(unique)
    total = len(ordered)
    return {
        "values": ordered[:limit],
        "total": total,
        "truncated": total > limit,
    }


async def get_column_values(
    db: AsyncSession,
    *,
    stmt: Select,
    value_expr: ColumnElement[Any],
    limit: int,
    render: Callable[[Any], str | None] = text_value,
    skip_empty: bool = False,
) -> dict:
    """Различные значения выражения колонки под фильтрами ``stmt``.

    ``render`` приводит значение к тому, что оператор видит в ячейке: одно и
    то же значение может лежать в базе по-разному (SQL NULL и JSON ``null``),
    а в списке это одна строка. Поэтому ``total`` считается уже по
    отрисованным значениям, а не по ``COUNT(DISTINCT)``.

    ``skip_empty`` повторяет объявление колонки: пустая строка — «в строке
    этого нет», а не выбираемое значение.
    """
    limit = min(max(limit, 1), MAX_COLUMN_VALUES_LIMIT)
    distinct_stmt = (
        stmt.with_only_columns(value_expr, maintain_column_froms=True)
        .order_by(None)
        .distinct()
        # «—» (безразмерные) — первой строкой: SQL NULL в Postgres идёт в
        # конец при ASC, а в поповере пустое значение должно быть сверху.
        .order_by(value_expr.nulls_first())
    )
    rows = (await db.execute(distinct_stmt)).scalars().all()

    values: list[str] = []
    seen: set[str] = set()
    for row in rows:
        rendered = render(row)
        if rendered is None or (skip_empty and rendered == ""):
            continue
        if rendered in seen:
            continue
        seen.add(rendered)
        values.append(rendered)

    total = len(values)
    return {
        "values": values[:limit],
        "total": total,
        "truncated": total > limit,
    }
