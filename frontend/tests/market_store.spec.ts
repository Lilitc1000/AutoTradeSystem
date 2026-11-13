/** market store 单测：账号切换清空行情快照/分时 + 在途响应/SSE 帧隔离（F80）。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { useAuthStore } from "../src/stores/auth";
import { useMarketStore } from "../src/stores/market";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import type { QuoteSnapshot } from "../src/api/market";
import type { TradeAccountView } from "../src/api/accounts";

const ACCOUNT = {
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

function quote(last: string): QuoteSnapshot {
  return {
    symbol: "rb",
    contract: "rb2701",
    ts: "2026-11-13T09:59:50",
    last,
    pre_settlement: "3031",
    change_pct: 0.03,
    source: "ctp",
    quality: "executable",
    environment: "LIVE",
    live: true,
  };
}

function response(data: unknown): Response {
  return { ok: true, json: async () => data } as Response;
}

class FakeEventSource {
  static last: FakeEventSource | null = null;
  static instances: FakeEventSource[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  readyState = 0;
  closed = false;
  url: string;
  constructor(url: string) {
    this.url = url;
    FakeEventSource.last = this;
    FakeEventSource.instances.push(this);
  }
  close(): void {
    this.closed = true;
    this.readyState = 2;
  }
}

function emit(source: FakeEventSource, payload: Record<string, unknown>): void {
  source.onmessage?.({
    data: JSON.stringify({ channel: "md.tick.rb", payload }),
  } as MessageEvent);
}

function tick(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    symbol: "rb",
    ts: "2026-11-13T09:59:55",
    last: "3035",
    source: "ctp",
    quality: "executable",
    environment: "LIVE",
    account_id: 1,
    live: true,
    ...overrides,
  };
}

function seedAccount(account: TradeAccountView | null): void {
  const tradeAccounts = useTradeAccountsStore();
  tradeAccounts.accounts = account ? [account] : [];
  tradeAccounts.loaded = true;
  tradeAccounts.error = null;
}

beforeEach(() => {
  setActivePinia(createPinia());
  FakeEventSource.last = null;
  FakeEventSource.instances = [];
  const auth = useAuthStore();
  auth.user = { id: 1, username: "e2e", role: "admin" };
  seedAccount(ACCOUNT);
  vi.stubGlobal("EventSource", FakeEventSource);
});

afterEach(() => {
  useMarketStore().stopWatch();
  vi.unstubAllGlobals();
});

describe("market store 账号切换", () => {
  it("activeId 变化同步清空 quotes/tickSeries（旧账号行情不得残留）", () => {
    const market = useMarketStore();
    market.quotes = { rb: quote("3032") };
    market.tickSeries = { rb: [{ ts: 1, price: 3032, avg: null }] };

    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [{ ...ACCOUNT, id: 2 }];

    expect(market.quotes).toEqual({});
    expect(market.tickSeries).toEqual({});
  });

  it("切换账号后清空行情并跨账号重拉", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => response(quote("3035"))),
    );
    const market = useMarketStore();
    market.quotes = { rb: quote("3032") };

    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [{ ...ACCOUNT, id: 2 }];
    await market.refreshQuote("rb");

    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.error).toBeNull();
  });

  it("无激活账号（activeId → null）也清空旧行情", () => {
    const market = useMarketStore();
    market.quotes = { rb: quote("3032") };
    market.tickSeries = { rb: [{ ts: 1, price: 3032, avg: null }] };

    seedAccount(null);

    expect(market.quotes).toEqual({});
    expect(market.tickSeries).toEqual({});
  });
});

describe("market store 账号环境变化（activeId 不变）", () => {
  it("effective_environment SIM→LIVE：清空行情并作废旧响应", async () => {
    seedAccount({ ...ACCOUNT, effective_environment: "SIM" });
    const market = useMarketStore();
    market.quotes = { rb: quote("3032") };
    market.tickSeries = { rb: [{ ts: 1, price: 3032, avg: null }] };

    let resolveOld!: (value: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>((resolve) => (resolveOld = resolve))),
    );
    const pending = market.refreshQuote("rb");

    // 同一账号，仅生效环境被纠正为 LIVE
    seedAccount({ ...ACCOUNT, effective_environment: "LIVE" });

    expect(market.quotes).toEqual({});
    expect(market.tickSeries).toEqual({});

    resolveOld(response(quote("9999")));
    await pending;
    expect(market.quotes.rb).toBeUndefined();
  });

  it("effective_environment 缺失时按声明 environment 判定 SIM→LIVE", () => {
    seedAccount({ ...ACCOUNT, environment: "SIM" });
    const market = useMarketStore();
    market.quotes = { rb: quote("3032") };
    market.tickSeries = { rb: [{ ts: 1, price: 3032, avg: null }] };

    seedAccount({ ...ACCOUNT, environment: "LIVE" });

    expect(market.quotes).toEqual({});
    expect(market.tickSeries).toEqual({});
  });

  it("环境变化重建 SSE，并按新环境拒绝 TQ 主报价", () => {
    seedAccount({ ...ACCOUNT, effective_environment: "SIM" });
    const market = useMarketStore();
    market.watchSymbol("rb");
    const first = FakeEventSource.last!;

    // SIM：TQ 可作为主报价
    emit(first, tick({ source: "tq", quality: "sim_executable", environment: "SIM", last: "3035" }));
    expect(market.quotes.rb?.last).toBe("3035");

    // 同一账号环境切换为 LIVE：旧订阅关闭、行情清空
    seedAccount({ ...ACCOUNT, effective_environment: "LIVE" });
    expect(first.closed).toBe(true);
    const second = FakeEventSource.last!;
    expect(second).not.toBe(first);
    expect(market.quotes).toEqual({});
    expect(market.tickSeries).toEqual({});

    // LIVE：tick 自身未带环境也必须拒绝 TQ（依赖当前账号环境）
    emit(second, tick({ source: "tq", quality: "research_only", environment: null, last: "9999" }));
    expect(market.quotes.rb).toBeUndefined();

    emit(second, tick({ last: "3038" }));
    expect(market.quotes.rb?.last).toBe("3038");
  });
});

describe("market store 在途响应 epoch", () => {
  it("refreshQuote 旧账号响应不得覆盖新账号", async () => {
    let resolveOld!: (value: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>((resolve) => (resolveOld = resolve))),
    );
    const market = useMarketStore();
    const pending = market.refreshQuote("rb");

    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [{ ...ACCOUNT, id: 2 }];
    resolveOld(response(quote("9999")));
    await pending;

    expect(market.quotes.rb).toBeUndefined();
  });

  it("loadQuotes 旧账号响应不得合并进新账号", async () => {
    let resolveOld!: (value: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>((resolve) => (resolveOld = resolve))),
    );
    const market = useMarketStore();
    const pending = market.loadQuotes(["rb"]);

    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [{ ...ACCOUNT, id: 2 }];
    resolveOld(response({ quotes: { rb: quote("9999") } }));
    await pending;

    expect(market.quotes).toEqual({});
  });

  it("loadQuotes 合并在途结果，后端缺失的品种从 quotes 移除", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => response({ quotes: { rb: quote("3035") } })),
    );
    const market = useMarketStore();
    market.quotes = { rb: quote("3032"), hc: quote("3300") };

    await market.loadQuotes(["rb", "hc"]);

    expect(market.quotes.rb?.last).toBe("3035");
    // 后端对不可用品种不返回条目：旧快照必须移除，不得伪装实时
    expect(market.quotes.hc).toBeUndefined();
  });
});

describe("market store SSE 账号隔离", () => {
  it("tick 带其他账号 id → 拒绝写入；同账号才写入", () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;
    expect(source.url).toContain("md.tick.rb");

    emit(source, tick({ account_id: 2, last: "9999" }));
    expect(market.quotes.rb).toBeUndefined();

    emit(source, tick({ account_id: 1 }));
    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("LIVE 下首帧即 TQ → 拒绝（prev 为空也不能成为主报价）", () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    emit(source, tick({ source: "tq", quality: "research_only", last: "9999" }));
    expect(market.quotes.rb).toBeUndefined();
    expect(market.tickSeries.rb).toBeUndefined();
  });

  it("切换账号：停旧订阅、清空行情、旧连接迟到帧不得写入", () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    const first = FakeEventSource.last!;

    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [{ ...ACCOUNT, id: 2 }];

    expect(first.closed).toBe(true);
    const second = FakeEventSource.last!;
    expect(second).not.toBe(first);
    expect(market.quotes).toEqual({});

    // 旧连接关闭前可能仍有 in-flight 帧
    emit(first, tick({ account_id: 1, last: "1111" }));
    expect(market.quotes.rb).toBeUndefined();

    emit(second, tick({ account_id: 2, last: "3038" }));
    expect(market.quotes.rb?.last).toBe("3038");
  });

  it("stopWatch 后旧连接迟到帧一律丢弃", () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    market.stopWatch();
    emit(source, tick({ last: "9999" }));

    expect(market.quotes).toEqual({});
    expect(market.tickSeries).toEqual({});
  });
});
