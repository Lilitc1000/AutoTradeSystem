/**
 * SSE 订阅：对齐后端 /api/stream（白名单频道）。
 *
 * 事件为 data: JSON（{channel, payload}）。W12-A/F-11 起后端拒绝全局交易频道、
 * 作用域频道越权返回 404、Redis 不可用返回 503；EventSource 对非 2xx 只会
 * 静默 fail（readyState=CLOSED）且不暴露状态码，因此这里在 CLOSED 时用一次
 * 轻量 fetch 探测状态码：
 *  - 400/401/403/404：订阅非法/越权，关闭并停止自动重连（retryable=false）；
 *  - 503/其他 5xx/网络错误：保留指数退避重连（retryable=true），并上报错误。
 * 网络抖动时 EventSource 处于 CONNECTING，交给浏览器原生重连，只上报错误。
 */

import { apiFetch } from "./client";
import type { StreamMessage } from "./types";

export type StreamErrorKind = "scope" | "unavailable" | "network";

export interface StreamError {
  kind: StreamErrorKind;
  /** HTTP 状态码；网络层失败（探测不到响应）为 null。 */
  status: number | null;
  /** 可直接展示的中文文案。 */
  message: string;
  /** false = 已停止自动重连，只能由用户手动重试。 */
  retryable: boolean;
}

export interface StreamHandlers {
  /** 已解析消息（详情页 md.tick/md.bar 等低频频道）。 */
  onMessage?: (msg: StreamMessage) => void;
  /** 原始 `data:` 字符串，跳过主线程 JSON.parse（列表高频 batch 交 Worker）。
   *  提供时优先于 `onMessage`；两者不要同时依赖同一条消息。 */
  onRawMessage?: (data: string) => void;
  onError?: (err: StreamError) => void;
  /** 连接建立/恢复：调用方据此清除错误状态。 */
  onOpen?: () => void;
}

/** 探测超时：错误分支才发请求，不能拖住重连节奏。 */
const PROBE_TIMEOUT_MS = 3000;
/** 重连退避上限。 */
const MAX_RETRY_DELAY_MS = 15000;

/** 400/401/403/404 属于“再重试也不会成功”的终止性错误。 */
const NON_RETRYABLE_STATUS = new Set([400, 401, 403, 404]);

function _scopeError(status: number): StreamError {
  const map: Record<number, string> = {
    400: "实时订阅参数无效（400），已停止自动重连；请刷新页面重试，仍失败请联系管理员",
    401: "实时订阅登录已失效（401），请重新登录",
    403: "无权订阅该实时频道（403），已停止自动重连；请确认账号权限或切换回本人账号后重试",
    404: "实时频道不存在或无权访问（404），已停止自动重连；请刷新页面或切换账号后重试",
  };
  return {
    kind: "scope",
    status,
    message: map[status] ?? `实时订阅被拒绝（${status}），已停止自动重连`,
    retryable: false,
  };
}

function _retryableError(status: number | null): StreamError {
  return {
    kind: status === 503 ? "unavailable" : "network",
    status,
    message:
      status === 503
        ? "实时流暂不可用（503），实时连接中断，重试中"
        : "实时连接中断，重试中",
    retryable: true,
  };
}

export function subscribeStream(channels: string[], handlers: StreamHandlers): () => void {
  const url = `/api/stream?channels=${encodeURIComponent(channels.join(","))}`;
  let closed = false;
  let source: EventSource | null = null;
  let retryTimer: ReturnType<typeof setTimeout> | null = null;
  let attempt = 0;
  let probing = false;

  function _closeSource() {
    source?.close();
    source = null;
  }

  function _scheduleRetry() {
    if (closed || retryTimer !== null) return;
    const delay = Math.min(1000 * 2 ** attempt, MAX_RETRY_DELAY_MS);
    attempt += 1;
    retryTimer = setTimeout(() => {
      retryTimer = null;
      _connect();
    }, delay);
  }

  /** 仅错误分支调用：拿响应头即 abort，避免真正挂住一条 SSE 流。 */
  async function _probeStatus(): Promise<number | null> {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS);
    try {
      const resp = await apiFetch(url, {
        method: "GET",
        headers: { Accept: "text/event-stream" },
        signal: controller.signal,
        // SSE 探测自己控制 3s；不能套用常规 15s 默认超时。
        timeoutMs: null,
      });
      controller.abort();
      return resp.status;
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  async function _handleClosed() {
    if (closed || probing) return;
    probing = true;
    try {
      const status = await _probeStatus();
      if (closed) return;
      if (status !== null && NON_RETRYABLE_STATUS.has(status)) {
        // 终止性错误：关掉 EventSource 并不再自动重连。
        closed = true;
        _closeSource();
        handlers.onError?.(_scopeError(status));
        return;
      }
      handlers.onError?.(_retryableError(status));
      _closeSource();
      _scheduleRetry();
    } finally {
      probing = false;
    }
  }

  function _connect() {
    if (closed) return;
    _closeSource();
    const es = new EventSource(url);
    source = es;
    es.onopen = () => {
      if (closed || source !== es) return;
      attempt = 0;
      handlers.onOpen?.();
    };
    es.onmessage = (event: MessageEvent) => {
      // 高频 batch 频道只透传原始字符串，解析交给 Worker/主线程按需处理。
      if (handlers.onRawMessage) {
        handlers.onRawMessage(event.data);
        return;
      }
      try {
        handlers.onMessage?.(JSON.parse(event.data) as StreamMessage);
      } catch {
        // 忽略坏帧（代理缓冲/半包）
      }
    };
    es.onerror = () => {
      if (closed || source !== es) return;
      if (es.readyState === EventSource.CONNECTING) {
        // 浏览器原生重连中：记录错误，不关闭连接。
        handlers.onError?.(_retryableError(null));
        return;
      }
      // CLOSED：服务端拒绝/不可用或浏览器已放弃，需探测状态码决定去留。
      void _handleClosed();
    };
  }

  _connect();

  return () => {
    closed = true;
    if (retryTimer !== null) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    _closeSource();
  };
}
