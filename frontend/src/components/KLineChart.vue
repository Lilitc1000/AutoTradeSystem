<script setup lang="ts">
/** K 线图（P1/P2 修补）：klinecharts v10 封装。
 *  按用户规格：
 *  - 主图指标：多选叠加（MA/EMA/BOLL 可任意组合，也可全不选）
 *  - 副图指标：单选（MACD/KDJ/RSI），可清空
 *  - 工具条位于图表区域之外（不遮挡任何绘图区）
 *  - 移除 klinecharts 默认的成交量面板（原"中间那张图"）
 *  - 价格轴不与指标值重叠（关闭 overlay 的 lastValueMark）
 *  - K 线与副指标共用横轴（klinecharts 原生 pane）
 *
 *  v10 数据 API：setDataLoader({getBars}) 供数；resetData() 重取；
 *  symbol/period 须先于 loader 设置（否则 loader 不触发）。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { NSelect, NTag } from "naive-ui";
import { dispose as klineDispose, init, type KLineData, type Period } from "klinecharts";
import type { BarRow } from "../api/market";
import { boll, ema, fmtValue, last, macd, kdj, rsi, sma } from "../lib/indicators";

const props = defineProps<{ bars: BarRow[]; symbol: string; interval: string }>();

const OVERLAYS = ["MA", "EMA", "BOLL"] as const;
const STACKS = ["MACD", "KDJ", "RSI"] as const;
type Overlay = (typeof OVERLAYS)[number];
type Stack = (typeof STACKS)[number];

/** 主图指标：多选叠加（空数组 = 不叠加任何均线）。 */
const overlay = ref<Overlay[]>(["MA"]);
/** 副图指标：单选，可清空（null = 不显示副图）。 */
const stack = ref<Stack | null>("MACD");
const dom = ref<HTMLDivElement | null>(null);
let chart: ReturnType<typeof init> | null = null;
let dataRef: KLineData[] = [];

const UP = "#f0304a";
const DOWN = "#0bab77";

const overlayOptions = OVERLAYS.map((o) => ({ label: o, value: o }));
const stackOptions = [{ label: "无", value: "" }, ...STACKS.map((s) => ({ label: s, value: s }))];

function _periodObj(): Period {
  const key = props.interval;
  if (key === "day") return { type: "day", span: 1 };
  if (key === "4h") return { type: "hour", span: 4 };
  if (key === "60m") return { type: "hour", span: 1 };
  return { type: "minute", span: Number(key.replace("m", "")) };
}

function _data(): KLineData[] {
  return props.bars.map((b) => ({
    timestamp: new Date(b.ts).getTime(),
    open: b.open,
    high: b.high,
    low: b.low,
    close: b.close,
    volume: b.volume,
  }));
}

/** 主指标头部数值（与 klinecharts 绘制同参数，按多选顺序展开）。 */
const overlayValues = computed(() => {
  const closes = props.bars.map((b) => b.close);
  if (closes.length === 0) return [] as { label: string; value: string }[];
  const out: { label: string; value: string }[] = [];
  for (const name of overlay.value) {
    if (name === "MA") {
      for (const p of [5, 10, 20]) out.push({ label: `MA${p}`, value: fmtValue(last(sma(closes, p))) });
    } else if (name === "EMA") {
      for (const p of [5, 10, 20]) out.push({ label: `EMA${p}`, value: fmtValue(last(ema(closes, p))) });
    } else {
      const b = boll(closes);
      out.push({ label: "UP", value: fmtValue(last(b.up)) });
      out.push({ label: "MID", value: fmtValue(last(b.mid)) });
      out.push({ label: "LOW", value: fmtValue(last(b.low)) });
    }
  }
  return out;
});

/** 副指标头部数值。 */
const stackValues = computed(() => {
  const closes = props.bars.map((b) => b.close);
  const highs = props.bars.map((b) => b.high);
  const lows = props.bars.map((b) => b.low);
  if (!stack.value || closes.length === 0) return [] as { label: string; value: string }[];
  const out: { label: string; value: string }[] = [];
  if (stack.value === "MACD") {
    const m = macd(closes);
    out.push({ label: "DIF", value: fmtValue(last(m.dif)) });
    out.push({ label: "DEA", value: fmtValue(last(m.dea)) });
    out.push({ label: "柱", value: fmtValue(last(m.bar)) });
  } else if (stack.value === "KDJ") {
    const k = kdj(highs, lows, closes);
    out.push({ label: "K", value: fmtValue(last(k.k)) });
    out.push({ label: "D", value: fmtValue(last(k.d)) });
    out.push({ label: "J", value: fmtValue(last(k.j)) });
  } else {
    out.push({ label: "RSI6", value: fmtValue(last(rsi(closes, 6))) });
    out.push({ label: "RSI12", value: fmtValue(last(rsi(closes, 12))) });
    out.push({ label: "RSI24", value: fmtValue(last(rsi(closes, 24))) });
  }
  return out;
});

function _styles() {
  const axisColor = "#5a6370";
  return {
    grid: {
      show: true,
      horizontal: { color: "#232a35", style: "dashed" as const },
      vertical: { color: "#232a35", style: "dashed" as const },
    },
    candle: {
      type: "candle_solid" as const,
      bar: {
        upColor: UP,
        downColor: DOWN,
        upBorderColor: UP,
        downBorderColor: DOWN,
        upWickColor: UP,
        downWickColor: DOWN,
      },
      priceMark: {
        show: true,
        high: { color: UP },
        low: { color: DOWN },
        last: { upColor: UP, downColor: DOWN, noChangeColor: "#8a8f99" },
      },
    },
    indicator: {
      // 关键：关闭 overlay 指标在价格轴上的 last-value 标记——避免与价格重叠
      lastValueMark: { show: false },
    },
    xAxis: { show: true, axisLine: { show: false }, tickLine: { show: false }, tickText: { color: axisColor, size: 11 } },
    yAxis: { show: true, axisLine: { show: false }, tickLine: { show: false }, tickText: { color: axisColor, size: 11 } },
    separator: { color: "#232a35" },
    layout: { backgroundColor: "transparent", textColor: "#c8cdd5", fontSize: 11 },
  };
}

function _applyIndicators() {
  if (!chart) return;
  // 清理全部既有指标（含 klinecharts 默认的 VOL 面板——用户要求删掉"中间那张图"）
  for (const name of [...OVERLAYS, ...STACKS, "VOL"]) chart.removeIndicator({ name });
  for (const name of overlay.value) chart.createIndicator(name, false);
  if (stack.value) chart.createIndicator(stack.value, true);
}

function _applyData() {
  dataRef = _data();
  if (chart) chart.resetData(); // 重新走 getBars('init')
}

onMounted(() => {
  if (!dom.value) return;
  const c = init(dom.value, { styles: _styles() });
  if (!c) return;
  // symbol/period 必须先于 dataLoader 设置（v10 loader 触发条件）
  c.setSymbol({ ticker: props.symbol, pricePrecision: 2, volumePrecision: 0 });
  c.setPeriod(_periodObj());
  dataRef = _data();
  c.setDataLoader({
    getBars: ({ callback }) => {
      callback(dataRef);
    },
  });
  chart = c;
  _applyIndicators();
});

watch(() => props.bars, _applyData, { deep: true });
watch(() => props.symbol, () => {
  chart?.setSymbol({ ticker: props.symbol, pricePrecision: 2, volumePrecision: 0 });
});
watch(() => props.interval, () => {
  chart?.setPeriod(_periodObj());
});
watch(overlay, _applyIndicators, { deep: true });
watch(stack, _applyIndicators);

onBeforeUnmount(() => {
  if (dom.value) klineDispose(dom.value);
  chart = null;
});
</script>

<template>
  <div class="kline-wrap">
    <!-- 主指标工具条：位于图表区域之上（不遮挡绘图区） -->
    <div class="kline-toolbar">
      <n-select
        v-model:value="overlay"
        multiple
        :options="overlayOptions"
        size="tiny"
        placeholder="无主图指标"
        class="kline-select"
        style="width: 160px"
      />
      <div class="kline-values num">
        <n-tag v-if="overlay.length === 0" size="small" :bordered="false">未叠加指标</n-tag>
        <span v-for="v in overlayValues" :key="v.label" class="kline-value">
          <i class="kline-value-label">{{ v.label }}</i>{{ v.value }}
        </span>
      </div>
      <div class="kline-toolbar-right num text-secondary">
        {{ symbol }} · {{ interval }}
      </div>
    </div>

    <!-- 图表主区（klinecharts：副指标面板原生共用横轴） -->
    <div ref="dom" class="kline-dom" />

    <!-- 副指标工具条：位于图表区域之下（不遮挡绘图区） -->
    <div class="kline-toolbar kline-subtoolbar">
      <n-select
        v-model:value="stack"
        :options="stackOptions"
        size="tiny"
        placeholder="无副图"
        class="kline-select"
        style="width: 110px"
      />
      <div class="kline-values num">
        <span v-if="!stack" class="text-tertiary" style="font-size: 12px">未选择副图指标</span>
        <span v-for="v in stackValues" :key="v.label" class="kline-value">
          <i class="kline-value-label">{{ v.label }}</i>{{ v.value }}
        </span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.kline-wrap {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.kline-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 26px;
  flex-wrap: wrap;
}
.kline-values {
  display: flex;
  gap: 12px;
  font-size: 12px;
  color: var(--text-primary);
  flex-wrap: wrap;
}
.kline-value-label {
  font-style: normal;
  color: var(--text-tertiary);
  margin-right: 4px;
  font-size: 11px;
}
.kline-toolbar-right {
  margin-left: auto;
  font-size: 12px;
}
.kline-dom {
  width: 100%;
  height: 460px;
}
</style>
