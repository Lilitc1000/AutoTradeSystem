/** 交易时段表（F-113）：无夜盘品种、中金所日盘收盘差异、交易分钟坐标。

规则依据见 `src/lib/trading_sessions.ts` 顶部注释：
- CY 棉纱、rr 粳米有夜盘（21:00-23:00），不再列入无夜盘表；
- 中金所股指 IF/IC/IH/IM 日盘 15:00 收盘，国债 T/TF/TS/TL 15:15 收盘；
- 夜盘 bar 跨零点按交易分钟连续，坐标只依赖时钟，不依赖星期/自然日。
*/

import { describe, expect, it } from "vitest";
import {
  currentTradingDay,
  isNightSymbol,
  parseDayStart,
  parseLocalTimestamp,
  sessionLayout,
  toTradingMinute,
  tradingDaySignature,
  tradingDayWindow,
  tradingSpans,
} from "../src/lib/trading_sessions";

/** 本地时间构造时间戳；被测函数同样用本地 getHours/getMinutes，时区无关。 */
function at(year: number, month: number, date: number, hour: number, minute: number): number {
  return new Date(year, month - 1, date, hour, minute).getTime();
}

describe("无夜盘品种表", () => {
  it("CY 棉纱 / rr 粳米有夜盘（21:00-23:00）", () => {
    for (const symbol of ["CY", "rr"]) {
      expect(isNightSymbol(symbol)).toBe(true);
      expect(tradingSpans(symbol)[0]).toEqual({ startClock: 1260, endClock: 1380, night: true });
    }
  });

  it("其余无夜盘品种保持不变", () => {
    const noNight = [
      "IF", "IC", "IH", "IM", "T", "TF", "TS", "TL",
      "UR", "PK", "CJ",
      "jd", "fb", "bb", "lh", "lg",
      "wr", "ec",
    ];
    for (const symbol of noNight) {
      expect(isNightSymbol(symbol), symbol).toBe(false);
      expect(tradingSpans(symbol).some((s) => s.night), symbol).toBe(false);
    }
  });

  it("夜盘三档收盘不变", () => {
    expect(tradingSpans("rb")[0]).toEqual({ startClock: 1260, endClock: 1380, night: true });
    expect(tradingSpans("cu")[0]).toEqual({ startClock: 1260, endClock: 1500, night: true });
    expect(tradingSpans("au")[0]).toEqual({ startClock: 1260, endClock: 1590, night: true });
  });
});

describe("中金所日盘收盘", () => {
  it("国债 T/TF/TS/TL 日盘到 15:15", () => {
    for (const symbol of ["T", "TF", "TS", "TL"]) {
      expect(tradingSpans(symbol)).toEqual([
        { startClock: 570, endClock: 690, night: false },
        { startClock: 780, endClock: 915, night: false },
      ]);

      const layout = sessionLayout(symbol);
      expect(layout.total).toBe(255);
      expect(layout.ticks).toEqual([
        { idx: 0, label: "09:30" },
        { idx: 120, label: "13:00" },
        { idx: 255, label: "15:15" },
      ]);

      // 15:15 bar 可映射，15:16 已非交易
      expect(toTradingMinute(symbol, at(2026, 11, 6, 15, 15))).toBe(255);
      expect(toTradingMinute(symbol, at(2026, 11, 6, 15, 16))).toBeNull();
    }
  });

  it("股指 IF/IC/IH/IM 日盘仍 15:00 收盘", () => {
    for (const symbol of ["IF", "IC", "IH", "IM"]) {
      const layout = sessionLayout(symbol);
      expect(layout.total).toBe(240);
      expect(layout.ticks[layout.ticks.length - 1]).toEqual({ idx: 240, label: "15:00" });

      expect(toTradingMinute(symbol, at(2026, 11, 6, 15, 0))).toBe(240);
      expect(toTradingMinute(symbol, at(2026, 11, 6, 15, 1))).toBeNull();
    }
  });

  it("日盘边界与午休压缩映射正确", () => {
    expect(toTradingMinute("T", at(2026, 11, 6, 9, 30))).toBe(0);
    expect(toTradingMinute("T", at(2026, 11, 6, 11, 30))).toBe(120);
    expect(toTradingMinute("T", at(2026, 11, 6, 11, 31))).toBeNull();
    expect(toTradingMinute("T", at(2026, 11, 6, 13, 0))).toBe(120);
    expect(toTradingMinute("T", at(2026, 11, 6, 15, 15))).toBe(255);
  });
});

describe("sessionLayout", () => {
  it("夜盘 + 商品日盘：时段首尾相接，刻度只标起点与收盘", () => {
    // CY 21:00-23:00 + 09:00-10:15 / 10:30-11:30 / 13:30-15:00
    const layout = sessionLayout("CY");
    expect(layout.total).toBe(345);
    expect(layout.spans.map((s) => [s.fromIdx, s.toIdx])).toEqual([
      [0, 120],
      [120, 195],
      [195, 255],
      [255, 345],
    ]);
    expect(layout.ticks).toEqual([
      { idx: 0, label: "21:00" },
      { idx: 120, label: "09:00" },
      { idx: 195, label: "10:30" },
      { idx: 255, label: "13:30" },
      { idx: 345, label: "15:00" },
    ]);
    expect(toTradingMinute("CY", at(2026, 11, 6, 21, 30))).toBe(30);
    expect(toTradingMinute("CY", at(2026, 11, 6, 10, 15))).toBe(195);
    expect(toTradingMinute("CY", at(2026, 11, 6, 13, 30))).toBe(255);
  });
});

describe("夜盘跨零点与周五", () => {
  it("有色金属夜盘跨零点坐标连续（cu 21:00→次日 01:00）", () => {
    expect(toTradingMinute("cu", at(2026, 11, 6, 21, 0))).toBe(0);
    expect(toTradingMinute("cu", at(2026, 11, 6, 23, 0))).toBe(120);
    expect(toTradingMinute("cu", at(2026, 11, 7, 0, 0))).toBe(180);
    expect(toTradingMinute("cu", at(2026, 11, 7, 1, 0))).toBe(240);
    expect(toTradingMinute("cu", at(2026, 11, 7, 1, 1))).toBeNull();
  });

  it("贵金属/原油夜盘到次日 02:30", () => {
    expect(toTradingMinute("au", at(2026, 11, 7, 2, 30))).toBe(330);
    expect(toTradingMinute("au", at(2026, 11, 7, 2, 31))).toBeNull();
  });

  it("23:00 收盘品种跨零点后不再有夜盘 bar", () => {
    expect(toTradingMinute("CY", at(2026, 11, 6, 23, 0))).toBe(120);
    expect(toTradingMinute("CY", at(2026, 11, 6, 23, 1))).toBeNull();
    expect(toTradingMinute("CY", at(2026, 11, 7, 0, 30))).toBeNull();
  });

  it("周五夜盘坐标与下周一同一时钟一致（坐标只依赖时钟）", () => {
    const fridayNight = toTradingMinute("rb", at(2026, 11, 6, 21, 30));
    const mondayNight = toTradingMinute("rb", at(2026, 11, 9, 21, 30));
    expect(fridayNight).toBe(30);
    expect(mondayNight).toBe(30);
  });

  it("周五夜盘延续到周六凌晨仍归属夜盘段（不因周末偏移）", () => {
    expect(toTradingMinute("cu", at(2026, 11, 7, 0, 30))).toBe(210);
  });

  it("currentTradingDay 周五 21:30 夜盘归下一自然日（周末不顺延）", () => {
    const day = currentTradingDay("rb", new Date(2026, 10, 6, 21, 30));
    expect(day.base).toBe(new Date(2026, 10, 7).getTime());
    expect(day.start).toBe(new Date(2026, 10, 6, 21, 0).getTime());
    expect(day.end).toBe(new Date(2026, 10, 7, 15, 0).getTime());
    expect(day.label).toBe("11/7");
  });

  it("currentTradingDay 对国债结束于 15:15", () => {
    const day = currentTradingDay("T", new Date(2026, 10, 6, 10, 0));
    expect(day.start).toBe(new Date(2026, 10, 6, 9, 30).getTime());
    expect(day.end).toBe(new Date(2026, 10, 6, 15, 15).getTime());
  });
});

describe("交易日切换边界（21:00 夜盘开盘，主流期货软件口径）", () => {
  it("夜盘品种 20:30 / 20:59 仍属当前交易日", () => {
    for (const minute of [30, 59]) {
      const day = currentTradingDay("rb", new Date(2026, 10, 13, 20, minute));
      expect(day.base, `20:${minute}`).toBe(new Date(2026, 10, 13).getTime());
      expect(day.start, `20:${minute}`).toBe(new Date(2026, 10, 12, 21, 0).getTime());
      expect(day.end, `20:${minute}`).toBe(new Date(2026, 10, 13, 15, 0).getTime());
      expect(day.label, `20:${minute}`).toBe("11/13");
    }
  });

  it("夜盘品种 21:00 整点切到下一交易日", () => {
    const day = currentTradingDay("rb", new Date(2026, 10, 13, 21, 0));
    expect(day.base).toBe(new Date(2026, 10, 14).getTime());
    expect(day.start).toBe(new Date(2026, 10, 13, 21, 0).getTime());
    expect(day.end).toBe(new Date(2026, 10, 14, 15, 0).getTime());
    expect(day.label).toBe("11/14");
  });

  it("无夜盘品种 20:30 / 21:00 都不切交易日", () => {
    for (const symbol of ["IF", "T"]) {
      for (const hour of [20, 21]) {
        const day = currentTradingDay(symbol, new Date(2026, 10, 13, hour, 30));
        expect(day.base, `${symbol} ${hour}:30`).toBe(new Date(2026, 10, 13).getTime());
        expect(day.label, `${symbol} ${hour}:30`).toBe("11/13");
      }
    }
  });

  it("tradingDaySignature 20:59 → 21:00 才变化，无夜盘品种保持不变", () => {
    const before = tradingDaySignature(["rb", "IF"], new Date(2026, 10, 13, 20, 59));
    const after = tradingDaySignature(["rb", "IF"], new Date(2026, 10, 13, 21, 0));
    expect(before).toBe("rb:11/13,IF:11/13");
    expect(after).toBe("rb:11/14,IF:11/13");
  });
});

describe("tradingDayWindow：由后端 day_start 构造交易日窗口", () => {
  it("夜盘品种起点在前一自然日 21:00，终点为交易日 15:00", () => {
    const window = tradingDayWindow("rb", new Date(2026, 10, 13).getTime());
    expect(window).toEqual({
      start: new Date(2026, 10, 12, 21, 0).getTime(),
      end: new Date(2026, 10, 13, 15, 0).getTime(),
      base: new Date(2026, 10, 13).getTime(),
      label: "11/13",
    });
  });

  it("无夜盘品种从当日日盘开始", () => {
    const window = tradingDayWindow("IF", new Date(2026, 10, 13).getTime());
    expect(window.start).toBe(new Date(2026, 10, 13, 9, 30).getTime());
    expect(window.end).toBe(new Date(2026, 10, 13, 15, 0).getTime());
  });

  it("周五夜盘 → 下周一：base 周一 0 点，start 周五 21:00", () => {
    const window = tradingDayWindow("rb", new Date(2026, 10, 16).getTime()); // 11/16 周一
    expect(window.start).toBe(new Date(2026, 10, 13, 21, 0).getTime());
    expect(window.end).toBe(new Date(2026, 10, 16, 15, 0).getTime());
  });

  it("currentTradingDay 复用 tradingDayWindow（21:00 切日仍一致）", () => {
    const before = currentTradingDay("rb", new Date(2026, 10, 13, 20, 59));
    const after = currentTradingDay("rb", new Date(2026, 10, 13, 21, 0));
    expect(before).toEqual(tradingDayWindow("rb", new Date(2026, 10, 13).getTime()));
    expect(after).toEqual(tradingDayWindow("rb", new Date(2026, 10, 14).getTime()));
  });
});

describe("day_start / 本地时间字符串解析", () => {
  it("parseDayStart 用本地 0 点，不是 UTC 偏移", () => {
    const local = new Date(2026, 10, 13).getTime();
    expect(parseDayStart("2026-11-13")).toBe(local);
    expect(parseDayStart("2026-11-13 09:00:00")).toBe(local);
    expect(parseDayStart("2026-11-13T09:00:00")).toBe(local);
    // 若按 UTC 解析，东八区会落到前一日 08:00 —— 断言本地 0 点才能锁住口径。
    expect(new Date(local).getHours()).toBe(0);
  });

  it("parseDayStart 对空/非法/溢出日期返回 null", () => {
    expect(parseDayStart(null)).toBeNull();
    expect(parseDayStart(undefined)).toBeNull();
    expect(parseDayStart("")).toBeNull();
    expect(parseDayStart("not-a-date")).toBeNull();
    expect(parseDayStart("2026-02-31")).toBeNull();
  });

  it("parseLocalTimestamp 支持空格与 ISO T，非法返回 null", () => {
    const expected = new Date(2026, 10, 13, 9, 5, 7).getTime();
    expect(parseLocalTimestamp("2026-11-13T09:05:07")).toBe(expected);
    expect(parseLocalTimestamp("2026-11-13 09:05:07")).toBe(expected);
    expect(parseLocalTimestamp("2026-11-13")).toBe(new Date(2026, 10, 13).getTime());
    expect(parseLocalTimestamp("bad")).toBeNull();
    expect(parseLocalTimestamp("2026-02-31 09:00:00")).toBeNull();
    expect(parseLocalTimestamp("2026-11-13 25:00:00")).toBeNull();
  });
});
