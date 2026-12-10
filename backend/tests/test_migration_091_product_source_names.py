"""Миграция 091: реестр внешних наименований и перенос не-SKU ``aliases``.

Проверяется граница самой миграции на одноразовой базе ``ktm_mig_*``:

* таблица ``product_source_names`` создана с колонками спеки §3 и
  уникальным ``name_norm``;
* в реестр попадают только алиасы, у которых нет артикула с таким же
  нормализованным SKU; эквивалентные SKU остаются в ``aliases``;
* одна и та же нормализованная строка не заводит две записи: владельцем
  становится первый по ``id`` артикул (детерминированно), из ``aliases``
  снимается у обоих;
* повторный проход идемпотентен (``stamp`` назад + ``upgrade head``);
* ``downgrade`` убирает таблицу и возвращает перенесённые строки в
  ``aliases`` владельца записи.
"""
from __future__ import annotations

from pathlib import Path

import asyncpg
import pytest

from tests.helpers.mig_db import (
    alembic_env,
    create_migration_db,
    drop_migration_db,
    migration_db_reachable,
    run_alembic,
)

#: Версия непосредственно перед проверяемой миграцией.
REVISION_BEFORE = "090_osv_profile_articles"

SEED_ROWS: list[tuple[str, list[str]]] = [    # 31 — не SKU; 80 — другой артикул, остаётся эквивалентом.
    ("031", ["31", "80"]),
    ("80", ["031"]),
    # Синтетический артикул, а не реальный `Ш-15,6_8,8`: тот переименовывает
    # data-миграция 093, а этот тест проверяет 091 и не должен зависеть от
    # поздних миграций. Форма та же: алиас отличается от SKU `_`/`*`.
    ("Ш-15,6_9,9", ["Ш-15,6*9,9"]),
    # Одно написание на два артикула одного пула: 325 ↔ ЮП-2910.
    ("325", ["ЮП-2910", "Стык Т-образный 23мм"]),
    ("ЮП-2910", ["325", "Стык Т-образный 23мм", "ЮП-3473"]),
    ("ЮП-3473", []),
    # ЮП-2464-1 — не SKU каталога (исполнение), ПП50 — SKU.
    ("ЮП-2464", ["ЮП-2464-1", "ПП50"]),
    ("ПП50", ["ЮП-2464"]),
    ("ЮП-2974", ["481"]),
    ("481", ["ЮП-2974"]),
]

EXPECTED_ALIASES: dict[str, set[str]] = {
    "031": {"80"},
    "80": {"031"},
    "Ш-15,6_9,9": set(),
    "325": {"ЮП-2910"},
    "ЮП-2910": {"325", "ЮП-3473"},
    "ЮП-3473": set(),
    "ЮП-2464": {"ПП50"},
    "ПП50": {"ЮП-2464"},
    "ЮП-2974": {"481"},
    "481": {"ЮП-2974"},
}

#: name_norm → (SKU владельца, name_raw).
EXPECTED_REGISTRY: dict[str, tuple[str, str]] = {
    "31": ("031", "31"),
    "ш-15.6*9.9": ("Ш-15,6_9,9", "Ш-15,6*9,9"),
    "стык т-образный 23мм": ("325", "Стык Т-образный 23мм"),
    "юп-2464-1": ("ЮП-2464", "ЮП-2464-1"),
}

#: ``upgrade head`` тянет миграции после 090, а 090 заводит свою карточку
#: (``1212``). Состояние проверяем только по строкам этого теста.
SEED_SKUS = [sku for sku, _ in SEED_ROWS]


pytestmark = pytest.mark.skipif(
    not migration_db_reachable(),
    reason="PostgreSQL server not reachable for migration test",
)


def _asyncpg_dsn(target_url: str) -> str:
    return target_url.replace("postgresql+asyncpg://", "postgresql://")


async def _seed(conn: asyncpg.Connection, rows: list[tuple[str, list[str]]]) -> None:
    for sku, aliases in rows:
        await conn.execute(
            """
            INSERT INTO products (sku, name, type, aliases)
            VALUES ($1, $2, 'finished_good', $3::varchar[])
            """,
            sku,
            f"Миграция 091: {sku}",
            aliases,
        )


async def _aliases(conn: asyncpg.Connection) -> dict[str, set[str]]:
    rows = await conn.fetch(
        "SELECT sku, aliases FROM products WHERE sku = ANY($1::varchar[]) ORDER BY sku",
        SEED_SKUS,
    )
    return {row["sku"]: set(row["aliases"] or []) for row in rows}


async def _registry(conn: asyncpg.Connection) -> dict[str, tuple[str, str]]:
    rows = await conn.fetch(
        """
        SELECT s.name_norm, s.name_raw, p.sku
        FROM product_source_names AS s
        JOIN products AS p ON p.id = s.product_id
        ORDER BY s.name_norm
        """
    )
    return {row["name_norm"]: (row["sku"], row["name_raw"]) for row in rows}


@pytest.mark.asyncio
async def test_migration_091_moves_non_sku_aliases_to_registry(tmp_path: Path) -> None:
    db_name, target_url = await create_migration_db()
    env = alembic_env(target_url, tmp_path)
    conn: asyncpg.Connection | None = None
    try:
        run_alembic(("upgrade", REVISION_BEFORE), env)
        conn = await asyncpg.connect(_asyncpg_dsn(target_url))
        try:
            await _seed(conn, SEED_ROWS)
        finally:
            await conn.close()
            conn = None

        run_alembic(("upgrade", "head"), env)

        conn = await asyncpg.connect(_asyncpg_dsn(target_url))
        try:
            assert await _aliases(conn) == EXPECTED_ALIASES
            assert await _registry(conn) == EXPECTED_REGISTRY

            sources = await conn.fetch(
                "SELECT DISTINCT source FROM product_source_names"
            )
            assert {row["source"] for row in sources} == {"migrated_alias"}

            # Повторный проход поверх уже поднятой схемы ничего не дублирует.
            run_alembic(("stamp", REVISION_BEFORE), env)
            run_alembic(("upgrade", "head"), env)

            assert await _aliases(conn) == EXPECTED_ALIASES
            assert await _registry(conn) == EXPECTED_REGISTRY
        finally:
            await conn.close()
            conn = None

        run_alembic(("downgrade", REVISION_BEFORE), env)

        conn = await asyncpg.connect(_asyncpg_dsn(target_url))
        try:
            exists = await conn.fetchval(
                "SELECT to_regclass('public.product_source_names')"
            )
            assert exists is None
            restored = await _aliases(conn)
        finally:
            await conn.close()
            conn = None

        # Даунгрейд возвращает строки владельцу записи: у дубля «Стык…»
        # владелец один (первый по id), второй алиас не разворачивается —
        # журнала «кто ещё так назывался» реестр не хранит.
        assert restored["031"] == {"31", "80"}
        assert restored["Ш-15,6_9,9"] == {"Ш-15,6*9,9"}
        assert restored["325"] == {"ЮП-2910", "Стык Т-образный 23мм"}
        assert restored["ЮП-2910"] == {"325", "ЮП-3473"}
        assert restored["ЮП-2464"] == {"ПП50", "ЮП-2464-1"}
        assert restored["80"] == {"031"}
        assert restored["ПП50"] == {"ЮП-2464"}
        assert restored["481"] == {"ЮП-2974"}
        assert restored["ЮП-2974"] == {"481"}
        assert restored["ЮП-3473"] == set()
    finally:
        if conn is not None:
            await conn.close()
        await drop_migration_db(db_name)
