/** 行情 store（P1）：品种列表 / K 线 / 实时快照（Redis 快照 + SSE tick 双通道）。
 *
 * 账号上下文不变量（F80）：quotes/tickSeries 与 active 账号的行情环境绑定；
 * activeId 变化，或 activeId 不变但生效环境变化（SIM↔LIVE），都必须同步清空并用
 * epoch 丢弃在途 REST 响应、重建 SSE，禁止「新上下文 + 旧行情」。
 * bars/instruments 是历史行情与合约元数据，与账号无关，不随切换清空。
 */

import { defineStore } from "pinia";
import { ref, watch } from "vue";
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
import { effectiveEnvironment } from "../lib/accountEnvironment";
import { setNightOverride } from "../lib/trading_sessions";
import { useTradeAccountsStore } from "./tradeAccounts";

export interface TickPoint {
  ts: number;
  price: number;
  avg: number | null;
  volume?: number; // 分时成交量副图（tick/bar 均带）
}

/** 详情页单品种分时序列上限。列表批量订阅与离页清理也必须遵守该上限。 */
export const TICK_SERIES_CAP = 3000;
/** 列表批量订阅每品种点数上限：86 品种同时实时，内存必须低于详情页单品种序列。 */
const BULK_TICK_SERIES_CAP = 600;
/** 单条 SSE 连接最多订阅的 tick 频道数：与后端 stream.py `_MAX_CHANNELS=20` 对齐。
 *  86 个品种会被拆成 5 条连接；一次塞满会被后端 400 拒绝。 */
export const TICK_CHANNELS_PER_CONNECTION = 20;

/** 分时序列锁定质量：REST 快照不可用/过期/研究时，SSE tick 即使被合并采纳，
 *  也不得再向 tickSeries 追加价格（否则分时图会用过期/研究 tick 续画，伪装实时）。
 *  `closed`（已收盘）不在此列：收盘后仍要保留最近价格/涨跌幅与走势，只是不可执行。
 *  锁定口径与 lib/quote.mergeTickQuote 的质量锁定一致；只有新的 REST 快照能解除。 */
function _intradayBlocked(quality: QuoteSnapshot["quality"]): boolean {
  return quality === "unavailable" || quality === "stale" || quality === "research_only";
}

export const useMarketStore = defineStore("market", () => {
  const instruments = ref<InstrumentItem[]>([]);
  const quotes = ref<Record<string, QuoteSnapshot>>({});
  const bars = ref<Record<string, BarRow[]>>({}); // key = `${symbol}@${interval}`
  const tickSeries = ref<Record<string, TickPoint[]>>({}); // 分时图序列（订阅起积累）
  const loading = ref(false);
  const error = ref<string | null>(null);
  let _unsub: (() => void) | null = null;
  let _poll: number | null = null;
  /** 当前订阅的品种（账号切换时据此重建 SSE 连接）。 */
  let _watchedSymbol: string | null = null;
  /** 订阅代际：stopWatch/重建后递增，旧连接迟到帧一律丢弃。 */
  let _watchSeq = 0;
  /** 列表批量 tick 订阅（行情中心）：每条 SSE 连接最多 20 频道。 */
  let _bulkUnsubs: (() => void)[] = [];
  let _bulkSeq = 0;
  let _watchedQuotes: string[] | null = null;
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
    // 旧账号/旧环境的 SSE 连接必须停掉；仍在看详情页/行情列表时用新上下文重连。
    const watching = _watchedSymbol;
    if (watching !== null) watchSymbol(watching);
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
    if (key in bars.value) {
      const next = { ...bars.value };
      delete next[key];
      bars.value = next;
    }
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
      bars.value = { ...bars.value, [key]: merged };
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
    // 原地追加并按上限裁剪：避免每 tick 复制整个数组再替换（高频 tick 的主要开销）。
    const series = tickSeries.value[symbol];
    if (series === undefined) {
      tickSeries.value[symbol] = [point];
    } else {
      series.push(point);
      if (series.length > seriesCap) series.splice(0, series.length - seriesCap);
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
    bars.value = { ...bars.value, [key]: nextBars };
    _touchBarKey(key);
  }

  /** 实时订阅（md.tick.{symbol} + md.bar.{symbol}）：快照/分时增量 + K 线更新。
   *  后端单连接频道上限 20，这里只有 2 个频道，安全。 */
  function watchSymbol(symbol: string) {
    stopWatch();
    _watchedSymbol = symbol;
    const epoch = _epoch;
    const seq = ++_watchSeq;
    const tickChannel = `md.tick.${symbol}`;
    const barChannel = `md.bar.${symbol}`;
    _unsub = subscribeStream([tickChannel, barChannel], {
      onMessage: (msg) => {
        // 旧订阅（切品种/切账号重建）的迟到帧：不得写进当前账号/品种。
        if (seq !== _watchSeq) return;
        // 账号已切换（epoch 变化）后旧连接的迟到帧：同样丢弃。
        if (epoch !== _epoch) return;
        if (!msg.payload) return;
        if (msg.channel === barChannel) {
          _applyBar(symbol, msg.payload as unknown as RealtimeBarPayload);
          return;
        }
        if (msg.channel !== tickChannel) return;
        _applyTick(symbol, msg.payload as unknown as QuoteSnapshot, TICK_SERIES_CAP);
      },
    });
    // SSE 之外的兜底轮询（断线/慢网时保持数据新鲜）
    _poll = window.setInterval(() => void refreshQuote(symbol), 10000);
  }

  function stopWatch() {
    _unsub?.();
    _unsub = null;
    _watchedSymbol = null;
    _watchSeq += 1;
    if (_poll !== null) {
      window.clearInterval(_poll);
      _poll = null;
    }
  }

  /** 行情中心批量 tick 订阅（md.tick.{symbol} × N）。
   *  按后端单连接 20 频道上限分块，避免一次订阅 86 个频道被 400 拒绝。
   *  只更新 quotes + tickSeries（列表 sparkline 用），K 线仍由详情页单品种订阅。 */
  function watchQuotes(symbols: string[]) {
    stopQuoteWatch();
    const unique = [...new Set(symbols.filter((symbol) => symbol.length > 0))];
    if (unique.length === 0) return;
    _watchedQuotes = unique;
    const epoch = _epoch;
    const seq = ++_bulkSeq;
    for (let offset = 0; offset < unique.length; offset += TICK_CHANNELS_PER_CONNECTION) {
      const chunk = unique.slice(offset, offset + TICK_CHANNELS_PER_CONNECTION);
      const channels = chunk.map((symbol) => `md.tick.${symbol}`);
      const unsub = subscribeStream(channels, {
        onMessage: (msg) => {
          if (seq !== _bulkSeq || epoch !== _epoch) return;
          if (!msg.payload) return;
          const symbol = typeof msg.payload.symbol === "string" ? msg.payload.symbol : "";
          // 同一连接只收到本 chunk 的频道；仍校验防止迟到/串线帧。
          if (!chunk.includes(symbol) || msg.channel !== `md.tick.${symbol}`) return;
          _applyTick(symbol, msg.payload as unknown as QuoteSnapshot, BULK_TICK_SERIES_CAP);
        },
      });
      _bulkUnsubs.push(unsub);
    }
  }

  /** 关闭批量 tick 订阅（切页/切账号重建前必须调用）。
   *  `clearSeries=true` 时同时释放这些品种的实时序列与时间水位（离开行情列表），
   *  避免 86 品种 tickSeries 常驻内存；详情页正在看的品种由 `_watchedSymbol` 保留。 */
  function stopQuoteWatch(options: { clearSeries?: boolean } = {}) {
    const watched = _watchedQuotes;
    for (const unsub of _bulkUnsubs) unsub();
    _bulkUnsubs = [];
    _watchedQuotes = null;
    _bulkSeq += 1;
    if (!options.clearSeries || watched === null || watched.length === 0) return;
    const keep = _watchedSymbol;
    _clearTickSeriesFor(watched.filter((symbol) => symbol !== keep));
  }

  return {
    instruments,
    quotes,
    bars,
    tickSeries,
    loading,
    error,
    loadInstruments,
    loadBars,
    loadQuotes,
    refreshQuote,
    releaseSymbol,
    watchSymbol,
    stopWatch,
    watchQuotes,
    stopQuoteWatch,
  };
});
