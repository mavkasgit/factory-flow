import React from "react";
import { Check, Loader2 } from "lucide-react";
import { Badge } from "@/shared/ui/badge";
import { TableCornerResetCell } from "@/shared/ui";
import { cn } from "@/shared/utils/cn";
import type { Product } from "@/shared/api/products";
import { fmtQtyPrecise } from "@/shared/lib/quantityFormat";
import { LIMITER_LABELS, visibleLengthLines, type HangerCalcRow, type HangerLengthLine } from "../lib/hangerCalcRows";
import { DashCell } from "./DashCell";
import { HangerFieldCell } from "./HangerFieldCell";
import { HangerLineCell } from "./HangerLineCell";
import { HangerLengthsToggle } from "./HangerLengthsToggle";

export type RowSaveState = { status: "saving" } | { status: "saved" } | { status: "error"; message: string };

/** Причина нулевого итога подстроки: профиль не помещается по лимитам. */
const ZERO_TOTAL_REASON = "Итог 0: профиль не помещается по лимитам — проверьте периметр и габарит";

/** Пометка основной длины: её выбирает пользователь (ADR-0013). */
function PrimaryMark({ isPrimary }: { isPrimary: boolean }) {
  if (!isPrimary) return null;
  return <span className="ml-1.5 rounded-sm bg-primary px-1 py-0.5 text-[10px] font-semibold text-primary-foreground">основная</span>;
}

/**
 * Строка таблицы «Расчёт подвесов»: одна на артикул, внутри — подстроки по
 * длинам (ADR-0050). Ячейки артикула, периметра и габарита принадлежат
 * артикулу и стоят по одной на строку; колонки длины и разбивки печатают по
 * подстроке, и своя разбивка у своей длины.
 *
 * `rowSpan` здесь запрещён: подстроки печатаются стопкой внутри одной ячейки
 * (`HangerLineCell`), `<tr>` у артикула одна, и `rowSpan` растянулся бы на
 * строку следующего артикула — его ячейки браузер поставил бы после занятых
 * колонок, и вся строка уехала бы вправо на три колонки (#402).
 */
export function HangerCalcRowView({
  row,
  saveState,
  readOnly,
  onEdit,
  onCommit,
  expanded = false,
  onToggleExpanded,
}: {
  row: HangerCalcRow;
  saveState: RowSaveState | undefined;
  readOnly: boolean;
  onEdit: (product: Product) => void;
  onCommit: (product: Product, field: "perimeter_mm" | "mount_width_mm", value: number | null) => Promise<void>;
  /** Раскрыты ли дополнительные длины строки (ADR-0050, поправка #532). */
  expanded?: boolean;
  onToggleExpanded?: () => void;
}) {
  const { product } = row;
  const rowInvalid = row.incompatibleReason != null;
  const shown = visibleLengthLines(row.lines, expanded);
  const showToggle = onToggleExpanded != null && shown.hidden > 0;
  // Бейдж «основная» нужен только там, где видно несколько длин: в свёрнутой
  // строке других длин нет, и пометка повторяет то, что и так единственное.
  const showPrimaryMark = expanded;

  const totalCell = (line: HangerLengthLine) => {
    if (line.total === 0) return <DashCell reason={ZERO_TOTAL_REASON} danger />;
    if (line.total != null) return <span className="font-medium">{fmtQtyPrecise(line.total)}</span>;
    return <DashCell reason={line.totalReason} danger={rowInvalid} />;
  };
  // Разбивка печатается там, где у подстроки есть результат расчёта; в
  // ручном режиме его нет by design, и причину называет сама подстрока.
  const breakdownCell = (line: HangerLengthLine, value: number | null | undefined) =>
    line.result ? fmtQtyPrecise(value) : <DashCell reason={line.breakdownReason} danger={rowInvalid} />;
  const limiterCell = (line: HangerLengthLine) =>
    line.result && line.total !== 0 && line.result.limiter
      ? LIMITER_LABELS[line.result.limiter]
      : <DashCell reason={line.breakdownReason} danger={rowInvalid} />;
  // Занятая площадь подвеса: площадь одной штуки × итог этой длины, то есть
  // сколько из лимита 13 м² подвес реально несёт. Площадь одной штуки —
  // делитель лимита, а не ответ: 0,518 м² рядом с «Итог 25» читались как
  // «подвес занят на 0,5 м²», хотя он занят на 12,96.
  const areaCell = (line: HangerLengthLine) =>
    line.result && line.total != null && line.total !== 0 && line.result.area_m2 != null
      ? (line.total * line.result.area_m2).toFixed(3)
      : <DashCell reason={line.breakdownReason} danger={rowInvalid} />;

  return (
    <tr className={cn("hover:bg-muted/50", rowInvalid && "bg-red-50 hover:bg-red-100/60")}>
      <td className="px-4 py-1 align-top">
        <div className="flex items-center gap-1.5 flex-wrap">
          <button
            type="button"
            className="font-medium hover:underline text-left"
            onClick={() => onEdit(product)}
          >
            {product.sku}
          </button>
          {row.auto
            ? <Badge variant="secondary" className="text-xs bg-emerald-100">авто</Badge>
            : <Badge variant="secondary" className="text-xs">ручное</Badge>}
          {product.is_paired_profile && (
            <Badge variant="secondary" className="text-xs bg-purple-100">Парный</Badge>
          )}
        </div>
        {saveState?.status === "saving" && (
          <span className="flex items-center gap-1 text-xs text-muted-foreground mt-0.5">
            <Loader2 className="h-3 w-3 animate-spin" /> сохраняется…
          </span>
        )}
        {saveState?.status === "saved" && (
          <span className="flex items-center gap-1 text-xs text-emerald-700 mt-0.5">
            <Check className="h-3 w-3" /> сохранено
          </span>
        )}
        {saveState?.status === "error" && (
          <span className="block text-xs text-destructive mt-0.5 max-w-56" title={saveState.message}>
            ошибка: {saveState.message}
          </span>
        )}
        {product.name && (
          <span
            className="mt-0.5 block max-w-56 truncate text-xs text-muted-foreground"
            title={product.name}
          >
            {product.name}
          </span>
        )}
      </td>
      <td className="px-4 py-1 align-top">
        <HangerFieldCell
          value={product.perimeter_mm}
          disabled={readOnly}
          rowInvalid={rowInvalid}
          invalidReason={row.incompatibleReason}
          onCommit={(next) => onCommit(product, "perimeter_mm", next)}
          ariaLabel={`Периметр для ${product.sku}`}
        />
      </td>
      <td className="px-4 py-1 align-top">
        <HangerFieldCell
          value={product.mount_width_mm}
          disabled={readOnly}
          rowInvalid={rowInvalid}
          invalidReason={row.incompatibleReason}
          onCommit={(next) => onCommit(product, "mount_width_mm", next)}
          ariaLabel={`Габарит для ${product.sku}`}
        />
      </td>
      <HangerLineCell
        lines={shown.lines}
        render={(line, index) => (
          <span className="whitespace-nowrap">
            {line.lengthLabel}
            {showPrimaryMark && <PrimaryMark isPrimary={line.isPrimary} />}
            {index === 0 && showToggle && (
              <HangerLengthsToggle
                hidden={shown.hidden}
                expanded={expanded}
                onToggle={onToggleExpanded!}
              />
            )}
          </span>
        )}
      />
      <HangerLineCell lines={shown.lines} render={(line) => breakdownCell(line, line.result?.by_area)} />
      <HangerLineCell lines={shown.lines} render={(line) => breakdownCell(line, line.result?.by_size)} />
      <HangerLineCell lines={shown.lines} render={totalCell} />
      <HangerLineCell lines={shown.lines} render={limiterCell} />
      <HangerLineCell lines={shown.lines} render={areaCell} />
      <TableCornerResetCell />
    </tr>
  );
}
