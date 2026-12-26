/** 自动跟踪实例名单测试共用夹具（两种测试文件共用一份，避免重复大块样例）。 */

import type { InstanceUniverseResponse } from "../../src/api/strategies";
import { DEFAULT_ROLLING_POLICY, type RollingUniversePolicy } from "../../src/lib/rollingUniverse";

export function ruUniverseFixture(policy: RollingUniversePolicy = DEFAULT_ROLLING_POLICY): InstanceUniverseResponse {
  return {
    instance_id: "inst-auto",
    universe_mode: "auto_turnover",
    policy,
    policy_hash: "b".repeat(64),
    active: ["rb", "i"],
    exit_only: ["j"],
    staged: ["hc"],
    entry_blocked: false,
    entry_blocked_reason: null,
    current: {
      id: 7,
      status: "APPLIED",
      effective_trading_day: "2026-12-29",
      as_of_trading_day: "2026-12-25",
      applied_at: "2026-12-26T14:02:11",
      applied_active: ["rb", "i"],
      applied_exit_only: ["j"],
      exit_only_reasons: { j: "UNIVERSE_REMOVED" },
      members: [
        { symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" },
        { symbol: "i", name: "铁矿石", group: "GATE_100K", avg_turnover_yuan: "123456000000" },
      ],
    },
    pending: {
      id: 8,
      status: "PENDING",
      effective_trading_day: "2026-12-30",
      as_of_trading_day: "2026-12-26",
      entered: ["hc"],
      removed: ["j"],
      target_members: ["rb", "i", "hc"],
      members: [
        { symbol: "hc", name: "热轧卷板", group: "RETAIL", avg_turnover_yuan: "30000000000" },
        { symbol: "j", name: "焦炭", group: "GATE_100K", avg_turnover_yuan: "20000000000" },
      ],
    },
    released: [{ symbol: "ap", removed_effective_day: "2026-12-29", released_at: "2026-12-30T14:52:00" }],
    subscriptions: [],
  };
}
