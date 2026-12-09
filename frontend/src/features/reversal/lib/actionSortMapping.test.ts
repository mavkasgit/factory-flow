import { describe, expect, it } from "vitest";
import { actionColumns } from "./actionColumns";
import {
  buildActionSortParam,
  mapActionSortFieldToApi,
} from "./actionSortMapping";

/**
 * Белый список полей сортировки на стороне API.
 * Источник истины — `_ACTIONS_SORT_COLUMNS` в `backend/app/reversal/api.py`.
 * Поле вне списка сервер отвергает 400 (ADR-0034), поэтому экран не должен
 * отправлять ни одного поля, которого там нет.
 */
const API_SORT_FIELDS = [
  "id",
  "action_type",
  "ref_id",
  "actor",
  "status",
  "created_at",
] as const;

describe("mapActionSortFieldToApi", () => {
  it("отдаёт для каждой сортируемой колонки поле, принимаемое API", () => {
    const sortableColumns = actionColumns.filter((column) => column.sortField);

    expect(sortableColumns.length).toBeGreaterThan(0);
    for (const column of sortableColumns) {
      const apiField = mapActionSortFieldToApi(column.sortField!);
      expect(apiField, `колонка «${column.label}» должна сортироваться сервером`).toBeDefined();
      expect(API_SORT_FIELDS).toContain(apiField);
    }
  });

  it("не рисует стрелку у колонки, которой сервер не сортирует", () => {
    const nonSortable = actionColumns.filter((column) => !column.sortField);
    // Служебная «Операции» — единственная колонка без серверного поля
    // сортировки; у неё стрелки нет.
    expect(nonSortable.map((column) => column.id)).toEqual(["operations"]);
  });

  it("переводит поле колонки в поле API, а не отдаёт его как есть", () => {
    expect(mapActionSortFieldToApi("actionType")).toBe("action_type");
    expect(mapActionSortFieldToApi("object")).toBe("ref_id");
    expect(mapActionSortFieldToApi("createdAt")).toBe("created_at");
  });
});

describe("buildActionSortParam", () => {
  it("уезжают ВСЕ выбранные приоритеты, от старшего к младшему", () => {
    expect(
      buildActionSortParam([
        { field: "actor", order: "desc" },
        { field: "createdAt", order: "asc" },
      ]),
    ).toBe("actor:desc,created_at:asc");
  });

  it("нет выбранных колонок — параметра нет, действует дефолт сервера id:desc", () => {
    expect(buildActionSortParam([])).toBeUndefined();
  });
});
