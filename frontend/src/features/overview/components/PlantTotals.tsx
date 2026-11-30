import type { PlantOverviewTotals } from "@/shared/api/shopfloor";

type PlantTotalsProps = {
  plant: PlantOverviewTotals;
};

const TOTALS_HINT = "Открытые дневные планы, задания доски и передачи в пути";

export function PlantTotals({ plant }: PlantTotalsProps) {
  const items = [
    { label: "Открытых планов", value: String(plant.open_plans) },
    {
      label: "Закрыто заданий",
      value: `${plant.items_done} из ${plant.items_total} (${plant.done_percent}%)`,
    },
    { label: "В работе", value: String(plant.in_progress_tasks) },
    { label: "Ждут", value: String(plant.waiting_tasks) },
    { label: "Передач в пути", value: String(plant.transfers_in_flight) },
  ];

  return (
    <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-5" title={TOTALS_HINT}>
      {items.map((item) => (
        <div key={item.label} className="rounded-lg border bg-white p-3 shadow-xs">
          <div className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
            {item.label}
          </div>
          <div className="mt-1 text-lg font-semibold tabular-nums">{item.value}</div>
        </div>
      ))}
    </div>
  );
}
