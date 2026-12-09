#!/usr/bin/env python
"""Собрать страницу «Нерешённые вопросы каталога».

  python scripts/build-lengths-review.py            # data/reviews/lengths-open-questions.html
  python scripts/build-lengths-review.py --check    # только проверка источника

Страница — витрина по живым данным прода: артикул, его чертёж и все его длины
(нормальная, сырьевая, основная). Спорные места считаются из БД по правилам,
решения заказчика («пресс», `ЮП-009`) лежат в `scripts/reviews/lengths.py`.
Ничего не правит, поэтому `--check` валит только пустую страницу: нет данных —
это не «нет вопросов».
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from reviews import cli, common, lengths


def main() -> int:
    args = cli.parser("HTML-страница нерешённых вопросов каталога").parse_args()

    products = common.load_products()
    truth, duplicates = common.load_truth()
    if duplicates:
        print(f"! visual-truth.csv: повторяющиеся артикулы — {', '.join(duplicates)}")

    data = lengths.analyze(
        products,
        truth,
        common.load_length_rows(),
        common.load_register(),
        common.load_perimeters(),
        common.load_hanger_norms(),
    )
    found = lengths.problems(data)
    stats = data["stats"]
    print(
        f"групп алиасов {stats['aliases']}; пресс-профилей {stats['press']}; "
        f"зазор 250 — {stats['gap']}; без длин {stats['no_lengths']}; "
        f"основная не максимальная {stats['primary']}; "
        f"габарит ≠ карточка {stats['gauge']}; "
        f"периметра нет {stats['perimeter_missing']}; "
        f"периметр не подтверждён {stats['perimeter_weak']} "
        f"(опора не 100 % {stats['no_support']}); "
        f"карточек {stats['cards']}; замечаний {len(found)}"
    )
    cli.show_problems(found)

    if args.check:
        return cli.verdict(found)

    cli.written(args.out, lengths.write(args.out, data))
    print(f"готово: {args.out / lengths.PAGE}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
