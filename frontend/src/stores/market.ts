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
import { mergeTickQuote, quoteChangePct } from "../lib/quote";
import { effectiveEnvironment } from "../lib/accountEnvironment";
import { setNightOverride } from "../lib/trading_sessions";
import { useTradeAccountsStore } from "./tradeAccounts";

export interface TickPoint {
  ts: number;
  price: number;
  avg: number | null;
  volume?: number; // 分时成交量副图（tick/bar 均带）
}

const TICK_SERIES_CAP = 3000;

/** 分时序列锁定质量：REST 快照不可用/过期/研究时，SSE tick 即使被合并采纳，
 *  也不得再向 tickSeries 追加价格（否则分时图会用过期/研究 tick 续画，伪装实时）。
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

  /** 账号上下文变化：同步清空旧行情并作废在途请求/旧订阅。
   *  除 activeId 外，activeId 不变但环境 SIM→LIVE（管理员纠正/后端生效）同样要
   *  清空并按新环境重判——否则旧 SIM 的 TQ 主报价会残留到 LIVE。
   *  flush:"sync" 保证赋值瞬间完成清空，后续 refreshQuote/loadQuotes 一定拿到
   *  新 epoch，不依赖事件/页面 watch 的触发时序。 */
  function _resetForAccountChange() {
    _epoch += 1;
    quotes.value = {};
    tickSeries.value = {};
    // 旧账号/旧环境的 SSE 连接必须停掉；仍在看详情页时用新上下文重连。
    const watching = _watchedSymbol;
    if (watching !== null) watchSymbol(watching);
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
        if (snapshot) {
          next[symbol] = snapshot;
          // 本轮快照不可用/过期/研究：清掉旧实时分时，避免锁定后仍画旧 tick 线。
          if (_intradayBlocked(snapshot.quality)) _dropTickSeries(symbol);
        } else {
          delete next[symbol];
          // 后端省略条目同样代表该品种本轮不可用，旧分时不得伪装实时。
          _dropTickSeries(symbol);
        }
      }
      quotes.value = next;
    } catch {
      // 轮询失败静默（下次重试）；旧快照由展示层按 ts 降级为延迟/过期，不冒充实时。
    }
  }

  async function loadBars(symbol: string, interval: string, limit = 20000) {
    const key = `${symbol}@${interval}`;
    error.value = null;
    try {
      const result = await marketApi.bars(symbol, interval, limit);
      bars.value = { ...bars.value, [key]: result.bars };
      return result;
    } catch (e) {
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
      // REST 质量锁定：旧实时分时点必须清空（bars 历史保留），不显示为实时线。
      if (_intradayBlocked(quote.quality)) _dropTickSeries(symbol);
      quotes.value = { ...quotes.value, [symbol]: quote };
    } catch (e) {
      if (epoch !== _epoch) return;
      error.value = e instanceof Error ? e.message : String(e);
    }
  }

  /** 实时 tick 订阅（md.tick.{symbol}）——快照增量更新 + 分时序列积累。 */
  function watchSymbol(symbol: string) {
    stopWatch();
    _watchedSymbol = symbol;
    const epoch = _epoch;
    const seq = ++_watchSeq;
    _unsub = subscribeStream([`md.tick.${symbol}`], {
      onMessage: (msg) => {
        // 旧订阅（切品种/切账号重建）的迟到帧：不得写进当前账号/品种。
        if (seq !== _watchSeq) return;
        // 账号已切换（epoch 变化）后旧连接的迟到帧：同样丢弃。
        if (epoch !== _epoch) return;
        if (msg.channel !== `md.tick.${symbol}` || !msg.payload) return;
        const tradeAccounts = useTradeAccountsStore();
        const activeId = tradeAccounts.activeId;
        const tick = msg.payload as unknown as QuoteSnapshot;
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
        const { quote: merged, accept } = mergeTickQuote(quotes.value[symbol], tick, {
          environment: _activeEnvironment(),
          accountId: activeId,
        });
        if (!accept) return;
        // tick 不带 change_pct：仅在同源快照下用同源 pre_settlement 补算，缺失保持 null。
        if (merged.change_pct === null || merged.change_pct === undefined) {
          const pct = quoteChangePct(merged);
          if (pct !== null) merged.change_pct = pct;
        }
        quotes.value = { ...quotes.value, [symbol]: merged };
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
        const series = [...(tickSeries.value[symbol] ?? []), point].slice(-TICK_SERIES_CAP);
        tickSeries.value = { ...tickSeries.value, [symbol]: series };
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
    watchSymbol,
    stopWatch,
  };
});
