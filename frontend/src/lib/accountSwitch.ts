/** 账号切换预检展示（W-MA-E）：把 SwitchPreflight 翻译成可执行的中文提示。
 *
 *  口径（docs/features/live-multi-account-execution-design.md §9）：
 *  - 预检查询失败只影响对应 available 字段，不阻断切换；
 *  - 只有容量上限（MD_CAPACITY）与 owner 被禁用（OWNER_DISABLED）阻断；
 *  - 旧账号有敞口不再阻断切换，而是转为 retained（保护中），继续在线执行
 *    减仓/撤单/保护/对账；
 *  - 旧响应缺失 W-MA-A 字段时按旧口径（持仓/挂单）判断，不误阻断。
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

/** 预检是否阻断切换；兼容旧响应：capacity_ok 缺失时不做容量断言。 */
export function switchBlockedInfo(p: PreflightLike): SwitchBlockInfo | null {
  const reason =
    p.blocked_reason ?? (p.capacity_ok === false ? "MD_CAPACITY" : null);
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

/** 切换后旧账号处理说明；旧响应（无 retained_after_switch）返回 null，不猜测。 */
export function switchRetainedText(p: PreflightLike): string | null {
  // 没有当前激活账号时不渲染“旧账号”说明（避免无中生有）。
  if (typeof p.current_account_id !== "number") return null;
  if (p.retained_after_switch === false) {
    return "旧账号没有未了敞口，将在延迟回报窗口结束后由系统自动断开。";
  }
  if (p.retained_after_switch === true) {
    const reasons = retainedReasonsText(p.retained_reasons);
    return reasons
      ? `旧账号切换后仍保持在线保护（${reasons}），继续减仓、撤单与对账；持仓/挂单不会迁移到新账号。`
      : "旧账号切换后仍保持在线保护，继续减仓、撤单与对账；持仓/挂单不会迁移到新账号。";
  }
  return null;
}

/** 旧响应兜底：按持仓/挂单/保护单/待执行信号推断旧账号是否会 retained。 */
export function retainedAfterSwitch(p: PreflightLike): boolean {
  if (typeof p.retained_after_switch === "boolean") return p.retained_after_switch;
  return (
    (p.current_positions_count ?? 0) > 0 ||
    (p.current_orders_count ?? 0) > 0 ||
    (p.current_protective_count ?? 0) > 0 ||
    (p.current_pending_count ?? 0) > 0
  );
}

/** activate 成功提示。新响应区分 DRAINING（继续保护）与旧响应的“已停止”；
 *  旧账号保留了敞口时补充“继续在线保护”，避免用户误以为已无人管理。 */
export function activateNotice(
  result: Pick<
    ActivateAccountResult,
    "draining_instance_ids" | "stopped_instance_ids" | "retained_previous_ids"
  >,
): string {
  const draining = result.draining_instance_ids?.length ?? 0;
  // 只有完全没有新字段时才按旧响应解释；新响应即使空数组也不回退旧字段。
  const legacyStopped =
    result.draining_instance_ids === undefined ? result.stopped_instance_ids?.length ?? 0 : 0;
  const retained = result.retained_previous_ids?.length ?? 0;
  const parts: string[] = [];
  if (draining > 0) {
    parts.push(`${draining} 个策略实例已转入保护执行（DRAINING），请在新账号手动启动`);
  } else if (legacyStopped > 0) {
    parts.push(`已停止 ${legacyStopped} 个实例，请在新账号手动启动`);
  }
  if (retained > 0) {
    parts.push("旧账号仍有敞口，将继续在线保护");
  }
  return parts.length > 0
    ? `已切换激活交易账号；${parts.join("；")}`
    : "已切换激活交易账号（交易网关将自动重连）";
}
