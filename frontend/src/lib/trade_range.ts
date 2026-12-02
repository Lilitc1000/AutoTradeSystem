/** 成交时间筛选范围（R-26）：本地自然日边界 → 带时区 UTC ISO。
 *
 *  背景：后端 `_trade_time_bound` 对无时区 ISO 按 UTC 解释；若前端发送
 *  `YYYY-MM-DDTHH:mm:ss`（本地 CST 自然日），CST 00:00–08:00 的成交会被当成
 *  UTC 前一天/当天而漏掉，默认「今日」整体偏移 8 小时。
 *
 *  口径：起止仍按浏览器本地自然日计算（00:00:00.000–23:59:59.999），
 *  序列化统一用 `toISOString()`（UTC、带 Z），由后端按 UTC 比较。
 */

/** 本地「今天」的自然日边界（毫秒时间戳，闭区间）。 */
export function todayLocalRange(now: Date = new Date()): [number, number] {
  const year = now.getFullYear();
  const month = now.getMonth();
  const date = now.getDate();
  const start = new Date(year, month, date, 0, 0, 0, 0).getTime();
  const end = new Date(year, month, date, 23, 59, 59, 999).getTime();
  return [start, end];
}

/** 时间戳 → 本地自然日 key（年月日）；非法时间返回 null。 */
function _localDayKey(value: number): string | null {
  if (!Number.isFinite(value)) return null;
  const date = new Date(value);
  return `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`;
}

/**
 * 两个日期范围是否指向同一组「本地自然日」（起止顺序不限）。
 *
 * 用途：工作台常驻跨午夜后判断用户是否仍停留在上一个默认「今日」区间，
 * 从而只在未自定义时自动滚到新的当天，不覆盖用户手选区间。
 * null 与 null 视为相同；一边为空返回 false；任一值非法返回 false。
 */
export function isSameRange(
  a: [number, number] | null | undefined,
  b: [number, number] | null | undefined,
): boolean {
  if (a == null && b == null) return true;
  if (a == null || b == null) return false;
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== 2 || b.length !== 2) return false;
  if (!a.every((value) => Number.isFinite(value)) || !b.every((value) => Number.isFinite(value))) {
    return false;
  }
  const dayA = [Math.min(...a), Math.max(...a)].map(_localDayKey);
  const dayB = [Math.min(...b), Math.max(...b)].map(_localDayKey);
  return dayA[0] === dayB[0] && dayA[1] === dayB[1];
}

/**
 * 选择的日期范围（任意两个本地日时间戳，顺序不限）→ 本地自然日起止的 UTC ISO。
 * 无效/空范围回退 `fallback`；返回 null 表示起止非法（调用方拦截，不发请求）。
 */
export function tradeRangeIso(
  range: [number, number] | null,
  fallback: [number, number],
): { start: string; end: string } | null {
  const source = range ?? fallback;
  if (!Array.isArray(source) || source.length !== 2) return null;
  if (!source.every((value) => Number.isFinite(value))) return null;
  const lo = Math.min(...source);
  const hi = Math.max(...source);
  const loDate = new Date(lo);
  const hiDate = new Date(hi);
  const start = new Date(
    loDate.getFullYear(),
    loDate.getMonth(),
    loDate.getDate(),
    0,
    0,
    0,
    0,
  ).toISOString();
  const end = new Date(
    hiDate.getFullYear(),
    hiDate.getMonth(),
    hiDate.getDate(),
    23,
    59,
    59,
    999,
  ).toISOString();
  return start > end ? null : { start, end };
}
