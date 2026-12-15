/** Store 单测：REST 刷新 + SSE 消息分发（mock fetch / EventSource）。 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import { setActivePinia, createPinia } from "pinia";
import { useAccountStore } from "../src/stores/account";
import { useAuthStore } from "../src/stores/auth";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import { useTradingStore } from "../src/stores/trading";
import type { TradeAccountView } from "../src/api/accounts";

const FIXTURES: Record<string, unknown> = {
  "/api/trading/positions": {
    positions: [
      {
        id: 1,
        instance_id: "i1",
        contract: "rb2701",
        direction: "LONG",
        quantity: "3",
        avg_price: "3050",
        updated_at: "2026-10-20T02:00:00Z",
      },
    ],
  },
  "/api/trading/orders": { orders: [] },
  "/api/trading/trades": { trades: [] },
  "/api/trading/account-summary": {
    equity: "101900",
    realized: "1200",
    unrealized: "-300",
    position_count: 1,
    pnl_date: "2026-10-20",
  },
  "/api/trading/heartbeat": {
    heartbeats: { md_gateway: { ts: 1 }, strategy_core: null, trade_gateway: { ts: 2 } },
  },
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

function seedActiveAccount(): void {
  const tradeAccounts = useTradeAccountsStore();
  tradeAccounts.accounts = [ACTIVE_ACCOUNT];
  tradeAccounts.loaded = true;
  tradeAccounts.error = null;
}

function seedAuthUser(id = 1, role = "admin"): void {
  const auth = useAuthStore();
  auth.user = { id, username: "e2e", role };
}

class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  static last: FakeEventSource | null = null;
  static instances: FakeEventSource[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  readyState = FakeEventSource.CONNECTING;
  closed = false;
  url: string;
  constructor(url: string) {
    this.url = url;
    FakeEventSource.last = this;
    FakeEventSource.instances.push(this);
  }
  close() {
    this.closed = true;
    this.readyState = FakeEventSource.CLOSED;
  }
}

beforeEach(() => {
  setActivePinia(createPinia());
  FakeEventSource.last = null;
  FakeEventSource.instances = [];
  seedActiveAccount();
  seedAuthUser();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = url.split("?")[0];
      return {
        ok: true,
        json: async () => FIXTURES[path] ?? {},
      };
    }),
  );
  vi.stubGlobal("EventSource", FakeEventSource);
});

describe("trading store", () => {
  it("refresh 拉齐 REST 快照", async () => {
    const store = useTradingStore();
    await store.refresh();
    expect(store.positions).toHaveLength(1);
    expect(store.positions[0].contract).toBe("rb2701");
    expect(store.summary?.equity).toBe("101900");
    expect(Object.keys(store.heartbeats)).toEqual(["md_gateway", "strategy_core", "trade_gateway"]);
  });

  it("静默刷新不置 loading（SSE/轮询兜底不闪 spinner）", async () => {
    const store = useAccountStore();
    await store.refresh();
    expect(store.loading).toBe(false);

    const releases: Array<() => void> = [];
    vi.mocked(fetch).mockImplementation((input: RequestInfo | URL) => {
      const path = String(input).split("?")[0];
      return new Promise<Response>((resolve) => {
        releases.push(() => resolve({ ok: true, json: async () => FIXTURES[path] ?? {} } as Response));
      });
    });
    const pending = store.refresh({ silent: true });
    // 请求未返回时也不得进入 loading/spinner 态
    expect(store.loading).toBe(false);
    expect(store.status).toBe("ready");
    expect(releases).toHaveLength(5); // positions/summary/orders/trades/openOrders
    for (const release of releases) release();
    await pending;
    expect(store.loading).toBe(false);
  });

  it("当前挂单只走 orders?open=true，切换账号清空并按新账号重拉（S-01）", async () => {
    const store = useAccountStore();
    const openUrls: string[] = [];
    const openOrder = {
      id: 1,
      order_id: "ORD-1",
      instance_id: "manual",
      signal_id: null,
      contract: "rb2701",
      symbol: "rb",
      direction: "LONG",
      offset: "OPEN",
      quantity: "2",
      price_type: "LIMIT",
      limit_price: "3000",
      status: "SUBMITTED",
      filled_quantity: "0",
      avg_fill_price: null,
      reject_reason: null,
      created_at: "2026-01-01T00:00:00",
      updated_at: "2026-01-01T00:00:00",
    };
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      const path = url.split("?")[0];
      if (path === "/api/trading/orders" && url.includes("open=true")) {
        openUrls.push(url);
        return { ok: true, json: async () => ({ orders: [openOrder] }) } as Response;
      }
      return { ok: true, json: async () => FIXTURES[path] ?? {} } as Response;
    });

    await store.refresh();
    expect(openUrls).toHaveLength(1);
    expect(openUrls[0]).toContain("account_id=1");
    expect(store.openOrders.map((o) => o.order_id)).toEqual(["ORD-1"]);

    // 切换账号：先清空旧挂单，再用新 account_id 请求（禁止沿用旧上下文）
    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [{ ...ACTIVE_ACCOUNT, id: 2 }];
    await store.refresh();
    expect(openUrls).toHaveLength(2);
    expect(openUrls[1]).toContain("account_id=2");
    expect(store.openOrders.map((o) => o.order_id)).toEqual(["ORD-1"]);

    // 无激活账号：清空挂单且不再发请求
    tradeAccounts.accounts = [];
    await store.refresh();
    expect(store.openOrders).toEqual([]);
    expect(store.openOrdersError).toBeNull();
  });

  it("挂单请求失败只记 openOrdersError，不拖垮资金/持仓（S-01）", async () => {
    const store = useAccountStore();
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      const path = url.split("?")[0];
      if (path === "/api/trading/orders" && url.includes("open=true")) {
        return { ok: false, status: 500, text: async () => "open orders boom" } as Response;
      }
      return { ok: true, json: async () => FIXTURES[path] ?? {} } as Response;
    });

    await store.refresh();
    expect(store.status).toBe("ready");
    expect(store.positions).toHaveLength(1);
    expect(store.summary?.equity).toBe("101900");
    expect(store.openOrders).toEqual([]);
    expect(store.openOrdersError).toContain("500");
  });

  it("startStream 只订阅 me.id 的 owner 作用域信号频道", () => {
    const store = useTradingStore();
    store.startStream();
    expect(FakeEventSource.last).not.toBeNull();
    // F-11：全局 signal.outcome / trade.fill 已被后端拒绝，必须带作用域
    expect(FakeEventSource.last?.url).toContain("signal.outcome.owner.1");
    expect(FakeEventSource.last?.url).not.toContain("trade.fill");

    const source = FakeEventSource.last;
    source?.onmessage?.({
      data: JSON.stringify({ channel: "signal.outcome.owner.1", payload: { status: "EXECUTED" } }),
    } as MessageEvent);
    expect(store.signalFeed).toHaveLength(1);
    expect(store.signalFeed[0]).toEqual({ status: "EXECUTED" });

    // 其他 owner 的帧（越权/旧作用域）必须丢弃
    source?.onmessage?.({
      data: JSON.stringify({ channel: "signal.outcome.owner.2", payload: { status: "LEAK" } }),
    } as MessageEvent);
    expect(store.signalFeed).toHaveLength(1);

    store.stopStream();
    expect(source?.closed).toBe(true);
  });

  it("重复 startStream 不会重复订阅", () => {
    const store = useTradingStore();
    store.startStream();
    const first = FakeEventSource.last;
    store.startStream();
    expect(FakeEventSource.last).toBe(first);
  });

  it("无激活账号：不发交易请求并清空旧数据", async () => {
    const store = useTradingStore();
    await store.refresh();
    expect(store.positions).toHaveLength(1);

    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [];
    const fetchMock = vi.mocked(fetch);
    fetchMock.mockClear();
    await store.refresh();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(store.positions).toHaveLength(0);
    expect(store.summary).toBeNull();
  });

  it("切换账号后旧响应被丢弃（epoch）", async () => {
    const store = useTradingStore();
    const tradeAccounts = useTradeAccountsStore();
    let resolveFirst!: (value: Response) => void;
    const fetchMock = vi.mocked(fetch);
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          resolveFirst = resolve;
        }),
    );
    const pending = store.refresh();
    // 模拟切换：清空并改账号
    tradeAccounts.accounts = [{ ...ACTIVE_ACCOUNT, id: 2 }];
    store.reset();
    await store.refresh();
    resolveFirst({
      ok: true,
      json: async () => ({
        positions: [
          {
            id: 1,
            instance_id: "old",
            contract: "OLD2701",
            direction: "LONG",
            quantity: "9",
            avg_price: "1",
            updated_at: null,
          },
        ],
      }),
    } as Response);
    await pending;
    expect(store.positions.map((p) => p.contract)).not.toContain("OLD2701");
  });
});

describe("tradeAccounts 交易上下文只认本人", () => {
  function account(id: number, ownerId: number, active: boolean): TradeAccountView {
    return { ...ACTIVE_ACCOUNT, id, owner_id: ownerId, is_active: active, name: `账号${id}` };
  }

  it("admin 多 owner：他人 active 在前、自己 active 在后 → 取自己", () => {
    const store = useTradeAccountsStore();
    store.accounts = [account(1, 2, true), account(2, 1, true)];
    expect(store.activeId).toBe(2);
    expect(store.active?.id).toBe(2);
    // 切换器默认 mine：他人账号不得成为当前交易上下文
    expect(store.options.map((o) => o.value)).toEqual([2]);
  });

  it("admin 无自己的 active → activeId/active 为 null，不取他人 active", () => {
    const store = useTradeAccountsStore();
    store.accounts = [account(1, 2, true), account(2, 2, false)];
    expect(store.activeId).toBeNull();
    expect(store.active).toBeNull();
    expect(store.options).toEqual([]);
  });

  it("普通用户：只认自己的 active（即使列表混入他人 active）", () => {
    seedAuthUser(2, "user");
    const store = useTradeAccountsStore();
    store.accounts = [account(1, 1, true), account(2, 2, true)];
    expect(store.activeId).toBe(2);
    expect(store.options.map((o) => o.value)).toEqual([2]);
  });

  it("me.id 缺失：交易上下文 fail-closed，不外泄他人账号", () => {
    const auth = useAuthStore();
    auth.user = { id: null, username: "e2e", role: "admin" };
    const store = useTradeAccountsStore();
    store.accounts = [account(1, 2, true), account(2, 1, true)];
    expect(store.myId).toBeNull();
    expect(store.activeId).toBeNull();
    expect(store.active).toBeNull();
    expect(store.options).toEqual([]);
  });
});

describe("SSE 错误状态", () => {
  it("trading：404 停止自动重连并暴露不可重试错误", async () => {
    const store = useTradingStore();
    store.startStream();
    const source = FakeEventSource.last;
    expect(source).not.toBeNull();
    vi.mocked(fetch).mockResolvedValueOnce({ status: 404 } as Response);
    source!.readyState = FakeEventSource.CLOSED;
    source!.onerror?.(new Event("error"));

    await vi.waitFor(() => expect(store.streamError?.kind).toBe("scope"));
    expect(store.streamError?.retryable).toBe(false);
    expect(store.streamError?.status).toBe(404);
    // 已停止自动重连：不新建 EventSource
    expect(FakeEventSource.instances).toHaveLength(1);
    store.stopStream();
  });

  it("trading：503 暴露可重试错误并按退避重连", async () => {
    vi.useFakeTimers();
    try {
      const store = useTradingStore();
      store.startStream();
      const source = FakeEventSource.last!;
      vi.mocked(fetch).mockResolvedValueOnce({ status: 503 } as Response);
      source.readyState = FakeEventSource.CLOSED;
      source.onerror?.(new Event("error"));
      await vi.advanceTimersByTimeAsync(0);

      expect(store.streamError?.kind).toBe("unavailable");
      expect(store.streamError?.retryable).toBe(true);
      await vi.advanceTimersByTimeAsync(1000);
      expect(FakeEventSource.instances).toHaveLength(2);
      store.stopStream();
    } finally {
      vi.useRealTimers();
    }
  });

  it("account：400 暴露不可重试错误，retryStream 手动重建", async () => {
    const store = useAccountStore();
    store.startStream();
    const first = FakeEventSource.last!;
    vi.mocked(fetch).mockResolvedValueOnce({ status: 400 } as Response);
    first.readyState = FakeEventSource.CLOSED;
    first.onerror?.(new Event("error"));

    await vi.waitFor(() => expect(store.streamError?.kind).toBe("scope"));
    expect(store.streamError?.retryable).toBe(false);
    expect(FakeEventSource.instances).toHaveLength(1);

    store.retryStream();
    expect(store.streamError).toBeNull();
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(FakeEventSource.last?.url).toContain("trade.fill.acct.1");
    store.stopStream();
  });

  it("连接恢复（onopen）清除错误状态", async () => {
    const store = useTradingStore();
    store.startStream();
    const source = FakeEventSource.last!;
    source.readyState = FakeEventSource.CONNECTING;
    source.onerror?.(new Event("error"));
    expect(store.streamError?.retryable).toBe(true);
    source.readyState = FakeEventSource.OPEN;
    source.onopen?.();
    expect(store.streamError).toBeNull();
    store.stopStream();
  });
});

describe("account store SSE 作用域（F-11/C02）", () => {
  it("按 activeId 订阅 acct 频道，切换后重建并丢弃旧帧", async () => {
    const store = useAccountStore();
    store.startStream();
    const first = FakeEventSource.last;
    expect(first).not.toBeNull();
    expect(first?.url).toContain("trade.fill.acct.1");
    expect(first?.url).toContain("trade.order.status.acct.1");

    const fetchMock = vi.mocked(fetch);
    fetchMock.mockClear();
    // 非当前作用域的帧不触发刷新
    first?.onmessage?.({
      data: JSON.stringify({ channel: "trade.fill.acct.2", payload: {} }),
    } as MessageEvent);
    expect(fetchMock).not.toHaveBeenCalled();

    // 切换激活账号：旧连接必须关闭并换绑新作用域
    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [{ ...ACTIVE_ACCOUNT, id: 2 }];
    await nextTick();

    expect(first?.closed).toBe(true);
    const second = FakeEventSource.last;
    expect(second).not.toBe(first);
    expect(second?.url).toContain("trade.fill.acct.2");
    expect(second?.url).toContain("trade.order.status.acct.2");

    // 旧连接关闭前可能仍有 in-flight 帧：不得触发新账号刷新
    first?.onmessage?.({
      data: JSON.stringify({ channel: "trade.fill.acct.1", payload: {} }),
    } as MessageEvent);
    expect(fetchMock).not.toHaveBeenCalled();

    store.stopStream();
    expect(second?.closed).toBe(true);
  });

  it("无激活账号时不建立订阅", () => {
    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [];
    const store = useAccountStore();
    store.startStream();
    expect(FakeEventSource.last).toBeNull();
    store.stopStream();
  });
});
