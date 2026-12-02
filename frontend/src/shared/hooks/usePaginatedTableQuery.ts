import { useCallback, useEffect, useState } from "react";

export type PaginatedTableLimit = 200 | 500;
export type PageLimitOption = PaginatedTableLimit;

/**
 * Минимальный размер страницы (#552): страница на 50 строк — это и есть
 * «вижу только первые 50», а не осознанный выбор оператора.
 */
export const MIN_PAGE_LIMIT: PaginatedTableLimit = 200;

/**
 * 1000 в выборе нет: потолки списков — `le=500` (планирование, склад,
 * передачи, доска, бэкапы, сотрудники, шаблоны импорта), и такой вариант
 * вернул бы `422` на большинстве экранов, а не большую страницу.
 */
export const DEFAULT_LIMIT_OPTIONS: readonly PaginatedTableLimit[] = [MIN_PAGE_LIMIT, 500];

function resolveInitialLimit(
  initialLimit: PaginatedTableLimit,
  limitOptions: readonly PaginatedTableLimit[],
): PaginatedTableLimit {
  if (limitOptions.includes(initialLimit)) {
    return initialLimit;
  }
  return limitOptions[limitOptions.length - 1]!;
}

export interface UsePaginatedTableQueryOptions {
  initialPage?: number;
  initialLimit?: PaginatedTableLimit;
  limitOptions?: readonly PaginatedTableLimit[];
  /**
   * Что сбрасывает страницу на первую. Один список: второй параметр с тем же
   * смыслом (`extraDeps`) жил рядом и использовался одним экраном, поэтому
   * «от чего сбрасывается страница» приходилось искать по двум полям.
   */
  resetPageDeps?: readonly unknown[];
}

export function usePaginatedTableQuery(options: UsePaginatedTableQueryOptions = {}) {
  const {
    initialPage = 1,
    initialLimit = MIN_PAGE_LIMIT,
    limitOptions = DEFAULT_LIMIT_OPTIONS,
    resetPageDeps = [],
  } = options;

  const [page, setPage] = useState(initialPage);

  const [limit, setLimit] = useState<PaginatedTableLimit>(() =>
    resolveInitialLimit(initialLimit, limitOptions),
  );
  const offset = (page - 1) * limit;

  useEffect(() => {
    setPage(1);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- pageResetDeps is caller-controlled
  }, [limit, ...resetPageDeps]);

  const resetPage = useCallback(() => {
    setPage(1);
  }, []);

  const getTotalPages = (total: number) => Math.max(1, Math.ceil(total / limit));

  const getRangeLabel = (
    shownCount: number,
    total: number,
    opts?: { onPage?: boolean },
  ) => {
    if (opts?.onPage) {
      return `Показано ${shownCount} на странице из ${total} записей`;
    }
    return `Показано ${shownCount} из ${total} записей`;
  };

  return {
    page,
    setPage,
    limit,
    setLimit,
    limitOptions,
    offset,
    getTotalPages,
    getRangeLabel,
    resetPage,
  };
}
