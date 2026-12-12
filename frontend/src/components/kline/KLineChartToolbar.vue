<script setup lang="ts">
/** K 线主图工具条：主图指标多选、参数入口、指标数值与 OHLC。
 *
 *  工具条位于图表区域之外（不遮挡绘图区）；数值全部来自当前可视窗口。
 */
import { NSelect, NTag } from "naive-ui";
import type { BarRow } from "../../api/market";
import { fmtFixed } from "../../lib/format";
import KLineParamButton from "./KLineParamButton.vue";

type Overlay = "MA" | "EMA" | "BOLL";

const overlay = defineModel<Overlay[]>("overlay", { required: true });
defineProps<{
  overlayOptions: { label: string; value: Overlay }[];
  overlayValues: { group: string; items: { label: string; value: string }[] }[];
  lastBar: BarRow | null;
  symbol: string;
  interval: string;
  lastBarTs: string;
}>();

const emit = defineEmits<{ "open-params": [] }>();
</script>

<template>
  <div class="kline-toolbar">
    <n-select
      v-model:value="overlay"
      multiple
      :options="overlayOptions"
      size="tiny"
      placeholder="无主图指标"
      class="kline-select"
      style="width: 160px"
    />
    <KLineParamButton @click="emit('open-params')" />
    <div class="kline-values num kline-values-stack">
      <n-tag v-if="overlay.length === 0" size="small" :bordered="false">未叠加指标</n-tag>
      <div v-for="g in overlayValues" :key="g.group" class="kline-value-row">
        <span v-for="v in g.items" :key="v.label" class="kline-value">
          <i class="kline-value-label">{{ v.label }}</i>{{ v.value }}
        </span>
      </div>
    </div>
    <div class="kline-toolbar-right">
      <div class="ohlc-row num">
        <span class="ohlc-item"><i>开</i>{{ fmtFixed(lastBar?.open ?? null) }}</span>
        <span class="ohlc-item"><i>高</i>{{ fmtFixed(lastBar?.high ?? null) }}</span>
        <span class="ohlc-item"><i>低</i>{{ fmtFixed(lastBar?.low ?? null) }}</span>
        <span class="ohlc-item"><i>收</i>{{ fmtFixed(lastBar?.close ?? null) }}</span>
      </div>
      <div class="ohlc-sub num text-secondary">{{ symbol }} · {{ interval }} · {{ lastBarTs }}</div>
    </div>
  </div>
</template>

<style scoped>
.kline-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 26px;
  flex-wrap: wrap;
}
.kline-values {
  display: flex;
  gap: 12px;
  font-size: 12px;
  color: var(--text-primary);
  flex-wrap: wrap;
}
.kline-values-stack {
  display: flex;
  flex-direction: column;
  gap: 2px;
  align-items: flex-start;
}
.kline-value-row {
  display: flex;
  gap: 10px;
  white-space: nowrap;
}
.kline-value-label {
  font-style: normal;
  color: var(--text-tertiary);
  margin-right: 4px;
  font-size: 11px;
}
.kline-toolbar-right {
  margin-left: auto;
  font-size: 12px;
}
.ohlc-row {
  display: flex;
  gap: 10px;
  font-size: 12px;
}
.ohlc-item i {
  font-style: normal;
  color: var(--n-text-color-3, #8a8f99);
  margin-right: 3px;
}
.ohlc-sub {
  font-size: 11px;
  margin-top: 2px;
  text-align: right;
}
</style>
