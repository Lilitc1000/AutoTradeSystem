/** bar 时间定位（K 线窗口分页 / 成交标记对齐共用）：纯函数，单测直接覆盖。
 *
 *  bars 约定按 ts 升序；非法 ts 视为「更早」，不参与命中判断，
 *  与旧实现的线性扫描语义一致（非法时间不会被选中）。
 */

export interface TimedBar {
  ts: string;
}

function _tsMs(value: string): number {
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : Number.NEGATIVE_INFINITY;
}

/** 最后一个 `ts <= targetMs` 的根索引；目标早于全部（或无有效根）返回 -1。
 *  二分查找：20k 根历史下成交标记无需逐根扫描。 */
export function barIndexAtOrBefore(bars: readonly TimedBar[], targetMs: number): number {
  if (!Number.isFinite(targetMs) || bars.length === 0) return -1;
  let low = 0;
  let high = bars.length - 1;
  let hit = -1;
  while (low <= high) {
    const mid = (low + high) >> 1;
    if (_tsMs(bars[mid].ts) <= targetMs) {
      hit = mid;
      low = mid + 1;
    } else {
      high = mid - 1;
    }
  }
  return hit;
}
