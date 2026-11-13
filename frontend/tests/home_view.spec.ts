/** F-97 总览资金来源标识：总权益/浮动盈亏/保证金 + 逐持仓浮盈按后端来源显示
 *  「柜台/估算/未知」，前端不自行计算、不把 0 当未知。
 *
 *  只覆盖渲染层数据衔接；轮询/SSE 行为由 store 单测覆盖。Naive UI 依赖
 *  ResizeObserver/EventSource，jsdom 需补桩。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AccountSummary, Position } from "../src/api/types";
import { useAuthStore } from "../src/stores/auth";
import HomeView from "../src/views/HomeView.vue";

vi.mock("vue-router", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  readyState = FakeEventSource.CONNECTING;
  closed = false;
  constructor(public url = "") {}
  close(): void {
    this.closed = true;
  }
}

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

const ACTIVE_ACCOUNT = {
  id: 1,
  owner_id: 1,
  name: "测试账号",
  broker_id: "9999",
  user_id: "e2e",
  app_id: "simnow_client_test",
  md_front: "tcp://127.0.0.1:1",
  trade_front: "tcp://127.0.0.1:1",
  is_active: true,
  has_auth_code: true,
  last_test_ok: null,
  last_test_at: null,
  last_test_msg: null,
  created_at: "2026-01-01T00:00:00",
};

function summary(overrides: Partial<AccountSummary> = {}): AccountSummary {
  return {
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
    ...overrides,
  };
}

function position(overrides: Partial<Position> = {}): Position {
  return {
    id: 1,
    instance_id: "broker",
    contract: "rb2701",
    symbol: "rb",
    direction: "LONG",
    quantity: "3",
    today_quantity: "3",
    yesterday_quantity: "0",
    avg_price: "3050",
    updated_at: "2026-11-13T02:00:00",
    source: "BROKER",
    float_pnl: "120",
    float_pnl_source: "BROKER",
    ...overrides,
  };
}

let summaryPayload: AccountSummary;
let positionsPayload: Position[];

async function mountView() {
  const pinia = createPinia();
  setActivePinia(pinia);
  const auth = useAuthStore();
  auth.user = { id: 1, username: "e2e", role: "user" };

  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/accounts")) return jsonResponse({ accounts: [ACTIVE_ACCOUNT] });
      if (url.includes("/api/trading/positions")) {
        return jsonResponse({
          positions: positionsPayload,
          local_positions: [],
          broker_positions: positionsPayload,
          source: "BROKER",
          broker_available: true,
          broker_ok: true,
          broker_checked_at: "2026-11-13T02:00:00",
          account_id: 1,
        });
      }
      if (url.includes("/api/trading/account-summary")) return jsonResponse(summaryPayload);
      if (url.includes("/api/trading/orders")) return jsonResponse({ orders: [] });
      if (url.includes("/api/trading/trades")) return jsonResponse({ trades: [] });
      return jsonResponse({});
    }),
  );

  const wrapper = mount(
    {
      components: { HomeView, NMessageProvider },
      template: `<n-message-provider><HomeView /></n-message-provider>`,
    },
    { global: { plugins: [pinia] } },
  );
  await flushPromises();
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  summaryPayload = summary();
  positionsPayload = [];
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("HomeView 资金来源标识（F-97）", () => {
  it("柜台来源：三项指标与持仓浮盈标「柜台」，0 值照常显示而不是未知", async () => {
    summaryPayload = summary({
      equity: "100000",
      unrealized: "0",
      margin_used: "0",
      field_sources: { equity: "BROKER", unrealized: "BROKER", margin_used: "BROKER" },
      estimated_fields: [],
    });
    positionsPayload = [position({ float_pnl: "0", float_pnl_source: "BROKER" })];
    const wrapper = await mountView();

    expect(wrapper.get('[data-testid="summary-equity-source"]').text()).toBe("（柜台）");
    expect(wrapper.get('[data-testid="summary-unrealized-source"]').text()).toBe("（柜台）");
    expect(wrapper.get('[data-testid="summary-margin-source"]').text()).toBe("（柜台）");
    expect(wrapper.get('[data-testid="position-pnl-source"]').text()).toBe("（柜台）");
    expect(wrapper.get('[data-testid="position-pnl"]').text()).toContain("0.00");
  });

  it("估算/未知混合：总权益估算、保证金来源缺失未知、持仓浮盈推导按估算", async () => {
    summaryPayload = summary({
      equity: "98000",
      unrealized: "300",
      margin_used: "12000",
      field_sources: { equity: "ESTIMATE", unrealized: "DAILY_PNL" },
      estimated_fields: ["equity"],
      estimated: true,
    });
    positionsPayload = [position({ float_pnl: "88", float_pnl_source: "DERIVED" })];
    const wrapper = await mountView();

    expect(wrapper.get('[data-testid="summary-equity-source"]').text()).toBe("（估算）");
    expect(wrapper.get('[data-testid="summary-unrealized-source"]').text()).toBe("（日切）");
    expect(wrapper.get('[data-testid="summary-margin-source"]').text()).toBe("（未知）");
    expect(wrapper.get('[data-testid="position-pnl-source"]').text()).toBe("（估算）");
  });

  it("持仓浮盈缺失：显示 -- 且标「未知」，不用行情/0 冒充", async () => {
    positionsPayload = [position({ float_pnl: null, float_pnl_source: null, source: "LOCAL" })];
    const wrapper = await mountView();

    const pnl = wrapper.get('[data-testid="position-pnl"]');
    expect(pnl.text()).toContain("--");
    expect(pnl.get('[data-testid="position-pnl-source"]').text()).toBe("（未知）");
  });

  it("旧响应无 field_sources：不猜柜台，三项均标「未知」", async () => {
    summaryPayload = summary({ equity: "100000", unrealized: "0", margin_used: "0" });
    const wrapper = await mountView();

    expect(wrapper.get('[data-testid="summary-equity-source"]').text()).toBe("（未知）");
    expect(wrapper.get('[data-testid="summary-unrealized-source"]').text()).toBe("（未知）");
    expect(wrapper.get('[data-testid="summary-margin-source"]').text()).toBe("（未知）");
  });
});

describe("HomeView 静默更新新鲜度（U-01）", () => {
  it("刷新成功后显示本地「更新于 HH:mm:ss」，不依赖刷新动画表达新鲜度", async () => {
    const wrapper = await mountView();

    const updated = wrapper.get('[data-testid="summary-updated-at"]');
    expect(updated.text()).toMatch(/更新于 \d{2}:\d{2}:\d{2}/);
  });
});
