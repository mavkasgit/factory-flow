/**
 * Запрос справочника значений колонки «Контроля выполнения» (#538).
 *
 * Ручка принимает те же фильтры, что и список строк, но без пагинации и
 * сортировки — они меняют страницу, а не домен значений. Контракт проверяется
 * здесь: параметры собираются в одном месте.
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
import { getProductionPlanningColumnValues } from "./productionPlans";

describe("getProductionPlanningColumnValues: параметры запроса", () => {
  beforeEach(() => {
    vi.mocked(apiClient.get).mockClear();
  });

  it("колонка и фильтры списка уезжают параметрами", async () => {
    await getProductionPlanningColumnValues({
      column: "sku",
      search: "ЮП",
      product_sku: "ЮП-2630",
      status: "approved",
      limit: 1000,
    });

    expect(apiClient.get).toHaveBeenCalledWith(
      "/production-planning/rows/column-values",
      {
        params: {
          column: "sku",
          search: "ЮП",
          product_sku: "ЮП-2630",
          status: "approved",
          limit: 1000,
        },
      },
    );
  });
});
