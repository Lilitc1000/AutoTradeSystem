/** 回测买卖点纯函数（F5-B1）：品种过滤、bar 对齐、成交+换月排序。 */

import { describe, expect, it } from "vitest";
import type { BacktestTrade } from "../src/api/backtest";
import type { BacktestRollEvent } from "../src/features/backtest/lib/markers";
import { buildTradeMarkers } from "../src/features/backtest/lib/markers";

const MARKER_BARS = [
  { ts: "2026-11-13T09:00:00" },
  { ts: "2026-11-13T10:00:00" },
  { ts: "2026-11-13T11:00:00" },
];

function trade(overrides: Partial<BacktestTrade> = {}): BacktestTrade {
  return {
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "1",
    price: "3000",
    commission: "1.2",
    pnl: null,
    ts: "2026-11-13T10:30:00",
    ...overrides,
  };
}

const ROLL: BacktestRollEvent = {
  symbol: "rb",
  ts: "2026-11-13T11:10:00",
  old_contract: "rb2701",
  new_contract: "rb2705",
  old_price: "3010",
  new_price: "3050",
  source: "tdx",
};

const rollSourceLabel = (event: { source?: string; mapping_override?: string }) =>
  event.mapping_override ? "mapping 例外" : event.source === "tqsdk" ? "tqsdk 边界价" : "TDX";

describe("buildTradeMarkers", () => {
  it("只保留当前品种成交，并对齐到不晚于成交时间的 bar", () => {
    const markers = buildTradeMarkers({
      allTrades: [
        trade(),
        trade({ symbol: "cu", contract: "cu2701" }),
        trade({ ts: "2026-11-13T08:00:00", contract: "rb2701" }),
      ],
      rollEvents: [],
      bars: MARKER_BARS,
      symbol: "rb",
      rollSourceLabel,
    });
    expect(markers).toHaveLength(1);
    expect(markers[0]).toMatchObject({
      ts: "2026-11-13T10:00:00",
      side: "LONG",
      offset: "OPEN",
      label: "买",
      contract: "rb2701",
      reason: "开仓",
    });
  });

  it("成交与换月合并后按 ts 升序；换月标签区分来源", () => {
    const markers = buildTradeMarkers({
      allTrades: [trade({ ts: "2026-11-13T10:30:00" })],
      rollEvents: [ROLL],
      bars: MARKER_BARS,
      symbol: "rb",
      rollSourceLabel,
    });
    expect(markers.map((item) => item.ts)).toEqual([
      "2026-11-13T10:00:00",
      "2026-11-13T11:00:00",
    ]);
    expect(markers[1]).toMatchObject({
      side: "ROLL",
      offset: "ROLL",
      label: "换",
      contract: "rb2701->rb2705",
      reason: "TDX 换月 rb2701 → rb2705",
    });
  });

  it("空品种不过滤（历史任务回退）；mapping 例外用“例”", () => {
    const markers = buildTradeMarkers({
      allTrades: [trade({ symbol: "rb" }), trade({ symbol: "cu", contract: "cu2701" })],
      rollEvents: [{ ...ROLL, mapping_override: "vendor" }],
      bars: MARKER_BARS,
      symbol: "",
      rollSourceLabel,
    });
    expect(markers).toHaveLength(3);
    expect(markers.filter((item) => item.offset === "ROLL")[0].label).toBe("例");
  });
});
