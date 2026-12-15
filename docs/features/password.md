# 修改密码（/password）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

`/password` 供已登录的 Web 用户修改自己的系统登录密码（不是 CTP/交易账号密码）。页面校验旧密码、新密码长度与两次确认后调用改密接口；成功后后端递增 `token_version` 并给当前浏览器换发新会话 cookie，因此当前会话继续有效，同一用户的其他旧会话失效。

**数据来源**

- 页面入口：顶栏“改密”按钮跳转 `/password`（`App.vue:100`）；所有已登录用户均可访问，无角色限制（`router.ts` 只有 `/users` 的管理员守卫）。
- 当前用户名：`useAuthStore().user?.username`，显示在卡片右上（`PasswordView.vue:8`、`44`）。
- 改密接口：`POST /api/auth/change-password`，请求 `{old_password, new_password}`（`frontend/src/api/auth.ts:32-36`；后端 `trading/router/auth.py:175-196`）。
- 校验规则：前端要求旧密码非空、新密码至少 8 位、两次输入一致、且新密码不等于旧密码（`PasswordView.vue:14-20`）；后端校验旧密码（错误 400“当前密码不正确”，`auth.py:182-183`）、新密码长度 8–128（Pydantic，`auth.py:54`）、新旧不同（相同 422“新密码不能与当前密码相同”，`auth.py:184-185`）。
- 会话失效：改密成功后 `password_hash` 更新、`token_version + 1`，并重新下发 `ats_session` cookie（`auth.py:187-196`）；其他使用旧 `token_version` 的会话在 `get_current_user` 校验时 401（`auth.py:80-81`）。
- 错误呈现：页面用 `ErrorNotice` 展示友好中文文案（不显示 API 路径/状态码/JSON 原文），5s 自动消失、可手动关闭（`PasswordView.vue:46-52`、`components/ErrorNotice.vue`）。

**页面联动**

- 改密成功不登出、不刷新 `auth` store、不跳转；顶栏用户名不变。
- 其他浏览器/设备的旧会话下一次请求 401；刷新页面时 `auth.bootstrap()` 调 `/api/auth/me` 失败，守卫回 `/login`（`stores/auth.ts:14-29`、`router.ts:30-39`）。
- 管理员在 `/users` 重置密码同样递增 `token_version`（`user_service.py:185-200`），效果与用户自助改密一致。

## 已知限制/例外

- **错误提示已友好化（F-34）**：改密失败不再展示含接口路径/HTTP 状态/响应 JSON 的原文，改为 `ErrorNotice` 友好中文文案，5s 自动消失、可手动关闭；W12-A `6d66773` S-12 PASS。
- **成功文案与当前会话状态不完全一致**：提示“下次登录使用新密码”，但当前会话已换发新 cookie、无需重新登录；真正失效的是其他旧会话（`auth.py:190-195`）。
- **无全局 401 跳转（F-38，DEFERRED）**：旧会话失效后，页面请求只抛错并显示，不会自动跳登录；需要用户刷新页面触发引导探活（`stores/auth.ts:14-29`）。本期后置，不重复判 ❌。
- **密码规则只有长度与“新旧不同”**：无大小写/数字/符号组合、字典、历史密码限制（`auth.py:54`；`PasswordView.vue:17-19`）。
- **改密审计（F-14）**：自助改密成功写 `auth.password_change`，旧密码错误写 `auth.password_change_failed`（详情只记用户与原因，不含密码）；管理员在 `/users` 重置密码仍写 `user.reset_password`。**已随 D 批提交 `021a050`；`test_auth_router.py` 审计单测覆盖。**（`router/auth.py:12-13、259-290`、`user_service.py:194-199`）
- **无 CSRF token**：会话为 httpOnly + `SameSite=Strict` cookie（`auth.py:99-113`），依赖同源/单机部署前提；不是 JWT header 模式。
- **P2-03 已 DONE（`cb05621`）**：`api/client.ts` 统一超时/`AbortSignal`，改密请求挂起会超时并显示友好中文错误；不再无客户端超时。
