#!/usr/bin/env python
"""Собрать HTML-обзоры каталога и стартовую страницу (#463, #464).

  python scripts/build-catalog-reviews.py            # всё в data/reviews/
  python scripts/build-catalog-reviews.py --check    # только проверки, exit 1
  python scripts/build-catalog-reviews.py --only=visual|skipped|aliases|lengths

Страницы собираются из источников: `docs/catalog/visual-truth.csv`, прод-БД,
storage, реестр исключений (таблица или сид), граф алиасов и `open-questions.md`
change-set'ов. Это артефакт, а не документ: меняется источник — страница
пересобирается, руками HTML не правят.

Отдельные страницы: `build-visual-review.py`, `build-skipped-review.py`,
`build-alias-review.py`, `build-lengths-review.py`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from reviews import aliases as aliases_page
from reviews import cli, common, index, template, visual
from reviews import drawings as drawings_page
from reviews import lengths as lengths_page
from reviews import skipped as skipped_page

CHOICES = ("all", "visual", "drawings", "skipped", "aliases", "lengths")


def filter_found(page: str, markup: str) -> list[dict]:
    """Кнопки фильтров сходятся с тегами карточек — на собранной странице.

    Проверка данных этого не видит: кнопка берёт число из статистики, а карточка
    получает тег в шаблоне, и разъехаться они могут только в рендере (баг
    2026-12-02: «периметр не подтверждён (58)» прятал раздел целиком).
    """
    return [
        {"key": page, "kind": "фильтр", "text": text}
        for text in template.filter_problems(markup)
    ]


def main() -> int:
    parser = cli.parser(
        "HTML-обзоры каталога: изображения, спорные чертежи, реестр ОСВ, алиасы, нерешённые вопросы"
    )
    parser.add_argument(
        "--only",
        choices=CHOICES,
        default="all",
        help="собрать одну страницу вместо всех",
    )
    args = parser.parse_args()
    want_visual = args.only in ("all", "visual")
    want_drawings = args.only in ("all", "drawings")
    want_skipped = args.only in ("all", "skipped")
    want_aliases = args.only in ("all", "aliases")
    want_lengths = args.only in ("all", "lengths")
    if args.check:
        # Проверка рендера не собирает base64-превью: они стоят секунды PIL, а
        # тегам, кнопкам и цифрам не нужны.
        os.environ["KTM_REVIEWS_NO_THUMBS"] = "1"

    products = common.load_products()
    found: list[dict] = []

    visual_stats: dict = {}
    drawings_stats: dict = {}
    skipped_stats: dict = {}
    alias_stats: dict = {}
    lengths_stats: dict = {}

    truth: dict[str, dict] = {}
    register: dict[str, dict] = {}
    if want_visual or want_aliases or want_lengths:
        truth, duplicates = common.load_truth()
        register = common.load_register()
        if duplicates:
            print(f"! visual-truth.csv: повторяющиеся артикулы — {', '.join(duplicates)}")

    if want_visual:
        visual_found = visual.problems(products, truth, register)
        found.extend(visual_found)
        print(
            f"изображения: артикулов {len(truth)}, расхождений {len(visual_found)}",
        )
        cli.show_problems(visual_found)
        if not args.check:
            visual_stats = visual.write(args.out, products, truth, register, visual_found)
        else:
            markup, _ = visual.render(products, truth, register, visual_found)
            found.extend(filter_found("visual-review", markup))

    if want_drawings:
        rows = drawings_page.load()
        drawings_found = drawings_page.problems(rows, products)
        found.extend(drawings_found)
        if not args.check:
            drawings_stats = drawings_page.write(args.out, rows, drawings_found, products)
        else:
            markup, drawings_stats = drawings_page.render(rows, drawings_found, products)
            found.extend(filter_found("drawings-review", markup))
        print(
            f"чертежи: источников {drawings_stats.get('sources', 0)}, "
            f"артикулов {drawings_stats.get('skus', 0)}, замечаний {len(drawings_found)}"
        )
        cli.show_problems(drawings_found)

    if want_skipped:
        rows, source = common.load_skipped()
        skipped_found = skipped_page.problems(rows, products)
        found.extend(skipped_found)
        print(f"реестр исключений: записей {len(rows)} ({source}), замечаний {len(skipped_found)}")
        cli.show_problems(skipped_found)
        if not args.check:
            skipped_stats = skipped_page.write(args.out, rows, source, products, skipped_found)
        else:
            markup, _ = skipped_page.render(rows, skipped_found, source)
            found.extend(filter_found("skipped-review", markup))

    if want_aliases:
        data = aliases_page.analyze(products, truth, register)
        alias_found = aliases_page.problems(data)
        found.extend(alias_found)
        stats = data["stats"]
        print(
            f"алиасы: групп {stats['groups']}, конфликтов {stats['conflicts']}, "
            f"заимствовано {stats['borrowed']}, без чертежа {stats['no_drawing']}, "
            f"документы ≠ БД {stats['db_split']}, алиас снят {stats['removed']}, "
            f"замечаний {len(alias_found)}"
        )
        cli.show_problems(alias_found)
        if not args.check:
            alias_stats = aliases_page.write(args.out, data)
        else:
            markup = aliases_page.render(data, args.out)
            found.extend(filter_found("alias-review", markup))

    if want_lengths:
        length_data = lengths_page.analyze(
            products,
            truth,
            common.load_length_rows(),
            register,
            common.load_perimeters(),
            common.load_hanger_norms(),
        )
        lengths_found = lengths_page.problems(length_data)
        found.extend(lengths_found)
        stats = length_data["stats"]
        print(
            f"нерешённые вопросы: групп алиасов {stats['aliases']}, "
            f"пресс-профилей {stats['press']}, зазор 250 — {stats['gap']}, "
            f"без длин {stats['no_lengths']}, основная не максимальная {stats['primary']}, "
            f"габарит ≠ карточка {stats['gauge']}, "
            f"периметра нет {stats['perimeter_missing']}, "
            f"периметр не подтверждён {stats['perimeter_weak']} "
            f"(опора не 100 % {stats['no_support']}), "
            f"карточек {stats['cards']}, замечаний {len(lengths_found)}"
        )
        cli.show_problems(lengths_found)
        if not args.check:
            lengths_stats = lengths_page.write(args.out, length_data)

    if args.check:
        return cli.verdict(found)

    if want_visual:
        cli.written(args.out, visual_stats)
    if want_drawings:
        cli.written(args.out, drawings_stats)
    if want_skipped:
        cli.written(args.out, skipped_stats)
    if want_aliases:
        cli.written(args.out, alias_stats)
    if want_lengths:
        cli.written(args.out, lengths_stats)
    if args.only == "all":
        path = index.write(
            args.out, visual_stats, skipped_stats, alias_stats, lengths_stats, drawings_stats
        )
        print(f"  {'index.html':<22} {path.stat().st_size / 1024:8.0f} КБ")
    print(f"готово: {args.out}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
