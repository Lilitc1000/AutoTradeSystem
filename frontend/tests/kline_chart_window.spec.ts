/** K 线窗口（20k 历史性能）：图表只持有可视窗口、末根增量、切周期才 reset。
 *
 *  jsdom 无 canvas，klinecharts 用 vi.mock 桩掉：只断言数据装载通道/窗口规模/
 *  重载次数。真实交互（hover/缩放）由 E2E 覆盖。
 */

import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

interface LoaderArgs {
  type?: "init" | "forward" | "backward" | "update";
  callback: (data: unknown[], more?: unknown) => void;
}

const { chartState, chartMock, initMock, disposeMock, registerOverlayMock } = vi.hoisted(() => {
  const chartState = {
    dataList: [] as unknown[],
    loader: null as null | {
      getBars: (args: LoaderArgs) => void;
      subscribeBar?: (params: { callback: (data: unknown) => void }) => void;
      unsubscribeBar?: () => void;
    },
    barCallback: null as null | ((data: unknown) => void),
    pushes: [] as unknown[],
    initMore: null as unknown,
    overlays: [] as { name?: string; id?: string }[],
  };
  const runLoader = () => {
    chartState.loader?.getBars({
      type: "init",
      callback: (data: unknown[], more?: unknown) => {
        chartState.dataList = data;
        chartState.initMore = more ?? null;
        chartState.overlays = [];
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
    subscribeAction: vi.fn(),
    unsubscribeAction: vi.fn(),
    removeIndicator: vi.fn(),
    createIndicator: vi.fn(),
    getOverlays: vi.fn((filter?: { name?: string }) =>
      filter?.name === "tradeMarker" ? chartState.overlays.slice() : [],
    ),
    removeOverlay: vi.fn(() => {
      chartState.overlays = [];
    }),
    createOverlay: vi.fn((overlay: { name?: string; id?: string }) => {
      chartState.overlays.push(overlay);
    }),
    convertToPixel: vi.fn(() => ({ x: 10, y: 10 })),
    convertFromPixel: vi.fn(() => ({ dataIndex: 10 })),
  };
  // 真实库 setPeriod/setSymbol 内部会 resetData：mock 同步模拟，否则测试会把
  // 「切周期重新装载」误判为没有重载。
  chartMock.setPeriod = vi.fn(() => chartMock.resetData());
  chartMock.setSymbol = vi.fn(() => chartMock.resetData());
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
import type { ChartMarker } from "../src/lib/trade_markers";
import { KLINE_WINDOW_BARS, KLINE_WINDOW_MAX, KLINE_WINDOW_PAGE } from "../src/lib/kline_window";
import { mountKLineChart } from "./helpers/chart";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

/** 20k 根每分钟 bar（本地 naive 时间，与后端一致）。 */
function makeBars(count: number, symbolOffset = 0): BarRow[] {
  const start = Date.parse("2026-11-01T09:00:00");
  return Array.from({ length: count }, (_, index) => {
    const ts = new Date(start + (index + symbolOffset) * 60_000);
    const pad = (n: number) => String(n).padStart(2, "0");
    const text = `${ts.getFullYear()}-${pad(ts.getMonth() + 1)}-${pad(ts.getDate())}T${pad(ts.getHours())}:${pad(
      ts.getMinutes(),
    )}:${pad(ts.getSeconds())}`;
    const close = 3000 + (index % 50);
    return { ts: text, open: close, high: close + 2, low: close - 2, close, volume: 10, open_interest: null };
  });
}

const BARS = makeBars(20_000);

function mountWindowChart(
  props: Partial<{ bars: BarRow[]; interval: string; markers: ChartMarker[]; focusTs: string }> = {},
) {
  return mountKLineChart({ bars: BARS, ...props });
}

function dataset(wrapper: ReturnType<typeof mountWindowChart>, key: string): string | undefined {
  return wrapper.find(".kline-dom").attributes(`data-${key}`);
}

function paged(type: "forward" | "backward"): { data: unknown[]; more: unknown } {
  let data: unknown[] = [];
  let more: unknown = null;
  chartState.loader?.getBars({
    type,
    callback: (next, flag) => {
      data = next;
      more = flag ?? null;
    },
  });
  return { data, more };
}

function forwardPage(): { data: unknown[]; more: unknown } {
  let data: unknown[] = [];
  let more: unknown = null;
  chartState.loader?.getBars({
    type: "forward",
    callback: (next, flag) => {
      data = next;
      more = flag ?? null;
    },
  });
  return { data, more };
}

/** 外部分页是异步 callback：等待 loader 调 callback 后再断言。 */
function forwardPageAsync(): Promise<{ data: unknown[]; more: unknown }> {
  return new Promise((resolve) => {
    chartState.loader?.getBars({
      type: "forward",
      callback: (next, flag) => resolve({ data: next, more: flag ?? null }),
    });
  });
}

beforeEach(() => {
  chartState.dataList = [];
  chartState.loader = null;
  chartState.barCallback = null;
  chartState.pushes = [];
  chartState.initMore = null;
  chartState.overlays = [];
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

describe("KLineChart 窗口装载（20k 历史）", () => {
  it("初始只把尾部窗口交给 klinecharts，全历史留在 store", async () => {
    const wrapper = mountWindowChart();
    await flushPromises();

    expect(chartState.dataList).toHaveLength(KLINE_WINDOW_BARS);
    expect(chartState.initMore).toEqual({ forward: true, backward: false });
    expect(dataset(wrapper, "window-bars")).toBe(String(KLINE_WINDOW_BARS));
    expect(dataset(wrapper, "window-start")).toBe(String(BARS.length - KLINE_WINDOW_BARS));
    expect(dataset(wrapper, "interval")).toBe("1m");
    expect(chartMock.scrollToTimestamp).not.toHaveBeenCalled();
  });

  it("forming 末根只走 subscribeBar（不 resetData），窗口规模不变", async () => {
    const wrapper = mountWindowChart();
    await flushPromises();
    chartMock.resetData.mockClear();
    chartState.pushes = [];

    const last = BARS[BARS.length - 1];
    const next = [...BARS.slice(0, -1), { ...last, close: last.close + 5 }];
    await wrapper.setProps({ bars: next });
    await flushPromises();

    expect(chartMock.resetData).not.toHaveBeenCalled();
    expect(chartState.pushes).toHaveLength(1);
    expect(dataset(wrapper, "window-bars")).toBe(String(KLINE_WINDOW_BARS));
  });

  it("追加实时末根也走增量，只增一根", async () => {
    const wrapper = mountWindowChart();
    await flushPromises();
    chartMock.resetData.mockClear();
    chartState.pushes = [];

    const last = BARS[BARS.length - 1];
    const nextMinute = new Date(Date.parse(last.ts) + 60_000);
    const pad = (n: number) => String(n).padStart(2, "0");
    const appended = {
      ...last,
      ts: `${nextMinute.getFullYear()}-${pad(nextMinute.getMonth() + 1)}-${pad(nextMinute.getDate())}T${pad(
        nextMinute.getHours(),
      )}:${pad(nextMinute.getMinutes())}:${pad(nextMinute.getSeconds())}`,
      close: last.close + 1,
    };
    await wrapper.setProps({ bars: [...BARS, appended] });
    await flushPromises();

    expect(chartMock.resetData).not.toHaveBeenCalled();
    expect(chartState.pushes).toHaveLength(1);
    expect(dataset(wrapper, "window-bars")).toBe(String(KLINE_WINDOW_BARS + 1));
  });

  it("切周期才 reset 并按新周期重建窗口", async () => {
    const wrapper = mountWindowChart();
    await flushPromises();
    chartMock.resetData.mockClear();

    const fiveMinute = makeBars(8_000, 1);
    await wrapper.setProps({ interval: "5m", bars: fiveMinute });
    await flushPromises();

    expect(chartMock.setPeriod).toHaveBeenCalled();
    expect(chartMock.resetData).toHaveBeenCalledTimes(1);
    expect(chartState.dataList).toHaveLength(KLINE_WINDOW_BARS);
    expect(dataset(wrapper, "interval")).toBe("5m");
    expect(dataset(wrapper, "window-start")).toBe(String(fiveMinute.length - KLINE_WINDOW_BARS));
  });

  it("滚到最左分页加载更早一页，达到上限后不再声明还有历史", async () => {
    const wrapper = mountWindowChart();
    await flushPromises();
    const initialStart = BARS.length - KLINE_WINDOW_BARS;

    const first = forwardPage();
    expect(first.data).toHaveLength(KLINE_WINDOW_PAGE);
    expect(first.more).toEqual({ forward: true, backward: false });
    await flushPromises();
    expect(dataset(wrapper, "window-bars")).toBe(String(KLINE_WINDOW_BARS + KLINE_WINDOW_PAGE));
    expect(dataset(wrapper, "window-start")).toBe(String(initialStart - KLINE_WINDOW_PAGE));

    const second = forwardPage();
    expect(second.data).toHaveLength(KLINE_WINDOW_PAGE);
    // 1000 + 500 + 500 = 2000 = 上限：不再请求更早数据（避免一路加载回 20k）
    expect(second.more).toEqual({ forward: false, backward: false });
    await flushPromises();
    expect(Number(dataset(wrapper, "window-bars"))).toBeLessThanOrEqual(KLINE_WINDOW_MAX);

    const third = forwardPage();
    expect(third.data).toHaveLength(0);
    expect(third.more).toEqual({ forward: false, backward: false });
  });

  it("focus 窗口不贴尾时向右（更新方向）分页，回测定位后仍可看后续行情", async () => {
    const wrapper = mountWindowChart({ focusTs: BARS[100].ts });
    await flushPromises();

    // focus 在早期：窗口 [0, KLINE_WINDOW_BARS)，没有更早数据但后面还有 → backward=true
    expect(chartState.initMore).toEqual({ forward: false, backward: true });
    expect(Number(dataset(wrapper, "window-start"))).toBe(0);
    expect(Number(dataset(wrapper, "window-bars"))).toBe(KLINE_WINDOW_BARS);

    const first = paged("backward");
    expect(first.data).toHaveLength(KLINE_WINDOW_PAGE);
    expect(first.more).toEqual({ backward: true });
    await flushPromises();
    expect(Number(dataset(wrapper, "window-bars"))).toBe(KLINE_WINDOW_BARS + KLINE_WINDOW_PAGE);
  });

  it("成交标记只画窗口内（画布外不创建 overlay）", async () => {
    const early = BARS[0].ts; // 窗口外
    const inWindow = BARS[BARS.length - 10].ts;
    mountWindowChart({
      markers: [
        { ts: early, price: 3000, side: "LONG", offset: "OPEN", trade_pk: 1 },
        { ts: inWindow, price: 3001, side: "SHORT", offset: "CLOSE", trade_pk: 2 },
      ],
    });
    await flushPromises();

    expect(chartMock.createOverlay).toHaveBeenCalledTimes(1);
    expect(chartState.overlays[0]).toMatchObject({ id: expect.stringContaining("marker-1") });
  });

  it("hover 用窗口索引显示 OHLC，不触发重载", async () => {
    const wrapper = mountWindowChart();
    await flushPromises();
    chartMock.resetData.mockClear();
    chartState.pushes = [];

    await wrapper.find(".kline-dom").trigger("mousemove", { clientX: 20, clientY: 30 });
    await flushPromises();

    expect(dataset(wrapper, "hover-index")).toBe("10");
    expect(chartMock.resetData).not.toHaveBeenCalled();
    expect(chartState.pushes).toHaveLength(0);
    // 悬停根 = 窗口第 10 根，而不是全历史第 10 根
    const hovered = BARS[BARS.length - KLINE_WINDOW_BARS + 10];
    expect(wrapper.text()).toContain(String(hovered.close));
  });
});

describe("KLineChart 历史分页（loadOlder）", () => {
  it("本地耗尽后调用 loadOlder 前插更早页，has_more=false 才停止", async () => {
    const tail = makeBars(KLINE_WINDOW_BARS);
    const early = makeBars(KLINE_WINDOW_PAGE * 4, -KLINE_WINDOW_PAGE * 4);
    const loadOlder = vi.fn(async () => ({ bars: early, hasMore: true }));
    const wrapper = mountKLineChart({ bars: tail, loadOlder });
    await flushPromises();

    expect(dataset(wrapper, "window-start")).toBe("0");
    // 有外部分页时，即使本地已到首根也允许 forward
    expect(chartState.initMore).toEqual({ forward: true, backward: false });
    chartMock.resetData.mockClear();

    const first = await forwardPageAsync();
    await flushPromises();
    expect(loadOlder).toHaveBeenCalledWith(tail[0].ts);
    expect(first.data).toHaveLength(early.length);
    expect(first.more).toEqual({ forward: true, backward: false });
    expect(chartMock.resetData).not.toHaveBeenCalled();
    expect(dataset(wrapper, "window-bars")).toBe(String(KLINE_WINDOW_BARS + early.length));
    expect(dataset(wrapper, "window-start")).toBe("0");

    // 第二次以窗口首根（已前插页的第一根）作为 before，返回空页后停止。
    loadOlder.mockResolvedValueOnce({ bars: [], hasMore: false });
    const second = await forwardPageAsync();
    await flushPromises();
    expect(loadOlder).toHaveBeenLastCalledWith(early[0].ts);
    expect(second.data).toHaveLength(0);
    expect(second.more).toEqual({ forward: false, backward: false });
    expect(dataset(wrapper, "window-bars")).toBe(String(KLINE_WINDOW_BARS + early.length));
  });

  it("本地 20k 耗尽后仍声明 forward=true，继续触发外部 before 分页", async () => {
    const loadOlder = vi.fn(async () => ({ bars: [] as BarRow[], hasMore: false }));
    const wrapper = mountKLineChart({ bars: BARS, loadOlder });
    await flushPromises();

    // 初始窗口 1000；每次本地页 2000，连续消耗到初始 20k 的首根（第 10 页后 start=0）。
    let last = paged("forward");
    for (let index = 0; index < 9; index += 1) last = paged("forward");
    expect(last.more).toEqual({ forward: true, backward: false });
    expect(dataset(wrapper, "window-start")).toBe("0");

    // 仍声明 forward=true，下一次滚动应真正调用外部 before 分页。
    const external = await forwardPageAsync();
    expect(loadOlder).toHaveBeenCalledTimes(1);
    expect(external.more).toEqual({ forward: false, backward: false });
  });

  it("store 前置历史后只平移窗口索引，不 reset/跳回尾部", async () => {
    const wrapper = mountWindowChart();
    await flushPromises();
    const initialStart = Number(dataset(wrapper, "window-start"));
    chartMock.resetData.mockClear();

    const early = makeBars(2000, -2000);
    await wrapper.setProps({ bars: [...early, ...BARS] });
    await flushPromises();

    expect(chartMock.resetData).not.toHaveBeenCalled();
    // 窗口内容/规模不变，索引整体后移；用户滚动位置保持
    expect(dataset(wrapper, "window-bars")).toBe(String(KLINE_WINDOW_BARS));
    expect(dataset(wrapper, "window-start")).toBe(String(initialStart + early.length));
  });

  it("loadOlder 与 store props 更新同批到达：只前插一次，不重复", async () => {
    const tail = makeBars(KLINE_WINDOW_BARS);
    const early = makeBars(2000, -2000);
    let wrapper: ReturnType<typeof mountKLineChart> | null = null;
    const loadOlder = vi.fn(async () => {
      // 模拟 store：先写 bars（props 头部新增），再返回本页。
      await wrapper?.setProps({ bars: [...early, ...tail] });
      return { bars: early, hasMore: true };
    });
    wrapper = mountKLineChart({ bars: tail, loadOlder });
    await flushPromises();
    const chart = wrapper;
    chartMock.resetData.mockClear();

    const first = await forwardPageAsync();
    await flushPromises();

    expect(chartMock.resetData).not.toHaveBeenCalled();
    expect(first.data).toHaveLength(early.length);
    expect(first.more).toEqual({ forward: true, backward: false });
    expect(dataset(chart, "window-bars")).toBe(String(KLINE_WINDOW_BARS + early.length));
    expect(dataset(chart, "window-start")).toBe("0");
  });
});
