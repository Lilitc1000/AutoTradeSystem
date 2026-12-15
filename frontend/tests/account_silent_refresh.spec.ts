/** U-01 总览例行轮询静默：15s 兜底刷新不置 loading（不闪 spinner/不遮挡表格），
 *  新鲜度只通过 account.lastUpdatedAt 表达；失败时保留上次成功时间。
 *
 *  只覆盖 store 行为（页面渲染见 home_view.spec.ts）。
 */

import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { useAccountStore } from "../src/stores/account";
import { useAuthStore } from "../src/stores/auth";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import type { TradeAccountView } from "../src/api/accounts";

const FIXTURES: Record<string, unknown> = {
  "/api/trading/positions": {
    positions: [],
    local_positions: [],
    broker_positions: [],
    source: "BROKER",
  },
  "/api/trading/orders": { orders: [] },
  "/api/trading/trades": { trades: [] },
  "/api/trading/account-summary": { equity: "100000", realized: "0", unrealized: "0" },
};

const ACTIVE_ACCOUNT = {
  id: 1,
  owner_id: 1,
  name: "E2E",
  broker_id: "9999",
  user_id: "e2e",
  app_id: "simnow_client_test",
  md_front: "tcp://127.0.0.1:1",
  trade_front: "tcp://127.0.0.1:1",
  is_active: true,
  has_auth_code: true,
  last_test_ok: null,
  last_test_at: null,
  last_test_msg: null,
  created_at: "2026-01-01T00:00:00",
} as TradeAccountView;

class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  readyState = FakeEventSource.CONNECTING;
  constructor(public url = "") {}
  close(): void {
    this.readyState = FakeEventSource.CLOSED;
  }
}

function ok(body: unknown): Response {
  return { ok: true, json: async () => body } as Response;
}

beforeEach(() => {
  setActivePinia(createPinia());
  const auth = useAuthStore();
  auth.user = { id: 1, username: "e2e", role: "user" };
  const tradeAccounts = useTradeAccountsStore();
  tradeAccounts.accounts = [ACTIVE_ACCOUNT];
  tradeAccounts.loaded = true;
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input).split("?")[0];
      return ok(FIXTURES[path] ?? {});
    }),
  );
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("account store 例行轮询静默（U-01/V14）", () => {
  it("15s 轮询刷新期间 loading 始终为 false，只推进最后更新时间", async () => {
    const store = useAccountStore();
    await store.refresh();
    expect(store.status).toBe("ready");
    expect(store.lastUpdatedAt).not.toBeNull();
    const firstUpdatedAt = store.lastUpdatedAt;

    // fetch 被调用时读取 loading：若轮询把它置 true，页面就会闪 spinner/刷新图标。
    const loadingDuringPoll: boolean[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        loadingDuringPoll.push(store.loading);
        const path = String(input).split("?")[0];
        return ok(FIXTURES[path] ?? {});
      }),
    );

    vi.useFakeTimers();
    store.startStream();
    await vi.advanceTimersByTimeAsync(15_000);
    store.stopStream();

    expect(loadingDuringPoll.length).toBeGreaterThan(0);
    expect(loadingDuringPoll.every((loading) => loading === false)).toBe(true);
    expect(store.loading).toBe(false);
    expect(store.status).toBe("ready");
    expect(store.lastUpdatedAt).not.toBe(firstUpdatedAt);
  });

  it("静默刷新失败保留上次成功时间，不清空已展示数据", async () => {
    const store = useAccountStore();
    await store.refresh();
    const lastSuccess = store.lastUpdatedAt;
    expect(lastSuccess).not.toBeNull();

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({ ok: false, status: 502, text: async () => "boom" }) as Response),
    );
    await store.refresh({ silent: true });

    expect(store.status).toBe("error");
    expect(store.error).toContain("502");
    // 数据仍是上次成功快照；更新时间不能被失败请求覆盖。
    expect(store.lastUpdatedAt).toBe(lastSuccess);
  });

  it("切换账号/清空上下文时丢弃旧的最后更新时间", async () => {
    const store = useAccountStore();
    await store.refresh();
    expect(store.lastUpdatedAt).not.toBeNull();

    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [];
    await store.refresh();

    expect(store.status).toBe("empty");
    expect(store.lastUpdatedAt).toBeNull();
  });
});
