/** 策略详情与实例监控 · 自动跟踪只读名单（真实 Chromium + 仅业务接口 route mock）。
 *
 *  覆盖：头部当前生效摘要、规则页冻结跟踪条件/权限提示/版本自动标签、
 *  监控只读名单（当前/待生效/仅平仓/已移出）、新建实例只读范围与无 subscriptions 载荷。
 *  UI 审计截图仅在 UI_SHOT_DIR 存在时写入（1440/760 关键状态 + 暗/亮主题）。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";
import {
  RU_E2E_AUDIT_VIEWPORTS,
  RU_E2E_BRIEF,
  RU_E2E_INSTANCE,
  RU_E2E_POLICY,
  ruE2eAutoDetail,
  ruE2eBlockedUniverse,
  ruE2eEmptyUniverse,
  ruE2eShot,
  ruE2eShotBoth,
  ruE2eThemeShots,
  ruE2eUniverse,
} from "./rolling_universe_fixtures";

interface InstanceMockState {
  createBodies: Record<string, unknown>[];
}

interface DetailMockOptions {
  universe?: Record<string, unknown>;
  universeError?: boolean;
}

async function ruE2eInstallDetailMocks(page: Page, options: DetailMockOptions = {}): Promise<InstanceMockState> {
  const state: InstanceMockState = { createBodies: [] };
  await page.route(/\/api\/strategies\/e2e-auto-strat$/, (route) => route.fulfill({ json: ruE2eAutoDetail() }));
  await page.route(/\/api\/strategies\/instances$/, (route) => route.fulfill({ json: { instances: [RU_E2E_INSTANCE] } }));
  await page.route(/\/api\/strategies\/instances\/inst-auto\/universe$/, (route) => {
    if (options.universeError) return route.fulfill({ status: 500, json: { detail: "universe unavailable" } });
    return route.fulfill({ json: options.universe ?? ruE2eUniverse() });
  });
  await page.route(/\/api\/strategies\/instances\/inst-auto\/resting-orders/, (route) => route.fulfill({ json: { items: [] } }));
  await page.route(/\/api\/strategies\/instances\/inst-auto\/events/, (route) => route.fulfill({ json: { items: [], has_more: false, next_seq: 0 } }));
  await page.route(/\/api\/strategies\/e2e-auto-strat\/instances\/inst-auto\/state/, (route) =>
    route.fulfill({ json: { instance_id: "inst-auto", symbols: {} } }),
  );
  await page.route(/\/api\/strategies\/e2e-auto-strat\/instances$/, (route) => {
    if (route.request().method() !== "POST") return route.continue();
    state.createBodies.push(route.request().postDataJSON() as Record<string, unknown>);
    return route.fulfill({ json: { ...RU_E2E_INSTANCE, instance_id: "inst-e2e-new" } });
  });
  await page.route(/\/api\/accounts(\?.*)?$/, (route) => route.fulfill({ json: { accounts: [] } }));
  await page.route(/\/api\/rolls\/active/, (route) => route.fulfill({ json: { plans: [] } }));
  await page.route(/\/api\/strategies$/, (route) => route.fulfill({ json: { strategies: [RU_E2E_BRIEF] } }));
  return state;
}

async function ruE2eOpenAutoDetail(page: Page): Promise<void> {
  await page.goto("/strategies/e2e-auto-strat");
  await expect(page.getByTestId("strategy-auto-universe")).toBeVisible();
}

async function ruE2eOpenMonitorTab(page: Page): Promise<void> {
  await page.locator(".n-tabs-tab").filter({ hasText: "实例监控" }).click();
  // 错误态也在名单卡内呈现；统一等卡片根节点，再按场景等具体状态块。
  await expect(page.getByTestId("instance-universe-card")).toBeVisible();
}

test.describe("自动跟踪品种范围 · 策略详情与实例监控", () => {
  test.setTimeout(90_000);

  test("只读跟踪条件/生效名单/新建实例载荷", async ({ page }) => {
    await login(page);
    const state = await ruE2eInstallDetailMocks(page);
    await ruE2eOpenAutoDetail(page);

    // 头部：实例生效名单已加载后显示当前生效品种数。
    await expect(page.locator(".page-sub")).toContainText("e2e-auto-strat · 自动跟踪 · 当前生效 2 个品种");
    const autoBlock = page.getByTestId("strategy-auto-universe");
    await expect(autoBlock).toBeVisible();
    await expect(autoBlock).toContainText("自动跟踪");
    await expect(autoBlock).toContainText("散户可做、10 万门槛");
    await expect(autoBlock).toContainText("最近 20 个交易日日均成交额 ≥ 20 亿元");
    await expect(autoBlock).toContainText("每日收盘后评估，下一交易日开始生效");
    await expect(autoBlock).toContainText("跟踪条件随策略版本冻结，在此只读。");
    await expect(page.getByTestId("strategy-auto-gate-warning")).toContainText("所选分组包含门槛品种，请先确认账号可以交易。");
    await expect(page.getByTestId("version-auto-tag")).toContainText("自动跟踪");
    await expect(autoBlock.locator("input, textarea, button")).toHaveCount(0);
    await ruE2eShotBoth(page, "strategy-auto-rules", { tall: true });

    // 监控页：实例行摘要 + 只读名单分桶、折叠的已移出。
    await ruE2eOpenMonitorTab(page);
    await expect(page.getByTestId("instance-universe-summary")).toHaveText("自动跟踪 · 当前 2 个品种");
    await expect(page.getByTestId("instance-universe-summary")).not.toContainText("@15m");
    const card = page.getByTestId("instance-universe-card");
    await expect(card).toBeVisible();
    await expect(card).toContainText("自 2026-12-29 起生效 · 数据截至 2026-12-25 收盘");
    await expect(page.getByTestId("instance-universe-active-rb")).toContainText("螺纹钢");
    await expect(page.getByTestId("instance-universe-active-rb")).toContainText("44.89");
    await expect(page.getByTestId("instance-universe-active-i")).toContainText("1,234.56");
    await expect(page.getByTestId("instance-universe-exit-only-j")).toContainText("焦炭");
    await expect(page.getByTestId("instance-universe-exit-only-j")).toContainText("仅平仓");
    const exitOnlyGroup = page.getByTestId("instance-universe-exit-only").locator(".ru-sub-title");
    await expect(exitOnlyGroup).toContainText("退出中");
    await expect(exitOnlyGroup).not.toContainText("仅平仓（退出中）");
    await expect(page.getByTestId("instance-universe-pending")).toContainText("下一交易日生效（2026-12-30）");
    await expect(page.getByTestId("instance-universe-pending-entered")).toContainText("新纳入 1 个：hc");
    await expect(page.getByTestId("instance-universe-pending-removed")).toContainText("移出 1 个：j（移出后仅平仓）");
    await expect(page.getByTestId("instance-universe-released-list")).toHaveCount(0);
    await ruE2eShotBoth(page, "monitor-universe-current-pending", { tall: true });
    await ruE2eThemeShots(page, "monitor-universe", { tall: true });
    await page.getByTestId("instance-universe-released-toggle").click();
    await expect(page.getByTestId("instance-universe-released-ap")).toContainText("已移出 · 订阅已释放（2026-12-30 14:52）");
    await ruE2eShotBoth(page, "monitor-universe-exit-released", { tall: true });

    // 新建实例：自动版本只读范围、当前名单提示；提交仅版本 + 资金切片。
    await page.getByRole("button", { name: "新建实例" }).click();
    const modal = page.locator(".n-modal").filter({ hasText: "新建运行实例" });
    await expect(modal).toBeVisible();
    const autoScope = modal.getByTestId("instance-auto-subscription");
    await expect(autoScope).toBeVisible();
    await expect(modal.getByTestId("instance-subscription-0")).toHaveCount(0);
    await expect(autoScope).toContainText("自动跟踪（按生效名单自动维护）");
    await expect(autoScope).toContainText("散户可做、10 万门槛 · 最近 20 个交易日日均成交额 ≥ 20 亿元");
    await expect(modal.getByTestId("instance-auto-cycle")).toContainText("评估 15m · 执行 1m");
    await expect(modal.getByTestId("instance-auto-current-members")).toHaveText("当前生效名单：2 个品种（自 2026-12-29 起生效）");
    await expect(modal.getByTestId("instance-auto-gate-warning")).toContainText("所选分组包含门槛品种，请先确认账号可以交易。");
    await ruE2eShotBoth(page, "instance-modal-auto");

    await modal.getByTestId("instance-submit").click();
    await expect.poll(() => state.createBodies.length).toBe(1);
    expect(state.createBodies[0]).toEqual({ version: 2, capital_slice: "1000000" });
    expect(state.createBodies[0]).not.toHaveProperty("subscriptions");
    await expect(modal).toHaveCount(0);
    await expect(card).toBeVisible();
    const policy = RU_E2E_POLICY;
    expect(policy.mode).toBe("auto_turnover");
  });

  test("UI 截图：监控全阻断/空名单/加载失败（1440/900/760）", async ({ page }) => {
    test.skip(!process.env.UI_SHOT_DIR, "仅 UI 审计截图任务运行");
    test.setTimeout(180_000);
    await login(page);
    for (const viewport of RU_E2E_AUDIT_VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });

      await ruE2eInstallDetailMocks(page, { universe: ruE2eBlockedUniverse() });
      await ruE2eOpenAutoDetail(page);
      await ruE2eOpenMonitorTab(page);
      await expect(page.getByTestId("instance-universe-blocked")).toBeVisible();
      await ruE2eShot(page, `monitor-universe-blocked-${viewport.label}`, { tall: true });

      await ruE2eInstallDetailMocks(page, { universe: ruE2eEmptyUniverse() });
      await ruE2eOpenAutoDetail(page);
      await ruE2eOpenMonitorTab(page);
      await expect(page.getByTestId("instance-universe-empty")).toBeVisible();
      await ruE2eShot(page, `monitor-universe-empty-${viewport.label}`, { tall: true });

      await ruE2eInstallDetailMocks(page, { universeError: true });
      await ruE2eOpenAutoDetail(page);
      await ruE2eOpenMonitorTab(page);
      await expect(page.getByTestId("instance-universe-error")).toBeVisible();
      await ruE2eShot(page, `monitor-universe-error-${viewport.label}`, { tall: true });
    }
  });
});
