/** 分时序列构建（F-72）：历史 1m bars 填充 + 实时 tick 接续。
 *
 * 关键回归点：
 * - tick 非空时**不能**丢掉历史 bars（夜盘 21:00 到订阅前左侧空白）；
 * - 只保留当前/最近交易日，不混往日；
 * - tick 与 bar 同分钟不重复画点；
 * - 量为分钟差分（tick.volume 是当日累计），均价线跨 bars/tick 连续。
 */
import { describe, expect, it } from "vitest";
import type { BarRow } from "../src/api/market";
import { buildIntraday, INTRADAY_BAR_WINDOW } from "../src/lib/intraday";

/** 本地时间 ISO（无时区）——buildIntraday 用本地 getHours 归属时段，时区无关。 */
function iso(month: number, day: number, hour: number, minute: number): string {
  const p = (n: number) => String(n).padStart(2, "0");
  return `2026-${p(month)}-${p(day)}T${p(hour)}:${p(minute)}:00`;
}

function localTs(month: number, day: number, hour: number, minute: number, second = 0): number {
  return new Date(2026, month - 1, day, hour, minute, second).getTime();
}

function bar(month: number, day: number, hour: number, minute: number, close: number, volume = 10): BarRow {
  return {
    ts: iso(month, day, hour, minute),
    open: close,
    high: close,
    low: close,
    close,
    volume,
    open_interest: 1,
  };
}

/** 11-09 日盘 09:00-09:04（确立交易日），用于夜盘归属。 */
function dayBars(month = 11, day = 9): BarRow[] {
  return [0, 1, 2, 3, 4].map((i) => bar(month, day, 9, i, 12_000 + i));
}

/** 11-09 夜盘 21:00-21:04。 */
function nightBars(month = 11, day = 9, startPrice = 12_600): BarRow[] {
  return [0, 1, 2, 3, 4].map((i) => bar(month, day, 21, i, startPrice + i));
}

describe("F-72 夜盘分时历史填充", () => {
  it("tick 非空时仍用 1m bars 填充订阅前时段（21:00 起）", () => {
    const now = new Date(2026, 10, 10, 1, 0);
    const result = buildIntraday({
      symbol: "ag",
      bars1m: [...dayBars(), ...nightBars()],
      ticks: [
        { ts: localTs(11, 9, 23, 24, 5), price: 12_700, avg: null, volume: 1000 },
        { ts: localTs(11, 9, 23, 25, 5), price: 12_702, avg: null, volume: 1030 },
      ],
      now,
    });

    expect(result.barsPoints).toBe(5);
    expect(result.tickPoints).toBe(2);
    expect(result.points).toHaveLength(7);
    // 左侧从夜盘开盘 21:00 开始，而不是订阅后的 23:24
    expect(result.points[0].ts).toBe(localTs(11, 9, 21, 0));
    expect(result.points[0].price).toBe(12_600);
    // 交易日 = 11-10（夜盘归属下一个交易日）
    expect(result.dayStart).toBe(localTs(11, 10, 0, 0));
    expect([...result.points].sort((a, b) => a.ts - b.ts)).toEqual(result.points);
  });

  it("不混入往日 bar（前一自然日/上一交易日）", () => {
    const now = new Date(2026, 10, 10, 1, 0);
    const result = buildIntraday({
      symbol: "ag",
      bars1m: [...dayBars(11, 8), ...dayBars(11, 9), ...nightBars()],
      ticks: [{ ts: localTs(11, 9, 23, 24, 5), price: 12_700, avg: null, volume: 1000 }],
      now,
    });
    const firstAllowed = localTs(11, 9, 21, 0);
    expect(result.points.every((point) => point.ts >= firstAllowed)).toBe(true);
    expect(result.points.some((point) => point.ts === localTs(11, 8, 9, 0))).toBe(false);
  });

  it("tick 与 bar 同分钟时不重复（历史 bar 让位给 tick）", () => {
    const now = new Date(2026, 10, 10, 1, 0);
    const bars = [...dayBars(), ...nightBars()];
    const result = buildIntraday({
      symbol: "ag",
      bars1m: [...bars, bar(11, 9, 21, 5, 12_606)], // 与首个 tick 同一分钟
      ticks: [{ ts: localTs(11, 9, 21, 5, 30), price: 12_607, avg: null, volume: 1000 }],
      now,
    });
    const minutes = result.points.map((point) => Math.floor(point.ts / 60_000));
    expect(new Set(minutes).size).toBe(minutes.length);
    expect(result.points[result.points.length - 1].price).toBe(12_607);
  });

  it("无 tick 时回退最近交易日 bars，且不混更早交易日", () => {
    const now = new Date(2026, 10, 7, 12, 0); // 周六休市
    const result = buildIntraday({
      symbol: "ag",
      bars1m: [...dayBars(11, 5), ...dayBars(11, 6), ...nightBars(11, 6)],
      ticks: [],
      now,
    });
    expect(result.tickPoints).toBe(0);
    expect(result.points.length).toBe(5);
    expect(result.points[0].ts).toBe(localTs(11, 6, 21, 0));
  });
});

describe("分时 tick 按交易分钟聚合", () => {
  it("同一分钟 10 个 tick 只出 1 点，价格/均价/量取最后一笔", () => {
    const now = new Date(2026, 10, 10, 1, 0);
    const ticks = Array.from({ length: 10 }, (_, i) => ({
      ts: localTs(11, 9, 23, 24, 5 + i * 5),
      price: 12_700 + i,
      avg: 12_650 + i,
      volume: 1000 + i * 10,
    }));

    const result = buildIntraday({ symbol: "ag", ticks, now });

    expect(result.tickPoints).toBe(1);
    expect(result.points).toHaveLength(1);
    expect(result.points[0]).toMatchObject({ price: 12_709, avg: 12_659 });
    // 只有 tick（无历史 bars）时首点量不堆全天累计。
    expect(result.points[0].volume).toBe(0);
  });

  it("新分钟才追加点，同分钟与历史 bar 不重复", () => {
    const now = new Date(2026, 10, 10, 1, 0);
    const result = buildIntraday({
      symbol: "ag",
      bars1m: [...dayBars(), ...nightBars(), bar(11, 9, 21, 5, 12_606)],
      ticks: [
        { ts: localTs(11, 9, 21, 5, 10), price: 12_607, avg: null, volume: 100 },
        { ts: localTs(11, 9, 21, 5, 40), price: 12_608, avg: null, volume: 120 },
        { ts: localTs(11, 9, 21, 6, 5), price: 12_609, avg: null, volume: 150 },
      ],
      now,
    });

    const minutes = result.points.map((point) => Math.floor(point.ts / 60_000));
    expect(new Set(minutes).size).toBe(minutes.length);
    const tickPoints = result.points.filter((point) => point.ts >= localTs(11, 9, 21, 5));
    expect(tickPoints).toHaveLength(2);
    // 同一分钟最后一笔价格；下一分钟才是新点。
    expect(tickPoints[0].price).toBe(12_608);
    expect(tickPoints[1].price).toBe(12_609);
  });

  it("上一交易日的残留 tick 不掺入当前分时", () => {
    const now = new Date(2026, 10, 10, 1, 0);
    const result = buildIntraday({
      symbol: "ag",
      bars1m: [...dayBars(), ...nightBars()],
      ticks: [
        { ts: localTs(11, 8, 9, 30, 5), price: 9_999, avg: null, volume: 1 },
        { ts: localTs(11, 9, 23, 24, 5), price: 12_700, avg: null, volume: 1000 },
      ],
      now,
    });

    expect(result.dayStart).toBe(localTs(11, 10, 0, 0));
    expect(result.tickPoints).toBe(1);
    expect(result.points.some((point) => point.price === 9_999)).toBe(false);
  });

  it("目标交易日以 currentTradingDay 为准，不因旧 tick 改写", () => {
    const now = new Date(2026, 10, 10, 1, 0);
    const result = buildIntraday({
      symbol: "ag",
      bars1m: nightBars(),
      ticks: [{ ts: localTs(11, 8, 9, 30, 5), price: 9_999, avg: null, volume: 1 }],
      now,
    });

    // 旧 tick 被窗口过滤后仍以当前交易日为目标，而不是 ticks[0] 所在交易日。
    expect(result.dayStart).toBe(localTs(11, 10, 0, 0));
    expect(result.tickPoints).toBe(0);
    expect(result.barsPoints).toBe(5);
  });
});

describe("分时量/均价口径", () => {
  it("tick 首点量用累计量差分，均价线跨 bars/tick 连续", () => {
    const now = new Date(2026, 10, 10, 1, 0);
    const bars = [...dayBars(), ...nightBars()]; // 每根 volume=10，夜盘 5 根
    const result = buildIntraday({
      symbol: "ag",
      bars1m: bars,
      ticks: [
        { ts: localTs(11, 9, 21, 5, 5), price: 12_610, avg: null, volume: 120 },
        { ts: localTs(11, 9, 21, 6, 5), price: 12_620, avg: null, volume: 150 },
      ],
      now,
    });
    const tickPoints = result.points.filter((point) => point.ts >= localTs(11, 9, 21, 5));
    // 夜盘 bars 累计 50 → 首 tick 差分 120-50=70；次 tick 150-120=30
    expect(tickPoints[0].volume).toBe(70);
    expect(tickPoints[1].volume).toBe(30);
    // 均价 = 累计 VWAP（12,600×10 … + 12,610×70）/ 120
    const expected = (12_600 + 12_601 + 12_602 + 12_603 + 12_604) * 10 + 12_610 * 70;
    expect(tickPoints[0].avg).toBeCloseTo(expected / 120, 6);
    expect(tickPoints[1].avg).not.toBeNull();
  });

  it("无 tick 时均价为 bars 累计 VWAP", () => {
    const now = new Date(2026, 10, 10, 1, 0);
    const result = buildIntraday({
      symbol: "ag",
      bars1m: [...dayBars(), ...nightBars()],
      now,
    });
    expect(result.points[0].avg).toBe(12_600);
    expect(result.points[4].avg).toBe(12_602);
  });

  it("只有 tick（bars 未加载）时也能出图，首点量不堆全天累计", () => {
    const now = new Date(2026, 10, 10, 1, 0);
    const result = buildIntraday({
      symbol: "ag",
      ticks: [
        { ts: localTs(11, 9, 23, 24, 5), price: 12_700, avg: 12_650, volume: 50_000 },
        { ts: localTs(11, 9, 23, 25, 5), price: 12_702, avg: 12_651, volume: 50_030 },
      ],
      now,
    });
    expect(result.barsPoints).toBe(0);
    expect(result.points).toHaveLength(2);
    expect(result.points[0].volume).toBe(0);
    expect(result.points[1].volume).toBe(30);
    expect(result.points[1].avg).toBe(12_651);
  });
});

describe("分时输入窗口化（夜盘高频不再扫全量 20k）", () => {
  it("20k 1m bars 只消费最近窗口：当前交易日结果与仅传尾部一致", () => {
    const now = new Date(2026, 10, 18, 10, 30, 0);
    const pad = (n: number) => String(n).padStart(2, "0");
    const fmt = (ms: number): string => {
      const d = new Date(ms);
      return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:00`;
    };
    const end = now.getTime();
    const all: BarRow[] = Array.from({ length: 20_000 }, (_, index) => {
      const close = 3000 + (index % 100);
      return {
        ts: fmt(end - (20_000 - index) * 60_000),
        open: close,
        high: close,
        low: close,
        close,
        volume: 10,
        open_interest: 1,
      };
    });

    const full = buildIntraday({ symbol: "rb", bars1m: all, now });
    const tail = buildIntraday({
      symbol: "rb",
      bars1m: all.slice(-INTRADAY_BAR_WINDOW),
      now,
    });

    expect(full.points).toEqual(tail.points);
    expect(full.dayStart).toBe(tail.dayStart);
    expect(full.points.length).toBeGreaterThan(0);
  });
});

describe("day_start 优先（盘前/休市边界）", () => {
  it("盘前传入 day_start=上一交易日：详情用同一窗口，保留该日 bars", () => {
    const result = buildIntraday({
      symbol: "rb",
      bars1m: [bar(11, 13, 9, 0, 3_000), bar(11, 13, 14, 59, 3_010)],
      ticks: [],
      dayStart: "2026-11-13",
      now: new Date(2026, 10, 16, 8, 0), // 周一盘前
    });
    expect(result.dayStart).toBe(localTs(11, 13, 0, 0));
    expect(result.points.map((point) => point.price)).toEqual([3_000, 3_010]);
    expect(result.points[0].ts).toBe(localTs(11, 13, 9, 0));
  });

  it("day_start 缺失/非法时回退 currentTradingDay", () => {
    const result = buildIntraday({
      symbol: "rb",
      bars1m: [bar(11, 13, 9, 0, 3_000)],
      dayStart: "bad",
      now: new Date(2026, 10, 13, 10, 0),
    });
    expect(result.dayStart).toBe(localTs(11, 13, 0, 0));
    expect(result.points).toHaveLength(1);
  });

  it("空格格式 bars ts 可解析（不因 Date.parse NaN 丢点）", () => {
    const result = buildIntraday({
      symbol: "rb",
      bars1m: [
        { ts: "2026-11-13 09:00:00", open: 3_000, high: 3_000, low: 3_000, close: 3_000, volume: 5, open_interest: 1 },
      ],
      dayStart: "2026-11-13",
      now: new Date(2026, 10, 13, 10, 0),
    });
    expect(result.points).toHaveLength(1);
    expect(result.points[0].ts).toBe(localTs(11, 13, 9, 0));
  });
});
