#!/usr/bin/env node
// Проверка: каждое фото из реестра каталога есть в архиве git.
//
// `docs/catalog/ktm-profile-register.json` хранит пути фото (`photo_full`,
// `photo_thumb`) и чертежей (`drawing_full`), а байты лежат в
// `assets/catalog-photos/` (единственная копия в git). Без этой проверки реестр
// может ссылаться на файл, которого никто не хранит: после сноса `data/` такие
// ссылки уже приводили к пустым карточкам и потерянным чертежам.
//
// Шаг гейта `catalog-photos` зовёт `--strict` (нехватка — exit 1). Без флага
// команда остаётся отчётом: читает, называет, но не роняет сборку.
//
// Использование:
//   node scripts/check-catalog-photos.mjs
//   node scripts/check-catalog-photos.mjs --strict
//   node scripts/check-catalog-photos.mjs --json
//   node scripts/check-catalog-photos.mjs --register <path> --archive <path>

import { readdir, readFile } from "node:fs/promises";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const DEFAULT_REGISTER = join(ROOT, "docs", "catalog", "ktm-profile-register.json");
const DEFAULT_ARCHIVE = join(ROOT, "assets", "catalog-photos");
const PHOTO_KEYS = ["photo_full", "photo_thumb", "drawing_full"];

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
const strict = args.includes("--strict");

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
    console.log(`${strict ? "НЕТ В АРХИВЕ" : "нет в архиве"}: ${missing.length}`);
    for (const file of missing) {
      console.log(`  - ${file} (${references.get(file).join(", ")})`);
    }
    if (strict) {
      console.error(
        "catalog-photos: реестр ссылается на файл, которого нет в assets/catalog-photos; " +
          "положи файл в архив (node scripts/catalog-photos.mjs save) или поправь путь в реестре",
      );
    }
  }
}

process.exitCode = strict && missing.length > 0 ? 1 : 0;
