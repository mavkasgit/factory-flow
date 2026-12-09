import type { ImportTemplateColumnMapping } from "@/shared/api/importTemplates";

/** Настройки подвесов, выведенные из `column_mapping._config` шаблона. */
export type ImportTemplateConfig = {
  defaultNormalizeHanger: boolean;
  showHangerToggle: boolean;
};

/** Минимум шаблона, который нужен резолверу (полный `ImportTemplate` подходит). */
export type ImportTemplateConfigSource = {
  column_mapping?: ImportTemplateColumnMapping | null;
};

const DEFAULT_CONFIG: ImportTemplateConfig = {
  defaultNormalizeHanger: true,
  showHangerToggle: true,
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Не-булево значение (строка, число, null) — дефолт: конфиг приходит из JSON без схемы. */
function readBoolean(value: unknown, fallback: boolean): boolean {
  return typeof value === "boolean" ? value : fallback;
}

/**
 * Конфиг шаблона из `column_mapping._config`. Остальные шаблоны (нет `_config`
 * или он битый) получают дефолт `true`/`true` — прежнее поведение подвесов.
 */
export function getImportTemplateConfig(
  template: ImportTemplateConfigSource | null | undefined,
): ImportTemplateConfig {
  const mapping: unknown = template?.column_mapping;
  const rawConfig = isRecord(mapping) ? mapping._config : undefined;
  if (!isRecord(rawConfig)) return { ...DEFAULT_CONFIG };

  return {
    defaultNormalizeHanger: readBoolean(rawConfig.default_normalize_hanger, true),
    showHangerToggle: readBoolean(rawConfig.show_hanger_toggle, true),
  };
}
