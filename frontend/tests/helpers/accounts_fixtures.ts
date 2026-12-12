/** 交易账号单测共享 fixture（账号页 owner 作用域/对账卡）。 */

import type { TradeAccountView } from "../../src/api/accounts";

export function tradeAccountFixture(overrides: Partial<TradeAccountView>): TradeAccountView {
  return {
    id: 1,
    owner_id: 1,
    name: "我的账号",
    broker_id: "9999",
    environment: "SIM",
    effective_environment: "SIM",
    environment_warning: null,
    ctp_session_profile: "STANDARD",
    user_id: "user1",
    app_id: "simnow_client_test",
    md_front: "tcp://md",
    trade_front: "tcp://trade",
    is_active: false,
    runtime_state: "IDLE",
    retained_reasons: [],
    runtime_state_available: true,
    has_auth_code: true,
    last_test_ok: null,
    last_test_at: null,
    last_test_msg: null,
    created_at: "2026-11-14T00:00:00",
    ...overrides,
  };
}
