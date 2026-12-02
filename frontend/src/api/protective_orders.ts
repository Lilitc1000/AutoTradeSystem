/** 保护单 API：止损/止盈（W12-B1-C07/C08/C09），owner/account 隔离。
 *
 *  契约要点（docs/features/protective-orders.md）：
 *  - C07 创建：必须有对应方向持仓（409 NO_POSITION）、触发价按 tick 对齐
 *    （422 PRICE_NOT_ALIGNED_TICK）、相对均价越界（422 TRIGGER_PRICE_OUT_OF_RANGE）；
 *    移动止损已下线，新请求不再传 trailing 字段（旧行为 422 TRAILING_DEPRECATED）。
 *  - C08 单条改价：仅 ARMED 可改；旧 trailing 行只读（409 TRAILING_LEGACY_READONLY）。
 *  - C09 OCO 组改价：同一事务更新全部 ARMED 腿（409 OCO_NOT_EDITABLE）。
 *
 *  错误体为 `{detail:{code,message,context}}`：这里保留 detail 原文（含 JSON），
 *  由 lib/errors.errorText 解析中文 message/code；页面不得直接展示 API 原文。
 */

import { apiFetch } from "./client";

export type ProtectiveKind = "STOP_LOSS" | "TAKE_PROFIT";
export type ProtectiveStatus =
  | "ARMED"
  | "TRIGGERED"
  | "EXECUTING"
  | "FILLED"
  | "CANCELLED"
  | "REJECTED";
export type TrailingMode = "NONE" | "TICKS" | "PERCENT" | "ATR";

export interface ProtectiveOrderView {
  id: number;
  protective_id: string;
  owner_id: number;
  account_id: number;
  instance_id: string | null;
  parent_order_id: string | null;
  /** 换月迁移来源：仅 roll 新建的保护单非空，指向 RollPlan；旧响应缺省按可选处理。 */
  roll_plan_id?: string | null;
  /** 换月迁移来源的旧保护单 protective_id（前端标记"已迁移至"）。 */
  roll_source_protective_id?: string | null;
  contract: string;
  symbol: string;
  position_direction: "LONG" | "SHORT";
  kind: ProtectiveKind;
  trigger_price: string;
  trigger_when: "LTE" | "GTE";
  quantity: string;
  /** 旧数据可能仍为 TICKS/PERCENT/ATR：只读可撤，不可编辑。 */
  trailing_mode: TrailingMode;
  trail_distance: string | null;
  trail_reference: string | null;
  oco_group: string | null;
  status: ProtectiveStatus;
  created_by: string;
  triggered_at: string | null;
  /** CTP-D：触发成功时的行情来源（ctp|tq_fallback）；未触发/旧响应缺失为 null。 */
  trigger_quote_source?: "ctp" | "tq_fallback" | null;
  /** CTP-D：触发报价时间（本地 naive 北京时间）；未触发为 null。 */
  trigger_quote_ts?: string | null;
  /** CTP-E：最近一次保护单风控判定（后端并行补齐；旧响应缺失）。 */
  last_risk_rule?: string | null;
  last_risk_severity?: string | null;
  last_risk_detail?: string | null;
  /** 兼容后端沿用通用字段名 severity/detail（缺失时回退）。 */
  severity?: string | null;
  detail?: string | null;
  executed_order_id: string | null;
  error: string | null;
  created_at: string;
  updated_at: string;
}

export interface ProtectiveCreatePayload {
  account_id: number;
  contract: string;
  symbol?: string;
  position_direction: "LONG" | "SHORT";
  kind: ProtectiveKind;
  /** 字符串保精度（契约 §8.1.1）。 */
  trigger_price: string;
  quantity: string;
  instance_id?: string | null;
  parent_order_id?: string | null;
  /** 仅 OCO 成组创建时传入；单腿为空。 */
  oco_group?: string | null;
}

export interface ProtectivePatchPayload {
  trigger_price?: string;
  quantity?: string;
}

export interface OcoUpdatePayload {
  stop_loss_price?: string;
  take_profit_price?: string;
}

export interface OcoUpdateResult {
  oco_group: string;
  updated: ProtectiveOrderView[];
  legs: ProtectiveOrderView[];
}

const BASE = "/api/protective-orders";

async function req<T>(
  method: string,
  path: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const resp = await apiFetch(`${BASE}${path}`, { method, body, signal });
  if (!resp.ok) {
    // detail 可能是字符串或 {code,message,context} 对象；原样交给 errorText 解析。
    const detail = await resp.text();
    throw new Error(`API ${BASE}${path} -> ${resp.status}: ${detail.slice(0, 300)}`);
  }
  return (await resp.json()) as T;
}

export interface ProtectiveListParams {
  /** 单账号视图。 */
  account_id?: number | null;
  /** owner 聚合视图（仅 admin，只读）；与 account_id 互斥。 */
  owner_id?: number | null;
  /** admin 显式全量（与 account_id/owner_id 互斥）。 */
  aggregate?: boolean;
  status?: string;
  /** F-116：服务端类型过滤（STOP_LOSS | TAKE_PROFIT），与 status/account/owner 同一集合。 */
  kind?: ProtectiveKind;
  /** F-117：只读读取完整 OCO 组（沿用 owner/account scope 与稳定排序）。 */
  oco_group?: string;
  /** R-26 工作台分页（默认 page=1/limit=20；旧调用不传保持兼容）。 */
  page?: number;
  limit?: number;
}

export interface ProtectiveListResponse {
  protective_orders: ProtectiveOrderView[];
  /** R-26：分页元信息（旧响应可能缺失，调用方按数组长度兜底）。 */
  total?: number;
  page?: number;
  limit?: number;
  account_id?: number | null;
  owner_id?: number | null;
  scope?: "self" | "owner" | "account" | "aggregate";
  aggregate?: boolean;
}

export const protectiveOrdersApi = {
  list: (params?: ProtectiveListParams) => {
    const query = new URLSearchParams();
    if (params?.account_id != null) query.set("account_id", String(params.account_id));
    else if (params?.owner_id != null) query.set("owner_id", String(params.owner_id));
    if (params?.aggregate) query.set("aggregate", "true");
    if (params?.status) query.set("status", params.status);
    if (params?.kind) query.set("kind", params.kind);
    if (params?.oco_group) query.set("oco_group", params.oco_group);
    if (params?.page != null) query.set("page", String(params.page));
    if (params?.limit != null) query.set("limit", String(params.limit));
    const suffix = query.toString() ? `?${query.toString()}` : "";
    return req<ProtectiveListResponse>("GET", suffix);
  },
  create: (payload: ProtectiveCreatePayload) =>
    req<ProtectiveOrderView>("POST", "", payload),
  /** C08：单条改触发价/数量（仅 ARMED、非旧 trailing）。 */
  update: (id: number, payload: ProtectivePatchPayload) =>
    req<ProtectiveOrderView>("PATCH", `/${id}`, payload),
  /** C09：OCO 组改价（同一事务；至少一项且必须产生变化）。 */
  updateOco: (ocoGroup: string, payload: OcoUpdatePayload) =>
    req<OcoUpdateResult>("PATCH", `/oco/${encodeURIComponent(ocoGroup)}`, payload),
  cancel: (id: number) => req<ProtectiveOrderView>("POST", `/${id}/cancel`),
};
