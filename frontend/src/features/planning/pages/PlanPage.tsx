import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { FileSpreadsheet, History, Plus, Upload, ListChecks } from "lucide-react"
import { useNavigate } from "react-router-dom"
import { ImportWizard } from "../ImportWizard"
import { ProductWipStatsDialog } from "@/entities/planning"
import { Button, Select, SelectContent, SelectItem, SelectTrigger, SelectValue, AlertDialog, AlertDialogContent, AlertDialogHeader, AlertDialogTitle, AlertDialogDescription, AlertDialogFooter, AlertDialogAction, AlertDialogCancel, DataTableColumnHeader, FiltersPanel, TableCornerResetHeader, TablePaginationFooter, DATA_TABLE_STYLES, type FiltersPanelField, Badge } from "@/shared/ui"
import { buildActiveFilterSummary } from "@/shared/ui/buildActiveFilterSummary"
import { usePaginatedTableQuery } from "@/shared/hooks/usePaginatedTableQuery"
import { useFilterableTable } from "@/shared/hooks/useFilterableTable"
import { isAnyDialogOpen } from "@/shared/lib/dialogOpen"
import { buildColumnFilterPredicate, buildColumnFilterValues } from "@/shared/lib/columnSpecs"
import { getAriaSort } from "@/shared/lib/multiSort"
import { toast } from "@/shared/ui"
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query"
import { allPlanPositions, PlanPositionOut, listPlans, batchAssignRouteGlobal, approveProductionPlanPosition, getPlanDuplicates, bulkApprovePositions, bulkDeletePositions, getAllPlanPositionsColumnValues, type AllPlanPositionsColumnValuesParams } from "@/shared/api/productionPlans"
import { listRoutes } from "@/shared/api/routes"
import { listAllImportTemplates } from "@/shared/api/importTemplates"
import { apiClient, getErrorMessage } from "@/shared/api/client"
import { queryKeys } from "@/shared/api/queryKeys"
import { invalidateAfter } from "@/shared/api/cacheInvalidation"
import { useColumnValues } from "@/shared/hooks/useColumnValues"
import { RowDetailsSidePanel, adaptPlanPositionOut } from "@/entities/planning"
import {
  BulkResultsDialog,
  summarizeBulkResults,
  useBulkSelection,
  type BulkActionResultItem,
  type BulkActionSummary,
  type BulkRunnerProgress,
} from "@/shared/bulk"
import { PositionRow } from "../components/PlanPositionRow"
import {
  DuplicateConflict,
  PlanSortField,
  PlanFiltersState,
  validationFilterOptions,
} from "../lib/plan-labels"
import { buildPlanColumnApiParams, buildPlanPositionsQuery, buildPlanSortParam } from "../lib/planApiParams"
import { planColumnLabels, planColumns, planServerValueField, PLAN_ACTIONS_COLUMN_WIDTH, PLAN_TABLE_MIN_WIDTH, PLAN_CLIENT_FILTER_FIELDS, isRouteFilterClientSide } from "../lib/planColumns"
import { planRowLinks } from "../lib/planRowLinks"
import { useDebouncedValue } from "@/shared/lib/useDebouncedValue";
import { TABLE_ROW_COMPACT } from "@/shared/lib/dataTableStyles"

/**
 * Ячейка шапки: стили таблицы данных плюс высота строки (ADR-0030).
 */
const headerCellClass = `${DATA_TABLE_STYLES.headerRow} ${DATA_TABLE_STYLES.headerCell} ${TABLE_ROW_COMPACT.headerCell}`

/** Столько значений попапер рисует; дальше — «показаны первые N из M» (#539). */
const PLAN_COLUMN_VALUES_LIMIT = 1000

/**
 * Контейнер прокрутки таблицы плана.
 *
 * `DATA_TABLE_STYLES.container` гасит горизонтальную прокрутку
 * (`overflow-x-hidden`), а план в неё упирается: колонки с фиксированными
 * ширинами не влезают в узкое окно, и при обрезке колонки
 * снова сжимаются, а это ровно тот дефект, который устранён `<colgroup>`.
 * Поэтому горизонтальный скролл объявлен здесь, рядом с таблицей.
 */
const planTableScrollStyle = { maxHeight: "70vh", overflowX: "auto" } as const

/** Один запуск массового утверждения: что уходит в API и что остаётся «пропущенным». */
type BulkApproveRun = {
  planId: number;
  ids: number[];
  force: boolean;
  skipped: BulkActionResultItem<number>[];
};

export function PlanPage() {
  const [importOpen, setImportOpen] = useState(false)
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const bulkSelection = useBulkSelection<number>()
  const [bulkMode, setBulkMode] = useState(false)
  const [bulkApproving, setBulkApproving] = useState(false)
  const [bulkDeleting, setBulkDeleting] = useState(false)
  const [bulkDeleteConfirmOpen, setBulkDeleteConfirmOpen] = useState(false)
  const [bulkProgress, setBulkProgress] = useState<BulkRunnerProgress | null>(null)
  const [bulkOverrideRun, setBulkOverrideRun] = useState<BulkApproveRun | null>(null)
  const [bulkOverrideReason, setBulkOverrideReason] = useState("")
  const [bulkResults, setBulkResults] = useState<BulkActionResultItem<number>[]>([])
  const [bulkSummary, setBulkSummary] = useState<BulkActionSummary | null>(null)
  const [bulkResultsOpen, setBulkResultsOpen] = useState(false)
  const [detailPosition, setDetailPosition] = useState<PlanPositionOut | null>(null)
  const [detailOpen, setDetailOpen] = useState(false)
  const [wipStatsSku, setWipStatsSku] = useState<string | null>(null)
  const [pendingScrollId, setPendingScrollId] = useState<number | null>(null)
  // Какая колонка открыла попапер: по этому сигналу грузится её справочник
  // значений, а не все девять запросов с открытием страницы (#539).
  const [openColumnField, setOpenColumnField] = useState<PlanSortField | null>(null)
  const tableScrollRef = useRef<HTMLDivElement>(null)
  const ringTimerRef = useRef<number | null>(null)
  const pairRingTimerRef = useRef<number | null>(null)

  // `useCallback`: `openDetail` уходит в строку таблицы пропом, и новая
  // ссылка на каждом рендере сводила бы `React.memo` у строки к нулю.
  const openDetail = useCallback((pos: PlanPositionOut) => {
    setDetailPosition(pos)
    setDetailOpen(true)
  }, [])

  const { data: plans } = useQuery({ queryKey: queryKeys.execution.plans(), queryFn: listPlans })
  const activePlan = plans && plans.length > 0 ? plans[0] : null

  const { data: routes } = useQuery({ queryKey: queryKeys.routes.all(), queryFn: () => listRoutes() })
  // Мемо той же причины, что у `openDetail`: `routes?.filter(...) ?? []`
  // создавал новый массив на каждом рендере и переходил в каждую строку.
  const activeRoutes = useMemo(() => routes?.filter(r => r.is_active) ?? [], [routes])

  const { data: templates } = useQuery({ queryKey: queryKeys.importTemplates.all(), queryFn: listAllImportTemplates })
  const activeTemplates = (templates ?? []).filter(t => t.is_active).sort((a, b) => a.sort_order - b.sort_order)

  const [filters, setFilters] = useState<PlanFiltersState>({
    status: "all",
    validation_status: "all",
    has_route: "all",
    has_errors: "all",
    has_warnings: "all",
    has_duplicates: "all",
  })
  const [searchQuery, setSearchQuery] = useState("")
  const debouncedSearchQuery = useDebouncedValue(searchQuery);
  const panelFiltersActive = useMemo(
    () =>
      searchQuery.trim().length > 0 ||
      Object.values(filters).some((value) => value !== "all"),
    [searchQuery, filters],
  )
  const {
    bindColumn,
    columnFilters,
    columnSearchQueries,
    debouncedColumnSearchQueries,
    sortConfigs,
    setSortConfigs,
    handleSort: handleSortChange,
    resetAll,
    hasActiveFilters: hasTableFiltersActive,
  } = useFilterableTable<PlanSortField>({
    extraHasActive: panelFiltersActive,
    onExtraReset: () => {
      setSearchQuery("")
      setFilters({
        status: "all",
        validation_status: "all",
        has_route: "all",
        has_errors: "all",
        has_warnings: "all",
        has_duplicates: "all",
      })
    },
  })



  const columnApiParams = useMemo(
    () => buildPlanColumnApiParams(columnFilters, debouncedColumnSearchQueries),
    [columnFilters, debouncedColumnSearchQueries],
  )

  // Значения панельного фильтра в контракте запроса: один объект на список и
  // на справочник значений, чтобы домен колонки считался по той же выборке.
  const panelQueryFilters = useMemo(
    () => ({
      status: filters.status,
      validationStatus: filters.validation_status,
      hasRoute: filters.has_route,
      hasErrors: filters.has_errors,
      hasWarnings: filters.has_warnings,
    }),
    [filters],
  )

  // Справочник значений колонки (#539): запрос уходит по открытию попапера.
  // Фильтр самой колонки снимается — иначе список схлопнулся бы к уже
  // выбранному значению; пагинация, сортировка и `plan_position_id` не
  // передаются: они меняют страницу, а не домен.
  const columnValuesParams = useMemo<AllPlanPositionsColumnValuesParams | null>(() => {
    if (!openColumnField) return null
    const column = planServerValueField(openColumnField)
    // Колонку считает экран (`clientOnly`): у неё остаётся локальный список.
    if (!column) return null
    const columnFiltersWithoutOwn = { ...columnFilters }
    const columnSearchesWithoutOwn = { ...debouncedColumnSearchQueries }
    delete columnFiltersWithoutOwn[openColumnField]
    delete columnSearchesWithoutOwn[openColumnField]
    const query = buildPlanPositionsQuery(
      buildPlanColumnApiParams(columnFiltersWithoutOwn, columnSearchesWithoutOwn),
      {
        limit: PLAN_COLUMN_VALUES_LIMIT,
        offset: 0,
        search: debouncedSearchQuery,
        panel: panelQueryFilters,
      },
    )
    return {
      column,
      search: query.search,
      status: query.status,
      validation_status: query.validation_status,
      has_route: query.has_route,
      has_errors: query.has_errors,
      has_warnings: query.has_warnings,
      source_sku: query.source_sku,
      source_name: query.source_name,
      dimensions: query.dimensions,
      limit: PLAN_COLUMN_VALUES_LIMIT,
    }
  }, [
    openColumnField,
    columnFilters,
    debouncedColumnSearchQueries,
    debouncedSearchQuery,
    panelQueryFilters,
  ])

  const { data: openColumnValues, isFetching: isColumnValuesLoading } = useColumnValues({
    queryKey: queryKeys.plan.allPositionsColumnValues(columnValuesParams ?? { column: "" }),
    queryFn: () => {
      if (!columnValuesParams) {
        throw new Error("Справочник запрошен без открытой колонки")
      }
      return getAllPlanPositionsColumnValues(columnValuesParams)
    },
    enabled: columnValuesParams !== null,
  })

  const pagination = usePaginatedTableQuery({
    resetPageDeps: [
      debouncedSearchQuery,
      filters,
      columnFilters,
      debouncedColumnSearchQueries,
      sortConfigs,
    ],
  })
  const [templateImportOpen, setTemplateImportOpen] = useState<number | null>(null)

  const { data: duplicateGroupsByPlan } = useQuery({
    queryKey: queryKeys.plan.duplicates(plans?.map((p) => p.id).join(",")),
    queryFn: async () => {
      const planIds = (plans ?? []).map((p) => p.id)
      const entries = await Promise.all(
        planIds.map(async (planId) => [planId, await getPlanDuplicates(planId)] as const),
      )
      return Object.fromEntries(entries) as Record<number, Awaited<ReturnType<typeof getPlanDuplicates>>>
    },
    enabled: (plans?.length ?? 0) > 0,
    staleTime: 30_000,
  })

  const handleSuccess = () => {
    void invalidateAfter(queryClient, "importApplied")
  }

  const handleDelete = useCallback(async (positionId: number, planId?: number) => {
    const targetPlanId = planId || activePlan?.id
    if (!targetPlanId) return
    try {
      await apiClient.delete(`/production-plans/${targetPlanId}/positions/${positionId}`)
      void invalidateAfter(queryClient, "positionRemoved")
      toast({ title: "Позиция удалена", variant: "success" })
    } catch (e) {
      toast({ title: "Ошибка", description: e instanceof Error ? e.message : "Не удалось удалить", variant: "destructive" })
    }
  }, [activePlan, queryClient])

  // Зависим от `bulkSelection.selectOne` (стабильный `useCallback` в контроллере),
  // а не от всего `bulkSelection`: объект пересобирается при изменении выделения,
  // и новый обработчик пересоздал бы все строки таблицы без нужды.
  const toggleSelect = useCallback((id: number) => {
    bulkSelection.selectOne(id)
  }, [bulkSelection.selectOne])

  // Клик по кнопке «Выделить все» берёт видимый набор целиком; снятие —
  // отдельный обработчик панели (`onClearSelection`), поэтому переключателя
  // здесь нет: он прятал бы, что именно делает кнопка.
  const selectAll = () => {
    bulkSelection.selectAllFiltered(filteredPositionIds)
  }

  const resetAllFilters = () => {
    resetAll()
    pagination.resetPage()
    bulkSelection.clear()
    setBulkMode(false)
  }

  const handleAssignRouteSingle = useCallback(async (positionId: number, routeId: number | null) => {
    try {
      const rid = (routeId === null || Number.isNaN(routeId)) ? null : routeId
      await batchAssignRouteGlobal([positionId], rid)
      void invalidateAfter(queryClient, "routeAssigned")
    } catch (e) {
      toast({
        title: "Ошибка",
        description: e instanceof Error ? e.message : "Не удалось назначить маршрут",
        variant: "destructive",
      })
    }
  }, [queryClient])

  const exitBulkMode = useCallback(() => {
    bulkSelection.clear()
    setBulkMode(false)
  }, [bulkSelection])

  useEffect(() => {
    if (!bulkMode) return
    const handler = (e: KeyboardEvent) => {
      // Escape внутри модального окна закрывает окно, а не выходит из
      // массового режима: Radix не останавливает всплытие клавиши.
      if (e.key === "Escape" && !isAnyDialogOpen()) exitBulkMode()
    }
    // Capture-фаза: окно Radix закрывается своим обработчиком на document,
    // и в bubble-фазе DOM уже мог не содержать `data-state="open"`.
    window.addEventListener("keydown", handler, true)
    return () => window.removeEventListener("keydown", handler, true)
  }, [bulkMode, exitBulkMode])

  const canApprovePosition = (pos: PlanPositionOut) =>
    (pos.status === 'draft' || pos.status === 'valid') &&
    pos.validation_status === 'valid' &&
    pos.route_id !== null

  const getApproveIneligibleReason = (pos: PlanPositionOut): string | null => {
    if (pos.status === 'approved' || pos.status === 'released') return "Уже утверждена"
    if (pos.validation_status !== 'valid') return "Валидация не пройдена"
    if (!pos.route_id) return "Нет маршрута"
    return null
  }

  const runBulkApprove = async (run: BulkApproveRun, reason?: string) => {
    const total = run.ids.length + run.skipped.length
    const results: BulkActionResultItem<number>[] = [...run.skipped]
    setBulkProgress({ total, completed: 0, running: true })
    setBulkApproving(true)

    if (run.ids.length > 0) {
      try {
        const response = await bulkApprovePositions(run.planId, run.ids, run.force, reason)
        for (const result of response.results) {
          results.push({
            id: result.id,
            status: result.status,
            reason: result.reason,
            meta: result.meta ?? undefined,
          })
        }
      } catch (e) {
        const errorText = getErrorMessage(e)
        for (const id of run.ids) {
          results.push({ id, status: "failed", reason: errorText })
        }
      }
    }

    setBulkProgress({ total, completed: total, running: false })

    const summary = summarizeBulkResults(results)
    setBulkResults(results)
    setBulkSummary(summary)
    if (summary.failed > 0) setBulkResultsOpen(true)
    setBulkApproving(false)
    setBulkProgress(null)
    void invalidateAfter(queryClient, "positionApproved")
    const failedEntries = results.filter(r => r.status === "failed")
    toast({
      title: summary.failed > 0 ? "Частичный успех" : "Массовое утверждение",
      description: summary.failed > 0
        ? `${summary.success} успешно, ${summary.failed} ошибок. ${failedEntries.slice(0, 3).map(r => `#${r.id}: ${r.reason}`).join("; ")}`
        : `${summary.success} успешно, ${summary.skipped} пропущено`,
      variant: summary.failed > 0 ? "destructive" : "success",
    })
    bulkSelection.clear()
    setBulkMode(false)
  }

  const handleBulkApprove = async () => {
    if (bulkSelection.selectedCount === 0) return
    const targetPlanId = activePlan?.id
    if (targetPlanId == null) return
    const selectedIds = Array.from(bulkSelection.selectedIds)
    const selectedPositionsMap = new Map(positions?.map(p => [p.id, p]) ?? [])

    // Pre-filter: only send positions that pass client-side eligibility.
    // Ineligible positions are reported as "skipped" without hitting the API.
    // Позиция с невалидной валидацией — не «пропущенная», а форсируемая:
    // обход требует причины, поэтому она ждёт подтверждения оператора.
    const eligibleIds: number[] = []
    const overrideIds: number[] = []
    const skipped: BulkActionResultItem<number>[] = []
    for (const id of selectedIds) {
      const pos = selectedPositionsMap.get(id)
      if (!pos) {
        skipped.push({ id, status: "failed", reason: "Позиция не найдена" })
      } else if (canApprovePosition(pos)) {
        eligibleIds.push(id)
      } else if (pos.route_id !== null && pos.validation_status !== 'valid') {
        overrideIds.push(id)
      } else {
        skipped.push({ id, status: "skipped", reason: getApproveIneligibleReason(pos) ?? "Не может быть утверждена" })
      }
    }

    if (overrideIds.length > 0) {
      setBulkOverrideRun({ planId: targetPlanId, ids: [...eligibleIds, ...overrideIds], force: true, skipped })
      setBulkOverrideReason("")
      return
    }

    await runBulkApprove({ planId: targetPlanId, ids: eligibleIds, force: false, skipped })
  }

  const confirmBulkOverride = async () => {
    const run = bulkOverrideRun
    const reason = bulkOverrideReason.trim()
    if (!run || !reason) return
    setBulkOverrideRun(null)
    setBulkOverrideReason("")
    await runBulkApprove(run, reason)
  }

  const requestBulkDelete = () => {
    if (bulkSelection.selectedCount === 0) return
    setBulkDeleteConfirmOpen(true)
  }

  const confirmBulkDelete = async () => {
    setBulkDeleteConfirmOpen(false)
    if (bulkSelection.selectedCount === 0) return
    const selectedIds = Array.from(bulkSelection.selectedIds)
    const selectedPositionsMap = new Map(positions?.map(p => [p.id, p]) ?? [])

    const results: BulkActionResultItem<number>[] = []
    setBulkProgress({ total: selectedIds.length, completed: 0, running: true })
    setBulkDeleting(true)

    // Group selected positions by plan_id and issue a single bulk request per plan.
    const byPlan = new Map<number, number[]>()
    for (const id of selectedIds) {
      const pos = selectedPositionsMap.get(id)
      if (!pos) {
        results.push({ id, status: "failed", reason: "Позиция не найдена" })
        continue
      }
      const list = byPlan.get(pos.production_plan_id) ?? []
      list.push(id)
      byPlan.set(pos.production_plan_id, list)
    }

    for (const [planId, ids] of byPlan.entries()) {
      try {
        const response = await bulkDeletePositions(planId, ids)
        for (const result of response.results) {
          results.push({
            id: result.id,
            status: result.status,
            reason: result.reason,
            meta: result.meta ?? undefined,
          })
        }
      } catch (e) {
        const reason = e instanceof Error ? e.message : "Не удалось удалить"
        for (const id of ids) {
          results.push({ id, status: "failed", reason })
        }
      }
    }

    setBulkProgress({ total: selectedIds.length, completed: selectedIds.length, running: false })

    const summary = summarizeBulkResults(results)
    setBulkResults(results)
    setBulkSummary(summary)
    if (summary.failed > 0) setBulkResultsOpen(true)
    setBulkDeleting(false)
    setBulkProgress(null)
    void invalidateAfter(queryClient, "positionRemoved")
    const failedEntries = results.filter(r => r.status === "failed")
    toast({
      title: summary.failed > 0 ? "Частичный успех" : "Массовое удаление",
      description: summary.failed > 0
        ? `${summary.success} успешно, ${summary.failed} ошибок. ${failedEntries.slice(0, 3).map(r => `#${r.id}: ${r.reason}`).join("; ")}`
        : `${summary.success} успешно`,
      variant: summary.failed > 0 ? "destructive" : "success",
    })
    bulkSelection.clear()
    setBulkMode(false)
  }

  // Вся выбранная сортировка уезжает одной строкой `sort` по приоритетам;
  // неподдерживаемые сервером колонки (route, warnings) в неё не попадают,
  // а если поддерживаемых нет — действует дефолт сервера.
  const planSort = useMemo(() => buildPlanSortParam(sortConfigs), [sortConfigs])
  const positionsQueryParams = useMemo(
    () =>
      buildPlanPositionsQuery(columnApiParams, {
        limit: pagination.limit,
        offset: pagination.offset,
        search: debouncedSearchQuery,
        sort: planSort,
        panel: panelQueryFilters,
      }),
    [pagination.limit, pagination.offset, planSort, panelQueryFilters, columnApiParams, debouncedSearchQuery],
  )

  // `placeholderData: keepPreviousData` держит дерево на смене параметров
  // запроса: без него `isLoading` гасит таблицу целиком вместе с открытым
  // поповером фильтра, и набранный текст теряется на ровном месте (ADR-0044).
  // Без `enabled`: эндпоинт принимает фильтры страницы, а не id плана, поэтому
  // раньше `!!activePlan` ставил позиции второй ступенькой за списком планов —
  // они ждали план и приезжали последними. Пустой ответ без планов экран уже
  // читает как «нет активного плана», отдельной задержки здесь не нужно.
  const { data: positionsData, isPending: posPending } = useQuery({
    queryKey: queryKeys.plan.allPositions(positionsQueryParams),
    queryFn: () => allPlanPositions(positionsQueryParams),
    placeholderData: keepPreviousData,
  })

  const positions = useMemo(() => positionsData?.positions ?? [], [positionsData])
  const positionsTotal = positionsData?.total ?? 0
  const positionsTotalPages = pagination.getTotalPages(positionsTotal)

  const duplicateConflictsByPosition = useMemo(() => {
    const map = new Map<number, DuplicateConflict>()
    if (!duplicateGroupsByPlan) return map
    for (const groups of Object.values(duplicateGroupsByPlan)) {
      for (const group of groups) {
        const ids = group.positions.map((position) => position.id)
        for (const id of ids) {
          map.set(id, {
            fingerprint: group.source_fingerprint,
            conflictIds: ids.filter((otherId) => otherId !== id),
          })
        }
      }
    }
    return map
  }, [duplicateGroupsByPlan])

  // Здесь, а не выше в обработчиках: тост об ошибке утверждения сводит
  // конфликт дубликатов по `duplicateConflictsByPosition`, а зависимость по
  // имени осталась бы в TDZ до объявления карты. `useCallback` нужен строке
  // таблицы — пропом по той же причине, что и у `openDetail`.
  const handleApprove = useCallback(
    async (positionId: number, planId?: number, force = false, reason?: string) => {
      const targetPlanId = planId || activePlan?.id
      if (!targetPlanId) return
      try {
        await approveProductionPlanPosition(targetPlanId, positionId, { force, reason })
        void invalidateAfter(queryClient, "positionApproved")
        toast({ title: "Позиция утверждена", variant: "success" })
      } catch (e) {
        const msg = getErrorMessage(e)
        const duplicateConflict = duplicateConflictsByPosition.get(positionId)
        const duplicateLinksPrefix =
          duplicateConflict && duplicateConflict.conflictIds.length > 0
            ? `Конфликтующие позиции: ${duplicateConflict.conflictIds.map((id) => `#${id}`).join(", ")}. `
            : ""
        toast({
          title: "Ошибка валидации",
          description: `${duplicateLinksPrefix}${msg}`,
          variant: "destructive",
        })
      }
    },
    [activePlan, duplicateConflictsByPosition, queryClient],
  )

  // Список клиентских колонок и решение «уходит ли маршрут на клиент» — из
  // описания колонок: пока они перечислялись здесь, переименование колонки
  // ломало бы фильтрацию молча.
  const needsClientRouteFilter = isRouteFilterClientSide(columnFilters, columnSearchQueries);
  const clientFilterFields = useMemo(
    () =>
      needsClientRouteFilter
        ? [...PLAN_CLIENT_FILTER_FIELDS, "route" as const]
        : PLAN_CLIENT_FILTER_FIELDS,
    [needsClientRouteFilter],
  );

  const clientOnlyColumnFilters = useMemo(() => {
    const result: Partial<Record<PlanSortField, Set<string>>> = {}
    for (const field of clientFilterFields) {
      if (columnFilters[field]?.size) result[field] = columnFilters[field]
    }
    return result
  }, [columnFilters, clientFilterFields])

  const clientOnlyColumnSearch = useMemo(() => {
    const result: Partial<Record<PlanSortField, string>> = {}
    for (const field of clientFilterFields) {
      if (columnSearchQueries[field]?.trim()) result[field] = columnSearchQueries[field]
    }
    return result
  }, [columnSearchQueries, clientFilterFields])

  const clientOnlyFilterPredicate = useMemo(() => {
    const predicates: Array<(row: PlanPositionOut) => boolean> = []

    if (filters.has_duplicates === "yes") {
      predicates.push((row) => duplicateConflictsByPosition.has(row.id))
    } else if (filters.has_duplicates === "no") {
      predicates.push((row) => !duplicateConflictsByPosition.has(row.id))
    }

    const columnPredicate = buildColumnFilterPredicate(
      clientOnlyColumnFilters,
      clientOnlyColumnSearch,
      planColumns,
    )
    if (columnPredicate) predicates.push(columnPredicate)

    if (predicates.length === 0) return null
    return (row: PlanPositionOut) => predicates.every((predicate) => predicate(row))
  }, [
    filters.has_duplicates,
    clientOnlyColumnFilters,
    clientOnlyColumnSearch,
    duplicateConflictsByPosition,
  ])

  const processedRows = useMemo(() => {
    if (!clientOnlyFilterPredicate) return positions
    return positions.filter(clientOnlyFilterPredicate)
  }, [positions, clientOnlyFilterPredicate])
  // Связи строим по видимым строкам: сортировка и фильтр меняют состав списка,
  // и нумерация «2/2» должна считать именно то, что оператор видит.
  const rowLinks = useMemo(() => planRowLinks(processedRows), [processedRows])
  const filteredPositionIds = useMemo(() => processedRows.map((p) => p.id), [processedRows])
  const activeFilterSummary = useMemo(
    () =>
      buildActiveFilterSummary(searchQuery, sortConfigs.length, {
        panelFilters: filters,
        columnFilters,
        columnSearchQueries,
        // Подписи берутся из описания колонок, а не перечисляются здесь:
        // переименование колонки иначе нужно делать в двух местах.
        columnLabels: {
          ...planColumnLabels,
          // Статус и валидация живут не в шапке таблицы, а в панели
          // фильтров, но в счётчике активных фильтров они тоже участвуют.
          status: "Статус",
          validation: "Валидация",
        },
      }),
    [filters, searchQuery, sortConfigs.length, columnFilters, columnSearchQueries],
  )

  // Список значений попапера (#539): серверные колонки берут домен по всей
  // выборке, клиентские (`clientOnly`) — по загруженной странице тем же
  // `cellValue`, что и клиентский предикат, иначе список и фильтр разойдутся.
  const localUniqueValuesByField = useMemo(
    () =>
      buildColumnFilterValues(
        positions,
        planColumns.filter((column) => column.clientOnly),
      ),
    [positions],
  )
  const uniqueValuesByField = useMemo<Partial<Record<PlanSortField, string[]>>>(
    () =>
      openColumnField && openColumnValues
        ? { ...localUniqueValuesByField, [openColumnField]: openColumnValues.values }
        : localUniqueValuesByField,
    [localUniqueValuesByField, openColumnField, openColumnValues],
  )
  const columnValuesTotalByField = useMemo<Partial<Record<PlanSortField, number>>>(
    () =>
      openColumnField && openColumnValues
        ? { [openColumnField]: openColumnValues.total }
        : {},
    [openColumnField, openColumnValues],
  )
  const columnValuesLoadingByField = useMemo<
    Partial<Record<PlanSortField, boolean>>
  >(
    () =>
      openColumnField && isColumnValuesLoading
        ? { [openColumnField]: true }
        : {},
    [openColumnField, isColumnValuesLoading],
  )
  const handleColumnOpenChange = useCallback(
    (field: PlanSortField, open: boolean) => {
      setOpenColumnField((current) =>
        open ? field : current === field ? null : current,
      )
    },
    [],
  )
  const filterFields = useMemo<FiltersPanelField[]>(
    () => [
      {
        kind: "search",
        key: "search",
        value: searchQuery,
        onChange: setSearchQuery,
        placeholder: "Поиск",
        layoutSpan: "min-w-[250px]",
      },
      {
        kind: "bulk",
        key: "bulk-mode",
        enabled: bulkMode,
        onChange: (enabled: boolean) => {
          if (enabled) {
            setBulkMode(true);
          } else {
            exitBulkMode();
          }
        },
      },
      {
        kind: "select",
        key: "validation_status",
        placeholder: "Валидация",
        value: filters.validation_status,
        options: validationFilterOptions,
        onChange: (value: string) =>
          setFilters((prev) => ({
            ...prev,
            validation_status: value as PlanFiltersState["validation_status"],
          })),
      },
    ],
    [searchQuery, bulkMode, exitBulkMode, filters.validation_status],
  )

  // Переход к позиции по дублю (#270). Цель может быть не на текущей странице и
  // не под текущим фильтром: сначала ищем в текущем списке, иначе догружаем её
  // списочным эндпоинтом по точному id. Пустой ответ догрузки — тост, а не
  // тишина. Скролл — после отрисовки строки (эффект по `positions`), а не по
  // `setTimeout(0)`: строка цели могла ещё не приехать.
  const jumpToPosition = useCallback((positionId: number) => {
    setFilters(prev => ({ ...prev, status: "all" }))
    const targetPosition = positions.find((p) => p.id === positionId)
    if (targetPosition) {
      openDetail(targetPosition)
      setPendingScrollId(positionId)
      return
    }
    setPendingScrollId(null)
    void (async () => {
      try {
        const loaded = await queryClient.fetchQuery({
          queryKey: queryKeys.plan.allPositions({ plan_position_id: positionId }),
          queryFn: () => allPlanPositions({ plan_position_id: positionId }),
        })
        const fetched = loaded.positions[0]
        if (!fetched) {
          toast({
            title: "Позиция не найдена",
            description: `Позиция #${positionId} не найдена в плане`,
            variant: "destructive",
          })
          return
        }
        openDetail(fetched)
        setPendingScrollId(positionId)
      } catch (e) {
        toast({
          title: "Не удалось загрузить позицию",
          description: getErrorMessage(e),
          variant: "destructive",
        })
      }
    })()
  }, [openDetail, positions, queryClient])

  // Переход по бейджу пары: обе строки уже в списке (связи строятся по
  // видимым строкам), поэтому фильтры и сортировку не трогаем и карточку не
  // открываем — оператор читает пару рядом, а не в деталях.
  const jumpToRow = useCallback((positionId: number) => {
    const row = document.getElementById(`plan-position-${positionId}`)
    if (!row) return
    row.scrollIntoView({ behavior: "smooth", block: "center" })
    row.focus({ preventScroll: true })
    row.classList.add("ring-2", "ring-ring")
    if (pairRingTimerRef.current !== null) window.clearTimeout(pairRingTimerRef.current)
    pairRingTimerRef.current = window.setTimeout(
      () => row.classList.remove("ring-2", "ring-ring"),
      1800,
    )
  }, [])

  // Прокрутка к строке цели после её отрисовки: ждём появления
  // `plan-position-<id>` в DOM, а не одного тика. Если строка не на текущей
  // странице, прокрутки не будет — карточка уже открыта, тишины нет.
  useEffect(() => {
    if (pendingScrollId === null) return
    const row = document.getElementById(`plan-position-${pendingScrollId}`)
    if (!row) return
    setPendingScrollId(null)
    row.scrollIntoView({ behavior: "smooth", block: "center" })
    row.classList.add("ring-2", "ring-red-300")
    if (ringTimerRef.current !== null) window.clearTimeout(ringTimerRef.current)
    ringTimerRef.current = window.setTimeout(
      () => row.classList.remove("ring-2", "ring-red-300"),
      1800,
    )
  }, [positions, pendingScrollId])

  useEffect(
        () => {
          if (ringTimerRef.current !== null) window.clearTimeout(ringTimerRef.current)
          if (pairRingTimerRef.current !== null) window.clearTimeout(pairRingTimerRef.current)
        },
    [],
  )

  const detailData = useMemo(() => {
    if (!detailPosition) return null
    const data = adaptPlanPositionOut(detailPosition)
    const duplicateConflict = duplicateConflictsByPosition.get(detailPosition.id)
    if (duplicateConflict && duplicateConflict.conflictIds.length > 0) {
      data.duplicateConflictIds = duplicateConflict.conflictIds
    }
    return data
  }, [detailPosition, duplicateConflictsByPosition])

  // Пустой экран — это «в плане нет позиций», а не «отбор ничего не нашёл»:
  // `positionsTotal` приходит по текущему запросу, поэтому при активных
  // фильтрах ноль строк — результат фильтра, и подменять его надписью «План
  // пуст» значило бы соврать о плане. Пока данные не пришли, пустой экран не
  // показываем — не мигаем им на входе. План без позиций остаётся в БД
  // пустой оболочкой (force-удаление батча): показывать в нём нечего, но и
  // молчать нельзя — отсюда подсказка про историю импортов.
  const planIsEmpty = !posPending && positionsTotal === 0 && !hasTableFiltersActive
  const showPlanIntro = !activePlan || planIsEmpty

  return (
    <>
      <header className="page-header">
        <div>
          <h1 className="page-title">План</h1>
          <p className="page-subtitle">Импорт производственного плана из Excel и запуск в производство.</p>
        </div>
        <div className="flex gap-2 flex-wrap">
          {activeTemplates.map(t => (
            <Button key={t.id} variant="secondary" onClick={() => setTemplateImportOpen(t.id)}>
              <FileSpreadsheet className="h-4 w-4 mr-2" />
              {t.button_label || t.name}
            </Button>
          ))}
          <Button onClick={() => setImportOpen(true)}>
            <Plus className="h-4 w-4 mr-2" />
            Добавить файл
          </Button>
          {/* История импортов — отдельная страница (ADR-0054): прошлые батчи
              не верхняя панель рабочего экрана. Кнопки импорта остаются
              здесь: загрузка файла — действие этого экрана. */}
          <Button variant="outline" onClick={() => navigate("/planning/import-history")}>
            <History className="h-4 w-4 mr-2" />
            История импортов
          </Button>
        </div>
      </header>

      {showPlanIntro && (
        <div className="rounded-lg border border-dashed p-12 text-center">
          <Upload className="h-12 w-12 mx-auto text-muted-foreground mb-3" />
          <h3 className="text-lg font-medium mb-1">
            {activePlan ? "План пуст" : "Нет активного плана"}
          </h3>
          <p className="text-sm text-muted-foreground mb-4">
            {activePlan
              ? "В плане нет позиций. Что и когда в него импортировалось — в истории импортов."
              : "Загрузите Excel-файл чтобы создать производственный план"}
          </p>
          <Button onClick={() => setImportOpen(true)}>
            <Upload className="h-4 w-4 mr-2" />
            Загрузить файл
          </Button>
        </div>
      )}

      {activePlan && !planIsEmpty && (
        <div>
          {bulkMode && (
            <div className="mb-3 shrink-0">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <ListChecks className="h-5 w-5 text-primary" />
                  <span className="text-lg font-semibold">Групповые операции</span>
                  <span className="text-sm text-muted-foreground">Выбрано: {bulkSelection.selectedCount}</span>
                </div>
                <Button variant="outline" size="sm" onClick={exitBulkMode}>
                  Выйти
                </Button>
              </div>
              <p className="text-sm text-muted-foreground mt-1">
                Выбирайте позиции кликом по строке, используйте фильтры для отбора. Примените действие — «Утвердить» или «Удалить». <kbd className="px-1 py-0.5 text-xs rounded-sm bg-muted font-mono">Esc</kbd> — выход.
              </p>
            </div>
          )}

          {/* Aggregated positions */}
          <section className="flex flex-col min-h-0">
            <div className="flex items-center gap-2 mb-2">
              <h3 className="text-base font-semibold">Сводная таблица позиций</h3>
              <span className="inline-flex items-center justify-center h-5 min-w-[20px] px-1.5 rounded-full bg-muted text-[11px] font-medium text-muted-foreground">
                {positionsTotal} строк
              </span>
            </div>

            <FiltersPanel
              className="mb-3"
              compact
              fields={filterFields}
              activeSummary={activeFilterSummary}
              actions={
                <>
                  {bulkMode && bulkSelection.selectedCount > 0 && (
                    <>
                      <span className="text-sm font-medium whitespace-nowrap">Выбрано: {bulkSelection.selectedCount}</span>
                      <Button
                        size="sm"
                        variant="success"
                        onClick={handleBulkApprove}
                        disabled={bulkApproving || bulkDeleting}
                      >
                        {bulkApproving ? "Выполнение..." : "Утвердить"}
                      </Button>
                      <Button
                        size="sm"
                        variant="destructive"
                        onClick={requestBulkDelete}
                        disabled={bulkApproving || bulkDeleting}
                      >
                        {bulkDeleting ? "Удаление..." : "Удалить"}
                      </Button>
                      {bulkProgress?.running && (
                        <span className="text-xs text-muted-foreground">
                          {bulkProgress.completed}/{bulkProgress.total}
                        </span>
                      )}
                      {bulkSummary && bulkSummary.total > 0 && !bulkProgress?.running && (
                        <Badge variant={bulkSummary.failed > 0 ? "destructive" : "secondary"}>
                          {bulkSummary.success} ok / {bulkSummary.skipped} пропущено / {bulkSummary.failed} ошибок
                        </Badge>
                      )}
                    </>
                  )}
                </>
              }
              onSelectAll={() => {
                setBulkMode(true);
                selectAll();
              }}
              totalRowCount={filteredPositionIds.length}
              allSelected={bulkSelection.isAllSelected(filteredPositionIds)}
              onClearSelection={bulkSelection.clear}
            />


            <div className="flex-1 flex flex-col min-h-0">
            {posPending && processedRows.length === 0 && <p className="text-sm text-muted-foreground">Загрузка...</p>}
            {(positionsTotal > 0 || processedRows.length > 0 || posPending) && (
              <>
              <div
                className={`flex-1 ${DATA_TABLE_STYLES.container}`}
                style={planTableScrollStyle}
              >
                <table
                  className="w-full table-fixed border-separate border-spacing-0"
                  style={{ minWidth: PLAN_TABLE_MIN_WIDTH }}
                >
                  {/* Ширины колонок — из описания: шапка и строки делят один
                      `<colgroup>`, поэтому границы у них общие по построению. */}
                  <colgroup>
                    {planColumns.map((column) => (
                      <col key={column.id} style={{ width: column.width }} />
                    ))}
                    <col style={{ width: PLAN_ACTIONS_COLUMN_WIDTH }} />
                    <col style={{ width: "2.5rem" }} />
                  </colgroup>
                  <thead>
                    <tr>
                      {planColumns.map((column) => (
                        <th
                          key={column.id}
                          className={headerCellClass}
                          aria-sort={column.sortField ? getAriaSort(sortConfigs, column.sortField) : undefined}
                        >
                          <DataTableColumnHeader
                            column={column}
                            bindColumn={bindColumn}
                            values={uniqueValuesByField[column.filterField] ?? []}
                            valuesTotal={
                              column.filterField
                                ? columnValuesTotalByField[column.filterField]
                                : undefined
                            }
                            valuesLoading={
                              column.filterField
                                ? columnValuesLoadingByField[column.filterField]
                                : undefined
                            }
                            onOpenChange={handleColumnOpenChange}
                            currentSorts={sortConfigs}
                            onSortChange={handleSortChange}
                          />
                        </th>
                      ))}
                      <th className={`${headerCellClass} text-xs font-medium text-muted-foreground`}>
                        Действия
                      </th>
                      <TableCornerResetHeader
                        hasActiveFilters={hasTableFiltersActive}
                        onReset={resetAllFilters}
                        dataTableHeader
                      />
                    </tr>
                  </thead>
                  <tbody>
                    {processedRows.map((p) => (
                      <PositionRow
                        key={p.id}
                        pos={p}
                        onApprove={handleApprove}
                        onDelete={handleDelete}
                        selected={bulkSelection.isSelected(p.id)}
                        routes={activeRoutes}
                        onAssignRoute={handleAssignRouteSingle}
                        onOpenDetail={openDetail}
                        duplicateConflict={duplicateConflictsByPosition.get(p.id)}
                        onJumpToPosition={jumpToPosition}
                        onJumpToRow={jumpToRow}
                        onSelect={bulkMode ? toggleSelect : undefined}
                        onSkuClick={setWipStatsSku}
                        rowLink={rowLinks.get(p.id)}
                      />
                    ))}
                  </tbody>
                </table>
                {processedRows.length === 0 && !posPending && (
                  <p className="text-sm text-muted-foreground p-4 text-center">Нет позиций, соответствующих фильтру</p>
                )}
                <TablePaginationFooter
                  page={pagination.page}
                  totalPages={positionsTotalPages}
                  total={positionsTotal}
                  shownCount={processedRows.length}
                  limit={pagination.limit}
                  onPageChange={pagination.setPage}
                  onLimitChange={pagination.setLimit}
                  rangeLabel={pagination.getRangeLabel(processedRows.length, positionsTotal, { onPage: true })}
                />
              </div>
              </>
            )}
            </div>
          </section>
        </div>
      )}

      <ImportWizard open={importOpen} onClose={() => setImportOpen(false)} onSuccess={handleSuccess} productionPlanId={activePlan?.id} />

      {activeTemplates.map(t => (
        <ImportWizard
          key={t.id}
          open={templateImportOpen === t.id}
          onClose={() => setTemplateImportOpen(null)}
          onSuccess={handleSuccess}
          productionPlanId={activePlan?.id}
          templateId={t.id}
        />
      ))}

      {/* onSaved не передаём: инвалидацию после правки количества делает сам
          RowDetailsContent — второй сброс того же действия был бы дублем. */}
      <RowDetailsSidePanel
        open={detailOpen}
        onOpenChange={setDetailOpen}
        data={detailData}
      />

      {bulkSummary && bulkSummary.failed > 0 && (
      <BulkResultsDialog
        open={bulkResultsOpen}
        onOpenChange={setBulkResultsOpen}
        title="Результат массового действия"
        summary={bulkSummary}
        results={bulkResults}
      />
      )}

      <AlertDialog open={bulkOverrideRun !== null} onOpenChange={(open) => { if (!open) setBulkOverrideRun(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Утвердить с перекрытием валидации</AlertDialogTitle>
            <AlertDialogDescription>
              В выбранных {bulkOverrideRun?.ids.length ?? 0} позициях есть непройденная валидация.
              Они уйдут в работу с перекрытой валидацией: ошибки останутся на позициях, а причина
              попадёт в журнал действий.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <label htmlFor="bulk-override-reason" className="text-sm font-medium block mb-1">
            Причина перекрытия валидации
          </label>
          <textarea
            id="bulk-override-reason"
            value={bulkOverrideReason}
            onChange={(e) => setBulkOverrideReason(e.target.value)}
            rows={3}
            placeholder="Например: запрещённый этап исключён по заявке технолога №123"
            className="w-full rounded-md border bg-background px-2 py-1 text-sm"
          />
          <AlertDialogFooter>
            <AlertDialogCancel disabled={bulkApproving}>Отмена</AlertDialogCancel>
            <AlertDialogAction
              onClick={(e) => {
                e.preventDefault()
                void confirmBulkOverride()
              }}
              disabled={bulkApproving || bulkOverrideReason.trim().length === 0}
            >
              {bulkApproving ? "Утверждение..." : "Утвердить с причиной"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={bulkDeleteConfirmOpen} onOpenChange={setBulkDeleteConfirmOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle className="text-destructive">Подтвердить удаление</AlertDialogTitle>
            <AlertDialogDescription>
              Будет удалено <strong>{bulkSelection.selectedCount}</strong> позиций. Это действие нельзя отменить.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Отмена</AlertDialogCancel>
            <AlertDialogAction
              onClick={(e) => {
                e.preventDefault()
                confirmBulkDelete()
              }}
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={bulkDeleting}
            >
              {bulkDeleting ? "Удаление..." : "Удалить"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <ProductWipStatsDialog
        sku={wipStatsSku}
        open={wipStatsSku !== null}
        onOpenChange={(open) => {
          if (!open) setWipStatsSku(null)
        }}
      />
    </>
  )
}


