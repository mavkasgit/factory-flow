import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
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
      transfers_ready: 4,
      transfer_pairs_count: 2,
    },
    sections: [
      {
        section_id: 8,
        section_code: "PACKING",
        section_name: "Упаковка",
        sort_order: 80,
        icon: "Package",
        icon_color: "#10B981",
        open_plans: 2,
        newest_plan_date: "2026-11-28",
        items_total: 4,
        items_done: 3,
        items_cancelled: 0,
        done_percent: 75,
        quantity_total: "20",
        quantity_done: "13",
        quantity_done_percent: 65,
        in_progress_tasks: 5,
        waiting_tasks: 1,
        incoming_transfers: 2,
      },
      {
        section_id: 7,
        section_code: "SAWING",
        section_name: "Пила",
        sort_order: 70,
        icon: null,
        icon_color: null,
        open_plans: 1,
        newest_plan_date: "2026-11-30",
        items_total: 5,
        items_done: 1,
        items_cancelled: 0,
        done_percent: 20,
        quantity_total: "10",
        quantity_done: "2",
        quantity_done_percent: 20,
        in_progress_tasks: 2,
        waiting_tasks: 2,
        incoming_transfers: 0,
      },
      {
        section_id: 2,
        section_code: "ANODIZING",
        section_name: "Анодирование",
        sort_order: 50,
        icon: null,
        icon_color: null,
        open_plans: 0,
        newest_plan_date: null,
        items_total: 0,
        items_done: 0,
        items_cancelled: 0,
        done_percent: 0,
        quantity_total: "0",
        quantity_done: "0",
        quantity_done_percent: 0,
        in_progress_tasks: 0,
        waiting_tasks: 0,
        incoming_transfers: 0,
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

    expect(await screen.findByText("5 из 12 · 41% заданий")).toBeTruthy();
    expect(screen.getByText("23 из 30 шт. · 76% в штуках")).toBeTruthy();
    expect(screen.getByText("Открытых планов")).toBeTruthy();
    expect(screen.getByText("К передаче")).toBeTruthy();

    expect(screen.getByText("Упаковка")).toBeTruthy();
    expect(screen.getByText("75%")).toBeTruthy();
    expect(screen.getByText("65% в штуках")).toBeTruthy();
    expect(screen.getByText("13 из 20 шт.")).toBeTruthy();
    expect(screen.getByText("3 из 4 заданий")).toBeTruthy();
    expect(screen.getByText("2 открытых плана")).toBeTruthy();
    expect(screen.getAllByText("на доске").length).toBeGreaterThan(0);

    // Участок без открытых планов: «—», а не «0%».
    expect(screen.getByText("—")).toBeTruthy();
    expect(screen.getByText("Планов нет")).toBeTruthy();
  });

  it("карточка ведёт на доску участка", async () => {
    renderPage();

    const link = await screen.findByRole("link", { name: "Открыть участок Упаковка" });
    expect(link.getAttribute("href")).toBe("/section-tasks/8");
  });

  it("сортирует по выполнению и по дате в обе стороны", async () => {
    renderPage();
    await screen.findByText("Упаковка");
    expect(cardNames()).toEqual([
      "Открыть участок Анодирование",
      "Открыть участок Пила",
      "Открыть участок Упаковка",
    ]);

    fireEvent.click(screen.getByRole("button", { name: "Выполнение" }));
    expect(cardNames()).toEqual([
      "Открыть участок Пила",
      "Открыть участок Упаковка",
      "Открыть участок Анодирование",
    ]);

    fireEvent.click(
      screen.getByRole("button", { name: "Сортировка по дате: новые → старые" })
    );
    expect(cardNames()).toEqual([
      "Открыть участок Пила",
      "Открыть участок Упаковка",
      "Открыть участок Анодирование",
    ]);

    // Повторный клик по той же кнопке переворачивает направление; подпись
    // сообщает текущее состояние и меняется после перерисовки.
    fireEvent.click(
      screen.getByRole("button", { name: "Сортировка по дате: новые → старые" })
    );
    expect(
      screen.getByRole("button", { name: "Сортировка по дате: старые → новые" })
    ).toBeTruthy();
    expect(cardNames()).toEqual([
      "Открыть участок Упаковка",
      "Открыть участок Пила",
      "Открыть участок Анодирование",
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


