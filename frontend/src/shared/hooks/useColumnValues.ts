import { useQuery, type QueryKey } from "@tanstack/react-query";

/** Минимальный контракт справочника значений колонки (#538). */
export type ColumnValuesData = {
  values: string[];
  total: number;
  truncated: boolean;
};

/**
 * Справочник значений колонки попапера — запрос по его открытию.
 *
 * Держать все колонки в запросе с открытия страницы незачем: справочник нужен
 * одному попаперу за раз, а `enabled` не даёт уйти девяти запросам сразу.
 * Ключ приходит из `queryKeys`, поэтому инвалидация списка строк накрывает и
 * справочник — выбранное значение не переживёт смену данных.
 *
 * Возвращает результат `useQuery` целиком: `data` — домен `{values,total,
 * truncated}`, `isFetching` — признак загрузки. Попапер по нему пишет
 * «загружаем значения…» вместо «Нет значений»: пустой список на доли секунды
 * читается как «такого значения нет» (#539).
 */
export function useColumnValues<TData extends ColumnValuesData>({
  queryKey,
  queryFn,
  enabled,
}: {
  queryKey: QueryKey;
  queryFn: () => Promise<TData>;
  enabled: boolean;
}) {
  return useQuery({ queryKey, queryFn, enabled });
}
