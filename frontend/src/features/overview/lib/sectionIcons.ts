import { Anvil, BetweenHorizontalStart, Drill, Factory, Fan, FlaskConical, Package, SprayCan } from "lucide-react";
import type { ComponentType, CSSProperties } from "react";

type SectionIconComponent = ComponentType<{ className?: string; style?: CSSProperties }>;

/**
 * Иконки производственных участков — явная карта, а не `renderIcon` из
 * `shared/ui/EntityDialog`: тот импортирует `* as L from "lucide-react"`, и на
 * первом экране (страница остаётся в начальном пакете) это утащило бы всю
 * библиотеку. Неизвестное имя — нейтральный `Factory`.
 */
const SECTION_ICONS: Record<string, SectionIconComponent> = {
  Drill,
  Anvil,
  SprayCan,
  FlaskConical,
  BetweenHorizontalStart,
  Fan,
  Package,
};

export function sectionIcon(name: string | null): SectionIconComponent {
  return (name ? SECTION_ICONS[name] : null) ?? Factory;
}
