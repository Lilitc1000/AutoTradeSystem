/** 策略库 API：策略/版本/实例/日志（W12-C2 C10–C15）。
 *
 *  契约真相源：`GET /api/strategies` 系列（`docs/features/wave-12-scene.md §8.1.7`）。
 *  - 列表 `GET /api/strategies?scope=mine|all&owner_id=`；admin 默认 mine。
 *  - 错误体为 `{detail:{code,message,context}}`：保留 code 供页面做中文映射，
 *    不把 API 原文直接展示给用户。
 */

import { apiFetch, LONG_REQUEST_TIMEOUT_MS } from "./client";

export interface InstanceSummary {
  total: number;
  running: number;
  mixed: boolean;
  status: "running" | "stopped" | "mixed";
}

export interface StrategyBrief {
  id: number;
  strategy_id: string;
  /** C10/C11：归属用户；username 由后端补充用于展示，不直接显示数字 ID。 */
  owner_id?: number | null;
  owner_username?: string | null;
  name: string;
  type: string;
  universe: string[];
  status: string;
  created_at: string;
  /** C10：当前默认版本指针；无版本时为 null。 */
  current_version?: number | null;
  /** C10：该策略全部实例的聚合状态。 */
  instance_summary?: InstanceSummary;
  /** C10：以最新版本创建时间派生。 */
  updated_at?: string;
  /** R-22/R-24：来自常用策略模板的默认副本；直接创建的自定义策略为 null。 */
  source_template_key?: string | null;
}

/** R-24：常用策略模板（`GET /api/strategies/templates`）。
 *  模板是后端单一真相源（INV-B7-S06）：前端不内置模板 code/schema/清单，
 *  响应也不包含 code，创建时由服务端注入。
 *  后端注册表字段名为 `key`（`default_strategies.public_dict`）；这里归一化为
 *  `id` 供选择器使用，同时保留 `key` 以兼容任务契约里的 `id` 写法。 */
export interface StrategyTemplate {
  id: string;
  key?: string;
  name: string;
  description: string;
  params_schema: Record<string, unknown>;
  default_params: Record<string, unknown>;
}

interface StrategyTemplateRaw {
  id?: string;
  key?: string;
  name?: string;
  description?: string;
  params_schema?: Record<string, unknown>;
  default_params?: Record<string, unknown>;
}

export interface StrategyVersion {
  version: number;
  params: Record<string, unknown>;
  code: string;
  code_hash: string | null;
  params_schema: Record<string, unknown>;
  changelog: string;
  created_at: string;
}

/** §8.2.2：生效上限；null = 显式关闭该维度。 */
export interface RiskLimits {
  max_symbol_margin_pct: string | null;
  max_total_margin_pct: string | null;
}

export interface StrategyDetail extends StrategyBrief {
  code: string;
  params_schema: Record<string, unknown>;
  versions: StrategyVersion[];
  /** C11：顶层 code/params_schema 与 current_version 对应。 */
  current_version?: number | null;
  risk_limits?: RiskLimits;
  risk_source?: "version" | "default";
  /** C11：任一实例 STARTING/RECOVERING/RUNNING 时为 false（风控只读）。 */
  risk_editable?: boolean;
}

export interface StrategyInstance {
  instance_id: string;
  strategy_pk: number;
  strategy_version_pk: number | null;
  param_version: number;
  /** B-016：启动时绑定的交易账号；NULL = 未绑定（历史实例/从未启动）。 */
  account_id: number | null;
  /** 启动时账号环境的快照（SIM/LIVE）；仅展示，权限判定以服务端实时计算为准。 */
  execution_environment: "SIM" | "LIVE" | null;
  bound_at: string | null;
  status: string;
  subscriptions: { symbol: string; interval: string }[];
  capital_slice: string;
  slice_peak: string;
  daily_pnl: string;
  state: Record<string, unknown>;
  /** §8.2.7：实例启动时冻结的 R-10 配置（只读；null = 从未启动）。 */
  risk_limits?: Record<string, unknown> | null;
  last_bar_ts: string | null;
  last_heartbeat_at: string | null;
  last_error: string | null;
  created_at: string;
  updated_at: string;
}

export interface StrategyLogItem {
  ts: string;
  level: string;
  message: string;
}

/** R-24 自定义策略创建：沿用旧契约（code + params_schema + params）。 */
export interface StrategyCreatePayload {
  name: string;
  code: string;
  params_schema: Record<string, unknown>;
  universe: string[];
  params: Record<string, unknown>;
}

/** R-24 常用策略创建：只传模板 key/名称/品种/参数，code 与 schema 由服务端注入
 *  （INV-B7-C04；同传 code 会触发 422 TEMPLATE_CODE_CONFLICT）。 */
export interface StrategyTemplateCreatePayload {
  template_key: string;
  name: string;
  universe: string[];
  params: Record<string, unknown>;
}

export interface StrategyVersionPayload {
  code: string;
  params_schema: Record<string, unknown>;
  params: Record<string, unknown>;
  changelog: string;
}

export interface StrategyInstancePayload {
  version: number;
  subscriptions: { symbol: string; interval: string }[];
  capital_slice: string;
}

export interface StrategyListOptions {
  /** 普通用户只能 mine；admin 默认 mine，`all` 才全量。 */
  scope?: "mine" | "all";
  /** admin 指定用户；普通用户传了也会被后端忽略。 */
  owner_id?: number | null;
}

/** C15：批量启停结果；部分失败为 207 `{ok:false, results, failed}`。 */
export interface StrategyBulkFailure {
  instance_id: string;
  code: string;
  message: string;
}

export interface StrategyBulkResult {
  ok?: boolean;
  results: { instance_id: string; status: string }[];
  failed?: StrategyBulkFailure[];
}

/** C10–C15 结构化错误：code 用于页面中文映射，message 为后端中文业务提示。 */
export class StrategyApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly context: Record<string, unknown> | null;

  constructor(
    message: string,
    status: number,
    code: string | null = null,
    context: Record<string, unknown> | null = null,
  ) {
    super(message);
    this.name = "StrategyApiError";
    this.status = status;
    this.code = code;
    this.context = context;
  }
}

function _errorMessage(text: string, status: number, path: string): {
  message: string;
  code: string | null;
  context: Record<string, unknown> | null;
} {
  const fallback = `API ${path} -> ${status}: ${text.slice(0, 300)}`;
  try {
    const body = JSON.parse(text) as { detail?: unknown };
    const detail = body.detail;
    if (typeof detail === "string") {
      return { message: detail, code: null, context: null };
    }
    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      const structured = detail as {
        code?: unknown;
        message?: unknown;
        context?: unknown;
      };
      return {
        message:
          typeof structured.message === "string" ? structured.message : fallback,
        code: typeof structured.code === "string" ? structured.code : null,
        context:
          structured.context && typeof structured.context === "object"
            ? (structured.context as Record<string, unknown>)
            : null,
      };
    }
    if (Array.isArray(detail)) {
      // FastAPI 422 字段错误：保留 msg，交页面翻译。
      const parts = detail
        .map((item) =>
          item && typeof item === "object" && typeof (item as { msg?: unknown }).msg === "string"
            ? ((item as { msg: string }).msg)
            : null,
        )
        .filter((item): item is string => item !== null);
      return { message: parts.join("；") || fallback, code: null, context: null };
    }
  } catch {
    // 非 JSON：保留原文
  }
  return { message: fallback, code: null, context: null };
}

async function req<T>(
  method: string,
  path: string,
  body?: unknown,
  options: { signal?: AbortSignal; timeoutMs?: number | null } = {},
): Promise<T> {
  const resp = await apiFetch(`/api/strategies${path}`, {
    method,
    body,
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
  if (!resp.ok) {
    const text = await resp.text();
    const parsed = _errorMessage(text, resp.status, path);
    throw new StrategyApiError(
      parsed.message,
      resp.status,
      parsed.code,
      parsed.context,
    );
  }
  return (await resp.json()) as T;
}

function _listQuery(options?: StrategyListOptions): string {
  if (!options) return "";
  const params = new URLSearchParams();
  if (options.scope) params.set("scope", options.scope);
  if (options.owner_id !== undefined && options.owner_id !== null) {
    params.set("owner_id", String(options.owner_id));
  }
  const query = params.toString();
  return query ? `?${query}` : "";
}

export const strategiesApi = {
  list: (options?: StrategyListOptions) =>
    req<{ strategies: StrategyBrief[] }>("GET", _listQuery(options)),
  /** R-24：常用策略清单只来自后端；兼容直接数组与 `{templates}` 两种包装，
   *  并把后端 `key`/任务契约 `id` 归一化为同一 `id`。 */
  templates: async (): Promise<StrategyTemplate[]> => {
    const resp = await req<{ templates?: StrategyTemplateRaw[] } | StrategyTemplateRaw[]>(
      "GET",
      "/templates",
    );
    const raw = Array.isArray(resp) ? resp : (resp.templates ?? []);
    const out: StrategyTemplate[] = [];
    for (const item of raw) {
      const id = String(item.key ?? item.id ?? "").trim();
      if (!id) continue;
      out.push({
        id,
        ...(item.key ? { key: item.key } : {}),
        name: item.name || id,
        description: item.description ?? "",
        params_schema: item.params_schema ?? {},
        default_params: item.default_params ?? {},
      });
    }
    return out;
  },
  get: (strategyId: string) => req<StrategyDetail>("GET", `/${encodeURIComponent(strategyId)}`),
  create: (payload: StrategyCreatePayload) =>
    req<StrategyDetail>("POST", "", payload, { timeoutMs: LONG_REQUEST_TIMEOUT_MS }),
  /** R-24：常用策略创建（服务端注入模板 code/schema）。 */
  createFromTemplate: (payload: StrategyTemplateCreatePayload) =>
    req<StrategyDetail>("POST", "", payload, { timeoutMs: LONG_REQUEST_TIMEOUT_MS }),
  /** 保存版本会编译/校验策略代码，属长请求。 */
  addVersion: (strategyId: string, payload: StrategyVersionPayload) =>
    req<StrategyDetail>("POST", `/${encodeURIComponent(strategyId)}/versions`, payload, {
      timeoutMs: LONG_REQUEST_TIMEOUT_MS,
    }),
  validate: (code: string) =>
    req<{ ok: boolean; code_hash: string }>(
      "POST",
      "/validate",
      { code },
      { timeoutMs: LONG_REQUEST_TIMEOUT_MS },
    ),
  instances: () => req<{ instances: StrategyInstance[] }>("GET", "/instances"),
  createInstance: (strategyId: string, payload: StrategyInstancePayload) =>
    req<StrategyInstance>("POST", `/${encodeURIComponent(strategyId)}/instances`, payload),
  start: (instanceId: string) =>
    req<StrategyInstance>("POST", `/instances/${encodeURIComponent(instanceId)}/start`),
  stop: (instanceId: string) =>
    req<StrategyInstance>("POST", `/instances/${encodeURIComponent(instanceId)}/stop`),
  logs: (instanceId: string, limit = 200, signal?: AbortSignal) =>
    req<{ logs: StrategyLogItem[] }>(
      "GET",
      `/instances/${encodeURIComponent(instanceId)}/logs?limit=${limit}`,
      undefined,
      { signal },
    ),
  /** C12：切换默认版本（运行中实例返回 409 INSTANCE_RUNNING）。 */
  switchVersion: (strategyId: string, version: number) =>
    req<StrategyDetail>("PUT", `/${encodeURIComponent(strategyId)}/current-version`, {
      version,
    }),
  /** C13：删除版本（被实例/回测引用/当前版本/最后一版返回 409）。 */
  deleteVersion: (strategyId: string, version: number) =>
    req<{ ok: boolean }>(
      "DELETE",
      `/${encodeURIComponent(strategyId)}/versions/${version}`,
    ),
  /** C14：删除策略（有实例/回测记录返回 409）。 */
  deleteStrategy: (strategyId: string) =>
    req<{ ok: boolean }>("DELETE", `/${encodeURIComponent(strategyId)}`),
  /** C15：批量启动/停止该策略全部实例；部分失败 207 `ok:false`。 */
  startStrategy: (strategyId: string) =>
    req<StrategyBulkResult>("POST", `/${encodeURIComponent(strategyId)}/start`),
  stopStrategy: (strategyId: string) =>
    req<StrategyBulkResult>("POST", `/${encodeURIComponent(strategyId)}/stop`),
};
