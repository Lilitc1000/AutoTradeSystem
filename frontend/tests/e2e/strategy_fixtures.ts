/** 策略编辑器/详情 E2E 共享 fixture（CODE 策略版本与详情）。
 *
 *  只承载两个 spec 完全一致的响应骨架；`params/params_schema/code` 由调用方注入，
 *  保留各 spec 对控件类型、超长源码等差异，避免把不同断言前提硬合并。
 */

export const STRATEGY_PLAN = {
  schema_version: 1,
  source: "custom_code",
  universe: { mode: "symbols", symbols: ["rb"] },
  timeframes: { execution: "1m", evaluation: ["15m"] },
  rules: [
    { id: "main", name: "主规则", summary: "主规则", execution: { timeframe: "1m", mode: "next_open" } },
  ],
};

export function strategyVersion(
  params: Record<string, unknown>,
  paramSchema: Record<string, unknown>,
  code: string,
): Record<string, unknown> {
  return {
    version: 1,
    kind: "CODE",
    params,
    code,
    code_hash: "abcdef1234567890",
    params_schema: paramSchema,
    changelog: "初始版本",
    created_at: "2026-11-15T09:00:00",
    plan_source: "custom_code",
    code_entrypoints: { main: "MainRule" },
    runnable: true,
    plan: STRATEGY_PLAN,
  };
}

export function codeStrategyDetail(
  params: Record<string, unknown>,
  paramSchema: Record<string, unknown>,
  code: string,
): Record<string, unknown> {
  return {
    id: 1,
    strategy_id: "editor-strat",
    name: "编辑器策略",
    type: "USER",
    universe: ["rb"],
    status: "ACTIVE",
    created_at: "2026-11-15T09:00:00",
    current_version: 1,
    kind: "CODE",
    runnable: true,
    plan_source: "custom_code",
    plan_schema_version: 1,
    plan_hash: "abcdef1234567890",
    compiled_hash: "1234567890abcdef",
    plan: STRATEGY_PLAN,
    ir: null,
    rules: [
      {
        id: "main",
        name: "主规则",
        summary: "主规则",
        enabled: true,
        execution: { timeframe: "1m", mode: "next_open" },
        evaluate_on: ["15m"],
        timeframes: ["15m"],
        symbols: null,
        actions: ["OPEN"],
        state_count: null,
        chain: null,
      },
    ],
    rule_chain: [],
    code,
    params_schema: paramSchema,
    versions: [strategyVersion(params, paramSchema, code)],
    code_entrypoints: { main: "MainRule" },
    risk_limits: { max_symbol_margin_pct: "0.30", max_total_margin_pct: "0.90" },
    risk_source: "version",
    risk_editable: true,
  };
}

export function strategyInstance(status: "RUNNING" | "STOPPED"): Record<string, unknown> {
  return {
    instance_id: "inst-editor-1",
    strategy_pk: 1,
    strategy_version_pk: 1,
    param_version: 1,
    account_id: null,
    execution_environment: null,
    bound_at: null,
    status,
    subscriptions: [{ symbol: "rb", interval: "15m" }],
    capital_slice: "1000000",
    slice_peak: "0",
    daily_pnl: "0",
    state: {},
    last_bar_ts: null,
    last_heartbeat_at: null,
    last_error: null,
    created_at: "2026-11-15T09:00:00",
    updated_at: "2026-11-15T10:00:00",
  };
}
