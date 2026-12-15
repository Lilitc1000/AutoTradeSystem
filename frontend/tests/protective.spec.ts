/** 保护单纯函数单测（S-05 / S-06）：tick 对齐、边界、合约分组、OCO 组。 */

import { describe, expect, it } from "vitest";
import {
  alignToTick,
  buildContractOptions,
  canEditProtectivePrice,
  fmtPrice,
  fmtQuantity,
  isAlignedToTick,
  isProtectiveTriggered,
  newOcoGroup,
  positionSummaryFor,
  protectiveAlertText,
  protectiveRiskInfo,
  protectiveRiskType,
  symbolOfContract,
  tickPrecision,
  triggerBounds,
  triggerQuoteSourceLabel,
  triggerQuoteSourceType,
  validateProtectiveQuantity,
  validateTriggerPrice,
} from "../src/lib/protective";
import type { InstrumentItem } from "../src/api/market";
import type { Position } from "../src/api/types";

function position(partial: Partial<Position> & Pick<Position, "contract" | "direction" | "quantity">): Position {
  return {
    id: 0,
    instance_id: "broker",
    symbol: partial.contract.replace(/[0-9]+$/, ""),
    today_quantity: partial.quantity,
    yesterday_quantity: "0",
    avg_price: "3000",
    updated_at: null,
    ...partial,
  };
}

function instrument(symbol: string, tick: string, name = symbol): InstrumentItem {
  return {
    symbol,
    name,
    exchange: "SHFE",
    multiplier: "10",
    tick_size: tick,
    last_close: null,
    prev_close: null,
    change_pct: null,
    has_minute: true,
  };
}

describe("tick 对齐", () => {
  it("tickPrecision 按 tick_size 小数位", () => {
    expect(tickPrecision("1")).toBe(0);
    expect(tickPrecision("0.5")).toBe(1);
    expect(tickPrecision("0.02")).toBe(2);
    expect(tickPrecision(null)).toBe(2);
    expect(tickPrecision(0)).toBe(2);
  });

  it("alignToTick 四舍五入到最近 tick", () => {
    expect(alignToTick(3000.4, 1)).toBe(3000);
    expect(alignToTick(3000.6, 1)).toBe(3001);
    expect(alignToTick(3000.07, 0.05)).toBe(3000.05);
    expect(alignToTick(3000.08, 0.05)).toBe(3000.1);
  });

  it("isAlignedToTick 判定网格价", () => {
    expect(isAlignedToTick(3000, 1)).toBe(true);
    expect(isAlignedToTick(3000.5, 1)).toBe(false);
    expect(isAlignedToTick(3000.1, 0.05)).toBe(true);
  });

  it("symbolOfContract 去月份/交易所前缀", () => {
    expect(symbolOfContract("rb2701")).toBe("rb");
    expect(symbolOfContract("SHFE.rb2701")).toBe("rb");
    expect(symbolOfContract("IF2612")).toBe("IF");
  });
});

describe("触发价边界（与 C07/C08 同口径）", () => {
  it("多头止损 ≤ 均价−1tick，止盈 ≥ 均价+1tick", () => {
    expect(triggerBounds("LONG", "STOP_LOSS", 3000, 1)).toEqual({ min: null, max: 2999 });
    expect(triggerBounds("LONG", "TAKE_PROFIT", 3000, 1)).toEqual({ min: 3001, max: null });
  });

  it("空头反向", () => {
    expect(triggerBounds("SHORT", "STOP_LOSS", 3000, 1)).toEqual({ min: 3001, max: null });
    expect(triggerBounds("SHORT", "TAKE_PROFIT", 3000, 1)).toEqual({ min: null, max: 2999 });
  });

  it("均价缺失时无边界", () => {
    expect(triggerBounds("LONG", "STOP_LOSS", null, 1)).toEqual({ min: null, max: null });
  });

  it("边界值合法，越界返回中文原因", () => {
    expect(
      validateTriggerPrice({
        direction: "LONG",
        kind: "STOP_LOSS",
        price: 2999,
        avgPrice: 3000,
        tickSize: 1,
      }),
    ).toBeNull();
    expect(
      validateTriggerPrice({
        direction: "LONG",
        kind: "STOP_LOSS",
        price: 3000,
        avgPrice: 3000,
        tickSize: 1,
      }),
    ).toContain("多头止损触发价需 ≤ 持仓均价−1tick");

    expect(
      validateTriggerPrice({
        direction: "LONG",
        kind: "TAKE_PROFIT",
        price: 3001,
        avgPrice: 3000,
        tickSize: 1,
      }),
    ).toBeNull();
    expect(
      validateTriggerPrice({
        direction: "LONG",
        kind: "TAKE_PROFIT",
        price: 3000.5,
        avgPrice: 3000,
        tickSize: 1,
      }),
    ).toContain("触发价需按最小变动价位");

    expect(
      validateTriggerPrice({
        direction: "SHORT",
        kind: "STOP_LOSS",
        price: 3000,
        avgPrice: 3000,
        tickSize: 1,
      }),
    ).toContain("空头止损触发价需 ≥ 持仓均价+1tick");
    expect(
      validateTriggerPrice({
        direction: "SHORT",
        kind: "TAKE_PROFIT",
        price: 3000,
        avgPrice: 3000,
        tickSize: 1,
      }),
    ).toContain("空头止盈触发价需 ≤ 持仓均价−1tick");
  });

  it("均价不可用只校验 tick（后端仍兜底）", () => {
    expect(
      validateTriggerPrice({
        direction: "LONG",
        kind: "STOP_LOSS",
        price: 9999,
        avgPrice: null,
        tickSize: 1,
      }),
    ).toBeNull();
    expect(
      validateTriggerPrice({
        direction: "LONG",
        kind: "STOP_LOSS",
        price: 9999.5,
        avgPrice: null,
        tickSize: 1,
      }),
    ).toContain("最小变动价位");
  });

  it("非正数/缺 tick 被拦截", () => {
    expect(
      validateTriggerPrice({
        direction: "LONG",
        kind: "STOP_LOSS",
        price: 0,
        avgPrice: 3000,
        tickSize: 1,
      }),
    ).toBe("触发价必须为正数");
    expect(
      validateTriggerPrice({
        direction: "LONG",
        kind: "STOP_LOSS",
        price: 2999,
        avgPrice: 3000,
        tickSize: 0,
      }),
    ).toContain("最小变动价位");
  });
});

describe("数量与持仓摘要", () => {
  it("数量必须为不超过持仓的整数", () => {
    expect(validateProtectiveQuantity(1, 3)).toBeNull();
    expect(validateProtectiveQuantity(4, 3)).toContain("不能超过该方向持仓");
    expect(validateProtectiveQuantity(1.5, 3)).toContain("正整数");
    expect(validateProtectiveQuantity(null, 3)).toContain("正整数");
  });

  it("positionSummaryFor 聚合同方向手数并带均价", () => {
    const summary = positionSummaryFor(
      [
        position({ contract: "rb2701", direction: "LONG", quantity: "2", avg_price: "3000" }),
        position({ contract: "rb2701", direction: "LONG", quantity: "1", avg_price: "3010" }),
        position({ contract: "rb2701", direction: "SHORT", quantity: "4" }),
      ],
      "rb2701",
    );
    expect(summary).toMatchObject({
      contract: "rb2701",
      symbol: "rb",
      direction: "LONG",
      quantity: 3,
      avg_price: 3000,
    });
    expect(positionSummaryFor([], "rb2701")).toBeNull();
  });

  it("buildContractOptions 按品种分组、只列有持仓合约、同合约去重", () => {
    const instruments = [instrument("rb", "1", "螺纹钢"), instrument("ag", "1", "白银")];
    const groups = buildContractOptions(
      [
        position({ contract: "rb2701", direction: "LONG", quantity: "2" }),
        position({ contract: "rb2701", direction: "LONG", quantity: "2" }),
        position({ contract: "ag2701", direction: "SHORT", quantity: "1" }),
        position({ contract: "rb2702", direction: "SHORT", quantity: "0" }),
      ],
      instruments,
    );
    expect(groups.map((group) => group.label)).toEqual(["白银 · ag", "螺纹钢 · rb"]);
    expect(groups[1].children).toHaveLength(1);
    expect(groups[1].children[0]).toMatchObject({ value: "rb2701" });
    expect(groups[1].children[0].label).toContain("多 2 手");
  });

  it("无持仓时返回空选项（无持仓禁建）", () => {
    expect(buildContractOptions([], [])).toEqual([]);
  });
});

describe("OCO 组编号", () => {
  it("格式稳定且不重复", () => {
    const a = newOcoGroup(1700000000000, () => 0.123456);
    const b = newOcoGroup(1700000000001, () => 0.654321);
    expect(a).toMatch(/^oco-[0-9a-z]+-[0-9a-z]+$/);
    expect(a).not.toBe(b);
    expect(newOcoGroup(1, () => 0)).toMatch(/^oco-1-/);
  });
});

describe("canEditProtectivePrice（列表与 K 线拖线同源）", () => {
  const base = { status: "ARMED", trailing_mode: "NONE", instance_id: null };

  it("手工 ARMED 保护单允许人工改价", () => {
    expect(canEditProtectivePrice(base)).toBe(true);
    expect(canEditProtectivePrice({ ...base, instance_id: undefined })).toBe(true);
  });

  it("策略维护单（instance_id 非空）只读", () => {
    expect(canEditProtectivePrice({ ...base, instance_id: "strat-rb-1" })).toBe(false);
  });

  it("旧 trailing 与非 ARMED 只读", () => {
    expect(canEditProtectivePrice({ ...base, trailing_mode: "TICKS" })).toBe(false);
    expect(canEditProtectivePrice({ ...base, trailing_mode: "PERCENT" })).toBe(false);
    expect(canEditProtectivePrice({ ...base, status: "TRIGGERED" })).toBe(false);
    expect(canEditProtectivePrice({ ...base, status: "CANCELLED" })).toBe(false);
  });
});

describe("CTP-E 保护单触发来源", () => {
  it("未触发（ARMED）不显示 CTP/TQ，只显示未触发", () => {
    expect(triggerQuoteSourceLabel(null, "ARMED")).toBe("未触发");
    // 即使残留来源字段，ARMED 也不得显示为已触发
    expect(triggerQuoteSourceLabel("ctp", "ARMED")).toBe("未触发");
    expect(triggerQuoteSourceType("ctp")).toBe("success");
  });

  it("触发来源区分 CTP 与 TQ 回退（回退黄色）", () => {
    expect(triggerQuoteSourceLabel("ctp", "TRIGGERED")).toBe("CTP");
    expect(triggerQuoteSourceLabel("tq_fallback", "TRIGGERED")).toBe("TQ 回退");
    expect(triggerQuoteSourceType("tq_fallback")).toBe("warning");
    expect(triggerQuoteSourceType(null)).toBe("default");
    expect(isProtectiveTriggered("ARMED")).toBe(false);
    expect(isProtectiveTriggered("TRIGGERED")).toBe(true);
  });

  it("已触发但来源缺失显示「来源未记录」，撤销/失败不冒充未触发", () => {
    expect(triggerQuoteSourceLabel(null, "TRIGGERED")).toBe("来源未记录");
    expect(triggerQuoteSourceLabel(undefined, "EXECUTING")).toBe("来源未记录");
    expect(triggerQuoteSourceLabel(null, "FILLED")).toBe("来源未记录");
    expect(triggerQuoteSourceLabel(null, "CANCELLED")).toBe("—");
    expect(triggerQuoteSourceLabel(null, "REJECTED")).toBe("—");
  });

  it("最近风控判定：只读 last_risk_*，未知码原样回显", () => {
    const risk = protectiveRiskInfo({
      last_risk_rule: "PROTECTIVE_TD_UNAVAILABLE",
      last_risk_severity: "CRITICAL",
      last_risk_detail: "TD 健康检查失败",
    });
    expect(risk.label).toBe("TD 不可用");
    expect(risk.severity).toBe("CRITICAL");
    expect(risk.detail).toBe("TD 健康检查失败");
    expect(protectiveRiskType(risk.severity)).toBe("error");
    expect(protectiveRiskType("HIGH")).toBe("warning");
    expect(protectiveRiskType("MEDIUM")).toBe("default");
    expect(protectiveRiskType("UNKNOWN")).toBe("default");
    expect(protectiveRiskType(null)).toBe("default");

    expect(protectiveRiskInfo({ last_risk_rule: "OTHER" }).label).toBe("OTHER");
    expect(protectiveRiskInfo({ last_risk_rule: "OTHER" }).severity).toBeNull();
    expect(protectiveRiskInfo({}).label).toBeNull();
  });

  it("CRITICAL 原因码映射 TD/TQ/无 CTP，未知码不编造", () => {
    expect(protectiveAlertText("PROTECTIVE_TD_UNAVAILABLE")).toContain("TD 不可用");
    expect(protectiveAlertText("PROTECTIVE_QUOTE_UNAVAILABLE")).toContain("无 CTP");
    expect(protectiveAlertText("PROTECTIVE_FALLBACK_REJECTED")).toContain("TQ 行情过期");
    expect(protectiveAlertText("PROTECTIVE_QUOTE_FALLBACK")).toContain("TQ 回退");
    expect(protectiveAlertText("SOMETHING_ELSE")).toBeNull();
    expect(protectiveAlertText(null)).toBeNull();
  });
});

describe("价格 / 数量展示（U-09）", () => {
  it("fmtPrice 按 tick 精度去掉无意义尾零", () => {
    expect(fmtPrice("1.00000000", 0.01)).toBe("1");
    expect(fmtPrice("3500.0000", 1)).toBe("3,500");
    expect(fmtPrice("3500.5", "0.02")).toBe("3,500.5");
    expect(fmtPrice("3500.50", 0.5)).toBe("3,500.5");
    expect(fmtPrice(1, null)).toBe("1");
  });

  it("fmtPrice tick 缺失时按有效小数位（≤6）且不伪造精度", () => {
    expect(fmtPrice("0.30000000000000004", null)).toBe("0.3");
    expect(fmtPrice("1.23456789", undefined)).toBe("1.234568");
    expect(fmtPrice(null)).toBe("--");
    expect(fmtPrice("abc")).toBe("--");
  });

  it("fmtQuantity 只展示整数手数", () => {
    expect(fmtQuantity("1.0000")).toBe("1");
    expect(fmtQuantity("12.0000")).toBe("12");
    expect(fmtQuantity(1000)).toBe("1,000");
    expect(fmtQuantity(null)).toBe("--");
  });

  it("触发价越界文案按 tick 精度渲染，不带 Decimal 尾零", () => {
    const problem = validateTriggerPrice({
      direction: "LONG",
      kind: "STOP_LOSS",
      price: 3000,
      avgPrice: 3000,
      tickSize: 1,
    });
    expect(problem).toContain("持仓均价−1tick（2,999）");
    expect(problem).not.toMatch(/\.0{2,}/);
  });
});
