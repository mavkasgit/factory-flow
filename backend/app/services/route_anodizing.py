"""Предикат «в маршруте есть анодирование» (ADR-0085).

Подвес — оснастка ванны анодирования: норма существует только у задания,
чей маршрут содержит участок ``ANODIZING``. Правило живёт здесь одно: им
пользуются чтение плана, доска, импорт и валидация, чтобы «есть / нет /
маршрут неизвестен» не расходились между ними.

Трёхзначность — на вызывающем: :func:`has_anodizing_sections` отвечает на
вопрос о составе известного маршрута, а ``None`` (маршрут ещё не разрешён)
означает «неизвестно» и прежнее поведение, а не «анодирования нет».
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.route import RouteStage
from app.models.section import Section

#: Код участка ванны анодирования — единственного места, где нужен подвес.
ANODIZING_SECTION_CODE = "ANODIZING"


def is_anodizing_section_code(section_code: str | None) -> bool:
    """Код участка — анодирование."""
    return section_code == ANODIZING_SECTION_CODE


def has_anodizing_sections(section_codes: Iterable[str | None]) -> bool:
    """Есть ли в составе маршрута участок анодирования (ADR-0085)."""
    return any(is_anodizing_section_code(code) for code in section_codes)


async def routes_with_anodizing(
    db: AsyncSession, route_ids: Iterable[int | None]
) -> set[int]:
    """Идентификаторы маршрутов, в этапах которых есть ``ANODIZING``.

    Один запрос на пачку маршрутов: норма подвеса решается составом маршрута,
    поэтому проверка нужна и на чтении плана, и на импорте, и в валидации.
    """
    ids = {route_id for route_id in route_ids if route_id is not None}
    if not ids:
        return set()
    rows = await db.execute(
        select(RouteStage.route_id)
        .join(Section, Section.id == RouteStage.section_id)
        .where(
            RouteStage.route_id.in_(ids),
            Section.code == ANODIZING_SECTION_CODE,
        )
    )
    return set(rows.scalars().all())
