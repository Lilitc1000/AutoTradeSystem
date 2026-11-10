/** 行情快照数值解析（S-02/R-16）：实时快照与 SSE tick 共用。
 *
 * 背景（F-71 / S-02 实测）：
 * - SSE tick payload 只带 pre_settlement/prev_close，**不带 change_pct**，
 *   直接覆盖 quotes 后页面涨幅变 `--`；
 * - 后端 `GET /api/market/quotes` 原样返回 Redis 快照，也不补算；
 * - tq_stream 写入的 high/low 为 null（字段名问题由后端修，本轮只做前端回退）。
 * 前端展示层必须自己解析数值并算涨幅；基准/最新价缺失时显示 `--`，不猜测。
 */

export type QuoteValue = number | string | null | undefined;

/** 宽松数值解析：空串/null/非法值 → null。 */
export function num(value: QuoteValue): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 行情快照中与涨跌计算相关的字段（QuoteSnapshot 的子集）。 */
export interface ChangeFields {
  last?: QuoteValue;
  change_pct?: QuoteValue;
  pre_settlement?: QuoteValue;
  prev_close?: QuoteValue;
  pre_close?: QuoteValue;
}

/** 期货涨跌基准：昨结算价优先（期货口径），缺失/0 才回退昨收。 */
export function quoteBase(quote: ChangeFields | null | undefined): number | null {
  if (!quote) return null;
  for (const value of [num(quote.pre_settlement), num(quote.prev_close), num(quote.pre_close)]) {
    if (value !== null && value > 0) return value;
  }
  return null;
}

/** 最新价（实时快照字段）。 */
export function quoteLast(quote: ChangeFields | null | undefined): number | null {
  return quote ? num(quote.last) : null;
}

/** 涨跌幅（%）：优先后端 change_pct，缺失时用 last/基准补算；无法计算返回 null。 */
export function quoteChangePct(quote: ChangeFields | null | undefined): number | null {
  if (!quote) return null;
  const provided = num(quote.change_pct);
  if (provided !== null) return provided;
  const last = num(quote.last);
  const base = quoteBase(quote);
  if (last === null || base === null) return null;
  return Math.round(((last - base) / base) * 10_000) / 100;
}
