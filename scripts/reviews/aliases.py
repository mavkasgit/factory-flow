"""Страница «Спорные алиасы и чертежи»: где группа расходится по периметру,
где чертёж взят у алиаса, где его нет и где документы расходятся с БД.

Источники — только файлы репозитория, поэтому страница пересобирается без
изменения каталога:

* `docs/catalog/ktm-profile-register.relations.csv` — граф алиасов (клика по
  транзитивной группе, а не список прямых рёбер БД);
* `docs/catalog/visual-truth.csv` — что на картинке и откуда она взята;
* `docs/catalog/ktm-profile-register.csv` — имена, периметры, `archive_file`,
  открытые вопросы и опровергнутые утверждения;
* `assets/catalog-audit/dimensions/dimensions-reconciled.csv` — сверка
  «БД / архив / плакат»;
* `docs/catalog/ktm-profile-register.meta.json` — ручные заметки об алиасах;
* `docs/catalog/visual-review-decisions.csv` — снятые расхождения размеров;
* прод-БД через `common.load_products()` — слоты `drawing_full`/`photo_full` и
  прямые `aliases` (чтобы показать «в документах есть, в БД нет»).

Страница ничего не правит: это витрина для решения, а не проверка. Поэтому
`problems()` сообщает только о структурных пропусках (нет карточки/разметки), а
не о самих расхождениях — они и есть предмет обсуждения.
"""

from __future__ import annotations

import html
import json
import re
from collections import defaultdict
from itertools import combinations
from pathlib import Path

from . import common, template
from . import decisions as decisions_mod

PAGE = "alias-review.html"
TITLE = "Спорные алиасы и чертежи"
SIBLING = "visual-review.html"
META_PATH = common.DOCS / "ktm-profile-register.meta.json"
RELATIONS_PATH = common.DOCS / "ktm-profile-register.relations.csv"
DIMENSIONS_PATH = (
    common.ROOT / "assets" / "catalog-audit" / "dimensions" / "dimensions-reconciled.csv"
)

# Токен артикула в имени файла: ЮП-2413, ALS917, 4040, ПП47. Числа без букв
# нужны для числовых SKU, но принимаются только если такой SKU реально есть.
PREFIX_RE = re.compile(r"(?:ЮП|АТ|АЛС|ALS|ПП|ПТ|ПС|МС|У|П)-?\d[\w\-]*", re.IGNORECASE)
# Числовой SKU — только как имя файла: КТМ/4040 (…).pdf, КТМ/231_L, а не «10×10»
# и не «10.01.2025»: иначе размеры и даты склеивают чужие группы.
PATH_NUM_RE = re.compile(r"(?:^|[/\\])(\d{2,4})(?=[_\s.(/\\]|$)")
ALIAS_NUM_RE = re.compile(r"алиас\s+(\d{2,4})", re.IGNORECASE)
CANDIDATE_RE = re.compile(
    r"(?:совпадает с|тёзка[^.;]{0,80}?)[\s«\"]*"
    r"([A-Za-zА-Яа-яЁё]{1,5}-?\d[\w\-]*)"
)

CATEGORY_LABELS = {
    "conflict": "конфликт периметра",
    "borrowed": "заимствован",
    "one-drawing": "чертёж у одной стороны",
    "no-drawing": "чертежа нет",
    "db-split": "документы ≠ БД",
    "candidate": "кандидат",
    "removed-alias": "алиас снят",
    "archive-old": "архив снят",
    "ok": "без расхождений",
}


def _num(value) -> float | None:
    try:
        return round(float(str(value).replace(",", ".")), 3)
    except (TypeError, ValueError):
        return None


def _fmt(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:g}".replace(".", ",")


def _sku_key(value: object) -> str:
    """Ключ сравнения: регистр, пробелы и дефис между буквой и цифрой."""
    text = str(value or "").strip().upper().replace("Ё", "Е")
    text = re.sub(r"\s+", "", text)
    return re.sub(r"(?<=[A-ZА-Я])-(?=\d)", "", text)


def _archive_refs(text: str) -> list[str]:
    """Артикулы, на которые ссылается `archive_file` (а не размеры и даты)."""
    if not text:
        return []
    refs = [*PREFIX_RE.findall(text), *PATH_NUM_RE.findall(text), *ALIAS_NUM_RE.findall(text)]
    return list(dict.fromkeys(refs))


POSTER_RE = re.compile(r"плакат|постер|плак\.|poster", re.IGNORECASE)


def _without_poster(text: str) -> str:
    """Убрать из заметки всё, что относится к плакату.

    Плакат — изображение, а не измерение: площадь и периметр с него не читаются
    (решение заказчика). Поэтому в обзоре алиасов плакатные цифры и оговорки не
    показываем вовсе, даже если они остались в аудите как справочное сравнение.
    """
    if not text:
        return ""
    parts = re.split(r"\s*[;|]\s*|\s+/\s+", text)
    kept = [part.strip() for part in parts if part.strip() and not POSTER_RE.search(part)]
    return " / ".join(kept)


def _json_list(raw: str) -> list[dict]:
    try:
        value = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    return value if isinstance(value, list) else []


def _load_dimensions() -> dict[str, dict]:
    if not DIMENSIONS_PATH.is_file():
        return {}
    return {
        row["sku"]: row
        for row in common.read_csv(DIMENSIONS_PATH, delimiter=",")
        if row.get("sku")
    }


def _load_meta() -> dict:
    if not META_PATH.is_file():
        return {}
    with META_PATH.open(encoding="utf-8") as handle:
        return json.load(handle)


def _load_relations() -> list[dict]:
    if not RELATIONS_PATH.is_file():
        return []
    return [
        row
        for row in common.read_csv(RELATIONS_PATH, delimiter=",")
        if row.get("relation") in ("alias_of", "visual_similar")
        and row.get("from_sku")
        and row.get("to_sku")
    ]


def _edge(left: str, right: str, kind: str, source: str, note: str) -> dict:
    a, b = sorted((left, right))
    return {"a": a, "b": b, "kind": kind, "source": source, "note": note}


def _drawing_edges(register: dict[str, dict], by_key: dict[str, str]) -> list[dict]:
    """Связи «архивный чертёж этой карточки относится к другому SKU».

    `archive_file` — единственное машинное место, где заимствование видно:
    `dimension_note` пишет это словами, но поле не структурировано.
    """
    result: list[dict] = []
    for sku, row in register.items():
        archive = row.get("archive_file") or ""
        for token in _archive_refs(archive):
            target = by_key.get(_sku_key(token))
            if target and target != sku:
                result.append(
                    _edge(sku, target, "drawing", "archive_file", f"архивный чертёж: {archive}")
                )
    return result


def _candidate_edges(register: dict[str, dict], by_key: dict[str, str]) -> list[dict]:
    """Связи «похоже на тот же товар, но алиаса нет» из audit_note."""
    result: list[dict] = []
    for sku, row in register.items():
        note = row.get("audit_note") or ""
        for match in CANDIDATE_RE.finditer(note):
            target = by_key.get(_sku_key(match.group(1)))
            if target and target != sku:
                result.append(_edge(sku, target, "candidate", "audit_note", note))
    return result


def _dedupe(edges: list[dict]) -> list[dict]:
    seen = set()
    result = []
    for edge in edges:
        key = (edge["a"], edge["b"], edge["kind"], edge["note"])
        if key in seen:
            continue
        seen.add(key)
        result.append(edge)
    return result


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, item: str) -> str:
        self.parent.setdefault(item, item)
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != item:
            self.parent[item], item = root, self.parent[item]
        return root

    def union(self, left: str, right: str) -> None:
        left_root, right_root = self.find(left), self.find(right)
        if left_root != right_root:
            self.parent[right_root] = left_root


def _db_components(products: list[dict]) -> _UnionFind:
    """Компоненты по `Product.aliases` — то, что видит рантайм."""
    by_key = {_sku_key(product["sku"]): product["sku"] for product in products}
    graph = _UnionFind()
    for product in products:
        graph.find(product["sku"])
        for alias in product.get("aliases") or []:
            target = by_key.get(_sku_key(alias))
            if target:
                graph.union(product["sku"], target)
    return graph


def db_groups(products: list[dict]) -> list[list[str]]:
    """Группы алиасов из БД (без документов и кандидатов), по алфавиту внутри.

    Нужны страницам, которые смотрят на алиас как на один товар: у него должна
    быть одна сырьевая длина, а не две.
    """
    graph = _db_components(products)
    buckets: dict[str, list[str]] = {}
    for product in products:
        buckets.setdefault(graph.find(product["sku"]), []).append(product["sku"])
    return sorted((sorted(members) for members in buckets.values() if len(members) > 1), key=lambda m: m[0])


def _member(sku: str, product: dict, truth_row: dict, register_row: dict, dim_row: dict, decision: dict) -> dict:
    kind = truth_row.get("kind") or "none"
    origin = truth_row.get("origin") or ""
    drawing_rel = product.get("drawing_full")
    if not drawing_rel and kind == "drawing":
        # До миграции 087 чертёж лежал в слоте фото — обзор показывает его так же.
        drawing_rel = product.get("photo_full") or product.get("photo_thumb")
    photo_rel = product.get("photo_full") or product.get("photo_thumb")
    if drawing_rel and drawing_rel == photo_rel:
        photo_rel = None
    p_db = _num(dim_row.get("perimeter_db")) or _num(register_row.get("perimeter_mm"))
    p_arc = _num(dim_row.get("perimeter_archive"))
    if p_arc is None and kind == "drawing":
        match = re.search(r"P\s*=\s*([\d.,]+)", truth_row.get("evidence") or "")
        if match:
            p_arc = _num(match.group(1))
    p_best = _num(dim_row.get("perimeter_best"))
    perimeter_source = (register_row.get("perimeter_source") or "").strip().lower()
    poster_only = perimeter_source in ("плакат", "poster")
    if poster_only:
        # Плакат — не источник площади и периметра: значение, пришедшее с него,
        # в обзоре алиасов не показываем и не считаем подтверждённым.
        p_db = None
    archive_file = dim_row.get("archive_file") or ""
    decision_value = decision.get("decision") or ""
    return {
        "sku": sku,
        "name": product.get("name") or register_row.get("name") or "—",
        "kind": kind,
        "origin": origin,
        "alias_image": origin == "alias",
        "has_drawing": bool(drawing_rel),
        "drawing_rel": drawing_rel,
        "photo_rel": photo_rel,
        "p_db": p_db,
        "p_arc": p_arc,
        "p_best": p_best,
        "poster_only": poster_only,
        "archive_file": archive_file,
        "db_aliases": list(product.get("aliases") or []),
        "evidence": truth_row.get("evidence") or "",
        "dimension_note": dim_row.get("dimension_note") or register_row.get("dimension_note") or "",
        "audit_note": register_row.get("audit_note") or "",
        "open_claims": _json_list(register_row.get("open_claims") or "[]"),
        "refuted": _json_list(register_row.get("refuted") or "[]"),
        "decision": decision_value,
        "decision_note": decision.get("note") or "",
    }


def _group_tags(members: list[dict], edges: list[dict], db_split: bool) -> tuple[list[str], float | None, str]:
    tags: list[str] = []
    p_db = [member["p_db"] for member in members if member["p_db"] is not None]
    p_arc_own = [
        member["p_arc"]
        for member in members
        if member["p_arc"] is not None and member["has_drawing"] and member["decision"] != "dismissed"
    ]
    values = p_db + p_arc_own
    delta = round(max(values) - min(values), 3) if len(values) >= 2 else None
    if delta is not None and delta >= 0.05:
        tags.append("conflict")
    if any(member["alias_image"] for member in members):
        tags.append("borrowed")
    if any(edge["kind"] == "drawing" for edge in edges):
        tags.append("borrowed")
    if all(not member["has_drawing"] for member in members):
        tags.append("no-drawing")
    elif sum(1 for member in members if member["has_drawing"]) == 1:
        tags.append("one-drawing")
    # «Документы ≠ БД» — только когда документы объявляют алиас, а БД его не
    # знает. У снятых алиасов расхождение с БД — это и есть решение, не дефект.
    if db_split and any(edge["kind"] == "alias" for edge in edges):
        tags.append("db-split")
    if any(edge["kind"] == "candidate" for edge in edges):
        tags.append("candidate")
    if any(edge["kind"] == "similar" for edge in edges):
        tags.append("removed-alias")
    if any(
        member["p_arc"] is not None
        and member["p_db"] is not None
        and abs(member["p_arc"] - member["p_db"]) >= 0.05
        and member["decision"] in ("dismissed", "fixed")
        for member in members
    ):
        tags.append("archive-old")
    if not tags:
        tags.append("ok")
    if "conflict" in tags and delta is not None:
        text = f"Δ {_fmt(delta)} мм"
    elif "archive-old" in tags:
        text = "архив снят решением"
    else:
        text = ""
    return sorted(set(tags)), delta, text


def analyze(products: list[dict], truth: dict[str, dict], register: dict[str, dict]) -> dict:
    by_sku = {product["sku"]: product for product in products}
    by_key = {_sku_key(product["sku"]): product["sku"] for product in products}
    dimensions = _load_dimensions()
    meta = _load_meta()
    decisions = decisions_mod.load()

    edges = _dedupe(
        [
            _edge(
                row["from_sku"],
                row["to_sku"],
                "alias" if row.get("relation") == "alias_of" else "similar",
                row.get("source") or "db:aliases",
                row.get("note") or "",
            )
            for row in _load_relations()
        ]
        + _drawing_edges(register, by_key)
        + _candidate_edges(register, by_key)
    )

    graph = _UnionFind()
    for edge in edges:
        graph.union(edge["a"], edge["b"])
    components: dict[str, list[str]] = defaultdict(list)
    for sku in graph.parent:
        components[graph.find(sku)].append(sku)

    db_graph = _db_components(products)
    groups: list[dict] = []
    for members in components.values():
        members = sorted(members)
        if len(members) < 2:
            continue
        group_edges = [edge for edge in edges if edge["a"] in members and edge["b"] in members]
        db_split = len({db_graph.find(sku) for sku in members}) > 1
        views = []
        for sku in members:
            product = by_sku.get(sku)
            if product is None:
                continue
            truth_row = truth.get(sku) or {}
            register_row = register.get(sku) or {}
            dim_row = dimensions.get(sku) or {}
            decision = decisions.get(("dimension", f"{sku}|чертёж")) or {}
            views.append(_member(sku, product, truth_row, register_row, dim_row, decision))
        if len(views) < 2:
            continue
        tags, delta, delta_text = _group_tags(views, group_edges, db_split)
        groups.append(
            {
                "members": views,
                "edges": group_edges,
                "tags": tags,
                "delta": delta,
                "delta_text": delta_text,
                "db_split": db_split,
                "notes": _group_notes(views, group_edges, meta),
            }
        )

    groups.sort(key=lambda group: (0 if "conflict" in group["tags"] else 1, group["members"][0]["sku"]))
    stats = {
        "file": PAGE,
        "groups": len(groups),
        "articles": sum(len(group["members"]) for group in groups),
        "conflicts": sum(1 for group in groups if "conflict" in group["tags"]),
        "borrowed": sum(1 for group in groups if "borrowed" in group["tags"]),
        "one_drawing": sum(1 for group in groups if "one-drawing" in group["tags"]),
        "no_drawing": sum(1 for group in groups if "no-drawing" in group["tags"]),
        "db_split": sum(1 for group in groups if "db-split" in group["tags"]),
        "candidates": sum(1 for group in groups if "candidate" in group["tags"]),
        "removed": sum(1 for group in groups if "removed-alias" in group["tags"]),
        "ok": sum(1 for group in groups if group["tags"] == ["ok"]),
    }
    return {"groups": groups, "stats": stats, "truth": truth, "products": by_sku}


def _group_notes(members: list[dict], edges: list[dict], meta: dict) -> list[str]:
    notes: list[str] = []
    alias_notes = meta.get("alias_notes") or {}
    for left, right in combinations([member["sku"] for member in members], 2):
        note = alias_notes.get(f"{left}|{right}") or alias_notes.get(f"{right}|{left}")
        if note:
            notes.append(f"{left} ↔ {right}: {note}")
    for edge in edges:
        if edge["kind"] == "drawing":
            notes.append(f"{edge['a']}: {edge['note']} относится к {edge['b']}")
        elif edge["kind"] == "candidate":
            notes.append(f"кандидат {edge['a']} ↔ {edge['b']}: {edge['note']}")
        elif edge["kind"] == "similar":
            notes.append(f"{edge['a']} ↔ {edge['b']}: алиас снят — {edge['note']}")
    for member in members:
        if member["poster_only"]:
            continue
        for claim in member["open_claims"]:
            text = claim.get("claim") or ""
            evidence = claim.get("evidence") or ""
            if text:
                notes.append(f"{member['sku']}: открыто — {text}. {evidence}")
        for claim in member["refuted"]:
            text = claim.get("claim") or ""
            evidence = claim.get("evidence") or ""
            if text:
                notes.append(f"{member['sku']}: опровергнуто — {text}. {evidence}")
    seen = set()
    unique = []
    for note in notes:
        note = _without_poster(note)
        if not note or note in seen:
            continue
        seen.add(note)
        unique.append(note)
    return unique


def _thumb(rel: str | None, cache: dict[str, str | None], css: str = "mini") -> str:
    if not rel:
        return '<span class="empty">—</span>'
    uri = common.thumb_data_uri(rel, cache, max_side=260)
    href = common.full_href(rel)
    image = (
        f'<img class="{css}" src="{uri}" alt="" loading="lazy">'
        if uri
        else '<span class="empty">файл не читается</span>'
    )
    if href:
        return f'<a href="{html.escape(href)}" target="_blank" title="{html.escape(rel)}">{image}</a>'
    return image


def _badge(label: str, css: str = "") -> str:
    return f'<span class="b {css}">{html.escape(label)}</span>'


def _member_row(member: dict, cache: dict[str, str | None]) -> str:
    drawing_badge = "—"
    if member["has_drawing"]:
        drawing_badge = _badge("алиас" if member["alias_image"] else "свой", "alias" if member["alias_image"] else "drawing")
    p_bits = [
        f"БД {_fmt(member['p_db'])}",
        f"чертёж {_fmt(member['p_arc'])}",
    ]
    p_text = "<br>".join(html.escape(bit) for bit in p_bits)
    p_decision = _badge(member["decision"], "plakat") if member["decision"] else ""
    aliases = ", ".join(member["db_aliases"]) or "—"
    if member["poster_only"]:
        notes = ["Периметра с чертежа нет — значение не используется."]
    else:
        notes = []
        if member["evidence"]:
            notes.append(_without_poster(member["evidence"]))
        if member["dimension_note"]:
            notes.append(_without_poster(member["dimension_note"]))
        if member["audit_note"]:
            notes.append(_without_poster(member["audit_note"]))
        if member["decision_note"]:
            notes.append(f"решение: {_without_poster(member['decision_note'])}")
        notes = [note for note in notes if note]
    note_html = "".join(f'<div class="note">{html.escape(text)}</div>' for text in notes)
    return f"""
<tr>
  <td class="code">{html.escape(member['sku'])}<div class="note">в БД: {html.escape(aliases)}</div></td>
  <td>{html.escape(member['name'])}</td>
  <td class="code">{p_text}{p_decision}</td>
  <td>{_thumb(member['drawing_rel'], cache)}<div>{drawing_badge}</div>
      <div class="mono">{html.escape(member['drawing_rel'] or '')}</div></td>
  <td>{note_html or '—'}</td>
</tr>
"""


def _group_card(group: dict, cache: dict[str, str | None], index: int) -> str:
    tags = group["tags"]
    skus = " · ".join(member["sku"] for member in group["members"])
    badges = "".join(
        _badge(CATEGORY_LABELS.get(tag, tag), "problem" if tag == "conflict" else "alias" if tag in ("borrowed", "candidate", "db-split") else "plakat" if tag in ("one-drawing", "no-drawing", "archive-old", "removed-alias") else "none")
        for tag in tags
    )
    if group["delta_text"]:
        badges += _badge(group["delta_text"], "problem" if "conflict" in tags else "plakat")
    notes = "".join(f"<li>{html.escape(note)}</li>" for note in group["notes"])
    notes_html = (
        f'<details class="fold"><summary>заметки и решения — {len(group["notes"])}</summary>'
        f'<div class="inner"><ul>{notes}</ul></div></details>'
        if notes
        else ""
    )
    rows = "".join(_member_row(member, cache) for member in group["members"])
    search = " ".join(
        [skus]
        + [member["name"] for member in group["members"]]
        + [_without_poster(member["evidence"]) for member in group["members"]]
        + [_without_poster(note) for note in group["notes"]]
    ).lower()
    return f"""
<article class="group" data-filterable data-tags="{' '.join(tags)}" data-search="{html.escape(search)}">
  <header class="ghead">
    <div class="gtitle"><span class="gindex">#{index}</span> {html.escape(skus)}</div>
    <div class="badges">{badges}</div>
  </header>
  <table>
    <thead><tr><th>Артикул</th><th>Наименование</th><th>Периметр</th>
    <th>Чертёж</th><th>Что записано</th></tr></thead>
    <tbody>{rows}</tbody>
  </table>
  {notes_html}
</article>
"""


def render(data: dict, out: Path) -> str:
    groups = data["groups"]
    stats = data["stats"]
    cache: dict[str, str | None] = {}
    cards = "".join(_group_card(group, cache, index) for index, group in enumerate(groups, 1))
    summary = "".join(
        [
            template.chip("групп", stats["groups"]),
            template.chip("артикулов", stats["articles"]),
            template.chip("конфликт периметра", stats["conflicts"]),
            template.chip("заимствован", stats["borrowed"]),
            template.chip("чертёж у одной стороны", stats["one_drawing"]),
            template.chip("чертежа нет", stats["no_drawing"]),
            template.chip("документы ≠ БД", stats["db_split"]),
            template.chip("кандидаты", stats["candidates"]),
            template.chip("алиас снят", stats["removed"]),
        ]
    )
    buttons = [
        ("all", f"все · {stats['groups']}"),
        ("conflict", f"конфликт · {stats['conflicts']}"),
        ("borrowed", f"заимствован · {stats['borrowed']}"),
        ("one-drawing", f"один чертёж · {stats['one_drawing']}"),
        ("no-drawing", f"без чертежа · {stats['no_drawing']}"),
        ("db-split", f"документы ≠ БД · {stats['db_split']}"),
        ("candidate", f"кандидаты · {stats['candidates']}"),
        ("removed-alias", f"алиас снят · {stats['removed']}"),
        ("ok", f"без расхождений · {stats['ok']}"),
    ]
    notice = (
        f'<div class="warn">Групп с расхождением периметра: <b>{stats["conflicts"]}</b>. '
        "Это не ошибка сборки: страница показывает, где источники говорят разное, "
        "и решение остаётся за человеком.</div>"
        if stats["conflicts"]
        else '<div class="ok">Расхождений периметра в группах нет.</div>'
    )
    body = f"""
<div class="sum">{summary}</div>
{notice}
<div class="hint">
  <b>Как читать.</b> Группа — транзитивное замыкание алиасов, поэтому в ней могут
  оказаться не только прямые рёбра БД, но и «чертёж взят у соседа» и кандидаты
  из аудита. <b>Чертёж</b> — слот <span class="mono">drawing_full</span> или
  разметка <span class="mono">visual-truth.csv</span>; <b>алиас</b> — картинка
  взята у эквивалента. <b>Периметр</b>: только БД и чертёж. С изображений
  площадь и периметр не читаются: в таблице их нет. Если в группе есть свой
  чертёж, его периметр весомее; если чертежа нет — периметр алиаса помечается и
  требует сверки. «Документы ≠ БД» — связь есть в
  <span class="mono">relations.csv</span> или в заметках, но не в
  <span class="mono">Product.aliases</span>: рантайм (склад, план, ОСВ) её не
  видит. «Алиас снят» — визуально похожие, но разные артикулы: связь осталась в
  реестре как решение, а не как действующий алиас.
</div>
<div class="bar">
  <input id="q" type="search" placeholder="поиск: SKU, наименование, заметка">
  {''.join(f'<button data-f="{value}" aria-pressed="{"true" if value == "all" else "false"}">{html.escape(label)}</button>' for value, label in buttons)}
  <span class="chip">показано <b id="shown">{len(groups)}</b> из {len(groups)}</span>
</div>
<div class="groups">{cards}</div>
"""
    subtitle = (
        f'Групп: {stats["groups"]} · артикулов: {stats["articles"]} · '
        f'сгенерировано {template.stamp()} · '
        f'<a class="nav" href="{SIBLING}">изображения каталога →</a>'
    )
    return template.page(TITLE, subtitle, body, template.FILTER_JS)


def problems(data: dict) -> list[dict]:
    """Только структурные пропуски: расхождения — предмет обсуждения, не провал."""
    found: list[dict] = []
    for group in data["groups"]:
        for member in group["members"]:
            if member["sku"] not in data["truth"]:
                found.append(
                    {
                        "key": member["sku"],
                        "kind": "нет разметки",
                        "severity": "warn",
                        "text": "артикул есть в группе алиасов, но строки в visual-truth.csv нет",
                    }
                )
    return found


def write(out: Path, data: dict) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    text = render(data, out)
    (out / PAGE).write_text(text, encoding="utf-8")
    return data["stats"]
