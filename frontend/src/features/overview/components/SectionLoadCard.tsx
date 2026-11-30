import { Link } from "react-router-dom";

import type { PlantOverviewSection } from "@/shared/api/shopfloor";
import { fmtQtyPrecise } from "@/shared/lib/quantityFormat";

import { pluralRu } from "../lib/pluralRu";
import { sectionIcon } from "../lib/sectionIcons";

type SectionLoadCardProps = {
  section: PlantOverviewSection;
};

/**
 * Карточка участка на «Обзоре»: крупно — доля закрытых заданий в открытых
 * планах, рядом — доля в штуках. Два числа отвечают на разные вопросы и могут
 * расходиться: задание может быть закрыто при частичном факте, а незакрытое —
 * иметь сделанные штуки. Ниже — объём, открытые планы и загрузка доски.
 * Вся карточка — ссылка на доску участка.
 */
export function SectionLoadCard({ section }: SectionLoadCardProps) {
  const Icon = sectionIcon(section.icon);
  const accent = section.icon_color || "#6B7280";
  const hasPlanItems = section.items_total > 0;
  const taskPercentLabel = hasPlanItems ? `${section.done_percent}%` : "—";
  const quantityPercentLabel = hasPlanItems
    ? `${section.quantity_done_percent}%`
    : "—";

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
        <div>
          <div className="text-2xl font-semibold tabular-nums">{taskPercentLabel}</div>
          <div className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">
            заданий
          </div>
        </div>
        <div className="text-right">
          <div className="inline-flex items-center rounded-full bg-slate-100 px-2 py-0.5 text-xs font-semibold tabular-nums text-slate-700">
            {quantityPercentLabel} в штуках
          </div>
          {hasPlanItems && (
            <div className="mt-1 text-xs text-muted-foreground tabular-nums">
              {fmtQtyPrecise(section.quantity_done)} из {fmtQtyPrecise(section.quantity_total)} шт.
            </div>
          )}
        </div>
      </div>

      <div className="text-xs text-muted-foreground">
        {hasPlanItems
          ? `${section.items_done} из ${section.items_total} заданий`
          : "Планов нет"}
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
