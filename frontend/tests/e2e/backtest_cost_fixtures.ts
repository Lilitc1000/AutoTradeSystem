/** 回测成本披露 fixture：backtest_cost 与 cost_profiles_screenshots 共用。
 *
 *  两份 spec 原本各抄一份 `NEW_COST`/`NEW_TRADES`（截图 spec 叫 BACKTEST_COST/
 *  BACKTEST_TRADES）；这里只合并完全一致的响应体，run_id、断言与路由分支仍留在各 spec。
 */

export interface CostPayload {
  snapshot_hash: string;
  profile_versions: { symbol: string; version: number; effective_from: string; source: string }[];
  commission_mode: string | null;
  broker_per_lot_fee: string | null;
  commission_total: string | null;
  slippage_mode: string | null;
  slippage_total: string | null;
  roll_cost: string | null;
  margin_peak: string | null;
  margin_peak_utilization_pct: string | null;
  margin_insufficient_rejects: number | null;
  comparable: boolean;
}

export interface TradePayload {
  symbol: string;
  contract: string;
  direction: string;
  offset: string;
  quantity: string;
  price: string;
  commission: string;
  pnl: string | null;
  ts: string;
  slippage_cost?: string | null;
  fee_detail?: Record<string, unknown> | null;
}

export const costPayloadFixture: CostPayload = {
  snapshot_hash: "hash-abc",
  profile_versions: [
    { symbol: "rb", version: 3, effective_from: "2026-10-01", source: "BROKER_SETTLEMENT" },
    { symbol: "cu", version: 2, effective_from: "2026-09-01", source: "EXCHANGE_DEFAULT" },
  ],
  commission_mode: "PER_LOT_PLUS_NOTIONAL",
  broker_per_lot_fee: "0.01",
  commission_total: "12345.60",
  slippage_mode: "NONE",
  slippage_total: "0",
  roll_cost: "240.00",
  margin_peak: "180000.00",
  margin_peak_utilization_pct: "62.5",
  margin_insufficient_rejects: 2,
  comparable: false,
};

export const costTradesFixture: TradePayload[] = [
  {
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "2",
    price: "3800",
    commission: "12.34",
    pnl: null,
    ts: "2026-10-10T09:05:00+08:00",
    slippage_cost: "5.00",
    fee_detail: {
      commission_mode: "PER_LOT_PLUS_NOTIONAL",
      exchange_fee: "10.00",
      broker_per_lot_fee: "0.01",
      broker_rate: "0.0001",
      close_bucket: null,
      min_commission_per_order: "5.00",
      min_applied: false,
    },
  },
  {
    symbol: "rb",
    contract: "rb2701",
    direction: "SHORT",
    offset: "CLOSE_TODAY",
    quantity: "2",
    price: "3812",
    commission: "15.00",
    pnl: "24.00",
    ts: "2026-10-10T10:15:00+08:00",
    slippage_cost: "0.00",
    fee_detail: {
      commission_mode: "PER_LOT_PLUS_NOTIONAL",
      exchange_fee: "8.00",
      broker_per_lot_fee: "0.01",
      broker_rate: "0.0001",
      close_bucket: "TODAY",
      min_commission_per_order: "5.00",
      min_applied: true,
    },
  },
  {
    // 旧任务/未记录：无 fee_detail、无 slippage_cost，必须显示“不适用”且不可展开。
    symbol: "cu",
    contract: "cu2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "1",
    price: "72000",
    commission: "3.00",
    pnl: null,
    ts: "2026-10-11T09:05:00+08:00",
    slippage_cost: null,
    fee_detail: null,
  },
];
