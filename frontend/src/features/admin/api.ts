import { apiClient } from "@/shared/api/client"
import type { User, UserRole } from "@/entities/auth"

export interface CreateUserInput {
  username: string
  email: string
  full_name: string
  role: UserRole
  section_id: number | null
  section_ids?: number[]
  tab_number?: string | null
}

export interface UpdateUserInput {
  username?: string
  full_name?: string
  section_id?: number | null
  section_ids?: number[]
  is_active?: boolean
  tab_number?: string | null
}

export type ListUsersParams = {
  limit?: number
  offset?: number
  search?: string
  sort?: string
  role?: string
  is_active?: boolean
  full_name?: string
  email?: string
  section?: string
}

export type UsersListResponse = {
  users: User[]
  total: number
  limit: number
  offset: number
}


/** Получить список пользователей с пагинацией и фильтрами */
export async function listUsers(params: ListUsersParams = {}): Promise<UsersListResponse> {
  const { data } = await apiClient.get<UsersListResponse>("/users", { params })
  return data
}

/** Создать нового пользователя */
export async function createUser(payload: CreateUserInput): Promise<User> {
  const { data } = await apiClient.post<User>("/users", payload)
  return data
}

/** Обновить данные пользователя */
export async function updateUser(userId: number, payload: UpdateUserInput): Promise<User> {
  const { data } = await apiClient.patch<User>(`/users/${userId}`, payload)
  return data
}

// ─── Employees (HRMS sync) ──────────────────────────────────────────

export interface Employee {
  id: number
  hrms_id: number
  name: string
  tab_number: string | null
  position: string | null
  department: string | null
}

export type ListEmployeesParams = {
  limit?: number
  offset?: number
  search?: string
  sort?: string
  department?: string
}

/**
 * Колонка, для которой сервер отдаёт справочник значений попапера (#540).
 * Одна: только «Подразделение» сервер фильтрует; у остальных полей попапера
 * нет (ADR-0038 §4).
 */
export type EmployeeColumnValueField = "department"

/**
 * Параметры справочника — те же фильтры, что у списка, но без пагинации и
 * сортировки: они меняют страницу, а не домен значений.
 */
export type EmployeeColumnValuesParams = {
  column: EmployeeColumnValueField
  search?: string
  department?: string
  limit?: number
}

export type EmployeeColumnValuesResponse = {
  values: string[]
  /** Сколько различных значений в выборке — до нарезки `values` лимитом. */
  total: number
  truncated: boolean
}

export type EmployeeListResponse = {
  employees: Employee[]
  total: number
  limit: number
  offset: number
  synced_at: string | null
}

export type SyncDiffEntry = {
  id: number
  name: string
  tab_number: string | null
  position: string | null
  department: string | null
}

export type SyncChange = {
  before: SyncDiffEntry
  after: SyncDiffEntry
  fields: string[]
}

export type SyncDiff = {
  added: SyncDiffEntry[]
  removed: SyncDiffEntry[]
  changed: SyncChange[]
  unchanged_count: number
}

export type SyncPreviewResponse = {
  employees: SyncDiffEntry[]
  synced_at: string
  diff: SyncDiff
}

/** Получить список сотрудников из кеша */
export async function listEmployees(params: ListEmployeesParams = {}): Promise<EmployeeListResponse> {
  const { data } = await apiClient.get<EmployeeListResponse>("/employees", { params })
  return data
}

/** Справочник значений колонки сотрудников — по всей выборке, а не по странице */
export async function getEmployeeColumnValues(
  params: EmployeeColumnValuesParams,
): Promise<EmployeeColumnValuesResponse> {
  const { data } = await apiClient.get<EmployeeColumnValuesResponse>(
    "/employees/column-values",
    { params },
  )
  return data
}

/** Синхронизировать сотрудников из HRMS */
export async function syncEmployees(): Promise<EmployeeListResponse> {
  const { data } = await apiClient.post<EmployeeListResponse>("/employees/sync")
  return data
}

/** Предпросмотр синхронизации (diff без записи) */
export async function previewEmployeesSync(): Promise<SyncPreviewResponse> {
  const { data } = await apiClient.post<SyncPreviewResponse>("/employees/sync/preview")
  return data
}
