/**
 * md.quotes.batch 解析 Worker（列表页高频批量行情）。
 *
 * 主线程只做两件轻活：SSE 回调把原始 data 字符串 postMessage 给本 Worker、
 * 收到 compact frame 后写 store。JSON.parse / 结构收窄 / 品种过滤 / 内容签名
 * 全部在 Worker 内完成，避免 86 品种整批帧在渲染线程上解析 + 建对象。
 *
 * 协议：
 *  - 请求 `{type:"frame", id, seq, raw, symbols}`；`seq` 是订阅代际，变化即清空
 *    内容签名表（切账号/重建订阅不得沿用旧签名，否则新账号首帧会被误判未变化）；
 *  - 响应 `{type:"frame", id, quotes, keys}`：只含内容真正变化的品种（compact），
 *    `keys` 为该品种本次内容签名，主线程同步后即使 Worker 失效回退主线程解析，
 *    也不会重复追加分时点。
 *
 * 坏帧/非 batch 频道一律返回空对象（不写行情），不抛异常打断后续帧。
 */

import type { QuoteSnapshot } from "../api/market";
import {
  parseQuoteBatch,
  quoteContentKey,
  QUOTE_BATCH_CHANNEL,
} from "../lib/quote_batch";

export interface QuoteBatchWorkerFrameRequest {
  type: "frame";
  id: number;
  seq: number;
  raw: string;
  symbols: string[];
}

export interface QuoteBatchWorkerFrameResponse {
  type: "frame";
  id: number;
  quotes: Record<string, QuoteSnapshot>;
  keys: Record<string, string>;
}

function _isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export interface QuoteBatchParser {
  parse(request: QuoteBatchWorkerFrameRequest): QuoteBatchWorkerFrameResponse;
}

/** 有状态解析器：内容签名按订阅代际（`seq`）隔离，可直接单测。 */
export function createQuoteBatchParser(): QuoteBatchParser {
  let seq = -1;
  const signatures = new Map<string, string>();

  return {
    parse(request: QuoteBatchWorkerFrameRequest): QuoteBatchWorkerFrameResponse {
      const empty: QuoteBatchWorkerFrameResponse = {
        type: "frame",
        id: request.id,
        quotes: {},
        keys: {},
      };
      // 订阅重建/切账号：旧上下文签名不得参与新订阅的内容去重。
      if (request.seq !== seq) {
        seq = request.seq;
        signatures.clear();
      }
      let message: unknown;
      try {
        message = JSON.parse(request.raw);
      } catch {
        return empty;
      }
      if (!_isRecord(message)) return empty;
      if (message.channel !== QUOTE_BATCH_CHANNEL) return empty;
      const frame = parseQuoteBatch(message.payload, request.symbols);
      if (frame === null) return empty;

      const quotes: Record<string, QuoteSnapshot> = {};
      const keys: Record<string, string> = {};
      for (const [symbol, tick] of Object.entries(frame.quotes)) {
        const key = quoteContentKey(tick);
        keys[symbol] = key;
        // 后端一次变化会整批重发 86 品种：内容未变的不回传、不重复写分时点。
        if (signatures.get(symbol) === key) continue;
        signatures.set(symbol, key);
        quotes[symbol] = tick;
      }
      return { type: "frame", id: request.id, quotes, keys };
    },
  };
}

/** Worker 作用域只用到这两个成员；tsconfig 未引入 WebWorker lib。 */
interface QuoteBatchWorkerScope {
  onmessage: ((event: MessageEvent<QuoteBatchWorkerFrameRequest>) => void) | null;
  postMessage: (message: QuoteBatchWorkerFrameResponse) => void;
}

/**
 * 是否真的运行在 Worker 内。
 *
 * ❌ 不能用 `typeof self !== "undefined"`：主线程浏览器与 jsdom 中 `self === window`，
 * 模块被 store import 时会执行本文件并给 `window.onmessage` 赋值，覆盖页面/测试的
 * 全局消息处理器。module worker 禁用 `importScripts`，因此以 `WorkerGlobalScope`
 * 为主判定，`importScripts` 只作 classic worker/旧环境兜底。
 */
function _isWorkerScope(): boolean {
  const scopeCtor = (globalThis as { WorkerGlobalScope?: unknown }).WorkerGlobalScope;
  if (
    typeof self !== "undefined" &&
    typeof scopeCtor === "function" &&
    self instanceof (scopeCtor as unknown as typeof Function)
  ) {
    return true;
  }
  return typeof (globalThis as { importScripts?: unknown }).importScripts === "function";
}

if (_isWorkerScope()) {
  const scope = self as unknown as QuoteBatchWorkerScope;
  const parser = createQuoteBatchParser();
  scope.onmessage = (event) => {
    const request = event.data;
    if (!request || request.type !== "frame") return;
    scope.postMessage(parser.parse(request));
  };
}
