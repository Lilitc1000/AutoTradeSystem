/** E2E：回测工作台（容器侧 Playwright）。
 *
 *  创建一条默认 CODE 策略的日线回测 → 验证列表/报告/权益/K 线/交易明细 → 导出与参数扫描弹窗。
 *  临时 E2E 账号由 `scripts/test/run_e2e.sh` 播种，结束时 seed_e2e_user.py 清理其回测任务。
 */
import { expect, test, type Page } from "@playwright/test";

const USERNAME = process.env.E2E_USERNAME;
const PASSWORD = process.env.E2E_PASSWORD;

async function createRun(page: Page): Promise<string> {
  // 模板移除后 backtest 必须显式 strategy_id：取当前 E2E 用户的普通种子策略。
  const listResp = await page.request.get("/api/strategies");
  const list = (await listResp.json()) as { strategies?: Array<{ strategy_id: string }> };
  const strategy = list.strategies?.[0];
  expect(strategy?.strategy_id).toBeTruthy();
  const detailResp = await page.request.get(`/api/strategies/${strategy!.strategy_id}`);
  const detail = (await detailResp.json()) as {
    current_version?: number | null;
    versions?: Array<{ version: number }>;
  };
  const version = detail.current_version ?? detail.versions?.[0]?.version ?? 1;
  const resp = await page.request.post("/api/backtest/jobs", {
    data: {
      symbols: ["rb"],
      interval: "day",
      initial_capital: "1000000",
      strategy_id: strategy!.strategy_id,
      strategy_version: version,
      signal_intervals: ["day"],
      execution_interval: "60m",
    },
  });
  expect(resp.ok()).toBeTruthy();
  const runId = (await resp.json()).run_id as string;
  expect(runId).toMatch(/^bt-/);
  await expect
    .poll(
      async () => {
        const statusResp = await page.request.get(`/api/backtest/runs/${runId}`);
        if (!statusResp.ok()) return "HTTP_ERROR";
        const body = (await statusResp.json()) as { status: string; error?: string | null };
        if (body.status === "FAILED") {
          throw new Error(`回测任务失败：${body.error ?? "未知错误"}`);
        }
        return body.status;
      },
      { timeout: 60_000, intervals: [500, 1000, 2000] },
    )
    .toBe("SUCCEEDED");
  return runId;
}

async function login(page: Page): Promise<void> {
  test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
  await page.goto("/login");
  await page.getByPlaceholder("用户名").fill(USERNAME!);
  await page.getByPlaceholder("密码").fill(PASSWORD!);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

test("回测：创建 → 列表/报告/权益/K 线 → 对比/导出/参数扫描", async ({ page }) => {
  test.setTimeout(90_000);
  await login(page);

  const runId = await createRun(page);
  const secondRunId = await createRun(page);

  // 换月事件成本列：真实报告 + 注入 roll_events（含 NOT_APPLICABLE 与金额），
  // 验证“不适用”不被 0 冒充、有值时显示金额。
  await page.route(new RegExp(`/api/backtest/reports/${runId}$`), async (route) => {
    const resp = await route.fetch();
    const body = (await resp.json()) as {
      report?: { config?: Record<string, unknown> } | null;
    };
    if (body.report) {
      body.report.config = {
        ...(body.report.config ?? {}),
        roll_events: [
          {
            symbol: "rb",
            ts: "2025-01-02T09:00:00",
            old_contract: "rb2501",
            new_contract: "rb2505",
            old_price: "3000",
            new_price: "3050",
            source: "tdx",
            verified: true,
            cost: "NOT_APPLICABLE",
          },
          {
            symbol: "rb",
            ts: "2025-02-03T09:00:00",
            old_contract: "rb2505",
            new_contract: "rb2510",
            old_price: "3100",
            new_price: "3120",
            source: "tdx",
            verified: true,
            cost: "12.34",
          },
        ],
      };
    }
    await route.fulfill({ response: resp, json: body });
  });

  await page.goto("/backtest");
  await expect(page.getByRole("heading", { name: "回测", exact: true })).toBeVisible();
  const item = page.locator(".run-item").filter({ hasText: runId });
  const secondItem = page.locator(".run-item").filter({ hasText: secondRunId });
  await expect(item).toBeVisible();
  await expect(secondItem).toBeVisible();
  await item.click();

  await expect(page.getByText("权益曲线", { exact: true })).toBeVisible();
  await expect(page.getByText("交易明细", { exact: true })).toBeVisible();
  await expect(page.locator(".metric")).toHaveCount(6);
  // R-11.12：CODE 报告使用真实执行/信号周期；历史缺失不得显示 -。
  await expect(page.getByTestId("backtest-meta-execution")).toContainText("60m");
  await expect(page.getByTestId("backtest-meta-signals")).toContainText("day");
  await expect(page.locator(".trade-row").first()).toBeVisible();
  await expect(page.locator("canvas").first()).toBeVisible();

  // 换月事件表成本列：缺失 / NOT_APPLICABLE → “不适用”，有值显示金额。
  await page.getByText("换月事件（2）").click();
  const rollCosts = page.getByTestId("backtest-roll-cost");
  await expect(rollCosts).toHaveCount(2);
  await expect(rollCosts.nth(0)).toHaveText("不适用");
  await expect(rollCosts.nth(1)).toHaveText("12.34 元");

  await item.getByRole("checkbox").click();
  await secondItem.getByRole("checkbox").click();
  await page.getByRole("button", { name: "对比 2" }).click();
  await expect(page.getByRole("heading", { name: "回测对比", exact: true })).toBeVisible();
  await expect(page.locator(".compare-row").filter({ hasText: "总收益" })).toBeVisible();
  await page.keyboard.press("Escape");

  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "导出 JSON" }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toBe(`${runId}.json`);

  await page.getByRole("button", { name: "参数扫描" }).click();
  const scanModal = page.getByTestId("backtest-scan-modal");
  await expect(scanModal.getByRole("heading", { name: "参数扫描", exact: true })).toBeVisible();
  // 结构化表单：品种分组多选 + 参数数字表单 + 网格行 + 可选日期，不再有 JSON textarea。
  await expect(scanModal.locator("textarea")).toHaveCount(0);
  await expect(scanModal.getByTestId("backtest-scan-instruments")).toBeVisible();
  await expect(scanModal.getByTestId("backtest-scan-param-fast_window")).toBeVisible();
  await expect(scanModal.getByTestId("backtest-scan-grid-row")).toHaveCount(1);
  // R-11.9：多信号周期（checkbox）+ 单执行周期都是真实控件，执行周期真实参与成交。
  await expect(scanModal.getByTestId("backtest-scan-signal-intervals")).toBeVisible();
  await expect(scanModal.getByTestId("backtest-scan-signal-day")).toBeVisible();
  await expect(scanModal.getByTestId("backtest-scan-execution-interval")).toBeVisible();
  await expect(scanModal).toContainText("已选 1 个");
  await expect(scanModal.getByTestId("backtest-scan-candidate-count")).toContainText("候选 3 组");
  // 网格收敛为 1 组（默认 5,10,20），缩短同步扫描时间；日期留空 = 全部历史。
  await scanModal.getByTestId("backtest-scan-grid-values-0").locator("input").fill("5");
  const scanRequest = page.waitForRequest((request) => request.url().includes("/api/backtest/scan") && request.method() === "POST");
  await scanModal.getByRole("button", { name: "开始扫描" }).click();
  const scanBody = (await scanRequest).postDataJSON() as Record<string, unknown>;
  expect(scanBody.signal_intervals).toEqual(["day"]);
  expect(scanBody.execution_interval).toBe("60m");
  // 扫描绑定当前回测任务的策略版本；不再走内置特殊路径。
  expect(typeof scanBody.strategy_id).toBe("string");
  expect(scanBody.strategy_id).not.toBe("");
  expect(scanBody.strategy_version).toBeGreaterThan(0);
  expect(scanBody).not.toHaveProperty("interval");
  await expect(scanModal.locator(".scan-row").nth(1)).toBeVisible({ timeout: 30_000 });
  await expect(scanModal.getByTestId("backtest-scan-result-row").first()).toContainText("day → 60m");
  await page.getByRole("button", { name: "关闭" }).click();

  await page.getByRole("button", { name: "新建回测" }).click();
  await expect(page.getByRole("heading", { name: "新建回测", exact: true })).toBeVisible();
  // 回测新建只使用用户策略，默认选中第一条用户策略；不再提供内置趋势策略入口。
  const strategySelect = page.getByTestId("backtest-strategy-select");
  await expect(strategySelect).toBeVisible();
  await expect(strategySelect).not.toContainText("内置趋势策略（TREND_ATR）");
  await expect(page.getByTestId("backtest-no-strategy")).toHaveCount(0);
  // 回测固定使用策略最新版本，不再提供历史版本下拉。
  await expect(page.getByTestId("backtest-version-select")).toHaveCount(0);
  await page.getByRole("button", { name: "取消" }).last().click();
});

test("换月事件成本列：NOT_APPLICABLE 显示不适用，有值显示金额", async ({ page }) => {
  await login(page);
  const runId = "bt-roll-cost-e2e";
  const summary = {
    run_id: runId,
    owner_id: 1,
    strategy_id: "trend",
    strategy_name: "趋势策略",
    param_version: 1,
    universe: ["rb"],
    interval_minutes: 1440,
    status: "SUCCEEDED",
    progress: 100,
    retry_count: 0,
    error: null,
    created_at: "2026-01-20T09:00:00",
    start_date: "2025-01-01",
    end_date: "2025-03-01",
    started_at: "2026-01-20T09:00:00",
    finished_at: "2026-01-20T09:00:05",
  };
  const rollEvent = (overrides: Record<string, unknown>) => ({
    symbol: "rb",
    ts: "2025-01-02T09:00:00",
    old_contract: "rb2501",
    new_contract: "rb2505",
    old_price: "3000",
    new_price: "3050",
    source: "tdx",
    verified: true,
    ...overrides,
  });
  const report = {
    run_id: runId,
    status: "SUCCEEDED",
    error: null,
    report: {
      run_id: runId,
      config: {
        strategy_name: "趋势策略",
        roll_count: 2,
        roll_events: [
          rollEvent({ cost: "NOT_APPLICABLE" }),
          rollEvent({
            ts: "2025-02-03T09:00:00",
            old_contract: "rb2505",
            new_contract: "rb2510",
            old_price: "3100",
            new_price: "3120",
            cost: "12.34",
          }),
        ],
      },
      metrics: {
        total_pnl: "0",
        total_return_pct: "0",
        max_drawdown_pct: "0",
        sharpe: "0",
        win_rate_pct: "0",
      },
      signal_stats: {},
      equity_points: 0,
      trade_count: 0,
      created_at: "2026-01-20T09:00:05",
    },
    trades: [],
  };

  await page.route(/\/api\/backtest\/runs$/, (route) => route.fulfill({ json: { runs: [summary] } }));
  await page.route(new RegExp(`/api/backtest/runs/${runId}$`), (route) => route.fulfill({ json: summary }));
  await page.route(new RegExp(`/api/backtest/runs/${runId}/trades`), (route) => route.fulfill({ json: { run_id: runId, total: 0, trades: [] } }));
  await page.route(new RegExp(`/api/backtest/runs/${runId}/equity`), (route) => route.fulfill({ json: { run_id: runId, points: [] } }));
  await page.route(new RegExp(`/api/backtest/reports/${runId}$`), (route) => route.fulfill({ json: report }));

  await page.goto(`/backtest/${runId}`);
  await expect(page.getByText("换月事件（2）")).toBeVisible();
  await page.getByText("换月事件（2）").click();
  const costs = page.getByTestId("backtest-roll-cost");
  await expect(costs).toHaveCount(2);
  await expect(costs.nth(0)).toHaveText("不适用");
  await expect(costs.nth(1)).toHaveText("12.34 元");
});
