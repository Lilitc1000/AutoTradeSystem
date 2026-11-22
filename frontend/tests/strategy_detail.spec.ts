/** B8-D 策略详情：规则只读链路 / 状态机表格 / 实例监控未声明 / 回测列表。 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import StrategyDetailView from "../src/views/StrategyDetailView.vue";
import { useAuthStore } from "../src/stores/auth";
import type { StrategyDetail, StrategyInstance } from "../src/api/strategies";

vi.mock("vue-router", () => ({
  useRoute: () => ({ params: { strategyId: "strat-ir" } }),
  useRouter: () => ({ push: vi.fn() }),
}));

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

const INSTANCE: StrategyInstance = {
  instance_id: "inst-1",
  strategy_pk: 1,
  strategy_version_pk: 1,
  param_version: 1,
  account_id: null,
  execution_environment: null,
  bound_at: null,
  status: "RUNNING",
  subscriptions: [{ symbol: "rb", interval: "15m" }],
  capital_slice: "1000000",
  slice_peak: "0",
  daily_pnl: "0",
  state: {},
  last_bar_ts: null,
  last_heartbeat_at: null,
  last_error: null,
  created_at: "2026-11-15T09:00:00",
  updated_at: "2026-11-15T10:00:00",
};

const IR_RULE = {
  id: "main",
  enabled: true,
  symbols: null,
  timeframes: ["15m"],
  evaluate_on: ["15m"],
  conditions: {
    op: "CMP",
    left: { kind: "BAR_FIELD", field: "close", tf: "15m", offset: 0 },
    cmp: "CROSS_OVER",
    right: { kind: "INDICATOR", name: "sma", params: { period: 20 }, tf: "15m", offset: 0 },
  },
  actions: [{ type: "OPEN", direction: "LONG", lots: "risk" }],
  execution: { mode: "next_open" },
  cooldown: { after_open_bars: 1, after_close_bars: 0, scope: "entry" },
  params: {},
  state_machine: {
    initial: "FLAT",
    states: {
      FLAT: {
        on: [
          {
            to: "stage_2",
            when: {
              op: "CMP",
              left: { kind: "BAR_FIELD", field: "close", tf: "15m" },
              cmp: "GT",
              right: { kind: "INDICATOR", name: "sma", params: { period: 20 }, tf: "15m" },
            },
            actions: [{ type: "SET_PHASE", value: "建仓" }],
          },
        ],
      },
      stage_2: {
        on: [
          {
            to: "FLAT",
            when: { op: "CMP", left: { kind: "POSITION", field: "quantity" }, cmp: "LTE", right: { kind: "CONST", value: "0" } },
            actions: [{ type: "SET_PHASE", value: "观察" }],
          },
        ],
      },
    },
  },
};

const DETAIL: StrategyDetail = {
  id: 1,
  strategy_id: "strat-ir",
  name: "IR 多阶段策略",
  type: "USER",
  universe: ["rb", "i"],
  status: "ACTIVE",
  created_at: "2026-11-15T09:00:00",
  current_version: 1,
  kind: "IR",
  runnable: true,
  plan_source: "form_generated",
  plan_schema_version: 1,
  plan_hash: "abcdef1234567890",
  compiled_hash: "1234567890abcdef",
  plan: {
    schema_version: 1,
    source: "form_generated",
    universe: { mode: "symbols", symbols: ["rb", "i"] },
    timeframes: { execution: "1m", evaluation: ["15m"] },
    rules: [{ id: "main", name: "主规则", summary: "15m 上穿 MA20 开多", execution: { timeframe: "1m", mode: "next_open" } }],
  },
  ir: { schema_version: 1, rules: [IR_RULE] },
  rules: [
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
      state_count: 2,
      chain: "15m 评估 → 1m 下一根开盘执行",
    },
  ],
  rule_chain: ["15m 评估 → 1m 下一根开盘执行"],
  code: "",
  params_schema: {},
  versions: [
    {
      version: 1,
      kind: "IR",
      params: {},
      code: "",
      code_hash: null,
      params_schema: {},
      changelog: "初始版本",
      created_at: "2026-11-15T09:00:00",
      runnable: true,
    },
  ],
  risk_limits: { max_symbol_margin_pct: "0.30", max_total_margin_pct: "0.90" },
  risk_source: "version",
  risk_editable: false,
};

const STATE = {
  instance_id: "inst-1",
  strategy_id: "strat-ir",
  schema_version: 1,
  status: "RUNNING",
  runtime_kind: "IR",
  plan_source: "form_generated",
  last_event_seq: 9,
  heartbeat_at: "2026-11-15T10:30:00+08:00",
  updated_at: "2026-11-15T10:30:00+08:00",
  source: "db",
  symbols: {
    rb: {
      ownership: null,
      position: null,
      data_gap: false,
      last_bars: { "15m": "2026-11-15T10:30:00+08:00" },
      rules: {
        main: {
          machine_state: null,
          phase: null,
          reason: null,
          error_state: "NORMAL",
          data_gap: false,
          last_bars: {},
          last_event_seq: 0,
          updated_at: "2026-11-15T10:30:00+08:00",
        },
      },
      declared: { "main.machine_state": false, "main.phase": false, "main.reason": false },
      updated_at: "2026-11-15T10:30:00+08:00",
    },
    i: {
      ownership: null,
      position: { contract: "i2601", direction: "LONG", quantity: "1", rule_id: "main" },
      data_gap: false,
      last_bars: { "15m": "2026-11-15T10:30:00+08:00" },
      rules: {
        main: {
          machine_state: "stage_2",
          phase: "建仓",
          reason: "cross_over",
          error_state: "NORMAL",
          data_gap: false,
          last_bars: {},
          last_event_seq: 9,
          updated_at: "2026-11-15T10:31:00+08:00",
        },
      },
      declared: {},
      updated_at: "2026-11-15T10:31:00+08:00",
    },
  },
};

const RUNS = {
  runs: [
    { run_id: "run-ir", owner_id: 1, strategy_id: "strat-ir", strategy_name: "IR 多阶段策略", param_version: 1, universe: ["rb"], interval_minutes: 1, status: "SUCCEEDED", progress: 100, retry_count: 0, error: null, created_at: "2026-11-15T09:00:00", start_date: null, end_date: null, started_at: null, finished_at: null },
    { run_id: "run-other", owner_id: 1, strategy_id: "strat-other", strategy_name: "其他策略", param_version: 1, universe: ["rb"], interval_minutes: 1, status: "SUCCEEDED", progress: 100, retry_count: 0, error: null, created_at: "2026-11-15T09:00:00", start_date: null, end_date: null, started_at: null, finished_at: null },
  ],
};

let currentDetail: StrategyDetail = DETAIL;
let currentInstances: StrategyInstance[] = [INSTANCE];
const versionBodies: Record<string, unknown>[] = [];
const instanceBodies: Record<string, unknown>[] = [];
let stopCalls = 0;

function fetchStub(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = String(input);
  const method = init?.method ?? "GET";
  if (url.includes("/api/accounts")) return Promise.resolve(jsonResponse({ accounts: [] }));
  if (/\/api\/strategies\/strat-ir\/instances\/inst-1\/state/.test(url)) {
    return Promise.resolve(jsonResponse(STATE));
  }
  if (method === "POST" && /\/api\/strategies\/instances\/[^/]+\/stop$/.test(url)) {
    stopCalls += 1;
    return Promise.resolve(jsonResponse(INSTANCE));
  }
  if (method === "POST" && /\/api\/strategies\/strat-ir\/stop$/.test(url)) {
    stopCalls += 1;
    return Promise.resolve(jsonResponse({ ok: true, results: [], failed: [] }));
  }
  if (url.includes("/api/strategies/instances/")) {
    return Promise.resolve(jsonResponse({ items: [], has_more: false, next_seq: 0 }));
  }
  if (method === "POST" && url.includes("/api/strategies/strat-ir/instances")) {
    instanceBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
    return Promise.resolve(jsonResponse({ ...INSTANCE, instance_id: "inst-new" }));
  }
  if (url.includes("/api/strategies/instances")) {
    return Promise.resolve(jsonResponse({ instances: currentInstances }));
  }
  if (url.includes("/api/backtest/runs")) return Promise.resolve(jsonResponse(RUNS));
  if (url.includes("/api/strategies/strat-ir/versions") && method === "POST") {
    versionBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
    return Promise.resolve(jsonResponse(currentDetail));
  }
  if (url.includes("/api/strategies/strat-ir")) return Promise.resolve(jsonResponse(currentDetail));
  if (method === "GET" && url.includes("/api/strategies")) {
    return Promise.resolve(jsonResponse({ strategies: [] }));
  }
  return Promise.resolve(jsonResponse({}));
}

let wrappers: ReturnType<typeof mount>[] = [];

function mountDetail() {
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
  wrappers.push(wrapper);
  return wrapper;
}

function text(): string {
  return document.body.textContent ?? "";
}

function clickTab(name: string) {
  const tab = Array.from(document.querySelectorAll<HTMLElement>(".n-tabs-tab")).find((item) =>
    (item.textContent ?? "").trim() === name,
  );
  if (!tab) throw new Error(`未找到 tab：${name}`);
  tab.click();
}

function clickButton(name: string) {
  const button = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
    (item) => (item.textContent ?? "").trim() === name,
  );
  if (!button) throw new Error(`未找到按钮：${name}`);
  button.click();
}

function editableDetail(overrides: Partial<StrategyDetail>): StrategyDetail {
  return { ...DETAIL, risk_editable: true, ...overrides };
}

const CODE_SOURCE = [
  "from futures_trading.strategy_sdk import Strategy, Context, Bar",
  "",
  "class MainRule(Strategy):",
  "    def on_bar(self, ctx: Context, bar: Bar) -> None:",
  "        ctx.set_phase(\"观察\")",
].join("\n");

beforeEach(() => {
  currentDetail = DETAIL;
  currentInstances = [INSTANCE];
  versionBodies.length = 0;
  instanceBodies.length = 0;
  stopCalls = 0;
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("策略详情（B8-D）", () => {
  it("规则 tab：只读链路、条件自然语言与状态机表格", async () => {
    mountDetail();
    await flushPromises();
    await flushPromises();

    expect(text()).toContain("IR 规则");
    expect(text()).toContain("执行链路（只读）");
    expect(text()).toContain("15m 评估 → 1m 下一根开盘执行");
    expect(text()).toContain("收盘价 上穿 MA20");
    expect(text()).toContain("状态 × 转移（表格，无画布）");
    expect(text()).toContain("开多（按风险）");
    expect(text()).toContain("冷却 开仓后 1 根 / 平仓后 0 根（开仓）");
    // P-31：规则摘要 actions 只有类型，必须回查 IR 的 lots，不能显示 undefined。
    const ruleCard = document.querySelector<HTMLElement>('[data-testid="rule-card-main"]');
    expect(ruleCard).not.toBeNull();
    expect(ruleCard!.textContent).toContain("动作 开多（按风险）");
    expect(ruleCard!.textContent).not.toContain("undefined");
  });

  it("实例监控 tab：每品种独立阶段，未声明不伪造，持仓显示", async () => {
    mountDetail();
    await flushPromises();
    await flushPromises();
    clickTab("实例监控");
    await flushPromises();
    await flushPromises();

    expect(text()).toContain("行粒度 = 账号 + 品种 + 规则");
    expect(text()).toContain("未声明");
    expect(text()).toContain("空仓");
    expect(text()).toContain("建仓");
    expect(text()).toContain("多 1 手 · i2601");
    expect(text()).toContain("执行时点：1m 下一根开盘执行（next_open）");
  });

  it("新建实例：按 PLAN universe × 评估周期结构化预填，提交数组订阅", async () => {
    currentInstances = [];
    currentDetail = editableDetail({});
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("新建实例");
    await flushPromises();

    const rows = document.querySelectorAll(".subscription-row");
    expect(rows).toHaveLength(2); // rb + i × 15m

    clickButton("创建实例");
    await flushPromises();

    expect(instanceBodies).toHaveLength(1);
    expect(instanceBodies[0].subscriptions).toEqual([
      { symbol: "rb", interval: "15m" },
      { symbol: "i", interval: "15m" },
    ]);
  });

  it("停止全部实例必须先确认，并写明不自动平仓", async () => {
    currentInstances = [INSTANCE];
    currentDetail = DETAIL;
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("停止全部实例");
    await flushPromises();

    const dialog = document.querySelector('[data-testid="confirm-dialog"]');
    expect(dialog?.textContent).toContain("不会自动平仓");
    expect(stopCalls).toBe(0);

    const accept = document.querySelector<HTMLButtonElement>('[data-testid="confirm-accept"]');
    accept!.click();
    await flushPromises();
    await flushPromises();

    expect(stopCalls).toBe(1);
  });

  it("IR 保存新版本：mode=IR + plan + ir，不再发旧 code 字符串", async () => {
    currentInstances = [];
    currentDetail = editableDetail({});
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("保存新版本");
    await flushPromises();

    expect(versionBodies).toHaveLength(1);
    const body = versionBodies[0];
    expect(body.mode).toBe("IR");
    expect(body.plan).toMatchObject({ schema_version: 1, source: "form_generated" });
    expect(body.ir).toMatchObject({ schema_version: 1 });
    expect(body).not.toHaveProperty("code");
    expect(body).not.toHaveProperty("source_code");
  });

  it("CODE 保存新版本：mode=CODE + source_code + code.entrypoints", async () => {
    currentInstances = [];
    currentDetail = editableDetail({
      kind: "CODE",
      plan_source: "custom_code",
      code: CODE_SOURCE,
      ir: null,
      plan: {
        schema_version: 1,
        source: "custom_code",
        universe: { mode: "symbols", symbols: ["rb"] },
        timeframes: { execution: "1m", evaluation: ["15m"] },
        rules: [
          { id: "main", name: "主规则", summary: "主规则", execution: { timeframe: "1m", mode: "next_open" } },
        ],
      },
      versions: [
        {
          version: 1,
          kind: "CODE",
          params: {},
          code: CODE_SOURCE,
          code_hash: "abcdef1234567890",
          params_schema: {},
          changelog: "初始版本",
          created_at: "2026-11-15T09:00:00",
          plan_source: "custom_code",
          code_entrypoints: { main: "MainRule" },
          runnable: true,
        },
      ],
    });
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("保存新版本");
    await flushPromises();

    expect(versionBodies).toHaveLength(1);
    const body = versionBodies[0];
    expect(body.mode).toBe("CODE");
    expect(body.source_code).toBe(CODE_SOURCE);
    expect(body.code).toEqual({ entrypoints: { main: "MainRule" } });
    expect(body.plan).toMatchObject({ source: "custom_code" });
    expect(body).not.toHaveProperty("ir");
  });

  it("CODE 源码入口数与 PLAN 规则不一致时阻断保存并提示中文原因", async () => {
    currentInstances = [];
    currentDetail = editableDetail({
      kind: "CODE",
      plan_source: "custom_code",
      code: CODE_SOURCE,
      ir: null,
      plan: {
        schema_version: 1,
        source: "custom_code",
        universe: { mode: "symbols", symbols: ["rb"] },
        timeframes: { execution: "1m", evaluation: ["15m"] },
        rules: [
          { id: "main", name: "主规则", summary: "主规则", execution: { timeframe: "1m", mode: "next_open" } },
          { id: "sub", name: "子规则", summary: "子规则", execution: { timeframe: "1m", mode: "next_open" } },
        ],
      },
      versions: [
        {
          version: 1,
          kind: "CODE",
          params: {},
          code: CODE_SOURCE,
          code_hash: "abcdef1234567890",
          params_schema: {},
          changelog: "初始版本",
          created_at: "2026-11-15T09:00:00",
          plan_source: "custom_code",
          code_entrypoints: { main: "MainRule" },
          runnable: true,
        },
      ],
    });
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("保存新版本");
    await flushPromises();

    expect(versionBodies).toHaveLength(0);
    expect(text()).toContain("缺少可用的代码入口映射");
  });

  it("回测 tab：只列该策略的回测记录", async () => {
    mountDetail();
    await flushPromises();
    await flushPromises();
    clickTab("回测");
    await flushPromises();
    await flushPromises();

    const rows = document.querySelectorAll(".backtest-row");
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain("IR 多阶段策略");
    expect(rows[0].textContent).toContain("已完成");
    expect(text()).not.toContain("其他策略");
  });
});
