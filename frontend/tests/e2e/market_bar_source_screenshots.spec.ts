/** CTP-E 验收截图：bar 来源徽标 + partial 合并 / 换月详情 / 保护单触发来源与 P0 原因。
 *
 *  隔离 lane：`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/market_bar_source_screenshots.spec.ts`
 *  真实登录 + 真实 Chromium 渲染；业务 API 走 E2E fixture mock，不写库、不碰生产/真实账号。
 *  每个页面在 1440/900/760 三个视口整页截图，落
 *  `backend/data/acceptance/20261122/ctp-ui/`，并写 manifest.json / screenshots.tsv。
 *  控制台检查：console.error + pageerror 必须为 0（登录前 401 探活的资源日志按既有口径过滤）。
 */
import { expect, test, type Page, type Route } from "@playwright/test";
import { readFileSync, statSync, writeFileSync } from "node:fs";
import { resolveShotDir } from "./shot_dir";
import {
  defaultMockState,
  installMock,
  login,
  mockAccount,
  mockProtectiveRow,
  type MockProtectiveRow, openTradingDeskTab } from "./e2e_helpers";

const OUT_DIR = resolveShotDir(process.env.MARKET_BAR_SOURCE_SHOT_DIR, "ctp-ui");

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
  bytes: number;
  png_w: number;
  png_h: number;
  console_errors: string[];
  page_errors: string[];
}

const records: ShotRecord[] = [];

function pngSize(path: string): { width: number; height: number } {
  const buf = readFileSync(path);
  return { width: buf.readUInt32BE(16), height: buf.readUInt32BE(20) };
}

function flushManifest(): void {
  writeFileSync(
    `${OUT_DIR}/manifest.json`,
    `${JSON.stringify(
      {
        generated_at: new Date().toISOString(),
        base_url: process.env.E2E_BASE_URL ?? null,
        note: "真实 Chromium 渲染；业务 API 为 E2E fixture mock，不写库、不碰真实账号",
        records,
      },
      null,
      2,
    )}\n`,
  );
}

function flushTsv(): void {
  const header = [
    "file",
    "bytes",
    "png_w",
    "png_h",
    "viewport",
    "url",
    "console_errors",
    "page_errors",
  ];
  const lines = records.map((r) =>
    [
      r.file,
      r.bytes,
      r.png_w,
      r.png_h,
      r.viewport,
      r.url,
      r.console_errors.length,
      r.page_errors.length,
    ].join("\t"),
  );
  writeFileSync(`${OUT_DIR}/screenshots.tsv`, `${[header.join("\t"), ...lines].join("\n")}\n`);
}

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
  const path = `${OUT_DIR}/${file}`;
  await page.screenshot({ path, fullPage: true });
  const bytes = statSync(path).size;
  const { width, height } = pngSize(path);
  // 非空白兜底：正文有实质文本 + 截图像素宽度与视口一致 + 文件不是空白压缩的小图。
  expect(bytes, `${file} 不应是空白小图`).toBeGreaterThan(5000);
  expect(width).toBe(viewport.width);
  records.push({
    page: pageKey,
    viewport: `${viewport.width}x${viewport.height}`,
    url: page.url(),
    file,
    full_page: true,
    body_text_chars: bodyTextChars,
    bytes,
    png_w: width,
    png_h: height,
    console_errors: errors.filter((item) => item.startsWith("console.error:")),
    page_errors: errors.filter((item) => item.startsWith("pageerror:")),
  });
  flushManifest();
}

/** 静默 EventSource，避免隔离栈无行情流时干扰。 */
async function disableSse(page: Page): Promise<void> {
  await page.addInitScript(() => {
    class SilentEventSource {
      onopen: (() => void) | null = null;
      onmessage: ((event: MessageEvent) => void) | null = null;
      onerror: (() => void) | null = null;
      readyState = 1;
      close(): void {}
    }
    Object.defineProperty(window, "EventSource", {
      configurable: true,
      writable: true,
      value: SilentEventSource,
    });
  });
}

// ---------------- market/rb fixture（沿用 bar_source.spec 口径） ----------------

const SYMBOL = "rb";
const MARKET_ACCOUNT_ID = 9911;

function localTs(offsetMs = 0): string {
  const d = new Date(Date.now() - offsetMs);
  const p = (n: number): string => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function bar(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    ts: "2026-11-21T09:30:00",
    open: 3500,
    high: 3518,
    low: 3490,
    close: 3510,
    volume: 40,
    open_interest: 1000,
    final: true,
    ...overrides,
  };
}

async function installMarketMock(page: Page): Promise<void> {
  const meResp = await page.request.get("/api/auth/me");
  const me = meResp.ok() ? ((await meResp.json()) as { id?: number | null }) : {};
  const account = {
    id: MARKET_ACCOUNT_ID,
    owner_id: me.id ?? null,
    name: "E2E-CTP-UI",
    broker_id: "9999",
    environment: "LIVE",
    effective_environment: "LIVE",
    environment_warning: null,
    user_id: "e2e-ctp-ui",
    app_id: "simnow_client_test",
    md_front: "tcp://127.0.0.1:1",
    trade_front: "tcp://127.0.0.1:1",
    is_active: true,
    has_auth_code: true,
    last_test_ok: null,
    last_test_at: null,
    last_test_msg: null,
    created_at: localTs(),
  };
  await page.route("**/api/accounts", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({ json: { accounts: [account] } });
  });
  await page.route("**/api/trading/positions**", (route) =>
    route.fulfill({
      json: {
        positions: [],
        local_positions: [],
        broker_positions: [],
        source: "LOCAL",
        broker_available: false,
        broker_ok: false,
        broker_checked_at: null,
        account_id: MARKET_ACCOUNT_ID,
        aggregate: false,
      },
    }),
  );
  await page.route("**/api/trading/account-summary**", (route) =>
    route.fulfill({
      json: {
        equity: "0",
        realized: "0",
        unrealized: "0",
        margin_used: "0",
        available: "0",
        risk_ratio: "0",
        position_count: 0,
        initial_capital: "0",
        pnl_date: null,
        estimated: true,
        source: "LOCAL",
        broker_checked_at: null,
        account_id: MARKET_ACCOUNT_ID,
        aggregate: false,
        pnl_scope: "account",
        daily_pnl_available: true,
        pnl_instances: 0,
        pnl_account_id: MARKET_ACCOUNT_ID,
      },
    }),
  );
  await page.route("**/api/trading/orders**", (route) => route.fulfill({ json: { orders: [] } }));
  await page.route("**/api/trading/trades**", (route) => route.fulfill({ json: { trades: [] } }));
  await page.route("**/api/market/quote?symbol=*", (route) =>
    route.fulfill({
      json: {
        symbol: SYMBOL,
        contract: `${SYMBOL}2701`,
        environment: "LIVE",
        account_id: MARKET_ACCOUNT_ID,
        source: "ctp",
        quality: "executable",
        available: true,
        live: true,
        ts: localTs(),
        last: "3032",
        pre_settlement: "3031",
        change_base_source: "ctp",
        bids: [["3031", "1"]],
        asks: [["3033", "1"]],
        depth_levels: 1,
      },
    }),
  );
  await page.route("**/api/market/instruments", (route) =>
    route.fulfill({
      json: {
        instruments: [
          {
            symbol: SYMBOL,
            name: "螺纹钢",
            exchange: "SHFE",
            multiplier: "10",
            tick_size: "1",
            last_close: 3000,
            prev_close: 2990,
            change_pct: 0.3,
            has_night: true,
            has_minute: true,
          },
        ],
      },
    }),
  );
  await page.route("**/api/market/intervals", (route) =>
    route.fulfill({
      json: {
        intervals: [
          { key: "1m", minutes: 1 },
          { key: "5m", minutes: 5 },
          { key: "day", minutes: 1440 },
        ],
      },
    }),
  );
  // LIVE canonical=TQ + 5m partial：徽标「TQ 回退」且 note 合并 partial 提示。
  await page.route("**/api/market/bars**", (route) => {
    const url = new URL(route.request().url());
    const interval = url.searchParams.get("interval") ?? "day";
    return route.fulfill({
      json: {
        symbol: SYMBOL,
        interval,
        bars: [bar({ source: "tq", partial: interval !== "day", final: interval === "day" })],
        source: "parquet",
      },
    });
  });
}

// ---------------- /rolls fixture（沿用 rolls.spec / cost_ui 口径） ----------------

const ROLL_ACCOUNT_ID = 9001;
const ROLL_PLAN_ID = "roll-ctp-ui-1";

function rollLeg(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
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
  };
}

async function installRollsMock(page: Page): Promise<void> {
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
            name: "E2E-CTP-UI-ROLL",
            broker_id: "9999",
            user_id: "e2e-ctp-ui-roll",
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
            rollLeg({ status: "FILLED", filled_qty: "2", cost_basis_source: "OWNERSHIP", cost_basis_price: "3000" }),
            rollLeg({ leg_type: "OPEN_NEW", seq: 2, contract: "rb2705", filled_qty: "0" }),
            rollLeg({
              leg_type: "PROTECTIVE_REBUILD",
              seq: 3,
              contract: "rb2705",
              quantity: "2",
              protective_id: "po-roll-ctp-ui-1",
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
              severity: "P1",
              detail: { reason: "PROTECTIVE_PRICE_INVALID" },
              created_at: "2026-01-16T09:00:02",
            },
            {
              rule: "ROLL_REDUCED_BY_POSITION_LIMIT",
              severity: "P2",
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

// ---------------- /protective-orders fixture（沿用 protective_trigger_source.spec） ----------------

const PROTECTIVE_ACCOUNT_ID = 101;

function protectiveRows(): MockProtectiveRow[] {
  return [
    {
      ...mockProtectiveRow({ id: 1, contract: "rb2701", status: "ARMED" }),
      last_risk_rule: "PROTECTIVE_TD_UNAVAILABLE",
      last_risk_severity: "P0",
      last_risk_detail: "TD 健康检查失败，保持保护中不报单",
    },
    {
      ...mockProtectiveRow({
        id: 2,
        contract: "rb2702",
        status: "TRIGGERED",
        triggered_at: "2026-11-22T09:30:00",
      }),
      trigger_quote_source: "ctp",
      trigger_quote_ts: "2026-11-22T09:30:00",
      last_risk_rule: "PROTECTIVE_QUOTE_UNAVAILABLE",
      last_risk_severity: "P1",
      last_risk_detail: "无 CTP 且 TQ 已过期",
    },
    {
      ...mockProtectiveRow({
        id: 3,
        contract: "rb2703",
        status: "TRIGGERED",
        triggered_at: "2026-11-22T09:31:00",
      }),
      trigger_quote_source: "tq_fallback",
      trigger_quote_ts: "2026-11-22T09:31:00",
    },
  ];
}

async function installProtectiveMock(page: Page): Promise<void> {
  const state = defaultMockState([mockAccount(PROTECTIVE_ACCOUNT_ID, "E2E-CTP-UI-PROT", true)]);
  state.protectiveOrders = protectiveRows();
  await installMock(page, state);
  // mock 安装后整页重载，账号上下文才切到 mock 账号（Tab 切换不重载 store）。
  await page.goto("/dashboard");
}

// ---------------- 用例 ----------------

/** 批次 1 后 K 线周期跨页面/视角共享并持久化到 localStorage；
 *  截图用例需在每个视角打开 `/market/:symbol` 时回到默认 `day`，
 *  否则上一视角点击 5分 后的周期会泄漏到下一视角，徽标从「TQ 回退」变成「不完整」。 */
async function resetKlineIntervalToDay(page: Page): Promise<void> {
  await page.addInitScript((key) => {
    try {
      window.localStorage.setItem(key, "day");
    } catch {
      // localStorage 不可用时页面自身即回退 day，无需额外处理。
    }
  }, "ats.market.interval.v1");
}

test.describe("CTP-E UI 截图证据", () => {
  test.afterAll(() => flushTsv());

  test("/market/rb：bar 来源徽标（TQ 回退）+ 5m partial 合并 1440/900/760", async ({ page }) => {
    const errors = collectBrowserErrors(page);
    await disableSse(page);
    await login(page);
    await installMarketMock(page);
    // 每次导航（每个视角打开行情页）前把共享周期重置为 day，隔离上一视角的 5m 选择。
    await resetKlineIntervalToDay(page);

    for (const viewport of VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.goto(`/market/${SYMBOL}`);
      // day：LIVE 下 canonical=TQ → 「TQ 回退」，不得显示 CTP 实时。
      await expect(page.getByTestId("bar-source-tag")).toHaveText("TQ 回退");
      await expect(page.getByTestId("bar-source-tag")).not.toHaveText("CTP");
      await capture(page, "market-bar-fallback", viewport, errors);

      // 5m partial：完整性标签合并为一个「不完整」，说明写明确粒度，无第二个 partial tag。
      await page.getByRole("button", { name: "5分", exact: true }).click();
      await expect(page.getByTestId("bar-source-tag")).toHaveText("不完整");
      await expect(page.getByTestId("bar-source-note")).toContainText("5 分钟数据不完整");
      await expect(page.getByTestId("bar-partial-hint")).toHaveCount(0);
      await expect(page.getByTestId("bar-source-tag")).toHaveCount(1);
      await capture(page, "market-bar-partial", viewport, errors);
    }
    expect(errors).toEqual([]);
  });

  test("/rolls：换月详情/换月标记 1440/900/760", async ({ page }) => {
    const errors = collectBrowserErrors(page);
    await login(page);
    await installRollsMock(page);

    for (const viewport of VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.goto("/rolls");
      await expect(page.locator("h1.page-title")).toHaveText("换月");
      await expect(page.getByTestId("rolls-row").first()).toBeVisible();
      await page.getByTestId("rolls-row").first().click();
      await expect(page.getByTestId("rolls-detail-body")).toBeVisible();
      await expect(page.getByText("重建保护单").first()).toBeVisible();
      await page.getByTestId("rolls-detail-secondary-toggle").click();
      await expect(page.getByText("不适用").first()).toBeVisible();
      await capture(page, "rolls-detail", viewport, errors);
    }
    expect(errors).toEqual([]);
  });

  test("工作台保护单 Tab：触发来源 + P0 原因 1440/900/760", async ({ page }) => {
    const errors = collectBrowserErrors(page);
    await login(page);
    await installProtectiveMock(page);

    for (const viewport of VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await openTradingDeskTab(page, "protective");
      const rows = page.getByTestId("protective-row");
      await expect(rows).toHaveCount(3);
      await expect(rows.nth(0).getByTestId("protective-trigger-source")).toHaveText("未触发");
      await expect(rows.nth(0).getByTestId("protective-risk-reason")).toContainText("P0");
      await expect(rows.nth(1).getByTestId("protective-trigger-source")).toContainText("CTP");
      await expect(rows.nth(2).getByTestId("protective-trigger-source")).toContainText("TQ 回退");
      await expect(page.getByTestId("protective-source-hint")).toContainText("TD 不可用");
      await capture(page, "protective-trigger", viewport, errors);
    }
    expect(errors).toEqual([]);
  });
});
