/** F-97 字段来源口径：逐字段读后端 field_sources/estimated_fields/float_pnl_source。
 *  重点回归：不把 "0" 当未知；无来源时显示未知而不是猜柜台/估算。 */

import { describe, expect, it } from "vitest";
import type { AccountSummary, Position } from "../src/api/types";
import {
  fieldSourceLabel,
  isMissingValue,
  normalizeFieldSource,
  positionPnlSource,
  summaryFieldSource,
} from "../src/lib/field_source";

function summary(overrides: Partial<AccountSummary> = {}): AccountSummary {
  return {
    equity: "100000",
    realized: "0",
    unrealized: "0",
    margin_used: "0",
    available: "100000",
    risk_ratio: "0",
    position_count: 0,
    initial_capital: "100000",
    pnl_date: null,
    estimated: false,
    ...overrides,
  };
}

describe("来源归一化与中文标签", () => {
  it("BROKER/DAILY_PNL/DERIVED/ESTIMATE 一一映射，大小写/空白不敏感", () => {
    expect(normalizeFieldSource("BROKER")).toBe("broker");
    expect(normalizeFieldSource(" daily_pnl ")).toBe("daily_pnl");
    expect(normalizeFieldSource("DERIVED")).toBe("derived");
    expect(normalizeFieldSource("ESTIMATE")).toBe("estimate");
  });

  it("未知/空来源归未知，不直出后端原文", () => {
    expect(normalizeFieldSource("SOMETHING_NEW")).toBe("unknown");
    expect(normalizeFieldSource(null)).toBe("unknown");
    expect(normalizeFieldSource(undefined)).toBe("unknown");
    expect(fieldSourceLabel(normalizeFieldSource("SOMETHING_NEW"))).toBe("未知");
  });

  it("标签文案：柜台/日切/推导/估算/未知", () => {
    expect(fieldSourceLabel("broker")).toBe("柜台");
    expect(fieldSourceLabel("daily_pnl")).toBe("日切");
    expect(fieldSourceLabel("derived")).toBe("推导");
    expect(fieldSourceLabel("estimate")).toBe("估算");
    expect(fieldSourceLabel("unknown")).toBe("未知");
  });
});

describe("summaryFieldSource：逐字段读 field_sources", () => {
  it("后端 BROKER/ESTIMATE 原样映射", () => {
    const data = summary({
      field_sources: { equity: "BROKER", unrealized: "ESTIMATE", margin_used: "BROKER" },
      estimated_fields: ["unrealized"],
    });
    expect(summaryFieldSource(data, "equity", data.equity)).toBe("broker");
    expect(summaryFieldSource(data, "unrealized", data.unrealized)).toBe("estimate");
    expect(summaryFieldSource(data, "margin_used", data.margin_used)).toBe("broker");
  });

  it("DAILY_PNL/DERIVED 不被误标成柜台", () => {
    const data = summary({
      field_sources: { equity: "DAILY_PNL", available: "DERIVED" },
    });
    expect(summaryFieldSource(data, "equity", data.equity)).toBe("daily_pnl");
    expect(summaryFieldSource(data, "available", data.available)).toBe("derived");
  });

  it("值为 0 是有效值，来源照常显示（不得当未知）", () => {
    expect(isMissingValue("0")).toBe(false);
    const data = summary({
      margin_used: "0",
      unrealized: "0",
      field_sources: { margin_used: "BROKER", unrealized: "BROKER" },
    });
    expect(summaryFieldSource(data, "margin_used", data.margin_used)).toBe("broker");
    expect(summaryFieldSource(data, "unrealized", data.unrealized)).toBe("broker");
  });

  it("值缺失时来源也是未知（即使后端标了 BROKER）", () => {
    const data = summary({ field_sources: { equity: "BROKER" } });
    expect(summaryFieldSource(data, "equity", null)).toBe("unknown");
    expect(summaryFieldSource(data, "equity", undefined)).toBe("unknown");
    expect(summaryFieldSource(data, "equity", "")).toBe("unknown");
  });

  it("field_sources 缺失时回退 estimated_fields；再回退旧 estimated 字段", () => {
    expect(
      summaryFieldSource(summary({ estimated_fields: ["equity"] }), "equity", "100000"),
    ).toBe("estimate");
    expect(summaryFieldSource(summary({ estimated: true }), "equity", "100000")).toBe("estimate");
    // 旧响应没有 estimated=true：不猜测柜台，标未知
    expect(summaryFieldSource(summary(), "equity", "100000")).toBe("unknown");
    expect(summaryFieldSource(null, "equity", "100000")).toBe("unknown");
  });
});

describe("positionPnlSource：只读后端 float_pnl_source", () => {
  it("BROKER → 柜台；DERIVED → 估算（非柜台权威）", () => {
    expect(positionPnlSource({ float_pnl: "120", float_pnl_source: "BROKER" })).toBe("broker");
    expect(positionPnlSource({ float_pnl: "120", float_pnl_source: "DERIVED" })).toBe("estimate");
  });

  it("缺失来源/缺失值 → 未知；0 有效", () => {
    expect(positionPnlSource({ float_pnl: "120", float_pnl_source: null })).toBe("unknown");
    expect(positionPnlSource({ float_pnl: null, float_pnl_source: "BROKER" })).toBe("unknown");
    expect(positionPnlSource({} as Pick<Position, "float_pnl" | "float_pnl_source">)).toBe(
      "unknown",
    );
    expect(positionPnlSource({ float_pnl: "0", float_pnl_source: "BROKER" })).toBe("broker");
  });
});
