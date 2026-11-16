/** K 线周期选项：后端列表收窄 + 文案推导（30m 必须出现在默认兜底中）。 */

import { describe, expect, it } from "vitest";
import {
  DEFAULT_INTERVALS,
  intervalLabel,
  normalizeIntervals,
} from "../src/lib/intervals";

describe("DEFAULT_INTERVALS", () => {
  it("内置兜底覆盖页面全部周期且包含 30m", () => {
    const keys = DEFAULT_INTERVALS.map((item) => item.key);
    expect(keys).toEqual(["1m", "3m", "5m", "15m", "30m", "60m", "4h", "day"]);
    expect(intervalLabel(DEFAULT_INTERVALS[4])).toBe("30分");
  });
});

describe("intervalLabel", () => {
  it("按分钟数推导中文文案（无需为后端新周期同步硬编码映射）", () => {
    expect(intervalLabel({ key: "1m", minutes: 1 })).toBe("1分");
    expect(intervalLabel({ key: "15m", minutes: 15 })).toBe("15分");
    expect(intervalLabel({ key: "30m", minutes: 30 })).toBe("30分");
    expect(intervalLabel({ key: "60m", minutes: 60 })).toBe("1时");
    expect(intervalLabel({ key: "4h", minutes: 240 })).toBe("4时");
    expect(intervalLabel({ key: "day", minutes: 1440 })).toBe("日线");
  });

  it("非法分钟数退回 key，不显示 NaN", () => {
    expect(intervalLabel({ key: "odd", minutes: 0 })).toBe("odd");
    expect(intervalLabel({ key: "odd", minutes: Number.NaN })).toBe("odd");
  });
});

describe("normalizeIntervals", () => {
  it("只接受 key/minutes 合法的条目", () => {
    expect(
      normalizeIntervals([
        { key: "1m", minutes: 1 },
        { key: "30m", minutes: "30" },
        null,
        { key: "", minutes: 5 },
        { key: "bad", minutes: 0 },
        { minutes: 10 },
      ]),
    ).toEqual([
      { key: "1m", minutes: 1 },
      { key: "30m", minutes: 30 },
    ]);
  });

  it("非数组响应返回空（调用方保留内置默认）", () => {
    expect(normalizeIntervals(undefined)).toEqual([]);
    expect(normalizeIntervals({})).toEqual([]);
  });
});
