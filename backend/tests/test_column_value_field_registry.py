"""Вторые списки полей справочника обязаны совпадать с таблицей (#537).

У каждой ручки ``…/column-values`` домен колонки объявлен таблицей «колонка →
выражение SQL». Рядом с ней жил второй список — какое поле фильтра снять для
своей колонки. Забытая запись тихо схлопывала попапер к выбранному значению,
а не падала: список и таблица расходились молча. Теперь списки выводятся из
таблиц, а тест держит это свойство, если кто-то вернёт ручное перечисление.
"""

from __future__ import annotations

from app.api.routes.production_plans import (
    _PLAN_COLUMN_VALUE_OWN_FILTERS,
    PLAN_POSITION_COLUMN_VALUE_FIELDS,
)
from app.services.production_planning_rows import (
    _COLUMN_VALUE_FILTER_FIELDS,
    PLANNING_COLUMN_VALUE_FIELDS,
)
from app.stock.api import (
    _BALANCE_COLUMN_VALUE_OWN_FILTERS,
    _BALANCE_COLUMN_VALUE_VALUES,
    _TRANSACTION_COLUMN_VALUE_EXPRESSIONS,
    _TRANSACTION_COLUMN_VALUE_OWN_FILTERS,
    BALANCE_COLUMN_VALUE_FIELDS,
    TRANSACTION_COLUMN_VALUE_FIELDS,
)


def test_planning_rows_second_list_matches_source_table() -> None:
    assert set(_COLUMN_VALUE_FILTER_FIELDS) == set(PLANNING_COLUMN_VALUE_FIELDS)


def test_plan_positions_second_list_covers_every_filtered_column() -> None:
    own = set(_PLAN_COLUMN_VALUE_OWN_FILTERS)
    served = set(PLAN_POSITION_COLUMN_VALUE_FIELDS)
    assert own <= served
    # Единственная колонка без собственного параметра списка — «Строка»:
    # `source_row_number` отдаётся справочником, но не фильтруется списком.
    # Новая колонка без записи увеличит разницу и уронит тест.
    assert served - own == {"source_row_number"}


def test_stock_field_lists_are_derived_from_their_tables() -> None:
    assert frozenset(_BALANCE_COLUMN_VALUE_VALUES) == BALANCE_COLUMN_VALUE_FIELDS
    assert frozenset(
        _TRANSACTION_COLUMN_VALUE_EXPRESSIONS
    ) == TRANSACTION_COLUMN_VALUE_FIELDS
    assert set(_BALANCE_COLUMN_VALUE_OWN_FILTERS) == set(BALANCE_COLUMN_VALUE_FIELDS)
    assert set(_TRANSACTION_COLUMN_VALUE_OWN_FILTERS) == set(
        TRANSACTION_COLUMN_VALUE_FIELDS
    )
