"""Точки восстановления живут вне репозитория и вне `data/` (ADR-0026 §5).

Инцидент 2026-12-10: `git worktree remove --force` через junction снёс `data`
целиком вместе с `data/backups/snapshots`. Поэтому `db:snapshot` пишет в
`KTM_BACKUP_ROOT`, а не в `data/backups`. Тест чистый: БД и docker не нужны.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

BACKEND_DIR = Path(__file__).resolve().parents[1]
SNAPSHOT_SCRIPT = BACKEND_DIR / "scripts" / "db_snapshot.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("db_snapshot_under_test", SNAPSHOT_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_root_is_outside_repo() -> None:
    module = _load_script()
    root = module.resolve_backup_root({})

    assert root == module.DEFAULT_BACKUP_ROOT
    assert Path(module.ROOT) not in root.parents
    assert root / "snapshots" == module.snapshot_dir({})


def test_env_override_moves_snapshot_dir(tmp_path: Path) -> None:
    module = _load_script()
    env = {"KTM_BACKUP_ROOT": str(tmp_path)}

    assert module.resolve_backup_root(env) == tmp_path
    assert module.snapshot_dir(env) == tmp_path / "snapshots"


def test_relative_override_anchors_at_repo_root() -> None:
    module = _load_script()

    assert module.resolve_backup_root({"KTM_BACKUP_ROOT": "backups"}) == (
        module.ROOT / "backups"
    ).resolve()


class _Completed:
    stdout = b"-- dump\n"
    stderr = b""
    returncode = 0


def test_dump_writes_snapshot_into_external_root(tmp_path: Path, monkeypatch) -> None:
    module = _load_script()
    monkeypatch.setenv("KTM_BACKUP_ROOT", str(tmp_path))
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: _Completed())

    target = module.dump("demo")

    assert target.parent == tmp_path / "snapshots"
    assert target.read_bytes() == b"-- dump\n"
    assert (target.parent / f"{target.stem}.meta.txt").exists()


def test_restore_reads_snapshot_from_external_root(tmp_path: Path, monkeypatch) -> None:
    module = _load_script()
    monkeypatch.setenv("KTM_BACKUP_ROOT", str(tmp_path))
    monkeypatch.delenv("ENV", raising=False)
    directory = tmp_path / "snapshots"
    directory.mkdir()
    source = directory / "demo-20260101-000000.sql"
    source.write_text("-- dump\n", encoding="utf-8")

    seen: dict[str, object] = {}

    def fake_run(*args, **kwargs):
        seen["stdin"] = kwargs.get("stdin")
        return _Completed()

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module, "_psql_scalar_rows", lambda *args, **kwargs: set())

    module.restore(source.stem)

    assert Path(seen["stdin"].name) == source
