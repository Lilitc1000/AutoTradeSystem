/** 账户 store：摘要 + 持仓（柜台快照优先，缺失回退本地投影）+ 订单/成交。
 *
 *  Wave 3 不变量：
 *  - 无激活账号（activeId=null）不发任何交易类请求，进入 empty 态；
 *  - 切换账号/退出登录 reset() 清空旧数据，并用请求序号丢弃旧响应；
 *  - 失败不静默：error + status=error，页面必须渲染并提供重试。
 */

import { defineStore } from "pinia";
import { ref } from "vue";
import { useTradeAccountsStore } from "./tradeAccounts";
import { api } from "../api/client";
import { subscribeStream } from "../api/stream";
import type { AccountSummary, Order, Position, Trade } from "../api/types";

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
  const trades = ref<Trade[]>([]);
  const loading = ref(false);
  const error = ref<string | null>(null);
  const status = ref<AccountDataStatus>("idle");
  /** 当前数据所属账号；null = 尚未加载/已清空。 */
  const accountId = ref<number | null>(null);
  let _reqSeq = 0;
  let _unsub: (() => void) | null = null;
  let _poll: ReturnType<typeof setInterval> | null = null;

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
    trades.value = [];
  }

  /** 切换账号/退出登录：立即清空 + 作废在途请求（epoch 防护）。 */
  function reset() {
    _reqSeq += 1;
    accountId.value = null;
    _clearData();
    loading.value = false;
    error.value = null;
    status.value = "idle";
  }

  async function refresh() {
    const tradeAccounts = useTradeAccountsStore();
    if (!tradeAccounts.loaded) await tradeAccounts.load();
    if (tradeAccounts.error) {
      _clearData();
      accountId.value = null;
      error.value = `交易账号加载失败：${tradeAccounts.error}`;
      status.value = "error";
      loading.value = false;
      return;
    }
    const activeId = tradeAccounts.activeId;
    if (activeId === null) {
      // W3-01：无激活账号不发交易类请求；W3-02：清空旧账号数据。
      _reqSeq += 1;
      accountId.value = null;
      _clearData();
      loading.value = false;
      error.value = null;
      status.value = "empty";
      return;
    }

    if (accountId.value !== activeId) _clearData();
    accountId.value = activeId;
    const seq = ++_reqSeq;
    loading.value = true;
    error.value = null;
    status.value = "loading";
    try {
      const [pos, sum, ord, trd] = await Promise.all([
        api.positions(activeId),
        api.accountSummary(activeId),
        api.orders(undefined, activeId),
        api.trades(activeId),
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
      status.value = "ready";
    } catch (e) {
      if (seq !== _reqSeq) return;
      error.value = e instanceof Error ? e.message : String(e);
      status.value = "error";
    } finally {
      if (seq === _reqSeq) loading.value = false;
    }
  }

  /** SSE：成交/订单回报 → 刷新（持仓实时联动）。 */
  function startStream() {
    if (_unsub) return;
    _unsub = subscribeStream(["trade.fill", "trade.order.status"], {
      onMessage: (msg) => {
        if (msg.channel === "trade.fill" || msg.channel === "trade.order.status") {
          void refresh();
        }
      },
    });
    // 柜台持仓快照由 trade_gateway 60s 刷新；账号切换后也需要等重连，定时兜底。
    _poll = setInterval(() => void refresh(), 15000);
  }

  function stopStream() {
    _unsub?.();
    _unsub = null;
    if (_poll !== null) {
      clearInterval(_poll);
      _poll = null;
    }
  }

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
    trades,
    loading,
    error,
    status,
    accountId,
    refresh,
    reset,
    startStream,
    stopStream,
  };
});
