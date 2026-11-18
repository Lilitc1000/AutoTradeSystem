/** 账号 API：对齐后端 /api/accounts（凭证只写不读——服务端脱敏）。
 *  P0：credentials: "include"——httpOnly cookie 会话。
 *  B-014：environment 为账号显式声明值，仅创建时可选 LIVE/SIM（省略 → UNKNOWN）。
 *  环境不可变：普通编辑不提交 environment；仅管理员在账号无绑定实例时走
 *  PATCH /{id}/environment 纠正。effective_environment 与 environment_warning
 *  为只读，权限判定仍以服务端为准。 */

import type { CtpSessionProfile } from "../lib/ctpSessionProfile";
import { apiFetch, LONG_REQUEST_TIMEOUT_MS } from "./client";

export type { CtpSessionProfile };

export type AccountEnvironment = "LIVE" | "SIM" | "UNKNOWN";
export type EffectiveEnvironment = "LIVE" | "SIM";

/** W-MA-A 运行态：ACTIVE=使用中，RETAINED=保护中（非 active 仍有敞口），IDLE=空闲。 */
export type AccountRuntimeState = "ACTIVE" | "RETAINED" | "IDLE";
/** retained 原因枚举（与后端 account_runtime.py 一致）；未知值由渲染层兜底。 */
export type RetainedReason = "POSITION" | "PROTECTIVE" | "PENDING" | "OPEN_ORDERS";

export interface TradeAccountView {
  id: number;
  owner_id?: number | null;
  name: string;
  broker_id: string;
  /** 后端新字段；旧响应缺失时渲染层按 UNKNOWN 兜底。 */
  environment?: AccountEnvironment | null;
  effective_environment?: EffectiveEnvironment | null;
  /** 如 BROKER_NOT_IN_SIM_HINTS；仅提示，不阻止保存。 */
  environment_warning?: string | null;
  /** F80-D CTP 服务窗口；旧响应缺失时渲染层按 STANDARD 兜底。 */
  ctp_session_profile?: CtpSessionProfile | null;
  user_id: string;
  app_id: string;
  /** R-25 认证开关：true 时 AppID/AuthCode 必填（SimNow 看穿式），
   *  false 时可为空（NSight 等）。旧响应缺失按 true 兜底（与后端历史 NULL→true 一致）。 */
  auth_required?: boolean | null;
  md_front: string;
  trade_front: string;
  is_active: boolean;
  /** W-MA-A：后端运行态；旧响应缺失时回退到 is_active 口径。 */
  runtime_state?: AccountRuntimeState | null;
  /** RETAINED 的原因（持仓/保护单/待执行减仓信号/未完成委托）。 */
  retained_reasons?: string[] | null;
  /** false = 运行态判定查询失败，非 active 账号按“保护中”保守展示。 */
  runtime_state_available?: boolean | null;
  has_auth_code: boolean;
  last_test_ok: boolean | null;
  last_test_at: string | null;
  last_test_msg: string | null;
  created_at: string;
}

export interface AccountPayload {
  name: string;
  broker_id: string;
  /** 仅创建时可提交 LIVE/SIM；不提交 = UNKNOWN（按实盘 fail-closed）。 */
  environment?: Exclude<AccountEnvironment, "UNKNOWN"> | null;
  /** F80-D CTP 服务窗口；省略由后端默认 STANDARD，编辑时可修改。 */
  ctp_session_profile?: CtpSessionProfile;
  user_id: string;
  password: string;
  /** R-25 认证开关；省略时后端默认 true（SimNow/看穿式）。false 时 AppID/AuthCode 可为空。 */
  auth_required?: boolean;
  /** 关闭认证时可为空串；空值不加密、不回显。 */
  auth_code: string;
  /** 关闭认证时可为空串。 */
  app_id: string;
  md_front: string;
  trade_front: string;
}

/** 普通编辑不允许改环境：从类型上禁止编辑表单误带 environment。 */
export type AccountUpdatePayload = Omit<Partial<AccountPayload>, "environment">;

/** 管理员环境纠正（后端只选 SIM/LIVE；原因由前端强制填写）。 */
export type EnvironmentCorrection = Exclude<AccountEnvironment, "UNKNOWN">;
export interface EnvironmentCorrectionPayload {
  environment: EnvironmentCorrection;
  /** 二次确认原因（必填）。后端当前审计 reason 固定为 admin_correction，
   *  该字段仅随请求发送用于前端留痕；后端 Pydantic 默认忽略未知字段。 */
  reason: string;
}

/** B-016/W-MA-A 只读切换预检：活动实例 + 旧账号敞口 + md 会话容量。
 *
 *  W-MA-E 兼容口径：以下字段均为可选。旧后端响应缺失时，前端按旧口径
 *  （持仓/挂单/可用性）判断，不得把 undefined 当成“容量不足”阻断切换。
 */
export interface SwitchPreflight {
  current_account_id: number | null;
  target_account_id: number;
  active_instances: { instance_id: string; status: string }[];
  current_positions_count: number;
  current_orders_count: number;
  /** false = 查询失败，前端提示“无法确认，请自行核对”，不阻断切换。 */
  positions_available: boolean;
  orders_available: boolean;
  /** W-MA-A：旧账号保护单/待执行减仓信号计数；缺失按 0 处理。 */
  current_protective_count?: number;
  current_pending_count?: number;
  protective_available?: boolean;
  pending_available?: boolean;
  /** 切换后旧账号是否仍保持在线保护（含原因）。 */
  retained_after_switch?: boolean;
  retained_reasons?: string[];
  /** 切换后预计占用的 md 会话数；只用于容量提示。 */
  projected_md_sessions?: number;
  /** false 或 blocked_reason=MD_CAPACITY 时切换必须阻断。 */
  capacity_ok?: boolean;
  /** OWNER_DISABLED / MD_CAPACITY；null/缺失表示可切换。 */
  blocked_reason?: string | null;
}

export interface ActivateOptions {
  /** true = 有活动实例时先停止实例并取消待执行信号再切换（不自动重启）。 */
  stop_instances?: boolean;
}

export interface AccountListOptions {
  /** 显式按 owner 过滤（仅 admin 使用）；省略 = 后端默认只返回当前用户自己的账号。
   *  普通用户不得传该参数——owner 范围由服务端按会话裁决。 */
  ownerId?: number | null;
}

/** P2-01 列表响应：owner_id/owner_name/scope 是本批新增的筛选上下文。 */
export interface AccountListResponse {
  accounts: TradeAccountView[];
  owner_id?: number | null;
  owner_name?: string | null;
  scope?: "self" | "owner";
}

/** activate 响应 = 账号视图 + 本次切换的运行态变化；changed=false 表示幂等未切换。
 *
 *  W-MA-E 兼容：W-MA-A 之前返回 `stopped_instance_ids`（实例被停止），
 *  之后返回 `draining_instance_ids`（实例转 DRAINING，继续消费 CLOSE PENDING）。
 *  两个字段都保留可选，渲染层按优先级取新字段并区分提示文案。
 */
export interface ActivateAccountResult extends TradeAccountView {
  changed?: boolean;
  draining_instance_ids?: string[];
  /** @deprecated W-MA-A 旧响应；仅用于兼容，新代码读 draining_instance_ids。 */
  stopped_instance_ids?: string[];
  /** 切换后仍 retained 的旧账号 id。 */
  retained_previous_ids?: number[];
}

async function req<T>(
  method: string,
  path: string,
  body?: unknown,
  options: { signal?: AbortSignal; timeoutMs?: number | null } = {},
): Promise<T> {
  const resp = await apiFetch(`/api/accounts${path}`, {
    method,
    body,
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
  if (!resp.ok) {
    const detail = await resp.text();
    // FastAPI 字符串 detail（409 等）直接展示；422 的数组 detail 保留原格式，
    // 交给 AccountsView.friendlyError 翻译字段错误。B-016 的 409 detail 是
    // {message, active_instance_ids} 对象，取 message 给用户看。
    let message = `API ${path} -> ${resp.status}: ${detail.slice(0, 200)}`;
    try {
      const body = JSON.parse(detail) as { detail?: unknown };
      if (typeof body.detail === "string") {
        message = body.detail;
      } else if (body.detail && typeof body.detail === "object") {
        const nested = body.detail as { message?: unknown };
        if (typeof nested.message === "string") message = nested.message;
      }
    } catch {
      // 非 JSON 响应保留原文
    }
    throw new Error(message);
  }
  return (await resp.json()) as T;
}

export const accountsApi = {
  /** 默认不传 owner_id：服务端只返回当前用户账号（P2-01）；
   *  admin 查看他人账号时必须显式传 owner_id。 */
  list: (options: AccountListOptions = {}) => {
    const query =
      options.ownerId !== null && options.ownerId !== undefined
        ? `?owner_id=${encodeURIComponent(String(options.ownerId))}`
        : "";
    return req<AccountListResponse>("GET", query);
  },
  create: (payload: AccountPayload) => req<TradeAccountView>("POST", "", payload),
  update: (id: number, payload: AccountUpdatePayload) =>
    req<TradeAccountView>("PUT", `/${id}`, payload),
  correctEnvironment: (id: number, payload: EnvironmentCorrectionPayload) =>
    req<TradeAccountView>("PATCH", `/${id}/environment`, payload),
  remove: (id: number) => req<{ deleted: number }>("DELETE", `/${id}`),
  switchPreflight: (id: number) => req<SwitchPreflight>("GET", `/${id}/switch-preflight`),
  activate: (id: number, options: ActivateOptions = {}) =>
    req<ActivateAccountResult>("POST", `/${id}/activate`, options),
  /** CTP 连接测试会同步登录柜台，允许超过默认 15s，但仍保留 60s 兜底；
   *  调用方可传 AbortSignal 放弃等待（柜台侧可能仍会完成本次测试）。 */
  test: (id: number, signal?: AbortSignal) =>
    req<{ ok: boolean; msg: string }>("POST", `/${id}/test`, undefined, {
      signal,
      timeoutMs: LONG_REQUEST_TIMEOUT_MS,
    }),
};
