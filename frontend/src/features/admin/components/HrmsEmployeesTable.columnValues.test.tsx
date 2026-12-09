/**
 * Попапер «Подразделение» списка сотрудников (#540).
 *
 * Значения приходят с сервера по всей выборке, а не из загруженной страницы:
 * сотрудник с подразделением из соседней страницы раньше выглядел как
 * несуществующее значение. Фильтр самой колонки в запрос справочника не
 * уезжает — иначе список схлопнулся бы к выбранному.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listEmployees: vi.fn(),
  getEmployeeColumnValues: vi.fn(),
}));

import { getEmployeeColumnValues, listEmployees } from "../api";
import { HrmsEmployeesTable } from "./HrmsEmployeesTable";

const EMPLOYEE = {
  id: 1,
  hrms_id: 101,
  name: "Иванов Иван",
  tab_number: "0001",
  position: "Сварщик",
  department: "Цех только со страницы",
};

const renderTable = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <HrmsEmployeesTable />
    </QueryClientProvider>,
  );

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(listEmployees).mockResolvedValue({
    employees: [EMPLOYEE],
    total: 1,
    limit: 50,
    offset: 0,
    synced_at: null,
  });
  vi.mocked(getEmployeeColumnValues).mockResolvedValue({
    values: ["Цех А", "Цех Б"],
    total: 78,
    truncated: true,
  });
});

describe("HrmsEmployeesTable: справочник значений колонки", () => {
  it("попапер показывает серверный домен, а не значения страницы", async () => {
    renderTable();
    await screen.findByText("Цех только со страницы");
    const pageCellsBefore = screen.getAllByText("Цех только со страницы").length;

    fireEvent.click(screen.getByRole("button", { name: "Подразделение" }));

    await waitFor(() => expect(screen.getByText("Цех А")).toBeTruthy());
    expect(screen.getByText("Цех Б")).toBeTruthy();
    // Страничное значение в поповер не подмешалось: его копий столько же,
    // сколько в строке таблицы.
    expect(screen.getAllByText("Цех только со страницы").length).toBe(pageCellsBefore);
    // Обрезка видима: спрятанное значение неотличимо от несуществующего.
    expect(screen.getByText("показаны первые 2 из 78")).toBeTruthy();
  });

  it("в запрос справочника уходит колонка и поиск, но не фильтр самой колонки", async () => {
    renderTable();
    await waitFor(() => expect(listEmployees).toHaveBeenCalled());

    fireEvent.click(screen.getByRole("button", { name: "Подразделение" }));

    await waitFor(() => expect(getEmployeeColumnValues).toHaveBeenCalled());
    const params = vi.mocked(getEmployeeColumnValues).mock.calls.at(-1)?.[0];
    expect(params).toMatchObject({ column: "department", limit: 1000 });
    expect(params).not.toHaveProperty("department");
    expect(params).not.toHaveProperty("offset");
  });
});
