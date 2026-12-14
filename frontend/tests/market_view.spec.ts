/** MarketView 列表态：加载失败可重试、无品种与搜索无结果文案区分（P1）。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { NMessageProvider } from "naive-ui";
import MarketView from "../src/features/market/MarketView.vue";
import Sparkline from "../src/components/Sparkline.vue";
import { useMarketStore } from "../src/stores/market";
import { MARKET_LIST_CACHE_IDLE_MS } from "../src/lib/market_list_cache";
import {
  isSymbolViewPrefetched,
  resetSymbolViewPrefetch,
} from "../src/lib/route_prefetch";
import type { InstrumentItem, QuoteSnapshot } from "../src/api/market";
import {
  LIST_POLL_MS,
  LIST_POLL_QUIET_MS,
  LIST_SPARK_MS,
  LIST_SPARK_QUIET_MS,
  TRADING_DAY_CHECK_MS,
} from "../src/lib/market_cadence";
import { currentTradingDay } from "../src/lib/trading_sessions";
import { localIso } from "../src/lib/list_sparkline";
import { jsonResponse } from "./helpers/http";
import { mountWithProviders } from "./helpers/mount";

const pushMock = vi.hoisted(() => vi.fn());

vi.mock("vue-router", () => ({
  useRouter: () => ({ push: pushMock }),
}));

// 首屏空闲预取会动态 import SymbolView：测试替换为轻量组件，避免加载真实图表依赖。
vi.mock("../src/features/market/SymbolView.vue", () => ({
  default: { name: "SymbolViewStub", template: "<div />" },
}));

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

/** IntersectionObserver 替身：jsdom 不实现，手动触发可见性回调模拟滚动。 */
class IntersectionObserverStub {
  static instances: IntersectionObserverStub[] = [];
  elements: Element[] = [];
  constructor(private callback: IntersectionObserverCallback) {
    IntersectionObserverStub.instances.push(this);
  }
  observe(el: Element): void {
    this.elements.push(el);
  }
  unobserve(el: Element): void {
    this.elements = this.elements.filter((item) => item !== el);
  }
  disconnect(): void {
    this.elements = [];
  }
  takeRecords(): IntersectionObserverEntry[] {
    return [];
  }
  /** 一次滚动：按 visible 判定每个被观察卡片是否进入视口，聚合成一次回调。 */
  trigger(visible: (el: Element) => boolean): void {
    this.callback(
      this.elements.map(
        (target) => ({ target, isIntersecting: visible(target) }) as IntersectionObserverEntry,
      ),
      this as unknown as IntersectionObserver,
    );
  }
}

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  readyState = 0;
  closed = false;
  constructor(public url: string) {
    FakeEventSource.instances.push(this);
  }
  close(): void {
    this.closed = true;
    this.readyState = 2;
  }
}

function batchEntry(
  symbol: string,
  last: string,
  ts: string,
  overrides: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    symbol,
    ts,
    last,
    pre_settlement: "3000",
    change_pct: 0,
    avg: last,
    volume: "1",
    source: "tq",
    quality: "display_only",
    live: true,
    ...overrides,
  };
}

/** 发一条列表批量行情帧（md.quotes.batch）：一帧可含多个品种。 */
function emitBatch(
  source: FakeEventSource,
  entries: Array<Record<string, unknown>>,
  overrides: Record<string, unknown> = {},
): void {
  const quotes = Object.fromEntries(entries.map((entry) => [String(entry.symbol), entry]));
  source.onmessage?.({
    data: JSON.stringify({
      channel: "md.quotes.batch",
      payload: {
        type: "quotes.batch",
        source: "tq",
        count: entries.length,
        ts: entries[entries.length - 1]?.ts ?? "",
        quotes,
        ...overrides,
      },
    }),
  } as MessageEvent);
}

function liveQuote(overrides: Partial<QuoteSnapshot> = {}): QuoteSnapshot {
  return {
    symbol: "rb",
    ts: new Date().toISOString(),
    last: "3010",
    pre_settlement: "3000",
    change_pct: 0.33,
    source: "ctp",
    quality: "executable",
    environment: "LIVE",
    live: true,
    ...overrides,
  };
}

/** 当前交易日内的时刻（`today_ts` 只收当前交易日窗口内的点）。
 *  21:00 夜盘开盘后 currentTradingDay 才切到次日，setHours 落在次日夜盘/日盘窗口内同样有效。 */
function tradingTs(hour: number, minute: number, symbol = "rb"): string {
  const day = currentTradingDay(symbol);
  const date = new Date(day.base);
  date.setHours(hour, minute, 0, 0);
  return localIso(date.getTime());
}

function instrument(overrides: Partial<InstrumentItem> = {}): InstrumentItem {
  return {
    symbol: "rb",
    name: "螺纹钢",
    exchange: "SHFE",
    multiplier: "10",
    tick_size: "1",
    last_close: 3032,
    prev_close: 3031,
    change_pct: 0.03,
    has_minute: true,
    ...overrides,
  };
}

let instrumentsHandler: () => Promise<Response>;

/** 所有已挂载实例在用例结束时统一卸载：模块级缓存只允许一个活动实例刷新，
 *  残留实例的 1s 定时器会污染后续用例的引用断言。 */
const mounted: Array<{ unmount: () => void }> = [];

/** 等一次 sparkline 刷新节拍（MarketView 内部 1s）。 */
function waitSparkRefresh(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 1_100));
}

async function mountMarketView(pinia = createPinia()) {
  setActivePinia(pinia);
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("IntersectionObserver", IntersectionObserverStub);
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/market/instruments")) return instrumentsHandler();
      if (url.includes("/api/market/quotes")) return jsonResponse({ quotes: {} });
      return jsonResponse({});
    }),
  );
  const wrapper = mountWithProviders(MarketView, { pinia });
  mounted.push(wrapper);
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  instrumentsHandler = async () => jsonResponse({ instruments: [] });
  FakeEventSource.instances = [];
  IntersectionObserverStub.instances = [];
  pushMock.mockClear();
  resetSymbolViewPrefetch();
  // 手工 mount 的用例也要有 EventSource（列表页会建批量 tick 订阅）。
  vi.stubGlobal("EventSource", FakeEventSource);
});

afterEach(() => {
  // 卸载残留实例：停止 1s 走势定时器并注销活动实例，避免跨用例污染引用断言。
  for (const wrapper of mounted.splice(0)) {
    try {
      wrapper.unmount();
    } catch {
      // 用例内已卸载
    }
  }
  vi.useRealTimers();
  vi.unstubAllGlobals();
  resetSymbolViewPrefetch();
});

describe("MarketView 列表状态", () => {
  it("品种加载失败：显示区域错误 + 重试；重试成功后不再显示错误", async () => {
    instrumentsHandler = async () =>
      ({ ok: false, status: 500, text: async () => "boom" }) as Response;
    const wrapper = await mountMarketView();

    expect(wrapper.get('[data-testid="market-error"]').text()).toContain("品种列表加载失败");
    expect(wrapper.find('[data-testid="market-no-match"]').exists()).toBe(false);
    // 错误态的 0 往往是请求失败，不显示「共 0 个品种」误导为空数据。
    expect(wrapper.get('[data-testid="market-count"]').text()).toContain("品种数未知");

    instrumentsHandler = async () => jsonResponse({ instruments: [] });
    await wrapper.get('[data-testid="market-retry"]').trigger("click");
    await flushPromises();

    expect(wrapper.find('[data-testid="market-error"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="market-empty"]').text()).toContain("暂无可交易品种");
    expect(wrapper.get('[data-testid="market-count"]').text()).toContain("共 0 个品种");
  });

  it("无品种与搜索无结果使用不同文案", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const market = useMarketStore();
    market.instruments = [instrument()];
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });

    const wrapper = mount(
      {
        components: { MarketView, NMessageProvider },
        template: `<n-message-provider><MarketView /></n-message-provider>`,
      },
      { global: { plugins: [pinia] } },
    );
    mounted.push(wrapper);
    await flushPromises();

    // 有品种：不显示空态
    expect(wrapper.find('[data-testid="market-empty"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="market-no-match"]').exists()).toBe(false);

    await wrapper.get("input").setValue("zzz");
    expect(wrapper.get('[data-testid="market-no-match"]').text()).toContain("未找到匹配品种");
    expect(wrapper.find('[data-testid="market-empty"]').exists()).toBe(false);
  });

  it("搜索计数随筛选联动，空态可一键清除搜索（U-10）", async () => {
    const list = [
      instrument({ symbol: "rb", name: "螺纹钢" }),
      instrument({ symbol: "hc", name: "热卷" }),
    ];
    instrumentsHandler = async () => jsonResponse({ instruments: list });
    const wrapper = await mountMarketView();

    const count = () => wrapper.get('[data-testid="market-count"]').text();
    expect(count()).toContain("共 2 个品种");
    expect(wrapper.findAll(".market-card")).toHaveLength(2);

    await wrapper.get("input").setValue("rb");
    expect(count()).toContain("匹配 1 / 共 2 个品种");
    expect(wrapper.findAll(".market-card")).toHaveLength(1);

    await wrapper.get("input").setValue("zzz");
    expect(count()).toContain("匹配 0 / 共 2 个品种");
    const empty = wrapper.get('[data-testid="market-no-match"]');
    expect(empty.text()).toContain("未找到匹配品种");
    expect(empty.text()).toContain("试试品种代码");

    await wrapper.get('[data-testid="market-clear-search"]').trigger("click");
    expect(count()).toContain("共 2 个品种");
    expect(wrapper.findAll(".market-card")).toHaveLength(2);
    expect(wrapper.find('[data-testid="market-no-match"]').exists()).toBe(false);
  });

  it("品种加载在途时卸载：完成回调不得重建 watchQuotes（离页不复活 SSE）", async () => {
    let resolveInstruments!: (response: Response) => void;
    instrumentsHandler = () =>
      new Promise<Response>((resolve) => {
        resolveInstruments = resolve;
      });

    const pinia = createPinia();
    setActivePinia(pinia);
    const market = useMarketStore();
    const watchSpy = vi.spyOn(market, "watchQuotes");

    const wrapper = await mountMarketView(pinia);
    // 首屏 loadInstruments 挂起：尚未建立行情订阅。
    expect(watchSpy).not.toHaveBeenCalled();

    wrapper.unmount();
    resolveInstruments(jsonResponse({ instruments: [instrument()] }));
    await flushPromises();

    // 卸载后 then 回调必须被 guard 拦住，否则会重新建 md.quotes.batch 连接。
    expect(watchSpy).not.toHaveBeenCalled();
  });

  it("重试请求在途时卸载：完成回调同样不得重建 watchQuotes（离页不复活 SSE）", async () => {
    // 首屏加载失败：页面出现重试入口，此时尚未建立批量行情订阅。
    instrumentsHandler = async () =>
      ({ ok: false, status: 500, text: async () => "boom" }) as Response;

    const pinia = createPinia();
    setActivePinia(pinia);
    const market = useMarketStore();
    const watchSpy = vi.spyOn(market, "watchQuotes");

    const wrapper = await mountMarketView(pinia);
    expect(wrapper.find('[data-testid="market-retry"]').exists()).toBe(true);
    // 首屏失败后 onMounted 的 then 仍会 refreshList（空品种 → watchQuotes([]) 直接返回），
    // 这里只关注「重试」路径，清掉挂载阶段的调用记录。
    watchSpy.mockClear();

    // 用户点重试后请求挂起：期间离页，完成回调不得 refreshList（与首屏加载同一 guard）。
    let resolveRetry!: (response: Response) => void;
    instrumentsHandler = () =>
      new Promise<Response>((resolve) => {
        resolveRetry = resolve;
      });

    await wrapper.get('[data-testid="market-retry"]').trigger("click");
    wrapper.unmount();
    resolveRetry(jsonResponse({ instruments: [instrument()] }));
    await flushPromises();

    expect(watchSpy).not.toHaveBeenCalled();
  });

  it("无品种（无错误）显示暂无可交易品种，不显示搜索无结果", async () => {
    const wrapper = await mountMarketView();

    const empty = wrapper.get('[data-testid="market-empty"]');
    expect(empty.text()).toContain("暂无可交易品种");
    expect(empty.text()).toContain("请确认行情服务已启动");
    expect(wrapper.find('[data-testid="market-empty-retry"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="market-no-match"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="market-error"]').exists()).toBe(false);
  });
});

describe("MarketView 列表响应性（点击不被加载遮罩阻塞）", () => {
  it("已有品种时慢刷新（loading=true）不遮罩列表，卡片仍可点击进详情", async () => {
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });
    const wrapper = await mountMarketView();
    const market = useMarketStore();

    // 模拟慢 instruments 重试：loading 持续为 true，但已有卡片必须保持可交互。
    market.loading = true;
    await nextTick();

    // 不再使用 n-spin 包裹列表（其 spinning 状态会给内容加 pointer-events:none）。
    expect(wrapper.find(".n-spin-container").exists()).toBe(false);
    expect(wrapper.find(".n-spin-content--spinning").exists()).toBe(false);
    expect(wrapper.findAll(".market-card")).toHaveLength(1);

    await wrapper.get(".market-card").trigger("click");
    expect(pushMock).toHaveBeenCalledWith("/market/rb");
  });

  it("首次加载无品种才显示骨架；数据到达后骨架消失、卡片出现", async () => {
    let resolveInstruments!: (value: Response) => void;
    instrumentsHandler = () =>
      new Promise<Response>((resolve) => {
        resolveInstruments = resolve;
      });
    const wrapper = await mountMarketView();

    expect(wrapper.find('[data-testid="market-loading"]').exists()).toBe(true);
    expect(wrapper.find(".n-spin-container").exists()).toBe(false);
    // 骨架卡不算真实品种卡
    expect(wrapper.findAll('[data-testid="market-card"]')).toHaveLength(0);

    resolveInstruments(jsonResponse({ instruments: [instrument()] }));
    await flushPromises();

    expect(wrapper.find('[data-testid="market-loading"]').exists()).toBe(false);
    expect(wrapper.findAll('[data-testid="market-card"]')).toHaveLength(1);
  });

  it("高频 tick 到达时点击同步触发路由；合并窗口后价格更新", async () => {
    const list = [
      instrument({ symbol: "rb", name: "螺纹钢" }),
      instrument({ symbol: "hc", name: "热卷", today_closes: [3000, 3002], today_ts: [tradingTs(9, 0), tradingTs(9, 5)] }),
    ];
    instrumentsHandler = async () => jsonResponse({ instruments: list });
    const wrapper = await mountMarketView();
    const market = useMarketStore();
    const source = FakeEventSource.instances[FakeEventSource.instances.length - 1];

    // 一个合并窗口内灌入 60 帧（模拟 86 品种高频 tick），列表尚未重渲染。
    for (let i = 0; i < 60; i += 1) {
      emitBatch(source, [
        batchEntry(i % 2 === 0 ? "rb" : "hc", String(3000 + i), "2026-11-13T09:59:55"),
      ]);
    }
    expect(market.quotes).toEqual({});

    // 点击不等待合并窗口，直接路由。
    await wrapper.get(".market-card").trigger("click");
    expect(pushMock).toHaveBeenCalledWith("/market/rb");

    // 窗口结束后批量写入（60 帧都在同一交易分钟，每品种只保留一个分时点）。
    await new Promise((resolve) => setTimeout(resolve, 350));
    expect(market.quotes.rb?.last).toBe("3058");
    expect(market.quotes.hc?.last).toBe("3059");
    expect(market.tickSeries.rb?.length).toBe(1);
    expect(market.tickSeries.hc?.length).toBe(1);
    expect(market.tickSeries.rb?.[0].price).toBe(3058);
    expect(market.tickSeries.hc?.[0].price).toBe(3059);
  });
});

describe("MarketView 实时走势", () => {
  it("sparkline 使用实时 tickSeries 追加更新，颜色跟随实时涨跌", async () => {
    const item = instrument({
      today_closes: [3000, 3002],
      today_ts: [tradingTs(9, 0), tradingTs(9, 5)],
    });
    instrumentsHandler = async () => jsonResponse({ instruments: [item] });
    const wrapper = await mountMarketView();
    const market = useMarketStore();

    market.quotes = { rb: liveQuote() };
    await nextTick();
    const spark = wrapper.findComponent(Sparkline);
    expect(spark.props("values")).toEqual([3000, 3002]);
    expect(spark.props("up")).toBe(true);

    // 实时 tick 到达：历史末尾之后追加，不再只读静态 today_closes
    market.tickSeries = {
      rb: [{ ts: Date.parse(tradingTs(9, 6)), price: 2990, avg: null }],
    };
    await nextTick();
    // 走势按 1s 节流刷新：tick 合并写入后不会立刻重算 SVG path。
    expect(spark.props("values")).toEqual([3000, 3002]);
    await waitSparkRefresh();
    expect(spark.props("values")).toEqual([3000, 3002, 2990]);
    // 颜色仍按实时涨跌幅（正）着色，不按走势最后一点方向
    expect(spark.props("up")).toBe(true);
  });

  it("价格随合并窗口更新，sparkline 降频到 1s（高频 tick 不重算全部 path）", async () => {
    const item = instrument({
      today_closes: [3000, 3002],
      today_ts: [tradingTs(9, 0), tradingTs(9, 5)],
    });
    instrumentsHandler = async () => jsonResponse({ instruments: [item] });
    const wrapper = await mountMarketView();
    const market = useMarketStore();
    const spark = wrapper.findComponent(Sparkline);
    const valuesBefore = spark.props("values");

    // 价格快照更新（250ms 批量窗口的产物）：价格文本立刻更新。
    market.quotes = { rb: liveQuote({ last: "3066" }) };
    await nextTick();
    expect(wrapper.get(".mc-price").text()).toContain("3,066");

    // 同一时刻的 tick 序列变化：1s 节拍内 sparkline 保持原数组引用。
    market.tickSeries = {
      rb: [{ ts: Date.parse(tradingTs(9, 6)), price: 3066, avg: null }],
    };
    await nextTick();
    expect(spark.props("values")).toBe(valuesBefore);

    await waitSparkRefresh();
    expect(spark.props("values")).toEqual([3000, 3002, 3066]);
  });

  it("单品种 tick 只重建该品种 sparkline，未变化品种复用缓存对象", async () => {
    const rb = instrument({
      symbol: "rb",
      name: "螺纹钢",
      today_closes: [3000, 3002],
      today_ts: [tradingTs(9, 0), tradingTs(9, 5)],
    });
    const hc = instrument({
      symbol: "hc",
      name: "热卷",
      today_closes: [3300, 3302],
      today_ts: [tradingTs(9, 0), tradingTs(9, 5)],
    });
    instrumentsHandler = async () => jsonResponse({ instruments: [rb, hc] });
    const wrapper = await mountMarketView();
    const source = FakeEventSource.instances[FakeEventSource.instances.length - 1];
    const streak = (symbol: string) =>
      wrapper
        .findAllComponents(Sparkline)
        .find((item) => item.props("symbol") === symbol)!;

    const rbValues = streak("rb").props("values");
    const hcBefore = streak("hc").props("values");

    emitBatch(source, [batchEntry("hc", "3310", tradingTs(9, 6))]);
    // 先等批量合并窗口（250ms）写入 tickSeries，再等走势刷新节拍（1s）。
    await new Promise((resolve) => setTimeout(resolve, 350));
    await waitSparkRefresh();

    // rb 无新 tick：走势数组保持同引用（不因其他品种更新而全量重算）。
    expect(streak("rb").props("values")).toBe(rbValues);
    // hc 收到 tick：只重建 hc 的序列。
    expect(streak("hc").props("values")).not.toBe(hcBefore);
    expect(streak("hc").props("values")).toContain(3310);
  });

  it("列表页只建一条 SSE 连接并订阅 md.quotes.batch（86 品种不分块）", async () => {
    const instruments = Array.from({ length: 86 }, (_, i) =>
      instrument({ symbol: `s${i}`, name: `品种${i}` }),
    );
    instrumentsHandler = async () => jsonResponse({ instruments });
    await mountMarketView();

    expect(FakeEventSource.instances).toHaveLength(1);
    const raw = FakeEventSource.instances[0].url.split("channels=")[1] ?? "";
    expect(decodeURIComponent(raw)).toBe("md.quotes.batch");
  });

  it("列表页卸载时关闭批量行情订阅，但保留 tickSeries 供返回列表复用", async () => {
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });
    const wrapper = await mountMarketView();
    expect(FakeEventSource.instances).toHaveLength(1);
    const market = useMarketStore();
    market.tickSeries = {
      rb: [{ ts: Date.parse(tradingTs(9, 6)), price: 2990, avg: null }],
      other: [{ ts: Date.parse(tradingTs(9, 6)), price: 1, avg: null }],
    };

    wrapper.unmount();

    // SSE 必须立刻关闭，但序列保留：详情→返回列表不重建 86 条 sparkline。
    expect(FakeEventSource.instances.every((source) => source.closed)).toBe(true);
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.other).toHaveLength(1);
  });

  it("离开列表 60s 空闲后释放列表 tickSeries（非本页品种仅剩余详情页那个）", async () => {
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });
    const wrapper = await mountMarketView();
    const market = useMarketStore();
    market.tickSeries = {
      rb: [{ ts: Date.parse(tradingTs(9, 6)), price: 2990, avg: null }],
    };

    // 空闲清理定时器在 unmount 时才创建，先切假定时器才能精确推进 60s。
    vi.useFakeTimers();
    wrapper.unmount();
    expect(market.tickSeries.rb).toHaveLength(1);

    vi.advanceTimersByTime(MARKET_LIST_CACHE_IDLE_MS);
    expect(market.tickSeries.rb).toBeUndefined();
    vi.useRealTimers();
  });

  it("从详情返回列表：复用 tickSeries / 卡片模型缓存，sparkline 数组引用不变", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const list = [
      instrument({
        symbol: "rb",
        name: "螺纹钢",
        today_closes: [3000, 3002],
        today_ts: [tradingTs(9, 0), tradingTs(9, 5)],
      }),
    ];
    instrumentsHandler = async () => jsonResponse({ instruments: list });
    // 模拟列表/详情期间已积累的实时序列。
    const ticks = [{ ts: Date.parse(tradingTs(9, 6)), price: 2990, avg: null }];
    useMarketStore().tickSeries = { rb: ticks };

    const first = await mountMarketView(pinia);
    const before = first.findComponent(Sparkline).props("values");
    expect(before).toEqual([3000, 3002, 2990]);
    first.unmount();

    // 模拟返回列表前 store 仍有该品种序列（数组引用不变才会命中缓存）。
    const market = useMarketStore();
    market.tickSeries = { ...market.tickSeries, rb: ticks };

    // 返回列表：同一 pinia（store 数据保留）+ 模块级卡片缓存，直接命中同一走势对象，
    // 不会重新 buildListSparkline / 重算 SVG path。
    const second = await mountMarketView(pinia);
    const after = second.findComponent(Sparkline).props("values");
    expect(after).toBe(before);
    expect(after).toEqual([3000, 3002, 2990]);
    second.unmount();
  });
});

describe("MarketView 详情模块空闲预取", () => {
  it("首屏稳定后空闲预取 SymbolView 一次；hover 不重复，点击仍正常跳转", async () => {
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });
    const idle = vi.fn((cb: () => void) => {
      cb();
      return 1;
    });
    vi.stubGlobal("requestIdleCallback", idle);
    vi.stubGlobal("cancelIdleCallback", vi.fn());

    const wrapper = await mountMarketView();
    await flushPromises();

    // 品种到达（首屏稳定）后调度一次空闲预取；列表本身无错误、卡片已渲染。
    expect(idle).toHaveBeenCalledTimes(1);
    expect(isSymbolViewPrefetched()).toBe(true);
    expect(wrapper.find('[data-testid="market-error"]').exists()).toBe(false);
    expect(wrapper.findAll(".market-card")).toHaveLength(1);

    // hover 只共享已有预取（lib 内 no-op），不再新增调度；点击路由不变。
    const card = wrapper.get(".market-card");
    await card.trigger("pointerenter");
    expect(idle).toHaveBeenCalledTimes(1);

    await card.trigger("click");
    expect(pushMock).toHaveBeenCalledWith("/market/rb");
  });

  it("返回列表（store 已有品种）挂载即空闲调度，重复挂载不重复 import", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    useMarketStore().instruments = [instrument()];
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });
    const idle = vi.fn((cb: () => void) => {
      cb();
      return 1;
    });
    vi.stubGlobal("requestIdleCallback", idle);
    vi.stubGlobal("cancelIdleCallback", vi.fn());

    const first = await mountMarketView(pinia);
    await flushPromises();
    expect(idle).toHaveBeenCalledTimes(1);
    expect(isSymbolViewPrefetched()).toBe(true);

    first.unmount();
    const second = await mountMarketView(pinia);
    await flushPromises();

    // 模块已预取：返回列表再次挂载不再调度/import。
    expect(idle).toHaveBeenCalledTimes(1);
    expect(second.findAll(".market-card")).toHaveLength(1);
  });

  it("无品种（首屏空/加载失败）不预取无用详情模块", async () => {
    const idle = vi.fn((cb: () => void) => {
      cb();
      return 1;
    });
    vi.stubGlobal("requestIdleCallback", idle);

    await mountMarketView();
    await flushPromises();

    expect(idle).not.toHaveBeenCalled();
    expect(isSymbolViewPrefetched()).toBe(false);
  });
});

describe("MarketView 分批刷新优先集", () => {
  it("视口内卡片进入 store 优先集，滚出后移出（滚动不重建卡片 DOM）", async () => {
    const list = [
      instrument({ symbol: "rb", name: "螺纹钢" }),
      instrument({ symbol: "hc", name: "热卷" }),
    ];
    instrumentsHandler = async () => jsonResponse({ instruments: list });
    const wrapper = await mountMarketView();
    const market = useMarketStore();
    await nextTick();
    await nextTick();

    const observer = IntersectionObserverStub.instances[0];
    expect(observer).toBeDefined();
    expect(observer.elements).toHaveLength(2);

    const setPriority = vi.spyOn(market, "setListQuotePriority");
    // 滚动：只有 hc 在视口内。
    observer.trigger((el) => (el as HTMLElement).dataset.symbol === "hc");
    await new Promise((resolve) => setTimeout(resolve, 40));
    expect(setPriority).toHaveBeenLastCalledWith(["hc"]);

    // 继续滚动：全部滚出视口后优先集清空（价格仍会按顺序全部落地）。
    observer.trigger(() => false);
    await new Promise((resolve) => setTimeout(resolve, 40));
    expect(setPriority).toHaveBeenLastCalledWith([]);

    // v-memo + 引用缓存：滚动只更新优先集，不重建卡片节点。
    expect(wrapper.findAll(".market-card")).toHaveLength(2);
  });

  it("搜索命中品种加入优先集（不改变分组与筛选结果）", async () => {
    const list = [
      instrument({ symbol: "rb", name: "螺纹钢" }),
      instrument({ symbol: "hc", name: "热卷" }),
    ];
    instrumentsHandler = async () => jsonResponse({ instruments: list });
    const wrapper = await mountMarketView();
    const market = useMarketStore();
    const setPriority = vi.spyOn(market, "setListQuotePriority");

    await wrapper.get("input").setValue("hc");
    await new Promise((resolve) => setTimeout(resolve, 40));

    expect(setPriority).toHaveBeenLastCalledWith(["hc"]);
    expect(wrapper.findAll(".market-card")).toHaveLength(1);
  });
});

describe("MarketView 静市降频", () => {
  it("仅全 closed 降频；unavailable/display_only 保持常规节奏", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const market = useMarketStore();
    market.instruments = [instrument()];
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });

    const spy = vi.spyOn(window, "setInterval");
    try {
      await mountMarketView(pinia);
      const delays = () => spy.mock.calls.map((call) => Number(call[1]));

      // 全 closed：进入静市降频（重建顺序固定：poll → spark → 交易日巡检）。
      spy.mockClear();
      market.quotes = { rb: liveQuote({ quality: "closed", live: false }) };
      await nextTick();
      expect(delays()).toEqual([LIST_POLL_QUIET_MS, LIST_SPARK_QUIET_MS, TRADING_DAY_CHECK_MS]);

      // 无行情（unavailable）：价格虽不变但随时可能恢复，恢复常规节奏。
      spy.mockClear();
      market.quotes = { rb: liveQuote({ quality: "unavailable", live: false }) };
      await nextTick();
      expect(delays()).toEqual([LIST_POLL_MS, LIST_SPARK_MS, TRADING_DAY_CHECK_MS]);

      // 再次收盘后出现可展示质量（display_only）：立即恢复常规节奏。
      spy.mockClear();
      market.quotes = { rb: liveQuote({ quality: "closed", live: false }) };
      await nextTick();
      expect(delays()).toEqual([LIST_POLL_QUIET_MS, LIST_SPARK_QUIET_MS, TRADING_DAY_CHECK_MS]);

      spy.mockClear();
      market.quotes = { rb: liveQuote({ quality: "display_only", source: "tq" }) };
      await nextTick();
      expect(delays()).toEqual([LIST_POLL_MS, LIST_SPARK_MS, TRADING_DAY_CHECK_MS]);
    } finally {
      spy.mockRestore();
    }
  });
});

describe("MarketView 交易日巡检（长驻页面跨日）", () => {
  // 只伪造 setInterval/clearInterval/Date：flushPromises 依赖真实 setTimeout。
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    vi.setSystemTime(new Date(2026, 10, 13, 9, 30));
  });

  afterEach(() => {
    Reflect.deleteProperty(document, "hidden");
    vi.useRealTimers();
  });

  it("同日巡检不触发；跨日触发 loadInstruments 刷新走势，不重建 SSE/卡片节点", async () => {
    const list = [
      instrument({ symbol: "rb", name: "螺纹钢" }),
      instrument({ symbol: "hc", name: "热卷" }),
    ];
    instrumentsHandler = async () => jsonResponse({ instruments: list });
    const wrapper = await mountMarketView();
    const market = useMarketStore();
    const loadSpy = vi.spyOn(market, "loadInstruments");
    const sseBefore = FakeEventSource.instances.length;
    const cardBefore = wrapper.findAll(".market-card")[0].element;

    // 同一交易日内 60s 巡检：签名不变，不重拉。
    vi.setSystemTime(new Date(2026, 10, 13, 10, 0));
    vi.advanceTimersByTime(TRADING_DAY_CHECK_MS);
    await flushPromises();
    expect(loadSpy).not.toHaveBeenCalled();

    // 跨日：签名变化 → 重拉品种 + 走势；SSE 复用、卡片 DOM 节点不重建。
    vi.setSystemTime(new Date(2026, 10, 14, 9, 30));
    vi.advanceTimersByTime(TRADING_DAY_CHECK_MS);
    await flushPromises();
    expect(loadSpy).toHaveBeenCalledTimes(1);
    expect(FakeEventSource.instances).toHaveLength(sseBefore);
    expect(wrapper.findAll(".market-card")[0].element).toBe(cardBefore);
  });

  it("隐藏期间暂停巡检，恢复可见立即补一次检查", async () => {
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });
    await mountMarketView();
    const market = useMarketStore();
    const loadSpy = vi.spyOn(market, "loadInstruments");

    Object.defineProperty(document, "hidden", { configurable: true, get: () => true });
    document.dispatchEvent(new Event("visibilitychange"));

    vi.setSystemTime(new Date(2026, 10, 14, 9, 30));
    vi.advanceTimersByTime(TRADING_DAY_CHECK_MS * 2);
    await flushPromises();
    // 隐藏时定时器已清：跨日也不会在后台发请求。
    expect(loadSpy).not.toHaveBeenCalled();

    Object.defineProperty(document, "hidden", { configurable: true, get: () => false });
    document.dispatchEvent(new Event("visibilitychange"));
    await flushPromises();
    expect(loadSpy).toHaveBeenCalledTimes(1);
  });

  it("卸载后巡检定时器清理：跨日不再发请求", async () => {
    instrumentsHandler = async () => jsonResponse({ instruments: [instrument()] });
    const wrapper = await mountMarketView();
    const market = useMarketStore();
    const loadSpy = vi.spyOn(market, "loadInstruments");

    wrapper.unmount();
    vi.setSystemTime(new Date(2026, 10, 14, 9, 30));
    vi.advanceTimersByTime(TRADING_DAY_CHECK_MS * 2);
    await flushPromises();
    expect(loadSpy).not.toHaveBeenCalled();
  });
});
