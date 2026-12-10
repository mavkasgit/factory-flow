#!/usr/bin/env python
"""Статический контракт миграций: качество файла до запуска на БД.

Проверка нужна на двух шагах, где миграция рождается и где применяется:

- ``npm run db:makemigrate`` - черновик обязан быть непустым;
- ``npm run db:migrate`` - файл обязан пройти контракт до ``alembic upgrade``.

Проверки не ходят в БД и не импортируют приложение, поэтому годятся для
pre-commit и pre-push. История до контракта (``001``-``093``) заморожена в
``scripts/migrations-baseline.json`` по sha256: правка старой ревизии - красный
шаг, пока снимок не обновят осознанно (``--update-baseline``).

Что проверяется у новых файлов:

1. ``revision`` совпадает с именем файла, цепочка линейная, ровно один head;
2. шапка содержит ``Эпик:`` и ``Irreversible: yes|no``;
3. ``downgrade = pass`` допустим только при ``Irreversible: yes`` с причиной;
4. data-миграция (UPDATE/INSERT/DELETE/TRUNCATE) объявляет идемпотентность:
   guard в SQL или ``Idempotent: no - <почему>``;
5. деструктивное изменение (DROP/DELETE/TRUNCATE) объявляет ``Destructive:``,
   ``Restore:`` и имеет тест;
6. у data-миграции есть адресный тест (или ``Test: none - <почему>``);
7. откат объекта, введённого недавней ревизией, требует ``Rework: <тикет>``.

Проект печатает находки на русском: это операторский текст, а не лог линтера.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_VERSIONS = ROOT / "backend" / "alembic" / "versions"
DEFAULT_TESTS = ROOT / "backend" / "tests"
DEFAULT_BASELINE = ROOT / "scripts" / "migrations-baseline.json"

#: Последняя ревизия, написанная до контракта. Замораживать можно только её и
#: более ранние: новая миграция обязана проходить правила, а не попадать в
#: baseline (иначе проверка выключается той же командой, что и включается).
LEGACY_THROUGH = "093"

#: Сколько ревизий назад смотрим, прежде чем считать откат «недавним».
REWORK_WINDOW = 20

REVISION_RE = re.compile(
    r'^revision(?:\s*:\s*[^=\n]+)?\s*=\s*["\']([^"\']+)["\']', re.MULTILINE
)
DOWN_RE = re.compile(r"^down_revision(?:\s*:\s*[^=\n]+)?\s*=\s*(.+)$", re.MULTILINE)
FIELD_RE = re.compile(
    r"^\s*(Эпик|Irreversible|Destructive|Idempotent|Rework|Restore|Test)"
    r"\s*:\s*(.*)$",
    re.MULTILINE,
)
PLACEHOLDER_RE = re.compile(r"<[^>]*>|заполнить", re.IGNORECASE)

DML_RE = re.compile(
    r"\b(UPDATE\s+[\w\"]|INSERT\s+INTO|DELETE\s+FROM|TRUNCATE\s+(?:TABLE\s+)?\w)"
    r"|op\.bulk_insert\(",
    re.IGNORECASE,
)
GUARD_RE = re.compile(
    r"IF\s+NOT\s+EXISTS|IF\s+EXISTS|ON\s+CONFLICT|NOT\s+EXISTS"
    r"|to_regclass|information_schema|\bhas_table\b|\bget_columns\b",
    re.IGNORECASE,
)
DESTRUCTIVE_RE = re.compile(
    r"\bDROP\s+(TABLE|COLUMN)\b|\bDELETE\s+FROM\b|\bTRUNCATE\b"
    r"|op\.drop_(?:table|column|index|constraint)\(",
    re.IGNORECASE,
)
DROP_INTRO = [
    (re.compile(r"op\.create_table\(\s*[\"']([^\"']+)", re.IGNORECASE), "table:{0}"),
    (
        re.compile(
            r"op\.add_column\(\s*[\"']([^\"']+)[\"']\s*,\s*"
            r"(?:sa\.)?Column\(\s*[\"']([^\"']+)",
            re.IGNORECASE,
        ),
        "column:{0}.{1}",
    ),
    (re.compile(r"op\.create_index\(\s*[\"']([^\"']+)", re.IGNORECASE), "index:{0}"),
    (
        re.compile(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"']?([\w.]+)", re.IGNORECASE
        ),
        "table:{0}",
    ),
    (
        re.compile(
            r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?[\"']?([\w.]+)[\"']?\s+"
            r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"']?(\w+)",
            re.IGNORECASE,
        ),
        "column:{0}.{1}",
    ),
    (
        re.compile(
            r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?"
            r"(?:IF\s+NOT\s+EXISTS\s+)?[\"']?(\w+)",
            re.IGNORECASE,
        ),
        "index:{0}",
    ),
]
DROP_REMOVAL = [
    (re.compile(r"op\.drop_table\(\s*[\"']([^\"']+)", re.IGNORECASE), "table:{0}"),
    (
        re.compile(
            r"op\.drop_column\(\s*[\"']([^\"']+)[\"']\s*,\s*[\"']([^\"']+)", re.IGNORECASE
        ),
        "column:{0}.{1}",
    ),
    (re.compile(r"op\.drop_index\(\s*[\"']([^\"']+)", re.IGNORECASE), "index:{0}"),
    (
        re.compile(
            r"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?[\"']?([\w.]+)", re.IGNORECASE
        ),
        "table:{0}",
    ),
    (
        re.compile(
            r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?[\"']?([\w.]+)[\"']?\s+"
            r"DROP\s+COLUMN\s+(?:IF\s+EXISTS\s+)?[\"']?(\w+)",
            re.IGNORECASE,
        ),
        "column:{0}.{1}",
    ),
    (
        re.compile(
            r"DROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?"
            r"[\"']?(\w+)",
            re.IGNORECASE,
        ),
        "index:{0}",
    ),
]


@dataclass
class Revision:
    path: Path
    name: str
    revision: str | None = None
    down: str | tuple[str, ...] | None = None
    doc: str = ""
    fields: dict[str, str] = field(default_factory=dict)
    upgrade: str = ""
    downgrade: str = ""
    down_pass: bool = False
    down_noop: bool = False
    code_without_downgrade: str = ""
    errors: list[str] = field(default_factory=list)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_down(raw: str) -> str | tuple[str, ...] | None:
    raw = raw.strip().rstrip(",")
    if raw in {"None", "none", ""}:
        return None
    if raw.startswith("("):
        ids = re.findall(r"[\"']([^\"']+)[\"']", raw)
        return tuple(ids) if ids else None
    match = re.search(r"[\"']([^\"']+)[\"']", raw)
    return match.group(1) if match else None


def line_without(names: set[int], lines: list[str]) -> str:
    return "\n".join(
        line for number, line in enumerate(lines, start=1) if number not in names
    )


def function_body(node: ast.FunctionDef) -> list[ast.stmt]:
    body = list(node.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def parse_revision(path: Path) -> Revision:
    rev = Revision(path=path, name=path.name)
    text = path.read_text(encoding="utf-8")
    revision = REVISION_RE.search(text)
    down = DOWN_RE.search(text)
    if not revision:
        rev.errors.append("не найден `revision = \"...\"`")
        return rev
    rev.revision = revision.group(1)
    rev.down = parse_down(down.group(1)) if down else None

    try:
        tree = ast.parse(text)
    except SyntaxError as error:
        rev.errors.append(f"файл не разбирается: {error}")
        return rev

    rev.doc = ast.get_docstring(tree) or ""
    rev.fields = {
        key: value.strip() for key, value in FIELD_RE.findall(rev.doc)
    }

    lines = text.splitlines()
    upgraded = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
        ),
        None,
    )
    downgraded = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "downgrade"
        ),
        None,
    )
    if upgraded is None:
        rev.errors.append("нет `def upgrade()`")
    if downgraded is None:
        rev.errors.append("нет `def downgrade()`")
        return rev

    rev.upgrade = "\n".join(
        lines[upgraded.lineno - 1 : upgraded.end_lineno]
    )
    rev.downgrade = "\n".join(
        lines[downgraded.lineno - 1 : downgraded.end_lineno]
    )
    body = function_body(downgraded)
    rev.down_pass = len(body) == 1 and isinstance(body[0], ast.Pass)
    rev.down_noop = not body

    docstring_lines: set[int] = set()
    if (
        tree.body
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, ast.Constant)
        and isinstance(tree.body[0].value.value, str)
    ):
        docstring_lines = set(
            range(tree.body[0].lineno, tree.body[0].end_lineno + 1)
        )
    downgrade_lines = set(range(downgraded.lineno, downgraded.end_lineno + 1))
    hidden = docstring_lines | downgrade_lines
    rev.code_without_downgrade = line_without(hidden, lines)
    return rev


def extract(patterns: list[tuple[re.Pattern[str], str]], code: str) -> set[str]:
    found: set[str] = set()
    for pattern, template in patterns:
        for groups in pattern.findall(code):
            values = groups if isinstance(groups, tuple) else (groups,)
            found.add(template.format(*values))
    return found


def has_test_hint(tests_dir: Path, revision: str, tests_text: str) -> bool:
    number = revision[:3]
    if re.search(re.escape(revision), tests_text):
        return True
    for path in tests_dir.glob("*.py"):
        if "migration" in path.name and number in path.name:
            return True
    return False


def chain_order(revisions: dict[str, Revision]) -> list[str]:
    children: dict[str, list[str]] = defaultdict(list)
    roots: list[str] = []
    for revision, item in revisions.items():
        parents = item.down if isinstance(item.down, tuple) else (
            (item.down,) if item.down else ()
        )
        if not parents:
            roots.append(revision)
        for parent in parents:
            children[parent].append(revision)

    order: list[str] = []
    queue = sorted(roots)
    while queue:
        current = queue.pop(0)
        if current in order:
            continue
        order.append(current)
        queue.extend(sorted(children.get(current, [])))
    return order


def validate(
    *,
    versions_dir: Path,
    tests_dir: Path,
    baseline_path: Path,
) -> tuple[int, list[tuple[str, str]], list[tuple[str, str]]]:
    paths = sorted(
        path for path in versions_dir.glob("*.py") if path.name != "__init__.py"
    )
    revisions = {path.name: parse_revision(path) for path in paths}
    by_revision = {
        item.revision: item for item in revisions.values() if item.revision
    }
    baseline = read_baseline(baseline_path)
    frozen = baseline.get("frozen", {}) if baseline else {}
    # Сам контрактный тест содержит имена ревизий-фикстур; если его читать как
    # доказательство покрытия, будущая ревизия с таким же именем получит
    # ложное «тест есть».
    tests_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in tests_dir.glob("*.py")
        if path.name != "test_migrations_contract.py"
    )

    problems: list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []
    for item in revisions.values():
        for error in item.errors:
            problems.append((item.name, error))

    # 1. Цепочка и имена. Замороженной истории расхождение имени и revision
    #    не чинят (это меняет уже применённую ревизию), но называют вслух.
    for item in revisions.values():
        if not item.revision:
            continue
        expected = item.path.stem
        if item.revision != expected:
            message = (
                f"revision '{item.revision}' не совпадает с именем файла "
                f"'{expected}'"
            )
            if item.name in frozen:
                warnings.append((item.name, message))
            else:
                problems.append((item.name, message))
        parents = item.down if isinstance(item.down, tuple) else (
            (item.down,) if item.down else ()
        )
        for parent in parents:
            if parent not in by_revision:
                problems.append(
                    (item.name, f"down_revision '{parent}' не существует")
                )
    children = defaultdict(list)
    for revision, item in by_revision.items():
        parents = item.down if isinstance(item.down, tuple) else (
            (item.down,) if item.down else ()
        )
        for parent in parents:
            children[parent].append(revision)
    for parent, kids in children.items():
        if len(kids) > 1:
            problems.append(
                (
                    by_revision[kids[0]].name,
                    "ветвление: у '%s' несколько детей %s"
                    % (parent, ", ".join(sorted(kids))),
                )
            )
    heads = [
        revision
        for revision in by_revision
        if revision not in children
    ]
    if len(heads) > 1:
        problems.append(
            ("(цепочка)", "несколько head: " + ", ".join(sorted(heads)))
        )

    order = chain_order(dict(by_revision.items()))
    if len(order) != len(by_revision):
        problems.append(
            ("(цепочка)", "цикл в down_revision: не все ревизии достижимы")
        )
    position = {revision: index for index, revision in enumerate(order)}
    introduced: dict[str, tuple[str, int]] = {}
    for revision in order:
        item = by_revision[revision]
        for obj in extract(DROP_INTRO, item.code_without_downgrade):
            introduced.setdefault(obj, (revision, position[revision]))

    # 2. Контракт новых файлов.
    for item in revisions.values():
        if not item.revision:
            continue
        digest = sha256(item.path)
        legacy = frozen.get(item.name)
        if legacy is not None:
            if legacy.get("sha256") != digest:
                problems.append(
                    (
                        item.name,
                        "замороженная ревизия изменена (sha256 не совпал): "
                        "историю не правят, нужна новая ревизия; осознанный "
                        "снимок - `--update-baseline`",
                    )
                )
            continue

        fields = item.fields
        epic = fields.get("Эпик", "")
        if not epic or PLACEHOLDER_RE.search(epic):
            problems.append(
                (item.name, "шапка: `Эпик:` не заполнен (тикет/эпик)")
            )

        irreversible = fields.get("Irreversible", "").strip()
        lower_irreversible = irreversible.lower()
        if not lower_irreversible.startswith(("yes", "no")):
            problems.append(
                (
                    item.name,
                    "шапка: нужен `Irreversible: yes|no` "
                    "(у `yes` - причина через дефис)",
                )
            )
        if lower_irreversible.startswith("yes"):
            reason = re.sub(r"^yes\s*[-\u2014:]?\s*", "", irreversible, flags=re.IGNORECASE)
            if len(reason.strip()) < 3:
                problems.append(
                    (
                        item.name,
                        "`Irreversible: yes` без причины: почему откат "
                        "невозможен?",
                    )
                )
        elif lower_irreversible.startswith("no"):
            if item.down_pass:
                problems.append(
                    (
                        item.name,
                        "downgrade = pass, но `Irreversible: no`: либо откат, "
                        "либо `Irreversible: yes - <причина>`",
                    )
                )
            elif item.down_noop:
                problems.append(
                    (item.name, "downgrade пуст: откат ничего не делает")
                )

        code = item.code_without_downgrade
        has_data = bool(DML_RE.search(code))
        idempotent = fields.get("Idempotent", "").strip()
        if has_data:
            guarded = bool(GUARD_RE.search(code))
            if not idempotent:
                problems.append(
                    (
                        item.name,
                        "data-миграция без `Idempotent:`: нужен guard "
                        "(`IF NOT EXISTS`/`to_regclass`/`ON CONFLICT`) или "
                        "`Idempotent: no - <почему>`",
                    )
                )
            elif idempotent.lower().startswith("yes") and not guarded:
                problems.append(
                    (
                        item.name,
                        "`Idempotent: yes`, но в SQL нет guard'а: повторный "
                        "прогон небезопасен",
                    )
                )
            elif idempotent.lower().startswith("no"):
                reason = re.sub(
                    r"^no\s*[-\u2014:]?\s*", "", idempotent, flags=re.IGNORECASE
                )
                if len(reason.strip()) < 3:
                    problems.append(
                        (
                            item.name,
                            "`Idempotent: no` без причины: чем оправдан "
                            "неидемпотентный прогон?",
                        )
                    )

        destructive = bool(DESTRUCTIVE_RE.search(code))
        declaration = fields.get("Destructive", "").strip()
        if destructive:
            if not declaration.lower().startswith("yes"):
                problems.append(
                    (
                        item.name,
                        "деструктивное изменение без `Destructive: yes - "
                        "<что теряется>`",
                    )
                )
            if not fields.get("Restore", "").strip():
                problems.append(
                    (
                        item.name,
                        "деструктивное изменение без `Restore:`: как "
                        "восстанавливаются данные?",
                    )
                )

        rework_field = fields.get("Rework", "").strip()
        rework_reason = ""
        if rework_field and not rework_field.lower().startswith("no"):
            rework_reason = re.sub(
                r"^yes\s*[-\u2014:]?\s*", "", rework_field, flags=re.IGNORECASE
            ).strip()
            if len(rework_reason) < 3:
                problems.append((item.name, "`Rework:` без причины"))
        for obj in extract(DROP_REMOVAL, code):
            source = introduced.get(obj)
            if not source:
                continue
            source_revision, source_position = source
            delta = position.get(item.revision, 0) - source_position
            if 0 < delta <= REWORK_WINDOW and not rework_reason:
                problems.append(
                    (
                        item.name,
                        f"откат {obj}, введённого {source_revision} "
                        f"({delta} ревизий назад): нужен "
                        "`Rework: <тикет> - <почему разворот>`",
                    )
                )

        if has_data or destructive:
            test_field = fields.get("Test", "").strip()
            if not test_field and not has_test_hint(
                tests_dir, item.revision, tests_text
            ):
                problems.append(
                    (
                        item.name,
                        "у data/деструктивной миграции нет адресного теста: "
                        "`backend/tests/test_migration_<NNN>_*.py` или "
                        "`Test: none - <почему>`",
                    )
                )
            elif test_field.lower().startswith("none"):
                reason = re.sub(
                    r"^none\s*[-\u2014:]?\s*", "", test_field, flags=re.IGNORECASE
                )
                if len(reason.strip()) < 3:
                    problems.append(
                        (item.name, "`Test: none` без причины")
                    )

    problems.sort()
    warnings.sort()
    return len(paths), problems, warnings


def read_baseline(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise SystemExit(f"{path}: baseline не читается: {error}") from error
    if not isinstance(payload, dict):
        raise SystemExit(f"{path}: baseline должен быть JSON-объектом")
    frozen = payload.get("frozen", {})
    if not isinstance(frozen, dict):
        raise SystemExit(f"{path}: поле `frozen` должно быть объектом")
    return payload


def write_baseline(
    *,
    versions_dir: Path,
    baseline_path: Path,
) -> int:
    existing = read_baseline(baseline_path) or {}
    frozen = existing.get("frozen", {})
    if not isinstance(frozen, dict):
        frozen = {}
    updated: dict[str, dict[str, str]] = {}
    changed: list[str] = []
    skipped: list[str] = []
    for path in sorted(versions_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        number = path.stem[:3]
        known = frozen.get(path.name)
        if known is None:
            if not number.isdigit() or number > LEGACY_THROUGH:
                skipped.append(path.name)
                continue
            reason = f"legacy до контракта (снимок {datetime.now(UTC):%Y-%m-%d})"
        else:
            reason = str(known.get("reason", "legacy до контракта"))
            if known.get("sha256") != sha256(path):
                changed.append(path.name)
        updated[path.name] = {"sha256": sha256(path), "reason": reason}

    payload = {
        "comment": (
            "Замороженная история до контракта. Правка такой ревизии требует "
            "осознанного `--update-baseline` и отдельного объяснения в PR."
        ),
        "reviewed": f"{datetime.now(UTC):%Y-%m-%d}",
        "frozen": dict(sorted(updated.items())),
    }
    baseline_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"baseline: {len(updated)} файлов -> {baseline_path}")
    if changed:
        print("перезаписаны изменённые legacy-файлы: " + ", ".join(changed))
    if skipped:
        print(
            "пропущены новые миграции (baseline только для legacy <= "
            f"{LEGACY_THROUGH}): " + ", ".join(skipped)
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Статический контракт Alembic-миграций",
    )
    parser.add_argument("--versions-dir", type=Path, default=DEFAULT_VERSIONS)
    parser.add_argument("--tests-dir", type=Path, default=DEFAULT_TESTS)
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="заморозить историю до контракта (осознанный шаг, отдельный коммит)",
    )
    args = parser.parse_args()

    if args.update_baseline:
        return write_baseline(
            versions_dir=args.versions_dir,
            baseline_path=args.baseline,
        )

    if not args.baseline.is_file():
        print(
            f"migrations: нет baseline {args.baseline}. Соберите его один раз: "
            "npm run migrations:baseline",
            file=sys.stderr,
        )
        return 2

    total, problems, warnings = validate(
        versions_dir=args.versions_dir,
        tests_dir=args.tests_dir,
        baseline_path=args.baseline,
    )
    for name, message in warnings:
        print(f"migrations: замечание {name}: {message}", file=sys.stderr)
    if not problems:
        print(
            f"migrations: контракт соблюдён ({total} файлов, "
            f"{len(warnings)} замечаний)"
        )
        return 0

    print(f"migrations: КРАСНО - {len(problems)} нарушений", file=sys.stderr)
    for name, message in problems:
        print(f"  {name}: {message}", file=sys.stderr)
    print(
        "Контракт описан в docs/quality/migrations.md. История до контракта "
        "заморожена в scripts/migrations-baseline.json.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
