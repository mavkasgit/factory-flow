import { Link } from "react-router-dom";

import type { PlantOverviewSection } from "@/shared/api/shopfloor";
import { fmtQtyPrecise } from "@/shared/lib/quantityFormat";

import { pluralRu } from "../lib/pluralRu";
import { sectionIcon } from "../lib/sectionIcons";

type SectionLoadCardProps = {
  section: PlantOverviewSection;
};

function ProgressBar({ width, tone }: { width: number; tone: "blue" | "emerald" }) {
  return (
    <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100" aria-hidden="true">
      <div
        className={`h-full rounded-full ${tone === "blue" ? "bg-blue-500" : "bg-emerald-600"}`}
        style={{ width: `${width}%` }}
      />
    </div>
  );
}

/**
 * Карточка участка на «Обзоре»: две доли открытых планов на одной шкале.
 * Задания — синим, штуки — зелёным; числа отвечают на разные вопросы и могут
 * расходиться (ADR-0081). Янтарная плашка — открытые задания участка, которых
 * нет ни в одном дневном плане: доли их не считают, но работа на участке идёт.
 * Под плашкой — «N открытых планов» и справа список крупнейших позиций участка
 * (артикул и `сделано/план`), ниже — загрузка доски. Вся карточка — ссылка на
 * доску участка.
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

      <div className="grid grid-cols-2 gap-3">
        <div>
          <div className="text-2xl font-semibold leading-tight tabular-nums">
            {taskPercentLabel}
          </div>
          <div className="mt-1.5">
            <ProgressBar width={hasPlanItems ? section.done_percent : 0} tone="blue" />
          </div>
          <div className="mt-1 text-xs text-muted-foreground tabular-nums">
            {section.items_done} из {section.items_total}
          </div>
        </div>
        <div>
          <div className="text-2xl font-semibold leading-tight tabular-nums text-emerald-700">
            {quantityPercentLabel}
          </div>
          <div className="mt-1.5">
            <ProgressBar
              width={hasPlanItems ? section.quantity_done_percent : 0}
              tone="emerald"
            />
          </div>
          <div className="mt-1 text-xs text-muted-foreground tabular-nums">
            {hasPlanItems
              ? `${fmtQtyPrecise(section.quantity_done)} из ${fmtQtyPrecise(section.quantity_total)} шт.`
              : "Планов нет"}
          </div>
        </div>
      </div>

      {section.off_plan_tasks > 0 && (
        <div className="rounded-md border border-amber-200 bg-amber-50 px-2 py-1 text-[11px] font-medium text-amber-800 tabular-nums">
          вне планов · {section.off_plan_tasks}{" "}
          {pluralRu(section.off_plan_tasks, "задание", "задания", "заданий")} ·{" "}
          {fmtQtyPrecise(section.off_plan_quantity)} шт.
        </div>
      )}

      <div className="flex items-end justify-between gap-2">
        <div className="text-xs font-medium">
          {section.open_plans} {pluralRu(section.open_plans, "открытый план", "открытых плана", "открытых планов")}
        </div>
        {section.top_tasks.length > 0 && (
          <ul className="shrink-0 text-right text-[10.5px] leading-tight text-muted-foreground tabular-nums">
            {section.top_tasks.map((task) => (
              <li key={task.task_id} className="whitespace-nowrap">
                <span className="font-medium text-foreground">{task.product_sku}</span>{" "}
                {fmtQtyPrecise(task.completed_quantity)}/{fmtQtyPrecise(task.planned_quantity)}
              </li>
            ))}
          </ul>
        )}
      </div>

      {/* Счётчики доски — всех открытых заданий участка. Внеплановые уже
          названы плашкой выше, поэтому здесь только работа и ожидание. */}
      <div className="mt-auto flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted-foreground">
        <span>в работе {section.in_progress_tasks}</span>
        <span aria-hidden="true">·</span>
        <span>ждут {section.waiting_tasks}</span>
      </div>
    </Link>
  );
}
