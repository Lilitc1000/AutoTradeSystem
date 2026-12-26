/** 自动跟踪实例名单与版本分组的共享纯函数（策略详情/监控/实例弹窗）。
 *
 *  只消费 GET /api/strategies/instances/{id}/universe 与策略版本上的自动跟踪字段；
 *  分组只信 active/exit_only/staged/released，不由订阅或空列表推导释放。
 *  不依赖 Vue/DOM，可直接单测。
 */

import { localReceiveTime } from "./time_display";
import {
  ROLLING_MODAL_CURRENT_FALLBACK,
  UNIVERSE_MODE_AUTO,
  asString,
  asStringList,
  autoPolicyOfPlan,
  formatYiFixed,
  isAutoPlan,
  isRecord,
  memberGroupLabel,
  normalizeRollingPolicy,
  previewUpdatedTime,
  type RollingUniversePolicy,
} from "./rollingUniverse";

/* ---------------- 实例跟踪名单（GET /api/strategies/instances/{id}/universe） ---------------- */

export interface InstanceUniverseMemberRaw {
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

export interface InstanceUniverseApplicationRaw {
  id?: number | null;
  status?: string | null;
  snapshot_id?: number | null;
  policy_hash?: string | null;
  as_of_trading_day?: string | null;
  effective_trading_day?: string | null;
  target_members?: string[] | null;
  deferred_members?: string[] | null;
  applied_active?: string[] | null;
  applied_exit_only?: string[] | null;
  reason?: string | null;
  error?: string | null;
  staged_at?: string | null;
  applied_at?: string | null;
  created_at?: string | null;
  members?: InstanceUniverseMemberRaw[] | null;
  scores?: { symbol?: string; total_turnover_yuan?: string | number | null; observed_days?: number | null }[] | null;
  entered?: string[] | null;
  removed?: string[] | null;
  exit_only_reasons?: Record<string, string> | null;
}

export interface InstanceUniverseReleaseRaw {
  symbol: string;
  removed_effective_day?: string | null;
  released_at?: string | null;
  reason?: string | null;
}

export interface InstanceUniverseResponse {
  instance_id: string;
  universe_mode: string;
  policy: RollingUniversePolicy | null;
  policy_hash?: string | null;
  active: string[];
  exit_only: string[];
  staged: string[];
  entry_blocked: boolean;
  entry_blocked_reason?: string | null;
  current: InstanceUniverseApplicationRaw | null;
  pending: InstanceUniverseApplicationRaw | null;
  released: InstanceUniverseReleaseRaw[];
  subscriptions?: { symbol: string; interval: string }[];
  revision?: number;
  last_evaluated_for?: string | null;
  initialized_at?: string | null;
  initial_seed_allowed?: boolean;
}

export interface InstanceUniverseMemberView {
  symbol: string;
  name: string | null;
  group: string | null;
  groupLabel: string;
  avgTurnoverYi: string | null;
}

export interface InstanceUniverseExitOnlyView extends InstanceUniverseMemberView {
  reasonText: string;
}

export interface InstanceUniversePendingView {
  effectiveDay: string | null;
  asOfDay: string | null;
  entered: string[];
  removed: string[];
}

export interface InstanceUniverseReleasedView {
  symbol: string;
  releasedAt: string | null;
  removedEffectiveDay: string | null;
}

export interface InstanceUniverseView {
  policy: RollingUniversePolicy | null;
  hasCurrent: boolean;
  active: InstanceUniverseMemberView[];
  exitOnly: InstanceUniverseExitOnlyView[];
  pending: InstanceUniversePendingView | null;
  released: InstanceUniverseReleasedView[];
  blocked: boolean;
  blockedReasonText: string | null;
  currentEffectiveDay: string | null;
  currentAsOfDay: string | null;
  currentAppliedAt: string | null;
  pendingEffectiveDay: string | null;
}

export const MONITOR_COPY = {
  title: "跟踪名单",
  currentTag: "当前生效名单",
  activeTag: "生效中",
  exitOnlyTag: "仅平仓",
  exitOnlyTitle: "仅平仓（退出中）",
  exitOnlyHint: "不再新开仓，尚未成交的开仓信号会被取消或阻断；已有持仓按策略退出，平仓与保护单不受影响。清仓且无未完成订单后自动释放订阅。",
  exitOnlyProgress: "退出中：等待持仓退出与未完成订单结束。",
  exitOnlyDefaultReason: "本次评估未再符合条件。",
  exitOnlyDataReason: "行情数据不足，本次移出。",
  releasedTitle: "已移出",
  releasedTag: "订阅已释放",
  pendingPrefix: "下一交易日生效",
  pendingHint: "以下调整将在下一交易日生效；生效前仍按当前名单执行。",
  blockedWithCurrent: "本次名单评估未生效，已暂停该实例的全部新开仓。",
  blockedNoCurrent: "尚无生效名单，已暂停新开仓。首次评估成功后，名单将自下一交易日起生效；此前不会开仓。",
  emptyTitle: "当前没有符合条件的品种。",
  emptyHint: "该实例不会新开仓；已有持仓继续按策略退出。",
  loadError: "跟踪名单加载失败，暂时无法确认当前名单。",
  staleHint: "上次成功数据可能已过期。",
  retry: "重试",
  refresh: "刷新",
  loading: "正在加载跟踪名单…",
} as const;

function _memberMetadata(application: InstanceUniverseApplicationRaw | null | undefined): Map<string, InstanceUniverseMemberRaw> {
  const map = new Map<string, InstanceUniverseMemberRaw>();
  for (const member of application?.members ?? []) {
    if (member && typeof member.symbol === "string" && member.symbol.trim()) map.set(member.symbol, member);
  }
  return map;
}

function _memberView(symbol: string, meta: InstanceUniverseMemberRaw | undefined): InstanceUniverseMemberView {
  const name = asString(meta?.name);
  const group = asString(meta?.group) ?? asString(meta?.group_label);
  const avg = meta?.avg_turnover_yuan;
  const avgYi = avg !== null && avg !== undefined && avg !== "" ? formatYiFixed(avg) : null;
  return { symbol, name, group, groupLabel: memberGroupLabel(asString(meta?.group), asString(meta?.group_label)), avgTurnoverYi: avgYi };
}

/** 全局失败原因码 → 可读结论（不展示内部码）。 */
export function blockedReasonText(reason: string | null | undefined, hasCurrent: boolean): string {
  const code = asString(reason);
  if (!code) return hasCurrent ? "名单评估未生效" : "尚无生效名单";
  const upper = code.toUpperCase();
  if (upper.includes("SNAPSHOT_MISSING")) return hasCurrent ? "名单快照缺失" : "尚无生效名单";
  if (upper.includes("SYNC_REQUIRED")) return "名单同步未完成";
  if (upper.includes("DATA")) return "行情数据不可用";
  if (upper.includes("BLOCKED")) return "名单评估未生效";
  return "名单评估未生效";
}

function exitOnlyReasonText(rawCode?: string | null): string {
  const code = asString(rawCode)?.toUpperCase() ?? "";
  if (code.includes("DATA") || code.includes("HISTORY") || code.includes("MISSING") || code.includes("INVALID")) {
    return MONITOR_COPY.exitOnlyDataReason;
  }
  return MONITOR_COPY.exitOnlyDefaultReason;
}

function _uniqueSymbols(...lists: (readonly unknown[] | null | undefined)[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const list of lists) {
    for (const item of list ?? []) {
      const symbol = typeof item === "string" ? item.trim() : isRecord(item) && typeof item.symbol === "string" ? item.symbol.trim() : "";
      if (symbol && !seen.has(symbol)) {
        seen.add(symbol);
        out.push(symbol);
      }
    }
  }
  return out;
}

/** 把接口原始状态分桶为监控展示数据；只读 active/exit_only/staged/pending/released，不推导释放。 */
export function buildInstanceUniverseView(
  universe: InstanceUniverseResponse | null | undefined,
  fallbackPolicy?: RollingUniversePolicy | null,
): InstanceUniverseView {
  const policy = normalizeRollingPolicy(universe?.policy) ?? fallbackPolicy ?? null;
  if (!universe) {
    return {
      policy,
      hasCurrent: false,
      active: [],
      exitOnly: [],
      pending: null,
      released: [],
      blocked: false,
      blockedReasonText: null,
      currentEffectiveDay: null,
      currentAsOfDay: null,
      currentAppliedAt: null,
      pendingEffectiveDay: null,
    };
  }
  const activeSymbols = _uniqueSymbols(asStringList(universe.active), asStringList(universe.current?.applied_active));
  const exitOnlySymbols = _uniqueSymbols(asStringList(universe.exit_only), asStringList(universe.current?.applied_exit_only));
  const pendingRaw = universe.pending ?? null;
  const pendingStatus = asString(pendingRaw?.status);
  const blocked = universe.entry_blocked === true;
  const canShowPending = !blocked && (!pendingStatus || pendingStatus === "PENDING");
  const stagedSymbols = canShowPending ? asStringList(universe.staged) : [];
  const pendingActive = Array.isArray(pendingRaw?.entered) ? asStringList(pendingRaw.entered) : asStringList(pendingRaw?.target_members);
  const pendingEntered = _uniqueSymbols(pendingActive.length ? pendingActive : stagedSymbols);
  const pendingRemoved = _uniqueSymbols(asStringList(pendingRaw?.removed));
  let pending: InstanceUniversePendingView | null = null;
  if (canShowPending && (pendingRaw !== null || pendingEntered.length > 0 || pendingRemoved.length > 0)) {
    pending = {
      effectiveDay: asString(pendingRaw?.effective_trading_day),
      asOfDay: asString(pendingRaw?.as_of_trading_day),
      entered: pendingEntered.filter((symbol) => !activeSymbols.includes(symbol)),
      removed: pendingRemoved,
    };
    if (!pending.entered.length && !pending.removed.length) pending = null;
  }

  const currentMeta = _memberMetadata(universe.current);
  const pendingMeta = _memberMetadata(pendingRaw);
  const metaFor = (symbol: string): InstanceUniverseMemberRaw | undefined => currentMeta.get(symbol) ?? pendingMeta.get(symbol);
  const activeSet = new Set(activeSymbols);
  const active: InstanceUniverseMemberView[] = activeSymbols.map((symbol) => _memberView(symbol, metaFor(symbol)));
  // 当前“仅平仓”是 current 应用的结果，原因优先取 current.exit_only_reasons；
  // pending 的 exit_only_reasons 属于尚未生效的移出（仍在 active 中），只作回退。
  const exitOnlyReasonCode = (symbol: string): string | null => {
    const fromCurrent = universe.current?.exit_only_reasons?.[symbol];
    if (typeof fromCurrent === "string" && fromCurrent.trim()) return fromCurrent;
    const fromPending = pendingRaw?.exit_only_reasons?.[symbol];
    return typeof fromPending === "string" && fromPending.trim() ? fromPending : null;
  };
  const exitOnly: InstanceUniverseExitOnlyView[] = exitOnlySymbols.map((symbol) => ({
    ..._memberView(symbol, metaFor(symbol)),
    reasonText: exitOnlyReasonText(exitOnlyReasonCode(symbol)),
  }));
  // 仅 released[] 是订阅已释放的确认；已回到 active/exit-only 的条目不重复进“已移出”。
  const currentSymbols = new Set([...activeSet, ...exitOnlySymbols]);
  const released: InstanceUniverseReleasedView[] = [];
  for (const item of universe.released ?? []) {
    const symbol = typeof item?.symbol === "string" ? item.symbol.trim() : "";
    if (!symbol || currentSymbols.has(symbol)) continue;
    if (released.some((row) => row.symbol === symbol)) continue;
    released.push({
      symbol,
      releasedAt: asString(item.released_at),
      removedEffectiveDay: asString(item.removed_effective_day),
    });
  }
  const hasCurrent = universe.current !== null && universe.current !== undefined;
  return {
    policy,
    hasCurrent,
    active,
    exitOnly,
    pending,
    released,
    blocked,
    blockedReasonText: blocked ? blockedReasonText(universe.entry_blocked_reason, hasCurrent) : null,
    currentEffectiveDay: asString(universe.current?.effective_trading_day),
    currentAsOfDay: asString(universe.current?.as_of_trading_day),
    currentAppliedAt: asString(universe.current?.applied_at),
    pendingEffectiveDay: pending?.effectiveDay ?? null,
  };
}

/** 名单为空且无被移出持仓时的合法空态（仍需保留已释放/待生效分块）。 */
export function isInstanceUniverseEmpty(view: InstanceUniverseView, universe: InstanceUniverseResponse | null | undefined): boolean {
  return Boolean(universe?.current) && view.active.length === 0 && view.exitOnly.length === 0 && view.pending === null;
}

/** “自 2026-12-29 起生效 · 数据截至 2026-12-25 收盘”；缺失段省略。 */
export function instanceEffectiveText(view: InstanceUniverseView): string {
  const parts: string[] = [];
  if (view.currentEffectiveDay) parts.push(`自 ${view.currentEffectiveDay} 起生效`);
  if (view.currentAsOfDay) parts.push(`数据截至 ${view.currentAsOfDay} 收盘`);
  return parts.join(" · ");
}

/** “更新于 14:02:11”；缺失返回 null。 */
export function instanceUpdatedText(view: InstanceUniverseView): string | null {
  const time = previewUpdatedTime(view.currentAppliedAt);
  return time ? `更新于 ${time}` : null;
}

/** 已释放时间 “2026-12-30 14:52”（本地时间，省略秒）；缺失返回“时间未知”。 */
export function releasedTimeText(value: string | null | undefined): string {
  if (!value) return "时间未知";
  const text = localReceiveTime(value);
  return text === "未知" ? "时间未知" : text;
}

export function releasedLine(member: InstanceUniverseReleasedView): string {
  return `已移出 · 订阅已释放（${releasedTimeText(member.releasedAt)}）`;
}

export function pendingTitle(day: string | null | undefined): string {
  return day ? `下一交易日生效（${day}）` : MONITOR_COPY.pendingPrefix;
}

/** 实例监控行内摘要：“自动跟踪 · 当前 12 个品种”（评估未生效时追加状态）。 */
export function instanceRowSummaryText(view: InstanceUniverseView | null | undefined): string {
  if (!view) return "自动跟踪";
  const count = view.active.length;
  const suffix = view.blocked ? " · 评估未生效" : "";
  return `自动跟踪 · 当前 ${count} 个品种${suffix}`;
}

/** 策略详情头部摘要：有实例名单状态用当前生效数，否则用评估时点说明。 */
export function autoStrategySummaryText(instanceViews: (InstanceUniverseView | null | undefined)[], hasInstances: boolean): string {
  if (!hasInstances) return "自动跟踪 · 每日收盘后评估";
  const first = instanceViews.find((view): view is InstanceUniverseView => Boolean(view));
  if (!first) return "自动跟踪 · 每日收盘后评估";
  return `自动跟踪 · 当前生效 ${first.active.length} 个品种`;
}

/** 新建实例弹窗“当前生效名单”摘要：按同 policy 的已有实例读取，取不到给启动说明。 */
export function modalCurrentMembersText(
  instances: { instance_id: string; universe_mode?: string | null }[],
  views: Record<string, InstanceUniverseView>,
  policy: RollingUniversePolicy | null,
): string {
  if (!policy) return ROLLING_MODAL_CURRENT_FALLBACK;
  const policyKey = JSON.stringify(policy);
  for (const instance of instances) {
    if (instance.universe_mode !== UNIVERSE_MODE_AUTO) continue;
    const view = views[instance.instance_id];
    if (!view?.hasCurrent || !view.policy) continue;
    if (JSON.stringify(view.policy) !== policyKey) continue;
    const effective = view.currentEffectiveDay ? `（自 ${view.currentEffectiveDay} 起生效）` : "";
    return `当前生效名单：${view.active.length} 个品种${effective}`;
  }
  return ROLLING_MODAL_CURRENT_FALLBACK;
}

export function policyForVersion(
  version: { plan?: unknown; universe_mode?: string | null; universe_policy?: RollingUniversePolicy | null } | null | undefined,
): RollingUniversePolicy | null {
  if (!version) return null;
  return autoPolicyOfPlan(version.plan) ?? (version.universe_mode === UNIVERSE_MODE_AUTO ? normalizeRollingPolicy(version.universe_policy) : null);
}

export function isAutoVersion(version: { plan?: unknown; universe_mode?: string | null } | null | undefined): boolean {
  if (!version) return false;
  return version.universe_mode === UNIVERSE_MODE_AUTO || isAutoPlan(version.plan);
}
