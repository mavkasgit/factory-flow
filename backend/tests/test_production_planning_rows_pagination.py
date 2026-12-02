"""Pagination, total, search and sort for GET /api/production-planning/rows."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from urllib.parse import quote

import pytest
from app.models.product import Product, ProductType
from app.models.production_plan import (
    PlanPosition,
    PlanPositionStatus,
    PlanPositionValidationStatus,
    PlanSourceType,
    ProductionPlan,
    ProductionPlanStatus,
)
from app.models.route import (
    ProductionRoute,
    RouteOperation,
    RouteSelectionRule,
    RouteStage,
)
from app.models.section import Section
from sqlalchemy.ext.asyncio import AsyncSession


async def _make_route(session: AsyncSession, sku: str) -> tuple[Product, ProductionRoute]:
    product = Product(
        sku=sku,
        name=f"Finished {sku}",
        type=ProductType.finished_good,
        unit="pcs",
        is_active=True,
    )
    sections = [
        Section(code=f"{sku}-ISSUE", name="Issue", type="raw_stock", is_active=True, sort_order=0),
        Section(code=f"{sku}-FINAL", name="Final", type="finished_stock", is_active=True, sort_order=1),
    ]
    session.add_all([product, *sections])
    await session.flush()

    route = ProductionRoute(name=f"Route {sku}", is_active=True)
    session.add(route)
    await session.flush()

    await session.flush()

    step_ops = ["ISSUE_RAW", "ACCEPT_FINISHED"]
    for idx, (section, op_code) in enumerate(zip(sections, step_ops, strict=True), start=1):
        stage = RouteStage(
            route_id=route.id,
            sequence=idx,
            section_id=section.id,
            is_final=idx == len(sections),
        )
        session.add(stage)
        await session.flush()
        session.add(
            RouteOperation(
                route_stage_id=stage.id,
                sequence=1,
                operation_code=op_code,
                operation_name=op_code,
            )
        )
    await session.flush()
    return product, route


async def _seed_positions(
    session: AsyncSession,
    *,
    count: int,
    sku_prefix: str = "EXEC-PAGE",
    marker_sku: str | None = None,
    marker_at_index: int | None = None,
) -> tuple[ProductionPlan, list[PlanPosition]]:
    product, route = await _make_route(session, sku_prefix)
    plan = ProductionPlan(
        plan_no=f"PLAN-{sku_prefix}",
        name=f"Plan {sku_prefix}",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    positions: list[PlanPosition] = []
    for index in range(count):
        sku = marker_sku if marker_at_index == index and marker_sku else f"{sku_prefix}-{index:04d}"
        pos = PlanPosition(
            production_plan_id=plan.id,
            product_id=product.id,
            source_type=PlanSourceType.manual,
            source_sku=sku,
            source_name=f"Product {sku}",
            quantity=Decimal(10),
            source_payload={},
            status=PlanPositionStatus.approved,
            validation_status=PlanPositionValidationStatus.valid,
            validation_errors=[],
            period_start=plan.period_start,
            period_end=plan.period_end,
            has_pack_ops=False,
            route_id=route.id,
            source_row_number=index + 1,
        )
        session.add(pos)
        positions.append(pos)
    await session.commit()
    return plan, positions


@pytest.mark.asyncio
async def test_rows_default_limit_returns_total(client, session: AsyncSession):
    await _seed_positions(session, count=65, sku_prefix="EXEC-DEF")

    resp = await client.get("/api/production-planning/rows")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Дефолт страницы — 200 (#552): 65 строк приезжают целиком.
    assert len(body["rows"]) == 65
    assert body["total"] == 65
    assert body["limit"] == 200
    assert body["offset"] == 0


@pytest.mark.asyncio
async def test_rows_offset_pagination(client, session: AsyncSession):
    await _seed_positions(session, count=75, sku_prefix="EXEC-OFF")

    first = await client.get("/api/production-planning/rows?limit=50&offset=0")
    second = await client.get("/api/production-planning/rows?limit=50&offset=50")
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text

    first_ids = {row["plan_position_id"] for row in first.json()["rows"]}
    second_ids = {row["plan_position_id"] for row in second.json()["rows"]}
    assert len(first_ids) == 50
    assert len(second_ids) == 25
    assert first_ids.isdisjoint(second_ids)
    assert first.json()["total"] == 75
    assert second.json()["total"] == 75


@pytest.mark.asyncio
async def test_rows_search_finds_record_across_pages(client, session: AsyncSession):
    await _seed_positions(
        session,
        count=60,
        sku_prefix="EXEC-SEARCH",
        marker_sku="UNIQUE-EXEC-MARKER-42",
        marker_at_index=55,
    )

    resp = await client.get(
        "/api/production-planning/rows"
        "?search=UNIQUE-EXEC-MARKER-42&limit=50&offset=0"
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    assert len(body["rows"]) == 1
    assert body["rows"][0]["source_sku"] == "UNIQUE-EXEC-MARKER-42"


@pytest.mark.asyncio
async def test_rows_sort_by_product_sku(client, session: AsyncSession):
    product_a, route_a = await _make_route(session, "EXEC-SORT-A")
    product_b, route_b = await _make_route(session, "EXEC-SORT-B")
    product_c, route_c = await _make_route(session, "EXEC-SORT-C")

    plan = ProductionPlan(
        plan_no="PLAN-EXEC-SORT",
        name="Plan EXEC SORT",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    for row_no, (product, route, sku) in enumerate(
        (
            (product_c, route_c, "CCC-SORT-SKU"),
            (product_a, route_a, "AAA-SORT-SKU"),
            (product_b, route_b, "BBB-SORT-SKU"),
        ),
        start=1,
    ):
        session.add(
            PlanPosition(
                production_plan_id=plan.id,
                product_id=product.id,
                source_type=PlanSourceType.manual,
                source_sku=sku,
                source_name=product.name,
                quantity=Decimal(10),
                source_payload={},
                status=PlanPositionStatus.approved,
                validation_status=PlanPositionValidationStatus.valid,
                validation_errors=[],
                period_start=plan.period_start,
                period_end=plan.period_end,
                has_pack_ops=False,
                route_id=route.id,
                source_row_number=row_no,
            )
        )
    await session.commit()

    resp = await client.get(
        "/api/production-planning/rows"
        "?sort=product_sku:asc&limit=50"
    )
    assert resp.status_code == 200, resp.text
    skus = [row["source_sku"] for row in resp.json()["rows"] if row["source_sku"].endswith("-SORT-SKU")]
    assert skus == ["AAA-SORT-SKU", "BBB-SORT-SKU", "CCC-SORT-SKU"]


@pytest.mark.asyncio
async def test_rows_limit_max_validation(client):
    resp = await client.get("/api/production-planning/rows?limit=1000")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_rows_sort_by_dimensions_desc(client, session: AsyncSession):
    """sort=dimensions:desc на странице плана: 3 м → 1 м → безразмерные в конце."""
    product, route = await _make_route(session, "EXEC-DIMSORT")
    plan = ProductionPlan(
        plan_no="PLAN-DIMSORT",
        name="Plan DIMSORT",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    for row_no, dims in enumerate(
        ({"length_mm": 1000}, {"length_mm": 3000}, None), start=1
    ):
        session.add(
            PlanPosition(
                production_plan_id=plan.id,
                product_id=product.id,
                source_type=PlanSourceType.manual,
                source_sku=f"DIMSORT-{row_no:03d}",
                source_name=product.name,
                quantity=Decimal(10),
                input_dimensions=dims,
                source_payload={},
                status=PlanPositionStatus.approved,
                validation_status=PlanPositionValidationStatus.valid,
                validation_errors=[],
                period_start=plan.period_start,
                period_end=plan.period_end,
                has_pack_ops=False,
                route_id=route.id,
                source_row_number=row_no,
            )
        )
    await session.commit()

    resp = await client.get(
        "/api/production-planning/rows?sort=dimensions:desc&limit=50"
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 3
    assert [row["dimensions"] for row in body["rows"]] == [
        {"length_mm": 3000},
        {"length_mm": 1000},
        None,
    ]
    assert body["rows"][0]["dimensions_label"] == "3 м"


@pytest.mark.asyncio
async def test_rows_filter_by_dimensions_exact(client, session: AsyncSession):
    """Фильтр dimensions='{"length_mm":2000}' на странице плана — точное совпадение."""
    product, route = await _make_route(session, "EXEC-DIMFILT")
    plan = ProductionPlan(
        plan_no="PLAN-DIMFILT",
        name="Plan DIMFILT",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    for row_no, dims in enumerate(
        ({"length_mm": 2000}, {"length_mm": 3500}, None), start=1
    ):
        session.add(
            PlanPosition(
                production_plan_id=plan.id,
                product_id=product.id,
                source_type=PlanSourceType.manual,
                source_sku=f"DIMFILT-{row_no:03d}",
                source_name=product.name,
                quantity=Decimal(10),
                input_dimensions=dims,
                source_payload={},
                status=PlanPositionStatus.approved,
                validation_status=PlanPositionValidationStatus.valid,
                validation_errors=[],
                period_start=plan.period_start,
                period_end=plan.period_end,
                has_pack_ops=False,
                route_id=route.id,
                source_row_number=row_no,
            )
        )
    await session.commit()

    resp = await client.get(
        f"/api/production-planning/rows?dimensions={quote('{"length_mm":2000}')}"
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    assert body["rows"][0]["source_sku"] == "DIMFILT-001"
    assert body["rows"][0]["dimensions"] == {"length_mm": 2000}


@pytest.mark.asyncio
async def test_rows_expose_cut_layout_hanger_and_original_quantity(
    client, session: AsyncSession
):
    """Строка плана несёт раскрой, норму на подвес и количество из Excel.

    case 1 — позиция с трансформацией: ``cut_layout`` = {"input": "2,7",
    "outputs": [...]} — распилы по возрастанию длины (в payload они намеренно
    в обратном порядке), без единиц и «шт» внутри; ``quantity_per_hanger`` —
    ручной override из payload; ``original_quantity`` — значение из payload.
    case 2 — позиция без габаритов: ``cut_layout is None``.
    """
    product, _base_route = await _make_route(session, "EXEC-CUT")
    # Норма подвеса существует только у маршрута с анодированием (ADR-0085).
    anodizing_section = Section(
        code="ANODIZING", name="Anodizing", type="production", is_active=True
    )
    route = ProductionRoute(name="Route EXEC-CUT anodizing", is_active=True)
    session.add_all([anodizing_section, route])
    await session.flush()
    session.add(
        RouteStage(
            route_id=route.id,
            sequence=1,
            section_id=anodizing_section.id,
            is_final=True,
        )
    )
    await session.flush()
    plan = ProductionPlan(
        plan_no="PLAN-EXEC-CUT",
        name="Plan EXEC CUT",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    def _position(row_no: int, sku: str, **overrides) -> PlanPosition:
        fields = {
            "production_plan_id": plan.id,
            "product_id": product.id,
            "source_type": PlanSourceType.manual,
            "source_sku": sku,
            "source_name": f"Product {sku}",
            "quantity": Decimal(150),
            "source_payload": {},
            "status": PlanPositionStatus.approved,
            "validation_status": PlanPositionValidationStatus.valid,
            "validation_errors": [],
            "period_start": plan.period_start,
            "period_end": plan.period_end,
            "has_pack_ops": False,
            "route_id": route.id,
            "source_row_number": row_no,
        }
        fields.update(overrides)
        return PlanPosition(**fields)

    session.add_all(
        [
            _position(
                1,
                "CUT-TRANSFORM",
                input_dimensions={"length_mm": 2700},
                outputs=[
                    {"row_number": 1, "quantity": "50", "dimensions": {"length_mm": 1800}},
                    {"row_number": 2, "quantity": "350", "dimensions": {"length_mm": 900}},
                ],
                source_payload={"quantity_per_hanger": 40, "original_quantity": "120"},
            ),
            _position(2, "CUT-NODIMS", input_dimensions=None, outputs=[]),
        ]
    )
    await session.commit()

    resp = await client.get("/api/production-planning/rows?limit=50")
    assert resp.status_code == 200, resp.text
    rows = {row["source_sku"]: row for row in resp.json()["rows"]}

    transform = rows["CUT-TRANSFORM"]
    assert transform["cut_layout"] == {"input": "2,7", "outputs": ["0,9×350", "1,8×50"]}
    assert transform["quantity_per_hanger"] == 40
    assert transform["original_quantity"] == "120"

    assert rows["CUT-NODIMS"]["cut_layout"] is None


@pytest.mark.asyncio
async def test_rows_default_order_groups_by_plan_then_row_number(client, session: AsyncSession):
    """Без параметра сортировки строки идут по планам, а внутри плана — по номеру.

    Дефолт трёхключевой: production_plan_id, затем source_row_number без пустых
    в конце, затем id. Один столбец вместо этого перемешал бы строки разных
    планов, а порядок при первом открытии страницы измениться не должен.
    """
    product, route = await _make_route(session, "ROWDEF")
    early = ProductionPlan(
        plan_no="PLAN-ROWDEF-EARLY",
        name="Ранний",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    late = ProductionPlan(
        plan_no="PLAN-ROWDEF-LATE",
        name="Поздний",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add_all([early, late])
    await session.flush()

    # Планы заведены в порядке early, late, поэтому при production_plan_id DESC
    # (новые сверху) первым идёт late, а внутри него — по номеру строки.
    for plan, sku, row_number in (
        (late, "ROWDEF-LATE-1", 1),
        (early, "ROWDEF-EARLY-2", 2),
        (early, "ROWDEF-EARLY-1", 1),
    ):
        session.add(
            PlanPosition(
                production_plan_id=plan.id,
                product_id=product.id,
                source_type=PlanSourceType.manual,
                source_sku=sku,
                source_name=sku,
                quantity=Decimal(10),
                source_payload={},
                status=PlanPositionStatus.approved,
                validation_status=PlanPositionValidationStatus.valid,
                validation_errors=[],
                period_start=plan.period_start,
                period_end=plan.period_end,
                has_pack_ops=False,
                route_id=route.id,
                source_row_number=row_number,
            )
        )
    await session.commit()

    resp = await client.get("/api/production-planning/rows?limit=50")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 3
    assert [row["source_sku"] for row in body["rows"]] == [
        "ROWDEF-LATE-1",
        "ROWDEF-EARLY-1",
        "ROWDEF-EARLY-2",
    ]

    # Дефолт не «просто любой»: сортировка по не-дефолтному полю переставляет
    # строки. На HEAD, где параметра sort нет, остался бы дефолтный порядок —
    # этот assert ловит именно перевод на общий контракт.
    by_qty = await client.get(
        "/api/production-planning/rows?sort=planned_qty:desc&limit=50"
    )
    assert by_qty.status_code == 200, by_qty.text
    assert [row["source_sku"] for row in by_qty.json()["rows"]] == [
        "ROWDEF-LATE-1",
        "ROWDEF-EARLY-2",
        "ROWDEF-EARLY-1",
    ]


@pytest.mark.asyncio
async def test_rows_sort_by_status_queue_then_qty_desc(client, session: AsyncSession):
    """`sort=status:asc,planned_qty:desc` — порядок страницы контроля.

    Статус сравнивается по порядку значений в типе `plan_position_status`
    (enum в Postgres), а не по строке: approved → released → cancelled, то есть
    очередь операций. По алфавиту `cancelled` встал бы между утверждёнными и
    работающими, а в середине списка отменённая позиция читается как «что-то
    в работе». Второй приоритет — количество по убыванию внутри группы
    статусов (у работающей позиции количество больше всех, иначе этот
    приоритет не проверяется).
    """
    product, route = await _make_route(session, "STATUSQ")
    plan = ProductionPlan(
        plan_no="PLAN-STATUSQ",
        name="Plan STATUSQ",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    for row_no, (suffix, status, quantity) in enumerate(
        (
            ("APPROVED-SMALL", PlanPositionStatus.approved, 5),
            ("RELEASED", PlanPositionStatus.released, 100),
            ("APPROVED-BIG", PlanPositionStatus.approved, 30),
            ("CANCELLED", PlanPositionStatus.cancelled, 999),
        ),
        start=1,
    ):
        session.add(
            PlanPosition(
                production_plan_id=plan.id,
                product_id=product.id,
                source_type=PlanSourceType.manual,
                source_sku=f"STATUSQ-{suffix}",
                source_name=product.name,
                quantity=Decimal(quantity),
                source_payload={},
                status=status,
                validation_status=PlanPositionValidationStatus.valid,
                validation_errors=[],
                period_start=plan.period_start,
                period_end=plan.period_end,
                has_pack_ops=False,
                route_id=route.id,
                source_row_number=row_no,
            )
        )
    await session.commit()

    resp = await client.get(
        "/api/production-planning/rows?sort=status:asc,planned_qty:desc&limit=50"
    )
    assert resp.status_code == 200, resp.text
    skus = [
        row["source_sku"]
        for row in resp.json()["rows"]
        if row["source_sku"].startswith("STATUSQ-")
    ]
    assert skus == [
        "STATUSQ-APPROVED-BIG",
        "STATUSQ-APPROVED-SMALL",
        "STATUSQ-RELEASED",
        "STATUSQ-CANCELLED",
    ]


@pytest.mark.asyncio
async def test_rows_multi_sort_priorities(client, session: AsyncSession):
    """Два приоритета: сначала количество, потом артикул.

    Количество у всех строк одинаковое, поэтому порядок по одному полю не
    алфавитный, а по двум — алфавитный. Иначе тест не отличает мультисортировку
    от одиночной сортировки по второму полю.
    """
    _product, route = await _make_route(session, "ROWMULTI")
    plan = ProductionPlan(
        plan_no="PLAN-ROWMULTI",
        name="Plan ROWMULTI",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    # Колонка «Артикул» резолвится в products.sku, поэтому у строк должны быть
    # РАЗНЫЕ продукты — иначе второй приоритет ничего не различает.
    for row_no, sku in enumerate(("ZZZ-LAST", "AAA-FIRST", "MMM-MID"), start=1):
        row_product, _ = await _make_route(session, sku)
        session.add(
            PlanPosition(
                production_plan_id=plan.id,
                product_id=row_product.id,
                source_type=PlanSourceType.manual,
                source_sku=sku,
                source_name=sku,
                quantity=Decimal(10),
                source_payload={},
                status=PlanPositionStatus.approved,
                validation_status=PlanPositionValidationStatus.valid,
                validation_errors=[],
                period_start=plan.period_start,
                period_end=plan.period_end,
                has_pack_ops=False,
                route_id=route.id,
                source_row_number=row_no,
            )
        )
    await session.commit()

    # Один приоритет: количество у всех 10, порядок задаёт tiebreaker по id,
    # то есть порядок посева, а не алфавитный.
    by_qty = await client.get(
        "/api/production-planning/rows?sort=planned_qty:asc&limit=50"
    )
    assert by_qty.status_code == 200, by_qty.text
    seeded = [row["source_sku"] for row in by_qty.json()["rows"]]
    assert seeded == ["ZZZ-LAST", "AAA-FIRST", "MMM-MID"]

    # Второй приоритет переставляет строки внутри равных по количеству.
    by_both = await client.get(
        "/api/production-planning/rows?sort=planned_qty:asc,product_sku:asc&limit=50"
    )
    assert by_both.status_code == 200, by_both.text
    assert [row["source_sku"] for row in by_both.json()["rows"]] == [
        "AAA-FIRST",
        "MMM-MID",
        "ZZZ-LAST",
    ]


@pytest.mark.asyncio
async def test_rows_sort_by_name_across_pages(client, session: AsyncSession):
    """`sort=name:asc` — порядок по ВСЕЙ выборке, а не внутри страницы.

    Данных больше лимита (60 против 50), а порядок посева обратный имени:
    сортировка по одной странице вернула бы первые пятьдесят в исходном
    порядке. Вторая страница начинается там, где кончилась первая.
    """
    product, route = await _make_route(session, "EXEC-NAMESORT")
    plan = ProductionPlan(
        plan_no="PLAN-NAMESORT",
        name="Plan NAMESORT",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    for index in range(60):
        session.add(
            PlanPosition(
                production_plan_id=plan.id,
                product_id=product.id,
                source_type=PlanSourceType.manual,
                source_sku=f"EXEC-NAMESORT-{index:04d}",
                # Посев: имя убывает вместе с номером строки.
                source_name=f"NAME {59 - index:03d}",
                quantity=Decimal(10),
                source_payload={},
                status=PlanPositionStatus.approved,
                validation_status=PlanPositionValidationStatus.valid,
                validation_errors=[],
                period_start=plan.period_start,
                period_end=plan.period_end,
                has_pack_ops=False,
                route_id=route.id,
                source_row_number=index + 1,
            )
        )
    await session.commit()

    first_page = await client.get(
        "/api/production-planning/rows?sort=name:asc&limit=50&offset=0"
    )
    assert first_page.status_code == 200, first_page.text
    first_names = [row["source_name"] for row in first_page.json()["rows"]]
    assert first_names == [f"NAME {index:03d}" for index in range(50)]

    second_page = await client.get(
        "/api/production-planning/rows?sort=name:asc&limit=50&offset=50"
    )
    assert second_page.status_code == 200, second_page.text
    second_names = [row["source_name"] for row in second_page.json()["rows"]]
    assert second_names == [f"NAME {index:03d}" for index in range(50, 60)]


@pytest.mark.asyncio
async def test_rows_sort_by_route_across_pages_nulls_last(
    client, session: AsyncSession
):
    """`sort=route` — имя маршрута по всей выборке, позиции без маршрута в конце.

    Пустой маршрут — это отсутствие значения, а не «Не назначен» из подписи
    фильтра: при `asc` он обязан уйти в конец, а при `desc` — остаться там же
    (в Postgres `DESC` по умолчанию ставит NULL первым). Данных больше
    лимита, поэтому проверяются обе страницы.
    """
    product = Product(
        sku="EXEC-ROUTESORT",
        name="Finished EXEC-ROUTESORT",
        type=ProductType.finished_good,
        unit="pcs",
        is_active=True,
    )
    routes = [
        ProductionRoute(name=f"Route {suffix}", is_active=True)
        for suffix in ("AAA", "MMM", "ZZZ")
    ]
    # Активные маршруты подбираются позиции без сохранённого назначения, и
    # тогда «нет маршрута» не проверить. Правило требует раздел, которого у
    # тестовых маршрутов нет: подбор не находит кандидата, и позиция остаётся
    # без маршрута.
    missing_section = Section(
        code="EXEC-ROUTESORT-ONLY",
        name="ROUTESORT only",
        type="production",
        is_active=True,
    )
    session.add_all([product, *routes, missing_section])
    await session.flush()
    session.add(
        RouteSelectionRule(
            code="exec-routesort-no-candidate",
            name="No candidate",
            profile_id=None,
            priority=100,
            phase="route_select",
            conditions=[],
            actions=[
                {
                    "action": "require_section",
                    "section_code": "EXEC-ROUTESORT-ONLY",
                }
            ],
        )
    )
    await session.flush()

    plan = ProductionPlan(
        plan_no="PLAN-ROUTESORT",
        name="Plan ROUTESORT",
        status=ProductionPlanStatus.approved,
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
    )
    session.add(plan)
    await session.flush()

    # 55 позиций на трёх маршрутах и 5 без маршрута — всего 60, больше лимита.
    for index in range(60):
        route_id = routes[index % len(routes)].id if index < 55 else None
        session.add(
            PlanPosition(
                production_plan_id=plan.id,
                product_id=product.id,
                source_type=PlanSourceType.manual,
                source_sku=f"EXEC-ROUTESORT-{index:04d}",
                source_name=f"Position {index:03d}",
                quantity=Decimal(10),
                source_payload={},
                status=PlanPositionStatus.approved,
                validation_status=PlanPositionValidationStatus.valid,
                validation_errors=[],
                period_start=plan.period_start,
                period_end=plan.period_end,
                has_pack_ops=False,
                route_id=route_id,
                source_row_number=index + 1,
            )
        )
    await session.commit()

    def route_name(row: dict) -> str | None:
        return row["route_name"] or None

    ascending = []
    for offset in (0, 50):
        resp = await client.get(
            f"/api/production-planning/rows?sort=route:asc&limit=50&offset={offset}"
        )
        assert resp.status_code == 200, resp.text
        ascending.extend(route_name(row) for row in resp.json()["rows"])
    assert ascending[:19] == ["Route AAA"] * 19
    assert ascending[19:37] == ["Route MMM"] * 18
    assert ascending[37:55] == ["Route ZZZ"] * 18
    assert ascending[55:] == [None] * 5

    descending = []
    for offset in (0, 50):
        resp = await client.get(
            f"/api/production-planning/rows?sort=route:desc&limit=50&offset={offset}"
        )
        assert resp.status_code == 200, resp.text
        descending.extend(route_name(row) for row in resp.json()["rows"])
    assert descending[:18] == ["Route ZZZ"] * 18
    assert descending[18:36] == ["Route MMM"] * 18
    assert descending[36:55] == ["Route AAA"] * 19
    assert descending[55:] == [None] * 5


@pytest.mark.asyncio
async def test_rows_rejects_unknown_field_and_direction(client, session: AsyncSession):
    """Неизвестное поле или направление — 400, а не молчаливый фолбэк."""
    unknown_field = await client.get("/api/production-planning/rows?sort=nope:asc")
    assert unknown_field.status_code == 400, unknown_field.text

    bad_direction = await client.get("/api/production-planning/rows?sort=status:sideways")
    assert bad_direction.status_code == 400, bad_direction.text


@pytest.mark.asyncio
async def test_rows_rejects_production_plan_id_not_in_contract(client, session: AsyncSession):
    """production_plan_id — ключ группировки дефолта, но не колонка ?sort=.

    Раньше поле вне списка молча заменялось колонкой по умолчанию, и оператор
    видел «сортировку», которой не было.
    """
    resp = await client.get("/api/production-planning/rows?sort=production_plan_id:asc")
    assert resp.status_code == 400, resp.text