/** 统一 REST 客户端：默认超时、长请求豁免、调用方取消、错误解析。
 *
 *  fetch 用挂起 Promise 模拟“后端无响应”，只由 AbortSignal 触发 reject，
 *  从而验证超时/取消确实中断了底层请求，而不是等 mock 自行返回。
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  apiFetch,
  apiRequest,
  ApiAbortError,
  ApiTimeoutError,
  DEFAULT_TIMEOUT_MS,
} from "../src/api/client";

function hangingFetch(init?: RequestInit): Promise<Response> {
  return new Promise((_resolve, reject) => {
    const signal = init?.signal;
    if (!signal) return;
    const abort = () => reject(new DOMException("Aborted", "AbortError"));
    if (signal.aborted) abort();
    else signal.addEventListener("abort", abort, { once: true });
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("apiFetch：默认超时与长请求豁免", () => {
  it("默认 15s 超时中断请求，错误为中文且不泄漏 API 路径", async () => {
    vi.useFakeTimers();
    const signals: AbortSignal[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init?: RequestInit) => {
        if (init?.signal) signals.push(init.signal);
        return hangingFetch(init);
      }),
    );

    const result = apiRequest("/api/trading/positions").catch((e: unknown) => e);
    expect(DEFAULT_TIMEOUT_MS).toBe(15_000);

    await vi.advanceTimersByTimeAsync(DEFAULT_TIMEOUT_MS - 1);
    expect(signals[0]?.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1);

    const error = await result;
    expect(error).toBeInstanceOf(ApiTimeoutError);
    expect((error as ApiTimeoutError).timeoutMs).toBe(DEFAULT_TIMEOUT_MS);
    expect((error as ApiTimeoutError).path).toBe("/api/trading/positions");
    expect((error as Error).message).toContain("请求超时");
    expect((error as Error).message).not.toContain("/api/");
    expect((error as Error).message).not.toContain("API /");
  });

  it("timeoutMs=null 豁免客户端超时（长任务不误判失败）", async () => {
    vi.useFakeTimers();
    const signals: AbortSignal[] = [];
    let resolve!: (resp: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init?: RequestInit) => {
        if (init?.signal) signals.push(init.signal);
        return new Promise<Response>((done) => {
          resolve = done;
        });
      }),
    );

    const pending = apiFetch("/api/backtest/scan", { timeoutMs: null });
    await vi.advanceTimersByTimeAsync(DEFAULT_TIMEOUT_MS * 4);
    expect(signals[0]?.aborted).toBe(false);

    resolve(new Response("{}", { status: 200 }));
    await expect(pending).resolves.toBeInstanceOf(Response);
  });

  it("自定义 timeoutMs 生效（按调用配置）", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => hangingFetch(init)));

    const result = apiFetch("/api/market/instruments", { timeoutMs: 500 }).catch(
      (e: unknown) => e,
    );
    await vi.advanceTimersByTimeAsync(500);
    const error = await result;
    expect(error).toBeInstanceOf(ApiTimeoutError);
    expect((error as ApiTimeoutError).message).toContain("0.5 秒");
  });
});

describe("apiFetch：合并调用方 AbortSignal", () => {
  it("外部 abort 抛 ApiAbortError，错误文案不提示超时", async () => {
    vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => hangingFetch(init)));

    const controller = new AbortController();
    const result = apiFetch("/api/auth/me", { signal: controller.signal }).catch(
      (e: unknown) => e,
    );
    controller.abort();

    const error = await result;
    expect(error).toBeInstanceOf(ApiAbortError);
    expect((error as Error).message).toBe("请求已取消");
  });

  it("传入已 abort 的 signal 立即取消，不等待超时", async () => {
    vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => hangingFetch(init)));

    const controller = new AbortController();
    controller.abort();
    await expect(
      apiFetch("/api/auth/me", { signal: controller.signal }),
    ).rejects.toBeInstanceOf(ApiAbortError);
  });
});

describe("apiFetch：请求构造", () => {
  it("默认 credentials=include；有 body 时自动 JSON 序列化并带 Content-Type", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(
      async () => new Response(JSON.stringify({ ok: true }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(apiRequest("/api/accounts", { method: "POST", body: { name: "A" } })).resolves.toEqual({
      ok: true,
    });

    const init = fetchMock.mock.calls[0][1]!;
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("include");
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
    expect(init.body).toBe('{"name":"A"}');
    expect(init.signal).toBeInstanceOf(AbortSignal);
    // 成功后清理超时定时器，避免测试/页面残留 timer。
    expect(vi.getTimerCount()).toBe(0);
  });

  it("无 body 的 GET 不设置 Content-Type", async () => {
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(
      async () => new Response("{}", { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await apiFetch("/api/trading/heartbeat");
    const init = fetchMock.mock.calls[0][1]!;
    expect(init.body).toBeUndefined();
    expect(init.headers).toBeUndefined();
  });
});

describe("apiRequest：错误解析", () => {
  it("非 2xx 默认抛出 API 模板，供 lib/errors 统一翻译", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("boom", { status: 502 })),
    );

    await expect(apiRequest("/api/trading/trades")).rejects.toThrow(
      "API /api/trading/trades -> 502: boom",
    );
  });

  it("可覆盖 parseError 保留各域 detail 规则", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ detail: "该账号已有绑定实例" }), { status: 409 }),
      ),
    );

    await expect(
      apiRequest("/api/accounts/1/environment", {
        method: "PATCH",
        parseError: (_status, text) => {
          const body = JSON.parse(text) as { detail?: string };
          return new Error(body.detail ?? "请求失败");
        },
      }),
    ).rejects.toThrow("该账号已有绑定实例");
  });
});
