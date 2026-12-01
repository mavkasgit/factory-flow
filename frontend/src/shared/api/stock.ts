import { apiClient } from "./client";
import { qualityStateLabels, stockReasonLabels } from "@/shared/lib/generated-labels";

export type QualityState = "GOOD" | "SCRAP" | "REWORK" | "FINAL_SCRAP";

/** Бэкенд принимает lowercase: good | scrap | rework | final_scrap */
export function toApiQualityState(state: QualityState = "GOOD"): string {
  if (state === "FINAL_SCRAP") return "final_scrap";
  return state.toLowerCase();
}

/**
 * Фактическая SKU-строка внутри группы эквивалентов — раскрытие строки кучи.
 * ``quantity`` — строка Decimal, как и ``balance_qty``: точность не теряется.
 */
export type StockBalanceItem = {
  balance_id: number;
  product_id: number;
  sku: string | null;
  quantity: string;
};

export type StockBalanceEntry = {
  id: number;
  product_id: number;
  product_sku: string | null;
  location_id: number;
  location_name: string | null;
  quality_state: QualityState | "good" | "scrap" | "rework" | "final_scrap";
  balance_qty: string;
  /** Габаритная группа остатка (ADR-0001), например {"length_mm": 2700}; null — безразмерные/legacy. */
  dimensions?: Record<string, unknown> | null;
  /** Готовая подпись габарита с бэкенда («2,7 м» / «—»). */
  dimensions_label?: string;
  completed_stages?: ImportOperationStep[];
  /**
   * ADR-0055: часть идентичности остатка. `null` — состояние не зафиксировано
   * (операция вне маршрута: ручной ввод, seed, legacy-строки), `[]` — маршрут
   * пройден, операций не было. Значения НЕ взаимозаменяемы: две строки одного
   * товара с разными операциями — это разные остатки.
   */
  completed_operations?: string[] | null;
  refreshed_at: string | null;
  /**
   * Группа эквивалентов на осях (участок, качество, размер, операции) —
   * приходит из списка `GET /stock/balance` (спека §8, ADR-0073). В ответе
   * `by-product` этих полей нет: детализация остаётся SKU-уровнем, поэтому
   * они необязательны.
   *
   * `balance_qty` строки списка — уже сумма группы, `items` — её фактические
   * SKU-строки.
   */
  alias_group_key?: number;
  /** SKU группы по возрастанию `product_id` (как отдал сервер). */
  alias_group_skus?: string[];
  items?: StockBalanceItem[];
  /**
   * Верхний уровень группировки `?group_by=article`: у строки-артикула здесь
   * лежат её складские строки (участок, размер, операции), а `balance_qty` —
   * сумма по всем осям. У складской строки поле `null`.
   */
  rows?: StockBalanceEntry[] | null;
};

/**
 * Верхний уровень `?group_by=article`: артикул остатков (группа эквивалентов
 * плюс качество) с суммой по всем складам, размерам и операциям.
 *
 * Полей складской строки (участок, размер, операции) у него нет — внутри
 * артикула они разные; раскрытие лежит в `rows`.
 */
export type StockBalanceArticleEntry = {
  id: number;
  product_id: number;
  quality_state: StockBalanceEntry["quality_state"];
  balance_qty: string;
  alias_group_key: number;
  alias_group_skus: string[];
  rows: StockBalanceEntry[];
};

export type StockBalanceListEntry = StockBalanceEntry | StockBalanceArticleEntry;

/** Артикул остатков — тот, у кого есть раскрытие `rows`. */
export function isStockBalanceArticle(
  entry: StockBalanceListEntry,
): entry is StockBalanceArticleEntry {
  return Array.isArray(entry.rows);
}

/** Минимум, нужный подписи группы: есть и у складской строки, и у артикула. */
type StockBalanceAlias = {
  product_id: number;
  product_sku?: string | null;
  alias_group_skus?: string[];
};

/** SKU группы: подпись сервера, а для ответа SKU-уровня — сам артикул. */
export function balanceGroupSkus(balance: StockBalanceAlias): string[] {
  if (balance.alias_group_skus?.length) return balance.alias_group_skus;
  return balance.product_sku ? [balance.product_sku] : [];
}

/**
 * Подпись группы эквивалентов: «A, B (эквиваленты)».
 *
 * Список SKU — серверный и по возрастанию `product_id`: канонического
 * артикула нет, и клиент не выбирает «главный». Один SKU подписи-пометки не
 * получает — это обычная строка артикула.
 */
export function formatBalanceGroupLabel(balance: StockBalanceAlias): string {
  const skus = balanceGroupSkus(balance);
  if (skus.length === 0) return `#${balance.product_id}`;
  if (skus.length === 1) return skus[0];
  return `${skus.join(", ")} (эквиваленты)`;
}

export function formatQualityStateLabel(state: string): string {
  return qualityStateLabels[state] ?? state;
}

/**
 * Подпись размера — единственный источник для всех экранов (#195, ADR-0035).
 *
 * Правило одно: `{"length_mm": 2700}` → «2,7 м» (метры, запятая как
 * десятичный разделитель, без хвостовых нулей), `null`/пусто → «—», прочие
 * наборы ключей — «ключ: значение» в алфавитном порядке. На бэкенде то же
 * правило живёт в `backend/app/domain/dimensions.py::format_dimensions`.
 *
 * `serverLabel` — не второй источник правды, а готовый ответ того же
 * правила: приоритет у него только ради лишнего пересчёта. Мест, где
 * подпись собирают вручную («`dimensions_label ?? formatDimensionsLabel(...)`»
 * или «`dimensions_label || "—"`»), быть не должно: они печатали разные
 * строки для одного размера — доска считает сама (в её ответе нет
 * `dimensions_label`), а план и передачи берут готовую.
 */
export function formatDimensionsLabel(
  dims?: Record<string, unknown> | null,
  serverLabel?: string | null,
): string {
  if (serverLabel) return serverLabel;
  if (!dims) return "—";
  const keys = Object.keys(dims);
  if (keys.length === 0) return "—";
  if (keys.length === 1 && keys[0] === "length_mm") {
    const mm = Number(dims.length_mm);
    if (Number.isFinite(mm) && mm > 0) {
      return `${String(mm / 1000).replace(".", ",")} м`;
    }
  }
  // Прочие наборы ключей — fallback «ключ: значение» в стабильном порядке.
  return keys
    .sort()
    .map((key) => `${key}: ${String(dims[key])}`)
    .join(", ");
}

/**
 * Подпись значения фильтра по размеру: JSON-строка канонического габарита
 * (`{"length_mm":2700}`) или `"null"` → человекочитаемая метка («2,7 м» / «—»).
 * Невалидная строка возвращается как есть.
 */
export function formatDimensionsFilterValue(value: string): string {
  if (value === "null") return "—";
  try {
    const parsed: unknown = JSON.parse(value);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return formatDimensionsLabel(parsed as Record<string, unknown>);
    }
  } catch {
    // невалидная строка — показываем как есть
  }
  return value;
}

/** Подпись «не зафиксировано»: операции вне маршрута (ADR-0055). */
export const OPERATIONS_NOT_RECORDED_LABEL = "не зафиксировано";

/** Подпись «маршрут пройден, операций не было» (ADR-0055). */
export const OPERATIONS_EMPTY_LABEL = "без операций";

/**
 * Серверная подпись оси операций: фильтр, сортировка и всё, что уходит в
 * `?operations=`. Бэкенд разбирает обе подписи пустых состояний в явные
 * предикаты (`_balance_operations_filter`, `_preview_operations_label`),
 * прочерк он не знает и молча вернул бы ноль строк (ADR-0055 п.5).
 *
 * Пустые состояния определяет `completed_operations` — он и есть ось ключа
 * остатка. Названия же берутся из `completed_stages`: это тот же признак,
 * развёрнутый справочником операций, и подпись обязана совпадать с ним и с
 * фильтром колонки (фильтр работает по `operation_name`). Коды остаются
 * запасным путём для ответов, где `completed_stages` не пришёл.
 */
export function completedOperationsServerLabel(
  ops: string[] | null | undefined,
  stages?: ImportOperationStep[],
): string {
  if (ops === null) return OPERATIONS_NOT_RECORDED_LABEL;
  const names = stages?.map((stage) => stage.operation_name).filter(Boolean) ?? [];
  if (ops === undefined) {
    return names.length ? names.join(", ") : OPERATIONS_NOT_RECORDED_LABEL;
  }
  if (ops.length === 0) return OPERATIONS_EMPTY_LABEL;
  return names.length ? names.join(", ") : ops.join(", ");
}

/**
 * Подпись выполненных операций в ячейке: два пустых состояния печатаются
 * прочерком, список — именами операций.
 *
 * `null` и `[]` остаются разными значениями ключа остатка (ADR-0055 п.6):
 * прочерк — подпись ячейки, а не схлопывание состояний. Где оператору нужно
 * выбрать состояние (список фильтра, радиогруппа «Группа операций»), стоят
 * серверные подписи из `completedOperationsServerLabel` — двумя одинаковыми
 * прочерками выбрать нельзя.
 */
export function formatCompletedOperationsLabel(
  ops: string[] | null | undefined,
  stages?: ImportOperationStep[],
): string {
  const label = completedOperationsServerLabel(ops, stages);
  return label === OPERATIONS_NOT_RECORDED_LABEL || label === OPERATIONS_EMPTY_LABEL
    ? "—"
    : label;
}

/**
 * Число пройденных операций остатка — «близость» материала к выдаче.
 *
 * Порядок кандидатов выдачи (взятие задания в работу, #314) идёт по
 * убыванию этого числа: чем больше операций уже пройдено, тем ближе
 * материал к следующему этапу маршрута. Незафиксированное состояние
 * (`null`) операций не имеет и считается нулём — тем же, что и пустое
 * состояние `[]`: на бэкенде оба считаются через `coalesce(..., 0)`.
 */
export function completedOperationsCount(
  ops: string[] | null | undefined,
  stages?: ImportOperationStep[],
): number {
  if (Array.isArray(ops)) return ops.length;
  return stages?.length ?? 0;
}

export type StockReason =
  | "ISSUE_TO_WORK"
  | "COMPLETE"
  | "TRANSFER_SEND"
  | "TRANSFER_RECEIVE"
  | "RETURN_TO_STOCK"
  | "RETURN_TO_PREVIOUS"
  | "FINAL_RELEASE"
  | "SCRAP"
  | "REWORK"
  | "ADJUSTMENT_IN"
  | "ADJUSTMENT_OUT"
  | "MANUAL_IN"
  | "MANUAL_OUT";

/**
 * Префикс `source_ref` проводок импорта остатков. Бэкенд пишет
 * `import_remainders:{action_id}` (одна строка журнала на весь батч), а не
 * фиксированную строку — из-за прежнего сравнения по точному равенству
 * подпись «Импорт остатков» в журнале проводок не срабатывала никогда.
 */
export const IMPORT_REMAINDERS_SOURCE_REF_PREFIX = "import_remainders:";

/** Человекочитаемая причина движения; импорт остатков выделяется отдельно. */
export function formatStockReasonLabel(
  reason: string,
  sourceRef?: string | null,
): string {
  if (sourceRef?.startsWith(IMPORT_REMAINDERS_SOURCE_REF_PREFIX)) {
    return "Импорт остатков";
  }
  return stockReasonLabels[reason] ?? stockReasonLabels[reason.toLowerCase()] ?? reason;
}

/** Бэкенд принимает lowercase enum values: manual_in, transfer_send, … */
export function toApiStockReason(reason: StockReason): string {
  return reason.toLowerCase();
}

export type StockTransactionEntry = {
  id: number;
  product_id: number;
  from_location_id: number | null;
  from_location_name: string | null;
  to_location_id: number | null;
  to_location_name: string | null;
  quantity: string;
  /** Габарит движения (ADR-0001); null — безразмерные/legacy. */
  dimensions?: Record<string, unknown> | null;
  dimensions_label?: string;
  reason: StockReason | string;
  from_quality_state: QualityState;
  to_quality_state: QualityState;
  task_id: number | null;
  transfer_id: number | null;
  section_plan_line_id: number | null;
  reverses_id: number | null;
  source_ref: string | null;
  idempotency_key: string | null;
  comment: string | null;
  created_by: number | null;
  executor_user_id: number | null;
  created_by_user_name: string | null;
  executor_user_name: string | null;
  performed_at: string | null;
  accounted_at: string | null;
  is_post_factum: boolean;
  created_at: string | null;
};

export type StockBalancesParams = {
  product_id?: number;
  location_id?: number;
  location_ids?: number[];
  quality_state?: QualityState;
  search?: string;
  sku?: string;
  quantity?: string;
  quality?: string;
  location?: string;
  operations?: string;
  /** Уровень группировки: строка по осям или артикул с суммой (панель). */
  group_by?: "row" | "article";
  /** Строка сортировки `field:order,field:order` (см. `buildSortParam`). */
  sort?: string;
  limit?: number;
  offset?: number;
};

export type StockBalancesListResponse = {
  balances: StockBalanceListEntry[];
  total: number;
  limit: number;
  offset: number;
};

export type StockTransactionsParams = {
  product_id?: number;
  transfer_id?: number;
  task_id?: number;
  reason?: StockReason | string;
  location_id?: number;
  compensating?: boolean;
  search?: string;
  date_from?: string;
  date_to?: string;
  /** Строка сортировки `field:order,field:order` (см. `buildSortParam`). */
  sort?: string;
  from_location?: string;
  to_location?: string;
  quality_state?: string;
  comment?: string;
  limit?: number;
  offset?: number;
};

export type StockTransactionsListResponse = {
  transactions: StockTransactionEntry[];
  total: number;
  limit: number;
  offset: number;
};

export async function getStockBalances(
  params?: StockBalancesParams,
): Promise<StockBalancesListResponse> {
  const search = new URLSearchParams();
  if (params?.product_id !== undefined) search.set("product_id", String(params.product_id));
  if (params?.location_id !== undefined) search.set("location_id", String(params.location_id));
  if (params?.location_ids?.length) {
    for (const id of params.location_ids) {
      search.append("location_ids", String(id));
    }
  }
  if (params?.quality_state) search.set("quality_state", toApiQualityState(params.quality_state));
  if (params?.search) search.set("search", params.search);
  if (params?.sku) search.set("sku", params.sku);
  if (params?.quantity) search.set("quantity", params.quantity);
  if (params?.quality) search.set("quality", params.quality);
  if (params?.location) search.set("location", params.location);
  if (params?.operations) search.set("operations", params.operations);
  if (params?.group_by) search.set("group_by", params.group_by);
  if (params?.sort) search.set("sort", params.sort);
  if (params?.limit !== undefined) search.set("limit", String(params.limit));
  if (params?.offset !== undefined) search.set("offset", String(params.offset));
  const qs = search.toString();
  const { data } = await apiClient.get<StockBalancesListResponse>(
    `/stock/balance${qs ? `?${qs}` : ""}`,
  );
  return data;
}

/** Поля колонок остатков, для которых сервер отдаёт справочник (#539). */
export type StockBalanceColumnValueField =
  | "sku"
  | "quantity"
  | "operations"
  | "quality"
  | "location";

/** Поля колонок ленты движений с серверным справочником (#539). */
export type StockTransactionColumnValueField =
  | "reason"
  | "from_location"
  | "to_location"
  | "quality_state"
  | "comment";

/**
 * Параметры справочника значений: фильтры списка без пагинации и сортировки —
 * они меняют страницу, а не домен.
 */
export type StockBalanceColumnValuesParams = Omit<
  StockBalancesParams,
  "sort" | "limit" | "offset"
> & {
  column: StockBalanceColumnValueField;
  limit?: number;
};

export type StockTransactionColumnValuesParams = Omit<
  StockTransactionsParams,
  "sort" | "limit" | "offset"
> & {
  column: StockTransactionColumnValueField;
  limit?: number;
};

export type StockColumnValuesResponse = {
  values: string[];
  /** Сколько различных значений в выборке — до нарезки `values` лимитом. */
  total: number;
  truncated: boolean;
};

export async function getStockBalanceColumnValues(
  params: StockBalanceColumnValuesParams,
): Promise<StockColumnValuesResponse> {
  const search = new URLSearchParams();
  search.set("column", params.column);
  if (params.product_id !== undefined) search.set("product_id", String(params.product_id));
  if (params.location_id !== undefined) search.set("location_id", String(params.location_id));
  if (params.location_ids?.length) {
    for (const id of params.location_ids) {
      search.append("location_ids", String(id));
    }
  }
  if (params.quality_state) search.set("quality_state", toApiQualityState(params.quality_state));
  if (params.search) search.set("search", params.search);
  if (params.sku) search.set("sku", params.sku);
  if (params.quantity) search.set("quantity", params.quantity);
  if (params.quality) search.set("quality", params.quality);
  if (params.location) search.set("location", params.location);
  if (params.operations) search.set("operations", params.operations);
  if (params.group_by) search.set("group_by", params.group_by);
  if (params.limit !== undefined) search.set("limit", String(params.limit));
  const { data } = await apiClient.get<StockColumnValuesResponse>(
    `/stock/balance/column-values?${search.toString()}`,
  );
  return data;
}

export async function getStockTransactionColumnValues(
  params: StockTransactionColumnValuesParams,
): Promise<StockColumnValuesResponse> {
  const search = new URLSearchParams();
  search.set("column", params.column);
  if (params.product_id !== undefined) search.set("product_id", String(params.product_id));
  if (params.transfer_id !== undefined) search.set("transfer_id", String(params.transfer_id));
  if (params.task_id !== undefined) search.set("task_id", String(params.task_id));
  if (params.reason) {
    search.set(
      "reason",
      typeof params.reason === "string" ? params.reason : toApiStockReason(params.reason),
    );
  }
  if (params.from_location) search.set("from_location", params.from_location);
  if (params.to_location) search.set("to_location", params.to_location);
  if (params.quality_state) search.set("quality_state", params.quality_state);
  if (params.comment) search.set("comment", params.comment);
  if (params.location_id !== undefined) search.set("location_id", String(params.location_id));
  if (params.compensating !== undefined) search.set("compensating", String(params.compensating));
  if (params.search) search.set("search", params.search);
  if (params.date_from) search.set("date_from", params.date_from);
  if (params.date_to) search.set("date_to", params.date_to);
  if (params.limit !== undefined) search.set("limit", String(params.limit));
  const { data } = await apiClient.get<StockColumnValuesResponse>(
    `/stock/transactions/column-values?${search.toString()}`,
  );
  return data;
}

export async function getProductStockBalances(
  productId: number,
  qualityState?: QualityState,
  /** `operations` — порядок кандидатов выдачи: больше операций выше (#314). */
  order?: "key" | "operations",
): Promise<StockBalanceEntry[]> {
  const params = new URLSearchParams();
  if (qualityState) params.set("quality_state", toApiQualityState(qualityState));
  if (order) params.set("order", order);
  const qs = params.toString();
  const { data } = await apiClient.get<StockBalanceEntry[]>(
    `/stock/balance/by-product/${productId}${qs ? `?${qs}` : ""}`,
  );
  return data;
}

export async function getStockTransactions(
  params?: StockTransactionsParams,
): Promise<StockTransactionsListResponse> {
  const search = new URLSearchParams();
  if (params?.product_id !== undefined) search.set("product_id", String(params.product_id));
  if (params?.transfer_id !== undefined) search.set("transfer_id", String(params.transfer_id));
  if (params?.task_id !== undefined) search.set("task_id", String(params.task_id));
  if (params?.reason) {
    search.set(
      "reason",
      typeof params.reason === "string" ? params.reason : toApiStockReason(params.reason),
    );
  }
  if (params?.sort) search.set("sort", params.sort);
  if (params?.from_location) search.set("from_location", params.from_location);
  if (params?.to_location) search.set("to_location", params.to_location);
  if (params?.quality_state) search.set("quality_state", params.quality_state);
  if (params?.comment) search.set("comment", params.comment);
  if (params?.location_id !== undefined) search.set("location_id", String(params.location_id));
  if (params?.compensating !== undefined) search.set("compensating", String(params.compensating));
  if (params?.search) search.set("search", params.search);
  if (params?.date_from) search.set("date_from", params.date_from);
  if (params?.date_to) search.set("date_to", params.date_to);
  if (params?.limit !== undefined) search.set("limit", String(params.limit));
  if (params?.offset !== undefined) search.set("offset", String(params.offset));
  const qs = search.toString();
  const { data } = await apiClient.get<StockTransactionsListResponse>(
    `/stock/transactions${qs ? `?${qs}` : ""}`,
  );
  return data;
}

// ─── Remainder Excel Import (stock) ──────────────────────────────────────

// ─── Operations Reference (ImportOperationStep) ────────────────────────

export type ImportOperationStep = {
  sequence: number;
  section_code: string;
  section_name: string;
  section_icon?: string | null;
  section_icon_color?: string | null;
  operation_code: string | null;
  operation_name: string;
  op_icon?: string | null;
  op_icon_color?: string | null;
  is_significant: boolean;
};

export async function getRemainderImportOperations(): Promise<ImportOperationStep[]> {
  const { data } = await apiClient.get<ImportOperationStep[]>("/stock/import/remainders/operations");
  return data;
}

/**
 * Листы файла остатков и их тип (#458, спека §5.1).
 *
 * Читается один раз при выборе файла: строки не разбираются, поэтому вкладки
 * диалога получают имя, тип и участок ОСВ-листа дешевле предпросмотра.
 */
export async function getRemainderSheets(file: File): Promise<RemainderSheet[]> {
  const formData = new FormData();
  formData.append("file", file);
  const { data } = await apiClient.post<RemainderSheetsResponse>(
    "/stock/import/remainders/sheets",
    formData,
    { headers: { "Content-Type": "multipart/form-data" } },
  );
  return data.sheets;
}

// ─── Extended Remainder Types ──────────────────────────────────────────

/**
 * Тип листа файла остатков (спека §5.1):
 * `1c_osv` — выгрузка ОСВ 1С, `manual_template` — ручной шаблон,
 * `unknown` — ни то ни другое.
 */
export type RemainderSheetKind = "1c_osv" | "manual_template" | "unknown";

export type RemainderSheet = {
  index: number;
  name: string;
  kind: RemainderSheetKind;
  detected_section_id: number | null;
  detected_section_name: string | null;
};

type RemainderSheetsResponse = {
  sheets: RemainderSheet[];
};

export type RemainderImportItem = {
  source_row_number: number;
  sku: string;
  product_id: number | null;
  product_name: string | null;
  quantity: number | null;
  /** Код номенклатуры 1С — только у ОСВ-листов, у ручного шаблона `null`. */
  source_code: string | null;
  /** Наименование из 1С: для сверки, в колонку не печатается (спека §10.1). */
  source_name: string | null;
  /** Единица измерения в файле («м», «шт»); ручной шаблон её не несёт. */
  source_unit: string | null;
  /** Метры из «Конечное сальдо / Количество»; `quantity` остаётся штуками. */
  source_quantity_m: number | null;
  comment: string | null;
  /** `skipped` — строка разобрана реестром исключений и в импорт не идёт. */
  status: "valid" | "invalid" | "skipped";
  errors: string[];
  /** Полный SKU, найденный в исходной строке, если это было частичное совпадение. */
  matched_sku: string | null;
  /** Предупреждения, не блокирующие импорт строки. */
  warnings: string[];
  raw_values: string[];
  completed_operations_raw: string | null;
  completed_stages: ImportOperationStep[];
  target_section_name: string | null;
  target_section_id: number | null;
  quality_state_raw: string | null;
  quality_state: QualityState | "good" | "scrap" | "rework" | "final_scrap";
  /** Сырое значение колонки «Длина» (метры, как в Excel). */
  length_raw: string | null;
  /** Габариты строки, например {"length_mm": 2700}; null = безразмерные. */
  dimensions: Record<string, number> | null;
  /** Подпись габарита для предпросмотра («2,7 м» / «—»). */
  dimensions_label: string;
  /**
   * Позиция строки ОСВ (#495): `0` — целые штуки (или единственная короткая
   * штука), `1` — короткий остаток метров. Ключ строки — `${source_row_number}:${part}`.
   */
  part: number;
  /** `true` — короткая позиция из остатка метров; пометка «остаток» в таблице. */
  residue: boolean;
  /** Реестр исключений: код причины пропуска — `not_mes`, `no_catalog`, … */
  skip_reason?: string | null;
  /** Подпись пропуска для оператора: «нет совпадения» / «есть в исключениях». */
  skip_reason_label?: string | null;
  /** Уточнение сервера (единица, заметка реестра); в таблице не печатается. */
  skip_note?: string | null;
};

export const IMPORT_QUALITY_OPTIONS: { value: QualityState; label: string }[] = [
  { value: "GOOD", label: "Годный" },
  { value: "SCRAP", label: "Брак" },
  { value: "FINAL_SCRAP", label: "Окончательный брак" },
];

export function normalizeImportQualityState(
  state: string | null | undefined,
): QualityState {
  const norm = (state ?? "good").toLowerCase();
  if (norm === "final_scrap") return "FINAL_SCRAP";
  if (norm === "scrap") return "SCRAP";
  if (norm === "rework") return "REWORK";
  return "GOOD";
}

export type RemainderImportSummary = {
  total: number;
  valid: number;
  invalid: number;
  /** Разобраны реестром исключений — не ошибка и не импорт. */
  skipped: number;
  quantity_total: number;
};

export type RemainderSectionMeta = {
  source_row_number: number;
  status: "valid" | "invalid" | "skipped";
  target_section_id: number | null;
  target_section_name: string | null;
};

export type RemainderPreviewResponse = {
  sheet_name: string;
  /** Режим листа, определённый сервером (спека §5.2). */
  source_kind: RemainderSheetKind;
  /**
   * Токен загруженного источника: следующие запросы предпросмотра идут с ним,
   * без повторной отправки файла (#472).
   */
  source_token: string;
  /** Участок, определённый по шапке ОСВ; `null` — автоопределения нет. */
  detected_section_id: number | null;
  detected_section_name: string | null;
  total_rows: number;
  summary: RemainderImportSummary;
  section_meta: RemainderSectionMeta[];
  items: RemainderImportItem[];
  items_total: number;
  limit: number;
  offset: number;
};

export type RemainderImportResponse = {
  success: boolean;
  imported_count: number;
  errors: string[];
  transaction_ids: number[];
};

export type RemainderPreviewQueryParams = {
  search?: string;
  filter_status?: "all" | "invalid" | "skipped";
  /** Строка сортировки `field:order,field:order` (см. `buildSortParam`). */
  sort?: string;
  limit?: number;
  offset?: number;
  row?: string;
  sku?: string;
  quantity?: string;
  length?: string;
  operations?: string;
  quality?: string;
  section?: string;
  errors?: string;
};

export type RemainderImportOptions = RemainderPreviewQueryParams & {
  location_id?: number;
  sheet_index?: number;
  row_selection?: string;
  /** Токен источника предпросмотра: файл повторно не отправляется (#472). */
  source_token?: string;
  quality_state?: QualityState;
  skip_invalid?: boolean;
  clear_existing?: boolean;
  target_section_overrides?: Record<number, number>; // row_number → section_id
  quality_state_overrides?: Record<number, QualityState>; // row_number → quality
};

export type RemainderImportSource =
  | { kind: "file"; file: File }
  | { kind: "clipboard"; clipboardText: string };

function appendRemainderImportSource(formData: FormData, source: RemainderImportSource) {
  if (source.kind === "file") {
    formData.append("file", source.file);
    return;
  }
  formData.append("clipboard_text", source.clipboardText);
}

export async function previewRemaindersExcel(
  source: RemainderImportSource | null,
  opts: RemainderImportOptions = {},
): Promise<RemainderPreviewResponse> {
  const formData = new FormData();
  if (opts.source_token) {
    // Источник уже на сервере: повторная отправка файла — лишние байты и
    // повторный разбор листа на каждую смену фильтра (#472).
    formData.append("source_token", opts.source_token);
  } else if (source) {
    appendRemainderImportSource(formData, source);
  } else {
    throw new Error("Нет источника предпросмотра: укажите файл, буфер или source_token");
  }
  if (opts.location_id != null) {
    formData.append("location_id", String(opts.location_id));
  }
  formData.append("quality_state", toApiQualityState(opts.quality_state));
  formData.append("sheet_index", String(opts.sheet_index ?? 0));
  formData.append("filter_status", opts.filter_status ?? "all");
  // Сортировка уходит в теле запроса: эндпоинт объявляет её через Form,
  // поэтому и новую строку `sort` кладём в FormData, а не в query.
  formData.append("sort", opts.sort ?? "row:asc");
  formData.append("limit", String(opts.limit ?? 50));
  formData.append("offset", String(opts.offset ?? 0));
  if (opts.search) formData.append("search", opts.search);
  if (opts.row_selection) formData.append("row_selection", opts.row_selection);
  if (opts.row) formData.append("row", opts.row);
  if (opts.sku) formData.append("sku", opts.sku);
  if (opts.quantity) formData.append("quantity", opts.quantity);
  if (opts.length) formData.append("length", opts.length);
  if (opts.operations) formData.append("operations", opts.operations);
  if (opts.quality) formData.append("quality", opts.quality);
  if (opts.section) formData.append("section", opts.section);
  if (opts.errors) formData.append("errors", opts.errors);
  if (opts.target_section_overrides && !opts.clear_existing) {
    formData.append("target_section_overrides", JSON.stringify(opts.target_section_overrides));
  }
  if (opts.quality_state_overrides && Object.keys(opts.quality_state_overrides).length > 0) {
    const payload = Object.fromEntries(
      Object.entries(opts.quality_state_overrides).map(([row, state]) => [
        row,
        toApiQualityState(state),
      ]),
    );
    formData.append("quality_state_overrides", JSON.stringify(payload));
  }
  const { data } = await apiClient.post<RemainderPreviewResponse>(
    "/stock/import/remainders/preview",
    formData,
    { headers: { "Content-Type": "multipart/form-data" } },
  );
  return data;
}

export async function importRemaindersExcel(
  locationId: number,
  source: RemainderImportSource,
  opts: RemainderImportOptions = {},
): Promise<RemainderImportResponse> {
  const formData = new FormData();
  appendRemainderImportSource(formData, source);
  formData.append("location_id", String(locationId));
  formData.append("quality_state", toApiQualityState(opts.quality_state));
  formData.append("sheet_index", String(opts.sheet_index ?? 0));
  formData.append("skip_invalid", String(opts.skip_invalid ?? true));
  formData.append("clear_existing", String(opts.clear_existing ?? false));
  if (opts.row_selection) formData.append("row_selection", opts.row_selection);
  if (opts.target_section_overrides && !opts.clear_existing) {
    formData.append("target_section_overrides", JSON.stringify(opts.target_section_overrides));
  }
  if (opts.quality_state_overrides && Object.keys(opts.quality_state_overrides).length > 0) {
    const payload = Object.fromEntries(
      Object.entries(opts.quality_state_overrides).map(([row, state]) => [
        row,
        toApiQualityState(state),
      ]),
    );
    formData.append("quality_state_overrides", JSON.stringify(payload));
  }
  const { data } = await apiClient.post<RemainderImportResponse>(
    "/stock/import/remainders",
    formData,
    { headers: { "Content-Type": "multipart/form-data" } },
  );
  return data;
}

export async function downloadRemaindersImportTemplate(locationId: number): Promise<Blob> {
  const response = await apiClient.get<Blob>(
    `/stock/import/remainders/template?location_id=${locationId}`,
    { responseType: "blob" },
  );
  return response.data;
}
