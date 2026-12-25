/** 回测 API：任务/进度/报告/权益/分页成交。cookie 会话同源携带。
 *  参数扫描已迁入 `features/backtest/api.ts`（独立长请求 + 新契约）；
 *  其余请求走统一 15s 超时，避免页面永久 loading。 */

import { createApiRequester, queryString } from "./request";
import type { StrategyStateEvent } from "./strategies";
import type { RollingUniversePolicy } from "../lib/rollingUniverse";
import type { BacktestUniverseSummary } from "../lib/backtestUniverse";

export type { BacktestUniverseSummary } from "../lib/backtestUniverse";

export interface BacktestRunSummary {
  run_id: string;
  owner_id: number | null;
  strategy_id: string;
  /** 策略展示名（内置策略/历史任务可能为 null）。 */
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
  /** 自动跟踪派生摘要；旧任务缺省按手动任务原样显示。 */
  universe_mode?: "symbols" | "auto_turnover" | string | null;
  universe_policy?: RollingUniversePolicy | null;
  universe_summary?: BacktestUniverseSummary | null;
}

/** 逐笔费用构成（成本设计 §7 契约）。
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
  /** 滑点成本；旧任务 / 未记录为 null。 */
  slippage_cost?: string | null;
  /** 手续费构成明细；旧任务 / 未记录为 null。 */
  fee_detail?: BacktestFeeDetail | null;
}

/** 报告 cost.profile_versions 单项（设计 §7）。 */
export interface BacktestCostProfileVersion {
  symbol: string;
  version: number;
  effective_from: string;
  source: string;
}

/** 报告成本块（落 `config.cost`；旧任务无此块）。 */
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
  /** 普通用户强制 mine；admin 默认 mine。 */
  scope?: "mine" | "all";
  /** admin 指定 owner 时只查该用户。 */
  owner_id?: number | null;
}

/** B-5：换月复权方式；ratio 保收益率（默认）、difference 保点数、none 不复权。 */
export type RollAdjustMode = "difference" | "ratio" | "none";

export interface BacktestReport {
  run_id: string;
  config: Record<string, unknown> & {
    strategy_type?: string;
    strategy_name?: string;
    signal_intervals?: string[];
    execution_interval?: string;
    roll_mode?: string;
    /** 实际生效的复权口径（IR 报告恒为 none）。 */
    roll_adjust?: RollAdjustMode | string;
    /** B-5：请求值（IR 未接入后复权时与 roll_adjust 不同）。 */
    roll_adjust_requested?: RollAdjustMode | string;
    /** B-5：请求口径是否真的生效；旧报告缺省（undefined）。 */
    roll_adjust_applicable?: boolean;
    /** B-5：不适用原因码；currently `IR_ROLL_ADJUST_UNSUPPORTED`。 */
    roll_adjust_reason?: string | null;
    roll_count?: number;
    roll_verified?: number;
    roll_unverified?: number;
    roll_tdx?: number;
    roll_tqsdk?: number;
    roll_mapping_exceptions?: number;
    /** IR 回测契约标识（旧报告缺省）。 */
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
    /** W-RC-C15：成本快照；旧任务无此字段。 */
    cost?: BacktestCost;
    /** 自动跟踪策略冻结的跟踪条件与摘要；旧任务/手动无此字段。 */
    universe_policy?: RollingUniversePolicy | null;
    universe?: Record<string, unknown> | null;
  };
  /** 自动跟踪报告摘要（旧报告缺省）。 */
  universe_policy?: RollingUniversePolicy | null;
  universe_summary?: BacktestUniverseSummary | null;
  universe?: Record<string, unknown> | null;
  metrics: Record<string, string | number>;
  signal_stats: Record<string, number>;
  equity_points?: number;
  trade_count?: number;
  created_at?: string | null;
}

export interface BacktestJobPayload {
  /** 自动跟踪回测不发送客户端品种（必须省略）；手动回测保持显式列表。 */
  symbols?: string[];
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
  /** B-5：换月复权口径，后端默认 ratio；IR 策略实际按 none 运行并在报告标注。 */
  roll_adjust?: RollAdjustMode;
}

/** 回测状态时间线（Parquet，与实盘事件同 schema）。 */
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

/** 回测逐日名单原始响应；字段由后端契约定义，展示前经 lib/backtestUniverse 规整。 */
export type BacktestUniverseResponse = Record<string, unknown>;

/** 回测结构化错误：保留状态与 code 供自动跟踪失败文案映射；message 为后端中文提示。 */
export class BacktestApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly context: Record<string, unknown> | null;
  readonly path: string | null;

  constructor(message: string, status: number, code: string | null = null, context: Record<string, unknown> | null = null, path: string | null = null) {
    super(message);
    this.name = "BacktestApiError";
    this.status = status;
    this.code = code;
    this.context = context;
    this.path = path;
  }
}

function _backtestError(path: string, status: number, text: string): BacktestApiError {
  const fallback = `API ${path} -> ${status}: ${text.slice(0, 300)}`;
  try {
    const body = JSON.parse(text) as { detail?: unknown };
    const detail = body.detail;
    if (typeof detail === "string") return new BacktestApiError(detail, status, null, null, path);
    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      const structured = detail as { code?: unknown; message?: unknown; context?: unknown; path?: unknown };
      return new BacktestApiError(
        typeof structured.message === "string" ? structured.message : fallback,
        status,
        typeof structured.code === "string" ? structured.code : null,
        structured.context && typeof structured.context === "object" ? (structured.context as Record<string, unknown>) : null,
        typeof structured.path === "string" ? structured.path : path,
      );
    }
    if (Array.isArray(detail)) {
      const parts = detail
        .map((item) => (item && typeof item === "object" && typeof (item as { msg?: unknown }).msg === "string" ? (item as { msg: string }).msg : null))
        .filter((item): item is string => item !== null);
      return new BacktestApiError(parts.join("；") || fallback, status, null, null, path);
    }
  } catch {
    // 非 JSON 响应保留模板，交 errorText 做中文兜底。
  }
  return new BacktestApiError(fallback, status, null, null, path);
}

/** 回测域 request：字符串 detail 直出，其余保留原文模板供 errorText 解析。 */
const req = createApiRequester("/api/backtest", { detail: "string", limit: 300 });
/** 新建任务/逐日名单使用结构化错误（保留 code，便于自动跟踪失败文案映射与 404/422 区分）。 */
const structuredReq = createApiRequester("/api/backtest", {
  parseError: (path) => (status, text) => _backtestError(path, status, text),
});

export const backtestApi = {
  runs: (query: BacktestRunQuery = {}) =>
    req<{ runs: BacktestRunSummary[] }>(
      "GET",
      `/runs${queryString({
        limit: query.limit ?? 50,
        scope: query.scope,
        owner_id: query.owner_id ?? undefined,
      })}`,
    ),
  create: (payload: BacktestJobPayload) => structuredReq<{ run_id: string; status: string }>("POST", "/jobs", payload),
  run: (runId: string) => req<BacktestRunSummary>("GET", `/runs/${encodeURIComponent(runId)}`),
  cancel: (runId: string) => req<{ run_id: string; status: string }>("POST", `/runs/${encodeURIComponent(runId)}/cancel`),
  /** 交易明细分页（limit 上限 500）。 */
  trades: (runId: string, offset = 0, limit = 200) =>
    req<BacktestTradePage>("GET", `/runs/${encodeURIComponent(runId)}/trades${queryString({ offset, limit })}`),
  report: (runId: string) =>
    req<{
      run_id: string;
      status: string;
      error: string | null;
      report: BacktestReport | null;
      trades: BacktestTrade[];
    }>("GET", `/reports/${encodeURIComponent(runId)}`),
  equity: (runId: string, maxPoints = 2000) =>
    req<{ run_id: string; points: EquityPoint[] }>("GET", `/runs/${encodeURIComponent(runId)}/equity${queryString({ max_points: maxPoints })}`),
  /** 自动跟踪逐日名单；静态/旧报告 422，未记录/缺失 404（UI 显式“不适用”，不补造）。 */
  universe: (runId: string) => structuredReq<BacktestUniverseResponse>("GET", `/runs/${encodeURIComponent(runId)}/universe`),
  /** 状态时间线分页；旧报告无文件时返回空集合（不报错）。 */
  timeline: (runId: string, query: BacktestTimelineQuery = {}) =>
    req<BacktestTimelineResponse>(
      "GET",
      `/runs/${encodeURIComponent(runId)}/timeline${queryString({
        offset: query.offset ?? 0,
        limit: query.limit ?? 500,
        symbol: query.symbol ?? undefined,
        rule_id: query.rule_id ?? undefined,
        event_type: query.event_type ?? undefined,
      })}`,
    ),
};
