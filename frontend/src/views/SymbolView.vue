<script setup lang="ts">
/** 品种详情页（P1）：行情头部 + 分时/K线（周期/主副指标）+ 五档 + 下单面板。 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { NAlert, NButton, NSpace, NTag } from "naive-ui";
import { useAccountStore } from "../stores/account";
import { useMarketStore } from "../stores/market";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import KLineChart from "../components/KLineChart.vue";
import TimeShareChart from "../components/TimeShareChart.vue";
import OrderBook from "../components/OrderBook.vue";
import OrderPanel from "../components/OrderPanel.vue";
import { errorText } from "../lib/errors";
import { changeClass, fmt, fmtPct, normalizeContract } from "../lib/order";
import { buildIntraday } from "../lib/intraday";
import { num } from "../lib/quote";
import { currentTradingDay } from "../lib/trading_sessions";

const route = useRoute();
const market = useMarketStore();
const account = useAccountStore();
const tradeAccounts = useTradeAccountsStore();

const symbol = computed(() => String(route.params.symbol ?? "rb"));
const PERIODS = [
  { key: "1m", label: "1分" },
  { key: "3m", label: "3分" },
  { key: "5m", label: "5分" },
  { key: "15m", label: "15分" },
  { key: "60m", label: "1时" },
  { key: "4h", label: "4时" },
  { key: "day", label: "日线" },
];
const interval = ref("day");
const chartMode = ref<"timeshare" | "kline">("kline");
const barsHint = ref<string | null>(null);

const quote = computed(() => market.quotes[symbol.value] ?? null);
const instrument = computed(() => market.instruments.find((i) => i.symbol === symbol.value) ?? null);
const bars = computed(() => market.bars[`${symbol.value}@${interval.value}`] ?? []);
/** 当前（或最近一个）交易日的起止——含夜盘（夜盘归属下一交易日）。 */
const tradingDay = computed(() => currentTradingDay(symbol.value));

/** 分时数据：历史 1m bars 填充到订阅前 + 实时 tick 接续（F-72）。
 * ⚠️ 不能只画订阅后的 tick——夜盘 21:00 到页面打开前左侧会整段空白。
 * 交易日/夜盘归属规则在 lib/intraday.ts，与后端 today_closes 同源。
 */
const intraday = computed(() =>
  buildIntraday({
    symbol: symbol.value,
    bars1m: market.bars[`${symbol.value}@1m`] ?? [],
    bars5m: market.bars[`${symbol.value}@5m`] ?? [],
    ticks: market.tickSeries[symbol.value] ?? [],
  }),
);

/** 最高/最低：实时快照优先；快照 high/low 缺失（tq_stream 字段名问题，F-71）
 * 时回退当前交易日分时序列（1m bars + 订阅后 tick）的极值——真实数据，不补假值。
 * 往日序列不参与（休市回退到上一交易日时不能冒充今日高低）。
 */
const dayExtremes = computed<{ high: number | null; low: number | null }>(() => {
  const quoteHigh = num(quote.value?.high);
  const quoteLow = num(quote.value?.low);
  const highOk = quoteHigh !== null && quoteHigh > 0;
  const lowOk = quoteLow !== null && quoteLow > 0;
  if (highOk && lowOk) return { high: quoteHigh, low: quoteLow };
  const series = intraday.value;
  const prices = series.dayStart === tradingDay.value.base ? series.points.map((p) => p.price) : [];
  return {
    high: highOk ? quoteHigh : prices.length > 0 ? Math.max(...prices) : null,
    low: lowOk ? quoteLow : prices.length > 0 ? Math.min(...prices) : null,
  };
});
const prevClose = computed(() => {
  if (quote.value?.prev_close !== null && quote.value?.prev_close !== undefined && quote.value.prev_close !== "") {
    return Number(quote.value.prev_close);
  }
  return instrument.value?.prev_close ?? null;
});

/** 该品种持仓（下单面板可平量用）：后端 positions 已柜台快照优先。 */
const positions = computed(() => account.positions);
const accountActive = computed(() => tradeAccounts.activeId !== null);
const noActiveAccount = computed(() => tradeAccounts.loaded && tradeAccounts.activeId === null);
const accountError = computed(() => account.error);
/** 用户关闭持仓错误提示后保持关闭；再次失败（error 重新写入）时自动恢复显示。 */
const accountErrorDismissed = ref(false);
watch(accountError, (value) => {
  if (value) accountErrorDismissed.value = false;
});

async function retryAccount() {
  await tradeAccounts.load();
  await account.refresh();
}

/** 当前真实合约：优先行情快照 contract，其次品种当前持仓，最后回退 2701。 */
const activeContract = computed(() => {
  const quoted = normalizeContract(quote.value?.contract);
  if (quoted) return quoted;
  const held = positions.value.find((p) => p.symbol === symbol.value && Number(p.quantity) > 0);
  if (held) return normalizeContract(held.contract) ?? held.contract;
  return `${instrument.value?.symbol ?? symbol.value}2701`;
});

/** 持仓成本线数据：当前品种的持仓 → K 线图绘制（开仓均价 + 手数 + 方向）。 */
const positionLines = computed(() =>
  positions.value
    .filter((p) => p.symbol === symbol.value && Number(p.quantity) > 0)
    .map((p) => ({
      contract: p.contract,
      avg_price: Number(p.avg_price ?? 0),
      volume: Number(p.quantity),
      direction: p.direction === "LONG" ? ("long" as const) : ("short" as const),
    })),
);

async function _load() {
  await tradeAccounts.load();
  await Promise.all([market.refreshQuote(symbol.value), account.refresh()]);
  if (instrument.value === null) await market.loadInstruments();
  const result = await market.loadBars(symbol.value, interval.value);
  // 1m 一并加载：分时图无实时 tick 时的回退数据源（量副图需逐分钟粒度，
  // 只有 5m 时量柱会 5 分钟一根）
  if (interval.value !== "1m") await market.loadBars(symbol.value, "1m");
  barsHint.value = result?.bars.length === 0 ? (result.hint ?? "暂无数据") : null;
}

watch(interval, async () => {
  const result = await market.loadBars(symbol.value, interval.value);
  barsHint.value = result?.bars.length === 0 ? (result.hint ?? "暂无数据") : null;
});
watch(symbol, () => {
  market.watchSymbol(symbol.value);
  void _load();
});

function onAccountChanged() {
  void account.refresh();
}

onMounted(() => {
  market.watchSymbol(symbol.value);
  void _load();
  window.addEventListener("trade-account-changed", onAccountChanged);
});
onUnmounted(() => {
  market.stopWatch();
  window.removeEventListener("trade-account-changed", onAccountChanged);
});
</script>

<template>
  <div class="symbol-page">
    <!-- 行情头部 -->
    <div class="quote-header">
      <div class="qh-left">
        <span class="qh-name">{{ instrument?.name ?? symbol }}</span>
        <n-tag size="small" :bordered="false" type="info">{{ instrument?.exchange ?? "--" }}</n-tag>
        <span class="qh-symbol num text-tertiary">{{ symbol }}</span>
        <n-tag v-if="quote?.live" size="small" :bordered="false" type="success" style="margin-left: 4px">实时</n-tag>
      </div>
      <div class="qh-price num" :class="changeClass(quote?.change_pct !== null && quote?.change_pct !== undefined ? Number(quote.change_pct) : null)">
        {{ fmt(quote?.last) }}
        <span class="qh-pct">{{ fmtPct(quote?.change_pct !== null && quote?.change_pct !== undefined ? Number(quote.change_pct) : null) }}</span>
      </div>
      <div class="qh-stats num text-secondary">
        <span>今开 {{ fmt(quote?.open) }}</span>
        <span>最高 {{ fmt(dayExtremes.high) }}</span>
        <span>最低 {{ fmt(dayExtremes.low) }}</span>
        <span>昨收 {{ fmt(prevClose) }}</span>
        <span>成交量 {{ fmt(quote?.volume, 0) }}</span>
        <span>持仓 {{ fmt(quote?.open_interest, 0) }}</span>
      </div>
    </div>

    <!-- W3-01/W3-03：账号上下文与数据错误 -->
    <n-alert v-if="noActiveAccount" type="warning" data-testid="no-active-account">
      <div class="guide-row">
        <span>未激活交易账号——可查看行情，但无法下单/平仓。</span>
        <n-button size="tiny" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
      </div>
    </n-alert>
    <n-alert
      v-else-if="accountError && !accountErrorDismissed"
      type="error"
      closable
      data-testid="account-error"
      @close="accountErrorDismissed = true"
    >
      <div class="guide-row">
        <span>持仓数据加载失败：{{ errorText(accountError) }}</span>
        <n-button size="tiny" type="primary" tertiary data-testid="account-retry" @click="retryAccount">重试</n-button>
      </div>
    </n-alert>

    <div class="symbol-grid">
      <!-- 图表区 -->
      <div class="chart-card">
        <div class="chart-toolbar">
          <div class="mode-switch">
            <button :class="{ active: chartMode === 'timeshare' }" @click="chartMode = 'timeshare'">分时</button>
            <button :class="{ active: chartMode === 'kline' }" @click="chartMode = 'kline'">K线</button>
          </div>
          <div v-if="chartMode === 'kline'" class="period-chips">
            <button
              v-for="p in PERIODS"
              :key="p.key"
              :class="{ active: interval === p.key }"
              @click="interval = p.key"
            >
              {{ p.label }}
            </button>
          </div>
        </div>

        <TimeShareChart
          v-if="chartMode === 'timeshare'"
          :points="intraday.points"
          :day-start="intraday.dayStart"
          :prev-close="prevClose"
          :symbol="symbol"
          :bars-points="intraday.barsPoints"
          :tick-points="intraday.tickPoints"
        />
        <template v-else>
          <KLineChart
            v-if="bars.length > 0"
            :bars="bars"
            :symbol="symbol"
            :interval="interval"
            :positions="positionLines"
          />
          <div v-else class="chart-empty text-tertiary">
            {{ barsHint ?? "加载中…" }}
          </div>
        </template>
      </div>

      <!-- 右侧：五档 + 下单 -->
      <div class="side-rail">
        <div class="rail-card">
          <div class="rail-title">五档盘口</div>
          <OrderBook :quote="quote" />
        </div>
        <OrderPanel
          :contract="activeContract"
          :quote="quote"
          :positions="positions"
          :account-active="accountActive"
          :position-source="account.positionSource"
          :broker-checked-at="account.brokerCheckedAt"
          :positions-loading="account.loading"
          :positions-error="account.error"
          compact
        />
        <n-space class="rail-hint" :size="4">
          <span class="text-tertiary" style="font-size: 11px">
            下单走单一交易出口（trade_gateway），平仓自动先开先平
          </span>
        </n-space>
      </div>
    </div>
  </div>
</template>

<style scoped>
.symbol-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.guide-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.quote-header {
  display: flex;
  align-items: baseline;
  gap: 16px;
  flex-wrap: wrap;
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px 16px;
}
.qh-left {
  display: flex;
  align-items: center;
  gap: 8px;
}
.qh-name {
  font-size: 16px;
  font-weight: 600;
}
.qh-symbol {
  font-size: 12px;
}
.qh-price {
  font-size: 26px;
  font-weight: 700;
}
.qh-pct {
  font-size: 14px;
  margin-left: 6px;
}
.qh-stats {
  display: flex;
  gap: 16px;
  font-size: 12px;
  flex-wrap: wrap;
}
.symbol-grid {
  display: grid;
  grid-template-columns: 1fr 300px;
  gap: 12px;
  align-items: start;
}
.chart-card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px;
  min-height: 540px;
}
.chart-toolbar {
  display: flex;
  align-items: center;
  gap: 14px;
  margin-bottom: 10px;
}
.mode-switch,
.period-chips {
  display: flex;
  gap: 4px;
}
.mode-switch button,
.period-chips button {
  padding: 3px 10px;
  font-size: 12px;
  background: var(--bg-surface-2);
  color: var(--text-secondary);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  cursor: pointer;
  transition: var(--transition);
}
.mode-switch button.active,
.period-chips button.active {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent);
}
.chart-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 460px;
  font-size: 13px;
}
.side-rail {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.rail-card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px;
}
.rail-title {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 8px;
}
@media (max-width: 1100px) {
  .symbol-grid {
    grid-template-columns: 1fr;
  }
}
</style>
