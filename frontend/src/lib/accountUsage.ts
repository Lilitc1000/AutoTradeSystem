/** 交易账号归属展示（S-11）：用 `/me.id` 判定“我的账号”。
 *
 *  - active：`is_active && owner_id === me.id`，每个用户只标记一个（取列表首个）；
 *  - other：`is_active` 但属于其他 owner（admin 视角），显示“其他用户使用中”且不可切换；
 *  - unknown：me.id 缺失（/me 失败/超时）时无法判定归属，**不得**把 is_active
 *    显示成“使用中”，降级为“归属未知/请刷新”；
 *  - inactive：未激活。
 *
 *  me.id 已知时，“每用户最多一个 active”由 myActiveAccountId 保证：同一 owner
 *  的多个 active 只认第一个，其余按 other 展示（不提供切换入口）。
 *
 *  账号状态不只依赖 is_active。后端 runtime_state 区分
 *  ACTIVE（使用中）/ RETAINED（保护中）/ IDLE（未激活），并给出 retained 原因。
 *  但 is_active 是“当前使用中”的权威：刚切换激活时 runtime snapshot 可能短暂
 *  为 IDLE，展示必须以 usage=active 优先，避免误显示“未激活”。
 *  纯函数不依赖 Vue/DOM，单测直接覆盖。
 */

import type { TradeAccountView } from "../api/accounts";

export type AccountUsage = "active" | "other" | "unknown" | "inactive";
export type AccountStateTagType = "success" | "info" | "warning" | "default";

type UsageRow = Pick<TradeAccountView, "id" | "is_active" | "owner_id">;
type RuntimeRow = Pick<
  TradeAccountView,
  "runtime_state" | "retained_reasons" | "runtime_state_available"
>;

/** 当前用户在列表中的唯一激活账号；me.id 未知返回 null（调用方降级为 unknown）。 */
export function myActiveAccountId(accounts: UsageRow[], myId: number | null): number | null {
  if (myId === null) return null;
  return accounts.find((a) => a.is_active && a.owner_id === myId)?.id ?? null;
}

export function accountUsage(
  row: UsageRow,
  myId: number | null,
  myActiveId: number | null,
): AccountUsage {
  // 归属未知：不能把任何 is_active 当作“当前用户使用中”（F-69 回归）。
  if (myId === null) return row.is_active ? "unknown" : "inactive";
  if (myActiveId !== null) {
    if (row.id === myActiveId) return "active";
    return row.is_active ? "other" : "inactive";
  }
  return row.is_active ? "other" : "inactive";
}

const USAGE_LABELS: Record<AccountUsage, string> = {
  active: "使用中",
  other: "其他用户使用中",
  unknown: "归属未知，请刷新",
  inactive: "未激活",
};

const USAGE_TAG_TYPES: Record<AccountUsage, AccountStateTagType> = {
  active: "success",
  other: "info",
  unknown: "warning",
  inactive: "default",
};

/** retained 原因 → 中文（与后端 account_runtime.py 的枚举一一对应）。
 *  PENDING 只包含 CLOSE 待执行减仓信号：切换时 OPEN/UNKNOWN 会被取消。 */
const RETAINED_REASON_LABELS: Record<string, string> = {
  POSITION: "持仓",
  PROTECTIVE: "保护单",
  PENDING: "待执行信号",
  OPEN_ORDERS: "未完成委托",
};

/** 多个原因去重后用顿号连接；未知枚举值统一兜底为“其他敞口”，不向用户暴露英文。 */
export function retainedReasonsText(reasons: readonly string[] | null | undefined): string {
  const labels = (reasons ?? []).map((reason) => RETAINED_REASON_LABELS[reason] ?? "其他敞口");
  return Array.from(new Set(labels)).join("、");
}

/** 账号状态标签：
 *  1. RETAINED 优先于 owner 归属（保护中是客观运行态，active 也可能带敞口）；
 *  2. 当前用户 active 时以 is_active 为权威显示“使用中”——刚激活账号的 runtime
 *     snapshot 可能短暂停在 IDLE，不能因此显示“未激活”；
 *  3. IDLE 只用于非 active 账号；
 *  4. 其余按归属展示“其他用户使用中/归属未知/未激活”，避免 admin 混显时误判。 */
export function accountStateDisplay(
  row: RuntimeRow,
  usage: AccountUsage,
): { label: string; tagType: AccountStateTagType } {
  if (row.runtime_state === "RETAINED") {
    return { label: "保护中", tagType: "warning" };
  }
  if (usage === "active") {
    return { label: USAGE_LABELS.active, tagType: USAGE_TAG_TYPES.active };
  }
  if (row.runtime_state === "IDLE") {
    return { label: "未激活", tagType: "default" };
  }
  return { label: USAGE_LABELS[usage], tagType: USAGE_TAG_TYPES[usage] };
}

/** RETAINED 卡片的状态补充文案；非 RETAINED 返回 null（不渲染空行）。
 *  判定不可用（runtime_state_available=false）时说明“保守展示”，
 *  避免用户误以为系统已确认存在敞口。 */
export function retainedReasonHint(row: RuntimeRow): string | null {
  if (row.runtime_state !== "RETAINED") return null;
  const reasons = retainedReasonsText(row.retained_reasons);
  if (reasons) return `保护原因：${reasons}`;
  if (row.runtime_state_available === false) {
    return "保护原因未知（运行态判定暂不可用，按保护中保守展示）";
  }
  return "保护原因：待确认";
}
