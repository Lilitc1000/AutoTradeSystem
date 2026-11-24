/**
 * 行情轮询/走势刷新节奏（静市降频的唯一常量与判定源）。
 *
 * 背景：已收盘（`quality=closed`）时价格确定不再变化，1s sparkline / 5s REST
 * 轮询只会空转抢主线程。统一用本文件判定「静市」并给出降频间隔。
 *
 * 只有 `closed` 才是静市：`unavailable`（无行情）价格虽不变化，但随时可能恢复，
 * 必须保持常规轮询或短恢复间隔，否则要等一个长周期才感知恢复。
 * 只要出现任一可展示质量（含 `display_only`）立即恢复常规节奏。
 *
 * 本文件只放纯函数与常量，不依赖 Vue/DOM/store。
 */

import type { QuoteQuality, QuoteSnapshot } from "../api/market";

/** 列表 sparkline 常规刷新周期。 */
export const LIST_SPARK_MS = 1_000;
/** 列表 sparkline 静市刷新周期（全 closed）。 */
export const LIST_SPARK_QUIET_MS = 5_000;
/** 列表 REST 兜底轮询周期。 */
export const LIST_POLL_MS = 5_000;
/** 列表静市轮询周期（全 closed）。 */
export const LIST_POLL_QUIET_MS = 30_000;
/** 列表交易日巡检周期：长驻页面跨日（含夜盘 21:00 切换）后重拉品种/sparks，
 *  避免快照里的 `today_ts` 仍是上一交易日。 */
export const TRADING_DAY_CHECK_MS = 60_000;
/** 详情页 REST 兜底轮询周期。 */
export const DETAIL_POLL_MS = 10_000;
/** 详情页 closed 时的兜底轮询周期。 */
export const DETAIL_POLL_QUIET_MS = 30_000;
/** 详情页无行情（unavailable）的短恢复间隔：价格不会变化，但要尽快感知恢复。 */
export const DETAIL_POLL_RECOVER_MS = 5_000;

/** 静市质量：仅 `closed`（已收盘）价格确定不再变化，刷新可以降频。
 *  `unavailable` 不算静市——无行情但随时可能恢复，必须保留常规/短恢复轮询；
 *  `display_only`（仿真/TQ 展示）、`stale`、`research_only` 同样视为活跃。 */
export function isQuietQuality(quality: QuoteQuality | null | undefined): boolean {
  return quality === "closed";
}

/** 详情页下一次兜底轮询间隔：closed 降频，unavailable 短恢复，其余保持常规。 */
export function detailPollDelayMs(quality: QuoteQuality | null | undefined): number {
  if (quality === "closed") return DETAIL_POLL_QUIET_MS;
  if (quality === "unavailable") return DETAIL_POLL_RECOVER_MS;
  return DETAIL_POLL_MS;
}

/**
 * 列表是否处于静市：所有已订阅品种都有快照，且质量全部是 closed。
 *
 * 缺快照（首屏/断线/新订阅）不判静市——必须保留常规轮询等待行情恢复；
 * 任一品种是 unavailable（等待恢复）或 display_only 等可展示质量即恢复常规节奏。
 */
export function isQuietMarket(
  quotes: Record<string, QuoteSnapshot | null | undefined>,
  symbols: readonly string[],
): boolean {
  if (symbols.length === 0) return false;
  for (const symbol of symbols) {
    const quote = quotes[symbol];
    if (!quote) return false;
    if (!isQuietQuality(quote.quality)) return false;
  }
  return true;
}
