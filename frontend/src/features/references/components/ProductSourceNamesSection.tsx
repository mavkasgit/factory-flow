import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Trash2 } from "lucide-react";
import { Button } from "@/shared/ui/button";
import { Input } from "@/shared/ui/input";
import {
  addSourceName,
  deleteSourceName,
  getErrorMessage,
  listSourceNames,
} from "@/shared/api/products";
import { invalidateAfter } from "@/shared/api/cacheInvalidation";
import { queryKeys } from "@/shared/api/queryKeys";

/**
 * Блок «Внешние наименования» карточки артикула (#528, ADR-0089).
 *
 * Реестр живёт мимо общей кнопки «Сохранить»: это отдельный ресурс
 * (`source-names` API), поэтому добавление и удаление сохраняются сразу.
 * Ключ сопоставления (`name_norm`) считает сервер — форма отправляет сырой
 * текст, как его пишет источник.
 */
export function ProductSourceNamesSection({
  productId,
  readOnly = false,
}: {
  productId: number;
  readOnly?: boolean;
}) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<string | null>(null);

  const {
    data: names = [],
    isLoading,
    isError: isLoadError,
    error: loadError,
  } = useQuery({
    queryKey: queryKeys.products.sourceNames(productId),
    queryFn: () => listSourceNames(productId),
  });

  // Внешнее наименование — часть карточки артикула: после изменения реестра
  // обновляется и он, и сам список артикулов (домен `products`).
  const invalidate = () => {
    void invalidateAfter(queryClient, "productsChanged");
  };

  const addName = useMutation({
    mutationFn: (name: string) => addSourceName(productId, name),
    onSuccess: () => {
      setError(null);
      setDraft("");
      invalidate();
    },
    onError: (e) => setError(getErrorMessage(e)),
  });

  const removeName = useMutation({
    mutationFn: (sourceNameId: number) => deleteSourceName(productId, sourceNameId),
    onSuccess: () => {
      setError(null);
      invalidate();
    },
    onError: (e) => setError(getErrorMessage(e)),
  });

  const submit = () => {
    const name = draft.trim();
    if (!name || addName.isPending) return;
    addName.mutate(name);
  };

  return (
    <div
      className="rounded-lg border bg-muted/20 p-3 space-y-3"
      data-testid="product-source-names-section"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="text-sm font-medium">Внешние наименования</span>
        <span className="text-[11px] text-muted-foreground">Как называет источник 1С</span>
      </div>

      {!readOnly && (
        <div className="flex gap-2 items-stretch">
          <Input
            aria-label="Внешнее наименование"
            className="h-10 flex-1"
            placeholder="Например: Уголок 50*50 3,0 алюминий"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              // Enter при наборе через IME закрывает композицию.
              if (e.nativeEvent.isComposing || e.keyCode === 229) return;
              if (e.key === "Enter") {
                e.preventDefault();
                submit();
              }
            }}
            disabled={addName.isPending}
          />
          <Button
            type="button"
            className="h-10 bg-green-600 hover:bg-green-700 shrink-0"
            aria-label="Добавить внешнее наименование"
            onClick={submit}
            disabled={addName.isPending}
          >
            Добавить
          </Button>
        </div>
      )}

      {error && <p className="text-xs text-destructive">{error}</p>}

      <div>
        {isLoading ? (
          <p className="text-xs text-muted-foreground">Загрузка…</p>
        ) : isLoadError ? (
          <p className="text-xs text-destructive">
            Не удалось загрузить внешние наименования: {getErrorMessage(loadError)}
          </p>
        ) : names.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            Внешних наименований пока нет. Добавьте то, как позиция называется в 1С.
          </p>
        ) : (
          <ul className="space-y-1">
            {names.map((row) => (
              <li
                key={row.id}
                className="flex items-center gap-2 rounded-md border bg-background px-2 py-1"
              >
                <span className="text-sm min-w-0 flex-1 break-words">{row.name_raw}</span>
                {!readOnly && (
                  <button
                    type="button"
                    className="text-muted-foreground hover:text-destructive shrink-0"
                    aria-label={`Удалить ${row.name_raw}`}
                    title="Удалить внешнее наименование"
                    onClick={() => removeName.mutate(row.id)}
                    disabled={removeName.isPending}
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}
