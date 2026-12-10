"""Статический контракт миграций: проверки умеют падать, а не только зеленеть."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[2] / "scripts" / "check-migrations.py"

DEFAULT_HEADER = {
    "Эпик": "#999",
    "Irreversible": "no",
    "Destructive": "no",
    "Idempotent": "yes",
    "Rework": "no",
}


def make_env(tmp_path: Path, frozen: dict | None = None):
    versions = tmp_path / "versions"
    tests = tmp_path / "tests"
    versions.mkdir()
    tests.mkdir()
    baseline = tmp_path / "baseline.json"
    payload = {"reviewed": "2026-12-10", "frozen": frozen or {}}
    baseline.write_text(json.dumps(payload), encoding="utf-8")
    return versions, tests, baseline


def write_migration(
    directory: Path,
    name: str,
    *,
    header: dict[str, str] | None = None,
    upgrade: str = 'op.add_column("products", sa.Column("x", sa.Integer()))',
    downgrade: str = 'op.drop_column("products", "x")',
    down: str = "None",
    revision: str | None = None,
) -> Path:
    fields = DEFAULT_HEADER if header is None else header
    header_text = "\n".join(f"{key}: {value}" for key, value in fields.items())
    revision = revision or Path(name).stem
    text = (
        '"""Тестовая ревизия.\n\n'
        f"{header_text}\n"
        '"""\n\n'
        "from alembic import op\n"
        "import sqlalchemy as sa\n\n"
        f'revision: str = "{revision}"\n'
        f"down_revision: str | None = {down}\n"
        "branch_labels = None\n"
        "depends_on = None\n\n\n"
        "def upgrade() -> None:\n"
        f"    {upgrade}\n\n\n"
        "def downgrade() -> None:\n"
        f"    {downgrade}\n"
    )
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def run_checker(versions: Path, tests: Path, baseline: Path):
    return subprocess.run(
        [
            sys.executable,
            str(CHECKER),
            "--versions-dir",
            str(versions),
            "--tests-dir",
            str(tests),
            "--baseline",
            str(baseline),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_valid_new_migration_passes(tmp_path: Path):
    versions, tests, baseline = make_env(tmp_path)
    write_migration(versions, "094_add_x.py")

    result = run_checker(versions, tests, baseline)

    assert result.returncode == 0, result.stderr


def test_downgrade_pass_requires_irreversible(tmp_path: Path):
    versions, tests, baseline = make_env(tmp_path)
    header = {**DEFAULT_HEADER, "Irreversible": "no"}
    write_migration(versions, "094_drop_y.py", header=header, downgrade="pass")

    result = run_checker(versions, tests, baseline)

    assert result.returncode == 1
    assert "downgrade = pass" in result.stderr


def test_data_requires_idempotency_declaration(tmp_path: Path):
    versions, tests, baseline = make_env(tmp_path)
    header = {key: value for key, value in DEFAULT_HEADER.items()
              if key != "Idempotent"}
    write_migration(
        versions,
        "094_backfill.py",
        header=header,
        upgrade='op.execute("UPDATE products SET x = 1")',
        downgrade='op.execute("UPDATE products SET x = NULL")',
    )

    result = run_checker(versions, tests, baseline)

    assert result.returncode == 1
    assert "Idempotent" in result.stderr


def test_data_with_reason_and_test_passes(tmp_path: Path):
    versions, tests, baseline = make_env(tmp_path)
    header = {
        **DEFAULT_HEADER,
        "Idempotent": "no - разовый перенос, покрыт тестом",
    }
    write_migration(
        versions,
        "094_backfill.py",
        header=header,
        upgrade='op.execute("UPDATE products SET x = 1")',
        downgrade='op.execute("UPDATE products SET x = NULL")',
    )
    (tests / "test_migration_094_backfill.py").write_text(
        "def test_backfill():\n    assert True\n", encoding="utf-8"
    )

    result = run_checker(versions, tests, baseline)

    assert result.returncode == 0, result.stderr


def test_data_without_test_is_red_until_waiver(tmp_path: Path):
    versions, tests, baseline = make_env(tmp_path)
    header = {
        **DEFAULT_HEADER,
        "Idempotent": "no - разовый перенос",
    }
    write_migration(
        versions,
        "094_backfill.py",
        header=header,
        upgrade='op.execute("UPDATE products SET x = 1")',
        downgrade='op.execute("UPDATE products SET x = NULL")',
    )

    result = run_checker(versions, tests, baseline)
    assert result.returncode == 1
    assert "нет адресного теста" in result.stderr

    write_migration(
        versions,
        "094_backfill.py",
        header={**header, "Test": "none - проверено вручную на снапшоте"},
        upgrade='op.execute("UPDATE products SET x = 1")',
        downgrade='op.execute("UPDATE products SET x = NULL")',
    )
    result = run_checker(versions, tests, baseline)
    assert result.returncode == 0, result.stderr


def test_destructive_requires_declaration_and_restore(tmp_path: Path):
    versions, tests, baseline = make_env(tmp_path)
    header = {
        **DEFAULT_HEADER,
        "Irreversible": "yes - таблица удалена",
        "Test": "none - удаление покрыто ревизией 094",
    }
    write_migration(
        versions,
        "094_drop_old.py",
        header=header,
        upgrade='op.drop_table("old")',
        downgrade="pass",
    )

    result = run_checker(versions, tests, baseline)

    assert result.returncode == 1
    assert "Destructive" in result.stderr
    assert "Restore" in result.stderr


def test_rework_of_recent_object_requires_ticket(tmp_path: Path):
    versions, tests, baseline = make_env(tmp_path)
    write_migration(versions, "094_add_x.py")
    header = {
        **DEFAULT_HEADER,
        "Destructive": "yes - колонка добавлена ошибочно",
        "Restore": "повторная ревизия 094",
        "Test": "none - покрыто тестом ревизии 094",
    }
    drop = {
        "upgrade": 'op.drop_column("products", "x")',
        "downgrade": 'op.add_column("products", sa.Column("x", sa.Integer()))',
        "down": '"094_add_x"',
    }
    write_migration(versions, "095_drop_x.py", header=header, **drop)

    result = run_checker(versions, tests, baseline)
    assert result.returncode == 1
    assert "Rework" in result.stderr

    write_migration(
        versions,
        "095_drop_x.py",
        header={**header, "Rework": "#123 - разворот ошибочного решения"},
        **drop,
    )
    result = run_checker(versions, tests, baseline)
    assert result.returncode == 0, result.stderr


def test_branch_is_red(tmp_path: Path):
    versions, tests, baseline = make_env(tmp_path)
    write_migration(versions, "093_root.py")
    write_migration(
        versions,
        "094_add_x.py",
        down='"093_root"',
        upgrade='op.add_column("products", sa.Column("x", sa.Integer()))',
        downgrade='op.drop_column("products", "x")',
    )
    write_migration(
        versions,
        "095_add_y.py",
        down='"093_root"',
        upgrade='op.add_column("products", sa.Column("y", sa.Integer()))',
        downgrade='op.drop_column("products", "y")',
    )

    result = run_checker(versions, tests, baseline)

    assert result.returncode == 1
    assert "ветвление" in result.stderr
    assert "несколько head" in result.stderr


def test_legacy_baseline_skips_but_edit_is_red(tmp_path: Path):
    versions, tests, baseline = make_env(tmp_path)
    header = {key: value for key, value in DEFAULT_HEADER.items()
              if key != "Эпик"}
    path = write_migration(
        versions,
        "094_legacy.py",
        header=header,
        downgrade="pass",
    )
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    payload = {
        "reviewed": "2026-12-10",
        "frozen": {"094_legacy.py": {"sha256": digest, "reason": "legacy"}},
    }
    baseline.write_text(json.dumps(payload), encoding="utf-8")

    result = run_checker(versions, tests, baseline)
    assert result.returncode == 0, result.stderr

    path.write_text(path.read_text(encoding="utf-8") + "\n# edit\n",
                    encoding="utf-8")
    result = run_checker(versions, tests, baseline)
    assert result.returncode == 1
    assert "замороженная ревизия изменена" in result.stderr


def test_filename_and_revision_mismatch_is_red(tmp_path: Path):
    versions, tests, baseline = make_env(tmp_path)
    write_migration(versions, "094_add_x.py", revision="094_other")

    result = run_checker(versions, tests, baseline)

    assert result.returncode == 1
    assert "не совпадает с именем файла" in result.stderr
