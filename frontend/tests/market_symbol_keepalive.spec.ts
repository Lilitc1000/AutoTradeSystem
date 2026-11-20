/** 列表↔详情 KeepAlive 往返：不重建 SSE/图表/DOM，停用期间不建订阅，可见性恢复补一次。
 *
 *  背景：App.vue 只对 MarketView/SymbolView 启用 `<KeepAlive :max="2">`，避免每次
 *  返回列表都重建 86 张卡片、sparkline SVG、K 线 canvas 与全部监听器。本用例用
 *  真实 MarketView/SymbolView + 桩掉的 klinecharts（jsdom 无 canvas）验证：
 *  - 往返 10 次后活跃 EventSource ≤1、klinecharts init 只 1 次、DOM/listener 不增长；
 *  - deactivated 期间外部事件不建订阅（SSE/manual-view）；
 *  - activated 重新 watchSymbol/refreshQuote；
 *  - 页面隐藏暂停列表 5s 轮询，可见后补一次。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { defineComponent, nextTick, reactive, ref } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { NMessageProvider } from "naive-ui";
import MarketView from "../src/views/MarketView.vue";
import SymbolView from "../src/views/SymbolView.vue";
import KLineChart from "../src/components/KLineChart.vue";
import type { InstrumentItem, QuoteSnapshot } from "../src/api/market";
import { useMarketStore } from "../src/stores/market";
import { useAuthStore } from "../src/stores/auth";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import { currentTradingDay } from "../src/lib/trading_sessions";
import { localIso } from "../src/lib/list_sparkline";

/** 当前交易日内的时刻：列表 sparkline 只收当前交易日窗口内的 today_ts。 */
function tradingTs(hour: number, minute: number, symbol = "rb"): string {
  const day = currentTradingDay(symbol);
  const date = new Date(day.base);
  date.setHours(hour, minute, 0, 0);
  return localIso(date.getTime());
}

const routeState = vi.hoisted(() => ({ name: "symbol", params: { symbol: "rb" } }));
const pushMock = vi.hoisted(() => vi.fn());

vi.mock("vue-router", async () => {
  // 响应式 route：用例通过 `reactive(routeState)` 复用同一代理模拟真实路由变化。
  const { reactive } = await import("vue");
  const route = reactive(routeState);
  return {
    useRouter: () => ({ push: pushMock }),
    useRoute: () => route,
  };
});

const { initMock, disposeMock, chartMock } = vi.hoisted(() => {
  const chartMock = {
    setSymbol: vi.fn(),
    setPeriod: vi.fn(),
    setDataLoader: vi.fn(),
    resetData: vi.fn(),
    getDataList: vi.fn(() => []),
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
    chartMock,
    initMock: vi.fn(() => chartMock),
    disposeMock: vi.fn(),
  };
});

vi.mock("klinecharts", () => ({
  init: initMock,
  dispose: disposeMock,
  registerOverlay: vi.fn(),
}));

vi.mock("../src/lib/indicatorParams", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/lib/indicatorParams")>();
  return { ...actual, loadParamsRemote: vi.fn(async () => null) };
});

function jsonResponse(data: unknown): Response {
  return { ok: true, status: 200, json: async () => data, text: async () => "" } as Response;
}

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  readyState = 0;
  closed = false;
  constructor(public url = "") {
    FakeEventSource.instances.push(this);
  }
  close(): void {
    this.closed = true;
    this.readyState = 2;
  }
}

function activeEventSources(): number {
  return FakeEventSource.instances.filter((source) => !source.closed).length;
}

function instrument(): InstrumentItem {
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
    today_closes: [3000, 3002],
    today_ts: [tradingTs(9, 0), tradingTs(9, 5)],
  };
}

function quote(): QuoteSnapshot {
  return {
    symbol: "rb",
    contract: "rb2701",
    ts: new Date().toISOString(),
    last: "3032",
    pre_settlement: "3031",
    change_pct: 0.03,
    open: "3025",
    high: "3039",
    low: "3028",
    volume: "123456",
    open_interest: "789012",
    source: "ctp",
    quality: "executable",
    environment: "SIM",
    bids: [["3031", "12"]],
    asks: [["3033", "8"]],
    depth_levels: 1,
    live: true,
  };
}

const BAR = {
  ts: "2026-11-13T09:30:00",
  open: 3000,
  high: 3010,
  low: 2990,
  close: 3005,
  volume: 10,
  open_interest: 100,
  final: true,
};

let fetchMock: ReturnType<typeof vi.fn>;
/** 成交接口可注入延迟/不同账号数据（默认空列表）。 */
let tradeHandler: (() => Response | Promise<Response>) | null = null;

function tradeRow(): Record<string, unknown> {
  return {
    id: 101,
    order_pk: 1,
    quantity: "1",
    price: "3005",
    commission: "0",
    ts: "2026-11-13T09:30:00",
    account_id: 1,
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    pnl: null,
  };
}

function stubFetch(): void {
  fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/api/market/instruments")) {
      return jsonResponse({ instruments: [instrument()] });
    }
    if (url.includes("/api/market/quotes")) return jsonResponse({ quotes: {} });
    if (url.includes("/api/market/quote")) return jsonResponse(quote());
    if (url.includes("/api/market/intervals")) {
      return jsonResponse({
        intervals: [
          { key: "1m", minutes: 1 },
          { key: "day", minutes: 1440 },
        ],
      });
    }
    if (url.includes("/api/market/bars")) {
      return jsonResponse({ symbol: "rb", interval: "day", bars: [BAR], source: "tq" });
    }
    if (url.includes("/api/market/ctp/manual-view")) {
      return jsonResponse({ status: "subscribed", contract: "rb2701" });
    }
    if (url.includes("/api/protective-orders")) return jsonResponse({ protective_orders: [] });
    if (url.includes("/api/trading/trades")) {
      return tradeHandler ? await tradeHandler() : jsonResponse({ trades: [], aggregate: false });
    }
    if (url.includes("/api/trading/positions")) {
      return jsonResponse({
        positions: [],
        local_positions: [],
        broker_positions: [],
        source: "BROKER",
        broker_available: true,
        broker_ok: true,
        broker_checked_at: null,
        account_id: null,
      });
    }
    if (url.includes("/api/trading/account-summary")) {
      return jsonResponse({
        equity: "100000",
        realized: "0",
        unrealized: "0",
        margin_used: "0",
        available: "100000",
        risk_ratio: "0",
        position_count: 0,
        initial_capital: "100000",
        pnl_date: null,
        estimated: false,
        source: "BROKER",
      });
    }
    if (url.includes("/api/accounts")) {
      return jsonResponse({
        accounts: [
          {
            id: 1,
            owner_id: 1,
            name: "账号1",
            broker_id: "9999",
            environment: "SIM",
            effective_environment: "SIM",
            user_id: "e2e1",
            app_id: "simnow_client_test",
            md_front: "tcp://127.0.0.1:1",
            trade_front: "tcp://127.0.0.1:1",
            is_active: true,
            has_auth_code: true,
            last_test_ok: null,
            last_test_at: null,
            last_test_msg: null,
            created_at: "2026-01-01T00:00:00",
          },
        ],
      });
    }
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", fetchMock);
}

/** 与 App.vue 相同的 KeepAlive 配置（include 用组件 name，不是路由 name）。 */
const Harness = defineComponent({
  components: { MarketView, SymbolView },
  props: { view: { type: String, required: true } },
  template: `
    <KeepAlive :max="2" :include="['MarketView', 'SymbolView']">
      <MarketView v-if="view === 'market'" />
      <SymbolView v-else />
    </KeepAlive>
  `,
});

async function mountHarness() {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
    cb(0);
    return 1;
  });
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  stubFetch();

  const Root = defineComponent({
    components: { Harness, NMessageProvider },
    setup() {
      const view = ref<"market" | "detail">("market");
      return { view };
    },
    template: `<n-message-provider><Harness :view="view" /></n-message-provider>`,
  });

  const wrapper = mount(Root, {
    global: {
      plugins: [pinia],
      mocks: { $router: { push: pushMock } },
      stubs: {
        TimeShareChart: true,
        OrderBook: true,
        OrderPanel: true,
        TradeDetailModal: true,
        ProtectiveOrderModal: true,
        OrderConfirmModal: true,
      },
    },
  });
  await flushPromises();
  return { wrapper, vm: wrapper.vm as unknown as { view: "market" | "detail" } };
}

async function switchTo(vm: { view: "market" | "detail" }, view: "market" | "detail") {
  vm.view = view;
  await nextTick();
  await flushPromises();
  await flushPromises();
}

describe("列表↔详情 KeepAlive 往返", () => {
  beforeEach(() => {
    const route = reactive(routeState);
    route.name = "symbol";
    route.params.symbol = "rb";
    tradeHandler = null;
    FakeEventSource.instances = [];
    initMock.mockClear();
    disposeMock.mockClear();
    for (const value of Object.values(chartMock)) {
      if (typeof value === "function" && "mockClear" in value) {
        (value as { mockClear: () => void }).mockClear();
      }
    }
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("往返 10 次：活跃 EventSource≤1、klinecharts 只初始化 1 次、DOM/监听器不增长", async () => {
    const { wrapper, vm } = await mountHarness();
    expect(activeEventSources()).toBe(1); // 列表页单频道
    expect(initMock).not.toHaveBeenCalled();

    await switchTo(vm, "detail");
    expect(activeEventSources()).toBeLessThanOrEqual(1);
    expect(initMock).toHaveBeenCalledTimes(1);
    const klineElement = wrapper.element.querySelector(".kline-wrap");
    expect(klineElement).not.toBeNull();

    const addWindow = vi.spyOn(window, "addEventListener");
    const removeWindow = vi.spyOn(window, "removeEventListener");
    const addDocument = vi.spyOn(document, "addEventListener");
    const removeDocument = vi.spyOn(document, "removeEventListener");
    const listenerBalance = () =>
      addWindow.mock.calls.length +
      addDocument.mock.calls.length -
      removeWindow.mock.calls.length -
      removeDocument.mock.calls.length;
    const baseline = listenerBalance();

    for (let i = 0; i < 10; i += 1) {
      await switchTo(vm, "market");
      expect(activeEventSources()).toBeLessThanOrEqual(1);
      expect(wrapper.element.querySelectorAll(".market-card")).toHaveLength(1);

      await switchTo(vm, "detail");
      expect(activeEventSources()).toBeLessThanOrEqual(1);
      expect(wrapper.element.querySelectorAll(".kline-wrap")).toHaveLength(1);
    }

    // 同一 DOM 节点被复用：KeepAlive 保留详情页，未重建 canvas/图表。
    expect(wrapper.element.querySelector(".kline-wrap")).toBe(klineElement);
    expect(initMock).toHaveBeenCalledTimes(1);
    expect(disposeMock).not.toHaveBeenCalled();
    // 监听器在首次进出后保持恒定，不随往返次数累积。
    expect(listenerBalance()).toBe(baseline);
    expect(wrapper.element.querySelectorAll(".market-card").length).toBeLessThanOrEqual(1);

    wrapper.unmount();
  });

  it("deactivated 期间外部事件不建订阅；activated 恢复 watchSymbol 与 manual-view", async () => {
    const { wrapper, vm } = await mountHarness();
    const market = useMarketStore();
    const watchSymbol = vi.spyOn(market, "watchSymbol");
    const watchQuotes = vi.spyOn(market, "watchQuotes");

    await switchTo(vm, "detail");
    // 缓存后 findAllComponents 找不到失活子树，先拿到组件包装再切走。
    const chartWrapper = wrapper.findComponent(KLineChart);
    expect(chartWrapper.exists()).toBe(true);
    const detailSources = FakeEventSource.instances.length;
    watchSymbol.mockClear();
    watchQuotes.mockClear();
    const refreshQuote = vi.spyOn(market, "refreshQuote");

    // 回到列表：详情页 deactivated（不是卸载），SSE 必须关闭，图表暂停几何换算。
    await switchTo(vm, "market");
    expect(activeEventSources()).toBeLessThanOrEqual(1);
    expect(watchSymbol).not.toHaveBeenCalled();
    expect(chartWrapper.props("paused")).toBe(true);

    // deactivated 期间收到账号切换广播：不得重建 MANUAL_VIEW/SSE。
    const sourcesBefore = FakeEventSource.instances.length;
    const manualCallsBefore = fetchMock.mock.calls.filter((call) =>
      String(call[0]).includes("/api/market/ctp/manual-view"),
    ).length;
    window.dispatchEvent(new CustomEvent("trade-account-changed"));
    await flushPromises();
    expect(FakeEventSource.instances.length).toBe(sourcesBefore);
    expect(
      fetchMock.mock.calls.filter((call) =>
        String(call[0]).includes("/api/market/ctp/manual-view"),
      ).length,
    ).toBe(manualCallsBefore);

    // 再回详情：重新 watchSymbol（复用缓存实例），并补一次 manual-view 续租。
    refreshQuote.mockClear();
    await switchTo(vm, "detail");
    expect(watchSymbol).toHaveBeenCalledTimes(1);
    expect(refreshQuote).toHaveBeenCalledWith("rb");
    expect(wrapper.findComponent(KLineChart).props("paused")).toBe(false);
    expect(FakeEventSource.instances.length).toBeGreaterThan(detailSources);
    expect(activeEventSources()).toBeLessThanOrEqual(1);
    expect(
      fetchMock.mock.calls.filter((call) =>
        String(call[0]).includes("/api/market/ctp/manual-view"),
      ).length,
    ).toBeGreaterThan(manualCallsBefore);
    // 图表组件没有被重建。
    expect(initMock).toHaveBeenCalledTimes(1);

    wrapper.unmount();
  });

  it("离开详情（params 为空）不 release 旧品种、不误订阅/续租", async () => {
    const { wrapper, vm } = await mountHarness();
    await switchTo(vm, "detail");
    const market = useMarketStore();
    const releaseSymbol = vi.spyOn(market, "releaseSymbol");
    const watchSymbol = vi.spyOn(market, "watchSymbol");
    const manualCalls = () =>
      fetchMock.mock.calls.filter((call) =>
        String(call[0]).includes("/api/market/ctp/manual-view"),
      ).length;

    // 真实路由离开详情：/market 没有 :symbol（KeepAlive 下组件不卸载）。
    const route = reactive(routeState);
    route.name = "market";
    route.params.symbol = "";
    await nextTick();
    releaseSymbol.mockClear();
    watchSymbol.mockClear();
    const manualBefore = manualCalls();

    // 离开详情只 deactivate：不得把 symbol 回退成默认品种去 release/重订阅/续租。
    await switchTo(vm, "market");
    expect(releaseSymbol).not.toHaveBeenCalled();
    expect(watchSymbol).not.toHaveBeenCalled();
    expect(manualCalls()).toBe(manualBefore);

    // 返回详情：沿用最后有效品种恢复，不得 release。
    releaseSymbol.mockClear();
    watchSymbol.mockClear();
    route.name = "symbol";
    route.params.symbol = "rb";
    await nextTick();
    await switchTo(vm, "detail");
    expect(releaseSymbol).not.toHaveBeenCalled();
    expect(watchSymbol).toHaveBeenCalledTimes(1);
    expect(watchSymbol).toHaveBeenCalledWith("rb", expect.anything());

    wrapper.unmount();
  });

  it("账号切换：拉取前同步清空旧账号成交标记", async () => {
    tradeHandler = () =>
      jsonResponse({ trades: [tradeRow()], account_id: 1, aggregate: false });
    const { wrapper, vm } = await mountHarness();
    await switchTo(vm, "detail");
    await flushPromises();
    const chart = wrapper.findComponent(KLineChart);
    expect(chart.props("markers")).toHaveLength(1);

    // 新账号请求挂起：旧标记必须在响应前就消失，不能被旧账号数据占位。
    let resolveNext!: (value: Response) => void;
    tradeHandler = () => new Promise<Response>((resolve) => (resolveNext = resolve));
    const tradeAccounts = useTradeAccountsStore();
    const current = tradeAccounts.accounts[0];
    tradeAccounts.accounts = [
      { ...current, is_active: false },
      { ...current, id: 2, name: "账号2", is_active: true },
    ];
    await nextTick();
    expect(chart.props("markers")).toEqual([]);
    expect(wrapper.find('[data-testid="chart-marker-error"]').exists()).toBe(false);

    resolveNext(jsonResponse({ trades: [], account_id: 2, aggregate: false }));
    await flushPromises();
    expect(chart.props("markers")).toEqual([]);

    wrapper.unmount();
  });

  it("deactivate 强制 flush：连续多根 final 一根都不丢", async () => {
    const { wrapper, vm } = await mountHarness();
    await switchTo(vm, "detail");
    // 阻断 rAF/兜底定时器自动 flush，制造「deactivate 前仍有积压」的窗口。
    vi.stubGlobal("requestAnimationFrame", () => 1);
    const market = useMarketStore();
    const source = FakeEventSource.instances.filter(
      (item) => !item.closed && item.url.includes("md.bar.rb"),
    ).pop();
    expect(source).toBeTruthy();
    const finals: Array<[string, string]> = [
      ["2026-11-13T09:31:00", "3101"],
      ["2026-11-13T09:32:00", "3102"],
      ["2026-11-13T09:33:00", "3103"],
    ];
    for (const [ts, close] of finals) {
      source!.onmessage?.({
        data: JSON.stringify({
          channel: "md.bar.rb",
          payload: {
            symbol: "rb",
            interval_minutes: 1,
            ts,
            open: close,
            high: close,
            low: close,
            close,
            volume: "10",
            open_interest: "100",
            final: true,
          },
        }),
      } as MessageEvent);
    }
    expect(market.bars["rb@1m"]).toHaveLength(1); // 尚未 flush

    await switchTo(vm, "market");
    const rows = market.bars["rb@1m"] ?? [];
    expect(rows.map((row) => row.ts)).toEqual([
      "2026-11-13T09:30:00",
      "2026-11-13T09:31:00",
      "2026-11-13T09:32:00",
      "2026-11-13T09:33:00",
    ]);
    expect(rows.map((row) => row.close)).toEqual([3005, 3101, 3102, 3103]);
    expect(market.hasPendingRealtime()).toBe(false);

    wrapper.unmount();
  });

  it("详情页隐藏暂停图表几何，恢复可见补一次报价", async () => {
    const { wrapper, vm } = await mountHarness();
    await switchTo(vm, "detail");
    const chart = wrapper.findComponent(KLineChart);
    const market = useMarketStore();
    const refreshQuote = vi.spyOn(market, "refreshQuote");

    const hidden = { value: false };
    Object.defineProperty(document, "hidden", {
      configurable: true,
      get: () => hidden.value,
    });

    hidden.value = true;
    document.dispatchEvent(new Event("visibilitychange"));
    await nextTick();
    expect(chart.props("paused")).toBe(true);

    refreshQuote.mockClear();
    hidden.value = false;
    document.dispatchEvent(new Event("visibilitychange"));
    await flushPromises();
    expect(chart.props("paused")).toBe(false);
    expect(refreshQuote).toHaveBeenCalledWith("rb");

    wrapper.unmount();
  });

  it("页面隐藏暂停列表 5s 轮询，恢复可见后补一次", async () => {
    vi.useFakeTimers();
    try {
      const { wrapper } = await mountHarness();
      const market = useMarketStore();
      const loadQuotes = vi.spyOn(market, "loadQuotes");
      loadQuotes.mockClear();

      const hidden = { value: false };
      Object.defineProperty(document, "hidden", {
        configurable: true,
        get: () => hidden.value,
      });

      hidden.value = true;
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(10_000);
      expect(loadQuotes).not.toHaveBeenCalled();

      hidden.value = false;
      document.dispatchEvent(new Event("visibilitychange"));
      await flushPromises();
      expect(loadQuotes).toHaveBeenCalled();

      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });
});
