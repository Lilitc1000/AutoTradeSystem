/** 行情批量帧解析 Worker 的生命周期与主线程回退。
 *
 *  职责：列表页 `md.quotes.batch` 原始帧优先交给 Worker 解析；Worker 不可用/
 *  初始化失败/超时后从当前帧起永久回退主线程，保证行情不丢。
 *
 *  关键约束：
 *  - 切订阅/切账号/离页必须 terminate，迟到响应不得写回新上下文；
 *  - 帧与响应用 seq/epoch 双重校验，旧订阅的 compact frame 一律丢弃；
 *  - 超时会先把所有在途帧按到达顺序交主线程，再停用 Worker。
 */

import type { QuoteSnapshot } from "../../api/market";
import type {
  QuoteBatchWorkerFrameRequest,
  QuoteBatchWorkerFrameResponse,
} from "../../workers/quoteBatch.worker";
import { QUOTE_WORKER_TIMEOUT_MS } from "./constants";

/** batch 帧等待 Worker 响应的上下文：超时/错误时用它回退主线程解析。 */
interface QuoteWorkerPending {
  raw: string;
  symbols: string[];
  watch: ReadonlySet<string>;
  seq: number;
  epoch: number;
  timer: number;
}

export interface QuoteWorkerDeps {
  /** 主线程解析一帧原始 SSE data（Worker 不可用/失效/超时的 fallback 路径）。 */
  handleRaw: (
    raw: string,
    symbols: readonly string[],
    watch: ReadonlySet<string>,
    seq: number,
    epoch: number,
  ) => void;
  /** 应用 Worker 返回的已解析行情。 */
  applyQuotes: (
    quotes: Record<string, QuoteSnapshot>,
    watch: ReadonlySet<string>,
    keys?: Record<string, string>,
  ) => void;
  currentBulkSeq: () => number;
  currentEpoch: () => number;
}

export function createQuoteWorker(deps: QuoteWorkerDeps) {
  /** batch 解析 Worker（列表页高频帧）。不可用/初始化失败/超时后回退主线程；
   *  切订阅/切账号/离页必须 terminate，迟到响应不得写回新上下文。 */
  let _quoteWorker: Worker | null = null;
  let _quoteWorkerBroken = false;
  let _quoteWorkerRequestId = 0;
  let _quoteWorkerPending = new Map<number, QuoteWorkerPending>();

  /** 释放 Worker 与全部在途请求（离页/切账号/重建订阅）；不解析 pending。 */
  function dispose() {
    const worker = _quoteWorker;
    _quoteWorker = null;
    if (worker !== null) {
      // 先摘回调再 terminate：terminate 可能同步触发 error，不得重复回退。
      worker.onmessage = null;
      worker.onerror = null;
      worker.terminate();
    }
    for (const pending of _quoteWorkerPending.values()) {
      window.clearTimeout(pending.timer);
    }
    _quoteWorkerPending = new Map();
  }

  /** Worker 失效：停用并把所有在途帧按到达顺序交主线程解析（行情不丢）。 */
  function fail() {
    const pending = [..._quoteWorkerPending.values()];
    dispose();
    _quoteWorkerBroken = true;
    for (const item of pending) {
      deps.handleRaw(item.raw, item.symbols, item.watch, item.seq, item.epoch);
    }
  }

  function _onWorkerMessage(event: MessageEvent) {
    const data = event.data as QuoteBatchWorkerFrameResponse | undefined;
    if (!data || data.type !== "frame") return;
    const pending = _quoteWorkerPending.get(data.id);
    // 已超时/已停止：迟到响应不得写回（该帧已由主线程解析或已随订阅丢弃）。
    if (pending === undefined) return;
    _quoteWorkerPending.delete(data.id);
    window.clearTimeout(pending.timer);
    if (pending.seq !== deps.currentBulkSeq() || pending.epoch !== deps.currentEpoch()) return;
    deps.applyQuotes(data.quotes ?? {}, pending.watch, data.keys);
  }

  /** 有 Worker 时把原始帧交给它；否则主线程解析。超时从当前帧起永久回退。 */
  function postFrame(
    raw: string,
    symbols: readonly string[],
    watch: ReadonlySet<string>,
    seq: number,
    epoch: number,
  ) {
    const worker = _quoteWorker;
    if (worker === null) {
      deps.handleRaw(raw, symbols, watch, seq, epoch);
      return;
    }
    const id = ++_quoteWorkerRequestId;
    const request: QuoteBatchWorkerFrameRequest = {
      type: "frame",
      id,
      seq,
      raw,
      symbols: [...symbols],
    };
    const timer = window.setTimeout(() => {
      if (!_quoteWorkerPending.has(id)) return;
      // Worker 卡住：本帧及其之前所有在途帧回退主线程，之后全部走主线程。
      fail();
    }, QUOTE_WORKER_TIMEOUT_MS);
    _quoteWorkerPending.set(id, {
      raw,
      symbols: [...symbols],
      watch,
      seq,
      epoch,
      timer,
    });
    try {
      worker.postMessage(request);
    } catch {
      // 结构化克隆/已终止：同样按 fallback 解析，不得丢这一帧。
      fail();
    }
  }

  /** 初始化 batch 解析 Worker；不可用/已失效返回 false（调用方走主线程）。 */
  function start(): boolean {
    if (typeof Worker === "undefined" || _quoteWorkerBroken) return false;
    try {
      const worker = new Worker(
        new URL("../../workers/quoteBatch.worker.ts", import.meta.url),
        { type: "module" },
      );
      worker.onmessage = _onWorkerMessage;
      worker.onerror = () => fail();
      _quoteWorker = worker;
      return true;
    } catch {
      _quoteWorker = null;
      return false;
    }
  }

  /** 新订阅允许重新尝试 Worker（上一轮可能因瞬时错误被停用）。 */
  function resetBroken() {
    _quoteWorkerBroken = false;
  }

  return { start, dispose, fail, postFrame, resetBroken };
}
