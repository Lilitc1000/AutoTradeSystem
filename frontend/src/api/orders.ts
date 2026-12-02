/** 订单 API：列表 / 当前挂单（W12-B1-C03）/ 撤单（C04）/ 改价改量（C05）。
 *
 *  契约要点（docs/features/system-trading.md「挂单 amend 与撤单失败语义」）：
 *  - `open=true` 由**后端**过滤活动单（PENDING/SUBMITTED/PARTIAL 且未全成），
 *    前端禁止拉全量再自行筛选；
 *  - 撤单成功 202 后只能轮询订单状态至 CANCELLED，超时不得重发；
 *  - 改单是“撤单 + 重下剩余量”：504 = 撤单未确认（不重下）、502 = 原单已撤但重下失败。
 *
 *  错误体有两种形态：撤单是字符串 detail，改单是 `{code,message,context}`。
 *  统一转成 `API <path> -> <status>: <detail>` 交给 lib/errors.errorText 翻译，
 *  页面不得直接展示 API 原文（S-12）。
 */

import { apiFetch } from "./client";
import type { Order } from "./types";

export interface OrdersResponse {
  orders: Order[];
  /** R-26：分页元信息（旧响应可能缺失，调用方按数组长度兜底）。 */
  total?: number;
  page?: number;
  limit?: number;
  account_id?: number | null;
  /** P2-01：默认 self；owner_id 为显式 owner 视图（仅 admin）。 */
  owner_id?: number | null;
  scope?: "self" | "owner" | "account" | "aggregate";
  aggregate?: boolean;
}

/** R-26 工作台订单查询：scope + 活动态/状态/合约/方向/开平/时间 + 分页。 */
export interface OrdersQuery {
  accountId?: number | null;
  ownerId?: number | null;
  aggregate?: boolean;
  /** 仅活动单（与 status 互斥，后端 422）。 */
  open?: boolean;
  status?: string | null;
  contract?: string | null;
  direction?: string | null;
  offset?: string | null;
  /** 订单时间（created_at）ISO；起止均含。 */
  start?: string | null;
  end?: string | null;
  instanceId?: string | null;
  page?: number;
  limit?: number;
}

export interface CancelOrderIn {
  /** 缺省由后端用当前激活账号；显式传当前账号避免 admin 跨账号歧义。 */
  account_id?: number;
  reason?: string;
}

export interface CancelOrderResult {
  accepted: boolean;
  order_id: string;
  account_id: number;
  status: string;
  note?: string;
}

export interface AmendOrderIn {
  /** 仅 LIMIT 单可改；字符串保精度（契约 §8.1.1）。 */
  limit_price?: string;
  /** 目标总数量（不是增量），必须大于已成交量。 */
  quantity?: number;
  reason?: string;
}

export interface AmendOrderResult {
  accepted: boolean;
  old_order_id: string;
  cancel_status: "CANCELLED";
  remaining_quantity: string;
  new_signal_id: string;
  price_type: string;
  limit_price: string | null;
  account_id: number;
  note?: string;
}

const BASE = "/api/trading/orders";

async function req<T>(
  method: string,
  path: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const resp = await apiFetch(`${BASE}${path}`, { method, body, signal });
  if (!resp.ok) {
    // 与 api/accounts.ts 同模板：detail 原文截断保留，供 errorText 解析中文/错误码。
    const detail = await resp.text();
    throw new Error(`API ${BASE}${path} -> ${resp.status}: ${detail.slice(0, 300)}`);
  }
  return (await resp.json()) as T;
}

function _query(params: Record<string, string>): string {
  const query = new URLSearchParams(params).toString();
  return query ? `?${query}` : "";
}

function _scopeParams(query: OrdersQuery): Record<string, string> {
  if (query.accountId != null) return { account_id: String(query.accountId) };
  if (query.ownerId != null) return { owner_id: String(query.ownerId) };
  if (query.aggregate) return { aggregate: "true" };
  return {};
}

/** R-26：工作台分页查询（活动单/全部订单同一入口；筛选只发非空值）。 */
function _pageQuery(query: OrdersQuery): string {
  const params: Record<string, string> = { ..._scopeParams(query) };
  if (query.open) params.open = "true";
  if (query.status) params.status = query.status;
  if (query.contract) params.contract = query.contract;
  if (query.direction) params.direction = query.direction;
  if (query.offset) params.offset = query.offset;
  if (query.start) params.start = query.start;
  if (query.end) params.end = query.end;
  if (query.instanceId) params.instance_id = query.instanceId;
  if (query.page != null) params.page = String(query.page);
  if (query.limit != null) params.limit = String(query.limit);
  return _query(params);
}

export const ordersApi = {
  /** 订单列表（默认最新 100 条；用于轮询撤单/改单后的终态）。
   *  显式 ownerId 时按 owner 聚合（仅 admin）；否则按当前用户自有范围。 */
  list: (accountId?: number | null, ownerId?: number | null, aggregate = false) =>
    req<OrdersResponse>(
      "GET",
      _query(
        accountId != null
          ? { account_id: String(accountId) }
          : ownerId != null
            ? { owner_id: String(ownerId) }
            : aggregate
              ? { aggregate: "true" }
              : {},
      ),
    ),
  /** R-26 工作台：分页 + 多条件查询；响应带 total/page/limit。 */
  query: (query: OrdersQuery = {}) => req<OrdersResponse>("GET", _pageQuery(query)),
  /** 当前挂单（C03）：活动单过滤由后端完成。 */
  open: (accountId?: number | null, ownerId?: number | null, aggregate = false) =>
    req<OrdersResponse>(
      "GET",
      _query({
        open: "true",
        ...(accountId != null
          ? { account_id: String(accountId) }
          : ownerId != null
            ? { owner_id: String(ownerId) }
            : aggregate
              ? { aggregate: "true" }
              : {}),
      }),
    ),
  /** 撤单（C04）：202 后由调用方轮询 list 至 CANCELLED。 */
  cancel: (orderId: string, payload: CancelOrderIn = {}) =>
    req<CancelOrderResult>("POST", `/${encodeURIComponent(orderId)}/cancel`, payload),
  /** 改价/改量（C05）：成功即撤单已确认并用新 signal_id 重下。 */
  amend: (orderId: string, payload: AmendOrderIn) =>
    req<AmendOrderResult>("POST", `/${encodeURIComponent(orderId)}/amend`, payload),
};
