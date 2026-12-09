import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { DailyPlanSummary } from "@/shared/api/shopfloor";
import { DailyPlansPanel } from "./DailyPlansPanel";

function makePlan(overrides: Partial<DailyPlanSummary> = {}): DailyPlanSummary {
  return {
    id: 1,
    section_id: 7,
    plan_date: "2026-09-26",
    created_at: "2026-09-26T08:00:00",
    created_by: 3,
    item_count: 4,
    progress_percent: 50,
    is_closed: false,
    ...overrides,
  };
}

/** count планов одной даты: план №k создан на k-й минуте после 08:00. */
function planSeries(count: number, planDate = "2026-09-26"): DailyPlanSummary[] {
  return Array.from({ length: count }, (_, index) =>
    makePlan({
      id: index + 1,
      plan_date: planDate,
      created_at: `${planDate}T08:${String(index).padStart(2, "0")}:00`,
    }),
  );
}

/** Порядок бэкенда: `plan_date DESC, created_at DESC` — свежие сверху. */
function backendOrder(plans: DailyPlanSummary[]): DailyPlanSummary[] {
  return [...plans].reverse();
}

/**
 * Заголовки видимых карточек: «План №N · дд.мм.гггг» у даты с несколькими
 * планами и просто «дд.мм.гггг» у единственного плана даты. Читаем по
 * `data-testid`, а не по порядку узлов: у карточки несколько `span`.
 */
function visibleTitles(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll('[data-testid="plan-title"]')).map(
    (node) => node.textContent ?? "",
  );
}

function renderPanel(plans: DailyPlanSummary[], selectedPlanIds: number[] = []) {
  return render(
    <DailyPlansPanel
      plans={plans}
      selectedPlanIds={new Set(selectedPlanIds)}
      onSelectPlan={vi.fn()}
      onTogglePlan={vi.fn()}
      onClearPlans={vi.fn()}
    />,
  );
}

function search(value: string): void {
  fireEvent.change(screen.getByLabelText("Поиск дневных планов"), { target: { value } });
}

describe("DailyPlansPanel: выбор не переставляет список", () => {
  it("порядок карточек не меняется, выбранная помечается на месте", () => {
    const plans = backendOrder(planSeries(3));
    const { container, rerender } = render(
      <DailyPlansPanel
        plans={plans}
        selectedPlanIds={new Set()}
        onSelectPlan={vi.fn()}
        onTogglePlan={vi.fn()}
        onClearPlans={vi.fn()}
      />,
    );
    const before = visibleTitles(container);
    expect(before).toEqual([3, 2, 1].map((n) => `План №${n} · 26.09.2026`));

    rerender(
      <DailyPlansPanel
        plans={plans}
        selectedPlanIds={new Set([1])}
        onSelectPlan={vi.fn()}
        onTogglePlan={vi.fn()}
        onClearPlans={vi.fn()}
      />,
    );

    expect(visibleTitles(container), "выбор не переставляет карточки").toEqual(before);
    expect(container.textContent, "выбранная помечена на месте").toContain("· выбрано");
    expect(container.textContent, "ярлык собран в полосе «Выбрано»").toContain("Выбрано (1)");
  });

  it("крестик ярлыка снимает выбор именно с этого плана", () => {
    const onTogglePlan = vi.fn();
    // Ярлыки идут в порядке дат: id 2, затем id 1.
    render(
      <DailyPlansPanel
        plans={backendOrder(planSeries(3))}
        selectedPlanIds={new Set([1, 2])}
        onSelectPlan={vi.fn()}
        onTogglePlan={onTogglePlan}
        onClearPlans={vi.fn()}
      />,
    );

    expect(screen.getByText("Выбрано (2)")).toBeTruthy();
    const undoChips = screen.getAllByRole("button", { name: "Убрать план из выбранных" });
    expect(undoChips).toHaveLength(2);

    fireEvent.click(undoChips[0]);

    expect(onTogglePlan).toHaveBeenCalledTimes(1);
    expect(onTogglePlan).toHaveBeenCalledWith(2);
  });

  it("поиск отсеивает карточку выбранного плана, но ярлык остаётся", () => {
    // Доска показывает задания выбранного плана и при отсеянной поиском
    // карточке — ярлык в полосе это и обеспечивает.
    const { container } = renderPanel(
      [
        makePlan({ id: 1, plan_date: "2026-10-15", created_at: "2026-10-15T08:00:00" }),
        makePlan({ id: 2, plan_date: "2026-10-26", created_at: "2026-10-26T08:00:00" }),
      ],
      [1],
    );
    search("26");

    expect(visibleTitles(container)).toEqual(["26.10.2026"]);
    expect(container.textContent).toContain("Выбрано (1)");
    expect(container.textContent, "ярлык отсеянного выбранного плана на месте").toContain(
      "15.10.2026",
    );
  });

  it("«Все задания участка» и ✕ очищают выбор целиком", () => {
    const onClearPlans = vi.fn();
    render(
      <DailyPlansPanel
        plans={backendOrder(planSeries(3))}
        selectedPlanIds={new Set([1])}
        onSelectPlan={vi.fn()}
        onTogglePlan={vi.fn()}
        onClearPlans={onClearPlans}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Все задания участка" }));
    expect(onClearPlans).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Выключить все планы" }));
    expect(onClearPlans).toHaveBeenCalledTimes(2);
  });

  it("клик по чекбоксу карточки сообщает id именно этой карточки", () => {
    const onTogglePlan = vi.fn();
    const plans = backendOrder(planSeries(3));
    const { container } = render(
      <DailyPlansPanel
        plans={plans}
        selectedPlanIds={new Set()}
        onSelectPlan={vi.fn()}
        onTogglePlan={onTogglePlan}
        onClearPlans={vi.fn()}
      />,
    );

    // Первая в выдаче карточка — самый свежий план, id 3.
    expect(visibleTitles(container)[0]).toBe("План №3 · 26.09.2026");
    fireEvent.click(container.querySelectorAll('[role="checkbox"]')[0]);

    expect(onTogglePlan).toHaveBeenCalledTimes(1);
    expect(onTogglePlan).toHaveBeenCalledWith(3);
  });
});

describe("DailyPlansPanel: подпись плана", () => {
  it("номер печатается, только когда планов на дату больше одного", () => {
    const { container } = renderPanel(
      [
        makePlan({ id: 3, plan_date: "2026-10-27", created_at: "2026-10-27T08:00:00" }),
        makePlan({ id: 2, plan_date: "2026-10-26", created_at: "2026-10-26T09:00:00" }),
        makePlan({ id: 1, plan_date: "2026-10-26", created_at: "2026-10-26T08:00:00" }),
      ],
      [3],
    );

    // Порядок бэкенда: 27.10, затем 26.10 (свежий сверху).
    expect(visibleTitles(container)).toEqual([
      "27.10.2026",
      "План №2 · 26.10.2026",
      "План №1 · 26.10.2026",
    ]);
    // Ярлык выбранного плана подчиняется тому же правилу, что и карточка.
    const chip = screen.getByRole("button", { name: "Убрать план из выбранных" })
      .parentElement?.textContent;
    expect(chip).toContain("27.10.2026");
    expect(chip, "у одиночного плана даты номера нет и в ярлыке").not.toContain("План №");
  });
});

describe("DailyPlansPanel: завершённые планы", () => {
  const plans = [
    makePlan({ id: 2, plan_date: "2026-09-27", created_at: "2026-09-27T08:00:00" }),
    makePlan({
      id: 1,
      plan_date: "2026-09-26",
      created_at: "2026-09-26T08:00:00",
      progress_percent: 100,
      is_closed: true,
    }),
  ];

  it("по умолчанию показывает только открытые, закрытый — в свёрнутом блоке", () => {
    const { container } = renderPanel(plans);

    expect(visibleTitles(container)).toEqual(["27.09.2026"]);
    expect(container.querySelectorAll("[data-plan-select]")).toHaveLength(1);
    expect(screen.getByRole("button", { name: /Завершённые \(1\)/ })).toBeTruthy();
  });

  it("блок раскрывается и показывает закрытый план", () => {
    const { container } = renderPanel(plans);
    fireEvent.click(screen.getByRole("button", { name: /Завершённые \(1\)/ }));

    expect(visibleTitles(container)).toEqual(["27.09.2026", "26.09.2026"]);
  });

  it("поиск по дате находит закрытый план, не требуя раскрытия блока", () => {
    const { container } = renderPanel(plans);
    search("26");

    expect(visibleTitles(container)).toEqual(["26.09.2026"]);
    expect(screen.queryByRole("button", { name: /Завершённые/ })).toBeNull();
  });

  it("пустой план открыт и остаётся в списке", () => {
    const { container } = renderPanel([
      makePlan({ id: 5, item_count: 0, progress_percent: 0 }),
    ]);

    expect(visibleTitles(container)).toEqual(["26.09.2026"]);
    expect(screen.queryByRole("button", { name: /Завершённые/ })).toBeNull();
  });

  it("выбранный закрытый план виден ярлыком «Выбрано»", () => {
    const { container } = renderPanel(plans, [1]);

    expect(container.textContent).toContain("Выбрано (1)");
    const chip = screen.getByRole("button", { name: "Убрать план из выбранных" })
      .parentElement?.textContent;
    expect(chip).toContain("26.09.2026");
  });

  it("раскрытые «Завершённые» тоже подчиняются потолку и своей кнопке", () => {
    const closed = planSeries(10).map((plan) => ({ ...plan, is_closed: true }));
    renderPanel(closed);

    fireEvent.click(screen.getByRole("button", { name: /Завершённые \(10\)/ }));
    expect(screen.getAllByTestId("plan-title")).toHaveLength(8);

    fireEvent.click(screen.getByRole("button", { name: "Показать ещё завершённые" }));
    expect(screen.getAllByTestId("plan-title")).toHaveLength(10);
    expect(screen.queryByRole("button", { name: "Показать ещё завершённые" })).toBeNull();
  });
});

describe("DailyPlansPanel: потолок и «Показать ещё»", () => {
  it("без поиска показывает 8 из 12, раскрытие показывает остаток с настоящими номерами", () => {
    const { container } = renderPanel(backendOrder(planSeries(12)));

    expect(visibleTitles(container)).toEqual(
      [12, 11, 10, 9, 8, 7, 6, 5].map((n) => `План №${n} · 26.09.2026`),
    );
    const showMore = screen.getByRole("button", { name: "Показать ещё" });
    fireEvent.click(showMore);

    expect(visibleTitles(container)).toEqual(
      Array.from({ length: 12 }, (_, index) => `План №${12 - index} · 26.09.2026`),
    );
    expect(screen.queryByRole("button", { name: "Показать ещё" })).toBeNull();
  });

  it("восемь планов помещаются в панель целиком, без «Показать ещё»", () => {
    const { container } = renderPanel(backendOrder(planSeries(8)));

    // Потолок выведен из высоты панели: восемь карточек — это ровно то, что
    // влезает вместе с заголовком, поиском и кнопкой. Девятый план уже
    // требовал бы прокрутки внутри списка.
    expect(visibleTitles(container)).toHaveLength(8);
    expect(screen.queryByRole("button", { name: "Показать ещё" })).toBeNull();
  });


  it("кнопки нет, когда все планы помещаются в потолок", () => {
    renderPanel(backendOrder(planSeries(4)));

    expect(screen.queryByRole("button", { name: "Показать ещё" })).toBeNull();
  });

  it("поиск возвращает к потолку 20, а его сброс — к 8", () => {
    const { container } = renderPanel(backendOrder(planSeries(25)));
    expect(visibleTitles(container)).toHaveLength(8);

    fireEvent.click(screen.getByRole("button", { name: "Показать ещё" }));
    expect(visibleTitles(container)).toHaveLength(25);
    expect(screen.queryByRole("button", { name: "Показать ещё" })).toBeNull();

    search("09");
    expect(visibleTitles(container)).toHaveLength(20);
    expect(screen.getByRole("button", { name: "Показать ещё" })).toBeTruthy();

    search("");
    expect(visibleTitles(container)).toHaveLength(8);
  });

  it("выбранный план за потолком виден ярлыком, а не карточкой", () => {
    const { container } = renderPanel(backendOrder(planSeries(25)), [1]);
    const text = container.textContent ?? "";

    expect(text).toContain("Выбрано (1)");
    expect(text, "ярлык выбранного плана на месте").toContain("План №1 · 26.09.2026");
    expect(visibleTitles(container)).toHaveLength(8);
    expect(visibleTitles(container), "карточка не вытесняет соседей наверх").not.toContain(
      "План №1 · 26.09.2026",
    );
  });
});

describe("DailyPlansPanel: создание плана", () => {
  it("«Создать план» снимает фильтр выбранных планов", () => {
    const onClearPlans = vi.fn();
    render(
      <DailyPlansPanel
        plans={backendOrder(planSeries(3))}
        selectedPlanIds={new Set([1])}
        onSelectPlan={vi.fn()}
        onTogglePlan={vi.fn()}
        onClearPlans={onClearPlans}
        onCreatePlan={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Создать план" }));

    // Иначе доска осталась бы на составе прежнего плана, а кандидатов нового
    // не показала: режим создания выбирает задания участка.
    expect(onClearPlans).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("textbox", { name: "Дата плана" })).toBeTruthy();
  });
});
