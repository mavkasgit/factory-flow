import { useEffect, useRef, useState, useMemo } from "react"
import { Download, RotateCcw, Eye, Database, Upload, AlertTriangle, Loader2, CheckCircle2, Trash2, Clock, Save } from "lucide-react"
import { Button } from "@/shared/ui/button"
import { Input } from "@/shared/ui/input"
import { cn } from "@/shared/utils/cn"
import { TableCornerResetCell, TableCornerResetHeader, TablePaginationFooter, DataTableColumnHeader, DATA_TABLE_STYLES, BackButton } from "@/shared/ui"
import { useFilterableTable } from "@/shared/hooks/useFilterableTable"
import { useColumnValues } from "@/shared/hooks/useColumnValues"
import type { SortConfig } from "@/shared/hooks/useTableQueryEngine"
import { usePaginatedTableQuery } from "@/shared/hooks/usePaginatedTableQuery"
import { buildColumnApiParams } from "@/shared/lib/columnSpecs"
import { buildSortParam } from "@/shared/lib/sortQueryParam"
import { getAriaSort } from "@/shared/lib/multiSort"
import { queryKeys } from "@/shared/api/queryKeys"
import {
  downloadBackup,
  fetchBackupColumnValues,
  fetchBackups,
} from "@/entities/backup/api"
import type {
  BackupColumnValuesParams,
  ListBackupsParams,
} from "@/entities/backup/api"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/shared/ui/dialog"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/shared/ui/alert-dialog"
import {
  useBackups,
  useBackupConfig,
  useUpdateBackupConfig,
  useBackupJob,
  useCurrentPreview,
  usePreviewBackup,
  useUploadPreview,
  useRestoreBackup,
  useUploadRestore,
  useUpdateBackupComment,
  useDeleteBackup,
  useBulkDeleteBackups,
  useDeleteBackupsOlderThan,
  useStartBackupJob,
} from "@/entities/backup/useBackups"
import type { BackupPreview } from "@/entities/backup/types"
import { toast } from "@/shared/ui/use-toast"
import { getErrorMessage } from "@/shared/api/client"
import { usePermission } from "@/entities/auth"
import { backupStageLabels, backupStorageLabels } from "@/shared/lib/generated-labels"
import { isFirstRowsLoad } from "@/shared/lib/tableQueryPlaceholder"
import {
  backupColumns,
  backupsDefaultSort,
  backupsDefaultSortParam,
  formatBytes,
  formatDate,
  type BackupSortField,
} from "./lib/backupColumns"

function storageLabel(name: string): string {
  return backupStorageLabels[name] || name
}


/**
 * Строка `sort` для запроса; без выбранных колонок — дефолтный порядок.
 * Все колонки списка бэкапов сервер сортировать умеет, поэтому поле
 * колонки уходит как есть.
 */
function buildBackupsSortParam(sortConfigs: SortConfig<BackupSortField>[]): string {
  return buildSortParam(sortConfigs, (field) => field) ?? backupsDefaultSortParam
}

/**
 * Параметры запроса по колонкам — из описания, а не перечислением: пока
 * здесь стояло шесть вызовов `pickColumnApiValue` по имени колонки, седьмая
 * потребовала бы правки этого кода.
 */
function buildBackupsColumnApiParams(
  columnFilters: Partial<Record<BackupSortField, Set<string>>>,
  columnSearchQueries: Partial<Record<BackupSortField, string>>,
): Pick<
  ListBackupsParams,
  "backup_type" | "filename" | "db_name" | "comment" | "created_at"
> & { size?: string } {
  return buildColumnApiParams(columnFilters, columnSearchQueries, backupColumns)
}

/**
 * Параметры запроса списка бэкапов.
 *
 * Перечисления колонок здесь нет, но два параметра разбираются на границе
 * запроса, и оба исключения — не семантика колонки:
 *
 * - «Размер» приходит значением колонки строкой, а сервер ждёт число;
 * - у «Типа» кроме фильтра колонки есть панельный фильтр, и панельный выбор
 *   главнее. Панель пишет в то же состояние колонки, поэтому правило
 *   приоритета — про экран, и в описание колонки оно не годится.
 */
function buildBackupsQueryParams(
  pagination: { limit: number; offset: number },
  activeTypeFilter: string,
  columnFilters: Partial<Record<BackupSortField, Set<string>>>,
  columnSearchQueries: Partial<Record<BackupSortField, string>>,
  sortConfigs: SortConfig<BackupSortField>[],
): ListBackupsParams {
  const columnParams = buildBackupsColumnApiParams(columnFilters, columnSearchQueries)

  return {
    limit: pagination.limit,
    offset: pagination.offset,
    sort: buildBackupsSortParam(sortConfigs),
    ...columnParams,
    size: columnParams.size === undefined ? undefined : Number(columnParams.size),
    backup_type: activeTypeFilter !== "all" ? activeTypeFilter : columnParams.backup_type,
  }
}


function backupStageLabel(stage: string): string {
  return backupStageLabels[stage] || stage
}

/** Лимит справочника: потолок сервера, в поповере видно обрезку по `total`. */
const BACKUPS_COLUMN_VALUES_LIMIT = 1000

const headerCellClass = `${DATA_TABLE_STYLES.headerRow} ${DATA_TABLE_STYLES.headerCell}`

export function BackupsPage() {
  const { canEditSettings } = usePermission()
  const isReadOnly = !canEditSettings
  // Экран переведён на общий хук `useFilterableTable` осознанно (AC #198:
  // один цикл клика по шапке на всех экранах вместо копии на этом).
  // Собственная одно-колоночная сортировка была у него не семантикой
  // экрана, а частным случаем того же общего цикла: клик по другой колонке
  // добавляет ей приоритет (`created_at:desc,filename:desc`), а не
  // заменяет выбранную. Поэтому дефолт остался прежним — `backupsDefaultSort`
  // = `created_at:desc` («свежие сверху»); он не считается активным
  // фильтром, и сброс возвращает его, а не пустоту.
  const {
    bindColumn,
    columnFilters,
    columnSearchQueries,
    debouncedColumnSearchQueries,
    sortConfigs,
    handleSort,
    hasActiveFilters,
    resetAll: clearFilters,
    setColumnFilters,
  } = useFilterableTable<BackupSortField>({ defaultSort: backupsDefaultSort })

  const activeTypeFilter = useMemo(() => {
    const selected = columnFilters.backup_type
    if (!selected || selected.size === 0 || selected.size > 1) return "all"
    return Array.from(selected)[0]
  }, [columnFilters.backup_type])

  const pagination = usePaginatedTableQuery({
    resetPageDeps: [columnFilters, debouncedColumnSearchQueries, sortConfigs, activeTypeFilter],
  })

  const backupsQueryParams = useMemo(
    () =>
      buildBackupsQueryParams(
        { limit: pagination.limit, offset: pagination.offset },
        activeTypeFilter,
        columnFilters,
        debouncedColumnSearchQueries,
        sortConfigs,
      ),
    [
      pagination.limit,
      pagination.offset,
      activeTypeFilter,
      columnFilters,
      debouncedColumnSearchQueries,
      sortConfigs,
    ],
  )

  const { data: backupsPage, isPending, refetch: refetchBackups } = useBackups(backupsQueryParams)
  const displayedBackups = backupsPage?.items ?? []
  const total = backupsPage?.total ?? 0
  const totalPages = pagination.getTotalPages(total)

  const handleTypeFilterChange = (type: string) => {
    setColumnFilters(prev => ({
      ...prev,
      backup_type: type === "all" ? new Set() : new Set([type])
    }))
  }

  // Справочник значений колонки (#540): запрос уходит по открытию попапера.
  // Фильтр самой колонки снимается — иначе список схлопнулся бы к выбранному
  // значению. Пагинация и сортировка списка не передаются: они меняют
  // страницу, а не домен.
  const [openColumnField, setOpenColumnField] = useState<BackupSortField | null>(null)

  const columnValuesParams = useMemo<BackupColumnValuesParams | null>(() => {
    if (!openColumnField) return null
    const filters = { ...columnFilters }
    const searches = { ...debouncedColumnSearchQueries }
    delete filters[openColumnField]
    delete searches[openColumnField]
    const columnParams = buildBackupsColumnApiParams(filters, searches)
    return {
      ...columnParams,
      column: openColumnField,
      // «Размер» приходит значением строкой, а сервер ждёт число. После
      // spread, потому что поле в параметрах колонки — `string`.
      size: columnParams.size === undefined ? undefined : Number(columnParams.size),
      // Панель «Тип» пишет в тот же `backup_type`, что и колонка: для её
      // справочника это её же фильтр, и он снимается.
      backup_type:
        openColumnField === "backup_type"
          ? undefined
          : activeTypeFilter !== "all"
            ? activeTypeFilter
            : columnParams.backup_type,
      limit: BACKUPS_COLUMN_VALUES_LIMIT,
    }
  }, [openColumnField, columnFilters, debouncedColumnSearchQueries, activeTypeFilter])

  const { data: openColumnValues, isFetching: isColumnValuesLoading } = useColumnValues({
    queryKey: queryKeys.backups.columnValues(
      columnValuesParams ?? { column: "filename" },
    ),
    queryFn: () => {
      if (!columnValuesParams) {
        throw new Error("Справочник запрошен без открытой колонки")
      }
      return fetchBackupColumnValues(columnValuesParams)
    },
    enabled: columnValuesParams !== null,
  })

  const handleColumnOpenChange = (field: BackupSortField, open: boolean) => {
    setOpenColumnField((current) =>
      open ? field : current === field ? null : current,
    )
  }

  /**
   * Значения попаперов — с сервера по всей выборке, а не из загруженной
   * страницы (#540): значение с соседней страницы иначе выглядит
   * несуществующим. Обрезка лимитом видна по `total`.
   */
  const uniqueValues = useMemo<Partial<Record<BackupSortField, string[]>>>(
    () =>
      openColumnField && openColumnValues
        ? { [openColumnField]: openColumnValues.values }
        : {},
    [openColumnField, openColumnValues],
  )

  const columnValuesTotalByField = useMemo<
    Partial<Record<BackupSortField, number>>
  >(
    () =>
      openColumnField && openColumnValues
        ? { [openColumnField]: openColumnValues.total }
        : {},
    [openColumnField, openColumnValues],
  )

  const columnValuesLoadingByField = useMemo<
    Partial<Record<BackupSortField, boolean>>
  >(
    () =>
      openColumnField && isColumnValuesLoading
        ? { [openColumnField]: true }
        : {},
    [openColumnField, isColumnValuesLoading],
  )

  const { data: config, isLoading: isConfigLoading } = useBackupConfig()
  const dbName = config?.db_name || "unknown"
  const updateConfig = useUpdateBackupConfig()
  const startBackupJob = useStartBackupJob()

  const [autoEnabled, setAutoEnabled] = useState(false)
  const [timeOfDay, setTimeOfDay] = useState("23:00")
  const [isSavingConfig, setIsSavingConfig] = useState(false)
  const [configSaveSuccess, setConfigSaveSuccess] = useState(false)

  const [configModalOpen, setConfigModalOpen] = useState(false)

  const isValidTime = useMemo(() => {
    return /^([01]\d|2[0-3]):[0-5]\d$/.test(timeOfDay)
  }, [timeOfDay])

  const mskTime = useMemo(() => {
    if (!isValidTime) return ""
    const [h, m] = timeOfDay.split(":")
    const mskHour = (parseInt(h, 10) + 3) % 24
    return `${String(mskHour).padStart(2, "0")}:${m}`
  }, [timeOfDay, isValidTime])

  useEffect(() => {
    if (config) {
      setAutoEnabled(config.auto_enabled)
      setTimeOfDay(config.time_of_day || "23:00")
    }
  }, [config, configModalOpen])

  const handleSaveConfig = async () => {
    if (!isValidTime) return
    setIsSavingConfig(true)
    setConfigSaveSuccess(false)
    try {
      await updateConfig.mutateAsync({
        auto_enabled: autoEnabled,
        time_of_day: timeOfDay,
      })
      setConfigSaveSuccess(true)
      setTimeout(() => setConfigSaveSuccess(false), 3000)
      setConfigModalOpen(false)
      toast({
        title: "Настройки сохранены",
        description: "Параметры автоматического резервного копирования успешно обновлены.",
        variant: "success",
      })
    } catch (e: any) {
      toast({ variant: "destructive", title: "Ошибка сохранения настроек", description: getErrorMessage(e) })
    } finally {
      setIsSavingConfig(false)
    }
  }

  const [activeBackupJobId, setActiveBackupJobId] = useState<string | null>(null)
  const [handledBackupJobId, setHandledBackupJobId] = useState<string | null>(null)
  const { data: activeBackupJob } = useBackupJob(activeBackupJobId)
  const currentPreview = useCurrentPreview()
  const previewBackup = usePreviewBackup()
  const uploadPreview = useUploadPreview()
  const restoreBackup = useRestoreBackup()
  const uploadRestore = useUploadRestore()
  const updateComment = useUpdateBackupComment()
  const deleteBackup = useDeleteBackup()
  const bulkDelete = useBulkDeleteBackups()
  const deleteOlderThan = useDeleteBackupsOlderThan()

  const [previewData, setPreviewData] = useState<BackupPreview | null>(null)
  const [previewOpen, setPreviewOpen] = useState(false)
  const [previewLoading, setPreviewLoading] = useState(false)
  const [previewTitle, setPreviewTitle] = useState("Содержимое бэкапа")

  const [restoreFilename, setRestoreFilename] = useState<string | null>(null)
  const [restoreConfirmOpen, setRestoreConfirmOpen] = useState(false)
  const [restoreConfirmInput, setRestoreConfirmInput] = useState("")
  const [restoreLoading, setRestoreLoading] = useState(false)
  const [uploadedRestoreFile, setUploadedRestoreFile] = useState<File | null>(null)
  const [successOpen, setSuccessOpen] = useState(false)

  const [selectedFilenames, setSelectedFilenames] = useState<Set<string>>(new Set())
  const [editingComment, setEditingComment] = useState<string | null>(null)
  const [commentInput, setCommentInput] = useState("")

  const [deleteConfirmOpen, setDeleteConfirmOpen] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null)

  const [bulkDeleteConfirmOpen, setBulkDeleteConfirmOpen] = useState(false)

  const [olderThanOpen, setOlderThanOpen] = useState(false)
  const [olderThanDays, setOlderThanDays] = useState("")
  const [olderThanPreview, setOlderThanPreview] = useState<string[]>([])

  const commentInputRef = useRef<HTMLInputElement>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (!activeBackupJob || activeBackupJob.job_id === handledBackupJobId) return
    if (activeBackupJob.status === "completed" && activeBackupJob.result) {
      setHandledBackupJobId(activeBackupJob.job_id)
      toast({
        title: "Бэкап создан",
        description: `${activeBackupJob.result.filename} · ${formatBytes(activeBackupJob.result.size)} · ${formatDate(activeBackupJob.result.created_at)}`,
        variant: "success",
      })
      refetchBackups()
      setTimeout(() => setActiveBackupJobId(null), 1200)
    }
    if (activeBackupJob.status === "failed") {
      setHandledBackupJobId(activeBackupJob.job_id)
      toast({
        title: "Ошибка создания бэкапа",
        description: activeBackupJob.error || "неизвестная ошибка",
        variant: "destructive",
      })
      setActiveBackupJobId(null)
    }
  }, [activeBackupJob, handledBackupJobId, refetchBackups])

  const handleCreateBackup = async () => {
    try {
      const job = await startBackupJob.mutateAsync()
      setHandledBackupJobId(null)
      setActiveBackupJobId(job.job_id)
    } catch (e: any) {
      toast({ variant: "destructive", title: "Ошибка создания бэкапа", description: getErrorMessage(e) })
    }
  }

  const handleCurrentPreview = async () => {
    setPreviewLoading(true)
    setPreviewOpen(true)
    setPreviewTitle("Структура текущей базы данных")
    setUploadedRestoreFile(null)
    try {
      const data = await currentPreview.mutateAsync()
      setPreviewData(data)
    } catch (e: any) {
      setPreviewData(null)
      toast({ variant: "destructive", title: "Ошибка анализа БД", description: getErrorMessage(e) })
      setPreviewOpen(false)
    } finally {
      setPreviewLoading(false)
    }
  }

  const handleDownload = async (filename: string) => {
    try {
      await downloadBackup(filename)
    } catch (e: any) {
      toast({ variant: "destructive", title: "Ошибка скачивания бэкапа", description: getErrorMessage(e) })
    }
  }

  const handlePreview = async (filename: string) => {
    setPreviewLoading(true)
    setPreviewOpen(true)
    setPreviewTitle("Содержимое бэкапа")
    setUploadedRestoreFile(null)
    try {
      const data = await previewBackup.mutateAsync(filename)
      setPreviewData(data)
    } catch (e: any) {
      setPreviewData(null)
      toast({ variant: "destructive", title: "Ошибка анализа бэкапа", description: getErrorMessage(e) })
      setPreviewOpen(false)
    } finally {
      setPreviewLoading(false)
    }
  }

  const handleUploadPreview = async (file: File) => {
    setPreviewLoading(true)
    setPreviewOpen(true)
    setPreviewTitle("Содержимое загруженного бэкапа")
    setUploadedRestoreFile(file)
    try {
      const data = await uploadPreview.mutateAsync(file)
      setPreviewData(data)
    } catch (e: any) {
      setPreviewData(null)
      toast({ variant: "destructive", title: "Ошибка анализа загруженного бэкапа", description: getErrorMessage(e) })
      setPreviewOpen(false)
    } finally {
      setPreviewLoading(false)
    }
  }

  const handleRestoreClick = (filename: string) => {
    setRestoreFilename(filename)
    setUploadedRestoreFile(null)
    setRestoreConfirmInput("")
    setRestoreConfirmOpen(true)
  }

  const handleRestoreConfirm = async () => {
    if (restoreConfirmInput !== dbName) return

    setRestoreLoading(true)
    try {
      if (uploadedRestoreFile) {
        await uploadRestore.mutateAsync({ file: uploadedRestoreFile, db_name: dbName })
      } else if (restoreFilename) {
        await restoreBackup.mutateAsync({ filename: restoreFilename, db_name: dbName })
      } else {
        return
      }
      setRestoreConfirmOpen(false)
      setUploadedRestoreFile(null)
      setSuccessOpen(true)
    } catch (e: any) {
      const source = uploadedRestoreFile ? uploadedRestoreFile.name : restoreFilename
      toast({ variant: "destructive", title: `Ошибка восстановления: ${source} → ${dbName}`, description: getErrorMessage(e) })
    } finally {
      setRestoreLoading(false)
    }
  }

  const toggleSelection = (filename: string) => {
    const next = new Set(selectedFilenames)
    if (next.has(filename)) next.delete(filename)
    else next.add(filename)
    setSelectedFilenames(next)
  }

  const toggleAll = () => {
    if (!displayedBackups) return
    // Выбор живёт между страницами и фильтрами, а «все» — это все строки
    // текущей страницы. Иначе при двух полных страницах чекбокс второй
    // страницы выглядел отмеченным и снимал чужой выбор вместо своего.
    const pageFilenames = displayedBackups.map((b) => b.filename)
    const next = new Set(selectedFilenames)
    if (pageFilenames.every((filename) => next.has(filename))) {
      pageFilenames.forEach((filename) => next.delete(filename))
    } else {
      pageFilenames.forEach((filename) => next.add(filename))
    }
    setSelectedFilenames(next)
  }

  const startDelete = (filename: string) => {
    setDeleteTarget(filename)
    setDeleteConfirmOpen(true)
  }

  const confirmDelete = async () => {
    if (!deleteTarget) return
    try {
      await deleteBackup.mutateAsync(deleteTarget)
      setDeleteConfirmOpen(false)
      setDeleteTarget(null)
      toast({
        title: "Бэкап удален",
        description: "Резервная копия успешно удалена с сервера.",
        variant: "success",
      })
    } catch (e: any) {
      toast({ variant: "destructive", title: `Ошибка удаления: ${deleteTarget}`, description: getErrorMessage(e) })
    }
  }

  const startBulkDelete = () => {
    if (selectedFilenames.size === 0) return
    setBulkDeleteConfirmOpen(true)
  }

  const confirmBulkDelete = async () => {
    try {
      await bulkDelete.mutateAsync(Array.from(selectedFilenames))
      setBulkDeleteConfirmOpen(false)
      setSelectedFilenames(new Set())
      toast({
        title: "Бэкапы удалены",
        description: "Выбранные резервные копии успешно удалены с сервера.",
        variant: "success",
      })
    } catch (e: any) {
      toast({ variant: "destructive", title: `Ошибка массового удаления`, description: getErrorMessage(e) })
    }
  }

  const openOlderThan = () => {
    setOlderThanDays("")
    setOlderThanPreview([])
    setOlderThanOpen(true)
  }

  const previewOlderThan = async () => {
    const days = parseInt(olderThanDays, 10)
    if (isNaN(days) || days < 0) return
    const cutoff = new Date(Date.now() - days * 24 * 60 * 60 * 1000)
    try {
      const allBackups = await fetchBackups({ limit: 500, offset: 0, sort: backupsDefaultSortParam })
      const toDelete = allBackups.items
        .filter((b) => new Date(b.created_at) < cutoff)
        .map((b) => b.filename)
      setOlderThanPreview(toDelete)
    } catch {
      setOlderThanPreview([])
    }
  }

  const confirmOlderThanDelete = async () => {
    const days = parseInt(olderThanDays, 10)
    if (isNaN(days) || days < 0) return
    try {
      await deleteOlderThan.mutateAsync(days)
      setOlderThanOpen(false)
      setSelectedFilenames(new Set())
      toast({
        title: "Старые бэкапы удалены",
        description: `Резервные копии старше ${days} дн. успешно удалены с сервера.`,
        variant: "success",
      })
    } catch (e: any) {
      toast({ variant: "destructive", title: `Ошибка удаления старых бэкапов`, description: getErrorMessage(e) })
    }
  }

  const startEditComment = (filename: string, current: string) => {
    setEditingComment(filename)
    setCommentInput(current)
    setTimeout(() => commentInputRef.current?.focus(), 0)
  }

  const saveComment = async (filename: string) => {
    try {
      await updateComment.mutateAsync({ filename, comment: commentInput })
      setEditingComment(null)
      toast({
        title: "Комментарий сохранен",
        description: "Комментарий к резервной копии успешно обновлен.",
        variant: "success",
      })
    } catch (e: any) {
      toast({ variant: "destructive", title: `Ошибка сохранения комментария`, description: getErrorMessage(e) })
    }
  }

  const allSelected = Boolean(
    displayedBackups.length > 0 &&
      displayedBackups.every((backup) => selectedFilenames.has(backup.filename)),
  )

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <BackButton to="/settings" title="К настройкам" />
          <h1 className="text-xl font-bold flex items-center gap-2">
            <Database className="h-5 w-5" />
            Резервное копирование БД и файлов
          </h1>
        </div>
      </div>

      <div className="flex gap-2 items-center flex-wrap max-w-[1240px]">
        {!isReadOnly && (
          <Button
            onClick={handleCreateBackup}
            disabled={startBackupJob.isPending || Boolean(activeBackupJobId)}
            size="sm"
          >
            {startBackupJob.isPending || activeBackupJobId ? <Loader2 className="h-4 w-4 mr-1 animate-spin" /> : <Database className="h-4 w-4 mr-1" />}
            Создать бэкап
          </Button>
        )}

        <Button
          variant="outline"
          size="sm"
          onClick={handleCurrentPreview}
          disabled={currentPreview.isPending}
        >
          <Eye className="h-4 w-4 mr-1" />
          Структура текущей БД
        </Button>

        {!isReadOnly && (
          <Button
            variant="outline"
            size="sm"
            onClick={() => fileInputRef.current?.click()}
          >
            <Upload className="h-4 w-4 mr-1" />
            Загрузить файл .dump/.zip
          </Button>
        )}
        <input
          ref={fileInputRef}
          type="file"
          accept=".dump,.zip"
          className="hidden"
          onChange={(e) => {
            const file = e.target.files?.[0]
            if (file) handleUploadPreview(file)
            e.target.value = ""
          }}
        />

        <div className="h-5 w-px bg-border mx-1 hidden md:block" />

        <Button
          variant="outline"
          size="sm"
          onClick={() => setConfigModalOpen(true)}
          className="gap-1.5 cursor-pointer"
        >
          <Clock className="h-4 w-4" />
          Автоматическое резервное копирование: {config?.auto_enabled ? "Включено" : "Выключено"}
        </Button>
      </div>

      {activeBackupJob && (
        <div className="max-w-[760px] overflow-hidden rounded-xl border border-sky-100 bg-gradient-to-br from-sky-50 via-white to-emerald-50 p-4 text-slate-900 shadow-xs">
          <div className="flex items-start justify-between gap-4">
            <div className="space-y-1">
              <div className="flex items-center gap-2 text-sm font-medium">
                {activeBackupJob.status === "completed" ? <CheckCircle2 className="h-4 w-4 text-emerald-600" /> : <Loader2 className="h-4 w-4 animate-spin text-sky-600" />}
                Создание резервной копии
              </div>
              <div className="text-xs text-slate-600">
                {backupStageLabel(activeBackupJob.stage)} · {activeBackupJob.message}
              </div>
            </div>
            <div className="text-right">
              <div className="text-2xl font-semibold tabular-nums">{activeBackupJob.progress}%</div>
              <div className="text-[11px] text-slate-500">job {activeBackupJob.job_id.slice(0, 8)}</div>
            </div>
          </div>
          <div className="mt-4 h-3 overflow-hidden rounded-full bg-slate-200/80 ring-1 ring-slate-200">
            <div
              className="h-full rounded-full bg-gradient-to-r from-sky-500 via-cyan-400 to-emerald-500 transition-all duration-500 ease-out"
              style={{ width: `${Math.max(activeBackupJob.progress, 4)}%` }}
            />
          </div>
          <div className="mt-3 flex flex-wrap gap-2 text-[11px] text-slate-600">
            {activeBackupJob.files_total !== undefined && (
              <span className="rounded-full border border-sky-100 bg-white/70 px-2 py-1">
                Файлы: {activeBackupJob.files_done || 0}/{activeBackupJob.files_total}
              </span>
            )}
            {activeBackupJob.tables_total !== undefined && (
              <span className="rounded-full border border-sky-100 bg-white/70 px-2 py-1">
                Таблицы CSV: {activeBackupJob.tables_done || 0}/{activeBackupJob.tables_total}
              </span>
            )}
            <span className="rounded-full border border-sky-100 bg-white/70 px-2 py-1">
              Обновлено: {formatDate(activeBackupJob.updated_at)}
            </span>
          </div>
        </div>
      )}

      {/* Фильтр по типам бэкапов */}
      <div className="flex flex-col gap-2">
        <span className="text-xs font-medium text-muted-foreground">Тип резервной копии:</span>
        <div className="flex bg-muted/40 p-1 rounded-lg border w-fit gap-1">
          <button
            type="button"
            onClick={() => handleTypeFilterChange("all")}
            className={cn(
              "px-3 py-1.5 text-xs font-medium rounded-md transition-colors cursor-pointer",
              activeTypeFilter === "all"
                ? "bg-background text-foreground shadow-xs"
                : "text-muted-foreground hover:text-foreground"
            )}
          >
            Все
          </button>
          <button
            type="button"
            onClick={() => handleTypeFilterChange("monthly")}
            className={cn(
              "px-3 py-1.5 text-xs font-medium rounded-md transition-colors cursor-pointer",
              activeTypeFilter === "monthly"
                ? "bg-indigo-100 text-indigo-800 dark:bg-indigo-900/30 dark:text-indigo-400 shadow-xs"
                : "text-muted-foreground hover:text-foreground"
            )}
          >
            Ежемесячные
          </button>
          <button
            type="button"
            onClick={() => handleTypeFilterChange("weekly")}
            className={cn(
              "px-3 py-1.5 text-xs font-medium rounded-md transition-colors cursor-pointer",
              activeTypeFilter === "weekly"
                ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/30 dark:text-emerald-400 shadow-xs"
                : "text-muted-foreground hover:text-foreground"
            )}
          >
            Еженедельные
          </button>
          <button
            type="button"
            onClick={() => handleTypeFilterChange("daily")}
            className={cn(
              "px-3 py-1.5 text-xs font-medium rounded-md transition-colors cursor-pointer",
              activeTypeFilter === "daily"
                ? "bg-amber-100 text-amber-800 dark:bg-amber-900/30 dark:text-amber-400 shadow-xs"
                : "text-muted-foreground hover:text-foreground"
            )}
          >
            Ежедневные
          </button>
          <button
            type="button"
            onClick={() => handleTypeFilterChange("manual")}
            className={cn(
              "px-3 py-1.5 text-xs font-medium rounded-md transition-colors cursor-pointer",
              activeTypeFilter === "manual"
                ? "bg-purple-100 text-purple-800 dark:bg-purple-900/30 dark:text-purple-400 shadow-xs"
                : "text-muted-foreground hover:text-foreground"
            )}
          >
            Вручную
          </button>
        </div>
      </div>

      {/* Bulk actions */}
      <div className="flex gap-2 items-center flex-wrap w-full max-w-[1240px]">
        {!isReadOnly && (
          <Button
            variant="outline"
            size="sm"
            disabled={selectedFilenames.size === 0}
            onClick={startBulkDelete}
          >
            <Trash2 className="h-4 w-4 mr-1" />
            Удалить выбранные ({selectedFilenames.size})
          </Button>
        )}
        {!isReadOnly && (
          <Button
            variant="outline"
            size="sm"
            onClick={openOlderThan}
          >
            <Trash2 className="h-4 w-4 mr-1" />
            Удалить старые
          </Button>
        )}
      </div>

      {/* Table */}
      <div className={`${DATA_TABLE_STYLES.container} max-w-[1240px]`}>
        <table className="w-full text-sm">
          <thead>
            <tr>
              {!isReadOnly && (
                <th className={`${headerCellClass} w-8`}>
                  <input
                    type="checkbox"
                    checked={allSelected}
                    onChange={toggleAll}
                    className="h-4 w-4"
                  />
                </th>
              )}
              {backupColumns.map((column) => (
                <th
                  key={column.id}
                  className={`${headerCellClass} ${column.headerClassName ?? "text-left"}`}
                  aria-sort={column.sortField ? getAriaSort(sortConfigs, column.sortField) : undefined}
                >
                  <DataTableColumnHeader
                    column={column}
                    bindColumn={bindColumn}
                    values={column.filterField ? uniqueValues[column.filterField] : undefined}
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
                    onSortChange={handleSort}
                  />
                </th>
              ))}
              <th className={`${headerCellClass} text-right`}>
                Действия
              </th>
              <TableCornerResetHeader
                hasActiveFilters={hasActiveFilters}
                onReset={clearFilters}
                dataTableHeader
              />
            </tr>
          </thead>
          <tbody>
            {isFirstRowsLoad(isPending, displayedBackups) ? (
              <tr>
                <td colSpan={isReadOnly ? 8 : 9} className="px-3 py-4 text-center text-muted-foreground text-xs">
                  Загрузка...
                </td>
              </tr>
            ) : total === 0 ? (
              <tr>
                <td colSpan={isReadOnly ? 8 : 9} className="px-3 py-4 text-center text-muted-foreground text-xs">
                  Нет бэкапов. {!isReadOnly && 'Нажмите "Создать бэкап"'}
                </td>
              </tr>
            ) : displayedBackups.length === 0 ? (
              <tr>
                <td colSpan={isReadOnly ? 8 : 9} className="px-3 py-4 text-center text-muted-foreground text-xs">
                  Нет бэкапов, соответствующих выбранным фильтрам.
                </td>
              </tr>
            ) : (
              displayedBackups.map((b) => (
                <tr key={b.filename} className="border-t hover:bg-muted/30">
                  {!isReadOnly && (
                    <td className="px-2 py-2">
                      <input
                        type="checkbox"
                        checked={selectedFilenames.has(b.filename)}
                        onChange={() => toggleSelection(b.filename)}
                        className="h-4 w-4"
                      />
                    </td>
                  )}
                  <td className="px-3 py-2 font-mono text-xs">{b.filename}</td>
                  <td className="px-3 py-2">{b.db_name}</td>
                  <td className="px-3 py-2">
                    {b.backup_type === "monthly" && (
                      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-indigo-100 text-indigo-800 dark:bg-indigo-900/30 dark:text-indigo-400">
                        Ежемесячный
                      </span>
                    )}
                    {b.backup_type === "weekly" && (
                      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-emerald-100 text-emerald-800 dark:bg-emerald-900/30 dark:text-emerald-400">
                        Еженедельный
                      </span>
                    )}
                    {b.backup_type === "daily" && (
                      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-amber-100 text-amber-800 dark:bg-amber-900/30 dark:text-amber-400">
                        Ежедневный
                      </span>
                    )}
                    {(!b.backup_type || b.backup_type === "manual") && (
                      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-purple-100 text-purple-800 dark:bg-purple-900/30 dark:text-purple-400">
                        Вручную
                      </span>
                    )}
                  </td>

                  <td className="px-3 py-2">{formatBytes(b.size)}</td>
                  <td className="px-3 py-2">{formatDate(b.created_at)}</td>
                  <td className="px-3 py-2">
                    {isReadOnly ? (
                      <span className="text-sm text-slate-600 block px-2 truncate" title={b.comment || undefined}>
                        {b.comment || "—"}
                      </span>
                    ) : (
                      <div className="rounded-md border border-input h-8 w-full overflow-hidden">
                        {editingComment === b.filename ? (
                          <Input
                            ref={commentInputRef}
                            value={commentInput}
                            onChange={(e) => setCommentInput(e.target.value)}
                            onKeyDown={(e) => {
                              // Enter при наборе через IME закрывает композицию.
                              if (e.nativeEvent.isComposing || e.keyCode === 229) return
                              if (e.key === "Enter") saveComment(b.filename)
                              if (e.key === "Escape") setEditingComment(null)
                            }}
                            onBlur={() => saveComment(b.filename)}
                            className="h-full w-full border-0 focus-visible:ring-0 focus-visible:ring-offset-0 text-sm px-2"
                          />
                        ) : (
                          <button
                            onClick={() => startEditComment(b.filename, b.comment)}
                            className="h-full w-full text-left text-sm px-2 text-muted-foreground hover:bg-muted/50 rounded-md truncate"
                            title={b.comment || "Нажмите для редактирования"}
                          >
                            {b.comment || "—"}
                          </button>
                        )}
                      </div>
                    )}
                  </td>
                  <td className="px-2 py-2 text-right w-44 min-w-[150px] whitespace-nowrap">
                    <div className="flex justify-end gap-1">
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-7 w-7"
                        onClick={() => handlePreview(b.filename)}
                        title="Превью"
                      >
                        <Eye className="h-4 w-4" />
                      </Button>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-7 w-7"
                        onClick={() => handleDownload(b.filename)}
                        title="Скачать"
                      >
                        <Download className="h-4 w-4" />
                      </Button>
                      {!isReadOnly && (
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-7 w-7 text-red-500 hover:text-red-700 hover:bg-red-50"
                          onClick={() => handleRestoreClick(b.filename)}
                          title="Восстановить"
                        >
                          <RotateCcw className="h-4 w-4" />
                        </Button>
                      )}
                      {!isReadOnly && (
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-7 w-7 text-red-500 hover:text-red-700 hover:bg-red-50"
                          onClick={() => startDelete(b.filename)}
                          title="Удалить"
                        >
                          <Trash2 className="h-4 w-4" />
                        </Button>
                      )}
                    </div>
                  </td>
                  <TableCornerResetCell />
                </tr>
              ))
            )}
          </tbody>
        </table>
        <TablePaginationFooter
          page={pagination.page}
          totalPages={totalPages}
          total={total}
          shownCount={displayedBackups.length}
          limit={pagination.limit}
          onPageChange={pagination.setPage}
          onLimitChange={pagination.setLimit}
          rangeLabel={pagination.getRangeLabel(displayedBackups.length, total)}
        />
      </div>

      {/* Preview Dialog */}
      <Dialog open={previewOpen} onOpenChange={(open) => {
        setPreviewOpen(open)
        if (!open) setUploadedRestoreFile(null)
      }}>
        <DialogContent className="max-w-3xl">
          <DialogHeader>
            <DialogTitle>{previewTitle}</DialogTitle>
            <DialogDescription>
              Статистика таблиц и файловой части
            </DialogDescription>
          </DialogHeader>
          {previewLoading ? (
            <div className="py-8 text-center text-muted-foreground">
              <Loader2 className="h-6 w-6 animate-spin mx-auto mb-2" />
              Анализ бэкапа...
            </div>
          ) : previewData ? (
            <div className="space-y-4">
              <div className="text-sm space-y-1">
                <p><span className="text-muted-foreground">Источник:</span> {previewData.source_db}</p>
                <p><span className="text-muted-foreground">Дата:</span> {previewData.backup_timestamp ? formatDate(previewData.backup_timestamp) : "—"}</p>
                {previewData.cached !== undefined && (
                  <p>
                    <span className="text-muted-foreground">Источник данных:</span>{" "}
                    {previewData.cached ? (
                      <span className="text-green-600">JSON-кэш (мгновенно)</span>
                    ) : (
                      <span className="text-amber-600">Восстановление во временную БД</span>
                    )}
                  </p>
                )}
              </div>
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <h3 className="text-sm font-medium">Файловая часть</h3>
                  {previewData.storage && (
                    <span className="text-xs text-muted-foreground">
                      {Object.values(previewData.storage).reduce((sum, item) => sum + item.files, 0)} файлов · {formatBytes(Object.values(previewData.storage).reduce((sum, item) => sum + item.bytes, 0))}
                    </span>
                  )}
                </div>
                {previewData.storage ? (
                  <div className="grid gap-3 sm:grid-cols-2">
                    {Object.entries(previewData.storage).map(([name, storage]) => (
                      <div key={name} className="rounded-lg border bg-muted/10 p-3 space-y-2">
                        <div className="flex items-center justify-between gap-3">
                          <div>
                            <div className="text-sm font-medium">{storageLabel(name)}</div>
                            <div className="text-xs text-muted-foreground font-mono font-normal">data/{name}</div>
                          </div>
                          <div className="text-right text-xs text-muted-foreground">
                            <div>{storage.files} файлов</div>
                            <div>{formatBytes(storage.bytes)}</div>
                            {(storage.directories ?? 0) > 0 && <div>{storage.directories} папок</div>}
                          </div>
                        </div>
                        {storage.files > 0 ? (
                          <div className="max-h-28 overflow-y-auto rounded-sm border bg-background text-xs">
                            {(storage.folders || []).filter((folder) => folder.files > 0).map((folder) => (
                              <div key={folder.path} className="grid grid-cols-[1fr_auto_auto] gap-2 border-b last:border-b-0 px-2 py-1">
                                <span className="font-mono truncate" title={folder.path}>{folder.path}</span>
                                <span className="text-muted-foreground whitespace-nowrap">{folder.files} ф.</span>
                                <span className="text-muted-foreground whitespace-nowrap">{formatBytes(folder.bytes)}</span>
                              </div>
                            ))}
                          </div>
                        ) : (
                          <div className="rounded-sm border bg-background px-2 py-1 text-xs text-muted-foreground">
                            Файлов нет
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800">
                    В этом бэкапе нет файловой части или метаданных о файлах. Обычно это старый .dump, который содержит только БД.
                  </div>
                )}
              </div>
              <div className="space-y-2">
                <h3 className="text-sm font-medium">Таблицы БД</h3>
                <div className="border rounded-lg overflow-hidden max-h-[280px] overflow-y-auto">
                  <table className="w-full text-sm">
                    <thead className="bg-muted/50 text-xs sticky top-0">
                      <tr>
                        <th className="text-left px-3 py-2 font-medium">Таблица</th>
                        <th className="text-right px-3 py-2 font-medium">Записей</th>
                      </tr>
                    </thead>
                    <tbody>
                      {Object.entries(previewData.tables).map(([table, count]) => (
                        <tr key={table} className="border-t">
                          <td className="px-3 py-2">{table}</td>
                          <td className="px-3 py-2 text-right font-mono">{count}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
              <DialogFooter className="gap-2">
                {uploadedRestoreFile && !isReadOnly && (
                  <Button
                    variant="default"
                    className="bg-red-500 hover:bg-red-600 text-white"
                    onClick={() => {
                      setRestoreConfirmInput("")
                      setRestoreConfirmOpen(true)
                    }}
                  >
                    <RotateCcw className="h-4 w-4 mr-1" />
                    Восстановить
                  </Button>
                )}
                <Button variant="outline" onClick={() => setPreviewOpen(false)}>
                  Закрыть
                </Button>
              </DialogFooter>
            </div>
          ) : (
            <div className="py-8 text-center text-red-500">
              <AlertTriangle className="h-6 w-6 mx-auto mb-2" />
              Не удалось проанализировать бэкап
            </div>
          )}
        </DialogContent>
      </Dialog>

      {/* Success Dialog */}
      <Dialog open={successOpen} onOpenChange={setSuccessOpen}>
        <DialogContent className="max-w-sm text-center">
          <div className="flex flex-col items-center gap-4 py-4">
            <div className="rounded-full bg-green-100 p-4">
              <CheckCircle2 className="h-10 w-10 text-green-600" />
            </div>
            <div className="space-y-1">
              <DialogTitle className="text-xl">Восстановление завершено</DialogTitle>
              <DialogDescription className="text-base">
                База данных успешно восстановлена из резервной копии.
              </DialogDescription>
            </div>
          </div>
          <DialogFooter className="sm:justify-center">
            <Button onClick={() => window.location.reload()}>
              Перезагрузить страницу
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Restore Confirmation */}
      <AlertDialog open={restoreConfirmOpen} onOpenChange={setRestoreConfirmOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle className="text-red-600 flex items-center gap-2">
              <AlertTriangle className="h-5 w-5" />
              Подтверждение восстановления
            </AlertDialogTitle>
            <AlertDialogDescription className="space-y-2">
              <p>
                Восстановление уничтожит <strong>ВСЕ текущие данные</strong> в базе данных.
                После восстановления будут применены актуальные миграции.
              </p>
              <p className="text-red-600 font-medium">Эта операция необратима.</p>
              <div className="pt-2">
                <label className="text-sm text-muted-foreground">
                  Для подтверждения введите имя базы данных: <strong>{dbName}</strong>
                </label>
                <Input
                  type="text"
                  value={restoreConfirmInput}
                  onChange={(e) => setRestoreConfirmInput(e.target.value)}
                  className="mt-1"
                  placeholder="Имя базы данных"
                  autoFocus
                />
              </div>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Отмена</AlertDialogCancel>
            <AlertDialogAction
              onClick={(e) => {
                e.preventDefault()
                handleRestoreConfirm()
              }}
              disabled={restoreLoading || restoreConfirmInput !== dbName}
              className="bg-red-500 hover:bg-red-600"
            >
              {restoreLoading ? <Loader2 className="h-4 w-4 animate-spin mr-1" /> : null}
              Восстановить
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Delete Single Confirmation */}
      <AlertDialog open={deleteConfirmOpen} onOpenChange={setDeleteConfirmOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle className="text-red-600 flex items-center gap-2">
              <AlertTriangle className="h-5 w-5" />
              Удалить бэкап?
            </AlertDialogTitle>
            <AlertDialogDescription>
              Файл <strong>{deleteTarget}</strong> будет безвозвратно удалён.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel onClick={() => setDeleteTarget(null)}>Отмена</AlertDialogCancel>
            <AlertDialogAction
              onClick={(e) => {
                e.preventDefault()
                confirmDelete()
              }}
              className="bg-red-500 hover:bg-red-600"
            >
              Удалить
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Bulk Delete Confirmation */}
      <AlertDialog open={bulkDeleteConfirmOpen} onOpenChange={setBulkDeleteConfirmOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle className="text-red-600 flex items-center gap-2">
              <AlertTriangle className="h-5 w-5" />
              Массовое удаление
            </AlertDialogTitle>
            <AlertDialogDescription className="space-y-2">
              <p>Будет удалено <strong>{selectedFilenames.size}</strong> бэкапов:</p>
              <div className="max-h-[200px] overflow-y-auto border rounded-sm p-2 text-xs font-mono space-y-1">
                {Array.from(selectedFilenames).map((f) => (
                  <div key={f}>{f}</div>
                ))}
              </div>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Отмена</AlertDialogCancel>
            <AlertDialogAction
              onClick={(e) => {
                e.preventDefault()
                confirmBulkDelete()
              }}
              className="bg-red-500 hover:bg-red-600"
            >
              Удалить выбранные
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Delete Older Than Dialog */}
      <Dialog open={olderThanOpen} onOpenChange={setOlderThanOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle className="text-red-600 flex items-center gap-2">
              <AlertTriangle className="h-5 w-5" />
              Удалить старые бэкапы
            </DialogTitle>
            <DialogDescription>
              Укажите количество дней. Будут удалены все бэкапы старше указанной даты.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div className="flex gap-2">
              <Input
                type="number"
                min={0}
                placeholder="Количество дней"
                value={olderThanDays}
                onChange={(e) => setOlderThanDays(e.target.value)}
                className="flex-1"
              />
              <Button variant="outline" onClick={previewOlderThan} disabled={!olderThanDays}>
                Показать
              </Button>
            </div>
            {olderThanPreview.length > 0 && (
              <div className="space-y-2">
                <p className="text-sm text-muted-foreground">
                  Будет удалено <strong>{olderThanPreview.length}</strong> файлов:
                </p>
                <div className="max-h-[200px] overflow-y-auto border rounded-sm p-2 text-xs font-mono space-y-1">
                  {olderThanPreview.map((f) => (
                    <div key={f}>{f}</div>
                  ))}
                </div>
              </div>
            )}
            {olderThanPreview.length === 0 && olderThanDays && (
              <p className="text-sm text-muted-foreground">Нет бэкапов старше указанной даты.</p>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setOlderThanOpen(false)}>Отмена</Button>
            <Button
              variant="default"
              className="bg-red-500 hover:bg-red-600 text-white"
              disabled={olderThanPreview.length === 0}
              onClick={confirmOlderThanDelete}
            >
              Удалить
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Модальное окно настройки автоматического резервного копирования */}
      <Dialog open={configModalOpen} onOpenChange={setConfigModalOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Clock className="h-5 w-5 text-sky-600 dark:text-sky-400" />
              Настройка автоматического резервного копирования
            </DialogTitle>
            <DialogDescription>
              Ежедневное расписание сохранения базы данных и файлов по GFS стратегии.
            </DialogDescription>
          </DialogHeader>
          
          <div className="space-y-5 py-3 text-sm">
            {/* Настройки автозапуска и времени в одну строку */}
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 rounded-lg border p-4">
              <div className="flex items-center gap-3">
                <label htmlFor="modal-auto-enabled" className="relative inline-flex items-center cursor-pointer">
                  <input
                    type="checkbox"
                    id="modal-auto-enabled"
                    className="sr-only peer"
                    checked={autoEnabled}
                    onChange={(e) => setAutoEnabled(e.target.checked)}
                  />
                  <div className="w-11 h-6 bg-slate-200 peer-focus:outline-hidden rounded-full peer dark:bg-slate-700 peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:border-slate-300 after:border after:rounded-full after:h-5 after:w-5 after:transition-all dark:border-slate-600 peer-checked:bg-sky-600"></div>
                </label>
                <div className="space-y-0.5">
                  <label htmlFor="modal-auto-enabled" className="text-sm font-medium cursor-pointer">Автозапуск</label>
                  <p className="text-xs text-muted-foreground">По расписанию</p>
                </div>
              </div>

              <div className="flex flex-col items-end gap-1">
                <div className="flex items-center gap-2">
                  <label htmlFor="modal-time-of-day" className="text-xs font-medium text-muted-foreground whitespace-nowrap">
                    Время (UTC):
                  </label>
                  <Input
                    type="text"
                    id="modal-time-of-day"
                    placeholder="23:00"
                    value={timeOfDay}
                    disabled={!autoEnabled}
                    onChange={(e) => {
                      let val = e.target.value.replace(/[^0-9:]/g, "")
                      if (val.length === 2 && !val.includes(":") && val.length > timeOfDay.length) {
                        val = val + ":"
                      }
                      if (val.length > 5) {
                        val = val.slice(0, 5)
                      }
                      setTimeOfDay(val)
                    }}
                    className={cn("w-20 font-mono text-center h-9", !isValidTime && "border-red-500 focus-visible:ring-red-500")}
                  />
                </div>
                {!isValidTime && (
                  <span className="text-[10px] text-red-500 font-medium text-right max-w-[120px] leading-tight">
                    Неверный формат
                  </span>
                )}
              </div>
            </div>

            {/* Текст подсказки про запуск и GFS */}
            <div className="text-xs text-muted-foreground bg-muted/40 p-3 rounded-lg border border-border/80 space-y-2">
              <p>
                {isValidTime ? (
                  <>
                    Резервное копирование будет автоматически выполняться ежедневно в <strong>{mskTime} МСК ({timeOfDay} UTC)</strong> по GFS-стратегии.
                  </>
                ) : (
                  <span className="text-red-500 font-medium">
                    Укажите корректное время в формате ЧЧ:ММ для автоматического резервного копирования.
                  </span>
                )}
              </p>
              <p>
                Система автоматически ротирует резервные копии: сохраняются последние 7 ежедневных и 4 еженедельных бэкапа, ежемесячные копии хранятся бессрочно.
              </p>
            </div>
          </div>

          <DialogFooter className="gap-2">
            {configSaveSuccess && (
              <span className="text-xs text-emerald-600 dark:text-emerald-400 flex items-center gap-1 self-center mr-auto">
                <CheckCircle2 className="h-4 w-4" /> Сохранено
              </span>
            )}
            <Button variant="outline" onClick={() => setConfigModalOpen(false)}>
              Закрыть
            </Button>
            <Button
              onClick={handleSaveConfig}
              disabled={isSavingConfig || isConfigLoading || !isValidTime}
              className="gap-1.5"
            >
              {isSavingConfig ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <Save className="h-4 w-4" />
              )}
              Сохранить
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
