/** 行情 API（P1）：品种列表 / K 线 / 实时快照。cookie 会话同源携带。 */

export interface InstrumentItem {
  symbol: string;
  name: string;
  exchange: string;
  multiplier: string;
  tick_size: string;
  margin_rate?: string;
  last_close: number | null;
  prev_close: number | null;
  change_pct: number | null;
  closes?: number[];
  today_closes?: number[];
  has_minute: boolean;
}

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
  ts: string;
  last: number | string;
  prev_close?: number | string | null;
  change?: number | null;
  change_pct?: number | null;
  open?: number | string | null;
  high?: number | string | null;
  low?: number | string | null;
  avg?: number | string | null;
  volume?: number | string | null;
  open_interest?: number | string | null;
  bid1?: number | string | null;
  ask1?: number | string | null;
  bids?: [string, string][];
  asks?: [string, string][];
  live: boolean;
}

async function req<T>(path: string): Promise<T> {
  const resp = await fetch(`/api/market${path}`, { credentials: "include" });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(`API ${path} -> ${resp.status}: ${detail.slice(0, 200)}`);
  }
  return (await resp.json()) as T;
}

export async function quotesBatch(symbols: string[]): Promise<Record<string, QuoteSnapshot>> {
  const r = await fetch(`/api/market/quotes?symbols=${encodeURIComponent(symbols.join(","))}`);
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
