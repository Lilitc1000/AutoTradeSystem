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
 *
 *  性能约束（2026-11 详情页卡顿修复）：
 *  - 图表只持有可视窗口（lib/kline_window，初始 1000 根，滚动分页最多 2000），
 *    不把 20k 全历史映射成 KLineData；全历史仍在 market store；
 *  - forming/final 只更新末根（subscribeBar 增量），只有切周期/换品种/REST 重载
 *    才 resetData；
 *  - 顶部指标值/成交标记只算窗口内（其余周期的 md.bar 不会触发本图重算）。
 *
 *  交互降载（2026-11-18）：
 *  - 可视范围变化（onVisibleRangeChange）用 rAF 合并，每帧最多重算一次坐标；
 *  - 拖动/滚轮缩放期间（pointerdown→pointerup/150ms idle）完全不换算像素坐标、
 *    不重建标记 overlay，松手后同步补一次全量（否则每帧 convertToPixel × 数百标记会卡）；
 *  - mousemove 的 hoverIndex 也走 rAF，避免每个像素写一次响应式；
 *  - 无成交标记/无保护线时直接跳过热点与坐标换算，不空跑。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue";
import { NSelect, NTag } from "naive-ui";
import { dispose as klineDispose, init, registerOverlay, type KLineData, type Period } from "klinecharts";
import { loadParams, loadParamsRemote, saveParamsRemote, resetParams, DEFAULT_PARAMS, PARAM_FIELDS, type IndicatorParams } from "../lib/indicatorParams";
// n-button / n-input 显式导入：项目为按需自动导入，这两个未被覆盖
// （否则渲染成未解析的 <n-button> 原生标签，齿轮不可见且弹窗失效）
import { NButton, NInput } from "naive-ui";
import type { BarRow } from "../api/market";
import { boll, ema, last, macd, kdj, rsi, sma } from "../lib/indicators";
import { fmt, fmtFixed } from "../lib/format";
import { markerSignature, tradeMarkerLabel, tradeMarkerTone, type ChartMarker } from "../lib/trade_markers";
import {
  focusBarWindow,
  KLINE_WINDOW_BARS,
  KLINE_WINDOW_MAX,
  KLINE_WINDOW_PAGE,
  olderBarWindow,
} from "../lib/kline_window";
import { fmtPrice, fmtQuantity, type ProtectiveDragPayload, type ProtectiveLine } from "../lib/protective";
import { diagInteractionFrame, diagOverlayDeferred } from "../lib/market_diag";
import { useThemeStore } from "../stores/theme";

const props = defineProps<{
  bars: BarRow[];
  symbol: string;
  interval: string;
  /** 持仓成本线（开仓均价 + 手数 + 方向；空 = 不画）。 */
  positions?: { contract: string; avg_price: number; volume: number; direction: "long" | "short" }[];
  /** 图表首次加载/切换任务时定位到的时间戳（回测标注用）。 */
  focusTs?: number | string | null;
  /** 回测买卖/平仓标记 + S-07 成交标记。 */
  markers?: ChartMarker[];
  /** S-05：当前合约的止损/止盈线（ARMED；editable=false 时只读）。 */
  protectiveLines?: ProtectiveLine[];
  /** 拖线取消/越界/更新失败后递增：强制按 props 重绘，恢复真实价格。 */
  protectiveRevision?: number;
  /** 页面被 KeepAlive 停用或标签页隐藏：暂停几何换算/hover rAF，恢复时补一次。 */
  paused?: boolean;
  /** 初始主图指标；默认 MA（行情详情沿用）。回测页传 []，避免未解释的黄线（R-18）。 */
  initialOverlay?: Overlay[];
}>();

const emit = defineEmits<{
  /** 点击成交标记：父组件打开统一成交详情弹窗。 */
  "marker-click": [marker: ChartMarker];
  /** S-05：止损/止盈线拖动松手（父组件做 tick 对齐、越界校验与二次确认）。 */
  "protective-drag": [payload: ProtectiveDragPayload];
}>();

const OVERLAYS = ["MA", "EMA", "BOLL"] as const;
const STACKS = ["MACD", "KDJ", "RSI"] as const;
type Overlay = (typeof OVERLAYS)[number];
type Stack = (typeof STACKS)[number];

/** 主图指标：多选叠加（空数组 = 不叠加任何均线）。 */
const overlay = ref<Overlay[]>(props.initialOverlay ?? ["MA"]);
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
/** 图表实际持有（并交给 klinecharts dataList）的窗口数据；与 windowBars 一一对应。 */
let dataRef: KLineData[] = [];
/** 当前窗口的原始 bars（只读切片）：指标数值/成交标记都基于它，而不是全历史。 */
const windowBars = shallowRef<BarRow[]>([]);
/** 窗口在最近一次 props.bars 中的 [start, end)。 */
let _winStart = 0;
let _winEnd = 0;
/** 最近一次同步给图表的 props.bars 引用（增量判断用，不扫描 20k 根）。 */
let _allBars: BarRow[] = [];
/** 已画标记的内容签名：内容未变（SymbolView 每秒重算的新数组）时跳过重绘。 */
let _markerSignature = "";
/** klinecharts v10 DataLoader.subscribeBar 回调：实时末根增量更新（不 resetData，
 *  避免每秒重置缩放/滚动位置）。REST 重载/切周期时由 setDataLoader 重新注册。 */
let _realtimeBar: ((data: KLineData) => void) | null = null;
let _resizeObserver: ResizeObserver | null = null;
let _visibleRangeHandler: (() => void) | null = null;

/** —— 交互降载状态（全部非响应式：只是调度手段，不应触发渲染）—— */
/** 拖动/滚轮缩放进行中：期间只记账，不换算像素坐标。 */
let _interacting = false;
/** 松手/停止滚轮后的 idle 定时器（150ms 内再来一次交互则重置）。 */
let _idleTimer = 0;
/** 可视范围变化的 rAF 句柄/占位：每帧最多执行一次几何重算。 */
let _geoRaf = 0;
let _geoPending = false;
/** paused 期间是否发生过需要补算的变化（恢复时同步补一次）。 */
let _geometryPausedDirty = false;
/** 上一次可视范围变化的时间戳（诊断 maxFrameGap 用；进入交互时归零）。 */
let _lastRangeAt = 0;
/** 本次交互期间是否真的发生过可视范围变化（单击不应触发重建）。 */
let _interactionDirty = false;
/** 交互期间窗口结构变化（前插/后加分页）：idle 后需重建持仓线/保护线的时间锚点。 */
let _pendingStructural = false;
/** mousemove 的 rAF 合并：只保留最新坐标，每帧最多一次 convertFromPixel。 */
let _hoverRaf = 0;
let _hoverPending = false;
let _hoverPoint: { x: number; y: number } | null = null;
/** 当前 markers 里是否有可点击成交标记：无则热点计算整体跳过。 */
let _clickableMarkers = false;

/** 交互结束后等待多久视为停止（滚轮是一串瞬时事件，需 debounce）。 */
const INTERACTION_IDLE_MS = 150;

const UP = "#f0304a";
const DOWN = "#0bab77";
/** 持仓线蓝虚线（ui 已批准基线：持仓蓝 / 止损红 / 止盈绿）。 */
const ACCENT = "#2f7cf6";

const overlayOptions = OVERLAYS.map((o) => ({ label: o, value: o }));
const stackOptions = [{ label: "无", value: "" }, ...STACKS.map((s) => ({ label: s, value: s }))];

function _periodObj(): Period {
  const key = props.interval;
  if (key === "day") return { type: "day", span: 1 };
  if (key === "4h") return { type: "hour", span: 4 };
  if (key === "60m") return { type: "hour", span: 1 };
  return { type: "minute", span: Number(key.replace("m", "")) };
}

function _klineData(bar: BarRow): KLineData {
  return {
    timestamp: new Date(bar.ts).getTime(),
    open: bar.open,
    high: bar.high,
    low: bar.low,
    close: bar.close,
    volume: bar.volume,
  };
}

/** 实时末根：只把最后一根推给 klinecharts（同 ts 更新/更大 ts 追加），保留视窗。
 *  返回 false 表示增量通道未就绪（首次挂载/刚 resetData），调用方回退 resetData。
 *  窗口数组已由 `_syncBars` 同步到末根，这里只维护 dataRef 的末根对象。 */
function _pushLastBar(): boolean {
  if (!_realtimeBar || windowBars.value.length === 0) return false;
  const kline = _klineData(windowBars.value[windowBars.value.length - 1]);
  const tail = dataRef[dataRef.length - 1];
  if (!tail || kline.timestamp > tail.timestamp) dataRef.push(kline);
  else if (kline.timestamp === tail.timestamp) dataRef[dataRef.length - 1] = kline;
  else return false; // 比图表末根更早：klinecharts 不会接受，等下一轮窗口同步
  _realtimeBar(kline);
  // 末根价格变化可能移动保护线像素位置/成交标记热区；
  // 与可视范围变化共用 rAF 合并，交互期间则推迟到松手后补算。
  void nextTick(() => _scheduleGeometryUpdate());
  return true;
}

/** 更新测试锚点：当前窗口根数/起点/周期（E2E 断言「只持有视窗」用）。 */
function _updateWindowDataset() {
  const el = dom.value;
  if (!el) return;
  el.dataset.windowBars = String(windowBars.value.length);
  el.dataset.windowStart = String(_winStart);
  el.dataset.interval = props.interval;
  if (chart) el.dataset.barSpace = String(chart.getBarSpace().bar);
}

/** 计算并准备窗口数据（不触发 resetData）：挂载时 loader 首次 init 也要用。 */
function _prepareWindow() {
  const bars = props.bars;
  // 无 focus → 尾部窗口；focus 在更早区间 → 以 focus 为锚点（保持不超过窗口大小）。
  const win = focusBarWindow(bars, focusTimestamp(), KLINE_WINDOW_BARS);
  _allBars = bars;
  _winStart = win.start;
  _winEnd = win.end;
  windowBars.value = win.bars;
  dataRef = win.bars.map(_klineData);
  hoverIndex.value = null;
  if (dom.value) dom.value.dataset.hoverIndex = "-1";
  _updateWindowDataset();
}

/** 全量重载窗口（切周期/换品种/REST 重载/focus 越界）：唯一会 resetData 的路径。 */
function _reloadWindow() {
  _resetInteraction();
  _prepareWindow();
  const c = chart;
  if (!c) return;
  c.resetData(); // 重新走 getBars('init')
  _applyPositions();
  _applyMarkers();
  _applyProtectiveLines();
  _focusWhenReady(focusTimestamp());
}

/** 当前窗口是否包含指定时间戳（focus 变化时避免无谓重载）。 */
function _windowContains(ts: number | null): boolean {
  const rows = windowBars.value;
  if (ts === null || rows.length === 0) return false;
  const first = Date.parse(rows[0].ts);
  const last = Date.parse(rows[rows.length - 1].ts);
  return Number.isFinite(first) && Number.isFinite(last) && ts >= first && ts <= last;
}

/** 向前分页：klinecharts 滚动到最左时回调 getBars({type:"forward"})。
 *  返回更早一页并按同一顺序前插 windowBars/dataRef（库内部也会 data.concat(dataList)）。 */
function _prependOlderWindow(): { bars: KLineData[]; hasMore: boolean } {
  if (_allBars !== props.bars) _allBars = props.bars;
  // 达到上限后不再扩页（klinecharts 只看 more.forward，这里再兜一层程序化调用）
  if (_winStart <= 0 || windowBars.value.length >= KLINE_WINDOW_MAX) {
    return { bars: [], hasMore: false };
  }
  const older = olderBarWindow(_allBars, _winStart, KLINE_WINDOW_PAGE);
  if (older.bars.length === 0) return { bars: [], hasMore: false };
  const klines = older.bars.map(_klineData);
  _winStart = older.start;
  const nextWindow = older.bars.concat(windowBars.value);
  // 达到上限后不再声明「还有更早」：否则 klinecharts 会一路加载回 20k 全历史。
  const hasMore = _winStart > 0 && nextWindow.length < KLINE_WINDOW_MAX;
  dataRef = klines.concat(dataRef);
  windowBars.value = nextWindow;
  _updateWindowDataset();
  void nextTick(() => {
    if (_interacting) {
      // 拖动中分页：推迟 overlay/坐标重建，松手 idle 后补（拖动期间不画标记）
      _interactionDirty = true;
      _pendingStructural = true;
      diagOverlayDeferred();
      return;
    }
    _applyMarkers();
    _applyPositions();
    _applyProtectiveLines();
    _scheduleGeometryUpdate();
  });
  return { bars: klines, hasMore };
}

/** 向后（更新）分页：仅 focus 窗口不贴尾时可用（回测定位后向右滚动）。
 *  详情页窗口始终贴尾，由 subscribeBar 维护，不会走这里。 */
function _appendNewerWindow(): { bars: KLineData[]; hasMore: boolean } {
  if (_allBars !== props.bars) _allBars = props.bars;
  if (_winEnd >= _allBars.length || windowBars.value.length >= KLINE_WINDOW_MAX) {
    return { bars: [], hasMore: false };
  }
  const end = Math.min(_allBars.length, _winEnd + KLINE_WINDOW_PAGE);
  const newer = _allBars.slice(_winEnd, end);
  if (newer.length === 0) return { bars: [], hasMore: false };
  const klines = newer.map(_klineData);
  _winEnd = end;
  dataRef = dataRef.concat(klines);
  windowBars.value = windowBars.value.concat(newer);
  _updateWindowDataset();
  void nextTick(() => {
    if (_interacting) {
      _interactionDirty = true;
      _pendingStructural = true;
      diagOverlayDeferred();
      return;
    }
    _applyMarkers();
    _applyPositions();
    _applyProtectiveLines();
    _scheduleGeometryUpdate();
  });
  return {
    bars: klines,
    hasMore: _winEnd < _allBars.length && windowBars.value.length < KLINE_WINDOW_MAX,
  };
}

/** props.bars 变化分流：增量（末根 forming/final/追加）不 reset，其余全量重载。
 *  用首根引用 + 长度判断，避免每秒对 20k 根做 isTailBarUpdate 扫描。 */
function _syncBars(next: BarRow[]) {
  const prev = _allBars;
  if (next === prev) return;
  if (next.length === 0) {
    _reloadWindow();
    return;
  }
  const sameHead = prev.length > 0 && prev[0] === next[0];
  const atTail = _winEnd === prev.length;
  // 尾部窗口：末根 forming/final 或追加一根 → subscribeBar 增量，保留缩放/滚动
  if (sameHead && atTail && (next.length === prev.length || next.length === prev.length + 1)) {
    const prevTail = prev[prev.length - 1];
    const nextTail = next[next.length - 1];
    _allBars = next;
    _winEnd = next.length;
    windowBars.value =
      next.length === prev.length
        ? (next.slice(_winStart, _winEnd) as BarRow[])
        : [...windowBars.value, nextTail];
    _updateWindowDataset();
    if (nextTail !== prevTail && !_pushLastBar()) {
      // 增量通道尚未就绪（首次挂载竞态）：退化为全量装载
      _reloadWindow();
      return;
    }
    if (_winEnd - _winStart > KLINE_WINDOW_MAX) {
      // 长会话（1m 累积）超过上限：回收到尾部窗口，避免图表数据无限增长。
      // 低频事件（≈数千根之后一次），允许丢一次缩放位置。
      _reloadWindow();
    }
    return;
  }
  // focus 窗口不贴尾部（回测定位）：尾部实时更新不在窗口内，只同步引用，不重绘。
  if (sameHead && next.length >= prev.length && _winEnd < prev.length) {
    _allBars = next;
    return;
  }
  // REST 重载 / 切周期 / 首根对象变化：全量重载
  _reloadWindow();
}

/** 主指标数值：**按指标分组**（MA 一行 / EMA 一行 / BOLL 一行），组内值同行。
 *  只算图表窗口（≤ KLINE_WINDOW_MAX 根），不是 store 的全历史。 */
const overlayValues = computed(() => {
  const closes = windowBars.value.map((b) => b.close);
  if (closes.length === 0) return [] as { group: string; items: { label: string; value: string }[] }[];
  const groups: { group: string; items: { label: string; value: string }[] }[] = [];
  for (const name of overlay.value) {
    if (name === "MA") {
      groups.push({
        group: "MA",
        items: params.value.MA.map((p) => ({ label: `MA${p}`, value: fmtFixed(last(sma(closes, p))) })),
      });
    } else if (name === "EMA") {
      groups.push({
        group: "EMA",
        items: params.value.EMA.map((p) => ({ label: `EMA${p}`, value: fmtFixed(last(ema(closes, p))) })),
      });
    } else {
      const b = boll(closes, params.value.BOLL[0], params.value.BOLL[1]);
      groups.push({
        group: "BOLL",
        items: [
          { label: "UP", value: fmtFixed(last(b.up)) },
          { label: "MID", value: fmtFixed(last(b.mid)) },
          { label: "LOW", value: fmtFixed(last(b.low)) },
        ],
      });
    }
  }
  return groups;
});

/** 副指标头部数值（同样只算图表窗口）。 */
const stackValues = computed(() => {
  const closes = windowBars.value.map((b) => b.close);
  const highs = windowBars.value.map((b) => b.high);
  const lows = windowBars.value.map((b) => b.low);
  if (!stack.value || closes.length === 0) return [] as { label: string; value: string }[];
  const out: { label: string; value: string }[] = [];
  if (stack.value === "MACD") {
    const m = macd(closes, params.value.MACD[0], params.value.MACD[1], params.value.MACD[2]);
    out.push({ label: "DIF", value: fmtFixed(last(m.dif)) });
    out.push({ label: "DEA", value: fmtFixed(last(m.dea)) });
    out.push({ label: "柱", value: fmtFixed(last(m.bar)) });
  } else if (stack.value === "KDJ") {
    const k = kdj(highs, lows, closes);
    out.push({ label: "K", value: fmtFixed(last(k.k)) });
    out.push({ label: "D", value: fmtFixed(last(k.d)) });
    out.push({ label: "J", value: fmtFixed(last(k.j)) });
  } else {
    for (const p of params.value.RSI) out.push({ label: `RSI${p}`, value: fmtFixed(last(rsi(closes, p))) });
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

/** 用官方 convertFromPixel 把像素换算成 dataIndex（含 bar 间距/价格轴宽/可视区间）。
 *  注意：onCrosshairChange 的 payload 只有 {x,y,paneId}，没有 dataIndex——不能靠它取索引。 */
function _applyHover(x: number, y: number) {
  const c = chart;
  const el = dom.value;
  if (!c || !el) return;
  const res = c.convertFromPixel([{ x, y }]);
  const pt = (Array.isArray(res) ? res[0] : res) as { dataIndex?: number } | undefined;
  const idx = pt?.dataIndex;
  if (typeof idx === "number" && Number.isFinite(idx)) {
    // dataIndex 是 klinecharts dataList 索引，与窗口数组同步（分页时一起前插）
    const nextIndex = Math.min(Math.max(Math.round(idx), 0), Math.max(0, windowBars.value.length - 1));
    if (hoverIndex.value !== nextIndex) hoverIndex.value = nextIndex;
    const text = String(nextIndex);
    if (el.dataset.hoverIndex !== text) el.dataset.hoverIndex = text;
  } else {
    // 悬停在价格轴/空白区 → 回到最后一根
    if (hoverIndex.value !== null) hoverIndex.value = null;
    if (el.dataset.hoverIndex !== "-1") el.dataset.hoverIndex = "-1";
  }
}

/** mousemove 每像素触发：只记录最新坐标，合并到下一帧统一换算（自写响应式次数）。 */
function _onMouseMove(ev: MouseEvent) {
  // 页面停用/隐藏期间不排 hover 换算（恢复后下一次 mousemove 自然补齐）。
  if (props.paused) return;
  const el = dom.value;
  if (!el) return;
  const rect = el.getBoundingClientRect();
  _hoverPoint = { x: ev.clientX - rect.left, y: ev.clientY - rect.top };
  if (_hoverPending) return;
  _hoverPending = true;
  _hoverRaf = requestAnimationFrame(() => {
    _hoverPending = false;
    _hoverRaf = 0;
    const point = _hoverPoint;
    if (point) _applyHover(point.x, point.y);
  });
}

/** 鼠标离开：立即清空（取消未执行的 rAF，不等下一帧）。 */
function _clearHover() {
  if (_hoverRaf) {
    cancelAnimationFrame(_hoverRaf);
    _hoverRaf = 0;
  }
  _hoverPending = false;
  _hoverPoint = null;
  if (hoverIndex.value !== null) hoverIndex.value = null;
  const el = dom.value;
  if (el && el.dataset.hoverIndex !== "-1") el.dataset.hoverIndex = "-1";
}

/** 顶部 OHLC 显示：优先鼠标悬停的那根，否则最后一根。
 *  hoverIndex 是 klinecharts dataList 索引；窗口与 dataList 同步（分页时一起前插）。 */
const lastBar = computed(() => {
  const rows = windowBars.value;
  if (rows.length === 0) return null;
  const i = hoverIndex.value;
  return i !== null && i >= 0 && i < rows.length ? rows[i] : rows[rows.length - 1];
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
  // 副图增减会改变主 pane 高度 → 标记热区需要重新换算（rAF 合并）
  void nextTick(() => _scheduleGeometryUpdate());
}

/** 持仓成本线（期货软件标配）：开仓均价画水平线 + 手数/方向标签。 */
function _applyPositions() {
  if (!chart) return;
  for (const ov of chart.getOverlays({ name: "positionLine" })) chart.removeOverlay({ id: ov.id });
  const firstTs = windowBars.value.length > 0 ? new Date(windowBars.value[0].ts).getTime() : NaN;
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

/** S-05：止损/止盈线（整宽虚线 + 左侧标签；可拖动的松手后抛给页面确认）。 */
function _protectiveLabel(line: ProtectiveLine): string {
  const name = line.kind === "STOP_LOSS" ? "止损" : "止盈";
  const quantity =
    Number.isFinite(line.quantity) && line.quantity > 0 ? ` · ${fmtQuantity(line.quantity)}手` : "";
  // 价格按数值有效精度去尾零：API Decimal 尾部零不得画到图上（U-09）。
  return `${name} ${fmtPrice(line.trigger_price)}${quantity}`;
}

function _applyProtectiveLines() {
  if (!chart) return;
  for (const ov of chart.getOverlays({ name: "protectiveLine" })) {
    chart.removeOverlay({ id: ov.id });
  }
  const firstTs = windowBars.value.length > 0 ? new Date(windowBars.value[0].ts).getTime() : NaN;
  if (!Number.isFinite(firstTs)) return;
  let applied = 0;
  for (const line of props.protectiveLines ?? []) {
    if (!(line.trigger_price > 0)) continue;
    chart.createOverlay({
      name: "protectiveLine",
      id: `protective-${line.id}`,
      // 只读保护线（旧 trailing / 策略维护）：锁定后不响应拖动事件
      lock: !line.editable,
      mode: "normal",
      points: [{ timestamp: firstTs, value: line.trigger_price }],
      extendData: {
        label: _protectiveLabel(line),
        color: line.kind === "STOP_LOSS" ? UP : DOWN,
        editable: line.editable,
      },
      onPressedMoveEnd: (event) => {
        if (!line.editable) return;
        const point = event.overlay.points[0];
        const price = Number(point?.value);
        if (!Number.isFinite(price)) return;
        emit("protective-drag", {
          id: line.id,
          contract: line.contract,
          kind: line.kind,
          price,
        });
      },
    });
    applied += 1;
  }
  if (dom.value) dom.value.dataset.protectiveLines = String(applied);
  void nextTick(_updateProtectivePoints);
}

/** 暴露保护线的像素坐标（E2E 拖拽定位用；坐标相对 `.kline-dom`，格式 `id:x,y;...`）。
 *  - `data-protective-points` 只含可编辑线（拖动锚点）；
 *  - `data-protective-readonly-points` 含只读线（旧 trailing / 策略维护），
 *    仅供 E2E 验证「拖了也不弹确认」。
 *  仅作测试锚点，不参与渲染/交互。 */
function _updateProtectivePoints() {
  const c = chart;
  const el = dom.value;
  if (!el) return;
  // 无保护线时直接跳过坐标换算（数据集保持为空即可，不必每帧 convertToPixel）
  const lines = (props.protectiveLines ?? []).filter((line) => line.trigger_price > 0);
  if (!c || windowBars.value.length === 0 || lines.length === 0) {
    if (el.dataset.protectivePoints) el.dataset.protectivePoints = "";
    if (el.dataset.protectiveReadonlyPoints) el.dataset.protectiveReadonlyPoints = "";
    return;
  }
  const firstTs = new Date(windowBars.value[0].ts).getTime();
  if (!Number.isFinite(firstTs)) {
    el.dataset.protectivePoints = "";
    el.dataset.protectiveReadonlyPoints = "";
    return;
  }
  const editable: string[] = [];
  const readonly: string[] = [];
  for (const line of lines) {
    // convertToPixel 返回单点/数组 union（库未按入参收窄），单点调用后收窄。
    const raw = c.convertToPixel({ timestamp: firstTs, value: line.trigger_price }, { paneId: "candle_pane" });
    const point = (Array.isArray(raw) ? raw[0] : raw) as { x?: number; y?: number } | undefined;
    const x = Number(point?.x);
    const y = Number(point?.y);
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    (line.editable ? editable : readonly).push(`${line.id}:${Math.round(x)},${Math.round(y)}`);
  }
  el.dataset.protectivePoints = editable.join(";");
  el.dataset.protectiveReadonlyPoints = readonly.join(";");
  el.dataset.protectiveRevision = String(props.protectiveRevision ?? 0);
}

function focusTimestamp(): number | null {
  const value = props.focusTs;
  if (value === null || value === undefined) return null;
  const ts = typeof value === "number" ? value : new Date(value).getTime();
  return Number.isFinite(ts) ? ts : null;
}

let _focusRaf = 0;

/** 定位视窗必须在 klinecharts 完成数据装载 + 布局之后。
 *
 *  - `resetData()` 的 getBars 回调虽同步写入 dataList，但 `layout()` 是 microtask；
 *    同步 `scrollToTimestamp` 会按旧/零布局计算距离，视窗不动；
 *  - 首次挂载时父组件往往已带好 bars（v-if=bars.length），bars watch 不会再触发，
 *    所以 onMounted 也必须走这里，不能只依赖 watch；
 *  - dataList 仍为空说明数据没进图表（空 bars/切换中），不猜位置，等下次 bars watch 补。
 */
function _focusWhenReady(ts: number | null) {
  if (_focusRaf) {
    cancelAnimationFrame(_focusRaf);
    _focusRaf = 0;
  }
  const c = chart;
  if (ts === null || !c) return;
  _focusRaf = requestAnimationFrame(() => {
    _focusRaf = 0;
    if (chart !== c) return;
    if (c.getDataList().length === 0) return;
    c.scrollToTimestamp(ts, 0);
  });
}

// 平仓/平盘灰、换月橙（V21：买红卖绿平灰；文字统一白）
const FLAT = "#8a8f99";
const ROLL = "#e8a13a";

/** 标记色：买卖按方向，平仓灰，换月橙（与 lib/trade_markers 的 tone 同源）。 */
function _markerColor(marker: ChartMarker): string {
  const tone = tradeMarkerTone(marker.side, marker.offset);
  if (tone === "up") return UP;
  if (tone === "down") return DOWN;
  if (tone === "flat") return FLAT;
  return ROLL;
}

function _markerLabel(marker: ChartMarker): string {
  return marker.label ?? tradeMarkerLabel(marker.side, marker.offset);
}

/** 可点击热区：canvas 负责视觉，透明 HTML 热区负责点击/hover 摘要。
 *  仅 `trade_pk` 标记生成热区——回测/换月标记不改变交互。 */
interface MarkerHotspot {
  key: string;
  marker: ChartMarker;
  x: number;
  y: number;
}

const hotspots = ref<MarkerHotspot[]>([]);
const hoverMarker = ref<MarkerHotspot | null>(null);

/** 当前窗口的时间范围（ms）；空窗口返回 null。成交标记/热区只处理该范围。 */
function _windowRangeMs(): { first: number; last: number } | null {
  const rows = windowBars.value;
  if (rows.length === 0) return null;
  const first = Date.parse(rows[0].ts);
  const last = Date.parse(rows[rows.length - 1].ts);
  if (!Number.isFinite(first) || !Number.isFinite(last)) return null;
  return { first, last };
}

/** 可视范围/末根变化后的轻量几何更新：调试锚点 + 成交标记热区 + 保护线像素坐标。 */
function _runGeometryUpdate() {
  const range = chart?.getVisibleRange();
  const el = dom.value;
  if (range && el) {
    el.dataset.visibleFrom = String(range.from);
    el.dataset.visibleTo = String(range.to);
  }
  _updateHotspots();
  _updateProtectivePoints();
}

/** rAF 合并几何更新：一帧内的多次 onVisibleRangeChange / 末根更新只算一次坐标。
 *  交互期间不换算（否则拖动时每帧数百次 convertToPixel 会卡），松手后由
 *  `_scheduleInteractionEnd` 补一次；期间只累加诊断计数。
 *  页面被 KeepAlive 停用/标签页隐藏（paused）时同样不换算：只记 dirty，
 *  恢复可见时由 watch(paused) 同步补一次，避免隐藏期间 ResizeObserver 反复
 *  convertToPixel 却画不出来。 */
function _scheduleGeometryUpdate() {
  if (props.paused) {
    _geometryPausedDirty = true;
    return;
  }
  if (_interacting) {
    diagOverlayDeferred();
    return;
  }
  if (_geoPending) return;
  _geoPending = true;
  _geoRaf = requestAnimationFrame(() => {
    _geoPending = false;
    _geoRaf = 0;
    _runGeometryUpdate();
  });
}

/** 交互结束后的补算：标记 overlay 与热区在拖动期间被推迟，这里补一次。
 *  持仓/保护线只在窗口结构变化（分页）时重建——保护线拖动松手后不能跳回原价。
 *  ❌ 不能只排队 rAF：后台标签页的 rAF 会被节流/暂停，且拖动结束恰逢实时帧时
 *     新 rAF 可能被合并到下一批更新，`data-visible-from/to` 会长时间停在拖动前。
 *     这里**同步**补算（idle 回调本身已在拖动停止后 150ms 执行）。 */
function _runDeferredFullUpdate() {
  _applyMarkers();
  if (_pendingStructural) {
    _pendingStructural = false;
    _applyPositions();
    _applyProtectiveLines();
  }
  _runGeometryUpdate();
}

/** 进入交互（pointerdown / wheel）：清 idle 定时器，期间不再做坐标换算。 */
function _enterInteracting() {
  if (!_interacting) {
    _interactionDirty = false;
    _pendingStructural = false;
  }
  _interacting = true;
  _lastRangeAt = 0;
  if (_idleTimer) {
    clearTimeout(_idleTimer);
    _idleTimer = 0;
  }
}

/** 交互可能结束（pointerup / 停止滚轮）：150ms 内无新交互则退出并补一次全量。 */
function _scheduleInteractionEnd() {
  if (!_interacting) return;
  if (_idleTimer) clearTimeout(_idleTimer);
  _idleTimer = window.setTimeout(() => {
    _idleTimer = 0;
    if (!_interacting) return;
    _interacting = false;
    _lastRangeAt = 0;
    // 交互停止后必须同步刷新视窗锚点/热区：拖动期间 onVisibleRangeChange 只记账，
    // 不能指望后续 rAF（后台节流、实时帧合并都会让它延后）。
    if (_interactionDirty) _runDeferredFullUpdate();
    else _runGeometryUpdate();
    _interactionDirty = false;
    _pendingStructural = false;
  }, INTERACTION_IDLE_MS);
}

/** 切周期/换品种/REST 重载：丢弃交互中间态，避免 overlay 永远停在「推迟」分支。 */
function _resetInteraction() {
  if (_idleTimer) {
    clearTimeout(_idleTimer);
    _idleTimer = 0;
  }
  _interacting = false;
  _interactionDirty = false;
  _pendingStructural = false;
  _lastRangeAt = 0;
}

function _onPointerDown() {
  _enterInteracting();
}

function _onPointerUp() {
  _scheduleInteractionEnd();
}

function _onWheel() {
  _enterInteracting();
  _scheduleInteractionEnd();
}

function _updateHotspots() {
  const c = chart;
  // 无成交标记（或都没有 trade_pk）时不做任何坐标换算：热点区必然是空的。
  if (!c || !_clickableMarkers) {
    if (hotspots.value.length > 0) hotspots.value = [];
    if (hoverMarker.value) hoverMarker.value = null;
    return;
  }
  const range = _windowRangeMs();
  const next: MarkerHotspot[] = [];
  for (const marker of props.markers ?? []) {
    const pk = marker.trade_pk;
    if (typeof pk !== "number") continue;
    const ts = new Date(marker.ts).getTime();
    const price = Number(marker.price);
    if (!Number.isFinite(ts) || !Number.isFinite(price)) continue;
    // 只处理窗口内标记：窗口外标记没有 overlay，convertToPixel 结果不可靠。
    if (range && (ts < range.first || ts > range.last)) continue;
    // convertToPixel 的返回类型是单点/数组 union（库没按入参收窄），单点调用后收窄
    const raw = c.convertToPixel({ timestamp: ts, value: price }, { paneId: "candle_pane" });
    const point = (Array.isArray(raw) ? raw[0] : raw) as { x?: number; y?: number } | undefined;
    const x = Number(point?.x);
    const y = Number(point?.y);
    // 画布外（滚动到历史区间）不需要热区
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    next.push({ key: marker.marker_key ?? `${pk}-${ts}`, marker, x, y });
  }
  hotspots.value = next;
  if (hoverMarker.value) {
    const still = next.find((item) => item.key === hoverMarker.value?.key);
    hoverMarker.value = still ?? null;
  }
}

/** 回测买卖/平仓/换月标记：文字 + 圆点，避免密集时遮住 K 线。
 *  只画窗口内标记——20k 历史 × 数百成交时不再创建画布外 overlay。 */
function _applyMarkers() {
  if (!chart) return;
  const markers = props.markers ?? [];
  _markerSignature = markerSignature(markers);
  // E2E/诊断锚点：换月标记没有 trade_pk（不生成热区），canvas 上无法用 DOM 断言，
  // 这里把总数与换月数暴露到 data-*，与 data-protective-* 同风格。
  if (dom.value) {
    dom.value.dataset.chartMarkers = String(markers.length);
    dom.value.dataset.rollMarkers = String(
      markers.filter((marker) => marker.offset === "ROLL" && typeof marker.trade_pk !== "number")
        .length,
    );
  }
  // 是否有可点击成交标记：没有时热区计算整体跳过（回调里不再遍历/换算）
  _clickableMarkers = markers.some((marker) => typeof marker.trade_pk === "number");
  const existing = chart.getOverlays({ name: "tradeMarker" });
  if (markers.length === 0) {
    for (const ov of existing) chart.removeOverlay({ id: ov.id });
    if (hotspots.value.length > 0) hotspots.value = [];
    if (hoverMarker.value) hoverMarker.value = null;
    return;
  }
  for (const ov of existing) chart.removeOverlay({ id: ov.id });
  const range = _windowRangeMs();
  for (const [index, marker] of markers.entries()) {
    const price = Number(marker.price);
    const ts = new Date(marker.ts).getTime();
    if (!Number.isFinite(price) || !Number.isFinite(ts)) continue;
    if (range && (ts < range.first || ts > range.last)) continue;
    chart.createOverlay({
      name: "tradeMarker",
      id: `marker-${index}-${ts}`,
      lock: true,
      mode: "normal",
      points: [{ timestamp: ts, value: price }],
      extendData: {
        ...marker,
        label: _markerLabel(marker),
        color: _markerColor(marker),
      },
    });
  }
  // 坐标换算依赖图表完成布局：下一帧再算热区位置
  void nextTick(() => _scheduleGeometryUpdate());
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
          // 文字统一白色（V21）；颜色只落在圆点上，避免亮/暗主题下文字对比度不足
          styles: { color: "#ffffff", size: 11, weight: "bold", family: "monospace" },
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
          styles: { style: "dashed", color: ACCENT, size: 1 },
        },
        {
          type: "text",
          attrs: { x: 8, y: point.y - 5, text, align: "left", baseline: "bottom" },
          styles: { color: "#ffffff", size: 11, weight: "bold", family: "monospace" },
        },
      ];
    },
  });
  registerOverlay({
    name: "protectiveLine",
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ coordinates, bounding, overlay }) => {
      const point = coordinates[0];
      if (!point) return [];
      const data = overlay.extendData as { label: string; color: string; editable: boolean };
      return [
        {
          type: "line",
          attrs: {
            coordinates: [
              { x: 0, y: point.y },
              { x: bounding.width, y: point.y },
            ],
          },
          styles: { style: "dashed", color: data.color, size: 1 },
        },
        {
          type: "text",
          attrs: { x: 8, y: point.y - 5, text: data.label, align: "left", baseline: "bottom" },
          styles: { color: "#ffffff", size: 11, weight: "bold", family: "monospace" },
        },
      ];
    },
  });
  const el = dom.value!;
  const c = init(el, { styles: _styles() });
  if (!c) return;
  // symbol/period 必须先于 dataLoader 设置（v10 loader 触发条件）
  c.setSymbol({ ticker: props.symbol, pricePrecision: 2, volumePrecision: 0 });
  // 鼠标移动 → 用官方 convertFromPixel 把像素换算成 dataIndex（含 bar 间距、
  // 价格轴宽、可视区间，全部由库内部精确计算）。
  // 此前按"bar 均匀分布 + 猜价格轴宽 58px"估算，系统性偏移一根：悬停第 N 根
  // 显示第 N+1 根的价格。
  // 注意：onCrosshairChange 事件的 payload 只有 {x,y,paneId}（库内部传的是
  // setCrosshair 的入参），没有 dataIndex——不能靠它取索引。
  // mousemove 每像素触发：只记录最新坐标并合并到一帧，避免逐像素写响应式
  // （hoverIndex 驱动 OHLC 文本，每个像素重渲染会拖慢拖动/缩放）。
  el.addEventListener("mousemove", _onMouseMove);
  el.addEventListener("mouseleave", _clearHover);
  // 拖动/缩放期间进入交互态：pointerdown 开始，pointerup/150ms idle 结束；
  // 滚轮是一串瞬时事件，每次 wheel 重置 idle 定时器。
  el.addEventListener("pointerdown", _onPointerDown);
  el.addEventListener("wheel", _onWheel, { passive: true });
  window.addEventListener("pointerup", _onPointerUp);
  window.addEventListener("pointercancel", _onPointerUp);
  c.setPeriod(_periodObj());
  // 窗口数据必须在 setDataLoader 之前就绪（库会立刻回调 getBars('init')）
  _prepareWindow();
  c.setDataLoader({
    getBars: ({ type, callback }) => {
      if (type === "forward") {
        // 用户滚到最左：返回更早一页；more.forward 决定是否还能继续加载
        const older = _prependOlderWindow();
        callback(older.bars, { forward: older.hasMore, backward: _winEnd < _allBars.length });
        return;
      }
      if (type === "backward") {
        // 详情页窗口贴尾（图表末根即实时末根，subscribeBar 维护）→ 空；
        // 回测 focus 窗口不贴尾时可以向右分页。
        const newer = _appendNewerWindow();
        callback(newer.bars, { backward: newer.hasMore });
        return;
      }
      // 传副本：klinecharts 会直接持有回调数组作为内部 dataList。若共享同一引用，
      // 实时末根增量更新（push/替换 dataRef）会绕过库的滚动/指标记账。
      callback(dataRef.slice(), {
        forward: _winStart > 0 && windowBars.value.length < KLINE_WINDOW_MAX,
        backward: _winEnd < _allBars.length,
      });
    },
    subscribeBar: ({ callback }) => {
      _realtimeBar = callback;
    },
    unsubscribeBar: () => {
      _realtimeBar = null;
    },
  });
  chart = c;
  _updateWindowDataset();
  // 缩放/滚动后 x 轴范围变化：标记热区跟随重算（成交标记点击不能错位）。
  // 命名回调：unsubscribeAction 必须传同一引用才能注销（匿名函数注销不掉）。
  _visibleRangeHandler = () => {
    if (_interacting) {
      // 诊断：交互帧计数与帧间隔（F12 现场判断拖动是否被主线程拖住）；
      // 只统计拖动/缩放期间，程序化的 reset/定位不算
      const now = performance.now();
      diagInteractionFrame(_lastRangeAt > 0 ? now - _lastRangeAt : 0);
      _lastRangeAt = now;
      _interactionDirty = true;
    }
    _scheduleGeometryUpdate();
  };
  c.subscribeAction("onVisibleRangeChange", _visibleRangeHandler);
  if (typeof ResizeObserver !== "undefined") {
    _resizeObserver = new ResizeObserver(() => {
      // 容器尺寸变化必须让画布重排：KLineChart 也用于高度由内容决定的页面
      // （回测 Tab），挂载瞬间容器可能还是 0 高，klinecharts 内建 observer
      // 未必收到容器本身的变化，需要显式 resize 一次。
      if (!props.paused) chart?.resize();
      _scheduleGeometryUpdate();
    });
    _resizeObserver.observe(el);
  }
  _applyIndicators();
  _applyPositions();
  _applyProtectiveLines();
  // 首次挂载时 props.markers 可能已就绪（watch 不会再触发）：补画一次
  _applyMarkers();
  // 首次挂载时 bars/focusTs 往往已就绪（watch 不会再触发）：补定位一次
  _focusWhenReady(focusTimestamp());
});

// 切周期/换品种先于 bars watch 注册：两者同批更新时，先按新周期重建窗口，
// bars watch 看到 `_allBars === props.bars` 后不会再重复 resetData。
watch(() => props.interval, () => {
  // 切周期会重建窗口/overlay：先退出交互态，避免新的坐标重算被误判为「拖动中」
  _resetInteraction();
  _prepareWindow();
  const c = chart;
  if (!c) return;
  c.setPeriod(_periodObj());
  _markerSignature = markerSignature(props.markers);
  _applyPositions();
  _applyMarkers();
  _applyProtectiveLines();
  _focusWhenReady(focusTimestamp());
});
watch(() => props.symbol, () => {
  _resetInteraction();
  _prepareWindow();
  const c = chart;
  if (!c) return;
  c.setSymbol({ ticker: props.symbol, pricePrecision: 2, volumePrecision: 0 });
  _markerSignature = markerSignature(props.markers);
  _applyPositions();
  _applyMarkers();
  _applyProtectiveLines();
  _focusWhenReady(focusTimestamp());
});

// 实时 forming/final 只改末根或追加一根：走 subscribeBar 增量通道，不重置视窗；
// 只有切周期/换品种/REST 重载/focus 越界才 resetData。用首根引用 + 长度判断，
// 不再每次对 20k 根做 isTailBarUpdate 全量扫描。
watch(() => props.bars, _syncBars);
// 标记按内容签名去重：SymbolView 每秒重算的新数组内容相同时不重建 overlay。
// 拖动/缩放期间新成交也不重建（推迟到 idle 后补），避免打断交互。
watch(() => props.markers, (next) => {
  if (markerSignature(next) === _markerSignature) return;
  if (_interacting) {
    _interactionDirty = true;
    diagOverlayDeferred();
    return;
  }
  _applyMarkers();
});
watch(() => props.focusTs, () => {
  const ts = focusTimestamp();
  // focus 落在窗口外（回测成交定位）：按 focus 重建窗口，再滚动。
  if (ts !== null && !_windowContains(ts)) {
    _reloadWindow();
    return;
  }
  _focusWhenReady(ts);
});
watch(overlay, _applyIndicators, { deep: true });
watch(() => props.positions, _applyPositions, { deep: true });
watch(
  [() => props.protectiveLines, () => props.protectiveRevision],
  _applyProtectiveLines,
  { deep: true },
);
watch(stack, _applyIndicators);
/** 停用/隐藏 → 取消未执行的几何与 hover rAF；恢复 → 若期间有变化同步补算一次。 */
watch(
  () => props.paused,
  (paused) => {
    if (paused) {
      if (_geoRaf) cancelAnimationFrame(_geoRaf);
      _geoRaf = 0;
      _geoPending = false;
      if (_hoverRaf) cancelAnimationFrame(_hoverRaf);
      _hoverRaf = 0;
      _hoverPending = false;
      _hoverPoint = null;
      return;
    }
    if (!_geometryPausedDirty) return;
    _geometryPausedDirty = false;
    // 暂停期间窗口/尺寸/标记可能已变：同步补一次，不依赖下一帧 rAF（恢复瞬间可能被节流）。
    _runGeometryUpdate();
  },
);
// 亮/暗主题切换：klinecharts 样式整体重设（坐标轴/网格/文字，F-43）
watch(() => theme.mode, () => chart?.setStyles(_styles()));

onBeforeUnmount(() => {
  if (_focusRaf) cancelAnimationFrame(_focusRaf);
  _focusRaf = 0;
  _resetInteraction();
  if (_geoRaf) cancelAnimationFrame(_geoRaf);
  _geoRaf = 0;
  _geoPending = false;
  _geometryPausedDirty = false;
  if (_hoverRaf) cancelAnimationFrame(_hoverRaf);
  _hoverRaf = 0;
  _hoverPending = false;
  _hoverPoint = null;
  const el = dom.value;
  if (el) {
    el.removeEventListener("mousemove", _onMouseMove);
    el.removeEventListener("mouseleave", _clearHover);
    el.removeEventListener("pointerdown", _onPointerDown);
    el.removeEventListener("wheel", _onWheel);
  }
  window.removeEventListener("pointerup", _onPointerUp);
  window.removeEventListener("pointercancel", _onPointerUp);
  _resizeObserver?.disconnect();
  _resizeObserver = null;
  if (_visibleRangeHandler) chart?.unsubscribeAction("onVisibleRangeChange", _visibleRangeHandler);
  _visibleRangeHandler = null;
  if (el) klineDispose(el);
  chart = null;
  _realtimeBar = null;
  dataRef = [];
  windowBars.value = [];
  _allBars = [];
  hotspots.value = [];
  hoverMarker.value = null;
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
          <span class="ohlc-item"><i>开</i>{{ fmtFixed(lastBar?.open ?? null) }}</span>
          <span class="ohlc-item"><i>高</i>{{ fmtFixed(lastBar?.high ?? null) }}</span>
          <span class="ohlc-item"><i>低</i>{{ fmtFixed(lastBar?.low ?? null) }}</span>
          <span class="ohlc-item"><i>收</i>{{ fmtFixed(lastBar?.close ?? null) }}</span>
        </div>
        <div class="ohlc-sub num text-secondary">{{ symbol }} · {{ interval }} · {{ lastBarTs }}</div>
      </div>
    </div>

    <!-- 图表主区（klinecharts：副指标面板原生共用横轴） -->
    <div class="kline-chart-stage">
      <div ref="dom" class="kline-dom" />
      <!-- 成交标记热区（透明）：canvas 只负责视觉，点击/hover 用 HTML 保证可访问与可测 -->
      <div class="marker-layer">
        <button
          v-for="spot in hotspots"
          :key="spot.key"
          type="button"
          class="marker-hotspot"
          :style="{ left: `${spot.x}px`, top: `${spot.y}px` }"
          :data-testid="`kline-trade-marker-${spot.marker.trade_pk}`"
          :aria-label="`成交标记 ${spot.marker.label ?? _markerLabel(spot.marker)}${spot.marker.count && spot.marker.count > 1 ? ` ${spot.marker.count} 笔` : ''} ${spot.marker.contract ?? ''} @${fmt(spot.marker.price)}`"
          @mouseenter="hoverMarker = spot"
          @mouseleave="hoverMarker = null"
          @click="emit('marker-click', spot.marker)"
        />
        <div
          v-if="hoverMarker"
          class="marker-tip"
          :style="{ left: `${hoverMarker.x}px`, top: `${hoverMarker.y - 8}px` }"
        >
          <div class="marker-tip-title">
            {{ hoverMarker.marker.label ?? _markerLabel(hoverMarker.marker) }}
            <span class="num">{{ hoverMarker.marker.contract }}</span>
          </div>
          <div class="marker-tip-line num">
            @ {{ fmt(hoverMarker.marker.price) }}
            <template v-if="hoverMarker.marker.pnl !== null && hoverMarker.marker.pnl !== undefined">
              · 盈亏 {{ fmt(hoverMarker.marker.pnl) }}
            </template>
          </div>
          <div v-if="hoverMarker.marker.reason" class="marker-tip-reason">
            {{ hoverMarker.marker.reason }}
          </div>
        </div>
      </div>
    </div>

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
  /* 作为 chart-card（flex column）的子项占满剩余高度：图表卡随 side-rail 拉伸后，
     主图必须跟着变高，否则卡片底部会留空白。 */
  flex: 1;
  min-height: 0;
  height: 100%;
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
.kline-chart-stage {
  position: relative;
  width: 100%;
  /* 剩余高度全给绘图区；min-height:0 允许 flex 子项在父高受限时收缩。 */
  flex: 1;
  min-height: 0;
}
.kline-dom {
  width: 100%;
  /* 由 stage 高度决定（不再固定 460px），klinecharts 内建 ResizeObserver 会自适应画布。
     使用方必须给 stage 一个确定高度（SymbolView 由 grid 行高/flex 链提供；
     高度为 auto 的页面如回测页在自身样式里固定 stage 高度）。 */
  height: 100%;
}
.marker-layer {
  position: absolute;
  inset: 0;
  /* 高于 klinecharts 内部图层（库内最高 z-index=20）：成交标记热区必须能接收点击
     （抽屉内叠加保护线时，低 z-index 会被图表内部层拦截）。 */
  z-index: 30;
  pointer-events: none;
}
.marker-hotspot {
  position: absolute;
  width: 20px;
  height: 20px;
  padding: 0;
  transform: translate(-50%, -50%);
  border: none;
  border-radius: 50%;
  background: transparent;
  cursor: pointer;
  pointer-events: auto;
}
.marker-hotspot:focus-visible {
  outline: 1px solid var(--accent);
  outline-offset: 2px;
}
.marker-tip {
  position: absolute;
  transform: translate(-50%, -100%);
  padding: 6px 8px;
  border: 1px solid var(--border, #2a2d34);
  border-radius: var(--radius-md, 6px);
  background: var(--bg-surface-2, #1a2029);
  color: var(--text-primary, #c8cdd5);
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.35);
  font-size: 11px;
  line-height: 1.5;
  white-space: nowrap;
  pointer-events: none;
  z-index: 3;
}
.marker-tip-title {
  font-weight: 600;
}
.marker-tip-line {
  color: var(--text-secondary, #aab2bf);
}
.marker-tip-reason {
  color: var(--text-tertiary, #8a8f99);
}
</style>
