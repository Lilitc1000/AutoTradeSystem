/** 手动下单契约：请求体必须显式携带 account_id，不依赖后端隐式推断。 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { placeManualOrder } from "../src/api/manual_order";
import { tradeGuardErrorText } from "../src/components/tradeGuard/view";

const payload = {
  account_id: 9,
  contract: "rb2701",
  direction: "LONG" as const,
  offset: "OPEN" as const,
  quantity: 1,
  price_type: "MARKET" as const,
  limit_price: null,
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("placeManualOrder", () => {
  it("POST /api/trading/orders 原样提交 account_id", async () => {
    const calls: Array<{ url: string; init?: RequestInit }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url, init });
        return new Response(JSON.stringify({ accepted: true }), { status: 200 });
      }),
    );

    await placeManualOrder(payload);

    expect(calls[0].url).toBe("/api/trading/orders");
    expect(calls[0].init?.method).toBe("POST");
    expect(JSON.parse(String(calls[0].init?.body))).toMatchObject({ account_id: 9 });
  });

  it("后端错误 detail 作为可读消息抛出", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ detail: "交易账号 9 不存在" }), { status: 404 })),
    );

    await expect(placeManualOrder(payload)).rejects.toThrow("交易账号 9 不存在");
  });
});

describe("placeManualOrder 交易保护结构化错误", () => {
  it("保留 code/message 供展示层翻译为中文与恢复指引，不出现 [object Object]", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ detail: { code: "TRADE_GUARD_HALT_ALL", message: "交易保护：已全部暂停，禁止新报单" } }), {
            status: 409,
          }),
      ),
    );

    let caught: unknown;
    try {
      await placeManualOrder(payload);
    } catch (error) {
      caught = error;
    }
    expect(caught).toBeInstanceOf(Error);
    const raw = (caught as Error).message;
    expect(raw).toContain("TRADE_GUARD_HALT_ALL");
    expect(raw).not.toContain("[object Object]");
    const readable = tradeGuardErrorText(caught);
    expect(readable).toContain("交易保护：已全部暂停，禁止新报单");
    expect(readable).toContain("顶栏「交易保护」");
    expect(readable).not.toContain("API /api");
  });
});
