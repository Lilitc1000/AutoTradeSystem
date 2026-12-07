/** 回测导出内容纯函数（F5-B1，从 BacktestView 抽出）。
 *
 *  只构造文件名/内容/MIME，不触碰 DOM；下载由调用方执行。
 */

import type {
  BacktestReport,
  BacktestRunSummary,
  BacktestTrade,
  EquityPoint,
} from "../../../api/backtest";

export interface ExportPayload {
  filename: string;
  content: string;
  type: string;
}

/** 报告 JSON：run/report/全量成交/权益，缩进与字段顺序保持旧导出不变。 */
export function buildReportExport(
  run: BacktestRunSummary,
  report: BacktestReport | null,
  trades: BacktestTrade[],
  equity: EquityPoint[],
): ExportPayload {
  return {
    filename: `${run.run_id}.json`,
    content: JSON.stringify({ run, report, trades, equity }, null, 2),
    type: "application/json",
  };
}

/** 成交 CSV：W-RC-C15 slippage_cost 只能追加在末尾，旧列顺序保持兼容。 */
export function buildTradesCsv(run: BacktestRunSummary, trades: BacktestTrade[]): ExportPayload {
  const head = [
    "ts",
    "symbol",
    "contract",
    "direction",
    "offset",
    "quantity",
    "price",
    "commission",
    "pnl",
    "slippage_cost",
  ];
  const quote = (value: string | null) => `"${String(value ?? "").replaceAll('"', '""')}"`;
  const lines = [head.join(",")];
  for (const trade of trades) {
    lines.push(head.map((key) => quote(String(trade[key as keyof BacktestTrade] ?? ""))).join(","));
  }
  return {
    filename: `${run.run_id}-trades.csv`,
    content: `\uFEFF${lines.join("\n")}`,
    type: "text/csv;charset=utf-8",
  };
}
