import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryRouter } from "react-router-dom";
import type * as SectionsApi from "@/shared/api/sections";
import type * as ShopfloorApi from "@/shared/api/shopfloor";

vi.mock("@/shared/api/client", () => ({
  API_BASE_URL: "/api",
  apiClient: {
    get: vi.fn().mockResolvedValue({
      data: { id: 1, email: "a@b.c", full_name: "A", role: "admin", section_id: null, is_active: true },
    }),
  },
  getErrorMessage: (e: unknown) => String(e),
}));

vi.mock("@/entities/auth/hooks/useAuth", () => ({
  useAuth: () => ({
    user: { id: 1, username: "op", full_name: "Оператор", role: "admin" },
    rolesCatalog: [],
    roleLabel: (role: string) => role,
    roleSections: () => [],
    isAuthenticated: true,
    isLoading: false,
    loginWithToken: async () => {},
    logout: () => {},
    refreshUser: async () => {},
  }),
}));

vi.mock("@/shared/api/sections", async (importOriginal) => ({
  ...(await importOriginal<typeof SectionsApi>()),
  listSections: vi.fn(),
}));

vi.mock("@/shared/api/shopfloor", async (importOriginal) => ({
  ...(await importOriginal<typeof ShopfloorApi>()),
  getSectionBoard: vi.fn(),
  getSectionsSummary: vi.fn(),
  listDailyPlans: vi.fn(),
  getSectionDailyStats: vi.fn(),
}));

import { listSections, type Section } from "@/shared/api/sections";
import {
  getSectionBoard,
  getSectionsSummary,
  listDailyPlans,
  getSectionDailyStats,
  type SectionBoardResponse,
} from "@/shared/api/shopfloor";
import { SectionsTasksPage } from "./SectionsTasksPage";

const section = (id: number, name: string): Section => ({
  id,
  code: `S${id}`,
  name,
  description: null,
  sort_order: id,
  is_active: true,
  type: "production",
  icon: null,
  icon_color: null,
});

const board = (sectionId: number): SectionBoardResponse => ({
  section_id: sectionId,
  tasks: [],
  available_operations: [],
  total: 0,
  limit: 50,
  offset: 0,
  plan_progress: {
    open_plans: 2,
    items_total: 12,
    items_done: 5,
    items_cancelled: 1,
    done_percent: 41,
    quantity_total: "130",
    quantity_done: "42",
    quantity_done_percent: 32,
  },
});

function renderPage(initialEntry: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createMemoryRouter(
    [
      { path: "/section-tasks", element: <SectionsTasksPage /> },
      { path: "/section-tasks/:sectionId", element: <SectionsTasksPage /> },
    ],
    { initialEntries: [initialEntry] },
  );
  return render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(listSections).mockResolvedValue([section(2, "Пила")]);
  vi.mocked(getSectionBoard).mockImplementation(async (id: number) => board(id));
  vi.mocked(getSectionsSummary).mockResolvedValue({ sections: [] });
  vi.mocked(listDailyPlans).mockResolvedValue([]);
  vi.mocked(getSectionDailyStats).mockResolvedValue({ section_id: 0, daily_stats: [] });
});

describe("SectionsTasksPage: сводка по открытым планам", () => {
  it("рисует обе доли над таблицей заданий", async () => {
    renderPage("/section-tasks/2");

    expect(await screen.findByText("Открытые планы")).toBeTruthy();
    expect(screen.getByText("41%")).toBeTruthy();
    expect(screen.getByText("заданий")).toBeTruthy();
    expect(screen.getByText("5 из 12")).toBeTruthy();
    expect(screen.getByText("32%")).toBeTruthy();
    expect(screen.getByText("в штуках")).toBeTruthy();
    expect(screen.getByText("42 из 130 шт.")).toBeTruthy();
  });

  it("на складском участке сводки нет — у «Обзора» нет такой карточки", async () => {
    vi.mocked(listSections).mockResolvedValue([
      { ...section(3, "Склад"), type: "wip_stock" },
    ]);

    renderPage("/section-tasks/3");

    expect(await screen.findByText("Это складской участок")).toBeTruthy();
    expect(screen.queryByText("Открытые планы")).toBeNull();
  });
});
