import type { PlantOverviewTotals } from "@/shared/api/shopfloor";
import { fmtQtyPrecise } from "@/shared/lib/quantityFormat";

type PlantTotalsProps = {
  plant: PlantOverviewTotals;
};

function ProgressBar({ width, tone }: { width: number; tone: "blue" | "emerald" }) {
  return (
    <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-slate-100" aria-hidden="true">
      <div
        className={`h-full rounded-full ${tone === "blue" ? "bg-blue-500" : "bg-emerald-600"}`}
        style={{ width: `${width}%` }}
      />
    </div>
  );
}

function SimpleTile({ label, value }: { label: string; value: number }) {
  return (
    <div className="rounded-lg border bg-white p-3 shadow-xs">
      <div className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
        {label}
      </div>
      <div className="mt-1 text-lg font-semibold tabular-nums">{String(value)}</div>
    </div>
  );
}

function OffPlanTile({ tasks, quantity }: { tasks: number; quantity: string }) {
  return (
    <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 shadow-xs">
      <div className="text-[11px] font-semibold uppercase tracking-wide text-amber-800">
        Вне планов
      </div>
      <div className="mt-1 text-lg font-semibold tabular-nums text-amber-800">
        {String(tasks)}
      </div>
      <div className="text-[11px] text-amber-700 tabular-nums">
        {fmtQtyPrecise(quantity)} шт.
      </div>
    </div>
  );
}

/**
 * Итог «по заводу»: две доли открытых планов на одной шкале — задания синим,
 * штуки зелёным — и счётчики загрузки доски. Проценты могут расходиться:
 * задание закрыто при частичном факте, а незакрытое имеет сделанные штуки
 * (ADR-0081 §4.1). «Вне планов» — задания, которых нет ни в одном дневном
 * плане: доли их не считают, поэтому у них своя янтарная плитка.
 */
export function PlantTotals({ plant }: PlantTotalsProps) {
  return (
    <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-6">
      <SimpleTile label="Открытых планов" value={plant.open_plans} />

      <div className="rounded-lg border bg-white p-3 shadow-xs">
        <div className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
          Выполнено
        </div>
        <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1">
          <div className="min-w-[104px] flex-1">
            <div className="text-lg font-semibold tabular-nums">
              {plant.done_percent}%
            </div>
            <ProgressBar width={plant.done_percent} tone="blue" />
            <div className="mt-0.5 text-[11px] text-muted-foreground tabular-nums">
              {plant.items_done} из {plant.items_total}
            </div>
          </div>
          <div className="min-w-[104px] flex-1">
            <div className="text-lg font-semibold tabular-nums text-emerald-700">
              {plant.quantity_done_percent}%
            </div>
            <ProgressBar width={plant.quantity_done_percent} tone="emerald" />
            <div className="mt-0.5 text-[11px] text-muted-foreground tabular-nums">
              {fmtQtyPrecise(plant.quantity_done)} из {fmtQtyPrecise(plant.quantity_total)} шт.
            </div>
          </div>
        </div>
      </div>

      <SimpleTile label="В работе" value={plant.in_progress_tasks} />
      <SimpleTile label="Ждут" value={plant.waiting_tasks} />
      <SimpleTile label="К передаче" value={plant.transfers_ready} />
      <OffPlanTile
        tasks={plant.off_plan_tasks}
        quantity={plant.off_plan_quantity}
      />
    </div>
  );
}
