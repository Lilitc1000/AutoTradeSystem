/** 列表 batch 解析 Worker 的主线程协议：Worker 路径、fallback、超时/错误不丢行情、
 *  切账号/停止订阅不残留。Worker 解析核心由 tests/quote_batch_worker.spec.ts 覆盖；
 *  这里用替身 Worker 验证消息流与生命周期。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import {
  BULK_TICK_FLUSH_MS,
  QUOTE_WORKER_TIMEOUT_MS,
  useMarketStore,
} from "../src/stores/market";
import { useAuthStore } from "../src/stores/auth";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import type { TradeAccountView } from "../src/api/accounts";
import {
  createQuoteBatchParser,
  type QuoteBatchWorkerFrameRequest,
  type QuoteBatchWorkerFrameResponse,
} from "../src/workers/quoteBatch.worker";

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

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  readyState = 0;
  closed = false;
  constructor(public url = "") {
    FakeEventSource.instances.push(this);
  }
  close(): void {
    this.closed = true;
    this.readyState = 2;
  }
}

class FakeWorker {
  static instances: FakeWorker[] = [];
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  terminated = false;
  posted: QuoteBatchWorkerFrameRequest[] = [];
  constructor(
    public url: URL | string,
    public options?: WorkerOptions,
  ) {
    FakeWorker.instances.push(this);
  }
  postMessage(message: QuoteBatchWorkerFrameRequest): void {
    if (this.terminated) throw new Error("worker terminated");
    this.posted.push(message);
  }
  terminate(): void {
    this.terminated = true;
  }
  reply(data: QuoteBatchWorkerFrameResponse): void {
    this.onmessage?.({ data } as MessageEvent);
  }
  fail(): void {
    this.onerror?.(new Event("error"));
  }
}

function entry(symbol: string, overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    symbol,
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

function batchRaw(entries: Array<Record<string, unknown>>): string {
  return JSON.stringify({
    channel: "md.quotes.batch",
    payload: {
      type: "quotes.batch",
      source: "tq",
      count: entries.length,
      ts: "2026-11-13T09:59:55",
      quotes: Object.fromEntries(entries.map((item) => [String(item.symbol), item])),
    },
  });
}

function emit(source: FakeEventSource, data: string): void {
  source.onmessage?.({ data } as MessageEvent);
}

function seedAccount(account: TradeAccountView | null): void {
  const tradeAccounts = useTradeAccountsStore();
  tradeAccounts.accounts = account ? [account] : [];
  tradeAccounts.loaded = true;
  tradeAccounts.error = null;
}

beforeEach(() => {
  setActivePinia(createPinia());
  useAuthStore().user = { id: 1, username: "e2e", role: "admin" };
  seedAccount(ACCOUNT);
  FakeEventSource.instances = [];
  FakeWorker.instances = [];
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal("Worker", FakeWorker);
  vi.useFakeTimers();
});

afterEach(() => {
  const market = useMarketStore();
  market.stopWatch();
  market.stopQuoteWatch();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("market store batch Worker", () => {
  it("有 Worker：SSE 原始帧只 postMessage，compact frame 回来后主线程才写 store", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb", "hc"]);
    const worker = FakeWorker.instances.at(-1)!;
    const source = FakeEventSource.instances.at(-1)!;

    emit(source, batchRaw([entry("rb"), entry("hc", { last: "3300" })]));
    expect(worker.posted).toHaveLength(1);
    expect(market.quotes).toEqual({});

    const parser = createQuoteBatchParser();
    worker.reply(parser.parse(worker.posted[0]));
    vi.advanceTimersByTime(BULK_TICK_FLUSH_MS);

    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.quotes.hc?.last).toBe("3300");
    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("Worker 不可用/初始化失败：主线程解析（行情照常写入）", () => {
    class ThrowingWorker {
      constructor() {
        throw new Error("no worker");
      }
    }
    vi.stubGlobal("Worker", ThrowingWorker);
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const source = FakeEventSource.instances.at(-1)!;

    emit(source, batchRaw([entry("rb")]));
    vi.advanceTimersByTime(BULK_TICK_FLUSH_MS);

    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("Worker 超时：终止 Worker 并回退主线程解析，本帧不丢", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const worker = FakeWorker.instances.at(-1)!;
    const source = FakeEventSource.instances.at(-1)!;

    emit(source, batchRaw([entry("rb")]));
    expect(worker.posted).toHaveLength(1);
    expect(market.quotes).toEqual({});

    vi.advanceTimersByTime(QUOTE_WORKER_TIMEOUT_MS);
    expect(worker.terminated).toBe(true);
    vi.advanceTimersByTime(BULK_TICK_FLUSH_MS);

    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("Worker error：在途帧按到达顺序回退主线程，行情不丢、不重复", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const worker = FakeWorker.instances.at(-1)!;
    const source = FakeEventSource.instances.at(-1)!;

    emit(source, batchRaw([entry("rb", { ts: "2026-11-13T09:59:55", last: "3035" })]));
    emit(source, batchRaw([entry("rb", { ts: "2026-11-13T09:59:56", last: "3036" })]));
    expect(worker.posted).toHaveLength(2);

    worker.fail();
    vi.advanceTimersByTime(BULK_TICK_FLUSH_MS);

    // 两帧同属一个交易分钟：都应用后只保留最后一个分时点。
    expect(market.quotes.rb?.last).toBe("3036");
    expect(market.tickSeries.rb).toHaveLength(1);
    expect(market.tickSeries.rb?.[0].price).toBe(3036);
  });

  it("Worker 超时 fallback：详情品种同内容整批重发不重复追加分时点", () => {
    const market = useMarketStore();
    // 详情页正在看 rb：batch 中该品种走即时 `_applyTick` 分支。
    market.watchSymbol("rb");
    market.watchQuotes(["rb"]);
    const worker = FakeWorker.instances.at(-1)!;
    const source = FakeEventSource.instances.at(-1)!;
    const parser = createQuoteBatchParser();

    emit(source, batchRaw([entry("rb")]));
    worker.reply(parser.parse(worker.posted[0]));
    expect(market.tickSeries.rb).toHaveLength(1);

    // 后端同内容整批重发；Worker 未回 → 超时 fallback 主线程解析整批（未过滤）。
    emit(source, batchRaw([entry("rb")]));
    vi.advanceTimersByTime(QUOTE_WORKER_TIMEOUT_MS);

    expect(worker.terminated).toBe(true);
    expect(market.quotes.rb?.last).toBe("3035");
    expect(market.tickSeries.rb).toHaveLength(1);
  });

  it("stopQuoteWatch：terminate Worker、丢弃在途帧，迟到响应不写行情", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const worker = FakeWorker.instances.at(-1)!;
    const source = FakeEventSource.instances.at(-1)!;
    emit(source, batchRaw([entry("rb")]));

    market.stopQuoteWatch();
    expect(worker.terminated).toBe(true);

    // 迟到 compact frame（真实 Worker 在 terminate 后不会回调；双保险断言）。
    worker.reply({
      type: "frame",
      id: worker.posted[0].id,
      quotes: { rb: entry("rb") as never },
      keys: {},
    });
    vi.advanceTimersByTime(BULK_TICK_FLUSH_MS);

    expect(market.quotes).toEqual({});
    expect(market.tickSeries).toEqual({});
  });

  it("切账号：旧 Worker 终止、新订阅新 Worker；旧响应不得写入新账号", () => {
    const market = useMarketStore();
    market.watchQuotes(["rb"]);
    const first = FakeWorker.instances.at(-1)!;
    const firstSource = FakeEventSource.instances.at(-1)!;
    emit(firstSource, batchRaw([entry("rb")]));
    const staleRequest = first.posted[0];

    seedAccount({ ...ACCOUNT, id: 2 } as TradeAccountView);

    expect(first.terminated).toBe(true);
    const second = FakeWorker.instances.at(-1)!;
    expect(second).not.toBe(first);
    expect(second.terminated).toBe(false);
    expect(market.quotes).toEqual({});

    // 旧 Worker 的迟到 compact frame 不写新账号。
    first.reply({
      type: "frame",
      id: staleRequest.id,
      quotes: { rb: entry("rb", { last: "1111" }) as never },
      keys: { rb: "old" },
    });
    vi.advanceTimersByTime(BULK_TICK_FLUSH_MS);
    expect(market.quotes).toEqual({});

    // 新订阅 Worker 正常写新账号行情。
    const secondSource = FakeEventSource.instances.at(-1)!;
    emit(secondSource, batchRaw([entry("rb", { last: "3038" })]));
    const parser = createQuoteBatchParser();
    second.reply(parser.parse(second.posted[0]));
    vi.advanceTimersByTime(BULK_TICK_FLUSH_MS);
    expect(market.quotes.rb?.last).toBe("3038");
  });
});
