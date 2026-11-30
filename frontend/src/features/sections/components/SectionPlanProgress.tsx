import type { SectionPlanProgress as SectionPlanProgressData } from "@/shared/api/shopfloor";
import { fmtQtyPrecise } from "@/shared/lib/quantityFormat";

type SectionPlanProgressProps = {
  progress?: SectionPlanProgressData | null;
};

/**
 * Компактная сводка доски участка: две доли по открытым дневным планам.
 *
 * Числа совпадают с карточкой участка на «Обзоре» (ADR-0081): набор — все
 * позиции открытых планов, без отсечки по датам и без фильтров таблицы.
 * Поэтому подпись «Открытые планы» стоит явно: фильтры доски сужают таблицу,
 * но не снимок открытого объёма.
 */
export function SectionPlanProgress({ progress }: SectionPlanProgressProps) {
  if (!progress) return null;

  const hasItems = progress.items_total > 0;

  return (
    <div className="flex flex-wrap items-baseline gap-x-6 gap-y-2 rounded-lg border bg-white px-3 py-2">
      <div className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
        Открытые планы
      </div>
      {hasItems ? (
        <>
          <div className="flex items-baseline gap-1.5">
            <span className="text-lg font-semibold tabular-nums">
              {progress.done_percent}%
            </span>
            <span className="text-sm text-muted-foreground">заданий</span>
            <span className="text-xs text-muted-foreground tabular-nums">
              {progress.items_done} из {progress.items_total}
            </span>
          </div>
          <div className="flex items-baseline gap-1.5">
            <span className="text-lg font-semibold tabular-nums text-emerald-700">
              {progress.quantity_done_percent}%
            </span>
            <span className="text-sm text-muted-foreground">в штуках</span>
            <span className="text-xs text-muted-foreground tabular-nums">
              {fmtQtyPrecise(progress.quantity_done)} из {fmtQtyPrecise(progress.quantity_total)} шт.
            </span>
          </div>
        </>
      ) : (
        <span className="text-sm text-muted-foreground">Планов нет</span>
      )}
    </div>
  );
}
