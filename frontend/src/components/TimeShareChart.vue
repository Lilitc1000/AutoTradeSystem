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
import { sessionRange, sessionTicks } from "../lib/trading_sessions";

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

  // 固定时段 x 轴（按品种的交易所规则，不随行情到哪显示到哪）
  const range = sessionRange(props.symbol, new Date(pts[0].ts));
  const ticks = sessionTicks(props.symbol, new Date(pts[0].ts));

  chart.setOption(
    {
      animation: false,
      grid: [
        { left: 8, right: 58, top: 10, height: "60%" },
        { left: 8, right: 58, top: "72%", height: "20%" },
      ],
      xAxis: [
        {
          type: "time",
          gridIndex: 0,
          min: range.min,
          max: range.max,
          axisLabel: {
            color: "#8a8f99",
            fontSize: 10,
            customValues: ticks,
            formatter: (v: number) => {
              const d = new Date(v);
              return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
            },
          },
          axisLine: { lineStyle: { color: "#232a35" } },
          splitLine: { show: false },
        },
        {
          type: "time",
          gridIndex: 1,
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
          data: pts.map((p) => [p.ts, p.price]),
          markLine: {
            silent: true,
            symbol: "none",
            label: { color: "#8a8f99", fontSize: 10, position: "insideEndTop" },
            data:
              props.prevClose !== null
                ? [
                    {
                      yAxis: props.prevClose,
                      lineStyle: { color: "#8a8f99", type: "dashed", width: 1 },
                      label: { formatter: `昨收 ${fmt(props.prevClose)}` },
                    },
                  ]
                : [],
          },
        },
        {
          name: "均价",
          type: "line",
          xAxisIndex: 0,
          yAxisIndex: 0,
          showSymbol: false,
          lineStyle: { color: "#e8a13a", width: 1 },
          data: pts.filter((p) => p.avg !== null).map((p) => [p.ts, p.avg as number]),
        },
        {
          name: "成交量",
          type: "bar",
          xAxisIndex: 1,
          yAxisIndex: 1,
          data: pts.map((p) => ({
            value: [p.ts, p.volume ?? 0],
            itemStyle: { color: "#3d6a99" },
          })),
          barWidth: 2,
        },
      ],
      tooltip: {
        trigger: "axis",
        backgroundColor: "#1a2029",
        borderColor: "#2a3441",
        textStyle: { color: "#c8cdd5", fontSize: 11 },
        axisPointer: { type: "cross", label: { backgroundColor: "#2a3441" } },
        valueFormatter: (v: number | string) => (typeof v === "number" ? fmt(v) : String(v)),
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
