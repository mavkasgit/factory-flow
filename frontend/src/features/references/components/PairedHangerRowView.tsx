import React from "react";
import { Badge } from "@/shared/ui/badge";
import { TableCornerResetCell } from "@/shared/ui";
import { cn } from "@/shared/utils/cn";
import { fmtQtyPrecise } from "@/shared/lib/quantityFormat";
import { LIMITER_LABELS, visibleLengthLines, type HangerLengthLine, type PairedHangerCalcRow } from "../lib/hangerCalcRows";
import { DashCell } from "./DashCell";
import { HangerLineCell } from "./HangerLineCell";
import { HangerLengthsToggle } from "./HangerLengthsToggle";

/** Причина нулевого итога подстроки: пара не помещается по лимитам. */
const ZERO_TOTAL_REASON = "Итог 0: пара не помещается по лимитам — проверьте периметр и габариты";

/**
 * Парная строка A+B: одна на пару, внутри — подстроки по длинам пары
 * (ADR-0050). Правило то же, что у одиночной строки: разбивка печатается
 * по каждой длине, потому что считается от сырьевой длины этой подстроки.
 *
 * `rowSpan` здесь запрещён по той же причине, что и в `HangerCalcRowView`:
 * подстроки лежат стопкой в одной ячейке (`HangerLineCell`), `<tr>` у пары
 * одна, и `rowSpan` сдвинул бы вправо строку следующего артикула (#402).
 */
export function PairedHangerRowView({
  row,
  expanded = false,
  onToggleExpanded,
}: {
  row: PairedHangerCalcRow;
  /** Раскрыты ли дополнительные длины пары (ADR-0050, поправка #532). */
  expanded?: boolean;
  onToggleExpanded?: () => void;
}) {
  const rowInvalid = row.incompatibleReason != null;
  const shown = visibleLengthLines(row.lines, expanded);
  const showToggle = onToggleExpanded != null && shown.hidden > 0;
  const showPrimaryMark = expanded;

  const totalCell = (line: HangerLengthLine) => {
    if (line.total === 0) return <DashCell reason={ZERO_TOTAL_REASON} danger />;
    if (line.total != null) return <span className="font-medium">{fmtQtyPrecise(line.total)}</span>;
    return <DashCell reason={line.totalReason} danger={rowInvalid} />;
  };
  const breakdownCell = (line: HangerLengthLine, value: number | null | undefined) =>
    line.result ? fmtQtyPrecise(value) : <DashCell reason={line.breakdownReason} danger={rowInvalid} />;
  const limiterCell = (line: HangerLengthLine) =>
    line.result && line.total !== 0 && line.result.limiter
      ? LIMITER_LABELS[line.result.limiter]
      : <DashCell reason={line.breakdownReason} danger={rowInvalid} />;
  // Занятая площадь подвеса парой: площадь одной пары × итог этой длины
  // (см. `HangerCalcRowView` — колонка показывает результат, а не делитель).
  const areaCell = (line: HangerLengthLine) =>
    line.result && line.total != null && line.total !== 0 && line.result.area_m2 != null
      ? (line.total * line.result.area_m2).toFixed(3)
      : <DashCell reason={line.breakdownReason} danger={rowInvalid} />;

  return (
    <tr className={cn("hover:bg-muted/50", rowInvalid && "bg-red-50 hover:bg-red-100/60")}>
      <td className="px-4 py-1 align-top">
        <div className="flex items-center gap-1.5 flex-wrap">
          <span className="font-medium">{row.label}</span>
          {row.auto ? <Badge variant="secondary" className="text-xs bg-emerald-100">авто</Badge> : <Badge variant="secondary" className="text-xs">ручное</Badge>}
          <Badge variant="secondary" className="text-xs bg-purple-100">Парная</Badge>
        </div>
        {(row.productA.name || row.productB.name) && (
          <span
            className="mt-0.5 block max-w-56 truncate text-xs text-muted-foreground"
            title={[row.productA.name, row.productB.name].filter(Boolean).join(" + ")}
          >
            {[row.productA.name, row.productB.name].filter(Boolean).join(" + ")}
          </span>
        )}
      </td>
      <td className="px-4 py-1 align-top">
        {row.perimeterSum != null ? <span className="text-muted-foreground">{row.perimeterSum}</span> : <DashCell reason={row.incompatibleReason} danger={rowInvalid} />}
      </td>
      <td className="px-4 py-1 align-top">
        {row.widthSum != null ? <span className="text-muted-foreground">{row.widthSum}</span> : <DashCell reason={row.incompatibleReason} danger={rowInvalid} />}
      </td>
      <HangerLineCell
        lines={shown.lines}
        render={(line, index) => (
          <span className="whitespace-nowrap">
            {line.lengthLabel}
            {showPrimaryMark && line.isPrimary && (
              <span className="ml-1.5 rounded-sm bg-primary px-1 py-0.5 text-[10px] font-semibold text-primary-foreground">основная</span>
            )}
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
