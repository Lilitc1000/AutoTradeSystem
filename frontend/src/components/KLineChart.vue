<script setup lang="ts">
/** K 线图（P1）：klinecharts v10 封装。
 *  按用户规格：
 *  - 主指标下拉框放左上角，指标值放下拉框右侧（前端计算，与图线同源）
 *  - 价格轴不与指标值重叠（关闭 overlay 的 lastValueMark）
 *  - 横轴时间标记（klinecharts 原生 x 轴）
 *  - 副指标独立面板、共用横轴，同样下拉框 + 数值设计
 *
 *  v10 数据 API：setDataLoader({getBars}) 供数；resetData() 重取；
 *  symbol/period 须先于 loader 设置（否则 loader 不触发）。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { dispose as klineDispose, init, type KLineData, type Period } from "klinecharts";
import type { BarRow } from "../api/market";
import { boll, ema, fmtValue, last, macd, kdj, rsi, sma } from "../lib/indicators";

const props = defineProps<{ bars: BarRow[]; symbol: string; interval: string }>();

const OVERLAYS = ["MA", "EMA", "BOLL"] as const;
const STACKS = ["MACD", "KDJ", "RSI", "VOL"] as const;
type Overlay = (typeof OVERLAYS)[number];
type Stack = (typeof STACKS)[number];

const overlay = ref<Overlay>("MA");
const stack = ref<Stack>("MACD");
const dom = ref<HTMLDivElement | null>(null);
let chart: ReturnType<typeof init> | null = null;
let dataRef: KLineData[] = [];

const UP = "#f0304a";
const DOWN = "#0bab77";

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

/** 主指标头部数值（与 klinecharts 绘制同参数）。 */
const overlayValues = computed(() => {
  const closes = props.bars.map((b) => b.close);
  if (closes.length === 0) return [] as { label: string; value: string }[];
  const out: { label: string; value: string }[] = [];
  if (overlay.value === "MA") {
    for (const p of [5, 10, 20]) out.push({ label: `MA${p}`, value: fmtValue(last(sma(closes, p))) });
  } else if (overlay.value === "EMA") {
    for (const p of [5, 10, 20]) out.push({ label: `EMA${p}`, value: fmtValue(last(ema(closes, p))) });
  } else {
    const b = boll(closes);
    out.push({ label: "UP", value: fmtValue(last(b.up)) });
    out.push({ label: "MID", value: fmtValue(last(b.mid)) });
    out.push({ label: "LOW", value: fmtValue(last(b.low)) });
  }
  return out;
});

/** 副指标头部数值。 */
const stackValues = computed(() => {
  const closes = props.bars.map((b) => b.close);
  const highs = props.bars.map((b) => b.high);
  const lows = props.bars.map((b) => b.low);
  if (closes.length === 0) return [] as { label: string; value: string }[];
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
  } else if (stack.value === "RSI") {
    out.push({ label: "RSI6", value: fmtValue(last(rsi(closes, 6))) });
    out.push({ label: "RSI12", value: fmtValue(last(rsi(closes, 12))) });
    out.push({ label: "RSI24", value: fmtValue(last(rsi(closes, 24))) });
  } else {
    const v = props.bars[props.bars.length - 1]?.volume;
    out.push({ label: "VOL", value: v === undefined ? "--" : v.toLocaleString() });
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
  for (const name of OVERLAYS) chart.removeIndicator({ name });
  chart.createIndicator(overlay.value, false);
  for (const name of STACKS) chart.removeIndicator({ name });
  chart.createIndicator(stack.value, true);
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
watch(overlay, _applyIndicators);
watch(stack, _applyIndicators);

onBeforeUnmount(() => {
  if (dom.value) klineDispose(dom.value);
  chart = null;
});
</script>

<template>
  <div class="kline-wrap">
    <!-- 图表主区（klinecharts：副指标面板原生共用横轴） -->
    <div ref="dom" class="kline-dom" />

    <!-- 主指标工具条：悬浮叠加在 K 线图内左上角（下拉框 + 指标值） -->
    <div class="kline-toolbar kline-float kline-float-main">
      <select v-model="overlay" class="kline-select" title="主图指标">
        <option v-for="o in OVERLAYS" :key="o" :value="o">{{ o }}</option>
      </select>
      <div class="kline-values num">
        <span v-for="v in overlayValues" :key="v.label" class="kline-value">
          <i class="kline-value-label">{{ v.label }}</i>{{ v.value }}
        </span>
      </div>
      <div class="kline-toolbar-right num text-secondary">
        {{ symbol }} · {{ interval }}
      </div>
    </div>

    <!-- 副指标工具条：悬浮叠加在副图面板内（同一图表容器，共用横轴） -->
    <div class="kline-toolbar kline-float kline-float-sub">
      <select v-model="stack" class="kline-select" title="副图指标">
        <option v-for="s in STACKS" :key="s" :value="s">{{ s }}</option>
      </select>
      <div class="kline-values num">
        <span v-for="v in stackValues" :key="v.label" class="kline-value">
          <i class="kline-value-label">{{ v.label }}</i>{{ v.value }}
        </span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.kline-wrap {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.kline-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 26px;
}
/* 工具条悬浮叠加在图内（用户要求：指标选择/数值直接加在 K 线图上） */
.kline-float {
  position: absolute;
  z-index: 10;
  min-height: 26px;
  padding: 2px 8px;
  border-radius: var(--radius-md);
  background: var(--overlay-bg);
  backdrop-filter: blur(3px);
}
.kline-float-main {
  top: 8px;
  left: 8px;
}
.kline-float-sub {
  bottom: 12px;
  left: 8px;
}
.kline-select {
  background: var(--bg-surface-2);
  color: var(--text-primary);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 3px 8px;
  font-size: 12px;
  cursor: pointer;
}
.kline-values {
  display: flex;
  gap: 12px;
  font-size: 12px;
  color: var(--text-primary);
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
