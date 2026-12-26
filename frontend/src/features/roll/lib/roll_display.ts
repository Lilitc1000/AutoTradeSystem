/** 换月计划的状态/腿/成本标签与行级展示文案（纯函数）。
 *
 *  职责：把后端状态码、腿类型、成本口径翻译成中文，并统一时间/错误展示；
 *  不请求接口、不持有响应式状态，便于单测与页面复用。
 *
 *  关键约束：
 *  - 未知状态显示「未知（CODE）」，不冒充已知语义；
 *  - 后端 NOT_APPLICABLE 表示无基准价，显示「不适用」，不得显示 0；
 *  - last_error 是分号分隔原因码，未知码原样保留便于运维。
 */

import type { RollLegStatus, RollPlanView } from "../../../api/rolls";
import { reasonText } from "../../../api/rolls";

export const STATUS_OPTIONS = [
  { label: "已检测", value: "DETECTED" },
  { label: "预检阻断", value: "PRECHECK_BLOCKED" },
  { label: "预检通过", value: "PRECHECK_OK" },
  { label: "等待执行周期", value: "WAITING_EXEC_BAR" },
  { label: "保护单撤销中", value: "PROTECTIVE_SUSPENDING" },
  { label: "平旧已提交", value: "CLOSE_SUBMITTED" },
  { label: "平旧部分成交", value: "CLOSE_PARTIAL" },
  { label: "平旧完成", value: "CLOSE_FILLED" },
  { label: "开新已提交", value: "OPEN_SUBMITTED" },
  { label: "开新部分成交", value: "OPEN_PARTIAL" },
  { label: "开新完成", value: "OPEN_FILLED" },
  { label: "保护单重建中", value: "PROTECTIVE_REBUILDING" },
  { label: "保护单已重建", value: "PROTECTIVE_REBUILT" },
  { label: "已完成", value: "COMPLETED" },
  { label: "需人工处理", value: "MANUAL_REQUIRED" },
  { label: "已取消", value: "CANCELLED" },
  { label: "等待重试", value: "RETRY_WAIT" },
];

const STATUS_LABELS: Record<string, string> = Object.fromEntries(STATUS_OPTIONS.map((item) => [item.value, item.label]));
const LEG_TYPE_LABELS: Record<string, string> = {
  CLOSE_OLD: "平旧",
  OPEN_NEW: "开新",
  PROTECTIVE_CANCEL: "撤销保护单",
  PROTECTIVE_REBUILD: "重建保护单",
};
const LEG_STATUS_LABELS: Record<string, string> = {
  PENDING: "待执行",
  SUBMITTED: "已提交",
  PARTIAL: "部分成交",
  FILLED: "已成交",
  REJECTED: "已拒绝",
  CANCELLED: "已撤销",
  FAILED: "失败",
};
const LEG_GROUP_LABELS: Record<string, string> = {
  STRATEGY: "策略仓",
  MANUAL: "手工/系统外仓",
};
const TRIGGER_LABELS: Record<string, string> = {
  validated_event: "盘后补检换月",
  live_preopen: "盘前主力检测",
  manual: "手工创建",
  backtest: "回测",
};
const ABNORMAL_REASON_LABELS: Record<string, string> = {
  PREOPEN_MISSED_FALLBACK: "盘前漏检，16:30 盘后补检（晚于首段）",
  PREOPEN_LATE_AFTER_FIRST_BAR: "首段后补检（晚于首段）",
};
const OWNERSHIP_LABELS: Record<string, string> = {
  STRATEGY: "策略",
  MANUAL: "手工",
  MIXED: "策略+手工",
};
const COST_SOURCE_LABELS: Record<string, string> = {
  OWNERSHIP: "策略归属",
  TRADES: "成交记录",
  BROKER_AVG: "柜台均价",
};

/** 执行中状态集合（详情/列表共用；statistics 与按钮禁用都据此判定）。 */
const RUNNING_STATUSES = new Set([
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
/** 尚未提交平旧、无成交的可取消状态。 */
export const CANCELLABLE_STATUSES = new Set(["DETECTED", "PRECHECK_OK", "WAITING_EXEC_BAR"]);

export interface RollStats {
  waiting: number;
  retry: number;
  running: number;
  manual: number;
  completed: number;
  other: number;
}

/** 六卡互斥分类，合计严格等于 rows.length；未知状态归入「其他」。 */
export function rollStats(rows: readonly RollPlanView[]): RollStats {
  const counts: RollStats = {
    waiting: 0,
    retry: 0,
    running: 0,
    manual: 0,
    completed: 0,
    other: 0,
  };
  for (const row of rows) {
    if (["DETECTED", "PRECHECK_OK", "WAITING_EXEC_BAR"].includes(row.status)) {
      counts.waiting += 1;
    } else if (row.status === "RETRY_WAIT") {
      counts.retry += 1;
    } else if (RUNNING_STATUSES.has(row.status)) {
      counts.running += 1;
    } else if (row.status === "MANUAL_REQUIRED" || row.status === "PRECHECK_BLOCKED") {
      counts.manual += 1;
    } else if (row.status === "COMPLETED") {
      counts.completed += 1;
    } else {
      counts.other += 1;
    }
  }
  return counts;
}

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

export function formatTime(value: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? `未知（${status}）`;
}

export function statusType(status: string): "default" | "success" | "warning" | "error" | "info" {
  if (status === "COMPLETED") return "success";
  if (status === "MANUAL_REQUIRED" || status === "PRECHECK_BLOCKED") return "error";
  if (status === "CANCELLED") return "default";
  if (status === "WAITING_EXEC_BAR" || status === "RETRY_WAIT") return "info";
  if (RUNNING_STATUSES.has(status)) return "warning";
  // 后端新增状态：显示「未知（CODE）」并使用次级色，不冒充已知语义。
  return STATUS_LABELS[status] !== undefined ? "info" : "default";
}

export function directionLabel(direction: string): string {
  return direction === "LONG" ? "多" : "空";
}

export function triggerLabel(trigger: string): string {
  return TRIGGER_LABELS[trigger] ?? trigger;
}

/** 异常标记文案：盘前漏检/晚检必须显式展示，不冒充正常换月。 */
export function abnormalReasonLabel(reason: string): string {
  return ABNORMAL_REASON_LABELS[reason] ?? reason;
}

export function ownershipLabel(kind: string): string {
  return OWNERSHIP_LABELS[kind] ?? kind;
}

export function legTypeLabel(type: string): string {
  return LEG_TYPE_LABELS[type] ?? type;
}

export function legGroupLabel(group: string): string {
  return LEG_GROUP_LABELS[group] ?? group;
}

export function legStatusLabel(status: RollLegStatus | string): string {
  return LEG_STATUS_LABELS[status] ?? `未知（${status}）`;
}

export function legStatusType(status: RollLegStatus | string): "default" | "success" | "warning" | "error" | "info" {
  if (status === "FILLED") return "success";
  if (status === "REJECTED" || status === "FAILED") return "error";
  if (status === "PARTIAL" || status === "SUBMITTED") return "warning";
  return "default";
}

function isNotApplicable(value: string | null | undefined): boolean {
  return !value || value === "NOT_APPLICABLE";
}

/** 后端无基准价显式返回 NOT_APPLICABLE：页面显示「不适用」，不得显示 0。 */
export function costSourceText(value: string | null | undefined): string {
  if (isNotApplicable(value)) return "不适用";
  return COST_SOURCE_LABELS[value as string] ?? (value as string);
}

export function costPriceText(value: string | null | undefined): string {
  return isNotApplicable(value) ? "不适用" : String(value);
}

/** last_error 是分号分隔的原因码，翻译后展示；未知码原样保留便于运维。 */
export function lastErrorText(row: RollPlanView): string {
  if (!row.last_error) return "—";
  return row.last_error
    .split(";")
    .map((item) => item.trim())
    .filter(Boolean)
    .map(reasonText)
    .join("；");
}

/** 审计/风险 detail 是 JSON 对象：只提取可读字符串，正文绝不展示原始 JSON。 */
export function detailSummary(detail: unknown): string | null {
  if (typeof detail === "string") return detail || null;
  if (!detail || typeof detail !== "object") return null;
  const record = detail as Record<string, unknown>;
  for (const key of ["reason", "message", "detail", "error", "note"]) {
    const value = record[key];
    if (typeof value === "string" && value.trim()) return value;
  }
  return null;
}
