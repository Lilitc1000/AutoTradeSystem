/** Wave 3 E2E 公共工具：登录、账号切换、交易 API mock。
 *
 *  mock 只用于验证前端账号上下文/竞态/三态/来源；W3-06/07 使用
 *  scripts/seed/seed_e2e_trading_data.py 播种的真实测试账号数据。
 */
import { expect, test, type Page, type Route } from "@playwright/test";

export const USERNAME = process.env.E2E_USERNAME;
export const PASSWORD = process.env.E2E_PASSWORD;

export async function login(page: Page): Promise<void> {
  test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
  await page.goto("/login");
  await page.getByPlaceholder("用户名").fill(USERNAME!);
  await page.getByPlaceholder("密码").fill(PASSWORD!);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

export interface AccountRow {
  id: number;
  /** W12-A/S-11：交易上下文要求 owner_id === /me.id；mock 账号需注入。 */
  owner_id?: number | null;
  name: string;
  broker_id: string;
  user_id: string;
  md_front: string;
  trade_front: string;
  is_active: boolean;
}

/** 读取真实 /me.id（page.request 不经过 page.route），用于给 mock 账号补 owner_id。 */
async function fetchMyId(page: Page): Promise<number | null> {
  const resp = await page.request.get("/api/auth/me");
  if (!resp.ok()) return null;
  const body = (await resp.json()) as { id?: number | null };
  return typeof body.id === "number" ? body.id : null;
}

export async function listAccounts(page: Page): Promise<AccountRow[]> {
  const resp = await page.request.get("/api/accounts");
  expect(resp.ok()).toBeTruthy();
  return ((await resp.json()) as { accounts: AccountRow[] }).accounts;
}

export function seedAccounts(accounts: AccountRow[]): {
  a: AccountRow | undefined;
  b: AccountRow | undefined;
} {
  return {
    a: accounts.find((item) => item.name === "E2E-W3-A"),
    b: accounts.find((item) => item.name === "E2E-W3-B"),
  };
}

export async function switchViaTopBar(page: Page, name: string): Promise<void> {
  await page.getByTestId("account-switcher").click();
  // S-11：切换器只显示 name（不暴露资金账号）。
  const option = page
    .getByRole("option", { name })
    .or(page.locator(".n-base-select-option").filter({ hasText: name }));
  await option.first().click();
}

/** 只 mock 账号列表/激活（W3-06/07 用）：
 *  admin 可见多个 owner 的激活账号，会干扰“当前激活账号”断言；
 *  E2E 用 seed 的 A/B 作为唯一账号集，交易/结算接口仍走真实后端。
 */
export async function installAccountsMock(
  page: Page,
  accounts: AccountRow[],
): Promise<{ state: AccountRow[] }> {
  const myId = await fetchMyId(page);
  const state = accounts.map((item) => ({ ...item, owner_id: item.owner_id ?? myId }));
  await page.route("**/api/accounts", async (route) => {
    if (route.request().method() === "GET") {
      return route.fulfill({ json: { accounts: state } });
    }
    return route.continue();
  });
  await page.route(/\/api\/accounts\/\d+\/activate$/, async (route) => {
    const id = Number(new URL(route.request().url()).pathname.split("/")[3]);
    for (const item of state) item.is_active = item.id === id;
    const account = state.find((item) => item.id === id);
    return route.fulfill({ json: account ?? { detail: "账号不存在" }, status: account ? 200 : 404 });
  });
  return { state };
}

export interface MockAccount {
  id: number;
  /** W12-A/S-11：交易上下文要求 owner_id === /me.id；installMock 会补齐。 */
  owner_id?: number | null;
  name: string;
  broker_id: string;
  user_id: string;
  app_id: string;
  md_front: string;
  trade_front: string;
  is_active: boolean;
  has_auth_code: boolean;
  last_test_ok: boolean | null;
  last_test_at: string | null;
  last_test_msg: string | null;
  created_at: string;
}

export function mockAccount(id: number, name: string, active: boolean): MockAccount {
  return {
    id,
    name,
    broker_id: "9999",
    user_id: `e2e-mock-${id}`,
    app_id: "simnow_client_test",
    md_front: "tcp://127.0.0.1:1",
    trade_front: "tcp://127.0.0.1:1",
    is_active: active,
    has_auth_code: true,
    last_test_ok: null,
    last_test_at: null,
    last_test_msg: null,
    created_at: "2026-01-01T00:00:00",
  };
}

interface MockPositionRow {
  contract: string;
  direction: "LONG" | "SHORT";
  quantity: string;
  /** F-10：后端权威浮盈浮亏；缺省 null（前端显示 --，不得本地推算）。 */
  float_pnl?: string | null;
}

export interface MockState {
  accounts: MockAccount[];
  source: "LOCAL" | "BROKER";
  checkedAt: string | null;
  positionsByAccount: Record<number, MockPositionRow[]>;
  summaryEquityByAccount: Record<number, string>;
  summaryStatus: number | null;
  positionsStatus: number | null;
  delayPositionsFor: number | null;
  delayMs: number;
  orderPostStatus: number | null;
  orderPostDetail: string;
  lastOrderBody: Record<string, unknown> | null;
  /** F-10：平仓任务创建/终态 mock（不渲染任务信息，只验证 toast/刷新）。 */
  closeTaskPostStatus: number | null;
  closeTaskPostDetail: unknown;
  lastCloseTaskBody: Record<string, unknown> | null;
  closeTaskDetailStatus: string;
  closeTaskResultRemaining: string | null;
  closeTaskGets: string[];
  closeTaskSeq: number;
  /** W12-B S-05/S-06：保护单 mock（默认空）。 */
  protectiveOrders: MockProtectiveRow[];
  protectivePostStatus: number | null;
  protectivePostDetail: unknown;
  protectivePatchStatus: number | null;
  protectivePatchDetail: unknown;
  lastProtectiveCreate: Record<string, unknown> | null;
  lastProtectivePatch: Record<string, unknown> | null;
  lastProtectiveOcoPatch: Record<string, unknown> | null;
  /** R-12/B4-B：单腿 PATCH 的网络事实（按到达顺序，含失败请求），用于断言
   *  「只打一次 / 只打目标腿」；旧 lastProtectivePatch 保留兼容。 */
  protectivePatchCalls: { id: number; body: Record<string, unknown> }[];
  /** R-12/B4-B：OCO 组 PATCH 的网络事实（按到达顺序，含失败请求），用于断言
   *  「成组只走一次 /oco/{group}」；旧 lastProtectiveOcoPatch 保留兼容。 */
  ocoPatchCalls: { group: string; body: Record<string, unknown> }[];
  protectiveSeq: number;
}

export function defaultMockState(accounts: MockAccount[]): MockState {
  return {
    accounts,
    source: "BROKER",
    checkedAt: new Date().toISOString(),
    positionsByAccount: {
      101: [{ contract: "A2701", direction: "LONG", quantity: "1" }],
      102: [{ contract: "B2701", direction: "SHORT", quantity: "2" }],
    },
    summaryEquityByAccount: { 101: "111111.00", 102: "222222.00" },
    summaryStatus: null,
    positionsStatus: null,
    delayPositionsFor: null,
    delayMs: 0,
    orderPostStatus: null,
    orderPostDetail: "柜台同步中/快照不可用（snapshot_stale），已拒绝平仓",
    lastOrderBody: null,
    closeTaskPostStatus: null,
    closeTaskPostDetail: null,
    lastCloseTaskBody: null,
    closeTaskDetailStatus: "RUNNING",
    closeTaskResultRemaining: null,
    closeTaskGets: [],
    closeTaskSeq: 0,
    protectiveOrders: [],
    protectivePostStatus: null,
    protectivePostDetail: null,
    protectivePatchStatus: null,
    protectivePatchDetail: null,
    lastProtectiveCreate: null,
    lastProtectivePatch: null,
    lastProtectiveOcoPatch: null,
    protectivePatchCalls: [],
    ocoPatchCalls: [],
    protectiveSeq: 0,
  };
}

export interface MockHandle {
  state: MockState;
  tradeRequests: string[];
  positionsCallsFor: (accountId: number) => string[];
}

export interface MockProtectiveRow {
  id: number;
  protective_id: string;
  owner_id: number;
  account_id: number;
  instance_id: string | null;
  parent_order_id: string | null;
  contract: string;
  symbol: string;
  position_direction: "LONG" | "SHORT";
  kind: "STOP_LOSS" | "TAKE_PROFIT";
  trigger_price: string;
  trigger_when: "LTE" | "GTE";
  quantity: string;
  trailing_mode: "NONE" | "TICKS" | "PERCENT" | "ATR";
  trail_distance: string | null;
  trail_reference: string | null;
  oco_group: string | null;
  status: "ARMED" | "TRIGGERED" | "EXECUTING" | "FILLED" | "CANCELLED" | "REJECTED";
  created_by: string;
  triggered_at: string | null;
  /** CTP-D：触发来源（CTP-D 后端返回；未触发为 null/缺失）。 */
  trigger_quote_source?: "ctp" | "tq_fallback" | null;
  trigger_quote_ts?: string | null;
  /** CTP-E：最近一次风控判定（后端并行补齐；可选）。 */
  last_risk_rule?: string | null;
  last_risk_severity?: string | null;
  last_risk_detail?: string | null;
  severity?: string | null;
  detail?: string | null;
  executed_order_id: string | null;
  error: string | null;
  created_at: string;
  updated_at: string;
}

/** 保护单 fixture（S-05/S-06 E2E）：默认 rb2701 多头止损 ARMED。 */
export function mockProtectiveRow(overrides: Partial<MockProtectiveRow> = {}): MockProtectiveRow {
  const kind = overrides.kind ?? "STOP_LOSS";
  const direction = overrides.position_direction ?? "LONG";
  const triggerWhen =
    direction === "LONG" ? (kind === "STOP_LOSS" ? "LTE" : "GTE") : kind === "STOP_LOSS" ? "GTE" : "LTE";
  return {
    id: 1,
    protective_id: "po-e2e-1",
    owner_id: 1,
    account_id: 101,
    instance_id: null,
    parent_order_id: null,
    contract: "rb2701",
    symbol: "rb",
    position_direction: direction,
    kind,
    trigger_price: "2900",
    trigger_when: triggerWhen,
    quantity: "1",
    trailing_mode: "NONE",
    trail_distance: null,
    trail_reference: null,
    oco_group: null,
    status: "ARMED",
    created_by: "e2e",
    triggered_at: null,
    trigger_quote_source: null,
    trigger_quote_ts: null,
    executed_order_id: null,
    error: null,
    created_at: "2026-01-01T09:00:00",
    updated_at: "2026-01-01T09:00:00",
    ...overrides,
  };
}

const QUOTE = {
  symbol: "rb",
  contract: "rb2701",
  ts: new Date().toISOString(),
  last: "3000",
  prev_close: "2990",
  change: 10,
  change_pct: 0.33,
  open: "2995",
  high: "3005",
  low: "2988",
  volume: "10000",
  open_interest: "20000",
  bid1: "2999",
  ask1: "3000",
  bids: [["2999", "10"]],
  asks: [["3000", "10"]],
  live: true,
};

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function json(route: Route, body: unknown, status = 200): Promise<void> {
  return route.fulfill({ status, json: body });
}

/** 安装交易/行情 mock；未处理的 /api 请求继续走真实后端（登录等）。 */
export async function installMock(page: Page, state: MockState): Promise<MockHandle> {
  const tradeRequests: string[] = [];
  // mock 账号是手写 fixture，没有 owner_id；用真实 /me.id 补齐，否则前端按
  // W12-A/S-11 视为“他人账号”，交易上下文为空（E2E 会全挂）。
  const myId = await fetchMyId(page);

  const buildPositions = (accountId: number) => {
    const rows = state.positionsByAccount[accountId] ?? [];
    const positions = rows.map((row) => ({
      id: 0,
      instance_id: "broker",
      contract: row.contract,
      symbol: row.contract.replace(/[0-9]/g, ""),
      direction: row.direction,
      quantity: row.quantity,
      today_quantity: row.quantity,
      yesterday_quantity: "0",
      avg_price: "3000",
      updated_at: state.checkedAt,
      account_id: accountId,
      source: state.source,
      // F-10：后端权威浮盈；mock 未提供时为 null（前端必须显示 --）。
      float_pnl: row.float_pnl ?? null,
      float_pnl_source: row.float_pnl ? "BROKER" : null,
    }));
    return {
      positions,
      local_positions: state.source === "BROKER" ? [] : positions,
      broker_positions: state.source === "BROKER" ? positions : [],
      source: state.source,
      broker_available: state.source === "BROKER",
      broker_ok: true,
      broker_checked_at: state.checkedAt,
      account_id: accountId,
      aggregate: false,
    };
  };

  const buildSummary = (accountId: number) => {
    const rows = state.positionsByAccount[accountId] ?? [];
    const equity = state.summaryEquityByAccount[accountId] ?? "111111.00";
    return {
      equity,
      realized: "0",
      unrealized: "0",
      margin_used: "0",
      available: equity,
      risk_ratio: "0",
      position_count: rows.length,
      initial_capital: "1000000",
      pnl_date: null,
      estimated: false,
      source: state.source,
      broker_checked_at: state.checkedAt,
      account_id: accountId,
      aggregate: false,
      pnl_scope: "account",
      daily_pnl_available: true,
      pnl_instances: 1,
      pnl_account_id: accountId,
    };
  };

  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;

    if (/^\/api\/(trading|protective-orders)/.test(path)) {
      tradeRequests.push(url.toString());
    }

    if (path === "/api/accounts" && req.method() === "GET") {
      const accounts = state.accounts.map((item) => ({
        ...item,
        owner_id: item.owner_id ?? myId,
      }));
      return json(route, { accounts });
    }
    const activate = /^\/api\/accounts\/(\d+)\/activate$/.exec(path);
    if (activate && req.method() === "POST") {
      const id = Number(activate[1]);
      state.accounts = state.accounts.map((item) => ({ ...item, is_active: item.id === id }));
      const account = state.accounts.find((item) => item.id === id);
      return json(route, account ?? { detail: "账号不存在" }, account ? 200 : 404);
    }

    if (path === "/api/stream") {
      return route.fulfill({
        status: 200,
        headers: { "content-type": "text/event-stream" },
        body: "",
      });
    }

    if (path === "/api/trading/positions") {
      if (state.positionsStatus !== null) {
        return json(route, { detail: `mock positions ${state.positionsStatus}` }, state.positionsStatus);
      }
      const accountId = Number(url.searchParams.get("account_id"));
      if (state.delayPositionsFor === accountId && state.delayMs > 0) {
        await sleep(state.delayMs);
      }
      const payload = buildPositions(accountId);
      // R-26：工作台按 page/limit 请求；mock 同样切片并返回 total。
      const page = Math.max(1, Number(url.searchParams.get("page") ?? "1") || 1);
      const limit = Number(url.searchParams.get("limit") ?? "0") || 0;
      const all = payload.positions;
      const positions = limit > 0 ? all.slice((page - 1) * limit, page * limit) : all;
      return json(route, { ...payload, positions, total: all.length, page, limit: limit || all.length });
    }

    if (path === "/api/trading/account-summary") {
      if (state.summaryStatus !== null) {
        return json(route, { detail: `mock summary ${state.summaryStatus}` }, state.summaryStatus);
      }
      return json(route, buildSummary(Number(url.searchParams.get("account_id"))));
    }

    if (path === "/api/trading/orders") {
      if (req.method() === "POST") {
        state.lastOrderBody = (req.postDataJSON() as Record<string, unknown>) ?? null;
        if (state.orderPostStatus !== null) {
          return json(route, { detail: state.orderPostDetail }, state.orderPostStatus);
        }
        return json(route, { plans: [] });
      }
      return json(route, { orders: [], total: 0, page: 1, limit: 20 });
    }

    // F-10：平仓任务（202 受理 + 终态查询）；UI 不渲染任何任务字段。
    if (path === "/api/trading/close-tasks" && req.method() === "POST") {
      state.lastCloseTaskBody = (req.postDataJSON() as Record<string, unknown>) ?? null;
      if (state.closeTaskPostStatus !== null) {
        return json(route, state.closeTaskPostDetail, state.closeTaskPostStatus);
      }
      state.closeTaskSeq += 1;
      return json(
        route,
        {
          accepted: true,
          task_id: `e2e-close-${state.closeTaskSeq}`,
          status: "PENDING",
          plan_state: "PLANNED",
          contract: String(state.lastCloseTaskBody?.contract ?? "rb2701"),
          legs: [],
          note: "已受理，后台自动处理",
        },
        202,
      );
    }
    const closeTaskDetail = /^\/api\/trading\/close-tasks\/([^/]+)$/.exec(path);
    if (closeTaskDetail && req.method() === "GET") {
      state.closeTaskGets.push(closeTaskDetail[1]);
      const terminal = ["MANUAL_REQUIRED", "COMPLETED", "CANCELLED"].includes(
        state.closeTaskDetailStatus,
      );
      return json(route, {
        status: state.closeTaskDetailStatus,
        result: terminal
          ? {
              contract: String(state.lastCloseTaskBody?.contract ?? "rb2701"),
              remaining: state.closeTaskResultRemaining,
              terminal_status: state.closeTaskDetailStatus,
            }
          : null,
      });
    }

    if (path === "/api/trading/trades") {
      return json(route, { trades: [], total: 0, page: 1, limit: 20 });
    }
    if (path === "/api/trading/heartbeat") return json(route, { heartbeats: {} });
    if (path === "/api/protective-orders") {
      if (req.method() === "GET") {
        const accountId = Number(url.searchParams.get("account_id"));
        let rows = Number.isFinite(accountId)
          ? state.protectiveOrders.filter((row) => row.account_id === accountId)
          : state.protectiveOrders;
        // R-26：status/kind/oco_group 服务端筛选 + page/limit/total（统计请求 limit=500 无 status）。
        const status = url.searchParams.get("status");
        if (status) rows = rows.filter((row) => row.status === status);
        const kind = url.searchParams.get("kind");
        if (kind) rows = rows.filter((row) => row.kind === kind);
        const ocoGroup = url.searchParams.get("oco_group");
        if (ocoGroup) rows = rows.filter((row) => row.oco_group === ocoGroup);
        const total = rows.length;
        const page = Math.max(1, Number(url.searchParams.get("page") ?? "1") || 1);
        const limit = Number(url.searchParams.get("limit") ?? "0") || 0;
        const paged = limit > 0 ? rows.slice((page - 1) * limit, page * limit) : rows;
        return json(route, { protective_orders: paged, total, page, limit: limit || total });
      }
      if (req.method() === "POST") {
        const body = (req.postDataJSON() as Record<string, unknown>) ?? {};
        state.lastProtectiveCreate = body;
        if (state.protectivePostStatus !== null) {
          return json(route, state.protectivePostDetail, state.protectivePostStatus);
        }
        state.protectiveSeq += 1;
        const row = mockProtectiveRow({
          id: state.protectiveSeq,
          protective_id: `po-e2e-${state.protectiveSeq}`,
          account_id: Number(body.account_id ?? 101),
          contract: String(body.contract ?? ""),
          symbol: String(body.symbol ?? ""),
          position_direction: (body.position_direction as "LONG" | "SHORT") ?? "LONG",
          kind: (body.kind as "STOP_LOSS" | "TAKE_PROFIT") ?? "STOP_LOSS",
          trigger_price: String(body.trigger_price ?? "0"),
          quantity: String(body.quantity ?? "1"),
          oco_group: typeof body.oco_group === "string" ? body.oco_group : null,
        });
        state.protectiveOrders.push(row);
        return json(route, row);
      }
    }

    const ocoPatch = /^\/api\/protective-orders\/oco\/(.+)$/.exec(path);
    if (ocoPatch && req.method() === "PATCH") {
      const body = (req.postDataJSON() as Record<string, unknown>) ?? {};
      const group = decodeURIComponent(ocoPatch[1]);
      state.lastProtectiveOcoPatch = body;
      // 失败请求也记录：网络事实用于断言「只发一次」，不因 4xx 而丢失计数。
      state.ocoPatchCalls.push({ group, body });
      if (state.protectivePatchStatus !== null) {
        return json(route, state.protectivePatchDetail, state.protectivePatchStatus);
      }
      const legs = state.protectiveOrders.filter((item) => item.oco_group === group);
      if (legs.length === 0) {
        return json(
          route,
          { detail: { code: "OCO_NOT_FOUND", message: "OCO 组不存在", context: {} } },
          404,
        );
      }
      const updated: MockProtectiveRow[] = [];
      for (const leg of legs) {
        if (leg.kind === "STOP_LOSS" && typeof body.stop_loss_price === "string") {
          leg.trigger_price = body.stop_loss_price;
          updated.push(leg);
        }
        if (leg.kind === "TAKE_PROFIT" && typeof body.take_profit_price === "string") {
          leg.trigger_price = body.take_profit_price;
          updated.push(leg);
        }
      }
      return json(route, { oco_group: group, updated, legs });
    }

    const poPatch = /^\/api\/protective-orders\/(\d+)$/.exec(path);
    if (poPatch && req.method() === "PATCH") {
      const body = (req.postDataJSON() as Record<string, unknown>) ?? {};
      const id = Number(poPatch[1]);
      state.lastProtectivePatch = body;
      // 失败请求也记录：用于断言「拖线只 PATCH 目标腿」且次数恰好一次。
      state.protectivePatchCalls.push({ id, body });
      if (state.protectivePatchStatus !== null) {
        return json(route, state.protectivePatchDetail, state.protectivePatchStatus);
      }
      const row = state.protectiveOrders.find((item) => item.id === id);
      if (!row) return json(route, { detail: "保护单不存在" }, 404);
      if (typeof body.trigger_price === "string") row.trigger_price = body.trigger_price;
      if (typeof body.quantity === "string") row.quantity = body.quantity;
      row.updated_at = new Date().toISOString();
      return json(route, row);
    }

    const poCancel = /^\/api\/protective-orders\/(\d+)\/cancel$/.exec(path);
    if (poCancel && req.method() === "POST") {
      const row = state.protectiveOrders.find((item) => item.id === Number(poCancel[1]));
      if (!row) return json(route, { detail: "保护单不存在" }, 404);
      row.status = "CANCELLED";
      return json(route, row);
    }
    if (path === "/api/trading/settlements") {
      return json(route, {
        settlements: [],
        account_id: Number(url.searchParams.get("account_id")),
        aggregate: false,
      });
    }

    if (path === "/api/market/instruments") {
      return json(route, {
        instruments: [
          {
            symbol: "rb",
            name: "螺纹钢",
            exchange: "SHFE",
            multiplier: "10",
            tick_size: "1",
            margin_rate: "0.1",
            last_close: 3000,
            prev_close: 2990,
            change_pct: 0.33,
            has_minute: true,
          },
        ],
      });
    }
    if (path === "/api/market/quote") return json(route, QUOTE);
    if (path === "/api/market/quotes") return json(route, { quotes: { rb: QUOTE } });
    if (path === "/api/market/bars") {
      return json(route, {
        symbol: url.searchParams.get("symbol") ?? "rb",
        interval: url.searchParams.get("interval") ?? "day",
        bars: [],
        source: "e2e",
        hint: "E2E mock：无行情数据",
      });
    }

    return route.continue();
  });

  return {
    state,
    tradeRequests,
    positionsCallsFor: (accountId: number) =>
      tradeRequests.filter(
        (item) =>
          new URL(item).pathname === "/api/trading/positions" &&
          new URL(item).searchParams.get("account_id") === String(accountId),
      ),
  };
}

export function tradeRequestPaths(handle: MockHandle): string[] {
  return handle.tradeRequests.filter((item) => {
    const path = new URL(item).pathname;
    return path !== "/api/trading/heartbeat";
  });
}

/** R-26 工作台 Tab 切换（登录后已在 /dashboard）。 */
export type TradingDeskTab = "positions" | "open-orders" | "all-orders" | "trades" | "protective";

export async function openTradingDeskTab(page: Page, tab: TradingDeskTab): Promise<void> {
  if (!/\/dashboard/.test(page.url())) await page.goto("/dashboard");
  await page.getByTestId(`desk-tab-${tab}`).click();
  await expect(page.getByTestId(`desk-tab-${tab}`)).toHaveAttribute("aria-selected", "true");
}

/** 本地时间 ISO 字符串（无时区），`offsetMs` 为向前回溯毫秒数。
 *  仅 E2E 用；与单测 `tests/helpers/time.ts` 的数值时间戳语义不同，故命名区分。 */
export function localIsoTs(offsetMs = 0): string {
  const d = new Date(Date.now() - offsetMs);
  const pad = (n: number): string => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
