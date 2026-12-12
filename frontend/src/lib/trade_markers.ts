/** 成交流水 → K 线买卖点（S-07）：纯函数，组件/页面复用，单测直接覆盖。
 *
 *  关键约束：
 *  - 标记必须落在**当前周期的 bar** 上：成交时间对齐到「不晚于成交时间的最后一根
 *    bar」，而不是自然时间桶（夜盘/日线切换时自然桶会吸附到错误 bar）；
 *  - 只显示当前图已加载时间范围内的成交：早于第一根 bar 的成交不画（不能吸附到
 *    图外/第一根冒充）；
 *  - 品种过滤在前端完成（C06 只有 contract 过滤，换月后同一品种有多个合约）。
 */

import { barIndexAtOrBefore } from "./bar_lookup";
import type { RollEvent } from "../api/market";

/** 图表标记通用结构（KLineChart props/emit 与回测/成交标记共用）。 */
export interface ChartMarker {
  ts: string;
  price: number | string;
  side: string;
  offset: string;
  label?: string;
  contract?: string;
  pnl?: string | null;
  reason?: string | null;
  /** 成交 DB 主键；仅 S-07 成交标记需要（回测/换月标记不传）。 */
  trade_pk?: number;
  /** R-26 抽屉聚合：同一 bar 的成交笔数与全部主键（默认不聚合时不设置）。 */
  count?: number;
  trade_pks?: number[];
  /** 聚合标记的稳定 key（同一 bar 多笔成交共用一个热区）。 */
  marker_key?: string;
}

export interface TradeMarkerBar {
  ts: string;
}

export interface TradeMarkerSource {
  id: number;
  ts: string;
  price: string | number;
  symbol?: string | null;
  contract?: string | null;
  direction?: string | null;
  offset?: string | null;
  pnl?: string | null;
}

export interface TradeMarkerData {
  /** 对齐到当前周期 bar 的时间戳（ISO）。 */
  ts: string;
  price: number;
  /** 报单方向（LONG/SHORT）；颜色由 offset+direction 决定。 */
  side: string;
  offset: string;
  /** K 线标记文字：买/卖/平多/平空/平仓/换。 */
  label: string;
  contract: string;
  pnl: string | null;
  reason: string;
  /** DB 主键：点击标记打开成交详情（C06b）。 */
  trade_pk: number;
  /** R-26 聚合：同 bar 成交笔数与全部主键（非聚合时为空）。 */
  count?: number;
  trade_pks?: number[];
  marker_key?: string;
}

export type TradeMarkerTone = "up" | "down" | "flat" | "roll";

function _time(value: string): number {
  const ts = Date.parse(value);
  return Number.isFinite(ts) ? ts : NaN;
}

/** 成交时间 → 当前周期 bar 时间（正序 bars；找不到返回 null）。
 *  晚于最后一根（盘中实时成交）归到最后一根。
 *  二分查找：20k 根历史 × 数百成交时不再逐根扫描（K 线卡顿优化）。 */
export function alignTradeTsToBar(
  bars: TradeMarkerBar[],
  tradeTs: string,
): string | null {
  if (bars.length === 0) return null;
  const target = _time(tradeTs);
  if (!Number.isFinite(target)) return null;
  const index = barIndexAtOrBefore(bars, target);
  // 目标早于第一根：不画（不能吸附到图外冒充）。
  return index < 0 ? null : bars[index].ts;
}

/** 成交时间 → 视窗定位 bar：早于第一根时取最近的第一根（只用于视窗定位，
 *  不用于画标记——标记仍用 `alignTradeTsToBar`，避免把范围外成交钉在图内冒充）。
 *  晚于最后一根归最后一根；空 bars / 非法时间返回 null。 */
export function locateTradeBar(
  bars: TradeMarkerBar[],
  tradeTs: string,
): string | null {
  if (bars.length === 0) return null;
  const target = _time(tradeTs);
  if (!Number.isFinite(target)) return null;
  const first = _time(bars[0].ts);
  if (Number.isFinite(first) && target < first) return bars[0].ts;
  return alignTradeTsToBar(bars, tradeTs);
}

/** 开平/方向 → 标记文字；平多=卖出平多（direction=SHORT），平空=买入平空。 */
export function tradeMarkerLabel(direction: string | null | undefined, offset: string | null | undefined): string {
  const isClose = offset === "CLOSE" || offset === "CLOSE_TODAY" || offset === "CLOSE_YESTERDAY";
  if (isClose) {
    if (direction === "SHORT") return "平多";
    if (direction === "LONG") return "平空";
    return "平仓";
  }
  if (offset === "OPEN") {
    if (direction === "LONG") return "买";
    if (direction === "SHORT") return "卖";
    return "开仓";
  }
  return "换";
}

/** 标记色：买红、卖绿、平灰、换月橙（V21）。 */
export function tradeMarkerTone(
  direction: string | null | undefined,
  offset: string | null | undefined,
): TradeMarkerTone {
  const isClose = offset === "CLOSE" || offset === "CLOSE_TODAY" || offset === "CLOSE_YESTERDAY";
  if (isClose) return "flat";
  if (offset === "OPEN") {
    if (direction === "LONG") return "up";
    if (direction === "SHORT") return "down";
  }
  return "roll";
}

export interface BuildTradeMarkersOptions {
  /** R-26：同 `(contract, bar_ts)` 聚合为一个标记；默认关闭。
   *  只用于工作台 K 线抽屉，`SymbolView`/回测维持逐笔标记，避免行为回归。 */
  aggregate?: boolean;
}

interface TradeMarkerRaw extends TradeMarkerData {
  _barKey: string;
}

/** 成交列表 → 当前品种/当前周期的标记（按成交时间正序）。 */
export function buildTradeMarkers(
  bars: TradeMarkerBar[],
  trades: TradeMarkerSource[],
  symbol: string,
  options: BuildTradeMarkersOptions = {},
): TradeMarkerData[] {
  const raw: TradeMarkerRaw[] = [];
  for (const trade of trades) {
    if (trade.symbol !== symbol) continue;
    // 空串会被 Number 变 0，必须先显式排除（成交价不可能为 0）
    if (trade.price === null || trade.price === undefined || trade.price === "") continue;
    const price = Number(trade.price);
    if (!Number.isFinite(price) || price <= 0) continue;
    const ts = alignTradeTsToBar(bars, trade.ts);
    if (ts === null) continue;
    const offset = String(trade.offset ?? "");
    const direction = String(trade.direction ?? "");
    const label = tradeMarkerLabel(direction, offset);
    const contract = String(trade.contract ?? "");
    raw.push({
      ts,
      price,
      side: direction,
      offset,
      label,
      contract,
      pnl: trade.pnl ?? null,
      reason: offset.startsWith("CLOSE") ? "平仓" : offset === "OPEN" ? "开仓" : "换月",
      trade_pk: trade.id,
      _barKey: `${contract}|${ts}`,
    });
  }
  const byTime = (a: TradeMarkerData, b: TradeMarkerData) =>
    (_time(a.ts) || 0) - (_time(b.ts) || 0) || a.trade_pk - b.trade_pk;
  if (!options.aggregate) {
    return raw
      .map(({ _barKey, ...marker }) => {
        void _barKey;
        return marker;
      })
      .sort(byTime);
  }
  const groups = new Map<string, TradeMarkerRaw[]>();
  for (const marker of raw) {
    const list = groups.get(marker._barKey) ?? [];
    list.push(marker);
    groups.set(marker._barKey, list);
  }
  const aggregated: TradeMarkerData[] = [];
  for (const [barKey, legs] of groups) {
    legs.sort((a, b) => a.trade_pk - b.trade_pk);
    const first = legs[0];
    aggregated.push({
      ts: first.ts,
      price: first.price,
      side: first.side,
      offset: first.offset,
      label: legs.length > 1 ? `${first.label}×${legs.length}` : first.label,
      contract: first.contract,
      pnl: legs.length > 1 ? null : first.pnl,
      reason: first.reason,
      trade_pk: first.trade_pk,
      count: legs.length,
      trade_pks: legs.map((leg) => leg.trade_pk),
      marker_key: `agg:${barKey}`,
    });
  }
  return aggregated.sort(byTime);
}

/** B-5：换月事件源直接复用 API 契约类型，避免前端维护第二份结构。
 *  这里用 Pick 只声明 buildRollMarkers 真正读取的字段。 */
export type RollEventSource = Pick<
  RollEvent,
  "ts" | "old_contract" | "new_contract" | "old_price" | "new_price" | "source" | "verified"
>;

function _price(value: number | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  return Number.isFinite(value) && value > 0 ? value : null;
}

/** 换月事件 → 当前周期 bar 上的橙色标记（只展示，不可点击）。
 *
 *  口径与成交标记一致：
 *  - 换月时间对齐到「不晚于事件的最后一根 bar」；
 *  - 早于第一根的事件不画（不能吸附到图外/第一根冒充）；
 *  - price 优先用新合约价（换月后的延续价格），缺失回退旧合约价；两者都缺失时
 *    跳过（没有 y 坐标，不能凭空画）；
 *  - side/offset 固定 ROLL，`tradeMarkerTone` 据此返回 roll（橙色）；
 *  - 不设置 `trade_pk`：KLineChart 只给带主键的标记建点击热区。
 */
export function buildRollMarkers(
  bars: TradeMarkerBar[],
  events: readonly RollEventSource[],
): ChartMarker[] {
  const markers: ChartMarker[] = [];
  for (const event of events) {
    const ts = alignTradeTsToBar(bars, event.ts);
    if (ts === null) continue;
    const price = _price(event.new_price) ?? _price(event.old_price);
    if (price === null) continue;
    markers.push({
      ts,
      price,
      side: "ROLL",
      offset: "ROLL",
      label: `换月 ${event.old_contract}→${event.new_contract}`,
      contract: event.new_contract,
      reason: "换月",
    });
  }
  return markers.sort((a, b) => (_time(a.ts) || 0) - (_time(b.ts) || 0));
}

/** 标记签名：只包含影响绘制的字段，用于跳过「内容未变的每秒新数组」。
 *  SymbolView 的 markers 随 bars 每次实时更新重算，签名相同则不重建 overlay。
 *  聚合标记必须带上成交主键集合：同 bar/同笔数但换了成交（如分页截断窗口变化）
 *  时也要重建热区，否则点击会命中旧的 trade_pks。 */
export function markerSignature(markers: readonly ChartMarker[] | null | undefined): string {
  if (!markers || markers.length === 0) return "";
  const parts: string[] = [];
  for (const marker of markers) {
    const pks = marker.trade_pks && marker.trade_pks.length > 0
      ? [...marker.trade_pks].sort((a, b) => a - b).join(",")
      : "";
    parts.push(
      `${marker.ts}|${marker.price}|${marker.side}|${marker.offset}|${marker.label ?? ""}|${
        marker.trade_pk ?? ""
      }|${marker.count ?? ""}|${marker.marker_key ?? ""}|${marker.pnl ?? ""}|${
        marker.contract ?? ""
      }|${marker.reason ?? ""}|${pks}`,
    );
  }
  return parts.join(";");
}
