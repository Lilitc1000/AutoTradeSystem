/** B8-D 策略 IR 草稿纯函数：预设 → PLAN/IR、条件树文本、校验与 PLAN 一致性。 */

import { describe, expect, it } from "vitest";
import {
  buildCustomPlan,
  buildEntrypoints,
  buildStrategyDraft,
  conditionDepth,
  conditionLeafCount,
  conditionText,
  ensureGroupRoot,
  irConditionText,
  irActionLabels,
  irActionText,
  irRuleActions,
  normalizeStageActions,
  operandToIr,
  retargetConditionTf,
  irStateTransitions,
  makeBarOperand,
  makeCmp,
  makeGroup,
  makeIndicatorOperand,
  makeStage,
  presetStages,
  validateCustomDraft,
  validateStrategyDraft,
  type CustomDraftInput,
  type StrategyBuildInput,
} from "../src/lib/strategy_ir";

function singleInput(overrides: Partial<StrategyBuildInput> = {}): StrategyBuildInput {
  return {
    ruleName: "主规则",
    universe: ["rb", "i"],
    trigger: "15m",
    context: null,
    execution: "1m",
    stages: presetStages("single", "15m", null),
    ...overrides,
  };
}

describe("预设阶段链", () => {
  it("单周期 1 段、方向+触发 1 段、多阶段 3 段", () => {
    expect(presetStages("single", "15m", null)).toHaveLength(1);
    expect(presetStages("direction", "15m", "60m")).toHaveLength(1);
    const multi = presetStages("multi", "15m", null);
    expect(multi).toHaveLength(3);
    expect(multi.map((stage) => stage.name)).toEqual(["观察", "建仓", "离场"]);
    expect(multi[0].action).toBe("WATCH");
    expect(multi[2].action).toBe("CLOSE_LONG");
  });
});

describe("PLAN / IR 构造", () => {
  it("单周期：规则周期并集 = 评估周期，执行 next_open", () => {
    const { plan, ir, ruleTimeframes } = buildStrategyDraft(singleInput());
    expect(ruleTimeframes).toEqual(["15m"]);
    expect(plan.timeframes).toEqual({ execution: "1m", evaluation: ["15m"] });
    expect(plan.rules).toHaveLength(1);
    expect(plan.rules[0]).toMatchObject({
      id: "main",
      name: "主规则",
      execution: { timeframe: "1m", mode: "next_open" },
    });
    expect(ir.universe).toEqual({ mode: "symbols", symbols: ["rb", "i"] });
    expect(ir.position_policy).toMatchObject({ ownership: "open_rule", max_open_per_symbol: 1 });
    const rule = ir.rules[0] as Record<string, unknown>;
    expect(rule.evaluate_on).toEqual(["15m"]);
    expect(rule.execution).toEqual({ mode: "next_open" });
    expect(rule.state_machine).toBeUndefined();
    expect(rule.conditions).toMatchObject({ op: "CMP", cmp: "CROSS_OVER" });
  });

  it("方向+触发：两个周期进入规则并集与评估周期", () => {
    const build = buildStrategyDraft(
      singleInput({ stages: presetStages("direction", "15m", "60m") }),
    );
    expect(build.ruleTimeframes).toEqual(["15m", "60m"]);
    expect(build.plan.timeframes.evaluation).toEqual(["15m", "60m"]);
  });

  it("多阶段：一条规则内的线性状态机，末状态回到 FLAT", () => {
    const build = buildStrategyDraft(
      singleInput({ stages: presetStages("multi", "15m", null) }),
    );
    const rule = build.ir.rules[0] as Record<string, unknown>;
    const machine = rule.state_machine as { initial: string; states: Record<string, unknown> };
    expect(machine.initial).toBe("FLAT");
    expect(Object.keys(machine.states)).toEqual(["FLAT", "stage_2", "stage_3"]);
    expect(irStateTransitions(rule).some((row) => row.state === "stage_3" && row.to === "FLAT")).toBe(true);
    const flatTransitions = (machine.states.FLAT as { on: { to: string; actions?: { type: string }[] }[] }).on;
    expect(flatTransitions[0].to).toBe("stage_2");
    expect(flatTransitions[0].actions?.some((action) => action.type === "OPEN")).toBe(true);
    expect(rule.actions).toEqual([]);
  });
});

describe("条件树", () => {
  it("AND/NOT 自然语言预览反映嵌套", () => {
    const negative = makeCmp(makeBarOperand("15m", "volume"), "LT", {
      ...makeBarOperand("15m"),
      kind: "CONST",
      value: "10000",
    });
    negative.negate = true;
    const node = makeGroup("AND", [
      makeCmp(makeBarOperand("15m", "close"), "GT", makeIndicatorOperand("15m", "sma")),
      negative,
    ]);
    expect(conditionText(node)).toBe("满足全部：收盘价 大于 MA20；非（成交量 小于 10000）");
    expect(conditionLeafCount(node)).toBe(2);
    expect(conditionDepth(node)).toBe(3);
  });

  it("后端 IR 条件 → 只读中文；状态机表格不画布", () => {
    const irCondition = {
      op: "AND",
      args: [
        { op: "CMP", left: { kind: "BAR_FIELD", field: "close" }, cmp: "GT", right: { kind: "INDICATOR", name: "ema", params: { period: 20 } } },
        { op: "NOT", arg: { op: "CMP", left: { kind: "POSITION", field: "quantity" }, cmp: "GT", right: { kind: "CONST", value: "0" } } },
      ],
    };
    expect(irConditionText(irCondition)).toBe("满足全部：收盘价 大于 EMA20；非（持仓数量 大于 0）");
    const rows = irStateTransitions({
      state_machine: {
        initial: "FLAT",
        states: {
          FLAT: { on: [{ to: "stage_2", when: irCondition, actions: [{ type: "SET_PHASE", value: "观察" }] }] },
        },
      },
    });
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ state: "FLAT", to: "stage_2" });
    expect(rows[0].actions[0].text).toBe("阶段设为「观察」");
  });
});

describe("动作文案（规则卡与状态机表格同源）", () => {
  it("lots 缺失不输出 undefined；risk/正整数按中文映射", () => {
    expect(irActionText({ type: "OPEN" }).text).toBe("开多");
    expect(irActionText({ type: "OPEN", direction: "SHORT" }).text).toBe("开空");
    expect(irActionText({ type: "OPEN", lots: "risk" }).text).toBe("开多（按风险）");
    expect(irActionText({ type: "OPEN", lots: 2 }).text).toBe("开多（2 手）");
    expect(irActionText({ type: "OPEN", lots: 0 }).text).toBe("开多");
  });

  it("摘要动作类型从完整 IR 回填 lots，与状态机表格文案一致", () => {
    const rule = {
      actions: [
        { type: "OPEN", direction: "LONG", lots: "risk" },
        { type: "SET_PHASE", value: "建仓" },
      ],
      state_machine: {
        states: {
          FLAT: { on: [{ to: "IN_POSITION", actions: [{ type: "CLOSE", scope: "rule" }] }] },
        },
      },
    };
    // 摘要只给类型；OPEN 必须回到 IR 取 lots=risk，而不是渲染 undefined。
    expect(irActionLabels(rule, ["OPEN", "SET_PHASE"])).toEqual([
      "开多（按风险）",
      "阶段设为「建仓」",
    ]);
    expect(irActionLabels(rule, ["CLOSE"])).toEqual(["平仓（本规则）"]);
    // 完整动作缺失时安全降级（CODE/LEGACY 摘要路径）。
    expect(irActionLabels(null, ["OPEN"])).toEqual(["开多"]);
    // 只收集动作本身（顶层 2 + 转移 1），不得把 state.on 的转移对象算作动作。
    expect(irRuleActions(rule).map((action) => action.type)).toEqual([
      "OPEN",
      "SET_PHASE",
      "CLOSE",
    ]);
  });

  it("状态机转移里的 OPEN 带 lots：规则卡文案与状态机表格一致", () => {
    const rule = {
      state_machine: {
        states: {
          FLAT: {
            on: [
              {
                to: "IN_POSITION",
                actions: [{ type: "OPEN", direction: "SHORT", lots: 2 }],
              },
            ],
          },
          IN_POSITION: {
            on: [{ to: "FLAT", actions: [{ type: "CLOSE", scope: "rule" }] }],
          },
        },
      },
    };
    // 转移对象（to/when/actions）不是动作；只有转移的 actions 被收集。
    expect(irRuleActions(rule)).toEqual([
      { type: "OPEN", direction: "SHORT", lots: 2 },
      { type: "CLOSE", scope: "rule" },
    ]);
    // 摘要动作类型回填状态机动作的 lots，文案与状态机表格逐条一致。
    expect(irActionLabels(rule, ["OPEN", "CLOSE"])).toEqual(["开空（2 手）", "平仓（本规则）"]);
    const rows = irStateTransitions(rule);
    expect(rows[0].actions.map((action) => action.text)).toEqual(["开空（2 手）"]);
    expect(rows[1].actions.map((action) => action.text)).toEqual(["平仓（本规则）"]);
    expect(rows.map((row) => row.actions.map((action) => action.text))).toEqual([
      irActionLabels(rule, ["OPEN"]),
      irActionLabels(rule, ["CLOSE"]),
    ]);
  });
});

describe("B8 UI 修复的纯函数", () => {
  it("根 CMP 统一包成 AND 组，语义不变", () => {
    const cmp = makeCmp(
      makeBarOperand("15m", "close"),
      "GT",
      makeIndicatorOperand("15m", "sma"),
    );
    const root = ensureGroupRoot(cmp);
    expect(root.kind).toBe("group");
    expect(root.op).toBe("AND");
    expect(root.children).toHaveLength(1);
    expect(conditionText(root)).toBe(conditionText(cmp));
  });

  it("context/trigger 变更只改引用旧周期的操作数", () => {
    const node = makeGroup("AND", [
      makeCmp(makeBarOperand("60m"), "GT", makeIndicatorOperand("60m", "ema")),
      makeCmp(makeBarOperand("15m"), "GT", makeIndicatorOperand("15m", "sma")),
    ]);
    const retargeted = retargetConditionTf(node, "15m", "30m");
    expect(retargeted.children[0].left.tf).toBe("60m");
    expect(retargeted.children[1].left.tf).toBe("30m");
    expect(retargeted.children[1].right.tf).toBe("30m");
    expect(retargetConditionTf(node, "15m", "15m")).toBe(node);
  });

  it("阶段动作按位置校正：首段观察、中间不平仓、末段不开仓", () => {
    const stages = [
      makeStage("A", "OPEN_LONG", makeGroup("AND", [makeCmp()])),
      makeStage("B", "CLOSE_LONG", makeGroup("AND", [makeCmp()])),
      makeStage("C", "OPEN_SHORT", makeGroup("AND", [makeCmp()])),
    ];
    const normalized = normalizeStageActions(stages, true);
    expect(normalized.map((stage) => stage.action)).toEqual(["WATCH", "WATCH", "CLOSE_SHORT"]);
    const single = normalizeStageActions(
      [makeStage("A", "CLOSE_LONG", makeGroup("AND", [makeCmp()]))],
      false,
    );
    expect(single[0].action).toBe("OPEN_LONG");
  });

  it("指标参数缺失时 IR 用默认值，和 MA20 预览一致", () => {
    const operand = { ...makeIndicatorOperand("15m", "sma"), params: {} };
    expect(operandToIr(operand)).toMatchObject({
      kind: "INDICATOR",
      name: "sma",
      params: { period: 20 },
    });
  });
});

describe("向导校验", () => {
  it("空条件组 / 重复阶段名 / 执行周期过大都阻断", () => {
    const empty = makeStage("建仓", "OPEN_LONG", makeGroup("AND"));
    const issues = validateStrategyDraft(singleInput({ stages: [empty] }), "测试策略");
    expect(issues.some((issue) => issue.message.includes("条件组不能为空"))).toBe(true);

    const duplicate = validateStrategyDraft(
      singleInput({
        stages: [
          makeStage("同名", "WATCH", presetStages("single", "15m", null)[0].condition),
          makeStage("同名", "OPEN_LONG", presetStages("single", "15m", null)[0].condition),
        ],
      }),
      "测试策略",
    );
    expect(duplicate.some((issue) => issue.message.includes("重复"))).toBe(true);

    const tooSlow = validateStrategyDraft(
      singleInput({ trigger: "5m", execution: "15m" }),
      "测试策略",
    );
    expect(tooSlow.some((issue) => issue.message.includes("执行周期不能大于最短评估周期"))).toBe(true);
  });

  it("多阶段：第 1 段必须观察、中间不平仓、末段不开仓", () => {
    const condition = presetStages("single", "15m", null)[0].condition;
    const issues = validateStrategyDraft(
      singleInput({
        stages: [
          makeStage("观察", "OPEN_LONG", condition),
          makeStage("建仓", "CLOSE_LONG", condition),
          makeStage("离场", "OPEN_LONG", condition),
        ],
      }),
      "测试策略",
    );
    expect(issues.some((issue) => issue.message.includes("第 1 个阶段必须为观察"))).toBe(true);
    expect(issues.some((issue) => issue.message.includes("中间阶段，不能平仓"))).toBe(true);
    expect(issues.some((issue) => issue.message.includes("末阶段") && issue.message.includes("不能开仓"))).toBe(true);
  });

  it("自定义 PLAN：规则 id 非法/重复/入口缺失都阻断", () => {
    const input: CustomDraftInput = {
      universe: ["rb"],
      execution: "1m",
      evaluation: ["15m"],
      rules: [
        { id: "Trend", name: "趋势", summary: "说明", entrypoint: "Trend" },
        { id: "Trend", name: "重复", summary: "说明", entrypoint: "Trend2" },
      ],
    };
    const issues = validateCustomDraft(input, "自定义策略");
    expect(issues.some((issue) => issue.message.includes("规则 id 需以小写字母开头"))).toBe(true);
    expect(issues.some((issue) => issue.message.includes("重复"))).toBe(true);

    const missingEntry = validateCustomDraft(
      { ...input, rules: [{ id: "trend", name: "趋势", summary: "说明", entrypoint: "" }] },
      "自定义策略",
    );
    expect(missingEntry.some((issue) => issue.message.includes("代码入口类名"))).toBe(true);
  });

  it("自定义 PLAN 与 entrypoints 一一对应", () => {
    const plan = buildCustomPlan({
      universe: ["rb"],
      execution: "3m",
      evaluation: ["15m", "3m"],
      rules: [{ id: "trend", name: "趋势", summary: "说明", entrypoint: "TrendRule" }],
    });
    expect(plan.source).toBe("custom_code");
    expect(plan.timeframes).toEqual({ execution: "3m", evaluation: ["3m", "15m"] });
    expect(buildEntrypoints([{ id: "trend", name: "趋势", summary: "说明", entrypoint: "TrendRule" }])).toEqual({
      trend: "TrendRule",
    });
  });
});


