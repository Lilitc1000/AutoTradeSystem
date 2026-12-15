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
let fetchImpl: (url: string, init?: RequestInit) => Promise<Response> = async () => new Response("{}", { status: 200 });

beforeEach(() => {
  setActivePinia(createPinia());
  fetchCalls = [];
  fetchImpl = async () => new Response("{}", { status: 200 });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      fetchCalls.push({ url, init });
      return fetchImpl(url, init);
    }),
  );
});

describe("auth store", () => {
  it("bootstrap: 零用户 → needsSetup=true 且不查 me", async () => {
    fetchImpl = async (url) =>
      new Response(JSON.stringify(url.endsWith("/status") ? { needs_setup: true } : {}), {
        status: 200,
      });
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
    expect(
      resolveGuardTarget("/dashboard", {
        ready: auth.ready,
        authenticated: auth.user !== null,
        needsSetup: auth.needsSetup,
      }),
    ).toBeNull();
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
    expect(
      resolveGuardTarget("/dashboard", {
        ready: true,
        authenticated: true,
        needsSetup: auth.needsSetup,
      }),
    ).toBe("/setup");
    await auth.setup("admin", "password8", "password8");
    expect(auth.needsSetup).toBe(false);
    expect(auth.ready).toBe(true);
    expect(
      resolveGuardTarget("/dashboard", {
        ready: auth.ready,
        authenticated: auth.user !== null,
        needsSetup: auth.needsSetup,
      }),
    ).toBeNull();
  });

  it("login 后 /me 挂起 → ≤5s 超时，登录不永久 loading 且暴露可重试状态", async () => {
    vi.useFakeTimers();
    try {
      fetchImpl = async (url, init) => {
        if (url.endsWith("/api/auth/login")) {
          return new Response(JSON.stringify({ username: "admin", role: "admin" }), {
            status: 200,
          });
        }
        if (url.endsWith("/api/auth/me")) {
          return new Promise<Response>((_, reject) => {
            init?.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
          });
        }
        return new Response("{}", { status: 200 });
      };
      const auth = useAuthStore();
      const pending = auth.login("admin", "pw");
      // 先让 login 进入 _hydrateMe 注册 5s 定时器，再推进到超时
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(5000);
      // /me 超时不得让 login 永远 pending
      await expect(pending).resolves.toBeUndefined();
      expect(auth.user?.id).toBeNull();
      expect(auth.meStatus).toBe("error");
      expect(auth.meError).toContain("超时");
    } finally {
      vi.useRealTimers();
    }
  });

  it("login 后 /me 失败 → 归属未知；retryMe 成功后恢复 id", async () => {
    let meCalls = 0;
    fetchImpl = async (url) => {
      if (url.endsWith("/api/auth/login")) {
        return new Response(JSON.stringify({ username: "admin", role: "admin" }), { status: 200 });
      }
      if (url.endsWith("/api/auth/me")) {
        meCalls += 1;
        if (meCalls === 1) return new Response("boom", { status: 500 });
        return new Response(JSON.stringify({ id: 7, username: "admin", role: "admin" }), {
          status: 200,
        });
      }
      return new Response("{}", { status: 200 });
    };
    const auth = useAuthStore();
    await auth.login("admin", "pw");
    expect(auth.user?.id).toBeNull();
    expect(auth.meStatus).toBe("error");
    expect(auth.meError).toContain("500");

    await auth.retryMe();
    expect(auth.user?.id).toBe(7);
    expect(auth.meStatus).toBe("ready");
    expect(auth.meError).toBeNull();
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

  it("logout 作废在途 /me：迟到响应不得把 user 写回（路由守卫保持未登录）", async () => {
    let resolveMe: ((resp: Response) => void) | null = null;
    fetchImpl = async (url) => {
      if (url.endsWith("/api/auth/login")) {
        return new Response(JSON.stringify({ username: "admin", role: "admin" }), { status: 200 });
      }
      if (url.endsWith("/api/auth/me")) {
        // 模拟慢 /me：logout 之后才返回，且 mock 不响应 abort（最坏情况）
        return new Promise<Response>((resolve) => {
          resolveMe = resolve;
        });
      }
      return new Response("{}", { status: 200 });
    };
    const auth = useAuthStore();
    const loginPending = auth.login("admin", "pw");
    await vi.waitFor(() => expect(resolveMe).not.toBeNull());

    await auth.logout();
    resolveMe!(new Response(JSON.stringify({ id: 7, username: "admin", role: "admin" }), { status: 200 }));
    await loginPending;

    expect(auth.user).toBeNull();
    expect(auth.meStatus).toBe("idle");
    expect(
      resolveGuardTarget("/dashboard", {
        ready: auth.ready,
        authenticated: auth.user !== null,
        needsSetup: auth.needsSetup,
      }),
    ).toBe("/login");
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
