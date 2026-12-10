"""Корень точек восстановления — один для всех Python-скриптов.

`<KTM_BACKUP_ROOT>` хранит слепки dev-БД (`snapshots/`) и артефакты changeset
(`changesets/<label>/`) вне репозитория и вне `data/`. Инцидент 2026-12-10:
`git worktree remove --force` прошёл через junction и снёс `data` целиком
вместе с `data/backups/snapshots` — предохранитель внутри зоны поражения не
предохранитель (ADR-0026 §5).

Модуль — единственный источник дефолта и разбора `KTM_BACKUP_ROOT` для
`db:snapshot` и `sync:ekranchik`; второй писатель не заводит своё правило.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

#: Корень репозитория: модуль лежит в `scripts/`.
ROOT = Path(__file__).resolve().parents[1]
BACKUP_ROOT_ENV = "KTM_BACKUP_ROOT"

#: Дефолт хоста; в документации пишется как `<KTM_BACKUP_ROOT>`, без копии пути.
DEFAULT_BACKUP_ROOT = Path(r"C:\Users\LogoPrint\VibeCoding\_backups\ktm2000")


def resolve_backup_root(env: Mapping[str, str] | None = None) -> Path:
    """Корень точек восстановления: `KTM_BACKUP_ROOT` или дефолт хоста.

    Чистая функция: окружение приходит аргументом (или `os.environ`), файлов
    не трогает. Пустое значение — дефолт; относительный путь считается от корня
    репозитория.
    """
    source = os.environ if env is None else env
    raw = source.get(BACKUP_ROOT_ENV, "").strip()
    if not raw:
        return DEFAULT_BACKUP_ROOT
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (ROOT / path).resolve()


def snapshot_dir(env: Mapping[str, str] | None = None) -> Path:
    """Каталог слепков dev-БД внутри корня точек восстановления."""
    return resolve_backup_root(env) / "snapshots"


def changeset_dir(label: str, env: Mapping[str, str] | None = None) -> Path:
    """Каталог артефактов приёмки одной метки (`#<тикет>-<slug>`)."""
    return resolve_backup_root(env) / "changesets" / label
