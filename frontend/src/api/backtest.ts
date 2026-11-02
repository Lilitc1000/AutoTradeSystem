/** 回测 API：任务/进度/报告/权益。cookie 会话同源携带。 */

export interface BacktestRunSummary {
  run_id: string;
  owner_id: number | null;
  strategy_id: string;
  param_version: number;
  universe: string[];
  interval_minutes: number;
  status: string;
  progress: number;
  retry_count: number;
  error: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface BacktestTrade {
  symbol: string;
  contract: string;
  direction: string;
  offset: string;
  quantity: string;
  price: string;
  commission: string;
  pnl: string | null;
  ts: string;
}

export interface BacktestReport {
  run_id: string;
  config: Record<string, unknown> & {
    strategy_type?: string;
    strategy_name?: string;
    signal_intervals?: string[];
    execution_interval?: string;
    roll_mode?: string;
    roll_adjust?: string;
    roll_count?: number;
    roll_verified?: number;
    roll_unverified?: number;
    roll_tdx?: number;
    roll_tqsdk?: number;
    roll_mapping_exceptions?: number;
    roll_events?: {
      symbol: string;
      ts: string;
      old_contract: string;
      new_contract: string;
      old_price: string;
      new_price: string;
      source?: string;
      verified?: boolean;
      validation?: string;
      mapping_override?: string;
    }[];
  };
  metrics: Record<string, string | number>;
  signal_stats: Record<string, number>;
  equity_points?: number;
  trade_count?: number;
  created_at?: string | null;
}

export interface BacktestJobPayload {
  symbols: string[];
  interval?: string;
  strategy_id?: string;
  strategy_version?: number;
  signal_intervals?: string[];
  execution_interval?: string;
  params?: Record<string, unknown>;
  risk_per_trade_pct?: string;
  stop_multiplier?: string;
  initial_capital?: string;
}

export interface EquityPoint {
  ts: string;
  equity: string;
}

export interface ScanResult {
  params: Record<string, string>;
  total_return_pct: string;
  max_drawdown_pct: string;
  sharpe: string;
  round_trips: number;
}

export interface ScanResponse {
  grid: Record<string, string[]>;
  results: ScanResult[];
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`/api/backtest${path}`, {
    method,
    credentials: "include",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) {
    const text = await resp.text();
    let message = `API ${path} -> ${resp.status}: ${text.slice(0, 300)}`;
    try {
      const data = JSON.parse(text) as { detail?: unknown };
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      // 保留原文
    }
    throw new Error(message);
  }
  return (await resp.json()) as T;
}

export const backtestApi = {
  runs: (limit = 50) => req<{ runs: BacktestRunSummary[] }>("GET", `/runs?limit=${limit}`),
  create: (payload: BacktestJobPayload) => req<{ run_id: string; status: string }>("POST", "/jobs", payload),
  scan: (payload: BacktestJobPayload & { grid: Record<string, unknown[]> }) =>
    req<ScanResponse>("POST", "/scan", payload),
  run: (runId: string) => req<BacktestRunSummary>("GET", `/runs/${encodeURIComponent(runId)}`),
  cancel: (runId: string) => req<{ run_id: string; status: string }>("POST", `/runs/${encodeURIComponent(runId)}/cancel`),
  report: (runId: string) =>
    req<{ run_id: string; status: string; error: string | null; report: BacktestReport | null; trades: BacktestTrade[] }>(
      "GET",
      `/reports/${encodeURIComponent(runId)}`,
    ),
  equity: (runId: string, maxPoints = 2000) =>
    req<{ run_id: string; points: EquityPoint[] }>(
      "GET",
      `/runs/${encodeURIComponent(runId)}/equity?max_points=${maxPoints}`,
    ),
};
