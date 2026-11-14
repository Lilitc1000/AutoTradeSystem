/** P2-01 owner 作用域：
 *  - admin 默认只看自己的账号（请求不带 owner_id，服务端默认自有）；
 *  - admin 显式筛选 owner 后显示他人账号（请求带 owner_id，前端同口径过滤兜底）；
 *  - 普通用户没有 owner 筛选，也不传 owner_id；
 *  - 他人账号只读：不出现“设为使用”/“连接测试”，避免 activate 落到非本人账号被 404、
 *    也避免用他人账号向柜台发起登录测试。
 */

import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { NMessageProvider, NSelect } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { nextTick } from "vue";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TradeAccountView } from "../src/api/accounts";
import type { UserView } from "../src/api/users";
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

function user(overrides: Partial<UserView>): UserView {
  return {
    id: 1,
    username: "admin",
    role: "admin",
    status: "active",
    live_enabled: true,
    last_login_at: null,
    created_at: "2026-11-01T00:00:00",
    quota: {
      max_strategies: 10,
      max_versions_per_strategy: 10,
      max_instances: 10,
      max_live_instances: 10,
      max_daily_backtests: 10,
      max_symbols_per_instance: 10,
    },
    ...overrides,
  };
}

const accounts: TradeAccountView[] = [
  account({ id: 1, owner_id: 1, name: "我的账号", is_active: true, runtime_state: "ACTIVE" }),
  account({ id: 2, owner_id: 2, name: "他人账号", is_active: true, runtime_state: "ACTIVE" }),
];
const users = [user({ id: 1, username: "admin" }), user({ id: 2, username: "alice", role: "user" })];

let requests: string[] = [];
let wrapper: VueWrapper | null = null;

function ownerSelect(view: VueWrapper) {
  return view
    .findAllComponents(NSelect)
    .find((item) => item.attributes("data-testid") === "account-owner-filter");
}

async function mountAdminView(): Promise<VueWrapper> {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "admin", role: "admin" };
  const view = mount(
    {
      components: { AccountsView, NMessageProvider },
      template: `<n-message-provider><AccountsView /></n-message-provider>`,
    },
    { global: { plugins: [pinia] } },
  );
  await flushPromises();
  return view;
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  requests = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = String(url);
      requests.push(path);
      if (path === "/api/users") return jsonResponse({ users });
      if (path === "/api/accounts") {
        // P2-01 后端默认 self：不带 owner_id 只返回当前用户账号。
        return jsonResponse({
          accounts: accounts.filter((row) => row.owner_id === 1),
          owner_id: 1,
          owner_name: "admin",
          scope: "self",
        });
      }
      if (path === "/api/accounts?owner_id=2") {
        return jsonResponse({
          accounts: accounts.filter((row) => row.owner_id === 2),
          owner_id: 2,
          owner_name: "alice",
          scope: "owner",
        });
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

describe("admin owner 作用域", () => {
  it("默认只看自己的账号，且 owner 筛选器可见", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    useAuthStore().user = { id: 1, username: "admin", role: "admin" };
    wrapper = mount(
      {
        components: { AccountsView, NMessageProvider },
        template: `<n-message-provider><AccountsView /></n-message-provider>`,
      },
      { global: { plugins: [pinia] } },
    );
    await flushPromises();

    expect(requests).toContain("/api/accounts");
    expect(requests.some((url) => url.includes("owner_id"))).toBe(false);
    expect(wrapper.find('[data-account-id="1"]').exists()).toBe(true);
    expect(wrapper.find('[data-account-id="2"]').exists()).toBe(false);
    expect(ownerSelect(wrapper)).toBeDefined();
  });

  it("筛选他人 owner：带 owner_id 请求并只显示该 owner 的账号", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    useAuthStore().user = { id: 1, username: "admin", role: "admin" };
    wrapper = mount(
      {
        components: { AccountsView, NMessageProvider },
        template: `<n-message-provider><AccountsView /></n-message-provider>`,
      },
      { global: { plugins: [pinia] } },
    );
    await flushPromises();

    const select = ownerSelect(wrapper);
    select!.vm.$emit("update:value", 2);
    await flushPromises();

    expect(requests).toContain("/api/accounts?owner_id=2");
    expect(wrapper.find('[data-account-id="1"]').exists()).toBe(false);
    expect(wrapper.find('[data-account-id="2"]').exists()).toBe(true);
    // 他人账号不能被设为“使用中”，也不能在该作用域新建（归属会落到自己）。
    expect(wrapper.find('[data-testid="account-activate"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="account-create"]').exists()).toBe(false);
    // 连接测试会向柜台发起登录：他人账号整卡无可触发入口。
    expect(wrapper.find('[data-testid="account-test"]').exists()).toBe(false);
    // 查看他人时整卡只读：编辑/纠正环境/删除（含管理员）一律不渲染。
    expect(wrapper.find('[data-testid="account-edit"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="account-correct-environment"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="account-delete"]').exists()).toBe(false);
    // active 展示仍保留，但按归属标成“其他用户使用中”。
    expect(wrapper.get('[data-account-id="2"] [data-testid="account-state"]').text()).toBe(
      "其他用户使用中",
    );
  });
});

describe("普通用户 owner 作用域", () => {
  it("不渲染 owner 筛选，也不发送 owner_id", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    useAuthStore().user = { id: 2, username: "alice", role: "user" };
    wrapper = mount(
      {
        components: { AccountsView, NMessageProvider },
        template: `<n-message-provider><AccountsView /></n-message-provider>`,
      },
      { global: { plugins: [pinia] } },
    );
    await flushPromises();

    expect(ownerSelect(wrapper)).toBeUndefined();
    expect(requests.some((url) => url.includes("owner_id"))).toBe(false);
    expect(wrapper.find('[data-testid="account-create"]').exists()).toBe(true);
  });
});

describe("删除账号二次确认", () => {
  it("先弹确认并说明停实例/取消 PENDING/清空历史归属，确认后才发 DELETE", async () => {
    wrapper = await mountAdminView();

    await wrapper.get('[data-testid="account-delete"]').trigger("click");
    await flushPromises();
    await nextTick();

    const confirm = document.body.querySelector('[data-testid="account-delete-confirm"]');
    expect(confirm).not.toBeNull();
    const text = confirm?.textContent ?? "";
    expect(text).toContain("停止该账号绑定的策略实例");
    expect(text).toContain("PENDING");
    expect(text).toContain("清空该账号的历史归属");
    // 未确认前不得发删除请求。
    expect(requests).not.toContain("/api/accounts/1");

    const positive = Array.from(document.body.querySelectorAll("button")).find(
      (button) => button.textContent?.trim() === "确认删除",
    );
    expect(positive).toBeDefined();
    positive!.click();
    await flushPromises();
    await flushPromises();

    expect(requests).toContain("/api/accounts/1");
  });
});

describe("只读作用域函数 guard", () => {
  it("查看他人时 openEdit/remove 被内部 guard 拦截：不开表单、不发删除请求", async () => {
    wrapper = await mountAdminView();
    const select = ownerSelect(wrapper);
    select!.vm.$emit("update:value", 2);
    await flushPromises();

    // 按钮已隐藏，这里模拟程序/键盘直接调用组件方法。
    // <script setup> 默认不暴露方法给 vm，测试从内部实例 setupState 取函数。
    const setupState = (
      wrapper.findComponent(AccountsView).vm.$ as unknown as {
        setupState: {
          openEdit: (row: TradeAccountView) => void;
          remove: (row: TradeAccountView) => Promise<void>;
          test: (row: TradeAccountView) => Promise<void>;
          requestActivate: (row: TradeAccountView) => Promise<void>;
        };
      }
    ).setupState;

    setupState.openEdit(accounts[1]);
    await flushPromises();
    expect(wrapper.find('[data-testid="account-name"]').exists()).toBe(false);

    const before = requests.length;
    await setupState.remove(accounts[1]);
    await flushPromises();
    expect(requests.length).toBe(before);
    expect(requests).not.toContain("/api/accounts/2");
  });

  it("查看他人时 test/requestActivate 被内部 guard 拦截：不发测试/预检请求", async () => {
    wrapper = await mountAdminView();
    const select = ownerSelect(wrapper);
    select!.vm.$emit("update:value", 2);
    await flushPromises();

    const setupState = (
      wrapper.findComponent(AccountsView).vm.$ as unknown as {
        setupState: {
          test: (row: TradeAccountView) => Promise<void>;
          requestActivate: (row: TradeAccountView) => Promise<void>;
        };
      }
    ).setupState;

    const before = requests.length;

    // 连接测试：不得向柜台发起登录测试。
    await setupState.test(accounts[1]);
    await flushPromises();
    expect(requests.length).toBe(before);
    expect(requests).not.toContain("/api/accounts/2/test");

    // 设为使用：切换预检也不得发出（用未激活的他人账号，避免被 is_active 短路掩盖 guard）。
    await setupState.requestActivate(account({ id: 2, owner_id: 2, name: "他人账号" }));
    await flushPromises();
    expect(requests.length).toBe(before);
    expect(requests.some((url) => url.includes("switch-preflight"))).toBe(false);
  });
});
