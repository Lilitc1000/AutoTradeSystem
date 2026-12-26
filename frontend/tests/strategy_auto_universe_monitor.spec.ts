/** 策略详情/实例监控 · 自动跟踪：
 *  头部摘要、规则只读跟踪条件、版本标签、监控只读跟踪名单卡（当前/待生效/仅平仓/已移出）、
 *  新建实例只读订阅区与无 subscriptions 载荷、自动/手动版本切换清理旧错误。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import StrategyDetailView from "../src/features/strategy/StrategyDetailView.vue";
import StrategyInstanceModal from "../src/features/strategy/components/StrategyInstanceModal.vue";
import { useAuthStore } from "../src/stores/auth";
import type { InstanceUniverseResponse, StrategyDetail, StrategyInstance, StrategyVersion } from "../src/api/strategies";
import { DEFAULT_ROLLING_POLICY, type RollingUniversePolicy } from "../src/lib/rollingUniverse";
import { createFetchStub, jsonResponse } from "./helpers/http";
import { ruUniverseFixture } from "./helpers/rolling_universe_fixtures";

vi.mock("vue-router", () => ({
  useRoute: () => ({ params: { strategyId: "strat-auto" } }),
  useRouter: () => ({ push: vi.fn() }),
}));
vi.mock("../src/features/strategy/components/CodeEditor.vue", () => ({
  default: { props: ["modelValue"], template: '<div data-testid="code-editor-stub" />' },
}));

const RU_MON_POLICY: RollingUniversePolicy = {
  ...DEFAULT_ROLLING_POLICY,
  eligibility_groups: ["RETAIL", "GATE_100K"],
};

const RU_MON_MANUAL_PLAN = {
  schema_version: 1,
  source: "form_generated" as const,
  universe: { mode: "symbols" as const, symbols: ["rb"] },
  timeframes: { execution: "1m", evaluation: ["15m"] },
  rules: [{ id: "main", name: "主规则", summary: "15m 上穿 MA20 开多", execution: { timeframe: "1m", mode: "next_open" as const } }],
};

const RU_MON_AUTO_PLAN = {
  schema_version: 1,
  source: "form_generated" as const,
  universe: RU_MON_POLICY,
  timeframes: { execution: "1m", evaluation: ["15m"] },
  rules: [{ id: "main", name: "主规则", summary: "15m 上穿 MA20 开多", execution: { timeframe: "1m", mode: "next_open" as const } }],
};

const RU_MON_RULES = [
  {
    id: "main",
    name: "主规则",
    summary: "15m 上穿 MA20 开多",
    enabled: true,
    execution: { timeframe: "1m", mode: "next_open" },
    evaluate_on: ["15m"],
    timeframes: ["15m"],
    symbols: null,
    actions: ["OPEN"],
    state_count: null,
    chain: null,
  },
];

const RU_MON_MANUAL_VERSION: StrategyVersion = {
  version: 1,
  kind: "IR",
  params: {},
  code: "",
  code_hash: null,
  params_schema: {},
  changelog: "初始手动版本",
  created_at: "2026-11-15T09:00:00",
  plan: RU_MON_MANUAL_PLAN,
  plan_schema_version: 1,
  plan_hash: "1111111111111111",
  plan_source: "form_generated",
  ir: { schema_version: 1, rules: [] },
  ir_schema_version: 1,
  compiled_hash: "2222222222222222",
  runnable: true,
  rules: RU_MON_RULES,
  rule_chain: ["主规则"],
  universe_mode: "symbols",
  universe_policy: null,
};

const RU_MON_AUTO_VERSION: StrategyVersion = {
  ...RU_MON_MANUAL_VERSION,
  version: 2,
  changelog: "切换为自动跟踪",
  created_at: "2026-12-20T09:00:00",
  plan: RU_MON_AUTO_PLAN,
  plan_hash: "3333333333333333",
  universe_mode: "auto_turnover",
  universe_policy: RU_MON_POLICY,
  policy_hash: "4444444444444444",
  dynamic_required_data: true,
};

const RU_MON_DETAIL: StrategyDetail = {
  id: 2,
  strategy_id: "strat-auto",
  name: "自动跟踪策略",
  type: "USER",
  owner_id: 1,
  owner_username: "e2e",
  universe: [],
  status: "ACTIVE",
  created_at: "2026-11-15T09:00:00",
  current_version: 2,
  kind: "IR",
  runnable: true,
  universe_mode: "auto_turnover",
  universe_policy: RU_MON_POLICY,
  policy_hash: "4444444444444444",
  dynamic_required_data: true,
  plan: RU_MON_AUTO_PLAN,
  plan_schema_version: 1,
  code: "",
  params_schema: {},
  plan_hash: "3333333333333333",
  plan_source: "form_generated",
  ir: { schema_version: 1, rules: [] },
  ir_schema_version: 1,
  compiled_hash: "2222222222222222",
  versions: [RU_MON_MANUAL_VERSION, RU_MON_AUTO_VERSION],
  rules: RU_MON_RULES,
  rule_chain: ["主规则"],
  risk_limits: { max_symbol_margin_pct: "0.30", max_total_margin_pct: "0.90" },
  risk_source: "version",
  risk_editable: true,
};

const RU_MON_AUTO_INSTANCE: StrategyInstance = {
  instance_id: "inst-auto",
  strategy_pk: 2,
  strategy_version_pk: 2,
  param_version: 2,
  account_id: null,
  execution_environment: null,
  bound_at: null,
  status: "RUNNING",
  subscriptions: [
    { symbol: "rb", interval: "15m" },
    { symbol: "hc", interval: "15m" },
  ],
  capital_slice: "1000000",
  slice_peak: "0",
  daily_pnl: "0",
  state: {},
  last_bar_ts: null,
  last_heartbeat_at: null,
  last_error: null,
  created_at: "2026-12-20T09:00:00",
  updated_at: "2026-12-26T09:00:00",
  universe_mode: "auto_turnover",
  universe_status: "ACTIVE",
};

const RU_MON_UNIVERSE: InstanceUniverseResponse = ruUniverseFixture(RU_MON_POLICY);

let ruMonDetail: StrategyDetail = RU_MON_DETAIL;
let ruMonInstances: StrategyInstance[] = [RU_MON_AUTO_INSTANCE];
let ruMonUniverse: InstanceUniverseResponse = RU_MON_UNIVERSE;
let ruMonUniverseCalls = 0;
let ruMonInstanceBodies: Record<string, unknown>[] = [];

const ruMonFetch = createFetchStub([
  ({ pathname, method, init }) => {
    if (pathname === "/api/accounts") return Promise.resolve(jsonResponse({ accounts: [] }));
    if (pathname === "/api/strategies/instances/inst-auto/universe") {
      ruMonUniverseCalls += 1;
      return Promise.resolve(jsonResponse(ruMonUniverse));
    }
    if (pathname === "/api/strategies/instances/inst-auto/resting-orders") {
      return Promise.resolve(jsonResponse({ items: [] }));
    }
    if (pathname === "/api/strategies/instances/inst-auto/events") {
      return Promise.resolve(jsonResponse({ items: [], has_more: false, next_seq: 0 }));
    }
    if (pathname === "/api/strategies/strat-auto/instances/inst-auto/state") {
      return Promise.resolve(jsonResponse({ instance_id: "inst-auto", symbols: {} }));
    }
    if (method === "POST" && pathname === "/api/strategies/strat-auto/instances") {
      ruMonInstanceBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      return Promise.resolve(jsonResponse({ ...RU_MON_AUTO_INSTANCE, instance_id: "inst-new" }));
    }
    if (pathname === "/api/strategies/instances" && method === "GET") {
      return Promise.resolve(jsonResponse({ instances: ruMonInstances }));
    }
    if (pathname === "/api/backtest/runs") return Promise.resolve(jsonResponse({ runs: [] }));
    if (pathname === "/api/strategies/strat-auto" && method === "GET") {
      return Promise.resolve(jsonResponse(ruMonDetail));
    }
    return undefined;
  },
]);

class RuMonResizeObserver {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

let ruMonWrappers: ReturnType<typeof mount>[] = [];

function ruMonByTestId<T extends HTMLElement = HTMLElement>(id: string): T | null {
  return document.querySelector<T>(`[data-testid="${id}"]`);
}

function ruMonBodyText(): string {
  return document.body.textContent ?? "";
}

async function ruMonWait(rounds = 5): Promise<void> {
  for (let index = 0; index < rounds; index += 1) await flushPromises();
}

function ruMonFindButton(name: string): HTMLButtonElement | undefined {
  return Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find((item) => (item.textContent ?? "").trim() === name);
}

function ruMonClickTab(name: string): void {
  const tab = Array.from(document.querySelectorAll<HTMLElement>(".n-tabs-tab")).find((item) => (item.textContent ?? "").trim() === name);
  if (!tab) throw new Error(`未找到 tab：${name}`);
  tab.click();
}

function ruMonMountDetail(): ReturnType<typeof mount> {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
  const wrapper = mount(
    {
      components: { StrategyDetailView, NMessageProvider },
      template: `<n-message-provider><StrategyDetailView /></n-message-provider>`,
    },
    { attachTo: document.body, global: { plugins: [pinia] } },
  );
  ruMonWrappers.push(wrapper);
  return wrapper;
}

function ruMonSetInput(element: HTMLInputElement | null, value: string): void {
  if (!element) throw new Error("未找到输入框");
  element.value = value;
  element.dispatchEvent(new Event("input", { bubbles: true }));
}

beforeEach(() => {
  ruMonDetail = RU_MON_DETAIL;
  ruMonInstances = [RU_MON_AUTO_INSTANCE];
  ruMonUniverse = RU_MON_UNIVERSE;
  ruMonUniverseCalls = 0;
  ruMonInstanceBodies = [];
  vi.stubGlobal("ResizeObserver", RuMonResizeObserver);
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
  Element.prototype.scrollTo = () => {};
  vi.stubGlobal("fetch", vi.fn(ruMonFetch));
});

afterEach(() => {
  for (const wrapper of ruMonWrappers) wrapper.unmount();
  ruMonWrappers = [];
  vi.unstubAllGlobals();
});

describe("策略详情 · 自动跟踪只读摘要", () => {
  it("头部摘要有实例名单状态时显示当前生效数；规则 Tab 展示冻结条件、权限提示与只读说明，版本卡带自动跟踪标签", async () => {
    ruMonMountDetail();
    await ruMonWait();

    expect(ruMonBodyText()).toContain("strat-auto · 自动跟踪 · 当前生效 2 个品种");
    expect(ruMonBodyText()).not.toContain("未绑定品种");

    const block = ruMonByTestId("strategy-auto-universe");
    expect(block).not.toBeNull();
    expect(block!.textContent).toContain("品种范围");
    expect(block!.textContent).toContain("自动跟踪");
    expect(block!.textContent).toContain("准入分组");
    expect(block!.textContent).toContain("散户可做、10 万门槛");
    expect(block!.textContent).toContain("最近 20 个交易日");
    expect(block!.textContent).toContain("≥ 20 亿元");
    expect(block!.textContent).toContain("评估与生效");
    expect(block!.textContent).toContain("每日收盘后评估，下一交易日开始生效（含夜盘；周五夜盘归下一交易日）。");
    expect(block!.textContent).toContain("跟踪条件随策略版本冻结，在此只读。");
    expect(ruMonByTestId("strategy-auto-gate-warning")?.textContent).toContain("自动跟踪只按行情数据筛选，不校验当前交易账号的交易权限。");
    expect(ruMonByTestId("strategy-auto-gate-warning")?.textContent).toContain("所选分组包含门槛品种，请先确认账号可以交易。");
    // 只读块内没有可编辑控件。
    expect(block!.querySelectorAll("input, textarea, button")).toHaveLength(0);

    expect(document.querySelectorAll('[data-testid="version-auto-tag"]')).toHaveLength(1);
    expect(ruMonByTestId("version-auto-tag")?.textContent).toContain("自动跟踪");
    expect(ruMonBodyText()).not.toContain("滚动池");
    expect(ruMonBodyText()).not.toContain("auto_turnover");
    expect(ruMonBodyText()).not.toContain("RETAIL");
  });

  it("纯散户组不显示门槛权限警示", async () => {
    const retailPolicy: RollingUniversePolicy = { ...RU_MON_POLICY, eligibility_groups: ["RETAIL"] };
    const retailAutoVersion: StrategyVersion = {
      ...RU_MON_AUTO_VERSION,
      plan: { ...RU_MON_AUTO_PLAN, universe: retailPolicy },
      universe_policy: retailPolicy,
    };
    ruMonDetail = {
      ...RU_MON_DETAIL,
      plan: { ...RU_MON_AUTO_PLAN, universe: retailPolicy },
      universe_policy: retailPolicy,
      versions: [RU_MON_MANUAL_VERSION, retailAutoVersion],
    };
    ruMonUniverse = { ...RU_MON_UNIVERSE, policy: retailPolicy };
    ruMonMountDetail();
    await ruMonWait();
    expect(ruMonByTestId("strategy-auto-universe")).not.toBeNull();
    expect(ruMonByTestId("strategy-auto-gate-warning")).toBeNull();
    expect(ruMonByTestId("strategy-auto-universe")?.textContent).not.toContain("所选分组包含门槛品种");
  });
});

describe("实例监控 · 自动跟踪只读跟踪名单", () => {
  it("实例行摘要替代原始订阅拼接；监控区渲染当前生效/待生效/仅平仓/已移出，并可手动刷新", async () => {
    ruMonMountDetail();
    await ruMonWait();
    ruMonClickTab("实例监控");
    await ruMonWait();

    const summary = ruMonByTestId("instance-universe-summary");
    expect(summary?.textContent).toBe("自动跟踪 · 当前 2 个品种");
    expect(summary?.textContent).not.toContain("@15m");

    const card = ruMonByTestId("instance-universe-card");
    expect(card).not.toBeNull();
    expect(card!.textContent).toContain("跟踪名单");
    expect(card!.textContent).toContain("当前生效名单");
    expect(card!.textContent).toContain("自 2026-12-29 起生效 · 数据截至 2026-12-25 收盘");
    expect(card!.textContent).toContain("更新于 14:02:11");
    expect(card!.textContent).toContain("当前 2 个品种");
    expect(ruMonByTestId("instance-universe-active-rb")?.textContent).toContain("生效中");
    expect(ruMonByTestId("instance-universe-active-rb")?.textContent).toContain("44.89");
    expect(ruMonByTestId("instance-universe-active-i")?.textContent).toContain("1,234.56");
    const exitOnlyGroup = ruMonByTestId("instance-universe-exit-only")?.textContent ?? "";
    expect(exitOnlyGroup).toContain("仅平仓");
    expect(exitOnlyGroup).toContain("退出中");
    expect(exitOnlyGroup).not.toContain("仅平仓（退出中）");
    expect(ruMonByTestId("instance-universe-exit-only-j")?.textContent).toContain("焦炭");
    expect(ruMonByTestId("instance-universe-pending")?.textContent).toContain("下一交易日生效（2026-12-30）");
    expect(ruMonByTestId("instance-universe-pending-entered")?.textContent).toContain("新纳入 1 个：hc");
    expect(ruMonByTestId("instance-universe-pending-removed")?.textContent).toContain("移出 1 个：j（移出后仅平仓）");

    const callsBefore = ruMonUniverseCalls;
    const refresh = ruMonByTestId<HTMLButtonElement>("instance-universe-refresh");
    expect(refresh).not.toBeNull();
    refresh!.click();
    await ruMonWait();
    expect(ruMonUniverseCalls).toBeGreaterThan(callsBefore);
    expect(ruMonByTestId("instance-universe-card")).not.toBeNull();
  });
});

describe("新建实例弹窗 · 自动跟踪版本", () => {
  it("自动版本只读展示跟踪条件/周期/当前生效名单与提示，提交只带版本与资金切片；切回手动版本恢复可编辑订阅并清理旧错误", async () => {
    const wrapper = ruMonMountDetail();
    await ruMonWait();

    const newButton = ruMonFindButton("新建实例");
    expect(newButton).toBeDefined();
    newButton!.click();
    await ruMonWait();

    expect(ruMonByTestId("instance-auto-subscription")).not.toBeNull();
    expect(ruMonByTestId("instance-subscription-0")).toBeNull();
    const autoScope = ruMonByTestId("instance-auto-subscription")!;
    expect(autoScope.textContent).toContain("自动跟踪（按生效名单自动维护）");
    expect(autoScope.textContent).toContain("散户可做、10 万门槛 · 最近 20 个交易日日均成交额 ≥ 20 亿元");
    expect(ruMonByTestId("instance-auto-cycle")?.textContent).toContain("评估 15m · 执行 1m");
    expect(ruMonByTestId("instance-auto-current-members")?.textContent).toBe("当前生效名单：2 个品种（自 2026-12-29 起生效）");
    expect(ruMonByTestId("instance-auto-hint")?.textContent).toContain("启动后按每日生效名单订阅；移出品种仅允许平仓，清仓且无未完成订单后自动释放订阅。");
    expect(ruMonByTestId("instance-auto-gate-warning")?.textContent).toContain("所选分组包含门槛品种，请先确认账号可以交易。");
    expect(ruMonBodyText()).not.toContain("订阅（品种 + 周期，来自执行计划）");

    const submit = ruMonByTestId<HTMLButtonElement>("instance-submit");
    expect(submit).not.toBeNull();
    submit!.click();
    await ruMonWait();

    expect(ruMonInstanceBodies).toHaveLength(1);
    expect(ruMonInstanceBodies[0]).toEqual({ version: 2, capital_slice: "1000000" });
    expect(ruMonInstanceBodies[0]).not.toHaveProperty("subscriptions");

    // 重新打开弹窗，切到手动版本 v1：恢复可编辑订阅；切回自动版本前先制造字段错误，再确认切换会清理旧错误。
    const reopen = ruMonFindButton("新建实例");
    expect(reopen).toBeDefined();
    reopen!.click();
    await ruMonWait();
    const modal = wrapper.findComponent(StrategyInstanceModal);
    expect(modal.exists()).toBe(true);

    modal.vm.$emit("update:version", 1);
    await ruMonWait();
    expect(ruMonByTestId("instance-auto-subscription")).toBeNull();
    expect(ruMonByTestId("instance-subscription-0")).not.toBeNull();
    expect(ruMonBodyText()).toContain("订阅（品种 + 周期，来自执行计划）");

    const capitalItem = Array.from(document.querySelectorAll<HTMLElement>(".n-form-item")).find((item) => (item.textContent ?? "").includes("资金切片"));
    const capitalInput = capitalItem?.querySelector<HTMLInputElement>("input");
    ruMonSetInput(capitalInput ?? null, "0");
    await flushPromises();
    ruMonByTestId<HTMLButtonElement>("instance-submit")!.click();
    await ruMonWait();
    expect(ruMonByTestId("instance-create-error")?.textContent).toContain("资金切片必须为正数");

    modal.vm.$emit("update:version", 2);
    await ruMonWait();
    expect(ruMonByTestId("instance-create-error")).toBeNull();
    expect(ruMonByTestId("instance-auto-subscription")).not.toBeNull();
    expect(ruMonByTestId("instance-subscription-0")).toBeNull();
  });
});
