/**
 * Запрос справочника значений колонки «Планирования» (#539).
 *
 * Ручка принимает те же фильтры, что и список позиций, но без пагинации,
 * сортировки и `plan_position_id` — они меняют страницу, а не домен значений.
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
import { getAllPlanPositionsColumnValues } from "./productionPlans";

describe("getAllPlanPositionsColumnValues: параметры запроса", () => {
  beforeEach(() => {
    vi.mocked(apiClient.get).mockClear();
  });

  it("колонка и фильтры списка уезжают параметрами", async () => {
    await getAllPlanPositionsColumnValues({
      column: "source_sku",
      search: "ЮП",
      source_sku: "ЮП-2630",
      has_errors: "no",
      dimensions: "null",
      limit: 1000,
    });

    expect(apiClient.get).toHaveBeenCalledWith(
      "/production-plans/all-positions/column-values",
      {
        params: {
          column: "source_sku",
          search: "ЮП",
          source_sku: "ЮП-2630",
          has_errors: "no",
          dimensions: "null",
          limit: 1000,
        },
      },
    );
  });

  it("возвращает домен вместе с признаком обрезки", async () => {
    vi.mocked(apiClient.get).mockResolvedValueOnce({
      data: { values: ["A"], total: 78, truncated: true },
    });

    const body = await getAllPlanPositionsColumnValues({ column: "route" });

    expect(body.total).toBe(78);
    expect(body.truncated).toBe(true);
  });
});
