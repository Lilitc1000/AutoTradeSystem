/** 回测扫描共享 fixture：扫描绑定策略最新版本（current_version），IR/CODE 可扫描、LEGACY 不可扫描。
 *  单测与 E2E 共用同一份版本结构，避免各处手写同名 STRATEGY_DETAIL 重复。
 */

export const SCAN_STRATEGY_ID = "strat-scan";
/** IR 独立策略 id：与 CODE fixture 区分，避免默认断言被 IR 场景污染。 */
export const SCAN_IR_STRATEGY_ID = "strat-scan-ir";

export const SCAN_PARAMS_SCHEMA = {
  fast_window: { type: "int", label: "快速均线窗口", default: 12, min: 2 },
  slow_window: { type: "int", label: "慢速均线窗口", default: 34, min: 3 },
  atr_window: { type: "int", label: "ATR 窗口", default: 18, min: 2 },
  stop_multiplier: { type: "float", label: "止损 ATR 倍数", default: 2, min: 0.5, step: 0.1 },
};

export const SCAN_PARAMS = {
  fast_window: 10,
  slow_window: 30,
  atr_window: 20,
  stop_multiplier: 2,
};

/** IR 最新版本 PLAN：故意与报告默认（rb/day/day）不同，验证扫描固定取 PLAN 而非历史报告。 */
export const SCAN_IR_PLAN = {
  schema_version: 1,
  source: "form_generated",
  universe: { mode: "symbols", symbols: ["ag", "rb"] },
  timeframes: { execution: "3m", evaluation: ["15m", "60m"] },
  rules: [],
};

/** CODE 策略详情（`GET /api/strategies/:id`）；当前版本 2 为最新，v1 为历史版本。
 *  扫描必须按 current_version=2 取参数/schema/版本，而不是回测任务的 param_version=1。 */
export function scanStrategyDetail(
  strategyId: string = SCAN_STRATEGY_ID,
  kind: "CODE" | "IR" = "CODE",
) {
  return {
    id: 1,
    strategy_id: strategyId,
    name: "默认趋势策略",
    type: "USER",
    universe: ["rb"],
    status: "ACTIVE",
    created_at: "2026-11-15T00:00:00",
    current_version: 2,
    kind,
    runnable: true,
    code: "class S: pass",
    params_schema: SCAN_PARAMS_SCHEMA,
    params: SCAN_PARAMS,
    versions: [
      {
        version: 1,
        kind,
        params: { ...SCAN_PARAMS, fast_window: 8, slow_window: 26 },
        code: "class S: pass",
        code_hash: null,
        params_schema: SCAN_PARAMS_SCHEMA,
        changelog: "历史版本",
        created_at: "2026-11-15T00:00:00",
        runnable: true,
      },
      {
        version: 2,
        kind,
        params: SCAN_PARAMS,
        code: "class S: pass",
        code_hash: null,
        params_schema: SCAN_PARAMS_SCHEMA,
        changelog: "最新版本",
        created_at: "2026-11-16T00:00:00",
        runnable: true,
        // IR 扫描固定取最新版本 PLAN；CODE 版本不需要（保持原 fixture 形状）。
        ...(kind === "IR" ? { plan: SCAN_IR_PLAN } : {}),
      },
    ],
  };
}

/** IR 策略详情：最新版本 kind=IR 且 runnable，params_schema 保留 int 参数（可扫描）。
 *  使用独立 strategy_id，避免 CODE 默认 fixture 的断言被 IR 场景改变。 */
export function scanIrStrategyDetail() {
  return scanStrategyDetail(SCAN_IR_STRATEGY_ID, "IR");
}
