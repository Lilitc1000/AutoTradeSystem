# 账户·鉴权·运维系统行为基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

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

## 已知限制/例外

> 以下为现状记录，不是建议修复；标「疑似」的条目请在裁决时给结论（✅接受 / ❌不是我要的）。

### backlog 既有项（必须保留）

- **B-008 云端权限与配置验证**：无云 VM，`SYS_ADMIN + seccomp=unconfined`、2C8G 容量尚未在云端验证；标 ⏸ BLOCKED，不计代码失败（`docs/backlog.md`、`ops.md`）。
- **B-009 TTS 1009 / 测试残留**：TTS 仅测试、不生产化；1009 已达探针级 RESOLVED，残留仓位用 TickTrader/柜台清理，不阻塞主系统（`docs/backlog.md`、`backend.md`）。
- **P2-01 admin 多 owner `activeId`**：列表/摘要默认本人账号，admin 显式 `owner_id` 只读；顶栏 `activeId` 只认本人 active 账号（`accounts.py`；`frontend/src/stores/tradeAccounts.ts`）。
- **P2-02 下单 `account_id`**：`ManualOrderIn`/`CloseTaskIn` 的 `account_id` 必填，普通用户只能下到自有账号，admin 显式指定。
- **B-004 / B-005 soak**：B-004（24h SHADOW）已 SUPERSEDED（SHADOW 移除）；B-005 综合 soak 已重定义并 DEFERRED（触发=W-MA-F+代码冻结，范围 `backlog.md §1.1`）；当前无运行进程/日志。

### 鉴权与账户生命周期（疑似缺陷）

- **首启短密码**：bootstrap 密码 8–128；前端同样 8 位约束。
- **并发 bootstrap**：计数与插入同事务并取 `pg_advisory_xact_lock`，并发/连按只允许一次成功。
- **删除用户级联交易账号**：`trade_accounts.owner_id` 是 `ON DELETE CASCADE`；删除用户会连带删除其交易账号，并级联删除保护单、把历史订单/成交/结算/日切的 `account_id` 置空；确认框与审计只覆盖“用户删除”，不覆盖这些级联后果。历史上已踩过“删除临时用户前不恢复 account owner”的坑（`models.py:509-511、425-429、199-201、254-256、320、345`；`test.md:135`；`users.md` 已知限制）。
- **审计覆盖**：bootstrap / 登录成功与失败 / 登出 / 自助改密 / 账号 CRUD 均写 `audit_log`；管理员重置密码写 `user.reset_password`。
- **无状态 JWT 的登出不可吊销**：`logout` 只删浏览器 cookie，服务端无黑名单；被复制的 cookie 在 7 天有效期内仍可使用；`JWT_SECRET_KEY` 未配置时进程重启即全部掉线（`router/auth.py:167-171`、`common/security.py:34-45`）。
- **登录无限流/失败计数/锁定**：`POST /api/auth/login` 没有限流或失败计数，暴力破解防护依赖网络边界（login.md 已知限制，系统层同样成立）。
- **`change_password` docstring 已同步（K-06 CLOSED）**：docstring 已改为“旧 JWT 立即失效”，与递增 `token_version` 的代码一致（`router/auth.py`）。
- **管理员给自己重置密码会使当前会话失效**：`reset_password` 递增 `token_version`，当前浏览器不会自动跳转，后续请求 401（`user_service.py:190-193`；`users.md` 第 17 条）。

### 多用户隔离（疑似缺口）

- **SSE 跨用户数据（F-11，已 CLOSED）**：`/api/stream` 已改为按账号/用户作用域频道并双写（`trade.fill.acct.<account_id>`、`trade.order.status.acct.<account_id>`、`signal.outcome.owner.<owner_id>`）；全局交易频道对 SSE 关闭（400 `CHANNEL_SCOPE_REQUIRED`），越权/不存在 404；普通用户只收到本人/本人账号的成交、订单结果与信号（W12-A；B-012 真实双写捕获）。
- **TQSDK 凭据写权限**：`POST /api/preferences/tq-credentials` 已限制 admin，普通用户 403；读取仅返回掩码。
- **普通用户看不到 `account_id IS NULL` 的历史行**：订单/成交/结算的历史 NULL 归属行被隔离策略排除（admin 可见）；删除交易账号后历史行也会因置空而“消失”于普通用户视图（`trading.py:316-345、478-505、762-786`）。
- **账号切换 300s drain 窗口**：停用账号后旧 CTP 会话保留 300s 接收延迟成交，期间新订单立即拒绝；切换瞬间的回报归属以旧会话为准（`trade_gateway.py:88、1038-1075`）。
- **策略实例启动时绑定账号（W-MA-D 已更新）**：运行中切换激活账号，旧实例转 `DRAINING` 继续减仓/保护、不产生新开仓；仅账号离线时 STOPPED + P0 RiskEvent；回切不自动恢复 RUNNING。这是防串号 + 保护敞口的 fail-closed 设计，不是故障（`strategy_core.py:108-131,320-345`；口径见 `system-trading.md`「多账号在线执行（W-MA）」）。

### 运维与数据

- **对账状态 TTL 与平仓快照阈值不同（120s vs 180s，设计如此）**：`trade:reconcile:<id>` 与 `block` 键 TTL 120s（`trade_gateway.py` `_write_reconcile_status`），手动平仓快照阈值 180s（`manual_order.py`）；键消失后同样 fail-closed，180s 只能覆盖快照存在期。`ops.md` 已按 120s/180s 区分修正。
- **`/healthz` 覆盖不全**：只检查 db/redis + 5 个进程心跳（`md_gateway`/`strategy_core`/`trade_gateway`/`backtest_worker`/`settlement_fetcher`）；`tq_stream`、`maintenance`、`api_dashboard` 不在心跳列表；无外部告警通道（`api_dashboard.py:49、89-112`）。`trade_gateway` 心跳已包含 PostgreSQL 依赖（2s `SELECT 1`；DB 不可达即删除心跳、healthz 降级），DB 恢复后自动恢复。
- **maintenance 每天触发但按交易日执行**：`RUN_AT=(16,30)` 每天触发；`daily_maintenance` 先 `is_trading_day`，非交易日只记 `skipped_non_trading_day` 并整条跳过、日历不可用 fail-closed。`FETCH_INTERVALS` 常量与 `backfill.py --with-secondary` 的取数范围仍不完全一致（`backfill.py:174-199`）。
- **无自动备份/无恢复演练**：DB 只在迁移/修复前手工 `pg_dump`；`backend/data/bars/`、`backend/data/backtest/` 无备份；Redis AOF 不能恢复 pub/sub 丢单（`test.md:121-122`、`ops.md:114`）。
- **append-only 无 DB 强制**：仅代码约定；历史 soak 脚本（已删除）曾删除自身 `audit_log` 行，修复脚本可改历史订单/成交（`models.py:1-10`）。
- **重启置 CANCELLED 审计**：重启同步把订单置 CANCELLED 时补写 `audit_log`；`test_order_cancel.py`/`test_trade_gateway.py` 覆盖。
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
