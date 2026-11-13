/** 对账状态 API：对齐后端 `GET /api/trading/reconciliation`。
 *
 *  契约（2026-11 后端新增，旧字段全部保留）：
 *  - 旧字段：ok / status / checked_at / diffs / position_diffs / order_diffs /
 *    trade_diffs / warnings / error / source / legacy；
 *  - 新字段：error_class / last_sync_at / last_success_at / retry_count /
 *    next_retry_at / external_orders / external_trades / backfill_stats。
 *
 *  查询作用域（与 positions/trades 同口径）：
 *  - account_id：单账号；
 *  - owner_id：单 owner 聚合（仅管理员）；
 *  - 都不传：后端默认当前用户自有账号；显式 aggregate=true 才扩到全量。
 *
 *  权限真相源是后端：当前实现仅管理员可读，非管理员返回 403。前端只在
 *  admin 上下文请求本接口，避免向普通用户展示必然失败的卡片。
 *
 *  后端字段保持 snake_case 原样；新字段在旧响应中缺失，渲染层必须兜底。
 *  对账查询本身没有写操作——“只看不改”，不存在放行/绕过接口。
 */

import { apiFetch } from "./client";

/** 与后端 `ReconcileFailureClass` 保持一致；未知值由渲染层兜底为 UNKNOWN。 */
export type ReconcileFailureClass =
  | "NONE"
  | "QUERY_UNAVAILABLE"
  | "LOCAL_DB"
  | "LOCAL_REDIS"
  | "SCHEMA_MISMATCH"
  | "CONFIG_ERROR"
  | "BROKER_DIFF"
  | "EXTERNAL_BACKFILL"
  | "UNKNOWN";

/** 后端 status：ready/error/unknown，启动预检失败时为 degraded。 */
export type ReconcileState = "ready" | "degraded" | "error" | "unknown";

/** 外部补账统计（后端可能按需要扩展键，未识别键忽略）。 */
export interface BackfillStatsView {
  orders?: number;
  external_orders?: number;
  trades?: number;
  external_trades?: number;
  [key: string]: number | undefined;
}

/** 单账号对账 payload；聚合响应顶层复用同结构（ok/status 为聚合结论）。 */
export interface AccountReconcileView {
  ok?: boolean | null;
  status?: string | null;
  checked_at?: string | null;
  error?: string | null;
  error_class?: string | null;
  diffs?: string[] | null;
  position_diffs?: string[] | null;
  order_diffs?: string[] | null;
  trade_diffs?: string[] | null;
  warnings?: string[] | null;
  /** 启动预检失败明细（仅全局兼容键）。 */
  failures?: Array<{ error_class?: string | null; message?: string | null }> | null;
  last_sync_at?: string | null;
  last_success_at?: string | null;
  retry_count?: number | null;
  next_retry_at?: string | null;
  external_orders?: number | null;
  external_trades?: number | null;
  backfill_stats?: BackfillStatsView | null;
  account_id?: number | null;
  owner_id?: number | null;
  scope?: string | null;
  aggregate?: boolean | null;
  source?: string | null;
  /** account 键缺失时兼容读取的旧全局键内容。 */
  legacy?: AccountReconcileView | null;
}

/** 单账号响应或按 owner/全量聚合响应。 */
export interface ReconciliationView extends AccountReconcileView {
  /** 聚合视图：key 为账号 id 的字符串；无记录账号为 null。 */
  accounts?: Record<string, AccountReconcileView | null> | null;
}

export interface ReconciliationQuery {
  /** 单账号视图（优先于 ownerId/aggregate）。 */
  accountId?: number | null;
  /** 仅管理员：显式查看他人 owner；null/省略 = 本人。 */
  ownerId?: number | null;
  /** 显式全量聚合；与 ownerId 互斥，调用方不要同时使用。 */
  aggregate?: boolean;
  signal?: AbortSignal;
}

const PATH = "/api/trading/reconciliation";

/** 只读查询：account_id → owner_id → aggregate 的优先级与后端一致。 */
function _queryString(query: ReconciliationQuery): string {
  const params = new URLSearchParams();
  if (query.accountId !== null && query.accountId !== undefined) {
    params.set("account_id", String(query.accountId));
  } else if (query.ownerId !== null && query.ownerId !== undefined) {
    params.set("owner_id", String(query.ownerId));
  } else if (query.aggregate) {
    params.set("aggregate", "true");
  }
  const text = params.toString();
  return text ? `?${text}` : "";
}

async function req<T>(query: ReconciliationQuery): Promise<T> {
  const resp = await apiFetch(`${PATH}${_queryString(query)}`, {
    signal: query.signal,
  });
  if (!resp.ok) {
    const detail = await resp.text();
    // 与其他 API 域同格式；403 的字符串 detail（“仅管理员可查看对账状态”）
    // 由 errorText 提取为中文主文案，API 原文只作调试信息。
    let message = `API /trading/reconciliation -> ${resp.status}: ${detail.slice(0, 200)}`;
    try {
      const body = JSON.parse(detail) as { detail?: unknown };
      if (typeof body.detail === "string") {
        message = body.detail;
      } else if (body.detail && typeof body.detail === "object") {
        const nested = body.detail as { message?: unknown };
        if (typeof nested.message === "string") message = nested.message;
      }
    } catch {
      // 非 JSON 响应保留原文
    }
    throw new Error(message);
  }
  return (await resp.json()) as T;
}

export const reconciliationApi = {
  /** 只读：查询单账号或按 owner/全量聚合的对账状态。 */
  get: (query: ReconciliationQuery = {}) => req<ReconciliationView>(query),
};
