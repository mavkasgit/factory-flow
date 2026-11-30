import type { PlantOverviewSection } from "@/shared/api/shopfloor";
import { describe, expect, it } from "vitest";

import {
  DEFAULT_OVERVIEW_SORT,
  sortOverviewSections,
  type OverviewSortState,
} from "./overviewSort";

function section(overrides: Partial<PlantOverviewSection>): PlantOverviewSection {
  return {
    section_id: 1,
    section_code: "SECTION",
    section_name: "Участок",
    sort_order: 10,
    icon: null,
    icon_color: null,
    open_plans: 1,
    newest_plan_date: "2026-11-30",
    items_total: 1,
    items_done: 0,
    items_cancelled: 0,
    done_percent: 0,
    quantity_total: "0",
    quantity_done: "0",
    quantity_done_percent: 0,
    in_progress_tasks: 0,
    waiting_tasks: 0,
    incoming_transfers: 0,
    ...overrides,
  };
}

const SECTIONS: PlantOverviewSection[] = [
  section({ section_id: 1, section_name: "Упаковка", sort_order: 80, done_percent: 75, newest_plan_date: "2026-11-28" }),
  section({ section_id: 2, section_name: "Пила", sort_order: 70, done_percent: 20, newest_plan_date: "2026-11-30" }),
  section({
    section_id: 3,
    section_name: "Анодирование",
    sort_order: 50,
    done_percent: 0,
    open_plans: 0,
    items_total: 0,
    newest_plan_date: null,
  }),
  section({ section_id: 4, section_name: "Сверловка", sort_order: 20, done_percent: 50, newest_plan_date: "2026-11-29" }),
];

function names(state: OverviewSortState): string[] {
  return sortOverviewSections(SECTIONS, state).map((item) => item.section_name);
}

describe("sortOverviewSections", () => {
  it("по умолчанию идёт по порядку справочника", () => {
    expect(names(DEFAULT_OVERVIEW_SORT)).toEqual([
      "Сверловка",
      "Анодирование",
      "Пила",
      "Упаковка",
    ]);
  });

  it("по дате: новые → старые, участки без планов в конце", () => {
    expect(names({ mode: "date", dateDirection: "desc" })).toEqual([
      "Пила",
      "Сверловка",
      "Упаковка",
      "Анодирование",
    ]);
  });

  it("по дате: старые → новые, участки без планов всё равно в конце", () => {
    expect(names({ mode: "date", dateDirection: "asc" })).toEqual([
      "Упаковка",
      "Сверловка",
      "Пила",
      "Анодирование",
    ]);
  });

  it("по выполнению: отстающие сверху, участки без планов в конце", () => {
    expect(names({ mode: "progress", dateDirection: "desc" })).toEqual([
      "Пила",
      "Сверловка",
      "Упаковка",
      "Анодирование",
    ]);
  });

  it("не мутирует исходный массив", () => {
    const before = SECTIONS.map((item) => item.section_id);
    sortOverviewSections(SECTIONS, { mode: "progress", dateDirection: "desc" });
    expect(SECTIONS.map((item) => item.section_id)).toEqual(before);
  });
});
