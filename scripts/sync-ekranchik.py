#!/usr/bin/env python
"""Синк каталога из прод-БД KTM: «Экранчик» (SQLite) и dev-стенд.

Прод — источник правды. Скрипт доводит до него два адресата:

* **«Экранчик»** (``ekranchik.db``, таблица ``profiles``) — весь каталог:
  ``description`` (наименование артикула из KTM), ``length`` (совпала с любой
  нормальной или сырьевой длиной KTM ±1 мм; иначе — основная длина KTM) и
  ``quantity_per_hanger`` (норма этой длины по ``hanger_mode``: manual →
  ``manual``, auto → ``auto``). Артикула нет в Экранчике — профиль
  **создаётся**: имя — код артикула KTM, наименование — ``products.name``,
  длина — основная, норма — по режиму подвеса. Каталог «Экранчика» — витрина:
  активность KTM не фильтр, профиль создаётся для любого артикула.
* **Цвета «Экранчика»** (``colors``, миграция 003) — операции участка
  ``ANODIZING`` группы ``ANODIZING``: старые ``ANOD_01…08`` и новые коды
  ``C0…C54``. Строка сопоставляется по ``operation_code``, затем по коду
  веера и нормализованному названию; поля ``name``/``hex``/``code``
  перекрываются, только когда метка KTM строго новее. Аббревиатура новой
  строки — код, иначе первые три буквы названия; при обновлении её не
  трогаем: это локальная подпись. Строки без пары в KTM не удаляются и не
  помечаются.
* **Безразмерный артикул** (``урны``) — продукт без длин: норма читается из
  ``attributes.quantity_per_hanger.default``, профиль создаётся с
  ``length = NULL`` и этой нормой.
* **Фото «Экранчика»** лежат в ``static/images``. Прод — источник правды,
  поэтому фото не только заполняются в пустых полях, но и **обновляются**:
  файл профиля перезаписывается, когда его нет на месте или его размер
  отличается от размера исходника KTM. Сравнение по размеру намеренно
  простое: локально пережатая картинка почти всегда отличается от исходника
  и получает свежую копию при ближайшем ``--apply``. Перед записью снимается
  резервная копия и БД, и перезаписываемых картинок.
* **Удаление профилей** по умолчанию не делается: карточка, которой нет в
  KTM, печатается как расхождение ``product``. Явный ``--prune-orphans``
  вместе с ``--apply`` удаляет такие профили и их файлы фото (после бэкапа).
  Примечания («Аналог-…») и имена существующих профилей не трогаются.

* **dev-стенд** — БД целиком и storage (``products`` + ``imports``). Dev по
  определению копия прода, поэтому переносится всё, а не только каталог:
  «изменилось в проде — поменяли и в dev». Перед восстановлением БД скрипт
  снимает снапшот (``<KTM_BACKUP_ROOT>/snapshots/pre-sync-<дата>.sql``), который
  возвращается штатным ``npm run db:snapshot -- restore <имя>``.

Режимы:
    python scripts/sync-ekranchik.py --check   # только проверка (по умолчанию)
    python scripts/sync-ekranchik.py --apply   # обновить оба адресата

Область (``--scope``): ``all`` (по умолчанию), ``ekranchik`` — только SQLite
Экранчика, ``dev`` — только dev-стенд. ``--check`` с той же областью сообщает
расхождения, ``--apply`` их устраняет.

Флаги: ``--db PATH`` (SQLite Экранчика), ``--json``, ``--if-enabled``
(проверка только при ``KTM_EKRANCHIK_SYNCGATE=1|true|yes|on``),
``--prune-orphans`` (удалять профили, которых нет в KTM; только с ``--apply``).

Окружение:
    ``EKRANCHIK_DB``       — путь к SQLite Экранчика;
    ``KTM_PG_CONTAINER``   — прод-контейнер (default ``ktm2000-postgres-prod``);
    ``KTM_PG_USER``, ``KTM_PG_DB`` — учётка и база прода;
    ``KTM_PROD_STORAGE``   — каталог storage прода (default ``data/storage-prod``).

Dev читается из ``.env.dev``: ``POSTGRES_CONTAINER_NAME``, ``POSTGRES_USER``,
``POSTGRES_DB`` и ``STORAGE_ROOT`` (путь относительно ``backend/``). Защита: при
``ENV=prod`` и при совпадении dev- и прод-контейнера dev-часть отказывает до
любой записи.

Коды выхода: 0 — ок, 1 — есть расхождения (в ``--check``) или ошибка
применения, 2 — неверные аргументы/окружение.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# Точки восстановления (`<KTM_BACKUP_ROOT>/snapshots`) — тот же модуль, что у
# `db:snapshot`: правило «где лежат слепки» не живёт во второй копии.
from backup_root import BACKUP_ROOT_ENV, snapshot_dir

try:  # Pillow нужен для PNG/WebP: проверка размера и перекодирование в JPEG.
    from PIL import Image
except ImportError:  # pragma: no cover - окружение без Pillow
    Image = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
DEV_ENV_FILE = ROOT / ".env.dev"
DEFAULT_EKR_DB = ROOT.parent / "ekranchik-modern" / "static" / "ekranchik.db"
DEFAULT_PROD_STORAGE = ROOT / "data" / "storage-prod"
PROD_ENVS = {"prod", "production"}

#: Что переносится из storage прода в dev. ``backups`` не трогаем: у dev своя
#: ротация, и дампы прод-БД в ней только путают сроки хранения.
STORAGE_SCOPES = ("products", "imports")

HOMO = str.maketrans({
    "A": "А", "B": "В", "C": "С", "E": "Е", "H": "Н", "K": "К",
    "M": "М", "O": "О", "P": "Р", "T": "Т", "X": "Х", "Y": "У",
})

KTM_SQL = """
select p.sku,
       p.name,
       coalesce(p.attributes->>'hanger_mode', 'auto'),
       coalesce(p.attributes->'quantity_per_hanger', '{}'::jsonb)::text,
       coalesce(to_jsonb(p.aliases)::text, '[]'),
       coalesce((select string_agg(pl.length_mm::text || '/' || pl.is_primary::text
                                   || '/' || coalesce(pl.raw_length_mm::text, '-'), ','
                                   order by pl.length_mm)
                 from product_lengths pl where pl.product_id = p.id), ''),
       p.is_active,
       coalesce(p.photo_thumb, ''),
       coalesce(p.photo_full, '')
from products p
order by p.sku;
"""

#: Цвета анодирования: операции участка ``ANODIZING`` группы ``ANODIZING``.
#: ``PACK_STRETCH``/``PACK_SPUNBOND`` лежат в том же участке, но в группе
#: ``PACK``, — в справочник цветов они не попадают. Метка ``updated_at``
#: приходит из T-378 и решает, чья правка новее.
COLORS_SQL = """
select so.operation_code,
       so.operation_name,
       coalesce(so.icon_color, ''),
       coalesce(to_char(so.updated_at at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US'), '')
from section_operations so
join sections s on s.id = so.section_id
where s.code = 'ANODIZING'
  and so.group_code = 'ANODIZING'
  and so.operation_type = 'production'
order by so.operation_code;
"""

#: Отпечаток артикула для сверки dev с продом. Всё, что оператор видит в
#: карточке и что влияет на расчёт: идентичность, габариты и режим подвеса
#: (в ``attributes``), алиасы, длины, фото, активность. Правится каталог —
#: отпечаток меняется, и ``--check`` это называет.
PRODUCTS_SQL = """
select p.sku,
       md5(concat_ws('|',
         coalesce(p.code, ''), p.name, p.type::text, p.unit,
         p.is_active::text, coalesce(p.notes, ''),
         coalesce(p.profile_type, ''), coalesce(p.alloy, ''), coalesce(p.color, ''),
         coalesce(p.anod_type, ''), coalesce(p.photo_thumb, ''), coalesce(p.photo_full, ''),
         coalesce(p.source, ''), p.is_catalog_item::text, p.dimension_state::text,
         coalesce(to_jsonb(p.aliases)::text, '[]'),
         p.attributes::text,
         coalesce((select string_agg(pl.length_mm::text || '/' || pl.is_primary::text
                                     || '/' || coalesce(pl.raw_length_mm::text, '-'), ','
                                     order by pl.length_mm)
                   from product_lengths pl where pl.product_id = p.id), '')))
from products p
order by p.sku;
"""

#: Пары сверяются по кодам, а не по id: в dev id мог разойтись (сиды, ручные
#: вставки), и тогда совпадение последовательностей ничего не значило бы.
PAIRS_SQL = """
select a.sku || '|' || b.sku,
       md5(coalesce(pp.quantity_per_hanger::text, '{}'))
from product_pairs pp
join products a on a.id = pp.product_a_id
join products b on b.id = pp.product_b_id
order by 1;
"""

PHOTO_PATHS_SQL = """
select photo_thumb from products where photo_thumb is not null
union all
select photo_full from products where photo_full is not null
order by 1;
"""

REVISION_SQL = "select version_num from alembic_version;"


class DevSyncError(RuntimeError):
    """Dev-часть невозможна: нет .env.dev, прод-контейнер или запись запрещена."""


class PhotoSyncError(RuntimeError):
    """Фото нельзя привести к JPEG-контракту ЭК (нет Pillow, битый файл)."""


class EkranchikSchemaError(RuntimeError):
    """Схема Экранчика не готова: нет ``profiles.description`` (002) или ``colors`` (003)."""


def require_description_column(conn: sqlite3.Connection) -> None:
    """Проверить, что в ``profiles`` есть ``description`` — до чтения и записи.

    Иначе SQLite ответит ``no such column`` из середины записи: к этому моменту
    бэкап уже снят, а картинки перезаписаны.
    """
    columns = {row[1] for row in conn.execute("pragma table_info(profiles)")}
    if "description" not in columns:
        raise EkranchikSchemaError(
            "в profiles Экранчика нет колонки description — сначала миграции "
            "Экранчика (alembic upgrade head, миграция 002_add_profile_description)"
        )


def require_colors_table(conn: sqlite3.Connection) -> None:
    """Проверить, что справочник цветов есть, — до бэкапа и записи.

    Цвета — миграция 003 Экранчика. Без таблицы запись упала бы уже после
    бэкапа, поэтому проверяем схему заранее и говорим, что делать.
    """
    exists = conn.execute(
        "select 1 from sqlite_master where type = 'table' and name = 'colors'"
    ).fetchone()
    if exists is None:
        raise EkranchikSchemaError(
            "в Экранчике нет таблицы colors — сначала миграции Экранчика "
            "(alembic upgrade head, миграция 003_colors)"
        )


@dataclass(frozen=True)
class PgTarget:
    """Куда ходить за данными: контейнер + учётка + база."""

    container: str
    user: str
    database: str


@dataclass(frozen=True)
class DevTarget:
    """Dev-стенд: его БД и его storage (свой корень, ADR-0026)."""

    pg: PgTarget
    storage_root: Path
    env_name: str


@dataclass(frozen=True)
class PhotoTargets:
    """Куда кладутся фото Экранчика: ``static/images`` рядом с его SQLite."""

    images_dir: Path
    prod_storage: Path
    image_prefix: str = "images"

    @classmethod
    def for_db(cls, db_path: Path, prod_storage: Path) -> PhotoTargets:
        return cls(images_dir=db_path.parent / "images", prod_storage=prod_storage)


#: Пары «поле профиля → суффикс файла в ``static/images``». Имя файла — имя
#: профиля: у 144 из 191 занятых фото Экранчика правило именно такое, ещё 9 —
#: ``ALS-…`` без дефиса (их не переименовываем — файлы уже на месте).
PHOTO_FIELDS = (("photo_thumb", "-thumb.jpg"), ("photo_full", ".jpg"))

PHOTO_MAX_SIDE = 1600
PHOTO_JPEG_QUALITY = 85
IMAGE_BACKUP_PREFIX = "images.bak-"
JPEG_SUFFIXES = {".jpg", ".jpeg"}



def canon(value: str | None) -> str:
    """Каноническая форма кода: регистр, пунктуация, латиница/кириллица."""
    text = (value or "").strip().upper().replace("Ё", "Е")
    text = re.sub(r"[^0-9A-ZА-Я]", "", text)
    text = text.translate(HOMO)
    if text.isdigit():
        text = str(int(text))
    return text


def fmt_num(value: float | None) -> str:
    """Число для вывода человеку: ``2700``, а не ``2700.0``; ``None`` — «—»."""
    if value is None:
        return "—"
    return str(int(value)) if float(value).is_integer() else str(value)


def parse_time(value: str | datetime | None) -> datetime | None:
    """``updated_at`` из psql или SQLite → aware UTC; неразборчивое — ``None``.

    В SQLite приложение пишет время без смещения, psql отдаёт ISO с ``T``;
    сравнение идёт по моменту, а не по строке (спека 0003).
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def format_time(value: str | datetime | None) -> str | None:
    """Время для записи в ``colors.updated_at`` — UTC без смещения, как в SQLite."""
    moment = parse_time(value)
    if moment is None:
        return None
    return moment.replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")


def normalize_photo_rel(value: str) -> str:
    """Путь профиля → путь относительно ``static`` (``images/x.jpg``)."""
    text = value.strip().replace("\\", "/").lstrip("/")
    text = text.removeprefix("static/")
    if text and "/" not in text:
        text = f"images/{text}"
    return text


def render_photo_jpeg(source: Path) -> bytes:
    """Перекодировать PNG/WebP в JPEG по правилам Экранчика."""
    if Image is None:
        raise PhotoSyncError(
            "для PNG/WebP нужен Pillow: python -m pip install -r backend/requirements-dev.txt"
        )
    with Image.open(source) as raw:
        image = raw.convert("RGB")
        width, height = image.size
        long_side = max(width, height)
        if long_side > PHOTO_MAX_SIDE:
            scale = PHOTO_MAX_SIDE / long_side
            image = image.resize(
                (max(1, round(width * scale)), max(1, round(height * scale))),
                Image.Resampling.LANCZOS,
            )
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=PHOTO_JPEG_QUALITY, optimize=True)
        return buffer.getvalue()


def photo_file_size(source: Path) -> int:
    """Размер файла, который синк положит в Экранчик для этого исходника."""
    if source.suffix.lower() in JPEG_SUFFIXES:
        return source.stat().st_size
    return len(render_photo_jpeg(source))


def write_photo(source: Path, target: Path) -> None:
    """Положить фото KTM в файл ЭК, сохранив JPEG-контракт ``*.jpg``.

    JPEG копируется байт-в-байт; PNG/WebP перекодируются в JPEG (качество 85,
    длинная сторона ≤ 1600) — у ЭК все имена оканчиваются на ``.jpg``, менять
    расширения в БД нельзя, это ломает переименование профиля в приложении.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.suffix.lower() in JPEG_SUFFIXES:
        shutil.copy2(source, target)
        return
    target.write_bytes(render_photo_jpeg(source))


def backup_images(files: list[Path], db_path: Path, stamp: str) -> Path | None:
    """Скопировать перезаписываемые/удаляемые файлы фото перед изменением."""
    existing = [path for path in files if path.is_file()]
    if not existing:
        return None
    backup_dir = db_path.parent / f"{IMAGE_BACKUP_PREFIX}{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    for path in existing:
        shutil.copy2(path, backup_dir / path.name)
    return backup_dir



def read_ktm_catalog() -> list[dict]:
    container = os.environ.get("KTM_PG_CONTAINER", "ktm2000-postgres-prod")
    user = os.environ.get("KTM_PG_USER", "ktm2000_user")
    db = os.environ.get("KTM_PG_DB", "ktm2000_prod")
    proc = subprocess.run(
        ["docker", "exec", container, "psql", "-U", user, "-d", db,
         "-A", "-F", "\t", "--no-align", "-t", "-c", KTM_SQL],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip() or "psql failed")

    products = []
    for line in proc.stdout.decode("utf-8").splitlines():
        fields = line.split("\t")
        if len(fields) < 9:
            continue
        sku, name, mode, qjson, aliases, lengths, active, photo_thumb, photo_full = fields[:9]
        qph = json.loads(qjson) if qjson.strip() else {}
        lens = []
        for chunk in lengths.split(","):
            if not chunk.strip():
                continue
            length, primary, raw = chunk.split("/")
            item = {"length": float(length), "primary": primary == "true",
                    "raw": None if raw == "-" else float(raw)}
            item["eff_raw"] = item["raw"] if item["raw"] is not None else item["length"]
            lens.append(item)
        products.append({
            "sku": sku,
            "name": name,
            "mode": mode,
            "qph": qph,
            "aliases": json.loads(aliases or "[]"),
            "lengths": lens,
            "is_active": active == "t",
            "photo_thumb": photo_thumb,
            "photo_full": photo_full,
        })
    return products


def read_ktm_colors() -> list[dict]:
    """Операции анодирования KTM — источник справочника цветов Экранчика."""
    container = os.environ.get("KTM_PG_CONTAINER", "ktm2000-postgres-prod")
    user = os.environ.get("KTM_PG_USER", "ktm2000_user")
    db = os.environ.get("KTM_PG_DB", "ktm2000_prod")
    proc = subprocess.run(
        ["docker", "exec", container, "psql", "-U", user, "-d", db,
         "-A", "-F", "\t", "--no-align", "-t", "-c", COLORS_SQL],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip() or "psql failed")

    colors = []
    for line in proc.stdout.decode("utf-8").splitlines():
        fields = line.split("\t")
        if len(fields) < 4:
            continue
        operation_code, name, icon_color, updated_at = fields[:4]
        if not operation_code.strip():
            continue
        colors.append({
            "operation_code": operation_code.strip(),
            "name": name.strip(),
            "hex": icon_color.strip() or None,
            "updated_at": updated_at.strip() or None,
        })
    return colors


def _norm_from(qph_entry: dict, mode: str) -> int | None:
    """Норма из записи ``quantity_per_hanger``: режим подвеса, затем фолбэк."""
    value = qph_entry.get("manual") if mode == "manual" else qph_entry.get("auto")
    if value is None:
        value = qph_entry.get("auto" if mode == "manual" else "manual")
    return int(value) if value is not None else None


def effective_n(product: dict, length: float) -> int | None:
    key = str(int(length)) if float(length).is_integer() else str(length)
    return _norm_from(product["qph"].get(key) or {}, product["mode"])


def default_n(product: dict) -> int | None:
    """Норма безразмерного продукта (``урны``): ключ ``default``, не длина."""
    return _norm_from(product["qph"].get("default") or {}, product["mode"])


def main_length(product: dict) -> dict | None:
    lengths = product["lengths"]
    if not lengths:
        return None
    primary = [item for item in lengths if item["primary"]]
    if len(primary) == 1:
        return primary[0]
    if len(lengths) == 1:
        return lengths[0]
    return min(lengths, key=lambda item: item["length"])


def match_length(product: dict, current: float | None) -> tuple[dict | None, str | None]:
    """Длина KTM, соответствующая длине Экранчика (нормальная или сырьевая)."""
    if current is None:
        return None, None
    for item in product["lengths"]:
        if abs(item["length"] - current) <= 1:
            return item, "normal"
    for item in product["lengths"]:
        if abs(item["eff_raw"] - current) <= 1:
            return item, "raw"
    return None, None


def build_index(products: list[dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    by_sku = {canon(product["sku"]): product for product in products}
    by_alias: dict[str, dict] = {}
    for product in products:
        for alias in product["aliases"]:
            by_alias.setdefault(canon(alias), product)
    return by_sku, by_alias


def read_ekr(db_path: Path) -> tuple[sqlite3.Connection, list[dict]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15)
    try:
        require_description_column(conn)
        rows = conn.execute(
            "select id, name, quantity_per_hanger, length, description, photo_thumb, photo_full "
            "from profiles order by name"
        ).fetchall()
    except Exception:
        conn.close()
        raise
    return conn, [
        {
            "id": row[0],
            "name": row[1],
            "n": row[2],
            "length": row[3],
            "description": row[4],
            "photo_thumb": row[5],
            "photo_full": row[6],
        }
        for row in rows
    ]


def read_ekr_colors(conn: sqlite3.Connection) -> list[dict]:
    """Локальный справочник цветов; нет таблицы — понятная ошибка до записи."""
    require_colors_table(conn)
    rows = conn.execute(
        "select id, code, name, hex, operation_code, source, updated_at "
        "from colors order by id"
    ).fetchall()
    return [
        {
            "id": row[0],
            "code": row[1],
            "name": row[2],
            "hex": row[3],
            "operation_code": row[4],
            "source": row[5],
            "updated_at": row[6],
        }
        for row in rows
    ]


def photo_plan(product: dict, name: str, targets: PhotoTargets) -> list[dict]:
    """Фото KTM, которые можно положить в ``images/`` под именем профиля."""
    plan = []
    for field, suffix in PHOTO_FIELDS:
        source = product.get(field) or ""
        if not source:
            continue
        source_path = targets.prod_storage / source
        if not source_path.is_file():
            continue
        plan.append({
            "field": field,
            "path": f"{targets.image_prefix}/{name}{suffix}",
            "source": str(source_path),
        })
    return plan


def ensure_image(item: dict, targets: PhotoTargets, *, overwrite: bool) -> bool:
    """Положить фото в ``images/``; True — файл на месте.

    ``overwrite`` — для обновления уже занятого поля: в этом режиме файл
    перезаписывается, иначе существующий не трогается (создание профиля).
    """
    target = targets.images_dir / Path(item["path"]).name
    if target.is_file() and not overwrite:
        return True
    write_photo(Path(item["source"]), target)
    return target.is_file()


def compute_drift(
    products: list[dict],
    profiles: list[dict],
    targets: PhotoTargets,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Расхождения с продом: правки существующих, фото и профили на создание."""
    by_sku, by_alias = build_index(products)
    matched_ids: set[str] = set()
    drift: list[dict] = []
    skipped: list[dict] = []

    for profile in profiles:
        key = canon(profile["name"])
        product = by_sku.get(key) or by_alias.get(key)
        if product is None:
            drift.append({"id": profile["id"], "name": profile["name"], "field": "product",
                          "old": None, "new": None, "reason": "нет в каталоге KTM"})
            continue
        matched_ids.add(canon(product["sku"]))

        # Наименование — поле KTM: в витрине оно только читается. Пустое или
        # устаревшее значение доводим до KTM; имя профиля (код) не трогаем.
        ktm_name = product["name"] or ""
        if ktm_name and profile["description"] != ktm_name:
            drift.append({"id": profile["id"], "name": profile["name"], "ktm_sku": product["sku"],
                          "field": "description", "old": profile["description"],
                          "new": ktm_name, "reason": "наименование KTM изменилось"})

        # Фото синкаются независимо от длин: профиль может быть без нормы, но
        # с фото. Пустое поле заполняем, занятое обновляем, когда файла нет на
        # месте или его размер отличается от исходника KTM.
        for item in photo_plan(product, profile["name"], targets):
            current = profile[item["field"]]
            if current and current.strip().lower().startswith(("http://", "https://")):
                skipped.append({
                    "name": profile["name"], "ktm_sku": product["sku"],
                    "reason": "фото задано внешним URL — не трогаем",
                })
                continue
            target = item["path"] if not current else normalize_photo_rel(current)
            local_path = targets.images_dir / Path(target).name
            expected_size = photo_file_size(Path(item["source"]))
            if not current:
                reason = "фото нет в Экранчике"
            elif not local_path.is_file():
                reason = "файла фото нет в Экранчике"
            elif local_path.stat().st_size != expected_size:
                reason = (
                    f"размер файла отличается: "
                    f"{local_path.stat().st_size} → {expected_size} байт"
                )
            else:
                continue
            drift.append({
                "id": profile["id"], "name": profile["name"], "ktm_sku": product["sku"],
                "field": "photo", "photo_field": item["field"],
                "old": current or None, "new": target, "path": target,
                "target": target, "source": item["source"],
                "source_size": expected_size,
                "reason": reason,
            })

        if not product["lengths"]:
            # Длины в KTM нет — норму привязывать не к чему, но у безразмерного
            # артикула (``урны``) она лежит под ключом ``default``. Есть ключ —
            # доводим норму профиля; нет — оставляем карточку как есть, как и
            # раньше: фото уже синкаются выше.
            target_n = default_n(product)
            if target_n is not None and int(profile["n"] or -1) != target_n:
                drift.append({"id": profile["id"], "name": profile["name"],
                              "ktm_sku": product["sku"],
                              "field": "quantity_per_hanger", "old": profile["n"],
                              "new": target_n, "reason": "норма без длины (default)"})
            continue

        item, _basis = match_length(product, profile["length"])
        if item is None:
            target = main_length(product)
            reason = (
                "длина не задана в Экранчике"
                if profile["length"] is None
                else "нет такой длины в KTM"
            )
            drift.append({"id": profile["id"], "name": profile["name"], "ktm_sku": product["sku"],
                          "field": "length", "old": profile["length"],
                          "new": target["length"], "reason": reason})
            item = target

        target_n = effective_n(product, item["length"])
        if target_n is not None and int(profile["n"] or -1) != target_n:
            drift.append({"id": profile["id"], "name": profile["name"], "ktm_sku": product["sku"],
                          "field": "quantity_per_hanger", "old": profile["n"],
                          "new": target_n, "reason": f"норма для длины {int(item['length'])}"})
        elif target_n is None and profile["n"] is not None:
            skipped.append({"name": profile["name"], "ktm_sku": product["sku"],
                            "reason": "у артикула KTM нет нормы"})

    # Защита от второго профиля с тем же кодом: имя в Экранчике уникально, а
    # сопоставление идёт по канону (регистр, дефисы, латиница/кириллица).
    taken = {canon(profile["name"]) for profile in profiles}
    creations: list[dict] = []
    for product in products:
        key = canon(product["sku"])
        if key in matched_ids:
            continue
        if key in taken:
            skipped.append({"name": product["sku"], "ktm_sku": product["sku"],
                            "reason": "код уже занят профилем Экранчика"})
            continue
        # Активность — поле KTM, а не фильтр витрины: каталог «Экранчика» не
        # знает понятия «неактивный», поэтому создаём профиль для любого
        # артикула (``is_active`` остаётся только в отпечатке dev-сверки).
        if not product["lengths"]:
            # Создаём профиль и без длины: в Экранчике length/n nullable, а
            # пустая карточка полезнее отсутствующей — оператор заполнит её
            # вручную. Норму безразмерного артикула берём из ``default``.
            # Фото, если есть, кладём рядом.
            creations.append({
                "name": product["sku"],
                "description": product["name"] or None,
                "length": None,
                "n": default_n(product),
                "photos": photo_plan(product, product["sku"], targets),
            })
            continue

        target = main_length(product)
        creations.append({
            "name": product["sku"],
            "description": product["name"] or None,
            "length": target["length"],
            "n": effective_n(product, target["length"]),
            "photos": photo_plan(product, product["sku"], targets),
        })
    creations.sort(key=lambda item: item["name"])
    return drift, skipped, creations


# ─── Цвета: справочник Экранчика по операциям анодирования ───────────────────

#: Старые операции анодирования: отображаемого кода у них нет (0022).
LEGACY_COLOR_PREFIX = "ANOD"


def is_legacy_color_code(operation_code: str) -> bool:
    """Старая операция ``ANOD_01…08`` — код цвета у неё пустой.

    ``canon`` переводит латиницу в кириллицу, поэтому префикс проверяем по
    исходной записи операции, а не по канону.
    """
    return operation_code.strip().upper().startswith(LEGACY_COLOR_PREFIX)


def color_code(operation_code: str) -> str | None:
    """Код цвета для операции: у ``ANOD_*`` пусто, у веера — сам код."""
    return None if is_legacy_color_code(operation_code) else operation_code


def color_abbreviation(code: str | None, name: str) -> str:
    """Подпись ячейки для новой строки: код, иначе первые 3 буквы названия.

    Аббревиатура — локальная подпись (0023 её правит); синк заполняет её
    только при создании строки и никогда не перезаписывает.
    """
    return code or name.strip()[:3].lower() or "—"


def match_local_color(
    color: dict,
    local_colors: list[dict],
    used: set[int],
) -> dict | None:
    """Локальная строка справочника для операции KTM.

    Засев 0022 держит старые названия (``серебро``, ``code IS NULL``) и коды
    веера (``C0`` «Серебро») разными строками, поэтому точный
    ``operation_code`` сильнее названия: старая операция ищет строку без кода,
    код веера — сначала свою строку с кодом, и только потом безымянную.
    """
    operation_code = color["operation_code"]
    for row in local_colors:
        if row["id"] not in used and row["operation_code"] == operation_code:
            return row

    name_key = canon(color["name"])
    if is_legacy_color_code(operation_code):
        for row in local_colors:
            if (row["id"] not in used and row["code"] is None
                    and canon(row["name"]) == name_key):
                return row
        return None

    code_key = canon(operation_code)
    for row in local_colors:
        if row["id"] not in used and row["code"] and canon(row["code"]) == code_key:
            return row
    for row in local_colors:
        if (row["id"] not in used and row["code"] is None
                and canon(row["name"]) == name_key):
            return row
    for row in local_colors:
        if row["id"] not in used and canon(row["name"]) == name_key:
            return row
    return None


def compute_color_drift(
    ktm_colors: list[dict],
    local_colors: list[dict],
) -> tuple[list[dict], list[dict]]:
    """Расхождения справочника цветов по правилу «новее — правильнее».

    ``ktm_colors`` — строки ``read_ktm_colors``, ``local_colors`` —
    ``read_ekr_colors``. В ``drift`` попадают и создания (``id`` пустой), и
    обновления: ``name``/``hex``/``code`` перекрываются, только когда метка
    KTM строго новее. Локальные строки без пары в KTM не удаляются и не
    помечаются.
    """
    # Старые операции разбираем первыми: за ними закреплены безымянные строки
    # «серебро», «черный», а коды веера уже имеют свои строки с кодом.
    ordered = sorted(
        ktm_colors,
        key=lambda color: (
            not is_legacy_color_code(color["operation_code"]),
            color["operation_code"],
        ),
    )
    used: set[int] = set()
    drift: list[dict] = []
    skipped: list[dict] = []

    for color in ordered:
        operation_code = color["operation_code"]
        local = match_local_color(color, local_colors, used)
        new_code = color_code(operation_code)
        if local is None:
            # Ключа нет — время KTM за отсутствием метки не выдумываем, но
            # созданной строке нужна метка: берём текущее UTC.
            updated_at = format_time(color["updated_at"]) or format_time(datetime.now(UTC))
            drift.append({
                "field": "color", "id": None, "name": operation_code,
                "operation_code": operation_code, "updated_at": updated_at,
                "old": None,
                "new": {"code": new_code, "name": color["name"],
                        "hex": color["hex"], "source": "ktm"},
                "reason": "цвета нет в Экранчике",
            })
            continue

        used.add(local["id"])
        # Пустой ``icon_color`` значит «цвет не задан», а не приказ стереть
        # локальный hex: справочные значения веера живут только в Экранчике.
        new_hex = color["hex"] or local["hex"]
        new_name = color["name"] or local["name"]
        already_synced = (
            new_code == local["code"]
            and new_name == local["name"]
            and new_hex == local["hex"]
            and local["operation_code"] == operation_code
            and local["source"] == "ktm"
        )
        if already_synced:
            # Повторный --check не должен называть пропуском каждую уже
            # сведённую строку: сравнивать нечего, метки совпали не случайно.
            continue

        ktm_time = parse_time(color["updated_at"])
        local_time = parse_time(local["updated_at"])
        if ktm_time is None:
            # Без метки KTM нельзя доказать, что правка новее: локальную не
            # перекрываем, а пропуск называем — иначе он выглядит как тишина.
            skipped.append({"name": local["name"], "operation_code": operation_code,
                            "reason": "у операции KTM нет updated_at"})
            continue
        if local_time is not None and ktm_time <= local_time:
            reason = (
                "локальная правка новее KTM"
                if ktm_time < local_time
                else "метки времени совпали — остаётся локальная строка"
            )
            skipped.append({"name": local["name"], "operation_code": operation_code,
                            "reason": reason})
            continue

        drift.append({
            "field": "color", "id": local["id"], "name": local["name"],
            "operation_code": operation_code,
            "updated_at": format_time(ktm_time),
            "old": {"code": local["code"], "name": local["name"],
                    "hex": local["hex"], "source": local["source"]},
            "new": {"code": new_code, "name": new_name,
                    "hex": new_hex, "source": "ktm"},
            "reason": "цвет KTM новее локального",
        })
    return drift, skipped


def apply_drift(
    db_path: Path,
    drift: list[dict],
    creations: list[dict],
    targets: PhotoTargets,
    prune_orphans: bool = False,
    dry_run: bool = False,
    color_updates: list[dict] | tuple = (),
) -> dict | None:
    """Записать расхождения в SQLite Экранчика (с бэкапом) и вернуть счётчики.

    ``color_updates`` — план ``compute_color_drift`` (создания и обновления):
    цвета пишутся в той же транзакции, что и профили, до них.
    """
    color_changes = list(color_updates)
    # Схему проверяем до бэкапа и картинок: иначе запись description упадёт
    # посреди применения, когда часть файлов уже перезаписана. Таблицу colors
    # требуем, только если цвета действительно будут писаться: старый Экранчик
    # без миграции 003 не должен терять синк артикулов.
    guard = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15)
    try:
        require_description_column(guard)
        if color_changes:
            require_colors_table(guard)
    finally:
        guard.close()

    columns = {
        "length": "length",
        "quantity_per_hanger": "quantity_per_hanger",
        "description": "description",
    }
    updates = [item for item in drift if item["field"] in columns]
    photos = [item for item in drift if item["field"] == "photo"]
    orphans = [item for item in drift if item["field"] == "product"] if prune_orphans else []
    creation_photos = [photo for item in creations for photo in item["photos"]]
    if dry_run or (not updates and not photos and not creations and not orphans
                   and not color_changes):
        return None

    # Конвертацию проверяем до любых записей: иначе PNG упадёт на середине
    # и часть картинок будет уже перезаписана.
    needs_conversion = [
        Path(photo["source"])
        for photo in photos + creation_photos
        if Path(photo["source"]).suffix.lower() not in JPEG_SUFFIXES
    ]
    if needs_conversion and Image is None:
        raise PhotoSyncError(
            "для PNG/WebP нужен Pillow: python -m pip install -r backend/requirements-dev.txt"
        )

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    backup = db_path.with_name(f"{db_path.name}.bak-{stamp}")
    src = sqlite3.connect(db_path, timeout=15)
    dst = sqlite3.connect(backup)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    created = 0
    pruned = 0
    colors_updated = 0
    colors_created = 0
    applied_photos: list[dict] = []
    images_backup: Path | None = None

    conn = sqlite3.connect(db_path, timeout=15)
    try:
        orphan_rows: dict[int, tuple[str | None, str | None]] = {}
        orphan_files: list[Path] = []
        if prune_orphans:
            for item in orphans:
                row = conn.execute(
                    "select photo_thumb, photo_full from profiles where id = ?",
                    (item["id"],),
                ).fetchone()
                if row is None:
                    continue
                orphan_rows[item["id"]] = (row[0], row[1])
                for rel in row:
                    if rel:
                        orphan_files.append(targets.images_dir / Path(normalize_photo_rel(rel)).name)

        # Фото, которые сейчас перезапишем/создадим, и файлы удаляемых профилей —
        # в резервную копию до записи: откат должен быть без потерь.
        images_backup = backup_images(
            [targets.images_dir / Path(item["target"]).name for item in photos]
            + [targets.images_dir / Path(photo["path"]).name for photo in creation_photos]
            + orphan_files,
            db_path,
            stamp,
        )

        # Файлы кладём до записи в БД: путь в профиле означает «файл на месте».
        applied_photos = [item for item in photos if ensure_image(item, targets, overwrite=True)]

        with conn:
            # Цвета — до профилей, в той же транзакции: упавшая запись
            # артикула не оставит справочник наполовину обновлённым.
            for item in color_changes:
                if item["id"] is None:
                    conn.execute(
                        "insert into colors "
                        "(code, name, abbreviation, hex, operation_code, source, "
                        "updated_at, created_at) "
                        "values (?, ?, ?, ?, ?, 'ktm', ?, ?)",
                        (
                            item["new"]["code"],
                            item["new"]["name"],
                            color_abbreviation(item["new"]["code"], item["new"]["name"]),
                            item["new"]["hex"],
                            item["operation_code"],
                            item["updated_at"],
                            now,
                        ),
                    )
                    colors_created += 1
                else:
                    # abbreviation — локальная подпись (0023): при LWW-обновлении
                    # её не трогаем, даже если название в KTM изменилось.
                    conn.execute(
                        "update colors set code = ?, name = ?, hex = ?, "
                        "operation_code = ?, source = 'ktm', updated_at = ? where id = ?",
                        (
                            item["new"]["code"],
                            item["new"]["name"],
                            item["new"]["hex"],
                            item["operation_code"],
                            item["updated_at"],
                            item["id"],
                        ),
                    )
                    colors_updated += 1
            for item in updates:
                conn.execute(
                    f"update profiles set {columns[item['field']]} = ?, updated_at = ? where id = ?",
                    (item["new"], now, item["id"]),
                )
            for item in applied_photos:
                conn.execute(
                    f"update profiles set {item['photo_field']} = ?, updated_at = ? where id = ?",
                    (item["new"], now, item["id"]),
                )
            for item in creations:
                paths = {
                    photo["field"]: photo["path"]
                    for photo in item["photos"]
                    if ensure_image(photo, targets, overwrite=False)
                }
                conn.execute(
                    "insert into profiles "
                    "(name, quantity_per_hanger, length, description, photo_thumb, photo_full) "
                    "values (?, ?, ?, ?, ?, ?)",
                    (
                        item["name"],
                        item["n"],
                        item["length"],
                        item["description"],
                        paths.get("photo_thumb"),
                        paths.get("photo_full"),
                    ),
                )
                created += 1
            if prune_orphans:
                for item in orphans:
                    if item["id"] in orphan_rows:
                        conn.execute("delete from profiles where id = ?", (item["id"],))
                        pruned += 1

        # Файлы удалённых профилей убираем только если на них больше никто
        # не ссылается: путь мог быть общим для двух карточек.
        if prune_orphans:
            for rels in orphan_rows.values():
                for rel in rels:
                    if not rel:
                        continue
                    normalized = normalize_photo_rel(rel)
                    still_used = conn.execute(
                        "select count(*) from profiles where photo_thumb = ? or photo_full = ?",
                        (normalized, normalized),
                    ).fetchone()[0]
                    path = targets.images_dir / Path(normalized).name
                    if still_used == 0 and path.is_file():
                        path.unlink()
    finally:
        conn.close()

    return {
        "backup": backup,
        "images_backup": images_backup,
        "updated": len(updates),
        "created": created,
        "photos": len(applied_photos),
        "pruned": pruned,
        "colors": {"updated": colors_updated, "created": colors_created},
    }


# ─── Dev-стенд: прод — источник правды ────────────────────────────────────────


def read_env_file(path: Path) -> dict[str, str]:
    """Плоский разбор env-файла: ``KEY=VALUE``; ``#`` и пустые строки — мимо."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        values[name.strip()] = value.strip()
    return values


def prod_target() -> PgTarget:
    return PgTarget(
        container=os.environ.get("KTM_PG_CONTAINER", "ktm2000-postgres-prod"),
        user=os.environ.get("KTM_PG_USER", "ktm2000_user"),
        database=os.environ.get("KTM_PG_DB", "ktm2000_prod"),
    )


def prod_storage_root() -> Path:
    return Path(os.environ.get("KTM_PROD_STORAGE", DEFAULT_PROD_STORAGE))


def dev_env_available() -> bool:
    """Есть ли dev-стенд, к которому можно ходить (``.env.dev`` с содержимым)."""
    return bool(read_env_file(DEV_ENV_FILE))


def dev_target() -> DevTarget:
    """Dev-адресат из ``.env.dev``. Запись в него — только вне прода."""
    env = read_env_file(DEV_ENV_FILE)
    if not env:
        raise DevSyncError(f"нет {DEV_ENV_FILE.relative_to(ROOT)} — dev-часть не настроена")
    env_name = (env.get("ENV") or "dev").strip().lower()
    if env_name in PROD_ENVS:
        raise DevSyncError(
            f"{DEV_ENV_FILE.name} объявляет ENV={env_name}: писать в этот стенд нельзя"
        )
    pg = PgTarget(
        container=env.get("POSTGRES_CONTAINER_NAME", "ktm2000-postgres"),
        user=env.get("POSTGRES_USER", "postgres"),
        database=env.get("POSTGRES_DB", "ktm2000_dev"),
    )
    prod = prod_target()
    if pg.container == prod.container:
        raise DevSyncError(
            f"dev-контейнер совпал с прод ({pg.container}) — восстановление отменено"
        )
    # STORAGE_ROOT в .env.dev задан относительно backend/: там живёт его CWD.
    storage_raw = env.get("STORAGE_ROOT") or "../data/storage-dev"
    return DevTarget(pg=pg, storage_root=(BACKEND_DIR / storage_raw).resolve(), env_name=env_name)


def psql_rows(target: PgTarget, sql: str) -> list[list[str]]:
    """Строки ``psql -t -A`` без заголовка; табы — разделители полей."""
    proc = subprocess.run(
        ["docker", "exec", target.container, "psql", "-U", target.user, "-d", target.database,
         "-A", "-F", "\t", "--no-align", "-t", "-c", sql],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise DevSyncError(
            f"psql в {target.container} упал: "
            f"{proc.stderr.decode('utf-8', 'replace').strip() or 'без вывода'}"
        )
    return [
        line.split("\t")
        for line in proc.stdout.decode("utf-8").splitlines()
        if line.strip()
    ]


def catalog_map(target: PgTarget, sql: str) -> dict[str, str]:
    return {row[0]: row[1] for row in psql_rows(target, sql) if len(row) >= 2}


def revision(target: PgTarget) -> str:
    rows = psql_rows(target, REVISION_SQL)
    return rows[0][0] if rows else "—"


def compute_dev_drift(prod: PgTarget, dev: DevTarget) -> dict:
    """Чем dev отличается от прода: каталог, пары, фото, ревизия миграций."""
    prod_products = catalog_map(prod, PRODUCTS_SQL)
    dev_products = catalog_map(dev.pg, PRODUCTS_SQL)
    prod_pairs = catalog_map(prod, PAIRS_SQL)
    dev_pairs = catalog_map(dev.pg, PAIRS_SQL)

    catalog_drift = []
    for sku in sorted(prod_products):
        if sku not in dev_products:
            catalog_drift.append({"sku": sku, "reason": "нет в dev"})
        elif prod_products[sku] != dev_products[sku]:
            catalog_drift.append({"sku": sku, "reason": "отличается"})
    for sku in sorted(set(dev_products) - set(prod_products)):
        catalog_drift.append({"sku": sku, "reason": "нет в проде"})

    pair_drift = []
    for key in sorted(prod_pairs):
        if dev_pairs.get(key) != prod_pairs[key]:
            pair_drift.append({"pair": key, "reason": "нет в dev" if key not in dev_pairs else "отличается"})
    for key in sorted(set(dev_pairs) - set(prod_pairs)):
        pair_drift.append({"pair": key, "reason": "нет в проде"})

    photos = [row[0] for row in psql_rows(prod, PHOTO_PATHS_SQL)]
    storage_missing = [
        path for path in photos if not (dev.storage_root / path).is_file()
    ]

    return {
        "products_checked": len(prod_products),
        "pairs_checked": len(prod_pairs),
        "photos_checked": len(photos),
        "catalog_drift": catalog_drift,
        "pair_drift": pair_drift,
        "storage_missing": storage_missing,
        "revision": {"prod": revision(prod), "dev": revision(dev.pg)},
        "storage_root": str(dev.storage_root),
    }


def snapshot_dev(dev: DevTarget) -> Path:
    """Снапшот dev-БД перед переливкой — тот же артефакт, что у ``db:snapshot``.

    Формат и имя совпадают с ``npm run db:snapshot -- dump``: файл
    ``<KTM_BACKUP_ROOT>/snapshots/pre-sync-<дата>.sql`` возвращается оттуда же
    через ``npm run db:snapshot -- restore pre-sync-<дата>``. Корень берётся из
    ``scripts/backup_root.py`` — второго правила «куда писать слепок» нет.
    """
    directory = snapshot_dir()
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")  # noqa: DTZ005 — имя читает человек
    name = f"pre-sync-{stamp}"
    target = directory / f"{name}.sql"
    result = subprocess.run(
        ["docker", "exec", dev.pg.container, "pg_dump", "-U", dev.pg.user,
         "-d", dev.pg.database, "--clean", "--if-exists", "--no-owner"],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise DevSyncError(
            f"снапшот dev не снят: {result.stderr.decode('utf-8', 'replace').strip()}; "
            "восстановление отменено"
        )
    target.write_bytes(result.stdout)
    (directory / f"{name}.meta.txt").write_text(
        "\n".join(
            [
                f"name={name}",
                "label=pre-sync",
                f"created_at={datetime.now().isoformat(timespec='seconds')}",  # noqa: DTZ005
                f"database={dev.pg.database}",
                f"container={dev.pg.container}",
                f"{BACKUP_ROOT_ENV}={directory.parent}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return target


def terminate_dev_connections(dev: DevTarget) -> None:
    """Снять соединения dev-backend'а перед пересозданием схемы.

    Пул приложения создан с ``pool_pre_ping=True``, поэтому порванные
    соединения он заменит сам: после восстановления API поднимается без
    рестарта процесса.
    """
    psql_rows(
        dev.pg,
        "select pg_terminate_backend(pid) from pg_stat_activity "
        "where datname = current_database() and pid <> pg_backend_pid()",
    )


def restore_prod_into_dev(prod: PgTarget, dev: DevTarget) -> None:
    """Перелить прод-БД в dev: ``pg_dump`` прода идёт в ``pg_restore`` dev.

    Поток без промежуточного файла: дамп прода уходит прямо на вход restore
    внутри dev-контейнера. ``--clean --if-exists`` пересоздаёт схему целиком,
    ``--single-transaction`` оставляет dev-базу целой, если восстановление
    сорвалось посередине.
    """
    dumper = subprocess.Popen(
        ["docker", "exec", prod.container, "pg_dump", "-U", prod.user, "-d", prod.database,
         "-Fc", "--no-owner", "--no-privileges"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if dumper.stdout is None:  # pragma: no cover — PIPE гарантирует stdout
        raise DevSyncError("pg_dump не отдал поток")
    restorer = subprocess.Popen(
        ["docker", "exec", "-i", dev.pg.container, "pg_restore", "-U", dev.pg.user,
         "-d", dev.pg.database, "--clean", "--if-exists", "--no-owner",
         "--no-privileges", "--single-transaction"],
        stdin=dumper.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    # Свой дескриптор закрываем: иначе dump не увидит обрыв restore через пайп.
    # Читаем через communicate только у restore: у dump stdout уже закрыт, и
    # communicate() на нём падает в reader-треде («read of closed file»).
    _, restorer_err = restorer.communicate()
    dumper_err = dumper.stderr.read() if dumper.stderr is not None else b""
    dumper.wait()

    if dumper.returncode != 0:
        raise DevSyncError(
            f"pg_dump из {prod.container} упал (код {dumper.returncode}): "
            f"{dumper_err.decode('utf-8', 'replace').strip() or 'без вывода'}; dev не тронут"
        )
    if restorer.returncode != 0:
        raise DevSyncError(
            f"pg_restore в {dev.pg.container} упал (код {restorer.returncode}): "
            f"{restorer_err.decode('utf-8', 'replace').strip() or 'без вывода'}; "
            "транзакция откатана, dev остался прежним"
        )


def copy_storage(prod_root: Path, dev: DevTarget) -> dict[str, int]:
    """Скопировать ``products`` и ``imports`` прода в storage dev.

    Слияние без удаления: файлы, которых нет в проде, но на которые ссылается
    dev, не пропадают. ``backups`` не переносим — у dev своя ротация.
    """
    copied: dict[str, int] = {}
    for name in STORAGE_SCOPES:
        source = prod_root / name
        if not source.is_dir():
            continue
        target_root = dev.storage_root / name
        target_root.mkdir(parents=True, exist_ok=True)
        count = 0
        for path in source.rglob("*"):
            if not path.is_file():
                continue
            target = target_root / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            count += 1
        copied[name] = count
    return copied


def sync_dev(apply: bool) -> dict:
    """Проверить (и при ``apply`` — выровнять) dev-стенд по проду."""
    prod = prod_target()
    dev = dev_target()
    before = compute_dev_drift(prod, dev)
    report = {"before": before, "applied": False, "snapshot": None, "copied": {}, "after": None}
    if not apply:
        return report

    report["snapshot"] = str(snapshot_dev(dev))
    terminate_dev_connections(dev)
    restore_prod_into_dev(prod, dev)
    report["copied"] = copy_storage(prod_storage_root(), dev)
    report["applied"] = True
    report["after"] = compute_dev_drift(prod, dev)
    return report


def dev_drift_total(report: dict | None) -> int:
    if not report:
        return 0
    state = report.get("after") or report["before"]
    return (
        len(state["catalog_drift"])
        + len(state["pair_drift"])
        + len(state["storage_missing"])
    )


def print_dev_report(report: dict) -> None:
    state = report.get("after") or report["before"]
    if report["applied"]:
        print(f"[dev] снапшот: {report['snapshot']}")
        copied = ", ".join(f"{name} {count}" for name, count in report["copied"].items()) or "—"
        print(f"[dev] БД восстановлена из прода, storage скопирован: {copied}")
    problems = (
        len(state["catalog_drift"])
        + len(state["pair_drift"])
        + len(state["storage_missing"])
    )
    if problems == 0:
        print(
            f"[dev] совпадает с продом: {state['products_checked']} артикулов, "
            f"{state['pairs_checked']} пар, {state['photos_checked']} фото"
        )
    else:
        print(
            f"[dev] расхождения с продом: каталог {len(state['catalog_drift'])}, "
            f"пары {len(state['pair_drift'])}, файлы фото {len(state['storage_missing'])}"
        )
        for item in state["catalog_drift"]:
            print(f"  {item['sku']}: {item['reason']}")
        for item in state["pair_drift"]:
            print(f"  пара {item['pair']}: {item['reason']}")
        for path in state["storage_missing"][:20]:
            print(f"  нет файла: {path}")
        if len(state["storage_missing"]) > 20:
            print(f"  … и ещё {len(state['storage_missing']) - 20} файлов")
    if state["revision"]["prod"] != state["revision"]["dev"]:
        print(
            f"[dev] ревизия миграций: прод {state['revision']['prod']}, "
            f"dev {state['revision']['dev']} — dev не на ревизии прода, "
            "--apply её выровняет"
        )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Синк каталога KTM -> Экранчик и dev-стенд")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="только проверка (по умолчанию)")
    mode.add_argument("--apply", action="store_true", help="обновить Экранчик и dev-стенд")
    parser.add_argument("--scope", choices=("all", "ekranchik", "dev"), default="all",
                        help="кого синхронизировать: all (по умолчанию), ekranchik или dev")
    parser.add_argument("--db", type=Path, default=None, help="путь к ekranchik.db")
    parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    parser.add_argument("--if-enabled", action="store_true",
                        help="работать только при KTM_EKRANCHIK_SYNCGATE=1|true|yes|on")
    parser.add_argument("--prune-orphans", action="store_true",
                        help="удалять профили, которых нет в KTM (только с --apply)")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)

    if args.if_enabled:
        value = os.environ.get("KTM_EKRANCHIK_SYNCGATE")
        if value is None:
            print("Синк каталога отключён (KTM_EKRANCHIK_SYNCGATE не установлен).")
            return 0
        if value.strip().lower() not in {"1", "true", "yes", "on"}:
            print(f"Недопустимое значение KTM_EKRANCHIK_SYNCGATE={value!r}.", file=sys.stderr)
            return 2

    want_ekr = args.scope in ("all", "ekranchik")
    want_dev = args.scope in ("all", "dev")

    products: list[dict] = []
    ktm_colors: list[dict] = []
    profiles: list[dict] = []
    local_colors: list[dict] = []
    drift: list[dict] = []
    skipped: list[dict] = []
    creations: list[dict] = []
    color_drift: list[dict] = []
    color_skipped: list[dict] = []
    apply_result: dict | None = None

    if want_ekr:
        db_path = args.db or Path(os.environ.get("EKRANCHIK_DB", DEFAULT_EKR_DB))
        if not db_path.exists():
            print(f"БД Экранчика не найдена: {db_path}", file=sys.stderr)
            return 2
        targets = PhotoTargets.for_db(db_path, prod_storage_root())

        try:
            products = read_ktm_catalog()
        except (RuntimeError, FileNotFoundError) as error:
            print(f"Не удалось прочитать каталог KTM: {error}", file=sys.stderr)
            return 2

        try:
            ktm_colors = read_ktm_colors()
        except (RuntimeError, FileNotFoundError) as error:
            print(f"Не удалось прочитать цвета KTM: {error}", file=sys.stderr)
            return 2

        try:
            conn, profiles = read_ekr(db_path)
        except EkranchikSchemaError as error:
            print(f"[Экранчик] {error}", file=sys.stderr)
            return 2
        try:
            local_colors = read_ekr_colors(conn)
            drift, skipped, creations = compute_drift(products, profiles, targets)
            color_drift, color_skipped = compute_color_drift(ktm_colors, local_colors)
        except EkranchikSchemaError as error:
            print(f"[Экранчик] {error}", file=sys.stderr)
            return 2
        except PhotoSyncError as error:
            print(f"[Экранчик] {error}", file=sys.stderr)
            return 2
        finally:
            conn.close()

        if args.apply:
            try:
                apply_result = apply_drift(
                    db_path, drift, creations, targets,
                    prune_orphans=args.prune_orphans,
                    color_updates=color_drift,
                )
            except PhotoSyncError as error:
                print(f"[Экранчик] {error}", file=sys.stderr)
                return 2
            except EkranchikSchemaError as error:
                print(f"[Экранчик] {error}", file=sys.stderr)
                return 2
            conn, profiles = read_ekr(db_path)
            try:
                local_colors = read_ekr_colors(conn)
                drift, skipped, creations = compute_drift(products, profiles, targets)
                color_drift, color_skipped = compute_color_drift(ktm_colors, local_colors)
            except EkranchikSchemaError as error:
                print(f"[Экранчик] {error}", file=sys.stderr)
                return 2
            except PhotoSyncError as error:
                print(f"[Экранчик] {error}", file=sys.stderr)
                return 2
            finally:
                conn.close()

    dev_report: dict | None = None
    if want_dev:
        if not dev_env_available():
            # Свежий клон без dev-стенда: синк «Экранчика» не должен из-за
            # этого падать, но и молчать о пропуске нельзя.
            print("[dev] пропущено: нет .env.dev — dev-стенд не настроен")
        else:
            try:
                dev_report = sync_dev(apply=args.apply)
            except DevSyncError as error:
                print(f"[dev] {error}", file=sys.stderr)
                return 2

    if args.json:
        print(json.dumps({
            "ok": (not drift and not creations and not color_drift
                   and dev_drift_total(dev_report) == 0),
            "scope": args.scope,
            "checked": len(profiles),
            "drift": drift,
            "creations": creations,
            "colors": {
                "checked": len(local_colors),
                "drift": color_drift,
                "skipped": color_skipped,
            },
            "applied": None if apply_result is None else {
                "updated": apply_result["updated"],
                "created": apply_result["created"],
                "photos": apply_result["photos"],
                "pruned": apply_result["pruned"],
                "colors": apply_result["colors"],
                "backup": str(apply_result["backup"]),
                "images_backup": None if apply_result["images_backup"] is None
                else str(apply_result["images_backup"]),
            },
            "skipped": skipped,
            "dev": dev_report,
        }, ensure_ascii=False, indent=1))
    else:
        if want_ekr:
            if apply_result:
                images_backup = apply_result["images_backup"]
                colors_done = apply_result["colors"]
                print(
                    f"Обновлено полей: {apply_result['updated']}, "
                    f"создано профилей: {apply_result['created']}, "
                    f"фото: {apply_result['photos']}, "
                    f"удалено профилей: {apply_result['pruned']}, "
                    f"цвета: обновлено {colors_done['updated']}, "
                    f"создано {colors_done['created']}. "
                    f"Бэкап БД: {apply_result['backup']}"
                    + (f"; бэкап фото: {images_backup}" if images_backup else "")
                )
            if color_drift:
                print(f"Расхождения цветов: {len(color_drift)} "
                      f"(проверено {len(local_colors)} цветов)")
                for item in color_drift:
                    if item["id"] is None:
                        print(
                            f"  {item['name']}: {item['reason']}, "
                            f"код {item['new']['code'] or '—'}, "
                            f"название {item['new']['name']}, "
                            f"hex {item['new']['hex'] or '—'}"
                        )
                    else:
                        print(
                            f"  {item['name']}: {item['reason']}, "
                            f"код {item['old']['code'] or '—'} -> "
                            f"{item['new']['code'] or '—'}, "
                            f"название {item['old']['name']} -> {item['new']['name']}, "
                            f"hex {item['old']['hex'] or '—'} -> "
                            f"{item['new']['hex'] or '—'}"
                        )
            else:
                print(f"Цвета: {len(local_colors)} проверено, расхождений нет.")
            if color_skipped:
                print(f"Пропущено цветов: {len(color_skipped)}")
                for item in color_skipped:
                    print(f"  {item['name']} ({item['operation_code']}): {item['reason']}")
            if drift:
                print(f"Расхождения: {len(drift)} (проверено {len(profiles)} профилей)")
                for item in drift:
                    if item["field"] == "product":
                        print(f"  {item['name']}: {item['reason']}")
                    elif item["field"] == "photo":
                        print(f"  {item['name']}: {item['reason']} ({item['new']})")
                    else:
                        print(f"  {item['name']}: {item['field']} {item['old']} -> {item['new']} ({item['reason']})")
                if not args.prune_orphans and any(item["field"] == "product" for item in drift):
                    print("Профили, которых нет в KTM, не удалены: добавьте --prune-orphans.")
            else:
                print(f"Синк-гейт пройден: {len(profiles)} профилей совпадают с KTM.")
            if creations:
                print(f"Будет создано профилей: {len(creations)}")
                for item in creations:
                    print(f"  {item['name']}: длина {fmt_num(item['length'])}, норма {fmt_num(item['n'])}")
            if skipped:
                print(f"Пропущено (нет данных в KTM): {len(skipped)}")
                for item in skipped:
                    print(f"  {item['name']} ({item['ktm_sku']}): {item['reason']}")
        if dev_report is not None:
            print_dev_report(dev_report)

    has_drift = (bool(drift) or bool(creations) or bool(color_drift)
                 or dev_drift_total(dev_report) > 0)
    return 0 if not has_drift else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
