/** Store 单测：REST 刷新 + SSE 消息分发（mock fetch / EventSource）。 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import { useTradingStore } from "../src/stores/trading";
import type { TradeAccountView } from "../src/api/accounts";

const FIXTURES: Record<string, unknown> = {
  "/api/trading/positions": { positions: [{ id: 1, instance_id: "i1", contract: "rb2701", direction: "LONG", quantity: "3", avg_price: "3050", updated_at: "2026-10-20T02:00:00Z" }] },
  "/api/trading/orders": { orders: [] },
  "/api/trading/trades": { trades: [] },
  "/api/trading/account-summary": { equity: "101900", realized: "1200", unrealized: "-300", position_count: 1, pnl_date: "2026-10-20" },
  "/api/trading/heartbeat": { heartbeats: { md_gateway: { ts: 1 }, strategy_core: null, trade_gateway: { ts: 2 } } },
};

const ACTIVE_ACCOUNT = {
  id: 1,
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

class FakeEventSource {
  static last: FakeEventSource | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  closed = false;
  constructor(url: string) {
    this.url = url;
    FakeEventSource.last = this;
  }
  url: string;
  close() {
    this.closed = true;
  }
}

beforeEach(() => {
  setActivePinia(createPinia());
  seedActiveAccount();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    const path = url.split("?")[0];
    return {
      ok: true,
      json: async () => FIXTURES[path] ?? {},
    };
  }));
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

  it("startStream 订阅频道并分发消息", () => {
    const store = useTradingStore();
    store.startStream();
    expect(FakeEventSource.last).not.toBeNull();
    expect(FakeEventSource.last?.url).toContain("signal.outcome");
    expect(FakeEventSource.last?.url).toContain("trade.fill");

    FakeEventSource.last?.onmessage?.({
      data: JSON.stringify({ channel: "signal.outcome", payload: { status: "EXECUTED" } }),
    } as MessageEvent);
    expect(store.signalFeed).toHaveLength(1);
    expect(store.signalFeed[0]).toEqual({ status: "EXECUTED" });

    store.stopStream();
    expect(FakeEventSource.last?.closed).toBe(true);
  });

  it("重复 startStream 不会重复订阅", () => {
    const store = useTradingStore();
    store.startStream();
    const first = FakeEventSource.last;
    store.startStream();
    expect(FakeEventSource.last).toBe(first);
  });

  it("无激活账号：不发交易请求并清空旧数据（W3-01/W3-02）", async () => {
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
      () => new Promise<Response>((resolve) => { resolveFirst = resolve; }),
    );
    const pending = store.refresh();
    // 模拟切换：清空并改账号
    tradeAccounts.accounts = [{ ...ACTIVE_ACCOUNT, id: 2 }];
    store.reset();
    await store.refresh();
    resolveFirst({
      ok: true,
      json: async () => ({ positions: [{ id: 1, instance_id: "old", contract: "OLD2701", direction: "LONG", quantity: "9", avg_price: "1", updated_at: null }] }),
    } as Response);
    await pending;
    expect(store.positions.map((p) => p.contract)).not.toContain("OLD2701");
  });
});
