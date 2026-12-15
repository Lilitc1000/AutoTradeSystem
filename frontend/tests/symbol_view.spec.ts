/** SymbolView 头部行情：LIVE 不可用时所有字段统一 `--`，不得部分残留混排。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { defineComponent } from "vue";
import SymbolView from "../src/features/market/SymbolView.vue";
import { useAuthStore } from "../src/stores/auth";
import { useMarketStore } from "../src/stores/market";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import { useKlineInterval, KLINE_INTERVAL_STORAGE_KEY } from "../src/shared/composables/useKlineInterval";
import { DEFAULT_INTERVALS } from "../src/lib/intervals";
import type { ChartMarker } from "../src/lib/trade_markers";
import type { QuoteSnapshot, RollEvent } from "../src/api/market";
import { jsonResponse } from "./helpers/http";
import { mountWithProviders } from "./helpers/mount";

vi.mock("vue-router", () => ({
  useRoute: () => ({ params: { symbol: "rb" } }),
}));

/** 只保留父组件关心的 props，避免真实 klinecharts 在 jsdom 初始化。 */
const KLineChartStub = defineComponent({
  name: "KLineChartStub",
  props: ["bars", "symbol", "interval", "positions", "markers", "protectiveLines", "protectiveRevision", "paused"],
  template: `<div class="kline-stub" />`,
});

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

class FakeEventSource {
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  readyState = 0;
  constructor(public url: string) {}
  close(): void {
    this.readyState = 2;
  }
}

function quote(overrides: Partial<QuoteSnapshot> = {}): QuoteSnapshot {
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
    environment: "LIVE",
    bids: [["3031", "12"]],
    asks: [["3033", "8"]],
    depth_levels: 1,
    live: true,
    ...overrides,
  };
}

let currentQuote: QuoteSnapshot;
let currentBars: Array<Record<string, unknown>> = [];
let currentRollEvents: RollEvent[] = [];
let currentRollStatus: string | null = null;
let currentRollAvailable: boolean | null = null;
let requests: string[] = [];

async function mountSymbolView(
  options: {
    activeAccountId?: number;
    intervals?: Array<{ key: string; minutes: number }>;
  } = {},
) {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
  const tradeAccounts = useTradeAccountsStore();
  tradeAccounts.accounts =
    options.activeAccountId === undefined
      ? []
      : [
          {
            id: options.activeAccountId,
            owner_id: 1,
            is_active: true,
            name: "测试账号",
          } as never,
        ];
  tradeAccounts.loaded = true;
  tradeAccounts.error = null;

  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requests.push(url);
      if (url.includes("/api/accounts")) {
        return jsonResponse({
          accounts: options.activeAccountId === undefined ? [] : [{ id: options.activeAccountId, owner_id: 1, is_active: true, name: "测试账号" }],
        });
      }
      if (url.includes("/api/market/quote")) return jsonResponse(currentQuote);
      if (url.includes("/api/market/instruments")) return jsonResponse({ instruments: [] });
      if (url.includes("/api/trading/positions")) {
        return jsonResponse({
          positions: [],
          local_positions: [],
          broker_positions: [],
          source: "LOCAL",
          broker_available: false,
          broker_ok: false,
          broker_checked_at: null,
          account_id: options.activeAccountId ?? null,
        });
      }
      if (url.includes("/api/trading/account-summary")) {
        return jsonResponse({
          equity: "100",
          available: "100",
          account_id: options.activeAccountId ?? null,
        });
      }
      if (url.includes("/api/trading/trades")) return jsonResponse({ trades: [], total: 0 });
      if (url.includes("/api/protective-orders")) {
        return jsonResponse({ protective_orders: [], total: 0 });
      }
      if (url.includes("/api/market/intervals")) {
        return jsonResponse({
          intervals: options.intervals ?? [
            { key: "1m", minutes: 1 },
            { key: "30m", minutes: 30 },
            { key: "day", minutes: 1440 },
          ],
        });
      }
      if (url.includes("/api/market/bars")) {
        return jsonResponse({ symbol: "rb", interval: "day", bars: currentBars, source: "tq" });
      }
      if (url.includes("/api/market/roll-events")) {
        return jsonResponse({
          symbol: "rb",
          source: "roll_events_validated.json",
          available: currentRollAvailable ?? true,
          status: currentRollStatus ?? (currentRollEvents.length > 0 ? "OK" : "NO_EVENT_DATA"),
          events: currentRollEvents,
        });
      }
      return jsonResponse({});
    }),
  );

  const wrapper = mountWithProviders(SymbolView, {
    pinia,
    global: {
      mocks: { $router: { push: vi.fn() } },
      stubs: {
        KLineChart: KLineChartStub,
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
  return wrapper;
}

const HEADER_FIELDS = ["quote-price", "quote-change-pct", "quote-open", "quote-high", "quote-low", "quote-base", "quote-volume", "quote-open-interest"];

beforeEach(() => {
  currentQuote = quote();
  currentBars = [];
  currentRollEvents = [];
  currentRollStatus = null;
  currentRollAvailable = null;
  requests = [];
  // 共享周期/可用集合是模块单例：每个用例先复位为默认，再清空存储模拟首次访问。
  useKlineInterval().setInterval("day");
  useKlineInterval().setAvailableIntervals([...DEFAULT_INTERVALS]);
  localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("SymbolView 头部行情门禁", () => {
  it("LIVE 行情不可用：价格/涨跌/今开/高低/昨结算/量/持仓全部 --", async () => {
    currentQuote = quote({
      quality: "unavailable",
      quote_unavailable_reason: "CTP_NO_TICK",
    });
    const wrapper = await mountSymbolView();

    for (const testId of HEADER_FIELDS) {
      expect(wrapper.get(`[data-testid="${testId}"]`).text()).toContain("--");
    }
    // 不得混排旧/残留字段
    expect(wrapper.get('[data-testid="quote-open"]').text()).not.toContain("3,025");
    expect(wrapper.get('[data-testid="quote-volume"]').text()).not.toContain("123,456");
    expect(wrapper.get('[data-testid="quote-base"]').text()).not.toContain("3,031");
  });

  it("可执行快照：头部字段正常展示（门禁不误伤）", async () => {
    const wrapper = await mountSymbolView();

    expect(wrapper.get('[data-testid="quote-price"]').text()).toContain("3,032.00");
    expect(wrapper.get('[data-testid="quote-change-pct"]').text()).toBe("+0.03%");
    expect(wrapper.get('[data-testid="quote-open"]').text()).toBe("今开 3,025.00");
    expect(wrapper.get('[data-testid="quote-high"]').text()).toBe("最高 3,039.00");
    expect(wrapper.get('[data-testid="quote-low"]').text()).toBe("最低 3,028.00");
    expect(wrapper.get('[data-testid="quote-base"]').text()).toBe("昨结算 3,031.00");
    expect(wrapper.get('[data-testid="quote-volume"]').text()).toBe("成交量 123,456");
    expect(wrapper.get('[data-testid="quote-open-interest"]').text()).toBe("持仓 789,012");
  });

  it("K 线周期按钮来自后端 /intervals，且包含 30m", async () => {
    const wrapper = await mountSymbolView();

    const labels = wrapper.findAll(".period-chips button").map((button) => button.text());
    expect(labels).toEqual(["1分", "30分", "日线"]);
  });

  it("共享周期默认 day；点周期按钮写入 localStorage 并切换 active", async () => {
    const wrapper = await mountSymbolView({
      intervals: [
        { key: "1m", minutes: 1 },
        { key: "30m", minutes: 30 },
        { key: "4h", minutes: 240 },
        { key: "day", minutes: 1440 },
      ],
    });

    expect(wrapper.get(".period-chips button.active").text()).toBe("日线");
    await wrapper.get('[data-testid="symbol-interval-4h"]').trigger("click");
    await flushPromises();

    expect(wrapper.get(".period-chips button.active").text()).toBe("4时");
    expect(localStorage.getItem(KLINE_INTERVAL_STORAGE_KEY)).toBe("4h");
    wrapper.unmount();
  });

  it("共享周期不在后端列表且列表含 day 时显式回退 day", async () => {
    // 模拟抽屉/上次会话留下的 4h，但后端本次返回 1m/30m/day。
    useKlineInterval().setInterval("4h");
    localStorage.clear();

    const wrapper = await mountSymbolView({
      intervals: [
        { key: "1m", minutes: 1 },
        { key: "30m", minutes: 30 },
        { key: "day", minutes: 1440 },
      ],
    });
    await flushPromises();

    expect(wrapper.get('[data-testid="symbol-interval-day"]').classes()).toContain("active");
    expect(localStorage.getItem(KLINE_INTERVAL_STORAGE_KEY)).toBe("day");
    wrapper.unmount();
  });

  it("后端列表没有 day 时回退首个可用周期，而不是末项", async () => {
    useKlineInterval().setInterval("4h");
    localStorage.clear();

    const wrapper = await mountSymbolView({
      intervals: [
        { key: "1m", minutes: 1 },
        { key: "30m", minutes: 30 },
      ],
    });
    await flushPromises();

    expect(wrapper.get('[data-testid="symbol-interval-1m"]').classes()).toContain("active");
    expect(wrapper.get('[data-testid="symbol-interval-30m"]').classes()).not.toContain("active");
    expect(localStorage.getItem(KLINE_INTERVAL_STORAGE_KEY)).toBe("1m");
    wrapper.unmount();
  });

  it("详情页周期按钮使用后端成功列表（子集），不再固定 DEFAULT", async () => {
    const wrapper = await mountSymbolView({
      intervals: [
        { key: "1m", minutes: 1 },
        { key: "30m", minutes: 30 },
      ],
    });
    await flushPromises();

    const labels = wrapper.findAll(".period-chips button").map((button) => button.text());
    expect(labels).toEqual(["1分", "30分"]);
    expect(wrapper.find('[data-testid="symbol-interval-4h"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="symbol-interval-day"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("保护单列表显式 status=ARMED 与 limit=500，避免历史单挤出保护中单", async () => {
    const wrapper = await mountSymbolView({ activeAccountId: 11 });

    const url = requests.find((item) => item.includes("/api/protective-orders"));
    expect(url).toBeTruthy();
    const params = new URL(url!, "http://localhost").searchParams;
    expect(params.get("account_id")).toBe("11");
    expect(params.get("status")).toBe("ARMED");
    expect(params.get("limit")).toBe("500");
    wrapper.unmount();
  });
});

describe("日线 partial 提示", () => {
  const dayBar = (overrides: Record<string, unknown> = {}) => ({
    ts: "2026-11-16T00:00:00",
    open: 3500,
    high: 3518,
    low: 3490,
    close: 3510,
    volume: 40,
    open_interest: 1000,
    final: false,
    ...overrides,
  });

  it("day forming 缺首根（partial）时在来源徽标 note 内提示，不再出现第二个 partial tag", async () => {
    currentBars = [dayBar({ partial: true })];
    const wrapper = await mountSymbolView();

    const note = wrapper.get('[data-testid="bar-source-note"]');
    expect(note.text()).toContain("日线数据不完整");
    expect(wrapper.find('[data-testid="bar-partial-hint"]').exists()).toBe(false);
    expect(wrapper.findAll('[data-testid="bar-source-tag"]')).toHaveLength(1);
  });

  it("完整 day forming / final 不显示 partial 提示", async () => {
    currentBars = [dayBar()];
    const wrapper = await mountSymbolView();
    expect(wrapper.get('[data-testid="bar-source-note"]').text()).not.toContain("不完整");

    currentBars = [dayBar({ final: true })];
    const wrapperFinal = await mountSymbolView();
    expect(wrapperFinal.get('[data-testid="bar-source-note"]').text()).not.toContain("不完整");
  });
});

describe("K 线 bar 来源/完整性徽标（CTP-E）", () => {
  const klineBar = (overrides: Record<string, unknown> = {}) => ({
    ts: "2026-11-21T00:00:00",
    open: 3500,
    high: 3518,
    low: 3490,
    close: 3510,
    volume: 40,
    open_interest: 1000,
    final: true,
    ...overrides,
  });

  it("LIVE canonical 为 TQ 时显示「TQ 回退」，不得显示 CTP", async () => {
    currentBars = [klineBar({ source: "tq" })];
    const wrapper = await mountSymbolView();

    const badge = wrapper.get('[data-testid="bar-source-badge"]');
    const tag = badge.get('[data-testid="bar-source-tag"]');
    expect(tag.text()).toBe("TQ 回退");
    expect(tag.text()).not.toContain("CTP");
  });

  it("CTP canonical 显示 CTP；REST 历史无 source 显示历史 K 线", async () => {
    currentBars = [klineBar({ source: "ctp" })];
    const ctp = await mountSymbolView();
    expect(ctp.get('[data-testid="bar-source-tag"]').text()).toBe("CTP");

    currentBars = [klineBar()];
    const history = await mountSymbolView();
    expect(history.get('[data-testid="bar-source-tag"]').text()).toBe("历史 K 线");
  });

  it("partial 提示按周期扩展（30m 不再固定写「日线」）", async () => {
    currentBars = [klineBar({ partial: true })];
    const wrapper = await mountSymbolView();
    await wrapper
      .findAll(".period-chips button")
      .find((b) => b.text() === "30分")!
      .trigger("click");
    await flushPromises();

    const note = wrapper.get('[data-testid="bar-source-note"]');
    expect(note.text()).toContain("30 分钟数据不完整");
    expect(wrapper.findAll('[data-testid="bar-source-tag"]')).toHaveLength(1);
  });
});

describe("K 线 canonical 事件提示", () => {
  it("提示内事件时间统一 YYYY-MM-DD HH:mm:ss", async () => {
    const wrapper = await mountSymbolView();
    const market = useMarketStore();
    market.barEvents.rb = {
      kind: "conflict",
      symbol: "rb",
      ts: "2026-11-13T09:31:00",
      interval: "1m",
      source: "tq",
      text: "K 线冲突：保留 CTP",
    };
    await flushPromises();

    const hint = wrapper.get('[data-testid="bar-event-hint"]');
    expect(hint.text()).toContain("K 线冲突：保留 CTP");
    expect(hint.text()).toContain("2026-11-13 09:31:00");
  });
});

describe("B-5 换月标记", () => {
  it("按当前品种拉取换月事件；对齐到当前周期 bar 并合并进 K 线 markers（不可点击）", async () => {
    currentBars = [
      {
        ts: "2026-11-13T09:00:00",
        open: 3000,
        high: 3010,
        low: 2990,
        close: 3005,
        volume: 10,
        open_interest: 1000,
        final: true,
      },
      {
        ts: "2026-11-13T10:00:00",
        open: 3005,
        high: 3030,
        low: 3000,
        close: 3025,
        volume: 12,
        open_interest: 1000,
        final: true,
      },
    ];
    currentRollEvents = [
      {
        ts: "2026-11-13T09:30:00",
        old_contract: "rb2701",
        new_contract: "rb2705",
        old_price: 3008,
        new_price: 3020,
        source: "test",
        verified: true,
      },
    ];
    const wrapper = await mountSymbolView();

    expect(requests.some((url) => url.includes("/api/market/roll-events?symbol=rb"))).toBe(true);
    const chart = wrapper.findComponent({ name: "KLineChartStub" });
    const markers = chart.props("markers") as ChartMarker[];
    const roll = markers.find((marker) => marker.offset === "ROLL");
    expect(roll).toMatchObject({
      ts: "2026-11-13T09:00:00",
      price: 3020,
      label: "换月 rb2701→rb2705",
      side: "ROLL",
    });
    // 换月标记不带 trade_pk，KLineChart 不会生成点击热区。
    expect(roll?.trade_pk).toBeUndefined();
  });

  it("切周期只重算 markers，不重复请求换月事件", async () => {
    currentBars = [
      {
        ts: "2026-11-13T09:00:00",
        open: 3000,
        high: 3010,
        low: 2990,
        close: 3005,
        volume: 10,
        final: true,
      },
      {
        ts: "2026-11-13T10:00:00",
        open: 3005,
        high: 3030,
        low: 3000,
        close: 3025,
        volume: 12,
        final: true,
      },
    ];
    currentRollEvents = [
      {
        ts: "2026-11-13T09:30:00",
        old_contract: "rb2701",
        new_contract: "rb2705",
        old_price: 3008,
        new_price: 3020,
      },
    ];
    const rollRequestCount = () => requests.filter((url) => url.includes("/api/market/roll-events")).length;

    const wrapper = await mountSymbolView();
    expect(rollRequestCount()).toBe(1);

    await wrapper.get('[data-testid="symbol-interval-30m"]').trigger("click");
    await flushPromises();

    // 周期切换只重新加载 bars；换月事件与周期无关，markers computed 自动重对齐。
    expect(rollRequestCount()).toBe(1);
    const markers = wrapper.findComponent({ name: "KLineChartStub" }).props("markers") as ChartMarker[];
    expect(markers.some((marker) => marker.offset === "ROLL")).toBe(true);
  });

  it("ROLL_DATA_INVALID：轻量说明文件损坏，不阻断 K 线", async () => {
    currentBars = [
      {
        ts: "2026-11-13T09:00:00",
        open: 3000,
        high: 3010,
        low: 2990,
        close: 3005,
        volume: 10,
        final: true,
      },
    ];
    currentRollStatus = "ROLL_DATA_INVALID";
    currentRollAvailable = false;
    const wrapper = await mountSymbolView();

    expect(wrapper.get('[data-testid="roll-events-note"]').text()).toContain("换月事件文件损坏");
    expect(wrapper.findComponent({ name: "KLineChartStub" }).exists()).toBe(true);
  });

  it("NO_ROLL_DATA 与 NO_EVENT_DATA 区分：前者提示缺失，后者提示暂无事件", async () => {
    currentBars = [
      {
        ts: "2026-11-13T09:00:00",
        open: 3000,
        high: 3010,
        low: 2990,
        close: 3005,
        volume: 10,
        final: true,
      },
    ];
    currentRollStatus = "NO_ROLL_DATA";
    currentRollAvailable = false;
    const missing = await mountSymbolView();
    expect(missing.get('[data-testid="roll-events-note"]').text()).toContain("未找到换月事件数据");

    currentRollStatus = "NO_EVENT_DATA";
    currentRollAvailable = true;
    const empty = await mountSymbolView();
    expect(empty.get('[data-testid="roll-events-note"]').text()).toBe("该品种暂无换月事件");
  });
});
