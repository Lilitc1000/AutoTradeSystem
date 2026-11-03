/** 鉴权 API：httpOnly cookie 会话（同源自动携带—— credentials: "include"）。
 *  前端 JS 读不到 token，只能经 /me 探知会话状态（防 XSS 窃取）。 */

export interface AuthUser {
  username: string;
  role: string;
  live_enabled?: boolean;
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`/api/auth${path}`, {
    method,
    credentials: "include",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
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
    req<AuthUser>("POST", "/bootstrap", { username, password, password_confirm: passwordConfirm }),
  login: (username: string, password: string) =>
    req<AuthUser>("POST", "/login", { username, password }),
  logout: () => req<{ ok: boolean }>("POST", "/logout"),
  me: () => req<AuthUser>("GET", "/me"),
  changePassword: (oldPassword: string, newPassword: string) =>
    req<{ ok: boolean }>("POST", "/change-password", {
      old_password: oldPassword,
      new_password: newPassword,
    }),
};
