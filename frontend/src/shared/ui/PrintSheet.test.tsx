/**
 * Лист печати: окно гасит своё центрирование, и делает это всеми четырьмя
 * свойствами сразу.
 *
 * Tailwind 4 центрует окно отдельным свойством `translate` (`translate-x`,
 * `translate-y`), а не через `transform`. Правило печати с одним
 * `transform: none` не снимало его: на печати окно уезжало на половину своей
 * ширины и высоты — в левый верхний угол, и от листа был виден только край
 * таблицы. Проверять геометрию в браузере дорого, а сломать легко: строка
 * `translate: none` читается как дубль к `transform: none`, и её удаление
 * молча возвращает баг. Поэтому сброс пинбуется здесь.
 *
 * Значения CSS-переменных не проверяются: колонтитул и `@page` — отдельная
 * механика, её правит печать в живом Chromium.
 */

import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { PrintStyles } from "./PrintSheet";

function printAreaRule(): Map<string, string> {
  const { container } = render(<PrintStyles footerPrefix="План участка" />);
  const css = container.querySelector("style")?.textContent ?? "";
  // Именно сама карточка окна: `.print-area > *` и `.print-area, .print-area *`
  // в ту же выборку не попадают — после имени идёт объявление, а не потомок.
  const match = /\.print-area\s*\{([^}]*)\}/.exec(css);
  if (!match) throw new Error("в правилах печати нет `.print-area`");

  const declarations = new Map<string, string>();
  for (const part of match[1].split(";")) {
    const colon = part.indexOf(":");
    if (colon === -1) continue;
    declarations.set(part.slice(0, colon).trim(), part.slice(colon + 1).trim());
  }
  return declarations;
}

describe("PrintStyles", () => {
  it("снимает центрирование окна всеми свойствами, которыми его задаёт Tailwind", () => {
    const rule = printAreaRule();

    // `translate` — то, чем Tailwind 4 ставит окно по центру; без него
    // остальные три ничего не решают.
    expect(rule.get("translate")).toBe("none !important");
    expect(rule.get("transform")).toBe("none !important");
    expect(rule.get("rotate")).toBe("none !important");
    expect(rule.get("scale")).toBe("none !important");
  });

  it("на печати окно становится обычным блоком без своей рамки и прокрутки", () => {
    const rule = printAreaRule();

    expect(rule.get("position")).toBe("static !important");
    expect(rule.get("overflow")).toBe("visible !important");
    expect(rule.get("padding")).toBe("0 !important");
  });
});
