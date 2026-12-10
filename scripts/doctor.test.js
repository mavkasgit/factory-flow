/**
 * Пробник #360: doctor обязан краснеть ровно по той строке, которую сломали.
 *
 * Реальное дерево не трогаем — проверяем тот же скрипт на временном git-репозитории
 * через `--root=`. Это исполняет критерий (в) «временно переименованный .env.test ⇒
 * NO-GO именно по этой строке», но без риска для чужого WIP и без следа в дереве.
 *
 * Запуск: npm run test:scripts.
 */

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const { mkdtempSync, writeFileSync, rmSync, symlinkSync, rmdirSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { join } = require("node:path");

const DOCTOR = join(__dirname, "doctor.mjs");

/**
 * Хуки (lefthook) экспортируют GIT_DIR/GIT_WORK_TREE на реальное дерево, а у
 * linked worktree GIT_DIR указывает в `<общий>/.git/worktrees/<id>`. Если такой
 * env унаследует `git init` временного репозитория, git правит чужой `.git` и
 * ставит основному дереву `core.bare = true` — после этого и IDE, и любой
 * git-вызов в дереве падают с «this operation must be run in a work tree».
 * Тот же приём, что в `guard-tree.test.js`: каждый запуск получает чистое
 * окружение, тест сам решает, какой GIT_DIR подложить.
 */
function cleanGitEnv(extra = {}) {
  const env = { ...process.env };
  for (const key of Object.keys(env)) {
    if (key.startsWith("GIT_")) delete env[key];
  }
  return { ...env, ...extra };
}

/**
 * В чистом scratch-репозитории красных строк больше одной (нет коммитов, нет
 * node_modules) — поэтому verdict всегда NO-GO и код выхода 1. Значимая часть
 * пробника — какие именно строки красные: проверяем только их.
 */
function run(root) {
  const r = spawnSync(process.execPath, [DOCTOR, `--root=${root}`, "--json"], {
    encoding: "utf8",
    env: cleanGitEnv(),
  });
  assert.equal(r.status, 1, `доктор обязан покраснеть, а он вернул ${r.status}: ${r.stdout}${r.stderr}`);
  return JSON.parse(r.stdout);
}

/** Свежий worktree-подобное дерево: env-файлов нет ни одного. */
function scratchRoot(envFiles) {
  const root = mkdtempSync(join(tmpdir(), "doctor-probe-"));
  spawnSync("git", ["init", "-q", root], { encoding: "utf8", env: cleanGitEnv() });
  for (const f of envFiles) writeFileSync(join(root, f), "PROBE=1\n");
  return root;
}

test("нет .env.test — красной строкой именно он, остальные env-файлы не при чём", () => {
  const root = scratchRoot([".env.dev", ".env.e2e"]);
  try {
    const out = run(root);
    const envBlockers = out.blockers.filter((b) => b.startsWith("env "));
    assert.deepEqual(envBlockers, ["env .env.test: .env.test нет — в новом worktree их надо копировать из основного дерева"]);
    assert.equal(out.verdict, "NO-GO");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("все три env-файла на месте — ни одной красной строки про env", () => {
  const root = scratchRoot([".env.dev", ".env.test", ".env.e2e"]);
  try {
    const out = run(root);
    assert.deepEqual(out.blockers.filter((b) => b.startsWith("env ")), []);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("неизвестный аргумент — красное usage и код 2, а не молчаливый GO", () => {
  const r = spawnSync(process.execPath, [DOCTOR, "--all"], { encoding: "utf8" });
  assert.equal(r.status, 2);
  assert.match(r.stderr, /неизвестный аргумент/);
});

test("KTM_BACKUP_ROOT внутри data — красной строкой именно корень бэкапов", () => {
  const root = scratchRoot([".env.dev", ".env.test", ".env.e2e"]);
  try {
    const r = spawnSync(process.execPath, [DOCTOR, `--root=${root}`, "--json"], {
      encoding: "utf8",
      env: cleanGitEnv({ KTM_BACKUP_ROOT: join(root, "data", "backups") }),
    });
    const out = JSON.parse(r.stdout);
    const line = out.checks.find((c) => c.name === "корень бэкапов");
    assert.ok(line, `строки про корень бэкапов нет: ${out.checks.map((c) => c.name).join(", ")}`);
    assert.equal(line.state, "нет");
    assert.match(line.detail, /внутри .*data/);
    assert.ok(
      out.blockers.some((b) => b.startsWith("корень бэкапов:")),
      "корень внутри data обязан быть блокером, а не предупреждением",
    );
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("чужой KTM_WORKTREE — красной строкой именно «своё дерево» (#354 в доке)", () => {
  const root = scratchRoot([".env.dev", ".env.test", ".env.e2e"]);
  const foreign = scratchRoot([".env.dev"]);
  try {
    const r = spawnSync(process.execPath, [DOCTOR, `--root=${root}`, "--json"], {
      encoding: "utf8",
      env: cleanGitEnv({ KTM_WORKTREE: foreign }),
    });
    const out = JSON.parse(r.stdout);
    const line = out.checks.find((c) => c.name.includes("KTM_WORKTREE"));
    assert.ok(line, `строки про дерево нет: ${out.checks.map((c) => c.name).join(", ")}`);
    assert.equal(line.state, "нет");
    assert.match(line.detail, /не совпадает с объявленным/);
  } finally {
    rmSync(root, { recursive: true, force: true });
    rmSync(foreign, { recursive: true, force: true });
  }
});

test("GIT_DIR из-под хука не помечает чужое дерево bare (регрессия pre-push)", () => {
  const victim = scratchRoot([".env.test"]);
  const saved = { GIT_DIR: process.env.GIT_DIR, GIT_WORK_TREE: process.env.GIT_WORK_TREE };
  process.env.GIT_DIR = join(victim, ".git");
  delete process.env.GIT_WORK_TREE;
  let probe = null;
  try {
    probe = scratchRoot([".env.test"]);
    const bare = (root) =>
      spawnSync("git", ["-C", root, "config", "--get", "core.bare"], {
        encoding: "utf8",
        env: cleanGitEnv(),
      }).stdout.trim();
    assert.equal(bare(victim), "false", "чужое дерево получило core.bare=true от пробника");
    assert.equal(bare(probe), "false", "временный репозиторий обязан быть обычным work tree");
  } finally {
    if (saved.GIT_DIR === undefined) delete process.env.GIT_DIR;
    else process.env.GIT_DIR = saved.GIT_DIR;
    if (saved.GIT_WORK_TREE === undefined) delete process.env.GIT_WORK_TREE;
    else process.env.GIT_WORK_TREE = saved.GIT_WORK_TREE;
    if (probe) rmSync(probe, { recursive: true, force: true });
    rmSync(victim, { recursive: true, force: true });
  }
});

test("data/ — junction на чужое дерево: красной строкой, а не «ок» (инцидент 2026-12-10)", () => {
  const root = scratchRoot([".env.dev", ".env.test", ".env.e2e"]);
  const shared = scratchRoot([]);
  const link = join(root, "data");
  try {
    symlinkSync(shared, link, process.platform === "win32" ? "junction" : "dir");
    const out = run(root);
    const line = out.checks.find((c) => c.name === "data/ (junction)");
    assert.ok(line, `строки про data нет: ${out.checks.map((c) => c.name).join(", ")}`);
    assert.equal(line.state, "нет");
    assert.match(line.detail, /worktree remove --force/);
    assert.ok(
      out.blockers.some((b) => b.startsWith("data/ (junction):")),
      "junction на data обязан быть блокером: иначе снос worktree снова унесёт БД",
    );
  } finally {
    try {
      rmdirSync(link);
    } catch {
      /* ссылки уже нет */
    }
    rmSync(root, { recursive: true, force: true });
    rmSync(shared, { recursive: true, force: true });
  }
});

test("общие node_modules — красной строкой именно они, а не «есть» (#530)", () => {
  const root = scratchRoot([".env.dev", ".env.test", ".env.e2e"]);
  const shared = scratchRoot([]);
  const link = join(root, "node_modules");
  try {
    symlinkSync(shared, link, process.platform === "win32" ? "junction" : "dir");
    const out = run(root);
    const line = out.checks.find((c) => c.name === "node_modules (корень)");
    assert.ok(line, `строки про корень нет: ${out.checks.map((c) => c.name).join(", ")}`);
    assert.equal(line.state, "общие");
    assert.match(line.detail, /junction на/);
    assert.match(line.detail, /worktree-setup\.mjs/);
    assert.ok(
      out.blockers.some((b) => b.startsWith("node_modules (корень):")),
      "общий node_modules обязан быть блокером: иначе гейт краснеет без объяснения",
    );
  } finally {
    // Ссылку снимаем до рекурсивной уборки: rmSync пошёл бы в цель ссылки.
    try {
      rmdirSync(link);
    } catch {
      /* ссылки уже нет */
    }
    rmSync(root, { recursive: true, force: true });
    rmSync(shared, { recursive: true, force: true });
  }
});
