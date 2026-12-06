from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.import_template import ImportTemplate
from app.seeds.canon.models import PlantConfig
from app.seeds.canon.registry import build_plant_config
from app.seeds.import_templates import IMPORT_TEMPLATES
from app.seeds.routes import ROUTES
from app.seeds.seeders.cleanup_seeder import clear_generated_production_data
from app.seeds.seeders.defect_types_seeder import seed_defect_types
from app.seeds.seeders.dimension_types_seeder import seed_dimension_types
from app.seeds.seeders.import_template_seeder import seed_import_template
from app.seeds.seeders.processing_flags_seeder import seed_processing_flags
from app.seeds.seeders.product_1c_skipped_seeder import seed_product_1c_skipped
from app.seeds.seeders.route_rule_profile_seeder import (
    seed_route_rule_profile_for_template,
)
from app.seeds.seeders.routes_seeder import (
    seed_production_routes_from_profiles,
    seed_routes,
)
from app.seeds.seeders.sections_seeder import seed_section_operations, seed_sections
from app.seeds.seeders.selection_rules_seeder import seed_selection_rules
from app.seeds.seeders.spgs_seeder import seed_spgs
from app.seeds.seeders.users_seeder import seed_users
from app.services.import_storage import restore_pinned_import_records


async def run_full_seed(
    db: AsyncSession, force: bool = False, config: PlantConfig | None = None
) -> dict:
    """Seed all reference data in one transaction.

    Принимает typed PlantConfig (ADR-0004). Если config=None — строит
    из RAW-данных. Returns counters for each entity type.
    """
    if config is None:
        config = build_plant_config()

    result: dict = {}

    if force:
        result["cleanup"] = await clear_generated_production_data(db)

    # 0. System user + demo users (system is also seeded in migration 001)
    users_map = await seed_users(db)
    result["users"] = len(users_map)

    # 1. Sections (required by routes) — typed из PlantConfig
    sections_map = await seed_sections(db, config.production.sections)
    result["sections"] = len(sections_map)

    # 1.1. Section operations — typed из PlantConfig
    ops_count = await seed_section_operations(db, sections_map, config.production)
    result["section_operations"] = ops_count

    # 1.1.1. Processing flags reference catalog (#17)
    flags_map = await seed_processing_flags(db)
    result["processing_flags"] = len(flags_map)

    # 1.1.1.1. Реестр исключений разбора ОСВ (#464): разобранные строки 1С
    # уходят в статус `skipped`, а не в ошибки. Идемпотентно: сид только
    # добавляет недостающие записи и не перезаписывает решения человека.
    skipped_registry = await seed_product_1c_skipped(db)
    result["product_1c_skipped"] = skipped_registry["created"]

    # 1.1.2. Defect types reference catalog (#25)
    defect_types_count = await seed_defect_types(db, config.quality.defect_types)
    result["defect_types"] = defect_types_count

    # 1.2. Storage Production Groups (SPG)
    spgs_count = await seed_spgs(db, config.routing.spgs, sections_map)
    result["spgs"] = spgs_count

    # 1.2.1. Dimension types + length_mm bindings for existing products
    dimensions_result = await seed_dimension_types(db)
    result["dimension_types"] = dimensions_result["dimension_types"]
    result["product_dimensions"] = dimensions_result["product_dimensions"]

    # 1.3. ImportTemplate (needed by profile); сеем шаблоны плана (#15).
    # Дефолтный маппинг остатков в таблицу не попадает — он живёт в
    # app/stock/remainders_columns.json (см. ADR-0003 «Обновление»).
    templates_by_code: dict[str, ImportTemplate] = {}
    for template_data in IMPORT_TEMPLATES:
        tpl = await seed_import_template(db, template_data)
        templates_by_code[tpl.code] = tpl
    if not templates_by_code:
        raise RuntimeError("No import templates defined")
    result["import_templates"] = len(templates_by_code)

    # 1.3. RouteRuleProfile (needs template.id); сеем все профили (#12):
    # каждый профиль привязан к шаблону через import_template_code.
    if not config.routing.route_rule_profiles:
        raise RuntimeError("No route rule profiles defined")
    profiles_by_code: dict[str, object] = {}
    for profile_def in config.routing.route_rule_profiles:
        profile = await seed_route_rule_profile_for_template(
            db,
            profile_def,
            templates_by_code,
        )
        profiles_by_code[profile.code] = profile
    result["route_rule_profiles"] = len(profiles_by_code)

    # 1.4. ProductionRoutes from RouteRuleProfile (ONE step per section)
    # Must run AFTER profile creation so lookup by profile.code/name works for idempotency
    dynamic_routes_count = await seed_production_routes_from_profiles(db, sections_map)
    result["routes"] = dynamic_routes_count

    # 1.5. Static universal route (contains all sections, filtered by rules)
    if ROUTES:
        static_routes = await seed_routes(db, ROUTES, force=force, sections_map=sections_map)
        result["routes"] += len(static_routes)

    # 2. ImportTemplate and profile already seeded above (moved up for dependency order)

    # 3. Routes (static routes replaced by dynamic production routes above)

    # 4. SelectionRules (needs profile); group by profile_code (#12)
    rules_by_profile: dict[str, list[object]] = {}
    for rule_def in config.routing.selection_rules:
        rules_by_profile.setdefault(rule_def.profile_code, []).append(rule_def)

    total_rules = 0
    for pcode, profile_rules in rules_by_profile.items():
        target_profile = profiles_by_code.get(pcode)
        if target_profile is None:
            raise RuntimeError(f"Profile '{pcode}' not found for selection rules")
        total_rules += await seed_selection_rules(db, profile_rules, target_profile, sections_map)
    result["selection_rules"] = total_rules

    # #288 п.6: вернуть запись защищённым оригиналам с диска (лист «План
    # февраль 26 02»). Идемпотентно и тихо, если файла на этой машине нет
    # (данные заказчика вне git). Держим в конце: cleanup выше мог стереть
    # запись, а байты защищённого оригинала не трогались.
    result["pinned_import_files_restored"] = len(
        await restore_pinned_import_records(db)
    )

    return result
