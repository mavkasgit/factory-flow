import { type ProductionPlanningStage, type StatusHistoryEntry } from "@/shared/api/productionPlans"
import { type RouteOrigin } from "@/shared/lib/routeMeta"

export type RowDetailsContentMode = "stages" | "events"

export type RowDetailsData = {
  id: string | number
  sourceRowNumber: number | null
  sku: string
  name: string | null
  quantity: string | number
  status: string
  routeName: string | null
  routeError: string | null
  /** Происхождение маршрута: подпись, галочка «найден» или отсутствие данных. */
  routeOrigin: RouteOrigin
  errors: string[]
  warnings: string[]
  productionPlanId: number
  stages?: ProductionPlanningStage[]
  statusHistory?: StatusHistoryEntry[]
  routeCheckIssues?: string[]
  rawExcelRows?: { rowNumber: string; text: string }[]
  duplicateConflictIds?: number[]
  currentStageSectionId?: number | null
  currentStageSectionName?: string | null
  currentStageSectionCode?: string | null
  currentStageSequence?: number | null
  currentStageOperation?: string | null
  currentStageTaskStatus?: string | null
  quantityPerHanger?: number | null
  quantityPerHangerSource?: "auto" | "manual" | null
  quantityPerHangerOverridden?: boolean
  /**
   * Подвес — оснастка анодирования (ADR-0085): false — нормы нет вовсе;
   * null/undefined — маршрут неизвестен, работает прежнее поведение.
   */
  routeHasAnodizing?: boolean | null
  productId?: number | null
  originalQuantity?: string | number | null
}
