#!/usr/bin/env python
"""Собрать страницу «Спорные алиасы и чертежи» или проверить её источники.

  python scripts/build-alias-review.py            # data/reviews/alias-review.html
  python scripts/build-alias-review.py --check    # только структурные пропуски

Страница — артефакт генератора: меняется `visual-truth.csv`, реестр, аудит
размеров или заметки об алиасах — страница пересобирается. Руками HTML не
правят. Расхождения периметра — предмет обсуждения, а не провал проверки,
поэтому `--check` валит только структурные пропуски (нет карточки/разметки).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from reviews import aliases, cli, common


def main() -> int:
    args = cli.parser("HTML-обзор спорных алиасов и чертежей").parse_args()

    products = common.load_products()
    truth, duplicates = common.load_truth()
    register = common.load_register()

    if duplicates:
        print(f"! visual-truth.csv: повторяющиеся артикулы — {', '.join(duplicates)}")
    data = aliases.analyze(products, truth, register)
    found = aliases.problems(data)
    stats = data["stats"]
    print(
        f"групп: {stats['groups']}; артикулов: {stats['articles']}; "
        f"конфликтов периметра: {stats['conflicts']}; "
        f"заимствовано: {stats['borrowed']}; без чертежа: {stats['no_drawing']}; "
        f"документы ≠ БД: {stats['db_split']}; алиас снят: {stats['removed']}; "
        f"замечаний: {len(found)}"
    )
    cli.show_problems(found)

    if args.check:
        return cli.verdict(found)

    cli.written(args.out, aliases.write(args.out, data))
    print(f"готово: {args.out / aliases.PAGE}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
