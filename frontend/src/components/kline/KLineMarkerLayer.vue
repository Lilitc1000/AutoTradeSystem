<script setup lang="ts">
/** K 线成交标记热区层：canvas 只负责视觉，点击/hover 用透明 HTML 保证可访问与可测。
 *
 *  仅 `trade_pk` 标记生成热区——回测/换月标记不改变交互。
 */
import { ref, watch } from "vue";
import type { MarkerHotspot } from "./interaction";
import { fmt } from "../../lib/format";
import { markerLabel } from "./overlays";

const props = defineProps<{ hotspots: MarkerHotspot[] }>();
const emit = defineEmits<{ "marker-click": [marker: MarkerHotspot["marker"]] }>();

const hoverMarker = ref<MarkerHotspot | null>(null);

// 热区重建后保留仍存在的高亮；不存在则清除。
watch(
  () => props.hotspots,
  (next) => {
    if (!hoverMarker.value) return;
    hoverMarker.value = next.find((item) => item.key === hoverMarker.value?.key) ?? null;
  },
);
</script>

<template>
  <div class="marker-layer">
    <button
      v-for="spot in hotspots"
      :key="spot.key"
      type="button"
      class="marker-hotspot"
      :style="{ left: `${spot.x}px`, top: `${spot.y}px` }"
      :data-testid="`kline-trade-marker-${spot.marker.trade_pk}`"
      :aria-label="`成交标记 ${spot.marker.label ?? markerLabel(spot.marker)}${spot.marker.count && spot.marker.count > 1 ? ` ${spot.marker.count} 笔` : ''} ${spot.marker.contract ?? ''} @${fmt(spot.marker.price)}`"
      @mouseenter="hoverMarker = spot"
      @mouseleave="hoverMarker = null"
      @click="emit('marker-click', spot.marker)"
    />
    <div
      v-if="hoverMarker"
      class="marker-tip"
      :style="{ left: `${hoverMarker.x}px`, top: `${hoverMarker.y - 8}px` }"
    >
      <div class="marker-tip-title">
        {{ hoverMarker.marker.label ?? markerLabel(hoverMarker.marker) }}
        <span class="num">{{ hoverMarker.marker.contract }}</span>
      </div>
      <div class="marker-tip-line num">
        @ {{ fmt(hoverMarker.marker.price) }}
        <template v-if="hoverMarker.marker.pnl !== null && hoverMarker.marker.pnl !== undefined">
          · 盈亏 {{ fmt(hoverMarker.marker.pnl) }}
        </template>
      </div>
      <div v-if="hoverMarker.marker.reason" class="marker-tip-reason">
        {{ hoverMarker.marker.reason }}
      </div>
    </div>
  </div>
</template>

<style scoped>
.marker-layer {
  position: absolute;
  inset: 0;
  /* 高于 klinecharts 内部图层（库内最高 z-index=20）：成交标记热区必须能接收点击
     （抽屉内叠加保护线时，低 z-index 会被图表内部层拦截）。 */
  z-index: 30;
  pointer-events: none;
}
.marker-hotspot {
  position: absolute;
  width: 20px;
  height: 20px;
  padding: 0;
  transform: translate(-50%, -50%);
  border: none;
  border-radius: 50%;
  background: transparent;
  cursor: pointer;
  pointer-events: auto;
}
.marker-hotspot:focus-visible {
  outline: 1px solid var(--accent);
  outline-offset: 2px;
}
.marker-tip {
  position: absolute;
  transform: translate(-50%, -100%);
  padding: 6px 8px;
  border: 1px solid var(--border, #2a2d34);
  border-radius: var(--radius-md, 6px);
  background: var(--bg-surface-2, #1a2029);
  color: var(--text-primary, #c8cdd5);
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.35);
  font-size: 11px;
  line-height: 1.5;
  white-space: nowrap;
  pointer-events: none;
  z-index: 3;
}
.marker-tip-title {
  font-weight: 600;
}
.marker-tip-line {
  color: var(--text-secondary, #aab2bf);
}
.marker-tip-reason {
  color: var(--text-tertiary, #8a8f99);
}
</style>
