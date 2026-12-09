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
import { writeFileSync } from "node:fs";
import { resolveShotDir } from "./shot_dir";
import { login } from "./e2e_helpers";

const OUT_DIR = resolveShotDir(process.env.COST_PROFILES_SHOT_DIR, "cost-ui");

interface Viewport {
  label: string;
  width: number;
  height: number;
}

const VIEWPORTS: Viewport[] = [
  { label: "1440", width: 1440, height: 900 },
  { label: "900", width: 900, height: 900 },
  { label: "760", width: 760, height: 900 },
];

interface ShotRecord {
  page: string;
  viewport: string;
  url: string;
  file: string;
  full_page: boolean;
  body_text_chars: number;
  console_errors: string[];
  page_errors: string[];
}

const records: ShotRecord[] = [];

function flushManifest(): void {
  writeFileSync(
    `${OUT_DIR}/manifest.json`,
    `${JSON.stringify(
      {
        generated_at: new Date().toISOString(),
        base_url: process.env.E2E_BASE_URL ?? null,
        note: "真实 Chromium 渲染；业务 API 为 E2E fixture mock，不写库",
        records,
      },
      null,
      2,
    )}\n`,
  );
}

/** 收集 console.error 与未捕获异常；过滤登录前 401 探活导致的资源加载日志。 */
function collectBrowserErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() !== "error") return;
    const text = msg.text();
    if (text.includes("Failed to load resource")) return;
    errors.push(`console.error: ${text}`);
  });
  page.on("pageerror", (err) => errors.push(`pageerror: ${err.message}`));
  return errors;
}

async function capture(
  page: Page,
  pageKey: string,
  viewport: Viewport,
  errors: string[],
): Promise<void> {
  await page.waitForTimeout(350);
  const bodyTextChars = await page.evaluate(() => document.body.innerText.trim().length);
  expect(bodyTextChars, `${pageKey} 页面内容不应为空白`).toBeGreaterThan(80);
  const file = `${pageKey}-${viewport.label}.png`;
  await page.screenshot({ path: `${OUT_DIR}/${file}`, fullPage: true });
  records.push({
    page: pageKey,
    viewport: `${viewport.width}x${viewport.height}`,
    url: page.url(),
    file,
    full_page: true,
    body_text_chars: bodyTextChars,
    console_errors: errors.filter((item) => item.startsWith("console.error:")),
    page_errors: errors.filter((item) => item.startsWith("pageerror:")),
  });
  flushManifest();
}

// ---------------- 成本配置页 fixture ----------------

const INSTRUMENTS = [
  { symbol: "rb", name: "螺纹钢", exchange: "SHFE" },
  { symbol: "cu", name: "沪铜", exchange: "SHFE" },
  { symbol: "zz", name: "未配置品种", exchange: "DCE" },
];

function costVersion(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    symbol: "rb",
    effective_from: "2026-01-01",
    exchange: "SHFE",
    commission_mode: "BY_NOTIONAL",
    open_per_lot: "0",
    open_rate: "0.0001",
    close_per_lot: "0",
    close_rate: "0.0001",
    close_today_per_lot: null,
    close_today_rate: null,
    close_yesterday_per_lot: null,
    close_yesterday_rate: null,
    broker_per_lot_fee: "0.01",
    broker_rate: "0",
    min_commission_per_order: "0",
    margin_exchange_rate: "0.12",
    margin_broker_rate: null,
    margin_holiday_rate: null,
    margin_holiday_multiplier: "1",
    slippage_mode: "NONE",
    slippage_value: "0",
    source: "EXCHANGE_DEFAULT",
    version: 1,
    note: "交易所基准，待按结算单校准。",
    created_by: "seed",
    created_at: "2026-01-01T09:00:00",
    ...overrides,
  };
}

const COST_VERSIONS: Record<string, Record<string, unknown>[]> = {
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

const BACKTEST_COST = {
  snapshot_hash: "hash-abc",
  profile_versions: [
    { symbol: "rb", version: 3, effective_from: "2026-10-01", source: "BROKER_SETTLEMENT" },
    { symbol: "cu", version: 2, effective_from: "2026-09-01", source: "EXCHANGE_DEFAULT" },
  ],
  commission_mode: "PER_LOT_PLUS_NOTIONAL",
  broker_per_lot_fee: "0.01",
  commission_total: "12345.60",
  slippage_mode: "NONE",
  slippage_total: "0",
  roll_cost: "240.00",
  margin_peak: "180000.00",
  margin_peak_utilization_pct: "62.5",
  margin_insufficient_rejects: 2,
  comparable: false,
};

const BACKTEST_TRADES = [
  {
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "2",
    price: "3800",
    commission: "12.34",
    pnl: null,
    ts: "2026-10-10T09:05:00+08:00",
    slippage_cost: "5.00",
    fee_detail: {
      commission_mode: "PER_LOT_PLUS_NOTIONAL",
      exchange_fee: "10.00",
      broker_per_lot_fee: "0.01",
      broker_rate: "0.0001",
      close_bucket: null,
      min_commission_per_order: "5.00",
      min_applied: false,
    },
  },
  {
    symbol: "rb",
    contract: "rb2701",
    direction: "SHORT",
    offset: "CLOSE_TODAY",
    quantity: "2",
    price: "3812",
    commission: "15.00",
    pnl: "24.00",
    ts: "2026-10-10T10:15:00+08:00",
    slippage_cost: "0.00",
    fee_detail: {
      commission_mode: "PER_LOT_PLUS_NOTIONAL",
      exchange_fee: "8.00",
      broker_per_lot_fee: "0.01",
      broker_rate: "0.0001",
      close_bucket: "TODAY",
      min_commission_per_order: "5.00",
      min_applied: true,
    },
  },
  {
    symbol: "cu",
    contract: "cu2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "1",
    price: "72000",
    commission: "3.00",
    pnl: null,
    ts: "2026-10-11T09:05:00+08:00",
    slippage_cost: null,
    fee_detail: null,
  },
];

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

// ---------------- 换月详情 fixture ----------------

const ROLL_ACCOUNT_ID = 9001;
const ROLL_PLAN_ID = "roll-cost-ui-1";

async function mockRolls(page: Page): Promise<void> {
  const resp = await page.request.get("/api/auth/me");
  const myId = resp.ok() ? (((await resp.json()) as { id?: number | null }).id ?? null) : null;

  await page.route("**/api/accounts*", (route: Route) => {
    const url = new URL(route.request().url());
    if (url.pathname !== "/api/accounts" || route.request().method() !== "GET") {
      return route.continue();
    }
    return route.fulfill({
      json: {
        accounts: [
          {
            id: ROLL_ACCOUNT_ID,
            owner_id: myId,
            name: "E2E-COST-UI",
            broker_id: "9999",
            user_id: "e2e-cost-ui",
            md_front: "tcp://127.0.0.1:1",
            trade_front: "tcp://127.0.0.1:1",
            is_active: true,
          },
        ],
      },
    });
  });

  const plan = {
    plan_id: ROLL_PLAN_ID,
    owner_id: myId ?? 1,
    account_id: ROLL_ACCOUNT_ID,
    symbol: "rb",
    old_contract: "rb2701",
    new_contract: "rb2705",
    direction: "LONG",
    trigger_source: "validated_event",
    status: "MANUAL_REQUIRED",
    ownership_kind: "STRATEGY",
    planned_qty: "2",
    strategy_qty: "2",
    manual_qty: "0",
    external_qty: "0",
    cost_unknown_qty: "0",
    reduced_qty: "0",
    close_filled: "0",
    open_filled: "0",
    cost_basis_source: "OWNERSHIP",
    cost_basis_price: "3000",
    event_ts: "2026-01-15T16:30:00",
    decision_ts: "2026-01-15T16:30:00",
    target_exec_bar_ts: "2026-01-16T09:00:00",
    detected_at: "2026-01-15T16:30:05",
    started_at: null,
    finished_at: null,
    attempts: 0,
    last_error: "COST_UNKNOWN",
  };

  const leg = (overrides: Record<string, unknown> = {}): Record<string, unknown> => ({
    leg_group: "STRATEGY",
    leg_type: "CLOSE_OLD",
    seq: 1,
    contract: "rb2701",
    direction: "LONG",
    quantity: "2",
    filled_qty: "0",
    status: "PENDING",
    protective_id: null,
    cost_basis_source: "NOT_APPLICABLE",
    cost_basis_price: "NOT_APPLICABLE",
    error: null,
    ...overrides,
  });

  await page.route("**/api/rolls**", (route: Route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (path === "/api/rolls" && req.method() === "GET") {
      return route.fulfill({ json: { rolls: [plan], account_id: ROLL_ACCOUNT_ID } });
    }
    if (path === `/api/rolls/${ROLL_PLAN_ID}` && req.method() === "GET") {
      return route.fulfill({
        json: {
          ...plan,
          legs: [
            leg({ status: "FILLED", filled_qty: "2", cost_basis_source: "OWNERSHIP", cost_basis_price: "3000" }),
            leg({ leg_type: "OPEN_NEW", seq: 2, contract: "rb2705", filled_qty: "0" }),
            leg({
              leg_type: "PROTECTIVE_REBUILD",
              seq: 3,
              contract: "rb2705",
              quantity: "2",
              protective_id: "po-roll-cost-ui-1",
            }),
          ],
          events: [
            {
              action: "roll.detected",
              actor: "system",
              detail: { plan_id: ROLL_PLAN_ID, reason: "validated_event" },
              created_at: "2026-01-15T16:30:05",
            },
            {
              action: "roll.manual_required",
              actor: "system",
              detail: { reason: "PROTECTIVE_PRICE_INVALID" },
              created_at: "2026-01-16T09:00:02",
            },
          ],
          risks: [
            {
              rule: "ROLL_MANUAL_REQUIRED",
              severity: "HIGH",
              detail: { reason: "PROTECTIVE_PRICE_INVALID" },
              created_at: "2026-01-16T09:00:02",
            },
            {
              rule: "ROLL_REDUCED_BY_POSITION_LIMIT",
              severity: "MEDIUM",
              detail: { reason: "ROLL_REDUCED_BY_POSITION_LIMIT" },
              created_at: "2026-01-16T09:00:03",
            },
          ],
        },
      });
    }
    return route.continue();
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
    await mockRolls(page);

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
