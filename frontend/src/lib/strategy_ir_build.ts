/** 策略向导草稿 → STRATEGY_PLAN v1 / Strategy IR v1。
 *
 *  职责：把「阶段链 + 条件树 + 执行周期」翻译成后端契约；不做失败抛出，
 *  无效草稿由 `validateStrategyDraft` 阻断。自定义代码策略的 PLAN 也在此构造。
 *
 *  关键约束：
 *  - 阶段链单段 = 纯触发规则；多段 = 一条规则内的线性状态机；
 *  - 规则 `timeframes` 必须精确等于条件/动作引用周期的并集，顶层评估周期等于全部规则并集；
 *  - 执行只允许 `next_open`，不生成 TTL/等待根数字段。
 */

import { cloneCondition, conditionToIr, makeGroup, type ConditionNode } from "./strategy_ir_condition";
import { makeStage, ruleTimeframes, stageActions, type StageDraft } from "./strategy_ir_stage";
import { STAGE_ACTION_LABEL, TIMEFRAME_LABEL, sortTimeframes, type IrCondition, type Timeframe } from "./strategy_ir_types";
import { intValue } from "./strategy_ir_utils";
import type { RollingUniversePolicy, StrategyUniverse } from "./rollingUniverse";

export interface StrategyPlanRule {
  id: string;
  name: string;
  summary: string;
  execution: { timeframe: string; mode: "next_open" };
}

export interface StrategyPlan {
  schema_version: number;
  source: "form_generated" | "custom_code";
  universe: StrategyUniverse;
  timeframes: { execution: string; evaluation: string[] };
  rules: StrategyPlanRule[];
}

export interface StrategyIr {
  schema_version: number;
  universe: StrategyUniverse;
  timeframes: { execution: string; evaluation: string[] };
  rules: Record<string, unknown>[];
  position_policy: Record<string, unknown>;
}

export interface StrategyBuildInput {
  ruleName: string;
  universe: string[];
  /** 品种来源：缺省/手动 = 静态品种列表；自动 = 自动跟踪 policy。 */
  universeMode?: "manual" | "auto";
  autoPolicy?: RollingUniversePolicy | null;
  trigger: string;
  context: string | null;
  execution: string;
  stages: StageDraft[];
}

export interface StrategyBuildResult {
  plan: StrategyPlan;
  ir: StrategyIr;
  ruleTimeframes: string[];
}

/** 自动跟踪 policy 浅拷贝（分组数组独立）；手动形态逐位保持原结构。 */
function _cloneAutoPolicy(policy: RollingUniversePolicy): RollingUniversePolicy {
  return { ...policy, eligibility_groups: [...policy.eligibility_groups] };
}

/** 草稿品种来源 → PLAN/IR 的 universe；自动来源不发送手动 symbols。 */
function _resolveUniverse(input: { universe: string[]; universeMode?: "manual" | "auto"; autoPolicy?: RollingUniversePolicy | null }): StrategyUniverse {
  if (input.universeMode === "auto" && input.autoPolicy) return _cloneAutoPolicy(input.autoPolicy);
  return { mode: "symbols", symbols: [...input.universe] };
}

const DEFAULT_POSITION_POLICY: Record<string, unknown> = {
  ownership: "open_rule",
  reverse: false,
  stack: false,
  adopt_external: false,
  max_open_per_symbol: 1,
};

function _planSummary(input: StrategyBuildInput): string {
  const chain = input.stages.map((stage) => stage.name).join(" → ");
  return `${chain}；${input.trigger} 评估，${input.execution} 下一根开盘执行`;
}

function _andConditions(a: ConditionNode, b: ConditionNode): ConditionNode {
  return makeGroup("AND", [cloneCondition(a), cloneCondition(b)]);
}

/** 单阶段：纯触发规则（无状态机）。 */
function _singleStageRule(stage: StageDraft, trigger: string, timeframes: string[]): Record<string, unknown> {
  const conditions = conditionToIr(stage.condition);
  return {
    id: "main",
    enabled: true,
    symbols: null,
    timeframes,
    evaluate_on: [trigger],
    conditions: conditions ?? { op: "AND", args: [] },
    actions: stageActions(stage, trigger),
    execution: { mode: "next_open" },
    cooldown: {
      after_open_bars: Math.max(0, intValue(stage.cooldown, 0)),
      after_close_bars: 0,
      scope: "entry",
    },
    params: {},
  };
}

function _positionFlatCondition(): IrCondition {
  return {
    op: "CMP",
    left: { kind: "POSITION", field: "quantity", symbol: "self" },
    cmp: "LTE",
    right: { kind: "CONST", value: "0" },
  };
}

/** 多阶段：一条规则内的线性状态机（FLAT → stage_2 → … → FLAT）。 */
function _multiStageRule(stages: StageDraft[], trigger: string, timeframes: string[]): Record<string, unknown> {
  const states: Record<string, unknown> = {};
  const first = stages[0];
  const second = stages[1];

  // 阶段 1 是观察/FLAT：阶段 2 的进入条件 = 阶段 1 条件 AND 阶段 2 条件。
  const entryCondition = _andConditions(first.condition, second.condition);
  states.FLAT = {
    on: [
      {
        to: "stage_2",
        when: conditionToIr(entryCondition),
        actions: stageActions(second, trigger),
      },
    ],
  };
  for (let index = 1; index < stages.length - 1; index += 1) {
    const next = stages[index + 1];
    states[`stage_${index + 1}`] = {
      on: [
        {
          to: `stage_${index + 2}`,
          when: conditionToIr(next.condition),
          actions: stageActions(next, trigger),
        },
      ],
    };
  }
  const lastIndex = stages.length - 1;
  states[`stage_${lastIndex + 1}`] = {
    on: [
      {
        to: "FLAT",
        when: _positionFlatCondition(),
        actions: [{ type: "SET_PHASE", value: first.name }],
      },
    ],
  };

  return {
    id: "main",
    enabled: true,
    symbols: null,
    timeframes,
    evaluate_on: [trigger],
    conditions: conditionToIr(first.condition) ?? { op: "AND", args: [] },
    state_machine: { initial: "FLAT", states },
    actions: [],
    execution: { mode: "next_open" },
    cooldown: {
      after_open_bars: Math.max(0, ...stages.map((stage) => intValue(stage.cooldown, 0))),
      after_close_bars: 0,
      scope: "entry",
    },
    params: {},
  };
}

/** 向导草稿 → PLAN + IR（不做失败抛出；无效草稿由 validateStrategyDraft 阻断）。 */
export function buildStrategyDraft(input: StrategyBuildInput): StrategyBuildResult {
  const timeframes = ruleTimeframes(input.stages, input.trigger);
  const rule =
    input.stages.length <= 1
      ? _singleStageRule(input.stages[0] ?? makeStage("交易", "WATCH", makeGroup()), input.trigger, timeframes)
      : _multiStageRule(input.stages, input.trigger, timeframes);
  const plan: StrategyPlan = {
    schema_version: 1,
    source: "form_generated",
    universe: _resolveUniverse(input),
    timeframes: { execution: input.execution, evaluation: timeframes },
    rules: [
      {
        id: "main",
        name: input.ruleName,
        summary: _planSummary(input),
        execution: { timeframe: input.execution, mode: "next_open" },
      },
    ],
  };
  const ir: StrategyIr = {
    schema_version: 1,
    universe: _resolveUniverse(input),
    timeframes: { execution: input.execution, evaluation: timeframes },
    rules: [rule],
    position_policy: { ...DEFAULT_POSITION_POLICY },
  };
  return { plan, ir, ruleTimeframes: timeframes };
}

/** 可读链路（向导 Step 3 / 详情兜底）：阶段 1 → 阶段 2 → … → 执行周期下一根开盘。 */
export function strategyChain(input: StrategyBuildInput): string[] {
  const stages = input.stages.map((stage) => `${stage.name}（${STAGE_ACTION_LABEL[stage.action]}）`);
  return [...stages, `${TIMEFRAME_LABEL[input.execution as Timeframe] ?? input.execution} 下一根开盘执行`];
}

/* ---------------- 自定义代码 PLAN ---------------- */

export interface CustomPlanRuleDraft {
  id: string;
  name: string;
  summary: string;
  /** 代码入口类名；与 PLAN 规则 id 一一对应。 */
  entrypoint: string;
}

export interface CustomDraftInput {
  universe: string[];
  universeMode?: "manual" | "auto";
  autoPolicy?: RollingUniversePolicy | null;
  execution: string;
  evaluation: string[];
  rules: CustomPlanRuleDraft[];
}

export function makeCustomRule(index: number): CustomPlanRuleDraft {
  return {
    id: `rule_${index + 1}`,
    name: `规则 ${index + 1}`,
    summary: "说明该规则的信号与执行逻辑",
    entrypoint: `Rule${index + 1}`,
  };
}

export function buildCustomPlan(input: CustomDraftInput): StrategyPlan {
  return {
    schema_version: 1,
    source: "custom_code",
    universe: _resolveUniverse(input),
    timeframes: { execution: input.execution, evaluation: sortTimeframes(input.evaluation) },
    rules: input.rules.map((rule) => ({
      id: rule.id.trim(),
      name: rule.name.trim(),
      summary: rule.summary.trim(),
      execution: { timeframe: input.execution, mode: "next_open" },
    })),
  };
}

export function buildEntrypoints(rules: CustomPlanRuleDraft[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const rule of rules) out[rule.id.trim()] = rule.entrypoint.trim();
  return out;
}
