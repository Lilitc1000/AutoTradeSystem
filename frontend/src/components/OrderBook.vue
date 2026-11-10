<script setup lang="ts">
/** 五档盘口（P1）：卖五→买五 + 挂单量；中间最新价/涨跌。
 *  SimNow 常只给一档——组件按实际档位渲染，不占位补假数据。
 *  F-70：档位行与中间价行必须共用同一套 grid 列宽（标签/价格/量列对齐），
 *  不能再让中间行用 flex space-between 自成一套列宽。
 *  方向色由 .ask-row / .bid-row 显式类决定，禁止按 nth-child 或档位数量推断：
 *  SimNow 常只给 1 档，按第 7 行切色会把买盘误染成卖盘色。 */
import { computed } from "vue";
import type { QuoteSnapshot } from "../api/market";
import { changeClass, fmt, fmtPct } from "../lib/order";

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
    <div class="ob-row ask-row" v-for="([price, qty], i) in asks" :key="'a' + i">
      <span class="ob-label">卖{{ asks.length - i }}</span>
      <span class="ob-price num">{{ fmt(price) }}</span>
      <span class="ob-qty num">{{ Number(qty).toLocaleString() }}</span>
      <span class="ob-bar" :style="{ width: `${(Number(qty) / maxQty) * 100}%` }" />
    </div>
    <div class="ob-last num">
      <span class="ob-label">最新</span>
      <span class="ob-last-price" :class="changeClass(changePct)">{{ fmt(last) }}</span>
      <span class="ob-pct" :class="changeClass(changePct)">{{ fmtPct(changePct) }}</span>
    </div>
    <div class="ob-row bid-row" v-for="([price, qty], i) in bids" :key="'b' + i">
      <span class="ob-label">买{{ i + 1 }}</span>
      <span class="ob-price num">{{ fmt(price) }}</span>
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
/* 档位行与中间价行共用列宽（F-70）：标签 34px / 价格自适应 / 数量右对齐 */
.ob-row,
.ob-last {
  display: grid;
  grid-template-columns: 34px minmax(0, 1fr) auto;
  gap: 8px;
  align-items: center;
}
.ob-row {
  position: relative;
  padding: 3px 6px;
  overflow: hidden;
}
.ob-bar {
  position: absolute;
  right: 0;
  top: 1px;
  bottom: 1px;
  opacity: 0.5;
}
/* 方向色只认显式行类（不按档位数量/nth-child），1 档深度时买盘仍为买盘色 */
.ask-row .ob-bar {
  background: var(--down-soft);
}
.bid-row .ob-bar {
  background: var(--up-soft);
}
.ask-row .ob-price {
  color: var(--down);
}
.bid-row .ob-price {
  color: var(--up);
}
.ob-label {
  color: var(--text-tertiary);
}
.ob-price {
  font-weight: 600;
}
.ob-qty {
  color: var(--text-secondary);
  text-align: right;
}
.ob-last {
  padding: 6px;
  margin: 2px 0;
  font-size: 16px;
  font-weight: 600;
  background: var(--bg-surface-2);
  border-radius: var(--radius-md);
}
.ob-last-price {
  text-align: left;
}
.ob-pct {
  font-size: 12px;
  text-align: right;
  /* 价格与涨幅之间留空格（不粘连；与档位行的量列右对齐） */
  padding-left: 8px;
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
