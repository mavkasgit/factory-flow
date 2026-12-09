/**
 * Запрос справочника значений колонки склада (#539): остатки и лента движений.
 *
 * Обе ручки принимают фильтры списка без пагинации и сортировки; остатки —
 * ещё и `group_by`, потому что домен «Количества» зависит от уровня.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("./client", () => ({
  apiClient: {
    get: vi.fn().mockResolvedValue({
      data: { values: [], total: 0, truncated: false },
    }),
  },
}));

import { apiClient } from "./client";
import {
  getStockBalanceColumnValues,
  getStockTransactionColumnValues,
} from "./stock";

describe("getStockBalanceColumnValues: параметры запроса", () => {
  beforeEach(() => {
    vi.mocked(apiClient.get).mockClear();
  });

  it("колонка, group_by и фильтры списка уезжают в строке запроса", async () => {
    await getStockBalanceColumnValues({
      column: "quantity",
      group_by: "article",
      location_id: 7,
      search: "ЮП",
      quality: "scrap",
      limit: 1000,
    });

    const [url] = vi.mocked(apiClient.get).mock.calls[0];
    const params = new URLSearchParams(String(url).split("?")[1]);

    expect(String(url)).toContain("/stock/balance/column-values?");
    expect(params.get("column")).toBe("quantity");
    expect(params.get("group_by")).toBe("article");
    expect(params.get("location_id")).toBe("7");
    expect(params.get("search")).toBe("ЮП");
    expect(params.get("quality")).toBe("scrap");
    expect(params.get("limit")).toBe("1000");
  });
});

describe("getStockTransactionColumnValues: параметры запроса", () => {
  beforeEach(() => {
    vi.mocked(apiClient.get).mockClear();
  });

  it("колонка и фильтры ленты уезжают в строке запроса", async () => {
    await getStockTransactionColumnValues({
      column: "quality_state",
      product_id: 3,
      location_id: 7,
      date_from: "2026-12-01",
      date_to: "2026-12-02",
      comment: "брак",
      limit: 1000,
    });

    const [url] = vi.mocked(apiClient.get).mock.calls[0];
    const params = new URLSearchParams(String(url).split("?")[1]);

    expect(String(url)).toContain("/stock/transactions/column-values?");
    expect(params.get("column")).toBe("quality_state");
    expect(params.get("product_id")).toBe("3");
    expect(params.get("location_id")).toBe("7");
    expect(params.get("date_from")).toBe("2026-12-01");
    expect(params.get("date_to")).toBe("2026-12-02");
    expect(params.get("comment")).toBe("брак");
  });
});
