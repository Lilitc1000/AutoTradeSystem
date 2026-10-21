<script setup lang="ts">
/** 五档盘口（P1）：卖五→买五 + 挂单量；中间最新价/涨跌。
 *  SimNow 常只给一档——组件按实际档位渲染，不占位补假数据。 */
import { computed } from "vue";
import type { QuoteSnapshot } from "../api/market";
import { fmt, fmtPct } from "../lib/order";

const props = defineProps<{ quote: QuoteSnapshot | null }>();

const asks = computed(() => [...(props.quote?.asks ?? [])].reverse()); // 卖五在上
const bids = computed(() => props.quote?.bids ?? []);
const changePct = computed(() =>
  props.quote?.change_pct !== null && props.quote?.change_pct !== undefined
    ? Number(props.quote.change_pct)
    : null,
);
const last = computed(() => (props.quote ? props.quote.last : null));
const maxQty = computed(() => {
  const all = [...asks.value, ...bids.value];
  return all.reduce((max, [, q]) => Math.max(max, Number(q) || 0), 0) || 1;
});

/** 档位说明：0 档 = 无实时快照；1-4 档 = 源端深度受限（SimNow 常见）。 */
const depthNote = computed(() => {
  const levels = Math.min(asks.value.length, bids.value.length);
  if (levels === 0) {
    return "无实时深度行情（非交易时段或网关未运行）——下方价格为最近收盘价";
  }
  if (levels < 5) {
    return `当前数据源仅提供 ${levels} 档深度（真实柜台为五档，SimNow 常只给一档）`;
  }
  return null;
});
</script>

<template>
  <div class="orderbook" v-if="quote">
    <div class="ob-row" v-for="([price, qty], i) in asks" :key="'a' + i">
      <span class="ob-label">卖{{ asks.length - i }}</span>
      <span class="ob-price num text-down">{{ fmt(price) }}</span>
      <span class="ob-qty num">{{ Number(qty).toLocaleString() }}</span>
      <span class="ob-bar" :style="{ width: `${(Number(qty) / maxQty) * 100}%` }" />
    </div>
    <div class="ob-last num">
      <span :class="changePct === null ? 'text-flat' : changePct > 0 ? 'text-up' : changePct < 0 ? 'text-down' : 'text-flat'">
        {{ fmt(last) }}
      </span>
      <span class="ob-pct" :class="changePct === null ? 'text-flat' : changePct > 0 ? 'text-up' : changePct < 0 ? 'text-down' : 'text-flat'">
        {{ fmtPct(changePct) }}
      </span>
    </div>
    <div class="ob-row" v-for="([price, qty], i) in bids" :key="'b' + i">
      <span class="ob-label">买{{ i + 1 }}</span>
      <span class="ob-price num text-up">{{ fmt(price) }}</span>
      <span class="ob-qty num">{{ Number(qty).toLocaleString() }}</span>
      <span class="ob-bar" :style="{ width: `${(Number(qty) / maxQty) * 100}%` }" />
    </div>
    <div v-if="asks.length === 0 && bids.length === 0" class="ob-empty text-tertiary">
      {{ depthNote }}
    </div>
    <div v-else-if="depthNote" class="ob-note text-tertiary">{{ depthNote }}</div>
  </div>
</template>

<style scoped>
.orderbook {
  font-size: 12px;
}
.ob-row {
  position: relative;
  display: grid;
  grid-template-columns: 34px 1fr auto;
  gap: 8px;
  padding: 3px 6px;
  align-items: center;
  overflow: hidden;
}
.ob-bar {
  position: absolute;
  right: 0;
  top: 1px;
  bottom: 1px;
  background: var(--down-soft);
  opacity: 0.5;
}
.ob-row:nth-child(n + 7) .ob-bar {
  background: var(--up-soft);
}
.ob-label {
  color: var(--text-tertiary);
}
.ob-price {
  font-weight: 600;
}
.ob-qty {
  color: var(--text-secondary);
}
.ob-last {
  display: flex;
  justify-content: space-between;
  padding: 6px;
  margin: 2px 0;
  font-size: 16px;
  font-weight: 600;
  background: var(--bg-surface-2);
  border-radius: var(--radius-md);
}
.ob-pct {
  font-size: 12px;
}
.ob-empty {
  padding: 12px 6px;
  text-align: center;
}
.ob-note {
  margin-top: 6px;
  font-size: 11px;
  line-height: 1.5;
}
</style>
