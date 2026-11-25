# 账户·鉴权·运维系统行为基线

状态：2026-11-14 技术处置 30/30 已归类（原“剩余 1 待复验 #13”已 PASS）；D 批 `021a050` 与 `b24836e` 已回填 F-12/F-13/F-14/P2-01/P2-02/P2-07 为 PASS；F-04/F-05/F-49/F-61/F-100 等仍 DEFERRED/OPEN 项保留

> 本文件覆盖**没有独立页面**的账户、鉴权与运维系统行为，供用户逐条裁决。
> 页面层操作（登录/首启/改密/用户管理/交易账号页）的 UI 走查已在
> `docs/features/login.md`、`setup.md`、`password.md`、`users.md`、`accounts.md` 中列出，
> 本文件不复述页面操作，只覆盖其背后的 API、数据库、Redis、进程与部署行为。
>
> **执行声明**：本轮只生成清单，未执行任何创建/删除用户、改密、重置、重启、迁移、
> 清理数据或写 `.env` 的操作。表中命令均需用户授权后在 dev 环境执行；凭据一律通过
> `$ATS_ADMIN_USER` / `$ATS_ADMIN_PASS` / `$POSTGRES_*` / `$REDIS_PASSWORD` 等
> 环境变量引用，禁止把变量值回显到终端或文档。临时 cookie/输出放在 `/tmp/opencode/`，
> 走查结束删除。命令中的 `<容器>`、`<service>`、`<id>`、`<新依赖>` 为待替换占位。

## 功能描述

**覆盖范围**：Web 工作台的系统级鉴权与账户归属、多用户隔离、用户/交易账号生命周期、
数据库迁移与部署流程、进程运行态与告警、备份/soak 状态、安全边界。

**数据来源（代码与运行接口）**

- 鉴权：`backend/src/futures_trading/trading/router/auth.py`（登录/登出/首启/改密/`get_current_user`/`require_admin`）、
  `common/security.py`（PBKDF2 + JWT HS256 + `token_version`）、`common/settings.py`（会话天数/secure/密钥）。
- 用户与配额：`trading/router/users.py`、`trading/application/user_service.py`、
  `trading/application/quota_service.py`。
- 交易账号：`trading/router/accounts.py`、`trading/application/account_service.py`、
  `trading/infrastructure/persistence/models.py`（`TradeAccount.owner_id`、唯一索引）。
- 多用户隔离：`trading/router/trading.py`（`_owned_account_ids`）、`manual_order.py`、
  `protective_orders.py`、`strategies.py`、`backtest.py`、`stream.py`、`preferences.py`。
- 进程与运行态：`processes/{trade_gateway,strategy_core,api_dashboard,md_gateway,tq_stream,maintenance,base}.py`、
  `sandbox.py`、`scripts/dev/ats.py`、`scripts/dev/ensure_env.py`、`.devcontainer/*`。
- 数据库：`backend/migrations/versions/*.py`、`backend/migrations/env.py`、`backend/alembic.ini`。
- 契约真相源：运行中的 `http://127.0.0.1:8000/openapi.json`；本文引用代码行号为当前工作区版本，
  与 OpenAPI 冲突时以运行行为准（AGENTS.md #8）。

**与其他页面/进程的关系**

- Web 页面（login/setup/password/users/accounts/dashboard/strategies/backtest 等）只消费本文描述的 API；
  页面条目不复述，但本文条目可在页面之外用 curl/SQL/Redis/docker 复核。
- `trade_gateway` 是唯一交易出口（`--profile trade` 启动），按激活账号建立独立 CTP 会话；
  `strategy_core` 每实例一个 bwrap 沙箱 worker；`api_dashboard` 提供 API + FillWriter/BarAccumulator；
  `md_gateway`/`tq_stream` 提供行情；`maintenance` 每日 16:30 做数据维护；`backtest_worker` 消费回测队列。
- 后台无独立运维页面：`/healthz`、Redis 心跳/对账键、`docker compose ps`、容器日志是唯一观测面。

## 操作走查清单

| # | 验证项 | 操作/证据（命令/API/SQL/日志） | 预期 | 用户判定 |
|---|---|---|---|---|
| 1 | 登录会话 cookie 属性 | `curl -si -c /tmp/opencode/ats.cookies -X POST http://127.0.0.1:8000/api/auth/login -H 'Content-Type: application/json' -d "{\"username\":\"$ATS_ADMIN_USER\",\"password\":\"$ATS_ADMIN_PASS\"}" \| sed -E 's/(ats_session=)[^;]+/\1<redacted>/'`；浏览器 Application → Cookies 与 Console `document.cookie` 对照（不要复制 token 值） | `Set-Cookie: ats_session=<redacted>; HttpOnly; Max-Age=604800; Path=/; SameSite=Strict`；`secure` 取决于 `WEB_COOKIE_SECURE`（默认 false）；`document.cookie` 读不到 `ats_session`（`router/auth.py:98-110`、`common/settings.py:59-60`） | ✅ PASS（2026-11-07 运行证据 `auth-cookie-20261107-0252`：登录 200，`Set-Cookie: ats_session=<redacted>; HttpOnly; Max-Age=604800; Path=/; SameSite=strict`，无 `Secure`（`WEB_COOKIE_SECURE` 默认 false）；浏览器实测 `httpOnly=true`、`sameSite=Strict`、`secure=false`、`path=/`、expires≈7 天，`document.cookie` 为空且不含 `ats_session`。头值 `strict` 小写与文档 `Strict` 仅大小写差异，语义一致） |
| 2 | 公开端点与受保护路由边界 | 无 cookie：`curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/healthz`、`/api/auth/status`、`/api/trading/orders`、`/api/accounts`、`/api/stream?channels=trade.fill` | `/healthz` 200；`/api/auth/status` 200；`/api/auth/login` 可 POST；其余业务/SSE 端点 401（`processes/api_dashboard.py:73-86`；`router/auth.py:57-82`） | ✅ PASS（无 cookie 401、healthz 200，multiuser perm_*） |
| 3 | 首启 bootstrap：零用户建首个管理员 | 空库/测试库：`GET /api/auth/status` → `POST /api/auth/bootstrap`（两次密码不一致；再合法创建；再次调用）。当前环境 `needs_setup=false`，空库分支标 ⏸ | 零用户时 `needs_setup=true`；密码不一致 422；合法请求创建 `role=admin`、`status=active`、`live_enabled=true` 并下发 cookie；已有用户再调 409“系统已初始化——请直接登录”；不创建 `user_quotas` 行（配额读取回退默认值）；bootstrap 建号同事务写 `audit_log(action=auth.bootstrap)`（F-14 已提交 `021a050`，`auth.py:196-201`、`user_service.py`） | ⏸ BLOCKED（needs_setup=false，空库不可得；审计代码分支已由单测覆盖） |
| 4 | 首启密码长度与并发窗口（疑似缺口） | 代码审查 `BootstrapIn`/`CredentialsIn`；空库并发两个不同用户名的 bootstrap（⏸ 当前不可触发；可在测试库复现） | 后端 `BootstrapIn` 校验密码 8–128 位（与前端一致）；bootstrap 计数与插入同事务并先取 `pg_advisory_xact_lock`，零用户窗口并发只允许一次成功（F-13 已提交 `021a050`，`router/auth.py:52-63,176-201`；`test_auth_router.py` 覆盖） | ✅ PASS（F-13 已修并提交；空库运行态受 needs_setup=false 不实测） |
| 5 | 禁用用户即时失效，重新启用后旧会话仍失效 | admin 建临时用户 A 并让 A 登录（cookie jar A）；admin `PATCH /api/users/{id} {"status":"disabled"}`；A 调 `/api/auth/me`；再改回 `active`，A 再调 `/api/auth/me`（走查后删除临时用户） | 禁用后 A 下一次请求 401“账号已被禁用”；重新启用后旧 cookie 仍 401（`token_version` 已 +1，JWT 中 `ver` 不匹配）；需重新登录（`user_service.py:166-172`、`router/auth.py:76-81`） | ✅ PASS（crud-20261106-0138 禁用/重新启用） |
| 6 | 改密/重置的 token_version 链与审计覆盖 | 用户 A 两个 cookie jar；A 改密后旧 jar/新 jar 调 `/api/auth/me`；admin 重置 B 密码后 B 旧 jar 调 `/api/auth/me`；SQL：`SELECT action,actor,detail FROM audit_log WHERE action LIKE 'user.%' ORDER BY id DESC LIMIT 20;`；登录/登出/bootstrap 后再查 | 改密校验旧密码、递增 `token_version`、给当前浏览器换发新 cookie，其他旧会话 401；重置密码同样递增 `token_version` 并写 `user.reset_password`；**bootstrap/登录成功与失败/登出/自助改密/账号 CRUD 均写 `audit_log`**（F-14 已提交 `021a050`）；登录仍更新 `last_login_at`。 | ✅ PASS（F-14 已随 D 批 `021a050` 提交；`test_auth_router.py` 覆盖） |
| 7 | 无状态 JWT 的登出语义与会话密钥 | 登出后复用登出前的 cookie 调 `/api/auth/me`；`if grep -q '^JWT_SECRET_KEY=.' .devcontainer/.env; then echo configured; else echo missing; fi`（只输出状态，不回显值）；启动日志查 `JWT_SECRET_KEY 未配置` warning | `logout` 只清浏览器 cookie，服务端不吊销；已复制的旧 cookie 在 `exp` 前仍可用；`JWT_SECRET_KEY` 未配置时进程内随机，进程重启后全部会话失效；`WEB_COOKIE_SECURE` 默认 false（`router/auth.py:167-171`、`common/security.py:34-45、69-89`） | ✅ PASS（2026-11-07 运行证据 `auth-cookie-20261107-0252`：登出返回 200 + `Max-Age=0`，复用登出前旧 cookie 调 `/api/auth/me` 仍 200——服务端不吊销，与 `auth.py:167-171` 注释一致；`JWT_SECRET_KEY` = configured（仅查键存在，未回显值），`api_dashboard` 启动/运行日志无「JWT_SECRET_KEY 未配置」warning，登录→校验跨请求成功；`WEB_COOKIE_SECURE` 未在 `.env` 出现、effective=False，实测 cookie 无 `Secure`。未配置密钥的随机分支本次未触发，由代码审查覆盖（`security.py:34-45`）） |
| 8 | 管理员权限矩阵（角色以数据库为准） | 普通用户 cookie 依次调 `GET/POST /api/users`、`PATCH /api/users/{id}`、`POST /api/users/{id}/reset-password`、`POST /api/trading/settlements/import`、`GET /api/trading/reconciliation`、`POST /api/backtest/scan`；admin 各调一次对照 | 普通用户 403“需要管理员权限”（或接口内 403；参数扫描普通用户为 403）；admin 200/202；`require_admin` 每次从 DB 读用户，忽略 JWT 里的旧 `role`。F-60 已随 D 批 `021a050` 提交。 | ✅ PASS（multiuser perm_* 403 矩阵；F-60 403 PASS） |
| 9 | 交易账号 owner 归属与可见范围 | 普通用户 A/B 各建账号；SQL `SELECT id,owner_id,is_active FROM trade_accounts ORDER BY id;`；A 对 B 的账号调 `PUT/DELETE /api/accounts/{id}`、`POST .../test`；admin 调 `GET /api/accounts` | 创建时 `owner_id=当前用户 id`；普通用户列表仅本人账号，越权操作返回 404“账号不存在”；admin 列表返回全部 owner，且可操作任意账号（`accounts.py:54-146`、`account_service.py:58-82`、`models.py:509-511`） | ✅ PASS（crud-20261106-0138 账号 CRUD；读隔离 404） |
| 10 | 每 owner 单激活 + 首账号自动激活 | 同一用户创建第二个账号；对第二个调 `POST /api/accounts/{id}/activate`；SQL 查两行 `is_active`；`\d trade_accounts` 确认部分唯一索引 `uq_trade_accounts_owner_active` | 首个账号自动 `is_active=true`；激活第二个时同 owner 其他行被原子置 false；每个 owner 最多一条 active（DB 部分唯一索引兜底）；admin 可以为任意 owner 激活（`account_service.py:84-107、151-179`；`migrations/versions/a3b4c5d6e7f8_account_ownership.py:38-41`） | ✅ PASS（crud-20261106-0138 激活/重复 409） |
| 11 | admin 多 owner 的 activeId 取第一个 is_active（P2-01） | 准备两个 owner 各有激活账号，admin 登录；`GET /api/accounts` 看列表顺序；Pinia devtools 或 Console 读取 `useTradeAccountsStore().activeId`；再以 admin 下单并 SQL 查 `orders.account_id` | 列表/摘要默认本人账号；admin 显式 `owner_id` 才看他人且只读，不会因列表首个 `is_active` 切到他人 active；顶栏 `activeId` 只认本人 active 账号（P2-01 DONE `b24836e`；`accounts.py`、`stores/tradeAccounts.ts`）。 | ✅ PASS（P2-01 已提交 `b24836e`；R0 1952 + 前端 414 Vitest） |
| 12 | 手动下单 account_id 字段（P2-02） | 审查 `POST /api/trading/orders` 请求体；普通用户 A 下单后 SQL `SELECT order_id,account_id,status FROM orders ORDER BY id DESC LIMIT 5;`；admin 在自己 owner 无激活账号时下单；admin 有自己账号时下单 | `ManualOrderIn`/`CloseTaskIn` 的 `account_id` **必填**，前端显式携带；普通用户只能下到自有账号，admin 必须显式指定且只校验账号存在（P2-02 DONE `b24836e`）；本项旧口径“请求体无 account_id、固定当前用户激活账号”已作废。 | ✅ PASS（P2-02 已提交 `b24836e`） |
| 13 | 手动平仓 fail-closed / B 口径与柜台快照新鲜度 | Redis TTL/对账键；对账失败前后分别 `POST /api/trading/close-tasks` 与旧端点 `POST /api/trading/orders`（`offset=CLOSE`）；`R1:test_manual_close_runner.py` | **用户路径（close-tasks）**：快照/对账不可用仍创建 `PENDING/UNPLANNED` 任务（202），后台每轮 attempt 前实时柜台持仓查询成功、只减仓、量已裁剪才报单，不用过期 Redis 快照或本地 trades；查询失败则 `WAIT`。**旧端点 POST /orders** 仍保留同步 409 fail-closed。开仓/非减仓仍 fail-closed。 | ✅ PASS（F-10 真实 CTP 只减仓路径；旧端点保持原行为） |
| 14 | 订单/成交/持仓/结算的普通用户隔离 | A、B 各有账号与历史数据；A 不带 `account_id` 调 `/api/trading/{orders,trades,positions,settlements,account-summary}`；A 再传 B 的 `account_id`；admin 不带/带 `account_id` 各调一次；SQL 对照 `account_id` | 普通用户只返回本人账号数据；传他人 `account_id` 返回 404“交易账号不存在”；admin 不带 `account_id` 返回全量且 `aggregate=true`；历史 `account_id IS NULL` 的结算行普通用户不可见（`trading.py:67-73、267-505、762-786`） | ✅ PASS（multiuser-20261106-012248 iso_*） |
| 15 | 保护单 owner/account 隔离 | A/B 各有保护单；B 用 A 的 `account_id` 调 `POST /api/protective-orders`；A 调 `GET /api/protective-orders`；A 调 `PATCH /api/protective-orders/{id}`、`POST /api/protective-orders/{id}/cancel` 操作 B 的保护单；admin 列表对照；SQL `SELECT owner_id,account_id,status FROM protective_orders;` | 普通用户只能用本人账号创建；列表/修改/撤销只含本人；越权返回 404“交易账号不存在/保护单不存在”；admin 可见全部（`protective_orders.py:48-118`、`protective_order_service.py:107-115`） | ✅ PASS（multiuser-20261106-012248 保护单隔离） |
| 16 | 策略/回测隔离与实盘授权 | A/B 各有策略与回测；B 调 `GET /api/backtest/runs/{A_run_id}`、`POST .../cancel`；B 调 `POST /api/strategies/instances/{A_instance}/start`；普通用户启动 `mode=LIVE` 实例；`GET /api/users/me/quota`；admin 对照列表 | 普通用户只看到本人策略/实例/回测；访问他人资源 404“无权访问该策略资源”或 404；LIVE 实例需本人 `live_enabled=true`（admin 视为已授权）；配额只约束普通用户，admin 绕过；`/me/quota` 只返回本人配额（`strategies.py:98-130`、`strategy_service.py:276-299、547-551`、`backtest.py:61-62、136-180`、`users.py:64-66`） | ✅ PASS（multiuser-20261106-012248 策略/回测隔离） |
| 17 | SSE 频道按用户/账号作用域 | 普通用户 A 的 cookie 订阅 `GET /api/stream?channels=...`（正确作用域频道 `trade.fill.acct.<account_id>`/`trade.order.status.acct.<account_id>`/`signal.outcome.owner.<owner_id>`；订阅全局 `trade.fill`/`trade.order.status`/`signal.outcome` 应 400 `CHANNEL_SCOPE_REQUIRED`）；同时用户 B 下单/成交或运行策略产生信号；观察 A 的 SSE 帧与前端 trading store 信号流/成交流 | 已实现作用域频道 + 双写（`trade.fill.acct.<account_id>`、`trade.order.status.acct.<account_id>`、`signal.outcome.owner.<owner_id>`）：A 只收到本人/本人账号帧，收不到 B 的成交、订单结果与信号；越权/不存在 404；前端按作用域订阅、切换账号重建订阅。F-11 已 CLOSED（W12-A；真实双写 B-012 3 status/2 fill 捕获）。 | ✅ PASS（F-11 已修；W12-A；B-012） |
| 18 | TQSDK 全局凭据写权限 | 管理员/普通用户 cookie 分别调 `POST /api/preferences/tq-credentials`；`GET` 看掩码；检查 `.env` 仅确认键名 | 写入接口限制 **admin**（普通用户 403），任何用户不能改写全局 `.env` 的 TQ 凭据；读取接口只返回 `has_credentials` 与掩码，不回显明文。F-12 已随 D 批 `021a050` 提交，`test_preferences_router.py` 覆盖。 | ✅ PASS（F-12 已提交 `021a050`） |
| 19 | 删除用户级联与审计缺口 | 测试库/授权后：创建临时用户 → 建账号/保护单/策略/回测 → `DELETE /api/users/{id}`；SQL 查 `strategies/strategy_versions/strategy_instances/backtest_runs/backtest_trades/user_quotas/user_preferences/trade_accounts/protective_orders/orders/trades/settlements/daily_pnl`；查 `audit_log` | 策略/版本/实例/回测/配额/偏好/交易账号随用户级联删除；保护单随 owner 和账号删除；`orders/trades/settlements/daily_pnl` 保留但 `account_id` 置空；写 `user.delete` 审计，被级联删除的对象无逐项审计；删除用户会连带删除其交易账号。**F-14 审计覆盖已随 `021a050` 修复**；删除用户级联交易账号仍为 F-05 DEFERRED。 | ❌ FAIL（F-05 级联删账号仍 DEFERRED；F-14 审计已修） |
| 20 | 删除交易账号级联与审计缺口 | 测试库/授权后：`DELETE /api/accounts/{id}`；SQL 查 `protective_orders` 是否消失、`orders/trades/settlements/daily_pnl.account_id` 是否置空；查 `audit_log`；普通用户再查历史订单/成交 | 保护单随交易账号删除；历史订单/成交/结算/日切保留但 `account_id` 置空；账号删除写审计（F-14 已随 `021a050` 修复）；API 仍无二次确认、级联语义未改（F-04 DEFERRED）；普通用户因归属为空看不到这些历史行，admin 仍可见（`account_service.py`；`models.py`；`accounts.md` 已知限制） | ❌ FAIL（F-04 删除账号二次确认/级联语义仍 DEFERRED；F-14 审计已修） |
| 21 | 账号切换对运行中策略与网关会话的影响 | 运行一个非 SHADOW 实例后切换该用户激活账号；观察 `strategy_logs`/`risk_events`/`audit_log` 与实例 `status`；停用某账号后看 `trade_gateway` 日志“保留旧会话 300s 接收延迟回报” | 实例启动时绑定一次 `runtime_account_id`。**W-MA-D 起切换不再无条件停实例**：旧实例转 `DRAINING`，只要绑定账号仍 active 或 retained（持仓/保护/减仓 PENDING）就继续执行减仓/保护、不产生新 OPEN；仅当账号离线（既非 active 也非 retained）才置 STOPPED + P0 `STRATEGY_ACCOUNT_BINDING_CHANGED` + 审计；回切不自动恢复 RUNNING。停用账号的网关旧会话按 retained 保留，期间新开仓立即拒绝（`strategy_core.py:108-131,320-345`；`trade_gateway.py`） | ⏸ BLOCKED（需 W-MA-F 真实链路/交易时段） |
| 22 | compose 部署拓扑与启动方式 | `docker compose -f .devcontainer/docker-compose.devcontainer.yml ps`；`docker exec <容器> date`；`docker inspect <容器> --format '{{range .Config.Env}}{{println .}}{{end}}' \| grep '^TZ='`（只过滤 TZ，不输出其他环境变量）；`curl -s http://127.0.0.1:8000/healthz \| jq` | app + db + redis + md_gateway + tq_stream + maintenance + strategy_core + backtest_worker + api_dashboard + frontend 常驻；`trade_gateway` 仅 `--profile trade` 启动；`e2e` 仅 `--profile e2e`；所有服务 `TZ=Asia/Shanghai`；db/redis 有 healthcheck；进程容器 `restart: unless-stopped`（`.devcontainer/docker-compose.devcontainer.yml`；`docs/agents/ops.md:39-56`） | ✅ PASS（system-readonly-20261106-0104 容器/磁盘） |
| 23 | 依赖变更必须重建共用镜像 | `git diff -- backend/pyproject.toml`；变更后 `docker compose -f .devcontainer/docker-compose.devcontainer.yml --env-file .devcontainer/.env build && ... up -d`；`docker exec devcontainer-maintenance-1 python3 -c "import <新依赖>"`；核对镜像 Python 版本 | 10 个进程共用 `devcontainer-app:latest`；只在容器内 `uv run --with` 注入不是长期方案；镜像基础为 Python 3.12（`Dockerfile:1`、`backend/pyproject.toml:5`），与 AGENTS.md 项目卡写的 3.13 不一致（以镜像/代码为准）；验证 import 成功（`docs/agents/ops.md:51-53`、`backend.md:75-80`） | ✅ PASS（K-02 镜像 Python 3.12，system-readonly-0104） |
| 24 | alembic 迁移与迁移前备份 | `docker exec devcontainer-app-1 bash -lc 'cd /workspace/backend && alembic current && alembic heads'`；MIG：测试库 `alembic upgrade head && alembic current`；有 downgrade 的迁移再 `alembic downgrade -1` 后重新 upgrade；迁移前 `PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -Fc -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" > /tmp/opencode/ats-$(date +%F).dump` | `migrations/env.py` 优先 `DATABASE_URL`，其次 settings；容器启动脚本**不自动迁移**（`startup.sh` 无 alembic）；升级后需重启 `api_dashboard`；迁移前必须手工 `pg_dump` 备份（无自动备份脚本）；`b4c5d6e7f8a9_order_account_backfill` 的 downgrade 为空操作，数据归属不可回滚（`migrations/env.py:1-25`、`b4c5d6e7f8a9_order_account_backfill.py:24-30`、`docs/agents/ops.md:54`、`test.md:115、121-122`） | ✅ PASS（system-readonly-20261106-0104 迁移；F-61 备份另记 #29） |
| 25 | 运行态进程新鲜度（容器 Up 时间不算证据） | `docker compose ... ps`；`docker exec <service> ps -eo pid,lstart,cmd`；`stat -c '%y' backend/src/futures_trading/processes/<service>.py`；`docker exec <service> date` | 进程启动时间必须晚于源码 mtime；compose 命令无 `--reload`/watch，改代码后必须重启对应进程容器才加载新代码；`tq_stream`/`md_gateway` 重启时行情短暂中断属正常（`docs/agents/ops.md`；`test.md`；compose `command`）。**2026-11-14 实测**：tq_stream 进程 00:38:59 晚于源码 11-12 23:57、backtest_worker 11-13 18:35 晚于源码 11-12 22:25（均已加载新代码）；**strategy_core 进程 11-13 18:35:57 早于源码 11-14 00:11:42，仍运行旧代码（P1-3 未解除）** | ❌ FAIL（P1-3 strategy_core 进程早于源码 mtime；E-07/P2-3 已解除） |
| 26 | `/healthz` 与进程心跳覆盖范围 | `curl -s http://127.0.0.1:8000/healthz \| jq`；`docker exec devcontainer-redis-1 REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --no-auth-warning --scan --pattern 'autotrade:proc:*:hb'`；对每个键查 `TTL`；停掉一个进程后重查 | `/healthz` 公开，返回 `db`/`redis` + `md_gateway`/`strategy_core`/`trade_gateway`/`backtest_worker` 心跳；心跳每 5s 刷新、TTL 15s；`tq_stream`/`maintenance`/`api_dashboard` 不写心跳（`api_dashboard.py:49、89-112`、`base.py:20-21、77-92`）；无外部告警通道，异常只体现在 healthz/日志/RiskEvent | ✅ PASS（healthz 实测，F-47 覆盖不全已记录） |
| 27 | 账号级对账状态、TTL 与 fail-closed 权限 | admin `GET /api/trading/reconciliation`、普通用户同接口；Redis 读 `trade:reconcile:<id>`、`...:block:<id>` 与 TTL；对账失败时分别试开仓/平仓/保护单 | admin 可查（普通用户 403）；账号级键 TTL 120s；`block` 值 0/1；`ok=false` 时 `_AccountRouter` 拒绝经它路由的开仓/非减仓报单；**保护单**与 **F-10 人工平仓任务**直接走 `session.executor`、不经 Router，只减仓且实时持仓可信时放行（F-09 B 口径）；旧端点手动平仓仍走 Router + 快照 409；快照新鲜度阈值 180s 大于 TTL 120s（`trading.py`、`trade_gateway.py`、`manual_close_runner.py`、`manual_order.py`） | ✅ PASS（E-03 ok=true/block=0；perm 403；F-10 真实 CTP PASS） |
| 28 | maintenance 定时、CTP 服务窗口与磁盘水位 | `docker logs --tail 200 devcontainer-maintenance-1`；`docker logs --tail 200 devcontainer-md_gateway-1`；`docker logs --tail 200 devcontainer-trade_gateway-1`；`docker exec devcontainer-redis-1 REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --no-auth-warning GET autotrade:proc:tq_stream:hb`；`SQL:SELECT id,ctp_session_profile FROM trade_accounts WHERE is_active;`；`du -sh backend/data/bars backend/data/backtest`；查看 lifecycle 输出 | `maintenance` 每日 16:30 触发，先 `is_trading_day`（非交易日整条跳过、日历不可用 fail-closed，K-04）后依次 pause tq_stream → `backfill.py --with-secondary`（只补 day+1m）→ resume → `build_intervals.py` → `lifecycle.py --interval min1 --days 7 --apply` → `verify_data.py --cross`（F-81 已闭环）；active 账号 `trade_accounts.ctp_session_profile`（**CTP 服务窗口**三档：`STANDARD` 工作日日盘 08:55–15:16 + 夜盘 20:55–次日 02:35、`DAY_ONLY` 工作日 08:55–15:16 无夜盘、`SIMNOW_7X24` 每天 16:00–次日 09:00；318 已显式 7x24）**同时门控行情与交易连接**：窗口外 `md_gateway` 主动 pause、`trade_gateway` 不启动/不重连并 INFO 下次窗口开启，恢复后自动 resume/建连，**不按账号名/前置/env 猜**；`CTP_MD_SESSION_GATE=1` 只是行情门控总开关（=0 关闭行情门控，排障用）；`tq_stream` 无门控常驻；无磁盘阈值告警，lifecycle 只清 tick/min1，不清理 `data/backtest/`（`maintenance.py`、`backfill.py`、`md_gateway.py`、`trade_gateway.py`、`ctp_session_profile.py`、`tq_stream.py`、`ops.md`、`inventory.md §8.9`） | ✅ F-81 已闭环；CTP 服务窗口按 `ctp_session_profile`（F-80-D 已提交 `4dfdb60`；K-04/K-05 文档债保留） |
| 29 | 备份/恢复现状与 soak 状态 | 查 `/tmp/opencode/*.dump` 与 `docs/`/脚本中的备份说明；`git check-ignore -v backend/data`；历史 soak 脚本已删除（无需 `pgrep`）；`ls -l /tmp/m4f2_soak.log`；查 `docs/backlog.md` B-004/B-005/B-008/B-009 状态 | 无自动 DB 备份；迁移/修复前手工 `pg_dump -Fc`（示例见 `repair_legacy_duplicate_orders.py`）；`backend/data/bars/`、`backend/data/backtest/` 无备份且 gitignore；Redis `--appendonly yes` 只保证 Redis 持久化，pub/sub 无回放；**B-004 已 SUPERSEDED（SHADOW 移除）**；**B-005 综合 soak 已重定义并 DEFERRED**（触发=W-MA-F+代码冻结，范围 `backlog.md §1.1`）；B-008 无云 VM ⏸ BLOCKED；B-009 TTS 仅测试、1009 探针级 RESOLVED（`backlog.md`、`test.md`；历史 soak 脚本已删除） | ❌ FAIL（F-61 0 字节 dump 仍 OPEN；B-008 BLOCKED；B-004 SUPERSEDED / B-005 DEFERRED） |
| 30 | append-only 审计、凭据边界与外部终端双会话 | 审查 `models.py` 表注释与 `audit_log` 约束（`\d audit_log`）；`rg -n "delete\(AuditLog\|DELETE FROM audit_log" backend/src scripts`；`rg -n "password" backend/src` 看日志/异常是否会带明文；检查 `trade_gateway` 与外部 CTP 终端同时登录同一账号的行为（⏸ 需真实账号/交易时段） | `audit_log`/`trades`/`risk_events` 的 append-only 只是代码约定，无 DB 触发器/权限强制；历史 soak 脚本（已删除）曾删除自身审计行、修复脚本可改历史数据，属例外；`trade_accounts` 密码/AuthCode 用 Fernet 加密且 API 永不回显，JWT 密钥与加密密钥来自 `.env`；同一 CTP 资金账号只允许一个 td 会话，外部终端与 `trade_gateway` 同时登录会互踢，日常只保留一个交易出口（`models.py`、`account_service.py`、git 历史中的历史 soak 脚本、`backend.md`） | ❌ FAIL（append-only 无 DB 强制；F-49/F-100 DEFERRED；双会话 BLOCKED） |

## 已知限制/例外

> 以下为现状记录，不是建议修复；标「疑似」的条目请在裁决时给结论（✅接受 / ❌不是我要的）。

### backlog 既有项（必须保留）

- **B-008 云端权限与配置验证**：无云 VM，`SYS_ADMIN + seccomp=unconfined`、2C8G 容量尚未在云端验证；标 ⏸ BLOCKED，不计代码失败（`docs/backlog.md`、`ops.md`）。
- **B-009 TTS 1009 / 测试残留**：TTS 仅测试、不生产化；1009 已达探针级 RESOLVED，残留仓位用 TickTrader/柜台清理，不阻塞主系统（`docs/backlog.md`、`backend.md`）。
- **P2-01 admin 多 owner `activeId`（已 DONE `b24836e`）**：列表/摘要默认本人账号，admin 显式 `owner_id` 只读；顶栏 `activeId` 只认本人 active 账号（`accounts.py`；`frontend/src/stores/tradeAccounts.ts`）。
- **P2-02 下单 `account_id`（已 DONE `b24836e`）**：`ManualOrderIn`/`CloseTaskIn` 的 `account_id` 必填，普通用户只能下到自有账号，admin 显式指定。
- **B-004 / B-005 soak**：B-004（24h SHADOW）已 SUPERSEDED（SHADOW 移除）；B-005 综合 soak 已重定义并 DEFERRED（触发=W-MA-F+代码冻结，范围 `backlog.md §1.1`）；当前无运行进程/日志。

### 鉴权与账户生命周期（疑似缺陷）

- **首启短密码（F-13，已提交 `021a050`）**：bootstrap 密码 8–128；前端同样 8 位约束。
- **并发 bootstrap（F-13，已提交 `021a050`）**：计数与插入同事务并取 `pg_advisory_xact_lock`，并发/连按只允许一次成功。
- **删除用户级联交易账号**：`trade_accounts.owner_id` 是 `ON DELETE CASCADE`；删除用户会连带删除其交易账号，并级联删除保护单、把历史订单/成交/结算/日切的 `account_id` 置空；确认框与审计只覆盖“用户删除”，不覆盖这些级联后果。历史上已踩过“删除临时用户前不恢复 account owner”的坑（`models.py:509-511、425-429、199-201、254-256、320、345`；`test.md:135`；`users.md` 已知限制）。
- **审计覆盖（F-14，已提交 `021a050`）**：bootstrap / 登录成功与失败 / 登出 / 自助改密 / 账号 CRUD 均写 `audit_log`；管理员重置密码写 `user.reset_password`。
- **无状态 JWT 的登出不可吊销**：`logout` 只删浏览器 cookie，服务端无黑名单；被复制的 cookie 在 7 天有效期内仍可使用；`JWT_SECRET_KEY` 未配置时进程重启即全部掉线（`router/auth.py:167-171`、`common/security.py:34-45`）。
- **登录无限流/失败计数/锁定**：`POST /api/auth/login` 没有限流或失败计数，暴力破解防护依赖网络边界（login.md 已知限制，系统层同样成立）。
- **`change_password` docstring 已同步（K-06 CLOSED）**：docstring 已改为“旧 JWT 立即失效”，与递增 `token_version` 的代码一致（`router/auth.py`）。
- **管理员给自己重置密码会使当前会话失效**：`reset_password` 递增 `token_version`，当前浏览器不会自动跳转，后续请求 401（`user_service.py:190-193`；`users.md` 第 17 条）。

### 多用户隔离（疑似缺口）

- **SSE 跨用户数据（F-11，已 CLOSED）**：`/api/stream` 已改为按账号/用户作用域频道并双写（`trade.fill.acct.<account_id>`、`trade.order.status.acct.<account_id>`、`signal.outcome.owner.<owner_id>`）；全局交易频道对 SSE 关闭（400 `CHANNEL_SCOPE_REQUIRED`），越权/不存在 404；普通用户只收到本人/本人账号的成交、订单结果与信号（W12-A；B-012 真实双写捕获）。
- **TQSDK 凭据写权限（F-12，已提交 `021a050`）**：`POST /api/preferences/tq-credentials` 已限制 admin，普通用户 403；读取仅返回掩码。
- **普通用户看不到 `account_id IS NULL` 的历史行**：订单/成交/结算的历史 NULL 归属行被隔离策略排除（admin 可见）；删除交易账号后历史行也会因置空而“消失”于普通用户视图（`trading.py:316-345、478-505、762-786`）。
- **账号切换 300s drain 窗口**：停用账号后旧 CTP 会话保留 300s 接收延迟成交，期间新订单立即拒绝；切换瞬间的回报归属以旧会话为准（`trade_gateway.py:88、1038-1075`）。
- **策略实例启动时绑定账号（W-MA-D 已更新）**：运行中切换激活账号，旧实例转 `DRAINING` 继续减仓/保护、不产生新开仓；仅账号离线时 STOPPED + P0 RiskEvent；回切不自动恢复 RUNNING。这是防串号 + 保护敞口的 fail-closed 设计，不是故障（`strategy_core.py:108-131,320-345`；口径见 `system-trading.md`「多账号在线执行（W-MA）」）。

### 运维与数据

- **对账状态 TTL 与平仓快照阈值不同（120s vs 180s，设计如此）**：`trade:reconcile:<id>` 与 `block` 键 TTL 120s（`trade_gateway.py` `_write_reconcile_status`），手动平仓快照阈值 180s（`manual_order.py`）；键消失后同样 fail-closed，180s 只能覆盖快照存在期。`ops.md` 已按 120s/180s 区分修正（K-01 已收口）。
- **`/healthz` 覆盖不全**：只检查 db/redis + 4 个进程心跳；`tq_stream`、`maintenance`、`api_dashboard` 不在心跳列表；无外部告警通道（`api_dashboard.py:49、89-112`）。
- **maintenance 每天触发但按交易日执行**：`RUN_AT=(16,30)` 每天触发；`daily_maintenance` 先 `is_trading_day`，非交易日只记 `skipped_non_trading_day` 并整条跳过、日历不可用 fail-closed（`maintenance.py`，K-04 已收口）。`FETCH_INTERVALS` 常量与 `backfill.py --with-secondary` 的取数范围仍不完全一致（`backfill.py:174-199`）。
- **无自动备份/无恢复演练**：DB 只在迁移/修复前手工 `pg_dump`；`backend/data/bars/`、`backend/data/backtest/` 无备份；Redis AOF 不能恢复 pub/sub 丢单（`test.md:121-122`、`ops.md:114`）。
- **append-only 无 DB 强制**：仅代码约定；历史 soak 脚本（已删除）曾删除自身 `audit_log` 行，修复脚本可改历史订单/成交（`models.py:1-10`）。
- **重启置 CANCELLED 审计（P2-07，已提交 `021a050`）**：重启同步把订单置 CANCELLED 时补写 `audit_log`；`test_order_cancel.py`/`test_trade_gateway.py` 覆盖。
- **`trade_gateway` 默认不启动**：需显式 `--profile trade`；未启动时下单会进总线但无交易出口消费，属于部署前置而非故障（compose `trade_gateway` profile）。
- **激活广播失败只打印**：`accounts.py` 广播失败日志称“网关需手动重启”，但网关每 5s 读取 DB `active_configs` 会自愈；注释与实现不一致（`accounts.py:118-134`、`trade_gateway.py:1012-1036、1289-1300`）。
- **`trade_gateway` 无激活账号时回落 `.env` CTP 配置**：迁移期兼容路径，`account_id=0`；`.env` 有 CTP 凭据时仍可能建立会话（`trade_gateway.py:1012-1036`）。
- **外部终端与 trade_gateway 不能双会话**：同一 CTP 资金账号只允许一个 td 会话；同时登录会互踢，验收/实盘前必须确认另一个出口未登录（`test.md:121-122`、`backend.md:146`）。

### 环境不可得项（⏸）

- 空库首启分支、并发 bootstrap：当前环境 `needs_setup=false`，需空库/测试库（`setup.md` 已标 ⏸）。
- admin 多 owner `activeId`（P2-01）：需要至少两个 owner 各自的激活账号和 admin 登录态。
- SSE 跨用户观察（第 17 条）：需要两个普通用户同时在线并产生交易/信号。
- 外部终端双会话（第 30 条）：需要真实 CTP 账号与交易时段，非时段失败不计代码失败。
- B-008 云端权限：无云 VM，⏸ BLOCKED；B-009 TTS：仅测试环境可复现。
- B-004/B-005 soak：尚未启动，无运行进程/日志。
