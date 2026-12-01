"""Общие фикстуры маршрутов для тестов.

Маршрут с участком ``ANODIZING`` нужен нескольким зонам (подвесы #518,
валидация пар, импорт Excel). Один помощник держит форму одинаковой:
участок ищется по коду, маршрут — по имени, повторный вызов не плодит дубли.
"""

from __future__ import annotations

from app.models.route import ProductionRoute, RouteStage
from app.models.section import Section
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

ANODIZING_SECTION_CODE = "ANODIZING"


async def ensure_anodizing_route(
    session: AsyncSession, *, name: str = "Anodizing"
) -> ProductionRoute:
    """Маршрут с одним этапом ``ANODIZING``; повторный вызов возвращает тот же."""
    section = await session.scalar(
        select(Section).where(Section.code == ANODIZING_SECTION_CODE)
    )
    if section is None:
        section = Section(code=ANODIZING_SECTION_CODE, name="Anodizing")
        session.add(section)
        await session.flush()

    route = await session.scalar(
        select(ProductionRoute).where(ProductionRoute.name == name)
    )
    if route is not None:
        return route
    route = ProductionRoute(name=name, is_active=True)
    session.add(route)
    await session.flush()
    session.add(
        RouteStage(route_id=route.id, sequence=1, section_id=section.id, is_final=True)
    )
    await session.flush()
    return route
