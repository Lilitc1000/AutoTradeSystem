/** P2-01 页面级只读作用域：
 *  - Home 跟随 owner scope：请求 owner_id、显示“只读”提示、不渲染撤单/改单入口；
 *  - OpenOrdersCard 只读模式隐藏操作列（页面级写操作禁用的一部分）。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import OpenOrdersCard from "../src/components/OpenOrdersCard.vue";
import type { Order } from "../src/api/types";
import { useAuthStore } from "../src/stores/auth";
import { useOwnerScopeStore } from "../src/stores/ownerScope";
import HomeView from "../src/views/HomeView.vue";
import ProtectiveOrdersView from "../src/views/ProtectiveOrdersView.vue";
import SettlementsView from "../src/views/SettlementsView.vue";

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

const OWN_ACCOUNT = {
  id: 1,
  owner_id: 1,
  name: "我的账号",
  broker_id: "9999",
  user_id: "admin",
  app_id: "app",
  md_front: "tcp://md",
  trade_front: "tcp://trade",
  is_active: true,
  has_auth_code: true,
  last_test_ok: null,
  last_test_at: null,
  last_test_msg: null,
  created_at: "2026-01-01T00:00:00",
};

const OPEN_ORDER: Order = {
  id: 1,
  order_id: "o-1",
  instance_id: "manual",
  signal_id: null,
  contract: "rb2701",
  symbol: "rb",
  direction: "LONG",
  offset: "OPEN",
  quantity: "1",
  price_type: "LIMIT",
  limit_price: "3000",
  status: "SUBMITTED",
  filled_quantity: "0",
  avg_fill_price: null,
  reject_reason: null,
  created_at: "2026-11-14T01:00:00",
  updated_at: "2026-11-14T01:00:00",
};

let requests: string[] = [];

beforeEach(() => {
  requests = [];
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requests.push(url);
      if (url.includes("/api/users")) {
        return jsonResponse({
          users: [
            { id: 1, username: "admin", role: "admin", status: "active" },
            { id: 2, username: "alice", role: "user", status: "active" },
          ],
        });
      }
      if (url.includes("/api/accounts?owner_id=2")) {
        return jsonResponse({
          accounts: [{ ...OWN_ACCOUNT, id: 11, owner_id: 2, name: "alice 账号" }],
          owner_id: 2,
          owner_name: "alice",
          scope: "owner",
        });
      }
      if (url.includes("/api/accounts")) return jsonResponse({ accounts: [OWN_ACCOUNT] });
      if (url.includes("/api/trading/positions")) {
        return jsonResponse({
          positions: [],
          local_positions: [],
          broker_positions: [],
          source: "LOCAL",
          broker_available: false,
          broker_ok: false,
          broker_checked_at: null,
          account_id: null,
        });
      }
      if (url.includes("/api/trading/account-summary")) {
        return jsonResponse({ equity: "100", available: "100", account_id: null });
      }
      if (url.includes("/api/trading/orders")) return jsonResponse({ orders: [OPEN_ORDER] });
      if (url.includes("/api/trading/trades")) return jsonResponse({ trades: [] });
      if (url.includes("/api/trading/settlements/equity-curve")) {
        return jsonResponse({
          account_id: 11,
          range: { start: null, end: null },
          points: [],
          metrics: {},
          missing: { days_without_equity: 0, insufficient_points: true },
          metrics_source: "settlement",
        });
      }
      if (url.includes("/api/market/instruments")) return jsonResponse({ instruments: [] });
      if (url.includes("/api/protective-orders")) {
        return jsonResponse({ protective_orders: [], owner_id: 2, scope: "owner" });
      }
      if (url.includes("/api/trading/settlements")) {
        return jsonResponse({
          settlements: [],
          account_id: null,
          owner_id: 2,
          scope: "owner",
          aggregate: false,
        });
      }
      return jsonResponse({});
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("HomeView 只读 owner 作用域", () => {
  it("按 owner_id 请求数据、显示只读提示、隐藏撤单/改单入口", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    useAuthStore().user = { id: 1, username: "admin", role: "admin" };
    const scope = useOwnerScopeStore();
    await scope.loadUsers();
    await scope.select(2);

    const wrapper = mount(
      {
        components: { HomeView, NMessageProvider },
        template: `<n-message-provider><HomeView /></n-message-provider>`,
      },
      { global: { plugins: [pinia] } },
    );
    await flushPromises();
    await flushPromises();

    expect(wrapper.get('[data-testid="owner-readonly-banner"]').text()).toContain("只读");
    expect(wrapper.get('[data-testid="owner-readonly-banner"]').text()).toContain("alice");

    const trading = requests.filter((url) => url.startsWith("/api/trading/"));
    expect(trading.some((url) => url.includes("owner_id=2"))).toBe(true);
    expect(trading.some((url) => url.includes("account_id="))).toBe(false);

    // 有挂单，但只读视图不渲染撤单/改单按钮。
    expect(wrapper.find('[data-testid="open-orders-card"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid^="order-cancel-"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid^="order-amend-"]').exists()).toBe(false);
    wrapper.unmount();
  });
});

describe("SettlementsView 只读 owner 作用域", () => {
  it("按 owner_id 查询结算记录、显示只读提示并禁用导入", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    useAuthStore().user = { id: 1, username: "admin", role: "admin" };
    const scope = useOwnerScopeStore();
    await scope.loadUsers();
    await scope.select(2);

    const wrapper = mount(
      {
        components: { SettlementsView, NMessageProvider },
        template: `<n-message-provider><SettlementsView /></n-message-provider>`,
      },
      { global: { plugins: [pinia] } },
    );
    await flushPromises();
    await flushPromises();

    expect(wrapper.get('[data-testid="settlements-owner-readonly"]').text()).toContain("只读");
    expect(requests.some((url) => url.includes("/api/trading/settlements?owner_id=2"))).toBe(
      true,
    );
    expect(wrapper.get('[data-testid="settlements-import"]').attributes("disabled")).toBeDefined();
    wrapper.unmount();
  });
});

describe("ProtectiveOrdersView 只读 owner 作用域", () => {
  it("按 owner_id 查询保护单、显示只读提示并禁用新建", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    useAuthStore().user = { id: 1, username: "admin", role: "admin" };
    const scope = useOwnerScopeStore();
    await scope.loadUsers();
    await scope.select(2);

    const wrapper = mount(
      {
        components: { ProtectiveOrdersView, NMessageProvider },
        template: `<n-message-provider><ProtectiveOrdersView /></n-message-provider>`,
      },
      { global: { plugins: [pinia] } },
    );
    await flushPromises();
    await flushPromises();

    expect(wrapper.get('[data-testid="protective-owner-readonly"]').text()).toContain("只读");
    expect(requests.some((url) => url.includes("/api/protective-orders?owner_id=2"))).toBe(true);
    expect(wrapper.get('[data-testid="protective-create"]').attributes("disabled")).toBeDefined();
    wrapper.unmount();
  });
});

describe("OpenOrdersCard 只读模式", () => {
  it("readOnly 时隐藏操作列", () => {
    const wrapper = mount(OpenOrdersCard, {
      props: {
        orders: [OPEN_ORDER],
        noAccount: false,
        error: null,
        cancellingId: null,
        loading: false,
        readOnly: true,
      },
    });
    expect(wrapper.find('[data-testid="order-cancel-o-1"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="order-amend-o-1"]').exists()).toBe(false);
    wrapper.unmount();
  });
});
