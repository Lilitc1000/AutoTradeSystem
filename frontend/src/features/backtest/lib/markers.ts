/** 回测买卖点/换月标记纯函数（F5-B1，从 BacktestView 抽出，输出不变）。
 *
 *  锁定：多品种过滤 + bar 对齐 + 按时间排序；标记只落在真实 bar 上。
 */

import type { BacktestReport, BacktestTrade } from "../../../api/backtest";
import { alignTradeTsToBar, tradeMarkerLabel, type ChartMarker } from "../../../lib/trade_markers";

export type BacktestRollEvent = NonNullable<BacktestReport["config"]["roll_events"]>[number];

export interface BuildTradeMarkersOptions {
  allTrades: BacktestTrade[];
  rollEvents: BacktestRollEvent[];
  bars: { ts: string }[];
  /** 图表实际显示品种；空串表示历史任务尚未赋值，回退到 symbols[0] 由调用方保证。 */
  symbol: string;
  rollSourceLabel: (event: { source?: string; mapping_override?: string }) => string;
}

/** 成交/换月 → 图表标记（买红/卖绿/平灰/换月橙由 KLineChart 按 side+offset 决定）。 */
export function buildTradeMarkers(options: BuildTradeMarkersOptions): ChartMarker[] {
  const { allTrades, rollEvents, bars, symbol, rollSourceLabel } = options;
  const out: ChartMarker[] = [];
  for (const trade of allTrades) {
    if (symbol && trade.symbol !== symbol) continue;
    if (!trade.price) continue;
    const ts = alignTradeTsToBar(bars, trade.ts);
    if (ts === null) continue;
    out.push({
      ts,
      price: trade.price,
      side: trade.direction,
      offset: trade.offset,
      label: tradeMarkerLabel(trade.direction, trade.offset),
      contract: trade.contract,
      pnl: trade.pnl,
      reason: trade.offset === "OPEN" ? "开仓" : "平仓",
    });
  }
  for (const event of rollEvents) {
    if (symbol && event.symbol !== symbol) continue;
    const ts = alignTradeTsToBar(bars, event.ts);
    if (ts === null) continue;
    out.push({
      ts,
      price: event.old_price,
      side: "ROLL",
      offset: "ROLL",
      label: event.mapping_override ? "例" : event.source === "tqsdk" ? "T" : "换",
      contract: `${event.old_contract}->${event.new_contract}`,
      pnl: null,
      reason: `${rollSourceLabel(event)} 换月 ${event.old_contract} → ${event.new_contract}`,
    });
  }
  out.sort((a, b) => new Date(a.ts).getTime() - new Date(b.ts).getTime());
  return out;
}
