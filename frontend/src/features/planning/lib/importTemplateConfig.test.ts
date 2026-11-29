import { describe, expect, it } from "vitest";
import {
  getImportTemplateConfig,
  type ImportTemplateConfigSource,
} from "./importTemplateConfig";

/** Шаблон с произвольным (в т.ч. битым) column_mapping. */
function template(columnMapping: unknown): ImportTemplateConfigSource {
  return { column_mapping: columnMapping as ImportTemplateConfigSource["column_mapping"] };
}

describe("getImportTemplateConfig", () => {
  it("читает выключенные подвесы из _config шаблона «План ламинации»", () => {
    const config = getImportTemplateConfig(
      template({
        sku: { column: "A", header: "Артикул" },
        _config: { default_normalize_hanger: false, show_hanger_toggle: false },
      }),
    );

    expect(config).toEqual({ defaultNormalizeHanger: false, showHangerToggle: false });
  });

  it("оставляет подвесы включёнными для «Упаковочной карты РП» без _config", () => {
    const config = getImportTemplateConfig(
      template({
        sku: { column: "A", header: "Артикул" },
        quantity: { column: "B", header: "Кол-во" },
      }),
    );

    expect(config).toEqual({ defaultNormalizeHanger: true, showHangerToggle: true });
  });

  it("оставляет подвесы включёнными для «Плана подготовительного участка» без _config", () => {
    const config = getImportTemplateConfig(
      template({
        sku: { column: "A", header: "Артикул" },
        operation: { column: "D", header: "Операция" },
      }),
    );

    expect(config).toEqual({ defaultNormalizeHanger: true, showHangerToggle: true });
  });

  it("возвращает дефолты true/true без шаблона и без column_mapping", () => {
    expect(getImportTemplateConfig(null)).toEqual({
      defaultNormalizeHanger: true,
      showHangerToggle: true,
    });
    expect(getImportTemplateConfig(undefined)).toEqual({
      defaultNormalizeHanger: true,
      showHangerToggle: true,
    });
    expect(getImportTemplateConfig({})).toEqual({
      defaultNormalizeHanger: true,
      showHangerToggle: true,
    });
  });

  it.each([
    ["строкой", "off"],
    ["массивом", []],
    ["null", null],
    ["числом", 42],
  ])("не роняет резолвер, когда _config пришёл %s", (_label, brokenConfig) => {
    const config = getImportTemplateConfig(template({ sku: "A", _config: brokenConfig }));

    expect(config).toEqual({ defaultNormalizeHanger: true, showHangerToggle: true });
  });

  it("берёт дефолт только по отсутствующему полю частичного _config", () => {
    const config = getImportTemplateConfig(
      template({ _config: { default_normalize_hanger: false } }),
    );

    expect(config).toEqual({ defaultNormalizeHanger: false, showHangerToggle: true });
  });

  it("игнорирует не-булевы значения полей _config", () => {
    const config = getImportTemplateConfig(
      template({ _config: { default_normalize_hanger: "false", show_hanger_toggle: 0 } }),
    );

    expect(config).toEqual({ defaultNormalizeHanger: true, showHangerToggle: true });
  });

  it("читает скрытый тумблер отдельно от дефолта округления", () => {
    const config = getImportTemplateConfig(
      template({ _config: { show_hanger_toggle: false } }),
    );

    expect(config).toEqual({ defaultNormalizeHanger: true, showHangerToggle: false });
  });
});
