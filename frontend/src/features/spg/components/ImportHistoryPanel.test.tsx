// «Посмотреть» в истории импортов остатков (#239): колонка «Операции» несёт
// пятую ось ключа остатка (ADR-0055) и подписывается общим правилом
// `formatCompletedOperationsLabel`. Без неё две строки одного артикула, склада
// и размера с разными остатками читаются как дубль — ровно тот симптом, из-за
// которого ось и вводилась.
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/shared/api/stockImportHistory", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/stockImportHistory")>()),
  getStockImportBatches: vi.fn(),
  getStockImportBatch: vi.fn(),
  resolveImportRow: vi.fn(),
}));

vi.mock("@/shared/api/products", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/products")>()),
  suggestSourceNames: vi.fn(),
  searchProductsForAlias: vi.fn(),
}));

vi.mock("@/entities/auth/hooks/useAuth", () => ({
  useAuth: vi.fn(),
}));

vi.mock("@/shared/api/stock", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/stock")>()),
  getRemainderImportOperations: vi.fn(),
}));

import {
  getStockImportBatches,
  getStockImportBatch,
  resolveImportRow,
  type StockImportBatch,
  type StockImportBatchDetail,
  type StockImportRow,
} from "@/shared/api/stockImportHistory";
import { searchProductsForAlias, suggestSourceNames } from "@/shared/api/products";
import { useAuth, type AuthShellUser } from "@/entities/auth";
import { ImportHistoryPanel } from "./ImportHistoryPanel";

import { getRemainderImportOperations, type ImportOperationStep } from "@/shared/api/stock";

const operationStep = (overrides: Partial<ImportOperationStep> = {}): ImportOperationStep => ({
  sequence: 1,
  section_code: "PRESSING",
  section_name: "Прессование",
  operation_code: "WINDOW",
  operation_name: "Окно",
  is_significant: true,
  ...overrides,
});

const batch = (overrides: Partial<StockImportBatch> = {}): StockImportBatch => ({
  batch_id: 1,
  action_id: 10,
  status: "applied",
  legacy: false,
  clear_existing: false,
  filename: "остатки_28.09.xlsx",
  file_id: 5,
  sheet_name: "Лист1",
  location_id: 1,
  location_name: "Склад сырья",
  total_rows: 2,
  imported_rows: 2,
  skipped_rows: 0,
  skipped_zero_balance: 0,
  created_at: "2026-09-28T14:02:00Z",
  created_by_name: "Иван",
  rolled_back_at: null,
  deleted_at: null,
  can_rollback: true,
  rollback_blocked_reason: null,
  ...overrides,
});

/** Строка одного артикула, склада и размера; ось и остаток — параметры. */
const row = (overrides: Partial<StockImportRow> = {}): StockImportRow => ({
  row_id: 1,
  source_row_number: 2,
  sku: "OPS-460",
  matched_sku: null,
  product_id: 1,
  product_sku: "OPS-460",
  product_name: "Профиль",
  quantity: "10",
  source_code: null,
  source_quantity_m: null,
  dimensions_label: "2,7 м",
  target_section_id: 1,
  target_section_name: "Склад сырья",
  quality_state: "good",
  completed_operations: null,
  status: "valid",
  errors: [],
  warnings: [],
  raw_values: [],
  current_balance: "8888",
  ...overrides,
});

const asRole = (role: string) => {
  const user: AuthShellUser = { username: "u", full_name: "U", role };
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
};

const renderPanel = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <ImportHistoryPanel />
      </QueryClientProvider>
    </MemoryRouter>,
  );
};

/** Открыть диалог «посмотреть» и вернуть его строки: [шапка, …тело]. */
async function openDetail(): Promise<HTMLElement[]> {
  fireEvent.click(await screen.findByRole("button", { name: "Посмотреть" }));
  const dialog = await screen.findByRole("dialog");
  // Диалог открывается раньше ответа запроса: ждём готовую таблицу, а не
  // первый кадр с «Загрузка строк…».
  await within(dialog).findByRole("columnheader", { name: "Операции" });
  return within(dialog).getAllByRole("row");
}

/** Ячейки строки по именам колонок — шапка и тело обязаны совпадать. */
function cellsByHeader(rows: HTMLElement[]): Map<string, string> {
  const header = within(rows[0])
    .getAllByRole("columnheader")
    .map((cell) => cell.textContent ?? "");
  const body = within(rows[1])
    .getAllByRole("cell")
    .map((cell) => cell.textContent ?? "");
  return new Map(header.map((name, index) => [name, body[index] ?? ""]));
}

beforeEach(() => {
  vi.clearAllMocks();
  asRole("admin");
  vi.mocked(getRemainderImportOperations).mockResolvedValue([
    operationStep(),
    operationStep({
      sequence: 2,
      section_code: "SHOT_BLAST",
      section_name: "Дробеструй",
      operation_code: "SHOT",
      operation_name: "Дробеструйная",
    }),
  ]);
  // Подсказки отключены по умолчанию: их зовёт только окно сопоставления,
  // а тесты остальных сценариев не должны упираться в сетевой мок.
  vi.mocked(suggestSourceNames).mockResolvedValue([]);
  vi.mocked(searchProductsForAlias).mockResolvedValue([]);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("ImportHistoryPanel — счётчики пропусков", () => {
  it("показывает нулевой остаток из общего числа пропущенных", async () => {
    vi.mocked(getStockImportBatches).mockResolvedValue([
      batch({ imported_rows: 517, skipped_rows: 574, skipped_zero_balance: 574 }),
    ]);

    renderPanel();

    expect(await screen.findByText(/нулевой остаток: 574/)).toBeTruthy();
  });
});

describe("ImportHistoryPanel — «посмотреть»", () => {
  it("показывает ось операций и свои остатки у двух строк одного артикула", async () => {
    vi.mocked(getStockImportBatches).mockResolvedValue([batch()]);
    const detail: StockImportBatchDetail = {
      batch: batch(),
      rows: [
        row({ row_id: 1, source_row_number: 2, completed_operations: ["WINDOW"] }),
        row({
          row_id: 2,
          source_row_number: 3,
          completed_operations: ["SHOT"],
          current_balance: "4500",
        }),
      ],
    };
    vi.mocked(getStockImportBatch).mockResolvedValue(detail);

    renderPanel();
    const rows = await openDetail();

    expect(rows).toHaveLength(3);
    const first = cellsByHeader(rows);
    // Шапка несёт колонку и тело отвечает ей же, а не сдвигается на ячейку.
    expect(first.get("Операции")).toBe("Окно");
    expect(first.get("Текущий остаток")).toBe("8888");

    const headerNames = within(rows[0])
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent ?? "");
    const second = new Map(
      headerNames.map((name, index) => [
        name,
        within(rows[2]).getAllByRole("cell")[index]?.textContent ?? "",
      ]),
    );
    expect(second.get("Операции")).toBe("Дробеструйная");
    expect(second.get("Текущий остаток")).toBe("4500");
    // Один артикул, склад и размер — различаются ровно осью и остатком.
    expect(second.get("Артикул")).toBe(first.get("Артикул"));
    expect(second.get("Склад")).toBe(first.get("Склад"));
    expect(second.get("Размер")).toBe(first.get("Размер"));
    expect(second.get("Операции")).not.toBe(first.get("Операции"));
  });

  it("показывает код 1С и метры, а у ручного шаблона — прочерк", async () => {
    vi.mocked(getStockImportBatches).mockResolvedValue([batch()]);
    vi.mocked(getStockImportBatch).mockResolvedValue({
      batch: batch(),
      rows: [
        row({ row_id: 1, source_row_number: 2, source_code: "20933", source_quantity_m: "6391.0000" }),
        row({
          row_id: 2,
          source_row_number: 3,
          source_code: null,
          source_quantity_m: null,
          sku: "OPS-461",
          product_sku: "OPS-461",
        }),
      ],
    });

    renderPanel();
    const rows = await openDetail();

    const headerNames = within(rows[0])
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent ?? "");
    expect(headerNames).toContain("Код 1С");
    expect(headerNames).toContain("Метры");

    const first = cellsByHeader(rows);
    expect(first.get("Код 1С")).toBe("20933");
    // Метры — дробное количество (fmtQtyPrecise): хвостовые нули срезаны,
    // разделитель — запятая, как у остальных количеств.
    expect(first.get("Метры")).toBe("6391");

    const second = new Map(
      headerNames.map((name, index) => [
        name,
        within(rows[2]).getAllByRole("cell")[index]?.textContent ?? "",
      ]),
    );
    // Ручной шаблон метров и кода 1С не знает — «—», а не «0» (ADR-0040).
    expect(second.get("Код 1С")).toBe("—");
    expect(second.get("Метры")).toBe("—");
  });

  it("два пустых состояния оси печатают прочерк, но остаются двумя строками", async () => {
    vi.mocked(getStockImportBatches).mockResolvedValue([batch()]);
    vi.mocked(getStockImportBatch).mockResolvedValue({
      batch: batch(),
      rows: [
        row({ row_id: 1, source_row_number: 2, completed_operations: null }),
        row({ row_id: 2, source_row_number: 3, completed_operations: [] }),
      ],
    });

    renderPanel();
    const rows = await openDetail();

    expect(rows).toHaveLength(3);
    // Подпись ячейки одна — прочерк; различаются строки, а не их подписи
    // (ADR-0055 п.6): `null` и `[]` — разные ключи остатка.
    expect(cellsByHeader(rows).get("Операции")).toBe("—");

    const headerNames = within(rows[0])
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent ?? "");
    const opsIndex = headerNames.indexOf("Операции");
    expect(opsIndex).toBeGreaterThanOrEqual(0);
    expect(
      within(rows[2]).getAllByRole("cell")[opsIndex]?.textContent,
    ).toBe("—");
    expect(document.body.textContent).not.toContain("не зафиксировано");
    expect(document.body.textContent).not.toContain("без операций");
  });
});

// Сопоставление нераспознанной строки с артикулом (#527, спека §7, ADR-0089):
// решение принимает оператор, привязка не автоматическая. Список кандидатов
// не привязывает ничего сам — он только показывает id, артикул и имя.
describe("ImportHistoryPanel — сопоставление нераспознанной строки", () => {
  /** Строка, которую каскад импорта не разобрал: имени источника нет в базе. */
  const invalidRow = (overrides: Partial<StockImportRow> = {}): StockImportRow =>
    row({
      row_id: 1,
      source_row_number: 2,
      sku: "Уголок 50*50 3,0 алюминий",
      matched_sku: null,
      product_id: null,
      product_sku: null,
      product_name: null,
      status: "invalid",
      errors: ["SKU 'Уголок 50*50 3,0 алюминий' not found in database"],
      ...overrides,
    });

  const candidate = { id: 42, sku: "У5050", name: "Уголок 50*50" };

  const suggestions = (...items: { id: number; sku: string; name: string }[]) =>
    vi.mocked(suggestSourceNames).mockResolvedValue(items);

  /** Окно сопоставления поверх «Посмотреть»: два диалога, ищем по заголовку. */
  async function openResolve(): Promise<HTMLElement> {
    fireEvent.click(
      await screen.findByRole("button", { name: "Сопоставить с артикулом" }),
    );
    return screen.findByRole("dialog", { name: "Сопоставить строку с артикулом" });
  }

  it("показывает действие только у invalid-строки", async () => {
    vi.mocked(getStockImportBatches).mockResolvedValue([batch()]);
    vi.mocked(getStockImportBatch).mockResolvedValue({
      batch: batch(),
      rows: [invalidRow(), row({ row_id: 2, source_row_number: 3 })],
    });

    renderPanel();
    const rows = await openDetail();
    const dialog = rows[0].closest("[role='dialog']") as HTMLElement;

    // Действие одно — у нераспознанной строки; загруженной строке сопоставлять
    // нечего, и кнопка там читалась бы как «перепривязать» (ADR-0089 п.4).
    expect(
      within(dialog).getAllByRole("button", { name: "Сопоставить с артикулом" }),
    ).toHaveLength(1);
  });

  it("открывает окно с текстом строки и кандидатами id, sku и имени", async () => {
    vi.mocked(getStockImportBatches).mockResolvedValue([batch()]);
    vi.mocked(getStockImportBatch).mockResolvedValue({
      batch: batch(),
      rows: [invalidRow()],
    });
    suggestions(candidate);

    renderPanel();
    await openDetail();
    const dialog = await openResolve();

    // Поиск начинается с того, как источник назвал позицию, а не с пустого
    // поля: оператору остаётся проверить, а не перепечатывать наименование.
    const search = within(dialog).getByLabelText(
      "Текст строки или артикул",
    ) as HTMLInputElement;
    expect(search.value).toBe("Уголок 50*50 3,0 алюминий");

    const option = await within(dialog).findByRole("button", { name: /У5050/ });
    expect(option.textContent).toContain("Уголок 50*50");
    expect(suggestSourceNames).toHaveBeenCalledWith("Уголок 50*50 3,0 алюминий");
  });

  it("у строки ОСВ ищет по тексту строки, когда ячейка «Артикул» пуста", async () => {
    vi.mocked(getStockImportBatches).mockResolvedValue([batch()]);
    // ОСВ: `sku` появляется только после матча, поэтому у нераспознанной
    // строки он пуст, а наименование лежит в исходных значениях строки.
    vi.mocked(getStockImportBatch).mockResolvedValue({
      batch: batch(),
      rows: [
        invalidRow({
          sku: "",
          source_code: "20933",
          raw_values: ["20933", "Уголок 50*50 3,0 алюминий", "", "6391"],
        }),
      ],
    });
    suggestions(candidate);

    renderPanel();
    await openDetail();
    const dialog = await openResolve();

    const search = within(dialog).getByLabelText(
      "Текст строки или артикул",
    ) as HTMLInputElement;
    expect(search.value).toBe("20933 Уголок 50*50 3,0 алюминий 6391");
    expect(await within(dialog).findByRole("button", { name: /У5050/ })).toBeTruthy();
  });

  it("выбор кандидата отправляет resolve с батчем, строкой и артикулом", async () => {
    vi.mocked(getStockImportBatches).mockResolvedValue([batch()]);
    vi.mocked(getStockImportBatch).mockResolvedValue({
      batch: batch(),
      rows: [invalidRow()],
    });
    suggestions(candidate);
    vi.mocked(resolveImportRow).mockResolvedValue(
      invalidRow({
        product_id: 42,
        product_sku: "У5050",
        product_name: "Уголок 50*50",
        matched_sku: "У5050",
        status: "valid",
        errors: [],
      }),
    );

    renderPanel();
    await openDetail();
    const dialog = await openResolve();
    fireEvent.click(await within(dialog).findByRole("button", { name: /У5050/ }));

    expect(
      await within(dialog).findByText(/Строка сопоставлена с артикулом/),
    ).toBeTruthy();
    expect(resolveImportRow).toHaveBeenCalledWith(1, 1, 42);
  });

  it("конфликт 409 показывает оба SKU, а не глотает причину", async () => {
    vi.mocked(getStockImportBatches).mockResolvedValue([batch()]);
    vi.mocked(getStockImportBatch).mockResolvedValue({
      batch: batch(),
      rows: [invalidRow()],
    });
    suggestions(candidate);
    vi.mocked(resolveImportRow).mockRejectedValue({
      response: {
        status: 409,
        data: {
          detail: {
            code: "source_code_conflict",
            error:
              "Код 20933 привязан к У5050, выбран У1212: перепривязка кода — отдельное действие",
            product_sku: "У1212",
            conflicting_sku: "У5050",
          },
        },
      },
    });

    renderPanel();
    await openDetail();
    const dialog = await openResolve();
    fireEvent.click(await within(dialog).findByRole("button", { name: /У5050/ }));

    const error = await within(dialog).findByRole("alert");
    expect(error.textContent).toContain("У5050");
    expect(error.textContent).toContain("У1212");
    // Ошибка не закрывает окно: оператор выбирает другой артикул сам.
    expect(within(dialog).getByLabelText("Текст строки или артикул")).toBeTruthy();
  });

  it("после успеха строка в «Посмотреть» становится valid, предупреждение видно", async () => {
    const skippedWarning =
      "Строка была в реестре исключений — запись снята: позиция теперь сопоставляется с артикулом";
    const updated = invalidRow({
      product_id: 42,
      product_sku: "У5050",
      product_name: "Уголок 50*50",
      matched_sku: "У5050",
      status: "valid",
      errors: [],
      warnings: [skippedWarning],
    });
    vi.mocked(getStockImportBatches).mockResolvedValue([batch()]);
    vi.mocked(getStockImportBatch).mockResolvedValue({
      batch: batch(),
      rows: [invalidRow()],
    });
    suggestions(candidate);
    // Сервер после resolve отдаёт уже обновлённую строку — UI берёт её ответ,
    // а не пересчитывает состояние на месте.
    vi.mocked(resolveImportRow).mockImplementation(async () => {
      vi.mocked(getStockImportBatch).mockResolvedValue({
        batch: batch(),
        rows: [updated],
      });
      return updated;
    });

    renderPanel();
    await openDetail();
    const dialog = await openResolve();
    fireEvent.click(await within(dialog).findByRole("button", { name: /У5050/ }));

    // Снятие записи реестра исключений — не тихая деталь: оператор видит, что
    // следующая заливка больше не пропустит эту позицию (ADR-0089 п.5).
    expect(await within(dialog).findByText(skippedWarning)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Готово" }));

    const detail = await screen.findByRole("dialog", { name: /Импорт:/ });
    const rows = within(detail).getAllByRole("row");
    const headerNames = within(rows[0])
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent ?? "");
    const body = new Map(
      headerNames.map((name, index) => [
        name,
        within(rows[1]).getAllByRole("cell")[index]?.textContent ?? "",
      ]),
    );
    expect(body.get("Артикул")).toContain("У5050");
    expect(body.get("Вердикт")).toBe("загружена");
  });
});
