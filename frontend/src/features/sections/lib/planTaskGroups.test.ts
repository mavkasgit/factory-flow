import { describe, expect, it } from "vitest";
import type { SectionBoardTask } from "@/shared/api/shopfloor";
import { buildPlanPairIndex, buildPlanTaskGroups } from "./planTaskGroups";
import type { ProductPairCatalogEntry } from "@/shared/api/products";
import {
  packagingBreakdown,
  packagingBreakdownLabel,
  taskOperations,
  taskPackaging,
} from "./taskView";

function makeTask(overrides: Partial<SectionBoardTask> = {}): SectionBoardTask {
  return {
    id: 1,
    product_id: 1,
    product_sku: "ЮП-2083",
    section_plan_line_id: 1,
    plan_position_id: 1,
    route_step_id: 1,
    sequence: 1,
    operation_code: "ANOD_01",
    operation_name: "Анодирование",
    is_significant: true,
    planned_quantity: "100",
    status: "ready",
    cache: {
      available_quantity: "0",
      issued_quantity: "0",
      completed_quantity: "0",
      transferred_quantity: "0",
      received_quantity: "0",
      rejected_quantity: "0",
      remaining_quantity: "100",
    },
    previous_stage: null,
    next_task_id: null,
    next_task_status: null,
    next_operation_name: null,
    source_ref: null,
    source_payload: {},
    source_fingerprint: null,
    input_sku: "ЮП-2083",
    output_sku: "ЮП-2083",
    display_sku: "ЮП-2083",
    route_history: [],
    route_history_after: [],
    route_history_full: [],
    route_history_after_full: [],
    operation_codes: ["ANOD_01", "PACK_STRETCH"],
    operation_names: ["Анодирование", "Упаковка"],
    dimensions: { length_mm: 2750 },
    transforms_dimensions: false,
    input_dimensions: null,
    ...overrides,
  };
}

describe("buildPlanTaskGroups", () => {
  it("группирует по артикулу и размеру, игнорируя цвет анодирования", () => {
    const tasks = [
      makeTask({ id: 1, product_sku: "ЮП-2083", source_payload: { color: "серебро" } }),
      makeTask({ id: 2, product_sku: "ЮП-2083", source_payload: { color: "черный" } }),
      makeTask({
        id: 3,
        product_sku: "ЮП-2083",
        source_payload: { color: "серебро" },
        dimensions: { length_mm: 3000 },
      }),
    ];

    const groups = buildPlanTaskGroups(tasks, "article");

    expect(groups).toHaveLength(2);
    const groupsByLabel = Object.fromEntries(groups.map((group) => [group.label, group]));
    expect(groupsByLabel["ЮП-2083 · 2,75 м"].rows.map((row) => row.tasks.map((task) => task.id))).toEqual([[1], [2]]);
    expect(groupsByLabel["ЮП-2083 · 3 м"].rows.map((row) => row.tasks.map((task) => task.id))).toEqual([[3]]);
  });

  it("объединяет разные артикулы одинакового цвета и размера", () => {
    const tasks = [
      makeTask({ id: 1, product_sku: "ЮП-2083", source_payload: { color: "серебро" } }),
      makeTask({ id: 2, product_sku: "ЮП-2091", source_payload: { color: "серебро" } }),
      makeTask({ id: 3, product_sku: "ЮП-2122", source_payload: { color: "черный" } }),
    ];

    const groups = buildPlanTaskGroups(tasks, "anodizingColor");

    expect(groups).toHaveLength(2);
    const groupsByLabel = Object.fromEntries(groups.map((group) => [group.label, group]));
    expect(Object.keys(groupsByLabel).sort()).toEqual([
      "серебро · 2,75 м",
      "черный · 2,75 м",
    ]);
    expect(groupsByLabel["серебро · 2,75 м"].rows.map((row) => row.productSku)).toEqual([
      "ЮП-2083",
      "ЮП-2091",
    ]);
    expect(groupsByLabel["черный · 2,75 м"].rows.map((row) => row.productSku)).toEqual([
      "ЮП-2122",
    ]);
  });

  it("сливает задания с одинаковыми операциями и разбивает упаковку по количеству", () => {
    const tasks = [
      makeTask({
        id: 1,
        planned_quantity: "300",
        operation_codes: ["ANOD_01", "PACK_SPUNBOND"],
        operation_names: ["Серебро", "Спанбонд"],
        source_payload: { packaging: "смотка спанбондом поштучно в пачке 10 штук" },
      }),
      makeTask({
        id: 2,
        planned_quantity: "200",
        operation_codes: ["ANOD_01", "PACK_STRETCH"],
        operation_names: ["Серебро", "Стрейч"],
        source_payload: { packaging: "поф, красная этикетка РП 23*150" },
      }),
    ];

    const groups = buildPlanTaskGroups(tasks, "article");

    expect(groups).toHaveLength(1);
    expect(groups[0].rows).toHaveLength(1);
    const row = groups[0].rows[0];
    expect(row.tasks.map((task) => task.id)).toEqual([1, 2]);
    expect(row.planQty).toBe(500);
    expect(row.balanceQty).toBe(500);
    expect(row.packaging).toEqual([
      { label: "Спанбонд", qty: 300 },
      { label: "Стрейч", qty: 200 },
    ]);
    expect(groups[0].totalQtyPlan).toBe(500);
  });

  it("не сливает задания с разными операциями участка", () => {
    const tasks = [
      makeTask({ id: 1, operation_code: "ANOD_01", operation_name: "Серебро" }),
      makeTask({ id: 2, operation_code: "ANOD_05", operation_name: "Чёрный" }),
    ];

    const groups = buildPlanTaskGroups(tasks, "article");

    expect(groups[0].rows.map((row) => row.operationName)).toEqual(["Серебро", "Чёрный"]);
  });

  it("оставляет упаковку пустой, если на участке нет упаковочной операции", () => {
    const groups = buildPlanTaskGroups(
      [makeTask({ operation_codes: ["ANOD_01"], operation_names: ["Серебро"] })],
      "article",
    );

    expect(groups[0].rows[0].packaging).toEqual([]);
  });

  it("не объединяет одинаковый цвет с разными размерами", () => {
    const tasks = [
      makeTask({ id: 1, source_payload: { color: "серебро" }, dimensions: { length_mm: 2750 } }),
      makeTask({ id: 2, source_payload: { color: "серебро" }, dimensions: { length_mm: 3000 } }),
    ];

    const groups = buildPlanTaskGroups(tasks, "anodizingColor");
    expect(groups).toHaveLength(2);

    const groupsByLabel = Object.fromEntries(groups.map((group) => [group.label, group]));

    expect(Object.entries(groupsByLabel).map(([label, group]) => ({
      label,
      taskIds: group.rows.map((row) => row.tasks.map((task) => task.id)),
    }))).toEqual(expect.arrayContaining([
      { label: "серебро · 3 м", taskIds: [[2]] },
      { label: "серебро · 2,75 м", taskIds: [[1]] },
    ]));
  });
});

describe("печать плана: порядок по «Осталось»", () => {
  it("группы идут по остатку убыв.; при равных — артикул по алфавиту", () => {
    const tasks = [
      makeTask({ id: 1, product_sku: "ЮП-100", planned_quantity: "100" }),
      makeTask({ id: 2, product_sku: "АБ-050", planned_quantity: "100" }),
      makeTask({
        id: 3,
        product_sku: "ЮП-200",
        planned_quantity: "500",
        cache: { ...makeTask().cache, completed_quantity: "450" },
      }),
    ];

    const groups = buildPlanTaskGroups(tasks, "article");

    // Равный остаток 100 — АБ-050 раньше ЮП-100; остаток 50 (500 − 450 годных) — последним.
    expect(groups.map((group) => group.label)).toEqual([
      "АБ-050 · 2,75 м",
      "ЮП-100 · 2,75 м",
      "ЮП-200 · 2,75 м",
    ]);
    expect(groups.map((group) => group.totalQtyRemaining)).toEqual([100, 100, 50]);
  });

  it("остаток группы — сумма строк, а не план", () => {
    const groups = buildPlanTaskGroups(
      [
        makeTask({
          id: 1,
          planned_quantity: "900",
          cache: { ...makeTask().cache, completed_quantity: "900" },
        }),
        makeTask({ id: 2, planned_quantity: "10" }),
      ],
      "article",
    );

    // Одна группа (один артикул и размер): план 910, осталось 10.
    expect(groups).toHaveLength(1);
    expect(groups[0].totalQtyPlan).toBe(910);
    expect(groups[0].totalQtyRemaining).toBe(10);
  });

  it("строки одной группы идут по остатку убыв.", () => {
    const groups = buildPlanTaskGroups(
      [
        makeTask({
          id: 1,
          planned_quantity: "300",
          operation_code: "ANOD_01",
          operation_name: "Серебро",
          cache: { ...makeTask().cache, completed_quantity: "290" },
        }),
        makeTask({
          id: 2,
          planned_quantity: "300",
          operation_code: "ANOD_05",
          operation_name: "Чёрный",
        }),
      ],
      "article",
    );

    expect(groups).toHaveLength(1);
    // Операция «Серебро» почти закрыта (осталось 10) — ниже строки «Чёрный» (300).
    expect(groups[0].rows.map((row) => row.operationName)).toEqual(["Чёрный", "Серебро"]);
    expect(groups[0].rows.map((row) => row.balanceQty)).toEqual([300, 10]);
  });
});

describe("пара на печати анодирования (#312)", () => {
  /** Пара 2604/2616: id артикулов 11 и 12, ручная N=8 на длине 2700. */
  const PAIR: ProductPairCatalogEntry = {
    id: 7,
    product_a_id: 11,
    product_b_id: 12,
    lengths: [2700],
    quantity_per_hanger: { "2700": { auto: null, manual: 8 } },
  };

  function pairTasks(): SectionBoardTask[] {
    return [
      makeTask({ id: 1, product_id: 11, product_sku: "ЮП-2604", dimensions: { length_mm: 2700 } }),
      makeTask({ id: 2, product_id: 12, product_sku: "ЮП-2616", dimensions: { length_mm: 2700 } }),
    ];
  }

  it("две позиции пары печатаются одной группой с обоими артикулами", () => {
    const groups = buildPlanTaskGroups(pairTasks(), "article", buildPlanPairIndex([PAIR]));

    expect(groups).toHaveLength(1);
    expect(groups[0].label).toBe("ЮП-2604+ЮП-2616 · 2,7 м");
    // Строки не слиты: работа идёт по каждому артикулу отдельно.
    expect(groups[0].rows.map((row) => row.productSku)).toEqual(["ЮП-2604", "ЮП-2616"]);
    expect(groups[0].pair).toMatchObject({
      id: 7,
      skus: ["ЮП-2604", "ЮП-2616"],
      quantityPerHanger: 8,
    });
  });

  it("без каталога пар позиции печатаются раздельно, как раньше", () => {
    const groups = buildPlanTaskGroups(pairTasks(), "article");

    expect(groups).toHaveLength(2);
    expect(groups.map((group) => group.pair)).toEqual([null, null]);
  });

  it("пара не склеивает строки разных размеров", () => {
    const tasks = [
      ...pairTasks(),
      makeTask({ id: 3, product_id: 11, product_sku: "ЮП-2604", dimensions: { length_mm: 3000 } }),
    ];

    const groups = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]));

    expect(groups.map((group) => group.label).sort()).toEqual([
      "ЮП-2604 · 3 м",
      "ЮП-2604+ЮП-2616 · 2,7 м",
    ]);
  });

  it("в режиме цвета пара не влияет на группировку", () => {
    const groups = buildPlanTaskGroups(
      pairTasks().map((task) => ({ ...task, source_payload: { color: "серебро" } })),
      "anodizingColor",
      buildPlanPairIndex([PAIR]),
    );

    expect(groups).toHaveLength(1);
    expect(groups[0].label).toBe("серебро · 2,7 м");
    expect(groups[0].pair).toBeNull();
  });

  it("норма пары на другой длине не подставляется молча", () => {
    const tasks = [
      makeTask({ id: 1, product_id: 11, product_sku: "ЮП-2604", dimensions: { length_mm: 3000 } }),
      makeTask({ id: 2, product_id: 12, product_sku: "ЮП-2616", dimensions: { length_mm: 3000 } }),
    ];

    const groups = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]));

    expect(groups[0].pair?.quantityPerHanger).toBeNull();
  });

  it("строка со своей нормой подвеса в группу пары не входит", () => {
    // Своя норма — ручной override позиции (то же поле, что пишет экран «План»):
    // бэкенд-резолвер ставит его выше пары, значит и печать не считает строку парой.
    const tasks = [
      makeTask({ id: 1, product_id: 11, product_sku: "ЮП-2604", dimensions: { length_mm: 2700 } }),
      makeTask({
        id: 2,
        product_id: 12,
        product_sku: "ЮП-2616",
        dimensions: { length_mm: 2700 },
        source_payload: { quantity_per_hanger: 62 },
      }),
    ];

    const groups = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]));

    expect(groups.map((group) => group.label).sort()).toEqual([
      "ЮП-2604 · 2,7 м",
      "ЮП-2616 · 2,7 м",
    ]);
    const ownNorm = groups.find((group) => group.label.startsWith("ЮП-2616"));
    expect(ownNorm?.pair).toBeNull();
    expect(ownNorm?.rows).toHaveLength(1);
  });

  it("неположительный override своей нормой не считается", () => {
    const tasks = pairTasks().map((task) => ({
      ...task,
      source_payload: { quantity_per_hanger: 0 },
    }));

    const groups = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]));

    expect(groups).toHaveLength(1);
    expect(groups[0].pair).toMatchObject({ id: 7, quantityPerHanger: 8 });
  });

  it("строка, которую импорт не счёл парой, в группу пары не входит", () => {
    // Импорт решает пару по строкам-соседям: у базовой строки 2616 партнёра в
    // плане нет, значит и подвеса пары у неё нет — своя строка, своя норма.
    const tasks = [
      makeTask({
        id: 1,
        product_id: 11,
        product_sku: "ЮП-2604",
        dimensions: { length_mm: 2700 },
        source_payload: { product_pair: { resolved: true, quantity_per_hanger: 8 } },
      }),
      makeTask({
        id: 2,
        product_id: 12,
        product_sku: "ЮП-2616",
        dimensions: { length_mm: 2700 },
        source_payload: { product_pair: { resolved: false, reason: "no_paired_row" } },
      }),
    ];

    const groups = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]));

    expect(groups.map((group) => group.label).sort()).toEqual([
      "ЮП-2604 · 2,7 м",
      "ЮП-2616 · 2,7 м",
    ]);
    // Подвес пары — один на обе позиции: у одинокой строки пары нет вовсе.
    expect(groups.map((group) => group.pair)).toEqual([null, null]);
  });

  it("норма пары берётся из снапшота импорта, а не из справочника", () => {
    const marked = (overrides: Partial<SectionBoardTask>) =>
      makeTask({
        dimensions: { length_mm: 2700 },
        source_payload: { product_pair: { resolved: true, quantity_per_hanger: 30 } },
        ...overrides,
      });
    const tasks = [
      marked({ id: 1, product_id: 11, product_sku: "ЮП-2604" }),
      marked({ id: 2, product_id: 12, product_sku: "ЮП-2616" }),
    ];

    const groups = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]));

    expect(groups).toHaveLength(1);
    expect(groups[0].label).toBe("ЮП-2604+ЮП-2616 · 2,7 м");
    // В справочнике на этой длине 8 — импорт зафиксировал 30, печать идёт за импортом.
    expect(groups[0].pair?.quantityPerHanger).toBe(30);
  });
});

describe("пара по меньшей стороне остатка и излишек (#521)", () => {
  /** Пара 2695/2878: id артикулов 31 и 32, авто-норма N=24 на длине 2700. */
  const PAIR: ProductPairCatalogEntry = {
    id: 9,
    product_a_id: 31,
    product_b_id: 32,
    lengths: [2700],
    quantity_per_hanger: { "2700": { auto: 24, manual: null } },
  };

  function pairTask(
    id: number,
    productId: number,
    sku: string,
    plan: number,
    done = 0,
    extra: Partial<SectionBoardTask> = {},
  ): SectionBoardTask {
    return makeTask({
      id,
      product_id: productId,
      product_sku: sku,
      dimensions: { length_mm: 2700 },
      planned_quantity: String(plan),
      cache: { ...makeTask().cache, completed_quantity: String(done), remaining_quantity: String(plan - done) },
      ...extra,
    });
  }

  it("группа берёт меньшую сторону остатка, излишек идёт отдельной строкой", () => {
    const tasks = [
      pairTask(1, 31, "ЮП-2695", 150),
      pairTask(2, 32, "ЮП-2878", 240),
    ];

    const groups = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]));

    expect(groups).toHaveLength(1);
    const group = groups[0];
    expect(group.pair).toMatchObject({ id: 9, pairedQuantity: 150 });
    // В группе остаются только парные куски: 150 на каждую сторону.
    expect(group.rows.map((row) => [row.productSku, row.balanceQty])).toEqual([
      ["ЮП-2695", 150],
      ["ЮП-2878", 150],
    ]);
    expect(group.totalQtyRemaining).toBe(300);
    // Разница 240 − 150 = 90 — отдельная строка после группы.
    expect(group.pairExcessRows.map((row) => [row.productSku, row.balanceQty])).toEqual([
      ["ЮП-2878", 90],
    ]);
    expect(group.totalQtyExcess).toBe(90);
  });

  it("равные стороны излишка не дают", () => {
    const groups = buildPlanTaskGroups(
      [pairTask(1, 31, "ЮП-2695", 150), pairTask(2, 32, "ЮП-2878", 150)],
      "article",
      buildPlanPairIndex([PAIR]),
    );

    expect(groups[0].pairExcessRows).toEqual([]);
    expect(groups[0].totalQtyExcess).toBe(0);
    expect(groups[0].rows.map((row) => row.balanceQty)).toEqual([150, 150]);
  });

  it("полная пара без излишка сохраняет план, прогресс и остаток строк", () => {
    const group = buildPlanTaskGroups(
      [pairTask(1, 31, "ЮП-2695", 150, 40), pairTask(2, 32, "ЮП-2878", 150, 40)],
      "article",
      buildPlanPairIndex([PAIR]),
    )[0];

    expect(group.pairExcessRows).toEqual([]);
    expect(group.rows.map((row) => row.pairSplit)).toEqual([undefined, undefined]);
    expect(group.rows.map((row) => [row.planQty, row.doneQty, row.balanceQty])).toEqual([
      [150, 40, 110],
      [150, 40, 110],
    ]);
    // Подвес пары всё равно один: 110 / 24 = 4,58 → 5.
    expect(group.rows.map((row) => row.hangerCountOverride)).toEqual([5, 5]);
  });

  it("одна сторона пары — группы пары нет, строка остаётся одиночной", () => {
    const groups = buildPlanTaskGroups(
      [pairTask(1, 31, "ЮП-2695", 150)],
      "article",
      buildPlanPairIndex([PAIR]),
    );

    expect(groups).toHaveLength(1);
    expect(groups[0].pair).toBeNull();
    expect(groups[0].label).toBe("ЮП-2695 · 2,7 м");
    expect(groups[0].rows[0].balanceQty).toBe(150);
    expect(groups[0].pairExcessRows).toEqual([]);
  });

  it("несколько строк на сторону: pairQty распределяется последовательно", () => {
    const tasks = [
      pairTask(1, 31, "ЮП-2695", 100, 0, { operation_code: "ANOD_01", operation_name: "Серебро" }),
      pairTask(2, 31, "ЮП-2695", 100, 0, { operation_code: "ANOD_05", operation_name: "Чёрный" }),
      pairTask(3, 32, "ЮП-2878", 150),
    ];

    const group = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]))[0];

    // Меньшая сторона — 2878 (150), её берём целиком и режем по ней 2695.
    expect(group.pair?.pairedQuantity).toBe(150);
    expect(group.rows.map((row) => [row.productSku, row.balanceQty])).toEqual([
      ["ЮП-2695", 100],
      ["ЮП-2695", 50],
      ["ЮП-2878", 150],
    ]);
    // У 2695 остаток 200: 150 ушло в группу, 50 — в излишек.
    expect(group.pairExcessRows.map((row) => [row.productSku, row.balanceQty])).toEqual([
      ["ЮП-2695", 50],
    ]);
    // Подвес пары один: все строки группы несут подвесы шапки, не свои.
    expect(group.rows.map((row) => row.hangerCountOverride)).toEqual([7, 7, 7]);
    expect(group.pairExcessRows.map((row) => row.hangerCountOverride)).toEqual([3]);
  });

  it("take = 0 не оставляет фантомной строки в группе", () => {
    const tasks = [
      pairTask(1, 31, "ЮП-2695", 200, 0, { operation_code: "ANOD_01", operation_name: "Серебро" }),
      pairTask(2, 31, "ЮП-2695", 50, 0, { operation_code: "ANOD_05", operation_name: "Чёрный" }),
      pairTask(3, 32, "ЮП-2878", 150),
    ];

    const group = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]))[0];

    // В группе только куски с непустым остатком: 200-я часть 2695 урезана до
    // 150, а 50-я целиком ушла в излишек.
    expect(group.rows.map((row) => [row.productSku, row.balanceQty])).toEqual([
      ["ЮП-2695", 150],
      ["ЮП-2878", 150],
    ]);
    expect(group.rows.every((row) => row.balanceQty > 0)).toBe(true);
    expect(group.pairExcessRows.map((row) => row.balanceQty).sort()).toEqual([50, 50]);
  });

  it("упаковка разрезанных строк масштабируется на свой кусок", () => {
    const tasks = [
      pairTask(1, 31, "ЮП-2695", 150),
      pairTask(2, 32, "ЮП-2878", 150, 0, {
        operation_codes: ["ANOD_01", "PACK_SPUNBOND"],
        operation_names: ["Анодирование", "Спанбонд"],
      }),
      pairTask(3, 32, "ЮП-2878", 90, 0, {
        operation_codes: ["ANOD_01", "PACK_STRETCH"],
        operation_names: ["Анодирование", "Стрейч"],
      }),
    ];

    const group = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]))[0];
    const paired = group.rows.find((row) => row.productSku === "ЮП-2878");
    const [excess] = group.pairExcessRows;

    // 240 = Спанбонд 150 + Стрейч 90; парный кусок 150, излишек 90.
    expect(paired?.planQty).toBe(150);
    expect(paired?.packaging).toEqual([
      { label: "Спанбонд", qty: 94 },
      { label: "Стрейч", qty: 56 },
    ]);
    expect(paired?.packaging.reduce((sum, item) => sum + item.qty, 0)).toBe(paired?.planQty);
    expect(excess?.planQty).toBe(90);
    expect(excess?.packaging).toEqual([
      { label: "Спанбонд", qty: 56 },
      { label: "Стрейч", qty: 34 },
    ]);
    expect(excess?.packaging.reduce((sum, item) => sum + item.qty, 0)).toBe(excess?.planQty);
  });

  it("разрезанные строки не тянут прогресс полного задания", () => {
    const group = buildPlanTaskGroups(
      [
        pairTask(1, 31, "ЮП-2695", 390, 240),
        pairTask(2, 32, "ЮП-2878", 390, 150),
      ],
      "article",
      buildPlanPairIndex([PAIR]),
    )[0];

    for (const row of [...group.rows, ...group.pairExcessRows]) {
      expect(row.pairSplit).toMatch(/paired|excess/);
      expect([row.issuedQty, row.doneQty, row.transferredQty]).toEqual([0, 0, 0]);
      expect(row.planQty).toBe(row.balanceQty);
    }
    expect(group.rows.map((row) => row.planQty)).toEqual([150, 150]);
    expect(group.pairExcessRows.map((row) => row.planQty)).toEqual([90]);
  });

  it("pairQty = 0: пары нет, каждая сторона — обычная отдельная строка", () => {
    const groups = buildPlanTaskGroups(
      [
        pairTask(1, 31, "ЮП-2695", 150, 150),
        pairTask(2, 32, "ЮП-2878", 240),
      ],
      "article",
      buildPlanPairIndex([PAIR]),
    );

    expect(groups.map((group) => group.label).sort()).toEqual([
      "ЮП-2695 · 2,7 м",
      "ЮП-2878 · 2,7 м",
    ]);
    // Ключи — как у обычных одиночных групп: «Скрыть группу» их найдёт.
    expect(groups.map((group) => group.key).sort()).toEqual([
      "ЮП-2695__length_mm=2700",
      "ЮП-2878__length_mm=2700",
    ]);
    expect(groups.map((group) => group.pair)).toEqual([null, null]);
    expect(groups.map((group) => group.rows.map((row) => row.balanceQty)).sort()).toEqual([
      [0],
      [240],
    ]);
    expect(groups.flatMap((group) => group.pairExcessRows)).toEqual([]);
  });

  it("без нормы пара остаётся, но подвесы не выдумываются", () => {
    const pairWithoutNorm: ProductPairCatalogEntry = {
      ...PAIR,
      quantity_per_hanger: {},
    };

    const group = buildPlanTaskGroups(
      [pairTask(1, 31, "ЮП-2695", 150), pairTask(2, 32, "ЮП-2878", 240)],
      "article",
      buildPlanPairIndex([pairWithoutNorm]),
    )[0];

    expect(group.pair?.quantityPerHanger).toBeNull();
    expect(group.pair?.pairedQuantity).toBe(150);
    expect(group.rows.map((row) => row.hangerCountOverride)).toEqual([null, null]);
  });

  it("одиночная строка и own_norm рядом с парой остаются отдельными группами", () => {
    const tasks = [
      pairTask(1, 31, "ЮП-2695", 150),
      pairTask(2, 32, "ЮП-2878", 240),
      pairTask(3, 33, "ЮП-2083", 300),
      pairTask(4, 31, "ЮП-2695", 50, 0, { source_payload: { quantity_per_hanger: 60 } }),
    ];

    const groups = buildPlanTaskGroups(tasks, "article", buildPlanPairIndex([PAIR]));
    const labels = groups.map((group) => group.label).sort();

    expect(labels).toEqual([
      "ЮП-2083 · 2,7 м",
      "ЮП-2695 · 2,7 м",
      "ЮП-2695+ЮП-2878 · 2,7 м",
    ]);
    const ownNorm = groups.find((group) => group.label === "ЮП-2695 · 2,7 м");
    expect(ownNorm?.pair).toBeNull();
    expect(ownNorm?.rows).toHaveLength(1);
    expect(ownNorm?.rows[0].balanceQty).toBe(50);
  });
});

describe("колонки «Операция» и «Упаковка» доски", () => {
  it("показывает в «Операции» операции участка, а упаковку — отдельно", () => {
    const task = makeTask({
      operation_code: "ANOD_05",
      operation_name: "Чёрный",
      operation_codes: ["ANOD_05", "PACK_SPUNBOND"],
      operation_names: ["Чёрный", "Спанбонд"],
    });

    // Упаковочная операция в список «Операции» не входит: её несёт своя колонка.
    expect(taskOperations(task)).toEqual(["Чёрный"]);
    expect(taskPackaging(task)).toBe("Спанбонд");
  });

  it("перечисляет несколько операций участка по порядку", () => {
    const task = makeTask({
      operation_code: "PRESS_WINDOW",
      operation_name: "Окно",
      operation_codes: ["PRESS_WINDOW", "PRESS_COMB", "PACK_STRETCH"],
      operation_names: ["Окно", "Гребенка", "Стрейч"],
    });

    expect(taskOperations(task)).toEqual(["Окно", "Гребенка"]);
  });

  it("разбивает упаковку слитой строки по видам с количеством", () => {
    const tasks = [
      makeTask({
        id: 1,
        planned_quantity: "300",
        operation_codes: ["ANOD_01", "PACK_SPUNBOND"],
        operation_names: ["Серебро", "Спанбонд"],
      }),
      makeTask({
        id: 2,
        planned_quantity: "200",
        operation_codes: ["ANOD_01", "PACK_STRETCH"],
        operation_names: ["Серебро", "Стрейч"],
      }),
      makeTask({
        id: 3,
        planned_quantity: "50",
        operation_codes: ["ANOD_01", "PACK_STRETCH"],
        operation_names: ["Серебро", "Стрейч"],
      }),
    ];

    expect(packagingBreakdown(tasks)).toEqual([
      { label: "Спанбонд", qty: 300 },
      { label: "Стрейч", qty: 250 },
    ]);
    expect(packagingBreakdownLabel(tasks, (value) => String(value))).toBe(
      "Спанбонд 300 · Стрейч 250",
    );
  });

  it("один вид упаковки подписывается без количества", () => {
    const tasks = [
      makeTask({ operation_codes: ["ANOD_05", "PACK_STRETCH"], operation_names: ["Чёрный", "Стрейч"] }),
    ];

    expect(packagingBreakdownLabel(tasks, (value) => String(value))).toBe("Стрейч");
  });

  it("участок без упаковочной операции показывает прочерк", () => {
    const tasks = [makeTask({ operation_codes: ["SAW"], operation_names: ["Резка на пиле"] })];

    expect(packagingBreakdownLabel(tasks, (value) => String(value))).toBe("—");
  });
});
