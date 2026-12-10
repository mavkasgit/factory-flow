"""Имена слотов фото: SKU из 1С может содержать символы, запрещённые в файлах.

Storage в dev и prod — bind-mount в NTFS: `*`, `?`, `:`, `/` и т.п. в имени
файла недопустимы. Артикул `Ш-15,6*8,8*6` (1С пишет размеры через `*`) должен
загружаться и раздаваться, поэтому имя слота санитизируется.
"""

from __future__ import annotations

import pytest
from app.services.photo_slots import photo_slot_name, safe_sku_token


@pytest.mark.parametrize(
    ("sku", "expected"),
    [
        ("Ш-15,6*8,8*6", "Ш-15,6_8,8_6"),
        ("ALS1103", "ALS1103"),
        ("347", "347"),
        ("ЮП-003", "ЮП-003"),
        ('a<b>c:d"e/f\\g|h?i*j', "a_b_c_d_e_f_g_h_i_j"),
        ("SKU\x01control", "SKU_control"),
    ],
)
def test_safe_sku_token_replaces_filesystem_unsafe(sku: str, expected: str) -> None:
    assert safe_sku_token(sku) == expected


def test_safe_sku_token_strips_trailing_dot_and_space() -> None:
    assert safe_sku_token("Ш-15,6*8,8. ") == "Ш-15,6_8,8"


def test_safe_sku_token_never_empty() -> None:
    assert safe_sku_token("") == "sku"
    assert safe_sku_token("   ") == "sku"


def test_photo_slot_name_keeps_product_id_and_kind() -> None:
    assert (
        photo_slot_name("Ш-15,6*8,8*6", 186, "full", "png")
        == "Ш-15,6_8,8_6_186_full.png"
    )
    # Расширение с точкой и подпись слота не задваиваются.
    assert photo_slot_name("347", 7, "thumb", ".jpg") == "347_7_thumb.jpg"
    # Пустое расширение — jpg, как у загрузки без суффикса.
    assert photo_slot_name("347", 7, "drawing", "") == "347_7_drawing.jpg"
