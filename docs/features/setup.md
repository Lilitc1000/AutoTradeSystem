# 首次初始化（/setup）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

`/setup` 是零用户时的首启引导页：创建首个管理员账号，成功后自动登录并进入 `/dashboard`。页面只在 `needs_setup=true` 时由路由守卫自动引导到达；已有用户时后端 bootstrap 返回 409，页面本身也会被守卫重定向，因此当前环境无法打开。

**数据来源**

- 首启判定：`GET /api/auth/status` 统计 `web_users` 行数，零用户返回 `{"needs_setup": true}`（`trading/router/auth.py:120-125`）。
- 建号接口：`POST /api/auth/bootstrap`，请求 `{username, password, password_confirm}`（`frontend/src/api/auth.ts:26-27`；`auth.py:128-148`）。已有用户返回 409“系统已初始化——请直接登录”；两次密码不一致返回 422“两次输入的密码不一致”；创建的用户固定 `role=admin`、`status=active`、`live_enabled=True`，并立即下发会话 cookie（`auth.py:130-147`）。
- 前端状态：`useAuthStore().setup()` 成功后设置 `user`、`needsSetup=false`、`ready=true`，再 `router.push("/dashboard")`（`stores/auth.ts:44-56`、`SetupView.vue:15-26`）。
- 字段校验：前端要求用户名非空、密码至少 8 位、两次一致才启用“创建并登录”，提交函数首行有 in-flight guard 并在提交前复核 valid（`SetupView.vue:16-41、68-76`）；后端 `BootstrapIn` 覆盖 `password`/`password_confirm` 为 8–128 位（`auth.py:55-63`）。以上 F-107/F-13 已提交 `b292c15`（`021a050` 为 F-13 后端主提交）。
- 页面外壳：登录/首启页不套侧栏与顶栏（`App.vue:22`、`74-76`）；`/setup` 只由守卫引导，侧栏没有入口。
- 会话：建号成功后的 cookie 规则与登录一致（httpOnly、SameSite=Strict、默认 7 天，`auth.py:99-113`、`settings.py:59-60`）。

**页面联动**

- 首启成功后该管理员拥有管理员权限，可访问 `/settlements`、`/users`。
- 后续用户的创建/禁用/配额/重置由 `/users` 管理；本页没有再次进入的入口。
- 当前环境 `needs_setup=false`：未登录访问 `/setup` → `/login`；已登录访问 `/setup` → `/dashboard`（`router.ts:30-39`）。

## 已知限制/例外

- **当前环境不可触发**：`needs_setup=false`，页面被守卫重定向；空库相关条目标 ⏸，不强行判 ❌。
- **密码规则已统一**：前端要求新密码至少 8 位，后端 `BootstrapIn` 也校验 8–128 位；绕过前端直接调 API 的短密码会 422，不再能创建短密码管理员。
- **首启并发已加锁**：`bootstrap` 在同一事务内先取 `pg_advisory_xact_lock` 再计数/插入，零用户窗口的并发/连按请求只允许一次成功（`auth.py:176-201`）；`test_auth_router.py` 覆盖。锁不改变“零用户窗口本身需靠网络边界保护”的部署要求。
- **零用户窗口的抢建风险**：`/api/auth/status` 与 `/api/auth/bootstrap` 均为公开接口；若系统在空库状态暴露到公网，任何访问者都可抢先创建管理员。部署时应先在本机完成首启或限制网络入口（`auth.py:120-148`）。
- **前端只校验长度与一致性**：用户名无字符集/大小写提示；用户名 1–64、密码最多 128（Pydantic 边界）。
- **首启审计**：`bootstrap` 创建首个管理员时写 `audit_log`（action=`auth.bootstrap`，actor=`system`，只记 user_id/username/role，不含密码），审计与建号同事务提交；后续 `/users` 创建用户仍写审计（`auth.py`、`user_service.py`）。
- **单次首启无二次确认**：点击“创建并登录”即创建管理员并登录，没有确认步骤；首启后不能通过页面撤销（只能由其他管理员在 `/users` 管理）。
- **P2-03 请求超时**：`apiFetch` 默认 15s 超时（长请求 60s/豁免），首启请求不再无限挂起；页面 loading 行为随之收敛。
