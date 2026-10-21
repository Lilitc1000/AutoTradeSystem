<script setup lang="ts">
/** 品种详情页（P1）：行情头部 + 分时/K线（周期/主副指标）+ 五档 + 下单面板。 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { NSpace, NTag } from "naive-ui";
import { useAccountStore } from "../stores/account";
import { useMarketStore } from "../stores/market";
import KLineChart from "../components/KLineChart.vue";
import TimeShareChart from "../components/TimeShareChart.vue";
import OrderBook from "../components/OrderBook.vue";
import OrderPanel from "../components/OrderPanel.vue";
import { changeClass, fmt, fmtPct } from "../lib/order";
import type { TickPoint } from "../stores/market";

const route = useRoute();
const market = useMarketStore();
const account = useAccountStore();

const symbol = computed(() => String(route.params.symbol ?? "rb"));
const PERIODS = [
  { key: "1m", label: "1分" },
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
const tickPoints = computed<TickPoint[]>(() => market.tickSeries[symbol.value] ?? []);
const prevClose = computed(() => {
  if (quote.value?.prev_close !== null && quote.value?.prev_close !== undefined && quote.value.prev_close !== "") {
    return Number(quote.value.prev_close);
  }
  return instrument.value?.prev_close ?? null;
});

/** 该品种持仓（下单面板可平量用）。 */
const positions = computed(() => account.positions);

async function _load() {
  await Promise.all([market.refreshQuote(symbol.value), account.refresh()]);
  if (instrument.value === null) await market.loadInstruments();
  const result = await market.loadBars(symbol.value, interval.value);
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

onMounted(() => {
  market.watchSymbol(symbol.value);
  void _load();
});
onUnmounted(() => market.stopWatch());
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
        <span>最高 {{ fmt(quote?.high) }}</span>
        <span>最低 {{ fmt(quote?.low) }}</span>
        <span>昨收 {{ fmt(prevClose) }}</span>
        <span>成交量 {{ fmt(quote?.volume, 0) }}</span>
        <span>持仓 {{ fmt(quote?.open_interest, 0) }}</span>
      </div>
    </div>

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

        <TimeShareChart v-if="chartMode === 'timeshare'" :points="tickPoints" :prev-close="prevClose" />
        <template v-else>
          <KLineChart v-if="bars.length > 0" :bars="bars" :symbol="symbol" :interval="interval" />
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
        <OrderPanel :contract="(instrument?.symbol ?? symbol) + '2701'" :quote="quote" :positions="positions" compact />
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
