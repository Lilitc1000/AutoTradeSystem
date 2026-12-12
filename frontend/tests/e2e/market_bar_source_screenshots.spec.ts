/** CTP-E 验收截图：bar 来源徽标 + partial 合并 / 换月详情 / 保护单触发来源与 CRITICAL 原因。
 *
 *  隔离 lane：`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/market_bar_source_screenshots.spec.ts`
 *  真实登录 + 真实 Chromium 渲染；业务 API 走 E2E fixture mock，不写库、不碰生产/真实账号。
 *  每个页面在 1440/900/760 三个视口整页截图，落
 *  `backend/data/acceptance/20261122/ctp-ui/`，并写 manifest.json / screenshots.tsv。
 *  控制台检查：console.error + pageerror 必须为 0（登录前 401 探活的资源日志按既有口径过滤）。
 */
import { expect, test, type Page, type Route } from "@playwright/test";
import { resolveShotDir } from "./shot_dir";
import { VIEWPORTS, createShotManifest } from "./shot_manifest";
import { disableSse, installMarketShell, installSingleAccount } from "./market_fixtures";
import {
  defaultMockState,
  installMock,
  login,
  mockAccount,
  mockProtectiveRow,
  type MockProtectiveRow, openTradingDeskTab } from "./e2e_helpers";

const OUT_DIR = resolveShotDir(process.env.MARKET_BAR_SOURCE_SHOT_DIR, "ctp-ui");
const { collectBrowserErrors, capture, flushTsv } = createShotManifest(
  OUT_DIR,
  "真实 Chromium 渲染；业务 API 为 E2E fixture mock，不写库、不碰真实账号",
  { verifyPng: true },
);

// ---------------- market/rb fixture（沿用 bar_source.spec 口径） ----------------

const SYMBOL = "rb";
const MARKET_ACCOUNT_ID = 9911;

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
  await installSingleAccount(page, {
    id: MARKET_ACCOUNT_ID,
    name: "E2E-CTP-UI",
    userId: "e2e-ctp-ui",
  });
  await installMarketShell(page, { accountId: MARKET_ACCOUNT_ID, symbol: SYMBOL });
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

// ---------------- /protective-orders fixture（沿用 protective_trigger_source.spec） ----------------

const PROTECTIVE_ACCOUNT_ID = 101;

function protectiveRows(): MockProtectiveRow[] {
  return [
    {
      ...mockProtectiveRow({ id: 1, contract: "rb2701", status: "ARMED" }),
      last_risk_rule: "PROTECTIVE_TD_UNAVAILABLE",
      last_risk_severity: "CRITICAL",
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
      last_risk_severity: "HIGH",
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

/** 后 K 线周期跨页面/视角共享并持久化到 localStorage；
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

  test("工作台保护单 Tab：触发来源 + CRITICAL 原因 1440/900/760", async ({ page }) => {
    const errors = collectBrowserErrors(page);
    await login(page);
    await installProtectiveMock(page);

    for (const viewport of VIEWPORTS) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await openTradingDeskTab(page, "protective");
      const rows = page.getByTestId("protective-row");
      await expect(rows).toHaveCount(3);
      await expect(rows.nth(0).getByTestId("protective-trigger-source")).toHaveText("未触发");
      await expect(rows.nth(0).getByTestId("protective-risk-reason")).toContainText("CRITICAL");
      await expect(rows.nth(1).getByTestId("protective-trigger-source")).toContainText("CTP");
      await expect(rows.nth(2).getByTestId("protective-trigger-source")).toContainText("TQ 回退");
      await expect(page.getByTestId("protective-source-hint")).toContainText("TD 不可用");
      await capture(page, "protective-trigger", viewport, errors);
    }
    expect(errors).toEqual([]);
  });
});
