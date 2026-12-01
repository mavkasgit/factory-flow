"""Реестр внешних наименований 1С (#523, спека external-names-1c §3–4).

``product_source_names`` хранит соответствие «как позицию называет источник →
артикул»: сырой текст, нормализованный ключ (``name_norm``, UNIQUE), источник
и автора. ``Product.aliases`` остаются эквивалентностью пула (ADR-0073) и эту
роль больше не несут.

Данные: не-SKU записи ``Product.aliases`` переносятся в реестр. Признак
внешнего наименования — нормализованного артикула с таким текстом нет в
``products.sku``. Такие строки получают ``source='migrated_alias'`` и из
``aliases`` удаляются; SKU-эквиваленты остаются на месте.

Одно написание = один артикул: если одинаковый ``name_norm`` встречается у
двух карточек одного пула эквивалентности (алиасы ссылаются друг на друга,
как ``325`` ↔ ``ЮП-2910``), запись достаётся первому по ``id``, а из
``aliases`` снимается у обоих — второй владелец потерял бы уникальность
ключа. Если карточки не в одном пуле, миграция падает с внятным сообщением:
выбор артикула — решение о данных, а не догадка миграции.

Нормализация здесь — **замороженная копия** правил спеки §4: миграция не
импортирует ``app``-код, иначе её поведение менялось бы вместе с сервисом.

Повторный прогон безопасен (конвенция 052: ``stamp`` назад + ``upgrade
head``): таблица и индекс создаются с ``IF NOT EXISTS``, вставка — по
``name_norm`` с ``ON CONFLICT DO NOTHING``. ``downgrade`` возвращает
перенесённые строки в ``aliases`` владельца записи и убирает таблицу; журнала
«кто ещё так назывался» реестр не хранит, поэтому дубль у второго артикула
не разворачивается.
"""
from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "091_product_source_names"
down_revision: str | None = "090_osv_profile_articles"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Замороженная копия ``normalize_source_name`` (спека §4). Не импортировать
#: ``app.services.source_names``: миграция — снимок правила на свою дату.
_NBSP = "\u00a0"
_SPACES_RE = re.compile(r"\s+")
_SECTION_SEPARATOR_RE = re.compile(r"(?<=\d)[хx×](?=\d)")
_DECIMAL_COMMA_RE = re.compile(r"(?<=\d),(?=\d)")
_MM_SPACE_RE = re.compile(r"(?<=\d) мм")

_SELECT_PRODUCTS = sa.text("SELECT id, sku, aliases FROM products ORDER BY id")
_SELECT_OWNERS = sa.text(
    "SELECT product_id, name_norm FROM product_source_names"
)
_INSERT_SOURCE_NAME = sa.text(
    """
    INSERT INTO product_source_names (product_id, name_raw, name_norm, source)
    VALUES (:product_id, :name_raw, :name_norm, 'migrated_alias')
    ON CONFLICT (name_norm) DO NOTHING
    """
)
_SELECT_ALIASES = sa.text("SELECT aliases FROM products WHERE id = :product_id")
_UPDATE_ALIASES = sa.text(
    "UPDATE products SET aliases = :aliases WHERE id = :product_id"
).bindparams(sa.bindparam("aliases", type_=sa.ARRAY(sa.String())))


def _normalize(raw: str) -> str:
    text = raw.strip().lower().replace("ё", "е")
    text = text.replace(_NBSP, " ")
    text = _SPACES_RE.sub(" ", text)
    text = _SECTION_SEPARATOR_RE.sub("*", text)
    text = _DECIMAL_COMMA_RE.sub(".", text)
    text = _MM_SPACE_RE.sub("мм", text)
    return text.strip()


def _same_equivalence_pool(
    left: int,
    right: int,
    *,
    norm_sku_by_id: dict[int, str],
    norm_aliases_by_id: dict[int, set[str]],
) -> bool:
    """Артикулы — звенья одного пула эквивалентности (ADR-0073)?"""
    return (
        norm_sku_by_id[left] in norm_aliases_by_id[right]
        or norm_sku_by_id[right] in norm_aliases_by_id[left]
    )


def _migrate_aliases_to_registry() -> None:
    bind = op.get_bind()
    products = bind.execute(_SELECT_PRODUCTS).mappings().all()

    norm_sku_by_id = {row["id"]: _normalize(row["sku"]) for row in products}
    sku_norms = set(norm_sku_by_id.values())
    aliases_by_id = {
        row["id"]: [str(alias) for alias in (row["aliases"] or [])]
        for row in products
    }
    norm_aliases_by_id = {
        product_id: {
            normalized for alias in aliases if (normalized := _normalize(alias))
        }
        for product_id, aliases in aliases_by_id.items()
    }
    owners: dict[str, int] = {
        name_norm: product_id
        for product_id, name_norm in bind.execute(_SELECT_OWNERS).all()
    }

    for row in products:
        product_id = row["id"]
        aliases = aliases_by_id[product_id]
        kept: list[str] = []
        for alias in aliases:
            normalized = _normalize(alias)
            # Пустой алиас и SKU-эквивалент — не внешнее наименование.
            if not normalized or normalized in sku_norms:
                kept.append(alias)
                continue

            owner = owners.get(normalized)
            if owner is None:
                bind.execute(
                    _INSERT_SOURCE_NAME,
                    {
                        "product_id": product_id,
                        "name_raw": alias,
                        "name_norm": normalized,
                    },
                )
                owners[normalized] = product_id
            elif owner != product_id and not _same_equivalence_pool(
                owner,
                product_id,
                norm_sku_by_id=norm_sku_by_id,
                norm_aliases_by_id=norm_aliases_by_id,
            ):
                raise RuntimeError(
                    "Внешнее наименование "
                    f"{alias!r} уже привязано к артикулу {owner}, а артикул "
                    f"{product_id} им же назван в aliases; карточки не в одном "
                    "пуле эквивалентности — выберите владельца вручную"
                )

        if kept != aliases:
            bind.execute(
                _UPDATE_ALIASES,
                {"aliases": kept, "product_id": product_id},
            )


def _restore_aliases_from_registry() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT product_id, name_raw FROM product_source_names "
            "WHERE source = 'migrated_alias' ORDER BY id"
        )
    ).all()

    for product_id, name_raw in rows:
        aliases = bind.execute(
            _SELECT_ALIASES, {"product_id": product_id}
        ).scalar()
        if aliases is None:
            continue
        restored = list(aliases)
        if name_raw in restored:
            continue
        restored.append(name_raw)
        bind.execute(
            _UPDATE_ALIASES,
            {"aliases": restored, "product_id": product_id},
        )


def upgrade() -> None:
    # --- SCHEMA ---
    op.create_table(
        "product_source_names",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("product_id", sa.BigInteger(), nullable=False),
        sa.Column("name_raw", sa.Text(), nullable=False),
        sa.Column("name_norm", sa.String(length=500), nullable=False),
        sa.Column(
            "source",
            sa.String(length=32),
            server_default=sa.text("'manual'"),
            nullable=False,
        ),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_product_source_names_created_by_users"),
        ),
        sa.ForeignKeyConstraint(
            ["product_id"],
            ["products.id"],
            name=op.f("fk_product_source_names_product_id_products"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_product_source_names")),
        sa.UniqueConstraint(
            "name_norm", name="uq_product_source_names_name_norm"
        ),
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_product_source_names_product_id"),
        "product_source_names",
        ["product_id"],
        unique=False,
        if_not_exists=True,
    )

    # --- DATA ---
    _migrate_aliases_to_registry()

    # --- TRIGGERS ---


def downgrade() -> None:
    # --- DATA ---
    _restore_aliases_from_registry()

    # --- SCHEMA ---
    op.drop_index(
        op.f("ix_product_source_names_product_id"),
        table_name="product_source_names",
        if_exists=True,
    )
    op.drop_table("product_source_names", if_exists=True)
