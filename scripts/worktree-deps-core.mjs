// Ядро решений про зависимости worktree (#530): без побочных эффектов, чтобы
// пробники проверяли именно решение, а не удачу с файловой системой.
//
// `node_modules` в worktree может оказаться junction'ом на основное дерево. Тогда
// установка в одном worktree переписывает зависимости всем, а гейт в соседнем на
// время установки теряет `.bin/tsc` и краснеет на зелёном коде. Отсюда два вопроса:
// «свои ли это зависимости» и «как снять связь, не заглянув в цель».

import { realpathSync, unlinkSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { isAbsolute, relative, resolve, sep } from "node:path";

/** Путь лежит внутри корня (после нормализации). Сравнение путей — как их вернул fs. */
export function isInside(root, target) {
  const rel = relative(resolve(root), resolve(target));
  if (rel === "") return true;
  if (isAbsolute(rel)) return false;
  return rel !== ".." && !rel.startsWith(`..${sep}`);
}

/**
 * Раскладка зависимости:
 *   ok      — каталог внутри worktree, установка в соседнем его не трогает;
 *   shared  — ссылка (junction/симлинк) на путь вне worktree;
 *   missing — каталога нет.
 * `realpath` подменяется в пробниках.
 */
export function inspectDependency({ root, dir, realpath = realpathSync }) {
  let realRoot;
  try {
    realRoot = realpath(root);
  } catch {
    return { state: "missing", dir, target: null };
  }
  let target;
  try {
    target = realpath(dir);
  } catch {
    return { state: "missing", dir, target: null };
  }
  return isInside(realRoot, target)
    ? { state: "ok", dir, target }
    : { state: "shared", dir, target };
}

/**
 * Снять ссылку, не обходя её в цель.
 *
 * На Windows `rmdir` удаляет сам junction и не трогает содержимое цели; настоящий
 * непустой каталог он тоже не удалит — это защита от ошибки «снесли общее дерево».
 * На POSIX `node_modules`-ссылка — симлинк, его снимает `unlink`; настоящий каталог
 * `unlink` не тронет.
 */
export function removeDependencyLink(dir, { platform = process.platform, spawn = spawnSync } = {}) {
  if (platform === "win32") {
    const r = spawn("cmd", ["/c", "rmdir", dir], { encoding: "utf8" });
    if (r.status !== 0) {
      throw new Error(`не удалось снять связь ${dir}: ${(r.stderr || "").trim() || `код ${r.status}`}`);
    }
    return;
  }
  unlinkSync(dir);
}
