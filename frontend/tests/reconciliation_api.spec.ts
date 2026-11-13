/** 对账 API：查询参数优先级（account_id → owner_id → aggregate）、
 *  cookie 会话、403 中文 detail 可读错误。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { reconciliationApi } from "../src/api/reconciliation";

interface FetchCall {
  url: string;
  init?: RequestInit;
}

let calls: FetchCall[] = [];
let impl: (url: string, init?: RequestInit) => Promise<Response> = async () =>
  new Response("{}", { status: 200 });

beforeEach(() => {
  calls = [];
  impl = async () => new Response("{}", { status: 200 });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return impl(url, init);
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("对账 API 查询作用域", () => {
  it("默认不传参数：服务端按当前用户自有账号返回", async () => {
    await reconciliationApi.get();
    expect(calls[0].url).toBe("/api/trading/reconciliation");
    expect(calls[0].init?.credentials).toBe("include");
  });

  it("account_id 单账号查询", async () => {
    await reconciliationApi.get({ accountId: 7 });
    expect(calls[0].url).toBe("/api/trading/reconciliation?account_id=7");
  });

  it("owner_id 聚合查询（仅 admin 使用）", async () => {
    await reconciliationApi.get({ ownerId: 2 });
    expect(calls[0].url).toBe("/api/trading/reconciliation?owner_id=2");
  });

  it("aggregate=true 显式全量聚合", async () => {
    await reconciliationApi.get({ aggregate: true });
    expect(calls[0].url).toBe("/api/trading/reconciliation?aggregate=true");
  });

  it("account_id 优先于 owner_id/aggregate，不混传作用域", async () => {
    await reconciliationApi.get({ accountId: 7, ownerId: 2, aggregate: true });
    expect(calls[0].url).toBe("/api/trading/reconciliation?account_id=7");
  });
});

describe("对账 API 错误", () => {
  it("非管理员 403：错误消息取后端 detail 中文原文", async () => {
    impl = async () =>
      new Response(JSON.stringify({ detail: "仅管理员可查看对账状态" }), {
        status: 403,
      });
    await expect(reconciliationApi.get()).rejects.toThrow("仅管理员可查看对账状态");
  });

  it("非 JSON 错误响应保留 API 路径/状态码，便于 errorText 兜底", async () => {
    impl = async () => new Response("bad gateway", { status: 502 });
    await expect(reconciliationApi.get()).rejects.toThrow(
      "API /trading/reconciliation -> 502: bad gateway",
    );
  });
});
