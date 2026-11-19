/** 行情快照解析与展示口径（S-02/R-16 + F80-C2 不混源）。
 *
 * F80 口径（永久口径：docs/features/inventory.md §8.8/§8.9）：
 * - 涨跌幅基准**只认同源 pre_settlement**；缺失显示 `--`，禁止回退 pre_close/
 *   prev_close/日线（INV-80-7）；
 * - 价格/盘口/基准不得跨源拼接：SSE tick 与当前快照 source 不同即整块切换，
 *   同源才允许字段级续接（INV-80-4/11）；
 * - quality 不可用/研究数据不得冒充实时价；展示层还可按快照时间**降级**（不升级）
 *   为「延迟/已过期」，避免轮询失败时旧快照永久显示为实时；
 * - `closed`（已收盘）保留价格/涨跌幅/走势，但不得标注实时、不得进入执行链；
 *   它与 `stale` 不同：stale 是过期（不显示涨跌幅），closed 是正常收盘；
 * - LIVE 且 quality != executable 时开仓/保护单/R-10 前端入口一律阻断（后端仍兜底）。
 *
 * 纯函数不依赖 Vue/DOM/store，单测直接覆盖。
 */

import type {
  QuoteEnvironment,
  QuoteQuality,
  QuoteSnapshot,
  QuoteSource,
  QuoteUnavailableReason,
} from "../api/market";

export type QuoteValue = number | string | null | undefined;

/** F80-C2 展示时效：≤60s 实时，≤600s 延迟展示，>600s 已过期。 */
export const QUOTE_LIVE_MAX_AGE_SECONDS = 60;
export const QUOTE_STALE_MAX_AGE_SECONDS = 600;

/** 宽松数值解析：空串/null/非法值 → null。 */
export function num(value: QuoteValue): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 行情快照中与展示/涨跌计算相关的字段子集（SSE tick 也满足）。 */
export interface ChangeFields {
  last?: QuoteValue;
  change_pct?: QuoteValue;
  pre_settlement?: QuoteValue;
  /** 昨收/昨结仅作展示参考，**不参与涨跌幅**（字段保留以便识别并拒绝跨源兜底）。 */
  prev_close?: QuoteValue;
  pre_close?: QuoteValue;
  change_base_source?: QuoteSource | null;
  source?: QuoteSource | null;
  quality?: QuoteQuality | null;
  environment?: QuoteEnvironment | null;
  quote_unavailable_reason?: QuoteUnavailableReason | null;
  ts?: string | null;
}

/** 期货涨跌基准：只认同源昨结算（INV-80-7）。缺失/0 → null，绝不回退昨收。 */
export function quoteBase(quote: ChangeFields | null | undefined): number | null {
  if (!quote) return null;
  const value = num(quote.pre_settlement);
  return value !== null && value > 0 ? value : null;
}

/** 快照时间与现在（秒）；ts 缺失/非法 → null（不猜）。 */
export function quoteAgeSeconds(
  quote: Pick<ChangeFields, "ts"> | null | undefined,
  now = Date.now(),
): number | null {
  if (!quote?.ts) return null;
  const parsed = Date.parse(quote.ts);
  if (!Number.isFinite(parsed)) return null;
  return Math.max(0, (now - parsed) / 1000);
}

/** ISO/naive 时间 → epoch ms；缺失/非法 → null。 */
export function quoteTsMs(ts: string | null | undefined): number | null {
  if (!ts) return null;
  const parsed = Date.parse(ts);
  return Number.isFinite(parsed) ? parsed : null;
}

/**
 * REST 兜底快照是否可以覆盖已收到的实时行情（按时间单调）。
 *
 * 5s 批量/10s 单片 REST 轮询读的是 Redis 快照，可能落后于 SSE 已合并的 tick；
 * 旧响应若整块覆盖，会把价格/涨跌幅拉回几秒前。这里只允许「不早于最近已采纳
 * 行情时间」的 REST 快照覆盖价格；缺失时间信息时不猜（保守接受，仍由 quality
 * 锁定兜底）。
 */
export function restSnapshotIsCurrent(
  lastMs: number | null | undefined,
  ts: string | null | undefined,
): boolean {
  if (lastMs === null || lastMs === undefined) return true;
  const incoming = quoteTsMs(ts);
  if (incoming === null) return true;
  return incoming >= lastMs;
}

/**
 * 展示层有效质量：以后端 quality 为基线，只允许按快照时间**降级**。
 *
 * - 不可用/研究/已收盘/已过期：原样返回（不因时间新鲜而升级，也不因时间久远再降级）；
 * - 可执行快照超过展示时效 → 降级为 display_only；超过 600s → stale；
 * - quality 缺失（旧协议日线回落 / SSE tick）→ null，由调用方按「无来源不展示」处理。
 */
export function quoteDisplayQuality(
  quote: (ChangeFields & { live?: boolean }) | null | undefined,
  now = Date.now(),
): QuoteQuality | null {
  if (!quote) return null;
  const base = quote.quality ?? null;
  if (
    base === "unavailable" ||
    base === "research_only" ||
    base === "closed" ||
    base === "stale"
  ) {
    return base;
  }
  const age = quoteAgeSeconds(quote, now);
  if (age === null) return base;
  if (age > QUOTE_STALE_MAX_AGE_SECONDS) return "stale";
  if (age > QUOTE_LIVE_MAX_AGE_SECONDS) {
    if (base === "executable" || base === "sim_executable") return "display_only";
    return base;
  }
  return base;
}

/**
 * 价格是否可展示：
 * - `unavailable`（含历史日线静态回落）不显示；
 * - `research_only`（无 active 账号时的 TQ 研究快照）**可展示**，但徽标必须标注
 *   「TQ 研究/研究数据，不可执行」，且不得进入执行链（inventory §8.8：LIVE TQ 仅研究）；
 * - `closed` 已收盘：保留最近价格展示（徽标「已收盘」，不可执行）；
 * - 已过期仍显示最近价，但必须带「已过期/休市」标记且不显示涨跌幅（§9.3）；
 * - 无 quality 的旧响应必须带 source（SSE tick）才展示。
 */
export function quotePriceVisible(
  quote: (ChangeFields & { live?: boolean }) | null | undefined,
  now = Date.now(),
): boolean {
  if (!quote) return false;
  const quality = quoteDisplayQuality(quote, now);
  if (quality === "unavailable") return false;
  if (quality === null) return Boolean(quote.source) && num(quote.last) !== null;
  return num(quote.last) !== null;
}

/** 展示用最新价：不可展示、非正数 → null（模板显示 `--`）。 */
export function quoteDisplayLast(
  quote: (ChangeFields & { live?: boolean }) | null | undefined,
  now = Date.now(),
): number | null {
  if (!quote || !quotePriceVisible(quote, now)) return null;
  const last = num(quote.last);
  return last !== null && last > 0 ? last : null;
}

/** 最新价（原始解析，不判断来源/质量；下单价格型解析等内部用）。 */
export function quoteLast(quote: ChangeFields | null | undefined): number | null {
  return quote ? num(quote.last) : null;
}

/**
 * 涨跌幅（%）：基准只取同源 pre_settlement；以下情况一律 null（页面 `--`）：
 * - 快照不可用/已过期（不得显示为实时涨跌）；
 * - 基准缺失/<=0；
 * - change_base_source 与 source 不同源（后端跨源即非法）。
 * `closed` 是正常收盘，保留最近涨跌幅（颜色随符号），因此不在此列。
 */
export function quoteChangePct(
  quote: (ChangeFields & { live?: boolean }) | null | undefined,
  now = Date.now(),
): number | null {
  if (!quote) return null;
  const quality = quoteDisplayQuality(quote, now);
  // unavailable/stale 不显示为实时涨跌；research_only/closed 是有效快照（仅展示）。
  if (quality === "unavailable" || quality === "stale") {
    return null;
  }
  // 无 quality 的旧响应（日线静态）没有 source/pre_settlement，直接不可算。
  if (quality === null && !quote.source) return null;
  const base = quoteBase(quote);
  const last = num(quote.last);
  if (base === null || last === null) return null;
  if (quote.change_base_source && quote.source && quote.change_base_source !== quote.source) {
    return null;
  }
  if (quote.change_base_source && !quote.source) return null;
  const provided = num(quote.change_pct);
  if (provided !== null) return provided;
  return Math.round(((last - base) / base) * 10_000) / 100;
}

/** 是否实时可执行（executable/sim_executable）；用于「实时」标记与开仓判断。
 *  `closed`/`stale`/`research_only`/`display_only` 一律 false。 */
export function quoteIsExecutable(
  quote: ChangeFields | null | undefined,
  now = Date.now(),
): boolean {
  const quality = quoteDisplayQuality(quote, now);
  return quality === "executable" || quality === "sim_executable";
}

export interface QuoteBadgeInfo {
  label: string;
  type: "success" | "info" | "warning" | "error" | "default" | "primary";
}

const SOURCE_LABELS: Record<QuoteSource, { LIVE: string; SIM: string }> = {
  ctp: { LIVE: "CTP 实盘", SIM: "CTP 仿真" },
  tq: { LIVE: "TQ 研究", SIM: "TQ 仿真" },
};

/**
 * 行情来源/质量徽标（F80-C2）：CTP 实盘 / CTP 仿真 / TQ 仿真 / TQ 研究 /
 * 行情不可用 / 已收盘 / 已过期。环境由文案承载（SIM=仿真、LIVE=实盘），无环境时按来源兜底。
 * `closed` 用中性 default（灰）——收盘是正常状态，不与 stale 的 warning 混淆。
 */
export function quoteSourceBadge(
  quote: ChangeFields | null | undefined,
  now = Date.now(),
): QuoteBadgeInfo {
  if (!quote) return { label: "行情不可用", type: "error" };
  const quality = quoteDisplayQuality(quote, now);
  if (quality === "unavailable") return { label: "行情不可用", type: "error" };
  if (quality === "stale") return { label: "已过期", type: "warning" };
  if (quality === "closed") return { label: "已收盘", type: "default" };
  if (quality === "research_only") return { label: "TQ 研究", type: "info" };
  const source = quote.source ?? null;
  const environment = quote.environment ?? null;
  if (source === null) return { label: "来源未知", type: "default" };
  const labels = SOURCE_LABELS[source];
  const label = environment === "SIM" ? labels.SIM : labels.LIVE;
  if (source === "ctp") {
    // 实盘主报价用 primary（蓝），与「行情不可用」的 error（红）区分。
    return { label, type: environment === "SIM" ? "success" : "primary" };
  }
  // LIVE 下 TQ 只可能是研究参考（主报价不允许 TQ，INV-80-5）。
  if (environment === "SIM") return { label: labels.SIM, type: "success" };
  return { label: "TQ 研究", type: "info" };
}

const REASON_TEXT: Record<QuoteUnavailableReason, string> = {
  NO_ACTIVE_ACCOUNT: "未激活交易账号",
  CTP_SESSION_UNAVAILABLE: "CTP 行情会话不可用",
  CTP_NOT_SUBSCRIBED: "CTP 未订阅该合约",
  CTP_NO_TICK: "CTP 无行情推送",
  CTP_PERMISSION_DENIED: "CTP 无该合约行情权限",
  CTP_STALE: "CTP 行情已过期",
  MARKET_CLOSED: "休市，无实时行情",
  CONTRACT_MISMATCH: "行情合约与请求不一致",
  INVALID_PAYLOAD: "行情数据非法",
  REDIS_UNAVAILABLE: "行情服务暂不可用",
  TQ_NO_SNAPSHOT: "TQ 无行情快照",
  TQ_STALE: "TQ 行情已过期",
  PRE_SETTLEMENT_MISSING: "缺少同源昨结算价，无法计算涨跌幅",
  DEPTH_UNAVAILABLE: "无盘口深度",
};

/** 原因码 → 面向用户的中文（未知码返回 null，由调用方给通用文案）。 */
export function quoteReasonText(
  reason: QuoteUnavailableReason | null | undefined,
): string | null {
  if (!reason) return null;
  return REASON_TEXT[reason] ?? null;
}

/**
 * LIVE 下开仓/保护单/R-10 入口的阻断原因（前端 UX 层；后端 fail-closed 仍兜底）。
 *
 * 只有能确认「实盘 + 明确不可执行」才阻断：quality 缺失（旧协议/SSE tick）时不猜，
 * 交后端拒绝。SIM 只要 TQ/CTP 整体可用即可开仓；无 active 账号由账号态提示承担。
 */
export function liveOpenBlockedReason(
  quote: (ChangeFields & { live?: boolean }) | null | undefined,
  environment?: QuoteEnvironment | null,
  now = Date.now(),
): string | null {
  const env = quote?.environment ?? environment ?? null;
  if (env !== "LIVE") return null;
  const quality = quote?.quality ?? null;
  if (quality === null) return null;
  if (quality === "executable" && quotePriceVisible(quote, now)) return null;
  const reason =
    quality === "closed"
      ? "已收盘，非交易时段"
      : quoteReasonText(quote?.quote_unavailable_reason) ??
        (quality === "display_only" ? "实盘行情仅可展示，未达可执行时效" : "实盘行情不可用");
  return `${reason}；实盘开仓/保护单/R-10 已阻断，平仓需实时柜台校验`;
}

/** SSE tick 与现有快照的合并结果：是否采纳 tick（决定分时序列是否追加）。 */
export interface TickMergeResult {
  quote: QuoteSnapshot;
  accept: boolean;
}

/** 当前账号上下文：用于拒绝旧账号 tick 与 LIVE 下的 TQ 主报价。 */
export interface TickContext {
  /** 当前 active 账号的行情环境（账号 effective_environment）；缺失时回退快照/tick。 */
  environment?: QuoteEnvironment | null;
  /** 当前 active 账号 id；tick 显式标注其他账号 → 拒绝。 */
  accountId?: number | null;
}

function _rejected(prev: QuoteSnapshot | null | undefined, tick: QuoteSnapshot): TickMergeResult {
  return { quote: prev ?? tick, accept: false };
}

/** 已确认不可展示/研究/已收盘/过期的质量：SSE tick 不得把它升级为可显示/可执行价格。
 *  只有新的 REST 快照（refreshQuote/loadQuotes 整块替换）可以改变。
 *  `closed` 同样锁定：收盘快照不得被残留 executable tick 抬回实时（下单入口安全）。 */
const LOCKED_QUOTE_QUALITIES: ReadonlySet<QuoteQuality> = new Set<QuoteQuality>([
  "unavailable",
  "closed",
  "stale",
  "research_only",
]);

/** 合并 quality：已锁定的快照保留原质量，tick（无 quality 或 executable）都不能升级。 */
function _mergeQuality(
  prev: QuoteSnapshot | null | undefined,
  tick: QuoteSnapshot,
): QuoteQuality | null {
  const prevQuality = prev?.quality ?? null;
  if (prevQuality !== null && LOCKED_QUOTE_QUALITIES.has(prevQuality)) return prevQuality;
  return tick.quality ?? prevQuality;
}

/**
 * SSE tick 合并（INV-80-4/11）：禁止 TQ tick 覆盖 CTP 主报价。
 *
 * - tick 明确属于其他账号 → 丢弃（账号隔离；accountId 由调用方传入当前 active id）；
 * - tick 无 source 且已有带 source 的快照 → 丢弃（不猜来源）；
 * - **LIVE 下 TQ 不得成为主报价**：即使 prev 为空也拒绝（tick env/当前账号 env LIVE
 *   + source=tq）；CTP 快照原样保留（INV-80-5）；
 * - **SIM 下 TQ 是主源**：已有 TQ 主快照时，CTP（手动查看等）tick **整条拒绝**
 *   （accept=false，不是「保留 CTP 只做 K 线/走势增强」）；否则详情分时 price（CTP）
 *   与 avg（TQ）混源。源切换只由 REST 快照（refreshQuote/loadQuotes 整块替换）完成，
 *   反向 CTP→TQ（TQ 到达）仍按「TQ 主」整块切换；
 * - 两源不同且允许切换（SIM 的 CTP→TQ、主源从 CTP 切到 TQ）→ **整块切换**：只保留 tick
 *   自身字段，不续接旧源价格/盘口/基准；
 * - 同源 → 允许字段级续接（tick 不带 change_pct/pre_settlement 时沿用同源快照）；
 * - 同源 tick 不带 quality → 沿用现有 quality（tick 不是权限边界，仅展示）；
 * - **closed 只允许同源更新**：REST 已判已收盘后，另一来源的 tick 一律拒绝，
 *   保留原源最后价格/盘口/基准；盘中（非 closed）跨源切换规则不变；
 * - **质量锁定**：现有快照已是 unavailable/closed/stale/research_only 时，tick 无论
 *   无 quality 还是带 executable 都不得升级为可显示；只有新的 REST 快照能改变。
 */
export function mergeTickQuote(
  prev: QuoteSnapshot | null | undefined,
  tick: QuoteSnapshot,
  context: TickContext = {},
): TickMergeResult {
  const tickSource = tick.source ?? null;
  const prevSource = prev?.source ?? null;

  // 账号隔离：tick 带账号但当前上下文不是该账号（含无 active 账号）→ 丢弃。
  if (
    context.accountId !== undefined &&
    tick.account_id !== null &&
    tick.account_id !== undefined &&
    tick.account_id !== context.accountId
  ) {
    return _rejected(prev, tick);
  }

  if (prev && prevSource !== null && tickSource === null) {
    return { quote: prev, accept: false };
  }
  // 环境优先级：已确认快照 > 当前账号上下文 > tick 自带；任一为 LIVE 都按 LIVE 处理。
  const environment = prev?.environment ?? context.environment ?? tick.environment ?? null;
  if (environment === "LIVE" && tickSource === "tq" && prevSource !== "tq") {
    return _rejected(prev, tick);
  }
  // SIM 以 TQ 为主、CTP 仿真可用时兜底（inventory §8.8）：已有 TQ 主快照时，CTP
  // 手动查看 tick **整条拒绝**（accept=false）——不是「保留 CTP 只做 K 线/走势增强」，
  // 否则详情分时的 price（CTP tick）与 avg/历史（TQ）跨源混排。源切换只由 REST 快照完成。
  // TQ tick 仍按同源正常合并。
  if (environment === "SIM" && prevSource === "tq" && tickSource === "ctp") {
    return _rejected(prev, tick);
  }
  // closed 只能同源更新：收盘快照（REST 已判 closed）保留原源最后值，另一来源的
  // tick 即使更新也整条拒绝——否则 CTP 收盘价会被 TQ tick 覆盖（反之亦然），
  // 且跨源整块切换会丢掉原源盘口/基准。盘中（非 closed）仍按 F80 整块切换。
  if (prev && prev.quality === "closed" && tickSource !== prevSource) {
    return _rejected(prev, tick);
  }
  if (prev && prevSource !== null && tickSource !== null && prevSource !== tickSource) {
    const switched: QuoteSnapshot = {
      ...tick,
      live: true,
      // 环境/账号是会话上下文，不是行情字段，可以沿用；quality 由 _mergeQuality
      // 决定（已锁定不可用的快照不得被跨源 tick 升级）。
      environment: tick.environment ?? prev.environment ?? context.environment ?? null,
      account_id: tick.account_id ?? prev.account_id ?? context.accountId ?? null,
      quality: _mergeQuality(prev, tick),
      pre_settlement: tick.pre_settlement ?? null,
      change_pct: null,
      change_base_source: tick.source ?? null,
      quote_unavailable_reason: null,
    };
    return { quote: switched, accept: true };
  }
  const merged: QuoteSnapshot = {
    ...(prev ?? {}),
    ...tick,
    live: true,
    quality: _mergeQuality(prev, tick),
    environment: tick.environment ?? prev?.environment ?? context.environment ?? null,
    pre_settlement: tick.pre_settlement ?? prev?.pre_settlement ?? null,
  };
  return { quote: merged, accept: true };
}
