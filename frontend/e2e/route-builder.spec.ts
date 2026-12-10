import { test, expect } from "./fixtures";
import type { Locator, Page } from "@playwright/test";
import {
  apiAddRouteStep,
  apiCreateRoute,
  apiDeleteRoute,
  apiGetActiveRoutes,
  apiGetRouteDetail,
  apiGetSectionByCode,
} from "./api-helpers";
import { arriveAtRoute } from "./ui-helpers";

/**
 * @ui — конструктор маршрутов (`/references/routes` → `RouteFlowBuilder`).
 *
 * Тикет #565. Спека держит то, что unit-тестам в happy-dom недоступно:
 * ReactFlow 13 рендерит канвас, `fitView` даёт отступ (в v13 `padding` — px/%,
 * а не legacy-доля вьюпорта), порты соединяются мышью, вставка через «+» на
 * линии/в концы меняет порядок этапов, а сохранение восстанавливает схему из
 * `GET /api/routes/{id}` после перезагрузки.
 */

const NODE = ".react-flow__node";
const EDGE = ".react-flow__edge";

type Gaps = { left: number; right: number; top: number; bottom: number };

/** Отступы между краем канваса и крайними нодами: их и создаёт `fitView`. */
async function canvasGaps(dialog: Locator): Promise<Gaps | null> {
  return dialog.evaluate((root) => {
    const flow = root.querySelector<HTMLElement>(".react-flow");
    if (!flow) return null;
    const canvas = flow.getBoundingClientRect();
    const boxes = Array.from(flow.querySelectorAll<HTMLElement>(".react-flow__node")).map((node) =>
      node.getBoundingClientRect(),
    );
    if (boxes.length === 0) return null;
    return {
      left: Math.min(...boxes.map((box) => box.left)) - canvas.left,
      right: canvas.right - Math.max(...boxes.map((box) => box.right)),
      top: Math.min(...boxes.map((box) => box.top)) - canvas.top,
      bottom: canvas.bottom - Math.max(...boxes.map((box) => box.bottom)),
    };
  });
}

/** Порядок этапов на холсте — по сетке `relayoutNodesByOrder`: сверху вниз, слева направо. */
async function orderedSectionCodes(dialog: Locator): Promise<string[]> {
  const boxes = await dialog.locator(NODE).evaluateAll((nodes) =>
    nodes.map((node) => {
      const card = node.querySelector<HTMLElement>('[data-testid="route-flow-node"]');
      const rect = node.getBoundingClientRect();
      return { code: card?.dataset.sectionCode ?? "", top: rect.top, left: rect.left };
    }),
  );
  return boxes
    .sort((a, b) => (Math.abs(a.top - b.top) > 1 ? a.top - b.top : a.left - b.left))
    .map((box) => box.code);
}

function nodeBySection(dialog: Locator, code: string): Locator {
  // Порты-хэндлы лежат внутри карточки ноды, поэтому ищем их от неё.
  return dialog.locator(`[data-testid="route-flow-node"][data-section-code="${code}"]`);
}

/** Соединение портов мышью: ReactFlow слушает mousedown на handle, не dragTo. */
async function dragConnection(page: Page, from: Locator, to: Locator): Promise<void> {
  const source = await from.boundingBox();
  const target = await to.boundingBox();
  if (!source || !target) throw new Error("не найдены координаты портов для соединения");
  const sx = source.x + source.width / 2;
  const sy = source.y + source.height / 2;
  const tx = target.x + target.width / 2;
  const ty = target.y + target.height / 2;
  await page.mouse.move(sx, sy);
  await page.mouse.down();
  // Первый сдвиг запускает линию соединения; без него ReactFlow не видит начало жеста.
  await page.mouse.move(sx + 8, sy, { steps: 2 });
  await page.mouse.move(tx, ty, { steps: 12 });
  // Жест начался именно на порте, а не на кнопке/полотне: ReactFlow рисует
  // линию соединения, пока тянется связь.
  await expect(page.locator(".react-flow__connection")).toBeVisible();
  await page.mouse.up();
}

async function viewportTransform(dialog: Locator): Promise<string> {
  return dialog.evaluate((root) => {
    const viewport = root.querySelector<HTMLElement>(".react-flow__viewport");
    return viewport ? getComputedStyle(viewport).transform : "";
  });
}

/**
 * Дождаться конца анимации `fitView`: координаты портов, снятые до её конца,
 * к моменту `mouse.down` уже устаревают. Несколько одинаковых чтений подряд
 * переживают интервалы анимации 180–200 мс и таймеры пересчёта 80/260 мс.
 */
async function waitForViewportSettled(dialog: Locator): Promise<void> {
  let last = await viewportTransform(dialog);
  let stableReads = 0;
  await expect
    .poll(
      async () => {
        const current = await viewportTransform(dialog);
        if (current === last) {
          stableReads += 1;
        } else {
          last = current;
          stableReads = 0;
        }
        return stableReads >= 3;
      },
      { timeout: 10_000 },
    )
    .toBe(true);
}

/** Масштаб вьюпорта: `fitView`/зум меняют `transform` у `.react-flow__viewport`. */
async function viewportScale(dialog: Locator): Promise<number> {
  return dialog.evaluate((root) => {
    const viewport = root.querySelector<HTMLElement>(".react-flow__viewport");
    if (!viewport) return 0;
    const transform = getComputedStyle(viewport).transform;
    return transform === "none" ? 1 : new DOMMatrix(transform).a;
  });
}

function createDialog(page: Page): Locator {
  return page
    .getByRole("dialog")
    .filter({ has: page.getByRole("heading", { name: "Новый маршрут" }) });
}

test.describe("@ui Route flow builder E2E", () => {
  // Маршруты, созданные тестами, убираются после каждого сценария: иначе
  // активный маршрут из одного теста участвует в выборе маршрута следующего.
  let createdRouteIds: number[] = [];

  test.beforeEach(async ({ loginAsAdmin }) => {
    createdRouteIds = [];
    await loginAsAdmin();
  });

  test.afterEach(async () => {
    await Promise.all(createdRouteIds.map((id) => apiDeleteRoute(id)));
  });

  test("создаёт маршрут: канвас, авто-связь, вставка на линии и в концы, сохранение", async ({
    page,
  }) => {
    test.slow();
    const routeName = `E2E маршрут ${Date.now()}`;

    await arriveAtRoute(page, "/references/routes");
    await page.getByRole("button", { name: /Создать маршрут/ }).click();

    const dialog = createDialog(page);
    await expect(dialog).toBeVisible();
    await expect(dialog.getByTestId("route-flow-canvas")).toBeVisible();
    await expect(dialog.getByTestId("route-palette-item").first()).toBeVisible();

    // Палитра добавляет этапы в конец и при включённом «Авто» сразу соединяет их.
    // Только производственные участки: складские backend принимает лишь
    // транзитным этапом (`stage_kind`), а конструктор такого выбора не даёт —
    // это отдельное поведение, не предмет визуальной проверки ReactFlow.
    for (const code of ["DRILLING", "PACKING", "SAWING"]) {
      await dialog.locator(`[data-testid="route-palette-item"][data-section-code="${code}"]`).click();
    }
    await expect(dialog.locator(NODE)).toHaveCount(3);
    await expect(dialog.locator(EDGE)).toHaveCount(2);

    // `fitView` обязан оставить отступ, а не прижать ноды к краям: в v13
    // `padding` — px/%, и legacy-доля 0.12 дала бы ~0 px.
    await expect
      .poll(async () => {
        const gaps = await canvasGaps(dialog);
        return gaps ? Math.min(gaps.left, gaps.right, gaps.top, gaps.bottom) : 0;
      }, { timeout: 10_000 })
      .toBeGreaterThan(8);
    const gaps = await canvasGaps(dialog);
    expect(gaps).not.toBeNull();
    for (const [side, value] of Object.entries(gaps as Gaps)) {
      expect(value, `отступ fitView: ${side}`).toBeGreaterThan(8);
    }

    // Вставка между этапами через «+» на линии (EdgeLabelRenderer).
    await dialog.locator('[data-testid="route-insert-edge"]').first().click();
    const insertDialog = page
      .getByRole("dialog")
      .filter({ has: page.getByRole("heading", { name: /Добавить участок между этапами/ }) });
    await expect(insertDialog).toBeVisible();
    await insertDialog
      .locator('[data-testid="route-insert-option"][data-section-code="SHOT_BLAST"]')
      .click();
    await expect(insertDialog).toBeHidden();
    await expect(dialog.locator(NODE)).toHaveCount(4);
    await expect(dialog.locator(EDGE)).toHaveCount(3);

    // Вставка в начало и в конец — кнопки «+» на крайних нодах.
    await dialog.getByTestId("route-insert-start").click();
    const startDialog = page
      .getByRole("dialog")
      .filter({ has: page.getByRole("heading", { name: /Добавить участок в начало/ }) });
    await expect(startDialog).toBeVisible();
    await startDialog
      .locator('[data-testid="route-insert-option"][data-section-code="ANODIZING"]')
      .click();
    await expect(dialog.locator(NODE)).toHaveCount(5);

    await dialog.getByTestId("route-insert-end").click();
    const endDialog = page
      .getByRole("dialog")
      .filter({ has: page.getByRole("heading", { name: /Добавить участок в конец/ }) });
    await expect(endDialog).toBeVisible();
    await endDialog
      .locator('[data-testid="route-insert-option"][data-section-code="PRESSING"]')
      .click();
    await expect(dialog.locator(NODE)).toHaveCount(6);
    await expect(dialog.locator(EDGE)).toHaveCount(5);

    const expectedOrder = [
      "ANODIZING",
      "DRILLING",
      "SHOT_BLAST",
      "PACKING",
      "SAWING",
      "PRESSING",
    ];
    expect(await orderedSectionCodes(dialog)).toEqual(expectedOrder);

    await dialog.getByPlaceholder("Основной маршрут").fill(routeName);
    await dialog.getByRole("button", { name: "Сохранить" }).click();
    await expect(dialog).toBeHidden({ timeout: 15_000 });

    // Сохранение пишет шаги в топологическом порядке связей.
    await expect
      .poll(async () => {
        const routes = (await apiGetActiveRoutes()) as Array<{ id: number; name: string }>;
        return routes.some((route) => route.name === routeName);
      }, { timeout: 15_000 })
      .toBe(true);
    const routes = (await apiGetActiveRoutes()) as Array<{ id: number; name: string }>;
    const saved = routes.find((route) => route.name === routeName);
    expect(saved).toBeDefined();
    createdRouteIds.push(saved!.id);
    const detail = await apiGetRouteDetail(saved!.id);
    expect(detail.steps.map((step) => step.section_code)).toEqual(expectedOrder);

    // Перезагрузка страницы и открытие маршрута: связи восстанавливаются из
    // последовательности шагов, порядок на холсте прежний.
    await arriveAtRoute(page, "/references/routes");
    await page.getByText(routeName, { exact: true }).click();
    const viewDialog = page
      .getByRole("dialog")
      .filter({ has: page.getByRole("heading", { name: "Редактирование маршрута" }) });
    await expect(viewDialog).toBeVisible();
    await expect(viewDialog.locator(NODE)).toHaveCount(6);
    await expect(viewDialog.locator(EDGE)).toHaveCount(5);
    await expect
      .poll(() => orderedSectionCodes(viewDialog), { timeout: 10_000 })
      .toEqual(expectedOrder);
  });

  test("соединяет порты вручную и отклоняет занятый порт", async ({ page }) => {
    await arriveAtRoute(page, "/references/routes");
    await page.getByRole("button", { name: /Создать маршрут/ }).click();
    const dialog = createDialog(page);
    await expect(dialog).toBeVisible();

    // Без «Авто» палитра только добавляет ноды — связи ставим мышью.
    await dialog
      .getByTitle("Автоматически соединять новые участки с предыдущим")
      .getByRole("checkbox")
      .uncheck();
    for (const code of ["RAW_STOCK", "DRILLING", "PACKING", "SHOT_BLAST"]) {
      await dialog.locator(`[data-testid="route-palette-item"][data-section-code="${code}"]`).click();
    }
    await expect(dialog.locator(NODE)).toHaveCount(4);
    await expect(dialog.locator(EDGE)).toHaveCount(0);
    await waitForViewportSettled(dialog);

    // Соединяем вторую и третью ноды: у первой (она же start и end без связей)
    // кнопки вставки перекрывают оба порта, поэтому для жеста нужна середина.
    const drillingRight = nodeBySection(dialog, "DRILLING").locator('[data-handleid="right"]');
    const packingLeft = nodeBySection(dialog, "PACKING").locator('[data-handleid="left"]');
    await dragConnection(page, drillingRight, packingLeft);
    await expect(dialog.locator(EDGE)).toHaveCount(1);
    await expect(drillingRight).toHaveAttribute("title", /занят/);
    await expect(packingLeft).toHaveAttribute("title", /занят/);
    // Новое ребро меняет `edges.length`, а `fitView` в компоненте на это
    // реагирует — координаты для второго жеста снимаем после новой анимации.
    await waitForViewportSettled(dialog);

    // Занятый правый порт DRILLING не должен принять второй конец, хотя левый
    // порт SHOT_BLAST свободен.
    const shotLeft = nodeBySection(dialog, "SHOT_BLAST").locator('[data-handleid="left"]');
    await dragConnection(page, drillingRight, shotLeft);
    await expect(dialog.locator(EDGE)).toHaveCount(1);
    await expect(shotLeft).toHaveAttribute("title", /свободен/);
  });

  test("read-only: схема без палитры и вставок, зум работает", async ({ page }) => {
    const drilling = await apiGetSectionByCode("DRILLING");
    const packing = await apiGetSectionByCode("PACKING");
    const routeName = `E2E просмотр ${Date.now()}`;
    const created = await apiCreateRoute(routeName);
    createdRouteIds.push(created.id);
    await apiAddRouteStep(created.id, {
      sequence: 10,
      section_id: drilling.id,
      operation_name: drilling.name,
    });
    await apiAddRouteStep(created.id, {
      sequence: 20,
      section_id: packing.id,
      operation_name: packing.name,
    });

    // Роль `viewer` не может войти стендом (break-glass всегда admin), а
    // проверяем именно UI-гейтинг `canEditReferences`: подменяем /auth/me.
    await page.route(/\/api\/auth\/me(\?.*)?$/, (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          id: 1,
          username: "e2e_viewer",
          email: null,
          full_name: "E2E Viewer",
          role: "viewer",
          section_id: null,
          section_ids: [],
          is_active: true,
          avatar_seed: null,
          locale: null,
          theme: null,
          authentik_linked: false,
          profile_sot: "local",
          is_break_glass: false,
        }),
      }),
    );
    await page.reload();

    await arriveAtRoute(page, "/references/routes");
    await expect(page.getByRole("button", { name: /Создать маршрут/ })).toHaveCount(0);
    await page.getByText(routeName, { exact: true }).click();

    const dialog = page
      .getByRole("dialog")
      .filter({ has: page.getByRole("heading", { name: "Просмотр маршрута" }) });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByTestId("route-flow-node")).toHaveCount(2);
    await expect(dialog.locator(EDGE)).toHaveCount(1);

    await expect(dialog.getByText("Участки", { exact: true })).toHaveCount(0);
    await expect(dialog.getByTestId("route-insert-edge")).toHaveCount(0);
    await expect(dialog.getByTestId("route-insert-start")).toHaveCount(0);
    await expect(dialog.getByTestId("route-insert-end")).toHaveCount(0);
    await expect(dialog.getByRole("button", { name: "Сохранить" })).toHaveCount(0);

    // Канвас остаётся живым: масштаб меняется кнопкой «+» Controls.
    const zoomIn = dialog.locator(".react-flow__controls-zoomin");
    await expect(zoomIn).toBeVisible();
    const before = await viewportScale(dialog);
    await zoomIn.click();
    await expect.poll(() => viewportScale(dialog), { timeout: 5_000 }).toBeGreaterThan(before);
  });
});
