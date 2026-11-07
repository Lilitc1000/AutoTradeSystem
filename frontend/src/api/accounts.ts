/** 账号 API：对齐后端 /api/accounts（凭证只写不读——服务端脱敏）。
 *  P0：credentials: "include"——httpOnly cookie 会话。
 *  B-014：environment 为账号显式声明值，创建/编辑只能提交 LIVE/SIM；省略 → UNKNOWN。
 *  effective_environment 与 environment_warning 为只读，权限判定仍以服务端为准。 */

export type AccountEnvironment = "LIVE" | "SIM" | "UNKNOWN";
export type EffectiveEnvironment = "LIVE" | "SIM";

export interface TradeAccountView {
  id: number;
  owner_id?: number | null;
  name: string;
  broker_id: string;
  /** 后端新字段；旧响应缺失时渲染层按 UNKNOWN 兜底。 */
  environment?: AccountEnvironment | null;
  effective_environment?: EffectiveEnvironment | null;
  /** 如 BROKER_NOT_IN_SIM_HINTS；仅提示，不阻止保存。 */
  environment_warning?: string | null;
  user_id: string;
  app_id: string;
  md_front: string;
  trade_front: string;
  is_active: boolean;
  has_auth_code: boolean;
  last_test_ok: boolean | null;
  last_test_at: string | null;
  last_test_msg: string | null;
  created_at: string;
}

export interface AccountPayload {
  name: string;
  broker_id: string;
  /** 仅 LIVE/SIM；不提交 = UNKNOWN（按实盘 fail-closed）。 */
  environment?: Exclude<AccountEnvironment, "UNKNOWN"> | null;
  user_id: string;
  password: string;
  auth_code: string;
  app_id: string;
  md_front: string;
  trade_front: string;
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`/api/accounts${path}`, {
    method,
    credentials: "include",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) {
    const detail = await resp.text();
    // FastAPI 字符串 detail（409 等）直接展示；422 的数组 detail 保留原格式，
    // 交给 AccountsView.friendlyError 翻译字段错误。
    let message = `API ${path} -> ${resp.status}: ${detail.slice(0, 200)}`;
    try {
      const body = JSON.parse(detail) as { detail?: unknown };
      if (typeof body.detail === "string") message = body.detail;
    } catch {
      // 非 JSON 响应保留原文
    }
    throw new Error(message);
  }
  return (await resp.json()) as T;
}

export const accountsApi = {
  list: () => req<{ accounts: TradeAccountView[] }>("GET", ""),
  create: (payload: AccountPayload) => req<TradeAccountView>("POST", "", payload),
  update: (id: number, payload: Partial<AccountPayload>) =>
    req<TradeAccountView>("PUT", `/${id}`, payload),
  remove: (id: number) => req<{ deleted: number }>("DELETE", `/${id}`),
  activate: (id: number) => req<TradeAccountView>("POST", `/${id}/activate`),
  test: (id: number) => req<{ ok: boolean; msg: string }>("POST", `/${id}/test`),
};
