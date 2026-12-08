import { test, expect, type Page } from "./fixtures";
import path from "path";
import { fileURLToPath } from "url";
import {
  apiAddRemainder,
  apiEnsureCatalogProduct,
  apiGetAllPlanPositions,
  apiGetProductBySku,
  apiGetRouteDetail,
  apiGetSectionByCode,
  apiGetStockBalances,
  apiResetAll,
  type PlanPositionRow,
} from "./api-helpers";
import {
  approvePositionViaUI,
  completeAllSectionTasksViaUI,
  E2E_SKU,
  ensureE2ECatalogViaUI,
  seedReferenceDataViaUI,
  sendReadyTransfersViaUI,
  takeToWorkViaUI,
  transferRouteChainViaUI,
  waitForPlanningTableViaUI,
} from "./ui-helpers";

/**
 * @ui — тикет #313: «План подготовительного участка», расширено #558.
 *
 * Файл несёт ЧЕТЫРЕ позиции — все варианты подготовительного маршрута:
 * сверло + дробеструй, пресс-окно + дробеструй, пресс-гребёнка + дробеструй и
 * чистый дробеструй. Сценарий проводит каждую позицию до `PREP_STOCK` и
 * сверяет:
 *   • состав и порядок секций каждого маршрута (по `section_code`, а не
 *     размером множества имён);
 *   • операцию производственных этапов (окно и гребёнка — разные операции
 *     одного участка, поэтому одинаковый состав секций их не различает);
 *   • фактический путь материала по «Журналу передач»;
 *   • остаток `PREP_STOCK` по каждой группе `completed_operations` — ровно
 *     плановое количество строки файла.
 *
 * Маршрут не хардкодится в UI: он читается из `GET /api/routes/{id}` и журнала
 * передач. Константы ниже — ожидаемые данные теста (колонка «Операция» и
 * «Кол-во, шт» файла-фикстуры), а не копия правил подбора.
 */

const PREP_TEMPLATE_NAME = "План подготовительного участка";
const NORMAL_LENGTH_MM = 3000;

type PrepVariant = {
  label: string;
  /** Плановое количество строки файла — оно же остаток `PREP_STOCK`. */
  quantity: number;
  /** Ожидаемый маршрут: RAW_STOCK → работы подготовки → PREP_STOCK. */
  sections: string[];
  /** Операции ПРОИЗВОДСТВЕННЫХ этапов (склад и терминал операций не несут). */
  operations: string[];
};

const VARIANTS: PrepVariant[] = [
  {
    label: "сверло + дробеструй",
    quantity: 300,
    sections: ["RAW_STOCK", "DRILLING", "SHOT_BLAST", "PREP_STOCK"],
    operations: ["DRILL", "SHOT"],
  },
  {
    label: "пресс-окно + дробеструй",
    quantity: 200,
    sections: ["RAW_STOCK", "PRESSING", "SHOT_BLAST", "PREP_STOCK"],
    operations: ["PRESS_WINDOW", "SHOT"],
  },
  {
    label: "пресс-гребёнка + дробеструй",
    quantity: 150,
    sections: ["RAW_STOCK", "PRESSING", "SHOT_BLAST", "PREP_STOCK"],
    operations: ["PRESS_COMB", "SHOT"],
  },
  {
    label: "чистый дробеструй",
    quantity: 100,
    sections: ["RAW_STOCK", "SHOT_BLAST", "PREP_STOCK"],
    operations: ["SHOT"],
  },
];

const PLANNED_TOTAL = VARIANTS.reduce((sum, variant) => sum + variant.quantity, 0);

// ESM: `__dirname` не существует — каталог берём из `import.meta.url`,
// тем же приёмом, что в `ui-helpers.ts`.
const __dirname = path.dirname(fileURLToPath(import.meta.url));
// Фикстура и загрузчик живут ЗДЕСЬ, а не в `ui-helpers.ts`: тот файл правит
// параллельный срез (#312), и общая правка разошлась бы при слиянии. Обе
// вещи нужны только этому сценарию.
const PREP_STAGE_PLAN_XLS_PATH = path.resolve(
  __dirname,
  "testdata/План подготовительного участка.xlsx",
);

/**
 * Импорт xlsx через визард плана ВЫБРАННЫМ шаблоном (#313).
 *
 * Копия `uploadTestFileViaUI`, но с другим шаблоном: там имя зашито в два
 * места (кнопка на экране и option в комбобоксе), и параметр заставил бы
 * молча переиспользовать ту же ветку «Упаковочной карты РП».
 */
async function uploadPlanWithTemplateViaUI(
  page: Page,
  filePath: string,
  templateName: string,
) {
  const templateBtn = page.getByRole("button", { name: new RegExp(templateName, "i") });
  if ((await templateBtn.count()) > 0) {
    await templateBtn.first().click();
  } else {
    await page.getByRole("button", { name: "Добавить файл" }).click();
    const uploadWizard = page.getByRole("dialog");
    await expect(uploadWizard).toBeVisible({ timeout: 10_000 });
    await uploadWizard.getByRole("combobox").first().click();
    await page.getByRole("option", { name: new RegExp(templateName, "i") }).click();
  }

  const wizard = page.getByRole("dialog");
  await expect(wizard).toBeVisible({ timeout: 10_000 });
  await wizard.locator('input[type="file"]').setInputFiles(filePath);

  const applyBtn = wizard.getByRole("button", { name: /применить изменения/i });
  await expect(applyBtn).toBeEnabled({ timeout: 120_000 });
  await applyBtn.click();

  const confirmDialog = page.getByRole("alertdialog");
  await expect(confirmDialog).toBeVisible({ timeout: 10_000 });
  await confirmDialog
    .getByRole("button", { name: /загрузить с ошибками|загрузить \(/i })
    .first()
    .click();

  await expect(confirmDialog).not.toBeVisible({ timeout: 30_000 });
  await expect(wizard.getByText("Изменения применены")).toBeVisible({ timeout: 120_000 });
  await wizard.getByRole("button", { name: "Закрыть" }).first().click();
  await expect(wizard).not.toBeVisible({ timeout: 10_000 });
}

test.describe("@ui План подготовительного участка: все варианты маршрута → PREP_STOCK", () => {
  test.beforeEach(async ({ page, loginAsAdmin }) => {
    await loginAsAdmin();
    // Порядок обязателен: `reset-all` чистит и справочники импорта
    // (TRUNCATE … import_templates), поэтому справочники сеются после сброса.
    await apiResetAll();
    await seedReferenceDataViaUI(page);
  });

  test("все четыре варианта доходят до PREP_STOCK с точным остатком", async ({ page }) => {
    test.slow();
    // Четыре позиции вместо одной: свой запас по времени, а не «дважды slow».
    test.setTimeout(600_000);

    page.on("response", async (response) => {
      if (response.status() < 400 || !response.url().includes("/api/")) return;
      const body = await response.text().catch(() => "");
      console.log(
        `[api ${response.status()}] ${response.request().method()} ${response.url()} → ${body.slice(0, 400)}`,
      );
    });

    // ── ШАГ 1. Артикул в справочнике сырья ────────────────────────────────
    await ensureE2ECatalogViaUI(page);
    // `ensureE2ECatalogViaUI` создаёт только ЮП-3270/2083, а сценарию нужен
    // ЮП-009: данные принадлежат тесту (frontend/e2e/AGENTS.md §7).
    await apiEnsureCatalogProduct({
      sku: E2E_SKU,
      name: "Уголок 15*15",
      lengthsMm: [NORMAL_LENGTH_MM],
      rawLengthMm: 3050,
      perimeterMm: 60,
      mountWidthMm: 15,
    });
    const product = await apiGetProductBySku(E2E_SKU);
    console.log(`[step1] артикул ${E2E_SKU} → id=${product.id}`);

    // ── ШАГ 2. Остаток на «Склад сырья» ──────────────────────────────────
    // Старт любого подготовительного маршрута — RAW_STOCK, и все четыре
    // позиции берут сырьё из одного остатка (артикул и габарит совпадают).
    // Запас — плановая сумма всех строк, а не «первой позиции»: иначе вторая
    // выдача не пройдёт, и маршрут встанет на первом участке.
    const rawStock = await apiGetSectionByCode("RAW_STOCK");
    await apiAddRemainder(
      product.id,
      rawStock.id,
      PLANNED_TOTAL + 250,
      "E2E остаток подготовки",
      { length_mm: NORMAL_LENGTH_MM },
      [],
    );
    console.log(`[step2] остаток на складе сырья: ${PLANNED_TOTAL + 250}`);

    // ── ШАГ 3. Импорт файла новым шаблоном ───────────────────────────────
    await page.goto("/planning");
    await expect(page.getByRole("heading", { name: "План", exact: true })).toBeVisible({
      timeout: 10_000,
    });
    await uploadPlanWithTemplateViaUI(page, PREP_STAGE_PLAN_XLS_PATH, PREP_TEMPLATE_NAME);
    await waitForPlanningTableViaUI(page);

    const rows = page.locator('[id^="plan-position-"]');
    await expect(rows.first()).toBeVisible({ timeout: 30_000 });
    await expect(rows).toHaveCount(VARIANTS.length, { timeout: 30_000 });

    // Ни одна строка не должна остаться без маршрута: иначе approve
    // форс-аппрувит расхождение, и проверка «подготовительный маршрут»
    // прошла бы на позиции, которой маршрута нет.
    const planRows = await rows.evaluateAll((els) =>
      els.map((el) => {
        const cells = Array.from(el.children) as HTMLElement[];
        return {
          id: el.id,
          route: cells[6]?.textContent?.trim() ?? "",
          errors: cells[7]?.textContent?.trim() ?? "",
        };
      }),
    );
    expect(
      planRows.filter((r) => /Не назначен|Нажмите для выбора/i.test(r.route)),
      "строки остались без маршрута",
    ).toEqual([]);
    expect(
      planRows.filter((r) => !r.route),
      "у части строк пустое имя маршрута",
    ).toEqual([]);

    // ── ШАГ 4. Маршруты: точный состав секций каждого варианта ───────────
    const all = await apiGetAllPlanPositions();
    const prepPositions = all.positions.filter((p) => p.source_sku === E2E_SKU);
    expect(
      prepPositions,
      `в плане не ${VARIANTS.length} позиций ${E2E_SKU}: ${prepPositions.map((p) => p.id).join(",")}`,
    ).toHaveLength(VARIANTS.length);

    // Количество каждой строки уникально в файле — это надёжная привязка
    // позиции к варианту без опоры на порядок рендера таблицы.
    const byQuantity = new Map(prepPositions.map((p) => [Number(p.quantity), p]));
    const plans: Array<{ variant: PrepVariant; position: PlanPositionRow; routeSteps: Array<{ section_code: string | null; section_name: string | null; operation_code: string | null; stage_kind: string }> }> = [];
    const sectionNameByCode = new Map<string, string>();

    for (const variant of VARIANTS) {
      const position = byQuantity.get(variant.quantity);
      expect(
        position,
        `в плане нет позиции «${variant.label}» с количеством ${variant.quantity}`,
      ).toBeTruthy();
      expect(position!.route_id, `у позиции «${variant.label}» нет маршрута`).toBeTruthy();

      const route = await apiGetRouteDetail(position!.route_id!);
      // Сравниваем УПОРЯДОЧЕННЫЙ список кодов секций, а не размер множества:
      // window и comb дают одинаковый состав, но не эквивалентны по операциям;
      // чистый дробеструй — вообще другая длина маршрута.
      expect(route.steps.map((s) => s.section_code), `секции маршрута «${variant.label}»`).toEqual(
        variant.sections,
      );
      // Складские этапы операций не несут — сверяем только производственные.
      const productionOps = route.steps
        .filter((s) => s.stage_kind === "production")
        .map((s) => s.operation_code);
      expect(productionOps, `операции маршрута «${variant.label}»`).toEqual(variant.operations);

      for (const step of route.steps) {
        if (step.section_code && step.section_name) {
          sectionNameByCode.set(step.section_code, step.section_name);
        }
      }
      plans.push({ variant, position: position!, routeSteps: route.steps });
      console.log(
        `[step4] «${variant.label}»: ${route.steps
          .map((s) => `${s.section_code}:${s.operation_code ?? "—"}`)
          .join(" → ")}`,
      );
    }

    // ── ШАГ 5. Утверждение и запуск всех позиций ─────────────────────────
    for (const { variant, position } of plans) {
      await approvePositionViaUI(page, { id: position.id, sku: E2E_SKU });
      console.log(`[step5] «${variant.label}»: позиция #${position.id} утверждена`);
    }
    for (const { variant, position } of plans) {
      await takeToWorkViaUI(page, { id: position.id, sku: E2E_SKU });
      console.log(`[step5] «${variant.label}»: позиция #${position.id} запущена`);
    }

    // ── ШАГ 6. Проведение всех маршрутов до PREP_STOCK ───────────────────
    // Все четыре позиции — один артикул и габарит, поэтому задачи видны на
    // общих досках; обход идёт по всем производственным участкам маршрутов,
    // а `sendReadyTransfersViaUI` отправляет готовые строки этого артикула.
    const productionSections = [
      ...new Set(
        VARIANTS.flatMap((variant) =>
          variant.sections
            .filter((code) => code !== "RAW_STOCK" && code !== "PREP_STOCK")
            .map((code) => sectionNameByCode.get(code))
            .filter((name): name is string => Boolean(name)),
        ),
      ),
    ];

    let idleRounds = 0;
    let round = 0;
    for (; round < 60; round++) {
      const sent = await sendReadyTransfersViaUI(page, E2E_SKU);
      const completed = await completeAllSectionTasksViaUI(page, E2E_SKU, productionSections);
      console.log(`[step6] раунд ${round}: передано ${sent}, завершено задач ${completed}`);
      if (sent === 0 && completed === 0) {
        if (++idleRounds >= 2) break;
      } else {
        idleRounds = 0;
      }
    }
    expect(round, "маршруты не завершились за отведённые раунды").toBeLessThan(60);

    // Фактический путь материала каждой позиции — из «Журнала передач»:
    // RAW_STOCK в журнал не попадает как получатель, поэтому ожидаем
    // производственные участки по порядку. PREP_STOCK сюда не входит:
    // с ADR-0092 (#554) финальный выпуск пишет StockTransaction напрямую и
    // строки Transfer не создаёт — приезд на склад подготовки подтверждает
    // остаток из шага 7, а не журнал передач.
    for (const { variant, position, routeSteps } of plans) {
      const chain = await transferRouteChainViaUI(page, E2E_SKU, position.id);
      const expectedChain = routeSteps
        .filter((s) => s.section_code !== "RAW_STOCK" && s.section_code !== "PREP_STOCK")
        .map((s) => s.section_name ?? "");
      expect(chain, `путь материала «${variant.label}»`).toEqual(expectedChain);
      console.log(`[step6] «${variant.label}»: ${chain.join(" → ")}`);
    }

    // ── ШАГ 7. Точный остаток PREP_STOCK по группам операций ─────────────
    // Каждый вариант несёт свой признак пройденных операций, поэтому на
    // складе подготовки лежат четыре разные группы одного артикула. Остаток
    // группы обязан быть равен плановому количеству соответствующей строки.
    const prepStock = await apiGetSectionByCode("PREP_STOCK");
    const balances = await apiGetStockBalances(product.id);
    const groups = balances
      .filter((b) => b.location_id === prepStock.id)
      .map((b) => ({
        operations: [...(b.completed_operations ?? [])].sort(),
        quantity: Number(b.balance_qty),
      }));

    for (const variant of VARIANTS) {
      const expectedOps = [...variant.operations].sort();
      const group = groups.find(
        (g) => JSON.stringify(g.operations) === JSON.stringify(expectedOps),
      );
      expect(
        group,
        `на PREP_STOCK нет группы ${expectedOps.join("+")} («${variant.label}»); ` +
          `есть: ${JSON.stringify(groups)}`,
      ).toBeTruthy();
      expect(
        group!.quantity,
        `остаток «${variant.label}» не равен плановому ${variant.quantity}`,
      ).toBe(variant.quantity);
    }
    // Посторонних групп на складе подготовки быть не должно: иначе сумма
    // ниже сошлась бы, а один из вариантов «уехал» бы не в свою группу.
    expect(groups, "состав групп PREP_STOCK").toHaveLength(VARIANTS.length);
    expect(
      groups.reduce((sum, group) => sum + group.quantity, 0),
      "суммарный остаток PREP_STOCK",
    ).toBe(PLANNED_TOTAL);
    console.log(
      `[step7] PREP_STOCK: ${groups
        .map((g) => `${g.operations.join("+") || "—"}=${g.quantity}`)
        .join(", ")}`,
    );
  });
});
