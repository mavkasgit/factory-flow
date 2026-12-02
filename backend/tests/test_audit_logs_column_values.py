"""Справочник значений колонки журнала аудита (#540).

Попапер фильтра журнала строился из загруженной страницы: при ``limit=50``
значения соседней страницы выглядели несуществующими. Ручка
``/audit-logs/column-values`` отдаёт различные значения колонки под фильтрами
журнала, но без фильтра самой колонки и без пагинации.

``created_at`` справочника не имеет: журнал фильтрует её диапазоном из панели,
а не значением (тикет #540) — ручка отвечает на неё 400.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.models.audit_log import AuditLog


async def _seed_logs(
    session,
    count: int,
    *,
    sku_prefix: str = "SKU",
    section_name: str | None = "Участок А",
) -> None:
    session.add_all(
        [
            AuditLog(
                status="success" if index % 2 == 0 else "error",
                title=f"Событие {index}",
                message=f"Сообщение {index}",
                section_name=section_name,
                product_sku=f"{sku_prefix}-{index:04d}",
                action="task_complete",
                entity_type="work_task",
                entity_id=index + 1,
            )
            for index in range(count)
        ]
    )
    await session.commit()


async def _column_values(client, **params) -> dict:
    response = await client.get("/api/audit-logs/column-values", params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_column_values_total_counts_before_limit(client, session) -> None:
    """78 артикулов при limit=50: total — весь домен, список — срез."""
    await _seed_logs(session, 78)

    body = await _column_values(client, column="product_sku", limit=50)

    assert body["total"] == 78
    assert body["truncated"] is True
    assert len(body["values"]) == 50
    assert body["values"] == sorted(body["values"])


@pytest.mark.asyncio
async def test_column_values_ignore_own_filter_but_keep_neighbour(client, session) -> None:
    """Фильтр самой колонки снимается, соседний фильтр журнала — действует."""
    await _seed_logs(session, 3, section_name="Участок А")
    await _seed_logs(session, 2, sku_prefix="OTHER", section_name="Участок Б")

    own = await _column_values(
        client, column="product_sku", product_sku="SKU-0000"
    )
    assert own["values"] == [
        "OTHER-0000",
        "OTHER-0001",
        "SKU-0000",
        "SKU-0001",
        "SKU-0002",
    ]
    assert own["total"] == 5

    neighbour = await _column_values(
        client, column="product_sku", section_name="Участок Б"
    )
    assert neighbour["values"] == ["OTHER-0000", "OTHER-0001"]
    assert neighbour["total"] == 2


@pytest.mark.asyncio
async def test_column_values_status_ignores_panel_filter(client, session) -> None:
    """Статус журнала фильтруется тумблером панели — это тот же фильтр колонки."""
    await _seed_logs(session, 3)

    body = await _column_values(client, column="status", status="error")

    assert body["values"] == ["error", "success"]


@pytest.mark.asyncio
async def test_column_values_respect_date_range(client, session) -> None:
    """Диапазон дат панели — фильтр списка: домен значений его учитывает."""
    session.add(
        AuditLog(
            created_at=datetime(2026, 1, 10, 12, 0, tzinfo=UTC),
            status="success",
            title="Январь",
            message="Событие января",
            product_sku="JAN-1",
        )
    )
    session.add(
        AuditLog(
            created_at=datetime(2026, 2, 10, 12, 0, tzinfo=UTC),
            status="success",
            title="Февраль",
            message="Событие февраля",
            product_sku="FEB-1",
        )
    )
    await session.commit()

    february = await _column_values(
        client, column="product_sku", date_from="2026-02-01T00:00:00"
    )
    assert february["values"] == ["FEB-1"]

    january = await _column_values(
        client, column="product_sku", date_to="2026-01-31T23:59:59"
    )
    assert january["values"] == ["JAN-1"]


@pytest.mark.asyncio
async def test_column_values_print_missing_fields_like_cell_value(client, session) -> None:
    """Пустой участок/артикул/действие печатаются «—» — так же, как в ячейке."""
    session.add(
        AuditLog(
            status="info",
            title="Без контекста",
            message="Нечего печатать",
            section_name=None,
            product_sku=None,
            action=None,
            entity_type=None,
        )
    )
    await session.commit()

    for column in ("section_name", "product_sku", "action", "entity_type"):
        body = await _column_values(client, column=column)
        assert body["values"] == ["—"], column


@pytest.mark.asyncio
async def test_column_values_match_list_cell_values(client, session) -> None:
    """Инвариант: значение в списке = то, что печатает `ColumnSpec.cellValue`."""
    await _seed_logs(session, 2)
    session.add(
        AuditLog(
            status="info",
            title="Без контекста",
            message="Пустые поля",
            section_name=None,
            product_sku=None,
            action=None,
            entity_type=None,
        )
    )
    await session.commit()

    rows = (await client.get("/api/audit-logs", params={"limit": 100})).json()["items"]

    def cell_values(row: dict) -> dict[str, str]:
        return {
            "status": row["status"],
            "section_name": row["section_name"] or "—",
            "product_sku": row["product_sku"] or "—",
            "action": row["action"] or "—",
            "entity_type": row["entity_type"] or "—",
        }

    for column in ("status", "section_name", "product_sku", "action", "entity_type"):
        body = await _column_values(client, column=column)
        assert set(body["values"]) == {cell_values(row)[column] for row in rows}, column


@pytest.mark.asyncio
async def test_column_values_reject_column_without_popover(client) -> None:
    """`created_at` фильтруется диапазоном, а не значением — справочника нет."""
    created_at = await client.get(
        "/api/audit-logs/column-values", params={"column": "created_at"}
    )
    assert created_at.status_code == 400, created_at.text

    unknown = await client.get(
        "/api/audit-logs/column-values", params={"column": "nope"}
    )
    assert unknown.status_code == 400, unknown.text


@pytest.mark.asyncio
async def test_column_values_limit_contract(client) -> None:
    """Лимит — 1..1000: вне границ 422, а не молчаливая нарезка."""
    too_big = await client.get(
        "/api/audit-logs/column-values",
        params={"column": "status", "limit": 1001},
    )
    assert too_big.status_code == 422, too_big.text

    zero = await client.get(
        "/api/audit-logs/column-values", params={"column": "status", "limit": 0}
    )
    assert zero.status_code == 422, zero.text
