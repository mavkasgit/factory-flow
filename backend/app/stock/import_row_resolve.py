"""Сопоставление нераспознанной строки истории импорта с артикулом (#525).

Спека: ``docs/specs/external-names-1c.md`` §6, ADR-0089.

Оператор выбирает артикул для строки, которую каскад импорта не разобрал.
Решение фиксируется в реестре ``product_source_names``: следующий импорт
находит ту же позицию без оператора. Здесь нет ни второй нормализации, ни
второго каскада — имя берётся тем же способом, что у импорта, а запись делает
``app.services.source_names``.

Порядок проверок важнее порядка записей: сначала читаются все конфликты
(код 1С, уже занятое наименование), и только потом что-то пишется. Поэтому
``409`` не оставляет ни записи в реестре, ни снятой строки реестра исключений,
ни переведённой строки импорта.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import Product, Product1CCode
from app.models.product_1c_skipped import Product1CSkipped
from app.models.user import User
from app.services.action_journal_service import action_journal_service
from app.services.import_normalization import (
    canonicalize_1c_code,
    canonicalize_1c_code_sql,
)
from app.services.product_alias_groups import load_alias_groups
from app.services.source_names import (
    SOURCE_1C_OSV,
    SOURCE_MANUAL,
    SourceNameConflictError,
    find_product_by_source_name,
    is_service_row,
    normalize_source_name,
    normalize_source_name_sql,
    register_source_name,
    source_name_from_row,
)
from app.stock.import_history import ImportHistoryError, get_batch
from app.stock.import_models import StockImportRow, StockImportRowStatus

#: Реестр исключений приоритетнее соответствия (ADR-0089 п.5): явное
#: сопоставление снимает запись, и повторный импорт уже не пропускает строку.
WARNING_SKIPPED_REMOVED = (
    "Строка была в реестре исключений — запись снята: позиция теперь "
    "сопоставляется с артикулом"
)

CODE_CONFLICT = "source_code_conflict"
NAME_CONFLICT = "source_name_conflict"
ROW_NOT_FOUND = "row_not_found"
PRODUCT_NOT_FOUND = "product_not_found"
SOURCE_NAME_MISSING = "source_name_missing"
SERVICE_ROW = "service_row"

#: Тип узла журнала, которым фиксируется решение оператора по строке.
RESOLVE_ACTION_TYPE = "import_row_resolved"


@dataclass(frozen=True, slots=True)
class SourceConflictDetails:
    """Оба SKU конфликта привязок — тело ответа без разбора текста клиентом."""

    product_sku: str
    conflicting_sku: str

    def as_dict(self) -> dict[str, str]:
        """Плоские поля ``detail`` API: клиент читает их, а не сообщение."""
        return asdict(self)


async def resolve_import_row(
    db: AsyncSession,
    batch_id: int,
    row_id: int,
    product_id: int,
    *,
    user: User | None,
) -> StockImportRow:
    """Сопоставить строку батча с артикулом и записать внешнее наименование.

    ``row`` ищется внутри батча: строка чужого батча — ``404``, а не тихая
    правка по глобальному id. Артикул обязан существовать. Конфликт кода 1С
    (другая группа эквивалентов) и уже занятое наименование — ``409`` с обоими
    SKU в ``details``; до этого момента база не меняется.
    """
    batch = await get_batch(db, batch_id)
    row = await db.scalar(
        select(StockImportRow).where(
            StockImportRow.id == row_id,
            StockImportRow.batch_id == batch.id,
        )
    )
    if row is None:
        raise ImportHistoryError(
            f"Строка импорта id={row_id} не найдена в батче {batch_id}",
            code=ROW_NOT_FOUND,
            status_code=404,
        )

    product = await db.get(Product, product_id)
    if product is None:
        raise ImportHistoryError(
            f"Артикул id={product_id} не найден",
            code=PRODUCT_NOT_FOUND,
            status_code=404,
        )

    name = source_name_from_row(
        sku=row.sku,
        source_code=row.source_code,
        raw_values=list(row.raw_values or []),
    )
    if not normalize_source_name(name):
        raise ImportHistoryError(
            "В строке нет исходного наименования: сопоставлять нечего",
            code=SOURCE_NAME_MISSING,
            status_code=422,
        )
    if row.status == "skipped" or is_service_row(name):
        # Служебная строка («Итого», «Всего») — не позиция номенклатуры:
        # записывать её написание за артикулом нельзя, иначе следующий импорт
        # привяжет итог к карточке (спека §5.1).
        raise ImportHistoryError(
            "Служебная строка источника: сопоставлять нечего",
            code=SERVICE_ROW,
            status_code=422,
        )

    groups = await load_alias_groups(db)
    code_product = await _product_bound_to_code(db, row.source_code)
    if (
        code_product is not None
        and code_product.id != product.id
        and groups.group_key(code_product.id) != groups.group_key(product.id)
    ):
        # Две явные привязки расходятся: код не перевешивается молча
        # (ADR-0089 п.4). Решает оператор — здесь только отказ.
        raise ImportHistoryError(
            f"Код {row.source_code} привязан к {code_product.sku}, "
            f"выбран {product.sku}: перепривязка кода — отдельное действие",
            code=CODE_CONFLICT,
            status_code=409,
            details=SourceConflictDetails(
                product_sku=product.sku,
                conflicting_sku=code_product.sku,
            ).as_dict(),
        )

    bound_product_id = await find_product_by_source_name(db, name)
    if bound_product_id is not None and bound_product_id != product.id:
        bound = await db.get(Product, bound_product_id)
        bound_sku = bound.sku if bound is not None else str(bound_product_id)
        raise ImportHistoryError(
            f"Наименование {name!r} уже привязано к артикулу {bound_sku}, "
            f"выбран {product.sku}: перепривязка — отдельное действие",
            code=NAME_CONFLICT,
            status_code=409,
            details=SourceConflictDetails(
                product_sku=product.sku,
                conflicting_sku=bound_sku,
            ).as_dict(),
        )

    # Мутации — только после всех проверок: 409 не оставляет следов.
    try:
        await register_source_name(
            db,
            product.id,
            name,
            source=(
                SOURCE_1C_OSV if row.source_code is not None else SOURCE_MANUAL
            ),
            created_by=user.id if user is not None else None,
        )
    except SourceNameConflictError as exc:  # гонка с параллельным resolve
        raise ImportHistoryError(
            str(exc),
            code=NAME_CONFLICT,
            status_code=409,
            details={"product_sku": product.sku},
        ) from exc

    skipped_removed = await _remove_skipped_entries(
        db, name=name, source_code=row.source_code
    )

    row.product_id = product.id
    row.matched_sku = product.sku
    row.status = StockImportRowStatus.VALID.value
    row.errors = []
    if skipped_removed:
        row.warnings = list(row.warnings or []) + [WARNING_SKIPPED_REMOVED]

    # Решение оператора — доменное действие: узел журнала фиксирует, кто и по
    # какой строке его принял. Каталог собственного журнала не ведёт, поэтому
    # тип узла один на resolve, а не второй «для каталога».
    await action_journal_service.log(
        db,
        action_type=RESOLVE_ACTION_TYPE,
        ref_id=row.id,
        actor=user.username if user is not None else None,
    )

    await db.commit()
    return row


async def _product_bound_to_code(
    db: AsyncSession, source_code: str | None
) -> Product | None:
    """Артикул, к которому привязан код номенклатуры 1С (канонически)."""
    canonical = canonicalize_1c_code(source_code)
    if canonical is None:
        return None
    product_id = await db.scalar(
        select(Product1CCode.product_id).where(
            canonicalize_1c_code_sql(Product1CCode.code) == canonical
        )
    )
    if product_id is None:
        return None
    return await db.get(Product, int(product_id))


async def _remove_skipped_entries(
    db: AsyncSession, *, name: str, source_code: str | None
) -> bool:
    """Снять записи реестра исключений по наименованию или коду строки.

    ``name_norm`` реестра нормализуется SQL-двойником §4, а не сравнением по
    форме записи: исторические записи лежат без правил «х → *» и «20 мм →
    20мм», и точное равенство пропустило бы их. Код сравнивается канонической
    формой: в реестре он мог остаться с ведущими нулями.
    """
    conditions = []
    name_norm = normalize_source_name(name)
    if name_norm:
        conditions.append(
            normalize_source_name_sql(Product1CSkipped.name_norm) == name_norm
        )
    canonical = canonicalize_1c_code(source_code)
    if canonical is not None:
        conditions.append(
            canonicalize_1c_code_sql(Product1CSkipped.code) == canonical
        )
    if not conditions:
        return False

    entries = (
        await db.scalars(select(Product1CSkipped).where(or_(*conditions)))
    ).all()
    if not entries:
        return False
    for entry in entries:
        await db.delete(entry)
    return True


__all__ = ["WARNING_SKIPPED_REMOVED", "resolve_import_row"]
