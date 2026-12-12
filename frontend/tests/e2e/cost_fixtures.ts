/** 成本配置 fixture：cost_profiles 与 cost_profiles_screenshots 共用同一版本默认值。
 *
 *  两 spec 的 INSTRUMENTS/列表形态不同（截图只看三品种），因此只合并字段完全一致的
 *  `CostProfileVersionView` 默认对象，调用方仍各自覆盖 version/费率/来源。
 */

import type { CostProfileVersionView } from "../../src/api/cost_profiles";

export function costVersionFixture(
  overrides: Partial<CostProfileVersionView> = {},
): CostProfileVersionView {
  return {
    symbol: "rb",
    effective_from: "2026-01-01",
    exchange: "SHFE",
    commission_mode: "BY_NOTIONAL",
    open_per_lot: "0",
    open_rate: "0.0001",
    close_per_lot: "0",
    close_rate: "0.0001",
    close_today_per_lot: null,
    close_today_rate: null,
    close_yesterday_per_lot: null,
    close_yesterday_rate: null,
    broker_per_lot_fee: "0.01",
    broker_rate: "0",
    min_commission_per_order: "0",
    margin_exchange_rate: "0.12",
    margin_broker_rate: null,
    margin_holiday_rate: null,
    margin_holiday_multiplier: "1",
    slippage_mode: "NONE",
    slippage_value: "0",
    source: "EXCHANGE_DEFAULT",
    version: 1,
    note: "交易所基准，待按结算单校准。",
    created_by: "seed",
    created_at: "2026-01-01T09:00:00",
    ...overrides,
  };
}
