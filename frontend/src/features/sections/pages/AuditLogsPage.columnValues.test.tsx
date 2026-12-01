/**
 * Попаперы журнала аудита (#540).
 *
 * Значения приходят с сервера по всей выборке: артикул, участок, действие и
 * тип сущности с соседней страницы раньше выглядели несуществующими. Тип
 * сущности сервер отдаёт кодом (`work_task`), а оператор видит подпись
 * (`Задание`) — её и печатает `valueLabel`.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/shared/api/auditLogs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/auditLogs")>()),
  getAuditLogs: vi.fn(),
  getAuditLogColumnValues: vi.fn(),
}));

import {
  getAuditLogColumnValues,
  getAuditLogs,
  type AuditLogEntry,
  type AuditLogsResponse,
} from "@/shared/api/auditLogs";
import { AuditLogsPage } from "./AuditLogsPage";

const ENTRY: AuditLogEntry = {
  id: 1,
  created_at: "2026-10-03T10:15:00",
  user_id: 7,
  user_name: "Иван Петров",
  status: "success",
  title: "Задание #42",
  message: "Операция «Сборка» завершена",
  section_id: 3,
  section_name: "Сборка",
  section_code: "SB",
  task_ids: "42",
  product_sku: "PAGE-ONLY",
  operation_name: "Сборка",
  qty_text: "10 шт",
  comment: null,
  error_details: null,
  action: "task_complete",
  entity_type: "work_task",
  entity_id: 42,
  changes: null,
};

const RESPONSE: AuditLogsResponse = {
  items: [ENTRY],
  task_statuses: {},
  counts: { all: 1, success: 1, error: 0, info: 0 },
  total: 1,
};

function renderPage() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AuditLogsPage />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getAuditLogs).mockResolvedValue(RESPONSE);
  vi.mocked(getAuditLogColumnValues).mockResolvedValue({
    values: ["SERVER-A", "SERVER-B"],
    total: 78,
    truncated: true,
  });
});

describe("AuditLogsPage: справочник значений колонки", () => {
  it("попапер артикула показывает серверный домен, а не значения страницы", async () => {
    renderPage();
    await screen.findByTestId("audit-row-1");
    const pageCellsBefore = screen.getAllByText("PAGE-ONLY").length;

    fireEvent.click(screen.getByRole("button", { name: "Артикул" }));

    await waitFor(() => expect(screen.getByText("SERVER-A")).toBeTruthy());
    expect(screen.getByText("SERVER-B")).toBeTruthy();
    expect(screen.getAllByText("PAGE-ONLY").length).toBe(pageCellsBefore);
    expect(screen.getByText("показаны первые 2 из 78")).toBeTruthy();
  });

  it("в запрос справочника не уходит фильтр самой колонки", async () => {
    renderPage();
    await screen.findByTestId("audit-row-1");

    fireEvent.click(screen.getByRole("button", { name: "Артикул" }));

    await waitFor(() => expect(getAuditLogColumnValues).toHaveBeenCalled());
    const params = vi.mocked(getAuditLogColumnValues).mock.calls.at(-1)?.[0];
    expect(params).toMatchObject({ column: "product_sku", limit: 1000 });
    expect(params).not.toHaveProperty("product_sku");
    expect(params).not.toHaveProperty("offset");
  });

  it("тип сущности печатается подписью, а фильтрует кодом", async () => {
    vi.mocked(getAuditLogColumnValues).mockResolvedValue({
      values: ["work_task"],
      total: 1,
      truncated: false,
    });
    renderPage();
    await screen.findByTestId("audit-row-1");

    fireEvent.click(screen.getByRole("button", { name: "Сущность" }));

    const value = await screen.findByRole("button", { name: "Задание" });
    fireEvent.click(value);

    await waitFor(() => {
      expect(getAuditLogs).toHaveBeenLastCalledWith(
        expect.objectContaining({ entity_type: "work_task" }),
      );
    });
  });

  it("«Дата и время» попапера не имеет: справочника у неё нет", async () => {
    renderPage();
    await screen.findByTestId("audit-row-1");

    expect(screen.queryByRole("button", { name: "Дата и время" })).toBeNull();
  });
});
