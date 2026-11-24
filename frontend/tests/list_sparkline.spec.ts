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

  it("历史 bar 让位给首个 tick 所在分钟及之后的 tick（与详情分时同规则）", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [3000, 3002],
        today_ts: ["2026-11-13T09:00:00", "2026-11-13T09:05:00"],
      },
      ticks: [
        { ts: Date.parse("2026-11-13T09:03:00"), price: 9999 },
        { ts: Date.parse("2026-11-13T09:05:30"), price: 9998 },
      ],
      now: FRIDAY_10AM,
    });
    // 首个 tick 在 09:03：历史只留 09:00，09:05 让位给 tick，同分钟 tick 覆盖历史。
    expect(result.values).toEqual([3000, 9999, 9998]);
    expect(result.ts).toEqual([
      "2026-11-13T09:00:00",
      "2026-11-13T09:03:00",
      "2026-11-13T09:05:00",
    ]);
    expect(result.live).toBe(true);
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

  it("20:30（夜盘 21:00 开盘前）同样保留刚收盘的当日日盘 tick", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: { today_closes: [], today_ts: [] },
      ticks: [
        // 前一交易日 10:00：在当前交易日窗口（11/12 21:00 起）之外，丢弃。
        { ts: new Date(2026, 10, 12, 10, 0).getTime(), price: 9999 },
        // 当日日盘：20:30 尚未到夜盘开盘（21:00），仍属当前交易日，必须保留。
        { ts: new Date(2026, 10, 13, 9, 30).getTime(), price: 3001 },
        { ts: new Date(2026, 10, 13, 14, 59).getTime(), price: 3002 },
      ],
      now: new Date(2026, 10, 13, 20, 30, 0),
    });
    expect(result.values).toEqual([3001, 3002]);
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

  it("完整交易日 1080 点不被 LIST_SPARKLINE_CAP 截掉左侧", () => {
    // rb 交易日窗口 11/13 21:00 → 11/14 15:00 共 1080 分钟；cap 必须能全部容纳，
    // 否则详情有全量 1m、列表却截掉左侧，走势不一致。
    const values = Array.from({ length: 1080 }, (_, i) => i + 1);
    const ts = values.map((_, i) => localIso(new Date(2026, 10, 13, 21, 0).getTime() + i * 60_000));
    const result = buildListSparkline({
      symbol: "rb",
      item: { today_closes: values, today_ts: ts },
      ticks: [],
      now: new Date(2026, 10, 14, 15, 0, 0),
    });
    expect(result.values).toHaveLength(1080);
    expect(result.values[0]).toBe(1);
    expect(result.values[result.values.length - 1]).toBe(1080);
  });

  it("超过 LIST_SPARKLINE_CAP 时截断到最近 N 点（保留尾部实时走势）", () => {
    // 单个交易日窗口最多 1080 分钟，正常对齐数据不会超过 cap；这里用「时间戳不可对齐」
    // 的退化序列验证截断仍生效（保留尾部、丢弃左侧）。
    const values = Array.from({ length: LIST_SPARKLINE_CAP + 100 }, (_, i) => i + 1);
    const result = buildListSparkline({
      symbol: "rb",
      item: { today_closes: values, today_ts: [], closes: [] },
      ticks: [],
      now: new Date(2026, 10, 13, 20, 30, 0),
    });
    expect(result.values).toHaveLength(LIST_SPARKLINE_CAP);
    expect(result.values[result.values.length - 1]).toBe(LIST_SPARKLINE_CAP + 100);
    expect(result.ts).toEqual([]);
  });

  it("today_ts 混有前一日日盘时只保留当前交易日（旧日历史整段丢弃）", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        // 前一交易日 10:00/10:01 + 当日 09:00/09:05：页面跨日后快照可能还是旧数据。
        today_closes: [9998, 9999, 3000, 3002],
        today_ts: [
          "2026-11-12T10:00:00",
          "2026-11-12T10:01:00",
          "2026-11-13T09:00:00",
          "2026-11-13T09:05:00",
        ],
      },
      ticks: [],
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([3000, 3002]);
    expect(result.ts).toEqual(["2026-11-13T09:00:00", "2026-11-13T09:05:00"]);
    expect(result.live).toBe(false);
  });

  it("历史全是旧交易日的被过滤后，走当前交易日 tick/日线 fallback", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [9998, 9999],
        today_ts: ["2026-11-12T10:00:00", "2026-11-12T10:01:00"],
        closes: [2800, 2900, 3000],
      },
      ticks: [
        { ts: new Date(2026, 10, 13, 9, 30).getTime(), price: 3005 },
        { ts: new Date(2026, 10, 13, 9, 31).getTime(), price: 3006 },
      ],
      now: FRIDAY_10AM,
    });
    // 旧日历史不得混入；当日 tick 保留（lastTs 不再被旧日末根抬到 11/12）。
    expect(result.values).toEqual([3005, 3006]);
    expect(result.ts).toHaveLength(2);
    expect(result.live).toBe(true);
    expect(result.dayStart).toBe(new Date(2026, 10, 13).getTime());
  });

  it("旧日历史被过滤且当日无 tick 时回退日线 closes", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [9998, 9999],
        today_ts: ["2026-11-12T10:00:00", "2026-11-12T10:01:00"],
        closes: [2800, 2900, 3000],
      },
      ticks: [],
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([2800, 2900, 3000]);
    expect(result.ts).toEqual([]);
    expect(result.dayStart).toBeNull();
  });

  it("20:30（夜盘 21:00 开盘前）保留刚收盘的当日日盘历史", () => {
    // 20:30 仍属当前交易日（base=11/13、start=11/12 21:00），当日日盘在窗口内；
    // 21:00 前一日 10:00 的历史在窗口外，必须丢弃。
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [9998, 3000, 3002],
        today_ts: ["2026-11-12T10:00:00", "2026-11-13T09:00:00", "2026-11-13T14:59:00"],
      },
      ticks: [],
      now: new Date(2026, 10, 13, 20, 30, 0),
    });
    expect(result.values).toEqual([3000, 3002]);
    expect(result.ts).toEqual(["2026-11-13T09:00:00", "2026-11-13T14:59:00"]);
    expect(result.dayStart).toBe(new Date(2026, 10, 13).getTime());
  });

  it("21:00 夜盘开盘切到新交易日：当日日盘旧点整段丢弃", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [3000, 3005],
        today_ts: ["2026-11-13T14:59:00", "2026-11-13T21:00:00"],
      },
      ticks: [],
      now: new Date(2026, 10, 13, 21, 0, 0),
    });
    expect(result.values).toEqual([3005]);
    expect(result.ts).toEqual(["2026-11-13T21:00:00"]);
    expect(result.dayStart).toBe(new Date(2026, 10, 14).getTime());
  });

  it("夜盘开盘后（21:00 起）只保留新交易日窗口，当日日盘旧点丢弃", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [3000, 3005],
        today_ts: ["2026-11-13T09:00:00", "2026-11-13T21:00:00"],
      },
      ticks: [],
      now: new Date(2026, 10, 13, 21, 30, 0),
    });
    expect(result.values).toEqual([3005]);
    expect(result.ts).toEqual(["2026-11-13T21:00:00"]);
  });

  it("dayStart 用当前交易日 0 点（夜盘历史跨前一自然日也以交易日为准）", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [3001, 3002],
        today_ts: ["2026-11-17T21:00:00", "2026-11-17T21:01:00"],
      },
      ticks: [],
      now: new Date(2026, 10, 17, 21, 5, 0),
    });
    expect(result.values).toEqual([3001, 3002]);
    // 21:00 后 currentTradingDay 已切到 11/18：base 是次日 0 点，不是历史首点自然日。
    expect(result.dayStart).toBe(new Date(2026, 10, 18).getTime());
  });
});

describe("localIso", () => {
  it("输出 naive 本地时间（与后端 today_ts 解析口径一致）", () => {
    expect(localIso(new Date(2026, 10, 13, 9, 5, 7).getTime())).toBe("2026-11-13T09:05:07");
  });
});

describe("后端 day_start 优先（盘前/休市）", () => {
  it("盘前用 day_start 的上一交易日窗口，保留其历史", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [3000, 3002],
        today_ts: ["2026-11-13 09:00:00", "2026-11-13 09:05:00"],
        day_start: "2026-11-13",
      },
      ticks: [],
      now: new Date(2026, 10, 16, 8, 0), // 周一盘前
    });
    expect(result.values).toEqual([3000, 3002]);
    expect(result.dayStart).toBe(new Date(2026, 10, 13).getTime());
  });

  it("空格格式 today_ts 不因 Date.parse NaN 丢点", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [3000, 3002],
        today_ts: ["2026-11-13 09:00:00", "2026-11-13 09:05:00"],
      },
      ticks: [],
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([3000, 3002]);
    expect(result.ts).toEqual(["2026-11-13 09:00:00", "2026-11-13 09:05:00"]);
  });

  it("day_start 缺失/非法时回退 currentTradingDay", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: {
        today_closes: [3000],
        today_ts: ["2026-11-13T09:00:00"],
        day_start: "not-a-date",
      },
      now: FRIDAY_10AM,
    });
    expect(result.values).toEqual([3000]);
    expect(result.dayStart).toBe(new Date(2026, 10, 13).getTime());
  });

  it("盘前 day_start=上一交易日时，实时 tick 也按该窗口过滤", () => {
    const result = buildListSparkline({
      symbol: "rb",
      item: { today_closes: [], today_ts: [], day_start: "2026-11-13" },
      ticks: [
        // 更早交易日的残留 tick：不在 11/13 交易日窗口（11/12 21:00 起）。
        { ts: new Date(2026, 10, 12, 10, 0).getTime(), price: 9999 },
        { ts: new Date(2026, 10, 13, 9, 30).getTime(), price: 3005 },
      ],
      now: new Date(2026, 10, 16, 8, 0),
    });
    expect(result.values).toEqual([3005]);
    expect(result.dayStart).toBe(new Date(2026, 10, 13).getTime());
  });

  it("无夜盘品种 day_start 窗口从当日日盘开始", () => {
    const result = buildListSparkline({
      symbol: "IF",
      item: {
        today_closes: [4000, 4010],
        today_ts: ["2026-11-13 09:30:00", "2026-11-13 14:59:00"],
        day_start: "2026-11-13",
      },
      ticks: [],
      now: new Date(2026, 10, 16, 8, 0),
    });
    expect(result.values).toEqual([4000, 4010]);
    expect(result.dayStart).toBe(new Date(2026, 10, 13).getTime());
  });
});
