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
 *  - 图表只持有可视窗口（lib/kline_window，初始 1000 根，滚到最左再分页）；
 *    不把全历史一次性映射成 KLineData；全历史仍在 market store；
 *  - 详情页传 `loadOlder`：本地耗尽后按 `before` 向 store 拉更早页，直到 `has_more=false`；
 *  - forming/final 只更新末根（subscribeBar 增量），只有切周期/换品种/REST 重载
 *    才 resetData；store 前置历史时只平移窗口索引，不跳回尾部；
 *  - 顶部指标值/成交标记只算窗口内（其余周期的 md.bar 不会触发本图重算）。
 *
 *  交互降载与展示层拆分：
 *  - hover/拖动/缩放/热区/保护线像素坐标在 `kline/interaction.ts`；
 *  - 主题样式、overlay 注册与绘制在 `kline/overlays.ts`；
 *  - 工具条/参数浮层/标记热区在 `kline/` 子组件。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue";
import { dispose as klineDispose, init, type Chart, type KLineData } from "klinecharts";
import { loadParams, loadParamsRemote, saveParamsRemote, resetParams, type IndicatorParams } from "../lib/indicatorParams";
import type { BarRow } from "../api/market";
import { boll, ema, last, macd, kdj, rsi, sma } from "../lib/indicators";
import { fmtFixed } from "../lib/format";
import { markerSignature, type ChartMarker } from "../lib/trade_markers";
import {
  focusBarWindow,
  KLINE_WINDOW_BARS,
  KLINE_WINDOW_HISTORY_MAX,
  KLINE_WINDOW_HISTORY_PAGE,
  KLINE_WINDOW_MAX,
  KLINE_WINDOW_PAGE,
  olderBarWindow,
  type BarWindow,
} from "../lib/kline_window";
import type { ProtectiveDragPayload, ProtectiveLine } from "../lib/protective";
import { useThemeStore } from "../stores/theme";
import KLineChartToolbar from "./kline/KLineChartToolbar.vue";
import KLineMarkerLayer from "./kline/KLineMarkerLayer.vue";
import KLineParamDialog from "./kline/KLineParamDialog.vue";
import KLineStackToolbar from "./kline/KLineStackToolbar.vue";
import { useKLineInteraction } from "./kline/interaction";
import { chartStyles, drawPositionLines, drawProtectiveLines, drawTradeMarkers, periodObj, registerKlineOverlays, toKlineData } from "./kline/overlays";

const props = defineProps<{
  bars: BarRow[];
  symbol: string;
  interval: string;
  /** 持仓成本线（开仓均价 + 手数 + 方向；空 = 不画）。 */
  positions?: {
    contract: string;
    avg_price: number;
    volume: number;
    direction: "long" | "short";
  }[];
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
  /** 更早历史分页（详情页传入）：本地窗口耗尽且继续向左滚动时调用。
   *  `beforeTs` 是窗口首根 ts；不传 = 回测/抽屉本地分页（2000 根封顶）。 */
  loadOlder?: (beforeTs: string) => Promise<{ bars: BarRow[]; hasMore: boolean }>;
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

/** 向前分页结果：交给 klinecharts `getBars` 回调的数据与 more.forward。 */
type OlderPageResult = { bars: KLineData[]; hasMore: boolean };
const EMPTY_PAGE: OlderPageResult = { bars: [], hasMore: false };

/** 主图指标：多选叠加（空数组 = 不叠加任何均线）。 */
const overlay = ref<Overlay[]>(props.initialOverlay ?? ["MA"]);
/** 副图指标：单选，可清空（空串 = 不显示副图）。 */
const stack = ref<string>("MACD");
const dom = ref<HTMLDivElement | null>(null);
// 主题是全局展示状态（非业务数据）：切换时重绘坐标轴/网格/文字（F-43）
const theme = useThemeStore();
/** 指标参数（全局 localStorage，所有品种共用）。 */
const params = ref<IndicatorParams>(loadParams());
const showParamModal = ref(false);
let chart: Chart | null = null;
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
/** 外部分页在途保护（防连续 forward 重复拉页）；卸载后不得再回调 klinecharts。 */
let _olderInFlight = false;
let _disposed = false;

const overlayOptions = OVERLAYS.map((o) => ({ label: o, value: o }));
const stackOptions = [{ label: "无", value: "" }, ...STACKS.map((s) => ({ label: s, value: s }))];

const interaction = useKLineInteraction({
  getChart: () => chart,
  getDom: () => dom.value,
  getWindowBars: () => windowBars.value,
  getPaused: () => props.paused === true,
  getMarkers: () => props.markers ?? [],
  getProtectiveLines: () => props.protectiveLines ?? [],
  getProtectiveRevision: () => props.protectiveRevision ?? 0,
  applyMarkers: _applyMarkers,
  applyPositions: _applyPositions,
  applyProtectiveLines: _applyProtectiveLines,
});
const { hoverIndex, hotspots } = interaction;

/** 实时末根：只把最后一根推给 klinecharts（同 ts 更新/更大 ts 追加），保留视窗。
 *  返回 false 表示增量通道未就绪（首次挂载/刚 resetData），调用方回退 resetData。
 *  窗口数组已由 `_syncBars` 同步到末根，这里只维护 dataRef 的末根对象。 */
function _pushLastBar(): boolean {
  if (!_realtimeBar || windowBars.value.length === 0) return false;
  const kline = toKlineData(windowBars.value[windowBars.value.length - 1]);
  const tail = dataRef[dataRef.length - 1];
  if (!tail || kline.timestamp > tail.timestamp) dataRef.push(kline);
  else if (kline.timestamp === tail.timestamp) dataRef[dataRef.length - 1] = kline;
  else return false; // 比图表末根更早：klinecharts 不会接受，等下一轮窗口同步
  _realtimeBar(kline);
  // 末根价格变化可能移动保护线像素位置/成交标记热区；
  // 与可视范围变化共用 rAF 合并，交互期间则推迟到松手后补算。
  void nextTick(() => interaction.scheduleGeometryUpdate());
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
  dataRef = win.bars.map(toKlineData);
  hoverIndex.value = null;
  if (dom.value) dom.value.dataset.hoverIndex = "-1";
  _updateWindowDataset();
}

/** 全量重载窗口（切周期/换品种/REST 重载/focus 越界）：唯一会 resetData 的路径。 */
function _reloadWindow() {
  interaction.resetInteraction();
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

/** 有外部分页时覆盖全历史（安全上限）；无 loadOlder（回测/抽屉）沿用 2000 根上限。 */
const _windowMax = (): number => (props.loadOlder ? KLINE_WINDOW_HISTORY_MAX : KLINE_WINDOW_MAX);

function _afterWindowChange() {
  void nextTick(() => {
    if (interaction.deferForInteraction()) return;
    _applyMarkers();
    _applyPositions();
    _applyProtectiveLines();
    interaction.scheduleGeometryUpdate();
  });
}

function _applyOlderWindow(older: BarWindow, externalHasMore?: boolean): OlderPageResult {
  const klines = older.bars.map(toKlineData);
  _winStart = older.start;
  const nextWindow = older.bars.concat(windowBars.value);
  dataRef = klines.concat(dataRef);
  windowBars.value = nextWindow;
  _updateWindowDataset();
  _afterWindowChange();
  // 本地页耗尽（_winStart=0）但仍有外部 loadOlder 时，必须继续声明 forward=true，
  // 否则 klinecharts 会停在初始 store 尾部（例如 20k 窗口），永远不触发 before 分页。
  const hasMore = nextWindow.length < _windowMax() && (externalHasMore ?? (_winStart > 0 || props.loadOlder !== undefined));
  return { bars: klines, hasMore };
}

/** 本地耗尽后向后端拉一页：store 负责去重/前置，图表只等 props.bars 更新后取页。 */
async function _loadOlderFromStore(): Promise<OlderPageResult> {
  const loader = props.loadOlder;
  const firstTs = windowBars.value[0]?.ts ?? _allBars[0]?.ts;
  if (!loader || !firstTs || _olderInFlight) return EMPTY_PAGE;
  const started = `${props.symbol}@${props.interval}`;
  _olderInFlight = true;
  try {
    const page = await loader(firstTs);
    // store 已同步写 bars：等 props.bars 到达子组件，再按最新数组取页。
    await nextTick();
    if (_disposed || `${props.symbol}@${props.interval}` !== started) return EMPTY_PAGE;
    if (props.bars !== _allBars) _syncBars(props.bars);
    if (_winStart > 0) {
      const older = olderBarWindow(_allBars, _winStart, KLINE_WINDOW_HISTORY_PAGE);
      if (older.bars.length > 0) return _applyOlderWindow(older, page.hasMore);
    }
    // props 尚未到达：用返回页直接前插，头部新增分支会平移索引（不重复/不回跳）。
    return page.bars.length > 0 ? _applyOlderWindow({ start: 0, end: page.bars.length, bars: page.bars }, page.hasMore) : EMPTY_PAGE;
  } finally {
    _olderInFlight = false;
  }
}

/** 向前分页：本地还有更早 → 切片；本地耗尽且有 `loadOlder` → 异步向 store 拉一页。 */
function _prependOlderWindow(): OlderPageResult | Promise<OlderPageResult> {
  if (_allBars !== props.bars) _allBars = props.bars;
  if (windowBars.value.length >= _windowMax()) return EMPTY_PAGE;
  if (_winStart > 0) {
    const pageSize = props.loadOlder ? KLINE_WINDOW_HISTORY_PAGE : KLINE_WINDOW_PAGE;
    const older = olderBarWindow(_allBars, _winStart, pageSize);
    if (older.bars.length > 0) return _applyOlderWindow(older);
  }
  return props.loadOlder ? _loadOlderFromStore() : EMPTY_PAGE;
}

/** 向后（更新）分页：仅 focus 窗口不贴尾时可用（回测定位后向右滚动）。
 *  详情页窗口始终贴尾，由 subscribeBar 维护，不会走这里。 */
function _appendNewerWindow(): { bars: KLineData[]; hasMore: boolean } {
  if (_allBars !== props.bars) _allBars = props.bars;
  if (_winEnd >= _allBars.length || windowBars.value.length >= _windowMax()) {
    return { bars: [], hasMore: false };
  }
  const end = Math.min(_allBars.length, _winEnd + KLINE_WINDOW_PAGE);
  const newer = _allBars.slice(_winEnd, end);
  if (newer.length === 0) return { bars: [], hasMore: false };
  const klines = newer.map(toKlineData);
  _winEnd = end;
  dataRef = dataRef.concat(klines);
  windowBars.value = windowBars.value.concat(newer);
  _updateWindowDataset();
  _afterWindowChange();
  return {
    bars: klines,
    hasMore: _winEnd < _allBars.length && windowBars.value.length < _windowMax(),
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
  // store 向前分页（loadOlder）后：prev 整体成为 next 的后缀（头部新增）。
  // 不得 _reloadWindow 跳回尾部：只平移窗口索引，保留用户滚动位置。
  if (prev.length > 0 && next.length > prev.length && next[next.length - prev.length] === prev[0]) {
    const added = next.length - prev.length;
    // 窗口首根可能已由 forward 前插页成为新 head（索引保持 0），否则整体平移。
    const headInWindow = windowBars.value.length > 0 && windowBars.value[0] === next[0];
    _allBars = next;
    _winStart = headInWindow ? 0 : _winStart + added;
    _winEnd += added;
    const nextTail = next[next.length - 1];
    if (nextTail !== prev[prev.length - 1] && _winEnd === next.length && windowBars.value.length > 0) {
      const updated = windowBars.value.slice();
      updated[updated.length - 1] = nextTail;
      windowBars.value = updated;
      void _pushLastBar();
    }
    _updateWindowDataset();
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
    windowBars.value = next.length === prev.length ? (next.slice(_winStart, _winEnd) as BarRow[]) : [...windowBars.value, nextTail];
    _updateWindowDataset();
    if (nextTail !== prevTail && !_pushLastBar()) {
      // 增量通道尚未就绪（首次挂载竞态）：退化为全量装载
      _reloadWindow();
      return;
    }
    if (_winEnd - _winStart > _windowMax()) {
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
        items: params.value.MA.map((p) => ({
          label: `MA${p}`,
          value: fmtFixed(last(sma(closes, p))),
        })),
      });
    } else if (name === "EMA") {
      groups.push({
        group: "EMA",
        items: params.value.EMA.map((p) => ({
          label: `EMA${p}`,
          value: fmtFixed(last(ema(closes, p))),
        })),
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

/** 顶部 OHLC 显示：优先鼠标悬停的那根，否则最后一根。 */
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

function openParamModal() {
  showParamModal.value = true;
}

function onSaveParams(next: IndicatorParams) {
  params.value = next;
  showParamModal.value = false;
  _applyIndicators();
  void saveParamsRemote(next); // per-user 服务端同步（失败本地已存）
}

function onResetParams() {
  params.value = resetParams();
  _applyIndicators();
}

function _calcParams(name: string): number[] | undefined {
  switch (name) {
    case "MA":
      return params.value.MA;
    case "EMA":
      return params.value.EMA;
    case "BOLL":
      return params.value.BOLL;
    case "MACD":
      return params.value.MACD;
    case "KDJ":
      return params.value.KDJ;
    case "RSI":
      return params.value.RSI;
    default:
      return undefined;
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
  void nextTick(() => interaction.scheduleGeometryUpdate());
}

/** 持仓成本线（期货软件标配）：开仓均价画水平线 + 手数/方向标签。 */
function _applyPositions() {
  if (!chart) return;
  const applied = drawPositionLines(chart, windowBars.value, props.positions ?? []);
  if (dom.value) dom.value.dataset.positionLines = String(applied);
}

/** S-05：止损/止盈线（整宽虚线 + 左侧标签；可拖动的松手后抛给页面确认）。 */
function _applyProtectiveLines() {
  if (!chart) return;
  const applied = drawProtectiveLines(chart, windowBars.value, props.protectiveLines ?? [], (payload) => emit("protective-drag", payload));
  if (dom.value) dom.value.dataset.protectiveLines = String(applied);
  void nextTick(interaction.updateProtectivePoints);
}

/** 回测买卖/平仓/换月标记：文字 + 圆点，避免密集时遮住 K 线。
 *  只画窗口内标记——20k 历史 × 数百成交时不再创建画布外 overlay。 */
function _applyMarkers() {
  if (!chart) return;
  const result = drawTradeMarkers(chart, windowBars.value, props.markers ?? []);
  _markerSignature = result.signature;
  // E2E/诊断锚点：换月标记没有 trade_pk（不生成热区），canvas 上无法用 DOM 断言，
  // 这里把总数与换月数暴露到 data-*，与 data-protective-* 同风格。
  if (dom.value) {
    dom.value.dataset.chartMarkers = String(result.markerCount);
    dom.value.dataset.rollMarkers = String(result.rollCount);
  }
  // 是否有可点击成交标记：没有时热区计算整体跳过（回调里不再遍历/换算）
  interaction.setClickableMarkers(result.clickable);
  if (result.markerCount === 0) interaction.clearHotspots();
  // 坐标换算依赖图表完成布局：下一帧再算热区位置
  void nextTick(() => interaction.scheduleGeometryUpdate());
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

onMounted(async () => {
  _disposed = false;
  // 服务端参数优先（per-user 跨设备同步）——拉取成功后重画指标
  const remote = await loadParamsRemote();
  if (remote) {
    params.value = remote;
    _applyIndicators();
  }
  if (!dom.value) return;
  // 注册自定义 overlay（成交标记/持仓线/保护线）
  registerKlineOverlays();
  const el = dom.value;
  const c = init(el, { styles: chartStyles() });
  if (!c) return;
  // symbol/period 必须先于 dataLoader 设置（v10 loader 触发条件）
  c.setSymbol({ ticker: props.symbol, pricePrecision: 2, volumePrecision: 0 });
  // 鼠标移动 → 官方 convertFromPixel（悬浮/拖动/缩放的调度在 interaction）
  el.addEventListener("mousemove", interaction.onMouseMove);
  el.addEventListener("mouseleave", interaction.clearHover);
  el.addEventListener("pointerdown", interaction.onPointerDown);
  el.addEventListener("wheel", interaction.onWheel, { passive: true });
  window.addEventListener("pointerup", interaction.onPointerUp);
  window.addEventListener("pointercancel", interaction.onPointerUp);
  c.setPeriod(periodObj(props.interval));
  // 窗口数据必须在 setDataLoader 之前就绪（库会立刻回调 getBars('init')）
  _prepareWindow();
  c.setDataLoader({
    getBars: ({ type, callback }) => {
      if (type === "forward") {
        // 用户滚到最左：返回更早一页；有 loadOlder 时可能异步向后端拉页。
        const older = _prependOlderWindow();
        if (older instanceof Promise) {
          void older.then((result) => {
            // 卸载/切品种后旧页不得再回调（klinecharts 实例已销毁）。
            if (_disposed) return;
            callback(result.bars, {
              forward: result.hasMore,
              backward: _winEnd < _allBars.length,
            });
          });
          return;
        }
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
        // 有外部分页时本地到首根也允许 forward（下一轮再拉页）；回测保持原判断。
        forward: windowBars.value.length < _windowMax() && (_winStart > 0 || props.loadOlder !== undefined),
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
  _visibleRangeHandler = interaction.onVisibleRangeChange;
  c.subscribeAction("onVisibleRangeChange", _visibleRangeHandler);
  if (typeof ResizeObserver !== "undefined") {
    _resizeObserver = new ResizeObserver(() => {
      // 容器尺寸变化必须让画布重排：KLineChart 也用于高度由内容决定的页面
      // （回测 Tab），挂载瞬间容器可能还是 0 高，klinecharts 内建 observer
      // 未必收到容器本身的变化，需要显式 resize 一次。
      if (!props.paused) chart?.resize();
      interaction.scheduleGeometryUpdate();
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
watch(
  () => props.interval,
  () => {
    // 切周期会重建窗口/overlay：先退出交互态，避免新的坐标重算被误判为「拖动中」
    interaction.resetInteraction();
    _prepareWindow();
    const c = chart;
    if (!c) return;
    c.setPeriod(periodObj(props.interval));
    _markerSignature = markerSignature(props.markers);
    _applyPositions();
    _applyMarkers();
    _applyProtectiveLines();
    _focusWhenReady(focusTimestamp());
  },
);
watch(
  () => props.symbol,
  () => {
    interaction.resetInteraction();
    _prepareWindow();
    const c = chart;
    if (!c) return;
    c.setSymbol({ ticker: props.symbol, pricePrecision: 2, volumePrecision: 0 });
    _markerSignature = markerSignature(props.markers);
    _applyPositions();
    _applyMarkers();
    _applyProtectiveLines();
    _focusWhenReady(focusTimestamp());
  },
);

// 实时 forming/final 只改末根或追加一根：走 subscribeBar 增量通道，不重置视窗；
// 只有切周期/换品种/REST 重载/focus 越界才 resetData。用首根引用 + 长度判断，
// 不再每次对 20k 根做 isTailBarUpdate 全量扫描。
watch(() => props.bars, _syncBars);
// 标记按内容签名去重：SymbolView 每秒重算的新数组内容相同时不重建 overlay。
// 拖动/缩放期间新成交也不重建（推迟到 idle 后补），避免打断交互。
watch(
  () => props.markers,
  (next) => {
    if (markerSignature(next) === _markerSignature) return;
    if (interaction.deferForInteraction()) return;
    _applyMarkers();
  },
);
watch(
  () => props.focusTs,
  () => {
    const ts = focusTimestamp();
    // focus 落在窗口外（回测成交定位）：按 focus 重建窗口，再滚动。
    if (ts !== null && !_windowContains(ts)) {
      _reloadWindow();
      return;
    }
    _focusWhenReady(ts);
  },
);
watch(overlay, _applyIndicators, { deep: true });
watch(() => props.positions, _applyPositions, { deep: true });
watch([() => props.protectiveLines, () => props.protectiveRevision], _applyProtectiveLines, {
  deep: true,
});
watch(stack, _applyIndicators);
/** 停用/隐藏 → 取消未执行的几何与 hover rAF；恢复 → 若期间有变化同步补算一次。 */
watch(
  () => props.paused,
  (paused) => interaction.handlePausedChange(paused === true),
);
// 亮/暗主题切换：klinecharts 样式整体重设（坐标轴/网格/文字，F-43）
watch(
  () => theme.mode,
  () => chart?.setStyles(chartStyles()),
);

onBeforeUnmount(() => {
  _disposed = true; // 异步历史页返回后不得再回调已销毁的图表
  _olderInFlight = false;
  if (_focusRaf) cancelAnimationFrame(_focusRaf);
  _focusRaf = 0;
  interaction.disposeInteraction();
  const el = dom.value;
  if (el) {
    el.removeEventListener("mousemove", interaction.onMouseMove);
    el.removeEventListener("mouseleave", interaction.clearHover);
    el.removeEventListener("pointerdown", interaction.onPointerDown);
    el.removeEventListener("wheel", interaction.onWheel);
  }
  window.removeEventListener("pointerup", interaction.onPointerUp);
  window.removeEventListener("pointercancel", interaction.onPointerUp);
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
});
</script>

<template>
  <div class="kline-wrap">
    <KLineChartToolbar
      v-model:overlay="overlay"
      :overlay-options="overlayOptions"
      :overlay-values="overlayValues"
      :last-bar="lastBar"
      :symbol="symbol"
      :interval="interval"
      :last-bar-ts="lastBarTs"
      @open-params="openParamModal"
    />

    <!-- 图表主区（klinecharts：副指标面板原生共用横轴） -->
    <div class="kline-chart-stage">
      <div ref="dom" class="kline-dom" />
      <!-- 成交标记热区（透明）：canvas 只负责视觉，点击/hover 用 HTML 保证可访问与可测 -->
      <KLineMarkerLayer :hotspots="hotspots" @marker-click="emit('marker-click', $event)" />
    </div>

    <!-- 副指标工具条：位于图表区域之下（不遮挡绘图区） -->
    <KLineStackToolbar v-model:stack="stack" :stack-options="stackOptions" :stack-values="stackValues" @open-params="openParamModal" />
  </div>

  <!-- 指标参数设置（自绘浮层——n-modal 在本组件多根结构下未 teleport，
       内容会直接渲染到页面上，故改为受控浮层） -->
  <KLineParamDialog v-model:show="showParamModal" :params="params" @save="onSaveParams" @reset="onResetParams" />
</template>

<style scoped>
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
</style>
