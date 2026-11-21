/** F-10 人工平仓的纯函数口径：toast 文案、本地去抖、请求幂等键、终态判定。
 *
 *  用户口径（设计 §1.3/§8.5）：界面只允许出现
 *  - `{contract} 平仓已提交`（202 受理后短期确认，≤3s）
 *  - `{contract} 平仓失败，剩余 {remaining} 手；请重试或到总览处理挂单`
 *  - `{contract} 平仓处理中`
 *  不得出现 task_id、重试次数、attempt/leg、任务状态等后台术语。
 */

import { CloseTaskError } from "../api/manual_close";

export const CLOSE_DEBOUNCE_MS = 1000;
export const CLOSE_TOAST_DURATION_MS = 5000;
/** 受理成功 toast 必须 ≤3s，避免用户误以为平仓已完成（后台仍在执行）。 */
export const CLOSE_SUBMITTED_TOAST_MS = 3000;

export type CloseToastType = "error" | "warning";

export interface CloseToast {
  text: string;
  type: CloseToastType;
}

/** 去抖键：同一合约 + 报单方向在 1s 内不重复发请求（真正防线在后台）。 */
export function closeDebounceKey(contract: string, direction: "LONG" | "SHORT"): string {
  return `${contract}:${direction}`;
}

export function withinCloseDebounce(lastAt: number | undefined, now: number): boolean {
  return lastAt !== undefined && now - lastAt < CLOSE_DEBOUNCE_MS;
}

/** 失败 toast：remaining 不可得显示 `--`，不显示 0 或推算值；附下一步动作。 */
export function closeFailureText(contract: string, remaining: string | null | undefined): string {
  const value = remaining === null || remaining === undefined || remaining === "" ? "--" : String(remaining);
  return `${contract} 平仓失败，剩余 ${value} 手；请重试或到总览处理挂单`;
}

/** 受理成功 toast：只说明已提交，不含任务 ID/状态/进度。 */
export function closeSubmittedText(contract: string): string {
  return `${contract} 平仓已提交`;
}

export function closeProcessingText(contract: string): string {
  return `${contract} 平仓处理中`;
}

/** 终态只用于决定是否停止内存跟踪；不渲染。 */
export function isCloseTerminalStatus(status: string): boolean {
  return status === "MANUAL_REQUIRED" || status === "COMPLETED" || status === "CANCELLED";
}

/** 对齐后端错误码（manual_close_service.ERR_*）→ 面向用户的中文 toast。 */
export function closeErrorToast(error: unknown, contract: string): CloseToast {
  if (error instanceof CloseTaskError) {
    switch (error.code) {
      case "CLOSE_TASK_ACTIVE":
      case "CLOSE_IN_FLIGHT":
        return { text: closeProcessingText(error.contract ?? contract), type: "warning" };
      case "CLOSE_NO_ACTIVE_ACCOUNT":
        return {
          text: "未激活交易账号，无法平仓；请先在“交易账号”页激活",
          type: "error",
        };
      case "CLOSE_NOT_AVAILABLE":
        return { text: closeFailureText(error.contract ?? contract, "0"), type: "error" };
      case "CLOSE_INSUFFICIENT":
        return {
          text: closeFailureText(error.contract ?? contract, error.remaining),
          type: "error",
        };
      default:
        return {
          text: closeFailureText(error.contract ?? contract, error.remaining),
          type: "error",
        };
    }
  }
  return { text: closeFailureText(contract, null), type: "error" };
}

/** client_request_id：优先 crypto.randomUUID（双击/网络重试幂等），不可用时降级。 */
export function newClientRequestId(): string {
  const cryptoObj = globalThis.crypto;
  if (cryptoObj && typeof cryptoObj.randomUUID === "function") return cryptoObj.randomUUID();
  return `close-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}
