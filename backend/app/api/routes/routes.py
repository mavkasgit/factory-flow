from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import READER_ROLES, REFERENCES_WRITER_ROLES, require_role
from app.core.database import get_db
from app.models.route import (
    ProductionRoute,
    RouteMatchingRule,
    RouteOperation,
    RouteStage,
    SectionOperation,
)
from app.models.section import Section
from app.services.position_route_snapshot import (
    collect_route_scope_position_ids,
    refresh_positions_route_snapshots,
    refresh_route_dependents_route_snapshots,
    refresh_route_order_route_snapshots,
    refresh_route_scope_route_snapshots,
    refresh_selection_reachable_route_snapshots,
)
from app.services.route_deletion import (
    count_route_relations,
    delete_route_with_relations,
)
from app.services.route_identity import find_route_by_name
from app.services.route_signature import refresh_route_signature
from app.services.route_transform import resolve_stage_transforms_dimensions
from app.services.section_ref import SectionRef, load_section_refs

router = APIRouter(prefix="/routes", tags=["routes"])


# --- Pydantic schemas ---

class RouteCreate(BaseModel):
    name: str
    description: str | None = None
    is_active: bool = True


class RouteUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    is_active: bool | None = None


class StepCreate(BaseModel):
    sequence: int
    section_id: int
    operation_code: str | None = None
    operation_name: str
    norm_time_minutes: int | None = None
    requires_acceptance: bool = True
    allow_parallel: bool = False
    is_final: bool = False
    stage_kind: str = "production"
    storage_section_id: int | None = None



class StepUpdate(BaseModel):
    sequence: int
    section_id: int
    operation_code: str | None = None
    operation_name: str
    norm_time_minutes: int | None = None
    requires_acceptance: bool = True
    allow_parallel: bool = False
    is_final: bool = False
    stage_kind: str = "production"
    storage_section_id: int | None = None



class RuleOut(BaseModel):
    id: int
    route_id: int
    priority: int
    is_active: bool = True


class StepOut(BaseModel):
    id: int
    route_id: int
    sequence: int
    section_id: int | None
    section_code: str | None = None
    section_name: str | None = None
    icon: str | None = None
    icon_color: str | None = None
    section_type: str | None = None
    operation_code: str | None = None
    operation_name: str
    norm_time_minutes: int | None = None
    is_final: bool
    allow_parallel: bool = False
    stage_kind: str = "production"
    storage_section_id: int | None = None


    model_config = {"from_attributes": True}


class RouteOut(BaseModel):
    id: int
    name: str
    description: str | None = None
    is_active: bool

    model_config = {"from_attributes": True}


class RouteDetailOut(BaseModel):
    id: int
    name: str
    description: str | None = None
    is_active: bool
    steps: list[StepOut] = []
    rules: list[RuleOut] = []


class ReorderRoutesIn(BaseModel):
    ids: list[int]


def _section_step_fields(section: SectionRef | None) -> dict[str, str | None]:
    if section is None:
        return {
            "section_code": None,
            "section_name": None,
            "icon": None,
            "icon_color": None,
            "section_type": None,
        }
    return {
        "section_code": section.code,
        "section_name": section.name,
        "icon": section.icon,
        "icon_color": section.icon_color,
        "section_type": section.type,
    }


def _resolve_section_for_stage(
    stage: RouteStage,
    sections_cache: dict[int, SectionRef] | None,
) -> SectionRef | None:
    if stage.stage_kind == "transit":
        section_id = stage.storage_section_id
    else:
        section_id = stage.section_id
    if section_id is None:
        return None
    if sections_cache is not None:
        return sections_cache.get(section_id)
    return None


def _build_route_steps(
    route: ProductionRoute,
    sections_cache: dict[int, SectionRef] | None = None,
) -> list[StepOut]:
    steps: list[StepOut] = []
    sorted_stages = sorted(route.stages, key=lambda s: s.sequence)
    for stage in sorted_stages:
        section = _resolve_section_for_stage(stage, sections_cache)
        op_code = None
        op_name = ""
        if stage.operations:
            sorted_ops = sorted(stage.operations, key=lambda o: o.sequence)
            op_code = sorted_ops[0].operation_code
            op_name = sorted_ops[0].operation_name
        if stage.stage_kind == "transit" and section is not None:
            op_name = f"Транзит через {section.name}"

        steps.append(StepOut(
            id=stage.id,
            route_id=stage.route_id,
            sequence=stage.sequence,
            section_id=stage.section_id,
            **_section_step_fields(section),
            operation_code=op_code,
            operation_name=op_name,
            norm_time_minutes=stage.norm_time_minutes,
            is_final=stage.is_final,
            allow_parallel=stage.allow_parallel,
            stage_kind=stage.stage_kind,
            storage_section_id=stage.storage_section_id,
        ))
    return steps


async def _load_route_rules(route_id: int, db: AsyncSession) -> list[RuleOut]:
    rules_result = await db.execute(
        select(RouteMatchingRule)
        .where(RouteMatchingRule.route_id == route_id)
        .order_by(RouteMatchingRule.priority.desc(), RouteMatchingRule.id.asc())
    )
    return [
        RuleOut(
            id=rule.id,
            route_id=rule.route_id,
            priority=rule.priority,
            is_active=True,
        )
        for rule in rules_result.scalars().all()
    ]


async def _build_route_detail(
    route: ProductionRoute,
    db: AsyncSession,
    sections_cache: dict[int, SectionRef] | None = None,
    rules: list[RuleOut] | None = None,
) -> RouteDetailOut:
    steps = _build_route_steps(route, sections_cache)
    if rules is None:
        rules = await _load_route_rules(route.id, db)
    return RouteDetailOut(
        id=route.id,
        name=route.name,
        description=route.description,
        is_active=route.is_active,
        steps=steps,
        rules=rules,
    )


async def _load_sections_cache(
    routes: list[ProductionRoute],
    db: AsyncSession,
) -> dict[int, SectionRef]:
    section_ids: set[int] = set()
    for route in routes:
        for stage in route.stages:
            if stage.stage_kind == "transit" and stage.storage_section_id:
                section_ids.add(stage.storage_section_id)
            elif stage.section_id:
                section_ids.add(stage.section_id)
    if not section_ids:
        return {}
    # Участки — колонками через SectionRef (#303). ORM-объект Section тянет
    # три связи с lazy="selectin" (users, operations, spg_links), то есть
    # четыре запроса там, где хватает одного. Ответу нужны только code,
    # name, icon, icon_color и type — см. _section_step_fields.
    return await load_section_refs(db, ids=section_ids)


async def _load_rules_by_route(
    route_ids: list[int],
    db: AsyncSession,
) -> dict[int, list[RuleOut]]:
    rules_by_route: dict[int, list[RuleOut]] = {route_id: [] for route_id in route_ids}
    if not route_ids:
        return rules_by_route
    rules_result = await db.execute(
        select(RouteMatchingRule)
        .where(RouteMatchingRule.route_id.in_(route_ids))
        .order_by(RouteMatchingRule.priority.desc(), RouteMatchingRule.id.asc())
    )
    for rule in rules_result.scalars().all():
        rules_by_route[rule.route_id].append(RuleOut(
            id=rule.id,
            route_id=rule.route_id,
            priority=rule.priority,
            is_active=True,
        ))
    return rules_by_route


@router.post("/reorder", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))])
async def reorder_routes(payload: ReorderRoutesIn, db: AsyncSession = Depends(get_db)):
    from sqlalchemy import update
    for idx, route_id in enumerate(payload.ids):
        await db.execute(
            update(ProductionRoute).where(ProductionRoute.id == route_id).values(sort_order=idx * 10)
        )
    # Порядок маршрутов — порядок кандидатов подбора: у позиций без
    # сохранённого назначения и без профиля подобранный маршрут мог смениться
    # (#548). Профильные позиции идут по имени/сигнатуре, порядок им не важен.
    await refresh_route_order_route_snapshots(db)
    await db.commit()


# --- Endpoints ---

@router.get("", dependencies=[Depends(require_role(list(READER_ROLES)))])
async def list_routes(
    q: str | None = None,
    include_steps: bool = Query(False),
    db: AsyncSession = Depends(get_db),
) -> list[RouteOut] | list[RouteDetailOut]:
    stmt = select(ProductionRoute).order_by(ProductionRoute.sort_order, ProductionRoute.name)
    if include_steps:
        stmt = stmt.options(
            selectinload(ProductionRoute.stages).selectinload(RouteStage.operations),
        )
    if q:
        stmt = stmt.where(ProductionRoute.name.ilike(f"%{q}%"))
    rows = (await db.execute(stmt)).scalars().all()
    if not include_steps:
        return [RouteOut.model_validate(r, from_attributes=True) for r in rows]

    sections_cache = await _load_sections_cache(rows, db)
    rules_by_route = await _load_rules_by_route([route.id for route in rows], db)
    return [
        await _build_route_detail(
            route,
            db,
            sections_cache=sections_cache,
            rules=rules_by_route.get(route.id, []),
        )
        for route in rows
    ]


@router.get("/{route_id}", response_model=RouteDetailOut, dependencies=[Depends(require_role(list(READER_ROLES)))])
async def get_route(route_id: int, db: AsyncSession = Depends(get_db)) -> RouteDetailOut:
    route = await db.get(ProductionRoute, route_id)
    if route is None:
        raise HTTPException(status_code=404, detail="Маршрут не найден")

    sections_cache = await _load_sections_cache([route], db)
    return await _build_route_detail(route, db, sections_cache=sections_cache)


@router.post("", response_model=RouteOut, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))])
async def create_route(payload: RouteCreate, db: AsyncSession = Depends(get_db)) -> RouteOut:
    # Имя — подпись, а не ключ (ADR-0045, ADR-0051): одинаковые имена у
    # разных маршрутов законны, и БД их теперь допускает. Для маршрута,
    # который оператор завёл руками, совпадение имени — всё же почти
    # наверняка ошибка, поэтому предупреждаем.
    #
    # ФИЛЬТРА ПО КОДА ЗДЕСЬ НЕТ, в отличие от поиска импортных маршрутов
    # (ADR-0051 п. 3), и это не оговорка: `legacy_name_only=False` — по
    # контракту ADR-0051 («Последствия») ручной API сохраняет 409 на
    # совпадение имени как защиту от ошибки оператора. С фильтром по коду
    # 409 не срабатывал бы на автомаршрут с тем же именем, и ручной маршрут
    # создался бы вторым: код у него NULL, а уникальность по коду NULL в
    # PostgreSQL не нарушает.
    existing = await find_route_by_name(
        db, payload.name, legacy_name_only=False
    )
    if existing:
        raise HTTPException(status_code=409, detail="Маршрут с таким именем уже существует")
    route = ProductionRoute(name=payload.name, description=payload.description, is_active=payload.is_active)
    db.add(route)
    await db.flush()
    await db.refresh(route)
    # Новый маршрут — новый кандидат подбора: материализованный «Маршрут» у
    # позиций, которые доходят до подбора, мог измениться (#548).
    await refresh_selection_reachable_route_snapshots(db)
    # Коммит до ответа: следующий запрос клиента (например, добавление этапа
    # в только что созданный маршрут) обязан увидеть строку. Коммит из
    # `get_db` случается уже после отправки ответа — это гонка (упал E2E
    # final-release в CI: 201 на создание, 404 на первом этапе).
    await db.commit()
    return RouteOut.model_validate(route, from_attributes=True)


@router.put("/{route_id}", response_model=RouteOut, dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))])
async def update_route(route_id: int, payload: RouteUpdate, db: AsyncSession = Depends(get_db)) -> RouteOut:
    route = await db.get(ProductionRoute, route_id)
    if route is None:
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    if payload.name is not None:
        # Тот же контракт, что в POST: 409 на совпадение имени, включая
        # автомаршрут (см. комментарий выше — фильтра по коду здесь нет).
        existing = await find_route_by_name(
            db, payload.name, legacy_name_only=False, exclude_id=route_id
        )
        if existing:
            raise HTTPException(status_code=409, detail="Маршрут с таким именем уже существует")
        route.name = payload.name
    if payload.description is not None:
        route.description = payload.description
    was_active = route.is_active
    if payload.is_active is not None:
        route.is_active = payload.is_active
    await db.flush()
    await db.refresh(route)
    # Имя и активность входят в резолв (#548), но срезы разные. Новое имя —
    # подпись у тех, кому маршрут уже назначен; деактивация — только у них же
    # (у остальных ранг оставшихся кандидатов не меняется). Активация же
    # возвращает кандидата в подбор, и выиграть он может у любой позиции,
    # доходящей до выбора маршрута.
    if payload.is_active is not None and payload.is_active and not was_active:
        await refresh_selection_reachable_route_snapshots(db)
    elif payload.name is not None or (
        payload.is_active is not None and was_active != payload.is_active
    ):
        await refresh_route_dependents_route_snapshots(db, route_id)
    await db.commit()
    return RouteOut.model_validate(route, from_attributes=True)


@router.get("/{route_id}/delete-check", dependencies=[Depends(require_role(list(READER_ROLES)))])
async def check_route_delete(route_id: int, db: AsyncSession = Depends(get_db)):
    """Check what will be deleted when removing a route"""
    route = await db.get(ProductionRoute, route_id)
    if route is None:
        raise HTTPException(status_code=404, detail="Маршрут не найден")

    relations = await count_route_relations(db, route_id)
    warning_parts = relations.warning_parts()

    return {
        "has_relations": bool(warning_parts),
        "warning": f"Будут удалены: {', '.join(warning_parts)}." if warning_parts else None,
        **relations.as_counts_payload(),
    }


class DeleteRouteWarning(BaseModel):
    warning: str
    steps_count: int
    rules_count: int
    spl_count: int
    work_tasks_count: int
    rbp_count: int
    plan_positions_count: int


@router.delete("/{route_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))])
async def delete_route(
    route_id: int,
    force: str = "false",
    db: AsyncSession = Depends(get_db)
) -> None:
    force_bool = force.lower() in ("true", "1", "yes")

    route = await db.get(ProductionRoute, route_id)
    if route is None:
        raise HTTPException(status_code=404, detail="Маршрут не найден")

    # Связи маршрута и порядок их сноса — один источник истины
    # (app/services/route_deletion.py), иначе предупреждение ручки и её
    # фактическое удаление расходятся.
    relations = await count_route_relations(db, route_id)
    if not force_bool and relations.has_relations:
        warning = f"Будут удалены: {', '.join(relations.warning_parts())}. Продолжить?"
        raise HTTPException(
            status_code=409,
            detail=warning
        )

    # Позиции, чей резолв смотрит на этот маршрут, надо пересчитать после
    # удаления: часть из них уборка снесёт, остальным FK сбросит
    # `route_resolved_id` (`SET NULL`), и значение обязано быть пересобрано
    # (#548). Список собирается до удаления — после него спрашивать не у чего.
    affected_position_ids = await collect_route_scope_position_ids(db, route_id)

    await delete_route_with_relations(db, route, relations)
    await db.flush()
    await refresh_positions_route_snapshots(db, affected_position_ids)
    await db.commit()


@router.post("/{route_id}/steps", response_model=StepOut, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))])
async def create_route_step(route_id: int, payload: StepCreate, db: AsyncSession = Depends(get_db)) -> StepOut:
    from app.services.route_storage_classifier import is_storage_section

    route = await db.get(ProductionRoute, route_id)
    if route is None:
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    if payload.sequence <= 0:
        raise HTTPException(status_code=400, detail="Последовательность должна быть > 0")

    stage_kind = payload.stage_kind or "production"
    if stage_kind not in ("production", "transit"):
        raise HTTPException(status_code=400, detail=f"Неизвестный stage_kind «{stage_kind}»")

    section: Section | None = None
    storage_section: Section | None = None

    if stage_kind == "transit":
        sid = payload.storage_section_id or payload.section_id
        if sid is None:
            raise HTTPException(
                status_code=400,
                detail="Транзитный этап требует storage_section_id (или section_id, указывающий на складской участок)",
            )
        storage_section = await db.get(Section, sid)
        if storage_section is None:
            raise HTTPException(status_code=404, detail=f"Складской участок {sid} не найден")
        if not storage_section.is_active:
            raise HTTPException(status_code=400, detail="Неактивный складской участок нельзя использовать в маршруте")
        if not is_storage_section(storage_section):
            raise HTTPException(
                status_code=400,
                detail=f"Участок {sid} (type={storage_section.type}) не является складским",
            )
        if payload.is_final:
            raise HTTPException(status_code=400, detail="Транзитный этап нельзя отметить финальным")
    else:
        section = await db.get(Section, payload.section_id)
        if section is None:
            raise HTTPException(status_code=404, detail="Участок не найден")
        if not section.is_active:
            raise HTTPException(status_code=400, detail="Неактивный участок нельзя использовать в маршруте")
        if is_storage_section(section):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Участок {section.id} ({section.code}) — складской. "
                    "Чтобы добавить его как транзитный переход, укажите stage_kind='transit'."
                ),
            )

        if payload.operation_code:
            op_exists = await db.scalar(
                select(SectionOperation.id).where(
                    SectionOperation.section_id == payload.section_id,
                    SectionOperation.operation_code == payload.operation_code,
                )
            )
            if not op_exists:
                raise HTTPException(
                    status_code=400,
                    detail=f"Операция '{payload.operation_code}' не зарегистрирована для участка {payload.section_id}",
                )

    if payload.is_final:
        final_exists = await db.scalar(
            select(RouteStage).where(RouteStage.route_id == route_id, RouteStage.is_final.is_(True))
        )
        if final_exists:
            raise HTTPException(status_code=409, detail="Допускается только один финальный этап")

    stage = RouteStage(
        route_id=route_id,
        sequence=payload.sequence,
        section_id=section.id if section else None,
        stage_kind=stage_kind,
        storage_section_id=storage_section.id if storage_section else None,
        norm_time_minutes=payload.norm_time_minutes,
        requires_acceptance=payload.requires_acceptance,
        allow_parallel=payload.allow_parallel,
        is_final=payload.is_final,
        # Маркер трансформации (ADR-0002) — из справочника операций участка
        transforms_dimensions=(
            await resolve_stage_transforms_dimensions(
                db,
                section_id=section.id,
                operation_codes=[payload.operation_code],
            )
            if section is not None
            else False
        ),
    )
    db.add(stage)
    await db.flush()

    op = None
    if stage_kind == "production":
        op = RouteOperation(
            route_stage_id=stage.id,
            sequence=1,
            operation_code=payload.operation_code,
            operation_name=payload.operation_name,
        )
        db.add(op)
        await db.flush()
    await db.refresh(stage)
    # Сигнатура маршрута (#214) — по этапам, включая только что добавленный.
    await refresh_route_signature(db, route)
    # Состав этапов — вход подбора и поиска по идентичности: пересчитываем
    # материализованный «Маршрут» позиций, которые на него смотрят (#548).
    await refresh_route_scope_route_snapshots(db, route_id)
    # Коммит до ответа: следующий запрос клиента (или демо-прогон по роуту)
    # обязан увидеть только что добавленный этап.
    await db.commit()

    section_for_response = storage_section if stage_kind == "transit" else section
    return StepOut(
        id=stage.id,
        route_id=stage.route_id,
        sequence=stage.sequence,
        section_id=stage.section_id,
        **_section_step_fields(section_for_response),
        operation_code=op.operation_code if op else None,
        operation_name=op.operation_name if op else f"Транзит через {storage_section.name if storage_section else ''}",
        norm_time_minutes=stage.norm_time_minutes,
        is_final=stage.is_final,
        allow_parallel=stage.allow_parallel,
        stage_kind=stage.stage_kind,
        storage_section_id=stage.storage_section_id,
    )


@router.put("/{route_id}/steps", response_model=list[StepOut], dependencies=[Depends(require_role(list(REFERENCES_WRITER_ROLES)))])
async def replace_route_steps(route_id: int, payload: list[StepUpdate], db: AsyncSession = Depends(get_db)) -> list[StepOut]:
    from app.services.route_storage_classifier import is_storage_section

    route = await db.get(ProductionRoute, route_id)
    if route is None:
        raise HTTPException(status_code=404, detail="Маршрут не найден")

    existing_stages = (await db.execute(select(RouteStage).where(RouteStage.route_id == route_id))).scalars().all()
    for stage in existing_stages:
        await db.delete(stage)
    await db.flush()

    result = []
    for item in payload:
        if item.sequence <= 0:
            raise HTTPException(status_code=400, detail="Последовательность должна быть > 0")
        stage_kind = item.stage_kind or "production"
        if stage_kind not in ("production", "transit"):
            raise HTTPException(status_code=400, detail=f"Неизвестный stage_kind «{stage_kind}»")

        section: Section | None = None
        storage_section: Section | None = None

        if stage_kind == "transit":
            sid = item.storage_section_id or item.section_id
            if sid is None:
                raise HTTPException(
                    status_code=400,
                    detail="Транзитный этап требует storage_section_id (или section_id, указывающий на складской участок)",
                )
            storage_section = await db.get(Section, sid)
            if storage_section is None:
                raise HTTPException(status_code=404, detail=f"Складской участок {sid} не найден")
            if not storage_section.is_active:
                raise HTTPException(status_code=400, detail="Неактивный складской участок нельзя использовать в маршруте")
            if not is_storage_section(storage_section):
                raise HTTPException(
                    status_code=400,
                    detail=f"Участок {sid} (type={storage_section.type}) не является складским",
                )
            if item.is_final:
                raise HTTPException(status_code=400, detail="Транзитный этап нельзя отметить финальным")
        else:
            section = await db.get(Section, item.section_id)
            if section is None:
                raise HTTPException(status_code=404, detail=f"Участок {item.section_id} не найден")
            if not section.is_active:
                raise HTTPException(status_code=400, detail=f"Неактивный участок {item.section_id}")
            if is_storage_section(section):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Участок {section.id} ({section.code}) — складской. "
                        "Чтобы добавить его как транзитный переход, укажите stage_kind='transit'."
                    ),
                )

            if item.operation_code:
                op_exists = await db.scalar(
                    select(SectionOperation.id).where(
                        SectionOperation.section_id == item.section_id,
                        SectionOperation.operation_code == item.operation_code,
                    )
                )
                if not op_exists:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Операция '{item.operation_code}' не зарегистрирована для участка {item.section_id}",
                    )

        stage = RouteStage(
            route_id=route_id,
            sequence=item.sequence,
            section_id=section.id if section else None,
            stage_kind=stage_kind,
            storage_section_id=storage_section.id if storage_section else None,
            norm_time_minutes=item.norm_time_minutes,
            requires_acceptance=item.requires_acceptance,
            allow_parallel=item.allow_parallel,
            is_final=item.is_final,
            # Маркер трансформации (ADR-0002) — из справочника операций участка
            transforms_dimensions=(
                await resolve_stage_transforms_dimensions(
                    db,
                    section_id=section.id,
                    operation_codes=[item.operation_code],
                )
                if section is not None
                else False
            ),
        )
        db.add(stage)
        await db.flush()

        op = None
        if stage_kind == "production":
            op = RouteOperation(
                route_stage_id=stage.id,
                sequence=1,
                operation_code=item.operation_code,
                operation_name=item.operation_name,
            )
            db.add(op)
            await db.flush()
        await db.refresh(stage)

        section_for_response = storage_section if stage_kind == "transit" else section
        result.append(StepOut(
            id=stage.id,
            route_id=stage.route_id,
            sequence=stage.sequence,
            section_id=stage.section_id,
            **_section_step_fields(section_for_response),
            operation_code=op.operation_code if op else None,
            operation_name=op.operation_name if op else f"Транзит через {storage_section.name if storage_section else ''}",
            norm_time_minutes=stage.norm_time_minutes,
            is_final=stage.is_final,
            allow_parallel=stage.allow_parallel,
            stage_kind=stage.stage_kind,
            storage_section_id=stage.storage_section_id,
        ))
    # Сигнатура маршрута (#214) — по этапам, которые оператор только что задал.
    await refresh_route_signature(db, route)
    await refresh_route_scope_route_snapshots(db, route_id)
    await db.commit()
    return result
