/** 手动下单 API：POST /api/trading/orders → trade.order（交易出口执行）。
 *  P0：credentials: "include"——httpOnly cookie 会话。 */

import { createApiRequester } from "./request";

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

/** 下单错误保持旧文案：detail 原样抛出，缺失时回退“下单失败 HTTP <status>”。 */
const req = createApiRequester("/api/trading/orders", {
  parseError: () => (status, text) => {
    try {
      const body = JSON.parse(text) as { detail?: unknown };
      if (body.detail !== undefined && body.detail !== null) {
        return new Error(String(body.detail));
      }
    } catch {
      // 非 JSON 错误体按状态码兜底
    }
    return new Error(`下单失败 HTTP ${status}`);
  },
});

export async function placeManualOrder(payload: ManualOrderIn): Promise<Record<string, unknown>> {
  return req<Record<string, unknown>>("POST", "", payload);
}
