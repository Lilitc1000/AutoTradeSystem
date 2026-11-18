/** md.quotes.batch 批量行情帧（tq_stream 单频道汇总）的解析与内容去重键。
 *
 * 后端契约（`processes/tq_stream.py::_batch_payload`）：
 *   { type:"quotes.batch", source:"tq", count, ts,
 *     quotes: { [symbol]: { ...QuoteSnapshot, quality, available, executable, live } } }
 * - 订阅失败/无行情的品种仍以 `quality=unavailable` 占位，列表品种集合必须稳定；
 * - 每条 entry 自带 source/quality，前端不得跨源拼接，也不得把 TQ batch 当 CTP
 *   主报价（来源/质量判定统一走 `lib/quote.mergeTickQuote`）；
 * - 后端「内容无变化不重发」，但一次变化会重发整批 86 品种；前端必须按品种再做
 *   内容去重，否则未变化品种会被重复追加分时点。
 *
 * 本文件只做结构收窄与内容签名，不依赖 Vue/DOM/store，可直接单测。
 */

import type { QuoteSnapshot, QuoteSource } from "../api/market";

/** 列表页唯一订阅频道：86 品种汇总为一条 SSE 消息。 */
export const QUOTE_BATCH_CHANNEL = "md.quotes.batch";

export interface QuoteBatchFrame {
  /** 发布源（后端恒为 tq）；缺失/未知按 null，不猜。 */
  source: QuoteSource | null;
  /** 本批最新行情时间；不参与展示，仅调试。 */
  ts: string | null;
  quotes: Record<string, QuoteSnapshot>;
}

function _isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * 解析一条 batch payload；结构不合法返回 null（坏帧忽略，不得写入行情）。
 *
 * `symbols` 给定时只保留列表当前订阅的品种：迟到的旧列表帧/串线帧不得往
 * 其他品种写 quotes/tickSeries。
 */
export function parseQuoteBatch(
  payload: unknown,
  symbols: readonly string[] | null = null,
): QuoteBatchFrame | null {
  if (!_isRecord(payload)) return null;
  // type 缺省视为兼容（发布端字段扩展/旧版本）；显式给了就必须匹配。
  if (payload.type !== undefined && payload.type !== "quotes.batch") return null;
  const rawQuotes = payload.quotes;
  if (!_isRecord(rawQuotes)) return null;
  const watch = symbols === null ? null : new Set(symbols);
  const quotes: Record<string, QuoteSnapshot> = {};
  for (const [key, raw] of Object.entries(rawQuotes)) {
    if (!_isRecord(raw)) continue;
    if (watch !== null && !watch.has(key)) continue;
    const symbol = typeof raw.symbol === "string" && raw.symbol.length > 0 ? raw.symbol : key;
    if (watch !== null && !watch.has(symbol)) continue;
    // 后端字段原样保留（字符串价格等），只补齐 symbol；渲染层已对缺失值兜底 `--`。
    quotes[symbol] = { ...(raw as unknown as QuoteSnapshot), symbol };
  }
  const source = payload.source === "tq" || payload.source === "ctp" ? payload.source : null;
  const ts = typeof payload.ts === "string" ? payload.ts : null;
  return { source, ts, quotes };
}

/**
 * 行情内容签名：判断 batch 帧内某品种是否真的变化（无变化不重复写）。
 *
 * 只取列表价格/涨跌幅与分时点相关字段；`quality/source/live` 变化也必须算变化
 * （收盘/恢复实时要刷新徽标与分时锁定），因此一并纳入。
 */
export function quoteContentKey(quote: QuoteSnapshot | null | undefined): string {
  if (!quote) return "";
  return [
    quote.ts ?? "",
    quote.last ?? "",
    quote.pre_settlement ?? "",
    quote.change_pct ?? "",
    quote.avg ?? "",
    quote.volume ?? "",
    quote.bid1 ?? "",
    quote.ask1 ?? "",
    quote.quality ?? "",
    quote.source ?? "",
    quote.live === true ? "1" : "0",
  ].join("|");
}
