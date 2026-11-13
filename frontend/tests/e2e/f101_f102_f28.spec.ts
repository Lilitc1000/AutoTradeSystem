/** D 批 P1 独立 E2E（F-101 / F-102 / F-28）。
 *
 *  与组件级定向测试互补：本文件跑真实 Chromium + 真实登录会话（E2E 播种账号），
 *  只对业务接口做 route mock（竞态/延迟/计数），不依赖真实策略库/回测数据。
 *
 *  - F-101：新建回测弹窗快速 A→B 切换；A 详情延迟返回不得覆盖 B；
 *           提交载荷 strategy_id / strategy_version 均属于 B。
 *  - F-102：策略创建 / 保存新版本 / 创建实例双击只产生一次 POST。
 *           admin 实盘活跃实例配额由后端 pytest 证据覆盖（见验收报告引用）。
 *  - F-28：参数扫描入口仅 admin 可见；普通用户用 /me 角色 mock（真实播种账号仍为 admin）。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";

const STRATEGY_A = {
  id: 1,
  strategy_id: "strat-a",
  name: "策略 A",
  type: "python",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
};
const STRATEGY_B = {
  id: 2,
  strategy_id: "strat-b",
  name: "策略 B",
  type: "python",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
};

function strategyDetail(brief: typeof STRATEGY_A, version: number, changelog: string) {
  return {
    ...brief,
    code: "class S: pass",
    params_schema: {},
    current_version: version,
    versions: [
      {
        version,
        params: {},
        code: "class S: pass",
        code_hash: null,
        params_schema: {},
        changelog,
        created_at: "2026-11-13T00:00:00",
      },
    ],
  };
}

const INSTRUMENTS = {
  instruments: [
    {
      symbol: "rb",
      name: "螺纹钢",
      exchange: "SHFE",
      multiplier: "10",
      tick_size: "1",
      liquidity_tier: "HIGH",
      last_close: 3500,
      prev_close: 3480,
      change_pct: 0.5,
    },
  ],
};

const RUN = {
  run_id: "bt-e2e-f28",
  owner_id: 1,
  strategy_id: "TREND_ATR",
  strategy_name: null,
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
    config: { strategy_type: "TREND_ATR" },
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

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** 回测页最小 mock：列表/详情/报告/分页/权益；GT 其他请求继续走真实后端。 */
async function installBacktestMock(page: Page): Promise<void> {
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

/** 选中内置策略任务并等待报告渲染完成（导出按钮出现 = report 已就绪）。 */
async function openBuiltinRun(page: Page): Promise<void> {
  await page.goto("/backtest");
  const row = page.getByTestId("backtest-run-row").filter({ hasText: RUN.run_id });
  await expect(row).toBeVisible();
  await row.click();
  await expect(page.getByRole("button", { name: "导出 JSON" })).toBeVisible();
}

test.describe("F-101 回测新建弹窗：A→B 快速切换", () => {
  test("A 迟到详情不覆盖 B，提交 strategy_id/version 均属 B", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);

    let jobBody: Record<string, unknown> | null = null;
    await page.route(/\/api\/strategies$/, (route) =>
      route.fulfill({ json: { strategies: [STRATEGY_A, STRATEGY_B] } }),
    );
    // A 的详情故意延迟，模拟迟到响应；B 立即返回最新版本 v7。
    await page.route(/\/api\/strategies\/strat-a$/, async (route) => {
      await sleep(2_000);
      await route.fulfill({ json: strategyDetail(STRATEGY_A, 3, "A 旧版") });
    });
    await page.route(/\/api\/strategies\/strat-b$/, (route) =>
      route.fulfill({ json: strategyDetail(STRATEGY_B, 7, "B 最新版") }),
    );
    await page.route(/\/api\/market\/instruments$/, (route) =>
      route.fulfill({ json: INSTRUMENTS }),
    );
    await page.route(/\/api\/backtest\/jobs$/, async (route) => {
      jobBody = (route.request().postDataJSON() as Record<string, unknown>) ?? null;
      // 保持弹窗打开，只验证提交载荷（后续详情刷新非本项关注）。
      await route.fulfill({ status: 500, json: { detail: "e2e-only" } });
    });

    await page.goto("/backtest");
    await page.getByTestId("backtest-create").click();
    const modal = page.getByTestId("backtest-create-modal");
    await expect(modal).toBeVisible();

    const strategySelect = page.getByTestId("backtest-strategy-select");
    await strategySelect.click();
    await page.locator(".n-base-select-option").filter({ hasText: "策略 A" }).click();

    // A 在途时立即切 B。
    await strategySelect.click();
    await page.locator(".n-base-select-option").filter({ hasText: "策略 B" }).click();
    const versionSelect = page.getByTestId("backtest-version-select");
    await expect(versionSelect).toContainText("v7");

    // 等 A 的迟到响应落地（2s 延迟 + 余量），断言仍为 B。
    await page.waitForTimeout(2_600);
    await expect(strategySelect).toContainText("策略 B");
    await expect(versionSelect).toContainText("v7");
    await expect(versionSelect).not.toContainText("v3");

    // 等品种默认勾选加载完成（HIGH 流动性 rb）。
    await expect(page.getByTestId("backtest-instrument-select")).toContainText("rb");

    await page.getByTestId("backtest-create-submit").click();
    await expect.poll(() => jobBody, { timeout: 5_000 }).not.toBeNull();
    // 闭包内赋值，TS 控制流看不到；运行期已由 poll 保证非空。
    const submitted = jobBody as unknown as Record<string, unknown>;
    expect(submitted).toMatchObject({
      strategy_id: "strat-b",
      strategy_version: 7,
    });
    expect(submitted.symbols).toContain("rb");
  });
});

const DETAIL_E2E = {
  id: 11,
  strategy_id: "strat-e2e",
  owner_id: 1,
  owner_username: "e2e",
  name: "E2E 双击策略",
  type: "python",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
  current_version: 1,
  code: "class S: pass",
  params_schema: {},
  versions: [
    {
      version: 1,
      params: {},
      code: "class S: pass",
      code_hash: null,
      params_schema: {},
      changelog: "初始版本",
      created_at: "2026-11-13T00:00:00",
    },
  ],
  risk_limits: { max_symbol_margin_pct: "0.30", max_total_margin_pct: "0.90" },
  risk_source: "version",
  risk_editable: true,
};

/** 策略详情页公共 mock：详情 + 实例列表 + 账号列表；写请求延迟后 500（保持页面）。 */
async function installStrategyDetailMock(
  page: Page,
  postPattern: RegExp,
  counter: { value: number },
): Promise<void> {
  await page.route(/\/api\/strategies\/instances$/, (route) =>
    route.fulfill({ json: { instances: [] } }),
  );
  await page.route(/\/api\/strategies\/strat-e2e$/, (route) =>
    route.fulfill({ json: DETAIL_E2E }),
  );
  await page.route(/\/api\/accounts$/, (route) =>
    route.fulfill({ json: { accounts: [] } }),
  );
  await page.route(postPattern, async (route) => {
    counter.value += 1;
    await sleep(800);
    await route.fulfill({ status: 500, json: { detail: "e2e-only" } });
  });
}

test.describe("F-102 双击只产生一次写请求", () => {
  test("新建策略双击“创建”只发一次 POST", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);
    const counter = { value: 0 };
    await page.route(/\/api\/strategies$/, async (route) => {
      if (route.request().method() === "GET") {
        return route.fulfill({ json: { strategies: [] } });
      }
      counter.value += 1;
      await sleep(800);
      return route.fulfill({ status: 500, json: { detail: "e2e-only" } });
    });
    await page.route(/\/api\/strategies\/instances$/, (route) =>
      route.fulfill({ json: { instances: [] } }),
    );
    await page.route(/\/api\/accounts$/, (route) =>
      route.fulfill({ json: { accounts: [] } }),
    );

    await page.goto("/strategies");
    await page.getByRole("button", { name: "新建策略" }).click();
    const modal = page.locator(".n-modal").filter({ hasText: "新建策略" });
    await expect(modal).toBeVisible();
    await modal.locator("input").first().fill("F102 双击策略");

    await modal.getByRole("button", { name: "创建", exact: true }).dblclick();
    await page.waitForTimeout(1_400);
    expect(counter.value).toBe(1);
  });

  test("保存新版本双击只发一次 POST", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);
    const counter = { value: 0 };
    await installStrategyDetailMock(page, /\/api\/strategies\/strat-e2e\/versions$/, counter);

    await page.goto("/strategies/strat-e2e");
    const save = page.getByRole("button", { name: "保存新版本" });
    await expect(save).toBeEnabled();

    await save.dblclick();
    await page.waitForTimeout(1_400);
    expect(counter.value).toBe(1);
  });

  test("创建实例双击只发一次 POST", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);
    const counter = { value: 0 };
    await installStrategyDetailMock(page, /\/api\/strategies\/strat-e2e\/instances$/, counter);

    await page.goto("/strategies/strat-e2e");
    await page.getByRole("button", { name: "新建实例" }).click();
    const modal = page.locator(".n-modal").filter({ hasText: "新建运行实例" });
    await expect(modal).toBeVisible();

    await modal.getByRole("button", { name: "创建实例" }).dblclick();
    await page.waitForTimeout(1_400);
    expect(counter.value).toBe(1);
  });
});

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

  test("admin 选中内置策略任务可见扫描按钮", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);
    await installBacktestMock(page);

    await openBuiltinRun(page);
    const scan = page.getByTestId("backtest-scan");
    await expect(scan).toBeVisible();
    await scan.click();
    await expect(
      page.getByRole("heading", { name: "参数扫描（内置策略）", exact: true }),
    ).toBeVisible();
  });
});
