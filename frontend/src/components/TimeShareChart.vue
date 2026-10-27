<script setup lang="ts">
/** 分时图（ECharts 版）：当日价格线 + 均价线 + 昨收基准线 + 成交量副图。

主流分时图规范（文华/通达信）：
- 价格线（红涨绿跌，内盘期货惯例）+ 均价线（黄）；
- 昨收基准虚线 + 涨跌背景色带；
- 下方成交量柱；
- 十字准线 tooltip（时间/价格/均价/成交量）。

数据：实时 tick 序列（TQSDK 推送，只含当日）+ 回退当日 5m。
 */
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import * as echarts from "echarts";
import { fmt } from "../lib/order";
import {
  fmtClock,
  sessionLayout,
  toTradingMinute,
} from "../lib/trading_sessions";

export interface TickPoint {
  ts: number; // epoch ms
  price: number;
  avg: number | null;
  volume?: number;
}

const props = defineProps<{
  points: TickPoint[];
  prevClose: number | null;
  height?: number;
  symbol: string;
  /** 所属交易日 0 点（epoch ms）——父组件回溯往日时必须传实际数据所属交易日；缺省按当前时刻推算。 */
  dayStart?: number;
}>();

const dom = ref<HTMLDivElement | null>(null);
let chart: echarts.ECharts | null = null;

const UP = "#f0304a";
const DOWN = "#0bab77";

function _render() {
  if (!chart) return;
  const pts = props.points;
  if (pts.length === 0) {
    chart.clear();
    return;
  }
  // 数据从无到有时 dom 刚从 v-show 隐藏切换出来——先 resize 再渲染，
  // 否则 canvas 尺寸停在隐藏时的 0（表现为只占一部分）。
  chart.resize();
  const prices = pts.map((p) => p.price);
  if (props.prevClose !== null) prices.push(props.prevClose);
  const min = Math.min(...prices);
  const max = Math.max(...prices);
  const pad = (max - min) * 0.08 || max * 0.003 || 1;

  const last = pts[pts.length - 1].price;
  const up = props.prevClose !== null && last >= props.prevClose;
  const lineColor = up ? UP : DOWN;

  // x 轴用「交易分钟」坐标：各时段首尾相接（休盘被压缩 → 曲线自动连接、不留缺口），
  // 间距按**实际交易时长**比例——夜盘到次日 09:00 不再按真实 12 小时拉长，
  // 只有夜盘开到 02:30 的品种（au/ag/sc）夜盘段才显得长。
  const layout = sessionLayout(props.symbol);
  /** 交易分钟 → 时钟（HH:MM）：在所属交易时段内线性还原。 */
  const clockAt = (idx: number): string => {
    for (const s of layout.spans) {
      if (idx >= s.fromIdx && idx <= s.toIdx) return fmtClock(s.startClock + (idx - s.fromIdx));
    }
    return "";
  };
  // dayStart = 交易日 0 点（midnight）——父组件回溯往日时必须传实际数据所属的交易日
  const mapped = pts
    .map((p) => ({ p, x: toTradingMinute(props.symbol, p.ts) }))
    .filter((e) => e.x !== null)
    .sort((a, b) => (a.x as number) - (b.x as number));
  if (mapped.length === 0) {
    chart.clear();
    return;
  }

  chart.setOption(
    {
      animation: false,
      grid: [
        { left: 8, right: 58, top: 10, height: "60%" },
        { left: 8, right: 58, top: "72%", height: "20%" },
      ],
      xAxis: [
        {
          type: "value",
          gridIndex: 0,
          min: 0,
          max: layout.total,
          axisLabel: {
            color: "#8a8f99",
            fontSize: 10,
            customValues: layout.ticks.map((t) => t.idx),
            formatter: (v: number) => {
              const t = layout.ticks.find((x) => Math.abs(x.idx - v) < 1e-6);
              return t ? t.label : "";
            },
          },
          axisLine: { lineStyle: { color: "#232a35" } },
          splitLine: { show: false },
        },
        {
          type: "value",
          gridIndex: 1,
          min: 0,
          max: layout.total,
          axisLabel: { show: false },
          axisLine: { lineStyle: { color: "#232a35" } },
          splitLine: { show: false },
        },
      ],
      yAxis: [
        {
          type: "value",
          gridIndex: 0,
          min: min - pad,
          max: max + pad,
          axisLabel: { color: "#8a8f99", fontSize: 10, formatter: (v: number) => fmt(v) },
          splitLine: { lineStyle: { color: "#232a35", type: "dashed" } },
          scale: true,
        },
        {
          type: "value",
          gridIndex: 1,
          axisLabel: { color: "#8a8f99", fontSize: 10 },
          splitLine: { show: false },
        },
      ],
      series: [
        {
          name: "价格",
          type: "line",
          xAxisIndex: 0,
          yAxisIndex: 0,
          showSymbol: false,
          smooth: 0.15,
          lineStyle: { color: lineColor, width: 1.4 },
          areaStyle: {
            color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
              { offset: 0, color: up ? "rgba(240,48,74,0.22)" : "rgba(11,171,119,0.22)" },
              { offset: 1, color: "rgba(0,0,0,0)" },
            ]),
          },
          data: mapped.map((e) => [e.x as number, e.p.price]),
        },
        {
          name: "均价",
          type: "line",
          xAxisIndex: 0,
          yAxisIndex: 0,
          showSymbol: false,
          lineStyle: { color: "#e8a13a", width: 1 },
          data: mapped
            .filter((e) => e.p.avg !== null)
            .map((e) => [e.x as number, e.p.avg as number]),
        },
        {
          name: "成交量",
          type: "bar",
          xAxisIndex: 1,
          yAxisIndex: 1,
          data: mapped.map((e) => ({
            value: [e.x as number, e.p.volume ?? 0],
            itemStyle: { color: "#3d6a99" },
          })),
          barWidth: 2,
        },
        {
          // 均量线：当日开盘至当前的**累计平均每分钟成交量**（SUM(VOL,0)/根数，
          // 与均价线 VWAP 口径对偶，通达信"日内均量"口径）
          name: "均量",
          type: "line",
          xAxisIndex: 1,
          yAxisIndex: 1,
          showSymbol: false,
          lineStyle: { color: "#e8a13a", width: 1 },
          data: (() => {
            let cum = 0;
            return mapped.map((e, i) => {
              cum += e.p.volume ?? 0;
              return [e.x as number, cum / (i + 1)];
            });
          })(),
        },
      ],
      tooltip: {
        trigger: "axis",
        backgroundColor: "#1a2029",
        borderColor: "#2a3441",
        textStyle: { color: "#c8cdd5", fontSize: 11 },
        axisPointer: { type: "cross", label: { backgroundColor: "#2a3441" } },
        // x 现在是"交易分钟"，需还原成时钟显示
        formatter: (params: unknown) => {
          const arr = Array.isArray(params) ? params : [params];
          const first = arr[0] as { value: [number, number] } | undefined;
          if (!first) return "";
          const lines = arr
            .map((p) => {
              const q = p as { seriesName: string; value: [number, number] };
              return `${q.seriesName} ${fmt(q.value[1])}`;
            })
            .join("<br/>");
          return `${clockAt(first.value[0])}<br/>${lines}`;
        },
      },
    },
    { replaceMerge: ["series"] },
  );
}

function _onResize() {
  chart?.resize();
}

onMounted(() => {
  if (!dom.value) return;
  chart = echarts.init(dom.value, undefined, { renderer: "canvas" });
  _render();
  window.addEventListener("resize", _onResize);
});
onBeforeUnmount(() => {
  window.removeEventListener("resize", _onResize);
  chart?.dispose();
  chart = null;
});

// 渲染节流：tick 推送高频（约 2 次/秒），全量 setOption 会拖累交互——
// 500ms 批量渲染一次（人眼无感，交互流畅度显著提升）。
let _renderTimer: number | null = null;
function _renderThrottled() {
  if (_renderTimer !== null) return;
  _renderTimer = window.setTimeout(() => {
    _renderTimer = null;
    _render();
  }, 500);
}
watch(() => props.points, _renderThrottled, { deep: false });
watch(() => props.prevClose, _renderThrottled);
</script>

<template>
  <div class="ts-wrap">
    <div v-if="points.length === 0" class="ts-empty text-tertiary">当日分时数据暂缺（非交易时段或数据尚未导入）</div>
    <div v-show="points.length > 0" ref="dom" class="ts-dom" />
  </div>
</template>

<style scoped>
.ts-wrap {
  width: 100%;
}
.ts-dom {
  width: 100%;
  /* 与 K 线图同高（460px）——此前 260px 导致卡片下方大片留白 */
  height: 460px;
}
.ts-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 260px;
  font-size: 13px;
}
</style>
