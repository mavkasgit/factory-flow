#!/usr/bin/env node
// Бутстрап нового worktree: свои зависимости и свой codegraph-индекс (#530).
//
// `node_modules` в worktree держался junction'ом на основное дерево. Установка в
// любом worktree переписывала зависимости всем, а гейт в соседнем на время
// установки терял `.bin/tsc` и краснел на зелёном коде. Индекс `.codegraph` —
// локальный артефакт (в git не идёт), поэтому в новом worktree его нет и
// `--strict` краснеет по делу (#359). Скрипт закрывает оба состояния.
//
// Зовут его setup-хук Orca (`scripts.setup` в orca.yaml) и `npm run setup`.
// `--check` только называет нехватки и выходит кодом 1: так пробник видит красный ход.
// `--root=` — прогнать бутстрап в чужом дереве (доктор умеет то же): скрипт лежит
// в одном worktree, а перевести на свои зависимости надо остальные.

import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { inspectDependency, removeDependencyLink } from "./worktree-deps-core.mjs";

const SELF = dirname(dirname(fileURLToPath(import.meta.url)));
const args = process.argv.slice(2);
const known = new Set(["--check", "--skip-deps", "--skip-codegraph"]);
const rootFlag = args.find((arg) => arg.startsWith("--root="));
for (const flag of args) {
  if (!known.has(flag) && !flag.startsWith("--root=")) {
    console.error(
      `worktree-setup: неизвестный флаг ${flag} (есть --check, --skip-deps, --skip-codegraph, --root=<путь>)`,
    );
    process.exit(2);
  }
}
const flags = new Set(args);
const check = flags.has("--check");
const ROOT = rootFlag ? resolve(rootFlag.slice("--root=".length)) : SELF;
const CODEGRAPH_DB = join(ROOT, ".codegraph", "codegraph.db");
const CODEGRAPH = "@colbymchenry/codegraph";

/** Зависимости, которые ставятся в обход основного дерева. */
const DEPENDENCIES = [
  { label: "node_modules", cwd: ROOT },
  { label: "frontend/node_modules", cwd: join(ROOT, "frontend") },
];

function run(command, argv, cwd) {
  // Без `shell` и без `.cmd`: на Windows Node 22+ отказывает `spawn('npx.cmd')`
  // с EINVAL, а имя без расширения резолвится через PATHEXT (npm/npx находятся).
  const r = spawnSync(command, argv, { cwd, stdio: "inherit", env: process.env });
  if (r.status !== 0) {
    console.error(`worktree-setup: \`${command} ${argv.join(" ")}\` завершился кодом ${r.status}`);
    process.exit(1);
  }
}

function ensureDependencies() {
  let actions = 0;
  for (const dep of DEPENDENCIES) {
    const dir = join(dep.cwd, "node_modules");
    const before = inspectDependency({ root: ROOT, dir });
    if (before.state === "ok") {
      console.log(`· ${dep.label} — свои, установка не нужна`);
      continue;
    }
    const problem = before.state === "shared" ? `общие с ${before.target}` : "нет";
    if (check) {
      console.log(`! ${dep.label} — ${problem}; команда: node scripts/worktree-setup.mjs`);
      actions += 1;
      continue;
    }
    if (before.state === "shared") {
      console.log(`! ${dep.label} — ${problem}; снимаю связь и ставлю свои`);
      removeDependencyLink(dir);
    } else {
      console.log(`! ${dep.label} — нет; ставлю`);
    }
    run("npm", ["ci"], dep.cwd);
    const after = inspectDependency({ root: ROOT, dir });
    if (after.state !== "ok") {
      const state = after.state === "shared" ? `всё ещё общие с ${after.target}` : "нет";
      console.error(`worktree-setup: после npm ci ${dep.label} — ${state}`);
      process.exit(1);
    }
    actions += 1;
  }
  return actions;
}

function ensureCodegraph() {
  if (check) {
    const present = existsSync(CODEGRAPH_DB);
    console.log(
      present
        ? "· codegraph — индекс есть"
        : `! codegraph — нет ${relative(ROOT, CODEGRAPH_DB)}; команда: node scripts/worktree-setup.mjs`,
    );
    return present ? 0 : 1;
  }
  if (!existsSync(CODEGRAPH_DB)) {
    console.log("! codegraph — индекса нет; init -y");
    run("npx", ["--yes", CODEGRAPH, "init", "-y"], ROOT);
  }
  console.log("· codegraph — sync");
  run("npx", ["--yes", CODEGRAPH, "sync"], ROOT);
  return 1;
}

const actions =
  (flags.has("--skip-deps") ? 0 : ensureDependencies()) +
  (flags.has("--skip-codegraph") ? 0 : ensureCodegraph());

if (check) {
  if (actions > 0) {
    console.log(`worktree-setup: нехваток — ${actions}; дерево не готово к гейту`);
    process.exitCode = 1;
  } else {
    console.log("worktree-setup: дерево готово — свои зависимости и индекс на месте");
  }
} else {
  console.log(
    "worktree-setup: готово — свои node_modules и codegraph-индекс; " +
      "Python-зависимости backend ставятся отдельно (docs/GETTING_STARTED.md)",
  );
}
