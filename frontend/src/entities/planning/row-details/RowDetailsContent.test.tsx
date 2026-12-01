// @vitest-environment happy-dom

import { afterEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import type * as ProductionPlansApi from "@/shared/api/productionPlans";

// Мокаем API-слой: карточка обязана не трогать ручную норму на маршруте без
// анодирования (ADR-0085). Проверяем именно тело PATCH, а не факт клика.
vi.mock("@/shared/api/productionPlans", async (importOriginal) => ({
  ...(await importOriginal<typeof ProductionPlansApi>()),
  updatePositionQuantity: vi.fn(),
}));

import { updatePositionQuantity } from "@/shared/api/productionPlans";
import { RowDetailsContent } from "./RowDetailsContent";
import type { RowDetailsData } from "./types";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

const updatePositionQuantityMock = vi.mocked(updatePositionQuantity);

let root: Root | null = null;

afterEach(() => {
  if (root) {
    act(() => root?.unmount());
    root = null;
  }
  vi.clearAllMocks();
});

function data(overrides: Partial<RowDetailsData>): RowDetailsData {
  return {
    id: 1,
    sourceRowNumber: 1,
    sku: "SKU-1",
    name: "Product",
    quantity: "100",
    status: "draft",
    routeName: "Маршрут",
    routeError: null,
    routeOrigin: { kind: "none" },
    errors: [],
    warnings: [],
    productionPlanId: 1,
    quantityPerHanger: 40,
    quantityPerHangerSource: "manual",
    ...overrides,
  };
}

function render(details: RowDetailsData): HTMLElement {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const queryClient = new QueryClient();
  root = createRoot(container);
  act(() => {
    root?.render(
      <QueryClientProvider client={queryClient}>
        <RowDetailsContent data={details} showPlanLink={false} />
      </QueryClientProvider>,
    );
  });
  return container;
}

function setInputValue(input: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(
    HTMLInputElement.prototype,
    "value",
  )?.set;
  act(() => {
    setter?.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

describe("RowDetailsContent — подвес только на анодировании (ADR-0085)", () => {
  it("на маршруте без анодирования показывает прочерк вместо нормы", () => {
    const container = render(data({ routeHasAnodizing: false }));

    expect(container.textContent).toContain("в маршруте нет анодирования");
    // Поле количества осталось, поля нормы подвеса нет.
    expect(container.querySelectorAll('input[type="number"]')).toHaveLength(1);
  });

  it("на маршруте с анодированием оставляет редактируемую норму", () => {
    const container = render(data({ routeHasAnodizing: true }));

    const inputs = [...container.querySelectorAll<HTMLInputElement>('input[type="number"]')];
    expect(inputs).toHaveLength(2);
    expect(inputs[1]?.value).toBe("40");
    expect(container.textContent).not.toContain("в маршруте нет анодирования");
  });

  it("неизвестный маршрут ведёт себя как раньше — норма редактируема", () => {
    const container = render(data({ routeHasAnodizing: undefined }));

    expect(container.querySelectorAll('input[type="number"]')).toHaveLength(2);
    expect(container.textContent).not.toContain("в маршруте нет анодирования");
  });

  it("сохранение количества без анодирования не шлёт quantity_per_hanger", async () => {
    updatePositionQuantityMock.mockResolvedValue({
      quantity: "50",
      quantity_per_hanger: null,
    } as Awaited<ReturnType<typeof updatePositionQuantity>>);
    const container = render(data({ routeHasAnodizing: false }));

    const quantityInput = container.querySelector<HTMLInputElement>(
      'input[type="number"]',
    )!;
    setInputValue(quantityInput, "50");

    const saveButton = [...container.querySelectorAll("button")].find(
      (button) => button.textContent === "Сохранить",
    )!;
    act(() => saveButton.click());

    await vi.waitFor(() => {
      expect(updatePositionQuantityMock).toHaveBeenCalledTimes(1);
    });
    const [, , payload] = updatePositionQuantityMock.mock.calls[0]!;
    expect(payload).toEqual({ quantity: 50 });
    expect(payload).not.toHaveProperty("quantity_per_hanger");
  });
});
