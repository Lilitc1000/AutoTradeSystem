/** P2-01 API 封装：owner_id / aggregate 必须显式序列化，且与 account_id 互斥。 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { accountsApi } from "../src/api/accounts";
import { api } from "../src/api/client";
import { ordersApi } from "../src/api/orders";
import { protectiveOrdersApi } from "../src/api/protective_orders";
import { settlementsApi } from "../src/api/settlements";
import { tradesApi } from "../src/api/trades";

let calls: string[] = [];

function stub(): void {
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      calls.push(String(url));
      return new Response(
        JSON.stringify({
          accounts: [],
          positions: [],
          local_positions: [],
          broker_positions: [],
          orders: [],
          trades: [],
          protective_orders: [],
          settlements: [],
          source: "LOCAL",
          broker_available: false,
          broker_ok: false,
          broker_checked_at: null,
          account_id: null,
          aggregate: false,
        }),
        { status: 200 },
      );
    }),
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("交易数据列表 owner_id", () => {
  it("positions / account-summary / trades 按 owner 聚合并避免 account_id", async () => {
    stub();
    await api.positions(null, 2);
    await api.accountSummary(null, 2);
    await api.trades(null, 2);
    expect(calls).toEqual([
      "/api/trading/positions?owner_id=2",
      "/api/trading/account-summary?owner_id=2",
      "/api/trading/trades?owner_id=2",
    ]);
  });

  it("account_id 优先于 owner_id（互斥）", async () => {
    stub();
    await api.positions(11, 2);
    expect(calls[0]).toBe("/api/trading/positions?account_id=11");
  });

  it("orders list/open 支持 owner_id", async () => {
    stub();
    await ordersApi.list(null, 2);
    await ordersApi.open(null, 2);
    expect(calls).toEqual([
      "/api/trading/orders?owner_id=2",
      "/api/trading/orders?open=true&owner_id=2",
    ]);
  });

  it("settlements 默认带 limit，owner 视图传 owner_id", async () => {
    stub();
    await settlementsApi.list({ ownerId: 2 });
    expect(calls[0]).toBe("/api/trading/settlements?owner_id=2&limit=50");
  });

  it("保护单列表 owner 视图传 owner_id", async () => {
    stub();
    await protectiveOrdersApi.list({ owner_id: 2 });
    expect(calls[0]).toBe("/api/protective-orders?owner_id=2");
  });

  it("trades / orders / settlements / positions 支持显式 aggregate", async () => {
    stub();
    await tradesApi.list({ aggregate: true });
    await ordersApi.list(null, null, true);
    await api.positions(null, null, true);
    await settlementsApi.list({ aggregate: true });
    expect(calls).toEqual([
      "/api/trading/trades?aggregate=true",
      "/api/trading/orders?aggregate=true",
      "/api/trading/positions?aggregate=true",
      "/api/trading/settlements?aggregate=true&limit=50",
    ]);
  });

  it("账号列表仍然默认不带 owner_id", async () => {
    stub();
    await accountsApi.list();
    expect(calls[0]).toBe("/api/accounts");
  });
});
