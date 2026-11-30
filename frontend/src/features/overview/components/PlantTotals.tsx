import type { PlantOverviewTotals } from "@/shared/api/shopfloor";
import { fmtQtyPrecise } from "@/shared/lib/quantityFormat";

type PlantTotalsProps = {
  plant: PlantOverviewTotals;
};

export function PlantTotals({ plant }: PlantTotalsProps) {
  const items: { label: string; value: string; sub?: string }[] = [
    { label: "Открытых планов", value: String(plant.open_plans) },
    {
      label: "Выполнено",
      value: `${plant.items_done} из ${plant.items_total} · ${plant.done_percent}% заданий`,
      sub: `${fmtQtyPrecise(plant.quantity_done)} из ${fmtQtyPrecise(plant.quantity_total)} шт. · ${plant.quantity_done_percent}% в штуках`,
    },
    { label: "В работе", value: String(plant.in_progress_tasks) },
    { label: "Ждут", value: String(plant.waiting_tasks) },
    { label: "К передаче", value: String(plant.transfers_ready) },
  ];

  return (
    <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-5">
      {items.map((item) => (
        <div key={item.label} className="rounded-lg border bg-white p-3 shadow-xs">
          <div className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
            {item.label}
          </div>
          <div className="mt-1 text-lg font-semibold tabular-nums">{item.value}</div>
          {item.sub && (
            <div className="mt-0.5 text-xs text-muted-foreground tabular-nums">
              {item.sub}
            </div>
          )}
        </div>
      ))}
    </div>
  );
}
