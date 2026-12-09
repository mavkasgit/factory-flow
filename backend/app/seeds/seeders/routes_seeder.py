from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.defect import Defect
from app.models.internal_plan import SectionPlanLine
from app.models.rework_task import ReworkTask
from app.models.route import (
    ProductionRoute,
    RouteOperation,
    RouteRuleProfile,
    RouteStage,
)
from app.models.section import Section
from app.models.transfer import Transfer
from app.models.work_task import WorkTask
from app.services.route_identity import find_route_by_identity
from app.services.route_signature import refresh_route_signature
from app.services.route_storage_classifier import (
    STAGE_KIND_PRODUCTION,
    STAGE_KIND_TRANSIT,
    is_storage_section,
)
from app.services.route_transform import resolve_stage_transforms_dimensions

# Operations that affect plan grouping (technological)
SIGNIFICANT_OPS = {
    "DRILL", "SHOT", "PRESS_WINDOW", "PRESS_COMB", "SAW", "PACK",
    "PACK_SPUNBOND", "PACK_STRETCH", "COAT", "WELD", "BEND", "CUT", "POLISH",
}


def _is_significant(operation_code: str | None) -> bool:
    return operation_code in SIGNIFICANT_OPS if operation_code else False


async def seed_routes(
    db: AsyncSession,
    routes_data: list[dict],
    sections_map: dict[str, Section],
    force: bool = False,
) -> dict[str, ProductionRoute]:
    """Upsert all routes by code. Replace stages entirely. Returns {code: route} map.

    Note: Old static routes are replaced by dynamic route building.
    If routes_data is empty, return empty dict without errors.

    sections_map (code → Section) — из run_seed (single source), всегда обязателен.
    """
    if not routes_data:
        return {}

    sections_by_code = sections_map

    required_codes = sorted({
        step["section_code"]
        for template in routes_data
        for step in template["steps"]
    })
    missing = [c for c in required_codes if c not in sections_by_code]
    if missing:
        raise RuntimeError(f"Missing sections for routes: {', '.join(missing)}")

    result: dict[str, ProductionRoute] = {}

    for template in routes_data:
        # Upsert by code, fallback to name for legacy. Порядок поиска общий
        # (#326): сначала код, затем имя среди строк БЕЗ кода (#230,
        # ADR-0051) — код идентифицирует маршрут, и маршрут, уже имеющий
        # чужой код, нельзя переименовыванием в наш переделать.
        #
        # `only_active` НЕ включаем, и это намеренно: повторный `run_seed`
        # обязан находить архивный маршрут и обновлять его, иначе он завёл бы
        # дубль на каждом прогоне. Порядок и фильтр по коду — общие.
        match = await find_route_by_identity(
            db, code=template["code"], name=template["name"]
        )
        route = match.route if match is not None else None

        if route is None:
            route = ProductionRoute(
                code=template["code"],
                name=template["name"],
                description=template["description"],
                is_active=True,
                sort_order=template["sort_order"],
            )
            db.add(route)
            await db.flush()
        else:
            route.code = template["code"]
            route.name = template["name"]
            route.description = template["description"]
            route.is_active = True
            route.sort_order = template["sort_order"]

        # Replace all stages — clear all dependent data in correct FK order
        existing = (await db.execute(select(RouteStage).where(RouteStage.route_id == route.id))).scalars().all()
        if existing:
            stage_ids = [s.id for s in existing]
            # Find section_plan_lines referencing these stages
            spl_rows = (await db.execute(
                select(SectionPlanLine.id).where(SectionPlanLine.route_stage_id.in_(stage_ids))
            )).scalars().all()
            if spl_rows:
                spl_ids = list(spl_rows)
                # Find work_tasks that reference these section_plan_lines
                task_ids = (await db.execute(
                    select(WorkTask.id).where(WorkTask.section_plan_line_id.in_(spl_ids))
                )).scalars().all()

                if task_ids and not force:
                    raise RuntimeError(
                        f"Route '{template['code']}' has dependent data ({len(task_ids)} tasks with transfers/movements). "
                        "Use force=true to replace routes and cascade-delete dependent data."
                    )

                if task_ids and force:
                    # Movements table deleted in Stage 7. Delete transfer-related data.
                    await db.execute(
                        Transfer.__table__.delete().where(
                            Transfer.from_task_id.in_(task_ids) | Transfer.to_task_id.in_(task_ids)
                        )
                    )
                    await db.execute(
                        Defect.__table__.delete().where(
                            Defect.task_id.in_(task_ids)
                        )
                    )
                    await db.execute(
                        ReworkTask.__table__.delete().where(
                            ReworkTask.source_task_id.in_(task_ids)
                        )
                    )

                # Delete work_tasks referencing those section_plan_lines
                await db.execute(
                    WorkTask.__table__.delete().where(
                        WorkTask.section_plan_line_id.in_(spl_ids)
                    )
                )
                # Delete section_plan_lines
                await db.execute(
                    SectionPlanLine.__table__.delete().where(
                        SectionPlanLine.route_stage_id.in_(stage_ids)
                    )
                )
        for stage in existing:
            await db.delete(stage)
        await db.flush()

        # Group steps by section_code and combined_op_group
        groups = []
        current = []
        current_cog = None
        current_section_id = None

        for idx, step_def in enumerate(template["steps"], start=1):
            section = sections_by_code[step_def["section_code"]]
            cog = step_def.get("combined_op_group")
            step_is_sig = step_def.get("is_significant")
            if step_is_sig is None:
                step_is_sig = _is_significant(step_def["operation_code"])
            if cog:
                step_is_sig = True

            same_group = (
                cog is not None
                and cog == current_cog
                and section.id == current_section_id
            )

            step_info = (step_def, section, step_is_sig)
            if same_group:
                current.append(step_info)
            else:
                if current:
                    groups.append(current)
                current = [step_info]
                current_cog = cog
                current_section_id = section.id
        if current:
            groups.append(current)

        stage_seq = 1
        # Финальный этап — последняя производственная секция (ADR-0092).
        last_production_stage: RouteStage | None = None
        for group in groups:
            primary_step_def, primary_section, primary_is_sig = group[0]

            if is_storage_section(primary_section):
                # Транзитный узел между production-этапами.  Не имеет реальных
                # операций и не требует приёмки.
                stage = RouteStage(
                    route_id=route.id,
                    sequence=stage_seq,
                    section_id=None,
                    stage_kind=STAGE_KIND_TRANSIT,
                    storage_section_id=primary_section.id,
                    norm_time_minutes=None,
                    requires_acceptance=False,
                    allow_parallel=False,
                    is_final=False,  # transit cannot be final
                )
                db.add(stage)
                await db.flush()
            else:
                # Маркер трансформации (ADR-0002): явно из шаблона шага
                # либо из справочника операций участка.
                explicit_transforms = next(
                    (s[0]["transforms_dimensions"] for s in group if s[0].get("transforms_dimensions") is not None),
                    None,
                )
                if explicit_transforms is None:
                    explicit_transforms = await resolve_stage_transforms_dimensions(
                        db,
                        section_id=primary_section.id,
                        operation_codes=[s[0]["operation_code"] for s in group],
                    )
                stage = RouteStage(
                    route_id=route.id,
                    sequence=stage_seq,
                    section_id=primary_section.id,
                    stage_kind=STAGE_KIND_PRODUCTION,
                    is_significant=primary_is_sig,
                    transforms_dimensions=bool(explicit_transforms),
                    norm_time_minutes=primary_step_def.get("norm_time_minutes"),
                    requires_acceptance=True,
                    allow_parallel=False,
                    is_final=False,
                )
                db.add(stage)
                await db.flush()
                last_production_stage = stage

                for op_idx, (step_def, _, _) in enumerate(group, start=1):
                    op = RouteOperation(
                        route_stage_id=stage.id,
                        sequence=op_idx,
                        operation_code=step_def["operation_code"],
                        operation_name=step_def["operation_name"],
                    )
                    db.add(op)

            stage_seq += 1

        if last_production_stage is not None:
            last_production_stage.is_final = True
            await db.flush()

        # Сигнатура маршрута (#214) — по этапам, которые сид только что записал.
        await refresh_route_signature(db, route)
        result[template["code"]] = route

    return result


async def seed_production_routes_from_profiles(
    db: AsyncSession,
    sections_map: dict[str, Section],
) -> int:
    """Create ProductionRoute for each RouteRuleProfile that has route_sections.

    This ensures the frontend sees routes after seeding.
    Each section gets ONE RouteStep (operation_code=None) - operations resolved at runtime.

    sections_map (code → Section) — из run_seed (single source), всегда обязателен.
    """
    profiles = (await db.execute(
        select(RouteRuleProfile).where(RouteRuleProfile.is_active.is_(True))
    )).scalars().all()

    sections_by_code = sections_map

    created_count = 0

    for profile in profiles:
        route_section_codes = profile.route_sections or []
        if not route_section_codes:
            continue

        route_name = f"Dynamic: {profile.name}"
        route_code = f"dynamic_{profile.code}"

        # Check if route already exists. Порядок поиска общий (#326): код, затем
        # имя среди строк БЕЗ кода — код идентифицирует маршрут (#230, ADR-0051),
        # и найденный по имени маршрут с чужим кодом переписывать нельзя.
        #
        # `only_active` НЕ включаем намеренно — как в `seed_routes` выше:
        # повторный `run_seed` обязан обновлять архивный маршрут, а не
        # заводить ему дубль.
        match = await find_route_by_identity(
            db, code=route_code, name=route_name
        )
        route = match.route if match is not None else None

        if route is None:
            route = ProductionRoute(
                code=route_code,
                name=route_name,
                description=f"Автоматический маршрут из профиля '{profile.name}'",
                is_active=True,
                sort_order=profile.priority,
            )
            db.add(route)
            await db.flush()

        # Clear existing stages
        existing_stages = (await db.execute(
            select(RouteStage).where(RouteStage.route_id == route.id)
        )).scalars().all()
        for stage in existing_stages:
            await db.delete(stage)
        await db.flush()

        # Build ONE stage per section (operations resolved at runtime)
        sequence = 0
        # Финальный этап — последняя производственная секция (ADR-0092).
        last_production_stage: RouteStage | None = None
        for section_code in route_section_codes:
            section = sections_by_code.get(section_code)
            if not section:
                continue

            sequence += 1
            if is_storage_section(section):
                stage = RouteStage(
                    route_id=route.id,
                    sequence=sequence,
                    section_id=None,
                    stage_kind=STAGE_KIND_TRANSIT,
                    storage_section_id=section.id,
                    is_final=False,
                    requires_acceptance=False,
                    allow_parallel=False,
                )
                db.add(stage)
                await db.flush()
            else:
                stage = RouteStage(
                    route_id=route.id,
                    sequence=sequence,
                    section_id=section.id,
                    stage_kind=STAGE_KIND_PRODUCTION,
                    is_significant=True,
                    # Операции разрешаются динамически — этап наследует
                    # способность участка из справочника (ADR-0002).
                    transforms_dimensions=await resolve_stage_transforms_dimensions(
                        db, section_id=section.id
                    ),
                    is_final=False,
                    requires_acceptance=True,
                    allow_parallel=False,
                )
                db.add(stage)
                await db.flush()
                last_production_stage = stage

                op = RouteOperation(
                    route_stage_id=stage.id,
                    sequence=1,
                    operation_code=None,  # Resolved dynamically at import time
                    operation_name=section.name,
                )
                db.add(op)

        if last_production_stage is not None:
            last_production_stage.is_final = True
            await db.flush()

        # Сигнатура маршрута (#214) — по этапам, записанным выше.
        await refresh_route_signature(db, route)
        created_count += 1

    await db.flush()
    return created_count
