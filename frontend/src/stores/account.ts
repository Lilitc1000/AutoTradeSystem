/** 账户 store（P1）：摘要 + 持仓（trades 推导口径）+ 订单/成交。
 *  成交回流（trade.fill）自动刷新——持仓/摘要实时联动。 */

import { defineStore } from "pinia";
import { ref } from "vue";
import { useTradeAccountsStore } from "./tradeAccounts";
import { api } from "../api/client";
import { subscribeStream } from "../api/stream";
import type { AccountSummary, Order, Position, Trade } from "../api/types";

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
  let _unsub: (() => void) | null = null;
  let _poll: ReturnType<typeof setInterval> | null = null;

  async function refresh() {
    loading.value = true;
    error.value = null;
    try {
      const tradeAccounts = useTradeAccountsStore();
      await tradeAccounts.load();
      const activeId = tradeAccounts.activeId;
      const [pos, sum, ord, trd] = await Promise.all([
        api.positions(activeId),
        api.accountSummary(activeId),
        api.orders(undefined, activeId),
        api.trades(activeId),
      ]);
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
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e);
    } finally {
      loading.value = false;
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
    refresh,
    startStream,
    stopStream,
  };
});
