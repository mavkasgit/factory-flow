"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");

// Ядро — ESM (его импортируют prod-up/prod-status), поэтому тянем динамически.
const corePromise = import("./prod-provenance-core.mjs");

test("ревизия из HEAD: грязное дерево помечается -dirty", async () => {
  const { revisionFromHead } = await corePromise;
  assert.equal(revisionFromHead("abc1234", false), "abc1234");
  assert.equal(revisionFromHead("abc1234", true), "abc1234-dirty");
});

test("состояние метки: match, match-dirty, missing, unlabeled, drift", async () => {
  const { classifyRevision } = await corePromise;
  assert.equal(classifyRevision("abc1234", "abc1234"), "match");
  assert.equal(classifyRevision("abc1234-dirty", "abc1234"), "match-dirty");
  assert.equal(classifyRevision(null, "abc1234"), "missing");
  assert.equal(classifyRevision("", "abc1234"), "unlabeled");
  assert.equal(classifyRevision("unknown", "abc1234"), "unlabeled");
  assert.equal(classifyRevision("def5678", "abc1234"), "drift");
});

test("отчёт зелёный, когда образ и контейнер на HEAD", async () => {
  const { formatStatusReport } = await corePromise;
  const report = formatStatusReport({
    head: "abc1234",
    dirty: false,
    services: [
      { name: "backend", imageRevision: "abc1234", containerRevision: "abc1234" },
      { name: "frontend", imageRevision: "abc1234", containerRevision: "abc1234" },
    ],
  });
  assert.equal(report.ok, true);
  assert.match(report.text, /итог: прод собран с HEAD/);
  assert.doesNotMatch(report.text, /НЕ совпадает/);
});

test("отчёт красный на отставании и называет расстояние", async () => {
  const { formatStatusReport } = await corePromise;
  const report = formatStatusReport({
    head: "abc1234",
    dirty: true,
    services: [
      {
        name: "frontend",
        imageRevision: "def5678",
        containerRevision: "def5678",
        distance: "отстаёт на 2 коммита",
      },
    ],
  });
  assert.equal(report.ok, false);
  assert.match(report.text, /рабочее дерево грязное/);
  assert.match(report.text, /отстаёт на 2 коммита/);
  assert.match(report.text, /итог: прод НЕ совпадает с HEAD/);
});

test("отчёт красный без метки и без объекта, по-разному объясняя причину", async () => {
  const { formatStatusReport } = await corePromise;
  const report = formatStatusReport({
    head: "abc1234",
    dirty: false,
    services: [
      { name: "backend", imageRevision: "", containerRevision: null },
    ],
  });
  assert.equal(report.ok, false);
  assert.match(report.text, /метки нет/);
  assert.match(report.text, /не найден/);
});
