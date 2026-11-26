/** F-80-E / SYMBOL-STATE-03：行情 unavailable + 残留 SSE tick 的闪烁稳定性 E2E。
 *
 *  背景：实时快照先被判为 `quality="unavailable"`（LIVE 无 CTP），随后仍有
 *  `md.tick.{symbol}` 帧到达（tick 通常不带 quality，或仍带 unavailable）。此时：
 *  - 头部价格必须保持 `--`，不得被 tick 的价格（9999）或旧快照价格（3032）抬回；
 *  - 徽标必须保持「行情不可用」，不得闪成 CTP/TQ；
 *  - 注入后多观察一段时间仍稳定（不闪回）。
 *
 *  全部依赖 route mock + 可控 EventSource：不连真实 CTP、不依赖交易时段；
 *  账号/持仓/交易接口沿用 market-source.spec.ts 的同类 mock（E2E 专用假账号）。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";

const SYMBOL = "rb";
const ACCOUNT_ID = 9901;
/** REST 快照里的旧价：不可用质量下不得展示。 */
const OLD_PRICE = "3032";
/** 残留 tick 的价格：必须被质量锁定挡住。 */
const STALE_TICK_PRICE = "9999";

function localTs(offsetMs = 0): string {
  const d = new Date(Date.now() - offsetMs);
  const pad = (n: number): string => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** LIVE 无 CTP 行情：不可用质量 + 旧价 last（用于证明页面不是靠清空 last 来隐藏）。 */
function unavailableQuote(): Record<string, unknown> {
  return {
    symbol: SYMBOL,
    contract: `${SYMBOL}2701`,
    environment: "LIVE",
    account_id: ACCOUNT_ID,
    source: null,
    quality: "unavailable",
    available: false,
    live: false,
    ts: localTs(),
    last: OLD_PRICE,
    pre_settlement: "3031",
    pre_close: "3024",
    open: "3025",
    high: "3039",
    low: "3028",
    volume: "123456",
    open_interest: "789012",
    bids: [],
    asks: [],
    depth_levels: 0,
    capability: "no_tick",
    age_seconds: null,
    change_base_source: null,
    change_unavailable_reason: null,
    quote_unavailable_reason: "CTP_NO_TICK",
  };
}

/** 残留 tick：默认不带 quality/source（真实 md.tick 常见形态），价格故意明显不同。 */
function tickPayload(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    symbol: SYMBOL,
    contract: `${SYMBOL}2701`,
    ts: new Date().toISOString(),
    last: STALE_TICK_PRICE,
    open: STALE_TICK_PRICE,
    high: STALE_TICK_PRICE,
    low: STALE_TICK_PRICE,
    avg: STALE_TICK_PRICE,
    volume: "1",
    open_interest: "2",
    environment: "LIVE",
    account_id: ACCOUNT_ID,
    live: true,
    ...overrides,
  };
}

interface FakeSseScope {
  EventSource: unknown;
  __emitSse: (channel: string, payload: unknown) => number;
}

/** 可控 EventSource：记录每次订阅的频道，测试内按频道主动推帧。
 *  只向仍打开且确实订阅该频道的连接投递，避免把帧发给已被 store 重建掉的旧连接。 */
async function installControllableSse(page: Page): Promise<void> {
  await page.addInitScript(() => {
    interface FakeSource {
      url: string;
      channels: string[];
      readyState: number;
      onopen: (() => void) | null;
      onmessage: ((event: { data: string }) => void) | null;
      onerror: (() => void) | null;
      close: () => void;
    }

    class FakeEventSource implements FakeSource {
      static instances: FakeEventSource[] = [];
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSED = 2;
      url: string;
      channels: string[];
      readyState = 1;
      onopen: (() => void) | null = null;
      onmessage: ((event: { data: string }) => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(url: string) {
        this.url = url;
        const query = url.includes("?") ? url.slice(url.indexOf("?") + 1) : "";
        const channels = new URLSearchParams(query).get("channels") ?? "";
        this.channels = channels.split(",").filter((item) => item.length > 0);
        FakeEventSource.instances.push(this);
        queueMicrotask(() => this.onopen?.());
      }
      close(): void {
        this.readyState = FakeEventSource.CLOSED;
      }
    }

    const scope = window as unknown as FakeSseScope;
    scope.EventSource = FakeEventSource;
    scope.__emitSse = (channel, payload) => {
      let delivered = 0;
      for (const source of FakeEventSource.instances) {
        if (source.readyState !== FakeEventSource.OPEN) continue;
        if (!source.channels.includes(channel)) continue;
        source.onmessage?.({ data: JSON.stringify({ channel, payload }) });
        delivered += 1;
      }
      return delivered;
    };
  });
}

/** 单一激活账号（owner=当前登录用户），并用空交易快照隔离真实柜台接口。 */
async function installAccount(page: Page): Promise<void> {
  const meResp = await page.request.get("/api/auth/me");
  const me = meResp.ok() ? ((await meResp.json()) as { id?: number | null }) : {};
  const account = {
    id: ACCOUNT_ID,
    owner_id: me.id ?? null,
    name: "E2E-FLICKER",
    broker_id: "9999",
    environment: "LIVE",
    effective_environment: "LIVE",
    environment_warning: null,
    user_id: "e2e-flicker",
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
  await page.route("**/api/protective-orders**", (route) =>
    route.fulfill({ json: { protective_orders: [] } }),
  );
}

/** 行情相关接口全部走 mock：不读真实 parquet/Redis，也不受交易时段影响。
 *  bars 返回空，避免真实历史价（可能恰好含 3032）干扰“旧价不可见”断言。 */
async function installMarketMocks(page: Page): Promise<void> {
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
  await page.route("**/api/market/quote?symbol=*", (route) =>
    route.fulfill({ json: unavailableQuote() }),
  );
  await page.route("**/api/market/instruments", (route) =>
    route.fulfill({ json: { instruments: [instrument] } }),
  );
  await page.route("**/api/market/intervals", (route) =>
    route.fulfill({ json: { intervals: [{ key: "day", minutes: 1440 }] } }),
  );
  await page.route("**/api/market/bars**", async (route) => {
    const url = new URL(route.request().url());
    await route.fulfill({
      json: {
        symbol: url.searchParams.get("symbol") ?? SYMBOL,
        interval: url.searchParams.get("interval") ?? "day",
        bars: [],
        source: "e2e",
        hint: "E2E mock：无 K 线数据",
      },
    });
  });
  await page.route("**/api/market/ctp/manual-view", (route) =>
    route.fulfill({ json: { status: "ok" } }),
  );
}

/** 向页面实际订阅的 md.tick.{symbol} 推一帧；返回投递到的连接数。 */
async function emitTick(page: Page, payload: Record<string, unknown>): Promise<number> {
  return page.evaluate(
    ({ channel, body }) => {
      const emit = (window as unknown as FakeSseScope).__emitSse;
      if (typeof emit !== "function") throw new Error("__emitSse 未注入");
      return emit(channel, body);
    },
    { channel: `md.tick.${SYMBOL}`, body: payload },
  );
}

interface MarketDiagSnapshot {
  received: number;
  applied: number;
}

async function readDiag(page: Page): Promise<MarketDiagSnapshot> {
  return page.evaluate(() => {
    const value = (
      window as unknown as {
        __ATS_MARKET_DIAG__?: { received?: number; applied?: number };
      }
    ).__ATS_MARKET_DIAG__;
    return { received: value?.received ?? 0, applied: value?.applied ?? 0 };
  });
}

interface HeaderSample {
  price: string;
  badge: string;
}

/** 连续采样 600ms 的头部价格与徽标：证明 tick 应用后没有短暂闪回旧价/实时徽标。 */
async function sampleHeader(page: Page, count = 12, gapMs = 50): Promise<HeaderSample[]> {
  return page.evaluate(
    async ({ count: total, gapMs: gap }) => {
      const out: { price: string; badge: string }[] = [];
      for (let index = 0; index < total; index += 1) {
        out.push({
          price:
            document.querySelector('[data-testid="quote-price"]')?.textContent ?? "",
          badge:
            document.querySelector(
              '.quote-header [data-testid="quote-source-tag"]',
            )?.textContent ?? "",
        });
        await new Promise((resolve) => setTimeout(resolve, gap));
      }
      return out;
    },
    { count, gapMs },
  );
}

/** 头部保持不可用：价格/统计字段 `--`，徽标「行情不可用」，旧价与 tick 价均不出现。 */
async function expectStableUnavailable(page: Page): Promise<void> {
  const header = page.locator(".quote-header");
  const pageBody = page.locator(".symbol-page");

  await expect(header.getByTestId("quote-source-tag")).toHaveText("行情不可用");
  await expect(header.getByTestId("quote-source-note")).toContainText("CTP 无行情推送");
  await expect(page.getByTestId("quote-price")).toContainText("--");
  await expect(page.getByTestId("quote-price")).not.toContainText(STALE_TICK_PRICE);
  // 头部统一门禁：今开/最高等字段同样不得混排旧值。
  await expect(page.getByTestId("quote-open")).toContainText("--");
  await expect(page.getByTestId("quote-open")).not.toContainText(STALE_TICK_PRICE);

  await expect(pageBody).not.toContainText("3,032");
  await expect(pageBody).not.toContainText(OLD_PRICE);
  await expect(pageBody).not.toContainText(STALE_TICK_PRICE);

  // 注入后持续观察：不得出现「价格变实时价」或「徽标闪成 CTP/TQ」的帧。
  const samples = await sampleHeader(page);
  expect(samples.length).toBeGreaterThan(0);
  for (const sample of samples) {
    expect(sample.price).toContain("--");
    expect(sample.price).not.toContain(STALE_TICK_PRICE);
    expect(sample.badge.trim()).toBe("行情不可用");
  }
}

test.describe("详情页行情不可用 + SSE tick 闪烁稳定性", () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await installControllableSse(page);
    await login(page);
    await installAccount(page);
    await installMarketMocks(page);
    await page.goto(`/market/${SYMBOL}`);

    // REST unavailable 已进入页面（note 只有真实快照才渲染），再观察稳定性。
    await expectStableUnavailable(page);
    // 账号 load 可能触发 watchSymbol 重建：留出稳定窗口，避免注入帧落在被重置的旧订阅上。
    await page.waitForTimeout(300);
  });

  test("REST 不可用后注入不带 quality 的 tick：价格保持 --、徽标不闪回", async ({ page }) => {
    const delivered = await emitTick(page, tickPayload());
    expect(delivered).toBeGreaterThanOrEqual(1);

    // tick 确实进入合并逻辑（而不是被旧订阅/账号上下文丢弃）。
    await expect
      .poll(async () => (await readDiag(page)).received, { timeout: 10_000 })
      .toBeGreaterThanOrEqual(1);
    await expect
      .poll(async () => (await readDiag(page)).applied, { timeout: 10_000 })
      .toBeGreaterThanOrEqual(1);

    await expectStableUnavailable(page);
  });

  test("tick 显式 quality=unavailable：仍不展示 tick 价格，也不闪回实时徽标", async ({ page }) => {
    const delivered = await emitTick(
      page,
      tickPayload({ quality: "unavailable", available: false, source: null }),
    );
    expect(delivered).toBeGreaterThanOrEqual(1);

    await expect
      .poll(async () => (await readDiag(page)).applied, { timeout: 10_000 })
      .toBeGreaterThanOrEqual(1);

    await expectStableUnavailable(page);
    // 显式 unavailable 的 tick 不应改变不可用原因文案。
    await expect(page.locator(".quote-header").getByTestId("quote-source-note")).toContainText(
      "CTP 无行情推送",
    );
  });
});
