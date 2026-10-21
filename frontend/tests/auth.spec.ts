/** 鉴权 store + 路由守卫单测（P0）：mock fetch，不依赖后端。 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { resolveGuardTarget } from "../src/router";
import { useAuthStore } from "../src/stores/auth";

interface FetchCall {
  url: string;
  init?: RequestInit;
}

let fetchCalls: FetchCall[] = [];
let fetchImpl: (url: string, init?: RequestInit) => Promise<Response> = async () =>
  new Response("{}", { status: 200 });

beforeEach(() => {
  setActivePinia(createPinia());
  fetchCalls = [];
  fetchImpl = async () => new Response("{}", { status: 200 });
  vi.stubGlobal("fetch", vi.fn((url: string, init?: RequestInit) => {
    fetchCalls.push({ url, init });
    return fetchImpl(url, init);
  }));
});

describe("auth store", () => {
  it("bootstrap: 零用户 → needsSetup=true 且不查 me", async () => {
    fetchImpl = async (url) =>
      new Response(JSON.stringify(url.endsWith("/status") ? { needs_setup: true } : {}), { status: 200 });
    const auth = useAuthStore();
    await auth.bootstrap();
    expect(auth.needsSetup).toBe(true);
    expect(auth.user).toBeNull();
    expect(auth.ready).toBe(true);
    expect(fetchCalls.some((c) => c.url.endsWith("/api/auth/me"))).toBe(false);
  });

  it("bootstrap: 已有用户 → 拉 me 填用户态", async () => {
    fetchImpl = async (url) => {
      if (url.endsWith("/status")) return new Response(JSON.stringify({ needs_setup: false }), { status: 200 });
      return new Response(JSON.stringify({ username: "admin", role: "admin" }), { status: 200 });
    };
    const auth = useAuthStore();
    await auth.bootstrap();
    expect(auth.needsSetup).toBe(false);
    expect(auth.user).toEqual({ username: "admin", role: "admin" });
  });

  it("bootstrap: /status 失败 → 保持未登录（落登录页重试）", async () => {
    fetchImpl = async () => new Response("boom", { status: 500 });
    const auth = useAuthStore();
    await auth.bootstrap();
    expect(auth.user).toBeNull();
    expect(auth.needsSetup).toBe(false);
    expect(auth.ready).toBe(true);
  });

  it("login 成功 → 写入用户态且刷新 needsSetup（守卫放行业务页）", async () => {
    // 回归：登录成功后 needsSetup 未更新 → 守卫把 /dashboard 弹回登录页
    fetchImpl = async (url) => {
      if (url.endsWith("/status")) return new Response(JSON.stringify({ needs_setup: false }), { status: 200 });
      return new Response(JSON.stringify({ username: "admin", role: "admin" }), { status: 200 });
    };
    const auth = useAuthStore();
    await auth.bootstrap();
    await auth.login("admin", "pw");
    expect(auth.user?.username).toBe("admin");
    expect(auth.needsSetup).toBe(false);
    expect(auth.ready).toBe(true);
    expect(resolveGuardTarget("/dashboard", { ready: auth.ready, authenticated: auth.user !== null, needsSetup: auth.needsSetup })).toBeNull();
  });

  it("setup 成功 → needsSetup 置 false（建号后守卫放行 /dashboard）", async () => {
    // 回归：建号成功后 needsSetup 卡 true → push(/dashboard) 被弹回 /setup（用户需手动刷新）
    fetchImpl = async (url) => {
      if (url.endsWith("/bootstrap")) return new Response(JSON.stringify({ username: "admin", role: "admin" }), { status: 200 });
      return new Response(JSON.stringify({ needs_setup: true }), { status: 200 });
    };
    const auth = useAuthStore();
    await auth.bootstrap();
    expect(auth.needsSetup).toBe(true);
    expect(resolveGuardTarget("/dashboard", { ready: true, authenticated: true, needsSetup: auth.needsSetup })).toBe("/setup");
    await auth.setup("admin", "password8", "password8");
    expect(auth.needsSetup).toBe(false);
    expect(auth.ready).toBe(true);
    expect(resolveGuardTarget("/dashboard", { ready: auth.ready, authenticated: auth.user !== null, needsSetup: auth.needsSetup })).toBeNull();
  });

  it("login 401 → 抛错并记录 error", async () => {
    fetchImpl = async () => new Response("用户名或密码错误", { status: 401 });
    const auth = useAuthStore();
    await expect(auth.login("admin", "bad")).rejects.toThrow("401");
    expect(auth.user).toBeNull();
    expect(auth.error).toContain("401");
  });

  it("所有鉴权请求都带 credentials: include（cookie 会话）", async () => {
    const auth = useAuthStore();
    await auth.login("admin", "pw");
    expect(fetchCalls.length).toBeGreaterThan(0);
    for (const call of fetchCalls) {
      expect(call.init?.credentials).toBe("include");
    }
  });

  it("logout: 即使接口失败也清本地用户态", async () => {
    fetchImpl = async (url) => {
      if (url.endsWith("/logout")) return new Response("boom", { status: 500 });
      return new Response(JSON.stringify({ username: "admin", role: "admin" }), { status: 200 });
    };
    const auth = useAuthStore();
    await auth.login("admin", "pw");
    await auth.logout();
    expect(auth.user).toBeNull();
  });
});

describe("resolveGuardTarget", () => {
  const AUTHED = { ready: true, authenticated: true, needsSetup: false };
  const ANON = { ready: true, authenticated: false, needsSetup: false };
  const FRESH = { ready: true, authenticated: false, needsSetup: true };

  it("未探活完成 → 放行（首屏 loading）", () => {
    expect(resolveGuardTarget("/dashboard", { ready: false, authenticated: false, needsSetup: false })).toBeNull();
  });

  it("零用户 → 一切路径重定向 /setup（/setup 本身除外）", () => {
    expect(resolveGuardTarget("/dashboard", FRESH)).toBe("/setup");
    expect(resolveGuardTarget("/login", FRESH)).toBe("/setup");
    expect(resolveGuardTarget("/setup", FRESH)).toBeNull();
  });

  it("未登录 → 业务路径重定向 /login（/login 本身除外）", () => {
    expect(resolveGuardTarget("/dashboard", ANON)).toBe("/login");
    expect(resolveGuardTarget("/manual", ANON)).toBe("/login");
    expect(resolveGuardTarget("/login", ANON)).toBeNull();
  });

  it("已登录访问 /login 或 /setup → 回 /dashboard", () => {
    expect(resolveGuardTarget("/login", AUTHED)).toBe("/dashboard");
    expect(resolveGuardTarget("/setup", AUTHED)).toBe("/dashboard");
  });

  it("已登录访问业务页 → 放行", () => {
    expect(resolveGuardTarget("/dashboard", AUTHED)).toBeNull();
    expect(resolveGuardTarget("/trading", AUTHED)).toBeNull();
  });
});
