/** 行情列表批量订阅（单频道 `md.quotes.batch`）：合并、分批应用与空闲释放。
 *
 *  职责：86 品种不再各占一条 md.tick 频道/连接；批量帧按窗口合并，帧内未变化
 *  品种按内容签名跳过；每帧最多应用固定数量品种，其余顺延到下一帧。
 *
 *  关键约束：
 *  - 只更新 quotes + tickSeries（列表 sparkline 用），K 线仍由详情页单品种订阅；
 *  - 详情页正在看的品种优先即时更新，其余列表品种走合并窗口；
 *  - 离开列表先保留序列，空闲窗口后再释放；详情页品种始终保留；
 *  - 账号 epoch 变化时旧账号帧整批丢弃。
 */

import type { Ref } from "vue";
import type { QuoteSnapshot } from "../../api/market";
import { subscribeStream } from "../../api/stream";
import {
  parseQuoteBatch,
  quoteContentKey,
  QUOTE_BATCH_CHANNEL,
} from "../../lib/quote_batch";
import {
  diagListFlush,
  diagListPending,
} from "../../lib/market_diag";
import { MARKET_LIST_CACHE_IDLE_MS } from "../../lib/market_list_cache";
import {
  BULK_TICK_FLUSH_MS,
  BULK_TICK_MAX_SYMBOLS_PER_FRAME,
  BULK_TICK_SERIES_CAP,
  REALTIME_FLUSH_FALLBACK_MS,
  TICK_SERIES_CAP,
  TICK_SERIES_SYMBOL_CAP,
  type TickPoint,
} from "./constants";

export interface BulkWatchDeps {
  /** 应用一条 tick（写 quotes + 分时序列，按账号隔离）。 */
  applyTick: (symbol: string, tick: QuoteSnapshot, seriesCap: number) => void;
  /** 当前详情页订阅品种（null = 不在详情页）。 */
  currentWatchedSymbol: () => string | null;
  /** 当前账号上下文 epoch。 */
  currentEpoch: () => number;
  /** 清空指定品种的分时序列与时间水位（store 持有 tick 状态）。 */
  clearTickSeriesFor: (symbols: readonly string[]) => void;
  /** 分时序列（只读 keys 用于缓存上限与空闲释放判断）。 */
  tickSeries: Ref<Record<string, TickPoint[]>>;
  /** 当前行情快照（批量帧内容去重）。 */
  quotes: Ref<Record<string, QuoteSnapshot>>;
  /** batch 解析 Worker（由 store 组装，主线程 fallback 也经它）。 */
  worker: {
    start: () => boolean;
    dispose: () => void;
    postFrame: (
      raw: string,
      symbols: readonly string[],
      watch: ReadonlySet<string>,
      seq: number,
      epoch: number,
    ) => void;
    resetBroken: () => void;
  };
}

export function createBulkWatch(deps: BulkWatchDeps) {
  /** 列表批量订阅：单频道 `md.quotes.batch`，SSE 连接数恒为 1。 */
  let _bulkUnsub: (() => void) | null = null;
  let _bulkSeq = 0;
  let _watchedQuotes: string[] | null = null;
  /** 离开列表后延迟释放分时序列的定时器；期间返回列表可直接复用缓存。 */
  let _bulkIdleTimer: number | null = null;
  /** 待合并的批量 tick：按品种保序缓存，BULK_TICK_FLUSH_MS 内到达的帧一次性写入
   *  quotes/tickSeries。只合并「响应式写入时机」，不合并数据本身——分时序列仍逐点保留。 */
  let _bulkTickQueue = new Map<string, QuoteSnapshot[]>();
  let _bulkFlushTimer: number | null = null;
  /** 分批刷新的下一帧句柄（rAF / 16ms 兜底）：窗口到期后每帧只应用一部分品种。 */
  let _bulkFlushFrame: number | null = null;
  /** 上句柄是原生 rAF 还是 setTimeout 桥接（测试替身/后台标签页）。 */
  let _bulkFlushFrameIsRaf = false;
  /** 后台标签页 rAF 暂停时的兜底定时器：保证剩余品种仍会被消化，不逐帧积压。 */
  let _bulkFlushFallback: number | null = null;
  /** 当前可见/搜索命中的品种：分批时排到前面，先保证用户眼前的价格跟手。 */
  let _bulkPriority = new Set<string>();
  /** 每品种最近一次入队的行情内容签名：batch 一次变化会重发整批 86 品种，
   *  内容未变的品种不得重复追加分时点/重复写 quotes。账号切换时清空。 */
  const _bulkQuoteSig = new Map<string, string>();

  /** 批量 tick 入队：同一合并窗口（BULK_TICK_FLUSH_MS）内的帧合并成一次响应式写入。
   *  同一品种按到达顺序保留全部帧；内容签名与上次相同（后端整批重发中未变化的品种）
   *  直接跳过，避免重复追加分时点。
   *  `signature`：Worker 已算好的内容签名（compact frame 同批带回），避免主线程重复计算；
   *  Worker 已按该签名过滤，这里仅用于同步签名表供后续 fallback 去重。 */
  function _enqueueBulkTick(symbol: string, tick: QuoteSnapshot, signature?: string) {
    const key = signature ?? quoteContentKey(tick);
    if (_bulkQuoteSig.get(symbol) === key) return;
    _bulkQuoteSig.set(symbol, key);
    const queued = _bulkTickQueue.get(symbol);
    if (queued === undefined) _bulkTickQueue.set(symbol, [tick]);
    else queued.push(tick);
    if (_bulkFlushTimer !== null) return;
    _bulkFlushTimer = window.setTimeout(flushBulkTicks, BULK_TICK_FLUSH_MS);
  }

  /** 详情页正在看的品种优先即时更新；其余列表品种走合并窗口。
   *  `signature` 来自 Worker compact frame；主线程 fallback 时缺省自行计算。
   *  Worker 失效回退主线程会拿到「整批未过滤」行情：详情分支必须先与上次签名比较，
   *  否则同内容会被重复 `applyTick`，分时图重复累积同一 tick。列表分支的去重
   *  由 `_enqueueBulkTick` 负责。 */
  function _routeBatchTick(symbol: string, tick: QuoteSnapshot, signature?: string) {
    const key = signature ?? quoteContentKey(tick);
    if (symbol === deps.currentWatchedSymbol()) {
      if (_bulkQuoteSig.get(symbol) === key) return;
      _bulkQuoteSig.set(symbol, key);
      deps.applyTick(symbol, tick, TICK_SERIES_CAP);
      return;
    }
    _enqueueBulkTick(symbol, tick, key);
  }

  /** 应用一批已解析的行情：只接受当前订阅品种（迟到/串线帧不污染其他品种）。 */
  function applyBatchQuotes(
    batchQuotes: Record<string, QuoteSnapshot>,
    watch: ReadonlySet<string>,
    keys?: Record<string, string>,
  ) {
    for (const tick of Object.values(batchQuotes)) {
      if (!watch.has(tick.symbol)) continue;
      _routeBatchTick(tick.symbol, tick, keys?.[tick.symbol]);
    }
  }

  /** 主线程解析一帧原始 SSE data（无 Worker / Worker 失效/超时的 fallback 路径）。 */
  function handleRaw(
    raw: string,
    symbols: readonly string[],
    watch: ReadonlySet<string>,
    seq: number,
    epoch: number,
  ) {
    if (seq !== _bulkSeq || epoch !== deps.currentEpoch()) return;
    let message: unknown;
    try {
      message = JSON.parse(raw);
    } catch {
      return;
    }
    if (typeof message !== "object" || message === null) return;
    const record = message as Record<string, unknown>;
    if (record.channel !== QUOTE_BATCH_CHANNEL) return;
    const frame = parseQuoteBatch(record.payload, symbols);
    if (frame === null) return;
    applyBatchQuotes(frame.quotes, watch);
  }

  /** 应用 batch 帧内某一品种的行情：与当前快照内容相同即跳过（双保险——即使签名表
   *  在离页/重建订阅后为旧值，也不重复写 quotes/tickSeries）。
   *  例外：tickSeries 已被空闲清理释放时必须重新应用，否则返回列表后分时首点永远为空。
   *  详情页正在看的品种优先即时更新，其余列表品种走批量分时上限。 */
  function _applyBatchTick(symbol: string, tick: QuoteSnapshot) {
    const watched = deps.currentWatchedSymbol();
    if (
      deps.tickSeries.value[symbol] !== undefined &&
      quoteContentKey(deps.quotes.value[symbol]) === quoteContentKey(tick)
    ) {
      return;
    }
    deps.applyTick(symbol, tick, symbol === watched ? TICK_SERIES_CAP : BULK_TICK_SERIES_CAP);
  }

  /** 分批刷新的下一帧：优先 rAF（与渲染同帧），无 rAF 环境退化为 16ms 定时器；
   *  另设 100ms 兜底——后台标签页 rAF 暂停时继续消化队列，避免每品种帧无限积压。 */
  function _scheduleBulkFlushFrame() {
    diagListPending(_bulkTickQueue.size);
    if (_bulkFlushFrame !== null) return;
    if (typeof requestAnimationFrame === "function") {
      _bulkFlushFrameIsRaf = true;
      _bulkFlushFrame = requestAnimationFrame(() => {
        _bulkFlushFrame = null;
        _clearBulkFlushFallback();
        _flushBulkFrame();
      });
    } else {
      _bulkFlushFrameIsRaf = false;
      _bulkFlushFrame = window.setTimeout(() => {
        _bulkFlushFrame = null;
        _flushBulkFrame();
      }, 16);
    }
    _bulkFlushFallback = window.setTimeout(() => {
      _bulkFlushFallback = null;
      _cancelBulkFlushFrame();
      _flushBulkFrame();
    }, REALTIME_FLUSH_FALLBACK_MS);
  }

  function _clearBulkFlushFallback() {
    if (_bulkFlushFallback === null) return;
    window.clearTimeout(_bulkFlushFallback);
    _bulkFlushFallback = null;
  }

  function _cancelBulkFlushFrame() {
    _clearBulkFlushFallback();
    if (_bulkFlushFrame === null) return;
    if (_bulkFlushFrameIsRaf && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(_bulkFlushFrame);
    } else {
      window.clearTimeout(_bulkFlushFrame);
    }
    _bulkFlushFrame = null;
  }

  /** 待应用品种的应用顺序：可见/搜索命中优先，其余保持入队顺序。
   *  队列长度上限就是品种总数（86），每帧重建顺序的开销可忽略。 */
  function _bulkFlushOrder(): string[] {
    if (_bulkPriority.size === 0) return [..._bulkTickQueue.keys()];
    const priority: string[] = [];
    const rest: string[] = [];
    for (const symbol of _bulkTickQueue.keys()) {
      (_bulkPriority.has(symbol) ? priority : rest).push(symbol);
    }
    return priority.concat(rest);
  }

  /** 应用一帧批量 tick：最多 `BULK_TICK_MAX_SYMBOLS_PER_FRAME` 个品种，
   *  剩余品种顺延到下一帧继续——价格最终全部应用，窗口内到达的帧不丢。 */
  function _flushBulkFrame() {
    if (_bulkTickQueue.size === 0) {
      diagListPending(0);
      return;
    }
    const startedAt = Date.now();
    const epoch = deps.currentEpoch();
    const order = _bulkFlushOrder();
    const limit = Math.min(BULK_TICK_MAX_SYMBOLS_PER_FRAME, order.length);
    for (let i = 0; i < limit; i += 1) {
      const symbol = order[i];
      const ticks = _bulkTickQueue.get(symbol);
      if (ticks === undefined) continue;
      _bulkTickQueue.delete(symbol);
      // 窗口内发生账号切换：旧账号帧整批丢弃（watch flush:"sync" 已清空队列，双保险）。
      if (epoch !== deps.currentEpoch()) {
        clearBulkTicks();
        return;
      }
      for (const tick of ticks) _applyBatchTick(symbol, tick);
    }
    if (_bulkTickQueue.size > 0) {
      diagListFlush(Date.now() - startedAt, _bulkTickQueue.size);
      _scheduleBulkFlushFrame();
      return;
    }
    diagListFlush(Date.now() - startedAt, 0);
  }

  /** 应用窗口内累积的批量 tick（窗口到期/测试显式调用）。
   *  退出列表/切账号时由 stopQuoteWatch 直接丢弃，不在这里强制 flush
   *  （离页后写盘没有意义，反而会在卸载后触发渲染）。 */
  function flushBulkTicks() {
    if (_bulkFlushTimer !== null) {
      window.clearTimeout(_bulkFlushTimer);
      _bulkFlushTimer = null;
    }
    _cancelBulkFlushFrame();
    _flushBulkFrame();
  }

  /** 列表分批优先集：当前可见/搜索命中的品种先刷新（只有列表页调用）。
   *  空数组表示无特别优先，全部按入队顺序；优先级只影响顺序，不影响正确性。 */
  function setListQuotePriority(symbols: readonly string[]) {
    _bulkPriority = new Set(symbols.filter((symbol) => symbol.length > 0));
  }

  /** 丢弃指定品种的内容签名（分时序列被释放后，回到列表首帧必须重新积累）。 */
  function dropSignature(symbol: string) {
    _bulkQuoteSig.delete(symbol);
  }

  /** 账号切换：清空全部内容签名（旧账号行情不得阻止新账号首帧）。 */
  function clearSignatures() {
    _bulkQuoteSig.clear();
  }

  /** 当前批量订阅品种（账号切换后按新上下文重连）。 */
  function watchedQuotes(): string[] | null {
    return _watchedQuotes;
  }

  /** 丢弃待合并帧与定时器（离页/切账号/重建订阅）。 */
  function clearBulkTicks() {
    _bulkTickQueue = new Map();
    if (_bulkFlushTimer !== null) {
      window.clearTimeout(_bulkFlushTimer);
      _bulkFlushTimer = null;
    }
    _cancelBulkFlushFrame();
    diagListPending(0);
  }

  /** 取消「离开列表后的空闲清理」（返回列表/重建订阅/切账号）。 */
  function cancelIdleCleanup() {
    if (_bulkIdleTimer !== null) {
      window.clearTimeout(_bulkIdleTimer);
      _bulkIdleTimer = null;
    }
  }

  /** 离开列表：分时序列先保留，MARKET_LIST_CACHE_IDLE_MS 内返回列表可直接复用，
   *  不必从零重建 86 条 sparkline；超时仍无人观看才释放，避免常驻内存。
   *  详情页正在看的品种始终保留（由详情页自己的订阅维护）；其余序列一并释放，
   *  防止多次进出不同列表后缓存跨品种残留。 */
  function _scheduleBulkIdleCleanup() {
    cancelIdleCleanup();
    _bulkIdleTimer = window.setTimeout(() => {
      _bulkIdleTimer = null;
      // 期间已重新订阅（返回列表）：缓存继续复用。
      if (_watchedQuotes !== null) return;
      const keep = deps.currentWatchedSymbol();
      const stale = Object.keys(deps.tickSeries.value).filter((symbol) => symbol !== keep);
      deps.clearTickSeriesFor(stale);
    }, MARKET_LIST_CACHE_IDLE_MS);
  }

  /** 分时序列缓存品种上限：超出时淘汰不在本次订阅/详情中的旧品种。 */
  function _capTickSeriesCache(keepSymbols: readonly string[]) {
    const keys = Object.keys(deps.tickSeries.value);
    if (keys.length <= TICK_SERIES_SYMBOL_CAP) return;
    const keep = new Set(keepSymbols);
    const watched = deps.currentWatchedSymbol();
    if (watched !== null) keep.add(watched);
    const drop: string[] = [];
    const overflow = keys.length - TICK_SERIES_SYMBOL_CAP;
    for (const key of keys) {
      if (drop.length >= overflow) break;
      if (!keep.has(key)) drop.push(key);
    }
    if (drop.length > 0) deps.clearTickSeriesFor(drop);
  }

  /** 行情中心批量行情订阅（单频道 `md.quotes.batch`）。
   *  86 品种不再各占一条 md.tick 频道/连接：后端把全品种汇总进一条消息，
   *  前端 SSE 连接数恒为 1（`subscribeStream` 断线自动重连，5s REST 轮询兜底）。
   *  只更新 quotes + tickSeries（列表 sparkline 用），K 线仍由详情页单品种订阅。
   *  批量帧按 BULK_TICK_FLUSH_MS 合并，帧内未变化品种按内容签名跳过。 */
  function watchQuotes(symbols: string[]) {
    // 重建订阅时保留已积累的分时序列（返回列表/刷新品种复用缓存）。
    stopQuoteWatch();
    const unique = [...new Set(symbols.filter((symbol) => symbol.length > 0))];
    // 空列表不订阅：保留 stopQuoteWatch 调度的空闲清理，缓存仍会按期释放。
    if (unique.length === 0) return;
    cancelIdleCleanup();
    _watchedQuotes = unique;
    const watch = new Set(unique);
    const epoch = deps.currentEpoch();
    const seq = ++_bulkSeq;
    // 新订阅允许重新尝试 Worker（上一轮可能因瞬时错误被停用）。
    deps.worker.resetBroken();
    deps.worker.start();
    _bulkUnsub = subscribeStream([QUOTE_BATCH_CHANNEL], {
      // 原始字符串直通：有 Worker 就交给它解析，否则主线程解析，SSE 回调不做 JSON.parse。
      onRawMessage: (raw) => {
        // 旧订阅（切列表/切账号重建）的迟到帧：不得写进当前上下文。
        if (seq !== _bulkSeq || epoch !== deps.currentEpoch()) return;
        deps.worker.postFrame(raw, unique, watch, seq, epoch);
      },
    });
    _capTickSeriesCache(unique);
  }

  /** 关闭批量行情订阅（切页/切账号重建前必须调用）。
   *  默认保留已积累的实时序列：详情→返回列表时直接复用条数/走势缓存，不重建 86 张卡片；
   *  空闲 MARKET_LIST_CACHE_IDLE_MS 后由 `_scheduleBulkIdleCleanup` 释放。
   *  `clearSeries=true` 立即释放（账号切换等确定性场景），详情页品种由详情页订阅保留。 */
  function stopQuoteWatch(options: { clearSeries?: boolean } = {}) {
    const watched = _watchedQuotes;
    _bulkUnsub?.();
    _bulkUnsub = null;
    _watchedQuotes = null;
    _bulkSeq += 1;
    // Worker 属于本次订阅：terminate 并丢弃在途帧，迟到的 compact frame 不得写回。
    deps.worker.dispose();
    clearBulkTicks();
    if (options.clearSeries) {
      cancelIdleCleanup();
      if (watched !== null && watched.length > 0) {
        const keep = deps.currentWatchedSymbol();
        deps.clearTickSeriesFor(watched.filter((symbol) => symbol !== keep));
      }
      return;
    }
    if (watched !== null && watched.length > 0) _scheduleBulkIdleCleanup();
  }

  return {
    watchQuotes,
    stopQuoteWatch,
    setListQuotePriority,
    flushBulkTicks,
    clearBulkTicks,
    cancelIdleCleanup,
    handleRaw,
    applyBatchQuotes,
    dropSignature,
    clearSignatures,
    watchedQuotes,
    bulkSeq: () => _bulkSeq,
  };
}
