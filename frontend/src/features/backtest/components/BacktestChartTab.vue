<script setup lang="ts">
/** 回测 K 线买卖点 Tab：品种/周期切换、KLineChart、提示与图例。 */

import { NAlert, NEmpty, NSelect, NSpace, NSpin } from "naive-ui";
import type { BarRow } from "../../../api/market";
import type { ChartMarker } from "../../../lib/trade_markers";
import KLineChart from "../../../components/KLineChart.vue";
import { CHART_INTERVAL_OPTIONS } from "../lib/trade_display";

defineProps<{
  bars: BarRow[];
  symbol: string;
  interval: string;
  markers: ChartMarker[];
  focusTs: string | null;
  tradeRangeNotice: string | null;
  error: string | null;
  loading: boolean;
  symbolOptions: { label: string; value: string }[];
  /** 自动跟踪区间内无曾进入名单/成交品种时的专用空态；手动任务保持原空态。 */
  emptyText?: string | null;
}>();

const emit = defineEmits<{
  "symbol-change": [value: string | number | null];
  "interval-change": [value: string | number | null];
}>();
</script>

<template>
  <div class="chart-head">
    <span class="chart-note"> 买卖点按当前周期定位；买红、卖绿、平仓灰（平多/平空区分），文字白色。 </span>
    <n-space>
      <n-select
        :value="symbol"
        :options="symbolOptions"
        :disabled="symbolOptions.length === 0"
        size="tiny"
        style="width: 100px"
        data-testid="backtest-chart-symbol"
        @update:value="emit('symbol-change', $event)"
      />
      <n-select :value="interval" :options="CHART_INTERVAL_OPTIONS" size="tiny" style="width: 82px" @update:value="emit('interval-change', $event)" />
    </n-space>
  </div>
  <n-alert v-if="error" type="error" :bordered="false" class="page-alert">{{ error }}</n-alert>
  <n-alert v-if="tradeRangeNotice" type="info" :bordered="false" class="page-alert" data-testid="backtest-trade-range-note">
    {{ tradeRangeNotice }}
  </n-alert>
  <div class="marker-legend">
    <span class="legend-item"><i class="legend-dot legend-buy" />买（开多）</span>
    <span class="legend-item"><i class="legend-dot legend-sell" />卖（开空）</span>
    <span class="legend-item"><i class="legend-dot legend-flat" />平多 / 平空</span>
    <span class="legend-item"><i class="legend-dot legend-roll" />换月</span>
    <span class="chart-note">默认不叠加均线（可手动开启）</span>
  </div>
  <n-spin :show="loading">
    <div class="backtest-chart">
      <KLineChart v-if="bars.length" :bars="bars" :symbol="symbol" :interval="interval" :markers="markers" :focus-ts="focusTs" :initial-overlay="[]" />
      <n-empty v-else :description="emptyText || '当前周期暂无 K 线数据'" class="chart-empty" data-testid="backtest-chart-empty" />
    </div>
  </n-spin>
</template>

<style scoped>
.chart-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
/* KLineChart 的绘图区高度取自父级确定高度（详情页由 flex 链分配）；
   回测页没有高度链，沿用旧的固定 460px（klinecharts 内部 height:100% 需要它）。
   flex:none 覆盖组件的 flex:1（flex-basis:0 会让 height 失效）。 */
.backtest-chart :deep(.kline-chart-stage) {
  height: 460px;
  flex: none;
}
.marker-legend {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 14px;
  margin: 4px 0 8px;
  font-size: 11px;
  color: var(--text-secondary);
}
.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.legend-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
}
.legend-buy {
  background: var(--up);
}
.legend-sell {
  background: var(--down);
}
.legend-flat {
  background: var(--flat);
}
.legend-roll {
  background: var(--warn);
}
</style>
