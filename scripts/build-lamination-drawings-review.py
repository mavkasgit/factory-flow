#!/usr/bin/env python
"""Обзор чертежей ламинации: JPG из архива и снимки PDF — на проверку (#463).

    node scripts/run-python.js scripts/build-lamination-drawings-review.py \
        --archive "../Чертежи/Для Л/Свод"

Пишет `data/reviews/lamination-drawings.html` и складывает картинки рядом,
в `data/reviews/lamination-drawings/`. Каталог при этом не меняется:
страница показывает кандидатов, решение принимает человек.

PDF снимается в PNG при 200 dpi: PDF в карточке не показывается (#463),
а снимок — обычная картинка.
"""

from __future__ import annotations

import argparse
import html
import json
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "data" / "reviews" / "lamination-drawings.html"
DEFAULT_OWN_OUT = ROOT / "data" / "reviews" / "lamination-drawings-own.html"

# Карточки, у которых в архиве есть чертёж. Имена — из каталога KTM,
# периметры — из реестра профилей. Длины — основная нормальная длина.
CANDIDATES = (
    {
        "sku": "70",
        "name": "Порог алюм. 70",
        "source": "IuP-2375-Model(035).jpg",
        "relation": "чертёж алиаса 035",
        "perimeter": "75,2",
        "length": "2700",
    },
    {
        "sku": "72",
        "name": "Порог алюм. 72",
        "source": "IuP-2379-Model (033).pdf",
        "relation": "чертёж алиаса 033",
        "perimeter": "97,6",
        "length": "2700",
    },
    {
        "sku": "80",
        "name": "80 (серия 1С 031)",
        "source": "IuP-2380-Model (031).pdf",
        "relation": "чертёж алиаса 031",
        "perimeter": "188,5",
        "length": "2700",
    },
    {
        "sku": "110",
        "name": "110",
        "source": "IuP-2378-Model(110).jpg",
        "relation": "свой",
        "perimeter": "62,9",
        "length": "2700",
    },
    {
        "sku": "120",
        "name": "120",
        "source": "IuP-2377-Model (120).pdf",
        "relation": "свой",
        "perimeter": "84,0",
        "length": "2550",
    },
    {
        "sku": "314",
        "name": "314",
        "source": "314 (KTM-027).jpg",
        "relation": "свой",
        "perimeter": "93,2",
        "length": "2700",
    },
    {
        "sku": "318",
        "name": "Стык Т-образный 18мм",
        "source": "IuP-2387-Model(318).jpg",
        "relation": "чертёж своего кода ЮП-2387",
        "perimeter": "53,6",
        "length": "2700",
        "note": (
            "Карточка называется «Стык Т-образный 18мм», в 1С серия 318 — "
            "«Порог алюм.». Чертёж — Т-образный профиль; проверьте, что это "
            "тот же товар."
        ),
    },
    {
        "sku": "664",
        "name": "664",
        "source": "IuP-2479-Model(664).jpg",
        "relation": "свой",
        "perimeter": "134,6",
        "length": "2700",
    },
    {
        "sku": "2212",
        "name": "2212",
        "source": "IuP-2480-Model(2212).jpg",
        "relation": "свой",
        "perimeter": "71,9",
        "length": "2500",
    },
    {
        "sku": "3414",
        "name": "3414",
        "source": "IuP-2376-Model(3414).jpg",
        "relation": "свой",
        "perimeter": "88,6",
        "length": "2700",
    },
)

NO_DRAWING = (
    {"sku": "60", "name": "60", "note": "в архиве нет ни JPG, ни PDF"},
    {"sku": "3326", "name": "3326", "note": "в архиве нет ни JPG, ни PDF"},
)

# Три алиаса, у которых в архиве свой чертёж, а не общий с ламинацией.
OWN_CANDIDATES = (
    {
        "sku": "АТ-7121",
        "name": "Стык с дюбелем 30 мм",
        "source": "АТ-7121.pdf",
        "relation": "свой чертёж",
        "perimeter": "75,0",
        "length": "2700",
        "note": "Алиас 035/70; у них P=75,2 — сверить, что это та же ревизия.",
    },
    {
        "sku": "ЮП-2630",
        "name": "Стык с дюбелем 40мм",
        "source": "ЮП-2630.pdf",
        "relation": "свой чертёж",
        "perimeter": "96,1",
        "length": "2700",
        "note": "В БД у карточки P=97,6, на чертеже 96,1 — расхождение каталога.",
    },
    {
        "sku": "ЮП-272",
        "name": "ЮП-272",
        "source": "ЮП-272.jpg",
        "relation": "свой чертёж",
        "perimeter": "62,8",
        "length": "2700",
        "note": "Алиас 110; у 110 P=62,9 — разница 0,1 мм.",
    },
)


def render(source: Path, target: Path) -> dict[str, object]:
    suffix = source.suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png"}:
        with Image.open(source) as img:
            img = img.convert("RGB")
            img.save(target.with_suffix(".jpg"), "JPEG", quality=90)
            width, height = img.size
        return {"image": target.with_suffix(".jpg").name, "width": width,
                "height": height, "kind": "JPG"}
    if suffix == ".pdf":
        pdf = pdfium.PdfDocument(str(source))
        try:
            bitmap = pdf[0].render(scale=200 / 72)
            img = bitmap.to_pil()
            img.save(target.with_suffix(".png"), "PNG", optimize=True)
            width, height = img.size
        finally:
            pdf.close()
        return {"image": target.with_suffix(".png").name, "width": width,
                "height": height, "kind": "PDF → снимок"}
    raise ValueError(f"неподдерживаемый файл: {source}")


def card_html(row: dict[str, object], folder: str) -> str:
    note = row.get("note")
    note_html = (
        f'<p class="warn">{html.escape(str(note))}</p>' if note else ""
    )
    image = html.escape(f"{folder}/{row['image']}")
    return f"""
        <article class="card">
          <header>
            <label class="pick">
              <input type="checkbox" checked data-sku="{html.escape(str(row['sku']))}">
              <strong>{html.escape(str(row['sku']))}</strong>
            </label>
            <span class="name">{html.escape(str(row['name']))}</span>
          </header>
          <a href="{image}" target="_blank">
            <img src="{image}" alt="Чертёж {html.escape(str(row['sku']))}" loading="lazy">
          </a>
          <dl>
            <dt>Источник</dt><dd>{html.escape(str(row['source']))}</dd>
            <dt>Отношение</dt><dd>{html.escape(str(row['relation']))}</dd>
            <dt>Периметр</dt><dd>{html.escape(str(row['perimeter']))} мм</dd>
            <dt>Длина</dt><dd>{html.escape(str(row['length']))} мм</dd>
            <dt>Файл</dt><dd>{row['width']}×{row['height']}, {html.escape(str(row['kind']))}</dd>
          </dl>
          {note_html}
        </article>
        """


def build(
    archive: Path,
    out: Path,
    candidates: tuple[dict[str, object], ...],
) -> dict[str, object]:
    folder = out.stem
    images_dir = out.parent / folder
    images_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for item in candidates:
        source = archive / str(item["source"])
        if not source.exists():
            raise FileNotFoundError(source)
        rendered = render(source, images_dir / str(item["sku"]))
        rows.append({**item, **rendered})
    return {"folder": folder, "rows": rows}


def write_html(
    out: Path,
    folder: str,
    rows: list[dict[str, object]],
    no_drawing: tuple[dict[str, str], ...],
    title: str,
) -> None:
    cards = "".join(card_html(row, folder) for row in rows)
    no_cards = "".join(
        f"<li><strong>{html.escape(x['sku'])}</strong> — {html.escape(x['note'])}</li>"
        for x in no_drawing
    )
    no_section = (
        f'<section class="none"><h2>Без чертежа — не добавляем</h2>'
        f"<ul>{no_cards}</ul></section>"
        if no_drawing
        else ""
    )
    no_chip = (
        f"<div><b>{len(no_drawing)}</b><br>без чертежа</div>" if no_drawing else ""
    )
    no_hint = (
        f" У {len(no_drawing)} карточек чертежа нет — их не трогаем."
        if no_drawing
        else ""
    )
    page = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>{html.escape(title)} (#463)</title>
<style>
  :root {{ color-scheme: light; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 24px 32px 64px; font: 15px/1.45 system-ui, sans-serif;
         color: #1e2430; background: #f4f6f9; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; }}
  .lead {{ margin: 0 0 24px; max-width: 1000px; color: #4b5563; }}
  .summary {{ display: flex; gap: 16px; flex-wrap: wrap; margin: 0 0 24px; }}
  .summary div {{ background: #fff; border: 1px solid #dde3ec; border-radius: 10px;
                  padding: 10px 16px; }}
  .summary b {{ font-size: 20px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(360px, 1fr));
           gap: 20px; }}
  .card {{ background: #fff; border: 1px solid #dde3ec; border-radius: 12px;
           padding: 14px; display: flex; flex-direction: column; gap: 12px; }}
  .card header {{ display: flex; gap: 10px; align-items: baseline; }}
  .pick {{ display: flex; gap: 8px; align-items: center; font-size: 18px; }}
  .pick input {{ width: 18px; height: 18px; }}
  .name {{ color: #4b5563; }}
  .card img {{ width: 100%; height: auto; border: 1px solid #e5e9f0;
               border-radius: 6px; background: #fff; }}
  dl {{ display: grid; grid-template-columns: 110px 1fr; gap: 4px 10px;
        margin: 0; font-size: 13px; }}
  dt {{ color: #6b7280; }}
  dd {{ margin: 0; word-break: break-word; }}
  .warn {{ margin: 0; padding: 8px 10px; border-radius: 8px; background: #fff7ed;
           color: #9a3412; font-size: 13px; }}
  .none {{ margin-top: 28px; background: #fff; border: 1px solid #dde3ec;
           border-radius: 12px; padding: 14px 20px; }}
  .none h2 {{ margin: 0 0 8px; font-size: 18px; }}
  .bar {{ position: sticky; bottom: 0; margin-top: 28px; background: #1f2937;
          color: #fff; border-radius: 10px; padding: 12px 16px; display: flex;
          gap: 16px; align-items: center; flex-wrap: wrap; }}
  .bar button {{ border: 0; border-radius: 8px; padding: 8px 14px; font: inherit;
                 cursor: pointer; background: #f9fafb; color: #111827; }}
  .bar code {{ background: #111827; padding: 2px 6px; border-radius: 4px; }}
</style>
</head>
<body>
  <h1>{html.escape(title)}</h1>
  <p class="lead">
    Ничего ещё не записано в каталог. Ниже — {len(rows)} карточек, для которых
    в архиве нашёлся чертёж: JPG кладётся как есть, PDF снят в PNG (200 dpi).
    Снимите галочку с тех, что не надо добавлять.{no_hint}
  </p>
  <div class="summary">
    <div><b>{len(rows)}</b><br>чертежей на проверку</div>
    {no_chip}
    <div><b id="picked">{len(rows)}</b><br>выбрано сейчас</div>
  </div>
  <section class="grid">{cards}</section>
  {no_section}
  <div class="bar">
    <span>Скопировать исключения и отправить в чат:</span>
    <button id="copy">Скопировать список</button>
    <code id="excluded">—</code>
  </div>
<script>
  const boxes = [...document.querySelectorAll('input[type=checkbox][data-sku]')];
  const picked = document.getElementById('picked');
  const excluded = document.getElementById('excluded');
  function refresh() {{
    const off = boxes.filter(b => !b.checked).map(b => b.dataset.sku);
    picked.textContent = boxes.length - off.length;
    excluded.textContent = off.length ? 'не берём: ' + off.join(', ') : 'берём все';
  }}
  boxes.forEach(b => b.addEventListener('change', refresh));
  document.getElementById('copy').addEventListener('click', async () => {{
    try {{ await navigator.clipboard.writeText(excluded.textContent); }} catch (e) {{}}
  }});
  refresh();
</script>
</body>
</html>
"""
    out.write_text(page, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Обзор чертежей ламинации")
    parser.add_argument("--archive", required=True, type=Path,
                        help="каталог с JPG/PDF чертежами")
    parser.add_argument("--out", type=Path, default=None,
                        help="путь к HTML (по умолчанию — по набору)")
    parser.add_argument("--set", choices=("main", "own"), default="main",
                        help="main — 10 общих чертежей, own — свои у трёх алиасов")
    args = parser.parse_args()

    if args.set == "own":
        candidates = OWN_CANDIDATES
        no_drawing: tuple[dict[str, str], ...] = ()
        title = "Ламинация: свои чертежи алиасов"
        default_out = DEFAULT_OWN_OUT
    else:
        candidates = CANDIDATES
        no_drawing = NO_DRAWING
        title = "Ламинация: чертежи на проверку"
        default_out = DEFAULT_OUT

    out = args.out or default_out
    built = build(args.archive, out, candidates)
    write_html(out, str(built["folder"]), list(built["rows"]), no_drawing, title)
    print(json.dumps({"html": str(out), "rows": built["rows"]},
                     ensure_ascii=False, indent=1))
    print(f"Открыть: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
