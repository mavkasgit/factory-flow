/**
 * Сортировка «Маршрут» и «Предупреждения» на «Планировании» (#544).
 *
 * Обе колонки были без иконки сортировки: сервер их не резолвил, маппинг
 * возвращал `undefined`, и клик по шапке не делал ничего. Здесь проверяется
 * весь путь: стрелка есть у обеих колонок, клик уходит в `?sort=` своим
 * серверным полем, а не подменяется номером строки источника.
 */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/shared/api/client", () => ({
  apiClient: {
    get: vi.fn().mockResolvedValue({ data: {} }),
    post: vi.fn().mockResolvedValue({ data: {} }),
    patch: vi.fn().mockResolvedValue({ data: {} }),
    delete: vi.fn().mockResolvedValue({ data: {} }),
  },
  getErrorMessage: (e: unknown) => String(e),
}));

vi.mock("@/shared/api/productionPlans", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/productionPlans")>()),
  listPlans: vi.fn(),
  allPlanPositions: vi.fn(),
  getPlanDuplicates: vi.fn(),
  getAllPlanPositionsColumnValues: vi.fn(),
}));

vi.mock("@/shared/api/routes", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/routes")>()),
  listRoutes: vi.fn(),
}));

vi.mock("@/shared/api/importTemplates", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/importTemplates")>()),
  listAllImportTemplates: vi.fn(),
}));

vi.mock("@/shared/ui/use-toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/ui/use-toast")>()),
  toast: vi.fn(),
}));

import { listAllImportTemplates } from "@/shared/api/importTemplates";
import {
  allPlanPositions,
  getAllPlanPositionsColumnValues,
  getPlanDuplicates,
  listPlans,
  type PlanPositionOut,
} from "@/shared/api/productionPlans";
import { listRoutes } from "@/shared/api/routes";
import { PlanPage } from "./PlanPage";

const PLAN_ID = 1;

function position(overrides: Partial<PlanPositionOut> = {}): PlanPositionOut {
  return {
    id: 1,
    production_plan_id: PLAN_ID,
    source_sku: "ЮП-460",
    source_name: "Профиль ЮП-460",
    quantity: "100",
    status: "draft",
    validation_status: "valid",
    errors: [],
    validation_warnings: [],
    source_row_number: 1,
    product_id: 10,
    route_id: null,
    route_profile_id: null,
    route_name: null,
    route_source: null,
    route_origin: null,
    route_match_quality: null,
    route_match_reason: null,
    route_assigned_at: null,
    route_manual_confirmed_at: null,
    route_error: null,
    raw_excel_row: null,
    ...overrides,
  };
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/plans"]}>
        <PlanPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

/** Кнопка сортировки в шапке колонки: `aria-label` собирается из подписи. */
function sortButton(label: string): HTMLElement {
  return screen.getByRole("button", { name: new RegExp(`^${label}, сортировка`) });
}

beforeEach(() => {
  vi.clearAllMocks();
  Element.prototype.scrollIntoView = vi.fn();
  vi.mocked(listPlans).mockResolvedValue([
    {
      id: PLAN_ID,
      plan_no: "PLAN-1",
      name: "План",
      status: "draft",
      total_positions: 1,
      draft_positions: 1,
      approved_positions: 0,
      released_positions: 0,
      created_at: "2026-05-01T00:00:00Z",
    },
  ]);
  vi.mocked(listRoutes).mockResolvedValue([]);
  vi.mocked(listAllImportTemplates).mockResolvedValue([]);
  vi.mocked(getPlanDuplicates).mockResolvedValue([]);
  vi.mocked(getAllPlanPositionsColumnValues).mockResolvedValue({
    values: ["Маршрут из справочника"],
    total: 1,
    truncated: false,
  });
  vi.mocked(allPlanPositions).mockResolvedValue({
    positions: [position()],
    total: 1,
    limit: 50,
    offset: 0,
  });
});

describe("PlanPage: сортировка «Маршрут» и «Предупреждения»", () => {
  it("у обеих колонок есть стрелка сортировки", async () => {
    renderPage();
    await screen.findByText("Сводная таблица позиций");

    expect(sortButton("Маршрут")).toBeTruthy();
    expect(sortButton("Предупреждения")).toBeTruthy();
  });

  it("клик по «Маршруту» уходит в sort полем route", async () => {
    renderPage();
    await screen.findByText("Сводная таблица позиций");

    fireEvent.click(sortButton("Маршрут"));

    await waitFor(() =>
      expect(allPlanPositions).toHaveBeenCalledWith(
        expect.objectContaining({ sort: "route:desc" }),
      ),
    );
  });

  it("клик по «Предупреждениям» уходит в sort полем warnings", async () => {
    renderPage();
    await screen.findByText("Сводная таблица позиций");

    fireEvent.click(sortButton("Предупреждения"));

    await waitFor(() =>
      expect(allPlanPositions).toHaveBeenCalledWith(
        expect.objectContaining({ sort: "warnings:desc" }),
      ),
    );
  });

  it("без клика параметр sort не уезжает — действует дефолт сервера", async () => {
    renderPage();
    await screen.findByText("Сводная таблица позиций");

    expect(allPlanPositions).toHaveBeenCalledWith(
      expect.objectContaining({ sort: undefined }),
    );
  });

  it("выбранный маршрут из справочника уезжает в запрос, а не фильтруется на странице", async () => {
    renderPage();
    await screen.findByText("Сводная таблица позиций");

    fireEvent.click(screen.getByRole("button", { name: "Маршрут" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Маршрут из справочника" }),
    );

    await waitFor(() =>
      expect(allPlanPositions).toHaveBeenCalledWith(
        expect.objectContaining({
          route_name: "Маршрут из справочника",
          // Клиентского предиката по маршруту больше нет: каждая строка
          // страницы остаётся в таблице — фильтр выполнил сервер.
          has_route: undefined,
        }),
      ),
    );
  });
});
