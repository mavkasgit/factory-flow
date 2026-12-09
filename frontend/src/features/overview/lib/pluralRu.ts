/**
 * Русское склонение после числа: 1 план, 2 плана, 5 планов, 11 планов, 21 план.
 * Операторские подписи не должны печатать «2 открытых планов» — форма выбирается
 * по правилу, а не по одной строке на все числа.
 */
export function pluralRu(count: number, one: string, few: string, many: string): string {
  const absolute = Math.abs(count);
  const mod10 = absolute % 10;
  const mod100 = absolute % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}
