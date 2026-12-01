import { type PlanPositionOut, type ProductionPlanningRowDetail, type ProductionPlanningStage } from "@/shared/api/productionPlans"
import { type RowDetailsData } from "./types"
import { routeOrigin } from "@/shared/lib/routeMeta"
import { positionWarnings } from "@/shared/lib/planWarnings"
import { errorLabels, warningLabels } from "@/shared/lib/generated-labels"

// ─── Helpers ─────────────────────────────────────────────────────────────────

function translateLabel(code: string, labels: Record<string, string>): string {
  const [base, ...rest] = String(code).split(":")
  const label = labels[base] ?? base
  return rest.length > 0 ? `${label}: ${rest.join(":")}` : label
}

function translateLabels(codes: string[], labels: Record<string, string>): string[] {
  return codes.map((c) => translateLabel(c, labels))
}

function buildRawExcelRows(
  rawExcelRow: Record<string, unknown> | null | undefined,
  payload: Record<string, unknown> | null | undefined,
): { rowNumber: string; text: string }[] | undefined {
  const rawColumnsByRow = payload?.raw_columns_by_row as Record<string, Record<string, unknown>> | undefined
  if (rawColumnsByRow && Object.keys(rawColumnsByRow).length > 0) {
    return Object.entries(rawColumnsByRow)
      .sort(([a], [b]) => Number(a) - Number(b))
      .map(([num, data]) => ({
        rowNumber: num,
        text: Object.values(data).filter(Boolean).map(String).join(" | "),
      }))
  }
  if (rawExcelRow && Object.keys(rawExcelRow).length > 0) {
    const rowNum = String((payload?.row_numbers as number[] | undefined)?.[0] ?? "")
    return [{
      rowNumber: rowNum,
      text: Object.values(rawExcelRow).filter(Boolean).map(String).join(" | "),
    }]
  }
  return undefined
}

// ─── Adapters ────────────────────────────────────────────────────────────────

export function adaptPlanPositionOut(pos: PlanPositionOut): RowDetailsData {
  const payload = pos.payload || {}
  return {
    id: pos.id,
    sourceRowNumber: pos.source_row_number,
    sku: pos.source_sku,
    name: pos.source_name,
    quantity: pos.quantity,
    status: pos.status,
    routeName: pos.route_name,
    routeError: pos.route_error ? translateLabel(pos.route_error, errorLabels) : null,
    routeOrigin: routeOrigin({
      route_source: pos.route_source,
      route_origin: pos.route_origin,
      route_match_quality: pos.route_match_quality,
      route_assigned_at: pos.route_assigned_at,
    }),
    errors: translateLabels(pos.errors, errorLabels),
    // Предупреждения — с позиции (#328), по одному правилу с features.
    warnings: translateLabels(positionWarnings(pos), warningLabels),
    productionPlanId: pos.production_plan_id,
    routeCheckIssues: [],
    rawExcelRows: buildRawExcelRows(pos.raw_excel_row, pos.payload),
    quantityPerHanger: pos.quantity_per_hanger ?? null,
    quantityPerHangerSource: pos.quantity_per_hanger_source ?? null,
    quantityPerHangerOverridden: payload.quantity_per_hanger != null,
    // Отсутствие поля — «маршрут неизвестен», а не «анодирования нет»:
    // прежнее поведение (норма есть). Ложное false здесь стёрло бы норму.
    routeHasAnodizing: pos.route_has_anodizing ?? undefined,
    productId: pos.product_id,
    originalQuantity: (payload.original_quantity as string | undefined) ?? null,
  }
}

export function adaptExecutionDetail(detail: ProductionPlanningRowDetail): RowDetailsData {
  return {
    id: detail.plan_position_id,
    sourceRowNumber: detail.source_row_number,
    sku: detail.source_sku,
    name: detail.source_name,
    quantity: detail.quantity,
    status: detail.position_status,
    routeName: detail.route_name,
    routeError: detail.route_error,
    routeOrigin: routeOrigin({
      route_source: detail.route_source,
      route_origin: detail.route_origin,
      route_match_quality: detail.route_match_quality,
      route_assigned_at: detail.route_assigned_at,
    }),
    errors: [],
    warnings: [],
    productionPlanId: detail.production_plan_id,
    stages: detail.stages,
    statusHistory: detail.status_history ?? [],
    // null/нет поля — маршрут неизвестен, а не «анодирования нет».
    routeHasAnodizing: detail.route_has_anodizing ?? undefined,
    rawExcelRows: buildRawExcelRows(detail.raw_excel_row, detail.payload),
    currentStageSectionId: (detail as any).current_stage_section_id,
    currentStageSectionName: (detail as any).current_stage_section_name,
    currentStageSectionCode: (detail as any).current_stage_section_code,
    currentStageSequence: (detail as any).current_stage_sequence,
    currentStageOperation: (detail as any).current_stage_operation,
    currentStageTaskStatus: (detail as any).current_stage_task_status,
  }
}

export function adaptRawImportRow(row: Record<string, unknown>): RowDetailsData {
  const afterData = (row.after_data as Record<string, unknown>) || {}
  const sourceRowNumber = (row.source_row_number as number) ?? null
  const sku = (afterData.source_sku ?? row.source_sku ?? "") as string
  const name = (afterData.source_name ?? row.source_name ?? null) as string | null
  const quantity = (row.quantity ?? "") as string | number
  const status = (row.status ?? "") as string
  const routeName = (row.route_name ?? null) as string | null

  const rawErrors = (row.errors as string[] | undefined) ?? []
  const rawWarnings = (row.warnings as string[] | undefined) ?? []

  const payload = (row.payload as Record<string, unknown> | undefined) ?? {}
  const rawExcelRows = buildRawExcelRows(
    payload.raw_excel_row as Record<string, unknown> | undefined,
    payload,
  )

  return {
    id: sourceRowNumber ?? (payload.row_numbers as number[] | undefined)?.[0] ?? 0,
    sourceRowNumber,
    sku,
    name,
    quantity,
    status,
    routeName,
    routeError: null,
    routeOrigin: routeOrigin({
      route_source: (row.route_source as string | null) ?? null,
      route_origin: (row.route_origin as string | null) ?? null,
      route_match_quality: (row.route_match_quality as string | null) ?? null,
      route_assigned_at: (row.route_assigned_at as string | null) ?? null,
    }),
    errors: translateLabels(rawErrors, errorLabels),
    warnings: translateLabels(rawWarnings, warningLabels),
    productionPlanId: 0,
    rawExcelRows,
  }
}
