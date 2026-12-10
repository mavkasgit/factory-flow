import { expect, type Locator, type Page } from "@playwright/test";
import path from "path";
import { fileURLToPath } from "url";

import { ARRIVAL_BUDGET_MS, gotoRoute } from "./route-arrival.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

/**
 * Хранимые xlsx-фикстуры — по одному основному варианту на вид импорта
 * (всё в `testdata/`):
 *  - «Упаковочный план.xlsx» — главный план (~318 строк, десятки артикулов),
 *    живой импорт через UI-визард (`route-workflow.spec.ts`);
 *  - «Каталог E2E.xlsx» — справочник сырья ЮП-009, живой импорт через
 *    визард (`full-cycle.spec.ts`);
 *  - «Склад импорта остатков E2E.xlsx» — остатки ЮП-009, живой импорт через
 *    диалог (`full-cycle.spec.ts`).
 *
 * Остальные сценарии сетапятся бесфайлово (`POST /api/imports/excel/simulate`
 * и прямые вызовы API) и отдельных xlsx не хранят.
 */
export const PACKAGING_PLAN_XLS_PATH = path.resolve(
  __dirname,
  "testdata/Упаковочный план.xlsx",
);
export const E2E_CATALOG_XLS_PATH = path.resolve(__dirname, "testdata/Каталог E2E.xlsx");
export const E2E_REMAINDERS_XLS_PATH = path.resolve(
  __dirname,
  "testdata/Склад импорта остатков E2E.xlsx",
);
export const E2E_SKU = "ЮП-009";

/** Пила в полном цикле (ЮП-2083, сырьевая длина 2,75 м, раскрой на 4 длины). */
export const SAW4_SKU = "ЮП-2083";

export const E2E_SECTION = {
  RAW_STOCK: "RAW_STOCK",
  SHOT_BLAST: "SHOT_BLAST",
  ANODIZING: "ANODIZING",
  WIP_STOCK: "WIP_STOCK",
  SAWING: "SAWING",
  PACKING: "PACKING",
  FINISHED_STOCK: "FINISHED_STOCK",
  SHIPMENT: "SHIPMENT",
  SHIPPED: "SHIPPED",
} as const;

export const E2E_CATALOG_SKUS = [
  { sku: "ЮП-3270", name: "Профиль ЮП-3270", lengthMm: 6000 },
  { sku: "ЮП-2083", name: "Профиль ЮП-2083", lengthMm: 6000 },
] as const;

/**
 * Тело доски участка из API, а не из перехваченного ответа.
 *
 * `page.waitForResponse(...)` + `response.json()` работает, только пока
 * страница не ушла в навигацию: `page.goto` уничтожает сетевой ресурс, и
 * Chromium отдаёт `Protocol error (Network.getResponseBody): No resource
 * with given identifier found`. Отдельный запрос через `page.request`
 * выполняется уже после навигации и тело отдаёт всегда, при этом
 * используя ту же авторизованную сессию страницы.
 */
export async function fetchBoardViaUI(page: Page, sectionId: number) {
  const response = await page.request.get(`/api/shopfloor/sections/${sectionId}/board`);
  expect(
    response.ok(),
    `Доска участка ${sectionId}: HTTP ${response.status()}`,
  ).toBeTruthy();
  return (await response.json()) as {
    tasks: Array<Record<string, unknown>>;
  };
}
/**
 * Подтвердить запуск после «Взять в работу» — в том окне, которое открылось.
 *
 * Продукт с #282 ведёт основной путь через окно подбора источника
 * (`IssueSourceDialog`, заголовок «Взять в работу <SKU>»): сервер сам считает,
 * с каких складов брать материал, а запуск подтверждает кнопка «Взять в работу»
 * в этом окне. Прежнее окно «Запуск в производство»
 * (`RemainderAllocationDialog`) осталось alternate-путём #314 — в него ведёт
 * кнопка «Выбрать один остаток». Хелпер ждёт **любое из двух** и подтверждает в
 * открывшемся; проверка результата не ослаблена: `takeToWorkViaUI` после этого
 * требует, чтобы строка стала «Запущен».
 *
 * Почему не только «Запуск в производство», как было: на базе с UI #282
 * (`c2107f4f`) это окно не открывается вовсе, и `sawing-four-lengths-cycle`
 * падал детерминированно (не флейк изоляции #289).
 */
export async function confirmProductionLaunchViaUI(page: Page) {
  const issueDialog = page.getByRole("dialog").filter({ hasText: "Взять в работу" });
  const allocationDialog = page.getByRole("dialog").filter({ hasText: "Запуск в производство" });
  await expect(issueDialog.or(allocationDialog)).toBeVisible({ timeout: 10_000 });

  if (await issueDialog.isVisible().catch(() => false)) {
    // Кнопка задизейблена, пока не пришёл предпросмотр подбора: ждём именно
    // «включилась», иначе клик уйдёт в no-op и следующий шаг повиснет.
    const confirmIssue = issueDialog.getByTestId("issue-confirm-launch");
    await expect(confirmIssue).toBeEnabled({ timeout: 20_000 });
    await confirmIssue.click();
    await expect(issueDialog).not.toBeVisible({ timeout: 15_000 });
    return;
  }

  const launchBtn = allocationDialog.getByRole("button", { name: "Запустить в работу" });
  await expect(launchBtn).toBeEnabled({ timeout: 10_000 });
  await launchBtn.click();
  await expect(allocationDialog).not.toBeVisible({ timeout: 15_000 });
}

/** Открыть диалог создания артикула и дождаться его формы. */
async function openCreateProductDialogViaUI(page: Page): Promise<Locator> {
  await expect(page.getByPlaceholder("Поиск")).toBeVisible({ timeout: 10_000 });
  await page.getByRole("button", { name: "Добавить" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible({ timeout: 5_000 });
  // Заголовок диалога проверять нельзя: он менялся вместе с формой (#64) и
  // падал на свежей БД, где SKU ещё нет и создание реально выполняется.
  // Устойчивый признак формы — поле артикула, его и ждём.
  await expect(dialog.locator('input[placeholder="ЮП-1234"]')).toBeVisible({ timeout: 5_000 });
  return dialog;
}

/** Заполнить открытый диалог создания и нажать «Создать». */
async function submitCreateProductDialogViaUI(
  dialog: Locator,
  sku: string,
  name: string,
  lengthMm: number,
) {
  await dialog.locator('input[placeholder="ЮП-1234"]').fill(sku);
  await dialog.locator('input[placeholder="Полное название"]').fill(name);

  const lengthInput = dialog.getByPlaceholder("Введите длину");
  await lengthInput.fill(String(lengthMm));
  await dialog.getByRole("button", { name: "Добавить" }).click();
  // Длина добавляется строкой в таблицу длин, а её ячейки — <input> (видно
  // только значение, не текст), поэтому «6000 мм» в DOM текстом не лежит.
  // Ждём саму строку по aria-label ячейки сырьевой длины.
  await expect(
    dialog.locator(`input[aria-label="Сырьевая длина для ${lengthMm} мм"]`),
  ).toBeVisible({ timeout: 5_000 });

  await dialog.getByRole("button", { name: "Создать" }).click();
  try {
    await expect(dialog).not.toBeVisible({ timeout: 15_000 });
  } catch {
    // SKU может уже существовать (например finished_good из smoke) — не виден в «Сырьё» (фильтр component).
    await dialog.getByRole("button", { name: "Закрыть" }).first().click();
    await expect(dialog).not.toBeVisible({ timeout: 5_000 });
  }
}

/**
 * Создать артикул в справочнике сырья через UI БЕЗ раннего выхода: диалог
 * открывается всегда, даже если SKU уже есть. Режим «ensure» живёт отдельно
 * (`ensureProductViaUI`), а тесты, которым нужен сам путь создания, зовут
 * этот хелпер — он и был мёртвым кодом на накопительной БД.
 */
export async function createProductViaUI(
  page: Page,
  sku: string,
  name: string,
  lengthMm = 6000,
) {
  await page.goto("/references/raw-materials");
  const dialog = await openCreateProductDialogViaUI(page);
  await submitCreateProductDialogViaUI(dialog, sku, name, lengthMm);
}

/**
 * Удалить артикул из справочника сырья через UI: карточка → «Удалить» →
 * подтверждение «Удалить E2E-...?». Ждёт исчезновения строки из списка.
 */
export async function deleteProductViaUI(page: Page, sku: string) {
  await page.goto("/references/raw-materials");
  const search = page.getByPlaceholder("Поиск");
  await expect(search).toBeVisible({ timeout: 10_000 });
  await search.fill(sku);

  const row = page.locator("tr", { hasText: sku }).first();
  await expect(row).toBeVisible({ timeout: 10_000 });
  // Клик по строке открывает карточку, но клик по самому артикулу уводит в
  // сводку (кнопка гасит всплытие) — берём первую ячейку с фото.
  await row.locator("td").first().click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible({ timeout: 5_000 });
  await expect(dialog.locator('input[placeholder="ЮП-1234"]')).toHaveValue(sku, { timeout: 5_000 });
  // `exact` обязателен: в карточке есть ещё и кнопки «Удалить длину».
  await dialog.getByRole("button", { name: "Удалить", exact: true }).click();

  const confirm = page.getByRole("alertdialog").filter({ hasText: `Удалить ${sku}?` });
  await expect(confirm).toBeVisible({ timeout: 5_000 });
  await confirm.getByRole("button", { name: "Удалить", exact: true }).click();
  await expect(confirm).toBeHidden({ timeout: 10_000 });
  await expect(row).toBeHidden({ timeout: 10_000 });
}

/** Создать продукт в справочнике сырья через UI, если его ещё нет. */
export async function ensureProductViaUI(
  page: Page,
  sku: string,
  name: string,
  lengthMm = 6000,
) {
  await page.goto("/references/raw-materials");
  await expect(page.getByPlaceholder("Поиск")).toBeVisible({ timeout: 10_000 });

  const search = page.getByPlaceholder("Поиск");
  await search.fill(sku);
  await page.waitForTimeout(800);

  const existingRow = page.locator("tr", { hasText: sku }).first();
  if ((await existingRow.count()) > 0) {
    return;
  }

  const dialog = await openCreateProductDialogViaUI(page);
  await submitCreateProductDialogViaUI(dialog, sku, name, lengthMm);
}


export async function ensureE2ECatalogViaUI(page: Page) {
  for (const item of E2E_CATALOG_SKUS) {
    await ensureProductViaUI(page, item.sku, item.name, item.lengthMm);
  }
}

/** Seed routes/templates via Dev Settings UI — no direct fetch. */
export async function seedReferenceDataViaUI(page: Page) {
  await page.goto("/settings/dev");
  await expect(page.getByRole("heading", { name: /панель разработчика/i })).toBeVisible({
    timeout: 10_000,
  });

  await page.getByRole("button", { name: "Загрузить справочники" }).click();
  await expect(page.getByRole("dialog")).toBeVisible({ timeout: 5_000 });

  await page.getByRole("dialog").getByRole("button", { name: /^Загрузить$/ }).click();

  const overwriteBtn = page.getByRole("button", { name: "Перезаписать" });
  await expect(overwriteBtn).toBeVisible({ timeout: 5_000 });
  await overwriteBtn.click();

  await expect(page.getByRole("alertdialog")).not.toBeVisible({ timeout: 60_000 });
  await expect(page.getByRole("dialog")).not.toBeVisible({ timeout: 60_000 });
}

/** Импорт справочника сырья через визард на /references/raw-materials (UI-only). */
export async function importCatalogViaUI(page: Page, filePath = E2E_CATALOG_XLS_PATH) {
  await page.goto("/references/raw-materials");
  await expect(page.getByRole("heading", { name: "Справочник сырья" })).toBeVisible({
    timeout: 10_000,
  });

  // Тулбар справочника (#177): единая точка входа — меню «Операции»
  // (импорт справочника Excel, импорт фото ZIP, выгрузка справочника Excel).
  const operationsBtn = page.getByRole("button", { name: "Операции", exact: true });
  await expect(operationsBtn).toBeVisible({ timeout: 10_000 });
  await operationsBtn.click();

  await page.getByRole("menuitem", { name: "Импорт: справочник сырья (Excel)" }).click();

  const wizard = page.getByRole("dialog");
  await expect(wizard).toBeVisible({ timeout: 10_000 });
  await expect(wizard.getByRole("heading", { name: "Импорт из Excel" })).toBeVisible({
    timeout: 5_000,
  });

  const fileInput = wizard.locator('input[type="file"]');
  await fileInput.setInputFiles(filePath);

  const importApplyBtn = wizard.getByRole("button", { name: "Импортировать" });
  await expect(importApplyBtn).toBeEnabled({ timeout: 120_000 });
  await importApplyBtn.click();

  const closeBtn = wizard.getByTestId("import-result-close");
  await expect(closeBtn).toBeVisible({ timeout: 120_000 });
  await closeBtn.click();
  await expect(wizard).not.toBeVisible({ timeout: 10_000 });
}

/** Импорт остатков через диалог на /spg (UI-only). */
export async function importRemaindersViaUI(page: Page, filePath = E2E_REMAINDERS_XLS_PATH) {
  await page.goto("/spg");
  await expect(page.getByRole("button", { name: "Импорт из Excel" })).toBeVisible({
    timeout: 10_000,
  });
  await page.getByRole("button", { name: "Импорт из Excel" }).click();

  const dialog = page.getByRole("dialog").filter({ hasText: "Импорт остатков" });
  await expect(dialog).toBeVisible({ timeout: 10_000 });

  const fileInput = dialog.locator('input[type="file"]');
  await fileInput.setInputFiles(filePath);

  const applyBtn = dialog.getByRole("button", { name: "Применить изменения" });
  await expect(applyBtn).toBeEnabled({ timeout: 120_000 });
  await applyBtn.click();

  await expect(dialog.getByText("Импорт успешно завершен")).toBeVisible({ timeout: 120_000 });
  await dialog.getByRole("button", { name: "Закрыть", exact: true }).first().click();
  await expect(dialog).not.toBeVisible({ timeout: 10_000 });
}

/** Upload Excel plan via the planning import wizard. */
export async function uploadTestFileViaUI(page: Page, filePath: string) {
  const templateBtn = page.getByRole("button", { name: /Упаковочная карта РП/i });
  if ((await templateBtn.count()) > 0) {
    await templateBtn.click();
  } else {
    await page.getByRole("button", { name: "Добавить файл" }).click();
    const uploadWizard = page.getByRole("dialog");
    await expect(uploadWizard).toBeVisible({ timeout: 10_000 });
    const templateCombo = uploadWizard.getByRole("combobox").first();
    await templateCombo.click();
    await page.getByRole("option", { name: /Упаковочная карта РП/i }).click();
  }

  const wizard = page.getByRole("dialog");
  await expect(wizard).toBeVisible({ timeout: 10_000 });

  const fileInput = wizard.locator('input[type="file"]');
  await fileInput.setInputFiles(filePath);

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

/** Дождаться активного плана и строк в таблице — без networkidle (polling ломает ожидание). */
export async function waitForPlanningTableViaUI(page: Page) {
  await expect(page.getByText("Нет активного плана")).not.toBeVisible({ timeout: 30_000 });
  // Карточки «Общий план» на странице плана больше нет (ADR-0054): готовность
  // плана подтверждает заголовок сводной таблицы позиций, а строки — ниже.
  await expect(page.getByRole("heading", { name: "Сводная таблица позиций" })).toBeVisible({
    timeout: 15_000,
  });
  await expect(page.locator('[id^="plan-position-"]').first()).toBeVisible({ timeout: 30_000 });
}

export type ApprovablePosition = { id: number; sku: string };

/** Одиночный SKU из составного («A+B» → «A») для поиска на execution. */
function singleSku(sku: string): string {
  const [first] = sku.split("+");
  return (first ?? "").trim();
}

/** Find a planning row that exposes the «Утвердить» action (UI-only). */
export async function findApprovablePositionViaUI(page: Page): Promise<ApprovablePosition | null> {
  const rows = page.locator('[id^="plan-position-"]').filter({
    has: page.getByRole("button", { name: "Утвердить" }),
  });
  // Таблица плана грузится асинхронно: после reload/refetch даём ей отрисоваться,
  // иначе «нет строк» — это ещё не «нет утверждаемых позиций».
  await rows.first().waitFor({ state: "visible", timeout: 10_000 }).catch(() => {});
  const count = await rows.count();
  if (count === 0) {
    return null;
  }

  const row = rows.first();
  const rowId = await row.getAttribute("id");
  if (!rowId) {
    return null;
  }

  const positionId = Number.parseInt(rowId.replace("plan-position-", ""), 10);
  // Артикул рендерится PositionSkuCell первым `font-mono` элементом строки
  // (без «· остаток»).
  const skuEl = row.locator(".font-mono").first();
  const sku = ((await skuEl.textContent()) ?? "").trim();

  return Number.isFinite(positionId) ? { id: positionId, sku } : null;
}

/**
 * Подтвердить форс-аппрув: заполнить причину и нажать «Утвердить всё равно».
 *
 * Форс-диалог требует непустую причину (ADR-0048) — без неё запрос approve
 * не уходит, и тест падал бы на таймауте ожидания ответа. Причина пишется
 * осмысленно: она попадает в журнал действий и объясняет, почему сценарий
 * идёт против проверки валидации.
 */
export async function confirmForceApproveViaUI(page: Page, reason: string, positionId?: number) {
  // Поле причины адресуем по `id` конкретной позиции (`override-reason-<id>`),
  // а не через `getByLabel(...).last()`: подписи одинаковы у всех строк, и
  // `.last()` молча указывал на поле чужой строки, если порядок рендера
  // отличался от порядка approve. С id выбор однозначен.
  const reasonBox = positionId
    ? page.locator(`#override-reason-${positionId}`)
    : page.getByLabel("Причина перекрытия валидации").last();
  await expect(reasonBox).toBeVisible({ timeout: 3_000 });
  await reasonBox.fill(reason);
  const confirmBtn = page
    .locator("button", { hasText: "Утвердить всё равно" })
    .filter({ visible: true })
    .first();
  await expect(confirmBtn).toBeEnabled({ timeout: 3_000 });
  await confirmBtn.click();
}

export async function approvePositionViaUI(page: Page, position: ApprovablePosition) {
  // Поиск по артикулу НЕ ставим: он сужал список до одной строки, и после
  // approve проверять было нечего. Строка адресуется прямо по
  // `#plan-position-<id>` в общем списке плана.

  const planRow = page.locator(`#plan-position-${position.id}`);
  await expect(planRow).toBeVisible({ timeout: 15_000 });
  const approveBtn = planRow.getByRole("button", { name: "Утвердить" });
  await expect(approveBtn).toBeVisible({ timeout: 5_000 });

  const approveResponse = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      response.url().includes(`/positions/${position.id}/approve`),
    { timeout: 15_000 },
  );
  try {
    await approveBtn.click();
    // Риск-диалог открывается не всегда: `handleApproveClick` сначала
    // спрашивает route-check и либо утверждает сразу, либо показывает диалог
    // обхода валидации. Различаем эти два случая ЯВНО.
    //
    // Раньше здесь стоял общий `try { … } catch { }`, и это был дефект: он
    // проглатывал не только «диалог не открылся», но и любую ошибку
    // подтверждения (поле причины не нашлось, кнопка не активировалась).
    // Тогда тест молча ждал approve-ответ, которого не будет, и падал через
    // 15 с с `TimeoutError: page.waitForResponse` — по симптому, не указывающему
    // на настоящую причину.
    //
    // Теперь отсутствие диалога — это ожидаемый исход, тихо игнорируемый, а
    // сбой подтверждения пробрасывается наружу сразу и с понятным сообщением.
    const forceBtn = page.locator("button", { hasText: "Утвердить всё равно" }).filter({ visible: true });
    const dialogShown = await forceBtn
      .first()
      .waitFor({ state: "visible", timeout: 3_000 })
      .then(() => true)
      .catch(() => false);
    if (dialogShown) {
      await confirmForceApproveViaUI(
        page,
        `e2e: позиция #${position.id} заведена как эталонная, расхождения валидации проверены вручную`,
        position.id,
      );
    }
    const response = await approveResponse;
    expect(response.ok(), `Approve position #${position.id}: HTTP ${response.status()}`).toBeTruthy();
  } finally {
    // response ожидается внутри try; при ошибке Playwright сам завершает ожидатель.
  }

  // Тост «Позиция утверждена» намеренно НЕ проверяется: он не содержит ID
  // позиции и живёт 4 секунды, поэтому по природе ненадёжен как признак
  // конкретной операции. При нескольких утверждениях подряд старые тосты ещё
  // висят — `getByText(...).toBeVisible()` падал в strict mode на двух
  // совпадениях; при быстром approve тост успевает исчезнуть до проверки —
  // падал по таймауту с `Received: 0`. Оба варианта наблюдались.
  // Операцию подтверждают два признака, привязанных к самой позиции: HTTP-ответ
  // approve выше и исчезновение кнопки «Утвердить» у `#plan-position-<id>`.
  // Раньше здесь стоял `page.reload()` с комментарием про «кэш React Query»:
  // он пересоздавал QueryClient и маскировал рассинхрон инвалидации — тест был
  // зелёным вместе с багом, а не вопреки ему. Теперь перечитывание делает
  // реестр (`invalidateAfter`), поэтому ждём исчезновения кнопки на живой
  // странице: если инвалидация снова разъедется, тест упадёт здесь.
  await expect(planRow.getByRole("button", { name: "Утвердить" })).toHaveCount(0, {
    timeout: 15_000,
  });
}
export async function takeToWorkViaUI(page: Page, position: ApprovablePosition) {
  await page.goto("/execution");
  const execSearch = page.getByPlaceholder("Поиск");
  await expect(execSearch).toBeVisible({ timeout: 10_000 });

  if (position.sku) {
    await execSearch.fill(singleSku(position.sku));
  }

  // Строку адресуем по `data-row-key`, а не по видимому `#<id>`: колонка `id`
  // скрыта набором колонок, и текстовый локатор переставал находить строку
  // именно тогда, когда её статус менялся.
  const execRow = page.locator(`tr[data-row-key="${position.id}"]`).first();
  await expect(execRow).toBeVisible({ timeout: 15_000 });

  const launchBtn = execRow.getByRole("button", { name: "Взять в работу" });
  const launchVisible = await launchBtn
    .waitFor({ state: "visible", timeout: 5_000 })
    .then(() => true, () => false);
  if (!launchVisible) {
    const text = ((await execRow.innerText()) ?? "").replace(/\s+/g, " ").trim();
    console.log(
      `[takeToWork] позиция #${position.id}: кнопки «Взять в работу» нет; ` +
        `кнопка рендерится при status=approved && !has_tasks && !is_released && route_id. Строка: ${text}`,
    );
  }
  await expect(launchBtn).toBeVisible({ timeout: 5_000 });
  await launchBtn.click();
  await confirmProductionLaunchViaUI(page);

  // Раньше здесь стоял `page.goto("/execution")` с комментарием про «кэш React
  // Query»: полная перезагрузка пересоздавала QueryClient и затыкала баг, из-за
  // которого после запуска строка не перерисовывалась. Экран уже на /execution,
  // поиск уже заполнен — перечитывание обязано произойти по реестру
  // (`invalidateAfter`, действие `executionChanged`) на живой странице.
  const launchedRow = page.locator(`tr[data-row-key="${position.id}"]`).first();
  await expect(launchedRow.locator("span").filter({ hasText: /^Запущен$/ })).toBeVisible({
    timeout: 15_000,
  });
}

/** Кликнуть кнопку в первой живой строке таблицы и дождаться её исчезновения.
 *
 * Строка исчезает после refetch (auto-accept), поэтому индекс по заранее снятому
 * count ненадёжен — каждый раз берём первую живую строку. Ждём исчезновения
 * именно её: адресуем строку её `data-row-key` из разметки. Ключ текстом или
 * «первой живой» строкой не годится: локатор ре-резолвится на каждом действии,
 * и при refetch клик уходит по соседней строке, а ожидание — за строкой,
 * которую никто не передавал. Возвращает `false`, когда строк больше нет;
 * `prepare` — шаг до клика (например, заполнить количество). `prepare`,
 * вернувший `false`, отменяет клик (строку сейчас передавать нельзя).
 */
async function clickFirstRowAndWaitGone(
  rows: Locator,
  buttonName: string,
  prepare?: (row: Locator) => Promise<boolean | void>,
): Promise<boolean> {
  const row = rows.first();
  if ((await row.count()) === 0) return false;

  const rowKey = await row.getAttribute("data-row-key");
  if (!rowKey) {
    throw new Error(`строка «${buttonName}» без data-row-key: нечем её адресовать`);
  }
  const rowLabel = ((await row.innerText()) ?? "").replace(/\s+/g, " ").trim();
  const target = rows.page().locator(`tr[data-row-key="${rowKey}"]`);

  if (prepare && (await prepare(target)) === false) return false;

  const button = target.getByRole("button", { name: buttonName });
  await expect(button).toBeEnabled({ timeout: 5_000 });
  await button.click();

  // Текст строки как признак не подходит: кнопка сразу меняется на «Отправка…»,
  // и сравнение текстов даёт ложное «строка исчезла» до прихода refetch.
  await expect
    .poll(() => target.count(), {
      timeout: 30_000,
      message: `строка «${rowLabel}» осталась в списке после «${buttonName}»`,
    })
    .toBe(0);
  return true;
}

/**
 * Провести все готовые строки SKU на /transfers: обычные передачи («Передать»)
 * на следующий участок и финальные выпуски («Отправить», #96) на финальной
 * стадии. Возвращает суммарное количество проведённых строк (передачи +
 * выпуски) — вызывающий читает `0` как «на маршруте больше нечего делать».
 */
export async function sendReadyTransfersViaUI(
  page: Page,
  sku: string,
  opts: { positionId?: number } = {},
): Promise<number> {
  await arriveAtRoute(page, "/transfers");

  // Ready-строки — в таблице «Готово к передаче»:
  //  • «Передать» — обычная передача на следующий участок;
  //  • «Отправить» — финальный выпуск финальной стадии (#96).
  // Только строки заданий (`data-row-kind="ready-task"`): заголовок свёрнутой
  // группы тоже несёт артикул и кнопку, но его клик отправляет всю группу
  // разом — тогда и счётчик `sent`, и ожидание исчезновения строки врут.
  // Таблица грузится асинхронно (VirtualizedTableBody): ждём либо строки, либо пустое
  // состояние «Нет заданий…» (валидный результат между операциями маршрута).
  // Позиция в первой колонке (`#<id>`) — единственный признак, различающий
  // строки двух позиций одного артикула (#560). Без `positionId` поведение
  // прежнее: все строки SKU.
  const taskRows =
    opts.positionId !== undefined
      ? page
          .locator('tr[data-row-kind="ready-task"]')
          .filter({ has: page.getByText(`#${opts.positionId}`, { exact: true }) })
      : page.locator('tr[data-row-kind="ready-task"]');
  const sendRows = taskRows
    .filter({ hasText: sku })
    .filter({ has: page.getByRole("button", { name: "Передать" }) });
  const releaseRows = taskRows
    .filter({ hasText: sku })
    .filter({ has: page.getByRole("button", { name: "Отправить" }) });
  const emptyState = page.getByText(/Нет заданий, готовых к передаче/);
  let present = false;
  for (let attempt = 0; attempt < 40; attempt++) {
    await expandBoardGroupsViaUI(page);
    if ((await sendRows.count()) > 0 || (await releaseRows.count()) > 0) {
      present = true;
      break;
    }
    if (await emptyState.isVisible().catch(() => false)) break;
    await page.waitForTimeout(500);
  }
  if (!present) {
    console.log(`[sendReadyTransfers] SKU=${sku} sent=0 (нет готовых передач)`);
    return 0;
  }

  // После отправки строка исчезает (auto-accept + refetch), поэтому индекс по
  // заранее снятому count ненадёжен — каждый раз берём первую живую строку.
  let sent = 0;
  while (
    await clickFirstRowAndWaitGone(sendRows, "Передать", async (row) => {
      const qtyInput = row.locator('input[type="number"]').first();
      await expect(qtyInput).toBeVisible({ timeout: 5_000 });
      // Инпут предзаполнен значением «К передаче» — не перетираем его.
      // «0» — материал к передаче ещё не поступил: строка в ready-списке по
      // плану, отправлять нечего (POST вернёт «exceeds transferable amount»).
      // Пустой инпут — значение UI не выставил: подставляем из ячейки.
      const currentQty = (await qtyInput.inputValue()).trim();
      if (Number(currentQty) === 0) {
        console.log(`[sendReadyTransfers] SKU=${sku} строка без к передаче — пропуск`);
        return false;
      }
      if (!currentQty) {
        const cell = row.locator("td", { hasText: "шт." }).first();
        const match = (await cell.textContent())?.match(/(\d+)\s*шт/);
        if (match) await qtyInput.fill(match[1]);
      }
    })
  ) {
    sent++;
    await expandBoardGroupsViaUI(page);
  }

  // Финальный выпуск (#96): финальная стадия отдаёт готовое в «Отправлено»
  // кнопкой «Отправить» (а не «Передать»). Без него материал застревает на
  // последней стадии. Возможно несколько финальных строк одного SKU.
  while (await clickFirstRowAndWaitGone(releaseRows, "Отправить")) {
    sent++;
    await expandBoardGroupsViaUI(page);
  }

  console.log(`[sendReadyTransfers] SKU=${sku} sent=${sent}`);
  return sent;
}

/**
 * Полная цепочка адресатов («Куда») передач позиции из «Журнала передач» —
 * маршрут материала, прочитанный из UI, а не из хардкода.
 *
 * Журнал отсортирован по времени создания (свежие сверху), поэтому цепочку
 * возвращаем в порядке отправки. Читаем **все** передачи позиции, а не только
 * последнюю: между производственными участками маршрут проходит и складские
 * секции (Склад подготовки, Склад готовой продукции, К отгрузке), и их тоже
 * видно в журнале. Счётчик отправленных строк (`sendReadyTransfersViaUI`) для
 * этого не годится — он считает клики, а не передачи.
 *
 * Журнал показывает человекочитаемые имена участков (`to_section_name`), в
 * отличие от ready-таблицы, где виден только код. Таблица журнала отличается от
 * «Готово к передаче» колонкой получателя — по ней её и находим.
 */
export async function transferRouteChainViaUI(
  page: Page,
  sku: string,
  positionId: number,
  maxSteps = 100,
): Promise<string[]> {
  await arriveAtRoute(page, "/transfers");

  // «Журнал передач» — боковая панель: без неё таблицы истории нет в DOM.
  const journalOpener = page.locator('button[title="Открыть журнал передач"]');
  if ((await journalOpener.count()) > 0) {
    await journalOpener.click();
  }

  const historyTable = page
    .locator("table")
    .filter({ has: page.getByText("Получатель (Куда)", { exact: true }) });

  const search = page.getByPlaceholder("Поиск по ID, артикулу, участкам, № передачи…");
  await expect(search).toBeVisible({ timeout: 10_000 });
  await search.fill(sku);
  await search.press("Enter");

  const rows = historyTable.locator("tr", { hasText: sku });
  await expect(rows.first()).toBeVisible({ timeout: 20_000 });

  const destinations: string[] = [];
  const count = await rows.count();
  for (let i = 0; i < count && destinations.length < maxSteps; i++) {
    const cells = rows.nth(i).locator("td");
    const rowPositionId = ((await cells.first().textContent()) ?? "").trim().replace(/^#/, "");
    if (rowPositionId !== String(positionId)) continue;
    // Колонки: ID, Отправитель (Откуда), Получатель (Куда), Артикул, …
    // Ячейка участка — имя участка, под ним имя операции: берём первую строку.
    const cell = ((await cells.nth(2).innerText()) ?? "").trim();
    const to = cell.split("\n")[0]?.trim() ?? "";
    if (to) destinations.push(to);
  }
  // DOM отдаёт свежие сверху — разворачиваем в порядок отправки.
  return destinations.reverse();
}

/** Экранирование имени участка для имени-регекспа кнопки-плитки. */
function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Раскрыть свёрнутые группы задач на доске участка.
 *
 * Доска прячет задачи одного артикула/размера/операции в строку-группу
 * (`title="Раскрыть"`): пока группа свёрнута, строк задач с кнопкой
 * «Завершить» в DOM нет, и обход участков их не видит.
 */
export async function expandBoardGroupsViaUI(page: Page, limit = 10): Promise<void> {
  for (let attempt = 0; attempt < limit; attempt++) {
    const expander = page.locator('button[title="Раскрыть"]').first();
    if (!(await expander.isVisible().catch(() => false))) return;
    await expander.click();
  }
}

/** Завершить задачу на участке (доска /section-tasks/:id): «Завершить» → факт = плановое → сохранить. */
export async function completeSectionTaskViaUI(page: Page, sectionId: number, sku: string) {
  await page.goto(`/section-tasks/${sectionId}`);
  await expandBoardGroupsViaUI(page);
  const taskRow = page.locator("tr", { hasText: sku }).first();
  await expect(taskRow).toBeVisible({ timeout: 15_000 });

  const completeBtn = taskRow.getByRole("button", { name: "Завершить" }).first();
  await expect(completeBtn).toBeVisible({ timeout: 5_000 });
  await completeBtn.click();

  const drawer = page.getByRole("dialog");
  await expect(drawer).toBeVisible({ timeout: 5_000 });

  const plannedBtn = drawer.getByRole("button", { name: /Плановое \(\d+\)/ });
  if ((await plannedBtn.count()) > 0) {
    await plannedBtn.click();
  } else {
    // Поле факта в TaskActionDrawer — `type="text" inputMode="numeric"`
    // (не `type="number"`): селектор по type здесь больше ничего не находит.
    const goodInput = drawer.locator('input[inputmode="numeric"]').first();
    await goodInput.fill(String(await taskRow.locator("td").nth(1).textContent() ?? "0"));
  }

  await drawer.getByRole("button", { name: "Сохранить" }).click();
  await expect(drawer).not.toBeVisible({ timeout: 15_000 });
}

/**
 * Массовый ввод факта на доске участка (#283): «Выделить все» → в поле
 * «Годные» каждой доводимой строки — её доступное количество → одно
 * подтверждение в футере.
 *
 * Этим закрывается тот же путь, что проходит оператор: панели массовых
 * операций и кнопки «Завершить группу» больше нет, а одиночный диалог с
 * перезагрузкой страницы на каждую задачу не влезал в бюджет полного маршрута.
 *
 * Количество берётся из ответа доски и считается тем же правилом, что потолок
 * строки в UI (`taskFactCeiling`): у обычной задачи — выданное минус годные и
 * брак, у раскроя — остаток входа. Записывается ровно потолок, поэтому дефицита
 * нет и стратегия дефицита не требуется.
 *
 * Возвращает число задач, по которым отправлен факт (0 — доводимых нет).
 */
export async function completeBoardTasksViaBulkUI(page: Page, sku: string): Promise<number> {
  const sectionId = Number(page.url().match(/\/section-tasks\/(\d+)/)?.[1] ?? 0);
  if (!sectionId) return 0;

  const board = await fetchBoardViaUI(page, sectionId);
  const toInt = (value: unknown): number => {
    const parsed = Math.round(Number(value ?? 0));
    return Number.isFinite(parsed) ? parsed : 0;
  };

  const targets: Array<{ id: number; quantity: number }> = [];
  for (const raw of board.tasks ?? []) {
    const task = raw as {
      id?: number;
      product_sku?: string;
      status?: string;
      transforms_dimensions?: boolean;
      planned_quantity?: string | number | null;
      input_quantity?: string | number | null;
      input_consumed_quantity?: string | number | null;
      cache?: Record<string, string | number | null>;
    };
    if (!task.id || task.product_sku !== sku) continue;
    const cache = task.cache ?? {};
    const rejected = toInt(cache.rejected_quantity);
    const inputQuantity = toInt(task.input_quantity);
    const inputConsumed = toInt(task.input_consumed_quantity);
    if (task.transforms_dimensions) {
      // Раскрой: факт считается в заготовках входа (ADR-0002, ADR-0064),
      // поэтому количество — остаток входа, и довыдачи у него нет. Прежний
      // путь закрывал такие задачи групповым диалогом; массовый ввод обязан
      // уметь то же, иначе пила остаётся незакрытой и маршрут встаёт.
      const quantity = Math.max(0, inputQuantity - inputConsumed - rejected);
      if (quantity > 0) targets.push({ id: task.id, quantity });
      continue;
    }
    const inWork = Math.max(
      0,
      toInt(cache.issued_quantity) - toInt(cache.completed_quantity) - rejected,
    );
    const available = Math.max(0, toInt(cache.available_quantity));
    // Количество = «сколько нужно, чтобы закрыть задачу»: план, но не меньше
    // того, что уже в работе, и не больше потолка строки (в работе плюс то, что
    // участок может довыдать). Довыдача здесь обязательна: задача без выданного
    // материала, но с остатком на складе завершается автовыдачей — этого
    // прежний путь достигал кнопкой «Плановое», а заполнение одной лишь работы
    // (issued − годные − брак) оставляло такие задачи незакрытыми и маршрут
    // вставал.
    const quantity = Math.max(
      0,
      Math.min(Math.max(toInt(task.planned_quantity), inWork), inWork + available),
    );
    if (quantity > 0) targets.push({ id: task.id, quantity });
  }
  if (targets.length === 0) return 0;

  // «Выделить все» включает массовый режим и выделяет доводимые строки —
  // отдельного тумблера нажимать не надо.
  const selectAll = page.getByRole("button", { name: /^Выделить все/ });
  if (!(await selectAll.isVisible().catch(() => false))) return 0;
  if (!(await selectAll.isEnabled().catch(() => false))) return 0;
  await selectAll.click();

  let filled = 0;
  const missed: number[] = [];
  for (const target of targets) {
    // Строку адресуем по id задачи: строки одного артикула по тексту
    // неразличимы, а виртуализация отдаёт только окно строк.
    const row = page.locator(`tr[data-task-id="${target.id}"]`);
    if (!(await row.isVisible().catch(() => false))) {
      missed.push(target.id);
      continue;
    }
    const good = row.locator('input[inputmode="numeric"]').first();
    if (!(await good.isVisible().catch(() => false))) {
      missed.push(target.id);
      continue;
    }
    await good.fill(String(target.quantity));
    filled++;
  }
  console.log(
    `[bulk] ${sku} @${sectionId}: заполнено ${filled}/${targets.length}${missed.length > 0 ? `, вне окна строк: ${missed.join(",")}` : ""}`,
  );
  if (filled === 0) {
    // Ничего не заполнили — снимаем выделение, чтобы не оставить страницу в
    // массовом режиме (Escape без черновика именно это и делает).
    await page.keyboard.press("Escape");
    return 0;
  }

  const confirm = page.getByRole("button", { name: /^Записать \(/ });
  await expect(confirm).toBeEnabled({ timeout: 10_000 });
  await confirm.click();
  await expect(page.getByText("Факт записан").first()).toBeVisible({ timeout: 30_000 });

  // Частичный отказ открывает окно результатов: закрываем его, иначе модалка
  // уедет в следующий шаг маршрута.
  const resultsDialog = page.getByRole("dialog");
  if (await resultsDialog.isVisible().catch(() => false)) {
    await page.keyboard.press("Escape");
    await expect(resultsDialog).not.toBeVisible({ timeout: 10_000 }).catch(() => {});
  }
  return filled;
}

/** Заголовок, по которому видно, что маршрут смонтировался. */
type RouteUrl =
  | "/transfers"
  | "/section-tasks"
  | "/spg"
  | "/planning"
  | "/execution"
  | "/references/routes";

const ROUTE_HEADINGS: Record<RouteUrl, string> = {
  "/transfers": "Передачи между ГХП",
  "/section-tasks": "Участки",
  "/spg": "Группы хранения и производства",
  // Общий заголовок вкладок справочников; конструктор маршрутов живёт под ним
  // на `/references/routes`.
  "/references/routes": "Справочники",
  // Фактические `<h1 className="page-title">` страниц: `PlanPage.tsx` («План»)
  // и `ExecutionTable.tsx` («Контроль выполнения», рендерит `ExecutionPage`).
  "/planning": "План",
  "/execution": "Контроль выполнения",
};

/**
 * Переход на маршрут: ждёт монтирование заголовка и повторяет переход, если
 * документ не сменился (#289).
 *
 * Что было: `page.goto(url, { waitUntil: "domcontentloaded" })` с повтором только
 * на временный обрыв dev-сервера. В серии прогонов это дало падение, где после
 * `goto("/section-tasks")` заголовок не появился за 10 с, а на скриншоте остался
 * прежний маршрут с открытым модальным окном, то есть состояние **прежнего**
 * документа: в нём нового маршрута не будет никогда, и ожидание 10 с ничего не
 * доказывало.
 *
 * Что стало: `gotoRoute` (`route-arrival.mjs`) сверяет идентичность документа до
 * и после перехода, повторяет переход, если документ тот же, и даёт повторному
 * заходу свой бюджет. Ассерт внизу остаётся прежним и с прежним бюджетом — он и
 * выносит вердикт, поэтому падение по-прежнему читается как «заголовок не
 * виден», а не как «хелпер не доехал».
 */
export async function arriveAtRoute(page: Page, url: RouteUrl): Promise<void> {
  const heading = page.getByRole("heading", { name: ROUTE_HEADINGS[url] });
  await gotoRoute(page, url, {
    waitForRoute: (budgetMs) =>
      expect(heading)
        .toBeVisible({ timeout: budgetMs })
        .then(
          () => true,
          () => false,
        ),
    log: (line) => console.log(line),
  });
  await expect(heading).toBeVisible({ timeout: ARRIVAL_BUDGET_MS });
}

/** Завершить завершаемые задачи SKU на производственных участках.
 *
 * `sections` — необязательный список имён участков (маршрут конкретного теста):
 * обход только по ним экономит круги по заведомо пустым доскам.
 * Возвращает кол-во завершённых задач.
 */
export async function completeAllSectionTasksViaUI(
  page: Page,
  sku: string,
  sections?: string[],
): Promise<number> {
  await arriveAtRoute(page, "/section-tasks");

  // Плитки производственных участков (SectionSwitcherTiles) — кнопки с бейджами
  // «ОЖ: N» / «ВР: N». Порядок обхода — с ненулевым бейджем вперёд, но САМ
  // БЕЙДЖ НЕ ФИЛЬТР: счётчики приходят отдельным summary-запросом и отстают от
  // доски (наблюдали 0/0 при живых задачах «В работе»), из-за чего участок
  // молча пропускался и проход завершался ни с чем.
  const tiles = page.getByRole("button").filter({ hasText: /ОЖ:|ВР:/ });
  await expect(tiles.first()).toBeVisible({ timeout: 20_000 });

  // Снимок плиток: поштучный `nth(i).textContent()` висит, когда список
  // перерисовывается.
  const tileTexts = (await tiles.allInnerTexts()).map((text) => text.replace(/\s+/g, " ").trim());
  const sectionNames: string[] = [];
  for (const text of tileTexts) {
    const name = text.split(/\s+ОЖ:/)[0].trim();
    if (name && !sectionNames.includes(name)) sectionNames.push(name);
  }
  const isBusy = (name: string) => {
    const text = tileTexts[sectionNames.indexOf(name)] ?? "";
    return /(?:ОЖ|ВР):\s*[1-9]/.test(text);
  };
  const walkOrder = [
    ...sectionNames.filter(isBusy),
    ...sectionNames.filter((name) => !isBusy(name)),
  ].filter((name) => !sections || sections.includes(name));

  let completed = 0;
  for (const sectionName of walkOrder) {
    // Кириллица: `\b` не работает (граница слова — только вокруг [A-Za-z0-9_]),
    // поэтому имя участка закрываем lookahead'ом «дальше не буква/цифра».
    const tile = page
      .getByRole("button", { name: new RegExp(`^${escapeRegExp(sectionName)}(?!\\S)`) })
      .first();
    if (!(await tile.isVisible().catch(() => false))) continue;

    await tile.click();
    await expect(page).toHaveURL(/\/section-tasks\/\d+/, { timeout: 15_000 }).catch(() => {});

    // Внутри участка — массовый ввод факта (#283): одно подтверждение на заход
    // вместо диалога на задачу с перезагрузкой страницы. Панели массовых
    // операций и кнопки «Завершить группу» больше нет, поэтому прежний путь
    // «строка → диалог → перезагрузка» на полный маршрут не влезал в бюджет
    // теста.
    const rowWaitMs = isBusy(sectionName) ? 6_000 : 2_500;
    for (let guard = 0; guard < 5; guard++) {
      const boardReady = await page
        .locator("tr[data-task-id]")
        .first()
        .waitFor({ state: "visible", timeout: rowWaitMs })
        .then(() => true, () => false);
      if (!boardReady) break;
      const written = await completeBoardTasksViaBulkUI(page, sku);
      if (written === 0) break;
      completed += written;
      // Доска перечитывается после записи (`invalidateAfter`), поэтому
      // перезагрузка страницы между заходами не нужна — ждём только кадр на
      // обновление списка.
      await page.waitForTimeout(500);
    }

    await arriveAtRoute(page, "/section-tasks");
    await expect(tiles.first()).toBeVisible({ timeout: 20_000 });
  }

  console.log(`[completeAllSectionTasks] SKU=${sku} completed=${completed}`);
  return completed;
}

/** Ожидаемое количество к отгрузке по одной позиции плана. */
export type ShippedPositionExpectation = { positionId: number; quantity: number };

/** Тикеты #88/#176: финальный контроль — материал доехал до «Отправлено» (SHIPPED).
 *
 * Терминальная секция (#136) вне оперативных остатков: ledger хранит полный
 * след, но баланс там не материализуется, поэтому остаток на «Отправлено»
 * проверить нечем. Доезд подтверждаем журналом передач: строкой, где
 * получатель — «Отправлено» (обычная передача «К отгрузке» → «Отправлено»).
 *
 * Строку привязываем к позициям **этого** прогона (`expected`), иначе шаг
 * зеленел бы на данных прошлых прогонов в общей БД стенда. Количество
 * проверяем по каждой позиции отдельно: сумма «хоть что-то уехало» (#557)
 * пропускала маршрут, где доехала одна позиция из нескольких. Ожидание
 * задаёт спека из своего плана, а не ответ API.
 */
export async function expectShippedViaUI(
  page: Page,
  sku: string,
  expected: ShippedPositionExpectation[],
) {
  await arriveAtRoute(page, "/transfers");

  // «Журнал передач» — боковая панель: открываем её, иначе таблицы в DOM нет.
  const journalOpener = page.locator('button[title="Открыть журнал передач"]');
  if ((await journalOpener.count()) > 0) {
    await journalOpener.click();
  }

  // «Журнал передач» — вторая таблица страницы («Готово к передаче» — первая):
  // различаем по колонке получателя. По умолчанию выбрано «Все ГХП», поэтому
  // журнал не режется по группе хранения.
  const historyTable = page
    .locator("table")
    .filter({ has: page.getByText("Получатель (Куда)", { exact: true }) });

  const search = page.getByPlaceholder("Поиск по ID, артикулу, участкам, № передачи…");
  await expect(search).toBeVisible({ timeout: 10_000 });
  await search.fill(sku);
  await search.press("Enter");

  // Строка журнала: получатель — «Отправлено» (именно он, не статус «Отправлена»).
  const shippedRows = historyTable
    .locator("tr", { hasText: sku })
    .filter({ has: page.getByText("Отправлено", { exact: true }) });
  await expect(shippedRows.first()).toBeVisible({ timeout: 20_000 });

  // Журнал отсортирован по времени создания (свежие сверху), поэтому строки
  // текущего прогона попадают в отрисованное окно виртуализированной таблицы.
  const expectedById = new Map(expected.map((item) => [item.positionId, item.quantity]));
  const shippedById = new Map<number, number>();
  const rows = await shippedRows.count();
  for (let i = 0; i < rows; i++) {
    const cells = shippedRows.nth(i).locator("td");
    const posId = Number.parseInt(
      ((await cells.first().textContent()) ?? "").trim().replace(/^#/, ""),
      10,
    );
    if (!expectedById.has(posId)) continue;
    // Кол-во — колонка «Кол-во» (6-я ячейка: ID, Откуда, Куда, Артикул, Размер, Кол-во).
    const qty = Number.parseFloat(((await cells.nth(5).textContent()) ?? "").replace(/\s/g, ""));
    expect(Number.isFinite(qty), `позиция #${posId}: кол-во в журнале не читается`).toBe(true);
    // Одна позиция может уехать несколькими строками (выходы раскроя) —
    // складываем, а не сравниваем каждую строку с ожиданием.
    shippedById.set(posId, (shippedById.get(posId) ?? 0) + qty);
  }

  for (const { positionId, quantity } of expected) {
    const shipped = shippedById.get(positionId) ?? 0;
    expect(
      shipped,
      `позиция #${positionId}: на «Отправлено» ${shipped} шт, ожидалось ${quantity}`,
    ).toBe(quantity);
  }
  const total = [...shippedById.values()].reduce((sum, qty) => sum + qty, 0);
  console.log(
    `[expectShipped] SKU=${sku} на «Отправлено»: ${total} шт ` +
      `(${expected.map((item) => `#${item.positionId}=${shippedById.get(item.positionId) ?? 0}`).join(", ")})`,
  );
}