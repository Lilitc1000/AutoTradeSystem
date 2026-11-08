/** 账号 API（环境不可变）：纠正接口路径/载荷、403/409 可读错误、普通编辑不带 environment。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { accountsApi } from "../src/api/accounts";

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

describe("账号环境纠正 API", () => {
  it("correctEnvironment 使用 PATCH /{id}/environment 并携带 correction payload", async () => {
    impl = async () => new Response(JSON.stringify({ id: 7 }), { status: 200 });
    await accountsApi.correctEnvironment(7, {
      environment: "LIVE",
      reason: "创建时误选仿真",
    });
    expect(calls[0].url).toBe("/api/accounts/7/environment");
    expect(calls[0].init?.method).toBe("PATCH");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({
      environment: "LIVE",
      reason: "创建时误选仿真",
    });
  });

  it("非 admin 403：错误消息取后端 detail 原文", async () => {
    impl = async () =>
      new Response(JSON.stringify({ detail: "仅管理员可纠正账号环境" }), { status: 403 });
    await expect(
      accountsApi.correctEnvironment(7, { environment: "SIM", reason: "x" }),
    ).rejects.toThrow("仅管理员可纠正账号环境");
  });

  it("有绑定实例 409：错误消息取 detail.message，而非 API 原文", async () => {
    impl = async () =>
      new Response(
        JSON.stringify({
          detail: {
            message: "该账号已有 1 个绑定实例，不能纠正环境",
            account_id: 7,
            instance_count: 1,
          },
        }),
        { status: 409 },
      );
    await expect(
      accountsApi.correctEnvironment(7, { environment: "LIVE", reason: "x" }),
    ).rejects.toThrow("该账号已有 1 个绑定实例，不能纠正环境");
  });
});

describe("普通编辑 API（环境不可变）", () => {
  it("update 只发送调用方字段，不注入 environment", async () => {
    impl = async () => new Response(JSON.stringify({ id: 7 }), { status: 200 });
    await accountsApi.update(7, { name: "改名" });
    expect(calls[0].url).toBe("/api/accounts/7");
    expect(calls[0].init?.method).toBe("PUT");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ name: "改名" });
  });
});
