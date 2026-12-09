import { test, expect } from "./fixtures";
import type { Locator, Page } from "@playwright/test";
import {
  apiAddRemainder,
  apiApplyChangeSet,
  apiEnsureCatalogProduct,
  apiGetActiveTemplate,
  apiGetPlanPositions,
  apiGetProductBySku,
  apiGetSectionByCode,
  apiResetAll,
  apiSimulatePlanImport,
} from "./api-helpers";
import {
  SAW4_SKU,
  approvePositionViaUI,
  completeAllSectionTasksViaUI,
  expandBoardGroupsViaUI,
  fetchBoardViaUI,
  expectShippedViaUI,
  findApprovablePositionViaUI,
  seedReferenceDataViaUI,
  sendReadyTransfersViaUI,
  takeToWorkViaUI,
  waitForPlanningTableViaUI,
  type ApprovablePosition,
} from "./ui-helpers";

/**
 * @ui-narrow — Пила внутри ПОЛНОГО цикла: раскрой сырья 2,7 м на ЧЕТЫРЕ длины.
 *
 * Сетап — бесфайловый (API, xlsx-фикстуры не храним):
 *  - каталог ЮП-2083: нормальная длина 2700 мм, сырьевая длина 2750 мм
 *    используется только для расчёта количества на подвес (ADR-0024);
 *  - остаток: 700 заготовок 2,7 м на «Склад сырья». Потребность по входам —
 *    400 (150 + 50 + 150 + 50), сумма штук ГП по позициям — 650
 *    (250 + 50 + 300 + 50): запас покрывает оба чтения плана. Все количества
 *    кратны норме подвеса (50): вход P1 — 3 подвеса, его выходы — 5. До пилы
 *    материал считается в штуках входа (заготовки нормальной длины) — длины
 *    появляются только на пиле (ADR-0002);
 *  - план (`/imports/excel/simulate`) — четыре позиции артикула:
 *      P1 ГП: вход 150 × 2,7 м → 0,9 × 50 + 1,35 × 100 + 1,8 × 50 + 2,7 × 50
 *             (вход 3 подвеса, выходы 5 подвесов = 250 шт; импорт количество
 *             не подтягивает; баланс группы:
 *             150 × 2700 = 50×900 + 100×1350 + 50×1800 + 50×2700;
 *             схемы раскроя без отхода: 50 → 1,8 + 0,9; 50 → 1,35 + 1,35;
 *             50 → 2,7 целиком);
 *      P2 П/ф: 2,7 м × 50 — пила исключена из маршрута (`pack_spunbond_branch`);
 *      P3 ГП: 150 × 2,7 м → 1,35 × 300 — одиночный выход раскроя;
 *      P4 ГП: 50 × 2,7 м → 2,7 × 50 — только торцевание, длина входа = ГП.
 *
 * Проверяется весь старый цикл (каталог → остатки → план → approve → запуск →
 * маршрут → отгрузка) с дополнением по пиле: сводка трансформации в четырёх
 * длинах, две порции факта с промежуточным и полным прогрессом по каждой длине.
 *
 * Все бизнес-шаги — из UI.
 *
 * Требует запущенного dev-окружения: `npm run dev` из корня проекта.
 */

const SAW_SECTION_NAME = "Пила";
/** Вход позиции-раскроя: 150 заготовок нормальной длины 2,7 м. */
const INPUT_QTY = 150;
const INPUT_LENGTH_MM = 2700;
/** Сырьевая длина нужна только для расчёта количества на подвесе. */
const RAW_LENGTH_MM = 2750;
const OUTPUTS = [
  { mm: 900, total: 50 },
  { mm: 1350, total: 100 },
  { mm: 1800, total: 50 },
  { mm: 2700, total: 50 },
] as const;
/** Порции ввода факта на пиле: 75 + 75 заготовок (ровно половина входа). */
const PORTIONS = [75, 75] as const;
const POSITIONS = 4;
/** Штуки к отгрузке по позициям плана (ШАГ 3), в порядке импорта. */
const P2_SHIPPED = 50;
const P3_SHIPPED = 300;
const P4_SHIPPED = 50;
const SHIPPED_BY_PLAN_ROW = [
  // P1: 0,9 × 50 + 1,35 × 100 + 1,8 × 50 + 2,7 × 50 = 250 шт.
  OUTPUTS.reduce((sum, out) => sum + out.total, 0),
  P2_SHIPPED,
  P3_SHIPPED,
  P4_SHIPPED,
] as const;
const PACK_GP =
  "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*30 на пачку из 10 шт";
const PACK_SPUN = "смотка спанбондом поштучно в пачке 10 штук";

/** Метка длины как в UI: мм → «1,35 м». */
function lengthLabel(mm: number): string {
  return `${String(mm / 1000).replace(".", ",")} м`;
}

type PlanOutputDto = {
  quantity?: string | number | null;
  dimensions?: { length_mm?: number } | null;
};

type PlanPositionDto = {
  id: number;
  source_sku: string;
  validation_status: string;
  input_quantity?: string | null;
  input_dimensions?: { length_mm?: number } | null;
  outputs?: PlanOutputDto[];
};

/** Числовое количество из строкового поля позиции плана. */
function qty(value: string | number | null | undefined): number {
  return parseFloat(String(value ?? "0")) || 0;
}

/** Выходы позиции плана: длина (мм) → сумма штук. */
function outputsByLength(position: PlanPositionDto): Map<number, number> {
  const result = new Map<number, number>();
  for (const output of position.outputs ?? []) {
    const mm = output.dimensions?.length_mm;
    if (mm == null) continue;
    result.set(mm, (result.get(mm) ?? 0) + qty(output.quantity));
  }
  return result;
}

/** Компактная подпись выхода в CutLayoutCell: «0,9×50». */
function cutOutputLabel(mm: number, total: number): string {
  return `${String(mm / 1000).replace(".", ",")}×${total}`;
}

/**
 * Строка задачи-раскроя P1 на пиле.
 *
 * Ищем по раскрою, а не по числам колонок: шапка свёрнутой группы на доске
 * (`TableTaskGroupRow`, SectionTasksBoard.tsx:343) рендерит артикул, размер и
 * СУММЫ плана/выдано, но НЕ рендерит `TaskExtras` — раскроя и прогресса в ней
 * нет. P1/P3/P4 попадают в одну группу (артикул + вход 2,7 м + операция
 * «Резка профиля»), а группа с несколькими задачами свёрнута по умолчанию
 * (SectionTasksBoard.tsx:692-701), поэтому фильтр по «250»/«150» находил
 * ШАПКУ группы, а не задачу, и прогресс по выходам не читался никогда.
 *
 * Выход 0,9 м есть только у P1 — это и есть однозначный маркер строки.
 * Кнопка «Завершить» строки задачи (не шапки группы: групповой кнопки на
 * доске больше нет, ADR-0064).
 */
function splitTaskRow(page: Page): Locator {
  return page
    .locator("tr")
    .filter({ has: page.getByRole("button", { name: "Завершить", exact: true }) })
    .filter({ hasText: cutOutputLabel(OUTPUTS[0].mm, OUTPUTS[0].total) })
    .first();
}

/**
 * Дождаться строк доски участка.
 *
 * Доска грузится асинхронно (react-query), причём таблица рендерится раньше
 * данных: `tbody tr` появляется примерно на 0,4 с ещё пустым, а строка задачи
 * или группа — только на ~0,7 с. Раскрытие до этого момента кликать не по чему,
 * и задача-раскрой навсегда остаётся скрытой в свёрнутой группе (`saw=false` во
 * всех раундах маршрута).
 */
async function waitForBoardRows(page: Page): Promise<void> {
  await page
    .locator(
      'tbody tr:has(button[title="Раскрыть"]), tbody tr:has(button:has-text("Завершить"))',
    )
    .first()
    .waitFor({ state: "visible", timeout: 10_000 })
    .catch(() => {});
}

/** Открыть доску участка «Пила» плиткой (UI-only) и вернуть id из URL. */
async function openSawBoard(page: Page): Promise<number> {
  await page.goto("/section-tasks");
  await expect(page.getByRole("heading", { name: "Участки" })).toBeVisible({ timeout: 10_000 });
  const tile = page
    .getByRole("button")
    .filter({ hasText: /ОЖ:|ВР:/ })
    .filter({ hasText: SAW_SECTION_NAME })
    .first();
  await expect(tile).toBeVisible({ timeout: 20_000 });
  await tile.click();
  await expect(page).toHaveURL(/\/section-tasks\/\d+/, { timeout: 15_000 });
  const sectionId = Number(page.url().match(/\/section-tasks\/(\d+)/)?.[1] ?? 0);
  expect(sectionId, "id участка пилы не читается из URL").toBeGreaterThan(0);
  return sectionId;
}

/**
 * Раскроить позицию P1 порциями через доску пилы.
 *
 * Возвращает `false`, когда резать нечего (материал ещё не доехал или задача
 * уже закрыта) — вызывающий повторит в следующем раунде маршрута.
 */
async function splitSawIntoLengthsViaUI(page: Page, sectionId: number): Promise<boolean> {
  await page.goto(`/section-tasks/${sectionId}`);
  await waitForBoardRows(page);
  // Доска прячет однотипные задачи в свёрнутую группу — раскрываем её.
  await expandBoardGroupsViaUI(page);

  // Задача-раскрой ещё не появилась/не раскрылась — вернёмся в следующем раунде.
  const row = splitTaskRow(page);
  const present = await row
    .waitFor({ state: "visible", timeout: 15_000 })
    .then(() => true, () => false);
  if (!present) {
    const texts = await page.locator("tr").allInnerTexts().catch(() => []);
    console.log(
      `[saw] строка раскроя не найдена (ждём «${INPUT_QTY} шт × ${lengthLabel(INPUT_LENGTH_MM)}»); ` +
        `строк на доске: ${texts.length} → ${texts.map((t) => t.replace(/\s+/g, " ").trim()).filter(Boolean).slice(0, 6).join(" | ")}`,
    );
    return false;
  }

  // На доске вход отображается как нормальная длина 2,7 м; сырьевая 2,75 м
  // используется backend только при расчёте количества на подвес.
  await expect(row).toContainText(lengthLabel(INPUT_LENGTH_MM));
  for (const out of OUTPUTS) {
    await expect(row).toContainText(cutOutputLabel(out.mm, out.total));
  }

  const completeBtn = () =>
    splitTaskRow(page).getByRole("button", { name: "Завершить", exact: true }).first();
  if (!(await completeBtn().isVisible().catch(() => false))) return false;
  if (!(await completeBtn().isEnabled().catch(() => false))) return false;

  let consumed = 0;
  for (let index = 0; index < PORTIONS.length; index++) {
    await completeBtn().click();
    const drawer = page.getByRole("dialog");
    await expect(drawer).toBeVisible({ timeout: 5_000 });
    // Подписи диалога факта: «Вход: 150 × 2,7 м», «Раскроено: 0», «Осталось: 150».
    const header = (await drawer.textContent()) ?? "";
    const issued = Number(header.match(/Вход:\s*(\d+)/)?.[1] ?? 0);
    const alreadyCut = Number(header.match(/Раскроено:\s*(\d+)/)?.[1] ?? 0);
    const remaining = Math.max(issued - alreadyCut, 0);
    const portion = Math.min(PORTIONS[index], remaining);
    if (portion <= 0) {
      await drawer.getByRole("button", { name: "Отмена" }).click();
      await expect(drawer).not.toBeVisible({ timeout: 10_000 });
      return false;
    }

    // Поле факта в диалоге — `type="text" inputMode="numeric"` (#192): `type="number"`
    // в `sections/` больше нет ни в одном Input, и такой локатор провисел бы до
    // таймаута теста. Полей два — «Факт (раскроено заготовок)» и «Брак», берём первое.
    // Два режима ввода факта (`470a9ce`): голое число — «факт СТАНЕТ N», ведущий
    // «+» — «добавить N к уже записанному». Первая порция идёт голым числом
    // (уже записанного факта ноль, оба режима дают 75), вторая и дальше —
    // только с «+»: голое 75 на второй порции значило бы «сделать факт
    // равным 75», то есть уменьшение с 75, которое сервер законно
    // отклоняет (исправление записанного факта живёт в журнале «Отмена
    // действий»), и диалог остался бы открытым.
    await drawer
      .locator('input[inputmode="numeric"]')
      .first()
      .fill(alreadyCut === 0 ? String(portion) : `+${portion}`);
    await drawer.getByRole("button", { name: "Сохранить" }).click();
    await expect(drawer).not.toBeVisible({ timeout: 15_000 });
    consumed += portion;

    // Проверяем ответ доски сразу после порции: P1 не исчезает из API
    // после первой порции, а после второй закономерно становится completed.
    //
    // Тело берём НЕ из перехваченного `page.waitForResponse`, а отдельным
    // запросом `page.request`: перехваченный ответ не переживает `page.goto`,
    // который уничтожает сетевой ресурс, и `.json()` падал с
    // `Protocol error (Network.getResponseBody): No resource with given
    // identifier found`. Это была не гонка данных, а способ чтения.
    await page.goto(`/section-tasks/${sectionId}`);
    const boardBody = await fetchBoardViaUI(page, sectionId);
    // P1 ищем по уникальному выходу 0,9 м, а не по `input_quantity === 150`:
    // столько же у P3, и прежний фильтр мог вернуть чужую задачу (W6).
    const transformTask = (boardBody.tasks as Array<Record<string, unknown>>).find((task) => {
      const outputs = (task.outputs ?? []) as Array<{
        dimensions?: { length_mm?: number } | null;
      }>;
      return outputs.some((output) => output.dimensions?.length_mm === OUTPUTS[0].mm);
    });
    expect(
      transformTask,
      "P1 (задача раскроя с выходом 0,9 м) отсутствует в ответе board",
    ).toBeTruthy();
    // Прямой ассерт P1: выходы из констант, а не из ответа.
    const p1Outputs = (transformTask?.outputs ?? []) as Array<{
      quantity: string | number;
      dimensions: { length_mm?: number } | null;
    }>;
    expect(p1Outputs, "у P1 не четыре выхода").toHaveLength(OUTPUTS.length);
    for (const out of OUTPUTS) {
      const row = p1Outputs.find((output) => output.dimensions?.length_mm === out.mm);
      expect(row, `у P1 нет выхода ${lengthLabel(out.mm)}`).toBeTruthy();
      expect(Number(row!.quantity)).toBe(out.total);
    }
    expect(transformTask?.status).toBe(index === PORTIONS.length - 1 ? "completed" : "partially_completed");
    expect(transformTask?.input_consumed_quantity).toBe(String(consumed));
    const lastPortion = index === PORTIONS.length - 1;

    // Доска перерисована после goto: дожидаемся её строк и раскрываем группы
    // ДО ветвления, иначе «P1 ушла из активной доски» прочиталось бы как
    // «данные ещё не приехали» и прошло бы на пустом tbody.
    await waitForBoardRows(page);
    await expandBoardGroupsViaUI(page);

    if (lastPortion) {
      // Последняя порция закрывает задание: `isTaskExecutionComplete` переводит
      // её в категорию «completed», а доска `/section-tasks/:id` по умолчанию
      // показывает только активные и ожидающие (`viewMode.completed = false`,
      // SectionsTasksPage.tsx:125) — переключателя «Завершённые» на главной
      // доске нет вовсе (`showCompletedStatus = false` по умолчанию,
      // SectionTasksBoard.tsx:497, а страница его не передаёт). Поэтому полный
      // раскрой читаем из ответа board той же строки, что и статус/списание,
      // и отдельно убеждаемся, что из активной доски строка ушла.
      const progressRows = (transformTask?.outputs_progress ?? []) as Array<{
        dimensions: { length_mm?: number } | null;
        produced_quantity: number | string;
        quantity: number | string;
      }>;
      expect(progressRows, "после полного раскроя в board нет прогресса по выходам").toHaveLength(
        OUTPUTS.length,
      );
      for (const out of OUTPUTS) {
        const row = progressRows.find((r) => r.dimensions?.length_mm === out.mm);
        expect(row, `в board нет выхода ${lengthLabel(out.mm)}`).toBeTruthy();
        expect(
          Number(row!.produced_quantity),
          `после ${consumed} заготовок выход ${lengthLabel(out.mm)}`,
        ).toBe(out.total);
      }
      await expect(
        splitTaskRow(page),
        "полностью раскроенная P1 должна уйти из активной доски",
      ).toHaveCount(0, { timeout: 15_000 });
      continue;
    }
    // Кумулятивная пропорция бэкенда: target_i = total_i × раскроено / вход.
    // Читаем `outputs_progress` из ответа доски, а не с экрана: строку
    // прогресса с доски убрали (ADR-0058), данные остались в board-API и в
    // диалоге завершения (`TaskActionDrawer`).
    const cumulative = (transformTask?.outputs_progress ?? []) as Array<{
      dimensions: { length_mm?: number } | null;
      produced_quantity: number | string;
      quantity: number | string;
    }>;
    for (const out of OUTPUTS) {
      const produced = Math.round((out.total * consumed) / INPUT_QTY);
      const row = cumulative.find((r) => r.dimensions?.length_mm === out.mm);
      expect(row, `в board нет выхода ${lengthLabel(out.mm)}`).toBeTruthy();
      expect(
        Number(row!.produced_quantity),
        `после ${consumed} заготовок выход ${lengthLabel(out.mm)}`,
      ).toBe(produced);
      expect(Number(row!.quantity)).toBe(out.total);
    }
  }

  console.log(
    `[saw] раскроено ${consumed} заготовок ${lengthLabel(INPUT_LENGTH_MM)} → ` +
      OUTPUTS.map((out) => `${out.total} × ${lengthLabel(out.mm)}`).join(" + "),
  );
  return true;
}

test.describe("@ui @ui-narrow Пила: раскрой 2,75 м на четыре длины в полном цикле", () => {
  test.beforeEach(async ({ page, loginAsAdmin }) => {
    await loginAsAdmin();
    // `reset-all` — системный сброс: он чистит и справочники импорта
    // (TRUNCATE ... import_templates), поэтому порядок обязателен — сначала
    // сброс, потом сид справочников, иначе визард плана останется без шаблона.
    await apiResetAll();
    await seedReferenceDataViaUI(page);
  });

  test("каталог → остатки → план → approve → запуск → маршрут с пилой → отгрузка", async ({
    page,
  }) => {
    // Сид + импорт + маршрут четырёх позиций не укладываются в 120с проекта.
    test.setTimeout(900_000);

    // DEBUG (временно): тела неуспешных ответов бизнес-API.
    page.on("response", async (response) => {
      if (response.status() < 400 || !response.url().includes("/api/")) return;
      const body = await response.text().catch(() => "");
      console.log(
        `[api ${response.status()}] ${response.request().method()} ${response.url()} → ${body.slice(0, 1000)}`,
      );
    });

    // ── ШАГ 1. Каталог: нормальная длина 2700 мм, сырьевая 2750 мм ───────
    await apiEnsureCatalogProduct({
      sku: SAW4_SKU,
      name: "Стык 38мм",
      lengthsMm: [INPUT_LENGTH_MM],
      rawLengthMm: RAW_LENGTH_MM,
      perimeterMm: 81.5,
      mountWidthMm: 36.9,
      quantityPerHanger: 50,
    });
    const product = await apiGetProductBySku(SAW4_SKU);
    console.log("[step1] каталог готов");

    // ── ШАГ 2. Остатки: 700 заготовок 2,75 м на «Склад сырья» ──────────────
    const rawStock = await apiGetSectionByCode("RAW_STOCK");
    await apiAddRemainder(product.id, rawStock.id, 700, "E2E остаток сырья 2750 мм", {
      length_mm: INPUT_LENGTH_MM,
    });
    console.log("[step2] остатки готовы");

    // ── ШАГ 3. План из четырёх позиций артикула ────────────────────────────
    const template = await apiGetActiveTemplate();
    const importRes = await apiSimulatePlanImport(
      [
        // P1 ГП: группа раскроя 150 × 2,7 м → 0,9 + 1,35 + 1,8 + 2,7 м
        {
          sku: SAW4_SKU,
          name: "Стык 38 мм 2,7 анод.серебро, матовый",
          raw_stock: 2958,
          color: "серебро",
          qty_per_27: INPUT_QTY,
          length_m: 2.7,
          packaging: PACK_GP,
          output_length_m: 0.9,
          output_qty: 50,
          west: 50,
          east: 0,
          kind: "ГП",
        },
        {
          sku: SAW4_SKU,
          color: "серебро",
          packaging: PACK_GP,
          output_length_m: 1.35,
          output_qty: 100,
          west: 100,
          east: 0,
          kind: "ГП",
        },
        {
          sku: SAW4_SKU,
          color: "серебро",
          packaging: PACK_GP,
          output_length_m: 1.8,
          output_qty: 50,
          west: 50,
          east: 0,
          kind: "ГП",
        },
        {
          sku: SAW4_SKU,
          color: "серебро",
          packaging: PACK_GP,
          output_length_m: 2.7,
          output_qty: 50,
          west: 50,
          east: 0,
          kind: "ГП",
        },
        // P2 П/ф: 2,7 м × 50 — пила исключена из маршрута
        {
          sku: SAW4_SKU,
          name: "Стык 38 мм 2,7 анод.серебро, матовый",
          raw_stock: 2958,
          color: "серебро",
          qty_per_27: P2_SHIPPED,
          length_m: 2.7,
          packaging: PACK_SPUN,
          output_length_m: 2.7,
          output_qty: P2_SHIPPED,
          west: null,
          east: P2_SHIPPED,
          kind: "П/ф",
        },
        // P3 ГП: 150 × 2,7 м → 1,35 × 300 (одиночный выход раскроя, «сверло»)
        {
          sku: SAW4_SKU,
          name: "Стык 38 мм 2,7 анод.серебро, матовый",
          raw_stock: 2958,
          color: "серебро",
          qty_per_27: INPUT_QTY,
          length_m: 2.7,
          operation: "сверло",
          packaging: PACK_GP,
          output_length_m: 1.35,
          output_qty: P3_SHIPPED,
          west: P3_SHIPPED,
          east: 0,
          kind: "ГП",
        },
        // P4 ГП: 50 × 2,7 м → 2,7 × 50 (только торцевание)
        {
          sku: SAW4_SKU,
          name: "Стык 38 мм 2,7 анод.серебро, матовый",
          raw_stock: 2958,
          color: "серебро",
          qty_per_27: P4_SHIPPED,
          length_m: 2.7,
          packaging: PACK_GP,
          output_length_m: 2.7,
          output_qty: P4_SHIPPED,
          west: P4_SHIPPED,
          east: 0,
          kind: "ГП",
        },
      ],
      { templateId: template.id },
    );
    await apiApplyChangeSet(importRes.production_plan_id, importRes.change_set_id);

    // ── Прямые ассерты P1–P4 (порядок импорта) ─────────────────────────────
    // Ожидания — константы спеки. P2/P4 совпадают по входу и выходу (50 × 2,7)
    // и различаются только строкой плана, поэтому позиции читаются из API в
    // порядке source_row_number, а не ищутся по количеству (W6).
    const planPositions = (await apiGetPlanPositions(
      importRes.production_plan_id,
    )) as PlanPositionDto[];
    expect(planPositions, "в плане не четыре позиции").toHaveLength(POSITIONS);
    const [p1, p2, p3, p4] = planPositions;
    for (const position of planPositions) {
      expect(position.source_sku).toBe(SAW4_SKU);
      expect(position.validation_status).toBe("valid");
    }

    // P1: 150 × 2,7 → 0,9×50 + 1,35×100 + 1,8×50 + 2,7×50 (250 шт).
    expect(qty(p1.input_quantity), "вход P1").toBe(INPUT_QTY);
    expect(p1.input_dimensions?.length_mm, "длина входа P1").toBe(INPUT_LENGTH_MM);
    expect(outputsByLength(p1), "раскрой P1").toEqual(
      new Map(OUTPUTS.map((out) => [out.mm, out.total])),
    );

    // P2 П/ф: 50 × 2,7 → 2,7×50, пила исключена из маршрута.
    expect(qty(p2.input_quantity), "вход P2").toBe(P2_SHIPPED);
    expect(outputsByLength(p2), "выход P2").toEqual(
      new Map([[INPUT_LENGTH_MM, P2_SHIPPED]]),
    );

    // P3 ГП: 150 × 2,7 → 1,35×300 (одиночный выход).
    expect(qty(p3.input_quantity), "вход P3").toBe(INPUT_QTY);
    expect(outputsByLength(p3), "выход P3").toEqual(
      new Map([[1350, P3_SHIPPED]]),
    );

    // P4 ГП: 50 × 2,7 → 2,7×50 (только торцевание).
    expect(qty(p4.input_quantity), "вход P4").toBe(P4_SHIPPED);
    expect(outputsByLength(p4), "выход P4").toEqual(
      new Map([[INPUT_LENGTH_MM, P4_SHIPPED]]),
    );

    await page.goto("/planning");
    await expect(page.getByRole("heading", { name: "План", exact: true })).toBeVisible({
      timeout: 10_000,
    });
    await waitForPlanningTableViaUI(page);
    console.log("[step3] план импортирован");

    // ── ШАГ 4. Утверждение всех четырёх позиций ────────────────────────────
    // Таблица плана живёт на react-query: сразу после approve предыдущей
    // позиции строк с кнопкой «Утвердить» может ещё не быть в DOM (перерисовка
    // после reload), и `findApprovablePositionViaUI` вернул бы null. Раньше цикл
    // на этом `break`вался и падал с «утверждены не все позиции плана» — ждём
    // следующую утверждаемую позицию, а не сдаёмся на первом пустом снимке.
    const positions: ApprovablePosition[] = [];
    // Уже утверждённые позиции исключаем из выбора. `findApprovablePositionViaUI`
    // отбирает строку по наличию кнопки «Утвердить», а таблица перерисовывается
    // по react-query: в момент следующей итерации уже утверждённая строка ещё
    // может быть в DOM со старым состоянием, и цикл подхватывал её повторно —
    // approve уходил на позицию, которая уже утверждена. Из-за этого падал
    // `waitForResponse` (второй POST не уходит) и `expect(positions.length)`
    // (набиралось меньше POSITIONS уникальных позиций за отведённые попытки).
    const approved = new Set<number>();
    for (let attempt = 0; attempt < POSITIONS * 6 && positions.length < POSITIONS; attempt++) {
      const position = await findApprovablePositionViaUI(page);
      if (!position || approved.has(position.id)) {
        // Уже утверждали эту строку: ждём, пока таблица её обновит, и берём
        // следующую, вместо того чтобы повторно кликать «Утвердить».
        await page.waitForTimeout(1_000);
        continue;
      }
      expect(position.sku, "в плане неожиданный артикул").toContain(SAW4_SKU);
      await approvePositionViaUI(page, position);
      approved.add(position.id);
      positions.push(position);
      console.log(`[step4] позиция #${position.id} утверждена`);
    }
    expect(positions.length, "утверждены не все позиции плана").toBe(POSITIONS);
    expect(
      new Set(positions.map((position) => position.id)),
      "утверждённые позиции ≠ позиции плана",
    ).toEqual(new Set(planPositions.map((position) => position.id)));

    // ── ШАГ 5. Запуск в работу ─────────────────────────────────────────────
    for (const position of positions) {
      await takeToWorkViaUI(page, position);
      console.log(`[step5] позиция #${position.id} запущена`);
    }

    // ── ШАГ 6. Маршрут: раскрой на пиле порциями + остальные участки ───────
    const sawSectionId = await openSawBoard(page);
    let sawSplitDone = false;
    for (let round = 0; round < 40; round++) {
      const sent = await sendReadyTransfersViaUI(page, SAW4_SKU);
      // Пила — строго до общего завершения задач: иначе П1 уйдёт полной порцией.
      if (!sawSplitDone) {
        sawSplitDone = await splitSawIntoLengthsViaUI(page, sawSectionId);
      }
      // Маршрут назначает система — участки не перечисляем, обходим доски как есть.
      const completed = await completeAllSectionTasksViaUI(page, SAW4_SKU);
      console.log(`[step6] раунд ${round}: sent=${sent} completed=${completed} saw=${sawSplitDone}`);
      if (sent === 0 && completed === 0 && sawSplitDone) break;
    }
    expect(sawSplitDone, "раскрой четырёх длин на пиле не выполнен").toBe(true);

    // Остатки по четырём длинам с фильтром локации SAWING: полный цикл вынес
    // с пилы каждый выход — ни одна длина не застряла на участке. Нули здесь
    // и есть сверка «по длинам»: баланс пилы не схлопывается в общую сумму,
    // а проверяется отдельно для 0,9 / 1,35 / 1,8 / 2,7 м.
    const balancesRes = await page.request.get(
      `/api/stock/balance/by-product/${product.id}`,
    );
    expect(
      balancesRes.ok(),
      `балансы продукта: HTTP ${balancesRes.status()}`,
    ).toBeTruthy();
    const balances = (await balancesRes.json()) as Array<{
      location_id: number;
      balance_qty: string;
      dimensions: { length_mm?: number } | null;
    }>;
    const sawingBalances = balances.filter(
      (row) => row.location_id === sawSectionId,
    );
    for (const out of OUTPUTS) {
      const left = sawingBalances
        .filter((row) => row.dimensions?.length_mm === out.mm)
        .reduce((sum, row) => sum + Number(row.balance_qty), 0);
      expect(left, `на пиле остался ${lengthLabel(out.mm)}`).toBe(0);
    }
    console.log("[step6] маршрут пройден");

    // ── ШАГ 7. Все четыре позиции доехали до «Отправлено» ──────────────────
    // Ожидание по каждой позиции — из плана (ШАГ 3), в порядке импорта:
    // у P1 к отгрузке идут все четыре выхода раскроя (250 шт).
    await expectShippedViaUI(
      page,
      SAW4_SKU,
      planPositions.map((position, index) => ({
        positionId: position.id,
        quantity: SHIPPED_BY_PLAN_ROW[index]!,
      })),
    );
    console.log("[step7] отгрузка подтверждена");
  });
});
