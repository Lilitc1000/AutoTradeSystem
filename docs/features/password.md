# 修改密码（/password）功能基线
状态：2026-11-14 按当前代码/验收进度更新；F-34 已修（W12-A S-12 PASS：友好文案 + 5s 自动消失）；F-14 改密审计已随 D 批提交（`021a050`，审计单测覆盖）；P2-03 请求超时已 DONE（`cb05621`）；F-38 保持 DEFERRED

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

## 操作走查清单

| # | 操作 | 预期 | 用户判定 |
|---|---|---|---|
| 1 | 登录后点击顶栏“改密”。 | 进入 `/password`，卡片标题“修改密码”，右上只显示当前登录用户名（不显示用户 ID、资金账号或前置）；表单为当前密码、新密码、确认新密码（`App.vue:100`、`PasswordView.vue:40-85`）。 | ✅（D-03 旧口径已更新：仅显示名称，不暴露 ID/资金账号/前置） |
| 2 | 三个输入框都为空。 | “确认修改”按钮禁用（旧密码为空且新密码不足 8 位）（`PasswordView.vue:14-20`、`78`）。 | ⬜ 待场景确认（按钮禁用态未实测） |
| 3 | 只输入 7 位新密码。 | 按钮禁用，并显示行内提示“新密码至少 8 位”（`PasswordView.vue:79`）。 | ⬜ 待场景确认（7 位提示未实测） |
| 4 | 两次输入的新密码不一致。 | 按钮禁用，并显示行内提示“两次输入不一致”（`PasswordView.vue:80`）。 | ⬜ 待场景确认（不一致提示未实测） |
| 5 | 新密码与当前密码相同（其余合法）。 | 按钮禁用，页面没有单独提示说明原因（前端 `valid` 要求新旧不同，`PasswordView.vue:19`）。 | ⬜ 待场景确认（新旧相同无提示未实测） |
| 6 | 输入错误的当前密码和合法新密码后提交。 | 提交按钮 loading 结束，页面显示友好中文错误（如“当前密码不正确”），不出现 API 路径/状态码/JSON 原文；提示 5s 自动消失、可关闭；表单内容保留，可重试（`auth.py:267-273`、`PasswordView.vue:46-52`、`components/ErrorNotice.vue`）。 | ✅（F-34 已修，W12-A `6d66773` S-12 PASS；友好文案 + 5s） |
| 7 | 输入正确的当前密码和合法新密码后提交。 | 出现 success alert“密码已更新（下次登录使用新密码）”；三个输入框清空；页面停留在 `/password`，不自动登出或跳转（`PasswordView.vue:27-31`、`47`）。 | ⬜ 待场景确认（改密成功提示未实测） |
| 8 | 改密成功后继续在当前页面或切换到其他页面操作。 | 当前浏览器会话仍有效（后端已换发新 cookie），不需要立即重新登录（`auth.py:187-195`）。 | ✅ PASS（代码走查：改密后换发新 cookie，当前会话有效；K-06） |
| 9 | 在另一个浏览器/隐身窗口用同一账号保持旧会话，完成改密后回到旧窗口操作。 | 旧窗口下一次请求 401；刷新页面后回到 `/login`，需用新密码重新登录（`auth.py:80-81`；`docs/agents/test.md`：改密后旧会话 401 属预期）。 | ✅ PASS（auth.py token_version+1 + test.md：旧会话 401 属预期） |
| 10 | 退出登录后分别用新密码和旧密码登录。 | 新密码登录成功进入 `/dashboard`；旧密码登录失败并显示错误（`auth.py:150-160`）。 | ⬜ 待场景确认（新/旧密码登录未实测） |
| 11 | 未登录直接访问 `/password`。 | 被路由守卫重定向到 `/login`（`router.ts:30-39`）。 | ✅ PASS（router.ts 守卫：未登录业务页 → /login） |
| 12 | 改密请求挂起（慢网/后端无响应）。 | 按钮在等待期间 loading；请求层统一 15s 超时/`AbortSignal`，超时后显示友好中文错误（P2-03 DONE，`cb05621`）；页面级取消按钮仍属 U-07（`PasswordView.vue:22-37`、`78`）。 | ✅ PASS（P2-03 超时） |

## 已知限制/例外

- **错误提示已友好化（F-34）**：改密失败不再展示含接口路径/HTTP 状态/响应 JSON 的原文，改为 `ErrorNotice` 友好中文文案，5s 自动消失、可手动关闭；W12-A `6d66773` S-12 PASS。
- **成功文案与当前会话状态不完全一致**：提示“下次登录使用新密码”，但当前会话已换发新 cookie、无需重新登录；真正失效的是其他旧会话（`auth.py:190-195`）。
- **无全局 401 跳转（F-38，DEFERRED）**：旧会话失效后，页面请求只抛错并显示，不会自动跳登录；需要用户刷新页面触发引导探活（`stores/auth.ts:14-29`）。本期后置，不重复判 ❌。
- **密码规则只有长度与“新旧不同”**：无大小写/数字/符号组合、字典、历史密码限制（`auth.py:54`；`PasswordView.vue:17-19`）。
- **改密审计（F-14）**：自助改密成功写 `auth.password_change`，旧密码错误写 `auth.password_change_failed`（详情只记用户与原因，不含密码）；管理员在 `/users` 重置密码仍写 `user.reset_password`。**已随 D 批提交 `021a050`；`test_auth_router.py` 审计单测覆盖。**（`router/auth.py:12-13、259-290`、`user_service.py:194-199`）
- **无 CSRF token**：会话为 httpOnly + `SameSite=Strict` cookie（`auth.py:99-113`），依赖同源/单机部署前提；不是 JWT header 模式。
- **P2-03 已 DONE（`cb05621`）**：`api/client.ts` 统一超时/`AbortSignal`，改密请求挂起会超时并显示友好中文错误；不再无客户端超时。
