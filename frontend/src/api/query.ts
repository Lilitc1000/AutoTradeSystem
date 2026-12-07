/** 查询串与作用域参数：各 API 域共用，避免重复 URLSearchParams 拼装。
 *
 *  - `queryString` 过滤 null/undefined/空串，保留 0/false；
 *  - `scopeParams` 固定 account_id → owner_id → aggregate 的互斥优先级（与后端一致）。
 */

export type QueryValue = string | number | boolean | null | undefined;

/** 统一查询串：键序即展示顺序；无有效参数时返回空串。 */
export function queryString(params: Record<string, QueryValue>): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === "") continue;
    query.set(key, String(value));
  }
  const text = query.toString();
  return text ? `?${text}` : "";
}

/** account_id → owner_id → aggregate 互斥作用域（与后端裁决顺序一致）。 */
export function scopeParams(
  accountId?: number | null,
  ownerId?: number | null,
  aggregate = false,
): Record<string, string> {
  if (accountId != null) return { account_id: String(accountId) };
  if (ownerId != null) return { owner_id: String(ownerId) };
  if (aggregate) return { aggregate: "true" };
  return {};
}

/** 作用域 + 额外过滤条件：作用域键在前，extra 键序保持调用方顺序。 */
export function scopeQuery(
  accountId?: number | null,
  ownerId?: number | null,
  aggregate = false,
  extra?: Record<string, QueryValue>,
): string {
  return queryString({ ...scopeParams(accountId, ownerId, aggregate), ...(extra ?? {}) });
}
