// @vitest-environment happy-dom

import { afterEach, describe, expect, it } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { RowDetailsContent } from "./RowDetailsContent";
import type { RowDetailsData } from "./types";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root | null = null;

afterEach(() => {
  if (root) {
    act(() => root?.unmount());
    root = null;
  }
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
});
