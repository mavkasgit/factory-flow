import { test, expect } from "./fixtures";
import {
  apiAddRemainder,
  apiApplyChangeSet,
  apiApprovePosition,
  apiCompleteTask,
  apiEnsureCatalogProduct,
  apiGetActiveTemplate,
  apiGetPlanPositions,
  apiGetProductBySku,
  apiGetRouteDetail,
  apiGetSectionByCode,
  apiGetStockBalances,
  apiResetAll,
  apiSimulatePlanImport,
  apiTakeToWork,
  type PlanPositionRow,
  type RouteDetailOut,
} from "./api-helpers";
import {
  arriveAtRoute,
  completeAllSectionTasksViaUI,
  fetchBoardViaUI,
  seedReferenceDataViaUI,
  sendReadyTransfersViaUI,
  transferRouteChainViaUI,
} from "./ui-helpers";

/**
 * @ui — анод-пара (#559): ОДИН артикул двумя строками плана.
 *
 * Форма из демо-фикстуры (`_ANOD_SPUNBOND_ROWS` / `_ANOD_STRETCH_ROWS`):
 * одинаковый SKU, цвет и длина, но разный вид выпуска. Вид выпуска задаёт
 * упаковочную операцию (`pack_types`: «П/ф» → `PACK_SPUNBOND`, «ГП» →
 * `PACK_STRETCH`) и маршрут: ГП заходит на пилу/упаковку, П/ф — нет, но
 * анодирование есть у обоих.
 *
 * Проверяется то, чего не видит ни один существующий pair-сценарий:
 *   1. Две разные позиции одного SKU доходят до ANODIZING и на печати участка
 *      сходятся в ОДНУ строку с разбивкой «Спанбонд 300 · Стрейч 200».
 *   2. После закрытия анодирования у обеих сторон есть остаток на ANODIZING,
 *      и его группа `completed_operations` несёт свой вид упаковки.
 *   3. Маршрут ГП после анодирования идёт на пилу и упаковку; маршрут П/ф
 *      туда не заходит вовсе.
 *
 * Сетап — API (каталог, остаток, импорт, approve, запуск). Печать — через UI
 * и web-first ассерты; маршрут — API/журнал передач. Артикулу выставлен
 * `skip_shot_blast`, поэтому до анодирования нет дробеструя и склада
 * подготовки — сценарий начинается с той стадии, которую проверяет.
 */

const SKU = "ЮП-559";
const NAME = "Анод-пара #559";
const COLOR = "золото";
const LENGTH_MM = 2700;
/** П/ф идёт на спанбонд. */
const PF_QTY = 300;
/** ГП идёт на стрейч. */
const GP_QTY = 200;
const TOTAL_QTY = PF_QTY + GP_QTY;
const PF_PACK = "смотка спанбондом поштучно в пачке 10 штук";
const GP_PACK =
  "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*30 на пачку из 10 шт";

const ANODIZING_NAME = "Анодирование";
const SAWING_NAME = "Пила";
const PACKING_NAME = "Упаковка";

function sectionCodes(route: RouteDetailOut): string[] {
  return route.steps.map((step) => step.section_code ?? "");
}

test.describe("@ui Анод-пара: П/ф спанбонд и ГП стрейч одного SKU", () => {
  test.beforeEach(async ({ page, loginAsAdmin }) => {
    await loginAsAdmin();
    // Порядок обязателен: `reset-all` чистит и справочники импорта
    // (TRUNCATE … import_templates), поэтому сид шаблонов идёт после сброса.
    await apiResetAll();
    await seedReferenceDataViaUI(page);
  });

  test("печать сводит стороны в одну строку, остатки на анодировании, ГП идёт на пилу/упаковку", async ({
    page,
  }) => {
    test.slow();
    test.setTimeout(600_000);

    page.on("response", async (response) => {
      if (response.status() < 400 || !response.url().includes("/api/")) return;
      const body = await response.text().catch(() => "");
      console.log(
        `[api ${response.status()}] ${response.request().method()} ${response.url()} → ${body.slice(0, 400)}`,
      );
    });

    // ── ШАГ 1. Каталог и сырьё: без дробеструя, анодирование первое ───────
    await apiEnsureCatalogProduct({
      sku: SKU,
      name: NAME,
      lengthsMm: [LENGTH_MM],
      skipShotBlast: true,
      perimeterMm: 60,
      mountWidthMm: 15,
    });
    const product = await apiGetProductBySku(SKU);
    const rawStock = await apiGetSectionByCode("RAW_STOCK");
    await apiAddRemainder(product.id, rawStock.id, TOTAL_QTY, "E2E #559 сырьё анод-пары", {
      length_mm: LENGTH_MM,
    });
    console.log(`[step1] ${SKU} → id=${product.id}, сырьё ${TOTAL_QTY} шт.`);

    // ── ШАГ 2. Две строки одного SKU: П/ф и ГП ────────────────────────────
    // Строки различаются только видом выпуска (и текстом упаковки из реального
    // плана): импорт сохраняет их двумя позициями, а маршрут строит по-разному.
    const template = await apiGetActiveTemplate();
    const importRes = await apiSimulatePlanImport(
      [
        {
          sku: SKU,
          name: NAME,
          raw_stock: TOTAL_QTY,
          color: COLOR,
          qty_per_27: PF_QTY,
          length_m: 2.7,
          packaging: PF_PACK,
          output_length_m: 2.7,
          output_qty: PF_QTY,
          west: PF_QTY,
          east: 0,
          kind: "П/ф",
        },
        {
          sku: SKU,
          name: NAME,
          raw_stock: TOTAL_QTY,
          color: COLOR,
          qty_per_27: GP_QTY,
          length_m: 2.7,
          packaging: GP_PACK,
          output_length_m: 2.7,
          output_qty: GP_QTY,
          west: GP_QTY,
          east: 0,
          kind: "ГП",
        },
      ],
      // Количества строк входят в проверку разбивки печати: не округляем их
      // под норму подвеса, иначе 300 стало бы 320.
      { templateId: template.id, normalizeHangerQuantity: false },
    );
    await apiApplyChangeSet(importRes.production_plan_id, importRes.change_set_id);

    const positions = (await apiGetPlanPositions(importRes.production_plan_id)) as PlanPositionRow[];
    expect(positions, "импорт дал не две позиции одного SKU").toHaveLength(2);
    expect(positions.map((position) => position.source_sku)).toEqual([SKU, SKU]);

    // ── ШАГ 3. Маршруты: анодирование у обоих, пила/упаковка только у ГП ──
    const routes = await Promise.all(
      positions.map((position) => {
        expect(position.route_id, `у позиции #${position.id} нет маршрута`).toBeTruthy();
        return apiGetRouteDetail(position.route_id!);
      }),
    );
    const gpIndex = routes.findIndex((route) => {
      const codes = sectionCodes(route);
      return codes.includes("SAWING") && codes.includes("PACKING");
    });
    const pfIndex = routes.findIndex((route) => {
      const codes = sectionCodes(route);
      return !codes.includes("SAWING") && !codes.includes("PACKING");
    });
    expect(gpIndex, "не нашлась ГП-позиция с пилой и упаковкой").toBeGreaterThanOrEqual(0);
    expect(pfIndex, "не нашлась П/ф-позиция без пилы и упаковки").toBeGreaterThanOrEqual(0);
    expect(pfIndex, "одна и та же позиция не может быть обеими сторонами").not.toBe(gpIndex);
    for (const route of routes) {
      expect(sectionCodes(route), "анодирование должно быть в обоих маршрутах").toContain(
        "ANODIZING",
      );
    }
    const pf = positions[pfIndex];
    const gp = positions[gpIndex];
    console.log(
      `[step3] П/ф #${pf.id}: ${sectionCodes(routes[pfIndex]).join(" → ")}; ` +
        `ГП #${gp.id}: ${sectionCodes(routes[gpIndex]).join(" → ")}`,
    );

    // ── ШАГ 4. Утверждение и запуск: обе задачи нужны на анодировании ──────
    for (const position of positions) {
      await apiApprovePosition(importRes.production_plan_id, position.id);
    }
    // `autoIssue` — автоподбор источника: без него задания только создаются,
    // остаются в ожидании «Сырьё ещё не поступило» и на доску не приходят.
    const launch = await apiTakeToWork(
      positions.map((position) => position.id),
      { autoIssue: true },
    );
    expect(launch.results).toHaveLength(2);
    for (const result of launch.results) {
      expect(result.status, result.reason ?? "запуск позиции не удался").toBe("success");
    }
    console.log("[step4] обе позиции запущены");

    // ── ШАГ 5. Печать участка: ДВЕ стороны → ОДНА строка ─────────────────
    await arriveAtRoute(page, "/section-tasks");
    const anodTile = page
      .getByRole("button")
      .filter({ hasText: /ОЖ:|ВР:/ })
      .filter({ hasText: ANODIZING_NAME })
      .first();
    await expect(anodTile, "на «Участках» нет плитки анодирования").toBeVisible({
      timeout: 20_000,
    });
    await anodTile.click();
    await expect(page).toHaveURL(/\/section-tasks\/\d+/, { timeout: 15_000 });
    // Доска может показать задачи свёрнутой группой (`board-group`) — для
    // печати это неважно: лист собирается из того же ответа board. Ждём любую
    // строку данных, а не конкретно раскрытую задачу.
    await expect(
      page.locator('tr[data-row-kind="board-group"], tr[data-task-id]').first(),
    ).toBeVisible({ timeout: 20_000 });

    await page.getByRole("button", { name: "Печать плана" }).click();
    const planSheet = page.getByRole("dialog", { name: /^План:/ });
    await expect(planSheet).toBeVisible({ timeout: 10_000 });

    // Профиль печати анодирования может не включать «Упаковку» — включаем её
    // кнопкой окна, не полагаясь на сохранённые настройки стенда.
    const packagingHeader = planSheet.getByRole("columnheader", {
      name: "Упаковка",
      exact: true,
    });
    if ((await packagingHeader.count()) === 0) {
      await planSheet.getByRole("button", { name: "Упаковка", exact: true }).click();
      await expect(packagingHeader).toBeVisible();
    }

    // ЭТАЛОН: импорт дал две позиции, а печать свела их в одну строку —
    // обе упаковки и оба количества в одной строке.
    const merged = planSheet
      .locator("tbody tr")
      .filter({ hasText: SKU })
      .filter({ hasText: "Спанбонд" })
      .filter({ hasText: "Стрейч" });
    await expect(merged, "две стороны анод-пары не слились в одну печатную строку").toHaveCount(
      1,
    );
    await expect(merged.first()).toContainText(`Спанбонд ${PF_QTY} · Стрейч ${GP_QTY}`);
    console.log(`[step5] печать: ${SKU} → Спанбонд ${PF_QTY} · Стрейч ${GP_QTY}`);

    await planSheet.getByRole("button", { name: "Закрыть", exact: true }).first().click();
    await expect(planSheet).not.toBeVisible();

    // ── ШАГ 6. Анодирование закрыто: остаток у обеих сторон ───────────────
    // Доска уже открыта на анодировании. Завершаем обе задачи через API БЕЗ
    // авто-передачи: иначе массовый путь сразу увозит готовое (П/ф — на склад
    // ГП), и остатка на анодировании уже нет. Группа `completed_operations`
    // после завершения несёт операции этапа — цвет и свой вид упаковки.
    const anodSectionId = Number(page.url().match(/\/section-tasks\/(\d+)/)?.[1] ?? 0);
    expect(anodSectionId, "id участка анодирования не читается из URL").toBeGreaterThan(0);
    const board = await fetchBoardViaUI(page, anodSectionId);
    const anodTasks = (board.tasks as Array<Record<string, unknown>>).filter(
      (task) => task.product_sku === SKU,
    );
    expect(anodTasks, "на анодировании не обе задачи анод-пары").toHaveLength(2);
    for (const task of anodTasks) {
      const planned = Number(task.planned_quantity ?? 0);
      expect(planned, `задача #${String(task.id)} без планового количества`).toBeGreaterThan(0);
      const done = await apiCompleteTask(Number(task.id), planned);
      expect(
        Number(done.completed_quantity),
        `задача #${String(task.id)} закрыта не полностью`,
      ).toBe(planned);
    }
    console.log(`[step6] анодирование закрыто: ${anodTasks.length} задачи без авто-передачи`);

    const anodizing = await apiGetSectionByCode("ANODIZING");
    const balances = await apiGetStockBalances(product.id);
    const anodRows = balances.filter(
      (row) => row.location_id === anodizing.id && Number(row.balance_qty) > 0,
    );
    const pfRow = anodRows.find((row) => row.completed_operations?.includes("PACK_SPUNBOND"));
    const gpRow = anodRows.find((row) => row.completed_operations?.includes("PACK_STRETCH"));
    expect(pfRow, "у П/ф нет остатка на анодировании").toBeTruthy();
    expect(gpRow, "у ГП нет остатка на анодировании").toBeTruthy();
    expect(Number(pfRow!.balance_qty), "остаток П/ф на анодировании").toBe(PF_QTY);
    expect(Number(gpRow!.balance_qty), "остаток ГП на анодировании").toBe(GP_QTY);

    const anodOperationCode = (route: RouteDetailOut): string | null =>
      route.steps.find((step) => step.section_code === "ANODIZING")?.operation_code ?? null;
    const pfAnodOp = anodOperationCode(routes[pfIndex]);
    const gpAnodOp = anodOperationCode(routes[gpIndex]);
    if (pfAnodOp) expect(pfRow!.completed_operations).toContain(pfAnodOp);
    if (gpAnodOp) expect(gpRow!.completed_operations).toContain(gpAnodOp);
    // Группа остатка — именно своя сторона: у П/ф нет стрейча, у ГП нет спанбонда.
    expect(pfRow!.completed_operations).not.toContain("PACK_STRETCH");
    expect(gpRow!.completed_operations).not.toContain("PACK_SPUNBOND");
    console.log(
      `[step6] анодирование: П/ф ops=${pfRow!.completed_operations?.join(",")} (${pfRow!.balance_qty}), ` +
        `ГП ops=${gpRow!.completed_operations?.join(",")} (${gpRow!.balance_qty})`,
    );

    // ── ШАГ 7. ГП уходит на пилу/упаковку, П/ф — нет ─────────────────────
    // Маршрут проходим до момента, когда ГП реально побывал на пиле и
    // упаковке. П/ф тем же временем идёт своей складской цепочкой — его
    // журнал не должен содержать этих участков ни на одном раунде.
    let gpChain: string[] = [];
    let pfChain: string[] = [];
    for (let round = 0; round < 15; round++) {
      const sent = await sendReadyTransfersViaUI(page, SKU);
      const done = await completeAllSectionTasksViaUI(page, SKU);
      gpChain = await transferRouteChainViaUI(page, SKU, gp.id);
      pfChain = await transferRouteChainViaUI(page, SKU, pf.id);
      console.log(
        `[step7] раунд ${round}: передано ${sent}, завершено ${done}; ` +
          `ГП: ${gpChain.join(" → ")}; П/ф: ${pfChain.join(" → ")}`,
      );
      expect(pfChain, "П/ф не должен заходить на пилу").not.toContain(SAWING_NAME);
      expect(pfChain, "П/ф не должен заходить на упаковку").not.toContain(PACKING_NAME);
      if (gpChain.includes(SAWING_NAME) && gpChain.includes(PACKING_NAME)) break;
      if (sent === 0 && done === 0) break;
    }
    expect(gpChain, "ГП не дошёл до пилы").toContain(SAWING_NAME);
    expect(gpChain, "ГП не дошёл до упаковки").toContain(PACKING_NAME);
    console.log(`[step7] ГП прошёл: ${gpChain.join(" → ")}; П/ф: ${pfChain.join(" → ")}`);
  });
});
