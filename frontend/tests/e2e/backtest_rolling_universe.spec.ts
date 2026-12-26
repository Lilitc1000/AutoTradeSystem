/** 回测自动跟踪 · 真实 Chromium + 仅业务接口 route mock。
 *
 *  覆盖：列表自动摘要、新建回测隐藏品种树/起止必填/无 symbols 载荷、
 *  详情头部摘要与逐日名单（默认仅看调整日、展开成员、移出仅平仓、数据不足提示）、
 *  自动策略扫描按钮禁用并常驻说明。
 *  UI 审计截图仅在 UI_SHOT_DIR 存在时写入（1440/760 关键状态 + 暗/亮主题）。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";
import {
  RU_E2E_BRIEF,
  RU_E2E_EMPTY_TIMELINE,
  RU_E2E_INSTRUMENTS,
  RU_E2E_LEGACY_RUN,
  RU_E2E_MANUAL_RUN,
  RU_E2E_REPORT,
  RU_E2E_RUN,
  RU_E2E_TIMELINE,
  RU_E2E_VIEWPORTS,
  ruE2eAutoDetail,
  ruE2eShot,
  ruE2eShotAt,
  ruE2eShotBoth,
  ruE2eThemeShots,
} from "./rolling_universe_fixtures";

interface BacktestMockState {
  jobBodies: Record<string, unknown>[];
  scanCalls: number;
}

interface BacktestMockOptions {
  timeline?: Record<string, unknown>;
  run?: Record<string, unknown>;
  runs?: Record<string, unknown>[];
}

async function ruE2eInstallBacktestMocks(page: Page, options: BacktestMockOptions = {}): Promise<BacktestMockState> {
  const state: BacktestMockState = { jobBodies: [], scanCalls: 0 };
  const timeline = options.timeline ?? RU_E2E_TIMELINE;
  const run = options.run ?? RU_E2E_RUN;
  const runs = options.runs ?? [RU_E2E_RUN, RU_E2E_MANUAL_RUN, RU_E2E_LEGACY_RUN];
  await page.route("**/api/auth/me", (route) => route.fulfill({ json: { id: 1, username: "e2e_admin", role: "admin", live_enabled: false } }));
  await page.route("**/api/market/instruments**", (route) => route.fulfill({ json: RU_E2E_INSTRUMENTS }));
  await page.route(/\/api\/strategies\/templates(\?.*)?$/, (route) => route.fulfill({ json: { templates: [] } }));
  await page.route(/\/api\/users(\?.*)?$/, (route) => route.fulfill({ json: { users: [] } }));
  await page.route(/\/api\/accounts(\?.*)?$/, (route) => route.fulfill({ json: { accounts: [] } }));
  await page.route(/\/api\/strategies(\?.*)?$/, (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { strategies: [RU_E2E_BRIEF] } });
    return route.continue();
  });
  await page.route(/\/api\/strategies\/e2e-auto-strat$/, (route) => route.fulfill({ json: ruE2eAutoDetail() }));
  await page.route(/\/api\/backtest\/runs(\?.*)?$/, (route) => route.fulfill({ json: { runs } }));
  await page.route(/\/api\/backtest\/runs\/run-e2e-auto$/, (route) => route.fulfill({ json: run }));
  await page.route(/\/api\/backtest\/runs\/run-e2e-auto\/universe$/, (route) => route.fulfill({ json: timeline }));
  await page.route(/\/api\/backtest\/runs\/run-e2e-auto\/trades/, (route) => route.fulfill({ json: { run_id: RU_E2E_RUN.run_id, total: 0, trades: [] } }));
  await page.route(/\/api\/backtest\/runs\/run-e2e-auto\/equity/, (route) => route.fulfill({ json: { run_id: RU_E2E_RUN.run_id, points: [] } }));
  await page.route(/\/api\/backtest\/reports\/run-e2e-auto$/, (route) =>
    route.fulfill({ json: { run_id: RU_E2E_RUN.run_id, status: "SUCCEEDED", error: null, report: RU_E2E_REPORT, trades: [] } }),
  );
  await page.route(/\/api\/backtest\/jobs$/, (route) => {
    if (route.request().method() !== "POST") return route.continue();
    state.jobBodies.push(route.request().postDataJSON() as Record<string, unknown>);
    return route.fulfill({ json: { run_id: "run-e2e-new", status: "PENDING" } });
  });
  await page.route(/\/api\/backtest\/scan$/, (route) => {
    state.scanCalls += 1;
    return route.fulfill({ status: 422, json: { detail: { code: "SCAN_DISABLED", message: "scan disabled" } } });
  });
  return state;
}

async function ruE2ePickCalendarDay(page: Page, testId: string, day: string): Promise<void> {
  await page.getByTestId(testId).locator("input").click();
  const cell = page
    .locator(".n-date-panel-date:not(.n-date-panel-date--excluded)")
    .filter({ hasText: new RegExp(`^${day}$`) })
    .first();
  await expect(cell).toBeVisible();
  await cell.click();
}

test.describe("自动跟踪品种范围 · 回测", () => {
  test.setTimeout(90_000);

  test("列表自动摘要；新建回测隐藏品种树、起止日期必填（不发请求），选齐后提交不带 symbols", async ({ page }) => {
    await login(page);
    const state = await ruE2eInstallBacktestMocks(page);
    await page.goto("/backtest");

    const row = page.getByTestId("backtest-run-row").filter({ hasText: "run-e2e-auto" });
    await expect(row).toBeVisible();
    await expect(row.getByTestId("backtest-run-universe")).toHaveText("自动跟踪 · 3 个品种 · 2 次调整");
    await ruE2eShotBoth(page, "backtest-list-auto-manual");

    await page.getByTestId("backtest-create").click();
    const modal = page.getByTestId("backtest-create-modal");
    await expect(modal).toBeVisible();
    await expect(modal.getByTestId("backtest-auto-universe")).toContainText("自动跟踪（散户可做、10 万门槛");
    await expect(modal.getByTestId("backtest-auto-universe")).toContainText("回测区间内按每个交易日收盘后评估的名单逐日运行；无需再选择手动品种。");
    await expect(modal.getByTestId("backtest-auto-date-hint")).toHaveText("请选择回测起止日期。");
    await expect(modal.getByTestId("backtest-instrument-select")).toHaveCount(0);
    await expect(modal.getByTestId("backtest-create-submit")).toBeDisabled();
    await ruE2eShotBoth(page, "backtest-auto-create");
    await modal.getByTestId("backtest-create-submit").click({ force: true });
    await page.waitForTimeout(200);
    expect(state.jobBodies).toHaveLength(0);

    // 用可见日历选择当前月的两个日期（只验证前端校验；业务接口全部 mock）。
    await ruE2ePickCalendarDay(page, "backtest-start-date", "10");
    await ruE2ePickCalendarDay(page, "backtest-end-date", "20");
    await expect(modal.getByTestId("backtest-auto-date-hint")).toHaveCount(0);
    await expect(modal.getByTestId("backtest-create-submit")).toBeEnabled();

    await modal.getByTestId("backtest-create-submit").click();
    await expect.poll(() => state.jobBodies.length).toBe(1);
    const body = state.jobBodies[0];
    expect(body).not.toHaveProperty("symbols");
    expect(body).toMatchObject({ strategy_id: "e2e-auto-strat", strategy_version: 2 });
    expect(String(body.start_date)).toMatch(/^\d{4}-\d{2}-10$/);
    expect(String(body.end_date)).toMatch(/^\d{4}-\d{2}-20$/);
    await expect(modal).toHaveCount(0);
  });

  test("详情：头部摘要/逐日名单默认仅调整、展开成员与仅平仓、扫描按钮禁用常驻说明且不打开弹窗", async ({ page }) => {
    await login(page);
    const state = await ruE2eInstallBacktestMocks(page);
    await page.goto("/backtest");
    await page.getByTestId("backtest-run-row").filter({ hasText: "run-e2e-auto" }).click();

    await expect(page).toHaveURL(/\/backtest\/run-e2e-auto$/);
    await expect(page.getByTestId("backtest-universe-summary")).toHaveText("自动跟踪 · 3 个品种 · 2 次调整");
    await expect(page.getByTestId("backtest-universe-summary")).toHaveAttribute("title", "按回测区间历史数据逐日评估，不代表当前自动跟踪名单。");
    const timeline = page.getByTestId("backtest-universe-timeline");
    await expect(timeline).toBeVisible();
    await expect(timeline).toContainText("按回测区间内的历史数据逐日评估；以下名单与当前条件试算结果可能不同。");
    await ruE2eShotBoth(page, "backtest-timeline-adjusted", { tall: true });
    await ruE2eShotAt(page, "backtest-timeline-adjusted-900", { width: 900, height: 900 }, { tall: true });
    await ruE2eThemeShots(page, "backtest-timeline", { tall: true });

    // 默认只看有调整日：无调整的 11-03 隐藏。
    await expect(page.getByTestId("backtest-universe-day-2025-11-03")).toHaveCount(0);
    await expect(page.getByTestId("backtest-universe-day-2025-11-04")).toBeVisible();
    await expect(page.getByTestId("backtest-universe-day-2025-11-05")).toBeVisible();
    await page.getByTestId("backtest-universe-only-adjusted").click();
    await expect(page.getByTestId("backtest-universe-day-2025-11-03")).toBeVisible();
    await ruE2eShotBoth(page, "backtest-timeline-all", { tall: true });

    await page.getByTestId("backtest-universe-toggle-2025-11-04").click();
    const members = page.getByTestId("backtest-universe-members-2025-11-04");
    await expect(members).toBeVisible();
    await expect(members).toContainText("螺纹钢");
    await expect(members).toContainText("散户可做");
    await expect(members).toContainText("44.89");
    await expect(members).toContainText("铁矿石");
    await expect(members).toContainText("10 万门槛");
    await expect(members).toContainText("1,234.56");
    await expect(page.getByTestId("backtest-universe-day-2025-11-04")).toContainText("（仅平仓）");
    await expect(timeline).toContainText("数据不足");
    await expect(timeline).toContainText("评估未生效：当日不开新仓，沿用上一份生效名单。");
    await expect(timeline).toContainText("存在评估未生效或数据不足的交易日：已按“不开新仓/沿用上一份名单”口径展示。");
    await expect(timeline).toContainText("移出仅表示不再新开仓，不表示真实持仓已经退出。");
    await ruE2eShotBoth(page, "backtest-timeline-expanded-exit-only", { tall: true });

    // blocked 独立状态：折叠成员展开行、保留全量日期，突出 11-06 评估未生效行。
    await page.getByTestId("backtest-universe-toggle-2025-11-04").click();
    await expect(members).toHaveCount(0);
    await ruE2eShotBoth(page, "backtest-timeline-blocked", { tall: true });

    // 扫描禁用独立状态：恢复默认“仅看调整日”并截当前视口顶部（参数扫描按钮 + 常驻说明）。
    await page.getByTestId("backtest-universe-only-adjusted").click();
    await expect(page.getByTestId("backtest-universe-day-2025-11-06")).toHaveCount(0);
    const scan = page.getByTestId("backtest-scan");
    await expect(scan).toBeVisible();
    await expect(scan).toBeDisabled();
    await expect(page.getByTestId("scan-auto-disabled")).toHaveText("自动跟踪策略暂不支持参数扫描。可改用回测，或选择「手动选择」品种的策略。");
    await ruE2eShotBoth(page, "backtest-scan-disabled", { fullPage: false });
    await scan.evaluate((element) => (element as HTMLButtonElement).click());
    await page.waitForTimeout(250);
    await expect(page.getByTestId("backtest-scan-modal")).toHaveCount(0);
    expect(state.scanCalls).toBe(0);
  });

  test("UI 截图：逐日名单为空（1440/760）", async ({ page }) => {
    test.skip(!process.env.UI_SHOT_DIR, "仅 UI 审计截图任务运行");
    test.setTimeout(90_000);
    await login(page);
    await ruE2eInstallBacktestMocks(page, {
      timeline: RU_E2E_EMPTY_TIMELINE,
      run: {
        ...RU_E2E_RUN,
        universe_summary: { state: "READY", ready: true, member_union_count: 0, adjustment_count: 0 },
      },
    });
    for (const viewport of RU_E2E_VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.goto("/backtest/run-e2e-auto");
      await expect(page.getByTestId("backtest-universe-all-empty")).toBeVisible();
      await ruE2eShot(page, `backtest-timeline-empty-${viewport.label}`, { tall: true });
    }
  });
});
