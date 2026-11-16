<script setup lang="ts">
/** 迷你走势（行情列表预览）：当日分时 sparkline。
 *
 * x 定位优先用「交易分钟」坐标（传入 ts/symbol/dayStart 时）——
 * 交易日只走到一半（如夜盘刚结束）时曲线只画左侧一段，与详情分时图一致；
 * 未传时间信息时退化为均匀分布（日线 closes 预览）。
 */
import { computed } from "vue";
import { sessionLayout, toTradingMinute } from "../lib/trading_sessions";

const props = defineProps<{
  values: number[];
  width?: number;
  height?: number;
  /** 与 values 一一对应的时间戳（ISO）——传入后按交易分钟定位。 */
  ts?: string[];
  symbol?: string;
  /** 所属交易日 0 点（epoch ms，后端 day_start） */
  dayStart?: number | null;
  /** 涨跌方向（true 涨/null 未知）——与列表价格涨跌幅同源，避免"价红走势绿" */
  up?: boolean | null;
}>();

const W = computed(() => props.width ?? 120);
const HGT = computed(() => props.height ?? 32);

/** x 坐标（0..width）：优先交易分钟比例，否则均匀分布。 */
const xs = computed<number[] | null>(() => {
  const vals = props.values;
  if (vals.length < 2) return null;
  // 时间戳必须与数值一一对应且至少两个点；空数组/长度不符时退化均匀分布，
  // 否则 xs[i] 为 undefined，路径会渲染成 NaN。
  if (
    props.ts &&
    props.ts.length === vals.length &&
    props.ts.length > 1 &&
    props.symbol &&
    props.dayStart
  ) {
    const layout = sessionLayout(props.symbol);
    const out: number[] = [];
    for (const t of props.ts) {
      const idx = toTradingMinute(props.symbol, new Date(t).getTime());
      if (idx === null) return null; // 有点落在时段外（交易日信息不符）→ 整体退化
      out.push((idx / layout.total) * W.value);
    }
    return out;
  }
  return null;
});

const pts = computed(() => {
  const vals = props.values;
  if (vals.length < 2) return null;
  const h = HGT.value;
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const span = max - min || 1;
  const uni = xs.value;
  return vals.map((v, i) => ({
    x: uni && uni[i] !== undefined ? uni[i] : (i / (vals.length - 1)) * W.value,
    y: h - 2 - ((v - min) / span) * (h - 4),
  }));
});

const path = computed(() => {
  const p = pts.value;
  if (!p || p.length < 2) return "";
  return p
    .map((q, i) => `${i === 0 ? "M" : "L"}${q.x.toFixed(1)},${q.y.toFixed(1)}`)
    .join(" ");
});

const up = computed<boolean | null>(() => {
  if (props.up !== undefined) return props.up; // 父组件显式给出（null = 平盘，灰色）
  if (props.values.length < 2) return null;
  return props.values[props.values.length - 1] >= props.values[0];
});
</script>

<template>
  <svg
    v-if="path"
    :viewBox="`0 0 ${width ?? 120} ${height ?? 32}`"
    class="sparkline"
    role="img"
  >
    <title>当日分时走势</title>
    <path
      :d="path"
      fill="none"
      :stroke="up === null ? 'var(--text-tertiary)' : up ? 'var(--up)' : 'var(--down)'"
      stroke-width="1.5"
    />
  </svg>
  <span v-else class="text-tertiary">--</span>
</template>

<style scoped>
.sparkline {
  width: 120px;
  height: 32px;
}
</style>
