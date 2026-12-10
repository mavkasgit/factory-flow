"""Поведенческий слой контракта миграций: накат, откат и повторный накат.

Статический контракт (`scripts/check-migrations.py`) читает файл; этот модуль
проверяет то же на живой одноразовой базе `ktm_mig_*`:

- `upgrade head` + `alembic check` — схема после наката совпадает с моделями;
- `up → down → up` для каждой ревизии **после замороженной истории** — откат
  не оставляет мусора, который ломает повторный накат.

Почему только после замороженной истории: полный обход 93 legacy-ревизий на
свежей базе стоит около 11 минут, а 10 из них (`002`-`010`, `019`) объявлены
односторонними и переписыванию не подлежат — это записано в
`backend/alembic/versions/README.md`. Каждая новая ревизия проверяется здесь
в том PR, где появляется, и дальше остаётся под `upgrade head`-канарейкой.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import subprocess
from pathlib import Path

import pytest

from tests.helpers.mig_db import (
    BACKEND_DIR,
    alembic_command,
    alembic_env,
    create_migration_db,
    drop_migration_db,
    migration_db_reachable,
)

VERSIONS_DIR = BACKEND_DIR / "alembic" / "versions"
BASELINE_PATH = BACKEND_DIR.parent / "scripts" / "migrations-baseline.json"

pytestmark = pytest.mark.skipif(
    not migration_db_reachable(),
    reason="PostgreSQL server not reachable for migration test",
)

REVISION_RE = re.compile(
    r'^revision(?:\s*:\s*[^=\n]+)?\s*=\s*["\']([^"\']+)["\']', re.MULTILINE
)
DOWN_RE = re.compile(r"^down_revision(?:\s*:\s*[^=\n]+)?\s*=\s*(.+)$", re.MULTILINE)
IRREVERSIBLE_RE = re.compile(r"^\s*Irreversible\s*:\s*(yes|no)\b", re.MULTILINE | re.IGNORECASE)


def _literal(raw: str) -> str | tuple[str, ...] | None:
    value = ast.literal_eval(raw.strip().rstrip(","))
    if isinstance(value, tuple):
        return tuple(str(item) for item in value)
    return str(value) if value else None


def _is_irreversible(text: str) -> bool:
    """Ревизия объявила откат невозможным (`Irreversible: yes`)."""
    return bool(IRREVERSIBLE_RE.search(text))


def _revision_chain() -> list[tuple[str, str | None, str, bool]]:
    """Ревизии в порядке наката: `(revision, down_revision, имя файла, one-way)`."""
    chain: list[tuple[str, str | None, str, bool]] = []
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        if path.name == "__init__.py":
            continue
        text = path.read_text(encoding="utf-8")
        revision = REVISION_RE.search(text)
        down = DOWN_RE.search(text)
        assert revision is not None, f"{path.name}: не найден `revision`"
        parent = _literal(down.group(1)) if down else None
        assert not isinstance(parent, tuple), f"{path.name}: ветвление не поддержано"
        chain.append((revision.group(1), parent, path.name, _is_irreversible(text)))
    return chain


def _legacy_through() -> str:
    """Последняя замороженная ревизия: до неё поведение не перепроверяем."""
    frozen = json.loads(BASELINE_PATH.read_text(encoding="utf-8")).get("frozen", {})
    assert frozen, f"{BASELINE_PATH}: пустой baseline"
    return max(name[:3] for name in frozen)


def _alembic(*args: str, env: dict[str, str], context: str) -> None:
    """Запустить alembic и упасть на ненулевом коде, назвав ревизию."""
    result = subprocess.run(
        alembic_command(*args),
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"{context}: `alembic {' '.join(args)}` вернул {result.returncode}\n"
        f"{result.stderr or result.stdout}"
    )


def test_head_upgrade_matches_models(tmp_path: Path) -> None:
    """Пустая база + `upgrade head` совпадает с моделями (`alembic check`)."""
    db_name, target_url = asyncio.run(create_migration_db())
    env = alembic_env(target_url, tmp_path)
    try:
        _alembic("upgrade", "head", env=env, context="upgrade head")
        _alembic("check", env=env, context="alembic check")
    finally:
        asyncio.run(drop_migration_db(db_name))


def test_new_revisions_roundtrip(tmp_path: Path) -> None:
    """`up → down → up` для ревизий после baseline; без них — канарейка на head.

    Замороженная история не перепроверяется: часть её объявлена односторонней,
    а полный обход стоит минуты (см. README `alembic/versions`). Новая ревизия
    проходит roundtrip в своём PR; когда новых нет, тест проверяет текущий head,
    чтобы поломка откати последней ревизии не ждала следующего изменения.
    """
    chain = _revision_chain()
    legacy_through = _legacy_through()
    targets = [item for item in chain if item[2][:3] > legacy_through] or [chain[-1]]

    db_name, target_url = asyncio.run(create_migration_db())
    env = alembic_env(target_url, tmp_path)
    try:
        # Первый накат до целевой ревизии идёт одной командой: legacy-цепочка
        # должна подниматься с нуля. Отдельный `alembic`-процесс не помнит
        # enum-типы, созданные предыдущей командой, и падает на повторе.
        _alembic("upgrade", targets[0][0], env=env, context=targets[0][2])
        for revision, parent, filename, irreversible in targets:
            if parent is None or irreversible:
                continue
            _alembic("downgrade", parent, env=env, context=filename)
            _alembic("upgrade", revision, env=env, context=filename)
        _alembic("check", env=env, context="после roundtrip")
    finally:
        asyncio.run(drop_migration_db(db_name))
