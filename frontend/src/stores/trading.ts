/** 交易域 store：REST 快照 + SSE 实时流（策略信号）。
 *
 *  Wave 3：与 account store 相同的账号上下文/epoch 规则——无 activeId 不发
 *  交易类请求，切换/退出清空，旧响应丢弃。
 *  W12-A（F-11/C02）：SSE 只订阅 owner 作用域频道 `signal.outcome.owner.<me.id>`，
 *  全局 `signal.outcome` 仅供后端内部消费者，订阅会被 400 拒绝；登出/切换
 *  owner 时必须重建或停止，旧 owner 的残留帧丢弃。
 */

import { defineStore } from "pinia";
import { ref, watch } from "vue";
import { api } from "../api/client";
import { ordersApi } from "../api/orders";
import { subscribeStream, type StreamError } from "../api/stream";
import { useAuthStore } from "./auth";
import { useTradeAccountsStore } from "./tradeAccounts";
import type { AccountSummary, HeartbeatEntry, Order, Position, StreamMessage, Trade } from "../api/types";

export const useTradingStore = defineStore("trading", () => {
  const positions = ref<Position[]>([]);
  const orders = ref<Order[]>([]);
  const trades = ref<Trade[]>([]);
  const summary = ref<AccountSummary | null>(null);
  const heartbeats = ref<Record<string, HeartbeatEntry | null>>({});
  const signalFeed = ref<Record<string, unknown>[]>([]);
  const loading = ref(false);
  const error = ref<string | null>(null);
  /** SSE 连接错误（可重试）；400/404 时 retryable=false，需用户手动重试。 */
  const streamError = ref<StreamError | null>(null);
  const accountId = ref<number | null>(null);
  let _reqSeq = 0;
  let _unsubscribe: (() => void) | null = null;
  let _streaming = false;
  let _streamOwnerId: number | null = null;

  function _clearData() {
    positions.value = [];
    orders.value = [];
    trades.value = [];
    summary.value = null;
    heartbeats.value = {};
    signalFeed.value = [];
  }

  function reset() {
    _reqSeq += 1;
    accountId.value = null;
    _clearData();
    loading.value = false;
    error.value = null;
    streamError.value = null;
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
        ordersApi.list(activeId),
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

  function _handleSignal(payload: Record<string, unknown>) {
    signalFeed.value.unshift(payload);
    if (signalFeed.value.length > 100) signalFeed.value.pop();
  }

  /** 按当前登录用户重建 owner 作用域订阅；旧 EventSource 先关闭。 */
  function _openStream(ownerId: number | null) {
    _unsubscribe?.();
    _unsubscribe = null;
    _streamOwnerId = ownerId;
    streamError.value = null;
    if (ownerId === null) return;
    const channel = `signal.outcome.owner.${ownerId}`;
    _unsubscribe = subscribeStream([channel], {
      onMessage: (msg: StreamMessage) => {
        // 旧 owner 的残留帧/无关帧丢弃（EventSource 关闭前可能仍有 in-flight 消息）
        if (msg.channel !== channel || _streamOwnerId !== ownerId || !msg.payload) return;
        _handleSignal(msg.payload);
      },
      // 旧连接的迟到错误不得覆盖新 owner 的连接状态
      onError: (err) => {
        if (_streamOwnerId === ownerId) streamError.value = err;
      },
      onOpen: () => {
        if (_streamOwnerId === ownerId) streamError.value = null;
      },
    });
  }

  /** 手动重试 SSE（400/404 后 subscribeStream 已停止自动重连）。 */
  function retryStream() {
    if (!_streaming) {
      startStream();
      return;
    }
    streamError.value = null;
    _openStream(useAuthStore().user?.id ?? null);
  }

  function startStream() {
    if (_streaming) return;
    _streaming = true;
    _openStream(useAuthStore().user?.id ?? null);
  }

  function stopStream() {
    _streaming = false;
    _streamOwnerId = null;
    streamError.value = null;
    _unsubscribe?.();
    _unsubscribe = null;
  }

  // 登录后补 /me 或切换用户时，owner 作用域必须跟随重建；未 startStream 时不动作。
  watch(
    () => useAuthStore().user?.id ?? null,
    (ownerId) => {
      if (!_streaming || _streamOwnerId === ownerId) return;
      _openStream(ownerId);
    },
  );

  return {
    positions,
    orders,
    trades,
    summary,
    heartbeats,
    signalFeed,
    loading,
    error,
    streamError,
    accountId,
    refresh,
    reset,
    startStream,
    stopStream,
    retryStream,
  };
});
