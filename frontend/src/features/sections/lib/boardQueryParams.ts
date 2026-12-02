import { buildTypedColumnApiParams } from "@/shared/lib/columnSpecs";
import { boardColumns } from "./boardColumns";
import { buildSortParam } from "@/shared/lib/sortQueryParam";
import type { SortConfig } from "@/shared/hooks/useTableQueryEngine";
import type {
  SectionBoardColumnValuesParams,
  SectionBoardQueryParams,
  SectionBoardTask,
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
 * Серверные параметры фильтра по количествам (#547). Имена — те же, что у
 * полей сортировки доски: одна величина — одно имя. «Остаток» называется
 * `remaining`, а не `remaining_qty`, иначе у него было бы два серверных имени.
 */
export const BOARD_QTY_API_PARAMS = [
  "planned_qty",
  "issued_qty",
  "completed_qty",
  "rejected_qty",
  "transferred_qty",
  "remaining",
] as const;

export type BoardQtyApiParam = (typeof BOARD_QTY_API_PARAMS)[number];

/** Поля доски, чьи значения приходят из серверного справочника (#211). */
export type BoardServerValueField =
  | "productSku"
  | "dimensions"
  | "plannedQty"
  | "issuedQty"
  | "completedQty"
  | "rejectedQty"
  | "transferredQty"
  | "remainingQty";

/**
 * Параметры фильтров колонок для запроса доски. Собираются общим сборщиком
 * по описанию колонок: перечисления полей здесь нет, поэтому новая
 * серверная колонка не требует правки этого файла, а колонка, помеченная
 * `clientOnly`, в запрос не попадает сама.
 *
 * Количества объявили `paramKind: "number"` (#547): значение приходит из
 * попавера строкой, а контракт запроса — число, поэтому сборщик —
 * типизированный. Род значения приводит он, а не экран.
 */
export function buildBoardColumnApiParams(
  columnFilters: Partial<Record<TaskSortField, Set<string>>>,
  columnSearchQueries: Partial<Record<TaskSortField, string>>,
): Pick<SectionBoardQueryParams, "product_sku" | "dimensions" | BoardQtyApiParam> {
  return buildTypedColumnApiParams<
    TaskSortField,
    SectionBoardQueryParams,
    TaskSortField,
    SectionBoardTask
  >(columnFilters, columnSearchQueries, boardColumns);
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
}): Pick<
  SectionBoardQueryParams,
  "search" | "product_sku" | "dimensions" | BoardQtyApiParam | "sort"
> {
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
 * совпадает с доменом фильтра: «Артикул», «Размер» и шесть количеств (#547).
 * У количеств домен — вся выборка под фильтрами, а не страница: попавер
 * обещает значение, которое предикат больше не применяет.
 */
export const BOARD_SERVER_VALUE_FIELDS: readonly BoardServerValueField[] = [
  "productSku",
  "dimensions",
  "plannedQty",
  "issuedQty",
  "completedQty",
  "rejectedQty",
  "transferredQty",
  "remainingQty",
];

/** Сколько значений справочника запрашивать: срез сверху, признак — `truncated`. */
export const BOARD_COLUMN_VALUES_LIMIT = 1000;

/**
 * Параметры запроса справочника значений колонки: те же фильтры, что у доски
 * (окно дат, поиск, фильтры колонок, количества), но без её сортировки и
 * пагинации — справочник не зависит от страницы. Фильтр самой колонки уходит
 * на сервер и отбрасывается там: список не должен схлопываться к выбранному
 * значению.
 */
export function buildBoardColumnValuesParams(opts: {
  column: string;
  filters: Pick<
    SectionBoardQueryParams,
    | "date_from"
    | "date_to"
    | "status"
    | "search"
    | "product_sku"
    | "dimensions"
    | BoardQtyApiParam
  >;
  limit?: number;
}): SectionBoardColumnValuesParams {
  const {
    date_from,
    date_to,
    status,
    search,
    product_sku,
    dimensions,
    planned_qty,
    issued_qty,
    completed_qty,
    rejected_qty,
    transferred_qty,
    remaining,
  } = opts.filters;
  return {
    column: opts.column,
    date_from,
    date_to,
    status,
    search,
    product_sku,
    dimensions,
    ...(planned_qty !== undefined ? { planned_qty } : {}),
    ...(issued_qty !== undefined ? { issued_qty } : {}),
    ...(completed_qty !== undefined ? { completed_qty } : {}),
    ...(rejected_qty !== undefined ? { rejected_qty } : {}),
    ...(transferred_qty !== undefined ? { transferred_qty } : {}),
    ...(remaining !== undefined ? { remaining } : {}),
    limit: opts.limit ?? BOARD_COLUMN_VALUES_LIMIT,
  };
}