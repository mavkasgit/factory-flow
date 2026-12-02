// @vitest-environment happy-dom

import { describe, expect, it } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";

import {
  DEFAULT_LIMIT_OPTIONS,
  usePaginatedTableQuery,
  type PaginatedTableLimit,
} from "./usePaginatedTableQuery";

interface HarnessResult {
  page: number;
  limit: number;
  limitOptions: readonly PaginatedTableLimit[];
  offset: number;
  getTotalPages: (total: number) => number;
  getRangeLabel: (shown: number, total: number) => string;
  setPage: (page: number) => void;
  setLimit: (limit: PaginatedTableLimit) => void;
}

function mountHarness(options: { resetPageDeps?: readonly unknown[] } = {}) {
  const container = document.createElement("div");
  const root: Root = createRoot(container);
  const state: { current: HarnessResult | null } = { current: null };

  function Harness() {
    const hook = usePaginatedTableQuery({ resetPageDeps: options.resetPageDeps });
    state.current = hook;
    return null;
  }

  act(() => {
    root.render(<Harness />);
  });

  return {
    getResult: () => {
      if (!state.current) throw new Error("Hook not mounted");
      return state.current;
    },
    unmount: () => {
      act(() => {
        root.unmount();
      });
    },
  };
}

describe("usePaginatedTableQuery", () => {
  it("начинает с 200 строк — минимум, при котором страница осмысленна (#552)", () => {
    const harness = mountHarness();
    const hook = harness.getResult();

    expect(hook.page).toBe(1);
    expect(hook.limit).toBe(200);
    expect(hook.offset).toBe(0);
    expect(hook.limitOptions).toEqual([200, 500]);

    // 50/100 убраны из выбора: страница на 50 строк — источник жалобы
    // «вижу только первые 50».
    expect(hook.limitOptions).not.toContain(50);
    expect(hook.limitOptions).not.toContain(100);
    expect(DEFAULT_LIMIT_OPTIONS).toEqual([200, 500]);

    harness.unmount();
  });

  it("computes offset from page and limit", () => {
    const harness = mountHarness();
    const hook = harness.getResult();

    act(() => {
      hook.setPage(3);
    });

    expect(harness.getResult().offset).toBe(400);
    harness.unmount();
  });

  it("resets page when limit changes", () => {
    const harness = mountHarness();
    const hook = harness.getResult();

    act(() => {
      hook.setPage(4);
    });
    expect(harness.getResult().page).toBe(4);

    act(() => {
      harness.getResult().setLimit(500);
    });
    expect(harness.getResult().page).toBe(1);
    expect(harness.getResult().limit).toBe(500);
    harness.unmount();
  });

  it("derives total pages and range label", () => {
    const harness = mountHarness();
    const hook = harness.getResult();

    expect(hook.getTotalPages(124)).toBe(1);
    expect(hook.getTotalPages(401)).toBe(3);
    expect(hook.getRangeLabel(200, 124)).toBe("Показано 200 из 124 записей");
    harness.unmount();
  });
});
