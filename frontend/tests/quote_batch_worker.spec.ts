/** batch 解析 Worker 的纯函数行为：结构收窄、品种过滤、内容签名与订阅代际隔离。 */

import { describe, expect, it } from "vitest";
import {
  createQuoteBatchParser,
  type QuoteBatchWorkerFrameRequest,
} from "../src/workers/quoteBatch.worker";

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

function raw(
  quotes: Array<Record<string, unknown>>,
  channel = "md.quotes.batch",
): string {
  return JSON.stringify({
    channel,
    payload: {
      type: "quotes.batch",
      source: "tq",
      count: quotes.length,
      ts: "2026-11-13T09:59:55",
      quotes: Object.fromEntries(quotes.map((item) => [String(item.symbol), item])),
    },
  });
}

function request(
  data: string,
  symbols: string[],
  overrides: Partial<QuoteBatchWorkerFrameRequest> = {},
): QuoteBatchWorkerFrameRequest {
  return { type: "frame", id: 1, seq: 1, raw: data, symbols, ...overrides };
}

describe("quoteBatch worker 解析器", () => {
  it("解析 batch 帧并返回变化品种与内容签名", () => {
    const parser = createQuoteBatchParser();
    const frame = parser.parse(request(raw([entry("rb"), entry("hc", { last: "3300" })]), ["rb", "hc"]));

    expect(Object.keys(frame.quotes).sort()).toEqual(["hc", "rb"]);
    expect(frame.quotes.rb?.symbol).toBe("rb");
    expect(frame.quotes.rb?.last).toBe("3035");
    expect(frame.keys.rb).toBeTruthy();
    expect(frame.keys.hc).toBeTruthy();
  });

  it("同内容再次到达：只回签名、不回行情（不重复追加分时点）", () => {
    const parser = createQuoteBatchParser();
    const first = parser.parse(request(raw([entry("rb")]), ["rb"]));
    const second = parser.parse(request(raw([entry("rb")]), ["rb"]));

    expect(Object.keys(first.quotes)).toEqual(["rb"]);
    expect(second.quotes).toEqual({});
    // 签名仍随帧返回：主线程可继续同步去重表。
    expect(second.keys.rb).toBe(first.keys.rb);
  });

  it("只保留订阅品种：串线/旧列表帧不得写入其他品种", () => {
    const parser = createQuoteBatchParser();
    const frame = parser.parse(request(raw([entry("rb"), entry("hc")]), ["rb"]));

    expect(Object.keys(frame.quotes)).toEqual(["rb"]);
    expect(frame.quotes.hc).toBeUndefined();
  });

  it("seq 变化（切账号/重建订阅）清空内容签名：同内容首帧仍必须下发", () => {
    const parser = createQuoteBatchParser();
    parser.parse(request(raw([entry("rb")]), ["rb"], { seq: 1 }));
    const same = parser.parse(request(raw([entry("rb")]), ["rb"], { seq: 1 }));
    expect(same.quotes).toEqual({});

    const rebuilt = parser.parse(request(raw([entry("rb")]), ["rb"], { seq: 2 }));
    expect(Object.keys(rebuilt.quotes)).toEqual(["rb"]);
  });

  it("坏 JSON / 非 batch 频道 / 坏 payload 一律忽略", () => {
    const parser = createQuoteBatchParser();
    expect(parser.parse(request("{bad", ["rb"])).quotes).toEqual({});
    expect(parser.parse(request(raw([entry("rb")], "md.tick.rb"), ["rb"])).quotes).toEqual({});
    expect(
      parser.parse(
        request(JSON.stringify({ channel: "md.quotes.batch", payload: { quotes: "bad" } }), ["rb"]),
      ).quotes,
    ).toEqual({});
  });

  it("主线程 import 不安装/覆盖 window.onmessage（仅真实 Worker 内处理）", () => {
    // 旧实现用 `typeof self !== "undefined"` 判定，浏览器/jsdom 主线程 self===window，
    // 模块加载即给 window.onmessage 赋值，会覆盖页面的全局消息处理器。
    expect(typeof window).toBe("object");
    expect(window.onmessage).toBeNull();
  });
});
