"use strict";
// Пробники #530: общий node_modules — это junction на чужое дерево, и снимать его
// надо, не заглядывая в цель. Ядро — ESM, поэтому здесь динамический import:
// корневой package.json не объявляет "type": "module".

const { test, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const dirs = [];
const load = () => import("./worktree-deps-core.mjs");

function tempDir() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ktm2000-worktree-deps-"));
  dirs.push(dir);
  return dir;
}

afterEach(() => {
  while (dirs.length > 0) removeTempRoot(dirs.pop());
});

/**
 * Уборка временного корня. Каталог, чей realpath уходит из корня, — ссылка:
 * снимаем её (`rmdir` для junction), а не идём рекурсией в цель, иначе уборка
 * удалила бы содержимое «чужого» дерева.
 */
function removeTempRoot(root) {
  const modules = path.join(root, "node_modules");
  try {
    if (fs.existsSync(modules)) {
      const target = fs.realpathSync(modules);
      if (target.toLowerCase() === modules.toLowerCase()) fs.rmSync(modules, { recursive: true, force: true });
      else if (target.toLowerCase().startsWith(`${root.toLowerCase()}${path.sep}`)) {
        fs.rmSync(modules, { recursive: true, force: true });
      } else {
        fs.rmdirSync(modules);
      }
    }
  } catch {
    /* уже убрано */
  }
  fs.rmSync(root, { recursive: true, force: true });
}

test("isInside: подкаталог внутри, сосед снаружи, «..foo» не путается с выходом наверх", async () => {
  const { isInside } = await load();
  const root = path.join(path.dirname(process.cwd()), "probe-root");
  assert.equal(isInside(root, path.join(root, "node_modules")), true);
  assert.equal(isInside(root, root), true);
  assert.equal(isInside(root, `${root}-sibling`), false);
  assert.equal(isInside(root, path.join(root, "..foo")), true);
});

test("inspectDependency: свой каталог — ok, отсутствующий — missing", async () => {
  const { inspectDependency } = await load();
  const root = tempDir();
  fs.mkdirSync(path.join(root, "node_modules"));
  assert.equal(inspectDependency({ root, dir: path.join(root, "node_modules") }).state, "ok");
  assert.equal(inspectDependency({ root, dir: path.join(root, "frontend", "node_modules") }).state, "missing");
});

test("inspectDependency: junction на соседнее дерево — shared с путём цели", async () => {
  const { inspectDependency } = await load();
  const root = tempDir();
  const shared = tempDir();
  const link = path.join(root, "node_modules");
  try {
    fs.symlinkSync(shared, link, process.platform === "win32" ? "junction" : "dir");
  } catch (error) {
    assert.fail(`среда не умеет junction/симлинк: ${error.message}`);
  }
  const result = inspectDependency({ root, dir: link });
  assert.equal(result.state, "shared");
  assert.equal(path.resolve(result.target), path.resolve(shared));
});

test("removeDependencyLink: снимает ссылку и не трогает содержимое цели", async () => {
  const { removeDependencyLink } = await load();
  const root = tempDir();
  const shared = tempDir();
  fs.writeFileSync(path.join(shared, "keep.txt"), "жив\n");
  const link = path.join(root, "node_modules");
  fs.symlinkSync(shared, link, process.platform === "win32" ? "junction" : "dir");

  removeDependencyLink(link);

  assert.equal(fs.existsSync(link), false, "ссылка обязана исчезнуть");
  assert.equal(fs.readFileSync(path.join(shared, "keep.txt"), "utf8"), "жив\n");
});

test("removeDependencyLink: настоящий непустой каталог не удаляется", async () => {
  const { removeDependencyLink } = await load();
  const root = tempDir();
  const real = path.join(root, "node_modules");
  fs.mkdirSync(real);
  fs.writeFileSync(path.join(real, "keep.txt"), "жив\n");

  assert.throws(() => removeDependencyLink(real));
  assert.equal(fs.readFileSync(path.join(real, "keep.txt"), "utf8"), "жив\n");
});
