<script setup lang="ts">
/** 交易主页（P1）：资金六项 + 持仓表（行内平仓）+ 信号/成交流。
 *  数据：account store（trades 推导口径）+ market store（最新价）。 */
import { computed, h, onMounted, onUnmounted, ref } from "vue";
import { useRouter } from "vue-router";
import { NCard, NDataTable, NSpin, NTag, NSpace, NButton, useMessage } from "naive-ui";
import { useAccountStore } from "../stores/account";
import { useMarketStore } from "../stores/market";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import type { TradeAccountView } from "../api/accounts";
import { placeManualOrder } from "../api/manual_order";
import { changeClass, fmt } from "../lib/order";
import type { Position } from "../api/types";

const account = useAccountStore();
const market = useMarketStore();
const tradeAccounts = useTradeAccountsStore();
const router = useRouter();
const message = useMessage();

const summary = computed(() => account.summary);
const positions = computed(() => account.positions);
const closing = ref<string | null>(null);

/** 激活交易账号（null = 未登录交易账号——资金/持仓读不了，引导去账号页）。 */
const tradeAccount = ref<TradeAccountView | null>(null);
const accountsLoading = ref(true);
/** 无激活账号：资金六项显示 --（本地估算的 initial_capital 不作展示）。 */
const noAccount = computed(() => tradeAccount.value === null);
/** 无真实柜台数据：未激活账号，或激活了但连不上柜台（summary 为本地估算口径）——
 *  此时资金类指标显示 0，避免把"本地估算的初始资金"当成真实权益 */
const noRealData = computed(() => noAccount.value);

/** 最近动态（成交 + 订单，带合约名）。 */
interface FeedItem {
  status: string;
  contract?: string;
  symbol?: string;
  detail: string;
}

const recentFeed = computed<FeedItem[]>(() => {
  const orderById = new Map(account.orders.map((o) => [o.id, o]));
  const feed: FeedItem[] = [];
  for (const t of account.trades.slice(0, 6)) {
    const order = orderById.get(t.order_pk);
    feed.push({
      status: "FILLED",
      contract: order?.contract,
      symbol: order?.symbol,
      detail: `${fmt(t.quantity, 0)} 手 @ ${fmt(t.price)}`,
    });
  }
  for (const o of account.orders.slice(0, 6)) {
    if (o.status !== "FILLED") {
      feed.push({
        status: o.status,
        contract: o.contract,
        symbol: o.symbol,
        detail: `${o.direction} ${o.offset} ${fmt(o.quantity, 0)} 手`,
      });
    }
  }
  return feed.slice(0, 10);
});

/** 品种元数据（乘数/保证金率）。 */
const meta = computed(() => {
  const map: Record<string, { multiplier: number; marginRate: number }> = {};
  for (const item of market.instruments) {
    map[item.symbol] = { multiplier: Number(item.multiplier) || 1, marginRate: Number(item.margin_rate) || 0.1 };
  }
  return map;
});

/** 持仓 enriched：现价/浮动盈亏/保证金。 */
const enriched = computed(() =>
  positions.value.map((p) => {
    const m = meta.value[p.symbol];
    const quote = market.quotes[p.symbol];
    const last = quote ? Number(quote.last) : null;
    const avg = p.avg_price !== null ? Number(p.avg_price) : null;
    const qty = Number(p.quantity) || 0;
    const multiplier = m?.multiplier ?? 1;
    const marginRate = m?.marginRate ?? 0.1;
    const pnl = last !== null && avg !== null ? (last - avg) * qty * multiplier * (p.direction === "LONG" ? 1 : -1) : null;
    const margin = last !== null ? qty * last * multiplier * marginRate : null;
    return { ...p, last, pnl, margin };
  }),
);

/** 点击持仓行进入对应品种详情；行内平仓按钮不触发跳转。 */
function positionRowProps(row: (typeof enriched.value)[number]) {
  return {
    style: "cursor: pointer;",
    onClick: (event: MouseEvent) => {
      const target = event.target as HTMLElement | null;
      if (target?.closest("button")) return;
      void router.push(`/market/${encodeURIComponent(row.symbol)}`);
    },
  };
}

const positionColumns = [
  {
    title: "合约",
    key: "contract",
    render: (row: (typeof enriched.value)[number]) => h(
      "span",
      { class: "num" },
      row.contract,
    ),
  },
  {
    title: "方向",
    key: "direction",
    render: (row: (typeof enriched.value)[number]) =>
      h(NTag, { type: row.direction === "LONG" ? "error" : "success", size: "small", bordered: false }, () => (row.direction === "LONG" ? "多" : "空")),
  },
  { title: "手数", key: "quantity", render: (row: (typeof enriched.value)[number]) => h("span", { class: "num" }, fmt(row.quantity, 0)) },
  {
    title: "今/昨",
    key: "split",
    render: (row: (typeof enriched.value)[number]) =>
      h("span", { class: "num text-secondary" }, `${fmt(row.today_quantity, 0)} / ${fmt(row.yesterday_quantity, 0)}`),
  },
  { title: "均价", key: "avg_price", render: (row: (typeof enriched.value)[number]) => h("span", { class: "num" }, fmt(row.avg_price)) },
  { title: "最新价", key: "last", render: (row: (typeof enriched.value)[number]) => h("span", { class: "num" }, fmt(row.last)) },
  {
    title: "浮动盈亏",
    key: "pnl",
    render: (row: (typeof enriched.value)[number]) =>
      h("span", { class: `num ${row.pnl === null ? "" : row.pnl > 0 ? "text-up" : row.pnl < 0 ? "text-down" : ""}` }, fmt(row.pnl)),
  },
  { title: "保证金", key: "margin", render: (row: (typeof enriched.value)[number]) => h("span", { class: "num text-secondary" }, fmt(row.margin)) },
  {
    title: "操作",
    key: "actions",
    render: (row: (typeof enriched.value)[number]) =>
      h(
        NButton,
        {
          size: "tiny",
          tertiary: true,
          loading: closing.value === row.contract,
          onClick: () => void _closePosition(row),
        },
        () => "平仓",
      ),
  },
];

async function _closePosition(row: Position & { last: number | null }) {
  if (closing.value) return;
  closing.value = row.contract;
  try {
    await placeManualOrder({
      contract: row.contract,
      direction: row.direction === "LONG" ? "SHORT" : "LONG",
      offset: "CLOSE",
      quantity: Math.trunc(Number(row.quantity)),
      price_type: "MARKET",
    });
    message.success(`已提交平仓：${row.contract}`);
    await account.refresh();
  } catch (e) {
    message.error(e instanceof Error ? e.message : String(e));
  } finally {
    closing.value = null;
  }
}

function brokerTime(value: string | null): string {
  if (!value) return "";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function _symbols() {
  return [...new Set(positions.value.map((p) => p.symbol))];
}

async function refreshAccountView() {
  await tradeAccounts.load();
  tradeAccount.value = tradeAccounts.accounts.find((a) => a.id === tradeAccounts.activeId) ?? null;
  await account.refresh();
  for (const symbol of _symbols()) void market.refreshQuote(symbol);
}

function onAccountChanged() {
  void refreshAccountView();
}

onMounted(async () => {
  accountsLoading.value = true;
  try {
    await tradeAccounts.load();
    tradeAccount.value = tradeAccounts.accounts.find((a) => a.id === tradeAccounts.activeId) ?? null;
  } catch {
    tradeAccount.value = null; // 账号接口失败按未登录处理（引导仍可见）
  } finally {
    accountsLoading.value = false;
  }
  await Promise.all([account.refresh(), market.loadInstruments()]);
  account.startStream();
  for (const symbol of _symbols()) void market.refreshQuote(symbol);
  window.addEventListener("trade-account-changed", onAccountChanged);
});
onUnmounted(() => {
  account.stopStream();
  window.removeEventListener("trade-account-changed", onAccountChanged);
});
</script>

<template>
  <div class="home">
    <!-- 未登录交易账号引导：资金/持仓读不了（当前数据源 = 激活 CTP 账号） -->
    <n-alert v-if="!accountsLoading && tradeAccount === null" type="warning" class="account-guide">
      <div class="guide-row">
        <span>尚未登录交易账号——资金、持仓与下单均不可用（数据源为激活的 CTP 账号）。</span>
        <n-button size="tiny" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
      </div>
    </n-alert>
    <n-alert v-else-if="tradeAccount !== null" type="info" :bordered="false" class="account-guide" style="--n-padding: 6px 12px">
      当前交易账号：{{ tradeAccount.name }}（{{ tradeAccount.broker_id }} / {{ tradeAccount.user_id }}）
      <span v-if="tradeAccount.last_test_ok === false" class="text-down">（最近连接测试失败：{{ tradeAccount.last_test_msg ?? "未知原因" }}）</span>
      <span class="source-note">
        持仓：{{ account.positionSource === "BROKER" ? "CTP 柜台快照" : "本地成交投影（当前账号无柜台快照）" }}
        <span v-if="account.brokerCheckedAt">（{{ brokerTime(account.brokerCheckedAt) }}）</span>
        <span v-if="account.positionSource === 'BROKER' && !account.brokerOk" class="text-down">对账不一致</span>
      </span>
    </n-alert>

      <!-- 资金六项：无真实柜台数据（未激活 或 连不上柜台=本地估算）时显示 0 -->
      <div class="metrics">
        <div class="metric">
          <div class="metric-label">总权益{{ noRealData ? "" : summary?.estimated ? "（估算）" : "" }}</div>
          <div class="metric-value num" :class="{ 'text-tertiary': noRealData }">{{ noRealData ? "0.00" : fmt(summary?.equity) }}</div>
        </div>
        <div class="metric">
          <div class="metric-label">可用资金</div>
          <div class="metric-value num" :class="{ 'text-tertiary': noRealData }">{{ noRealData ? "0.00" : fmt(summary?.available) }}</div>
        </div>
      <div class="metric">
        <div class="metric-label">保证金占用</div>
        <div class="metric-value num" :class="{ 'text-tertiary': noAccount }">{{ noAccount ? "--" : fmt(summary?.margin_used) }}</div>
      </div>
      <div class="metric">
        <div class="metric-label">风险度</div>
        <div class="metric-value num" :class="!noAccount && summary && Number(summary.risk_ratio) > 0.5 ? 'text-up' : ''">
          {{ noAccount || summary?.risk_ratio === undefined ? "--" : `${(Number(summary.risk_ratio) * 100).toFixed(1)}%` }}
        </div>
      </div>
      <div class="metric">
        <div class="metric-label">浮动盈亏</div>
        <div class="metric-value num" :class="!noAccount ? changeClass(summary?.unrealized ? Number(summary.unrealized) : null) : ''">
          {{ noAccount ? "--" : fmt(summary?.unrealized) }}
        </div>
      </div>
      <div class="metric">
        <div class="metric-label">当日已实现</div>
        <div class="metric-value num" :class="!noAccount ? changeClass(summary?.realized ? Number(summary.realized) : null) : ''">
          {{ noAccount ? "--" : fmt(summary?.realized) }}
        </div>
      </div>
    </div>

    <div class="home-grid">
      <!-- 持仓 -->
      <n-card class="card" size="small">
        <template #header>
          <span>当前持仓</span>
          <n-tag v-if="!noAccount" size="small" :bordered="false" :type="account.positionSource === 'BROKER' ? 'success' : 'warning'" style="margin-left: 8px">
            {{ account.positionSource === "BROKER" ? "CTP 柜台" : "本地投影" }}
          </n-tag>
        </template>
        <template #header-extra>
          <n-button size="tiny" tertiary @click="account.refresh()">刷新</n-button>
        </template>
        <n-spin :show="account.loading">
          <n-data-table
            :columns="positionColumns"
            :data="enriched"
            :row-props="positionRowProps"
            :bordered="false"
            size="small"
            :style="{ minHeight: '120px' }"
          />
        </n-spin>
      </n-card>

      <!-- 信号/成交 -->
      <n-card class="card" size="small" title="实时动态">
        <n-space vertical :size="8">
          <div v-for="(item, i) in recentFeed" :key="i" class="feed-row">
            <n-tag size="small" :bordered="false" :type="item.status === 'FILLED' || item.status === 'EXECUTED' ? 'success' : 'info'">
              {{ item.status }}
            </n-tag>
            <span class="num">{{ item.contract ?? item.symbol }}</span>
            <span class="text-secondary">{{ item.detail }}</span>
          </div>
          <span v-if="recentFeed.length === 0" class="text-tertiary">暂无动态</span>
        </n-space>
      </n-card>
    </div>
  </div>
</template>

<style scoped>
.home {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.metrics {
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  gap: 10px;
}
.metric {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px 14px;
}
.metric-label {
  font-size: 12px;
  color: var(--text-secondary);
  margin-bottom: 6px;
}
.metric-value {
  font-size: 20px;
  font-weight: 600;
}
.home-grid {
  display: grid;
  grid-template-columns: 1fr 340px;
  gap: 12px;
  align-items: start;
}
.card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
}
.feed-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}
.source-note {
  margin-left: 10px;
  color: var(--text-tertiary);
  font-size: 11px;
}
.account-guide .guide-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
@media (max-width: 1100px) {
  .metrics {
    grid-template-columns: repeat(3, 1fr);
  }
  .home-grid {
    grid-template-columns: 1fr;
  }
}
</style>
