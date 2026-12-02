"""Страница «Нерешённые вопросы каталога»: где каталог сам себе противоречит.

Это витрина, а не проверка: каждая карточка показывает артикул, его чертёж и
все его длины — нормальную, сырьевую и отмеченную основной. Решение по спорным
местам принимает заказчик, поэтому страница ничего не правит.

Откуда берётся содержимое:

* прод-БД — `products` (имя, алиасы, слоты изображений) и `product_lengths`
  (длина, сырьевая, флаг основной);
* `docs/catalog/visual-truth.csv` — что на картинке: чертёж, плакат или фото
  изделия (чертёж приоритетнее плаката, ADR-0078);
* решения заказчика — короткие пометки в этом модуле (`PRESS`, `NOTES`),
  потому что «окно/гребёнка» и «хлыст 2,75 м» в данных не записаны.

Блоки «алиасы», «зазор 250», «без длин», «основная не максимальная» считаются
из БД по правилам. «Пресс» и `ЮП-009` — решения заказчика: правилом не вывести.
"""

from __future__ import annotations

import html
import json
import re
from collections import defaultdict
from pathlib import Path

from . import aliases as aliases_mod
from . import common, template

PAGE = "lengths-open-questions.html"
TITLE = "Нерешённые вопросы каталога"
SIBLING = "index.html"

# Зазор, который выбивается из обычного припуска (10–80 мм): 2,5 м из хлыста
# 2,75 м. После #471 так остались четыре артикула.
GAP_MM = 250

# Откуда периметру верить нельзя: плакат — картинка, а не измерение (ADR-0078),
# «—» — источника нет вовсе. Плюс состояния, где размера нет или он из БД.
WEAK_SOURCES = ("плакат", "—")
WEAK_STATUSES = ("no_archive", "no_data", "db_empty")

# Пресс «окно» / «гребёнка»: в каталоге Excel у всех восемь нормальная длина
# 2700, в живом проде — 2750/2780. Оба чтения записаны, данные не менялись.
PRESS = {
    "АТ-4863": "окно + гребёнка",
    "АТ-4892": "гребёнка",
    "АТ-7262": "окно",
    "АТ-7314": "окно",
    "ЮП-137": "окно + гребёнка",
    "ЮП-2900": "окно",
    "ЮП-3485": "окно + гребёнка",
    "ЮП-460": "окно + гребёнка",
}

# Пометки, которых нет в данных: решение заказчика или открытый вопрос.
NOTES = {
    "АТ-4863": "В каталоге Excel сырьевая 2700, в БД 2700 — единственный из восьми без расхождения.",
    "АТ-4892": "В каталоге Excel 2700, в БД 2780. 2780 не подтверждён ни каталогом, ни планом.",
    "АТ-7262": "В каталоге Excel 2700, в БД 2780. 2780 не подтверждён ни каталогом, ни планом.",
    "АТ-7314": "В каталоге Excel 2700, в БД 2750. От этой карточки скопированы длины `ЮП-3284`.",
    "ЮП-137": "В каталоге Excel 2700, в БД 2750.",
    "ЮП-2900": "В каталоге Excel 2700, в БД 2780. 2780 не подтверждён ни каталогом, ни планом.",
    "ЮП-3485": "В каталоге Excel 2700, в БД 2750. Новый профиль из КПЗ.",
    "ЮП-460": (
        "В каталоге Excel 2700. План производства повторяет: «Сырьё фактически пришло "
        "на КТМ 2,75 м, использовать его. Длина после упаковки должна быть 2,7»."
    ),
    "220": "Ожидается 2550 (как у `120`/`140`), но подтверждения в 1С нет.",
    "2212": "Основная 2500 при наличии 2700. Возможно, 2,5 м — намеренно ходовой размер. Сырьевая 2750 — ожидается 2550, подтверждения в 1С нет.",
    "ALS798": "В каталоге Excel артикула нет, источник 2750 не найден.",
    "ЮП-2652": "В каталоге Excel 2500/2750 — почему не 2550, не выяснено.",
    "ЮП-3178": "Стык Т-образный, укороченная ножка 14 мм. Длин нет, источника нет.",
    "ЮП-3457": "Длин нет, ни алиасов, ни источника.",
    "ЮП-009": (
        "Основная 3000 уже стоит. Сырьевая на этой строке: в БД 3080, у канона `У1515` — "
        "3050, в каталоге Excel — 3000."
    ),
    "120": "Основная 2500 при наличии 2700. Возможно, 2,5 м — намеренно ходовой размер.",
    "140": "Основная 2500 при наличии 2700. Возможно, 2,5 м — намеренно ходовой размер.",
    "ЮП-1875": "Основная 2500 при наличии 2700. Решение по каждому не принято.",
    "ЮП-1880": "Основная 2500 при наличии 2700. Решение по каждому не принято.",
    "ЮП-2256": "Основная 2500 при наличии 2700. Решение по каждому не принято.",
    "ЮП-003": "Основная 2700 при наличии 3000. Решение по каждому не принято.",
    "ЮП-004": "Основная 2700 при наличии 3000. Решение по каждому не принято.",
    "ЮП-2397": "Основная 2700 при наличии 3000. Решение по каждому не принято.",
    "ЮП-2974": "Основная 2700 при наличии 3000. Решение по каждому не принято.",
}

# Предложения по спорным алиасам (не применены): что поставить в сырьевую.
SUGGESTED = {
    ("10", "ЮП-1767"): "2780 — у `ЮП-1767` свой чертёж",
    ("381", "ЮП-2900"): "2700 — `ЮП-2900` идёт по прессу «окно»",
    ("ALS1103", "ЮП-3773"): "2550 — у `ALS1103` свой чертёж",
    ("АТ-4892", "ЮП-3077"): "2700 — `АТ-4892` идёт по прессу «гребёнка»",
    ("ЮП-137", "480"): "2700 — `ЮП-137` идёт по прессу",
    ("АТ-7314", "ЮП-3284"): "2700 — пресс, копия",
    ("Кр.труба 16мм", "ЮП-2972"): "3080 — у `ЮП-2972` свой чертёж",
    ("382", "ЮП-2976"): "2580 — у `ЮП-2976` свой чертёж",
    ("У1515", "ЮП-009"): "3050 — в реестре `ЮП-009` дубль `У1515`",
}


# ─── Мелочи разметки ─────────────────────────────────────────────────────────


def _fmt(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if number == int(number):
        return f"{int(number):,}".replace(",", " ")
    text = f"{number:.2f}".rstrip("0").rstrip(".")
    integral, _, frac = text.partition(".")
    return f"{int(integral):,}".replace(",", " ") + (f",{frac}" if frac else "")


def _gauge(text: str) -> str:
    """Габарит из реестра: `26.8×11.1` → `26,8×11,1`."""
    return re.sub(r"(\d)\.(\d)", r"\1,\2", text)


def _search(*parts: str) -> str:
    return html.escape(" ".join(part for part in parts if part).lower(), quote=True)


def _dims(register: dict[str, dict], perimeters: dict[str, dict]) -> dict[str, dict]:
    """Периметр и габарит по артикулу: живое значение прода + аудит реестра.

    Периметр и ширина нужны на каждой карточке: по ним считают площадь окраски
    и норму подвеса, и без них спор о длине не читается.
    """
    result: dict[str, dict] = {}
    for sku in {*register, *perimeters}:
        row = register.get(sku) or {}
        live = perimeters.get(sku) or {}
        result[sku] = {
            "perimeter": _num(live.get("perimeter_mm")) or _num(row.get("perimeter_mm")),
            "gauge": (row.get("linear_best") or "").strip()
            or (live.get("mount_width_mm") or row.get("mount_width_mm") or "").strip(),
            "source": (row.get("perimeter_source") or "").strip(),
        }
    return result


def _dims_line(sku: str, dims: dict[str, dict]) -> str:
    """Одна строка «Периметр / Габарит» — чтобы цифры были видны сразу."""
    item = dims.get(sku) or {}
    perimeter = item.get("perimeter")
    perimeter_text = _fmt(perimeter) if perimeter is not None else "—"
    gauge = item.get("gauge") or "—"
    return (
        '<div class="dims">'
        f"<span>Периметр, мм <b>{perimeter_text}</b></span>"
        f"<span>Габарит, мм <b>{html.escape(_gauge(gauge))}</b></span>"
        "</div>"
    )


def _inline(text: str) -> str:
    """Экранировать и подсветить `код` — тот же приём, что в остальных обзорах."""
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", html.escape(text))


def _table(rows: list[dict], compact: bool = False) -> str:
    if not rows:
        return '<div class="note">Строк длин нет: артикул без размеров.</div>'
    shown = [row for row in rows if row.get("is_primary") or row.get("raw_length_mm")] if compact else rows
    body = "".join(
        "<tr>"
        f'<td class="code">{_fmt(row.get("length_mm"))}</td>'
        f'<td class="code">{_fmt(row.get("raw_length_mm")) if row.get("raw_length_mm") else "—"}</td>'
        f'<td>{"да" if row.get("is_primary") else ""}</td>'
        "</tr>"
        for row in shown
    )
    return (
        "<table><thead><tr><th>Длина, мм</th><th>Сырьевая, мм</th><th>Основная</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def _pic(sku: str, product: dict, truth_row: dict, cache: dict[str, str | None]) -> str:
    """Превью чертежа, а без него — фото; ссылка ведёт на полный файл."""
    kind = truth_row.get("kind") or "none"
    rel = product.get("drawing_full")
    if not rel and kind == "drawing":
        # До миграции 087 чертёж лежит в слоте фото — показываем его так же.
        rel = product.get("photo_full") or product.get("photo_thumb")
    if not rel:
        rel = product.get("photo_thumb") or product.get("photo_full")
    href = common.full_href(rel)
    preview = common.thumb_data_uri(rel, cache)
    label = common.KIND_LABELS.get(kind, "изображение")
    if href:
        return (
            f'<a class="pic" href="{href}" target="_blank" title="{html.escape(label)} — открыть файл">'
            f'<img loading="lazy" src="{preview or href}" alt="{html.escape(sku)} — {html.escape(label)}"></a>'
        )
    if preview:
        return (
            f'<div class="pic"><img loading="lazy" src="{preview}" '
            f'alt="{html.escape(sku)} — {html.escape(label)}"></div>'
        )
    return f'<div class="pic"><span class="empty">{html.escape(label)}: файла нет</span></div>'


def _card(
    sku: str,
    by_sku: dict[str, dict],
    lengths: dict[str, list[dict]],
    truth: dict[str, dict],
    thumbs: dict[str, str | None],
    dims: dict[str, dict],
    tags: str,
    note: str = "",
) -> str:
    product = by_sku.get(sku) or {}
    rows = lengths.get(sku) or []
    name = product.get("name") or "—"
    note_html = f'<div class="note">{_inline(note)}</div>' if note else ""
    return f"""<article class="card" data-filterable data-tags="{tags}" data-search="{_search(sku, name)}">
  <div class="body">
    {_pic(sku, product, truth.get(sku, {}), thumbs)}
    <div class="sku">{html.escape(sku)}</div>
    <div class="name">{html.escape(name)}</div>
    {_dims_line(sku, dims)}
    {_table(rows)}
    {note_html}
  </div>
</article>"""


# ─── Блоки вопросов ──────────────────────────────────────────────────────────


def _alias_questions(products: list[dict], lengths: dict[str, list[dict]]) -> list[dict]:
    """Группы алиасов, где сырьевая на основную длину расходится.

    Спор — это и разные значения (2750 у одного, 2780 у другого), и «у одного
    записана, у другого нет». Одинаковые значения спором не считаются: там
    нечего решать, даже если длина не совпадает с каталогом (это блок «пресс»).
    """
    result: list[dict] = []
    for group in aliases_mod.db_groups(products):
        by_length: dict[float, dict[str, float | None]] = defaultdict(dict)
        for sku in group:
            for row in lengths.get(sku, []):
                if not row.get("is_primary"):
                    continue
                by_length[row["length_mm"]][sku] = row.get("raw_length_mm")
        conflicts: dict[float, dict[str, float | None]] = {}
        for length, raws in by_length.items():
            if len(raws) < 2:
                continue
            non_null = {raw for raw in raws.values() if raw is not None}
            if len(non_null) > 1 or (non_null and None in raws.values()):
                conflicts[length] = dict(raws)
        if conflicts:
            result.append({"skus": group, "conflicts": conflicts})
    return result


def _gap_questions(lengths: dict[str, list[dict]]) -> list[str]:
    """Артикулы, где сырьевая длиннее нормальной ровно на `GAP_MM`."""
    result: list[str] = []
    for sku, rows in lengths.items():
        for row in rows:
            raw = row.get("raw_length_mm")
            if raw is not None and int(raw) - int(row["length_mm"]) == GAP_MM:
                result.append(sku)
                break
    return sorted(result)


def _no_lengths(products: list[dict], lengths: dict[str, list[dict]]) -> list[str]:
    return sorted(
        product["sku"]
        for product in products
        if product.get("dimension_state") == "length" and not lengths.get(product["sku"])
    )


def _primary_questions(products: list[dict], lengths: dict[str, list[dict]]) -> list[str]:
    """Основная короче максимальной — выбор, а не ошибка, но требует решения."""
    result: list[str] = []
    for product in products:
        rows = lengths.get(product["sku"]) or []
        primary = [row["length_mm"] for row in rows if row.get("is_primary")]
        if not primary:
            continue
        if max(primary) < max(row["length_mm"] for row in rows):
            result.append(product["sku"])
    return sorted(result)


def _suggest(skus: list[str]) -> str:
    for pair in (tuple(skus), tuple(reversed(skus))):
        if pair in SUGGESTED:
            return SUGGESTED[pair]
    return ""


# ─── Периметры и площади ─────────────────────────────────────────────────────


def _num(value) -> float | None:
    try:
        return round(float(str(value).replace(",", ".")), 3)
    except (TypeError, ValueError):
        return None


def _confidence(row: dict) -> int:
    value = _num(row.get("overall_confidence"))
    return int(value) if value is not None else 0


def _dimension_confidence(row: dict) -> int:
    value = _num(row.get("dimension_confidence"))
    return int(value) if value is not None else 0


def _claims(row: dict) -> list[str]:
    """Открытые утверждения: именно они и есть «почему не уверены»."""
    try:
        claims = json.loads(row.get("open_claims") or "[]")
    except json.JSONDecodeError:
        return []
    return [
        f"{claim.get('claim', '')} — {claim.get('evidence', '')}".strip(" —")
        for claim in claims
        if claim.get("verdict") == "open"
    ]


def _human_note(text: str) -> str:
    """Технический текст реестра — по-русски: `db 39.34 / archive 39.34`.

    Реестр пишется машинно, а страницу читает человек: «архива нет, в БД пусто»
    понятнее, чем `no archive / db empty`.
    """
    result = text.strip()
    if not result:
        return ""
    for pattern, repl in (
        (r"\bno archive\b", "архива нет"),
        (r"\bdb empty\b", "в БД пусто"),
        (r"\bdb ([0-9.,]+)", r"в БД \1"),
        (r"\barchive ([0-9.,]+)", r"архив \1"),
        (r"\bposter ([0-9.,]+)", r"плакат \1"),
    ):
        result = re.sub(pattern, repl, result)
    result = re.sub(r"(\d)\.(\d)", r"\1,\2", result)
    return result.replace(" / ", ", ")


def _distinct(parts: list[str]) -> list[str]:
    """Убрать повторы: `notes` и `audit_note` часто говорят одно и то же."""
    kept: list[str] = []
    for part in parts:
        text = part.strip()
        if not text:
            continue
        low = text.lower()
        if any(low in other.lower() or other.lower() in low for other in kept):
            continue
        kept.append(text)
    return kept


def _why(row: dict, notes: list[str]) -> str:
    """Причина, по которой размеру нельзя верить на 100 %."""
    parts = _distinct(notes)
    claims = _claims(row)
    if claims:
        parts.append("открыто: " + "; ".join(claims))
    return " · ".join(parts)


def _is_weak(row: dict) -> bool:
    """Артикул попадает в блок, если хоть одна опора не 100 %."""
    return (
        _dimension_confidence(row) < 100
        or (row.get("overall_status") or "") != "confirmed"
        or (row.get("perimeter_source") or "") in WEAK_SOURCES
        or (row.get("dimension_status") or "") in WEAK_STATUSES
    )


def _perimeter_questions(
    register: dict[str, dict],
    perimeters: dict[str, dict],
    lengths: dict[str, list[dict]],
) -> list[dict]:
    """Периметр, габарит и площадь с причиной, почему им не 100 %."""
    result: list[dict] = []
    for sku, row in register.items():
        if not _is_weak(row):
            continue
        live = perimeters.get(sku) or {}
        perimeter = _num(live.get("perimeter_mm")) or _num(row.get("perimeter_mm"))
        archive = _num(row.get("perimeter_archive"))
        poster = _num(row.get("perimeter_poster"))
        primary = next((item for item in lengths.get(sku, []) if item.get("is_primary")), None)
        length = None
        if primary:
            length = _num(primary.get("raw_length_mm")) or _num(primary.get("length_mm"))
        area = perimeter * length / 1_000_000 if perimeter and length else None
        notes = [
            _human_note(row.get("dimension_note") or ""),
            (row.get("audit_note") or "").strip(),
            (row.get("notes") or "").strip(),
        ]
        if perimeter is not None and _num(row.get("perimeter_mm")) not in (None, perimeter):
            notes.append(
                f"в реестре {_fmt(row.get('perimeter_mm'))}, в карточке прода {_fmt(perimeter)}"
            )
        result.append(
            {
                "sku": sku,
                "row": row,
                "perimeter": perimeter,
                "archive": archive,
                "poster": poster,
                "best": _num(row.get("perimeter_best")),
                "source": (row.get("perimeter_source") or "—").strip(),
                "width": (live.get("mount_width_mm") or row.get("mount_width_mm") or "").strip(),
                "linear": (row.get("linear_best") or "").strip(),
                "length": length,
                "area": area,
                "why": _why(row, notes),
                "no_support": (row.get("perimeter_source") or "—") in WEAK_SOURCES
                or (row.get("dimension_status") or "") in WEAK_STATUSES,
            }
        )
    result.sort(key=lambda item: (_confidence(item["row"]), item["sku"]))
    return result


def _alias_card(
    group: dict,
    by_sku: dict[str, dict],
    lengths: dict[str, list[dict]],
    truth: dict[str, dict],
    thumbs: dict[str, str | None],
    dims: dict[str, dict],
) -> str:
    skus = group["skus"]
    names = " / ".join((by_sku.get(sku) or {}).get("name") or "—" for sku in skus)
    members = "".join(
        f'<div class="member">{_pic(sku, by_sku.get(sku) or {}, truth.get(sku, {}), thumbs)}'
        f'<div class="sku">{html.escape(sku)}</div>'
        f'<div class="name">{html.escape((by_sku.get(sku) or {}).get("name") or "—")}</div>'
        f"{_dims_line(sku, dims)}"
        f"{_table(lengths.get(sku) or [], compact=True)}</div>"
        for sku in skus
    )
    diff = []
    for length, raws in sorted(group["conflicts"].items()):
        values = sorted({raw for raw in raws.values() if raw is not None})
        parts = "; ".join(
            f"{_fmt(raw)} — " + ", ".join(f"`{sku}`" for sku, own in sorted(raws.items()) if own == raw)
            for raw in values
        )
        missing = [sku for sku, raw in sorted(raws.items()) if raw is None]
        if missing:
            parts += "; " + ", ".join(f"`{sku}`" for sku in missing) + " — сырьевая не записана"
        diff.append(f"нормальная {_fmt(length)}: {parts}")
    note = "Сырьевая расходится внутри алиасов — " + "; ".join(diff) + "."
    suggestion = _suggest(skus)
    if suggestion:
        note += f" Предложение (не применено): {suggestion}."
    else:
        note += " Документального подтверждения нет: чертежи сырьевую не показывают."
    return f"""<article class="card" data-filterable data-tags="aliases" data-search="{_search(" ".join(skus), names)}">
  <div class="body">
    <div class="sku">{html.escape(" ↔ ".join(skus))}</div>
    <div class="name">{html.escape(names)}</div>
    <div class="members">{members}</div>
    <div class="note">{_inline(note)}</div>
  </div>
</article>"""


def _perimeter_card(
    item: dict,
    by_sku: dict[str, dict],
    truth: dict[str, dict],
    thumbs: dict[str, str | None],
) -> str:
    sku = item["sku"]
    row = item["row"]
    product = by_sku.get(sku) or {}
    name = product.get("name") or row.get("name") or "—"
    source = item["source"]
    src_class = {"чертёж": "drawing", "плакат": "plakat"}.get(source, "none")
    source_label = "нет опоры" if source in WEAK_SOURCES else source
    conf = _confidence(row)
    dim_conf = _dimension_confidence(row)
    status = row.get("overall_status") or "—"
    conf_class = "problem" if conf < 60 else ("plakat" if conf < 100 else "drawing")
    perim = _fmt(item["perimeter"]) if item["perimeter"] is not None else "—"
    extra = []
    if item["archive"] is not None:
        extra.append(f"архив {_fmt(item['archive'])}")
    if item["poster"] is not None:
        extra.append(f"плакат {_fmt(item['poster'])}")
    perim_cell = perim + (f" ({'; '.join(extra)})" if extra else "")
    area = f"{item['area']:.3f}".replace(".", ",") + " м²" if item["area"] else "не считается"
    length = _fmt(item["length"]) if item["length"] else "—"
    gauge = item["linear"] or item["width"] or "—"
    tags = "perimeter" + (" nosupport" if item["no_support"] else "")
    why = item["why"] or "причина в источнике не записана"
    return f"""<article class="card" data-filterable data-tags="{tags}"
 data-search="{_search(sku, name, source, status)}">
  <div class="body">
    {_pic(sku, product, truth.get(sku, {}), thumbs)}
    <div class="sku">{html.escape(sku)}</div>
    <div class="name">{html.escape(name)}</div>
    <table><thead><tr><th>Периметр</th><th>Габарит</th><th>Площадь 1 шт</th></tr></thead>
    <tbody><tr><td class="code">{perim_cell}</td><td class="code">{html.escape(_gauge(gauge))}</td>
    <td class="code">{area}{f" · {length} мм" if item["area"] else f" при {length}"}</td></tr></tbody></table>
    <div class="badges">
      <span class="b {src_class}">источник: {html.escape(source_label)}</span>
      <span class="b {conf_class}">размер {dim_conf} %</span>
      <span class="b {conf_class}">уверенность {conf} %</span>
      <span class="b none">{html.escape(status)}</span>
    </div>
    <div class="note"><b>Почему не 100:</b> {_inline(why)}</div>
  </div>
</article>"""


def _section(block_id: str, title: str, intro: str, close: str, cards: list[str], empty: str) -> str:
    body = "".join(cards) if cards else f'<div class="ok">{_inline(empty)}</div>'
    return f"""<section id="{block_id}">
  <div class="section">{_inline(title)}</div>
  <div class="hint">{_inline(intro)}</div>
  <div class="grid">{body}</div>
  <div class="hint">Чтобы закрыть: {_inline(close)}</div>
</section>"""


# ─── Сборка страницы ─────────────────────────────────────────────────────────


def analyze(
    products: list[dict],
    truth: dict[str, dict],
    length_rows: list[dict],
    register: dict[str, dict] | None = None,
    perimeters: dict[str, dict] | None = None,
) -> dict:
    register = register or {}
    perimeters = perimeters or {}
    by_sku = {product["sku"]: product for product in products}
    lengths: dict[str, list[dict]] = defaultdict(list)
    for row in length_rows:
        lengths[row["sku"]].append(row)
    for rows in lengths.values():
        rows.sort(key=lambda item: item["length_mm"])

    thumbs: dict[str, str | None] = {}
    dims = _dims(register, perimeters)

    aliases = _alias_questions(products, lengths)
    gap = _gap_questions(lengths)
    no_lengths = _no_lengths(products, lengths)
    primary = _primary_questions(products, lengths)
    press = [sku for sku in PRESS if sku in by_sku]
    jup009 = ["ЮП-009"] if "ЮП-009" in by_sku else []

    alias_cards = [_alias_card(group, by_sku, lengths, truth, thumbs, dims) for group in aliases]
    press_cards = [
        _card(sku, by_sku, lengths, truth, thumbs, dims, "press", f"{PRESS[sku]}. {NOTES.get(sku, '')}".strip())
        for sku in press
    ]
    gap_cards = [_card(sku, by_sku, lengths, truth, thumbs, dims, "gap", NOTES.get(sku, "")) for sku in gap]
    empty_cards = [
        _card(sku, by_sku, lengths, truth, thumbs, dims, "nolens", NOTES.get(sku, "")) for sku in no_lengths
    ]
    primary_cards = [
        _card(sku, by_sku, lengths, truth, thumbs, dims, "primary", NOTES.get(sku, "")) for sku in primary
    ]
    jup009_cards = [
        _card(sku, by_sku, lengths, truth, thumbs, dims, "jup009", NOTES.get(sku, "")) for sku in jup009
    ]
    perimeter_items = _perimeter_questions(register, perimeters, lengths)
    perimeter_cards = [
        _perimeter_card(item, by_sku, truth, thumbs) for item in perimeter_items
    ]
    no_support = sum(1 for item in perimeter_items if item["no_support"])

    blocks = [
        (
            "aliases",
            "Сырьевые длины алиасов",
            f"Алиас — один товар под двумя кодами, значит и сырьевая у него одна. "
            f"Таких групп {len(aliases)}: в каждой сырьевая на основную длину либо "
            f"разная, либо записана только у одной стороны.",
            "закупочный или внешний документ по сырью: тогда либо выравниваем, "
            "либо разъединяем алиасы с записью в примечании.",
            alias_cards,
            "Групп с разной сырьевой нет.",
        ),
        (
            "press",
            "Пресс «окно» / «гребёнка»",
            f"{len(press)} профилей, которые идут по прессу. В каталоге Excel у всех "
            f"нормальная длина 2700, но в живом проде сырьевая 2750/2780.",
            "документ закупки по 2780 и решение, что считать истиной — каталог или "
            "факт поставки. Данные не тронуты: оба чтения записаны.",
            press_cards,
            "Пресс-профилей из списка в каталоге нет.",
        ),
        (
            "gap",
            "Зазор 250 мм",
            f"Нормальная 2500 при сырьевой 2750: хлыст 2,7 м. У `120` и `140` это уже "
            f"исправлено на 2550, здесь осталось {len(gap)} артикула.",
            "строка 1С или накладная с сырьевой длиной. Ожидаемо 2550, но без бумаги "
            "не меняем.",
            gap_cards,
            "Артикулов с таким зазором не осталось.",
        ),
        (
            "nolens",
            "Без длин",
            f"{len(no_lengths)} артикула с размерностью «длина», но без единой строки "
            f"длин: их нельзя ни спланировать, ни отрезать.",
            "решение по длине или удаление из каталога.",
            empty_cards,
            "У всех артикулов с размерностью «длина» длины есть.",
        ),
        (
            "jup009",
            "`ЮП-009` — сырьевая на 3000",
            "Основная 3000 уже стоит. Открыт вопрос, какой хлыст под неё идёт: "
            "в БД 3080, у канона `У1515` — 3050, в каталоге Excel — 3000.",
            "какой хлыст реально используется.",
            jup009_cards,
            "Артикула `ЮП-009` в каталоге нет.",
        ),
        (
            "primary",
            "Основная не максимальная",
            f"{len(primary)} артикулов, у которых основная короче максимальной длины. "
            "Это может быть намеренный ходовой размер, но решение не записано.",
            "решение по каждому: 2,5 м или 2,7 м основная.",
            primary_cards,
            "У всех артикулов основная — максимальная длина.",
        ),
        (
            "perimeter",
            "Периметры и площади",
            f"{len(perimeter_items)} артикулов, где периметру, габариту или площади "
            f"нельзя верить на 100 %: у {no_support} из них опоры нет вовсе — "
            f"источник «—», плакат (а плакат — не измерение) или размер только из БД. "
            f"Уверенность и причина — из реестра профилей.",
            "чертёж с периметром в штампе или акт замера. Пока опоры нет, площадь "
            "окраски и норма подвеса считаются по этим цифрам — их и правим первыми.",
            perimeter_cards,
            "Артикулов с уверенностью ниже 100 % нет.",
        ),
    ]

    body = "\n".join(_section(*block) for block in blocks)
    cards = sum(len(block[4]) for block in blocks)
    return {
        "blocks": blocks,
        "body": body,
        "stats": {
            "file": PAGE,
            "aliases": len(aliases),
            "press": len(press),
            "gap": len(gap),
            "no_lengths": len(no_lengths),
            "primary": len(primary),
            "perimeter": len(perimeter_items),
            "no_support": no_support,
            "cards": cards,
        },
    }


def problems(data: dict) -> list[dict]:
    """Пустая страница — повод проверить источник: «нет данных» и «нет вопросов»
    выглядят одинаково, а это разные вещи."""
    if not data["stats"]["cards"]:
        return [
            {
                "key": "lengths-open-questions",
                "kind": "пустая страница",
                "text": "ни одного артикула: проверь прод-БД и product_lengths",
            }
        ]
    return []


def render(data: dict) -> str:
    stats = data["stats"]
    buttons = [
        ("all", "всё"),
        ("aliases", f"алиасы ({stats['aliases']})"),
        ("press", f"пресс ({stats['press']})"),
        ("gap", f"зазор 250 ({stats['gap']})"),
        ("nolens", f"без длин ({stats['no_lengths']})"),
        ("jup009", "ЮП-009"),
        ("primary", f"основная ({stats['primary']})"),
        ("perimeter", f"периметр ({stats['perimeter']})"),
        ("nosupport", f"без опоры ({stats['no_support']})"),
    ]
    chips = "".join(
        (
            template.chip("групп алиасов", stats["aliases"]),
            template.chip("пресс-профилей", stats["press"]),
            template.chip("зазор 250", stats["gap"]),
            template.chip("без длин", stats["no_lengths"]),
            template.chip("основная не максимальная", stats["primary"]),
            template.chip("периметр/площадь не 100 %", stats["perimeter"]),
            template.chip("без опоры", stats["no_support"]),
        )
    )
    body = f"""
<div class="sum">{chips}</div>
<div class="hint">Страница показывает артикул, его чертёж, все его длины (нормальную,
сырьевую, основную) и периметр с площадью. Ничего не меняет — это витрина для
решения. Что уже решено и применено — в журнале
<span class="mono">docs/catalog/prod-changes.md</span> и в change-set'ах; здесь
только то, что ждёт ответа. Плакат — картинка, а не измерение (ADR-0078): там,
где периметр с него, опоры нет.</div>
{template.filters("артикул, имя или метка группы", buttons, stats["cards"])}
{data["body"]}
"""
    return template.page(TITLE, f"Сгенерировано {template.stamp()}", body, template.FILTER_JS)


def write(out: Path, data: dict) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    (out / PAGE).write_text(render(data), encoding="utf-8")
    return data["stats"]
