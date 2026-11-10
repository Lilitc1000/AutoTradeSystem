/** 鉴权 API：httpOnly cookie 会话（同源自动携带—— credentials: "include"）。
 *  前端 JS 读不到 token，只能经 /me 探知会话状态（防 XSS 窃取）。 */

/** /me 响应：`id` 是资源归属判定的唯一依据（W12-B1-C01）。
 *  login/bootstrap 响应不含 id，store 会在登录后补一次 /me；补失败时 id=null。 */
export interface AuthUser {
  id: number | null;
  username: string;
  role: string;
  live_enabled?: boolean;
}

/** login/bootstrap 的响应体：与 AuthUser 同构但无 id（需 /me 补）。 */
export type AuthUserSummary = Omit<AuthUser, "id">;

async function req<T>(
  method: string,
  path: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const resp = await fetch(`/api/auth${path}`, {
    method,
    credentials: "include",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    signal,
  });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(`API ${path} -> ${resp.status}: ${detail.slice(0, 200)}`);
  }
  return (await resp.json()) as T;
}

export const authApi = {
  status: () => req<{ needs_setup: boolean }>("GET", "/status"),
  bootstrap: (username: string, password: string, passwordConfirm: string) =>
    req<AuthUserSummary>("POST", "/bootstrap", {
      username,
      password,
      password_confirm: passwordConfirm,
    }),
  login: (username: string, password: string) =>
    req<AuthUserSummary>("POST", "/login", { username, password }),
  logout: () => req<{ ok: boolean }>("POST", "/logout"),
  me: (signal?: AbortSignal) => req<AuthUser>("GET", "/me", undefined, signal),
  changePassword: (oldPassword: string, newPassword: string) =>
    req<{ ok: boolean }>("POST", "/change-password", {
      old_password: oldPassword,
      new_password: newPassword,
    }),
};
