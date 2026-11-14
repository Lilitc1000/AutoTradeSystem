# 登录（/login）功能基线
状态：2026-11-14 按当前代码/验收进度更新；F-34 已修（W12-A S-12 PASS：友好文案 + 5s 自动消失）；F-14 登录审计已随 D 批提交（`021a050`，审计单测覆盖）；P2-03 请求超时已 DONE（`cb05621`）；F-38 保持 DEFERRED

## 功能描述

`/login` 是 Web 工作台的登录页：用户名 + 密码换取 httpOnly cookie 会话（`ats_session`），不是 JWT header。登录成功跳转 `/dashboard`；登录失败留在本页并显示错误。页面没有注册、忘记密码、第三方登录入口。

**数据来源**

- 登录页：`LoginView.vue`，卡片标题“ATS 交易工作台”，右上“请登录”，字段用户名/密码与“登录”按钮；密码可切换明文（`LoginView.vue:29-68`）。
- 状态探活：`GET /api/auth/status` 返回 `{needs_setup}`；`GET /api/auth/me` 返回当前用户 `{username, role, live_enabled}`（`frontend/src/api/auth.ts:25-31`；`stores/auth.ts:14-29`）。`/status` 与 `/login` 公开，`/me` 需有效会话。
- 登录：`POST /api/auth/login`，请求 `{username, password}`（`auth.ts:29-30`；`router/auth.py:150-165`）。用户不存在或密码错误统一 401“用户名或密码错误”（不泄露存在性，`auth.py:156-158`）；禁用账号 401“账号已被禁用”（`auth.py:159-160`）。成功后更新 `last_login_at` 并下发会话 cookie（`auth.py:161-163`）。
- 会话 cookie：`ats_session`，`max_age = web_session_days * 86400`（默认 7 天），`httponly=True`、`same_site="strict"`、`secure` 由 `web_cookie_secure` 配置（`auth.py:99-113`；`common/settings.py:59-60`）。
- 退出：`POST /api/auth/logout` 清 cookie（`auth.py:168-171`）；前端 `App.vue` 先停止并清空交易域 store，再调用 logout 并跳 `/login`（`App.vue:59-64`）。
- 前端守卫：`resolveGuardTarget` + `router.beforeEach`（`router.ts:30-53`）。未登录访问业务页 → `/login`；`needs_setup=true` → `/setup`；已登录访问 `/login` 或 `/setup` → `/dashboard`；非管理员访问 `/users` → `/dashboard`。
- 错误呈现：登录页用 `ErrorNotice` 展示友好中文文案（不显示 API 路径/状态码/JSON 原文），5s 自动消失、可手动关闭（`LoginView.vue:37-42`、`components/ErrorNotice.vue`）。

**页面联动**

- 登录成功写入 `auth.user`，顶栏显示用户名，侧栏按角色显示入口（管理员可见“结算/用户”，普通用户不可见，`App.vue:24-37`）。
- `last_login_at` 由本页登录触发更新，可在 `/users` 的“最近登录”列观察（`UsersView.vue:263`）。
- 会话失效（过期/被禁用/改密或重置密码）时，`get_current_user` 统一 401（`auth.py:57-81`），刷新页面后回到本页。
- 首启未建号时由守卫自动引导到 `/setup`（当前环境 `needs_setup=false`，见 `setup.md`）。

## 操作走查清单

| # | 操作 | 预期 | 用户判定 |
|---|---|---|---|
| 1 | 未登录直接访问 `/dashboard`（或任意业务页）。 | 被重定向到 `/login`；显示“ATS 交易工作台”卡片、右上“请登录”，无侧栏外壳（`router.ts:30-39`、`App.vue:22`、`74-76`）。 | ✅ PASS（路由守卫 + 无 cookie 401，multiuser perm_*） |
| 2 | 未登录直接访问 `/login`。 | 正常显示登录页，不循环跳转（`router.ts:30-39`）。 | ✅ PASS（router.ts：未登录访问 /login 不循环） |
| 3 | 用户名或密码为空。 | “登录”按钮禁用（`LoginView.vue:56-63`）。 | ⬜ 待场景确认（空值按钮禁用未实测） |
| 4 | 输入已存在用户名 + 错误密码并提交。 | 留在 `/login`；页面显示友好中文错误（如“用户名或密码错误”），不出现 API 路径/状态码/JSON 原文；提示 5s 自动消失、可手动关闭；输入内容保留（`auth.py:217-241`、`LoginView.vue:37-42`、`components/ErrorNotice.vue`）。 | ✅（F-34 已修，W12-A `6d66773` S-12 PASS；友好文案 + 5s） |
| 5 | 输入不存在的用户名 + 任意密码。 | 与错误密码相同：401“用户名或密码错误”，不暴露账号是否存在（`auth.py:156-158`）。 | ✅ PASS（代码走查：auth.py 统一 401“用户名或密码错误”） |
| 6 | 用被管理员禁用的账号 + 正确密码登录（需先在 `/users` 禁用该账号）。 | 登录失败，页面显示友好文案“账号已被禁用”（5s 自动消失、可关闭），不显示 API 原文（`auth.py:219-241`）。 | ⬜ 待场景确认（禁用账号登录未实测） |
| 7 | 输入正确用户名和密码，点击“登录”。 | 跳转 `/dashboard`；顶栏只显示用户名/账号名称，不显示用户 ID、资金账号或前置；侧栏按角色显示入口；`/users` 的“最近登录”随后更新（`LoginView.vue:18-21`、`auth.py:222`、`App.vue:24-37`、`stores/tradeAccounts.ts:35-42`）。 | ✅（D-03 旧口径已更新：仅显示名称，不暴露 ID/资金账号/前置） |
| 8 | 在用户名或密码输入框按 Enter。 | 等价于点击“登录”（`LoginView.vue:42`、`52`）。 | ⬜ 待场景确认（Enter 提交未实测） |
| 9 | 已登录状态下访问 `/login`。 | 重定向 `/dashboard`（`router.ts:37-38`）。 | ✅ PASS（router.ts：已登录访问 /login → /dashboard） |
| 10 | 已登录状态下访问 `/setup`。 | 重定向 `/dashboard`（当前环境已有管理员，`needs_setup=false`；`router.ts:37-38`）。 | ✅ PASS（router.ts：已登录访问 /setup → /dashboard） |
| 11 | 点击顶栏“退出”。 | 清空交易域 store 并调用 logout，回到 `/login`；再次访问业务页仍被重定向 `/login`（`App.vue:59-64`、`auth.py:168-171`）。 | ✅ PASS（App.vue：退出停流清 store 后回 /login） |
| 12 | 模拟会话过期/被禁用/改密后旧会话，在业务页继续操作。 | 接口返回 401，页面显示错误但不自动跳登录；刷新页面后 `bootstrap` 调 `/me` 失败，守卫回 `/login`（`stores/auth.ts:14-29`、`router.ts:30-39`）。 | ⏸ DEFERRED（F-38：全局 401 跳转本期后置，不重复判 ❌） |
| 13 | 点击密码框右侧眼睛图标。 | 密码在掩码/明文之间切换；用户名字段不掩码（`LoginView.vue:46-53`）。 | ⬜ 待场景确认（密码明文切换未实测） |
| 14 | 登录请求挂起（慢网/后端无响应）。 | 请求层统一 15s 超时/`AbortSignal`（P2-03 DONE，`cb05621`）；等待期间按钮 loading，超时后显示友好中文错误，不暴露 API 原文（`LoginView.vue:15-26`、`56-63`；`api/client.ts`）。 | ✅ PASS（P2-03 超时；F-34 友好错误） |
| 15 | 查找“忘记密码/注册/第三方登录”入口。 | 页面没有这些入口；忘记密码需管理员在 `/users` 重置（`LoginView.vue:29-68`）。 | ✅ PASS（记录现状：无忘记密码/注册/第三方入口） |

## 已知限制/例外

- **错误提示已友好化（F-34）**：登录失败不再展示 `API /login -> 401: {...}` 原文，改为 `ErrorNotice` 友好中文文案，5s 自动消失、可手动关闭；W12-A `6d66773` S-12 PASS。
- **登录审计（F-14）**：登录成功写 `auth.login`、失败写 `auth.login_failed`、登出写 `auth.logout`（失败路径用独立事务，`router/auth.py:12-13、135-161、223-256`）。**已随 D 批提交 `021a050`；`test_auth_router.py` 审计单测覆盖。** detail 只记用户名与原因，不含密码/令牌。
- **无登录失败次数限制/验证码/锁定**：`POST /api/auth/login` 只做 PBKDF2 校验与状态检查（`auth.py:150-165`），没有限流或失败计数；暴力破解防护依赖网络边界/反代（当前代码内未实现）。
- **无“记住我”**：会话固定按 `web_session_days`（默认 7 天，`settings.py:59`）；`secure` 默认 false（HTTP 环境），生产反代需设置 `web_cookie_secure`（`settings.py:60`）。
- **登录后固定去 `/dashboard`**：未登录访问业务页不携带 redirect 参数，登录后不会回到原页面（`router.ts:30-39`、`LoginView.vue:20`）。
- **无全局 401 跳转（F-38，DEFERRED）**：各 API 封装直接抛错（`api/client.ts:19-21`、`api/auth.ts:19`、`api/users.ts:55`、`api/settlements.ts:48`），页面显示错误；只有刷新页面触发 `bootstrap` 才会回登录页（`stores/auth.ts:14-29`）。本期后置，不重复判 ❌。
- **首启引导依赖 `/status`**：`needs_setup=true` 时访问 `/login` 会被守卫送到 `/setup`；当前环境 `GET /api/auth/status` 返回 `{"needs_setup": false}`（2026-11-05 实测 200），该分支不可触发，详见 `setup.md`。
- **`last_login_at` 为 UTC 存储**：登录时写 `datetime.now(UTC)`（`auth.py:162`），`/users` 页面按浏览器本地时间格式化显示（`UsersView.vue:77-82`）。
- **P2-03 已 DONE（`cb05621`）**：`api/client.ts` 统一 15s 超时/`AbortSignal`，登录请求挂起会超时并显示友好中文错误。
- **登录密码与交易账号密码分离**：本页只改 Web 登录密码；CTP/SimNow 密码由 `/accounts` 的加密存储管理，两者互不影响（`docs/agents/backend.md`「多用户与配额」「账户隔离与多账号路由」）。
