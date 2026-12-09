"""Бэкенд-дефолт страницы — 200 строк (#552).

Клиент может не прислать `limit` (своя ручка, curl, новая страница): список
обязан отдать осмысленную страницу, а не 50. Плюс потолки всех пагинируемых
ручек принимают `limit=200` — это нижняя граница выбора размера на фронте.

Проверяются обе стороны: дефолт на данных больше страницы (`total` и `limit`
в ответе видны) и граница на каждой ручке, где дефолт был 50.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from app.models.audit_log import AuditLog
from app.models.product import Product, ProductType
from app.models.production_plan import (
    PlanPosition,
    PlanPositionStatus,
    PlanPositionValidationStatus,
    PlanSourceType,
    ProductionPlan,
    ProductionPlanStatus,
)
from app.models.section import Section
from sqlalchemy.ext.asyncio import AsyncSession

PAGE = 200
MORE_THAN_PAGE = 250


async def _make_section(session: AsyncSession) -> Section:
    section = Section(code="PAGE-552", name="Страница 552", type="production", is_active=True)
    session.add(section)
    await session.flush()
    return section


async def _seed_positions(session: AsyncSession, count: int) -> ProductionPlan:
    plan = ProductionPlan(
        plan_no="PAGE-552",
        name="План страницы 552",
        status=ProductionPlanStatus.draft,
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 30),
    )
    product = Product(
        sku="PAGE-552-PRODUCT",
        name="Артикул страницы",
        type=ProductType.finished_good,
        unit="pcs",
        is_active=True,
    )
    session.add_all([plan, product])
    await session.flush()
    session.add_all(
        [
            PlanPosition(
                production_plan_id=plan.id,
                product_id=product.id,
                source_type=PlanSourceType.manual,
                source_sku=f"PAGE-552-{index}",
                source_name=f"Позиция {index}",
                quantity=Decimal(1),
                source_payload={},
                status=PlanPositionStatus.draft,
                validation_status=PlanPositionValidationStatus.valid,
                validation_errors=[],
                period_start=plan.period_start,
                period_end=plan.period_end,
                has_pack_ops=False,
                source_row_number=index,
            )
            for index in range(1, count + 1)
        ]
    )
    await session.commit()
    return plan


@pytest.mark.asyncio
async def test_list_without_limit_returns_200_rows_and_reports_limit(
    auth_client, session: AsyncSession
) -> None:
    """Без `limit` список отдаёт страницу 200 и говорит об этом в ответе."""
    await _seed_positions(session, MORE_THAN_PAGE)

    response = await auth_client.get("/api/production-plans/all-positions")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["limit"] == PAGE
    assert body["total"] == MORE_THAN_PAGE
    assert len(body["positions"]) == PAGE


@pytest.mark.asyncio
async def test_limit_200_is_accepted_by_every_paginated_list(
    auth_client, session: AsyncSession
) -> None:
    """`limit=200` проходит на всех списках, где дефолт был 50."""
    section = await _make_section(session)
    await _seed_positions(session, 1)

    endpoints = [
        "/api/production-planning/rows",
        "/api/production-plans",
        "/api/production-plans/all-positions",
        "/api/stock/balance",
        "/api/stock/transactions",
        "/api/transfers/ready",
        "/api/transfers/history",
        f"/api/transfers/sections/{section.id}/history",
        f"/api/shopfloor/sections/{section.id}/board",
        "/api/sections",
        "/api/users",
        "/api/employees",
        "/api/import-templates",
        "/api/backups",
        "/api/audit-logs",
    ]
    for endpoint in endpoints:
        response = await auth_client.get(endpoint, params={"limit": PAGE})
        assert response.status_code == 200, f"{endpoint}: {response.text}"


@pytest.mark.asyncio
async def test_audit_logs_default_page_is_200(auth_client, session: AsyncSession) -> None:
    await session.execute(AuditLog.__table__.delete())
    session.add_all(
        [
            AuditLog(
                status="success",
                title=f"Страница {index}",
                message="Проверка дефолта страницы",
            )
            for index in range(MORE_THAN_PAGE)
        ]
    )
    await session.commit()

    response = await auth_client.get("/api/audit-logs")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == MORE_THAN_PAGE
    assert len(body["items"]) == PAGE
