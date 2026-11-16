/** market store 单测：账号切换清空行情快照/分时 + 在途响应/SSE 帧隔离（F80）。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { useAuthStore } from "../src/stores/auth";
import { useMarketStore } from "../src/stores/market";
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

function emit(source: FakeEventSource, payload: Record<string, unknown>): void {
  source.onmessage?.({
    data: JSON.stringify({ channel: "md.tick.rb", payload }),
  } as MessageEvent);
}

function emitChannel(
  source: FakeEventSource,
  channel: string,
  payload: Record<string, unknown>,
): void {
  source.onmessage?.({ data: JSON.stringify({ channel, payload }) } as MessageEvent);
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
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const source = FakeEventSource.last!;
    emitChannel(source, "md.tick.rb", tick({ ts: "2026-11-13T09:59:55", last: "3035" }));

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => response({ quotes: { rb: quote("3031") } })),
    );
    await market.loadQuotes(["rb"]);

    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.quotes.rb?.ts).toBe("2026-11-13T09:59:55");
    expect(market.tickSeries.rb).toHaveLength(1);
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

  it("盘中（非 closed）异源仍按 F80 整块切换", () => {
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

  it("页面全部周期（含 30m）都由 md.bar 增量更新", () => {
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
    market.watchSymbol("rb");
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

describe("market store 列表批量 tick", () => {
  it("按后端单连接 20 频道上限分块（86 品种 → 5 条连接）", () => {
    const market = useMarketStore();
    const symbols = Array.from({ length: 86 }, (_, i) => `s${i}`);
    market.watchQuotes(symbols);

    expect(FakeEventSource.instances).toHaveLength(5);
    for (const source of FakeEventSource.instances) {
      const raw = source.url.split("channels=")[1] ?? "";
      const channels = decodeURIComponent(raw).split(",");
      expect(channels.length).toBeGreaterThan(0);
      expect(channels.length).toBeLessThanOrEqual(20);
    }
  });

  it("批量 tick 更新对应品种 quotes/tickSeries，其他账号帧丢弃", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb", "hc"]);
    expect(FakeEventSource.instances).toHaveLength(1);
    const source = FakeEventSource.last!;

    emitChannel(source, "md.tick.hc", tick({ symbol: "hc", last: "3300", account_id: 1 }));
    expect(market.quotes.hc?.last).toBe("3300");
    expect(market.tickSeries.hc).toHaveLength(1);

    // 其他账号的 tick 不得写入
    emitChannel(source, "md.tick.rb", tick({ account_id: 2, last: "9999" }));
    expect(market.quotes.rb).toBeUndefined();
    expect(market.tickSeries.rb).toBeUndefined();
  });

  it("批量订阅同样限制每品种点数上限", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const source = FakeEventSource.last!;
    const base = Date.parse("2026-11-13T09:00:00");
    for (let i = 0; i < 620; i += 1) {
      emitChannel(
        source,
        "md.tick.rb",
        tick({ ts: new Date(base + i * 1000).toISOString(), last: String(3000 + i) }),
      );
    }
    expect(market.tickSeries.rb).toHaveLength(600);
  });

  it("批量 tick 只更新目标品种，不重建整个 quotes/tickSeries 表", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb", "hc"]);
    const source = FakeEventSource.last!;

    emitChannel(source, "md.tick.hc", tick({ symbol: "hc", last: "3300" }));
    const quotesRoot = market.quotes;
    const seriesRoot = market.tickSeries;
    const hcSeries = market.tickSeries.hc;
    const hcQuote = market.quotes.hc;

    emitChannel(source, "md.tick.rb", tick({ last: "3035" }));

    // 根对象与未变化品种保持同引用：避免每 tick 全表浅拷贝。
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
    emitChannel(source, "md.tick.rb", tick());
    emitChannel(source, "md.tick.hc", tick({ symbol: "hc", last: "3300" }));
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.hc).toHaveLength(1);

    market.stopQuoteWatch({ clearSeries: true });

    expect(source.closed).toBe(true);
    expect(market.tickSeries).toEqual({});
    // 关闭后迟到帧不得重新写入
    emitChannel(source, "md.tick.rb", tick({ last: "9999" }));
    expect(market.tickSeries).toEqual({});
  });

  it("stopQuoteWatch 默认只关连接、不清序列（供订阅重建复用）", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    emitChannel(FakeEventSource.last!, "md.tick.rb", tick());

    market.stopQuoteWatch();

    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("stopQuoteWatch 关闭全部连接并丢弃迟到帧", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const source = FakeEventSource.last!;

    market.stopQuoteWatch();
    expect(source.closed).toBe(true);

    emitChannel(source, "md.tick.rb", tick({ last: "9999" }));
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

    emitChannel(second, "md.tick.rb", tick({ account_id: 2, last: "3038" }));
    expect(market.quotes.rb?.last).toBe("3038");
  });
});
