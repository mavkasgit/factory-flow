"""Сопоставление нераспознанной строки истории импорта с артикулом (#525).

Спека: ``docs/specs/external-names-1c.md`` §6, ADR-0089.

Проверяется публичный контракт ``POST /api/stock/import/remainders/batches/
{batch_id}/rows/{row_id}/resolve``: запись в реестр внешних наименований,
перевод строки в ``valid``, идемпотентность повтора, конфликт с привязкой кода
1С (409 без побочных эффектов), снятие записи реестра исключений, 404 и права.
Рядом — ``GET /api/products/source-name-suggestions``: кандидаты без
автоматической привязки.
"""
from __future__ import annotations

from app.models import (
    Action,
    Product,
    Product1CCode,
    Product1CSkipped,
    ProductSourceName,
    ProductType,
    Section,
)
from app.models.user import UserRole
from app.services.action_journal_service import action_journal_service
from app.stock.import_models import (
    StockImportBatch,
    StockImportBatchStatus,
    StockImportRow,
    StockImportRowStatus,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers.auth import user_headers


def _product(sku: str, *, name: str | None = None, aliases: list[str] | None = None) -> Product:
    return Product(
        sku=sku,
        name=name or sku,
        type=ProductType.finished_good,
        unit="pcs",
        is_active=True,
        aliases=list(aliases or []),
    )


def _section(code: str) -> Section:
    return Section(code=code, name=code, type="raw_stock", is_active=True, sort_order=0)


async def _invalid_row(
    session: AsyncSession,
    section: Section,
    *,
    sku: str,
    raw_values: list[str],
    source_code: str | None = None,
    errors: list[str] | None = None,
    warnings: list[str] | None = None,
) -> tuple[StockImportBatch, StockImportRow]:
    """Батч импорта с одной нераспознанной строкой — как его пишет apply."""
    action = await action_journal_service.log(
        session, action_type="import_remainders"
    )
    batch = StockImportBatch(
        action_id=action.id,
        location_id=section.id,
        status=StockImportBatchStatus.APPLIED,
        total_rows=1,
        skipped_rows=1,
    )
    session.add(batch)
    await session.flush()
    row = StockImportRow(
        batch_id=batch.id,
        source_row_number=2,
        sku=sku,
        source_code=source_code,
        status=StockImportRowStatus.INVALID,
        errors=list(errors or ["не найдено"]),
        warnings=list(warnings or []),
        raw_values=raw_values,
    )
    session.add(row)
    await session.commit()
    return batch, row


def _resolve_url(batch: StockImportBatch, row: StockImportRow) -> str:
    return (
        f"/api/stock/import/remainders/batches/{batch.id}"
        f"/rows/{row.id}/resolve"
    )


async def test_resolve_manual_row_binds_product_and_registers_name(
    client, session: AsyncSession
) -> None:
    """Ручная строка: артикул выбран оператором, исходное имя — ячейка sku."""
    writer, headers = await user_headers(
        session, UserRole.section_manager, "resolve_manual"
    )
    product = _product("RES-MAN", name="Уголок 50х50")
    section = _section("RES-MAN-LOC")
    session.add_all([product, section])
    await session.flush()
    b, row = await _invalid_row(
        session,
        section,
        sku="Уголок 50*50 3,0 алюминий",
        raw_values=["Уголок 50*50 3,0 алюминий", "5"],
        errors=["SKU 'Уголок 50*50 3,0 алюминий' not found in database"],
    )

    response = await client.post(
        _resolve_url(b, row), json={"product_id": product.id}, headers=headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "valid"
    assert body["product_id"] == product.id
    assert body["matched_sku"] == "RES-MAN"
    assert body["errors"] == []
    assert body["warnings"] == []

    registered = (
        await session.scalars(
            select(ProductSourceName).where(
                ProductSourceName.product_id == product.id
            )
        )
    ).all()
    assert len(registered) == 1
    assert registered[0].name_raw == "Уголок 50*50 3,0 алюминий"
    assert registered[0].name_norm == "уголок 50*50 3.0 алюминий"
    assert registered[0].source == "manual"
    assert registered[0].created_by == writer.id

    action = await session.scalar(
        select(Action).where(
            Action.action_type == "import_row_resolved",
            Action.ref_id == row.id,
        )
    )
    assert action is not None
    assert action.actor == writer.username


async def test_resolve_service_row_is_rejected_without_side_effects(
    client, session: AsyncSession
) -> None:
    """«Итого» не сопоставляется: 422, реестр и строка целы (спека §5.1)."""
    product = _product("RES-SERVICE")
    section = _section("RES-SERVICE-LOC")
    session.add_all([product, section])
    await session.flush()
    b, row = await _invalid_row(
        session,
        section,
        sku="Итого",
        raw_values=["Итого", "17"],
        errors=["SKU 'Итого' not found in database"],
    )

    response = await client.post(
        _resolve_url(b, row), json={"product_id": product.id}
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "service_row"
    assert await session.scalar(
        select(func.count()).select_from(ProductSourceName)
    ) == 0
    kept = await session.get(StockImportRow, row.id)
    await session.refresh(kept)
    assert kept.status == StockImportRowStatus.INVALID.value
    assert kept.product_id is None
    assert kept.errors == ["SKU 'Итого' not found in database"]


async def test_resolve_osv_row_takes_name_from_raw_values(
    client, session: AsyncSession
) -> None:
    """ОСВ: имя берётся из raw_values (ячейка за кодом), источник — ``1c_osv``."""
    writer, headers = await user_headers(
        session, UserRole.section_manager, "resolve_osv"
    )
    product = _product("RES-OSV")
    section = _section("RES-OSV-LOC")
    session.add_all([product, section])
    await session.flush()
    b, row = await _invalid_row(
        session,
        section,
        sku="",
        source_code="10101",
        raw_values=["10101", "Уголок 50*50 3,0 алюминий", "шт", "", "10"],
        errors=["Код 10101 не привязан к артикулу"],
    )

    response = await client.post(
        _resolve_url(b, row), json={"product_id": product.id}, headers=headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "valid"
    assert body["product_id"] == product.id
    assert body["matched_sku"] == "RES-OSV"
    assert body["errors"] == []

    registered = (
        await session.scalars(
            select(ProductSourceName).where(
                ProductSourceName.product_id == product.id
            )
        )
    ).one()
    assert registered.name_raw == "Уголок 50*50 3,0 алюминий"
    assert registered.source == "1c_osv"
    assert registered.created_by == writer.id


async def test_resolve_twice_is_idempotent(client, session: AsyncSession) -> None:
    """Повторное сопоставление того же артикула не плодит записей реестра."""
    product = _product("RES-IDEM")
    section = _section("RES-IDEM-LOC")
    session.add_all([product, section])
    await session.flush()
    b, row = await _invalid_row(
        session,
        section,
        sku="Круглая труба 20 мм 3,0 алюминий",
        raw_values=["Круглая труба 20 мм 3,0 алюминий", "3"],
    )

    first = await client.post(
        _resolve_url(b, row), json={"product_id": product.id}
    )
    second = await client.post(
        _resolve_url(b, row), json={"product_id": product.id}
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json()["matched_sku"] == "RES-IDEM"
    names = (
        await session.scalars(
            select(ProductSourceName).where(
                ProductSourceName.product_id == product.id
            )
        )
    ).all()
    assert [n.name_raw for n in names] == ["Круглая труба 20 мм 3,0 алюминий"]


async def test_resolve_conflict_with_code_binding_is_409_without_side_effects(
    client, session: AsyncSession
) -> None:
    """Код привязан к другому артикулу: 409, оба SKU, реестр и строка целы."""
    by_code = _product("RES-CODE-OWNER")
    target = _product("RES-TARGET")
    section = _section("RES-CONFLICT-LOC")
    session.add_all([by_code, target, section])
    await session.flush()
    session.add(Product1CCode(product_id=by_code.id, code="10202"))
    b, row = await _invalid_row(
        session,
        section,
        sku="",
        source_code="10202",
        raw_values=["10202", "Уголок 12*12*2 3,0", "шт", "", "4"],
        errors=["Код 10202 не привязан к артикулу"],
    )

    response = await client.post(
        _resolve_url(b, row), json={"product_id": target.id}
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["product_sku"] == "RES-TARGET"
    assert detail["conflicting_sku"] == "RES-CODE-OWNER"
    assert "RES-CODE-OWNER" in detail["error"]

    assert await session.scalar(
        select(func.count()).select_from(ProductSourceName)
    ) == 0
    kept = await session.get(StockImportRow, row.id)
    await session.refresh(kept)
    assert kept.status == StockImportRowStatus.INVALID.value
    assert kept.product_id is None
    assert kept.matched_sku is None
    assert kept.errors == ["Код 10202 не привязан к артикулу"]


async def test_resolve_code_binding_in_same_alias_group_is_not_conflict(
    client, session: AsyncSession
) -> None:
    """Код и выбранный артикул в одной группе эквивалентов — один артикул."""
    target = _product("RES-GROUP-A", aliases=["RES-GROUP-B"])
    equivalent = _product("RES-GROUP-B")
    section = _section("RES-GROUP-LOC")
    session.add_all([target, equivalent, section])
    await session.flush()
    session.add(Product1CCode(product_id=equivalent.id, code="10303"))
    b, row = await _invalid_row(
        session,
        section,
        sku="",
        source_code="10303",
        raw_values=["10303", "Уголок 12*12*2 3,0", "шт", "", "4"],
    )

    response = await client.post(
        _resolve_url(b, row), json={"product_id": target.id}
    )

    assert response.status_code == 200, response.text
    assert response.json()["product_id"] == target.id


async def test_resolve_removes_skipped_registry_entry_with_warning(
    client, session: AsyncSession
) -> None:
    """Явное сопоставление снимает запись реестра исключений и сообщает об этом."""
    product = _product("RES-SKIPPED")
    section = _section("RES-SKIPPED-LOC")
    name = "Упаковка пакет 40*60"
    session.add_all([product, section])
    await session.flush()
    session.add(
        Product1CSkipped(
            name_norm="упаковка пакет 40*60",
            reason="not_mes",
            decided_by="test",
        )
    )
    b, row = await _invalid_row(
        session,
        section,
        sku=name,
        raw_values=[name, "7"],
        warnings=["прежнее предупреждение"],
    )

    response = await client.post(
        _resolve_url(b, row), json={"product_id": product.id}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "valid"
    assert body["warnings"][0] == "прежнее предупреждение"
    assert "реестре исключений" in body["warnings"][1]
    remaining = await session.scalar(
        select(func.count()).select_from(Product1CSkipped)
    )
    assert remaining == 0


async def test_resolve_removes_skipped_registry_entry_by_code(
    client, session: AsyncSession
) -> None:
    """Реестр исключений ищется и по коду 1С, а не только по имени."""
    product = _product("RES-SKIPPED-CODE")
    section = _section("RES-SKIPPED-CODE-LOC")
    session.add_all([product, section])
    await session.flush()
    session.add(
        Product1CSkipped(
            code="10404",
            reason="purchased",
            decided_by="test",
        )
    )
    b, row = await _invalid_row(
        session,
        section,
        sku="",
        source_code="10404",
        raw_values=["10404", "Покупное изделие", "шт", "", "9"],
    )

    response = await client.post(
        _resolve_url(b, row), json={"product_id": product.id}
    )

    assert response.status_code == 200, response.text
    assert "реестре исключений" in response.json()["warnings"][0]
    assert await session.scalar(
        select(func.count()).select_from(Product1CSkipped)
    ) == 0


async def test_resolve_unknown_row_or_product_is_404(
    client, session: AsyncSession
) -> None:
    product = _product("RES-404")
    section = _section("RES-404-LOC")
    session.add_all([product, section])
    await session.flush()
    b, row = await _invalid_row(
        session, section, sku="Нет такого", raw_values=["Нет такого", "1"]
    )

    missing_row = await client.post(
        f"/api/stock/import/remainders/batches/{b.id}/rows/{row.id + 999}/resolve",
        json={"product_id": product.id},
    )
    missing_product = await client.post(
        _resolve_url(b, row), json={"product_id": product.id + 999}
    )
    # Строка ищется внутри батча: чужой батч — тоже 404.
    other_action = await action_journal_service.log(
        session, action_type="import_remainders"
    )
    other_batch = StockImportBatch(
        action_id=other_action.id,
        location_id=section.id,
        status=StockImportBatchStatus.APPLIED,
    )
    session.add(other_batch)
    await session.commit()
    foreign_row = await client.post(
        _resolve_url(other_batch, row), json={"product_id": product.id}
    )

    assert missing_row.status_code == 404, missing_row.text
    assert missing_product.status_code == 404, missing_product.text
    assert foreign_row.status_code == 404, foreign_row.text


async def test_viewer_cannot_resolve_row(client, session: AsyncSession) -> None:
    """Сопоставление — правка справочника: viewer получает 403."""
    product = _product("RES-RIGHTS")
    section = _section("RES-RIGHTS-LOC")
    session.add_all([product, section])
    await session.flush()
    b, row = await _invalid_row(
        session, section, sku="Уголок 50*50", raw_values=["Уголок 50*50", "2"]
    )
    _, headers = await user_headers(session, UserRole.viewer, "resolve_viewer")

    response = await client.post(
        _resolve_url(b, row), json={"product_id": product.id}, headers=headers
    )

    assert response.status_code == 403, response.text
    kept = await session.get(StockImportRow, row.id)
    await session.refresh(kept)
    assert kept.status == StockImportRowStatus.INVALID.value


async def test_operator_cannot_resolve_row(client, session: AsyncSession) -> None:
    """Права — как у правки карточки (``REFERENCES_WRITER_ROLES``), не WRITER."""
    product = _product("RES-OPERATOR-RIGHTS")
    section = _section("RES-OPERATOR-RIGHTS-LOC")
    session.add_all([product, section])
    await session.flush()
    b, row = await _invalid_row(
        session, section, sku="Уголок 50*50", raw_values=["Уголок 50*50", "2"]
    )
    _, headers = await user_headers(session, UserRole.operator, "resolve_operator")

    response = await client.post(
        _resolve_url(b, row), json={"product_id": product.id}, headers=headers
    )

    assert response.status_code == 403, response.text
    assert await session.scalar(
        select(func.count()).select_from(ProductSourceName)
    ) == 0


# ─── Подсказки оператору (спека §6) ──────────────────────────────────────────


async def test_source_name_suggestions_return_candidates_without_binding(
    client, session: AsyncSession
) -> None:
    """Вхождение имени артикула в текст — подсказка; ничего не привязывается."""
    short = _product("SUG-A", name="Уголок 50")
    long = _product("SUG-B", name="Уголок 50*50")
    session.add_all([short, long, _product("SUG-C", name="Круглая труба")])
    await session.commit()

    response = await client.get(
        "/api/products/source-name-suggestions",
        params={"text": "Уголок 50*50 3,0 алюминий"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    # Сначала более длинное (точное) имя, затем короткое; чужое не попадает.
    assert [row["sku"] for row in body] == ["SUG-B", "SUG-A"]
    assert set(body[0]) == {"id", "sku", "name"}
    assert body[0]["id"] == long.id
    assert await session.scalar(
        select(func.count()).select_from(ProductSourceName)
    ) == 0


async def test_source_name_suggestions_are_capped_at_ten(
    client, session: AsyncSession
) -> None:
    """Список кандидатов не длиннее десяти — решение всё равно за оператором."""
    text = " ".join(f"Мат-{index:02d}" for index in range(12))
    session.add_all([_product(f"SUG-{index}", name=f"Мат-{index:02d}") for index in range(12)])
    await session.commit()

    response = await client.get(
        "/api/products/source-name-suggestions", params={"text": text}
    )

    assert response.status_code == 200, response.text
    assert len(response.json()) == 10


async def test_source_name_suggestions_empty_text_is_empty_list(
    client, session: AsyncSession
) -> None:
    session.add(_product("SUG-EMPTY", name="Уголок"))
    await session.commit()

    response = await client.get(
        "/api/products/source-name-suggestions", params={"text": "   "}
    )

    assert response.status_code == 200, response.text
    assert response.json() == []


async def test_source_name_suggestions_are_readable_by_viewer(
    client, session: AsyncSession
) -> None:
    """Подсказки — чтение карточки: viewer видит их, как и каталог."""
    session.add(_product("SUG-VIEWER", name="Уголок 50"))
    await session.commit()
    _, headers = await user_headers(session, UserRole.viewer, "suggest_viewer")

    response = await client.get(
        "/api/products/source-name-suggestions",
        params={"text": "Уголок 50*50"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    assert [row["sku"] for row in response.json()] == ["SUG-VIEWER"]


