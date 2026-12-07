/** 策略详情展示辅助：IR 文案、标签色、实例摘要、归属与时间格式。 */

import { describe, expect, it } from "vitest";
import type { StrategyInstance } from "../src/api/strategies";
import {
  actionLabels,
  dryRunErrorScope,
  fmtTime,
  frozenRiskText,
  irActions,
  irConditions,
  irCooldown,
  irEvaluateOn,
  irExecution,
  irRuleOf,
  irRulesOf,
  irTimeframes,
  kindLabel,
  ownerText,
  runTagType,
  statusType,
  subscriptionsText,
} from "../src/features/strategy/lib/detail_display";

const DISPLAY_RULE = {
  id: "main",
  timeframes: ["15m", "1m"],
  evaluate_on: ["15m"],
  conditions: {
    op: "CMP",
    left: { kind: "BAR_FIELD", field: "close", tf: "15m" },
    cmp: "GT",
    right: { kind: "CONST", value: "0" },
  },
  actions: [{ type: "OPEN", direction: "LONG", lots: "risk" }],
  execution: { mode: "next_open" },
  cooldown: { after_open_bars: 2, after_close_bars: 0, scope: "entry" },
};

function displayInstance(overrides: Partial<StrategyInstance> = {}): StrategyInstance {
  return {
    instance_id: "inst-1",
    strategy_pk: 1,
    strategy_version_pk: 1,
    param_version: 1,
    account_id: null,
    execution_environment: null,
    bound_at: null,
    status: "STOPPED",
    subscriptions: [
      { symbol: "rb", interval: "15m" },
      { symbol: "i", interval: "1m" },
    ],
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

describe("IR 展示", () => {
  it("从 detail.ir 过滤对象规则并按 id 查找", () => {
    const rules = irRulesOf({ ir: { rules: [DISPLAY_RULE, null, "x"] } });
    expect(rules).toEqual([DISPLAY_RULE]);
    expect(irRuleOf(rules, "main")).toBe(DISPLAY_RULE);
    expect(irRuleOf(rules, "missing")).toBeNull();
  });

  it("条件/动作/周期/执行/冷却与拆分前一致", () => {
    expect(irActions(DISPLAY_RULE as Record<string, unknown>)[0].text).toContain("开多");
    expect(irConditions(DISPLAY_RULE as Record<string, unknown>)).toContain("大于");
    expect(irTimeframes(DISPLAY_RULE as Record<string, unknown>)).toBe("15m / 1m");
    expect(irEvaluateOn(DISPLAY_RULE as Record<string, unknown>)).toBe("15m");
    expect(irExecution(DISPLAY_RULE as Record<string, unknown>)).toBe("下一根开盘执行（next_open）");
    expect(irCooldown(DISPLAY_RULE as Record<string, unknown>)).toContain("2");
    expect(actionLabels(["OPEN"], DISPLAY_RULE as Record<string, unknown>)).toContain("开多");
    expect(actionLabels([], null)).toBe("—");
  });

  it("缺失 IR 时安全降级为 —", () => {
    expect(irActions(null)).toEqual([]);
    expect(irConditions(null)).toBe("—");
    expect(irTimeframes(null)).toBe("—");
    expect(irEvaluateOn(null)).toBe("—");
    expect(irExecution(null)).toBe("—");
  });
});

describe("标签与摘要", () => {
  it("策略类型/实例状态/运行状态映射", () => {
    expect(kindLabel("IR")).toBe("IR 规则");
    expect(kindLabel("CODE")).toBe("自定义代码");
    expect(kindLabel(undefined)).toBe("历史策略");
    expect(statusType("RUNNING")).toBe("success");
    expect(statusType("STARTING")).toBe("warning");
    expect(statusType("FAILED")).toBe("error");
    expect(statusType("STOPPED")).toBe("default");
    expect(statusType("OTHER")).toBe("info");
    expect(runTagType("running")).toBe("success");
    expect(runTagType("mixed")).toBe("warning");
    expect(runTagType("stopped")).toBe("default");
  });

  it("订阅与冻结风控文案", () => {
    expect(subscriptionsText(displayInstance())).toBe("rb@15m / i@1m");
    expect(frozenRiskText(displayInstance())).toBe("风控未冻结");
    expect(
      frozenRiskText(
        displayInstance({
          risk_limits: { max_symbol_margin_pct: "0.3", max_total_margin_pct: null },
        }),
      ),
    ).toBe("风控 30% / 关闭");
  });

  it("dry-run 错误定位只拼 symbol/rule", () => {
    expect(
      dryRunErrorScope({ layer: "static", code: "X", message: "x", symbol: "rb", rule_id: "main" }),
    ).toBe("rb · main");
    expect(dryRunErrorScope({ layer: "static", code: "X", message: "x" })).toBe("");
  });
});

describe("归属与时间", () => {
  it("本人优先、admin 看他人显示 username、无归属按管理员/普通区分", () => {
    expect(ownerText({ owner_id: 7, owner_username: "alice" }, { selfId: 7, isAdmin: false })).toBe(
      "我的策略",
    );
    expect(ownerText({ owner_id: 8, owner_username: "bob" }, { selfId: 7, isAdmin: true })).toBe(
      "bob",
    );
    expect(ownerText({ owner_id: null }, { selfId: 7, isAdmin: true })).toBe("");
    expect(ownerText({ owner_id: null }, { selfId: 7, isAdmin: false })).toBe("我的策略");
    expect(ownerText({ owner_id: 9 }, { selfId: 7, isAdmin: true })).toBe("其他用户");
    expect(ownerText(null, { selfId: 7, isAdmin: true })).toBe("");
  });

  it("fmtTime 输出 MM-DD HH:mm:ss，缺失/非法原样兜底", () => {
    expect(fmtTime(null)).toBe("-");
    expect(fmtTime("not-a-date")).toBe("not-a-date");
    expect(fmtTime("2026-11-15T09:05:07")).toBe("11-15 09:05:07");
  });
});
