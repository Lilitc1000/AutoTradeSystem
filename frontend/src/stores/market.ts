/** 行情 store（P1）：品种列表 / K 线 / 实时快照（Redis 快照 + SSE 双通道）。
 *
 * SSE 订阅分两档：
 *  - 列表页：只订阅单频道 `md.quotes.batch`（tq_stream 200–500ms 汇总全品种），
 *    SSE 连接数恒为 1；批量帧按 BULK_TICK_FLUSH_MS 合并，无变化品种不重复写；
 *    合并窗口到期后**分批**应用（每帧最多 BULK_TICK_MAX_SYMBOLS_PER_FRAME 个品种，
 *    可见/搜索命中优先），剩余顺延到下一 rAF 帧，避免 86 品种一次写入形成长任务；
 *  - 详情页：仍订阅 `md.tick.{symbol}` + `md.bar.{symbol}`，逐笔即时更新与 K 线。
 *
 * 账号上下文不变量：quotes/tickSeries 与 active 账号的行情环境绑定；
 * activeId 变化，或 activeId 不变但生效环境变化（SIM↔LIVE），都必须同步清空并用
 * epoch 丢弃在途 REST 响应、重建 SSE，禁止「新上下文 + 旧行情」。
 * bars/instruments 是历史行情与合约元数据，与账号无关，不随切换清空。
 *
 * 实现按职责拆到 `stores/market/`：常量/类型、详情实时帧合并、批量订阅、
 * batch 解析 Worker；本文件保留状态、tick/bar 应用、REST 加载与生命周期。
 */

import { defineStore } from "pinia";
import { ref, toRaw, watch } from "vue";
import {
  marketApi,
  quotesBatch,
  type BarRow,
  type InstrumentItem,
  type QuoteEnvironment,
  type QuoteSnapshot,
} from "../api/market";
import { subscribeStream } from "../api/stream";
import { mergeTickQuote, quoteChangePct, quoteTsMs, restSnapshotIsCurrent } from "../lib/quote";
import {
  applyRealtimeBar,
  barIntervalKey,
  barTsMs,
  BARS_PER_KEY_CAP,
  capBarsHistory,
  capFinalized,
  finalizedAfterRest,
  MAX_BAR_KEYS,
  mergeBarsAfterRest,
  mergeLoadedHistory,
  prependOlderBars,
  type RealtimeBarPayload,
} from "../lib/realtime_bar";
import { describeBarEvent, type BarEventNotice } from "../lib/bar_source";
import { effectiveEnvironment } from "../lib/accountEnvironment";
import { detailPollDelayMs } from "../lib/market_cadence";
import { diagReceived, resetMarketDiag } from "../lib/market_diag";
import { currentTradingDay, setNightOverride } from "../lib/trading_sessions";
import { useTradeAccountsStore } from "./tradeAccounts";
import { BAR_EVENT_CHANNELS, DEFAULT_REALTIME_INTERVALS, type TickPoint } from "./market/constants";
import { createRealtimeFlush } from "./market/realtime_flush";
import { createQuoteWorker } from "./market/quote_worker";
import { createBulkWatch } from "./market/bulk_watch";

export {
  BAR_EVENT_CHANNELS,
  BULK_TICK_FLUSH_MS,
  BULK_TICK_MAX_SYMBOLS_PER_FRAME,
  DEFAULT_REALTIME_INTERVALS,
  QUOTE_WORKER_TIMEOUT_MS,
  REALTIME_FLUSH_BUDGET_MS,
  REALTIME_FLUSH_FALLBACK_MS,
  REALTIME_FLUSH_MAX_ITEMS,
  TICK_SERIES_CAP,
  TICK_SERIES_SYMBOL_CAP,
} from "./market/constants";
export type { TickPoint } from "./market/constants";

/** 分时序列锁定质量：REST 快照不可用/过期/研究时，SSE tick 即使被合并采纳，
 *  也不得再向 tickSeries 追加价格（否则分时图会用过期/研究 tick 续画，伪装实时）。
 *  `closed`（已收盘）不在此列：收盘后仍要保留最近价格/涨跌幅与走势，只是不可执行。
 *  锁定口径与 lib/quote.mergeTickQuote 的质量锁定一致；只有新的 REST 快照能解除。 */
function _intradayBlocked(quality: QuoteSnapshot["quality"]): boolean {
  return quality === "unavailable" || quality === "stale" || quality === "research_only";
}

const MINUTE_MS = 60_000;

/** 收盘空窗（20:00–21:00）判定旧分时序列「明显跨日」的回看窗口：
 *  大于日盘收盘到夜盘开盘的 6h 空窗，保留刚收盘的日盘段，次日开盘再清。 */
const STALE_TICK_LOOKBACK_MS = 12 * 3600_000;

/** epoch ms → 交易分钟序号：分时序列按分钟 upsert 的去重键。 */
function _minuteOf(ts: number): number {
  return Math.floor(ts / MINUTE_MS);
}

export const useMarketStore = defineStore("market", () => {
  const instruments = ref<InstrumentItem[]>([]);
  const quotes = ref<Record<string, QuoteSnapshot>>({});
  const bars = ref<Record<string, BarRow[]>>({}); // key = `${symbol}@${interval}`
  const tickSeries = ref<Record<string, TickPoint[]>>({}); // 分时图序列（订阅起积累）
  /** 每品种最近一条 canonical bar 事件（冲突/落盘跳过）；只来自订阅，不轮询。 */
  const barEvents = ref<Record<string, BarEventNotice>>({});
  const loading = ref(false);
  const error = ref<string | null>(null);
  let _unsub: (() => void) | null = null;
  let _poll: number | null = null;
  /** 当前订阅的品种（账号切换时据此重建 SSE 连接）。 */
  let _watchedSymbol: string | null = null;
  /** 详情页实时帧需要处理的周期集合（当前图表周期 + 1m/5m）；其他周期帧直接丢弃。 */
  let _watchedIntervals = new Set<string>(DEFAULT_REALTIME_INTERVALS);
  /** 订阅代际：stopWatch/重建后递增，旧连接迟到帧一律丢弃。 */
  let _watchSeq = 0;
  /** 已定稿 bar 的 ts 集合，key = `${symbol}@${interval}`（forming 不得覆盖 final）。
   *  只保留最近 `BAR_FINALIZED_CAP` 个 ts，避免长期运行无限增长。 */
  const _barFinalized = new Map<string, Set<string>>();
  /** 每个 key 的 loadBars 请求序号：后到的旧响应一律丢弃，不得覆盖新结果。 */
  const _barRequestSeq = new Map<string, number>();
  /** 每个 key 是否还有更早历史（后端 `has_more`）；缺失/未知按 false（不无限空请求）。 */
  const _barHasMore = new Map<string, boolean>();
  /** 每个 key 的 loadOlderBars 请求序号 + 在途保护：同 key 不并发重复拉同一页。 */
  const _barOlderSeq = new Map<string, number>();
  const _barOlderInFlight = new Set<string>();
  /** 每个 key 最近一次 SSE 已应用 bar 的 ts（时间水位）：旧 REST 据此合并。 */
  const _barLiveTs = new Map<string, string>();
  /** bars key 访问顺序（LRU 淘汰用），防止多品种多周期无限累积。 */
  const _barTouched = new Map<string, number>();
  let _barTouchClock = 0;
  /** 每个品种最近一次已采纳行情时间（SSE tick 或 REST）：旧 REST 不得回退更新价。 */
  const _lastQuoteMs = new Map<string, number>();
  /** 账号上下文 epoch：切换账号即递增，在途行情响应（旧账号环境/来源）一律丢弃。 */
  let _epoch = 0;

  /** 当前账号实际行情环境：effective_environment 优先，缺失按声明 environment 推导。
   *  UNKNOWN/缺失时返回 null（不猜），交 tick 自身环境兜底。 */
  function _activeEnvironment(): QuoteEnvironment | null {
    const active = useTradeAccountsStore().active;
    if (!active) return null;
    const raw = active.effective_environment ?? active.environment ?? null;
    return raw === null ? null : effectiveEnvironment(raw);
  }

  /** 丢弃某品种已积累的实时分时点（bars 历史不受影响）。
   *  REST 质量转为不可用/过期/研究时，旧实时线不得继续显示；质量恢复后由后续
   *  REST 快照解除锁定，tick 会从空序列重新积累。 */
  function _dropTickSeries(symbol: string) {
    if (!(symbol in tickSeries.value)) return;
    const next = { ...tickSeries.value };
    delete next[symbol];
    tickSeries.value = next;
  }

  /** 跨交易日重新激活/切换品种：序列末点已不在当前交易日窗口时丢弃旧序列。
   *  同一交易日内 KeepAlive 返回不清（否则分时线的 tick 段会凭空消失）。
   *  切换点是 **21:00 夜盘开盘**（主流期货软件口径）：20:00–20:59 仍是当前交易日，
   *  刚收盘的日盘段天然在窗口内；21:00 起 currentTradingDay 切到「明日」、start 落在
   *  当天 21:00，旧日日盘点一律清掉。未到本交易日开盘（now < start，边界兜底）时只清
   *  「明显跨日」的旧序列。只清 tickSeries，bars 是历史行情不受影响。 */
  function _pruneStaleTickSeries(symbol: string) {
    const series = tickSeries.value[symbol];
    const last = series?.[series.length - 1];
    if (!series || last === undefined || !Number.isFinite(last.ts)) return;
    const { start, end } = currentTradingDay(symbol);
    // 12h 明显大于「日盘收盘 15:00 → 夜盘开盘 21:00」的 6h 空窗，不会误清刚收盘的日盘段。
    const cutoff = Date.now() < start ? start - STALE_TICK_LOOKBACK_MS : start;
    if (last.ts < cutoff || last.ts > end) _dropTickSeries(symbol);
  }

  /** 记录该品种最近已采纳行情时间（单调前进；非法时间不更新）。 */
  function _markQuoteTs(symbol: string, ts: string | null | undefined) {
    const ms = quoteTsMs(ts);
    if (ms === null) return;
    const previous = _lastQuoteMs.get(symbol);
    if (previous === undefined || ms > previous) _lastQuoteMs.set(symbol, ms);
  }

  /**
   * REST 快照时间早于已采纳的 SSE tick：只合并质量/来源等元信息，保留更新价。
   *
   * 5s 兜底轮询可能读到较旧的 Redis 快照，但它的 quality 仍是后端权威判断
   * （例如收盘/过期/恢复可执行）。价格、时间、盘口等实时字段必须保留 tick 值；
   * 跨源（source 变化）时不拼接，整条跳过等下一轮更新。
   */
  function _mergeOlderRest(
    previous: QuoteSnapshot | undefined,
    incoming: QuoteSnapshot,
  ): QuoteSnapshot | null {
    if (!previous) return incoming;
    if (
      incoming.source !== null &&
      incoming.source !== undefined &&
      previous.source !== null &&
      previous.source !== undefined &&
      incoming.source !== previous.source
    ) {
      return null;
    }
    return {
      ...previous,
      quality: incoming.quality ?? previous.quality,
      environment: incoming.environment ?? previous.environment,
      quote_unavailable_reason: incoming.quote_unavailable_reason ?? null,
      account_id: incoming.account_id ?? previous.account_id,
      available: incoming.available ?? previous.available,
      capability: incoming.capability ?? previous.capability,
    };
  }

  // 详情实时帧合并与列表批量订阅按职责拆到子模块；先声明 bulk 供 worker 延迟回调。
  const realtime = createRealtimeFlush({
    applyTick: (symbol, tick, seriesCap) => _applyTick(symbol, tick, seriesCap),
    applyBar: (symbol, payload) => _applyBar(symbol, payload),
    currentEpoch: () => _epoch,
    currentIntervals: () => _watchedIntervals,
  });
  const workerRef: { current: ReturnType<typeof createQuoteWorker> | null } = { current: null };
  const bulk = createBulkWatch({
    applyTick: (symbol, tick, seriesCap) => _applyTick(symbol, tick, seriesCap),
    currentWatchedSymbol: () => _watchedSymbol,
    currentEpoch: () => _epoch,
    clearTickSeriesFor: (symbols) => _clearTickSeriesFor(symbols),
    tickSeries,
    quotes,
    worker: {
      start: () => workerRef.current?.start() ?? false,
      dispose: () => workerRef.current?.dispose(),
      postFrame: (raw, symbols, watchSet, seq, epoch) =>
        workerRef.current?.postFrame(raw, symbols, watchSet, seq, epoch),
      resetBroken: () => workerRef.current?.resetBroken(),
    },
  });
  workerRef.current = createQuoteWorker({
    handleRaw: (raw, symbols, watchSet, seq, epoch) =>
      bulk.handleRaw(raw, symbols, watchSet, seq, epoch),
    applyQuotes: (batchQuotes, watchSet, keys) =>
      bulk.applyBatchQuotes(batchQuotes, watchSet, keys),
    currentBulkSeq: () => bulk.bulkSeq(),
    currentEpoch: () => _epoch,
  });

  /** 清空指定品种的实时分时与时间水位（离开行情列表时释放，保留其余品种）。 */
  function _clearTickSeriesFor(symbols: readonly string[]) {
    let next: Record<string, TickPoint[]> | null = null;
    for (const symbol of symbols) {
      _lastQuoteMs.delete(symbol);
      // 分时序列已释放：下次回到列表/详情的同内容首帧必须重新积累一个点。
      // 不同步清签名会被批量路由当作「无变化」跳过，表现为返回列表后 sparkline 一直为空。
      bulk.dropSignature(symbol);
      if (!(symbol in tickSeries.value)) continue;
      next ??= { ...tickSeries.value };
      delete next[symbol];
    }
    if (next !== null) tickSeries.value = next;
  }

  /** 账号上下文变化：同步清空旧行情并作废在途请求/旧订阅。
   *  除 activeId 外，activeId 不变但环境 SIM→LIVE（管理员纠正/后端生效）同样要
   *  清空并按新环境重判——否则旧 SIM 的 TQ 主报价会残留到 LIVE。
   *  flush:"sync" 保证赋值瞬间完成清空，后续 refreshQuote/loadQuotes 一定拿到
   *  新 epoch，不依赖事件/页面 watch 的触发时序。 */
  function _resetForAccountChange() {
    _epoch += 1;
    quotes.value = {};
    tickSeries.value = {};
    _lastQuoteMs.clear();
    bulk.clearSignatures();
    // 旧账号的实时帧不得在新账号上下文里 flush。
    realtime.clear();
    bulk.cancelIdleCleanup();
    // 旧账号/旧环境的 SSE 连接必须停掉；仍在看详情页/行情列表时用新上下文重连。
    const watching = _watchedSymbol;
    if (watching !== null) watchSymbol(watching, [..._watchedIntervals]);
    const bulkSymbols = bulk.watchedQuotes();
    if (bulkSymbols !== null) bulk.watchQuotes(bulkSymbols);
  }

  watch(
    [() => useTradeAccountsStore().activeId, _activeEnvironment],
    _resetForAccountChange,
    { flush: "sync" },
  );

  async function loadInstruments() {
    loading.value = true;
    error.value = null;
    try {
      instruments.value = (await marketApi.instruments()).instruments;
      // 后端数据驱动的夜盘标志 → 注册到时段表（红枣 CJ 等无夜盘品种自动正确）
      for (const it of instruments.value) {
        if (typeof it.has_night === "boolean") setNightOverride(it.symbol, it.has_night);
      }
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
    } finally {
      loading.value = false;
    }
  }

  /** 批量刷新行情快照（行情列表页轮询用——一次请求覆盖全部品种）。
   *  后端对不可用品种可能返回 unavailable 条目，也可能直接省略；无论哪种，
   *  本次请求未返回的品种都必须从 quotes 移除，否则旧快照会一直显示为「实时」
   *  ——历史数据不得伪装实时。 */
  async function loadQuotes(symbols: string[]) {
    if (symbols.length === 0) return;
    const epoch = _epoch;
    try {
      const map = await quotesBatch(symbols);
      // 账号已切换：旧账号的批量快照不得合并进新账号（即使只是部分 symbol）。
      if (epoch !== _epoch) return;
      const next: Record<string, QuoteSnapshot> = { ...quotes.value };
      for (const symbol of symbols) {
        const snapshot = map[symbol];
        if (!snapshot) {
          delete next[symbol];
          // 后端省略条目同样代表该品种本轮不可用，旧分时不得伪装实时。
          _dropTickSeries(symbol);
          continue;
        }
        // 5s 兜底不得回退 SSE 已合并的更新价：旧快照只允许更新质量元信息。
        if (restSnapshotIsCurrent(_lastQuoteMs.get(symbol), snapshot.ts)) {
          next[symbol] = snapshot;
          _markQuoteTs(symbol, snapshot.ts);
          if (_intradayBlocked(snapshot.quality)) _dropTickSeries(symbol);
          continue;
        }
        const merged = _mergeOlderRest(quotes.value[symbol], snapshot);
        if (!merged) continue;
        next[symbol] = merged;
        if (_intradayBlocked(merged.quality)) _dropTickSeries(symbol);
      }
      quotes.value = next;
    } catch {
      // 轮询失败静默（下次重试）；旧快照由展示层按 ts 降级为延迟/过期，不冒充实时。
    }
  }

  /** 记录某 key 最近一次 SSE 应用到的 bar 时间（单调前进；非法时间忽略）。 */
  function _markBarLiveTs(key: string, ts: string | null | undefined) {
    if (typeof ts !== "string" || ts.length === 0) return;
    const ms = barTsMs(ts);
    if (!Number.isFinite(ms)) return;
    const previous = _barLiveTs.get(key);
    if (previous === undefined || ms >= barTsMs(previous)) _barLiveTs.set(key, ts);
  }

  /** 释放单个 bars key 的序列/定稿集合/水位（不触发额外响应式写入）。 */
  function _dropBarKey(key: string) {
    _barFinalized.delete(key);
    _barRequestSeq.delete(key);
    _barHasMore.delete(key);
    // 递增/删除在途序号：迟到响应看到序号不一致即丢弃，不得再写已释放的 key。
    _barOlderSeq.delete(key);
    _barOlderInFlight.delete(key);
    _barLiveTs.delete(key);
    _barTouched.delete(key);
    // 按 key 删除：整体替换 ref 会让所有读取 bars 的 computed 失效重算。
    if (key in bars.value) delete bars.value[key];
  }

  /** bars key LRU：超过上限时淘汰最久未访问且不属于当前订阅品种的 key。 */
  function _touchBarKey(key: string) {
    _barTouchClock += 1;
    _barTouched.delete(key);
    _barTouched.set(key, _barTouchClock);
    while (_barTouched.size > MAX_BAR_KEYS) {
      let evicted = false;
      for (const candidate of _barTouched.keys()) {
        if (_watchedSymbol !== null && candidate.startsWith(`${_watchedSymbol}@`)) continue;
        _dropBarKey(candidate);
        evicted = true;
        break;
      }
      // 全部 key 都属于当前订阅品种（单品种最多 8 周期），不再强行淘汰。
      if (!evicted) break;
    }
  }

  /** 离开品种详情页/切换品种：释放该品种全部周期的 K 线与定稿集合。
   *  页面再次进入会重新 loadBars；不清理会导致多品种 × 多周期永久驻留。 */
  function releaseSymbol(symbol: string) {
    const prefix = `${symbol}@`;
    const keys = Object.keys(bars.value).filter((key) => key.startsWith(prefix));
    for (const key of keys) _dropBarKey(key);
    // 事件提示属于该品种：离开详情后不保留，避免下次进入显示旧冲突。
    if (symbol in barEvents.value) delete barEvents.value[symbol];
    // bars 中已不存在但缓存仍残留的 key 一并清理
    for (const key of [..._barFinalized.keys()]) {
      if (key.startsWith(prefix)) _barFinalized.delete(key);
    }
    for (const key of [..._barLiveTs.keys()]) {
      if (key.startsWith(prefix)) _barLiveTs.delete(key);
    }
    for (const key of [..._barRequestSeq.keys()]) {
      if (key.startsWith(prefix)) _barRequestSeq.delete(key);
    }
    for (const key of [..._barHasMore.keys()]) {
      if (key.startsWith(prefix)) _barHasMore.delete(key);
    }
    for (const key of [..._barOlderSeq.keys()]) {
      if (key.startsWith(prefix)) _barOlderSeq.delete(key);
    }
    for (const key of [..._barOlderInFlight]) {
      if (key.startsWith(prefix)) _barOlderInFlight.delete(key);
    }
    for (const key of [..._barTouched.keys()]) {
      if (key.startsWith(prefix)) _barTouched.delete(key);
    }
  }

  async function loadBars(symbol: string, interval: string, limit = BARS_PER_KEY_CAP) {
    const key = `${symbol}@${interval}`;
    const seq = (_barRequestSeq.get(key) ?? 0) + 1;
    _barRequestSeq.set(key, seq);
    error.value = null;
    try {
      const result = await marketApi.bars(symbol, interval, limit);
      // 同 key 已有更新请求返回：旧响应直接丢弃，不得覆盖新结果。
      if (_barRequestSeq.get(key) !== seq) return null;
      // 首屏只拉尾部窗口；调用方传更大 limit 时同样按默认页截断。
      const restBars =
        result.bars.length > BARS_PER_KEY_CAP
          ? result.bars.slice(result.bars.length - BARS_PER_KEY_CAP)
          : result.bars;
      const existing = bars.value[key];
      const tail = mergeBarsAfterRest(
        restBars,
        existing,
        _barFinalized.get(key),
        _barLiveTs.get(key) ?? null,
      );
      // REST 尾部重载不得丢弃用户已向前加载的更早历史（只拼接严格更早的行）。
      const merged = capBarsHistory(mergeLoadedHistory(existing, tail));
      // REST 历史默认已落盘（final）：登记末窗口 ts，后续同 ts forming 不得覆盖。
      // 例外：后端 day forming 行显式 final=false，不能登记（否则 SSE 同日
      // forming 会被误判为覆盖 final，导致日 K 盘中停在旧值）。
      _barFinalized.set(
        key,
        finalizedAfterRest(merged, restBars, _barFinalized.get(key)),
      );
      _barHasMore.set(key, result.has_more === true);
      // 按 key 就地写：其他周期/品种的 bars 更新不会让本图 computed 失效。
      bars.value[key] = merged;
      _touchBarKey(key);
      return { ...result, bars: merged };
    } catch (e) {
      // 旧请求失败同样不得覆盖新请求的错误/成功状态。
      if (_barRequestSeq.get(key) !== seq) return null;
      error.value = e instanceof Error ? e.message : String(e);
      return null;
    }
  }

  /**
   * 向更早历史分页（`GET /bars?before=`）：把一页前置到该 key。
   *
   * - `beforeTs` 必须严格早于当前首根（页面传首根 ts）；后端开区间分页；
   * - 同 key 在途保护：并发/重复滚动只允许一个请求，后到的直接返回 null；
   * - 序号 + key 存在性双重校验：切品种/释放/更新请求返回后，旧响应一律丢弃；
   * - 只前置、不动现有元素对象：SSE 已更新的末根/最新行不得被旧 REST 覆盖；
   * - 返回本次实际前置的页（时间升序），供图表窗口 prepend。
   */
  async function loadOlderBars(
    symbol: string,
    interval: string,
    beforeTs: string,
    limit = BARS_PER_KEY_CAP,
  ) {
    const key = `${symbol}@${interval}`;
    // 后端已明确没有更早历史：不再发空请求（重试走 loadBars/重新进入）。
    if ((_barHasMore.get(key) ?? true) === false) {
      return { symbol, interval, bars: [] as BarRow[], source: "cached", has_more: false };
    }
    if (_barOlderInFlight.has(key)) return null;
    const seq = (_barOlderSeq.get(key) ?? 0) + 1;
    _barOlderSeq.set(key, seq);
    _barOlderInFlight.add(key);
    try {
      const result = await marketApi.bars(symbol, interval, limit, beforeTs);
      // 请求期间被释放/切品种/新请求覆盖：旧响应不得写回。
      if (_barOlderSeq.get(key) !== seq || !(key in bars.value)) return null;
      const existing = bars.value[key];
      const older = prependOlderBars(existing, result.bars);
      // prependOlderBars 返回的是完整序列；只有发生前置时才需要写。
      if (older.length > existing.length) {
        bars.value[key] = capBarsHistory(older);
        _touchBarKey(key);
      }
      _barHasMore.set(key, result.has_more === true);
      // 本次实际新增的页 = 合并后比 existing 多出的头部，供图表窗口 prepend。
      const added = older.length > existing.length ? older.slice(0, older.length - existing.length) : [];
      return { ...result, bars: added, has_more: result.has_more === true };
    } catch (e) {
      if (_barOlderSeq.get(key) !== seq) return null;
      error.value = e instanceof Error ? e.message : String(e);
      return null;
    } finally {
      // 只有仍是最新请求才清在途标记（新请求可能已接手，不应被旧 finally 清掉）。
      if (_barOlderSeq.get(key) === seq) _barOlderInFlight.delete(key);
    }
  }

  async function refreshQuote(symbol: string) {
    const epoch = _epoch;
    try {
      const quote = await marketApi.quote(symbol);
      // 账号切换前发出的请求：来源/环境/quality 都属于旧账号，不能覆盖新账号快照。
      if (epoch !== _epoch) return;
      // 10s 兜底同样不得回退 SSE 已合并的更新价（只允许更新质量元信息）。
      const current = restSnapshotIsCurrent(_lastQuoteMs.get(symbol), quote.ts);
      const merged = current ? quote : _mergeOlderRest(quotes.value[symbol], quote);
      if (!merged) return;
      if (current) _markQuoteTs(symbol, quote.ts);
      // REST 质量锁定：旧实时分时点必须清空（bars 历史保留），不显示为实时线。
      if (_intradayBlocked(merged.quality)) _dropTickSeries(symbol);
      quotes.value = { ...quotes.value, [symbol]: merged };
    } catch (e) {
      if (epoch !== _epoch) return;
      error.value = e instanceof Error ? e.message : String(e);
    }
  }

  /** tick → 当前快照 + 分时序列（单品种/批量订阅共用，账号隔离与合并规则唯一入口）。 */
  function _applyTick(symbol: string, tick: QuoteSnapshot, seriesCap: number) {
    const tradeAccounts = useTradeAccountsStore();
    const activeId = tradeAccounts.activeId;
    // 账号隔离：tick 带其他账号 id（含无 active 账号时）直接拒绝。
    if (
      tick.account_id !== null &&
      tick.account_id !== undefined &&
      tick.account_id !== activeId
    ) {
      return;
    }
    // 按 source 分流——TQ tick 不得覆盖 CTP 主报价；两源不同即整块切换，
    // 不跨源续接基准/盘口。合并规则在 lib/quote.mergeTickQuote（单测覆盖）。
    // 乱序 SSE 帧（ts 早于已采纳行情）不得把价格拉回旧值。
    const tickMs = quoteTsMs(tick.ts);
    const lastMs = _lastQuoteMs.get(symbol);
    if (tickMs !== null && lastMs !== undefined && tickMs < lastMs) return;
    const { quote: merged, accept } = mergeTickQuote(quotes.value[symbol], tick, {
      environment: _activeEnvironment(),
      accountId: activeId,
    });
    if (!accept) return;
    _markQuoteTs(symbol, tick.ts ?? merged.ts);
    // tick 不带 change_pct：仅在同源快照下用同源 pre_settlement 补算，缺失保持 null。
    if (merged.change_pct === null || merged.change_pct === undefined) {
      const pct = quoteChangePct(merged);
      if (pct !== null) merged.change_pct = pct;
    }
    // 直接更新目标品种：禁止每 tick 浅拷贝整个 quotes 表（86 品种高频 tick 会拖慢渲染）。
    quotes.value[symbol] = merged;
    // REST 快照已锁定不可用/过期/研究时，tick 即使 accept=true 也不能
    // 续画分时图；质量只能由新的 REST 快照恢复，之后 tick 才重新计入序列。
    // 同时丢弃锁定前积累的旧实时点，避免锁定后仍显示旧线（bars 历史保留）。
    if (_intradayBlocked(merged.quality)) {
      _dropTickSeries(symbol);
      return;
    }
    const point: TickPoint = {
      ts: Date.parse(String(tick.ts)) || Date.now(),
      price: Number(tick.last),
      avg: tick.avg === null || tick.avg === undefined ? null : Number(tick.avg),
      volume: Number(tick.volume) || 0,
    };
    if (!Number.isFinite(point.price) || point.price <= 0) return;
    // 按交易分钟 upsert：分时图 x 轴是交易分钟坐标，同分钟每个 tick 都 push 会让
    // 同一 x 叠多个点（价格线回折、hover 多行）。同一分钟只保留最后一个点的
    // price/avg/volume，ts 同步更新为末笔 tick 的时间（否则时间与值错配；
    // buildIntraday 也按分钟取最后一笔），只有新分钟才追加并按上限裁剪；
    // 全程原地写入，不复制数组。
    const series = tickSeries.value[symbol];
    if (series === undefined) {
      tickSeries.value[symbol] = [point];
    } else {
      const last = series[series.length - 1];
      if (last !== undefined && _minuteOf(last.ts) === _minuteOf(point.ts)) {
        last.ts = point.ts;
        last.price = point.price;
        last.avg = point.avg;
        last.volume = point.volume;
      } else {
        series.push(point);
        if (series.length > seriesCap) series.splice(0, series.length - seriesCap);
      }
    }
  }

  /** md.bar 帧 → 对应周期 bars（forming 更新末根/final 替换追加；forming 不得覆盖 final）。 */
  function _applyBar(symbol: string, payload: RealtimeBarPayload) {
    if (typeof payload.symbol === "string" && payload.symbol !== symbol) return;
    const interval = barIntervalKey(payload.interval_minutes);
    if (interval === null) return;
    const key = `${symbol}@${interval}`;
    const finalized = _barFinalized.get(key) ?? new Set<string>();
    const update = applyRealtimeBar(bars.value[key], payload, finalized);
    if (!update) return;
    _barFinalized.set(key, capFinalized(update.finalized));
    // 只按内存硬上限裁剪：详情页可能已向前加载完整历史（1m 约 177k），
    // 不能因为末根追加把它裁回 20k 默认页。
    const nextBars = capBarsHistory(update.bars);
    _markBarLiveTs(key, update.bars[update.bars.length - 1]?.ts);
    bars.value[key] = nextBars;
    _touchBarKey(key);
  }

  /** canonical 冲突/落盘跳过 → 详情页非阻塞提示；只保留当前订阅品种的一条。 */
  function _noteBarEvent(symbol: string, payload: Record<string, unknown>) {
    const notice = describeBarEvent(payload);
    if (notice === null || notice.symbol !== symbol) return;
    barEvents.value[symbol] = notice;
  }

  /** 实时订阅（md.tick.{symbol} + md.bar.{symbol} + canonical 事件频道）：
   *  快照/分时增量 + K 线更新；事件频道只用于低频非阻塞提示。
   *  后端单连接频道上限 20，这里只有 4 个频道，安全。
   *  `intervals` = 需要实时处理的周期（页面传当前图表周期 + 1m/5m；缺省仅 1m/5m）。 */
  function watchSymbol(symbol: string, intervals: readonly string[] = DEFAULT_REALTIME_INTERVALS) {
    stopWatch();
    _watchedSymbol = symbol;
    // 跨交易日重新激活/切品种：旧交易日的 tickSeries 残留点不得进入当前分时。
    _pruneStaleTickSeries(symbol);
    _watchedIntervals = new Set(
      intervals.length > 0 ? intervals : DEFAULT_REALTIME_INTERVALS,
    );
    // 重新进入/切换品种：诊断计数从头统计，现场判断当前品种的合并效果。
    resetMarketDiag();
    const epoch = _epoch;
    const seq = ++_watchSeq;
    const tickChannel = `md.tick.${symbol}`;
    const barChannel = `md.bar.${symbol}`;
    _unsub = subscribeStream([tickChannel, barChannel, ...BAR_EVENT_CHANNELS], {
      onMessage: (msg) => {
        // 旧订阅（切品种/切账号重建）的迟到帧：不得写进当前账号/品种。
        if (seq !== _watchSeq) return;
        // 账号已切换（epoch 变化）后旧连接的迟到帧：同样丢弃。
        if (epoch !== _epoch) return;
        if (!msg.payload) return;
        if (BAR_EVENT_CHANNELS.includes(msg.channel)) {
          _noteBarEvent(symbol, msg.payload);
          return;
        }
        if (msg.channel === barChannel) {
          // 只入队（轻量），合并后由 flush 统一应用，避免逐帧同步合并。
          diagReceived();
          realtime.enqueueBar(symbol, msg.payload as unknown as RealtimeBarPayload);
          return;
        }
        if (msg.channel !== tickChannel) return;
        diagReceived();
        realtime.enqueueTick(symbol, msg.payload as unknown as QuoteSnapshot);
      },
    });
    // SSE 之外的兜底轮询（断线/慢网时保持数据新鲜）。closed 时降频到 30s，
    // unavailable 用 5s 短恢复感知；恢复可执行质量后按下一轮自动回到 10s。
    _startDetailPoll(symbol, seq);
  }

  /** 详情页兜底轮询：按当前质量决定下一轮间隔（closed 30s、unavailable 5s、常规 10s）。
   *  用递归 setTimeout 而非固定 setInterval，质量变化无需重建订阅即可生效。 */
  function _startDetailPoll(symbol: string, seq: number) {
    if (_poll !== null) {
      window.clearTimeout(_poll);
      _poll = null;
    }
    const delay = detailPollDelayMs(quotes.value[symbol]?.quality);
    _poll = window.setTimeout(() => {
      _poll = null;
      if (seq !== _watchSeq || _watchedSymbol !== symbol) return;
      // refreshQuote 内部已吞错；完成后按最新质量重新排下一轮。
      void refreshQuote(symbol).finally(() => {
        if (seq !== _watchSeq || _watchedSymbol !== symbol) return;
        _startDetailPoll(symbol, seq);
      });
    }, delay);
  }

  /** 切周期后更新需要实时处理的周期集合（不重建 SSE）。
   *  已入队但不再需要的周期帧一并丢弃。 */
  function setWatchIntervals(intervals: readonly string[]) {
    const next = new Set(intervals.filter((item) => item.length > 0));
    if (next.size === 0) for (const item of DEFAULT_REALTIME_INTERVALS) next.add(item);
    _watchedIntervals = next;
    realtime.retainIntervals(next);
  }

  function stopWatch() {
    _unsub?.();
    _unsub = null;
    _watchedSymbol = null;
    _watchSeq += 1;
    // 旧订阅的未处理帧一律丢弃：stop 之后 flush 不得再写旧品种/旧账号。
    realtime.clear();
    if (_poll !== null) {
      window.clearTimeout(_poll);
      _poll = null;
    }
  }

  /** 非响应式读取分时序列：列表 sparkline 按 1s 节流重建时使用。
   *  若直接读响应式 tickSeries，每个 tick 的 `push` 都会触发 computed 全量重算，
   *  250ms 的合并窗口就失去意义。返回的是同一个底层对象（不复制）。 */
  function rawTickSeries(): Record<string, TickPoint[]> {
    return toRaw(tickSeries.value);
  }

  return {
    instruments,
    quotes,
    bars,
    tickSeries,
    barEvents,
    loading,
    error,
    loadInstruments,
    loadBars,
    loadOlderBars,
    loadQuotes,
    refreshQuote,
    releaseSymbol,
    watchSymbol,
    setWatchIntervals,
    /** 立即应用待合并的实时帧（测试/诊断；生产由 rAF 或 100ms 定时器触发）。
     *  `force=true` 忽略预算，供离页/停订阅前一次性写完全部 final/末根。 */
    flushRealtime: realtime.flush,
    /** 是否仍有待应用的实时帧。 */
    hasPendingRealtime: realtime.hasPendingRealtime,
    stopWatch,
    watchQuotes: bulk.watchQuotes,
    stopQuoteWatch: bulk.stopQuoteWatch,
    setListQuotePriority: bulk.setListQuotePriority,
    rawTickSeries,
  };
});
