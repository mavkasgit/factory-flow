"""Стартовая страница обзоров: ссылки и сводка по источникам."""

from __future__ import annotations

import html
from pathlib import Path

from . import template

PAGE = "index.html"


def render(
    visual_stats: dict,
    skipped_stats: dict,
    alias_stats: dict | None = None,
    lengths_stats: dict | None = None,
    drawings_stats: dict | None = None,
) -> str:
    alias_stats = alias_stats or {}
    lengths_stats = lengths_stats or {}
    drawings_stats = drawings_stats or {}
    kinds = visual_stats.get("kinds", {})
    body = f"""
<div class="sum">
  {template.chip("артикулов", visual_stats.get("articles", 0))}
  {template.chip("чертежей", kinds.get("drawing", 0))}
  {template.chip("плакатов", kinds.get("plakat", 0))}
  {template.chip("без изображения", kinds.get("none", 0))}
  {template.chip("расхождений", visual_stats.get("problems", 0))}
  {template.chip("спорных источников чертежа", drawings_stats.get("sources", 0))}
  {template.chip("групп алиасов", alias_stats.get("groups", 0))}
  {template.chip("конфликтов периметра", alias_stats.get("conflicts", 0))}
  {template.chip("нерешённых пунктов", lengths_stats.get("blocks", 0))}
  {template.chip("решений о пропуске", skipped_stats.get("records", 0))}
  {template.chip("замечаний к реестру", skipped_stats.get("problems", 0))}
</div>
<div class="grid" style="grid-template-columns:repeat(auto-fill,minmax(420px,1fr))">
  <article class="card"><div class="body" style="padding:16px">
    <div class="sku">Изображения каталога</div>
    <div class="note">Что на картинке — чертёж, плакат или фото; какие взяты
    у алиаса; у кого изображения нет и с чего начинать съёмку.</div>
    <div class="links"><a href="{visual_stats.get('file', 'visual-review.html')}">открыть</a></div>
  </div></article>
  <article class="card"><div class="body" style="padding:16px">
    <div class="sku">Чертежи: решения по источникам</div>
    <div class="note">Где архивный чертёж нельзя поставить в слот: старое издание,
    чужой артикул или спецификация вместо чертежа. Файл, sha256, расхождение
    с карточкой и чего не хватает.</div>
    <div class="links"><a href="{drawings_stats.get('file', 'drawings-review.html')}">открыть</a></div>
  </div></article>
  <article class="card"><div class="body" style="padding:16px">
    <div class="sku">Спорные алиасы и чертежи</div>
    <div class="note">Где алиасы расходятся по периметру, где чертёж взят у
    соседа, где его нет и где документы говорят не то, что БД. Витрина для
    решения, а не проверка.</div>
    <div class="links"><a href="{alias_stats.get('file', 'alias-review.html')}">открыть</a></div>
  </div></article>
  <article class="card"><div class="body" style="padding:16px">
    <div class="sku">Нерешённые вопросы</div>
    <div class="note">Артикул, чертёж, все длины и периметр с площадью: где сырьевая
    расходится у алиасов, где хлыст 2,75 м при норме 2,5, у кого длин нет и где
    периметру нельзя верить на 100 % — с причиной.</div>
    <div class="links"><a href="{lengths_stats.get('file', 'lengths-open-questions.html')}">открыть</a></div>
  </div></article>
  <article class="card"><div class="body" style="padding:16px">
    <div class="sku">Реестр исключений ОСВ</div>
    <div class="note">Что решено не импортировать: химия, плёнки, крепёж,
    покупные рейки и панели, новые артикулы. Проверка, что реестр не перекрывает
    каталог.</div>
    <div class="links"><a href="{skipped_stats.get('file', 'skipped-review.html')}">открыть</a></div>
  </div></article>
</div>
<div class="hint">Источник реестра: <span class="mono">{html.escape(skipped_stats.get('source', '—'))}</span></div>
"""
    return template.page("Каталог: обзоры для приёмки", f"Сгенерировано {template.stamp()}", body)


def write(
    out: Path,
    visual_stats: dict,
    skipped_stats: dict,
    alias_stats: dict | None = None,
    lengths_stats: dict | None = None,
    drawings_stats: dict | None = None,
) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    path = out / PAGE
    path.write_text(
        render(visual_stats, skipped_stats, alias_stats, lengths_stats, drawings_stats),
        encoding="utf-8",
    )
    return path
