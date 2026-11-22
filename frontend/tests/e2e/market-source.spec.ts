/** F80-C2 行情来源/质量展示（不混源）E2E。
 *
 *  行情/账号/交易快照全部 route mock：不依赖交易时段、真实 CTP 会话与 SimNow 权限。
 *  验收点（docs/features/inventory.md §8.8/§8.9）：
 *  - LIVE 无 CTP：徽标「行情不可用」+ 价格/涨幅 `--` + 开仓/保护单禁用，不回落 TQ；
 *  - SIM：TQ 徽标；涨跌幅只按同源 pre_settlement（缺失 `--`）；
 *  - 五档按 depth_levels 实际档数渲染，CTP 1 档不得用 TQ 5 档补齐；
 *  - 过期快照显示「已过期」，价格保留但不显示实时涨跌；
 *  - 行情列表无实时快照显示 `--`，不用日线收盘冒充。
 *
 *  截图落 backend/data/acceptance/20261112/f80-c2-ui/（1280×720）。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const SHOT_DIR = resolveShotDir(process.env.MARKET_SOURCE_SHOT_DIR, "market-source");
const SYMBOL = "rb";
const ACCOUNT_ID = 9901;

function localTs(offsetMs = 0): string {
  const d = new Date(Date.now() - offsetMs);
  const pad = (n: number): string => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** 一份完整合同快照（source/quality/environment 必填，与后端 to_payload 对齐）。 */
function quotePayload(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    symbol: SYMBOL,
    contract: `${SYMBOL}2701`,
    environment: "LIVE",
    account_id: ACCOUNT_ID,
    source: "ctp",
    quality: "executable",
    available: true,
    live: true,
    ts: localTs(),
    last: "3032",
    pre_settlement: "3031",
    pre_close: "3024",
    open: "3025",
    high: "3039",
    low: "3028",
    volume: "123456",
    open_interest: "789012",
    bids: [
      ["3031", "12"],
      ["3030", "9"],
      ["3029", "7"],
      ["3028", "5"],
      ["3027", "3"],
    ],
    asks: [
      ["3033", "8"],
      ["3034", "6"],
      ["3035", "4"],
      ["3036", "2"],
      ["3037", "1"],
    ],
    depth_levels: 5,
    capability: "verified",
    age_seconds: 1,
    change_base_source: "ctp",
    change_unavailable_reason: null,
    quote_unavailable_reason: null,
    ...overrides,
  };
}

/** 禁用 SSE：真实 md.tick 会覆盖 mock 快照/盘口，导致断言抖动。 */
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

/** 单一激活账号（owner=当前登录用户），并用空交易快照隔离真实柜台接口。 */
async function installAccount(page: Page, environment: "LIVE" | "SIM"): Promise<void> {
  const meResp = await page.request.get("/api/auth/me");
  const me = meResp.ok() ? ((await meResp.json()) as { id?: number | null }) : {};
  const account = {
    id: ACCOUNT_ID,
    owner_id: me.id ?? null,
    name: "E2E-F80",
    broker_id: "9999",
    environment,
    effective_environment: environment,
    environment_warning: null,
    user_id: "e2e-f80",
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
        account_id: ACCOUNT_ID,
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
        account_id: ACCOUNT_ID,
        aggregate: false,
        pnl_scope: "account",
        daily_pnl_available: true,
        pnl_instances: 0,
        pnl_account_id: ACCOUNT_ID,
      },
    }),
  );
  await page.route("**/api/trading/orders**", (route) => route.fulfill({ json: { orders: [] } }));
  await page.route("**/api/trading/trades**", (route) => route.fulfill({ json: { trades: [] } }));
}

/** 单品种快照：闭包读 payload，测试内可改值后 reload。 */
async function installQuote(page: Page, read: () => Record<string, unknown>): Promise<void> {
  await page.route("**/api/market/quote?symbol=*", (route) =>
    route.fulfill({ json: read() }),
  );
}

async function shot(page: Page, name: string): Promise<void> {
  await page.waitForTimeout(400);
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png` });
}

test.describe("F80-C2 行情来源与质量展示", () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await disableSse(page);
  });

  test("LIVE 无 CTP 行情：价格 --、行情不可用徽标、开仓/保护单禁用", async ({ page }) => {
    await login(page);
    await installAccount(page, "LIVE");
    await installQuote(page, () =>
      quotePayload({
        source: null,
        quality: "unavailable",
        available: false,
        live: false,
        capability: "no_tick",
        age_seconds: null,
        change_base_source: null,
        quote_unavailable_reason: "CTP_NO_TICK",
      }),
    );
    await page.goto(`/market/${SYMBOL}`);

    // 详情页头部与下单面板各有一个徽标：这里断言头部（下单面板是 compact 模式）
    const header = page.locator(".quote-header");
    await expect(header.getByTestId("quote-source-tag")).toHaveText("行情不可用");
    await expect(header.getByTestId("quote-source-note")).toContainText("CTP 无行情推送");
    const price = page.locator(".qh-price");
    await expect(price).toContainText("--");
    // 不得显示 CTP 快照里的 last（不拿不可用行情冒充实时价）
    await expect(price).not.toContainText("3,032");
    // 五档不渲染任何档位
    await expect(page.locator(".ob-row")).toHaveCount(0);

    await expect(page.getByTestId("order-quote-blocked")).toBeVisible();
    await expect(page.getByTestId("order-quote-blocked")).toContainText("实盘开仓/保护单/R-10 已阻断");
    await expect(page.getByTestId("order-open-long")).toBeDisabled();
    await expect(page.getByTestId("order-open-short")).toBeDisabled();
    await expect(page.getByTestId("protective-entry")).toBeDisabled();

    await shot(page, "live-unavailable-1280x720");
  });

  test("SIM TQ 行情：TQ 仿真徽标、开仓可用、涨跌幅按同源昨结算", async ({ page }) => {
    await login(page);
    await installAccount(page, "SIM");
    await installQuote(page, () =>
      quotePayload({
        environment: "SIM",
        source: "tq",
        quality: "sim_executable",
        change_base_source: "tq",
      }),
    );
    await page.goto(`/market/${SYMBOL}`);

    const header = page.locator(".quote-header");
    await expect(header.getByTestId("quote-source-tag")).toHaveText("TQ 仿真");
    // 后端未给 change_pct（SSE/旧协议场景）：前端按同源昨结算补算
    const price = page.locator(".qh-price");
    await expect(price).toContainText("3,032.00");
    await expect(price).toContainText("+0.03%");

    // SIM 不因行情门禁用开仓
    await expect(page.getByTestId("order-quote-blocked")).toHaveCount(0);
    await expect(page.getByTestId("order-open-long")).toBeEnabled();
    // TQ 五档：完整 5 档，无占位
    await expect(page.locator(".ob-row")).toHaveCount(10);
    await expect(page.locator(".ob-placeholder")).toHaveCount(0);

    await shot(page, "sim-tq-1280x720");
  });

  test("涨跌幅基准缺失：只显示 --，不回退昨收/后端历史 change_pct", async ({ page }) => {
    await login(page);
    await installAccount(page, "SIM");
    await installQuote(page, () =>
      quotePayload({
        environment: "SIM",
        source: "tq",
        quality: "sim_executable",
        pre_settlement: null,
        change_base_source: null,
        change_pct: 0.26,
        prev_close: "3024",
      }),
    );
    await page.goto(`/market/${SYMBOL}`);

    const price = page.locator(".qh-price");
    await expect(price).toContainText("--");
    await expect(price).not.toContainText("0.26");

    await shot(page, "change-base-missing-1280x720");
  });

  test("CTP 1 档 vs TQ 5 档：按 depth_levels 渲染，不跨源补档", async ({ page }) => {
    let payload = quotePayload({
      environment: "SIM",
      source: "ctp",
      quality: "sim_executable",
      depth_levels: 1,
    });
    await login(page);
    await installAccount(page, "SIM");
    await installQuote(page, () => payload);
    await page.goto(`/market/${SYMBOL}`);

    const header = page.locator(".quote-header");
    await expect(header.getByTestId("quote-source-tag")).toHaveText("CTP 仿真");
    // bids/asks 被 mock 成 5 档，但 depth_levels=1：只允许 1 档真实档位 + 8 个占位
    await expect(page.locator(".ob-row")).toHaveCount(10);
    await expect(page.locator(".ob-row.ob-placeholder")).toHaveCount(8);
    await expect(page.getByTestId("orderbook-note")).toContainText("仅 1 档");
    await expect(page.getByTestId("orderbook-note")).toContainText("不跨源补档");
    await shot(page, "ctp-1level-1280x720");

    // 同一页面切到 TQ 五档：整块切换，5 档无占位
    payload = quotePayload({
      environment: "SIM",
      source: "tq",
      quality: "sim_executable",
      change_base_source: "tq",
      depth_levels: 5,
    });
    await page.reload();
    await expect(header.getByTestId("quote-source-tag")).toHaveText("TQ 仿真");
    await expect(page.locator(".ob-row")).toHaveCount(10);
    await expect(page.locator(".ob-placeholder")).toHaveCount(0);
    await expect(page.getByTestId("orderbook-note")).toHaveCount(0);
    await shot(page, "tq-5level-1280x720");
  });

  test("快照过期：徽标已过期，价格保留但涨跌幅 --", async ({ page }) => {
    await login(page);
    await installAccount(page, "SIM");
    await installQuote(page, () =>
      quotePayload({
        environment: "SIM",
        source: "tq",
        quality: "sim_executable",
        change_base_source: "tq",
        ts: localTs(10 * 60_000),
      }),
    );
    await page.goto(`/market/${SYMBOL}`);

    const header = page.locator(".quote-header");
    await expect(header.getByTestId("quote-source-tag")).toHaveText("已过期");
    await expect(header.getByTestId("quote-source-note")).toContainText("快照已过期");
    const price = page.locator(".qh-price");
    // 休市/过期：显示最近快照价格，但不显示为实时涨跌
    await expect(price).toContainText("3,032.00");
    await expect(price).toContainText("--");

    await shot(page, "stale-1280x720");
  });

  test("行情列表：无实时快照显示 -- 与行情不可用，日线收盘不冒充实时", async ({ page }) => {
    const instrument = {
      symbol: SYMBOL,
      name: "螺纹钢",
      exchange: "SHFE",
      multiplier: "10",
      tick_size: "1",
      margin_rate: "0.1",
      liquidity_tier: "HIGH",
      liquidity_basis: "avg_turnover_20d",
      last_close: 2900,
      prev_close: 2890,
      change_pct: 0.35,
      closes: [],
      today_closes: [],
      today_ts: [],
      day_start: null,
      has_night: true,
      has_minute: true,
    };
    let quotes: Record<string, Record<string, unknown>> = {};
    await login(page);
    await installAccount(page, "SIM");
    await page.route("**/api/market/instruments", (route) =>
      route.fulfill({ json: { instruments: [instrument] } }),
    );
    await page.route("**/api/market/quotes?symbols=*", (route) =>
      route.fulfill({ json: { quotes } }),
    );
    await page.goto("/market");

    const card = page.locator(".market-card").first();
    await expect(card).toBeVisible({ timeout: 15_000 });
    await expect(card.locator(".mc-price")).toContainText("--");
    await expect(card.locator(".mc-price")).not.toContainText("2,900");
    await expect(card.getByTestId("quote-source-tag")).toHaveText("行情不可用");
    await shot(page, "market-list-no-quote-1280x720");

    // 有实时快照：显示快照价 + 来源徽标
    quotes = {
      [SYMBOL]: quotePayload({
        environment: "SIM",
        source: "tq",
        quality: "sim_executable",
        change_base_source: "tq",
      }),
    };
    await page.reload();
    await expect(card.locator(".mc-price")).toContainText("3,032.00");
    await expect(card.locator(".mc-price")).toContainText("+0.03%");
    await expect(card.getByTestId("quote-source-tag")).toHaveText("TQ 仿真");
    await shot(page, "market-list-tq-1280x720");
  });
});
