/** 列表 sparkline 数据合并：历史 today_closes + 实时 tickSeries。 */

import { describe, expect, it } from "vitest";
import { buildListSparkline, LIST_SPARKLINE_CAP, localIso } from "../src/lib/list_sparkline";

const FRIDAY_10AM = new Date(2026, 10, 13, 10, 0, 0); // 2026-11-13 周五日盘

describe("buildListSparkline", () => {
  it("历史后追加晚于最后一根的实时 tick，同一分钟只取最后一个价格", () => {
    const baseTs = "2026-11-13T09:05:00";
    const tickBase = Date.parse(baseTs);
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [3000, 3002],
        today_ts: ["2026-11-13T09:00:00", baseTs],
      },
      ticks: [
        { ts: tickBase + 60_000, price: 3005 },
        { ts: tickBase + 60_000 + 30_000, price: 3006 },
        { ts: tickBase + 120_000, price: 3004 },
      ],
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([3000, 3002, 3006, 3004]);
    expect(result.ts).toHaveLength(4);
    expect(result.live).toBe(true);
  });

  it("实时 tick 不得早于历史末根（历史已覆盖的分钟不重复画）", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [3000, 3002],
        today_ts: ["2026-11-13T09:00:00", "2026-11-13T09:05:00"],
      },
      ticks: [
        { ts: Date.parse("2026-11-13T09:03:00"), price: 9999 },
        { ts: Date.parse("2026-11-13T09:05:00"), price: 9998 },
      ],
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([3000, 3002]);
    expect(result.live).toBe(false);
  });

  it("夜盘 21:00 tick 的时间戳是真实本地时间（不是 1970 的分钟序号）", () => {
    // 夜盘刚开盘：无历史、只有 21:00–21:02 三分钟的实时 tick。
    // ❌ 曾经的 bug：把「分钟序号」当 epoch ms 传给 localIso，ts 变成 1970-01-01，
    //    Sparkline 交易分钟定位失败后退化成均匀分布（整条曲线占满全宽）。
    const nightTicks = [
      { ts: new Date(2026, 10, 17, 21, 0, 30).getTime(), price: 3001 },
      { ts: new Date(2026, 10, 17, 21, 1, 10).getTime(), price: 3002 },
      { ts: new Date(2026, 10, 17, 21, 2, 10).getTime(), price: 3003 },
    ];
    const result = buildListSparkline({
      symbol: "rb",
      item: { today_closes: [], today_ts: [] },
      ticks: nightTicks,
      now: new Date(2026, 10, 17, 21, 3, 0),
    });
    expect(result.values).toEqual([3001, 3002, 3003]);
    expect(result.ts).toHaveLength(3);
    expect(result.ts[0]).toBe("2026-11-17T21:00:00");
    expect(result.ts[result.ts.length - 1]).toBe("2026-11-17T21:02:00");
    expect(result.ts.join("|")).not.toContain("1970");
    // 解析回 epoch 仍落在夜盘开盘附近（可被交易分钟坐标定位）。
    expect(Date.parse(result.ts[0])).toBe(new Date(2026, 10, 17, 21, 0).getTime());
  });

  it("无历史时用当前交易日窗口过滤 tickSeries（不混入其他交易日）", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: { today_closes: [], today_ts: [] },
      ticks: [
        // 前一交易日：不得混入
        { ts: new Date(2026, 10, 12, 10, 0).getTime(), price: 1 },
        { ts: new Date(2026, 10, 13, 9, 30).getTime(), price: 3001 },
        { ts: new Date(2026, 10, 13, 9, 31).getTime(), price: 3002 },
      ],
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([3001, 3002]);
    expect(result.ts).toHaveLength(2);
    expect(result.live).toBe(true);
  });

  it("非法价格/时间被忽略", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: { today_closes: [3000], today_ts: ["2026-11-13T09:00:00"], closes: [] },
      ticks: [
        { ts: Number.NaN, price: 3001 },
        { ts: Date.parse("2026-11-13T09:06:00"), price: 0 },
        { ts: Date.parse("2026-11-13T09:07:00"), price: Number.NaN },
      ],
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([3000]);
  });

  it("历史时间戳缺失时退化为数值序列，并按交易日窗口过滤 tick", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: { today_closes: [3000, 3001], today_ts: [] },
      ticks: [
        // 上一交易日残留：无对齐历史 ts 无法用「末根」定位，必须靠交易日窗口排除。
        { ts: new Date(2026, 10, 12, 10, 0).getTime(), price: 9999 },
        { ts: new Date(2026, 10, 13, 9, 30).getTime(), price: 3005 },
      ],
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([3000, 3001, 3005]);
    expect(result.ts).toEqual([]); // 无对齐时间戳 → Sparkline 退化均匀分布
    expect(result.live).toBe(true);
  });

  it("历史时间戳长度不一致时同样按交易日窗口过滤 tick", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [3000, 3001],
        // 比 closes 少一个：无法与末根对齐，只能按当前交易日窗口过滤。
        today_ts: ["2026-11-13T09:00:00"],
      },
      ticks: [
        { ts: new Date(2026, 10, 12, 10, 0).getTime(), price: 9999 },
        { ts: new Date(2026, 10, 13, 9, 30).getTime(), price: 3005 },
      ],
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([3000, 3001, 3005]);
    expect(result.ts).toEqual([]);
    expect(result.live).toBe(true);
  });

  it("无当日分时也无 tick 时回退日线 closes（保留原有预览）", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: { today_closes: [], today_ts: [], closes: [2800, 2900, 3000] },
      ticks: [],
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([2800, 2900, 3000]);
    expect(result.ts).toEqual([]);
    expect(result.live).toBe(false);
  });

  it("总点数限制在 LIST_SPARKLINE_CAP（保留最近走势）", () => {
    const values = Array.from({ length: LIST_SPARKLINE_CAP + 100 }, (_, i) => i + 1);
    const ts = values.map((_, i) => localIso(new Date(2026, 10, 13, 9, 0).getTime() + i * 60_000));
    const result = buildListSparkline({
      symbol: "rb",
      item: { today_closes: values, today_ts: ts },
      ticks: [],
      now: FRIDAY_10AM,
    });
    expect(result.values).toHaveLength(LIST_SPARKLINE_CAP);
    expect(result.values[result.values.length - 1]).toBe(LIST_SPARKLINE_CAP + 100);
  });
});

describe("localIso", () => {
  it("输出 naive 本地时间（与后端 today_ts 解析口径一致）", () => {
    expect(localIso(new Date(2026, 10, 13, 9, 5, 7).getTime())).toBe("2026-11-13T09:05:07");
  });
});
