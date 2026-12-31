# backend 角色卡 · AutoTradeSystem

> 本文件自足 = 角色契约（通用）+ 项目知识（专属）。任何 AI 工具的 backend 角色开工前完整读本文。
> 工具定义层（`.opencode/agents/backend.md`）只是薄壳，可随时再生。

## 角色契约（工具无关）

你是后端工程师。通用纪律与语言无关；语言、框架、领域规则全部来自本文件与 AGENTS.md。

开工流程：读项目根 AGENTS.md → 读本文件全文（命令真相源、坑与预警都在此）→
按需读路由/派发指定的其他文件（如 docs/agents/ops.md、test.md）。

## 工作纪律

- 先读懂再改：改动前先看相关代码与预警表，确认不是在重复踩坑
- 新增/修改 `backend/scripts/` 前先看该目录 README；移动被 `maintenance.py` / Dockerfile
  引用的脚本必须同步引用
- 改动最小化：不做任务之外的"顺手优化"
- 完成前：跑项目规定的后端测试命令（见 `docs/agents/test.md` 回归集），确认通过
- 不确定就问主 agent，不要猜

## 经验教训

回报末尾附「经验教训」：新踩的坑、新约定、被驳回的原因（没有则写"无"）。

## 回报主 agent

- 改动点列表（文件路径:一句话摘要）
- 测试命令与结果
- 遗留风险
- 经验教训

## 项目知识

## 仓库结构（backend）

```
backend/src/futures_trading/
├── common/             # kernel：DTO/端口/账号环境/设置/加密/品种注册表（G-08-B0）
├── trading/
│   ├── domain/         # 聚合根 + 领域服务（PositionSizer/RiskEngine）
│   ├── application/    # 用例；已提取域子包：account/、settlement/（G-08-B/C）
│   ├── composition/    # 组合根适配器（当前：account 端口转发 execution/strategy）
│   └── infrastructure/ # parquet_store（行情落盘）/ backtest / account_probes
├── processes/          # md_gateway / tq_stream / maintenance / strategy_core / api_dashboard
```

### G-08-C（account 成包，2026-12-08）

- **包**：`application/account/{service,runtime,write_scope,quota,users,environment}.py`，
  跨域只从 `application.account` 包根导入，不设兼容 shim。
- **边界**：application 业务跨域边 70→50、向上边 13→4（account 9 条全消）、模块环 3；
  `infra→application` 例外 7→6（E20 改 kernel 账号凭证端口）。
- **端口**：kernel `common/account_ports.py` 定义 `RetainedProbePort` /
  `AccountSummaryReadPort` / `AccountLifecyclePort` / `ActiveAccountCredentialPort`；
  默认探针在 `infrastructure/account_probes.py`，strategy/execution 转发在
  `trading/composition/account_adapters.py`；account 不得反向 import 两域 application。
- **命令**：`python3 scripts/quality/module_boundaries.py check --config backend/.module-boundaries.toml`；
  `cd backend && PYTHONPATH=src lint-imports --config .importlinter`（3 kept / 0 broken / 6 ignored）。

## 编码约定（§5.0.1，从现有代码反向提炼的事实级规则）

> 本节只描述代码现状，不发明新标准。新增代码与之不一致时，要么改代码，要么先改本节（需有代码证据）。
> 核验路径均相对 `backend/`；抽查命令示例见各条末尾。

### 1. 分层判断规则

- **domain 必须纯净**：只能 import 标准库与 `common.types` / `common.errors` / 同级 domain，
  禁止 import application / infrastructure / processes。校验：
  `grep -rn "infrastructure\|application\|processes" src/futures_trading/trading/domain --include=*.py | grep import` 应为空。
  代表：`src/futures_trading/trading/domain/model/order.py`（状态机 + 不变量）、`domain/service/risk_engine.py`。
- **application = 用例编排**：跨聚合规则、事务边界、投影、对账、结算等都放这里；允许调用
  `infrastructure`（现状大量直接 import persistence/ctp，例：`application/fill_writer.py`、
  `application/settlement/import_service.py`）。新逻辑若可用既有 ports 表达，优先走 ports（`application/ports.py`）。
- **infrastructure = 外部适配**：SQLAlchemy 模型、Redis 总线、CTP SDK、Parquet、回测撮合；
  代表 `infrastructure/persistence/models.py`、`infrastructure/messaging/bus.py`、`infrastructure/ctp/adapters.py`。
- **processes = 长驻进程与装配**：信号/心跳/循环/订阅，不承载业务规则；代表
  `processes/base.py`（`ProcessBase` 骨架）、`processes/trade_gateway.py`。
- **router 是接口适配层**：只做鉴权、参数校验、HTTP 状态码映射，业务实现下沉到 application；
  代表 `trading/router/manual_order.py`（路由薄、校验后投递 Redis）。
- **新 application 文件必须逐文件登记模块边界**：`backend/.module-boundaries.toml` 按文件列出允许的 import 边界，不能只登记一个模块或依赖目录通配；新增 `trading/application/execution/trade_guard*.py`、`executor_guard.py` 时须逐个补条目，否则 `module-boundary` 门禁失败。验证跑 `python3 scripts/quality/module_boundaries.py check --config backend/.module-boundaries.toml`，不要用放宽边界的配置绕过。

### 2. 命名模式

- 模块 `snake_case`、按职责单数命名：`*_service.py`（用例）、`*_projection.py` / `projections.py`（投影）、
  `reconciliation.py`、`*_port.py`；进程入口与进程同名：`processes/<name>.py`。
- 类 `PascalCase`：聚合根用业务名词（`Order` / `Position` / `Portfolio`）、`XxxService`、`XxxPort`、
  `XxxError`；路由入参 `XxxIn` / `XxxCreate` / `XxxPatch`。
- 函数动词开头且语义完整：`create_` / `list_` / `update_` / `ensure_` / `claim_` / `advance_`；
  私有辅助 `_snake_case`（如 `_session_for`、`_write_reconcile_status`）。
- 测试文件 `tests/<layer>/test_<module>.py`；测试函数 `test_<行为>_<预期>`，常用
  `..._is_409_and_idempotent`、`..._fail_closed`、`..._rejects_other_users_account_as_404`
  （见 `tests/processes/test_order_cancel.py`）。
- DB 表名复数 `snake_case`（`orders` / `protective_orders` / `audit_log`）；迁移文件名
  `migrations/versions/<rev>_<snake_desc>.py`（如 `..._wave2_account_isolation.py`）。

### 3. 注释与 docstring

- 每个 `.py` 首行必须有中文模块 docstring（现状 103/103），写职责、边界和关键不变量，
  不复述函数名；代表 `application/reconciliation.py`、`router/manual_order.py` 的模块头。
- 公共类/函数必须有中文 docstring；私有函数只在意图不明显时写单行中文注释。
- 关键规则的行内注释标注来源编号与事故背景：`W1-08` / `P0-1` / `M4-E A` / `2026-10-21 事故`；
  不要把“为什么”只留在 commit message。
- 捕获宽异常后**不重新抛出**（降级/跳过/置不可信）必须带原因：
  `except Exception as exc:  # noqa: BLE001 - <不能拖垮主流程/必须 fail-closed>`（全库 340 处，
  均为进程循环、心跳、健康检查或 fail-closed 语义）；捕获后立即 `raise` 的
  （如 `persistence/database.py::session` 回滚）可不加。
- 标识符、协议字段、状态码、错误码保持英文；业务解释与用户可见文案用中文。

### 4. 类型标注与错误处理

- 全函数类型标注是硬要求：`pyproject.toml` 的 mypy 开启 `disallow_untyped_defs` /
  `disallow_incomplete_defs` / `check_untyped_defs`；新文件头用 `from __future__ import annotations`。
- 价格/数量/金额一律 `Decimal`，经 NewType `Price` / `Quantity` / `Money` 表达；禁止 float；
  零值用 `common.types.ZERO`（`ONE` 同理）。见 `common/types.py`。
- 业务错误继承 `common.errors.DomainError`：输入校验 `ValidationError`、聚合不变量
  `InvariantViolationError`；领域专用错误放 `trading/domain/errors.py`（如
  `InvalidOrderTransitionError`、`InsufficientPositionError`）。
- 路由层错误映射成固定状态码：`KeyError`→404、`IntegrityError`→409、业务校验→422、权限→403、
  未登录→401、异步受理→202；`detail` 用可操作的中文文案，不回显内部异常原文。
- fail-closed 的代码写法：状态字段缺失按 False（`bool(getattr(session, "resync_complete", False))`）、
  查询/解析异常即置不可信并拒绝、绝不回退到更弱的数据源。代表
  `processes/trade_gateway.py::_AccountRouter._session_for`、`router/manual_order.py` 的持仓快照校验。
- 跨进程失败不把裸异常抛给上游：发布 `ERROR` 事件并写 `audit_log`（`processes/trade_gateway.py`）。

### 5. 测试规范

- 目录镜像源码分层：`tests/{domain,application,infrastructure,persistence,processes,common}/`；
  文件名 `test_<被测模块>.py`。
- 共享 fixture 只在 `tests/conftest.py`（`rb_instrument`、`start_ts`、真实 PG 的 `db`）；
  用例内 fixture 用 `*_db` 命名并通过 `monkeypatch.setattr(<module>, "database", db)` 注入
  （如 `tests/application/test_protective_orders.py::protective_db`）。
- 真实 PG 一律走 `db` fixture：库名必须含 `_test` 才执行，否则 `pytest.skip`；测试后 DELETE 全表，
  **绝不 `drop_all`**（会破坏 alembic 版本表）。
- 建表在 `pytest_sessionstart` 做**一次**（幂等），`db` fixture 不再逐用例 `create_all`。
  因此**用例内不得 DROP/重建表**——会话级 schema 不会自愈；需要删表的只有 `tests/persistence`
  迁移测试，它们走 `mig` 车道单独跑。
- 迁移测试（`tests/persistence`）默认**进程内**执行 alembic（省每次数百毫秒子进程启动）；
  验证 CLI 输出文本 / 跨进程隔离的模块必须在模块顶部声明 `ALEMBIC_SUBPROCESS_ONLY = True`。
- 测试库在会话启动时 `ALTER DATABASE ... SET synchronous_commit = off`（实测每次提交 32ms→1.37ms，
  免掉容器盘 fsync）；这是**提速项**，权限不足时降级为警告继续跑。
- 异步测试文件顶部 `pytestmark = pytest.mark.asyncio`（`asyncio_mode = "auto"`）；
  仅测真实 PG 的文件用 `pytestmark = pytest.mark.db`。
- **测试预算（实现者）**：只跑与本批改动直接相关的 T0 单文件 / T1a 受影响子集；**代码迭代期禁止跑完整 r1a/r1b/R0**。
  每改一版只跑定向；只有本批代码冻结后才跑一次 r1a/r1b，R0 只在提交/推送前跑一次。
  review 修复同样只跑定向，不得每轮重修都全量重跑。
- **纳入 R1 的条件**：涉及订单/成交/持仓/对账/撤单/保护单/日切/结算/策略实盘运行/账号隔离的
  测试文件，必须同步加入 `scripts/agent/regression-r1a/b/c.txt`；新增交易测试不加 = 回归假绿。
- **迁移测试**：`persistence/*_migration.py` 与 `test_*_downgrade.py` 归 MIG（`scripts/agent/regression-mig.txt`），
  不留在 R1a；实现者改迁移/DB 时跑 `bash scripts/agent/test.sh mig`。
- 断言用具体错误类型 + `match=`（`pytest.raises(ValidationError, match="trail_distance")`），
  并断言副作用（DB 行、Redis 键、审计），不只断言日志或返回值。

### 6. 配置与常量

- 全局配置只在 `common/settings.py` 的 `Settings`（pydantic-settings）与单例 `settings`；
  新增配置加字段（环境变量同名大写）；业务代码禁止散落 `os.getenv`（一次性脚本除外）。
- 凭证只走环境变量或加密表，代码只引用变量名（AGENTS #7）；`SETTINGS_ENCRYPTION_KEY` 为空时
  账号保存必须被拒（fail-closed）。
- Redis key 统一 `{settings.redis_key_prefix}:<域>:<名词>[:<id>]`，默认前缀 `autotrade`。既有模式：
  `autotrade:trade:reconcile:<account_id>`、`autotrade:trade:reconcile:block:<account_id>`、
  `autotrade:trade:broker_positions:<account_id>`、`autotrade:md:last:<symbol>`（**TQ-only**，只由 `tq_stream` 写）、
  `autotrade:md:ctp:last:<account_id>:<contract>`（账号+合约级 CTP，只由 `md_gateway` 写）、
  `autotrade:md:ctp:{want|subs}:<account_id>`、`autotrade:md:ctp:capability:<account_id>:<contract>`、
  `autotrade:proc:<name>:hb`、`autotrade:backtest:{progress|cancel}:<run_id>`、
  `autotrade:strategy:runtime:<instance_id>[:symbol:<symbol>|:seq]`（策略运行态缓存，key/TTL 见
  「策略 SDK 与 CODE 沙箱」）。
  行情分源口径见 `system-trading.md / accounts.md`；**两键禁止双写，应用读行情统一经 `QuoteSnapshotReader`，不得直读 key**。
- TTL 用代码常量并注释依据：对账状态 120s、柜台持仓快照 180s、**行情快照 14 天**（`QUOTE_SNAPSHOT_TTL_SECONDS`；只约束 Redis 保留时长，实时性由 `QuoteSnapshotReader` 按 age 判定：执行 120s / 展示 600s）、进程心跳 15s（`trade_gateway` 另要求 PostgreSQL 可达：2s `SELECT 1` 探测失败即清理心跳使 healthz 降级；`ProcessBase._heartbeat_dependencies_ok`）、策略运行态/品种快照 90s（`RUNTIME_STATE_TTL_SECONDS`，seq 键无 TTL）；
  key 必须有 TTL 或明确清理，避免无限增长。
- 业务常量/映射放模块顶部大写常量或 `backend/config/*.json`（如 `config/roll_mapping_overrides.json`），
  不写死在函数体里。

### 7. API 路由与 DTO

- 一个资源一个 `trading/router/<resource>.py`，模块级
  `router = APIRouter(prefix="/api/<资源复数>", tags=["<短横线名>"])`
  （如 `/api/protective-orders` + `tags=["protective-orders"]`）。
- 在 `processes/api_dashboard.py` 统一注册并挂鉴权：
  `app.include_router(<x>_router, dependencies=[Depends(get_current_user)])`；只有 `/healthz`
  与 `/api/auth/*` 公开。新增 router 必须挂这层守（漏挂 = 裸奔）。
- 入参在 router 模块内定义 Pydantic `BaseModel`（`XxxIn` / `XxxCreate` / `XxxPatch`），约束写
  `Field(...)`（`min_length`、`gt=0`、`pattern`）；不要在这里定义响应模型。
- 输出统一 `dict[str, Any]`，列表用资源名包裹：`{"accounts": [...]}`、`{"protective_orders": [...]}`、
  `{"runs": [...]}`；同步成功用 `{"ok": True}`，异步受理返回 202（回测 job）。
- 前端契约不读本卡摘要：以运行中 `/openapi.json` 为准（见下节）。

### 核验命令（抽查，只读）

```bash
cd backend
grep -rn "infrastructure\|application\|processes" src/futures_trading/trading/domain --include=*.py | grep import
grep -rLn 'from __future__ import annotations' src/futures_trading --include=*.py
grep -rn "except Exception" src/futures_trading --include=*.py | grep -v "noqa: BLE001"
# 以 ruff 全配置结果为准；grep 命中包含 logger.exception/raise ... from exc 的合法豁免，
# 不等于 BLE001 违规，不要按命中数直接判失败
```

## 兼容/临时标记处理（G-09-D）

门禁 `naming_comments.py` 的批次号必须为 0；`兼容/临时` 命中先按语义分类，不得直接删注释：

| 类别 | 动作 |
|---|---|
| `DELETE_CODE` | 旧字段/旧变量/旧响应回退/shim/死代码：删代码 + 调用方 + 测试 |
| `MIGRATE_THEN_DELETE` | 旧 DB 行/旧 Parquet/旧 Redis key/旧消息：先备份、迁移/排空、校验，再删 |
| `REWORD` | 当前契约被误标为“兼容”：只改措辞，必须保留真实技术含义 |
| `KEEP` | 当前必要契约/外部 CTP/结算格式/全局对账入口：保留，注释写“当前事实/旧键仅回源” |
| `TEMP_FALSE_POSITIVE` | 临时目录/故障/休市/交易日历/测试 tmp：扩充扫描 allowlist，不按债删除 |
| `TEMP_DELETE` | 真正开发临时逻辑：删除或转永久 |

规则：数据来源不可推断时不得伪造（如 Parquet source）；不得新增无到期条件的兼容层；
新增“兼容”必须写旧数据/旧调用来源与移除条件。细则见 `docs/agents/quality-baseline.md` §3.12。

## API 契约真相源

- 前后端接口契约的真相源 = api_dashboard 运行时的 OpenAPI：`http://127.0.0.1:8000/docs`
  （交互式）或 `/openapi.json`（schema）；本文件与 frontend.md 的接口摘要只是索引，**不作契约依据**
- 改接口（路径/参数/响应结构/语义）后：前后端都先核对最新 schema，再同步更新调用方；
  角色卡摘要与实际不符时按 AGENTS.md 硬性约定 #8 处理（以代码为准 + 回报修正）

## 环境与命令

- 运行时 Python 版本以镜像与 `pyproject.toml` 为准：`Dockerfile` 基础镜像
  `python:3.12-bookworm`、`requires-python = ">=3.12"`、mypy/ruff target `py312`。
  AGENTS.md 技术栈中的“Python 3.13”与镜像/配置冲突（K-02），不得据此升级；
  CTP 链路必须 3.12（见下）
- 直连 CTP 探针/验收的凭据通道见 `docs/agents/ops.md` 凭据地图；系统 API 鉴权流程（httpOnly
  cookie 会话）见 `docs/agents/test.md` 验收鉴权

- 开发容器 app（SSH 2223，/workspace 挂载仓库）+ db + redis；进程容器 8 个：
  md_gateway / tq_stream / maintenance / strategy_core / backtest_worker / api_dashboard / frontend / trade_gateway
- 容器内地址：PostgreSQL `db:5432`（宿主 127.0.0.1:5432）、Redis `redis:6379`（宿主 6379）、
  api_dashboard `app:8000`（宿主 8000）、前端 `frontend:8673`（宿主 8673）
- 启动/重建/巡检：见 `docs/agents/ops.md`（本文件不复制部署命令）
- Windows 侧执行命令：先 `export MSYS_NO_PATHCONV=1`，再用 `ats.py exec`（见 AGENTS.md）
- 后端测试：见 `docs/agents/test.md` 的 `R0`（命令真相源；本文件不复制）

## Windows/WSL 开发环境坑

- UNC（\\wsl.localhost）不能覆盖已存在文件 → 改仓库内已有文件走 WSL/容器内
- `.devcontainer/startup.sh` 不能加 `set -e`：PID 1 下任一失败会杀掉整个容器
- 脚本统一 644：chmod +x 会让 WSL 侧 git 显示 modified，以 WSL 侧 `git status` 为准
- `docker cp` 必须在 WSL 里执行（Git Bash 侧无 docker CLI，会静默失败）
- sshd 不继承 compose env：ats.py exec 已自动 source `.devcontainer/.env`
- 测试/验证统一走 `scripts/agent/test.sh`（docker 模式为 `docker exec -u 1000:1000`），禁止以 root 写 `backend/data`；test.sh 发现 root 属主文件会报错，清理用 `sudo chown -R autotoll:autotoll backend/data`
- **发布/证据与门禁脚本（2026-12-31）**：`bash scripts/agent/release_manifest.sh [输出路径]` 生成只读发布清单（git SHA/脏状态、alembic 版本、关键容器镜像、healthz）；`python3 scripts/agent/log_redact_check.py [--containers ...] [--files ...] [--json-out ...]` 扫描日志凭据模式，只报告计数/脱敏片段、命中退出 1；二者都不输出凭据原文。
- 发布清单不替代生产镜像 digest/发布审批；log 扫描是证据门禁，不是运行时脱敏。详见 `docs/agents/ops.md`、`docs/agents/test.md`。

## 依赖变更（pyproject.toml 改动必读）

- 10 服务共用镜像 `devcontainer-app:latest`，依赖构建时固化 → 改 pyproject 必须重建镜像：
  `docker compose -f .devcontainer/docker-compose.devcontainer.yml --env-file .devcontainer/.env build && ... up -d`
- 验证：`docker exec devcontainer-maintenance-1 python3 -c "import <新依赖>"`
- ❌ 不要用「运行时 uv run --with 注入」当长期方案——镜像才是唯一真相源

## 时区（最容易错，全项目统一）

- 所有容器 `TZ=Asia/Shanghai`，容器内本地时间即北京时间
- 代码一律 `datetime.now()` / `pd.Timestamp.now()`，**禁止自行 +8 或 tz 转换**（会重复偏移）
- 历史：容器曾为 UTC → 夜盘 `hour>=21` 判断永不成立、00:00–08:00 交易日错一天
- 新增服务/新 compose 文件必须带 `TZ=Asia/Shanghai`，改完 `docker exec <容器> date` 确认 CST
- 例外：tqsdk kline datetime 是 UTC 纳秒纪元，走协议层转换（`tq_stream._to_beijing`），勿混淆
- **CST 日期 helper（B-021，2026-12-06，新代码/高风险日期查询必用）**：`common/beijing_time.py` 是时区/日期口径唯一入口——
  `CST`、`now_cst()`（aware CST）、`to_cst()`（aware→CST；naive 按项目本地时间 `replace(tzinfo=CST)`，**绝不 +8**；
  非 datetime 抛 `TypeError` fail-closed）、`day_bounds_cst()`（CST 自然日 `[start,end)` 的 aware UTC 边界，
  可直接比较 `timestamptz`）、`sql_cst_date()`（`date(timezone('Asia/Shanghai', column))`）、
  `trading_day_cst()`（只委托 `trading_calendar.trading_day_of`，不复制夜盘规则）。
  **全仓收敛（B-021 收口）：`backend/src/futures_trading` 内除本模块外不得再出现**
  `ZoneInfo("Asia/Shanghai")`、`LOCAL_TZ`/`_CST`/`_BEIJING`/`CST` 本地常量、`timezone(timedelta(hours=8))`、
  无参 `astimezone()`、`func.date(func.timezone("Asia/Shanghai", col))` 或 pandas `tz_localize("Asia/Shanghai")`；
  统一用 `now_cst`/`to_cst`/`day_bounds_cst`/`sql_cst_date`/`trading_day_cst`。
  pandas/第三方确需字符串时区名时用 `CST.key`（或 `str(CST)`），不硬编码第二份字符串。
  语义分层不变：交易日 21:00 界用 `CST`/`to_cst` + `trading_day_start`，CST 自然日边界用
  `day_bounds_cst`/`sql_cst_date`；展示/CSV 日期用 `to_cst`；`datetime.now(UTC)` 落库时间戳保持 UTC。
  tqsdk 协议层 `_to_beijing` 仍可做纪元转换，但时区名取 `CST.key`。验收 grep：
  `grep -rn 'ZoneInfo("Asia/Shanghai")\|LOCAL_TZ *=\|_CST *=\|CST *=\|astimezone()' backend/src/futures_trading --include=*.py`
  只应命中 `common/beijing_time.py`（及测试/注释中的说明）。

## K 线时间约定（标准已定，勿再讨论）

- 统一 tqsdk 约定 = 自然时间 + **START 戳**；TDX 戳是 END，导入已统一 −1 分钟
- 夜盘归属自然时间（周五夜盘 = 周五 21:00），不移动；跨零点夜盘（02:30）不动
- 大周期 resample `label="left"`，自然整点起点标注
- 日盘收盘过滤用 `hour < 21`（不要 `<=900`，会截断国债 15:15）
- 回测：当根 close 出信号 → **下一根 open 成交**（防前视）；bar 信息区间 `[ts, ts+周期)`

## 回测引擎要点

- 回测执行只走 IR 引擎（`IrBacktestEngine`）与 CODE `StrategyRuntime` + `MultiPeriodBacktestEngine`
  （同一时间戳先 1m 撮合，再触发 15m/60m 信号）
- 换月（R-11.13 起）：IR/CODE 回测与用户策略**同源**加载 `data/roll_events_validated.json`（`_load_scoped_roll_book` 按区间裁剪）；
- 预热（2026-12-20）：CODE `JobRequest`/`BacktestJobSpec` 新增可选 `warmup_bars`（0～1000，默认 0；需 `start_date`，IR 拒绝）；worker 在 `start_date` 前按订阅周期加载最后 N 根已闭合 bar，用覆盖 `start_date` 前换月的 `RollBook.within(None, end_date)` 做同一复权+合约映射，`runtime.preload` 进 `ctx.bars`；预热不进引擎时间轴、不触发 `on_bar`/成交/权益，报告 `config.warmup_bars` 记录；默认 0 保持旧结果可复现，`/scan` 不支持；
  触发点是**事件所属交易日的首根 bar**（`trading_day_of(bar.ts)==trading_day_of(event.ts)`，有夜盘落前一日 21:00、无夜盘商品落 09:00、金融 CFFEX 落 09:30），
  不再是 `bar.contract` 变化；平旧价取前一根 bar close、开新价取本根 bar open（`price_source="bars"`），
  事件里的 `old_price/new_price` 仅记录 `event_price_diff`（>5% 才记 `price_check=suspicious`）
- **换月条件换月（B-6 起，回测侧）**：换月时刻只读**最近已收信号 bar 的裁决缓存**（CODE `_update_roll_verdict`；IR 回测按 RollPolicy 执行），`HOLD 同向` → 原子换月零空窗；反向/缺失/超时（lag>3）→ CLOSE_ONLY 只平旧 + 下一信号 bar 重开；缺失 fail-closed（HIGH `RISK_ROLL_VERDICT_MISSING`）。硬约束：**不得**在换月分支重算/重放信号或调 CODE `on_bar`（未来函数/状态双重计数）；实盘 RollExecutor 仍无条件移仓，条件化是独立批次。报告级 `roll_status` 仍三态（兼容旧消费方）并新增 `roll_close_only_count`（CLOSE_ONLY 不计入 `roll_executed_count`）；事件行带 `verdict_action/verdict_direction/verdict_ts` 快照供归因
- **复权口径（B-1 起，勿混用）**：指标计算吃**后复权序列**（2026-11-27 起默认 `roll_adjust=ratio`，对齐 TB 官方选择；`difference`/`none` 保留为合法配置项），撮合/平旧价取数/权益/展示吃**真实主连序列**；`Bar.adj` 打标 + 撮合/平旧价/权益三处 fail-fast（喂 adj 必抛）。平移条件是**交易日比较**（`trading_day_of`），不是 `event.ts > bar.ts` 时钟比较——后者会让夜盘品种换月日夜盘段错误 +gap。策略里把真实成交均价换算到指标空间要用**同根 bar 的 adj/raw 比值**（difference 差值、ratio 因子两式同源），禁止拿真实均价直接与 adj 序列比较（假止损）。sizing 侧止损距离一律**真实点数**：CODE runtime `_atr` 与 IR `_atr_value` 按当根 bar 的 `Bar.adj_factor` 折算回真实点数（ratio 同段内因子恒定 → 信号/止损/手数逐位不变）。实盘换月平移挂在 `strategy_core` per-bar 路径，重启幂等
- 换月成本口径：`roll_cost` **只含两腿手续费**；基差 `basis` 通过真实平/开进 PnL，不单列计量（主连回测含换月基差损益）
- 合约归一：`rbl8` 等非月份合约统一 `{symbol}9999`；同品种同一时刻只允许一个合约持仓（违反 fail-closed 记 `OPPOSITE_POSITION`）
- **合约身份键（B-4 起，勿再各自实现）**：所有跨模块的 contract 比较一律走 `common/contract_key.py`（strip+小写，无 pandas）——
  持仓/订单/`_last_prices`/`_contract_symbols`/`net_direction` 键全用它；`instruments[symbol].contract` 是唯一对外真相，只写 registry 形式（CZCE 大写 `TA505`）。
  历史教训：事件文件 CZCE 是大写 `TA501`、行情 bar 是小写 `ta2701`，`startswith(symbol)`/`==` 这类裸比较会整段跳过换月或「无可平持仓」静默丢单——四处各写一份归一已合并为一处，别再加第五份
- 回测报告含 `roll_count/roll_executed_count/roll_applicable/roll_status/roll_reason/roll_gap/roll_basis/period`（三态：`NO_ROLL_DATA`/`NO_EVENT_DATA`/`NO_EVENT_IN_RANGE`）与 `engine_version`
- 回测默认 `PriceType.MARKET`（下一根 open ± 滑点）；实盘仍走限价
- 平今/平昨计入指标；`_apply_fills` 先平后开稳定排序，broker 层拒同品种/同合约反向 OPEN（不入账，记 `risk_events`）
- mapping 例外走 `backend/config/roll_mapping_overrides.json` 显式配置 `action=accept_tqsdk`，
  重跑校验用 `PYTHONPATH=src python3 scripts/data/resolve_roll_fallbacks.py`（可 `--dry-run`）；
  `scripts/data/validate_roll_events.py` 每品种结束即写回、建议 10~15 品种分批（防 OOM 丢进度）

## 数据管道

- 数据源结论：历史分钟只能靠通达信客户端盘后下载（API 补全不可行：ExHQ 失效 / akshare 1023 根 / tqsdk 1m 仅 1.5 月）；日线与实时靠 tqsdk
- TDX 二进制：`D:\ds\minline\{市场}#{合约}.lc1`、`D:\ds\lday\{市场}#{合约}.day`；**无持仓量字段**（TDX 格式本身没有，持仓量只在 tqsdk 来源行）
  - 市场码：28=CZCE 29=DCE 30=SHFE 47=CFFEX 66=GFEX
  - `.lc1`（32B）：`u2 日期码((年-2004)*2048+月*100+日)` + `u2 时间码(时*60+分)` + `f4 OHLC` + `f4 成交额` + `i4 成交量` + `i4 保留`
  - `.day`（32B）：`i4 日期(YYYYMMDD)` + `f4 OHLC` + `f4 成交额` + `i4 成交量` + `i4 保留`
- 期货通缓存（`D:\new_tdxqh\vipdoc\ds`）会滚动淘汰旧数据，盘后须及时合并进 `D:\ds`（merge_exec2.py 幂等）
- 主力连续：以 L8（主连）为准 ≡ tqsdk KQ.m；不能按日选成交量最大拼主力（AP 假跳变 13.7%）；day 锚定拼接保证分钟/日线对应
- 换月：canonical 事实表为 `roll_events_validated.json`（`canonical-tdx-history-20261227b`，schema_version=2；2021 条/86 品种：窗口内 2022-12-05～2025-12-31 TDX 推断 1259 + legacy `tq_daily` 106；窗口前 2022-06-10～2022-12-02 仅保留最近 120 根 TDX L8/L9 日线（7545 行）+ TDX daily-only 预热 164；2026 前段 TDX L8 指纹推断 439；2026-12-10 起 TQ mainmap 53；2026-12-27 prewindow 重跑见 `docs/research/prewindow-tdx-unification-rerun-2026-12-27.md`；详见 Q-10；旧 mainmap 全历史 1798 条与旧 raw5m 结果均不可比/仅历史）；旧 TQ 日线事件由 `build_roll_events.py` 生成，`roll_events.json` 仅 maintenance TQ staging、不读（validated 缺失也不回落 legacy）；**事件 `ts` 锚点 = 换月交易日可交易首根**——有夜盘品种前一日 21:00、无夜盘商品 09:00、CFFEX 金融（IF/IH/IC/IM/T/TF/TS/TL）09:30；09:25 集合竞价**不生成事件**，复用旧 CFFEX 09:00/09:25 ts 时自动纠正为 09:30。历史 184 条 CFFEX 事件已于 2026-12-06 迁移为 09:30（备份 `data/backups/roll/cffex-0930-*`）；mapping 例外走 `backend/config/roll_mapping_overrides.json` 显式配置，不写死 Python。**2026-12-19 换月补全**：`fetch_contract_map.py --days` 默认从 800 提到 1500（`refresh_roll_data.py` 显式同传，常量同源 `contract_map_io.DEFAULT_HISTORY_DAYS`），映射/事件覆盖 2020-10→2026-12；节假日前夜无夜盘时事件锚点改为 roll_date 09:00/09:30（已修 16 条新事件并通过 15m/3m 校验；已有事件会复用旧 ts，后续新建事件仍按前一日 21:00 规则，需按无夜盘判定或复核）。旧 30 品种研究池 857 条事件全部 verified（历史口径）；旧样本换月感知复核见 `docs/research/archive/2022-2024-pdf-v2-robustness.md §7`；当前现实口径统一读 canonical `roll_events_validated.json`（TQ 主力映射 + 1m 首根；`roll_source="raw_5m"` 仅历史别名；旧 raw5m 协议/结果不可比、须重跑/重注册）
- 换月计划异常/触发（Q-11）：迁移 `d9e0f1a2b3c4`（down_revision `b0c1d2e3f4a5`）为 `roll_plans` 增 `abnormal_reason` nullable，`trigger_source` 约束增 `live_preopen`；盘前正常计划 `live_preopen`/`abnormal_reason=null`，首段后 grace 补检 `PREOPEN_LATE_AFTER_FIRST_BAR`，16:30 normal 新建（非复用 preopen）`PREOPEN_MISSED_FALLBACK`，复用已有 preopen 计划不重标；API 返回 `abnormal_reason`，换月列表「异常」标签/详情中文原因；触发标签 `validated_event`→「盘后补检换月」、`live_preopen`→「盘前主力检测」。
- 覆盖率限制（**不可修**）：bb/wr/RS/fb 分钟缺失；日线高低价约 2.3% 品种·日未被覆盖；2024-10-25 等缺口
- **历史 1m 安全回填口径（2026-12-19）**：TDX 历史补全只允许向既有 `bars/1m` 与派生周期的**首根之前**补新 ts，既有行必须逐值不变；`import_tdx.py` 默认 `merge_fill_only` 是新行优先覆盖同 ts，不得直接用于“不得覆盖既有行情”的回填。本次复用 `build_symbol_anchored` + `build_intervals` 同口径聚合，先只读审计，再只写早于既有首根的缺失行（1m 新增 9,274,796 行/派生 6,181,663 行，既有 86 文件×8 周期逐值保持不变，备份 `backend/data/backups/tdx-history-20261219/bars_before`）。
  - TDX L8 历史起点因品种而异：旧 30 品种研究池（历史口径）中 2022-12-05 起仅 19 个（+si 2022-12-22 共 20）；2023-07-21/28 起 23 个，2023-08 起 26 个，2023-09-15 起 27 个；au/ag/sc 分钟历史仅从 2024-03-13/18 起，**全 30 品种 1m 自 2024-03-18 才齐**。
  - **2026-12-19 换月补全后（历史口径；2026-12-27 起 canonical 恢复为历史 TDX 推断（default40 `tdx_l8_inferred` 674 + 其它历史 `tq_daily` 1479）+ 2026-12-10+ mainmap 53 + 2026 前段 TDX L8 指纹 439，共 2645 条；本条以下为 12-19 历史补全记录，见 Q-10）**：`main_contract_history` 86 品种覆盖 2020-10-19→2026-12-21（1500 交易日，旧 834 天/2023-07-13 起），`roll_events_validated` 2659 条（旧 1630 + 新增 1029，旧事件/验证状态全保留；旧 30 品种研究池 857 条全 verified，2022-12-05～2023-07-13 研究池 71 条全 verified（历史口径））；新增 1029 中 992 verified / 37 unverified（36 price_mismatch 主要为 RS/fb/wr/bb/JR/PM 等低流动/老合约，1 条 LR missing_contract_3m），旧有 1630 条及状态 100% 保留；73 个切换因 TQ 无具体合约日线未生成（JR/RI/PM/LR/WH 等无源或极低流动品种，研究池无遗漏）。2022-12-05→2023-07-12 现已可按真实主力映射/验证换月事件执行；旧样本 §6 是旧 roll 口径历史记录，换月感知复核见 §7。
  - 历史回填缺失（`al` 14 天、`bb` 7、`pb` 9、`RS` 64、`sc` 2、`ss` 20、`wr` 12；目标区间 2022-12-05→2024-10-18）均为 TDX L8/L9 源缺失、只有 L7（次主连）不匹配日线，按 day 锚定原则留空不伪造；历史 >20% 跳变均为换月/真实极端行情（CJ/SA/ec/jd/lh/si 及既有 RS/bb），证据见 `backend/config/data_quality_exceptions.json`。
- **source 写入**：`fetch_exhq.fetch_one` 新拉取行显式 `source="tdx"`、`fetch_tq.fetch_one` 显式 `source="tq"`；合并只让新行带来源，既有行的 `tq/ctp/tdx/legacy(空)` 原样保留。历史大面积为空 `source` 按 legacy 读取，无重拉比对证据不得批量改或伪造。
- **day 缺口 TQ 定向回退**：`backfill.py` 仍先 ExHq 批量；`find_day_gaps` 仅查目标交易日 day，残留缺口交 `scripts/data/tq_day_backfill.py`：KQ.m 只取数并 `wait_update` 等待首帧（受单品种超时保护）；`contract/series` 必须来自 `MainContractMap.has_mapping(symbol, target_day)` 的目标日显式具体月份合约（缺失/非具体合约不写），只写缺失目标日、`append_bars(skip_existing=True, source="tq")` 不覆盖已有行/不碰 1m/派生，TQ 日线按 CST 交易日过滤；单品种 45s 超时、连续 2 次超时熔断、整批 300s 预算，意外异常在最外层边界收敛为 deferred，不拖垮 maintenance/tq_stream。`maintenance` 在 `_refresh_roll_map` 成功后、finalize/build 前再调用 `backfill.py --tq-day-fallback-only --target-day <day>` 复查残留 day 缺口（失败只日志）。不做 day 缺失 H/L 主观阈值分级；`verify_data` 仍对缺失 day 报非零。
- **日线 OI/合约补齐（2026-12-28，Q-13/Q-14）**：`scripts/data/enrich_day_contract_oi.py` 用 TQ 具体合约日线（当前/到期均可）补主层 `bars/day` 缺失 `open_interest`，并只在 TQ 当日 OHLCV 唯一匹配时把 L 系列 `contract` 改为具体月份合约（`series`/OHLCV/source/已有 OI 不动；无匹配保持原样）。默认 dry-run，`--apply` 前备份 `data/backups/day-pre-oi-enrich-20261228-1800`，manifest 在 `data/acceptance/20261228/day-oi-enrich/`；支持 TQ 缓存 + `--no-fetch` 重放。结果（首次 18:46 + 二次 20:05 + 21:05 主映射纠正）：OI 99.98%、补 77,271 行、L 剩 14、contract 改 16,900 行（只 L→具体，二次不改具体 contract）；缺 OI 14 行（全 L；Q-14 EXEMPT）。**关键口径**：每日 contract 映射以 `main_contract_history` 为准，不能从 `roll_events_validated` 的日期重建（历史事件为 TDX 推断、可能晚 1 日或漏薄品种换月，如 bb）；二次按 map 补 1,044 行 OI 并回退中途误改的 492 行 contract。备份 `backups/day-pre-oi-secondpass-20261228-2005`（回滚二次改动）、`day-pre-oi-map-correct-20261228-2105`（中间态审计）；最终 manifest `acceptance/20261228/day-oi-enrich/map_correction_manifest.json`。
- **换月检测交易日归属/水位**：`detector.event_trading_day` 走 `trading_day_cst`（naive 按本地时间、aware 转 CST，21:00 夜盘归下一交易日；日历不可用抛 `TradingCalendarError` fail-closed）；`_latest_events`/`_conflicted_symbols` 均按交易日分组。`roll.service.run_detection(day, mode=normal|replay)` 以 `audit_log(action="roll.checked")` 水位幂等（normal `roll:checked:{day}`、replay `roll:checked:{day}:replay`，互不抑制）；文件级 `validated_missing:`/`validated_invalid:`、可恢复前置观察（`OBS_ACCOUNTS_UNAVAILABLE`/`OBS_SNAPSHOT_UNAVAILABLE`/`OBS_MAIN_CONTRACT_UNAVAILABLE`/`OBS_CANDIDATE_FAILED`）或候选创建失败时不写完成水位，允许同日重判；单行/单 symbol 脏事件不阻断水位。`replay` 只写观察/审计、不写 `RiskEvent`、不创建计划；历史缺水位扫描不自动执行。
- **series / contract 双字段（2026-12-12）**：`series` = 实际价格来源序列（如 apl8 / KQ.m@... / ap705），
  `contract` = 真实身份；`bars_to_df` 为域 `Bar` 落盘（tq_stream canonical、finalize 末根、实时写入）
  统一写 `series=contract`，因此未来数据两条标签都不为空。历史空 `series` **不得从 contract 反推**
  （来源未知/`legacy` 一律跳过）；新/近期空值的自动修复与门禁见下方 maintenance 的 series 门禁，
  手工修复用 `scripts/data/repair_bar_series.py`（默认 dry-run；`--apply` 备份+manifest；`--rollback` 可逆）。
- 盘后 SOP：`merge_exec2.py` → `scripts/data/import_tdx.py --intervals 1m --full-replace` → `scripts/data/build_intervals.py --replace`。**`build_intervals.py` 默认是既有官方 K 优先、只补空白 ts**（1m 缺根桶不覆盖已有行），只有 1m 时间约定修正/整库重建才用 `--replace` 整文件按 1m 聚合重建。
- 定时任务（maintenance，**每天 16:30 触发** `RUN_AT=(16,30)`，可用 `ATS_MAINTENANCE_RUN_AT` 覆盖）：
  先 `is_trading_day` 判交易日——**非交易日只记 `skipped_non_trading_day` 并整条跳过**（不 pause/补缺/校验）；
  交易日历不可用（无缓存且刷新失败）fail-closed 跳过当天（K-04）。交易日流程：pause tq_stream →
  `scripts/data/backfill.py --with-secondary`（只补 day/1m + 次主连 L7 的 1m，子进程
  `fetch_exhq.py --only-today`）→ `scripts/data/sync_contract_master.py --batch-size 100` 同步 TQ 合约主数据
  （默认启用，`ATS_AUTO_CONTRACT_MASTER=0` 可关；在暂停订阅窗口内、backfill 之后执行；独立 180s 超时 `CONTRACT_MASTER_SYNC_TIMEOUT_SECONDS`；失败/超时只告警、
  保留旧主数据、不阻断后续步骤；非交易日不运行）→ resume → `verify_data.py --future-only` 门禁（未来日期即中止后续）
  → **换月映射刷新 `refresh_roll_data.py --no-validated-write`**（backfill/future 之后、build/contract_labels 之前；TQ 只更新 `roll_events.json` staging，`validate=SKIP`、不写 validated；
  `should_refresh_roll_map` 按“映射最新 < 当前交易日”即刷新，缺失/损坏立即刷新，不再只周一/落后>3 天；
  凭证判定与环境变量/`.devcontainer/.env` 统一，需要刷新但无凭证 → `roll_map=FAIL`（不 SKIP）；
  refresh 失败（`roll_map`/`roll_events`）→ `roll_map=FAIL`/`roll_events=FAIL`，
  build/dirty repair 可继续但 **fail-closed 跳过 contract_labels/integrity/lifecycle/verify 与换月检测**，
  避免用旧映射修标签/判定；刷新成功后在 finalize/build 前调用
  `backfill.py --tq-day-fallback-only --target-day <day>` 复查残留 day 缺口，失败只日志）→
  `scripts/data/finalize_last_bar.py` 一次无状态末根补拉（只补本地缺的
  session 末根 1m，附 `source=tq`；失败只日志、不阻断 build；同日盘末根 11:29/14:59/15:14）
  → `build_intervals.py`（1m 按精确 session 分桶聚合 3m/5m/15m/30m/60m/4h，与实时 `MultiIntervalAggregator` 同口径）
  → 迟到 1m dirty repair → **contract_labels 门禁**（roll_map 刷新之后执行，用当天新映射自动修 1m contract；
  `--apply` 后仍有映射缺失行 `blocked>0` 即非零退出并列出 blocked symbol/day → 维护 FAIL，不能用
  `mismatch_after=0` 掩盖“没映射所以没校验”）
  → **series 修复门禁**（contract_labels 之后、integrity 之前：`repair_bar_series.py --days 7 --apply`
  只把窗口内 `series` 为空/空串/NaN 且 `source ∈ {ctp,tq,tdx,tick}`、`contract` 非空的行补成
  `series=contract`；非空 series 与原 OHLCV/contract/source 一律不动；`legacy`/NO_SOURCE/无 contract
  的空值属无证据历史，跳过不猜、不算失败；apply 后仍“来源已知 + contract 非空 + series 空”即非零退出
  → 维护 `series=FAIL` 并跳过 lifecycle/verify）
  → **末根/末桶完整性门禁 `_integrity_gate`**（1m 末根与全部分钟周期最后桶缺失即 FAIL，跳过 lifecycle/verify）
  → `lifecycle.py --interval min1 --days 7 --apply` → **canonical 重建 `scripts/data/rebuild_roll_events_canonical.py --apply`**（结果键 `roll_canonical`；refresh 不再写 validated；安全门：映射品种缺 1m 或旧 canonical 有事件而本次无映射/事件默认 fail-closed、显式 `--allow-prune` 才清理；临时文件+`os.replace`，失败旧 validated/meta 保留；失败即 core fail 并跳过 roll_detect）→ `verify_data.py --cross`；
  backfill 或 future 门禁失败会跳过 build/lifecycle，integrity 失败会跳过 lifecycle/verify，
  不继续在异常数据上派生/清理；day 由 backfill 真实日线提供，不由 build 聚合。
  **1m ts dtype 防护（2026-12-28，Q-15）**：`append_bars` 读入 existing 后先把 `existing["ts"]` 归一为 datetime（防止历史修复脚本写出的字符串 ts 导致 `Timestamp/str` 混排、实时落盘整日失败）；`verify_data` 新增 `KIND_TS_DTYPE`，在归一前检查原始 ts dtype（`ts 列不是时间类型`）。repair/manual 修复严禁 `astype(str)` 回写 ts；证据见 `docs/research/incident-2026-12-28-1m-ts-dtype.md`。
  `verify_data.py --cross` 另核对历史 day 覆盖（2026-12-28，Q-12）：主层 5m/1m 有 bar 的已收盘交易日若缺 day，报新问题 `day_coverage`（L7/NO_SOURCE 跳过；today 仍由收盘覆盖检查负责）。
  `verify_data.py --cross` 失败（含单品种 day 缺口）仍使维护返回 FAIL（不假绿），但**不再
  阻断换月检测**（roll_map 刷新与 roll_canonical 重建均成功时继续 `roll_detect`）；映射刷新或 canonical 重建失败仍
  fail-closed 不判定；roll_detect 异常只记日志/写 P1，不影响核心维护返回
- **收盘后短窗口末根补拉**（maintenance 进程内，与 16:30 共用调度循环，不新增容器）：收盘时点
  `11:30/15:00/15:15/23:00/01:00/02:30` 后 **+30s 首次**执行 `finalize_last_bar.py`；失败/仍有
  缺失按 **+2/5/10/20/30 分钟**重试，成功或无目标（CLI 退出 0）即结束本轮，窗口结束
  （收盘 +30 分钟或下一收盘首枪前）停止；15:00 窗口让位 15:15 CFFEX 收盘。无状态、不写
  Redis pending/退避/deadline；进程重启后从下一个收盘时点重新调度（不追当前窗口）。16:30 全量
  维护内的 `finalize` 作为兜底保留。不覆盖已有 `tq/ctp/tdx`，零成交量接受，`contract` 必须来自
  `MainContractMap` 的具体月份合约（KQ.m/L8/888 拒绝）。**调度前必须做交易日判定**
  （`close_retry_anchor`/`is_close_retry_trading_day`，与 finalize 的 session anchor 同口径）：
  `11:30/15:00/15:15/23:00` 要求当天 `is_trading_day`；`01:00/02:30` 的 anchor 是前一自然日
  （周五夜盘 → 周六 02:30 有效；周日/节后凌晨无夜盘跳过）。非交易日或日历不可用时记
  `close_retry=SKIP（...）` 并 `continue`，**不 sleep 到窗口、不建 TQ、不执行补拉**（2026-12-12/13
  周末日志曾出现 `close_retry=OK` 空跑，修复即此门禁）。
- lifecycle 清理的是 `data/bars/min1`（保留 7 天），**不清理 `1m` 主历史**；`lifecycle.py` 模块 docstring
  与 argparse 描述已同步为“min1 聚合层短期保留、1m 主历史不清理”，以 `--interval min1` 的实际调用为准（K-05/F-21）
- tq_stream 启动配置：默认 **全部注册品种（当前 86）× 只订阅 1m**（`TQ_SYMBOLS` 可覆盖；`--intervals` 只接受 1m）。
  **3m/5m/15m/30m/60m/4h/day 全部由 1m 本地 session 聚合**（`bar_aggregation.MultiIntervalAggregator`：按交易时段/午休/夜盘/收盘边界判桶，day 按交易日归属、夜盘归下一交易日；final 落 Parquet、forming 只发布；tick 兜底末根标 `provisional=true, source=tick` 只发 Redis 不落盘）。
  **day 缺首根（2026-11-17）**：启动晚于夜盘 21:00/日盘首根或数据缺口时，盘中仍发布 `partial=true, final=false` 的 day forming——**只展示、不落盘、不驱动策略**（`Bar.partial` 经总线/SDK 透传，`BarAccumulator`/`StrategyRuntime`/落盘队列均过滤）；首根完整且到收盘或 backfill 后才有 day final。REST `/api/market/bars?interval=day` 的 forming 同口径（缺首根 `partial=true, final=false`，官方 day 行始终优先；历史行/其他周期 `partial=false`）。
  **启动 day seed**：tq_stream 启动时先用本地 1m Parquet 的当前交易日完整窗口（`load_bars_range` 按 ts 下推 `[day_window_start, min(day_window_end, now))`）打底，再与 TQ 200 根 1m 合并——同 ts 以 TQ 最新值覆盖、保留本地独有的窗口首根，避免日盘重启时 day `open/high/volume` 失真；交易日历不可用/无本地窗口则跳过 seed，day 按 partial 展示而不是伪装完整。
  不再有 86×4=344 个多周期订阅与 TQ 限流；盘中重启可补 1m 缺口上限 `data_length=200`，超窗须 backfill。`ATS_PERSIST_BARS` 控制全周期落盘（兼容旧名 `ATS_PERSIST_MIN1`）

- **派生历史物化修复（repair_worker，2026-12-14 永久口径）**：`repair_worker` 只修复磁盘派生历史文件（3m/5m/15m/30m/60m/4h），**不监控也不修复实时行情**；实时 1m/派生由 tq_stream 本地聚合和总线负责，`repair_worker` 不发现 TQ 断线/当前 bar 不跳。先对全部 dirty symbol 做**受影响桶**只读校验（1m entry 展开全部派生周期，派生 entry 只查该周期；含非最后桶、1m 完整性、OHLCV、派生来源），一致则 compare-delete 清 dirty、不 build；不一致/校验异常/未定稿 fail-closed 保留，交易窗口内等待，窗口外 build。清 dirty 只允许在“校验一致”或“build + 最后桶一致性检查通过”后按 entry 快照 compare-delete；`source=tick/legacy/缺失`、未知品种/无 session、`clear` 返回 0/None 均不得清。日志正常路径只 DEBUG；只有 `history_materialization=NEEDS_REBUILD/CHECK_FAILED/FAILED` 才 WARNING，真实重建成功 `history_materialization=REBUILT` 打 INFO（仅 `repaired_set` 非空），禁止每分钟 `dirty=`/`deferred=` 心跳。tq_stream 的 TQ final 同 ts 到达时同时清除 `tick_insufficient`/`tick_no_trade`/`tick_no_contract` 的 1m data_gap 标记（只清匹配 symbol+ts，无关标记保留）。**不要为实时行情健康另起服务**；如后续需要监控，做在现有进程/只读诊断接口，不新增容器。
- **策略启动历史新鲜度门禁（`_assert_live_history_fresh`，2026-12-14 永久口径）**：策略启动预热前校验 live symbols 在 evaluation∪execution 派生周期上的 dirty 一致性；严格读 dirty（Redis 读/解析/超时均 fail-closed，不当作无 dirty）；只校验 live symbols 与 evaluation∪execution 的派生周期，1m dirty 只展开这些周期、不展开无关 4h；一致允许启动，不一致/校验异常抛 `HistoryStaleError` → 实例 `RECOVERING` 退避重试，不加载历史、不进入 `RUNNING`、不清 dirty；不新增服务，`repair_worker` 默认行为不变（`entries_consistency_issues` 不传 `allowed_intervals` 仍校验全周期；传入时拒绝 `str`，误传抛 `TypeError` 防拆字符 fail-open）。
- 行情分源（F-80，已提交 `4dfdb60`；2026-11-17 增补）：`md:last:{symbol}` 语义为 **TQ-only**；CTP 只写账号级
  `md:ctp:last:{account_id}:{contract}`，**CTP 源不发布 canonical `md.bar`**（bar 唯一 canonical 写者仍是 tq_stream；2026-11-22 起 CTP 另发布源频道 `md.bar.ctp.{symbol}`，canonical 由 tq_stream 仲裁发布，避免 CTP tick 聚合覆盖 TQ final）；读端统一 `QuoteSnapshotReader`，LIVE 无 CTP 即
  `quote_unavailable` fail-closed，禁止 TQ/日线/旧价替代。**快照 TTL 14 天**；收盘后最后一份同源快照质量 `closed`（`available=true`/`executable=false`，保留 last/pre_settlement/change），`stale` 只用于盘中异常。账号级 **CTP 服务窗口**来自
  `trade_accounts.ctp_session_profile`（`STANDARD`/`DAY_ONLY`/`SIMNOW_7X24` 三档），**同时门控行情与交易连接**：
  `STANDARD` 工作日日盘 08:55–15:16 + 夜盘 20:55–次日 02:35；`DAY_ONLY` 仅工作日 08:55–15:16（无夜盘）；
  `SIMNOW_7X24` 每天 16:00–次日 09:00；**三档窗口外 trade 均不启动/不重连并 INFO 下次开启**
  （`STANDARD` 亦受窗口约束，不再“交易常连”）；**不按账号名/前置/env 猜测**。CTP 动态订阅来源含持仓/策略/保护单/未完成委托/**MANUAL_VIEW**（手动查看默认 TTL 60s、前端 30s 续租；`POST /api/market/ctp/manual-view`）；**无固定 `rb2701` bootstrap**，`MD_CTP_BOOTSTRAP_CONTRACTS` 仅可选冷启动基线
- **CTP bar 源频道与选源（F-80 扩展，2026-11-22，永久口径）**：`md_gateway` 每账号 tick→1m/派生周期（`ctp_bar_aggregation.py`）发布 `md.bar.ctp.{symbol}` + MD 健康键，**不写 canonical/Parquet**；`tq_stream` 发 `md.bar.tq.{symbol}` 并由 `bar_canonical_arbiter.py` 仲裁 canonical（宽限内真实 CTP final > TQ > TDX，只补缺不覆盖，`source` 列，单 bar 单源不拼接，partial/provisional 不落盘）；LIVE 策略经 `strategy_live_bar_source.py` 只读本账号 CTP 源 bar，无 CTP final 时 TQ final 回退并落 `strategy_order_intents.bar_source=tq_fallback`，无可用 bar 该 `(symbol,timeframe)` 暂停新 OPEN（SIM 仍只 TQ）；保护单 MD/TD 健康独立，TD 不健康 CRITICAL 不报单，MD 不健康且 TQ 同合约新鲜 ≤5s 时仅 **reduce-only**，触发来源落 `protective_orders.trigger_quote_source/ts`。普通开仓/系统平仓仍只认 CTP。SimNow 仿真 bar `canonical_eligible=false` 不入正式历史；**不做交易资格表**。**CTP 末根由本地 `CtpMinuteAggregator.flush_due` 在段末闭合**（无 TQ/CTP finalizer），断线/重启 `reset()` 丢弃未闭合桶、零 tick 不产 final，均为 gap；CTP 历史缺口由 TQ/ExHq backfill 回补，不作为 CTP 实时 final。细节见 `system-trading.md`「CTP bar / 策略选源 / 保护单回退」、`system-trading.md`；真实 T3 待办 `backlog.md §1.4.1`
- 列表批量行情（2026-11-18，已提交 `75e73a1`）：`tq_stream` 新增单频道 **`md.quotes.batch`**（`_batch_payload`/`QuoteBatchPublisher`）——每 `QUOTE_BATCH_INTERVAL_SECONDS=0.4`（注释口径 200–500ms）汇总全部注册品种一条消息，**内容与上次相同不重发**（收盘/休市/心跳不刷屏），启动 `force=True` 只发一次初值且仍去重；`wait_update(deadline=…)` 取 `min(loop_seconds, 0.4)`，但 1m 聚合/落盘慢路径仍按 1s/5s 节拍，避免 0.4s 唤醒放大 86 品种 pandas 解析。payload 每项为 tick 全字段 + `change/change_pct`（同源 `pre_settlement`）+ `quality/available/executable/live`；**TQ 永不 executable**。质量：**非交易时段（含午休/收盘后）`closed`**、盘中 60s 内 `display_only`、超 60s `stale`、无 last `unavailable`；订阅失败品种输出 `unavailable` 占位保集合稳定。`trading/router/stream.py` 用**精确白名单** `_ALLOWED_MARKET_CHANNELS` 放行（`md.quotes.batch.evil` 等 400 `CHANNEL_NOT_ALLOWED`），不是前缀匹配。

### 最近行情 TDX/TQ 混源、TQ 回补与历史换月/标签修复（2026-12-25，含第 2 轮）

**实证根因（不是单纯“免费 TQ 质量差”）**：
1. `fetch_exhq.merge_save` 旧逻辑 `drop_duplicates(keep="last")`、`import_tdx.merge_fill_only`
   旧逻辑 `keep="first"` 都会让新 TDX 行覆盖同 ts 的已有 TQ 行；TQ 实时落盘
   `append_canonical_bars` 只有 `overwrite_sources={tick}`，`skip_existing` 会跳过已有
   `tdx/legacy`。谁后写谁赢 → 最近 1m/5m/30m 出现按 session/交易日交替
   `source=tq,series=<真实合约>` 与 `source=tdx/legacy,series=*l8`。
2. TQ 免费源确实存在网络断开/迟到 final（如 12-24 17:29–17:45），但恢复链有缺口：
   tq_stream 对迟到 final 只写 gap/dirty 不落盘；backfill 只看目标日是否覆盖到 14:55，
   看不到中间分钟缺口；repair_worker 只重建派生、不写 1m；`source=tick` 暂行行若等不到
   TQ final 就永久残留，形成 `REBUILT → NEEDS_REBUILD` 循环。
3. 2024-10-25～2025-12-31 研究段并非纯真实合约段：5m 中 `series=*l8` 97.5%、
   `legacy` 97.5%，`contract` 被 TQ 映射重写导致大量 `contract != series`；按
   “真实合约段”直接跑 raw5m 会把 TDX L8 的合约切换误读为逐日真实换月。后续口径：
   `series`=实际价格来源（`*l8` 或 legacy 具体合约），`contract`=当日 TDX 日线指纹
   确认的底层合约（与 day 列/换月事件一致）。

**代码修复（来源优先级 ctp > tq > tdx > legacy）**：
- `parquet_store`：新增 `BAR_TQ_OVERWRITE={tick,tdx,legacy}`、`BAR_IMPORT_PROTECTED={tq,ctp}`、
  `is_import_protected_source`；`append_bars(overwrite_sources=...)` 允许 `legacy`。
- `bar_persist.append_canonical_bars`：TQ 定稿可覆盖同 ts 的 tick/tdx/legacy，不覆盖 ctp；
  覆盖触发 `on_overwrote` → derived dirty。`finalize_last_bar` 的 TQ final 同样覆盖
  tick/tdx/legacy。
- `fetch_exhq.merge_save` / `import_tdx.merge_fill_only`：新 TDX 行只补缺失或覆盖
  legacy/tdx/tick，**绝不覆盖已有 tq/ctp 行**。
- 新增 `backend/scripts/data/repair_tq_recent.py`：TQ `KQ.m` 1m 最近 10000 根 +
  `main_contract_history` 映射具体合约；删除窗口内（trading_day ≥ `--start-day`）所有旧行
  （tq/tdx/legacy/tick），写纯 TQ 1m；保留 fresh 最新 ts 之后的既有行防止覆盖修复期间实时
  新 bar；每品种使用当前时刻取数；随后以首根 TQ 时间为 `replace_start` 调
  `build_intervals.build_symbol` 重建 3m/5m/15m/30m/60m/4h；写前备份/输出 manifest。
  * `--only-non-tq`：先扫描本地最近窗口 1m，仅对仍含 tick/tdx/legacy/缺 source 的品种
    拉 TQ；纯 TQ 时不连 TQ 直接退出（maintenance 低成本自动调用）。
- maintenance 接入（2026-12-25）：`maintenance.py` 在 finalize 之后、全量 build 之前调用
  `run_tq_recent_repair`（`--only-non-tq --start-day <previous_trading_day(day)>`）；
  由 `ATS_TQ_RECENT_REPAIR=1` 开启（compose 的 maintenance 服务已配置；默认关闭，旧测试
  零额外命令）。失败只 WARNING 不阻断 build（本地现有数据保留，下次维护重试）；已重建
  maintenance 容器确认 env 与代码生效，手动 `--only-non-tq` 在当前纯 TQ 数据上零拉取跳过。
- 新增 `backend/scripts/data/repair_tdx_history.py`：
  * `--events`：把 TDX L8 日线指纹候选事件写到 `roll_events_validated.json`（仅替换候选
    品种在指定交易日窗口内的事件，其余保留；写前备份并用 `RollBook.load_default` 复验）；
    validation 区分 `ok_tdx_l8_1m_first_bar`（首根 series=*l8 且 open=新合约 TQ open）、
    `ok_tdx_contract_1m_first_bar`（首根 series=新具体合约且 open 匹配）、`ok_tdx_daily_only`。
  * `--first-bars`：按日线 high/low 清洗各周期每日首根极值：1m 越界 high/low 改为
    `max(open,close)`/`min(open,close)`；派生首桶用清洗后的 1m 首桶重聚合；open/close
    本身在日线范围外的日不猜、列入 `skipped_unrepairable`。
  * `--labels --inference`：按 TDX 推断的逐交易日底层合约校正 bars 的 `contract` 列；
    `series` 保持实际价格来源；推断缺失日仅当 day.contract 为具体月份合约时回填
    （SH 2025-08-20/21 回填 sh601）；不猜、不改 OHLCV/source。
  全部默认 dry-run、`--apply` 才写；备份 + `audit.json`。

**2026-12-25 已执行（生产数据；备份在 `backend/data/backups/`）**：
- 最近 TQ 窗口：`repair_tq_recent.py --start-day 2026-12-10` 对 81 个有行情品种执行（跳过 5 个
  NO_SOURCE）；修复脚本在夜盘运行中发现并修复了“固定启动 now 会丢失 fresh 边界后新 bar”的
  问题（改为每品种当前 now + 保留 fresh 最大 ts 之后既有行），随后全量复跑至收敛。复核：
  86 个有数据品种最近窗口 1m `bad_src=0`、`series/contract mismatch=0`、**1m 分钟缺口=0**；
  修复后 repair_worker 不再持续报 `NEEDS_REBUILD`（最后一批告警 01:24:14；02:31 ag/au/sc
  收盘后已自动清 dirty，dirty_symbols=[]、1m/30m/60m/4h 全 tq）。maintenance 自动回补已通过
  compose env 开启；`--only-non-tq` 扫描无残留时零 TQ 连接。
- 旧段（2022-12-05～2024-10-24）：替换 390 条旧事件，写入 398 条 TDX 事件
  （`ok_tdx_l8_1m_first_bar` 339、`ok_tdx_daily_only` 59、`tdx_extra` 8）；首根清洗 20 个
  default 品种 74 个交易日 1m 首根 + 444 个派生首根；旧段另有 12 个不可安全修复日跳过。
- 真实段（2024-10-25～2025-12-31）：补齐 TQ 具体合约日线至 731 个合约（含真实段 335 个活跃
  合约全量重拉），TDX L8 日线指纹推断得到 276 个换月；写入 276 条 TDX 事件
  （208 条 `ok_tdx_contract_1m_first_bar`、68 条 `ok_tdx_l8_1m_first_bar`、5 条 extra：
  SF 2025-11-14→17 两日回切、si 2025-05-20→21 两日回切、ag 2025-03-19 直接
  ag2504→ag2506；TQ 两步 ag2504→ag2505→ag2506 中 2 条事件被 TDX 实际底层覆盖）；
  替换 273 条旧 TQ 事件（含 2024-10-24 夜盘边界）。事件文件最终 86 symbols/2678 条，
  `RollBook` 可解析、无重复 ts。
- 真实段首根清洗：3 个品种（lc/ps/si）42 个交易日 1m 首根 + 252 个派生首根；5 个不可安全
  修复日跳过（RS 4、bb 1）。
- 全历史非 default 旧段补清洗：14 个品种 81 个交易日 1m 首根 + 480 个派生首根；合并后首根
  清洗累计 1m 首根 197 日、派生首根 1176 个、**48 个不可安全修复日跳过保留原值**；最终
  `--first-bars` dry-run 为 0 变更/48 skipped（幂等）。
- 标签校正：对 default40 在 2022-12-05～2025-12-31 把 `contract` 改为 TDX 日线推断底层
  合约（`series` 不动）；首轮 8,273,111 行/260 文件（1m 4,970,861、3m 1,657,777、5m 994,705、
  15m 331,576、30m 173,240、60m 101,661、4h 43,291），SH 缺失推断 2 日回填再改 1,148 行/
  7 文件；5m 复核 1,772,411 行中与推断不一致 0 行（SH 138 行由 day.contract 回填 sh601）。
  2026 TQ 段未改动（rb/jm/CF 复核 source 全 tq、series==contract）。
- 换月对齐复核：真实段 default40 的 5m `contract` 切换 276 个，与 276 条 TDX 验证事件
  时间/old/new **276/276 完全一致**（此前按 TQ 映射会错位/漏换）；旧段 5m 切换 338/340
  与验证事件一致，2 个边界差异（al 2023-08-25 23:05 首根、ss 2023-08-22 21:00）源于
  旧 5m 在该处缺段/起点不同，raw5m 协议按实际 5m 首根取时属预期，已记录不伪造。
- 备份/审计：`backups/tdx-history-20261225-010847`（旧事件+首根）、`-022225`（真实段
  事件+首根）、`-022313`（首轮标签）、`-022913`（SH 回填）、`-023134`（旧非 default 首根）；
  `backups/tq-repair-20261225-004526/004609/011346`（含 manifest.json）。

**验收/测试**：
- `pytest tests/processes/test_bar_persist.py tests/processes/test_fetch_exhq_script.py
  tests/scripts/test_import_tdx.py tests/infrastructure/test_parquet_store_tick.py
  tests/scripts/test_repair_tq_recent.py tests/scripts/test_repair_tdx_history.py -q`
- 复核脚本（m0）：`verify_full_repair.py`（事件/RollBook/raw5m/样例标签）、
  `verify_full_repair2.py`（旧段 raw5m 与 5m 标签全量校验）、`audit_recent_gaps.py`
  （最近 TQ 窗口来源/缺口）、`repair_tdx_history ... --first-bars`（0 变更/48 skipped）。
- 注意：`2026-12-25` 为当前日期；2026 数据未用于策略绩效/OOS，只用于行情链路审计。

**已知数据边界（B-024 EXEMPT；策略重验见 `docs/research/strategy-revalidation-post-repair-2026-12-25.md`）**：
- 48 个不可安全自动修复的第一根日（open/close 在日线范围外，含 RS/bb 等日线 high=low 异常）
  保留原值；B-024 已记 backlog **EXEMPT（数据源不可得）**，不按 DONE 移出、不写入
  `verify_data` 例外配置（该配置只匹配 verify_data 精确问题；default40 已通过）。default40 内 12 日
  （al3/ao1/br1/eg1/sn1/ss3/zn2）需权威分钟/日线或人工核验；非 default40 36 日
  （pb22/RS9/sc2/IF1/IH1/bb1）不在研究池。2 个旧段 raw5m 首根边界同上。
- **2026-12-25 ec 主连换月根因与修复**：TQ KQ.m 主连 12-25 由 `ec2701` 切至 `ec2703`
  （真实换月价差：旧主昨收 3769.5、新主开盘 2485.0；`ec2701` 当日仍独立交易约 3765.5，
  `ec2703` 前收 2422.5）。`tq_stream` 长连接里 `KQ.m quote.underlying_symbol` 换月后仍滞留在
  初始 `ec2701`，导致 12-25 的 1m/派生、`md:last.contract` 错标 `ec2701`（价格本身是 KQ.m/ec2703
  连续价，非价格错误）。修复：`tq_stream` 启动/每 60s 用 `api.query_symbol_info` 刷新
  `KQ.m → 当前具体合约` 缓存，`_contract_for`/`md:last`/`md.quotes.batch` 使用刷新值；
  `main_contract_history` 已刷新（12-25 ec2703），补建并验证 roll 事件 ec2701→ec2703
  （old=3810/new=2485）；12-25 ec 1m～day 标签重标为 ec2703，`md:last:ec.contract=INE.ec2703`；
  `verify_data` 改为换月感知：相邻 bar `contract` 变化且 bar 交易日为已验证换月事件日/次一交易日
  时该跳变不计为可疑（不再依赖逐条豁免）；ec 12-25 由规则跳过，仅保留同合约/旧 L8 的 3 处
  精确豁免（`ec match 3 处`）；CJ/SA/lh/si 及 jd 2025-06-11 旧豁免删除，jd 2024-04-11 旧 L8
  同标签跳空保留 1 处；`data_quality_exceptions.json` 13→9 条。
  重启期间 `_seed_symbol` 曾为空 5m 桶写 `KQ.m@...` 连续标签（本次 81 品种，多数被实时 final
  覆盖，余 36 行已按 mapping 重标具体合约并备份 `seed-label-repair-20261225-150930`）；已修复：
  `_concretize_seed_contracts` 对当日 seed 新桶使用刷新后的具体合约、历史桶保留 KQ.m 标签，
  补单测覆盖（B-027 关闭移出）。
- `verify_data --cross`（2026-12-25 15:00 后，换月感知规则）：default40 400 组合问题 0、exit 0；
  全量 850 组合 9 问题全部命中已知豁免（5 条历史 OHLC + RS/bb 源缺失 2 条 + ec/jd 旧 L8 同合约
  跳变 4 条）、新问题 0、exit 0。已知换月边界由规则识别，不再养豁免条目；豁免仅保留数据缺失/
  旧 L8 标签/真实极端等同合约不可自动判定项。
- 修复后策略已重验（2026-12-25）：Box 主窗口/全修复窗口/随机对照通过，为下一轮独立验证候选；
  S-02-causal 主窗口过但全修复窗口 FAIL 不晋级；WM 基线 DD 不达标；全部 in-sample、非 OOS，2026 封存。
- 自动回补为维护时点（16:30 + 收盘短窗口 finalize）兜底，不是盘中逐秒修复；TQ 免费源盘中
  断线期间页面可能短暂显示 gap/陈旧 bar，收盘后由 finalize/maintenance 收敛。

## CTP / 交易（踩坑定论）

- PyPI 包 `openctp-ctp`（模块 `openctp_ctp`）；import 需 locale，已二进制 patch（`backend/scripts/ctp_probe/patch_gbk.sh`）；升级 openctp 必须重验 patch
- **Python 必须 3.12**：3.13 下 SWIG `CreateFtdcTraderApi` 30–50% 概率 -11（2026-11-01 定位，勿再怀疑 WSL2/账号/前置）
- SimNow 前置：仿真 `182.254.243.31:30011/30001`，7x24 `40011/40001`；7x24 前置只在 16:00–次日 09:00 服务，4097 多为此因
- SimNow 7x24 = 回放行情 + 模拟撮合；仿真前置 = 实时行情。两套持仓/委托账本独立，不能当同一份；切换后先查柜台
- SimNow AuthCode 必须填 `0000000000000000`
- OpenCTP TTS：仅测试用途，不生产化；需换 TTS 版 .so（`tts_6.7.11.zip` 替换 `openctp_ctp.libs/libthost*_se-*.so`，必须保持 hashed 文件名）；TTS 平仓需补 `ExchangeID`；平仓 1009 未闭环
- TTS 1009 实测（2026-11-07，7x24 账号 20998）：SHFE 只有今仓（Yd=0/Today=1/Frozen=0）时，`CombOffsetFlag='1'` 平多/平空都 1009；改 `'3'` 两个方向都成交。1009 仅在 `OnRspOrderInsert`，ErrorMsg 为空。结论：今仓必须平今，TTS 不做今昨自动转换；系统 `split_close_plans`/manual/protective/signal_pipeline 已拆 `CLOSE_TODAY`，不要再把 1009 当 ExchangeID 或方向缺陷
- TTS test-only 资产（2026-11-07）：镜像 `devcontainer-app:tts-test`、容器 `openctp-test`、宿主库 `/tmp/opencode/tts_6.7.11/`、构建/entrypoint 证据 `/tmp/opencode/tts-test/`；不连生产 DB/Redis，凭证未配置
- MARKET 单语义必须落为 LIMIT 追价（SHFE/SimNow 不支持市价）；OrderRef 用会话内递增数字；OnRtnOrder 状态 3/5 是过渡回报不能直接置 CANCELLED；持仓查询字段是 `PosiDirection`
- 成交时间：CTP TradeTime 是北京时间，FillWriter 已按 Asia/Shanghai→UTC，勿直接贴 UTC
- 手动单幂等键每次请求生成 UUID（旧实现同合约/方向/开平会撞键丢单）
- **账号连接测试的 td worker 必须拿到独立查询响应队列 `query_q`**：`AccountService._probe_once` spawn 时缺第 7 个参数会让 worker 立即以“td worker 缺少查询响应队列 query_q”退出，前端只看到“worker 提前退出”；不要误判成凭证/柜台/交易时段故障。新增/修改探针起 worker 的调用必须同时核对签名与队列生命周期，并用定向测试锁定“td 探针传入独立 query_q、仅 READY 才成功”。

## M4-F 沙箱守则（后续开发必读）

1. 沙箱 worker 禁止引入 pandas/numpy/akshare 等重依赖（worker RSS 约 20MB 基线）
2. worker 只做策略计算；DB/Redis/CTP/文件 IO 留父进程；勿把凭证/socket 传进 bwrap
3. 默认内存上限 512MB；新功能先测 RSS 再调；**CODE 回测沙箱例外为 3072MB**（`backtest_service.py`/`scan.py`；配合 `Bar(slots=True)`，30 品种全年 5m 单次/8 品种全年 1m 已跑通，30 品种 1m 单次仍超限）
4. 单实例崩溃退避 4/8/16/30s，防重启风暴
5. 云端 VM/Docker 需支持 `SYS_ADMIN + seccomp=unconfined`；勿用 privileged
6. 用户策略回测必须走 `run_sandboxed_strategy_job`，勿绕过沙箱
7. 交易账号每激活账号一个 CTP 会话；禁止同账号重复连接
8. 增加事件持久化频率前先评估写放大

## 子系统地图（现状与关键机制，扩展前必读对应小节）

### 策略 SDK 与实例
- `futures_trading.strategy_sdk.Strategy + Context`：用户代码只允许标准库 + SDK 导入
- 实例 = 策略版本 + 订阅（symbol@interval）+ 环境 + 资金切片；**B8-E 起只允许 IR/CODE**；
  LEGACY/NULL 历史行只读（不可创建实例/启动/重跑回测）
- **新用户默认策略 = seed 的普通 CODE 用户策略**：内部 seed 常量只在用户创建时生成一份普通
  `kind=CODE` 策略（`source=custom_code`、`changelog=初始版本`），与自定义策略同形，可编辑/删除/回测/运行；
  无模板 API/`template_key`/`source_template_key`/默认 tag/单副本 409。`seed_default_strategy` 以
  `web_users.default_strategy_seeded_at` 保证每用户只 seed 一次，策略被移除后不 lazy 重建（INV-B7-S05）
- **回测/扫描必须显式 `strategy_id`**：不再回退所谓默认策略；缺失 422 `STRATEGY_REQUIRED`（`router/backtest.py::_requested_strategy`）；
  前端只负责默认选中用户策略列表第一条
- **新建回测/扫描未显式指定版本时统一取策略 `current_version`**（`router/backtest.py::_requested_version`），
  不按请求参数或历史版本回退
- `strategy_core --from-db` 是 supervisor：只加载 IR/CODE live 实例（`strategy_live_service`），
  预热历史后订阅 md.bar（**bar 唯一 canonical 写者仍是 tq_stream**；CTP 不发 canonical bar，2026-11-22 起只发源频道 `md.bar.ctp.{symbol}`，S3）。须忽略
  `provisional=true` 的 tick 兜底末根并等 TQ final；崩溃恢复只允许保护性平仓，
  事故写 strategy_logs + audit_log。live 只走 `_run_live_instance` 路径，其它 `runtime_kind`
  不进入 live 启动
- API：`/api/strategies`（代码/版本/实例/start/stop/logs/validate）

### 策略 SDK 与 CODE 沙箱（B8-C3，2026-11-17）

- **策略 SDK 边界**：`strategy_sdk.py` 只允许标准库根模块 + `futures_trading.strategy_sdk`
  （`ALLOWED_IMPORT_ROOTS`；numpy/pandas 需平台显式加白名单）。CODE 上下文
  `CodeContext` 只暴露只读视图 `bars/indicator/position/positions/orders/state`
  （返回 frozen dataclass/tuple/MappingProxy）与声明式动作
  `open/close/cancel/update_protective/set_phase/set_reason/log/save_state`，不持有可写 runtime。
  保存时 `validate_strategy_code(source)` 只做 AST 静态校验（不执行用户代码）：
  禁止 `_` 开头属性、`FORBIDDEN_CALLS`（`getattr/setattr/delattr/eval/exec/compile/open/
  __import__/globals/locals/vars/breakpoint/input` 等动态/文件入口）与 `ctx.buy/sell`。
  **敏感名门禁**（`SENSITIVE_NAME_REFS`）额外拒绝 `__class__/__bases__/__mro__/__subclasses__/
  __dict__/__closure__/__globals__/__code__/__builtins__` 与 `object/type/super` 等反射入口——
  无论作为调用目标、赋值来源、别名还是参数名，出现即拒绝（防 `f = getattr; f(ctx, "_runtime")`）；
  对 `.format/.format_map` 的调用同样拒绝（`"{0.__class__}".format(ctx)` 可绕过属性访问）。
  命中私有/动态访问 → 422 `SDK_PRIVATE_ACCESS`（`path=/source_code`），`buy/sell`/lots 违规
  为 422 `CODE_INVALID`；`create_strategy` 与 `add_version` 共用 `_prepare_contract` 同一门禁，
  **写库前拒绝**（策略/版本都不落库）。
- **`ctx.open` 契约（lots/保护价）**：`lots` 只接受 `"risk"` 或正整数（其它值保存 422，
  运行时 `_check_lots_value` 同样拒绝，不静默按 1 手）；`lots="risk"`（含不写 lots 的默认）
  **必须同时提供 `stop_loss`**，否则无法计算风险手数，保存即 422，固定手数必须显式 `lots=N`。
  `stop_loss/take_profit` 是**绝对价格**（不是 ATR/ticks 相对量），可为 `None` 表示不带保护单。
- **策略侧更新已有保护单（R-08，批次 4，2026-12-05，永久口径）**：策略 SDK
  `ctx.update_protective(symbol, kind, *, trigger_price=None, quantity=None, reason="")` 只记录
  `IntentAction(action="PROTECTIVE_UPDATE")`，由父进程执行。父进程用 `self.spec.instance_id` +
  `self.spec.account_id`（`account_id` 空 → fail-closed `NO_ACCOUNT`）调专用
  `update_strategy_protective_order`：只更新**本实例创建且仍 ARMED** 的保护单触发价/数量；
  定位键 `(instance_id, account_id, ownership.contract, symbol, kind)` 必须唯一（0 张 → `NOT_FOUND`
  不泄露他人单、>1 张 → `AMBIGUOUS`，都不自动选）；数量强制 `≤ protective_parent_remaining`
  （无法可信计算时只允许价格更新）；tick 对齐/持仓存在/相对均价边界与人工 C08 同口径；
  `trailing_mode!=NONE` → 409 `TRAILING_LEGACY_READONLY`；**不同步 CTP**（本地条件单，下一轮
  `list_armed_protective_orders` 读取新价生效，不写 outbox）。成功写
  `audit_log(action="protective.update", actor=instance_id(writer 列上限 64), detail.source="strategy", before/after)`，
  审计与更新**同事务**；拒绝写 `RiskEvent(rule="PROTECTIVE_STRATEGY_UPDATE", HIGH；身份不一致 CRITICAL，
  同原因 60s 节流)` + `INTENT_REJECTED`，**策略 bar 不中断**；同值幂等返回 `changed=false`、无副作用。
  **禁止 `update_protective_order`/`update_oco_group` 的 `allow_strategy_managed` 布尔旁路**（无隐藏放行开关）；
  人工 API `PATCH /{id}`、`PATCH /oco/{group}` 对 `instance_id` 非空仍 409 `PROTECTIVE_STRATEGY_MANAGED`。
  策略只更新**单腿**，不改兄弟腿、不改 `oco_group`；人工 OCO 成组仍只走 `PATCH /oco/{group}`。
- **周期标签口径（`ctx.interval`/`Bar.interval`，2026-12-05，永久口径）**：返回 STRATEGY_PLAN/Parquet
  标准标签 `1m/3m/5m/15m/30m/60m/4h/day`——**60 分钟必须返回 `60m`，不得返回 `1h` 别名**
  （`_interval_name`）。策略常写 `ctx.bars(symbol, ctx.interval)`/`history(symbol, ctx.interval)`，
  返回 `1h` 会触发「周期 '1h' 不在评估周期内」（默认策略 dry-run 曾因此保存失败）。扫描/报告周期 meta 同口径。
- **dry-run 样例口径（2026-12-31）**：唯一实现 `trading/application/strategy/dry_run/dry_run_samples.py`；`default`：static 取 PLAN 前 2 品种、auto 固定合成 `rb/i/TA`（3 个 active，不走真实名单/DB），×（2 评估 + execution）× 24 根；`minimal`=1 品种 × execution × 1 根；`final=True`、`contract=<symbol>2601`，固定起始 `2026-01-05 09:00`。**基准价按目标名义约 100 万反推** `floor(1_000_000 / multiplier / tick) * tick`，并按 tick 向下对齐；OHLC 以基准价为原点按 tick 步长缩放：`open=base+2*index*tick`、`high/low=open±10*tick`、`close=open+3*tick`。不读 Parquet/Redis/CTP/网络；`get_instrument` 缺失或乘数/价位非法抛 `DryRunSampleError`（`DRY_RUN_SAMPLE_UNAVAILABLE`），不得用真实行情或默认价兜底；回归 `tests/application/test_dry_run_sample_prices.py`（r1b）。
- **保护价全链路**：`IntentAction.stop_loss/take_profit` → `strategy_order_intents`
  的 `stop_loss_price/take_profit_price` 列（迁移 `c3f4a5b6c7d8`，`Numeric(20,8)`，Downgrade 时
  存在非 NULL 行 fail-closed，F-108）→ 父进程 `build_order_payload` 写入 `OrderCommand` →
  trade_gateway → 成交后 FillWriter 建 OCO 保护单。**任何一段都不得静默丢弃保护价**；
  IR 的 ATR/TICKS/PERCENT 相对 stop 不写这两列（由 IR runtime 自行折算）。
- **CODE bwrap 沙箱**：每 CODE 实例一个 `processes/live_sandbox_worker.py`（JSONL 协议
  init/bar/stop → ready/result/error；`SandboxProcess.request` 单消费者发送并等待响应）；
  `build_sandbox_command(worker_module=..., data_dir=None)` 与 `SandboxProcess(...)` 的
  `worker_module` **必须显式传入**（live CODE=`live_sandbox_worker`，回测/扫描=`backtest_sandbox_worker`），
  不设默认 worker。argv 固定：`--die-with-parent/--unshare-all/--unshare-net/--clearenv`、
  `/usr` + 源码只读挂载、`/tmp` tmpfs、uid/gid 1000、`--cap-drop ALL`；env 只注入 PATH/PYTHONPATH/TZ(Asia/Shanghai)/
  HOME/TMPDIR/线程数，**不传 DB/Redis/CTP 凭证、不挂 `data/`**（CODE 固定 `data_dir=None`）。
  bwrap 缺失/启动失败 → `SandboxUnavailable` fail-closed（禁止父进程执行用户代码兜底）。
  限制：512MB/64 进程/1800s CPU（`SandboxLimits`）、单事件 15s
  （`LIVE_CODE_EVENT_TIMEOUT_SECONDS`）、启动 20s；超时/崩溃终止 worker 由 supervisor 重建。
- **报单发布边界**：worker 只回传 `actions`（声明意图），**没有也不得拥有发布
  `trade.order` 的通道**；父进程 `strategy_core._consume_live_bars` 统一 ownership/风控/
  执行窗口 → 先 `_flush_live` 落库 → `bus.publish_order_command`。回归断言见
  `tests/processes/test_strategy_live_core.py`（worker 请求无总线字段 + 父进程发布）与
  `tests/processes/test_live_sandbox_worker.py`。
- **运行态 Redis**：`{prefix}:strategy:runtime:<instance_id>`（元数据 hash：status/
  runtime_kind/plan_source/last_event_seq/heartbeat_at/last_error/account_id/symbols 列表）、
  `...:runtime:<instance_id>:symbol:<symbol>`（每品种 payload）、`...:runtime:<instance_id>:seq`
  （最新 seq）。前两者 **TTL 90s**（`RUNTIME_STATE_TTL_SECONDS`，supervisor 每次 flush/心跳刷新）；
  `seq` 无 TTL，实例停止/删除时 `delete_runtime_state` 统一 DEL。Redis 只是当前态缓存，
  **DB 权威**；写/读失败只告警，不阻断交易（`strategy_runtime_state.py`）。
- **state API source**：`GET /api/strategies/{strategy_id}/instances/{instance_id}/state`
  顶层元数据（status/runtime_kind/plan_source/last_event_seq/heartbeat_at）永远取 DB；
  `symbols` 优先 Redis（`source=redis`），Redis miss/损坏/异常回源 DB（`source=db`），
  两种响应结构一致（单规则品种顶层带 phase/reason；多规则阶段按 rule 独立，INV-RT-06）。
- **私有访问终止**：静态校验是保存门禁，运行时是第二道防线——`CodeContext` 的
  `__getattribute__/__setattr__` 只放行 `_PUBLIC_API`（`_runtime` 为陷阱 data descriptor，
  连 `object.__getattribute__(ctx, "_runtime")` 也抛 `SdkPrivateAccessError`）；worker 捕获后
  返回 `private_access=true` → 父进程 `_stop_private_access`：实例 `STOPPED` + `strategy_logs(ERROR)` +
  `audit_log(strategy.sdk_private_access)` + `RiskEvent(SDK_PRIVATE_ACCESS, CRITICAL)` +
  `STATE_INVALID` 状态事件 + `delete_runtime_state`，**不自动重启**（防崩溃循环）。

### B8-C4 实盘同构与恢复（2026-11-17）

- **SIM/LIVE 同一条执行链**：`strategy_core` 的 `_run_live_loop` 不按环境分叉；
  `IrLiveRuntime`/`CodeLiveRuntime`、`OrderCommand`、trade_gateway 完全共用。
  环境差异只在 `strategy_live_gate`：
  - `evaluate_live_gate`（启动）：绑定账号 `effective_environment` 必须与启动快照
    一致；LIVE 要求 owner `status=active`、`live_enabled=true`、账号环境显式
    声明（UNKNOWN 拒绝）、**能力门禁 PASS**。任一不满足 → 实例 STOPPED +
    `strategy.live_rejected` 审计/风险；不降级 SIM、不回退旧运行时。
  - 能力门禁真相源 = `settings.live_execution_capability`（`LIVE_EXECUTION_CAPABILITY`）。
    **默认 `PASS`**（2026-11-24 用户决定：实盘不是安全禁用项）；显式空/其它值
    视为运维关闭，一律 `EXECUTION_CAPABILITY_UNAVAILABLE`。
  - 账号仅 retained（`is_active=false`）→ 允许启动但 `retained_only`：运行时
    `set_draining(True)`，只减仓/保护。
- **执行前门禁**（每个执行 bar）：LIVE 用 `QuoteSnapshotReader` 读本账号 CTP 快照，
  必须 `executable`；并读 `trade:reconcile:<account_id>`，缺失/`block=true`/
  损坏均视为交易链路不可用。不可用时 `runtime.set_live_blocked(...)` 取消所有
  PENDING OPEN（CLOSE 保留）、写 `DATA_GAP` 事件 + `strategy.live_feed_blocked`
  审计；恢复后写 `DATA_GAP_RECOVERED`，下一根 bar 重新评估，**旧 intent 不复活**。
  SIM 不读这两类门禁，保持受控验证路径。
- **DRAINING**：`set_draining(True)` 在状态变化时立即取消 PENDING OPEN
  （`cancel_reason=DRAINING`），CLOSE 保留；monitor 检测到状态变化立即 flush，
  不等下一根 bar。重复设置幂等。
- **重启恢复**（`strategy_live_recovery`）：
  - PENDING → `CANCELLED/RESTART_DROPPED`，不复活、不发单；
  - EXECUTING/UNKNOWN → 读关联 `orders` 投影：全部终态按累计成交量收敛为
    `EXECUTED`/`CANCELLED`/`REJECTED`；仍有活动订单/本地订单缺失/无 order_id →
    保持 `UNKNOWN`（阻止重复开平仓）并向 `trade.order.cancel` 发撤单；
  - ownership 与柜台持仓快照逐 `(contract,direction)` 比较；LIVE 快照不可用或
    数量不一致 → 保持恢复保护期（只减仓），monitor 每 30s 复核，一致后才
    `complete_recovery`；SIM 跳过柜台一致性（仍做 intent 收敛）。
  - `strategy_core._flush_live` 落库后写 Redis；monitor 每 10s 续写同一结构
    （`status` 取 DB 权威、`last_error` 取阻断原因），保证 90s TTL 在无 bar
    时段不过期；实例退出 `delete_runtime_state` 清理。
- **测试**：`tests/application/test_strategy_live_gate.py`（权限/能力/行情/对账门禁）、
  `tests/application/test_strategy_live_recovery.py`（收敛矩阵 + 真实 PG 审计）、
  `tests/application/test_strategy_live_runtime.py::TestB8C4LiveBlockAndDraining`
  （DRAINING/阻断/恢复）、`tests/processes/test_strategy_live_core.py`（LIVE/SIM
  分流与门禁注入）。均在 r1a/r1b 回归内。

### 运行时收敛：IR/CODE（2026-11-18）

- **live 只走 IR/CODE**：`strategy_core._run_instance` 仅将 `runtime_kind in {IR, CODE}`
  路由到 `_run_live_instance`；`LEGACY` 与 NULL 一律 `_reject_live_instance`
  （`LEGACY_STRATEGY_RETIRED`，实例 STOPPED + `strategy.live_rejected` + RiskEvent）。
  live 的消费/监控统一在 `_run_live_instance` 内，无其它运行时分派。
- **入口边界**：`strategy_service.save_state` 与 `get_active_instance` 兼容壳不再提供；
  沙箱构造必须显式传 `worker_module`。`StrategyRuntime` 只用于 CODE 回测
  （`backtest_sandbox_worker`），不承接 live。
- **pending 历史**：`strategy_pending_signals` 已由 B8-A 归档为
  `strategy_pending_signals_archive`（只读，不 DROP）；应用代码不得查询/双写。
  live/账号维护只写 `strategy_order_intents`。Redis 运行态只用
  `strategy:runtime:*`，停止/删除由 `delete_runtime_state` 清理。
- **回归**：`tests/processes/test_strategy_retired_b8e.py`（入口边界 + 无归档表写）、
  `tests/processes/test_strategy_core_account_binding.py`（LEGACY/NULL 拒绝、IR/CODE 路由、
  无绑定 fail-closed），均在 r1b；LEGACY 回测拒绝见 `tests/processes/test_backtest_router.py`。

### 回测与扫描任务化
- `POST /api/backtest/jobs` 只写 PENDING + Redis 队列即返 202；`backtest_worker` 执行状态机
  PENDING → RUNNING → SUCCEEDED/FAILED/CANCELLED；进度/取消走 Redis key
- 新建回测/扫描未显式指定版本时统一取策略 `current_version`（`_requested_version`），
  不按请求参数或历史版本回退
- `POST /api/backtest/scan` 只投递不执行：router → `scan_dispatch.submit_scan` →
  `infrastructure/backtest/scan_client.py`（Redis 队列/心跳/超时/大小有界）→
  `backtest_worker` 的 `processes/backtest_scan_consumer.py` 按 `strategy_kind` 分流：
  CODE 走 `run_sandboxed_scan`（bwrap 内执行用户策略代码），IR 走 `run_ir_scan`
  （worker 线程内直接执行 `IrBacktestEngine`，不建 bwrap、不执行用户代码）。
  协议在 `platform/backtest_scan_protocol.py`（`{prefix}:backtest:scan:{jobs,req,resp}`、
  `schema_version`、TTL/大小/队列/并发上限），请求只承载 `raw + cost_snapshot`，不传凭证
- 扫描参数按策略版本 `params_schema` 动态校验：参数名必须在 schema 中，仅支持 int
  （≤2 参数、单参数 ≤20 值、候选 ≤100），并校验 `min/max`；IR/CODE 最新 runnable 版本均可扫，
  LEGACY/NULL 拒绝。IR 的品种/周期以 PLAN 冻结快照为准：请求必须显式携带 `symbols`/
  `signal_intervals`/`execution_interval` 且与 PLAN 严格一致，缺失/不一致 422
  `SCAN_PLAN_MISMATCH`；网格字段被 `rule.params` 覆盖 422 `SCAN_PARAM_SHADOWED`，
  无可扫 int 参数 422 `SCAN_NO_SCANNABLE_PARAMS`。IR 扫描固定 `roll_adjust=none`，
  响应不新增复权字段；不建任务、不写 DB/ownership、不占每日配额
- `strategy_kind=IR` 走 `IrBacktestEngine`；`CODE` 走 `backtest_sandbox_worker` →
  `_run_strategy_job` → `StrategyRuntime`（回测专用）；`LEGACY` 在创建与执行入口均 422
  `LEGACY_BACKTEST_READONLY`，历史报告只读
- 启动时遗留 RUNNING 自动重排（从零重跑，最多 3 次，超限才 FAILED）
- 权益曲线落 `backend/data/backtest/{run_id}/equity.parquet`；报告 JSONB 只存摘要
- E2E `backtest_worker_e2e` 与生产 `backtest_worker` 对齐：容器 `0:0` 启动（沙箱内降 uid 1000）
  + `SYS_ADMIN` + `seccomp=unconfined`，具备 CODE 沙箱能力；`api_dashboard`/`api_dashboard_e2e`
  不加 cap，扫描经队列投递后由 worker 执行

### 日切与结算
- `application/settlement/day_roll.py`：21:00 后按交易日起点、按 account_id + 实例幂等写 `DailyPnl`；
  跨账号歧义实例 fail-closed（STOPPED + RiskEvent），不写不清零；unrealized 按持仓 × 最新日线收盘 × 乘数估算
- 结算导入三通道：JSON / 中英文 CSV / CTP 标准文本；新导入必须带 account_id，历史 NULL 行只兼容读取、
  不做 diff；`equity` 取 Balance（客户权益），`available` 取 Available；trade_gateway 15:30 后自动写 `ctp:<account_id>` 快照（持仓/权益快照，非正式单）
- 结算自动拉取（`settlement_fetcher`）：窗口按账号 `ctp_session_profile`——`STANDARD` 主窗 `20:55–23:00`/次日补拉 `08:55–09:20`，`DAY_ONLY` 无主窗/次日工作日 `09:00–09:30`（周五顺延周一），`SIMNOW_7X24` **不拉结算单**（入队/登录补拉/启动补拉/人工 retry 全跳过，遗留 job `CANCELLED(UNSUPPORTED_PROFILE)`）；全局信封 `18:30–23:00`/`08:00–09:30`；fetcher 每本地交易日自动入队一次（窗口外执行），`settlement_fetch_jobs.ctp_session_profile` 记录窗口归属，profile 切换会重写 PENDING 窗口；自动入队覆盖所有有凭证的 `STANDARD`/`DAY_ONLY`（active+inactive），inactive 在精确窗口内走 D 直连、retry 允许；SIMNOW 跳过；retained-only 会自动入队但仍只走 G

### 多用户与配额
- `/api/users` 管理员管理（创建/角色/禁用/实盘授权/配额/重置密码/删除）；普通用户 `GET /api/users/me/quota`
- 配额项：策略数/单策略版本数/实例数/实盘实例数/订阅品种数/每日回测数，管理员绕过；
  写入用 per-user advisory lock（计数+插入同事务）
- 安全闸门：禁用立即 401；改密/重置递增 `token_version` 使旧 JWT 失效；
  最后一名可用管理员不可禁用/降级/删除；删除用户级联清理策略/版本/实例/回测任务
- 注意 `router/auth.py::change_password` 的 docstring 已与代码一致（改密/rehash 递增 `token_version`，
  旧 JWT 立即失效），不存在“旧会话仍有效”的遗留描述（K-06，2026-11-13 核对）

### 账户隔离与多账号路由
- `trade_accounts.owner_id` 每 owner 独立激活；`trade_gateway` 同进程按 `account_id` 路由
  独立 CTP 会话，每 5s 同步激活变更；账号停用有 **5 分钟 drain 窗口**（旧会话收延迟成交、新订单立即拒绝）
- orders/trades/positions/settlements 全链路带 `account_id` 过滤
- Wave 2-A 起 orders/trades/positions/settlements/daily_pnl 全链路带 account_id；日切/结算/策略恢复按账号隔离；
  策略实例启动时绑定账号，运行中切换账号会 STOPPED + CRITICAL RiskEvent
- `/api/trading/positions`：有柜台快照时以柜台为权威（今昨仓以柜台为准，本地差异只告警不阻断）；
  对账状态按账号写 `trade:reconcile:<account_id>`
- 外部终端成交：Wave 1 已有重启补拉；W2-11/12/13 扩展到启动/重连/账号切换/平仓前全量回填

### 保护单（止损/止盈/OCO/移动止损）
- 表/状态机/API + owner/account/instance 隔离；手动开仓 `stop_loss_price/take_profit_price` →
  FillWriter 成交后建 OCO；trade_gateway 固定价格触发 + 只减仓平仓引擎
- 策略 SDK `ctx.open/close/cancel` 的保护价 `stop_loss/take_profit` 为**绝对价**；`ctx.buy/sell` 不在当前 SDK 契约内（AST 静态门禁拒绝，见「策略 SDK 与 CODE 沙箱」）。策略侧更新已有保护单用 `ctx.update_protective`（只本实例 ARMED、单腿、审计、失败不中断 bar；不提供 `allow_strategy_managed` 旁路），不走人工 API。移动止损/`trailing_ticks/trailing_percent` 旧口径保留在人工/IR 层，CODE 不在本批扩展。
- 回测/影子运行时成交后注册本地保护单，按执行 bar 的 high/low 触发，写入回测 trade_log；策略 `PROTECTIVE_UPDATE` 在回测按 `symbol + kind` 更新本地保护单 trigger/quantity（复权 trigger 先换算真实价，无匹配记 WARNING；与实盘父进程 DB 路径不同源但语义一致）。报告另含 `signal_reject_reasons` 按 `STATUS:规则码` 聚合非 EXECUTED 信号，用于定位 R05/R07 等拒绝。
- CODE 回测仓位：`ctx.open(lots=正整数)` 透传为 `Signal.lots`，`SignalPipeline` 直接按固定手数下单（与实盘 FIXED 对齐），不再被 ATR/1% 风险预算重算；`lots="risk"` 才走四层取小。固定手数模式跳过 ATR exposure/margin 上限（PDF 固定保证金口径），风控终检仍执行；`lots=正整数` 仍应显式带 `stop_loss`。
- 回测风控软阈值：`StrategyRuntime(risk_limits=RiskLimits(...))` → `SignalPipeline(RiskEngine(risk_limits))`；`BacktestJobSpec`/`JobRequest.risk_limits` 支持 `daily_loss_limit_pct`/`slice_drawdown_limit_pct`/`portfolio_drawdown_limit_pct`（`(0,1]`，默认 2%/15%/10%），旧任务缺字段回落默认；规则不可关闭，研究可传 `1.0` 近似停用熔断。阈值越界 API 422 + spec validate 拒绝；`/scan` 暂不支持。
- 保护单管理入口 = 交易工作台（`/dashboard`）「保护单」Tab（`/protective-orders` 深链 404）；后端 API `/api/protective-orders` 保留；保护单触发时 CTP 持仓查询瞬时 0 做 3 次重试防误判
- **CODE 部分平仓（B-01，2026-12-19，第一版）**：SDK `ctx.close(symbol, lots=N)` 只平 N 手（省略/None 全平；非正整数/超可平 fail-closed）；写入现有 `IntentAction.quantity`，worker 现有 payload 透传，无新字段/迁移。回测 `Signal.close_lots` → `SignalPipeline._emit_close` 按 N 手拆单，部分成交后本地保护单数量缩到剩余持仓（只缩不增）；LIVE/SIM 在 ownership 剩余量内校验，超过写 `INTENT_REJECTED:QUANTITY_EXCEEDS_POSITION`，部分 close intent 以 `quantity_mode=FIXED` 落库（等于剩余量用 `ALL`）；保护单缩量复用 B-020。IR `CLOSE` 可选 `lots=正整数`：省略=全平，超过 ownership.remaining_qty 写 `INTENT_REJECTED:QUANTITY_EXCEEDS_POSITION` 且不改变 ownership；回测/实盘共用 IrRuntime 动作与 ownership 路径。**SHFE 混合今昨的全平与部分平仓一律先平昨再平今**（与实盘 split_close_plans、人工平仓一致；换月旧腿拆单/执行重拆也统一先平昨）。
- **策略 ownership 预留释放/实例删除（2026-12-31）**：`release_instance_reservations_in_session`（`strategy/intent.py`）只释放 `reserved_qty>0`、`remaining_qty=0`、无活动 OPEN intent 的纯占位；同 `(instance, symbol)` 仍有活动订单（`PENDING/SUBMITTED/PARTIAL`）或活动策略 outbox（`PENDING/CLAIMED/PUBLISHED`，含在途 PUBLISHED）时保留；`FILLED/CANCELLED/REJECTED` 历史终态订单不阻塞。停止/删除/恢复共用该口径；`delete_instance` 若仍有活动 OPEN intent/活动订单/活动策略 outbox 返回 409 `INSTANCE_ACTIVE_EXECUTION`，待收敛后删除并释放。**`locked`/占位锁定语义不变**（`reserved_qty>0` 仍阻止同账号同品种第二实例/阻止占位被误判为可释放）；只调整释放判定，不放宽活动预留。回归 `tests/application/test_strategy_ownership.py`（r1a）。
- **移仓预检逐实例投影（2026-12-31）**：`roll/detector.py::local_positions` 走 `ExecutionPositionReadPort.account_positions`（逐实例、保留真实 `instance_id`），`_local_manual_qty` 只计 `instance_id` 为空/`manual` 的人工单投影，策略实例（含已删除/退休实例遗留）与 `broker`/`account` 占位均不计入；系统外仓 = 柜台净持仓 − 策略 ownership − 本地手工投影，纯策略仓不再误报 `LOCAL_TOTAL_EXCEEDS_BROKER`。锁仓检查仍用 `lock_guard.local_positions` 的账号级净额口径，互不影响。回归 `tests/application/test_roll_detector.py`（r1a）。
- **CODE 回测 resting LIMIT（B-02 P1，2026-12-19，仅回测）**：SDK `ctx.open_limit(symbol, direction, *, price, ttl_bars, lots="risk", stop_loss=None, take_profit=None, client_order_id=None, reason="") -> str` 与 `ctx.cancel_order(client_order_id)`；IntentAction 新动作/字段；`strategy_runtime_resting.py` 在信号 bar 入队、`on_bar` 的 `broker.on_bar` 之后 flush（多周期 `on_signal_bar` 后 flush，下一执行 bar 起才可成交），避免同 bar 前视；复用 BacktestBroker LIMIT 撮合（按限价成交、无排队/部分成交假设、跳空不改善）；TTL 按执行 bar 数、支持按 client id 撤单、roll 前清旧合约 resting、成交后走既有 `_protect_from_fill` 与 B-01 缩量；client_order_id 实例内不可复用且 ≤32。P2 采用 **扩展现有 `strategy_order_intents`**（非新表；决策见 docs/research/b02-resting-entry-p2-adr.md）：迁移 b1c2d3e4f5a6 增加 order_kind/limit_price/ttl_bars/ttl_remaining/client_order_id/cancel_requested_at + CHECK + client id 部分唯一；LiveIntent/persist_intents 落库与活动态更新/终态冻结；PENDING 重启不复活、已挂/UNKNOWN 走订单投影/CANCEL outbox/ownership 重建。**P2a/P2b 已落地**：LIVE/SIM `_handle_requests` 接受 OPEN_LIMIT（按 limit_price 做 sizing/保护价；client id 唯一）与 CANCEL_ORDER；`LiveIntentBook` 以用户限价提交 LIMIT、首执行 bar 提交、每执行 bar 开始 tick TTL（首次提交 bar 不扣；EXECUTING 与 Ack 超时 UNKNOWN 都扣；归零保持状态并写 `RESTING_EXPIRED`+cancel 请求）；父进程 `_apply_resting_cancels` 幂等写 `order_outbox` CANCEL（缺 orders 行/已终态不伪造终态；5s 监控循环兜底重试，flush 判定含 ttl/cancel_requested_at/order_ids）；DRAINING/换月撤单；`ctx.orders` LIVE/SIM 返回 OPEN_LIMIT/limit/ttl/client/order_id。P2c 事件时间线展示已补（前端 instance_monitor 支持 INTENT_EXECUTING/RESTING_CANCEL_REQUESTED/RESTING_EXPIRED 标签/分类/摘要）；新增只读 `GET /api/strategies/instances/{instance_id}/resting-orders`（活动 resting；limit/ttl/remaining/client/order_ids/cancel_requested_at；owner/admin 校验）；`InstanceStatePanel` 新增活动限价挂单列表（随状态刷新/5s 轮询）；LIVE 报告/soak 未做；对账沿用既有 5s 监控/恢复链。回测观测：`ctx.orders` 返回当前 `PENDING_SUBMIT`/`RESTING` 挂单（`OrderView` 扩展 `limit_price/ttl_bars/client_order_id/order_id`）；CODE 报告 `config["resting"]` 写 queued/submitted/filled/expired/cancelled/cancelled_by_roll/rejected/active_at_end（已终态不保留历史，无逐笔 resting 时间线）。
- **部分平仓后数量联动（B-020，2026-12-06，永久口径）**：**不在每个成交/每个来源各写一次**，而是在 `trade_gateway` 的**成功柜台持仓快照**后统一收敛（成交后即时快照、单账号对账、周期对账三处）。同一事务内**先** `cancel_flat_armed_protectives`（scope 归零→`CANCELLED`）**再** `sync_armed_protective_quantities`（active scope→按剩余持仓缩量），避免先缩后撤。手工单（`instance_id IS NULL`）口径=账号+合约（`contract_key` 归一）+ 方向柜台快照；策略单（`instance_id` 非空）口径=实例本地 trades 投影，会话未 resync 该组 deferred。守住：只缩不增、零持仓不写 0、OCO 同组取最小后同值、换月非终态跳过、目标行 `SELECT ... FOR UPDATE`、`audit_log(action=protective.quantity.sync)`、同值幂等、异常限频 `RiskEvent(PROTECTIVE_QUANTITY_SYNC, MEDIUM, 60s)`、收敛异常不拖垮成交/对账/触发。**宽限只认 `created_at`（30s，缺失 fail-closed）+ Redis 数量扩量标记**：`{prefix}:protective:qty_expanded:<protective_id>` 仅在 `_upsert_bracket`/`upsert_bracket_from_fill`（含 resync）使数量**扩大**时写（TTL=30+30s），读失败整批 deferred（`QUANTITY_MARKER_UNAVAILABLE`）；**绝不能用 `updated_at` 做宽限**（trailing/策略高频改价持续刷新，会让部分平仓后保护单永久不缩）。`_execute_protective` 的 `min(单量, 持仓)` 仅保留为执行期兜底；同 scope 多张 ARMED 单的总量分配仍是显式非目标。

### 交易保护（Trade Guard）

- **唯一真实出口**：报单尝试与限额裁决在 `ExecutionService` 的异步 submit/cancel 出口，禁止在 API/路由层复制阈值逻辑。人工下单 API 的 `precheck_order` 只做快速 409/422 返回，不写 attempt/不计数；outbox、策略、保护单、追价、手工撤单、批量撤单都必须在真实出口经过 guard。同步路径注入 guard 时 fail-closed；撤单永不因 guard/暂停被阻断，记录失败仍放行并写 CRITICAL。
- **计数与幂等**：`trade_order_attempts` 必须在调用适配器**之前**以 `PENDING` 落库（短事务，账号 advisory lock，不跨 CTP 持锁），再更新 `SUBMITTED/NOT_SENT/UNKNOWN`；计数包括 `PENDING/SUBMITTED/UNKNOWN`，交给适配器（含柜台拒单）即计入。尝试键必须确定性且重放不重复；报单告警按新累计 `>= warn`、等于 `block` 写“下一笔将被拒绝”、`> block` 才拒绝；撤单只计数/告警不拦。`HALT_ALL` 阻止所有新报单但不撤销/不自动平仓；`SUSPEND_OPEN` 只阻止 `OPEN`；LIVE 未确认只阻止 `OPEN`（平仓/保护单减仓放行）。
- **批量撤单候选与 `skipped` 口径**：`order_ids=None`（撤全部或按 `contract` 撤全部）只能查询可撤状态（`PENDING/SUBMITTED/PARTIAL`）且仍有剩余量的活动单，历史终态单不得进入候选或 `skipped`；只有显式 `order_ids` 中的终态/无剩余量/不存在/跨账号选择才按原语义进 `skipped` 或整批 422。批量撤单 202 只表示 cancel outbox 已入队，网关不可用/重启期间订单保持活动，恢复后由 outbox 收敛为 `CANCELLED`；不要提前把订单标撤销或把队列计数当实际撤单。
- **保护单执行结果订单引用（2026-12-31）**：`protective_orders.executed_order_id` 记录**真实 `orders.order_id`**（首个已成交订单；无成交则首个已提交订单），不是业务 `signal_id`；`ExecutionResult.order_ids/filled_order_ids` 由执行器带出，`mark_triggered_result(order_id=...)` 由调用方传该真实订单 ID（不传 `signal_id`）。多轮追价/分批订单用 `orders.signal_id='protective-{protective_id}'` 查询全部订单；历史行可能存旧 signal 值，**不做回填迁移**。当前前端 `api/protective_orders.ts` 只透传字段（UI 未展示）；回归 `test_trade_gateway_protective.py`、`test_execution.py`。
- **保护单追价不能复用同一 attempt_key**：`execute_attempt` 多轮重触发必须每轮派生独立键（`...:r1`、`:r2`），首轮重放仍幂等；每轮共用同一 key 会在第二轮触发 `DUPLICATE_ORDER_ATTEMPT`，把正常追价当重复单拦掉。中途被 guard 阻断时 `ExecutionResult` 必须带出已提交轮次/成交量（`blocked_code/blocked_message`），保护单据实际剩余量 rearm 并写 CRITICAL `PROTECTIVE_TRIGGER_BLOCKED`；不要按 0 成交重挂全量 target，也不要静默撤销 ARMED/OCO。
- **迁移/模型一致性**：`trade_order_attempts` 模型上 `index=True` 的外键列（`account_id`）必须在同一迁移中显式建索引；迁移测试断言全量索引集合而非只抽查。已应用旧版迁移的本地库需手工补索引或重建，不能假装模型自动创建。
- **已读状态是派生读状态，不更新 `risk_events`**：`risk_events` 保持 append-only；已读按 `(user_id, risk_event_id)` 存 `trade_guard_event_acks`（迁移 `f2b3c4d5e6f7`），按当前登录用户和账号隔离。`GET /status` 必须接当前用户（`viewer_user_id`/`user.id`）并在每条 `recent_risk_events` 返回 `acknowledged`；`POST /ack` 只接受本账号的 `TRADE_GUARD_RISK_RULES` 事件，整批校验失败不写入，幂等写入并写 `audit_log(action=trade_guard.risk.ack)`。不要用更新/删除 `risk_events` 或全局已读标志实现“全部标为已读”；状态查询与 ack 的未读窗口必须同源（同一限制/过滤）。
- **异步拒单回执字段是前端回显契约**：手工单入队后，行情/权限/R-10/执行期 guard/订单过期等出口拒绝必须发布 `trade.order.status`，至少保留 `instance_id`、`status=ERROR`（未提交的 guard/过期路径可为 `REJECTED`）、`signal_id`、`account_id`、`contract`、`error_code`（保留 `code`/`result_code` 供既有消费方）与可读 `msg`/`error`；没有 `signal_id`/错误码/可读原因，前端无法关联订单并给出可见提示。不得把拒绝信息只写日志/审计。`get_status`/ack 依赖的 `trade_guard_event_acks` 已加入启动 schema 预检，缺表时 fail-closed。
- **真实柜台拒单必须回传并留痕**：订单投影落库后若 `orders.status=REJECTED` 且有 `order_ref`（或明确 `CTP 拒单/CTP 报单错误` 原因），gateway 订单记录消费者应查询 DB 补 `account_id/contract/signal_id/instance_id`，发布账号作用域 `trade.order.status`（`status=REJECTED`、`error_code=code=result_code=BROKER_REJECTED`、可读 `msg`、清洗后 `reject_reason`（≤300）），并写 `risk_events(rule=BROKER_REJECTED)` 与 `audit_log(action=order.broker_rejected)`；同 `order_id` 只通知一次。纯本地 reservation/guard 拒绝（无 `order_ref`）不得冒充柜台拒单重复发布。落库失败不得阻断状态发布。
- **柜台拒单原因清洗（2026-12-31）**：`mapping.sanitize_ctp_text` 去 ANSI/控制字符、折叠空白、单行、≤300（超长末尾 `…`）；`reject_reason_from_ctp`（`StatusMsg` 空则占位）与 `ctp_error_reason`（保留 `ErrorID`）以及 gateway `_notify_broker_reject` 共用；`orders.reject_reason`、`BROKER_REJECTED` 的 `msg/reject_reason`、`risk_events`/`audit_log` detail 均为清洗后文本，前端仍只展示可读中文/截断 msg，不展示原始堆栈。测试 `tests/infrastructure/test_ctp_mapping.py`、`tests/processes/test_trade_gateway_broker_reject.py`。
- **合约主数据是真实出口校验，不是可选提示**：`contract_masters` 由 **CTP `ReqQryInstrument`**（resync 完成后后台单飞刷新，不阻塞 resync/保护单恢复）作权威生命周期来源、**TQ `query_quotes`+`query_symbol_info` CLI** 补涨跌停/到期/tick/乘数/`open_limit`/`open_max_*`；按 `(symbol, contract)` 幂等合并，CTP 字段优先、TQ 补空、None 不覆盖。TQ/CTP 写入前必须把 `SHFE.ag2702` 这类 TQ `instrument_id` 去掉交易所前缀成裸 `ag2702`，否则 `OrderCommand.contract` 查不到会全量 fail-closed；`symbol` 用注册表对齐大小写（如 `sf`→`SF`），只保留国内六所。`TradeGuardService` 预检与出口共用校验：缺失/未上市/到期/不可交易/主数据不可判定/LIMIT 越涨跌停/LIMIT 手数越界分别返回 `CONTRACT_NOT_LISTED/CONTRACT_NOT_YET_LISTED/CONTRACT_EXPIRED/CONTRACT_NOT_TRADING/CONTRACT_MASTER_UNAVAILABLE/LIMIT_PRICE_OUT_OF_BOUNDS/CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS`；撤单不拦，平仓/保护单同样校验。不得用“表为空就跳过”；测试 fixture 必须种主数据。LIMIT 手数用主数据 `min_limit_order_volume/max_limit_order_volume` 校验（MARKET 跳过；字段缺失不判定）；持仓限额/`公众号级限额`/套保做市额度仍未校验（数据缺口/待裁决；当前固定投机 `CombHedgeFlag=1`，无套保/做市报单路径）。`contract_masters` 已加入启动 schema 预检；上线迁移 `a4b5c6d7e8f9 → b5c6d7e8f9a0 → c6d7e8f9a0b2` 后、启用校验前必须先跑 TQ 同步或完成 CTP resync。**TQ 同步已自动接入 maintenance**（每交易日 16:30 暂停窗口内，`run_tq_contract_master_sync`；默认启用、env 可关；失败只告警并保留旧数据，不影响其他维护步骤；非交易日不运行；独立 180s 超时），同时在运维手册保留手动 CLI。
- **开仓限额校验（2026-12-31）**：`contract_masters` 新增 `open_limit/open_max_limit_order_volume/open_min_limit_order_volume/open_max_market_order_volume/open_min_market_order_volume`（迁移 `b5c6d7e8f9a0`；TQ `query_symbol_info` 补；`open_min_*` 仅存储不裁决）。`validate_open_limits` 只对 `offset=OPEN` 调用：单笔按最终 `price_type`（LIMIT 用 `open_max_limit_order_volume`、MARKET 用 `open_max_market_order_volume`）超限 422 `CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS`；当日累计对 `trade_order_attempts` 同 `account_id+contract+trading_day`、`action=ORDER`、`offset=OPEN`、`status IN (PENDING,SUBMITTED,UNKNOWN)`（见 `trade_guard_policy.INCLUDED_ATTEMPT_STATUSES`，不含 NOT_SENT）求和 + 本次数量，超过 `open_limit` 409 `CONTRACT_OPEN_LIMIT_EXCEEDED`。字段缺失不拒绝，预检/出口 WARNING，真实出口写 `attempt.detail.open_limit_missing`（预检不写 attempt）。带行情参考价的 MARKET 由执行器先转 LIMIT 追价，真实出口按最终 LIMIT 指令复核；无行情原样 MARKET 才按市价开仓上限校验。平仓/减仓/保护单/撤单不受限。**预检与出口共用 `_evaluate_order` 逻辑；预检不写 attempt、不重复累计**。回归 `tests/processes/test_trade_guard.py`（r1b）、`tests/application/test_contract_master.py`、`tests/scripts/test_sync_contract_master.py`（r1a）。
- **合约可见性/到期/缺席观测（2026-12-31，全合约兼容修订）**：迁移 `c6d7e8f9a0b2` 增 `last_seen_ctp_at`/`last_seen_tq_at`/`tq_absent_count`；`upsert_contract_masters` 在 CTP 成功刷新写 `last_seen_ctp_at`（**单账号缺席不降级**），在 TQ 全量成功同步（`mark_absence=True`）写 `last_seen_tq_at` 并清零计数，`_mark_tq_absent_contracts` 仅对“曾由 CTP 见过、当前活跃、本次 TQ 缺席”的行累计 `tq_absent_count`，**不改变 `life_phase`/`is_trading`**（TQ `query_quotes(expired=False)` 不是全市场挂牌清单，后续支持全合约时以 CTP 为权威，避免远月/低流动性合约被误降级）；TQ-only 不计数；`--limit`/批次失败/空结果不推进缺席（CLI `_upsert(full_snapshot=False)` / 失败退出）；CTP/TQ 成功同步都会 `_expire_past_contracts`：`expire_date < CST 当日` → `EXPIRED`/不可交易（到期日当天仍可交易）。测试 `test_contract_master_visibility_migration.py`、`test_contract_master.py`、`test_sync_contract_master.py`、`test_trade_gateway_contract_master.py`。
- **resync 与后台合约刷新（2026-12-31，新模块）**：`processes/trade_gateway_contract_master_refresh.py::ContractMasterRefreshMixin` / `_GuardedContractDatabase`；`_resync_session` 在 `resync_complete=True` 后立即 `_schedule_contract_refresh`（不等待；每账号单飞、同 session/epoch 复用、旧任务取消），随后再 `_recover_protective_orders` 恢复保护单；`_run_contract_refresh` 在取快照前/后、写库前及事务 commit 前复核 epoch/session/gateway/停止状态，过期则回滚放弃；失败只 WARNING 保留旧数据。测试 `test_trade_gateway_contract_refresh.py`（r1b），旧 `test_trade_gateway_resync.py` 中“刷新阻塞 resync”用例已迁出。
- **断链期间 API 只是入队**：人工下单 API 不做实时 CTP 会话门控；CTP 断链时单可能成功写 outbox，网关未 ready 时保持待重试，超过 outbox 有效期转 `ORDER_EXPIRED`（无 orders 行/不计 attempt）；恢复后在有效期内的重试由 outbox 语义决定，不能把 API 200 当作已报入柜台。dispatcher 到期时仅对 `source=MANUAL`/`instance_id=manual` 且 `orders` 无该 `order_id` 行的 ORDER 行调用 `notify_expired` 发布账号作用域 `trade.order.status`（`status=REJECTED`、`outbox_status=EXPIRED`、`error_code=ORDER_EXPIRED`），由前端同手工单异步拒绝链展示并撤回成功提示；非人工单、F-10、撤单不误发。`PUBLISHED` 行可能在 ACK 写回前已报入柜台，故已有订单行（占位/已报/成交/本地拒绝）或查库失败时必须跳过并发告警，不得宣称“未报入柜台”。过期回执失败不得阻断本轮抢占/投递（至多一次通知、失败不重放仍是残余）。验收 CTP 断链要同时看 outbox、orders、attempts、最终事件，不要只看 API 返回。

## 交易账本不变量（Wave 1/2 固化）

- `trade.fill.quantity` 是本笔成交量，`filled_quantity` 是订单累计量；`trades.quantity` 只落本笔。
- 订单身份用 `FrontID+SessionID+OrderRef` 三件套；禁止用 `order_id[-12:]` 对账/撤单。
- 订单生命周期由 trade_gateway 投影落库；FillWriter 只补成交量/均价/状态，不覆盖委托量。
- `account_id` 全链路（订单/成交/日切/结算/策略恢复/对账状态）；`equity=Balance`，`available=Available`。
- 保护单数量 = 父单累计成交量 − 本单已平量。对账未通过时 `_AccountRouter._session_for` 按
  **F-09 决策 B** 门控：`reconciled=False` 只阻断**新开仓/非减仓**报单；**只减仓**动作（平仓/平今/平昨、
  撤单）在 `resync_complete=True` 时放行，避免对账差异导致无法降风险。账号未激活、epoch 不一致、
  resync 未完成仍一律拒绝（不得借“只减仓”绕过同步与账号门控）。保护单触发路径与 F-10 人工平仓
  任务绕过 router 直接调 `session.executor.execute`，只减仓且实时持仓可信时放行。
- 7x24 SimNow 虚拟交易日：今昨仓展示以柜台快照为准，本地投影差异只告警不阻断。
- 交易指令投递（O4-D 硬切）：手动 OPEN/撤单/amend/策略单只走 DB `order_outbox` + dispatcher/ack；
  禁止新增交易 Pub/Sub 发布点或旧 direct publish。F-10 `manual_close_runner`、`roll_executor`、
  保护单触发为永久例外（DB 任务/状态机 + 租约 + 幂等，gateway 内直接执行），不得以“统一”为由迁入 outbox。

## 改造纪律（2026-11-07）

- 改功能/修 bug 必须在同一变更内删除被替换的旧函数、类、路由、DTO、测试、import；禁止新旧并行或注释保留。
- 兼容层必须经用户/产品批准，注明移除条件与期限；无批准不保留旧路径。
- 提交前 `ruff check` + `mypy`；引入 `vulture` 后跑 `vulture src --min-confidence 80`（需白名单配置 FastAPI/SQLAlchemy/Pydantic/migrations/scripts）。
- reviewer 检查旧调用点、旧路由、旧 DTO 是否删除；新增抽象前先确认现有实现不能直接修改。

- migration `downgrade` 删除 `account_id`/审计类列前必须统计非 NULL 行、写 audit，并有数据时 fail-closed；不要默认把账本归属回滚当普通降级（F-108）。

- 修复交付必须带定向回归测试/证据；关闭账本更新前不宣告完成。

## 重复块处理准则（2026-12-13）

- jscpd 的 `clones`/`duplicated_lines` 是冻结债，不是必须清零的 lint 错误；基线只减不增。
- **优先**：生产代码中 >=30 行、近期有改动、涉及交易/风控/对账/换月等高频路径的重复。
- **低优先**：普通测试 setup、迁移测试、fixture/常量、长期稳定代码；先抽 helper，不按行数硬拆。
- **不做**：为了减少 clone 改变状态机/事务/事件顺序，或把测试断言拆散；不得用 ignore/exclude 绕过。
- 判断顺序：代码类型（生产 > 测试 > 迁移）→ 重复行数 → 近期 churn → 重构风险。
- 新增重复块必须被 `duplication.py check` 拦截；降低后由 `baseline --update` 收紧。

### Ruff external 规则

`PLC / PLR / PLW / S102` 当前有意保持 `external`，不是漏处理：

- `PLC0415`：函数内 import 多为循环依赖/启动开销设计
- `PLR0913`：长参数签名多为协议/编排接口
- `PLW0603`：进程级单例/缓存
- `S102`：受控 CODE 沙箱 `exec`

启用需独立设计 + T2，并同步移除 external、清理冗余 noqa；不得为降数字批量加无原因 noqa。

## 重复劳动预警

> 2026-11-07 轻量整理：可检验规则已固化到正文「编码约定/巡检清单/视觉规范」；本表只保留尚未固化的案例，已固化条目保留作历史证据，不再作为唯一依据。

| 可能重复做的事 | 结论/别再试 | 日期 |
|---|---|---|
| 想用 API 自动补通达信历史 | 不可行（ExHQ 失效/akshare 1023/tqsdk 1m 1.5 月） | — |
| 核对 TDX 与 tqsdk 差一分钟 | 已定：TDX=END、tqsdk=START，导入 −1 分钟 | — |
| 查"最后一根是 23:00" | 已修：夜盘归前一交易日自然日，末根应为 14:59 | — |
| 用具体合约按日拼主力 | 会选到非主力（AP 假跳变 13.7%），必须 L8+day 锚定 | — |
| "修"分钟与日线不一致 | 82/86 ≥99%，剩余是 TDX 源限制不可修 | — |
| 查定时任务超时 | 已改只拉 1m+day 本地聚合 | — |
| 排查 parquet PermissionError | 已用临时文件 + os.replace 原子写根治 | — |
| 问该用哪种 K 线时间标准 | tqsdk START，全链路一致 | — |
| 查 SimNow 认证失败 63 | 先看 AuthCode 是否为 16 个 0 | — |
| 休市时 md_gateway/trade_gateway 4097 刷屏 | 不要按账号名/前置/env 猜窗口；窗口是 `trade_accounts.ctp_session_profile` 三档（`STANDARD`=工作日 08:55–15:16 + 夜盘 20:55–次日 02:35；`DAY_ONLY`=工作日 08:55–15:16 无夜盘；`SIMNOW_7X24`=每天 16:00–次日 09:00；行情+交易同门控），窗口外 md 主动 pause、trade 不启动/不重连并 INFO 下次开启，窗口恢复后自动 resume；`STANDARD` 同受窗口约束（**不再“交易常连”**）；`CTP_MD_SESSION_GATE=0` 只是关闭行情门控的排障开关（`accounts.md`） | 2026-11-26 |
| 以为结算自动拉取对所有账号/时段都一样 | 结算窗口按账号 profile：`STANDARD` 主窗 20:55–23:00/次日补拉 08:55–09:20；`DAY_ONLY` 无主窗/次日工作日 09:00–09:30（周五顺延周一）；`SIMNOW_7X24` **不拉结算单**（各入口跳过，遗留 job `UNSUPPORTED_PROFILE`）；自动入队覆盖 active+inactive 的 STANDARD/DAY_ONLY；inactive 在精确窗口内走 D；retained-only 会自动入队但仍只走 G（`settlements.md`） | 2026-11-26 |
| 想 TTS 账号直连当前镜像 | 当前镜像仍是官方 CTP .so，TTS 需独立 .so/镜像 | — |
| TDX glob 前缀污染 | `47#T*` 会命中 TF/TL/TS，按品种精确过滤 | — |
| pd.to_datetime 报错 | 需 year/month/day/hour/minute 列名 | — |
| 认为 CTP `OrderStatus=5` 都一样 | 实时回报 5 可能是过渡；撤单终态需 `pending_cancel` 或 ReqQryOrder 快照 `5/3` 判定 | 2026-11-04 |
| R1 只跑旧文件集 | 新增交易测试必须加入 R1，否则回归是假绿 | 2026-11-04 |
| 给 `_TRADE_FIELDS` 加 Commission 想获得逐笔手续费 | `CThostFtdcTradeField` 无 Commission 属性；逐笔不可得，只能用资金账户汇总/结算单核对 | 2026-11-05 |
| 移动/重命名 backend/scripts 下被进程引用的脚本 | 必须同步 `maintenance.py` 等代码引用；容器重启与运行态验证派 ops（运行中进程不会重载模块） | 2026-11-05 |
| 平仓前只检查 `broker_positions.ok` | 还要检查 `checked_at` 新鲜度（180s）和账号级 reconcile 键；否则对账失败后 180s 内 fail-open | 2026-11-05 |
| 策略实例每批重新取激活账号 | 启动时绑定一次；运行中切换账号必须 STOPPED + CRITICAL RiskEvent，避免旧持仓订单发到新账号 | 2026-11-05 |
| 唯一键加 account_id 后忽略 NULL | PostgreSQL NULL 不冲突；需部分唯一索引 + IntegrityError 处理 | 2026-11-05 |
| 用业务键关联无 OrderRef 的外部订单 | 只允许活动单 + 时间可验证 + 无三件套；历史终态回填三件套会误关联 | 2026-11-04 |
| 用单一 `now` 重放历史 trades 判今昨仓 | 必须按成交所属交易日滚动 today→yesterday；否则跨日重放必出虚假持仓 | 2026-11-04 |
| 保护单数量用账户/实例总持仓做锚 | 本单剩余 = 父单累计成交量 − 本单已平量；总持仓差只能做 sanity check | 2026-11-04 |
| 只在保护单侧检查 `resync_complete` | Router/周期对账必须一起门控；否则 resync 失败后周期对账会错误放行新开仓 | 2026-11-04 |
| 用 `ruff check --select RUF100 --fix` 清 noqa | `--select` 会覆盖 pyproject 的 `select`，把所有 noqa 误判 unused 并批量删除；清冗余 noqa 只能用全配置 `ruff check --fix`，并逐文件审 diff | 2026-12-12 |
| 用 `ruff check --select <单码>` 盘点/验收 | 同样覆盖 pyproject select，产生大量 `non-enabled` 假阳性；盘点规则必须用全配置或 `--ignore-noqa --select`，验收 RUF100 看全配置输出 | 2026-12-12 |
| 以为测试库隔离就能隔离 CTP 风险 | PG 测试库隔离，但真实报单会进同一 SimNow 账户；系统没有测试单标记 | 2026-11-04 |
| 想靠 Redis AOF 救 pub/sub 丢单 | pub/sub 无回放语义，AOF 不补齐订阅者停机期间的消息 | 2026-11-04 |
| 用 SimNow 7x24 的 TradeDate 分今昨仓 | 它是虚拟交易日；今昨仓不一致只降级 warning，总持仓不一致才阻断对账 | 2026-11-04 |
| 用 `_chase_price` 处理用户 LIMIT 单 | LIMIT 必须原价提交，只有 MARKET/OPPONENT/LAST 才追价 | 2026-11-04 |
| 想给列表页恢复「86 个品种各订阅 md.tick / 20 频道拆连接」 | 列表页只订阅单频道 `md.quotes.batch`（tq_stream 0.4s 汇总、内容去重；SSE 精确白名单）；详情页仍用 `md.tick.{symbol}`+`md.bar.{symbol}`。新增批量频道不要改成前缀放行 | 2026-11-18 |
| 以为 `md.quotes.batch` 能给 LIVE 列表当主报价 | batch 固定 `source=tq`、`executable=false`；LIVE 下前端 `mergeTickQuote` 整条拒绝，列表权威价格仍靠 5s REST（CTP）。这是 F-80 预期，不是 bug | 2026-11-18 |
| 以为 tq_stream 订阅多周期/只订阅部分品种 | 2026-11-16 起只向 TQSDK 订阅 **quote + 1m**（当前 86 quote + 86 个 1m 序列，`--intervals` 只接受 1m）；3m/5m/15m/30m/60m/4h/day 全部由 1m 本地 session 聚合，不再有 86×4=344 个多周期订阅（K-03） | 2026-11-17 |
| 以为 maintenance 每天都会执行维护 | `RUN_AT=(16,30)` 每天 16:30 触发，但先 `is_trading_day`：非交易日整条跳过，日历不可用 fail-closed（K-04） | 2026-11-13 |
| 以为 lifecycle 清理 1m 主历史 | 只清 `data/bars/min1`（保留 7 天），`1m` 主历史不动；ops.md 的磁盘清理预期不成立（K-05/F-21） | 2026-11-06 |
| 以为对账失败阻断所有报单 | F-09=B：`_AccountRouter` 只阻断新开仓/非减仓；只减仓（平仓/撤单）在 `resync_complete` 后放行，resync 未完成仍拒（K-07） | 2026-11-13 |
| 以为改密后旧会话仍有效 | 代码 `token_version+1` 使旧 JWT 立即失效，`auth.py` docstring 已同步（K-06） | 2026-11-13 |
| 以为项目运行 Python 3.13 | 镜像/`pyproject.toml`/mypy/ruff 均为 3.12；AGENTS 技术栈 3.13 待修（K-02），CTP 必须 3.12 | 2026-11-06 |
| 以为 NewType 运行时会转换 Price/Quantity | 运行时不做转换；测试断言用 `Decimal(str(...))`，否则字符串/Decimal 比较失真 | 2026-11-07 |
| 以为 TTS 1009 只缺 ExchangeID | 实测 SHFE 今仓用 close='1' 两方向都 1009，改 close_today='3' 即成功；先查今昨 offset，勿重复补字段 | 2026-11-07 |
| 只缩 `_TEST_TIMEOUT` 加快 probe 单测 | 还有模块级 `_PROBE_COOLDOWN` + `_LAST_PROBE_END`；测试里一并 monkeypatch 冷却 | 2026-11-07 |
| `timeout_seconds` 调小但测试仍慢 | 实际等待下限受 `poll_interval` 支配（默认 0.2s），两者一起缩 | 2026-11-07 |
| 以为 CLOSE 只靠 `intent_key` 幂等就够 | **C2 冻结不变量**：同 `(instance_id, symbol, action=CLOSE, COALESCE(account_id,-1))` 的 `PENDING/EXECUTING/UNKNOWN` 不得并存。创建/执行 CLOSE 前必须先查 runtime 活动 CLOSE（IR 与 CODE 两条路径都要查）；存在则记 `CLOSE_IN_FLIGHT` 事件并跳过，**不得新建/不得 supersede 已发单旧 CLOSE**；DB 部分唯一索引只是最后兜底（重复平仓只会从这里漏出去） | 2026-11-17 |
| 让活动唯一索引 `IntegrityError` 冒泡 | `persist_intents` 先查同键活动行预检，再用 savepoint 捕获并发冲突：单条插入回滚、计入 `skipped`、写 `AuditLog(strategy.intent_active_conflict)` + `RiskEvent(INTENT_ACTIVE_CONFLICT)`，**不拖垮 supervisor**；“先落库后发单”顺序不变 | 2026-11-17 |
| 以为 CODE 沙箱 worker 会/应该自己发布 `trade.order` | worker 只回传 `actions` 声明，没有总线/凭证通道；父进程 `_consume_live_bars` 落库后才发单（断言见 `test_strategy_live_core.py`） | 2026-11-17 |
| 以为保存时静态校验已彻底拦住私有访问 | 运行时还有第二道防线：`private_access=true` → 实例 STOPPED + RiskEvent CRITICAL + STATE_INVALID + 删除运行态，**不重启**；新增 SDK 能力时两边都要维护 | 2026-11-17 |
| 以为 state API 的 `symbols` 来自 DB | 顶层元数据取 DB，`symbols` 优先 Redis（`source=redis`）；miss/损坏/异常才回源 DB（`source=db`），Redis 仅是缓存 | 2026-11-17 |
| 以为默认策略源码只在 `default_strategies.py` | 历史迁移 `b7d2e3f4a5b6` 内嵌的 `_TEMPLATE_CODE` 是旧快照，降级→升级重放时仍会用它 seed 历史副本，须保持当前 SDK 可运行（`test_default_strategy_migration` 只验证历史 revision）；当前新用户 seed 用 `TREND_ATR_CODE`，来源列/索引已由 `b0c1d2e3f4a5` 删除 | 2026-12-26 |
| 以为 `ctx.open` 不写 lots 就是 1 手 | 默认 `lots="risk"`，必须同时给 `stop_loss`，否则保存 422；固定手数要显式 `lots=N` | 2026-11-17 |
| 以为 `"{0.__class__}".format(ctx)` 能读私有属性 | `format/format_map` 调用已被策略 SDK 静态门禁拒绝（422 `SDK_PRIVATE_ACCESS`） | 2026-11-17 |
| 以为 LIVE 需要另写一套 runtime/gateway | SIM/LIVE 共用 `_run_live_loop` + runtime + OrderCommand + trade_gateway；差异只在 `strategy_live_gate`（启动权限/能力、执行前行情/对账门禁），不得在运行时写 SIM 专属分支 | 2026-11-17 |
| 以为能力门禁默认关闭、每次部署都要加 env | 2026-11-24 起 `settings.live_execution_capability` 默认 `PASS`；只有显式空/`FAIL` 才阻断。测试用 monkeypatch，不要改回空默认 | 2026-11-24 |
| 重启时保留 PENDING intent 或直接全部 CANCELLED | PENDING 一律 `CANCELLED/RESTART_DROPPED`；EXECUTING/UNKNOWN 必须查订单投影/撤单/收敛，无法确认保持 `UNKNOWN` 阻止重复开平仓 | 2026-11-17 |
| 以为 DRAINING 只阻止新信号就够 | 已 PENDING 的 OPEN 必须立即取消（CLOSE 保留），monitor 检测状态变化即 flush；否则旧账号仍会开仓 | 2026-11-17 |
| 只在有 bar 时刷新 Redis 当前态 | 无 bar 的收盘/夜盘段 90s TTL 会过期；monitor 每 10s 续写同一结构，`status` 取 DB 权威、`last_error` 写阻断原因 | 2026-11-17 |
| 想给 `SandboxProcess`/`build_sandbox_command` 恢复 worker 默认值 | `worker_module` 必须显式传（live CODE=`live_sandbox_worker`，回测/扫描=`backtest_sandbox_worker`），默认值会让漏传静默落到错误 worker 协议 | 2026-11-18 |
| 以为人工平仓「完成」只有一处入口 | `_finish(COMPLETED)` 由 `_maybe_complete`(:758) 与 `_plan` 的 `COMPLETED_EMPTY`(:806) 两处触发；新增「完成时」副作用必须放 `_finish` 内部（同事务），只改一处会漏掉另一半路径 | 2026-11-26 |
| 以为 `_advance` 的 deadline 分支总能兜底 | `_maybe_complete` 抛错会整段跳出 `_advance`，30 分钟 deadline 永远执行不到；且 `_defer` 把 `next_retry` 截断到 deadline → 过点后零退避热重试、永不转 MANUAL_REQUIRED。异常分支必须显式 `_escalate_deadline()` | 2026-11-26 |
| 以为 `roll_events.ts` 是换月时刻 | `ts` 是**换月交易日首根锚点**（有夜盘品种 = 前一自然日 21:00；无夜盘商品 = 09:00；金融 CFFEX = 09:30，09:25 集合竞价不生成；复用旧 CFFEX 09:00/09:25 ts 会纠正为 09:30），**仅用于价格校验与前端标记，不代表执行/成交时刻**。回测/实盘执行按 `trading_day_of(bar.ts)==trading_day_of(event.ts)` 取交易日首根 bar；按 `ts` 当根触发会差约 12 小时并产生约等于价差的单根假浮亏。触发条件只认交易日比较，不认 `bar.contract` 变化 | 2026-12-06 |
| 以为 `runtime_kind IS NULL` 还能回退其它 supervisor | B8-E 起 IR/CODE 之外（含 NULL）一律 `LEGACY_STRATEGY_RETIRED` 停止实例；live 只走 `_run_live_instance` 路径，LEGACY 不可启动/回测 | 2026-11-18 |
| 以为 `ctx.interval` 会返回 `1h` | 返回 STRATEGY_PLAN/Parquet 标准标签，**60 分钟是 `60m` 不是 `1h`**（`_interval_name`）；策略写 `ctx.bars(symbol, ctx.interval)` 时别名会触发「周期 '1h' 不在评估周期内」（默认策略 dry-run 曾因此保存失败）。改周期显示/扫描/报告统一 `1m/3m/5m/15m/30m/60m/4h/day` | 2026-12-05 |
| 给策略加保护单更新能力时想复用 `allow_strategy_managed` 布尔旁路 | 布尔旁路无实例/账号边界，策略可改任意策略单；必须用专用 `update_strategy_protective_order`（父进程注入 `spec.instance_id/account_id`、定位 `(instance,account,contract,symbol,kind)` 唯一、只 ARM/数量≤父单剩余、审计同事务），**不提供 `allow_strategy_managed`**，人工 API 对策略单仍 409 | 2026-12-05 |
| 以为 dry-run 自动能跑任何新 SDK 动作 | 新增 `PROTECTIVE_UPDATE` 后 dry-run 复用 live runtime 会 await 真实 service/DB，无账号即 `NO_ACCOUNT` FAIL（含该动作的 CODE 策略保存/启动被阻断）且 validation 进程尝试连 DB。`strategy_dry_run._DryRunCodeRuntime` 必须对 `PROTECTIVE_UPDATE` 做 no-op（不访问 DB/不写 protective/audit/risk/不因无账号 FAIL），并补「含 update_protective 的 dry-run 零副作用」用例 | 2026-12-05 |
| 给保护单缩量宽限用 `updated_at` 判断“新单/刚扩量” | 不行：trailing/策略高频改价会持续刷新 `updated_at`，部分平仓后保护单会被永久续期而不缩。只认 `created_at`（30s，缺失 fail-closed）；成交扩量单独写 Redis `{prefix}:protective:qty_expanded:<id>`（仅数量扩大、TTL=30+30s、读失败整批 deferred）。见 `protective_order_service._protective_order_within_new_order_grace` | 2026-12-06 |
| 在 fill_writer/manual_close/strategy_live_runtime 各自实现保护单缩量 | B-020 选定集中式：只在 `trade_gateway` 成功柜台快照后统一收敛，同一事务先 flat sweep 再缩量；逐成交/逐来源写会重复、乱序、放大 IO。手工单用账号快照、策略单用实例投影，`min` 仅执行期兜底 | 2026-12-06 |
| 新代码各自写 `ZoneInfo("Asia/Shanghai")` / 手算 +8 / `date(timezone('Asia/Shanghai', col))` | 统一走 `common/beijing_time.py`：`now_cst`/`to_cst`/`day_bounds_cst`/`sql_cst_date`/`trading_day_cst`；naive 一律按项目本地时间解释（不 +8），非 datetime fail-closed。B-021 已全仓收敛，禁止再保留本地时区副本/兼容常量；交易日规则只复用 `trading_calendar.trading_day_of` | 2026-12-06 |
| 想让 API 进程执行用户策略扫描 / 依赖 bwrap | 不允许：`api_dashboard`/`api_dashboard_e2e` 不加 `SYS_ADMIN`/`seccomp`；扫描只由 API 投递（`scan_dispatch` → `scan_client`），`backtest_worker` 的 `backtest_scan_consumer` 消费并在 bwrap 内执行（`run_sandboxed_scan`）。新增扫描/用户代码执行必须复用该链路，不得在 router 内 spawn 沙箱 | 2026-12-10 |
- CTP 认证失败 7/8 后当前 worker 仅 return，不主动重建；非服务窗口 4097 后可能 epoch 冻结、窗口恢复也不自愈（318 事件，2026-11-08）。需后续修复为强制重建 session/worker 或超时兜底重连，不能只靠上层 30s resync。
