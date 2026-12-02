#!/usr/bin/env node
// `npm run prod:up` — сборка и подъём прода с ревизией в OCI-метке.
//
// Зачем обёртка: голый `docker compose up --build` собирает и грязное дерево,
// и образ потом молчит о том, что в нём. Здесь:
//   1. ревизия HEAD (суффикс `-dirty`, если дерево грязное) уходит в
//      `GIT_REVISION` → `build.args` → `org.opencontainers.image.revision`;
//   2. грязное дерево — отказ, пока не передан `--allow-dirty` (осознанная
//      сборка, а не случайная);
//   3. успешная сборка вешает тег ревизии на оба образа — по нему виден откат.
//
// Сверка после сборки — `npm run prod:status`.

import { spawnSync } from "node:child_process";
import { BUILD_INPUT_PATHS, revisionFromHead } from "./prod-provenance-core.mjs";

const USAGE = "использование: node scripts/prod-up.mjs [--allow-dirty] [--profile <name>]";

function fail(code, message) {
  console.error(`prod:up: ${message}`);
  process.exit(code);
}

function git(...rest) {
  const r = spawnSync("git", rest, { encoding: "utf8" });
  if (r.status !== 0) {
    fail(2, `git ${rest.join(" ")} не выполнился: ${(r.stderr || "").trim()}`);
  }
  return (r.stdout || "").trim();
}

let allowDirty = false;
let profile = null;
const args = process.argv.slice(2);
for (let i = 0; i < args.length; i += 1) {
  const arg = args[i];
  if (arg === "--allow-dirty") {
    allowDirty = true;
  } else if (arg === "--profile") {
    profile = args[i + 1];
    if (!profile) fail(2, `после --profile нужно имя профиля; ${USAGE}`);
    i += 1;
  } else {
    fail(2, `неизвестный аргумент ${arg}; ${USAGE}`);
  }
}

const sha = git("rev-parse", "--short", "HEAD");
// Грязь вне входов сборки (чужой WIP в `scripts/`) образ не меняет.
const dirty = git("status", "--porcelain", "--", ...BUILD_INPUT_PATHS).length > 0;
const revision = revisionFromHead(sha, dirty);

if (dirty && !allowDirty) {
  const changed = git("status", "--short", "--", ...BUILD_INPUT_PATHS);
  fail(
    1,
    "входы сборки грязные — в образ уедет незакоммиченный код.\n" +
      `${changed}\n` +
      "Закоммить правку (гейт) либо собери осознанно: npm run prod:up -- --allow-dirty\n" +
      "Тогда метка получит суффикс -dirty.",
  );
}

const compose = [
  "compose",
  "--env-file",
  ".env.prod",
  "-f",
  "infra/compose/docker-compose.prod.yml",
];
if (profile) compose.push("--profile", profile);
compose.push("up", "-d", "--build");

console.log(`prod:up: ревизия ${revision}${dirty ? " (грязные входы: --allow-dirty)" : ""}`);

const up = spawnSync("docker", compose, {
  stdio: "inherit",
  env: { ...process.env, GIT_REVISION: revision },
});
if (up.status !== 0) {
  process.exit(up.status ?? 1);
}

// Тег ревизии — та же конвенция, что у прежних выкаток (`ktm2000-*:<sha>`):
// по нему `docker tag …:latest` возвращает конкретную сборку.
for (const service of ["backend", "frontend"]) {
  const tag = spawnSync(
    "docker",
    ["tag", `ktm2000-${service}:latest`, `ktm2000-${service}:${revision}`],
    { stdio: "inherit" },
  );
  if (tag.status !== 0) {
    console.error(`prod:up: не удалось пометить ktm2000-${service}:${revision} (образ собран)`);
  }
}

console.log(`prod:up: готово, ревизия ${revision}. Проверка: npm run prod:status`);
