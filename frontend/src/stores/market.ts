/** 行情 store（P1）：品种列表 / K 线 / 实时快照（Redis 快照 + SSE 双通道）。
 *
 * SSE 订阅分两档：
 *  - 列表页：只订阅单频道 `md.quotes.batch`（tq_stream 200–500ms 汇总全品种），
 *    SSE 连接数恒为 1；批量帧按 BULK_TICK_FLUSH_MS 合并，无变化品种不重复写；
 *    合并窗口到期后**分批**应用（每帧最多 BULK_TICK_MAX_SYMBOLS_PER_FRAME 个品种，
 *    可见/搜索命中优先），剩余顺延到下一 rAF 帧，避免 86 品种一次写入形成长任务；
 *  - 详情页：仍订阅 `md.tick.{symbol}` + `md.bar.{symbol}`，逐笔即时更新与 K 线。
 *
 * 账号上下文不变量（F80）：quotes/tickSeries 与 active 账号的行情环境绑定；
 * activeId 变化，或 activeId 不变但生效环境变化（SIM↔LIVE），都必须同步清空并用
 * epoch 丢弃在途 REST 响应、重建 SSE，禁止「新上下文 + 旧行情」。
 * bars/instruments 是历史行情与合约元数据，与账号无关，不随切换清空。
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
import {
  mergeTickQuote,
  quoteChangePct,
  quoteTsMs,
  restSnapshotIsCurrent,
} from "../lib/quote";
import {
  parseQuoteBatch,
  quoteContentKey,
  QUOTE_BATCH_CHANNEL,
} from "../lib/quote_batch";
import {
  applyRealtimeBar,
  barIntervalKey,
  barTsMs,
  BARS_PER_KEY_CAP,
  capFinalized,
  finalizedAfterRest,
  MAX_BAR_KEYS,
  mergeBarsAfterRest,
  type RealtimeBarPayload,
} from "../lib/realtime_bar";
import { describeBarEvent, type BarEventNotice } from "../lib/bar_source";
import { effectiveEnvironment } from "../lib/accountEnvironment";
import { MARKET_LIST_CACHE_IDLE_MS } from "../lib/market_list_cache";
import { detailPollDelayMs } from "../lib/market_cadence";
import type {
  QuoteBatchWorkerFrameRequest,
  QuoteBatchWorkerFrameResponse,
} from "../workers/quoteBatch.worker";
import {
  diagApplied,
  diagDropped,
  diagFlush,
  diagListFlush,
  diagListPending,
  diagQueued,
  diagReceived,
  resetMarketDiag,
} from "../lib/market_diag";
import {
  isFinalFrame,
  mergePendingBar,
  mergePendingTick,
  pendingBarFrames,
  type PendingBar,
  type PendingTick,
} from "../lib/realtime_queue";
import { currentTradingDay, setNightOverride } from "../lib/trading_sessions";
import { useTradeAccountsStore } from "./tradeAccounts";

export interface TickPoint {
  ts: number;
  price: number;
  avg: number | null;
  volume?: number; // 分时成交量副图（tick/bar 均带）
}

/** 详情页单品种分时序列上限。 */
export const TICK_SERIES_CAP = 3000;
/** 列表批量订阅每品种点数上限：86 品种同时实时，内存必须低于详情页单品种序列。 */
const BULK_TICK_SERIES_CAP = 600;
/** 列表批量快照合并窗口（ms）：后端 batch 每 200–500ms 一条，一帧含全品种。
 *  逐帧写 quotes/tickSeries 会让 86 张卡片跟着刷新；这里只合并「响应式写入时机」，
 *  不丢数据——窗口内同品种的多帧按到达顺序全部应用。
 *  250ms 是「价格文本仍跟手」与「列表重渲染次数」的折中：走势图由 MarketView
 *  单独按 1s 节流刷新（见 lib/market_cadence.LIST_SPARK_MS），不受该窗口影响。 */
export const BULK_TICK_FLUSH_MS = 250;
/** 单帧最多应用的列表品种数（16–32 区间）：86 品种一次性同步写入会形成长任务，
 *  拖住滚动/hover。超出部分顺延到下一 rAF 帧继续（价格最终全部应用，不丢更新）；
 *  页面通过 `setListQuotePriority` 把当前可见/搜索命中的品种排到前面。 */
export const BULK_TICK_MAX_SYMBOLS_PER_FRAME = 24;
/** 分时序列缓存驻留品种数上限：列表 86 品种 + 详情品种仍远低于该值；
 *  超出时按旧序列淘汰，防止长期运行后 tickSeries 无限增长。 */
export const TICK_SERIES_SYMBOL_CAP = 128;
/** 详情页实时 bar 默认只处理分时依赖的周期（1m/5m）；当前图表周期由页面补充。
 *  其他周期的实时帧直接丢弃，切回时由 REST 加载——避免 8 个周期同时增量更新主线程。 */
export const DEFAULT_REALTIME_INTERVALS: readonly string[] = ["1m", "5m"];
/** 实时帧合并 flush 的兜底间隔：后台标签页 rAF 不触发，靠该定时器保证数据不积压。 */
export const REALTIME_FLUSH_FALLBACK_MS = 100;
/** 单次 flush 最多应用的帧数：超出后丢弃 forming/旧帧，final 与末根顺延到下一帧。 */
export const REALTIME_FLUSH_MAX_ITEMS = 200;
/** 单次 flush 的同步预算（ms）：超出即停止应用，避免一帧长任务阻塞交互。 */
export const REALTIME_FLUSH_BUDGET_MS = 8;
/** batch 解析 Worker 单帧超时：超时即回退主线程（并从当前帧起停用 Worker），行情不丢。 */
export const QUOTE_WORKER_TIMEOUT_MS = 1_000;
/** canonical 缺口/冲突事件频道（CTP-B）：按 symbol 过滤后给详情页做非阻塞提示。
 *  事件是低频审计帧，不进入任何轮询/列表刷新路径。 */
export const BAR_EVENT_CHANNELS: readonly string[] = [
  "md.bar.final_conflict",
  "md.bar.persist_skipped_existing",
];

/** batch 帧等待 Worker 响应的上下文：超时/错误时用它回退主线程解析。 */
interface _QuoteWorkerPending {
  raw: string;
  symbols: string[];
  watch: ReadonlySet<string>;
  seq: number;
  epoch: number;
  timer: number;
}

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
  /** 详情页实时帧合并队列：SSE 回调只入队（按 symbol / 周期保留最新），
   *  rAF 或 100ms 定时器一次性应用，避免逐帧触发 quotes/tickSeries/bars 的响应式写入。 */
  let _tickQueue = new Map<string, PendingTick>();
  let _barQueue = new Map<string, PendingBar>();
  let _flushRaf: number | null = null;
  let _flushTimer: number | null = null;
  /** rAF 是原生 API 还是 setTimeout 桥接（无 rAF 环境/测试替身）。 */
  let _flushFrameIsRaf = false;
  /** 列表批量订阅（行情中心）：单频道 `md.quotes.batch`，SSE 连接数恒为 1。 */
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
  /** batch 解析 Worker（列表页高频帧）。不可用/初始化失败/超时后回退主线程；
   *  切订阅/切账号/离页必须 terminate，迟到响应不得写回新上下文。 */
  let _quoteWorker: Worker | null = null;
  let _quoteWorkerBroken = false;
  let _quoteWorkerRequestId = 0;
  let _quoteWorkerPending = new Map<number, _QuoteWorkerPending>();
  /** 已定稿 bar 的 ts 集合，key = `${symbol}@${interval}`（forming 不得覆盖 final）。
   *  只保留最近 `BAR_FINALIZED_CAP` 个 ts，避免长期运行无限增长。 */
  const _barFinalized = new Map<string, Set<string>>();
  /** 每个 key 的 loadBars 请求序号：后到的旧响应一律丢弃，不得覆盖新结果。 */
  const _barRequestSeq = new Map<string, number>();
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
   *  20:00–21:00 夜盘品种的 currentTradingDay 已把交易日切到「明日」、start 落在尚未
   *  开盘的 21:00；此时刚收盘的日盘段仍在窗口外但必须保留（否则收盘后分时线凭空消失）。
   *  故未到本交易日开盘（now < start）只清「明显跨日」的旧序列；进入本交易日窗口后
   *  （now >= start，含次日 21:00 夜盘开盘）窗口外一律清掉，旧日残留点不会带进新交易日。
   *  只清 tickSeries，bars 是历史行情不受影响。 */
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

  /** 清空指定品种的实时分时与时间水位（离开行情列表时释放，保留其余品种）。 */
  function _clearTickSeriesFor(symbols: readonly string[]) {
    let next: Record<string, TickPoint[]> | null = null;
    for (const symbol of symbols) {
      _lastQuoteMs.delete(symbol);
      // 分时序列已释放：下次回到列表/详情的同内容首帧必须重新积累一个点。
      // 不同步清签名会被 `_routeBatchTick`/`_enqueueBulkTick` 当作「无变化」跳过，
      // 表现为返回列表后 sparkline 一直为空。
      _bulkQuoteSig.delete(symbol);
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
    _bulkQuoteSig.clear();
    // 旧账号的实时帧不得在新账号上下文里 flush。
    _clearRealtimeQueues();
    _cancelBulkIdleCleanup();
    // 旧账号/旧环境的 SSE 连接必须停掉；仍在看详情页/行情列表时用新上下文重连。
    const watching = _watchedSymbol;
    if (watching !== null) watchSymbol(watching, [..._watchedIntervals]);
    const bulk = _watchedQuotes;
    if (bulk !== null) watchQuotes(bulk);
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
   *  F80：后端对不可用品种可能返回 unavailable 条目，也可能直接省略；无论哪种，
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
      // 即使调用方传入更大的 limit，store 也只保留固定窗口（K 线图不需要无限历史）。
      const restBars =
        result.bars.length > BARS_PER_KEY_CAP
          ? result.bars.slice(result.bars.length - BARS_PER_KEY_CAP)
          : result.bars;
      const merged = mergeBarsAfterRest(
        restBars,
        bars.value[key],
        _barFinalized.get(key),
        _barLiveTs.get(key) ?? null,
      );
      // REST 历史默认已落盘（final）：登记末窗口 ts，后续同 ts forming 不得覆盖。
      // 例外：后端 day forming 行显式 final=false，不能登记（否则 SSE 同日
      // forming 会被误判为覆盖 final，导致日 K 盘中停在旧值）。
      _barFinalized.set(
        key,
        finalizedAfterRest(merged, restBars, _barFinalized.get(key)),
      );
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

  /** tick → 当前快照 + 分时序列（单品种/批量订阅共用，账号隔离与 F80 合并规则唯一入口）。 */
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
    // F80：按 source 分流——TQ tick 不得覆盖 CTP 主报价；两源不同即整块切换，
    // 不跨源续接基准/盘口（INV-80-4/11）。合并规则在 lib/quote.mergeTickQuote（单测覆盖）。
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
    // F80-C2：REST 快照已锁定不可用/过期/研究时，tick 即使 accept=true 也不能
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
    const nextBars =
      update.bars.length > BARS_PER_KEY_CAP * 1.1
        ? update.bars.slice(update.bars.length - BARS_PER_KEY_CAP)
        : update.bars;
    _markBarLiveTs(key, update.bars[update.bars.length - 1]?.ts);
    bars.value[key] = nextBars;
    _touchBarKey(key);
  }

  // ---- 详情页实时帧合并（md.tick / md.bar → 单帧 flush）-------------------

  function _rafFlush(callback: () => void): number {
    if (typeof requestAnimationFrame === "function") {
      _flushFrameIsRaf = true;
      return requestAnimationFrame(() => callback());
    }
    _flushFrameIsRaf = false;
    return window.setTimeout(callback, 16);
  }

  function _cancelRafFlush(id: number) {
    if (_flushFrameIsRaf && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(id);
      return;
    }
    window.clearTimeout(id);
  }

  function _clearFlushHandles() {
    if (_flushRaf !== null) {
      _cancelRafFlush(_flushRaf);
      _flushRaf = null;
    }
    if (_flushTimer !== null) {
      window.clearTimeout(_flushTimer);
      _flushTimer = null;
    }
  }

  function _queuedCount(): number {
    return _tickQueue.size + _barQueue.size;
  }

  /** 入队后安排一次 flush：优先 rAF（与渲染同帧），100ms 定时器兜底后台标签页。 */
  function _scheduleRealtimeFlush() {
    diagQueued(_queuedCount());
    if (_flushRaf !== null || _flushTimer !== null) return;
    _flushRaf = _rafFlush(flushRealtimeQueue);
    _flushTimer = window.setTimeout(flushRealtimeQueue, REALTIME_FLUSH_FALLBACK_MS);
  }

  /** 丢弃待 flush 帧与句柄（stopWatch/切账号/重建订阅）：旧上下文帧不得写进新上下文。 */
  function _clearRealtimeQueues() {
    _clearFlushHandles();
    _tickQueue = new Map();
    _barQueue = new Map();
    diagQueued(0);
  }

  function _enqueueTick(symbol: string, tick: QuoteSnapshot) {
    const result = mergePendingTick(_tickQueue.get(symbol), tick, Date.now());
    _tickQueue.set(symbol, result.entry);
    if (result.dropped > 0) diagDropped(result.dropped);
    _scheduleRealtimeFlush();
  }

  function _enqueueBar(symbol: string, payload: RealtimeBarPayload) {
    // 迟到/串线的其他品种帧：不进入队列。
    if (typeof payload.symbol === "string" && payload.symbol !== symbol) {
      diagDropped();
      return;
    }
    const interval = barIntervalKey(payload.interval_minutes);
    if (interval === null) {
      diagDropped();
      return;
    }
    // 需求：只处理当前图表周期 + 分时依赖的 1m/5m；其他周期切回时由 REST 加载。
    if (!_watchedIntervals.has(interval)) {
      diagDropped(1, true);
      return;
    }
    const key = `${symbol}@${interval}`;
    const result = mergePendingBar(_barQueue.get(key), payload, Date.now());
    _barQueue.set(key, result.entry);
    if (result.dropped > 0) diagDropped(result.dropped);
    _scheduleRealtimeFlush();
  }

  /**
   * 应用队列内累积的实时帧（rAF/100ms 定时器或测试显式调用）。
   *
   * 预算：单次最多 `REALTIME_FLUSH_MAX_ITEMS` 帧或 `REALTIME_FLUSH_BUDGET_MS` 同步耗时；
   * 超出时丢弃 forming/旧帧，只把 final 与末根回填到下一帧，防止长任务卡住交互。
   *
   * `force=true`：离页/停订阅前的有界强制 flush。忽略帧数与耗时预算，一次性应用
   * 队列内全部必须帧（每个 key 的 final 列表 + 末根，tick 每品种一条）；队列条目数
   * 由订阅品种/周期上限约束，因此仍是有界的。用于避免「固定轮数后 stopWatch 把
   * 顺延的 final 清掉」。
   */
  function flushRealtimeQueue(force = false) {
    _clearFlushHandles();
    if (_tickQueue.size === 0 && _barQueue.size === 0) {
      diagQueued(0);
      return;
    }
    const startedAt = Date.now();
    const epoch = _epoch;
    const ticks = _tickQueue;
    const bars = _barQueue;
    _tickQueue = new Map();
    _barQueue = new Map();
    diagQueued(0);
    let lag = 0;
    let applied = 0;

    // 窗口内发生账号切换（watch flush:"sync"）：整批丢弃，不写新上下文。
    if (epoch !== _epoch) return;

    for (const [symbol, entry] of ticks) {
      lag = Math.max(lag, startedAt - entry.at);
      _applyTick(symbol, entry.tick, TICK_SERIES_CAP);
      applied += 1;
      diagApplied();
    }

    // final 优先应用（定稿不能因预算丢弃），其次末根。
    const jobs: Array<{ key: string; symbol: string; payload: RealtimeBarPayload }> = [];
    for (const [key, entry] of bars) {
      lag = Math.max(lag, startedAt - entry.latestAt);
      const symbol = key.slice(0, key.indexOf("@"));
      for (const payload of pendingBarFrames(entry)) {
        jobs.push({ key, symbol, payload });
      }
    }
    jobs.sort(
      (left, right) =>
        Number(isFinalFrame(right.payload)) - Number(isFinalFrame(left.payload)),
    );

    // 只回填「尚未应用」的那部分帧：final 全部保留（同 key 可能连续定稿多根），
    // 末根也保留；已应用的帧不能整 entry 再塞回队列，否则下一轮会重复应用。
    const deferred = new Map<
      string,
      { latest: RealtimeBarPayload | null; latestAt: number; finals: RealtimeBarPayload[] }
    >();
    for (const job of jobs) {
      const overBudget =
        !force &&
        (applied >= REALTIME_FLUSH_MAX_ITEMS ||
          Date.now() - startedAt >= REALTIME_FLUSH_BUDGET_MS);
      if (overBudget) {
        // final 与末根顺延到下一帧；其余（forming/旧帧）直接丢弃并计数。
        const entry = bars.get(job.key);
        if (entry === undefined) {
          diagDropped();
          continue;
        }
        if (job.payload === entry.latest) {
          let pending = deferred.get(job.key);
          if (pending === undefined) {
            pending = { latest: null, latestAt: entry.latestAt, finals: [] };
            deferred.set(job.key, pending);
          }
          pending.latest = job.payload;
          continue;
        }
        if (isFinalFrame(job.payload)) {
          let pending = deferred.get(job.key);
          if (pending === undefined) {
            pending = { latest: null, latestAt: entry.latestAt, finals: [] };
            deferred.set(job.key, pending);
          }
          pending.finals.push(job.payload);
          continue;
        }
        diagDropped();
        continue;
      }
      _applyBar(job.symbol, job.payload);
      applied += 1;
      diagApplied();
    }
    if (deferred.size > 0) {
      for (const [key, pending] of deferred) {
        const entry = bars.get(key);
        if (entry === undefined) continue;
        // latest 未进入 deferred 说明它已在预算内应用；用原末根占位可保留 finals 队列
        // （pendingBarFrames 会按 ts 去重，重复末根是幂等的）。
        _barQueue.set(key, {
          latest: pending.latest ?? entry.latest,
          latestAt: pending.latestAt,
          finals: pending.finals,
        });
      }
      // 剩余必须帧（final/末根）顺延到下一帧，不让它们等到下一次 SSE 帧。
      _scheduleRealtimeFlush();
    }

    diagFlush(Date.now() - startedAt, lag);
  }

  /** 是否仍有待应用的实时帧（诊断/测试）；离页前用 `flushRealtime(true)` 一次清干净。 */
  function hasPendingRealtime(): boolean {
    return _tickQueue.size > 0 || _barQueue.size > 0;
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
    // 重新进入/切换品种：诊断计数从头统计，F12 现场判断当前品种的合并效果。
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
          _enqueueBar(symbol, msg.payload as unknown as RealtimeBarPayload);
          return;
        }
        if (msg.channel !== tickChannel) return;
        diagReceived();
        _enqueueTick(symbol, msg.payload as unknown as QuoteSnapshot);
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
    for (const key of [..._barQueue.keys()]) {
      const interval = key.slice(key.indexOf("@") + 1);
      if (next.has(interval)) continue;
      _barQueue.delete(key);
      diagDropped(1, true);
    }
    diagQueued(_queuedCount());
  }

  function stopWatch() {
    _unsub?.();
    _unsub = null;
    _watchedSymbol = null;
    _watchSeq += 1;
    // 旧订阅的未处理帧一律丢弃：stop 之后 flush 不得再写旧品种/旧账号。
    _clearRealtimeQueues();
    if (_poll !== null) {
      window.clearTimeout(_poll);
      _poll = null;
    }
  }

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
   *  否则同内容会被重复 `_applyTick`，分时图重复累积同一 tick。列表分支的去重
   *  由 `_enqueueBulkTick` 负责。 */
  function _routeBatchTick(symbol: string, tick: QuoteSnapshot, signature?: string) {
    const key = signature ?? quoteContentKey(tick);
    if (symbol === _watchedSymbol) {
      if (_bulkQuoteSig.get(symbol) === key) return;
      _bulkQuoteSig.set(symbol, key);
      _applyTick(symbol, tick, TICK_SERIES_CAP);
      return;
    }
    _enqueueBulkTick(symbol, tick, key);
  }

  /** 应用一批已解析的行情：只接受当前订阅品种（迟到/串线帧不污染其他品种）。 */
  function _applyBatchQuotes(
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
  function _handleBatchRaw(
    raw: string,
    symbols: readonly string[],
    watch: ReadonlySet<string>,
    seq: number,
    epoch: number,
  ) {
    if (seq !== _bulkSeq || epoch !== _epoch) return;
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
    _applyBatchQuotes(frame.quotes, watch);
  }

  /** 释放 Worker 与全部在途请求（离页/切账号/重建订阅）；不解析 pending。 */
  function _disposeQuoteWorker() {
    const worker = _quoteWorker;
    _quoteWorker = null;
    if (worker !== null) {
      // 先摘回调再 terminate：terminate 可能同步触发 error，不得重复回退。
      worker.onmessage = null;
      worker.onerror = null;
      worker.terminate();
    }
    for (const pending of _quoteWorkerPending.values()) {
      window.clearTimeout(pending.timer);
    }
    _quoteWorkerPending = new Map();
  }

  /** Worker 失效：停用并把所有在途帧按到达顺序交主线程解析（行情不丢）。 */
  function _failQuoteWorker() {
    const pending = [..._quoteWorkerPending.values()];
    _disposeQuoteWorker();
    _quoteWorkerBroken = true;
    for (const item of pending) {
      _handleBatchRaw(item.raw, item.symbols, item.watch, item.seq, item.epoch);
    }
  }

  function _onQuoteWorkerMessage(event: MessageEvent) {
    const data = event.data as QuoteBatchWorkerFrameResponse | undefined;
    if (!data || data.type !== "frame") return;
    const pending = _quoteWorkerPending.get(data.id);
    // 已超时/已停止：迟到响应不得写回（该帧已由主线程解析或已随订阅丢弃）。
    if (pending === undefined) return;
    _quoteWorkerPending.delete(data.id);
    window.clearTimeout(pending.timer);
    if (pending.seq !== _bulkSeq || pending.epoch !== _epoch) return;
    _applyBatchQuotes(data.quotes ?? {}, pending.watch, data.keys);
  }

  /** 有 Worker 时把原始帧交给它；否则主线程解析。超时从当前帧起永久回退。 */
  function _postQuoteWorkerFrame(
    raw: string,
    symbols: readonly string[],
    watch: ReadonlySet<string>,
    seq: number,
    epoch: number,
  ) {
    const worker = _quoteWorker;
    if (worker === null) {
      _handleBatchRaw(raw, symbols, watch, seq, epoch);
      return;
    }
    const id = ++_quoteWorkerRequestId;
    const request: QuoteBatchWorkerFrameRequest = {
      type: "frame",
      id,
      seq,
      raw,
      symbols: [...symbols],
    };
    const timer = window.setTimeout(() => {
      if (!_quoteWorkerPending.has(id)) return;
      // Worker 卡住：本帧及其之前所有在途帧回退主线程，之后全部走主线程。
      _failQuoteWorker();
    }, QUOTE_WORKER_TIMEOUT_MS);
    _quoteWorkerPending.set(id, {
      raw,
      symbols: [...symbols],
      watch,
      seq,
      epoch,
      timer,
    });
    try {
      worker.postMessage(request);
    } catch {
      // 结构化克隆/已终止：同样按 fallback 解析，不得丢这一帧。
      _failQuoteWorker();
    }
  }

  /** 初始化 batch 解析 Worker；不可用/已失效返回 false（调用方走主线程）。 */
  function _startQuoteWorker(): boolean {
    if (typeof Worker === "undefined" || _quoteWorkerBroken) return false;
    try {
      const worker = new Worker(
        new URL("../workers/quoteBatch.worker.ts", import.meta.url),
        { type: "module" },
      );
      worker.onmessage = _onQuoteWorkerMessage;
      worker.onerror = () => _failQuoteWorker();
      _quoteWorker = worker;
      return true;
    } catch {
      _quoteWorker = null;
      return false;
    }
  }

  /** 应用 batch 帧内某一品种的行情：与当前快照内容相同即跳过（双保险——即使签名表
   *  在离页/重建订阅后为旧值，也不重复写 quotes/tickSeries）。
   *  例外：tickSeries 已被空闲清理释放时必须重新应用，否则返回列表后分时首点永远为空。
   *  详情页正在看的品种优先即时更新，其余列表品种走批量分时上限。 */
  function _applyBatchTick(symbol: string, tick: QuoteSnapshot) {
    if (
      tickSeries.value[symbol] !== undefined &&
      quoteContentKey(quotes.value[symbol]) === quoteContentKey(tick)
    ) {
      return;
    }
    _applyTick(
      symbol,
      tick,
      symbol === _watchedSymbol ? TICK_SERIES_CAP : BULK_TICK_SERIES_CAP,
    );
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
    const epoch = _epoch;
    const order = _bulkFlushOrder();
    const limit = Math.min(BULK_TICK_MAX_SYMBOLS_PER_FRAME, order.length);
    for (let i = 0; i < limit; i += 1) {
      const symbol = order[i];
      const ticks = _bulkTickQueue.get(symbol);
      if (ticks === undefined) continue;
      _bulkTickQueue.delete(symbol);
      // 窗口内发生账号切换：旧账号帧整批丢弃（watch flush:"sync" 已清空队列，双保险）。
      if (epoch !== _epoch) {
        _clearBulkTicks();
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

  /** 丢弃待合并帧与定时器（离页/切账号/重建订阅）。 */
  function _clearBulkTicks() {
    _bulkTickQueue = new Map();
    if (_bulkFlushTimer !== null) {
      window.clearTimeout(_bulkFlushTimer);
      _bulkFlushTimer = null;
    }
    _cancelBulkFlushFrame();
    diagListPending(0);
  }

  /** 取消「离开列表后的空闲清理」（返回列表/重建订阅/切账号）。 */
  function _cancelBulkIdleCleanup() {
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
    _cancelBulkIdleCleanup();
    _bulkIdleTimer = window.setTimeout(() => {
      _bulkIdleTimer = null;
      // 期间已重新订阅（返回列表）：缓存继续复用。
      if (_watchedQuotes !== null) return;
      const keep = _watchedSymbol;
      const stale = Object.keys(tickSeries.value).filter((symbol) => symbol !== keep);
      _clearTickSeriesFor(stale);
    }, MARKET_LIST_CACHE_IDLE_MS);
  }

  /** 分时序列缓存品种上限：超出时淘汰不在本次订阅/详情中的旧品种。 */
  function _capTickSeriesCache(keepSymbols: readonly string[]) {
    const keys = Object.keys(tickSeries.value);
    if (keys.length <= TICK_SERIES_SYMBOL_CAP) return;
    const keep = new Set(keepSymbols);
    if (_watchedSymbol !== null) keep.add(_watchedSymbol);
    const drop: string[] = [];
    const overflow = keys.length - TICK_SERIES_SYMBOL_CAP;
    for (const key of keys) {
      if (drop.length >= overflow) break;
      if (!keep.has(key)) drop.push(key);
    }
    if (drop.length > 0) _clearTickSeriesFor(drop);
  }

  /** 非响应式读取分时序列：列表 sparkline 按 1s 节流重建时使用。
   *  若直接读响应式 tickSeries，每个 tick 的 `push` 都会触发 computed 全量重算，
   *  250ms 的合并窗口就失去意义。返回的是同一个底层对象（不复制）。 */
  function rawTickSeries(): Record<string, TickPoint[]> {
    return toRaw(tickSeries.value);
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
    _cancelBulkIdleCleanup();
    _watchedQuotes = unique;
    const watch = new Set(unique);
    const epoch = _epoch;
    const seq = ++_bulkSeq;
    // 新订阅允许重新尝试 Worker（上一轮可能因瞬时错误被停用）。
    _quoteWorkerBroken = false;
    _startQuoteWorker();
    _bulkUnsub = subscribeStream([QUOTE_BATCH_CHANNEL], {
      // 原始字符串直通：有 Worker 就交给它解析，否则主线程解析，SSE 回调不做 JSON.parse。
      onRawMessage: (raw) => {
        // 旧订阅（切列表/切账号重建）的迟到帧：不得写进当前上下文。
        if (seq !== _bulkSeq || epoch !== _epoch) return;
        _postQuoteWorkerFrame(raw, unique, watch, seq, epoch);
      },
    });
    _capTickSeriesCache(unique);
  }

  /** 关闭批量行情订阅（切页/切账号重建前必须调用）。
   *  默认保留已积累的实时序列：详情→返回列表时直接复用条数/走势缓存，不重建 86 张卡片；
   *  空闲 MARKET_LIST_CACHE_IDLE_MS 后由 `_scheduleBulkIdleCleanup` 释放。
   *  `clearSeries=true` 立即释放（账号切换等确定性场景），详情页品种由 `_watchedSymbol` 保留。 */
  function stopQuoteWatch(options: { clearSeries?: boolean } = {}) {
    const watched = _watchedQuotes;
    _bulkUnsub?.();
    _bulkUnsub = null;
    _watchedQuotes = null;
    _bulkSeq += 1;
    // Worker 属于本次订阅：terminate 并丢弃在途帧，迟到的 compact frame 不得写回。
    _disposeQuoteWorker();
    _clearBulkTicks();
    if (options.clearSeries) {
      _cancelBulkIdleCleanup();
      if (watched !== null && watched.length > 0) {
        const keep = _watchedSymbol;
        _clearTickSeriesFor(watched.filter((symbol) => symbol !== keep));
      }
      return;
    }
    if (watched !== null && watched.length > 0) _scheduleBulkIdleCleanup();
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
    loadQuotes,
    refreshQuote,
    releaseSymbol,
    watchSymbol,
    setWatchIntervals,
    /** 立即应用待合并的实时帧（测试/诊断；生产由 rAF 或 100ms 定时器触发）。
     *  `force=true` 忽略预算，供离页/停订阅前一次性写完全部 final/末根。 */
    flushRealtime: flushRealtimeQueue,
    /** 是否仍有待应用的实时帧。 */
    hasPendingRealtime,
    stopWatch,
    watchQuotes,
    stopQuoteWatch,
    setListQuotePriority,
    rawTickSeries,
  };
});
