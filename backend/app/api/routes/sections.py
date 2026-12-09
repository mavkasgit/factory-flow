from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import REFERENCES_WRITER_ROLES, require_role
from app.api.pagination import page_limit
from app.core.database import get_db
from app.models.route import ProductionRoute, RouteStage, SectionOperation
from app.models.section import Section
from app.models.spg import SpgSection, StorageProductionGroup
from app.services.position_route_snapshot import (
    refresh_dynamic_build_route_snapshots,
)
from app.services.sections_queries import list_sections_paginated

router = APIRouter(prefix="/sections", tags=["sections"])


class SectionBase(BaseModel):
    code: str
    name: str
    description: str | None = None
    sort_order: int = 0
    is_active: bool = True
    type: str = "production"
    icon: str | None = None
    icon_color: str | None = None


class SectionOperationOut(BaseModel):
    id: int
    operation_code: str | None
    operation_name: str
    is_significant: bool
    group_code: str | None = None
    group_name: str | None = None
    icon: str | None = None
    icon_color: str | None = None


class SectionWithOperationsOut(BaseModel):
    id: int
    code: str
    name: str
    type: str
    role: str
    has_real_operations: bool
    icon: str | None = None
    icon_color: str | None = None
    operations: list[SectionOperationOut]


class StoragePointOut(BaseModel):
    id: int
    code: str
    name: str
    type: str
    icon: str | None = None
    icon_color: str | None = None


class SectionIn(SectionBase):
    spg_id: int


class SectionPatch(BaseModel):
    name: str | None = None
    description: str | None = None
    sort_order: int | None = None
    is_active: bool | None = None
    type: str | None = None
    icon: str | None = None
    icon_color: str | None = None
    spg_id: int | None = None


class SpgBriefOut(BaseModel):
    id: int
    code: str
    name: str


class SectionOut(SectionBase):
    id: int
    spg_id: int | None = None
    spg_links: list[SpgBriefOut] = []
    operations_count: int = 0
    # Считается свойством модели по справочнику операций участка
    # (`Section.has_packaging`), а не колонкой в БД.
    has_packaging: bool = False


class SectionsListOut(BaseModel):
    items: list[SectionOut]
    total: int
    limit: int
    offset: int


@router.get("", response_model=SectionsListOut)
async def list_sections(
    db: AsyncSession = Depends(get_db),
    limit: int = page_limit(),
    offset: int = Query(default=0, ge=0),
    search: str | None = Query(default=None),
    sort: str | None = Query(
        default=None,
        description="Сортировка списком правил field:asc|desc через запятую, например sort=type:asc,name:desc",
    ),
    type: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    code: str | None = Query(default=None),
    name: str | None = Query(default=None),
    description: str | None = Query(default=None),
    spg_id: int | None = Query(default=None),
) -> SectionsListOut:
    items, total = await list_sections_paginated(
        db,
        limit=limit,
        offset=offset,
        search=search,
        sort=sort,
        type=type,
        is_active=is_active,
        code=code,
        name=name,
        description=description,
        spg_id=spg_id,
    )
    return SectionsListOut(
        items=[SectionOut.model_validate(i, from_attributes=True) for i in items],
        total=total,
        limit=limit,
        offset=offset,
    )


# Static path segments must be registered BEFORE the catch-all /{section_id}
# so that "storage-points" / "all" are not parsed as integer IDs.
@router.get("/all/operations", response_model=list[SectionWithOperationsOut])
async def list_sections_with_operations(
    db: AsyncSession = Depends(get_db),
) -> list[SectionWithOperationsOut]:
    """List all active sections with their operations.

    В отличие от предыдущей версии, **не синтезирует** фейковую
    :class:`SectionOperation` для секций без операций.  Вместо этого
    возвращает пустой список ``operations`` и явный флаг
    ``has_real_operations: bool`` плюс вычисляемое ``role`` (production/storage).
    UI решает, как отображать секцию без операций (иконка склада, плейсхолдер и т.п.).
    """
    from app.services.route_storage_classifier import (
        classify_section_role,
        is_production_section,
    )

    sections = (
        await db.execute(
            select(Section)
            .where(Section.is_active == True)
            .order_by(Section.sort_order, Section.id)
        )
    ).scalars().all()

    section_ids = [s.id for s in sections]
    ops_by_section: dict[int, list[SectionOperation]] = {}
    if section_ids:
        ops = (
            await db.execute(
                select(SectionOperation)
                .where(SectionOperation.section_id.in_(section_ids))
                .order_by(SectionOperation.sort_order, SectionOperation.id)
            )
        ).scalars().all()
        for op in ops:
            ops_by_section.setdefault(op.section_id, []).append(op)

    result: list[SectionWithOperationsOut] = []
    for s in sections:
        section_ops = ops_by_section.get(s.id, [])
        filtered_ops = [
            op for op in section_ops
            if op.operation_code and not (op.operation_code.startswith("__") and op.operation_code.endswith("__"))
        ]

        has_real_ops = any(
            op.operation_type == "production" for op in filtered_ops
        ) if is_production_section(s) else bool(filtered_ops)

        result.append(
            SectionWithOperationsOut(
                id=s.id,
                code=s.code,
                name=s.name,
                type=s.type,
                role=classify_section_role(s),
                has_real_operations=has_real_ops,
                icon=s.icon,
                icon_color=s.icon_color,
                operations=[
                    SectionOperationOut(
                        id=op.id or 0,
                        operation_code=op.operation_code,
                        operation_name=op.operation_name,
                        is_significant=op.is_significant,
                        group_code=op.group_code,
                        group_name=op.group_name,
                        icon=op.icon,
                        icon_color=op.icon_color,
                    )
                    for op in filtered_ops
                ],
            )
        )
    return result


@router.get("/storage-points", response_model=list[StoragePointOut])
async def list_storage_points(
    db: AsyncSession = Depends(get_db),
) -> list[StoragePointOut]:
    """List active storage sections (raw_stock, wip_stock, finished_stock).

    Используется route editor'ом для выбора транзитного узла между
    production-этапами.
    """
    from app.services.route_storage_classifier import STORAGE_TYPES

    sections = (
        await db.execute(
            select(Section)
            .where(Section.is_active == True)
            .where(Section.type.in_(list(STORAGE_TYPES)))
            .order_by(Section.sort_order, Section.id)
        )
    ).scalars().all()
    return [
        StoragePointOut(
            id=s.id,
            code=s.code,
            name=s.name,
            type=s.type,
            icon=s.icon,
            icon_color=s.icon_color,
        )
        for s in sections
    ]


@router.get("/{section_id}", response_model=SectionOut)
async def get_section(section_id: int, db: AsyncSession = Depends(get_db)) -> SectionOut:
    item = await db.get(Section, section_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Участок не найден")
    return SectionOut.model_validate(item, from_attributes=True)


@router.post(
    "",
    response_model=SectionOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def create_section(payload: SectionIn, db: AsyncSession = Depends(get_db)) -> SectionOut:
    existing = await db.scalar(select(Section).where(Section.code == payload.code))
    if existing:
        raise HTTPException(status_code=409, detail="Участок с таким кодом уже существует")
    
    spg_id = payload.spg_id
    data = payload.model_dump(exclude={"spg_id"})
    
    existing_spg = await db.get(StorageProductionGroup, spg_id)
    if existing_spg is None:
        raise HTTPException(status_code=400, detail="Участок с таким SPG ID не существует")

    item = Section(**data)
    db.add(item)
    await db.flush()

    db.add(SpgSection(spg_id=spg_id, section_id=item.id, sort_order=0))
    await db.flush()

    await db.refresh(item)
    return SectionOut.model_validate(item, from_attributes=True)


@router.patch(
    "/{section_id}",
    response_model=SectionOut,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def patch_section(section_id: int, payload: SectionPatch, db: AsyncSession = Depends(get_db)) -> SectionOut:
    item = await db.get(Section, section_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Участок не найден")
    
    data = payload.model_dump(exclude_unset=True)
    spg_id = data.pop("spg_id", None)
    # Тип и активность участка входят в пересобранный маршрут (складской шаг
    # становится транзитным, шаги/сигнатура меняются). Остальные поля карточки
    # резолв не читает (#548).
    affects_routes = bool({"type", "is_active"} & set(data))

    if spg_id is not None:
        existing_spg = await db.get(StorageProductionGroup, spg_id)
        if existing_spg is None:
            raise HTTPException(status_code=400, detail="Участок с таким SPG ID не существует")

    for key, value in data.items():
        setattr(item, key, value)

    if spg_id is not None:
        await db.execute(delete(SpgSection).where(SpgSection.section_id == section_id))
        db.add(SpgSection(spg_id=spg_id, section_id=section_id, sort_order=0))

    await db.flush()
    await db.refresh(item)
    if affects_routes:
        await refresh_dynamic_build_route_snapshots(db)
    return SectionOut.model_validate(item, from_attributes=True)


class ReorderSectionsIn(BaseModel):
    ids: list[int]


@router.post(
    "/reorder",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def reorder_sections(payload: ReorderSectionsIn, db: AsyncSession = Depends(get_db)):
    items = (await db.execute(select(Section).where(Section.id.in_(payload.ids)).order_by(Section.id))).scalars().all()
    by_id = {item.id: item for item in items}
    for idx, section_id in enumerate(payload.ids):
        section = by_id.get(section_id)
        if section:
            section.sort_order = idx * 10
    await db.flush()


@router.delete(
    "/{section_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def delete_section(section_id: int, db: AsyncSession = Depends(get_db)):
    item = await db.get(Section, section_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Участок не найден")
    # Check if any route stages reference this section
    stages = (await db.execute(select(RouteStage).where(RouteStage.section_id == section_id))).scalars().all()
    if stages:
        route_ids = list({s.route_id for s in stages})
        routes = (await db.execute(select(ProductionRoute).where(ProductionRoute.id.in_(route_ids)))).scalars().all()
        route_names = ", ".join(f"«{r.name}»" for r in routes)
        raise HTTPException(status_code=409, detail=f"Нельзя удалить: участок используется в маршрутах {route_names}")
    # Cascade delete: operations first (via ORM relationship cascade)
    ops = (await db.execute(select(SectionOperation).where(SectionOperation.section_id == section_id))).scalars().all()
    for op in ops:
        await db.delete(op)
    await db.delete(item)
    await db.flush()


# ─── Operation Groups CRUD ────────────────────────────────────────────────────


class OperationGroupOut(BaseModel):
    group_code: str | None
    group_name: str | None
    sort_order: int
    operations: list[dict]


class OperationGroupCreate(BaseModel):
    group_code: str
    group_name: str
    sort_order: int = 0


class OperationGroupUpdate(BaseModel):
    group_name: str | None = None
    sort_order: int | None = None


class OperationMoveRequest(BaseModel):
    operation_id: int
    new_group_code: str


@router.get("/{section_id}/operation-groups", response_model=list[OperationGroupOut])
async def list_section_operation_groups(section_id: int, db: AsyncSession = Depends(get_db)) -> list[OperationGroupOut]:
    """List all operation groups for a section, with operations in each group."""
    section = await db.get(Section, section_id)
    if section is None:
        raise HTTPException(status_code=404, detail="Участок не найден")

    ops = (await db.execute(
        select(SectionOperation)
        .where(SectionOperation.section_id == section_id)
        .order_by(SectionOperation.sort_order, SectionOperation.group_code, SectionOperation.operation_code)
    )).scalars().all()

    # Group by group_code
    groups: dict[str | None, dict] = {}
    for op in ops:
        gc = op.group_code
        if gc not in groups:
            groups[gc] = {
                "group_code": gc,
                "group_name": op.group_name,
                "sort_order": op.sort_order,
                "operations": [],
            }
        groups[gc]["operations"].append({
            "id": op.id,
            "operation_code": op.operation_code,
            "operation_name": op.operation_name,
            "is_significant": op.is_significant,
            "icon": op.icon,
            "icon_color": op.icon_color,
            "group_code": op.group_code,
            "group_name": op.group_name,
            "sort_order": op.sort_order,
            "resolver_type": op.resolver_type,
        })

    return [OperationGroupOut.model_validate(g) for g in sorted(groups.values(), key=lambda g: g["sort_order"])]


@router.post(
    "/{section_id}/operation-groups",
    response_model=OperationGroupOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def create_operation_group(
    section_id: int,
    payload: OperationGroupCreate,
    db: AsyncSession = Depends(get_db),
) -> OperationGroupOut:
    """Create a new operation group by updating group_code and group_name on all section operations.

    Actually, a group is just a unique group_code value. Creating a "group" means
    we need to have at least one operation with that group_code.
    This endpoint creates a placeholder operation for the group.
    """
    section = await db.get(Section, section_id)
    if section is None:
        raise HTTPException(status_code=404, detail="Участок не найден")

    # Check if group_code already exists for this section
    existing = await db.scalar(
        select(SectionOperation).where(
            SectionOperation.section_id == section_id,
            SectionOperation.group_code == payload.group_code,
        ).limit(1)
    )
    if existing:
        raise HTTPException(status_code=409, detail="Код группы уже существует для этого участка")

    # Create a placeholder operation for the group
    op = SectionOperation(
        section_id=section_id,
        operation_code=f"__{payload.group_code}__",
        operation_name=payload.group_name,
        is_significant=False,
        group_code=payload.group_code,
        group_name=payload.group_name,
        sort_order=payload.sort_order,
    )
    db.add(op)
    await db.flush()
    await db.refresh(op)
    # Справочник операций участка читает сборка маршрута (имя/состав) — #548.
    await refresh_dynamic_build_route_snapshots(db)

    return OperationGroupOut(
        group_code=op.group_code,
        group_name=op.group_name,
        sort_order=op.sort_order,
        operations=[{
            "id": op.id,
            "operation_code": op.operation_code,
            "operation_name": op.operation_name,
            "is_significant": op.is_significant,
            "icon": op.icon,
            "icon_color": op.icon_color,
            "group_code": op.group_code,
            "group_name": op.group_name,
            "sort_order": op.sort_order,
            "resolver_type": op.resolver_type,
        }],
    )


@router.put(
    "/{section_id}/operation-groups/{group_code}",
    response_model=OperationGroupOut,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def update_operation_group(
    section_id: int,
    group_code: str,
    payload: OperationGroupUpdate,
    db: AsyncSession = Depends(get_db),
) -> OperationGroupOut:
    """Update group_name and/or sort_order for all operations in a group."""
    section = await db.get(Section, section_id)
    if section is None:
        raise HTTPException(status_code=404, detail="Участок не найден")

    ops = (await db.execute(
        select(SectionOperation).where(
            SectionOperation.section_id == section_id,
            SectionOperation.group_code == group_code,
        )
    )).scalars().all()

    if not ops:
        raise HTTPException(status_code=404, detail="Группа операций не найдена")

    for op in ops:
        if payload.group_name is not None:
            op.group_name = payload.group_name
        if payload.sort_order is not None:
            op.sort_order = payload.sort_order

    await db.flush()
    await db.refresh(ops[0])
    # Имена и порядок операций группы входят в пересобранный маршрут (#548).
    await refresh_dynamic_build_route_snapshots(db)

    return OperationGroupOut(
        group_code=ops[0].group_code,
        group_name=ops[0].group_name,
        sort_order=ops[0].sort_order,
        operations=[{
            "id": op.id,
            "operation_code": op.operation_code,
            "operation_name": op.operation_name,
            "is_significant": op.is_significant,
            "icon": op.icon,
            "icon_color": op.icon_color,
            "group_code": op.group_code,
            "group_name": op.group_name,
            "sort_order": op.sort_order,
            "resolver_type": op.resolver_type,
        } for op in ops],
    )


@router.delete(
    "/{section_id}/operation-groups/{group_code}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def delete_operation_group(
    section_id: int,
    group_code: str,
    db: AsyncSession = Depends(get_db),
):
    """Delete all operations in a group."""
    section = await db.get(Section, section_id)
    if section is None:
        raise HTTPException(status_code=404, detail="Участок не найден")

    ops = (await db.execute(
        select(SectionOperation).where(
            SectionOperation.section_id == section_id,
            SectionOperation.group_code == group_code,
        )
    )).scalars().all()

    if not ops:
        raise HTTPException(status_code=404, detail="Группа операций не найдена")

    for op in ops:
        await db.delete(op)

    await db.flush()
    # Удалённая группа меняет состав пересобранного маршрута (#548).
    await refresh_dynamic_build_route_snapshots(db)


@router.put(
    "/{section_id}/operations/{operation_id}/move",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))],
)
async def move_operation_to_group(
    section_id: int,
    operation_id: int,
    payload: OperationMoveRequest,
    db: AsyncSession = Depends(get_db),
):
    """Move an operation to a different group."""
    section = await db.get(Section, section_id)
    if section is None:
        raise HTTPException(status_code=404, detail="Участок не найден")

    op = await db.get(SectionOperation, operation_id)
    if op is None or op.section_id != section_id:
        raise HTTPException(status_code=404, detail="Операция в этом участке не найдена")

    # Check if target group exists (has at least one operation)
    target_group = await db.scalar(
        select(SectionOperation).where(
            SectionOperation.section_id == section_id,
            SectionOperation.group_code == payload.new_group_code,
        ).limit(1)
    )
    if not target_group:
        raise HTTPException(status_code=400, detail="Целевая группа не существует")

    op.group_code = payload.new_group_code
    op.group_name = target_group.group_name

    await db.flush()
    # Перенос операции меняет первую операцию группы — а её берёт сборка (#548).
    await refresh_dynamic_build_route_snapshots(db)

