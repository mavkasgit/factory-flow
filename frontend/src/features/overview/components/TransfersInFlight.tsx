import type { PlantOverviewTransferPair } from "@/shared/api/shopfloor";

import { pluralRu } from "../lib/pluralRu";

const VISIBLE_PAIRS = 10;

type TransfersInFlightProps = {
  pairs: PlantOverviewTransferPair[];
};

/** Передачи в пути: пары «откуда → куда» с числом передач. */
export function TransfersInFlight({ pairs }: TransfersInFlightProps) {
  const visible = pairs.slice(0, VISIBLE_PAIRS);
  const hiddenCount = pairs.length - visible.length;

  return (
    <section className="space-y-2" aria-labelledby="overview-transfers-title">
      <h2 id="overview-transfers-title" className="text-sm font-semibold">
        Передачи в пути
      </h2>
      {pairs.length === 0 ? (
        <p className="rounded-lg border border-dashed p-3 text-sm text-muted-foreground">
          Передач в пути нет
        </p>
      ) : (
        <div className="rounded-lg border bg-white px-3 shadow-xs">
          {visible.map((pair) => (
            <div
              key={`${pair.from_section_id}:${pair.to_section_id}`}
              className="flex items-center justify-between gap-3 border-b py-1.5 text-sm last:border-b-0"
            >
              <span className="min-w-0 truncate">
                {pair.from_section_name} → {pair.to_section_name}
              </span>
              <span className="shrink-0 font-semibold tabular-nums">{pair.transfers_count}</span>
            </div>
          ))}
          {hiddenCount > 0 && (
            <div className="py-1.5 text-xs text-muted-foreground">
              и ещё {hiddenCount} {pluralRu(hiddenCount, "пара", "пары", "пар")}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
