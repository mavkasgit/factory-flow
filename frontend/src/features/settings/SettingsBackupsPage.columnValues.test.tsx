/**
 * Попаперы списка резервных копий (#540).
 *
 * Бэкапы — файлы на диске: значения строятся из того же списка, что и строки,
 * но без пагинации. Страница показывает одну копию, попапер — весь домен.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/entities/auth/hooks/usePermission", () => ({
  usePermission: vi.fn(),
}));

vi.mock("@/entities/backup/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/entities/backup/api")>()),
  fetchBackups: vi.fn(),
  fetchBackupConfig: vi.fn(),
  fetchCurrentPreview: vi.fn(),
  fetchBackupColumnValues: vi.fn(),
}));

import { usePermission, type UsePermissionResult } from "@/entities/auth";
import {
  fetchBackupColumnValues,
  fetchBackupConfig,
  fetchBackups,
  fetchCurrentPreview,
} from "@/entities/backup/api";
import type { BackupPreview } from "@/entities/backup/types";
import { BackupsPage } from "./SettingsBackupsPage";

const renderPage = () =>
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <BackupsPage />
      </QueryClientProvider>
    </MemoryRouter>,
  );

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(usePermission).mockReturnValue({ canEditSettings: true } as UsePermissionResult);
  vi.mocked(fetchBackups).mockResolvedValue({
    items: [
      {
        filename: "page-only.zip",
        db_name: "ktm2000",
        backup_type: "manual",
        size: 100,
        created_at: "2026-10-03T10:15:00+00:00",
        comment: "",
      },
    ],
    total: 78,
    limit: 50,
    offset: 0,
  });
  vi.mocked(fetchBackupConfig).mockResolvedValue({
    db_name: "ktm2000",
    auto_enabled: false,
    time_of_day: "23:00",
  });
  vi.mocked(fetchCurrentPreview).mockResolvedValue(null as unknown as BackupPreview);
  vi.mocked(fetchBackupColumnValues).mockResolvedValue({
    values: ["server-a.zip", "server-b.zip"],
    total: 78,
    truncated: true,
  });
});

describe("BackupsPage: справочник значений колонки", () => {
  it("попапер имени файла показывает серверный домен, а не страницу", async () => {
    renderPage();
    await screen.findByText("page-only.zip");
    const pageCellsBefore = screen.getAllByText("page-only.zip").length;

    fireEvent.click(screen.getByRole("button", { name: "Имя файла" }));

    await waitFor(() => expect(screen.getByText("server-a.zip")).toBeTruthy());
    expect(screen.getByText("server-b.zip")).toBeTruthy();
    expect(screen.getAllByText("page-only.zip").length).toBe(pageCellsBefore);
    expect(screen.getByText("показаны первые 2 из 78")).toBeTruthy();
  });

  it("в запрос справочника не уезжают фильтр колонки и пагинация", async () => {
    renderPage();
    await waitFor(() => expect(fetchBackups).toHaveBeenCalled());

    fireEvent.click(screen.getByRole("button", { name: "Имя файла" }));

    await waitFor(() => expect(fetchBackupColumnValues).toHaveBeenCalled());
    const params = vi.mocked(fetchBackupColumnValues).mock.calls.at(-1)?.[0];
    expect(params).toMatchObject({ column: "filename", limit: 1000 });
    expect(params).not.toHaveProperty("filename");
    expect(params).not.toHaveProperty("offset");
  });
});
