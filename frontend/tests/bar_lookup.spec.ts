/** bar 时间二分定位：成交标记对齐/窗口 focus 共用。 */

import { describe, expect, it } from "vitest";
import { barIndexAtOrBefore } from "../src/lib/bar_lookup";

const BARS = [
  { ts: "2026-11-10T09:00:00" },
  { ts: "2026-11-10T09:01:00" },
  { ts: "2026-11-10T09:02:00" },
  { ts: "2026-11-10T09:03:00" },
];

describe("barIndexAtOrBefore", () => {
  it("命中等于某根的时间戳", () => {
    expect(barIndexAtOrBefore(BARS, Date.parse("2026-11-10T09:02:00"))).toBe(2);
  });

  it("落在两根之间取不晚于目标的最后一根", () => {
    expect(barIndexAtOrBefore(BARS, Date.parse("2026-11-10T09:02:30"))).toBe(2);
  });

  it("晚于末根取末根；早于首根返回 -1", () => {
    expect(barIndexAtOrBefore(BARS, Date.parse("2026-11-11T09:00:00"))).toBe(3);
    expect(barIndexAtOrBefore(BARS, Date.parse("2026-11-10T08:59:59"))).toBe(-1);
  });

  it("空数组/非法目标时间返回 -1", () => {
    expect(barIndexAtOrBefore([], Date.parse("2026-11-10T09:00:00"))).toBe(-1);
    expect(barIndexAtOrBefore(BARS, Number.NaN)).toBe(-1);
  });

  it("非法 ts 视为更早，不会被命中", () => {
    const rows = [{ ts: "bad" }, { ts: "2026-11-10T09:01:00" }];
    expect(barIndexAtOrBefore(rows, Date.parse("2026-11-10T09:00:00"))).toBe(0);
    expect(barIndexAtOrBefore(rows, Date.parse("2026-11-10T09:01:00"))).toBe(1);
  });

  it("2 万根规模下二分结果与线性扫描一致", () => {
    const rows = Array.from({ length: 20_000 }, (_, index) => ({
      ts: new Date(Date.parse("2026-01-01T00:00:00") + index * 60_000).toISOString(),
    }));
    for (const probe of [0, 1, 9_999, 19_998, 19_999]) {
      const target = Date.parse(rows[probe].ts);
      const linear = rows.reduce(
        (hit, row, index) => (Date.parse(row.ts) <= target ? index : hit),
        -1,
      );
      expect(barIndexAtOrBefore(rows, target)).toBe(linear);
    }
  });
});
