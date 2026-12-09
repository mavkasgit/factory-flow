/**
 * Описание колонок доски участка — единственное место, где объявляется, что
 * это за колонка, как она фильтруется, сортируется и как подписываются её
 * значения (#197, ADR-0037).
 *
 * Пока шапка собиралась тринадцатью блоками `<th>` руками, колонка «Размер»
 * была единственной, у которой фильтр и подпись значений отличались от
 * остальных, и это отличие жило в разметке. Описание переносит его в данные:
 * добавление колонки или смена её семантики больше не трогает шапку.
 */
import type { SectionBoardTask } from "@/shared/api/shopfloor";
import type { ColumnSpec } from "@/shared/lib/columnSpecs";
import { formatDimensionsFilterValue } from "@/shared/api/stock";
import { fmtQty } from "@/shared/lib/quantityFormat";
import { getTaskRowState } from "./taskStatus";
import { taskGroupingDimensions } from "./groupTasksByProfile";

import type { TaskSortField } from "./boardQueryParams";

export type BoardColumn = ColumnSpec<TaskSortField, TaskSortField, SectionBoardTask> & {
  id: string;
  label: string;
  /** Класс `<th>`: выравнивание и служебные колонки. */
  className?: string;
  /**
   * Поле сортировки, объявленное в описании. Отличается от `sortField`
   * базового типа тем, что здесь это то, что видно оператору, а совместимость
   * с сервером решается отдельно через `isServerSortField`.
   */
  sortField?: TaskSortField;
  /**
   * Колонка применима только к участку с упаковочными операциями
   * (`Section.has_packaging`). Признак живёт здесь, рядом с колонкой, а не
   * проверкой в разметке: шапка, число колонок и тело строки обязаны прятать
   * её в один момент, иначе шапка и ячейки разъезжаются.
   */
  requiresPackaging?: boolean;
};

const left = "text-left";

export const boardColumns: BoardColumn[] = [
  { id: "statusDot", label: "Статус", className: "w-12 text-center" },
  {
    id: "productSku",
    label: "Артикул",
    className: left,
    filterField: "productSku",
    sortField: "productSku",
    // Поле доски `productSku`, а параметр запроса — `product_sku`: имя
    // перекодировки объявлено здесь, а не в сборщике параметров.
    apiParam: "product_sku",
    cellValue: (task) => task.product_sku,
  },
  {
    id: "dimensions",
    label: "Размер",
    className: left,
    filterField: "dimensions",
    sortField: "dimensions",
    // «Размер» — выбор габарита из списка, а не поиск подстроки в подписи.
    exactMatch: true,
    valueLabel: formatDimensionsFilterValue,
    // Значение колонки — сериализованный габарит: он же уезжает параметром
    // запроса и он же лежит в списке попапера. Подпись (`formatDimensionsLabel`)
    // — только для показа, у колонки с ячейкой `CutLayoutCell`.
    cellValue: (task) => JSON.stringify(taskGroupingDimensions(task) ?? null),
    sortValues: (a, b) => formatDimensionsFilterValue(a).localeCompare(formatDimensionsFilterValue(b), "ru"),
  },
  { id: "operation", label: "Операция", className: left },
  // Упаковка — вторая операция участка. Показывается видом и количеством:
  // колонка клиентская, сервер фильтров по ней не знает.
  // Есть не везде: у пилы упаковочных операций нет вовсе (см. `has_packaging`
  // в ответе справочника участков), и пустая колонка на каждой строке читается
  // как «данные не пришли», а не как «здесь этого не бывает».
  { id: "packaging", label: "Упаковка", className: left, requiresPackaging: true },
  // Количества фильтрует сервер (#547): значение попавера — целое, как его
  // печатает `fmtQty`, и уезжает серверным параметром (`planned_qty`,
  // `remaining`, …). Клиентского предиката здесь нет: он видел бы только
  // загруженную страницу, и значение с соседней выглядело бы несуществующим.
  // Точное совпадение, а не подстрока: список попавера сужает поиск локально,
  // а выбранное значение — одно (ADR-0044).
  { id: "plannedQty", label: "План", className: left, filterField: "plannedQty", sortField: "plannedQty", apiParam: "planned_qty", paramKind: "number", exactMatch: true, cellValue: (task) => fmtQty(task.planned_quantity) },
  { id: "issuedQty", label: "Выдано", className: left, filterField: "issuedQty", sortField: "issuedQty", apiParam: "issued_qty", paramKind: "number", exactMatch: true, cellValue: (task) => fmtQty(task.cache.issued_quantity) },
  { id: "completedQty", label: "Годные", className: left, filterField: "completedQty", sortField: "completedQty", apiParam: "completed_qty", paramKind: "number", exactMatch: true, cellValue: (task) => fmtQty(task.cache.completed_quantity) },
  { id: "rejectedQty", label: "Брак", className: left, filterField: "rejectedQty", sortField: "rejectedQty", apiParam: "rejected_qty", paramKind: "number", exactMatch: true, cellValue: (task) => fmtQty(task.cache.rejected_quantity) },
  { id: "transferredQty", label: "Передано", className: left, filterField: "transferredQty", sortField: "transferredQty", apiParam: "transferred_qty", paramKind: "number", exactMatch: true, cellValue: (task) => fmtQty(task.cache.transferred_quantity) },
  // «Остаток» называется `remaining` — так же, как поле сортировки: у одной
  // величины одно серверное имя.
  { id: "remainingQty", label: "Остаток", className: left, filterField: "remainingQty", sortField: "remainingQty", apiParam: "remaining", paramKind: "number", exactMatch: true, cellValue: (task) => fmtQty(task.cache.remaining_quantity) },
  {
    id: "status",
    label: "Статус",
    className: left,
    filterField: "status",
    sortField: "status",
    // Статус — колонка экрана: сервер фильтрует код статуса задания, а
    // оператор выбирает подпись пилюли («Готово»), поэтому предикат применяется
    // к загруженным строкам.
    clientOnly: true,
    // Значение — та же подпись, что в пилюле строки (`getTaskRowState`), поэтому
    // список попапера и фильтр читают одно решение, а не собирают своё.
    cellValue: (task) => getTaskRowState(task).label,
  },
  {
    id: "actions",
    label: "Действия",
    // Нижняя граница ширины под кнопку и видимую причину недоступности рядом
    // с ней (#193). Текст причины не переносится и не обрезается, а при
    // auto-layout таблица всё равно расширится, если места не хватит.
    className: `${left} w-64`,
  },
];

/**
 * Колонки, применимые к участку: «Упаковка» — только там, где у участка есть
 * упаковочные операции (`Section.has_packaging`).
 *
 * Флага нет (`undefined` — старый кэш, ошибка справочника): не скрываем
 * ничего. Ошибка справочника не должна прятать данные, а на анодировании в
 * этой колонке лежит тип упаковки, а не украшение шапки.
 */
export function visibleBoardColumns(hasPackaging: boolean | undefined): BoardColumn[] {
  return boardColumns.filter((column) => !column.requiresPackaging || hasPackaging !== false);
}

/**
 * Порядок колонок на телефоне (#345): то, что оператор должен видеть, не
 * уводя таблицу вбок, — первым, вторичное — дальше по свайпу.
 *
 * «SKU/профиль» закреплён слева, «Действия» — справа (правит раскладка), но
 * между ними порядок тоже несёт смысл: размер, остаток и план, затем поля
 * «Годные»/«Брак» — это работа оператора в строке. Операция, упаковка,
 * «Выдано»/«Передано» и статус-пилюля читаются реже и уезжают вправо.
 * Точка статуса стоит последней: цвет строки уже несёт полоса у профиля.
 */
const MOBILE_COLUMN_ORDER = [
  "productSku",
  "dimensions",
  "remainingQty",
  "plannedQty",
  "completedQty",
  "rejectedQty",
  "actions",
  "issuedQty",
  "transferredQty",
  "status",
  "operation",
  "packaging",
  "statusDot",
] as const;

/**
 * Колонки телефонной таблицы: тот же набор описаний, что у десктопа (фильтр,
 * сортировка и подпись значений не переписываются), но в порядке оператора.
 * «Упаковка» прячется тем же признаком участка, что и в шапке десктопа.
 */
export function mobileBoardColumns(hasPackaging: boolean | undefined): BoardColumn[] {
  const byId = new Map(boardColumns.map((column) => [column.id, column]));
  return MOBILE_COLUMN_ORDER.flatMap((id) => {
    const column = byId.get(id);
    if (!column) return [];
    if (column.requiresPackaging && hasPackaging === false) return [];
    return [column];
  });
}
