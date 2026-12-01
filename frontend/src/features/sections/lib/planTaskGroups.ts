import type { RouteHistoryOp, SectionBoardTask } from "@/shared/api/shopfloor";
import type { ProductPairCatalogEntry } from "@/shared/api/products";
import { formatDimensionsLabel } from "@/shared/api/stock";
import { clusterByArticle } from "@/shared/lib/clusterByArticle";
import { countHangers } from "@/shared/lib/hangerCount";
import { lengthKey } from "@/shared/lib/hangerQuantity";
import { outputKindLabels } from "@/shared/lib/generated-labels";
import { taskGroupingDimensions } from "./groupTasksByProfile";
import { taskPackaging } from "./taskView";

/**
 * Пара, в которую входит артикул, и её норма на подвес для конкретной длины.
 *
 * После снятия склейки (#312) пара — это две независимые позиции, поэтому
 * на печати их нужно снова свести вместе: обе строки печатаются одним
 * подвесом с обоими артикулами. Источник — каталог пар `/product-pairs`,
 * тот же, что у витрины расчёта подвесов.
 */
export type PlanPairIndex = Map<number, ProductPairCatalogEntry>;

/** Индекс пар по ``product_id`` артикула: обе позиции пары попадают в один ключ. */
export function buildPlanPairIndex(pairs: ProductPairCatalogEntry[]): PlanPairIndex {
  const index: PlanPairIndex = new Map();
  for (const pair of pairs) {
    index.set(Number(pair.product_a_id), pair);
    index.set(Number(pair.product_b_id), pair);
  }
  return index;
}

/**
 * Норма пары на длине строки: ручное значение пары приоритетнее авто,
 * иначе берётся авто. Нет ни того, ни другого — нормы нет.
 */
function pairQuantityPerHanger(pair: ProductPairCatalogEntry, lengthMm: number | null): number | null {
  if (lengthMm == null) return null;
  const entry = pair.quantity_per_hanger?.[lengthKey(lengthMm)];
  if (!entry) return null;
  if (typeof entry.manual === "number" && entry.manual > 0) return entry.manual;
  if (typeof entry.auto === "number" && entry.auto > 0) return entry.auto;
  return null;
}

function taskLengthMm(task: SectionBoardTask): number | null {
  const length = taskGroupingDimensions(task)?.length_mm;
  return typeof length === "number" && length > 0 ? length : null;
}

/**
 * Своя норма строки — ручной override позиции из payload (то же поле, что
 * пишет экран «План» в поле «Кол-во на подвес»). Положительная своя норма
 * означает, что строка нормируется сама: бэкенд-резолвер ставит override выше
 * пары (#312), поэтому и печать не имеет права считать её парой.
 */
function ownHangerNorm(task: SectionBoardTask): number | null {
  const raw = task.source_payload?.quantity_per_hanger;
  const value = typeof raw === "number" ? raw : Number(raw ?? Number.NaN);
  return Number.isFinite(value) && value > 0 ? value : null;
}

/** Снапшот пары из payload задачи (``product_pair``) — решение импорта о паре. */
type ImportPairMarker = {
  resolved?: boolean;
  quantity_per_hanger?: string | number | null;
};

function importPairMarker(task: SectionBoardTask): ImportPairMarker | null {
  const marker = task.source_payload?.product_pair;
  return marker && typeof marker === "object" ? (marker as ImportPairMarker) : null;
}

/** Норма пары, зафиксированная импортом на этой длине; `null` — импорт её не дал. */
function importPairNorm(task: SectionBoardTask): number | null {
  const marker = importPairMarker(task);
  if (marker?.resolved !== true) return null;
  const value = Number(marker.quantity_per_hanger);
  return Number.isFinite(value) && value > 0 ? value : null;
}

/**
 * Пара задания по его артикулу; `null` — строка считается одиночной.
 *
 * Одиночной она бывает по трём причинам: у неё своя норма подвеса (ручной
 * override позиции); импорт пометил её как непришедшую в паре (``resolved:
 * false`` — «нет парного задания»: пара — это строки-соседи одного импорта, а
 * не свойство артикула); каталог пар не загружен или артикул вне пары.
 */
function taskPair(task: SectionBoardTask, pairs: PlanPairIndex | undefined): ProductPairCatalogEntry | null {
  if (ownHangerNorm(task) !== null) return null;
  if (importPairMarker(task)?.resolved === false) return null;
  if (!pairs) return null;
  return pairs.get(Number(task.product_id)) ?? null;
}

/** Режим верхней группировки строк плана анодирования. */
export type PlanTaskGroupingMode = "article" | "anodizingColor";

export type PlanTaskRow = {
  key: string;
  groupKey: string;
  /** Задания строки: операции совпадают, упаковка может различаться. */
  tasks: SectionBoardTask[];
  productSku: string;
  dimensions: Record<string, unknown> | null;
  color: string | null;
  preOperations: RouteHistoryOp[];
  operationName: string;
  /** Упаковка строки: операция участка и количество, planQty вклада задания. */
  packaging: { label: string; qty: number }[];
  planQty: number;
  issuedQty: number;
  doneQty: number;
  transferredQty: number;
  balanceQty: number;
  /**
   * Подвесы строки, посчитанные от парного остатка (#521). Строка пары (и
   * строка излишка) показывает только свой кусок, поэтому подвесы задания
   * (они считаются от полного плана) брать нельзя. `undefined` — строка
   * обычная, `null` — нормы нет, подвесы не выдумываются.
   */
  hangerCountOverride?: number | null;
  /**
   * Норма на подвес разрезанной строки. Это не второй приоритет выбора нормы:
   * N посчитана один раз на группу пары (снапшот импорта → справочник), здесь
   * она только повторяется для строки, у заданий которой своего поля нормы
   * может не быть. Убрать его — значит печатать `—` в колонке пары.
   */
  hangerNormOverride?: number | null;
  /**
   * Строка разрезанной пары (#521): `paired` — парный кусок в группе,
   * `excess` — излишек. Прогресс (`Выдано`/`Сделано`/`Передано`) относится к
   * полному заданию, а не к куску, поэтому в печати он скрыт.
   */
  pairSplit?: "paired" | "excess";
};

export type PlanTaskGroup = {
  key: string;
  label: string;
  rows: PlanTaskRow[];
  totalQtyPlan: number;
  totalQtyDone: number;
  totalQtyIssued: number;
  totalQtyTransferred: number;
  /** Сумма остатков строк (план − годные); для пары — только парные куски. */
  totalQtyRemaining: number;
  /** Сумма остатков строк излишка пары (#521); в итоги группы не входит. */
  totalQtyExcess: number;
  /** Строки излишка пары: печатаются сразу после группы (#521). */
  pairExcessRows: PlanTaskRow[];
  /** Пара, если группа собрана из двух позиций одного подвеса (#312). */
  pair: PlanTaskGroupPair | null;
};

/**
 * Подвес пары: обе позиции печатаются вместе, поэтому у группы одна норма
 * и один счёт подвесов, а не сумма по артикулам.
 */
export type PlanTaskGroupPair = {
  id: number;
  /** SKU компонентов пары — строки группы. */
  skus: string[];
  /** Норма пары на длине группы; `null` — норма не задана. */
  quantityPerHanger: number | null;
  /**
   * Парное количество каждой стороны (#521): минимум остатков двух сторон.
   * Подвесы группы считаются от него, а не от большей стороны плана.
   */
  pairedQuantity: number;
};

function toNumber(value: string | number | null | undefined): number {
  const number = typeof value === "number" ? value : Number(value ?? 0);
  return Number.isFinite(number) ? number : 0;
}

function dimensionsKey(task: SectionBoardTask): string {
  const dimensions = taskGroupingDimensions(task);
  if (!dimensions) return "__no_dimensions__";
  return Object.keys(dimensions)
    .sort()
    .map((key) => `${key}=${String(dimensions[key])}`)
    .join("|");
}

/**
 * Цвет приходит каноническим русским словом из `payload.color`, поэтому здесь
 * нечего переводить. Запасной путь — `output_kind` — берётся только когда там
 * не вид выпуска (`ГП`/`П/ф`): это прежнее поведение, просто словарь цветов
 * уехал в канон имёнем значения.
 */
function taskColor(task: SectionBoardTask): string | null {
  const payloadColor = task.source_payload?.color;
  if (typeof payloadColor === "string" && payloadColor.trim()) return payloadColor.trim();

  const outputKind = task.output_kind;
  if (outputKind && !outputKindLabels[outputKind]) return outputKind;
  return null;
}


/**
 * Ключ верхней группы. Режим ``article`` у парных строк ключуется по паре,
 * а не по своему артикулу: обе позиции печатаются одним подвесом, поэтому
 * они обязаны попасть в одну группу, иначе на подвес уедут две строки с
 * половинной нормой (#312). Артикул при этом остаётся в подписи строки —
 * работа идёт по каждому артикулу отдельно.
 */
function groupKeyForTask(
  task: SectionBoardTask,
  mode: PlanTaskGroupingMode,
  pairs: PlanPairIndex | undefined,
): string {
  const size = dimensionsKey(task);
  if (mode === "anodizingColor") {
    return `${taskColor(task) ?? "__no_color__"}__${size}`;
  }
  const pair = taskPair(task, pairs);
  return pair ? `pair_${pair.id}__${size}` : `${task.product_sku}__${size}`;
}

/**
 * SKU заданий пары — по ключу группы (пара + размер), а не по паре целиком:
 * артикулы одной пары на разных длинах печатаются разными подвесами, и в
 * подписи должен быть тот состав, который реально на листе.
 */
function pairSkusForGroup(
  tasks: SectionBoardTask[],
  pairs: PlanPairIndex | undefined,
): Map<string, Set<string>> {
  const byGroup = new Map<string, Set<string>>();
  if (!pairs) return byGroup;
  for (const task of tasks) {
    const key = groupKeyForTask(task, "article", pairs);
    const skus = byGroup.get(key) ?? new Set<string>();
    skus.add(task.product_sku);
    byGroup.set(key, skus);
  }
  return byGroup;
}

/**
 * Подпись группы: пара подписывается теми артикулами, что есть на листе, —
 * «A+B · размер». Одиночная позиция пары подписывается своим артикулом.
 */
function groupLabelForTask(
  task: SectionBoardTask,
  mode: PlanTaskGroupingMode,
  pairs: PlanPairIndex | undefined,
  pairSkus: Map<string, Set<string>>,
): string {
  const size = formatDimensionsLabel(taskGroupingDimensions(task));
  if (mode === "anodizingColor") {
    return `${taskColor(task) ?? "Без цвета"} · ${size}`;
  }
  const key = groupKeyForTask(task, "article", pairs);
  const skus = Array.from(pairSkus.get(key) ?? []).sort();
  return skus.length > 1 ? `${skus.join("+")} · ${size}` : `${task.product_sku} · ${size}`;
}

/** Подпись строки: задания сливаются, только если совпадает всё, что в колонках. */
function rowSignature(task: SectionBoardTask, preOperations: RouteHistoryOp[]): string {
  const operations = preOperations
    .map((operation) => operation.operation_name)
    .filter(Boolean)
    .join(" → ");
  return [
    task.product_sku,
    taskColor(task) ?? "__no_color__",
    dimensionsKey(task),
    operations,
    task.operation_name ?? "",
  ].join("__");
}

function makeRow(
  task: SectionBoardTask,
  groupKey: string,
  preOperations: RouteHistoryOp[],
): PlanTaskRow {
  const planned = toNumber(task.planned_quantity);
  const packaging = taskPackaging(task);

  return {
    key: `${groupKey}__task_${task.id}`,
    groupKey,
    tasks: [task],
    productSku: task.product_sku,
    dimensions: taskGroupingDimensions(task),
    color: taskColor(task),
    preOperations,
    operationName: task.operation_name || "Операция",
    packaging: packaging ? [{ label: packaging, qty: planned }] : [],
    planQty: planned,
    issuedQty: toNumber(task.cache.issued_quantity),
    doneQty: toNumber(task.cache.completed_quantity),
    transferredQty: toNumber(task.cache.transferred_quantity),
    balanceQty: 0,
  };
}

/** Доливает строку плана заданием: количества суммируются, упаковка — в разбивку. */
function mergeTaskIntoRow(row: PlanTaskRow, task: SectionBoardTask): void {
  const planned = toNumber(task.planned_quantity);
  const packaging = taskPackaging(task);

  row.tasks.push(task);
  if (packaging) {
    const existing = row.packaging.find((item) => item.label === packaging);
    if (existing) existing.qty += planned;
    else row.packaging.push({ label: packaging, qty: planned });
  }
  row.planQty += planned;
  row.issuedQty += toNumber(task.cache.issued_quantity);
  row.doneQty += toNumber(task.cache.completed_quantity);
  row.transferredQty += toNumber(task.cache.transferred_quantity);
}

function sortPackaging(row: PlanTaskRow): void {
  row.packaging.sort((a, b) => b.qty - a.qty || a.label.localeCompare(b.label, "ru"));
}

function sumRows(rows: PlanTaskRow[], field: "planQty" | "issuedQty" | "doneQty" | "transferredQty" | "balanceQty"): number {
  return rows.reduce((total, row) => total + row[field], 0);
}

/**
 * Строит дерево плана: верхняя группа — артикул, цвет анодирования или пара,
 * внутри — одна строка на набор заданий с одинаковыми операциями. Задания,
 * отличающиеся только упаковкой, сливаются в строку: количество и подвесы
 * общие, упаковка показана разбивкой «Спанбонд 300 · Стрейч 200».
 *
 * `pairs` — индекс пар по `product_id` (#312). В режиме ``article`` строки
 * одной пары попадают в одну группу с общей нормой подвеса: работа при этом
 * идёт по каждой позиции отдельно, строки не сливаются.
 */
export function buildPlanTaskGroups(
  tasks: SectionBoardTask[],
  mode: PlanTaskGroupingMode,
  pairs?: PlanPairIndex,
): PlanTaskGroup[] {
  const pairSkus = pairSkusForGroup(tasks, pairs);
  const groups = new Map<string, { key: string; label: string; rows: PlanTaskRow[]; pair: ProductPairCatalogEntry | null }>();
  const rowsByGroup = new Map<string, Map<string, PlanTaskRow>>();

  for (const task of tasks) {
    const key = groupKeyForTask(task, mode, pairs);
    const preOperations = (task.route_history ?? []).filter((operation) => operation.is_significant);
    const signature = rowSignature(task, preOperations);

    let rows = rowsByGroup.get(key);
    if (!rows) {
      rows = new Map<string, PlanTaskRow>();
      rowsByGroup.set(key, rows);
    }

    const existingRow = rows.get(signature);
    if (existingRow) {
      mergeTaskIntoRow(existingRow, task);
      continue;
    }

    const row = makeRow(task, key, preOperations);
    rows.set(signature, row);

    const group = groups.get(key);
    if (group) {
      group.rows.push(row);
    } else {
      groups.set(key, {
        key,
        label: groupLabelForTask(task, mode, pairs, pairSkus),
        rows: [row],
        pair: mode === "article" ? taskPair(task, pairs) : null,
      });
    }
  }

  for (const group of groups.values()) {
    for (const row of group.rows) {
      row.balanceQty = Math.max(0, row.planQty - row.doneQty);
      sortPackaging(row);
    }
    // Остаток убыв.; при равенстве сохраняется порядок входа — сортировка
    // устойчива.
    group.rows.sort((a, b) => b.balanceQty - a.balanceQty);
  }

  // Итоги группы — сумма по строкам: слитые задания уже учтены в своих строках.
  const normalized: PlanTaskGroup[] = [];

  for (const group of groups.values()) {
    const skus = Array.from(pairSkus.get(group.key) ?? []).sort();
    const pairEntry = group.pair && skus.length > 1 ? group.pair : null;
    // Подвес пары — один на обе позиции, поэтому группа помечается парой
    // только когда обе строки на листе действительно есть. Норму берём у
    // импорта (снапшот ``product_pair`` — он решил пару на этой длине), а
    // справочник оставляем запасным путём для планов до этого правила.
    const perHanger = pairEntry
      ? group.rows
          .flatMap((row) => row.tasks)
          .map(importPairNorm)
          .find((value) => value !== null) ??
        pairQuantityPerHanger(
          pairEntry,
          group.rows[0] ? taskLengthMm(group.rows[0].tasks[0]) : null,
        )
      : null;

    const rowsBySku = new Map<string, PlanTaskRow[]>();
    for (const row of group.rows) {
      const side = rowsBySku.get(row.productSku) ?? [];
      side.push(row);
      rowsBySku.set(row.productSku, side);
    }
    const balanceBySku = new Map<string, number>();
    for (const sku of skus) {
      balanceBySku.set(sku, sumRows(rowsBySku.get(sku) ?? [], "balanceQty"));
    }
    // Пара группируется по меньшей стороне остатка (#521): на подвес едет
    // столько штук каждого артикула, сколько есть у более короткой стороны.
    const pairedQuantity = skus.length > 0
      ? Math.min(...skus.map((sku) => balanceBySku.get(sku) ?? 0))
      : 0;

    if (pairEntry && pairedQuantity > 0) {
      // Подвес пары один на все её строки: разрезанные куски не считают его
      // каждый от себя, иначе сумма дочерних подвесов превысила бы шапку.
      const groupHangers = countHangers(pairedQuantity, perHanger);
      // Режем только когда у одной стороны есть излишек. Полная пара с
      // равными сторонами остаётся обычными строками: их прогресс относится
      // к тем же количествам, что печатаются, и врать не начинает.
      const hasExcess = skus.some(
        (sku) => (balanceBySku.get(sku) ?? 0) > pairedQuantity,
      );
      const excessRows: PlanTaskRow[] = [];
      const keptRows: PlanTaskRow[] = [];
      let excessIndex = 0;

      if (hasExcess) {
        for (const sku of skus) {
          let budget = pairedQuantity;
          for (const row of rowsBySku.get(sku) ?? []) {
            const take = Math.max(0, Math.min(row.balanceQty, budget));
            if (take === 0) {
              // Остаток строки целиком уходит в излишек: нулевая строка с `—`
              // в группе была бы фантомом. Полностью закрытую строку просто
              // не печатаем — её куска нет.
              if (row.balanceQty > 0) {
                excessRows.push(
                  makePairExcessRow(row, row.balanceQty, perHanger, excessIndex),
                );
                excessIndex += 1;
              }
              continue;
            }
            if (take < row.balanceQty) {
              excessRows.push(
                makePairExcessRow(row, row.balanceQty - take, perHanger, excessIndex),
              );
              excessIndex += 1;
            }
            cutRowToPairPart(row, take, groupHangers, perHanger);
            keptRows.push(row);
            budget -= take;
          }
        }
      } else {
        for (const row of group.rows) {
          row.hangerCountOverride = groupHangers;
          row.hangerNormOverride = perHanger;
          keptRows.push(row);
        }
      }

      // Стороны идут в порядке состава пары (SKU), внутри — по остатку убыв.
      const sideOrder = new Map(skus.map((sku, index) => [sku, index]));
      keptRows.sort(
        (a, b) =>
          (sideOrder.get(a.productSku) ?? 0) - (sideOrder.get(b.productSku) ?? 0) ||
          b.balanceQty - a.balanceQty,
      );
      group.rows = keptRows;
      excessRows.sort((a, b) => b.balanceQty - a.balanceQty);
      normalized.push(
        makePlanTaskGroup(
          group,
          {
            id: pairEntry.id,
            skus,
            quantityPerHanger: perHanger,
            pairedQuantity,
          },
          excessRows,
        ),
      );
      continue;
    }

    // Пара есть, но парного остатка не осталось: подвеса на двоих нет, значит
    // каждая сторона печатается своей строкой со своими подвесами (#521).
    if (pairEntry) {
      for (const sku of skus) {
        const rows = rowsBySku.get(sku) ?? [];
        if (rows.length === 0) continue;
        // Ключ — как у обычной одиночной группы по артикулу и размеру, иначе
        // сохранённое «Скрыть группу» не найдёт эту строку.
        normalized.push(
          makePlanTaskGroup(
            {
              key: `${sku}__${dimensionsKey(rows[0].tasks[0])}`,
              label: `${sku} · ${formatDimensionsLabel(rows[0].dimensions)}`,
              rows,
            },
            null,
            [],
          ),
        );
      }
      continue;
    }

    // Одна сторона отсутствует: группа уже собрана по её артикулу — остаток
    // идёт обычной строкой со своими подвесами, без деления.
    normalized.push(makePlanTaskGroup(group, null, []));
  }

  const sorted = normalized.sort((a, b) => {
    // Излишек пары стоит сразу после своей группы, поэтому в порядке блоков
    // он расширяет её остаток, но в шапку группы не попадает.
    const aQty = a.totalQtyRemaining + a.totalQtyExcess;
    const bQty = b.totalQtyRemaining + b.totalQtyExcess;
    if (bQty !== aQty) return bQty - aQty;
    return a.label.localeCompare(b.label, "ru");
  });

  // Артикул читается одним куском: группа собирается по артикулу И размеру,
  // поэтому два размера одного артикула иначе разделяли бы чужие артикулы.
  return clusterByArticle(sorted, {
    articleOf: (group) => group.rows[0]?.productSku ?? "—",
    quantityOf: (group) => group.totalQtyRemaining + group.totalQtyExcess,
    compareArticles: (a, b) => a.localeCompare(b, "ru"),
  });
}

/**
 * Масштабирует упаковку строки на её кусок (#521): план строки и упаковка
 * описывают полное задание, а разрезанная строка печатает только свою долю.
 * Остаток округления отдаётся самой крупной позиции, чтобы сумма сошлась с
 * `planQty` части.
 */
function scalePackaging(
  packaging: PlanTaskRow["packaging"],
  partQty: number,
): PlanTaskRow["packaging"] {
  if (packaging.length === 0) return [];
  const total = packaging.reduce((sum, item) => sum + item.qty, 0);
  if (total <= 0) return packaging.map((item) => ({ ...item, qty: 0 }));

  const scaled = packaging.map((item) => ({
    ...item,
    qty: Math.round((item.qty / total) * partQty),
  }));
  const remainder = partQty - scaled.reduce((sum, item) => sum + item.qty, 0);
  if (remainder !== 0) {
    let largest = 0;
    for (let index = 1; index < packaging.length; index += 1) {
      if (packaging[index].qty > packaging[largest].qty) largest = index;
    }
    scaled[largest].qty += remainder;
  }
  return scaled;
}

/**
 * Режет строку до парного куска: план, остаток и упаковка — только `take`,
 * прогресс полного задания к куску не относится и скрывается в печати.
 * Подвесы — общие на группу пары.
 */
function cutRowToPairPart(
  row: PlanTaskRow,
  take: number,
  groupHangers: number | null,
  perHanger: number | null,
): void {
  row.planQty = take;
  row.balanceQty = take;
  row.issuedQty = 0;
  row.doneQty = 0;
  row.transferredQty = 0;
  row.packaging = scalePackaging(row.packaging, take);
  row.hangerCountOverride = groupHangers;
  row.hangerNormOverride = perHanger;
  row.pairSplit = "paired";
}

/**
 * Строка излишка пары (#521): те же метаданные, что у исходной строки, но
 * прогресс не дублируется — излишек ещё не начат, а `planQty`/`packaging`
 * относятся только к его куску. Подвесы считаются от собственного куска.
 */
function makePairExcessRow(
  source: PlanTaskRow,
  excess: number,
  perHanger: number | null,
  index: number,
): PlanTaskRow {
  return {
    ...source,
    key: `${source.key}__pair_excess_${index}`,
    planQty: excess,
    issuedQty: 0,
    doneQty: 0,
    transferredQty: 0,
    balanceQty: excess,
    packaging: scalePackaging(source.packaging, excess),
    hangerCountOverride: countHangers(excess, perHanger),
    hangerNormOverride: perHanger,
    pairSplit: "excess",
  };
}

/** Собирает группу из уже посчитанных строк и явной пары. */
function makePlanTaskGroup(
  base: { key: string; label: string; rows: PlanTaskRow[] },
  pair: PlanTaskGroupPair | null,
  pairExcessRows: PlanTaskRow[],
): PlanTaskGroup {
  return {
    key: base.key,
    label: base.label,
    rows: base.rows,
    totalQtyPlan: sumRows(base.rows, "planQty"),
    totalQtyDone: sumRows(base.rows, "doneQty"),
    totalQtyIssued: sumRows(base.rows, "issuedQty"),
    totalQtyTransferred: sumRows(base.rows, "transferredQty"),
    totalQtyRemaining: sumRows(base.rows, "balanceQty"),
    totalQtyExcess: sumRows(pairExcessRows, "balanceQty"),
    pairExcessRows,
    pair,
  };
}
