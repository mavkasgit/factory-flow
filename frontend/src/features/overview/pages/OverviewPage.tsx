import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { getPlantOverview } from "@/shared/api/shopfloor";
import { operationalPollingOptions } from "@/shared/api/operationalPolling";
import { queryKeys } from "@/shared/api/queryKeys";
import { Button } from "@/shared/ui";

import { OverviewSortToggle } from "../components/OverviewSortToggle";
import { PlantTotals } from "../components/PlantTotals";
import { SectionLoadCard } from "../components/SectionLoadCard";
import { TransfersInFlight } from "../components/TransfersInFlight";
import {
  DEFAULT_OVERVIEW_SORT,
  sortOverviewSections,
  type OverviewSortState,
} from "../lib/overviewSort";

function OverviewSkeleton() {
  return (
    <div className="space-y-4" aria-hidden="true">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-5">
        {Array.from({ length: 5 }, (_, index) => (
          <div key={index} className="h-16 animate-pulse rounded-lg border bg-slate-100" />
        ))}
      </div>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
        {Array.from({ length: 6 }, (_, index) => (
          <div key={index} className="h-40 animate-pulse rounded-lg border bg-slate-100" />
        ))}
      </div>
    </div>
  );
}

/**
 * «Обзор» — первый экран после входа. Показывает снимок незакрытого объёма
 * завода: итог по открытым дневным планам, карточки производственных участков
 * и передачи в пути. Страница живёт в начальном пакете (ADR-0039), поэтому
 * тяжёлых зависимостей здесь нет: иконки — явная карта, полосы — CSS.
 */
export function OverviewPage() {
  const [sort, setSort] = useState<OverviewSortState>(DEFAULT_OVERVIEW_SORT);
  const overview = useQuery({
    queryKey: queryKeys.shopfloor.overview(),
    queryFn: getPlantOverview,
    ...operationalPollingOptions,
  });

  const sections = overview.data ? sortOverviewSections(overview.data.sections, sort) : [];

  return (
    <div className="space-y-4">
      <header className="page-header">
        <div>
          <h1 className="page-title">Обзор</h1>
          <p className="page-subtitle">
            Открытые дневные планы, загрузка участков и передачи в пути.
          </p>
        </div>
      </header>

      {overview.isPending && <OverviewSkeleton />}

      {overview.isError && (
        <div className="rounded-lg border border-destructive/30 bg-destructive/5 p-4 text-sm">
          <p>Не удалось загрузить обзор.</p>
          <Button
            size="sm"
            variant="outline"
            className="mt-2"
            onClick={() => void overview.refetch()}
          >
            Повторить
          </Button>
        </div>
      )}

      {overview.data && (
        <>
          <PlantTotals plant={overview.data.plant} />

          <section className="space-y-2" aria-labelledby="overview-sections-title">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 id="overview-sections-title" className="text-sm font-semibold">
                Участки
              </h2>
              <OverviewSortToggle sort={sort} onChange={setSort} />
            </div>
            {sections.length === 0 ? (
              <p className="rounded-lg border border-dashed p-3 text-sm text-muted-foreground">
                Нет активных участков
              </p>
            ) : (
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
                {sections.map((section) => (
                  <SectionLoadCard key={section.section_id} section={section} />
                ))}
              </div>
            )}
          </section>

          <TransfersInFlight pairs={overview.data.transfer_pairs} />
        </>
      )}
    </div>
  );
}
