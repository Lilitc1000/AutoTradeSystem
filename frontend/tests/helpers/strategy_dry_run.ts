/** 策略 dry-run 响应共享 fixture（单测/E2E 同源）。
 *
 *  语义：
 *  - `DRY_RUN_PASS` 为 CODE 策略静态+sandbox+模拟全通过的完整响应；
 *  - `DRY_RUN_FAIL` 为后端 422 结构化 detail（静态层失败）。
 *  两处只验证前端渲染/错误映射，响应体保持一致，避免各 spec 手抄后漂移。
 */

export const DRY_RUN_PASS = {
  ok: true,
  verdict: "PASS",
  code: null,
  message: "",
  layers: {
    static: { ok: true, duration_ms: 5, warnings: [] },
    sandbox: { ok: true, worker_started: true, empty_run_ok: true, duration_ms: 120 },
    simulation: {
      ok: true,
      bars: 48,
      symbols: ["rb"],
      timeframes: ["15m", "1m"],
      intents: 1,
      fills: 1,
      rejected: 0,
      duration_ms: 200,
    },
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
      intent_key: "intent-1",
    },
  ],
  logs: [{ level: "INFO", message: "样例模拟完成" }],
  errors: [],
  duration_ms: 330,
  sample: {
    profile: "default",
    simulated: true,
    symbols: ["rb"],
    timeframes: ["15m", "1m"],
    contracts: ["rb2601"],
    bars: 48,
  },
};

export const DRY_RUN_FAIL = {
  detail: {
    code: "STRATEGY_DRY_RUN_FAILED",
    message: "静态检查未通过：策略缺少入口类",
    context: {
      verdict: "FAIL",
      layer: "static",
      layers: { static: { ok: false, duration_ms: 3, warnings: [] } },
      actions: [],
      logs: [{ level: "ERROR", message: "入口类缺失" }],
      errors: [{ layer: "static", code: "CODE_INVALID", message: "未找到入口类 MainRule" }],
      duration_ms: 3,
      sample: null,
    },
  },
};
