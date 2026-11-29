import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Check, ExternalLink } from "lucide-react"
import { useNavigate } from "react-router-dom"
import { uploadExcel, applyChangeSet, discardImport } from "./api"
import { getExcelSheetNames, previewExcelSheet, buildImportApplyStats, type SheetPreviewResponse } from "shared/api/imports"
import { Button, Input, AlertDialog, AlertDialogContent, AlertDialogHeader, AlertDialogTitle, AlertDialogDescription, AlertDialogFooter, AlertDialogAction, AlertDialogCancel, FiltersPanel, Select, SelectContent, SelectItem, SelectTrigger, SelectValue, type FiltersPanelField } from "shared/ui"
import { useImportRowExpansion, ImportRawRows, ImportUpload, ImportPreview, getImportDialogContentClass } from "@/shared/ui/import-utils"
import { PlanImportPreviewTable, PLAN_IMPORT_ERROR_LABELS } from "./components/PlanImportPreviewTable"
import { ApplyImportConfirmDialog } from "./components/ApplyImportConfirmDialog"
import { buildActiveFilterSummary } from "shared/ui/buildActiveFilterSummary"
import { isDuplicateRow, type DuplicateRowSignal } from "./lib/duplicateRows"
import { getImportTemplateConfig } from "./lib/importTemplateConfig"
import { useDebouncedValue } from "@/shared/lib/useDebouncedValue"
import { buildImportRowStats } from "./lib/importRowStats"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { listAllImportTemplates, type ImportTemplate } from "@/shared/api/importTemplates"
import { getErrorMessage } from "@/shared/api/client"
import { queryKeys } from "@/shared/api/queryKeys"
import { invalidateAfter } from "@/shared/api/cacheInvalidation"
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "shared/ui"

import {
  nextImportPreviewSortConfig,
  sortImportPreviewRows,
  type ImportPreviewSortConfig,
  type ImportPreviewSortKey,
} from "./lib/importPreviewSort"


type SheetPreviewCache = Record<string, SheetPreviewResponse>

function buildPreviewCacheKey(sheetIdx: number, templateId: number | null, rowSelection: string, normalizeHanger: boolean): string {
  const selection = rowSelection.trim();
  const templatePart = templateId == null ? "none" : String(templateId);
  return `${sheetIdx}:${templatePart}:${selection}:${normalizeHanger ? "h" : "n"}`;
}

/**
 * Часть ключа, описывающая объект превью — лист, шаблон и режим подвеса, — без
 * выбора строк. Выбор строк это фильтр того же объекта: пока грузится превью
 * нового выбора, на экране остаётся превью прежнего (ADR-0060 п.1).
 */
function previewObjectKeyOf(cacheKey: string): string {
  const [sheetIdx, templatePart, , hangerFlag] = cacheKey.split(":");
  return `${sheetIdx}:${templatePart}:${hangerFlag}`;
}

/** Сколько превью одного объекта держим: кэш подрезается, а не обнуляется. */
const PREVIEW_CACHE_PER_OBJECT = 5;

function prunePreviewCache(cache: SheetPreviewCache, objectKey: string, keep: number): SheetPreviewCache {
  const keys = Object.keys(cache).filter((key) => previewObjectKeyOf(key) === objectKey);
  if (keys.length <= keep) return cache;
  const next = { ...cache };
  for (const key of keys.slice(0, keys.length - keep)) delete next[key];
  return next;
}

export function ImportWizard(props: {
  open: boolean
  onClose: () => void
  onSuccess: (planId: string, changeSetId: string) => void
  productionPlanId?: number
  templateId?: number
}) {
  const queryClient = useQueryClient()
  const [step, setStep] = useState<"upload" | "preview" | "result">("upload")
  const [file, setFile] = useState<File | null>(null)
  const [sheets, setSheets] = useState<string[]>([])
  const [selectedSheet, setSelectedSheet] = useState(0)
  const [sheetPreviews, setSheetPreviews] = useState<SheetPreviewCache>({})
  const [previewLoading, setPreviewLoading] = useState<Record<string, boolean>>({})
  const [sortConfig, setSortConfig] = useState<ImportPreviewSortConfig | null>(null)
  const [filterErrors, setFilterErrors] = useState(false)
  const [filterWarnings, setFilterWarnings] = useState(false)
  const [filterDuplicates, setFilterDuplicates] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<Record<string, unknown> | null>(null)
  const [searchQuery, setSearchQuery] = useState("")
  // Фильтр поиска по превью идёт по паузе, как и выбор строк: иначе каждый
  // символ пересобирает фильтр и сортировку по всей выборке строк. Поле
  // показывает введённое сразу — задержка только у запроса фильтра.
  const debouncedSearchQuery = useDebouncedValue(searchQuery)
  const [rowSelection, setRowSelection] = useState("")
  const debouncedRowSelection = useDebouncedValue(rowSelection)
  const [pendingChangeSet, setPendingChangeSet] = useState<{
    planId: string
    changeSetId: string
    batchId: number | null
  } | null>(null)
  const [uploadSummary, setUploadSummary] = useState<Record<string, unknown> | null>(null)
  const [showApplyConfirm, setShowApplyConfirm] = useState(false)
  const [showCloseConfirm, setShowCloseConfirm] = useState(false)
  const expansion = useImportRowExpansion()
  const [activeTemplateId, setActiveTemplateId] = useState<number | null>(props.templateId ?? null)
  // Ручной выбор оператора поверх дефолта шаблона. Сбрасывается при смене
  // шаблона: новый шаблон диктует свой `default_normalize_hanger`.
  const [normalizeHangerOverride, setNormalizeHangerOverride] = useState<boolean | null>(null)
  const [loadingStartTime, setLoadingStartTime] = useState<number | null>(null)
  const [loadingElapsed, setLoadingElapsed] = useState(0)

  const fileInputRef = useRef<HTMLInputElement>(null)
  const navigate = useNavigate()
  const { data: templates } = useQuery<ImportTemplate[]>({
    queryKey: queryKeys.importTemplates.modal(),
    queryFn: listAllImportTemplates,
    enabled: props.open,
  })

  useEffect(() => {
    if (!props.open) return
    setActiveTemplateId(props.templateId ?? null)
    setNormalizeHangerOverride(null)
  }, [props.open, props.templateId])

  const activeTemplates = useMemo(
    () => (templates ?? []).filter((template) => template.is_active).sort((a, b) => a.sort_order - b.sort_order || a.id - b.id),
    [templates],
  )
  const selectedTemplate = useMemo(
    () => activeTemplates.find((template) => template.id === activeTemplateId) ?? null,
    [activeTemplates, activeTemplateId],
  )
  const selectedTemplateConfig = useMemo(
    () => getImportTemplateConfig(selectedTemplate),
    [selectedTemplate],
  )
  const { defaultNormalizeHanger, showHangerToggle } = selectedTemplateConfig
  // Скрытый тумблер (шаблон ламинации) — значение всегда из конфига шаблона:
  // превью и применение уходят с `false`, менять его в UI нечем.
  const normalizeHangerQuantity =
    showHangerToggle && normalizeHangerOverride !== null
      ? normalizeHangerOverride
      : defaultNormalizeHanger
  const templateLocked = props.templateId != null

  function selectTemplate(value: string) {
    setActiveTemplateId(value === "none" ? null : Number(value))
    setNormalizeHangerOverride(null)
  }

  useEffect(() => {
    if (step !== "preview" || !file) return
    // Кэш не обнуляем: превью прежнего выбора строк нужно на экране, пока
    // грузится новое. Держим по нескольку последних на объект (лист+шаблон+подвес).
    setSheetPreviews((prev) =>
      prunePreviewCache(
        prev,
        previewObjectKeyOf(buildPreviewCacheKey(selectedSheet, activeTemplateId, "", normalizeHangerQuantity)),
        PREVIEW_CACHE_PER_OBJECT,
      ),
    )
    setPendingChangeSet(null)
    // Выбор строк уходит на сервер по паузе: иначе каждый символ в поле «Строки»
    // — отдельный запрос превью.
    loadSheetPreview(file, selectedSheet, debouncedRowSelection)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTemplateId, debouncedRowSelection])

  // Preview for the currently selected sheet
  const currentPreviewKey = useMemo(
    () => buildPreviewCacheKey(selectedSheet, activeTemplateId, rowSelection, normalizeHangerQuantity),
    [selectedSheet, activeTemplateId, rowSelection, normalizeHangerQuantity],
  )
  const currentPreview = sheetPreviews[currentPreviewKey] ?? null
  const previewObjectKey = previewObjectKeyOf(currentPreviewKey)
  // Пока грузится превью нового выбора строк, экран держит прежнюю таблицу того
  // же листа и шаблона: иначе гейт рендера закрывается, поле «Строки» вместе с
  // ним размонтируется, и фокус теряется на каждом символе (ADR-0060 п.1).
  const [lastPreview, setLastPreview] = useState<{ objectKey: string; data: SheetPreviewResponse } | null>(null)
  useEffect(() => {
    if (currentPreview) setLastPreview({ objectKey: previewObjectKey, data: currentPreview })
  }, [currentPreview, previewObjectKey])
  const shownPreview = currentPreview ?? (lastPreview?.objectKey === previewObjectKey ? lastPreview.data : null)
  const previewIsStale = shownPreview !== null && shownPreview !== currentPreview

  // Timer for loading progress
  useEffect(() => {
    if (previewLoading[currentPreviewKey] && !loadingStartTime) {
      setLoadingStartTime(Date.now())
    } else if (!previewLoading[currentPreviewKey] && loadingStartTime) {
      setLoadingStartTime(null)
      setLoadingElapsed(0)
    }
  }, [previewLoading, currentPreviewKey, loadingStartTime])

  useEffect(() => {
    if (!loadingStartTime) return
    const interval = setInterval(() => {
      setLoadingElapsed(Math.floor((Date.now() - loadingStartTime) / 1000))
    }, 1000)
    return () => clearInterval(interval)
  }, [loadingStartTime])

  const allRows = useMemo(() => {
    const base = (shownPreview?.items as Record<string, unknown>[]) ?? []
    // Compute predicted DB IDs: for rows without persisted plan_position_id,
    // assign sequential IDs starting from max visible DB id.
    let maxId = 0
    for (const r of base) {
      const pid = r.plan_position_id as number | undefined
      if (pid != null && pid > maxId) maxId = pid
      const dupId = (r.after_data as Record<string, unknown> | undefined)?.duplicate_existing_id
      if (typeof dupId === "number" && dupId > maxId) maxId = dupId
    }
    let nextId = maxId + 1
    return base.map((r) => {
      const pid = r.plan_position_id as number | undefined
      if (pid == null) {
        return { ...r, _predicted_id: nextId++ }
      }
      return r
    })
  }, [shownPreview])

  const filteredRows = useMemo(() => {
    let rows = allRows
    // Client-side row number filter
    if (rowSelection.trim() && rows.length > 0) {
      try {
        const allowed = new Set<number>()
        for (const token of rowSelection.split(",")) {
          const part = token.trim()
          if (!part) continue
          if (part.includes("-")) {
            const bounds = part.split("-").map((s) => s.trim())
            const s = Number(bounds[0])
            const e = Number(bounds[1])
            if (Number.isFinite(s) && Number.isFinite(e) && s > 0 && e > 0) {
              for (let i = Math.min(s, e); i <= Math.max(s, e); i++) allowed.add(i)
            }
          } else if (/^\d+$/.test(part)) {
            const n = Number(part)
            if (Number.isFinite(n) && n > 0) allowed.add(n)
          }
        }
        if (allowed.size > 0) {
          rows = rows.filter((r) => {
            const rowNum = r.source_row_number ?? (r.after_data as any)?.source_row_numbers?.[0]
            return rowNum != null && allowed.has(Number(rowNum))
          })
        }
      } catch {
        // ignore invalid rowSelection
      }
    }
    // Категорийные тоглы: включён хотя бы один — показываем объединение выбранных категорий.
    if (filterErrors || filterWarnings || filterDuplicates) {
      rows = rows.filter(
        (r) =>
          (filterErrors && r.status === "invalid") ||
          (filterWarnings && r.status === "warning") ||
          (filterDuplicates && isDuplicateRow(r as DuplicateRowSignal)),
      )
    }
    if (debouncedSearchQuery.trim()) {
      const q = debouncedSearchQuery.trim().toLowerCase()
      rows = rows.filter((r) => {
        const rowNum = String(r.source_row_number ?? (r.after_data as any)?.source_row_numbers?.[0] ?? "")
        const planPosId = String(r.plan_position_id ?? "")
        const after = (r.after_data as Record<string, unknown>) || {}
        const sku = String(after.source_sku ?? r.source_sku ?? "")
        const name = String(after.source_name ?? r.source_name ?? "")
        return rowNum.includes(q) || planPosId.includes(q) || sku.toLowerCase().includes(q) || name.toLowerCase().includes(q)
      })
    }
    return sortImportPreviewRows(rows, sortConfig)
  }, [allRows, filterErrors, filterWarnings, filterDuplicates, sortConfig, rowSelection, debouncedSearchQuery])

  const summary = useMemo(() => {
    const total = allRows.length
    const invalid = allRows.filter((r) => r.status === "invalid").length
    const warning = allRows.filter((r) => r.status === "warning").length
    return { total, invalid, warning }
  }, [allRows])
  const duplicateCount = useMemo(() => {
    return allRows.filter((r) => isDuplicateRow(r as DuplicateRowSignal)).length
  }, [allRows])

  // Ни одна категория не выбрана = чипы «включены» все, фильтра по категориям нет.
  const allCategoriesVisible = !filterErrors && !filterWarnings && !filterDuplicates

  const previewActiveFilterSummary = useMemo(
    () =>
      buildActiveFilterSummary(debouncedSearchQuery, sortConfig ? 1 : 0, {
        panelFilters: {
          has_errors: filterErrors,
          has_warnings: filterWarnings,
          has_duplicates: filterDuplicates,
        },
      }),
    [filterErrors, filterWarnings, filterDuplicates, debouncedSearchQuery, sortConfig],
  )
  const resetPreviewFilters = useCallback(() => {
    setSearchQuery("")
    setFilterErrors(false)
    setFilterWarnings(false)
    setFilterDuplicates(false)
    setSortConfig(null)
  }, [])
  // Категорийные чипы-переключатели: изначально включены все (без фильтра),
  // клик изолирует одну категорию, повторный клик по ней — снова все.
  const previewFilterFields = useMemo<FiltersPanelField[]>(() => {
    const fields: FiltersPanelField[] = [
      {
        kind: "search",
        key: "search",
        value: searchQuery,
        onChange: setSearchQuery,
        placeholder: "Поиск: строка, ID, артикул...",
      },
    ]
    if (summary.invalid > 0 || filterErrors) {
      fields.push({
        kind: "toggle",
        key: "filter-errors",
        label: "Ошибки",
        tone: "red",
        hideIcon: true,
        checked: filterErrors || allCategoriesVisible,
        onChange: () => {
          if (filterErrors) {
            setFilterErrors(false)
          } else {
            setFilterErrors(true)
            setFilterWarnings(false)
            setFilterDuplicates(false)
          }
        },
        badgeCount: summary.invalid,
        layoutSpan: "min-w-[0px]",
      })
    }
    if (summary.warning > 0 || filterWarnings) {
      fields.push({
        kind: "toggle",
        key: "filter-warnings",
        label: "Предупр.",
        tone: "amber",
        hideIcon: true,
        checked: filterWarnings || allCategoriesVisible,
        onChange: () => {
          if (filterWarnings) {
            setFilterWarnings(false)
          } else {
            setFilterErrors(false)
            setFilterWarnings(true)
            setFilterDuplicates(false)
          }
        },
        badgeCount: summary.warning,
        layoutSpan: "min-w-[0px]",
      })
    }
    if (duplicateCount > 0 || filterDuplicates) {
      fields.push({
        kind: "toggle",
        key: "filter-duplicates",
        label: "Дубликаты",
        tone: "violet",
        hideIcon: true,
        checked: filterDuplicates || allCategoriesVisible,
        onChange: () => {
          if (filterDuplicates) {
            setFilterDuplicates(false)
          } else {
            setFilterErrors(false)
            setFilterWarnings(false)
            setFilterDuplicates(true)
          }
        },
        badgeCount: duplicateCount,
        layoutSpan: "min-w-[0px]",
      })
    }
    return fields
  }, [
    allCategoriesVisible,
    duplicateCount,
    filterDuplicates,
    filterErrors,
    filterWarnings,
    searchQuery,
    summary.invalid,
    summary.warning,
  ])

  // Клиентские подсчёты — зеркало серверных агрегатов (§4.3), запасной
  // вариант, когда серверного summary нет.
  const clientApplyStats = useMemo(() => buildImportRowStats(allRows), [allRows])

  // Диалог применения работает от серверного summary (§4.3), клиентские подсчёты — запасной вариант.
  const serverApplyStats = useMemo(
    () => (uploadSummary ? buildImportApplyStats(uploadSummary) : null),
    [uploadSummary],
  )
  const applyStats = serverApplyStats ?? clientApplyStats
  const errorBreakdown = applyStats.errors

  async function handleFileSelect(e: React.ChangeEvent<HTMLInputElement>) {
    const f = e.target.files?.[0]
    if (!f) return
    setFile(f)
    setLoading(true)
    setError(null)
    try {
      const sheetNames = await getExcelSheetNames(f)
      setSheets(sheetNames)
      setSelectedSheet(0)
      setSheetPreviews({})
      setPreviewLoading({})
      setPendingChangeSet(null)
      setStep("preview")
      // Auto-load preview for first sheet
      loadSheetPreview(f, 0, rowSelection)
    } catch (e) {
      setError(getErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  // Refetch preview when hanger quantity toggle changes
  useEffect(() => {
    if (!file) return
    // Invalidate old cache entries that had different normalizeHangerQuantity value
    setSheetPreviews((prev) => {
      const next: Record<string, SheetPreviewResponse> = {}
      for (const [key, value] of Object.entries(prev)) {
        // Keep entries that match current normalizeHangerQuantity
        if (key.endsWith(normalizeHangerQuantity ? ":h" : ":n")) {
          next[key] = value
        }
      }
      return next
    })
    loadSheetPreview(file, selectedSheet)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [normalizeHangerQuantity])

  async function loadSheetPreview(f: File, sheetIdx: number, selection: string = rowSelection) {
    const cacheKey = buildPreviewCacheKey(sheetIdx, activeTemplateId, selection, normalizeHangerQuantity)
    if (previewLoading[cacheKey] || sheetPreviews[cacheKey]) return
    setPreviewLoading((prev) => ({ ...prev, [cacheKey]: true }))
    try {
      const data = await previewExcelSheet(f, {
        sheet_index: sheetIdx,
        row_selection: selection.trim() || undefined,
        template_id: activeTemplateId ?? undefined,
        mode: props.productionPlanId ? "append_to_plan" : "create_plan",
        production_plan_id: props.productionPlanId,
        normalize_hanger_quantity: normalizeHangerQuantity,
      })
      setSheetPreviews((prev) => ({ ...prev, [cacheKey]: data }))
    } catch {
      // ignore — user will see empty table
    } finally {
      setPreviewLoading((prev) => ({ ...prev, [cacheKey]: false }))
    }
  }

  async function handleApplyConfirmed(skipInvalid: boolean) {
    const changeSet = pendingChangeSet
    if (!changeSet) return
    setShowApplyConfirm(false)
    setLoading(true)
    setError(null)
    try {
      const data = await applyChangeSet(changeSet.planId, changeSet.changeSetId, { skipInvalid })
      setResult(data)
      setPendingChangeSet(null)
      setUploadSummary(null)
      setStep("result")
      // Импорт может создать или обновить шаблон, поэтому шаблоны — тоже
      // затронутый домен, а не «случайно сбросим лишнее».
      invalidateAfter(queryClient, "importApplied")
      void invalidateAfter(queryClient, "importTemplatesChanged")
      props.onSuccess(changeSet.planId, changeSet.changeSetId)
    } catch (e) {
      // If apply failed right after creating a change set, cleanup immediately.
      discardImport(changeSet.planId, changeSet.changeSetId).catch(() => {})
      setPendingChangeSet(null)
      setUploadSummary(null)
      setError(getErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  async function handleApplyCancel() {
    const changeSet = pendingChangeSet
    setShowApplyConfirm(false)
    if (changeSet) {
      discardImport(changeSet.planId, changeSet.changeSetId).catch(() => {})
      setPendingChangeSet(null)
      setUploadSummary(null)
    }
  }

  // Диалог подтверждения работает от серверного summary: сначала upload (§4.3).
  async function handleApply() {
    if (!file) return
    if (!activeTemplateId) {
      setError("Выберите шаблон импорта перед применением")
      return
    }
    setLoading(true)
    setError(null)
    try {
      const uploaded = await uploadExcel(file, {
        templateId: activeTemplateId,
        productionPlanId: props.productionPlanId,
        rowSelection: rowSelection || undefined,
        sheetIndex: selectedSheet,
        normalizeHangerQuantity: normalizeHangerQuantity,
      })
      const planId = String(uploaded?.planId ?? uploaded?.production_plan_id ?? "")
      const changeSetId = String(uploaded?.changeSetId ?? uploaded?.change_set_id ?? "")
      if (!planId || !changeSetId) {
        throw new Error("Не найден planId или changeSetId")
      }
      const batchId = Number(uploaded?.importId ?? uploaded?.import_batch_id)
      setPendingChangeSet({
        planId,
        changeSetId,
        batchId: Number.isFinite(batchId) && batchId > 0 ? batchId : null,
      })
      setUploadSummary((uploaded?.summary as Record<string, unknown> | undefined) ?? null)
      setShowApplyConfirm(true)
    } catch (e) {
      setError(getErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  function toggleSort(key: ImportPreviewSortKey) {
    setSortConfig((prev) => nextImportPreviewSortConfig(prev, key))
  }

  function reset() {
    // Откат неприменённого change set. Превью конкретного плана отдельной
    // инвалидацией не сбрасывается: корень `plan-preview` уже входит в домен
    // `plan`, и `importDiscarded` покрывает его вместе с остальным импортом.
    if (pendingChangeSet) {
      discardImport(pendingChangeSet.planId, pendingChangeSet.changeSetId).catch(() => {})
      void invalidateAfter(queryClient, "importDiscarded")
    }
    setStep("upload")
    setFile(null)
    setSheets([])
    setSelectedSheet(0)
    setSheetPreviews({})
    setPreviewLoading({})
    setResult(null)
    setError(null)
    setSortConfig(null)
    setFilterErrors(false)
    setFilterWarnings(false)
    setFilterDuplicates(false)
    setSearchQuery("")
    setRowSelection("")
    setPendingChangeSet(null)
    setUploadSummary(null)
    setNormalizeHangerOverride(null)
    expansion.resetExpansion()
    if (fileInputRef.current) {
      fileInputRef.current.value = ""
    }
  }

  function handleClose() {
    if (pendingChangeSet && step !== "result") {
      setShowCloseConfirm(true)
      return
    }
    reset()
    props.onClose()
  }

  function handleForceClose() {
    setShowCloseConfirm(false)
    reset()
    props.onClose()
  }

  return (
    <>
      <Dialog open={props.open} onOpenChange={(open) => { if (!open) handleClose() }}>
      <DialogContent className={getImportDialogContentClass(step)}>
        <DialogHeader>
          <DialogTitle>Импорт производственного плана</DialogTitle>
        </DialogHeader>

        {error ? <ImportPreview.Error message={error} /> : null}

        {step === "upload" && (
          <div className="space-y-4 py-1">
            <ImportUpload.Intro>
              <p>
                {props.productionPlanId
                  ? "Добавление позиций в текущий производственный план."
                  : "Создание нового производственного плана из Excel-файла."}
              </p>
              <p>
                {templateLocked && selectedTemplate ? (
                  <>
                    Шаблон импорта:{" "}
                    <span className="font-medium text-foreground">
                      {selectedTemplate.button_label || selectedTemplate.name}
                    </span>{" "}
                    — сопоставление колонок Excel задано этим шаблоном.
                  </>
                ) : (
                  <>
                    Выберите шаблон импорта — он определяет сопоставление колонок Excel с полями системы.
                    {selectedTemplate ? (
                      <>
                        {" "}
                        Текущий шаблон:{" "}
                        <span className="font-medium text-foreground">
                          {selectedTemplate.button_label || selectedTemplate.name}
                        </span>
                        .
                      </>
                    ) : null}
                  </>
                )}
              </p>
              <p>После загрузки файла откроется предпросмотр с проверкой маршрутов и ошибок.</p>
            </ImportUpload.Intro>

            {activeTemplates.length > 0 && !templateLocked ? (
              <ImportUpload.SettingsCard title="Настройки импорта">
                <div className="space-y-1.5">
                  <label className="text-[11px] font-semibold text-muted-foreground uppercase tracking-wider">
                    Шаблон импорта
                  </label>
                  <Select
                    value={activeTemplateId != null ? String(activeTemplateId) : "none"}
                    onValueChange={selectTemplate}
                  >
                    <SelectTrigger className="h-10 w-full">
                      <SelectValue placeholder="Без шаблона (только глобальные правила)" />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="none">Без шаблона (только глобальные правила)</SelectItem>
                      {activeTemplates.map((template) => (
                        <SelectItem key={template.id} value={String(template.id)}>
                          {template.button_label || template.name}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  {!activeTemplateId ? (
                    <p className="text-[10px] text-amber-700 dark:text-amber-400 leading-snug">
                      Шаблон обязателен для применения импорта.
                    </p>
                  ) : null}
                </div>
              </ImportUpload.SettingsCard>
            ) : null}

            <ImportUpload.Dropzone
              inputRef={fileInputRef}
              accept=".xlsx,.xls,.xlsm,.xlsb,.ods"
              onFileChange={handleFileSelect}
              disabled={loading}
              title={loading ? "Загрузка…" : "Выберите файл .xlsx / .xls"}
              subtitle="Нажмите или перетащите заполненный файл Excel"
              fileName={file && !loading ? file.name : null}
            />

            <ImportUpload.FooterHint>
              Поддерживаются .xlsx, .xls, .xlsm, .xlsb, .ods. Лист и диапазон строк настраиваются на шаге
              предпросмотра.
            </ImportUpload.FooterHint>
          </div>
        )}

        {step === "preview" && file && sheets.length > 0 && (
          <div className="flex-1 overflow-hidden flex flex-col space-y-3">
            {/* Loading state: spinner + progress bar. Показывается только когда
                показать нечего: иначе спиннер закрывал бы таблицу прежнего
                выбора строк вместе с полем «Строки» и его фокусом. */}
            {previewLoading[currentPreviewKey] && !shownPreview && (
              <div className="flex-1 flex flex-col items-center justify-center p-8">
                <div className="w-full max-w-md space-y-6">
                  {/* Spinner */}
                  <div className="flex justify-center">
                    <div className="relative">
                      <div className="w-12 h-12 border-4 border-muted rounded-full" />
                      <div className="absolute inset-0 w-12 h-12 border-4 border-primary rounded-full border-t-transparent animate-spin" />
                    </div>
                  </div>

                  {/* Progress bar with time */}
                  <div className="space-y-2">
                    <div className="h-2 bg-muted rounded-full overflow-hidden">
                      <div
                        className="h-full bg-primary rounded-full transition-all duration-1000 ease-linear"
                        style={{ width: `${Math.min(95, 10 + (loadingElapsed / 6) * 85)}%` }}
                      />
                    </div>
                    <div className="text-center text-xs text-muted-foreground">
                      Загружено {loadingElapsed}с...
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* Compact horizontal controls */}
            {shownPreview && (
              <>
                {/* Row 1: Sheet tabs / File / Rows / Template / References */}
                <div className="flex flex-wrap items-center gap-3 shrink-0">
                  <ImportPreview.SheetTabs
                    sheets={sheets}
                    selectedIndex={selectedSheet}
                    onSelect={(idx) => {
                      setSelectedSheet(idx)
                      loadSheetPreview(file, idx, rowSelection)
                    }}
                    size="md"
                  />

                  <span className="text-xs text-muted-foreground">
                    {shownPreview.total_rows} строк{previewIsStale ? " · обновление…" : ""}
                  </span>

                  <span className="text-xs text-muted-foreground font-medium">Строки:</span>
                  <Input
                    value={rowSelection}
                    onChange={(e) => setRowSelection(e.target.value)}
                    placeholder="5,7,12-15"
                    className="h-7 w-32 text-xs"
                  />

                  {showHangerToggle ? (
                    <label className="flex items-center gap-1.5 text-xs cursor-pointer shrink-0">
                      <input
                        type="checkbox"
                        checked={normalizeHangerQuantity}
                        onChange={(e) => setNormalizeHangerOverride(e.target.checked)}
                        className="h-3.5 w-3.5 rounded-sm border-gray-300 text-blue-600 focus:ring-blue-500"
                      />
                      <span className="text-muted-foreground font-medium">Округлять до кратности подвеса</span>
                    </label>
                  ) : null}

                  {templateLocked && selectedTemplate ? (
                    <span className="text-xs text-muted-foreground">
                      <span className="font-medium">Шаблон:</span>{" "}
                      {selectedTemplate.button_label || selectedTemplate.name}
                    </span>
                  ) : activeTemplates.length > 0 ? (
                    <>
                      <span className="text-xs text-muted-foreground font-medium">Шаблон:</span>
                      <div className="w-[300px] shrink-0">
                        <Select value={activeTemplateId != null ? String(activeTemplateId) : "none"} onValueChange={selectTemplate}>
                          <SelectTrigger className="h-7 text-xs">
                            <SelectValue placeholder="Без шаблона" />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="none">Без шаблона</SelectItem>
                            {activeTemplates.map((template) => (
                              <SelectItem key={template.id} value={String(template.id)}>
                                {template.button_label || template.name}
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                      </div>
                    </>
                  ) : null}
                </div>

                {/* Row 2: Summary + Error chips */}
                <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-sm shrink-0">
                  <span><strong>Всего:</strong> {summary.total}</span>
                  {(() => {
                    const qtyTotalRaw = (shownPreview.summary as Record<string, unknown>)?.quantity_total as string | undefined;
                    const qtyAdjustedTotalRaw = (shownPreview.summary as Record<string, unknown>)?.quantity_adjusted_total as string | undefined;
                    const normalizeQty = (qty: string) => {
                      const n = Number(qty);
                      return Number.isFinite(n) ? (n % 1 === 0 ? String(Math.trunc(n)) : String(n)) : qty;
                    };
                    const qtyTotal = qtyTotalRaw ? normalizeQty(qtyTotalRaw) : undefined;
                    const qtyAdjustedTotal = qtyAdjustedTotalRaw ? normalizeQty(qtyAdjustedTotalRaw) : undefined;
                    if (qtyTotal && qtyAdjustedTotal && qtyTotal !== qtyAdjustedTotal) {
                      return (
                        <span>
                          <strong>Кол-во:</strong>{" "}
                          <span className="text-muted-foreground">{qtyTotal}</span>
                          <span className="mx-1 text-muted-foreground">→</span>
                          <span className="font-medium text-amber-600">{qtyAdjustedTotal}</span>
                        </span>
                      );
                    }
                    if (qtyTotal) {
                      return <span><strong>Кол-во:</strong> {qtyTotal}</span>;
                    }
                    return null;
                  })()}
                  {summary.invalid === 0 && summary.warning === 0 && <span className="text-green-600 text-xs">Без ошибок</span>}
                  {errorBreakdown["product_not_found"] > 0 && (
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 text-xs gap-1 shrink-0"
                      onClick={() => window.open("/references/raw-materials", "_blank")}
                    >
                      <ExternalLink className="h-3 w-3" />
                      Открыть справочники
                    </Button>
                  )}
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-7 text-xs gap-1 shrink-0"
                    onClick={() => window.open("/planning", "_blank")}
                  >
                    <ExternalLink className="h-3 w-3" />
                    Открыть план
                  </Button>
                </div>

                {Object.keys(errorBreakdown).length > 0 && (
                  <div className="flex flex-wrap items-center gap-2 text-xs shrink-0">
                    {Object.entries(errorBreakdown).map(([code, count]) => (
                      <span key={code} className="bg-red-50 text-red-700 px-2 py-0.5 rounded-sm border border-red-100">
                        {PLAN_IMPORT_ERROR_LABELS[code] ?? code}: {count}
                      </span>
                    ))}
                  </div>
                )}

                {/* Row 3: Filters */}
                <FiltersPanel
                  compact
                  fields={previewFilterFields}
                  activeSummary={previewActiveFilterSummary}
                  onReset={resetPreviewFilters}
                  hasActiveFilters={previewActiveFilterSummary.count > 0}
                  className="p-3"
                  actions={(
                    <ImportRawRows.Toggle
                      active={expansion.expandAllRaw}
                      onToggle={() => expansion.setExpandAllRaw(!expansion.expandAllRaw)}
                    />
                  )}
                />

                <ImportPreview.TableFrame
                  loading={previewLoading[currentPreviewKey]}
                  loadingVariant="custom"
                  loadingContent={
                    <div className="p-4 space-y-3">
                      {Array.from({ length: 8 }).map((_, i) => (
                        <div key={i} className="flex items-center gap-3 animate-pulse">
                          <div className="w-6 h-4 bg-muted rounded-sm" />
                          <div className="w-12 h-4 bg-muted rounded-sm" />
                          <div className="w-8 h-4 bg-muted rounded-sm" />
                          <div className="w-20 h-4 bg-muted rounded-sm" />
                          <div className="w-10 h-4 bg-muted rounded-sm" />
                          <div className="flex-1 h-4 bg-muted rounded-sm" style={{ maxWidth: "300px" }} />
                          <div className="flex-1 h-4 bg-muted rounded-sm" style={{ maxWidth: "250px" }} />
                          <div className="flex-1 h-4 bg-muted rounded-sm" style={{ maxWidth: "120px" }} />
                          <div className="flex-1 h-4 bg-muted rounded-sm" style={{ maxWidth: "180px" }} />
                        </div>
                      ))}
                    </div>
                  }
                  isEmpty={allRows.length === 0}
                  emptyContent={
                    <span className="text-sm text-muted-foreground">Нет данных для отображения</span>
                  }
                  className="rounded-lg"
                >
                  <PlanImportPreviewTable
                    rows={filteredRows}
                    sortConfig={sortConfig}
                    onSort={toggleSort}
                    expansion={expansion}
                    hasActiveFilters={previewActiveFilterSummary.count > 0}
                    onReset={resetPreviewFilters}
                  />
                </ImportPreview.TableFrame>
              </>
            )}
          </div>
        )}

        {step === "result" && result && (
          <div className="text-center py-6">
                <div className="inline-flex items-center justify-center w-16 h-16 rounded-full bg-green-100 mb-4">
                  <Check className="h-8 w-8 text-green-600" />
                </div>
                <h3 className="text-lg font-medium mb-4">Изменения применены</h3>
                <div className="flex justify-center gap-6 text-sm">
                  <div>
                    <div className="font-semibold">{(result as any).created_positions ?? 0}</div>
                    <div className="text-muted-foreground">Создано</div>
                  </div>
                  <div>
                    <div className="font-semibold">{(result as any).updated_positions ?? 0}</div>
                    <div className="text-muted-foreground">Обновлено</div>
                  </div>
                </div>
          </div>
        )}

        <DialogFooter className="shrink-0">
          {step === "preview" && (
            <>
              <Button variant="outline" onClick={reset} disabled={loading}>
                Назад
              </Button>
              <Button onClick={handleApply} disabled={loading || !currentPreview}>
                {loading ? "Проверка…" : "Применить изменения"}
              </Button>
            </>
          )}
          {step === "result" && (
            <Button onClick={handleClose}>Закрыть</Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <AlertDialog open={showCloseConfirm} onOpenChange={setShowCloseConfirm}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Выйти без применения?</AlertDialogTitle>
          <AlertDialogDescription>
            Загруженные изменения будут отменены и удалены. Вы уверены?
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel onClick={() => setShowCloseConfirm(false)}>Отмена</AlertDialogCancel>
          <AlertDialogAction onClick={handleForceClose}>Выйти</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>

    <ApplyImportConfirmDialog
      open={showApplyConfirm}
      onOpenChange={setShowApplyConfirm}
      stats={applyStats}
      filename={file?.name ?? ""}
      sheetName={sheets[selectedSheet] ?? shownPreview?.sheet_name ?? ""}
      rowsLabel={`Строки: ${rowSelection.trim() || "все"}`}
      planId={pendingChangeSet ? Number(pendingChangeSet.planId) : null}
      batchId={pendingChangeSet?.batchId ?? null}
      loading={loading}
      onConfirm={(skipInvalid) => void handleApplyConfirmed(skipInvalid)}
      onCancel={() => void handleApplyCancel()}
    />
    </>
  )
}
