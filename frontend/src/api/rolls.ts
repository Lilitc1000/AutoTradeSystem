/** 换月计划 API（Wave RC-H，设计 §14.3/§14.4）：列表/详情/预检/创建/重试/人工解决/取消。
 *
 *  契约要点：
 *  - 金额/数量/成本字段均为字符串（Decimal 保精度）；无基准价时后端显式返回
 *    `"NOT_APPLICABLE"`，页面必须显示“不适用”而不是 0。
 *  - 错误体 `{detail:{code,message,context}}`：这里保留 detail 原文（含 JSON），
 *    主文案交 `lib/errors.errorText` 解析；409 预检阻断的 context（reasons/detail）
 *    由 `parseRollErrorDetail` + `blockedReasonList` 提取中文原因，页面不得直出 JSON。
 *  - 写操作语义：retry 仅 MANUAL_REQUIRED/RETRY_WAIT；manual-resolve 仅 MANUAL_REQUIRED
 *    且 reason 必填；cancel 仅未提交平旧（DETECTED/PRECHECK_OK/WAITING_EXEC_BAR）。
 *    dry_run=true 只返回预检结果（无副作用）；false 只创建计划，不直接下单。
 */

import { apiFetch } from "./client";

export type RollDirection = "LONG" | "SHORT";
export type RollLegType =
  | "CLOSE_OLD"
  | "OPEN_NEW"
  | "PROTECTIVE_CANCEL"
  | "PROTECTIVE_REBUILD";
export type RollLegGroup = "STRATEGY" | "MANUAL";
export type RollLegStatus =
  | "PENDING"
  | "SUBMITTED"
  | "PARTIAL"
  | "FILLED"
  | "REJECTED"
  | "CANCELLED"
  | "FAILED";
export type RollPlanStatus =
  | "DETECTED"
  | "PRECHECK_BLOCKED"
  | "PRECHECK_OK"
  | "WAITING_EXEC_BAR"
  | "PROTECTIVE_SUSPENDING"
  | "CLOSE_SUBMITTED"
  | "CLOSE_PARTIAL"
  | "CLOSE_FILLED"
  | "OPEN_SUBMITTED"
  | "OPEN_PARTIAL"
  | "OPEN_FILLED"
  | "PROTECTIVE_REBUILDING"
  | "PROTECTIVE_REBUILT"
  | "COMPLETED"
  | "MANUAL_REQUIRED"
  | "CANCELLED"
  | "RETRY_WAIT";

export interface RollLegView {
  leg_group: RollLegGroup;
  leg_type: RollLegType;
  seq: number;
  contract: string;
  direction: RollDirection;
  quantity: string;
  filled_qty: string;
  status: RollLegStatus;
  protective_id: string | null;
  /** 无基准价时为 "NOT_APPLICABLE"（不是 null）。 */
  cost_basis_source: string;
  cost_basis_price: string;
  error: string | null;
}

export interface RollEventView {
  action: string;
  actor: string | null;
  /** 审计 detail 是 JSON 对象（后端原样返回）；页面只提取可读字段。 */
  detail: unknown;
  created_at: string | null;
}

export interface RollRiskView {
  rule: string;
  severity: string;
  detail: unknown;
  created_at: string | null;
}

export interface RollPlanView {
  plan_id: string;
  owner_id: number;
  account_id: number;
  symbol: string;
  old_contract: string;
  new_contract: string;
  direction: RollDirection;
  trigger_source: string;
  status: RollPlanStatus;
  ownership_kind: "STRATEGY" | "MANUAL" | "MIXED";
  planned_qty: string;
  strategy_qty: string;
  manual_qty: string;
  external_qty: string;
  cost_unknown_qty: string;
  reduced_qty: string;
  close_filled: string;
  open_filled: string;
  cost_basis_source: string;
  cost_basis_price: string;
  event_ts: string | null;
  decision_ts: string | null;
  target_exec_bar_ts: string | null;
  detected_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  attempts: number;
  last_error: string | null;
  /** 仅详情返回。 */
  legs?: RollLegView[];
  events?: RollEventView[];
  risks?: RollRiskView[];
}

/** dry_run=true 预检结果（无副作用，不落计划/腿/审计）。 */
export interface RollPreviewView {
  dry_run: true;
  account_id: number;
  symbol: string;
  old_contract: string;
  new_contract: string;
  direction: RollDirection;
  status: string;
  manual_required: boolean;
  reasons: string[];
  planned_qty: string;
  strategy_qty: string;
  manual_qty: string;
  external_qty: string;
  cost_unknown_qty: string;
  reduced_qty: string;
  cost_basis_source: string;
  cost_basis_price: string;
  executable: boolean;
  deferred: boolean;
  legs: RollLegView[];
}

/** dry_run=false 创建/复用计划的响应（不直接下单）。 */
export interface RollCreateResult {
  dry_run: false;
  plan_id: string;
  status: RollPlanStatus;
  reused: boolean;
  account_id: number;
  symbol: string;
  old_contract: string;
  new_contract: string;
  manual_required: boolean;
  reasons: string[];
}

export type RollCreateResponse = RollPreviewView | RollCreateResult;

export interface RollListParams {
  /** 当前激活账号（不传=后端按本人全部账号）。 */
  account_id?: number | null;
  /** admin 显式查看他人 owner（只读）；与 account_id 互斥。 */
  owner_id?: number | null;
  /** 仅保留该状态（后端过滤；值会大写校验）。 */
  status?: string | null;
}

export interface RollListResponse {
  rolls: RollPlanView[];
  account_id?: number | null;
  owner_id?: number | null;
  scope?: string;
  aggregate?: boolean;
}

export interface RollCreatePayload {
  account_id: number;
  symbol: string;
  old_contract: string;
  new_contract: string;
  /** 默认 true（安全默认）；真实创建必须显式关掉。 */
  dry_run: boolean;
}

export interface RollActionPayload {
  reason?: string;
}

export interface RollActionResponse {
  plan_id: string;
  status: string;
}

const BASE = "/api/rolls";

async function req<T>(
  method: string,
  path: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const resp = await apiFetch(`${BASE}${path}`, { method, body, signal });
  if (!resp.ok) {
    // detail 可能是字符串或 {code,message,context}；原样交给 errorText 解析。
    const detail = await resp.text();
    throw new Error(`API ${BASE}${path} -> ${resp.status}: ${detail.slice(0, 300)}`);
  }
  return (await resp.json()) as T;
}

export const rollsApi = {
  list: (params?: RollListParams) => {
    const query = new URLSearchParams();
    if (params?.account_id != null) query.set("account_id", String(params.account_id));
    else if (params?.owner_id != null) query.set("owner_id", String(params.owner_id));
    if (params?.status) query.set("status", params.status);
    const suffix = query.toString() ? `?${query.toString()}` : "";
    return req<RollListResponse>("GET", suffix);
  },
  detail: (planId: string) =>
    req<RollPlanView>("GET", `/${encodeURIComponent(planId)}`),
  /** dry_run 决定预检或创建；两种响应结构由 `dry_run` 字段区分。 */
  create: (payload: RollCreatePayload) =>
    req<RollCreateResponse>("POST", "", payload),
  retry: (planId: string, payload: RollActionPayload = {}) =>
    req<RollActionResponse>("POST", `/${encodeURIComponent(planId)}/retry`, payload),
  manualResolve: (planId: string, reason: string) =>
    req<RollActionResponse>("POST", `/${encodeURIComponent(planId)}/manual-resolve`, { reason }),
  cancel: (planId: string, payload: RollActionPayload = {}) =>
    req<RollActionResponse>("POST", `/${encodeURIComponent(planId)}/cancel`, payload),
};

export interface RollErrorDetail {
  code: string | null;
  message: string | null;
  /** context 可能是任意 JSON；只读取字符串/数组字段。 */
  context: Record<string, unknown>;
}

const API_ERROR_RE = /API\s+\S+\s+->\s+\d{3}\s*:\s*([\s\S]*)/;

/** 从 API 错误里取出结构化 detail（仅用于补充原因展示，不替代 `errorText`）。 */
export function parseRollErrorDetail(error: unknown): RollErrorDetail {
  const raw = error instanceof Error ? error.message : String(error ?? "");
  const matched = API_ERROR_RE.exec(raw);
  const text = (matched?.[1] ?? "").trim();
  if (!text.startsWith("{")) {
    return { code: null, message: text || null, context: {} };
  }
  try {
    const body = JSON.parse(text) as unknown;
    const detail = (body as { detail?: unknown } | null)?.detail ?? body;
    if (typeof detail === "string") {
      return { code: null, message: detail, context: {} };
    }
    if (detail && typeof detail === "object") {
      const record = detail as { code?: unknown; message?: unknown; context?: unknown };
      const context =
        record.context && typeof record.context === "object" && !Array.isArray(record.context)
          ? (record.context as Record<string, unknown>)
          : {};
      return {
        code: typeof record.code === "string" ? record.code : null,
        message: typeof record.message === "string" ? record.message : null,
        context,
      };
    }
  } catch {
    // detail 不是 JSON：按原文处理（可能本身就是中文业务提示）。
  }
  return { code: null, message: null, context: {} };
}

/** 预检阻断原因（context.reasons/reason/detail + message）去重列表。 */
export function blockedReasonList(error: unknown): string[] {
  const detail = parseRollErrorDetail(error);
  const out: string[] = [];
  const add = (value: unknown): void => {
    if (typeof value === "string" && value.trim()) {
      out.push(value.trim());
      return;
    }
    if (Array.isArray(value)) {
      for (const item of value) add(item);
      return;
    }
    if (value && typeof value === "object") {
      const record = value as { reason?: unknown; code?: unknown; message?: unknown };
      add(record.reason);
      add(record.code);
      add(record.message);
    }
  };
  add(detail.context.reasons);
  add(detail.context.reason);
  add(detail.context.detail);
  if (out.length === 0 && detail.message) out.push(detail.message);
  return Array.from(new Set(out));
}

const REASON_LABELS: Record<string, string> = {
  // 观测/预检阻断原因（roll_detector / roll_policy）。
  RETAINED_ACCOUNT: "账号已切走（retained），不自动移仓",
  ACCOUNT_DISABLED: "交易账号已停用",
  ACCOUNT_OWNER_MISSING: "账号归属缺失",
  OLD_CONTRACT_NO_POSITION: "旧合约无持仓",
  SNAPSHOT_UNAVAILABLE: "柜台持仓快照不可用",
  EVENT_CONFLICT: "换月事件冲突",
  EVENT_UNVERIFIED: "换月事件未校验通过",
  CONTRACT_INVALID: "合约无效（交割月/9999 等）",
  MULTI_DIRECTION_POSITION: "同品种多空双向持仓，需人工确认",
  ACCOUNTS_UNAVAILABLE: "账号列表不可用",
  MAIN_CONTRACT_UNAVAILABLE: "主力合约解析不可用",
  MAIN_CONTRACT_MISMATCH: "主力合约与换月事件不一致",
  CANDIDATE_EVALUATION_FAILED: "候选评估失败",
  COST_UNKNOWN: "部分持仓缺少柜台均价（COST_UNKNOWN），不能自动移仓",
  ROLL_REDUCED_BY_POSITION_LIMIT: "超过策略单品种上限，新仓将按上限缩量",
  QUOTE_UNAVAILABLE: "行情不可用",
  OWNERSHIP_INCONSISTENT: "策略归属与持仓不一致",
  BUCKET_MISMATCH: "策略/手工持仓分组不一致",
  NO_ROLLABLE_QTY: "无可移仓数量",
  PROTECTIVE_ACTIVE: "存在活动保护单，需先处理",
  PROTECTIVE_QTY_EXCEEDS_OWNERSHIP: "保护单数量超过归属持仓",
  PROTECTIVE_DIRECTION_MISMATCH: "保护单方向与持仓不一致",
  PROTECTIVE_PRICE_INVALID: "保护单价格无法按价差迁移",
};

/** 阻断/风险原因码 → 中文；未知码保留原文（便于运维定位，不展开 JSON）。 */
export function reasonText(reason: string): string {
  return REASON_LABELS[reason] ?? reason;
}

const RISK_RULE_LABELS: Record<string, string> = {
  ROLL_MANUAL_REQUIRED: "换月转人工处理",
  ROLL_COST_UNKNOWN: "部分持仓缺少柜台均价",
  ROLL_REDUCED_BY_POSITION_LIMIT: "超过策略单品种上限，已缩量",
  ROLL_RETAINED_SKIPPED: "retained 账号不自动移仓",
  ROLL_VALIDATED_UNAVAILABLE: "换月事件未校验",
  ROLL_PRECHECK_UNAVAILABLE: "预检数据不可用",
  ROLL_DETECTION_FAILED: "换月检测失败",
  ROLL_PLAN_CREATE_FAILED: "换月计划创建失败",
  ROLL_EXEC_BAR_MISSED: "错过目标执行 bar",
  ROLL_QUOTE_UNAVAILABLE: "执行时行情不可用",
  ROLL_PARTIAL_STUCK: "部分成交未完成",
  ROLL_PROTECTIVE_REBUILD_FAILED: "保护单重建失败",
  ROLL_OVERFILL: "成交数量超过计划",
  ROLL_EXTERNAL_PROTECTIVE_UNKNOWN: "外部保护单不可见，未迁移",
};

export function riskRuleText(rule: string): string {
  return RISK_RULE_LABELS[rule] ?? rule;
}

const AUDIT_ACTION_LABELS: Record<string, string> = {
  "roll.detected": "检测到换月计划",
  "roll.precheck_blocked": "预检被阻断",
  "roll.observed": "观察未建计划",
  "roll.deferred": "延后执行",
  "roll.manual_required": "转人工处理",
  "roll.close_submitted": "平旧已提交",
  "roll.close_filled": "平旧已成交",
  "roll.open_submitted": "开新已提交",
  "roll.open_filled": "开新已成交",
  "roll.protective_migrated": "保护单已迁移",
  "roll.protective_rebuilt": "保护单已重建",
  "roll.ownership_migrated": "策略归属已迁移",
  "roll.completed": "换月完成",
  "roll.cancelled": "已取消",
  "roll.retry": "人工重试",
  "roll.manual_resolve": "人工确认已处理",
};

export function auditActionText(action: string): string {
  return AUDIT_ACTION_LABELS[action] ?? action;
}
