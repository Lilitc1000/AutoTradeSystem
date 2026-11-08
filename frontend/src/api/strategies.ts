/** 策略库 API：策略/版本/实例/日志。cookie 会话同源携带。 */

export interface StrategyBrief {
  id: number;
  strategy_id: string;
  name: string;
  type: string;
  universe: string[];
  status: string;
  created_at: string;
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

export interface StrategyDetail extends StrategyBrief {
  code: string;
  params_schema: Record<string, unknown>;
  versions: StrategyVersion[];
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

export interface StrategyCreatePayload {
  name: string;
  code: string;
  params_schema: Record<string, unknown>;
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

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`/api/strategies${path}`, {
    method,
    credentials: "include",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) {
    const text = await resp.text();
    let message = `API ${path} -> ${resp.status}: ${text.slice(0, 300)}`;
    try {
      const data = JSON.parse(text) as { detail?: unknown };
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      // 保留原文
    }
    throw new Error(message);
  }
  return (await resp.json()) as T;
}

export const strategiesApi = {
  list: () => req<{ strategies: StrategyBrief[] }>("GET", ""),
  get: (strategyId: string) => req<StrategyDetail>("GET", `/${encodeURIComponent(strategyId)}`),
  create: (payload: StrategyCreatePayload) => req<StrategyDetail>("POST", "", payload),
  addVersion: (strategyId: string, payload: StrategyVersionPayload) =>
    req<StrategyDetail>("POST", `/${encodeURIComponent(strategyId)}/versions`, payload),
  validate: (code: string) =>
    req<{ ok: boolean; code_hash: string }>("POST", "/validate", { code }),
  instances: () => req<{ instances: StrategyInstance[] }>("GET", "/instances"),
  createInstance: (strategyId: string, payload: StrategyInstancePayload) =>
    req<StrategyInstance>("POST", `/${encodeURIComponent(strategyId)}/instances`, payload),
  start: (instanceId: string) =>
    req<StrategyInstance>("POST", `/instances/${encodeURIComponent(instanceId)}/start`),
  stop: (instanceId: string) =>
    req<StrategyInstance>("POST", `/instances/${encodeURIComponent(instanceId)}/stop`),
  logs: (instanceId: string, limit = 200) =>
    req<{ logs: StrategyLogItem[] }>(
      "GET",
      `/instances/${encodeURIComponent(instanceId)}/logs?limit=${limit}`,
    ),
};
