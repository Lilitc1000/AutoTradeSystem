/** 用户可见状态文案（B-016 / D-16-2）：状态值仍保留英文（API 契约），只在渲染层翻译。
 *
 *  - 策略/实例/日志/信号/订单的 PENDING → “待执行信号”；
 *  - 回测任务的 PENDING → “排队中”（D-16-2=A，与策略信号区分）。
 *
 *  禁止把 PENDING 直接渲染给用户；新增状态展示时走本文件映射。
 */

export const PENDING_SIGNAL_TEXT = "待执行信号";
export const BACKTEST_PENDING_TEXT = "排队中";

/** 策略信号/订单状态。 */
export function pendingSignalLabel(status: string): string {
  return status === "PENDING" ? PENDING_SIGNAL_TEXT : status;
}

/** 回测任务状态。 */
export function backtestStatusLabel(status: string): string {
  return status === "PENDING" ? BACKTEST_PENDING_TEXT : status;
}

/** 日志/错误等自由文本里的 PENDING 英文 token → 用户文案。 */
export function humanizePendingText(text: string | null | undefined): string {
  if (!text) return "";
  return text.replace(/\bPENDING\b/g, PENDING_SIGNAL_TEXT);
}
