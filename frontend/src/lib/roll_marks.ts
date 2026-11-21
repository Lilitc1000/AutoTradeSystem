/** 换月联动标记（设计 §14.4）：状态归类/文案/跳转是纯函数，供保护单、策略详情、
 *  总览持仓复用；不依赖 Vue，可直接单测。
 *
 *  口径：
 *  - 未终态（DETECTED…RETRY_WAIT）才算 “active plan”；COMPLETED/CANCELLED/
 *    MANUAL_REQUIRED/PRECHECK_BLOCKED 是终态，不得显示“迁移中”。
 *  - 未知状态（后端新增）不归入 active，宁可不显示标记也不伪造进行中。
 *  - “待移仓”= 尚未进入平旧执行；进入执行链后才显示“移仓中”。
 */
export type RollMarkKind = "PENDING" | "ROLLING" | "MIGRATED" | "RETAINED" | "EXTERNAL";

export const ROLL_MARK_LABELS: Record<RollMarkKind, string> = {
  PENDING: "待移仓",
  ROLLING: "移仓中",
  MIGRATED: "已迁移",
  RETAINED: "不自动移仓",
  EXTERNAL: "外部保护单不可见",
};

/** 已进入执行链（平旧→开新→保护单重建），用于“移仓中”与统计。 */
const RUNNING_STATUSES = new Set<string>([
  "PROTECTIVE_SUSPENDING",
  "CLOSE_SUBMITTED",
  "CLOSE_PARTIAL",
  "CLOSE_FILLED",
  "OPEN_SUBMITTED",
  "OPEN_PARTIAL",
  "OPEN_FILLED",
  "PROTECTIVE_REBUILDING",
  "PROTECTIVE_REBUILT",
]);

/** 尚未执行但仍会推进的状态（等待执行 bar / 等待重试）。 */
const WAITING_STATUSES = new Set<string>([
  "DETECTED",
  "PRECHECK_OK",
  "WAITING_EXEC_BAR",
  "RETRY_WAIT",
]);

export function isRunningRollStatus(status: string): boolean {
  return RUNNING_STATUSES.has(status);
}

export function isActiveRollStatus(status: string): boolean {
  return RUNNING_STATUSES.has(status) || WAITING_STATUSES.has(status);
}

/** active plan → 标记种类；调用方必须先用 isActiveRollStatus 判定。 */
export function rollMarkKind(status: string): "PENDING" | "ROLLING" {
  return isRunningRollStatus(status) ? "ROLLING" : "PENDING";
}

export function rollTagType(kind: RollMarkKind): "default" | "success" | "warning" | "info" {
  switch (kind) {
    case "ROLLING":
      return "warning";
    case "MIGRATED":
      return "success";
    case "PENDING":
      return "info";
    default:
      return "default";
  }
}

/** 换月页深链：带 plan_id 时 RollsView 自动打开详情。 */
export function rollsPath(planId?: string | null): string {
  return planId ? `/rolls?plan_id=${encodeURIComponent(planId)}` : "/rolls";
}

/** 回测换月事件成本：缺失 / NOT_APPLICABLE 不得显示 0（成本模型未接入）。 */
export function rollCostText(cost: string | null | undefined): string {
  if (cost === null || cost === undefined || cost === "" || cost === "NOT_APPLICABLE") {
    return "不适用";
  }
  return cost;
}
