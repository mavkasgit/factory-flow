/**
 * Контракт справочника значений колонки (#537).
 *
 * Один ответ у всех ручек `…/column-values`: `values` — первые `limit` значений,
 * `total` — сколько их в домене до нарезки, `truncated` — список обрезан.
 * Пока тип объявлялся в каждом API-модуле, ручка с лишним полем (доска
 * участка добавляет `column` и `limit`) ускользала от сверки.
 */
export type ColumnValuesResponse = {
  values: string[];
  total: number;
  truncated: boolean;
};
