/** 品种成本配置 API（Wave RC-C1，设计 §9/§10）：查询当前/历史版本、admin 新增版本。
 *
 *  契约要点：
 *  - 金额/费率均为字符串（后端 Decimal），前端不做数值转换后再回传；
 *  - `(symbol, effective_from)` 唯一，新增版本的 `effective_from` 必须晚于该品种
 *    最新版本，否则 409 `COST_PROFILE_OVERLAP`；
 *  - `margin_exchange_rate` 是硬性必填字段，(0, 1]；缺失/非法 422
 *    `COST_PROFILE_INCOMPLETE`，页面不得填充近似默认值；
 *  - 错误体为 `{detail:{code,message,context}}`：这里保留 detail 原文（含 JSON），
 *    主文案/下一步交 `lib/errors.errorText` 解析，页面不得直接展示 API 原文。
 *  - 权限：GET 登录只读；POST 由后端 403 `COST_PROFILE_FORBIDDEN` 兜底。
 */

import { apiFetch } from "./client";

export type CommissionMode = "PER_LOT" | "BY_NOTIONAL" | "PER_LOT_PLUS_NOTIONAL";
export type SlippageMode = "NONE" | "TICKS" | "BPS";
export type CostSource = "EXCHANGE_DEFAULT" | "EXCHANGE_RULE" | "BROKER_SETTLEMENT" | "MANUAL";

/** `profile_view` 契约（后端 cost_profile_service.profile_view）。 */
export interface CostProfileView {
  symbol: string;
  effective_from: string;
  exchange: string;
  commission_mode: CommissionMode;
  open_per_lot: string | null;
  open_rate: string | null;
  close_per_lot: string | null;
  close_rate: string | null;
  close_today_per_lot: string | null;
  close_today_rate: string | null;
  close_yesterday_per_lot: string | null;
  close_yesterday_rate: string | null;
  broker_per_lot_fee: string | null;
  broker_rate: string | null;
  min_commission_per_order: string | null;
  margin_exchange_rate: string | null;
  margin_broker_rate: string | null;
  margin_holiday_rate: string | null;
  margin_holiday_multiplier: string | null;
  slippage_mode: SlippageMode;
  slippage_value: string | null;
  source: CostSource;
  version: number;
  note: string | null;
}

/** 版本列表附加审计字段（后端 _version_dict）。 */
export interface CostProfileVersionView extends CostProfileView {
  created_by: string | null;
  created_at: string | null;
}

/** 新增版本请求；`version` 由服务端计算，不接受前端传入。
 *  留空的可选字段不提交，由 domain 默认值兜底（每手加收 0.01、滑点 NONE/0）。 */
export interface CostProfileCreatePayload {
  effective_from: string;
  exchange: string;
  commission_mode: CommissionMode;
  /** 必填，(0, 1]；不得用近似默认值替代。 */
  margin_exchange_rate: string;
  open_per_lot?: string;
  open_rate?: string;
  close_per_lot?: string;
  close_rate?: string;
  close_today_per_lot?: string;
  close_today_rate?: string;
  close_yesterday_per_lot?: string;
  close_yesterday_rate?: string;
  broker_per_lot_fee?: string;
  broker_rate?: string;
  min_commission_per_order?: string;
  margin_broker_rate?: string;
  margin_holiday_rate?: string;
  margin_holiday_multiplier?: string;
  slippage_mode?: SlippageMode;
  slippage_value?: string;
  source?: CostSource;
  note?: string;
}

const BASE = "/api/cost-profiles";

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await apiFetch(`${BASE}${path}`, { method, body });
  if (!resp.ok) {
    // detail 可能是字符串或 {code,message,context} 对象；原样交给 errorText 解析。
    const detail = await resp.text();
    throw new Error(`API ${BASE}${path} -> ${resp.status}: ${detail.slice(0, 300)}`);
  }
  return (await resp.json()) as T;
}

export const costProfilesApi = {
  /** 指定交易日生效版本；未配置 404 `COST_PROFILE_NOT_FOUND`（不返回近似默认值）。 */
  current: (symbol: string, asOf?: string | null) => {
    const query = new URLSearchParams({ symbol });
    if (asOf) query.set("as_of", asOf);
    return req<{ profile: CostProfileView }>("GET", `?${query.toString()}`);
  },
  /** 全部历史版本（新→旧）；未配置返回空列表（未配置是合法状态，不是错误）。 */
  versions: (symbol: string) =>
    req<{ symbol: string; versions: CostProfileVersionView[] }>(
      "GET",
      `/${encodeURIComponent(symbol)}/versions`,
    ),
  /** 新增版本（admin）；重叠/乱序 409、字段非法 422、非管理员 403。 */
  create: (symbol: string, payload: CostProfileCreatePayload) =>
    req<CostProfileVersionView>("POST", `/${encodeURIComponent(symbol)}`, payload),
};
