/** 行情列表卡片/走势引用缓存：未变化品种复用同一对象（v-memo / SVG path 不重算）。 */

import { describe, expect, it } from "vitest";
import type { InstrumentItem, QuoteSnapshot } from "../src/api/market";
import {
  buildMarketCards,
  buildSparkMap,
  clearMarketListCaches,
  createMarketListCaches,
  pruneMarketListCaches,
  type SparkTick,
} from "../src/lib/market_list_cache";
import { currentTradingDay } from "../src/lib/trading_sessions";
import { localIso } from "../src/lib/list_sparkline";

/** 当前交易日内的时刻：today_ts 只收当前交易日窗口内的点（跨日后旧历史被丢弃）。 */
function tradingTs(hour: number, minute: number, symbol = "rb"): string {
  const day = currentTradingDay(symbol);
  const date = new Date(day.base);
  date.setHours(hour, minute, 0, 0);
  return localIso(date.getTime());
}

function instrument(symbol: string, overrides: Partial<InstrumentItem> = {}): InstrumentItem {
  return {
    symbol,
    name: symbol.toUpperCase(),
    exchange: "SHFE",
    multiplier: "10",
    tick_size: "1",
    last_close: 3000,
    prev_close: 3000,
    change_pct: 0,
    today_closes: [3000, 3002],
    today_ts: [tradingTs(9, 0), tradingTs(9, 5)],
    has_minute: true,
    ...overrides,
  };
}

function quote(symbol: string, last: string): QuoteSnapshot {
  return {
    symbol,
    ts: new Date().toISOString(),
    last,
    pre_settlement: "3000",
    change_pct: 0.5,
    source: "ctp",
    quality: "executable",
    environment: "LIVE",
    live: true,
  };
}

const TICK: SparkTick = { ts: Date.parse(tradingTs(9, 6)), price: 2990 };

describe("buildSparkMap", () => {
  it("输入引用未变时复用同一 sparkline 对象（空序列也共用常量）", () => {
    const caches = createMarketListCaches();
    const rb = instrument("rb");
    const hc = instrument("hc");

    const first = buildSparkMap([rb, hc], {}, caches);
    const second = buildSparkMap([rb, hc], {}, caches);

    expect(second.rb).toBe(first.rb);
    expect(second.hc).toBe(first.hc);
    // 无 tick 时维持历史序列，不因缓存丢失而回退成空。
    expect(second.rb.values).toEqual([3000, 3002]);
  });

  it("只有一个品种新增 tick：仅该品种重建，其他品种引用不变", () => {
    const caches = createMarketListCaches();
    const rb = instrument("rb");
    const hc = instrument("hc");
    const before = buildSparkMap([rb, hc], {}, caches);
    const hcBefore = before.hc;

    const after = buildSparkMap([rb, hc], { rb: [TICK] }, caches);

    expect(after.rb).not.toBe(before.rb);
    expect(after.rb.values).toEqual([3000, 3002, 2990]);
    expect(after.hc).toBe(hcBefore);
  });

  it("tick 数组引用未变但内部增长时（原地 push）不会漏更新", () => {
    const caches = createMarketListCaches();
    const rb = instrument("rb");
    const ticks: SparkTick[] = [TICK];
    const before = buildSparkMap([rb], { rb: ticks }, caches);

    // store 原地 push：引用相同、长度/末点变化 → 必须重建。
    ticks.push({ ts: Date.parse(tradingTs(9, 7)), price: 2995 });
    const after = buildSparkMap([rb], { rb: ticks }, caches);

    expect(after.rb).not.toBe(before.rb);
    expect(after.rb.values).toEqual([3000, 3002, 2990, 2995]);
  });
});

describe("buildMarketCards", () => {
  it("快照与走势都未变的品种复用同一卡片模型", () => {
    const caches = createMarketListCaches();
    const rb = instrument("rb");
    const quotes = { rb: quote("rb", "3010") };
    const sparks = buildSparkMap([rb], {}, caches);

    const first = buildMarketCards([rb], quotes, sparks, caches);
    const second = buildMarketCards([rb], quotes, sparks, caches);

    expect(second[0]).toBe(first[0]);
    expect(second[0].last).toBe(3010);
    expect(second[0].up).toBe(true);
  });

  it("逐项引用全都未变时返回同一数组（下游 filtered/groups 不连锁重算）", () => {
    const caches = createMarketListCaches();
    const rb = instrument("rb");
    const hc = instrument("hc");
    const quotes = { rb: quote("rb", "3010"), hc: quote("hc", "3300") };

    const first = buildMarketCards([rb, hc], quotes, buildSparkMap([rb, hc], {}, caches), caches);
    // 走势按 1s 刷新会传新的 sparkData 对象，但缓存命中的值引用不变 → 卡片数组复用。
    const second = buildMarketCards(
      [rb, hc],
      quotes,
      buildSparkMap([rb, hc], {}, caches),
      caches,
    );
    expect(second).toBe(first);

    // 只有 rb 价格变化：返回新数组，未变化的 hc 卡片引用仍保留。
    const third = buildMarketCards(
      [rb, hc],
      { ...quotes, rb: quote("rb", "3020") },
      buildSparkMap([rb, hc], {}, caches),
      caches,
    );
    expect(third).not.toBe(first);
    expect(third[0]).not.toBe(first[0]);
    expect(third[1]).toBe(first[1]);
  });

  it("只有价格变化的品种重建卡片；走势更新同样按品种隔离", () => {
    const caches = createMarketListCaches();
    const rb = instrument("rb");
    const hc = instrument("hc");
    const quotes = { rb: quote("rb", "3010"), hc: quote("hc", "3300") };
    const first = buildMarketCards(
      [rb, hc],
      quotes,
      buildSparkMap([rb, hc], {}, caches),
      caches,
    );

    const nextQuotes = { ...quotes, rb: quote("rb", "3050") };
    const second = buildMarketCards(
      [rb, hc],
      nextQuotes,
      buildSparkMap([rb, hc], {}, caches),
      caches,
    );

    expect(second[0]).not.toBe(first[0]);
    expect(second[0].last).toBe(3050);
    expect(second[1]).toBe(first[1]);

    // 只有 hc 的走势变化：rb 卡片继续复用，hc 重建。
    const sparks = buildSparkMap([rb, hc], { hc: [TICK] }, caches);
    const third = buildMarketCards([rb, hc], nextQuotes, sparks, caches);
    expect(third[0]).toBe(second[0]);
    expect(third[1]).not.toBe(second[1]);
  });
});

describe("缓存释放", () => {
  it("prune 只清掉已下线品种", () => {
    const caches = createMarketListCaches();
    const rb = instrument("rb");
    const hc = instrument("hc");
    buildSparkMap([rb, hc], {}, caches);
    buildMarketCards([rb, hc], {}, buildSparkMap([rb, hc], {}, caches), caches);

    pruneMarketListCaches(caches, ["rb"]);

    expect([...caches.cards.keys()]).toEqual(["rb"]);
    expect([...caches.sparks.keys()]).toEqual(["rb"]);
  });

  it("clear 释放全部缓存（空闲超时）", () => {
    const caches = createMarketListCaches();
    const rb = instrument("rb");
    buildMarketCards([rb], { rb: quote("rb", "3010") }, buildSparkMap([rb], {}, caches), caches);

    clearMarketListCaches(caches);

    expect(caches.cards.size).toBe(0);
    expect(caches.sparks.size).toBe(0);
  });
});
