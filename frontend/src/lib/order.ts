/** 下单纯函数（P1）：四价型解析 + 可平量 + 下单 payload 构造。
 *  纯函数不依赖组件状态——单测直接覆盖。
 *
 *  价型语义（对齐期货软件 + 后端执行器）：
 *  - 对价 OPPONENT：买入取卖一 / 卖出取买一（LIMIT，立即成交倾向）
 *  - 挂价 LIMIT：用户指定限价（默认当前价 ±1 tick 可改）
 *  - 市价 MARKET：后端按对手价追单（SHFE 自动翻译为限价）
 *  - 最新价 LAST：以最新成交价挂限价
 */

import type { ManualOrderIn } from "../api/manual_order";
import type { QuoteSnapshot } from "../api/market";

export type PriceType = "OPPONENT" | "LIMIT" | "MARKET" | "LAST";
export type OrderAction = "OPEN_LONG" | "OPEN_SHORT" | "CLOSE";

export const PRICE_TYPE_LABELS: Record<PriceType, string> = {
  OPPONENT: "对价",
  LIMIT: "挂价",
  MARKET: "市价",
  LAST: "最新",
};

function _num(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 取买卖一价（QuoteSnapshot 的 bid1/ask1，可能是字符串）。
 *
 *  降级：SimNow/非交易时段常无深度档位（bid1/ask1 为空）——此时回落最新价，
 *  避免下单面板显示 "--"（有价却不可用）。调用方可用 hasDepth() 判断是否真五档。 */
export function topOfBook(quote: QuoteSnapshot | null): { bid: number | null; ask: number | null } {
  const fallback = _num(quote?.last);
  return { bid: _num(quote?.bid1) ?? fallback, ask: _num(quote?.ask1) ?? fallback };
}

/** 是否有真实深度档位（非交易时段/SimNow 只给一档时用于提示）。 */
export function depthLevels(quote: QuoteSnapshot | null): number {
  return Math.min(quote?.bids?.length ?? 0, quote?.asks?.length ?? 0);
}

/** 解析委托限价：返回 null = 不指定（市价单）。 */
export function resolveLimitPrice(
  priceType: PriceType,
  quote: QuoteSnapshot | null,
  manualPrice: number | null,
): number | null {
  switch (priceType) {
    case "MARKET":
      return null; // 出口侧按对手价转换
    case "LIMIT":
      return manualPrice;
    case "OPPONENT": {
      // 买入应取卖一、卖出取买一——direction 由调用方决定，这里返回两者
      // 中的对手价需要方向；改为调用方传入（见 resolveOrderPrice）
      return null;
    }
    case "LAST":
      return _num(quote?.last);
    default:
      return null;
  }
}

/** 按方向解析对手价：买→卖一，卖→买一。 */
export function resolveOpponentPrice(quote: QuoteSnapshot | null, isBuy: boolean): number | null {
  const { bid, ask } = topOfBook(quote);
  return isBuy ? ask : bid;
}

/** 构造手动下单 payload（offset 由 action 决定；平仓走后端自动拆分）。 */
export function buildOrderPayload(params: {
  contract: string;
  action: OrderAction;
  priceType: PriceType;
  quote: QuoteSnapshot | null;
  manualPrice: number | null;
  quantity: number;
  stopLossPrice?: number | null;
  takeProfitPrice?: number | null;
  trailingTicks?: number | null;
}): ManualOrderIn {
  const { contract, action, priceType, quote, manualPrice, quantity } = params;
  const isBuy = action === "OPEN_LONG";
  const direction = action === "OPEN_SHORT" ? "SHORT" : isBuy ? "LONG" : "SHORT";
  const offset = action === "CLOSE" ? "CLOSE" : "OPEN";
  let limitPrice: number | null = null;
  if (priceType === "OPPONENT") limitPrice = resolveOpponentPrice(quote, isBuy);
  else if (priceType === "LIMIT") limitPrice = manualPrice;
  else if (priceType === "LAST") limitPrice = _num(quote?.last);
  // MARKET → null（后端出口转换）
  const payload: ManualOrderIn = {
    contract,
    direction: direction as "LONG" | "SHORT",
    offset: offset as "OPEN" | "CLOSE",
    quantity,
    price_type: priceType === "MARKET" ? "MARKET" : "LIMIT",
    limit_price: limitPrice === null ? null : String(limitPrice),
  };
  if (action !== "CLOSE" && params.stopLossPrice != null) {
    payload.stop_loss_price = String(params.stopLossPrice);
  }
  if (action !== "CLOSE" && params.takeProfitPrice != null) {
    payload.take_profit_price = String(params.takeProfitPrice);
  }
  if (action !== "CLOSE" && params.trailingTicks != null && params.trailingTicks > 0) {
    payload.trailing_mode = "TICKS";
    payload.trail_distance = String(params.trailingTicks);
  }
  return payload;
}

/** 可平量（账户视角：持仓方向与操作相反）。 */
export function closeableOf(
  positions: { contract: string; direction: string; quantity: string }[],
  contract: string,
): { long: number; short: number } {
  let long = 0;
  let short = 0;
  for (const p of positions) {
    if (p.contract !== contract) continue;
    const qty = Number(p.quantity) || 0;
    if (p.direction === "LONG") long += qty;
    else short += qty;
  }
  return { long, short };
}

/** 下单前校验：返回错误信息或 null（通过）。 */
export function validateOrder(params: {
  action: OrderAction;
  quantity: number;
  priceType: PriceType;
  manualPrice: number | null;
  quote: QuoteSnapshot | null;
  positions: { contract: string; direction: string; quantity: string }[];
  contract: string;
}): string | null {
  const { action, quantity, priceType, manualPrice, quote, positions, contract } = params;
  if (!Number.isInteger(quantity) || quantity <= 0) return "数量必须为正整数";
  if (action === "CLOSE") {
    const closeable = closeableOf(positions, contract);
    const available = closeable.long + closeable.short;
    if (available <= 0) return "无可平持仓";
    if (quantity > available) return `可平量不足（可平 ${available} 手）`;
  }
  if (priceType === "LIMIT" && (manualPrice === null || manualPrice <= 0)) {
    return "挂价必须指定有效价格";
  }
  if (priceType === "OPPONENT" && !quote) return "无行情，对价不可用";
  if (priceType === "LAST" && !_num(quote?.last)) return "无最新价";
  return null;
}

/** 涨跌色类（红涨绿跌）。 */
export function changeClass(value: number | null | undefined): string {
  if (value === null || value === undefined || value === 0) return "text-flat";
  return value > 0 ? "text-up" : "text-down";
}

/** 数值格式化：千分位 + 可选小数位。 */
export function fmt(value: number | string | null | undefined, digits = 2): string {
  if (value === null || value === undefined || value === "") return "--";
  const num = Number(value);
  if (!Number.isFinite(num)) return "--";
  return num.toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

/** 涨跌幅带符号。 */
export function fmtPct(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "--";
  const num = Number(value);
  if (!Number.isFinite(num)) return "--";
  return `${num > 0 ? "+" : ""}${num.toFixed(2)}%`;
}


/** 行情源的 contract 可能带交易所前缀（如 CFFEX.IF2612），下单必须用纯合约代码。 */
export function normalizeContract(value: string | null | undefined): string | null {
  const text = (value ?? "").trim();
  if (!text) return null;
  const dot = text.lastIndexOf(".");
  return dot >= 0 ? text.slice(dot + 1) : text;
}
