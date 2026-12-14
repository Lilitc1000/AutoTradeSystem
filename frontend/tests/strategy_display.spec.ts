/** 策略列表展示：实例聚合状态、品种/周期摘要（S-08 C10）。 */

import { describe, expect, it } from "vitest";
import type { StrategyInstance } from "../src/api/strategies";
import {
  instancesOf,
  runStateOf,
  strategySummaryText,
  summarizeInstances,
} from "../src/lib/strategy_display";

function instance(overrides: Partial<StrategyInstance>): StrategyInstance {
  return {
    instance_id: "inst-1",
    strategy_pk: 1,
    strategy_version_pk: 1,
    param_version: 1,
    account_id: null,
    execution_environment: null,
    bound_at: null,
    status: "STOPPED",
    subscriptions: [{ symbol: "rb", interval: "15m" }],
    capital_slice: "1000000",
    slice_peak: "0",
    daily_pnl: "0",
    state: {},
    last_bar_ts: null,
    last_heartbeat_at: null,
    last_error: null,
    created_at: "2026-11-01T09:00:00",
    updated_at: "2026-11-01T09:00:00",
    ...overrides,
  };
}

describe("实例聚合状态（与后端 C10 同规则）", () => {
  it("无实例/全部停止 = stopped", () => {
    expect(summarizeInstances([])).toEqual({
      total: 0,
      running: 0,
      mixed: false,
      status: "stopped",
    });
    expect(summarizeInstances(["STOPPED", "STOPPED"]).status).toBe("stopped");
  });

  it("任一活动 = running；部分活动 = mixed", () => {
    expect(summarizeInstances(["RUNNING", "STOPPED"])).toEqual({
      total: 2,
      running: 1,
      mixed: true,
      status: "running",
    });
    expect(summarizeInstances(["STARTING", "RECOVERING"]).status).toBe("running");
  });

  it("非活动非停止（FAILED）= mixed", () => {
    expect(summarizeInstances(["FAILED"]).status).toBe("mixed");
  });

  it("优先后端 instance_summary，缺失时本地兜底", () => {
    const summary = {
      total: 1,
      running: 1,
      mixed: false,
      status: "running" as const,
    };
    expect(runStateOf(summary, [])).toBe(summary);
    expect(runStateOf(undefined, [instance({ status: "RUNNING" })])).toEqual({
      total: 1,
      running: 1,
      mixed: false,
      status: "running",
    });
  });
});

describe("品种/周期摘要", () => {
  it("品种取 universe 与实例订阅并集，周期取实例订阅", () => {
    const instances = [
      instance({
        subscriptions: [
          { symbol: "rb", interval: "15m" },
          { symbol: "hc", interval: "60m" },
        ],
      }),
    ];
    expect(strategySummaryText(["rb"], instances)).toBe("2 个品种 · 2 个周期");
  });

  it("没有实例时标注周期未配置", () => {
    expect(strategySummaryText(["rb", "hc"], [])).toBe("2 个品种 · 周期未配置");
    expect(strategySummaryText([], [])).toBe("未绑定品种 · 周期未配置");
  });

  it("按 strategy_pk 过滤实例", () => {
    const list = [instance({ strategy_pk: 1 }), instance({ strategy_pk: 2 })];
    expect(instancesOf(list, 1)).toHaveLength(1);
    expect(instancesOf(list, null)).toHaveLength(0);
  });
});
