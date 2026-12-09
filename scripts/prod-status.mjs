#!/usr/bin/env node
// `npm run prod:status` — на каком коммите собран и запущен прод.
//
// Читает OCI-метку `org.opencontainers.image.revision` у образа и работающего
// контейнера, сравнивает с HEAD и называет расхождение. Код выхода 1, если
// прод не на HEAD (или метки нет): это проверка, а не просто печать.

import { spawnSync } from "node:child_process";
import {
  BUILD_INPUT_PATHS,
  REVISION_LABEL,
  formatStatusReport,
} from "./prod-provenance-core.mjs";

const SERVICES = [
  { name: "backend", image: "ktm2000-backend:latest", container: "ktm2000-backend-prod" },
  { name: "frontend", image: "ktm2000-frontend:latest", container: "ktm2000-frontend-prod" },
];

function git(...rest) {
  const r = spawnSync("git", rest, { encoding: "utf8" });
  return {
    ok: r.status === 0,
    out: (r.stdout || "").trim(),
    err: (r.stderr || "").trim(),
  };
}

/**
 * Метка у образа/контейнера; `null` — объекта нет, `""` — объект есть, метки
 * нет (образ собран старой командой, без `build.args`).
 */
function revisionOf(ref) {
  const r = spawnSync(
    "docker",
    ["inspect", "--format", `{{ index .Config.Labels "${REVISION_LABEL}" }}`, ref],
    { encoding: "utf8" },
  );
  if (r.status !== 0) {
    const stderr = (r.stderr || "").trim();
    if (/no such (object|image|container)/i.test(stderr)) return null;
    throw new Error(`docker inspect ${ref}: ${stderr || "не выполнился"}`);
  }
  const out = (r.stdout || "").trim();
  return out && out !== "<no value>" ? out : "";
}

const headResult = git("rev-parse", "--short", "HEAD");
if (!headResult.ok) {
  console.error(`prod:status: git rev-parse не выполнился: ${headResult.err}`);
  process.exit(2);
}
const head = headResult.out;
// Та же граница, что у `prod-up`: грязь вне входов сборки образ не меняет.
const dirty = git("status", "--porcelain", "--", ...BUILD_INPUT_PATHS).out.length > 0;

/** «отстаёт на N коммитов» / «впереди на N» — только для известного SHA. */
function distanceToHead(actual) {
  if (!actual || !/^[0-9a-f]{7,40}$/.test(actual)) return null;
  const behind = git("rev-list", "--count", `${actual}..${head}`);
  const ahead = git("rev-list", "--count", `${head}..${actual}`);
  if (!behind.ok || !ahead.ok) return null;
  const behindCount = Number(behind.out);
  const aheadCount = Number(ahead.out);
  if (behindCount > 0) {
    return `отстаёт на ${behindCount} ${pluralCommits(behindCount)}`;
  }
  if (aheadCount > 0) {
    return `впереди HEAD на ${aheadCount} ${pluralCommits(aheadCount)}`;
  }
  return null;
}

function pluralCommits(count) {
  const mod10 = count % 10;
  const mod100 = count % 100;
  if (mod10 === 1 && mod100 !== 11) return "коммит";
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return "коммита";
  return "коммитов";
}

let services;
try {
  services = SERVICES.map((service) => {
    const imageRevision = revisionOf(service.image);
    return {
      name: service.name,
      imageRevision,
      containerRevision: revisionOf(service.container),
      distance: distanceToHead(imageRevision),
    };
  });
} catch (error) {
  console.error(`prod:status: ${error.message}`);
  process.exit(2);
}

const report = formatStatusReport({ head, dirty, services });
console.log(report.text);
process.exitCode = report.ok ? 0 : 1;
