/**
 * Описание колонок плана позиций — единственное место, где объявляется, что
 * это за колонка, как она фильтруется, сортируется и каким параметром уезжает
 * в запрос (#198, ADR-0038).
 *
 * Пока семантика жила в разметке шапки и в `buildPlanColumnApiParams`, а между
 * ними — ручной вызов по имени поля «Размер», — выбор габарита доходил до
 * сборщика параметров и там терялся: страница перечисляла поля запроса руками
 * и `dimensions` среди них не было. Фильтр был виден и не работал.
 */
import { formatDimensionsFilterValue, formatDimensionsLabel } from "@/shared/api/stock";
import type { AllPlanPositionsColumnValueField, PlanPositionOut } from "@/shared/api/productionPlans";
import type { ColumnSpec } from "@/shared/lib/columnSpecs";

import type { PlanSortField } from "./plan-labels";
import { positionWarnings } from "@/shared/lib/planWarnings";

/**
 * Все колонки плана фильтруемые, в том числе клиентские: `filterField`
 * обязателен, чтобы шапка не «забывала» колонку при перечислении.
 *
 * `width` — ширина колонки в `<colgroup>`. Пока ширины жили в общем для всех
 * строк шаблоне CSS-grid (`gridTemplates.ts`), каждая строка была своим
 * grid-контейнером, и трек `auto` («Артикул») сжимался по своему содержимому:
 * на узком экране он получал 115px при содержимом 133px, и «Кол-во» наезжала
 * на «Артикул» — оператор читал чужое число как своё. Ширина колонки
 * объявляется здесь, одна на колонку, и применяется к шапке и строкам из
 * одного описания.
 */
export type PlanColumn = ColumnSpec<PlanSortField, PlanSortField, PlanPositionOut> & {
  id: string;
  label: string;
  filterField: PlanSortField;
  /**
   * Ширина в CSS. `minmax()` в `<col>` не работает (колонка схлопывается до
   * нуля), поэтому доли остатка задаются `fr`, а остальные — в пикселях.
   */
  width: string;
  /**
   * Поле колонки на ручке справочника значений (#539). Объявлено только у
   * колонок, чьё значение сервер считает по всей выборке; у `clientOnly`
   * («Id», «Строка», «Кол-во») его нет — там список из загруженной страницы.
   */
  serverValueField?: AllPlanPositionsColumnValueField;
};

/**
 * Номер строки источника — минимум из `source_row_numbers` (#322: раньше его
 * считали в двух местах страницы, и колонка «Строка» могла показать одно,
 * а фильтр — другое).
 */
function sourceRowNumber(row: PlanPositionOut): number {
  const numbers = Array.isArray(row.source_row_numbers)
    ? row.source_row_numbers.filter((value): value is number => typeof value === "number")
    : [];
  return numbers.length > 0 ? Math.min(...numbers) : (row.source_row_number ?? 0);
}

/** «Не назначен» и пустое значение — разные вещи, и «—» сервер не понимает. */
const toYesNo = (empty: string) => (value: string) =>
  value === "" ? undefined : value === empty ? "no" : "yes";

export const planColumns: PlanColumn[] = [
  { id: "id", label: "Id", filterField: "id", sortField: "id", clientOnly: true, width: "64px", cellValue: (row) => String(row.id) },
  { id: "rowNum", label: "Строка", filterField: "rowNum", sortField: "rowNum", clientOnly: true, width: "72px", cellValue: (row) => String(sourceRowNumber(row)) },
  { id: "sku", label: "Артикул", filterField: "sku", sortField: "sku", apiParam: "source_sku", serverValueField: "source_sku", width: "200px", cellValue: (row) => row.source_sku },
  { id: "qty", label: "Кол-во", filterField: "qty", sortField: "qty", clientOnly: true, width: "160px", cellValue: (row) => String(Number(row.quantity || 0)) },
  {
    id: "dimensions",
    label: "Размер",
    filterField: "dimensions",
    sortField: "dimensions",
    // Оператор выбирает габарит из списка, а не ищет подстроку в подписи.
    exactMatch: true,
    valueLabel: formatDimensionsFilterValue,
    serverValueField: "dimensions",
    // Раскрой печатается в несколько строк (вход, стрелка, каждый распил), и
    // это осознанный перенос, а не обрезок: резать список распилов нельзя.
    width: "120px",
    // Значение колонки — сериализованный габарит: он же уезжает параметром
    // запроса и он же лежит в списке попапера. Подпись для показа считает
    // ячейка (`formatDimensionsLabel`), а не фильтр.
    cellValue: (row) => JSON.stringify(row.dimensions ?? null),
    sortValues: (a, b) => formatDimensionsFilterValue(a).localeCompare(formatDimensionsFilterValue(b), "ru"),
  },
  { id: "name", label: "Наименование", filterField: "name", sortField: "name", apiParam: "source_name", serverValueField: "source_name", width: "320px", cellValue: (row) => row.source_name ?? "", skipEmptyValues: true },
  {
    id: "route",
    label: "Маршрут",
    filterField: "route",
    // Сортировка — по имени маршрута (серверный join к ProductionRoute,
    // #544). Позиции без маршрута уезжают в конец в любом направлении.
    sortField: "route",
    apiParam: "has_route",
    mapValue: toYesNo("Не назначен"),
    serverValueField: "route",
    width: "260px",
    cellValue: (row) => row.route_name ?? "Не назначен",
    // Фильтр у этой колонки двойной. Сервер понимает только «назначен или
    // нет» (`has_route`), а конкретный маршрут он не фильтрует: значение
    // «Упаковка» превратилось бы в `has_route=yes` и выбрало бы все строки с
    // любым маршрутом. Поэтому конкретный маршрут страница сужает у себя,
    // а в запрос уходит только «назначен/не назначен». Проверка «уходит ли
    // этот фильтр на клиент» живёт здесь, `isRouteFilterClientSide`, а не в
    // странице: колонка одна, и её семантика не должна расходиться по двум
    // файлам.
  },
  {
    id: "errors",
    label: "Ошибки",
    filterField: "errors",
    sortField: "errors",
    apiParam: "has_errors",
    mapValue: toYesNo("0"),
    serverValueField: "errors",
    width: "220px",
    cellValue: (row) => String(row.errors?.length ?? 0),
  },
  {
    id: "warnings",
    label: "Предупреждения",
    filterField: "warnings",
    // Сортировка — по числу предупреждений: серверное поле `warnings` считает
    // ту же колонку позиции, что и фильтр `has_warnings` (#544).
    sortField: "warnings",
    apiParam: "has_warnings",
    mapValue: toYesNo("0"),
    serverValueField: "warnings",
    width: "180px",
    // Счётчик берётся из персистированных предупреждений позиции (#328):
    // это единственный источник, legacy-фолбэка на PlanChangeItem нет (#334),
    // и фильтр `has_warnings` сервер считает по той же колонке.
    cellValue: (row) => String(positionWarnings(row).length),
  },
];

/**
 * Ширина колонки «Действия» — кнопки «Утвердить» и «Удалить» рядом, они не
 * переносятся (ADR-0049: текст не переносится и не обрезается).
 */
export const PLAN_ACTIONS_COLUMN_WIDTH = "180px";

/**
 * Минимальная ширина таблицы плана: сумма всех колонок, включая «Действия» и
 * уголок сброса. Ниже неё таблица не сжимается, а прокручивается по
 * горизонтали — иначе колонки опять начнут сжиматься и наезжать друг на друга.
 */
export const PLAN_TABLE_MIN_WIDTH = 1516;

/** Подпись колонки для счётчика активных фильтров берётся отсюда же. */
export const planColumnLabels: Record<string, string> = Object.fromEntries(
  planColumns.map((column) => [column.filterField, column.label]),
);

/**
 * Колонки плана, которые страница сужает у себя: сервер фильтрует их не
 * умеет. Берётся из описания, а не перечисляется в странице — иначе
 * переименование колонки ломало бы фильтрацию молча.
 */
export const PLAN_CLIENT_FILTER_FIELDS: PlanSortField[] = planColumns
  .filter((column) => column.clientOnly)
  .map((column) => column.filterField);

/**
 * Поле ручки справочника значений для колонки (#539).
 *
 * `undefined` — сервер такой колонки не отдаёт: значение считает экран
 * (`clientOnly`), и список попапера строится по загруженной странице.
 */
export function planServerValueField(
  field: PlanSortField,
): AllPlanPositionsColumnValueField | undefined {
  return planColumns.find((column) => column.filterField === field)?.serverValueField;
}

/**
 * Уходит ли фильтр колонки «Маршрут» на клиент.
 *
 * Истина для конкретного маршрута: сервер такого параметра не знает и вместо
 * фильтра вернул бы все строки с назначенным маршрутом. Ложь для
 * «Не назначен» — это `has_route=no`, и такой фильтр серверный.
 */
export function isRouteFilterClientSide(
  columnFilters: Partial<Record<PlanSortField, Set<string>>>,
  columnSearchQueries: Partial<Record<PlanSortField, string>>,
): boolean {
  const value =
    columnFilters.route?.size === 1
      ? [...columnFilters.route][0]
      : columnSearchQueries.route?.trim() || undefined;
  return Boolean(value && value !== "Не назначен");
}
