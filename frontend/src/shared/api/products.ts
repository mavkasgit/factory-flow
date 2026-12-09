import { apiClient, getErrorMessage } from "./client";
import { saveBlobAsFile } from "@/shared/lib/downloadFile";

export { getErrorMessage };

export type ProductType = "finished_good" | "semi_finished" | "component" | "material";

export type DimensionState = "length" | "area" | "volume";

export type ProcessingFlag = {
  code: string;
  name: string;
  section_scope: string | null;
};

/** Значение «кол-во на подвес» для одной длины (#60): авто и ручное раздельно. */
export type HangerQuantityValue = {
  auto: number | null;
  manual: number | null;
};

/** Per-length словарь: ключ — длина в мм ("2780"), значение — {auto, manual} (#60). */
export type QuantityPerHangerDict = Record<string, HangerQuantityValue>;

/** Режим подвеса (#126): 'auto' — считается сервером, 'manual' — ручное значение. */
export type HangerMode = "auto" | "manual";

/** Комплект стороннего заказа: сколько комплектов на подвес и предметов в комплекте. */
export type ThirdPartyPack = {
  sets_per_hanger: number;
  pieces_per_set: number;
};

export type ProductLength = {
  length_mm: number;
  raw_length_mm: number | null;
  is_primary: boolean;
};

export type Product = {
  id: number;
  sku: string;
  code: string | null;
  name: string;
  type: ProductType;
  unit: string;
  is_active: boolean;
  notes: string | null;
  profile_type: string | null;
  alloy: string | null;
  color: string | null;
  anod_type: string | null;
  weight_per_meter: number | null;
  perimeter_mm: number | null;
  mount_width_mm: number | null;
  quantity_per_hanger: QuantityPerHangerDict | null;
  hanger_mode: HangerMode;
  cross_section: string | null;
  photo_thumb: string | null;
  photo_full: string | null;
  /**
   * Чертёж — отдельный слот полного просмотра (#463, ADR-0078).
   * Необязателен: пока миграция 087 не применена на стенде, ответ старой
   * схемы не должен ломать карточку (#465).
   */
  drawing_full?: string | null;
  /** `own` — чертёж снят для артикула, `alias` — взят у эквивалента. */
  visual_origin?: "own" | "alias" | null;
  /** Версии файлов для `?v=` (#404): меняются только у изменённого фото. */
  photo_thumb_version: string | null;
  photo_full_version: string | null;
  drawing_full_version?: string | null;
  source: string | null;
  is_catalog_item: boolean;
  is_paired_profile: boolean;
  /** Сторонний заказ: материал заказчика, завод только обрабатывает. */
  third_party?: boolean;
  customer?: string | null;
  pack?: ThirdPartyPack | null;
  dimension_state: DimensionState;
  skip_shot_blast: boolean;
  aliases: string[];
  lengths: ProductLength[];
  processing_flags: ProcessingFlag[];
  is_laminated: boolean;
  dimensions?: Record<string, number> | null;
  composition?: CompositionItem[] | null;
};

/**
 * Внешнее наименование 1С, зарегистрированное за артикулом (#528, ADR-0089).
 * `name_norm` — ключ сопоставления (считает сервер); `source` — аудит, не ключ.
 */
export type SourceName = {
  id: number;
  name_raw: string;
  name_norm: string;
  source: string;
  created_at: string;
};

/** Компонент состава ГП (#152): нормативная связь «сырьё × количество». */
export type CompositionItem = {
  component_product_id: number;
  sku: string;
  name: string;
  is_active: boolean;
  quantity: number;
  unit: string;
};

export type CompositionItemInput = {
  component_product_id: number;
  quantity: number;
  unit?: string | null;
};

export type CreateProductInput = {
  sku: string;
  code?: string | null;
  name: string;
  type: ProductType;
  unit?: string;
  is_active?: boolean;
  notes?: string | null;
  profile_type?: string | null;
  alloy?: string | null;
  color?: string | null;
  anod_type?: string | null;
  weight_per_meter?: number | null;
  perimeter_mm?: number | null;
  mount_width_mm?: number | null;
  quantity_per_hanger?: QuantityPerHangerDict | null;
  hanger_mode?: HangerMode;
  cross_section?: string | null;
  drawing_full?: string | null;
  visual_origin?: "own" | "alias" | null;
  source?: string | null;
  is_catalog_item?: boolean;
  third_party?: boolean;
  customer?: string | null;
  pack?: ThirdPartyPack | null;
  skip_shot_blast?: boolean;
  dimension_state?: DimensionState;
  aliases?: string[];
  lengths?: ProductLength[];
  processing_flag_codes?: string[];
  is_laminated?: boolean;
};

export type PatchProductInput = Partial<CreateProductInput>;

export type ProductFilters = {
  q?: string;
  type?: ProductType;
  profile_type?: string;
  alloy?: string;
  color?: string;
  is_active?: boolean;
  is_catalog_item?: boolean;
  is_paired_profile?: boolean;
  skip_shot_blast?: boolean;
  is_laminated?: boolean;
  sku?: string;
  name?: string;
  length_from?: number;
  length_to?: number;
  qty_from?: number;
  qty_to?: number;
  sort?: string;
  limit?: number;
  offset?: number;
  /** Включить состав ГП в элементы списка (#152). */
  include_composition?: boolean;
};

export type ProductsListBody = {
  items: Product[];
  total: number;
};

export type ProductListResponse = {
  items: Product[];
  total: number;
  limit: number;
  offset: number;
};

export async function listProducts(filters: ProductFilters = {}) {
  const response = await listProductsPaginated(filters);
  return response.items;
}

/** Backward-compatible helper: returns all items (paginated, max 500 per request). */
export async function fetchAllProducts(params: ProductFilters = {}) {
  const pageSize = 500;
  const all: Product[] = [];
  let offset = 0;
  let total = Infinity;

  while (offset < total) {
    const response = await listProductsPaginated({ limit: pageSize, offset, ...params });
    all.push(...response.items);
    total = response.total;
    offset += response.items.length;
    if (response.items.length === 0) break;
  }

  return all;
}

export async function listProductsPaginated(
  filters: ProductFilters = {},
): Promise<ProductListResponse> {
  const limit = filters.limit ?? 50;
  const offset = filters.offset ?? 0;
  const response = await apiClient.get<ProductsListBody>("/products", { params: filters });
  const { items } = response.data;
  const bodyTotal = response.data.total;
  const headerTotal = response.headers["x-total-count"];
  const total =
    bodyTotal != null && Number.isFinite(bodyTotal)
      ? bodyTotal
      : headerTotal !== undefined
        ? Number(headerTotal)
        : items.length;
  return {
    items,
    total: Number.isFinite(total) ? total : items.length,
    limit,
    offset,
  };
}

export async function createProduct(payload: CreateProductInput) {
  const response = await apiClient.post<Product>("/products", payload);
  const encoded = response.headers["x-activated-aliases"];
  const activatedAliases = encoded ? atob(encoded).split(",").filter(Boolean) : [];
  return {
    data: response.data,
    activatedAliases,
  };
}

export async function getProduct(productId: number) {
  const { data } = await apiClient.get<Product>(`/products/${productId}`);
  return data;
}

export async function patchProduct(productId: number, payload: PatchProductInput) {
  const response = await apiClient.patch<Product>(`/products/${productId}`, payload);
  const encoded = response.headers["x-activated-aliases"];
  const activatedAliases = encoded ? atob(encoded).split(",").filter(Boolean) : [];
  return {
    data: response.data,
    activatedAliases,
  };
}

export async function deleteProduct(productId: number) {
  await apiClient.delete(`/products/${productId}`);
}

/**
 * Внешние наименования карточки (#528, ADR-0089): список, регистрация,
 * удаление. Ошибку `409` (наименование уже за другим артикулом) сервер
 * объясняет в `detail` — её показывает форма, а не глотает клиент.
 */
export async function listSourceNames(productId: number) {
  const { data } = await apiClient.get<SourceName[]>(`/products/${productId}/source-names`);
  return data;
}

export async function addSourceName(productId: number, name: string) {
  const { data } = await apiClient.post<SourceName>(`/products/${productId}/source-names`, {
    name,
  });
  return data;
}

export async function deleteSourceName(productId: number, sourceNameId: number) {
  await apiClient.delete(`/products/${productId}/source-names/${sourceNameId}`);
}

/**
 * Кандидат для сопоставления внешнего наименования (#527, спека §6).
 * Совпадает по форме с `AliasSuggestion` без признака пары: окну нужны id, sku,
 * name, и ничего больше.
 */
export type SourceNameSuggestion = {
  id: number;
  sku: string;
  name: string;
};

/**
 * Подсказки по тексту строки источника: до 10 артикулов, чьё имя входит в
 * текст. Ничего не привязывает — решение принимает оператор (ADR-0089 п.3).
 */
export async function suggestSourceNames(text: string) {
  const { data } = await apiClient.get<SourceNameSuggestion[]>(
    "/products/source-name-suggestions",
    { params: { text } },
  );
  return data;
}

/** Состав ГП (#152): чтение — роли раздела «Справочники», замена — editReferences. */
export async function getProductComposition(productId: number) {
  const { data } = await apiClient.get<{ items: CompositionItem[] }>(`/products/${productId}/composition`);
  return data.items;
}

/** Заменить состав целиком (максимум 2 компонента — валидация на сервере). */
export async function replaceProductComposition(
  productId: number,
  items: CompositionItemInput[],
) {
  const { data } = await apiClient.put<{ items: CompositionItem[] }>(
    `/products/${productId}/composition`,
    { items },
  );
  return data.items;
}

/** Пара сырьевых артикулов (ADR-0023, #146): A+B, ручная N по длинам пересечения. */
export type ProductPairPartner = {
  id: number;
  sku: string;
  name: string;
  is_paired_profile: boolean;
};

export type ProductPair = {
  id: number;
  product_a_id: number;
  product_b_id: number;
  partner: ProductPairPartner;
  /** Длины пары — пересечение длин A и B, по возрастанию. */
  lengths: number[];
  /** Ключ — длина в мм ("2500"); auto считается сервером, вводится только manual. */
  quantity_per_hanger: Record<string, HangerQuantityValue>;
};

export type PairHangerManual = { manual: number | null };

export type CreateProductPairInput = {
  partner_product_id: number;
  quantity_per_hanger?: Record<string, PairHangerManual>;
};

export type PatchProductPairInput = {
  quantity_per_hanger: Record<string, PairHangerManual>;
};

/** Элемент каталога всех пар (#150): источник парных строк расчёта подвесов. */
export type ProductPairCatalogEntry = {
  id: number;
  product_a_id: number;
  product_b_id: number;
  /** Длины пары — пересечение длин A и B; пусто — пара «не существует на длине». */
  lengths: number[];
  /** Ключ — длина в мм ("2500"); auto считается сервером, вводится только manual. */
  quantity_per_hanger: Record<string, HangerQuantityValue>;
};

export async function listProductPairCatalog() {
  const { data } = await apiClient.get<ProductPairCatalogEntry[]>("/product-pairs");
  return data;
}

export async function listProductPairs(productId: number) {
  const { data } = await apiClient.get<ProductPair[]>(`/products/${productId}/pairs`);
  return data;
}

export async function createProductPair(productId: number, payload: CreateProductPairInput) {
  const { data } = await apiClient.post<ProductPair>(`/products/${productId}/pairs`, payload);
  return data;
}

export async function patchProductPair(
  productId: number,
  pairId: number,
  payload: PatchProductPairInput,
) {
  const { data } = await apiClient.patch<ProductPair>(`/products/${productId}/pairs/${pairId}`, payload);
  return data;
}

export async function deleteProductPair(productId: number, pairId: number) {
  await apiClient.delete(`/products/${productId}/pairs/${pairId}`);
}

export async function uploadProductPhoto(
  productId: number,
  file: File,
  kind: "full" | "thumb" | "drawing" = "full",
) {
  const formData = new FormData();
  formData.append("file", file);
  const { data } = await apiClient.post<Product>(`/products/${productId}/photo?kind=${kind}`, formData, {
    headers: { "Content-Type": "multipart/form-data" },
  });
  return data;
}

/**
 * Очистить один слот изображения (#465): файл удаляется из storage, поле в
 * карточке обнуляется. Соседние слоты не меняются.
 */
export async function deleteProductPhoto(
  productId: number,
  kind: "full" | "thumb" | "drawing",
) {
  const { data } = await apiClient.delete<Product>(`/products/${productId}/photo`, {
    params: { kind },
  });
  return data;
}

export async function uploadCatalogZip(file: File) {
  const formData = new FormData();
  formData.append("file", file);
  const { data } = await apiClient.post<{
    imported: number;
    updated: number;
    skipped: number;
    errors: string[];
    total_in_zip: number;
  }>("/catalog-import/upload-zip", formData, {
    headers: { "Content-Type": "multipart/form-data" },
  });
  return data;
}

export type CatalogPreviewItem = {
  sku: string;
  name: string;
  quantity_per_hanger: number | null;
  has_photo: boolean;
  action: "create" | "update" | "skip";
  row?: number;
  lengths?: ProductLength[];
  quantities_per_hanger?: number[] | null;
  pairs?: { sku: string; create: boolean }[];
  draft?: boolean;
  warnings?: string[];
};

export type CatalogImportError = {
  row: number;
  sku: string;
  message: string;
};

export type CatalogPreview = {
  items: CatalogPreviewItem[];
  stats: { total: number; create: number; update: number; skip: number; errors?: number };
  errors?: CatalogImportError[];
};

export async function previewCatalogZip(file: File) {
  const formData = new FormData();
  formData.append("file", file);
  const { data } = await apiClient.post<CatalogPreview>(
    "/catalog-import/preview-zip",
    formData,
    { headers: { "Content-Type": "multipart/form-data" } }
  );
  return data;
}

export async function previewCatalogExcel(file: File) {
  const formData = new FormData();
  formData.append("file", file);
  const { data } = await apiClient.post<CatalogPreview>(
    "/catalog-import/preview-excel",
    formData,
    { headers: { "Content-Type": "multipart/form-data" } }
  );
  return data;
}

export type CatalogExcelApplyResult = {
  imported: number;
  updated: number;
  skipped: number;
  pairs_created: number;
  errors: CatalogImportError[];
};

export async function applyCatalogExcel(file: File) {
  const formData = new FormData();
  formData.append("file", file);
  const { data } = await apiClient.post<CatalogExcelApplyResult>(
    "/catalog-import/apply-excel",
    formData,
    { headers: { "Content-Type": "multipart/form-data" } }
  );
  return data;
}

/** Скачать xlsx-эндпоинт как файл с заданным именем. */
async function downloadCatalogFile(path: string, filename: string) {
  const { data } = await apiClient.get<Blob>(path, { responseType: "blob" });
  saveBlobAsFile(data, filename);
}

export async function downloadCatalogTemplate() {
  await downloadCatalogFile("/catalog-import/template-excel", "catalog_template.xlsx");
}

/** Выгрузка текущего справочника сырья в том же формате, что читает импорт. */
export async function exportCatalogExcel() {
  await downloadCatalogFile("/catalog-import/export-excel", "final_catalog.xlsx");
}

export type AliasSuggestion = {
  id: number;
  sku: string;
  name: string;
  is_paired_profile: boolean;
};

export async function searchProductsForAlias(
  q: string,
  options?: { excludeSku?: string; excludeAliases?: string[]; pairedOnly?: boolean; limit?: number }
) {
  const params: Record<string, string | number | boolean> = { q };
  if (options?.excludeSku) params.exclude_sku = options.excludeSku;
  if (options?.excludeAliases?.length) params.exclude_aliases = options.excludeAliases.join(",");
  if (options?.pairedOnly) params.paired_only = true;
  if (options?.limit) params.limit = options.limit;
  const { data } = await apiClient.get<AliasSuggestion[]>("/products/search/products", { params });
  return data;
}

export async function searchProductSuggestions(
  q: string,
  field: "sku" | "name" | "profile_type" | "alloy" | "color" = "sku",
  limit = 20
) {
  const { data } = await apiClient.get<string[]>("/products/search/suggestions", {
    params: { q, field, limit },
  });
  return data;
}

export async function listProcessingFlags() {
  const { data } = await apiClient.get<ProcessingFlag[]>("/products/processing-flags");
  return data;
}

export type ProductRouteOperationOut = {
  id: number | null;
  operation_code: string | null;
  operation_name: string;
};

export type ProductRouteStageOut = {
  id: number;
  sequence: number;
  section_id: number | null;
  section_code: string;
  section_name: string;
  is_significant: boolean;
  requires_acceptance: boolean;
  is_final: boolean;
  stage_kind?: "production" | "transit";
  storage_section_id?: number | null;
  operations: ProductRouteOperationOut[];
};

export async function getProductRouteStages(productId: number): Promise<ProductRouteStageOut[]> {
  const { data } = await apiClient.get<ProductRouteStageOut[]>(`/products/${productId}/route-stages`);
  return data;
}

export type LastCompletedOperation = {
  section_id: number | null;
  section_code: string | null;
  section_name: string | null;
  operation_code: string | null;
  operation_name: string | null;
  sequence: number | null;
};

export async function getProductLastCompletedOperation(productId: number): Promise<LastCompletedOperation> {
  const { data } = await apiClient.get<LastCompletedOperation>(`/products/${productId}/last-completed-operation`);
  return data;
}
