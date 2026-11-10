/** 行情数值解析（S-02/F-71）：tick 不带 change_pct 时的补算口径。 */
import { describe, expect, it } from "vitest";
import { num, quoteBase, quoteChangePct, quoteLast } from "../src/lib/quote";

describe("num", () => {
  it("解析字符串/数字，空值与非法值返回 null", () => {
    expect(num("12678")).toBe(12678);
    expect(num(0)).toBe(0);
    expect(num("")).toBeNull();
    expect(num(null)).toBeNull();
    expect(num(undefined)).toBeNull();
    expect(num("abc")).toBeNull();
  });
});

describe("涨跌基准", () => {
  it("昨结算优先，其次昨收（期货口径）", () => {
    expect(quoteBase({ pre_settlement: "12610", prev_close: "12632", pre_close: "12600" })).toBe(12610);
    expect(quoteBase({ prev_close: "12632", pre_close: "12600" })).toBe(12632);
    expect(quoteBase({ pre_close: "12600" })).toBe(12600);
    expect(quoteBase({})).toBeNull();
    expect(quoteBase({ pre_settlement: "0", prev_close: "12632" })).toBe(12632);
  });
});

describe("涨跌幅", () => {
  it("后端已给 change_pct 时直接使用", () => {
    expect(quoteChangePct({ last: "12678", change_pct: 0.54, pre_settlement: "12610" })).toBe(0.54);
  });

  it("tick payload 缺 change_pct 时用 last/昨结算补算（保留两位小数）", () => {
    expect(quoteChangePct({ last: "12678", pre_settlement: "12610" })).toBe(0.54);
    expect(quoteChangePct({ last: "12632", pre_settlement: "12610" })).toBe(0.17);
    expect(quoteChangePct({ last: "3000", prev_close: "2990" })).toBe(0.33);
  });

  it("无最新价或无基准时返回 null（页面显示 --，不猜测）", () => {
    expect(quoteChangePct({ pre_settlement: "12610" })).toBeNull();
    expect(quoteChangePct({ last: "12678" })).toBeNull();
    expect(quoteChangePct(null)).toBeNull();
  });
});

describe("quoteLast", () => {
  it("最新价解析", () => {
    expect(quoteLast({ last: "12678" })).toBe(12678);
    expect(quoteLast({ last: "" })).toBeNull();
    expect(quoteLast(null)).toBeNull();
  });
});
