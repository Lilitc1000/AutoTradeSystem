/** 域 API 共享请求层：统一走 client.apiRequest，收敛各域重复的 fetch/错误解析。
 *
 *  设计目的（G-01-F1）：
 *  - 域文件只声明 BASE 与 detail 规则，不再各写一份 `req()`；
 *  - 错误文案模板、截断长度、FastAPI detail 提取策略集中维护；
 *  - 结构化错误域（策略/平仓任务）通过 `parseError` 工厂保留自己的 Error 子类。
 */

import { apiRequest } from "./client";

export { queryString, scopeParams, scopeQuery, type QueryValue } from "./query";

export type ApiErrorDetailMode = "none" | "string" | "message";

export interface ApiErrorOptions {
  /** 错误文案里展示的路径；缺省 = 调用方传入的域内相对 path。 */
  displayPath?: string;
  /** 原文截断长度；缺省 200（各域历史文案 200/300 两种）。 */
  limit?: number;
  /** detail 提取策略：none 保留 `API ...` 模板；string 直出 detail；message 兼容对象 message。 */
  detail?: ApiErrorDetailMode;
}

/** 各域共享错误构造：保留原模板，同时按需提取 FastAPI detail。 */
export function apiError(
  path: string,
  status: number,
  text: string,
  options: ApiErrorOptions = {},
): Error {
  const limit = options.limit ?? 200;
  let message = `API ${options.displayPath ?? path} -> ${status}: ${text.slice(0, limit)}`;
  const mode = options.detail ?? "none";
  if (mode !== "none") {
    try {
      const body = JSON.parse(text) as { detail?: unknown };
      if (typeof body.detail === "string") {
        message = body.detail;
      } else if (mode === "message" && body.detail && typeof body.detail === "object") {
        const nested = body.detail as { message?: unknown };
        if (typeof nested.message === "string") message = nested.message;
      }
    } catch {
      // 非 JSON 响应保留 API 模板
    }
  }
  return new Error(message);
}

export interface ApiRequesterOptions {
  /** 错误文案固定路径（如后端域路径不含查询串的场景）；优先于 displayBase。 */
  displayPath?: string;
  /** 错误文案路径前缀（如 BASE）；缺省用域内相对 path。 */
  displayBase?: string;
  /** 原文截断长度；缺省 200。 */
  limit?: number;
  /** detail 提取策略；缺省 none（保留模板）。 */
  detail?: ApiErrorDetailMode;
  /** 自定义错误构造（结构化错误域用）；返回值按 path 生成 parseError。 */
  parseError?: (path: string) => (status: number, text: string) => Error;
}

export interface ApiRequestCallOptions {
  signal?: AbortSignal;
  timeoutMs?: number | null;
}

/** 按域创建 request 函数：调用形态保持 method/path/body/options。 */
export function createApiRequester(
  base: string,
  options: ApiRequesterOptions = {},
): <T>(
  method: string,
  path: string,
  body?: unknown,
  callOptions?: ApiRequestCallOptions,
) => Promise<T> {
  const { displayPath, displayBase, limit, detail, parseError } = options;
  return function request<T>(
    method: string,
    path: string,
    body?: unknown,
    callOptions: ApiRequestCallOptions = {},
  ): Promise<T> {
    return apiRequest<T>(`${base}${path}`, {
      method,
      body,
      signal: callOptions.signal,
      timeoutMs: callOptions.timeoutMs,
      parseError: parseError
        ? parseError(path)
        : (status, text) =>
            apiError(path, status, text, {
              displayPath:
                displayPath ?? (displayBase !== undefined ? `${displayBase}${path}` : undefined),
              limit,
              detail,
            }),
    });
  };
}
