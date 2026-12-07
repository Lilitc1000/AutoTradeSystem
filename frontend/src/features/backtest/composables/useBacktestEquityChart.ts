/** 回测权益曲线 ECharts 生命周期（F5-B1，从 BacktestView 抽出）。
 *
 *  关键约束（R4）：
 *  - 坐标轴/网格/线/提示框颜色全部读主题 CSS 变量，亮暗切换随 `data-theme` 重绘；
 *  - 数据替换后重绘；resize 监听与 dispose 必须随组件卸载清理，避免泄漏/复用旧实例。
 */

import { nextTick, onBeforeUnmount, onMounted, ref, watch, type Ref } from "vue";
import * as echarts from "echarts";
import type { EquityPoint } from "../../../api/backtest";
import { useThemeStore } from "../../../stores/theme";

/** 读取主题 CSS 变量（styles/theme.css 是唯一颜色真相源；拿不到时用暗色兜底）。 */
function _cssVar(name: string, fallback: string): string {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value || fallback;
}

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

export function useBacktestEquityChart(equity: Ref<EquityPoint[]>) {
  const dom = ref<HTMLDivElement | null>(null);
  const theme = useThemeStore();
  let chart: echarts.ECharts | null = null;

  function draw() {
    if (!dom.value) return;
    if (!chart || chart.getDom() !== dom.value) {
      chart?.dispose();
      chart = echarts.init(dom.value);
    }
    const colors = _equityColors();
    const points = equity.value.map((p) => [new Date(p.ts).getTime(), Number(p.equity)]);
    chart.setOption(
      {
        backgroundColor: "transparent",
        grid: { left: 64, right: 18, top: 20, bottom: 30 },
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
          type: "time",
          axisLabel: { color: colors.axis, fontSize: 10 },
          axisLine: { lineStyle: { color: colors.border } },
          splitLine: { show: false },
        },
        yAxis: {
          type: "value",
          scale: true,
          axisLabel: { color: colors.axis, fontSize: 10 },
          splitLine: { lineStyle: { color: colors.border, type: "dashed" } },
        },
        series: [
          {
            type: "line",
            showSymbol: false,
            data: points,
            lineStyle: { width: 1.5, color: colors.line },
            areaStyle: { color: colors.area },
          },
        ],
      },
      true,
    );
    chart.resize();
  }

  function resize() {
    chart?.resize();
  }

  // 数据替换/轮询刷新后重绘；空态由调用方 v-if 控制，DOM 不在时直接跳过。
  watch(equity, async () => {
    await nextTick();
    draw();
  });

  // 亮/暗主题切换：读取新 CSS 变量后整体重绘（V24；ECharts 不会自动响应变量变化）。
  watch(
    () => theme.mode,
    async () => {
      await nextTick();
      draw();
    },
  );

  onMounted(async () => {
    window.addEventListener("resize", resize);
    await nextTick();
    draw();
  });

  onBeforeUnmount(() => {
    window.removeEventListener("resize", resize);
    chart?.dispose();
    chart = null;
  });

  return { dom, draw, resize };
}
