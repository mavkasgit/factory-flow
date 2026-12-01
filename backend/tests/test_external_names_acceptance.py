"""Приёмка внешних наименований 1С на трёх артикулах (#529).

Спека: ``docs/specs/external-names-1c.md`` §8, ADR-0089.

Сквозной сценарий идёт через публичные ручки, а не через внутренние функции:
ручной файл → предпросмотр и применение → история батча → сопоставление строк
оператором → повторный импорт того же файла. Отдельно проверяется конфликт
двух явных привязок: код 1С к одному артикулу, внешнее наименование к другому.

Ожидания §8:
1. три свободных наименования без реестра — ``invalid``;
2. после ``resolve`` строки ``valid``, повторный импорт находит их без оператора;
3. ``Итого`` — ``skipped/service_row``, а не ``invalid``;
4. расхождение кода и наименования — ``409`` без перепривязки.
"""
from __future__ import annotations

from io import BytesIO

from app.models import (
    Product,
    Product1CCode,
    ProductLength,
    ProductSourceName,
    ProductType,
    Section,
)
from app.stock.import_models import (
    StockImportBatch,
    StockImportRow,
    StockImportRowStatus,
)
from app.stock.models import StockTransaction
from httpx import AsyncClient
from openpyxl import Workbook
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers.osv import XLSX_MIME, make_osv_workbook, osv_row

BATCH_URL = "/api/stock/import/remainders/batches/{batch_id}"


# ─── Синтетические источники и справочник ─────────────────────────────────────


def _manual_workbook(rows: list[tuple]) -> bytes:
    """Ручной шаблон остатков: «Артикул | Количество | Комментарий»."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Остатки"
    ws.append(["Артикул", "Количество", "Комментарий"])
    for row in rows:
        ws.append(list(row))
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def _product(
    session: AsyncSession,
    sku: str,
    name: str,
    *,
    lengths: tuple[int, ...] = (),
) -> Product:
    product = Product(
        sku=sku,
        name=name,
        type=ProductType.finished_good,
        unit="pcs",
        is_active=True,
    )
    session.add(product)
    await session.flush()
    for index, length_mm in enumerate(lengths):
        session.add(
            ProductLength(
                product_id=product.id,
                length_mm=length_mm,
                is_primary=index == 0,
            )
        )
    await session.flush()
    return product


async def _section(session: AsyncSession, code: str, name: str) -> Section:
    section = Section(
        code=code, name=name, type="raw_stock", is_active=True, sort_order=0
    )
    session.add(section)
    await session.flush()
    return section


async def _post_manual(
    client: AsyncClient, section: Section, content: bytes
):
    return await client.post(
        "/api/stock/import/remainders",
        files={"file": ("remainders.xlsx", content, XLSX_MIME)},
        data={"location_id": str(section.id), "skip_invalid": "true"},
    )


async def _batch_detail(client: AsyncClient, batch_id: int) -> dict:
    response = await client.get(BATCH_URL.format(batch_id=batch_id))
    assert response.status_code == 200, response.text
    return response.json()


def _resolve_url(batch_id: int, row_id: int) -> str:
    return (
        f"/api/stock/import/remainders/batches/{batch_id}"
        f"/rows/{row_id}/resolve"
    )


# ─── §8.1–8.3: invalid → resolve → повторный импорт без оператора ─────────────


async def test_manual_three_names_resolve_then_reimport_without_operator(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Три свободных имени — invalid, после сопоставления повторный импорт valid."""
    section = await _section(session, "ACCEPT-LOC", "Склад приёмки")
    u5050 = await _product(session, "У5050", "Уголок 50*50")
    u1212 = await _product(session, "У1212", "Уголок 12*12")
    pipe = await _product(
        session,
        "Кр.труба 20мм",
        "Круглая труба 20 мм",
        lengths=(1000, 2000, 3000),
    )
    await session.commit()

    content = _manual_workbook(
        [
            ("Уголок 50*50 3,0 алюминий", 10, ""),
            ("Уголок 12*12*2 3,0", 4, ""),
            ("Круглая труба 20 мм 3,0 алюминий", 3, ""),
            ("Итого", 17, ""),
        ]
    )
    expected = {
        "Уголок 50*50 3,0 алюминий": u5050,
        "Уголок 12*12*2 3,0": u1212,
        "Круглая труба 20 мм 3,0 алюминий": pipe,
    }

    # ── Предпросмотр: три invalid и служебная строка с причиной ─────────────
    preview = await client.post(
        "/api/stock/import/remainders/preview",
        files={"file": ("remainders.xlsx", content, XLSX_MIME)},
        data={"location_id": str(section.id), "limit": "50"},
    )
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    assert preview_body["summary"]["invalid"] == 3
    assert preview_body["summary"]["skipped"] == 1
    assert preview_body["summary"]["valid"] == 0

    preview_by_sku = {item["sku"]: item for item in preview_body["items"]}
    for source_name in expected:
        item = preview_by_sku[source_name]
        assert item["status"] == "invalid"
        assert item["product_id"] is None
        assert any("not found" in error for error in item["errors"])
    service = preview_by_sku["Итого"]
    assert service["status"] == "skipped"
    assert service["skip_reason"] == "service_row"
    assert service["errors"] == []

    # ── Применение: ни одной проводки по нераспознанным строкам ─────────────
    applied = await _post_manual(client, section, content)
    assert applied.status_code == 200, applied.text
    applied_body = applied.json()
    assert applied_body["success"] is True
    assert applied_body["imported_count"] == 0
    assert applied_body["transaction_ids"] == []
    batch_id = applied_body["batch_id"]
    assert batch_id is not None

    assert await session.scalar(
        select(func.count()).select_from(StockTransaction)
    ) == 0

    detail = await _batch_detail(client, batch_id)
    assert detail["batch"]["imported_rows"] == 0
    # Три ошибки + «Итого»: служебная строка не вердикт, но и не импорт.
    assert detail["batch"]["skipped_rows"] == 4
    assert len(detail["rows"]) == 3
    for row in detail["rows"]:
        assert row["status"] == "invalid"
        assert row["product_id"] is None
        assert row["matched_sku"] is None

    batch = await session.get(StockImportBatch, batch_id)
    await session.refresh(batch)
    assert batch.summary["skipped_service_row"] == 1

    # ── Оператор сопоставляет три строки ───────────────────────────────────
    rows_by_sku = {row["sku"]: row for row in detail["rows"]}
    assert set(rows_by_sku) == set(expected)

    for source_name, product in expected.items():
        resolved = await client.post(
            _resolve_url(batch_id, rows_by_sku[source_name]["row_id"]),
            json={"product_id": product.id},
        )
        assert resolved.status_code == 200, resolved.text
        resolved_body = resolved.json()
        assert resolved_body["status"] == "valid"
        assert resolved_body["product_id"] == product.id
        assert resolved_body["matched_sku"] == product.sku
        assert resolved_body["errors"] == []

    registered = (
        await session.scalars(
            select(ProductSourceName).order_by(ProductSourceName.id)
        )
    ).all()
    assert [row.name_raw for row in registered] == list(expected)
    assert {row.product_id for row in registered} == {
        u5050.id,
        u1212.id,
        pipe.id,
    }
    assert all(row.source == "manual" for row in registered)

    # ── Повторный импорт: те же строки valid без оператора ─────────────────
    again = await _post_manual(client, section, content)
    assert again.status_code == 200, again.text
    again_body = again.json()
    assert again_body["success"] is True
    assert again_body["imported_count"] == 3
    assert len(again_body["transaction_ids"]) == 3

    again_detail = await _batch_detail(client, again_body["batch_id"])
    assert again_detail["batch"]["imported_rows"] == 3
    assert len(again_detail["rows"]) == 3
    for row in again_detail["rows"]:
        product = expected[row["sku"]]
        assert row["status"] == "valid"
        assert row["product_id"] == product.id
        assert row["matched_sku"] == product.sku
        assert row["errors"] == []


# ─── §8.4: код 1С и внешнее имя указывают на разные артикулы ─────────────────


async def test_code_bound_to_a_and_source_name_to_b_conflict_409(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Две явные привязки расходятся: resolve — 409, реестр и строка целы."""
    section = await _section(session, "CONFLICT-LOC", "Склад конфликта")
    by_code = await _product(session, "CONF-CODE", "Уголок 12*12")
    by_name = await _product(session, "CONF-NAME", "Уголок 12*12 (внешний)")
    session.add(Product1CCode(product_id=by_code.id, code="10202"))
    await session.commit()

    # Внешнее наименование регистрируется через карточку артикула (T4).
    bound = await client.post(
        f"/api/products/{by_name.id}/source-names",
        json={"name": "Уголок 12*12*2 3,0"},
    )
    assert bound.status_code == 201, bound.text

    content = make_osv_workbook(
        [osv_row("10202", "Уголок 12*12*2 3,0", "шт", 4)]
    )
    applied = await client.post(
        "/api/stock/import/remainders",
        files={"file": ("osv.xlsx", content, XLSX_MIME)},
        data={"location_id": str(section.id), "skip_invalid": "true"},
    )
    assert applied.status_code == 200, applied.text
    applied_body = applied.json()
    assert applied_body["imported_count"] == 0

    detail = await _batch_detail(client, applied_body["batch_id"])
    row = detail["rows"][0]
    assert row["status"] == "invalid"
    assert row["product_id"] is None
    assert "выберите артикул вручную" in " ".join(row["errors"])

    registry_before = [
        (entry.id, entry.product_id, entry.name_norm)
        for entry in (
            await session.scalars(
                select(ProductSourceName).order_by(ProductSourceName.id)
            )
        ).all()
    ]

    url = _resolve_url(applied_body["batch_id"], row["row_id"])

    # Оператор идёт за наименованием (B) — код говорит A: перепривязки нет.
    by_name_response = await client.post(url, json={"product_id": by_name.id})
    assert by_name_response.status_code == 409, by_name_response.text
    by_name_detail = by_name_response.json()["detail"]
    assert by_name_detail["product_sku"] == "CONF-NAME"
    assert by_name_detail["conflicting_sku"] == "CONF-CODE"

    # Оператор идёт за кодом (A) — наименование занято B: тоже отказ.
    by_code_response = await client.post(url, json={"product_id": by_code.id})
    assert by_code_response.status_code == 409, by_code_response.text
    by_code_detail = by_code_response.json()["detail"]
    assert by_code_detail["product_sku"] == "CONF-CODE"
    assert by_code_detail["conflicting_sku"] == "CONF-NAME"

    registry_after = [
        (entry.id, entry.product_id, entry.name_norm)
        for entry in (
            await session.scalars(
                select(ProductSourceName).order_by(ProductSourceName.id)
            )
        ).all()
    ]
    assert registry_after == registry_before

    kept = await session.get(StockImportRow, row["row_id"])
    await session.refresh(kept)
    assert kept.status == StockImportRowStatus.INVALID.value
    assert kept.product_id is None
    assert kept.matched_sku is None
    assert kept.errors == row["errors"]
