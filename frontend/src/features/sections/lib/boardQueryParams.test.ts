/**
 * Параметры доски, которые уходят на сервер: поиск, фильтры колонок и сортировка.
 *
 * Регресс: раньше в запрос уезжал только `sortConfigs[0]`, а шапка уже
 * показывала приоритет 2 — оператор кликал вторую колонку, видел бейдж «2»
 * и не видел эффекта. Плюс клиентская колонка подменяла серверному полю
 * (`sequence`), из-за чего строки переставлялись не по той колонке.
 */

import { describe, expect, it } from "vitest";

import {
  BOARD_COLUMN_VALUES_LIMIT,
  BOARD_SERVER_VALUE_FIELDS,
  buildBoardColumnApiParams,
  buildBoardColumnValuesParams,
  buildBoardServerQueryParams,
  isServerSortField,
  mapTaskSortFieldToApi,
  type TaskSortField,
} from "./boardQueryParams";
import { boardColumns } from "./boardColumns";
import type { SectionBoardQueryParams, SectionBoardTask } from "@/shared/api/shopfloor";
import { buildTypedColumnApiParams } from "@/shared/lib/columnSpecs";

function buildParams(sortConfigs: { field: TaskSortField; order: "asc" | "desc" }[]) {
  return buildBoardServerQueryParams({
    columnFilters: {},
    columnSearchQueries: {},
    sortConfigs,
  });
}

describe("mapTaskSortFieldToApi", () => {
  it("серверные колонки доски мапятся на свои поля ORDER BY", () => {
    expect(mapTaskSortFieldToApi("sequence")).toBe("sequence");
    expect(mapTaskSortFieldToApi("productSku")).toBe("product_sku");
    expect(mapTaskSortFieldToApi("status")).toBe("status");
    expect(mapTaskSortFieldToApi("dimensions")).toBe("dimensions");
  });

  it("числовые колонки мапятся на кэш строки плана, а не на sequence", () => {
    // Доска отдаёт количества из кэша задания, а ORDER BY идёт по кэшу строки
    // плана (`SectionPlanLine.cached_*`): подставлять `sequence` нельзя —
    // оператор кликнул «План», а строки переставились по номеру задания.
    expect(mapTaskSortFieldToApi("plannedQty")).toBe("planned_qty");
    expect(mapTaskSortFieldToApi("issuedQty")).toBe("issued_qty");
    expect(mapTaskSortFieldToApi("completedQty")).toBe("completed_qty");
    expect(mapTaskSortFieldToApi("transferredQty")).toBe("transferred_qty");
    expect(mapTaskSortFieldToApi("rejectedQty")).toBe("rejected_qty");
    expect(mapTaskSortFieldToApi("remainingQty")).toBe("remaining");
  });

  it("isServerSortField совпадает с наличием серверного поля", () => {
    for (const field of [
      "sequence",
      "productSku",
      "status",
      "dimensions",
      "plannedQty",
      "remainingQty",
    ] as const) {
      expect(isServerSortField(field)).toBe(mapTaskSortFieldToApi(field) !== undefined);
    }
  });
});

describe("buildBoardServerQueryParams", () => {
  it("уезжают ВСЕ выбранные серверные приоритеты, от старшего к младшему", () => {
    expect(
      buildParams([
        { field: "productSku", order: "asc" },
        { field: "issuedQty", order: "desc" },
        { field: "dimensions", order: "asc" },
      ]).sort,
    ).toBe("product_sku:asc,issued_qty:desc,dimensions:asc");
  });

  it("числовая колонка уезжает в строку сортировки, а не режется на клиенте", () => {
    expect(
      buildParams([
        { field: "plannedQty", order: "desc" },
        { field: "productSku", order: "asc" },
      ]).sort,
    ).toBe("planned_qty:desc,product_sku:asc");
  });

  it("без выбранных приоритетов сортировка не уезжает — действует дефолт сервера", () => {
    expect(buildParams([]).sort).toBeUndefined();
  });

  it("поиск и фильтры колонок остаются в своих параметрах", () => {
    const params = buildBoardServerQueryParams({
      search: "  арт-1  ",
      columnFilters: { dimensions: new Set(['{"length_mm":2700}']) },
      columnSearchQueries: { productSku: "АРТ" },
      sortConfigs: [{ field: "sequence", order: "asc" }],
    });
    expect(params).toEqual({
      search: "арт-1",
      product_sku: "АРТ",
      dimensions: '{"length_mm":2700}',
      sort: "sequence:asc",
    });
  });
});

describe("параметры фильтров колонок доски", () => {
  it("размер уезжает выбранным габаритом, а не подстрокой из поиска поповера", () => {
    // Поиск в поповере сужает только список значений; отправка подстроки
    // означала бы «фильтр по тексту подписи», которого у сервера нет.
    expect(
      buildBoardColumnApiParams(
        { dimensions: new Set(['{"length_mm":2700}']) },
        { dimensions: "2,7" },
      ),
    ).toEqual({ dimensions: '{"length_mm":2700}' });
  });

  it("поиск поповера без выбранного значения не уезжает вовсе", () => {
    expect(buildBoardColumnApiParams({}, { dimensions: "2,7" })).toEqual({});
  });

  it("колонка с фильтром уезжает под своим именем параметра без правки сборщика", () => {
    // Поле доски `productSku`, а параметр запроса — `product_sku`. Пока сборщик
    // брал поле руками, опечатка в имени параметра гасила фильтр молча.
    expect(buildBoardColumnApiParams({}, { productSku: "АРТ" })).toEqual({ product_sku: "АРТ" });
  });

  it("количества уезжают серверными параметрами, а статус остаётся клиентским", () => {
    // #547: фильтр количества сужает выборку на сервере. Клиентские колонки
    // доска по-прежнему фильтрует сама: значение «Готово» сервер параметром
    // `status` не понимает (там код статуса задания).
    expect(
      buildBoardColumnApiParams(
        {
          plannedQty: new Set(["12"]),
          completedQty: new Set(["5"]),
          status: new Set(["Готово"]),
        },
        {},
      ),
    ).toEqual({ planned_qty: 12, completed_qty: 5 });
  });

  it("остаток уезжает параметром `remaining`, а не клиентским предикатом", () => {
    expect(buildBoardColumnApiParams({ remainingQty: new Set(["4"]) }, {})).toEqual({
      remaining: 4,
    });
  });

  it("ни один ключ описания не выходит за пределы контракта запроса", () => {
    // Обёртка `buildBoardColumnApiParams` отдаёт ровно объявленные поля по
    // типу, и сверять с ней бесполезно: опечатку в `apiParam` поймал бы лишь
    // сборщик, отдающий ключи как есть. Количества объявили `paramKind`, поэтому
    // ключи собирает типизированный сборщик — значение колонки даём то, которое
    // он умеет привести.
    const all = buildTypedColumnApiParams<
      TaskSortField,
      SectionBoardQueryParams,
      TaskSortField,
      SectionBoardTask
    >(
      Object.fromEntries(
        boardColumns
          .filter((column) => column.filterField)
          .map((column) => [
            column.filterField,
            new Set([column.paramKind === "number" ? "1" : "значение"]),
          ]),
      ),
      {},
      boardColumns,
    );

    expect(Object.keys(all).sort()).toEqual([
      "completed_qty",
      "dimensions",
      "issued_qty",
      "planned_qty",
      "product_sku",
      "rejected_qty",
      "remaining",
      "transferred_qty",
    ]);
  });
});

describe("справочник колонки доски", () => {
  it("запрашивает до 1000 значений — один потолок с ручкой и попапером", () => {
    // D1: справочник не обрезается на 200, а показывает срез сверху и
    // предупреждает об обрезке строкой «показаны первые N из M».
    expect(BOARD_COLUMN_VALUES_LIMIT).toBe(1000);
    expect(
      buildBoardColumnValuesParams({
        column: "product_sku",
        filters: { date_from: undefined, date_to: undefined, status: undefined, search: undefined, product_sku: undefined, dimensions: undefined },
      }).limit,
    ).toBe(1000);
  });

  it("значения спрашиваются и для числовых колонок — они больше не страничные", () => {
    expect([...BOARD_SERVER_VALUE_FIELDS]).toEqual([
      "productSku",
      "dimensions",
      "plannedQty",
      "issuedQty",
      "completedQty",
      "rejectedQty",
      "transferredQty",
      "remainingQty",
    ]);
  });

  it("соседние фильтры, включая количества, сужают домен справочника", () => {
    // Свой фильтр колонки сервер отбрасывает сам: список не схлопывается к
    // выбранному значению. Остальные фильтры обязаны доехать — иначе
    // справочник обещал бы значения вне текущей выборки.
    expect(
      buildBoardColumnValuesParams({
        column: "issued_qty",
        filters: { issued_qty: 12, remaining: 4 },
      }),
    ).toMatchObject({ column: "issued_qty", issued_qty: 12, remaining: 4 });
  });
});
