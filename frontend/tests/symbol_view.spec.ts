/** SymbolView 头部行情：LIVE 不可用时所有字段统一 `--`，不得部分残留混排（F80-C2）。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { NMessageProvider } from "naive-ui";
import SymbolView from "../src/views/SymbolView.vue";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import type { QuoteSnapshot } from "../src/api/market";

vi.mock("vue-router", () => ({
  useRoute: () => ({ params: { symbol: "rb" } }),
}));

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

function jsonResponse(data: unknown): Response {
  return { ok: true, json: async () => data } as Response;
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

async function mountView() {
  const pinia = createPinia();
  setActivePinia(pinia);
  const tradeAccounts = useTradeAccountsStore();
  tradeAccounts.accounts = [];
  tradeAccounts.loaded = true;
  tradeAccounts.error = null;

  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/accounts")) return jsonResponse({ accounts: [] });
      if (url.includes("/api/market/quote")) return jsonResponse(currentQuote);
      if (url.includes("/api/market/instruments")) return jsonResponse({ instruments: [] });
      if (url.includes("/api/market/intervals")) {
        return jsonResponse({
          intervals: [
            { key: "1m", minutes: 1 },
            { key: "30m", minutes: 30 },
            { key: "day", minutes: 1440 },
          ],
        });
      }
      if (url.includes("/api/market/bars")) {
        return jsonResponse({ symbol: "rb", interval: "day", bars: currentBars, source: "tq" });
      }
      return jsonResponse({});
    }),
  );

  const wrapper = mount(
    {
      components: { SymbolView, NMessageProvider },
      template: `<n-message-provider><SymbolView /></n-message-provider>`,
    },
    {
      global: {
        plugins: [pinia],
        mocks: { $router: { push: vi.fn() } },
        stubs: {
          KLineChart: true,
          TimeShareChart: true,
          OrderBook: true,
          OrderPanel: true,
          TradeDetailModal: true,
          ProtectiveOrderModal: true,
          OrderConfirmModal: true,
        },
      },
    },
  );
  await flushPromises();
  return wrapper;
}

const HEADER_FIELDS = [
  "quote-price",
  "quote-change-pct",
  "quote-open",
  "quote-high",
  "quote-low",
  "quote-base",
  "quote-volume",
  "quote-open-interest",
];

beforeEach(() => {
  currentQuote = quote();
  currentBars = [];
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
    const wrapper = await mountView();

    for (const testId of HEADER_FIELDS) {
      expect(wrapper.get(`[data-testid="${testId}"]`).text()).toContain("--");
    }
    // 不得混排旧/残留字段
    expect(wrapper.get('[data-testid="quote-open"]').text()).not.toContain("3,025");
    expect(wrapper.get('[data-testid="quote-volume"]').text()).not.toContain("123,456");
    expect(wrapper.get('[data-testid="quote-base"]').text()).not.toContain("3,031");
  });

  it("可执行快照：头部字段正常展示（门禁不误伤）", async () => {
    const wrapper = await mountView();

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
    const wrapper = await mountView();

    const labels = wrapper.findAll(".period-chips button").map((button) => button.text());
    expect(labels).toEqual(["1分", "30分", "日线"]);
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

  it("day forming 缺首根（partial）时显示数据不完整提示", async () => {
    currentBars = [dayBar({ partial: true })];
    const wrapper = await mountView();

    expect(wrapper.find('[data-testid="bar-partial-hint"]').exists()).toBe(true);
  });

  it("完整 day forming / final 不显示 partial 提示", async () => {
    currentBars = [dayBar()];
    const wrapper = await mountView();
    expect(wrapper.find('[data-testid="bar-partial-hint"]').exists()).toBe(false);

    currentBars = [dayBar({ final: true })];
    const wrapperFinal = await mountView();
    expect(wrapperFinal.find('[data-testid="bar-partial-hint"]').exists()).toBe(false);
  });
});
