import { apiClient } from "./client";
import type { CutLayout } from "./cutLayout";
import type { ImportOperationStep } from "./stock";
import type { ShortageStrategy } from "./shopfloor";

export type PlanStatus = "draft" | "validated" | "approved" | "partially_released" | "released" | "cancelled";
export type PlanPositionStatus = "draft" | "invalid" | "valid" | "approved" | "released" | "cancelled";
export type ReleaseBatchType = "near_term" | "weekly" | "future_preparation" | "manual";

export type ProductionPlanPreview = Record<string, unknown> & {
  id?: number;
  status?: PlanStatus;
  positions?: Record<string, unknown>[];
};

/** Ответ apply: превью плана плюс отчётность по строкам сета (#172). */
export type PlanChangeSetApplyResult = ProductionPlanPreview & {
  created_positions?: number;
  updated_positions?: number;
  ignored_positions?: number;
  cancelled_positions?: number;
  skipped_invalid_positions?: number;
  duplicates?: number;
};

export type ApprovePositionResponse = {
  id: number;
  production_plan_id: number;
  status: PlanPositionStatus;
  validation_status: string;
  validation_errors: Record<string, unknown> | null;
  /** Предупреждения позиции (#328) — сырые коды, статус не меняют. */
  validation_warnings: string[];
};

export type CreateReleaseBatchPositionInput = {
  plan_position_id: number;
  release_quantity?: string | number;
};

export type CreatePlanReleaseBatchInput = {
  name?: string;
  batch_type?: ReleaseBatchType;
  positions?: CreateReleaseBatchPositionInput[];
};

export type ReleaseBatchSummary = Record<string, unknown>;

export type PlanSummary = {
  id: number;
  plan_no: string;
  name: string;
  status: PlanStatus;
  total_positions: number;
  draft_positions: number;
  approved_positions: number;
  released_positions: number;
  created_at: string;
};

export async function listPlans() {
  const { data } = await apiClient.get<PlanSummary[]>("/production-plans");
  return data;
}

export async function previewProductionPlan(productionPlanId: number) {
  const { data } = await apiClient.get<ProductionPlanPreview>(`/production-plans/${productionPlanId}/preview`);
  return data;
}

export async function applyProductionPlanChangeSet(
  productionPlanId: number,
  changeSetId: number,
  options?: { skipInvalid?: boolean },
) {
  const { data } = await apiClient.post<PlanChangeSetApplyResult>(
    `/production-plans/${productionPlanId}/change-sets/${changeSetId}/apply`,
    undefined,
    {
      params: {
        skip_invalid: options?.skipInvalid || undefined,
      },
    },
  );
  return data;
}

export async function rollbackProductionPlanChangeSet(productionPlanId: number, changeSetId: number) {
  const { data } = await apiClient.post<ProductionPlanPreview>(
    `/production-plans/${productionPlanId}/change-sets/${changeSetId}/rollback`,
  );
  return data;
}

export async function discardProductionPlanChangeSet(productionPlanId: number, changeSetId: number) {
  const { data } = await apiClient.delete<{ deleted: boolean; change_set_id: number }>(
    `/production-plans/${productionPlanId}/change-sets/${changeSetId}`,
  );
  return data;
}

export async function approveProductionPlanPosition(
  productionPlanId: number,
  positionId: number,
  options?: { force?: boolean; reason?: string },
) {
  const { data } = await apiClient.post<ApprovePositionResponse>(
    `/production-plans/${productionPlanId}/positions/${positionId}/approve`,
    // Причина — в теле: текст оператора не должен попадать в URL.
    options?.force ? { reason: options.reason ?? null } : undefined,
    {
      params: options?.force ? { force: true } : undefined,
    },
  );
  return data;
}

export async function createPlanReleaseBatch(productionPlanId: number, payload: CreatePlanReleaseBatchInput) {
  const { data } = await apiClient.post<ReleaseBatchSummary>(`/production-plans/${productionPlanId}/release-batches`, payload);
  return data;
}

export type PlanFileInfo = {
  batch_id: number;
  file_id: number;
  production_plan_id: number;
  change_set_id: number | null;
  filename: string;
  extension: string;
  size_bytes: number;
  sheet_name: string;
  total_rows: number;
  parsed_rows: number;
  status: string;
  created_at: string;
  applied_at: string | null;
  /**
   * Батч убран из списка (ADR-0056). Ортогонально `status`: скрытым может
   * быть и применённый, и распознанный, и откаченный батч.
   */
  hidden?: boolean;
};

export type PlanPositionOut = {
  id: number;
  production_plan_id: number;
  source_sku: string;
  source_name: string | null;
  quantity: string;
  status: string;
  validation_status: string;
  errors: string[];
  /**
   * Предупреждения импорта, персистированные на позиции (#328): пишутся при
   * применении change-set. Единственный источник предупреждений в ответе
   * (#334): legacy-поле `warnings` из PlanChangeItem API не отдаёт, а
   * исторические строки закрыл бэкфилл миграции 082.
   */
  validation_warnings: string[];
  source_row_number: number | null;
  source_row_numbers?: number[] | null;
  source_ref?: string | null;
  product_id: number | null;
  route_id: number | null;
  route_profile_id: number | null;
  route_name: string | null;
  route_source: string | null;
  route_origin: string | null;
  route_match_quality: string | null;
  route_match_reason: string | null;
  route_assigned_at: string | null;
  route_manual_confirmed_at: string | null;
  route_error: string | null;
  raw_excel_row: Record<string, unknown> | null;
  payload?: Record<string, unknown> | null;
  // Индикатор остатка (#207): три числа с тремя именами.
  //   free_stock_quantity          — «Свободно на складах» (свойство склада)
  //   available_remainder_quantity — «Доступно для позиции» (минус чужие)
  //   deficit_quantity             — «Дефицит позиции»
  // null = данных о наличии нет (индикатор не показывается), 0 = ноль.
  free_stock_quantity?: number | null;
  available_remainder_quantity?: number | null;
  deficit_quantity?: number | null;
  /** Расшифровка группового остатка по SKU (backend #394). */
  free_stock_breakdown?: FreeStockBreakdownLine[];
  // Авторасчёт «количество на подвес» (#66): расчёт на лету по длине позиции.
  quantity_per_hanger?: number | null;
  quantity_per_hanger_source?: "auto" | "manual" | null;
  /**
   * Норма подвеса существует только на маршруте с анодированием (ADR-0085).
   * false — нормы нет; null/нет поля — маршрут неизвестен (прежнее поведение).
   */
  route_has_anodizing?: boolean | null;
  // Операция группы строк (ADR-0003): один вход, 1..N выходов.
  input_quantity?: string | null;
  input_dimensions?: Record<string, unknown> | null;
  outputs?: { row_number?: number; quantity: string; dimensions: Record<string, unknown> | null }[] | null;
  // Габарит задания позиции (тикет #95): колонка «Размер» на странице плана.
  dimensions?: Record<string, unknown> | null;
  dimensions_label?: string | null;
  /**
   * Колонка «Размер»: раскрой частями — вход и распилы; `null` без габаритов,
   * тогда показывается `dimensions_label`.
   */
  cut_layout?: CutLayout | null;
};

export type PlanFilesParams = {
  /** Показать и убранные из списка батчи (ADR-0056). */
  includeHidden?: boolean;
};

export async function planFiles(planId: number, params?: PlanFilesParams) {
  const { data } = await apiClient.get<PlanFileInfo[]>(`/production-plans/${planId}/files`, {
    params: params?.includeHidden ? { include_hidden: true } : undefined,
  });
  return data;
}

export async function allPlanFiles(params?: PlanFilesParams) {
  const { data } = await apiClient.get<PlanFileInfo[]>("/production-plans/all-files", {
    params: params?.includeHidden ? { include_hidden: true } : undefined,
  });
  return data;
}

/**
 * «Убрать из списка» (ADR-0056): скрыть батч, не тронув позиции, задачи,
 * ledger и журнал. Физическое удаление — отдельное действие `deleteImportBatch`.
 */
export async function hideImportBatch(planId: number, batchId: number, opts?: { reason?: string }) {
  const { data } = await apiClient.post<{ hidden: boolean; batch_id: number }>(
    `/production-plans/${planId}/batches/${batchId}/hide`,
    opts?.reason ? { reason: opts.reason } : undefined,
  );
  return data;
}

export type AllPlanPositionsParams = {
  limit?: number;
  offset?: number;
  search?: string;
  /** Мультисортировка строкой `поле:направление,...` (контракт `app/core/sorting.py`). */
  sort?: string;
  status?: string;
  validation_status?: string;
  source_sku?: string;
  source_name?: string;
  /** Имя маршрута; «Не назначен» — позиции без маршрута (как в справочнике). */
  route_name?: string;
  has_route?: string;
  has_errors?: string;
  has_warnings?: string;
  /** Фильтр точного совпадения по габариту: JSON-строка (`{"length_mm":2700}`) или `null` для безразмерных. */
  dimensions?: string;
  /** Точное совпадение по id позиции: догрузка цели перехода по дублю (#270). */
  plan_position_id?: number;
};

export type AllPlanPositionsListResponse = {
  positions: PlanPositionOut[];
  total: number;
  limit: number;
  offset: number;
};

export async function allPlanPositions(params?: AllPlanPositionsParams) {
  const { data } = await apiClient.get<AllPlanPositionsListResponse>(
    "/production-plans/all-positions",
    { params },
  );
  return data;
}

/** Поля колонок «Планирования», для которых сервер отдаёт справочник (#539). */
export type AllPlanPositionsColumnValueField =
  | "source_row_number"
  | "source_sku"
  | "source_name"
  | "route"
  | "status"
  | "validation_status"
  | "errors"
  | "warnings"
  | "dimensions";

/**
 * Параметры справочника значений: те же фильтры списка, но без пагинации,
 * сортировки и `plan_position_id` — они меняют страницу, а не домен.
 */
export type AllPlanPositionsColumnValuesParams = Omit<
  AllPlanPositionsParams,
  "limit" | "offset" | "sort" | "plan_position_id"
> & {
  column: AllPlanPositionsColumnValueField;
  limit?: number;
};

export type AllPlanPositionsColumnValuesResponse = {
  values: string[];
  /** Сколько различных значений в выборке — до нарезки `values` лимитом. */
  total: number;
  truncated: boolean;
};

export async function getAllPlanPositionsColumnValues(
  params: AllPlanPositionsColumnValuesParams,
) {
  const { data } = await apiClient.get<AllPlanPositionsColumnValuesResponse>(
    "/production-plans/all-positions/column-values",
    { params },
  );
  return data;
}

export async function cancelledPositions() {
  const { data } = await apiClient.get<PlanPositionOut[]>("/production-plans/cancelled-positions");
  return data;
}

export async function cancelPosition(planId: number, positionId: number) {
  const { data } = await apiClient.post(`/production-plans/${planId}/positions/${positionId}/cancel`);
  return data;
}

export async function allPositions(planId: number) {
  const { data } = await apiClient.get<PlanPositionOut[]>(`/production-plans/${planId}/all-positions`);
  return data;
}

export type PlanDuplicateGroup = {
  source_fingerprint: string;
  positions: {
    id: number;
    source_sku: string;
    source_name: string | null;
    quantity: string;
    source_row_number: number | null;
    status: string;
    validation_errors: string[];
    validation_warnings: string[];
    source_fingerprint?: string | null;
    source_row_hash?: string | null;
  }[];
};

export async function getPlanDuplicates(planId: number) {
  const { data } = await apiClient.get<PlanDuplicateGroup[]>(`/production-plans/${planId}/duplicates`);
  return data;
}

export type RouteCheckSection = { id: number; code: string | null; name: string | null };
export type RouteCheckCandidate = {
  route_id: number;
  route_name: string;
  section_ids: number[];
  section_codes: string[];
  missing_required_section_ids: number[];
  excluded_present_section_ids: number[];
  extra_controlled_sections_count: number;
  matched: boolean;
};

export type RouteCheckConditionDiagnostic = {
  source: "excel" | "payload" | "product" | string;
  field_path: string;
  operator: string;
  expected: unknown;
  actual: unknown;
  matched: boolean;
  resolved_by?: string | null;
  excel_column_index?: number | null;
  excel_column_letter?: string | null;
  excel_header?: string | null;
  excel_actual_column_index?: number | null;
  excel_actual_column_letter?: string | null;
  excel_actual_header?: string | null;
  excel_header_match?: boolean | null;
  issues?: string[];
};

export type RouteCheckResponse = {
  expected_signature: {
    template_id: number | null;
    rule_profile_id: number | null;
    matched_rule_ids: number[];
    required_sections: RouteCheckSection[];
    excluded_sections: RouteCheckSection[];
    candidate_routes: RouteCheckCandidate[];
    selected_route_id: number | null;
    route_match_reason: string | null;
    condition_diagnostics?: RouteCheckConditionDiagnostic[];
    excel_column_diagnostics?: RouteCheckConditionDiagnostic[];
  };
  active_route_snapshot: {
    route_id: number;
    route_name: string;
    route_source: string;
    steps: { sequence: number; section_id: number; section_code: string; section_name: string; section_type: string; operation_name: string }[];
    diagnostic?: {
      error: string | null;
      template_id: number | null;
      rule_profile_id: number | null;
      matched_rule_ids: number[];
      required_sections: RouteCheckSection[];
      excluded_sections: RouteCheckSection[];
      candidate_routes: RouteCheckCandidate[];
      selected_route_id: number | null;
      route_match_reason: string | null;
      condition_diagnostics?: RouteCheckConditionDiagnostic[];
      excel_column_diagnostics?: RouteCheckConditionDiagnostic[];
    };
  } | null;
  match: boolean;
  issues: string[];
  route_signature: RouteSignatureCheck;
};

export type RouteSignatureStep = {
  stage_kind: string;
  section_code: string;
  operation_codes: string[];
  is_significant: boolean;
  transforms_dimensions: boolean;
  is_final: boolean;
  /** Подписи для человека; в тождество маршрута не входят. */
  section_name?: string | null;
  operation_names?: string[];
};

/** Сигнатура маршрута позиции: ожидаемая, фактическая и вердикт (#214). */
export type RouteSignatureCheck = {
  verdict: "match" | "mismatch" | "unknown";
  expected: string | null;
  expected_steps: RouteSignatureStep[];
  actual: string | null;
  actual_steps: RouteSignatureStep[];
};

export async function routeCheck(planId: number, positionId: number) {
  const { data } = await apiClient.get<RouteCheckResponse>(`/production-plans/${planId}/positions/${positionId}/route-check`);
  return data;
}

export type SectionTotalsLine = {
  section_id: number;
  section_code: string;
  section_name: string;
  section_type: string | null;
  positions_count: number;
  planned_input_quantity: string;
  planned_output_quantity: string;
};

export type SectionTotalsResponse = {
  production_plan_id: number;
  totals: SectionTotalsLine[];
};

export async function sectionTotals(planId: number) {
  const { data } = await apiClient.get<SectionTotalsResponse>(`/production-plans/${planId}/section-totals`);
  return data;
}

export async function batchAssignRoute(planId: number, positionIds: number[], routeId: number | null) {
  const { data } = await apiClient.post(`/production-plans/${planId}/positions/batch-assign-route`, {
    position_ids: positionIds,
    route_id: routeId,
  });
  return data as { updated_count: number; route_id: number | null; route_name: string | null };
}

export type BatchDeleteBlocker = {
  position_id: number;
  reason: string;
};

export type BatchDeleteConflict = {
  code: "batch_has_released_positions" | "downstream_transfers_exist";
  blockers: BatchDeleteBlocker[];
  safe_action: "delete_drafts_only";
  drafts: number;
};

export type BatchDeleteResult = {
  deleted: boolean;
  batch_id: number;
  mode?: "delete_drafts_only";
  deleted_drafts?: number;
  blockers?: BatchDeleteBlocker[];
};

export async function deleteImportBatch(planId: number, batchId: number, opts?: { deleteDraftsOnly?: boolean }) {
  const params = opts?.deleteDraftsOnly ? { delete_drafts_only: true } : undefined;
  const { data } = await apiClient.delete(`/production-plans/${planId}/batches/${batchId}`, { params });
  return data as BatchDeleteResult;
}

export type BatchForceDeletePreview = {
  batch_id: number;
  filename: string;
  production_plan_id: number;
  positions: number;
  section_plan_lines: number;
  work_tasks: number;
  transfers: number;
  defects: number;
  ledger_entries: number;
  stock_effects: Array<{
    product_sku: string;
    location_id: number;
    location_code: string;
    dimensions: Record<string, unknown> | null;
    // ADR-0055: операции — часть ключа остатка. Две строки одного артикула,
    // локации и длины с разными операциями — разные остатки, и свод обязан их
    // различать, иначе сводятся в одну неразличимую строку.
    completed_operations: string[] | null;
    // Признак, развитый справочником: источник названий для подписи в диалоге
    // («Пресс (окно)», а не PRESS_WINDOW) — тот же формат, что у доски остатков.
    // Пусто у обоих пустых состояний: различает их именно completed_operations.
    completed_stages?: ImportOperationStep[];
    net_delta: string;
    ledger_entries: number;
  }>;
  blockers: BatchDeleteBlocker[];
};

export type ForceDeleteResult = {
  deleted: true;
  mode: "force";
  batch_id: number;
  filename: string;
  positions: number;
  section_plan_lines: number;
  work_tasks: number;
  transfers: number;
  defects: number;
  ledger_entries: number;
  purged_action_ids: number[];
  history_action_id: number;
};

export async function getBatchForceDeletePreview(planId: number, batchId: number) {
  const { data } = await apiClient.get<BatchForceDeletePreview>(
    `/production-plans/${planId}/batches/${batchId}/force-delete-preview`,
  );
  return data;
}

export async function forceDeleteImportBatch(
  planId: number,
  batchId: number,
  payload: { confirmation: string; reason: string },
) {
  const { data } = await apiClient.delete<ForceDeleteResult>(
    `/production-plans/${planId}/batches/${batchId}/force`,
    { data: payload },
  );
  return data;
}

export async function batchAssignRouteGlobal(positionIds: number[], routeId: number | null) {
  const { data } = await apiClient.post(`/production-plans/positions/batch-assign-route`, {
    position_ids: positionIds,
    route_id: routeId,
  });
  return data as { updated_count: number; route_id: number | null; route_name: string | null };
}

export type ProductionPlanningRow = {
  plan_position_id: number;
  production_plan_id: number;
  source_row_number: number | null;
  source_sku: string;
  source_name: string | null;
  quantity: number;
  /**
   * Полноразмерное сырьё позиции (штуки входа, ADR-0003): до пилы материал
   * считается заготовками сырьевой длины. `null` — позиция без резки.
   */
  input_quantity?: number | null;
  /** Габарит задания позиции (ADR-0001), например `{"length_mm": 2700}`; null — безразмерные. */
  dimensions?: Record<string, unknown> | null;
  /** Готовая подпись размера («2,7 м» / «—»). */
  dimensions_label?: string | null;
  /** Колонка «Размер»: раскрой частями — вход и распилы (без раскроя — `null`). */
  cut_layout?: CutLayout | null;
  /** Норма «количество на подвес» (штук), как на странице плана. */
  quantity_per_hanger?: number | null;
  /** Количество из плана (Excel) — левое число ячейки «Кол-во», показывается без сырья. */
  original_quantity?: string | null;
  position_status: string;
  validation_status: string;
  route_id: number | null;
  route_name: string | null;
  route_source: string | null;
  route_origin: string | null;
  route_match_quality: string | null;
  route_match_reason: string | null;
  route_assigned_at: string | null;
  route_manual_confirmed_at: string | null;
  route_error: string | null;
  is_released: boolean;
  has_tasks: boolean;
  is_completed: boolean;
  current_stage_section_id: number | null;
  current_stage_sequence: number | null;
  current_stage_operation: string | null;
  current_stage_section_code: string | null;
  current_stage_section_name: string | null;
  current_stage_task_status: string | null;
  route_steps?: {
    section_id: number;
    section_icon: string | null;
    section_icon_color: string | null;
    sequence: number;
  }[];
  // Индикатор остатка (#207): три числа с тремя именами.
  //   free_stock_quantity          — «Свободно на складах» (свойство склада)
  //   available_remainder_quantity — «Доступно для позиции» (минус чужие)
  //   deficit_quantity             — «Дефицит позиции»
  // null = данных о наличии нет (индикатор не показывается), 0 = ноль.
  free_stock_quantity?: number | null;
  available_remainder_quantity?: number | null;
  deficit_quantity?: number | null;
  /** Расшифровка группового остатка по SKU (backend #394). */
  free_stock_breakdown?: FreeStockBreakdownLine[];
};

export type ProductionPlanningRouteSnapshotStep = {
  route_step_id: number;
  sequence: number;
  section_id: number;
  section_code: string;
  section_name: string;
  section_type: string | null;
  section_icon: string | null;
  section_icon_color: string | null;
  operation_code: string | null;
  operation_name: string;
};

export type ProductionPlanningStage = {
  /** Причина пропуска этапа (#207); заполняется только при task_status = «skipped». */
  skip_reason?: string | null;
  flow_events: {
    step: string;
    label: string;
    quantity: number;
    event_at: string | null;
    task_id: number | null;
    transfer_id: number | null;
    from_section_name?: string | null;
    to_section_name?: string | null;
    manual_route_pass?: boolean;
  }[];
  route_step_id: number;
  section_id: number;
  section_code: string;
  section_name: string;
  section_type?: string | null;
  section_icon: string | null;
  section_icon_color: string | null;
  sequence: number;
  operation_code: string | null;
  operation_name: string;
  planned_quantity: number;
  completed_quantity: number;
  transferred_quantity: number;
  rejected_quantity: number;
  execution_percent: number;
  transfer_percent: number;
  reject_percent: number;
  task_status: string;
  not_started: boolean;
  issued_qty: number;
  issued_last_at: string | null;
  accounted_good_qty: number;
  accounted_reject_qty: number;
  accounted_total_qty: number;
  accounted_last_at: string | null;
  sent_qty: number;
  sent_last_at: string | null;
  accepted_by_next_qty: number;
  accepted_by_next_last_at: string | null;
};

export type ProductionPlanningRowDetail = {
  plan_position_id: number;
  production_plan_id: number;
  source_row_number: number | null;
  source_sku: string;
  source_name: string | null;
  quantity: number;
  position_status: string;
  validation_status: string;
  route_id: number | null;
  route_name: string | null;
  route_source: string | null;
  route_origin: string | null;
  route_match_quality: string | null;
  route_match_reason: string | null;
  route_assigned_at: string | null;
  route_manual_confirmed_at: string | null;
  route_error: string | null;
  is_released: boolean;
  has_tasks: boolean;
  not_started: boolean;
  /**
   * Норма подвеса есть только у маршрута с анодированием (ADR-0085).
   * null/нет поля — маршрут неизвестен (прежнее поведение).
   */
  route_has_anodizing?: boolean | null;
  current_stage_section_id: number | null;
  current_stage_sequence: number | null;
  current_stage_operation: string | null;
  current_stage_section_code: string | null;
  current_stage_section_name: string | null;
  current_stage_task_status: string | null;
  route_snapshot: {
    route_id: number;
    route_name: string | null;
    route_source: string;
    route_origin?: string | null;
    route_match_quality?: string | null;
    route_match_reason?: string | null;
    route_assigned_at?: string | null;
    route_manual_confirmed_at?: string | null;
    steps: ProductionPlanningRouteSnapshotStep[];
  } | null;
  stages: ProductionPlanningStage[];
  status_history: StatusHistoryEntry[];
  raw_excel_row: Record<string, unknown> | null;
  payload?: Record<string, unknown> | null;
  // Индикатор остатка (#207): три числа с тремя именами.
  //   free_stock_quantity          — «Свободно на складах» (свойство склада)
  //   available_remainder_quantity — «Доступно для позиции» (минус чужие)
  //   deficit_quantity             — «Дефицит позиции»
  // null = данных о наличии нет (индикатор не показывается), 0 = ноль.
  free_stock_quantity?: number | null;
  available_remainder_quantity?: number | null;
  deficit_quantity?: number | null;
  /** Расшифровка группового остатка по SKU (backend #394). */
  free_stock_breakdown?: FreeStockBreakdownLine[];
};

export type ListProductionPlanningRowsParams = {
  section_id?: number;
  limit?: number;
  offset?: number;
  search?: string;
  /** Мультисортировка строкой `поле:направление,...` (контракт `app/core/sorting.py`). */
  sort?: string;
  plan_position_id?: string;
  source_row_number?: string;
  production_plan_id?: string;
  product_sku?: string;
  source_sku?: string;
  source_name?: string;
  quantity?: string;
  route_name?: string;
  status?: string;
  current_stage_section_name?: string;
  /** Фильтр точного совпадения по габариту: JSON-строка (`{"length_mm":2700}`) или `null` для безразмерных. */
  dimensions?: string;
};

export type ProductionPlanningRowsListResponse = {
  rows: ProductionPlanningRow[];
  total: number;
  limit: number;
  offset: number;
};

export async function listProductionPlanningRows(params?: ListProductionPlanningRowsParams) {
  const { data } = await apiClient.get<ProductionPlanningRowsListResponse>(
    "/production-planning/rows",
    { params },
  );
  return data;
}

/** Колонка, для которой сервер отдаёт справочник значений попапера (#538). */
export type ProductionPlanningColumnValueField =
  | "plan_position_id"
  | "row"
  | "sku"
  | "name"
  | "qty"
  | "route"
  | "status"
  | "stage"
  | "dimensions";

/**
 * Параметры справочника — те же фильтры, что у списка строк, но без
 * пагинации и сортировки: они меняют страницу, а не домен значений.
 */
export type ProductionPlanningColumnValuesParams = Pick<
  ListProductionPlanningRowsParams,
  | "section_id"
  | "plan_position_id"
  | "source_row_number"
  | "production_plan_id"
  | "product_sku"
  | "source_sku"
  | "source_name"
  | "quantity"
  | "route_name"
  | "status"
  | "current_stage_section_name"
  | "dimensions"
> & {
  column: ProductionPlanningColumnValueField;
  limit?: number;
  search?: string;
};

export type ProductionPlanningColumnValuesResponse = {
  values: string[];
  /** Сколько различных значений в выборке — до нарезки `values` лимитом. */
  total: number;
  truncated: boolean;
};

export async function getProductionPlanningColumnValues(
  params: ProductionPlanningColumnValuesParams,
) {
  const { data } = await apiClient.get<ProductionPlanningColumnValuesResponse>(
    "/production-planning/rows/column-values",
    { params },
  );
  return data;
}

export async function getProductionPlanningRowDetail(positionId: number) {
  const { data } = await apiClient.get<ProductionPlanningRowDetail>(`/production-planning/rows/${positionId}`);
  return data;
}

export type WorkTaskOut = {
  id: number;
  route_step_id: number;
  operation_name: string | null;
  operation_code: string | null;
  status: string;
  planned_quantity: number;
  completed_quantity: number;
  sequence: number;
};

export type PositionProgressOut = {
  total_steps: number;
  completed_steps: number;
  percent: number;
};

export type PlanningPositionOut = {
  plan_position_id: number;
  production_plan_id: number;
  source_row_number: number | null;
  source_sku: string;
  source_name: string | null;
  quantity: number;
  route_id: number | null;
  route_name: string | null;
  route_source: string | null;
  status: string;
  progress: PositionProgressOut;
  work_tasks: WorkTaskOut[];
};

export type PlanningSectionOut = {
  section_id: number;
  section_code: string;
  section_name: string;
  section_type: string;
  positions_count: number;
  ready_count: number;
  in_progress_count: number;
  completed_count: number;
  positions: PlanningPositionOut[];
};

export type ProductionPlanningOverview = {
  sections: PlanningSectionOut[];
};

export async function getProductionPlanningOverview() {
  const { data } = await apiClient.get<ProductionPlanningOverview>("/production-planning/overview");
  return data;
}

export type TakeToWorkResult = {
  position_id: number;
  status: "success" | "already_started" | "failed";
  reason: string | null;
  release_batch_id: number | null;
  internal_plan_id: number | null;
  tasks_created: number | null;
  /** Итог выдачи этой позиции (#282); `null` — подбор не запрашивался. */
  issue?: IssueSummary | null;
};

export type TakeToWorkResponse = {
  results: TakeToWorkResult[];
  /** Один общий итог группового запуска (#282): `issue_no === null`. */
  issue_summary?: IssueSummary | null;
};

// --- Автоподбор источника выдачи (#282) ------------------------------------

/**
 * Одна строка списка «откуда брать». Порядок и `take` считает сервер: UI
 * печатает строки в присланном порядке (у него нет своего сравнения) и не
 * даёт ввести количество или «добавить» склад.
 *
 * `remaining_after`: `null` — прочерк («не доходила очередь» или галочка
 * снята), `"0"` — склад вычерпан целиком. Это разные состояния.
 */
export type IssuePreviewCandidate = {
  balance_id: number;
  location_id: number;
  location_name: string;
  /** Ключ группы эквивалентов: клиент агрегирует по нему, не меняя порядок. */
  group_key: number;
  /** Фактический артикул строки остатка (может быть эквивалентом задания). */
  product_id: number;
  sku: string | null;
  dimensions: Record<string, unknown> | null;
  completed_operations: string[] | null;
  ops_count: number;
  available: string;
  take: string;
  remaining_after: string | null;
  included: boolean;
  target_sequence: number;
  order: number;
};

/** Расшифровка группового остатка по SKU (backend #394). */
export type FreeStockBreakdownLine = {
  product_id: number;
  sku: string | null;
  quantity: number;
};

/** Подсказка по включённым складам: «брак» / «есть другой размер». */
export type IssuePreviewHint = {
  kind: "defect" | "other_size" | string;
  location_id: number;
  location_name: string;
  quantity: string;
  text: string;
};

export type IssuePreviewOut = {
  position_id: number;
  product_id: number;
  /** Группа эквивалентов позиции; `null` — группа не разрешена (из одного). */
  group_key: number | null;
  /** SKU группы по возрастанию id — подпись «A, B (эквиваленты)». */
  group_skus: string[];
  required: string;
  required_dimensions: Record<string, unknown> | null;
  required_dimensions_label: string | null;
  collected: string;
  deficit: string;
  candidates: IssuePreviewCandidate[];
  hints: IssuePreviewHint[];
};

/** Тело `issue-preview`: схема сервера с `extra="forbid"` — лишнего поля нет. */
export type IssuePreviewRequest = {
  excluded_balance_ids: number[];
  release_quantity: number | string | null;
  product_id: number | null;
};

/**
 * Выбор оператора в «Взять в работу» одной позиции: только снятые галочки и
 * стратегия. Все ключи на сервере опциональны (`IssueSelection` в
 * `production_planning.py`), но для ручной выдачи они объявлены — иначе окно
 * отправляло бы «пустой» выбор вместо намерения.
 */
export type IssueManualSelection = {
  excluded_balance_ids: number[];
  shortage_strategy: ShortageStrategy;
  auto: false;
  idempotency_key?: string | null;
};

/**
 * Групповой запуск: галочек нет, подбор сам, итог один общий. `excluded_balance_ids`
 * в payload отсутствует вовсе — сервер всё равно обнуляет его при `auto`.
 */
export type IssueAutoSelection = {
  auto: true;
  idempotency_key?: string | null;
};

export type IssueSelection = IssueManualSelection | IssueAutoSelection;

export type IssueTransferSummary = {
  transfer_id: number;
  transfer_no: string;
  from_location_name: string | null;
  to_location_name: string | null;
  target_sequence: number | null;
  quantity: string;
};

export type IssueSkippedStageSummary = {
  task_id: number;
  sequence: number;
  stage_name: string | null;
};

/**
 * Итог выдачи одного запуска. `issue_no === null` — общий итог группового
 * запуска, где выдач несколько и номер у каждой свой.
 */
export type IssueSummary = {
  issue_no: string | null;
  required: string | null;
  collected: string | null;
  deficit: string | null;
  transfers: IssueTransferSummary[];
  skipped_stages: IssueSkippedStageSummary[];
};

/**
 * Предпросмотр подбора источника (#282). Вызов не мутирует БД, поэтому его
 * можно дёргать при каждом изменении галочек — пересчитаются «остаток после»
 * и итог.
 */
export async function issuePreview(positionId: number, payload: IssuePreviewRequest) {
  const { data } = await apiClient.post<IssuePreviewOut>(
    `/production-planning/rows/${positionId}/issue-preview`,
    payload,
  );
  return data;
}

export type BatchActionStatus = "success" | "failed" | "skipped";

export type BatchActionResult = {
  position_id: number;
  status: BatchActionStatus;
  reason: string | null;
};

export type BatchActionResponse = {
  results: BatchActionResult[];
};

export type CancelBatchRequest = {
  position_ids: number[];
  reason?: string;
};

export type RestoreBatchRequest = {
  position_ids: number[];
  reason?: string;
};

export type ManualPassInput = {
  target_route_step_id?: number;
  complete_route?: boolean;
  comment?: string;
  idempotency_key?: string;
};

export type ManualPassResponse = {
  position_id: number;
  target_route_step_id: number;
  target_task_id: number;
  complete_route: boolean;
  position_completed: boolean;
  tasks_created: number;
  movements_created: number;
  transfers_created: number;
  skipped_stages: number;
};

export async function takeToWork(
  positionIds: number[],
  /**
   * Выбранный оператором источник выдачи: `balance_id` — строка
   * `stock_balances` (#314). Бэкенд списывает её и выдаёт материал на этап
   * маршрута, чей вход совпадает с признаком операций этой строки.
   * Поддерживается только для одной позиции в запросе.
   */
  remainderAllocation?: Array<{ balance_id: number; quantity: number }>,
  releaseQuantity?: number,
  /**
   * Автоподбор источника выдачи (#282): снятые галочки и стратегия недостачи.
   * Для нескольких позиций разрешён только `auto: true` — галочки
   * принадлежат конкретной позиции.
   */
  issue?: IssueSelection,
) {
  // Источник — решение одной позиции: массовый путь его не выбирает
  // (`ExecutionDialogs` объясняет это оператору). Бэкенд отвечает 422, но
  // локальная ошибка говорит то же самое без бесполезного HTTP-статуса.
  if (remainderAllocation && remainderAllocation.length > 0 && positionIds.length !== 1) {
    throw new Error("Источник выдачи выбирается только для одной позиции");
  }
  if (issue && remainderAllocation && remainderAllocation.length > 0) {
    // Сервер отвечает 422 той же формулировкой: источник выбирается один раз.
    throw new Error(
      "Источник выдачи выбирается один раз: либо автоподбор (#282), либо явный выбор остатка (remainder_allocation)",
    );
  }
  // Снятые галочки и стратегия живут у одной позиции: групповой запуск умеет
  // только подбор без галочек (`auto`) с одним общим итогом (#282).
  if (issue && !issue.auto && positionIds.length !== 1) {
    throw new Error(
      "Автоподбор источника выдачи с снятыми галочками доступен для одной позиции; для группового запуска подбор идёт без галочек (auto)",
    );
  }
  const payload: {
    position_ids: number[];
    remainder_allocation?: Array<{ balance_id: number; quantity: number }>;
    release_quantity?: number;
    issue?: IssueSelection;
  } = {
    position_ids: positionIds,
    remainder_allocation: remainderAllocation,
  };
  if (releaseQuantity !== undefined) {
    payload.release_quantity = releaseQuantity;
  }
  if (issue !== undefined) {
    payload.issue = issue;
  }
  const { data } = await apiClient.post<TakeToWorkResponse>("/production-planning/rows/take-to-work", payload);
  return data;
}

export async function manualPassToStage(positionId: number, payload: ManualPassInput) {
  const { data } = await apiClient.post<ManualPassResponse>(`/production-planning/rows/${positionId}/manual-pass`, payload);
  return data;
}

export async function cancelPositionExecution(positionId: number) {
  const { data } = await apiClient.post(`/production-planning/rows/${positionId}/cancel`);
  return data;
}

export async function cancelPositionsExecutionBatch(payload: CancelBatchRequest) {
  const { data } = await apiClient.post<BatchActionResponse>("/production-planning/rows/cancel-batch", payload);
  return data;
}

export async function restorePositionExecution(positionId: number, reason?: string) {
  const { data } = await apiClient.post(`/production-planning/rows/${positionId}/restore`, { reason });
  return data;
}

export async function restorePositionsExecutionBatch(payload: RestoreBatchRequest) {
  const { data } = await apiClient.post<BatchActionResponse>("/production-planning/rows/restore-batch", payload);
  return data;
}

export async function restorePosition(planId: number, positionId: number, reason?: string) {
  const { data } = await apiClient.post(`/production-plans/${planId}/positions/${positionId}/restore`, { reason });
  return data;
}

export async function softDeleteCancelledPosition(planId: number, positionId: number, reason?: string) {
  const { data } = await apiClient.delete(`/production-plans/${planId}/positions/${positionId}`, {
    data: { reason },
  });
  return data;
}

export type UpdatePositionQuantityInput = {
  quantity: number | string;
  quantity_per_hanger?: number | null;
};

export async function updatePositionQuantity(
  planId: number,
  positionId: number,
  payload: UpdatePositionQuantityInput,
) {
  const { data } = await apiClient.patch<PlanPositionOut>(
    `/production-plans/${planId}/positions/${positionId}/quantity`,
    payload,
  );
  return data;
}

export type StatusHistoryEntry = {
  id: number;
  from_status: string;
  to_status: string;
  changed_by: number | null;
  changed_at: string;
  reason: string | null;
};

export async function getPositionHistory(planId: number, positionId: number) {
  const { data } = await apiClient.get<StatusHistoryEntry[]>(`/production-plans/${planId}/positions/${positionId}/history`);
  return data;
}

// --- Bulk action schemas (shared with backend BulkActionResponse) ----------

export type BulkActionStatus = "success" | "failed" | "skipped";

export type BulkActionResult<TMeta = Record<string, unknown>> = {
  id: number;
  status: BulkActionStatus;
  reason: string | null;
  meta?: TMeta | null;
};

export type BulkActionResponse<TMeta = Record<string, unknown>> = {
  results: BulkActionResult<TMeta>[];
};

export type BulkActionRequest = {
  ids: number[];
  reason?: string | null;
  force?: boolean;
};

export type SoftDeleteExecutionRequest = {
  position_ids: number[];
  reason?: string | null;
};

export type ManualPassExecutionRequest = {
  position_ids: number[];
  target_route_stage_id?: number | null;
  complete_route?: boolean;
  comment?: string | null;
  idempotency_key?: string | null;
};

export type ManualPassExecutionResult = {
  position_id: number;
  status: BulkActionStatus;
  reason: string | null;
  movements_created?: number | null;
  transfers_created?: number | null;
  tasks_created?: number | null;
  position_completed?: boolean | null;
};

export type ManualPassExecutionResponse = {
  results: ManualPassExecutionResult[];
};

export async function bulkApprovePositions(
  planId: number,
  ids: number[],
  force = false,
  reason?: string,
): Promise<BulkActionResponse> {
  const { data } = await apiClient.post<BulkActionResponse>(
    `/production-plans/${planId}/positions/bulk-approve`,
    { ids, force, reason },
  );
  return data;
}

export async function bulkDeletePositions(
  planId: number,
  ids: number[],
  reason?: string,
): Promise<BulkActionResponse> {
  const { data } = await apiClient.post<BulkActionResponse>(
    `/production-plans/${planId}/positions/bulk-delete`,
    { ids, reason },
  );
  return data;
}

export async function softDeletePositionsExecutionBatch(
  payload: SoftDeleteExecutionRequest,
): Promise<BatchActionResponse> {
  const { data } = await apiClient.post<BatchActionResponse>(
    "/production-planning/rows/soft-delete-batch",
    payload,
  );
  return data;
}

export async function manualPassPositionsExecutionBatch(
  payload: ManualPassExecutionRequest,
): Promise<ManualPassExecutionResponse> {
  const { data } = await apiClient.post<ManualPassExecutionResponse>(
    "/production-planning/rows/manual-pass-batch",
    payload,
  );
  return data;
}

export type ProductWipRemainder = {
  spg_id: number;
  spg_code: string;
  spg_name: string;
  /**
   * ADR-0055: ось операций — часть ключа остатка, поэтому две строки одного
   * артикула, участка и размера с разными операциями приходят раздельно.
   * `null` («не зафиксировано») и `[]` («без операций») — разные значения.
   */
  completed_operations?: string[] | null;
  /**
   * Этапы оси с иконками — данные для чипов. Подпись пустого состояния
   * печатает клиент сам (`formatCompletedOperationsLabel`): сервер текстом
   * не дублирует то, что он же прислал признаком (#242).
   */
  completed_stages: ImportOperationStep[];
  spg_icon: string | null;
  spg_icon_color: string | null;
  dimensions: Record<string, unknown> | null;
  dimensions_label: string;
  quantity: number;
  max_completed_seq: number;
};

export type ProductWipTask = {
  section_id: number;
  section_code: string;
  section_name: string;
  operation_name: string;
  section_icon: string | null;
  section_icon_color: string | null;
  dimensions: Record<string, unknown> | null;
  dimensions_label: string;
  planned_qty: number;
  completed_qty: number;
  issued_qty: number;
  active_tasks_count: number;
};

export type ProductWipStats = {
  sku: string;
  product_name: string;
  product_id: number | null;
  remainders: ProductWipRemainder[];
  in_work: ProductWipTask[];
  /** Парная строка A+B: остатки раскрыты покомпонентно (склад ведётся поштучно). */
  is_pair: boolean;
  components: ProductWipComponent[];
  /** Код деградации: product_pair_not_found — пары нет в справочнике. */
  warning: string | null;
};

/** Компонент пары в сводке: остатки одного артикула. */
export type ProductWipComponent = {
  sku: string;
  product_id: number | null;
  product_name: string;
  remainders: ProductWipRemainder[];
};

export async function getProductWipStats(sku: string) {
  const { data } = await apiClient.get<ProductWipStats>(`/production-planning/product-wip-stats/${encodeURIComponent(sku)}`);
  return data;
}
