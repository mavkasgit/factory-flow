"""Страница «Чертежи: решения по спорным источникам» (#578).

Вход — `docs/catalog/drawings-decisions.csv`: по строке на спорный архивный
файл, который нельзя поставить в слот `drawing_full` без решения. Выход —
`drawings-review.html`: превью самого файла, sha256, что на чертеже и что в
карточке, чем они расходятся, решение и чего не хватает.

Почему отдельная страница, а не карточка в `visual-review.html`: у артикулов
здесь ещё нет чертежа в слоте, показывать нечего, кроме архивного кандидата.
Смешивать «что лежит в каталоге» и «что предлагается положить» в одной сетке —
значит снова прятать решение в превью.
"""

from __future__ import annotations

import base64
import html
import io
import os
import re
from pathlib import Path

from . import common, template

PAGE = "drawings-review.html"
SIBLING = "visual-review.html"
TITLE = "Чертежи: решения по спорным источникам"
SOURCE = common.DOCS / "drawings-decisions.csv"

_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def load() -> list[dict]:
    return common.read_csv(SOURCE)


def _row_skus(row: dict) -> list[str]:
    return [sku.strip() for sku in (row.get("skus") or "").split(",") if sku.strip()]


def problems(rows: list[dict], products: list[dict]) -> list[dict]:
    """Решение обязано быть актуальным: артикул есть, чертежа ещё нет, файл на месте."""
    found: list[dict] = []
    by_sku = {product["sku"]: product for product in products}
    for row in rows:
        case = row.get("case") or "—"
        skus = _row_skus(row)
        if not skus:
            found.append({"key": case, "kind": "пустая строка", "text": "в поле skus нет артикулов"})
        if row.get("decision") != "hold":
            found.append(
                {
                    "key": case,
                    "kind": "неизвестное решение",
                    "text": f"decision={row.get('decision')!r}; страница понимает только hold",
                }
            )
        for sku in skus:
            product = by_sku.get(sku)
            if product is None:
                found.append(
                    {"key": sku, "kind": "нет в каталоге", "text": f"строка {case} ссылается на несуществующий артикул"}
                )
            elif product.get("drawing_full"):
                found.append(
                    {
                        "key": sku,
                        "kind": "чертёж уже стоит",
                        "text": f"drawing_full={product['drawing_full']!r}; строку {case} пора убрать из решений",
                    }
                )
        archive = row.get("archive") or ""
        if archive and not _SHA256.match(row.get("archive_sha256") or ""):
            found.append(
                {"key": case, "kind": "битый sha256", "text": f"для {archive} нужен sha256 из 64 hex"}
            )
        image = row.get("image") or ""
        if image and not (common.ROOT / image).is_file():
            found.append({"key": case, "kind": "превью пропало", "text": f"нет файла {image}"})
        if not image and not (row.get("image_note") or ""):
            found.append(
                {
                    "key": case,
                    "kind": "нет доказательства",
                    "text": "ни превью, ни пометки, почему его нет",
                }
            )
    return found


def _image_uri(rel: str | None, cache: dict[str, str | None], max_side: int = 620) -> str | None:
    if os.environ.get("KTM_REVIEWS_NO_THUMBS") == "1" or not rel:
        return None
    if rel in cache:
        return cache[rel]
    path = common.ROOT / rel
    uri: str | None = None
    if path.is_file():
        try:
            from PIL import Image

            with Image.open(path) as source:
                image = source.convert("RGB")
                image.thumbnail((max_side, max_side), Image.LANCZOS)
                buffer = io.BytesIO()
                image.save(buffer, "JPEG", quality=85, optimize=True)
            uri = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
        except Exception as exc:  # noqa: BLE001 — битый файл не должен ронять страницу
            print(f"! превью не собрано: {rel} — {exc}")
    cache[rel] = uri
    return uri


def _bytes_label(value: str) -> str:
    try:
        return f"{int(value):,}".replace(",", " ") + " Б"
    except (TypeError, ValueError):
        return value or "—"


def _card(row: dict, products: dict[str, dict], cache: dict[str, str | None]) -> str:
    skus = _row_skus(row)
    names = " · ".join(
        products[sku]["name"] for sku in skus if sku in products and products[sku].get("name")
    )
    uri = _image_uri(row.get("image"), cache)
    if uri:
        picture = f'<img src="{uri}" alt="{html.escape(row.get("image_note") or row.get("case") or "")}">'
    else:
        picture = '<div class="empty">изображения нет</div>'
    image_note = html.escape(row.get("image_note") or "")
    archives = html.escape(row.get("archive") or "—")
    evidence = "".join(
        [
            f'<tr><th>Файл архива</th><td class="mono">{archives}'
            f' <span class="note">{html.escape(_bytes_label(row.get("archive_bytes")))}</span></td></tr>',
            f'<tr><th>sha256</th><td class="mono" style="word-break:break-all">'
            f'{html.escape(row.get("archive_sha256") or "—")}</td></tr>',
            f'<tr><th>На чертеже</th><td>{html.escape(row.get("drawing") or "—")}</td></tr>',
            f'<tr><th>В карточке</th><td>{html.escape(row.get("card") or "—")}</td></tr>',
            f'<tr><th>Δ</th><td>{html.escape(row.get("delta") or "—")}</td></tr>',
            f'<tr><th>Не хватает</th><td>{html.escape(row.get("missing") or "—")}</td></tr>',
        ]
    )
    return f"""
<article class="card">
  <div style="display:grid;grid-template-columns:minmax(220px,340px) 1fr;gap:14px;padding:12px">
    <div>
      <div class="pic" style="aspect-ratio:auto;border:1px solid var(--line);border-radius:8px">{picture}</div>
      <div class="src" style="margin-top:6px">{image_note}</div>
    </div>
    <div class="body" style="padding:0">
      <div class="sku">{html.escape(' · '.join(skus))}</div>
      <div class="name">{html.escape(names)}</div>
      <div class="badges"><span class="b plakat">плакат в photo_full</span><span class="b none">чертёж не поставлен</span></div>
      <table style="margin-top:4px">{evidence}</table>
      <div class="note"><b>Решение:</b> {html.escape(row.get("decision_note") or "—")}</div>
    </div>
  </div>
</article>"""


def render(rows: list[dict], found: list[dict], products: list[dict]) -> tuple[str, dict]:
    by_sku = {product["sku"]: product for product in products}
    cache: dict[str, str | None] = {}
    total_skus = sum(len(_row_skus(row)) for row in rows)
    blocking = [problem for problem in found if problem.get("severity") != "warn"]

    summary = "".join(
        [
            template.chip("артикулов", total_skus),
            template.chip("источников", len(rows)),
            template.chip("не поставлено", total_skus),
            template.chip("замечаний", len(found)),
        ]
    )
    if blocking:
        notice = (
            f'<div class="bad">Решения разошлись с данными: <b>{len(blocking)}</b> замечаний. '
            "Артикул уже получил чертёж, превью пропало или sha256 битый — "
            "правьте <span class=\"mono\">docs/catalog/drawings-decisions.csv</span>.</div>"
        )
        problem_section = (
            '<div class="section">Замечания</div>' + template.problem_table(found, "Строка")
        )
    else:
        notice = (
            '<div class="ok">Решения актуальны: у всех артикулов слота чертежа ещё нет, '
            "превью на месте, sha256 записан. Чертёж не ставится, пока нет источника — "
            "так и записано в <span class=\"mono\">discrepancies-decisions.md</span>, раздел C.</div>"
        )
        problem_section = ""

    cards = "".join(_card(row, by_sku, cache) for row in rows)
    body = f"""
<div class="sum">{summary}</div>
{notice}
<div class="hint">Источник: <span class="mono">docs/catalog/drawings-decisions.csv</span>.
Здесь только те артикулы, где архивный файл <b>нельзя</b> положить в
<span class="mono">drawing_full</span> без решения: старое издание, чужой артикул
или спецификация вместо чертежа. 40 артикулов, где периметр совпал, уже стоят
в каталоге (#578) — их тут нет. Превью — сам архивный файл, уменьшенный для
страницы; ссылки на архив нет, `review-files` отдаёт только storage.</div>
<div class="grid" style="grid-template-columns:repeat(auto-fill,minmax(640px,1fr))">{cards}</div>
{problem_section}
"""
    subtitle = (
        f"Источник: docs/catalog/drawings-decisions.csv · сгенерировано {template.stamp()} · "
        f'<a class="nav" href="{SIBLING}">изображения каталога →</a>'
    )
    return template.page(TITLE, subtitle, body), {
        "file": PAGE,
        "skus": total_skus,
        "sources": len(rows),
        "problems": len(found),
        "problems_list": found,
    }


def write(out: Path, rows: list[dict], found: list[dict], products: list[dict]) -> dict:
    text, stats = render(rows, found, products)
    out.mkdir(parents=True, exist_ok=True)
    (out / PAGE).write_text(text, encoding="utf-8")
    return stats
