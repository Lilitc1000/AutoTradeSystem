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
import { dispose as klineDispose, init, registerOverlay, type KLineData, type Period } from "klinecharts";
import { loadParams, loadParamsRemote, saveParamsRemote, resetParams, DEFAULT_PARAMS, PARAM_FIELDS, type IndicatorParams } from "../lib/indicatorParams";
// n-button / n-input 显式导入：项目为按需自动导入，这两个未被覆盖
// （否则渲染成未解析的 <n-button> 原生标签，齿轮不可见且弹窗失效）
import { NButton, NInput } from "naive-ui";
import type { BarRow } from "../api/market";
import { boll, ema, fmtValue, last, macd, kdj, rsi, sma } from "../lib/indicators";
import { useThemeStore } from "../stores/theme";

const props = defineProps<{
  bars: BarRow[];
  symbol: string;
  interval: string;
  /** 持仓成本线（开仓均价 + 手数 + 方向；空 = 不画）。 */
  positions?: { contract: string; avg_price: number; volume: number; direction: "long" | "short" }[];
  /** 图表首次加载/切换任务时定位到的时间戳（回测标注用）。 */
  focusTs?: number | string | null;
  /** 回测买卖/平仓标记。 */
  markers?: {
    ts: string;
    price: number | string;
    side: string;
    offset: string;
    label?: string;
    contract?: string;
    pnl?: string | null;
    reason?: string | null;
  }[];
}>();

const OVERLAYS = ["MA", "EMA", "BOLL"] as const;
const STACKS = ["MACD", "KDJ", "RSI"] as const;
type Overlay = (typeof OVERLAYS)[number];
type Stack = (typeof STACKS)[number];

/** 主图指标：多选叠加（空数组 = 不叠加任何均线）。 */
const overlay = ref<Overlay[]>(["MA"]);
/** 副图指标：单选，可清空（null = 不显示副图）。 */
const stack = ref<Stack | null>("MACD");
const dom = ref<HTMLDivElement | null>(null);
// 主题是全局展示状态（非业务数据）：切换时重绘坐标轴/网格/文字（F-43）
const theme = useThemeStore();
/** 指标参数（全局 localStorage，所有品种共用）。 */
const params = ref<IndicatorParams>(loadParams());
const showParamModal = ref(false);
/** 弹窗编辑草稿（字符串，保存时解析）。 */
const paramDraft = ref<Record<string, string>>({});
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

/** 主指标数值：**按指标分组**（MA 一行 / EMA 一行 / BOLL 一行），组内值同行。 */
const overlayValues = computed(() => {
  const closes = props.bars.map((b) => b.close);
  if (closes.length === 0) return [] as { group: string; items: { label: string; value: string }[] }[];
  const groups: { group: string; items: { label: string; value: string }[] }[] = [];
  for (const name of overlay.value) {
    if (name === "MA") {
      groups.push({
        group: "MA",
        items: params.value.MA.map((p) => ({ label: `MA${p}`, value: fmtValue(last(sma(closes, p))) })),
      });
    } else if (name === "EMA") {
      groups.push({
        group: "EMA",
        items: params.value.EMA.map((p) => ({ label: `EMA${p}`, value: fmtValue(last(ema(closes, p))) })),
      });
    } else {
      const b = boll(closes, params.value.BOLL[0], params.value.BOLL[1]);
      groups.push({
        group: "BOLL",
        items: [
          { label: "UP", value: fmtValue(last(b.up)) },
          { label: "MID", value: fmtValue(last(b.mid)) },
          { label: "LOW", value: fmtValue(last(b.low)) },
        ],
      });
    }
  }
  return groups;
});

/** 副指标头部数值。 */
const stackValues = computed(() => {
  const closes = props.bars.map((b) => b.close);
  const highs = props.bars.map((b) => b.high);
  const lows = props.bars.map((b) => b.low);
  if (!stack.value || closes.length === 0) return [] as { label: string; value: string }[];
  const out: { label: string; value: string }[] = [];
  if (stack.value === "MACD") {
    const m = macd(closes, params.value.MACD[0], params.value.MACD[1], params.value.MACD[2]);
    out.push({ label: "DIF", value: fmtValue(last(m.dif)) });
    out.push({ label: "DEA", value: fmtValue(last(m.dea)) });
    out.push({ label: "柱", value: fmtValue(last(m.bar)) });
  } else if (stack.value === "KDJ") {
    const k = kdj(highs, lows, closes);
    out.push({ label: "K", value: fmtValue(last(k.k)) });
    out.push({ label: "D", value: fmtValue(last(k.d)) });
    out.push({ label: "J", value: fmtValue(last(k.j)) });
  } else {
    for (const p of params.value.RSI) out.push({ label: `RSI${p}`, value: fmtValue(last(rsi(closes, p))) });
  }
  return out;
});

/** 读取主题 CSS 变量（styles/theme.css 是唯一颜色真相源；拿不到时用暗色兜底）。 */
function _cssVar(name: string, fallback: string): string {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value || fallback;
}

function _styles() {
  const axisColor = _cssVar("--text-tertiary", "#5a6370");
  const gridColor = _cssVar("--border", "#232a35");
  return {
    // 关掉内置 tooltip 浮层：OHLC 与指标数值会叠在画布上遮挡顶部 K 线，
    // 而这些数值已在顶部工具栏自绘展示（overlayValues/stackValues）——不重复。
    // 注意 v10 的开关是 candle/indicator 各自的 tooltip.showRule="none"，
    // 顶层 tooltip.show 无效（之前踩过）。
    grid: {
      show: true,
      horizontal: { color: gridColor, style: "dashed" as const },
      vertical: { color: gridColor, style: "dashed" as const },
    },
    candle: {
      type: "candle_solid" as const,
      tooltip: { showRule: "none" as const },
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
        high: { show: false },
        low: { show: false },
        // 最新价标线（用户反馈的"横虚线"）——保留但实线+细，不再显眼
        last: {
          show: true,
          upColor: UP,
          downColor: DOWN,
          noChangeColor: _cssVar("--flat", "#8a8f99"),
          line: { style: "solid" as const, dashValue: [] as number[] },
        },
      },
    },
    indicator: {
      tooltip: { showRule: "none" as const },
      // 关键：关闭 overlay 指标在价格轴上的 last-value 标记——避免与价格重叠
      lastValueMark: { show: false },
    },
    xAxis: { show: true, axisLine: { show: false }, tickLine: { show: false }, tickText: { color: axisColor, size: 11 } },
    yAxis: { show: true, axisLine: { show: false }, tickLine: { show: false }, tickText: { color: axisColor, size: 11 } },
    separator: { color: gridColor },
    layout: { backgroundColor: "transparent", textColor: _cssVar("--text-secondary", "#c8cdd5"), fontSize: 11 },
  };
}

/** 打开参数弹窗：把当前参数序列化为草稿字符串。 */
function openParamModal() {
  const p = params.value;
  paramDraft.value = {
    MA: p.MA.join(","),
    EMA: p.EMA.join(","),
    BOLL: p.BOLL.join(","),
    MACD: p.MACD.join(","),
    KDJ: p.KDJ.join(","),
    RSI: p.RSI.join(","),
  };
  showParamModal.value = true;
}

function _parseList(text: string, fallback: number[]): number[] {
  const nums = text
    .split(/[,，\s]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n) && n >= 2 && n <= 250);
  return nums.length > 0 ? nums : fallback;
}

function _parsePair(text: string, fallback: [number, number]): [number, number] {
  const nums = text.split(/[,，\s]+/).map((s) => Number(s.trim())).filter((n) => Number.isFinite(n));
  if (nums.length < 2) return fallback;
  return [nums[0], nums[1]];
}

function _parseTriple(text: string, fallback: [number, number, number]): [number, number, number] {
  const nums = text.split(/[,，\s]+/).map((s) => Number(s.trim())).filter((n) => Number.isFinite(n));
  if (nums.length < 3) return fallback;
  return [nums[0], nums[1], nums[2]];
}

/** 保存参数：解析草稿 → 全局生效（localStorage + 重画指标）。 */
async function doSaveParams() {
  const d = paramDraft.value;
  const next: IndicatorParams = {
    MA: _parseList(d.MA, DEFAULT_PARAMS.MA),
    EMA: _parseList(d.EMA, DEFAULT_PARAMS.EMA),
    BOLL: _parsePair(d.BOLL, DEFAULT_PARAMS.BOLL),
    MACD: _parseTriple(d.MACD, DEFAULT_PARAMS.MACD),
    KDJ: _parseTriple(d.KDJ, DEFAULT_PARAMS.KDJ),
    RSI: _parseList(d.RSI, DEFAULT_PARAMS.RSI),
  };
  params.value = next;
  showParamModal.value = false;
  _applyIndicators();
  void saveParamsRemote(next); // per-user 服务端同步（失败本地已存）
}

function doResetParams() {
  params.value = resetParams();
  openParamModal();
  _applyIndicators();
}

/** 指标 → klinecharts calcParams（与顶部数值展示同源，避免两边不一致）。 */
/** 鼠标悬停的 K 线索引（null = 未悬停，显示最后一根）。 */
const hoverIndex = ref<number | null>(null);

/** 顶部 OHLC 显示：优先鼠标悬停的那根，否则最后一根。 */
const lastBar = computed(() => {
  if (props.bars.length === 0) return null;
  const i = hoverIndex.value;
  return i !== null && i >= 0 && i < props.bars.length ? props.bars[i] : props.bars[props.bars.length - 1];
});
const lastBarTs = computed(() => {
  const b = lastBar.value;
  if (!b) return "";
  const d = new Date(b.ts);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1}/${d.getDate()} ${p(d.getHours())}:${p(d.getMinutes())}`;
});

function _calcParams(name: string): number[] | undefined {
  switch (name) {
    case "MA": return params.value.MA;
    case "EMA": return params.value.EMA;
    case "BOLL": return params.value.BOLL;
    case "MACD": return params.value.MACD;
    case "KDJ": return params.value.KDJ;
    case "RSI": return params.value.RSI;
    default: return undefined;
  }
}

function _applyIndicators() {
  if (!chart) return;
  // 清理全部既有指标（含 klinecharts 默认的 VOL 面板——用户要求删掉"中间那张图"）
  for (const name of [...OVERLAYS, ...STACKS, "VOL"]) chart.removeIndicator({ name });
  // 主图指标必须显式指定 paneId="candle_pane"（主图 pane）——klinecharts v10 的
  // createIndicator 默认会给指标分配新的 indicator_pane_（isStack=false 并不叠加），
  // 只有显式传 paneId 才叠加到 K 线主图（实测验证：getIndicators() paneId=candle_pane）。
  for (const name of overlay.value) {
    chart.createIndicator({ name, calcParams: _calcParams(name), paneId: "candle_pane" }, false);
  }
  if (stack.value) chart.createIndicator({ name: stack.value, calcParams: _calcParams(stack.value) }, true);
}

/** 持仓成本线（期货软件标配）：开仓均价画水平线 + 手数/方向标签。 */
function _applyPositions() {
  if (!chart) return;
  for (const ov of chart.getOverlays({ name: "positionLine" })) chart.removeOverlay({ id: ov.id });
  const firstTs = props.bars.length > 0 ? new Date(props.bars[0].ts).getTime() : NaN;
  if (!Number.isFinite(firstTs)) return;
  let applied = 0;
  for (const pos of props.positions ?? []) {
    if (!(pos.avg_price > 0) || !(pos.volume > 0)) continue;
    chart.createOverlay({
      name: "positionLine",
      id: `pos-${pos.contract}`,
      lock: true,
      mode: "normal",
      points: [{ timestamp: firstTs, value: pos.avg_price }],
      extendData: `${pos.direction === "long" ? "多" : "空"}${pos.volume}手 @${pos.avg_price}`,
    });
    applied += 1;
  }
  if (dom.value) dom.value.dataset.positionLines = String(applied);
}

function _applyData() {
  dataRef = _data();
  if (chart) chart.resetData(); // 重新走 getBars('init')
  _applyPositions();
  _applyMarkers();
  _focusOn(focusTimestamp());
}

function focusTimestamp(): number | null {
  const value = props.focusTs;
  if (value === null || value === undefined) return null;
  const ts = typeof value === "number" ? value : new Date(value).getTime();
  return Number.isFinite(ts) ? ts : null;
}

function _focusOn(ts: number | null) {
  if (ts !== null) chart?.scrollToTimestamp(ts, 0);
}

/** 回测买卖/平仓标记：文字 + 圆点，避免密集时遮住 K 线。 */
function _applyMarkers() {
  if (!chart) return;
  for (const ov of chart.getOverlays({ name: "tradeMarker" })) chart.removeOverlay({ id: ov.id });
  for (const [index, marker] of (props.markers ?? []).entries()) {
    const price = Number(marker.price);
    const ts = new Date(marker.ts).getTime();
    if (!Number.isFinite(price) || !Number.isFinite(ts)) continue;
    const isOpen = marker.offset === "OPEN";
    const isLong = marker.side === "LONG";
    const color = isOpen ? (isLong ? UP : DOWN) : "#e8a13a";
    chart.createOverlay({
      name: "tradeMarker",
      id: `marker-${index}-${ts}`,
      lock: true,
      mode: "normal",
      points: [{ timestamp: ts, value: price }],
      extendData: {
        ...marker,
        label: marker.label ?? (isOpen ? (isLong ? "B" : "S") : "平"),
        color,
      },
    });
  }
}

onMounted(async () => {
  // 服务端参数优先（per-user 跨设备同步）——拉取成功后重画指标
  const remote = await loadParamsRemote();
  if (remote) {
    params.value = remote;
    _applyIndicators();
  }
  if (!dom.value) return;
  // 注册持仓线 overlay（水平线 + 右端标签：方向/手数/均价）
  registerOverlay({
    name: "tradeMarker",
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ coordinates, overlay }) => {
      const point = coordinates[0];
      if (!point) return [];
      const data = overlay.extendData as { label: string; color: string; contract?: string; pnl?: string | null; reason?: string | null };
      return [
        {
          type: "circle",
          attrs: { x: point.x, y: point.y, r: 3.5 },
          styles: { style: "fill", color: data.color },
        },
        {
          type: "text",
          attrs: {
            x: point.x,
            y: point.y - 10,
            text: data.label,
            align: "center",
            baseline: "bottom",
          },
          styles: { color: data.color, size: 11, weight: "bold", family: "monospace" },
        },
      ];
    },
  });
  registerOverlay({
    name: "positionLine",
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ coordinates, bounding, overlay }) => {
      const point = coordinates[0];
      if (!point) return [];
      const text = String(overlay.extendData ?? "");
      return [
        {
          type: "line",
          attrs: {
            coordinates: [
              { x: 0, y: point.y },
              { x: bounding.width, y: point.y },
            ],
          },
          styles: { style: "dashed", color: "#e8a13a", size: 1 },
        },
        {
          type: "text",
          attrs: { x: 8, y: point.y - 5, text, align: "left", baseline: "bottom" },
          styles: { color: "#ffffff", size: 11, weight: "bold", family: "monospace" },
        },
      ];
    },
  });
  const c = init(dom.value, { styles: _styles() });
  if (!c) return;
  // symbol/period 必须先于 dataLoader 设置（v10 loader 触发条件）
  c.setSymbol({ ticker: props.symbol, pricePrecision: 2, volumePrecision: 0 });
  // 鼠标移动 → 用官方 convertFromPixel 把像素换算成 dataIndex（含 bar 间距、
  // 价格轴宽、可视区间，全部由库内部精确计算）。
  // 此前按"bar 均匀分布 + 猜价格轴宽 58px"估算，系统性偏移一根：悬停第 N 根
  // 显示第 N+1 根的价格。
  // 注意：onCrosshairChange 事件的 payload 只有 {x,y,paneId}（库内部传的是
  // setCrosshair 的入参），没有 dataIndex——不能靠它取索引。
  dom.value!.addEventListener("mousemove", (ev: MouseEvent) => {
    const rect = (ev.currentTarget as HTMLElement).getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const y = ev.clientY - rect.top;
    const res = c.convertFromPixel([{ x, y }]);
    const pt = (Array.isArray(res) ? res[0] : res) as { dataIndex?: number } | undefined;
    const idx = pt?.dataIndex;
    if (typeof idx === "number" && Number.isFinite(idx)) {
      hoverIndex.value = Math.min(Math.max(Math.round(idx), 0), props.bars.length - 1);
    } else {
      hoverIndex.value = null; // 悬停在价格轴/空白区 → 回到最后一根
    }
  });
  dom.value!.addEventListener("mouseleave", () => {
    hoverIndex.value = null;
  });
  c.setPeriod(_periodObj());
  dataRef = _data();
  c.setDataLoader({
    getBars: ({ callback }) => {
      callback(dataRef);
    },
  });
  chart = c;
  _applyIndicators();
  _applyPositions();
});

watch(() => props.bars, _applyData, { deep: true });
watch(() => props.markers, _applyMarkers, { deep: true });
watch(() => props.focusTs, () => _focusOn(focusTimestamp()));
watch(() => props.symbol, () => {
  chart?.setSymbol({ ticker: props.symbol, pricePrecision: 2, volumePrecision: 0 });
});
watch(() => props.interval, () => {
  chart?.setPeriod(_periodObj());
});
watch(overlay, _applyIndicators, { deep: true });
watch(() => props.positions, _applyPositions, { deep: true });
watch(stack, _applyIndicators);
// 亮/暗主题切换：klinecharts 样式整体重设（坐标轴/网格/文字，F-43）
watch(() => theme.mode, () => chart?.setStyles(_styles()));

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
      <n-button size="tiny" quaternary circle title="指标参数设置" @click="openParamModal">
        <template #icon>
          <svg viewBox="0 0 16 16" width="13" height="13" fill="currentColor" aria-hidden="true">
            <path d="M8 5.2A2.8 2.8 0 1 0 8 10.8A2.8 2.8 0 1 0 8 5.2zM13.6 9.4l1.3.8a.5.5 0 0 1-.1.9l-1.2.4a6.4 6.4 0 0 1-.7 1.6l.6 1.1a.5.5 0 0 1-.6.7l-1.3-.3a6.4 6.4 0 0 1-1.4 1v1.2a.5.5 0 0 1-1 0v-1.2a6.4 6.4 0 0 1-1.4-1l-1.3.3a.5.5 0 0 1-.6-.7l.6-1.1a6.4 6.4 0 0 1-.7-1.6l-1.2-.4a.5.5 0 0 1-.1-.9l1.3-.8a6.4 6.4 0 0 1 0-1.9L2.5 6.7a.5.5 0 0 1 .1-.9l1.2-.4a6.4 6.4 0 0 1 .7-1.6l-.6-1.1a.5.5 0 0 1 .6-.7l1.3.3a6.4 6.4 0 0 1 1.4-1V.1a.5.5 0 0 1 1 0v1.2a6.4 6.4 0 0 1 1.4 1l1.3-.3a.5.5 0 0 1 .6.7l-.6 1.1a6.4 6.4 0 0 1 .7 1.6l1.2.4a.5.5 0 0 1 .1.9l-1.3.8a6.4 6.4 0 0 1 0 1.9z" />
          </svg>
        </template>
      </n-button>
      <div class="kline-values num kline-values-stack">
        <n-tag v-if="overlay.length === 0" size="small" :bordered="false">未叠加指标</n-tag>
        <div v-for="g in overlayValues" :key="g.group" class="kline-value-row">
          <span v-for="v in g.items" :key="v.label" class="kline-value">
            <i class="kline-value-label">{{ v.label }}</i>{{ v.value }}
          </span>
        </div>
      </div>
      <div class="kline-toolbar-right">
        <div class="ohlc-row num">
          <span class="ohlc-item"><i>开</i>{{ fmtValue(lastBar?.open ?? null) }}</span>
          <span class="ohlc-item"><i>高</i>{{ fmtValue(lastBar?.high ?? null) }}</span>
          <span class="ohlc-item"><i>低</i>{{ fmtValue(lastBar?.low ?? null) }}</span>
          <span class="ohlc-item"><i>收</i>{{ fmtValue(lastBar?.close ?? null) }}</span>
        </div>
        <div class="ohlc-sub num text-secondary">{{ symbol }} · {{ interval }} · {{ lastBarTs }}</div>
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
      <n-button size="tiny" quaternary circle title="指标参数设置" @click="openParamModal">
        <template #icon>
          <svg viewBox="0 0 16 16" width="13" height="13" fill="currentColor" aria-hidden="true">
            <path d="M8 5.2A2.8 2.8 0 1 0 8 10.8A2.8 2.8 0 1 0 8 5.2zM13.6 9.4l1.3.8a.5.5 0 0 1-.1.9l-1.2.4a6.4 6.4 0 0 1-.7 1.6l.6 1.1a.5.5 0 0 1-.6.7l-1.3-.3a6.4 6.4 0 0 1-1.4 1v1.2a.5.5 0 0 1-1 0v-1.2a6.4 6.4 0 0 1-1.4-1l-1.3.3a.5.5 0 0 1-.6-.7l.6-1.1a6.4 6.4 0 0 1-.7-1.6l-1.2-.4a.5.5 0 0 1-.1-.9l1.3-.8a6.4 6.4 0 0 1 0-1.9L2.5 6.7a.5.5 0 0 1 .1-.9l1.2-.4a6.4 6.4 0 0 1 .7-1.6l-.6-1.1a.5.5 0 0 1 .6-.7l1.3.3a6.4 6.4 0 0 1 1.4-1V.1a.5.5 0 0 1 1 0v1.2a6.4 6.4 0 0 1 1.4 1l1.3-.3a.5.5 0 0 1 .6.7l-.6 1.1a6.4 6.4 0 0 1 .7 1.6l1.2.4a.5.5 0 0 1 .1.9l-1.3.8a6.4 6.4 0 0 1 0 1.9z" />
          </svg>
        </template>
      </n-button>
      <div class="kline-values num">
        <span v-if="!stack" class="text-tertiary" style="font-size: 12px">未选择副图指标</span>
        <span v-for="v in stackValues" :key="v.label" class="kline-value">
          <i class="kline-value-label">{{ v.label }}</i>{{ v.value }}
        </span>
      </div>
    </div>
  </div>

  <!-- 指标参数设置（自绘浮层——n-modal 在本组件多根结构下未 teleport，
       内容会直接渲染到页面上，故改为受控浮层） -->
  <div v-if="showParamModal" class="param-mask" @click.self="showParamModal = false">
    <div class="param-dialog">
      <div class="param-title">指标参数设置</div>
      <div class="param-form">
        <div v-for="f in PARAM_FIELDS" :key="f.key" class="param-row">
          <label class="param-label">{{ f.label }}</label>
          <n-input v-model:value="paramDraft[f.key]" size="small" :placeholder="f.hint" />
        </div>
      </div>
      <div class="param-footer">
        <n-button size="small" @click="doResetParams">恢复默认</n-button>
        <div class="param-actions">
          <n-button size="small" @click="showParamModal = false">取消</n-button>
          <n-button size="small" type="primary" @click="doSaveParams">保存</n-button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.param-mask {
  position: fixed;
  inset: 0;
  z-index: 2000;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(0, 0, 0, 0.45);
}
.param-dialog {
  width: 460px;
  max-width: 92vw;
  padding: 16px 18px;
  border-radius: 8px;
  background: var(--n-color, #1a2029);
  color: var(--n-text-color, #c8cdd5);
  border: 1px solid var(--n-border-color, #2a3441);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.4);
}
.param-title {
  font-size: 15px;
  font-weight: 600;
  margin-bottom: 12px;
}
.param-footer {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-top: 14px;
}
.param-actions {
  display: flex;
  gap: 8px;
}
.kline-values-stack {
  display: flex;
  flex-direction: column;
  gap: 2px;
  align-items: flex-start;
}
.kline-value-row {
  display: flex;
  gap: 10px;
  white-space: nowrap;
}
.ohlc-row {
  display: flex;
  gap: 10px;
  font-size: 12px;
}
.ohlc-item i {
  font-style: normal;
  color: var(--n-text-color-3, #8a8f99);
  margin-right: 3px;
}
.ohlc-sub {
  font-size: 11px;
  margin-top: 2px;
  text-align: right;
}
.param-form {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.param-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.param-label {
  flex: 0 0 150px;
  font-size: 12px;
  color: var(--n-text-color, #8a8f99);
}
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
