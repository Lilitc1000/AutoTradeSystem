/** 回测 API：任务/进度/报告/权益/分页成交。cookie 会话同源携带。
 *  参数扫描是同步长请求（整批网格在后端跑完才返回），显式豁免客户端超时；
 *  其余请求走统一 15s 超时，避免页面永久 loading。 */

import { apiFetch } from "./client";
import type { StrategyStateEvent } from "./strategies";

export interface BacktestRunSummary {
  run_id: string;
  owner_id: number | null;
  strategy_id: string;
  /** W12-B1-C16：策略展示名（内置策略/历史任务可能为 null）。 */
  strategy_name: string | null;
  param_version: number;
  universe: string[];
  interval_minutes: number;
  status: string;
  progress: number;
  retry_count: number;
  error: string | null;
  created_at: string;
  /** R-11.3：后端实际回测区间（ISO datetime）。创建时=创建时刻，完成后=权益首尾；
   *  旧后端可能缺字段，渲染层仍需兜底 `--`。 */
  start_date: string | null;
  end_date: string | null;
  started_at: string | null;
  finished_at: string | null;
}

/** 逐笔费用构成（成本设计 §7；B2 契约）。
 *  后端尚未落库时字段缺失，渲染层必须显示“不适用”，不得用 0 冒充。 */
export interface BacktestFeeDetail {
  /** 交易所标准计费模式：PER_LOT / BY_NOTIONAL / PER_LOT_PLUS_NOTIONAL。 */
  commission_mode?: string;
  /** 交易所标准手续费合计（按手 + 按额）。 */
  exchange_fee?: string | null;
  /** 券商每手加收（默认 0.01 元/手）。 */
  broker_per_lot_fee?: string | null;
  /** 券商按成交额加收比例。 */
  broker_rate?: string | null;
  /** 平仓桶：TODAY / YESTERDAY；开仓为 null。 */
  close_bucket?: "TODAY" | "YESTERDAY" | string | null;
  /** 单笔最低手续费配置值。 */
  min_commission_per_order?: string | null;
  /** 本笔是否触发最低手续费。 */
  min_applied?: boolean | null;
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
  /** 滑点成本（B2）；旧任务 / 未记录为 null。 */
  slippage_cost?: string | null;
  /** 手续费构成明细（B2）；旧任务 / 未记录为 null。 */
  fee_detail?: BacktestFeeDetail | null;
}

/** 报告 cost.profile_versions 单项（设计 §7）。 */
export interface BacktestCostProfileVersion {
  symbol: string;
  version: number;
  effective_from: string;
  source: string;
}

/** 报告成本块（设计 §7 为顶层 `report.cost`；后端当前落 `config.cost`，旧任务无此块）。 */
export interface BacktestCost {
  snapshot_hash: string;
  profile_versions: BacktestCostProfileVersion[];
  commission_mode: string;
  broker_per_lot_fee: string;
  commission_total: string;
  slippage_mode: string;
  slippage_total: string;
  roll_cost: string;
  margin_peak: string;
  margin_peak_utilization_pct: string;
  margin_insufficient_rejects: number;
  /** 所有品种均为 BROKER_SETTLEMENT 时为 true；基准值只可相对比较。 */
  comparable: boolean;
}

export interface BacktestTradePage {
  run_id: string;
  total: number;
  trades: BacktestTrade[];
}

export interface BacktestRunQuery {
  limit?: number;
  /** W12-B1-C16：普通用户强制 mine；admin 默认 mine。 */
  scope?: "mine" | "all";
  /** admin 指定 owner 时只查该用户。 */
  owner_id?: number | null;
}

export interface BacktestReport {
  run_id: string;
  /** 设计 §7 的报告顶层成本块；后端当前落 `config.cost`，前端兼容两者并优先本字段。 */
  cost?: BacktestCost;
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
    /** B8-B：IR 回测契约标识（旧报告缺省）。 */
    kind?: string;
    plan_schema_version?: number;
    plan_hash?: string;
    plan_source?: "form_generated" | "custom_code";
    ir_schema_version?: number;
    compiled_hash?: string;
    rules?: { id: string; name: string; summary?: string }[];
    execution_price_source?: string;
    intent_cancelled_reason?: string;
    timeline_summary?: Record<string, unknown>;
    lookahead_check?: Record<string, unknown>;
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
      /** 换月成本（设计 §14.4 成本列）：成本模型未接入/无基准价时为
       *  "NOT_APPLICABLE"；旧报告缺省 → 页面显示“不适用”，不得按 0 处理。 */
      cost?: string | null;
    }[];
    /** W-RC-C15：成本快照（当前后端落点，兼容读取）；旧任务无此字段。 */
    cost?: BacktestCost;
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
  /** R-11.3：可选自然日区间（YYYY-MM-DD，含起止）；null = 全部历史。 */
  start_date?: string | null;
  end_date?: string | null;
}

/** B6.5：扫描请求 = 单信号周期 + 结构化参数网格（最多 2 个参数）。
 *  后端扫描只用信号周期加载 bars，执行周期固定默认值且不参与扫描，因此不发送。 */
export interface BacktestScanPayload extends Omit<BacktestJobPayload, "execution_interval"> {
  grid: Record<string, number[]>;
}

/** B8-B：回测状态时间线（Parquet，与实盘事件同 schema）。 */
export interface BacktestTimelineResponse {
  run_id: string;
  source: "parquet";
  items: StrategyStateEvent[];
  total: number;
  has_more: boolean;
}

export interface BacktestTimelineQuery {
  offset?: number;
  limit?: number;
  symbol?: string | null;
  rule_id?: string | null;
  event_type?: string | null;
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

async function req<T>(
  method: string,
  path: string,
  body?: unknown,
  options: { signal?: AbortSignal; timeoutMs?: number | null } = {},
): Promise<T> {
  const resp = await apiFetch(`/api/backtest${path}`, {
    method,
    body,
    signal: options.signal,
    timeoutMs: options.timeoutMs,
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
  runs: (query: BacktestRunQuery = {}) => {
    const params = new URLSearchParams({ limit: String(query.limit ?? 50) });
    if (query.scope) params.set("scope", query.scope);
    if (query.owner_id) params.set("owner_id", String(query.owner_id));
    return req<{ runs: BacktestRunSummary[] }>("GET", `/runs?${params.toString()}`);
  },
  create: (payload: BacktestJobPayload) => req<{ run_id: string; status: string }>("POST", "/jobs", payload),
  /** 同步扫描可能持续数分钟；timeoutMs=null 由页面/后端任务生命周期兜底，
   *  不能因 15s 客户端超时把仍在计算的任务误判为失败。 */
  scan: (payload: BacktestScanPayload, signal?: AbortSignal) =>
    req<ScanResponse>("POST", "/scan", payload, { signal, timeoutMs: null }),
  run: (runId: string) => req<BacktestRunSummary>("GET", `/runs/${encodeURIComponent(runId)}`),
  cancel: (runId: string) => req<{ run_id: string; status: string }>("POST", `/runs/${encodeURIComponent(runId)}/cancel`),
  /** W12-B1-C17：交易明细分页（limit 上限 500）。 */
  trades: (runId: string, offset = 0, limit = 200) =>
    req<BacktestTradePage>(
      "GET",
      `/runs/${encodeURIComponent(runId)}/trades?offset=${offset}&limit=${limit}`,
    ),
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
  /** B8-B：状态时间线分页；旧报告无文件时返回空集合（不报错）。 */
  timeline: (runId: string, query: BacktestTimelineQuery = {}) => {
    const params = new URLSearchParams({
      offset: String(query.offset ?? 0),
      limit: String(query.limit ?? 500),
    });
    if (query.symbol) params.set("symbol", query.symbol);
    if (query.rule_id) params.set("rule_id", query.rule_id);
    if (query.event_type) params.set("event_type", query.event_type);
    return req<BacktestTimelineResponse>(
      "GET",
      `/runs/${encodeURIComponent(runId)}/timeline?${params.toString()}`,
    );
  },
};
