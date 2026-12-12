/** 策略向导草稿 → STRATEGY_PLAN v1 / Strategy IR v1 的公开出口。
 *
 *  职责：保持 `lib/strategy_ir` 的历史导入路径不变，内部按职责拆成
 *  types / condition / stage / build / validate / display 六个纯函数模块。
 *  语义校验（三值逻辑、状态机求值、数据覆盖）一律以后端为准。
 *
 *  关键约束：只 re-export 既有公开符号；内部工具（id 序号、数值解析）不外泄。
 */

export {
  BAR_FIELD_LABEL,
  CMP_LABEL,
  EXECUTION_TIMEFRAMES,
  INDICATOR_SPECS,
  MAX_CONDITION_LEAVES,
  MAX_STAGES,
  POSITION_FIELD_LABEL,
  PRESET_LABEL,
  STAGE_ACTION_LABEL,
  TIMEFRAME_LABEL,
  TIMEFRAME_MINUTES,
  TIMEFRAMES,
  defaultIndicatorParams,
  indicatorLabel,
  indicatorParamDefault,
  isExecutionTimeframe,
  isTimeframe,
  sortTimeframes,
  timeframeOptions,
} from "./strategy_ir_types";
export type {
  CmpOp,
  ExecutionTimeframe,
  IndicatorSpec,
  IrCondition,
  IrOperand,
  OperandKind,
  PresetKind,
  StageAction,
  Timeframe,
} from "./strategy_ir_types";

export {
  cloneCondition,
  collectConditionTimeframes,
  conditionDepth,
  conditionLeafCount,
  conditionText,
  conditionToIr,
  ensureGroupRoot,
  firstEmptyGroup,
  makeBarOperand,
  makeCmp,
  makeGroup,
  makeIndicatorOperand,
  makeOperand,
  operandText,
  operandToIr,
  retargetConditionTf,
} from "./strategy_ir_condition";
export type { ConditionNode, OperandDraft } from "./strategy_ir_condition";

export {
  makeStage,
  normalizeStageActions,
  presetDescription,
  presetStages,
  ruleTimeframes,
  stageActions,
} from "./strategy_ir_stage";
export type { IrAction, StageDraft } from "./strategy_ir_stage";

export {
  DEFAULT_POSITION_POLICY,
  buildCustomPlan,
  buildEntrypoints,
  buildStrategyDraft,
  makeCustomRule,
  strategyChain,
} from "./strategy_ir_build";
export type {
  CustomDraftInput,
  CustomPlanRuleDraft,
  StrategyBuildInput,
  StrategyBuildResult,
  StrategyIr,
  StrategyPlan,
  StrategyPlanRule,
} from "./strategy_ir_build";

export { validateBasics, validateCustomDraft, validateStrategyDraft } from "./strategy_ir_validate";
export type { DraftIssue, StrategyNameInput } from "./strategy_ir_validate";

export {
  cooldownText,
  irActionLabels,
  irActionText,
  irConditionText,
  irOperandText,
  irRuleActions,
  irStateTransitions,
  planSourceText,
} from "./strategy_ir_display";
export type { IrDisplayAction, IrDisplayTransition } from "./strategy_ir_display";
