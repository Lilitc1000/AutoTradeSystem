/** 策略向导的线性阶段链：预设、动作联动校正、动作 IR 与引用周期并集。
 *
 *  职责：阶段链是用户可见的 phase 链（无画布），单阶段 = 纯触发规则，
 *  多阶段 = 一条规则内的线性状态机。本模块只生成草稿/动作 IR，不做状态机求值。
 *
 *  关键约束：
 *  - 单阶段不能只有平仓；多阶段第 1 段固定观察、中间段不能平仓、末段不能开仓；
 *  - OPEN 动作默认引用触发周期（ATR 止损），因此 trigger 必须计入规则周期；
 *  - 执行只允许 next_open，不生成 TTL/等待根数字段。
 */

import {
  collectConditionTimeframes,
  makeBarOperand,
  makeCmp,
  makeGroup,
  makeIndicatorOperand,
} from "./strategy_ir_condition";
import type { ConditionNode } from "./strategy_ir_condition";
import {
  sortTimeframes,
  type CmpOp,
  type PresetKind,
  type StageAction,
} from "./strategy_ir_types";
import { nextGeneratedId } from "./strategy_ir_utils";

const CLOSE_ACTIONS_SET: StageAction[] = ["CLOSE_LONG", "CLOSE_SHORT", "CLOSE"];
const OPEN_ACTIONS_SET: StageAction[] = ["OPEN_LONG", "OPEN_SHORT"];

const PRESET_DESCRIPTION: Record<PresetKind, string> = {
  single: "一个评估周期内完成条件判断与开仓，适合简单突破/均线策略。",
  direction: "高周期判断方向，低周期等待触发；两个周期条件同时满足才开仓。",
  multi: "观察 → 建仓 → 离场三阶段线性链，每个阶段独立条件与动作。",
};

export interface StageDraft {
  id: string;
  name: string;
  action: StageAction;
  condition: ConditionNode;
  /** 冷却：执行周期 bar 数；0=不限制。 */
  cooldown: number;
}

export interface IrAction {
  type: string;
  [key: string]: unknown;
}

/**
 * 阶段动作与位置联动（添加/移动/删除后校正）。
 *
 * - 单阶段不能只有平仓：平仓动作回退为开多；
 * - 多阶段第 1 段固定观察；中间段不能平仓（回退观察）；末段不能开仓（按方向转为平仓）。
 */
export function normalizeStageActions(stages: StageDraft[], multi: boolean): StageDraft[] {
  if (!stages.length) return stages;
  if (!multi) {
    return stages.map((stage) =>
      CLOSE_ACTIONS_SET.includes(stage.action) ? { ...stage, action: "OPEN_LONG" } : stage,
    );
  }
  const lastIndex = stages.length - 1;
  return stages.map((stage, index) => {
    if (index === 0) {
      return stage.action === "WATCH" ? stage : { ...stage, action: "WATCH" };
    }
    if (index === lastIndex) {
      if (!OPEN_ACTIONS_SET.includes(stage.action)) return stage;
      return {
        ...stage,
        action: stage.action === "OPEN_SHORT" ? "CLOSE_SHORT" : "CLOSE_LONG",
      };
    }
    return CLOSE_ACTIONS_SET.includes(stage.action) ? { ...stage, action: "WATCH" } : stage;
  });
}

export function makeStage(
  name: string,
  action: StageAction,
  condition: ConditionNode,
  cooldown = 0,
): StageDraft {
  return { id: nextGeneratedId("stage"), name, action, condition, cooldown };
}

function _maCondition(tf: string, cmp: CmpOp = "GT"): ConditionNode {
  return makeCmp(makeBarOperand(tf), cmp, makeIndicatorOperand(tf, "sma"));
}

/** 预设默认阶段链；用户可在 Step 2 继续编辑。 */
export function presetStages(
  preset: PresetKind,
  trigger: string,
  context: string | null,
): StageDraft[] {
  if (preset === "single") {
    return [makeStage("交易", "OPEN_LONG", _maCondition(trigger, "CROSS_OVER"))];
  }
  if (preset === "direction") {
    const directionTf = context ?? "60m";
    const condition = makeGroup("AND", [
      _maCondition(directionTf, "GT"),
      _maCondition(trigger, "CROSS_OVER"),
    ]);
    return [makeStage("方向+触发", "OPEN_LONG", condition)];
  }
  return [
    makeStage("观察", "WATCH", _maCondition(trigger, "GT")),
    makeStage("建仓", "OPEN_LONG", _maCondition(trigger, "CROSS_OVER")),
    makeStage("离场", "CLOSE_LONG", _maCondition(trigger, "CROSS_UNDER")),
  ];
}

export function presetDescription(preset: PresetKind): string {
  return PRESET_DESCRIPTION[preset];
}

/** 阶段动作是否包含离场（校验用；不在公开出口导出）。 */
export function stageHasExitAction(action: StageAction): boolean {
  return action === "CLOSE_LONG" || action === "CLOSE_SHORT" || action === "CLOSE";
}

/** 阶段动作是否包含开仓（校验用；不在公开出口导出）。 */
export function stageHasOpenAction(action: StageAction): boolean {
  return action === "OPEN_LONG" || action === "OPEN_SHORT";
}

/** 阶段动作 → IR 动作列表（含 SET_PHASE，便于监控显示用户阶段）。 */
export function stageActions(stage: StageDraft, trigger: string): IrAction[] {
  const phase: IrAction = { type: "SET_PHASE", value: stage.name };
  if (stage.action === "WATCH") return [phase];
  if (stage.action === "OPEN_LONG" || stage.action === "OPEN_SHORT") {
    return [
      {
        type: "OPEN",
        direction: stage.action === "OPEN_LONG" ? "LONG" : "SHORT",
        lots: "risk",
        stop: { kind: "ATR", mult: 2, tf: trigger },
      },
      phase,
    ];
  }
  return [{ type: "CLOSE", scope: "rule" }, phase];
}

function _actionTimeframes(stage: StageDraft, trigger: string): string[] {
  // OPEN 默认 ATR 止损引用触发周期；trigger 已计入规则 timeframes。
  return stageHasOpenAction(stage.action) ? [trigger] : [];
}

/** 规则 timeframes：所有阶段条件/状态转移/动作引用周期的并集。 */
export function ruleTimeframes(stages: StageDraft[], trigger: string): string[] {
  const set = new Set<string>([trigger]);
  for (const stage of stages) {
    collectConditionTimeframes(stage.condition, set);
    for (const tf of _actionTimeframes(stage, trigger)) set.add(tf);
  }
  return sortTimeframes(set);
}
