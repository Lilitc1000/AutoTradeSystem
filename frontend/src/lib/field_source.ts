/** 资金/持仓字段来源口径（F-97）：按后端 `field_sources`/`estimated_fields`/`float_pnl_source`
 *  展示「柜台 / 日切 / 推导 / 估算 / 未知」，前端不自行计算、不猜口径。
 *
 *  约定：
 *  - 只有后端明确给出 BROKER 才标「柜台」；ESTIMATE 标「估算」；
 *  - 值缺失（null/undefined/空串/非数字）一律「未知」，与 `fmt` 的 `--` 对齐；
 *  - `"0"` 是有效值，不得当成缺失（后端缺失会返回 null，不会用 0 冒充）；
 *  - 旧响应没有 `field_sources` 时：总权益仅在 `estimated=true` 时标「估算」，其余「未知」，
 *    不默认柜台/估算。
 */

import type { AccountSummary, Position } from "../api/types";

export type SummaryField = "equity" | "realized" | "unrealized" | "margin_used" | "available";

export type FieldSourceKind = "broker" | "settlement" | "daily_pnl" | "derived" | "estimate" | "unknown";

const SOURCE_LABELS: Record<FieldSourceKind, string> = {
  broker: "柜台",
  settlement: "结算单",
  daily_pnl: "日切",
  derived: "推导",
  estimate: "估算",
  unknown: "未知",
};

/** 后端来源码 → 归一化枚举；未知码归「未知」，不直出后端原文。 */
export function normalizeFieldSource(raw: string | null | undefined): FieldSourceKind {
  const value = (raw ?? "").trim().toUpperCase();
  if (value === "BROKER") return "broker";
  if (value === "SETTLEMENT") return "settlement";
  if (value === "DAILY_PNL") return "daily_pnl";
  if (value === "DERIVED") return "derived";
  if (value === "ESTIMATE") return "estimate";
  return "unknown";
}

/** 来源枚举 → 面向用户的中文（用于 `（柜台）`/`（估算）`/`（未知）` 标识）。 */
export function fieldSourceLabel(kind: FieldSourceKind): string {
  return SOURCE_LABELS[kind];
}

/** 与 `fmt` 对齐：空/非数字视为缺失；`"0"` 是有效值。 */
export function isMissingValue(value: string | null | undefined): boolean {
  if (value === null || value === undefined || value === "") return true;
  return !Number.isFinite(Number(value));
}

/** 资金五项逐字段来源：值缺失 → 未知；否则读 `field_sources`；再回退 `estimated_fields`。
 *  旧响应无 `field_sources` 时，总权益仅在 `estimated=true` 时按估算兜底。 */
export function summaryFieldSource(
  summary:
    | Pick<AccountSummary, "field_sources" | "estimated_fields" | "estimated">
    | null
    | undefined,
  field: SummaryField,
  value: string | null | undefined,
): FieldSourceKind {
  if (isMissingValue(value)) return "unknown";
  if (!summary) return "unknown";
  const raw = summary.field_sources?.[field];
  if (raw) return normalizeFieldSource(raw);
  if (summary.estimated_fields?.includes(field)) return "estimate";
  if (field === "equity" && summary.estimated === true) return "estimate";
  return "unknown";
}

/** 持仓浮盈来源：只读后端 `float_pnl_source`。
 *  BROKER=逐持仓柜台字段；DERIVED=后端均价+行情推导（非柜台权威，按「估算」展示）；
 *  缺失（含本地投影 float_pnl=null）→「未知」。 */
export function positionPnlSource(
  row: Pick<Position, "float_pnl" | "float_pnl_source">,
): FieldSourceKind {
  if (isMissingValue(row.float_pnl)) return "unknown";
  if (row.float_pnl_source === "BROKER") return "broker";
  if (row.float_pnl_source === "DERIVED") return "estimate";
  return "unknown";
}
