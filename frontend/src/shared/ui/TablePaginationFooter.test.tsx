// @vitest-environment happy-dom

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { TablePaginationFooter } from "./TablePaginationFooter";

function renderFooter(total: number) {
  return render(
    <TablePaginationFooter
      page={1}
      totalPages={Math.max(1, Math.ceil(total / 200))}
      total={total}
      shownCount={Math.min(total, 200)}
      limit={200}
      onPageChange={vi.fn()}
      onLimitChange={vi.fn()}
    />,
  );
}

describe("TablePaginationFooter", () => {
  it("не рисуется меньше 200 строк — порог футера равен минимальному размеру страницы (#552)", () => {
    const { container } = renderFooter(199);
    expect(container.innerHTML).toBe("");
  });

  it("появляется уже на 200 строках и не предлагает 50/100", async () => {
    renderFooter(200);

    expect(screen.getByText("На странице:")).toBeTruthy();
    fireEvent.click(screen.getByLabelText("Количество записей на странице"));

    const options = await screen.findAllByRole("option");
    expect(options.map((option) => option.textContent)).toEqual(["200", "500"]);
  });
});
