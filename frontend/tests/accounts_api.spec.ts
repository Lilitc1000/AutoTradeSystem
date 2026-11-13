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

describe("W-MA-E 切换预检/激活 API", () => {
  it("switchPreflight 走 GET /{id}/switch-preflight 并保留容量/retained 字段", async () => {
    impl = async () =>
      new Response(
        JSON.stringify({
          current_account_id: 1,
          target_account_id: 2,
          active_instances: [{ instance_id: "si-1", status: "RUNNING" }],
          current_positions_count: 1,
          current_orders_count: 2,
          current_protective_count: 1,
          current_pending_count: 1,
          positions_available: true,
          orders_available: true,
          protective_available: true,
          pending_available: true,
          retained_after_switch: true,
          retained_reasons: ["POSITION", "OPEN_ORDERS"],
          projected_md_sessions: 2,
          capacity_ok: true,
          blocked_reason: null,
        }),
        { status: 200 },
      );
    const result = await accountsApi.switchPreflight(2);
    expect(calls[0].url).toBe("/api/accounts/2/switch-preflight");
    expect(calls[0].init?.method).toBe("GET");
    expect(result.retained_after_switch).toBe(true);
    expect(result.retained_reasons).toEqual(["POSITION", "OPEN_ORDERS"]);
    expect(result.capacity_ok).toBe(true);
    expect(result.blocked_reason).toBeNull();
  });

  it("activate 提交 stop_instances 并解析 draining_instance_ids/retained_previous_ids", async () => {
    impl = async () =>
      new Response(
        JSON.stringify({
          id: 2,
          name: "目标账号",
          changed: true,
          draining_instance_ids: ["si-1"],
          retained_previous_ids: [1],
        }),
        { status: 200 },
      );
    const result = await accountsApi.activate(2, { stop_instances: true });
    expect(calls[0].url).toBe("/api/accounts/2/activate");
    expect(calls[0].init?.method).toBe("POST");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ stop_instances: true });
    expect(result.draining_instance_ids).toEqual(["si-1"]);
    expect(result.retained_previous_ids).toEqual([1]);
  });

  it("兼容旧 activate 响应：stopped_instance_ids 原样可读", async () => {
    impl = async () =>
      new Response(
        JSON.stringify({ id: 2, changed: true, stopped_instance_ids: ["si-old"] }),
        { status: 200 },
      );
    const result = await accountsApi.activate(2);
    expect(result.stopped_instance_ids).toEqual(["si-old"]);
    expect(result.draining_instance_ids).toBeUndefined();
  });
});

describe("账号列表 owner 作用域（P2-01）", () => {
  it("默认不传 owner_id：由服务端返回当前用户自有账号", async () => {
    impl = async () => new Response(JSON.stringify({ accounts: [] }), { status: 200 });
    await accountsApi.list();
    expect(calls[0].url).toBe("/api/accounts");
  });

  it("admin 显式筛选时携带 owner_id 查询参数", async () => {
    impl = async () => new Response(JSON.stringify({ accounts: [] }), { status: 200 });
    await accountsApi.list({ ownerId: 42 });
    expect(calls[0].url).toBe("/api/accounts?owner_id=42");
  });

  it("ownerId 为 null 等同默认自有范围，不发送空参数", async () => {
    impl = async () => new Response(JSON.stringify({ accounts: [] }), { status: 200 });
    await accountsApi.list({ ownerId: null });
    expect(calls[0].url).toBe("/api/accounts");
  });
});
