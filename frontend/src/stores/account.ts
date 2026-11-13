/** 账户 store：摘要 + 持仓（柜台快照优先，缺失回退本地投影）+ 订单/成交。
 *
 *  Wave 3 不变量：
 *  - 无激活账号（activeId=null）不发任何交易类请求，进入 empty 态；
 *  - 切换账号/退出登录 reset() 清空旧数据，并用请求序号丢弃旧响应；
 *  - 失败不静默：error + status=error，页面必须渲染并提供重试。
 *  W12-A/S-01：openOrders 只装 `orders?open=true` 的活动单（后端过滤，§7.1）；
 *  挂单失败单独记 openOrdersError，不拖垮资金/持仓（挂单卡可独立重试）。
 */

import { defineStore } from "pinia";
import { ref, watch } from "vue";
import { useTradeAccountsStore } from "./tradeAccounts";
import { api } from "../api/client";
import { ordersApi } from "../api/orders";
import { subscribeStream, type StreamError } from "../api/stream";
import type { AccountSummary, Order, Position, StreamMessage, Trade } from "../api/types";

export type AccountDataStatus = "idle" | "loading" | "ready" | "empty" | "error";

export const useAccountStore = defineStore("account", () => {
  const summary = ref<AccountSummary | null>(null);
  const positions = ref<Position[]>([]);
  const positionSource = ref<"LOCAL" | "BROKER">("LOCAL");
  const brokerAvailable = ref(false);
  const brokerOk = ref(false);
  const brokerCheckedAt = ref<string | null>(null);
  const localPositions = ref<Position[]>([]);
  const brokerPositions = ref<Position[]>([]);
  const orders = ref<Order[]>([]);
  /** 当前挂单：后端 `open=true` 过滤后的活动单（S-01）。 */
  const openOrders = ref<Order[]>([]);
  const openOrdersError = ref<string | null>(null);
  const trades = ref<Trade[]>([]);
  const loading = ref(false);
  /** 最近一次成功刷新的本地时刻（ISO 字符串）；用于总览“更新于 HH:mm:ss”，
   *  例行轮询静默更新时只变化这里，不置 loading（U-01/V14）。 */
  const lastUpdatedAt = ref<string | null>(null);
  const error = ref<string | null>(null);
  /** SSE 连接错误（可重试）；400/404 时 retryable=false，需用户手动重试。 */
  const streamError = ref<StreamError | null>(null);
  const status = ref<AccountDataStatus>("idle");
  /** 当前数据所属账号；null = 尚未加载/已清空。 */
  const accountId = ref<number | null>(null);
  let _reqSeq = 0;
  let _unsub: (() => void) | null = null;
  let _poll: ReturnType<typeof setInterval> | null = null;
  /** 成交/提交后的补刷新定时器（F-10）：柜台快照可能滞后，静默补拉 1–2 次。 */
  let _burstTimers = new Set<ReturnType<typeof setTimeout>>();
  let _streaming = false;
  /** 当前 SSE 订阅所属账号；用于丢弃切换前的 in-flight 帧。 */
  let _streamAccountId: number | null = null;

  function _clearData() {
    summary.value = null;
    positions.value = [];
    positionSource.value = "LOCAL";
    brokerAvailable.value = false;
    brokerOk.value = false;
    brokerCheckedAt.value = null;
    localPositions.value = [];
    brokerPositions.value = [];
    orders.value = [];
    openOrders.value = [];
    openOrdersError.value = null;
    trades.value = [];
    lastUpdatedAt.value = null;
  }

  /** 切换账号/退出登录：立即清空 + 作废在途请求（epoch 防护）。 */
  function reset() {
    _reqSeq += 1;
    _clearBurstTimers();
    accountId.value = null;
    _clearData();
    loading.value = false;
    error.value = null;
    streamError.value = null;
    status.value = "idle";
  }

  function _clearBurstTimers() {
    for (const timer of _burstTimers) clearTimeout(timer);
    _burstTimers = new Set();
  }

  /** 静默补刷新：柜台快照在成交后可能晚于 SSE 事件，按延迟补拉（幂等）。 */
  function _scheduleBurst(delays: number[]) {
    for (const delay of delays) {
      const timer = setTimeout(() => {
        _burstTimers.delete(timer);
        void refresh({ silent: true });
      }, delay);
      _burstTimers.add(timer);
    }
  }

  /** 人工平仓提交后：立即 + 1s/2s 静默刷新，确保成交后持仓数量及时回落。 */
  function refreshAfterClose() {
    void refresh({ silent: true });
    _scheduleBurst([1000, 2000]);
  }

  /** 拉取交易快照。
   *  `silent=true`：SSE/轮询兜底刷新，不置 loading（避免每次 tick 都闪 spinner，F-26）；
   *  错误仍写入 error/status，由页面展示且不影响已有数据。 */
  async function refresh(options: { silent?: boolean } = {}) {
    const silent = options.silent === true;
    const tradeAccounts = useTradeAccountsStore();
    if (!tradeAccounts.loaded) await tradeAccounts.load();
    if (tradeAccounts.error) {
      _clearData();
      accountId.value = null;
      error.value = `交易账号加载失败：${tradeAccounts.error}`;
      status.value = "error";
      if (!silent) loading.value = false;
      return;
    }
    const activeId = tradeAccounts.activeId;
    if (activeId === null) {
      // W3-01：无激活账号不发交易类请求；W3-02：清空旧账号数据。
      _reqSeq += 1;
      accountId.value = null;
      _clearData();
      if (!silent) loading.value = false;
      error.value = null;
      status.value = "empty";
      return;
    }

    if (accountId.value !== activeId) _clearData();
    accountId.value = activeId;
    const seq = ++_reqSeq;
    if (!silent) {
      loading.value = true;
      status.value = "loading";
    }
    error.value = null;
    try {
      // 挂单失败隔离：不得让 orders?open 的失败把资金/持仓一起判成 error。
      const openResult = ordersApi.open(activeId).then(
        (resp) => ({ ok: true as const, orders: resp.orders }),
        (e: unknown) => ({
          ok: false as const,
          error: e instanceof Error ? e.message : String(e),
        }),
      );
      const [pos, sum, ord, trd, openRes] = await Promise.all([
        api.positions(activeId),
        api.accountSummary(activeId),
        ordersApi.list(activeId),
        api.trades(activeId),
        openResult,
      ]);
      if (seq !== _reqSeq) return; // 旧账号/旧请求响应：丢弃
      positions.value = pos.positions;
      positionSource.value = pos.source;
      brokerAvailable.value = pos.broker_available;
      brokerOk.value = pos.broker_ok;
      brokerCheckedAt.value = pos.broker_checked_at;
      localPositions.value = pos.local_positions;
      brokerPositions.value = pos.broker_positions;
      summary.value = sum;
      orders.value = ord.orders;
      trades.value = trd.trades;
      if (openRes.ok) {
        openOrders.value = openRes.orders;
        openOrdersError.value = null;
      } else {
        // 保留上次成功数据（同账号），卡片同时标注失败并提供刷新。
        openOrdersError.value = openRes.error;
      }
      lastUpdatedAt.value = new Date().toISOString();
      status.value = "ready";
    } catch (e) {
      if (seq !== _reqSeq) return;
      error.value = e instanceof Error ? e.message : String(e);
      status.value = "error";
    } finally {
      if (seq === _reqSeq && !silent) loading.value = false;
    }
  }

  /**
   * SSE：只订阅当前激活账号的作用域频道（W12-A/F-11 C02）。
   * 全局 trade.fill / trade.order.status 已被后端拒绝（400），且会跨用户泄露。
   */
  function _openStream(activeId: number | null) {
    _unsub?.();
    _unsub = null;
    _streamAccountId = activeId;
    streamError.value = null;
    if (activeId === null) return;
    const fillChannel = `trade.fill.acct.${activeId}`;
    const statusChannel = `trade.order.status.acct.${activeId}`;
    _unsub = subscribeStream([fillChannel, statusChannel], {
      onMessage: (msg: StreamMessage) => {
        // 账号已切换/旧作用域残留帧：丢弃，不能触发新账号刷新
        if (_streamAccountId !== activeId) return;
        if (msg.channel !== fillChannel && msg.channel !== statusChannel) return;
        // F-10 §8.3：成交事件到达后补 300ms/1.5s 静默刷新，覆盖柜台快照滞后。
        void refresh({ silent: true });
        _scheduleBurst([300, 1500]);
      },
      // 旧连接的迟到错误不得覆盖新账号的连接状态
      onError: (err) => {
        if (_streamAccountId === activeId) streamError.value = err;
      },
      onOpen: () => {
        if (_streamAccountId === activeId) streamError.value = null;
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
    _openStream(useTradeAccountsStore().activeId);
  }

  /** SSE：成交/订单回报 → 刷新（持仓实时联动）；账号切换时换绑作用域。 */
  function startStream() {
    if (_streaming) return;
    _streaming = true;
    _openStream(useTradeAccountsStore().activeId);
    // 柜台持仓快照由 trade_gateway 60s 刷新；账号切换后也需要等重连，定时兜底。
    if (_poll === null) _poll = setInterval(() => void refresh({ silent: true }), 15000);
  }

  function stopStream() {
    _streaming = false;
    _streamAccountId = null;
    streamError.value = null;
    _unsub?.();
    _unsub = null;
    _clearBurstTimers();
    if (_poll !== null) {
      clearInterval(_poll);
      _poll = null;
    }
  }

  // 账号切换（顶栏/账号页）：关闭旧 EventSource，按新 activeId 重新订阅。
  // 禁止沿用旧作用域；旧响应由 refresh 的 epoch 与 _streamAccountId 双重丢弃。
  // 数据清空由切换动作（AccountSwitcher / AccountsView）在调 activate 前完成，
  // 这里只换绑订阅，避免与切换后的 refresh 抢跑把新数据再清掉。
  watch(
    () => useTradeAccountsStore().activeId,
    (activeId) => {
      if (!_streaming || _streamAccountId === activeId) return;
      _openStream(activeId);
    },
  );

  return {
    summary,
    positions,
    localPositions,
    brokerPositions,
    positionSource,
    brokerAvailable,
    brokerOk,
    brokerCheckedAt,
    orders,
    openOrders,
    openOrdersError,
    trades,
    loading,
    lastUpdatedAt,
    error,
    streamError,
    status,
    accountId,
    refresh,
    refreshAfterClose,
    reset,
    startStream,
    stopStream,
    retryStream,
  };
});
