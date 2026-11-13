/** 手动下单 API：POST /api/trading/orders → trade.order（交易出口执行）。
 *  P0：credentials: "include"——httpOnly cookie 会话。 */

import { apiFetch } from "./client";

export interface ManualOrderIn {
  /** P2-02：必须显式指定交易账号，禁止后端按“当前激活账号”隐式推断。 */
  account_id: number;
  contract: string;
  direction: "LONG" | "SHORT";
  offset: "OPEN" | "CLOSE" | "CLOSE_TODAY" | "CLOSE_YESTERDAY";
  quantity: number;
  price_type?: "LIMIT" | "MARKET";
  limit_price?: string | null;
  stop_loss_price?: string | null;
  take_profit_price?: string | null;
}

export interface OrderStatusEvent {
  contract: string;
  symbol: string;
  instance_id: string;
  signal_id: string | null;
  status: "FILLED" | "PARTIAL" | "ERROR";
  requested?: string;
  filled?: string;
  remaining?: string;
  avg_price?: string | null;
  attempts?: number;
  msg?: string;
}

export async function placeManualOrder(payload: ManualOrderIn): Promise<Record<string, unknown>> {
  const resp = await apiFetch("/api/trading/orders", { method: "POST", body: payload });
  const body = await resp.json();
  if (!resp.ok) {
    throw new Error(String(body?.detail ?? `下单失败 HTTP ${resp.status}`));
  }
  return body as Record<string, unknown>;
}
