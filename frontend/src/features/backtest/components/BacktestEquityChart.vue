<script setup lang="ts">
/** 回测权益曲线容器：ECharts 生命周期由 useBacktestEquityChart 管理。
 *
 *  读取 equity 数据与空态文案；DOM 仅在有点时渲染（旧任务/未保存显示空态）。
 */

import { toRef } from "vue";
import { NEmpty } from "naive-ui";
import type { EquityPoint } from "../../../api/backtest";
import { useBacktestEquityChart } from "../composables/useBacktestEquityChart";

const props = defineProps<{
  equity: EquityPoint[];
  emptyText: string;
  note: string;
}>();

const { dom } = useBacktestEquityChart(toRef(props, "equity"));
// vue-tsc 3 不把模板 ref="dom" 计为变量引用；显式读取保留绑定，避免 noUnusedLocals 误报。
void dom;
</script>

<template>
  <div class="chart-block">
    <div class="chart-head">
      <span class="section-label">权益曲线</span>
      <span class="chart-note">{{ note }}</span>
    </div>
    <div v-if="equity.length" ref="dom" class="equity-dom" />
    <n-empty v-else :description="emptyText" class="chart-empty" />
  </div>
</template>

<style scoped>
.chart-block {
  margin-top: 14px;
}
.chart-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.equity-dom {
  width: 100%;
  height: 220px;
}
</style>
