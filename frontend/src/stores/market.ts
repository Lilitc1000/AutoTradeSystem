/** 行情 store（P1）：品种列表 / K 线 / 实时快照（Redis 快照 + SSE tick 双通道）。 */

import { defineStore } from "pinia";
import { ref } from "vue";
import { marketApi, quotesBatch, type BarRow, type InstrumentItem, type QuoteSnapshot } from "../api/market";
import { subscribeStream } from "../api/stream";
import { num, quoteBase, quoteChangePct } from "../lib/quote";
import { setNightOverride } from "../lib/trading_sessions";

export interface TickPoint {
  ts: number;
  price: number;
  avg: number | null;
  volume?: number; // 分时成交量副图（tick/bar 均带）
}

const TICK_SERIES_CAP = 3000;

export const useMarketStore = defineStore("market", () => {
  const instruments = ref<InstrumentItem[]>([]);
  const quotes = ref<Record<string, QuoteSnapshot>>({});
  const bars = ref<Record<string, BarRow[]>>({}); // key = `${symbol}@${interval}`
  const tickSeries = ref<Record<string, TickPoint[]>>({}); // 分时图序列（订阅起积累）
  const loading = ref(false);
  const error = ref<string | null>(null);
  let _unsub: (() => void) | null = null;
  let _poll: number | null = null;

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

  /** 批量刷新行情快照（行情列表页轮询用——一次请求覆盖全部品种）。 */
  async function loadQuotes(symbols: string[]) {
    if (symbols.length === 0) return;
    try {
      const map = await quotesBatch(symbols);
      quotes.value = { ...quotes.value, ...map };
    } catch {
      // 轮询失败静默（下次重试）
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
    try {
      const quote = await marketApi.quote(symbol);
      quotes.value = { ...quotes.value, [symbol]: quote };
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
    }
  }

  /** 实时 tick 订阅（md.tick.{symbol}）——快照增量更新 + 分时序列积累。 */
  function watchSymbol(symbol: string) {
    stopWatch();
    _unsub = subscribeStream([`md.tick.${symbol}`], {
      onMessage: (msg) => {
        if (msg.channel !== `md.tick.${symbol}` || !msg.payload) return;
        const tick = msg.payload as unknown as QuoteSnapshot;
        const prev = quotes.value[symbol];
        // SSE tick 不带 change_pct（tq 的 high/low/avg 也常为 null）——沿用上次快照
        // 的可用基准/极值后自行补算涨跌幅（F-71/S-02）。只用真实字段，不伪造。
        const merged: QuoteSnapshot = { ...tick, live: true };
        merged.pre_settlement ??= prev?.pre_settlement ?? null;
        merged.prev_close ??= prev?.prev_close ?? null;
        merged.pre_close ??= prev?.pre_close ?? null;
        merged.open ??= prev?.open ?? null;
        merged.high ??= prev?.high ?? null;
        merged.low ??= prev?.low ?? null;
        merged.avg ??= prev?.avg ?? null;
        if (merged.change_pct === null || merged.change_pct === undefined) {
          const pct = quoteChangePct(merged);
          if (pct !== null) merged.change_pct = pct;
        }
        if (merged.change === null || merged.change === undefined) {
          const base = quoteBase(merged);
          const latest = num(merged.last);
          if (base !== null && latest !== null) merged.change = latest - base;
        }
        quotes.value = { ...quotes.value, [symbol]: merged };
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
