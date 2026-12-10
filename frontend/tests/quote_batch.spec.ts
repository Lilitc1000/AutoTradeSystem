/** md.quotes.batch 帧解析与内容去重（列表页单频道批量行情）。 */

import { describe, expect, it } from "vitest";
import {
  parseQuoteBatch,
  quoteContentKey,
  QUOTE_BATCH_CHANNEL,
} from "../src/lib/quote_batch";

function entry(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    symbol: "rb",
    ts: "2026-11-18T09:30:00",
    last: "3510",
    pre_settlement: "3500",
    change: 10,
    change_pct: 0.29,
    avg: "3506",
    volume: "1000",
    bid1: "3509",
    ask1: "3511",
    source: "tq",
    quality: "display_only",
    available: true,
    executable: false,
    live: true,
    ...overrides,
  };
}

function frame(quotes: Record<string, unknown>, overrides: Record<string, unknown> = {}) {
  return {
    type: "quotes.batch",
    source: "tq",
    count: Object.keys(quotes).length,
    ts: "2026-11-18T09:30:00",
    quotes,
    ...overrides,
  };
}

describe("parseQuoteBatch", () => {
  it("频道常量与后端契约一致", () => {
    expect(QUOTE_BATCH_CHANNEL).toBe("md.quotes.batch");
  });

  it("解析全品种 quotes，保留 source/quality/live 一等字段", () => {
    const parsed = parseQuoteBatch(
      frame({ rb: entry(), hc: entry({ symbol: "hc", last: "3300" }) }),
      ["rb", "hc"],
    );
    expect(parsed).not.toBeNull();
    expect(parsed!.source).toBe("tq");
    expect(Object.keys(parsed!.quotes).sort()).toEqual(["hc", "rb"]);
    expect(parsed!.quotes.rb.source).toBe("tq");
    expect(parsed!.quotes.rb.quality).toBe("display_only");
    expect(parsed!.quotes.rb.live).toBe(true);
    expect(parsed!.quotes.hc.last).toBe("3300");
  });

  it("closed（已收盘）保留最近价与同源涨跌幅，仅 live=false", () => {
    const parsed = parseQuoteBatch(
      frame({ rb: entry({ quality: "closed", live: false }) }),
      ["rb"],
    );
    const quote = parsed!.quotes.rb;
    expect(quote.quality).toBe("closed");
    expect(quote.last).toBe("3510");
    expect(quote.change_pct).toBe(0.29);
    expect(quote.live).toBe(false);
  });

  it("unavailable 占位仍保留品种（列表集合稳定，价格由展示层显示 --）", () => {
    const parsed = parseQuoteBatch(
      frame(
        { rb: entry(), hc: entry({ symbol: "hc", last: "", quality: "unavailable", available: false }) },
        { count: 2 },
      ),
      ["rb", "hc"],
    );
    expect(parsed!.quotes.hc.quality).toBe("unavailable");
    expect(Object.keys(parsed!.quotes)).toHaveLength(2);
  });

  it("只保留当前订阅品种（迟到/串线帧不污染其他品种）", () => {
    const parsed = parseQuoteBatch(
      frame({ rb: entry(), zz: entry({ symbol: "zz" }) }),
      ["rb"],
    );
    expect(Object.keys(parsed!.quotes)).toEqual(["rb"]);
  });

  it("entry 缺 symbol 时用字典 key 补齐；非对象条目直接跳过", () => {
    const parsed = parseQuoteBatch(
      frame({ rb: { ...entry(), symbol: undefined }, bad: "not-a-quote" }),
      ["rb", "bad"],
    );
    expect(parsed!.quotes.rb.symbol).toBe("rb");
    expect(parsed!.quotes.bad).toBeUndefined();
  });

  it("坏帧/非 batch 类型返回 null", () => {
    expect(parseQuoteBatch(null)).toBeNull();
    expect(parseQuoteBatch("x")).toBeNull();
    expect(parseQuoteBatch({ type: "quotes.batch" })).toBeNull();
    expect(parseQuoteBatch({ type: "tick", quotes: { rb: entry() } })).toBeNull();
    expect(parseQuoteBatch({ quotes: [] })).toBeNull();
  });

  it("允许 type 缺省（发布端字段扩展容错），未知 source 不猜", () => {
    const parsed = parseQuoteBatch(
      frame({ rb: entry() }, { type: undefined, source: "weird" }),
      ["rb"],
    );
    expect(parsed).not.toBeNull();
    expect(parsed!.source).toBeNull();
  });
});

describe("quoteContentKey", () => {
  it("同一内容签名稳定，用于跳过后端整批重发中未变化的品种", () => {
    expect(quoteContentKey(entry() as never)).toBe(quoteContentKey(entry() as never));
  });

  it("价格/时间/质量/来源变化都改变签名", () => {
    const base = quoteContentKey(entry() as never);
    expect(quoteContentKey(entry({ last: "3511" }) as never)).not.toBe(base);
    expect(quoteContentKey(entry({ ts: "2026-11-18T09:30:01" }) as never)).not.toBe(base);
    expect(quoteContentKey(entry({ quality: "stale" }) as never)).not.toBe(base);
    expect(quoteContentKey(entry({ source: "ctp" }) as never)).not.toBe(base);
    expect(quoteContentKey(entry({ live: false }) as never)).not.toBe(base);
  });

  it("空快照签名为空串", () => {
    expect(quoteContentKey(null)).toBe("");
    expect(quoteContentKey(undefined)).toBe("");
  });
});
