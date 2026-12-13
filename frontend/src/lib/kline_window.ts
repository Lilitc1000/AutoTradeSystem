/** K 线图表窗口（性能约束）：图表只持有可视窗口，不装载全历史。
 *
 *  背景：详情页 store 单 key 可持有完整历史（1m 约 177k 根），旧实现把全部 bars
 *  映射成 KLineData 交给 klinecharts，并在每次 SSE 时全量重算指标/标记，hover/
 *  缩放/切周期被拖慢。
 *
 *  规则：
 *  - 初始装载尾部 `KLINE_WINDOW_BARS` 根；
 *  - 用户滚到最左时 klinecharts 通过 `getBars({type:"forward"})` 再取一页；
 *  - 详情页有 `loadOlder`（store 向后端分页）时，窗口最多扩到
 *    `KLINE_WINDOW_HISTORY_MAX`（覆盖全历史），且只有 store 返回 has_more=false 才停；
 *  - 无 `loadOlder`（回测/抽屉）沿用本地 `KLINE_WINDOW_MAX` 封顶，保持原行为；
 *  - 全历史仍留在 market store，早于窗口的成交标记不画（与旧行为一致：
 *    早于第一根 bar 的成交不吸附到图内）。
 *  - 回测/成交定位（focusTs）把窗口起点前移到目标之前，并留少量上下文；
 *    此时窗口不贴尾部，实时末根不写入该窗口（回测数据本就不实时）。
 */

import type { BarRow } from "../api/market";
import { barIndexAtOrBefore } from "./bar_lookup";

/** 初始窗口根数：覆盖常见缩放范围，又远低于 store 的全历史。 */
export const KLINE_WINDOW_BARS = 1000;
/** 向前分页一页的根数：无外部分页源（回测/抽屉）时本地切片用。 */
export const KLINE_WINDOW_PAGE = 500;
/** 无外部分页源时图表最多持有根数：超过后不再声明「还有更早数据」。 */
export const KLINE_WINDOW_MAX = 2000;
/** 有外部分页源（详情页 `loadOlder`）时窗口允许的最大根数：覆盖 1m 全历史
 *  （rb 约 177k），仅作失控保护；正常停止条件是后端 `has_more=false`。 */
export const KLINE_WINDOW_HISTORY_MAX = 300_000;
/** 外部分页一页的根数：与 `market.loadOlderBars` 默认 limit 对齐。 */
export const KLINE_WINDOW_HISTORY_PAGE = 2000;
/** focus 定位时窗口首根在 focus 之前预留的根数（看上下文/成交所在 bar）。 */
const FOCUS_LEAD_BARS = 200;


/** 成交/K 线定位的时间：转成后端 bars 契约要求的本地 naive 时间。
 *
 *  API 的 `around` 会按 bar 序号把目标居中，不能再用“成交次日”这种时间偏移：
 *  周期越大，2000 根覆盖的时间越长，目标会被压到页尾，成交后 K 线几乎不可见；
 *  午休/隔夜/周末也会放大误差。返回 null 时调用方回退到无锚点请求。
 */
export function focusAround(focusTs: string): string | null {
  const parsed = Date.parse(focusTs);
  if (!Number.isFinite(parsed)) return null;
  const date = new Date(parsed);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export interface BarWindow {
  /** 窗口首根在源数组中的索引。 */
  start: number;
  /** 窗口尾后一位索引（不含）。 */
  end: number;
  bars: BarRow[];
}

function _clamp(value: number, length: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.min(Math.max(Math.trunc(value), 0), length);
}

/** 取 [start, end) 的窗口（浅切片：元素仍引用源数组，不复制 bar 对象）。 */
export function barWindow(bars: readonly BarRow[], start: number, end: number): BarWindow {
  const safeStart = _clamp(start, bars.length);
  const safeEnd = Math.max(safeStart, _clamp(end, bars.length));
  return { start: safeStart, end: safeEnd, bars: bars.slice(safeStart, safeEnd) as BarRow[] };
}

/** 尾部窗口（常规详情页：最新数据 + 前 N 根）。 */
export function tailBarWindow(bars: readonly BarRow[], size = KLINE_WINDOW_BARS): BarWindow {
  const count = Math.max(0, Math.trunc(size));
  return barWindow(bars, Math.max(0, bars.length - count), bars.length);
}

/** focus 定位窗口：目标在尾部窗口内时直接用尾部窗口；更早时前移到目标附近。
 *  始终不超过 `size` 根，避免一次定位又把全历史拉回图表。 */
export function focusBarWindow(
  bars: readonly BarRow[],
  focusTs: number | null,
  size = KLINE_WINDOW_BARS,
): BarWindow {
  if (focusTs === null || !Number.isFinite(focusTs)) return tailBarWindow(bars, size);
  const index = barIndexAtOrBefore(bars, focusTs);
  if (index < 0) return tailBarWindow(bars, size);
  const count = Math.max(1, Math.trunc(size));
  const tailStart = Math.max(0, bars.length - count);
  if (index >= tailStart) return barWindow(bars, tailStart, bars.length);
  const start = Math.max(0, Math.min(index - FOCUS_LEAD_BARS, bars.length - count));
  return barWindow(bars, start, start + count);
}

/** 向前（更早）扩一页；start 是当前窗口首根在源数组中的索引。 */
export function olderBarWindow(
  bars: readonly BarRow[],
  start: number,
  page = KLINE_WINDOW_PAGE,
): BarWindow {
  const end = _clamp(start, bars.length);
  const nextStart = Math.max(0, end - Math.max(0, Math.trunc(page)));
  return barWindow(bars, nextStart, end);
}
