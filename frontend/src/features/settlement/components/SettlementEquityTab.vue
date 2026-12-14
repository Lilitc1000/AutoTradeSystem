<script setup lang="ts">
/** 结算权益 Tab：日期范围 + 13 项指标 + 按日权益曲线。
 *
 *  - 指标/曲线全部由后端计算，前端只展示 + hover 公式，缺失显示 `--`；
 *  - 图表颜色读取主题 CSS 变量，亮/暗切换与 Tab 切回时重绘；
 *  - 无账号时不发请求（由页面控制加载），这里只渲染空态。
 */
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import * as echarts from "echarts";
import {
  NAlert,
  NButton,
  NCard,
  NDatePicker,
  NEmpty,
  NSelect,
  NSpace,
  NSpin,
  NTooltip,
} from "naive-ui";
import type { SettlementEquityCurve } from "../../../api/settlements";
import {
  SETTLEMENT_METRICS,
  formatSettlementMetric,
  settlementMetricClass,
  type SettlementMetricKey,
} from "../../../lib/settlementMetrics";
import { useThemeStore } from "../../../stores/theme";

const props = defineProps<{
  /** 当前是否处于该 Tab：切回时按新尺寸重绘。 */
  active: boolean;
  curve: SettlementEquityCurve | null;
  loading: boolean;
  error: string | null;
  noAccount: boolean;
  viewingOther: boolean;
  rangePreset: string;
  customRange: [number, number] | null;
}>();

const emit = defineEmits<{
  "update:rangePreset": [value: string];
  "update:customRange": [value: [number, number] | null];
  "range-change": [];
}>();

const theme = useThemeStore();
const equityDom = ref<HTMLDivElement | null>(null);
let equityChart: echarts.ECharts | null = null;

const rangeOptions = [
  { label: "近 1 月", value: "1m" },
  { label: "近 3 月", value: "3m" },
  { label: "近 1 年", value: "1y" },
  { label: "全部", value: "all" },
  { label: "自定义", value: "custom" },
];

const metricValue = (key: SettlementMetricKey): string | number | null =>
  props.curve?.metrics[key] ?? null;

function metricLabel(key: SettlementMetricKey): string {
  return SETTLEMENT_METRICS.find((item) => item.key === key)?.label ?? key;
}

function metricFormula(key: SettlementMetricKey): string {
  return SETTLEMENT_METRICS.find((item) => item.key === key)?.formula ?? "";
}

function metricText(key: SettlementMetricKey): string {
  return formatSettlementMetric(key, metricValue(key));
}

/** 读取主题 CSS 变量（styles/theme.css 是唯一颜色真相源；拿不到时用暗色兜底）。 */
function _cssVar(name: string, fallback: string): string {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value || fallback;
}

/** 坐标轴/网格/线/提示框颜色全部来自主题变量，亮暗切换时随 data-theme 重绘（V24）。 */
function _equityColors() {
  return {
    axis: _cssVar("--text-tertiary", "#8a8f99"),
    border: _cssVar("--border", "#232a35"),
    line: _cssVar("--accent", "#4c9aff"),
    area: _cssVar("--accent-soft", "rgba(76,154,255,0.12)"),
    tooltipBg: _cssVar("--bg-surface-2", "#1d2430"),
    tooltipBorder: _cssVar("--border", "#2a3441"),
    tooltipText: _cssVar("--text-primary", "#e8ebf0"),
  };
}

function drawEquity() {
  const points = props.curve?.points ?? [];
  if (!equityDom.value || points.length === 0) return;
  if (!equityChart || equityChart.getDom() !== equityDom.value) {
    equityChart?.dispose();
    equityChart = echarts.init(equityDom.value);
  }
  const colors = _equityColors();
  equityChart.setOption(
    {
      backgroundColor: "transparent",
      grid: { left: 68, right: 18, top: 20, bottom: 30 },
      tooltip: {
        trigger: "axis",
        backgroundColor: colors.tooltipBg,
        borderColor: colors.tooltipBorder,
        textStyle: { color: colors.tooltipText, fontSize: 11 },
        axisPointer: { lineStyle: { color: colors.axis } },
        valueFormatter: (value: unknown) =>
          Number(value).toLocaleString("zh-CN", { maximumFractionDigits: 2 }),
      },
      xAxis: {
        type: "category",
        data: points.map((p) => p.date),
        axisLabel: {
          color: colors.axis,
          fontSize: 10,
          formatter: (value: string) => value.slice(5),
        },
        axisLine: { lineStyle: { color: colors.border } },
      },
      yAxis: {
        type: "value",
        scale: true,
        axisLabel: { color: colors.axis, fontSize: 10 },
        splitLine: { lineStyle: { color: colors.border, type: "dashed" } },
      },
      series: [
        {
          name: "权益",
          type: "line",
          showSymbol: false,
          data: points.map((p) => Number(p.equity)),
          lineStyle: { width: 1.5, color: colors.line },
          areaStyle: { color: colors.area },
        },
      ],
    },
    true,
  );
  equityChart.resize();
}

function onPresetChange(value: string): void {
  emit("update:rangePreset", value);
  emit("range-change");
}

function onCustomRangeChange(value: number | [number, number] | null): void {
  emit("update:customRange", Array.isArray(value) ? value : null);
  emit("range-change");
}

function resizeEquity() {
  equityChart?.resize();
}

// 数据变化后重绘（曲线只在加载成功后替换）。
watch(
  () => props.curve,
  async () => {
    await nextTick();
    drawEquity();
  },
);
// 亮/暗主题切换：读取新 CSS 变量后整体重绘（V24）。
watch(
  () => theme.mode,
  async () => {
    await nextTick();
    drawEquity();
  },
);
// tab 切换回来时图表容器刚从隐藏恢复，按新尺寸重绘，避免 0 宽/旧尺寸。
watch(
  () => props.active,
  async (active) => {
    if (!active) return;
    await nextTick();
    drawEquity();
  },
);

onMounted(() => {
  window.addEventListener("resize", resizeEquity);
  void nextTick(drawEquity);
});
onBeforeUnmount(() => {
  window.removeEventListener("resize", resizeEquity);
  equityChart?.dispose();
  equityChart = null;
});
</script>

<template>
  <n-card class="equity-card">
    <div v-if="noAccount" class="empty-block" data-testid="settlements-equity-no-account">
      <n-empty :description="viewingOther ? '该用户暂无交易账号' : '未激活交易账号，无法查看权益曲线'">
        <template #extra>
          <n-button
            v-if="!viewingOther"
            size="small"
            type="primary"
            tertiary
            @click="$router.push('/accounts')"
          >
            前往交易账号页
          </n-button>
        </template>
      </n-empty>
    </div>
    <template v-else>
      <n-alert v-if="error" type="error" :bordered="false" class="page-alert" data-testid="settlements-equity-error">
        <div class="alert-row">
          <span>{{ error }}</span>
          <n-button size="tiny" tertiary @click="emit('range-change')">重试</n-button>
        </div>
      </n-alert>
      <n-alert
        v-if="curve?.missing.insufficient_points"
        type="info"
        :bordered="false"
        class="page-alert"
        data-testid="settlements-insufficient"
      >
        有效权益点不足 2 天，收益/回撤/夏普等曲线类指标暂不可用。
      </n-alert>
      <n-alert
        v-if="(curve?.missing.days_without_equity ?? 0) > 0"
        type="warning"
        :bordered="false"
        class="page-alert"
        data-testid="settlements-missing-days"
      >
        区间内有 {{ curve?.missing.days_without_equity }} 天缺少结算权益（未插值，仅参与缺失统计）。
      </n-alert>

      <div class="range-bar">
        <span class="section-label">日期范围</span>
        <n-space :size="8" align="center">
          <n-select
            :value="rangePreset"
            :options="rangeOptions"
            size="small"
            style="width: 112px"
            data-testid="settlements-range"
            @update:value="onPresetChange"
          />
          <n-date-picker
            v-if="rangePreset === 'custom'"
            :value="customRange"
            type="daterange"
            size="small"
            clearable
            start-placeholder="开始日期"
            end-placeholder="结束日期"
            style="width: 250px"
            @update:value="onCustomRangeChange"
          />
        </n-space>
      </div>

      <n-spin :show="loading">
        <div class="metrics" data-testid="settlements-metrics">
          <n-tooltip v-for="metric in SETTLEMENT_METRICS" :key="metric.key" placement="top" :delay="200">
            <template #trigger>
              <div class="metric" :data-testid="`settlement-metric-${metric.key}`">
                <div class="metric-label">{{ metricLabel(metric.key) }}</div>
                <div class="metric-value num" :class="settlementMetricClass(metric.key, metricValue(metric.key))">
                  {{ metricText(metric.key) }}
                </div>
              </div>
            </template>
            <div class="metric-formula">{{ metricFormula(metric.key) }}</div>
          </n-tooltip>
        </div>

        <div class="chart-head">
          <span class="section-label">按日权益曲线</span>
          <span class="chart-note">
            仅使用结算单中的客户权益 · 缺失日不插值 · 指标基于结算单计算
            <template v-if="curve?.range.start && curve?.range.end">
              · 曲线范围 {{ curve.range.start }} ~ {{ curve.range.end }}
            </template>
          </span>
        </div>
        <div v-if="(curve?.points.length ?? 0) > 0" ref="equityDom" class="equity-dom" data-testid="settlements-equity-chart" />
        <n-empty
          v-else
          class="chart-empty"
          description="暂无按日权益数据（需要导入包含「客户权益」的结算单）"
          data-testid="settlements-equity-empty"
        />
      </n-spin>
    </template>
  </n-card>
</template>

<style scoped>
.equity-card {
  min-height: 540px;
}
.page-alert {
  margin-bottom: 10px;
}
.alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.range-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin: 4px 0 8px;
}
.metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
  margin: 8px 0 14px;
}
.metric {
  padding: 9px 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  min-width: 0;
  cursor: default;
}
.metric:hover {
  border-color: var(--border-strong);
  background: var(--bg-hover);
}
.metric-label {
  font-size: 11px;
  color: var(--text-tertiary);
}
.metric-value {
  margin-top: 4px;
  font-size: 20px;
  font-weight: 600;
  white-space: nowrap;
}
.metric-formula {
  max-width: 320px;
  white-space: pre-line;
  line-height: 1.5;
  font-size: 12px;
}
.chart-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.section-label {
  display: block;
  margin: 12px 0 8px;
  font-size: 12px;
  color: var(--text-secondary);
}
.chart-note {
  font-size: 11px;
  color: var(--text-tertiary);
}
.equity-dom {
  width: 100%;
  height: 260px;
}
.chart-empty {
  padding: 28px 0;
}
.empty-block {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 360px;
  padding: 24px 0;
}
.num {
  font-variant-numeric: tabular-nums;
}
@media (max-width: 1100px) {
  .metrics {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 760px) {
  .metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
