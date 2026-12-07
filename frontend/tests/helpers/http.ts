/** 单测共享 HTTP 替身：JSON 响应与按路由分发的 fetch stub 工厂。
 *
 *  语义保持：
 *  - `jsonResponse` 统一用原生 Response（status/ok/headers/text 行为与真实 fetch 一致）；
 *    轻量 fake 对象的 `ok` 恒真等差异已核查，测试只读取 json/text。
 *  - 各 spec 的 fetch 路由表语义不同（顺序、挂起、按 method 分支），不硬合并；
 *    公共的分发骨架收敛到 `createFetchStub`，具体路由由调用方以数组声明。
 */

export function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

export interface FetchStubContext {
  input: RequestInfo | URL;
  url: string;
  /** 相对 URL 也能得到 pathname（以本地占位 origin 解析）。 */
  pathname: string;
  method: string;
  init?: RequestInit;
}

/** 返回 undefined 表示未命中，继续尝试下一条路由。 */
export type FetchStubRoute = (
  ctx: FetchStubContext,
) => Response | Promise<Response> | undefined;

export interface FetchStubOptions {
  /** 每次请求进入路由前回调（用于记录 url/method/body 等调用事实）。 */
  onRequest?: (ctx: FetchStubContext) => void;
}

/** 把路由数组组合成 fetch 替身；未命中统一返回 `{}`，与原各 spec 兜底一致。 */
export function createFetchStub(
  routes: FetchStubRoute[],
  options: FetchStubOptions = {},
): (input: RequestInfo | URL, init?: RequestInit) => Promise<Response> {
  return async (input, init) => {
    const url = String(input);
    const pathname = new URL(url, "http://127.0.0.1").pathname;
    const ctx: FetchStubContext = { input, url, pathname, method: init?.method ?? "GET", init };
    options.onRequest?.(ctx);
    for (const route of routes) {
      const response = await route(ctx);
      if (response !== undefined) return response;
    }
    return jsonResponse({});
  };
}
