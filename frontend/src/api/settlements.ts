/** 结算 API：导入 CTP/CSV 结算单、查询对账记录。
 *  导入属长请求（上传解析），显式放宽到 LONG_REQUEST_TIMEOUT_MS。 */

import { apiFetch, LONG_REQUEST_TIMEOUT_MS } from "./client";
export interface SettlementDiff {
  ok: boolean;
  position_diffs: string[];
  local_position_count?: number;
  settlement_position_count?: number;
  equity?: string | null;
  cash?: Record<string, string>;
}

export interface SettlementRecord {
  id: number;
  account_id: number | null;
  /** R-17.3：账号名称（本人总视图/管理员全量展示）；账号已删或历史行为 null。 */
  account_name: string | null;
  date: string;
  source: string;
  diff_summary: SettlementDiff;
  imported_at: string;
}

export interface SettlementResult {
  date: string;
  source: string;
  account_id?: number | null;
  ok: boolean;
  position_diffs: string[];
  local_position_count?: number;
  settlement_position_count?: number;
  equity?: string | null;
  cash?: Record<string, string>;
}

/** W12-B1-C20：自动识别格式导入的响应。 */
export type SettlementFormat = "ctp" | "csv";

export interface SettlementAutoResult {
  imported: number;
  format: SettlementFormat;
  results: SettlementResult[];
}

/** W12-B1-C21：13 项指标固定顺序（null = 数据不足）；total_pnl 旧后端可能缺失。 */
export interface SettlementMetrics {
  /** 总盈亏（金额 = 期末权益 − 期初权益）；旧响应无该字段。 */
  total_pnl?: string | null;
  total_return: string | null;
  annual_return: string | null;
  max_drawdown: string | null;
  max_drawdown_duration_days: number | null;
  sharpe: string | null;
  sortino: string | null;
  calmar: string | null;
  profit_factor: string | null;
  win_rate: string | null;
  expectancy: string | null;
  trade_count: number | null;
  max_consecutive_losses: number | null;
}

export interface SettlementEquityPoint {
  date: string;
  equity: string;
}

export interface SettlementEquityCurve {
  account_id: number;
  range: { start: string | null; end: string | null };
  points: SettlementEquityPoint[];
  metrics: SettlementMetrics;
  missing: { days_without_equity: number; insufficient_points: boolean };
  metrics_source: string;
}

async function req<T>(
  method: string,
  path: string,
  body?: unknown,
  options: { signal?: AbortSignal; timeoutMs?: number | null } = {},
): Promise<T> {
  const resp = await apiFetch(`/api/trading${path}`, {
    method,
    body,
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
  if (!resp.ok) {
    const text = await resp.text();
    let message = `API ${path} -> ${resp.status}: ${text.slice(0, 300)}`;
    try {
      const data = JSON.parse(text) as { detail?: unknown };
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      // 保留原文
    }
    throw new Error(message);
  }
  return (await resp.json()) as T;
}

export interface SettlementListQuery {
  /** 单账号视图（本人默认）。 */
  accountId?: number | null;
  /** owner 聚合视图（仅 admin，只读）；与 accountId 互斥。 */
  ownerId?: number | null;
  /** 本人全部账号总视图（普通用户只覆盖本人；admin 语义为全量）。 */
  aggregate?: boolean;
  limit?: number;
}

export const settlementsApi = {
  /** P2-01：默认按本人账号；admin 只读查看他人时传 ownerId 聚合该 owner。 */
  list: (params: SettlementListQuery = {}) => {
    const query = new URLSearchParams();
    if (params.accountId != null) query.set("account_id", String(params.accountId));
    else if (params.ownerId != null) query.set("owner_id", String(params.ownerId));
    else if (params.aggregate) query.set("aggregate", "true");
    query.set("limit", String(params.limit ?? 50));
    return req<{
      settlements: SettlementRecord[];
      account_id: number | null;
      owner_id?: number | null;
      scope?: "self" | "owner" | "account" | "aggregate";
      aggregate: boolean;
    }>("GET", `/settlements?${query.toString()}`);
  },
  /** Wave 2-A：导入必须带 account_id（后端必填）。 */
  importCsv: (text: string, source: string, accountId: number, date?: string) =>
    req<{ imported: number; results: SettlementResult[] }>(
      "POST",
      "/settlements/import-csv",
      {
        text,
        source,
        account_id: accountId,
        date: date || null,
      },
      { timeoutMs: LONG_REQUEST_TIMEOUT_MS },
    ),
  importCtp: (text: string, source: string, accountId: number) =>
    req<SettlementResult>(
      "POST",
      "/settlements/import-ctp",
      {
        text,
        source,
        account_id: accountId,
      },
      { timeoutMs: LONG_REQUEST_TIMEOUT_MS },
    ),
  /** W12-B1-C20：前端读取文件文本后提交，不做 multipart。 */
  importAuto: (payload: {
    text: string;
    account_id: number;
    source?: string | null;
    date?: string | null;
  }) =>
    req<SettlementAutoResult>(
      "POST",
      "/settlements/import-auto",
      {
        text: payload.text,
        account_id: payload.account_id,
        source: payload.source || null,
        date: payload.date || null,
      },
      { timeoutMs: LONG_REQUEST_TIMEOUT_MS },
    ),
  /** W12-B1-C21：结算权益曲线 + 12 项指标（后端 empyrical 计算）。 */
  equityCurve: (accountId: number, start?: string | null, end?: string | null) => {
    const query = new URLSearchParams({ account_id: String(accountId) });
    if (start) query.set("start", start);
    if (end) query.set("end", end);
    return req<SettlementEquityCurve>("GET", `/settlements/equity-curve?${query.toString()}`);
  },
};
