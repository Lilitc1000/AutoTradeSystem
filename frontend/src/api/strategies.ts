/** 策略库 API：策略/版本/实例/日志。
 *
 *  契约真相源：`GET /api/strategies` 系列（`docs/features/strategies.md` 版本指针/删除规则）。
 *  - 列表 `GET /api/strategies?scope=mine|all&owner_id=`；admin 默认 mine。
 *  - 错误体为 `{detail:{code,message,context}}`：保留 code 供页面做中文映射，
 *    不把 API 原文直接展示给用户。
 */

import { LONG_REQUEST_TIMEOUT_MS } from "./client";
import { createApiRequester, queryString } from "./request";
import type { StrategyPlan } from "../lib/strategy_ir";
import type { InstanceUniverseResponse } from "../lib/instanceUniverse";
import type { RollingPreviewResponse, RollingUniversePolicy } from "../lib/rollingUniverse";

export type { InstanceUniverseResponse } from "../lib/instanceUniverse";
export type { RollingPreviewResponse, RollingUniversePolicy } from "../lib/rollingUniverse";

/** 共享 PLAN 类型：生成逻辑与契约类型单一来源（lib/strategy_ir 为纯函数层）。 */
export type { StrategyPlan, StrategyPlanRule } from "../lib/strategy_ir";

export interface InstanceSummary {
  total: number;
  running: number;
  mixed: boolean;
  status: "running" | "stopped" | "mixed";
}

export interface StrategyBrief {
  id: number;
  strategy_id: string;
  /** C10/C11：归属用户；username 由后端补充用于展示，不直接显示数字 ID。 */
  owner_id?: number | null;
  owner_username?: string | null;
  name: string;
  type: string;
  universe: string[];
  status: string;
  created_at: string;
  /** C10：当前默认版本指针；无版本时为 null。 */
  current_version?: number | null;
  /** C10：该策略全部实例的聚合状态。 */
  instance_summary?: InstanceSummary;
  /** C10：以最新版本创建时间派生。 */
  updated_at?: string;
  /** R-22/R-24：来自常用策略模板的默认副本；直接创建的自定义策略为 null。 */
  source_template_key?: string | null;
  /** 可运行性提示；列表接口当前不一定返回，页面按需拉详情补齐。 */
  kind?: StrategyKind;
  runnable?: boolean;
}

/** R-24：常用策略模板（`GET /api/strategies/templates`）。
 *  模板是后端单一真相源（INV-B7-S06）：前端不内置模板 code/schema/清单，
 *  响应也不包含 code，创建时由服务端注入。
 *  后端注册表字段名为 `key`（`default_strategies.public_dict`）；这里归一化为
 *  `id` 供选择器使用，同时保留 `key` 以对接任务契约里的 `id` 写法。 */
export interface StrategyTemplate {
  id: string;
  key?: string;
  name: string;
  description: string;
  params_schema: Record<string, unknown>;
  default_params: Record<string, unknown>;
}

interface StrategyTemplateRaw {
  key?: string;
  name?: string;
  description?: string;
  params_schema?: Record<string, unknown>;
  default_params?: Record<string, unknown>;
}

/** 版本类型；LEGACY 只读（不可创建实例/回测/启动）。 */
export type StrategyKind = "IR" | "CODE" | "LEGACY";

/** 后端 `_rule_summaries` 的展示摘要；前端不反向解析 PLAN/IR。 */
export interface StrategyRuleSummary {
  id: string;
  name: string;
  summary: string;
  enabled: boolean;
  execution: { timeframe: string | null; mode: string };
  evaluate_on: string[] | null;
  timeframes: string[] | null;
  symbols: string[] | null;
  actions: string[];
  state_count: number | null;
  chain: string | null;
}

export interface StrategyVersion {
  version: number;
  /** IR/CODE/LEGACY；旧后端缺省按 LEGACY 处理。 */
  kind?: StrategyKind;
  params: Record<string, unknown>;
  code: string;
  code_hash: string | null;
  params_schema: Record<string, unknown>;
  changelog: string;
  created_at: string;
  plan?: StrategyPlan | null;
  plan_schema_version?: number | null;
  plan_hash?: string | null;
  plan_source?: "form_generated" | "custom_code" | null;
  ir?: Record<string, unknown> | null;
  ir_schema_version?: number | null;
  compiled_hash?: string | null;
  preset_ref?: Record<string, unknown> | null;
  /** CODE 入口映射（rule_id → 类名），后端持久化；IR/LEGACY 为 null。 */
  code_entrypoints?: Record<string, string> | null;
  runnable?: boolean;
  rules?: StrategyRuleSummary[];
  rule_chain?: string[];
  /** 版本级品种来源：auto_turnover 表示自动跟踪；旧响应/手动为 symbols 或缺失。 */
  universe_mode?: "symbols" | "auto_turnover" | string | null;
  universe_policy?: RollingUniversePolicy | null;
  policy_hash?: string | null;
  dynamic_required_data?: boolean;
}

/** §8.2.2：生效上限；null = 显式关闭该维度。 */
export interface RiskLimits {
  max_symbol_margin_pct: string | null;
  max_total_margin_pct: string | null;
}

export interface StrategyDetail extends StrategyBrief {
  code: string;
  params_schema: Record<string, unknown>;
  versions: StrategyVersion[];
  /** C11：顶层 code/params_schema 与 current_version 对应。 */
  current_version?: number | null;
  risk_limits?: RiskLimits;
  risk_source?: "version" | "default";
  /** C11：任一实例 STARTING/RECOVERING/RUNNING 时为 false（风控只读）。 */
  risk_editable?: boolean;
  /** 当前版本契约快照；LEGACY 为 null 且 runnable=false。 */
  kind?: StrategyKind;
  plan?: StrategyPlan | null;
  plan_schema_version?: number | null;
  plan_hash?: string | null;
  plan_source?: "form_generated" | "custom_code" | null;
  ir?: Record<string, unknown> | null;
  ir_schema_version?: number | null;
  compiled_hash?: string | null;
  preset_ref?: Record<string, unknown> | null;
  code_entrypoints?: Record<string, string> | null;
  runnable?: boolean;
  rules?: StrategyRuleSummary[];
  rule_chain?: string[];
  /** 当前版本品种来源与冻结的自动跟踪条件；手动/旧响应缺省。 */
  universe_mode?: "symbols" | "auto_turnover" | string | null;
  universe_policy?: RollingUniversePolicy | null;
  policy_hash?: string | null;
  dynamic_required_data?: boolean;
}

export interface StrategyInstance {
  instance_id: string;
  strategy_pk: number;
  strategy_version_pk: number | null;
  param_version: number;
  /** B-016：启动时绑定的交易账号；NULL = 未绑定（历史实例/从未启动）。 */
  account_id: number | null;
  /** 启动时账号环境的快照（SIM/LIVE）；仅展示，权限判定以服务端实时计算为准。 */
  execution_environment: "SIM" | "LIVE" | null;
  bound_at: string | null;
  status: string;
  subscriptions: { symbol: string; interval: string }[];
  capital_slice: string;
  slice_peak: string;
  daily_pnl: string;
  state: Record<string, unknown>;
  /** §8.2.7：实例启动时冻结的 R-10 配置（只读；null = 从未启动）。 */
  risk_limits?: Record<string, unknown> | null;
  last_bar_ts: string | null;
  last_heartbeat_at: string | null;
  last_error: string | null;
  /** 品种来源：auto_turnover 时由实例跟踪名单维护订阅；旧响应缺省按手动处理。 */
  universe_mode?: "symbols" | "auto_turnover" | string | null;
  /** 实例名单摘要状态（自动跟踪实例由后端派生）。 */
  universe_status?: string | null;
  runtime_config?: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
}

export interface StrategyLogItem {
  ts: string;
  level: string;
  message: string;
}

/** IR 创建（表单生成 PLAN+IR；`mode` 按后端归一化约定用大写）。 */
export interface StrategyIrCreatePayload {
  name: string;
  mode: "IR";
  plan: StrategyPlan;
  ir: Record<string, unknown>;
  universe: string[];
  params_schema?: Record<string, unknown>;
  params?: Record<string, unknown>;
}

/** 自定义代码创建（CODE = PLAN + entrypoints + source_code）。
 *
 *  `entrypoints` 在请求体里按契约放在 `code.entrypoints`（key = PLAN rule id），
 *  由 `createCode()` 统一包装；调用方只传语义上的 entrypoints 映射。
 */
export interface StrategyCodeCreatePayload {
  name: string;
  mode: "CODE";
  plan: StrategyPlan;
  entrypoints: Record<string, string>;
  source_code: string;
  params_schema: Record<string, unknown>;
  params: Record<string, unknown>;
}

/** 常用模板创建：沿用 R-24；后端为模板注入 code 并按表单自动生成 PLAN（kind=CODE）。
 *  自动跟踪模板：universe 为空，额外提交 universe_policy；静态模板保持手动 universe。 */
export interface StrategyTemplateCreatePayload {
  template_key: string;
  name: string;
  universe: string[];
  universe_policy?: RollingUniversePolicy;
  params: Record<string, unknown>;
}

/** IR 新版本（PLAN/IR 必填，不得带代码）。 */
export interface StrategyIrVersionPayload {
  mode: "IR";
  plan: StrategyPlan;
  ir: Record<string, unknown>;
  /** IR 的 params_schema 以后端规范化为准，前端不重复提交（避免 risk 保留键不一致）。 */
  params: Record<string, unknown>;
  changelog: string;
}

/** CODE 新版本（PLAN + source_code + code.entrypoints）。 */
export interface StrategyCodeVersionPayload {
  mode: "CODE";
  plan: StrategyPlan;
  source_code: string;
  entrypoints: Record<string, string>;
  params_schema: Record<string, unknown>;
  params: Record<string, unknown>;
  changelog: string;
}

/** 新契约版本只支持 IR/CODE；LEGACY 只读，不走本类型。 */
export type StrategyVersionPayload = StrategyIrVersionPayload | StrategyCodeVersionPayload;

export interface StrategyInstancePayload {
  version: number;
  /** 可省略，由后端按 PLAN universe × (evaluation ∪ execution) 推导；
   *  显式传入必须与 PLAN 一致，否则 422。 */
  subscriptions?: { symbol: string; interval: string }[];
  capital_slice: string;
}

export interface StrategyListOptions {
  /** 普通用户只能 mine；admin 默认 mine，`all` 才全量。 */
  scope?: "mine" | "all";
  /** admin 指定用户；普通用户传了也会被后端忽略。 */
  owner_id?: number | null;
}

/** C15：批量启停结果；部分失败为 207 `{ok:false, results, failed}`。 */
export interface StrategyBulkFailure {
  instance_id: string;
  code: string;
  message: string;
}

export interface StrategyBulkResult {
  ok?: boolean;
  results: { instance_id: string; status: string }[];
  failed?: StrategyBulkFailure[];
}

/* ---------------- 状态/事件/校验 ---------------- */

export interface PlanValidateResponse {
  valid: boolean;
  normalized_plan: StrategyPlan;
  plan_hash: string;
  warnings: { code?: string; message?: string; path?: string }[];
  required_data?: { symbol: string; timeframe: string }[];
}

export interface IrValidateResponse extends PlanValidateResponse {
  normalized_ir: Record<string, unknown>;
  ir_schema_version?: number;
  compiled_hash: string;
  preset_ref?: Record<string, unknown> | null;
}

/** 每品种单规则状态；字段为 null 表示未声明（declared=false）。 */
export interface SymbolRuleState {
  machine_state: string | null;
  phase: string | null;
  reason: string | null;
  error_state: string;
  data_gap: boolean;
  last_bars: Record<string, string>;
  /** CTP-C：本次/最近评估的 bar 来源（ctp|tq|tq_fallback）；旧响应/CUSTOM 未声明时缺失。 */
  bar_source?: string | null;
  /** CTP-E：最近一根 bar 的来源/时间；后端并行补齐，旧响应缺失时为 undefined。 */
  last_bar_source?: string | null;
  last_bar_ts?: string | null;
  /** CTP-E：bar 源暂停原因码（如 BAR_SOURCE_UNAVAILABLE）；无暂停为 null/缺失。 */
  bar_blocked_reason?: string | null;
  last_event_seq: number;
  updated_at: string | null;
}

export interface SymbolOwnership {
  account_id: number | null;
  symbol: string;
  contract: string;
  rule_id: string;
  direction: string;
  opened_qty: string;
  remaining_qty: string;
  acquired_at: string | null;
  release_reason: string | null;
}

export interface SymbolPosition {
  contract: string;
  direction: string;
  quantity: string;
  rule_id: string;
}

export interface SymbolState {
  ownership: SymbolOwnership | null;
  position: SymbolPosition | null;
  data_gap: boolean;
  last_bars: Record<string, string>;
  /** CTP-C：品种级 bar 来源；规则级优先。缺失表示未声明，不得伪造。 */
  bar_source?: string | null;
  /** CTP-E：品种级最近 bar 来源/时间与暂停原因；规则级优先，旧响应缺失不伪造。 */
  last_bar_source?: string | null;
  last_bar_ts?: string | null;
  bar_blocked_reason?: string | null;
  rules: Record<string, SymbolRuleState>;
  /** 键为 `rule_id.field`；值为 false 表示该字段未声明。 */
  declared: Record<string, boolean>;
  updated_at: string | null;
  /** 单规则品种的便捷字段（多规则时不存在，不得当全局阶段）。 */
  phase?: string | null;
  reason?: string | null;
}

export interface InstanceStateResponse {
  instance_id: string;
  strategy_id: string;
  schema_version: number;
  status: string;
  runtime_kind: string | null;
  plan_source: "form_generated" | "custom_code" | null;
  last_event_seq: number;
  heartbeat_at: string | null;
  updated_at: string | null;
  source: "redis" | "db";
  symbols: Record<string, SymbolState>;
}

export interface StrategyStateEvent {
  schema_version?: number;
  instance_id?: string;
  seq: number;
  event_type: string;
  severity: string;
  ts: string | null;
  bar_close_ts: string | null;
  symbol: string | null;
  rule_id: string | null;
  timeframe: string | null;
  account_id?: number | null;
  payload: Record<string, unknown>;
  reason: string | null;
  /** 回测 Parquet 额外列；实盘事件没有。 */
  machine_state?: string | null;
  phase?: string | null;
  intent_id?: string | null;
  intent_status?: string | null;
}

export interface InstanceEventsResponse {
  items: StrategyStateEvent[];
  has_more: boolean;
  next_seq: number;
}

/** B-02 P2c：活动 resting LIMIT 挂单（PENDING/EXECUTING/UNKNOWN）。 */
export interface RestingOrderView {
  intent_id: string;
  intent_key: string;
  rule_id: string;
  symbol: string;
  contract: string;
  direction: string;
  action: string;
  order_kind: "RESTING_LIMIT";
  status: "PENDING" | "EXECUTING" | "UNKNOWN";
  quantity_mode: string;
  requested_lots: number | null;
  limit_price: string | null;
  ttl_bars: number | null;
  ttl_remaining: number | null;
  client_order_id: string | null;
  order_ids: string | null;
  cancel_requested_at: string | null;
  cancel_reason: string | null;
  error_code: string | null;
  reason: string | null;
  signal_bar_close_ts: string | null;
  signal_bar_close: string | null;
  signal_timeframe: string;
  execution_timeframe: string;
  execution_open_ts: string | null;
  bar_source: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface RestingOrdersResponse {
  instance_id: string;
  strategy_id: string;
  items: RestingOrderView[];
  count: number;
}

/* ---------------- 运行检查（dry-run） ---------------- */

/** 运行检查错误码（后端 `{detail:{code,message,context}}`）；413/429/503/504 由后端映射。 */
export type StrategyDryRunErrorCode =
  | "STRATEGY_DRY_RUN_FAILED"
  | "STRATEGY_DRY_RUN_TOO_LARGE"
  | "STRATEGY_DRY_RUN_BUSY"
  | "STRATEGY_DRY_RUN_UNAVAILABLE"
  | "STRATEGY_DRY_RUN_TIMEOUT"
  | "STRATEGY_NOT_FOUND"
  | "DRY_RUN_INPUT_CONFLICT"
  | "DRY_RUN_INPUT_INVALID"
  | "DRY_RUN_SAMPLE_UNAVAILABLE"
  | "DRY_RUN_REPLAY_ERROR"
  | "DRY_RUN_INTERNAL_ERROR";

/** 已保存版本：服务端按 owner/admin 鉴权读取版本快照（不执行前端草稿）。 */
export interface StrategyDryRunSavedInput {
  strategy_id: string;
  version: number;
  sample_profile?: "default" | "minimal";
}

/** 草稿：详情页“运行检查”用编辑中的内容，不落库；与保存 payload 同源构造。 */
export interface StrategyDryRunDraftInput {
  mode: "IR" | "CODE";
  plan: StrategyPlan;
  ir?: Record<string, unknown> | null;
  source_code?: string;
  code?: { entrypoints: Record<string, string> } | null;
  params_schema?: Record<string, unknown>;
  params?: Record<string, unknown>;
  runtime_config?: Record<string, unknown> | null;
  sample_profile?: "default" | "minimal";
}

/** 二选一：已保存版本或草稿；同时提交会被后端 422 `DRY_RUN_INPUT_CONFLICT` 拒绝。 */
export type StrategyDryRunRequest = StrategyDryRunSavedInput | StrategyDryRunDraftInput;

export interface DryRunLayerResult {
  ok: boolean;
  duration_ms: number;
  /** 层内明细：static.warnings / sandbox.worker_started / simulation.bars 等。 */
  [key: string]: unknown;
}

export interface DryRunErrorItem {
  layer: string;
  code: string;
  message: string;
  path?: string;
  symbol?: string;
  rule_id?: string;
  bar_ts?: string;
}

export interface DryRunActionItem {
  symbol: string;
  rule_id: string;
  action: string;
  direction: string;
  quantity: string;
  status: string;
  reason: string | null;
  intent_key: string;
  error_code?: string;
}

export interface DryRunLogItem {
  level: string;
  message: string;
  [key: string]: unknown;
}

export interface DryRunSample {
  profile?: string;
  simulated?: boolean;
  symbols?: string[];
  timeframes?: string[];
  contracts?: string[];
  bars?: number;
  [key: string]: unknown;
}

/** 200 成功响应；失败时同一结构在错误体的 `context` 中（`verdict=FAIL`）。 */
export interface StrategyDryRunResponse {
  ok: boolean;
  verdict: string;
  code?: string | null;
  message?: string;
  layers: Record<string, DryRunLayerResult>;
  actions: DryRunActionItem[];
  logs: DryRunLogItem[];
  errors: DryRunErrorItem[];
  duration_ms: number;
  sample: DryRunSample | null;
}

/** C10–C15 结构化错误：code 用于页面中文映射，message 为后端中文业务提示。 */
export class StrategyApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly context: Record<string, unknown> | null;
  /** JSON Pointer（如 /rules/0/conditions/args/1/left/tf），用于定位字段。 */
  readonly path: string | null;

  constructor(message: string, status: number, code: string | null = null, context: Record<string, unknown> | null = null, path: string | null = null) {
    super(message);
    this.name = "StrategyApiError";
    this.status = status;
    this.code = code;
    this.context = context;
    this.path = path;
  }
}

function _errorMessage(
  text: string,
  status: number,
  path: string,
): {
  message: string;
  code: string | null;
  context: Record<string, unknown> | null;
  pointer: string | null;
} {
  const fallback = `API ${path} -> ${status}: ${text.slice(0, 300)}`;
  try {
    const body = JSON.parse(text) as { detail?: unknown };
    const detail = body.detail;
    if (typeof detail === "string") {
      return { message: detail, code: null, context: null, pointer: null };
    }
    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      const structured = detail as {
        code?: unknown;
        message?: unknown;
        context?: unknown;
        path?: unknown;
      };
      return {
        message: typeof structured.message === "string" ? structured.message : fallback,
        code: typeof structured.code === "string" ? structured.code : null,
        context: structured.context && typeof structured.context === "object" ? (structured.context as Record<string, unknown>) : null,
        pointer: typeof structured.path === "string" ? structured.path : null,
      };
    }
    if (Array.isArray(detail)) {
      // FastAPI 422 字段错误：保留 msg，交页面翻译。
      const parts = detail
        .map((item) => (item && typeof item === "object" && typeof (item as { msg?: unknown }).msg === "string" ? (item as { msg: string }).msg : null))
        .filter((item): item is string => item !== null);
      return { message: parts.join("；") || fallback, code: null, context: null, pointer: null };
    }
  } catch {
    // 非 JSON：保留原文
  }
  return { message: fallback, code: null, context: null, pointer: null };
}

/** 策略域 request：结构化错误保留 code/context/path 供页面映射中文。 */
const req = createApiRequester("/api/strategies", {
  parseError: (path) => (status, text) => {
    const parsed = _errorMessage(text, status, path);
    return new StrategyApiError(parsed.message, status, parsed.code, parsed.context, parsed.pointer);
  },
});

/** 公共跟踪名单预览/目录：与策略域共用错误解析（detail 结构化，供页面按 code 映射）。 */
const universeReq = createApiRequester("/api/universe", {
  parseError: (path) => (status, text) => {
    const parsed = _errorMessage(text, status, `/api/universe${path}`);
    return new StrategyApiError(parsed.message, status, parsed.code, parsed.context, parsed.pointer);
  },
});

export const strategiesApi = {
  list: (options?: StrategyListOptions) =>
    req<{ strategies: StrategyBrief[] }>(
      "GET",
      queryString({
        scope: options?.scope,
        owner_id: options?.owner_id ?? undefined,
      }),
    ),
  /** R-24：常用策略清单只来自后端 `{templates}`；把后端 `key` 归一化为 `id`。 */
  templates: async (): Promise<StrategyTemplate[]> => {
    const resp = await req<{ templates: StrategyTemplateRaw[] }>("GET", "/templates");
    const raw = resp.templates;
    const out: StrategyTemplate[] = [];
    for (const item of raw) {
      const id = String(item.key ?? "").trim();
      if (!id) continue;
      out.push({
        id,
        ...(item.key ? { key: item.key } : {}),
        name: item.name || id,
        description: item.description ?? "",
        params_schema: item.params_schema ?? {},
        default_params: item.default_params ?? {},
      });
    }
    return out;
  },
  get: (strategyId: string) => req<StrategyDetail>("GET", `/${encodeURIComponent(strategyId)}`),
  /** IR 创建（PLAN 必填，前端构造结构化 IR）。 */
  createIr: (payload: StrategyIrCreatePayload) => req<StrategyDetail>("POST", "", payload, { timeoutMs: LONG_REQUEST_TIMEOUT_MS }),
  /** CODE 创建（PLAN + source_code + code.entrypoints）。 */
  createCode: (payload: StrategyCodeCreatePayload) =>
    req<StrategyDetail>(
      "POST",
      "",
      {
        name: payload.name,
        mode: payload.mode,
        plan: payload.plan,
        source_code: payload.source_code,
        code: { entrypoints: payload.entrypoints },
        params_schema: payload.params_schema,
        params: payload.params,
      },
      { timeoutMs: LONG_REQUEST_TIMEOUT_MS },
    ),
  /** R-24：常用策略创建（服务端注入模板 code/schema，并按表单生成 PLAN）。 */
  createFromTemplate: (payload: StrategyTemplateCreatePayload) => req<StrategyDetail>("POST", "", payload, { timeoutMs: LONG_REQUEST_TIMEOUT_MS }),
  /** PLAN 校验（不写库）；CODE 可传 entrypoints 校验 key 集合一致。 */
  planValidate: (plan: StrategyPlan, mode: "ir" | "custom_code", entrypoints?: Record<string, string>) =>
    req<PlanValidateResponse>("POST", "/plan/validate", { plan, mode, ...(entrypoints ? { entrypoints } : {}) }, { timeoutMs: LONG_REQUEST_TIMEOUT_MS }),
  /** IR 校验/编译（并校验 PLAN 一致性）。 */
  irValidate: (plan: StrategyPlan, ir: Record<string, unknown>, paramsSchema?: Record<string, unknown>) =>
    req<IrValidateResponse>(
      "POST",
      "/ir/validate",
      {
        plan,
        ir,
        ...(paramsSchema ? { params_schema: paramsSchema } : {}),
      },
      { timeoutMs: LONG_REQUEST_TIMEOUT_MS },
    ),
  /** 保存新版本：IR 不发 code；CODE 的 entrypoints 按契约包进 `code.entrypoints`。 */
  addVersion: (strategyId: string, payload: StrategyVersionPayload) => {
    const body =
      payload.mode === "CODE"
        ? {
            mode: payload.mode,
            plan: payload.plan,
            source_code: payload.source_code,
            code: { entrypoints: payload.entrypoints },
            params_schema: payload.params_schema,
            params: payload.params,
            changelog: payload.changelog,
          }
        : {
            mode: payload.mode,
            plan: payload.plan,
            ir: payload.ir,
            params: payload.params,
            changelog: payload.changelog,
          };
    return req<StrategyDetail>("POST", `/${encodeURIComponent(strategyId)}/versions`, body, {
      timeoutMs: LONG_REQUEST_TIMEOUT_MS,
    });
  },
  /** R-09：运行检查（dry-run）——已保存版本或草稿二选一。
   *  后端先静态检查再进真实 bwrap 沙箱，并跑确定性样例模拟；失败 fail-closed。
   *  长请求：前端 60s 超时，避免先于后端总预算（20s）超时；调用方可传 signal 取消。 */
  dryRun: (payload: StrategyDryRunRequest, options: { signal?: AbortSignal } = {}) =>
    req<StrategyDryRunResponse>("POST", "/dry-run", payload, {
      signal: options.signal,
      timeoutMs: LONG_REQUEST_TIMEOUT_MS,
    }),
  instances: () => req<{ instances: StrategyInstance[] }>("GET", "/instances"),
  /** 自动跟踪参考名单预览（只读、不落库）；取消/卸载时由调用方 abort。 */
  universePreview: (policy: RollingUniversePolicy, options: { signal?: AbortSignal } = {}) =>
    universeReq<RollingPreviewResponse>("POST", "/preview", { policy }, { signal: options.signal }),
  /** 实例跟踪名单状态（active/exit_only/staged/pending/released）；只信接口，不由订阅推导。 */
  instanceUniverse: (instanceId: string, signal?: AbortSignal) =>
    req<InstanceUniverseResponse>("GET", `/instances/${encodeURIComponent(instanceId)}/universe`, undefined, { signal }),
  /** 实例当前态（每品种/规则的 phase/reason/持仓；缺失字段 declared=false）。 */
  instanceState: (strategyId: string, instanceId: string, symbol?: string, signal?: AbortSignal) => {
    return req<InstanceStateResponse>(
      "GET",
      `/${encodeURIComponent(strategyId)}/instances/${encodeURIComponent(instanceId)}/state${queryString({ symbol })}`,
      undefined,
      { signal },
    );
  },
  /** 实例状态事件（按 seq 升序；前端时间线展示时再倒序）。 */
  instanceEvents: (
    instanceId: string,
    options: {
      symbol?: string;
      type?: string;
      limit?: number;
      sinceSeq?: number;
      signal?: AbortSignal;
    } = {},
  ) => {
    return req<InstanceEventsResponse>(
      "GET",
      `/instances/${encodeURIComponent(instanceId)}/events${queryString({
        symbol: options.symbol,
        type: options.type,
        limit: options.limit,
        since_seq: options.sinceSeq,
      })}`,
      undefined,
      { signal: options.signal },
    );
  },
  /** 当前活动 resting LIMIT 挂单（PENDING/EXECUTING/UNKNOWN；终态不返回）。 */
  instanceRestingOrders: (instanceId: string, options: { symbol?: string; signal?: AbortSignal } = {}) => {
    return req<RestingOrdersResponse>(
      "GET",
      `/instances/${encodeURIComponent(instanceId)}/resting-orders${queryString({ symbol: options.symbol })}`,
      undefined,
      { signal: options.signal },
    );
  },
  createInstance: (strategyId: string, payload: StrategyInstancePayload) =>
    req<StrategyInstance>("POST", `/${encodeURIComponent(strategyId)}/instances`, payload),
  start: (instanceId: string) => req<StrategyInstance>("POST", `/instances/${encodeURIComponent(instanceId)}/start`),
  stop: (instanceId: string) => req<StrategyInstance>("POST", `/instances/${encodeURIComponent(instanceId)}/stop`),
  logs: (instanceId: string, limit = 200, signal?: AbortSignal) =>
    req<{ logs: StrategyLogItem[] }>("GET", `/instances/${encodeURIComponent(instanceId)}/logs?limit=${limit}`, undefined, { signal }),
  /** C12：切换默认版本（运行中实例返回 409 INSTANCE_RUNNING）。 */
  switchVersion: (strategyId: string, version: number) =>
    req<StrategyDetail>("PUT", `/${encodeURIComponent(strategyId)}/current-version`, {
      version,
    }),
  /** C13：删除版本（被实例/回测引用/当前版本/最后一版返回 409）。 */
  deleteVersion: (strategyId: string, version: number) => req<{ ok: boolean }>("DELETE", `/${encodeURIComponent(strategyId)}/versions/${version}`),
  /** C14：删除策略（有实例/回测记录返回 409）。 */
  deleteStrategy: (strategyId: string) => req<{ ok: boolean }>("DELETE", `/${encodeURIComponent(strategyId)}`),
  /** C15：批量启动/停止该策略全部实例；部分失败 207 `ok:false`。 */
  startStrategy: (strategyId: string) => req<StrategyBulkResult>("POST", `/${encodeURIComponent(strategyId)}/start`),
  stopStrategy: (strategyId: string) => req<StrategyBulkResult>("POST", `/${encodeURIComponent(strategyId)}/stop`),
};
