/** 用户管理页（U-11）：标题层级去重 + 删除按钮危险色/实心态不回退。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises } from "@vue/test-utils";
import UsersView from "../src/features/users/UsersView.vue";
import type { UserView } from "../src/api/users";
import { jsonResponse } from "./helpers/http";
import { mountWithProviders } from "./helpers/mount";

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

type FetchImpl = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

function mountUsersView(fetchImpl?: FetchImpl) {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal(
    "fetch",
    vi.fn(
      fetchImpl ??
        (async (input: RequestInfo | URL) => {
          const url = String(input);
          if (url.includes("/api/users")) return jsonResponse({ users: USERS });
          return jsonResponse({});
        }),
    ),
  );
  return mountWithProviders(UsersView);
}

async function settle(): Promise<void> {
  await flushPromises();
  // NModal 需要一帧才 teleport 到 body。
  await new Promise((resolve) => setTimeout(resolve, 0));
  await flushPromises();
}

function modalStyle(testId: string): string {
  const el = document.body.querySelector(`[data-testid="${testId}"]`);
  return el?.getAttribute("style") ?? "";
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
});

afterEach(() => {
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

describe("用户管理页标题与危险操作（U-11）", () => {
  it("卡片标题为「用户列表」，不重复顶栏的「用户管理」", async () => {
    const wrapper = mountUsersView();
    await flushPromises();

    expect(wrapper.text()).toContain("用户列表");
    // 顶栏 H1「用户管理」由 App.vue 渲染；页面内不得再出现同名标题。
    expect(wrapper.find("h1").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("用户管理");
  });

  it("删除按钮使用实心危险色（不得回退到低对比度 tertiary）", async () => {
    const wrapper = mountUsersView();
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
  it("最近登录与创建时间统一显示到秒（YYYY-MM-DD HH:mm:ss）", async () => {
    const withLogin = [
      user({ id: 3, username: "bob", last_login_at: "2026-12-13T18:18:05" }),
    ];
    const wrapper = mountUsersView(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/users")) return jsonResponse({ users: withLogin });
      return jsonResponse({});
    });
    await flushPromises();

    const text = wrapper.get('[data-testid="user-row"]').text();
    expect(text).toContain("2026-12-13 18:18:05");
    expect(text).toContain("2026-11-01 09:00:00");
  });
});

describe("用户弹窗宽度（U-15）", () => {
  it("新建/权限/配额/重置密码使用统一宽度档位", async () => {
    const wrapper = mountUsersView();
    await settle();

    await wrapper.get('[data-testid="user-create"]').trigger("click");
    await settle();
    expect(modalStyle("user-create-modal")).toContain("var(--modal-w-sm)");

    await wrapper.get('[data-testid="user-edit"]').trigger("click");
    await settle();
    expect(modalStyle("user-edit-modal")).toContain("var(--modal-w-sm)");

    await wrapper.get('[data-testid="user-quota"]').trigger("click");
    await settle();
    expect(modalStyle("user-quota-modal")).toContain("var(--modal-w-md)");

    await wrapper.get('[data-testid="user-reset"]').trigger("click");
    await settle();
    expect(modalStyle("user-password-modal")).toContain("var(--modal-w-sm)");
  });
});

describe("删除用户确认文案（S-11）", () => {
  it("确认框说明级联影响与历史数据归属，取消时不发 DELETE", async () => {
    const calls: string[] = [];
    const wrapper = mountUsersView(async (input, init) => {
      const url = String(input);
      calls.push(`${init?.method ?? "GET"} ${url}`);
      if (url.includes("/api/users")) return jsonResponse({ users: USERS });
      return jsonResponse({});
    });
    await flushPromises();

    const confirmSpy = vi.fn<(message: string) => boolean>(() => false);
    vi.stubGlobal("confirm", confirmSpy);

    const aliceRow = wrapper.findAll('[data-testid="user-row"]')[0];
    await aliceRow.get('[data-testid="user-delete"]').trigger("click");
    await flushPromises();

    expect(confirmSpy).toHaveBeenCalledTimes(1);
    const text = String(confirmSpy.mock.calls[0][0]);
    expect(text).toContain("alice");
    for (const keyword of ["策略", "实例", "回测", "交易账号", "保护单", "历史订单", "成交", "结算", "不可恢复"]) {
      expect(text).toContain(keyword);
    }
    // 多行文案：级联影响与不可恢复分段展示。
    expect(text).toContain("\n");

    // 取消（confirm=false）不得发出 DELETE。
    expect(calls.some((call) => call.startsWith("DELETE"))).toBe(false);
  });

  it("确认后发出 DELETE", async () => {
    const calls: string[] = [];
    const wrapper = mountUsersView(async (input, init) => {
      const url = String(input);
      calls.push(`${init?.method ?? "GET"} ${url}`);
      if (url.includes("/api/users")) return jsonResponse({ users: USERS });
      return jsonResponse({});
    });
    await flushPromises();

    vi.stubGlobal("confirm", vi.fn(() => true));
    const aliceRow = wrapper.findAll('[data-testid="user-row"]')[0];
    await aliceRow.get('[data-testid="user-delete"]').trigger("click");
    await flushPromises();

    expect(calls).toContain("DELETE /api/users/1");
  });
});
