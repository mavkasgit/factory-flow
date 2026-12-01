/**
 * Справочник значений попаперов журнала действий (#541).
 *
 * Значения приходят с сервера по всей выборке: тип действия с соседней страницы
 * раньше выглядел несуществующим, потому что список собирался из загруженных
 * строк. Фильтр самой колонки в запрос справочника не уходит, соседний —
 * уходит.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("@/shared/api/actions", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/actions")>()),
  getActions: vi.fn(),
  getActionTree: vi.fn(),
  getActionColumnValues: vi.fn(),
}));
vi.mock("@/entities/auth/hooks/useAuth", () => ({ useAuth: vi.fn() }));

import {
  getActionColumnValues,
  getActions,
  type JournalAction,
} from "@/shared/api/actions";
import { useAuth, type AuthShellUser } from "@/entities/auth";
import { ActionsJournalPage } from "./ActionsJournalPage";

const PAGE_ACTION: JournalAction = {
  id: 1,
  action_type: "transfer_send",
  ref_id: 42,
  actor: "Иван",
  status: "active",
  depends_on: [],
  created_at: "2026-08-20T10:00:00Z",
};

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ActionsJournalPage />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  const user: AuthShellUser = { username: "u", full_name: "U", role: "admin" };
  vi.mocked(useAuth).mockReturnValue({
    user,
    rolesCatalog: [],
    roleLabel: (r: string) => r,
    roleSections: () => [],
    isAuthenticated: true,
    isLoading: false,
    loginWithToken: vi.fn(),
    logout: vi.fn(),
    refreshUser: vi.fn(),
  });
  vi.mocked(getActions).mockResolvedValue({
    items: [PAGE_ACTION],
    total: 1,
    page: 1,
    page_size: 50,
  });
  vi.mocked(getActionColumnValues).mockResolvedValue({
    values: ["final_release"],
    total: 78,
    truncated: true,
  });
});

describe("ActionsJournalPage: справочник значений колонки", () => {
  it("попапер действия показывает серверный домен, а не значения страницы", async () => {
    renderPage();
    await screen.findByTestId("action-row-1");

    fireEvent.click(screen.getByRole("button", { name: "Действие" }));

    // `final_release` на странице нет — он приехал справочником; подпись
    // рисует `valueLabel`, фильтрует колонка кодом.
    expect(await screen.findByRole("button", { name: "Финальный выпуск" })).toBeTruthy();
    expect(screen.getByText("показаны первые 1 из 78")).toBeTruthy();
  });

  it("в запрос справочника не уходит фильтр самой колонки, соседний — уходит", async () => {
    renderPage();
    await screen.findByTestId("action-row-1");

    fireEvent.click(screen.getByTestId("filter-status"));
    fireEvent.click(await screen.findByRole("option", { name: "Активно" }));
    await waitFor(() =>
      expect(getActions).toHaveBeenLastCalledWith(
        expect.objectContaining({ status: "active" }),
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "Действие" }));

    await waitFor(() => expect(getActionColumnValues).toHaveBeenCalled());
    const params = vi.mocked(getActionColumnValues).mock.calls.at(-1)?.[0];
    expect(params).toMatchObject({
      column: "action_type",
      status: "active",
      limit: 1000,
    });
    expect(params).not.toHaveProperty("action_type");
    expect(params).not.toHaveProperty("page");
    expect(params).not.toHaveProperty("offset");
  });

  it("статус тоже берёт значения с сервера, а не из строк страницы", async () => {
    renderPage();
    await screen.findByTestId("action-row-1");

    fireEvent.click(screen.getByRole("button", { name: "Статус" }));

    await waitFor(() =>
      expect(getActionColumnValues).toHaveBeenCalledWith(
        expect.objectContaining({ column: "status" }),
      ),
    );
  });
});
