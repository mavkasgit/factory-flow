#!/usr/bin/env node
// Отчёт о фото из реестра каталога, которых нет в архиве git.
//
// `docs/catalog/ktm-profile-register.json` хранит пути фото (`photo_full`,
// `photo_thumb`), а байты лежат в `assets/catalog-photos/` (это единственная
// копия в git). После инцидента с `data/` известно 25 файлов, которых в архиве
// нет: это осознанный пробел, а не повод ронять сборку.
//
// Команда — report-only, exit 0 даже при нехватке. Ненулевой код только у
// сломанной конфигурации (нет реестра или каталога архива).
//
// Использование:
//   node scripts/check-catalog-photos.mjs
//   node scripts/check-catalog-photos.mjs --json
//   node scripts/check-catalog-photos.mjs --register <path> --archive <path>

import { readdir, readFile } from "node:fs/promises";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const DEFAULT_REGISTER = join(ROOT, "docs", "catalog", "ktm-profile-register.json");
const DEFAULT_ARCHIVE = join(ROOT, "assets", "catalog-photos");
const PHOTO_KEYS = ["photo_full", "photo_thumb"];

function flagValue(args, name, fallback) {
  const index = args.indexOf(name);
  if (index === -1) return fallback;
  const value = args[index + 1];
  if (!value || value.startsWith("--")) {
    console.error(`Флаг ${name} требует путь`);
    process.exit(2);
  }
  return resolve(value);
}

const args = process.argv.slice(2);
const registerPath = flagValue(args, "--register", DEFAULT_REGISTER);
const archivePath = flagValue(args, "--archive", DEFAULT_ARCHIVE);
const asJson = args.includes("--json");

let document;
try {
  document = JSON.parse(await readFile(registerPath, "utf8"));
} catch (error) {
  if (error.code === "ENOENT") {
    console.error(`Нет реестра: ${registerPath}`);
    process.exit(2);
  }
  throw error;
}

let archiveEntries;
try {
  archiveEntries = await readdir(archivePath);
} catch (error) {
  if (error.code === "ENOENT") {
    console.error(`Нет каталога архива фото: ${archivePath}`);
    process.exit(2);
  }
  throw error;
}
const archive = new Set(archiveEntries);

const references = new Map();
for (const product of document.products ?? []) {
  for (const key of PHOTO_KEYS) {
    const photoPath = product[key];
    if (!photoPath) continue;
    const file = basename(photoPath);
    if (!references.has(file)) references.set(file, []);
    references.get(file).push(`${product.sku}:${key}`);
  }
}

const missing = [...references.keys()].filter((file) => !archive.has(file)).sort();
const result = {
  register: registerPath,
  archive: archivePath,
  archiveFiles: archive.size,
  referencedFiles: references.size,
  missingCount: missing.length,
  missing,
};

if (asJson) {
  console.log(JSON.stringify(result, null, 2));
} else {
  console.log(`реестр: ${registerPath}`);
  console.log(`архив:  ${archivePath} — файлов ${archive.size}`);
  console.log(`ссылок: ${references.size} уникальных файлов`);
  if (missing.length === 0) {
    console.log("все фото из реестра есть в архиве");
  } else {
    console.log(
      `нет в архиве: ${missing.length} — известный пробел после инцидента, сборку не роняет`,
    );
    for (const file of missing) {
      console.log(`  - ${file} (${references.get(file).join(", ")})`);
    }
  }
}

process.exitCode = 0;
