/** 单测共享时间构造：固定年份的本地时间戳（交易时段测试用）。
 *
 *  仅用于单元测试的本地时间语义；E2E 的 ISO 字符串 helper 在
 *  `tests/e2e/e2e_helpers.ts`，两者语义不同，不合并。
 */
export function localTs(
  month: number,
  day: number,
  hour: number,
  minute: number,
  second = 0,
): number {
  return new Date(2026, month - 1, day, hour, minute, second).getTime();
}
