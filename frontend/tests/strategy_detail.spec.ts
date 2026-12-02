/** B8-D 策略详情：规则只读链路 / 状态机表格 / 实例监控未声明 / 回测列表；
 *  R-01/R-03：源码与历史预览统一 CodeMirror、参数四类结构化、字段级内联错误。 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import StrategyDetailView from "../src/views/StrategyDetailView.vue";
import StrategyParamForm from "../src/components/StrategyParamForm.vue";
import { useAuthStore } from "../src/stores/auth";
import type { StrategyDetail, StrategyInstance } from "../src/api/strategies";

// CodeMirror 依赖真实布局，jsdom 单测用桩；真实 .cm-editor 由 E2E 验证。
vi.mock("../src/components/CodeEditor.vue", () => ({
  default: {
    name: "CodeEditorStub",
    props: {
      modelValue: { type: String, default: "" },
      readonly: { type: Boolean, default: false },
      height: { type: String, default: "" },
      testId: { type: String, default: "code-editor" },
    },
    emits: ["update:modelValue"],
    template:
      '<div data-code-editor-stub :data-testid="testId" :data-readonly="readonly ? \'true\' : \'false\'">{{ modelValue }}</div>',
  },
}));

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
let accountsResponse: Record<string, unknown>[] = [];
let versionResponse: Response | null = null;
let startResponse: Response | null = null;
const versionBodies: Record<string, unknown>[] = [];
const instanceBodies: Record<string, unknown>[] = [];
const dryRunBodies: Record<string, unknown>[] = [];
let dryRunHandler:
  | ((body: Record<string, unknown>, init?: RequestInit) => Promise<Response>)
  | null = null;
let stopCalls = 0;
let startCalls = 0;

const DRY_RUN_PASS = {
  ok: true,
  verdict: "PASS",
  code: null,
  message: "",
  layers: {
    static: { ok: true, duration_ms: 5, warnings: [] },
    sandbox: { ok: true, worker_started: true, empty_run_ok: true, duration_ms: 120 },
    simulation: {
      ok: true,
      bars: 48,
      symbols: ["rb"],
      timeframes: ["15m", "1m"],
      intents: 1,
      fills: 1,
      rejected: 0,
      duration_ms: 200,
    },
  },
  actions: [
    {
      symbol: "rb",
      rule_id: "main",
      action: "OPEN",
      direction: "LONG",
      quantity: "1",
      status: "EXECUTED",
      reason: "breakout",
      intent_key: "intent-1",
    },
  ],
  logs: [{ level: "INFO", message: "样例模拟完成" }],
  errors: [],
  duration_ms: 330,
  sample: {
    profile: "default",
    simulated: true,
    symbols: ["rb"],
    timeframes: ["15m", "1m"],
    contracts: ["rb2601"],
    bars: 48,
  },
};

const DRY_RUN_FAIL = {
  detail: {
    code: "STRATEGY_DRY_RUN_FAILED",
    message: "静态检查未通过：策略缺少入口类",
    context: {
      verdict: "FAIL",
      layer: "static",
      layers: { static: { ok: false, duration_ms: 3, warnings: [] } },
      actions: [],
      logs: [{ level: "ERROR", message: "入口类缺失" }],
      errors: [{ layer: "static", code: "CODE_INVALID", message: "未找到入口类 MainRule" }],
      duration_ms: 3,
      sample: null,
    },
  },
};

function errorResponse(body: unknown, status = 422): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function fetchStub(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = String(input);
  const method = init?.method ?? "GET";
  if (url.includes("/api/accounts")) return Promise.resolve(jsonResponse({ accounts: accountsResponse }));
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
  if (method === "POST" && /\/api\/strategies\/strat-ir\/start$/.test(url)) {
    startCalls += 1;
    return Promise.resolve(
      startResponse ?? jsonResponse({ ok: true, results: [], failed: [] }),
    );
  }
  if (method === "POST" && url.includes("/api/strategies/dry-run")) {
    const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
    dryRunBodies.push(body);
    if (dryRunHandler) return dryRunHandler(body, init);
    return Promise.resolve(jsonResponse(DRY_RUN_PASS));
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
    return Promise.resolve(versionResponse ?? jsonResponse(currentDetail));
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
  const button = findButton(name);
  if (!button) throw new Error(`未找到按钮：${name}`);
  button.click();
}

function findButton(name: string): HTMLButtonElement | undefined {
  return Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
    (item) => (item.textContent ?? "").trim() === name,
  );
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

/** R-03 四类参数：int/float/bool/enum/string（number 归一为 int/float）。 */
const PARAM_SCHEMA: Record<string, unknown> = {
  fast_window: { type: "int", label: "快线周期", default: 10, min: 2, max: 60 },
  ratio: { type: "float", label: "仓位比例", default: 0.5, min: 0, max: 1 },
  enabled: { type: "boolean", label: "启用过滤", default: true },
  mode: { type: "enum", label: "模式", default: "trend", options: ["trend", "range"] },
  note: { type: "string", label: "备注", default: "x" },
};
const PARAM_VALUES: Record<string, unknown> = {
  fast_window: 10,
  ratio: 0.5,
  enabled: true,
  mode: "trend",
  note: "x",
};

function codeDetailWithParams(overrides: Partial<StrategyDetail> = {}): StrategyDetail {
  return editableDetail({
    kind: "CODE",
    plan_source: "custom_code",
    code: CODE_SOURCE,
    params_schema: PARAM_SCHEMA,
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
        params: PARAM_VALUES,
        code: CODE_SOURCE,
        code_hash: "abcdef1234567890",
        params_schema: PARAM_SCHEMA,
        changelog: "初始版本",
        created_at: "2026-11-15T09:00:00",
        plan_source: "custom_code",
        code_entrypoints: { main: "MainRule" },
        runnable: true,
      },
    ],
    ...overrides,
  });
}

beforeEach(() => {
  currentDetail = DETAIL;
  currentInstances = [INSTANCE];
  accountsResponse = [];
  versionResponse = null;
  startResponse = null;
  dryRunHandler = null;
  versionBodies.length = 0;
  instanceBodies.length = 0;
  dryRunBodies.length = 0;
  stopCalls = 0;
  startCalls = 0;
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  vi.useRealTimers();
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

    // 运行中状态：保存只能作为次要操作，停止实例是唯一主操作。
    expect(findButton("保存新版本")?.classList.contains("n-button--primary-type")).toBe(false);
    expect(findButton("停止全部实例")).not.toBeUndefined();
    expect(findButton("启动全部实例")).toBeUndefined();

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

  it("源码与历史预览统一使用 CodeEditor，不再有源码 textarea", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickTab("源码");
    await flushPromises();
    const editor = document.querySelector<HTMLElement>('[data-testid="strategy-code"]');
    expect(editor).not.toBeNull();
    expect(editor!.getAttribute("data-code-editor-stub")).not.toBeNull();
    expect(editor!.getAttribute("data-readonly")).toBe("false");
    expect(document.querySelectorAll("textarea").length).toBe(0);

    const preview = document.querySelector<HTMLButtonElement>('[data-testid="version-code-preview"]');
    preview!.click();
    await flushPromises();
    const previewEditor = document.querySelector<HTMLElement>('[data-testid="version-code-content"]');
    expect(previewEditor).not.toBeNull();
    expect(previewEditor!.getAttribute("data-readonly")).toBe("true");
    // 历史预览复用版本源码快照（语义与旧 textarea 一致）。
    expect(previewEditor!.textContent).toContain("class MainRule");
  });

  it("运行中实例出现后源码编辑器动态只读，参数控件同步禁用", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickTab("源码");
    await flushPromises();
    const readFlag = () =>
      document
        .querySelector<HTMLElement>('[data-testid="strategy-code"]')!
        .getAttribute("data-readonly");
    expect(readFlag()).toBe("false");

    currentInstances = [INSTANCE];
    currentDetail = codeDetailWithParams({ risk_editable: false });
    clickButton("刷新");
    await flushPromises();
    await flushPromises();
    expect(readFlag()).toBe("true");

    clickTab("参数");
    await flushPromises();
    const paramInput = document.querySelector<HTMLInputElement>(
      '[data-testid="param-field-fast_window"] input',
    );
    expect(paramInput?.disabled).toBe(true);
  });

  it("参数 tab：四类结构化控件、显示 label、不显示内部 key", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickTab("参数");
    await flushPromises();

    const form = document.querySelector<HTMLElement>('[data-testid="strategy-param-form"]');
    expect(form).not.toBeNull();
    const text = form!.textContent ?? "";
    expect(text).toContain("快线周期");
    expect(text).toContain("仓位比例");
    expect(text).toContain("启用过滤");
    expect(text).toContain("模式");
    expect(text).toContain("备注");
    expect(text).not.toContain("fast_window");
    expect(text).not.toContain("ratio");
    expect(text).not.toContain("enabled");
    expect(text).not.toContain("mode");
    expect(text).not.toContain("note");

    expect(document.querySelectorAll('[data-control="int"]').length).toBe(1);
    expect(document.querySelectorAll('[data-control="float"]').length).toBe(1);
    expect(document.querySelectorAll('[data-control="bool"]').length).toBe(1);
    expect(document.querySelectorAll('[data-control="enum"]').length).toBe(1);
    expect(document.querySelectorAll('[data-control="string"]').length).toBe(1);
    expect(form!.querySelectorAll("textarea").length).toBe(0);
  });

  it("参数非法值在字段内联中文错误，并在保存前阻断", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    const wrapper = mountDetail();
    await flushPromises();
    await flushPromises();

    clickTab("参数");
    await flushPromises();

    const formVm = wrapper.findComponent(StrategyParamForm).vm as unknown as {
      $emit: (event: string, ...args: unknown[]) => void;
    };
    formVm.$emit("change", "fast_window", 1);
    await flushPromises();

    const field = document.querySelector<HTMLElement>('[data-testid="param-field-fast_window"]');
    const formItem = field?.closest(".n-form-item");
    expect(formItem?.textContent ?? "").toContain("不能小于 2");

    clickButton("保存新版本");
    await flushPromises();
    expect(versionBodies).toHaveLength(0);
    expect(text()).toContain("不能小于 2");
  });

  it("保存 CODE 新版本时 params/params_schema 为结构化对象，非 JSON 字符串", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("保存新版本");
    await flushPromises();

    expect(versionBodies).toHaveLength(1);
    const body = versionBodies[0];
    expect(body.mode).toBe("CODE");
    expect(typeof body.params).toBe("object");
    expect(typeof body.params_schema).toBe("object");
    expect(body.params).toMatchObject({ fast_window: 10, ratio: 0.5, enabled: true, mode: "trend" });
    expect(body.params_schema).toMatchObject({
      fast_window: { type: "int", label: "快线周期", min: 2, max: 60 },
    });
    expect(typeof body.params_schema).not.toBe("string");
  });

  it("运行检查：用编辑中的草稿发起 /dry-run 并展示分层结果", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("运行检查");
    await flushPromises();
    await flushPromises();

    expect(dryRunBodies).toHaveLength(1);
    const body = dryRunBodies[0];
    // 与保存 payload 同源：草稿二选一，不带 strategy_id/version。
    expect(body.strategy_id).toBeUndefined();
    expect(body.version).toBeUndefined();
    expect(body.mode).toBe("CODE");
    expect(body.source_code).toBe(CODE_SOURCE);
    expect(body.code).toEqual({ entrypoints: { main: "MainRule" } });
    expect(typeof body.params).toBe("object");
    expect(typeof body.params_schema).toBe("object");
    expect(body.sample_profile).toBe("default");
    expect(body.plan).toMatchObject({ source: "custom_code" });

    const panel = document.querySelector<HTMLElement>('[data-testid="run-check-panel"]');
    expect(panel?.textContent).toContain("检查通过");
    expect(panel?.textContent).toContain("静态检查");
    expect(panel?.textContent).toContain("沙箱启动");
    expect(panel?.textContent).toContain("样例模拟");
    expect(panel?.textContent).toContain("样例：rb · 15m / 1m · 48 根");
    expect(panel?.textContent).toContain("开仓 多");
    expect(panel?.textContent).toContain("已模拟成交");
    expect(panel?.textContent).toContain("运行检查通过");
  });

  it("IR 运行检查：草稿带 PLAN+IR，不带源码", async () => {
    currentInstances = [];
    currentDetail = editableDetail({});
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("运行检查");
    await flushPromises();
    await flushPromises();

    expect(dryRunBodies).toHaveLength(1);
    const body = dryRunBodies[0];
    expect(body.mode).toBe("IR");
    expect(body.plan).toMatchObject({ schema_version: 1, source: "form_generated" });
    expect(body.ir).toMatchObject({ schema_version: 1 });
    expect(body.source_code).toBeUndefined();
    expect(body.code).toBeUndefined();
    expect(body.sample_profile).toBe("default");
  });

  it("运行检查失败：展示后端中文错误与分层明细，不回显 API 原文", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    dryRunHandler = () => Promise.resolve(errorResponse(DRY_RUN_FAIL));
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("运行检查");
    await flushPromises();
    await flushPromises();

    const panel = document.querySelector<HTMLElement>('[data-testid="run-check-panel"]');
    expect(panel?.textContent).toContain("检查未通过");
    expect(panel?.textContent).toContain("未找到入口类 MainRule");
    expect(panel?.textContent).toContain("静态检查");
    expect(panel?.textContent).toContain("按上方错误修正策略");
    expect(document.body.textContent ?? "").not.toContain("API /api");
  });

  it("运行检查超时：给出中文提示并恢复按钮，不白屏", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    mountDetail();
    await flushPromises();
    await flushPromises();

    vi.useFakeTimers();
    dryRunHandler = (_body, init) =>
      new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () =>
          reject(new DOMException("aborted", "AbortError")),
        );
      });

    clickButton("运行检查");
    await vi.advanceTimersByTimeAsync(60_000);
    await vi.advanceTimersByTimeAsync(0);

    const panel = document.querySelector<HTMLElement>('[data-testid="run-check-panel"]');
    expect(panel?.textContent).toContain("运行检查超时");
    const runButton = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
      (item) => (item.textContent ?? "").trim() === "运行检查",
    );
    expect(runButton?.disabled).toBe(false);
  });

  it("运行检查可取消，且请求中不会重复提交", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    mountDetail();
    await flushPromises();
    await flushPromises();

    dryRunHandler = (_body, init) =>
      new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () =>
          reject(new DOMException("aborted", "AbortError")),
        );
      });

    clickButton("运行检查");
    await flushPromises();

    const runButton = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).find(
      (item) => (item.textContent ?? "").trim() === "运行检查",
    );
    expect(runButton?.disabled).toBe(true);
    // 再次点击（按钮已禁用）不得发起第二个请求。
    clickButton("运行检查");
    await flushPromises();
    expect(dryRunBodies).toHaveLength(1);

    clickButton("取消检查");
    await flushPromises();
    await flushPromises();

    const panel = document.querySelector<HTMLElement>('[data-testid="run-check-panel"]');
    expect(panel?.textContent).toContain("已取消本次运行检查");
    expect(runButton?.disabled).toBe(false);
  });

  it("版本切换：在途运行检查的旧响应不得覆盖新版本", async () => {
    const v2 = {
      version: 2,
      kind: "IR" as const,
      params: {},
      code: "",
      code_hash: null,
      params_schema: {},
      changelog: "第二版",
      created_at: "2026-11-16T09:00:00",
      plan_source: "form_generated" as const,
      plan: DETAIL.plan,
      ir: DETAIL.ir,
      runnable: true,
    };
    currentInstances = [];
    currentDetail = editableDetail({
      versions: [...DETAIL.versions, { ...v2, version: 2 }],
    });
    let resolveDryRun!: (response: Response) => void;
    dryRunHandler = () =>
      new Promise<Response>((resolve) => {
        resolveDryRun = resolve;
      });
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("运行检查");
    await flushPromises();
    expect(dryRunBodies).toHaveLength(1);

    // 在途期间切到 v2：旧请求的响应晚到，必须被代次丢弃。
    const versionRows = Array.from(
      document.querySelectorAll<HTMLElement>('[data-testid="version-row"]'),
    );
    const v2Row = versionRows.find((row) => (row.textContent ?? "").includes("v2"));
    expect(v2Row).not.toBeUndefined();
    v2Row!.click();
    await flushPromises();

    resolveDryRun(jsonResponse(DRY_RUN_PASS));
    await flushPromises();
    await flushPromises();

    const panel = document.querySelector<HTMLElement>('[data-testid="run-check-panel"]');
    expect(panel?.textContent).toContain("尚未运行检查");
    expect(panel?.textContent).not.toContain("检查通过");
    expect(panel?.textContent).not.toContain("运行检查通过");
  });

  it("详情刷新：在途运行检查的旧响应不得回填刷新后的页面", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    let resolveDryRun!: (response: Response) => void;
    dryRunHandler = () =>
      new Promise<Response>((resolve) => {
        resolveDryRun = resolve;
      });
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("运行检查");
    await flushPromises();
    expect(dryRunBodies).toHaveLength(1);

    clickButton("刷新");
    await flushPromises();
    await flushPromises();

    resolveDryRun(jsonResponse(DRY_RUN_PASS));
    await flushPromises();
    await flushPromises();

    const panel = document.querySelector<HTMLElement>('[data-testid="run-check-panel"]');
    expect(panel?.textContent).toContain("尚未运行检查");
    expect(panel?.textContent).not.toContain("检查通过");
  });

  it("保存被 dry-run 门禁拒绝：展示检查明细与中文摘要，不回显 API 原文", async () => {
    currentInstances = [];
    currentDetail = codeDetailWithParams();
    versionResponse = errorResponse(DRY_RUN_FAIL);
    mountDetail();
    await flushPromises();
    await flushPromises();

    clickButton("保存新版本");
    await flushPromises();
    await flushPromises();

    expect(versionBodies).toHaveLength(1);
    const panel = document.querySelector<HTMLElement>('[data-testid="run-check-panel"]');
    expect(panel?.textContent).toContain("检查未通过");
    expect(panel?.textContent).toContain("请先修正以下问题");
    expect(panel?.textContent).toContain("未找到入口类 MainRule");
    expect(panel?.textContent).toContain("入口类与 PLAN");
    expect(
      document.querySelector('[data-testid="run-check-errors"]')?.classList.contains("n-alert"),
    ).toBe(true);
    expect(document.body.textContent ?? "").toContain("运行检查未通过");
    expect(document.body.textContent ?? "").not.toContain("API /api");
    // 无实例状态：保存为次要操作，不出现启动/停止主按钮。
    expect(findButton("保存新版本")?.classList.contains("n-button--primary-type")).toBe(false);
    expect(findButton("启动全部实例")).toBeUndefined();
    expect(findButton("停止全部实例")).toBeUndefined();
  });

  it("启动被 dry-run 门禁拒绝：错误条与运行检查面板显示可读原因", async () => {
    currentInstances = [{ ...INSTANCE, status: "STOPPED", account_id: 1 }];
    currentDetail = editableDetail({
      instance_summary: { total: 1, running: 0, mixed: false, status: "stopped" },
    });
    accountsResponse = [{ id: 1, owner_id: 1, name: "E2E 模拟账号", is_active: true }];
    startResponse = errorResponse(
      {
        detail: {
          code: "STRATEGY_DRY_RUN_UNAVAILABLE",
          message: "validation worker 未启动",
          context: {
            verdict: "FAIL",
            layers: null,
            actions: null,
            logs: null,
            errors: null,
            duration_ms: null,
            sample: null,
          },
        },
      },
      503,
    );
    mountDetail();
    await flushPromises();
    await flushPromises();

    // 停止状态：启动实例是唯一 primary 主操作，保存为次要操作。
    expect(findButton("保存新版本")?.classList.contains("n-button--primary-type")).toBe(false);
    expect(findButton("启动全部实例")?.classList.contains("n-button--primary-type")).toBe(true);
    expect(findButton("停止全部实例")).toBeUndefined();

    clickButton("启动全部实例");
    await flushPromises();
    await flushPromises();

    expect(startCalls).toBe(1);
    expect(document.body.textContent ?? "").toContain("运行检查服务不可用");
    expect(document.body.textContent ?? "").toContain("本次操作已安全拒绝");
    expect(document.body.textContent ?? "").not.toContain("API /api");
    // B2-UI-03：dry-run 门禁失败只由运行检查卡展示，操作卡不再重复同一条错误。
    expect(document.querySelector('[data-testid="action-error"]')).toBeNull();
    expect(
      document.querySelector('[data-testid="run-check-panel"]')?.textContent ?? "",
    ).toContain("运行检查服务不可用");
    // 错误提示在按钮组之后，按钮仍然存在（不伪装成运行中）。
    expect(findButton("启动全部实例")).not.toBeUndefined();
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
