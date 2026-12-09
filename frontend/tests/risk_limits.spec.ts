/** R-10 保证金风控 UI 换算：默认值、百分比 ↔ 比例、关闭语义、表单校验。 */

import { describe, expect, it } from "vitest";
import {
  decimalToPercent,
  defaultRiskForm,
  percentToDecimal,
  riskConfigErrorText,
  riskFormFromLimits,
  riskFormFromParams,
  riskPayload,
  riskRejectText,
  validateRiskForm,
} from "../src/lib/risk_limits";

describe("R-10 百分比换算", () => {
  it("比例字符串 → 百分比", () => {
    expect(decimalToPercent("0.30")).toBe(30);
    expect(decimalToPercent("0.9")).toBe(90);
    expect(decimalToPercent("0.0001")).toBe(0.01);
    expect(decimalToPercent("1")).toBe(100);
    expect(decimalToPercent(null)).toBeNull();
    expect(decimalToPercent("abc")).toBeNull();
  });

  it("百分比 → 后端比例字符串（最少两位、最多四位小数）", () => {
    expect(percentToDecimal(30)).toBe("0.30");
    expect(percentToDecimal(90)).toBe("0.90");
    expect(percentToDecimal(0.01)).toBe("0.0001");
    expect(percentToDecimal(99.99)).toBe("0.9999");
    expect(percentToDecimal(100)).toBe("1.00");
  });
});

describe("R-10 版本配置读取", () => {
  it("未配置 risk 时两项启用并取默认 30% / 90%", () => {
    expect(defaultRiskForm()).toEqual({
      symbolEnabled: true,
      symbolPercent: 30,
      totalEnabled: true,
      totalPercent: 90,
    });
    expect(riskFormFromParams({})).toEqual(defaultRiskForm());
  });

  it("键缺失用默认、null 关闭、字符串启用", () => {
    expect(riskFormFromParams({ risk: { max_symbol_margin_pct: "0.5" } })).toEqual({
      symbolEnabled: true,
      symbolPercent: 50,
      totalEnabled: true,
      totalPercent: 90,
    });
    expect(
      riskFormFromParams({
        risk: { max_symbol_margin_pct: null, max_total_margin_pct: "0.8" },
      }),
    ).toEqual({
      symbolEnabled: false,
      symbolPercent: 30,
      totalEnabled: true,
      totalPercent: 80,
    });
  });

  it("后端生效值 risk_limits 优先用于当前版本展示", () => {
    expect(
      riskFormFromLimits({ max_symbol_margin_pct: "0.30", max_total_margin_pct: null }),
    ).toEqual({
      symbolEnabled: true,
      symbolPercent: 30,
      totalEnabled: false,
      totalPercent: 90,
    });
  });

  it("关闭维度提交 null", () => {
    expect(
      riskPayload({
        symbolEnabled: false,
        symbolPercent: 30,
        totalEnabled: true,
        totalPercent: 90,
      }),
    ).toEqual({ max_symbol_margin_pct: null, max_total_margin_pct: "0.90" });
    expect(
      riskPayload({
        symbolEnabled: false,
        symbolPercent: 30,
        totalEnabled: false,
        totalPercent: 90,
      }),
    ).toEqual({ max_symbol_margin_pct: null, max_total_margin_pct: null });
  });
});

describe("R-10 表单校验", () => {
  it("范围 0.01%–100% 与两位小数", () => {
    expect(validateRiskForm(defaultRiskForm())).toBeNull();
    expect(
      validateRiskForm({
        symbolEnabled: true,
        symbolPercent: 0,
        totalEnabled: true,
        totalPercent: 90,
      }),
    ).toContain("单品种保证金占比");
    expect(
      validateRiskForm({
        symbolEnabled: true,
        symbolPercent: 30,
        totalEnabled: true,
        totalPercent: 100.01,
      }),
    ).toContain("策略总保证金占比");
    expect(
      validateRiskForm({
        symbolEnabled: true,
        symbolPercent: 30.123,
        totalEnabled: true,
        totalPercent: 90,
      }),
    ).toContain("两位小数");
    // 关闭的维度不校验输入值。
    expect(
      validateRiskForm({
        symbolEnabled: false,
        symbolPercent: null,
        totalEnabled: false,
        totalPercent: null,
      }),
    ).toBeNull();
  });

  it("RISK_CONFIG_INVALID 映射为表单内中文文案", () => {
    expect(riskConfigErrorText("RISK_CONFIG_INVALID")).toContain("0.01%–100%");
    expect(riskConfigErrorText("OTHER")).toBeNull();
  });

  it("开仓拒绝原因码使用 MARGIN_*，不再识别旧 R10_*", () => {
    expect(riskRejectText("MARGIN_SYMBOL_LIMIT")).toContain("单品种保证金占比上限");
    expect(riskRejectText("MARGIN_TOTAL_LIMIT")).toContain("策略总保证金占比上限");
    expect(riskRejectText("MARGIN_DATA_UNAVAILABLE")).toContain("数据不可用");
    expect(riskRejectText("R10_SYMBOL_MARGIN")).toBeNull();
    expect(riskRejectText("R10_TOTAL_MARGIN")).toBeNull();
    expect(riskRejectText("R10_DATA_UNAVAILABLE")).toBeNull();
    expect(riskRejectText("OTHER")).toBeNull();
  });
});
