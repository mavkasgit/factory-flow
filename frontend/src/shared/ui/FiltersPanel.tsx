import { Search, X, Eye, EyeOff, ListChecks } from "lucide-react";
import type { ReactNode } from "react";
import { Button } from "./button";
import { Input } from "./input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "./select";
import { cn } from "@/shared/utils/cn";

export type ToggleTone = "neutral" | "red" | "amber" | "emerald" | "violet";

const TOGGLE_TONE_CLASS: Record<
  ToggleTone,
  { checked: string; unchecked: string; badgeChecked: string; badgeUnchecked: string }
> = {
  neutral: {
    checked: "",
    unchecked: "",
    badgeChecked: "bg-white/25 text-white",
    badgeUnchecked: "bg-primary/20 text-primary",
  },
  red: {
    checked: "border-red-600 bg-red-600 text-white hover:bg-red-700 hover:text-white",
    unchecked: "border-red-200 bg-red-50 text-red-700 hover:bg-red-100 hover:text-red-700",
    badgeChecked: "bg-white/25 text-white",
    badgeUnchecked: "bg-white/80 text-red-700",
  },
  amber: {
    checked: "border-amber-500 bg-amber-500 text-white hover:bg-amber-600 hover:text-white",
    unchecked: "border-amber-200 bg-amber-50 text-amber-700 hover:bg-amber-100 hover:text-amber-700",
    badgeChecked: "bg-white/30 text-white",
    badgeUnchecked: "bg-white/80 text-amber-700",
  },
  emerald: {
    checked: "border-emerald-600 bg-emerald-600 text-white hover:bg-emerald-700 hover:text-white",
    unchecked: "border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100 hover:text-emerald-700",
    badgeChecked: "bg-white/25 text-white",
    badgeUnchecked: "bg-white/80 text-emerald-700",
  },
  violet: {
    checked: "border-violet-600 bg-violet-600 text-white hover:bg-violet-700 hover:text-white",
    unchecked: "border-violet-200 bg-violet-50 text-violet-700 hover:bg-violet-100 hover:text-violet-700",
    badgeChecked: "bg-white/25 text-white",
    badgeUnchecked: "bg-white/80 text-violet-700",
  },
};

function renderToggleField(field: Extract<FiltersPanelField, { kind: "toggle" }>) {
  const tone = TOGGLE_TONE_CLASS[field.tone ?? "neutral"];
  return (
    <Button
      variant={field.checked ? "default" : "outline"}
      size="sm"
      className={cn("h-9 text-xs whitespace-nowrap", field.checked ? tone.checked : tone.unchecked, field.disabled && "cursor-not-allowed opacity-50")}
      onClick={() => field.onChange(!field.checked)}
      disabled={field.disabled}
      aria-pressed={field.checked}
    >
      {!field.hideIcon &&
        (field.checked ? (
          <Eye className="h-3.5 w-3.5 mr-1" />
        ) : (
          <EyeOff className="h-3.5 w-3.5 mr-1" />
        ))}
      {field.label}
      {field.badgeCount != null && field.badgeCount > 0 && (
        <span
          className={cn(
            "ml-1.5 inline-flex items-center justify-center min-w-[18px] h-[18px] rounded-full text-[10px] font-semibold px-1",
            field.checked ? tone.badgeChecked : tone.badgeUnchecked,
          )}
        >
          {field.badgeCount}
        </span>
      )}
    </Button>
  );
}

function renderBulkField(field: Extract<FiltersPanelField, { kind: "bulk" }>) {
  return (
    <Button
      variant={field.enabled ? "default" : "outline"}
      size="sm"
      className="h-9 text-xs whitespace-nowrap"
      onClick={() => field.onChange(!field.enabled)}
    >
      <ListChecks className="h-3.5 w-3.5 mr-1" />
      {field.label ?? "Групповые операции"}
    </Button>
  );
}

function renderBulkWithSelectAll(
  field: Extract<FiltersPanelField, { kind: "bulk" }>,
  onSelectAll?: (activateBulk: boolean) => void,
  totalRowCount?: number,
  allSelected?: boolean,
  onClearSelection?: () => void,
) {
  // Переключаемся только когда очистку действительно дали: без обработчика
  // кнопка осталась бы «Снять выделение», которая ничего не снимает.
  const clearing = allSelected === true && onClearSelection != null;
  return (
    <div className="flex items-center gap-1.5">
      <Button
        variant={field.enabled ? "default" : "outline"}
        size="sm"
        className="h-9 text-xs whitespace-nowrap"
        onClick={() => field.onChange(!field.enabled)}
      >
        <ListChecks className="h-3.5 w-3.5 mr-1" />
        {field.label ?? "Групповые операции"}
      </Button>
      {onSelectAll && (
        <Button
          variant="outline"
          size="sm"
          className="h-9 text-xs whitespace-nowrap"
          onClick={() => (clearing ? onClearSelection() : onSelectAll(true))}
          disabled={totalRowCount === 0}
          title={totalRowCount === 0 ? "Нет заданий для выбора" : undefined}
        >
          {clearing
            ? "Снять выделение"
            : `Выделить все${totalRowCount != null && totalRowCount > 0 ? ` (${totalRowCount})` : ""}`}
        </Button>
      )}
    </div>
  );
}

export interface FiltersPanelOption {
  value: string;
  label: string;
}

export type FiltersPanelField =
  | {
      kind: "search";
      key: string;
      placeholder?: string;
      value: string;
      onChange: (value: string) => void;
      layoutSpan?: string;
    }
  | {
      kind: "select";
      key: string;
      placeholder?: string;
      value: string;
      options: FiltersPanelOption[];
      onChange: (value: string) => void;
      layoutSpan?: string;
    }
  | {
      kind: "toggle";
      key: string;
      label: string;
      disabled?: boolean;
      checked: boolean;
      onChange: (checked: boolean) => void;
      badgeCount?: number;
      /** Цветовая схема чипа; по умолчанию — нейтральная (primary). */
      tone?: ToggleTone;
      /** Скрыть иконку глаза (для цветных чипов-переключателей). */
      hideIcon?: boolean;
      layoutSpan?: string;
    }
  | {
      kind: "bulk";
      key: string;
      enabled: boolean;
      onChange: (enabled: boolean) => void;
      label?: string;
      layoutSpan?: string;
    }
  | {
      /**
       * Готовый узел вызывающего экрана: панель не знает, что это за контрол
       * (печать, фильтр периода), но ставит его в общий ряд полей — в порядке
       * массива, без разъезда по правому краю.
       */
      kind: "custom";
      key: string;
      node: ReactNode;
      layoutSpan?: string;
    };

export interface FiltersPanelProps {
  fields: FiltersPanelField[];
  onReset?: () => void;
  hasActiveFilters?: boolean;
  activeSummary?: {
    count: number;
    labels?: string[];
  };
  actions?: ReactNode;
  className?: string;
  /** When true, renders all fields, actions, and summary in a single flex row instead of a grid. */
  compact?: boolean;
  /** When provided, renders a "Выделить все" button next to bulk toggle. Callback receives true to activate bulk mode. */
  onSelectAll?: (activateBulk: boolean) => void;
  /**
   * Размер набора, который выделяет кнопка (страница/нарисованные строки), —
   * печатается как «Выделить все (N)». Не серверный итог: выделяется ровно то,
   * что клик действительно берёт.
   */
  totalRowCount?: number;
  /** Выделен весь набор: кнопка переключается в «Снять выделение». */
  allSelected?: boolean;
  /** Очистка выделения; без неё кнопка не переключается. */
  onClearSelection?: () => void;
}

export function FiltersPanel({
  fields,
  onReset,
  hasActiveFilters,
  activeSummary,
  actions,
  className,
  compact,
  onSelectAll,
  totalRowCount,
  allSelected,
  onClearSelection,
}: FiltersPanelProps) {
  const summaryCount = activeSummary?.count ?? 0;
  const summaryLabels = activeSummary?.labels ?? [];
  const showReset = onReset != null && hasActiveFilters != null;

  return (
    <div className={cn("rounded-lg border bg-card/60 p-3", className)}>
      {compact ? (
        <div className="flex items-center gap-2 flex-wrap">
          {fields.map((field) => (
            <div key={field.key} className={field.layoutSpan ?? "min-w-[160px] shrink-0"}>
              {field.kind === "custom" ? (
                field.node
              ) : field.kind === "toggle" ? (
                renderToggleField(field)
              ) : field.kind === "bulk" ? (
                onSelectAll
                  ? renderBulkWithSelectAll(field, onSelectAll, totalRowCount, allSelected, onClearSelection)
                  : renderBulkField(field)
              ) : field.kind === "search" ? (
                <div className="relative">
                  <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
                  <Input
                    value={field.value}
                    onChange={(e) => field.onChange(e.target.value)}
                    placeholder={field.placeholder ?? "Поиск..."}
                    className="h-9 pl-9 w-full"
                  />
                </div>
              ) : (
                <Select value={field.value} onValueChange={field.onChange}>
                  <SelectTrigger className="h-9 w-full">
                    <SelectValue placeholder={field.placeholder} />
                  </SelectTrigger>
                  <SelectContent>
                    {field.options.map((option) => (
                      <SelectItem key={`${field.key}:${option.value}`} value={option.value}>
                        {option.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
            </div>
          ))}

          {showReset && (
            <Button
              variant={hasActiveFilters ? "default" : "ghost"}
              size="sm"
              className="h-8 text-sm shrink-0"
              onClick={onReset}
            >
              <X className="mr-1 h-3.5 w-3.5" />
              Сбросить
            </Button>
          )}

          <div className="ml-auto flex items-center gap-2 flex-wrap">
            {actions}
          </div>

          {summaryCount > 0 && (
            <div className="flex items-center gap-1.5 flex-nowrap shrink-0">
              <span className="text-sm text-muted-foreground whitespace-nowrap">Активных фильтров: {summaryCount}</span>
              {summaryLabels.length > 0 &&
                summaryLabels.map((label, i) => (
                  <span key={i} className="px-2 py-0.5 bg-background border rounded-sm text-xs whitespace-nowrap">
                    {label}
                  </span>
                ))}
            </div>
          )}
        </div>
      ) : (
        <>
          <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-4 2xl:grid-cols-7">
            {fields.map((field) => (
              <div key={field.key} className={field.layoutSpan}>
                {field.kind === "custom" ? (
                  field.node
                ) : field.kind === "toggle" ? (
                  renderToggleField(field)
                ) : field.kind === "bulk" ? (
                  onSelectAll
                    ? renderBulkWithSelectAll(field, onSelectAll, totalRowCount, allSelected, onClearSelection)
                    : renderBulkField(field)
                ) : field.kind === "search" ? (
                  <div className="relative">
                    <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
                    <Input
                      value={field.value}
                      onChange={(e) => field.onChange(e.target.value)}
                      placeholder={field.placeholder ?? "Поиск..."}
                      className="h-9 pl-9"
                    />
                  </div>
                ) : (
                  <Select value={field.value} onValueChange={field.onChange}>
                    <SelectTrigger className="h-9">
                      <SelectValue placeholder={field.placeholder} />
                    </SelectTrigger>
                    <SelectContent>
                      {field.options.map((option) => (
                        <SelectItem key={`${field.key}:${option.value}`} value={option.value}>
                          {option.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                )}
              </div>
            ))}
          </div>

          <div className="mt-3 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 flex-wrap">{actions}</div>
            <div className="flex items-center gap-2 flex-wrap justify-end">
              {summaryCount > 0 && (
                <>
                  <span className="text-sm text-muted-foreground">Активных фильтров: {summaryCount}</span>
                  {summaryLabels.length > 0 && (
                    <div className="flex items-center gap-1.5 flex-wrap">
                      {summaryLabels.map((label, i) => (
                        <span key={i} className="px-2 py-0.5 bg-background border rounded-sm text-xs">
                          {label}
                        </span>
                      ))}
                    </div>
                  )}
                </>
              )}
              {showReset && (
                <Button
                  variant={hasActiveFilters ? "default" : "ghost"}
                  size="sm"
                  className="h-8 text-sm"
                  onClick={onReset}
                >
                  <X className="mr-1 h-3.5 w-3.5" />
                  Сбросить фильтры
                </Button>
              )}
            </div>
          </div>
        </>
      )}
    </div>
  );
}
