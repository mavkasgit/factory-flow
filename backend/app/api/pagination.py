"""`limit` пагинируемых ручек с общими границами (#552).

Минимальная страница — 200 строк, потолок — 500. Ручка, которой 200 не влезает
по весу ответа, передаёт свой `max_value` и объясняет это комментарием рядом с
`page_limit(...)`, а не молча оставляет 50.
"""

from __future__ import annotations

from typing import Any

from fastapi import Query

from app.core.pagination import PAGE_LIMIT_DEFAULT, PAGE_LIMIT_MAX


def page_limit(
    *,
    default: int = PAGE_LIMIT_DEFAULT,
    max_value: int = PAGE_LIMIT_MAX,
    description: str = "Размер страницы, строк",
) -> Any:
    """`limit` ручки с общими границами: 200 по умолчанию, 1..500."""
    return Query(default=default, ge=1, le=max_value, description=description)
