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
import type { AmendOrderIn } from "../api/orders";
import type { QuoteSnapshot } from "../api/market";

export type PriceType = "OPPONENT" | "LIMIT" | "MARKET" | "LAST";
/** 平多/平空必须分开：direction 是报单方向，与持仓方向相反。 */
export type OrderAction = "OPEN_LONG" | "OPEN_SHORT" | "CLOSE_LONG" | "CLOSE_SHORT";

export const PRICE_TYPE_LABELS: Record<PriceType, string> = {
  OPPONENT: "对价",
  LIMIT: "挂价",
  MARKET: "市价",
  LAST: "最新",
};

export const ORDER_ACTION_LABELS: Record<OrderAction, string> = {
  OPEN_LONG: "买开",
  OPEN_SHORT: "卖开",
  CLOSE_LONG: "平多",
  CLOSE_SHORT: "平空",
};

/** 该动作的报单是否买入（对手价取卖一；否则取买一）。
 *  平多 = 卖出报单，平空 = 买入报单。 */
export function isBuyAction(action: OrderAction): boolean {
  return action === "OPEN_LONG" || action === "CLOSE_SHORT";
}

function _num(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 取买卖一价：优先标量 bid1/ask1，其次同源盘口数组首档，最后才回落最新价。
 *
 *  F80：CTP 快照常只给 1 档且可能不给 bid1/ask1 标量——盘口数组首档才是真实买一/卖一；
 *  最新价兜底仅用于价格型解析，不得用来伪造盘口展示（调用方按 quality 判断可见性）。 */
export function topOfBook(quote: QuoteSnapshot | null): { bid: number | null; ask: number | null } {
  if (!quote) return { bid: null, ask: null };
  const fallback = _num(quote.last);
  const bid = _num(quote.bid1) ?? _num(quote.bids?.[0]?.[0]) ?? null;
  const ask = _num(quote.ask1) ?? _num(quote.asks?.[0]?.[0]) ?? null;
  return { bid: bid ?? fallback, ask: ask ?? fallback };
}

/** 是否有真实深度档位（非交易时段/SimNow 只给一档时用于提示）。 */
export function depthLevels(quote: QuoteSnapshot | null): number {
  return Math.min(quote?.bids?.length ?? 0, quote?.asks?.length ?? 0);
}

/** 按方向解析对手价：买→卖一，卖→买一。 */
export function resolveOpponentPrice(quote: QuoteSnapshot | null, isBuy: boolean): number | null {
  const { bid, ask } = topOfBook(quote);
  return isBuy ? ask : bid;
}

/** 构造手动下单 payload（offset 由 action 决定；平仓走后端自动拆分）。
 *
 *  F-01：平多/平空必须按持仓方向报单——
 *  - 平多：direction=SHORT, offset=CLOSE（卖出）
 *  - 平空：direction=LONG, offset=CLOSE（买入） */
export function buildOrderPayload(params: {
  contract: string;
  action: OrderAction;
  priceType: PriceType;
  quote: QuoteSnapshot | null;
  manualPrice: number | null;
  quantity: number;
  stopLossPrice?: number | null;
  takeProfitPrice?: number | null;
}): Omit<ManualOrderIn, "account_id"> {
  const { contract, action, priceType, quote, manualPrice, quantity } = params;
  const isClose = action === "CLOSE_LONG" || action === "CLOSE_SHORT";
  const isBuy = isBuyAction(action);
  const direction = isBuy ? "LONG" : "SHORT";
  const offset = isClose ? "CLOSE" : "OPEN";
  let limitPrice: number | null = null;
  if (priceType === "OPPONENT") limitPrice = resolveOpponentPrice(quote, isBuy);
  else if (priceType === "LIMIT") limitPrice = manualPrice;
  else if (priceType === "LAST") limitPrice = _num(quote?.last);
  // MARKET → null（后端出口转换）
  const payload: Omit<ManualOrderIn, "account_id"> = {
    contract,
    direction,
    offset,
    quantity,
    price_type: priceType === "MARKET" ? "MARKET" : "LIMIT",
    limit_price: limitPrice === null ? null : String(limitPrice),
  };
  if (!isClose && params.stopLossPrice != null) {
    payload.stop_loss_price = String(params.stopLossPrice);
  }
  if (!isClose && params.takeProfitPrice != null) {
    payload.take_profit_price = String(params.takeProfitPrice);
  }
  return payload;
}

/** 合约代码 → 品种代码（`rb2701` → `rb`；带交易所前缀也能处理）。 */
function _symbolOfContract(contract: string): string {
  const bare = normalizeContract(contract) ?? contract;
  return bare.replace(/\d+$/, "") || bare;
}

/** 当前品种下实际有持仓的合约（数量 > 0），按总持仓量降序、同量按合约字典序。
 *
 *  F-03：详情页行情 `contract` 是主力合约，换月/持仓合约与主力不一致时不能用来平仓。
 *  平仓合约只能从这里取；无持仓返回空数组（调用方决定回退策略，不在此猜测）。 */
export function heldContractsOf(
  positions: { contract: string; symbol?: string; quantity: string | number }[],
  symbol: string,
): string[] {
  const totals = new Map<string, number>();
  for (const position of positions) {
    const quantity = Number(position.quantity);
    if (!position.contract || !Number.isFinite(quantity) || quantity <= 0) continue;
    if ((position.symbol || _symbolOfContract(position.contract)) !== symbol) continue;
    totals.set(position.contract, (totals.get(position.contract) ?? 0) + quantity);
  }
  return [...totals.entries()]
    .sort(([a, qtyA], [b, qtyB]) => qtyB - qtyA || a.localeCompare(b))
    .map(([contract]) => contract);
}

/** 可平量展示聚合（数据必须来自后端 positions，柜台快照优先）。
 *  仅当来源为 BROKER 且快照可用时，才作为平多/平空的可用性与数量边界（F-01）；
 *  LOCAL/刷新失败时不得据此拦截，由后端 409 兜底（W3-05）。 */
export function closeableOf(
  positions: { contract: string; direction: string; quantity: string | number }[],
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

/** 平仓方向解析（三键下单）：只按当前平仓合约的实际持仓判断。
 *
 *  - 仅多 → LONG（复用 CLOSE_LONG）；仅空 → SHORT（复用 CLOSE_SHORT）；
 *  - 双边 → 无法自动定向，必须由用户选择（reason=AMBIGUOUS）；
 *  - 无仓 → 不可平（reason=NONE）。
 *  外部终端的对冲仓只影响这里的方向选择，不改变后端禁止同合约锁仓。 */
export type CloseSide = "LONG" | "SHORT";
export type CloseSideReason = "NONE" | "AMBIGUOUS";

export interface CloseSideResolution {
  side: CloseSide | null;
  long: number;
  short: number;
  reason?: CloseSideReason;
}

export function resolveCloseSide(
  positions: { contract: string; direction: string; quantity: string | number }[],
  contract: string,
): CloseSideResolution {
  const { long, short } = closeableOf(positions, contract);
  if (long > 0 && short <= 0) return { side: "LONG", long, short };
  if (short > 0 && long <= 0) return { side: "SHORT", long, short };
  if (long > 0 && short > 0) return { side: null, long, short, reason: "AMBIGUOUS" };
  return { side: null, long, short, reason: "NONE" };
}

/** 下单前校验：返回错误信息或 null（通过）。
 *
 *  W3-05：可平量以后端柜台快照为准——前端不再用本地投影拒绝平仓；
 *  快照缺失/过期/可平量不足由后端返回 409/422，UI 原样展示后端错误。
 *  positions/contract 参数保留用于调用方兼容，但不参与校验。 */
export function validateOrder(params: {
  action: OrderAction;
  quantity: number;
  priceType: PriceType;
  manualPrice: number | null;
  quote: QuoteSnapshot | null;
  positions: { contract: string; direction: string; quantity: string }[];
  contract: string;
}): string | null {
  const { quantity, priceType, manualPrice, quote } = params;
  if (!Number.isInteger(quantity) || quantity <= 0) return "数量必须为正整数";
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

/** 涨跌方向（图表用）：平盘与昨收缺失一律 flat（灰），不得判红/绿（F-44）。 */
export type TrendTone = "up" | "down" | "flat";

export function trendTone(
  last: number | null | undefined,
  prevClose: number | null | undefined,
): TrendTone {
  const current = _num(last);
  const base = _num(prevClose);
  if (current === null || base === null || current === base) return "flat";
  return current > base ? "up" : "down";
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

/** 当前挂单能否改价/改量（W12-B1-C05 / S-01 入口条件）。
 *
 *  仅手工单、仅 PENDING/SUBMITTED、仅 LIMIT：
 *  - PARTIAL 已成交部分不可回滚，先撤单再手动重下（D-B1-3）；
 *  - 策略单改单会绕过策略逻辑，只允许撤单（D-B1-4）。 */
export function canAmendOrder(order: {
  instance_id: string;
  status: string;
  price_type: string;
}): boolean {
  return (
    order.instance_id === "manual" &&
    (order.status === "PENDING" || order.status === "SUBMITTED") &&
    order.price_type === "LIMIT"
  );
}

/** 构造改单 payload（C05）：只发送实际变化的字段，无变化返回 null。
 *
 *  `quantity` 是目标总数量（不是增量），后端会减去已成交量后重下剩余量。
 *  前端先拦“无变化”避免无意义的 422 AMEND_NO_CHANGE。 */
export function buildAmendPayload(
  order: { quantity: string; limit_price: string | null },
  price: number | null,
  quantity: number | null,
): AmendOrderIn | null {
  const payload: AmendOrderIn = {};
  if (price !== null && Number.isFinite(price) && price > 0) {
    const current = order.limit_price === null ? null : Number(order.limit_price);
    if (current !== price) payload.limit_price = String(price);
  }
  if (quantity !== null && Number.isInteger(quantity) && quantity > 0) {
    if (Number(order.quantity) !== quantity) payload.quantity = quantity;
  }
  return Object.keys(payload).length > 0 ? payload : null;
}
