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

describe("market store 分时序列质量锁定", () => {
  it.each(["unavailable", "stale", "research_only"] as const)(
    "REST 快照 quality=%s：accept=true 的 tick 也不追加分时",
    (quality) => {
      const market = useMarketStore();
      market.quotes = {
        rb: {
          ...quote("3032"),
          quality,
          // research_only 由 TQ 提供；unavailable 无价格。
          source: quality === "research_only" ? "tq" : "ctp",
          environment: quality === "research_only" ? "SIM" : "LIVE",
          last: quality === "unavailable" ? null : "3032",
        },
      };
      market.watchSymbol("rb");
      const source = FakeEventSource.last!;

      emit(
        source,
        tick({
          last: "9999",
          quality: "executable",
          ...(quality === "research_only"
            ? { source: "tq", quality: "sim_executable", environment: "SIM" }
            : {}),
        }),
      );

      // tick 被采纳（快照字段更新），但质量保持锁定，分时图不得续画价格。
      expect(market.quotes.rb?.last).toBe("9999");
      expect(market.quotes.rb?.quality).toBe(quality);
      expect(market.tickSeries.rb).toBeUndefined();
    },
  );

  it.each(["unavailable", "stale", "research_only"] as const)(
    "refreshQuote 返回 quality=%s：清空该品种旧实时分时并保留 bars",
    async (quality) => {
      const locked: QuoteSnapshot = {
        ...quote("3032"),
        quality,
        source: quality === "research_only" ? "tq" : "ctp",
        environment: quality === "research_only" ? "SIM" : "LIVE",
        last: quality === "unavailable" ? null : "3032",
      };
      vi.stubGlobal("fetch", vi.fn(async () => response(locked)));
      const market = useMarketStore();
      market.tickSeries = {
        rb: [{ ts: 1, price: 3032, avg: null }],
        hc: [{ ts: 2, price: 3300, avg: null }],
      };
      market.bars = {
        "rb@day": [{ ts: "2026-11-13T09:00:00", open: 1, high: 1, low: 1, close: 1, volume: 1, open_interest: null }],
      };

      await market.refreshQuote("rb");

      expect(market.quotes.rb?.quality).toBe(quality);
      // 锁定后旧实时线不得继续显示；其他品种的分时不受影响。
      expect(market.tickSeries.rb).toBeUndefined();
      expect(market.tickSeries.hc).toHaveLength(1);
      // bars 是历史行情，与实时质量无关，必须保留。
      expect(market.bars["rb@day"]).toHaveLength(1);
    },
  );

  it("loadQuotes 快照受限时清空对应品种分时；REST 恢复后 tick 重新积累", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => response({ quotes: { rb: { ...quote("3032"), quality: "stale" } } })),
    );
    const market = useMarketStore();
    market.quotes = { rb: quote("3032") };
    market.tickSeries = { rb: [{ ts: 1, price: 3032, avg: null }] };

    await market.loadQuotes(["rb"]);
    expect(market.quotes.rb?.quality).toBe("stale");
    expect(market.tickSeries.rb).toBeUndefined();

    // 新 REST 快照恢复 executable 后解除锁定，tick 从空序列重新积累。
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => response({ quotes: { rb: quote("3035") } })),
    );
    await market.loadQuotes(["rb"]);
    expect(market.quotes.rb?.quality).toBe("executable");

    market.watchSymbol("rb");
    emit(FakeEventSource.last!, tick({ ts: "2026-11-13T09:59:56", last: "3036" }));
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.rb?.[0]).toMatchObject({ price: 3036 });
  });

  it("tick 把同源质量降级为 stale 时清空已积累的实时分时", () => {
    const market = useMarketStore();
    market.quotes = { rb: quote("3032") };
    market.tickSeries = { rb: [{ ts: 1, price: 3032, avg: null }] };
    market.watchSymbol("rb");

    emit(FakeEventSource.last!, tick({ quality: "stale" }));

    expect(market.quotes.rb?.quality).toBe("stale");
    expect(market.tickSeries.rb).toBeUndefined();
  });

  it("新 REST 快照恢复可执行质量后，tick 才重新追加分时", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => response(quote("3032"))),
    );
    const market = useMarketStore();
    market.quotes = { rb: { ...quote("3032"), quality: "unavailable", last: null } };
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    emit(source, tick({ last: "9999" }));
    expect(market.quotes.rb?.quality).toBe("unavailable");
    expect(market.tickSeries.rb).toBeUndefined();

    // 只有 REST 快照能把质量恢复为 executable。
    await market.refreshQuote("rb");
    expect(market.quotes.rb?.quality).toBe("executable");

    emit(source, tick({ ts: "2026-11-13T09:59:56", last: "3035" }));
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.rb?.[0]).toMatchObject({ price: 3035 });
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
