/** K 线交互降载：hover rAF 合并、拖动/缩放期间暂停几何重算、热区/保护线像素坐标。
 *
 *  设计约束（2026-11-18）：
 *  - 可视范围变化用 rAF 合并，每帧最多重算一次坐标；
 *  - 拖动/滚轮缩放期间（pointerdown→pointerup/150ms idle）不换算像素坐标、
 *    不重建标记 overlay，松手后同步补一次全量；
 *  - mousemove 的 hoverIndex 也走 rAF，避免每个像素写一次响应式；
 *  - 无成交标记/无保护线时直接跳过热点与坐标换算，不空跑；
 *  - paused（KeepAlive 停用/标签页隐藏）期间只记 dirty，恢复时补一次。
 */
import { ref, type Ref } from "vue";
import type { Chart } from "klinecharts";
import type { BarRow } from "../../api/market";
import type { ProtectiveLine } from "../../lib/protective";
import type { ChartMarker } from "../../lib/trade_markers";
import { diagInteractionFrame, diagOverlayDeferred } from "../../lib/market_diag";

export interface MarkerHotspot {
  key: string;
  marker: ChartMarker;
  x: number;
  y: number;
}

export interface KLineInteractionDeps {
  getChart: () => Chart | null;
  getDom: () => HTMLDivElement | null;
  getWindowBars: () => BarRow[];
  getPaused: () => boolean;
  getMarkers: () => ChartMarker[];
  getProtectiveLines: () => ProtectiveLine[];
  getProtectiveRevision: () => number;
  applyMarkers: () => void;
  applyPositions: () => void;
  applyProtectiveLines: () => void;
}

export interface KLineInteraction {
  hoverIndex: Ref<number | null>;
  hotspots: Ref<MarkerHotspot[]>;
  setClickableMarkers: (value: boolean) => void;
  clearHotspots: () => void;
  /** 窗口结构变化（前插/后加分页）时若正在交互：登记 dirty 并返回 true，调用方跳过重绘。 */
  deferForInteraction: () => boolean;
  scheduleGeometryUpdate: () => void;
  runGeometryUpdate: () => void;
  updateProtectivePoints: () => void;
  onVisibleRangeChange: () => void;
  resetInteraction: () => void;
  onMouseMove: (ev: MouseEvent) => void;
  clearHover: () => void;
  onPointerDown: () => void;
  onPointerUp: () => void;
  onWheel: () => void;
  handlePausedChange: (paused: boolean) => void;
  disposeInteraction: () => void;
}

/** 交互结束后等待多久视为停止（滚轮是一串瞬时事件，需 debounce）。 */
const INTERACTION_IDLE_MS = 150;

export function useKLineInteraction(deps: KLineInteractionDeps): KLineInteraction {
  /** 鼠标悬停的 K 线索引（null = 未悬停，显示最后一根）。 */
  const hoverIndex = ref<number | null>(null);
  const hotspots = ref<MarkerHotspot[]>([]);

  /** —— 交互降载状态（全部非响应式：只是调度手段，不应触发渲染）—— */
  let _interacting = false;
  let _idleTimer = 0;
  let _geoRaf = 0;
  let _geoPending = false;
  let _geometryPausedDirty = false;
  let _lastRangeAt = 0;
  let _interactionDirty = false;
  let _pendingStructural = false;
  let _hoverRaf = 0;
  let _hoverPending = false;
  let _hoverPoint: { x: number; y: number } | null = null;
  let _clickableMarkers = false;

  function _windowRangeMs(): { first: number; last: number } | null {
    const rows = deps.getWindowBars();
    if (rows.length === 0) return null;
    const first = Date.parse(rows[0].ts);
    const last = Date.parse(rows[rows.length - 1].ts);
    if (!Number.isFinite(first) || !Number.isFinite(last)) return null;
    return { first, last };
  }

  function setClickableMarkers(value: boolean): void {
    _clickableMarkers = value;
  }

  function clearHotspots(): void {
    if (hotspots.value.length > 0) hotspots.value = [];
  }

  function _updateHotspots() {
    const c = deps.getChart();
    // 无成交标记（或都没有 trade_pk）时不做任何坐标换算：热点区必然是空的。
    if (!c || !_clickableMarkers) {
      clearHotspots();
      return;
    }
    const range = _windowRangeMs();
    const next: MarkerHotspot[] = [];
    for (const marker of deps.getMarkers()) {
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
  }

  /** 暴露保护线的像素坐标（E2E 拖拽定位用；坐标相对 `.kline-dom`，格式 `id:x,y;...`）。
   *  - `data-protective-points` 只含可编辑线（拖动锚点）；
   *  - `data-protective-readonly-points` 含只读线（旧 trailing / 策略维护），
   *    仅供 E2E 验证「拖了也不弹确认」。
   *  仅作测试锚点，不参与渲染/交互。 */
  function _updateProtectivePoints() {
    const c = deps.getChart();
    const el = deps.getDom();
    if (!el) return;
    // 无保护线时直接跳过坐标换算（数据集保持为空即可，不必每帧 convertToPixel）
    const rows = deps.getWindowBars();
    const lines = deps.getProtectiveLines().filter((line) => line.trigger_price > 0);
    if (!c || rows.length === 0 || lines.length === 0) {
      if (el.dataset.protectivePoints) el.dataset.protectivePoints = "";
      if (el.dataset.protectiveReadonlyPoints) el.dataset.protectiveReadonlyPoints = "";
      return;
    }
    const firstTs = new Date(rows[0].ts).getTime();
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
    el.dataset.protectiveRevision = String(deps.getProtectiveRevision() ?? 0);
  }

  /** 可视范围/末根变化后的轻量几何更新：调试锚点 + 成交标记热区 + 保护线像素坐标。 */
  function runGeometryUpdate() {
    const range = deps.getChart()?.getVisibleRange();
    const el = deps.getDom();
    if (range && el) {
      el.dataset.visibleFrom = String(range.from);
      el.dataset.visibleTo = String(range.to);
    }
    _updateHotspots();
    _updateProtectivePoints();
  }

  function _runDeferredFullUpdate() {
    deps.applyMarkers();
    if (_pendingStructural) {
      _pendingStructural = false;
      deps.applyPositions();
      deps.applyProtectiveLines();
    }
    runGeometryUpdate();
  }

  /** rAF 合并几何更新：一帧内的多次 onVisibleRangeChange / 末根更新只算一次坐标。 */
  function scheduleGeometryUpdate() {
    if (deps.getPaused()) {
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
      runGeometryUpdate();
    });
  }

  /** 用官方 convertFromPixel 把像素换算成 dataIndex（含 bar 间距/价格轴宽/可视区间）。 */
  function _applyHover(x: number, y: number) {
    const c = deps.getChart();
    const el = deps.getDom();
    if (!c || !el) return;
    const res = c.convertFromPixel([{ x, y }]);
    const pt = (Array.isArray(res) ? res[0] : res) as { dataIndex?: number } | undefined;
    const idx = pt?.dataIndex;
    const rows = deps.getWindowBars();
    if (typeof idx === "number" && Number.isFinite(idx)) {
      // dataIndex 是 klinecharts dataList 索引，与窗口数组同步（分页时一起前插）
      const nextIndex = Math.min(Math.max(Math.round(idx), 0), Math.max(0, rows.length - 1));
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
  function onMouseMove(ev: MouseEvent) {
    // 页面停用/隐藏期间不排 hover 换算（恢复后下一次 mousemove 自然补齐）。
    if (deps.getPaused()) return;
    const el = deps.getDom();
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
  function clearHover() {
    if (_hoverRaf) {
      cancelAnimationFrame(_hoverRaf);
      _hoverRaf = 0;
    }
    _hoverPending = false;
    _hoverPoint = null;
    if (hoverIndex.value !== null) hoverIndex.value = null;
    const el = deps.getDom();
    if (el && el.dataset.hoverIndex !== "-1") el.dataset.hoverIndex = "-1";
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
      else runGeometryUpdate();
      _interactionDirty = false;
      _pendingStructural = false;
    }, INTERACTION_IDLE_MS);
  }

  /** 切周期/换品种/REST 重载：丢弃交互中间态，避免 overlay 永远停在「推迟」分支。 */
  function resetInteraction() {
    if (_idleTimer) {
      clearTimeout(_idleTimer);
      _idleTimer = 0;
    }
    _interacting = false;
    _interactionDirty = false;
    _pendingStructural = false;
    _lastRangeAt = 0;
  }

  function onPointerDown() {
    _enterInteracting();
  }

  function onPointerUp() {
    _scheduleInteractionEnd();
  }

  function onWheel() {
    _enterInteracting();
    _scheduleInteractionEnd();
  }

  /** 窗口结构变化（前插/后加分页）时若正在交互：推迟 overlay/坐标重建。 */
  function deferForInteraction(): boolean {
    if (!_interacting) return false;
    _interactionDirty = true;
    _pendingStructural = true;
    diagOverlayDeferred();
    return true;
  }

  /** 可视范围变化回调的统一入口（含交互帧诊断）。 */
  function onVisibleRangeChange() {
    if (_interacting) {
      // 诊断：交互帧计数与帧间隔（现场判断拖动是否被主线程拖住）；
      // 只统计拖动/缩放期间，程序化的 reset/定位不算
      const now = performance.now();
      diagInteractionFrame(_lastRangeAt > 0 ? now - _lastRangeAt : 0);
      _lastRangeAt = now;
      _interactionDirty = true;
    }
    scheduleGeometryUpdate();
  }

  /** 停用/隐藏 → 取消未执行的几何与 hover rAF；恢复 → 若期间有变化同步补算一次。 */
  function handlePausedChange(paused: boolean) {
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
    runGeometryUpdate();
  }

  function disposeInteraction() {
    resetInteraction();
    if (_geoRaf) cancelAnimationFrame(_geoRaf);
    _geoRaf = 0;
    _geoPending = false;
    _geometryPausedDirty = false;
    if (_hoverRaf) cancelAnimationFrame(_hoverRaf);
    _hoverRaf = 0;
    _hoverPending = false;
    _hoverPoint = null;
    clearHotspots();
  }

  return {
    hoverIndex,
    hotspots,
    setClickableMarkers,
    clearHotspots,
    deferForInteraction,
    scheduleGeometryUpdate,
    runGeometryUpdate,
    updateProtectivePoints: _updateProtectivePoints,
    onVisibleRangeChange,
    resetInteraction,
    onMouseMove,
    clearHover,
    onPointerDown,
    onPointerUp,
    onWheel,
    handlePausedChange,
    disposeInteraction,
  };
}

