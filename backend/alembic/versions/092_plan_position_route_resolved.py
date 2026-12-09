"""Материализация подобранного «Маршрута» в позицию (#548).

До этой миграции ``PlanPosition.route_id`` хранил только сохранённое
назначение, а подпись маршрута собиралась резолвом на чтение
(``app.services.route_matcher``). Фильтр ``route_name``, сортировка ``route``
и справочник значений читали join по ``route_id``, поэтому для позиции,
чей маршрут подобран правилами или пересобран по профилю, ячейка показывала
один маршрут, а фильтр её не находил.

Миграция добавляет три колонки:

* ``route_resolved_id`` — маршрут, который вернул резолв;
* ``route_resolved_name`` — подпись ровно в том виде, в каком её показывает
  ячейка (может не совпадать с именем строки ``production_routes``: резолв
  опознаёт маршрут по коду, ADR-0051);
* ``route_resolved_at`` — отметка материализации. NULL значит «строку ещё не
  считали»: читатели падают обратно на сохранённое ``route_id``. Позиция, у
  которой маршрут не подобран, материализуется как ``(NULL, NULL)`` при
  заполненном ``route_resolved_at`` — иначе «не подобрали» было бы неотличимо
  от «ещё не считали».

Бэкфилл — общий резолвер, а не копия правил: тот же
``resolve_position_routes_batch``, что зовут читатели, через синхронный фасад
над соединением миграции. Поэтому ``route_resolved_name`` у профильных
позиций — пересобранное имя, а не просто ``production_routes.name``.

Откат: ``downgrade`` снимает колонки. Данные производные — они заново
считаются бэкфиллом (и точками инвалидации) из ``route_id``/payload, поэтому
откат схемы ничего необратимо не теряет. Для прод-данных пара «до/после» —
по правилу ``docs/deployment.md`` (метка ``#548-route-resolved``): до
миграции ручной бэкап, после — второй; откат данных — восстановление бэкапа
«до», а не ``downgrade``.

Ревизия идёт после ``091_product_source_names`` — предыдущей в линейной
цепочке.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "092_plan_position_route_resolved"
down_revision: str | None = "091_product_source_names"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Сколько позиций пересчитывать за один проход. Резолвер строит снимок
#: справочников на порцию, поэтому слишком большой размер возвращает ту же
#: стоимость, что и полный проход, а маленький — лишние запросы.
_BACKFILL_CHUNK = 500


class _SyncSession:
    """Асинхронный фасад над ``Session`` миграции.

    Резолвер написан на ``AsyncSession``, а alembic выполняет миграции через
    синхронное соединение. Все методы резолвера только ждут ``execute``,
    ``get``, ``scalar`` и ``flush``; фасад отдаёт их результат сразу, поэтому
    корутину можно довести без работающего event loop.
    """

    def __init__(self, session) -> None:
        self._session = session

    async def execute(self, *args, **kwargs):
        return self._session.execute(*args, **kwargs)

    async def scalar(self, *args, **kwargs):
        return self._session.scalar(*args, **kwargs)

    async def get(self, *args, **kwargs):
        return self._session.get(*args, **kwargs)

    def add(self, instance) -> None:
        self._session.add(instance)

    def add_all(self, instances) -> None:
        self._session.add_all(instances)

    async def flush(self) -> None:
        self._session.flush()


def _drive(coroutine):
    """Довести корутину резолвера до конца на синхронном фасаде.

    Настоящая приостановка (Future, sleep, чужой async-клиент) здесь —
    ошибка конфигурации: значит, позвали не тот резолвер. Тогда миграция
    падает, а не молча оставляет позиции без материализованного маршрута.
    """
    try:
        coroutine.send(None)
    except StopIteration as stop:
        return stop.value
    coroutine.close()
    raise RuntimeError(
        "route resolver suspended on a real await; the migration backfill "
        "requires a synchronous session adapter"
    )


def _backfill(connection) -> None:
    """Заполнить ``route_resolved_*`` общим резолвером по всем позициям."""
    from app.models.production_plan import PlanPosition
    from app.services.position_route_snapshot import (
        refresh_position_route_snapshots,
    )
    from sqlalchemy.orm import Session

    session = Session(bind=connection)
    db = _SyncSession(session)
    try:
        last_id = 0
        while True:
            positions = (
                session.execute(
                    sa.select(PlanPosition)
                    .where(PlanPosition.id > last_id)
                    .order_by(PlanPosition.id)
                    .limit(_BACKFILL_CHUNK)
                )
                .scalars()
                .all()
            )
            if not positions:
                return
            # Удалённые позиции в списках не показываются: их материализация
            # никому не нужна, а резолвер для них всё равно бесполезен.
            live = [position for position in positions if position.deleted_at is None]
            if live:
                _drive(refresh_position_route_snapshots(db, live))
            last_id = positions[-1].id
    finally:
        session.close()


def upgrade() -> None:
    # Повторный прогон — не ошибка: миграционные тесты ставят `alembic_version`
    # назад и поднимают `head` снова, и схема к этому моменту уже содержит
    # колонки. Та же идемпотентность, что у бэкфилл-миграций 048/066/091.
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("plan_positions")}
    foreign_keys = {
        fk["name"] for fk in inspector.get_foreign_keys("plan_positions")
    }
    indexes = {index["name"] for index in inspector.get_indexes("plan_positions")}

    if "route_resolved_id" not in columns:
        op.add_column(
            "plan_positions",
            sa.Column("route_resolved_id", sa.BigInteger(), nullable=True),
        )
    if "route_resolved_name" not in columns:
        op.add_column(
            "plan_positions",
            sa.Column("route_resolved_name", sa.String(length=255), nullable=True),
        )
    if "route_resolved_at" not in columns:
        op.add_column(
            "plan_positions",
            sa.Column("route_resolved_at", sa.DateTime(timezone=True), nullable=True),
        )
    fk_name = op.f("fk_plan_positions_route_resolved_id_production_routes")
    if fk_name not in foreign_keys:
        op.create_foreign_key(
            fk_name,
            "plan_positions",
            "production_routes",
            ["route_resolved_id"],
            ["id"],
            ondelete="SET NULL",
        )
    index_name = op.f("ix_plan_positions_route_resolved_id")
    if index_name not in indexes:
        op.create_index(
            index_name,
            "plan_positions",
            ["route_resolved_id"],
            unique=False,
        )

    _backfill(bind)


def downgrade() -> None:
    # Данные производные: колонки снимаются целиком, а значение заново
    # собирается бэкфиллом из route_id/payload. Восстановление прод-данных —
    # бэкап «до» по docs/deployment.md, а не downgrade.
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("plan_positions")}
    foreign_keys = {
        fk["name"] for fk in inspector.get_foreign_keys("plan_positions")
    }
    indexes = {index["name"] for index in inspector.get_indexes("plan_positions")}

    index_name = op.f("ix_plan_positions_route_resolved_id")
    if index_name in indexes:
        op.drop_index(index_name, table_name="plan_positions")
    fk_name = op.f("fk_plan_positions_route_resolved_id_production_routes")
    if fk_name in foreign_keys:
        op.drop_constraint(fk_name, "plan_positions", type_="foreignkey")
    for column in ("route_resolved_at", "route_resolved_name", "route_resolved_id"):
        if column in columns:
            op.drop_column("plan_positions", column)
