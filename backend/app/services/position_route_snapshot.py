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
* пара артикулов (``is_paired_profile``) — ``product_pairs.py``;
* массовая правка каталога и созданные ею пары — ``catalog_import.py``;
* правка участка (тип/активность) и справочника его операций —
  ``sections.py``: сборка берёт оттуда этапы, имена и сигнатуру.

Пропущенная точка = устаревшее значение в ячейке, фильтре и справочнике, то
есть новый баг вместо починенного. Поэтому здесь нет «умного» кеша: каждая
функция пересчитывает ровно тот срез, который задела правка, тем же батчевым
резолвером, что и чтение. Срез выбирается по зависимости, а не «на всякий
случай»: переименование и деактивация маршрута задевают только позиции,
которым он назначен или подобран, а состав этапов — ещё и всех кандидатов.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.imports import ImportBatch
from app.models.production_plan import PlanPosition
from app.services.position_route_batch import resolve_position_routes_batch
from app.services.route_matcher import ResolvedRouteInfo

#: Размер порции при пересчёте среза: позиции грузятся и обновляются пачками,
#: чтобы правка правил на большом плане не собирала весь план в память.
SNAPSHOT_CHUNK = 500

#: Код, которым отвечает материализованная строка, если живой резолв разошёлся
#: со снимком. Значит, точку инвалидации пропустили: ячейка, фильтр и
#: сортировка показывают снимок, а диагностика честно говорит «устарел».
MATERIALIZED_ROUTE_STALE = "route_snapshot_stale"


@dataclass(frozen=True)
class PositionRouteView:
    """Все поля маршрута ответа — из одного источника (снимок или резолв).

    Смешивать нельзя: при пропущенной инвалидации `route_id`/`route_name` из
    снимка показывали один маршрут, а `route_source`/`route_origin` из живого
    резолва — другой, и оператор видел две правды в одной строке.
    """

    route_id: int | None
    route_name: str | None
    source: str
    route_origin: str | None
    route_match_quality: str | None
    route_match_reason: str | None
    route_assigned_at: datetime | None
    route_manual_confirmed_at: datetime | None
    error: str | None


def route_name_expr(fallback):
    """Имя маршрута в SQL — одно выражение для ячейки, фильтра и сортировки.

    Материализованный резолв (#548) — то же значение, что печатает ячейка.
    Строка без материализации (старый INSERT, демо-сид) падает обратно на
    переданный ``fallback``: у страницы строк это имя маршрута из join, у
    списка позиций — скалярный подзапрос (второй join там не нужен).

    Одна копия выражения на оба экрана: разошедшиеся копии снова развели бы
    ячейку и фильтр — ровно тот баг, который закрывает ADR-0090.
    """
    return case(
        (PlanPosition.route_resolved_at.isnot(None), PlanPosition.route_resolved_name),
        else_=fallback,
    )


def _resolved_error(info: ResolvedRouteInfo) -> str | None:
    """Код ошибки маршрута: ошибка резолва, иначе «маршрут не найден»."""
    if info.error:
        return info.error
    if info.route_id is None:
        return "route_not_found"
    return None


def effective_route_view(
    position: PlanPosition, info: ResolvedRouteInfo
) -> PositionRouteView:
    """Поля маршрута ответа из одного источника: снимок, иначе живой резолв.

    Снимок авторитетен для пары id+имя (её читают фильтр, сортировка и
    справочник). Пока живой резолв даёт ту же пару, его диагностика описывает
    тот же маршрут и берётся как есть. Если пара разошлась, провенанс снимка
    восстановить нельзя — он и не нужен: строка помечается «устарел», и
    approve её не пропустит, пока пересчёт не случится.
    """
    if position.route_resolved_at is None:
        return PositionRouteView(
            route_id=info.route_id,
            route_name=info.route_name,
            source=info.source,
            route_origin=info.route_origin,
            route_match_quality=info.route_match_quality,
            route_match_reason=info.route_match_reason,
            route_assigned_at=info.route_assigned_at,
            route_manual_confirmed_at=info.route_manual_confirmed_at,
            error=_resolved_error(info),
        )
    snapshot = (position.route_resolved_id, position.route_resolved_name)
    if snapshot == (info.route_id, info.route_name):
        return PositionRouteView(
            route_id=snapshot[0],
            route_name=snapshot[1],
            source=info.source,
            route_origin=info.route_origin,
            route_match_quality=info.route_match_quality,
            route_match_reason=info.route_match_reason,
            route_assigned_at=info.route_assigned_at,
            route_manual_confirmed_at=info.route_manual_confirmed_at,
            error=_resolved_error(info),
        )
    return PositionRouteView(
        route_id=snapshot[0],
        route_name=snapshot[1],
        source="materialized",
        route_origin=None,
        route_match_quality=None,
        route_match_reason=None,
        route_assigned_at=None,
        route_manual_confirmed_at=None,
        error=MATERIALIZED_ROUTE_STALE,
    )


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
    return _positions_resolved_by_profile(profile_id)


def _positions_resolved_by_profile(profile_id: int):
    """Срез профиля ``P`` — одна копия для правил и для правки самого профиля."""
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


def _positions_bound_to_route(route_id: int):
    """Позиции, у которых этот маршрут — сохранённое назначение или резолв.

    Это и есть весь срез переименования и деактивации: имя маршрута меняет
    только подпись, а деактивированный маршрут перестаёт быть ответом лишь у
    тех, кому он уже ответил. Остальные позиции деактивация не меняет — подбор
    ранжирует оставшихся кандидатов ровно так же, как до неё.
    """
    return or_(
        PlanPosition.route_id == route_id,
        PlanPosition.route_resolved_id == route_id,
    )


def _positions_selectable():
    """Позиции, которые доходят до подбора по правилам (не до пересборки).

    Сортировка маршрутов читается только этим ветвлением резолва: у позиции с
    профилем имя собирается по шаблону и ищется по идентичности (ADR-0051), а
    сохранённое назначение порядок маршрутов не читает вовсе.
    """
    return and_(
        PlanPosition.route_id.is_(None),
        PlanPosition.route_profile_id.is_(None),
    )


def _positions_affected_by_route_edit(route_id: int):
    """Срез правки состава маршрута: этапы меняют набор кандидатов у всех.

    Добавленный или заменённый этап меняет секционную сигнатуру маршрута, а
    значит — результат подбора у позиций, которые до него доходят, и
    пересборку у профильных. Поэтому для этапов срез широкий, в отличие от
    переименования и деактивации.
    """
    return or_(
        _positions_bound_to_route(route_id),
        PlanPosition.route_profile_id.isnot(None),
        PlanPosition.route_id.is_(None),
    )


async def refresh_selection_reachable_route_snapshots(db: AsyncSession) -> int:
    """Пересчёт всех позиций, доходящих до подбора/пересборки.

    Нужен там, где меняется не один маршрут, а набор кандидатов целиком:
    создание маршрута, его активация, импорт, создавший маршруты.
    """
    return await _refresh_where(db, _positions_resolved_by_rules(None))


async def refresh_route_order_route_snapshots(db: AsyncSession) -> int:
    """Пересчёт после смены порядка маршрутов (``POST /routes/reorder``).

    Порядок ``sort_order, id`` читает только подбор по правилам, поэтому
    профильные позиции (пересборка по имени и сигнатуре) в срез не входят.
    """
    return await _refresh_where(db, _positions_selectable())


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
    """Пересчёт после правки состава этапов маршрута."""
    return await _refresh_where(db, _positions_affected_by_route_edit(route_id))


async def refresh_route_dependents_route_snapshots(
    db: AsyncSession, route_id: int
) -> int:
    """Пересчёт позиций, которым этот маршрут — назначение или резолв.

    Переименование (подпись в ячейке/фильтре) и деактивация (маршрут перестал
    быть ответом) задевают ровно этот срез — не весь план.
    """
    return await _refresh_where(db, _positions_bound_to_route(route_id))


async def refresh_profile_route_snapshots(
    db: AsyncSession, profile_id: int
) -> int:
    """Пересчёт после правки профиля правил: разделы, шаблон имени."""
    return await _refresh_where(db, _positions_resolved_by_profile(profile_id))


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
    собирается до удаления, а пересчитывается после. Удаление маршрута, который
    никому не был ответом, не меняет подбор: у остальных кандидатов ранг тот же.
    """
    return list(
        (
            await db.execute(
                select(PlanPosition.id)
                .where(
                    _positions_bound_to_route(route_id),
                    PlanPosition.deleted_at.is_(None),
                )
                .order_by(PlanPosition.id)
            )
        ).scalars().all()
    )
