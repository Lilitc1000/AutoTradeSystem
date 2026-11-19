/** Sparkline：时间戳缺失/长度不符时退化均匀分布（不得渲染 NaN 路径）。 */

import { describe, expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import Sparkline from "../src/components/Sparkline.vue";
import { buildListSparkline } from "../src/lib/list_sparkline";

/** 从 "M0.0,12.0 L1.2,10.0 …" 提取每个点的 x（保留 1 位小数精度）。 */
function pathXs(d: string): number[] {
  return d
    .trim()
    .split(/\s+/)
    .map((seg) => Number(seg.slice(1).split(",")[0]))
    .filter((x) => Number.isFinite(x));
}

describe("Sparkline 坐标退化", () => {
  it("ts 为空数组时按均匀分布绘制，不产生 NaN", () => {
    const wrapper = mount(Sparkline, {
      props: {
        values: [1, 2, 3],
        ts: [],
        symbol: "rb",
        dayStart: 1,
      },
    });
    const path = wrapper.get("path").attributes("d");
    expect(path).toBeTruthy();
    expect(path).not.toContain("NaN");
  });

  it("ts 与 values 长度不一致时同样退化", () => {
    const wrapper = mount(Sparkline, {
      props: {
        values: [1, 2, 3],
        ts: ["2026-11-13T09:00:00"],
        symbol: "rb",
        dayStart: 1,
      },
    });
    expect(wrapper.get("path").attributes("d")).not.toContain("NaN");
  });
});

describe("Sparkline 交易分钟坐标（夜盘只占左侧）", () => {
  it("夜盘刚开盘的 tick 落在最左端，而不是按点数铺满全宽", () => {
    // 列表页真实链路：buildListSparkline → Sparkline（symbol/dayStart/ts 全部透传）。
    const night = buildListSparkline({
      symbol: "rb",
      item: { today_closes: [], today_ts: [] },
      ticks: [
        { ts: new Date(2026, 10, 17, 21, 0, 30).getTime(), price: 3001 },
        { ts: new Date(2026, 10, 17, 21, 1, 30).getTime(), price: 3002 },
        { ts: new Date(2026, 10, 17, 21, 2, 30).getTime(), price: 3003 },
      ],
      now: new Date(2026, 10, 17, 21, 3, 0),
    });
    expect(night.dayStart).not.toBeNull();

    const wrapper = mount(Sparkline, {
      props: {
        values: night.values,
        ts: night.ts,
        symbol: "rb",
        dayStart: night.dayStart,
      },
    });
    const xs = pathXs(wrapper.get("path").attributes("d") ?? "");
    expect(xs).toHaveLength(3);
    // 第一点在 0；夜盘 21:00 是交易日第一分钟，整段走势只占总宽度的一小段。
    expect(xs[0]).toBeCloseTo(0, 1);
    expect(Math.max(...xs)).toBeLessThan(10); // width=120，总交易时长 360 分钟
  });
});
