from __future__ import annotations

import pytest
from app.models.section import Section
from app.models.spg import SpgSection, SpgStorageKind, StorageProductionGroup
from app.seeds.canon.models import SPGDef
from app.seeds.seeders.spgs_seeder import seed_spgs
from app.seeds.spgs import SPGS_DATA
from sqlalchemy import func, select


def _spg_defs() -> list[SPGDef]:
    """SPGS_DATA в виде типизированных моделей canon."""
    return [SPGDef.model_validate(item) for item in SPGS_DATA]


DEFAULT_SECTIONS = [
    {"code": "RAW_STOCK", "name": "Склад сырья", "sort_order": 10, "type": "raw_stock"},
    {"code": "DRILLING", "name": "Сверловка", "sort_order": 20, "type": "production"},
    {"code": "PRESSING", "name": "Пресс", "sort_order": 30, "type": "production"},
    {"code": "SHOT_BLAST", "name": "Дробеструй", "sort_order": 40, "type": "production"},
    {"code": "ANODIZING", "name": "Анодирование", "sort_order": 50, "type": "production"},
    {"code": "LAMINATION", "name": "Ламинация", "sort_order": 55, "type": "production"},
    {"code": "WIP_STOCK", "name": "Склад полуфабриката", "sort_order": 60, "type": "wip_stock"},
    {"code": "SAWING", "name": "Пила", "sort_order": 70, "type": "production"},
    {"code": "PACKING", "name": "Упаковка", "sort_order": 80, "type": "production"},
    {"code": "FINISHED_STOCK", "name": "Склад готовой продукции", "sort_order": 90, "type": "finished_stock"},
    {"code": "SHIPMENT", "name": "К отгрузке", "sort_order": 100, "type": "finished_stock"},
    {"code": "SHIPPED", "name": "Отправлено", "sort_order": 110, "type": "terminal"},
]


async def _seed_default_sections(session) -> dict[str, Section]:
    sections: dict[str, Section] = {}
    for item in DEFAULT_SECTIONS:
        sec = Section(
            code=item["code"],
            name=item["name"],
            sort_order=item["sort_order"],
            type=item["type"],
            is_active=True,
        )
        session.add(sec)
        sections[item["code"]] = sec
    await session.commit()
    for sec in sections.values():
        await session.refresh(sec)
    return sections


def test_lamination_present_in_spgs_data_between_anodizing_and_packing():
    """ГХП LAMINATION стоит между анодированием (30) и упаковкой (50)."""
    lamination = next(item for item in SPGS_DATA if item["code"] == "LAMINATION")

    assert lamination["name"] == "Ламинация"
    assert lamination["sort_order"] == 40
    assert lamination["section_codes"] == ["LAMINATION"]
    assert lamination["icon"] == "BetweenHorizontalStart"
    assert lamination["icon_color"] == "#8B5CF6"
    # Складской секции у неё нет — прецедент PACKING (#498).
    assert lamination.get("storage_kind") == "wip"

    sort_orders = {item["code"]: item["sort_order"] for item in SPGS_DATA}
    assert sort_orders["ANODIZING"] < lamination["sort_order"] < sort_orders["PACKING"]


@pytest.mark.asyncio
async def test_seed_creates_active_lamination_spg_bound_to_single_section(session):
    """После seed_spgs ГХП активна и привязана ровно к одной секции LAMINATION."""
    sections_map = await _seed_default_sections(session)

    await seed_spgs(session, _spg_defs(), sections_map)
    await session.commit()

    spg = await session.scalar(
        select(StorageProductionGroup).where(StorageProductionGroup.code == "LAMINATION")
    )
    assert spg is not None
    assert spg.is_active is True
    assert spg.sort_order == 40
    assert spg.storage_kind == SpgStorageKind.wip
    assert spg.icon == "BetweenHorizontalStart"
    assert spg.icon_color == "#8B5CF6"

    bindings = (
        await session.execute(select(SpgSection).where(SpgSection.spg_id == spg.id))
    ).scalars().all()
    assert len(bindings) == 1
    assert bindings[0].section_id == sections_map["LAMINATION"].id

    # Уникальность на section_id: секция привязана только к этой ГХП.
    section_bindings = (
        await session.execute(
            select(SpgSection).where(SpgSection.section_id == sections_map["LAMINATION"].id)
        )
    ).scalars().all()
    assert len(section_bindings) == 1
    assert section_bindings[0].spg_id == spg.id


@pytest.mark.asyncio
async def test_repeated_seed_is_idempotent_for_lamination(session):
    """Повторный seed_spgs не плодит ни ГХП, ни связей."""
    sections_map = await _seed_default_sections(session)

    await seed_spgs(session, _spg_defs(), sections_map)
    await session.commit()
    first_spgs = await session.scalar(select(func.count()).select_from(StorageProductionGroup))
    first_links = await session.scalar(select(func.count()).select_from(SpgSection))

    await seed_spgs(session, _spg_defs(), sections_map)
    await session.commit()

    assert await session.scalar(select(func.count()).select_from(StorageProductionGroup)) == first_spgs
    assert await session.scalar(select(func.count()).select_from(SpgSection)) == first_links

    lam = (
        await session.execute(
            select(StorageProductionGroup).where(StorageProductionGroup.code == "LAMINATION")
        )
    ).scalars().all()
    assert len(lam) == 1

    bindings = (
        await session.execute(select(SpgSection).where(SpgSection.spg_id == lam[0].id))
    ).scalars().all()
    assert len(bindings) == 1
    assert bindings[0].section_id == sections_map["LAMINATION"].id
    assert lam[0].is_active is True
    assert lam[0].sort_order == 40
