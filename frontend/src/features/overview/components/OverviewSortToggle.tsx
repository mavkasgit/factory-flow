import { Button } from "@/shared/ui";

import type { OverviewSortState } from "../lib/overviewSort";

type OverviewSortToggleProps = {
  sort: OverviewSortState;
  onChange: (next: OverviewSortState) => void;
};

/** Порядок карточек: участки · дата (новые ⇄ старые) · выполнение. */
export function OverviewSortToggle({ sort, onChange }: OverviewSortToggleProps) {
  const dateArrow = sort.dateDirection === "desc" ? "↓" : "↑";
  return (
    <div className="flex flex-wrap items-center gap-1" role="group" aria-label="Сортировка участков">
      <Button
        size="sm"
        variant={sort.mode === "reference" ? "default" : "outline"}
        aria-pressed={sort.mode === "reference"}
        onClick={() => onChange({ ...sort, mode: "reference" })}
      >
        Участки
      </Button>
      <Button
        size="sm"
        variant={sort.mode === "date" ? "default" : "outline"}
        aria-pressed={sort.mode === "date"}
        aria-label={
          sort.mode === "date" && sort.dateDirection === "asc"
            ? "Сортировка по дате: старые → новые"
            : "Сортировка по дате: новые → старые"
        }
        onClick={() =>
          onChange(
            sort.mode === "date"
              ? {
                  ...sort,
                  dateDirection: sort.dateDirection === "desc" ? "asc" : "desc",
                }
              : { ...sort, mode: "date", dateDirection: "desc" }
          )
        }
      >
        Дата <span aria-hidden="true">{dateArrow}</span>
      </Button>
      <Button
        size="sm"
        variant={sort.mode === "progress" ? "default" : "outline"}
        aria-pressed={sort.mode === "progress"}
        onClick={() => onChange({ ...sort, mode: "progress" })}
      >
        Выполнение
      </Button>
    </div>
  );
}
