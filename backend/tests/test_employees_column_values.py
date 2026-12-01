"""Справочник значений колонки списка сотрудников (#540).

Попапер «Подразделение» строился из загруженной страницы: при ``limit=50``
подразделения с соседней страницы выглядели несуществующими. Ручка
``/employees/column-values`` отдаёт различные значения колонки под фильтрами
списка, но без фильтра самой колонки и без пагинации.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.models.hrms_employee import HrmsEmployee

SYNCED_AT = datetime(2026, 12, 1, tzinfo=UTC)


async def _seed_departments(session, count: int, *, prefix: str = "Цех") -> None:
    """Сотрудники с различными подразделениями — домен больше страницы."""
    session.add_all(
        [
            HrmsEmployee(
                hrms_id=index + 1,
                name=f"Работник {index:04d}",
                department=f"{prefix}-{index:04d}",
                synced_at=SYNCED_AT,
            )
            for index in range(count)
        ]
    )
    await session.commit()


async def _column_values(client, **params) -> dict:
    response = await client.get("/api/employees/column-values", params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_column_values_total_counts_before_limit(auth_client, session) -> None:
    """78 подразделений при limit=50: total — весь домен, список — срез."""
    await _seed_departments(session, 78)

    body = await _column_values(auth_client, column="department", limit=50)

    assert body["total"] == 78
    assert body["truncated"] is True
    assert len(body["values"]) == 50
    assert body["values"] == sorted(body["values"])


@pytest.mark.asyncio
async def test_column_values_ignore_own_filter_but_keep_search(auth_client, session) -> None:
    """Фильтр самой колонки отбрасывается, поиск списка — действует."""
    await _seed_departments(session, 3)

    own = await _column_values(
        auth_client, column="department", department="Цех-0000"
    )
    assert own["values"] == ["Цех-0000", "Цех-0001", "Цех-0002"]
    assert own["total"] == 3
    assert own["truncated"] is False

    searched = await _column_values(
        auth_client, column="department", search="Работник 0001"
    )
    assert searched["values"] == ["Цех-0001"]
    assert searched["total"] == 1


@pytest.mark.asyncio
async def test_column_values_print_missing_department_like_cell_value(
    auth_client, session
) -> None:
    """Сотрудник без подразделения печатается «—» — тем же значением и в списке."""
    session.add(
        HrmsEmployee(hrms_id=1, name="Без отдела", department=None, synced_at=SYNCED_AT)
    )
    session.add(
        HrmsEmployee(hrms_id=2, name="Из цеха", department="Цех", synced_at=SYNCED_AT)
    )
    await session.commit()

    body = await _column_values(auth_client, column="department")

    assert set(body["values"]) == {"—", "Цех"}


@pytest.mark.asyncio
async def test_column_values_match_list_cell_values(auth_client, session) -> None:
    """Инвариант: значение в списке = то, что печатает `ColumnSpec.cellValue`."""
    await _seed_departments(session, 3)
    session.add(
        HrmsEmployee(hrms_id=99, name="Без отдела", department=None, synced_at=SYNCED_AT)
    )
    await session.commit()

    rows = (await auth_client.get("/api/employees", params={"limit": 500})).json()[
        "employees"
    ]
    printed = {row["department"] or "—" for row in rows}

    body = await _column_values(auth_client, column="department")

    assert set(body["values"]) == printed


@pytest.mark.asyncio
async def test_column_values_reject_column_without_popover(auth_client) -> None:
    """Колонка без попапера справочник не отдаёт: 400, а не пустой список.

    Поля сортировки (`name`, `position`, …) сервер знает, но фильтра у них нет
    (ADR-0038 §4) — попапера тоже.
    """
    response = await auth_client.get(
        "/api/employees/column-values", params={"column": "name"}
    )
    assert response.status_code == 400, response.text


@pytest.mark.asyncio
async def test_column_values_limit_contract(auth_client) -> None:
    """Лимит — 1..1000: вне границ 422, а не молчаливая нарезка."""
    too_big = await auth_client.get(
        "/api/employees/column-values",
        params={"column": "department", "limit": 1001},
    )
    assert too_big.status_code == 422, too_big.text

    zero = await auth_client.get(
        "/api/employees/column-values", params={"column": "department", "limit": 0}
    )
    assert zero.status_code == 422, zero.text
