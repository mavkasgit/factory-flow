// Карточка артикула: блок «Внешние наименования» (#528, ADR-0089).
//
// Реестр — отдельный ресурс карточки (source-names API): он живёт мимо общей
// кнопки «Сохранить», поэтому добавление и удаление обязаны обновлять список
// сразу, без F5. Конфликт привязки (409) — не «немая» ошибка: оператор видит
// причину, которую вернул сервер.
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/features/references/api", () => ({
  listDimensionTypes: vi.fn().mockResolvedValue([]),
  listProductDimensions: vi.fn().mockResolvedValue([]),
}));

vi.mock("@/shared/api/products", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/products")>()),
  listProductPairs: vi.fn().mockResolvedValue([]),
  searchProductsForAlias: vi.fn().mockResolvedValue([]),
  uploadProductPhoto: vi.fn(),
  listSourceNames: vi.fn(),
  addSourceName: vi.fn(),
  deleteSourceName: vi.fn(),
}));

vi.mock("@/shared/api/hangerCalc", () => ({
  calcHanger: vi.fn().mockResolvedValue({ results: [] }),
  calcPairedHanger: vi.fn().mockResolvedValue({ results: [] }),
}));

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  addSourceName,
  deleteSourceName,
  listSourceNames,
  type Product,
  type SourceName,
} from "@/shared/api/products";
import { makeProduct as makeProductFixture } from "../lib/productFixture";
import { CatalogForm } from "./CatalogForm";

const makeProduct = (overrides: Partial<Product> = {}): Product =>
  makeProductFixture({
    id: 224,
    sku: "Кр.труба 20мм",
    name: "Круглая труба 20 мм",
    ...overrides,
  });

const makeSourceName = (overrides: Partial<SourceName> = {}): SourceName => ({
  id: 1,
  name_raw: "У5050",
  name_norm: "у5050",
  source: "manual",
  created_at: "2026-12-01T10:00:00Z",
  ...overrides,
});

const sourceNamesSection = () =>
  within(screen.getByTestId("product-source-names-section"));

const renderForm = (product: Product) => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <CatalogForm product={product} mode="edit" onSave={vi.fn()} onCancel={() => {}} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
};

const conflictError = (detail: string) => ({
  response: { status: 409, data: { detail } },
});

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(listSourceNames).mockResolvedValue([]);
});

describe("CatalogForm: внешние наименования", () => {
  it("показывает список из API", async () => {
    vi.mocked(listSourceNames).mockResolvedValue([
      makeSourceName({ id: 1, name_raw: "У5050", name_norm: "у5050" }),
      makeSourceName({ id: 2, name_raw: "Кр.труба 20мм", name_norm: "кр.труба 20мм" }),
    ]);

    renderForm(makeProduct());

    expect(await screen.findByText("У5050")).toBeTruthy();
    expect(screen.getByText("Кр.труба 20мм")).toBeTruthy();
    expect(listSourceNames).toHaveBeenCalledWith(224);
  });

  it("добавляет наименование и обновляет список без перезагрузки", async () => {
    vi.mocked(addSourceName).mockResolvedValue(makeSourceName());

    renderForm(makeProduct());

    fireEvent.change(await screen.findByLabelText("Внешнее наименование"), {
      target: { value: "Круглая труба 20 мм 3,0 алюминий" },
    });
    fireEvent.click(sourceNamesSection().getByRole("button", { name: "Добавить внешнее наименование" }));

    await waitFor(() =>
      expect(addSourceName).toHaveBeenCalledWith(224, "Круглая труба 20 мм 3,0 алюминий"),
    );
    // Инвалидация запроса карточки — это и есть «без F5»: список перечитан.
    await waitFor(() => expect(listSourceNames).toHaveBeenCalledTimes(2));
    expect((screen.getByLabelText("Внешнее наименование") as HTMLInputElement).value).toBe("");
  });

  it("удаляет строку и обновляет список без перезагрузки", async () => {
    vi.mocked(listSourceNames).mockResolvedValue([
      makeSourceName({ id: 1, name_raw: "У5050", name_norm: "у5050" }),
      makeSourceName({ id: 2, name_raw: "У1212", name_norm: "у1212" }),
    ]);
    vi.mocked(deleteSourceName).mockResolvedValue(undefined);

    renderForm(makeProduct());

    fireEvent.click(await screen.findByRole("button", { name: "Удалить У5050" }));

    await waitFor(() => expect(deleteSourceName).toHaveBeenCalledWith(224, 1));
    await waitFor(() => expect(listSourceNames).toHaveBeenCalledTimes(2));
  });

  it("показывает ошибку загрузки списка, а не пустой реестр", async () => {
    vi.mocked(listSourceNames).mockRejectedValue({
      response: { status: 500, data: { detail: "Сервис недоступен" } },
    });

    renderForm(makeProduct());

    expect(await screen.findByText(/Не удалось загрузить внешние наименования/)).toBeTruthy();
    expect(screen.getByText(/Сервис недоступен/)).toBeTruthy();
  });

  it("показывает причину конфликта 409, а не глотает ошибку", async () => {
    const detail =
      "Наименование 'У5050' уже привязано к артикулу ЧУЖОЙ-52; перепривязка — отдельное действие";
    vi.mocked(addSourceName).mockRejectedValue(conflictError(detail));

    renderForm(makeProduct());

    fireEvent.change(await screen.findByLabelText("Внешнее наименование"), {
      target: { value: "У5050" },
    });
    fireEvent.click(sourceNamesSection().getByRole("button", { name: "Добавить внешнее наименование" }));

    expect(await screen.findByText(/уже привязано к артикулу ЧУЖОЙ-52/)).toBeTruthy();
  });
});
