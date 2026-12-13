/** market store 单测：账号切换清空行情快照/分时 + 在途响应/SSE 帧隔离。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { computed } from "vue";
import { createPinia, setActivePinia } from "pinia";
import { useAuthStore } from "../src/stores/auth";
import {
  BULK_TICK_FLUSH_MS,
  BULK_TICK_MAX_SYMBOLS_PER_FRAME,
  REALTIME_FLUSH_FALLBACK_MS,
  TICK_SERIES_SYMBOL_CAP,
  useMarketStore,
  type TickPoint,
} from "../src/stores/market";
import { marketDiag, resetMarketDiag } from "../src/lib/market_diag";
import { MARKET_LIST_CACHE_IDLE_MS } from "../src/lib/market_list_cache";
import { currentTradingDay } from "../src/lib/trading_sessions";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import type { QuoteSnapshot } from "../src/api/market";
import type { TradeAccountView } from "../src/api/accounts";
import { MAX_BAR_KEYS } from "../src/lib/realtime_bar";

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

function quote(last: string, overrides: Partial<QuoteSnapshot> = {}): QuoteSnapshot {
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
    ...overrides,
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

/** 批量 tick 走 250ms 合并窗口：推进假定时器才会真正写入 quotes/tickSeries。 */
function flushBulkTicks(): void {
  vi.advanceTimersByTime(BULK_TICK_FLUSH_MS);
}

/** 分批刷新：窗口到期后的第一帧只应用部分品种，剩余由 rAF（假定时器 16ms）续帧。
 *  推进若干帧把队列清空（86 品种最多 4 帧）。 */
function flushBulkFrames(): void {
  for (let i = 0; i < 8; i += 1) vi.advanceTimersByTime(20);
}

/** 实时帧（md.tick/md.bar）入队后由 rAF/100ms 合并 flush；单测同步推进一次。 */
function flushRealtime(): void {
  useMarketStore().flushRealtime();
}

function emit(source: FakeEventSource, payload: Record<string, unknown>): void {
  source.onmessage?.({
    data: JSON.stringify({ channel: "md.tick.rb", payload }),
  } as MessageEvent);
  flushRealtime();
}

function emitChannel(
  source: FakeEventSource,
  channel: string,
  payload: Record<string, unknown>,
): void {
  source.onmessage?.({ data: JSON.stringify({ channel, payload }) } as MessageEvent);
  flushRealtime();
}

/** 只入队、不 flush：burst 用例断言「回调同步阶段不写状态」。 */
function emitRaw(
  source: FakeEventSource,
  channel: string,
  payload: Record<string, unknown>,
): void {
  source.onmessage?.({ data: JSON.stringify({ channel, payload }) } as MessageEvent);
}

/** 列表批量行情 entry：与 tq_stream `_batch_payload` 字段对齐（TQ 只作展示源）。 */
function batchEntry(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    symbol: "rb",
    ts: "2026-11-13T09:59:55",
    last: "3035",
    pre_settlement: "3031",
    change_pct: 0.13,
    avg: "3033",
    volume: "100",
    source: "tq",
    quality: "display_only",
    live: true,
    ...overrides,
  };
}

/** 发一条 md.quotes.batch：一帧可含多个品种（后端全品种汇总）。 */
function emitBatch(
  source: FakeEventSource,
  entries: Array<Record<string, unknown>>,
  overrides: Record<string, unknown> = {},
): void {
  const quotes = Object.fromEntries(entries.map((entry) => [String(entry.symbol), entry]));
  emitChannel(source, "md.quotes.batch", {
    type: "quotes.batch",
    source: "tq",
    count: entries.length,
    ts: "2026-11-13T09:59:55",
    quotes,
    ...overrides,
  });
}

function barRow(ts: string, close: number): import("../src/api/market").BarRow {
  return { ts, open: close, high: close, low: close, close, volume: 1, open_interest: 1 };
}

function barPayload(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    symbol: "rb",
    interval_minutes: 1,
    ts: "2026-11-13T09:31:00",
    open: "3000",
    high: "3005",
    low: "2995",
    close: "3002",
    volume: "10",
    open_interest: "100",
    final: false,
    ...overrides,
  };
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
  const market = useMarketStore();
  market.stopWatch();
  market.stopQuoteWatch();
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

describe("market store REST 兜底不回退 live tick", () => {
  // 个别用例启用假定时器推进批量合并窗口；断言失败也要恢复，避免污染后续用例。
  afterEach(() => vi.useRealTimers());

  it("refreshQuote 旧快照不得覆盖 SSE 已更新的价格/时间", async () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;
    emit(source, tick({ ts: "2026-11-13T09:59:55", last: "3035" }));
    expect(market.quotes.rb?.last).toBe("3035");
    const series = market.tickSeries.rb;
    expect(series).toHaveLength(1);

    // 10s 兜底返回的 Redis 快照比 tick 早 5 秒。
    vi.stubGlobal("fetch", vi.fn(async () => response(quote("3031"))));
    await market.refreshQuote("rb");

    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.quotes.rb?.ts).toBe("2026-11-13T09:59:55");
    // 已积累的分时不能被旧快照清空/回退。
    expect(market.tickSeries.rb).toBe(series);
    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("loadQuotes 批量旧快照不得覆盖 live tick", async () => {
    vi.useFakeTimers();
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const source = FakeEventSource.last!;
    emitBatch(source, [batchEntry({ ts: "2026-11-13T09:59:55", last: "3035" })]);
    flushBulkTicks();

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => response({ quotes: { rb: quote("3031") } })),
    );
    await market.loadQuotes(["rb"]);

    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.quotes.rb?.ts).toBe("2026-11-13T09:59:55");
    expect(market.tickSeries.rb).toHaveLength(1);
    vi.useRealTimers();
  });

  it("更新的 REST 快照仍可覆盖 tick（按 ts 单调接受）", async () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;
    emit(source, tick({ ts: "2026-11-13T09:59:55", last: "3035" }));

    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        response(quote("3040", { ts: "2026-11-13T10:00:05" })),
      ),
    );
    await market.refreshQuote("rb");

    expect(market.quotes.rb?.last).toBe("3040");
    expect(market.quotes.rb?.ts).toBe("2026-11-13T10:00:05");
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

describe("market store closed 跨源（REST 已收盘后只能同源更新）", () => {
  it("closed=TQ 时 CTP tick 拒绝：保留原源价格/盘口，不追加 sparkline", () => {
    const market = useMarketStore();
    market.quotes = {
      rb: quote("3032", {
        source: "tq",
        quality: "closed",
        environment: "LIVE",
        pre_settlement: "3031",
        bids: [["3031", "12"]],
        asks: [["3033", "8"]],
        depth_levels: 1,
      }),
    };
    market.watchSymbol("rb");

    emit(
      FakeEventSource.last!,
      tick({ source: "ctp", quality: "executable", last: "9999", pre_settlement: "9998" }),
    );

    expect(market.quotes.rb?.source).toBe("tq");
    expect(market.quotes.rb?.last).toBe("3032");
    expect(market.quotes.rb?.pre_settlement).toBe("3031");
    expect(market.quotes.rb?.quality).toBe("closed");
    expect(market.quotes.rb?.bids).toEqual([["3031", "12"]]);
    expect(market.tickSeries.rb).toBeUndefined();
  });

  it("closed 同源 tick 接受：最后值更新，质量仍锁定 closed", () => {
    const market = useMarketStore();
    market.quotes = {
      rb: quote("3032", { source: "ctp", quality: "closed", pre_settlement: "3031" }),
    };
    market.watchSymbol("rb");

    emit(FakeEventSource.last!, tick({ source: "ctp", quality: "executable", last: "3035" }));

    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.quotes.rb?.quality).toBe("closed");
    expect(market.quotes.rb?.pre_settlement).toBe("3031");
    // closed 不是盘中质量锁定：同源 tick 仍可延续 sparkline/分时走势。
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.rb?.[0]).toMatchObject({ price: 3035 });
  });

  it("盘中（非 closed）异源仍按 整块切换", () => {
    seedAccount({ ...ACCOUNT, effective_environment: "SIM" });
    const market = useMarketStore();
    market.quotes = {
      rb: quote("3032", { source: "ctp", quality: "sim_executable", environment: "SIM" }),
    };
    market.watchSymbol("rb");

    emit(
      FakeEventSource.last!,
      tick({ source: "tq", quality: "sim_executable", environment: "SIM", last: "9999" }),
    );

    expect(market.quotes.rb?.source).toBe("tq");
    expect(market.quotes.rb?.last).toBe("9999");
    // 跨源整块切换：不续接原源基准。
    expect(market.quotes.rb?.pre_settlement).toBeNull();
  });
});

describe("market store SIM 主源（TQ）不混 CTP tick", () => {
  it("TQ 主快照存在时 CTP 手动查看 tick 不写展示价/均价，也不追加分时点", () => {
    seedAccount({ ...ACCOUNT, effective_environment: "SIM" });
    const market = useMarketStore();
    market.quotes = {
      rb: quote("3032", {
        source: "tq",
        quality: "sim_executable",
        environment: "SIM",
        pre_settlement: "3031",
        avg: "3028",
      }),
    };
    market.watchSymbol("rb");

    emit(
      FakeEventSource.last!,
      tick({
        source: "ctp",
        quality: "sim_executable",
        environment: "SIM",
        last: "9999",
        avg: "9990",
        pre_settlement: "9998",
      }),
    );

    // 展示价/均价/基准保持 TQ 主快照；分时序列不追加 CTP 点（price/avg 同源）。
    expect(market.quotes.rb?.source).toBe("tq");
    expect(market.quotes.rb?.last).toBe("3032");
    expect(market.quotes.rb?.avg).toBe("3028");
    expect(market.quotes.rb?.pre_settlement).toBe("3031");
    expect(market.tickSeries.rb).toBeUndefined();
  });

  it("同一快照下 TQ tick 正常追加（同源 price/avg 一起进入分时）", () => {
    seedAccount({ ...ACCOUNT, effective_environment: "SIM" });
    const market = useMarketStore();
    market.quotes = {
      rb: quote("3032", {
        source: "tq",
        quality: "sim_executable",
        environment: "SIM",
        pre_settlement: "3031",
        avg: "3028",
      }),
    };
    market.watchSymbol("rb");

    emit(
      FakeEventSource.last!,
      tick({
        source: "tq",
        quality: "sim_executable",
        environment: "SIM",
        last: "3035",
        avg: "3029",
      }),
    );

    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.rb?.[0]).toMatchObject({ price: 3035, avg: 3029 });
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

describe("market store 实时 K 线（md.bar）", () => {
  it("watchSymbol 同时订阅 md.tick 与 md.bar", () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;
    expect(source.url).toContain("md.tick.rb");
    expect(source.url).toContain("md.bar.rb");
  });

  it("forming 更新末根/追加，final 替换，forming 不得覆盖 final", () => {
    const market = useMarketStore();
    market.bars = { "rb@1m": [barRow("2026-11-13T09:30:00", 3000)] };
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    // 新一分钟 forming → 追加
    emitChannel(source, "md.bar.rb", barPayload({ close: "3006" }));
    expect(market.bars["rb@1m"]).toHaveLength(2);
    expect(market.bars["rb@1m"][1].close).toBe(3006);

    // final 同 ts → 替换（TQ final 覆盖 provisional）
    emitChannel(source, "md.bar.rb", barPayload({ close: "3008", final: true }));
    expect(market.bars["rb@1m"]).toHaveLength(2);
    expect(market.bars["rb@1m"][1].close).toBe(3008);

    // final 之后同 ts forming → 必须忽略
    emitChannel(source, "md.bar.rb", barPayload({ close: "9999", final: false }));
    expect(market.bars["rb@1m"][1].close).toBe(3008);
  });

  it("未加载的周期/其他品种的 bar 帧不写入", () => {
    const market = useMarketStore();
    market.bars = { "rb@1m": [barRow("2026-11-13T09:30:00", 3000)] };
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    emitChannel(source, "md.bar.rb", barPayload({ interval_minutes: 2, close: "9" }));
    expect(market.bars["rb@2m"]).toBeUndefined();

    emitChannel(source, "md.bar.rb", barPayload({ symbol: "hc", close: "9" }));
    expect(market.bars["rb@1m"]).toHaveLength(1);
  });

  it("其他周期 md.bar 只写自己的 key：当前周期引用不变、视图不重算", () => {
    const market = useMarketStore();
    market.bars = {
      "rb@1m": [barRow("2026-11-13T09:30:00", 3000)],
      "rb@day": [barRow("2026-11-12T00:00:00", 2900)],
    };
    // 当前周期 day + 分时依赖的 1m/5m 才在实时白名单内。
    market.watchSymbol("rb", ["day", "1m", "5m"]);
    const source = FakeEventSource.last!;
    const currentBefore = market.bars["rb@1m"];
    const dayBefore = market.bars["rb@day"];
    let evaluations = 0;
    const currentView = computed(() => {
      evaluations += 1;
      return market.bars["rb@1m"];
    });
    void currentView.value;
    expect(evaluations).toBe(1);

    // day 周期帧：只写 rb@day，不整体替换 bars ref
    emitChannel(
      source,
      "md.bar.rb",
      barPayload({ interval_minutes: 1440, ts: "2026-11-13T00:00:00", close: "2910" }),
    );

    expect(market.bars["rb@day"]).not.toBe(dayBefore);
    expect(market.bars["rb@day"]).toHaveLength(2);
    // 当前周期引用不变（KLineChart 的 props.bars watch 不会触发）且视图不失效
    expect(market.bars["rb@1m"]).toBe(currentBefore);
    void currentView.value;
    expect(evaluations).toBe(1);
  });

  it("显式声明全部周期时都由 md.bar 增量更新（切周期由页面补充白名单）", () => {
    const market = useMarketStore();
    const periods: [number, string][] = [
      [1, "1m"],
      [3, "3m"],
      [5, "5m"],
      [15, "15m"],
      [30, "30m"],
      [60, "60m"],
      [240, "4h"],
      [1440, "day"],
    ];
    market.bars = Object.fromEntries(
      periods.map(([, key]) => [
        `rb@${key}`,
        [barRow("2026-11-13T09:30:00", 3000)],
      ]),
    );
    market.watchSymbol("rb", periods.map(([, key]) => key));
    const source = FakeEventSource.last!;

    for (const [minutes, key] of periods) {
      emitChannel(
        source,
        "md.bar.rb",
        barPayload({
          interval_minutes: minutes,
          ts: "2026-11-13T09:31:00",
          close: String(3001 + minutes),
        }),
      );
      expect(market.bars[`rb@${key}`]).toHaveLength(2);
      expect(market.bars[`rb@${key}`][1].close).toBe(3001 + minutes);
    }
  });
});

describe("market store canonical bar 来源/事件（CTP-E）", () => {
  it("md.bar 帧保留 source/contract/account_id，不写 quote 字段", () => {
    const market = useMarketStore();
    market.bars = { "rb@1m": [barRow("2026-11-13T09:30:00", 3000)] };
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    emitChannel(
      source,
      "md.bar.rb",
      barPayload({ source: "ctp", contract: "rb2701", account_id: 7 }),
    );
    const row = market.bars["rb@1m"][1];
    expect(row.source).toBe("ctp");
    expect(row.contract).toBe("rb2701");
    expect(row.account_id).toBe(7);
    // 不得把 bar source 写成 quote 快照
    expect(market.quotes.rb).toBeUndefined();
  });

  it("订阅 canonical 冲突/落盘事件；只记当前品种，离页释放", () => {
    const market = useMarketStore();
    market.bars = { "rb@1m": [barRow("2026-11-13T09:30:00", 3000)] };
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;
    expect(source.url).toContain("md.bar.final_conflict");
    expect(source.url).toContain("md.bar.persist_skipped_existing");

    emitChannel(source, "md.bar.final_conflict", {
      symbol: "rb",
      ts: "2026-11-13T09:31:00",
      interval_minutes: 1,
      source: "tq",
      action: "overwrite",
    });
    expect(market.barEvents.rb).toMatchObject({ kind: "conflict", interval: "1m" });

    // 其他品种事件不写入当前品种
    emitChannel(source, "md.bar.final_conflict", {
      symbol: "hc",
      ts: "2026-11-13T09:31:00",
      interval_minutes: 1,
      action: "overwrite",
    });
    expect(market.barEvents.hc).toBeUndefined();

    market.releaseSymbol("rb");
    expect(market.barEvents.rb).toBeUndefined();
  });
});

describe("market store K 线 REST/SSE 竞态与内存", () => {
  it("loadBars 旧 REST 响应不得回退 SSE 已追加的末根", async () => {
    const market = useMarketStore();
    market.bars = { "rb@1m": [barRow("2026-11-13T09:30:00", 3000)] };
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    let resolveBars!: (value: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>((resolve) => (resolveBars = resolve))),
    );
    const pending = market.loadBars("rb", "1m");

    // REST 在途期间 SSE 推进了下一分钟
    emitChannel(source, "md.bar.rb", barPayload({ ts: "2026-11-13T09:31:00", close: "3006" }));
    expect(market.bars["rb@1m"]).toHaveLength(2);

    resolveBars(
      response({
        symbol: "rb",
        interval: "1m",
        bars: [barRow("2026-11-13T09:30:00", 3000)],
        source: "tq",
      }),
    );
    const result = await pending;

    // 旧 REST 只到 09:30：合并后仍保留 SSE 的 09:31，不得回退
    expect(result?.bars).toHaveLength(2);
    expect(market.bars["rb@1m"]).toHaveLength(2);
    expect(market.bars["rb@1m"][1].ts).toBe("2026-11-13T09:31:00");
    expect(market.bars["rb@1m"][1].close).toBe(3006);
  });

  it("同 key 旧 loadBars 响应（后到）丢弃，不覆盖新结果", async () => {
    const market = useMarketStore();
    const resolvers: ((value: Response) => void)[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>((resolve) => resolvers.push(resolve))),
    );

    const first = market.loadBars("rb", "1m");
    const second = market.loadBars("rb", "1m");

    resolvers[1](
      response({
        symbol: "rb",
        interval: "1m",
        bars: [barRow("2026-11-13T09:30:00", 3000), barRow("2026-11-13T09:31:00", 3001)],
        source: "tq",
      }),
    );
    await second;
    expect(market.bars["rb@1m"]).toHaveLength(2);

    resolvers[0](
      response({
        symbol: "rb",
        interval: "1m",
        bars: [barRow("2026-11-13T09:25:00", 2990)],
        source: "tq",
      }),
    );
    const stale = await first;

    expect(stale).toBeNull();
    expect(market.bars["rb@1m"]).toHaveLength(2);
    expect(market.bars["rb@1m"][0].ts).toBe("2026-11-13T09:30:00");
  });

  it("releaseSymbol 释放该品种全部周期 bars；之后 SSE 帧不得重建", () => {
    const market = useMarketStore();
    market.bars = {
      "rb@1m": [barRow("2026-11-13T09:30:00", 3000)],
      "rb@day": [barRow("2026-11-13T09:00:00", 3000)],
      "hc@1m": [barRow("2026-11-13T09:30:00", 3300)],
    };

    market.releaseSymbol("rb");

    expect(market.bars["rb@1m"]).toBeUndefined();
    expect(market.bars["rb@day"]).toBeUndefined();
    expect(market.bars["hc@1m"]).toHaveLength(1);

    market.watchSymbol("rb");
    emitChannel(FakeEventSource.last!, "md.bar.rb", barPayload({ close: "9" }));
    expect(market.bars["rb@1m"]).toBeUndefined();
  });

  it("bars key 超过上限时淘汰最久未访问的 key", async () => {
    const market = useMarketStore();
    const symbols = Array.from({ length: MAX_BAR_KEYS + 4 }, (_, index) => `s${index}`);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const symbol = /symbol=([^&]+)/.exec(String(input))?.[1] ?? "unknown";
        return response({
          symbol,
          interval: "1m",
          bars: [barRow("2026-11-13T09:30:00", 3000)],
          source: "tq",
        });
      }),
    );

    for (const symbol of symbols) await market.loadBars(symbol, "1m");

    const keys = Object.keys(market.bars);
    expect(keys).toHaveLength(MAX_BAR_KEYS);
    expect(keys).toContain(`${symbols[symbols.length - 1]}@1m`);
    expect(keys).not.toContain(`${symbols[0]}@1m`);
  });
});

describe("market store 列表批量行情（md.quotes.batch）", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("86 品种只建一条 SSE 连接，订阅单频道 md.quotes.batch", () => {
    const market = useMarketStore();
    const symbols = Array.from({ length: 86 }, (_, i) => `s${i}`);
    market.watchQuotes(symbols);

    expect(FakeEventSource.instances).toHaveLength(1);
    const raw = FakeEventSource.last!.url.split("channels=")[1] ?? "";
    expect(decodeURIComponent(raw)).toBe("md.quotes.batch");
  });

  it("54 品种批量帧分批应用：单帧最多 24 个品种，剩余下一帧继续且价格不丢", () => {
    resetMarketDiag();
    const market = useMarketStore();
    const symbols = Array.from({ length: 54 }, (_, i) => `s${i}`);
    market.watchQuotes(symbols);
    const source = FakeEventSource.last!;
    const base = Date.parse("2026-11-13T09:00:00");
    // 每品种窗口内两帧（同一分钟内）：分批只延后应用，价格以最后一帧为准。
    for (const [index, symbol] of symbols.entries()) {
      emitBatch(source, [
        batchEntry({ symbol, ts: new Date(base + index * 1000).toISOString(), last: "3000" }),
      ]);
      emitBatch(source, [
        batchEntry({
          symbol,
          ts: new Date(base + index * 1000 + 500).toISOString(),
          last: "3001",
        }),
      ]);
    }
    expect(market.quotes).toEqual({});

    // 窗口到期只应用第一帧：品种数不超过每帧上限，其余进入待应用队列。
    flushBulkTicks();
    expect(Object.keys(market.quotes)).toHaveLength(BULK_TICK_MAX_SYMBOLS_PER_FRAME);
    expect(marketDiag().listFrames).toBe(1);
    expect(marketDiag().listPending).toBe(
      symbols.length - BULK_TICK_MAX_SYMBOLS_PER_FRAME,
    );

    // 后续 rAF 帧继续应用：价格最终全部落地，同分钟只保留一个分时点。
    flushBulkFrames();
    expect(Object.keys(market.quotes)).toHaveLength(symbols.length);
    for (const symbol of symbols) {
      expect(market.quotes[symbol]?.last).toBe("3001");
      expect(market.tickSeries[symbol]).toHaveLength(1);
      expect(market.tickSeries[symbol]?.[0].price).toBe(3001);
    }
    expect(marketDiag().listFrames).toBeGreaterThan(1);
    expect(marketDiag().listPending).toBe(0);
    expect(marketDiag().listFlushMs).toBeGreaterThanOrEqual(0);
  });

  it("可见/搜索命中品种优先：排在订阅顺序末尾也先进第一帧", () => {
    const market = useMarketStore();
    const symbols = Array.from({ length: 54 }, (_, i) => `s${i}`);
    market.watchQuotes(symbols);
    const source = FakeEventSource.last!;
    // 页面把视口内（或搜索命中）的品种交给 store 优先刷新。
    market.setListQuotePriority(["s50", "s51"]);
    for (const symbol of symbols) {
      emitBatch(source, [batchEntry({ symbol, last: "3100" })]);
    }

    flushBulkTicks();

    // 订阅顺序末尾的两只品种已经拿到价格，首批仍留有未应用品种（分批生效）。
    expect(market.quotes.s50?.last).toBe("3100");
    expect(market.quotes.s51?.last).toBe("3100");
    expect(marketDiag().listPending).toBeGreaterThan(0);

    flushBulkFrames();
    expect(Object.keys(market.quotes)).toHaveLength(symbols.length);
    expect(marketDiag().listPending).toBe(0);
  });

  it("后台标签页 rAF 不触发时，100ms 兜底继续消化分批队列", () => {
    const market = useMarketStore();
    const symbols = Array.from({ length: 54 }, (_, i) => `s${i}`);
    market.watchQuotes(symbols);
    const source = FakeEventSource.last!;
    for (const symbol of symbols) {
      emitBatch(source, [batchEntry({ symbol, last: "3300" })]);
    }
    // 模拟后台标签页：rAF 永不回调（因此分批剩余只能靠兜底定时器推进）。
    const raf = vi.spyOn(window, "requestAnimationFrame").mockImplementation(() => 1);
    const cancel = vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});
    try {
      flushBulkTicks();
      expect(marketDiag().listPending).toBeGreaterThan(0);

      for (let i = 0; i < 3; i += 1) {
        vi.advanceTimersByTime(REALTIME_FLUSH_FALLBACK_MS);
      }
      expect(Object.keys(market.quotes)).toHaveLength(symbols.length);
      expect(marketDiag().listPending).toBe(0);
    } finally {
      raf.mockRestore();
      cancel.mockRestore();
    }
  });

  it("stopQuoteWatch 丢弃分批剩余并取消后续帧（离页后不再写行情）", () => {
    const market = useMarketStore();
    const symbols = Array.from({ length: 54 }, (_, i) => `s${i}`);
    market.watchQuotes(symbols);
    const source = FakeEventSource.last!;
    for (const symbol of symbols) {
      emitBatch(source, [batchEntry({ symbol, last: "3200" })]);
    }

    flushBulkTicks();
    const applied = Object.keys(market.quotes).length;
    expect(applied).toBe(BULK_TICK_MAX_SYMBOLS_PER_FRAME);

    market.stopQuoteWatch();
    flushBulkFrames();

    // 离页后不再续帧：剩余品种不得在卸载后写入（避免无意义渲染）。
    expect(Object.keys(market.quotes)).toHaveLength(applied);
    expect(marketDiag().listPending).toBe(0);
  });

  it("batch 帧在合并窗口内不写入，窗口结束后写入且同分钟只保留最后一个点", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb", "hc"]);
    const source = FakeEventSource.last!;
    const base = Date.parse("2026-11-13T09:00:00");
    emitBatch(source, [
      batchEntry({ symbol: "rb", ts: new Date(base).toISOString(), last: "3000" }),
      batchEntry({ symbol: "hc", ts: new Date(base).toISOString(), last: "3300" }),
    ]);
    emitBatch(source, [
      batchEntry({ symbol: "rb", ts: new Date(base + 1000).toISOString(), last: "3001" }),
      batchEntry({ symbol: "hc", ts: new Date(base + 1000).toISOString(), last: "3301" }),
    ]);

    // 合并窗口内：一条都不写（避免每帧 86 品种触发列表重渲染）。
    expect(market.quotes).toEqual({});
    expect(market.tickSeries).toEqual({});

    // 窗口结束后全部写入：同一分钟内多帧只保留最后一个点（避免分时同 x 叠点），
    // 价格取各自最后一条。
    flushBulkTicks();
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.hc).toHaveLength(1);
    expect(market.tickSeries.rb?.[0]).toMatchObject({ price: 3001 });
    expect(market.tickSeries.hc?.[0]).toMatchObject({ price: 3301 });
    expect(market.quotes.rb?.last).toBe("3001");
    expect(market.quotes.hc?.last).toBe("3301");
  });

  it("帧内未变化品种不重复写（后端整批重发不得重复追加分时点）", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb", "hc"]);
    const source = FakeEventSource.last!;
    const rb = batchEntry({ symbol: "rb" });
    emitBatch(source, [rb, batchEntry({ symbol: "hc", last: "3300" })]);
    flushBulkTicks();
    const series = market.tickSeries.rb;
    const quote = market.quotes.rb;

    // 下一批 hc 变化（新交易分钟）、rb 内容不变：重发整批时 rb 必须原样跳过。
    emitBatch(source, [
      rb,
      batchEntry({ symbol: "hc", ts: "2026-11-13T10:00:00", last: "3301" }),
    ]);
    flushBulkTicks();

    expect(market.tickSeries.rb).toBe(series);
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.quotes.rb).toBe(quote);
    expect(market.tickSeries.hc).toHaveLength(2);
  });

  it("订阅列表外的品种与坏帧一律忽略", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const source = FakeEventSource.last!;

    emitBatch(source, [batchEntry({ symbol: "hc", last: "3300" })]);
    emitChannel(source, "md.quotes.batch", { type: "quotes.batch", quotes: "bad" });
    emitChannel(source, "md.tick.rb", tick({ last: "3999" }));
    flushBulkTicks();

    expect(market.quotes.hc).toBeUndefined();
    expect(market.quotes.rb).toBeUndefined();
    expect(market.tickSeries).toEqual({});
  });

  it("batch 的 closed 质量保留最近价与涨跌幅（不是实时，但也不清空走势）", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const source = FakeEventSource.last!;

    emitBatch(source, [
      batchEntry({ symbol: "rb", quality: "closed", live: false, last: "3510" }),
    ]);
    flushBulkTicks();

    expect(market.quotes.rb?.quality).toBe("closed");
    expect(market.quotes.rb?.last).toBe("3510");
    expect(market.quotes.rb?.change_pct).toBe(0.13);
    // closed 不是 stale/unavailable：分时线保留（收盘后仍展示当日走势）。
    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("batch 的 stale 质量清空已积累分时（不得用过期 tick 续画）", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const source = FakeEventSource.last!;

    emitBatch(source, [batchEntry({ symbol: "rb" })]);
    flushBulkTicks();
    expect(market.tickSeries.rb).toHaveLength(1);

    emitBatch(source, [
      batchEntry({ symbol: "rb", ts: "2026-11-13T10:00:10", quality: "stale", live: false }),
    ]);
    flushBulkTicks();

    expect(market.quotes.rb?.quality).toBe("stale");
    expect(market.tickSeries.rb).toBeUndefined();
  });

  it("批量订阅同样限制每品种点数上限", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const source = FakeEventSource.last!;
    const base = Date.parse("2026-11-13T09:00:00");
    // 每帧不同交易分钟：只有新分钟才追加点，620 分钟才会达到 600 点上限。
    for (let i = 0; i < 620; i += 1) {
      emitBatch(source, [
        batchEntry({
          symbol: "rb",
          ts: new Date(base + i * 60_000).toISOString(),
          last: String(3000 + i),
        }),
      ]);
    }
    flushBulkTicks();
    expect(market.tickSeries.rb).toHaveLength(600);
    expect(market.quotes.rb?.last).toBe("3619");
  });

  it("分时序列按交易分钟 upsert：同分钟只保留最后一点，新分钟才追加", () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;
    // 同一分钟 10 个 tick（每秒一笔）：只保留 1 个点，price/avg/volume 取最后一笔。
    for (let i = 0; i < 10; i += 1) {
      emit(
        source,
        tick({
          ts: `2026-11-13T09:59:${String(50 + i).padStart(2, "0")}`,
          last: String(3035 + i),
          avg: String(3030 + i),
          volume: String(100 + i),
        }),
      );
    }
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.rb?.[0]).toMatchObject({
      price: 3044,
      avg: 3039,
      volume: 109,
    });
    // 同分钟的 ts 同步更新为末笔 tick：时间与 price/avg/volume 不错配。
    expect(market.tickSeries.rb?.[0].ts).toBe(
      new Date(2026, 10, 13, 9, 59, 59).getTime(),
    );

    // 新分钟才 append。
    emit(source, tick({ ts: "2026-11-13T10:00:05", last: "3050" }));
    expect(market.tickSeries.rb).toHaveLength(2);
    expect(market.tickSeries.rb?.[1]).toMatchObject({ price: 3050 });
  });

  it("跨交易日重新激活：旧交易日 tickSeries 被丢弃，bars 保留", () => {
    const market = useMarketStore();
    const { start } = currentTradingDay("rb");
    // 用交易日窗口起点回退，避免周日 21:00 后切换到下周一交易日时
    // base-2 天落进周五夜盘~周一的长窗口内，导致时间敏感失败。
    const staleTs = start - 2 * 86_400_000;
    market.tickSeries = { rb: [{ ts: staleTs, price: 3032, avg: null }] };
    market.bars = { "rb@1m": [] };

    market.watchSymbol("rb");

    expect(market.tickSeries.rb).toBeUndefined();
    // 历史 bars 与账号/交易日无关，不得被分时清理连带删除。
    expect(market.bars["rb@1m"]).toEqual([]);
  });

  it("20:00–21:00（夜盘 21:00 开盘前）不清刚收盘的日盘段", () => {
    vi.setSystemTime(new Date(2026, 10, 18, 20, 30)); // 周三 20:30
    const market = useMarketStore();
    const closeTs = new Date(2026, 10, 18, 15, 0).getTime(); // 当日日盘收盘
    market.tickSeries = { rb: [{ ts: closeTs, price: 3032, avg: null }] };

    market.watchSymbol("rb");

    // 20:30 仍属当前交易日（21:00 夜盘开盘才切）：start=昨日 21:00，日盘收盘在窗口内。
    const day = currentTradingDay("rb");
    expect(day.start).toBe(new Date(2026, 10, 17, 21, 0).getTime());
    expect(day.base).toBe(new Date(2026, 10, 18).getTime());
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.rb?.[0].ts).toBe(closeTs);
  });

  it("21:00 夜盘开盘切到新交易日：旧日日盘段被清", () => {
    vi.setSystemTime(new Date(2026, 10, 18, 21, 0)); // 周三 21:00
    const market = useMarketStore();
    const closeTs = new Date(2026, 10, 18, 15, 0).getTime(); // 当日日盘收盘
    market.tickSeries = { rb: [{ ts: closeTs, price: 3032, avg: null }] };

    market.watchSymbol("rb");

    // 新交易日窗口从周三 21:00 起，周三 15:00 不在窗口内 → 丢弃。
    expect(currentTradingDay("rb").start).toBe(new Date(2026, 10, 18, 21, 0).getTime());
    expect(market.tickSeries.rb).toBeUndefined();
  });

  it("次日开盘后清上一交易日残留的日盘段", () => {
    vi.setSystemTime(new Date(2026, 10, 19, 9, 5)); // 周四日盘开盘
    const market = useMarketStore();
    const staleTs = new Date(2026, 10, 18, 15, 0).getTime(); // 周三日盘收盘
    market.tickSeries = { rb: [{ ts: staleTs, price: 3032, avg: null }] };

    market.watchSymbol("rb");

    // 周四交易日窗口从周三 21:00 起，周三 15:00 不在窗口内 → 丢弃。
    expect(market.tickSeries.rb).toBeUndefined();
  });

  it("同一交易日内重新激活保留 tickSeries（KeepAlive 返回不清分时）", () => {
    const market = useMarketStore();
    const { base } = currentTradingDay("rb");
    // 交易日 0 点落在 [start, end] 内（夜盘窗口从前一自然日 21:00 起）。
    market.tickSeries = { rb: [{ ts: base, price: 3032, avg: null }] };

    market.watchSymbol("rb");

    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("只更新目标品种，不重建整个 quotes/tickSeries 表", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb", "hc"]);
    const source = FakeEventSource.last!;

    emitBatch(source, [batchEntry({ symbol: "hc", last: "3300" })]);
    flushBulkTicks();
    const quotesRoot = market.quotes;
    const seriesRoot = market.tickSeries;
    const hcSeries = market.tickSeries.hc;
    const hcQuote = market.quotes.hc;

    emitBatch(source, [batchEntry({ symbol: "rb" })]);
    flushBulkTicks();

    // 根对象与未变化品种保持同引用：避免每帧全表浅拷贝。
    expect(market.quotes).toBe(quotesRoot);
    expect(market.tickSeries).toBe(seriesRoot);
    expect(market.tickSeries.hc).toBe(hcSeries);
    expect(market.quotes.hc).toBe(hcQuote);
    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("stopQuoteWatch({clearSeries:true}) 关闭连接并释放列表 tickSeries", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb", "hc"]);
    const source = FakeEventSource.last!;
    emitBatch(source, [batchEntry({ symbol: "rb" }), batchEntry({ symbol: "hc", last: "3300" })]);
    flushBulkTicks();
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.hc).toHaveLength(1);

    market.stopQuoteWatch({ clearSeries: true });

    expect(source.closed).toBe(true);
    expect(market.tickSeries).toEqual({});
    // 关闭后迟到帧不得重新写入（含待合并队列）
    emitBatch(source, [batchEntry({ symbol: "rb", last: "9999" })]);
    flushBulkTicks();
    expect(market.tickSeries).toEqual({});
  });

  it("stopQuoteWatch 默认只关连接、不清序列（供订阅重建复用）", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    emitBatch(FakeEventSource.last!, [batchEntry()]);
    flushBulkTicks();

    market.stopQuoteWatch();

    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("离开列表后保留 tickSeries，60s 空闲才释放（返回列表不重建 sparkline）", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb", "hc"]);
    const source = FakeEventSource.last!;
    emitBatch(source, [batchEntry({ symbol: "rb" }), batchEntry({ symbol: "hc", last: "3300" })]);
    flushBulkTicks();

    market.stopQuoteWatch();
    expect(market.tickSeries.rb).toHaveLength(1);

    // 空闲窗口内返回列表：重新订阅复用已积累的序列，不从头积累。
    vi.advanceTimersByTime(MARKET_LIST_CACHE_IDLE_MS - 1);
    market.watchQuotes(["rb", "hc"]);
    expect(market.tickSeries.rb).toHaveLength(1);
    market.stopQuoteWatch();

    // 再次离开后完整过期：列表品种序列释放。
    vi.advanceTimersByTime(MARKET_LIST_CACHE_IDLE_MS);
    expect(market.tickSeries.rb).toBeUndefined();
    expect(market.tickSeries.hc).toBeUndefined();
  });

  it("空闲清理释放 tickSeries 后，返回列表同内容首帧仍重新积累分时点", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    emitBatch(FakeEventSource.last!, [batchEntry()]);
    flushBulkTicks();
    expect(market.tickSeries.rb).toHaveLength(1);

    market.stopQuoteWatch();
    vi.advanceTimersByTime(MARKET_LIST_CACHE_IDLE_MS);
    expect(market.tickSeries.rb).toBeUndefined();

    // 返回列表：后端整批重发的内容与释放前相同，签名表必须已清，否则首帧被跳过。
    market.watchQuotes(["rb"]);
    emitBatch(FakeEventSource.last!, [batchEntry()]);
    flushBulkTicks();
    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("tickSeries 驻留品种数超过上限时淘汰旧序列", () => {
    const market = useMarketStore();
    const seed: Record<string, TickPoint[]> = {};
    const total = TICK_SERIES_SYMBOL_CAP + 5;
    for (let i = 0; i < total; i += 1) seed[`s${i}`] = [{ ts: 1, price: 3000, avg: null }];
    market.tickSeries = seed;

    market.watchQuotes(["rb"]);

    expect(Object.keys(market.tickSeries).length).toBeLessThanOrEqual(TICK_SERIES_SYMBOL_CAP);
    expect(market.tickSeries.s0).toBeUndefined();
  });

  it("stopQuoteWatch 关闭连接并丢弃迟到帧", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const source = FakeEventSource.last!;

    market.stopQuoteWatch();
    expect(source.closed).toBe(true);

    emitBatch(source, [batchEntry({ last: "9999" })]);
    flushBulkTicks();
    expect(market.quotes).toEqual({});
    expect(market.tickSeries).toEqual({});
  });

  it("切账号：关闭旧批量连接、清空行情并按新账号重建", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const first = FakeEventSource.last!;

    const tradeAccounts = useTradeAccountsStore();
    tradeAccounts.accounts = [{ ...ACCOUNT, id: 2 }];

    expect(first.closed).toBe(true);
    const second = FakeEventSource.last!;
    expect(second).not.toBe(first);
    expect(market.quotes).toEqual({});

    emitBatch(second, [batchEntry({ last: "3038" })]);
    flushBulkTicks();
    expect(market.quotes.rb?.last).toBe("3038");
  });

  it("切断后 subscribeStream 自动重连，重连后 batch 继续写入", async () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const first = FakeEventSource.last!;

    // 模拟 EventSource 进入 CLOSED：subscribeStream 会探测状态码并退避重连。
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({ ok: false, status: 503 }) as Response),
    );
    first.readyState = 2;
    first.onerror?.(new Event("error") as Event);
    await vi.advanceTimersByTimeAsync(1_000);

    const second = FakeEventSource.last!;
    expect(second).not.toBe(first);
    emitBatch(second, [batchEntry({ last: "3042" })]);
    flushBulkTicks();
    expect(market.quotes.rb?.last).toBe("3042");
  });

  it("详情页正在看的品种（_watchedSymbol）优先即时更新，不进入合并队列", () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    market.watchQuotes(["rb", "hc"]);
    const bulk = FakeEventSource.last!;

    emitBatch(bulk, [batchEntry({ symbol: "rb", last: "3036" })]);
    // 当前品种立刻可见（详情页/列表优先级），hc 仍等待合并窗口。
    expect(market.quotes.rb?.last).toBe("3036");
    emitBatch(bulk, [batchEntry({ symbol: "hc", last: "3300" })]);
    expect(market.quotes.hc).toBeUndefined();

    flushBulkTicks();
    expect(market.quotes.hc?.last).toBe("3300");
  });
});

describe("market store 详情页高频 burst 合并", () => {
  it("1000 条 tick：回调只入队，flush 后只应用最新一条（不阻塞主线程）", () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;
    const base = Date.parse("2026-11-13T09:59:00");
    for (let index = 0; index < 1000; index += 1) {
      emitRaw(
        source,
        "md.tick.rb",
        tick({
          ts: new Date(base + index * 100).toISOString(),
          last: String(3000 + index),
        }),
      );
    }

    // 同步阶段不得写 quotes/tickSeries：1000 次响应式写入/重渲染正是夜盘卡顿来源。
    expect(market.quotes.rb).toBeUndefined();
    expect(market.tickSeries.rb).toBeUndefined();
    expect(marketDiag().received).toBe(1000);
    expect(marketDiag().applied).toBe(0);

    market.flushRealtime();

    expect(market.quotes.rb?.last).toBe("3999");
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.rb?.[0].price).toBe(3999);
    expect(marketDiag().applied).toBe(1);
    expect(marketDiag().dropped).toBe(999);
    expect(marketDiag().lastFlushMs).toBeGreaterThanOrEqual(0);
  });

  it("1000 条 bar：同 key 只保留最新，final 不被后续 forming 覆盖", () => {
    const market = useMarketStore();
    market.bars = { "rb@1m": [barRow("2026-11-13T09:30:00", 3000)] };
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    for (let index = 0; index < 500; index += 1) {
      emitRaw(
        source,
        "md.bar.rb",
        barPayload({
          ts: "2026-11-13T09:31:00",
          close: String(3001 + (index % 7)),
        }),
      );
    }
    // 中间到达 final（定稿）
    emitRaw(
      source,
      "md.bar.rb",
      barPayload({ ts: "2026-11-13T09:31:00", close: "3100", final: true }),
    );
    // 后续同 ts forming（异常但必须防御）：不得把定稿末根改回 forming 值
    for (let index = 0; index < 499; index += 1) {
      emitRaw(
        source,
        "md.bar.rb",
        barPayload({ ts: "2026-11-13T09:31:00", close: "9999", final: false }),
      );
    }

    expect(market.bars["rb@1m"]).toHaveLength(1); // 尚未 flush
    expect(marketDiag().received).toBe(1000);

    market.flushRealtime();

    expect(market.bars["rb@1m"]).toHaveLength(2);
    expect(market.bars["rb@1m"][1].close).toBe(3100);
    expect(marketDiag().applied).toBe(1);
  });

  it("burst 中 final 之后进入下一根：final 与末根都要保留", () => {
    const market = useMarketStore();
    market.bars = { "rb@1m": [barRow("2026-11-13T09:30:00", 3000)] };
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    emitRaw(
      source,
      "md.bar.rb",
      barPayload({ ts: "2026-11-13T09:31:00", close: "3099", final: false }),
    );
    emitRaw(
      source,
      "md.bar.rb",
      barPayload({ ts: "2026-11-13T09:31:00", close: "3100", final: true }),
    );
    for (let index = 0; index < 500; index += 1) {
      emitRaw(
        source,
        "md.bar.rb",
        barPayload({
          ts: "2026-11-13T09:32:00",
          close: String(3200 + (index % 5)),
        }),
      );
    }

    market.flushRealtime();

    // 09:30（REST）+ 09:31（final）+ 09:32（末根）
    expect(market.bars["rb@1m"]).toHaveLength(3);
    expect(market.bars["rb@1m"][1].close).toBe(3100);
    expect(market.bars["rb@1m"][2].close).toBe(3204);
    expect(marketDiag().applied).toBe(2);
  });

  it("同一窗口连续两根 final：预算超限全部 defer，下一轮两根都应用", () => {
    const market = useMarketStore();
    market.bars = { "rb@1m": [barRow("2026-11-13T09:30:00", 3000)] };
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    emitRaw(
      source,
      "md.bar.rb",
      barPayload({ ts: "2026-11-13T09:31:00", close: "3101", final: true }),
    );
    emitRaw(
      source,
      "md.bar.rb",
      barPayload({ ts: "2026-11-13T09:32:00", close: "3102", final: true }),
    );

    // 首轮 flush：startedAt=1000，之后 Date.now 直接跳到 +100ms → 所有 bar job 超预算。
    const now = vi.spyOn(Date, "now").mockReturnValueOnce(1_000).mockReturnValue(1_100);
    try {
      market.flushRealtime();
    } finally {
      now.mockRestore();
    }

    // 定稿帧不得因预算被丢：两根都留在队列，等下一帧。
    expect(market.bars["rb@1m"]).toHaveLength(1);

    market.flushRealtime();

    expect(market.bars["rb@1m"].map((row) => row.close)).toEqual([3000, 3101, 3102]);
  });

  it("100ms 兜底定时器自动 flush（后台标签页 rAF 不触发）", () => {
    vi.useFakeTimers();
    try {
      const market = useMarketStore();
      market.watchSymbol("rb");
      const source = FakeEventSource.last!;
      emitRaw(source, "md.tick.rb", tick({ last: "3040" }));
      expect(market.quotes.rb).toBeUndefined();

      vi.advanceTimersByTime(REALTIME_FLUSH_FALLBACK_MS);

      expect(market.quotes.rb?.last).toBe("3040");
      expect(market.tickSeries.rb).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("非当前周期且非分时的 md.bar 帧直接丢弃，不触发 bars 写入", () => {
    const market = useMarketStore();
    market.bars = {
      "rb@1m": [barRow("2026-11-13T09:30:00", 3000)],
      "rb@3m": [barRow("2026-11-13T09:30:00", 3000)],
    };
    market.watchSymbol("rb", ["1m", "5m", "day"]);
    const source = FakeEventSource.last!;
    const before = market.bars["rb@3m"];

    emitChannel(
      source,
      "md.bar.rb",
      barPayload({ interval_minutes: 3, ts: "2026-11-13T09:33:00", close: "9" }),
    );

    expect(market.bars["rb@3m"]).toBe(before);
    expect(marketDiag().received).toBe(1);
    expect(marketDiag().droppedInterval).toBe(1);
  });

  it("切周期只更新白名单，不重建 SSE；旧周期待处理帧被丢弃", () => {
    const market = useMarketStore();
    market.bars = {
      "rb@1m": [barRow("2026-11-13T09:30:00", 3000)],
      "rb@3m": [barRow("2026-11-13T09:30:00", 3000)],
    };
    market.watchSymbol("rb", ["1m", "3m"]);
    const source = FakeEventSource.last!;

    emitRaw(
      source,
      "md.bar.rb",
      barPayload({ interval_minutes: 3, ts: "2026-11-13T09:33:00", close: "3009" }),
    );
    market.setWatchIntervals(["1m"]);

    expect(FakeEventSource.last).toBe(source); // SSE 未重建
    market.flushRealtime();
    expect(market.bars["rb@3m"]).toHaveLength(1);

    emitChannel(
      source,
      "md.bar.rb",
      barPayload({ interval_minutes: 3, ts: "2026-11-13T09:36:00", close: "3010" }),
    );
    expect(market.bars["rb@3m"]).toHaveLength(1);
    expect(marketDiag().droppedInterval).toBeGreaterThanOrEqual(2);
  });

  it("stopWatch 丢弃未 flush 的入队帧（离页/切品种后不得写回）", () => {
    const market = useMarketStore();
    market.watchSymbol("rb");
    const source = FakeEventSource.last!;

    emitRaw(source, "md.tick.rb", tick({ last: "9999" }));
    market.stopWatch();
    market.flushRealtime();

    expect(market.quotes).toEqual({});
    expect(market.tickSeries).toEqual({});
  });
});

describe("market store 详情页兜底轮询节奏", () => {
  afterEach(() => vi.useRealTimers());

  it("closed：兜底轮询 10s→30s", async () => {
    vi.useFakeTimers();
    const market = useMarketStore();
    market.quotes = { rb: quote("3032", { quality: "closed", live: false }) };
    const fetchMock = vi.fn(async () => response(quote("3032", { quality: "closed", live: false })));
    vi.stubGlobal("fetch", fetchMock);

    market.watchSymbol("rb");
    expect(fetchMock).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetchMock).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(20_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // 收盘状态未变：下一轮仍保持 30s。
    await vi.advanceTimersByTimeAsync(29_999);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("unavailable：保持 5s 短恢复间隔，尽快感知行情恢复", async () => {
    vi.useFakeTimers();
    const market = useMarketStore();
    market.quotes = { rb: quote("3032", { quality: "unavailable", live: false }) };
    const fetchMock = vi.fn(async () =>
      response(quote("3032", { quality: "unavailable", live: false })),
    );
    vi.stubGlobal("fetch", fetchMock);

    market.watchSymbol("rb");
    await vi.advanceTimersByTimeAsync(4_999);
    expect(fetchMock).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // 仍无行情：下一轮继续 5s，而不是降到 30s。
    await vi.advanceTimersByTimeAsync(5_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("可执行质量：恢复 10s 常规节奏", async () => {
    vi.useFakeTimers();
    const market = useMarketStore();
    market.quotes = { rb: quote("3032") };
    const fetchMock = vi.fn(async () => response(quote("3032")));
    vi.stubGlobal("fetch", fetchMock);

    market.watchSymbol("rb");
    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("closed 快照恢复可执行后，下一轮自动回到 10s", async () => {
    vi.useFakeTimers();
    const market = useMarketStore();
    market.quotes = { rb: quote("3032", { quality: "closed", live: false }) };
    const fetchMock = vi.fn(async () =>
      response(quote("3040", { ts: "2026-11-13T10:00:05", quality: "executable" })),
    );
    vi.stubGlobal("fetch", fetchMock);

    market.watchSymbol("rb");
    await vi.advanceTimersByTimeAsync(30_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(market.quotes.rb?.quality).toBe("executable");

    // 恢复后下一轮间隔为 10s（不再是 30s）。
    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("market store 历史 K 线分页（before/has_more）", () => {
  const earlyPage = () => [
    barRow("2026-11-13T09:28:00", 2998),
    barRow("2026-11-13T09:29:00", 2999),
    // 与现有首根重叠：开区间契约下不应出现，保守过滤且不得覆盖现有行。
    barRow("2026-11-13T09:30:00", 9999),
  ];

  it("loadOlderBars 前置更早页、过滤重叠、记录 has_more；耗尽后不再请求", async () => {
    const market = useMarketStore();
    market.bars = {
      "rb@1m": [barRow("2026-11-13T09:30:00", 3000), barRow("2026-11-13T09:31:00", 3001)],
    };
    const calls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      calls.push(String(input));
      return response({
        symbol: "rb",
        interval: "1m",
        source: "tq",
        bars: earlyPage(),
        has_more: false,
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    const result = await market.loadOlderBars("rb", "1m", "2026-11-13T09:30:00", 2000);

    expect(calls).toHaveLength(1);
    expect(calls[0]).toContain("before=2026-11-13T09%3A30%3A00");
    expect(result?.bars.map((row) => row.ts)).toEqual([
      "2026-11-13T09:28:00",
      "2026-11-13T09:29:00",
    ]);
    expect(result?.has_more).toBe(false);
    const stored = market.bars["rb@1m"];
    expect(stored.map((row) => row.ts)).toEqual([
      "2026-11-13T09:28:00",
      "2026-11-13T09:29:00",
      "2026-11-13T09:30:00",
      "2026-11-13T09:31:00",
    ]);
    // 重叠行保留 store 现有对象（SSE 已更新值），不被旧 REST 覆盖。
    expect(stored[2].close).toBe(3000);

    // has_more=false：再次滚动不再发请求。
    const again = await market.loadOlderBars("rb", "1m", "2026-11-13T09:28:00", 2000);
    expect(again?.bars).toEqual([]);
    expect(again?.has_more).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("同 key 并发只发一次请求，第二个调用返回 null", async () => {
    const market = useMarketStore();
    market.bars = { "rb@1m": [barRow("2026-11-13T09:30:00", 3000)] };
    let resolveBars!: (value: Response) => void;
    const fetchMock = vi.fn(
      () => new Promise<Response>((resolve) => (resolveBars = resolve)),
    );
    vi.stubGlobal("fetch", fetchMock);

    const first = market.loadOlderBars("rb", "1m", "2026-11-13T09:30:00", 2000);
    const second = market.loadOlderBars("rb", "1m", "2026-11-13T09:30:00", 2000);
    expect(await second).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    resolveBars(
      response({
        symbol: "rb",
        interval: "1m",
        source: "tq",
        bars: [barRow("2026-11-13T09:29:00", 2999)],
        has_more: true,
      }),
    );
    await expect(first).resolves.toMatchObject({ has_more: true });
    expect(market.bars["rb@1m"]).toHaveLength(2);
  });

  it("releaseSymbol 后在途旧响应不得写回", async () => {
    const market = useMarketStore();
    market.bars = { "rb@1m": [barRow("2026-11-13T09:30:00", 3000)] };
    let resolveBars!: (value: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>((resolve) => (resolveBars = resolve))),
    );

    const pending = market.loadOlderBars("rb", "1m", "2026-11-13T09:30:00", 2000);
    market.releaseSymbol("rb");
    resolveBars(
      response({
        symbol: "rb",
        interval: "1m",
        source: "tq",
        bars: [barRow("2026-11-13T09:29:00", 2999)],
        has_more: true,
      }),
    );

    expect(await pending).toBeNull();
    expect(market.bars["rb@1m"]).toBeUndefined();
  });

  it("loadBars 尾部重载保留已向前加载的更早历史", async () => {
    const market = useMarketStore();
    market.bars = {
      "rb@1m": [
        barRow("2026-11-13T09:20:00", 2990),
        barRow("2026-11-13T09:25:00", 2995),
        barRow("2026-11-13T09:30:00", 3000),
      ],
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        response({
          symbol: "rb",
          interval: "1m",
          source: "tq",
          bars: [barRow("2026-11-13T09:30:00", 3000), barRow("2026-11-13T09:31:00", 3001)],
          has_more: true,
        }),
      ),
    );

    await market.loadBars("rb", "1m");

    expect(market.bars["rb@1m"].map((row) => row.ts)).toEqual([
      "2026-11-13T09:20:00",
      "2026-11-13T09:25:00",
      "2026-11-13T09:30:00",
      "2026-11-13T09:31:00",
    ]);
  });
});

describe("market store 历史分页循环（多页直到最早）", () => {
  it("按 before 连续向前加载到最早：有序、无重复、has_more 最终 false", async () => {
    const market = useMarketStore();
    const all = Array.from({ length: 8 }, (_, index) =>
      barRow(`2026-11-13T09:${String(25 + index).padStart(2, "0")}:00`, 3000 + index),
    );
    // 首屏只加载尾部 2 根（模拟 loadBars 的 20k 尾部窗口）。
    market.bars = { "rb@1m": all.slice(-2) };
    const pageSize = 2;
    const calls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url);
      const encoded = url.split("before=")[1] ?? "";
      const before = decodeURIComponent(encoded);
      const older = all.filter((row) => Date.parse(row.ts) < Date.parse(before));
      const page = older.slice(-pageSize);
      return response({
        symbol: "rb",
        interval: "1m",
        source: "tq",
        bars: page,
        has_more: older.length > pageSize,
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    for (let round = 0; round < 5; round += 1) {
      const first = market.bars["rb@1m"][0].ts;
      const result = await market.loadOlderBars("rb", "1m", first, pageSize);
      if (!result || result.has_more === false) break;
    }

    expect(calls).toHaveLength(3);
    expect(market.bars["rb@1m"].map((row) => row.ts)).toEqual(all.map((row) => row.ts));
    expect(new Set(market.bars["rb@1m"].map((row) => row.ts)).size).toBe(all.length);
    // 已到最早：再次调用直接用缓存的 has_more=false，不再发请求。
    const exhausted = await market.loadOlderBars(
      "rb",
      "1m",
      market.bars["rb@1m"][0].ts,
      pageSize,
    );
    expect(exhausted?.has_more).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
});
