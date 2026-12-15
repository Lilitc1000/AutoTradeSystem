/** 账号 CTP 服务窗口 profile：与后端 trade_accounts.ctp_session_profile 枚举一致。
 *
 *  - STANDARD：标准日盘/夜盘，沿用通用交易时段（默认）；
 *  - DAY_ONLY：仅日盘 08:55–15:16，不建立夜盘连接；
 *  - SIMNOW_7X24：每天 16:00–次日 09:00 保持 CTP 行情与交易连接（不区分周末/节假日）。
 *
 *  该字段同时影响 CTP 行情网关（md_gateway）与交易网关（trade_gateway）的连接窗口
 *  判断，不参与交易环境、权限或下单判定；后端对历史缺失/非法值按 STANDARD 兜底，
 *  前端下拉只允许合法枚举。纯函数不依赖 Vue/DOM，单测直接覆盖。
 */

export type CtpSessionProfile = "STANDARD" | "DAY_ONLY" | "SIMNOW_7X24";

export const DEFAULT_CTP_SESSION_PROFILE: CtpSessionProfile = "STANDARD";

export interface CtpSessionProfileOption {
  label: string;
  value: CtpSessionProfile;
}

/** 下拉选项文案：直接写清各自覆盖的时段，避免用户只看到英文枚举。
 *  三档同时作用于行情与交易连接，不改变交易环境/权限。 */
export const CTP_SESSION_PROFILE_OPTIONS: readonly CtpSessionProfileOption[] = [
  { label: "标准日盘/夜盘", value: "STANDARD" },
  { label: "仅日盘（08:55–15:16，无夜盘）", value: "DAY_ONLY" },
  { label: "SimNow 7×24（16:00–次日 09:00）", value: "SIMNOW_7X24" },
];

/** 表单说明：解释影响范围（行情+交易连接），避免用户误以为会改变交易环境/权限。 */
export const CTP_SESSION_PROFILE_HINT = "CTP 服务窗口决定行情与交易网关何时保持连接，不改变交易环境、权限或下单规则；请按 CTP 前置实际可用时段选择。";

const LABELS: Record<CtpSessionProfile, string> = {
  STANDARD: "标准日盘/夜盘",
  DAY_ONLY: "仅日盘（08:55–15:16，无夜盘）",
  SIMNOW_7X24: "SimNow 7×24（16:00–次日 09:00）",
};

const DESCRIPTIONS: Record<CtpSessionProfile, string> = {
  STANDARD: "行情按常规日盘/夜盘时段连接；交易连接保持在线，是否可交易仍由交易时段与柜台约束决定。",
  DAY_ONLY: "仅在日盘 08:55 到 15:16 建立 CTP 行情与交易连接，不建立夜盘连接。",
  SIMNOW_7X24: "每天 16:00 到次日 09:00 保持 CTP 行情与交易连接，不区分周末/节假日。",
};

/** 后端脏值/缺失（旧响应）一律按默认 STANDARD 展示。 */
export function normalizeCtpSessionProfile(value: unknown): CtpSessionProfile {
  const raw = String(value ?? "")
    .trim()
    .toUpperCase();
  if (raw === "DAY_ONLY") return "DAY_ONLY";
  if (raw === "SIMNOW_7X24") return "SIMNOW_7X24";
  return "STANDARD";
}

export function ctpSessionProfileLabel(value: unknown): string {
  return LABELS[normalizeCtpSessionProfile(value)];
}

export function ctpSessionProfileDescription(value: unknown): string {
  return DESCRIPTIONS[normalizeCtpSessionProfile(value)];
}
