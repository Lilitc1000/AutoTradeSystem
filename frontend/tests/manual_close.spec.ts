/** F-10 平仓任务纯函数与 API：错误码→toast 文案、去抖、终态跟踪。 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { CloseTaskError, closeTaskApi, trackCloseTask } from "../src/api/manual_close";
import {
  CLOSE_DEBOUNCE_MS,
  closeDebounceKey,
  closeErrorToast,
  closeFailureText,
  closeProcessingText,
  closeSubmittedText,
  isCloseTerminalStatus,
  newClientRequestId,
  withinCloseDebounce,
} from "../src/lib/manual_close";

interface FetchCall {
  url: string;
  init?: RequestInit;
}

let calls: FetchCall[] = [];
let impl: (url: string, init?: RequestInit) => Promise<Response> = async () =>
  new Response("{}", { status: 200 });

function stubFetch() {
  calls = [];
  impl = async () => new Response("{}", { status: 200 });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return impl(url, init);
    }),
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("平仓 toast 文案（用户口径）", () => {
  it("失败只含品种 + 剩余手数；remaining 不可得显示 --", () => {
    expect(closeFailureText("rb2701", "3")).toBe("rb2701 平仓失败，剩余 3 手；请重试或到总览处理挂单");
    expect(closeFailureText("rb2701", null)).toBe("rb2701 平仓失败，剩余 -- 手；请重试或到总览处理挂单");
    expect(closeProcessingText("rb2701")).toBe("rb2701 平仓处理中");
    expect(closeSubmittedText("rb2701")).toBe("rb2701 平仓已提交");
  });

  it("CLOSE_TASK_ACTIVE/CLOSE_IN_FLIGHT → 处理中（warning）", () => {
    for (const code of ["CLOSE_TASK_ACTIVE", "CLOSE_IN_FLIGHT"]) {
      const toast = closeErrorToast(new CloseTaskError(409, "x", code, null, "rb2701"), "rb2701");
      expect(toast).toEqual({ text: "rb2701 平仓处理中", type: "warning" });
    }
  });

  it("CLOSE_NOT_AVAILABLE → 剩余 0 手", () => {
    const toast = closeErrorToast(
      new CloseTaskError(409, "x", "CLOSE_NOT_AVAILABLE", "0", "rb2701"),
      "rb2701",
    );
    expect(toast).toEqual({ text: "rb2701 平仓失败，剩余 0 手；请重试或到总览处理挂单", type: "error" });
  });

  it("CLOSE_INSUFFICIENT 使用后端可平量作为 remaining", () => {
    const toast = closeErrorToast(
      new CloseTaskError(400, "可平量不足", "CLOSE_INSUFFICIENT", "2", "rb2701"),
      "rb2701",
    );
    expect(toast).toEqual({ text: "rb2701 平仓失败，剩余 2 手；请重试或到总览处理挂单", type: "error" });
  });

  it("CLOSE_NO_ACTIVE_ACCOUNT 提示先激活账号", () => {
    const toast = closeErrorToast(
      new CloseTaskError(409, "x", "CLOSE_NO_ACTIVE_ACCOUNT"),
      "rb2701",
    );
    expect(toast.type).toBe("error");
    expect(toast.text).toContain("未激活交易账号");
  });

  it("未知/网络错误 → 失败 + --，不回显 API 原文", () => {
    const toast = closeErrorToast(new TypeError("Failed to fetch"), "rb2701");
    expect(toast).toEqual({ text: "rb2701 平仓失败，剩余 -- 手；请重试或到总览处理挂单", type: "error" });
  });
});

describe("本地去抖与终态", () => {
  it("同合约同方向 1s 内视为重复", () => {
    const key = closeDebounceKey("rb2701", "SHORT");
    expect(key).toBe("rb2701:SHORT");
    expect(withinCloseDebounce(undefined, 1000)).toBe(false);
    expect(withinCloseDebounce(1000, 1000 + CLOSE_DEBOUNCE_MS - 1)).toBe(true);
    expect(withinCloseDebounce(1000, 1000 + CLOSE_DEBOUNCE_MS)).toBe(false);
  });

  it("终态判定只用于停止内存跟踪", () => {
    expect(isCloseTerminalStatus("MANUAL_REQUIRED")).toBe(true);
    expect(isCloseTerminalStatus("COMPLETED")).toBe(true);
    expect(isCloseTerminalStatus("CANCELLED")).toBe(true);
    expect(isCloseTerminalStatus("RUNNING")).toBe(false);
  });

  it("client_request_id 非空且每次不同", () => {
    const a = newClientRequestId();
    const b = newClientRequestId();
    expect(a.length).toBeGreaterThan(0);
    expect(a).not.toBe(b);
  });
});

describe("closeTaskApi", () => {
  it("create 返回 202 受理结果，task_id 仅用于内存跟踪", async () => {
    stubFetch();
    impl = async () =>
      new Response(
        JSON.stringify({
          accepted: true,
          task_id: "t-1",
          status: "PENDING",
          plan_state: "PLANNED",
          contract: "rb2701",
          legs: [{ offset: "CLOSE_TODAY", planned_quantity: "2" }],
          note: "已受理，后台自动处理",
        }),
        { status: 202 },
      );
    const result = await closeTaskApi.create({
      account_id: 9,
      contract: "rb2701",
      direction: "SHORT",
      offset: "CLOSE",
      quantity: 2,
      price_type: "MARKET",
      client_request_id: "c-1",
    });
    expect(result.task_id).toBe("t-1");
    expect(result.status).toBe("PENDING");
    expect(calls[0]?.url).toBe("/api/trading/close-tasks");
    expect(calls[0]?.init?.method).toBe("POST");
    expect(JSON.parse(String(calls[0]?.init?.body))).toMatchObject({
      account_id: 9,
      contract: "rb2701",
      direction: "SHORT",
      offset: "CLOSE",
      quantity: 2,
      client_request_id: "c-1",
    });
  });

  it("结构化错误 detail 暴露 code/remaining/contract", async () => {
    stubFetch();
    impl = async () =>
      new Response(
        JSON.stringify({
          detail: {
            code: "CLOSE_INSUFFICIENT",
            message: "可平量不足",
            context: { contract: "rb2701", remaining: "1" },
          },
        }),
        { status: 400 },
      );
    await expect(
      closeTaskApi.create({ account_id: 9, contract: "rb2701", direction: "SHORT", quantity: 3 }),
    ).rejects.toMatchObject({
      name: "CloseTaskError",
      status: 400,
      code: "CLOSE_INSUFFICIENT",
      remaining: "1",
      contract: "rb2701",
    });
  });

  it("trackCloseTask 只在 MANUAL_REQUIRED 回调一次（remaining 来自后端）", async () => {
    stubFetch();
    impl = async () =>
      new Response(
        JSON.stringify({
          status: "MANUAL_REQUIRED",
          result: { contract: "rb2701", remaining: "3", terminal_status: "MANUAL_REQUIRED" },
        }),
        { status: 200 },
      );
    vi.useFakeTimers();
    const onManual = vi.fn();
    const tracker = trackCloseTask({ task_id: "t-1", contract: "rb2701" }, onManual);
    await vi.advanceTimersByTimeAsync(1000);
    expect(onManual).toHaveBeenCalledTimes(1);
    expect(onManual).toHaveBeenCalledWith("rb2701", "3");
    expect(calls[0]?.url).toBe("/api/trading/close-tasks/t-1");
    tracker.stop();
  });

  it("trackCloseTask 超时前补查终态：仍 RUNNING 时回调一次 remaining=null（显示 --）", async () => {
    stubFetch();
    impl = async () =>
      new Response(JSON.stringify({ status: "RUNNING", result: null }), { status: 200 });
    vi.useFakeTimers();
    const onManual = vi.fn();
    const tracker = trackCloseTask({ task_id: "t-slow", contract: "rb2701" }, onManual);
    await vi.advanceTimersByTimeAsync(30 * 60 * 1000 + 10_000);
    expect(onManual).toHaveBeenCalledTimes(1);
    expect(onManual).toHaveBeenCalledWith("rb2701", null);
    // 预算耗尽后不再继续轮询
    const count = calls.length;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(calls.length).toBe(count);
    tracker.stop();
  });

  it("trackCloseTask 超时轮补查拿到 MANUAL_REQUIRED 时使用后端 remaining", async () => {
    stubFetch();
    vi.useFakeTimers();
    const start = Date.now();
    impl = async () => {
      const timedOut = Date.now() - start > 30 * 60 * 1000;
      return new Response(
        JSON.stringify(
          timedOut
            ? {
                status: "MANUAL_REQUIRED",
                result: { contract: "rb2701", remaining: "3", terminal_status: "MANUAL_REQUIRED" },
              }
            : { status: "RUNNING", result: null },
        ),
        { status: 200 },
      );
    };
    const onManual = vi.fn();
    const tracker = trackCloseTask({ task_id: "t-edge", contract: "rb2701" }, onManual);
    await vi.advanceTimersByTimeAsync(30 * 60 * 1000 + 10_000);
    expect(onManual).toHaveBeenCalledTimes(1);
    expect(onManual).toHaveBeenCalledWith("rb2701", "3");
    tracker.stop();
  });

  it("trackCloseTask 超时查询失败也回调一次 remaining=null，不静默消失", async () => {
    stubFetch();
    impl = async () => {
      throw new TypeError("network down");
    };
    vi.useFakeTimers();
    const onManual = vi.fn();
    const tracker = trackCloseTask({ task_id: "t-err", contract: "rb2701" }, onManual);
    await vi.advanceTimersByTimeAsync(30 * 60 * 1000 + 10_000);
    expect(onManual).toHaveBeenCalledTimes(1);
    expect(onManual).toHaveBeenCalledWith("rb2701", null);
    tracker.stop();
  });

  it("trackCloseTask stop() 后到超时也不再查询/不回调", async () => {
    stubFetch();
    impl = async () =>
      new Response(JSON.stringify({ status: "RUNNING", result: null }), { status: 200 });
    vi.useFakeTimers();
    const onManual = vi.fn();
    const tracker = trackCloseTask({ task_id: "t-stop", contract: "rb2701" }, onManual);
    tracker.stop();
    await vi.advanceTimersByTimeAsync(30 * 60 * 1000 + 10_000);
    expect(onManual).not.toHaveBeenCalled();
    expect(calls.length).toBe(0);
  });

  it("trackCloseTask 对 COMPLETED 静默停止", async () => {
    stubFetch();
    impl = async () =>
      new Response(JSON.stringify({ status: "COMPLETED", result: null }), { status: 200 });
    vi.useFakeTimers();
    const onManual = vi.fn();
    const tracker = trackCloseTask({ task_id: "t-2", contract: "rb2701" }, onManual);
    await vi.advanceTimersByTimeAsync(1000);
    expect(onManual).not.toHaveBeenCalled();
    tracker.stop();
  });
});
