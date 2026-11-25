/** 结算 API：导入 CTP/CSV 结算单、查询对账记录、详情板块与 CSV 导出。
 *  导入属长请求（上传解析），显式放宽到 LONG_REQUEST_TIMEOUT_MS；
 *  详情/导出为 Wave S2-C：详情永不返回原文，导出为单文件 CSV（UTF-8 BOM）。
 *  看权限即可导出，导出不经过原文/其它格式（INV-S2-11/16）。 */

import { apiFetch, LONG_REQUEST_TIMEOUT_MS } from "./client";
export interface SettlementDiff {
  ok: boolean;
  position_diffs: string[];
  local_position_count?: number;
  settlement_position_count?: number;
  equity?: string | null;
  cash?: Record<string, string>;
}

export interface SettlementRecord {
  id: number;
  account_id: number | null;
  /** R-17.3：账号名称（本人总视图/管理员全量展示）；账号已删或历史行为 null。 */
  account_name: string | null;
  date: string;
  source: string;
  diff_summary: SettlementDiff;
  imported_at: string;
}

export interface SettlementResult {
  date: string;
  source: string;
  account_id?: number | null;
  ok: boolean;
  position_diffs: string[];
  local_position_count?: number;
  settlement_position_count?: number;
  equity?: string | null;
  cash?: Record<string, string>;
}

/** W12-B1-C20：自动识别格式导入的响应。 */
export type SettlementFormat = "ctp" | "csv";

export interface SettlementAutoResult {
  imported: number;
  format: SettlementFormat;
  results: SettlementResult[];
}

/** W12-B1-C21：13 项指标固定顺序（null = 数据不足）；total_pnl 旧后端可能缺失。 */
export interface SettlementMetrics {
  /** 总盈亏（金额 = 期末权益 − 期初权益）；旧响应无该字段。 */
  total_pnl?: string | null;
  total_return: string | null;
  annual_return: string | null;
  max_drawdown: string | null;
  max_drawdown_duration_days: number | null;
  sharpe: string | null;
  sortino: string | null;
  calmar: string | null;
  profit_factor: string | null;
  win_rate: string | null;
  expectancy: string | null;
  trade_count: number | null;
  max_consecutive_losses: number | null;
}

export interface SettlementEquityPoint {
  date: string;
  equity: string;
}

export interface SettlementEquityCurve {
  account_id: number;
  range: { start: string | null; end: string | null };
  points: SettlementEquityPoint[];
  metrics: SettlementMetrics;
  missing: { days_without_equity: number; insufficient_points: boolean };
  metrics_source: string;
}

/* ---------------- Wave S2-C：详情板块与 CSV 导出 ---------------- */

/** 详情整体状态：缺 document 的旧行/JSON 导入/自动快照必须显式降级，不伪造空表。 */
export type SettlementSectionsStatus =
  | "parsed"
  | "partial"
  | "raw_missing"
  | "snapshot_only"
  | "legacy_missing";

/** 单个板块三态：parsed 有内容才展示；unparsed 显示原因；absent 不展示。 */
export type SettlementSectionStatus = "parsed" | "unparsed" | "absent";

/** 资金项（资金状况板块）：label 为原文中文项名，value 为字符串金额。 */
export interface SettlementFundItem {
  key?: string | null;
  label?: string | null;
  value?: string | null;
}

export interface SettlementFundSection {
  status?: SettlementSectionStatus | string | null;
  reason?: string | null;
  items?: SettlementFundItem[] | null;
}

/** 表板块的并集行；不同板块只填各自字段，缺失字段为 null/不存在。 */
export interface SettlementSectionRow {
  date?: string | null;
  /** 出入金类型。 */
  type?: string | null;
  contract?: string | null;
  /** LONG/SHORT/UNKNOWN。 */
  direction?: string | null;
  /** OPEN/CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY/UNKNOWN。 */
  offset?: string | null;
  quantity?: string | null;
  price?: string | null;
  amount?: string | null;
  fee?: string | null;
  close_pnl?: string | null;
  open_price?: string | null;
  avg_price?: string | null;
  settle_price?: string | null;
  margin?: string | null;
  position_pnl?: string | null;
}

export interface SettlementTableSection {
  status?: SettlementSectionStatus | string | null;
  reason?: string | null;
  rows?: SettlementSectionRow[] | null;
  /** 旧行派生持仓时为 "settlement_positions"。 */
  derived_from?: string | null;
}

export interface SettlementSections {
  funds?: SettlementFundSection | null;
  cash_flows?: SettlementTableSection | null;
  trades?: SettlementTableSection | null;
  closes?: SettlementTableSection | null;
  positions?: SettlementTableSection | null;
  position_summary?: SettlementTableSection | null;
  delivery?: SettlementTableSection | null;
}

/** 有限解析告警：只含板块/行号/原因/字段名，不含原文片段。 */
export interface SettlementParseWarning {
  section?: string | null;
  line?: number | null;
  reason?: string | null;
  fields?: string[] | null;
}

/** 详情响应：列表字段 + 结构化板块；`sections_status` 缺失表示旧后端。 */
export interface SettlementDetail extends SettlementRecord {
  sections?: SettlementSections | null;
  sections_status?: SettlementSectionsStatus | string | null;
  parse_warnings?: SettlementParseWarning[] | null;
  exportable?: boolean;
  source_kind?: "formal" | "snapshot" | string | null;
  /** 旧行只有持仓留档时后端派生 positions 并标注来源。 */
  derived_from?: string | null;
}

/** 导出响应：直接拿 blob 下载，错误体在 API 层解析成 Error。 */
export interface SettlementExportResult {
  blob: Blob;
  filename: string | null;
}

function _apiError(path: string, status: number, text: string): Error {
  let message = `API ${path} -> ${status}: ${text.slice(0, 300)}`;
  try {
    const data = JSON.parse(text) as { detail?: unknown };
    if (typeof data.detail === "string") message = data.detail;
  } catch {
    // 保留原文
  }
  return new Error(message);
}

async function req<T>(
  method: string,
  path: string,
  body?: unknown,
  options: { signal?: AbortSignal; timeoutMs?: number | null } = {},
): Promise<T> {
  const resp = await apiFetch(`/api/trading${path}`, {
    method,
    body,
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
  if (!resp.ok) {
    throw _apiError(path, resp.status, await resp.text());
  }
  return (await resp.json()) as T;
}

/** Content-Disposition 文件名：优先 RFC5987 `filename*`，回退 `filename`；
 *  只取 basename，防止服务端异常头写入跨目录文件名。 */
function _filenameFromDisposition(header: string | null): string | null {
  if (!header) return null;
  const star = /filename\*\s*=\s*(?:UTF-8'')?([^;]+)/i.exec(header);
  const plain = /filename\s*=\s*"?([^";]+)"?/i.exec(header);
  const raw = (star?.[1] ?? plain?.[1] ?? "").trim().replace(/^"|"$/g, "");
  if (!raw) return null;
  let decoded = raw;
  if (star) {
    try {
      decoded = decodeURIComponent(raw);
    } catch {
      decoded = raw;
    }
  }
  return decoded.split(/[\\/]/).pop() || null;
}

/** 导出文件名回退：与后端一致 `settlement-<id>-<YYYYMMDD>.csv`。
 *  日期取记录本地日期（容器 TZ=Asia/Shanghai），非法时省略日期。 */
export function settlementCsvFilename(settlementId: number, date: string): string {
  const day = /^\d{4}-\d{2}-\d{2}/.exec(date)?.[0] ?? "";
  const compact = day.replaceAll("-", "");
  return compact
    ? `settlement-${settlementId}-${compact}.csv`
    : `settlement-${settlementId}.csv`;
}

export interface SettlementListQuery {
  /** 单账号视图（本人默认）。 */
  accountId?: number | null;
  /** owner 聚合视图（仅 admin，只读）；与 accountId 互斥。 */
  ownerId?: number | null;
  /** 本人全部账号总视图（普通用户只覆盖本人；admin 语义为全量）。 */
  aggregate?: boolean;
  /** Asia/Shanghai 自然日（含起止），格式 YYYY-MM-DD；与 endDate 成对使用。 */
  startDate?: string | null;
  endDate?: string | null;
  /** 页码从 1 开始；不传由后端默认 1。 */
  page?: number;
  /** 每页条数；不传保持后端默认 50（旧调用方兼容）。 */
  limit?: number;
}

export interface SettlementListResponse {
  settlements: SettlementRecord[];
  account_id: number | null;
  owner_id?: number | null;
  scope?: "self" | "owner" | "account" | "aggregate";
  aggregate: boolean;
  /** 过滤后总数（旧后端/测试 mock 可能缺失，页面需兜底）。 */
  total?: number;
  /** 实际生效页码（同上）。 */
  page?: number;
  /** 实际生效每页条数（同上）。 */
  limit?: number;
}

export const settlementsApi = {
  /** P2-01：默认按本人账号；admin 只读查看他人时传 ownerId 聚合该 owner。
   *  日期与分页均为可选：旧调用方不传时 URL 保持原样（limit 仍默认 50）。 */
  list: (params: SettlementListQuery = {}) => {
    const query = new URLSearchParams();
    if (params.accountId != null) query.set("account_id", String(params.accountId));
    else if (params.ownerId != null) query.set("owner_id", String(params.ownerId));
    else if (params.aggregate) query.set("aggregate", "true");
    if (params.startDate) query.set("start_date", params.startDate);
    if (params.endDate) query.set("end_date", params.endDate);
    query.set("limit", String(params.limit ?? 50));
    if (params.page != null) query.set("page", String(params.page));
    return req<SettlementListResponse>("GET", `/settlements?${query.toString()}`);
  },
  /** Wave 2-A：导入必须带 account_id（后端必填）。 */
  importCsv: (text: string, source: string, accountId: number, date?: string) =>
    req<{ imported: number; results: SettlementResult[] }>(
      "POST",
      "/settlements/import-csv",
      {
        text,
        source,
        account_id: accountId,
        date: date || null,
      },
      { timeoutMs: LONG_REQUEST_TIMEOUT_MS },
    ),
  importCtp: (text: string, source: string, accountId: number) =>
    req<SettlementResult>(
      "POST",
      "/settlements/import-ctp",
      {
        text,
        source,
        account_id: accountId,
      },
      { timeoutMs: LONG_REQUEST_TIMEOUT_MS },
    ),
  /** W12-B1-C20：前端读取文件文本后提交，不做 multipart。 */
  importAuto: (payload: {
    text: string;
    account_id: number;
    source?: string | null;
    date?: string | null;
  }) =>
    req<SettlementAutoResult>(
      "POST",
      "/settlements/import-auto",
      {
        text: payload.text,
        account_id: payload.account_id,
        source: payload.source || null,
        date: payload.date || null,
      },
      { timeoutMs: LONG_REQUEST_TIMEOUT_MS },
    ),
  /** W12-B1-C21：结算权益曲线 + 12 项指标（后端 empyrical 计算）。 */
  equityCurve: (accountId: number, start?: string | null, end?: string | null) => {
    const query = new URLSearchParams({ account_id: String(accountId) });
    if (start) query.set("start", start);
    if (end) query.set("end", end);
    return req<SettlementEquityCurve>("GET", `/settlements/equity-curve?${query.toString()}`);
  },
  /** Wave S2-C：按 id 拉详情（板块 + 导出能力）；响应不含原文。 */
  detail: (settlementId: number) => req<SettlementDetail>("GET", `/settlements/${settlementId}`),
  /** Wave S2-C：单文件 CSV 下载；非 2xx 解析后端错误体后抛错，不落半截文件。 */
  exportCsv: async (settlementId: number): Promise<SettlementExportResult> => {
    const path = `/settlements/${settlementId}/export.csv`;
    const resp = await apiFetch(`/api/trading${path}`, { method: "GET" });
    if (!resp.ok) {
      throw _apiError(path, resp.status, await resp.text());
    }
    const blob = await resp.blob();
    return {
      blob,
      filename: _filenameFromDisposition(resp.headers.get("Content-Disposition")),
    };
  },
};
