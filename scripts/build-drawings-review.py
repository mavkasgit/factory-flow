#!/usr/bin/env python
"""Страница «Чертежи: решения по спорным источникам» (#578).

  python scripts/build-drawings-review.py            # data/reviews/drawings-review.html
  python scripts/build-drawings-review.py --check    # только проверки, exit 1

Источник — `docs/catalog/drawings-decisions.csv`: по строке на архивный файл,
который нельзя поставить в слот `drawing_full` без решения. Страница показывает
превью файла, sha256, что на чертеже и что в карточке, решение и чего не хватает.
Человекочитаемая версия — `docs/catalog/discrepancies-decisions.md`, раздел C.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from reviews import cli, common, drawings


def main() -> int:
    args = cli.parser("HTML-страница «Чертежи: решения по спорным источникам»").parse_args()

    products = common.load_products()
    rows = drawings.load()
    found = drawings.problems(rows, products)
    skus = sum(
        len([sku for sku in (row.get("skus") or "").split(",") if sku.strip()]) for row in rows
    )
    print(f"источников {len(rows)}, артикулов {skus}, замечаний {len(found)}")
    cli.show_problems(found)

    if args.check:
        return cli.verdict(found)

    stats = drawings.write(args.out, rows, found, products)
    cli.written(args.out, stats)
    print(f"готово: {args.out / stats['file']}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
