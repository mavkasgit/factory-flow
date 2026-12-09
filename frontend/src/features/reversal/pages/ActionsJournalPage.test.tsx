import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("@/shared/api/actions", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/actions")>()),
  getActions: vi.fn(),
  // Дерево цепочки спрашивает открытый диалог строки; без мока запрос уходит
  // в реальный `/api/actions/1/tree` и прогон печатает `ECONNREFUSED :3000`.
  getActionTree: vi.fn(),
}));

// `JournalRowOperations` читает роль: откат импорта остатков показывается
// только админу (ADR-0052 п.6). Здесь дефолт — админ, чтобы проверки
// кнопок остальных типов шли не про роль.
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
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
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
    items: [
      makeAction(),
      makeAction({
        id: 2,
        action_type: "task_complete",
        status: "reversed",
        ref_id: 7,
      }),
    ],
    total: 2,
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

describe("ActionsJournalPage", () => {
  it("рендерит таблицу действий со статус-бейджами", async () => {
    renderPage();

    await screen.findByTestId("action-row-1");
    expect(screen.getByTestId("action-row-2")).toBeTruthy();
    expect(screen.getByText("Передача отправлена")).toBeTruthy();
    expect(screen.getByText("Активно")).toBeTruthy();
    expect(screen.getByText("Отменено")).toBeTruthy();
    expect(screen.getByText("#42")).toBeTruthy();
    expect(getActions).toHaveBeenCalledTimes(1);
    // Журнал действий пагинируется своей парой page/page_size: минимальный
    // размер страницы — 200, как и у остальных списков (#552).
    expect(getActions).toHaveBeenCalledWith(
      expect.objectContaining({ page_size: 200 }),
    );
  });

  it("неизвестный тип действия с сервера показывается как есть", async () => {
    // Тип приходит строкой: новый вид действия в бэке не должен ни падать, ни
    // печататься пустотой — оператор обязан увидеть, что именно пришло.
    vi.mocked(getActions).mockResolvedValue({
      items: [makeAction({ id: 9, action_type: "quality_recheck" })],
      total: 1,
      page: 1,
      page_size: 50,
    });
    renderPage();

    await screen.findByTestId("action-row-9");
    expect(screen.getByText("quality_recheck")).toBeTruthy();
  });

  it("фильтр по статусу перезапрашивает список со статусом", async () => {
    renderPage();
    await screen.findByTestId("action-row-1");

    // Radix Select — открываем кликом по триггеру и выбираем опцию
    fireEvent.click(screen.getByTestId("filter-status"));
    const option = await screen.findByRole("option", { name: "Активно" });
    fireEvent.click(option);

    await waitFor(() => {
      expect(getActions).toHaveBeenLastCalledWith(
        expect.objectContaining({ status: "active" }),
      );
    });
  });

  it("Отменить доступно только для active, Изменить — только transfer_send+active", async () => {
    renderPage();
    await screen.findByTestId("action-row-1");

    const reverseActive = screen.getByTestId("reverse-button-1") as HTMLButtonElement;
    const amendActive = screen.getByTestId("amend-button-1") as HTMLButtonElement;
    expect(reverseActive.disabled).toBe(false);
    expect(amendActive.disabled).toBe(false); // transfer_send + active

    const reverseReversed = screen.getByTestId("reverse-button-2") as HTMLButtonElement;
    const amendReversed = screen.getByTestId("amend-button-2") as HTMLButtonElement;
    expect(reverseReversed.disabled).toBe(true); // status=reversed
    expect(amendReversed.disabled).toBe(true); // не transfer_send
  });

  it("кнопка дерева открывает диалог цепочки", async () => {
    renderPage();
    await screen.findByTestId("action-row-1");

    fireEvent.click(screen.getByTestId("tree-button-1"));
    await screen.findByTestId("tree-dialog");
    expect(screen.getByText("Цепочка действия #1")).toBeTruthy();
  });

  it("пустой список — заглушка «Действия не найдены»", async () => {
    vi.mocked(getActions).mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 50,
    });
    renderPage();
    await screen.findByText("Действия не найдены");
  });

  it("статус purged (#118) не роняет раздел — бейдж «Очищено»", async () => {
    vi.mocked(getActions).mockResolvedValue({
      items: [makeAction({ id: 3, status: "purged" })],
      total: 1,
      page: 1,
      page_size: 50,
    });
    renderPage();

    await screen.findByTestId("action-row-3");
    expect(screen.getByText("Очищено")).toBeTruthy();
  });

  it("неизвестный статус с сервера показывается как есть, а не роняет раздел", async () => {
    // Сервер отдаёт status строкой: новый статус в бэке не должен убивать
    // весь раздел через errorElement.
    vi.mocked(getActions).mockResolvedValue({
      items: [makeAction({ id: 4, status: "archived" as JournalAction["status"] })],
      total: 1,
      page: 1,
      page_size: 50,
    });
    renderPage();

    await screen.findByTestId("action-row-4");
    expect(screen.getByText("archived")).toBeTruthy();
  });

  it("#282: строка выдачи печатает № передачи, количество и номер выдачи", async () => {
    // Без них «Отмены действий» показывали строку «Передача» без цифр и без
    // группировки выдач. Сервер дополняет `transfer_send` эти поля.
    vi.mocked(getActions).mockResolvedValue({
      items: [
        makeAction({
          id: 20,
          action_type: "transfer_send",
          quantity: "12",
          transfer_no: "T-20",
          issue_no: "ISSUE-9",
        }),
      ],
      total: 1,
      page: 1,
      page_size: 50,
    });
    renderPage();

    await screen.findByTestId("action-row-20");
    expect(screen.getByTestId("action-transfer-no-20").textContent).toContain("T-20");
    expect(screen.getByTestId("action-quantity-20").textContent).toContain("12");
    expect(screen.getByTestId("action-issue-no-20").textContent).toContain("ISSUE-9");
  });
});
