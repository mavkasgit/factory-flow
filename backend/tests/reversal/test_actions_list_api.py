"""REST-тесты list-endpoint GET /actions (тикет #117).

Пагинация page/page_size, фильтры action_type/status, сортировка по id desc.
"""
from __future__ import annotations

import pytest
from app.services.action_journal_service import action_journal_service
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _seed(session: AsyncSession) -> None:
    await action_journal_service.log(
        session, action_type="transfer_send", ref_id=101, actor="Иван"
    )
    await action_journal_service.log(
        session, action_type="task_complete", ref_id=202, actor="Мария"
    )
    await action_journal_service.log(
        session, action_type="transfer_send", ref_id=303, actor="Иван"
    )
    await session.commit()


async def test_list_returns_items_with_pagination(
    session: AsyncSession, auth_client
) -> None:
    await _seed(session)
    resp = await auth_client.get("/api/actions")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["total"] >= 3
    assert data["page"] == 1
    # Минимальный размер страницы — 200 (#552): журнал действий пагинируется
    # своей парой page/page_size, и дефолтные 50 строк — тот же «вижу только
    # первые 50», что и у списков с limit.
    assert data["page_size"] == 200
    ids = [item["id"] for item in data["items"]]
    assert ids == sorted(ids, reverse=True)  # сортировка id desc
    first = data["items"][0]
    assert {
        "id",
        "action_type",
        "ref_id",
        "actor",
        "status",
        "depends_on",
        "created_at",
    } <= set(first)


async def test_list_filters_by_type_and_status(
    session: AsyncSession, auth_client
) -> None:
    await _seed(session)
    resp = await auth_client.get("/api/actions", params={"action_type": "transfer_send"})
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert items
    assert all(item["action_type"] == "transfer_send" for item in items)

    resp = await auth_client.get("/api/actions", params={"status": "active"})
    assert resp.status_code == 200, resp.text
    assert all(item["status"] == "active" for item in resp.json()["items"])

    bad = await auth_client.get("/api/actions", params={"status": "bogus"})
    assert bad.status_code == 422


async def test_list_pagination_slices(session: AsyncSession, auth_client) -> None:
    await _seed(session)
    page1 = await auth_client.get("/api/actions", params={"page": 1, "page_size": 2})
    page2 = await auth_client.get("/api/actions", params={"page": 2, "page_size": 2})
    assert page1.status_code == 200 and page2.status_code == 200
    ids1 = [i["id"] for i in page1.json()["items"]]
    assert len(ids1) == 2
    # page вне допустимых значений → 422
    bad = await auth_client.get("/api/actions", params={"page": 0})
    assert bad.status_code == 422


# ─── Сортировка ?sort= (ADR-0034, тикет #541) ─────────────────────────
#
# Порядок строк раньше был жёстко `Action.id.desc()`, и шапка не могла
# пересортировать набор. Тесты ниже проверяют, что сортировка считается по
# всей выборке, а не по загруженной странице: страница возвращает именно тот
# срез отсортированного домена, который на ней должен быть.


async def _seed_actors(session: AsyncSession) -> None:
    """Пять действий: порядок по id обратен порядку по инициатору.

    Так страница не может «случайно» совпасть с ожидаемым порядком: при
    `id DESC` первым идёт «Яков», при `actor ASC` — «Анна».
    """
    for index, actor in enumerate(["Яков", "Анна", "Борис", "Глеб", "Вера"]):
        await action_journal_service.log(
            session, action_type="task_complete", ref_id=index, actor=actor
        )
    await session.commit()


async def test_sort_orders_whole_selection_not_one_page(
    session: AsyncSession, auth_client
) -> None:
    await _seed_actors(session)

    pages = [
        (
            await auth_client.get(
                "/api/actions",
                params={"sort": "actor:asc", "page": page, "page_size": 2},
            )
        ).json()["items"]
        for page in (1, 2, 3)
    ]
    actors = [item["actor"] for page in pages for item in page]

    assert actors == ["Анна", "Борис", "Вера", "Глеб", "Яков"]
    # Домен больше страницы: без серверной сортировки первые две строки были бы
    # самыми новыми («Яков», «Глеб»).
    assert [item["actor"] for item in pages[0]] == ["Анна", "Борис"]

    desc = await auth_client.get(
        "/api/actions", params={"sort": "actor:desc", "page": 1, "page_size": 2}
    )
    assert [item["actor"] for item in desc.json()["items"]] == ["Яков", "Глеб"]


async def test_default_sort_without_param_stays_id_desc(
    session: AsyncSession, auth_client
) -> None:
    await _seed_actors(session)

    default = await auth_client.get("/api/actions", params={"page_size": 2})
    explicit = await auth_client.get(
        "/api/actions", params={"sort": "id:desc", "page_size": 2}
    )

    ids = [item["id"] for item in default.json()["items"]]
    # Первая страница — самые новые записи, как до #541.
    assert ids == sorted(ids, reverse=True)
    assert ids == [item["id"] for item in explicit.json()["items"]]
    assert default.json()["total"] == explicit.json()["total"] == 5


async def test_sort_nullable_fields_put_empty_last(
    session: AsyncSession, auth_client
) -> None:
    """`actor` бывает пустым: пустые значения — в конце при любом направлении."""
    await _seed_actors(session)
    empty = await action_journal_service.log(session, action_type="task_complete")
    await session.commit()

    for order in ("asc", "desc"):
        response = await auth_client.get(
            "/api/actions",
            params={"sort": f"actor:{order}", "page_size": 100},
        )
        assert response.status_code == 200, response.text
        items = response.json()["items"]
        assert items[-1]["id"] == empty.id, order
        assert items[-1]["actor"] is None, order


async def test_sort_rejects_unknown_field_and_order(
    session: AsyncSession, auth_client
) -> None:
    """Неизвестное поле — 400, а не молчаливый фолбэк на дефолт (ADR-0034)."""
    unknown = await auth_client.get("/api/actions", params={"sort": "nope:asc"})
    assert unknown.status_code == 400, unknown.text

    bad_order = await auth_client.get("/api/actions", params={"sort": "actor:pending"})
    assert bad_order.status_code == 400, bad_order.text
