/** 回测导出内容纯函数（F5-B1）：JSON 字段集合与 CSV 列顺序/BOM/转义。 */

import { describe, expect, it } from "vitest";
import type { BacktestReport, BacktestRunSummary, BacktestTrade } from "../src/api/backtest";
import { buildReportExport, buildTradesCsv } from "../src/features/backtest/lib/export";

const EXPORT_RUN: BacktestRunSummary = {
  run_id: "run-1",
  owner_id: 1,
  strategy_id: "TREND_ATR",
  strategy_name: "趋势",
  param_version: 3,
  universe: ["rb"],
  interval_minutes: 1440,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-11-13T02:00:00",
  start_date: null,
  end_date: null,
  started_at: null,
  finished_at: null,
};

const EXPORT_REPORT: BacktestReport = {
  run_id: "run-1",
  config: {},
  metrics: {},
  signal_stats: {},
};

const EXPORT_TRADES: BacktestTrade[] = [
  {
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "1",
    price: "3000",
    commission: "1.2",
    pnl: null,
    ts: "2026-11-13T10:30:00",
    slippage_cost: "0.5",
  },
  {
    symbol: "cu",
    contract: "cu2701",
    direction: "SHORT",
    offset: "CLOSE",
    quantity: "2",
    price: "70000",
    commission: "2.4",
    pnl: "-10",
    ts: "2026-11-13T11:30:00",
  },
];

describe("回测导出纯函数", () => {
  it("报告 JSON 保留 run/report/trades/equity 与缩进", () => {
    const payload = buildReportExport(EXPORT_RUN, EXPORT_REPORT, EXPORT_TRADES, [{ ts: "2026-11-13T10:00:00", equity: "100" }]);
    expect(payload.filename).toBe("run-1.json");
    expect(payload.type).toBe("application/json");
    expect(payload.content).toContain('\n  "run": {');
    expect(JSON.parse(payload.content)).toEqual({
      run: EXPORT_RUN,
      report: EXPORT_REPORT,
      trades: EXPORT_TRADES,
      equity: [{ ts: "2026-11-13T10:00:00", equity: "100" }],
    });
  });

  it("成交 CSV 列顺序不变，slippage_cost 末尾；缺失值为空串", () => {
    const payload = buildTradesCsv(EXPORT_RUN, EXPORT_TRADES);
    expect(payload.filename).toBe("run-1-trades.csv");
    expect(payload.type).toBe("text/csv;charset=utf-8");
    expect(payload.content.startsWith("\uFEFF")).toBe(true);
    const lines = payload.content.slice(1).split("\n");
    expect(lines[0]).toBe(
      "ts,symbol,contract,direction,offset,quantity,price,commission,pnl,slippage_cost",
    );
    expect(lines[1]).toBe(
      '"2026-11-13T10:30:00","rb","rb2701","LONG","OPEN","1","3000","1.2","","0.5"',
    );
    expect(lines[2].endsWith(',""')).toBe(true);
  });

  it("CSV 双引号按 RFC 转发义", () => {
    const payload = buildTradesCsv(EXPORT_RUN, [{ ...EXPORT_TRADES[0], contract: 'rb"2701' }]);
    expect(payload.content).toContain('"rb""2701"');
  });
});
