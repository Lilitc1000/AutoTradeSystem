/** 交易账号归属展示（S-11/W12-B1-C01）：用 `/me.id` 判定“我的账号”。
 *
 *  - active：`is_active && owner_id === me.id`，每个用户只标记一个（取列表首个）；
 *  - other：`is_active` 但属于其他 owner（admin 视角），显示“其他用户使用中”且不可切换；
 *  - unknown：me.id 缺失（/me 失败/超时）时无法判定归属，**不得**把 is_active
 *    显示成“使用中”，降级为“归属未知/请刷新”；
 *  - inactive：未激活。
 *
 *  me.id 已知时，“每用户最多一个 active”由 myActiveAccountId 保证：同一 owner
 *  的多个 active 只认第一个，其余按 other 展示（不提供切换入口）。
 *  纯函数不依赖 Vue/DOM，单测直接覆盖。
 */

import type { TradeAccountView } from "../api/accounts";

export type AccountUsage = "active" | "other" | "unknown" | "inactive";

type UsageRow = Pick<TradeAccountView, "id" | "is_active" | "owner_id">;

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
