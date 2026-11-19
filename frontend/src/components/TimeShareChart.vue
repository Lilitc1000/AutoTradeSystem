<script setup lang="ts">
/** 分时图（ECharts 版）：当日价格线 + 均价线 + 昨收基准线 + 成交量副图。

主流分时图规范（文华/通达信）：
- 价格线（红涨绿跌，内盘期货惯例）+ 均价线（黄）；
- 昨收基准虚线 + 涨跌背景色带；
- 下方成交量柱；
- 十字准线 tooltip（时间/价格/均价/成交量）。

数据：父组件用 lib/intraday.ts 拼好的序列——历史 1m bars 填充到订阅前 +
实时 tick 接续（F-72）；无 tick 时回退最近交易日 bars。坐标轴/网格/提示框颜色
随 `data-theme` 重绘（F-43）。
 */
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import * as echarts from "echarts";
import { fmt, trendTone } from "../lib/order";
import { dedupeTooltipSeries } from "../lib/timeshare_tooltip";
import { useThemeStore } from "../stores/theme";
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
  /** 历史 1m bars 贡献点数（F-72 左侧填充是否生效，E2E 断言用）。 */
  barsPoints?: number;
  /** 实时 tick 贡献点数。 */
  tickPoints?: number;
}>();

const dom = ref<HTMLDivElement | null>(null);
let chart: echarts.ECharts | null = null;
/** 监听容器尺寸：v-show 从隐藏切回可见时 canvas 会停在 0×0，靠这里补 resize。 */
let _resizeObserver: ResizeObserver | null = null;
// 主题是全局展示状态（非业务数据）：切换时重绘坐标轴/网格/提示框颜色（F-43）
const theme = useThemeStore();

const UP = "#f0304a";
const DOWN = "#0bab77";
/** 平盘/昨收缺失：灰线灰面积，不得套用红涨绿跌（F-44）。 */
const FLAT = "#8a8f99";

/** 网格布局（按百分比，适配 flex 撑满后的任意画布高度）：主图 8%–62%，成交量副图 68%–100%。
 *  主图底 62% 与副图顶 68% 之间留 6% 给主图 x 轴刻度（460px ≈ 28px，高于 label 10px+margin 8px）；
 *  副图底到 100%，不再在画布底部留空（旧值 97% 在 460px 下空约 14px）。 */
const GRID = [
  { left: 8, right: 58, top: "8%", height: "54%" },
  { left: 8, right: 58, top: "68%", height: "32%" },
];

/** 读取主题 CSS 变量（styles/theme.css 是唯一颜色真相源；getComputedStyle 拿不到时用暗色兜底）。 */
function _cssVar(name: string, fallback: string): string {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value || fallback;
}

function _colors() {
  return {
    axis: _cssVar("--text-tertiary", "#8a8f99"),
    grid: _cssVar("--border", "#232a35"),
    tooltipBg: _cssVar("--bg-surface-2", "#1a2029"),
    tooltipBorder: _cssVar("--border", "#2a3441"),
    tooltipText: _cssVar("--text-primary", "#c8cdd5"),
    pointerBg: _cssVar("--text-tertiary", "#6b7484"),
    pointerText: _cssVar("--bg-surface", "#161b24"),
  };
}

/** 确保 chart 已绑定到 DOM：挂载时容器可能还是 v-show 隐藏/尚未布局，
 *  但 echarts.init 仍可调用；真正尺寸由 resize（ResizeObserver/显式调用）补齐。
 *  chart 为空时必须补 init，否则数据先到（watch 早于 onMounted）会直接 return 不渲染。 */
function _ensureChart(): boolean {
  if (chart) return true;
  if (!dom.value) return false;
  chart = echarts.init(dom.value, undefined, { renderer: "canvas" });
  return true;
}

/** 监听容器尺寸变化（隐藏→可见、窗口/布局变化）：只调整画布，不重建数据。 */
function _observeResize(): void {
  if (_resizeObserver || !dom.value || typeof ResizeObserver === "undefined") return;
  _resizeObserver = new ResizeObserver(() => {
    chart?.resize();
  });
  _resizeObserver.observe(dom.value);
}

function _render() {
  // 数据可能早于 onMounted 到达；chart 为空时补 init，避免只更新 dataset 不画图。
  if (!_ensureChart()) return;
  const instance = chart;
  if (!instance) return;
  const pts = props.points;
  if (pts.length === 0) {
    instance.clear();
    return;
  }
  // 数据从无到有时 dom 刚从 v-show 隐藏切换出来——先 resize 再渲染，
  // 否则 canvas 尺寸停在隐藏时的 0（表现为只占一部分）。
  instance.resize();
  const colors = _colors();
  const prices = pts.map((p) => p.price);
  if (props.prevClose !== null) prices.push(props.prevClose);
  const min = Math.min(...prices);
  const max = Math.max(...prices);
  const pad = (max - min) * 0.08 || max * 0.003 || 1;

  const last = pts[pts.length - 1].price;
  const tone = trendTone(last, props.prevClose);
  const lineColor = tone === "up" ? UP : tone === "down" ? DOWN : FLAT;
  // 平盘/昨收缺失 → 灰色面积，不能用红/绿暗示方向。
  const areaBase =
    tone === "up" ? "rgba(240,48,74,0.22)" : tone === "down" ? "rgba(11,171,119,0.22)" : "rgba(138,143,153,0.18)";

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
    instance.clear();
    return;
  }

  if (dom.value) dom.value.dataset.trend = tone;
  instance.setOption(
    {
      animation: false,
      grid: [
        { ...GRID[0] },
        { ...GRID[1] },
      ],
      xAxis: [
        {
          type: "value",
          gridIndex: 0,
          min: 0,
          max: layout.total,
          axisLabel: {
            color: colors.axis,
            fontSize: 10,
            customValues: layout.ticks.map((t) => t.idx),
            formatter: (v: number) => {
              const t = layout.ticks.find((x) => Math.abs(x.idx - v) < 1e-6);
              return t ? t.label : "";
            },
          },
          axisLine: { lineStyle: { color: colors.grid } },
          splitLine: { show: false },
        },
        {
          type: "value",
          gridIndex: 1,
          min: 0,
          max: layout.total,
          axisLabel: { show: false },
          axisLine: { lineStyle: { color: colors.grid } },
          splitLine: { show: false },
        },
      ],
      yAxis: [
        {
          type: "value",
          gridIndex: 0,
          min: min - pad,
          max: max + pad,
          axisLabel: { color: colors.axis, fontSize: 10, formatter: (v: number) => fmt(v) },
          splitLine: { lineStyle: { color: colors.grid, type: "dashed" } },
          scale: true,
        },
        {
          type: "value",
          gridIndex: 1,
          axisLabel: { color: colors.axis, fontSize: 10 },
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
              { offset: 0, color: areaBase },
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
        backgroundColor: colors.tooltipBg,
        borderColor: colors.tooltipBorder,
        textStyle: { color: colors.tooltipText, fontSize: 11 },
        axisPointer: {
          type: "cross",
          label: { backgroundColor: colors.pointerBg, color: colors.pointerText },
        },
        // x 现在是"交易分钟"，需还原成时钟显示。
        // 同一分钟可能有多个 tick（同 x 同 series 多点），必须按 series 去重，
        // 否则末尾悬浮会出现多行价格/均价。
        formatter: (params: unknown) => {
          const arr = Array.isArray(params) ? params : params ? [params] : [];
          const first = arr[0] as { value?: unknown } | undefined;
          const axisX =
            Array.isArray(first?.value) && typeof first.value[0] === "number"
              ? first.value[0]
              : null;
          const picked = dedupeTooltipSeries(params, axisX);
          if (picked.length === 0) return "";
          const lines = picked
            .map((p) => `${p.name} ${fmt(p.value[1])}`)
            .join("<br/>");
          return `${clockAt(axisX ?? picked[0].value[0])}<br/>${lines}`;
        },
      },
    },
    { replaceMerge: ["series"] },
  );
}

function _onResize() {
  chart?.resize();
}

/** 数据摘要写 dataset（项目既有图表观测方式）：E2E 据此断言 F-72 左侧历史填充。 */
function _syncDataset() {
  if (!dom.value) return;
  const first = props.points[0];
  const last = props.points[props.points.length - 1];
  dom.value.dataset.points = String(props.points.length);
  dom.value.dataset.barsPoints = String(props.barsPoints ?? 0);
  dom.value.dataset.tickPoints = String(props.tickPoints ?? 0);
  dom.value.dataset.firstTs = first ? new Date(first.ts).toISOString() : "";
  dom.value.dataset.lastTs = last ? new Date(last.ts).toISOString() : "";
}

/** 渲染节流定时器：卸载时必须清理，避免对已 dispose 的实例 setOption。 */
let _renderTimer: number | null = null;

onMounted(() => {
  _ensureChart();
  _observeResize();
  _syncDataset();
  _render();
  window.addEventListener("resize", _onResize);
});
onBeforeUnmount(() => {
  window.removeEventListener("resize", _onResize);
  _resizeObserver?.disconnect();
  _resizeObserver = null;
  if (_renderTimer !== null) {
    window.clearTimeout(_renderTimer);
    _renderTimer = null;
  }
  chart?.dispose();
  chart = null;
});

// 渲染节流：tick 推送高频（约 2 次/秒），全量 setOption 会拖累交互——
// 500ms 批量渲染一次（人眼无感，交互流畅度显著提升）。
function _renderThrottled() {
  if (_renderTimer !== null) return;
  _renderTimer = window.setTimeout(() => {
    _renderTimer = null;
    _render();
  }, 500);
}

/** 已有过数据：用于区分“空→有数据”的首次渲染（必须立即渲染且先 resize）。 */
let _hasRendered = false;

watch(
  () => props.points,
  async () => {
    // 关键：v-show 从隐藏切回可见时，必须等 DOM 更新后再 init/resize；
    // 否则 echarts 拿到的仍是 display:none 时的 0×0 容器，canvas 不显示。
    await nextTick();
    _syncDataset();
    _ensureChart();
    _observeResize();
    if (props.points.length > 0) {
      // 显式 resize 先于设置 option；ResizeObserver 只作布局后续变化的兜底。
      chart?.resize();
    }
    if (props.points.length === 0 || !_hasRendered) {
      _hasRendered = props.points.length > 0;
      _render();
      return;
    }
    _renderThrottled();
  },
  { deep: false },
);
watch(() => props.prevClose, _renderThrottled);
// 亮/暗主题切换：坐标轴/网格/提示框颜色随时重绘（F-43）
watch(() => theme.mode, () => _render());
</script>

<template>
  <div class="ts-wrap">
    <div v-if="points.length === 0" class="ts-empty text-tertiary">当日分时数据暂缺（非交易时段或数据尚未导入）</div>
    <div v-show="points.length > 0" ref="dom" class="ts-dom" data-testid="timeshare-chart" />
  </div>
</template>

<style scoped>
.ts-wrap {
  /* 撑满 chart-card 的剩余内容区（chart-card 是 flex column）：父容器高度决定画布高度。 */
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  width: 100%;
}
.ts-dom {
  flex: 1;
  min-height: 0;
  width: 100%;
  height: 100%;
}
.ts-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 260px;
  font-size: 13px;
}
</style>
