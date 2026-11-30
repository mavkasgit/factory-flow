import { Link } from "react-router-dom";

import type { PlantOverviewSection } from "@/shared/api/shopfloor";

import { pluralRu } from "../lib/pluralRu";
import { sectionIcon } from "../lib/sectionIcons";

type SectionLoadCardProps = {
  section: PlantOverviewSection;
};

/**
 * Карточка участка на «Обзоре»: крупно — доля закрытых заданий в открытых
 * планах, ниже — объём, открытые планы и загрузка доски. Вся карточка —
 * ссылка на доску участка.
 */
export function SectionLoadCard({ section }: SectionLoadCardProps) {
  const Icon = sectionIcon(section.icon);
  const accent = section.icon_color || "#6B7280";
  const hasPlanItems = section.items_total > 0;
  const percentLabel = hasPlanItems ? `${section.done_percent}%` : "—";

  return (
    <Link
      to={`/section-tasks/${section.section_id}`}
      aria-label={`Открыть участок ${section.section_name}`}
      className="flex flex-col gap-2 rounded-lg border bg-white p-3 shadow-xs transition-colors hover:border-blue-300 hover:bg-slate-50 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-blue-500"
    >
      <div className="flex items-center gap-2">
        <div
          className="flex h-9 w-9 shrink-0 items-center justify-center rounded-md"
          style={{ backgroundColor: `${accent}20` }}
        >
          <Icon className="h-5 w-5" style={{ color: accent }} />
        </div>
        <div className="min-w-0">
          <div className="truncate text-sm font-semibold">{section.section_name}</div>
        </div>
      </div>

      <div className="flex items-end justify-between gap-2">
        <div className="text-2xl font-semibold tabular-nums">{percentLabel}</div>
        <div className="pb-1 text-right text-xs text-muted-foreground">
          {hasPlanItems
            ? `${section.items_done} из ${section.items_total} заданий`
            : "Планов нет"}
        </div>
      </div>

      <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100" aria-hidden="true">
        <div
          className="h-full rounded-full bg-blue-500"
          style={{ width: `${hasPlanItems ? section.done_percent : 0}%` }}
        />
      </div>

      <div className="text-xs font-medium">
        {section.open_plans} {pluralRu(section.open_plans, "открытый план", "открытых плана", "открытых планов")}
      </div>

      {/* «На доске» — потому что это счётчики всех открытых заданий участка,
          а не только попавших в дневные планы. */}
      <div className="mt-auto flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted-foreground">
        <span className="font-medium">на доске</span>
        <span aria-hidden="true">·</span>
        <span>в работе {section.in_progress_tasks}</span>
        <span aria-hidden="true">·</span>
        <span>ждут {section.waiting_tasks}</span>
        <span aria-hidden="true">·</span>
        <span>входящие {section.incoming_transfers}</span>
      </div>
    </Link>
  );
}
