import { test, expect, type Page } from "./fixtures";
import path from "path";
import { fileURLToPath } from "url";
import {
  apiEnsureCatalogProduct,
  apiGetAllPlanPositions,
  apiGetRouteDetail,
  apiResetAll,
  type RouteDetailOut,
} from "./api-helpers";
import { seedReferenceDataViaUI } from "./ui-helpers";

/**
 * @ui — тикет #504: приёмочный сценарий «План ламинации» (эпик #497).
 *
 * Импорт файла шаблоном «План ламинации» доказывает сквозной путь оператора:
 *  1. цвет строки даёт участок `LAMINATION` и операцию `LAM_*`;
 *  2. маршрут собирается по профилю — сверло после ламинации, пила по длине
 *     раскроя, упаковка только у ГП;
 *  3. количество остаётся в штуках: шаблон прячет тумблер подвесов и стартует
 *     с `normalize_hanger_quantity=false` (#502);
 *  4. нераспознанный цвет — `invalid` с операторской ошибкой, без позиции
 *     и без подстановки `LAM_013` (#501).
 *
 * Три строки одного артикула `70` отличаются только цветом/длинами: этого
 * достаточно, чтобы увидеть разные маршруты из одного файла. Ожидаемый состав
 * шагов — канон pytest `test_lamination_plan_import.py`; здесь он проверяется
 * на живом UI и ответе API.
 */

const LAMINATION_TEMPLATE_NAME = "План ламинации";
const LAMINATION_SKU = "70";

// ESM: `__dirname` не существует — каталог берём из `import.meta.url`.
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const LAMINATION_PLAN_XLS_PATH = path.resolve(
  __dirname,
  "testdata/План ламинации E2E.xlsx",
);

/** Шаги ГП: ламинация → сверловка → пила → упаковка → склады → отгрузка. */
const GP_SECTIONS = [
  "RAW_STOCK",
  "LAMINATION",
  "DRILLING",
  "SAWING",
  "PACKING",
  "FINISHED_STOCK",
  "SHIPMENT",
  "SHIPPED",
];

/** Шаги П/ф: только ламинация, без сверловки, пилы и упаковки. */
const PF_SECTIONS = [
  "RAW_STOCK",
  "LAMINATION",
  "FINISHED_STOCK",
  "SHIPMENT",
  "SHIPPED",
];

/**
 * Открыть визард плана ВЫБРАННЫМ шаблоном и загрузить файл, не применяя
 * change-set: проверки превью идут до записи.
 *
 * Копия `uploadPlanWithTemplateViaUI` из `prep-stage-plan.spec.ts` без шагов
 * применения: там сценарий проверяет уже созданный план, а здесь — ещё и
 * превью (маршрут, ошибка цвета, подвесы).
 */
async function openPlanImportWithTemplateViaUI(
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
  return wizard;
}

/** Ячейки превью: `<tr>` и колонки адресуются `data-testid` (см. таблицу). */

function routeOperation(route: RouteDetailOut, sectionCode: string): string | null {
  return (
    route.steps.find((step) => step.section_code === sectionCode)?.operation_code ?? null
  );
}

test.describe("@ui План ламинации: цвет → LAMINATION → сверло/пила/упаковка", () => {
  test.beforeEach(async ({ page, loginAsAdmin }) => {
    await loginAsAdmin();
    // Порядок обязателен: `reset-all` чистит и справочники импорта
    // (TRUNCATE … import_templates), поэтому справочники сеются после сброса.
    await apiResetAll();
    await seedReferenceDataViaUI(page);
    // Справочник сырья reset-all не чистит, но создание идемпотентно.
    // Норма 7 штук на подвес (ручной режим) делает проверку «подвесы не
    // округляют» реальной: при включённом тумблере 100 штук превратились бы
    // в 105.
    await apiEnsureCatalogProduct({
      sku: LAMINATION_SKU,
      name: "Порог ламинированный 70",
      lengthsMm: [900, 1350, 1800, 2700],
      quantityPerHanger: 7,
      hangerMode: "manual",
    });
  });

  test("импорт шаблоном: ГП и П/ф получают свои маршруты, неизвестный цвет — ошибка", async ({
    page,
  }) => {
    test.slow();

    await page.goto("/planning");
    await expect(page.getByRole("heading", { name: "План", exact: true })).toBeVisible({
      timeout: 10_000,
    });

    const wizard = await openPlanImportWithTemplateViaUI(
      page,
      LAMINATION_PLAN_XLS_PATH,
      LAMINATION_TEMPLATE_NAME,
    );

    // ── Превью: строки, маршрут и сообщения читаются по testid, а не по
    // CSS-классам или индексам колонок.
    const previewRows = wizard.getByTestId("plan-preview-row");
    const gpRow = previewRows.filter({ hasText: "Сверловка" });
    const pfRow = previewRows.filter({ hasText: "П/ф" });
    const invalidRow = previewRows.filter({ has: page.getByTestId("plan-preview-errors") });

    await expect(previewRows).toHaveCount(3);
    await expect(gpRow).toHaveCount(1);
    await expect(pfRow).toHaveCount(1);
    await expect(invalidRow).toHaveCount(1);
    await expect(invalidRow).toHaveAttribute("data-status", "invalid");

    // Шаблон ламинации прячет тумблер подвесов (#502): подвесы не должны
    // округлять количество, и оператору нечего переключать. Проверка идёт
    // ПОСЛЕ появления строк: отсутствие элемента на ещё не отрисованном
    // превью прошло бы, ничего не проверив.
    await expect(
      wizard.getByRole("checkbox", { name: /Округлять до кратности подвеса/i }),
    ).toHaveCount(0);

    // ГП: цвет «Дуб», сверловка, резка на 0,9 м. Имя собирает профиль
    // (`{output_kind} - {color} - {drill_op} - {saw_op} - {packing_op}`).
    const gpRouteCell = gpRow.getByTestId("plan-preview-route");
    await expect(gpRouteCell).toContainText("ГП");
    await expect(gpRouteCell).toContainText("Дуб");
    await expect(gpRouteCell).toContainText("Сверловка");
    await expect(gpRouteCell).toContainText("Резка на 0,9 м");
    await expect(gpRow.getByTestId("plan-preview-errors")).toHaveCount(0);
    await expect(gpRow.getByTestId("plan-preview-quantity")).toHaveText(/^100\b/);
    await expect(gpRow.getByTestId("plan-preview-quantity")).not.toContainText("105");
    // Предупреждение `hangers_not_counted` обязательно (ADR-0085): подвес —
    // оснастка анодирования, а в маршруте ламинации анодирования нет. Поэтому
    // норма не считается вовсе (в позицию уйдёт null — проверка по API ниже),
    // и оператор видит это предупреждением, а не тихим округлением.
    await expect(gpRow.getByTestId("plan-preview-warnings")).toContainText(
      "Подвесы не считаются",
    );

    // П/ф: цвет «018» → «Дуб натуральный», без сверловки, пилы и упаковки.
    const pfRouteCell = pfRow.getByTestId("plan-preview-route");
    await expect(pfRouteCell).toContainText("П/ф");
    await expect(pfRouteCell).toContainText("Дуб натуральный");
    await expect(pfRouteCell).not.toContainText(/Сверловка|Резка|Упаковка/);
    await expect(pfRow.getByTestId("plan-preview-errors")).toHaveCount(0);

    // Неизвестный цвет: маршрута нет вообще — ни «—»-подстановки LAM_013.
    await expect(invalidRow.getByTestId("plan-preview-route")).toHaveText("—");
    await expect(invalidRow).not.toContainText(/LAM_013|Ламинация: Белый/);
    await expect(invalidRow.getByTestId("plan-preview-errors")).toContainText(
      /Цвет не распознан/,
    );

    console.log(
      `[preview] ГП «${(await gpRouteCell.innerText()).trim()}» | ` +
        `П/ф «${(await pfRouteCell.innerText()).trim()}» | ` +
        `неизвестный цвет «${(await invalidRow.getByTestId("plan-preview-errors").innerText()).trim()}»`,
    );

    // ── Применение change-set: невалидная строка позицию не создаёт.
    const applyBtn = wizard.getByRole("button", { name: /применить изменения/i });
    await expect(applyBtn).toBeEnabled({ timeout: 120_000 });
    await applyBtn.click();

    const confirmDialog = page.getByRole("alertdialog");
    await expect(confirmDialog).toBeVisible({ timeout: 10_000 });
    // «Без ошибок» — путь, на котором невалидная строка пропускается
    // (`skip_invalid`). «С ошибками» загрузила бы её черновиком, и приёмка
    // «невалидная строка не создаёт позицию» проверяла бы другую ветку.
    await confirmDialog
      .getByRole("button", { name: /загрузить без ошибок/i })
      .click();

    await expect(confirmDialog).not.toBeVisible({ timeout: 30_000 });
    await expect(wizard.getByText("Изменения применены")).toBeVisible({ timeout: 120_000 });
    await wizard.getByRole("button", { name: "Закрыть" }).first().click();
    await expect(wizard).not.toBeVisible({ timeout: 10_000 });

    // ── API: ровно две позиции — ГП (строка 5) и П/ф (строка 6).
    const all = await apiGetAllPlanPositions();
    const positions = all.positions.filter((p) => p.source_sku === LAMINATION_SKU);
    expect(positions, "невалидная строка создала позицию или строки потерялись").toHaveLength(2);

    const byRow = new Map(positions.map((p) => [p.source_row_number, p]));
    const gpPosition = byRow.get(5);
    const pfPosition = byRow.get(6);
    expect(gpPosition, "нет позиции ГП из строки 5").toBeTruthy();
    expect(pfPosition, "нет позиции П/ф из строки 6").toBeTruthy();
    expect(byRow.has(7), "строка с неизвестным цветом создала позицию").toBe(false);
    expect(Number(gpPosition!.quantity), "количество ГП округлено на подвесы").toBe(100);
    // Норма подвеса без анодирования не существует (ADR-0085): ручная норма 7
    // из сетапа сюда не доезжает — маршрут ламинации не анодирует, поэтому
    // позиция несёт null, а количество выше осталось ровно 100 шт.
    expect(
      gpPosition!.quantity_per_hanger,
      "норма подвеса посчитана в маршруте без анодирования",
    ).toBeNull();

    expect(gpPosition!.route_id, "у позиции ГП нет маршрута").toBeTruthy();
    expect(pfPosition!.route_id, "у позиции П/ф нет маршрута").toBeTruthy();

    const gpRoute = await apiGetRouteDetail(gpPosition!.route_id!);
    const pfRoute = await apiGetRouteDetail(pfPosition!.route_id!);

    // ГП: порядок этапов профиля и конкретные операции цвета/сверла/пилы.
    expect(gpRoute.steps.map((s) => s.section_code)).toEqual(GP_SECTIONS);
    expect(gpRoute.name).toContain("Дуб");
    expect(routeOperation(gpRoute, "LAMINATION")).toBe("LAM_017");
    expect(routeOperation(gpRoute, "DRILLING")).toBe("DRILL");
    expect(routeOperation(gpRoute, "SAWING")).toBe("SAW_0900");

    // П/ф: ламинация «018», сверловки/пилы/упаковки в маршруте нет.
    expect(pfRoute.steps.map((s) => s.section_code)).toEqual(PF_SECTIONS);
    expect(routeOperation(pfRoute, "LAMINATION")).toBe("LAM_018");
    expect(
      pfRoute.steps.filter((s) =>
        ["DRILLING", "SAWING", "PACKING"].includes(String(s.section_code)),
      ),
    ).toEqual([]);

    // Цвет не «додумывается» до белого: LAM_013 нет ни в одном маршруте.
    for (const route of [gpRoute, pfRoute]) {
      expect(
        route.steps.filter((s) => s.operation_code === "LAM_013"),
        `маршрут «${route.name}» содержит LAM_013`,
      ).toEqual([]);
    }

    const describeSteps = (route: RouteDetailOut) =>
      route.steps
        .map((s) => `${s.section_code}:${s.operation_code ?? "—"}`)
        .join(" → ");
    console.log(
      `[api] позиций ${LAMINATION_SKU}: ${positions.length}; ` +
        `ГП «${gpRoute.name}»: ${describeSteps(gpRoute)}; ` +
        `П/ф «${pfRoute.name}»: ${describeSteps(pfRoute)}`,
    );
  });
});
