import type { PlantOverviewTransferPair } from "@/shared/api/shopfloor";
import { fmtQty } from "@/shared/lib/quantityFormat";

import { pluralRu } from "../lib/pluralRu";

const VISIBLE_PAIRS = 10;

type TransfersReadyProps = {
  pairs: PlantOverviewTransferPair[];
};

/** Готовы к передаче: пары «откуда → куда» с числом заданий и штук. */
export function TransfersReady({ pairs }: TransfersReadyProps) {
  const visible = pairs.slice(0, VISIBLE_PAIRS);
  const hiddenCount = pairs.length - visible.length;

  return (
    <section className="space-y-2" aria-labelledby="overview-transfers-title">
      <h2 id="overview-transfers-title" className="text-sm font-semibold">
        Готовы к передаче
      </h2>
      {pairs.length === 0 ? (
        <p className="rounded-lg border border-dashed p-3 text-sm text-muted-foreground">
          Нет заданий, готовых к передаче
        </p>
      ) : (
        <div className="rounded-lg border bg-white px-3 shadow-xs">
          {visible.map((pair) => (
            <div
              key={`${pair.from_section_id}:${pair.to_section_id}`}
              className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 border-b py-1.5 text-sm last:border-b-0"
            >
              {/* Числа — перед направлением: на широком экране счётчик справа
                  уезжал от пары, и было непонятно, к чему он относится. */}
              <span className="shrink-0 font-semibold tabular-nums">
                {pair.transfers_count}{" "}
                {pluralRu(pair.transfers_count, "передача", "передачи", "передач")}
              </span>
              <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
                {fmtQty(pair.transfers_quantity)} шт.
              </span>
              <span className="min-w-0 truncate text-muted-foreground">
                {pair.from_section_name} → {pair.to_section_name}
              </span>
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
