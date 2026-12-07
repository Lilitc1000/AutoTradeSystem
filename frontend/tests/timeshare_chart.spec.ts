/** 分时图渲染生命周期：points 0→有数据、隐藏切回、清空回空态。
 *
 *  回归点（组件内 canvas=0 不渲染）：
 *  - 空态时容器 v-show 隐藏，echarts 可能在 0×0 尺寸下 init；
 *  - 数据到达必须等 nextTick（DOM 可见）后显式 resize，再 setOption；
 *  - chart 为空时要补 init，不能因早到数据只更新 dataset 不画图；
 *  - 容器尺寸变化（ResizeObserver）也要 resize。
 *
 *  jsdom 无 canvas 实现，echarts 用 vi.mock 桩掉，只断言生命周期调用。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { nextTick } from "vue";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { chartMock, initMock, resizeObserverState } = vi.hoisted(() => {
  const chartMock = {
    setOption: vi.fn(),
    resize: vi.fn(),
    clear: vi.fn(),
    dispose: vi.fn(),
  };
  const resizeObserverState: { callback: (() => void) | null } = { callback: null };
  return { chartMock, initMock: vi.fn(() => chartMock), resizeObserverState };
});

vi.mock("echarts", () => ({
  init: initMock,
  graphic: {
    LinearGradient: class {
      constructor(..._args: unknown[]) {}
    },
  },
}));

import type { TickPoint } from "../src/stores/market";
import TimeShareChart from "../src/components/TimeShareChart.vue";

class ResizeObserverStub {
  private readonly _cb: () => void;
  constructor(cb: ResizeObserverCallback) {
    this._cb = () => cb([], this as unknown as ResizeObserver);
    resizeObserverState.callback = this._cb;
  }
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {
    resizeObserverState.callback = null;
  }
}

/** 本地时间（rb 日盘 09:00 起），与 trading_sessions 的本地时钟口径一致。 */
function point(hour: number, minute: number, price: number, volume = 10): TickPoint {
  return { ts: new Date(2026, 10, 13, hour, minute).getTime(), price, avg: null, volume };
}

const points: TickPoint[] = [point(9, 1, 3032), point(9, 2, 3035)];

function mountTimeShareChart(initial: TickPoint[] = []) {
  const pinia = createPinia();
  setActivePinia(pinia);
  return mount(TimeShareChart, {
    props: { points: initial, prevClose: 3030, symbol: "rb" },
    global: { plugins: [pinia] },
  });
}

beforeEach(() => {
  chartMock.setOption.mockClear();
  chartMock.resize.mockClear();
  chartMock.clear.mockClear();
  chartMock.dispose.mockClear();
  initMock.mockClear();
  resizeObserverState.callback = null;
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("TimeShareChart 空态与首帧渲染", () => {
  it("挂载即初始化图表并保持空态", async () => {
    const wrapper = mountTimeShareChart([]);
    await flushPromises();

    expect(initMock).toHaveBeenCalledTimes(1);
    const dom = wrapper.get('[data-testid="timeshare-chart"]');
    expect(dom.attributes("style") ?? "").toContain("display: none");
    expect(wrapper.text()).toContain("当日分时数据暂缺");
    expect(chartMock.clear).toHaveBeenCalled();

    wrapper.unmount();
  });

  it("points 0→有数据：等 DOM 可见后先 resize 再 setOption，空态消失", async () => {
    const wrapper = mountTimeShareChart([]);
    await flushPromises();
    chartMock.resize.mockClear();
    chartMock.setOption.mockClear();

    const dom = wrapper.get('[data-testid="timeshare-chart"]');
    await wrapper.setProps({ points });
    await flushPromises();
    await nextTick();

    expect(dom.attributes("style") ?? "").not.toContain("display: none");
    expect(wrapper.text()).not.toContain("当日分时数据暂缺");
    expect(chartMock.resize).toHaveBeenCalled();
    expect(chartMock.setOption).toHaveBeenCalled();

    // 0×0 容器恢复后的显式 resize 必须先于画图。
    const firstResize = chartMock.resize.mock.invocationCallOrder[0];
    const lastSetOption = chartMock.setOption.mock.invocationCallOrder.at(-1)!;
    expect(firstResize).toBeLessThan(lastSetOption);
    expect(dom.attributes("data-points")).toBe("2");

    wrapper.unmount();
  });

  it("有数据→清空：回到空态并 clear 图表", async () => {
    const wrapper = mountTimeShareChart(points);
    await flushPromises();
    await wrapper.setProps({ points: [] });
    await flushPromises();
    await nextTick();

    expect(wrapper.text()).toContain("当日分时数据暂缺");
    expect(wrapper.get('[data-testid="timeshare-chart"]').attributes("style") ?? "").toContain(
      "display: none",
    );
    expect(chartMock.clear).toHaveBeenCalled();

    wrapper.unmount();
  });

  it("ResizeObserver 尺寸变化（隐藏切回）触发 resize", async () => {
    const wrapper = mountTimeShareChart(points);
    await flushPromises();

    chartMock.resize.mockClear();
    resizeObserverState.callback?.();

    expect(chartMock.resize).toHaveBeenCalled();

    wrapper.unmount();
  });
});

interface ChartOption {
  grid: Array<{ top: string; height: string }>;
  tooltip: { formatter: (params: unknown) => string };
}

/** 取组件最近一次 setOption 的 option（echarts 已 mock）。 */
function lastOption(): ChartOption {
  const calls = chartMock.setOption.mock.calls;
  const option = calls[calls.length - 1]?.[0] as unknown;
  return option as ChartOption;
}

describe("TimeShareChart tooltip 去重与网格布局", () => {
  it("同分钟多个 tick 时，末尾悬浮价格/均价各只出现一行", async () => {
    const wrapper = mountTimeShareChart(points);
    await flushPromises();

    const params = [
      { seriesName: "价格", value: [1, 3035] },
      { seriesName: "价格", value: [1, 3036] },
      { seriesName: "均价", value: [1, 3033] },
      { seriesName: "均价", value: [1, 3033] },
      { seriesName: "成交量", value: [1, 10] },
      { seriesName: "成交量", value: [1, 10] },
      { seriesName: "均量", value: [1, 10] },
    ];
    const rows = lastOption().tooltip.formatter(params).split("<br/>");

    expect(rows[0]).toBe("21:01");
    expect(rows.filter((row) => row.startsWith("价格 "))).toHaveLength(1);
    expect(rows.filter((row) => row.startsWith("均价 "))).toHaveLength(1);
    expect(rows.filter((row) => row.startsWith("成交量 "))).toHaveLength(1);
    expect(rows.filter((row) => row.startsWith("均量 "))).toHaveLength(1);
    // 同 x 取最后一个点（最新 tick）
    expect(rows).toContain("价格 3,036.00");

    wrapper.unmount();
  });

  it("成交量副图利用底部空间：主图 8%-62%，副图 68%-100%", async () => {
    const wrapper = mountTimeShareChart(points);
    await flushPromises();

    const grid = lastOption().grid;
    expect(grid).toHaveLength(2);
    const mainBottom = parseFloat(grid[0].top) + parseFloat(grid[0].height);
    const volumeTop = parseFloat(grid[1].top);
    const volumeBottom = volumeTop + parseFloat(grid[1].height);

    expect(mainBottom).toBe(62);
    // 6%（460px ≈ 28px）留给主图 x 轴刻度，副图不得压住刻度
    expect(volumeTop).toBe(68);
    expect(mainBottom).toBeLessThan(volumeTop);
    // 副图延伸到画布底部，不再留 3%（≈14px）空白
    expect(volumeBottom).toBe(100);

    wrapper.unmount();
  });
});
