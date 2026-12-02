"""Фильтр и справочник числовых колонок доски (#547).

Доска отдавала количества только страницей: `clientOnly` на фронте означал,
что и список попавера, и предикат фильтра считались по 50 загруженным строкам,
а строка с соседней страницы выглядела несуществующей. Здесь фильтр количеств
живёт в SQL: он сужает ВЫБОРКУ (``total``), а значения справочника считаются по
всей выборке под фильтрами и не зависят от страницы (ADR-0044).

Инвариант, который сторожат тесты: значение из справочника равно тому, что
печатает ячейка (``fmtQty``, целые штуки), и выбранное значение обязано найти
те же строки — иначе попавер обещает фильтр, которого таблица не применит.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from app.models.internal_plan import SectionPlanLine
from app.models.work_task import WorkTask
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_shopfloor_board_pagination import (
    _seed_board_tasks,
    _setup_two_stage_route,
)

QTY_COLUMNS = (
    "planned_qty",
    "issued_qty",
    "completed_qty",
    "rejected_qty",
    "transferred_qty",
    "remaining",
)


async def _seed_with_quantities(
    session: AsyncSession, *, count: int = 60, sku_prefix: str = "QTY-BOARD"
):
    """Задачи участка, у которых `issued` растёт вместе с индексом строки.

    Дефолтный порядок доски (остаток убыв., затем id) отдаёт первую страницу
    первыми строками — значит значение с индексом ``count - 1`` заведомо
    находится вне страницы при ``limit`` меньше ``count``.
    """
    _, target_section, route, raw_stage, target_stage = await _setup_two_stage_route(
        session
    )
    await _seed_board_tasks(
        session,
        target_section=target_section,
        route=route,
        raw_stage=raw_stage,
        target_stage=target_stage,
        count=count,
        sku_prefix=sku_prefix,
    )
    lines = (
        (
            await session.execute(
                select(SectionPlanLine)
                .where(SectionPlanLine.section_id == target_section.id)
                .order_by(SectionPlanLine.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(lines) == count
    return target_section, lines


@pytest.mark.asyncio
async def test_qty_filter_finds_row_on_another_page(
    auth_client, session: AsyncSession
) -> None:
    """Фильтр сужает выборку, а не видимую страницу.

    ``issued_qty = 57`` у строки с индексом 57: на первой десятке её нет, и
    клиентский предикат по загруженным строкам вернул бы пустую таблицу.
    """
    target_section, lines = await _seed_with_quantities(session)
    for index, line in enumerate(lines):
        line.cached_issued_quantity = Decimal(index)
    await session.commit()

    first_page = (
        await auth_client.get(
            f"/api/shopfloor/sections/{target_section.id}/board",
            params={"limit": 10},
        )
    ).json()
    assert "QTY-BOARD-0057" not in {
        task["product_sku"] for task in first_page["tasks"]
    }

    filtered = await auth_client.get(
        f"/api/shopfloor/sections/{target_section.id}/board",
        params={"issued_qty": 57, "limit": 10},
    )
    assert filtered.status_code == 200, filtered.text
    body = filtered.json()
    assert body["total"] == 1
    assert [task["product_sku"] for task in body["tasks"]] == ["QTY-BOARD-0057"]


@pytest.mark.asyncio
async def test_qty_filter_matches_value_printed_in_cell(
    auth_client, session: AsyncSession
) -> None:
    """Значение из попавера равно подписи ячейки: `fmtQty` округляет до целых.

    Строка с 12.4 в колонке печатает «12», значит значение «12» из справочника
    обязано её найти. Фильтр по сырому 12.4 обещал бы строку, которую список
    не предлагает.
    """
    target_section, lines = await _seed_with_quantities(session)
    lines[0].cached_issued_quantity = Decimal("12.4")
    lines[-1].cached_issued_quantity = Decimal(12)
    await session.commit()

    body = (
        await auth_client.get(
            f"/api/shopfloor/sections/{target_section.id}/board",
            params={"issued_qty": 12},
        )
    ).json()
    assert body["total"] == 2
    assert {task["product_sku"] for task in body["tasks"]} == {
        "QTY-BOARD-0000",
        "QTY-BOARD-0059",
    }

    values = (
        await auth_client.get(
            f"/api/shopfloor/sections/{target_section.id}/board/column-values",
            params={"column": "issued_qty"},
        )
    ).json()
    assert values["values"] == ["0", "12"]


@pytest.mark.asyncio
async def test_qty_column_values_cover_whole_domain_and_narrow_board(
    auth_client, session: AsyncSession
) -> None:
    """Справочник считает домен, а не страницу; каждое значение сужает доску."""
    target_section, lines = await _seed_with_quantities(session)
    for index, line in enumerate(lines):
        line.cached_issued_quantity = Decimal(index)
    await session.commit()

    values = (
        await auth_client.get(
            f"/api/shopfloor/sections/{target_section.id}/board/column-values",
            params={"column": "issued_qty"},
        )
    ).json()
    assert values["truncated"] is False
    assert values["total"] == 60
    # Порядок числовой, а не лексикографический: «10» после «9».
    assert values["values"] == [str(index) for index in range(60)]

    page = (
        await auth_client.get(
            f"/api/shopfloor/sections/{target_section.id}/board",
            params={"limit": 50},
        )
    ).json()
    assert page["total"] == 60
    page_issued = {Decimal(task["cache"]["issued_quantity"]) for task in page["tasks"]}
    assert Decimal(59) not in page_issued, "значение с хвоста выборки попало на страницу"
    assert "59" in values["values"], "справочник потерял значение вне страницы"

    # Значение, которого на странице нет, обязано найти свою строку.
    beyond_page = values["values"][-1]
    narrowed = (
        await auth_client.get(
            f"/api/shopfloor/sections/{target_section.id}/board",
            params={"issued_qty": beyond_page, "limit": 50},
        )
    ).json()
    assert narrowed["total"] == 1
    assert narrowed["tasks"][0]["product_sku"] == "QTY-BOARD-0059"


@pytest.mark.asyncio
async def test_qty_column_values_ignore_own_filter_but_keep_neighbour(
    auth_client, session: AsyncSession
) -> None:
    """Свой фильтр список не схлопывает, соседний — учитывает."""
    target_section, lines = await _seed_with_quantities(session)
    for index, line in enumerate(lines):
        line.cached_issued_quantity = Decimal(index)
        line.cached_completed_quantity = Decimal(index % 2)
    await session.commit()

    own = (
        await auth_client.get(
            f"/api/shopfloor/sections/{target_section.id}/board/column-values",
            params={"column": "issued_qty", "issued_qty": 0},
        )
    ).json()
    assert own["total"] == 60

    neighbour = (
        await auth_client.get(
            f"/api/shopfloor/sections/{target_section.id}/board/column-values",
            params={"column": "issued_qty", "completed_qty": 1},
        )
    ).json()
    assert neighbour["values"] == [str(index) for index in range(1, 60, 2)]


@pytest.mark.asyncio
async def test_planned_qty_filters_task_quantity_not_line_cache(
    auth_client, session: AsyncSession
) -> None:
    """«План» читает `WorkTask.planned_quantity`, а не кэш строки плана.

    Выражение берётся из таблицы сортировки доски; подмена поля на соседнее
    молча вернула бы не те строки.
    """
    target_section, _ = await _seed_with_quantities(session)
    task_id = await session.scalar(
        select(WorkTask.id)
        .where(WorkTask.section_id == target_section.id)
        .order_by(WorkTask.id)
        .limit(1)
    )
    await session.execute(
        update(WorkTask)
        .where(WorkTask.id == task_id)
        .values(planned_quantity=Decimal(7))
    )
    await session.commit()

    body = (
        await auth_client.get(
            f"/api/shopfloor/sections/{target_section.id}/board",
            params={"planned_qty": 7},
        )
    ).json()
    assert body["total"] == 1
    assert body["tasks"][0]["planned_quantity"] == "7.000"


@pytest.mark.asyncio
async def test_remaining_qty_filter_narrows_selection(
    auth_client, session: AsyncSession
) -> None:
    """«Остаток» — серверное имя `remaining` (как в параметре сортировки)."""
    target_section, lines = await _seed_with_quantities(session)
    lines[3].cached_remaining_quantity = Decimal(4)
    await session.commit()

    body = (
        await auth_client.get(
            f"/api/shopfloor/sections/{target_section.id}/board",
            params={"remaining": 4},
        )
    ).json()
    assert body["total"] == 1
    assert body["tasks"][0]["product_sku"] == "QTY-BOARD-0003"


@pytest.mark.asyncio
async def test_qty_filter_rejects_non_numeric_value(auth_client, session: AsyncSession) -> None:
    """Мусор в параметре — 422, а не молчаливо пустая выборка."""
    target_section, _ = await _seed_with_quantities(session, count=1)

    response = await auth_client.get(
        f"/api/shopfloor/sections/{target_section.id}/board",
        params={"issued_qty": "abc"},
    )
    assert response.status_code == 422, response.text


def test_qty_filter_and_label_contract_names_every_numeric_column() -> None:
    """Справочник и фильтр объявляют одну таблицу имён на числовые колонки."""
    from app.services.shopfloor.queries_sections import (
        BOARD_COLUMN_VALUE_FIELDS,
        BOARD_QTY_FILTER_FIELDS,
    )

    assert frozenset(QTY_COLUMNS) == BOARD_QTY_FILTER_FIELDS
    assert BOARD_QTY_FILTER_FIELDS <= BOARD_COLUMN_VALUE_FIELDS
