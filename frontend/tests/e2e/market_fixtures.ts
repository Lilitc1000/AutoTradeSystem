/** 行情/账号 E2E 共享 fixture：静默 SSE、单激活账号与空交易快照、默认行情壳。
 *
 *  这些 mock 在多个行情来源 spec 中完全一致（账号/持仓/摘要/委托/成交 + 单品种
 *  quote/instruments/intervals）；本文件只收敛骨架，各 spec 的断言与特殊行情分支
 *  仍留在原文件。
 */

import type { Page } from "@playwright/test";
import { localIsoTs } from "./e2e_helpers";

/** 禁用 SSE：真实 md.tick 会覆盖 mock 快照/盘口，导致断言抖动。 */
export async function disableSse(page: Page): Promise<void> {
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

export interface SingleAccountOptions {
  id: number;
  name: string;
  userId: string;
  environment?: "LIVE" | "SIM";
  /** 工作台保护单 Tab 请求空保护单，隔离真实柜台。 */
  includeProtectiveOrders?: boolean;
}

/** 单一激活账号（owner=当前登录用户），并用空交易快照隔离真实柜台接口。 */
export async function installSingleAccount(
  page: Page,
  options: SingleAccountOptions,
): Promise<void> {
  const meResp = await page.request.get("/api/auth/me");
  const me = meResp.ok() ? ((await meResp.json()) as { id?: number | null }) : {};
  const environment = options.environment ?? "LIVE";
  const account = {
    id: options.id,
    owner_id: me.id ?? null,
    name: options.name,
    broker_id: "9999",
    environment,
    effective_environment: environment,
    environment_warning: null,
    user_id: options.userId,
    app_id: "simnow_client_test",
    md_front: "tcp://127.0.0.1:1",
    trade_front: "tcp://127.0.0.1:1",
    is_active: true,
    has_auth_code: true,
    last_test_ok: null,
    last_test_at: null,
    last_test_msg: null,
    created_at: localIsoTs(),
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
        account_id: options.id,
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
        account_id: options.id,
        aggregate: false,
        pnl_scope: "account",
        daily_pnl_available: true,
        pnl_instances: 0,
        pnl_account_id: options.id,
      },
    }),
  );
  await page.route("**/api/trading/orders**", (route) => route.fulfill({ json: { orders: [] } }));
  await page.route("**/api/trading/trades**", (route) => route.fulfill({ json: { trades: [] } }));
  if (options.includeProtectiveOrders) {
    await page.route("**/api/protective-orders**", (route) =>
      route.fulfill({ json: { protective_orders: [] } }),
    );
  }
}

/** 默认单品种 CTP 快照（source/quality/environment 与后端 to_payload 对齐）。 */
export function marketQuote(
  accountId: number,
  symbol: string,
  overrides: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    symbol,
    contract: `${symbol}2701`,
    environment: "LIVE",
    account_id: accountId,
    source: "ctp",
    quality: "executable",
    available: true,
    live: true,
    ts: localIsoTs(),
    last: "3032",
    pre_settlement: "3031",
    change_base_source: "ctp",
    bids: [["3031", "1"]],
    asks: [["3033", "1"]],
    depth_levels: 1,
    ...overrides,
  };
}

/** 行情详情页最小壳：单品种 quote + instruments + intervals。 */
export async function installMarketShell(
  page: Page,
  options: { accountId: number; symbol: string; quote?: Record<string, unknown> },
): Promise<void> {
  const { accountId, symbol } = options;
  await page.route("**/api/market/quote?symbol=*", (route) =>
    route.fulfill({ json: options.quote ?? marketQuote(accountId, symbol) }),
  );
  await page.route("**/api/market/instruments", (route) =>
    route.fulfill({
      json: {
        instruments: [
          {
            symbol,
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
}
