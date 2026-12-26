/** 自动跟踪品种范围（rolling universe）共享纯函数与类型。
 *
 *  职责：策略/预览/实例监控共用的术语映射、条件草稿换算、参考名单状态与
 *  实例跟踪名单分桶；只导出纯数据/纯函数，不依赖 Vue/DOM，不直接调用 API。
 *
 *  约束：
 *  - 用户可见文案只用产品术语（自动跟踪/准入分组/参考名单/当前生效名单/
 *    待生效/仅平仓/已移出/订阅已释放/评估未生效），内部枚举与字段名不上屏；
 *  - 金额统一以亿元展示两位小数，提交时按字符串十进制换算为整数元，避免浮点误差；
 *  - 历史/缺失字段显式降级，不猜测“已释放”或回退默认名单；实例分组只信
 *    后端 active/exit_only/staged/released，不由订阅或本地空列表推导。
 */

import { localReceiveTime } from "./time_display";

export type UniverseSource = "manual" | "auto";
export type RollingUniverseGroup = "RETAIL" | "GATE_100K" | "GATE_500K";
export type RollingUniverseMode = "symbols" | "auto_turnover";

/** 后端规范化分组顺序（策略 hash 与摘要按此顺序）。 */
const ROLLING_GROUP_ORDER: readonly RollingUniverseGroup[] = ["RETAIL", "GATE_100K", "GATE_500K"];
/** 向导/筛选控件展示顺序：门槛由高到低，散户可做最后（与现有分组树一致）。 */
export const ROLLING_GROUP_UI_ORDER: readonly RollingUniverseGroup[] = ["GATE_500K", "GATE_100K", "RETAIL"];

export const ROLLING_GROUP_LABELS: Record<RollingUniverseGroup, string> = {
  RETAIL: "散户可做",
  GATE_100K: "10 万门槛",
  GATE_500K: "50 万门槛",
};
const ROLLING_DEFAULT_GROUPS: readonly RollingUniverseGroup[] = ["RETAIL"];
const ROLLING_DEFAULT_WINDOW_DAYS = 20;
export const DEFAULT_ROLLING_WINDOW_DAYS = ROLLING_DEFAULT_WINDOW_DAYS;
const ROLLING_DEFAULT_MIN_TURNOVER_YUAN = 2_000_000_000;
const ROLLING_DEFAULT_MIN_TURNOVER_YI = "20";
const ROLLING_MIN_TURNOVER_YUAN_MAX = 1_000_000_000_000_000;
const ROLLING_WINDOW_DAYS_MIN = 1;
const YI_YUAN = 100_000_000;
const CENT_YI_YUAN = 1_000_000;

export const UNIVERSE_MODE_AUTO = "auto_turnover";
const UNIVERSE_MODE_MANUAL = "symbols";

export const ROLLING_EVALUATION_NOTE = "每日收盘后评估，下一交易日开始生效（含夜盘；周五夜盘归下一交易日）。";
export const ROLLING_EVALUATION_NOTES: readonly string[] = [
  ROLLING_EVALUATION_NOTE,
  "移出品种不再新开仓，尚未成交的开仓信号会被取消或阻断；已有持仓按策略退出，平仓与保护单不受影响。清仓且无未完成订单后释放订阅。",
  "评估未生效时，维持上一份生效名单并暂停该实例全部新开仓；尚无生效名单时不会开仓。不会自动改用其他名单。",
];
export const ROLLING_PERMISSION_PREFIX = "自动跟踪只按行情数据筛选，不校验当前交易账号的交易权限。";
export const ROLLING_PERMISSION_GATE_NOTE = "所选分组包含门槛品种，请先确认账号可以交易。";
export const ROLLING_PERMISSION_NOTE = `${ROLLING_PERMISSION_PREFIX}${ROLLING_PERMISSION_GATE_NOTE}`;
export const ROLLING_CONDITION_HINT =
  "所选分组内，所有已注册且有完整行情数据的品种都参与筛选；实际运行名单受单实例最大订阅品种数配额限制，按日均成交额从高到低保留前 N 个。";
export const ROLLING_FROZEN_NOTE = "跟踪条件随策略版本冻结，在此只读。";
export const ROLLING_MODAL_SUBSCRIPTION_HINT = "启动后按每日生效名单订阅；移出品种仅允许平仓，清仓且无未完成订单后自动释放订阅。";
export const ROLLING_MODAL_CURRENT_FALLBACK = "启动后按生效名单订阅；尚无生效名单时不会开仓。";
export const ROLLING_SCAN_DISABLED_TEXT = "自动跟踪策略暂不支持参数扫描。可改用回测，或选择「手动选择」品种的策略。";
export const ROLLING_CODE_NOTE = "自动跟踪由运行环境按生效名单调度品种，代码中写死的品种不会覆盖跟踪条件。";
export const ROLLING_BACKTEST_CREATE_HINT_1 = "回测区间内按每个交易日收盘后评估的名单逐日运行；无需再选择手动品种。";
export const ROLLING_BACKTEST_CREATE_HINT_2 = "名单由历史数据逐日重建，以报告中的逐日名单为准。";
export const ROLLING_BACKTEST_DETAIL_TOOLTIP = "按回测区间历史数据逐日评估，不代表当前自动跟踪名单。";
export const ROLLING_FIELD_KEYS = {
  eligibilityGroups: "eligibility_groups",
  windowTradingDays: "window_trading_days",
  minTurnoverYi: "min_avg_turnover_yuan",
} as const;

/** 静态品种列表形态（旧 PLAN/IR 的 universe，保持原样）。 */
export interface StaticUniverse {
  mode: "symbols";
  symbols: string[];
}

export type StrategyUniverse = StaticUniverse | RollingUniversePolicy;

/** 后端规范化后的自动跟踪 policy（与 PLAN.universe 同构）。 */
export interface RollingUniversePolicy {
  mode: "auto_turnover";
  eligibility_groups: RollingUniverseGroup[];
  window_trading_days: number;
  min_avg_turnover_yuan: number;
  evaluation: "after_close";
  effective: "next_trading_day_first_session";
  removed_policy: "exit_only";
}

export const DEFAULT_ROLLING_POLICY: RollingUniversePolicy = {
  mode: "auto_turnover",
  eligibility_groups: [...ROLLING_DEFAULT_GROUPS],
  window_trading_days: ROLLING_DEFAULT_WINDOW_DAYS,
  min_avg_turnover_yuan: ROLLING_DEFAULT_MIN_TURNOVER_YUAN,
  evaluation: "after_close",
  effective: "next_trading_day_first_session",
  removed_policy: "exit_only",
};

/* ---------------- 条件草稿与金额换算 ---------------- */

export interface RollingUniverseDraftFields {
  eligibilityGroups: string[];
  windowTradingDays: string;
  minTurnoverYi: string;
}

export interface RollingUniverseFieldErrors {
  eligibilityGroups: string | null;
  windowTradingDays: string | null;
  minTurnoverYi: string | null;
}

const ROLLING_FIELD_MESSAGES = {
  eligibilityGroups: "请至少选择一个准入分组。",
  windowTradingDays: "统计窗口需为正整数。",
  minTurnoverYi: "日均成交额门槛需为大于 0 的数字。",
} as const;

export function defaultRollingUniverseFields(): RollingUniverseDraftFields {
  return {
    eligibilityGroups: [...ROLLING_DEFAULT_GROUPS],
    windowTradingDays: String(ROLLING_DEFAULT_WINDOW_DAYS),
    minTurnoverYi: ROLLING_DEFAULT_MIN_TURNOVER_YI,
  };
}

/** 按后端规范顺序过滤/去重可选准入分组；未知与空值忽略。 */
export function normalizeRollingGroups(groups: readonly string[] | null | undefined): RollingUniverseGroup[] {
  const picked = new Set<string>(groups ?? []);
  return ROLLING_GROUP_ORDER.filter((group) => picked.has(group));
}

/** 十进制“亿元”文本 → 整数元；最多两位小数、必须大于 0 且不超过上限，非法返回 null。 */
export function parseYiToYuan(value: string | number | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  const text = String(value).trim();
  if (!/^\d+(?:\.\d{1,2})?$/.test(text)) return null;
  const [integerPart, fractionPart = ""] = text.split(".");
  const yuan = BigInt(integerPart) * BigInt(YI_YUAN) + BigInt((fractionPart + "00").slice(0, 2)) * BigInt(CENT_YI_YUAN);
  if (yuan <= 0n || yuan > BigInt(ROLLING_MIN_TURNOVER_YUAN_MAX)) return null;
  const numeric = Number(yuan);
  return Number.isSafeInteger(numeric) ? numeric : null;
}

function _groupThousands(text: string): string {
  const [integerPart, fractionPart] = text.split(".");
  const grouped = integerPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return fractionPart === undefined ? grouped : `${grouped}.${fractionPart}`;
}

/** 元金额 → 亿元两位小数（千分位，如 44.89）。 */
export function formatYiFixed(yuan: string | number | null | undefined): string | null {
  if (yuan === null || yuan === undefined || yuan === "") return null;
  const numeric = Number(yuan);
  if (!Number.isFinite(numeric)) return null;
  return _groupThousands((numeric / YI_YUAN).toFixed(2));
}

/** 元金额 → 亿元紧凑文本（去掉无意义尾零，如 20 / 20.5 / 20.55）。 */
export function formatYiCompact(yuan: string | number | null | undefined): string {
  const fixed = formatYiFixed(yuan) ?? "0.00";
  const plain = fixed.replace(/,/g, "");
  const trimmed = plain.includes(".") ? plain.replace(/\.?0+$/, "") : plain;
  return _groupThousands(trimmed === "" ? "0" : trimmed);
}

/** 元金额 → 亿元两位小数 + 单位（如 “44.89 亿元”）。 */
export function formatTurnoverYi(yuan: string | number | null | undefined): string {
  const fixed = formatYiFixed(yuan);
  return fixed === null ? "金额未记录" : `${fixed} 亿元`;
}

export function groupLabel(group: string | null | undefined): string {
  if (group === "RETAIL" || group === "GATE_100K" || group === "GATE_500K") return ROLLING_GROUP_LABELS[group];
  if (group === "UNKNOWN") return "数据不足";
  return "准入分组未记录";
}

/** 后端 group_label 兜底：优先按枚举映射短标签；只有已是中文说明时才采用，避免内部枚举直出。 */
export function memberGroupLabel(group: string | null | undefined, fallback?: string | null): string {
  if (group === "RETAIL" || group === "GATE_100K" || group === "GATE_500K" || group === "UNKNOWN") return groupLabel(group);
  const text = typeof fallback === "string" ? fallback.trim() : "";
  if (text && /[\u4e00-\u9fff]/.test(text) && !/^[A-Z0-9_]+$/.test(text)) return text;
  return "准入分组未记录";
}

export function policyGroupsText(policy: Pick<RollingUniversePolicy, "eligibility_groups">): string {
  const groups = normalizeRollingGroups(policy.eligibility_groups);
  return groups.length ? groups.map((group) => ROLLING_GROUP_LABELS[group]).join("、") : "未选择准入分组";
}

export function policyIncludesGate(policy: Pick<RollingUniversePolicy, "eligibility_groups"> | null | undefined): boolean {
  if (!policy) return false;
  return normalizeRollingGroups(policy.eligibility_groups).some((group) => group !== "RETAIL");
}

/** 权限提示：包含门槛组时加重；纯散户组只保留“不校验账号权限”的前半句。 */
export function policyPermissionNote(policy: Pick<RollingUniversePolicy, "eligibility_groups"> | null | undefined): string | null {
  if (!policy) return null;
  return policyIncludesGate(policy) ? ROLLING_PERMISSION_NOTE : ROLLING_PERMISSION_PREFIX;
}

/** 条件摘要：“散户可做、10 万门槛 · 最近 20 个交易日日均成交额 ≥ 20 亿元”。 */
export function rollingPolicySummary(policy: RollingUniversePolicy): string {
  const windowDays = Number.isInteger(policy.window_trading_days) && policy.window_trading_days > 0 ? policy.window_trading_days : ROLLING_DEFAULT_WINDOW_DAYS;
  return `${policyGroupsText(policy)} · 最近 ${windowDays} 个交易日日均成交额 ≥ ${formatYiCompact(policy.min_avg_turnover_yuan)} 亿元`;
}

/** 向导确认页计划预览句：自动跟踪显式带条件摘要，执行周期/规则数由调用方传入。 */
export function rollingPlanPreviewText(policy: RollingUniversePolicy | null, parts: { evaluation: string; execution: string; ruleCount: number }): string {
  if (!policy) return "执行计划 · 自动跟踪 · 请先完善跟踪条件";
  return `执行计划 · 自动跟踪 · 准入分组 ${policyGroupsText(policy)} · 最近 ${policy.window_trading_days} 个交易日日均成交额 ≥ ${formatYiCompact(policy.min_avg_turnover_yuan)} 亿元 · 评估 ${parts.evaluation} → 执行 ${parts.execution} · 规则 ${parts.ruleCount} 条`;
}

/** 草稿字段 → 校验错误与规范化 policy；任一字段非法时 policy 为 null。 */
export function buildRollingPolicyFromFields(fields: RollingUniverseDraftFields): {
  policy: RollingUniversePolicy | null;
  errors: RollingUniverseFieldErrors;
} {
  const groups = normalizeRollingGroups(fields.eligibilityGroups);
  const windowText = fields.windowTradingDays.trim();
  const windowDays = /^\d+$/.test(windowText) ? Number(windowText) : NaN;
  const windowValid = Number.isSafeInteger(windowDays) && windowDays >= ROLLING_WINDOW_DAYS_MIN;
  const thresholdYuan = parseYiToYuan(fields.minTurnoverYi);
  const errors: RollingUniverseFieldErrors = {
    eligibilityGroups: groups.length ? null : ROLLING_FIELD_MESSAGES.eligibilityGroups,
    windowTradingDays: windowValid ? null : ROLLING_FIELD_MESSAGES.windowTradingDays,
    minTurnoverYi: thresholdYuan === null ? ROLLING_FIELD_MESSAGES.minTurnoverYi : null,
  };
  if (errors.eligibilityGroups || errors.windowTradingDays || errors.minTurnoverYi || thresholdYuan === null) {
    return { policy: null, errors };
  }
  return {
    policy: {
      mode: "auto_turnover",
      eligibility_groups: groups,
      window_trading_days: windowDays,
      min_avg_turnover_yuan: thresholdYuan,
      evaluation: "after_close",
      effective: "next_trading_day_first_session",
      removed_policy: "exit_only",
    },
    errors,
  };
}

/** 宽松读取后端 policy：只认 auto 形态，缺省字段补默认值；非 auto 返回 null。 */
export function normalizeRollingPolicy(raw: unknown): RollingUniversePolicy | null {
  if (!isRecord(raw) || raw.mode !== UNIVERSE_MODE_AUTO) return null;
  const groupsRaw = Array.isArray(raw.eligibility_groups) ? raw.eligibility_groups.filter((item): item is string => typeof item === "string") : [];
  const groups = normalizeRollingGroups(groupsRaw);
  const windowRaw = Number(raw.window_trading_days);
  const thresholdRaw = Number(raw.min_avg_turnover_yuan);
  const windowDays = Number.isSafeInteger(windowRaw) && windowRaw > 0 ? windowRaw : ROLLING_DEFAULT_WINDOW_DAYS;
  const thresholdYuan = Number.isSafeInteger(thresholdRaw) && thresholdRaw > 0 ? thresholdRaw : ROLLING_DEFAULT_MIN_TURNOVER_YUAN;
  return {
    mode: "auto_turnover",
    eligibility_groups: groups.length ? groups : [...ROLLING_DEFAULT_GROUPS],
    window_trading_days: windowDays,
    min_avg_turnover_yuan: thresholdYuan,
    evaluation: "after_close",
    effective: "next_trading_day_first_session",
    removed_policy: "exit_only",
  };
}

/** 判断 PLAN/版本/回测的 universe 是否为自动跟踪（缺失或非对象一律不是）。 */
export function isAutoUniverse(universe: unknown): universe is RollingUniversePolicy {
  return isRecord(universe) && universe.mode === UNIVERSE_MODE_AUTO;
}

export function isAutoPlan(plan: unknown): boolean {
  return isRecord(plan) && isAutoUniverse(plan.universe);
}

/** 从 PLAN 或版本快照取自动跟踪 policy；手动/缺失返回 null。 */
export function autoPolicyOfPlan(plan: unknown): RollingUniversePolicy | null {
  if (!isRecord(plan) || !isRecord(plan.universe)) return null;
  return normalizeRollingPolicy(plan.universe);
}

/** 静态 universe 的 symbols；自动跟踪返回空数组，不把动态名单当静态输入。 */
export function staticUniverseSymbols(universe: unknown): string[] {
  if (!isRecord(universe) || universe.mode !== UNIVERSE_MODE_MANUAL || !Array.isArray(universe.symbols)) return [];
  return universe.symbols.filter((item): item is string => typeof item === "string" && item.trim() !== "");
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function asString(value: unknown): string | null {
  return typeof value === "string" && value.trim() !== "" ? value.trim() : null;
}

export function asNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

export function asStringList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === "string" && item.trim() !== "");
}

/* ---------------- 参考名单预览（POST /api/universe/preview） ---------------- */

export interface RollingPreviewMember {
  symbol: string;
  name?: string | null;
  group?: string | null;
  group_label?: string | null;
  avg_turnover_yuan?: string | number | null;
  total_turnover_yuan?: string | number | null;
  observed_days?: number | null;
  window_start_day?: string | null;
  window_end_day?: string | null;
}

export interface RollingPreviewExclusion {
  symbol: string;
  name?: string | null;
  reason_code?: string | null;
  reason_text?: string | null;
  missing_days?: string[] | null;
}

export interface RollingPreviewCounts {
  registered?: number | null;
  in_selected_groups?: number | null;
  evaluated?: number | null;
  members?: number | null;
  excluded?: number | null;
}

export interface RollingPreviewResponse {
  policy?: RollingUniversePolicy | null;
  policy_hash?: string | null;
  as_of_trading_day?: string | null;
  effective_trading_day?: string | null;
  evaluated_at?: string | null;
  catalog_digest?: string | null;
  input_digest?: string | null;
  snapshot_hash?: string | null;
  source?: string | null;
  members?: RollingPreviewMember[];
  exclusions?: RollingPreviewExclusion[];
  counts?: RollingPreviewCounts;
  /** 当前用户的单实例订阅品种数配额上限；members 已按排名截取前 N 个。 */
  member_limit?: number | null;
  /** 截取前符合全部跟踪条件的品种数（未受配额限制的原始合格数）。 */
  qualified_member_count?: number | null;
  /** 可选的新鲜度标记；后端未返回时由页面加载日期推断是否跨日过期。 */
  stale?: boolean;
  expired?: boolean;
  is_stale?: boolean;
  latest_finalized_day?: string | null;
}

export type RollingPreviewErrorKind = "not_ready" | "unavailable";

export interface RollingPreviewError {
  kind: RollingPreviewErrorKind;
  message?: string | null;
}

export type RollingPreviewState = "idle" | "loading" | "refreshing" | "ready" | "empty" | "dirty" | "expired" | "error" | "error_stale" | "not_ready";

export interface RollingPreviewStateInput {
  preview: RollingPreviewResponse | null;
  loading: boolean;
  error: RollingPreviewError | null;
  dirty: boolean;
  expired: boolean;
}

/** 参考名单展示状态：加载/就绪/空/修改后旧数据/过期/错误/未生成。 */
export function rollingPreviewState(input: RollingPreviewStateInput): RollingPreviewState {
  const { preview, loading, error, dirty, expired } = input;
  if (loading) return preview ? "refreshing" : "loading";
  if (error?.kind === "not_ready") return preview ? "dirty" : "not_ready";
  if (error) return preview ? "error_stale" : "error";
  if (!preview) return "idle";
  if (expired) return "expired";
  if (dirty) return "dirty";
  return (preview.members?.length ?? 0) > 0 ? "ready" : "empty";
}

export function previewMembers(preview: RollingPreviewResponse | null | undefined): RollingPreviewMember[] {
  return Array.isArray(preview?.members) ? preview.members : [];
}

export function previewExclusions(preview: RollingPreviewResponse | null | undefined): RollingPreviewExclusion[] {
  return Array.isArray(preview?.exclusions) ? preview.exclusions : [];
}

export function previewWindowDays(preview: RollingPreviewResponse | null | undefined, fallback = ROLLING_DEFAULT_WINDOW_DAYS): number {
  const days = preview?.policy?.window_trading_days;
  return typeof days === "number" && Number.isInteger(days) && days > 0 ? days : fallback;
}

/** “数据截至 2026-12-25 收盘 · 更新于 14:02:11”；缺失段省略，不回退为 `-`。 */
export function previewMetaLine(preview: RollingPreviewResponse | null | undefined): string {
  if (!preview) return "";
  const parts: string[] = [];
  const asOf = asString(preview.as_of_trading_day);
  if (asOf) parts.push(`数据截至 ${asOf} 收盘`);
  const updated = previewUpdatedTime(preview.evaluated_at);
  if (updated) parts.push(`更新于 ${updated}`);
  return parts.join(" · ");
}

/** ISO 时间 → 本地 HH:mm:ss；缺失/非法返回 null（不显示假时间）。 */
export function previewUpdatedTime(value: string | null | undefined): string | null {
  if (!value) return null;
  const formatted = localReceiveTime(value, { seconds: true });
  const match = formatted.match(/^\d{4}-\d{2}-\d{2} (\d{2}:\d{2}:\d{2})$/);
  return match?.[1] ?? null;
}

export function previewSummaryText(preview: RollingPreviewResponse, fallbackWindow = ROLLING_DEFAULT_WINDOW_DAYS): string {
  const count = previewMembers(preview).length;
  const days = previewWindowDays(preview, fallbackWindow);
  const qualified = asNumber(preview.qualified_member_count) ?? count;
  const limit = asNumber(preview.member_limit);
  if (limit !== null && qualified > count) {
    return `共 ${qualified} 个品种符合条件；受单实例订阅品种数配额上限 ${limit} 个限制，按最近 ${days} 个交易日日均成交额从高到低保留前 ${count} 个。`;
  }
  return `共 ${count} 个品种符合条件，按最近 ${days} 个交易日日均成交额从高到低排列。`;
}

export function previewTurnoverHeader(windowDays: number): string {
  return `最近 ${windowDays} 个交易日日均成交额（亿元）`;
}

export function previewMemberTurnover(preview: RollingPreviewResponse | null | undefined, member: RollingPreviewMember): string {
  const avg = member.avg_turnover_yuan;
  if (avg !== null && avg !== undefined && avg !== "") {
    const fixed = formatYiFixed(avg);
    if (fixed !== null) return fixed;
  }
  const total = asNumber(member.total_turnover_yuan);
  const days = previewWindowDays(preview);
  if (total !== null && days > 0) return formatYiFixed(total / days) ?? "金额未记录";
  return "金额未记录";
}

export function previewExpiredTitle(preview: RollingPreviewResponse): string {
  const asOf = asString(preview.as_of_trading_day);
  return asOf ? `参考名单已过期（数据截至 ${asOf}）。` : "参考名单已过期。";
}

/** 是否跨日/被后端标记为过期；用加载当日与当前日期比较，避免用自然日猜测交易日。 */
export function isPreviewExpired(
  preview: RollingPreviewResponse | null | undefined,
  fetchedOnDate: string | null | undefined,
  todayDate: string = localDateKey(),
): boolean {
  if (!preview) return false;
  if (preview.stale === true || preview.expired === true || preview.is_stale === true) return true;
  const latest = asString(preview.latest_finalized_day);
  const asOf = asString(preview.as_of_trading_day);
  if (latest && asOf && latest > asOf) return true;
  return Boolean(fetchedOnDate && fetchedOnDate !== todayDate);
}

export function localDateKey(date: Date = new Date()): string {
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** 确认页参考名单摘要：不可用/条件已改时明确“不影响创建”，不展示旧数据当最新。 */
export function previewConfirmText(
  preview: RollingPreviewResponse | null | undefined,
  options: { loading: boolean; error: RollingPreviewError | null; dirty: boolean },
): string {
  if (!preview || options.loading || options.error || options.dirty) return "暂未取得参考名单，不影响创建";
  const asOf = asString(preview.as_of_trading_day);
  if (!asOf) return "暂未取得参考名单，不影响创建";
  return `${previewMembers(preview).length} 个（截至 ${asOf}，仅供参考，以生效名单为准）`;
}

/* ---------------- 参考名单文案常量（组件/测试共用，避免散落） ---------------- */

export const PREVIEW_COPY = {
  title: "参考名单",
  trialTag: "按当前条件试算",
  refresh: "更新参考名单",
  computing: "正在计算参考名单…",
  emptyTitle: "当前条件下没有符合条件的品种。",
  emptyHint: "仍可创建自动跟踪策略；名单为空时不会新开仓。",
  notReadyTitle: "参考名单尚未生成。",
  notReadyHint: "创建后将在首次评估成功时生成名单，并自下一交易日起生效；此前不会新开仓。",
  errorTitle: "参考名单加载失败，暂时无法预览。",
  errorHint: "可重试；仍可继续创建，创建后由系统自动评估。",
  retry: "重试",
  dirty: "条件已修改，以下为修改前的参考名单。",
  expiredHint: "以下名单可能已变化，以生效后的名单为准。",
  staleResult: "上次成功结果，可能已过期。",
  excludedTitle: "因数据不足未纳入",
  emptyCell: "无",
} as const;
