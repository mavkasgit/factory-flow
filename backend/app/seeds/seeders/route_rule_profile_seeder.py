from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.import_template import ImportTemplate
from app.models.route import RouteRuleProfile
from app.seeds.canon.models import RouteRuleProfileDef
from app.seeds.route_rule_profiles import ROUTE_RULE_PROFILE_FIELD_MAP
from app.seeds.upsert import upsert_by_key


async def seed_route_rule_profile(
    db: AsyncSession,
    profile_def: RouteRuleProfileDef,
    *,
    import_template_id: int | None = None,
) -> RouteRuleProfile:
    """Upsert RouteRuleProfile by code. Returns the object with id set."""
    def resolve(row: RouteRuleProfileDef) -> dict:
        values: dict = {}
        if row.route_name_pattern is not None:
            values["route_name_pattern"] = row.route_name_pattern
        if import_template_id is not None:
            values["import_template_id"] = import_template_id
        values["excel_column_passport"] = [
            col.model_dump() for col in row.excel_column_passport
        ]
        return values

    result = await upsert_by_key(
        db,
        RouteRuleProfile,
        [profile_def],
        key_field="code",
        field_map=ROUTE_RULE_PROFILE_FIELD_MAP,
        resolve=resolve,
    )
    return result[profile_def.code]


async def seed_route_rule_profile_for_template(
    db: AsyncSession,
    profile_def: RouteRuleProfileDef,
    templates_by_code: Mapping[str, ImportTemplate],
) -> RouteRuleProfile:
    """Seed one profile, binding it to its import template by seed code.

    The single place where ``import_template_code`` of the profile definition
    becomes ``import_template_id``: no code in the definition (or a code with
    no seeded template) means no binding. ``run_seed`` seeds every profile
    through here, and tests that need a live UI-path binding (template →
    profile resolution) must use the same function instead of re-deriving the
    condition — a copy in a test would silently diverge from the seed.
    """
    template_obj = (
        templates_by_code.get(profile_def.import_template_code)
        if profile_def.import_template_code
        else None
    )
    return await seed_route_rule_profile(
        db,
        profile_def,
        import_template_id=template_obj.id if template_obj else None,
    )
