import { apiClient } from "./client";
import type { CutLayout } from "./cutLayout";

export type ShopfloorRequestOptions = {
  singleSectionLockId?: number | null;
};

function makeRequestConfig(options?: ShopfloorRequestOptions) {
  if (!options?.singleSectionLockId) return undefined;
  return {
    headers: {
      "X-Shopfloor-Single-Section-Id": String(options.singleSectionLockId),
    },
  };
}

export interface RouteHistoryOp {
  operation_code: string;
  operation_name: string;
  is_significant: boolean;
  icon?: string | null;
  icon_color?: string | null;
}

// Выход трансформирующей операции (ADR-0002): часть позиции плана
export interface TaskOutputSpec {
  row_number?: number | null;
  quantity?: string | number | null;
  dimensions?: Record<string, unknown> | null;
}

// Прогресс по одному выходу трансформации: оприходовано / по спецификации
export interface TaskOutputProgress {
  row_number?: number | null;
  dimensions?: Record<string, unknown> | null;
  quantity: string;
  produced_quantity: string;
  /** Нетто-переданное по (задача, размер выхода) из ledger (тикет #95). */
  transferred_quantity?: string;
}

export type TaskStatus = "pending" | "in_work" | "done" | "partially" | "blocked";

export type TaskGroup = {
  key: string;
  label: string;
  tasks: SectionBoardTask[];
  totalQtyPlan: number;
  totalQtyDone: number;
  /** Сумма остатков заданий группы (план − передано). */
  totalRemaining: number;
};

export type SectionBoardTask = {
  id: number;
  product_id: number;
  product_sku: string;
  section_plan_line_id: number;
  plan_position_id: number;
  route_step_id: number;
  sequence: number;
  operation_code: string | null;
  operation_name: string | null;
  is_significant: boolean;
  icon?: string | null;
  icon_color?: string | null;
  planned_quantity: string;
  status: string;
  output_kind?: string | null;
  quantity_per_hanger?: number | null;
  hanger_count?: number | null;
  // Есть ли в фактическом маршруте позиции анодирование (ADR-0085):
  // false — подвесов нет, даже если в payload лежит норма; null/нет поля —
  // маршрут неизвестен, прежнее поведение.
  route_has_anodizing?: boolean | null;
  // Прямое членство в дневном плане (#301): `true` — задание уже занято
  // планом. Необязательное поле: ответ доски без него (старый кэш, чужая
  // фикстура) ведёт себя как прежде — задание считается свободным.
  in_daily_plan?: boolean;
  cache: {
    available_quantity: string;
    issued_quantity: string;
    completed_quantity: string;
    transferred_quantity: string;
    received_quantity: string;
    rejected_quantity: string;
    remaining_quantity: string;
  };
  previous_stage: {
    section_plan_line_id: number;
    completed_quantity: string;
    transferred_quantity: string;
    received_quantity: string;
  } | null;
  next_task_id: number | null;
  next_task_status: string | null;
  next_operation_name: string | null;
  source_ref: string | null;
  source_payload: Record<string, unknown>;
  source_fingerprint: string | null;
  // --- новые поля: трансформация артикула ---
  input_sku: string;
  output_sku: string;
  display_sku: string;
  route_history: RouteHistoryOp[];
  route_history_after: RouteHistoryOp[];
  route_history_full: RouteHistoryOp[];
  route_history_after_full: RouteHistoryOp[];
  // --- list of operations on this stage ---
  operation_codes: (string | null)[];
  operation_names: string[];
  // --- трансформация габаритов (ADR-0002): вход → все выходы позиции ---
  transforms_dimensions?: boolean;
  input_quantity?: string | null;
  input_dimensions?: Record<string, unknown> | null;
  outputs?: TaskOutputSpec[];
  /**
   * Раскрой этапа: вход и распилы; только у трансформирующих этапов
   * (`transforms_dimensions`), иначе `null`.
   */
  cut_layout?: CutLayout | null;
  // Размер нетрансформирующего этапа (ADR-0001): габарит задания из плана.
  dimensions?: Record<string, unknown> | null;
  // Прогресс трансформации: оприходовано по каждому выходу + списано входа
  outputs_progress?: TaskOutputProgress[] | null;
  input_consumed_quantity?: string | null;
  is_combined_primary?: boolean;
  combined_task_ids?: number[];
  combined_operation_names?: string[];
  combined_operation_codes?: (string | null)[];
};

export type SectionBoardQueryParams = {
  date_from?: string;
  date_to?: string;
  status?: string;
  search?: string;
  product_sku?: string;
  /** Фильтр точного совпадения по габариту: JSON-строка (`{"length_mm":2700}`) или `null` для безразмерных. */
  dimensions?: string;
  /** Фильтр по количеству в целых штуках — как печатает колонка (`fmtQty`). */
  planned_qty?: number;
  issued_qty?: number;
  completed_qty?: number;
  rejected_qty?: number;
  transferred_qty?: number;
  /** «Остаток»: серверное имя то же, что у поля сортировки (`remaining`). */
  remaining?: number;
  /** Мультисортировка строкой `поле:направление,...` (контракт `app/core/sorting.py`). */
  sort?: string;
  limit?: number;
  offset?: number;
};

export type SectionBoardResponse = {
  section_id: number;
  tasks: SectionBoardTask[];
  available_operations?: SectionOperation[];
  total: number;
  limit: number;
  offset: number;
  /** Две доли по открытым дневным планам участка: задания и штуки. */
  plan_progress: SectionPlanProgress;
};

/**
 * Две доли открытых дневных планов участка (ADR-0081).
 *
 * Общая часть карточки «Обзора» и доски: процент заданий и процент штук.
 * `quantity_*` — Decimal строками; UI печатает их целыми штуками через
 * `fmtQty` — это план и факт задания, а не дробный домен.
 */
export type SectionPlanProgress = {
  open_plans: number;
  items_total: number;
  items_done: number;
  items_cancelled: number;
  /** Доля закрытых заданий: `completed + skipped` из всех позиций. */
  done_percent: number;
  /** План в штуках по тем же позициям (Decimal строкой). */
  quantity_total: string;
  /** Факт в штуках; `skipped` — полный план, `cancelled` — 0. */
  quantity_done: string;
  quantity_done_percent: number;
};
export type DailyPlanSummary = {
  id: number;
  section_id: number;
  plan_date: string;
  created_at: string;
  created_by: number;
  item_count: number;
  progress_percent: number;
  /** Все задания плана в терминальном статусе; пустой план открыт. */
  is_closed: boolean;
};

export type DailyPlanCompositionItem = {
  id: number;
  daily_plan_id: number;
  work_task_id: number;
  task: SectionBoardTask;
  progress_percent: number;
};

export type DailyPlanCompositionResponse = {
  items: DailyPlanCompositionItem[];
};

export type CreateDailyPlanInput = {
  section_id: number;
  plan_date: string;
  work_task_ids: number[];
};

export type RevokeDailyPlanItemResponse = {
  plan_id: number;
  work_task_id: number;
};

export type DailyStatsRow = {
  date: string;
  good_quantity: string;
  rejected_quantity: string;
  op_count: number;
  avg_accounting_delay_seconds: string;
};

export type DailyStatsResponse = {
  section_id: number;
  daily_stats: DailyStatsRow[];
};

export type SectionSummary = {
  section_id: number;
  section_code: string;
  section_name: string;
  type: string;
  sort_order: number;
  icon: string | null;
  icon_color: string | null;
  total_tasks: number;
  completed_count: number;
  in_progress_count: number;
  waiting_count: number;
  incoming_transfers_count: number;
};

export type SectionsSummaryResponse = {
  sections: SectionSummary[];
};

export type PlantOverviewTotals = SectionPlanProgress & {
  in_progress_tasks: number;
  waiting_tasks: number;
  /** Открытые задания, которых нет ни в одном дневном плане. */
  off_plan_tasks: number;
  /** Плановое количество тех же заданий (Decimal строкой). */
  off_plan_quantity: string;
  transfers_ready: number;
  transfer_pairs_count: number;
};

export type PlantOverviewTopTask = {
  task_id: number;
  product_sku: string;
  /** План задания в штуках (Decimal строкой). */
  planned_quantity: string;
  /** Готовое по правилу доли участка: skipped — план, cancelled — 0. */
  completed_quantity: string;
};

export type PlantOverviewSection = SectionPlanProgress & {
  section_id: number;
  section_code: string;
  section_name: string;
  sort_order: number;
  icon: string | null;
  icon_color: string | null;
  in_progress_tasks: number;
  waiting_tasks: number;
  /** Открытые задания участка вне дневных планов: доли их не считают. */
  off_plan_tasks: number;
  /** Плановое количество тех же заданий (Decimal строкой). */
  off_plan_quantity: string;
  incoming_transfers: number;
  /** Крупнейшие позиции открытых планов участка, по плану в штуках. */
  top_tasks: PlantOverviewTopTask[];
};

export type PlantOverviewTransferPair = {
  from_section_id: number;
  from_section_code: string;
  from_section_name: string;
  to_section_id: number;
  to_section_code: string;
  to_section_name: string;
  transfers_count: number;
  transfers_quantity: string;
};

export type PlantOverviewResponse = {
  plant: PlantOverviewTotals;
  sections: PlantOverviewSection[];
  transfer_pairs: PlantOverviewTransferPair[];
};

export type IncomingTransfer = {
  transfer_id: number;
  transfer_no: string;
  status: string;
  from_task_id: number;
  to_task_id: number;
  from_section_id: number;
  from_section_code: string;
  from_section_name: string;
  to_section_id: number;
  to_section_code: string;
  to_section_name: string;
  from_operation_name: string | null;
  to_operation_name: string | null;
  sent_quantity: string;
  accepted_quantity: string;
  rejected_quantity: string;
  remaining_quantity: string;
  comment: string | null;
  sent_at: string | null;
  created_at: string | null;
  from_task_status: string;
  to_task_status: string;
  product_sku: string;
  from_line_id: number;
  from_line_sequence: number;
  plan_position_id: number;
  /** Габарит переданного (тикет #95): колонка «Размер» в UI. */
  dimensions?: Record<string, unknown> | null;
};

export type IncomingTransfersResponse = {
  section_id: number;
  incoming_transfers: IncomingTransfer[];
};

export type PrepareTaskInput = {
  plan_position_id: number;
  section_id: number;
  quantity: number | string;
  idempotency_key?: string;
};

export type PrepareTaskResponse = {
  task_id: number;
  status: string;
  idempotent_replay?: boolean;
};

export type ShortageStrategy = "fail" | "partial" | "negative_remainder";

export type CompleteTaskInput = {
  good_quantity: number | string;
  defect_quantity: number | string;
  defect_reason?: string;
  comment?: string;
  idempotency_key?: string;
  executor_user_id?: number;
  performed_at?: string;
  accounted_at?: string;
  shortage_strategy?: ShortageStrategy;
  auto_transfer_next?: boolean;
};

export async function getSectionBoard(
  sectionId: number,
  params?: SectionBoardQueryParams,
  options?: ShopfloorRequestOptions
): Promise<SectionBoardResponse> {
  const search = new URLSearchParams();
  if (params?.date_from) search.set("date_from", params.date_from);
  if (params?.date_to) search.set("date_to", params.date_to);
  if (params?.status) search.set("status", params.status);
  if (params?.search) search.set("search", params.search);
  if (params?.product_sku) search.set("product_sku", params.product_sku);
  if (params?.dimensions) search.set("dimensions", params.dimensions);
  if (params?.planned_qty != null) search.set("planned_qty", String(params.planned_qty));
  if (params?.issued_qty != null) search.set("issued_qty", String(params.issued_qty));
  if (params?.completed_qty != null) search.set("completed_qty", String(params.completed_qty));
  if (params?.rejected_qty != null) search.set("rejected_qty", String(params.rejected_qty));
  if (params?.transferred_qty != null)
    search.set("transferred_qty", String(params.transferred_qty));
  if (params?.remaining != null) search.set("remaining", String(params.remaining));
  if (params?.sort) search.set("sort", params.sort);
  if (params?.limit != null) search.set("limit", String(params.limit));
  if (params?.offset != null) search.set("offset", String(params.offset));
  const qs = search.toString();
  const { data } = await apiClient.get<SectionBoardResponse>(
    `/shopfloor/sections/${sectionId}/board${qs ? `?${qs}` : ""}`,
    makeRequestConfig(options)
  );
  return data;
}
export type SectionBoardColumnValuesParams = {
  /** Серверная колонка доски; сервер отдаёт справочник только для известных ему. */
  column: string;
  date_from?: string;
  date_to?: string;
  status?: string;
  search?: string;
  product_sku?: string;
  dimensions?: string;
  /** Соседние фильтры по количествам — сужают домен так же, как фильтр доски. */
  planned_qty?: number;
  issued_qty?: number;
  completed_qty?: number;
  rejected_qty?: number;
  transferred_qty?: number;
  remaining?: number;
  limit?: number;
};

export type SectionBoardColumnValuesResponse = {
  column: string;
  values: string[];
  limit: number;
  /** Сколько различных значений под фильтрами — до нарезки `values`. */
  total: number;
  /** Список обрезан лимитом: значений под фильтрами больше, чем вернулось. */
  truncated: boolean;
};

/**
 * Справочник значений серверной колонки доски (#211, ADR-0044).
 *
 * Значения собираются под текущими фильтрами, но фильтр САМОЙ колонки сервер
 * отбрасывает — иначе список схлопнулся бы к уже выбранному значению. Поэтому
 * список не зависит от страницы доски: значение с соседней страницы в поповере
 * видно.
 */
export async function getSectionBoardColumnValues(
  sectionId: number,
  params: SectionBoardColumnValuesParams,
  options?: ShopfloorRequestOptions
): Promise<SectionBoardColumnValuesResponse> {
  const search = new URLSearchParams();
  search.set("column", params.column);
  if (params.date_from) search.set("date_from", params.date_from);
  if (params.date_to) search.set("date_to", params.date_to);
  if (params.status) search.set("status", params.status);
  if (params.search) search.set("search", params.search);
  if (params.product_sku) search.set("product_sku", params.product_sku);
  if (params.dimensions) search.set("dimensions", params.dimensions);
  if (params.planned_qty != null) search.set("planned_qty", String(params.planned_qty));
  if (params.issued_qty != null) search.set("issued_qty", String(params.issued_qty));
  if (params.completed_qty != null) search.set("completed_qty", String(params.completed_qty));
  if (params.rejected_qty != null) search.set("rejected_qty", String(params.rejected_qty));
  if (params.transferred_qty != null)
    search.set("transferred_qty", String(params.transferred_qty));
  if (params.remaining != null) search.set("remaining", String(params.remaining));
  if (params.limit != null) search.set("limit", String(params.limit));
  const { data } = await apiClient.get<SectionBoardColumnValuesResponse>(
    `/shopfloor/sections/${sectionId}/board/column-values?${search.toString()}`,
    makeRequestConfig(options)
  );
  return data;
}

export async function listDailyPlans(
  sectionId: number,
  options?: ShopfloorRequestOptions,
): Promise<DailyPlanSummary[]> {
  const { data } = await apiClient.get<DailyPlanSummary[]>(
    `/daily-plans/sections/${sectionId}`,
    makeRequestConfig(options),
  );
  return data;
}


export async function getDailyPlanComposition(
  planId: number,
  options?: ShopfloorRequestOptions,
): Promise<DailyPlanCompositionResponse> {
  const { data } = await apiClient.get<DailyPlanCompositionResponse>(
    `/daily-plans/${planId}/items`,
    makeRequestConfig(options),
  );
  return data;
}

export async function createDailyPlan(
  payload: CreateDailyPlanInput,
  options?: ShopfloorRequestOptions,
): Promise<DailyPlanSummary> {
  const { data } = await apiClient.post<DailyPlanSummary>(
    "/daily-plans",
    payload,
    makeRequestConfig(options),
  );
  return data;
}

export async function revokeDailyPlanItem(
  planId: number,
  workTaskId: number,
  options?: ShopfloorRequestOptions,
): Promise<RevokeDailyPlanItemResponse> {
  const { data } = await apiClient.post<RevokeDailyPlanItemResponse>(
    `/daily-plans/${planId}/items/${workTaskId}/revoke`,
    undefined,
    makeRequestConfig(options),
  );
  return data;
}

export async function getSectionDailyStats(
  sectionId: number,
  params: { date_from: string; date_to: string },
  options?: ShopfloorRequestOptions
): Promise<DailyStatsResponse> {
  const search = new URLSearchParams({
    date_from: params.date_from,
    date_to: params.date_to,
  });
  const { data } = await apiClient.get<DailyStatsResponse>(
    `/shopfloor/sections/${sectionId}/daily-stats?${search.toString()}`,
    makeRequestConfig(options)
  );
  return data;
}

export async function getSectionsSummary(): Promise<SectionsSummaryResponse> {
  const { data } = await apiClient.get<SectionsSummaryResponse>("/shopfloor/sections/summary");
  return data;
}

export async function getPlantOverview(): Promise<PlantOverviewResponse> {
  const { data } = await apiClient.get<PlantOverviewResponse>("/shopfloor/overview");
  return data;
}

export async function getIncomingTransfers(
  sectionId: number,
  options?: ShopfloorRequestOptions
): Promise<IncomingTransfersResponse> {
  const { data } = await apiClient.get<IncomingTransfersResponse>(
    `/shopfloor/sections/${sectionId}/incoming-transfers`,
    makeRequestConfig(options)
  );
  return data;
}

export async function prepareSectionTask(
  payload: PrepareTaskInput
): Promise<PrepareTaskResponse> {
  const { data } = await apiClient.post<PrepareTaskResponse>(
    "/shopfloor/section-tasks/prepare",
    payload
  );
  return data;
}

export async function completeTask(
  taskId: number,
  payload: CompleteTaskInput,
  options?: ShopfloorRequestOptions
): Promise<{ task_id: number; movement_ids: number[]; defect_id: number | null; status: string; idempotent_replay?: boolean }> {
  const { data } = await apiClient.post(
    `/shopfloor/tasks/${taskId}/complete`,
    payload,
    makeRequestConfig(options)
  );
  return data;
}

export type SkipStageResponse = {
  task_id: number;
  status: string;
  skip_reason: string | null;
};

/**
 * Пометить этап «Пропущено» с обязательной причиной (#348).
 *
 * Сервер держит право (admin/section_manager) и пишет аудит; интерфейс лишь
 * проверяет, что причина непустая.
 */
export async function skipStage(
  taskId: number,
  payload: { reason: string },
  options?: ShopfloorRequestOptions,
): Promise<SkipStageResponse> {
  const { data } = await apiClient.post<SkipStageResponse>(
    `/shopfloor/tasks/${taskId}/skip`,
    payload,
    makeRequestConfig(options),
  );
  return data;
}

// ---------------------------------------------------------------------------
// Утилиты для работы с задачами
// ---------------------------------------------------------------------------

/**
 * Проверяет, является ли операция трансформирующей (меняет артикул).
 */
export function isTransformingTask(task: SectionBoardTask): boolean {
  return task.input_sku !== task.output_sku;
}

/**
 * Процент выполнения задачи (0–100).
 */
export function taskProgress(task: SectionBoardTask): number {
  const plan = parseFloat(task.planned_quantity);
  if (plan === 0) return 0;
  return Math.min(100, Math.round((parseFloat(task.cache.completed_quantity) / plan) * 100));
}

/**
 * Процент выполнения группы.
 */
export function groupProgress(group: TaskGroup): number {
  if (group.totalQtyPlan === 0) return 0;
  return Math.min(
    100,
    Math.round((group.totalQtyDone / group.totalQtyPlan) * 100),
  );
}

export interface SectionOperation {
  id: number;
  operation_code: string;
  operation_name: string;
  is_significant: boolean;
  icon?: string | null;
  icon_color?: string | null;
  group_code?: string | null;
  group_name?: string | null;
  sort_order?: number;
}

export async function getSectionOperations(
  sectionId: number,
): Promise<SectionOperation[]> {
  const { data } = await apiClient.get<SectionOperation[]>(
    `/shopfloor/sections/${sectionId}/operations`,
  );
  return data;
}

export async function updateSectionOperation(
  sectionId: number,
  opId: number,
  payload: { is_significant?: boolean; icon?: string | null; icon_color?: string | null },
): Promise<SectionOperation> {
  const { data } = await apiClient.patch<SectionOperation>(
    `/shopfloor/sections/${sectionId}/operations/${opId}`,
    payload,
  );
  return data;
}

export async function createSectionOperation(
  sectionId: number,
  payload: { operation_code: string; operation_name: string; is_significant?: boolean; icon?: string | null; icon_color?: string | null },
): Promise<SectionOperation> {
  const { data } = await apiClient.post<SectionOperation>(
    `/shopfloor/sections/${sectionId}/operations`,
    payload,
  );
  return data;
}

export async function deleteSectionOperation(
  sectionId: number,
  opId: number,
): Promise<{ status: string }> {
  const { data } = await apiClient.delete<{ status: string }>(
    `/shopfloor/sections/${sectionId}/operations/${opId}`,
  );
  return data;
}

export async function setTaskOperation(
  taskId: number,
  operationCode: string,
): Promise<{ task_id: number; operation_code: string; operation_name: string }> {
  const { data } = await apiClient.patch<{ task_id: number; operation_code: string; operation_name: string }>(
    `/shopfloor/tasks/${taskId}/operation`,
    { operation_code: operationCode },
  );
  return data;
}

// ---------------------------------------------------------------------------
// Bulk operation endpoints (savepoint-isolated per item)
// ---------------------------------------------------------------------------

export type BulkActionStatus = "success" | "failed" | "skipped";

export type BulkActionResult = {
  id: number;
  status: BulkActionStatus;
  reason: string | null;
  meta?: Record<string, unknown> | null;
};

export type BulkActionResponse = {
  results: BulkActionResult[];
};

export type BulkCompleteEntry = {
  task_id: number;
  good_quantity: number | string;
  defect_quantity?: number | string;
  defect_reason?: string | null;
  comment?: string | null;
  idempotency_key?: string | null;
  executor_user_id?: number | null;
  performed_at?: string | null;
  accounted_at?: string | null;
  shortage_strategy?: ShortageStrategy;
  auto_transfer_next?: boolean;
};

export async function bulkCompleteTasks(
  entries: BulkCompleteEntry[],
  options?: ShopfloorRequestOptions,
): Promise<BulkActionResponse> {
  const { data } = await apiClient.post<BulkActionResponse>(
    "/shopfloor/tasks/bulk-complete",
    { entries },
    makeRequestConfig(options),
  );
  return data;
}
