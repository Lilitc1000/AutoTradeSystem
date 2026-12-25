/** 策略向导与自定义代码表单的前端可判定校验。
 *
 *  职责：返回全部可定位问题（步骤 + 字段 + 中文文案），不只第一条；语义校验
 *  （三值逻辑、状态机求值、数据覆盖）一律以后端 /plan/validate、/ir/validate 为准。
 *
 *  关键约束：
 *  - 执行周期只能 1m/3m/5m/15m，且不能大于最短评估周期；
 *  - 多阶段至少 3 段，第 1 段必须观察、中间段不能平仓、末段不能开仓；
 *  - 阶段名、规则 id 的重复与格式在提交前阻断，未知字段不伪造。
 */

import { conditionDepth, conditionLeafCount, firstEmptyGroup } from "./strategy_ir_condition";
import type { CustomDraftInput } from "./strategy_ir_build";
import { ruleTimeframes, stageHasExitAction, stageHasOpenAction } from "./strategy_ir_stage";
import type { StageDraft } from "./strategy_ir_stage";
import { MAX_CONDITION_LEAVES, MAX_STAGES, TIMEFRAME_MINUTES, isExecutionTimeframe, isTimeframe, type Timeframe } from "./strategy_ir_types";
import type { StrategyBuildInput } from "./strategy_ir_build";

const MAX_CONDITION_DEPTH = 4; // 根组 + 3 层子组（含 NOT 包裹）
const MIN_MULTI_STAGES = 3;
const RULE_ID_RE = /^[a-z][a-z0-9_]{1,63}$/;

export interface DraftIssue {
  /** 1 类型与品种 / 2 规则与阶段 / 3 参数与确认。 */
  step: 1 | 2 | 3;
  message: string;
  /** 就近字段定位（UI 用，不提交后端）。 */
  field?: string;
}

export interface StrategyNameInput {
  name: string;
  universe: string[];
  /** 自动跟踪来源不要求手动品种；跟踪条件由向导字段校验。 */
  universeMode?: "manual" | "auto";
}

export function validateBasics(input: StrategyNameInput): DraftIssue[] {
  const issues: DraftIssue[] = [];
  const name = input.name.trim();
  if (!name) issues.push({ step: 1, field: "name", message: "请填写策略名称" });
  if (name.length > 40) {
    issues.push({ step: 1, field: "name", message: "策略名称不能超过 40 个字" });
  }
  if (input.universeMode !== "auto" && input.universe.length === 0) {
    issues.push({ step: 1, field: "universe", message: "请至少选择一个品种" });
  }
  return issues;
}

function _conditionIssues(stage: StageDraft, index: number): DraftIssue[] {
  const issues: DraftIssue[] = [];
  const label = `阶段 ${index + 1}「${stage.name || "未命名"}」`;
  if (firstEmptyGroup(stage.condition)) {
    issues.push({ step: 2, field: `stage-${stage.id}`, message: `${label}：条件组不能为空` });
  }
  const leaves = conditionLeafCount(stage.condition);
  if (leaves === 0) {
    issues.push({ step: 2, field: `stage-${stage.id}`, message: `${label}：至少需要一个条件` });
  }
  if (leaves > MAX_CONDITION_LEAVES) {
    issues.push({
      step: 2,
      field: `stage-${stage.id}`,
      message: `${label}：条件总数不能超过 ${MAX_CONDITION_LEAVES} 个`,
    });
  }
  if (conditionDepth(stage.condition) > MAX_CONDITION_DEPTH) {
    issues.push({
      step: 2,
      field: `stage-${stage.id}`,
      message: `${label}：条件树最多 3 层子组`,
    });
  }
  return issues;
}

/** 常用策略向导校验（返回全部可定位问题，不只第一条）。 */
export function validateStrategyDraft(input: StrategyBuildInput, strategyName = ""): DraftIssue[] {
  const auto = input.universeMode === "auto";
  const issues = strategyName ? validateBasics({ name: strategyName, universe: input.universe, universeMode: auto ? "auto" : "manual" }) : [];
  if (!input.ruleName.trim()) {
    issues.push({ step: 2, field: "ruleName", message: "请填写规则名" });
  } else if (input.ruleName.trim().length > 40) {
    issues.push({ step: 2, field: "ruleName", message: "规则名不能超过 40 个字" });
  }
  if (!input.stages.length) {
    issues.push({ step: 2, field: "stages", message: "至少需要一个阶段" });
    return issues;
  }
  if (input.stages.length > MAX_STAGES) {
    issues.push({ step: 2, field: "stages", message: `阶段不能超过 ${MAX_STAGES} 个` });
  }
  if (!input.trigger) {
    issues.push({ step: 2, field: "trigger", message: "请选择触发周期" });
  } else if (!isTimeframe(input.trigger)) {
    issues.push({ step: 2, field: "trigger", message: "触发周期不受支持" });
  }
  if (!input.execution) {
    issues.push({ step: 2, field: "execution", message: "请选择执行周期" });
  } else if (!isExecutionTimeframe(input.execution)) {
    issues.push({ step: 2, field: "execution", message: "执行周期只支持 1m/3m/5m/15m" });
  }
  if (input.context && !isTimeframe(input.context)) {
    issues.push({ step: 2, field: "context", message: "context 周期不受支持" });
  }

  const names = new Set<string>();
  input.stages.forEach((stage, index) => {
    const name = stage.name.trim();
    if (!name) {
      issues.push({
        step: 2,
        field: `stage-${stage.id}`,
        message: `阶段 ${index + 1}：请填写阶段名`,
      });
    } else if (name.length > 20) {
      issues.push({
        step: 2,
        field: `stage-${stage.id}`,
        message: `阶段 ${index + 1}：阶段名不能超过 20 个字`,
      });
    } else if (names.has(name)) {
      issues.push({ step: 2, field: `stage-${stage.id}`, message: `阶段名「${name}」重复` });
    }
    names.add(name);
    issues.push(..._conditionIssues(stage, index));
    if (stage.cooldown < 0) {
      issues.push({
        step: 2,
        field: `stage-${stage.id}`,
        message: `阶段 ${index + 1}：冷却不能为负`,
      });
    }
  });

  if (input.stages.length > 1) {
    if (input.stages.length < MIN_MULTI_STAGES) {
      issues.push({
        step: 2,
        field: "stages",
        message: `多阶段策略至少需要 ${MIN_MULTI_STAGES} 个阶段（观察 → 建仓 → 离场）`,
      });
    }
    if (input.stages[0].action !== "WATCH") {
      issues.push({
        step: 2,
        field: `stage-${input.stages[0].id}`,
        message: "多阶段的第 1 个阶段必须为观察",
      });
    }
    for (let index = 1; index < input.stages.length - 1; index += 1) {
      if (stageHasExitAction(input.stages[index].action)) {
        issues.push({
          step: 2,
          field: `stage-${input.stages[index].id}`,
          message: `阶段 ${index + 1}「${input.stages[index].name}」是中间阶段，不能平仓`,
        });
      }
    }
    const last = input.stages[input.stages.length - 1];
    if (stageHasOpenAction(last.action)) {
      issues.push({
        step: 2,
        field: `stage-${last.id}`,
        message: `末阶段「${last.name}」不能开仓`,
      });
    }
  } else if (input.stages[0].action === "WATCH") {
    // 单阶段观察可保存（只更新阶段），不需要额外提示。
  } else if (stageHasExitAction(input.stages[0].action)) {
    issues.push({
      step: 2,
      field: `stage-${input.stages[0].id}`,
      message: "单阶段策略不能只有平仓动作，请改为开仓或观察",
    });
  }

  if (isTimeframe(input.trigger)) {
    const tfs = ruleTimeframes(input.stages, input.trigger);
    const shortest = tfs.reduce((min, tf) => Math.min(min, TIMEFRAME_MINUTES[tf as Timeframe] ?? 99999), 99999);
    if (isExecutionTimeframe(input.execution) && TIMEFRAME_MINUTES[input.execution] > shortest) {
      issues.push({
        step: 2,
        field: "execution",
        message: `执行周期不能大于最短评估周期（当前最短 ${tfs.join(" / ")}）`,
      });
    }
  }

  return issues;
}

export function validateCustomDraft(input: CustomDraftInput, name: string): DraftIssue[] {
  const auto = input.universeMode === "auto";
  const issues = validateBasics({ name, universe: input.universe, universeMode: auto ? "auto" : "manual" });
  if (!input.evaluation.length) {
    issues.push({ step: 2, field: "evaluation", message: "请至少选择一个评估周期" });
  } else if (input.evaluation.some((tf) => !isTimeframe(tf))) {
    issues.push({ step: 2, field: "evaluation", message: "评估周期包含不支持的周期" });
  }
  if (!isExecutionTimeframe(input.execution)) {
    issues.push({ step: 2, field: "execution", message: "执行周期只支持 1m/3m/5m/15m" });
  } else if (input.evaluation.length) {
    const shortest = Math.min(...input.evaluation.map((tf) => TIMEFRAME_MINUTES[tf as Timeframe] ?? Number.POSITIVE_INFINITY));
    if (TIMEFRAME_MINUTES[input.execution] > shortest) {
      issues.push({ step: 2, field: "execution", message: "执行周期不能大于最短评估周期" });
    }
  }
  if (input.rules.length === 0) {
    issues.push({ step: 2, field: "rules", message: "自定义策略至少需要一条执行计划规则" });
  }
  const ids = new Set<string>();
  input.rules.forEach((rule, index) => {
    const label = `规则 ${index + 1}`;
    const id = rule.id.trim();
    if (ids.has(id)) {
      issues.push({ step: 2, field: `rule-${index}`, message: `${label}：规则 id「${id}」重复` });
    } else if (!RULE_ID_RE.test(id)) {
      issues.push({
        step: 2,
        field: `rule-${index}`,
        message: `${label}：规则 id 需以小写字母开头，仅含小写字母、数字、下划线，2–64 位`,
      });
    }
    ids.add(id);
    if (!rule.name.trim()) {
      issues.push({ step: 2, field: `rule-${index}`, message: `${label}：请填写规则名称` });
    }
    if (!rule.summary.trim()) {
      issues.push({ step: 2, field: `rule-${index}`, message: `${label}：请填写规则摘要` });
    }
    if (!rule.entrypoint.trim()) {
      issues.push({ step: 2, field: `rule-${index}`, message: `${label}：请填写代码入口类名` });
    }
  });
  return issues;
}
