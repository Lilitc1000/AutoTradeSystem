/** 回测自动跟踪（rolling universe）展示纯函数。
 *
 *  职责：从回测任务/报告/逐日名单响应提取自动跟踪摘要、逐日成员与变更、
 *  图表品种并集及失败文案；字段全部来自后端契约，缺失时显式降级，不补造。
 *
 *  约束：
 *  - 旧任务缺 `universe_mode` 等新字段一律按手动任务处理，不推断为自动跟踪；
 *  - 自动任务摘要不使用 `-`/空品种串；数据未就绪写“名单生成中”，失败保留“自动跟踪”；
 *  - 逐日名单只展示历史重建结果，并明确移出仅代表不再新开仓，不暗示真实持仓退出。
 */

import {
  asNumber,
  asString,
  asStringList,
  formatYiFixed,
  groupLabel,
  isAutoUniverse,
  isRecord,
  normalizeRollingPolicy,
  ROLLING_BACKTEST_DETAIL_TOOLTIP,
  type RollingUniversePolicy,
} from "./rollingUniverse";

/** run.universe_summary / report.config.universe 的实际摘要形状（旧字段保持可选）。
 *  - READY：计数 + 并集 + degraded/blocked 统计；
 *  - GENERATING（PENDING/RUNNING）/ UNAVAILABLE（失败/取消）：计数为 null，靠 state/status 兜底文案。 */
export interface BacktestUniverseSummary {
  state?: "READY" | "GENERATING" | "UNAVAILABLE" | string | null;
  ready?: boolean | null;
  label?: string | null;
  error?: string | null;
  policy_hash?: string | null;
  timeline_hash?: string | null;
  member_union?: string[] | null;
  member_union_count?: number | null;
  candidate_union_count?: number | null;
  adjustment_count?: number | null;
  blocked_windows?: unknown;
  blocked_day_count?: number | null;
  degraded_days?: unknown;
  degraded_day_count?: number | null;
  zero_member_days?: string[] | null;
  evaluated_days?: number | null;
  trading_day_count?: number | null;
}

/** 运行中/待运行提示（列表、取消、对比共用）。 */
const BACKTEST_AUTO_PENDING_TEXT = "自动跟踪 · 名单生成中";
const BACKTEST_AUTO_FALLBACK_TEXT = "自动跟踪";
export const BACKTEST_AUTO_EMPTY_CHART_TEXT = "回测区间内没有可显示品种。";
export const BACKTEST_TIMELINE_TOOLTIP = ROLLING_BACKTEST_DETAIL_TOOLTIP;

export const TIMELINE_COPY = {
  title: "跟踪名单",
  description: "按回测区间内的历史数据逐日评估；以下名单与当前条件试算结果可能不同。",
  onlyAdjusted: "仅看有调整的交易日",
  colEffective: "生效日期",
  colAsOf: "评估日期",
  colCount: "品种数",
  colEntered: "新纳入",
  colRemoved: "移出",
  colMembers: "名单",
  allEmpty: "回测区间内名单始终为空。",
  zeroDay: "该交易日名单为空，当日不会新开仓。",
  notApplicable: "不适用（历史任务未记录）",
  pending: "名单生成中，任务完成后可查看逐日名单。",
  failed: "任务未成功完成，未生成逐日名单。",
  loading: "正在加载逐日名单…",
  loadError: "跟踪名单加载失败。",
  retry: "重试",
  noChanges: "回测区间内名单无调整。",
  noChangesHint: "关闭「仅看有调整的交易日」可查看每个交易日的名单。",
  viewMembers: "查看",
  hideMembers: "收起",
  exitOnlySuffix: "（仅平仓）",
  exitOnlyNote: "移出仅表示不再新开仓，不表示真实持仓已经退出。",
  blockedNote: "评估未生效：当日不开新仓，沿用上一份生效名单。",
  degradedNote: "行情数据不足：当日沿用上一份名单，下一交易日暂停新开仓。",
  blockedTag: "评估未生效",
  degradedTag: "数据不足",
  emptyCell: "无",
  memberSymbol: "品种",
  memberGroup: "准入分组",
  memberTurnover: "当日日均成交额（亿元）",
} as const;

function _record(value: unknown): Record<string, unknown> | null {
  return isRecord(value) ? value : null;
}

function _runRecord(run: unknown): Record<string, unknown> {
  return _record(run) ?? {};
}

function _reportConfig(report: unknown): Record<string, unknown> | null {
  const rec = _record(report);
  return rec ? _record(rec.config) : null;
}

function _reportSummary(report: unknown): Record<string, unknown> | null {
  const rec = _record(report);
  if (!rec) return null;
  const config = _record(rec.config);
  return _record(rec.universe_summary) ?? _record(config?.universe_summary) ?? _record(rec.universe) ?? _record(config?.universe) ?? null;
}

/** 任务是否为自动跟踪：只认显式模式/策略字段，旧任务缺字段按手动处理。 */
export function runUniverseAuto(run: unknown, report?: unknown): boolean {
  const rec = _runRecord(run);
  const mode = asString(rec.universe_mode);
  if (mode === "auto_turnover") return true;
  if (mode === "symbols" || mode === "manual") return false;
  if (isAutoUniverse(rec.universe_policy)) return true;
  if (rec.universe_summary !== null && rec.universe_summary !== undefined) return true;
  const config = _reportConfig(report);
  if (config && isAutoUniverse(config.universe_policy)) return true;
  const reportRec = _record(report);
  if (reportRec && isAutoUniverse(reportRec.universe_policy)) return true;
  return false;
}

export function runUniversePolicy(run: unknown, report?: unknown): RollingUniversePolicy | null {
  const rec = _runRecord(run);
  const direct = normalizeRollingPolicy(rec.universe_policy);
  if (direct) return direct;
  const reportRec = _record(report);
  const config = _reportConfig(report);
  return normalizeRollingPolicy(config?.universe_policy) ?? normalizeRollingPolicy(reportRec?.universe_policy);
}

function _summaryOf(run: unknown, report?: unknown): Record<string, unknown> | null {
  const rec = _runRecord(run);
  return _record(rec.universe_summary) ?? _reportSummary(report);
}

function _firstNumber(sources: (Record<string, unknown> | null)[], keys: string[]): number | null {
  for (const source of sources) {
    if (!source) continue;
    for (const key of keys) {
      const value = asNumber(source[key]);
      if (value !== null) return value;
    }
  }
  return null;
}

function _firstString(sources: (Record<string, unknown> | null)[], keys: string[]): string | null {
  for (const source of sources) {
    if (!source) continue;
    for (const key of keys) {
      const value = asString(source[key]);
      if (value) return value;
    }
  }
  return null;
}

function _runStatus(run: unknown): string {
  return asString(_runRecord(run).status) ?? "";
}

export interface BacktestUniverseHeader {
  auto: boolean;
  ready: boolean;
  memberUnionCount: number | null;
  adjustmentCount: number | null;
  timelineHash: string | null;
  text: string;
}

/** 列表/详情头部摘要：自动任务输出“自动跟踪 · N 个品种 · M 次调整”。 */
export function backtestUniverseHeader(run: unknown, timeline?: BacktestUniverseTimeline | null, report?: unknown): BacktestUniverseHeader {
  if (!runUniverseAuto(run, report)) {
    return { auto: false, ready: false, memberUnionCount: null, adjustmentCount: null, timelineHash: null, text: "" };
  }
  const summary = _summaryOf(run, report);
  const rec = _runRecord(run);
  const config = _reportConfig(report);
  const sources = [summary, _record(rec.universe), _record(config?.universe)];
  let unionCount = _firstNumber(sources, ["member_union_count"]);
  let adjustmentCount = _firstNumber(sources, ["adjustment_count"]);
  if (unionCount === null) {
    const unionRaw = summary?.member_union;
    if (Array.isArray(unionRaw)) unionCount = asStringList(unionRaw).length;
  }
  if (unionCount === null && timeline) unionCount = timeline.memberUnionCount;
  if (adjustmentCount === null && timeline) adjustmentCount = timeline.adjustmentCount;
  const ready = unionCount !== null && adjustmentCount !== null;
  let text: string;
  if (ready) {
    text = `自动跟踪 · ${unionCount} 个品种 · ${adjustmentCount} 次调整`;
  } else {
    const status = _runStatus(run);
    text = status === "PENDING" || status === "RUNNING" ? BACKTEST_AUTO_PENDING_TEXT : BACKTEST_AUTO_FALLBACK_TEXT;
  }
  return {
    auto: true,
    ready,
    memberUnionCount: unionCount,
    adjustmentCount,
    timelineHash: _firstString(sources, ["timeline_hash"]) ?? _firstString([rec], ["timeline_hash"]),
    text,
  };
}

/** 取消确认/对比/列表的“品种”摘要：自动用统计摘要，手动保留逗号代码列表。 */
export function runUniverseSummaryText(run: unknown, report?: unknown): string {
  if (runUniverseAuto(run, report)) return backtestUniverseHeader(run, null, report).text;
  const universe = _runRecord(run).universe;
  return Array.isArray(universe) ? universe.filter((item): item is string => typeof item === "string").join(", ") : "";
}

/** 列表/对比行使用：手动空列表保留旧占位 `-`，自动任务绝不显示 `-`。 */
export function runUniverseRowText(run: unknown, report?: unknown): string {
  if (runUniverseAuto(run, report)) return runUniverseSummaryText(run, report);
  return runUniverseSummaryText(run, report) || "-";
}

/** 自动回测创建失败文案映射；非自动返回 null 走原有错误处理。 */
export function backtestAutoCreateErrorText(error: unknown, auto: boolean): string | null {
  if (!auto) return null;
  const rec = _record(error);
  const code = rec ? asString(rec.code) : null;
  const status = rec ? asNumber(rec.status) : null;
  const message = error instanceof Error ? error.message : rec ? asString(rec.message) : null;
  if (code === "ROLLING_BACKTEST_RANGE_REQUIRED") return "请选择回测起止日期。";
  if (code === "UNIVERSE_NO_EVALUABLE_DAY") return "所选区间内无法生成自动跟踪名单，请调整起止日期或检查历史数据后重试。";
  if (code === "ROLLING_BACKTEST_MEMORY_LIMIT") return "回测区间内名单与行情数据超出内存预算，请缩短回测区间后重试。";
  if (code === "UNIVERSE_SYMBOLS_FORBIDDEN") return "自动跟踪回测不接受手动品种列表，请刷新后重试。";
  if (code && (code.startsWith("UNIVERSE_") || code.startsWith("ROLLING_BACKTEST_"))) {
    return "所选区间内无法生成自动跟踪名单，请调整起止日期或检查历史数据后重试。";
  }
  if (status === 422 && message && /UNIVERSE_|ROLLING_BACKTEST|universe|名单|起止日期/.test(message)) {
    return "所选区间内无法生成自动跟踪名单，请调整起止日期或检查历史数据后重试。";
  }
  return null;
}

/* ---------------- 逐日名单（GET /api/backtest/runs/{run_id}/universe） ---------------- */

export interface BacktestUniverseMember {
  symbol: string;
  name: string | null;
  group: string | null;
  groupLabel: string;
  /** 亿元两位小数字符串；缺失为 null（显示“金额未记录”）。 */
  avgTurnoverYi: string | null;
  totalTurnoverYuan: string | null;
  observedDays: number | null;
}

export interface BacktestUniverseDay {
  effectiveDay: string | null;
  asOfDay: string | null;
  members: BacktestUniverseMember[];
  entered: string[];
  removed: string[];
  blocked: boolean;
  degraded: boolean;
  reasonText: string | null;
}

export interface BacktestUniverseTimeline {
  ready: boolean;
  runId: string | null;
  policy: RollingUniversePolicy | null;
  policyHash: string | null;
  timelineHash: string | null;
  memberUnion: string[];
  memberUnionCount: number;
  adjustmentCount: number;
  blockedDays: string[];
  degradedDays: string[];
  days: BacktestUniverseDay[];
}

function _dateOnly(value: unknown): string | null {
  const text = asString(value);
  if (!text) return null;
  const match = text.match(/^(\d{4}-\d{2}-\d{2})/);
  return match?.[1] ?? null;
}

function _symbolEntries(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const out: string[] = [];
  for (const item of value) {
    const symbol = typeof item === "string" ? item.trim() : isRecord(item) ? (asString(item.symbol) ?? "") : "";
    if (symbol && !out.includes(symbol)) out.push(symbol);
  }
  return out;
}

function _changeSymbols(value: unknown): string[] {
  if (Array.isArray(value)) return _symbolEntries(value);
  if (isRecord(value)) {
    const nested = value.symbols ?? value.members;
    return _symbolEntries(nested);
  }
  return [];
}

function _extractDayChanges(day: Record<string, unknown>): { entered: string[]; removed: string[]; explicit: boolean } {
  const changes = day.changes;
  let explicit = false;
  let entered: string[] = [];
  let removed: string[] = [];
  if (isRecord(changes)) {
    explicit = true;
    entered = _changeSymbols(changes.entered ?? changes.new ?? changes.added ?? changes.new_members ?? changes.enter);
    removed = _changeSymbols(changes.removed ?? changes.exited ?? changes.out ?? changes.removed_members ?? changes.exit);
  } else if (Array.isArray(changes)) {
    explicit = true;
    for (const item of changes) {
      if (!isRecord(item)) continue;
      const symbol = asString(item.symbol);
      if (!symbol) continue;
      const kind = (asString(item.kind) ?? asString(item.action) ?? asString(item.change) ?? asString(item.type) ?? "").toUpperCase();
      if (kind.includes("ENTER") || kind.includes("ADD") || kind.includes("INCLUDE")) {
        if (!entered.includes(symbol)) entered.push(symbol);
      } else if (kind.includes("REMOVE") || kind.includes("EXIT") || kind.includes("EXCLUDE") || kind.includes("OUT")) {
        if (!removed.includes(symbol)) removed.push(symbol);
      }
    }
  }
  const directEntered = day.entered ?? day.newly_entered ?? day.new_members ?? day.added;
  const directRemoved = day.removed ?? day.removed_members ?? day.exited;
  if (directEntered !== undefined) {
    explicit = true;
    entered = _symbolEntries(directEntered);
  }
  if (directRemoved !== undefined) {
    explicit = true;
    removed = _symbolEntries(directRemoved);
  }
  return { entered, removed, explicit };
}

function _parseDayMembers(day: Record<string, unknown>, policy: RollingUniversePolicy | null): BacktestUniverseMember[] {
  const rawMembers = Array.isArray(day.members) ? day.members : [];
  const scoreMap = new Map<string, Record<string, unknown>>();
  if (Array.isArray(day.scores)) {
    for (const score of day.scores) {
      if (!isRecord(score)) continue;
      const symbol = asString(score.symbol);
      if (symbol) scoreMap.set(symbol, score);
    }
  }
  const members: BacktestUniverseMember[] = [];
  for (const raw of rawMembers) {
    const rec = isRecord(raw) ? raw : null;
    const symbol = typeof raw === "string" ? raw.trim() : (asString(rec?.symbol) ?? "");
    if (!symbol) continue;
    const score = scoreMap.get(symbol);
    const name = asString(rec?.name);
    const group = asString(rec?.group) ?? asString(rec?.eligibility_group) ?? asString(rec?.group_label);
    const observedDays = asNumber(rec?.observed_days) ?? asNumber(score?.observed_days);
    const totalRaw = rec?.total_turnover_yuan ?? score?.total_turnover_yuan;
    const totalTurnoverYuan = asNumber(totalRaw);
    const avgRaw = rec?.avg_turnover_yuan;
    let avgTurnoverYi: string | null = null;
    if (avgRaw !== null && avgRaw !== undefined && avgRaw !== "") {
      const numericAvg = asNumber(avgRaw);
      if (numericAvg !== null) {
        // 契约 avg_turnover_yuan 为元；若只给 total 则按窗口天数换算日均。
        avgTurnoverYi = formatYiFixed(numericAvg);
      }
    }
    if (avgTurnoverYi === null && totalTurnoverYuan !== null) {
      const days = policy?.window_trading_days ?? observedDays;
      if (days !== null && days > 0) avgTurnoverYi = formatYiFixed(totalTurnoverYuan / days);
    }
    members.push({
      symbol,
      name,
      group,
      groupLabel: groupLabel(group),
      avgTurnoverYi,
      totalTurnoverYuan: totalRaw !== null && totalRaw !== undefined ? String(totalRaw) : null,
      observedDays,
    });
  }
  return members;
}

function _timelineReason(code: string | null, blocked: boolean): string | null {
  if (!code) return blocked ? "评估未生效" : null;
  const upper = code.toUpperCase();
  if (upper.includes("DATA") || upper.includes("HISTORY")) return "行情数据不可用";
  if (upper.includes("SNAPSHOT") || upper.includes("MISSING")) return "名单缺失或评估未生效";
  if (upper.includes("SYNC")) return "名单同步未完成";
  if (upper.includes("BLOCKED")) return "评估未生效";
  return blocked ? "评估未生效" : null;
}

/** 规整逐日名单响应（宽松读取契约字段别名）；无可识别逐日数组时 ready=false。 */
export function normalizeBacktestUniverse(
  raw: unknown,
  options: { runId?: string | null; fallbackPolicy?: RollingUniversePolicy | null } = {},
): BacktestUniverseTimeline {
  const rec = _record(raw) ?? {};
  // 后端 artifact：顶层 universe_policy + summary（计数/并集/degraded 日）；同时保留顶层别名读取。
  const summary = _record(rec.summary) ?? {};
  const policy = normalizeRollingPolicy(rec.policy) ?? normalizeRollingPolicy(rec.universe_policy) ?? options.fallbackPolicy ?? null;
  const daysRaw = Array.isArray(rec.days) ? rec.days : Array.isArray(rec.timeline) ? rec.timeline : Array.isArray(rec.items) ? rec.items : null;
  const degradedRaw = new Set([...asStringList(rec.degraded_days), ...asStringList(summary.degraded_days)].map((value) => _dateOnly(value) ?? value));
  const blockedRaw = new Set([...asStringList(rec.blocked_days), ...asStringList(summary.blocked_days)].map((value) => _dateOnly(value) ?? value));
  if (!daysRaw) {
    return {
      ready: false,
      runId: options.runId ?? asString(rec.run_id),
      policy,
      policyHash: asString(rec.policy_hash),
      timelineHash: asString(rec.timeline_hash),
      memberUnion: [],
      memberUnionCount: 0,
      adjustmentCount: 0,
      blockedDays: [],
      degradedDays: [],
      days: [],
    };
  }
  const days: BacktestUniverseDay[] = [];
  const changeFlags: { explicit: boolean; entered: string[]; removed: string[] }[] = [];
  for (const rawDay of daysRaw) {
    if (!isRecord(rawDay)) continue;
    const effectiveDay =
      _dateOnly(rawDay.effective_trading_day ?? rawDay.effective_day ?? rawDay.trading_day ?? rawDay.effective_date ?? rawDay.date) ??
      asString(rawDay.effective_trading_day);
    const asOfDay =
      _dateOnly(rawDay.as_of_trading_day ?? rawDay.as_of ?? rawDay.evaluated_for ?? rawDay.evaluation_day ?? rawDay.as_of_date) ??
      asString(rawDay.as_of_trading_day);
    const members = _parseDayMembers(rawDay, policy);
    const changes = _extractDayChanges(rawDay);
    const blockedFlag = rawDay.blocked === true || rawDay.entry_blocked === true || rawDay.blocked_global === true;
    const degradedFlag = rawDay.degraded === true || rawDay.degraded_day === true || (effectiveDay !== null && degradedRaw.has(effectiveDay));
    const blocked = blockedFlag || (effectiveDay !== null && blockedRaw.has(effectiveDay));
    const reasonCode = asString(rawDay.blocked_reason) ?? asString(rawDay.reason) ?? asString(rawDay.reason_code) ?? asString(rawDay.error_code);
    days.push({
      effectiveDay,
      asOfDay,
      members,
      entered: [...changes.entered],
      removed: [...changes.removed],
      blocked,
      degraded: degradedFlag,
      reasonText: _timelineReason(reasonCode, blocked),
    });
    changeFlags.push({ explicit: changes.explicit, entered: changes.entered, removed: changes.removed });
  }
  // 后端未给 changes 时，按相邻两日成员集合差还原“新纳入/移出”；首日无前值不计调整。
  for (let index = 0; index < days.length; index += 1) {
    const flag = changeFlags[index];
    if (!flag || flag.explicit) continue;
    if (index === 0) {
      days[index].entered = [];
      days[index].removed = [];
      continue;
    }
    const previous = new Set(days[index - 1].members.map((member) => member.symbol));
    const current = new Set(days[index].members.map((member) => member.symbol));
    days[index].entered = [...current].filter((symbol) => !previous.has(symbol));
    days[index].removed = [...previous].filter((symbol) => !current.has(symbol));
  }
  const order = days.map((day, index) => ({ day, index }));
  const allDated = order.every((item) => item.day.effectiveDay !== null);
  if (allDated)
    order.sort((a, b) =>
      a.day.effectiveDay === b.day.effectiveDay ? a.index - b.index : String(a.day.effectiveDay).localeCompare(String(b.day.effectiveDay)),
    );
  const sortedDays = order.map((item) => item.day);
  const union: string[] = [...asStringList(summary.member_union), ...asStringList(rec.member_union)].filter(
    (symbol, index, list) => list.indexOf(symbol) === index,
  );
  for (const day of sortedDays) {
    for (const member of day.members) if (!union.includes(member.symbol)) union.push(member.symbol);
  }
  const memberUnionCount = asNumber(rec.member_union_count) ?? asNumber(summary.member_union_count) ?? union.length;
  const adjustmentCount =
    asNumber(rec.adjustment_count) ?? asNumber(summary.adjustment_count) ?? sortedDays.filter((day) => day.entered.length > 0 || day.removed.length > 0).length;
  const blockedDays = sortedDays
    .filter((day) => day.blocked)
    .map((day) => day.effectiveDay ?? day.asOfDay ?? "")
    .filter(Boolean);
  const degradedDays = sortedDays
    .filter((day) => day.degraded)
    .map((day) => day.effectiveDay ?? day.asOfDay ?? "")
    .filter(Boolean);
  return {
    ready: true,
    runId: options.runId ?? asString(rec.run_id),
    policy,
    policyHash: asString(rec.policy_hash),
    timelineHash: asString(rec.timeline_hash),
    memberUnion: union,
    memberUnionCount,
    adjustmentCount,
    blockedDays,
    degradedDays,
    days: sortedDays,
  };
}

/** 默认只看有调整的交易日；关闭开关后看全部。 */
export function timelineDisplayDays(timeline: BacktestUniverseTimeline | null | undefined, onlyAdjusted: boolean): BacktestUniverseDay[] {
  const days = timeline?.days ?? [];
  if (!onlyAdjusted) return days;
  return days.filter((day) => day.entered.length > 0 || day.removed.length > 0);
}

/** 区间内每个交易日名单均为空（含无逐日记录）：显式空态，不能只给空表。 */
export function timelineAllEmpty(timeline: BacktestUniverseTimeline | null | undefined): boolean {
  if (!timeline || !timeline.ready) return false;
  return timeline.days.length === 0 || timeline.days.every((day) => day.members.length === 0);
}

export function timelineHasAdjustment(timeline: BacktestUniverseTimeline | null | undefined): boolean {
  return Boolean(timeline?.days.some((day) => day.entered.length > 0 || day.removed.length > 0));
}

/** 图表品种下拉：曾进入名单的品种集合 ∪ 实际成交品种；无默认品种回退。 */
export function chartSymbolUnion(timeline: BacktestUniverseTimeline | null | undefined, trades: unknown): string[] {
  const out: string[] = [];
  for (const symbol of timeline?.memberUnion ?? []) if (symbol && !out.includes(symbol)) out.push(symbol);
  const list = Array.isArray(trades) ? trades : [];
  for (const trade of list) {
    if (!isRecord(trade)) continue;
    const symbol = asString(trade.symbol);
    if (symbol && !out.includes(symbol)) out.push(symbol);
  }
  return out;
}
