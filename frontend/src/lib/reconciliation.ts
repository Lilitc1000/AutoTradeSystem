/** 对账状态展示纯函数（只读可观测性，不参与任何交易门控）。
 *
 *  后端 `error_class` / `status` 是稳定字符串，前端只做中文映射与缺失兜底：
 *  - ready/degraded/error/unknown 四态；旧响应无 status 时按 ok 回退；
 *  - 未知 error_class 不直出英文，统一兜底“未知故障”；
 *  - 0 是有效的补账计数，只有缺失才显示“--”，不能用 0 冒充未知；
 *  - 本文件不提供任何“放行/忽略对账”能力，fail-closed 判定只在后端。
 *
 *  纯函数不依赖 Vue/DOM，单测直接覆盖。
 */

import type {
  AccountReconcileView,
  BackfillStatsView,
  ReconcileFailureClass,
  ReconcileState,
  ReconciliationView,
} from "../api/reconciliation";

const FAILURE_LABELS: Record<ReconcileFailureClass, string> = {
  NONE: "无故障",
  QUERY_UNAVAILABLE: "柜台查询不可用",
  LOCAL_DB: "本地数据库异常",
  LOCAL_REDIS: "本地状态存储异常",
  SCHEMA_MISMATCH: "数据库结构不一致",
  CONFIG_ERROR: "账号配置错误",
  BROKER_DIFF: "柜台与本地存在差异",
  EXTERNAL_BACKFILL: "已补录外部委托/成交",
  UNKNOWN: "未知故障",
};

/** 下一步指引：错误文案必须回答“下一步怎么办”（V19）。 */
const FAILURE_HINTS: Record<ReconcileFailureClass, string | null> = {
  NONE: null,
  QUERY_UNAVAILABLE:
    "柜台会话或查询不可用，系统会按退避节奏自动重试；恢复前请勿依赖本地持仓/委托数据下单。",
  LOCAL_DB:
    "本地数据库查询/写入异常，系统会自动重试；请检查数据库服务，恢复前交易门控保持关闭。",
  LOCAL_REDIS:
    "本地状态存储读写异常，系统会自动重试；恢复前交易门控保持关闭，请联系管理员检查服务。",
  SCHEMA_MISMATCH:
    "本地库关键表/列缺失，需要管理员完成数据库迁移后才能恢复对账。",
  CONFIG_ERROR:
    "账号连接配置校验失败，请在交易账号页核对该账号配置后重新连接。",
  BROKER_DIFF:
    "柜台与本地记录存在差异，请在柜台端核对；系统会继续重试对账，不会自动放行。",
  EXTERNAL_BACKFILL:
    "已自动补录柜台外部委托/成交，仅作核对信息，无需人工放行。",
  UNKNOWN:
    "未能识别故障类型，请查看交易网关日志；系统会继续重试，恢复前不要依赖本地数据下单。",
};

const STATE_LABELS: Record<ReconcileState, string> = {
  ready: "对账正常",
  degraded: "对账降级",
  error: "对账异常",
  unknown: "状态未知",
};

export type ReconcileTagType = "success" | "warning" | "error" | "default";

const STATE_TAG_TYPES: Record<ReconcileState, ReconcileTagType> = {
  ready: "success",
  degraded: "warning",
  error: "error",
  unknown: "default",
};

/** 对账状态：status 优先；旧响应无 status 时按 ok 回退；脏值不冒充正常。 */
export function reconcileState(
  row: AccountReconcileView | null | undefined,
): ReconcileState {
  if (!row) return "unknown";
  const raw = String(row.status ?? "").trim().toLowerCase();
  if (raw === "ready" || raw === "degraded" || raw === "error" || raw === "unknown") {
    return raw;
  }
  if (typeof row.ok === "boolean") return row.ok ? "ready" : "error";
  return "unknown";
}

export function reconcileStateLabel(state: ReconcileState): string {
  return STATE_LABELS[state];
}

export function reconcileStateTagType(state: ReconcileState): ReconcileTagType {
  return STATE_TAG_TYPES[state];
}

/** 故障分类：显式值优先；ready 无分类视为 NONE，失败无分类按 UNKNOWN（不掩盖异常）。 */
export function reconcileFailureClass(
  row: AccountReconcileView | null | undefined,
): ReconcileFailureClass | null {
  if (!row) return null;
  const raw = String(row.error_class ?? "").trim().toUpperCase();
  if (raw in FAILURE_LABELS) return raw as ReconcileFailureClass;
  const state = reconcileState(row);
  if (state === "ready") return "NONE";
  if (state === "degraded" || state === "error") return "UNKNOWN";
  return null;
}

export function reconcileFailureLabel(
  row: AccountReconcileView | null | undefined,
): string | null {
  const failure = reconcileFailureClass(row);
  return failure ? FAILURE_LABELS[failure] : null;
}

export function reconcileFailureHint(
  row: AccountReconcileView | null | undefined,
): string | null {
  const failure = reconcileFailureClass(row);
  return failure ? FAILURE_HINTS[failure] : null;
}

export interface ReconcileBackfill {
  orders: number | null;
  trades: number | null;
}

function _count(value: number | null | undefined): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** 外部补账计数：顶层字段优先，`backfill_stats` 兜底；缺失返回 null（0 是有效值）。 */
export function reconcileBackfill(
  row: AccountReconcileView | null | undefined,
  stats?: BackfillStatsView | null,
): ReconcileBackfill {
  const source = stats ?? row?.backfill_stats ?? null;
  return {
    orders: _count(row?.external_orders) ?? _count(source?.external_orders),
    trades: _count(row?.external_trades) ?? _count(source?.external_trades),
  };
}

export function reconcileRetryCount(
  row: AccountReconcileView | null | undefined,
): number {
  const value = row?.retry_count;
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return 0;
  return Math.trunc(value);
}

/** 差异条数：优先细分列表（持仓/委托/成交），旧响应只有合并 `diffs`。 */
export function reconcileDiffCount(
  row: AccountReconcileView | null | undefined,
): number {
  if (!row) return 0;
  const detailed =
    (row.position_diffs?.length ?? 0) +
    (row.order_diffs?.length ?? 0) +
    (row.trade_diffs?.length ?? 0);
  return detailed > 0 ? detailed : (row.diffs?.length ?? 0);
}

/** 时间展示：本地时区完整日期时间 `YYYY-MM-DD HH:mm:ss`；缺失/非法统一 "--"。 */
export function reconcileTimeLabel(value: string | null | undefined): string {
  if (!value) return "--";
  const ts = new Date(value).getTime();
  if (!Number.isFinite(ts)) return "--";
  const d = new Date(ts);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(
    d.getHours(),
  )}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export interface ReconcileAccountRow {
  accountId: number | null;
  status: AccountReconcileView | null;
}

/** 明细行：聚合响应从 accounts map 展开；单账号响应包装为一行。 */
export function reconcileRows(
  payload: ReconciliationView | null | undefined,
): ReconcileAccountRow[] {
  if (!payload) return [];
  const accounts = payload.accounts;
  if (accounts && typeof accounts === "object") {
    return Object.entries(accounts)
      .map(([key, item]) => {
        const id = Number(key);
        return {
          accountId: Number.isFinite(id) ? id : null,
          status: item ?? null,
        };
      })
      .sort(
        (a, b) =>
          (a.accountId ?? Number.MAX_SAFE_INTEGER) -
          (b.accountId ?? Number.MAX_SAFE_INTEGER),
      );
  }
  if (typeof payload.account_id === "number") {
    return [{ accountId: payload.account_id, status: payload }];
  }
  return [];
}

/** 账号显示名：界面不暴露内部账号 id（V18）。
 *
 *  - accountId 缺失（响应里根本没有账号信息）：真正的“未知账号”；
 *  - 名称表未加载完成/加载失败（`namesLoaded=false`）：不能断言账号已删除，
 *    只显示“账号名待确认”——否则刚进页面就会把已有账号标成已删除；
 *  - 名称表已加载且 id 仍查不到：才是“已删除账号”，历史对账/对比仍要能归属到它。
 */
export function reconcileAccountName(
  accountId: number | null,
  names: Record<number, string>,
  namesLoaded = false,
): string {
  if (accountId === null) return "未知账号";
  const hit = names[accountId];
  if (hit) return hit;
  return namesLoaded ? "已删除账号" : "账号名待确认";
}
