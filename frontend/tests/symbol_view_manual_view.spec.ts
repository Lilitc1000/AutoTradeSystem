/** SymbolView × MANUAL_VIEW：打开/切品种注册、30s 续租、卸载/切账号停止、
 *  失败不阻断行情、owner 只读/无 active 账号不注册。
 *
 *  CTP 订阅只是行情增强能力：本组用例同时验证订阅失败不会污染 barsHint/
 *  account.error，也不会让 K 线/报价请求消失。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { NMessageProvider } from "naive-ui";
import { createMemoryHistory, createRouter } from "vue-router";
import SymbolView from "../src/views/SymbolView.vue";
import type { TradeAccountView } from "../src/api/accounts";
import type { QuoteSnapshot } from "../src/api/market";
import { useAuthStore } from "../src/stores/auth";
import { useOwnerScopeStore } from "../src/stores/ownerScope";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";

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
  constructor(public url = "") {}
  close(): void {
    this.readyState = 2;
  }
}

function jsonResponse(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => data,
    text: async () => JSON.stringify(data),
  } as Response;
}

function tradeAccount(id: number, isActive: boolean): TradeAccountView {
  return {
    id,
    owner_id: 1,
    name: `账号${id}`,
    broker_id: "9999",
    environment: "SIM",
    effective_environment: "SIM",
    user_id: `e2e${id}`,
    app_id: "simnow_client_test",
    md_front: "tcp://127.0.0.1:1",
    trade_front: "tcp://127.0.0.1:1",
    is_active: isActive,
    has_auth_code: true,
    last_test_ok: null,
    last_test_at: null,
    last_test_msg: null,
    created_at: "2026-01-01T00:00:00",
  };
}

const QUOTE: QuoteSnapshot = {
  symbol: "rb",
  contract: "rb2701",
  ts: new Date().toISOString(),
  last: "3032",
  pre_settlement: "3031",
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

interface ManualCall {
  account_id: number;
  symbol: string;
}

let accounts: TradeAccountView[];
let manualCalls: ManualCall[];
let manualViewFails: boolean;
let fetchMock: ReturnType<typeof vi.fn>;

function _readBody(options: RequestInit | undefined): Record<string, unknown> {
  if (typeof options?.body !== "string") return {};
  try {
    const parsed: unknown = JSON.parse(options.body);
    return parsed !== null && typeof parsed === "object"
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function manualCallsOf(symbol: string, accountId?: number): ManualCall[] {
  return manualCalls.filter(
    (call) =>
      call.symbol === symbol && (accountId === undefined || call.account_id === accountId),
  );
}

function stubFetch() {
  fetchMock = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const url = String(input);
    if (url.includes("/api/market/ctp/manual-view")) {
      const body = _readBody(options);
      manualCalls.push({
        account_id: Number(body.account_id),
        symbol: String(body.symbol),
      });
      if (manualViewFails) return jsonResponse({ detail: "md session down" }, 500);
      return jsonResponse({ status: "subscribed", contract: `${body.symbol}2701` });
    }
    if (url.includes("/api/accounts")) return jsonResponse({ accounts });
    if (url.includes("/api/market/quote")) return jsonResponse(QUOTE);
    if (url.includes("/api/market/instruments")) return jsonResponse({ instruments: [] });
    if (url.includes("/api/market/intervals")) {
      return jsonResponse({ intervals: [{ key: "1m", minutes: 1 }, { key: "day", minutes: 1440 }] });
    }
    if (url.includes("/api/market/bars")) {
      return jsonResponse({ symbol: "rb", interval: "day", bars: [], source: "tq" });
    }
    if (url.includes("/api/protective-orders")) {
      return jsonResponse({ protective_orders: [] });
    }
    if (url.includes("/api/trades")) return jsonResponse({ trades: [] });
    if (url.includes("/api/orders")) return jsonResponse({ orders: [] });
    if (url.includes("/api/trading/positions")) {
      return jsonResponse({
        positions: [],
        local_positions: [],
        broker_positions: [],
        source: "BROKER",
        broker_available: true,
        broker_ok: true,
        broker_checked_at: null,
        account_id: 1,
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
    // 未显式匹配的辅助接口：给空数组字段兜底，避免 store 把 undefined 写入列表。
    return jsonResponse({
      orders: [],
      trades: [],
      protective_orders: [],
      positions: [],
      local_positions: [],
      broker_positions: [],
    });
  });
  vi.stubGlobal("fetch", fetchMock);
}

// 假路由必须带 name: "symbol"：组件用 `route.name === "symbol"` 判定是否仍在详情
// 路由（KeepAlive 下离开详情 params 为空，见 SymbolView._routeSymbol）。
async function mountSymbol(initial = "rb", setup?: () => void) {
  vi.useFakeTimers();
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
  setup?.();

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/symbol/:symbol", name: "symbol", component: SymbolView },
      { path: "/accounts", component: { template: "<div />" } },
    ],
  });
  await router.push(`/symbol/${initial}`);
  await router.isReady();

  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", FakeEventSource);
  stubFetch();

  const wrapper = mount(
    {
      components: { SymbolView, NMessageProvider },
      template: `<n-message-provider><SymbolView /></n-message-provider>`,
    },
    {
      global: {
        plugins: [pinia, router],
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
  await flushPromises();
  return { wrapper, router };
}

beforeEach(() => {
  accounts = [tradeAccount(1, true)];
  manualCalls = [];
  manualViewFails = false;
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("SymbolView MANUAL_VIEW 生命周期", () => {
  it("打开品种：用 active 账号 + symbol 注册，并显示订阅中（不宣称实时）", async () => {
    const { wrapper } = await mountSymbol();

    expect(manualCalls).toEqual([{ account_id: 1, symbol: "rb" }]);
    const badge = wrapper.get('[data-testid="manual-view-status"]');
    expect(badge.text()).toBe("CTP 行情订阅中");
    expect(badge.text()).not.toContain("实时");

    wrapper.unmount();
  });

  it("停留每 30s 续租；卸载后停止续租", async () => {
    const { wrapper } = await mountSymbol();
    expect(manualCallsOf("rb")).toHaveLength(1);

    await vi.advanceTimersByTimeAsync(30_000);
    await flushPromises();
    expect(manualCallsOf("rb")).toHaveLength(2);

    await vi.advanceTimersByTimeAsync(30_000);
    await flushPromises();
    expect(manualCallsOf("rb")).toHaveLength(3);

    wrapper.unmount();
    await vi.advanceTimersByTimeAsync(90_000);
    await flushPromises();
    expect(manualCallsOf("rb")).toHaveLength(3);
  });

  it("切品种：新品种立即注册，旧品种不再续租", async () => {
    const { wrapper, router } = await mountSymbol("rb");
    const rbBefore = manualCallsOf("rb").length;

    await router.push("/symbol/hc");
    await flushPromises();
    await flushPromises();
    expect(manualCallsOf("hc")).toHaveLength(1);

    await vi.advanceTimersByTimeAsync(60_000);
    await flushPromises();
    expect(manualCallsOf("rb")).toHaveLength(rbBefore);
    expect(manualCallsOf("hc").length).toBeGreaterThanOrEqual(2);

    wrapper.unmount();
  });

  it("切账号：用新 active 账号重新注册，旧账号不再续租", async () => {
    const { wrapper } = await mountSymbol();
    const store = useTradeAccountsStore();
    expect(manualCallsOf("rb", 1)).toHaveLength(1);

    // 模拟顶栏激活账号 2（tradeAccounts.active 只认本人 owner_id）。
    store.accounts = [tradeAccount(1, false), tradeAccount(2, true)];
    await flushPromises();
    expect(store.activeId).toBe(2);
    expect(manualCallsOf("rb", 2)).toHaveLength(1);

    const oldAccountCalls = manualCallsOf("rb", 1).length;
    await vi.advanceTimersByTimeAsync(30_000);
    await flushPromises();
    expect(manualCallsOf("rb", 1)).toHaveLength(oldAccountCalls);
    expect(manualCallsOf("rb", 2).length).toBeGreaterThanOrEqual(2);

    wrapper.unmount();
  });

  it("owner 只读视图不注册 CTP 订阅", async () => {
    const { wrapper } = await mountSymbol("rb", () => {
      useOwnerScopeStore().ownerId = 2;
    });

    expect(manualCalls).toHaveLength(0);
    wrapper.unmount();
  });

  it("无 active 账号不注册 CTP 订阅", async () => {
    accounts = [];
    const { wrapper } = await mountSymbol();

    expect(manualCalls).toHaveLength(0);
    wrapper.unmount();
  });

  it("订阅失败不阻断行情：报价/K 线请求照常，状态只标失败并继续重试", async () => {
    manualViewFails = true;
    const { wrapper } = await mountSymbol();

    expect(wrapper.get('[data-testid="manual-view-status"]').text()).toBe(
      "CTP 行情订阅失败",
    );
    // 订阅失败不得写 account.error，也不得污染 K 线空态文案。
    expect(wrapper.find('[data-testid="account-error"]').exists()).toBe(false);
    expect(wrapper.get(".chart-empty").text()).toBe("暂无数据");

    const urls = fetchMock.mock.calls.map((call) => String(call[0]));
    expect(urls.some((url) => url.includes("/api/market/quote"))).toBe(true);
    expect(urls.some((url) => url.includes("/api/market/bars"))).toBe(true);

    await vi.advanceTimersByTimeAsync(30_000);
    await flushPromises();
    expect(manualCallsOf("rb")).toHaveLength(2);

    wrapper.unmount();
  });
});
