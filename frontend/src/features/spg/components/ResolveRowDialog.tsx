/**
 * Окно сопоставления нераспознанной строки с артикулом (#527, спека §7).
 *
 * Кандидаты — подсказки по внешнему наименованию (`source-name-suggestions`)
 * и поиск артикула по SKU/имени: оператор ищет одно и то же, поэтому список
 * один. Подсказка ничего не привязывает (ADR-0089 п.3): resolve уходит только
 * по клику, а состояние строки берётся из ответа сервера.
 */
import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Loader2 } from "lucide-react";

import {
  Button,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  Input,
} from "@/shared/ui";
import { getErrorMessage } from "@/shared/api/client";
import { queryKeys } from "@/shared/api/queryKeys";
import {
  resolveImportRow,
  type StockImportRow,
} from "@/shared/api/stockImportHistory";
import {
  searchProductsForAlias,
  suggestSourceNames,
  type SourceNameSuggestion,
} from "@/shared/api/products";
import { DIALOG_SIZES } from "@/shared/lib/dialogSizes";
import { useDebouncedValue } from "@/shared/lib/useDebouncedValue";
import { cn } from "@/shared/utils/cn";

export function ResolveRowDialog({
  batchId,
  row,
  onOpenChange,
  onResolved,
}: {
  batchId: number | null;
  row: StockImportRow | null;
  onOpenChange: (open: boolean) => void;
  onResolved: (row: StockImportRow) => void;
}) {
  // Поиск начинается с того, как позицию назвал источник: оператору остаётся
  // проверить список, а не перепечатывать наименование из файла.
  const [text, setText] = useState(sourceRowSearchText(row));
  const query = useDebouncedValue(text.trim());
  const [resolved, setResolved] = useState<StockImportRow | null>(null);

  const {
    data: candidates,
    isFetching,
    error: candidatesError,
  } = useQuery({
    queryKey: queryKeys.products.sourceNameSuggestions(query),
    queryFn: () => loadResolveCandidates(query),
    enabled: row != null && query.length > 0,
  });

  const mutation = useMutation({
    mutationFn: (candidate: SourceNameSuggestion) => {
      if (batchId == null || row == null) {
        throw new Error("Строка импорта не выбрана");
      }
      return resolveImportRow(batchId, row.row_id, candidate.id);
    },
    onSuccess: (updated) => {
      setResolved(updated);
      onResolved(updated);
    },
  });

  return (
    <Dialog open={row != null} onOpenChange={onOpenChange}>
      <DialogContent className={cn(DIALOG_SIZES.md.width, DIALOG_SIZES.md.height)}>
        <DialogHeader>
          <DialogTitle className="text-base">Сопоставить строку с артикулом</DialogTitle>
          <DialogDescription>
            {row?.sku.trim() ? `Источник назвал позицию «${row.sku}».` : ""} Выбор
            оператора записывает это наименование за артикулом: следующий импорт
            найдёт позицию без оператора. Если строка была в реестре исключений,
            запись оттуда будет снята.
          </DialogDescription>
        </DialogHeader>

        {resolved ? (
          <div className="space-y-2">
            <p className="text-sm">
              Строка сопоставлена с артикулом{" "}
              <span className="font-mono font-medium">
                {resolved.matched_sku ?? resolved.product_sku}
              </span>
              {resolved.product_name ? ` — ${resolved.product_name}` : ""}. Следующий
              импорт найдёт эту позицию сам.
            </p>
            {resolved.warnings.length > 0 && (
              <ul className="space-y-1 text-xs text-amber-600 dark:text-amber-500">
                {resolved.warnings.map((warning) => (
                  <li key={warning}>{warning}</li>
                ))}
              </ul>
            )}
            <div className="flex justify-end">
              <Button size="sm" onClick={() => onOpenChange(false)}>
                Готово
              </Button>
            </div>
          </div>
        ) : (
          <div className="space-y-2">
            <Input
              aria-label="Текст строки или артикул"
              value={text}
              onChange={(event) => setText(event.target.value)}
              placeholder="Наименование из файла или артикул"
            />
            {mutation.error != null && (
              <p role="alert" className="text-xs text-destructive">
                {resolveRowErrorMessage(mutation.error)}
              </p>
            )}
            {candidatesError != null && (
              <p role="alert" className="text-xs text-destructive">
                Не удалось загрузить кандидатов: {getErrorMessage(candidatesError)}
              </p>
            )}
            {query.length === 0 ? (
              <p className="text-xs text-muted-foreground">
                Введите наименование или артикул.
              </p>
            ) : isFetching && candidates == null ? (
              <p className="flex items-center gap-2 text-xs text-muted-foreground">
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                Поиск…
              </p>
            ) : (candidates ?? []).length === 0 ? (
              <p className="text-xs text-muted-foreground">
                Ничего не найдено. Уточните запрос.
              </p>
            ) : (
              <ul className="max-h-[40vh] divide-y divide-border overflow-y-auto rounded-lg border border-border">
                {(candidates ?? []).map((candidate) => (
                  <li key={candidate.id}>
                    <button
                      type="button"
                      className="flex w-full items-center gap-2 px-2 py-1.5 text-left text-sm transition-colors hover:bg-muted/60 disabled:opacity-60"
                      disabled={mutation.isPending}
                      onClick={() => mutation.mutate(candidate)}
                    >
                      <span className="font-mono font-medium">{candidate.sku}</span>
                      <span className="text-muted-foreground">{candidate.name}</span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
            {mutation.isPending && (
              <p className="flex items-center gap-2 text-xs text-muted-foreground">
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                Сопоставление…
              </p>
            )}
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

/**
 * Стартовый текст поиска по строке импорта.
 *
 * У ручного шаблона источник называет позицию в ячейке «Артикул» (`sku`).
 * У ОСВ эта ячейка до матча пуста («Артикул появится после матча»), а
 * наименование лежит в исходных значениях строки: подсказка ищет имя артикула
 * внутри текста, поэтому склеенные ячейки дают тот же набор кандидатов. Что
 * именно записать в реестр, решает сервер по своей строке — здесь только
 * стартовый запрос, а не ключ привязки.
 */
function sourceRowSearchText(row: StockImportRow | null): string {
  if (row == null) return "";
  const sku = row.sku.trim();
  if (sku) return sku;
  return row.raw_values
    .map((cell) => cell.trim())
    .filter(Boolean)
    .join(" ");
}

/**
 * Кандидаты для сопоставления: подсказки по имени источника и поиск артикула.
 *
 * Два источника потому, что подсказка ищет имя артикула внутри текста строки,
 * а сокращённые написания («Кр.труба 20мм») так не находятся — их оператор
 * добирает поиском по SKU. Список склеивается по `id`: один артикул — одна
 * строка, порядок подсказок сохраняется.
 */
async function loadResolveCandidates(text: string): Promise<SourceNameSuggestion[]> {
  const [suggested, found] = await Promise.all([
    suggestSourceNames(text),
    searchProductsForAlias(text, { limit: 10 }),
  ]);
  const byId = new Map<number, SourceNameSuggestion>();
  for (const item of [...suggested, ...found]) {
    if (!byId.has(item.id)) {
      byId.set(item.id, { id: item.id, sku: item.sku, name: item.name });
    }
  }
  return [...byId.values()];
}

/**
 * Текст ошибки сопоставления.
 *
 * Сервер кладёт причину объектом (`{code, error, product_sku, conflicting_sku}`),
 * а `getErrorMessage` на объекте печатает «[object Object]». Конфликт привязки
 * обязан читаться словами и с обоими SKU (спека §8 п.4): сперва текст сервера,
 * затем собранный из кодов, и только потом общий путь.
 */
function resolveRowErrorMessage(error: unknown): string {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response
    ?.data?.detail;
  if (detail && typeof detail === "object") {
    const fields = detail as Record<string, unknown>;
    const serverText = typeof fields.error === "string" ? fields.error.trim() : "";
    if (serverText) return serverText;
    const chosen = typeof fields.product_sku === "string" ? fields.product_sku : null;
    const bound = typeof fields.conflicting_sku === "string" ? fields.conflicting_sku : null;
    if (chosen && bound) {
      return `Выбран ${chosen}, но привязка уже есть у ${bound}: перепривязка — отдельное действие`;
    }
  }
  return getErrorMessage(error);
}
