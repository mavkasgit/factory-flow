import React from "react";
import { ChevronRight } from "lucide-react";
import { cn } from "@/shared/utils/cn";

/** «1 длина», «2 длины», «5 длин». */
function lengthWord(count: number): string {
  const mod10 = count % 10;
  const mod100 = count % 100;
  if (mod10 === 1 && mod100 !== 11) return "длина";
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return "длины";
  return "длин";
}

/**
 * Переключатель дополнительных длин строки «Расчёта подвесов».
 *
 * Строка по умолчанию печатает одну подстроку — основную длину (ADR-0050,
 * поправка #532); остальные длины реестра раскрываются здесь. Кнопка стоит
 * инлайном после подписи длины, а не у края ячейки: ширина «Длины» задана
 * содержимым, и прижатая кнопка уезжала бы вместе с колонкой.
 */
export function HangerLengthsToggle({
  hidden,
  expanded,
  onToggle,
}: {
  /** Сколько длин спрятано в свёрнутом виде. */
  hidden: number;
  expanded: boolean;
  onToggle: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={expanded}
      title={expanded ? "Свернуть дополнительные длины" : "Показать дополнительные длины"}
      className="ml-2 inline-flex items-center gap-0.5 rounded-sm border border-dashed border-muted-foreground/40 px-1 py-0.5 align-middle text-[10px] font-medium text-muted-foreground hover:border-muted-foreground hover:text-foreground"
    >
      <ChevronRight className={cn("h-3 w-3 transition-transform", expanded && "rotate-90")} />
      {expanded ? "свернуть" : `ещё ${hidden} ${lengthWord(hidden)}`}
    </button>
  );
}
