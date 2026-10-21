<script setup lang="ts">
/** 迷你走势（行情列表预览）：日线收盘价 sparkline。 */
import { computed } from "vue";

const props = defineProps<{
  values: number[];
  width?: number;
  height?: number;
}>();

const path = computed(() => {
  const values = props.values;
  if (values.length < 2) return "";
  const w = props.width ?? 120;
  const h = props.height ?? 32;
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  return values
    .map((v, i) => {
      const x = (i / (values.length - 1)) * w;
      const y = h - 2 - ((v - min) / span) * (h - 4);
      return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
});

const up = computed(() => props.values.length >= 2 && props.values[props.values.length - 1] >= props.values[0]);
</script>

<template>
  <svg v-if="path" :viewBox="`0 0 ${width ?? 120} ${height ?? 32}`" class="sparkline" role="img">
    <title>近期走势</title>
    <path :d="path" fill="none" :stroke="up ? 'var(--up)' : 'var(--down)'" stroke-width="1.5" />
  </svg>
  <span v-else class="text-tertiary">--</span>
</template>

<style scoped>
.sparkline {
  width: 120px;
  height: 32px;
}
</style>
