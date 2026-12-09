/**
 * Сортировка журнала действий (#541).
 *
 * Экран получил `?sort=`: клик по шапке пересортировывает весь набор на
 * сервере, а не загруженную страницу. Дефолт без параметра остаётся прежним
 * (`id:desc`) и живёт в бэкенде — сеять его в состояние таблицы нельзя: тогда
 * первый клик по другой колонке добавлял бы её вторым приоритетом, и порядок
 * не менялся бы вовсе.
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

import { getActions, getActionTree, type JournalAction } from "@/shared/api/actions";
import { useAuth, type AuthShellUser } from "@/entities/auth";
import { ActionsJournalPage } from "./ActionsJournalPage";

const makeAction = (overrides: Partial<JournalAction> = {}): JournalAction => ({
  id: 1,
  action_type: "transfer_send",
  ref_id: 42,
  actor: "Иван",
  status: "active",
  depends_on: [],
  created_at: "2026-08-20T10:00:00Z",
  ...overrides,
});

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
    items: [makeAction()],
    total: 1,
    page: 1,
    page_size: 50,
  });
  vi.mocked(getActionTree).mockResolvedValue({
    root: {
      id: 1,
      action_type: "transfer_send",
      ref_id: 42,
      status: "active",
      depends_on: [],
      children: [],
    },
    total_nodes: 1,
  });
});

describe("ActionsJournalPage: сортировка", () => {
  it("без выбора колонки параметра нет — действует серверный дефолт id:desc", async () => {
    renderPage();
    await screen.findByTestId("action-row-1");

    const firstParams = vi.mocked(getActions).mock.calls[0]?.[0];
    expect(firstParams?.sort).toBeUndefined();
  });

  it("клик по шапке отправляет sort по выбранной колонке", async () => {
    renderPage();
    await screen.findByTestId("action-row-1");

    fireEvent.click(screen.getByRole("button", { name: /Инициатор, сортировка/ }));

    await waitFor(() =>
      expect(getActions).toHaveBeenLastCalledWith(
        expect.objectContaining({ sort: "actor:desc" }),
      ),
    );
  });

  it("второй клик переключает направление, не теряя поле", async () => {
    renderPage();
    await screen.findByTestId("action-row-1");

    const sortButton = screen.getByRole("button", { name: /Инициатор, сортировка/ });
    fireEvent.click(sortButton);
    await waitFor(() =>
      expect(getActions).toHaveBeenLastCalledWith(
        expect.objectContaining({ sort: "actor:desc" }),
      ),
    );

    fireEvent.click(sortButton);
    await waitFor(() =>
      expect(getActions).toHaveBeenLastCalledWith(
        expect.objectContaining({ sort: "actor:asc" }),
      ),
    );
  });
});
