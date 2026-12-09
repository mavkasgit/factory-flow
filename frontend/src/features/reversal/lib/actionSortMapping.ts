import type { SortConfig } from "@/shared/hooks/useTableQueryEngine";
import { buildSortParam } from "@/shared/lib/sortQueryParam";

import type { ActionField } from "./actionColumns";

/**
 * Поля сортировки, которые принимает `GET /api/actions` (#541, ADR-0034).
 *
 * Источник истины — `_ACTIONS_SORT_COLUMNS` в `backend/app/reversal/api.py`.
 * Поле вне таблицы сервер отвергает `400`, поэтому экран не должен отправлять
 * ни одного имени, которого там нет. Имена колонок экрана и поля API
 * различаются (`object` — это `ref_id`, `createdAt` — `created_at`), и
 * подставлять одно вместо другого нельзя: сервер отсортировал бы не ту
 * колонку, о которой говорит шапка.
 */
export const ACTION_SORT_FIELD_TO_API = {
  id: "id",
  actionType: "action_type",
  object: "ref_id",
  actor: "actor",
  status: "status",
  createdAt: "created_at",
} as const;

export type ActionApiSortField =
  (typeof ACTION_SORT_FIELD_TO_API)[ActionField];

const SORT_FIELD_TO_API: Partial<Record<ActionField, ActionApiSortField>> =
  ACTION_SORT_FIELD_TO_API;

/**
 * Поле колонки → поле, принимаемое API. `undefined` — сервер не сортирует по
 * этой колонке, и отправлять её в `sort` нельзя.
 */
export function mapActionSortFieldToApi(
  field: ActionField,
): ActionApiSortField | undefined {
  return SORT_FIELD_TO_API[field];
}

/**
 * Строка `?sort=...` по всем выбранным приоритетам, от старшего к младшему.
 * Пустой набор не даёт параметра вовсе: тогда действует серверный дефолт
 * `id:desc`, прежний порядок журнала.
 */
export function buildActionSortParam(
  sortConfigs: SortConfig<ActionField>[],
): string | undefined {
  return buildSortParam(sortConfigs, mapActionSortFieldToApi);
}
