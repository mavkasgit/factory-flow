import { useCallback, useEffect, useMemo, useState } from "react";
import type { QueryKey } from "@tanstack/react-query";

import type { ColumnValuesResponse } from "@/shared/api/columnValues";

import { useColumnValues } from "./useColumnValues";

/**
 * Справочник значений для колонок таблицы — одна оркестровка на все экраны.
 *
 * Восемь экранов держали одну и ту же копию: состояние «какая колонка открыта»,
 * снятие фильтра самой колонки из параметров, `useColumnValues` и три карты
 * `…ByField` для значений, `total` и загрузки. Копии разошлись деталями, а
 * ADR-0044 предупреждает ровно об этом: оркестровка попапера должна жить в
 * одном месте.
 *
 * Поведение прежнее: запрос уходит по открытию попапера, `enabled` не даёт
 * запросам уйти заранее, фильтр и поиск самой колонки в параметры не попадают,
 * соседние фильтры действуют. `valueField` объявляет, у каких полей попапер
 * вообще есть (`null` — открывать нечего), а `buildParams` собирает параметры
 * ручки — экран не перечисляет поля заново.
 */
export interface ColumnValuesByField<Field extends string> {
  valuesByField: Partial<Record<Field, string[]>>;
  totalByField: Partial<Record<Field, number>>;
  loadingByField: Partial<Record<Field, boolean>>;
  onColumnOpenChange: (field: Field, open: boolean) => void;
}

export function useColumnValuesForFields<
  Field extends string,
  Column extends string,
  Params,
  Data extends ColumnValuesResponse = ColumnValuesResponse,
>({
  valueField,
  columnFilters,
  columnSearchQueries,
  buildParams,
  queryKey,
  queryFn,
  enabled = true,
}: {
  /** Поле попапера → колонка справочника; `null` — попапера у поля нет. */
  valueField: (field: Field) => Column | null;
  columnFilters: Partial<Record<Field, Set<string>>>;
  /** Отложенный поиск колонок — тот же, что уходит в запрос списка. */
  columnSearchQueries: Partial<Record<Field, string>>;
  /** Параметры ручки по полю и выборке без фильтра самой колонки. */
  buildParams: (
    field: Field,
    column: Column,
    columnFilters: Partial<Record<Field, Set<string>>>,
    columnSearchQueries: Partial<Record<Field, string>>,
  ) => Params;
  /** Ключ кэша; `null` — попапер закрыт (нужен литерал-заглушка для `useQuery`). */
  queryKey: (params: Params | null) => QueryKey;
  queryFn: (params: Params) => Promise<Data>;
  /** Внешний выключатель: скрытая панель или закрытая лента не грузят домен. */
  enabled?: boolean;
}): ColumnValuesByField<Field> {
  const [openField, setOpenField] = useState<Field | null>(null);

  // Внешний выключатель значит «попапера нет» (лента закрыта, панель скрыта):
  // открытая колонка не должна дождаться включения и запросить домен сама.
  useEffect(() => {
    if (!enabled) setOpenField(null);
  }, [enabled]);

  const params = useMemo<Params | null>(() => {
    if (openField === null) return null;
    const column = valueField(openField);
    if (column === null) return null;
    const filters = { ...columnFilters };
    const searches = { ...columnSearchQueries };
    delete filters[openField];
    delete searches[openField];
    return buildParams(openField, column, filters, searches);
  }, [openField, valueField, columnFilters, columnSearchQueries, buildParams]);

  const { data, isFetching } = useColumnValues<Data>({
    queryKey: queryKey(params),
    queryFn: () => {
      if (params === null) {
        throw new Error("Справочник запрошен без открытой колонки");
      }
      return queryFn(params);
    },
    enabled: enabled && params !== null,
  });

  const valuesByField = useMemo<Partial<Record<Field, string[]>>>(() => {
    const result: Partial<Record<Field, string[]>> = {};
    if (openField !== null && data) result[openField] = data.values;
    return result;
  }, [openField, data]);

  const totalByField = useMemo<Partial<Record<Field, number>>>(() => {
    const result: Partial<Record<Field, number>> = {};
    if (openField !== null && data) result[openField] = data.total;
    return result;
  }, [openField, data]);

  const loadingByField = useMemo<Partial<Record<Field, boolean>>>(() => {
    const result: Partial<Record<Field, boolean>> = {};
    if (openField !== null && isFetching) result[openField] = true;
    return result;
  }, [openField, isFetching]);

  const onColumnOpenChange = useCallback(
    (field: Field, open: boolean) => {
      if (valueField(field) === null) return;
      setOpenField((current) =>
        open ? field : current === field ? null : current,
      );
    },
    [valueField],
  );

  return { valuesByField, totalByField, loadingByField, onColumnOpenChange };
}
