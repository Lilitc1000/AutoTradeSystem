/** 新建策略向导 · 自动跟踪品种范围（真实 Chromium + 仅业务接口 route mock）。
 *
 *  覆盖：来源切换隐藏/恢复品种树并保留手动勾选、按默认条件请求参考名单、
 *  条件校验与门槛权限提示、旧结果标注与刷新、确认页摘要与自动 PLAN 载荷（无 symbols）、
 *  模板 + 自动跟踪成功后提交 universe_policy + 空 universe。
 *  UI 审计截图仅在 UI_SHOT_DIR 存在时写入（1440/760 关键状态 + 暗/亮主题）。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";
import {
  RU_E2E_INSTRUMENTS,
  RU_E2E_POLICY,
  RU_E2E_TEMPLATES,
  RU_E2E_VIEWPORTS,
  ruE2eAutoDetail,
  ruE2ePreview,
  ruE2eShot as ruE2eBaseShot,
  ruE2eShotAt as ruE2eBaseShotAt,
  ruE2eShotBoth as ruE2eBaseShotBoth,
  ruE2eThemeShots as ruE2eBaseThemeShots,
} from "./rolling_universe_fixtures";

// 向导页含 sticky 顶栏/底栏：截图改为“加高视口 + 视口截图”，避免 fullPage 拼接重影/中段遮挡。
async function ruWizardShot(page: Page, name: string): Promise<void> {
  await ruE2eBaseShot(page, name, { tall: true });
}

async function ruWizardShotBoth(page: Page, base: string): Promise<void> {
  await ruE2eBaseShotBoth(page, base, { tall: true });
}

async function ruWizardShotAt(page: Page, name: string, size: { width: number; height: number }): Promise<void> {
  await ruE2eBaseShotAt(page, name, size, { tall: true });
}

async function ruWizardThemeShots(page: Page, base: string): Promise<void> {
  await ruE2eBaseThemeShots(page, base, { tall: true });
}

type PreviewMode = "ready" | "empty" | "error" | "not_ready" | "stale" | "deferred";

interface WizardMockState {
  previewBodies: { policy: Record<string, unknown> }[];
  createBodies: Record<string, unknown>[];
  previewMode: PreviewMode;
  resolvePreview: (() => Promise<void>) | null;
}

async function ruE2eInstallWizardMocks(page: Page): Promise<WizardMockState> {
  const state: WizardMockState = { previewBodies: [], createBodies: [], previewMode: "ready", resolvePreview: null };
  await page.route("**/api/market/instruments**", (route) => route.fulfill({ json: RU_E2E_INSTRUMENTS }));
  await page.route("**/api/strategies/templates**", (route) => route.fulfill({ json: RU_E2E_TEMPLATES }));
  await page.route("**/api/universe/preview", async (route) => {
    const body = route.request().postDataJSON() as { policy: Record<string, unknown> };
    state.previewBodies.push(body);
    if (state.previewMode === "deferred") {
      await new Promise<void>((resolve) => {
        state.resolvePreview = async () => {
          await route.fulfill({ json: ruE2ePreview(body.policy) });
          resolve();
        };
      });
      return;
    }
    if (state.previewMode === "error") {
      return route.fulfill({ status: 503, json: { detail: { code: "UNIVERSE_DATA_UNAVAILABLE", message: "行情数据不可用" } } });
    }
    if (state.previewMode === "not_ready") {
      return route.fulfill({ status: 422, json: { detail: { code: "UNIVERSE_DATA_NOT_READY", message: "尚无 finalized 行情日或历史快照" } } });
    }
    if (state.previewMode === "empty") return route.fulfill({ json: ruE2ePreview(body.policy, { empty: true }) });
    if (state.previewMode === "stale") return route.fulfill({ json: ruE2ePreview(body.policy, { stale: true }) });
    return route.fulfill({ json: ruE2ePreview(body.policy) });
  });
  await page.route(/\/api\/strategies\/(ir|plan)\/validate$/, (route) =>
    route.fulfill({ json: { valid: true, normalized_plan: {}, normalized_ir: {}, plan_hash: "abc123", compiled_hash: "def456", warnings: [] } }),
  );
  const bodyPolicy = (body: Record<string, unknown> | undefined): Record<string, unknown> => {
    const plan = body?.plan as { universe?: Record<string, unknown> } | undefined;
    return (body?.universe_policy as Record<string, unknown> | undefined) ?? plan?.universe ?? { ...RU_E2E_POLICY };
  };
  await page.route(/\/api\/strategies$/, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    const body = route.request().postDataJSON() as Record<string, unknown>;
    state.createBodies.push(body);
    return route.fulfill({ json: ruE2eAutoDetail({ strategyId: "e2e-auto-strat", policy: bodyPolicy(body) }) });
  });
  await page.route(/\/api\/strategies\/e2e-auto-strat$/, (route) =>
    route.fulfill({
      json: ruE2eAutoDetail({
        strategyId: "e2e-auto-strat",
        policy: bodyPolicy(state.createBodies[state.createBodies.length - 1]),
      }),
    }),
  );
  await page.route(/\/api\/strategies\/instances$/, (route) => route.fulfill({ json: { instances: [] } }));
  await page.route(/\/api\/accounts(\?.*)?$/, (route) => route.fulfill({ json: { accounts: [] } }));
  return state;
}

async function ruE2eOpenWizard(page: Page, name: string): Promise<void> {
  await page.goto("/strategies/new");
  await expect(page.getByTestId("wizard-name")).toBeVisible();
  await page.getByTestId("wizard-name").locator("input").fill(name);
  await expect(page.getByTestId("wizard-instruments")).toBeVisible();
}

async function ruE2eSelectAuto(page: Page): Promise<void> {
  await page.getByTestId("wizard-universe-source").locator(".n-radio-button").filter({ hasText: "自动跟踪" }).click();
  await expect(page.getByTestId("wizard-auto-universe")).toBeVisible();
}

async function ruE2eToggleGroup(page: Page, group: "RETAIL" | "GATE_100K"): Promise<void> {
  await page.getByTestId(`rolling-group-${group}`).click();
}

test.describe("自动跟踪品种范围 · 新建策略向导", () => {
  test.setTimeout(90_000);

  test("自动来源切换、参考名单校验刷新、确认摘要与提交自动计划（无 symbols）", async ({ page }) => {
    await login(page);
    const state = await ruE2eInstallWizardMocks(page);
    await ruE2eOpenWizard(page, "E2E 自动跟踪策略");

    const sourceGroup = page.getByTestId("wizard-universe-source");
    await expect(sourceGroup.locator(".n-radio-button--checked")).toContainText("手动选择");
    await expect(page.getByTestId("wizard-auto-universe")).toHaveCount(0);
    expect(state.previewBodies).toHaveLength(0);

    // 切到自动跟踪：隐藏品种树，按默认条件请求预览。
    await sourceGroup.locator(".n-radio-button").filter({ hasText: "自动跟踪" }).click();
    await expect(page.getByTestId("wizard-instruments")).toHaveCount(0);
    await expect(page.getByTestId("wizard-auto-universe")).toBeVisible();
    await expect(page.getByTestId("rolling-preview-member-rb")).toBeVisible();
    await expect(page.getByTestId("rolling-preview-summary")).toContainText("共 2 个品种符合条件，按最近 20 个交易日日均成交额从高到低排列。");
    await expect(page.getByText("已选手动品种会保留；切回「手动选择」可继续使用。")).toBeVisible();
    await expect(page.getByTestId("rolling-preview-member-rb")).toContainText("44.89");
    await expect(page.getByTestId("rolling-group-RETAIL")).toHaveAttribute("aria-checked", "true");
    await expect(page.getByTestId("rolling-group-GATE_100K")).toHaveAttribute("aria-checked", "false");
    expect(state.previewBodies).toHaveLength(1);
    expect(state.previewBodies[0].policy).toMatchObject({
      mode: "auto_turnover",
      eligibility_groups: ["RETAIL"],
      window_trading_days: 20,
      min_avg_turnover_yuan: 2_000_000_000,
      evaluation: "after_close",
      effective: "next_trading_day_first_session",
      removed_policy: "exit_only",
    });
    await expect(page.getByText("自动跟踪只按行情数据筛选，不校验当前交易账号的交易权限。")).toBeVisible();
    await ruWizardShotBoth(page, "wizard-auto-ready");
    await ruWizardThemeShots(page, "wizard-auto-ready");

    // 切回手动保留草稿与品种树；再切自动复用已加载预览，不重复请求。
    await sourceGroup.locator(".n-radio-button").filter({ hasText: "手动选择" }).click();
    await expect(page.getByTestId("wizard-instruments")).toBeVisible();
    await expect(page.getByTestId("wizard-auto-universe")).toHaveCount(0);
    await expect(page.getByText("已选手动品种会保留；切回「手动选择」可继续使用。")).toHaveCount(0);
    await ruWizardShotAt(page, "wizard-manual-restored-900", { width: 900, height: 900 });
    await sourceGroup.locator(".n-radio-button").filter({ hasText: "自动跟踪" }).click();
    await expect(page.getByTestId("rolling-preview-member-rb")).toBeVisible();
    expect(state.previewBodies).toHaveLength(1);

    // 字段校验就近提示并阻断下一步。
    const windowInput = page.getByTestId("rolling-window-days").locator("input");
    await windowInput.fill("0");
    await expect(page.getByTestId("rolling-window-error")).toHaveText("统计窗口需为正整数。");
    await page.getByTestId("wizard-next").click();
    await expect(page.getByTestId("wizard-issue-summary")).toContainText("统计窗口需为正整数。");
    await expect(page.getByTestId("wizard-auto-universe")).toBeVisible();
    await windowInput.fill("20");
    await expect(page.getByTestId("rolling-window-error")).toHaveCount(0);

    // 取消全部分组阻断；勾选门槛分组后加重权限提示。
    await page.getByTestId("rolling-group-RETAIL").click();
    await expect(page.getByTestId("rolling-groups-error")).toHaveText("请至少选择一个准入分组。");
    await page.getByTestId("rolling-group-GATE_100K").click();
    await expect(page.getByTestId("rolling-groups-error")).toHaveCount(0);
    await expect(page.getByTestId("rolling-gate-warning")).toContainText("所选分组包含门槛品种，请先确认账号可以交易。");
    // 重新勾选散户组，得到「散户可做 + 10 万门槛」；条件已修改仍保留旧预览并标注，刷新后替换。
    await page.getByTestId("rolling-group-RETAIL").click();
    await expect(page.getByTestId("rolling-group-RETAIL")).toHaveAttribute("aria-checked", "true");
    await expect(page.getByTestId("rolling-preview-dirty")).toBeVisible();
    await ruWizardShotBoth(page, "wizard-auto-gate-dirty");
    await page.getByTestId("rolling-preview-refresh").click();
    await expect(page.getByTestId("rolling-preview-dirty")).toHaveCount(0);
    await expect(page.getByTestId("rolling-preview-member-i")).toContainText("10 万门槛");
    await ruWizardShotBoth(page, "wizard-auto-gate-ready");
    expect(state.previewBodies).toHaveLength(2);
    expect(state.previewBodies[1].policy).toMatchObject({ eligibility_groups: ["RETAIL", "GATE_100K"] });

    // 下一步：执行计划摘要显式包含自动跟踪条件。
    await page.getByTestId("wizard-next").click();
    await expect(page.getByTestId("stage-chain")).toBeVisible();
    await page.getByTestId("wizard-next").click();
    await expect(page.getByTestId("wizard-confirm-tracking")).toContainText("散户可做、10 万门槛 · 最近 20 个交易日日均成交额 ≥ 20 亿元");
    await expect(page.getByTestId("wizard-confirm-evaluation")).toContainText("每日收盘后评估，下一交易日开始生效");
    await expect(page.getByTestId("wizard-confirm-reference")).toContainText("2 个（截至 2026-12-25，仅供参考，以生效名单为准）");
    await expect(page.getByTestId("wizard-confirm-gate-warning")).toContainText("所选分组包含门槛品种，请先确认账号可以交易。");
    await expect(page.getByText("执行计划 · 自动跟踪 · 准入分组 散户可做、10 万门槛")).toBeVisible();
    await ruWizardShotBoth(page, "wizard-auto-confirm");

    await page.getByTestId("wizard-submit").click();
    await expect.poll(() => state.createBodies.length).toBe(1);
    const body = state.createBodies[0];
    expect(body.mode).toBe("IR");
    expect(body.universe).toEqual([]);
    const plan = body.plan as { universe: Record<string, unknown>; source: string; rules: unknown[] };
    expect(plan.universe).toEqual({ ...RU_E2E_POLICY });
    expect(plan.universe).not.toHaveProperty("symbols");
    expect((body.ir as { universe: Record<string, unknown> }).universe).toEqual({ ...RU_E2E_POLICY });
    await expect(page).toHaveURL(/\/strategies\/e2e-auto-strat$/);
    await expect(page.getByTestId("strategy-auto-universe")).toBeVisible();
    await expect(page.getByTestId("version-auto-tag")).toContainText("自动跟踪");
  });

  test("模板 + 自动跟踪：提交 template_key + universe_policy + 空 universe，成功创建（不再阻断）", async ({ page }) => {
    await login(page);
    const state = await ruE2eInstallWizardMocks(page);
    await ruE2eOpenWizard(page, "E2E 模板自动来源");

    await page.getByTestId("wizard-common-source").locator(".n-base-selection").click();
    const templateOption = page.locator(".n-base-select-option").filter({ hasText: "E2E 趋势模板" }).first();
    await expect(templateOption).toBeVisible();
    await templateOption.click();
    await expect(page.getByText("模板策略由系统自动生成执行计划与代码入口")).toBeVisible();

    const sourceGroup = page.getByTestId("wizard-universe-source");
    await sourceGroup.locator(".n-radio-button").filter({ hasText: "自动跟踪" }).click();
    await expect(page.getByTestId("rolling-preview-member-rb")).toBeVisible();
    await expect(page.getByTestId("rolling-preview-summary")).toContainText("共 2 个品种符合条件");
    await expect(page.getByTestId("rolling-universe-fields")).toBeVisible();

    await page.getByTestId("wizard-next").click();
    await expect(page.getByText("模板策略已内置规则与执行方式，本页不编辑阶段链；参数在下一步填写。")).toBeVisible();
    await expect(page.getByText("E2E 趋势模板").first()).toBeVisible();
    await expect(page.getByText("品种来源")).toBeVisible();
    await expect(page.getByText("散户可做 · 最近 20 个交易日日均成交额 ≥ 20 亿元").first()).toBeVisible();

    await page.getByTestId("wizard-next").click();
    await expect(page.getByTestId("wizard-confirm-tracking")).toContainText("散户可做 · 最近 20 个交易日日均成交额 ≥ 20 亿元");
    await expect(page.getByTestId("wizard-confirm-reference")).toContainText("2 个（截至 2026-12-25，仅供参考，以生效名单为准）");
    await ruWizardShotBoth(page, "wizard-template-auto-confirm");

    await page.getByTestId("wizard-submit").click();
    await expect.poll(() => state.createBodies.length).toBe(1);
    const body = state.createBodies[0];
    expect(body).toMatchObject({ template_key: "e2e_trend_template", name: "E2E 模板自动来源", universe: [], params: {} });
    expect(body.universe_policy).toEqual({ ...RU_E2E_POLICY, eligibility_groups: ["RETAIL"] });
    expect(body).not.toHaveProperty("plan");
    expect(body).not.toHaveProperty("mode");
    expect(body).not.toHaveProperty("ir");
    expect(body).not.toHaveProperty("source_code");
    expect(JSON.stringify(body)).not.toContain('"symbols"');
    await expect(page).toHaveURL(/\/strategies\/e2e-auto-strat$/);
    await expect(page.getByTestId("strategy-auto-universe")).toBeVisible();
    await expect(page.getByTestId("strategy-auto-gate-warning")).toHaveCount(0);
  });

  test("模板 + 自动跟踪：同模板单副本 409 按后端中文错误显示，不误报为自动条件错误", async ({ page }) => {
    await login(page);
    await ruE2eInstallWizardMocks(page);
    let submitted = 0;
    await page.route(/\/api\/strategies$/, (route) => {
      if (route.request().method() !== "POST") return route.continue();
      submitted += 1;
      return route.fulfill({
        status: 409,
        json: {
          detail: {
            code: "TEMPLATE_INSTANCE_EXISTS",
            message: "你已有该模板策略，请直接编辑或另建自定义策略",
            context: { template_key: "e2e_trend_template" },
          },
        },
      });
    });
    await ruE2eOpenWizard(page, "E2E 模板重复副本");

    await page.getByTestId("wizard-common-source").locator(".n-base-selection").click();
    const templateOption = page.locator(".n-base-select-option").filter({ hasText: "E2E 趋势模板" }).first();
    await expect(templateOption).toBeVisible();
    await templateOption.click();
    await page.getByTestId("wizard-universe-source").locator(".n-radio-button").filter({ hasText: "自动跟踪" }).click();
    await expect(page.getByTestId("rolling-preview-member-rb")).toBeVisible();

    await page.getByTestId("wizard-next").click();
    await page.getByTestId("wizard-next").click();
    await expect(page.getByTestId("wizard-submit")).toBeVisible();
    await page.getByTestId("wizard-submit").click();

    await expect(page.getByTestId("wizard-submit-error")).toContainText("你已有该模板策略，请直接编辑或另建自定义策略");
    await expect(page.getByTestId("wizard-submit")).toBeVisible();
    await expect(page.getByText("自动跟踪条件无效")).toHaveCount(0);
    expect(submitted).toBe(1);
    await expect(page).toHaveURL(/\/strategies\/new$/);
  });

  test("UI 截图：自动条件/加载/参考名单/旧结果/权限提示/校验错误（1440/760）", async ({ page }) => {
    test.skip(!process.env.UI_SHOT_DIR, "仅 UI 审计截图任务运行");
    test.setTimeout(150_000);
    await login(page);
    const state = await ruE2eInstallWizardMocks(page);
    for (const viewport of RU_E2E_VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      state.previewMode = "deferred";
      state.resolvePreview = null;
      await ruE2eOpenWizard(page, `E2E 自动条件 ${viewport.label}`);
      await ruE2eSelectAuto(page);
      await expect(page.getByTestId("rolling-preview-loading")).toBeVisible();
      await ruWizardShot(page, `wizard-auto-loading-${viewport.label}`);
      await state.resolvePreview!();
      state.previewMode = "ready";
      await expect(page.getByTestId("rolling-preview-summary")).toBeVisible();
      await expect(page.getByTestId("rolling-preview-member-rb")).toBeAttached();
      await ruWizardShot(page, `wizard-auto-ready-${viewport.label}`);
      if (viewport.label === "1440") await ruWizardThemeShots(page, "wizard-auto-ready");

      // 条件已修改：保留旧参考名单并明确标注。
      await page.getByTestId("rolling-window-days").locator("input").fill("30");
      await expect(page.getByTestId("rolling-preview-dirty")).toBeVisible();
      await ruWizardShot(page, `wizard-auto-dirty-${viewport.label}`);

      // 含门槛分组：加重权限提示；刷新后仍保留提示与新名单。
      await ruE2eToggleGroup(page, "GATE_100K");
      await expect(page.getByTestId("rolling-gate-warning")).toBeVisible();
      await page.getByTestId("rolling-preview-refresh").click();
      await expect(page.getByTestId("rolling-preview-dirty")).toHaveCount(0);
      await expect(page.getByTestId("rolling-preview-mobile-list")).toContainText("10 万门槛");
      await ruWizardShot(page, `wizard-auto-gate-warning-${viewport.label}`);

      // 同时缺窗口与准入分组：两条就近错误并存。
      await page.getByTestId("rolling-window-days").locator("input").fill("0");
      await ruE2eToggleGroup(page, "RETAIL");
      await ruE2eToggleGroup(page, "GATE_100K");
      await expect(page.getByTestId("rolling-window-error")).toBeVisible();
      await expect(page.getByTestId("rolling-groups-error")).toBeVisible();
      await ruWizardShot(page, `wizard-auto-validation-errors-${viewport.label}`);
    }
  });

  test("UI 截图：参考名单空/过期/失败/未生成（1440/760）", async ({ page }) => {
    test.skip(!process.env.UI_SHOT_DIR, "仅 UI 审计截图任务运行");
    test.setTimeout(180_000);
    await login(page);
    const state = await ruE2eInstallWizardMocks(page);
    const scenarios = [
      { mode: "empty", testId: "rolling-preview-empty", name: "wizard-auto-empty" },
      { mode: "stale", testId: "rolling-preview-expired", name: "wizard-auto-expired" },
      { mode: "error", testId: "rolling-preview-error", name: "wizard-auto-error" },
      { mode: "not_ready", testId: "rolling-preview-not-ready", name: "wizard-auto-not-ready" },
    ] as const;
    for (const viewport of RU_E2E_VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      for (const scenario of scenarios) {
        state.previewMode = scenario.mode;
        state.resolvePreview = null;
        await ruE2eOpenWizard(page, `E2E 预览 ${scenario.mode} ${viewport.label}`);
        await ruE2eSelectAuto(page);
        await expect(page.getByTestId(scenario.testId)).toBeVisible();
        if (scenario.mode === "empty") await expect(page.getByTestId("rolling-preview-summary")).toHaveCount(0);
        await ruWizardShot(page, `${scenario.name}-${viewport.label}`);
      }
    }
  });
});
