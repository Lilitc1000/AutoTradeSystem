/** E2E：回测多周期扫描 + 报告 meta（R-11.9 / R-11.12）。
 *
 *  真实 Chromium + 归纳为「扫描表单/请求/结果/失败列表」与「报告三态」两条走查：
 *  - 多信号周期（checkbox）+ 单执行周期；慢执行只提示、不阻断；空信号在前端中文阻断；
 *  - 请求含 signal_intervals/execution_interval，不含旧 interval；
 *  - 结果行同时标注信号/执行周期，失败候选独立列表，pending 统计用中文标签；
 *  - 旧响应缺失 pending_stats 显示“未记录”，不以 0 冒充；
 *  - 报告 meta 显示执行/信号/换月三态；历史缺失显示「不适用（历史任务未记录）」。
 *
 *  业务接口全部 route mock，不依赖真实回测数据/CTP；截图写入 ui_audit 指定目录。
 */
import { expect, test, type Locator, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";
import { SCAN_STRATEGY_ID, scanStrategyDetail } from "../helpers/backtest_scan";

const SHOT_DIR = resolveShotDir(process.env.UI_SHOT_DIR, "batch3-backtest");

const INSTRUMENTS = {
  instruments: [
    { symbol: "rb", name: "螺纹钢", exchange: "SHFE", liquidity_group: "RETAIL", default_selected: true },
    { symbol: "ag", name: "白银", exchange: "SHFE", liquidity_group: "RETAIL", default_selected: true },
  ],
  liquidity_meta: { stale: false, default_symbols: ["rb", "ag"] },
};

function runSummary(runId: string, overrides: Record<string, unknown> = {}) {
  return {
    run_id: runId,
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
    created_at: "2026-12-01T02:00:00",
    start_date: "2025-01-01",
    end_date: "2025-11-30",
    started_at: "2026-12-01T02:00:00",
    finished_at: "2026-12-01T02:05:00",
    ...overrides,
  };
}

/** 扫描入口资格查询；所有扫描用例必须 mock，避免打到真实策略接口。 */
async function mockCodeStrategy(page: Page, strategyId = SCAN_STRATEGY_ID): Promise<void> {
  await page.route(new RegExp(`/api/strategies/${strategyId}$`), (route) =>
    route.fulfill({ json: { ...scanStrategyDetail(strategyId) } }),
  );
}

function reportBody(runId: string, config: Record<string, unknown>) {
  return {
    run_id: runId,
    status: "SUCCEEDED",
    error: null,
    report: {
      run_id: runId,
      config,
      metrics: {
        total_return_pct: "1.2",
        max_drawdown_pct: "-0.4",
        sharpe: "1.1",
        win_rate_pct: "55",
        trade_count: "2",
      },
      signal_stats: {},
      equity_points: 0,
      trade_count: 0,
      created_at: "2026-12-01T02:05:00",
    },
    trades: [],
  };
}

/** 已完成任务的权益曲线来自 `/equity`（Parquet），不是 report.equity_points。 */
function equityPoints(): { ts: string; equity: string }[] {
  return Array.from({ length: 12 }, (_, index) => ({
    ts: `2025-01-${String(index + 1).padStart(2, "0")}T09:00:00`,
    equity: String(1_000_000 + index * 2_500),
  }));
}

async function scrollScanToBottom(modal: Locator): Promise<void> {
  await modal
    .getByTestId("backtest-scan-scroll")
    .evaluate((element) => {
      element.scrollTop = element.scrollHeight;
    });
  await modal.page().waitForTimeout(120);
}

async function scrollScanToTop(modal: Locator): Promise<void> {
  await modal
    .getByTestId("backtest-scan-scroll")
    .evaluate((element) => {
      element.scrollTop = 0;
    });
  await modal.page().waitForTimeout(120);
}

async function scrollScanToResults(modal: Locator): Promise<void> {
  await expect(modal.getByTestId("backtest-scan-results-view")).toBeVisible();
  await modal.getByTestId("backtest-scan-scroll").evaluate((element) => {
    element.scrollTop = 0;
  });
  await modal.page().waitForTimeout(120);
}

/** 弹窗滚动区顶部；配置/结果切换后必须为 0（不能保留上次滚动残留）。 */
async function scanScrollTop(modal: Locator): Promise<number> {
  return modal.getByTestId("backtest-scan-scroll").evaluate((element) => element.scrollTop);
}

/** 失败候选的“下一步”必须真实落在滚动视口内，且滚动区底边不得与 footer 重叠。 */
async function expectFailureNextFullyVisible(modal: Locator): Promise<void> {
  const scroll = modal.getByTestId("backtest-scan-scroll");
  const next = modal.getByTestId("backtest-scan-failure-next");
  const footer = modal.locator(".n-card__footer");
  await expect(next).toBeVisible();
  const [scrollBox, nextBox, footerBox] = await Promise.all([
    scroll.boundingBox(),
    next.boundingBox(),
    footer.boundingBox(),
  ]);
  expect(scrollBox).not.toBeNull();
  expect(nextBox).not.toBeNull();
  expect(footerBox).not.toBeNull();
  if (scrollBox && nextBox && footerBox) {
    expect(nextBox.y + nextBox.height).toBeLessThanOrEqual(scrollBox.y + scrollBox.height + 1);
    expect(scrollBox.y + scrollBox.height).toBeLessThanOrEqual(footerBox.y + 1);
  }
}

/** toast 必须整体位于账号选择器下方（1280/760 都不遮挡）。 */
async function expectToastBelowAccountSwitcher(page: Page): Promise<void> {
  const message = page.locator(".n-message").first();
  await expect(message).toBeVisible();
  const switcher = page.getByTestId("account-switcher");
  const [switcherBox, messageBox] = await Promise.all([
    switcher.boundingBox(),
    message.boundingBox(),
  ]);
  expect(switcherBox).not.toBeNull();
  expect(messageBox).not.toBeNull();
  if (switcherBox && messageBox) {
    expect(messageBox.y).toBeGreaterThanOrEqual(switcherBox.y + switcherBox.height);
  }
}

async function shot(page: Page, name: string): Promise<void> {
  await page.waitForTimeout(250);
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png` });
}

async function openRun(page: Page, runId: string): Promise<void> {
  const row = page.locator(".run-item").filter({ hasText: runId });
  await expect(row).toBeVisible();
  await row.click();
  await expect(page.getByRole("button", { name: "导出 JSON" })).toBeVisible();
}

test.describe("回测多周期扫描", () => {
  test("多信号周期 + 单执行周期：候选/请求/结果两周期/失败列表", async ({ page }) => {
    test.setTimeout(60_000);
    await login(page);
    await mockCodeStrategy(page);

    const runId = "bt-multi-scan";
    const run = runSummary(runId);
    const scanResponses: Record<string, unknown>[] = [];
    await page.route(/\/api\/backtest\/runs(\?.*)?$/, (route) =>
      route.fulfill({ json: { runs: [run] } }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${runId}$`), (route) =>
      route.fulfill({ json: run }),
    );
    await page.route(new RegExp(`/api/backtest/reports/${runId}$`), (route) =>
      route.fulfill({
        json: reportBody(runId, {
          strategy_type: "USER",
          params: { fast_window: 10, slow_window: 30, atr_window: 20 },
        }),
      }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${runId}/trades`), (route) =>
      route.fulfill({ json: { run_id: runId, total: 0, trades: [] } }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${runId}/equity`), (route) =>
      route.fulfill({ json: { run_id: runId, points: [] } }),
    );
    await page.route("**/api/market/instruments**", (route) =>
      route.fulfill({ json: INSTRUMENTS }),
    );
    await page.route(/\/api\/backtest\/scan$/, async (route) => {
      scanResponses.push((route.request().postDataJSON() as Record<string, unknown>) ?? {});
      await route.fulfill({
        json: {
          signal_intervals: ["15m", "day"],
          execution_interval: "5m",
          grid: { fast_window: ["5", "10"] },
          candidate_count: 4,
          evaluated_count: 4,
          partial: true,
          results: [
            {
              candidate_index: 0,
              signal_interval: "15m",
              execution_interval: "5m",
              params: { fast_window: "5", slow_window: "30", atr_window: "20" },
              total_return_pct: "1.2345",
              max_drawdown_pct: "-2.3456",
              sharpe: "0.9876",
              round_trips: 12,
            },
            {
              candidate_index: 2,
              signal_interval: "day",
              execution_interval: "5m",
              params: { fast_window: "5", slow_window: "30", atr_window: "20" },
              total_return_pct: "0.5",
              max_drawdown_pct: "-1.1",
              sharpe: "0.6",
              round_trips: 4,
            },
            {
              candidate_index: 1,
              signal_interval: "15m",
              execution_interval: "5m",
              params: { fast_window: "10", slow_window: "30", atr_window: "20" },
              total_return_pct: "0.8",
              max_drawdown_pct: "-1.5",
              sharpe: "0.7",
              round_trips: 8,
            },
          ],
          failures: [
            {
              candidate_index: 3,
              signal_interval: "day",
              execution_interval: "5m",
              params: { fast_window: "10", slow_window: "30", atr_window: "20" },
              code: "CANDIDATE_FAILED",
              message: "候选回测执行异常（引擎内部错误）",
            },
          ],
          pending_stats: {
            created: 0,
            pending: 0,
            confirmed: 0,
            filled: 0,
            executed: 0,
            invalidated: 0,
            expired: 0,
            superseded: 0,
            cancelled_reverse: 0,
            cancelled_roll: 0,
            risk_rejected: 0,
            rejected: 0,
            skipped: 0,
            cancelled: 0,
            replaced: 0,
          },
        },
      });
    });

    await page.goto("/backtest");
    await openRun(page, runId);
    await page.getByRole("button", { name: "参数扫描" }).click();
    const modal = page.getByTestId("backtest-scan-modal");
    await expect(modal.getByRole("heading", { name: "参数扫描", exact: true })).toBeVisible();

    // 至少 2 个信号周期可选；默认 day，追加 15m 后候选 = 2 × 3 = 6。
    await expect(modal.getByTestId("backtest-scan-signal-15m")).toBeVisible();
    await expect(modal.getByTestId("backtest-scan-signal-day")).toBeVisible();
    // 配置视图打开时滚动复位到顶（不能保留上次残留）。
    await expect.poll(() => scanScrollTop(modal)).toBe(0);
    await modal.getByTestId("backtest-scan-signal-15m").click();
    await expect(modal.getByTestId("backtest-scan-candidate-count")).toContainText("候选 6 组");
    // 候选组合必须完整渲染（不能被滚动残留/高度裁切成空白）。
    await expect(modal.getByTestId("backtest-scan-candidate-preview")).toBeVisible();
    await expect(modal.getByTestId("backtest-scan-candidate-count")).toContainText("候选 6 组");

    // P0：滚动到底后 footer 不得遮挡“基础参数”末行；覆盖 1280/1440/760 三种宽度。
    await scrollScanToBottom(modal);
    await shot(page, "scan-form-multitimeframe");
    await page.setViewportSize({ width: 1440, height: 900 });
    await scrollScanToBottom(modal);
    await shot(page, "scan-form-multitimeframe-1440");
    await page.setViewportSize({ width: 760, height: 900 });
    // 760 配置顶 + 候选区各补一张：先验证回顶，再滚到候选组合确认不是空白/裁切。
    await scrollScanToTop(modal);
    await expect.poll(() => scanScrollTop(modal)).toBe(0);
    await shot(page, "scan-form-top-760");
    await modal.getByTestId("backtest-scan-candidate-preview").scrollIntoViewIfNeeded();
    await expect(modal.getByTestId("backtest-scan-candidate-count")).toContainText("候选 6 组");
    await expect(modal.getByTestId("backtest-scan-candidate-preview")).toBeVisible();
    await shot(page, "scan-form-candidates-760");
    await scrollScanToBottom(modal);
    await shot(page, "scan-form-multitimeframe-760");
    await page.setViewportSize({ width: 1280, height: 720 });

    // 慢执行：默认执行 day 慢于 15m，只提示、不阻断（不再要求 422/前端拦截）。
    const slowNotice = modal.getByTestId("backtest-scan-slow-execution-notice");
    await expect(slowNotice).toContainText("等待下一根执行 bar");
    await expect(slowNotice).toContainText("重新确认");
    await expect(slowNotice).toContainText("不承诺立即成交");
    await expect(modal.getByTestId("backtest-scan-interval-error")).toHaveCount(0);
    expect(scanResponses.length).toBe(0);
    await slowNotice.scrollIntoViewIfNeeded();
    await shot(page, "scan-slow-execution-notice");

    // 执行周期 5m 真实参与成交；提交请求含新契约字段、无旧 interval。
    await modal.getByTestId("backtest-scan-execution-interval").click();
    await page.locator(".n-base-select-option").filter({ hasText: /^5 分钟$/ }).click();
    await expect(slowNotice).toHaveCount(0);
    await modal.getByTestId("backtest-scan-grid-values-0").locator("input").fill("5, 10");
    await modal.getByRole("button", { name: "开始扫描" }).click();
    await expect(modal.getByTestId("backtest-scan-summary")).toContainText("执行周期 5m");
    await expect(modal.getByTestId("backtest-scan-summary")).toContainText("候选 4 组");
    await expect(modal.getByTestId("backtest-scan-summary")).toContainText("成功 3");
    await expect(modal.getByTestId("backtest-scan-summary")).toContainText("失败 1");
    expect(scanResponses.length).toBe(1);
    expect(scanResponses[0].signal_intervals).toEqual(["15m", "day"]);
    expect(scanResponses[0].execution_interval).toBe("5m");
    expect(scanResponses[0]).not.toHaveProperty("interval");

    // 快执行（执行 5m 不慢于任一信号周期）：整组显示“不适用”，不渲染 14 项 0。
    const pendingStats = modal.getByTestId("backtest-scan-pending-stats");
    await expect(pendingStats).toContainText("慢执行待成交统计");
    await expect(pendingStats).toContainText("不适用（本次无慢执行组合）");
    await expect(modal.getByTestId("backtest-scan-pending-created")).toHaveCount(0);
    await expect(modal.getByTestId("backtest-scan-pending-missing")).toHaveCount(0);

    // 有失败候选时 toast 必须是警告语义，不能仍提示“扫描完成”成功。
    await expect(page.locator(".n-message")).toContainText("部分成功");
    // 1280 宽下 toast 已在顶栏下方，不得压住账号选择器。
    await expectToastBelowAccountSwitcher(page);

    const rows = modal.getByTestId("backtest-scan-result-row");
    await expect(rows).toHaveCount(3);
    await expect(rows.first()).toContainText("15m → 5m");
    await expect(rows.nth(1)).toContainText("day → 5m");
    await expect(modal.getByTestId("backtest-scan-failures")).toContainText(
      "候选回测执行异常",
    );
    // 失败候选必须给出下一步，且不得把预检“样本不足”伪装成候选失败。
    await expect(modal.getByTestId("backtest-scan-failure-next")).toContainText(
      "调整回测区间",
    );

    // 1280×720 高视口：滚到底时 footer 不得裁掉失败列表最后一行/下一步提示。
    await scrollScanToBottom(modal);
    await expectFailureNextFullyVisible(modal);
    await shot(page, "scan-results-multitimeframe-1280-bottom");

    // 结果表在弹窗内部滚动区；截图覆盖摘要、全部候选与失败列表。
    await scrollScanToResults(modal);
    await shot(page, "scan-results-multitimeframe");
    await page.setViewportSize({ width: 1440, height: 900 });
    await scrollScanToResults(modal);
    await shot(page, "scan-results-multitimeframe-1440");
    await page.setViewportSize({ width: 760, height: 900 });
    // 760 下补结果底部图：失败候选与“下一步”完整可见，footer 不覆盖。
    await scrollScanToBottom(modal);
    await expectFailureNextFullyVisible(modal);
    await shot(page, "scan-results-multitimeframe-760-bottom");
    await scrollScanToResults(modal);
    await shot(page, "scan-results-multitimeframe-760");

    // P1：结果视图可返回配置并重新扫描；切换后配置滚动必须复位到顶部。
    await modal.getByTestId("backtest-scan-back").click();
    await expect(modal.getByTestId("backtest-scan-config-view")).toBeVisible();
    await expect.poll(() => scanScrollTop(modal)).toBe(0);
    await expect(modal.getByTestId("backtest-scan-candidate-preview")).toBeVisible();
    await expect(modal.getByRole("button", { name: "开始扫描" })).toBeVisible();
    await modal.getByRole("button", { name: "开始扫描" }).click();
    await expect(modal.getByTestId("backtest-scan-results-view")).toBeVisible();
    expect(scanResponses.length).toBe(2);

    // 760 窄屏 toast 下移，同样不遮挡账号选择器。
    await expectToastBelowAccountSwitcher(page);
  });

  test("慢执行允许提交：请求发出，结果展示 pending 统计中文标签", async ({ page }) => {
    test.setTimeout(60_000);
    await login(page);
    await mockCodeStrategy(page);

    const runId = "bt-slow-scan";
    const run = runSummary(runId);
    const scanResponses: Record<string, unknown>[] = [];
    await page.route(/\/api\/backtest\/runs(\?.*)?$/, (route) =>
      route.fulfill({ json: { runs: [run] } }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${runId}$`), (route) =>
      route.fulfill({ json: run }),
    );
    await page.route(new RegExp(`/api/backtest/reports/${runId}$`), (route) =>
      route.fulfill({
        json: reportBody(runId, {
          strategy_type: "USER",
          params: { fast_window: 10, slow_window: 30, atr_window: 20 },
        }),
      }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${runId}/trades`), (route) =>
      route.fulfill({ json: { run_id: runId, total: 0, trades: [] } }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${runId}/equity`), (route) =>
      route.fulfill({ json: { run_id: runId, points: [] } }),
    );
    await page.route("**/api/market/instruments**", (route) =>
      route.fulfill({ json: INSTRUMENTS }),
    );
    await page.route(/\/api\/backtest\/scan$/, async (route) => {
      scanResponses.push((route.request().postDataJSON() as Record<string, unknown>) ?? {});
      await route.fulfill({
        json: {
          signal_intervals: ["15m", "day"],
          execution_interval: "day",
          grid: { fast_window: ["5"] },
          candidate_count: 2,
          evaluated_count: 2,
          partial: false,
          results: [
            {
              candidate_index: 0,
              signal_interval: "15m",
              execution_interval: "day",
              params: { fast_window: "5", slow_window: "30", atr_window: "20" },
              total_return_pct: "1.0",
              max_drawdown_pct: "-0.5",
              sharpe: "0.8",
              round_trips: 3,
              pending_stats: { created: 3, confirmed: 2, executed: 2, expired: 1 },
            },
            {
              candidate_index: 1,
              signal_interval: "day",
              execution_interval: "day",
              params: { fast_window: "5", slow_window: "30", atr_window: "20" },
              total_return_pct: "0.5",
              max_drawdown_pct: "-0.3",
              sharpe: "0.6",
              round_trips: 2,
              pending_stats: { created: 0, confirmed: 0, executed: 0, expired: 0 },
            },
          ],
          failures: [],
          pending_stats: {
            created: 3,
            pending: 0,
            confirmed: 2,
            filled: 2,
            executed: 2,
            invalidated: 0,
            expired: 1,
            superseded: 0,
            cancelled_reverse: 0,
            cancelled_roll: 0,
            risk_rejected: 0,
            rejected: 0,
            cancelled: 0,
            replaced: 0,
          },
        },
      });
    });

    await page.goto("/backtest");
    await openRun(page, runId);
    await page.getByRole("button", { name: "参数扫描" }).click();
    const modal = page.getByTestId("backtest-scan-modal");

    // 加入 15m 信号后，默认 day 执行即慢执行：只提示，不阻断。
    await modal.getByTestId("backtest-scan-signal-15m").click();
    await modal.getByTestId("backtest-scan-grid-values-0").locator("input").fill("5");
    await expect(modal.getByTestId("backtest-scan-slow-execution-notice")).toBeVisible();
    await modal.getByRole("button", { name: "开始扫描" }).click();

    await expect(modal.getByTestId("backtest-scan-summary")).toContainText("执行周期 day");
    expect(scanResponses.length).toBe(1);
    expect(scanResponses[0].execution_interval).toBe("day");
    expect(scanResponses[0].signal_intervals).toEqual(["15m", "day"]);
    expect(scanResponses[0]).not.toHaveProperty("interval");

    const pending = modal.getByTestId("backtest-scan-pending-stats");
    await expect(pending).toContainText("慢执行待成交统计");
    await expect(modal.getByTestId("backtest-scan-pending-created")).toContainText("3");
    await expect(modal.getByTestId("backtest-scan-pending-executed")).toContainText("2");
    await expect(modal.getByTestId("backtest-scan-pending-expired")).toContainText("1");
    await expect(modal.getByTestId("backtest-scan-pending-risk_rejected")).toContainText("0");
    await expect(modal.getByTestId("backtest-scan-pending-risk_rejected")).toHaveClass(/is-zero/);
    // 旧响应缺失字段显示“不适用”并置灰，不用 0 冒充真实统计。
    await expect(modal.getByTestId("backtest-scan-pending-skipped")).toContainText("不适用");
    await expect(modal.getByTestId("backtest-scan-pending-skipped")).toHaveClass(/is-missing/);
    await expect(modal.getByTestId("backtest-scan-pending-missing")).toHaveCount(0);

    await scrollScanToResults(modal);
    await shot(page, "scan-slow-execution-results");
  });

  test("数据预检缺失返回 422：错误文案与下一步提示，不伪装成候选失败", async ({ page }) => {
    test.setTimeout(60_000);
    await login(page);
    await mockCodeStrategy(page);

    const runId = "bt-precheck-missing";
    const run = runSummary(runId);
    await page.route(/\/api\/backtest\/runs(\?.*)?$/, (route) =>
      route.fulfill({ json: { runs: [run] } }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${runId}$`), (route) =>
      route.fulfill({ json: run }),
    );
    await page.route(new RegExp(`/api/backtest/reports/${runId}$`), (route) =>
      route.fulfill({
        json: reportBody(runId, {
          strategy_type: "USER",
          params: { fast_window: 10, slow_window: 30, atr_window: 20 },
        }),
      }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${runId}/trades`), (route) =>
      route.fulfill({ json: { run_id: runId, total: 0, trades: [] } }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${runId}/equity`), (route) =>
      route.fulfill({ json: { run_id: runId, points: equityPoints() } }),
    );
    await page.route("**/api/market/instruments**", (route) =>
      route.fulfill({ json: INSTRUMENTS }),
    );
    await page.route(/\/api\/backtest\/scan$/, (route) =>
      route.fulfill({
        status: 422,
        json: {
          detail: {
            code: "SCAN_DATA_MISSING",
            message:
              "品种 rb 在 2025-09-01 至 2025-09-03 内 15m 历史数据不足（12 根，至少需要 200 根）",
            context: { symbol: "rb", interval: "15m", cycle: "signal" },
          },
        },
      }),
    );

    await page.goto("/backtest");
    await openRun(page, runId);
    await page.getByRole("button", { name: "参数扫描" }).click();
    const modal = page.getByTestId("backtest-scan-modal");
    await modal.getByTestId("backtest-scan-signal-15m").click();
    await modal.getByTestId("backtest-scan-execution-interval").click();
    await page.locator(".n-base-select-option").filter({ hasText: /^5 分钟$/ }).click();
    await modal.getByRole("button", { name: "开始扫描" }).click();

    // 预检错误进入结果视图，而不是留在配置表单尾部。
    await expect(modal.getByTestId("backtest-scan-results-view")).toBeVisible();
    const error = modal.getByTestId("backtest-scan-error");
    await expect(error).toContainText("15m 历史数据不足");
    await expect(error).toContainText("调整回测区间");
    await expect(modal.getByTestId("backtest-scan-summary")).toHaveCount(0);
    await expect(modal.getByTestId("backtest-scan-failures")).toHaveCount(0);
    await scrollScanToTop(modal);
    await shot(page, "scan-precheck-data-missing");

    // 预检错误仍可回到配置修改。
    await modal.getByTestId("backtest-scan-back").click();
    await expect(modal.getByTestId("backtest-scan-config-view")).toBeVisible();
    await expect(modal.getByTestId("backtest-scan-instruments")).toBeVisible();
  });
});

test.describe("回测报告 meta 三态", () => {
  test("新报告显示执行/信号/换月三态；历史报告显示不适用（历史任务未记录）", async ({ page }) => {
    test.setTimeout(60_000);
    await login(page);
    await mockCodeStrategy(page);
    await mockCodeStrategy(page, "STRAT-A");

    const newRunId = "bt-meta-new";
    const legacyRunId = "bt-meta-legacy";
    const newRun = runSummary(newRunId, { interval_minutes: 5 });
    const legacyRun = runSummary(legacyRunId, {
      strategy_id: "STRAT-A",
      strategy_name: "历史策略",
      interval_minutes: 1440,
    });

    await page.route(/\/api\/backtest\/runs(\?.*)?$/, (route) =>
      route.fulfill({ json: { runs: [newRun, legacyRun] } }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${newRunId}$`), (route) =>
      route.fulfill({ json: newRun }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${legacyRunId}$`), (route) =>
      route.fulfill({ json: legacyRun }),
    );
    await page.route(new RegExp(`/api/backtest/reports/${newRunId}$`), (route) =>
      route.fulfill({
        json: reportBody(newRunId, {
          strategy_type: "USER",
          execution_interval: "5m",
          signal_intervals: ["15m", "day"],
          execution_interval_applicable: true,
          signal_intervals_applicable: true,
          roll_count: 3,
          roll_executed_count: 2,
          roll_applicable: true,
          roll_status: "APPLIED",
          roll_reason: "",
        }),
      }),
    );
    await page.route(new RegExp(`/api/backtest/reports/${legacyRunId}$`), (route) =>
      route.fulfill({ json: reportBody(legacyRunId, { strategy_name: "历史策略" }) }),
    );
    for (const runId of [newRunId, legacyRunId]) {
      await page.route(new RegExp(`/api/backtest/runs/${runId}/trades`), (route) =>
        route.fulfill({ json: { run_id: runId, total: 0, trades: [] } }),
      );
    }
    // 新任务有权益曲线；历史任务无曲线时页面必须给出“未保存”而非“完成后显示”。
    await page.route(new RegExp(`/api/backtest/runs/${newRunId}/equity`), (route) =>
      route.fulfill({ json: { run_id: newRunId, points: equityPoints() } }),
    );
    await page.route(new RegExp(`/api/backtest/runs/${legacyRunId}/equity`), (route) =>
      route.fulfill({ json: { run_id: legacyRunId, points: [] } }),
    );

    await page.goto("/backtest");
    await openRun(page, newRunId);
    await expect(page.getByTestId("backtest-meta-execution")).toContainText("5m");
    await expect(page.getByTestId("backtest-meta-signals")).toContainText("15m / day");
    await expect(page.getByTestId("backtest-meta-rolls")).toContainText("3");
    // 页头副标题必须与摘要的真实执行周期一致，不能写死 1m。
    const pageSub = (await page.locator(".page-head .page-sub").textContent()) ?? "";
    expect(pageSub).toContain("执行 5m");
    expect(pageSub).not.toContain("1m 执行");
    // 已完成报告展示权益曲线，而不是“暂无权益数据”。
    await expect(page.locator(".equity-dom")).toBeVisible();
    await expect(page.getByText("未保存权益曲线数据")).toHaveCount(0);
    await shot(page, "report-meta-applied");
    await page.setViewportSize({ width: 1440, height: 900 });
    await shot(page, "report-meta-applied-1440");
    await page.setViewportSize({ width: 760, height: 900 });
    await shot(page, "report-meta-applied-760");
    await page.setViewportSize({ width: 1280, height: 720 });

    await page.getByTestId("backtest-back").click();
    await openRun(page, legacyRunId);
    await expect(page.getByTestId("backtest-meta-execution")).toContainText("不适用");
    await expect(page.getByTestId("backtest-meta-signals")).toContainText("不适用");
    await expect(page.getByTestId("backtest-meta-rolls")).toContainText("不适用");
    // 历史原因只在 note 说明一次，三个字段不再重复长文案。
    await expect(page.locator(".report-meta-note")).toContainText("历史任务未记录");
    // 已完成但无权益文件：明确“未保存”，不能与“任务完成后显示”矛盾。
    await expect(page.getByText("未保存权益曲线数据（历史任务或文件缺失）")).toBeVisible();
    const metaText = (await page.getByTestId("backtest-report-meta").textContent()) ?? "";
    expect(metaText).not.toContain("-");
    expect(metaText).not.toContain("不适用（历史任务未记录）");
    await shot(page, "report-meta-legacy");
  });
});
