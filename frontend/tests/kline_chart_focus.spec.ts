/** K 线定位（B2）：命中成交行后切 K 线必须把视窗滚到该成交。
 *
 *  回归点：
 *  - 首次挂载时父组件往往已带好 bars（v-if=bars.length），bars watch 不会再触发，
 *    onMounted 必须自己补一次 focus；
 *  - klinecharts 的 resetData() 同步写 dataList，但 layout 是 microtask；
 *    必须等布局完成（下一帧）再 scrollToTimestamp，否则视窗不动；
 *  - dataList 为空不猜位置（等下一次 bars watch 补）。
 *
 *  jsdom 无 canvas，klinecharts 用 vi.mock 桩掉，只断言调用时序与参数。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { chartState, chartMock, initMock, disposeMock, registerOverlayMock } = vi.hoisted(
  () => {
    const chartState = {
      dataList: [] as unknown[],
      loader: null as null | { getBars: (params: { callback: (data: unknown[]) => void }) => void },
    };
    const runLoader = () => {
      chartState.loader?.getBars({
        callback: (data: unknown[]) => {
          chartState.dataList = data;
        },
      });
    };
    const chartMock = {
      setSymbol: vi.fn(),
      setPeriod: vi.fn(),
      setDataLoader: vi.fn((loader: typeof chartState.loader) => {
        chartState.loader = loader;
        runLoader();
      }),
      resetData: vi.fn(() => runLoader()),
      getDataList: vi.fn(() => chartState.dataList),
      getBarSpace: vi.fn(() => ({ bar: 6, halfBar: 3, gapBar: 1, halfGapBar: 0 })),
      getVisibleRange: vi.fn(() => ({ from: 0, to: 10, realFrom: 0, realTo: 10 })),
      scrollToTimestamp: vi.fn(),
      setStyles: vi.fn(),
      subscribeAction: vi.fn(),
      unsubscribeAction: vi.fn(),
      removeIndicator: vi.fn(),
      createIndicator: vi.fn(),
      getOverlays: vi.fn(() => []),
      removeOverlay: vi.fn(),
      createOverlay: vi.fn(),
      convertToPixel: vi.fn(() => ({ x: 10, y: 10 })),
      convertFromPixel: vi.fn(() => ({ dataIndex: 0 })),
    };
    return {
      chartState,
      chartMock,
      initMock: vi.fn(() => chartMock),
      disposeMock: vi.fn(),
      registerOverlayMock: vi.fn(),
    };
  },
);

vi.mock("klinecharts", () => ({
  init: initMock,
  dispose: disposeMock,
  registerOverlay: registerOverlayMock,
}));

vi.mock("../src/lib/indicatorParams", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/lib/indicatorParams")>();
  return { ...actual, loadParamsRemote: vi.fn(async () => null) };
});

import type { BarRow } from "../src/api/market";
import KLineChart from "../src/components/KLineChart.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

function bar(ts: string, close = 100): BarRow {
  return { ts, open: close, high: close + 1, low: close - 1, close, volume: 10, open_interest: null };
}

const BARS: BarRow[] = [
  bar("2015-01-05T09:00:00", 100),
  bar("2015-01-06T09:00:00", 101),
  bar("2015-01-07T09:00:00", 102),
];

function mountChart(props: { bars: BarRow[]; focusTs?: string | null }) {
  return mount(KLineChart, {
    props: {
      symbol: "rb",
      interval: "day",
      initialOverlay: [],
      ...props,
    },
    global: { plugins: [createPinia()] },
  });
}

beforeEach(() => {
  chartState.dataList = [];
  chartState.loader = null;
  initMock.mockClear();
  disposeMock.mockClear();
  registerOverlayMock.mockClear();
  for (const value of Object.values(chartMock)) {
    if (typeof value === "function" && "mockClear" in value) {
      (value as { mockClear: () => void }).mockClear();
    }
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  // 同步执行 rAF：测试只关心“布局后”这一相对顺序，不引入真实 16ms 等待。
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
    cb(0);
    return 1;
  });
  vi.stubGlobal("cancelAnimationFrame", () => undefined);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("KLineChart 成交定位（B2）", () => {
  it("首次挂载 bars 已就绪时也按 focusTs 滚动视窗", async () => {
    mountChart({ bars: BARS, focusTs: BARS[2].ts });
    await flushPromises();

    expect(chartMock.scrollToTimestamp).toHaveBeenCalledTimes(1);
    expect(chartMock.scrollToTimestamp).toHaveBeenCalledWith(
      new Date(BARS[2].ts).getTime(),
      0,
    );
  });

  it("bars 更新（apply）后先重载数据再滚动，顺序不能反", async () => {
    const wrapper = mountChart({ bars: BARS, focusTs: BARS[0].ts });
    await flushPromises();
    chartMock.resetData.mockClear();
    chartMock.scrollToTimestamp.mockClear();

    const nextBars = [...BARS, bar("2015-01-08T09:00:00", 103)];
    await wrapper.setProps({ bars: nextBars, focusTs: nextBars[3].ts });
    await flushPromises();

    expect(chartMock.resetData).toHaveBeenCalled();
    expect(chartMock.scrollToTimestamp).toHaveBeenCalledWith(
      new Date(nextBars[3].ts).getTime(),
      0,
    );
    const resetOrder = chartMock.resetData.mock.invocationCallOrder[0];
    const scrollOrder = chartMock.scrollToTimestamp.mock.invocationCallOrder[0];
    expect(resetOrder).toBeLessThan(scrollOrder);
  });

  it("focusTs 变化但没有新 bars 时仍重新定位", async () => {
    const wrapper = mountChart({ bars: BARS, focusTs: BARS[0].ts });
    await flushPromises();
    chartMock.scrollToTimestamp.mockClear();

    await wrapper.setProps({ focusTs: BARS[1].ts });
    await flushPromises();

    expect(chartMock.scrollToTimestamp).toHaveBeenCalledWith(
      new Date(BARS[1].ts).getTime(),
      0,
    );
  });

  it("bars 为空时不猜位置（数据没进图表就不 scroll）", async () => {
    mountChart({ bars: [], focusTs: "2015-01-05T09:00:00" });
    await flushPromises();

    expect(chartMock.scrollToTimestamp).not.toHaveBeenCalled();
  });
});
