/** K 线窗口切片纯函数：初始尾窗、focus 定位、向前分页、上限。 */

import { describe, expect, it } from "vitest";
import {
  barWindow,
  focusBarWindow,
  focusAround,
  KLINE_WINDOW_BARS,
  KLINE_WINDOW_HISTORY_MAX,
  KLINE_WINDOW_HISTORY_PAGE,
  KLINE_WINDOW_MAX,
  KLINE_WINDOW_PAGE,
  olderBarWindow,
  tailBarWindow,
} from "../src/lib/kline_window";
import type { BarRow } from "../src/api/market";

function bars(count: number): BarRow[] {
  const start = Date.parse("2026-01-01T00:00:00");
  return Array.from({ length: count }, (_, index) => ({
    ts: new Date(start + index * 60_000).toISOString(),
    open: index,
    high: index + 1,
    low: index - 1,
    close: index,
    volume: 1,
    open_interest: null,
  }));
}

describe("focusAround", () => {
  it("保持本地 naive 时间，非法值回退 null", () => {
    expect(focusAround("2026-11-25T14:45:54")).toBe("2026-11-25T14:45:54");
    expect(focusAround("bad-time")).toBeNull();
  });
});

describe("barWindow / tailBarWindow", () => {
  it("尾部窗口只取最新 N 根，并保留源索引起点", () => {
    const source = bars(5000);
    const win = tailBarWindow(source, KLINE_WINDOW_BARS);
    expect(win.start).toBe(5000 - KLINE_WINDOW_BARS);
    expect(win.end).toBe(5000);
    expect(win.bars).toHaveLength(KLINE_WINDOW_BARS);
    expect(win.bars[0]).toBe(source[5000 - KLINE_WINDOW_BARS]);
    expect(win.bars[KLINE_WINDOW_BARS - 1]).toBe(source[4999]);
  });

  it("数据少于窗口大小时全取；空数据为空窗口", () => {
    const small = tailBarWindow(bars(30), KLINE_WINDOW_BARS);
    expect(small).toMatchObject({ start: 0, end: 30 });
    expect(small.bars).toHaveLength(30);
    expect(tailBarWindow([], KLINE_WINDOW_BARS)).toMatchObject({ start: 0, end: 0, bars: [] });
  });

  it("越界索引被夹紧（不产生 undefined 元素）", () => {
    expect(barWindow(bars(10), -5, 99)).toMatchObject({ start: 0, end: 10 });
    expect(barWindow(bars(10), 8, 3)).toMatchObject({ start: 8, end: 8, bars: [] });
  });
});

describe("focusBarWindow", () => {
  it("focus 在尾部窗口内时仍用尾部窗口（最新数据可达）", () => {
    const source = bars(10_000);
    const win = focusBarWindow(source, Date.parse(source[9_500].ts), KLINE_WINDOW_BARS);
    expect(win).toMatchObject({ start: 10_000 - KLINE_WINDOW_BARS, end: 10_000 });
  });

  it("focus 更早时窗口前移并包含 focus，且不超过窗口大小", () => {
    const source = bars(10_000);
    const win = focusBarWindow(source, Date.parse(source[2_000].ts), KLINE_WINDOW_BARS);
    expect(win.bars).toHaveLength(KLINE_WINDOW_BARS);
    expect(win.start).toBeLessThan(2_000);
    expect(win.end).toBe(win.start + KLINE_WINDOW_BARS);
    expect(Date.parse(win.bars[0].ts)).toBeLessThanOrEqual(Date.parse(source[2_000].ts));
    expect(Date.parse(win.bars[win.bars.length - 1].ts)).toBeGreaterThanOrEqual(Date.parse(source[2_000].ts));
  });

  it("focus 缺失/非法/早于首根时退回尾部窗口", () => {
    const source = bars(5000);
    expect(focusBarWindow(source, null, KLINE_WINDOW_BARS)).toMatchObject({
      start: 5_000 - KLINE_WINDOW_BARS,
    });
    expect(focusBarWindow(source, Number.NaN, KLINE_WINDOW_BARS)).toMatchObject({
      start: 5_000 - KLINE_WINDOW_BARS,
    });
    expect(focusBarWindow(source, Date.parse("2000-01-01T00:00:00"), KLINE_WINDOW_BARS)).toMatchObject({
      start: 5_000 - KLINE_WINDOW_BARS,
    });
  });
});

describe("olderBarWindow（滚动分页）", () => {
  it("从当前窗口起点向前取一页，不重复当前首根", () => {
    const source = bars(5000);
    const win = olderBarWindow(source, 3500, KLINE_WINDOW_PAGE);
    const expectedStart = 3500 - KLINE_WINDOW_PAGE;
    expect(win).toMatchObject({ start: expectedStart, end: 3500 });
    expect(win.bars).toHaveLength(KLINE_WINDOW_PAGE);
    expect(win.bars[KLINE_WINDOW_PAGE - 1]).toBe(source[3499]);
  });

  it("到历史首根后返回空窗口（不再声明还有更早数据）", () => {
    const source = bars(5000);
    expect(olderBarWindow(source, 0, KLINE_WINDOW_PAGE)).toMatchObject({
      start: 0,
      end: 0,
      bars: [],
    });
  });

  it("常量满足「本地窗口 1000–2000、外部分页覆盖全历史」的约束", () => {
    expect(KLINE_WINDOW_BARS).toBe(1000);
    expect(KLINE_WINDOW_PAGE).toBe(500);
    expect(KLINE_WINDOW_MAX).toBe(2000);
    expect(KLINE_WINDOW_PAGE).toBeLessThan(KLINE_WINDOW_BARS);
    expect(KLINE_WINDOW_MAX).toBeGreaterThanOrEqual(KLINE_WINDOW_BARS);
    // 有 loadOlder 时窗口可覆盖 1m 全历史（约 177k），页大小与 store 默认对齐。
    expect(KLINE_WINDOW_HISTORY_MAX).toBeGreaterThan(177_000);
    expect(KLINE_WINDOW_HISTORY_PAGE).toBe(2000);
  });
});
