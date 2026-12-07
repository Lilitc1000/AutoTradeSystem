/** 回测成本展示纯函数（F5-B1）：锁定“缺失不渲染 0 / 未知枚举不回显”的旧口径。 */

import { describe, expect, it } from "vitest";
import type { BacktestCost, BacktestTrade } from "../src/api/backtest";
import {
  brokerPerLotText,
  closeBucketLabel,
  commissionModeLabel,
  costCalibrationText,
  costCalibrationTone,
  costMissing,
  costMoneyText,
  costPct,
  costSourceText,
  costValue,
  feeDetailRows,
  reportCost,
  rollCostCell,
  rollSourceLabel,
  rollSourceType,
  slippageSummary,
} from "../src/features/backtest/lib/cost_display";

const COST: BacktestCost = {
  snapshot_hash: "hash",
  profile_versions: [],
  commission_mode: "PER_LOT",
  broker_per_lot_fee: "0.01",
  commission_total: "12.5",
  slippage_mode: "TICKS",
  slippage_total: "3",
  roll_cost: "NOT_APPLICABLE",
  margin_peak: "120000",
  margin_peak_utilization_pct: "0.12",
  margin_insufficient_rejects: 0,
  comparable: false,
};

describe("回测成本纯函数", () => {
  it("缺失/未记录统一不适用，不把缺字段渲染成 0", () => {
    expect(costMissing(null)).toBe(true);
    expect(costMissing("NOT_APPLICABLE")).toBe(true);
    expect(costMissing("0")).toBe(false);
    expect(costValue(null)).toBe("不适用");
    expect(costValue("1234.5")).toBe("1,234.5");
    expect(costMoneyText("NOT_APPLICABLE")).toBe("不适用");
    expect(costMoneyText("12.5")).toBe("12.5 元");
    expect(costPct(undefined)).toBe("不适用");
    expect(costPct("0.12")).toBe("0.12%");
  });

  it("计费/滑点/来源口径未知时不回显英文", () => {
    expect(commissionModeLabel("PER_LOT")).toBe("按手");
    expect(commissionModeLabel("BY_NOTIONAL")).toBe("按成交额");
    expect(commissionModeLabel("PER_LOT_PLUS_NOTIONAL")).toBe("按手 + 按额");
    expect(commissionModeLabel("MYSTERY")).toBe("口径未记录");
    expect(commissionModeLabel(null)).toBe("不适用");
    expect(brokerPerLotText("0.02")).toBe("0.02 元/手");
    expect(brokerPerLotText(null)).toBe("不适用");
    expect(slippageSummary(COST)).toBe("按跳 · 3 元");
    expect(slippageSummary(null)).toBe("不适用");
    expect(costCalibrationText("BROKER_SETTLEMENT")).toBe("已校准");
    expect(costSourceText("EXCHANGE_RULE")).toBe("交易所规则");
    expect(costSourceText("OTHER")).toBe("来源未记录");
    expect(costCalibrationTone("EXCHANGE_DEFAULT")).toBe("warning");
    expect(costCalibrationTone("BROKER_SETTLEMENT")).toBe("success");
  });

  it("报告成本块优先 report.cost，回退 config.cost", () => {
    const configCost = { ...COST, snapshot_hash: "config" };
    expect(reportCost({ cost: COST, config: { cost: configCost } })?.snapshot_hash).toBe("hash");
    expect(reportCost({ config: { cost: configCost } })?.snapshot_hash).toBe("config");
    expect(reportCost({ config: {} })).toBeNull();
    expect(reportCost(null)).toBeNull();
  });
});

describe("逐笔费用构成", () => {
  const trade: BacktestTrade = {
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "CLOSE_TODAY",
    quantity: "1",
    price: "3000",
    commission: "1.2",
    pnl: "10",
    ts: "2026-11-13T10:30:00",
    fee_detail: {
      commission_mode: "PER_LOT",
      exchange_fee: "1.1",
      broker_per_lot_fee: "0.01",
      broker_rate: "0.0002",
      close_bucket: "TODAY",
      min_commission_per_order: "0.5",
      min_applied: true,
    },
  };

  it("开平仓桶与费用明细行", () => {
    expect(closeBucketLabel(trade)).toBe("平今");
    expect(closeBucketLabel({ ...trade, offset: "OPEN", fee_detail: null })).toBe("开仓");
    expect(closeBucketLabel({ ...trade, fee_detail: { close_bucket: "YESTERDAY" } })).toBe("平昨");
    expect(closeBucketLabel({ ...trade, fee_detail: null })).toBe("不适用");

    const rows = feeDetailRows(trade);
    expect(rows?.map((row) => row.label)).toEqual([
      "计费模式",
      "交易所标准",
      "每手加收",
      "今昨桶",
      "按额加收",
      "单笔最低",
    ]);
    expect(rows?.find((row) => row.label === "按额加收")?.value).toBe("0.02%");
    expect(rows?.find((row) => row.label === "单笔最低")?.value).toBe("0.5 元（已触发）");
    expect(feeDetailRows({ ...trade, fee_detail: null })).toBeNull();
  });
});

describe("换月事件展示", () => {
  it("来源与成本列口径", () => {
    expect(rollSourceLabel({ mapping_override: "x" })).toBe("mapping 例外");
    expect(rollSourceLabel({ source: "tqsdk" })).toBe("tqsdk 边界价");
    expect(rollSourceLabel({ source: "tdx" })).toBe("TDX");
    expect(rollSourceType({ mapping_override: "x" })).toBe("warning");
    expect(rollSourceType({ source: "tqsdk" })).toBe("info");
    expect(rollSourceType({})).toBe("default");
    expect(rollCostCell("NOT_APPLICABLE")).toBe("不适用");
    expect(rollCostCell("12.5")).toBe("12.5 元");
  });
});
