"""Справочник значений колонок склада (#539).

Две ручки повторяют контракт #538: остатки (``/stock/balance/column-values``)
и журнал движений (``/stock/transactions/column-values``). Список попапера
раньше собирался из загруженной страницы, поэтому значение с соседней страницы
выглядело как несуществующее. Значение в списке — ровно то, что печатает
колонка, иначе выбранное значение не сузит выборку.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from app.core.security import create_access_token
from app.models import Product, User, UserRole
from app.seeds.canon.display_data import QUALITY_STATE_LABELS
from app.stock import QualityState, Reason, StockCommand, StockCommandService
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_stock_balances_pagination import (
    _make_location,
    _make_product,
    _make_section_with_operations,
    _seed_balance_with_ops,
)


async def _make_user(session: AsyncSession, name: str = "stock-cv-tester") -> User:
    user = User(
        username=name,
        email=f"{name}@local",
        full_name=name,
        role=UserRole.operator,
        is_active=True,
    )
    session.add(user)
    await session.flush()
    return user


async def _record(
    session: AsyncSession,
    *,
    product_id: int,
    location_id: int,
    user_id: int,
    quantity: str = "10",
    **kwargs,
) -> None:
    await StockCommandService().record(
        session,
        StockCommand(
            product_id=product_id,
            to_location_id=location_id,
            quantity=Decimal(quantity),
            reason=kwargs.pop("reason", Reason.MANUAL_IN),
            created_by=user_id,
            **kwargs,
        ),
    )


async def _seed_balance_rows(
    session: AsyncSession,
    *,
    location_id: int,
    user_id: int,
    count: int,
    sku_prefix: str = "BAL-CV",
) -> list[Product]:
    products: list[Product] = []
    for index in range(count):
        product = await _make_product(session, sku=f"{sku_prefix}-{index:03d}")
        products.append(product)
        await _record(
            session,
            product_id=product.id,
            location_id=location_id,
            user_id=user_id,
        )
    await session.commit()
    return products


async def _balance_column_values(client, **params) -> dict:
    response = await client.get("/api/stock/balance/column-values", params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def _transaction_column_values(client, **params) -> dict:
    response = await client.get("/api/stock/transactions/column-values", params=params)
    assert response.status_code == 200, response.text
    return response.json()


# ─── Остатки ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_balance_column_values_total_counts_before_limit(
    client, session: AsyncSession
):
    """65 различных артикулов при limit=50: total — весь домен, список — срез."""
    user = await _make_user(session)
    client.headers["Authorization"] = f"Bearer {create_access_token(subject=user.email)}"
    location = await _make_location(session, code="BAL-CV-LOC", name="CV Balance")
    await _seed_balance_rows(
        session, location_id=location.id, user_id=user.id, count=65
    )

    body = await _balance_column_values(
        client, column="sku", group_by="article", limit=50
    )

    assert body["total"] == 65
    assert body["truncated"] is True
    assert len(body["values"]) == 50


@pytest.mark.asyncio
async def test_balance_column_values_ignore_own_filter_but_keep_neighbour(
    client, session: AsyncSession
):
    """Свой фильтр колонки отбрасывается, соседний (участок) — действует."""
    user = await _make_user(session, "stock-cv-filter")
    client.headers["Authorization"] = f"Bearer {create_access_token(subject=user.email)}"
    first = await _make_location(session, code="BAL-CV-F1", name="CV Filter One")
    second = await _make_location(session, code="BAL-CV-F2", name="CV Filter Two")
    product_a = await _make_product(session, sku="BAL-CV-FILTER-A")
    product_b = await _make_product(session, sku="BAL-CV-FILTER-B")
    await _record(session, product_id=product_a.id, location_id=first.id, user_id=user.id)
    await _record(session, product_id=product_b.id, location_id=second.id, user_id=user.id)
    await session.commit()

    own = await _balance_column_values(
        client, column="sku", group_by="article", sku="BAL-CV-FILTER-A"
    )
    assert own["values"] == ["BAL-CV-FILTER-A", "BAL-CV-FILTER-B"]

    neighbour = await _balance_column_values(
        client, column="sku", group_by="article", location_id=second.id
    )
    assert neighbour["values"] == ["BAL-CV-FILTER-B"]


@pytest.mark.asyncio
async def test_balance_quantity_follows_group_by(client, session: AsyncSession):
    """«Количество» — сумма артикула или сумма кучи: зависит от ``group_by``."""
    user = await _make_user(session, "stock-cv-qty")
    client.headers["Authorization"] = f"Bearer {create_access_token(subject=user.email)}"
    first = await _make_location(session, code="BAL-CV-Q1", name="CV Qty One")
    second = await _make_location(session, code="BAL-CV-Q2", name="CV Qty Two")
    product = await _make_product(session, sku="BAL-CV-QTY")
    await _record(
        session, product_id=product.id, location_id=first.id, user_id=user.id,
        quantity="4",
    )
    await _record(
        session, product_id=product.id, location_id=second.id, user_id=user.id,
        quantity="6",
    )
    await session.commit()

    article = await _balance_column_values(
        client, column="quantity", group_by="article"
    )
    row = await _balance_column_values(client, column="quantity", group_by="row")

    assert article["values"] == ["10"]
    assert row["values"] == ["4", "6"]


@pytest.mark.asyncio
async def test_balance_operations_use_server_labels(client, session: AsyncSession):
    """Оба пустых состояния операций — подписи, а не общий прочерк."""
    user = await _make_user(session, "stock-cv-ops")
    client.headers["Authorization"] = f"Bearer {create_access_token(subject=user.email)}"
    location = await _make_location(session, code="BAL-CV-OPS", name="CV Ops")
    await _make_section_with_operations(
        session, code="BAL-CV-OPS-SEC", name="CV Ops Section", sort_order=0,
        ops=[("CV_OP", "Полировка", 10)],
    )
    with_ops = await _make_product(session, sku="BAL-CV-OPS-1")
    null_ops = await _make_product(session, sku="BAL-CV-OPS-2")
    empty_ops = await _make_product(session, sku="BAL-CV-OPS-3")
    await _seed_balance_with_ops(
        session, product=with_ops, location_id=location.id, user_id=user.id,
        ops=["CV_OP"],
    )
    await _seed_balance_with_ops(
        session, product=null_ops, location_id=location.id, user_id=user.id, ops=None,
    )
    await _seed_balance_with_ops(
        session, product=empty_ops, location_id=location.id, user_id=user.id, ops=[],
    )

    body = await _balance_column_values(
        client, column="operations", group_by="article"
    )

    assert set(body["values"]) == {
        "Полировка",
        "не зафиксировано",
        "без операций",
    }


@pytest.mark.asyncio
async def test_balance_column_values_quality_labels(client, session: AsyncSession):
    """Качество печатается подписью канона, а не кодом состояния."""
    user = await _make_user(session, "stock-cv-quality")
    client.headers["Authorization"] = f"Bearer {create_access_token(subject=user.email)}"
    location = await _make_location(session, code="BAL-CV-QL", name="CV Quality")
    product = await _make_product(session, sku="BAL-CV-QUALITY")
    await _record(
        session, product_id=product.id, location_id=location.id, user_id=user.id,
        quality_state=QualityState.GOOD,
    )
    await _record(
        session, product_id=product.id, location_id=location.id, user_id=user.id,
        quality_state=QualityState.SCRAP,
    )
    await session.commit()

    body = await _balance_column_values(
        client, column="quality", group_by="article"
    )

    assert set(body["values"]) == {
        QUALITY_STATE_LABELS["good"],
        QUALITY_STATE_LABELS["scrap"],
    }


@pytest.mark.asyncio
async def test_balance_column_values_reject_unknown_column(client):
    response = await client.get(
        "/api/stock/balance/column-values", params={"column": "nope"}
    )
    assert response.status_code == 400, response.text


@pytest.mark.asyncio
async def test_balance_column_values_limit_contract(client):
    too_big = await client.get(
        "/api/stock/balance/column-values",
        params={"column": "sku", "limit": 1001},
    )
    assert too_big.status_code == 422, too_big.text


# ─── Журнал движений ─────────────────────────────────────────────────────────


async def _seed_transactions(
    session: AsyncSession,
    *,
    product_id: int,
    location_id: int,
    user_id: int,
    count: int,
    comment_prefix: str = "tx-cv",
) -> None:
    for index in range(count):
        await _record(
            session,
            product_id=product_id,
            location_id=location_id,
            user_id=user_id,
            quantity="1",
            comment=f"{comment_prefix}-{index:03d}",
        )
    await session.commit()


@pytest.mark.asyncio
async def test_transaction_column_values_total_counts_before_limit(
    client, session: AsyncSession
):
    """60 различных комментариев при limit=50: total — весь домен."""
    user = await _make_user(session, "tx-cv-limit")
    client.headers["Authorization"] = f"Bearer {create_access_token(subject=user.email)}"
    product = await _make_product(session, sku="TX-CV-LIMIT")
    location = await _make_location(session, code="TX-CV-L1", name="CV Tx Limit")
    await _seed_transactions(
        session, product_id=product.id, location_id=location.id,
        user_id=user.id, count=60,
    )

    body = await _transaction_column_values(
        client, column="comment", product_id=product.id, limit=50
    )

    assert body["total"] == 60
    assert body["truncated"] is True
    assert len(body["values"]) == 50


@pytest.mark.asyncio
async def test_transaction_column_values_ignore_own_filter_but_keep_neighbour(
    client, session: AsyncSession
):
    user = await _make_user(session, "tx-cv-filter")
    client.headers["Authorization"] = f"Bearer {create_access_token(subject=user.email)}"
    product = await _make_product(session, sku="TX-CV-FILTER")
    first = await _make_location(session, code="TX-CV-F1", name="CV Tx One")
    second = await _make_location(session, code="TX-CV-F2", name="CV Tx Two")
    await _seed_transactions(
        session, product_id=product.id, location_id=first.id,
        user_id=user.id, count=2, comment_prefix="keep",
    )
    await _seed_transactions(
        session, product_id=product.id, location_id=second.id,
        user_id=user.id, count=1, comment_prefix="other",
    )

    own = await _transaction_column_values(
        client, column="comment", product_id=product.id, comment="keep-000"
    )
    assert own["values"] == ["keep-000", "keep-001", "other-000"]

    neighbour = await _transaction_column_values(
        client, column="comment", product_id=product.id, location_id=second.id
    )
    assert neighbour["values"] == ["other-000"]


@pytest.mark.asyncio
async def test_transaction_reason_values_are_labels(client, session: AsyncSession):
    """Причина печатается подписью канона, импорт остатков — своей подписью."""
    user = await _make_user(session, "tx-cv-reason")
    client.headers["Authorization"] = f"Bearer {create_access_token(subject=user.email)}"
    product = await _make_product(session, sku="TX-CV-REASON")
    location = await _make_location(session, code="TX-CV-R1", name="CV Tx Reason")
    await _record(
        session, product_id=product.id, location_id=location.id, user_id=user.id,
        reason=Reason.MANUAL_IN,
    )
    await _record(
        session, product_id=product.id, location_id=location.id, user_id=user.id,
        source_ref="import_remainders:42",
    )
    await session.commit()

    body = await _transaction_column_values(
        client, column="reason", product_id=product.id
    )

    assert set(body["values"]) == {"Ручной приход", "Импорт остатков"}


@pytest.mark.asyncio
async def test_transaction_quality_values_show_transition(client, session: AsyncSession):
    """Качество печатается переходом «Годный → Брак», когда состояние изменилось."""
    user = await _make_user(session, "tx-cv-quality")
    client.headers["Authorization"] = f"Bearer {create_access_token(subject=user.email)}"
    product = await _make_product(session, sku="TX-CV-QUALITY")
    location = await _make_location(session, code="TX-CV-Q1", name="CV Tx Quality")
    await _record(
        session, product_id=product.id, location_id=location.id, user_id=user.id,
        quality_state=QualityState.GOOD,
    )
    await _record(
        session, product_id=product.id, location_id=location.id, user_id=user.id,
        quality_state=QualityState.GOOD,
        to_quality_state=QualityState.SCRAP,
    )
    await session.commit()

    body = await _transaction_column_values(
        client, column="quality_state", product_id=product.id
    )

    assert set(body["values"]) == {
        QUALITY_STATE_LABELS["good"],
        f"{QUALITY_STATE_LABELS['good']} → {QUALITY_STATE_LABELS['scrap']}",
    }


@pytest.mark.asyncio
async def test_transaction_location_values(client, session: AsyncSession):
    """«Откуда»/«Куда» печатают участок, а отсутствие — прочерком."""
    user = await _make_user(session, "tx-cv-location")
    client.headers["Authorization"] = f"Bearer {create_access_token(subject=user.email)}"
    product = await _make_product(session, sku="TX-CV-LOCATION")
    location = await _make_location(session, code="TX-CV-L1", name="CV Tx Location")
    await _record(session, product_id=product.id, location_id=location.id, user_id=user.id)
    await session.commit()

    to_values = await _transaction_column_values(
        client, column="to_location", product_id=product.id
    )
    from_values = await _transaction_column_values(
        client, column="from_location", product_id=product.id
    )

    assert to_values["values"] == ["CV Tx Location"]
    assert from_values["values"] == ["—"]


@pytest.mark.asyncio
async def test_transaction_column_values_reject_unknown_column(client):
    response = await client.get(
        "/api/stock/transactions/column-values", params={"column": "nope"}
    )
    assert response.status_code == 400, response.text
