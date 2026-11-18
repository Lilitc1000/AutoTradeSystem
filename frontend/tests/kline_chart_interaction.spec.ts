/** K 线交互降载（2026-11-18）：可视范围变化 rAF 合并、拖动期间暂停坐标重算、
 *  mousemove 合并、无标记/保护线时完全跳过换算。
 *
 *  jsdom 无 canvas，klinecharts 用 vi.mock 桩掉；rAF 用可控队列（手动 flush），
 *  idle 定时器用 fake timers，才能断言「一帧最多一次」「松手后补一次」。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { nextTick } from "vue";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

interface OverlayState {
  name?: string;
  id?: string;
  points?: { timestamp: number; value: number }[];
}

const { chartState, chartMock, initMock, disposeMock, registerOverlayMock } = vi.hoisted(() => {
  const chartState = {
    dataList: [] as unknown[],
    loader: null as null | {
      getBars: (params: { type?: string; callback: (data: unknown[], more?: unknown) => void }) => void;
      subscribeBar?: (params: { callback: (data: unknown) => void }) => void;
      unsubscribeBar?: () => void;
    },
    barCallback: null as null | ((data: unknown) => void),
    actions: {} as Record<string, () => void>,
    overlays: [] as OverlayState[],
  };
  const runLoader = () => {
    chartState.loader?.getBars({
      type: "init",
      callback: (data: unknown[]) => {
        chartState.dataList = data;
      },
    });
  };
  const chartMock = {
    setSymbol: vi.fn(() => runLoader()),
    setPeriod: vi.fn(() => runLoader()),
    setDataLoader: vi.fn((loader: typeof chartState.loader) => {
      chartState.loader = loader;
      runLoader();
      const push = (data: unknown) => {
        void data;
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
      chartState.actions[name] = handler;
    }),
    unsubscribeAction: vi.fn(),
    removeIndicator: vi.fn(),
    createIndicator: vi.fn(),
    getOverlays: vi.fn((filter?: { name?: string }) =>
      filter?.name ? chartState.overlays.filter((overlay) => overlay.name === filter.name) : chartState.overlays.slice(),
    ),
    removeOverlay: vi.fn(({ id }: { id?: string }) => {
      chartState.overlays = chartState.overlays.filter((overlay) => overlay.id !== id);
    }),
    createOverlay: vi.fn((overlay: OverlayState) => {
      chartState.overlays.push(overlay);
    }),
    convertToPixel: vi.fn(() => ({ x: 10, y: 10 })),
    convertFromPixel: vi.fn(() => ({ dataIndex: 10 })),
  };
  return {
    chartState,
    chartMock,
    initMock: vi.fn(() => chartMock),
    disposeMock: vi.fn(),
    registerOverlayMock: vi.fn(),
  };
});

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
import type { ProtectiveLine } from "../src/lib/protective";
import type { ChartMarker } from "../src/lib/trade_markers";
import { marketDiag, resetMarketDiag } from "../src/lib/market_diag";
import KLineChart from "../src/components/KLineChart.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

/** 一次性 rAF 队列：测试手动 flush，验证「每帧最多一次」。 */
const rafQueue = new Map<number, FrameRequestCallback>();
let rafSeq = 0;

function flushRaf(): void {
  const entries = [...rafQueue.entries()];
  rafQueue.clear();
  for (const [, callback] of entries) callback(0);
}

function makeBars(count: number, offset = 0): BarRow[] {
  const start = Date.parse("2026-11-01T09:00:00");
  return Array.from({ length: count }, (_, index) => {
    const ts = new Date(start + (index + offset) * 60_000);
    const pad = (n: number) => String(n).padStart(2, "0");
    const text = `${ts.getFullYear()}-${pad(ts.getMonth() + 1)}-${pad(ts.getDate())}T${pad(ts.getHours())}:${pad(
      ts.getMinutes(),
    )}:${pad(ts.getSeconds())}`;
    const close = 3000 + (index % 50);
    return { ts: text, open: close, high: close + 2, low: close - 2, close, volume: 10, open_interest: null };
  });
}

const BARS = makeBars(400);
const MARKER: ChartMarker = {
  ts: BARS[200].ts,
  price: 3001,
  side: "LONG",
  offset: "OPEN",
  trade_pk: 7,
};
const PROTECTIVE: ProtectiveLine = {
  id: 11,
  contract: "rb2701",
  kind: "STOP_LOSS",
  trigger_price: 2990,
  quantity: 1,
  direction: "LONG",
  oco_group: null,
  editable: true,
};

function mountChart(
  props: Partial<{ bars: BarRow[]; interval: string; markers: ChartMarker[]; protectiveLines: ProtectiveLine[] }> = {},
) {
  return mount(KLineChart, {
    props: {
      symbol: "rb",
      interval: "1m",
      initialOverlay: [],
      bars: BARS,
      ...props,
    },
    global: { plugins: [createPinia()] },
  });
}

function fireRange(): void {
  chartState.actions.onVisibleRangeChange?.();
}

function dataset(wrapper: ReturnType<typeof mountChart>, key: string): string | undefined {
  return wrapper.find(".kline-dom").attributes(`data-${key}`);
}

/** 挂载并把 onMounted 里的 rAF / nextTick 全部跑完。 */
async function mountReady(
  props: Parameters<typeof mountChart>[0] = {},
): Promise<ReturnType<typeof mountChart>> {
  const wrapper = mountChart(props);
  await flushPromises();
  flushRaf();
  await nextTick();
  await flushPromises();
  flushRaf();
  await nextTick();
  return wrapper;
}

beforeEach(() => {
  chartState.dataList = [];
  chartState.loader = null;
  chartState.barCallback = null;
  chartState.actions = {};
  chartState.overlays = [];
  rafQueue.clear();
  rafSeq = 0;
  initMock.mockClear();
  disposeMock.mockClear();
  registerOverlayMock.mockClear();
  for (const value of Object.values(chartMock)) {
    if (typeof value === "function" && "mockClear" in value) {
      (value as { mockClear: () => void }).mockClear();
    }
  }
  resetMarketDiag();
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    rafSeq += 1;
    rafQueue.set(rafSeq, callback);
    return rafSeq;
  });
  vi.stubGlobal("cancelAnimationFrame", (id: number) => {
    rafQueue.delete(id);
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("KLineChart 交互降载", () => {
  it("可视范围变化每帧最多重算一次坐标（rAF 合并）", async () => {
    const wrapper = await mountReady({ markers: [MARKER] });
    chartMock.convertToPixel.mockClear();

    fireRange();
    fireRange();
    fireRange();
    // 同一帧内三次回调：rAF 未执行前不换算
    expect(chartMock.convertToPixel).not.toHaveBeenCalled();
    flushRaf();
    // 一个成交标记 → 一次换算（保护线为空不参与）
    expect(chartMock.convertToPixel).toHaveBeenCalledTimes(1);

    fireRange();
    fireRange();
    flushRaf();
    expect(chartMock.convertToPixel).toHaveBeenCalledTimes(2);
    expect(dataset(wrapper, "visible-from")).toBe("0");
  });

  it("拖动期间暂停热区/坐标重算，松手 150ms 后补一次", async () => {
    const wrapper = await mountReady({ markers: [MARKER] });
    const dom = wrapper.find(".kline-dom");
    const deferredBefore = marketDiag().overlayDeferred;

    await dom.trigger("pointerdown");
    chartMock.convertToPixel.mockClear();
    fireRange();
    fireRange();
    fireRange();
    flushRaf();
    expect(chartMock.convertToPixel).not.toHaveBeenCalled();
    expect(marketDiag().overlayDeferred).toBeGreaterThanOrEqual(deferredBefore + 3);

    window.dispatchEvent(new Event("pointerup"));
    // idle 未到：仍不重算
    vi.advanceTimersByTime(100);
    flushRaf();
    expect(chartMock.convertToPixel).not.toHaveBeenCalled();

    // 超过 150ms idle：补一次完整更新
    vi.advanceTimersByTime(60);
    flushRaf();
    expect(chartMock.convertToPixel).toHaveBeenCalledTimes(1);
    expect(dataset(wrapper, "visible-from")).toBe("0");

    const diag = marketDiag();
    expect(diag.interactionFrames).toBeGreaterThanOrEqual(3);
    expect(diag.maxFrameGap).toBeGreaterThanOrEqual(0);
  });

  it("滚轮缩放同样进入交互态，停手后恢复换算", async () => {
    const wrapper = await mountReady({ markers: [MARKER] });
    const dom = wrapper.find(".kline-dom");

    await dom.trigger("wheel");
    chartMock.convertToPixel.mockClear();
    fireRange();
    fireRange();
    flushRaf();
    expect(chartMock.convertToPixel).not.toHaveBeenCalled();

    // 连续滚轮重置 idle
    vi.advanceTimersByTime(100);
    await dom.trigger("wheel");
    fireRange();
    vi.advanceTimersByTime(100);
    flushRaf();
    expect(chartMock.convertToPixel).not.toHaveBeenCalled();

    vi.advanceTimersByTime(60);
    flushRaf();
    expect(chartMock.convertToPixel).toHaveBeenCalledTimes(1);
  });

  it("无标记/无保护线时完全跳过热点与坐标换算", async () => {
    const wrapper = await mountReady();
    chartMock.convertToPixel.mockClear();

    fireRange();
    fireRange();
    fireRange();
    flushRaf();
    expect(chartMock.convertToPixel).not.toHaveBeenCalled();
    expect(wrapper.findAll(".marker-hotspot")).toHaveLength(0);

    // 切周期后依旧不空跑
    await wrapper.setProps({ interval: "5m", bars: makeBars(600, 1) });
    await flushPromises();
    flushRaf();
    fireRange();
    flushRaf();
    expect(chartMock.convertToPixel).not.toHaveBeenCalled();
  });

  it("mousemove 合并到一帧、鼠标离开立即清空悬停", async () => {
    const wrapper = await mountReady();
    const dom = wrapper.find(".kline-dom");
    chartMock.convertFromPixel.mockClear();

    await dom.trigger("mousemove", { clientX: 20, clientY: 30 });
    await dom.trigger("mousemove", { clientX: 24, clientY: 32 });
    expect(chartMock.convertFromPixel).not.toHaveBeenCalled();
    flushRaf();
    expect(chartMock.convertFromPixel).toHaveBeenCalledTimes(1);
    expect(dataset(wrapper, "hover-index")).toBe("10");

    // 未执行的帧被 mouseleave 取消：不等下一帧，立即清空
    await dom.trigger("mousemove", { clientX: 40, clientY: 40 });
    await dom.trigger("mouseleave");
    expect(dataset(wrapper, "hover-index")).toBe("-1");
    flushRaf();
    expect(chartMock.convertFromPixel).toHaveBeenCalledTimes(1);
  });

  it("拖动中切周期：退出交互态并恢复标记/保护线 overlay", async () => {
    const wrapper = await mountReady({ markers: [MARKER], protectiveLines: [PROTECTIVE] });
    expect(chartState.overlays.some((overlay) => overlay.id === "protective-11")).toBe(true);
    expect(dataset(wrapper, "protective-points")).toContain("11:");

    const dom = wrapper.find(".kline-dom");
    await dom.trigger("pointerdown");
    fireRange();
    flushRaf();

    await wrapper.setProps({ interval: "5m", bars: makeBars(600, 2) });
    await flushPromises();
    flushRaf();
    await nextTick();
    await flushPromises();
    flushRaf();

    // 已退出交互：可视范围变化立刻恢复坐标换算
    chartMock.convertToPixel.mockClear();
    fireRange();
    flushRaf();
    expect(chartMock.convertToPixel.mock.calls.length).toBeGreaterThanOrEqual(2);
    // overlay 不丢
    expect(chartState.overlays.some((overlay) => overlay.id === "protective-11")).toBe(true);
    expect(chartState.overlays.some((overlay) => overlay.name === "tradeMarker")).toBe(true);
    expect(dataset(wrapper, "interval")).toBe("5m");
    expect(dataset(wrapper, "protective-points")).toContain("11:");
  });
});
