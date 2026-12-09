"""Справочник значений колонки журнала действий (#541).

Попапер фильтра строился из загруженной страницы: значение с соседней
страницы выглядело несуществующим. Ручка ``/actions/column-values`` отдаёт
различные значения колонки по всей выборке журнала, но без фильтра самой
колонки и без пагинации. Справочник объявлен только у двух колонок с
попапером — «Действие» и «Статус».
"""

from __future__ import annotations

import pytest
from app.models.action_journal import Action, ActionStatus
from app.services.action_journal_service import action_journal_service


async def _seed_actions(session, count: int, *, prefix: str = "type") -> None:
    for index in range(count):
        await action_journal_service.log(
            session,
            action_type=f"{prefix}_{index:03d}",
            ref_id=index,
            actor="Иван",
        )
    await session.commit()


async def _column_values(client, **params) -> dict:
    response = await client.get("/api/actions/column-values", params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_column_values_total_counts_domain_before_limit(client, session) -> None:
    """60 типов при limit=50: total — весь домен, список — срез, обрезка видна."""
    await _seed_actions(session, 60)

    body = await _column_values(client, column="action_type", limit=50)

    assert body["total"] == 60
    assert body["truncated"] is True
    assert len(body["values"]) == 50
    assert body["values"] == sorted(body["values"])
    assert body["values"][0] == "type_000"


@pytest.mark.asyncio
async def test_column_values_ignore_own_filter_but_keep_neighbour(
    client, session
) -> None:
    """Фильтр самой колонки снимается, соседний фильтр журнала — действует."""
    session.add_all(
        [
            Action(action_type="transfer_send", status=ActionStatus.ACTIVE),
            Action(action_type="task_complete", status=ActionStatus.ACTIVE),
            Action(action_type="final_release", status=ActionStatus.REVERSED),
        ]
    )
    await session.commit()

    own = await _column_values(client, column="action_type", action_type="transfer_send")
    assert own["values"] == ["final_release", "task_complete", "transfer_send"]
    assert own["total"] == 3

    neighbour = await _column_values(client, column="action_type", status="reversed")
    assert neighbour["values"] == ["final_release"]
    assert neighbour["total"] == 1


@pytest.mark.asyncio
async def test_column_values_status_ignores_own_filter(client, session) -> None:
    """Статус — та же колонка: собственный фильтр не схлопывает её список."""
    session.add_all(
        [
            Action(action_type="transfer_send", status=ActionStatus.ACTIVE),
            Action(action_type="task_complete", status=ActionStatus.REVERSED),
        ]
    )
    await session.commit()

    body = await _column_values(client, column="status", status="active")

    assert body["values"] == ["active", "reversed"]


@pytest.mark.asyncio
async def test_column_values_reject_unknown_column(client) -> None:
    """У колонки без попапера справочника нет — это 400, а не пустой список."""
    unknown = await client.get(
        "/api/actions/column-values", params={"column": "actor"}
    )
    assert unknown.status_code == 400, unknown.text

    bogus = await client.get("/api/actions/column-values", params={"column": "nope"})
    assert bogus.status_code == 400, bogus.text


@pytest.mark.asyncio
async def test_column_values_limit_contract(client) -> None:
    """Лимит — 1..1000: вне границ 422, а не молчаливая нарезка."""
    too_big = await client.get(
        "/api/actions/column-values",
        params={"column": "status", "limit": 1001},
    )
    assert too_big.status_code == 422, too_big.text

    zero = await client.get(
        "/api/actions/column-values", params={"column": "status", "limit": 0}
    )
    assert zero.status_code == 422, zero.text
