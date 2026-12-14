/** 用户可见状态文案（B-016 / D-16-2）：状态值仍保留英文（API 契约），只在渲染层翻译。
 *
 *  - 策略信号/待执行队列的 PENDING → “待执行信号”；
 *  - 回测任务的 PENDING → “排队中”（D-16-2=A，与策略信号区分）；
 *  - 订单状态机的 PENDING → “待报”（S-01 当前挂单卡；订单已生成待送柜台，
 *    与信号“待执行”不是同一个概念，禁止复用 pendingSignalLabel）。
 *
 *  禁止把 PENDING 直接渲染给用户；新增状态展示时走本文件映射。
 */

export const PENDING_SIGNAL_TEXT = "待执行信号";
export const BACKTEST_PENDING_TEXT = "排队中";

/** 策略信号状态。 */
export function pendingSignalLabel(status: string): string {
  return status === "PENDING" ? PENDING_SIGNAL_TEXT : status;
}

/** 回测任务状态（PENDING 与策略信号区分；S-09 列表一律中文）。 */
const BACKTEST_STATUS_TEXT: Record<string, string> = {
  PENDING: BACKTEST_PENDING_TEXT,
  RUNNING: "运行中",
  SUCCEEDED: "已完成",
  FAILED: "失败",
  CANCELLED: "已取消",
};

export function backtestStatusLabel(status: string): string {
  return BACKTEST_STATUS_TEXT[status] ?? status;
}

/** 日志/错误等自由文本里的 PENDING 英文 token → 用户文案。
 *  「PENDING 信号」整体替换，避免出现「待执行信号 信号」的中英/同词重复。 */
export function humanizePendingText(text: string | null | undefined): string {
  if (!text) return "";
  return text
    .replace(/\bPENDING\s*信号/g, PENDING_SIGNAL_TEXT)
    .replace(/\bPENDING\b/g, PENDING_SIGNAL_TEXT);
}

/** 策略实例状态（C15）：用户可见文案，禁止直接渲染 BACKEND 枚举。 */
const STRATEGY_INSTANCE_STATUS_TEXT: Record<string, string> = {
  RUNNING: "运行中",
  STARTING: "启动中",
  RECOVERING: "恢复中",
  STOPPED: "已停止",
  FAILED: "失败",
  ERROR: "失败",
};

export function strategyInstanceStatusLabel(status: string): string {
  return STRATEGY_INSTANCE_STATUS_TEXT[status] ?? status;
}

/** 策略类型（策略库 `type`）：USER/SYSTEM 是内部枚举，页面只展示中文语义。 */
const STRATEGY_TYPE_TEXT: Record<string, string> = {
  USER: "用户策略",
  SYSTEM: "系统策略",
  BUILTIN: "系统策略",
};

export function strategyTypeLabel(type: string): string {
  return STRATEGY_TYPE_TEXT[type] ?? type;
}

/** 订单状态（后端 OrderStatus）：PENDING 是“待报”，不是信号的“待执行”。 */
const ORDER_STATUS_TEXT: Record<string, string> = {
  PENDING: "待报",
  SUBMITTED: "已报",
  PARTIAL: "部分成交",
  FILLED: "已成交",
  CANCELLED: "已撤销",
  REJECTED: "已拒绝",
};

export function orderStatusLabel(status: string): string {
  return ORDER_STATUS_TEXT[status] ?? status;
}

/** 订单方向（报单方向，不是持仓方向）。 */
export function orderDirectionLabel(direction: string): string {
  if (direction === "LONG") return "多";
  if (direction === "SHORT") return "空";
  return direction;
}

/** 开平标志：与后端 Offset 枚举一一对应。 */
const ORDER_OFFSET_TEXT: Record<string, string> = {
  OPEN: "开仓",
  CLOSE: "平仓",
  CLOSE_TODAY: "平今",
  CLOSE_YESTERDAY: "平昨",
};

export function orderOffsetLabel(offset: string): string {
  return ORDER_OFFSET_TEXT[offset] ?? offset;
}

/** 风险事件严重度（后端 RiskSeverity）：只做展示翻译，未知值用中文兜底。 */
const SEVERITY_TEXT: Record<string, string> = {
  CRITICAL: "严重",
  HIGH: "警告",
  MEDIUM: "中等",
  LOW: "提示",
  INFO: "信息",
};

export function severityLabel(value: string | null | undefined): string {
  if (!value) return "—";
  return SEVERITY_TEXT[value] ?? `未知（${value}）`;
}
