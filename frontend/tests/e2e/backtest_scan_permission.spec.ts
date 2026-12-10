/** 回测参数扫描入口角色可见性 E2E（F-28）。
 *
 *  真实 Chromium + 真实登录会话（E2E 播种账号），只对业务接口做 route mock
 *  （回测列表/详情/报告），不依赖真实回测数据。
 *
 *  - 参数扫描入口仅 admin 可见；
 *  - 普通用户用 /me 角色 mock（真实播种账号仍为 admin）。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";
import { SCAN_STRATEGY_ID, scanStrategyDetail } from "../helpers/backtest_scan";

const RUN = {
  run_id: "bt-e2e-f28",
  owner_id: 1,
  strategy_id: SCAN_STRATEGY_ID,
  strategy_name: "默认趋势策略",
  param_version: 1,
  universe: ["rb"],
  interval_minutes: 1440,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-11-13T02:00:00",
  started_at: "2026-11-13T02:00:00",
  finished_at: "2026-11-13T02:05:00",
};

const REPORT = {
  run_id: RUN.run_id,
  status: "SUCCEEDED",
  error: null,
  report: {
    run_id: RUN.run_id,
    config: { strategy_type: "USER", params: { fast_window: 10, slow_window: 30, atr_window: 20 } },
    metrics: {
      total_return_pct: 1.2,
      max_drawdown_pct: -0.4,
      sharpe: 1.1,
      win_rate_pct: 55,
      trade_count: 2,
    },
    signal_stats: {},
  },
  trades: [],
};

/** 回测页最小 mock：列表/详情/报告/分页/权益；GT 其他请求继续走真实后端。 */
async function installBacktestMock(page: Page): Promise<void> {
  await page.route(/\/api\/strategies\/strat-scan$/, (route) =>
    route.fulfill({ json: scanStrategyDetail() }),
  );
  await page.route(/\/api\/backtest\/runs(\?.*)?$/, (route) =>
    route.fulfill({ json: { runs: [RUN] } }),
  );
  await page.route(/\/api\/backtest\/runs\/bt-e2e-f28$/, (route) =>
    route.fulfill({ json: RUN }),
  );
  await page.route(/\/api\/backtest\/reports\/bt-e2e-f28$/, (route) =>
    route.fulfill({ json: REPORT }),
  );
  await page.route(/\/api\/backtest\/runs\/bt-e2e-f28\/trades/, (route) =>
    route.fulfill({ json: { run_id: RUN.run_id, total: 0, trades: [] } }),
  );
  await page.route(/\/api\/backtest\/runs\/bt-e2e-f28\/equity/, (route) =>
    route.fulfill({ json: { run_id: RUN.run_id, points: [] } }),
  );
}

/** 选中 CODE 策略任务并等待报告渲染完成（导出按钮出现 = report 已就绪）。 */
async function openBuiltinRun(page: Page): Promise<void> {
  await page.goto("/backtest");
  const row = page.getByTestId("backtest-run-row").filter({ hasText: RUN.run_id });
  await expect(row).toBeVisible();
  await row.click();
  await expect(page.getByRole("button", { name: "导出 JSON" })).toBeVisible();
}

test.describe("F-28 参数扫描入口角色可见性", () => {
  test("普通用户看不到扫描按钮（同页数据/admin 可见作对照）", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);
    // 播种账号本身是 admin：登录后完整导航前把 /me 换成普通用户，验证真实前端角色分支。
    await page.route("**/api/auth/me", (route) =>
      route.fulfill({
        json: { id: 1, username: "e2e_role_user", role: "user", live_enabled: false },
      }),
    );
    await installBacktestMock(page);

    await openBuiltinRun(page);
    // 防假绿：报告已渲染成功（导出按钮可见）但扫描入口必须不存在。
    await expect(page.getByTestId("backtest-scan")).toHaveCount(0);
    await expect(page.getByTestId("backtest-scope")).toHaveCount(0);
  });

  test("admin 选中 CODE 策略任务可见扫描按钮", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);
    await installBacktestMock(page);

    await openBuiltinRun(page);
    const scan = page.getByTestId("backtest-scan");
    await expect(scan).toBeVisible();
    await scan.click();
    await expect(
      page.getByRole("heading", { name: "参数扫描", exact: true }),
    ).toBeVisible();
    // R-11.9：admin 打开后可见多信号周期 + 单执行周期真实控件。
    await expect(page.getByTestId("backtest-scan-signal-intervals")).toBeVisible();
    await expect(page.getByTestId("backtest-scan-execution-interval")).toBeVisible();
  });

  test("admin 选中 IR 最新版本任务可见扫描入口，按 PLAN 固定品种/周期", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);
    await installBacktestMock(page);
    // 覆盖策略详情为 IR（最新版本 runnable、params_schema 含 int、plan 含 ag/rb + 15m/60m + 3m）；
    // 后注册的路由优先。
    await page.route(/\/api\/strategies\/strat-scan$/, (route) =>
      route.fulfill({ json: scanStrategyDetail(SCAN_STRATEGY_ID, "IR") }),
    );

    await openBuiltinRun(page);
    const scan = page.getByTestId("backtest-scan");
    await expect(scan).toBeVisible();
    await scan.click();
    await expect(
      page.getByRole("heading", { name: "参数扫描", exact: true }),
    ).toBeVisible();

    // IR 固定 PLAN：明确提示，品种/信号周期/执行周期只读。
    await expect(page.getByTestId("backtest-scan-ir-plan-locked")).toContainText(
      "PLAN 固定品种与周期",
    );
    await expect(page.getByTestId("backtest-scan-symbols-all")).toBeDisabled();
    await expect(page.getByTestId("backtest-scan-symbols-clear")).toBeDisabled();
    await expect(
      page.getByTestId("backtest-scan-signal-15m"),
    ).toHaveClass(/n-checkbox--disabled/);
    await expect(
      page.getByTestId("backtest-scan-execution-interval").locator(".n-base-selection"),
    ).toHaveClass(/n-base-selection--disabled/);

    // IR 不适用复权：不渲染复权选择器，显示简短说明。
    await expect(page.getByTestId("backtest-scan-roll-adjust")).toHaveCount(0);
    await expect(page.getByTestId("backtest-scan-roll-adjust-ir-note")).toBeVisible();

    // 候选只算参数网格组合（默认 3 个整数），不乘 2 个评估周期。
    await expect(page.getByTestId("backtest-scan-candidate-count")).toContainText("候选 3 组");
    await expect(page.getByTestId("backtest-scan-candidate-preview")).toContainText("15m");
    // IR 默认网格按字段 min/max 生成（fast_window 默认 10），不是固定 5,10,20。
    await expect(
      page.getByTestId("backtest-scan-grid-values-0").locator("input"),
    ).toHaveValue("10, 11, 12");
    // 基础参数/网格仍由 int schema 动态生成。
    await expect(page.getByTestId("backtest-scan-grid-row").first()).toBeVisible();
  });
});
