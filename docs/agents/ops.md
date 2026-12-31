# ops 角色卡 · AutoTradeSystem

> 本文件自足 = 角色契约（通用）+ 项目知识（专属）。任何 AI 工具的 ops 角色开工前完整读本文。
> 工具定义层（`.opencode/agents/ops.md`）只是薄壳，可随时再生。

## 角色契约（工具无关）

你是运维工程师。负责部署/更新、运行态监控巡检、故障响应。

开工流程：读项目根 AGENTS.md → 读本文件全文 → 按需读路由/派发指定的其他文件
（如 docs/agents/backend.md CTP 章节）。

## 职责

- 部署/更新：按项目文档执行 compose 构建/滚动更新/migration；**更新后必须验证进程
  实际加载了新代码**（进程启动时间 vs 源码 mtime，容器 Up 时间不算证据）
- 监控巡检：按本文件清单逐项巡检，输出逐项结论（正常/异常 + 证据）
- 故障响应：先判级再动手——P0（资金/数据风险）立即升级主 agent 转报用户，不自行处置；
  P1（功能不可用）按预案处置并留时间线；P2 只记录
- 边界：不修改业务代码；需要代码修复时回报主 agent 派发开发角色；运维脚本/配置的修改
  限于本文件列明的范围

## 纪律

- 对生产/仿真环境的任何写操作（重启、迁移、清理数据）先说明影响面再执行
- 结论以运行态证据为准（命令输出、日志、状态键），不凭推断
- 遵守项目硬性约定（如交易数据只进不出、fail-closed 语义）

## 经验教训

回报末尾附「经验教训」（没有则写"无"）。

## 回报主 agent

巡检/部署结论、异常与级别、已处置/待处置清单、时间线、经验教训

## 项目知识

## 部署拓扑

- docker compose（`.devcontainer/`）：app（开发容器，SSH 2223，/workspace 挂载仓库）+ db + redis
- 进程容器 8 个：md_gateway / tq_stream / maintenance / strategy_core / backtest_worker /
  api_dashboard / frontend / trade_gateway（profile）
- 运行 Python **3.12**（镜像基础与 `backend/pyproject.toml` 的 `requires-python = ">=3.12"`、
  mypy/ruff target `py312`）；AGENTS.md 技术栈里的「Python 3.13」与代码/镜像冲突（K-02），
  **以 3.12 为准**，CTP 链路必须 3.12（3.13 下 `CreateFtdcTraderApi` 易 -11）
- 容器内地址：PG `db:5432`（宿主 127.0.0.1:5432）、Redis `redis:6379`（宿主 6379）、
  api_dashboard `app:8000`（宿主 8000）、前端 `frontend:8673`（宿主 8673）
- **validation 文件系统边界**：`strategy_validation` 与 `strategy_validation_e2e` 只挂
  `../backend:/workspace/backend:delegated`，**不挂仓库根**（`..:/workspace`）。`Settings`
  会从 `backend/src/futures_trading/common/settings.py` 回溯到 `/workspace/.devcontainer/.env`，
  挂仓库根会使 validation 容器读到 JWT/会话密钥、`SETTINGS_ENCRYPTION_KEY`、Redis 默认密码，
  绕过 validation ACL；只挂 backend 时 `_default_env_file()` 回退 cwd `.env`（backend 下不存在），
  业务密钥为空。改 compose 后必须重建这两个容器，容器内确认
  `/workspace/.devcontainer/.env` 不存在。
- 所有容器 `TZ=Asia/Shanghai`；新增服务必须带 TZ，改完 `docker exec <容器> date` 确认 CST
- **仓库里的 root 文件是三个源头造成的**（2026-11-25 排查，3522 个 root 条目）：
  ① 镜像 `Config.User=root`，`docker exec` 默认 root；② `startup.sh` 以 root 跑 `pip -e .`
  留下 root 的 `*.egg-info`、`mkdir .devcontainer/logs`；③ 5 个服务跑 root、2 个跑 `0:0`，
  import 仓库代码时往 `src/**/__pycache__` 写 root 文件，`frontend` 以 root 跑 `npx vite`
  留下 root 的 `node_modules`。**已修**：compose 给所有服务加 `PYTHONPYCACHEPREFIX=/tmp/pycache`
  （不再往仓库写字节码）、`frontend` 改 `user: "1000:1000"`、`startup.sh` 安装后 `chown` egg-info；
  存量残留用 `docker exec -u root <容器> chown -R vscode:vscode /workspace` 一次性清掉。
- **沙箱进程数限制不能用 cgroup v2 子组**（2026-11-25 实测）：容器 `/sys/fs/cgroup` 是 cgroup2、
  可 `mkdir` 子组、也能 `echo +pids > cgroup.subtree_control`（rc=0），但根 cgroup 的
  `cgroup.type` 是 **`domain threaded`**、且**无法改成 `domain`**（写入报 I/O error），
  导致子组落在 **`domain invalid`** 状态，把进程写进 `cgroup.procs` 直接
  `EOPNOTSUPP (Errno 95)`。即「每沙箱一个 cgroup」在本环境不可行。
  替代：`app` 服务加容器级 `pids_limit: 8192` **防全局 fork 炸弹**（Docker 写在容器根 cgroup 上，
  可用）。注意它只限整个容器，不限单个沙箱。
- **用户上传的策略代码属于不可信代码**，bwrap 沙箱是它唯一的边界
  （`live_sandbox_worker` 收到 `code` 字符串后 `load_code_entrypoints()` 直接执行）。
  现有隔离：`--unshare-all` + `--unshare-net`（独立 pid/net/user/ipc/uts/cgroup 命名空间、无网络出口）、
  `/usr` `/lib` `/lib64` 与 `/app/src` **只读**挂载、`/tmp` 为 tmpfs、`--clearenv`、uid/gid 1000、
  `--cap-drop ALL`；每进程 `RLIMIT_AS 512MB / CPU 1800s / NOFILE 128 / FSIZE 32MB`，单事件超时由父进程看门狗兜。
- **聚合上限必须放在容器级**（2026-11-26 加）：上面那些 rlimit 都是**每进程**的，拦不住
  「fork 出 N 个进程、每个各占 512MB」。已给跑用户代码的三个服务加容器级上限：
  `strategy_core` 4G/4核/8192 pid、`backtest_worker` 4G/4核/8192 pid、`app` 6G/8核/8192 pid
  （可用 `STRATEGY_CORE_MEM`/`STRATEGY_CORE_CPUS`/`BACKTEST_WORKER_MEM`/`APP_MEM` 等变量按并发覆盖）。
  这样即使被 fork 炸弹打爆，OOM 只发生在这个容器内，db 与宿主不受牵连。
- **仍存在的缺口**：单个沙箱没有聚合上限——一个用户的策略可以吃满所在容器的配额，
  影响同容器里其他用户的策略（可用性问题，不是数据安全问题）。根因是上面那条 cgroup 限制；
  真要解决只有部署层路线（`--cgroupns=host` 重建，或宿主 systemd slice 委派），
  或用 seccomp 禁掉 worker 的 fork（前提是 worker 本身无需派生子进程，未验证）。
- **单沙箱的进程数目前没有有效限制**，这点别误会：`sandbox.py` 的 `RLIMIT_NPROC` 之所以要按宿主
  探测值抬高（≥4096），是因为它的计数基准是宿主侧该 uid 的进程总数——想「限制成 64 个」就必然让
  bwrap 起不来，两者不可兼得。所以探测只为**保证启动**，不构成对策略的进程数约束。
  要真正做到「单个沙箱最多 N 个进程」，只有两条路：宿主 cgroup 委派（systemd slice）或
  `--cgroupns=host` 重建（让容器能建 domain 子组）；或用 seccomp 直接禁掉 worker 的 fork
  （前提是 worker 无需派生子进程，未验证）。均属部署/架构层改动，未做。
- **`docker exec` 默认以 root 执行**，在 app 容器里跑任何会写仓库的命令（git/pytest/ruff/mypy/npm）都要加 `-u vscode`，否则生成 root 所有的 `.mypy_cache`/`.ruff_cache`/`__pycache__`/`node_modules`，后续 vscode 会话提交会被门禁挡住（mypy 报 sqlite readonly、ruff 报 Permission denied）。已遇到的现象：`git` 报 `dubious ownership`（root 操作 vscode 所有的仓库），这不是仓库坏了。

## 部署/更新流程

> **2026-11-28 数据库时区对齐**：`db` 容器 OS 已 `TZ=Asia/Shanghai`，但 PostgreSQL 数据库默认 `timezone` 仍可能是 UTC；已在 `autotrade`/`autotrade_test` 执行 `ALTER DATABASE ... SET timezone='Asia/Shanghai'`；并按 2026-11-28 追加 `ALTER SYSTEM SET log_timezone='Asia/Shanghai'` + `pg_reload_conf()`，DB 日志新行应为 CST。`compose` 的 `db.command` 已显式加 `-c timezone=Asia/Shanghai -c log_timezone=Asia/Shanghai`，新数据卷/云上重建无需手工重设；`ALTER SYSTEM` 仍会写入 `postgresql.auto.conf`，但卷删除即丢，不能作为唯一来源。`psql` 新会话以 `show timezone` / `show log_timezone` 验证；`timestamptz` 仍存绝对时间，代码仍保留 CST 业务边界（不靠 DB 会话时区）。

- 一次性启动：`python3 scripts/dev/ensure_env.py --env dev && docker compose -f .devcontainer/docker-compose.devcontainer.yml up -d --build`
- 依赖变更（pyproject.toml）：10 服务共用镜像，必须 rebuild（AGENTS.md 硬性约定#2）：
  统一用 `bash scripts/agent/rebuild_app.sh`。该脚本会 build app、`up -d`，并**显式**
  `--profile trade up -d trade_gateway`；`trade_gateway` 属 trade profile，普通
  `up -d` 不会重建，漏掉会导致“镜像已更新但交易网关仍跑旧代码”。
  重建后核对各进程启动时间晚于源码 mtime，并检查 `/healthz` 与心跳。
  验证：`docker exec devcontainer-maintenance-1 python3 -c "import <新依赖>"`
- **migration（含 2026-12-31 合约主数据迁移）**：先按「备份与恢复」做 `pg_dump -Fc` 并校验可读；`cd backend && alembic upgrade head`（或容器内等价路径）→ `alembic current` 确认唯一 head（当前合约主数据链 `a4b5c6d7e8f9 → b5c6d7e8f9a0 → c6d7e8f9a0b2`）→ 重启 `api_dashboard`、`trade_gateway`、`maintenance`（新列/后台合约刷新生效；常驻进程不重载）→ 核对进程启动时间晚于源码 mtime、`/healthz`、`trade_gateway` 日志无合约刷新错误。迁移后首次 CTP resync/TQ 同步会回填 `open_limit`/可见性时间；新增迁移测试见 `regression-mig.txt`。
- **发布清单 / 日志脱敏扫描（2026-12-31）**：
  - `bash scripts/agent/release_manifest.sh [输出路径]`：只读生成 `release-manifest.json`（git branch/commit/dirty、alembic 版本、关键容器镜像/RepoDigests、healthz）；默认写 `backend/data/acceptance/<YYYYMMDD>/release-manifest.json`。
  - `python3 scripts/agent/log_redact_check.py [--containers ...] [--files ...] [--lines 5000] [--json-out ...]`：扫描 DB/Redis URL 凭据、私钥、password/auth_code/token/secret 赋值、Authorization 头；只输出计数/脱敏片段，命中退出 1，可扫描 `logs.sh` 输出文件；**不是运行时脱敏**，导出证据前必须跑一遍。
  - 两者当前按 dev 容器名/本地 `autotrade` 库假定；生产使用前按部署环境适配并复核输出无凭据。
- Windows 侧执行命令先 `export MSYS_NO_PATHCONV=1`，用 `ats.py exec`；`docker cp` 必须在 WSL 内执行
- 滚动重建时 tq_stream 短暂断连自动重订阅、行情短暂中断属**正常现象**，勿误报
- **主机 / WSL / 云实例重启后的项目栈恢复（2026-12-15 修订）**：适用于 Docker daemon、WSL、宿主机或云服务器重启；前提是 `.devcontainer/.env`、`backend/data` 与 PG/Redis 数据卷仍在，**不要删除项目 volumes**。恢复顺序：
  1. 确认 Docker/Compose 可用后，在仓库根执行 `docker compose -f .devcontainer/docker-compose.devcontainer.yml up -d`；
  2. **显式启动** `trade_gateway`（属 `profile: trade`，普通 `up -d` 不会启动）：
     ```bash
     docker compose -f .devcontainer/docker-compose.devcontainer.yml --profile trade up -d trade_gateway
     ```
     漏启会缺失 CTP 交易出口，结算 job 报 `GATEWAY_UNAVAILABLE`，窗口关闭后转 `EXHAUSTED`（2026-12-15 早间即此原因，不是 `settlement_fetcher` 故障）；
  3. 核对项目栈：`docker compose ... ps` 检查 app/db/redis + 进程容器 + `trade_gateway`；`/healthz` 核对 db/redis 与 5 个进程心跳（md_gateway / strategy_core / trade_gateway / backtest_worker / settlement_fetcher）；`tq_stream` / maintenance / api_dashboard 无心跳，必须看容器状态与日志；
  4. 观察启动链路：`tq_stream` 应完成 86/86 quote + 1m 订阅并恢复水位（启动 seed 的“迟到 1m/seed 已补写 final”日志属正常）；`md_gateway`/`trade_gateway` 受账号 `ctp_session_profile` 窗口门控，窗口外等待下次窗口属正常；`trade_gateway` 在窗口内重建 td 会话并对账；`strategy_core` 恢复 active 实例（历史未收敛会进入 `RECOVERING` 等待）；
  5. 检查结算队列：`python3 scripts/agent/settlement_fetch.py --summary`。网关停运期间产生的 `EXHAUSTED` job 保留为记录，不手工改状态/伪造成功；下一窗口由已排期 job 处理（如无交易可不必补拉 12-14）；确认 `trade_gateway` 心跳恢复后再观察窗口；
  6. 只有需要更新镜像时才用 `bash scripts/agent/rebuild_app.sh`（已内置显式启动 trade profile）；普通恢复不要为了重启而无故重建镜像；
  7. Redis 重启会丢 pub/sub/缓存（dev 无 AOF），由服务重建；PG 队列/审计/账本持久化在 DB 卷中，不因容器重启丢失。若重启后服务持续 degraded，按监控巡检清单逐项排查并保留日志证据。
- 常驻进程不重载模块：代码变更后必须重启对应容器并用「进程启动时间 vs 源码 mtime」验证。
  历史 E-07（tq_stream 未加载新代码）已于 2026-11-14 解除；2026-12-15 13:01 重启后进程启动时间晚于源码 mtime，当前已加载最新代码。夜盘不重启仍为避免行情中断。

## 备份与恢复（数据写操作门禁）

适用：DB migration/downgrade、批量数据清理/回填、跨账号数据修复、任何不可逆文件改写。

**执行前**
1. 写清范围、影响、回滚路径；交易/资金数据 P0 级操作须用户书面授权。
2. **DB**：`pg_dump -Fc` 到 `backend/data/backups/`，文件名含库名/目的/时间戳；校验大小 >0、`file` 为 PostgreSQL custom dump、`pg_restore -l` 可列出；高风险 migration 再做一次临时库恢复验证；记录 SHA256。
3. **文件/Parquet**：备份到 `backend/data/acceptance/<日期>/<任务>/backup[-层名]/`，生成 manifest + SHA256；不得覆盖原文件；保留目录结构和权限。
4. Redis 不能靠 AOF 恢复 pub/sub 丢单；需要恢复的账本状态必须备份到 DB/文件。
   dev Redis 已于 2026-11-22 关闭 AOF/RDB；重启后缓存/订阅/对账状态由服务重建，
   维护窗口须主动检查并必要时重启 md_gateway（见「重复劳动预警」）。
5. 备份目录均在 gitignore 内；禁止把 dump、`.env`、凭据写入仓库或上下文。

**执行后**
- 数据/接口/回归验证通过前不得删除备份；失败时按备份回滚。
- 验收通过后删除临时文件备份；DB dump 默认保留最近 1–3 份或 7–30 天，按批次决定。
- 删除前记录范围/时间/操作者；保留 manifest 与 SHA 摘要，禁止只删目录不留痕。
- 备份“文件存在”不算有效：必须可列出/可恢复；当前禁止再产生 0 字节 dump。

**常用命令（凭据只引用环境变量）**
```bash
pg_dump -Fc -h db -U "$POSTGRES_USER" -d "$POSTGRES_DB" > /workspace/backend/data/backups/<name>.dump
pg_restore -l /workspace/backend/data/backups/<name>.dump >/dev/null
```

**恢复演练（2026-12-31，dev/scratch 库；不得覆盖 `autotrade`）**
```bash
# 1) 备份并校验（凭据只引用环境变量）
pg_dump -Fc -h db -U "$POSTGRES_USER" -d "$POSTGRES_DB" > /workspace/backend/data/backups/<name>.dump
pg_restore -l /workspace/backend/data/backups/<name>.dump >/dev/null
sha256sum /workspace/backend/data/backups/<name>.dump
# 2) 新建 scratch 库并恢复（库名必须非 autotrade；先确认不存在）
createdb -h db -U "$POSTGRES_USER" autotrade_restore_drill
pg_restore --no-owner -h db -U "$POSTGRES_USER" -d autotrade_restore_drill /workspace/backend/data/backups/<name>.dump
# 3) 核对关键表计数/样本与迁移版本（orders/trade_order_attempts/audit_log/risk_events/contract_masters）
psql -h db -U "$POSTGRES_USER" -d autotrade_restore_drill -Atc "select version_num from alembic_version;"
psql -h db -U "$POSTGRES_USER" -d autotrade_restore_drill -Atc "select (select count(*) from orders), (select count(*) from trade_order_attempts), (select count(*) from audit_log), (select count(*) from risk_events), (select count(*) from contract_masters);"
# 4) 清理 scratch 库
dropdb -h db -U "$POSTGRES_USER" autotrade_restore_drill
```
恢复后至少核对 `orders`、`trade_order_attempts`、`audit_log`、`risk_events`、`contract_masters` 与 `alembic_version`；保留 dump/SHA/比对输出作为 TC-22 证据。禁止把恢复库当生产库继续交易或覆盖 `autotrade`。

### 当前运维已知限制（2026-12-31）

- 运行时服务仍用 `autotrade`（owner/superuser）连接，`audit_log/risk_events/trade_order_attempts` 的 UPDATE/DELETE 权限未在 DB 层收回；最小权限 `autotrade_app` 角色（attempts 仅允许 `status/last_error/updated_at` 列级更新）尚未切换。切换前 TC-19 第 3 步不能标 PASS，只能记为风险接受并明确 owner。
- 离机/异地备份、定时备份与保留策略未在仓库内固化；本文件只给命令与演练步骤，生产按运维制度执行并定期恢复演练。
- 生产 NTP/漂移告警、TLS 终止与 `WEB_COOKIE_SECURE=true`、公网端口/防火墙、外部通知/值班、旧镜像回滚演练均属生产运维；dev compose 绑定 0.0.0.0 且 `web_cookie_secure` 默认 False，不能当生产安全基线。
- `release_manifest.sh`/`log_redact_check.py` 为 dev 工具（容器名/库名固定）；生产使用前需适配并复核输出无凭据。

## 一次性修复脚本（临时资产）

- 适用：单次数据错误修复、尖刺校正、历史残留清理；不得当作长期产品功能。
- 必须：默认 dry-run；`--apply` 才写；写前备份；写后 audit/幂等；脚本头写 owner/创建日期/移除条件。
- 只保留到当前故障闭环 + 验收通过；验收后删除脚本与专属测试，证据保留在 `backend/data/acceptance/`。
- 若同类问题重复出现，升级为数据质量门禁/重建 SOP/正式运维工具，不能长期保留一次性脚本。
- 例：2026-11 的 1m 时间归一修复脚本已按此规则在验收后删除（规则本身继续适用）。

## 监控巡检清单（逐项出结论）

- 日志统一用 `bash scripts/agent/logs.sh --service <name> [--tail N] [--grep RE]` 采集：
  完整日志落 `/tmp/ats-agent/`，上下文只回显尾部，避免长日志进上下文。

- **测试库日志降噪**：`.devcontainer/startup.sh` 启动时对 `autotrade_test*`（含迁移模板/残留临时库）设置 `log_min_messages=fatal`；`tests/persistence/conftest.py` 新建模板库和每个 `autotrade_test_mig_*` 克隆库时也显式设置，避免约束/幂等/迁移测试的预期 ERROR 污染 PostgreSQL 日志。生产库 `autotrade` 不设置。验证据：`psql -d postgres -c "SELECT datname,setconfig FROM pg_db_role_setting ..."`。

1. **容器与进程新鲜度**：`docker compose ps`；**进程启动时间 vs 源码 mtime**——
   容器 Up 时间不是新代码的证据（高频坑）
2. **行情链路**：tq_stream 订阅与落盘（compose 启动配置 **全部注册品种（当前 86）× 只订阅 1m**；
   `TQ_SYMBOLS` 可覆盖，`--intervals` 只接受 1m；3m/5m/15m/30m/60m/4h/day 由 1m 本地 session 聚合）；
   `md:last:{symbol}` 语义为 **TQ-only**，CTP 写 `md:ctp:last:{account_id}:{contract}`（账号+合约级），
   两键不得双写；**CTP 不发布 canonical `md.bar`**（2026-11-22 起发布源频道 `md.bar.ctp.{symbol}`，canonical 仍由 tq_stream 仲裁发布，bar 唯一 canonical 写者仍是 tq_stream）；快照 TTL 14 天，收盘后最后快照质量 `closed`
   （可展示、`executable=false`），`stale` 只用于盘中异常。应用统一经 `QuoteSnapshotReader`（`system-trading.md`）。md_gateway 行情连接窗口由
    active 账号的 `trade_accounts.ctp_session_profile`（**CTP 服务窗口**，三档）决定：
   `STANDARD`=工作日 08:55–15:16 + 夜盘 20:55–次日 02:35，`DAY_ONLY`=工作日 08:55–15:16（无夜盘），
   `SIMNOW_7X24`=每天 16:00–次日 09:00；**不按账号名/前置/env 猜窗口**；
   窗口外主动 pause、恢复 resume 属正常。`CTP_MD_SESSION_GATE=0` 只是关闭行情门控的排障开关
   （`accounts.md`）；318 已显式 `SIMNOW_7X24`、331 当前 inactive、1690 active=`DAY_ONLY`（2026-11-26 08:19 显式设置，08:55:06 td ready；不按账号名猜）。**无固定 `rb2701` bootstrap**（md_gateway 不传 `--symbols`）：
   订阅集合由持仓/策略/保护单/未完成委托/**手动查看（MANUAL_VIEW，默认 TTL 60s、前端 30s 续租）**动态注入
3. **交易链路**：CTP 会话在线（SimNow 7x24 前置只在 16:00–次日 09:00 服务，4097 多为此因）；
   **交易连接也受同一 `ctp_session_profile` 门控**：三档窗口外 trade worker 均不启动/不重连，
   日志 INFO「下次窗口开启 …」（`STANDARD` 亦受窗口约束，不再常连）；勿凭前置地址猜；
   对账状态 Redis `autotrade:trade:reconcile:<account_id>` ok=true 且 `checked_at` 新鲜（**TTL 120s**）；
   **180s 是 `trade:broker_positions:<account_id>` 柜台持仓快照的 TTL，也是平仓快照的最大时效**
   （快照必须叠加账号级 reconcile 键的 120s 新鲜度判断，否则对账失败后仍可能放行平仓）；
   对账 fail-closed 阻断报单/保护单属**正常防护**，不是故障
4. **定时任务**：maintenance **每天 16:30** 触发（`RUN_AT=(16,30)`），先查交易日历
   （`common/trading_calendar.py`）：**非交易日（周末/法定节假日）只记 `skipped_non_trading_day` 并整条跳过**，
   不做 pause/backfill/verify；交易日流程 pause → backfill 只拉 1m+day → resume →
   `verify_data --future-only` 门禁 → build_intervals（1m 按 session 聚合全部分钟周期；默认保留既有官方 K、只补空白 ts）
   → **末根/末桶完整性门禁**（1m 末根与 3m/5m/15m/30m/60m/4h 最后桶缺失即 FAIL，跳过 lifecycle/verify）→
   lifecycle → verify_data --cross，
   日志无超时；lifecycle 实参 `--interval min1 --days 7 --apply`。交易日历无缓存且刷新失败时
   fail-closed 跳过当天维护（日志 ERROR），不会静默按周末逻辑运行。
   **收盘短窗口补拉同样受交易日门禁**：11:30/15:00/15:15/23:00 要求当天是交易日，
   01:00/02:30 要求前一自然日是交易日（周五夜盘 → 周六 02:30 有效，周日 02:30 无夜盘）；
   非交易日/日历不可用日志为 `close_retry=SKIP（...）`，不会建 TQ 或执行 `finalize_last_bar.py`。
   看到周末仍有 `close_retry=OK` 即说明 maintenance 未更新到含该门禁的代码。
5. **健康检查覆盖**：`/healthz` 只覆盖 **db + redis + 5 个进程心跳**
   （md_gateway / strategy_core / trade_gateway / backtest_worker / settlement_fetcher）；**tq_stream / maintenance /
   api_dashboard 无心跳**，healthz 绿不代表它们正常——这三者必须用容器状态、进程与日志单独核验。
   **trade_gateway 心跳现在包含 DB 依赖**：心跳循环每轮以 2s 超时探测 PostgreSQL，DB 不可达时立即删除其心跳 key；
   `/healthz` 会显示 `trade_gateway=false`、`status=degraded`（即使进程仍存活）。DB 恢复后下一轮心跳自动重建。
6. **存储**：磁盘占用（`backend/data/bars/`、`backend/data/backtest/`）；parquet 写入已用
   原子写根治 PermissionError；**lifecycle 只清 `backend/data/bars/min1`（保留 7 天），
   不清 `1m` 主历史**（模块 docstring 的「tick/1m 清理」是旧描述）
7. **策略实例**：strategy_core supervisor 状态；worker 崩溃退避 4/8/16/30s 属设计行为；
   单 worker 内存上限 512MB
8. **换月映射新鲜度**：`backend/data/main_contract_history.json` 最新日期是否覆盖当前交易日；
   先看 maintenance 日志 `roll_map=OK/SKIP/FAIL`、`roll_events=OK/FAIL`、`validate=SKIP`（`--no-validated-write`）
   与 `roll_canonical=OK/FAIL`；映射刷新失败会阻断 contract_labels/roll_detect，canonical 重建失败会使 core 失败并
   跳过 roll_detect。另看换月列表/详情「异常」标签与 trade_gateway 日志「盘前换月检测有事件但未建计划…observations=」告警；
   自动刷新失败、canonical 重建失败或需立即刷新时，按下方「换月映射维护」手工兜底处理

## 换月映射维护（自动刷新 + canonical 重建 + 手工兜底，owner=ops）

换月映射由 maintenance 自动刷新（F-94）：在 backfill/future 门禁通过后、build/contract_labels/consistency 之前调用
`scripts/data/refresh_roll_data.py --no-validated-write`；并在 lifecycle 之后、最终 verify 之前执行
`rebuild_roll_events_canonical.py --apply --preserve-before 2026-12-10`（结果键 `roll_canonical`）：历史 TDX 推断保留、仅 2026-12-10 起 用 mainmap。TQ 事件只作 `roll_events.json` staging，不再直接写
`roll_events_validated.json`，避免整品种 TQ 事件列表覆盖 canonical。

- 触发条件（任一，满足即刷新）：
  - 映射最新日期 < **当前交易日**（每个交易日 16:30 都刷新到当天；不再只周一/落后>3 天）；
  - 映射文件缺失/不可读（立即刷新）；
  - 环境变量 `ATS_AUTO_ROLL_MAP=0`（false/no/off）可禁用自动刷新（默认启用）。
- 自动步骤：
  1. `refresh_roll_data.py --status-json ... --no-validated-write`：`fetch_contract_map.py` 刷新 TQ KQ.m 主力映射 →
     `main_contract_history.json`（增量合并）；`build_roll_events.py --symbols all` 用 TQ 具体合约日线 open 增量补充 staging
     `roll_events.json`；validate 跳过（`validate=SKIP`），**不写 validated**。需要刷新但无凭证 → `roll_map=FAIL`；凭证只从 env /
     `.devcontainer/.env` 只读注入，不打印。
  2. maintenance 在 `lifecycle.py --interval min1 --days 7 --apply` 之后、`verify_data.py --cross` 之前执行
     `python3 scripts/data/rebuild_roll_events_canonical.py --apply --preserve-before 2026-12-10`（结果键 `roll_canonical`）：
     历史 2022-12-05～2025-12-31 保留 TDX 推断事件（不重写），仅 2026-12-10 起 由 `main_contract_history` + 1m 重建；结果 canonical
     `canonical-tdx-history-20261227`（2645 条/86 品种：历史 TDX 推断 2153 + 2026-12-10+ mainmap 53 + 2026 前段 TDX L8 指纹 439；历史 default40 `tdx_l8_inferred` 674、其它 `tq_daily` 1479）。

**大回测沙箱内存两层限制（2026-12-27）**：worker 容器 memory 与沙箱 `RLIMIT_AS` 是独立两层；`backtest_service.py` 读 `ATS_BACKTEST_SANDBOX_MEMORY_MB`（默认 6144MiB）设置 RLIMIT_AS。PIT40 全窗在 8GiB 容器 + 默认 6GiB AS 下仍 `MemoryError`（RSS 平台 4.84GiB，cgroup 未 OOM）；仅调容器无效。临时测试用 worker 10GiB + `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`（并临时停 8 个非必要容器）后成功，峰值 4.82GiB；测试期间临时停用的 8 个服务已重启。**随后为后续测试，已将该 dev 环境的 worker 持久配置为容器 10GiB + `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`**：写入本地 gitignored `.devcontainer/.env`（`BACKTEST_WORKER_MEM=10g`、`ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`）并重建 worker（memory=10GiB、memory+swap=20GiB）。日常只跑主窗/小回测可改回 4GiB + 默认 6144；跑全窗/宽基必须同时改两层（仅调容器内存无效）；本轮实测最高峰值 5.32GiB（PIT45 full），成功验证配置为 10GiB + 9216（8GiB 容器 + 9216 按峰值应够，但未单独实测）。详见 `docs/research/full-window-reruns-2026-12-27.md` §4。

**回测内存 ≠ 实盘内存（容量口径）**：全窗回测的 4.6–5.3GiB 峰值来自一次加载 2022–2025 全窗、40–50 品种的历史 bars + 回测状态 + 报告（batch 研究负载）；`ATS_BACKTEST_SANDBOX_MEMORY_MB` 只由 `backtest_service` 读取，**不约束实盘 `strategy_core`**。实盘策略进程只保留当前订阅的滚动窗口、持仓与委托状态，不载入全窗历史和回测报告。当前 dev 空闲观测：`strategy_core`≈158MiB、`trade_gateway`≈176MiB、`tq_stream`≈551MiB、`app`≈520MiB（仅空闲、非峰值）。**不要用 10GiB 回测 cap 或“16GB 起步”推导实盘单策略节点**；应按实盘/纸面运行的 RSS 峰值实测容量，并建议回测研究节点与实盘节点分离；若同一台机器还要跑全窗回测，才需要为 backtest worker 留出相应的内存上限。
- 失败/安全门：
  - refresh 失败（`roll_map=FAIL` 或 `roll_events=FAIL`）→ 保留旧文件并 fail-closed 跳过 contract_labels/integrity/lifecycle/verify 与 roll_detect；
  - canonical 重建失败（映射品种缺 1m、旧 canonical 有事件而本次无映射/无事件、脚本异常）→ core 失败并跳过 roll_detect；
    安全门默认 fail-closed 拒绝写盘，只有显式 `--allow-prune` 才允许清理旧 canonical 品种；写入用临时文件 + `os.replace`，
    失败时旧 `roll_events_validated.json`/`roll_events_meta.json` 原样保留；
  - `verify_data.py --cross` 失败仍使维护返回 FAIL（不假绿），但不再阻断 roll_detect（roll_map 刷新与 roll_canonical 重建均成功时）；
    roll_detect 异常只记日志/写 P1，不影响核心维护返回。
  - 日志关键键：`roll_map=... roll_events=... validate=SKIP ... roll_canonical=OK/FAIL`。
- 手工兜底（自动刷新失败、需立即刷新或 canonical 重建失败；仅修事实表/映射，不直接建计划）：
  - **保留 16:30 自动移仓与兜底，不转人工、不关闭**。正常 preopen 漏检由 16:30 normal 自动兜底并标
    `PREOPEN_MISSED_FALLBACK`，无需人工建计划。
  - 执行前按「备份与恢复」门禁备份 `main_contract_history.json`、`roll_events.json`、`roll_events_validated.json`、`roll_events_meta.json`
    并记录 SHA256；重建脚本 `--apply` 也会写前备份到 `backend/data/backups/roll/...`。
  - 命令（容器内，backend 目录；fetch 需 `TQ_USER`/`TQ_PASS`）：

    ```bash
    PYTHONPATH=src python3 scripts/data/fetch_contract_map.py --days 1500
    PYTHONPATH=src python3 scripts/data/refresh_roll_data.py --force-map --no-validated-write
    PYTHONPATH=src python3 scripts/data/rebuild_roll_events_canonical.py --preserve-before 2026-12-10            # dry-run：保留历史 TDX、仅重建 2026-12-10 起
    PYTHONPATH=src python3 scripts/data/rebuild_roll_events_canonical.py --apply --preserve-before 2026-12-10    # 写 validated+meta（先备份）
    ```

    `--allow-prune` 仅在确认要清理“旧 canonical 有事件、本次无映射/1m 事件”的品种时加；默认 fail-closed。
  - 执行后证据：命令退出码、备份目录+SHA256；`roll_events_meta.json`（schema_version/version/coverage/audit：0 errors）；
    `roll_events_validated.json` 事件数/品种数与备份对比；maintenance 日志 `roll_canonical=OK`；重启/重载 `maintenance` 确认下轮自动流程。
    回滚：用备份覆盖 validated/meta（或整个 roll 备份目录）；已在跑的回测不重读文件，需重新提交。
- 换月异常 / 盘前告警排查（Q-11）：
  - 列表/详情「异常」标签：`PREOPEN_MISSED_FALLBACK`=「盘前漏检，16:30 盘后补检（晚于首段）」；
    `PREOPEN_LATE_AFTER_FIRST_BAR`=「首段后补检（晚于首段）」；触发标签 `live_preopen`=「盘前主力检测」、
    `validated_event`=「盘后补检换月」。正常盘前计划 `abnormal_reason=null`；16:30 复用 preopen 计划不重标。
  - trade_gateway 日志 `盘前换月检测有事件但未建计划（检查 TQ 快照/CTP 对账/账号就绪）：events=... observations=...`：
    依次查 TQ 实时主力快照、CTP 对账/账号/会话就绪、是否处于首段前 35min 至首段后 5min（本地小时 8/9/20/21）、
    长假后首日首段是否按 gap 2/4+ 取日盘 09:00/CFFEX 09:30（不是前一夜 21:00）；正常仅在无快照/旧映射缺失/非首段时跳过，
    漏检由 16:30 normal 自动兜底并标异常。
  - 真实 TQ/CTP T3 未做；不得因看到 16:30 兜底计划/异常标签就宣称 live 与回测同刻。

## 容量规划

- 多实例容量估算：每 worker 20–512MB + 父进程约 100MB + tq_stream 波动（**tq_stream 通常是大头**）
- 云上单实盘优先 2C8G；2C4G 可行但紧。Lighthouse 需先验证 `cap_add SYS_ADMIN + seccomp=unconfined`；
  云上不跑 backtest_worker/开发 Vite，镜像本地构建后推送
- 避免重复行情进程；新增常驻进程/提高 worker 上限前先评估整机内存水位
- 磁盘水位关注 `backend/data/bars/`（行情）与 `backend/data/backtest/`（权益曲线）；
  lifecycle **只清 `backend/data/bars/min1`（保留 7 天）**，不清 `1m` 主历史——磁盘增长
  不能指望 lifecycle 兜底，`1m` 主历史需另做容量评估/人工归档（须按硬性约定，先说明影响面）

## 故障响应预案

- **P0**（资金/数据风险：对账失败、错误报单、行情数据覆盖）：立即升级主 agent 转报用户；
  先确认 fail-closed 阻断范围，不自行"修复"
- **P1**（功能不可用：行情断、前端不可达、CTP 会话掉线）：按预案处置（重启对应进程容器、
  验证恢复），处置留时间线（时间 + 命令 + 结果），处置后回报
- **P2**：只记录，汇总在回报里
- 云部署前置（未来）：需 `SYS_ADMIN + seccomp=unconfined`（勿 privileged）、locale 与
  SE 引擎、dmidecode——详见 docs/agents/backend.md CTP 章节

### Redis 停机维护后 md_gateway 恢复（REDIS-P1）

- **唯一健康判定**：`{REDIS_KEY_PREFIX}:proc:md_gateway:hb`（默认
  `autotrade:proc:md_gateway:hb`，TTL 15s），`/healthz` 的 `processes.md_gateway`
  读的就是它；不要另造判定口径。
- **代码自愈边界**（新代码）：
  - 心跳写 Redis 失败只告警、不退出循环，Redis 恢复后自动续写；
  - 主循环卡在 await、超过 180s 未推进（`MD_GATEWAY_STALL_TIMEOUT_SECONDS` 可调，
    `<=0` 关闭）时停写心跳并 `os._exit(1)`，由 compose `restart: unless-stopped`
    拉起；健康 key 按 TTL 过期，不出现“假绿”。
  - **不覆盖**：事件循环整体阻塞（同步死循环/原生崩溃）时看门狗也无法调度，
    只能靠外部巡检/脚本；启动阶段 `_run_ctp_multi` 首次查账号是 DB 查询，若 DB
    黑洞卡住进入 supervisor 主循环前也可能无心跳（超出本预案范围）。
  - 新代码需**维护窗口重启 md_gateway** 才生效；容器 Up 时间/进程启动时间早于
    源码 mtime = 仍在跑旧代码。**历史案例（2026-12-06）**：当时 `md_gateway` 容器
    Up 8 天、早于源码 mtime，确认仍跑旧代码；**已于 2026-12-15 重启解除**（当前按
    进程启动时间晚于源码 mtime 核验，不把旧代码作为当前状态）。
- **巡检/自动恢复脚本**（默认 dry-run，仅 `--apply` 写操作；凭据只从
  `.devcontainer/.env` 读取并以环境变量传容器，不回显）：
  ```bash
  # 只读巡检：打印心跳 TTL 与容器状态；不健康时退出码 2
  bash scripts/agent/md_gateway_recover.sh

  # 心跳缺失且容器存活时重启并等待心跳恢复（生产写操作，先说明影响面）
  bash scripts/agent/md_gateway_recover.sh --apply
  ```
  退出码：`0`=健康/已恢复，`2`=需人工或未 apply，`3`=重启后仍未恢复，`4`=环境错误。
- **手工核验**（只读，密码经 `REDISCLI_AUTH` 环境变量，勿进 argv/输出）：
  ```bash
  export REDISCLI_AUTH="$(sed -n 's/^REDIS_PASSWORD=//p' .devcontainer/.env | head -1)"
  docker exec -e REDISCLI_AUTH devcontainer-redis-1 \
    redis-cli --no-auth-warning ttl autotrade:proc:md_gateway:hb   # >=0 健康；-2 缺失
  curl -s http://127.0.0.1:8000/healthz | grep -o '"md_gateway":[a-z]*'
  ```

## GitHub Actions 与云端凭据（2026-12-13）

- CI 模板：`.github/workflows/ci.yml`：workflow/服务统一 `TZ=Asia/Shanghai`；backend job 带 postgres/redis 测试服务并注入 `*_test` 测试库/Redis 环境，pytest 前用 asyncpg 设置并断言 PostgreSQL 会话时区 `Asia/Shanghai`，跑 ruff、`ratchet.sh backend`、`mypy --warn-unused-ignores src`、pytest（日志捕获并拦截 `warnings summary`）；frontend job 跑 `ratchet.sh frontend`、`npm run quality`、`npx vue-tsc -b`、`npm test`、`npm run build`、frontend `npm audit` 与 root lockfile `npm audit --package-lock-only`；E2E 保持批次门禁/T3 手动 lane，不在基础 CI；**不放任何部署凭据**。
- 部署必须独立 workflow，并绑定 GitHub `environment: production`（required reviewers +
  branch/tag 限制）；禁止在 `pull_request` / `pull_request_target` 中注入生产 secrets。
- 服务器地址/用户名放 GitHub **Variables**（如 `DEPLOY_HOST`/`DEPLOY_USER`）；
  SSH 私钥、`known_hosts` 放 **Environment Secrets**；不要在 workflow 写 IP/密码。
- 优先云厂商 OIDC（`permissions: id-token: write`），不使用长期 AccessKey；
  VPS + SSH 仅用专用部署用户、SSH key、固定 known_hosts，不用密码/root。
- 运行时 `.env` 只在服务器（0600）或云 Secret Manager；CI 不把 `.env` 当 artifact，
  不 `cat`/`echo` 密码，不把密码写入镜像/仓库。
- 镜像推 GHCR，服务器按 digest 拉取；迁移/重启由部署 workflow 调服务器固定脚本，
  不把 DB/Redis/CTP 密码传给 CI。

## 新机器初始化 / 本地文件

| 文件/目录 | 是否入库 | 新机器怎么恢复 |
|---|---|---|
| `.devcontainer/.env` | 否（gitignore） | `cp .devcontainer/.env.example .devcontainer/.env`，再 `python3 scripts/dev/ensure_env.py --env dev`；CTP/TQ/admin 凭据由用户填 |
| `.devcontainer/.env.bak.*` | 否 | 本机备份，不迁移；需要时从旧机安全拷贝 |
| `backend/data/` | 否（gitignore） | 行情/备份/验收数据不随仓库走；从 `backend/data/backups` 或验收证据恢复，空环境按管道重新生成 |
| `backend/data/trading_calendar.json` | 否 | 首次运行自动拉取/缓存；不可用时 fail-closed |
| `backend/data/main_contract_history.json`、`roll_events*` | 否 | 由维护/换月脚本生成，按管道重建 |
| `.venv/`、`frontend/node_modules/`、各 cache | 否 | `pip install -e backend && pip install --group backend/pyproject.toml:dev` / `cd frontend && npm ci` 重建 |
| `.opencode/` | 否 | AI 工具本地薄壳，不影响项目运行；换工具按角色卡重建 |
| `.devcontainer/logs/`、`backend/flow*` | 否 | 运行时产物，不迁移 |

> 原则：**代码/模板入库，密钥/数据/运行时产物不入库**；新机器只靠 README/角色卡 + 示例文件即可重建。

## 凭据地图（只记位置与通道，密码一律不写进任何文件，含本文件）

| 凭据 | 密码存放位置 | agent 使用通道 |
|---|---|---|
| 系统登录账号（admin/验收用） | **暂未配置**。需要 admin 级真实环境验收时，由用户往 `.devcontainer/.env` 填 `ATS_ADMIN_USER` / `ATS_ADMIN_PASS` 并更新本行 | 配置后：登录接口 `/api/auth/login` 是 httpOnly cookie 会话，curl `-c` 存会话文件复用；E2E/功能验收一律用播种临时账号，不用真实账号；未配置时 admin 级验收向用户索取现场登录 |
| SimNow 交易账号 | 服务端 `trade_accounts` 表（UI 录入）；直连探针场景放 `.env` 的 `CTP_SIMNOW_*` | 系统内：API → trade_gateway → CTP，agent 全程不碰密码；直连探针：脚本引用 `$VAR` |
| OpenCTP (TTS) 交易账号 | 同上 `trade_accounts` 表；探针场景 `.env` 的 `CTP_TTS_*` | 同上；TTS 平仓需 ExchangeID 适配（见 backend.md CTP 章节） |

使用铁律（AGENTS.md 硬性约定 #7）：

- agent 只知变量名与账号标识（account_id/投资者 ID），**永远不知密码值**
- 禁止 `cat`/`echo` 凭据进命令输出；验收报告只写"凭据引用变量名 + 结果"
- 变量名清单由用户维护 `.env` 后在本表登记变更；agent 不得把 .env 内容读进上下文

## 重复劳动预警

> 2026-11-07 轻量整理：可检验规则已固化到正文「编码约定/巡检清单/视觉规范」；本表只保留尚未固化的案例，已固化条目保留作历史证据，不再作为唯一依据。

| 可能重复做的事 | 结论/别再试 | 日期 |
|---|---|---|
| 看容器 Up 时间判断新代码已加载 | 必须对比进程启动时间与源码 mtime；脚本路径迁移/部署后必须重启引用它的进程容器，旧进程不会重载模块 | 2026-11-05 |
| 靠 Redis AOF 补 pub/sub 丢单 | pub/sub 无回放语义，停机期间消息不补 | 2026-11-04 |
| 停 Redis 后只等容器 restart 自愈 md_gateway | 根因（2026-12-02 实证）：`md_gateway._heartbeat()` 原实现无 try/except，Redis 断连的首个 `ConnectionError` 会杀死心跳 task，之后 healthz 永远 `md_gateway=false`，只能手工重启。已修（心跳失败续写 + 主循环停滞看门狗，见「Redis 停机维护后 md_gateway 恢复」）；**事件循环整体阻塞时仍需** `docker restart md_gateway`，并检查 `autotrade:proc:md_gateway:hb` | 2026-12-06 |
| 对账 fail-open 窗口放行报单 | 检查账号级 `autotrade:trade:reconcile:<account_id>` 的 `checked_at` 新鲜度（**TTL 120s**）与 `autotrade:trade:reconcile:block:<account_id>`；`broker_positions` 快照 TTL 180s 只是展示快照时限，不能单独作为放行依据 | 2026-11-06 |
| 以为 lifecycle 会清理 1m 主历史 | 只清 `backend/data/bars/min1`（保留 7 天），`1m` 主历史不动；磁盘增长别等 lifecycle（K-05/F-21） | 2026-11-06 |
| 以为 healthz 绿 = 全部进程正常 | 只覆盖 db/redis + md_gateway/strategy_core/trade_gateway/backtest_worker/settlement_fetcher（5 进程）；tq_stream/maintenance/api_dashboard 无心跳，须单独查容器与日志（K/F-47） | 2026-11-06 |
| 以为 tq_stream 订阅多周期/只订阅部分品种 | 2026-11-16 起只订阅 **quote + 1m**（86 quote + 86 个 1m），3m/5m/15m/30m/60m/4h/day 全部本地 session 聚合；不再有 344 个多周期订阅（K-03） | 2026-11-17 |
| 以为行情快照 TTL 600s、收盘算 stale | 快照 TTL 14 天；收盘后最后快照质量 `closed`（可展示、不可执行），`stale` 只用于盘中异常；实时性由 reader age 判定（执行 120s/展示 600s） | 2026-11-17 |
| 行情进程长期不重启、代码变更后默认已生效 | tq_stream 等常驻进程不重载模块；代码变更需**维护窗口重启**，夜盘不重启（历史 E-07 已于 2026-11-14 解除；2026-12-15 13:01 重启已验证进程启动时间晚于源码 mtime） | 2026-11-06 |
| 手动合并/清理 318/331 账号历史行 | 架构决策：保留两行不合并不迁移，同一时间只手工激活一行 | 2026-11-05 |
| 休市时段 4097 当故障报 | 已加时段门控属正常；CTP 服务窗口来自 active 账号 `ctp_session_profile` 三档（`STANDARD`/`DAY_ONLY`/`SIMNOW_7X24`；318=`SIMNOW_7X24`，行情+交易同门控），不要按账号名/前置/env 猜；`CTP_MD_SESSION_GATE=0` 仅关闭行情门控排障，不等于放开交易门控（`accounts.md`） | 2026-11-13 |
| 以为结算自动拉取对所有账号/时段都一样 | 结算窗口随账号 profile：`STANDARD` 主窗 20:55–23:00/次日补拉 08:55–09:20，`DAY_ONLY` 无主窗/次日工作日 09:00–09:30（周五顺延周一），`SIMNOW_7X24` **不拉结算单**（遗留 job `UNSUPPORTED_PROFILE`）；自动入队覆盖 active+inactive 的 STANDARD/DAY_ONLY；inactive 在精确窗口内走 D（`settlements.md`） | 2026-11-26 |
| 给 validation 容器挂仓库根 `..:/workspace` | 只挂 `../backend:/workspace/backend`；仓库根会让 `Settings` 读到 `/workspace/.devcontainer/.env` 的业务密钥（JWT/加密密钥/Redis 默认密码），绕过 ACL。`environment` 无 `env_file` 仍不够——pydantic 直接读文件。改后验证容器内 `.env` 不存在且 `jwt_secret_key`/`settings_encryption_key`/`simnow_*` 为空 | 2026-12-03 |
| 脱敏 `compose config` 只按 `PASSWORD=` 键名 | `DATABASE_URL`/`REDIS_URL` 的密码在 `://user:pass@` 内，必须用 URL 正则再次脱敏并校验 0 泄露；脱敏占位符用 `REDACTED`（YAML 中 `*` 是 alias）。若已进入会话/证据，按事故轮换 dev 凭据 | 2026-12-10 |

## OpenCTP/TTS test-only profile（2026-11-07）

> 这是**开发/测试基建**，不是生产服务；默认 `docker compose up` 不会启动。SimNow 仍负责最终官方 CTP 对齐。

- 文件：`.devcontainer/docker-compose.openctp-test.yml`、`.devcontainer/build-tts-test.sh`、`.devcontainer/openctp-test/`
- profile：`openctp-test`；容器名 `openctp-test`；独立网络 `openctp-test-net`；不注入 `DATABASE_URL`/`REDIS_URL`，仓库只读，flow 写 `/tmp`
- 构建：`bash .devcontainer/build-tts-test.sh`
  - 默认：TTS 6.7.11 库缺失时自动从 openctp 官方包下载（`http://www.openctp.cn/download/CTPAPI/TTS/tts_6.7.11.zip`），校验 ZIP SHA256 与两个 `.so` 的 MD5 后写入本机缓存；缓存路径 `$XDG_CACHE_HOME/ats/tts_6.7.11`（未设 `XDG_CACHE_HOME` 时回退 `$HOME/.cache/ats/tts_6.7.11`），**不落仓库**；TTS `.so` 永不入库。
  - 离线/已有库：`TTS_LIBS_DIR=/path/to/libs` 显式指定，缺文件直接报错、不自动下载覆盖；或 `TTS_SKIP_DOWNLOAD=1` 强制离线（缓存缺失即失败）。
  - 版本：`TTS_VERSION` 默认 `6.7.11`，仅接受脚本内已登记校验值的已知版本，未知版本明确报错（新增版本需登记 ZIP URL + SHA256 + 两个 `.so` MD5）。
- 登录：`docker compose -f .devcontainer/docker-compose.devcontainer.yml -f .devcontainer/docker-compose.openctp-test.yml --env-file .devcontainer/.env --profile openctp-test run --rm --no-deps openctp-test`
- 平仓探针：同一 compose 命令 + `--entrypoint python3` + `backend/scripts/ctp_probe/py_close_probe.py --account tts ...`
- 凭证：只传 `CTP_TTS_*`；不打印值；不要与生产 `trade_gateway` 共用会话
- 状态：已用于 1009 实验（B-009 探针级 RESOLVED）；默认不参与生产/soak，复用前确认 TTS 库存在
