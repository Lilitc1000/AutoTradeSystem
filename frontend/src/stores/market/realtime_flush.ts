/** 详情页实时帧合并队列：SSE 回调只入队，rAF/100ms 兜底一次性应用。
 *
 *  职责：把 `md.tick` / `md.bar` 高频帧按 symbol/周期合并，避免逐帧触发
 *  quotes/tickSeries/bars 的响应式写入与长任务。业务应用函数由 store 注入。
 *
 *  关键约束：
 *  - final 不能因预算丢弃：超预算时只回填「尚未应用」的 final 与末根，下一帧继续；
 *  - 已应用的帧不得整 entry 回填（会重复应用）；
 *  - 账号切换（epoch 变化）后整批丢弃，识别旧订阅迟到帧。
 */

import type { QuoteSnapshot } from "../../api/market";
import { barIntervalKey, type RealtimeBarPayload } from "../../lib/realtime_bar";
import {
  diagApplied,
  diagDropped,
  diagFlush,
  diagQueued,
} from "../../lib/market_diag";
import {
  isFinalFrame,
  mergePendingBar,
  mergePendingTick,
  pendingBarFrames,
  type PendingBar,
  type PendingTick,
} from "../../lib/realtime_queue";
import {
  REALTIME_FLUSH_BUDGET_MS,
  REALTIME_FLUSH_FALLBACK_MS,
  REALTIME_FLUSH_MAX_ITEMS,
  TICK_SERIES_CAP,
} from "./constants";

export interface RealtimeFlushDeps {
  /** 应用一条 tick（写 quotes + 分时序列，按账号隔离）。 */
  applyTick: (symbol: string, tick: QuoteSnapshot, seriesCap: number) => void;
  /** 应用一根实时 bar（forming 更新末根 / final 追加）。 */
  applyBar: (symbol: string, payload: RealtimeBarPayload) => void;
  /** 当前账号上下文 epoch；flush 期间变化即整批丢弃。 */
  currentEpoch: () => number;
  /** 当前需要实时处理的周期集合（其他周期帧直接丢弃）。 */
  currentIntervals: () => ReadonlySet<string>;
}

export function createRealtimeFlush(deps: RealtimeFlushDeps) {
  let _tickQueue = new Map<string, PendingTick>();
  let _barQueue = new Map<string, PendingBar>();
  let _flushRaf: number | null = null;
  let _flushTimer: number | null = null;
  /** rAF 是原生 API 还是 setTimeout 桥接（无 rAF 环境/测试替身）。 */
  let _flushFrameIsRaf = false;

  function _rafFlush(callback: () => void): number {
    if (typeof requestAnimationFrame === "function") {
      _flushFrameIsRaf = true;
      return requestAnimationFrame(() => callback());
    }
    _flushFrameIsRaf = false;
    return window.setTimeout(callback, 16);
  }

  function _cancelRafFlush(id: number) {
    if (_flushFrameIsRaf && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(id);
      return;
    }
    window.clearTimeout(id);
  }

  function _clearFlushHandles() {
    if (_flushRaf !== null) {
      _cancelRafFlush(_flushRaf);
      _flushRaf = null;
    }
    if (_flushTimer !== null) {
      window.clearTimeout(_flushTimer);
      _flushTimer = null;
    }
  }

  function _queuedCount(): number {
    return _tickQueue.size + _barQueue.size;
  }

  /** 入队后安排一次 flush：优先 rAF（与渲染同帧），100ms 定时器兜底后台标签页。 */
  function _scheduleRealtimeFlush() {
    diagQueued(_queuedCount());
    if (_flushRaf !== null || _flushTimer !== null) return;
    _flushRaf = _rafFlush(flushRealtimeQueue);
    _flushTimer = window.setTimeout(flushRealtimeQueue, REALTIME_FLUSH_FALLBACK_MS);
  }

  /** 丢弃待 flush 帧与句柄（stopWatch/切账号/重建订阅）：旧上下文帧不得写进新上下文。 */
  function clear() {
    _clearFlushHandles();
    _tickQueue = new Map();
    _barQueue = new Map();
    diagQueued(0);
  }

  function enqueueTick(symbol: string, tick: QuoteSnapshot) {
    const result = mergePendingTick(_tickQueue.get(symbol), tick, Date.now());
    _tickQueue.set(symbol, result.entry);
    if (result.dropped > 0) diagDropped(result.dropped);
    _scheduleRealtimeFlush();
  }

  function enqueueBar(symbol: string, payload: RealtimeBarPayload) {
    // 迟到/串线的其他品种帧：不进入队列。
    if (typeof payload.symbol === "string" && payload.symbol !== symbol) {
      diagDropped();
      return;
    }
    const interval = barIntervalKey(payload.interval_minutes);
    if (interval === null) {
      diagDropped();
      return;
    }
    // 需求：只处理当前图表周期 + 分时依赖的 1m/5m；其他周期切回时由 REST 加载。
    if (!deps.currentIntervals().has(interval)) {
      diagDropped(1, true);
      return;
    }
    const key = `${symbol}@${interval}`;
    const result = mergePendingBar(_barQueue.get(key), payload, Date.now());
    _barQueue.set(key, result.entry);
    if (result.dropped > 0) diagDropped(result.dropped);
    _scheduleRealtimeFlush();
  }

  /**
   * 应用队列内累积的实时帧（rAF/100ms 定时器或测试显式调用）。
   *
   * 预算：单次最多 `REALTIME_FLUSH_MAX_ITEMS` 帧或 `REALTIME_FLUSH_BUDGET_MS` 同步耗时；
   * 超出时丢弃 forming/旧帧，只把 final 与末根回填到下一帧，防止长任务卡住交互。
   *
   * `force=true`：离页/停订阅前的有界强制 flush。忽略帧数与耗时预算，一次性应用
   * 队列内全部必须帧（每个 key 的 final 列表 + 末根，tick 每品种一条）；队列条目数
   * 由订阅品种/周期上限约束，因此仍是有界的。用于避免「固定轮数后 stopWatch 把
   * 顺延的 final 清掉」。
   */
  function flushRealtimeQueue(force = false) {
    _clearFlushHandles();
    if (_tickQueue.size === 0 && _barQueue.size === 0) {
      diagQueued(0);
      return;
    }
    const startedAt = Date.now();
    const epoch = deps.currentEpoch();
    const ticks = _tickQueue;
    const bars = _barQueue;
    _tickQueue = new Map();
    _barQueue = new Map();
    diagQueued(0);
    let lag = 0;
    let applied = 0;

    // 窗口内发生账号切换（watch flush:"sync"）：整批丢弃，不写新上下文。
    if (epoch !== deps.currentEpoch()) return;

    for (const [symbol, entry] of ticks) {
      lag = Math.max(lag, startedAt - entry.at);
      deps.applyTick(symbol, entry.tick, TICK_SERIES_CAP);
      applied += 1;
      diagApplied();
    }

    // final 优先应用（定稿不能因预算丢弃），其次末根。
    const jobs: Array<{ key: string; symbol: string; payload: RealtimeBarPayload }> = [];
    for (const [key, entry] of bars) {
      lag = Math.max(lag, startedAt - entry.latestAt);
      const symbol = key.slice(0, key.indexOf("@"));
      for (const payload of pendingBarFrames(entry)) {
        jobs.push({ key, symbol, payload });
      }
    }
    jobs.sort(
      (left, right) =>
        Number(isFinalFrame(right.payload)) - Number(isFinalFrame(left.payload)),
    );

    // 只回填「尚未应用」的那部分帧：final 全部保留（同 key 可能连续定稿多根），
    // 末根也保留；已应用的帧不能整 entry 再塞回队列，否则下一轮会重复应用。
    const deferred = new Map<
      string,
      { latest: RealtimeBarPayload | null; latestAt: number; finals: RealtimeBarPayload[] }
    >();
    for (const job of jobs) {
      const overBudget =
        !force &&
        (applied >= REALTIME_FLUSH_MAX_ITEMS ||
          Date.now() - startedAt >= REALTIME_FLUSH_BUDGET_MS);
      if (overBudget) {
        // final 与末根顺延到下一帧；其余（forming/旧帧）直接丢弃并计数。
        const entry = bars.get(job.key);
        if (entry === undefined) {
          diagDropped();
          continue;
        }
        if (job.payload === entry.latest) {
          let pending = deferred.get(job.key);
          if (pending === undefined) {
            pending = { latest: null, latestAt: entry.latestAt, finals: [] };
            deferred.set(job.key, pending);
          }
          pending.latest = job.payload;
          continue;
        }
        if (isFinalFrame(job.payload)) {
          let pending = deferred.get(job.key);
          if (pending === undefined) {
            pending = { latest: null, latestAt: entry.latestAt, finals: [] };
            deferred.set(job.key, pending);
          }
          pending.finals.push(job.payload);
          continue;
        }
        diagDropped();
        continue;
      }
      deps.applyBar(job.symbol, job.payload);
      applied += 1;
      diagApplied();
    }
    if (deferred.size > 0) {
      for (const [key, pending] of deferred) {
        const entry = bars.get(key);
        if (entry === undefined) continue;
        // latest 未进入 deferred 说明它已在预算内应用；用原末根占位可保留 finals 队列
        // （pendingBarFrames 会按 ts 去重，重复末根是幂等的）。
        _barQueue.set(key, {
          latest: pending.latest ?? entry.latest,
          latestAt: pending.latestAt,
          finals: pending.finals,
        });
      }
      // 剩余必须帧（final/末根）顺延到下一帧，不让它们等到下一次 SSE 帧。
      _scheduleRealtimeFlush();
    }

    diagFlush(Date.now() - startedAt, lag);
  }

  /** 是否仍有待应用的实时帧（诊断/测试）；离页前用 `flushRealtime(true)` 一次清干净。 */
  function hasPendingRealtime(): boolean {
    return _tickQueue.size > 0 || _barQueue.size > 0;
  }

  /** 切周期后丢弃不再需要的周期帧（不重建 SSE）。 */
  function retainIntervals(next: ReadonlySet<string>) {
    for (const key of [..._barQueue.keys()]) {
      const interval = key.slice(key.indexOf("@") + 1);
      if (next.has(interval)) continue;
      _barQueue.delete(key);
      diagDropped(1, true);
    }
    diagQueued(_queuedCount());
  }

  return {
    enqueueTick,
    enqueueBar,
    flush: flushRealtimeQueue,
    hasPendingRealtime,
    clear,
    retainIntervals,
  };
}
