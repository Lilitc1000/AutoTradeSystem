/** K 线实时增量（md.bar）：末根更新/追加走 subscribeBar，不 resetData 重置缩放。
 *
 *  jsdom 无 canvas，klinecharts 用 vi.mock 桩掉，只断言数据装载通道与调用次数。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { chartState, chartMock, initMock, disposeMock, registerOverlayMock } = vi.hoisted(
  () => {
    const chartState = {
      dataList: [] as unknown[],
      loader: null as null | {
        getBars: (params: { callback: (data: unknown[]) => void }) => void;
        subscribeBar?: (params: { callback: (data: unknown) => void }) => void;
        unsubscribeBar?: () => void;
      },
      barCallback: null as null | ((data: unknown) => void),
      pushes: [] as unknown[],
      /** onVisibleRangeChange 回调（paused 用例手动触发可视范围变化）。 */
      rangeHandler: null as null | (() => void),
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
        const push = (data: unknown) => {
          chartState.pushes.push(data);
        };
        chartState.barCallback = push;
        loader?.subscribeBar?.({ callback: push });
      }),
      resetData: vi.fn(() => runLoader()),
      getDataList: vi.fn(() => chartState.dataList),
      getBarSpace: vi.fn(() => ({ bar: 6, halfBar: 3, gapBar: 1, halfGapBar: 0 })),
      getVisibleRange: vi.fn(() => ({ from: 0, to: 10, realFrom: 0, realTo: 10 })),
      scrollToTimestamp: vi.fn(),
      setStyles: vi.fn(),
      subscribeAction: vi.fn((name: string, handler: () => void) => {
        if (name === "onVisibleRangeChange") chartState.rangeHandler = handler;
      }),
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
  bar("2026-11-13T09:30:00", 100),
  bar("2026-11-13T09:31:00", 101),
  bar("2026-11-13T09:32:00", 102),
];

function mountChart(bars: BarRow[] = BARS) {
  return mount(KLineChart, {
    props: { symbol: "rb", interval: "1m", initialOverlay: [], bars },
    global: { plugins: [createPinia()] },
  });
}

beforeEach(() => {
  chartState.dataList = [];
  chartState.loader = null;
  chartState.barCallback = null;
  chartState.pushes = [];
  chartState.rangeHandler = null;
  initMock.mockClear();
  disposeMock.mockClear();
  registerOverlayMock.mockClear();
  for (const value of Object.values(chartMock)) {
    if (typeof value === "function" && "mockClear" in value) {
      (value as { mockClear: () => void }).mockClear();
    }
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
    cb(0);
    return 1;
  });
  vi.stubGlobal("cancelAnimationFrame", () => undefined);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("KLineChart 实时末根增量", () => {
  it("同 ts 更新末根只走 subscribeBar，不 resetData（缩放/滚动不重置）", async () => {
    const wrapper = mountChart();
    await flushPromises();
    expect(chartState.loader?.subscribeBar).toBeTypeOf("function");
    chartMock.resetData.mockClear();
    chartState.pushes = [];

    const next = [BARS[0], BARS[1], { ...BARS[2], close: 105 }];
    await wrapper.setProps({ bars: next });
    await flushPromises();

    expect(chartMock.resetData).not.toHaveBeenCalled();
    expect(chartState.pushes).toHaveLength(1);
    expect(chartState.pushes[0]).toMatchObject({
      timestamp: new Date(BARS[2].ts).getTime(),
      close: 105,
    });
  });

  it("追加新一分钟同样走增量通道", async () => {
    const wrapper = mountChart();
    await flushPromises();
    chartMock.resetData.mockClear();
    chartState.pushes = [];

    const next = [...BARS, bar("2026-11-13T09:33:00", 106)];
    await wrapper.setProps({ bars: next });
    await flushPromises();

    expect(chartMock.resetData).not.toHaveBeenCalled();
    expect(chartState.pushes).toHaveLength(1);
    expect(chartState.pushes[0]).toMatchObject({
      timestamp: new Date("2026-11-13T09:33:00").getTime(),
      close: 106,
    });
  });

  it("REST 重载/切周期的全新对象数组才 resetData", async () => {
    const wrapper = mountChart();
    await flushPromises();
    chartMock.resetData.mockClear();
    chartState.pushes = [];

    await wrapper.setProps({ bars: BARS.map((item) => ({ ...item })) });
    await flushPromises();

    expect(chartMock.resetData).toHaveBeenCalled();
    expect(chartState.pushes).toHaveLength(0);
  });

  it("迟到 final 修改历史根：不 resetData（保留缩放），也不误推末根", async () => {
    const wrapper = mountChart();
    await flushPromises();
    chartMock.resetData.mockClear();
    chartState.pushes = [];

    // 仅倒数第二根（历史根）被迟到 final 替换，末根保持同引用
    const patched = [BARS[0], { ...BARS[1], close: 109 }, BARS[2]];
    await wrapper.setProps({ bars: patched });
    await flushPromises();

    expect(chartMock.resetData).not.toHaveBeenCalled();
    expect(chartState.pushes).toHaveLength(0);
  });

  it("迟到 final 同时更新末根：历史根不重置，末根仍走增量", async () => {
    const wrapper = mountChart();
    await flushPromises();
    chartMock.resetData.mockClear();
    chartState.pushes = [];

    const patched = [BARS[0], { ...BARS[1], close: 109 }, BARS[2]];
    await wrapper.setProps({ bars: patched });
    await flushPromises();
    const next = [patched[0], patched[1], { ...patched[2], close: 107 }];
    await wrapper.setProps({ bars: next });
    await flushPromises();

    expect(chartMock.resetData).not.toHaveBeenCalled();
    expect(chartState.pushes).toHaveLength(1);
    expect(chartState.pushes[0]).toMatchObject({ close: 107 });
  });
});

describe("KLineChart 页面暂停", () => {
  it("paused 期间可视范围变化不换算几何；恢复后同步补一次", async () => {
    const wrapper = mountChart();
    await flushPromises();
    const el = wrapper.get(".kline-dom");
    expect(el.attributes("data-visible-from")).toBe("0");

    // 隐藏/停用期间：可视范围回调只记账，不写 data 锚点。
    chartMock.getVisibleRange.mockReturnValue({ from: 50, to: 60, realFrom: 50, realTo: 60 });
    await wrapper.setProps({ paused: true });
    chartState.rangeHandler?.();
    await flushPromises();
    expect(el.attributes("data-visible-from")).toBe("0");

    // 恢复可见：同步补算一次，不依赖下一帧 rAF。
    await wrapper.setProps({ paused: false });
    await flushPromises();
    expect(el.attributes("data-visible-from")).toBe("50");
  });
});
