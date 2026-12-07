/** 用户管理 API（M4-F-1，仅管理员；普通用户可读自己的配额）。 */

import { createApiRequester } from "./request";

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

/** 用户域 request：字符串 detail 直出，其余保留相对 path 模板。 */
const req = createApiRequester("/api/users", { detail: "string" });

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
