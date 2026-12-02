/**
 * Справочник значений колонок «Контроля выполнения» (#538).
 *
 * Значения попапера приходят с сервера по всей выборке: при 50 строках на
 * странице значение с соседней страницы раньше выглядело несуществующим.
 * Здесь проверяется страница целиком — возврат к
 * `buildColumnFilterValues(rows, …)` ломает эти тесты.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/shared/api/productionPlans", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/productionPlans")>()),
  listProductionPlanningRows: vi.fn(),
  getProductionPlanningColumnValues: vi.fn(),
}));

vi.mock("@/shared/api/sections", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/sections")>()),
  listSections: vi.fn(),
}));

import {
  getProductionPlanningColumnValues,
  listProductionPlanningRows,
  type ProductionPlanningRow,
} from "@/shared/api/productionPlans";
import { listSections } from "@/shared/api/sections";
import { ExecutionPage } from "./ExecutionPage";

const ROW: ProductionPlanningRow = {
  plan_position_id: 1,
  production_plan_id: 10,
  source_row_number: 1,
  source_sku: "PAGE-ONLY",
  source_name: "Позиция страницы",
  quantity: 10,
  position_status: "approved",
  validation_status: "valid",
  route_id: null,
  route_name: null,
  route_source: null,
  route_origin: null,
  route_match_quality: null,
  route_match_reason: null,
  route_assigned_at: null,
  route_manual_confirmed_at: null,
  route_error: null,
  is_released: false,
  has_tasks: false,
  is_completed: false,
  current_stage_section_id: null,
  current_stage_sequence: null,
  current_stage_operation: null,
  current_stage_section_code: null,
  current_stage_section_name: null,
  current_stage_task_status: null,
};

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ExecutionPage />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(listSections).mockResolvedValue([]);
  vi.mocked(listProductionPlanningRows).mockResolvedValue({
    rows: [ROW],
    total: 1,
    limit: 50,
    offset: 0,
  });
  vi.mocked(getProductionPlanningColumnValues).mockResolvedValue({
    values: ["SERVER-ROUTE", "SERVER-ROUTE-2"],
    total: 78,
    truncated: true,
  });
});

describe("ExecutionPage: справочник значений колонки", () => {
  it("попапер маршрута показывает серверный домен, а не значения страницы", async () => {
    renderPage();
    await screen.findByText("PAGE-ONLY");
    const pageCellsBefore = screen.getAllByText("Не назначен").length;

    fireEvent.click(screen.getByRole("button", { name: "Маршрут" }));

    await waitFor(() => expect(screen.getByText("SERVER-ROUTE")).toBeTruthy());
    // Страничное значение не подмешивается: копий ровно столько же, сколько
    // в строках доски.
    expect(screen.getAllByText("Не назначен").length).toBe(pageCellsBefore);
    expect(screen.getByText("показаны первые 2 из 78")).toBeTruthy();
    expect(getProductionPlanningColumnValues).toHaveBeenCalledWith(
      expect.objectContaining({ column: "route", limit: 1000 }),
    );
  });

  it("«Не назначен» из списка уезжает в запрос и не выбрасывается", async () => {
    vi.mocked(getProductionPlanningColumnValues).mockResolvedValue({
      values: ["Не назначен"],
      total: 1,
      truncated: false,
    });
    renderPage();
    await screen.findByText("PAGE-ONLY");

    fireEvent.click(screen.getByRole("button", { name: "Маршрут" }));
    fireEvent.click(await screen.findByRole("button", { name: "Не назначен" }));

    await waitFor(() =>
      expect(listProductionPlanningRows).toHaveBeenCalledWith(
        expect.objectContaining({ route_name: "Не назначен" }),
      ),
    );
  });
});
