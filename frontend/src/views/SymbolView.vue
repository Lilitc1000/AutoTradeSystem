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
import { changeClass, fmt, fmtPct, normalizeContract } from "../lib/order";
import type { TickPoint } from "../stores/market";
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
/** 当日零点（分时图按定义只显示当日走势，不含往日数据）。 */
/** 当前（或最近一个）交易日的起止——含夜盘（夜盘归属下一交易日）。 */
const tradingDay = computed(() => currentTradingDay(symbol.value));

/** 分时数据 + 其所属交易日 0 点（回退到往日时同步变化，供 x 轴定位）。
 * 交易日归属数据驱动：**交易日 = 有日盘的自然日**；夜盘 bar（21:00 后）归属
 * **下一个交易日**——周五晚夜盘 → 下周一，跨周末/节假日天然正确。
 * ⚠️ 勿用"自然日 +1/日历回退"：周五夜盘会被错归到周六、周一漏夜盘。
 */
const intraday = computed<{ points: TickPoint[]; dayStart: number }>(() => {
  const { start, end } = tradingDay.value;
  const target0 = currentTradingDay(symbol.value).base; // 当前交易日 0 点
  // 实时 tick：取当前交易日区间内（订阅起积累的序列）
  const rawTicks = (market.tickSeries[symbol.value] ?? []).filter((p) => p.ts >= start && p.ts <= end);
  if (rawTicks.length > 0) {
    // tick.volume 是快照的**当日累计成交量** → 差分为分钟量（量副图口径）；
    // avg 优先用 tqsdk 官方当日均价（=累计成交额/累计量），缺失时用
    // Σ(价×量)/Σ(量) 累计近似（分时均价线 = VWAP，开盘重置）
    let prevCum: number | null = null;
    let cumPV = 0;
    let cumV = 0;
    const points = rawTicks.map((t) => {
      const cum = t.volume ?? 0;
      const vol = prevCum !== null && cum >= prevCum ? cum - prevCum : 0;
      prevCum = cum;
      let avg: number | null;
      if (t.avg !== null && t.avg !== undefined) {
        avg = t.avg;
      } else {
        cumPV += t.price * vol;
        cumV += vol;
        avg = cumV > 0 ? cumPV / cumV : null;
      }
      return { ...t, volume: vol, avg };
    });
    return { points, dayStart: target0 };
  }
  const all = [...(market.bars[`${symbol.value}@1m`] ?? []), ...(market.bars[`${symbol.value}@5m`] ?? [])];
  if (all.length === 0) return { points: [], dayStart: target0 };
  // 交易日集合 = 有日盘的自然日 ∪ **夜盘归属日**（夜盘归下一个交易日；若新交易日
  // 刚开夜盘还没有日盘，则 date+1——否则夜盘进行中时今日数据被整段忽略）
  const midn = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const dayDates = [
    ...new Set(
      all
        .filter((b) => {
          const h = new Date(b.ts).getHours();
          return h >= 3 && h < 21;
        })
        .map((b) => midn(new Date(b.ts))),
    ),
  ].sort((a, b) => a - b);
  if (dayDates.length === 0) return { points: [], dayStart: target0 };
  /** 夜盘 bar 的自然日 → 所属交易日 0 点 */
  const nightTd = (date: number): number => dayDates.find((x) => x > date) ?? date + 86_400_000;
  const tdSet = new Set<number>(dayDates);
  for (const b of all) {
    const d = new Date(b.ts);
    if (d.getHours() >= 21) tdSet.add(nightTd(midn(d)));
  }
  const tdays = [...tdSet].sort((a, b) => a - b);
  /** bar 时间戳 → 所属交易日 0 点 */
  const tdOf = (t: number): number | null => {
    const d = new Date(t);
    const date = midn(d);
    const h = d.getHours();
    if (h >= 21) return nightTd(date); // 夜盘 → 下一个交易日
    if (h < 3) return dayDates.find((x) => x >= date) ?? null; // 凌晨延续夜盘 → 当日
    return dayDates.includes(date) ? date : null;
  };
  // 目标交易日：优先当前时刻所属交易日（currentTradingDay 已处理 20 点后算次日），
  // 无数据（休市/尚未开始）时回落到最近一个更早的交易日
  let target: number = target0;
  if (!tdays.includes(target)) {
    const earlier = tdays.filter((d) => d <= target0);
    if (earlier.length === 0) return { points: [], dayStart: target0 };
    target = earlier[earlier.length - 1];
  }
  const picked = all
    .filter((b) => tdOf(new Date(b.ts).getTime()) === target)
    .sort((a, b) => new Date(a.ts).getTime() - new Date(b.ts).getTime());
  // 分时均价线（VWAP）= 当日累计成交额 ÷ 累计成交量；分钟数据无成交额，
  // 用 Σ(close×vol)/Σ(vol) 累计近似（每日开盘重置）
  let cumPV = 0;
  let cumV = 0;
  const points = picked.map((b) => {
    const vol = Number(b.volume) || 0;
    cumPV += Number(b.close) * vol;
    cumV += vol;
    return {
      ts: new Date(b.ts).getTime(),
      price: Number(b.close),
      avg: cumV > 0 ? cumPV / cumV : null,
      volume: vol,
    };
  });
  return { points, dayStart: target };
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
        <span>最高 {{ fmt(quote?.high) }}</span>
        <span>最低 {{ fmt(quote?.low) }}</span>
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
    <n-alert v-else-if="accountError" type="error" data-testid="account-error">
      <div class="guide-row">
        <span>持仓数据加载失败：{{ accountError }}</span>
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
