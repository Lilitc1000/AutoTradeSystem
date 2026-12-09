/** 回测扫描共享 fixture：扫描必须绑定 CODE 策略版本，IR/LEGACY/旧内置任务不可扫描。
 *  单测与 E2E 共用同一份版本结构，避免各处手写同名 STRATEGY_DETAIL 重复。
 */

export const SCAN_STRATEGY_ID = "strat-scan";

/** CODE 策略详情（`GET /api/strategies/:id`）；默认版本 1 但当前版本 2，
 *  用于验证扫描按 run.param_version 精确匹配历史版本而不是一律取当前版本。 */
export function scanStrategyDetail(strategyId: string = SCAN_STRATEGY_ID) {
  return {
    id: 1,
    strategy_id: strategyId,
    name: "默认趋势策略",
    type: "USER",
    universe: ["rb"],
    status: "ACTIVE",
    created_at: "2026-11-15T00:00:00",
    current_version: 2,
    kind: "CODE" as const,
    runnable: true,
    code: "class S: pass",
    params_schema: {},
    versions: [
      {
        version: 1,
        kind: "CODE" as const,
        params: { fast_window: 10, slow_window: 30, atr_window: 20 },
        code: "class S: pass",
        code_hash: null,
        params_schema: {},
        changelog: "",
        created_at: "2026-11-15T00:00:00",
        runnable: true,
      },
    ],
  };
}
