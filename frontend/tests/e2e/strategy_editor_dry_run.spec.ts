/** R-09 策略运行检查：详情页 `/dry-run` 成功/失败、保存/启动门禁阻断与历史版本只读。
 *
 *  - 策略/实例/账号与 dry-run 响应均用 `page.route` stub，不依赖真实行情/CTP；
 *    真实 `api_dashboard + strategy_validation` 部署栈验收由 ops/2-D 收口证据负责；
 *  - 只断言用户可见语义：中文结果/错误、分层明细、不回显 API 原文；
 *  - 历史版本预览继续使用 CodeMirror 只读（R-01 不被 dry-run 改动破坏）。
 */

import { expect, test, type Page } from "@playwright/test";
import { join } from "node:path";
import { installAccountsMock, login, mockAccount } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const SHOT_DIR = process.env.UI_SHOT_DIR
  ? resolveShotDir(process.env.UI_SHOT_DIR, "strategy-editor-dry-run")
  : null;

async function shot(page: Page, name: string): Promise<void> {
  if (!SHOT_DIR) return;
  await page.screenshot({ path: join(SHOT_DIR, `${name}.png`), fullPage: true, animations: "disabled" });
}

const CODE_SOURCE = [
  "from futures_trading.strategy_sdk import Strategy, Context, Bar",
  "",
  "class MainRule(Strategy):",
  "    def on_bar(self, ctx: Context, bar: Bar) -> None:",
  "        ctx.set_phase(\"观察\")",
].join("\n");

const PARAM_SCHEMA = {
  fast_window: { type: "int", label: "快线周期", default: 10, min: 2, max: 60 },
  mode: { type: "enum", label: "模式", default: "trend", options: ["trend", "range"] },
};

const PARAMS = { fast_window: 10, mode: "trend" };

const PLAN = {
  schema_version: 1,
  source: "custom_code",
  universe: { mode: "symbols", symbols: ["rb"] },
  timeframes: { execution: "1m", evaluation: ["15m"] },
  rules: [
    { id: "main", name: "主规则", summary: "主规则", execution: { timeframe: "1m", mode: "next_open" } },
  ],
};

const VERSION = {
  version: 1,
  kind: "CODE",
  params: PARAMS,
  code: CODE_SOURCE,
  code_hash: "abcdef1234567890",
  params_schema: PARAM_SCHEMA,
  changelog: "初始版本",
  created_at: "2026-11-15T09:00:00",
  plan_source: "custom_code",
  code_entrypoints: { main: "MainRule" },
  runnable: true,
  plan: PLAN,
};

const DETAIL = {
  id: 1,
  strategy_id: "editor-strat",
  name: "编辑器策略",
  type: "USER",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-15T09:00:00",
  current_version: 1,
  kind: "CODE",
  runnable: true,
  plan_source: "custom_code",
  plan_schema_version: 1,
  plan_hash: "abcdef1234567890",
  compiled_hash: "1234567890abcdef",
  plan: PLAN,
  ir: null,
  rules: [
    {
      id: "main",
      name: "主规则",
      summary: "主规则",
      enabled: true,
      execution: { timeframe: "1m", mode: "next_open" },
      evaluate_on: ["15m"],
      timeframes: ["15m"],
      symbols: null,
      actions: ["OPEN"],
      state_count: null,
      chain: null,
    },
  ],
  rule_chain: [],
  code: CODE_SOURCE,
  params_schema: PARAM_SCHEMA,
  versions: [VERSION],
  code_entrypoints: { main: "MainRule" },
  risk_limits: { max_symbol_margin_pct: "0.30", max_total_margin_pct: "0.90" },
  risk_source: "version",
  risk_editable: true,
};

const STOPPED_INSTANCE = {
  instance_id: "inst-editor-1",
  strategy_pk: 1,
  strategy_version_pk: 1,
  param_version: 1,
  account_id: null,
  execution_environment: null,
  bound_at: null,
  status: "STOPPED",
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

const DRY_RUN_IR_PASS = {
  ok: true,
  verdict: "PASS",
  code: null,
  message: "",
  layers: {
    static: { ok: true, duration_ms: 5, warnings: [] },
    sandbox: {
      ok: true,
      applicable: false,
      reason: "IR 是受信 DSL，在内存 replay，不使用 bwrap",
      duration_ms: 0,
    },
    simulation: { ok: true, bars: 48, symbols: ["rb"], timeframes: ["15m"], duration_ms: 120 },
  },
  actions: [],
  logs: [{ level: "INFO", message: "IR 内存回放完成" }],
  errors: [],
  duration_ms: 125,
  sample: {
    profile: "default",
    simulated: true,
    symbols: ["rb"],
    timeframes: ["15m"],
    bars: 48,
  },
};

const IR_PLAN = {
  schema_version: 1,
  source: "form_generated",
  universe: { mode: "symbols", symbols: ["rb"] },
  timeframes: { execution: "1m", evaluation: ["15m"] },
  rules: [
    { id: "main", name: "主规则", summary: "主规则", execution: { timeframe: "1m", mode: "next_open" } },
  ],
};

const IR_VERSION = {
  version: 1,
  kind: "IR",
  params: {},
  code: "",
  code_hash: null,
  params_schema: {},
  changelog: "初始版本",
  created_at: "2026-11-15T09:00:00",
  plan_source: "form_generated",
  plan: IR_PLAN,
  ir: { schema_version: 1, rules: [] },
  runnable: true,
};

const IR_DETAIL = {
  ...DETAIL,
  name: "IR 编辑器策略",
  kind: "IR",
  plan_source: "form_generated",
  plan: IR_PLAN,
  ir: { schema_version: 1, rules: [] },
  rules: [],
  rule_chain: [],
  code: "",
  versions: [IR_VERSION],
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

interface MockState {
  instances: unknown[];
  instanceSummary: Record<string, unknown> | null;
  dryRunBody: Record<string, unknown> | null;
  versionCalls: number;
  startCalls: number;
}

async function installMocks(
  page: Page,
  options: {
    instances?: unknown[];
    instanceSummary?: Record<string, unknown> | null;
    dryRunStatus?: number;
    dryRunBody?: unknown;
    versionStatus?: number;
    versionBody?: unknown;
    startStatus?: number;
    startBody?: unknown;
    detail?: Record<string, unknown>;
  } = {},
): Promise<MockState> {
  const state: MockState = {
    instances: options.instances ?? [],
    instanceSummary: options.instanceSummary ?? null,
    dryRunBody: null,
    versionCalls: 0,
    startCalls: 0,
  };

  await page.route(/\/api\/rolls(?:\/.*)?$/, async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/rolls") return route.fulfill({ json: { rolls: [] } });
    return route.fulfill({ json: { legs: [], events: [], risks: [] } });
  });
  await page.route(/\/api\/strategies\/instances$/, (route) =>
    route.fulfill({ json: { instances: state.instances } }),
  );
  await page.route(/\/api\/strategies\/dry-run$/, (route) => {
    state.dryRunBody = route.request().postDataJSON() as Record<string, unknown>;
    return route.fulfill({
      status: options.dryRunStatus ?? 200,
      json: options.dryRunBody ?? DRY_RUN_PASS,
    });
  });
  await page.route(/\/api\/strategies\/editor-strat\/versions$/, (route) => {
    if (route.request().method() !== "POST") return route.continue();
    state.versionCalls += 1;
    return route.fulfill({
      status: options.versionStatus ?? 200,
      json: options.versionBody ?? DETAIL,
    });
  });
  await page.route(/\/api\/strategies\/editor-strat\/start$/, (route) => {
    state.startCalls += 1;
    return route.fulfill({
      status: options.startStatus ?? 200,
      json: options.startBody ?? { ok: true, results: [], failed: [] },
    });
  });
  await page.route(/\/api\/strategies\/editor-strat$/, (route) =>
    route.fulfill({
      json: {
        ...(options.detail ?? DETAIL),
        instance_summary:
          state.instanceSummary ?? { total: 0, running: 0, mixed: false, status: "stopped" },
      },
    }),
  );
  return state;
}

async function gotoEditor(page: Page): Promise<void> {
  await login(page);
  await installAccountsMock(page, [mockAccount(1, "E2E 编辑器账号", true)]);
}

test.describe("策略运行检查（R-09）", () => {
  test("运行检查成功：展示分层、样例、动作与通过提示", async ({ page }) => {
    await gotoEditor(page);
    const state = await installMocks(page);
    await page.goto("/strategies/editor-strat");

    await page.getByRole("button", { name: "运行检查", exact: true }).click();

    const panel = page.getByTestId("run-check-panel");
    await expect(panel).toBeVisible();
    await expect(page.getByTestId("run-check-verdict")).toHaveText("检查通过");
    await expect(page.getByTestId("run-check-layer-static")).toContainText("静态检查");
    await expect(page.getByTestId("run-check-layer-sandbox")).toContainText("沙箱启动");
    await expect(page.getByTestId("run-check-layer-sandbox")).toContainText("通过");
    await expect(page.getByTestId("run-check-layer-simulation")).toContainText("样例模拟");
    await expect(page.getByTestId("run-check-sample")).toContainText("样例：rb · 15m / 1m · 48 根");
    await expect(page.getByTestId("run-check-actions")).toContainText("开仓 多");
    await expect(page.getByTestId("run-check-actions")).toContainText("已模拟成交");
    await expect(page.getByTestId("run-check-hint")).toContainText("运行检查通过");

    // 草稿二选一：用编辑中的内容，不提交已保存版本。
    expect(state.dryRunBody).not.toBeNull();
    expect(state.dryRunBody!.strategy_id).toBeUndefined();
    expect(state.dryRunBody!.mode).toBe("CODE");
    expect(state.dryRunBody!.source_code).toBe(CODE_SOURCE);
    expect(state.dryRunBody!.code).toEqual({ entrypoints: { main: "MainRule" } });
    expect(typeof state.dryRunBody!.params).toBe("object");
    expect(typeof state.dryRunBody!.params_schema).toBe("object");
    await shot(page, "05-strategy-dry-run-pass-1440");
  });

  test("IR 运行检查：sandbox 层显示不适用，不得显示沙箱启动通过", async ({ page }) => {
    await gotoEditor(page);
    await installMocks(page, { detail: IR_DETAIL, dryRunBody: DRY_RUN_IR_PASS });
    await page.goto("/strategies/editor-strat");

    await page.getByRole("button", { name: "运行检查", exact: true }).click();

    await expect(page.getByTestId("run-check-verdict")).toHaveText("检查通过");
    const sandbox = page.getByTestId("run-check-layer-sandbox");
    await expect(sandbox).toContainText("沙箱启动");
    await expect(sandbox).toContainText("不适用（IR 内存回放）");
    await expect(sandbox).not.toContainText("通过");
    await expect(page.getByTestId("run-check-layer-static")).toContainText("通过");
  });

  test("运行检查失败：展示中文错误明细，不回显 API 原文", async ({ page }) => {
    await gotoEditor(page);
    await installMocks(page, { dryRunStatus: 422, dryRunBody: DRY_RUN_FAIL });
    await page.goto("/strategies/editor-strat");

    await page.getByRole("button", { name: "运行检查", exact: true }).click();

    const panel = page.getByTestId("run-check-panel");
    await expect(page.getByTestId("run-check-verdict")).toHaveText("检查未通过");
    const errors = page.getByTestId("run-check-errors");
    // P1-2：错误区必须是明确的错误提示（n-alert）+ 列表，而不是像输入框的边框块。
    await expect(errors).toHaveClass(/n-alert/);
    await expect(errors.getByTestId("run-check-error-item")).toHaveCount(1);
    await expect(errors).toContainText("静态检查");
    await expect(errors).toContainText("未找到入口类 MainRule");
    await expect(errors).not.toContainText("CODE_INVALID");
    // 可操作下一步：入口类与 PLAN 规则映射、修正后重查。
    await expect(page.getByTestId("run-check-error-next")).toContainText("入口类与 PLAN");
    await expect(panel).toContainText("按上方错误修正策略");
    await expect(page.locator("body")).not.toContainText("API /api");
    // 无实例状态：保存为次要操作，不出现启动/停止主按钮。
    await expect(page.getByTestId("save-version")).not.toHaveClass(/n-button--primary-type/);
    await expect(page.getByTestId("start-all")).toHaveCount(0);
    await expect(page.getByTestId("stop-all")).toHaveCount(0);
    await shot(page, "06-strategy-dry-run-fail-1440");
  });

  test("保存被运行检查门禁阻断：保存不成功且展示明细", async ({ page }) => {
    await gotoEditor(page);
    const state = await installMocks(page, {
      versionStatus: 422,
      versionBody: DRY_RUN_FAIL,
    });
    await page.goto("/strategies/editor-strat");

    await page.getByRole("button", { name: "保存新版本", exact: true }).click();

    await expect.poll(() => state.versionCalls).toBe(1);
    await expect(page.getByTestId("run-check-errors")).toContainText("未找到入口类 MainRule");
    await expect(page.getByText(/运行检查未通过/).first()).toBeVisible();
    await expect(page.locator("body")).not.toContainText("API /api");
    await expect(page.getByText("新版本已保存，并设为当前版本")).toHaveCount(0);
  });

  test("启动被运行检查门禁阻断：实例保持已停止并提示服务不可用", async ({ page }) => {
    await gotoEditor(page);
    const state = await installMocks(page, {
      instances: [STOPPED_INSTANCE],
      instanceSummary: { total: 1, running: 0, mixed: false, status: "stopped" },
      startStatus: 503,
      startBody: {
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
    });
    await page.goto("/strategies/editor-strat");

    const startButton = page.getByTestId("start-all");
    // 停止状态：启动是唯一 primary 主操作，保存为次要操作。
    await expect(startButton).toHaveClass(/n-button--primary-type/);
    await expect(page.getByTestId("save-version")).not.toHaveClass(/n-button--primary-type/);
    const boxBefore = await startButton.boundingBox();

    await startButton.click();

    await expect.poll(() => state.startCalls).toBe(1);
    await expect(page.getByTestId("run-check-error")).toContainText("运行检查服务不可用");
    await expect(page.getByText(/运行检查服务不可用/).first()).toBeVisible();
    // B2-UI-03：dry-run 门禁失败由运行检查卡单独展示，操作卡不再重复同一条错误。
    await expect(page.getByTestId("action-error")).toHaveCount(0);
    await expect(page.locator("body")).not.toContainText("API /api");
    // P1-3：错误提示出现在按钮组之后，不得把启动按钮挤走。
    const boxAfter = await startButton.boundingBox();
    expect(boxBefore).not.toBeNull();
    expect(boxAfter).not.toBeNull();
    expect(Math.abs((boxAfter?.y ?? 0) - (boxBefore?.y ?? 0))).toBeLessThanOrEqual(1);
    await expect(startButton).toBeVisible();
    await shot(page, "07-strategy-start-blocked-1440");
  });

  test("历史版本预览仍为 CodeMirror 只读", async ({ page }) => {
    await gotoEditor(page);
    await installMocks(page);
    await page.goto("/strategies/editor-strat");

    await page.getByTestId("version-code-preview").first().click();
    const preview = page.getByTestId("version-code-content");
    await expect(preview.locator(".cm-editor")).toBeVisible();
    await expect(preview.locator(".cm-content")).toHaveAttribute("contenteditable", "false");
    await expect(preview.locator("textarea")).toHaveCount(0);
  });
});
