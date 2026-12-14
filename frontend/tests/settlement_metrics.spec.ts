/** 结算指标卡（S-10/C21）：13 项、格式化、缺失 `--`、颜色语义。 */

import { describe, expect, it } from "vitest";
import {
  SETTLEMENT_METRICS,
  formatSettlementMetric,
  settlementMetricClass,
  settlementMetricMeta,
} from "../src/lib/settlementMetrics";

describe("结算指标元数据", () => {
  it("固定 13 项，total_pnl 在首位且顺序稳定", () => {
    expect(SETTLEMENT_METRICS.map((item) => item.key)).toEqual([
      "total_pnl",
      "total_return",
      "annual_return",
      "max_drawdown",
      "max_drawdown_duration_days",
      "sharpe",
      "sortino",
      "calmar",
      "profit_factor",
      "win_rate",
      "expectancy",
      "trade_count",
      "max_consecutive_losses",
    ]);
    expect(SETTLEMENT_METRICS).toHaveLength(13);
    expect(settlementMetricMeta("sharpe").formula).toContain("√252");
  });
});

describe("指标格式化", () => {
  it("比例类乘 100 并带正负号；胜率是比例不加正号", () => {
    expect(formatSettlementMetric("total_return", "0.1234")).toBe("+12.34%");
    expect(formatSettlementMetric("max_drawdown", "-0.05")).toBe("−5.00%");
    expect(formatSettlementMetric("win_rate", "0.5")).toBe("50.00%");
    expect(formatSettlementMetric("win_rate", "0.25")).toBe("25.00%");
  });

  it("比率/金额/次数/天数", () => {
    expect(formatSettlementMetric("sharpe", "1.234")).toBe("1.23");
    expect(formatSettlementMetric("expectancy", "1234.5")).toBe("+1,234.50");
    expect(formatSettlementMetric("total_pnl", "12345.678")).toBe("+12,345.68");
    expect(formatSettlementMetric("total_pnl", "-987.6")).toBe("−987.60");
    expect(formatSettlementMetric("trade_count", 12)).toBe("12");
    expect(formatSettlementMetric("max_drawdown_duration_days", 7)).toBe("7 天");
  });

  it("缺失/非法显示 --（不得显示 0）", () => {
    expect(formatSettlementMetric("profit_factor", null)).toBe("--");
    expect(formatSettlementMetric("profit_factor", undefined)).toBe("--");
    expect(formatSettlementMetric("profit_factor", "")).toBe("--");
    expect(formatSettlementMetric("sharpe", "NaN")).toBe("--");
    // 旧后端响应无 total_pnl：按缺失处理，不用曲线末值自算。
    expect(formatSettlementMetric("total_pnl", undefined)).toBe("--");
  });

  it("颜色只作用于总盈亏/收益/回撤/盈亏比/期望值", () => {
    expect(settlementMetricClass("total_pnl", "100")).toBe("text-up");
    expect(settlementMetricClass("total_pnl", "-100")).toBe("text-down");
    expect(settlementMetricClass("total_pnl", "0")).toBe("");
    expect(settlementMetricClass("total_return", "0.1")).toBe("text-up");
    expect(settlementMetricClass("max_drawdown", "-0.1")).toBe("text-down");
    expect(settlementMetricClass("expectancy", "0")).toBe("");
    expect(settlementMetricClass("sharpe", "2")).toBe("");
    expect(settlementMetricClass("trade_count", 3)).toBe("");
  });
});
