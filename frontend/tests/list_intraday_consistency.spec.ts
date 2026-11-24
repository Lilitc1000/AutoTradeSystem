/** 列表 sparkline 与详情分时一致性（同一份 1m bars + tick 输入）。
 *
 * 展示口径要求：列表卡片走势与详情分时价格线必须来自同一「交易日窗口 + tick cutoff」规则：
 *  - tick 先按当前交易日窗口过滤；
 *  - 有 tick 时历史 bar 只画到首个 tick 所在分钟之前，该分钟及之后用 tick；
 *  - 无 tick 时保留全部当日历史；
 *  - 同一分钟去重、时间升序。
 * 这里直接比较 `buildListSparkline().values` 与 `buildIntraday().points[].price`。
 */
import { describe, expect, it } from "vitest";
import type { BarRow } from "../src/api/market";
import { buildIntraday } from "../src/lib/intraday";
import { buildListSparkline } from "../src/lib/list_sparkline";

function pad(n: number): string {
  return String(n).padStart(2, "0");
}

function localIso(ts: number): string {
  const d = new Date(ts);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` +
    `T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function localTs(month: number, day: number, hour: number, minute: number, second = 0): number {
  return new Date(2026, month - 1, day, hour, minute, second).getTime();
}

function barAt(ts: number, close: number, volume = 10): BarRow {
  return { ts: localIso(ts), open: close, high: close, low: close, close, volume, open_interest: 1 };
}

function bar(month: number, day: number, hour: number, minute: number, close: number, volume = 10): BarRow {
  return barAt(localTs(month, day, hour, minute), close, volume);
}

function itemOf(bars: readonly BarRow[]): { today_closes: number[]; today_ts: string[] } {
  return {
    today_closes: bars.map((b) => Number(b.close)),
    today_ts: bars.map((b) => b.ts),
  };
}

interface Tick {
  ts: number;
  price: number;
  avg: number | null;
  volume?: number;
}

/** 列表 values 必须等于详情 points 的价格序列；ts 的分钟坐标与交易日 base 也必须一致。 */
function expectConsistent(params: {
  symbol: string;
  bars: BarRow[];
  ticks: Tick[];
  now: Date;
  /** 后端 day_start（目标交易日；盘前/休市时可能回退上一交易日）。 */
  dayStart?: string;
}): { listValues: number[]; detailPrices: number[] } {
  const { symbol, bars, ticks, now, dayStart } = params;
  const list = buildListSparkline({
    symbol,
    item: { ...itemOf(bars), day_start: dayStart },
    ticks: ticks.map((tick) => ({ ts: tick.ts, price: tick.price })),
    now,
  });
  const detail = buildIntraday({ symbol, bars1m: bars, ticks, dayStart, now });

  const detailPrices = detail.points.map((point) => point.price);
  expect(list.values).toEqual(detailPrices);
  const listMinutes = list.ts.map((stamp) => Math.floor(Date.parse(stamp) / 60_000));
  const detailMinutes = detail.points.map((point) => Math.floor(point.ts / 60_000));
  expect(listMinutes).toEqual(detailMinutes);
  // 两侧必须用同一 `currentTradingDay`：交易日 base 一致（start/end 由同一函数派生）。
  expect(list.dayStart).toBe(detail.dayStart);
  return { listValues: list.values, detailPrices };
}

describe("列表 sparkline 与详情分时一致", () => {
  it("夜盘：tick 与历史 bar 同分钟时历史让位，价格序列一致", () => {
    const now = new Date(2026, 10, 10, 1, 0); // ag 跨零点夜盘
    const bars = Array.from({ length: 31 }, (_, i) => bar(11, 9, 21, i, 12_600 + i)); // 21:00–21:30
    const ticks: Tick[] = [
      { ts: localTs(11, 9, 21, 30, 30), price: 12_631, avg: null, volume: 1000 },
      { ts: localTs(11, 9, 21, 31, 10), price: 12_632, avg: null, volume: 1010 },
    ];

    const { listValues, detailPrices } = expectConsistent({ symbol: "ag", bars, ticks, now });

    // 21:30 的历史 bar 让位给同分钟 tick：21:00–21:29 + 21:30 + 21:31。
    expect(listValues).toHaveLength(32);
    expect(listValues.slice(0, 30)).toEqual(Array.from({ length: 30 }, (_, i) => 12_600 + i));
    expect(listValues.slice(30)).toEqual([12_631, 12_632]);
    expect(detailPrices.at(-1)).toBe(12_632);

    // 夜盘归属下一个交易日，列表 dayStart 与详情一致（不回退自然日）。
    const list = buildListSparkline({
      symbol: "ag",
      item: itemOf(bars),
      ticks: ticks.map((tick) => ({ ts: tick.ts, price: tick.price })),
      now,
    });
    const detail = buildIntraday({ symbol: "ag", bars1m: bars, ticks, now });
    expect(list.dayStart).toBe(detail.dayStart);
    expect(list.dayStart).toBe(localTs(11, 10, 0, 0));
  });

  it("无 tick：两侧都保留全部当日历史 bars", () => {
    const now = new Date(2026, 10, 10, 10, 0);
    const bars = [
      ...Array.from({ length: 5 }, (_, i) => bar(11, 9, 21, i, 12_600 + i)),
      ...Array.from({ length: 5 }, (_, i) => bar(11, 10, 9, i, 12_700 + i)),
    ];

    const { listValues } = expectConsistent({ symbol: "ag", bars, ticks: [], now });

    expect(listValues).toEqual([12_600, 12_601, 12_602, 12_603, 12_604, 12_700, 12_701, 12_702, 12_703, 12_704]);
  });

  it("超过 600 点：cap 不截掉完整交易日左侧，列表与详情等长一致", () => {
    const now = new Date(2026, 10, 10, 10, 0);
    // 11/9 21:00 起连续 700 根 1m（超过旧 cap 600），全部落在当前交易日窗口内。
    const start = new Date(2026, 10, 9, 21, 0).getTime();
    const bars = Array.from({ length: 700 }, (_, i) => barAt(start + i * 60_000, 12_000 + i));

    const { listValues, detailPrices } = expectConsistent({ symbol: "ag", bars, ticks: [], now });

    expect(listValues).toHaveLength(700);
    expect(detailPrices).toHaveLength(700);
    expect(listValues[0]).toBe(12_000);
    expect(listValues.at(-1)).toBe(12_699);
  });

  it("tick 覆盖历史尾部同分钟：两序列仍逐点一致", () => {
    const now = new Date(2026, 10, 13, 10, 0); // rb 日盘
    const bars = Array.from({ length: 6 }, (_, i) => bar(11, 13, 9, i, 3_000 + i)); // 09:00–09:05
    const ticks: Tick[] = [
      { ts: localTs(11, 13, 9, 5, 20), price: 3_099, avg: null, volume: 500 },
      { ts: localTs(11, 13, 9, 5, 40), price: 3_100, avg: null, volume: 520 },
      { ts: localTs(11, 13, 9, 6, 5), price: 3_101, avg: null, volume: 540 },
    ];

    const { listValues } = expectConsistent({ symbol: "rb", bars, ticks, now });

    // 09:00–09:04 历史 + 09:05（同分钟最后一笔）+ 09:06。
    expect(listValues).toEqual([3_000, 3_001, 3_002, 3_003, 3_004, 3_100, 3_101]);
  });

  it("20:30（夜盘 21:00 开盘前）两侧都用当前交易日窗口：前夜夜盘 + 当日日盘", () => {
    const now = new Date(2026, 10, 13, 20, 30); // 周五 20:30，尚未切交易日
    const bars = [
      bar(11, 12, 21, 0, 3_000), // 前一晚夜盘（周四 21:00，属 11/13 交易日）
      bar(11, 13, 9, 0, 3_010),
      bar(11, 13, 14, 59, 3_020),
    ];

    const { listValues } = expectConsistent({ symbol: "rb", bars, ticks: [], now });

    expect(listValues).toEqual([3_000, 3_010, 3_020]);
  });

  it("21:00 夜盘开盘两侧同时切新交易日：旧日日盘一起丢弃", () => {
    const now = new Date(2026, 10, 13, 21, 0); // 周五 21:00 夜盘开盘
    const bars = [
      bar(11, 13, 9, 0, 3_000),
      bar(11, 13, 14, 59, 3_010),
      bar(11, 13, 21, 0, 3_020),
      bar(11, 13, 21, 1, 3_021),
    ];

    const { listValues } = expectConsistent({ symbol: "rb", bars, ticks: [], now });

    expect(listValues).toEqual([3_020, 3_021]);
  });
});

describe("盘前/休市使用后端 day_start 同一窗口", () => {
  it("盘前 day_start=上一交易日：列表与详情同窗口、同序列", () => {
    // 周一盘前，后端目标日无数据 → 回退上一交易日 11/13（周五）。
    const now = new Date(2026, 10, 16, 8, 0);
    const dayStart = "2026-11-13";
    const bars = [bar(11, 13, 9, 0, 3_000), bar(11, 13, 14, 59, 3_010)];

    const { listValues } = expectConsistent({ symbol: "rb", bars, ticks: [], now, dayStart });

    expect(listValues).toEqual([3_000, 3_010]);
  });

  it("21:00 夜盘边界：day_start=下一交易日，两侧同时切日", () => {
    const now = new Date(2026, 10, 10, 21, 0); // 周二 21:00 → 周三交易日
    const dayStart = "2026-11-11";
    const bars = [bar(11, 10, 21, 0, 3_020), bar(11, 10, 21, 1, 3_021)];

    const { listValues } = expectConsistent({ symbol: "rb", bars, ticks: [], now, dayStart });

    expect(listValues).toEqual([3_020, 3_021]);
  });

  it("周五夜盘 → 下周一：day_start=周一，窗口含周五夜盘且两侧一致", () => {
    const now = new Date(2026, 10, 13, 21, 30); // 周五夜盘
    const dayStart = "2026-11-16"; // 下周一交易日
    const bars = [bar(11, 13, 21, 0, 3_020), bar(11, 13, 21, 30, 3_021)];

    const { listValues } = expectConsistent({ symbol: "rb", bars, ticks: [], now, dayStart });

    expect(listValues).toEqual([3_020, 3_021]);
  });

  it("无夜盘品种盘前：day_start 窗口从当日日盘开始", () => {
    const now = new Date(2026, 10, 16, 8, 0);
    const dayStart = "2026-11-13";
    const bars = [bar(11, 13, 9, 30, 4_000), bar(11, 13, 14, 59, 4_010)];

    const { listValues } = expectConsistent({ symbol: "IF", bars, ticks: [], now, dayStart });

    expect(listValues).toEqual([4_000, 4_010]);
  });
});
