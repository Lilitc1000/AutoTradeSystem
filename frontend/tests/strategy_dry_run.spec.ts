/** R-09/B2：运行检查展示与错误映射纯函数。
 *
 *  覆盖：200 响应归一、失败错误体 context 归一、503/504/422 中文映射、
 *  保存/启动错误不回显 `API /...` 原文、取消/超时文案。
 */

import { describe, expect, it } from "vitest";
import { StrategyApiError, type StrategyDryRunResponse } from "../src/api/strategies";
import { ApiAbortError, ApiTimeoutError } from "../src/api/client";
import {
  actionLabel,
  actionStatusLabel,
  dryRunErrorInfo,
  dryRunErrorsNextStep,
  isDryRunFailure,
  layerLabel,
  layerStateText,
  operationErrorMessage,
  reportFromContext,
  reportFromResponse,
  sampleText,
  verdictLabel,
} from "../src/lib/strategy_dry_run";

const PASS_RESPONSE: StrategyDryRunResponse = {
  ok: true,
  verdict: "PASS",
  layers: {
    static: { ok: true, duration_ms: 8, warnings: [] },
    sandbox: { ok: true, duration_ms: 420, worker_started: true },
    simulation: { ok: true, duration_ms: 610, bars: 96 },
  },
  actions: [
    {
      symbol: "rb",
      rule_id: "main",
      action: "OPEN",
      direction: "LONG",
      quantity: "1",
      status: "EXECUTED",
      reason: "breakout",
      intent_key: "k1",
    },
  ],
  logs: [{ level: "INFO", message: "ok" }],
  errors: [],
  duration_ms: 1038,
  sample: {
    profile: "default",
    simulated: true,
    symbols: ["rb", "hc"],
    timeframes: ["1m", "15m"],
    bars: 96,
  },
};

describe("运行检查展示映射", () => {
  it("200 响应归一为报告，保留层顺序/动作/样例", () => {
    const report = reportFromResponse(PASS_RESPONSE);
    expect(report.verdict).toBe("PASS");
    expect(report.durationMs).toBe(1038);
    expect(report.layers.map((item) => item.name)).toEqual(["static", "sandbox", "simulation"]);
    expect(report.layers[0]).toMatchObject({ name: "static", ok: true, durationMs: 8 });
    expect(report.actions[0]).toMatchObject({ symbol: "rb", status: "EXECUTED" });
    expect(sampleText(report.sample)).toContain("rb / hc");
    expect(sampleText(report.sample)).toContain("96 根");
    expect(sampleText(report.sample)).toContain("样例模拟");
  });

  it("IR 的 sandbox 层 applicable=false：保留原因且不得显示“通过”", () => {
    const report = reportFromResponse({
      ...PASS_RESPONSE,
      layers: {
        static: { ok: true, duration_ms: 5, warnings: [] },
        sandbox: {
          ok: true,
          applicable: false,
          reason: "IR 是受信 DSL，在内存 replay，不使用 bwrap",
          duration_ms: 0,
        },
        simulation: { ok: true, duration_ms: 610, bars: 96 },
      },
    });
    const sandbox = report.layers.find((item) => item.name === "sandbox")!;
    expect(sandbox.applicable).toBe(false);
    expect(sandbox.reason).toContain("内存 replay");
    expect(layerStateText(sandbox)).toBe("不适用（IR 内存回放）");
    expect(layerStateText(sandbox)).not.toContain("通过");
    // CODE 的正常 sandbox 仍显示通过。
    const codeSandbox = reportFromResponse(PASS_RESPONSE).layers.find(
      (item) => item.name === "sandbox",
    )!;
    expect(codeSandbox.applicable).toBe(true);
    expect(layerStateText(codeSandbox)).toBe("通过");
  });

  it("失败错误体 context 归一（layers/errors/actions/logs/duration/sample）", () => {
    const report = reportFromContext({
      verdict: "FAIL",
      layers: { static: { ok: false, duration_ms: 3, warnings: [] } },
      actions: [],
      logs: [{ level: "ERROR", message: "入口类缺失" }],
      errors: [{ layer: "static", code: "CODE_INVALID", message: "未找到入口类 MainRule" }],
      duration_ms: 3,
      sample: null,
    });
    expect(report).not.toBeNull();
    expect(report!.verdict).toBe("FAIL");
    expect(report!.layers).toEqual([
      { name: "static", ok: false, applicable: true, reason: null, durationMs: 3 },
    ]);
    expect(report!.errors[0].message).toContain("MainRule");
  });

  it("无结构 context（503/504）返回 null，避免伪造层结果", () => {
    expect(reportFromContext(null)).toBeNull();
    expect(
      reportFromContext({
        verdict: "FAIL",
        layers: null,
        actions: null,
        logs: null,
        errors: null,
        duration_ms: null,
        sample: null,
      }),
    ).toBeNull();
  });

  it("422 失败：中文摘要 + 明细，不拼接 API 原文", () => {
    const error = new StrategyApiError(
      "静态检查未通过：策略缺少入口类",
      422,
      "STRATEGY_DRY_RUN_FAILED",
      {
        verdict: "FAIL",
        layers: { static: { ok: false, duration_ms: 3 } },
        errors: [{ layer: "static", code: "CODE_INVALID", message: "未找到入口类 MainRule" }],
      },
    );
    const info = dryRunErrorInfo(error);
    expect(info.summary).toContain("运行检查未通过");
    expect(info.summary).toContain("策略缺少入口类");
    expect(info.summary).not.toContain("API ");
    expect(info.report?.errors).toHaveLength(1);
    expect(isDryRunFailure(error)).toBe(true);
  });

  it("503/504：使用固定中文文案与下一步，不透传底层异常", () => {
    const unavailable = dryRunErrorInfo(
      new StrategyApiError("validation worker not running", 503, "STRATEGY_DRY_RUN_UNAVAILABLE"),
    );
    expect(unavailable.summary).toBe("运行检查服务不可用");
    expect(unavailable.hint).toContain("已安全拒绝");
    expect(unavailable.report).toBeNull();

    const timeout = dryRunErrorInfo(
      new StrategyApiError("worker timeout", 504, "STRATEGY_DRY_RUN_TIMEOUT"),
    );
    expect(timeout.summary).toBe("运行检查超时");
    expect(timeout.hint).toContain("死循环");

    expect(isDryRunFailure(new StrategyApiError("busy", 429, "STRATEGY_DRY_RUN_BUSY"))).toBe(
      true,
    );
    expect(isDryRunFailure(new StrategyApiError("bad", 400, "OTHER"))).toBe(false);
  });

  it("保存/启动通用错误：不展示 API 原文，取消/超时有专门文案", () => {
    const raw = new StrategyApiError(
      "API /api/strategies/x -> 500: traceback...",
      500,
      null,
    );
    expect(operationErrorMessage(raw, "保存失败，请稍后重试。")).toBe("保存失败，请稍后重试。");
    expect(operationErrorMessage(new ApiAbortError("/dry-run"), "保存失败")).toBe("操作已取消");
    expect(operationErrorMessage(new ApiTimeoutError("/dry-run", 60_000), "保存失败")).toContain(
      "请求超时",
    );
    expect(operationErrorMessage(new Error("boom"), "启动失败，请稍后重试。")).toBe(
      "启动失败，请稍后重试。",
    );
  });
});

describe("运行检查文案", () => {
  it("层/动作/状态中文映射，未知值回退原文", () => {
    expect(verdictLabel("PASS")).toBe("检查通过");
    expect(verdictLabel("FAIL")).toBe("检查未通过");
    expect(layerLabel("simulation")).toBe("样例模拟");
    expect(layerLabel("custom")).toBe("custom");    expect(
      actionLabel({
        symbol: "rb",
        rule_id: "main",
        action: "OPEN",
        direction: "LONG",
        quantity: "1",
        status: "EXECUTED",
        reason: null,
        intent_key: "k",
      }),
    ).toBe("开仓 多");
    expect(actionStatusLabel("EXECUTED")).toBe("已模拟成交");
    expect(actionStatusLabel("WEIRD")).toBe("WEIRD");
  });

  it("失败明细给出可操作的下一步：入口映射优先，其余按层提示", () => {
    expect(
      dryRunErrorsNextStep([
        { layer: "static", code: "CODE_INVALID", message: "未找到入口类 MainRule" },
      ]),
    ).toContain("入口类与 PLAN");
    expect(
      dryRunErrorsNextStep([{ layer: "sandbox", code: "SANDBOX_ERROR", message: "执行超时" }]),
    ).toContain("抛异常、超时");
    expect(
      dryRunErrorsNextStep([
        { layer: "simulation", code: "RISK_DENIED", message: "保证金超限" },
      ]),
    ).toContain("风控配置");
    expect(dryRunErrorsNextStep([])).toContain("按上方错误");
  });
});
