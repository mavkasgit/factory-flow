"use strict";
// Тесты умного pre-push гейта (scripts/ci/pre-push-gate.mjs).

const { test } = require("node:test");
const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const path = require("node:path");

const load = () => import("./pre-push-gate.mjs");
const ROOT = path.resolve(__dirname, "..", "..");

function runNode(args, input = "") {
  return spawnSync(process.execPath, args, {
    cwd: ROOT,
    encoding: "utf8",
    input,
  });
}

test("parsePushRefs: читает четыре поля строки git pre-push", async () => {
  const { parsePushRefs } = await load();
  assert.deepEqual(parsePushRefs("refs/heads/feat abc refs/heads/feat def\n"), [
    {
      localRef: "refs/heads/feat",
      localSha: "abc",
      remoteRef: "refs/heads/feat",
      remoteSha: "def",
    },
  ]);
});

test("shouldSkipRefs: только теги/удаления -> skip", async () => {
  const { parsePushRefs, shouldSkipRefs } = await load();
  assert.equal(
    shouldSkipRefs(parsePushRefs("refs/tags/v1 abc refs/tags/v1 abc\n")),
    true,
  );
  assert.equal(
    shouldSkipRefs(parsePushRefs("(delete) 000 refs/heads/old abc\n")),
    true,
  );
});

test("shouldSkipRefs: ветка -> не skip", async () => {
  const { parsePushRefs, shouldSkipRefs } = await load();
  assert.equal(
    shouldSkipRefs(parsePushRefs("refs/heads/feat abc refs/heads/feat def\n")),
    false,
  );
});

test("shouldSkipRefs: пустой stdin (ручной запуск) -> не skip", async () => {
  const { shouldSkipRefs } = await load();
  assert.equal(shouldSkipRefs([]), false);
});

test("buildGateArgs: full -> полный gate со strict и без data-шагов", async () => {
  const { buildGateArgs } = await load();
  assert.deepEqual(buildGateArgs({ scope: "full", steps: null }), [
    "scripts/gate.mjs",
    "--strict",
    "--no-data",
  ]);
});

test("buildGateArgs: скоуп -> --only со списком и strict", async () => {
  const { buildGateArgs } = await load();
  assert.deepEqual(
    buildGateArgs({ scope: "docs", steps: ["docs-links", "adr-index"] }),
    ["scripts/gate.mjs", "--only=docs-links,adr-index", "--strict"],
  );
});

test("buildGateArgs: data-шаги выбрасываются даже из явного плана", async () => {
  const { buildGateArgs } = await load();
  const { DATA_STEPS } = await import("./changed-scopes.mjs");
  assert.deepEqual(
    buildGateArgs({ scope: "docs", steps: ["docs-lint", ...DATA_STEPS] }),
    ["scripts/gate.mjs", "--only=docs-lint", "--strict"],
  );
});

test("pre-push --dry-run: docs-план называет data steps skipped и не берёт их в --only", () => {
  const result = runNode(
    ["scripts/ci/pre-push-gate.mjs", "--files=docs/quality/gates.md", "--dry-run"],
    "refs/heads/feat abc refs/heads/feat def\n",
  );
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /data steps skipped: catalog-register, catalog-reviews/);
  assert.match(result.stdout, /docs-lint/);
  assert.doesNotMatch(result.stdout, /--only=[^\n]*catalog/);
});

test("gate --fast --dry-run: data-шаги не запускаются и честно помечены not-checked", () => {
  const result = runNode(["scripts/gate.mjs", "--fast", "--dry-run"]);
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /catalog-register\s+not-checked — data steps are not part of pre-push/);
  assert.match(result.stdout, /catalog-reviews\s+not-checked — data steps are not part of pre-push/);
  assert.doesNotMatch(result.stdout, /catalog-register \(data\)/);
});

test("gate --dry-run (full): data-шаги входят в полный гейт, а не пропускаются", () => {
  const result = runNode(["scripts/gate.mjs", "--dry-run"]);
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /catalog-register \(data\)/);
  assert.match(result.stdout, /catalog-reviews \(data\)/);
  assert.doesNotMatch(result.stdout, /catalog-register\s+not-checked/);
});

test("gate --no-data --dry-run: data-шаги выброшены даже из полного яруса", () => {
  const result = runNode(["scripts/gate.mjs", "--no-data", "--dry-run"]);
  assert.equal(result.status, 0, result.stderr);
  assert.doesNotMatch(result.stdout, /catalog-register \(data\)/);
  assert.doesNotMatch(result.stdout, /catalog-reviews \(data\)/);
  assert.match(result.stdout, /catalog-register\s+not-checked — data steps are not part of pre-push/);
});

test("gate --data --no-data: конфликт флагов — exit 2, а не тихий выбор", () => {
  const result = runNode(["scripts/gate.mjs", "--data", "--no-data", "--dry-run"]);
  assert.equal(result.status, 2);
  assert.match(result.stderr, /--data и --no-data взаимоисключающие/);
});

test("gate --only=<неизвестный шаг>: красное usage, а не молчаливый ноль", () => {
  const result = runNode(["scripts/gate.mjs", "--only=config-schema", "--dry-run"]);
  assert.equal(result.status, 2);
  assert.match(result.stderr, /неизвестный шаг в --only: config-schema/);
});

test("gate --data --dry-run: явный вход всё-таки планирует data-шаги", () => {
  const pkg = require("../../package.json");
  assert.equal(pkg.scripts["gate:data"], "node scripts/gate.mjs --data");
  const result = runNode(["scripts/gate.mjs", "--data", "--dry-run"]);
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /catalog-register \(data\)/);
  assert.match(result.stdout, /catalog-reviews \(data\)/);
  assert.doesNotMatch(result.stdout, /not-checked — data steps are not part of pre-push/);
});

test("classifyCatalogDb: нет контейнера / пустая / без products -> not-checked, а не fail", async () => {
  const { classifyCatalogDb, catalogDbOutcome } = await import("../../scripts/gate.mjs");
  const states = [
    classifyCatalogDb({ containerPresent: false, tablesCount: 0, productsPresent: false }),
    classifyCatalogDb({ containerPresent: true, tablesCount: 0, productsPresent: false }),
    classifyCatalogDb({ containerPresent: true, tablesCount: 12, productsPresent: false }),
  ];
  assert.deepEqual(states.map((s) => s.state), ["absent", "empty", "unmigrated"]);
  for (const state of states) {
    assert.equal(catalogDbOutcome(state).status, "not-checked", state.detail);
  }
  const migrated = classifyCatalogDb({ containerPresent: true, tablesCount: 67, productsPresent: true });
  assert.equal(migrated.state, "migrated");
  assert.equal(catalogDbOutcome(migrated), null);
});
