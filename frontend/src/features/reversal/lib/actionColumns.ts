/**
 * Описание колонок журнала «Отмена действий» — единственное место, где
 * объявляется, что это за колонка, как она фильтруется и каким параметром
 * уезжает в запрос (#309, ADR-0030, ADR-0037/0038).
 *
 * Сервер `GET /api/actions` понимает фильтры `action_type` и `status`
 * (`backend/app/reversal/api.py`) и общий `?sort=` (ADR-0034, #541). Поэтому
 * `filterField` объявлен у двух колонок, а `sortField` — у всех данных:
 * у служебной «Операции» серверной колонки нет, и стрелка там соврала бы.
 */
import type { ActionColumnValueField } from "@/shared/api/actions";
import type { ColumnSpec } from "@/shared/lib/columnSpecs";
import type { RowTone } from "@/shared/lib/rowTones";
import { actionJournalLabels } from "@/shared/lib/generated-labels";

/**
 * Поля колонок журнала: фильтр объявлен только у двух, сортировка — у всех
 * данных. Таблица «поле → выражение SQL» на сервере держит ровно этот набор
 * (`_ACTIONS_SORT_COLUMNS`); поле вне её — 400, а не тихий фолбэк (ADR-0034).
 */
export type ActionField =
  | "id"
  | "actionType"
  | "object"
  | "actor"
  | "status"
  | "createdAt";

export type ActionColumn = ColumnSpec<ActionField, ActionField> & {
  id: string;
  label: string;
  /** Класс `<th>` сверх общего: ширина и выравнивание. */
  headerClassName?: string;
};

/**
 * Поле колонки → колонка справочника значений (#541). Справочник есть только
 * у колонок с попапером; остальные значения в список не отдают.
 */
export const ACTION_COLUMN_VALUE_FIELD: Partial<
  Record<ActionField, ActionColumnValueField>
> = {
  actionType: "action_type",
  status: "status",
};

/**
 * Подпись типа действия по коду вида `transfer_send`. Неизвестный код
 * показывается как есть: сервер отдаёт строкой, и новый вид действия в бэке не
 * должен ни ронять раздел, ни печататься пустотой.
 */
export function actionTypeLabel(actionType: string): string {
  return actionJournalLabels[actionType] ?? actionType;
}

/**
 * Подпись статуса. Она же уходит в фильтр колонки, поэтому живёт здесь, а не
 * тернарником в шапке: фильтр предлагал бы «Отменено», а в строке стояло бы
 * что-то другое.
 */
const STATUS_LABELS: Record<string, string> = {
  active: "Активно",
  reversed: "Отменено",
  amended: "Изменено",
  purged: "Очищено",
};

export function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? status;
}

/**
 * Тон строки по статусу действия (#309).
 *
 * Тон — не «цвет статуса», а ответ на вопрос «можно ли с этим действием ещё
 * что-то сделать»: `active` — живая, её отменяют; `amended` — вмешались;
 * `reversed` — погашена (зачёркивание приезжает из `ROW_TONE_TEXT.completed`);
 * `purged` — ждёт разбора. Неизвестный статус получает `plain`: новый статус
 * в бэке не должен красить строку наугад.
 */
const STATUS_TONES: Record<string, RowTone> = {
  active: "active",
  amended: "activeRunning",
  reversed: "completed",
  purged: "waiting",
};

export function getActionTone(status: string): RowTone {
  return STATUS_TONES[status] ?? "plain";
}

/**
 * Вариант бейджа статуса. Подпись и цвет живут рядом по одной причине: в
 * журнале их читали в двух разных словарях, и «Очищено» могло оказаться
 * зелёным рядом с «Активно».
 */
const STATUS_BADGE_VARIANTS: Record<string, "success" | "secondary" | "warning"> = {
  active: "success",
  amended: "warning",
  reversed: "secondary",
  purged: "secondary",
};

/**
 * Бейдж статуса строки. Статус приходит с сервера строкой: без фолбэка
 * незнакомое значение (новый статус в бэке) уронило бы весь раздел в
 * errorElement, а не одну ячейку.
 */
export function statusBadge(status: string): {
  label: string;
  variant: "success" | "secondary" | "warning";
} {
  return { label: statusLabel(status), variant: STATUS_BADGE_VARIANTS[status] ?? "secondary" };
}

/**
 * Общий кусок класса шапки для колонок с фильтром: попапер занимает всю
 * ячейку, и штатный отступ `p-2` из `DATA_TABLE_STYLES.headerCell` развёл бы
 * его с подписью соседних колонок.
 */
const filterable = "p-0 text-left";

/**
 * Порядок колонок совпадает с порядком в шапке и в теле таблицы. Служебная
 * колонка «Операции» объявлена здесь же, иначе `map` по описанию её потерял бы.
 */
export const actionColumns: ActionColumn[] = [
  {
    id: "id",
    label: "ID",
    headerClassName: "w-[6%]",
    // Номер сортируется, но не фильтруется: `action_id` в контракте
    // `GET /api/actions` нет, и попапер молчал бы, никуда не уехав.
    sortField: "id",
  },
  {
    id: "actionType",
    label: "Действие",
    headerClassName: `${filterable} w-[20%]`,
    filterField: "actionType",
    sortField: "actionType",
    apiParam: "action_type",
    // Оператор выбирает вид действия из списка, а не ищет подстроку в подписи.
    exactMatch: true,
    valueLabel: actionTypeLabel,
  },
  {
    id: "object",
    label: "Объект",
    headerClassName: "w-[10%]",
    // Сортируется по `ref_id`; у действий без объекта (import_remainders)
    // значение пустое и уезжает в конец при любом направлении.
    sortField: "object",
  },
  { id: "actor", label: "Инициатор", headerClassName: "w-[16%]", sortField: "actor" },
  {
    id: "status",
    label: "Статус",
    headerClassName: `${filterable} w-[12%]`,
    filterField: "status",
    sortField: "status",
    apiParam: "status",
    exactMatch: true,
    valueLabel: statusLabel,
  },
  {
    id: "createdAt",
    label: "Создано",
    headerClassName: "w-[16%]",
    // Фильтра нет: сервер не принимает диапазон дат для журнала действий,
    // а попапер одного момента времени не фильтровал бы ничего.
    sortField: "createdAt",
  },
  { id: "operations", label: "Операции", headerClassName: "w-[10%] text-right" },
];
