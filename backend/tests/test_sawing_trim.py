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
from app.models.route import ProductionRoute, RouteRuleProfile, RouteStage
from app.services.route_builder import build_route_from_profile
from sqlalchemy import select
from sqlalchemy.orm import selectinload

SAWING_SECTION_CODE = "SAWING"
CUTTING_OPERATION_PREFIXES = ("SAW", "LAM_TRIM", "TRIM")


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


def _effective_section_code(stage: RouteStage) -> str | None:
    section = stage.storage_section if stage.is_transit else stage.section
    return section.code if section is not None else None


@pytest.mark.asyncio
async def test_seeded_routes_keep_one_sawing_operation_slot(client, session) -> None:
    """Инвариант резки держится и на маршрутах, реально записанных в БД.

    Сборка из профиля проверена выше, но в БД лежат ещё и сид-маршруты
    (универсальный и по профилям), где операции этапа разрешаются на
    импорте. Инвариант «одна операция резки» там означает: ровно один этап
    участка ``SAWING`` с ровно одним слотом операции, а кодов резки вне этого
    участка нет вовсе. Маршрут без ``SAWING`` резки не имеет ни в каком виде.
    """
    await _seed_reference_data(client)

    routes = (
        await session.execute(
            select(ProductionRoute).options(
                selectinload(ProductionRoute.stages).selectinload(RouteStage.operations),
                selectinload(ProductionRoute.stages).selectinload(RouteStage.section),
                selectinload(ProductionRoute.stages).selectinload(
                    RouteStage.storage_section
                ),
            )
        )
    ).scalars().all()
    assert routes, "сид не создал ни одного маршрута — инвариант не проверен"

    sawing_routes = 0
    non_sawing_routes = 0
    for route in routes:
        sawing_stages = [
            stage
            for stage in route.stages
            if _effective_section_code(stage) == SAWING_SECTION_CODE
        ]
        if sawing_stages:
            sawing_routes += 1
            assert len(sawing_stages) == 1, (
                f"{route.code or route.name}: этапов резки {len(sawing_stages)}"
            )
            operations = sawing_stages[0].operations
            assert len(operations) == 1, (
                f"{route.code or route.name}: слотов операции резки {len(operations)}"
            )
            # Сид-маршрут оставляет слот пустым (код выбирается правилами на
            # импорте); зафиксированный код обязан быть операцией резки.
            code = operations[0].operation_code
            assert code is None or code.startswith(CUTTING_OPERATION_PREFIXES), (
                f"{route.code or route.name}: неожидаемая операция резки {code}"
            )
        else:
            non_sawing_routes += 1

        stray_operations = [
            operation.operation_code
            for stage in route.stages
            if _effective_section_code(stage) != SAWING_SECTION_CODE
            for operation in stage.operations
            if (operation.operation_code or "").startswith(CUTTING_OPERATION_PREFIXES)
        ]
        assert stray_operations == [], (
            f"{route.code or route.name}: резка вне участка SAWING {stray_operations}"
        )

    assert sawing_routes > 0, "нет ни одного маршрута с SAWING"
    assert non_sawing_routes > 0, "нет ни одного маршрута без SAWING"
