/** 交易域 store：REST 快照 + SSE 实时流（信号/成交）。
 *
 *  Wave 3：与 account store 相同的账号上下文/epoch 规则——无 activeId 不发
 *  交易类请求，切换/退出清空，旧响应丢弃。
 */

import { defineStore } from "pinia";
import { ref } from "vue";
import { api } from "../api/client";
import { subscribeStream } from "../api/stream";
import { useTradeAccountsStore } from "./tradeAccounts";
import type { AccountSummary, HeartbeatEntry, Order, Position, StreamMessage, Trade } from "../api/types";

export const useTradingStore = defineStore("trading", () => {
  const positions = ref<Position[]>([]);
  const orders = ref<Order[]>([]);
  const trades = ref<Trade[]>([]);
  const summary = ref<AccountSummary | null>(null);
  const heartbeats = ref<Record<string, HeartbeatEntry | null>>({});
  const signalFeed = ref<Record<string, unknown>[]>([]);
  const fillFeed = ref<Record<string, unknown>[]>([]);
  const loading = ref(false);
  const error = ref<string | null>(null);
  const accountId = ref<number | null>(null);
  let _reqSeq = 0;
  let _unsubscribe: (() => void) | null = null;

  function _clearData() {
    positions.value = [];
    orders.value = [];
    trades.value = [];
    summary.value = null;
    heartbeats.value = {};
    signalFeed.value = [];
    fillFeed.value = [];
  }

  function reset() {
    _reqSeq += 1;
    accountId.value = null;
    _clearData();
    loading.value = false;
    error.value = null;
  }

  async function refresh() {
    const tradeAccounts = useTradeAccountsStore();
    if (!tradeAccounts.loaded) await tradeAccounts.load();
    const activeId = tradeAccounts.activeId;
    if (activeId === null) {
      reset();
      return;
    }
    if (accountId.value !== activeId) _clearData();
    accountId.value = activeId;
    const seq = ++_reqSeq;
    loading.value = true;
    error.value = null;
    try {
      const [pos, ord, trd, sum, hb] = await Promise.all([
        api.positions(activeId),
        api.orders(undefined, activeId),
        api.trades(activeId),
        api.accountSummary(activeId),
        api.heartbeat(),
      ]);
      if (seq !== _reqSeq) return;
      positions.value = pos.positions;
      orders.value = ord.orders;
      trades.value = trd.trades;
      summary.value = sum;
      heartbeats.value = hb.heartbeats;
    } catch (e) {
      if (seq !== _reqSeq) return;
      error.value = e instanceof Error ? e.message : String(e);
    } finally {
      if (seq === _reqSeq) loading.value = false;
    }
  }

  function _handle(msg: StreamMessage) {
    if (msg.channel === "signal.outcome" && msg.payload) {
      signalFeed.value.unshift(msg.payload);
      if (signalFeed.value.length > 100) signalFeed.value.pop();
    } else if (msg.channel === "trade.fill" && msg.payload) {
      fillFeed.value.unshift(msg.payload);
      if (fillFeed.value.length > 100) fillFeed.value.pop();
    }
  }

  function startStream() {
    if (_unsubscribe) return;
    _unsubscribe = subscribeStream(["signal.outcome", "trade.fill", "md.bar.rb"], {
      onMessage: _handle,
    });
  }

  function stopStream() {
    _unsubscribe?.();
    _unsubscribe = null;
  }

  return {
    positions,
    orders,
    trades,
    summary,
    heartbeats,
    signalFeed,
    fillFeed,
    loading,
    error,
    accountId,
    refresh,
    reset,
    startStream,
    stopStream,
  };
});
