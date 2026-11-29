"""Unit tests for anod color extraction from product names."""

from __future__ import annotations

import pytest
from app.services.color_extraction import extract_color_from_text, resolve_payload_color
from app.services.route_builder import _assemble_name_values
from app.services.route_name_builder import build_route_name


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("РП-АКТ-03 2,7 м анодтитан матов", "титан"),
        ("РП-АКТ-03 2,7 м анодчерный матов", "черный"),
        ("РП-АКТ-03 2,7 м анодчёрный матов", "черный"),
        ("Стык 38 мм. 2,7 анод.серебро, матовый", "серебро"),
        ("Профиль анодшампань глянец", "шампань"),
        ("Профиль анодзолото", "золото"),
        ("Профиль анодбронза", "бронза"),
        ("Профиль анодмедь матовый", "медь"),
        ("Профиль анодмед матовый", "медь"),
        ("Профиль анодсеребро", "серебро"),
        ("Без цветового токена", None),
    ],
)
def test_extract_color_from_text_tokens(text: str, expected: str | None) -> None:
    assert extract_color_from_text(text) == expected


def test_extract_color_from_text_longest_token_priority() -> None:
    assert extract_color_from_text("анодмедь профиль") == "медь"
    assert extract_color_from_text("анодмед профиль") == "медь"


def test_resolve_payload_color_keeps_explicit_excel_color() -> None:
    assert resolve_payload_color("серебро", "… анодтитан …") == "серебро"


def test_resolve_payload_color_fallback_from_product_name() -> None:
    assert resolve_payload_color(None, "… анодшампань …") == "шампань"


def test_resolve_payload_color_composite_takes_last_segment() -> None:
    assert resolve_payload_color("анодсеребро/анодтитан/анодчерный", None) == "черный"


def test_resolve_payload_color_composite_last_segment_extracted() -> None:
    assert resolve_payload_color("серебро/анодтитан", None) == "титан"


def test_dynamic_route_name_for_anodtitan_contains_titan() -> None:
    pattern = "{output_kind} - {press_op} - {drill_op} - {shot_op} - {color} - {pack_op}"
    resolved_names = {
        ("PRESSING", "PRESSING"): "Окно",
        ("ANODIZING", "ANODIZING"): "Титан",
        ("ANODIZING", "PACK"): "Стрейч",
    }
    included_sections = [
        "RAW_STOCK",
        "PRESSING",
        "SHOT_BLAST",
        "ANODIZING",
        "WIP_STOCK",
        "SAWING",
        "PACKING",
        "FINISHED_STOCK",
    ]

    values = _assemble_name_values(
        resolved_names, included_sections, {"output_kind": "ГП"},
    )
    route_name = build_route_name(pattern, values)

    assert "Титан" in route_name
    assert "Медь" not in route_name
    assert "Серебро" not in route_name


# ─── {color} профильный слот (#499) ──────────────────────────────────────────


def test_color_slot_resolves_from_lamination_without_anodizing() -> None:
    """В профиле ламинации цвет берётся с участка ``LAMINATION``."""
    resolved_names = {("LAMINATION", "LAMINATION"): "Дуб"}
    included_sections = [
        "RAW_STOCK",
        "LAMINATION",
        "DRILLING",
        "SAWING",
        "PACKING",
        "FINISHED_STOCK",
        "SHIPMENT",
        "SHIPPED",
    ]

    values = _assemble_name_values(resolved_names, included_sections, {"output_kind": "ГП"})

    assert values["color"] == "Дуб"


def test_color_slot_keeps_anodizing_priority_when_both_sections_present() -> None:
    """Упаковочный профиль (ANODIZING + LAMINATION) остаётся прежним."""
    resolved_names = {
        ("ANODIZING", "ANODIZING"): "Титан",
        ("LAMINATION", "LAMINATION"): "Дуб",
    }
    included_sections = ["RAW_STOCK", "ANODIZING", "LAMINATION", "PACKING"]

    values = _assemble_name_values(resolved_names, included_sections, {"output_kind": "ГП"})

    assert values["color"] == "Титан"


def test_color_slot_empty_when_no_color_section_included() -> None:
    """Профиль без анодирования и ламинации не получает цвет."""
    resolved_names = {("LAMINATION", "LAMINATION"): "Дуб"}
    included_sections = ["RAW_STOCK", "DRILLING", "SAWING", "PACKING"]

    values = _assemble_name_values(resolved_names, included_sections, {"output_kind": "ГП"})

    assert values["color"] == ""
    assert values["operations"] == ""


def test_lamination_route_name_uses_color_from_lamination_section() -> None:
    """Имя маршрута ламинации: ``{output_kind} - {color} - ...``."""
    pattern = "{output_kind} - {color} - {drill_op} - {saw_op} - {packing_op}"
    resolved_names = {
        ("LAMINATION", "LAMINATION"): "Дуб",
        ("DRILLING", "DRILLING"): "Сверловка",
        ("SAWING", "SAWING"): "Резка на 0,9 м",
        ("PACKING", "PACKING"): "Упаковка",
    }
    included_sections = [
        "RAW_STOCK",
        "LAMINATION",
        "DRILLING",
        "SAWING",
        "PACKING",
        "FINISHED_STOCK",
        "SHIPMENT",
        "SHIPPED",
    ]

    values = _assemble_name_values(resolved_names, included_sections, {"output_kind": "ГП"})
    route_name = build_route_name(pattern, values)

    assert route_name == "ГП - Дуб - Сверловка - Резка на 0,9 м - Упаковка"