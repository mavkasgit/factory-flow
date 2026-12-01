import { useCallback, useMemo, useState } from "react";
import { useInRouterContext } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  AMENDABLE_ACTION_TYPES,
  getActionColumnValues,
  type ActionColumnValuesParams,
  type ActionStatus,
  type GetActionsParams,
  type JournalAction,
} from "@/shared/api/actions";
import { invalidateAfter } from "@/shared/api/cacheInvalidation";
import { queryKeys } from "@/shared/api/queryKeys";
import {
  BackButton,
  Badge,
  buildActiveFilterSummary,
  DATA_TABLE_STYLES,
  DataTableColumnHeader,
  FiltersPanel,
  JournalTabs,
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
  TableCornerResetCell,
  TableCornerResetHeader,
  TablePaginationFooter,
  TABLE_ROW_DENSE,
  type FiltersPanelField,
} from "@/shared/ui";
import { useColumnValues } from "@/shared/hooks/useColumnValues";
import { useFilterableTable } from "@/shared/hooks/useFilterableTable";
import { usePaginatedTableQuery } from "@/shared/hooks/usePaginatedTableQuery";
import { buildColumnApiParams } from "@/shared/lib/columnSpecs";
import { getAriaSort } from "@/shared/lib/multiSort";
import { ROW_TONE_STRIPE, ROW_TONE_TEXT, rowToneFill } from "@/shared/lib/rowTones";
import { fmtServerQty } from "@/shared/lib/quantityFormat";
import { cn } from "@/shared/utils/cn";
import { useActionsList } from "../hooks/useActions";
import { JournalRowOperations } from "../components/JournalRowOperations";
import {
  ACTION_COLUMN_VALUE_FIELD,
  actionColumns,
  actionTypeLabel,
  getActionTone,
  statusBadge,
  statusLabel,
  type ActionField,
} from "../lib/actionColumns";
import { buildActionSortParam } from "../lib/actionSortMapping";

/**
 * Значения фильтра статуса: сервер их понимает все четыре, а страница не
 * должна показывать оператору только те, что попались на текущей странице.
 */
const ALL_STATUSES = ["active", "reversed", "amended", "purged"] as const;

/** Потолок справочника: тот же `le=1000` у ручки (#541). */
const ACTION_COLUMN_VALUES_LIMIT = 1000;

function formatDateTime(value: string | null) {
  if (!value) return "—";
  const d = new Date(value);
  if (isNaN(d.getTime())) return value;
  return d.toLocaleString("ru-RU");
}

/**
 * Параметры запроса по отфильтрованным колонкам — из описания колонок, а не
 * перечислением: пока здесь стояло два имени колонок строкой, третья потребовала
 * бы правки этого кода.
 */
function buildActionsApiParams(
  columnFilters: Partial<Record<ActionField, Set<string>>>,
  columnSearchQueries: Partial<Record<ActionField, string>>,
): Pick<GetActionsParams, "action_type" | "status"> {
  const params = buildColumnApiParams(columnFilters, columnSearchQueries, actionColumns);
  return {
    action_type: params.action_type ?? null,
    status: (params.status as ActionStatus | undefined) ?? null,
  };
}

export function ActionsJournalPage() {
  const {
    bindColumn,
    columnFilters,
    columnSearchQueries,
    debouncedColumnSearchQueries,
    sortConfigs,
    handleSort,
    onColumnFilterChange,
    resetAll,
    hasActiveFilters,
  } = useFilterableTable<ActionField>();

  const { page, setPage, limit, setLimit, limitOptions, getTotalPages, getRangeLabel } =
    usePaginatedTableQuery({
      // Смена колонок и сортировки — другой набор строк: страница возвращается
      // на первую, иначе оператор оказывается на «третьей странице» чужого
      // порядка.
      resetPageDeps: [debouncedColumnSearchQueries, columnFilters, sortConfigs],
    });
  const queryClient = useQueryClient();
  // `BackButton` зовёт `useNavigate`, который вне контекста роутера бросает
  // инвариант: в unit-тестах страницы роутера нет, а проверять там нечего.
  const inRouter = useInRouterContext();

  const { data, isLoading } = useActionsList({
    page,
    page_size: limit,
    ...buildActionsApiParams(columnFilters, debouncedColumnSearchQueries),
    // Сортировка уходит строкой `?sort=` (ADR-0034, #541). Пустой набор не
    // даёт параметра: серверный дефолт остаётся прежним `id:desc`. Сеять
    // дефолт в состояние нельзя — первый клик по другой колонке добавил бы её
    // вторым приоритетом к уникальному `id`, и порядок бы не изменился.
    sort: buildActionSortParam(sortConfigs),
  });

  const items = data?.items ?? [];
  const total = data?.total ?? 0;

  // Справочник значений колонки (#541): запрос уходит по открытию попапера, а
  // не с загрузки страницы. Фильтр самой колонки снимается — иначе список
  // схлопнулся бы к выбранному значению; соседний фильтр действует.
  const [openColumnField, setOpenColumnField] = useState<ActionField | null>(null);

  const columnValuesParams = useMemo<ActionColumnValuesParams | null>(() => {
    if (!openColumnField) return null;
    const column = ACTION_COLUMN_VALUE_FIELD[openColumnField];
    if (!column) return null;
    const filters = { ...columnFilters };
    const searches = { ...debouncedColumnSearchQueries };
    delete filters[openColumnField];
    delete searches[openColumnField];
    // Только реально выставленные параметры: `null` в объекте уехал бы в
    // строку запроса как фильтр по несуществующему значению.
    const apiParams = buildColumnApiParams(filters, searches, actionColumns);
    return {
      ...(apiParams.action_type !== undefined
        ? { action_type: apiParams.action_type }
        : {}),
      ...(apiParams.status !== undefined
        ? { status: apiParams.status as ActionStatus }
        : {}),
      column,
      limit: ACTION_COLUMN_VALUES_LIMIT,
    };
  }, [openColumnField, columnFilters, debouncedColumnSearchQueries]);

  const { data: openColumnValues, isFetching: isColumnValuesLoading } = useColumnValues({
    queryKey: queryKeys.actions.columnValues(columnValuesParams ?? { column: "status" }),
    queryFn: () => {
      if (!columnValuesParams) {
        throw new Error("Справочник запрошен без открытой колонки");
      }
      return getActionColumnValues(columnValuesParams);
    },
    enabled: columnValuesParams !== null,
  });

  const handleColumnOpenChange = useCallback((field: ActionField, open: boolean) => {
    if (!ACTION_COLUMN_VALUE_FIELD[field]) return;
    setOpenColumnField((current) => (open ? field : current === field ? null : current));
  }, []);

  const columnValuesByField = useMemo<Partial<Record<ActionField, string[]>>>(
    () =>
      openColumnField && openColumnValues
        ? { [openColumnField]: openColumnValues.values }
        : {},
    [openColumnField, openColumnValues],
  );

  const columnValuesTotalByField = useMemo<
    Partial<Record<ActionField, number>>
  >(
    () =>
      openColumnField && openColumnValues
        ? { [openColumnField]: openColumnValues.total }
        : {},
    [openColumnField, openColumnValues],
  );

  const columnValuesLoadingByField = useMemo<
    Partial<Record<ActionField, boolean>>
  >(
    () =>
      openColumnField && isColumnValuesLoading
        ? { [openColumnField]: true }
        : {},
    [openColumnField, isColumnValuesLoading],
  );

  const refresh = () => {
    // Домен `actions` покрывает и список журнала, и деревья цепочки —
    // точечный сброс ключа дерева не нужен.
    void invalidateAfter(queryClient, "actionReversed");
  };

  // Известные типы действий: текущая страница + базовый набор. Страница журнала
  // показывает все четыре статуса, а не только попавшиеся в выборку: иначе
  // фильтр предлагал бы оператору пустой список на второй странице.
  const knownTypes = useMemo(
    () =>
      Array.from(
        new Set([
          ...AMENDABLE_ACTION_TYPES,
          ...items.map((i: JournalAction) => i.action_type),
        ]),
      ).sort(),
    [items],
  );

  /**
   * Один выбор — один набор: панель пишет в то же состояние, что и попаперы
   * шапки, поэтому «тип действия» из панели и из шапки не могут разойтись, а
   * угол сброса в шапке гасит оба сразу.
   */
  const setSingleFilter = (field: ActionField) => (value: string) =>
    onColumnFilterChange(field, value === "all" ? new Set() : new Set([value]));

  const typeFilterValue = [...(columnFilters.actionType ?? new Set())][0] ?? "all";
  const statusFilterValue = [...(columnFilters.status ?? new Set())][0] ?? "all";

  const filterFields: FiltersPanelField[] = [
    {
      // `FiltersPanel` не умеет `data-testid` в поле `select`, а на этом экране
      // их держат тесты: узел собственного `Select` в общем ряду панели.
      kind: "custom",
      key: "type",
      layoutSpan: "min-w-[200px] shrink-0",
      node: (
        <Select value={typeFilterValue} onValueChange={setSingleFilter("actionType")}>
          <SelectTrigger className="h-9 w-full" data-testid="filter-type">
            <SelectValue placeholder="Тип действия" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">Все типы</SelectItem>
            {knownTypes.map((t) => (
              <SelectItem key={t} value={t}>
                {actionTypeLabel(t)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      ),
    },
    {
      kind: "custom",
      key: "status",
      layoutSpan: "min-w-[180px] shrink-0",
      node: (
        <Select value={statusFilterValue} onValueChange={setSingleFilter("status")}>
          <SelectTrigger className="h-9 w-full" data-testid="filter-status">
            <SelectValue placeholder="Статус" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">Все статусы</SelectItem>
            {ALL_STATUSES.map((s) => (
              <SelectItem key={s} value={s}>
                {statusLabel(s)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      ),
    },
  ];

  const activeSummary = buildActiveFilterSummary("", 0, {
    columnFilters,
    columnSearchQueries,
    columnLabels: { actionType: "Действие", status: "Статус" },
  });

  const headerCellClass = cn(
    DATA_TABLE_STYLES.headerRow,
    DATA_TABLE_STYLES.headerCell,
    TABLE_ROW_DENSE.headerCell,
  );

  // Значения попаперов приходят с сервера по всей выборке (#541): значение с
  // соседней страницы иначе выглядело бы несуществующим. `knownTypes` выше
  // остаётся источником для выпадающего списка панели, а не попапера.
  return (
    <div className="space-y-6" data-testid="actions-journal-page">
      <header className="page-header">
        <div className="flex items-start gap-2">
          {inRouter && <BackButton to="/audit-logs" title="К журналу действий" />}
          <div>
            <h1 className="page-title">Отмена действий</h1>
            <p className="page-subtitle">Журнал обратимых операций (ADR-0019)</p>
            <div className="mt-3">
              <JournalTabs />
            </div>
          </div>
        </div>
      </header>

      <FiltersPanel
        compact
        fields={filterFields}
        onReset={resetAll}
        hasActiveFilters={hasActiveFilters}
        activeSummary={activeSummary}
      />

      <div className={DATA_TABLE_STYLES.container}>
        <table className="w-full border-separate border-spacing-0 text-sm">
          <thead>
            <tr>
              {actionColumns.map((column) => (
                <th
                  key={column.id}
                  className={cn(headerCellClass, column.headerClassName)}
                  aria-sort={
                    column.sortField ? getAriaSort(sortConfigs, column.sortField) : undefined
                  }
                >
                  <DataTableColumnHeader
                    column={column}
                    bindColumn={bindColumn}
                    values={
                      column.filterField
                        ? columnValuesByField[column.filterField]
                        : undefined
                    }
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
              <TableCornerResetHeader
                hasActiveFilters={hasActiveFilters}
                onReset={resetAll}
                dataTableHeader
              />
            </tr>
          </thead>
          <tbody>
            {isLoading && items.length === 0 ? (
              <tr>
                <td
                  colSpan={actionColumns.length + 1}
                  className={cn(TABLE_ROW_DENSE.cell, "py-6 text-center text-sm text-muted-foreground")}
                >
                  Загрузка…
                </td>
              </tr>
            ) : items.length === 0 ? (
              <tr>
                <td
                  colSpan={actionColumns.length + 1}
                  className={cn(TABLE_ROW_DENSE.cell, "py-6 text-center text-sm text-muted-foreground")}
                >
                  Действия не найдены
                </td>
              </tr>
            ) : (
              items.map((action: JournalAction) => {
                const tone = getActionTone(action.status);
                const badge = statusBadge(action.status);
                return (
                  <tr
                    key={action.id}
                    data-testid={`action-row-${action.id}`}
                    style={{ height: TABLE_ROW_DENSE.rowHeightPx }}
                    className={cn(rowToneFill(tone), ROW_TONE_TEXT[tone], "transition-colors")}
                  >
                    <td className={cn(TABLE_ROW_DENSE.cell, ROW_TONE_STRIPE[tone], "font-mono text-xs")}>
                      {action.id}
                    </td>
                    <td className={cn(TABLE_ROW_DENSE.cell, "font-medium")}>
                      {actionTypeLabel(action.action_type)}
                    </td>
                    <td className={cn(TABLE_ROW_DENSE.cell, "font-mono text-xs text-muted-foreground")}>
                      {/* #282: передача в журнале была строкой «Передача» без цифр и
                          без группировки выдач. Сервер дополняет строку `transfer_send`
                          количеством, номером передачи и номером выдачи — печатаем
                          серверное количество через общий форматтер, своих чисел тут
                          нет. */}
                      <div>{action.ref_id != null ? `#${action.ref_id}` : "—"}</div>
                      {(action.transfer_no || action.issue_no || action.quantity != null) && (
                        <div className="mt-0.5 space-y-0.5 text-[10px] leading-tight">
                          {action.transfer_no ? (
                            <div data-testid={`action-transfer-no-${action.id}`}>
                              № {action.transfer_no}
                            </div>
                          ) : null}
                          {action.quantity != null ? (
                            <div data-testid={`action-quantity-${action.id}`}>
                              {fmtServerQty(action.quantity)} шт.
                            </div>
                          ) : null}
                          {action.issue_no ? (
                            <div data-testid={`action-issue-no-${action.id}`}>
                              выдача {action.issue_no}
                            </div>
                          ) : null}
                        </div>
                      )}
                    </td>
                    <td className={cn(TABLE_ROW_DENSE.cell, "text-xs")}>
                      {action.actor ?? "—"}
                    </td>
                    <td className={TABLE_ROW_DENSE.cell}>
                      <Badge className={TABLE_ROW_DENSE.badge} variant={badge.variant}>
                        {badge.label}
                      </Badge>
                    </td>
                    <td
                      className={cn(
                        TABLE_ROW_DENSE.cell,
                        "whitespace-nowrap text-xs text-muted-foreground",
                      )}
                    >
                      {formatDateTime(action.created_at)}
                    </td>
                    <td className={cn(TABLE_ROW_DENSE.cell, "text-right")}>
                      <JournalRowOperations action={action} onChanged={refresh} />
                    </td>
                    <TableCornerResetCell />
                  </tr>
                );
              })
            )}
          </tbody>
        </table>

        <TablePaginationFooter
          page={page}
          totalPages={getTotalPages(total)}
          total={total}
          shownCount={items.length}
          limit={limit}
          limitOptions={[...limitOptions]}
          onPageChange={setPage}
          onLimitChange={setLimit}
          rangeLabel={getRangeLabel(items.length, total)}
        />
      </div>
    </div>
  );
}
