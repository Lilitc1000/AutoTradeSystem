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

describe("CTP 服务窗口 ctp_session_profile（F80-D）", () => {
  const createPayload = {
    name: "账号",
    broker_id: "9999",
    user_id: "user",
    password: "pass",
    auth_code: "0000000000000000",
    app_id: "simnow_client_test",
    md_front: "tcp://md",
    trade_front: "tcp://trade",
  };

  it("create 原样提交 CTP 服务窗口枚举", async () => {
    impl = async () => new Response(JSON.stringify({ id: 8 }), { status: 200 });
    await accountsApi.create({ ...createPayload, ctp_session_profile: "SIMNOW_7X24" });
    expect(calls[0].url).toBe("/api/accounts");
    expect(calls[0].init?.method).toBe("POST");
    expect(JSON.parse(String(calls[0].init?.body))).toMatchObject({
      ctp_session_profile: "SIMNOW_7X24",
    });
  });

  it("update 可单独提交 CTP 服务窗口，不夹带 environment", async () => {
    impl = async () => new Response(JSON.stringify({ id: 8 }), { status: 200 });
    await accountsApi.update(8, { ctp_session_profile: "STANDARD" });
    expect(calls[0].url).toBe("/api/accounts/8");
    expect(calls[0].init?.method).toBe("PUT");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({
      ctp_session_profile: "STANDARD",
    });
  });

  it("列表视图读取 ctp_session_profile", async () => {
    impl = async () =>
      new Response(
        JSON.stringify({
          accounts: [{ id: 8, name: "账号", ctp_session_profile: "SIMNOW_7X24" }],
        }),
        { status: 200 },
      );
    const result = await accountsApi.list();
    expect(result.accounts[0].ctp_session_profile).toBe("SIMNOW_7X24");
  });
});
