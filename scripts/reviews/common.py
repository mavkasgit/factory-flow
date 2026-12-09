"""Общие источники для HTML-обзоров каталога.

Один доступ к данным, один способ читать разметку — разные страницы. Логика
каждой страницы лежит в своём модуле (`visual`, `skipped`), здесь только то,
что они делят: прод-БД через контейнер, CSV-источники, storage, превью.
"""

from __future__ import annotations

import base64
import csv
import importlib.util
import io
import json
import os
import subprocess
from collections import Counter
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs" / "catalog"
TRUTH_PATH = DOCS / "visual-truth.csv"
REGISTER_PATH = DOCS / "ktm-profile-register.csv"
SKIPPED_SEED_PATH = ROOT / "backend" / "app" / "seeds" / "product_1c_skipped.py"

STORAGE_ROOT = Path(os.environ.get("KTM_STORAGE_ROOT", ROOT / "data" / "storage-prod"))
OUT_DIR = Path(os.environ.get("KTM_REVIEWS_DIR", ROOT / "data" / "reviews"))

CONTAINER = os.environ.get("KTM_PROD_CONTAINER", "ktm2000-postgres-prod")
DB_USER = os.environ.get("KTM_PROD_USER", "ktm2000_user")
DB_NAME = os.environ.get("KTM_PROD_DB", "ktm2000_prod")

GENERATED_BY = "scripts/build-catalog-reviews.py"

KIND_LABELS = {
    "drawing": "чертёж",
    "plakat": "плакат",
    "photo": "фото изделия",
    "none": "нет изображения",
}
KIND_ORDER = ("drawing", "plakat", "photo", "none")

REASON_LABELS = {
    "not_mes": "не наша номенклатура (химия, плёнки, крепёж, СИЗ, газы)",
    "purchased": "покупное (не наше сырьё)",
    "no_catalog": "нет в каталоге, новые артикулы не заводим",
}
REASON_ORDER = ("not_mes", "purchased", "no_catalog")


class SourceError(SystemExit):
    """Источник недоступен — обзор собрать нельзя, и это должно быть видно."""


# ─── Прод-БД ─────────────────────────────────────────────────────────────────


def _psql(sql: str) -> str:
    result = subprocess.run(
        ["docker", "exec", CONTAINER, "psql", "-U", DB_USER, "-d", DB_NAME, "-A", "-t", "-c", sql],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode:
        raise SourceError(
            f"psql ({CONTAINER}) не ответил: {result.stderr.strip() or 'unknown error'}\n"
            "Проверь прод-контейнер или задай KTM_PROD_CONTAINER / KTM_PROD_USER / KTM_PROD_DB."
        )
    return result.stdout.strip()


def psql_json(sql: str):
    text = _psql(sql)
    return json.loads(text) if text else []


def psql_rows(sql: str) -> list[str]:
    """Строки простого запроса (без json_agg) — по одной на строку."""
    return [line for line in _psql(sql).splitlines() if line.strip()]


def table_exists(name: str) -> bool:
    rows = psql_rows(f"select to_regclass('public.{name}') is not null;")
    return bool(rows) and rows[0] == "t"


def load_products() -> list[dict]:
    """Артикулы прода с привязанными файлами — все, включая внекаталожные.

    Внекаталожные позиции (`is_catalog_item = false`) в разметку попадают: у них
    есть изображение, и оно живёт в storage. Их не проверяют на «нет строки в
    visual-truth.csv», но строку разметки на них ошибкой не считают.

    `drawing_full` и `visual_origin` появились в миграции 087 — до её применения
    на проде колонок нет, поэтому набор колонок подмешивается по факту.
    """
    have = set(
        psql_rows("select column_name from information_schema.columns where table_name = 'products';")
    )
    extra = ""
    if "drawing_full" in have:
        extra += "p.drawing_full,"
    if "visual_origin" in have:
        extra += "p.visual_origin,"
    sql = f"""
    select coalesce(json_agg(row_to_json(t) order by t.sku), '[]'::json) from (
      select p.id, p.sku, p.name, p.code, p.is_catalog_item, p.dimension_state,
             p.photo_full, p.photo_thumb, {extra}
             p.aliases,
             coalesce((
               select json_agg(l.length_mm order by l.length_mm)
               from product_lengths l where l.product_id = p.id
             ), '[]'::json) as lengths
      from products p
    ) t;
    """
    return psql_json(sql)


def load_length_rows() -> list[dict]:
    """Строки `product_lengths` прода: нормальная, сырьевая, флаг основной.

    `load_products()` отдаёт только нормальные длины — странице нерешённых
    вопросов нужна сырьевая и признак основной, иначе спорное место не видно.
    """
    return psql_json(
        """
        select coalesce(json_agg(json_build_object(
          'sku', p.sku,
          'length_mm', l.length_mm,
          'raw_length_mm', l.raw_length_mm,
          'is_primary', l.is_primary
        ) order by p.sku, l.length_mm), '[]'::json)
        from product_lengths l
        join products p on p.id = l.product_id;
        """
    )


def load_perimeters() -> dict[str, dict]:
    """Периметр и габарит карточки прода.

    Аудит размеров живёт в реестре профилей (`docs/catalog/ktm-profile-register.csv`),
    но его периметр — снимок на дату сборки. Живое значение берём из карточки:
    страница про то, чему верить сейчас. `mount_width_mm` — то же поле, что в
    Excel-каталоге называется «Габарит, мм».
    """
    rows = psql_json(
        """
        select coalesce(json_agg(json_build_object(
          'sku', sku,
          'perimeter_mm', attributes->>'perimeter_mm',
          'mount_width_mm', attributes->>'mount_width_mm'
        )), '[]'::json)
        from products;
        """
    )
    return {row["sku"]: row for row in rows}


# ─── Файлы норм подвеса ─────────────────────────────────────────────────────

# Первоисточник габарита для карточек, которых нет в реестре: в файлах норм
# колонка называется «габ-ый размер». Каталог в git не лежит (`excel/`
# игнорируется), поэтому обзор копирует найденные файлы в `data/reviews/sources`
# и ссылается на копию — ссылка `file:///` со страницы по http не работает.
NORM_DIR = Path(os.environ.get("KTM_NORM_DIR", ROOT / "excel"))

NORM_FILES = (
    {"label": "КТМ", "date": "15.02.2024", "name": "Кол-во изделий на один подвес КТМ.xlsx"},
    {"label": "РП", "date": "07.04.2025", "name": "Кол-во изделий на один подвес РП.xlsx"},
)


def norm_path(spec: dict) -> Path:
    return NORM_DIR / spec["name"]


def norm_href(spec: dict) -> str:
    return f"sources/{quote(spec['name'])}"


def load_hanger_norms() -> dict[str, dict]:
    """Габаритный размер из файлов «Кол-во изделий на один подвес».

    Реестр покрывает не все артикулы: у части линейного размера нет, и
    страница берёт `mount_width_mm` из карточки. Первоисточник этой цифры —
    файлы норм КТМ (2024) и РП (2025), колонка «габ-ый размер». Возвращаем
    карту `sku -> {value, label, date, name, href}`. Файлы лежат вне git,
    поэтому отсутствие — не ошибка: просто источника не будет.
    """
    try:
        import openpyxl
    except ImportError:  # pragma: no cover — окружение без openpyxl
        return {}

    result: dict[str, dict] = {}
    for spec in NORM_FILES:
        path = norm_path(spec)
        if not path.is_file():
            continue
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = workbook[workbook.sheetnames[0]]
            rows = sheet.iter_rows(values_only=True)
            header = None
            for _ in range(10):
                row = next(rows, None)
                if row is None:
                    break
                cells = [str(cell or "").strip().lower() for cell in row]
                if any("артикул" in cell for cell in cells) and any("габ" in cell for cell in cells):
                    header = row
                    break
            if header is None:
                continue
            sku_col = next(i for i, cell in enumerate(header) if "артикул" in str(cell or "").lower())
            gauge_col = next(i for i, cell in enumerate(header) if "габ" in str(cell or "").lower())
            for row in rows:
                if row is None or sku_col >= len(row) or gauge_col >= len(row):
                    continue
                raw_sku = str(row[sku_col] or "").strip()
                try:
                    value = round(float(str(row[gauge_col]).replace(",", ".")), 3)
                except (TypeError, ValueError):
                    continue
                if not raw_sku or value <= 0:
                    continue
                for sku in raw_sku.split("/"):
                    sku = sku.strip()
                    if sku:
                        result[sku] = {
                            "value": value,
                            "label": spec["label"],
                            "date": spec["date"],
                            "name": spec["name"],
                            "sku": sku,
                            "href": norm_href(spec),
                        }
        finally:
            workbook.close()
    return result


# ─── Файловые источники ──────────────────────────────────────────────────────


def read_csv(path: Path, delimiter: str = ";") -> list[dict]:
    if not path.is_file():
        raise SourceError(f"нет входного файла: {path.relative_to(ROOT).as_posix()}")
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return [
            {(key or "").strip(): (value or "").strip() for key, value in row.items()}
            for row in csv.DictReader(fh, delimiter=delimiter)
        ]


def load_truth() -> tuple[dict[str, dict], list[str]]:
    """Разметка изображений по артикулам + повторяющиеся артикулы, если есть."""
    truth: dict[str, dict] = {}
    duplicates: list[str] = []
    for row in read_csv(TRUTH_PATH):
        sku = row.get("sku", "")
        if not sku:
            continue
        if sku in truth:
            duplicates.append(sku)
        truth[sku] = row
    return truth, sorted(set(duplicates))


def load_register() -> dict[str, dict]:
    """Справочные поля реестра профилей: периметр, архивный исходник, класс."""
    if not REGISTER_PATH.is_file():
        return {}
    with REGISTER_PATH.open(encoding="utf-8-sig", newline="") as fh:
        return {row["sku"]: row for row in csv.DictReader(fh) if row.get("sku")}


def load_skipped() -> tuple[list[dict], str]:
    """Реестр исключений: таблица, если миграция применена, иначе сид.

    Сид — тот же источник, из которого таблица наполняется, поэтому обзор
    работает и до миграции 088 на проде. Как только таблица появилась, читаем
    её: там живые `decided_at` / `decided_by` и ручные правки.
    """
    if table_exists("product_1c_skipped"):
        rows = psql_json(
            """
            select coalesce(json_agg(json_build_object(
              'code', code, 'name_norm', name_norm, 'reason', reason,
              'note', note, 'decided_at', decided_at, 'decided_by', decided_by
            ) order by reason, code), '[]'::json)
            from product_1c_skipped;
            """
        )
        return rows, "таблица product_1c_skipped (прод-БД)"

    spec = importlib.util.spec_from_file_location("_skipped_seed", SKIPPED_SEED_PATH)
    if spec is None or spec.loader is None:
        raise SourceError(f"не читается сид реестра: {SKIPPED_SEED_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rows = [
        {
            "code": code,
            "name_norm": norm_cell(name),
            "reason": reason,
            "note": None,
            "decided_at": None,
            "decided_by": None,
        }
        for code, name, reason in module.PRODUCT_1C_SKIPPED
    ]
    return rows, "сид backend/app/seeds/product_1c_skipped.py (миграция 088 на проде не применена)"


def norm_cell(value: object) -> str:
    """Нормализация ячейки — копия `import_1c_osv._norm_cell`.

    Дублируется один в один намеренно: обзор обязан показывать ровно то, по чему
    матчится импорт, иначе «в реестре нет» будет правдой только на бумаге.
    """
    return " ".join(str(value or "").replace("\xa0", " ").lower().split())


# ─── Storage ─────────────────────────────────────────────────────────────────


def file_of(rel: str | None) -> Path | None:
    if not rel:
        return None
    return STORAGE_ROOT / rel


def file_state(rel: str | None) -> str:
    """`ok` / `missing` / `none` — состояние файла, привязанного к карточке."""
    if not rel:
        return "none"
    path = file_of(rel)
    return "ok" if path is not None and path.is_file() else "missing"


def thumb_data_uri(rel: str | None, cache: dict[str, str | None], max_side: int = 420) -> str | None:
    """base64-превью файла; `None`, если файла нет или не установлен Pillow.

    `KTM_REVIEWS_NO_THUMBS=1` — проверка обзоров: теги, кнопки и цифры от
    миниатюр не зависят, а PIL на 200+ карточках стоит секунды.
    """
    if os.environ.get("KTM_REVIEWS_NO_THUMBS") == "1":
        return None
    if not rel:
        return None
    if rel in cache:
        return cache[rel]
    path = file_of(rel)
    uri: str | None = None
    if path is not None and path.is_file():
        try:
            from PIL import Image

            with Image.open(path) as source:
                if source.mode in ("RGBA", "LA", "P", "PA"):
                    rgba = source.convert("RGBA")
                    canvas = Image.new("RGB", rgba.size, "white")
                    canvas.paste(rgba, mask=rgba.split()[-1])
                    image = canvas
                else:
                    image = source.convert("RGB")
                image.thumbnail((max_side, max_side), Image.LANCZOS)
                buffer = io.BytesIO()
                image.save(buffer, "JPEG", quality=82, optimize=True)
            uri = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
        except Exception as exc:  # noqa: BLE001 — битый файл не должен ронять обзор
            print(f"! превью не собрано: {rel} — {exc}")
            uri = None
    cache[rel] = uri
    return uri


# Файлы обзора отдаёт dev-плагин Vite (`catalogReviewsPlugin`), а не `file:///`:
# со страницы, открытой по http, Chrome блокирует переход на `file://`
# («Not allowed to load local resource»), и ссылка «открыть файл» мертва.
REVIEW_FILES_URL = "/review-files"


def full_href(rel: str | None) -> str | None:
    """URL файла storage для ссылки из обзора.

    Под dev-стендом — `/review-files/<путь>` (плагин читает `data/storage-prod`).
    Файл вне storage — запасной `file://`, чтобы обзор не выдал битую ссылку.
    """
    path = file_of(rel)
    if path is None or not path.is_file():
        return None
    resolved = path.resolve()
    try:
        inside = resolved.relative_to(STORAGE_ROOT.resolve())
    except ValueError:
        return resolved.as_uri()
    return f"{REVIEW_FILES_URL}/{quote(inside.as_posix())}"


# ─── Сводки ──────────────────────────────────────────────────────────────────


def counts_of(values) -> dict[str, int]:
    return dict(Counter(values))
