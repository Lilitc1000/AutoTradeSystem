/** 行情列表卡片模型 / 迷你走势的按品种引用缓存。
 *
 * 背景：`/market` 有 86 个品种，盘中 tick 每秒几十到上百条。若每个 tick 都重建全部
 * 卡片模型或重算 sparkline，主线程会被 SVG path 计算拖慢，hover/点击明显迟滞。
 *
 * 约定：
 *  - 纯 TS + 显式传入缓存 Map，不依赖 Vue/DOM/store，可直接单测；
 *  - 缓存键是输入对象引用（item / quote / tickSeries 数组），引用不变即视为未变化，
 *    未变化品种复用同一模型对象，模板 `v-memo` 才能整棵子树跳过 patch；
 *  - sparkline 与价格模型分开缓存：调用方按不同频率采集（价格更快、走势 1s），
 *    两者互不触发对方重算；
 *  - 输出数组也做引用缓存：逐项引用未变时返回同一数组，下游筛选/分组不连锁重算；
 *  - 缓存生命周期由调用方管理：离开列表后保留 `MARKET_LIST_CACHE_IDLE_MS` 再 prune，
 *    返回列表时直接复用，不必重建 86 张卡片与 path。
 */

import type { InstrumentItem, QuoteSnapshot } from "../api/market";
import { buildListSparkline, type ListSparkline } from "./list_sparkline";
import { quoteChangePct, quoteDisplayLast } from "./quote";

/** 列表缓存（卡片模型 + sparkline）的空闲保留时长：离开列表 60s 内返回直接复用。 */
export const MARKET_LIST_CACHE_IDLE_MS = 60_000;

/** 只读取 tickSeries 需要的字段（避免 lib 反向依赖 store 的类型）。 */
export interface SparkTick {
  ts: number;
  price: number;
}

export interface MarketCardModel {
  item: InstrumentItem;
  quote: QuoteSnapshot | null;
  last: number | null;
  pct: number | null;
  /** 涨→true、跌→false、平/未知→null（与价格涨跌幅同源）。 */
  up: boolean | null;
  spark: ListSparkline | undefined;
}

interface SparkCacheEntry {
  item: InstrumentItem;
  ticks: readonly SparkTick[];
  length: number;
  lastTs: number;
  lastPrice: number;
  value: ListSparkline;
}

export interface MarketListCaches {
  cards: Map<string, MarketCardModel>;
  sparks: Map<string, SparkCacheEntry>;
  /** 上次 `buildMarketCards` 的结果：逐项引用未变时复用同一数组，
   *  让下游 filtered/groups computed 直接短路，不必因「新数组」连锁重算。 */
  lastCards: MarketCardModel[] | null;
}

const EMPTY_TICKS: readonly SparkTick[] = [];

export function createMarketListCaches(): MarketListCaches {
  return { cards: new Map(), sparks: new Map(), lastCards: null };
}

/** 按品种构建 sparkline 数据：只有「序列引用 / 长度 / 末点」变化的品种才重算。
 *  空序列共用同一个 `EMPTY_TICKS` 常量，避免 86 个品种各分配一个空数组。 */
export function buildSparkMap(
  instruments: readonly InstrumentItem[],
  tickSeries: Readonly<Record<string, readonly SparkTick[]>>,
  caches: MarketListCaches,
): Record<string, ListSparkline> {
  const out: Record<string, ListSparkline> = {};
  for (const item of instruments) {
    const ticks = tickSeries[item.symbol] ?? EMPTY_TICKS;
    const tail = ticks.length > 0 ? ticks[ticks.length - 1] : null;
    const lastTs = tail?.ts ?? 0;
    const lastPrice = tail?.price ?? 0;
    const cached = caches.sparks.get(item.symbol);
    if (
      cached &&
      cached.item === item &&
      cached.ticks === ticks &&
      cached.length === ticks.length &&
      cached.lastTs === lastTs &&
      cached.lastPrice === lastPrice
    ) {
      out[item.symbol] = cached.value;
      continue;
    }
    const value = buildListSparkline({ symbol: item.symbol, item, ticks });
    caches.sparks.set(item.symbol, { item, ticks, length: ticks.length, lastTs, lastPrice, value });
    out[item.symbol] = value;
  }
  return out;
}

/** 按品种构建卡片展示模型：价格/涨幅/颜色未变的品种复用同一对象引用。
 *  若本次结果与上次逐项引用完全一致，返回上次的数组本身——调用方 computed
 *  拿到同一引用时下游筛选/分组不会连锁重算。 */
export function buildMarketCards(
  instruments: readonly InstrumentItem[],
  quotes: Readonly<Record<string, QuoteSnapshot>>,
  sparkData: Readonly<Record<string, ListSparkline>>,
  caches: MarketListCaches,
): MarketCardModel[] {
  const out: MarketCardModel[] = [];
  for (const item of instruments) {
    const quote = quotes[item.symbol] ?? null;
    const spark = sparkData[item.symbol];
    const cached = caches.cards.get(item.symbol);
    if (cached && cached.item === item && cached.quote === quote && cached.spark === spark) {
      out.push(cached);
      continue;
    }
    const pct = quoteChangePct(quote);
    const model: MarketCardModel = {
      item,
      quote,
      last: quoteDisplayLast(quote),
      pct,
      // 与价格涨跌幅同源：涨→红、跌→绿、平/未知→灰（禁止按走势首末点判断）。
      up: pct === null || pct === 0 ? null : pct > 0,
      spark,
    };
    caches.cards.set(item.symbol, model);
    out.push(model);
  }
  const previous = caches.lastCards;
  if (previous !== null && _sameModels(previous, out)) return previous;
  caches.lastCards = out;
  return out;
}

function _sameModels(a: readonly MarketCardModel[], b: readonly MarketCardModel[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) if (a[i] !== b[i]) return false;
  return true;
}

/** 清掉已下线品种的缓存，避免重试/品种变更后缓存无限增长。 */
export function pruneMarketListCaches(
  caches: MarketListCaches,
  symbols: readonly string[],
): void {
  const alive = new Set(symbols);
  for (const key of caches.cards.keys()) if (!alive.has(key)) caches.cards.delete(key);
  for (const key of caches.sparks.keys()) if (!alive.has(key)) caches.sparks.delete(key);
  // 旧结果可能持已下线品种的模型引用：置空让下次 build 重建数组并复用新缓存。
  caches.lastCards = null;
}

/** 空闲超时后释放全部缓存（下次进入列表重新按需构建）。 */
export function clearMarketListCaches(caches: MarketListCaches): void {
  caches.cards.clear();
  caches.sparks.clear();
  caches.lastCards = null;
}
