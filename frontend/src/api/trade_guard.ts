/** 交易保护 API：`/api/trade-guard/*`（嵌在现有交易流程里的最小保护入口）。
 *
 *  契约（implementation contract §6，后端已对齐）：
 *  - 状态：modes（effective/global/account 较严者）/ approval / config / counts / recent_risk_events；
 *  - 写操作：config、approval（仅管理员）、control（account 或 admin global）、batch-cancel；
 *  - 错误体：`{"detail":{"code","message","context"}}`，message 为可读中文；
 *    这里保留 `API <path> -> <status>: <detail>` 模板，由 lib/errors.errorText 统一翻译，
 *    页面不得直接展示原文。
 *  - `batch-cancel` 返回 202：accepted 仅表示撤单请求已入队，不代表订单已撤销，调用方需刷新/轮询订单状态。
 */

import { createApiRequester, queryString } from "./request";

export type TradeGuardMode = "ACTIVE" | "SUSPEND_OPEN" | "HALT_ALL";
export type TradeGuardControlScope = "account" | "global";
export type TradeGuardEnvironment = "SIM" | "LIVE";

/** 生效模式 = global 与 account 中较严者（后端计算）。 */
export interface TradeGuardModes {
  effective: TradeGuardMode;
  global: TradeGuardMode;
  account: TradeGuardMode;
}

export interface TradeGuardApproval {
  /** 非模拟账号（实盘）才要求程序化实盘确认。 */
  required: boolean;
  programmatic_approved: boolean;
  reference: string | null;
  approved_at?: string | null;
  approved_by?: string | null;
  updated_at?: string | null;
  updated_by?: string | null;
}

/** 阈值均为可配置项，不是监管固定数值；后端校验正整数、warn <= block、max_order_lots > 0。 */
export interface TradeGuardConfig {
  max_order_lots: number;
  orders_per_sec_warn: number;
  orders_per_sec_block: number;
  orders_per_day_warn: number;
  orders_per_day_block: number;
  cancels_per_sec_warn: number;
  cancels_per_sec_block: number;
  cancels_per_day_warn: number;
  cancels_per_day_block: number;
  duplicate_window_seconds: number;
  duplicate_warn: number;
  duplicate_block: number;
}

export interface TradeGuardCountWindow {
  orders: number;
  cancels: number;
}

/** 近 N 秒重复报单窗口计数：同 (contract,direction,quantity,price_type,price) 的最大重复次数。 */
export interface TradeGuardDuplicateWindowCounts {
  window_seconds: number;
  orders: number;
  max_signature_count: number;
  warn: number;
  block: number;
}

export interface TradeGuardCounts {
  trading_day?: string | null;
  today: TradeGuardCountWindow;
  last_minute: TradeGuardCountWindow;
  duplicate_window?: TradeGuardDuplicateWindowCounts | null;
}

/** 账号级对账状态摘要（由对账状态推导，不是实时 CTP 连接态；连接/断开边沿由后端写审计）。 */
export interface TradeGuardSessionView {
  source?: string | null;
  ready?: boolean | null;
  status?: string | null;
  checked_at?: string | null;
  last_sync_at?: string | null;
  last_success_at?: string | null;
  error?: string | null;
  error_class?: string | null;
  retry_count?: number | null;
}

/** 近期风险提示：后端返回本项目 risk_events 的 TRADE_GUARD_* 记录（最多 20 条，ts 为 UTC ISO）。 */
export interface TradeGuardRiskEvent {
  id: number;
  ts: string;
  severity: string;
  event_type?: string | null;
  code?: string | null;
  message?: string | null;
  rule?: string | null;
  detail?: Record<string, unknown> | null;
  /** 当前登录用户是否已确认该风险事件（后端按用户持久化；旧响应缺失时前端沿用本地逻辑）。 */
  acknowledged?: boolean | null;
}

export interface TradeGuardStatusView {
  account_id: number;
  environment?: TradeGuardEnvironment | null;
  modes: TradeGuardModes;
  approval: TradeGuardApproval;
  config: TradeGuardConfig;
  counts: TradeGuardCounts;
  recent_risk_events: TradeGuardRiskEvent[];
  /** 可选：账号级对账摘要；后端返回后用于顶栏展示“对账/会话”状态。 */
  session?: TradeGuardSessionView | null;
}

export interface TradeGuardConfigResult {
  account_id: number;
  config: TradeGuardConfig;
}

export interface TradeGuardApprovalResult {
  approval: TradeGuardApproval;
}

export interface TradeGuardControlPayload {
  scope: TradeGuardControlScope;
  /** scope=global 时省略（仅管理员）。 */
  account_id?: number;
  mode: TradeGuardMode;
  /** 必填非空；后端写审计。 */
  reason: string;
}

export interface TradeGuardControlResult {
  account_id: number | null;
  scope: TradeGuardControlScope;
  mode: TradeGuardMode;
  reason: string;
  modes: Partial<TradeGuardModes>;
}

export interface TradeGuardBatchCancelItem {
  order_id: string;
  /** accepted 项为 CANCEL_REQUESTED 等受理状态；skipped 项为订单当前状态。 */
  status: string;
  outbox_id?: string | null;
  /** skipped 时给出中文原因（已终态/已有在途撤单）。 */
  reason?: string | null;
}

export interface TradeGuardBatchCancelPayload {
  account_id: number;
  /**
   * 显式 order_id 列表；省略 = 撤全部（不能传空数组，后端对 [] 返回 422）。
   * 不传 order_ids 而传 contract 时只撤该合约的活动挂单（与当前合约筛选范围一致）。
   */
  order_ids?: string[];
  /** 仅撤该合约筛选范围内的活动挂单（与当前 UI 合约筛选一致）。 */
  contract?: string;
  reason?: string;
}

export interface TradeGuardBatchCancelResult {
  account_id: number;
  modes?: TradeGuardModes;
  accepted: TradeGuardBatchCancelItem[];
  skipped: TradeGuardBatchCancelItem[];
}

/** POST /ack 响应：按当前用户持久化已读；unread_count 为最近风险里该用户尚未确认的数量。 */
export interface TradeGuardAckResult {
  /** 后端当前实际返回未含该字段，保留可选以适配两种返回。 */
  account_id?: number | null;
  acknowledged_ids: number[];
  unread_count: number;
}

/** 保留完整错误模板（含 code/message），由 errorText 翻译。 */
const req = createApiRequester("/api/trade-guard", {
  displayBase: "/api/trade-guard",
  limit: 300,
});

export const tradeGuardApi = {
  status: (accountId: number, signal?: AbortSignal) =>
    req<TradeGuardStatusView>("GET", `/status${queryString({ account_id: accountId })}`, undefined, { signal }),
  updateConfig: (accountId: number, config: TradeGuardConfig) => req<TradeGuardConfigResult>("PUT", "/config", { account_id: accountId, config }),
  updateApproval: (accountId: number, approved: boolean, reference: string | null) =>
    req<TradeGuardApprovalResult>("PUT", "/approval", {
      account_id: accountId,
      approved,
      reference: approved ? reference : null,
    }),
  control: (payload: TradeGuardControlPayload) =>
    req<TradeGuardControlResult>("POST", "/control", payload.scope === "global" ? { scope: "global", mode: payload.mode, reason: payload.reason } : payload),
  batchCancel: (payload: TradeGuardBatchCancelPayload) => req<TradeGuardBatchCancelResult>("POST", "/batch-cancel", payload),
  /** 将本账号指定风险事件标为当前登录用户已读（幂等；不修改原风险事件）。 */
  ack: (accountId: number, eventIds: number[]) => req<TradeGuardAckResult>("POST", "/ack", { account_id: accountId, event_ids: eventIds }),
};
