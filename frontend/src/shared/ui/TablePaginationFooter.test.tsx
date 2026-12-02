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
  it("не рисуется на 200 строках — футер начинается там, где выбор размера осмыслен (#552)", () => {
    const { container } = renderFooter(200);
    expect(container.innerHTML).toBe("");
  });

  it("появляется при 201 строке и не предлагает 50/100", async () => {
    renderFooter(201);

    expect(screen.getByText("На странице:")).toBeTruthy();
    fireEvent.click(screen.getByLabelText("Количество записей на странице"));

    const options = await screen.findAllByRole("option");
    expect(options.map((option) => option.textContent)).toEqual(["200", "500"]);
  });
});
