import type { PlantOverviewSection } from "@/shared/api/shopfloor";

/** Режимы сортировки карточек «Обзора». */
export type OverviewSortMode = "reference" | "date" | "progress";

export type OverviewSortState = {
  mode: OverviewSortMode;
  /** Направление режима «Дата»: новые → старые (desc) или старые → новые. */
  dateDirection: "desc" | "asc";
};

export const DEFAULT_OVERVIEW_SORT: OverviewSortState = {
  mode: "reference",
  dateDirection: "desc",
};

/**
 * Порядок карточек участков.
 *
 * «Участки» — порядок справочника (`sort_order`), поток завода.
 * «Дата» — по самому новому открытому плану: карточки без открытых планов
 * всегда в конце, независимо от направления. «Выполнение» — отстающие сверху,
 * чтобы застрявшее было видно первым; участки без открытых планов тоже в конце,
 * потому что они вне снимка, а не «выполнены на 0%».
 */
export function sortOverviewSections(
  sections: PlantOverviewSection[],
  state: OverviewSortState
): PlantOverviewSection[] {
  const sorted = [...sections];
  if (state.mode === "date") {
    return sorted.sort((left, right) => {
      const leftDate = left.newest_plan_date;
      const rightDate = right.newest_plan_date;
      if (!leftDate && !rightDate) return left.sort_order - right.sort_order;
      if (!leftDate) return 1;
      if (!rightDate) return -1;
      const byDate = leftDate.localeCompare(rightDate);
      if (byDate !== 0) {
        return state.dateDirection === "asc" ? byDate : -byDate;
      }
      return left.sort_order - right.sort_order;
    });
  }
  if (state.mode === "progress") {
    return sorted.sort((left, right) => {
      // Участок без открытых планов не «выполнен на 0%» — он вне снимка,
      // поэтому в конце, как и в сортировке по дате.
      const leftEmpty = left.open_plans === 0;
      const rightEmpty = right.open_plans === 0;
      if (leftEmpty !== rightEmpty) return leftEmpty ? 1 : -1;
      return (
        left.done_percent - right.done_percent || left.sort_order - right.sort_order
      );
    });
  }
  return sorted.sort((left, right) => left.sort_order - right.sort_order);
}
