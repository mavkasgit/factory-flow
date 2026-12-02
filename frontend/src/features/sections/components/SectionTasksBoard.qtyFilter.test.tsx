/**
 * Фильтр числовой колонки доски «Участки» (#547).
 *
 * До #547 количества были `clientOnly`: и список попавера, и предикат фильтра
 * считались по загруженной странице. Теперь значение уезжает серверным
 * параметром (`remaining`, `planned_qty`, …), список приходит из справочника,
 * а строки страницы клиентский предикат по количеству не трогает — иначе
 * значение с соседней страницы не нашло бы своих строк.
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { SectionBoardQueryParams, SectionBoardTask } from "@/shared/api/shopfloor";
import type { PageLimitOption } from "@/shared/hooks/usePaginatedTableQuery";
import { SectionTasksBoard } from "./SectionTasksBoard";
import type { GroupingProfile } from "../lib/groupingProfiles";

const PROFILE: GroupingProfile = { id: "sku", name: "Артикул", criteria: ["productSku"] };

const TASK: SectionBoardTask = {
  id: 1,
  product_id: 1,
  product_sku: "PAGE-ONLY",
  section_plan_line_id: 1,
  plan_position_id: 1,
  route_step_id: 1,
  sequence: 1,
  operation_code: "op",
  operation_name: "Операция",
  is_significant: true,
  planned_quantity: "10",
  status: "ready",
  cache: {
    available_quantity: "10",
    issued_quantity: "0",
    completed_quantity: "0",
    transferred_quantity: "0",
    received_quantity: "0",
    rejected_quantity: "0",
    remaining_quantity: "10",
  },
  previous_stage: null,
  next_task_id: null,
  next_task_status: null,
  next_operation_name: null,
  source_ref: null,
  source_payload: {},
  source_fingerprint: null,
  input_sku: "PAGE-ONLY",
  output_sku: "PAGE-ONLY",
  display_sku: "PAGE-ONLY",
  route_history: [],
  route_history_after: [],
  route_history_full: [],
  route_history_after_full: [],
  operation_codes: [],
  operation_names: [],
};

type RemainingQuery = Pick<SectionBoardQueryParams, "remaining">;

function renderBoard(
  filterValueOptions?: Partial<Record<"remainingQty", string[]>>,
  filterValueTotals?: Partial<Record<"remainingQty", number>>,
) {
  const onServerQueryChange = vi.fn<(query: RemainingQuery) => void>();
  render(
    <SectionTasksBoard
      tasks={[TASK]}
      total={1}
      isLoading={false}
      mode={{ active: true, waiting: true, completed: false }}
      onModeChange={vi.fn()}
      onAction={vi.fn()}
      profile={PROFILE}
      filterValueOptions={filterValueOptions}
      filterValueTotals={filterValueTotals}
      page={1}
      setPage={vi.fn()}
      limit={200 as PageLimitOption}
      setLimit={vi.fn()}
      totalPages={1}
      rangeLabel=""
      onServerQueryChange={onServerQueryChange}
    />,
  );
  return onServerQueryChange;
}

afterEach(cleanup);

describe("поповер «Остаток»: значение из серверного справочника", () => {
  it("показывает значение с другой страницы, а не только загруженную", () => {
    renderBoard({ remainingQty: ["77"] }, { remainingQty: 60 });
    const pageValuesBefore = screen.getAllByText("10").length;

    fireEvent.click(screen.getByText("Остаток"));

    expect(screen.getByText("77")).toBeTruthy();
    expect(screen.getByText("показаны первые 1 из 60")).toBeTruthy();
    // Страничное значение в поповер не подмешалось.
    expect(screen.getAllByText("10").length).toBe(pageValuesBefore);
  });

  it("выбор значения уходит параметром запроса, а строку страницы не прячет", () => {
    const onServerQueryChange = renderBoard({ remainingQty: ["77"] });

    fireEvent.click(screen.getByText("Остаток"));
    fireEvent.click(screen.getByText("77"));

    // Серверное имя и числовой род значения: контракт запроса — `remaining: number`.
    expect(onServerQueryChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ remaining: 77 }),
    );
    // Строка с остатком 10 остаётся: фильтр сужает выборку на сервере, а не
    // предикат по загруженным строкам.
    expect(screen.getByText("PAGE-ONLY")).toBeTruthy();
  });
});
