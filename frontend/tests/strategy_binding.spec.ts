/** 策略实例绑定账号展示（B-016）：历史 mode 忽略，展示绑定账号/环境或未绑定。 */

import { describe, expect, it } from "vitest";
import { boundAccountDisplay } from "../src/lib/strategyBinding";
import type { TradeAccountView } from "../src/api/accounts";

function account(overrides: Partial<TradeAccountView>): TradeAccountView {
  return {
    id: 1,
    name: "SimNow 主账号",
    broker_id: "9999",
    environment: "SIM",
    effective_environment: "SIM",
    environment_warning: null,
    user_id: "u1",
    app_id: "app",
    md_front: "tcp://md",
    trade_front: "tcp://trade",
    is_active: true,
    runtime_state: "ACTIVE",
    has_auth_code: true,
    last_test_ok: null,
    last_test_at: null,
    last_test_msg: null,
    created_at: "2026-11-01T09:00:00",
    ...overrides,
  };
}

describe("策略实例绑定账号展示", () => {
  it("从未启动/历史实例显示未绑定", () => {
    const display = boundAccountDisplay(
      { account_id: null, execution_environment: null },
      [account({})],
    );
    expect(display.bound).toBe(false);
    expect(display.label).toBe("未绑定");
    expect(display.environment).toBeNull();
    expect(display.tagType).toBe("default");
  });

  it("展示账号名与环境快照（SIM=仿真/绿，LIVE=实盘/红）", () => {
    const accounts = [account({ id: 7, name: "仿真 A" })];
    const sim = boundAccountDisplay(
      { account_id: 7, execution_environment: "SIM" },
      accounts,
    );
    expect(sim).toMatchObject({
      bound: true,
      label: "仿真 A",
      environment: "SIM",
      environmentLabel: "仿真",
      tagType: "success",
    });

    const live = boundAccountDisplay(
      { account_id: 7, execution_environment: "LIVE" },
      accounts,
    );
    expect(live.environmentLabel).toBe("实盘");
    expect(live.tagType).toBe("error");
  });

  it("账号不可见时按 id 兜底；环境快照缺失时用账号 effective_environment", () => {
    const missing = boundAccountDisplay(
      { account_id: 318, execution_environment: null },
      [],
    );
    expect(missing.label).toBe("账号 #318");
    expect(missing.environment).toBeNull();

    const fallback = boundAccountDisplay(
      { account_id: 9, execution_environment: null },
      [account({ id: 9, name: "实盘 B", environment: "UNKNOWN", effective_environment: "LIVE" })],
    );
    expect(fallback.label).toBe("实盘 B");
    expect(fallback.environment).toBe("LIVE");
    expect(fallback.environmentLabel).toBe("实盘");
  });
});
