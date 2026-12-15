# 用户管理（/users）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

`/users` 是管理员的多用户管理页：列出全部 Web 用户，支持创建用户、调整角色/状态/实盘授权、设置资源配额、重置密码和删除用户。普通用户不能进入本页；其自身配额由 `/api/users/me/quota` 提供（本页不展示）。

**数据来源**

- 用户列表：`GET /api/users`（`frontend/src/api/users.ts:61`；后端 `trading/router/users.py:59-61`），必须管理员（`AdminUser` 依赖，普通用户 403）。返回 `id`、`username`、`role`、`status`、`live_enabled`、`last_login_at`、`created_at`、`quota`（`user_service.py:23-34`）。
- 创建：`POST /api/users`（`users.py:69-75`；`user_service.create_user`，`user_service.py:83-134`）。用户名唯一且非空、密码至少 8 位；默认角色 `user`；`live_enabled` 由前端开关传入。创建会写入默认配额行并记录 `audit_log`（`user.create`）。
- 编辑：`PATCH /api/users/{id}`（`users.py:77-89`；`user_service.update_user`，`user_service.py:136-183`）。可改 `role`、`status`、`live_enabled`。禁用时 `token_version + 1`，旧会话立即失效；不能禁用当前登录的自己；不能禁用/降级最后一个可用管理员。
- 配额：`PUT /api/users/{id}/quota`（`users.py:103-111`；`user_service.update_quota`，`user_service.py:202-224`）。六项：`max_strategies`、`max_versions_per_strategy`、`max_instances`、`max_live_instances`、`max_daily_backtests`、`max_symbols_per_instance`；范围 0–100000；写入记录 `audit_log`（`user.quota`）。
- 重置密码：`POST /api/users/{id}/reset-password`（`users.py:92-100`；`user_service.reset_password`，`user_service.py:185-200`）。密码至少 8 位；`token_version + 1` 使目标用户旧会话失效；记录 `audit_log`（`user.reset_password`）。
- 删除：`DELETE /api/users/{id}`（`users.py:114-123`；`user_service.delete_user`，`user_service.py:234-248`）。不能删除自己；不能删除最后一个可用管理员；记录 `audit_log`（`user.delete`）。
- 权限与角色：路由守卫在进入 `/users` 前检查 `auth.user.role === 'admin'`，否则重定向 `/dashboard`（`router.ts:41-52`）；后端 `require_admin` 以数据库角色为准（`router/auth.py:88-92`）。侧栏“用户”入口仅管理员可见（`App.vue:24-37`）。
- 配额生效：管理员不受配额限制；普通用户的策略/版本/实例/回测创建在事务内取 per-user advisory lock 后计数校验（`application/quota_service.py:1-160`；调用点 `strategy_service.py:87-88`、`130-131`、`228`；`backtest_service.py:202`）。实盘授权仅限制 `LIVE` 实例创建/启动。

**页面联动**

- 登录用户 `live_enabled` 决定其能否创建/启动 LIVE 实例（普通用户）；管理员绕过。
- 禁用/重置密码会使目标用户旧会话失效，对方下一次请求 401，刷新页面回 `/login`。
- 删除用户会级联删除其策略、版本、实例、回测任务和交易账号；订单/成交/结算保留但 `account_id` 被置空（见已知限制）。
- 登录页的“最近登录”时间来自本页 `last_login_at`，由 `POST /api/auth/login` 更新。

## 已知限制/例外

- **弹窗内错误**：创建、权限、配额、重置密码失败时错误渲染在对应弹窗内（`modalError`），不再被遮罩挡住；W12-A 已修 UsersView（F-30 局部闭环）。
- **重置自己密码不处理会话失效（F-36，DEFERRED）**：重置接口只递增 `token_version`，不重新下发当前会话 cookie；管理员重置自己后页面停在 `/users`，后续请求 401，且前端没有全局 401 跳转。
- **删除用户级联交易账号**：`trade_accounts.owner_id` 为 `ON DELETE CASCADE`，保护单 `account_id` 亦为 CASCADE；订单/成交/结算的 `account_id` 为 SET NULL。确认框现已明确这些影响。**S-11 文案/确认要求已关闭**；但“删除一个拥有交易账号的用户”的真实页面级联删除尚未单独实测，属于场景 20 的非阻塞证据缺口。
- **前端过度禁用已禁用管理员（F-35，DEFERRED）**：删除按钮禁用条件是 `role === 'admin' && adminCount <= 1`，`adminCount` 只统计 active 管理员；仅剩 1 名 active 管理员时，已禁用管理员行也无法从 UI 删除，尽管后端允许删除。
- **最后管理员保护（F-95，已 CLOSED）**：`user_service.py` 用 `pg_advisory_xact_lock` 串行化“保留至少一个可用管理员”的 check-then-act；并发 disable/demote/delete 只有 1 个成功。
- **角色变更不刷新当前前端身份**：`auth.user.role` 只在登录/引导探活时写入；管理员把自己降级后，侧栏仍显示“用户/结算”，直到刷新页面重新 `/me`；期间进入 `/users` 会因后端 403 失败。
- **新建管理员的“实盘”标签可能显示未开通**：前端创建时始终传 `live_enabled`（默认 false），后端仅在字段为 `None` 时才按角色默认。管理员实际不受实盘授权限制，标签与提示“管理员始终可用”容易混淆。
- **无分页/搜索/排序**：列表按 `id` 升序返回全部用户，页面一次性渲染。
- **只设上限不显示用量**：配额弹窗只能设置六项上限，页面不显示用户当前策略/实例/回测用量；列表只展示其中四项。
- **审计只写库不展示**：创建/更新/配额/重置/删除都会写 `audit_log`，页面没有审计入口。
- **P2-03 无客户端超时**：所有用户管理请求没有超时/取消，可能长时间 loading。本轮不重复判 ❌（P2-03 已登记）。
- **管理页不涉及交易账号归属**：P2-01 / P2-02 针对下单与账号激活，与本页无直接关系，不在本页判定。
