"""Потребность выдачи — вход этапа, а не сумма выходов позиции (#536).

Распил превращает 5010 заготовок 2700 мм в 10044 штуки (900 + 1800).
``position.quantity`` — это выход; выдача сырья на первый производственный
этап обязана идти штуками входа, иначе план задания приёмника раздувается
(на проде 406: 5010 → 8486, 405: 1680 → 5074).
"""
from __future__ import annotations

from decimal import Decimal

from app.transfers.issue_service import resolve_issue_required
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers.completed_operations import build_operation_route

# Склад → Дробеструй → Пила(распил) → Упаковка — форма прод-маршрута.
STAGES_WITH_SAW = [
    ("Склад сырья", "raw_stock", ["ISSUE_RAW"]),
    ("Дробеструй", "production", ["BLAST"]),
    ("Пила", "production", ["SAW"]),
    ("Упаковка", "production", ["PACK"]),
]

# Склад → Пила(распил) → Упаковка — распил первым производственным этапом.
STAGES_SAW_FIRST = [
    ("Склад сырья", "raw_stock", ["ISSUE_RAW"]),
    ("Пила", "production", ["SAW"]),
    ("Упаковка", "production", ["PACK"]),
]

OUTPUTS = [
    {"quantity": "5010", "dimensions": {"length_mm": 900}},
    {"quantity": "5010", "dimensions": {"length_mm": 1800}},
]


async def _position(
    session: AsyncSession,
    sku: str,
    *,
    stages,
    transform_at: int | None,
    qty: str = "10044",
    input_qty: str | None = "5010",
):
    fx = await build_operation_route(
        session,
        sku=sku,
        stages=stages,
        transform_at=transform_at,
        qty=Decimal(qty),
        input_dimensions={"length_mm": 2700},
        position_input_quantity=None if input_qty is None else Decimal(input_qty),
        position_outputs=list(OUTPUTS),
    )
    return fx["position"]


async def test_saw_after_first_stage_asks_for_raw_input(session: AsyncSession) -> None:
    """Прод-случай: Дробеструй до пилы — потребность 5010, а не 10044."""
    position = await _position(session, "REQ-SAW-LATE", stages=STAGES_WITH_SAW, transform_at=3)

    required = await resolve_issue_required(session, position=position, release_quantity=None)

    assert required == Decimal(5010)


async def test_saw_as_first_stage_asks_for_raw_input_too(session: AsyncSession) -> None:
    """Распил первым этапом: его план — выход (10044), а на вход везут 5010."""
    position = await _position(session, "REQ-SAW-FIRST", stages=STAGES_SAW_FIRST, transform_at=2)

    required = await resolve_issue_required(session, position=position, release_quantity=None)

    assert required == Decimal(5010)


async def test_partial_release_scales_raw_input(session: AsyncSession) -> None:
    """Половина выпуска — половина сырья, а не половина выходов."""
    position = await _position(session, "REQ-SAW-HALF", stages=STAGES_WITH_SAW, transform_at=3)

    required = await resolve_issue_required(
        session, position=position, release_quantity=Decimal(5022)
    )

    assert required == Decimal(2505)


async def test_route_without_transform_keeps_requested_quantity(session: AsyncSession) -> None:
    """Без распила вход и выход совпадают — поведение прежнее."""
    position = await _position(
        session,
        "REQ-NO-SAW",
        stages=STAGES_WITH_SAW[:2],
        transform_at=None,
        qty="3010",
        input_qty=None,
    )

    required = await resolve_issue_required(session, position=position, release_quantity=None)

    assert required == Decimal(3010)


async def test_legacy_position_without_input_keeps_requested_quantity(
    session: AsyncSession,
) -> None:
    """Позиция без ``input_quantity`` (легаси): вход неизвестен — не выдумываем."""
    position = await _position(
        session,
        "REQ-LEGACY",
        stages=STAGES_WITH_SAW,
        transform_at=3,
        input_qty=None,
    )

    required = await resolve_issue_required(session, position=position, release_quantity=None)

    assert required == Decimal(10044)
