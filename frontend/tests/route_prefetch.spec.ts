/** 行情列表 → 品种详情模块空闲预取：只加载一次、失败静默、空闲/兜底去重。 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  isSymbolViewPrefetched,
  prefetchSymbolView,
  prefetchSymbolViewWhenIdle,
  resetSymbolViewPrefetch,
  SYMBOL_VIEW_PREFETCH_FALLBACK_MS,
  SYMBOL_VIEW_PREFETCH_IDLE_TIMEOUT_MS,
  SYMBOL_VIEW_PREFETCH_MAX_ATTEMPTS,
} from "../src/lib/route_prefetch";

beforeEach(() => {
  resetSymbolViewPrefetch();
});

afterEach(() => {
  resetSymbolViewPrefetch();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("prefetchSymbolView 一次性加载", () => {
  it("并发/重复调用只执行一次 loader", async () => {
    const loader = vi.fn(async () => ({}));

    await Promise.all([
      prefetchSymbolView(loader),
      prefetchSymbolView(loader),
      prefetchSymbolView(loader),
    ]);
    await prefetchSymbolView(loader);

    expect(loader).toHaveBeenCalledTimes(1);
    expect(isSymbolViewPrefetched()).toBe(true);
  });

  it("loader 首次失败静默并清空缓存，允许重试一次成功", async () => {
    const loader = vi
      .fn<() => Promise<unknown>>()
      .mockRejectedValueOnce(new Error("chunk load failed"))
      .mockResolvedValueOnce({});

    await expect(prefetchSymbolView(loader)).resolves.toBeUndefined();
    expect(loader).toHaveBeenCalledTimes(1);
    // 失败不标记完成：后续调用（hover/首屏）可以再试一次。
    expect(isSymbolViewPrefetched()).toBe(false);

    await expect(prefetchSymbolView(loader)).resolves.toBeUndefined();
    expect(loader).toHaveBeenCalledTimes(SYMBOL_VIEW_PREFETCH_MAX_ATTEMPTS);
    expect(isSymbolViewPrefetched()).toBe(true);

    // 成功后不再请求 chunk。
    await prefetchSymbolView(loader);
    expect(loader).toHaveBeenCalledTimes(SYMBOL_VIEW_PREFETCH_MAX_ATTEMPTS);
  });

  it("连续失败封顶：只重试一次，之后不形成请求风暴", async () => {
    const loader = vi.fn(async () => {
      throw new Error("chunk load failed");
    });

    await expect(prefetchSymbolView(loader)).resolves.toBeUndefined();
    await expect(prefetchSymbolView(loader)).resolves.toBeUndefined();
    await expect(prefetchSymbolView(loader)).resolves.toBeUndefined();
    await expect(prefetchSymbolView(loader)).resolves.toBeUndefined();

    expect(loader).toHaveBeenCalledTimes(SYMBOL_VIEW_PREFETCH_MAX_ATTEMPTS);
    // 重试用尽后视为放弃，不再尝试。
    expect(isSymbolViewPrefetched()).toBe(true);
  });

  it("loader 同步抛错同样静默，且共享同一次失败尝试", async () => {
    const loader = vi.fn((): Promise<unknown> => {
      throw new Error("sync boom");
    });

    await expect(prefetchSymbolView(loader)).resolves.toBeUndefined();
    expect(loader).toHaveBeenCalledTimes(1);
    expect(isSymbolViewPrefetched()).toBe(false);

    await expect(prefetchSymbolView(loader)).resolves.toBeUndefined();
    expect(loader).toHaveBeenCalledTimes(SYMBOL_VIEW_PREFETCH_MAX_ATTEMPTS);
    expect(isSymbolViewPrefetched()).toBe(true);
  });
});

describe("prefetchSymbolViewWhenIdle 空闲调度", () => {
  it("rIC 优先：2s 超时；1s 兜底触发后只加载一次", async () => {
    vi.useFakeTimers();
    const idle = vi.fn<(_cb: () => void) => number>(() => 1);
    vi.stubGlobal("requestIdleCallback", idle);
    vi.stubGlobal("cancelIdleCallback", vi.fn());

    const loader = vi.fn(async () => ({}));
    prefetchSymbolViewWhenIdle(loader);

    expect(idle).toHaveBeenCalledWith(expect.any(Function), {
      timeout: SYMBOL_VIEW_PREFETCH_IDLE_TIMEOUT_MS,
    });
    expect(loader).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(SYMBOL_VIEW_PREFETCH_FALLBACK_MS);
    expect(loader).toHaveBeenCalledTimes(1);
    expect(isSymbolViewPrefetched()).toBe(true);

    // 再过一个空闲超时也不重复 import。
    await vi.advanceTimersByTimeAsync(SYMBOL_VIEW_PREFETCH_IDLE_TIMEOUT_MS);
    expect(loader).toHaveBeenCalledTimes(1);
  });

  it("rIC 先回调：清除 1s 兜底，不再重复加载", async () => {
    vi.useFakeTimers();
    let idleCallback: (() => void) | null = null;
    const idle = vi.fn((cb: () => void) => {
      idleCallback = cb;
      return 7;
    });
    const cancelIdle = vi.fn();
    vi.stubGlobal("requestIdleCallback", idle);
    vi.stubGlobal("cancelIdleCallback", cancelIdle);

    const loader = vi.fn(async () => ({}));
    prefetchSymbolViewWhenIdle(loader);
    expect(idleCallback).not.toBeNull();

    idleCallback!();
    await vi.advanceTimersByTimeAsync(0);
    expect(loader).toHaveBeenCalledTimes(1);
    expect(cancelIdle).toHaveBeenCalledWith(7);

    await vi.advanceTimersByTimeAsync(SYMBOL_VIEW_PREFETCH_FALLBACK_MS);
    expect(loader).toHaveBeenCalledTimes(1);
  });

  it("无 rIC（旧浏览器/jsdom）时 1s 兜底仍会预取", async () => {
    vi.useFakeTimers();
    expect(typeof window.requestIdleCallback).toBe("undefined");

    const loader = vi.fn(async () => ({}));
    prefetchSymbolViewWhenIdle(loader);
    expect(loader).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(SYMBOL_VIEW_PREFETCH_FALLBACK_MS);
    expect(loader).toHaveBeenCalledTimes(1);
  });

  it("取消尚未触发的调度后不再加载", async () => {
    vi.useFakeTimers();
    const loader = vi.fn(async () => ({}));
    const cancel = prefetchSymbolViewWhenIdle(loader);

    cancel();
    await vi.advanceTimersByTimeAsync(SYMBOL_VIEW_PREFETCH_FALLBACK_MS);

    expect(loader).not.toHaveBeenCalled();
    expect(isSymbolViewPrefetched()).toBe(false);
  });

  it("已有加载/调度时再次调度为 no-op（hover 不新增计时器）", async () => {
    vi.useFakeTimers();
    const idle = vi.fn<(_cb: () => void) => number>(() => 1);
    vi.stubGlobal("requestIdleCallback", idle);

    const loader = vi.fn(async () => ({}));
    prefetchSymbolViewWhenIdle(loader);
    prefetchSymbolViewWhenIdle(loader);
    prefetchSymbolViewWhenIdle(loader);

    expect(idle).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(SYMBOL_VIEW_PREFETCH_FALLBACK_MS);
    expect(loader).toHaveBeenCalledTimes(1);
  });
});
