import { buildColumnApiParams } from "@/shared/lib/columnSpecs";
import { boardColumns } from "./boardColumns";
import { buildSortParam } from "@/shared/lib/sortQueryParam";
import type { SortConfig } from "@/shared/hooks/useTableQueryEngine";
import type {
  SectionBoardColumnValuesParams,
  SectionBoardQueryParams,
} from "@/shared/api/shopfloor";

export type TaskSortField =
  | "sequence"
  | "productSku"
  | "dimensions"
  | "plannedQty"
  | "issuedQty"
  | "completedQty"
  | "transferredQty"
  | "rejectedQty"
  | "remainingQty"
  | "status";

/**
 * Колонки доски, сортируемые сервером, и их поля в ORDER BY бэкенда
 * (`shopfloor/sections/{id}/board`).
 *
 * Числовые колонки сортируются по кэшу строки плана (`SectionPlanLine.cached_*`),
 * которым сервер уже владеет, — по всей выборке, а не по загруженной странице.
 * «План» — `WorkTask.planned_quantity`: это собственное количество задания.
 * Остаток называется `remaining` (дефолт доски), поэтому не `remaining_qty`.
 */
export const TASK_SORT_FIELD_TO_API = {
  sequence: "sequence",
  productSku: "product_sku",
  status: "status",
  dimensions: "dimensions",
  plannedQty: "planned_qty",
  issuedQty: "issued_qty",
  completedQty: "completed_qty",
  transferredQty: "transferred_qty",
  rejectedQty: "rejected_qty",
  remainingQty: "remaining",
} as const;

export type TaskServerSortApiField = (typeof TASK_SORT_FIELD_TO_API)[keyof typeof TASK_SORT_FIELD_TO_API];

/**
 * Поле колонки → поле, принимаемое API. `undefined` — сервер эту колонку
 * не сортирует, отправлять сортировку по ней нельзя.
 */
export function mapTaskSortFieldToApi(field: TaskSortField): TaskServerSortApiField | undefined {
  return (TASK_SORT_FIELD_TO_API as Partial<Record<TaskSortField, TaskServerSortApiField>>)[field];
}

export function isServerSortField(field: TaskSortField): boolean {
  return mapTaskSortFieldToApi(field) !== undefined;
}

/**
 * Параметры фильтров колонок для запроса доски. Собираются общим сборщиком
 * по описанию колонок: перечисления полей здесь нет, поэтому новая
 * серверная колонка не требует правки этого файла, а колонка, помеченная
 * `clientOnly`, в запрос не попадает сама.
 */
export function buildBoardColumnApiParams(
  columnFilters: Partial<Record<TaskSortField, Set<string>>>,
  columnSearchQueries: Partial<Record<TaskSortField, string>>,
): Pick<SectionBoardQueryParams, "product_sku" | "dimensions"> {
  const params = buildColumnApiParams(columnFilters, columnSearchQueries, boardColumns);
  return {
    ...(params.product_sku !== undefined ? { product_sku: params.product_sku } : {}),
    ...(params.dimensions !== undefined ? { dimensions: params.dimensions } : {}),
  };
}

/**
 * Параметры доски, которые уходят на сервер. Сортировка собирается в одну
 * строку `sort` по всем выбранным приоритетам. Числовые колонки сортирует
 * сервер по кэшу строки плана — их порядок приходит уже готовым, клиент
 * массив не переставляет. Если приоритетов нет, `sort` не уходит вовсе и
 * действует дефолт сервера — подменять его чужим полем нельзя.
 */
export function buildBoardServerQueryParams(opts: {
  search?: string;
  columnFilters: Partial<Record<TaskSortField, Set<string>>>;
  columnSearchQueries: Partial<Record<TaskSortField, string>>;
  sortConfigs: SortConfig<TaskSortField>[];
}): Pick<SectionBoardQueryParams, "search" | "product_sku" | "dimensions" | "sort"> {
  const { search, columnFilters, columnSearchQueries, sortConfigs } = opts;
  const columnParams = buildBoardColumnApiParams(columnFilters, columnSearchQueries);

  return {
    search: search?.trim() || undefined,
    ...columnParams,
    sort: buildSortParam(sortConfigs, mapTaskSortFieldToApi),
  };
}

/**
 * Колонки доски, значения которых берутся из серверного справочника (#211).
 *
 * Здесь только фильтруемые сервером колонки, у которых домен значения
 * совпадает с доменом фильтра: «Артикул» и «Размер» (габарит задания,
 * `WorkTask.dimensions`). Заводить справочник для клиентских колонок незачем:
 * их значения экран фильтрует сам по загруженным строкам (ADR-0044).
 */
export const BOARD_SERVER_VALUE_FIELDS: readonly TaskSortField[] = ["productSku", "dimensions"];

/** Сколько значений справочника запрашивать: срез сверху, признак — `truncated`. */
export const BOARD_COLUMN_VALUES_LIMIT = 1000;

/**
 * Параметры запроса справочника значений колонки: те же фильтры, что у доски
 * (окно дат, поиск, фильтры колонок), но без её сортировки и пагинации —
 * справочник не зависит от страницы. Фильтр самой колонки уходит на сервер и
 * отбрасывается там: список не должен схлопываться к выбранному значению.
 */
export function buildBoardColumnValuesParams(opts: {
  column: string;
  filters: Pick<
    SectionBoardQueryParams,
    "date_from" | "date_to" | "status" | "search" | "product_sku" | "dimensions"
  >;
  limit?: number;
}): SectionBoardColumnValuesParams {
  const { date_from, date_to, status, search, product_sku, dimensions } = opts.filters;
  return {
    column: opts.column,
    date_from,
    date_to,
    status,
    search,
    product_sku,
    dimensions,
    limit: opts.limit ?? BOARD_COLUMN_VALUES_LIMIT,
  };
}