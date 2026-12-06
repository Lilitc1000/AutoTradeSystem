/** 行情 API（P1）：品种列表 / K 线 / 实时快照。cookie 会话同源携带。 */

import { apiFetch } from "./client";

/** W12-B1-C18 旧流动性六档（B7 兼容期保留，语义不变；勿用于新分组）。 */
export type LiquidityTier = "HIGH" | "MEDIUM" | "TIER_100K" | "TIER_500K" | "LOW" | "UNKNOWN";

/** B7/R-20：交易所适当性分组对外值。
 *  后端内部 `NO_GATE` 一律序列化为 `RETAIL`；前端不接受也不展示内部值。 */
export type LiquidityGroup = "GATE_500K" | "GATE_100K" | "RETAIL" | "UNKNOWN";

/** B7/R-21：散户组评级；`UNKNOWN` 表示评分缺失（不默认勾选）。 */
export type RetailGrade = "HIGH" | "MEDIUM" | "LOW" | "UNKNOWN";

/** 散户评级原因码（后端 key，前端映射中文，不直接展示）。 */
export type RetailReason =
  | "TOP20"
  | "RANK_21_40"
  | "RANK_BEYOND_40"
  | "NO_SCORE"
  | "NOT_ELIGIBLE"
  | "NO_MAPPING";

/** B7：流动性元信息；旧后端无此字段。审计字段（source_url 等）前端不展示。 */
export interface LiquidityMeta {
  /** 快照交易日（YYYY-MM-DD）；stale 提示用。 */
  as_of?: string | null;
  /** 快照不可用/过期：默认集合为空，需手动选择。 */
  stale?: boolean;
  /** NO_SNAPSHOT | STALE | CALENDAR_UNAVAILABLE | MAP_UNAVAILABLE（未知码按通用文案）。 */
  stale_reason?: string | null;
  /** 后端权威默认集合（散户组高 + 中）；stale 时为空数组。 */
  default_symbols?: string[];
  high_max_rank?: number;
  medium_max_rank?: number;
  score_basis?: string;
}

export interface InstrumentItem {
  symbol: string;
  name: string;
  exchange: string;
  multiplier: string;
  tick_size: string;
  margin_rate?: string;
  /** B7/R-20：适当性三组（旧后端缺失 → 前端按 `liquidity_tier` 兼容展示）。 */
  liquidity_group?: LiquidityGroup | null;
  liquidity_group_label?: string | null;
  /** B7/R-21：散户组 20 日日均成交额评分（原值，单位元）。 */
  retail_score?: number | string | null;
  retail_rank?: number | null;
  retail_grade?: RetailGrade | null;
  retail_grade_label?: string | null;
  retail_reason?: RetailReason | string | null;
  /** 仅散户组高/中评级为 true；门槛组恒为 false。 */
  default_selected?: boolean | null;
  /** B7 兼容期：旧六档（语义不变），新字段缺失时前端回退它。 */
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
/** 质量：可执行 / 仿真可执行 / 仅展示 / 研究 / 已收盘 / 过期 / 不可用（设计 §7.2）。
 *  `closed` 是「已收盘」：价格/涨跌幅/走势保留展示，但不是实时行情、不可执行。 */
export type QuoteQuality =
  | "executable"
  | "sim_executable"
  | "display_only"
  | "research_only"
  | "closed"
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

/** 单根 K 线的数据源（CTP-B/E，canonical/源频道 payload 的 `source`）。
 *  - `ctp`：md_gateway 实时聚合；`tq`：tq_stream（canonical 回退时 LIVE 需标「TQ 回退」）；
 *  - `tick`：tq_stream tick 兜底（`provisional=true`，只展示不驱动策略）；
 *  - `tdx`/`legacy`：离线补齐/旧文件无 source 列（展示为「历史」）。
 *  与 quote 的 `QuoteSource`（tq|ctp）**不是同一字段**，不得混用。 */
export type BarSource = "ctp" | "tq" | "tick" | "tdx" | "legacy";

export interface BarRow {
  ts: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  open_interest: number | null;
  /** REST 行默认 final；day forming（从 1m 聚合、盘中仍变化）显式 false，
   *  前端不得把它登记为已定稿（否则 SSE 同 ts forming 会被锁死）。 */
  final?: boolean;
  /** 缺首根/不完整（原 day 缺窗口首根；CTP-E 起按周期解释）→ 只展示。 */
  partial?: boolean;
  /** tick 兜底行：只展示、不驱动策略；不得当作 TQ 定稿。 */
  provisional?: boolean;
  /** 该根 bar 的单源标记；REST 历史行当前不带该字段 → 展示「历史」。 */
  source?: BarSource | null;
  /** CTP 源 bar 的账号/合约（INV-CTP-02）；非 CTP 行为 null/缺失，不跨源拼接。 */
  account_id?: number | null;
  contract?: string | null;
}

/** 后端可用周期（`/api/market/intervals`）；前端不再硬编码周期列表。 */
export interface MarketInterval {
  key: string;
  minutes: number;
}

/** B-5：换月事件状态。NO_ROLL_DATA=事件文件缺失，NO_EVENT_DATA=该品种无事件，
 *  ROLL_DATA_INVALID=事件文件损坏；三者均按空列表处理，不伪造事件。 */
export type RollEventStatus =
  | "OK"
  | "NO_EVENT_DATA"
  | "NO_ROLL_DATA"
  | "ROLL_DATA_INVALID";

/** B-5：`GET /api/market/roll-events?symbol=` 单条换月事件。
 *  价格为后端 float 解析结果（缺失为 null）；只用于图表标记，不参与行情主链路。 */
export interface RollEvent {
  ts: string;
  old_contract: string;
  new_contract: string;
  old_price: number | null;
  new_price: number | null;
  source?: string | null;
  verified?: boolean | null;
}

export interface RollEventsResponse {
  symbol: string;
  /** 事件文件名（roll_events_validated.json / roll_events.json）；缺失为 null。 */
  source?: string | null;
  available: boolean;
  status: RollEventStatus | string;
  events: RollEvent[];
  /** ROLL_DATA_INVALID 时的调试信息；页面不得直出。 */
  message?: string | null;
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

interface MarketRequestOptions {
  signal?: AbortSignal;
  method?: string;
  body?: unknown;
}

async function req<T>(path: string, options: MarketRequestOptions = {}): Promise<T> {
  const resp = await apiFetch(`/api/market${path}`, options);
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

/** F80-C1 手动查看（MANUAL_VIEW）短租响应。
 *  后端只保证 `(account_id, symbol)` 登记/续租语义，字段可能扩展；前端按
 *  `lib/manual_view.ts` 做宽容解析，绝不把响应当作实时行情或权限边界。 */
export type ManualViewResult = Record<string, unknown>;

export const marketApi = {
  /** B7：`liquidity_meta` 仅新后端返回；旧响应缺省时前端按旧 `liquidity_tier` 兼容。 */
  instruments: () =>
    req<{ instruments: InstrumentItem[]; liquidity_meta?: LiquidityMeta | null }>("/instruments"),
  intervals: () => req<{ intervals: MarketInterval[] }>("/intervals"),
  /** 响应顶层 `source` 是数据层来源（parquet-* / none），**不是**单根 bar 的
   *  `BarRow.source`；页面不得把顶层 source 映射成 CTP/TQ 徽标。 */
  bars: (symbol: string, interval: string, limit = 300) =>
    req<{ symbol: string; interval: string; bars: BarRow[]; source: string; hint?: string }>(
      `/bars?symbol=${encodeURIComponent(symbol)}&interval=${interval}&limit=${limit}`,
    ),
  quote: (symbol: string) => req<QuoteSnapshot>(`/quote?symbol=${encodeURIComponent(symbol)}`),
  /** F80-C1：登记/续租当前账号对该品种的 CTP 手动查看需求（后端 TTL 60s，前端 30s 续租）。 */
  manualView: (payload: { account_id: number; symbol: string }) =>
    req<ManualViewResult>("/ctp/manual-view", { method: "POST", body: payload }),
  /** B-5：当前品种的换月事件（登录用户只读）。失败/无数据均返回空事件，
   *  页面按 status 静默处理，不阻断行情主链路。 */
  rollEvents: (symbol: string, signal?: AbortSignal) =>
    req<RollEventsResponse>(`/roll-events?symbol=${encodeURIComponent(symbol)}`, { signal }),
};
