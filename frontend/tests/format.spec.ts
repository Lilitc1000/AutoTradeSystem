/** 展示格式化单测：空值兜底、千分位、百分比、指标值、涨跌色、输入框千分位、日期时间。 */

import { describe, expect, it } from "vitest";
import {
  changeClass,
  fmt,
  fmtFixed,
  fmtPct,
  formatDateTime,
  formatGrouped,
  groupedInputText,
  parseGroupedInput,
  toFiniteNumber,
} from "../src/lib/format";

describe("toFiniteNumber", () => {
  it("空值/非法 → null", () => {
    expect(toFiniteNumber(null)).toBeNull();
    expect(toFiniteNumber(undefined)).toBeNull();
    expect(toFiniteNumber("")).toBeNull();
    expect(toFiniteNumber("abc")).toBeNull();
    expect(toFiniteNumber(Number.NaN)).toBeNull();
    expect(toFiniteNumber(Number.POSITIVE_INFINITY)).toBeNull();
  });

  it("数字与数字串保留有限值（含 0）", () => {
    expect(toFiniteNumber(12.5)).toBe(12.5);
    expect(toFiniteNumber("12.5")).toBe(12.5);
    expect(toFiniteNumber(0)).toBe(0);
  });
});

describe("数字展示（红涨绿跌）", () => {
  it("fmt 千分位 + 固定小数", () => {
    expect(fmt(1234567.891)).toBe("1,234,567.89");
    expect(fmt(null)).toBe("--");
    expect(fmt("")).toBe("--");
    expect(fmt(5, 0)).toBe("5");
  });

  it("fmtPct 带符号 + 固定两位", () => {
    expect(fmtPct(0.46)).toBe("+0.46%");
    expect(fmtPct(-1.2)).toBe("-1.20%");
    expect(fmtPct(0)).toBe("0.00%");
    expect(fmtPct(null)).toBe("--");
  });

  it("fmtFixed 固定小数但不加千分位（指标值语义，勿与 fmt 合并）", () => {
    expect(fmtFixed(1234.5)).toBe("1234.50");
    expect(fmtFixed(1234.5, 0)).toBe("1235");
    expect(fmtFixed(null)).toBe("--");
    expect(fmtFixed(Number.NaN)).toBe("--");
  });

  it("formatGrouped 支持去无意义尾零（价格格式化复用）", () => {
    expect(formatGrouped(3500.5, 0, 2)).toBe("3,500.5");
    expect(formatGrouped(3500, 0, 0)).toBe("3,500");
  });

  it("changeClass 红涨绿跌、平盘灰", () => {
    expect(changeClass(1)).toBe("text-up");
    expect(changeClass(-1)).toBe("text-down");
    expect(changeClass(0)).toBe("text-flat");
    expect(changeClass(null)).toBe("text-flat");
    expect(changeClass(undefined)).toBe("text-flat");
  });
});

describe("数字输入框千分位（format/parse）", () => {
  it("groupedInputText 展示千分位并限制小数位", () => {
    expect(groupedInputText(3500)).toBe("3,500");
    expect(groupedInputText(3500.5)).toBe("3,500.5");
    expect(groupedInputText(3500.55, 1)).toBe("3,500.6");
    expect(groupedInputText(null)).toBe("");
    expect(groupedInputText(Number.NaN)).toBe("");
  });

  it("parseGroupedInput 去掉分组逗号后解析；空串/非法 → null", () => {
    expect(parseGroupedInput("3,500.5")).toBe(3500.5);
    expect(parseGroupedInput(" 1,234,567 ")).toBe(1234567);
    expect(parseGroupedInput("")).toBeNull();
    expect(parseGroupedInput("abc")).toBeNull();
  });
});

describe("日期时间展示", () => {
  it("formatDateTime 输出 YYYY-MM-DD HH:mm:ss", () => {
    expect(formatDateTime("2026-11-15T09:05:07")).toBe("2026-11-15 09:05:07");
    expect(formatDateTime("2026-11-15 09:05:07")).toBe("2026-11-15 09:05:07");
    expect(formatDateTime("2026-01-02T03:04:05")).toBe("2026-01-02 03:04:05");
  });

  it("空值用占位（调用方可自定义），非法值原样回显", () => {
    expect(formatDateTime(null)).toBe("-");
    expect(formatDateTime(undefined)).toBe("-");
    expect(formatDateTime("")).toBe("-");
    expect(formatDateTime("", "")).toBe("");
    expect(formatDateTime("not-a-date")).toBe("not-a-date");
  });
});
