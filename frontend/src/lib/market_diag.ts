/** 详情页实时行情链路的现场诊断计数（F12 直接看 `window.__ATS_MARKET_DIAG__`）。
 *
 * 目的：夜盘高频 tick 时，用户/值班能当场判断「是收得太多、合并太少，还是主线程被拖住」：
 *  - `received`：SSE 回调收到的帧数（md.tick + md.bar）；
 *  - `applied`：真正进入 store 合并逻辑的帧数（合并后通常远小于 received）；
 *  - `dropped`：入队覆盖/乱序旧帧/预算丢弃的帧数；
 *  - `droppedInterval`：其中因「不是当前图表周期，也不是分时依赖的 1m/5m」被丢弃的帧数；
 *  - `lastFlushMs`：最近一次合并 flush 的同步耗时；
 *  - `maxLag`：帧从入队到被应用的累计最大延迟（ms）——判断主线程是否被拖住；
 *  - `flushes` / `queued`：flush 次数与当前待处理帧数。
 *
 * 图表交互降载（2026-11-18）追加：
 *  - `interactionFrames`：经 rAF 合并处理的可视范围变化帧数（拖动/缩放期间计数）；
 *  - `maxFrameGap`：相邻两个可视范围帧的最大间隔（ms）——判断拖动时是否掉帧；
 *  - `overlayDeferred`：交互期间被推迟的 overlay/热区重算次数（松手后补算一次）。
 *
 * 行情中心列表分批刷新（2026-11-19）追加：
 *  - `listFrames`：批量行情 flush 已执行的帧数（每帧最多应用 16–32 个品种）；
 *  - `listFlushMs`：最近一次批量 flush 帧的同步耗时（ms）——判断单帧是否过长；
 *  - `listPending`：当前仍待应用（顺延到下一帧）的品种数——为 0 表示价格已全部落地。
 *
 * ❌ 不要把计数放进 pinia state：任何组件 computed 依赖它都会让「统计」本身产生渲染开销，
 *    而且 F12 需要稳定的对象引用。这里只在 window 上挂一个长期存活的可变对象。
 */
export const MARKET_DIAG_KEY = "__ATS_MARKET_DIAG__";

export interface MarketDiag {
  received: number;
  applied: number;
  dropped: number;
  droppedInterval: number;
  lastFlushMs: number;
  maxLag: number;
  flushes: number;
  queued: number;
  interactionFrames: number;
  maxFrameGap: number;
  overlayDeferred: number;
  listFrames: number;
  listFlushMs: number;
  listPending: number;
}

/** 单例：reset 只清零字段，不替换对象引用（F12 里展开的引用始终有效）。 */
const _state: MarketDiag = {
  received: 0,
  applied: 0,
  dropped: 0,
  droppedInterval: 0,
  lastFlushMs: 0,
  maxLag: 0,
  flushes: 0,
  queued: 0,
  interactionFrames: 0,
  maxFrameGap: 0,
  overlayDeferred: 0,
  listFrames: 0,
  listFlushMs: 0,
  listPending: 0,
};

type DiagWindow = Window & { [MARKET_DIAG_KEY]?: MarketDiag };

function _publish(): void {
  if (typeof window === "undefined") return;
  (window as DiagWindow)[MARKET_DIAG_KEY] = _state;
}

_publish();

/** 当前诊断对象（只读使用；不要写字段）。 */
export function marketDiag(): MarketDiag {
  return _state;
}

/** 测试/重新进入详情页时清零（window 上仍是同一对象）。 */
export function resetMarketDiag(): void {
  _state.received = 0;
  _state.applied = 0;
  _state.dropped = 0;
  _state.droppedInterval = 0;
  _state.lastFlushMs = 0;
  _state.maxLag = 0;
  _state.flushes = 0;
  _state.queued = 0;
  _state.interactionFrames = 0;
  _state.maxFrameGap = 0;
  _state.overlayDeferred = 0;
  _state.listFrames = 0;
  _state.listFlushMs = 0;
  _state.listPending = 0;
  _publish();
}

/** SSE 回调收到一帧（tick/bar 都算；即使随后被周期过滤丢弃也已收到）。 */
export function diagReceived(count = 1): void {
  _state.received += count;
}

/** 一帧真正进入合并逻辑（`_applyTick`/`_applyBar` 被调用）。 */
export function diagApplied(count = 1): void {
  _state.applied += count;
}

/** 丢弃帧：入队覆盖、乱序旧帧、预算超限；`interval` 标记周期过滤。 */
export function diagDropped(count = 1, interval = false): void {
  _state.dropped += count;
  if (interval) _state.droppedInterval += count;
}

/** 当前待 flush 帧数（诊断用，非响应式）。 */
export function diagQueued(count: number): void {
  _state.queued = count;
}

/** 一次 flush 结束：记录耗时与入队到应用的最大延迟。 */
export function diagFlush(elapsedMs: number, maxLagMs: number): void {
  _state.flushes += 1;
  _state.lastFlushMs = elapsedMs;
  if (maxLagMs > _state.maxLag) _state.maxLag = maxLagMs;
}

/** 一次可视范围变化帧：只在图表 rAF 合并入口调用，`gapMs` 为与上一帧的间隔。 */
export function diagInteractionFrame(gapMs: number): void {
  _state.interactionFrames += 1;
  if (gapMs > _state.maxFrameGap) _state.maxFrameGap = gapMs;
}

/** 交互（拖动/缩放）期间被推迟的 overlay/热区重算次数。 */
export function diagOverlayDeferred(count = 1): void {
  _state.overlayDeferred += count;
}

/** 列表批量 flush 的一帧结束：记录耗时与仍待应用的品种数。 */
export function diagListFlush(elapsedMs: number, pending: number): void {
  _state.listFrames += 1;
  _state.listFlushMs = elapsedMs;
  _state.listPending = pending;
}

/** 列表批量队列的待应用品种数（入队/清空时同步，不必等下一帧）。 */
export function diagListPending(pending: number): void {
  _state.listPending = pending;
}
