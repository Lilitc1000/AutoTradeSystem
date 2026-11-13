/** 行情 API（P1）：品种列表 / K 线 / 实时快照。cookie 会话同源携带。 */

import { apiFetch } from "./client";

/** W12-B1-C18 流动性分组。 */
export type LiquidityTier = "HIGH" | "MEDIUM" | "TIER_100K" | "TIER_500K" | "LOW" | "UNKNOWN";

export interface InstrumentItem {
  symbol: string;
  name: string;
  exchange: string;
  multiplier: string;
  tick_size: string;
  margin_rate?: string;
  /** W12-B1-C18：近 20 日日均成交额分组（缺失降级 UNKNOWN）。 */
  liquidity_tier?: LiquidityTier;
  liquidity_basis?: string;
  last_close: number | null;
  prev_close: number | null;
  change_pct: number | null;
  closes?: number[];
  today_closes?: number[];
  /** 与 today_closes 一一对应的时间戳（ISO）——迷你走势按交易分钟定位用。 */
  today_ts?: string[];
  /** 所用交易日起点（ISO，回溯往日时非今天） */
  day_start?: string | null;
  /** 是否有夜盘（后端按近 14 天分钟数据推断） */
  has_night?: boolean;
  has_minute: boolean;
}

/** F80-C2：行情来源/质量一等字段（与后端 QuoteSnapshot.to_payload 契约一致）。 */
export type QuoteSource = "tq" | "ctp";
export type QuoteEnvironment = "LIVE" | "SIM";
/** 质量：可执行 / 仿真可执行 / 仅展示 / 研究 / 过期 / 不可用（设计 §7.2）。 */
export type QuoteQuality =
  | "executable"
  | "sim_executable"
  | "display_only"
  | "research_only"
  | "stale"
  | "unavailable";
/** quote_unavailable 原因码（设计 §7.4）。未知码按通用文案兜底，不直接展示给用户。 */
export type QuoteUnavailableReason =
  | "NO_ACTIVE_ACCOUNT"
  | "CTP_SESSION_UNAVAILABLE"
  | "CTP_NOT_SUBSCRIBED"
  | "CTP_NO_TICK"
  | "CTP_PERMISSION_DENIED"
  | "CTP_STALE"
  | "MARKET_CLOSED"
  | "CONTRACT_MISMATCH"
  | "INVALID_PAYLOAD"
  | "REDIS_UNAVAILABLE"
  | "TQ_NO_SNAPSHOT"
  | "TQ_STALE"
  | "PRE_SETTLEMENT_MISSING"
  | "DEPTH_UNAVAILABLE";

export interface BarRow {
  ts: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  open_interest: number | null;
}

export interface QuoteSnapshot {
  symbol: string;
  contract?: string | null;
  ts: string | null;
  last: number | string | null;
  /** F80：昨收仅作展示参考，**不参与涨跌幅**（INV-80-7）；历史响应可能带此字段。 */
  prev_close?: number | string | null;
  pre_close?: number | string | null;
  /** 昨结算价（期货涨跌幅的唯一法定基准；与快照同源，缺失即 `--`）。 */
  pre_settlement?: number | string | null;
  change?: number | null;
  change_pct?: number | null;
  /** 基准来源：必须等于 source（或 null）；不同源即视为不可算涨跌幅。 */
  change_base_source?: QuoteSource | null;
  change_unavailable_reason?: QuoteUnavailableReason | null;
  open?: number | string | null;
  high?: number | string | null;
  low?: number | string | null;
  avg?: number | string | null;
  volume?: number | string | null;
  open_interest?: number | string | null;
  turnover?: number | string | null;
  bid1?: number | string | null;
  ask1?: number | string | null;
  bids?: [string, string][];
  asks?: [string, string][];
  /** 实际有效档数（0–5）：CTP 有几档给几档，前端不得跨源补齐。 */
  depth_levels?: number;
  /** F80：来源/质量/环境为展示与入口门禁的一等字段。 */
  source?: QuoteSource | null;
  quality?: QuoteQuality | null;
  environment?: QuoteEnvironment | null;
  account_id?: number | null;
  available?: boolean;
  capability?: string | null;
  age_seconds?: number | null;
  quote_unavailable_reason?: QuoteUnavailableReason | null;
  live: boolean;
}

async function req<T>(path: string, signal?: AbortSignal): Promise<T> {
  const resp = await apiFetch(`/api/market${path}`, { signal });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(`API ${path} -> ${resp.status}: ${detail.slice(0, 200)}`);
  }
  return (await resp.json()) as T;
}

export async function quotesBatch(
  symbols: string[],
  signal?: AbortSignal,
): Promise<Record<string, QuoteSnapshot>> {
  const r = await apiFetch(
    `/api/market/quotes?symbols=${encodeURIComponent(symbols.join(","))}`,
    { signal },
  );
  if (!r.ok) throw new Error(`quotes ${r.status}`);
  const data = (await r.json()) as { quotes: Record<string, QuoteSnapshot> };
  return data.quotes;
}

export const marketApi = {
  instruments: () => req<{ instruments: InstrumentItem[] }>("/instruments"),
  bars: (symbol: string, interval: string, limit = 300) =>
    req<{ symbol: string; interval: string; bars: BarRow[]; source: string; hint?: string }>(
      `/bars?symbol=${encodeURIComponent(symbol)}&interval=${interval}&limit=${limit}`,
    ),
  quote: (symbol: string) => req<QuoteSnapshot>(`/quote?symbol=${encodeURIComponent(symbol)}`),
};
