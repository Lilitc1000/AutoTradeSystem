/** API 单测共享录制型 fetch：记录每次 url/init，响应由调用方当前 impl 决定。
 *
 *  语义保持：未命中/默认仍由 spec 提供；这里只收敛三个 API spec 完全相同的
 *  `vi.stubGlobal("fetch", …)` 记录骨架，不合并各 spec 的断言与响应分支。
 */

import { vi } from "vitest";

export interface FetchCall {
  url: string;
  init?: RequestInit;
}

export type FetchImpl = (url: string, init?: RequestInit) => Promise<Response>;

export function installRecordingFetch(calls: FetchCall[], currentImpl: () => FetchImpl): void {
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return currentImpl()(url, init);
    }),
  );
}
