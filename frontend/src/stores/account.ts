/** 账户 store（P1）：摘要 + 持仓（trades 推导口径）+ 订单/成交。
 *  成交回流（trade.fill）自动刷新——持仓/摘要实时联动。 */

import { defineStore } from "pinia";
import { ref } from "vue";
import { api } from "../api/client";
import { subscribeStream } from "../api/stream";
import type { AccountSummary, Order, Position, Trade } from "../api/types";

export const useAccountStore = defineStore("account", () => {
  const summary = ref<AccountSummary | null>(null);
  const positions = ref<Position[]>([]);
  const orders = ref<Order[]>([]);
  const trades = ref<Trade[]>([]);
  const loading = ref(false);
  const error = ref<string | null>(null);
  let _unsub: (() => void) | null = null;

  async function refresh() {
    loading.value = true;
    error.value = null;
    try {
      const [pos, sum, ord, trd] = await Promise.all([
        api.positions(),
        api.accountSummary(),
        api.orders(),
        api.trades(),
      ]);
      positions.value = pos.positions;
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
  }

  function stopStream() {
    _unsub?.();
    _unsub = null;
  }

  return { summary, positions, orders, trades, loading, error, refresh, startStream, stopStream };
});
