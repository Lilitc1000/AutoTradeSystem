<script setup lang="ts">
/** 分时图（P1）：自绘 SVG——价格线 + 均价线 + 昨收基准线 + 时间轴。
 *  klinecharts 不原生支持分时；数据为实时 tick 序列（订阅起积累）。
 */
import { computed } from "vue";
import { fmt } from "../lib/order";

export interface TickPoint {
  ts: number; // epoch ms
  price: number;
  avg: number | null;
}

const props = defineProps<{
  points: TickPoint[];
  prevClose: number | null;
  height?: number;
}>();

const W = 680;
const M = { top: 10, right: 58, bottom: 22, left: 8 };

const innerW = computed(() => W - M.left - M.right);
const innerH = computed(() => (props.height ?? 220) - M.top - M.bottom);

const priceRange = computed(() => {
  const prices = props.points.map((p) => p.price);
  if (props.prevClose !== null) prices.push(props.prevClose);
  const avgs = props.points.map((p) => p.avg).filter((a): a is number => a !== null);
  prices.push(...avgs);
  if (prices.length === 0) return { min: 0, max: 1 };
  const min = Math.min(...prices);
  const max = Math.max(...prices);
  const pad = (max - min) * 0.06 || max * 0.002 || 1;
  return { min: min - pad, max: max + pad };
});

const xOf = computed(() => {
  const pts = props.points;
  if (pts.length < 2) return (_: number) => M.left;
  const t0 = pts[0].ts;
  const t1 = pts[pts.length - 1].ts;
  const span = t1 - t0 || 1;
  return (ts: number) => M.left + ((ts - t0) / span) * innerW.value;
});

const yOf = computed(() => {
  const { min, max } = priceRange.value;
  const span = max - min || 1;
  return (price: number) => M.top + (1 - (price - min) / span) * innerH.value;
});

const pricePath = computed(() =>
  props.points.map((p, i) => `${i === 0 ? "M" : "L"}${xOf.value(p.ts).toFixed(1)},${yOf.value(p.price).toFixed(1)}`).join(" "),
);

const avgPath = computed(() => {
  const pts = props.points.filter((p) => p.avg !== null);
  if (pts.length === 0) return "";
  return pts
    .map((p, i) => `${i === 0 ? "M" : "L"}${xOf.value(p.ts).toFixed(1)},${yOf.value(p.avg as number).toFixed(1)}`)
    .join(" ");
});

const prevCloseY = computed(() => (props.prevClose === null ? null : yOf.value(props.prevClose)));

/** 时间轴刻度（期货交易时段）。 */
const timeTicks = computed(() => {
  const pts = props.points;
  if (pts.length < 2) return [] as { x: number; label: string }[];
  const t0 = pts[0].ts;
  const t1 = pts[pts.length - 1].ts;
  const marks = ["09:30", "10:30", "11:30", "14:00", "15:00"];
  const out: { x: number; label: string }[] = [];
  const day0 = new Date(t0);
  for (const mark of marks) {
    const [hh, mm] = mark.split(":").map(Number);
    const t = new Date(day0.getFullYear(), day0.getMonth(), day0.getDate(), hh, mm).getTime();
    if (t < t0 || t > t1) continue;
    out.push({ x: M.left + ((t - t0) / (t1 - t0 || 1)) * innerW.value, label: mark });
  }
  return out;
});

const yTicks = computed(() => {
  const { min, max } = priceRange.value;
  return [max, (max + min) / 2, min].map((p) => ({ y: yOf.value(p), label: fmt(p) }));
});

const lastPrice = computed(() => (props.points.length > 0 ? props.points[props.points.length - 1].price : null));
const changePct = computed(() => {
  if (lastPrice.value === null || props.prevClose === null || props.prevClose === 0) return null;
  return ((lastPrice.value - props.prevClose) / props.prevClose) * 100;
});
</script>

<template>
  <div class="ts-wrap">
    <svg :viewBox="`0 0 ${W} ${height ?? 220}`" class="ts-svg" role="img">
      <title>分时走势图</title>
      <!-- 昨收基准线 -->
      <line
        v-if="prevCloseY !== null"
        :x1="M.left" :y1="prevCloseY" :x2="W - M.right" :y2="prevCloseY"
        stroke="#8a8f99" stroke-width="1" stroke-dasharray="5 4"
      />
      <!-- 横向网格 -->
      <line v-for="t in yTicks" :key="t.label" :x1="M.left" :y1="t.y" :x2="W - M.right" :y2="t.y" stroke="#232a35" stroke-width="0.5" />
      <!-- 价格线 -->
      <path v-if="pricePath" :d="pricePath" fill="none" stroke="#4d9fff" stroke-width="1.5" />
      <!-- 均价线 -->
      <path v-if="avgPath" :d="avgPath" fill="none" stroke="#e8a13a" stroke-width="1" stroke-dasharray="4 3" />
      <!-- 最新价点 -->
      <circle
        v-if="lastPrice !== null && points.length > 0"
        :cx="xOf(points[points.length - 1].ts)" :cy="yOf(lastPrice)" r="3"
        :fill="changePct !== null && changePct < 0 ? 'var(--down)' : 'var(--up)'"
      />
      <!-- 纵轴价格 -->
      <text v-for="t in yTicks" :key="'y' + t.label" :x="W - M.right + 6" :y="t.y + 4" fill="#8a8f99" font-size="11" class="num">{{ t.label }}</text>
      <!-- 横轴时间 -->
      <line :x1="M.left" :y1="(height ?? 220) - M.bottom" :x2="W - M.right" :y2="(height ?? 220) - M.bottom" stroke="#232a35" stroke-width="0.5" />
      <text v-for="t in timeTicks" :key="t.label" :x="t.x" :y="(height ?? 220) - 6" fill="#8a8f99" font-size="11" text-anchor="middle">{{ t.label }}</text>
    </svg>
    <div v-if="points.length === 0" class="ts-empty text-tertiary">
      分时数据自行情订阅起实时积累（CTP 盘中自动填充）
    </div>
  </div>
</template>

<style scoped>
.ts-wrap {
  position: relative;
}
.ts-svg {
  width: 100%;
  display: block;
}
.ts-empty {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 12px;
  background: var(--bg-surface);
}
</style>
