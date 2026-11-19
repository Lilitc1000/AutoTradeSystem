/** 分时 tooltip 去重：同一交易分钟多个 tick 折叠到同 x 时，ECharts axis tooltip
 *  会把同 series 的多个点都传给 formatter（末尾悬浮重复价格/均价行）。
 *  纯函数按 seriesName 归并，只保留最接近当前 x 的一个。
 */
import { describe, expect, it } from "vitest";
import { dedupeTooltipSeries } from "../src/lib/timeshare_tooltip";

function param(seriesName: string, x: number, y: number) {
  return { seriesName, value: [x, y] as [number, number] };
}

describe("dedupeTooltipSeries", () => {
  it("同 series 同 x 多点只保留最后一个（末尾 tick 覆盖同分钟旧点）", () => {
    const picked = dedupeTooltipSeries(
      [param("价格", 60, 3001), param("价格", 60, 3005), param("均价", 60, 3003)],
      60,
    );
    expect(picked).toEqual([
      { name: "价格", value: [60, 3005] },
      { name: "均价", value: [60, 3003] },
    ]);
  });

  it("四个 series 各保留一行，顺序按首次出现（价格/均价/成交量/均量）", () => {
    const picked = dedupeTooltipSeries(
      [
        param("价格", 60, 3005),
        param("价格", 60, 3005),
        param("均价", 60, 3003),
        param("成交量", 60, 10),
        param("成交量", 60, 10),
        param("均量", 60, 8),
      ],
      60,
    );
    expect(picked.map((p) => p.name)).toEqual(["价格", "均价", "成交量", "均量"]);
    expect(picked).toHaveLength(4);
  });

  it("同 series 不同 x（axis 取最近点）保留距离最近的一个", () => {
    const picked = dedupeTooltipSeries(
      [param("价格", 58, 2999), param("价格", 61, 3008), param("价格", 63, 3010)],
      60,
    );
    expect(picked).toEqual([{ name: "价格", value: [61, 3008] }]);
  });

  it("axisX 缺失时同距离按最后一个保留", () => {
    const picked = dedupeTooltipSeries([param("价格", 1, 2), param("价格", 3, 4)], null);
    expect(picked).toEqual([{ name: "价格", value: [3, 4] }]);
  });

  it("忽略非对象/缺 value/非数值参数，不抛错", () => {
    const picked = dedupeTooltipSeries(
      [null, undefined, { seriesName: "价格" }, { seriesName: "价格", value: ["x", "y"] }, param("均价", 1, 2)],
      1,
    );
    expect(picked).toEqual([{ name: "均价", value: [1, 2] }]);
    expect(dedupeTooltipSeries(undefined, null)).toEqual([]);
  });
});
