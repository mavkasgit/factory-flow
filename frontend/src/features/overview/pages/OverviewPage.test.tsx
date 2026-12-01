import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/shared/api/shopfloor", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/shopfloor")>()),
  getPlantOverview: vi.fn(),
}));

import { getPlantOverview, type PlantOverviewResponse } from "@/shared/api/shopfloor";

import { OverviewPage } from "./OverviewPage";

function overview(
  overrides: Partial<PlantOverviewResponse> = {}
): PlantOverviewResponse {
  return {
    plant: {
      open_plans: 5,
      items_total: 12,
      items_done: 5,
      items_cancelled: 1,
      done_percent: 41,
      quantity_total: "30",
      quantity_done: "23",
      quantity_done_percent: 76,
      in_progress_tasks: 7,
      waiting_tasks: 3,
      off_plan_tasks: 4,
      off_plan_quantity: "16590",
      transfers_ready: 4,
      transfer_pairs_count: 2,
    },
    sections: [
      {
        section_id: 2,
        section_code: "ANODIZING",
        section_name: "Анодирование",
        sort_order: 50,
        icon: null,
        icon_color: null,
        open_plans: 0,
        items_total: 0,
        items_done: 0,
        items_cancelled: 0,
        done_percent: 0,
        quantity_total: "0",
        quantity_done: "0",
        quantity_done_percent: 0,
        in_progress_tasks: 0,
        waiting_tasks: 0,
        off_plan_tasks: 0,
        off_plan_quantity: "0",
        incoming_transfers: 0,
        top_tasks: [],
      },
      {
        section_id: 7,
        section_code: "SAWING",
        section_name: "Пила",
        sort_order: 70,
        icon: null,
        icon_color: null,
        open_plans: 1,
        items_total: 5,
        items_done: 1,
        items_cancelled: 0,
        done_percent: 20,
        quantity_total: "10",
        quantity_done: "2",
        quantity_done_percent: 20,
        in_progress_tasks: 2,
        waiting_tasks: 2,
        off_plan_tasks: 3,
        off_plan_quantity: "16570",
        incoming_transfers: 0,
        top_tasks: [],
      },
      {
        section_id: 8,
        section_code: "PACKING",
        section_name: "Упаковка",
        sort_order: 80,
        icon: "Package",
        icon_color: "#10B981",
        open_plans: 2,
        items_total: 4,
        items_done: 3,
        items_cancelled: 0,
        done_percent: 75,
        quantity_total: "20",
        quantity_done: "13",
        quantity_done_percent: 65,
        in_progress_tasks: 5,
        waiting_tasks: 1,
        off_plan_tasks: 1,
        off_plan_quantity: "20",
        incoming_transfers: 2,
        top_tasks: [
          {
            task_id: 101,
            product_sku: "ЮП-3233",
            planned_quantity: "20",
            completed_quantity: "13",
          },
          {
            task_id: 102,
            product_sku: "ALS1288",
            planned_quantity: "552",
            completed_quantity: "331",
          },
        ],
      },
    ],
    transfer_pairs: [
      {
        from_section_id: 1,
        from_section_code: "RAW_STOCK",
        from_section_name: "Склад сырья",
        to_section_id: 8,
        to_section_code: "PACKING",
        to_section_name: "Упаковка",
        transfers_count: 3,
        transfers_quantity: "1200",
      },
      {
        from_section_id: 7,
        from_section_code: "SAWING",
        from_section_name: "Пила",
        to_section_id: 2,
        to_section_code: "ANODIZING",
        to_section_name: "Анодирование",
        transfers_count: 1,
        transfers_quantity: "5",
      },
    ],
    ...overrides,
  };
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createMemoryRouter([{ path: "/", element: <OverviewPage /> }], {
    initialEntries: ["/"],
  });
  return render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  );
}

function cardNames(): string[] {
  return screen
    .getAllByRole("link", { name: /Открыть участок/ })
    .map((element) => element.getAttribute("aria-label") ?? "");
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getPlantOverview).mockResolvedValue(overview());
});

describe("OverviewPage", () => {
  it("показывает итог завода и карточки участков", async () => {
    renderPage();

    expect(await screen.findByText("41%")).toBeTruthy();
    expect(screen.getByText("5 из 12")).toBeTruthy();
    expect(screen.getByText("76%")).toBeTruthy();
    expect(screen.getByText("23 из 30 шт.")).toBeTruthy();
    expect(screen.getByText("Открытых планов")).toBeTruthy();
    expect(screen.getByText("К передаче")).toBeTruthy();

    expect(screen.getByText("Упаковка")).toBeTruthy();
    expect(screen.getByText("75%")).toBeTruthy();
    expect(screen.getByText("65%")).toBeTruthy();
    expect(screen.getByText("13 из 20 шт.")).toBeTruthy();
    expect(screen.getByText("3 из 4")).toBeTruthy();
    expect(screen.getByText("2 открытых плана")).toBeTruthy();
    // Крупнейшие задания участка: артикул и «сделано/план» в одной строке.
    expect(screen.getByText("ALS1288")).toBeTruthy();
    expect(screen.getByText(/331\/552/)).toBeTruthy();

    // Внеплановые задания — отдельный янтарный срез над планами; у участка
    // без внеплановых плашки нет.
    expect(screen.getByText("вне планов · 3 задания · 16570 шт.")).toBeTruthy();
    expect(screen.getByText("вне планов · 1 задание · 20 шт.")).toBeTruthy();
    expect(screen.getAllByText(/^вне планов ·/).length).toBe(2);

    // Шестая плитка завода: значение — отдельный узел, поэтому число заданий
    // проверяется точно: «4» не должно проходить на «14» или «16594».
    const offPlanTile = screen.getByText("Вне планов").parentElement as HTMLElement;
    expect(within(offPlanTile).getByText("4")).toBeTruthy();
    expect(within(offPlanTile).getByText("16590 шт.")).toBeTruthy();

    // Участок без открытых планов: «—» в обеих долях, а не «0%».
    expect(screen.getAllByText("—").length).toBe(2);
    expect(screen.getByText("Планов нет")).toBeTruthy();
  });

  it("футер карточки — только работа и ожидание", async () => {
    renderPage();

    await screen.findByText("Упаковка");

    expect(screen.queryByText("на доске")).toBeNull();
    expect(screen.queryByText(/^входящие/)).toBeNull();
    expect(screen.getByText("в работе 5")).toBeTruthy();
    expect(screen.getByText("ждут 1")).toBeTruthy();
  });

  it("вне планов нет — плашки нет, плитка показывает нули", async () => {
    const base = overview();
    vi.mocked(getPlantOverview).mockResolvedValue(
      overview({
        plant: { ...base.plant, off_plan_tasks: 0, off_plan_quantity: "0" },
        sections: base.sections.map((section) => ({
          ...section,
          off_plan_tasks: 0,
          off_plan_quantity: "0",
        })),
      })
    );

    renderPage();

    await screen.findByText("Упаковка");
    expect(screen.queryByText(/^вне планов ·/)).toBeNull();
    const offPlanTile = screen.getByText("Вне планов").parentElement;
    expect(offPlanTile?.textContent).toContain("0 шт.");
  });

  it("карточка ведёт на доску участка", async () => {
    renderPage();

    const link = await screen.findByRole("link", { name: "Открыть участок Упаковка" });
    expect(link.getAttribute("href")).toBe("/section-tasks/8");
  });

  it("карточки идут в порядке ответа (sort_order справочника)", async () => {
    renderPage();
    await screen.findByText("Упаковка");
    expect(cardNames()).toEqual([
      "Открыть участок Анодирование",
      "Открыть участок Пила",
      "Открыть участок Упаковка",
    ]);
  });

  it("показывает передачи и хвост списка", async () => {
    const pairs = Array.from({ length: 12 }, (_, index) => ({
      from_section_id: 100 + index,
      from_section_code: `FROM-${index}`,
      from_section_name: `Откуда ${index}`,
      to_section_id: 200 + index,
      to_section_code: `TO-${index}`,
      to_section_name: `Куда ${index}`,
      transfers_count: 12 - index,
      transfers_quantity: String((12 - index) * 100),
    }));
    vi.mocked(getPlantOverview).mockResolvedValue(
      overview({ plant: { ...overview().plant, transfer_pairs_count: 12 }, transfer_pairs: pairs })
    );

    renderPage();

    const firstPair = await screen.findByText("Откуда 0 → Куда 0");
    expect(firstPair).toBeTruthy();
    // Числа стоят перед направлением, а не уезжают к правому краю.
    expect(firstPair.closest("div")?.textContent).toMatch(/^12 передач/);
    expect(firstPair.closest("div")?.textContent).toMatch(/1\s?200 шт\./);
    expect(screen.getByText("Откуда 9 → Куда 9")).toBeTruthy();
    expect(screen.queryByText("Откуда 10 → Куда 10")).toBeNull();
    expect(screen.getByText("и ещё 2 пары")).toBeTruthy();
  });

  it("пустой список передач — явное состояние", async () => {
    vi.mocked(getPlantOverview).mockResolvedValue(
      overview({ transfer_pairs: [], plant: { ...overview().plant, transfers_ready: 0 } })
    );

    renderPage();

    expect(await screen.findByText("Нет заданий, готовых к передаче")).toBeTruthy();
  });

  it("ошибка запроса — повтор по кнопке", async () => {
    vi.mocked(getPlantOverview)
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValueOnce(overview());

    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Повторить" }));

    await waitFor(() => expect(getPlantOverview).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("Упаковка")).toBeTruthy();
  });
});


