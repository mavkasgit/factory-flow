type GetAuditLogsQueryKeyParams = {
  limit?: number;
  offset?: number;
  status?: string | null;
  section_id?: number;
  search?: string | null;
  section_name?: string | null;
  product_sku?: string | null;
  action?: string | null;
  entity_type?: string | null;
  user_name?: string | null;
  sort?: string | null;
  date_from?: string | null;
  date_to?: string | null;
};

type StockTransactionsQueryKeyParams = {
  productId?: number;
  locationId?: number;
  limit?: number;
  offset?: number;
  search?: string;
  dateFrom?: string;
  dateTo?: string;
  sort?: string;
  reason?: string;
  from_location?: string;
  to_location?: string;
  quality_state?: string;
  comment?: string;
};

type StockBalancesQueryKeyParams = {
  locationId?: number;
  locationIds?: number[];
  search?: string;
  group_by?: "row" | "article";
  limit?: number;
  offset?: number;
  sort?: string;
  sku?: string;
  quantity?: string;
  quality?: string;
  location?: string;
  operations?: string;
};

type ExecutionRowsQueryKeyParams = {
  section_id?: number;
  limit?: number;
  offset?: number;
  search?: string;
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
};

type ExecutionColumnValuesQueryKeyParams = {
  column: string;
  search?: string;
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
  dimensions?: string;
};

type AllPlanPositionsQueryKeyParams = {
  limit?: number;
  offset?: number;
  search?: string;
  sort?: string;
  status?: string;
  validation_status?: string;
  source_sku?: string;
  source_name?: string;
  has_route?: string;
  has_errors?: string;
  has_warnings?: string;
  plan_position_id?: number;
};

/** Справочник значений колонки «Планирования» (#539). */
type AllPlanPositionsColumnValuesQueryKeyParams = {
  column: string;
  search?: string;
  status?: string;
  validation_status?: string;
  source_sku?: string;
  source_name?: string;
  has_route?: string;
  has_errors?: string;
  has_warnings?: string;
  dimensions?: string;
};

/** Справочник значений колонки остатков и ленты движений (#539). */
type StockBalanceColumnValuesQueryKeyParams = {
  column: string;
  product_id?: number;
  location_id?: number;
  location_ids?: number[];
  quality_state?: string;
  search?: string;
  sku?: string;
  quantity?: string;
  quality?: string;
  location?: string;
  operations?: string;
  group_by?: "row" | "article";
};

type StockTransactionColumnValuesQueryKeyParams = {
  column: string;
  product_id?: number;
  transfer_id?: number;
  task_id?: number;
  reason?: string;
  from_location?: string;
  to_location?: string;
  quality_state?: string;
  comment?: string;
  location_id?: number;
  compensating?: boolean;
  search?: string;
  date_from?: string;
  date_to?: string;
};

type UsersListQueryKeyParams = {
  limit?: number;
  offset?: number;
  search?: string;
  sort?: string;
  role?: string;
  is_active?: boolean;
  full_name?: string;
  email?: string;
  section?: string;
};

/** Справочник значений колонки сотрудников (#540). */
type EmployeeColumnValuesQueryKeyParams = {
  column: string;
  search?: string;
  department?: string;
  limit?: number;
};

/** Справочник значений колонки журнала аудита (#540). */
type AuditLogColumnValuesQueryKeyParams = {
  column: string;
  status?: string | null;
  section_id?: number | null;
  section_name?: string | null;
  product_sku?: string | null;
  action?: string | null;
  entity_type?: string | null;
  user_name?: string | null;
  search?: string | null;
  date_from?: string | null;
  date_to?: string | null;
  limit?: number;
};

/** Справочник значений колонки журнала действий (#541). */
type ActionColumnValuesQueryKeyParams = {
  column: string;
  action_type?: string | null;
  status?: string | null;
  limit?: number;
};

/** Справочник значений колонки списка резервных копий (#540). */
type BackupsColumnValuesQueryKeyParams = {
  column: string;
  search?: string;
  filename?: string;
  db_name?: string;
  comment?: string;
  backup_type?: string;
  size?: number;
  created_at?: string;
  limit?: number;
};

type SectionBoardQueryKeyParams = {
  date_from?: string;
  date_to?: string;
  status?: string;
  search?: string;
  product_sku?: string;
  sort?: string;
  limit?: number;
  offset?: number;
  singleSectionLockId?: number | null;
};

type SectionBoardColumnValuesQueryKeyParams = {
  column: string;
  date_from?: string;
  date_to?: string;
  status?: string;
  search?: string;
  product_sku?: string;
  dimensions?: string;
  limit?: number;
  singleSectionLockId?: number | null;
};

type ReadyToTransferQueryKeyParams = {
  limit?: number;
  offset?: number;
  search?: string;
  sort?: string;
  product_sku?: string;
  operation_name?: string;
  next_operation_name?: string;
  next_section_name?: string;
  task_id?: number;
  transferable_qty?: string;
};

/**
 * Единая фабрика query-ключей для TanStack Query.
 *
 * Использование:
 *   queryClient.invalidateQueries({ queryKey: queryKeys.sections.all() });
 *   queryClient.invalidateQueries({ queryKey: queryKeys.shopfloor.board(sectionId) });
 *
 * Преимущества:
 *   - опечатки ловятся компилятором;
 *   - при переименовании ключа — одна точка изменения;
 *   - неявная документация: какие домены и варианты ключей существуют.
 */

export const queryKeys = {
  sections: {
    all: () => ["sections"] as const,
    /** Справочник участков с параметрами экрана (поиск, сортировка). */
    list: (params?: Record<string, unknown>) => ["sections", "list", params ?? {}] as const,
  },
  operations: {
    all: () => ["operations"] as const,
  },
  operationGroups: {
    all: () => ["operation-groups"] as const,
    /** Группы операций одного участка: панель операций раскрывается по секции. */
    bySection: (sectionId: number) => ["operation-groups", "section", sectionId] as const,
  },
  spg: {
    all: () => ["spg"] as const,
    list: () => ["spgs"] as const,
    snapshot: (spgId: number) => ["spg-snapshot", spgId] as const,
    defects: (spgId: number) => ["spg-defects", spgId] as const,
    snapshotAll: () => ["spg-snapshot"] as const,
    defectsAll: () => ["spg-defects"] as const,
  },
  auditLogs: {
    list: (params?: GetAuditLogsQueryKeyParams) => ["auditLogs", params ?? {}] as const,
    /**
     * Справочник значений колонки журнала (#540). Живёт под тем же корнем:
     * инвалидация журнала накрывает и его.
     */
    columnValues: (params: AuditLogColumnValuesQueryKeyParams) =>
      ["auditLogs", "column-values", params] as const,
  },
  actions: {
    all: ["actions"] as const,
    list: (params?: Record<string, unknown>) => ["actions", params ?? {}] as const,
    tree: (actionId: number) => ["actions", "tree", actionId] as const,
    /**
     * Справочник значений колонки журнала действий (#541). Живёт под тем же
     * корнем: инвалидация журнала накрывает и его.
     */
    columnValues: (params: ActionColumnValuesQueryKeyParams) =>
      ["actions", "column-values", params] as const,
  },
  users: {
    list: (params?: UsersListQueryKeyParams) => ["users", "list", params ?? {}] as const,
  },
  employees: {
    list: (params?: { limit?: number; offset?: number; search?: string; sort?: string; department?: string }) =>
      ["employees", params ?? {}] as const,
    /**
     * Справочник значений колонки сотрудников (#540). Живёт под корнем
     * `employees`: инвалидация списка накрывает и его.
     */
    columnValues: (params: EmployeeColumnValuesQueryKeyParams) =>
      ["employees", "column-values", params] as const,
  },
  stock: {
    balances: (params?: StockBalancesQueryKeyParams) =>
      ["stock-balances", params ?? {}] as const,
    balancesAll: () => ["stock-balances"] as const,
    /**
     * Справочник значений колонки остатков (#539). Живёт под префиксом
     * `stock-balances`: инвалидация списка накрывает и его.
     */
    balanceColumnValues: (params: StockBalanceColumnValuesQueryKeyParams) =>
      ["stock-balances", "column-values", params] as const,
    transactions: (params?: StockTransactionsQueryKeyParams) =>
      ["stock-transactions", params ?? {}] as const,
    /** Справочник значений колонки ленты движений (#539). */
    transactionColumnValues: (params: StockTransactionColumnValuesQueryKeyParams) =>
      ["stock-transactions", "column-values", params] as const,
    productBalance: (productId: number) => ["stock-product-balance", productId] as const,
    remainderImportOperations: () => ["stock-remainder-import-operations"] as const,
    importBatches: () => ["stock-import-batches"] as const,
    importBatch: (batchId: number | null) =>
      ["stock-import-batch", batchId] as const,
  },
  shopfloor: {
    board: (sectionId: number, params?: SectionBoardQueryKeyParams) =>
      ["shopfloor-board", sectionId, params ?? {}] as const,
    /**
     * Справочник значений серверной колонки (#211). Живёт под префиксом
     * `shopfloor-board`, потому что меняется вместе с доской: любая
     * инвалидация `boardAll()` обновляет и его.
     */
    boardColumnValues: (sectionId: number, params: SectionBoardColumnValuesQueryKeyParams) =>
      ["shopfloor-board", "column-values", sectionId, params] as const,
    stats: (sectionId: number) => ["shopfloor-stats", sectionId] as const,
    incomingTransfers: (sectionId: number) => ["shopfloor-incoming-transfers", sectionId] as const,
    summary: () => ["shopfloor-sections-summary"] as const,
    /** Сводка экрана «Обзор»: открытые планы, загрузка участков, передачи. */
    overview: () => ["shopfloor-overview"] as const,
    boardAll: () => ["shopfloor-board"] as const,
    statsAll: () => ["shopfloor-stats"] as const,
    incomingTransfersAll: () => ["shopfloor-incoming-transfers"] as const,
  },
  dailyPlans: {
    all: () => ["shopfloor-daily-plans"] as const,
    list: (sectionId: number) => ["shopfloor-daily-plans", "list", sectionId] as const,
    composition: (planId: number) => ["shopfloor-daily-plans", "composition", planId] as const,
    compositionAll: () => ["shopfloor-daily-plans", "composition"] as const,
  },
  transfers: {
    ready: (
      spgId: number | null,
      params?: ReadyToTransferQueryKeyParams,
    ) => ["transfers-ready", spgId, params ?? {}] as const,
    readyAll: (params?: ReadyToTransferQueryKeyParams) =>
      ["transfers-ready", "all", params ?? {}] as const,
    history: (
      spgId: number | null,
      params?: {
        limit?: number;
        offset?: number;
        search?: string;
        status?: string;
        sort?: string;
        date_from?: string;
        date_to?: string;
        product_sku?: string;
        from_section_name?: string;
        to_section_name?: string;
      },
    ) => ["transfers-history", spgId, params ?? {}] as const,
    historyAll: (
      params?: {
        limit?: number;
        offset?: number;
        search?: string;
        status?: string;
        sort?: string;
        date_from?: string;
        date_to?: string;
        product_sku?: string;
        from_section_name?: string;
        to_section_name?: string;
      },
    ) => ["transfers-history", "all", params ?? {}] as const,
    /**
      * Превью отмены выдачи целиком (#282). Только чтение, поэтому ключ один
      * на номер: после самой отмены превью обязан пересчитаться (домен
      * `transfers` в матрице сброса).
      */
    issueCancelPreview: (issueNo: string) =>
      ["transfers-issue-cancel-preview", issueNo] as const,
    issueCancelPreviewAll: () => ["transfers-issue-cancel-preview"] as const,
  },
  plan: {
    allPositions: (params?: AllPlanPositionsQueryKeyParams) =>
      ["all-plan-positions", params ?? {}] as const,
    /**
     * Справочник значений колонки «Планирования» (#539). Живёт под префиксом
     * `all-plan-positions`: инвалидация списка накрывает и его.
     */
    allPositionsColumnValues: (
      params: AllPlanPositionsColumnValuesQueryKeyParams,
    ) => ["all-plan-positions", "column-values", params] as const,
    /** Флаг `include_hidden` в ключе, а не в URL: он меняет состав списка
        (ADR-0056), поэтому два варианта — два разных кэша. */
    allFiles: (includeHidden = false) => ["all-plan-files", includeHidden] as const,
    /** Корень ключа файлов импорта — для ИНВАЛИДАЦИИ: `allFiles(false)` и
        `allFiles(true)` — разные ключи, и префиксом одного из них другой не
        покрывается. Читать — только через `allFiles(flag)`. */
    allFilesRoot: () => ["all-plan-files"] as const,
    duplicates: (key?: string) => ["plan-duplicates-all", key ?? null] as const,
    preview: (planId: string | number) => ["plan-preview", planId] as const,
    positionDetail: (positionId: number) => ["plan-position-detail", positionId] as const,
    previewPage: (planId: string | number) => ["plan-preview-page", planId] as const,
    batchPreview: (batchId: string | number) => ["batch-preview", batchId] as const,
    forceDeletePreview: (planId: string | number, batchId: string | number) =>
      ["batch-force-delete-preview", planId, batchId] as const,
    forceDeletePreviewAll: () => ["batch-force-delete-preview"] as const,
    routeCheck: (planId: string | number, positionId: number) =>
      ["route-check", planId, positionId] as const,
    list: () => ["plan-list"] as const,
    previewAll: () => ["plan-preview"] as const,
    positionDetailAll: () => ["plan-position-detail"] as const,
  },
  execution: {
    rows: (params?: ExecutionRowsQueryKeyParams) =>
      ["production-planning-rows", params ?? {}] as const,
    /**
     * Справочник значений колонки попапера (#538). Префикс совпадает с
     * `rows`, поэтому инвалидация списка строк накрывает и его.
     */
    columnValues: (params: ExecutionColumnValuesQueryKeyParams) =>
      ["production-planning-rows", "column-values", params] as const,
    rowDetail: (positionId: number) => ["production-planning-row-detail", positionId] as const,
    /**
     * Предпросмотр подбора источника (#282): снятые галочки и количество —
     * часть ключа, потому что они меняют состав строк, а не только выборку.
     */
    issuePreview: (
      positionId: number,
      params?: { excluded_balance_ids?: number[]; release_quantity?: string | number | null },
    ) => ["production-planning-issue-preview", positionId, params ?? {}] as const,
    issuePreviewAll: () => ["production-planning-issue-preview"] as const,
    plans: () => ["plans"] as const,
    rowDetailAll: () => ["production-planning-row-detail"] as const,
  },
  routes: {
    all: () => ["routes"] as const,
    ruleProfiles: () => ["route-rule-profiles"] as const,
    selectionRules: () => ["route-selection-rules"] as const,
    seedPreview: () => ["seed-preview"] as const,
  },
  products: {
    all: () => ["products"] as const,
    /** Каталог артикулов с параметрами экрана (поиск, тип, сортировка). */
    list: (params?: Record<string, unknown>) => ["products", "list", params ?? {}] as const,
    pairs: (productId: number) => ["products", "pairs", productId] as const,
    /** Реестр внешних наименований 1С карточки (#528, ADR-0089). */
    sourceNames: (productId: number) => ["products", "source-names", productId] as const,
    /** Кандидаты сопоставления строки импорта по тексту источника (#527). */
    sourceNameSuggestions: (text: string) =>
      ["products", "source-name-suggestions", text] as const,
    routeStages: (productId: number) => ["products", "route-stages", productId] as const,
  },
  dimensions: {
    types: () => ["dimension-types"] as const,
    product: (productId: number) => ["product-dimensions", productId] as const,
  },
  rawMaterials: {
    all: () => ["raw-materials"] as const,
    list: (params?: Record<string, unknown>) => ["raw-materials", params ?? {}] as const,
  },
  importTemplates: {
    all: () => ["import-templates"] as const,
    list: (params?: Record<string, unknown>) => ["import-templates", "list", params ?? {}] as const,
    stats: () => ["import-templates-stats"] as const,
    versions: (id: number) => ["import-templates-versions", id] as const,
    activeVersion: (id: number) => ["import-templates-active-version", id] as const,
    modal: () => ["import-templates", "import-modal"] as const,
  },
  backups: {
    all: () => ["backups"] as const,
    list: (params?: Record<string, unknown>) => ["backups", "list", params ?? {}] as const,
    /**
     * Справочник значений колонки бэкапов (#540). Живёт под корнем
     * `backups`: инвалидация списка накрывает и его.
     */
    columnValues: (params: BackupsColumnValuesQueryKeyParams) =>
      ["backups", "column-values", params] as const,
    config: () => ["backup-config"] as const,
    job: (jobId: number) => ["backup-job", jobId] as const,
    jobs: () => ["backup-jobs"] as const,
    currentPreview: () => ["current-preview"] as const,
    previews: (id: number) => ["backup-previews", id] as const,
    previewsAll: () => ["backup-previews"] as const,
  },
};
