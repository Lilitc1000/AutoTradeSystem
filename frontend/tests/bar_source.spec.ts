/** CTP-E bar 来源/完整性徽标与 canonical 事件提示（纯函数）。 */

import { describe, expect, it } from "vitest";
import type { BarRow } from "../src/api/market";
import {
  barPartialHint,
  barSourceDisplay,
  describeBarEvent,
} from "../src/lib/bar_source";
import { normalizeBarSource } from "../src/lib/realtime_bar";

function bar(overrides: Partial<BarRow> = {}): BarRow {
  return {
    ts: "2026-11-22T09:30:00",
    open: 3000,
    high: 3005,
    low: 2995,
    close: 3002,
    volume: 10,
    open_interest: 100,
    ...overrides,
  };
}

describe("bar 来源徽标", () => {
  it("CTP canonical → CTP；SIM 下 TQ → TQ", () => {
    expect(barSourceDisplay(bar({ source: "ctp" }), { environment: "LIVE" })).toMatchObject({
      key: "ctp",
      label: "CTP",
      type: "primary",
    });
    expect(barSourceDisplay(bar({ source: "tq" }), { environment: "SIM" })).toMatchObject({
      key: "tq",
      label: "TQ",
      type: "info",
    });
  });

  it("LIVE canonical 为 TQ 必须标 TQ 回退，不得显示 CTP", () => {
    const display = barSourceDisplay(bar({ source: "tq" }), { environment: "LIVE" });
    expect(display.key).toBe("tq_fallback");
    expect(display.label).toBe("TQ 回退");
    expect(display.label).not.toContain("CTP");
    expect(display.type).toBe("warning");
    expect(display.warn).toBe(true);
  });

  it("partial 按周期提示，且优先于来源；tick 兜底单独提示", () => {
    const partial = barSourceDisplay(bar({ source: "tq", partial: true }), {
      environment: "LIVE",
      interval: "5m",
    });
    expect(partial.key).toBe("partial");
    expect(partial.label).toBe("不完整");
    expect(partial.note).toContain("5 分钟数据不完整");

    const tick = barSourceDisplay(bar({ source: "tick", provisional: true }), {
      environment: "LIVE",
    });
    expect(tick.label).toBe("TQ");
    expect(tick.note).toContain("实时逐笔估算");
  });

  it("无 source 的 REST 历史行显示历史 K 线，不冒充 CTP/TQ", () => {
    expect(barSourceDisplay(bar()).label).toBe("历史 K 线");
    expect(barSourceDisplay(bar()).key).toBe("history");
    expect(barSourceDisplay(bar({ source: "tdx" })).note).toContain("通达信");
    expect(barSourceDisplay(null).label).toBe("历史 K 线");
  });

  it("周期提示按周期扩展：day 沿用日线文案", () => {
    expect(barPartialHint("day")).toBe("日线数据不完整");
    expect(barPartialHint("15m")).toBe("15 分钟数据不完整");
    expect(barPartialHint("4h")).toBe("4 小时数据不完整");
  });

  it("后端 source 只接受允许集合，未知值不猜", () => {
    expect(normalizeBarSource("CTP")).toBe("ctp");
    expect(normalizeBarSource("tq_fallback")).toBeNull();
    expect(normalizeBarSource("evil")).toBeNull();
    expect(normalizeBarSource(null)).toBeNull();
  });
});

describe("canonical 缺口/迟到事件提示", () => {
  it("冲突与落盘跳过分别生成非阻塞文案", () => {
    const conflict = describeBarEvent({
      symbol: "rb",
      ts: "2026-11-22T09:31:00",
      interval_minutes: 1,
      source: "tq",
      action: "overwrite",
    });
    expect(conflict).toMatchObject({ kind: "conflict", symbol: "rb", interval: "1m" });
    expect(conflict?.text).toContain("保留首个正式来源");

    const skipped = describeBarEvent({
      event: "BAR_PERSIST_SKIPPED_EXISTING",
      symbol: "rb",
      interval: "1m",
      source: "ctp",
      ts: "2026-11-22T09:31:00",
    });
    expect(skipped).toMatchObject({ kind: "skipped", interval: "1m" });
    expect(skipped?.text).toContain("未覆盖");
  });

  it("缺 symbol/未知结构返回 null（不编造提示）", () => {
    expect(describeBarEvent({ ts: "2026-11-22T09:31:00" })).toBeNull();
    expect(describeBarEvent(null)).toBeNull();
    expect(describeBarEvent({ symbol: "rb" })).toBeNull();
  });
});
