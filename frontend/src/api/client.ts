/** REST 客户端：对齐后端 trading router（Decimal 以 str 传输，前端原样展示）。
 *  P0：credentials: "include"——httpOnly cookie 会话随请求携带。
 *  P2-03：所有 api/*.ts 的 fetch 统一走 apiFetch——默认 15s 超时、支持调用方
 *  AbortSignal；长请求（回测扫描/上传）按调用传 LONG_REQUEST_TIMEOUT_MS 或 null 豁免。
 *  超时/取消抛中文 Error（ApiTimeoutError/ApiAbortError），不把 API 原文暴露给用户。
 *  订单域（列表/当前挂单/撤单/改单）在 api/orders.ts，含写操作与 detail 解析。 */

import type { AccountSummary, HeartbeatEntry, Position, Trade } from "./types";

export interface PositionsResponse {
  positions: Position[];
  /** R-26：分页元信息；`local_positions`/`broker_positions` 仍为全量诊断视图。 */
  total?: number;
  page?: number;
  limit?: number;
  local_positions: Position[];
  broker_positions: Position[];
  source: "LOCAL" | "BROKER";
  broker_available: boolean;
  broker_ok: boolean;
  broker_checked_at: string | null;
  account_id: number | null;
  /** P2-01：默认 scope=self；owner_id 为显式 owner 视图。 */
  owner_id?: number | null;
  scope?: "self" | "owner" | "account" | "aggregate";
  /** 只有显式 aggregate=true 才为真（admin 身份不再隐含全量）。 */
  aggregate?: boolean;
}

const BASE = "/api";

/** 默认超时：常驻/轮询类请求超过该值视为网络异常，避免页面永久 loading。 */
export const DEFAULT_TIMEOUT_MS = 15_000;
/** 长请求（连接测试/上传/策略编译）：显式放宽，但仍保留兜底超时。 */
export const LONG_REQUEST_TIMEOUT_MS = 60_000;

/** 超时错误：文案面向用户，不携带 URL/API 原文；调试信息放属性而非 message。 */
export class ApiTimeoutError extends Error {
  readonly path: string;
  readonly timeoutMs: number;

  constructor(path: string, timeoutMs: number) {
    const seconds = Number.isInteger(timeoutMs / 1000)
      ? String(timeoutMs / 1000)
      : (timeoutMs / 1000).toFixed(1);
    super(`请求超时（${seconds} 秒），请检查网络后重试；提交类操作请先刷新确认结果`);
    this.name = "ApiTimeoutError";
    this.path = path;
    this.timeoutMs = timeoutMs;
  }
}

/** 调用方主动取消（组件卸载/切换账号/登出作废在途请求）：不是故障，不提示重试。 */
export class ApiAbortError extends Error {
  readonly path: string;

  constructor(path: string) {
    super("请求已取消");
    this.name = "ApiAbortError";
    this.path = path;
  }
}

export interface ApiFetchOptions {
  method?: string;
  /** 自动 JSON 序列化；undefined 表示无请求体。 */
  body?: unknown;
  signal?: AbortSignal;
  /** 毫秒；null = 不设客户端超时（SSE 探测/长任务豁免）。 */
  timeoutMs?: number | null;
  headers?: HeadersInit;
}

function _headers(body: unknown, headers?: HeadersInit): HeadersInit | undefined {
  if (body === undefined) return headers;
  const merged = new Headers(headers);
  if (!merged.has("Content-Type")) merged.set("Content-Type", "application/json");
  return merged;
}

/** 统一 fetch 入口：cookie 会话 + 默认超时 + 调用方取消。
 *  内部 AbortController 同时响应超时与外部 signal，确保两种取消都能中断底层请求。 */
export async function apiFetch(path: string, options: ApiFetchOptions = {}): Promise<Response> {
  const {
    method = "GET",
    body,
    signal,
    timeoutMs = DEFAULT_TIMEOUT_MS,
    headers,
  } = options;
  const controller = new AbortController();
  let timedOut = false;
  let timer: ReturnType<typeof setTimeout> | undefined;

  const onExternalAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", onExternalAbort, { once: true });
  }
  if (timeoutMs !== null && Number.isFinite(timeoutMs) && timeoutMs > 0) {
    timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);
  }

  try {
    return await fetch(path, {
      method,
      credentials: "include",
      headers: _headers(body, headers),
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
  } catch (e) {
    if (timedOut) throw new ApiTimeoutError(path, timeoutMs as number);
    // 外部取消优先于底层 DOMException 文案：统一成中文“请求已取消”。
    if (signal?.aborted) throw new ApiAbortError(path);
    throw e;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
    signal?.removeEventListener("abort", onExternalAbort);
  }
}

export interface ApiRequestOptions extends ApiFetchOptions {
  /** 非 2xx 错误解析；各域保留自己的 detail 规则（字符串/数组/对象）。 */
  parseError?: (status: number, text: string) => Error;
}

function _defaultParseError(path: string): (status: number, text: string) => Error {
  return (status, text) => new Error(`API ${path} -> ${status}: ${text.slice(0, 200)}`);
}

/** fetch + JSON 解析 + 非 2xx 抛错；错误解析可由调用方覆盖。 */
export async function apiRequest<T>(
  path: string,
  options: ApiRequestOptions = {},
): Promise<T> {
  const { parseError, ...fetchOptions } = options;
  const resp = await apiFetch(path, fetchOptions);
  if (!resp.ok) {
    const text = await resp.text();
    throw (parseError ?? _defaultParseError(path))(resp.status, text);
  }
  return (await resp.json()) as T;
}

async function get<T>(path: string): Promise<T> {
  const resp = await apiFetch(`${BASE}${path}`);
  if (!resp.ok) {
    throw new Error(`API ${path} -> ${resp.status} ${resp.statusText}`);
  }
  return (await resp.json()) as T;
}

/** 列表查询作用域：account_id 单账号 / owner_id 单 owner（仅 admin）/ 都不传=自有。 */
function _scopeQuery(
  accountId?: number | null,
  ownerId?: number | null,
  aggregate = false,
  extra?: Record<string, string>,
): string {
  const query = new URLSearchParams();
  if (accountId != null) query.set("account_id", String(accountId));
  else if (ownerId != null) query.set("owner_id", String(ownerId));
  else if (aggregate) query.set("aggregate", "true");
  for (const [key, value] of Object.entries(extra ?? {})) query.set(key, value);
  const text = query.toString();
  return text ? `?${text}` : "";
}

export const api = {
  /** 持仓：默认 page=1/limit=20；传 page/limit 时响应带 total。 */
  positions: (
    accountId?: number | null,
    ownerId?: number | null,
    aggregate = false,
    page?: number,
    limit?: number,
  ) =>
    get<PositionsResponse>(
      `/trading/positions${_scopeQuery(
        accountId,
        ownerId,
        aggregate,
        {
          ...(page != null ? { page: String(page) } : {}),
          ...(limit != null ? { limit: String(limit) } : {}),
        },
      )}`,
    ),
  trades: (accountId?: number | null, ownerId?: number | null, aggregate = false) =>
    get<{ trades: Trade[] }>(`/trading/trades${_scopeQuery(accountId, ownerId, aggregate)}`),
  accountSummary: (accountId?: number | null, ownerId?: number | null, aggregate = false) =>
    get<AccountSummary>(
      `/trading/account-summary${_scopeQuery(accountId, ownerId, aggregate)}`,
    ),
  heartbeat: () => get<{ heartbeats: Record<string, HeartbeatEntry | null> }>("/trading/heartbeat"),
  healthz: () => get<Record<string, unknown>>("/healthz"),
};
