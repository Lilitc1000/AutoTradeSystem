# 结算单第三批：正式 CTP 结算单服务端自动拉取/导入设计页

> 状态：设计草案，待主控/用户确认后派发实现；未改任何业务代码/迁移。
> 事实基线：2026-11-25 代码与运行行为（`backend/src/futures_trading`）；S2-A/B 已实现（`settlement_documents/sections`、详情/CSV）。
> 用户已确认口径：正式单优先；15:30 自动快照保留、同账号同日有正式单时前端不显示（已实现）；
> 拉取范围=所有未删除且有有效凭证的账号，不以登录为前提；主机制=服务端定时任务，登录只做补拉且不阻塞；
> 长期不登录也必须入库；重启补拉最近 N 天；多账号禁止一键并发登录，必须队列/小并发/错峰/限流/失败隔离；
> 原文必须保存但绝不出前端；空内容不是失败（可重试/标记）；真实 CTP 查询为 GBK 多包，需拼接 bytes 再解码。

## 1. 背景与目标（一句话）

把“结算单只能手工导入”升级为“服务端按交易日自动从柜台拉取正式结算单、原文与板块入 `settlement_documents`、自动对账”，同时不与交易出口争抢 CTP td 会话、不把原文/凭证泄出后端。

## 2. 现状事实与关键约束（代码证据）

| 环节 | 现状 | 证据 |
|---|---|---|
| CTP 登录链 | 认证→登录→`ReqSettlementInfoConfirm`→READY；**没有 `ReqQrySettlementInfo` 拉取内容** | `trading/infrastructure/ctp/worker.py::_run_td`（`OnRspSettlementInfoConfirm` 只发 READY） |
| 查询通道 | 父进程按 `request_id` 过滤 `query_q`；支持资金/持仓/委托/成交快照 | `worker.py` 的 `ACCOUNT/POSITION/...`；`adapters.py:1249-` 查询消费 |
| 短会话范式 | `account_service._probe_once`：spawn td worker、等 READY、`terminate+join(15)`、进程内冷却 `_PROBE_COOLDOWN` | `trading/application/account_service.py:1589` |
| 会话唯一性 | **同一 CTP 资金账号只允许一个 td 会话；外部终端与 trade_gateway 同时登录会互踢** | `docs/features/system-account-ops.md:79/123`、`docs/agents/backend.md` |
| 网关会话 | 逐账号 `GatewaySession`；`_settlement_all_loop` 每 60s 写 15:30 快照 `source=ctp:<id>` | `processes/trade_gateway.py:4883`、`_settlement_once:3248` |
| 快照时间/隐藏 | 快照 15:30；列表隐藏条件 `source LIKE 'ctp:%'` 且同日存在 `source NOT LIKE 'ctp:%'` 的正式单 | `settlement.py:668 should_snapshot`、`router/trading.py:2213/2219` |
| 原文/导入 | `import_settlement(document=...)` 同事务写 `settlement_documents`；原文上限 2 MiB / 20000 行；`parse_ctp_settlement` 产 sections | `application/settlement.py:476`、`settlement_sections.py:29` |
| 调度/进程 | `maintenance` 每日 16:30 同步长任务；`trade_gateway` 属 `trade` profile；每进程一个 compose 服务；`ProcessBase` 心跳 TTL 15s | `processes/maintenance.py`、`processes/base.py`、`.devcontainer/docker-compose.devcontainer.yml` |
| 交易日/窗口 | `is_trading_day(date)`、`trading_day_of(moment)`（21:00 后归下一交易日）；日历不可用必须 fail-closed | `common/trading_calendar.py:282/296` |
| 队列范式 | outbox：`FOR UPDATE SKIP LOCKED` + lease + 条件 UPDATE + `next_attempt_at` + 终态不复活的成熟先例 | `trading/application/order_outbox.py` |

**核心冲突（设计必须正面回答）**：结算单拉取必须登录 CTP td；而 active/retained 账号的 td 会话由 `trade_gateway` 持有，二次登录会互踢，直接威胁交易/对账/保护单。因此拉取不能是“所有账号各起一个短会话”。

## 3. 不变量（INV-S3，逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-S3-01 | 原文只落 `settlement_documents.raw_text`；API、前端、CSV、日志、audit、`settlement_fetch_jobs`、健康检查响应均不得出现原文、客户号、密码/AuthCode。 | fixture 特征串 grep 全部响应/日志/表；`jobs` 表无 raw/credential 列。 |
| INV-S3-02 | **同一账号永不并发两个 td 会话**：active/retained 账号只经 `trade_gateway` 现有会话查询；直连短会话仅用于“非 active 且非 retained”账号，且仅在 **job 精确结算窗口 + profile CTP 服务窗口**内；inactive 账号在交易时段允许短会话直连拉结算（用户 2026-11-26 确认，风险见 INV-S3-18）；**起会话前 1 秒内二次复核账号运行态**（防用户刚切换激活产生竞态）。运行态判定失败 → 不发起会话（fail-closed）。 | SQL/Redis 会话归属断言；对 active 账号注入直连请求必须被拒绝；模拟 claim 后切换激活 → 直连被二次复核拦截；窗口外 D 必须 DEFER。 |
| INV-S3-03 | 每账号每交易日最多 1 个 job（`UNIQUE(account_id, trading_day, source)`）；每账号每日会话尝试 ≤ `max_attempts`；不存在 per-account cron。**自动入队覆盖所有未删除且有凭证的 `STANDARD`/`DAY_ONLY` 账号（active + inactive）**；`SIMNOW_7X24` 不建 job；inactive 在精确窗口内由 D 直连，人工 retry inactive 允许。 | 并发 enqueue 断言单行；会话计数 ≤ 上限；inactive STANDARD/DAY_ONLY 建 job、SIMNOW 0 job；inactive retry 允许。 |
| INV-S3-04 | 柜台 `ErrorID=0` 且 `Content` 为空 = `EMPTY`，不是失败：不写 `settlements`/`settlement_documents`，窗口内可重试，耗尽/过窗记 `EMPTY` 并告警。 | 空内容 fixture：两表均无行；job 终态 `EMPTY`。 |
| INV-S3-05 | 导入幂等：同账号/日已存在正式单（`source NOT LIKE 'ctp:%'`）→ 跳过拉取并记 `SUCCESS(already_present)`；同 `(account_id,date,'ctp')` 覆盖不新增行。 | 两次执行 job：`settlements` 单行；`documents` 单行。 |
| INV-S3-06 | 正式单原文与结算行同一 DB 事务（复用 S2-A）；任一失败全回滚，不存在“有原文无结算行/有结算行无原文”。 | 注入 document 写失败：两表无新行、job 可重试。 |
| INV-S3-07 | 原文超限（>2 MiB 或 >20000 行）、GBK 解码失败、解析不出资金且持仓 → 不落库、不落原文，分类终态/可重试，禁止截断后冒充成功。 | 三类 fixture 两表无行；job `last_error_code` 明确。 |
| INV-S3-08 | 结算归属日确定顺序：结算单内日期 > 柜台登录/查询 `TradingDay` > 失败（`day_unknown`，不导入）。**解析出的单据日期必须等于 job 的 `trading_day`**；早于目标日（柜台尚未生成当日单时返回上一交易日）记 `NO_NEW_SETTLEMENT`，晚于目标日记 `DATE_MISMATCH`；两者都不得写成目标日。`NO_NEW_SETTLEMENT` 与空内容同属空类，窗口内重试；`STANDARD` 过主窗后先扩展到下一交易日 08:55–09:20 补拉，补拉结束仍无新单才 `EMPTY`；`DAY_ONLY` 在自身 09:00–09:30 窗口结束转 `EMPTY`；未来日期仍按异常重试到窗口/次数耗尽。禁止用“自然日今天”兜底。 | 四类 fixture（当日/上一日/未来/无日期）断言 `trading_day` 与落库行为；不匹配时两表零写入。 |
| INV-S3-09 | 非交易日不生成 job（日历不可用 fail-closed 跳过并告警，不猜）；**窗口按账号 profile**：全局主信封 `18:30–23:00`、全局补拉信封 `08:00–09:30`，但 job 的 `next_attempt_at`/`window_deadline` 是**精确账号窗口**（见 INV-S3-16）；窗口外不发起新 CTP 会话或启用会话。 | 注入窗口边界时刻：零会话；非交易日 job 数 0；账号窗口 job 落在自身 deadline 外不 claim。 |
| INV-S3-10 | job 状态机与租约：`CLAIMED` 必须有未过期 lease；过期回 `PENDING` 不改 attempts；终态（`SUCCESS/EMPTY/EXHAUSTED/CANCELLED`）不被租约/重试覆盖；不设 `PUBLISHED/FAILED` 行状态。 | 并发 claim 单成功；过期回收；终态注入 claim 失败。 |
| INV-S3-11 | 账号删除/凭证不可解密 → `CANCELLED`，不重试、不产生 `account_id=NULL` 的结算行；查询完成到导入前必须复核账号仍存在。 | 删除后执行：无新结算行；job `CANCELLED`。 |
| INV-S3-12 | 登录补拉只做幂等入队（`INSERT ... ON CONFLICT DO NOTHING`/加速 `next_attempt_at`），不建立 CTP 会话、不改变登录响应时延与成败；入队失败只记日志。 | mock 慢 DB/入队异常：登录 200 且耗时不变。 |
| INV-S3-13 | 全局单实例调度：DB 级 owner/lease 保证同一时刻仅一个 fetcher 在执行 claim；job 处理并发 ≤ `settlement_fetch_max_concurrency`（默认 1）；账号间会话间隔 ≥ 配置值。 | 双进程启动：单边 claim；会话时间戳间隔断言。 |
| INV-S3-14 | 不回退既有契约：S2 存储/sections/CSV、列表隐藏、15:30 快照、R-17 行为、`equity=Balance`、账号隔离、时区（`datetime.now()` 本地）全部不变；`source='ctp'` 属正式单（`ctp:` 前缀才是快照）。 | 既有结算/账户/路由测试全绿；快照与正式单并存断言。 |
| INV-S3-15 | 失败不静默：任何非 `SUCCESS` 终态必须落 `last_error_code`（有限枚举）+ 审计/日志（不含原文/凭证）；fetcher 心跳纳入 `healthz`。 | 逐分类断言 code；`healthz` 见 `settlement_fetcher`。 |
| INV-S3-16 | **账号 profile 决定结算窗口与是否拉取**（`trade_accounts.ctp_session_profile` 合法三档 `STANDARD`/`SIMNOW_7X24`/`DAY_ONLY`）：<br>· `STANDARD`：主窗口当日 `20:55–23:00`，次日补拉 `08:55–09:20`；<br>· `DAY_ONLY`：无主窗口，次日工作日 `09:00–09:30`（周五顺延周一）；<br>· `SIMNOW_7X24`：**不拉结算单**——自动入队、登录补拉、启动补拉、人工 retry 全部跳过；历史遗留 job claim 后取消 `UNSUPPORTED_PROFILE`。 | 三 profile 入队/窗口断言；SIMNOW 账号零会话、遗留 job 终态 `CANCELLED` + `UNSUPPORTED_PROFILE`；DAY_ONLY 无夜盘窗口。 |
| INV-S3-17 | **retained-only 账号**：自动入队不按 active 过滤，因此 retained-only 也会建 job；它仍只走 G（有仓/保护单时网关应持有会话），不使用 D。真实 retained-only 账号尚未用 T3 验证。 | 入队包含 inactive/retained；G-only 不降级 D。 |
| INV-S3-18 | **inactive 交易时段 D 直连风险**：用户 2026-11-26 确认非 active 账号也要服务端拉结算；若该资金账号同时被外部终端登录，D 短会话可能互踢。缓解：仅非 active/非 retained、仅 job 窗口+profile 服务窗口、同账号进程内串行、短会话、起会话前二次复核；日志 `inactive direct settlement during trading`。 | 日志含 account/job/deadline/profile；active/retained 永不 D；窗口外零会话。 |

## 4. 调度架构（问题 1）

**结论：新增独立进程 `settlement_fetcher`（`ProcessBase`），不塞进 `maintenance`/`trade_gateway`；新增一个 compose 服务。**

- 不复用 `maintenance`：它是同步长任务（16:30 补缺/聚合/lifecycle），无 asyncio/CTP 会话/队列语义；把每账号 CTP 登录塞进去会串行阻塞核心维护，且失败会污染维护结果。
- 不复用 `trade_gateway` 做调度：它是交易出口，任何登录风暴、超时、SIGSEGV 都不能影响下单/对账/保护单；但**复用它的 CTP 会话**（见下）。
- 独立进程好处：心跳/独立重启/独立资源上限/失败隔离；compose 服务形态与 `maintenance` 同构，可独立启停。

**双通道执行（关键设计）**

| 通道 | 适用账号 | 机制 |
|---|---|---|
| G（gateway） | active ∪ retained（网关持有 td 会话） | fetcher 发 Redis 请求 `{account_id, job_id, trading_day, request_id}` → 网关在现有会话上执行 `ReqQrySettlementInfo`（新增 worker 指令）→ 结果写短 TTL key + 通知；网关不落库，只回传原始 bytes/分类。 |
| D（direct） | 非 active 且非 retained（网关永不会建会话） | fetcher spawn 短生命周期 td worker（复用 `run_ctp_worker` + `_probe_once` 同构），查询完立即优雅关闭。 |

判定：fetcher claim 后读取 `AccountRuntimeRegistry` 快照；`active/retained` 走 G；否则走 D；**起 D 会话前再判定一次**（秒级窗口，防用户刚切换激活）。G 通道网关心跳缺失/请求超时 → 该 job 记可重试 `FAILED_GATEWAY_UNAVAILABLE` 并退避，**不降级为直连**（避免与恢复中的网关竞态）。这样无需改 `trade_gateway` 的会话建立路径，也不存在“fetcher 与网关同时登录同一账号”的设计级窗口。

**启动/停止（服务生命周期）**

- 启动：预检 DB/Redis/加密密钥（缺失 `SETTINGS_ENCRYPTION_KEY` → 进程拒绝启动并告警，不静默空跑）→ 释放过期 lease → 对最近 N 个交易日做幂等入队（已 `SUCCESS/EMPTY/EXHAUSTED/CANCELLED` 跳过）→ 进入 claim 循环 + 心跳。
- 停止：`SIGTERM` 置 `_stop`；不再 claim 新 job；等待当前 job ≤ `settlement_fetch_shutdown_grace`（默认 90s，等于会话上限）；未完成由 lease 过期回收，不产生半写（导入事务保护）。
- compose：新增服务（`restart: unless-stopped`、`stop_grace_period: 120s`、`depends_on db/redis healthy`、`env_file .env`、`TZ=Asia/Shanghai`、`PYTHONPATH=src`、`DATABASE_URL`、`REDIS_URL`）。不加入 `trade` profile（结算留存不依赖交易开关），但 G 通道的可用性依赖 `trade_gateway` 运行。
- 健康：`api_dashboard` 的 `WORKER_PROCESSES` 增加 `settlement_fetcher`；生产必须同步部署该服务，否则 `healthz=degraded`（在批次交付物中显式列出）。

## 5. 作业表与状态机（问题 2）

**新增 `settlement_fetch_jobs`（additive 迁移）**，复用 outbox 的“DB 租约 + SKIP LOCKED”范式。

```sql
CREATE TABLE settlement_fetch_jobs (
    id BIGSERIAL PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES trade_accounts(id) ON DELETE CASCADE,
    trading_day DATE NOT NULL,              -- 归属交易日（CST 自然日）
    source VARCHAR(16) NOT NULL DEFAULT 'ctp',
    status VARCHAR(16) NOT NULL,            -- PENDING/CLAIMED/SUCCESS/EMPTY/EXHAUSTED/CANCELLED
    priority SMALLINT NOT NULL DEFAULT 0,   -- 登录补拉=10
    attempts SMALLINT NOT NULL DEFAULT 0,
    max_attempts SMALLINT NOT NULL DEFAULT 6,
    next_attempt_at TIMESTAMPTZ NOT NULL,
    window_deadline TIMESTAMPTZ NOT NULL,
    lease_owner VARCHAR(64),
    lease_expires_at TIMESTAMPTZ,
    trigger VARCHAR(16) NOT NULL DEFAULT 'schedule',  -- schedule/restart/login/manual
    last_error_code VARCHAR(32),
    last_error_msg VARCHAR(256),            -- 截断；不含原文/凭证
    settlement_id BIGINT,
    raw_bytes INTEGER,
    raw_sha256 CHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_settlement_fetch_jobs UNIQUE (account_id, trading_day, source),
    CONSTRAINT ck_settlement_fetch_jobs_status CHECK (
        status IN ('PENDING','CLAIMED','SUCCESS','EMPTY','EXHAUSTED','CANCELLED')
    )
);
CREATE INDEX ix_settlement_fetch_jobs_due ON settlement_fetch_jobs (status, priority DESC, next_attempt_at);
```

- **不设 `PUBLISHED`**：结算拉取不经消息总线，`CLAIMED` 即“执行中”；`PUBLISHED` 会引入两个执行中态，破坏“过期回收不覆盖终态”的单一判定。
- **不设 `FAILED` 行状态**：可重试失败回 `PENDING` + `last_error_code`（如 `NETWORK/AUTH/DECODE/PARSE/TOO_LARGE/SESSION_CONFLICT`），终态只有 `EXHAUSTED`（次数或窗口耗尽）与 `CANCELLED`（账号/凭证/人工）。这样“失败”的唯一权威是 code + 状态，不会分叉。
- 状态机：`PENDING → CLAIMED → SUCCESS | EMPTY | EXHAUSTED | CANCELLED`；`CLAIMED(lease 过期) → PENDING`（attempts 已计，不重复计）；空类（`EMPTY`/`NO_NEW_SETTLEMENT`）在窗口内持续 `PENDING`，不受 `max_attempts` 提前收敛；`STANDARD` 的 `NO_NEW_SETTLEMENT` 过主窗先扩展到下一交易日补拉窗口，补拉结束仍无新单才 `EMPTY`；普通 `EMPTY` 与 `DAY_ONLY` 的 `NO_NEW_SETTLEMENT` 过窗转 `EMPTY`。**窗口关闭扫描**（每次循环先做，幂等条件 UPDATE）：先扩展 STANDARD NO_NEW，再把过窗空类转 `EMPTY`（保留原错误码）；其余 `PENDING AND now>window_deadline → EXHAUSTED(window_elapsed)`；`CLAIMED` 由 lease 回收后再进入该判定。
- 唯一键即幂等键；重启补拉/登录补拉均走 `INSERT ... ON CONFLICT DO NOTHING` + 仅对 `PENDING` 提升 `priority/next_attempt_at`；**`next_attempt_at`/`window_deadline` 在入队时按账号 `ctp_session_profile` 计算为精确窗口**（见下），不随后续触发延长。
- **按 profile 的精确账号窗口**（全局信封只是外层栅栏，真正 deadline 是账号窗口）：<br>· `STANDARD`：主窗口目标日 `20:55–23:00`；下一交易日补拉 `08:55–09:20`（周末/节假日顺延）；<br>· `DAY_ONLY`：**无主窗口**；下一交易日 `09:00–09:30`（按交易日历，含节假日）；<br>· `SIMNOW_7X24`：不建 job，历史遗留 job claim 后 `CANCELLED(UNSUPPORTED_PROFILE)`。
- **窗口外不 claim**：claim SQL 除 `status='PENDING' AND next_attempt_at<=now()` 外，还要求“当前时刻落在该账号精确窗口内且不晚于 `window_deadline`”；窗口外登录补拉只入队，等下一个窗口执行。
- 重试退避：`60/120/300/600/900/1800s`（上限）→ 需落在账号窗口内才实际发起会话（`STANDARD` 主窗 `20:55–23:00`、`DAY_ONLY` 次日上午窗）。
- **避免每账号一个 cron**：只有 fetcher 一个循环；`next_attempt_at` 在入队时按 `hash(account_id)` 打散到**账号窗口开始后的前段**（仍受全局主信封 `18:30–23:00`/补拉信封 `08:00–09:30` 约束），配合会话 token bucket（默认每 20s 一个会话），多账号自然错峰。
- 限流参数（`settings` 新增，均可环境覆盖）：`settlement_fetch_max_concurrency=1`、`session_interval_seconds=20`、`max_attempts=6`、`session_lifetime_seconds=90`、`backfill_days=3`；全局信封 `window="18:30-23:00"`、`backfill_window="08:00-09:30"`，账号精确窗口按 profile 计算（见 INV-S3-16）。

## 6. 账号范围与凭证（问题 3）

- 范围：**自动入队覆盖所有未删除且有凭证的 `STANDARD`/`DAY_ONLY` 账号（active + inactive）**（INV-S3-03）；`SIMNOW_7X24` 不建 job。inactive/IDLE 在精确结算窗口内由 D 直连拉取；active/retained 只走 G。owner 被禁用是否纳入自动入队：**默认纳入**（结算单是账务事实，前提是“未删除+凭证可解密”），见待确认 #1。**retained-only 账号现在也会自动入队，但只走 G（INV-S3-17）**。
- 凭证：只在 worker 子进程内存中使用；`decrypt(encrypted_password)`、`encrypted_auth_code`；**明文不进入 fetcher 父进程的长寿命对象/缓存**（claim 时读取 → 立即构造成 `CtpConfig` 传给 spawn，引用随局部变量回收）；密钥缺失/`InvalidToken` → `CANCELLED(credential_invalid)` + 账号级审计/告警，不重试、不落任何凭证字段。
- 日志/审计：只记 `account_id`/`error_code`/耗时/字节数；异常文案统一截断（≤256），不拼接请求对象。
- 账号删除：jobs `ON DELETE CASCADE`；处理中删除 → 查询后、导入前用同一 session 复核行存在且 `id` 未变，否则 `CANCELLED(account_deleted)`；绝不写 `account_id=NULL` 的新行（历史 NULL 行仍只读）。
- 停用（`is_active=false`）：自动入队**不跳过**（STANDARD/DAY_ONLY 建 job）；人工 retry inactive 允许；作业在精确结算窗口内由 D 直连拉取。若账号仍 retained（有持仓/保护单），仍走 G，不直连。
- 变更竞态：claim 时读账号快照；若账号在查询期间被改前台/凭证，导入前复核 `updated_at` 不变，变化则 `CANCELLED(account_changed)`（不拿旧凭证结果写新账号）。

## 7. CTP 会话与失败分类（问题 4）

**短会话（D 通道）**：`multiprocessing spawn` + `run_ctp_worker(mode="td", query_q=…)`，`lifetime=90s`；`validate_ctp_config` 同生产；READY 后发 `query_settlement` 指令；`terminate + join(15)`；会话间冷却 ≥ `_PROBE_COOLDOWN` 经验值（避免未释放会话导致 SIGSEGV）。worker 等待必须 `asyncio.to_thread`，否则阻塞 `ProcessBase` 心跳与停止信号。

**worker 新指令 `query_settlement`**（A 批核心）：

- 请求字段沿用 CTP：`BrokerID/InvestorID/AccountID/CurrencyID`，`TradingDay` 可空（空=柜台最近结算单）；`request_id` 与现有查询同机制，父进程只收本次响应。
- `OnRspQrySettlementInfo(pSettlementInfo, pRspInfo, nRequestID, bIsLast)`：`ErrorID=0` 时**按到达顺序拼接 `Content` 的原始 bytes**，`bIsLast=true` 才发 `SETTLEMENT_INFO`（含 `trading_day`、`packets`、`raw_b64`）；`ErrorID!=0` 发 `QUERY_ERROR`（沿用分类）。
- 解码：`Content` 为 `bytes` 直接用；为 `str` 时先 `encode("latin-1")` 还原字节（openctp/SWIG 常见），拼接完成后整体 `decode("gbk", errors="strict")`；`latin-1` 不可逆或 GBK 解码失败 → `DECODE_FAILED`（不落库，可重试 1 次）。**A 批前置探针必须用 CITIC 确认真实返回类型/分包数**（风险 #2/#3）。
- 空内容：`bIsLast=true` 且拼接 bytes 为空/全空白 → `EMPTY`（`ErrorID=0`）；不是 `QUERY_ERROR`。
- 上限：拼接后 >2 MiB 或 >20000 行 → 直接 `TOO_LARGE`（不传原文，避免 Redis 大消息）。

**G 通道（网关）**：网关新增只读消费协程（独立 task，异常隔离，不触碰订单消费/对账/快照）：

1. 订阅 `{prefix}:settlement.fetch.request`；收到后若本进程无该账号会话 → 回 `NO_SESSION`。
2. 有会话则把 `query_settlement` 指令投到该会话 worker 的 `cmd_q`，在 `query_q` 按 `request_id` 等 ≤30s。
3. 成功后把 `raw_b64/trading_day/packets` 写 `{prefix}:settlement.fetch.result:<job_id>`（TTL 120s，Redis 未开 AOF）并 publish 完成通知；失败只回分类码（不含凭证/原文）。
4. 与既有 `_settlement_once`/对账共用会话是安全的：worker `cmd_q` 串行 + `request_id` 过滤；但查询失败只影响本次请求，不得重建 worker 或影响订单路径（INV-S3-02 的反面）。
5. 交易时段 active/retained 只允许 G 通道；**inactive/non-retained 在 job 精确结算窗口与 profile 服务窗口内允许 D 直连（含交易时段）**，用于服务端拉取 inactive 账号结算；窗口外仍禁止 D（INV-S3-02/18）。

**失败分类（有限枚举，落 `last_error_code`）**

| code | 触发 | 重试 | 终态 |
|---|---|---|---|
| `NETWORK` | 前置连不上/断线/超时/worker 提前退出（非 -11 连续） | 是（退避） | 窗口/次数耗尽 → `EXHAUSTED` |
| `AUTH` | 认证/登录错误码（含 4097 窗口外） | 是（窗口外退避） | 同上 |
| `EMPTY` | ErrorID=0 + 空内容 | 是（窗口内） | 过窗 → `EMPTY` |
| `NO_NEW_SETTLEMENT` | 内容日期早于目标交易日（柜台尚未生成当日单，返回上一交易日） | 是（空类，窗口内） | STANDARD 过主窗先扩展下一交易日补拉；补拉结束 → `EMPTY`；DAY_ONLY 过窗 → `EMPTY`（不算失败；保留原因，可人工 retry） |
| `DATE_MISMATCH` | 内容日期晚于目标交易日 | 是（窗口内） | 过窗 → `EXHAUSTED` + 告警 |
| `TOO_LARGE` | 拼接后超限 | 否（防重复放大） | `EXHAUSTED` + 告警 |
| `DECODE_FAILED` | latin-1/GBK 解码失败 | 1 次 | `EXHAUSTED` |
| `PARSE_FAILED` | 资金与持仓均不可识别（S2 422 语义） | 1 次 | `EXHAUSTED` + 告警 |
| `SESSION_CONFLICT` | 会话被占用/互踢迹象 | 是（后移） | `EXHAUSTED` + P1 |
| `GATEWAY_UNAVAILABLE` | G 通道无心跳/超时 | 是 | `EXHAUSTED` + 告警 |
| `ACCOUNT_DELETED/ACCOUNT_CHANGED` | 复核失败 | 否 | `CANCELLED` |
| `CREDENTIAL_INVALID` | 解密失败/密钥缺失 | 否 | `CANCELLED` + 账号告警 |
| `DAY_UNKNOWN` | 内容无日期且 TradingDay 缺失 | 否 | `CANCELLED`（审计） |

## 8. 时间窗口与交易日（问题 5）

> **口径：全局信封 + 账号精确窗口**。全局信封只决定 fetcher 在什么时段评估工作量；真正可发起会话的时间由每个账号的 `ctp_session_profile` 决定（job 的 `next_attempt_at`/`window_deadline` 落库为精确账号窗口）。`datetime.now()` 本地时间，禁止自行 +8。

- **全局主信封 `18:30–23:00`**、**全局补拉信封 `08:00–09:30`**（CST 本地时间）：信封外不 claim、不发起新会话。18:30 晚于 15:30 快照与 16:30 maintenance（含换月检测）；夜盘 21:00 后只走 G 通道（见 §7）。
- **按 profile 的精确账号窗口**：
  - `STANDARD`（工作日日盘 08:55–15:16 + 夜盘 20:55–次日 02:35）：主窗口当日 **20:55–23:00**；次日补拉 **08:55–09:20**。
  - `DAY_ONLY`（仅工作日 08:55–15:16，无夜盘）：**无主窗口**；次日工作日 **09:00–09:30**（周五顺延周一）。
  - `SIMNOW_7X24`（每天 16:00–次日 09:00）：**不拉结算单**——自动入队/登录补拉/启动补拉/人工 retry 全部跳过；历史遗留 job claim 后取消 `UNSUPPORTED_PROFILE`。
- 重启补拉：启动时对**最近 N 个交易日**（默认 3，见待确认 #5）幂等入队，`trigger=restart`；只补 N 天内，历史不回填（非目标）；`SIMNOW_7X24` 与 inactive 账号不建 job。
- **每日定时入队（2026-11-26 补齐）**：fetcher 每本地自然日最多执行一次 `enqueue_many(all_account_ids, today, trigger=schedule)`；窗口外也执行，保证 `DAY_ONLY` 次日 09:00 job 不依赖重启/登录。`is_trading_day` 在线程执行；非交易日标记“已检查”不重复刷日志；日历异常 fail-closed 且不标记，下一轮重试。每日入队与启动/登录补拉共用幂等键。
- 交易日：`is_trading_day(day)` 判定；非交易日不入队（日志 `skipped_non_trading_day`）；日历不可用 → `TradingCalendarError` → 跳过并告警（fail-closed，不按“仅周末”猜）。`DAY_ONLY` 次日补拉的周五顺延周一按此日历判定。
- **job 窗口归属**：`settlement_fetch_jobs.ctp_session_profile` 保存入队时的 profile（迁移 `d7e8f9a0b1c2`）。同 profile 重复入队只提前 `next_attempt_at`、不改 deadline；profile 切换则按新 plan 重写 `next_attempt_at/window_deadline` 并重置 attempts/错误码，避免旧 PENDING job 落在错误窗口。
- 归属日：结算单内 `日期/Date YYYYMMDD`（`parse_ctp_settlement` 已有）优先；否则用柜台 `TradingDay`（A 批在 `OnRspUserLogin`/`SETTLEMENT_INFO` 中透传，现有 READY 只带 `front_id/session_id`，需扩展）；否则 `DAY_UNKNOWN` 不导入。**解析后必须与 job 的 `trading_day` 比较**：早于目标日记 `NO_NEW_SETTLEMENT`（空类，窗口内重试、过窗 `EMPTY`），晚于目标日记 `DATE_MISMATCH`；均不落库。不以“今天自然日”兜底（夜盘/跨日会错）。
- 查询目标日：`query_settlement` 带 `TradingDay=job.trading_day`；柜台忽略/不支持时返回“最近一份”，仍以内容日期做相等校验，避免把上一交易日单写成今日。
- 与快照/维护的冲突：三者在时间上分离；正式单成功后列表自动隐藏同日 `ctp:<id>` 快照（既有条件 `source NOT LIKE 'ctp:%'`，`ctp` 命中）。
- **实测进展（2026-11-26）**：1690 `DAY_ONLY` 已在真实 CTP 日盘窗口验证——td 08:55:06 ready、md 08:55:12 ready、09:03:15 `job=3/2026-11-25` 经 G 通道 SUCCESS（`settlements.id=875`、`parse_status=parsed`），证据 `backend/data/acceptance/20261126/t3-settle-dayonly/`。**全窗口/全通道 T3 仍未完成**：STANDARD 夜盘、D 通道、断线/空内容、账号切换竞态待后续（见 §15 W3-22）。
- **retained-only**：自动入队已覆盖（所有 STANDARD/DAY_ONLY），但仍只走 G；真实 retained-only 账号尚未单独 T3。

## 9. 幂等与 S2 集成（问题 6）

- 判定“已有正式单”：`SELECT 1 FROM settlements WHERE account_id=:a AND cst_day(date)=:d AND source NOT LIKE 'ctp:%'` → `SUCCESS(already_present)`，不发会话。
- 导入调用固定为：`import_settlement(date=<trading_day 00:00 CST>, source="ctp", account_id=…, positions=parsed["positions"], equity=parsed["equity"], cash=parsed["cash"], document=build_ctp_document(raw_text, parsed))`；`sections`/`settlement_positions` 同源，不自行拼装（INV-S2-04）。
- 空内容/超限/解码失败/解析失败：不调用导入（两表零写入）。
- 重复导入：`(account_id,date,'ctp')` upsert；`raw_sha256` 相同复用 sections（S2-A 已实现）。
- 原文传输：G 通道结果 key TTL 120s、无 AOF；fetcher 读后立即 `DEL`；不写日志、不进 job 表。
- 事务边界：导入手事务与文档写入在 `import_settlement` 内完成；fetcher 不额外写结算表。
- 快照优先：`source='ctp'` 不在 `ctp:%` 隐藏集合内，属正式单；正式单存在时快照前端隐藏、详情/导出 404（S2-B 已实现），本批不改。

## 10. 登录补拉（问题 7）

- 时机：登录成功后（会话 cookie 已发、无需等待）对 `owner_id` 名下账号，为“当前/最近交易日未 SUCCESS”的 job 做一次 `INSERT ... ON CONFLICT DO NOTHING`，并把既有 `PENDING` 的 `priority=10`、`next_attempt_at=now`（不重置 attempts、不复活终态）。
- 权限/范围：只处理本人账号；admin 登录不扩到他人（admin 全量拉取由定时任务覆盖）。
- 不阻塞：单条/批量 UPSERT + 捕获异常；失败只 `logger.warning`，绝不影响 200 与 cookie；不在登录请求内 spawn 任何进程。
- 限流：每次登录最多 K 个账号（默认 10）；`UPDATE ... SET priority=10, next_attempt_at=now() WHERE status='PENDING' AND priority<10`（天然幂等，重复登录不再放大）；实际执行仍受 token bucket/并发/窗口约束。
- 长期不登录：定时任务按全部账号入队，与登录状态无关（用户口径）。

## 11. 观测/告警（问题 8）

- 心跳：`ProcessBase` + `WORKER_PROCESSES` 增 `settlement_fetcher`；`healthz` 可见。
- 审计/日志：`settlement.fetch.enqueued/claimed/succeeded/empty/failed/cancelled/exhausted`；只含 `account_id/job_id/trading_day/attempts/error_code/bytes/duration_ms`。
- 告警（P1 日志 + audit，不新增外部通道）：连续 3 个交易日 `EMPTY`（`SETTLEMENT_EMPTY_PERSISTENT`，对应 B-018 现状）；单账号连续失败 ≥3；当日 `EXHAUSTED` 数 >0；凭证不可解密；G 通道 `NO_SESSION` 异常（active 账号不应出现）。
- API：`GET /api/trading/settlements/fetch/summary`、`GET /api/trading/settlements/fetch/jobs?status=&page=`（**admin-only**，普通用户 403）；返回状态计数、`no_new_settlement` 细分、成功率（SUCCESS/(SUCCESS+EMPTY+EXHAUSTED−NO_NEW_SETTLEMENT)）、最近错误码、`fetcher_heartbeat`；**不含原文/凭证/PII/客户号**。
- CLI（ops）：`python3 scripts/agent/settlement_fetch.py --summary|--enqueue <account_id> --day <YYYY-MM-DD>|--retry <job_id>`；同样无原文/凭证输出；人工 `--retry` 是 `EXHAUSTED` 或 `NO_NEW_SETTLEMENT` 的 `EMPTY` 复活的唯一入口。
- 边界：详情/CSV/列表仍是唯一面向用户的结算出口；本批不新增前端页面/原文入口。

## 12. 失败路径矩阵（问题 9）

| 场景 | 行为 | 可见结果 |
|---|---|---|
| DB 不可用（claim/enqueue/导入） | claim 失败退避；导入失败 job 回 `PENDING`；不半写 | `/fetch/summary` 计数停滞；日志 |
| Redis 不可用（心跳/结果 key/G 通道） | G 通道置 `GATEWAY_UNAVAILABLE` 退避；D 通道仍需心跳 → 不 claim 或退避；fail-closed | `healthz=degraded` |
| 网关心跳缺失/超时 | active/retained job 记 `GATEWAY_UNAVAILABLE`，**不直连** | 告警；网关恢复后重试 |
| CTP 网络/断线/worker 崩溃 | `NETWORK`，退避；`-11` 连续 2 次 → 跳过当日并 P1 | job 重试/`EXHAUSTED` |
| 认证失败/窗口外 | `AUTH`，退避到窗口内 | 窗口外不做无效登录风暴 |
| 空内容 | 窗口内回 `PENDING`；耗尽 → `EMPTY` | 不落库；连续空告警 |
| GBK 解码失败/解析失败 | 不落库；`DECODE_FAILED`/`PARSE_FAILED`；最多 1 次 | `EXHAUSTED` + 告警 |
| 原文超限 | 不落库、不落原文；`TOO_LARGE` | 告警（排查多包重复拼接） |
| 已有正式单 | `SUCCESS(already_present)`，零会话 | 幂等 |
| 并发 claim / 双实例 | `SKIP LOCKED` + lease，单边执行；另一侧空转 | 无双会话/双写 |
| 重复导入 | upsert 单行；sha 相同复用 | 幂等 |
| 服务重启 | 过期 lease 回收；启动补拉最近 N 天；已成功跳过 | job 延续/补齐 |
| 账号删除/凭证失效 | `CANCELLED`；导入前复核；不产生 NULL 行 | 审计 + 告警 |
| 交易日历不可用 | 跳过当日并告警（不猜交易日） | `skipped_non_trading_day`/ERROR |
| 账号运行态判定失败 | 不发起任何会话，job 回 `PENDING` 退避（fail-closed） | 日志/`GATEWAY_UNAVAILABLE` 类告警 |
| 归属日不确定 | `DAY_UNKNOWN` 不导入 | 审计，待人工/次日重试 |

## 13. 影响面与改动顺序

**后端（A 批）**
1. `trading/infrastructure/ctp/worker.py`：新增 `query_settlement` 指令、`SETTLEMENT_INFO` 消息、多包 bytes 聚合/GBK 解码、`TradingDay` 透传；不改既有查询/下单路径。
2. `processes/trade_gateway.py`：新增 `_settlement_fetch_loop`（Redis 请求→现有会话→结果 key），独立 task、异常隔离；不改订单消费/对账/快照。
3. `trading/application/settlement.py`：新增 `parse_fetched_settlement(raw_b64/packets/trading_day)` 薄封装（复用 `parse_ctp_settlement`/`build_ctp_document`），不新增存储路径。
4. 测试：`tests/infrastructure/test_ctp_settlement_query.py`、`tests/processes/test_trade_gateway_settlement_fetch.py`、`tests/application/test_settlement_fetched_import.py`。

**后端（B 批）**
5. `models.py` + 迁移：`SettlementFetchJob`；`downgrade` 有行时 fail-closed。
6. `trading/application/settlement_fetch.py`：enqueue/claim/release/complete/fail/summary（SKIP LOCKED + 条件 UPDATE）。
7. `processes/settlement_fetcher.py`：窗口/错峰/token bucket/双通道/启动补齐/优雅停止/心跳。
8. `trading/router/auth.py`：登录后幂等入队（try/except，不阻塞）。
9. `.devcontainer/docker-compose.devcontainer.yml`：`settlement_fetcher` 服务；`api_dashboard.WORKER_PROCESSES` 增进程。
10. 测试：`tests/application/test_settlement_fetch_jobs.py`、`tests/processes/test_settlement_fetcher.py`、`tests/persistence/test_settlement_fetch_jobs_migration.py`、`tests/processes/test_auth_router.py` 扩展。

**后端（C 批）**
11. `router/trading.py` 观测 API（admin-only）+ audit；`scripts/agent/settlement_fetch.py`；`docs/agents/ops.md`/`backend.md` 口径回写（闭环后由 product 沉淀）。
12. 测试：`tests/processes/test_settlement_fetch_router.py`；同步 `regression-r1b.txt` / `regression-mig.txt`。

**顺序**：S3-A（拉取内核）→ S3-B（作业与进程）→ S3-C（观测与门禁）。后批不得先改前批契约。

## 14. 批次划分（每批可独立验收、可独立开会话）

| 批次 | 范围 | 依赖 | 必须守住的不变量 | 交付物 |
|---|---|---|---|---|
| Wave S3-A | worker `query_settlement` + GBK 多包拼接 + 网关只读查询通道 + 解析/导入薄封装 | 无（需真实 CITIC 探针确认返回类型，可后置） | INV-S3-01/04/06/07/08/14 | 代码 + T0 单测（fake SPI/gateway）；W3-01～06 |
| Wave S3-B | jobs 表/迁移、fetcher 进程、窗口/租约/重试/限流/错峰、双通道与会话归属、登录补拉入队、compose/健康 | S3-A | INV-S3-02/03/05/09～13 | 代码 + 迁移 + 测试；W3-07～18 |
| Wave S3-C | 观测 API/CLI/audit/告警、R1/R0/MIG 门禁、SIM 全链路、真实 CITIC/SimNow 口径、文档回写 | A/B | INV-S3-15 与全部回归 | 门禁证据/结论；W3-19～23 |

每批硬约束（沿用 Wave 2/S2 实践）：实现前 1 页设计 → 只改本批范围 → 受影响 T0/T1a + R1 + R0 一次 → reviewer 只审本批 diff（A 批触及交易出口查询通道，**强制独立 review**）→ 最多 2 轮修复 → 证据落盘。

## 15. 验收标准（供 test 消费）

| 编号 | 层级 | 内容 | 判定/命令 |
|---|---|---|---|
| W3-01 | T0 | 多包 GBK：3 包按 `bIsLast` 聚合、字节顺序正确、中文表头解码无损 | `bash scripts/agent/test.sh pytest tests/infrastructure/test_ctp_settlement_query.py -x` |
| W3-02 | T0 | 空内容（ErrorID=0）→ `EMPTY`，两表零写入 | 同上，空 fixture |
| W3-03 | T0 | `latin-1` 不可逆/GBK 解码失败 → `DECODE_FAILED`，不落库 | 同上，坏字节 fixture |
| W3-04 | T0 | 拼接后 >2 MiB / >20000 行 → `TOO_LARGE`，不落库、不传原文 | 同上，超限 fixture |
| W3-05 | T0 | 无资金且无持仓 → `PARSE_FAILED`；内容日期早于目标日 → `NO_NEW_SETTLEMENT`、晚于 → `DATE_MISMATCH`；两表零写入 | `tests/application/test_settlement_fetched_import.py` |
| W3-06 | T0 | 导入：`source='ctp'`、`raw_format='ctp_text'`、settlement/document 同事务；注入写失败全回滚 | 同上 |
| W3-07 | T0 | 已有正式单 → `SUCCESS(already_present)`，零会话 | `tests/application/test_settlement_fetch_jobs.py` |
| W3-08 | T0 | 重复导入 upsert 单行；sha 相同复用 sections | 同上 |
| W3-09 | T0 | `UNIQUE(account_id,trading_day,source)` + `SKIP LOCKED`：并发 enqueue/claim 单行单执行 | 同上 |
| W3-10 | T0 | 状态机：合法转移通过、终态/非法转移拒绝；过期 lease 回 `PENDING` 不增 attempts | 同上 |
| W3-11 | T0 | 窗口边界：18:30 前/23:00 后不 claim、零会话；非交易日 job=0；日历不可用 fail-closed；STANDARD NO_NEW 过主窗扩展下一交易日补拉，补拉结束转 `EMPTY`；其余过窗转 `EXHAUSTED` | `tests/processes/test_settlement_fetcher.py` |
| W3-12 | T0 | 30 账号入队：并发 ≤1、会话间隔 ≥ 配置、`next_attempt_at` 错峰 | 同上（假时钟） |
| W3-13 | T0 | 会话归属：active/retained 只走 G（D 被拒）；非 active/retained 走 D；交易时段 D 被拒 | 同上 + 网关通道测试 |
| W3-14 | T0 | 凭证：解密失败 → `CANCELLED`；jobs/日志/响应无明文（fixture grep） | 同上 |
| W3-15 | T0 | 账号删除/变更：导入前复核 → `CANCELLED`，无 `account_id=NULL` 新行 | 同上 |
| W3-16 | T1a | 登录补拉：登录 200、耗时不受影响；入队异常不影响登录；仅本人账号 | `tests/processes/test_auth_router.py` |
| W3-17 | T0 | 观测 API admin-only（普通用户 403）；响应无原文/凭证/PII | `tests/processes/test_settlement_fetch_router.py` |
| W3-18 | MIG | 新表 upgrade/downgrade；有行 downgrade fail-closed | `bash scripts/agent/test.sh mig` |
| W3-19 | T1b | R1 全量（新增测试已入组） | `bash scripts/agent/test.sh r1` |
| W3-20 | T2 | R0 全量一次 | `bash scripts/agent/test.sh r0` |
| W3-21 | SIM | fake CTP 全链路：入队→拉取→导入→列表出现 `ctp` 正式单→同日快照隐藏；`EMPTY` 不落库 | 隔离栈 + fake 网关/驱动；证据落 `backend/data/acceptance/<日期>/settlement-fetch/` |
| W3-22 | T3 | 真实 CITIC 拉取（有内容）：原文/板块/对账/日期归属；SimNow 7x24 空内容记 `EMPTY`（外部不可得记 `BLOCKED(EXTERNAL)`，不判代码失败） | 真实 CTP lane；证据目录 + 人工核对 |
| W3-23 | 门禁 | reviewer 签收（A 批独立 review）+ 证据落盘 + 文档回写 | 评审结论/`result.md` |

## 16. 非目标

- 不做前端原文查看/下载、不做 Excel/PDF、不做跨券商专有格式、不做 OCR。
- 不改 S2 存储/sections/CSV 契约、详情/导出权限、列表隐藏规则、15:30 快照与快照数据保留。
- 不做历史回填/重解析；只补最近 N 天（含重启补齐）。
- 不做多实例水平扩展/HA（单实例 fetcher，DB 租约兜底）。
- 不做自动改单/交易动作；拉取本身不产生订单。
- 不改 `equity=Balance`、账号隔离、时区口径、快照 15:30。
- 不新增未被确认的需求（如自动覆盖手工导入的正式单、跨账号汇总拉取）。

## 17. 风险（最重要的 5 个）

1. **会话互踢（P0）**：同一资金账号单 td 会话限制是硬约束。本设计用“active/retained 只走网关、直连只用于非 active/retained、交易时段禁直连、网关不可用不降级、起会话前二次复核运行态”把窗口压到秒级；残余风险是用户恰在直连 90s 内切换激活该账号。彻底消除需网关侧会话锁小改（待确认 #2，默认不做）。
2. **真实返回形态未定**：`Content` 的 Python 类型（bytes/str）、分包顺序、是否已转码，决定 A 批实现。A 批前置 CITIC 探针；拿不到则 W3-22 `BLOCKED(EXTERNAL)`，不判代码失败。
3. **原文泄露面扩大**：本轮新增 Redis 结果 key 与 job 表。已限制 TTL/无 AOF/不落日志/不建列；reviewer 需逐项检查（S2 的 `_row_to_dict` 教训）。
4. **网关新增协程影响交易出口**：查询与下单共用 worker `cmd_q`（串行）。必须保证查询失败不重建 worker、不阻塞订单消费；A 批独立 review + 注入慢查询测试（订单指令排队时长上限）。
5. **错误归类漂移**：空内容/网络/认证/解码/解析混为一谈会导致“静默降级”或“无限重试”。本设计用有限枚举 + 重试策略表 + 终态不复活的纪律约束，验收逐类断言。

## 18. 待确认问题（附推荐默认）

1. owner 被禁用的账号是否仍拉取？**默认仍拉取**（未删除+凭证可解密）；若要“禁用即停”改为排除并审计。
2. 是否接受 A 批在 `trade_gateway` 建立会话前检查 `settlement:session:lock:*` 的小改（换取零竞态窗口）？**默认不接受**，改用“直连仅限非 active/retained + 网关不可用不降级”。
3. 全局主信封 18:30–23:00、全局补拉信封 08:00–09:30（账号精确窗口按 profile）是否可接受？**默认接受**。
4. 重启/补拉天数 N？**默认 3 个交易日**（可配置）。
5. `EMPTY` 是否计入成功率？**默认不计入分子**（独立状态），连续 3 个交易日空内容告警。
6. 手工导入的正式单（`simnow/broker`）是否阻止柜台拉取？**默认阻止**（沿用列表“正式单”口径）。
7. 结算单内日期与柜台 `TradingDay` 不一致时以谁为准？**默认以单据内日期为准**，差异记 warning。
8. `source='ctp'` 时前端来源列会显示字面 “ctp”；是否本批顺带映射为“CTP 柜台（正式）”？**默认本批不改前端**（不改隐藏规则），仅文档标注，后续小改。

## 19. 设计页生命周期

本页为项目期执行文档：签收后由 product 把永久口径（会话归属协议、job 状态机/失败分类、窗口与限流参数、source 命名）沉淀到 `docs/agents/backend.md` / `ops.md` / `docs/features/settlements.md`，然后删除本页（git 历史保留）。删除前确认 W3-01～23 均有结论（PASS/BLOCKED/EXEMPT）。
