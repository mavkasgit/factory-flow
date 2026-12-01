"""#517, ADR-0086: торцовка — базовая операция участка резки.

На участке резки всегда ровно одна операция: без раскроя по длине —
торцовка (``SAW``, отображаемое имя «Торцовка»), с длиной — резка в размер
(``SAW_0900/1350/1800/2700``, ``SAW_CUT``, несколько выходов — ``SAW_MULTI``).
Маршрут без участка резки (полуфабрикат) операции резки не имеет.

Тесты ходят через публичные швы: справочник отдаёт API, маршрут собирает
``build_route_from_profile`` из реально засеянных профиля и правил.
"""

from __future__ import annotations

import pytest
from app.models.route import RouteRuleProfile
from app.services.route_builder import build_route_from_profile
from sqlalchemy import select

SAWING_SECTION_CODE = "SAWING"


async def _seed_reference_data(client) -> None:
    response = await client.post("/api/routes-seed")
    assert response.status_code == 201, response.text


@pytest.mark.asyncio
async def test_saw_operation_is_named_torcovka_in_reference_api(client) -> None:
    """``GET /api/sections/all/operations`` отдаёт SAW с именем «Торцовка»."""
    await _seed_reference_data(client)

    response = await client.get("/api/sections/all/operations")
    assert response.status_code == 200, response.text

    sawing = next(item for item in response.json() if item["code"] == SAWING_SECTION_CODE)
    operations = {
        operation["operation_code"]: operation["operation_name"]
        for operation in sawing["operations"]
    }

    assert operations["SAW"] == "Торцовка"
    assert "Резка на пиле" not in operations.values()


#: Маршрут с участком резки: каждый вариант даёт ровно одну операцию резки.
#: Ожидание — код операции, которую правило выбирает в базовой группе `SAWING`;
#: без длины остаётся дефолт группы — торцовка `SAW`.
SAWING_ROUTE_CASES = [
    pytest.param(
        "packaging_map_rp",
        {"output_kind": "ГП"},
        "SAW",
        id="packaging-torcovka",
    ),
    pytest.param(
        "packaging_map_rp",
        {"output_kind": "ГП", "input_length": "2.7", "output_length": "1.8"},
        "SAW_1800",
        id="packaging-standard-length",
    ),
    pytest.param(
        "packaging_map_rp",
        {"output_kind": "ГП", "input_length": "2.7", "output_length": "0.45"},
        "SAW_CUT",
        id="packaging-cut-to-size",
    ),
    pytest.param(
        "packaging_map_rp",
        {"output_kind": "ГП", "input_length": "2.7", "outputs": {"1": "1,8", "2": "0,9"}},
        "SAW_MULTI",
        id="packaging-multi-output",
    ),
    pytest.param(
        "lamination_plan",
        {"output_kind": "ГП", "color": "Дуб", "input_length": "2.7", "output_length": "1.8"},
        "SAW_1800",
        id="lamination-standard-length",
    ),
]

#: Маршрут без участка резки: полуфабрикат и подготовительный участок.
NO_SAWING_ROUTE_CASES = [
    pytest.param("packaging_map_rp", {"output_kind": "П/Ф"}, id="packaging-semi-finished"),
    pytest.param(
        "lamination_plan",
        {"output_kind": "П/ф", "color": "Дуб"},
        id="lamination-semi-finished",
    ),
    pytest.param("prep_stage_plan", {"operation": "сверловка"}, id="prep-stage"),
]


async def _build_steps(session, profile_code: str, payload: dict):
    profile = await session.scalar(
        select(RouteRuleProfile).where(RouteRuleProfile.code == profile_code)
    )
    assert profile is not None, f"профиль {profile_code} не засеян"
    built = await build_route_from_profile(session, profile, dict(payload))
    assert not built.error, f"маршрут не собрался: {built.error}"
    return built.steps


def _sawing_steps(steps):
    return [step for step in steps if step.section_code == SAWING_SECTION_CODE]


@pytest.mark.asyncio
@pytest.mark.parametrize(("profile_code", "payload", "expected_operation"), SAWING_ROUTE_CASES)
async def test_route_with_sawing_has_exactly_one_cutting_operation(
    client, session, profile_code: str, payload: dict, expected_operation: str
) -> None:
    """У маршрута с участком резки — ровно одна операция резки.

    Вторая операция (например, отдельная `LAM_TRIM`) сломала бы учёт: резка
    либо торцует, либо кроит по длине (ADR-0086).
    """
    await _seed_reference_data(client)

    steps = await _build_steps(session, profile_code, payload)
    sawing_steps = _sawing_steps(steps)

    assert len(sawing_steps) == 1, [
        (step.section_code, step.operation_code) for step in sawing_steps
    ]
    assert sawing_steps[0].operation_code == expected_operation
    assert sawing_steps[0].operation_name

    # Торцовка — имя операции, код остался `SAW` (ADR-0086).
    if expected_operation == "SAW":
        assert sawing_steps[0].operation_name == "Торцовка"

    outside_sawing = [
        step.operation_code
        for step in steps
        if step.section_code != SAWING_SECTION_CODE
        and (step.operation_code or "").startswith(("SAW", "LAM_TRIM", "TRIM"))
    ]
    assert outside_sawing == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("profile_code", "payload"), NO_SAWING_ROUTE_CASES)
async def test_route_without_sawing_has_no_cutting_operation(
    client, session, profile_code: str, payload: dict
) -> None:
    """Маршрут без участка резки операции резки не имеет.

    Правило «ровно одна операция» действует только там, где резка есть:
    полуфабрикат уходит в таком виде, торцевать его нечем (ADR-0086).
    """
    await _seed_reference_data(client)

    steps = await _build_steps(session, profile_code, payload)

    assert _sawing_steps(steps) == []
    cutting_operations = [
        step.operation_code
        for step in steps
        if (step.operation_code or "").startswith(("SAW", "LAM_TRIM", "TRIM"))
    ]
    assert cutting_operations == []
