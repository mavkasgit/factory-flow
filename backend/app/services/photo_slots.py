"""Имена файлов слотов фото в storage.

Слот фото называется ``<sku>_<product_id>_<kind>.<ext>`` (загрузка через
``POST /api/products/{id}/photo``). SKU приходит из 1С и может содержать
символы, которые недопустимы в имени файла на Windows — а storage в dev и prod
это bind-mount в NTFS. Пример из каталога: ``Ш-15,6*8,8*6`` (1С пишет размеры
через ``*``).

Заменяем только недопустимые символы на ``_``; кириллица, запятые и пробелы
остаются как есть, чтобы имя файла читалось рядом с артикулом. ``product_id``
в имени уже разводит слоты разных артикулов, поэтому замена не создаёт
коллизий между карточками.
"""

from __future__ import annotations

from typing import Literal

#: Слот изображения артикула. Отдельный тип, чтобы `kind` не был «голой строкой»:
#: опечатка в имени слота ломает путь в БД, а не падает.
PhotoKind = Literal["full", "thumb", "drawing"]

#: Символы, запрещённые в имени файла на Windows (и в NTFS через bind-mount).
FILESYSTEM_UNSAFE_CHARS = frozenset('<>:"/\\|?*')

#: Имя файла на Windows не может оканчиваться точкой или пробелом.
_UNSAFE_TRAILING = ". "


def safe_sku_token(sku: str) -> str:
    """SKU, пригодный для имени файла: недопустимые символы → ``_``."""
    token = "".join(
        "_" if char in FILESYSTEM_UNSAFE_CHARS or ord(char) < 32 else char
        for char in str(sku or "")
    )
    token = token.rstrip(_UNSAFE_TRAILING)
    return token or "sku"


def photo_slot_name(sku: str, product_id: int, kind: PhotoKind, ext: str) -> str:
    """Имя файла слота: ``<safe sku>_<id>_<kind>.<ext>``."""
    suffix = str(ext or "").lstrip(".")
    return f"{safe_sku_token(sku)}_{product_id}_{kind}.{suffix or 'jpg'}"
