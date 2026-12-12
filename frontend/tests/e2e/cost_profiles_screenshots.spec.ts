/** 验收截图：成本配置页 / 回测成本块 / 换月详情保护单标记（只截图，不改业务）。
 *
 *  隔离 lane：`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/cost_profiles_screenshots.spec.ts`
 *  真实登录 + 真实 Chromium 渲染；业务接口沿用既有 E2E fixture 模式 `page.route` mock，
 *  不写库、不碰生产/真实账号。
 *
 *  每个页面在 1440/900/760 三个视口截图（整页），落
 *  `backend/data/acceptance/20261121/cost-ui/`，并写 manifest.json（URL/viewport/控制台错误）。
 *  控制台检查：捕获 console.error 与 pageerror；登录前 401 探活产生的
 *  "Failed to load resource" 属浏览器网络日志，按既有 rolls.spec 口径过滤。
 */
import { expect, test, type Page, type Route } from "@playwright/test";
import type { CostProfileVersionView } from "../../src/api/cost_profiles";
import { resolveShotDir } from "./shot_dir";
import { VIEWPORTS, createShotManifest } from "./shot_manifest";
import { login } from "./e2e_helpers";
import { costVersionFixture as costVersion } from "./cost_fixtures";
import {
  costPayloadFixture as BACKTEST_COST,
  costTradesFixture as BACKTEST_TRADES,
} from "./backtest_cost_fixtures";
import { installRollsDetailMock } from "./rolls_fixtures";

const OUT_DIR = resolveShotDir(process.env.COST_PROFILES_SHOT_DIR, "cost-ui");
const { collectBrowserErrors, capture } = createShotManifest(
  OUT_DIR,
  "真实 Chromium 渲染；业务 API 为 E2E fixture mock，不写库",
);

// ---------------- 成本配置页 fixture ----------------

const INSTRUMENTS = [
  { symbol: "rb", name: "螺纹钢", exchange: "SHFE" },
  { symbol: "cu", name: "沪铜", exchange: "SHFE" },
  { symbol: "zz", name: "未配置品种", exchange: "DCE" },
];

const COST_VERSIONS: Record<string, CostProfileVersionView[]> = {
  rb: [
    costVersion({ version: 2, effective_from: "2026-10-01", source: "EXCHANGE_DEFAULT" }),
    costVersion({ version: 1, effective_from: "2026-01-01", source: "BROKER_SETTLEMENT" }),
  ],
  cu: [
    costVersion({
      symbol: "cu",
      version: 1,
      effective_from: "2026-03-01",
      commission_mode: "PER_LOT",
      open_per_lot: "3",
      close_per_lot: "3",
      open_rate: "0",
      close_rate: "0",
      margin_exchange_rate: "0.1",
      margin_broker_rate: "0.11",
      source: "BROKER_SETTLEMENT",
      note: "券商结算单 2026-03。",
    }),
  ],
  zz: [],
};

async function mockCosts(page: Page): Promise<void> {
  await page.route("**/api/market/instruments", (route: Route) =>
    route.fulfill({ json: { instruments: INSTRUMENTS } }),
  );
  await page.route("**/api/cost-profiles**", (route: Route) => {
    const url = new URL(route.request().url());
    const match = /^\/api\/cost-profiles\/([^/]+)\/versions$/.exec(url.pathname);
    if (match) {
      const symbol = decodeURIComponent(match[1]);
      return route.fulfill({ json: { symbol, versions: COST_VERSIONS[symbol] ?? [] } });
    }
    return route.continue();
  });
}

// ---------------- 回测详情 fixture ----------------

const RUN_ID = "bt-cost-new";

const BACKTEST_SUMMARY = {
  run_id: RUN_ID,
  owner_id: 1,
  strategy_id: "USER_STRATEGY",
  strategy_name: "E2E 成本策略",
  param_version: 1,
  universe: ["rb", "cu"],
  interval_minutes: 1440,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-10-12T08:00:00+08:00",
  start_date: "2026-10-01T09:00:00+08:00",
  end_date: "2026-10-12T15:00:00+08:00",
  started_at: "2026-10-12T08:00:00+08:00",
  finished_at: "2026-10-12T08:01:00+08:00",
};

const BACKTEST_REPORT = {
  run_id: RUN_ID,
  config: {
    strategy_name: "E2E 成本策略",
    signal_intervals: ["day"],
    execution_interval: "1m",
    roll_count: 1,
    roll_verified: 1,
    roll_unverified: 0,
    roll_tqsdk: 0,
    roll_mapping_exceptions: 0,
    roll_adjust: "difference",
    roll_events: [],
    cost: BACKTEST_COST,
  },
  metrics: {
    total_return_pct: "12.5",
    max_drawdown_pct: "3.2",
    sharpe: "1.1",
    win_rate_pct: "55",
    trade_count: String(BACKTEST_TRADES.length),
  },
  signal_stats: {},
  equity_points: 0,
  trade_count: BACKTEST_TRADES.length,
  created_at: "2026-10-12T08:01:00+08:00",
};

async function mockBacktest(page: Page): Promise<void> {
  await page.route("**/api/backtest/**", (route: Route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/backtest/runs") {
      return route.fulfill({ json: { runs: [BACKTEST_SUMMARY] } });
    }
    if (path === `/api/backtest/runs/${RUN_ID}`) {
      return route.fulfill({ json: BACKTEST_SUMMARY });
    }
    if (path === `/api/backtest/runs/${RUN_ID}/trades`) {
      return route.fulfill({
        json: { run_id: RUN_ID, total: BACKTEST_TRADES.length, trades: BACKTEST_TRADES },
      });
    }
    if (path === `/api/backtest/runs/${RUN_ID}/equity`) {
      return route.fulfill({ json: { run_id: RUN_ID, points: [] } });
    }
    if (path === `/api/backtest/reports/${RUN_ID}`) {
      return route.fulfill({
        json: {
          run_id: RUN_ID,
          status: "SUCCEEDED",
          error: null,
          report: BACKTEST_REPORT,
          trades: BACKTEST_TRADES,
        },
      });
    }
    return route.fulfill({ status: 404, json: { detail: "mock" } });
  });
}

// ---------------- 用例 ----------------

test.describe("成本 UI 截图证据", () => {
  test("成本配置页 1440/900/760", async ({ page }) => {
    const errors = collectBrowserErrors(page);
    await login(page);
    await mockCosts(page);

    for (const viewport of VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.goto("/settings/costs");
      await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();
      await expect(page.getByTestId("cost-row").first()).toBeVisible();
      await expect(page.getByTestId("cost-summary")).toBeVisible();
      await capture(page, "costs", viewport, errors);
    }
    expect(errors).toEqual([]);
  });

  test("回测详情成本块 1440/900/760", async ({ page }) => {
    const errors = collectBrowserErrors(page);
    await login(page);
    await mockBacktest(page);

    for (const viewport of VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.goto(`/backtest/${RUN_ID}`);
      await expect(page.getByTestId("backtest-detail-card")).toBeVisible();
      const block = page.getByTestId("backtest-cost-block");
      await expect(block).toBeVisible();
      await expect(block.getByTestId("backtest-cost-commission")).toContainText("12,345.6 元");
      // 展开手续费明细，截图同时体现成本块与逐笔明细。
      const toggles = page.getByTestId("backtest-trade-fee-toggle");
      if ((await toggles.count()) > 0) {
        await toggles.first().click();
        await expect(page.getByTestId("backtest-trade-fee-detail")).toBeVisible();
      }
      await capture(page, "backtest-cost", viewport, errors);
    }
    expect(errors).toEqual([]);
  });

  test("换月详情/保护单标记 1440/900/760", async ({ page }) => {
    const errors = collectBrowserErrors(page);
    await login(page);
    await installRollsDetailMock(page, {
      accountName: "E2E-COST-UI",
      accountUserId: "e2e-cost-ui",
      planId: "roll-cost-ui-1",
      protectiveId: "po-roll-cost-ui-1",
    });

    for (const viewport of VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.goto("/rolls");
      await expect(page.locator("h1.page-title")).toHaveText("换月");
      await page.getByTestId("rolls-row").first().click();
      await expect(page.getByTestId("rolls-detail-body")).toBeVisible();
      await expect(page.getByText("重建保护单").first()).toBeVisible();
      await page.getByTestId("rolls-detail-secondary-toggle").click();
      await expect(page.getByText("不适用").first()).toBeVisible();
      await capture(page, "rolls-detail", viewport, errors);
    }
    expect(errors).toEqual([]);
  });
});
