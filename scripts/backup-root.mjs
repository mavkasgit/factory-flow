// Корень точек восстановления для Node-скриптов (зеркало scripts/backup_root.py).
//
// `<KTM_BACKUP_ROOT>` хранит слепки dev-БД и артефакты changeset вне
// репозитория и вне `data/`: инцидент 2026-12-10 показал, что предохранитель
// внутри зоны поражения не спасает (ADR-0026 §5). Python-скрипты берут тот же
// дефолт из `scripts/backup_root.py`; два литерала — по одному на язык, без
// третьей копии в документации.

import { isAbsolute, resolve } from "node:path";

export const BACKUP_ROOT_ENV = "KTM_BACKUP_ROOT";
export const DEFAULT_BACKUP_ROOT = "C:\\Users\\LogoPrint\\VibeCoding\\_backups\\ktm2000";

/** `KTM_BACKUP_ROOT` или дефолт; относительный путь — от корня репозитория. */
export function resolveBackupRoot(root, env = process.env) {
  const raw = String(env[BACKUP_ROOT_ENV] || "").trim();
  if (!raw) return resolve(DEFAULT_BACKUP_ROOT);
  return isAbsolute(raw) ? resolve(raw) : resolve(root, raw);
}
