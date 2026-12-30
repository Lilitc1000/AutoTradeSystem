/** 手动下单 API：POST /api/trading/orders → trade.order（交易出口执行）。
 *  P0：credentials: "include"——httpOnly cookie 会话。 */

import { createApiRequester } from "./request";

export interface ManualOrderIn {
  /** 必须显式指定交易账号，禁止后端按“当前激活账号”隐式推断。 */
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
  status: "FILLED" | "PARTIAL" | "ERROR" | "REJECTED" | "CANCELLED";
  requested?: string;
  filled?: string;
  remaining?: string;
  avg_price?: string | null;
  attempts?: number;
  /** 可读失败原因（如“执行行情门拒绝…”）；页面展示前仍做安全清洗。 */
  msg?: string | null;
  /** gateway 异步拒绝码（如 QUOTE_UNAVAILABLE / MARGIN_DATA_UNAVAILABLE / TRADE_GUARD_*）。 */
  error_code?: string | null;
  /** 错误码回退字段：error_code 缺失时依次读取 code → result_code（不同回执路径可能使用不同字段）。 */
  code?: string | null;
  result_code?: string | null;
  /** msg 缺失时的可读错误回退字段。 */
  error?: string | null;
  /** 逐单账号：SSE 频道已按 account_id 隔离，这里再校验一次防串号。 */
  account_id?: number | null;
  /** 风控规则码/幂等键等附加诊断字段（仅诊断，不直接上屏）。 */
  risk_rule?: string | null;
  risk_detail?: Record<string, unknown> | null;
  idempotency_key?: string | null;
}

/** 下单错误：字符串 detail 保持旧文案原样抛出；交易保护等结构化 detail（{code,message,context}）
 *  保留 API 模板，交 errorText/tradeGuardErrorText 解析 code/message 并给中文下一步，绝不显示
 *  “[object Object]”或把被拦截误报成成功。 */
const req = createApiRequester("/api/trading/orders", {
  parseError: () => (status, text) => {
    try {
      const body = JSON.parse(text) as { detail?: unknown };
      const detail = body.detail;
      if (typeof detail === "string") return new Error(detail);
      if (detail !== undefined && detail !== null) {
        return new Error(`API /api/trading/orders -> ${status}: ${text.slice(0, 300)}`);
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
