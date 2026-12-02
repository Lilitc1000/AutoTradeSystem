/** 成交 API：列表（W12-B1-C06）/ 单笔详情（C06b）。
 *
 *  契约要点（docs/features/dashboard.md 成交详情 / market-symbol.md K 线标记）：
 *  - 列表项在既有字段上补订单维度（order_id/instance_id/symbol/contract/
 *    direction/offset/pnl）；`pnl` 不可算时为 null；
 *  - 详情用 **DB 主键** 定位（不是柜台 TradeID，跨账号会重复）；
 *  - 缺失字段由后端列入 `unknown_fields`，前端只能显示“未知”，不得用 0/-- 冒充。
 *
 *  错误体为新版 `{detail:{code,message,context}}`，与 api/orders.ts 同模板
 *  转成 `API <path> -> <status>: <detail>`，交 lib/errors 翻译（不展示原文）。
 */

import { apiFetch } from "./client";

const BASE = "/api/trading/trades";

export interface TradeListItem {
  id: number;
  order_pk: number;
  quantity: string;
  price: string;
  commission: string;
  ts: string;
  account_id?: number | null;
  order_id?: string | null;
  instance_id?: string | null;
  symbol?: string | null;
  contract?: string | null;
  direction?: "LONG" | "SHORT" | null;
  offset?: string | null;
  pnl?: string | null;
  trade_id?: string | null;
  trade_date?: string | null;
  /** P2-05：柜台报单时间/交易日原样（所属订单）；缺失为 null/undefined。 */
  broker_insert_time?: string | null;
  broker_trading_day?: string | null;
  /** P2-05：本地接收时间；旧响应可能缺失。 */
  local_received_at?: string | null;
  created_at?: string | null;
}

export interface TradeListResponse {
  trades: TradeListItem[];
  /** R-26：分页元信息（旧响应可能缺失，调用方按数组长度兜底）。 */
  total?: number;
  page?: number;
  limit?: number;
  account_id: number | null;
  /** P2-01：默认 self；owner_id 为显式 owner 视图（仅 admin）。 */
  owner_id?: number | null;
  scope?: "self" | "owner" | "account" | "aggregate";
  aggregate: boolean;
}

export interface TradeDetail {
  id: number;
  account_id: number | null;
  order_id: string | null;
  instance_id: string | null;
  symbol: string | null;
  contract: string | null;
  direction: "LONG" | "SHORT" | null;
  offset: string | null;
  quantity: string | null;
  price: string | null;
  commission: string | null;
  trade_id: string | null;
  trade_date: string | null;
  ts: string;
  pnl: string | null;
  pnl_source: "fifo" | "unknown" | "not_applicable" | string;
  /** P2-05：柜台报单时间/交易日原样（所属订单）；缺失为 null/undefined。 */
  broker_insert_time?: string | null;
  broker_trading_day?: string | null;
  /** P2-05：本地接收时间；旧响应可能缺失 → 展示“未知”。 */
  local_received_at?: string | null;
  created_at?: string | null;
  /** 后端明确缺失的字段名（commission/trade_id/trade_date/account_id/pnl）。 */
  unknown_fields: string[];
}

export interface TradeListQuery {
  /** 缺省由后端按当前用户自有账号返回；显式传当前激活账号避免 admin 歧义。 */
  account_id?: number | null;
  /** 显式 owner 聚合（仅 admin，只读）；与 account_id 互斥。 */
  owner_id?: number | null;
  /** admin 显式请求跨 owner 全量（与 account_id/owner_id 互斥）。 */
  aggregate?: boolean;
  /** 按合约过滤（K 线标记可选；当前前端按品种在客户端过滤）。 */
  contract?: string | null;
  /** R-26 工作台筛选。 */
  direction?: string | null;
  offset?: string | null;
  start?: string | null;
  end?: string | null;
  page?: number;
  limit?: number;
}

async function req<T>(path: string, signal?: AbortSignal): Promise<T> {
  const resp = await apiFetch(`${BASE}${path}`, { signal });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(`API ${BASE}${path} -> ${resp.status}: ${detail.slice(0, 300)}`);
  }
  return (await resp.json()) as T;
}

function _query(params: Record<string, string | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") search.set(key, value);
  }
  const query = search.toString();
  return query ? `?${query}` : "";
}

export const tradesApi = {
  /** 成交列表（默认最新 100 条）。K 线标记取 limit=500 后按品种/周期筛选。 */
  list: (query: TradeListQuery = {}) =>
    req<TradeListResponse>(
      _query({
        account_id: query.account_id != null ? String(query.account_id) : undefined,
        owner_id: query.owner_id != null ? String(query.owner_id) : undefined,
        aggregate: query.aggregate ? "true" : undefined,
        contract: query.contract ?? undefined,
        direction: query.direction ?? undefined,
        offset: query.offset ?? undefined,
        start: query.start ?? undefined,
        end: query.end ?? undefined,
        page: query.page != null ? String(query.page) : undefined,
        limit: query.limit != null ? String(query.limit) : undefined,
      }),
    ),
  /** 单笔成交详情（C06b）：`trade_pk` 必须是列表项 `id`。 */
  detail: (tradePk: number) => req<TradeDetail>(`/${tradePk}`),
};
