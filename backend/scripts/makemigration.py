#!/usr/bin/env python
"""``alembic revision --autogenerate`` без пустых ревизий.

``npm run db:makemigrate -- "описание"`` создаёт черновик и сразу говорит,
если автогенерация не нашла изменений: пустая ревизия - это шум в истории,
который потом пытаются «дополнить» следующей миграцией. Дальше автор обязан
заполнить шапку и покрыть data-часть тестом: полный контракт проверит
``npm run migrations:check`` и ``npm run db:migrate``.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
VERSIONS = BACKEND / "alembic" / "versions"
GENERATED_RE = re.compile(r"Generating\s+(.+?\.py)")


def upgrade_is_empty(path: Path) -> bool:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return False
    upgraded = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
        ),
        None,
    )
    if upgraded is None:
        return True
    body = list(upgraded.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    return not body or all(isinstance(node, ast.Pass) for node in body)


def newest_revision(started_at: float) -> Path | None:
    candidates = [
        path
        for path in VERSIONS.glob("*.py")
        if path.name != "__init__.py" and path.stat().st_mtime >= started_at - 5
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def main() -> int:
    message = " ".join(sys.argv[1:]).strip()
    if not message:
        print(
            "нужно описание: npm run db:makemigrate -- \"что меняем\"",
            file=sys.stderr,
        )
        return 2

    started_at = time.time()
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "revision",
            "--autogenerate",
            "-m",
            message,
        ],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        check=False,
    )
    output = completed.stdout + completed.stderr
    if output:
        print(output.strip())
    if completed.returncode != 0:
        return completed.returncode

    match = GENERATED_RE.search(output)
    created = Path(match.group(1)) if match else None
    if created is not None and not created.is_absolute():
        created = BACKEND / created
    if created is None or not created.is_file():
        created = newest_revision(started_at)
    if created is None or not created.is_file():
        print(
            "alembic не оставил файла ревизии. Скорее всего, изменений схемы "
            "нет: сначала правка моделей, потом makemigrate.",
            file=sys.stderr,
        )
        return 1

    if upgrade_is_empty(created):
        created.unlink()
        print(
            "пустая автогенерация: изменений схемы нет, файл удалён. "
            "Правка только данных - это не схема: используйте "
            "`npm run db:sql` (dev) или осознанную data-миграцию с Эпик/тестом.",
            file=sys.stderr,
        )
        return 1

    try:
        shown = created.relative_to(BACKEND)
    except ValueError:
        shown = created
    print(f"\nчерновик: {shown}")
    print("перед запуском:")
    print("  - заполните `Эпик:` и `Irreversible:` (mako уже ставит заготовки);")
    print("  - для data-части: `Idempotent:`/`Destructive:`/`Restore:` и тест;")
    print("  - проверка: npm run migrations:check")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
