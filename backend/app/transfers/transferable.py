"""Сколько можно передать/отправить по (задача, размер) — глубокий модуль (тикет #131).

Один владелец трёхветочного dispatch «со склада / трансформация / обычная
задача». Раньше dispatch существовал дважды — в write-guard
(``transfers/services._get_task_transferable``) и в read-гидраторах ready-page
(``transfers/queries._hydrate_plain_ready_row`` /
``_hydrate_production_ready_row``); связывала их только договорённость
(комментарии «T6»), и расхождение write/read ловилось не тестом, а
прод-балансом. Теперь write и read — два вызывающих одного интерфейса:

- :func:`task_transferable` — write-guard: точечный лимит по (задача, размер).
  Вызывают ``transfer_send``/``correct_transfer``;
- :func:`task_transferable_lines` — read-эквивалент: разворачивание задачи в
  строки бюджета по размерам. Вызывают гидраторы ready-page;
- :func:`task_transferable_lines_bulk` — то же для СПИСКА задач одним
  bulk-проходом (гидраторы ready-page без N+1); одиночная версия — тонкая
  делегация к ней;
- :func:`completed_qty_sq` — SQL-форма «произведено/завершено» для set-based
  потребителей (ready-запрос, оракул консистентности);
- :func:`compute_stock_section_transferable` — складская ветка (переехала из
  ``transfers/services`` без изменения семантики);
- :func:`stock_line_bulk` — складская ветка списком: три групповых запроса
  вместо трёх на строку (тикет #290); :func:`stock_line` — тонкая
  делегация к ней.

Три ветки живут ТОЛЬКО здесь:

- **stock** — складской участок (``is_stock_section``): нельзя больше
  плана позиции и больше физического остатка;
- **transform** — задание с выходами спецификации (ADR-0002): строка на
  каждый выход; produced закаплен ``min(output_quantity, produced_by_group)``
  на уровне ``build_output_rows`` (инвариант D2);
- **plain** — обычное задание: net COMPLETE по каждому фактическому габариту
  минус net переданное по нему же (#556); историческая NULL-группа COMPLETE
  читается как ``task.dimensions`` (временный фолбэк).

Выбор формулы — один раз в :meth:`TransferableLine.budget`, по ветке и
финальности участка: финальный этап — отправка (``budget.remaining_send``,
тикеты #96/#119), остальные — передача (``remaining_transform`` /
``remaining_plain``). Комментарии «T6: сведены договорённостью» заменены
типом: оба вызывающих собирают produced из одних источников, а выбор
формулы живёт в одном месте. Единственный остаточный нюанс: точечный
write-guard в transform/plain-ветках вычитает net переданного конкретного
размера, тогда как read-строки получают свою долю через распределение по
выходам — см. докстринг :func:`transform_point_budget`.

Границы тикета #131:

- формулы НЕ дублируются: чистый ярус живёт в ``app.transfers.budget``
  (#106/#119), SQL-ядро net-арифметики — ``stock.ledger.net_quantity_expr``
  (ADR-0017/0018); этот модуль — компоновщик источников, не владелец формул;
- формулы ``services/shopfloor/send_budget.py`` (#128, бюджет отправки с
  финального участка) не тронуты — они остались самостоятельным владельцем
  своего понятия;
- кэш StockProjectionManager (третий adapter) из бюджетной арифметики
  ИСКЛЮЧЁН, а не отложен: plain-produced читается напрямую из ledger (net
  COMPLETE по (задача, размер) + NULL-фолбэк, #556), так что у write- и
  read-путей не остаётся разных источников одного числа.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.dimensions import LENGTH_MM, canonicalize_dimensions, dimensions_equal
from app.models.internal_plan import SectionPlanLine
from app.models.route import RouteStage
from app.models.section import Section
from app.models.work_task import WorkTask
from app.services.route_storage_classifier import is_stock_section
from app.services.shopfloor.operations_transform import (
    get_completed_by_task_dimensions_bulk,
    get_released_by_task_dimensions_bulk,
    get_transferred_by_task_dimensions_bulk,
    get_transform_progress,
    get_transform_progress_bulk,
)
from app.services.shopfloor.output_rows import (
    UsedSource,
    build_output_rows,
    build_task_output_rows,
)
from app.stock import Reason
from app.stock.ledger import net_by_reason, net_quantity_expr
from app.stock.models import StockTransaction
from app.stock.services import _dimensions_hash_key
from app.transfers import budget

__all__ = [
    "BudgetKind",
    "StockLineRequest",
    "StockLineResult",
    "TransferableLine",
    "completed_qty_sq",
    "compute_stock_section_transferable",
    "plain_produced",
    "resolve_budget_kind",
    "stock_line",
    "stock_line_bulk",
    "task_transferable",
    "task_transferable_lines",
    "task_transferable_lines_bulk",
    "transform_lines",
    "transform_point_budget",
]


class BudgetKind(Enum):
    """Ветка dispatch «сколько можно передать по (задача, размер)»."""

    STOCK = "stock"          # складской участок: min(план-остаток, физ. остаток)
    TRANSFORM = "transform"  # задание с выходами спецификации (ADR-0002)
    PLAIN = "plain"          # обычное производственное задание


def _dec(value: Decimal | int | str | None) -> Decimal:
    """Нормализовать количество к Decimal, терпя None (nullable-колонки/скаляры).

    В отличие от ``shopfloor.common._to_decimal``, который требует значения,
    здесь ``None`` осмысленно означает «нет данных» → ``Decimal("0")``.
    """
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal(0)
    return Decimal(str(value))


@dataclass(frozen=True)
class TransferableLine:
    """Строка бюджета по одному размеру: план / произведено / использовано.

    ``produced`` — «произведено по размеру» (для stock — физический остаток,
    для plain — gross COMPLETE задачи); ``used`` — уже переданное
    (TRANSFER_SEND) или уже выпущенное (FINAL_RELEASE на финальном участке).
    """

    kind: BudgetKind
    dims: dict | None
    planned: Decimal
    produced: Decimal
    used: Decimal
    is_final: bool = False

    @property
    def budget(self) -> Decimal:
        """Единственное место выбора формулы бюджета по (ветка, финальность).

        Формулы сами по себе — чистый ярус ``app.transfers.budget`` (#106):
        здесь только выбирается, какая из них применяется к строке.
        """
        if self.kind is BudgetKind.STOCK:
            plan_remaining = max(Decimal(0), self.planned - self.used)
            return budget.remaining_stock(plan_remaining, self.produced)
        if self.is_final:
            return budget.remaining_send(self.produced, self.used)
        if self.kind is BudgetKind.TRANSFORM:
            return budget.remaining_transform(self.produced, self.used)
        return budget.remaining_plain(self.produced, self.used)


# ─── Источники чисел (одни и те же для write- и read-путей) ─────────────────


def completed_qty_sq():
    """Net COMPLETE по задачам — «произведено/завершено» в SQL-форме.

    Компенсация отката завершения вычитается: иначе переданное после отката
    считалось бы произведённым дважды. Публичный примитив модуля (до #131 —
    приватный ``queries._completed_qty_subquery``): ready-запрос и оракул
    консистентности подключают его подзапросом вместо собственных копий.
    """
    return (
        select(
            StockTransaction.task_id,
            func.coalesce(func.sum(net_quantity_expr()), 0).label("completed_qty"),
        )
        .where(StockTransaction.reason == Reason.COMPLETE)
        .group_by(StockTransaction.task_id)
        .subquery("completed_qty_sq")
    )


async def plain_produced(
    db: AsyncSession,
    task: WorkTask,
    *,
    dimensions: dict | None = None,
) -> Decimal:
    """«Произведено» обычной задачи по (задача, размер): net COMPLETE.

    Читает тот же grouped-примитив, что и строки read-пути
    (:func:`get_completed_by_task_dimensions_bulk`) — у write-guard и ready нет
    разных источников одного числа. ``dimensions=None`` — размер задания
    (``task.dimensions``). Исторические COMPLETE без габарита читаются как
    ``task.dimensions`` — временный фолбэк #556: леджер append-only, старые
    проводки не переписываются.
    """
    dims = canonicalize_dimensions(
        dimensions if dimensions is not None else task.dimensions
    )
    groups = (
        await get_completed_by_task_dimensions_bulk(db, [task.id])
    ).get(task.id) or {}
    wanted_keys = {_dimensions_hash_key(dims)}
    # NULL-группа принадлежит размеру задания (#556): складываем её с точной
    # группой task.dimensions, иначе строка размера задания потеряла бы приход.
    if dims is not None and dimensions_equal(dims, task.dimensions):
        wanted_keys.add(None)
    return sum(
        (
            quantity
            for key, (_dims, quantity) in groups.items()
            if key in wanted_keys
        ),
        Decimal(0),
    )


def _plain_produced_by_dimensions(
    task: WorkTask,
    completed: dict[str | None, tuple[dict | None, Decimal]],
) -> dict[str | None, tuple[dict | None, Decimal]]:
    """Произведено plain-задачи по фактическим габаритам с фолбэком NULL.

    Группа COMPLETE без габарита (``dimensions IS NULL``) читается как
    ``task.dimensions`` — временный фолбэк #556. Суммируем её с настоящей
    группой того же размера, чтобы не отдать две ready-строки на один габарит.
    """
    fallback_dims = canonicalize_dimensions(task.dimensions)
    fallback_key = _dimensions_hash_key(fallback_dims)
    merged: dict[str | None, tuple[dict | None, Decimal]] = {}
    for key, (dims, quantity) in completed.items():
        if key is None:
            key, dims = fallback_key, fallback_dims
        total = merged.get(key, (dims, Decimal(0)))[1] + quantity
        merged[key] = (dims, total)
    return merged


def _plain_line_sort_key(
    item: tuple[str | None, tuple[dict | None, Decimal]],
) -> tuple[int, float, str]:
    """Порядок строк plain-задачи: по длине габарита, безразмерная — в конец."""
    key, (dims, _quantity) = item
    length = (dims or {}).get(LENGTH_MM)
    if length is None:
        return (1, 0.0, key or "")
    try:
        return (0, float(length), key or "")
    except (TypeError, ValueError):
        return (1, 0.0, key or "")


async def resolve_budget_kind(
    db: AsyncSession,
    task: WorkTask,
    *,
    section: Section | None = None,
) -> tuple[BudgetKind, Section | None]:
    """Классифицировать задачу по одной из трёх веток dispatch."""
    sec = section if section is not None else await db.get(Section, task.section_id)
    if is_stock_section(sec):
        return BudgetKind.STOCK, sec
    if task.outputs:
        return BudgetKind.TRANSFORM, sec
    return BudgetKind.PLAIN, sec


# ─── Ветка stock ─────────────────────────────────────────────────────────────


async def compute_stock_section_transferable(
    db: AsyncSession, *,
    task: WorkTask,
    section: Section,
    planned_qty: Decimal,
    dimensions: dict | None = None,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Остаток к передаче со склада по паре (строка плана, размер).

    Возвращает ``(transferable, plan_remaining, physical_stock, already_transferred)``.
    Нельзя передать больше плана позиции и больше физического остатка на складе.
    ``already_transferred`` учитывается по размеру (не по строке целиком):
    несколько передач одного размера разрешены, сумма ограничена через
    ``transferable``.

    Ось «пройденные операции» (ADR-0055) — точная, а не суммируемая:
    ``TRANSFER_SEND`` пишется с признаком, выведенным ``record()`` из
    маршрута ИСХОДНОГО задания (``completed_operations_for_task``), и
    списание в ledger идёт по строке баланса с ровно этим признаком.
    Поэтому ``physical_stock`` читается по полному ключу, а не «всего по
    артикулу на участке»: иначе write-guard сообщил бы «передавать можно
    100», а ``StockCommandService`` отказал бы — сырьё и подготовленное
    физически разный материал. Строка склада без плановой привязки даёт
    ``None`` → NULL-группа, куда и пишет неplan-driven путь.

    Тонкая делегация к :func:`stock_line_bulk` — числа считает bulk-ядро
    ветки (#290), второго расчёта здесь нет.
    """
    results = await stock_line_bulk(
        db,
        [StockLineRequest(task=task, section=section, planned_qty=_dec(planned_qty), dims=dimensions)],
    )
    result = results[0]
    return result.line.budget, result.plan_remaining, result.line.produced, result.line.used


async def _stock_plan(
    db: AsyncSession, task: WorkTask
) -> tuple[Decimal, SectionPlanLine | None, SectionPlanLine | None]:
    """План складской задачи, её строка плана и строка-адресат.

    Возвращает строки не для красоты: держатель ссылки обязан передать их
    дальше подсказками ``line=``/``next_line=`` в :func:`stock_line`. Без
    этого объекты умирают вместе с локальными переменными, identity-map их
    отпускает, и :func:`stock_line_bulk` читает ту же строку вторым запросом
    (#299, п. 3).

    Строки читаются ОДНИМ запросом на всю позицию: бюджету складской строки
    нужен и адресат передачи (``sequence + 1``) — граница по приёму на
    следующем этапе (#546), и повторного чтения той же таблицы не будет.
    """
    line: SectionPlanLine | None = None
    next_line: SectionPlanLine | None = None
    line_id = task.section_plan_line_id
    if line_id is not None:
        own_position = (
            select(SectionPlanLine.plan_position_id)
            .where(SectionPlanLine.id == line_id)
            .scalar_subquery()
        )
        by_sequence = {
            position_line.sequence: position_line
            for position_line in (
                await db.execute(
                    select(SectionPlanLine).where(
                        SectionPlanLine.plan_position_id.in_(own_position)
                    )
                )
            ).scalars()
        }
        line = next((l for l in by_sequence.values() if l.id == line_id), None)
        if line is not None:
            next_line = by_sequence.get(line.sequence + 1)
    planned_qty = _dec(task.planned_quantity)
    if line is not None and line.planned_quantity:
        planned_qty = _dec(line.planned_quantity)
    return planned_qty, line, next_line


@dataclass(frozen=True)
class StockLineRequest:
    """Одна складская строка бюджета для bulk-прохода (#290).

    ``dims`` — явный размер передачи (``None`` → габарит задания);
    ``planned_qty`` — план строки (его резолв — забота вызывающего,
    как и у :func:`stock_line`).
    """

    task: WorkTask
    section: Section
    planned_qty: Decimal
    dims: dict | None = None


@dataclass(frozen=True)
class StockLineResult:
    """Бюджет складской строки вместе с планом, из которого он посчитан."""

    line: TransferableLine
    plan_remaining: Decimal


async def stock_line_bulk(
    db: AsyncSession,
    requests: Iterable[StockLineRequest],
    *,
    lines: dict[int, SectionPlanLine] | None = None,
    next_lines: dict[int, SectionPlanLine | None] | None = None,
    stages: dict[int, RouteStage] | None = None,
    consume_ops: dict[tuple[int, int], list[str]] | None = None,
) -> list[StockLineResult]:
    """Складские строки бюджета для СПИСКА запросов одним bulk-проходом (#290).

    Одиночный :func:`stock_line` — тонкий делегат сюда, как
    :func:`task_transferable_lines` делегирует к
    :func:`task_transferable_lines_bulk`. Три групповых запроса вместо
    трёх на строку:

    - net ``TRANSFER_SEND`` сгруппирован по
      ``(section_plan_line_id, dimensions)``; ``dims=None`` у запроса —
      сумма всех групп ключа (в отличие от скалярного
      ``net_by_reason(dims=None)``, где ``None`` значит безразмерную
      NULL-группу, — семантика ``dims`` описана в ``app.stock.ledger``);
    - ``StockBalance`` по (локации, изделию) сгруппирован по
      (габарит, пройденные операции); совпадение с ключом строки
      проверяется в Python теми же hash-ключами, которыми группирует
      ledger (``_dimensions_hash_key`` / ``_completed_operations_hash_key``)
      — это тот же приём, что уже используют bulk-ветки
      ``operations_transform`` и пересчёт баланса в ``stock.services``;
    - «пройденные операции» (ADR-0055) по парам ``(route_id, sequence)``:
      если вызывающий передал подсказку ``consume_ops``, запроса нет вовсе,
      без подсказки — та же выборка ``completed_operations_through_stage``.

    Подсказки ``lines``/``next_lines``/``stages`` — как у
    :func:`task_transferable_lines_bulk`: объекты уже загружены основным
    запросом ready-page; чего не хватает — добирается ОДНИМ запросом на все
    позиции пакета (свои строки и адресаты — там же). Формулы не копируются:
    строку собирает тот же :class:`TransferableLine`, выбор формулы — в его
    ``budget``.

    Возвращает результат ТОГО ЖЕ порядка, что и ``requests``.
    """
    from app.services.material_operations import completed_operations_through_stage
    from app.stock.models import QualityState, StockBalance
    from app.stock.services import (
        _completed_operations_hash_key,
        _dimensions_hash_key,
    )

    req_list = list(requests)
    if not req_list:
        return []

    line_hints = dict(lines) if lines else {}
    next_hints = dict(next_lines) if next_lines else {}
    stage_hints = dict(stages) if stages else {}
    ops_hints = dict(consume_ops) if consume_ops else {}

    requested_line_ids = {
        req.task.section_plan_line_id
        for req in req_list
        if req.task.section_plan_line_id is not None
    }

    # ── Строки плана: подсказки, затем ОДИН запрос на целые позиции ───────
    # Тикет #299: guard не перечитывает строку плана по одной. Грузим строки
    # всех позиций из запроса разом — оттуда же берётся строка-адресат
    # (``sequence + 1``) для «Приёма на следующем этапе» ниже. Если вызывающий
    # знает и свои строки, и адресатов (ready-страница), запроса нет вовсе.
    lines_by_position: dict[tuple[int, int], SectionPlanLine] = {}
    lines_by_id: dict[int, SectionPlanLine] = {}
    if requested_line_ids and not (
        requested_line_ids <= line_hints.keys() and requested_line_ids <= next_hints.keys()
    ):
        own_positions = (
            select(SectionPlanLine.plan_position_id)
            .where(SectionPlanLine.id.in_(requested_line_ids))
            .scalar_subquery()
        )
        for position_line in (
            await db.execute(
                select(SectionPlanLine).where(
                    SectionPlanLine.plan_position_id.in_(own_positions)
                )
            )
        ).scalars():
            lines_by_position[(position_line.plan_position_id, position_line.sequence)] = (
                position_line
            )
            lines_by_id[position_line.id] = position_line

    # ── Строки плана и этапы: подсказки, затем загруженное выше ────────────
    line_by_id: dict[int, SectionPlanLine | None] = {}
    stage_by_id: dict[int, RouteStage | None] = {}
    for req in req_list:
        line_id = req.task.section_plan_line_id
        if line_id not in line_by_id:
            line_by_id[line_id] = line_hints.get(line_id)
            if line_by_id[line_id] is None and line_id is not None:
                line_by_id[line_id] = lines_by_id.get(line_id)
        stage_id = req.task.route_stage_id
        if stage_id not in stage_by_id:
            stage_by_id[stage_id] = stage_hints.get(stage_id)
            if stage_by_id[stage_id] is None and stage_id is not None:
                stage_by_id[stage_id] = await db.get(RouteStage, stage_id)

    # ── Пройденные операции: подсказка, затем одним запросом на пару ───────
    ops_by_pair: dict[tuple[int, int], list[str]] = dict(ops_hints)
    missing_pairs: set[tuple[int, int]] = set()
    for req in req_list:
        line = line_by_id.get(req.task.section_plan_line_id)
        stage = stage_by_id.get(req.task.route_stage_id)
        if line is None or stage is None:
            continue  # признак неизвестен → NULL-группа баланса
        pair = (line.route_id, stage.sequence)
        if pair not in ops_by_pair:
            missing_pairs.add(pair)
    for pair in sorted(missing_pairs):
        ops_by_pair[pair] = await completed_operations_through_stage(
            db, route_id=pair[0], through_sequence=pair[1]
        )
    ops_by_request: list[list[str] | None] = []
    for req in req_list:
        line = line_by_id.get(req.task.section_plan_line_id)
        stage = stage_by_id.get(req.task.route_stage_id)
        # Нет привязки к строке/этапу — признак неизвестен (как в
        # completed_operations_for_task): NULL-группа баланса.
        ops_by_request.append(
            None if line is None or stage is None
            else ops_by_pair[(line.route_id, stage.sequence)]
        )

    # ── Строка-адресат: та же позиция, sequence + 1 (#282/#546) ────────────
    # Бюджет складской строки ограничен ещё и приёмом на следующем этапе:
    # выдача пишет TRANSFER_SEND без section_plan_line_id (задания-источника
    # у склада нет), и без этой границы «Готово к передаче» предлагало
    # отправить уже принятый материал повторно. Адресат берётся из подсказки
    # либо из строк позиции, загруженных выше, — отдельного запроса нет.
    next_line_by_line: dict[int, int] = {}
    for line_id, line in line_by_id.items():
        if line is None:
            continue
        if line_id in next_hints:
            hinted_next = next_hints[line_id]
            if hinted_next is not None:
                next_line_by_line[line_id] = hinted_next.id
            continue
        address_line = lines_by_position.get((line.plan_position_id, line.sequence + 1))
        if address_line is not None:
            next_line_by_line[line_id] = address_line.id

    # ── Движение ledger по строкам: один GROUP BY (#299, #546) ────────────
    # Один запрос на обе ветки: net TRANSFER_SEND своей строки и приём
    # TRANSFER_RECEIVE на строке-адресате. Разные причины — разные ключи,
    # поэтому строки ledger читаются один раз, а не дважды.
    line_ids = {
        req.task.section_plan_line_id
        for req in req_list
        if req.task.section_plan_line_id is not None
    }
    net_by_key: dict[tuple[int, str | None], Decimal] = {}
    net_total_by_line: dict[int, Decimal] = {}
    received_by_key: dict[tuple[int, str | None], Decimal] = {}
    received_total_by_line: dict[int, Decimal] = {}
    address_line_ids = set(next_line_by_line.values())
    movement_line_ids = line_ids | address_line_ids
    if movement_line_ids:
        movement_rows = (
            await db.execute(
                select(
                    StockTransaction.section_plan_line_id,
                    StockTransaction.reason,
                    StockTransaction.dimensions,
                    func.coalesce(func.sum(net_quantity_expr()), 0).label("net_quantity"),
                )
                .where(
                    StockTransaction.reason.in_(
                        (Reason.TRANSFER_SEND, Reason.TRANSFER_RECEIVE)
                    ),
                    StockTransaction.section_plan_line_id.in_(movement_line_ids),
                )
                .group_by(
                    StockTransaction.section_plan_line_id,
                    StockTransaction.reason,
                    StockTransaction.dimensions,
                )
            )
        ).all()
        for spl_id, reason, dims_value, qty in movement_rows:
            amount = _dec(qty)
            if reason == Reason.TRANSFER_SEND:
                net_by_key[(spl_id, _dimensions_hash_key(dims_value))] = amount
                net_total_by_line[spl_id] = (
                    net_total_by_line.get(spl_id, Decimal(0)) + amount
                )
                continue
            if amount == 0:
                continue
            key = (spl_id, _dimensions_hash_key(dims_value))
            received_by_key[key] = received_by_key.get(key, Decimal(0)) + amount
            received_total_by_line[spl_id] = (
                received_total_by_line.get(spl_id, Decimal(0)) + amount
            )

    # ── Физический остаток: один запрос по (локации, изделия) ─────────────
    location_ids = {req.section.id for req in req_list}
    product_ids = {req.task.product_id for req in req_list if req.task.product_id is not None}
    # (локация, изделие, признак операций) → {габарит: остаток}
    balance_index: dict[tuple[int, int, str | None], dict[str | None, Decimal]] = {}
    if location_ids and product_ids:
        balance_rows = (
            await db.execute(
                select(
                    StockBalance.location_id,
                    StockBalance.product_id,
                    StockBalance.completed_operations,
                    StockBalance.dimensions,
                    StockBalance.balance_qty,
                )
                .where(
                    StockBalance.location_id.in_(location_ids),
                    StockBalance.product_id.in_(product_ids),
                    StockBalance.balance_qty > 0,
                    StockBalance.quality_state == QualityState.GOOD,
                )
            )
        ).all()
        for loc_id, prod_id, ops_value, dims_value, qty in balance_rows:
            key = (
                loc_id,
                prod_id,
                _completed_operations_hash_key(ops_value),
                _dimensions_hash_key(dims_value),
            )
            per_dims = balance_index.setdefault((key[0], key[1], key[2]), {})
            per_dims[key[3]] = per_dims.get(key[3], Decimal(0)) + _dec(qty)

    # ── Сборка строк: те же источники чисел, что у одиночного пути ─────────
    results: list[StockLineResult] = []
    for index, req in enumerate(req_list):
        # Размер группы: если явный не передан — габарит задания
        # (канонический габарит плана). None = безразмерная legacy-группа.
        dims = req.dims if req.dims is not None else req.task.dimensions
        dims_key = _dimensions_hash_key(dims)
        # net читается по ключу ЗАДАНИЯ (так же, как net_by_reason(
        # section_plan_line_id=task.section_plan_line_id)): строка плана
        # может отсутствовать, а транзакции по её ключу — нет.
        spl_id = req.task.section_plan_line_id
        if dims is None:
            already_transferred = net_total_by_line.get(spl_id, Decimal(0))
        else:
            already_transferred = net_by_key.get((spl_id, dims_key), Decimal(0))

        # Материал мог приехать к адресату выдачей — тогда TRANSFER_SEND на
        # складской строке нет вовсе (#546). Считаем max, а не сумму: при
        # обычной передаче это одна и та же величина.
        next_id = next_line_by_line.get(spl_id) if spl_id is not None else None
        if next_id is not None:
            received_by_next = (
                received_total_by_line.get(next_id, Decimal(0))
                if dims is None
                else received_by_key.get((next_id, dims_key), Decimal(0))
            )
            already_transferred = max(already_transferred, received_by_next)

        plan_remaining = max(Decimal(0), _dec(req.planned_qty) - already_transferred)

        # Тот же признак, что запишет TRANSFER_SEND: маршрут исходного
        # задания до его собственного этапа включительно.
        consume_ops_value = ops_by_request[index]
        groups = balance_index.get(
            (req.section.id, req.task.product_id, _completed_operations_hash_key(consume_ops_value))
        )
        if groups is None:
            physical_stock = Decimal(0)
        elif dims is None:
            physical_stock = sum(groups.values(), Decimal(0))
        else:
            physical_stock = groups.get(dims_key, Decimal(0))

        results.append(
            StockLineResult(
                line=TransferableLine(
                    kind=BudgetKind.STOCK,
                    dims=dims,
                    planned=_dec(req.planned_qty),
                    produced=physical_stock,
                    used=already_transferred,
                ),
                plan_remaining=plan_remaining,
            )
        )
    return results


async def stock_line(
    db: AsyncSession,
    *,
    task: WorkTask,
    section: Section,
    dims: dict | None = None,
    planned_qty: Decimal | None = None,
    line: SectionPlanLine | None = None,
    next_line: SectionPlanLine | None = None,
) -> TransferableLine:
    """Строка бюджета складской задачи — единственная сборка stock-ветки.

    ``dims`` — явный размер передачи (``None`` → габарит задания);
    ``planned_qty`` — явный план (``None`` → план строки плана, затем
    задания). ``line`` — подсказка «строка плана уже прочитана»: передаётся
    в :func:`stock_line_bulk`, чтобы он не читал её повторно (#299, п. 2–3).
    ``next_line`` — та же подсказка для строки-адресата: по ней считается
    приём на следующем этапе (#546).
    И write-guard, и ready-страница со склада получают числа отсюда — второй
    сборки нет ни в services, ни в queries.

    Тонкая делегация к :func:`stock_line_bulk` (#290): одиночный запрос —
    это частный случай bulk-прохода.
    """
    if planned_qty is None:
        planned_qty, line, next_line = await _stock_plan(db, task)
    results = await stock_line_bulk(
        db,
        [StockLineRequest(task=task, section=section, planned_qty=planned_qty, dims=dims)],
        lines={line.id: line} if line is not None else None,
        next_lines={line.id: next_line} if line is not None else None,
    )
    return results[0].line


# ─── Ветки transform / plain ────────────────────────────────────────────────


async def transform_lines(
    db: AsyncSession,
    task: WorkTask,
    *,
    used_source: UsedSource,
    is_final: bool = False,
) -> list[TransferableLine]:
    """Строка бюджета на каждый выход спецификации трансформирующей задачи.

    produced закаплен ``min(output, произведено группы)`` внутри
    ``build_output_rows``; распределение used по строкам одного размера —
    там же (последовательное заполнение, инвариант D2).
    """
    rows = await build_task_output_rows(
        db,
        task_id=task.id,
        outputs=task.outputs or [],
        used_source=used_source,
    )
    return [
        TransferableLine(
            kind=BudgetKind.TRANSFORM,
            dims=row.dimensions,
            planned=row.quantity,
            produced=row.produced_quantity,
            used=row.used_quantity,
            is_final=is_final,
        )
        for row in rows
    ]


async def transform_point_budget(
    db: AsyncSession,
    task: WorkTask,
    *,
    dims: dict | None,
) -> Decimal:
    """Точечный лимит трансформации по размеру (write-guard).

    «Произведено» — суммарно по строкам выхода этого размера (кап
    ``min(output_quantity, произведено группы)`` внутри ``build_output_rows``,
    тот же, что видит read-path); «уже переданное» — net по конкретному
    размеру БЕЗ последовательного распределения по строкам: точечный вопрос
    «сколько можно ещё ЭТОГО размера». При нескольких выходах одного размера
    ответ может быть строже суммы строковых бюджетов read-path —
    унаследованное поведение guard'а (осознанно сохранено в #131).
    """
    progress = await get_transform_progress(db, task.id)
    rows = build_output_rows(task.outputs or [], progress.produced_by_group, {})
    produced_for_dims = sum(
        (
            row.produced_quantity
            for row in rows
            if dimensions_equal(row.dimensions, dims)
        ),
        Decimal(0),
    )
    transferred = await net_by_reason(
        db, reason=Reason.TRANSFER_SEND, task_id=task.id, dims=dims
    )
    return budget.remaining_transform(produced_for_dims, transferred)


# ─── Публичные интерфейсы: read-развёртка и write-guard ─────────────────────


async def task_transferable_lines(
    db: AsyncSession,
    task: WorkTask,
    *,
    section: Section | None = None,
    stage: RouteStage | None = None,
) -> list[TransferableLine]:
    """Все строки бюджета задачи по размерам (read-эквивалент, #131).

    Обычная задача → одна строка (габарит задания); трансформирующая →
    строка на выход спецификации; складская → одна строка (план/остаток).
    ``section``/``stage`` — необязательные подсказки от вызывающего, у которого
    объекты уже загружены (гидраторы ready-page), чтобы не ходить в БД заново.

    Смысл бюджета по финальности участка выбран внутри: финальный этап —
    отправка (FINAL_RELEASE как «использовано», формула ``remaining_send``).

    Тонкая делегация к :func:`task_transferable_lines_bulk` — сборка строк
    живёт в одном месте (follow-up #131).
    """
    lines_by_task = await task_transferable_lines_bulk(
        db,
        [task],
        sections={task.section_id: section} if section is not None else None,
        stages={task.route_stage_id: stage} if stage is not None else None,
    )
    return lines_by_task.get(task.id, [])


async def task_transferable_lines_bulk(
    db: AsyncSession,
    tasks: Iterable[WorkTask],
    *,
    sections: dict[int, Section] | None = None,
    stages: dict[int, RouteStage] | None = None,
    lines: dict[int, SectionPlanLine] | None = None,
) -> dict[int, list[TransferableLine]]:
    """Строки бюджета для СПИСКА задач одним bulk-проходом (follow-up #131).

    Read-эквивалент :func:`task_transferable_lines` без N+1 гидрации
    ready-page:

    - transform — прогресс трансформации (:func:`get_transform_progress_bulk`)
      и net по (задача, размер) для TRANSFER_SEND /
      FINAL_RELEASE — групповыми запросами по всем задачам сразу;
    - plain — net COMPLETE + net переданное по каждому фактическому габариту
      групповым запросом ``WHERE IN`` (:func:`get_completed_by_task_dimensions_bulk`),
      NULL-группа COMPLETE — фолбэк на ``task.dimensions`` (#556).

    Формулы не копируются: строки собирает тот же :class:`TransferableLine`
    с выбором формулы в его ``budget``; классификация задач — тот же
    :func:`resolve_budget_kind`, что у write-guard'а.

    ``sections``/``stages`` — подсказки вызывающего ``{id: объект}``: у
    гидратора ready-page объекты уже загружены основным запросом. Чего не
    хватает — добирается точечным ``db.get`` один раз на РАЗНЫЙ id.
    Складская ветка остаётся построчной (:func:`stock_line`): готовый
    production-запрос ready-page складские секции не выбирает, ветка
    сохранена как safety-net без дублирования формул.

    Возвращает словарь с записью на КАЖДУЮ входную задачу (возможно, пустой
    список) — вызывающему не нужна проверка наличия ключа.
    """
    task_list = list(tasks)
    if not task_list:
        return {}

    sec_hints: dict[int, Section | None] = dict(sections) if sections else {}
    stg_hints: dict[int, RouteStage | None] = dict(stages) if stages else {}

    # Классификация — тот же resolve_budget_kind, что у одиночного пути и
    # write-guard'а; недостающие секции добираются один раз на РАЗНЫЙ id.
    missing_sec_ids = {t.section_id for t in task_list} - set(sec_hints)
    for sec_id in missing_sec_ids:
        sec_hints[sec_id] = await db.get(Section, sec_id)

    kind_by_task: dict[int, BudgetKind] = {}
    stock_tasks: list[WorkTask] = []
    transform_tasks: list[WorkTask] = []
    plain_tasks: list[WorkTask] = []
    for task in task_list:
        if task.id in kind_by_task:  # защита от дублей во входном списке
            continue
        kind, _sec = await resolve_budget_kind(
            db, task, section=sec_hints.get(task.section_id),
        )
        kind_by_task[task.id] = kind
        if kind is BudgetKind.STOCK:
            stock_tasks.append(task)
        elif kind is BudgetKind.TRANSFORM:
            transform_tasks.append(task)
        else:
            plain_tasks.append(task)

    # Финальность нужна только не-складским веткам (как в одиночном пути:
    # со склада передача всегда «не финальная»).
    missing_stage_ids = {
        t.route_stage_id
        for t in transform_tasks + plain_tasks
    } - set(stg_hints)
    for stg_id in missing_stage_ids:
        stg_hints[stg_id] = await db.get(RouteStage, stg_id)

    def _is_final(task: WorkTask) -> bool:
        stg = stg_hints.get(task.route_stage_id)
        return bool(stg.is_final) if stg is not None else False

    result: dict[int, list[TransferableLine]] = {t.id: [] for t in task_list}

    # ── stock: строки плана — одним `IN`, расчёт — одним bulk-проходом (#299) ─
    # Раньше на каждую складскую задачу уходили два `db.get` самой строки
    # плана: в `_stock_planned_qty` и снова внутри `stock_line_bulk`. Здесь
    # сначала берётся подсказка вызывающего (`lines`), добираются только
    # недостающие строки — одним `IN`.
    #
    # И сам `stock_line_bulk` вызывается ОДИН раз на всю складскую выборку,
    # а не по разу на задачу: bulk-ядро внутри всё равно делает по одному
    # запросу на пройденные операции, на net TRANSFER_SEND и на остатки, и
    # вызов со списком из одного элемента покупал ровно те же три запроса
    # на КАЖДУЮ задачу — то есть ветка «bulk» линейно росла вместе с
    # числом складских строк (замер: 9 SQL на задачу, N=1/2/4 → 9/18/36).
    stock_lines_by_id: dict[int, SectionPlanLine] = dict(lines) if lines else {}
    missing_stock_lines = {
        t.section_plan_line_id
        for t in stock_tasks
        if t.section_plan_line_id is not None
        and t.section_plan_line_id not in stock_lines_by_id
    }
    if missing_stock_lines:
        stock_lines_by_id.update(
            {
                row.id: row
                for row in (
                    await db.execute(
                        select(SectionPlanLine).where(
                            SectionPlanLine.id.in_(missing_stock_lines)
                        )
                    )
                ).scalars().all()
            }
        )
    if stock_tasks:
        stock_requests: list[StockLineRequest] = []
        for task in stock_tasks:
            plan_line = stock_lines_by_id.get(task.section_plan_line_id)
            planned_qty = (
                _dec(plan_line.planned_quantity)
                if plan_line is not None and plan_line.planned_quantity
                else _dec(task.planned_quantity)
            )
            stock_requests.append(
                StockLineRequest(
                    task=task,
                    section=sec_hints.get(task.section_id),
                    planned_qty=planned_qty,
                )
            )
        stock_results = await stock_line_bulk(
            db,
            stock_requests,
            lines=stock_lines_by_id,
        )
        for task, stock_result in zip(stock_tasks, stock_results, strict=True):
            result[task.id] = [stock_result.line]

    # ── transform: два bulk-прохода + чистая сборка строк ───────────────────
    final_transform = [t for t in transform_tasks if _is_final(t)]
    open_transform = [t for t in transform_tasks if not _is_final(t)]
    progress_by_task = await get_transform_progress_bulk(
        db, [t.id for t in transform_tasks],
    )
    used_by_task: dict[int, dict[str | None, Decimal]] = {}
    if open_transform:
        used_by_task.update(await get_transferred_by_task_dimensions_bulk(
            db, [t.id for t in open_transform],
        ))
    if final_transform:
        used_by_task.update(await get_released_by_task_dimensions_bulk(
            db, [t.id for t in final_transform],
        ))
    for task in transform_tasks:
        progress = progress_by_task.get(task.id)
        rows = build_output_rows(
            task.outputs or [],
            progress.produced_by_group if progress is not None else {},
            used_by_task.get(task.id) or {},
        )
        is_final = _is_final(task)
        result[task.id] = [
            TransferableLine(
                kind=BudgetKind.TRANSFORM,
                dims=row.dimensions,
                planned=row.quantity,
                produced=row.produced_quantity,
                used=row.used_quantity,
                is_final=is_final,
            )
            for row in rows
        ]

    # ── plain: COMPLETE по фактическим габаритам − отправленное по габариту ──
    # #556: ручная передача пост-трансформ задачи — строка на каждый габарит,
    # которым фактически закрыта задача. NULL-группа COMPLETE читается как
    # task.dimensions (временный фолбэк), леджер при этом не переписывается.
    final_plain = [t for t in plain_tasks if _is_final(t)]
    open_plain = [t for t in plain_tasks if not _is_final(t)]

    completed_by_task: dict[
        int, dict[str | None, tuple[dict | None, Decimal]]
    ] = {}
    if plain_tasks:
        completed_by_task = await get_completed_by_task_dimensions_bulk(
            db, [t.id for t in plain_tasks],
        )

    plain_used_by_task: dict[int, dict[str | None, Decimal]] = {}
    if open_plain:
        plain_used_by_task.update(
            await get_transferred_by_task_dimensions_bulk(
                db, [t.id for t in open_plain],
            )
        )
    if final_plain:
        plain_used_by_task.update(
            await get_released_by_task_dimensions_bulk(
                db, [t.id for t in final_plain],
            )
        )

    for task in plain_tasks:
        is_final = _is_final(task)
        used_by_dimension = plain_used_by_task.get(task.id) or {}
        produced_by_dimension = _plain_produced_by_dimensions(
            task, completed_by_task.get(task.id) or {},
        )
        result[task.id] = [
            TransferableLine(
                kind=BudgetKind.PLAIN,
                dims=dims,
                # План у обычной задачи один на задание: он не разложен по
                # фактическим габаритам, поэтому строка показывает его целиком.
                planned=_dec(task.planned_quantity),
                produced=produced,
                used=used_by_dimension.get(key) or Decimal(0),
                is_final=is_final,
            )
            for key, (dims, produced) in sorted(
                produced_by_dimension.items(), key=_plain_line_sort_key,
            )
        ]

    return result


async def task_transferable(
    db: AsyncSession,
    task: WorkTask,
    *,
    dimensions: dict | None = None,
) -> Decimal:
    """Точечный лимит передачи по (задача, размер) — write-guard (#131).

    Вызывают ``transfer_send``/``correct_transfer``. Финальность участка здесь
    НЕ выбирается: guard отвечает только за передачу, а с финального участка
    следующего шага нет (``transfer_send`` отклоняет раньше), отправка
    охраняется своим модулем ``shopfloor.send_budget`` (#128).

    Ветки:
    - **stock** — :func:`stock_line` с явным размером передачи;
    - **transform** — :func:`transform_point_budget`: произведено по размеру
      тем же капом строк выхода, что видит read-path; «уже переданное» —
      net по конкретному размеру;
    - **plain** — net COMPLETE по этому размеру минус net переданного этого
      размера (``received`` в бюджете не участвует — бывший T6, теперь это
      свойство общей реализации: и read, и write читают одно число из одного
      места). NULL-группа COMPLETE читается как ``task.dimensions`` — тот же
      временный фолбэк, что у строк read-пути (#556).
    """
    kind, sec = await resolve_budget_kind(db, task)

    if kind is BudgetKind.STOCK:
        # Строка плана читается один раз и передаётся подсказкой: иначе
        # `stock_line_bulk` читает её повторно (identity-map отпускает объект,
        # как только умирает локальная ссылка) — #299, п. 3.
        planned_qty, plan_line, plan_next_line = await _stock_plan(db, task)
        line = await stock_line(
            db,
            task=task,
            section=sec,
            dims=dimensions,
            planned_qty=planned_qty,
            line=plan_line,
            next_line=plan_next_line,
        )
        return line.budget

    if kind is BudgetKind.TRANSFORM:
        return await transform_point_budget(
            db, task, dims=canonicalize_dimensions(dimensions),
        )

    dims = canonicalize_dimensions(
        dimensions if dimensions is not None else task.dimensions
    )
    produced = await plain_produced(db, task, dimensions=dims)
    transferred_by_size = await net_by_reason(
        db, reason=Reason.TRANSFER_SEND, task_id=task.id, dims=dims
    )
    return budget.remaining_plain(produced, transferred_by_size)
