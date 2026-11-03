/** 用户管理 API（M4-F-1，仅管理员；普通用户可读自己的配额）。 */

export interface UserQuota {
  max_strategies: number;
  max_versions_per_strategy: number;
  max_instances: number;
  max_live_instances: number;
  max_daily_backtests: number;
  max_symbols_per_instance: number;
}

export type UserRole = "admin" | "user";
export type UserStatus = "active" | "disabled";

export interface UserView {
  id: number;
  username: string;
  role: UserRole;
  status: UserStatus;
  live_enabled: boolean;
  last_login_at: string | null;
  created_at: string;
  quota: UserQuota;
}

export interface UserCreatePayload {
  username: string;
  password: string;
  role: UserRole;
  live_enabled?: boolean;
}

export interface UserPatchPayload {
  role?: UserRole;
  status?: UserStatus;
  live_enabled?: boolean;
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`/api/users${path}`, {
    method,
    credentials: "include",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) {
    const detail = await resp.text();
    let message = `API ${path} -> ${resp.status}: ${detail.slice(0, 200)}`;
    try {
      const parsed = JSON.parse(detail) as { detail?: unknown };
      if (typeof parsed.detail === "string") message = parsed.detail;
    } catch {
      // 非 JSON 响应保留原文
    }
    throw new Error(message);
  }
  return (await resp.json()) as T;
}

export const usersApi = {
  list: () => req<{ users: UserView[] }>("GET", ""),
  create: (payload: UserCreatePayload) => req<UserView>("POST", "", payload),
  update: (id: number, payload: UserPatchPayload) => req<UserView>("PATCH", `/${id}`, payload),
  resetPassword: (id: number, password: string) =>
    req<{ ok: boolean }>("POST", `/${id}/reset-password`, { password }),
  quota: (id: number, quota: Partial<UserQuota>) =>
    req<{ quota: UserQuota }>("PUT", `/${id}/quota`, quota),
  remove: (id: number) => req<{ deleted: number }>("DELETE", `/${id}`),
  myQuota: () => req<{ quota: UserQuota }>("GET", "/me/quota"),
};
