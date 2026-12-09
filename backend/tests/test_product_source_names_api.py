"""API внешних наименований в карточке артикула (#526, спека §6, ADR-0089).

Проверяется публичный контракт HTTP-ручек ``/api/products/{id}/source-names``:
список, добавление, идемпотентность повтора, конфликт ``name_norm`` между
артикулами, удаление и права как у правки карточки. Поведение самого реестра
(нормализация, каскад) уже покрыто ``test_product_source_names.py`` (#523).
"""

from __future__ import annotations

from app.models import Action, Product, ProductType
from app.models.user import UserRole
from app.services.source_names import register_source_name
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers.auth import user_headers


def _product(sku: str) -> Product:
    return Product(
        sku=sku, name=sku, type=ProductType.component, unit="pcs", is_active=True
    )


async def _two_products(session: AsyncSession) -> tuple[Product, Product]:
    first = _product("SRC-API-A")
    second = _product("SRC-API-B")
    session.add_all([first, second])
    await session.flush()
    return first, second


async def test_list_returns_only_names_of_this_product(
    client, session: AsyncSession
) -> None:
    first, second = await _two_products(session)
    await register_source_name(session, first.id, "Уголок 50*50", source="manual")
    await register_source_name(
        session, first.id, "Круглая труба 20 мм", source="1c_osv"
    )
    await register_source_name(session, second.id, "Чужое имя")
    await session.flush()

    response = await client.get(f"/api/products/{first.id}/source-names")

    assert response.status_code == 200, response.text
    body = response.json()
    assert [row["name_raw"] for row in body] == [
        "Уголок 50*50",
        "Круглая труба 20 мм",
    ]
    assert body[0]["name_norm"] == "уголок 50*50"
    assert body[0]["source"] == "manual"
    assert body[1]["source"] == "1c_osv"
    assert body[0]["created_at"] is not None
    assert set(body[0]) == {"id", "name_raw", "name_norm", "source", "created_at"}


async def test_list_of_product_without_names_is_empty(
    client, session: AsyncSession
) -> None:
    product = _product("SRC-API-EMPTY")
    session.add(product)
    await session.flush()

    response = await client.get(f"/api/products/{product.id}/source-names")

    assert response.status_code == 200, response.text
    assert response.json() == []


async def test_create_normalizes_name_and_persists_it(
    client, session: AsyncSession
) -> None:
    product = _product("SRC-API-CREATE")
    session.add(product)
    await session.flush()

    response = await client.post(
        f"/api/products/{product.id}/source-names",
        json={"name": "  Уголок 50×50 3,0  "},
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["name_raw"] == "Уголок 50×50 3,0"
    assert body["name_norm"] == "уголок 50*50 3.0"
    assert body["source"] == "manual"
    assert body["created_at"] is not None
    assert body["id"] > 0

    listed = await client.get(f"/api/products/{product.id}/source-names")
    assert [row["name_raw"] for row in listed.json()] == ["Уголок 50×50 3,0"]

    action = await session.scalar(
        select(Action).where(
            Action.action_type == "product_source_name_added",
            Action.ref_id == product.id,
        )
    )
    assert action is not None


async def test_create_same_name_for_same_product_is_idempotent(
    client, session: AsyncSession
) -> None:
    product = _product("SRC-API-IDEMPOTENT")
    session.add(product)
    await session.flush()

    first = await client.post(
        f"/api/products/{product.id}/source-names", json={"name": "Уголок 50*50"}
    )
    again = await client.post(
        f"/api/products/{product.id}/source-names", json={"name": "уголок 50х50"}
    )

    assert first.status_code == 201, first.text
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"]
    listed = await client.get(f"/api/products/{product.id}/source-names")
    assert len(listed.json()) == 1
    # Повтор — не новое решение: узел журнала один, на создание.
    actions = await session.scalar(
        select(func.count())
        .select_from(Action)
        .where(Action.action_type == "product_source_name_added")
    )
    assert actions == 1


async def test_create_conflicts_with_name_bound_to_another_product(
    client, session: AsyncSession
) -> None:
    first, second = await _two_products(session)
    await register_source_name(session, first.id, "Стык Т-образный 23 мм")
    await session.flush()

    response = await client.post(
        f"/api/products/{second.id}/source-names", json={"name": "стык т-образный 23мм"}
    )

    assert response.status_code == 409, response.text
    listed = await client.get(f"/api/products/{second.id}/source-names")
    assert listed.json() == []
    kept = await client.get(f"/api/products/{first.id}/source-names")
    assert [row["name_norm"] for row in kept.json()] == ["стык т-образный 23мм"]


async def test_create_unknown_product_is_404(client, session: AsyncSession) -> None:
    response = await client.post(
        "/api/products/999999/source-names", json={"name": "Имя"}
    )

    assert response.status_code == 404, response.text


async def test_create_blank_name_is_422(client, session: AsyncSession) -> None:
    product = _product("SRC-API-BLANK")
    session.add(product)
    await session.flush()

    response = await client.post(
        f"/api/products/{product.id}/source-names", json={"name": "   "}
    )

    assert response.status_code == 422, response.text
    listed = await client.get(f"/api/products/{product.id}/source-names")
    assert listed.json() == []


async def test_list_of_unknown_product_is_404(client) -> None:
    response = await client.get("/api/products/999999/source-names")

    assert response.status_code == 404, response.text


async def test_delete_removes_name_and_frees_the_key(
    client, session: AsyncSession
) -> None:
    first, second = await _two_products(session)
    created = await client.post(
        f"/api/products/{first.id}/source-names", json={"name": "Уголок 50*50"}
    )
    row_id = created.json()["id"]

    response = await client.delete(f"/api/products/{first.id}/source-names/{row_id}")

    assert response.status_code == 204, response.text
    assert response.content == b""
    listed = await client.get(f"/api/products/{first.id}/source-names")
    assert listed.json() == []
    action = await session.scalar(
        select(Action).where(
            Action.action_type == "product_source_name_removed",
            Action.ref_id == first.id,
        )
    )
    assert action is not None

    # Ключ освобождён: то же написание можно зарегистрировать за другим артикулом.
    rebound = await client.post(
        f"/api/products/{second.id}/source-names", json={"name": "уголок 50х50"}
    )
    assert rebound.status_code == 201, rebound.text


async def test_delete_of_another_products_name_is_404(
    client, session: AsyncSession
) -> None:
    first, second = await _two_products(session)
    created = await client.post(
        f"/api/products/{first.id}/source-names", json={"name": "Круглая труба 20 мм"}
    )
    row_id = created.json()["id"]

    response = await client.delete(f"/api/products/{second.id}/source-names/{row_id}")

    assert response.status_code == 404, response.text
    kept = await client.get(f"/api/products/{first.id}/source-names")
    assert [row["id"] for row in kept.json()] == [row_id]


async def test_delete_of_unknown_id_is_404(client, session: AsyncSession) -> None:
    product = _product("SRC-API-DEL-404")
    session.add(product)
    await session.flush()

    response = await client.delete(f"/api/products/{product.id}/source-names/999999")

    assert response.status_code == 404, response.text


async def test_viewer_cannot_read_or_change_source_names(
    client, session: AsyncSession
) -> None:
    product = _product("SRC-API-RIGHTS")
    session.add(product)
    await session.flush()
    created = await client.post(
        f"/api/products/{product.id}/source-names", json={"name": "Имя для прав"}
    )
    row_id = created.json()["id"]
    _, headers = await user_headers(session, UserRole.viewer, "source_names_viewer")

    listed = await client.get(
        f"/api/products/{product.id}/source-names", headers=headers
    )
    posted = await client.post(
        f"/api/products/{product.id}/source-names",
        json={"name": "Чужое имя"},
        headers=headers,
    )
    deleted = await client.delete(
        f"/api/products/{product.id}/source-names/{row_id}", headers=headers
    )

    assert listed.status_code == 403, listed.text
    assert posted.status_code == 403, posted.text
    assert deleted.status_code == 403, deleted.text
    kept = await client.get(f"/api/products/{product.id}/source-names")
    assert [row["id"] for row in kept.json()] == [row_id]
