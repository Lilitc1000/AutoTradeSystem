/** 账号切换预检展示（W-MA-E）：把 SwitchPreflight 翻译成可执行的中文提示。
 *
 *  口径（docs/features/live-multi-account-execution-design.md §9）：
 *  - 预检查询失败只影响对应 available 字段，不阻断切换；
 *  - 只有容量上限（MD_CAPACITY）与 owner 被禁用（OWNER_DISABLED）阻断；
 *  - 旧账号有敞口不再阻断切换，而是转为 retained（保护中），继续在线执行
 *    减仓/撤单/保护/对账。
 *
 *  纯函数，不依赖 Vue/DOM，可直接单测。
 */

import type { ActivateAccountResult, SwitchPreflight } from "../api/accounts";
import { retainedReasonsText } from "./accountUsage";

export type SwitchBlockCode = "MD_CAPACITY" | "OWNER_DISABLED" | "UNKNOWN";

export interface SwitchBlockInfo {
  code: SwitchBlockCode;
  /** 面向用户的主文案（中文，不含服务端错误码）。 */
  title: string;
  /** 下一步动作；必须可执行。 */
  hint: string;
}

type PreflightLike = Pick<
  SwitchPreflight,
  | "current_account_id"
  | "blocked_reason"
  | "capacity_ok"
  | "projected_md_sessions"
  | "retained_after_switch"
  | "retained_reasons"
  | "current_positions_count"
  | "current_orders_count"
  | "current_protective_count"
  | "current_pending_count"
>;

/** 预检是否阻断切换。 */
export function switchBlockedInfo(p: PreflightLike): SwitchBlockInfo | null {
  const reason = p.blocked_reason;
  if (reason === "MD_CAPACITY") {
    const projected =
      typeof p.projected_md_sessions === "number"
        ? `预计需要 ${p.projected_md_sessions} 个账号行情会话，`
        : "";
    return {
      code: "MD_CAPACITY",
      title: "行情会话容量不足，已阻断切换",
      hint: `${projected}超过服务端上限。请先处理其他“保护中”账号的持仓/保护单/未完成委托，待其敞口清零、系统释放会话后再切换；不要通过强行切换绕过。`,
    };
  }
  if (reason === "OWNER_DISABLED") {
    return {
      code: "OWNER_DISABLED",
      title: "账号所有者已被禁用，无法切换",
      hint: "请先在“用户管理”页恢复该用户状态，再回到本页重试。",
    };
  }
  if (reason) {
    return {
      code: "UNKNOWN",
      title: "服务端已阻断本次切换",
      hint: "请刷新页面确认账号状态；若仍被阻断，请联系管理员查看风险事件。",
    };
  }
  return null;
}

/** 切换后旧账号处理说明。 */
export function switchRetainedText(p: PreflightLike): string | null {
  // 没有当前激活账号时不渲染“旧账号”说明（避免无中生有）。
  if (typeof p.current_account_id !== "number") return null;
  if (p.retained_after_switch === false) {
    return "旧账号没有未了敞口，将在延迟回报窗口结束后由系统自动断开。";
  }
  const reasons = retainedReasonsText(p.retained_reasons);
  return reasons
    ? `旧账号切换后仍保持在线保护（${reasons}），继续减仓、撤单与对账；持仓/挂单不会迁移到新账号。`
    : "旧账号切换后仍保持在线保护，继续减仓、撤单与对账；持仓/挂单不会迁移到新账号。";
}

/** 旧账号切换后是否 retained（由后端预检结果给出）。 */
export function retainedAfterSwitch(p: PreflightLike): boolean {
  return p.retained_after_switch;
}

/** activate 成功提示：DRAINING（继续保护）+ 旧账号保留敞口。 */
export function activateNotice(
  result: Pick<ActivateAccountResult, "draining_instance_ids" | "retained_previous_ids">,
): string {
  const draining = result.draining_instance_ids.length;
  const retained = result.retained_previous_ids.length;
  const parts: string[] = [];
  if (draining > 0) {
    parts.push(`${draining} 个策略实例已转入保护执行（DRAINING），请在新账号手动启动`);
  }
  if (retained > 0) {
    parts.push("旧账号仍有敞口，将继续在线保护");
  }
  return parts.length > 0
    ? `已切换激活交易账号；${parts.join("；")}`
    : "已切换激活交易账号（交易网关将自动重连）";
}
