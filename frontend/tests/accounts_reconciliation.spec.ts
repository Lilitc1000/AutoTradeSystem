/** 账号页对账卡集成：admin 按 owner 作用域请求、普通用户不请求不渲染、
 *  owner 切换后重新拉取且只读展示。后端当前仅管理员可读对账状态。 */

import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { NMessageProvider, NSelect } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TradeAccountView } from "../src/api/accounts";
import { useAuthStore } from "../src/stores/auth";
import AccountsView from "../src/views/AccountsView.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function account(overrides: Partial<TradeAccountView>): TradeAccountView {
  return {
    id: 1,
    owner_id: 1,
    name: "我的账号",
    broker_id: "9999",
    environment: "SIM",
    effective_environment: "SIM",
    environment_warning: null,
    ctp_session_profile: "STANDARD",
    user_id: "user1",
    app_id: "simnow_client_test",
    md_front: "tcp://md",
    trade_front: "tcp://trade",
    is_active: false,
    runtime_state: "IDLE",
    retained_reasons: [],
    runtime_state_available: true,
    has_auth_code: true,
    last_test_ok: null,
    last_test_at: null,
    last_test_msg: null,
    created_at: "2026-11-14T00:00:00",
    ...overrides,
  };
}

const accounts = [
  account({ id: 1, owner_id: 1, name: "我的账号", is_active: true, runtime_state: "ACTIVE" }),
  account({ id: 11, owner_id: 2, name: "alice 账号", is_active: true, runtime_state: "ACTIVE" }),
];

const users = [
  { id: 1, username: "admin", role: "admin", status: "active" },
  { id: 2, username: "alice", role: "user", status: "active" },
];

function selfReconciliation() {
  return {
    ok: true,
    status: "ready",
    checked_at: "2026-11-14T10:20:30",
    diffs: [],
    error_class: "NONE",
    last_sync_at: "2026-11-14T10:20:30",
    last_success_at: "2026-11-14T10:20:30",
    retry_count: 0,
    next_retry_at: null,
    external_orders: 0,
    external_trades: 0,
    backfill_stats: null,
    account_id: null,
    owner_id: 1,
    scope: "self",
    aggregate: false,
    source: "account",
    accounts: {
      "1": {
        ok: true,
        status: "ready",
        error_class: "NONE",
        last_success_at: "2026-11-14T10:20:30",
        account_id: 1,
      },
    },
  };
}

function ownerReconciliation() {
  return {
    ok: false,
    status: "error",
    checked_at: "2026-11-14T10:21:00",
    diffs: ["账号 11: 持仓不一致"],
    error_class: "QUERY_UNAVAILABLE",
    last_sync_at: "2026-11-14T10:21:00",
    last_success_at: "2026-11-14T10:20:00",
    retry_count: 2,
    next_retry_at: "2026-11-14T10:21:08",
    external_orders: null,
    external_trades: null,
    backfill_stats: null,
    account_id: null,
    owner_id: 2,
    scope: "owner",
    aggregate: false,
    source: "account",
    accounts: {
      "11": {
        ok: false,
        status: "error",
        error_class: "QUERY_UNAVAILABLE",
        retry_count: 2,
        last_success_at: "2026-11-14T10:20:00",
        account_id: 11,
      },
    },
  };
}

let requests: string[] = [];
let reconciliationStatus = 200;
/** 当前会话自有账号的 owner id：普通用户用例改成 2。 */
let selfOwnerId = 1;
let wrapper: VueWrapper | null = null;

function ownerSelect(view: VueWrapper) {
  return view
    .findAllComponents(NSelect)
    .find((item) => item.attributes("data-testid") === "account-owner-filter");
}

function mountView(pinia: ReturnType<typeof createPinia>) {
  return mount(
    {
      components: { AccountsView, NMessageProvider },
      template: `<n-message-provider><AccountsView /></n-message-provider>`,
    },
    { global: { plugins: [pinia] } },
  );
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  requests = [];
  reconciliationStatus = 200;
  selfOwnerId = 1;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = String(url);
      requests.push(path);
      if (path === "/api/users") return jsonResponse({ users });
      if (path === "/api/accounts?owner_id=2") {
        return jsonResponse({
          accounts: accounts.filter((row) => row.owner_id === 2),
          owner_id: 2,
          owner_name: "alice",
          scope: "owner",
        });
      }
      if (path === "/api/accounts") {
        return jsonResponse({
          accounts: accounts.filter((row) => row.owner_id === selfOwnerId),
          owner_id: selfOwnerId,
          owner_name: selfOwnerId === 1 ? "admin" : "alice",
          scope: "self",
        });
      }
      if (path.startsWith("/api/trading/reconciliation")) {
        if (reconciliationStatus !== 200) {
          return jsonResponse({ detail: "对账状态暂不可用" }, reconciliationStatus);
        }
        if (path.includes("owner_id=2")) return jsonResponse(ownerReconciliation());
        return jsonResponse(selfReconciliation());
      }
      return jsonResponse({});
    }),
  );
});

afterEach(() => {
  wrapper?.unmount();
  wrapper = null;
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

describe("账号页对账卡：admin", () => {
  it("默认只看自己的账号：对账请求不带 owner_id，展示聚合与明细", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    useAuthStore().user = { id: 1, username: "admin", role: "admin" };
    wrapper = mountView(pinia);
    await flushPromises();
    await flushPromises();

    expect(requests).toContain("/api/trading/reconciliation");
    expect(requests.some((url) => url.startsWith("/api/trading/reconciliation?owner_id"))).toBe(
      false,
    );
    expect(wrapper.find('[data-testid="reconciliation-card"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="reconciliation-state"]').text()).toBe("对账正常");
    expect(wrapper.get('[data-testid="reconciliation-scope"]').text()).toBe("本人账号");
  });

  it("筛选他人 owner：带 owner_id 请求，只读展示该 owner 的对账状态", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    useAuthStore().user = { id: 1, username: "admin", role: "admin" };
    wrapper = mountView(pinia);
    await flushPromises();
    await flushPromises();

    const select = ownerSelect(wrapper);
    select!.vm.$emit("update:value", 2);
    await flushPromises();
    await flushPromises();

    expect(requests).toContain("/api/trading/reconciliation?owner_id=2");
    expect(wrapper.get('[data-testid="reconciliation-state"]').text()).toBe("对账异常");
    expect(wrapper.get('[data-testid="reconciliation-failure"]').text()).toContain(
      "柜台查询不可用",
    );
    expect(wrapper.get('[data-testid="reconciliation-scope"]').text()).toBe(
      "只读查看 alice 的账号",
    );
    // 卡片只有刷新/重试，不提供放行/忽略差异入口。
    const buttonTexts = wrapper.findAll("button").map((item) => item.text());
    expect(buttonTexts.some((text) => /放行|忽略|强制|跳过/.test(text))).toBe(false);
  });

  it("对账接口失败：卡片显示错误并可重试", async () => {
    reconciliationStatus = 500;
    const pinia = createPinia();
    setActivePinia(pinia);
    useAuthStore().user = { id: 1, username: "admin", role: "admin" };
    wrapper = mountView(pinia);
    await flushPromises();
    await flushPromises();

    expect(wrapper.get('[data-testid="reconciliation-error"]').text()).toContain(
      "对账状态加载失败",
    );
    expect(wrapper.find('[data-testid="reconciliation-retry"]').exists()).toBe(true);
  });
});

describe("账号页对账卡：普通用户", () => {
  it("不请求对账接口，也不渲染对账卡（后端仅管理员可读）", async () => {
    selfOwnerId = 2;
    const pinia = createPinia();
    setActivePinia(pinia);
    useAuthStore().user = { id: 2, username: "alice", role: "user" };
    wrapper = mountView(pinia);
    await flushPromises();
    await flushPromises();

    expect(requests.some((url) => url.includes("/api/trading/reconciliation"))).toBe(false);
    expect(wrapper.find('[data-testid="reconciliation-card"]').exists()).toBe(false);
    // 普通用户只看到自己的账号（owner 2），看不到 admin 的账号。
    expect(wrapper.find('[data-account-id="11"]').exists()).toBe(true);
    expect(wrapper.find('[data-account-id="1"]').exists()).toBe(false);
  });
});
