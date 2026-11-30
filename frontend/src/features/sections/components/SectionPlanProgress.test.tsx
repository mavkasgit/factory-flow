import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { SectionPlanProgress as SectionPlanProgressData } from "@/shared/api/shopfloor";

import { SectionPlanProgress } from "./SectionPlanProgress";

function progress(
  overrides: Partial<SectionPlanProgressData> = {},
): SectionPlanProgressData {
  return {
    open_plans: 2,
    newest_plan_date: "2026-11-30",
    items_total: 12,
    items_done: 5,
    items_cancelled: 1,
    done_percent: 41,
    quantity_total: "130",
    quantity_done: "42",
    quantity_done_percent: 32,
    ...overrides,
  };
}

describe("SectionPlanProgress", () => {
  it("показывает обе доли: задания и штуки", () => {
    render(<SectionPlanProgress progress={progress()} />);

    expect(screen.getByText("Открытые планы")).toBeTruthy();
    expect(screen.getByText("41%")).toBeTruthy();
    expect(screen.getByText("заданий")).toBeTruthy();
    expect(screen.getByText("5 из 12")).toBeTruthy();

    expect(screen.getByText("32%")).toBeTruthy();
    expect(screen.getByText("в штуках")).toBeTruthy();
    expect(screen.getByText("42 из 130 шт.")).toBeTruthy();
  });

  it("без открытых планов не печатает нули как выполнение", () => {
    render(
      <SectionPlanProgress
        progress={progress({
          open_plans: 0,
          items_total: 0,
          items_done: 0,
          done_percent: 0,
          quantity_total: "0",
          quantity_done: "0",
          quantity_done_percent: 0,
        })}
      />,
    );

    expect(screen.getByText("Планов нет")).toBeTruthy();
    expect(screen.queryByText("0%")).toBeNull();
  });

  it("без агрегата ничего не рисует", () => {
    const { container } = render(<SectionPlanProgress progress={null} />);
    expect(container.firstChild).toBeNull();
  });
});
