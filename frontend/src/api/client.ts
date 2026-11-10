/** REST 客户端：对齐后端 trading router（Decimal 以 str 传输，前端原样展示）。
 *  P0：credentials: "include"——httpOnly cookie 会话随请求携带。
 *  订单域（列表/当前挂单/撤单/改单）在 api/orders.ts，含写操作与 detail 解析。 */

import type { AccountSummary, HeartbeatEntry, Position, Trade } from "./types";

export interface PositionsResponse {
  positions: Position[];
  local_positions: Position[];
  broker_positions: Position[];
  source: "LOCAL" | "BROKER";
  broker_available: boolean;
  broker_ok: boolean;
  broker_checked_at: string | null;
  account_id: number | null;
  /** account_id 为空时后端返回本人全部账号视图。 */
  aggregate?: boolean;
}

const BASE = "/api";

async function get<T>(path: string): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, { credentials: "include" });
  if (!resp.ok) {
    throw new Error(`API ${path} -> ${resp.status} ${resp.statusText}`);
  }
  return (await resp.json()) as T;
}

export const api = {
  positions: (accountId?: number | null) =>
    get<PositionsResponse>(
      `/trading/positions${accountId != null ? `?account_id=${accountId}` : ""}`,
    ),
  trades: (accountId?: number | null) =>
    get<{ trades: Trade[] }>(
      `/trading/trades${accountId != null ? `?account_id=${accountId}` : ""}`,
    ),
  accountSummary: (accountId?: number | null) =>
    get<AccountSummary>(
      `/trading/account-summary${accountId != null ? `?account_id=${accountId}` : ""}`,
    ),
  heartbeat: () => get<{ heartbeats: Record<string, HeartbeatEntry | null> }>("/trading/heartbeat"),
  healthz: () => get<Record<string, unknown>>("/healthz"),
};
