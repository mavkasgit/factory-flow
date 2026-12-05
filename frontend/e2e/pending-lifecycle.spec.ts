import { test, expect } from "./fixtures";
import {
  apiAddRemainder,
  apiApplyChangeSet,
  apiEnsureCatalogProduct,
  apiGetActiveTemplate,
  apiGetAllPlanPositions,
  apiGetProductBySku,
  apiGetRouteDetail,
  apiGetSectionByCode,
  apiGetStockTransactions,
  apiResetAll,
  apiSimulatePlanImport,
  BACKEND_URL,
  authHeaders,
  type PlanPositionRow,
} from "./api-helpers";
import {
  approvePositionViaUI,
  seedReferenceDataViaUI,
  takeToWorkViaUI,
  waitForPlanningTableViaUI,
} from "./ui-helpers";

/**
 * @ui — pending-жизненный цикл позиций плана (T-18, P0-1 карты покрытия):
 * draft и approved-без-релиза НЕ имеют задач; релиз одной позиции не
 * запускает остальные; повторный релиз дублей задач не создаёт.
 *
 * План из трёх строк (разные артикулы и количества — строки не склеиваются):
 *  - `releasedOne`  — утверждён и запущен в работу первым;
 *  - `approvedOnly` — утверждён, но в работу НЕ отправлен;
 *  - `draftOne`     — остаётся черновиком.
 *
 * Дальше (`approve draft` + релиз обеих оставшихся) у каждой позиции ровно
 * по одному набору задач — числу производственных этапов её маршрута.
 * Повторный `take-to-work` по всем трём уже запущенным возвращает
 * `already_started` и счётчики задач не меняет. Выдача первой задачи одной
 * из позиций (автоподбор источника в диалоге запуска, как у соседей)
 * подтверждается проводкой `transfer_receive` с `task_id`.
 *
 * Отсутствие задач читается через API по `plan_position_id`, а не по SKU:
 *  - `GET /api/production-planning/rows/{id}` — `position_status`,
 *    `has_tasks`, `is_released` (детали именно этой позиции);
 *  - `GET /api/production-planning/overview` — реальные задачи позиции
 *    (`id > 0`). Синтетические `waiting`-задачи с `id = 0`, которые overview
 *    дорисовывает утверждённой позиции без задач ради очереди на участке,
 *    в счёт не входят — иначе «задач нет» было бы непроверяемо. Позиции
 *    черновика в overview нет вовсе (ручка отдаёт только approved/released),
 *    поэтому для черновика главный признак — `has_tasks=false` в деталях
 *    строки плюс статус `draft` в `all-positions`.
 *
 * Сетап — API (`apiSimulatePlanImport` / `after_release`-аналог не нужен:
 * позиции создаёт импорт), утверждения и запуски — из UI, как у
 * `single-line-cycle` / `prep-stock-source-cycle`. Переходы на `/planning`
 * и `/execution` — паттерн соседей (`page.goto` + заголовок): `arriveAtRoute`
 * поддерживает только `/transfers`, `/section-tasks`, `/spg`.
 */

const NORMAL_LENGTH_MM = 2700;
const RAW_LENGTH_MM = 2750;

/** Три строки плана: артикулы и количества разные, чтобы не склеились. */
const ROWS = [
  { sku: "ЮП-2604", name: "Кант универсальный 47мм 2,7 (ЮП-2604)", qty: 120 },
  { sku: "ЮП-2616", name: "Кант универсальный 47мм 2,7 (ЮП-2616)", qty: 180 },
  { sku: "ЮП-009", name: "Уголок 15*15", qty: 240 },
] as const;

/** Задача из `GET /api/production-planning/overview` (`WorkTaskOut`). */
type OverviewTask = { id: number; route_stage_id: number; status: string };
type OverviewPosition = {
  plan_position_id: number;
  status: string;
  work_tasks: OverviewTask[];
};
type Overview = { sections: Array<{ positions: OverviewPosition[] }> };

/** Детали строки плана (`PlanningRowDetailOut`, нужны только поля ниже). */
type RowDetail = {
  plan_position_id: number;
  position_status: string;
  has_tasks: boolean;
  is_released: boolean;
};

/** Реальные задачи позиции из overview: синтетические `id = 0` не считаем. */
function realTasksOf(overview: Overview, positionId: number): OverviewTask[] {
  const byId = new Map<number, OverviewTask>();
  for (const section of overview.sections) {
    for (const position of section.positions) {
      if (position.plan_position_id !== positionId) continue;
      for (const task of position.work_tasks) {
        if (task.id > 0) byId.set(task.id, task);
      }
    }
  }
  return [...byId.values()];
}

async function fetchOverview(): Promise<Overview> {
  const res = await fetch(`${BACKEND_URL}/api/production-planning/overview`, {
    headers: await authHeaders(),
  });
  // Тело читаем один раз текстом: `await res.text()` в сообщении expect
  // вычисляется всегда и вычитал бы тело до последующего json().
  const text = await res.text();
  expect(res.ok, `overview: HTTP ${res.status} ${text}`).toBeTruthy();
  return JSON.parse(text) as Overview;
}

async function fetchRowDetail(positionId: number): Promise<RowDetail> {
  const res = await fetch(`${BACKEND_URL}/api/production-planning/rows/${positionId}`, {
    headers: await authHeaders(),
  });
  const text = await res.text();
  expect(res.ok, `детали строки #${positionId}: HTTP ${res.status} ${text}`).toBeTruthy();
  return JSON.parse(text) as RowDetail;
}

/**
 * Число производственных этапов маршрута — ожидаемое число задач позиции:
 * `release_batch` создаёт `WorkTask` только на этапах, чья секция —
 * производственная (`is_production_section`); транзитные этапы склада
 * получают `SectionPlanLine` без задачи. `section_type` есть в серверном
 * `StepOut`, в локальном типе хелпера поля нет — дочитываем локальным типом.
 */
const expectedTasksCache = new Map<number, number>();
async function expectedTaskCount(position: PlanPositionRow): Promise<number> {
  expect(position.route_id, `у позиции #${position.id} нет route_id`).toBeTruthy();
  const routeId = position.route_id!;
  const cached = expectedTasksCache.get(routeId);
  if (cached !== undefined) return cached;
  const route = await apiGetRouteDetail(routeId);
  type StepFull = (typeof route.steps)[number] & { section_type?: string | null };
  const productionStageIds = new Set(
    (route.steps as StepFull[])
      .filter((s) => s.stage_kind === "production" && s.section_type === "production")
      .map((s) => s.id),
  );
  expectedTasksCache.set(routeId, productionStageIds.size);
  return productionStageIds.size;
}

test.describe("@ui Pending-жизненный цикл: draft/approved без задач, релиз без дублей", () => {
  test.beforeEach(async ({ page, loginAsAdmin }) => {
    await loginAsAdmin();
    // Порядок обязателен: `reset-all` чистит и справочники импорта
    // (TRUNCATE … import_templates), поэтому справочники сеются после сброса.
    await apiResetAll();
    await seedReferenceDataViaUI(page);
  });

  test("только одна позиция в работе → остальные без задач → релиз всех без дублей", async ({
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

    // ── ШАГ 1. Каталог, остатки, план из трёх строк ───────────────────────
    const rawStock = await apiGetSectionByCode("RAW_STOCK");
    const productBySku = new Map<string, { id: number }>();
    for (const row of ROWS) {
      await apiEnsureCatalogProduct({
        sku: row.sku,
        name: row.name,
        lengthsMm: [NORMAL_LENGTH_MM],
        rawLengthMm: RAW_LENGTH_MM,
        perimeterMm: 60,
        mountWidthMm: 15,
      });
      const product = await apiGetProductBySku(row.sku);
      productBySku.set(row.sku, product);
      // Явная группа «без операций» (ADR-0055): остаток со склада сырья.
      await apiAddRemainder(
        product.id,
        rawStock.id,
        row.qty + 300,
        `E2E pending-lifecycle: остаток ${row.sku}`,
        { length_mm: NORMAL_LENGTH_MM },
        [],
      );
    }
    console.log("[step1] каталог и остатки трёх артикулов готовы");

    const template = await apiGetActiveTemplate();
    const importRes = await apiSimulatePlanImport(
      ROWS.map((row) => ({
        sku: row.sku,
        name: row.name,
        raw_stock: row.qty + 300,
        color: "черный",
        qty_per_27: row.qty,
        length_m: 2.7,
        packaging: "смотка спанбондом поштучно в пачке 10 штук",
        output_length_m: 2.7,
        output_qty: row.qty,
        west: row.qty,
        east: 0,
        kind: "П/ф",
      })),
      { templateId: template.id },
    );
    await apiApplyChangeSet(importRes.production_plan_id, importRes.change_set_id);

    await page.goto("/planning");
    await expect(page.getByRole("heading", { name: "План", exact: true })).toBeVisible({
      timeout: 10_000,
    });
    await waitForPlanningTableViaUI(page);
    await expect(page.locator('[id^="plan-position-"]')).toHaveCount(3);
    console.log("[step1] план импортирован (3 строки)");

    const all = await apiGetAllPlanPositions();
    const positions = all.positions.filter(
      (p) => p.production_plan_id === importRes.production_plan_id,
    );
    expect(positions, "импорт не дал ровно по позиции на строку").toHaveLength(3);
    const bySku = new Map(positions.map((p) => [p.source_sku, p]));
    const releasedOne = bySku.get(ROWS[0].sku)!;
    const approvedOnly = bySku.get(ROWS[1].sku)!;
    const draftOne = bySku.get(ROWS[2].sku)!;
    expect([releasedOne, approvedOnly, draftOne].every(Boolean), "нет позиции по какому-то SKU").toBe(
      true,
    );
    expect(
      new Set([releasedOne.id, approvedOnly.id, draftOne.id]).size,
      "позиции строк не разные (склейка?)",
    ).toBe(3);
    for (const position of positions) {
      expect(position.status, `позиция #${position.id} после импорта не draft`).toBe("draft");
    }
    console.log(
      `[step1] позиции: released=${releasedOne.id} (${releasedOne.source_sku}), ` +
        `approvedOnly=${approvedOnly.id} (${approvedOnly.source_sku}), draft=${draftOne.id} (${draftOne.source_sku})`,
    );

    // ── ШАГ 2. Утвердить две, запустить ТОЛЬКО одну ───────────────────────
    await approvePositionViaUI(page, { id: releasedOne.id, sku: releasedOne.source_sku });
    await approvePositionViaUI(page, { id: approvedOnly.id, sku: approvedOnly.source_sku });
    console.log("[step2] утверждены releasedOne и approvedOnly; draftOne не тронут");

    await takeToWorkViaUI(page, { id: releasedOne.id, sku: releasedOne.source_sku });
    console.log(`[step2] позиция #${releasedOne.id} запущена в работу`);

    // ── ШАГ 3. Негативные ассерты: у остальных задач нет ──────────────────
    // Сначала API-снимок по position_id — именно он обязан покраснеть, если
    // релиз одной позиции потащит за собой чужие строки.
    {
      // Статусы читаем деталями строки по каждой позиции: список
      // `all-positions` отдаёт только черновой срез (approved/released он
      // отсекает), и «позиция исчезла из списка» выглядело бы сменой статуса.
      const overview = await fetchOverview();

      const draftDetail = await fetchRowDetail(draftOne.id);
      expect(draftDetail.position_status, "draft-позиция сменила статус при релизе чужой").toBe(
        "draft",
      );
      expect(draftDetail.has_tasks, "draft-позиция получила задачи при релизе чужой").toBe(false);
      expect(draftDetail.is_released, "draft-позиция помечена запущенной").toBe(false);
      expect(
        realTasksOf(overview, draftOne.id),
        "у draft-позиции есть реальные задачи в overview",
      ).toEqual([]);

      const approvedDetail = await fetchRowDetail(approvedOnly.id);
      expect(approvedDetail.position_status, "approved-позиция сменила статус").toBe("approved");
      expect(approvedDetail.has_tasks, "approved-без-релиза позиция получила задачи").toBe(false);
      expect(approvedDetail.is_released, "approved-без-релиза помечена запущенной").toBe(false);
      expect(
        realTasksOf(overview, approvedOnly.id),
        "у approved-без-релиза есть реальные задачи",
      ).toEqual([]);

      const releasedDetail = await fetchRowDetail(releasedOne.id);
      expect(releasedDetail.position_status, "запущенная позиция не released").toBe("released");
      expect(releasedDetail.has_tasks, "запущенная позиция без задач").toBe(true);
      const releasedTasks = realTasksOf(overview, releasedOne.id);
      expect(
        releasedTasks,
        "запущенная позиция: число задач не равно числу производственных этапов маршрута",
      ).toHaveLength(await expectedTaskCount(releasedOne));
      console.log(
        `[step3] НЕГАТИВ ОК: draft #${draftOne.id} и approved #${approvedOnly.id} без задач; ` +
          `released #${releasedOne.id} — ${releasedTasks.length} задач`,
      );
    }

    // UI-сторона шага 3: draft виден на «Плане» с кнопкой «Утвердить»,
    // approved-без-релиза видна в контроле выполнения с кнопкой запуска.
    await page.goto("/planning");
    await expect(page.getByRole("heading", { name: "План", exact: true })).toBeVisible({
      timeout: 10_000,
    });
    await waitForPlanningTableViaUI(page);
    await expect(
      page.locator(`#plan-position-${draftOne.id}`).getByRole("button", { name: "Утвердить" }),
      "draft-позиция на «Плане» потеряла кнопку «Утвердить»",
    ).toBeVisible({ timeout: 10_000 });

    await page.goto("/execution");
    const execSearch = page.getByPlaceholder("Поиск");
    await expect(execSearch).toBeVisible({ timeout: 10_000 });
    await execSearch.fill(approvedOnly.source_sku);
    const approvedRow = page.locator(`tr[data-row-key="${approvedOnly.id}"]`).first();
    await expect(
      approvedRow,
      "approved-без-релиза позиция не видна в контроле выполнения",
    ).toBeVisible({ timeout: 15_000 });
    await expect(
      approvedRow.getByRole("button", { name: "Взять в работу" }),
      "approved-без-релиза позиция не предлагает запуск (уже запущена?)",
    ).toBeVisible({ timeout: 10_000 });
    console.log("[step3] UI: draft — на «Плане» с «Утвердить», approved — в контроле с запуском");

    // ── ШАГ 4. Approve draft + релиз обеих оставшихся ─────────────────────
    await page.goto("/planning");
    await expect(page.getByRole("heading", { name: "План", exact: true })).toBeVisible({
      timeout: 10_000,
    });
    await waitForPlanningTableViaUI(page);
    await approvePositionViaUI(page, { id: draftOne.id, sku: draftOne.source_sku });
    console.log(`[step4] позиция #${draftOne.id} утверждена`);

    await takeToWorkViaUI(page, { id: approvedOnly.id, sku: approvedOnly.source_sku });
    await takeToWorkViaUI(page, { id: draftOne.id, sku: draftOne.source_sku });
    console.log("[step4] обе оставшиеся позиции запущены");

    const allThree = [releasedOne, approvedOnly, draftOne];
    const countsBefore = new Map<number, number>();
    {
      const overview = await fetchOverview();
      for (const position of allThree) {
        const detail = await fetchRowDetail(position.id);
        expect(detail.position_status, `позиция #${position.id} не released`).toBe("released");
        const tasks = realTasksOf(overview, position.id);
        countsBefore.set(position.id, tasks.length);
        expect(
          tasks,
          `позиция #${position.id}: задач не по числу производственных этапов маршрута`,
        ).toHaveLength(await expectedTaskCount(position));
      }
      console.log("[step4] у каждой позиции ровно по набору задач маршрута");
    }

    // Повторный релиз-батч по уже запущенным: дублей быть не должно.
    const repeatRes = await fetch(`${BACKEND_URL}/api/production-planning/rows/take-to-work`, {
      method: "POST",
      headers: await authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ position_ids: allThree.map((p) => p.id) }),
    });
    const repeatText = await repeatRes.text();
    expect(repeatRes.ok, `повторный take-to-work: HTTP ${repeatRes.status} ${repeatText}`).toBeTruthy();
    const repeatBody = JSON.parse(repeatText) as {
      results: Array<{ position_id: number; status: string }>;
    };
    expect(repeatBody.results, "повторный релиз не ответил по всем позициям").toHaveLength(3);
    for (const result of repeatBody.results) {
      expect(
        result.status,
        `повторный релиз позиции #${result.position_id} не already_started`,
      ).toBe("already_started");
    }
    {
      const overview = await fetchOverview();
      for (const position of allThree) {
        expect(
          realTasksOf(overview, position.id),
          `после повторного релиза у позиции #${position.id} появились дубли задач`,
        ).toHaveLength(countsBefore.get(position.id)!);
      }
      console.log("[step4] повторный релиз дублей не создал (already_started у всех)");
    }

    // Выдача первой задачи одной из позиций проходит: диалог запуска выше —
    // автоподбор источника (#282); приём на задание виден проводкой
    // `transfer_receive` с task_id из набора задач этой позиции.
    const issuedProduct = productBySku.get(approvedOnly.source_sku)!;
    const transactions = await apiGetStockTransactions(issuedProduct.id);
    const overviewAfter = await fetchOverview();
    const ownTaskIds = new Set(realTasksOf(overviewAfter, approvedOnly.id).map((t) => t.id));
    const receives = transactions.filter(
      (tx) => tx.reason === "transfer_receive" && tx.task_id !== null && ownTaskIds.has(tx.task_id),
    );
    expect(
      receives,
      "выдача первой задачи approvedOnly не прошла: нет transfer_receive по её задачам",
    ).not.toHaveLength(0);
    expect(
      Number(receives[0].quantity),
      "первая выданная порция не положительна",
    ).toBeGreaterThan(0);
    console.log(
      `[step4] выдача OK: transfer_receive по задачам #${approvedOnly.id}: ${receives.length} проводок`,
    );
  });
});
