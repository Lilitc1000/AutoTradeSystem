/** W-MA-E 账号页运行态/切换确认（组件级）：
 *  - runtime_state + retained_reasons 中文展示；
 *  - 预检容量阻断不发起 activate，并给中文下一步；
 *  - 切换确认文案覆盖 active 默认账号/旧账号在线保护/OPEN 取消 CLOSE 保留；
 *  - 旧预检响应（无 W-MA-A 字段）仍可切换。
 *
 *  NModal 被 teleport 到 body，断言用 document.body 查询；不启动后端。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ActivateAccountResult, SwitchPreflight, TradeAccountView } from "../src/api/accounts";
import { useAuthStore } from "../src/stores/auth";
import AccountsView from "../src/views/AccountsView.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

type ActivateCall = { id: number; body: unknown };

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
    name: "账号",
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

function preflight(overrides: Partial<SwitchPreflight> = {}): SwitchPreflight {
  return {
    current_account_id: 1,
    target_account_id: 3,
    active_instances: [],
    current_positions_count: 0,
    current_orders_count: 0,
    current_protective_count: 0,
    current_pending_count: 0,
    positions_available: true,
    orders_available: true,
    protective_available: true,
    pending_available: true,
    retained_after_switch: false,
    retained_reasons: [],
    projected_md_sessions: 2,
    capacity_ok: true,
    blocked_reason: null,
    ...overrides,
  };
}

const defaultAccounts: TradeAccountView[] = [
  account({ id: 1, name: "当前账号", is_active: true, runtime_state: "ACTIVE" }),
  account({
    id: 2,
    name: "保护中账号",
    runtime_state: "RETAINED",
    retained_reasons: ["POSITION", "PROTECTIVE", "OPEN_ORDERS"],
  }),
  account({ id: 3, name: "目标账号", runtime_state: "IDLE" }),
];

let accounts: TradeAccountView[];
let preflightResponse: SwitchPreflight;
let activateResponse: ActivateAccountResult;
let activateCalls: ActivateCall[];
let wrapper: ReturnType<typeof mount> | null = null;

function mountView() {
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
  return wrapper;
}

async function settle(): Promise<void> {
  await flushPromises();
  // NModal/VLazyTeleport 需要一帧才会把内容挂到 body。
  await new Promise((resolve) => setTimeout(resolve, 0));
  await flushPromises();
}

async function openSwitch(
  view: ReturnType<typeof mountView>,
  accountId = 3,
): Promise<void> {
  await view.get(`[data-account-id="${accountId}"] [data-testid="account-activate"]`).trigger("click");
  await settle();
}

function body(testId: string): HTMLElement | null {
  return document.body.querySelector(`[data-testid="${testId}"]`);
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  document.body.innerHTML = "";
  accounts = defaultAccounts.map((item) => ({ ...item }));
  preflightResponse = preflight();
  activateResponse = {
    ...account({ id: 3, name: "目标账号", is_active: true, runtime_state: "ACTIVE" }),
    changed: true,
    draining_instance_ids: [],
    retained_previous_ids: [],
  };
  activateCalls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      const path = String(url);
      if (method === "GET" && path === "/api/accounts") {
        return jsonResponse({ accounts });
      }
      if (method === "GET" && /\/api\/accounts\/\d+\/switch-preflight$/.test(path)) {
        return jsonResponse(preflightResponse);
      }
      if (method === "POST" && /\/api\/accounts\/\d+\/activate$/.test(path)) {
        activateCalls.push({
          id: Number(path.split("/")[3]),
          body: init?.body ? JSON.parse(String(init.body)) : null,
        });
        return jsonResponse(activateResponse);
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

describe("账号运行态展示（W-MA-E）", () => {
  it("区分使用中/保护中/未激活，并展示 retained 原因", async () => {
    const view = mountView();
    await settle();

    const tags = view.findAll('[data-testid="account-state"]');
    expect(tags.map((tag) => tag.text())).toEqual(["使用中", "保护中", "未激活"]);
    expect(tags[1].attributes("data-runtime-state")).toBe("RETAINED");

    const reason = view.get('[data-testid="account-retained-reasons"]');
    expect(reason.text()).toBe("保护原因：持仓、保护单、未完成委托");
  });

  it("运行态判定不可用：保护中并说明保守展示，不显示为空闲", async () => {
    accounts[1] = account({
      id: 2,
      name: "保护中账号",
      runtime_state: "RETAINED",
      retained_reasons: [],
      runtime_state_available: false,
    });
    const view = mountView();
    await settle();

    expect(view.findAll('[data-testid="account-state"]')[1].text()).toBe("保护中");
    expect(view.get('[data-testid="account-retained-reasons"]').text()).toContain(
      "运行态判定暂不可用",
    );
  });
});

describe("切换预检：容量阻断", () => {
  it("MD_CAPACITY 时展示中文下一步，不发起 activate", async () => {
    preflightResponse = preflight({
      capacity_ok: false,
      blocked_reason: "MD_CAPACITY",
      projected_md_sessions: 5,
      retained_after_switch: true,
    });
    const view = mountView();
    await settle();

    await openSwitch(view);

    const blocked = body("account-switch-blocked");
    expect(blocked?.textContent).toContain("行情会话容量不足");
    expect(blocked?.textContent).toContain("预计需要 5 个账号行情会话");
    expect(blocked?.textContent).toContain("请先处理其他“保护中”账号");
    expect(body("account-switch-capacity")?.textContent).toContain("容量不足");
    expect(body("account-switch-confirm")).toBeNull();
    expect(body("account-switch-stop-instances")).toBeNull();
    expect(body("account-switch-blocked-close")).not.toBeNull();
    expect(activateCalls).toEqual([]);

    body("account-switch-blocked-close")?.click();
    await settle();
    expect(body("account-switch-blocked")).toBeNull();
  });

  it("旧响应缺容量字段时不误阻断", async () => {
    const legacy = {
      current_account_id: 1,
      target_account_id: 3,
      active_instances: [],
      current_positions_count: 2,
      current_orders_count: 1,
      positions_available: true,
      orders_available: true,
    } as SwitchPreflight;
    preflightResponse = legacy;
    const view = mountView();
    await settle();

    await openSwitch(view);

    expect(body("account-switch-blocked")).toBeNull();
    expect(body("account-switch-old-account-data")?.textContent).toContain(
      "旧账号仍有 2 个持仓 / 1 个挂单",
    );
    expect(body("account-switch-confirm")).not.toBeNull();
  });
});

describe("切换确认文案与 activate 载荷", () => {
  it("展示 active 默认账号、旧账号在线保护、OPEN 取消/CLOSE 保留", async () => {
    preflightResponse = preflight({
      active_instances: [{ instance_id: "si-1", status: "RUNNING" }],
      current_positions_count: 2,
      current_orders_count: 1,
      current_protective_count: 1,
      current_pending_count: 1,
      retained_after_switch: true,
      retained_reasons: ["POSITION", "PROTECTIVE", "PENDING", "OPEN_ORDERS"],
      projected_md_sessions: 3,
    });
    const view = mountView();
    await settle();

    await openSwitch(view);

    const modal = body("account-switch-modal");
    expect(modal?.textContent).toContain("新订单与新策略实例默认使用");
    expect(modal?.textContent).toContain("旧账号有敞口时继续在线保护");
    expect(modal?.textContent).toContain("OPEN 待执行信号会被取消");
    expect(modal?.textContent).toContain("CLOSE 减仓信号与保护单保留");
    expect(body("account-switch-policy")).not.toBeNull();
    expect(body("account-switch-capacity")?.textContent).toContain(
      "3 个账号行情会话：容量充足",
    );
    expect(body("account-switch-retained")?.textContent).toContain("仍保持在线保护");
    expect(body("account-switch-retained")?.textContent).toContain(
      "持仓、保护单、待执行信号、未完成委托",
    );
    expect(body("account-switch-old-account-data")?.textContent).toContain(
      "2 个持仓 / 1 个挂单 / 1 个保护单 / 1 个待执行减仓信号",
    );
  });

  it("有活动实例：显式“让实例转入保护并切换”才提交 stop_instances=true", async () => {
    preflightResponse = preflight({
      active_instances: [{ instance_id: "si-1", status: "RUNNING" }],
      retained_after_switch: true,
      retained_reasons: ["PENDING"],
    });
    activateResponse = {
      ...activateResponse,
      draining_instance_ids: ["si-1"],
      retained_previous_ids: [1],
    };
    const view = mountView();
    await settle();

    await openSwitch(view);
    body("account-switch-stop-instances")?.click();
    await settle();

    expect(activateCalls).toEqual([{ id: 3, body: { stop_instances: true } }]);
    // 切换后弹窗关闭（NModal 保留 DOM 但 display:none）并按返回结果刷新账号列表
    expect(body("account-switch-modal")?.style.display).toBe("none");
    expect(vi.mocked(fetch).mock.calls.filter(([url]) => url === "/api/accounts").length).toBeGreaterThan(1);
  });
});

describe("账号弹窗宽度（U-15）", () => {
  it("切换/纠正弹窗统一使用 --modal-w-md 档位", async () => {
    // 有敞口才会弹确认框（无风险直接切换）。
    preflightResponse = preflight({ current_positions_count: 2 });
    const view = mountView();
    await settle();

    await openSwitch(view);
    expect(body("account-switch-modal")?.getAttribute("style")).toContain("var(--modal-w-md)");

    body("account-switch-cancel")?.click();
    await settle();

    await view
      .get('[data-account-id="3"] [data-testid="account-correct-environment"]')
      .trigger("click");
    await settle();
    expect(body("account-correct-modal")?.getAttribute("style")).toContain("var(--modal-w-md)");
  });
});
