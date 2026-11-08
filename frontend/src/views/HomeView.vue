<script setup lang="ts">
/** 交易主页（P1）：资金六项 + 持仓表（行内平仓）+ 信号/成交流。
 *  Wave 3：账号上下文强制、loading/empty/error 三态、来源/新鲜度统一展示。 */
import { computed, h, onMounted, onUnmounted, ref } from "vue";
import { useRouter } from "vue-router";
import {
  NAlert,
  NButton,
  NCard,
  NDataTable,
  NEmpty,
  NSpace,
  NSpin,
  NTag,
  useMessage,
} from "naive-ui";
import SourceBadge from "../components/SourceBadge.vue";
import { useAccountStore } from "../stores/account";
import { useMarketStore } from "../stores/market";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import { placeManualOrder } from "../api/manual_order";
import { changeClass, fmt } from "../lib/order";
import { pendingSignalLabel } from "../lib/status_text";
import type { Position } from "../api/types";

const account = useAccountStore();
const market = useMarketStore();
const tradeAccounts = useTradeAccountsStore();
const router = useRouter();
const message = useMessage();

const summary = computed(() => account.summary);
const positions = computed(() => account.positions);
const closing = ref<string | null>(null);

const hasAccount = computed(() => tradeAccounts.activeId !== null);
const tradeAccount = computed(() => tradeAccounts.active);
const accountsLoading = computed(() => !tradeAccounts.loaded && !tradeAccounts.error);
const noActiveAccount = computed(() => tradeAccounts.loaded && tradeAccounts.activeId === null);
const accountsError = computed(() => tradeAccounts.error);
/** 资金/持仓数据错误（账号列表错误由 account.refresh 转成同一字段）。 */
const accountError = computed(() => account.error);
const dataFailed = computed(() => account.status === "error");
const hasPositionData = computed(
  () => account.status === "ready" || (account.status === "error" && account.positions.length > 0),
);

/** 无激活账号或数据缺失时统一用 --，不把 0/本地估算冒充真实金额。 */
function money(value: string | null | undefined): string {
  return hasAccount.value ? fmt(value) : "--";
}

function riskText(): string {
  if (!hasAccount.value || !summary.value) return "--";
  const ratio = summary.value.risk_ratio;
  if (ratio === undefined || ratio === null || ratio === "") return "--";
  return `${(Number(ratio) * 100).toFixed(1)}%`;
}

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

/** 持仓 enriched：现价/浮动盈亏/保证金（展示辅助，非账本权威）。 */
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
    // 平多 → direction=SHORT（direction 是报单方向，不是持仓方向）；
    // 可平量/今昨仓由后端柜台快照裁决，409 原样展示。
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

function _symbols() {
  return [...new Set(positions.value.map((p) => p.symbol))];
}

async function refreshData() {
  await account.refresh();
  for (const symbol of _symbols()) void market.refreshQuote(symbol);
}

async function retry() {
  await tradeAccounts.load();
  await refreshData();
}

function onAccountChanged() {
  void refreshData();
}

onMounted(async () => {
  await tradeAccounts.load();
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
    <!-- W3-01/W3-03：账号上下文三态 -->
    <n-alert v-if="accountsLoading" type="default" :bordered="false" class="account-guide" data-testid="accounts-loading">
      正在加载交易账号…
    </n-alert>
    <n-alert v-else-if="accountsError" type="error" class="account-guide" data-testid="accounts-error">
      <div class="guide-row">
        <span>交易账号加载失败：{{ accountsError }}</span>
        <n-button size="tiny" type="primary" tertiary data-testid="accounts-retry" @click="retry">重试</n-button>
      </div>
    </n-alert>
    <n-alert v-else-if="noActiveAccount" type="warning" class="account-guide" data-testid="no-active-account">
      <div class="guide-row">
        <span>未激活交易账号——资金、持仓与下单均不可用（数据源为激活的 CTP 账号）。</span>
        <n-button size="tiny" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
      </div>
    </n-alert>
    <n-alert v-else-if="tradeAccount !== null" type="info" :bordered="false" class="account-guide" style="--n-padding: 6px 12px">
      当前交易账号：{{ tradeAccount.name }}（{{ tradeAccount.broker_id }} / {{ tradeAccount.user_id }}）
      <span v-if="tradeAccount.last_test_ok === false" class="text-down">（最近连接测试失败：{{ tradeAccount.last_test_msg ?? "未知原因" }}）</span>
    </n-alert>

    <!-- W3-03：数据请求错误必须可见 + 可重试；旧数据同时标注可能过期 -->
    <n-alert v-if="accountError && !accountsError" type="error" class="account-guide" data-testid="account-error">
      <div class="guide-row">
        <span>交易数据加载失败：{{ accountError }}<template v-if="hasPositionData">（当前展示的可能是上次成功数据）</template></span>
        <n-button size="tiny" type="primary" tertiary data-testid="account-retry" @click="retry">重试</n-button>
      </div>
    </n-alert>

    <!-- W3-04：资金六项统一标注来源/快照时间 -->
    <div v-if="hasAccount && summary" class="data-source" data-testid="summary-source">
      <span class="source-caption">资金来源</span>
      <SourceBadge
        :source="summary.source"
        :checked-at="summary.broker_checked_at"
        broker-label="柜台资金快照"
        local-label="本地估算"
        :failed="dataFailed"
      />
      <span v-if="summary.daily_pnl_available === false" class="source-caption">日切快照不可用</span>
    </div>

    <!-- 资金六项：无激活账号/缺数据一律 -- -->
    <div class="metrics">
      <div class="metric">
        <div class="metric-label">总权益{{ summary?.estimated ? "（估算）" : "" }}</div>
        <div class="metric-value num" :class="{ 'text-tertiary': !hasAccount }">{{ money(summary?.equity) }}</div>
      </div>
      <div class="metric">
        <div class="metric-label">可用资金</div>
        <div class="metric-value num" :class="{ 'text-tertiary': !hasAccount }">{{ money(summary?.available) }}</div>
      </div>
      <div class="metric">
        <div class="metric-label">保证金占用</div>
        <div class="metric-value num" :class="{ 'text-tertiary': !hasAccount }">{{ money(summary?.margin_used) }}</div>
      </div>
      <div class="metric">
        <div class="metric-label">风险度</div>
        <div class="metric-value num" :class="hasAccount && summary && Number(summary.risk_ratio) > 0.5 ? 'text-up' : ''">
          {{ riskText() }}
        </div>
      </div>
      <div class="metric">
        <div class="metric-label">浮动盈亏</div>
        <div class="metric-value num" :class="hasAccount ? changeClass(summary?.unrealized ? Number(summary.unrealized) : null) : ''">
          {{ money(summary?.unrealized) }}
        </div>
      </div>
      <div class="metric">
        <div class="metric-label">当日已实现</div>
        <div class="metric-value num" :class="hasAccount ? changeClass(summary?.realized ? Number(summary.realized) : null) : ''">
          {{ money(summary?.realized) }}
        </div>
      </div>
    </div>

    <div class="home-grid">
      <!-- 持仓 -->
      <n-card class="card" size="small">
        <template #header>
          <span>当前持仓</span>
          <SourceBadge
            v-if="hasAccount && hasPositionData"
            data-testid="position-source"
            :source="account.positionSource"
            :checked-at="account.brokerCheckedAt"
            broker-label="CTP 柜台快照"
            local-label="本地投影"
            :failed="dataFailed"
            style="margin-left: 8px"
          />
          <n-tag
            v-if="hasAccount && account.positionSource === 'BROKER' && !account.brokerOk"
            size="tiny"
            type="error"
            :bordered="false"
            style="margin-left: 6px"
          >
            对账不一致
          </n-tag>
        </template>
        <template #header-extra>
          <n-button size="tiny" tertiary :loading="account.loading" @click="retry">刷新</n-button>
        </template>
        <n-spin :show="account.loading">
          <n-empty v-if="!hasAccount" description="未激活交易账号" data-testid="positions-empty" />
          <n-empty
            v-else-if="dataFailed && enriched.length === 0"
            description="持仓数据加载失败，请重试"
            data-testid="positions-error-empty"
          />
          <n-empty
            v-else-if="account.status === 'ready' && enriched.length === 0"
            description="暂无持仓"
            data-testid="positions-empty"
          />
          <n-data-table
            v-else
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
              {{ pendingSignalLabel(item.status) }}
            </n-tag>
            <span class="num">{{ item.contract ?? item.symbol }}</span>
            <span class="text-secondary">{{ item.detail }}</span>
          </div>
          <span v-if="!hasAccount" class="text-tertiary">未激活交易账号</span>
          <span v-else-if="recentFeed.length === 0" class="text-tertiary">暂无动态</span>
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
.data-source {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--text-tertiary);
}
.source-caption {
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
