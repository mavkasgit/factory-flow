"""Материализация подобранного маршрута в позицию (#548).

Почему так
----------
Подпись «Маршрута» собирает :func:`app.services.route_matcher.resolve_position_route`:
явное назначение позиции, динамическая пересборка по профилю и подбор по
``RouteSelectionRule``. В SQL это выражение не переносится (правила читают
произвольный payload), поэтому фильтр ``route_name``, сортировка ``route`` и
справочник значений читали сохранённый ``route_id`` и расходились с ячейкой.

Решение владельца — хранить подобранный маршрут в позиции. Резолвер остаётся
единственным источником значения; этот модуль только записывает его итог в
``route_resolved_id``/``route_resolved_name`` и ставит ``route_resolved_at``.
Читатели (обе таблицы и оба справочника) берут ``route_resolved_*``, а
``route_id`` остаётся входом резолва — поэтому явное назначение не
перетирается, а сброс маршрута снова отдаёт позицию правилам.

Точки инвалидации
-----------------
Значение меняется в этих местах, и все они зовут этот модуль:

* импорт/повторный импорт и откат сета — ``production_plan_service``;
* подготовка импорта, создавшая новые маршруты, — ``plan_import_service``;
* ручное назначение и сброс маршрута — ``batch-assign-route``;
* правка самого маршрута: имя, активность, удаление, этапы, порядок —
  ``routes.py`` и уборка сирот;
* правка профиля правил (разделы, шаблон имени) — ``route_rule_profiles.py``;
* правка правил подбора, включая глобальные — ``route_selection_rules.py``;
* правка артикула: правила и сборка читают поля продукта — ``products.py``;
* правка участка (тип/активность) и справочника его операций —
  ``sections.py``: сборка берёт оттуда этапы, имена и сигнатуру.

Пропущенная точка = устаревшее значение в ячейке, фильтре и справочнике, то
есть новый баг вместо починенного. Поэтому здесь нет «умного» кеша: каждая
функция пересчитывает ровно тот срез, который задела правка, тем же батчевым
резолвером, что и чтение.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.imports import ImportBatch
from app.models.production_plan import PlanPosition
from app.services.position_route_batch import resolve_position_routes_batch
from app.services.route_matcher import ResolvedRouteInfo

#: Размер порции при пересчёте среза: позиции грузятся и обновляются пачками,
#: чтобы правка правил на большом плане не собирала весь план в память.
SNAPSHOT_CHUNK = 500


def store_resolved_route(
    position: PlanPosition,
    info: ResolvedRouteInfo,
    *,
    at: datetime | None = None,
) -> None:
    """Записать итог резолва в позицию. ``at`` — общая метка на пачку."""
    position.route_resolved_id = info.route_id
    position.route_resolved_name = info.route_name
    position.route_resolved_at = at or datetime.now(UTC)


async def refresh_position_route_snapshots(
    db: AsyncSession,
    positions: Iterable[PlanPosition],
) -> int:
    """Пересчитать материализованный маршрут для перечисленных позиций.

    Тот же :func:`resolve_position_routes_batch`, что и у читателей: одна копия
    правил, а не вторая. Возвращает число обновлённых позиций.
    """
    position_list = [position for position in positions if position is not None]
    if not position_list:
        return 0
    # Один и тот же объект может прийти дважды (позицию тронули два элемента
    # сета/две ручки): резолвить её второй раз незачем.
    position_list = list({id(position): position for position in position_list}.values())
    resolved = await resolve_position_routes_batch(db, position_list)
    at = datetime.now(UTC)
    updated = 0
    for position in position_list:
        info = resolved.get(position.id)
        if info is None:  # pragma: no cover - резолвер отвечает по каждой
            continue
        store_resolved_route(position, info, at=at)
        updated += 1
    await db.flush()
    return updated


async def refresh_positions_route_snapshots(
    db: AsyncSession, position_ids: Iterable[int]
) -> int:
    """Пересчитать перечисленные позиции по id (импорт, ручное назначение)."""
    ids = sorted({int(position_id) for position_id in position_ids})
    if not ids:
        return 0
    positions = (
        await db.execute(
            select(PlanPosition)
            .where(PlanPosition.id.in_(ids), PlanPosition.deleted_at.is_(None))
            .order_by(PlanPosition.id)
        )
    ).scalars().all()
    return await refresh_position_route_snapshots(db, positions)


async def _refresh_where(db: AsyncSession, condition) -> int:
    """Пересчитать все неудалённые позиции под условием, порциями."""
    total = 0
    last_id = 0
    while True:
        chunk = (
            await db.execute(
                select(PlanPosition)
                .where(
                    condition,
                    PlanPosition.id > last_id,
                    PlanPosition.deleted_at.is_(None),
                )
                .order_by(PlanPosition.id)
                .limit(SNAPSHOT_CHUNK)
            )
        ).scalars().all()
        if not chunk:
            break
        total += await refresh_position_route_snapshots(db, chunk)
        last_id = chunk[-1].id
    return total


def _positions_resolved_by_rules(profile_id: int | None):
    """Позиции, чей маршрут зависит от правил подбора профиля ``profile_id``.

    Подбор читает глобальные правила вместе с правилами профиля, поэтому
    правка глобального правила задевает все позиции, которые до подбора
    доходят (``route_id`` пуст) или которые строятся по профилю. Правка
    правила профиля ``P`` — позиции профиля ``P`` и позиции без профиля,
    чей батч импорта подбирал по ``P``.
    """
    if profile_id is None:
        return or_(
            PlanPosition.route_id.is_(None),
            PlanPosition.route_profile_id.isnot(None),
        )
    batch_ids = select(ImportBatch.id).where(
        ImportBatch.rule_profile_id == profile_id
    )
    return or_(
        PlanPosition.route_profile_id == profile_id,
        and_(
            PlanPosition.route_id.is_(None),
            PlanPosition.import_batch_id.in_(batch_ids),
        ),
    )


def _positions_affected_by_route(route_id: int):
    """Позиции, чей резолв смотрит на маршрут ``route_id``.

    Ссылающиеся напрямую — сохранённое назначение и прошлый резолв. Плюс все,
    кто доходит до подбора или пересборки: имя/этапы/активность маршрута
    входят в набор кандидатов и в поиск по идентичности, поэтому правка одного
    маршрута может сменить результат у любой такой позиции.
    """
    return or_(
        PlanPosition.route_id == route_id,
        PlanPosition.route_resolved_id == route_id,
        PlanPosition.route_profile_id.isnot(None),
        PlanPosition.route_id.is_(None),
    )


async def refresh_selection_reachable_route_snapshots(db: AsyncSession) -> int:
    """Пересчёт всех позиций, доходящих до подбора/пересборки.

    Нужен там, где меняется не один маршрут, а набор кандидатов целиком:
    порядок маршрутов (``POST /routes/reorder``) — подбор берёт кандидатов в
    порядке ``sort_order, id``.
    """
    return await _refresh_where(db, _positions_resolved_by_rules(None))


async def refresh_dynamic_build_route_snapshots(db: AsyncSession) -> int:
    """Пересчёт позиций, которые строятся по профилю (``route_profile_id``).

    Справочник операций участка и тип участка входят в пересобранный маршрут:
    имя, состав этапов и сигнатуру. Подбор по правилам их не читает, поэтому
    срез уже, чем ``refresh_selection_reachable_route_snapshots``.
    """
    return await _refresh_where(db, PlanPosition.route_profile_id.isnot(None))


async def refresh_route_scope_route_snapshots(
    db: AsyncSession, route_id: int
) -> int:
    """Пересчёт после правки маршрута: имя, активность, этапы, порядок."""
    return await _refresh_where(db, _positions_affected_by_route(route_id))


async def refresh_profile_route_snapshots(
    db: AsyncSession, profile_id: int
) -> int:
    """Пересчёт после правки профиля правил: разделы, шаблон имени."""
    batch_ids = select(ImportBatch.id).where(
        ImportBatch.rule_profile_id == profile_id
    )
    condition = or_(
        PlanPosition.route_profile_id == profile_id,
        and_(
            PlanPosition.route_id.is_(None),
            PlanPosition.import_batch_id.in_(batch_ids),
        ),
    )
    return await _refresh_where(db, condition)


async def refresh_selection_rule_route_snapshots(
    db: AsyncSession, profile_id: int | None
) -> int:
    """Пересчёт после создания/правки/удаления правила подбора."""
    return await _refresh_where(db, _positions_resolved_by_rules(profile_id))


async def refresh_product_route_snapshots(
    db: AsyncSession, product_id: int
) -> int:
    """Пересчёт позиций артикула: правила и сборка читают его поля."""
    return await _refresh_where(db, PlanPosition.product_id == product_id)


async def collect_route_scope_position_ids(
    db: AsyncSession, route_id: int
) -> list[int]:
    """id позиций, которые надо пересчитать после удаления маршрута.

    Для удаления нельзя спрашивать ``route_id == route`` после него:
    ссылающиеся позиции уже снесены или обнулены (``SET NULL``). Список
    собирается до удаления, а пересчитывается после.
    """
    return list(
        (
            await db.execute(
                select(PlanPosition.id)
                .where(
                    _positions_affected_by_route(route_id),
                    PlanPosition.deleted_at.is_(None),
                )
                .order_by(PlanPosition.id)
            )
        ).scalars().all()
    )
