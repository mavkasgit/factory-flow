/**
 * Список батчей импорта остатков с действиями над ними (ADR-0052, #232).
 *
 * Живёт только на отдельной странице «История импортов» (`/spg/import-history`):
 * в модалке импорта показывают итог текущей заливки, а прошлые батчи — здесь.
 *
 * Три действия различаются по смыслу (ADR-0052 п.5): «посмотреть» — прочитать
 * строки и текущий остаток; «откатить» — вернуть остатки к состоянию до
 * импорта зеркальными компенсациями; «удалить» — убрать запись из списка, не
 * трогая ledger.
 */
import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  Button,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DATA_TABLE_STYLES,
  FiltersPanel,
  Input,
  TABLE_ROW_DENSE,
  toast,
  type FiltersPanelField,
} from "@/shared/ui";
import { Loader2, Undo2 } from "lucide-react";
import { getErrorMessage } from "@/shared/api/client";
import { previewReverse } from "@/shared/api/actions";
import { invalidateAfter } from "@/shared/api/cacheInvalidation";
import { queryKeys } from "@/shared/api/queryKeys";
import {
  getStockImportBatch,
  getStockImportBatches,
  downloadStockImportBatchFile,
  hideStockImportBatch,
  importRollbackBlockerLabel,
  resolveImportRow,
  rollbackStockImportBatch,
  type StockImportBatch,
  type StockImportBatchDetail,
  type StockImportRow,
} from "@/shared/api/stockImportHistory";
import {
  searchProductsForAlias,
  suggestSourceNames,
  type SourceNameSuggestion,
} from "@/shared/api/products";
import { saveBlobAsFile } from "@/shared/lib/downloadFile";
import { usePermission } from "@/entities/auth";
import { fmtQty, fmtQtyPrecise } from "@/shared/lib/quantityFormat";
import {
  formatCompletedOperationsLabel,
  getRemainderImportOperations,
  type ImportOperationStep,
} from "@/shared/api/stock";
import { cn } from "@/shared/utils/cn";
import { ROW_TONE_TEXT, rowToneFill, type RowTone } from "@/shared/lib/rowTones";
import { DIALOG_SIZES } from "@/shared/lib/dialogSizes";
import { useDebouncedValue } from "@/shared/lib/useDebouncedValue";

/** Заглушка этапа для кода вне справочника: подписывать его надо, рисуя — нечем. */
const EMPTY_STEP = {
  sequence: 0,
  section_code: "",
  section_name: "",
  operation_code: null,
  operation_name: "",
  is_significant: true,
} satisfies ImportOperationStep;

/**
 * Ответ истории отдаёт коды операций (`completed_operations`), а читает их
 * оператор по названиям. Справочник `/stock/import/remainders/operations` — тот
 * же, что и у предпросмотра импорта, поэтому подпись строки истории совпадает
 * с подписью той же строки в превью. Кода, которого нет в справочнике, молча
 * терять нельзя — по нему видно, что маршрут не сошёлся, поэтому неизвестный
 * код печатается сам собой.
 */
function operationStagesByCode(
  ops: string[] | null,
  reference: ImportOperationStep[] | undefined,
): ImportOperationStep[] | undefined {
  if (!ops || !reference) return undefined;
  const byCode: Record<string, ImportOperationStep> = {};
  for (const step of reference) {
    if (step.operation_code) byCode[step.operation_code] = step;
  }
  // Порядок подписи — это порядок `completed_operations`, а не справочника.
  return ops.map((code, sequence) => {
    const step = byCode[code];
    return step ?? { ...EMPTY_STEP, sequence, operation_code: code, operation_name: code };
  });
}

function fmtDate(value: string | null): string {
  if (!value) return "—";
  return new Date(value).toLocaleString("ru-RU");
}

function statusLabel(batch: StockImportBatch): string {
  if (batch.status === "rolled_back") return "Отменен";
  if (batch.clear_existing) return "Залит (с очисткой склада)";
  return "Залит";
}

/**
 * Причина скрытия пишется в `stock_import_batches.delete_reason`, но поля для
 * неё в UI нет: оператору незачем её набирать, а в БД она нужна — отвечает на
 * вопрос «на каком основании запись спрятана». Кто именно скрыл, хранится рядом
 * в `deleted_by`.
 */
const HIDE_REASON = "Убрано из списка оператором";

/**
 * Размеры таблицы — общие токены проекта, а не свои: тот же набор берут
 * «Журнал действий», «Передачи» и остатки. Своя мелкая копия (11px и
 * `py-1.5`) выглядела на экране мельче соседних страниц и разъезжалась с ними
 * при любой правке плотности там.
 */
const HEADER_CELL = cn(
  DATA_TABLE_STYLES.headerRow,
  DATA_TABLE_STYLES.headerCell,
  TABLE_ROW_DENSE.headerCell,
);
const CELL = cn(TABLE_ROW_DENSE.cell, "align-middle");
const ROW_ACTION = TABLE_ROW_DENSE.actionButton;

/** Колонок в списке батчей: шесть, включая колонку действий без подписи. */
const COLUMN_COUNT = 6;

export function ImportHistoryPanel() {
  const queryClient = useQueryClient();
  const { canRollbackImport: canRollback, canResolveImportRow: canResolve } = usePermission();

  const [detailId, setDetailId] = useState<number | null>(null);
  const [rollbackTarget, setRollbackTarget] = useState<StockImportBatch | null>(null);
  const [hideTarget, setHideTarget] = useState<StockImportBatch | null>(null);
  // Поиск клиентский: список батчей отдаётся целиком (страниц у него нет),
  // поэтому фильтр живёт на уже загруженных строках и в запрос не уходит.
  const [search, setSearch] = useState("");

  const { data: batches, isLoading, error } = useQuery({
    queryKey: queryKeys.stock.importBatches(),
    queryFn: () => getStockImportBatches(),
  });

  const rollbackMutation = useMutation({
    mutationFn: ({ batchId, planToken }: { batchId: number; planToken: string }) =>
      rollbackStockImportBatch(batchId, planToken),
    onSuccess: async () => {
      await invalidateAfter(queryClient, "stockImportRolledBack");
    },
  });

  const hideMutation = useMutation({
    mutationFn: ({ batchId }: { batchId: number }) =>
      hideStockImportBatch(batchId, HIDE_REASON),
    onSuccess: async () => {
      await invalidateAfter(queryClient, "stockImportHidden");
    },
  });

  const downloadMutation = useMutation({
    mutationFn: async (batch: StockImportBatch) => {
      const blob = await downloadStockImportBatchFile(batch.batch_id);
      saveBlobAsFile(blob, batch.filename ?? "импорт-остатков.xlsx");
    },
    onError: (err: unknown) => {
      toast({
        title: `Не удалось скачать файл: ${getErrorMessage(err)}`,
        variant: "destructive",
      });
    },
  });

  /**
   * Отбор — по тому, что оператор видит в строке: файл, склад, состояние.
   * Серверных фильтров у истории импорта нет, а строк в ней десятки, не тысячи.
   */
  const visibleBatches = useMemo(() => {
    const query = search.trim().toLowerCase();
    const rows = batches ?? [];
    if (!query) return rows;
    return rows.filter((batch) =>
      [batch.filename ?? "", batch.location_name ?? "", statusLabel(batch)].some((value) =>
        value.toLowerCase().includes(query),
      ),
    );
  }, [batches, search]);

  const filterFields: FiltersPanelField[] = [
    {
      kind: "search",
      key: "search",
      value: search,
      onChange: setSearch,
      placeholder: "Поиск по файлу, складу, состоянию…",
      layoutSpan: "min-w-[260px] shrink-0",
    },
  ];

  return (
    <div className="space-y-1.5">
      <FiltersPanel
        compact
        fields={filterFields}
        onReset={() => setSearch("")}
        hasActiveFilters={search.trim().length > 0}
      />
      {error ? (
        <p className="text-sm text-destructive">
          Не удалось загрузить историю: {getErrorMessage(error)}
        </p>
      ) : (
        <div className={DATA_TABLE_STYLES.container}>
          <table className="w-full border-separate border-spacing-0 text-sm">
            <thead>
              <tr>
                <th className={HEADER_CELL}>Файл</th>
                <th className={HEADER_CELL}>Склад</th>
                <th className={HEADER_CELL}>Когда</th>
                <th className={HEADER_CELL}>Строки</th>
                <th className={HEADER_CELL}>Состояние</th>
                <th className={HEADER_CELL} />
              </tr>
            </thead>
            <tbody>
              {isLoading ? (
                <tr>
                  <td
                    colSpan={COLUMN_COUNT}
                    className={cn(CELL, "py-6 text-center text-sm text-muted-foreground")}
                  >
                    Загрузка истории…
                  </td>
                </tr>
              ) : visibleBatches.length === 0 ? (
                <tr>
                  <td
                    colSpan={COLUMN_COUNT}
                    className={cn(CELL, "py-6 text-center text-sm text-muted-foreground")}
                  >
                    {batches && batches.length > 0
                      ? "Ничего не найдено по поиску"
                      : "Импортов пока не было."}
                  </td>
                </tr>
              ) : (
                visibleBatches.map((batch) => {
                  const blockedLabel = importRollbackBlockerLabel(
                    batch.rollback_blocked_reason,
                  );
                  const rollbackEnabled = canRollback && batch.can_rollback;
                  // Отменённый батч читается как закрытый (общий тон `completed`):
                  // остатки уже вернулись, строка живёт только как запись истории.
                  const tone: RowTone = batch.status === "rolled_back" ? "completed" : "plain";
                  return (
                    <tr
                      key={batch.batch_id}
                      style={{ height: TABLE_ROW_DENSE.rowHeightPx }}
                      className={cn(rowToneFill(tone), ROW_TONE_TEXT[tone], "transition-colors")}
                    >
                      <td className={cn(CELL, "font-medium")}>
                        {batch.filename ?? (
                          <span className="text-muted-foreground font-normal">
                            {batch.legacy ? "файл не сохранился" : "из буфера"}
                          </span>
                        )}
                      </td>
                      <td className={CELL}>{batch.location_name ?? "—"}</td>
                      <td className={cn(CELL, "text-muted-foreground whitespace-nowrap")}>
                        {fmtDate(batch.created_at)}
                      </td>
                      <td className={cn(CELL, "tabular-nums whitespace-nowrap")}>
                        {batch.imported_rows}
                        {batch.skipped_rows > 0 ? ` / ${batch.skipped_rows} проп.` : ""}
                        {batch.skipped_zero_balance
                          ? ` (нулевой остаток: ${batch.skipped_zero_balance})`
                          : ""}
                      </td>
                      <td className={cn(CELL, "whitespace-nowrap")}>{statusLabel(batch)}</td>
                      <td className={CELL}>
                        <div className="flex items-center justify-end gap-1">
                          <Button
                            variant="ghost"
                            size="sm"
                            className={ROW_ACTION}
                            onClick={() => setDetailId(batch.batch_id)}
                          >
                            Посмотреть
                          </Button>
                          {batch.file_id != null && (
                            <Button
                              variant="ghost"
                              size="sm"
                              className={ROW_ACTION}
                              disabled={
                                downloadMutation.isPending &&
                                downloadMutation.variables?.batch_id === batch.batch_id
                              }
                              onClick={() => downloadMutation.mutate(batch)}
                            >
                              Скачать
                            </Button>
                          )}
                          <Button
                            variant="ghost"
                            size="sm"
                            className={ROW_ACTION}
                            disabled={!rollbackEnabled}
                            title={blockedLabel ?? undefined}
                            onClick={() => setRollbackTarget(batch)}
                          >
                            <Undo2 className="h-3.5 w-3.5 mr-1" />
                            Откатить
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            className={cn(ROW_ACTION, "text-destructive")}
                            disabled={!canRollback}
                            onClick={() => setHideTarget(batch)}
                          >
                            Удалить
                          </Button>
                        </div>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      )}


      {blockedLabelHint(batches) && (
        <p className="text-xs text-muted-foreground">
          {blockedLabelHint(batches)}
        </p>
      )}

      <ImportBatchDetailDialog
        batchId={detailId}
        canResolve={canResolve}
        onOpenChange={(next) => { if (!next) setDetailId(null); }}
      />

      <RollbackConfirmDialog
        batch={rollbackTarget}
        pending={rollbackMutation.isPending}
        error={rollbackMutation.error}
        onCancel={() => setRollbackTarget(null)}
        onConfirm={async () => {
          if (!rollbackTarget) return;
          try {
            await rollbackMutation.mutateAsync({
              batchId: rollbackTarget.batch_id,
              planToken: await mintPlanToken(rollbackTarget.action_id),
            });
            setRollbackTarget(null);
          } catch {
            // Ошибка уже в mutation.error — диалог остаётся открытым.
          }
        }}
      />

      <HideConfirmDialog
        batch={hideTarget}
        pending={hideMutation.isPending}
        error={hideMutation.error}
        onCancel={() => setHideTarget(null)}
        onConfirm={async () => {
          if (!hideTarget) return;
          try {
            await hideMutation.mutateAsync({
              batchId: hideTarget.batch_id,
            });
            setHideTarget(null);
          } catch {
            // Ошибка уже в mutation.error.
          }
        }}
      />
    </div>
  );
}

/** Подсказка под таблицей: почему часть батчей нельзя откатить. */
function blockedLabelHint(batches: StockImportBatch[] | undefined): string | null {
  if (!batches) return null;
  const notLast = batches.some(
    (b) => b.rollback_blocked_reason === "batch_not_last_for_location",
  );
  return notLast
    ? "Откатить можно только последний импорт по каждому складу — так остаток не вернётся к состоянию, которого на складе не было."
    : null;
}

/**
 * Токен предпросмотра для отката.
 *
 * Откат идёт через общий механизм Reversal, поэтому токен берётся оттуда же:
 * сервер проверяет его подпись и отпечаток мира, а не наш флаг. Отдельный
 * эндпоинт предпросмотра у батча не нужен — он и есть предпросмотр узла.
 */
async function mintPlanToken(actionId: number): Promise<string> {
  const preview = await previewReverse(actionId, false);
  if (preview.plan_token == null) {
    throw new Error(
      preview.blockers[0]?.detail ?? "Откат недоступен: есть блокировки",
    );
  }
  return preview.plan_token;
}

function ImportBatchDetailDialog({
  batchId,
  canResolve,
  onOpenChange,
}: {
  batchId: number | null;
  canResolve: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const [resolveRow, setResolveRow] = useState<StockImportRow | null>(null);

  const { data, isLoading, error } = useQuery({
    queryKey: queryKeys.stock.importBatch(batchId),
    queryFn: () => getStockImportBatch(batchId as number),
    enabled: batchId != null,
  });

  const { data: operations } = useQuery({
    queryKey: queryKeys.stock.remainderImportOperations(),
    queryFn: () => getRemainderImportOperations(),
    enabled: batchId != null,
  });

  return (
    <Dialog open={batchId != null} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-4xl">
        <DialogHeader>
          <DialogTitle className="text-base">
            {data ? `Импорт: ${data.batch.filename ?? "без файла"}` : "Импорт"}
          </DialogTitle>
        </DialogHeader>

        {isLoading ? (
          <div className="flex items-center gap-2 py-6 text-xs text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
            Загрузка строк…
          </div>
        ) : error ? (
          <p className="text-xs text-destructive">
            {getErrorMessage(error)}
          </p>
        ) : data ? (
          <div className="space-y-2">
            {data.batch.status === "rolled_back" && (
              <p className="text-[11px] text-amber-600 dark:text-amber-500">
                Импорт отменен {fmtDate(data.batch.rolled_back_at)} — эти строки уже
                не в остатках. «Текущий остаток» показывает, что осталось на
                складе сейчас.
              </p>
            )}
            {/* Ось ключа остатка (ADR-0055): без «Операций» две строки одного
                артикула, склада и размера с разными остатками читаются как
                дубль. Оба пустых состояния (`null` и `[]`) печатают прочерк:
                различаются строки, а не их подписи. */}
            <div className="max-h-[50vh] overflow-y-auto border border-border rounded-lg">
              <table className="w-full border-separate border-spacing-0 text-sm">
                <thead>
                  <tr>
                    <th className={HEADER_CELL}>Строка</th>
                    <th className={HEADER_CELL}>Код 1С</th>
                    <th className={HEADER_CELL}>Артикул</th>
                    <th className={HEADER_CELL}>Кол-во</th>
                    <th className={HEADER_CELL}>Метры</th>
                    <th className={HEADER_CELL}>Размер</th>
                    <th className={HEADER_CELL}>Склад</th>
                    <th className={HEADER_CELL}>Операции</th>
                    <th className={HEADER_CELL}>Текущий остаток</th>
                    <th className={HEADER_CELL}>Вердикт</th>
                  </tr>
                </thead>
                <tbody>
                  {data.rows.map((row) => (
                    <tr
                      key={row.row_id}
                      style={{ height: TABLE_ROW_DENSE.rowHeightPx }}
                      className="transition-colors hover:bg-muted/40"
                    >
                      <td className={cn(CELL, "text-muted-foreground tabular-nums")}>
                        {row.source_row_number}
                      </td>
                      <td className={cn(CELL, "font-mono tabular-nums whitespace-nowrap")}>
                        {row.source_code ?? "—"}
                      </td>
                      <td className={cn(CELL, "font-medium")}>
                        {row.product_sku ?? row.sku}
                        {row.matched_sku && row.matched_sku !== row.sku && (
                          <span className="text-xs font-normal text-muted-foreground">
                            {" "}(из «{row.sku}»)
                          </span>
                        )}
                      </td>
                      <td className={cn(CELL, "tabular-nums")}>{fmtQty(row.quantity)}</td>
                      <td className={cn(CELL, "tabular-nums whitespace-nowrap")}>
                        {fmtQtyPrecise(row.source_quantity_m)}
                      </td>
                      <td className={CELL}>{row.dimensions_label}</td>
                      <td className={CELL}>{row.target_section_name ?? "—"}</td>
                      <td className={cn(CELL, "text-muted-foreground")}>
                        {formatCompletedOperationsLabel(
                          row.completed_operations,
                          operationStagesByCode(row.completed_operations, operations),
                        )}
                      </td>
                      <td className={cn(CELL, "tabular-nums font-medium")}>
                        {fmtQty(row.current_balance)}
                      </td>
                      <td
                        className={cn(
                          CELL,
                          row.status === "invalid"
                            ? "text-destructive"
                            : "text-muted-foreground",
                        )}
                      >
                        {row.status === "invalid" ? (
                          <div className="flex flex-col items-start gap-1">
                            <span>{row.errors[0] ?? "не загружена"}</span>
                            {canResolve && (
                              <Button
                                variant="ghost"
                                size="sm"
                                className={cn(ROW_ACTION, "text-primary")}
                                onClick={() => setResolveRow(row)}
                              >
                                Сопоставить с артикулом
                              </Button>
                            )}
                          </div>
                        ) : (
                          "загружена"
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : null}

        <ResolveRowDialog
          key={resolveRow?.row_id ?? "none"}
          batchId={batchId}
          row={resolveRow}
          onOpenChange={(open) => {
            if (!open) setResolveRow(null);
          }}
          onResolved={(updated) => {
            if (batchId == null) return;
            // Строку обновляем ответом сервера сразу — диалог «Посмотреть» не
            // ждёт перезапроса; инвалидация подтягивает остальные экраны.
            queryClient.setQueryData<StockImportBatchDetail>(
              queryKeys.stock.importBatch(batchId),
              (previous) =>
                previous
                  ? {
                      ...previous,
                      rows: previous.rows.map((item) =>
                        item.row_id === updated.row_id ? updated : item,
                      ),
                    }
                  : previous,
            );
            void invalidateAfter(queryClient, "stockImportRowResolved");
          }}
        />
      </DialogContent>
    </Dialog>
  );
}

/**
 * Окно сопоставления нераспознанной строки с артикулом (#527, спека §7).
 *
 * Кандидаты — подсказки по внешнему наименованию (`source-name-suggestions`)
 * и поиск артикула по SKU/имени: оператор ищет одно и то же, поэтому список
 * один. Подсказка ничего не привязывает (ADR-0089 п.3): resolve уходит только
 * по клику, а состояние строки берётся из ответа сервера.
 */
function ResolveRowDialog({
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

function RollbackConfirmDialog({
  batch,
  pending,
  error,
  onCancel,
  onConfirm,
}: {
  batch: StockImportBatch | null;
  pending: boolean;
  error: unknown;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <AlertDialog open={batch != null} onOpenChange={(o) => { if (!o) onCancel(); }}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Откатить импорт остатков?</AlertDialogTitle>
          <AlertDialogDescription>
            Остатки вернутся к состоянию до этого импорта: зеркальными
            проводками будет снят приход этого батча
            {batch?.clear_existing
              ? " и возвращён материал, погашенный при очистке склада"
              : ""}
            . Запись в истории останется со статусом «Отменен».
          </AlertDialogDescription>
        </AlertDialogHeader>
        {error != null && (
          <p className="text-xs text-destructive">
            {getErrorMessage(error)}
          </p>
        )}
        <AlertDialogFooter>
          <AlertDialogCancel disabled={pending}>Отмена</AlertDialogCancel>
          <AlertDialogAction
            disabled={pending}
            onClick={(event) => {
              event.preventDefault();
              onConfirm();
            }}
          >
            {pending ? "Откат…" : "Откатить"}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

function HideConfirmDialog({
  batch,
  pending,
  error,
  onCancel,
  onConfirm,
}: {
  batch: StockImportBatch | null;
  pending: boolean;
  error: unknown;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <AlertDialog open={batch != null} onOpenChange={(o) => { if (!o) onCancel(); }}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Убрать импорт из списка?</AlertDialogTitle>
          <AlertDialogDescription>
            Это только скрывает запись из истории. Остатки и проводки не
            меняются, откат по-прежнему возможен через журнал действий. Для
            возврата остатков используйте «Откатить».
          </AlertDialogDescription>
        </AlertDialogHeader>
        {error != null && (
          <p className="text-xs text-destructive">
            {getErrorMessage(error)}
          </p>
        )}
        <AlertDialogFooter>
          <AlertDialogCancel disabled={pending}>Отмена</AlertDialogCancel>
          <AlertDialogAction
            disabled={pending}
            onClick={(event) => {
              event.preventDefault();
              onConfirm();
            }}
          >
            {pending ? "Удаление…" : "Убрать из списка"}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}