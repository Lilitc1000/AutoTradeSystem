/** 领域类型：与后端 trading router payload 同构（Decimal 以 str 传输）。 */

export interface Position {
  id: number;
  instance_id: string;
  contract: string;
  symbol: string;
  direction: "LONG" | "SHORT";
  quantity: string;
  today_quantity: string;
  yesterday_quantity: string;
  avg_price: string | null;
  updated_at: string | null;
  account_id?: number | null;
  source?: "LOCAL" | "BROKER" | "SETTLEMENT";
  /** F-10：后端权威浮盈浮亏（BROKER=逐持仓柜台字段；DERIVED=后端均价+行情；null=不可得）。 */
  float_pnl?: string | null;
  float_pnl_source?: "BROKER" | "DERIVED" | null;
}

export interface Order {
  id: number;
  order_id: string;
  instance_id: string;
  signal_id: string | null;
  contract: string;
  symbol: string;
  direction: "LONG" | "SHORT";
  offset: string;
  quantity: string;
  price_type: string;
  limit_price: string | null;
  status: "PENDING" | "SUBMITTED" | "PARTIAL" | "FILLED" | "CANCELLED" | "REJECTED";
  filled_quantity: string;
  avg_fill_price: string | null;
  reject_reason: string | null;
  /** 柜台报单时间原样（HH:MM:SS）；缺失为 null/undefined。 */
  broker_insert_time?: string | null;
  /** 柜台交易日原样（YYYYMMDD）；缺失为 null/undefined。 */
  broker_trading_day?: string | null;
  /** 本地接收/建单时间（ISO）。 */
  created_at: string;
  /** 后端显式命名的本地接收时间（= created_at）；旧响应可能缺失。 */
  local_received_at?: string | null;
  updated_at: string;
}

export interface Trade {
  id: number;
  order_pk: number;
  quantity: string;
  price: string;
  commission: string;
  ts: string;
  /** C06：列表项补充的订单维度字段（历史/无订单行可能为 null）。 */
  account_id?: number | null;
  order_id?: string | null;
  instance_id?: string | null;
  symbol?: string | null;
  contract?: string | null;
  direction?: "LONG" | "SHORT" | null;
  offset?: string | null;
  pnl?: string | null;
  trade_id?: string | null;
  trade_date?: string | null;
  /** 柜台报单时间/交易日原样（所属订单）；缺失为 null/undefined。 */
  broker_insert_time?: string | null;
  broker_trading_day?: string | null;
  /** 本地接收时间；旧响应可能缺失。 */
  local_received_at?: string | null;
  created_at?: string | null;
}

/** F-97：后端逐字段来源码（BROKER 柜台 / DAILY_PNL 本地日切 / DERIVED 推导 / ESTIMATE 估算）。 */
export type AccountFieldSource = "BROKER" | "SETTLEMENT" | "DAILY_PNL" | "DERIVED" | "ESTIMATE";

export type AccountSummaryField =
  | "equity"
  | "realized"
  | "unrealized"
  | "margin_used"
  | "available";

export interface AccountSummary {
  equity: string;
  realized: string;
  unrealized: string;
  margin_used: string;
  available: string;
  risk_ratio: string;
  position_count: number;
  initial_capital: string;
  pnl_date: string | null;
  /** 旧字段：仅表示总权益无柜台快照的本地估算；逐字段口径以 field_sources 为准。 */
  estimated: boolean;
  /** F-97：五项资金指标逐字段来源；旧响应可能缺失，缺时按 estimated_fields/未知兜底。 */
  field_sources?: Partial<Record<AccountSummaryField, AccountFieldSource>>;
  /** F-97：来源为 ESTIMATE 的字段名列表（field_sources 的派生视图）。 */
  estimated_fields?: AccountSummaryField[];
  source?: "LOCAL" | "BROKER" | "SETTLEMENT";
  broker_checked_at?: string | null;
  account_id?: number | null;
  /** 默认 self；owner_id 为显式 owner 视图。 */
  owner_id?: number | null;
  scope?: "self" | "owner" | "account" | "aggregate";
  /** 只有显式 aggregate=true 才为真（admin 身份不再隐含全量）。 */
  aggregate?: boolean;
  pnl_scope?: "account" | "owned" | "aggregate";
  daily_pnl_available?: boolean;
  /** 账户资金是否可用：仅柜台 Balance（客户权益）为 true；本地日切/估算不得冒充账户权益。 */
  funds_available?: boolean;
  /** 最后结算单日期（仅 SETTLEMENT 来源）。 */
  funds_as_of?: string | null;
  /** 资金快照/结算单写入时间（用于来源时间展示）。 */
  funds_checked_at?: string | null;
  funds_unavailable_reason?: "NO_BROKER_SNAPSHOT" | "BROKER_BALANCE_MISSING" | null;
  pnl_instances?: number;
  pnl_account_id?: number | null;
}

export interface HeartbeatEntry {
  [key: string]: unknown;
}

export interface StreamMessage {
  channel: string;
  payload: Record<string, unknown> | null;
}
