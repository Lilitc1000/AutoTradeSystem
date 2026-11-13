/** P2-01 统一 owner scope：
 *  - admin 默认本人（ownerId=null），显式筛选他人后 viewingOther/readOnly；
 *  - 普通用户不能进入他人作用域；
 *  - account store 在他人作用域按 owner_id 聚合请求，不切换 active、不把 account_id
 *    混进请求；只读页面据此禁用写操作。
 */

import { createPinia, setActivePinia } from "pinia";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { TradeAccountView } from "../src/api/accounts";
import { useAccountStore } from "../src/stores/account";
import { useAuthStore } from "../src/stores/auth";
import { useOwnerScopeStore } from "../src/stores/ownerScope";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function account(overrides: Partial<TradeAccountView>): TradeAccountView {
  return {
    id: 1,
    owner_id: 1,
    name: "账号",
    broker_id: "9999",
    user_id: "u1",
    app_id: "app",
    md_front: "tcp://md",
    trade_front: "tcp://trade",
    is_active: false,
    has_auth_code: true,
    last_test_ok: null,
    last_test_at: null,
    last_test_msg: null,
    created_at: "2026-11-14T00:00:00",
    ...overrides,
  };
}

let requests: string[] = [];

beforeEach(() => {
  setActivePinia(createPinia());
  requests = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = String(url);
      requests.push(path);
      if (path === "/api/users") {
        return jsonResponse({
          users: [
            { id: 1, username: "admin", role: "admin", status: "active" },
            { id: 2, username: "alice", role: "user", status: "active" },
          ],
        });
      }
      if (path === "/api/accounts?owner_id=2") {
        return jsonResponse({
          accounts: [
            account({ id: 11, owner_id: 2, name: "alice 账号", is_active: true }),
            account({ id: 12, owner_id: 2, name: "alice 备用" }),
          ],
          owner_id: 2,
          owner_name: "alice",
          scope: "owner",
        });
      }
      if (path.includes("/trading/positions")) {
        return jsonResponse({
          positions: [],
          local_positions: [],
          broker_positions: [],
          source: "LOCAL",
          broker_available: false,
          broker_ok: false,
          broker_checked_at: null,
          account_id: null,
        });
      }
      if (path.includes("/trading/account-summary")) {
        return jsonResponse({ equity: "0", available: "0", account_id: null });
      }
      if (path.includes("/trading/orders")) return jsonResponse({ orders: [] });
      if (path.includes("/trading/trades")) return jsonResponse({ trades: [] });
      return jsonResponse({});
    }),
  );
});

describe("ownerScope store", () => {
  it("admin 默认本人；显式筛选后进入只读他人作用域", async () => {
    useAuthStore().user = { id: 1, username: "admin", role: "admin" };
    const scope = useOwnerScopeStore();
    await scope.loadUsers();

    expect(scope.ownerId).toBeNull();
    expect(scope.viewingOther).toBe(false);

    await scope.select(2);
    expect(scope.ownerId).toBe(2);
    expect(scope.ownerName).toBe("alice");
    expect(scope.viewingOther).toBe(true);
    expect(scope.readOnly).toBe(true);
    expect(scope.ownerAccounts.map((row) => row.id)).toEqual([11, 12]);
    expect(scope.scopedAccountId).toBe(11);

    await scope.select(1);
    expect(scope.ownerId).toBeNull();
    expect(scope.viewingOther).toBe(false);
  });

  it("普通用户即使调用 select 也固定在本人范围", async () => {
    useAuthStore().user = { id: 2, username: "alice", role: "user" };
    const scope = useOwnerScopeStore();
    await scope.select(1);
    expect(scope.ownerId).toBeNull();
    expect(scope.viewingOther).toBe(false);
    expect(requests.some((url) => url.includes("owner_id"))).toBe(false);
  });
});

describe("account store 在他人 owner 作用域", () => {
  it("按 owner_id 聚合请求，不携带 account_id，也不改当前 active", async () => {
    useAuthStore().user = { id: 1, username: "admin", role: "admin" };
    const scope = useOwnerScopeStore();
    await scope.loadUsers();
    await scope.select(2);

    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [account({ id: 1, owner_id: 1, is_active: true })];
    tradeAccounts.loaded = true;

    const accountStore = useAccountStore();
    await accountStore.refresh();

    expect(accountStore.accountId).toBeNull();
    expect(accountStore.viewOwnerId).toBe(2);
    expect(accountStore.status).toBe("ready");
    const tradingCalls = requests.filter((url) => url.startsWith("/api/trading/"));
    expect(tradingCalls.length).toBeGreaterThan(0);
    expect(tradingCalls.every((url) => url.includes("owner_id=2"))).toBe(true);
    expect(tradingCalls.some((url) => url.includes("account_id="))).toBe(false);
    // active 账号保持本人（不因查看他人而切换）。
    expect(tradeAccounts.activeId).toBe(1);
  });
});
