/**
 * Порядок телефонных колонок доски (#345) — отдельный перечень, поэтому его
 * надо сверять с десктопным: `mobileBoardColumns` берёт описания по id, и
 * опечатка в id или новая колонка в `boardColumns` молча лишили бы телефон
 * целого столбца — его не было бы видно ни в кадре, ни под свайпом.
 */

import { describe, expect, it } from "vitest";

import { boardColumns, mobileBoardColumns, visibleBoardColumns } from "./boardColumns";

const ids = (columns: typeof boardColumns) => columns.map((column) => column.id);
const sortedIds = (columns: typeof boardColumns) => [...ids(columns)].sort();

describe("mobileBoardColumns: телефон показывает всё, что показывает десктоп", () => {  it("набор колонок совпадает с десктопным — ничего не теряется при переименовании id", () => {
    expect(sortedIds(mobileBoardColumns(true))).toEqual(sortedIds(boardColumns));
  });

  it("порядок — оператора, а не десктопа: профиль, размер, остаток, план, годные, брак, действие", () => {
    expect(ids(mobileBoardColumns(true)).slice(0, 7)).toEqual([
      "productSku",
      "dimensions",
      "remainingQty",
      "plannedQty",
      "completedQty",
      "rejectedQty",
      "actions",
    ]);
  });

  it("участок без упаковки теряет «Упаковку» на обоих экранах одинаково", () => {
    expect(sortedIds(mobileBoardColumns(false))).toEqual(sortedIds(visibleBoardColumns(false)));
    expect(ids(mobileBoardColumns(false))).not.toContain("packaging");
  });
});

/**
 * Числовые колонки фильтрует сервер (#547): доска отдаёт значение колонки
 * целыми штуками (`fmtQty`), и параметр запроса — то же серверное имя, что у
 * сортировки. Клиентский предикат по загруженной странице здесь больше не
 * работает — иначе значение с соседней страницы не находило бы своих строк.
 */
const QTY_COLUMNS: [id: string, apiParam: string][] = [
  ["plannedQty", "planned_qty"],
  ["issuedQty", "issued_qty"],
  ["completedQty", "completed_qty"],
  ["rejectedQty", "rejected_qty"],
  ["transferredQty", "transferred_qty"],
  ["remainingQty", "remaining"],
];

describe("числовые колонки доски: фильтр на сервере", () => {
  it("каждая объявляет серверный параметр и не остаётся клиентской", () => {
    for (const [id, apiParam] of QTY_COLUMNS) {
      const column = boardColumns.find((candidate) => candidate.id === id);
      expect(column, `нет колонки ${id}`).toBeDefined();
      expect(column?.filterField).toBe(id);
      expect(column?.apiParam).toBe(apiParam);
      expect(column?.paramKind).toBe("number");
      expect(column?.clientOnly).toBeUndefined();
      // Значение выбирается одно и точное: поиск в поповере сужает список,
      // а не подменяет фильтр подстрокой (ADR-0044).
      expect(column?.exactMatch).toBe(true);
    }
  });

  it("остаток называется `remaining` — тем же именем, что поле сортировки", () => {
    // Второе имя (`remaining_qty`) читалось бы как другая колонка, а сервер
    // знает одну величину под одним именем.
    expect(boardColumns.find((column) => column.id === "remainingQty")?.apiParam).toBe(
      "remaining",
    );
  });
});
