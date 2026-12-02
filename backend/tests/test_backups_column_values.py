"""Справочник значений колонки списка резервных копий (#540).

Бэкапы — файлы на диске, а не строки БД, поэтому домен значений считается по
тому же списку, из которого строятся строки (``_collect_backup_items``), но
без пагинации. Фильтры списка учитываются, фильтр самой колонки снимается.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.api import backups as backups_api


def _write_backup(
    path: Path,
    *,
    mtime: datetime,
    backup_type: str = "manual",
    comment: str = "",
    size: int = 10,
) -> None:
    path.write_bytes(b"x" * size)
    timestamp = mtime.timestamp()
    os.utime(path, (timestamp, timestamp))
    meta = {
        "source_db": "ktm2000_test",
        "backup_type": backup_type,
        "comment": comment,
        "format": "archive-v2",
    }
    path.with_suffix(path.suffix + ".json").write_text(
        json.dumps(meta), encoding="utf-8"
    )


@pytest.fixture
def backups_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(backups_api, "BACKUPS_DIR", tmp_path)
    return tmp_path


async def _column_values(client, **params) -> dict:
    response = await client.get("/api/backups/column-values", params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_column_values_total_counts_before_limit(client, backups_dir: Path) -> None:
    """78 файлов при limit=50: total — весь домен, список — срез."""
    now = datetime.now(UTC)
    for index in range(78):
        _write_backup(
            backups_dir / f"backup_ktm2000_test_2026-01-01_10-00-{index:02d}.zip",
            mtime=now - timedelta(minutes=index),
        )

    page = (await client.get("/api/backups", params={"limit": 2})).json()
    assert page["total"] == 78
    assert len(page["items"]) == 2

    body = await _column_values(client, column="filename", limit=50)

    assert body["total"] == 78
    assert body["truncated"] is True
    assert len(body["values"]) == 50
    assert body["values"] == sorted(body["values"])


@pytest.mark.asyncio
async def test_column_values_ignore_own_filter_but_keep_neighbour(
    client, backups_dir: Path
) -> None:
    """Фильтр самой колонки отбрасывается, соседний (тип) — действует."""
    now = datetime.now(UTC)
    _write_backup(
        backups_dir / "backup_ktm2000_test_2026-01-01_10-00-00.zip",
        mtime=now,
        backup_type="manual",
    )
    _write_backup(
        backups_dir / "backup_ktm2000_test_2026-01-02_10-00-00.zip",
        mtime=now - timedelta(hours=1),
        backup_type="daily",
    )

    own = await _column_values(
        client, column="filename", filename="backup_ktm2000_test_2026-01-01"
    )
    assert own["values"] == [
        "backup_ktm2000_test_2026-01-01_10-00-00.zip",
        "backup_ktm2000_test_2026-01-02_10-00-00.zip",
    ]
    assert own["total"] == 2

    neighbour = await _column_values(client, column="filename", backup_type="daily")
    assert neighbour["values"] == ["backup_ktm2000_test_2026-01-02_10-00-00.zip"]
    assert neighbour["total"] == 1


@pytest.mark.asyncio
async def test_column_values_size_sorted_numerically(client, backups_dir: Path) -> None:
    """«Размер» печатается числом (`String(size)`) и сортируется как число."""
    now = datetime.now(UTC)
    _write_backup(
        backups_dir / "backup_ktm2000_test_2026-01-01_10-00-00.zip",
        mtime=now,
        size=2,
    )
    _write_backup(
        backups_dir / "backup_ktm2000_test_2026-01-02_10-00-00.zip",
        mtime=now - timedelta(hours=1),
        size=10,
    )

    body = await _column_values(client, column="size")

    assert body["values"] == ["2", "10"]


@pytest.mark.asyncio
async def test_column_values_match_list_cell_values(client, backups_dir: Path) -> None:
    """Инвариант: значение в списке = то, что печатает `ColumnSpec.cellValue`."""
    now = datetime.now(UTC)
    _write_backup(
        backups_dir / "backup_ktm2000_test_2026-01-01_10-00-00.zip",
        mtime=now,
        backup_type="manual",
        comment="",
        size=1,
    )
    _write_backup(
        backups_dir / "backup_ktm2000_test_2026-01-02_10-00-00.zip",
        mtime=now - timedelta(hours=1),
        backup_type="daily",
        comment="Плановая копия",
        size=20,
    )

    items = (await client.get("/api/backups", params={"limit": 500})).json()["items"]

    def cell_values(item: dict) -> dict[str, str]:
        return {
            "filename": item["filename"],
            "db_name": item["db_name"],
            "backup_type": item["backup_type"] or "manual",
            "size": str(item["size"]),
            "created_at": item["created_at"],
            "comment": item["comment"] or "—",
        }

    for column in (
        "filename",
        "db_name",
        "backup_type",
        "size",
        "created_at",
        "comment",
    ):
        body = await _column_values(client, column=column)
        assert set(body["values"]) == {cell_values(item)[column] for item in items}, column


@pytest.mark.asyncio
async def test_column_values_reject_unknown_column(client, backups_dir: Path) -> None:
    """Неизвестная колонка — 400, а не пустой список."""
    response = await client.get(
        "/api/backups/column-values", params={"column": "nope"}
    )
    assert response.status_code == 400, response.text


@pytest.mark.asyncio
async def test_column_values_limit_contract(client, backups_dir: Path) -> None:
    """Лимит — 1..1000: вне границ 422, а не молчаливая нарезка."""
    too_big = await client.get(
        "/api/backups/column-values",
        params={"column": "filename", "limit": 1001},
    )
    assert too_big.status_code == 422, too_big.text

    zero = await client.get(
        "/api/backups/column-values", params={"column": "filename", "limit": 0}
    )
    assert zero.status_code == 422, zero.text
