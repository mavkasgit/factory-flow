#!/usr/bin/env python
"""``alembic upgrade`` с контрактом миграций до и проверкой дрейфа после.

Вызывается из ``npm run db:migrate`` (и из ``predev``). Порядок:

1. статический контракт ``scripts/check-migrations.py`` - до подключения к БД;
2. ``alembic upgrade <target>`` - как раньше, цель по умолчанию ``head``;
3. ``alembic check`` - предупреждение, если модели разошлись с миграциями.

Дрейф после upgrade - предупреждение, а не отказ: dev-стенд должен подниматься,
даже если автор забыл ревизию, но забывчивость видна сразу и не тонет в логе.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
CHECKER = ROOT / "scripts" / "check-migrations.py"


def run(command: list[str]) -> int:
    completed = subprocess.run(command, cwd=BACKEND, check=False)
    return completed.returncode


def main() -> int:
    contract = subprocess.run(
        [sys.executable, str(CHECKER)],
        cwd=ROOT,
        check=False,
    )
    if contract.returncode != 0:
        print(
            "db:migrate остановлен: миграции не прошли контракт. "
            "База не тронута.",
            file=sys.stderr,
        )
        return contract.returncode

    target = sys.argv[1:] or ["head"]
    code = run([sys.executable, "-m", "alembic", "upgrade", *target])
    if code != 0:
        return code

    drift = subprocess.run(
        [sys.executable, "-m", "alembic", "check"],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        check=False,
    )
    if drift.returncode != 0:
        output = (drift.stdout + drift.stderr).strip()
        print(
            "ВНИМАНИЕ: модели и миграции разошлись. Нужна новая ревизия: "
            "npm run db:makemigrate -- \"описание\"",
            file=sys.stderr,
        )
        if output:
            print(output, file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
