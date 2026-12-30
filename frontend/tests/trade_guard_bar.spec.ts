/** 顶栏交易保护组件测试：仅活跃账号可见、弹层信息、控制/设置、管理员全局与审批、主动预警轮询。 */

import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { TradeGuardRiskEvent, TradeGuardStatusView } from "../src/api/trade_guard";
import TradeGuardBar from "../src/components/TradeGuardBar.vue";
import TradeGuardControlModal from "../src/components/tradeGuard/TradeGuardControlModal.vue";
import TradeGuardSettingsModal from "../src/components/tradeGuard/TradeGuardSettingsModal.vue";
import { DEFAULT_TRADE_GUARD_CONFIG } from "../src/components/tradeGuard/view";
import { useAuthStore } from "../src/stores/auth";
import { useOwnerScopeStore } from "../src/stores/ownerScope";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import { tradeAccountFixture } from "./helpers/accounts_fixtures";
import { jsonResponse } from "./helpers/http";
import { clickButtonByText as buttonByText } from "./helpers/ui";

interface RecordedRequest {
  url: string;
  method: string;
  body: Record<string, unknown> | undefined;
}

const requests: RecordedRequest[] = [];
let statusPayload: TradeGuardStatusView;
let statusQueue: TradeGuardStatusView[] = [];
let statusGate: { accountId: number; promise: Promise<void> } | null = null;
let ackFailure: { status: number; body: unknown } | null = null;
let ackGate: Promise<void> | null = null;

const MODE_RANK: Record<string, number> = { ACTIVE: 0, SUSPEND_OPEN: 1, HALT_ALL: 2 };

function strictest(a: string, b: string): "ACTIVE" | "SUSPEND_OPEN" | "HALT_ALL" {
  return (MODE_RANK[a]! >= MODE_RANK[b]! ? a : b) as "ACTIVE" | "SUSPEND_OPEN" | "HALT_ALL";
}

function statusFixture(overrides: Partial<TradeGuardStatusView> = {}): TradeGuardStatusView {
  return {
    account_id: 11,
    environment: "SIM",
    modes: { effective: "ACTIVE", global: "ACTIVE", account: "ACTIVE" },
    approval: { required: false, programmatic_approved: false, reference: null, approved_at: null, approved_by: null },
    config: { ...DEFAULT_TRADE_GUARD_CONFIG },
    counts: {
      trading_day: "2026-12-30",
      today: { orders: 12, cancels: 3 },
      last_minute: { orders: 2, cancels: 0 },
      duplicate_window: { window_seconds: 10, orders: 2, max_signature_count: 1, warn: 3, block: 20 },
    },
    recent_risk_events: [],
    session: { source: "reconcile_status", ready: true, status: "ready", checked_at: "2026-12-30T10:00:00+00:00" },
    ...overrides,
  };
}

function riskEvent(id: number, message: string, extra: Partial<TradeGuardRiskEvent> = {}): TradeGuardRiskEvent {
  return { id, ts: "2026-12-30T10:00:00+00:00", severity: "HIGH", event_type: "ORDER_BLOCKED", code: "TRADE_GUARD_SUSPEND_OPEN", message, ...extra };
}

function installGuardFetch(): void {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
      requests.push({ url, method, body });
      const pathname = new URL(url, "http://127.0.0.1").pathname;
      if (pathname === "/api/trade-guard/status") {
        // 响应在请求开始时快照：用于模拟迟到旧轮询返回陈旧 acknowledged 的场景。
        const next = statusQueue.length > 0 ? (statusQueue.shift() as TradeGuardStatusView) : statusPayload;
        if (statusGate !== null && url.includes(`account_id=${statusGate.accountId}`)) {
          const gate = statusGate;
          statusGate = null;
          await gate.promise;
        }
        return jsonResponse(next);
      }
      if (pathname === "/api/trade-guard/ack") {
        if (ackGate !== null) await ackGate;
        if (ackFailure !== null) return jsonResponse(ackFailure.body, ackFailure.status);
        const ids = Array.isArray(body?.event_ids) ? (body.event_ids as unknown[]).filter((id): id is number => typeof id === "number") : [];
        statusPayload = {
          ...statusPayload,
          recent_risk_events: (statusPayload.recent_risk_events ?? []).map((event) => (ids.includes(event.id) ? { ...event, acknowledged: true } : event)),
        };
        return jsonResponse({ account_id: body?.account_id, acknowledged_ids: ids, unread_count: 0 });
      }
      if (pathname === "/api/trade-guard/config") {
        const config = body?.config as TradeGuardStatusView["config"];
        statusPayload = { ...statusPayload, config };
        return jsonResponse({ account_id: body?.account_id, config });
      }
      if (pathname === "/api/trade-guard/approval") {
        const approval = {
          ...statusPayload.approval,
          programmatic_approved: body?.approved === true,
          reference: typeof body?.reference === "string" ? body.reference : null,
        };
        statusPayload = { ...statusPayload, approval };
        return jsonResponse({ approval });
      }
      if (pathname === "/api/trade-guard/control") {
        const mode = String(body?.mode) as "ACTIVE" | "SUSPEND_OPEN" | "HALT_ALL";
        if (body?.scope === "global") {
          statusPayload = {
            ...statusPayload,
            modes: { ...statusPayload.modes, global: mode, effective: strictest(mode, statusPayload.modes.account) },
          };
        } else {
          statusPayload = {
            ...statusPayload,
            modes: { ...statusPayload.modes, account: mode, effective: strictest(mode, statusPayload.modes.global) },
          };
        }
        return jsonResponse({
          account_id: body?.scope === "global" ? null : body?.account_id,
          scope: body?.scope,
          mode,
          reason: body?.reason,
          modes: statusPayload.modes,
        });
      }
      return jsonResponse({});
    }),
  );
}

async function mountBar(
  options: {
    role?: "admin" | "user";
    accounts?: ReturnType<typeof tradeAccountFixture>[];
    viewingOther?: boolean;
    status?: TradeGuardStatusView;
    pollIntervalMs?: number;
  } = {},
): Promise<VueWrapper> {
  requests.length = 0;
  statusQueue = [];
  statusGate = null;
  ackFailure = null;
  ackGate = null;
  statusPayload = options.status ?? statusFixture();
  installGuardFetch();
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "tester", role: options.role ?? "user" };
  const store = useTradeAccountsStore();
  store.accounts = options.accounts === undefined ? [tradeAccountFixture({ id: 11, owner_id: 1, name: "模拟一号", is_active: true })] : options.accounts;
  store.loaded = true;
  if (options.viewingOther) useOwnerScopeStore().ownerId = 2;
  const wrapper = mount(
    {
      components: { TradeGuardBar, NMessageProvider },
      template: `<n-message-provider><TradeGuardBar :poll-interval-ms="pollMs" /></n-message-provider>`,
      setup: () => ({ pollMs: options.pollIntervalMs ?? 60_000 }),
    },
    { global: { plugins: [pinia] }, attachTo: document.body },
  );
  await flushPromises();
  await flushPromises();
  return wrapper;
}

function checkboxByText(text: string): HTMLElement {
  const box = Array.from(document.body.querySelectorAll<HTMLElement>(".n-checkbox")).find((item) => item.textContent?.includes(text));
  if (!box) throw new Error(`未找到复选框：${text}`);
  return box;
}

function guardSetInput(selector: string, value: string): void {
  const input = document.body.querySelector(selector) as HTMLInputElement | HTMLTextAreaElement | null;
  if (!input) throw new Error(`未找到输入框：${selector}`);
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
  input.dispatchEvent(new Event("blur", { bubbles: true }));
}

async function openPopover(wrapper: VueWrapper): Promise<void> {
  await wrapper.get('[data-testid="trade-guard-trigger"]').trigger("click");
  await flushPromises();
}

afterEach(() => {
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("TradeGuardBar 显示边界", () => {
  it("无活跃账号：不显示入口、不发 status 请求；出现本人活跃账号后才显示", async () => {
    const wrapper = await mountBar({ accounts: [] });
    expect(wrapper.find('[data-testid="trade-guard-trigger"]').exists()).toBe(false);
    expect(requests.some((item) => item.url.includes("/api/trade-guard/status"))).toBe(false);

    useTradeAccountsStore().accounts = [tradeAccountFixture({ id: 11, owner_id: 1, name: "模拟一号", is_active: true })];
    await flushPromises();
    await flushPromises();
    expect(wrapper.find('[data-testid="trade-guard-trigger"]').exists()).toBe(true);
    expect(requests.some((item) => item.url.includes("/api/trade-guard/status?account_id=11"))).toBe(true);
    wrapper.unmount();
  });

  it("切换活跃账号 A→B：立即清空旧状态/未读集合并加载 B，不把 B 首次事件当新告警 toast", async () => {
    const statusA = statusFixture({
      account_id: 11,
      modes: { effective: "HALT_ALL", global: "ACTIVE", account: "HALT_ALL" },
      counts: { trading_day: "2026-12-30", today: { orders: 12, cancels: 3 }, last_minute: { orders: 2, cancels: 0 } },
      recent_risk_events: [riskEvent(1, "交易保护：A 账号旧事件")],
    });
    const statusB = statusFixture({
      account_id: 22,
      modes: { effective: "SUSPEND_OPEN", global: "ACTIVE", account: "SUSPEND_OPEN" },
      counts: { trading_day: "2026-12-30", today: { orders: 3, cancels: 0 }, last_minute: { orders: 0, cancels: 0 } },
      recent_risk_events: [riskEvent(2, "交易保护：B 账号首次事件")],
    });
    const wrapper = await mountBar({ status: statusA });
    expect(wrapper.get('[data-testid="trade-guard-trigger"]').text()).toContain("全部暂停");
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("1");

    let releaseB!: () => void;
    statusGate = { accountId: 22, promise: new Promise<void>((resolve) => (releaseB = resolve)) };
    statusQueue = [statusB];
    useTradeAccountsStore().accounts = [tradeAccountFixture({ id: 22, owner_id: 1, name: "模拟二号", is_active: true })];
    await flushPromises();

    // B 的 status 尚未返回：A 状态/未读徽标必须已清空，显示加载中而不是 A 的“全部暂停”。
    const triggerWhileLoading = wrapper.get('[data-testid="trade-guard-trigger"]');
    expect(triggerWhileLoading.text()).toContain("加载中");
    expect(triggerWhileLoading.text()).not.toContain("全部暂停");
    expect(wrapper.find('[data-testid="trade-guard-badge"]').exists()).toBe(false);
    expect(requests.filter((item) => item.url.includes("/status")).map((item) => item.url)).toContain("/api/trade-guard/status?account_id=22");
    expect(document.body.textContent).not.toContain("交易保护提示：");

    releaseB();
    await flushPromises();
    await flushPromises();

    // B 状态生效；B 首屏已有事件只进徽标作基线，不 toast；A 旧事件不再出现。
    expect(wrapper.get('[data-testid="trade-guard-trigger"]').text()).toContain("暂停新开仓");
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("1");
    expect(document.body.textContent).not.toContain("交易保护提示：");
    await openPopover(wrapper);
    const body = document.body.textContent ?? "";
    expect(body).toContain("当前账号：模拟二号");
    expect(body).toContain("交易保护：B 账号首次事件");
    expect(body).not.toContain("A 账号旧事件");
    expect(document.body.querySelector('[data-testid="trade-guard-count-today-orders"]')?.textContent).toBe("3");
    wrapper.unmount();
  });

  it("owner 只读查看他人时隐藏入口，不拉取/不操作本人账号", async () => {
    const wrapper = await mountBar({ viewingOther: true });
    expect(wrapper.find('[data-testid="trade-guard-trigger"]').exists()).toBe(false);
    expect(requests.some((item) => item.url.includes("/api/trade-guard"))).toBe(false);
    wrapper.unmount();
  });
});

describe("TradeGuardBar 弹层", () => {
  it("展示模式/审批/对账/今日与近1分钟计数/阈值/重复窗口/风险提示；支持标为已读", async () => {
    const wrapper = await mountBar({
      status: statusFixture({
        environment: "LIVE",
        modes: { effective: "SUSPEND_OPEN", global: "ACTIVE", account: "SUSPEND_OPEN" },
        approval: { required: true, programmatic_approved: false, reference: null },
        recent_risk_events: [riskEvent(1, "交易保护：已暂停新开仓（SUSPEND_OPEN），平仓/减仓与撤单仍允许", { acknowledged: false })],
        session: { source: "reconcile_status", ready: false, status: "error", error: "柜台查询失败" },
      }),
    });
    const trigger = wrapper.get('[data-testid="trade-guard-trigger"]');
    expect(trigger.text()).toContain("交易保护");
    expect(trigger.text()).toContain("暂停新开仓");
    expect(trigger.get('[data-testid="trade-guard-badge"]').text()).toBe("1");

    await openPopover(wrapper);
    const body = document.body.textContent ?? "";
    expect(body).toContain("当前保护模式");
    expect(body).toContain("全局：正常");
    expect(body).toContain("本账号：暂停新开仓");
    expect(body).toContain("未确认（仅新开仓会被阻断）");
    expect(body).toContain("对账异常");
    expect(body).toContain("交易日 2026-12-30");
    expect(document.body.querySelector('[data-testid="trade-guard-count-today-orders"]')?.textContent).toBe("12");
    expect(document.body.querySelector('[data-testid="trade-guard-count-today-cancels"]')?.textContent).toBe("3");
    expect(document.body.querySelector('[data-testid="trade-guard-count-minute-orders"]')?.textContent).toBe("2");
    expect(document.body.querySelector('[data-testid="trade-guard-count-minute-cancels"]')?.textContent).toBe("0");
    expect(body).toContain("单笔最大 1,000 手");
    expect(body).toContain("同一报单最多重复 1 次");
    expect(body).toContain("交易保护：已暂停新开仓（SUSPEND_OPEN），平仓/减仓与撤单仍允许");
    expect((document.body.querySelector('[data-testid="trade-guard-pause-open"]') as HTMLButtonElement).disabled).toBe(true);
    expect((document.body.querySelector('[data-testid="trade-guard-halt-all"]') as HTMLButtonElement).disabled).toBe(false);

    (document.body.querySelector('[data-testid="trade-guard-ack"]') as HTMLElement).click();
    await flushPromises();
    await flushPromises();
    expect(wrapper.find('[data-testid="trade-guard-badge"]').exists()).toBe(false);
    expect(document.body.textContent).not.toContain("条未读");
    const ackCall = requests.find((item) => item.url.endsWith("/ack"));
    expect(ackCall?.method).toBe("POST");
    expect(ackCall?.body).toEqual({ account_id: 11, event_ids: [1] });
    wrapper.unmount();
  });

  it("以服务端 acknowledged 为准：已读事件不显示未读/徽标；刷新/重载后保持已读；ack 只提交未读 id", async () => {
    const readEvent = riskEvent(1, "交易保护：已经确认过的旧事件", { acknowledged: true });
    const unreadEvent = riskEvent(2, "交易保护：尚未确认的新事件", { acknowledged: false });

    // 首屏只有已读事件：不显示未读徽标（重载后也不会把已读当未读）。
    const readOnly = await mountBar({ status: statusFixture({ recent_risk_events: [readEvent] }) });
    expect(readOnly.find('[data-testid="trade-guard-badge"]').exists()).toBe(false);
    readOnly.unmount();
    document.body.innerHTML = "";

    // 已读 + 未读：徽标只计未读 1；弹层只有未读事件标“新”；ack 只发送未读 id。
    const wrapper = await mountBar({ status: statusFixture({ recent_risk_events: [readEvent, unreadEvent] }) });
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("1");
    await openPopover(wrapper);
    expect(document.body.textContent).toContain("1 条未读");
    expect(document.body.querySelectorAll(".tg-new-tag").length).toBe(1);
    expect(requests.some((item) => item.url.endsWith("/ack"))).toBe(false);

    (document.body.querySelector('[data-testid="trade-guard-ack"]') as HTMLElement).click();
    await flushPromises();
    await flushPromises();
    expect(requests.find((item) => item.url.endsWith("/ack"))?.body).toEqual({ account_id: 11, event_ids: [2] });
    expect(wrapper.find('[data-testid="trade-guard-badge"]').exists()).toBe(false);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 模拟刷新/重载：服务端两条均 acknowledged=true → 不再出现未读徽标。
    const reloaded = await mountBar({ status: statusFixture({ recent_risk_events: [{ ...readEvent }, { ...unreadEvent, acknowledged: true }] }) });
    expect(reloaded.find('[data-testid="trade-guard-badge"]').exists()).toBe(false);
    reloaded.unmount();
  });

  it("ack 失败：弹层内显示可读错误且保留未读；重试成功后才清除徽标", async () => {
    const event = riskEvent(1, "交易保护：待确认事件", { acknowledged: false });
    const wrapper = await mountBar({ status: statusFixture({ recent_risk_events: [event] }) });
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("1");
    await openPopover(wrapper);

    ackFailure = { status: 503, body: { detail: { code: "TRADE_GUARD_ACK_FAILED", message: "交易保护已读状态暂不可用，请稍后重试" } } };
    (document.body.querySelector('[data-testid="trade-guard-ack"]') as HTMLElement).click();
    await flushPromises();
    await flushPromises();
    const ackError = document.body.querySelector('[data-testid="trade-guard-ack-error"]')?.textContent ?? "";
    expect(ackError).toContain("交易保护已读状态暂不可用");
    expect(ackError).toContain("未读提示会保留");
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("1");
    expect(document.body.textContent).toContain("1 条未读");
    expect(document.body.querySelectorAll(".tg-new-tag").length).toBe(1);

    // 失败后按钮仍可重试；成功后清未读与错误。
    ackFailure = null;
    (document.body.querySelector('[data-testid="trade-guard-ack"]') as HTMLElement).click();
    await flushPromises();
    await flushPromises();
    expect(wrapper.find('[data-testid="trade-guard-badge"]').exists()).toBe(false);
    expect(document.body.querySelector('[data-testid="trade-guard-ack-error"]')).toBeNull();
    expect(requests.filter((item) => item.url.endsWith("/ack")).map((item) => item.body)).toEqual([
      { account_id: 11, event_ids: [1] },
      { account_id: 11, event_ids: [1] },
    ]);
    wrapper.unmount();
  });

  it("已读状态按账号隔离：A 已读事件不占 B 未读；切换后按 B 的服务端 acknowledged 显示", async () => {
    const readA = riskEvent(1, "交易保护：A 已读", { acknowledged: true });
    const unreadB = riskEvent(2, "交易保护：B 未读", { acknowledged: false });
    const wrapper = await mountBar({ status: statusFixture({ account_id: 11, recent_risk_events: [readA] }) });
    expect(wrapper.find('[data-testid="trade-guard-badge"]').exists()).toBe(false);
    statusQueue = [statusFixture({ account_id: 22, recent_risk_events: [unreadB] })];
    useTradeAccountsStore().accounts = [tradeAccountFixture({ id: 22, owner_id: 1, name: "模拟二号", is_active: true })];
    await flushPromises();
    await flushPromises();
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("1");
    expect(document.body.textContent).not.toContain("交易保护提示：");
    await openPopover(wrapper);
    const body = document.body.textContent ?? "";
    expect(body).toContain("交易保护：B 未读");
    expect(body).not.toContain("交易保护：A 已读");
    wrapper.unmount();
  });

  it("ack 期间新到未读不被误清：ack 只移除本次 eventIds，并强制刷新 status 保留新事件", async () => {
    const first = riskEvent(1, "交易保护：本次已读事件", { acknowledged: false });
    const arrived = riskEvent(2, "交易保护：ack 期间新到事件", { acknowledged: false });
    const wrapper = await mountBar({ status: statusFixture({ recent_risk_events: [first] }) });
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("1");
    await openPopover(wrapper);

    let releaseAck!: () => void;
    ackGate = new Promise<void>((resolve) => (releaseAck = resolve));
    (document.body.querySelector('[data-testid="trade-guard-ack"]') as HTMLElement).click();
    await flushPromises();
    expect(requests.filter((item) => item.url.endsWith("/ack"))).toHaveLength(1);

    // ack 在途期间新事件到达（通过刷新拉取到）；此时未读应为 2。
    statusPayload = statusFixture({ recent_risk_events: [first, arrived] });
    (document.body.querySelector('[data-testid="trade-guard-refresh"]') as HTMLElement).click();
    await flushPromises();
    await flushPromises();
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("2");

    // 放行 ack：服务端只把 event1 标为已读；前端只移除 event1，强制 sync 校准后 event2 仍未读。
    releaseAck();
    await flushPromises();
    await flushPromises();
    await flushPromises();
    const ackCalls = requests.filter((item) => item.url.endsWith("/ack"));
    expect(ackCalls).toHaveLength(1);
    expect(ackCalls[0]?.body).toEqual({ account_id: 11, event_ids: [1] });
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("1");
    expect(document.body.textContent).toContain("1 条未读");
    expect(document.body.querySelectorAll(".tg-new-tag").length).toBe(1);
    // 强制 sync 的 status 请求发生在 ack 成功之后。
    const lastStatusIndex = requests.map((item) => item.url).lastIndexOf("/api/trade-guard/status?account_id=11");
    const ackIndex = requests.findIndex((item) => item.url.endsWith("/ack"));
    expect(lastStatusIndex).toBeGreaterThan(ackIndex);
    // 旧事件已被本地标为已读，不再显示“新”；新事件仍是未读。
    const eventNodes = Array.from(document.body.querySelectorAll(".tg-event"));
    const newEventNode = eventNodes.find((node) => node.textContent?.includes("ack 期间新到事件"));
    const oldEventNode = eventNodes.find((node) => node.textContent?.includes("本次已读事件"));
    expect(newEventNode?.querySelector(".tg-new-tag")).not.toBeNull();
    expect(oldEventNode?.querySelector(".tg-new-tag")).toBeNull();
    wrapper.unmount();
  });

  it("ack 成功触发的强制刷新会使旧的在途 status 响应失效，迟到旧数据不把已读重新标未读", async () => {
    const first = riskEvent(1, "交易保护：已读不应回退", { acknowledged: false });
    const wrapper = await mountBar({ status: statusFixture({ recent_risk_events: [first] }) });
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("1");
    await openPopover(wrapper);

    // 启动一个手动刷新：它在请求开始时快照旧 status（ack=false），被 gate 挂起。
    let releaseOldStatus!: () => void;
    statusGate = { accountId: 11, promise: new Promise<void>((resolve) => (releaseOldStatus = resolve)) };
    (document.body.querySelector('[data-testid="trade-guard-refresh"]') as HTMLElement).click();
    await flushPromises();
    expect(requests.filter((item) => item.url.startsWith("/api/trade-guard/status")).length).toBe(2);

    // ack 成功 → 更新服务端状态、移除 event1、触发 sync status（不等旧轮询）。
    (document.body.querySelector('[data-testid="trade-guard-ack"]') as HTMLElement).click();
    await flushPromises();
    await flushPromises();
    await flushPromises();
    expect(wrapper.find('[data-testid="trade-guard-badge"]').exists()).toBe(false);
    expect(requests.filter((item) => item.url.startsWith("/api/trade-guard/status")).length).toBe(3);

    // 迟到旧响应（ack=false）此时才返回：必须被序号丢弃，不能把未读/徽标加回来。
    releaseOldStatus();
    await flushPromises();
    await flushPromises();
    expect(wrapper.find('[data-testid="trade-guard-badge"]').exists()).toBe(false);
    expect(document.body.textContent).not.toContain("条未读");
    wrapper.unmount();
  });
});

describe("TradeGuardBar 控制", () => {
  it("暂停新开仓：原因必填；提交 account scope 后刷新状态", async () => {
    const wrapper = await mountBar();
    await openPopover(wrapper);
    (document.body.querySelector('[data-testid="trade-guard-pause-open"]') as HTMLElement).click();
    await flushPromises();
    expect(document.body.textContent).toContain("确认暂停新开仓");
    expect(document.body.textContent).toContain("平仓/减仓与撤单仍然允许");

    buttonByText("确认暂停新开仓").click();
    await flushPromises();
    expect(document.body.textContent).toContain("请填写操作原因");
    expect(requests.some((item) => item.url.endsWith("/control"))).toBe(false);

    guardSetInput('[data-testid="tg-control-reason"] textarea', "人工暂停开仓");
    await flushPromises();
    buttonByText("确认暂停新开仓").click();
    await flushPromises();
    await flushPromises();

    const controlCall = requests.find((item) => item.url.endsWith("/control"));
    expect(controlCall?.body).toEqual({ scope: "account", account_id: 11, mode: "SUSPEND_OPEN", reason: "人工暂停开仓" });
    expect(document.body.textContent).toContain("已对当前账号暂停新开仓");
    expect(wrapper.findComponent(TradeGuardControlModal).props("show")).toBe(false);
    expect(statusPayload.modes.effective).toBe("SUSPEND_OPEN");
    wrapper.unmount();
  });

  it("管理员全部暂停：确认文案写明保护单/不会自动平仓；可勾选全局，请求不带 account_id", async () => {
    const wrapper = await mountBar({ role: "admin" });
    await openPopover(wrapper);
    (document.body.querySelector('[data-testid="trade-guard-halt-all"]') as HTMLElement).click();
    await flushPromises();

    const impact = document.body.querySelector('[data-testid="tg-control-impact"]')?.textContent ?? "";
    expect(impact).toContain("保护单");
    expect(impact).toContain("不会自动平仓");
    expect(impact).toContain("平仓");
    expect(document.body.querySelector('[data-testid="tg-control-global"]')?.textContent).toContain("作用于全局");

    checkboxByText("作用于全局").click();
    await flushPromises();
    guardSetInput('[data-testid="tg-control-reason"] textarea', "全市场风控演练");
    await flushPromises();
    buttonByText("确认全部暂停").click();
    await flushPromises();
    await flushPromises();

    const controlCall = requests.find((item) => item.url.endsWith("/control"));
    expect(controlCall?.body).toEqual({ scope: "global", mode: "HALT_ALL", reason: "全市场风控演练" });
    expect(controlCall?.body).not.toHaveProperty("account_id");
    expect(document.body.textContent).toContain("已对全局全部暂停");
    wrapper.unmount();
  });

  it("普通用户控制弹窗不显示全局作用域选项", async () => {
    const wrapper = await mountBar({ role: "user" });
    await openPopover(wrapper);
    (document.body.querySelector('[data-testid="trade-guard-pause-open"]') as HTMLElement).click();
    await flushPromises();
    expect(document.body.querySelector('[data-testid="tg-control-global"]')).toBeNull();
    wrapper.unmount();
  });
});

describe("TradeGuardBar 设置与审批", () => {
  it("管理员可见程序化实盘确认字段；保存先 PUT config 再 PUT approval；成功后关闭并刷新", async () => {
    const wrapper = await mountBar({
      role: "admin",
      status: statusFixture({
        environment: "LIVE",
        approval: { required: true, programmatic_approved: false, reference: null },
      }),
    });
    await openPopover(wrapper);
    (document.body.querySelector('[data-testid="trade-guard-settings-open"]') as HTMLElement).click();
    await flushPromises();

    expect(document.body.textContent).toContain("程序化实盘确认（管理员）");
    expect(document.body.textContent).toContain("新开仓需要程序化实盘确认，未确认时仅阻断新开仓；平仓/减仓与撤单不受影响");
    const approved = document.body.querySelector('[data-testid="tg-approval-approved"]');
    expect(approved).not.toBeNull();
    const maxInput = document.body.querySelector('[data-testid="tg-config-max_order_lots"] input') as HTMLInputElement;
    expect(maxInput.value).toBe("1000");

    guardSetInput('[data-testid="tg-config-max_order_lots"] input', "1500");
    await flushPromises();
    checkboxByText("已确认程序化实盘").click();
    await flushPromises();
    const reference = document.body.querySelector('[data-testid="tg-approval-reference"] input') as HTMLInputElement;
    expect(reference.disabled).toBe(false);
    guardSetInput('[data-testid="tg-approval-reference"] input', "审批单-2026-01");
    await flushPromises();
    buttonByText("保存设置").click();
    await flushPromises();
    await flushPromises();
    await flushPromises();

    const configCall = requests.find((item) => item.url.endsWith("/config"));
    expect(configCall?.body).toMatchObject({ account_id: 11, config: { ...DEFAULT_TRADE_GUARD_CONFIG, max_order_lots: 1500 } });
    expect((configCall?.body?.config as { max_order_lots: number }).max_order_lots).toBe(1500);
    const approvalCall = requests.find((item) => item.url.endsWith("/approval"));
    expect(approvalCall?.body).toEqual({ account_id: 11, approved: true, reference: "审批单-2026-01" });
    // 审批在配置之后。
    expect(requests.findIndex((item) => item.url.endsWith("/approval"))).toBeGreaterThan(requests.findIndex((item) => item.url.endsWith("/config")));
    expect(document.body.textContent).toContain("交易保护设置已保存");
    expect(wrapper.findComponent(TradeGuardSettingsModal).props("show")).toBe(false);
    expect(statusPayload.approval.programmatic_approved).toBe(true);
    wrapper.unmount();
  });

  it("普通用户设置弹窗不显示管理员审批字段", async () => {
    const wrapper = await mountBar({ role: "user" });
    await openPopover(wrapper);
    (document.body.querySelector('[data-testid="trade-guard-settings-open"]') as HTMLElement).click();
    await flushPromises();
    expect(document.body.querySelector('[data-testid="trade-guard-settings-modal"]')).not.toBeNull();
    expect(document.body.querySelector('[data-testid="tg-approval-approved"]')).toBeNull();
    expect(document.body.textContent).not.toContain("程序化实盘确认（管理员）");
    wrapper.unmount();
  });
});

describe("TradeGuardBar 主动预警", () => {
  it("轮询发现新风险事件时 toast + 常驻徽标；按事件 id 去重不重复 toast", async () => {
    const oldEvent = riskEvent(1, "交易保护：旧提示");
    const newEvent = riskEvent(2, "交易保护：重复报单超限");
    const wrapper = await mountBar({ pollIntervalMs: 25, status: statusFixture({ recent_risk_events: [oldEvent] }) });
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("1");
    expect(document.body.textContent).not.toContain("交易保护提示：交易保护：旧提示");

    statusQueue = [
      statusFixture({ recent_risk_events: [oldEvent, newEvent] }),
      statusFixture({ recent_risk_events: [oldEvent, newEvent] }),
      statusFixture({ recent_risk_events: [oldEvent, newEvent] }),
    ];
    await new Promise((resolve) => setTimeout(resolve, 40));
    await flushPromises();
    await flushPromises();
    expect(wrapper.get('[data-testid="trade-guard-badge"]').text()).toBe("2");
    const firstText = document.body.textContent ?? "";
    expect(firstText).toContain("交易保护提示：交易保护：重复报单超限");
    expect((firstText.match(/交易保护提示/g) ?? []).length).toBe(1);

    await new Promise((resolve) => setTimeout(resolve, 40));
    await flushPromises();
    await flushPromises();
    const laterText = document.body.textContent ?? "";
    expect((laterText.match(/交易保护提示/g) ?? []).length).toBe(1);
    expect(laterText).not.toContain("交易保护提示：交易保护：旧提示");
    wrapper.unmount();
  });
});
