/** 用户偏好 API（per-user 跨设备同步）：读取全部偏好、写入单键。
 *
 *  契约：GET /api/preferences → `{ preferences: { <key>: unknown } }`；
 *  PUT /api/preferences/{key} → body `{ value }`，后端按白名单键 upsert（indicator_params 等）。
 *  本域只负责传输，不做结构校验：指标参数等由调用方按自身类型收窄。
 *  非 2xx 抛 Error（统一模板）；调用方可按需静默回退本地缓存。
 */

import { createApiRequester } from "./request";

interface PreferencesResponse {
  preferences: Record<string, unknown>;
}

/** 偏好域 request：错误文案保留完整 /api 前缀，便于排查。 */
const req = createApiRequester("/api", { displayBase: "/api" });

export const preferencesApi = {
  /** 当前用户全部偏好。 */
  getAll: () => req<PreferencesResponse>("GET", "/preferences"),
  /** 写入单个偏好键；value 为任意 JSON 值（键的合法性由后端校验）。 */
  set: (key: string, value: unknown) =>
    req<{ ok: boolean; key: string }>("PUT", `/preferences/${encodeURIComponent(key)}`, { value }),
};
