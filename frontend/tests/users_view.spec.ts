/** 用户管理页（U-11）：标题层级去重 + 删除按钮危险色/实心态不回退。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { NMessageProvider } from "naive-ui";
import UsersView from "../src/views/UsersView.vue";
import type { UserView } from "../src/api/users";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

const QUOTA = {
  max_strategies: 20,
  max_versions_per_strategy: 50,
  max_instances: 5,
  max_live_instances: 1,
  max_daily_backtests: 20,
  max_symbols_per_instance: 10,
};

function user(overrides: Partial<UserView>): UserView {
  return {
    id: 1,
    username: "alice",
    role: "user",
    status: "active",
    live_enabled: false,
    last_login_at: null,
    created_at: "2026-11-01T09:00:00",
    quota: QUOTA,
    ...overrides,
  };
}

const USERS: UserView[] = [
  user({ id: 1, username: "alice", role: "user" }),
  user({ id: 2, username: "admin", role: "admin" }),
];

function jsonResponse(data: unknown): Response {
  return { ok: true, json: async () => data } as Response;
}

function mountView() {
  const pinia = createPinia();
  setActivePinia(pinia);
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/users")) return jsonResponse({ users: USERS });
      return jsonResponse({});
    }),
  );
  return mount(
    {
      components: { UsersView, NMessageProvider },
      template: `<n-message-provider><UsersView /></n-message-provider>`,
    },
    { global: { plugins: [pinia] } },
  );
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("用户管理页标题与危险操作（U-11）", () => {
  it("卡片标题为「账号列表」，不重复顶栏的「用户管理」", async () => {
    const wrapper = mountView();
    await flushPromises();

    expect(wrapper.text()).toContain("账号列表");
    // 顶栏 H1「用户管理」由 App.vue 渲染；页面内不得再出现同名标题。
    expect(wrapper.find("h1").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("用户管理");
  });

  it("删除按钮使用实心危险色（不得回退到低对比度 tertiary）", async () => {
    const wrapper = mountView();
    await flushPromises();

    const rows = wrapper.findAll('[data-testid="user-row"]');
    expect(rows).toHaveLength(2);

    const userDelete = rows[0].get('[data-testid="user-delete"]');
    expect(userDelete.classes()).toContain("n-button--error-type");
    expect(userDelete.classes()).not.toContain("n-button--tertiary");
    expect(userDelete.text()).toBe("删除");
    expect(userDelete.attributes("disabled")).toBeUndefined();

    // 仅剩 1 个管理员时，删除管理员入口禁用（防误删最后一个管理员）。
    const adminDelete = rows[1].get('[data-testid="user-delete"]');
    expect(adminDelete.attributes("disabled")).toBeDefined();
  });
});
