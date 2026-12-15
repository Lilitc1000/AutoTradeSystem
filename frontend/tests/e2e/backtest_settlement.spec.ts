/** S-09 + S-10 定向 E2E（fixture mock）。
 *
 *  S-09：列表策略名/状态/进度/取消二次确认；新建弹窗 620 单列、品种分组默认选、
 *        参数 schema 表单（无 JSON）；详情指标/权益/分页成交/K 线买卖点。
 *  S-10：12 指标卡 + hover 公式、缺失 `--`、日期范围、文件读取后调 import-auto。
 *
 *  真实登录 + mock 业务接口：只验证前端行为，不依赖真实回测/结算数据。
 */
import { expect, test, type Page } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount, switchViaTopBar } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const A = mockAccount(101, "E2E-C1-A", true);

/** 截图落盘到验收证据目录（容器内 /workspace/backend/...）；各轮 UI 修复证据分目录。 */
const SHOT_DIR = resolveShotDir(process.env.BACKTEST_SETTLEMENT_SHOT_DIR, "backtest-settlement");
const FIX2_SHOT_DIR = resolveShotDir(process.env.BACKTEST_SETTLEMENT_SHOT_DIR2, "backtest-settlement-fix2");

async function shot(page: Page, name: string, dir = SHOT_DIR): Promise<void> {
  await page.waitForTimeout(300);
  await page.screenshot({ path: `${dir}/${name}.png` });
}

/** 三组 + 数据不足；散户组高/中默认勾选，LOW 不默认。 */
const INSTRUMENTS = [
  {
    symbol: "rb",
    name: "螺纹钢",
    exchange: "SHFE",
    multiplier: "10",
    tick_size: "1",
    liquidity_group: "RETAIL",
    retail_grade: "HIGH",
    retail_grade_label: "高",
    retail_rank: 1,
    retail_reason: "TOP20",
    default_selected: true,
    last_close: 3000,
    prev_close: 2990,
    change_pct: 0.3,
    has_minute: true,
  },
  {
    symbol: "hc",
    name: "热卷",
    exchange: "SHFE",
    multiplier: "10",
    tick_size: "1",
    liquidity_group: "RETAIL",
    retail_grade: "HIGH",
    retail_grade_label: "高",
    retail_rank: 2,
    retail_reason: "TOP20",
    default_selected: true,
    last_close: 3100,
    prev_close: 3090,
    change_pct: 0.3,
    has_minute: true,
  },
  {
    symbol: "cu",
    name: "沪铜",
    exchange: "SHFE",
    multiplier: "5",
    tick_size: "10",
    liquidity_group: "RETAIL",
    retail_grade: "MEDIUM",
    retail_grade_label: "中",
    retail_rank: 21,
    retail_reason: "RANK_21_40",
    default_selected: true,
    last_close: 70000,
    prev_close: 69900,
    change_pct: 0.1,
    has_minute: true,
  },
  {
    symbol: "i",
    name: "铁矿石",
    exchange: "DCE",
    multiplier: "100",
    tick_size: "0.5",
    liquidity_group: "RETAIL",
    retail_grade: "LOW",
    retail_grade_label: "低",
    retail_rank: 41,
    retail_reason: "RANK_BEYOND_40",
    default_selected: false,
    last_close: 800,
    prev_close: 795,
    change_pct: 0.6,
    has_minute: true,
  },
  {
    symbol: "xx",
    name: "无数据品种",
    exchange: "DCE",
    multiplier: "10",
    tick_size: "1",
    liquidity_group: "UNKNOWN",
    retail_reason: "NO_MAPPING",
    default_selected: false,
    last_close: 1,
    prev_close: 1,
    change_pct: 0,
    has_minute: false,
  },
];

const LIQUIDITY_META = {
  as_of: "2026-11-14",
  stale: false,
  stale_reason: null,
  default_symbols: ["rb", "hc", "cu"],
};

const BARS_DAY = [
  {
    ts: "2026-11-09T00:00:00",
    open: 2980,
    high: 2995,
    low: 2970,
    close: 2990,
    volume: 800,
    open_interest: 90,
  },
  {
    ts: "2026-11-10T00:00:00",
    open: 2990,
    high: 3015,
    low: 2985,
    close: 3005,
    volume: 1000,
    open_interest: 100,
  },
];

const RUN_OK = {
  run_id: "bt-ok-001",
  owner_id: 1,
  strategy_id: "STRAT-A",
  strategy_name: "趋势策略A",
  param_version: 2,
  universe: ["rb"],
  interval_minutes: 1440,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-11-10T09:00:00",
  started_at: "2026-11-10T09:00:05",
  finished_at: "2026-11-10T09:00:40",
};

const RUN_RUNNING = {
  ...RUN_OK,
  run_id: "bt-running-002",
  strategy_name: "运行中的回测",
  status: "RUNNING",
  progress: 42,
  finished_at: null,
};

const TRADES = [
  {
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "2",
    price: "3000",
    commission: "1",
    pnl: null,
    ts: "2026-11-09T09:00:00",
  },
  {
    symbol: "rb",
    contract: "rb2701",
    direction: "SHORT",
    offset: "CLOSE",
    quantity: "2",
    price: "3010",
    commission: "1",
    pnl: "200",
    ts: "2026-11-10T09:00:00",
  },
];

const REPORT = {
  run_id: RUN_OK.run_id,
  config: {
    strategy_name: "趋势策略A",
    strategy_type: "USER",
    signal_intervals: ["15m", "60m"],
    execution_interval: "1m",
    roll_count: 0,
    roll_verified: 0,
    roll_unverified: 0,
    roll_adjust: "-",
    roll_events: [],
  },
  metrics: {
    total_return_pct: "12.5",
    max_drawdown_pct: "-3.2",
    sharpe: "1.234",
    win_rate_pct: "50",
    trade_count: "2",
  },
  signal_stats: {},
};

const SETTLEMENT_RECORD = {
  id: 7,
  account_id: 101,
  date: "2026-11-10T00:00:00+08:00",
  source: "simnow",
  diff_summary: {
    ok: true,
    position_diffs: [],
    local_position_count: 1,
    settlement_position_count: 1,
    equity: "1010000.00",
    cash: { balance: "1010000.00" },
  },
  imported_at: "2026-11-10T15:20:00",
};

/** 详情板块 mock，避免结算 route catch-all 把详情请求误判成 404。 */
function settlementDetailBody(id = SETTLEMENT_RECORD.id): Record<string, unknown> {
  return {
    ...SETTLEMENT_RECORD,
    id,
    sections_status: "parsed",
    sections: {
      funds: {
        status: "parsed",
        reason: null,
        items: [{ key: "equity", label: "客户权益", value: "1010000.00" }],
      },
      trades: {
        status: "parsed",
        reason: null,
        rows: [
          {
            date: "2026-11-10",
            contract: "rb2701",
            direction: "LONG",
            offset: "OPEN",
            quantity: "1",
            price: "3000",
            amount: "30000",
            fee: "1.5",
            close_pnl: null,
          },
        ],
      },
      positions: { status: "absent", reason: null, rows: null },
    },
    parse_warnings: [],
    exportable: true,
    source_kind: "formal",
  };
}

const EQUITY_METRICS = {
  total_pnl: "12345.67",
  total_return: "0.1234",
  annual_return: "0.2",
  max_drawdown: "-0.05",
  max_drawdown_duration_days: 7,
  sharpe: "1.234",
  sortino: "1.5",
  calmar: "2.1",
  profit_factor: null,
  win_rate: "0.5",
  expectancy: "1234.5",
  trade_count: 12,
  max_consecutive_losses: 3,
};

interface BacktestCalls {
  listQueries: string[];
  cancelCalls: string[];
  tradeQueries: string[];
}

async function installBacktestMock(page: Page): Promise<BacktestCalls> {
  const calls: BacktestCalls = { listQueries: [], cancelCalls: [], tradeQueries: [] };

  await page.route(/\/api\/backtest\//, async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path === "/api/backtest/runs") {
      calls.listQueries.push(url.search);
      return route.fulfill({ json: { runs: [RUN_RUNNING, RUN_OK] } });
    }
    if (/\/cancel$/.test(path)) {
      calls.cancelCalls.push(path);
      return route.fulfill({ json: { run_id: "bt-running-002", status: "CANCELLED" } });
    }
    if (path === `/api/backtest/runs/${RUN_OK.run_id}/trades`) {
      calls.tradeQueries.push(url.search);
      return route.fulfill({
        json: { run_id: RUN_OK.run_id, total: TRADES.length, trades: TRADES },
      });
    }
    if (path === `/api/backtest/runs/${RUN_OK.run_id}/equity`) {
      return route.fulfill({
        json: {
          run_id: RUN_OK.run_id,
          points: [
            { ts: "2026-11-09T00:00:00", equity: "1000000" },
            { ts: "2026-11-10T00:00:00", equity: "1010000" },
          ],
        },
      });
    }
    if (path === `/api/backtest/reports/${RUN_OK.run_id}`) {
      return route.fulfill({
        json: {
          run_id: RUN_OK.run_id,
          status: "SUCCEEDED",
          error: null,
          report: REPORT,
          trades: TRADES,
        },
      });
    }
    if (path === `/api/backtest/runs/${RUN_OK.run_id}`) return route.fulfill({ json: RUN_OK });
    if (path === `/api/backtest/runs/${RUN_RUNNING.run_id}`) {
      return route.fulfill({
        json: { ...RUN_RUNNING, status: "CANCELLED", progress: 42 },
      });
    }
    if (path === `/api/backtest/reports/${RUN_RUNNING.run_id}`) {
      return route.fulfill({
        json: {
          run_id: RUN_RUNNING.run_id,
          status: "RUNNING",
          error: null,
          report: null,
          trades: [],
        },
      });
    }
    if (path === `/api/backtest/runs/${RUN_RUNNING.run_id}/trades`) {
      return route.fulfill({ json: { run_id: RUN_RUNNING.run_id, total: 0, trades: [] } });
    }
    return route.fulfill({ status: 404, json: { detail: "not mocked" } });
  });

  await page.route("**/api/market/instruments**", (route) => route.fulfill({ json: { instruments: INSTRUMENTS, liquidity_meta: LIQUIDITY_META } }));
  await page.route("**/api/market/bars**", (route) =>
    route.fulfill({
      json: {
        symbol: new URL(route.request().url()).searchParams.get("symbol") ?? "rb",
        interval: new URL(route.request().url()).searchParams.get("interval") ?? "day",
        bars: BARS_DAY,
        source: "e2e",
      },
    }),
  );

  await page.route(/\/api\/strategies(\/|$)/, (route) => {
    const path = new URL(route.request().url()).pathname;
    const brief = {
      id: 1,
      strategy_id: "STRAT-A",
      name: "趋势策略A",
      type: "USER",
      universe: ["rb"],
      status: "active",
      created_at: "2026-11-01T00:00:00",
    };
    if (path === "/api/strategies") return route.fulfill({ json: { strategies: [brief] } });
    if (path === "/api/strategies/STRAT-A") {
      return route.fulfill({
        json: {
          ...brief,
          code: "",
          params_schema: { fast: { type: "int", default: 10, label: "快线周期", min: 2, max: 60 } },
          versions: [
            {
              version: 2,
              params: { fast: 10 },
              code: "",
              code_hash: null,
              params_schema: {
                fast: { type: "int", default: 10, label: "快线周期", min: 2, max: 60 },
              },
              changelog: "默认参数",
              created_at: "2026-11-02T00:00:00",
            },
          ],
        },
      });
    }
    return route.fulfill({ status: 404, json: { detail: "not mocked" } });
  });

  return calls;
}

async function installSettlementMock(page: Page): Promise<{ equityQueries: string[]; importBodies: Record<string, unknown>[] }> {
  const equityQueries: string[] = [];
  const importBodies: Record<string, unknown>[] = [];
  await page.route("**/api/trading/settlements**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;
    if (path === "/api/trading/settlements/equity-curve") {
      equityQueries.push(url.search);
      return route.fulfill({
        json: {
          account_id: 101,
          range: { start: "2026-11-09", end: "2026-11-10" },
          points: [
            { date: "2026-11-09", equity: "1000000" },
            { date: "2026-11-10", equity: "1010000" },
          ],
          metrics: EQUITY_METRICS,
          missing: { days_without_equity: 1, insufficient_points: false },
          metrics_source: "settlements",
        },
      });
    }
    if (path === "/api/trading/settlements/import-auto") {
      importBodies.push((req.postDataJSON() as Record<string, unknown>) ?? {});
      return route.fulfill({
        json: {
          imported: 1,
          format: "ctp",
          results: [
            {
              date: "2026-11-10T00:00:00+08:00",
              source: "simnow",
              ok: true,
              position_diffs: [],
              equity: "1010000.00",
            },
          ],
        },
      });
    }
    if (path === "/api/trading/settlements") {
      return route.fulfill({
        json: { settlements: [SETTLEMENT_RECORD], account_id: 101, aggregate: false },
      });
    }
    const exportMatch = /^\/api\/trading\/settlements\/(\d+)\/export\.csv$/.exec(path);
    if (exportMatch) {
      return route.fulfill({
        status: 200,
        headers: {
          "Content-Type": "text/csv; charset=utf-8",
          "Content-Disposition": `attachment; filename="settlement-${exportMatch[1]}-20261110.csv"`,
        },
        body: "\uFEFF板块,序号\r\n",
      });
    }
    const detailMatch = /^\/api\/trading\/settlements\/(\d+)$/.exec(path);
    if (detailMatch) {
      return route.fulfill({ json: settlementDetailBody(Number(detailMatch[1])) });
    }
    return route.fulfill({ status: 404, json: { detail: "not mocked" } });
  });
  return { equityQueries, importBodies };
}

test.describe("S-09 回测列表 / 详情", () => {
  test("列表展示策略名/状态/进度；取消二次确认；详情分页与 K 线买卖点", async ({ page }) => {
    test.setTimeout(60_000);
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(800);
    await installMock(page, defaultMockState([A]));
    const calls = await installBacktestMock(page);
    await page.goto("/backtest");

    // 列表：策略名、中文状态、进度、默认 scope=mine
    const rows = page.getByTestId("backtest-run-row");
    await expect(rows).toHaveCount(2, { timeout: 15_000 });
    await expect(rows.filter({ hasText: "趋势策略A" })).toBeVisible();
    await expect(rows.filter({ hasText: "运行中的回测" })).toContainText("运行中");
    await expect(rows.filter({ hasText: "运行中的回测" })).toContainText("42%");
    expect(calls.listQueries[0]).toContain("scope=mine");

    // 取消：必须二次确认
    const runningRow = rows.filter({ hasText: "运行中的回测" });
    await runningRow.getByTestId("backtest-run-cancel").click();
    const cancelModal = page.getByTestId("backtest-cancel-modal");
    await expect(cancelModal).toBeVisible();
    await expect(cancelModal).toContainText("bt-running-002");
    expect(calls.cancelCalls).toHaveLength(0);
    await cancelModal.getByTestId("backtest-cancel-confirm").click();
    await expect.poll(() => calls.cancelCalls.length).toBe(1);

    // 详情：指标卡 / 分页成交 / K 线买卖点
    await rows.filter({ hasText: "趋势策略A" }).click();
    await expect(page.locator(".metric")).toHaveCount(6, { timeout: 15_000 });
    // R-11.12：周期真实值直接展示；旧报告缺适用性字段时换月次数带“历史未记录”标注，不用 - 冒充。
    await expect(page.getByTestId("backtest-meta-execution")).toContainText("1m");
    await expect(page.getByTestId("backtest-meta-signals")).toContainText("15m / 60m");
    await expect(page.getByTestId("backtest-meta-rolls")).toContainText("0（历史任务未记录适用性）");
    await expect(page.getByText("权益曲线", { exact: true })).toBeVisible();
    await expect(page.locator(".n-tabs-tab").filter({ hasText: "交易明细" })).toBeVisible();
    await expect(page.getByTestId("backtest-trades-total")).toHaveText("共 2 笔");
    await expect(page.getByTestId("backtest-trade-row")).toHaveCount(2);
    expect(calls.tradeQueries[0]).toContain("offset=0");
    expect(calls.tradeQueries[0]).toContain("limit=200");

    await page.locator(".n-tabs-tab").filter({ hasText: "K 线买卖点" }).click();
    await expect(page.locator("canvas").last()).toBeVisible({ timeout: 15_000 });
    // 黄线（默认 MA）已移除：KLineChart 显示未叠加指标
    await expect(page.getByText("未叠加指标")).toBeVisible();
    await shot(page, "s09-list-detail");

    // 亮色：权益曲线坐标轴/网格/线/提示框随 data-theme 重绘（V24）
    await page.locator(".n-tag").filter({ hasText: "暗色" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await page.locator(".equity-dom").hover({ position: { x: 240, y: 90 } });
    await page.waitForTimeout(400);
    await shot(page, "s09-detail-light-tooltip");
  });
});

test.describe("S-09 详情恢复", () => {
  test("报告失败可重试；点击当前任务/顶部刷新重新加载详情", async ({ page }) => {
    test.setTimeout(60_000);
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(800);
    await installMock(page, defaultMockState([A]));
    await installBacktestMock(page);

    // 后注册的 route 优先：第一次报告请求失败，之后恢复。
    let reportCalls = 0;
    let failuresLeft = 1;
    await page.route(/\/api\/backtest\/reports\//, (route) => {
      reportCalls += 1;
      if (failuresLeft > 0) {
        failuresLeft -= 1;
        return route.fulfill({ status: 500, json: { detail: "报告生成失败" } });
      }
      return route.fulfill({
        json: {
          run_id: RUN_OK.run_id,
          status: "SUCCEEDED",
          error: null,
          report: REPORT,
          trades: TRADES,
        },
      });
    });

    await page.goto("/backtest");
    const row = page.getByTestId("backtest-run-row").filter({ hasText: "趋势策略A" });
    await expect(row).toBeVisible({ timeout: 15_000 });
    await row.click();

    // 首次失败：详情错误带重试入口
    await expect(page.getByTestId("backtest-detail-error")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("backtest-detail-error")).toContainText("报告生成失败");
    await expect(page.getByTestId("backtest-detail-retry")).toBeVisible();
    await page.getByTestId("backtest-detail-retry").click();
    await expect(page.locator(".metric")).toHaveCount(6, { timeout: 15_000 });
    await expect(page.getByTestId("backtest-detail-error")).toHaveCount(0);

    // 点击当前任务也重新加载详情（不再被 selectedRunId === runId 短路）
    const afterRetry = reportCalls;
    await row.click();
    await expect.poll(() => reportCalls).toBeGreaterThan(afterRetry);

    // 顶部刷新同时重载列表与当前详情
    const beforeRefresh = reportCalls;
    await page.getByTestId("backtest-refresh").click();
    await expect.poll(() => reportCalls).toBeGreaterThan(beforeRefresh);
    await expect(page.locator(".metric")).toHaveCount(6);
    await shot(page, "s09-detail-refresh");
  });
});

test.describe("S-09 详情首包失败", () => {
  test("run 首包 500：错误与重试可见，空态不吞错误，点击重试恢复详情", async ({ page }) => {
    test.setTimeout(60_000);
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(800);
    await installMock(page, defaultMockState([A]));
    await installBacktestMock(page);

    // 后注册的 route 优先：只让 RUN_OK 的 run 首包失败；列表/报告/成交/权益正常。
    let runCalls = 0;
    let runFailuresLeft = 1;
    await page.route(/\/api\/backtest\/runs\/bt-ok-001(\?.*)?$/, async (route) => {
      runCalls += 1;
      if (runFailuresLeft > 0) {
        runFailuresLeft -= 1;
        await new Promise((resolve) => setTimeout(resolve, 300));
        return route.fulfill({ status: 500, json: { detail: "任务详情读取失败" } });
      }
      return route.fulfill({ json: RUN_OK });
    });

    await page.goto("/backtest");
    const detailCard = page.getByTestId("backtest-detail-card");
    const row = page.getByTestId("backtest-run-row").filter({ hasText: "趋势策略A" });
    await expect(row).toBeVisible({ timeout: 15_000 });
    await row.click();

    // 首包进行中：显示加载占位，不闪“选择左侧任务”空态
    await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
    await expect(detailCard.locator(".detail-loading-placeholder")).toBeVisible();
    await expect(detailCard).not.toContainText("选择左侧任务查看报告");

    // 首包失败：错误 + 重试必须可见；空态不得吞掉错误
    await expect(detailCard.getByTestId("backtest-detail-error")).toBeVisible({ timeout: 15_000 });
    await expect(detailCard.getByTestId("backtest-detail-error")).toContainText("任务详情读取失败");
    await expect(detailCard.getByTestId("backtest-detail-retry")).toBeVisible();
    await expect(detailCard).not.toContainText("选择左侧任务查看报告");
    await expect(detailCard.locator(".metric")).toHaveCount(0);
    await shot(page, "s09-first-run-error", FIX2_SHOT_DIR);

    // 重试恢复
    await detailCard.getByTestId("backtest-detail-retry").click();
    await expect(detailCard.locator(".metric")).toHaveCount(6, { timeout: 15_000 });
    await expect(detailCard.getByTestId("backtest-detail-error")).toHaveCount(0);
    expect(runCalls).toBeGreaterThanOrEqual(2);
    await shot(page, "s09-first-run-recovered", FIX2_SHOT_DIR);
  });
});

test.describe("S-09 切换任务失败", () => {
  test("切换任务 run 失败：开始切换即清空旧详情，旧标题/指标/曲线不冒充新任务", async ({ page }) => {
    test.setTimeout(60_000);
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(800);
    await installMock(page, defaultMockState([A]));
    await installBacktestMock(page);

    // 切换目标的首包延迟 400ms 后失败：留出断言窗口，证明“开始切换即清空”而不是失败后才清。
    let failNextRunning = true;
    await page.route(/\/api\/backtest\/runs\/bt-running-002(\?.*)?$/, async (route) => {
      if (failNextRunning) {
        failNextRunning = false;
        await new Promise((resolve) => setTimeout(resolve, 400));
        return route.fulfill({ status: 500, json: { detail: "新任务详情读取失败" } });
      }
      return route.fulfill({ json: { ...RUN_RUNNING, status: "CANCELLED", progress: 42 } });
    });

    await page.goto("/backtest");
    const detailCard = page.getByTestId("backtest-detail-card");
    const okRow = page.getByTestId("backtest-run-row").filter({ hasText: "趋势策略A" });
    await expect(okRow).toBeVisible({ timeout: 15_000 });
    await okRow.click();
    await expect(detailCard.locator(".metric")).toHaveCount(6, { timeout: 15_000 });
    await expect(detailCard).toContainText("bt-ok-001");

    // 切到 RUN_RUNNING（其详情请求会失败）
    const runningRow = page.getByTestId("backtest-run-row").filter({ hasText: "运行中的回测" });
    await runningRow.click();
    // 一次性断言（非自动等待）：请求尚未返回时旧详情就必须已经消失
    await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
    expect(await detailCard.getByText("bt-ok-001").count()).toBe(0);
    expect(await detailCard.getByText("趋势策略A").count()).toBe(0);
    expect(await detailCard.locator(".metric-value").filter({ hasText: "12.5%" }).count()).toBe(0);
    expect(await detailCard.locator(".equity-dom").count()).toBe(0);

    // 失败提示 + 重试可见
    await expect(detailCard.getByTestId("backtest-detail-error")).toBeVisible({ timeout: 15_000 });
    await expect(detailCard.getByTestId("backtest-detail-error")).toContainText("新任务详情读取失败");
    await expect(detailCard.getByTestId("backtest-detail-retry")).toBeVisible();
    await expect(detailCard.getByText("bt-ok-001")).toHaveCount(0);
    await expect(detailCard.locator(".equity-dom")).toHaveCount(0);
    await shot(page, "s09-switch-run-fail-cleared", FIX2_SHOT_DIR);

    // 重试后展示新任务，不残留旧任务
    await detailCard.getByTestId("backtest-detail-retry").click();
    await expect(detailCard).toContainText("bt-running-002", { timeout: 15_000 });
    await expect(detailCard.getByText("bt-ok-001")).toHaveCount(0);
    await expect(detailCard.getByText("趋势策略A")).toHaveCount(0);
    await shot(page, "s09-switch-run-fail-recovered", FIX2_SHOT_DIR);
  });
});

test.describe("S-09 新建回测", () => {
  test("弹窗 620 单列、品种分组默认选、参数按 schema 渲染（无 JSON）", async ({ page }) => {
    test.setTimeout(60_000);
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(800);
    await installMock(page, defaultMockState([A]));
    await installBacktestMock(page);
    await page.goto("/backtest");

    await page.getByTestId("backtest-create").click();
    const modal = page.getByTestId("backtest-create-modal");
    await expect(modal).toBeVisible();
    // 宽度用 computed style：避开 modal 缩放入场动画期间 boundingBox 偏小
    const width = await modal.evaluate((el) => Number.parseFloat(getComputedStyle(el).width));
    expect(width).toBeGreaterThanOrEqual(560);
    expect(width).toBeLessThanOrEqual(660);

    // 品种树：散户组高/中评级默认选中（liquidity_meta.default_symbols），LOW 默认不选
    const selector = modal.getByTestId("backtest-instrument-select");
    await expect(selector).toBeVisible();
    await expect(selector).toContainText("rb");
    await expect(selector).toContainText("cu");
    // 展开分组浮层后按勾选状态断言：高/中已选，LOW 默认不选
    await selector.locator(".n-base-selection").click({ position: { x: 6, y: 6 } });
    const treeMenu = page.locator(".n-tree-select-menu");
    await expect(treeMenu).toBeVisible();
    await expect(treeMenu).toContainText("散户可做（4）");
    await expect(treeMenu).toContainText("数据不足（1）");
    await expect(treeMenu).not.toContainText("NO_GATE");
    await expect(treeMenu.locator(".n-tree-node").filter({ hasText: "散户可做" })).toHaveCount(1);
    await expect(treeMenu.locator(".n-tree-node").filter({ hasText: "rb · 螺纹钢" }).locator(".n-checkbox--checked")).toHaveCount(1);
    await expect(treeMenu.locator(".n-tree-node").filter({ hasText: "cu · 沪铜" }).locator(".n-checkbox--checked")).toHaveCount(1);
    await expect(treeMenu.locator(".n-tree-node").filter({ hasText: "i · 铁矿石" }).locator(".n-checkbox--checked")).toHaveCount(0);
    await page.keyboard.press("Escape");

    // 选择用户策略 → 固定最新版本的 schema 参数表单（无版本下拉、无 JSON 文本域）
    await modal.getByTestId("backtest-strategy-select").click();
    await page.locator(".n-base-select-option").filter({ hasText: "趋势策略A" }).click();
    await expect(modal.getByTestId("backtest-version-select")).toHaveCount(0);
    await expect(modal.getByText("快线周期", { exact: true })).toBeVisible({ timeout: 10_000 });
    await expect(modal.locator("textarea")).toHaveCount(0);
    await expect(modal).not.toContainText("参数（JSON");
    await expect(modal.getByTestId("backtest-param-form")).toBeVisible();

    // 风险参数拆成两个独立字段：各自 label + 说明，不靠 placeholder 区分
    await expect(modal.getByText("单笔风险比例", { exact: true })).toBeVisible();
    await expect(modal.getByText("止损倍数", { exact: true })).toBeVisible();
    await expect(modal).not.toContainText("单笔风险比例 / 止损倍数");
    await expect(modal.getByTestId("backtest-risk-pct")).toBeVisible();
    await expect(modal.getByTestId("backtest-stop-multiplier")).toBeVisible();
    await expect(modal).toContainText("每笔交易允许亏损的账户权益占比");
    await expect(modal).toContainText("止损距离 = ATR × 倍数");
    await shot(page, "s09-create-modal");
    // 风险字段在弹窗滚动区下方：滚动到“止损倍数”后单独留证（两个独立字段 + 提示同屏）
    await modal.getByTestId("backtest-stop-multiplier").scrollIntoViewIfNeeded();
    await shot(page, "s09-create-modal-risk");
  });
});

test.describe("S-10 结算导入 / 权益曲线 / 指标", () => {
  test("13 指标卡 + hover 公式 + 缺失 -- + 日期范围 + 文件读取后 import-auto", async ({ page }) => {
    test.setTimeout(60_000);
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(800);
    await installMock(page, defaultMockState([A]));
    const settlementCalls = await installSettlementMock(page);
    await page.goto("/settlements");

    await expect(page.getByTestId("settlement-row")).toHaveCount(1, { timeout: 15_000 });
    // 13 张指标卡；profit_factor 缺失显示 --（不是 0）
    await expect(page.getByTestId("settlements-metrics").locator(".metric")).toHaveCount(13);
    await expect(page.getByTestId("settlement-metric-profit_factor")).toHaveText(/--/);
    await expect(page.getByTestId("settlement-metric-total_pnl")).toContainText("+12,345.67");
    await expect(page.getByTestId("settlement-metric-total_return")).toContainText("+12.34%");
    await shot(page, "s10-equity-metrics");

    // hover 公式
    await page.getByTestId("settlement-metric-profit_factor").hover();
    await expect(page.locator(".metric-formula")).toContainText("盈亏比 = 平仓盈利总和");

    // 日期范围
    await page.getByTestId("settlements-range").click();
    await page.locator(".n-base-select-option").filter({ hasText: "近 1 月" }).click();
    await expect.poll(() => settlementCalls.equityQueries.some((item) => item.includes("start="))).toBe(true);

    // 亮色：曲线坐标轴/网格/线/提示框随主题重绘（V24）
    await page.locator(".n-tag").filter({ hasText: "暗色" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await page.getByTestId("settlements-equity-chart").hover({ position: { x: 220, y: 90 } });
    await page.waitForTimeout(400);
    await shot(page, "s10-equity-light-tooltip");

    // 导入：文件读取后提交文本，不做 multipart
    await page.getByTestId("settlements-import").click();
    const modal = page.getByTestId("settlements-import-modal");
    await expect(modal).toBeVisible();
    const width = await modal.evaluate((el) => Number.parseFloat(getComputedStyle(el).width));
    expect(width).toBeGreaterThanOrEqual(560);
    expect(width).toBeLessThanOrEqual(660);
    await expect(modal.locator("textarea")).toHaveCount(0);

    await modal.getByTestId("settlements-import-file-input").setInputFiles({
      name: "settlement-20261110.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("客户权益 1010000.00\n持仓明细\n| rb2701 | 多 | 1 |", "utf-8"),
    });
    await expect(modal).toContainText("settlement-20261110.txt");
    await modal.getByTestId("settlements-import-submit").click();
    const result = page.getByTestId("settlements-import-result");
    await expect(result).toBeVisible({ timeout: 15_000 });
    await expect(result).toContainText("CTP 标准文本");
    expect(settlementCalls.importBodies).toHaveLength(1);
    expect(String(settlementCalls.importBodies[0].text)).toContain("客户权益");
    expect(typeof settlementCalls.importBodies[0].account_id).toBe("number");
    await shot(page, "s10-import-result");
  });
});

test.describe("S-10 账号切换竞态", () => {
  test("切换账号后旧结算列表响应丢弃，不覆盖新账号数据", async ({ page }) => {
    test.setTimeout(60_000);
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(800);
    const B = mockAccount(102, "E2E-C1-B", false);
    await installMock(page, defaultMockState([A, B]));

    const recordA = {
      ...SETTLEMENT_RECORD,
      id: 7,
      account_id: 101,
      date: "2026-11-09T00:00:00+08:00",
      source: "ctp:101",
    };
    const recordB = {
      ...SETTLEMENT_RECORD,
      id: 8,
      account_id: 102,
      date: "2026-11-10T00:00:00+08:00",
      source: "ctp:102",
    };

    // 后注册的 route 优先：A 列表请求延迟 2s，B 立即返回。
    await page.route("**/api/trading/settlements**", async (route) => {
      const url = new URL(route.request().url());
      const path = url.pathname;
      if (path === "/api/trading/settlements/equity-curve") {
        const accountId = Number(url.searchParams.get("account_id"));
        return route.fulfill({
          json: {
            account_id: accountId,
            range: { start: "2026-11-10", end: "2026-11-10" },
            points: [{ date: "2026-11-10", equity: accountId === 101 ? "1000000" : "2000000" }],
            metrics: EQUITY_METRICS,
            missing: { days_without_equity: 0, insufficient_points: false },
            metrics_source: "settlements",
          },
        });
      }
      if (path === "/api/trading/settlements") {
        const accountId = Number(url.searchParams.get("account_id"));
        if (accountId === 101) await new Promise((resolve) => setTimeout(resolve, 2000));
        return route.fulfill({
          json: {
            settlements: [accountId === 101 ? recordA : recordB],
            account_id: accountId,
            aggregate: false,
          },
        });
      }
      const detailMatch = /^\/api\/trading\/settlements\/(\d+)$/.exec(path);
      if (detailMatch) {
        return route.fulfill({ json: settlementDetailBody(Number(detailMatch[1])) });
      }
      return route.fulfill({ status: 404, json: { detail: "not mocked" } });
    });

    await page.goto("/settlements");
    // 默认 Tab 是“权益”；结算记录断言前先切到“结算记录”。
    await page.locator(".n-tabs-tab").filter({ hasText: "结算记录" }).click();
    // 等账号切换器就绪后，在 A 的慢响应返回前切到 B
    await expect(page.getByTestId("account-switcher")).toBeVisible({ timeout: 15_000 });
    await switchViaTopBar(page, "E2E-C1-B");

    const rows = page.getByTestId("settlement-row");
    await expect(rows).toHaveCount(1, { timeout: 15_000 });
    await expect(rows.first()).toContainText("2026-11-10");
    await expect(rows.first()).toContainText("E2E-C1-B");

    // 越过 A 的延迟窗口：旧响应不得覆盖 B
    await page.waitForTimeout(2500);
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText("2026-11-10");
    await expect(rows.first()).not.toContainText("2026-11-09");
    await shot(page, "s10-account-switch-race");
  });
});
