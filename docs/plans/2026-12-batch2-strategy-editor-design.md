# 2026-12 批次 2 设计页：策略编辑器 R-01/R-03/R-09

> 状态：**IMPLEMENTED / PASS(SIM)（2026-12-03，2-A/2-B/2-C/2-D 全部完成；SIM/隔离栈验收，
> 无真实 CTP/实盘 T3）**；归属批次 2；不进入批次 3/4。实现记录、部署边界与残余项见 §15。
> 历史（设计期）：DESIGN（2026-12-02 修订：执行位置 D2 已按用户确认的 B 方向改为独立 validation worker；
> 待主 agent/用户确认后派发）。
> 真相源：代码与运行行为 > 测试 > 角色卡/本页（AGENTS.md #8）。本页是实现前 1 页设计，
> 闭环后由 product 沉淀永久教训并删除（git 历史保留）。
> 已读依据：`AGENTS.md`、`docs/agents/architect.md`、`docs/plans/2026-12-execution.md §5`、
> `docs/agents/architecture.md §1/§8/§10`、`current.md` R-01/R-03/R-09、`backend.md`/`frontend.md`
> 相关章节，以及下述实际代码（含 2026-12-02 为 D2/D3 复核补读的 `strategy_core.py`、
> `strategy_live_runtime.py`、`sandbox.py`、`sandbox_protocol.py`、`live_sandbox_worker.py`、
> `router/strategies.py`、`strategy_service.py`、compose、`backtest_worker.py` Redis 队列先例）。

## 1. 背景与目标

一句话：把策略详情编辑器统一为 CodeMirror 6、参数按 `PARAM_SCHEMA` 结构化编辑，并在保存/启动前
执行**真实 bwrap + 样例 bar + fake broker** 的分层 dry-run；失败 fail-closed，零交易副作用。

| 需求 | 本批交付 | 主要验收 |
|---|---|---|
| R-01 策略代码编辑器 | 详情/历史版本 CodeMirror；运行中只读；高亮/行号/缩进 | E12-2-01、E12-2-05 |
| R-03 参数/结算输入表单化 | 详情参数四类结构化、label、内联错误、结构化 payload；无 JSON 主路径 | E12-2-02、E12-2-05 |
| R-09 运行检查/dry-run | 分层 dry-run、真实 bwrap、样例模拟、fake broker、fail-closed、零副作用 | E12-2-03/04/06/07/08 |

## 2. 现状事实（实际阅读，不是推测）

| 事实 | 证据 |
|---|---|
| 保存只做**静态**校验：语法/import 白名单/敏感名/入口映射，不执行代码、不启动沙箱 | `strategy_sdk.validate_strategy_code`、`strategy_service._prepare_contract` |
| 创建/加版本在写库前完成契约校验；没有 dry-run 钩子 | `strategy_service.create_strategy`、`add_version` |
| 启动在权限/账号/LIVE 门禁通过后写 `STARTING`；没有运行检查 | `strategy_service.start_instance`（约 1474 行起） |
| bwrap 限制已存在：`--unshare-all/--unshare-net/--clearenv`、只读源码、uid 1000、rlimit、单事件超时 | `sandbox.py`、`live_sandbox_worker.py` |
| CODE worker 只回传声明动作 `actions`，没有发布 `trade.order` 的通道；父进程统一 ownership/发单 | `live_sandbox_worker.py`、`strategy_live_runtime.py` |
| `CodeLiveRuntime.evaluate_signal_bar` 在**没有 sandbox 时会退回父进程 replay**；dry-run 绝不能走该分支 | `strategy_live_runtime.py` 约 5112 行 |
| `load_live_spec` 可直接接受 plan/ir/code/entrypoints/params 快照，不依赖版本先落库 | `strategy_live_runtime.py` 约 241 行 |
| 详情页源码与历史版本预览仍是 `n-input type="textarea"` | `StrategyDetailView.vue` 约 1422、1828 行 |
| R-24 已有 `CodeEditor.vue`（CodeMirror 6）与 `StrategyParamForm.vue`，但详情页未复用；详情页自建参数渲染 | `components/CodeEditor.vue`、`StrategyParamForm.vue`、`StrategyDetailView.vue` |
| 详情页参数 schema 仍以 `schemaText` JSON 字符串保存/解析；字段错误只有页面级 `formError` | `StrategyDetailView.vue` 约 276、303、638 行 |
| 后端无 dry-run 端点/服务；仅 `POST /validate` 语法检查 | `router/strategies.py`、全仓 `rg dry_run`（策略域无） |
| **部署事实（P0）**：`api_dashboard` 容器无 `CAP_SYS_ADMIN`/`seccomp=unconfined`，实测 bwrap 报 `No permissions to create new namespace`；`strategy_core`/`backtest_worker` 已有该权限；开发 `app` 容器是 privileged（不能当生产方案） | `docker inspect devcontainer-api_dashboard-1`、`docker exec ... bwrap --unshare-all ...`、compose 215/252 行 |
| 需求状态：R-01/R-03/R-09 均 `PARTIAL`；R-09 已确认按完整方向、`PASS(SIM)`、不要求真实 T3 | `current.md` |

### 2.1 2026-12-02 为 D2/D3 复核补读的事实（决定架构边界）

| 事实 | 证据 |
|---|---|
| `strategy_core` 是 **live supervisor**：从 PG 加载活动实例，长驻每实例 live 循环，订阅 `md.bar.*`，走 DB outbox/ownership/恢复/发单语义 | `strategy_core.py` 模块 docstring、`StrategySupervisor._run`、`_run_live_instance` |
| `strategy_core` 同时持有 **DB/Redis** 连接；账号凭证由 DB 的 `trade_accounts` 间接取得（父进程不把 env/fd 传入 bwrap） | `strategy_core.py` imports、`ProcessBase.start`、compose `strategy_core` 段 |
| `strategy_live_runtime.py` 自身声明“只服务 replay/sandbox，不启动生产 supervisor，不连接 Redis/CTP/trade_gateway”；其 imports 无 DB/Redis/CTP | 该文件模块 docstring 与 imports |
| `CodeLiveRuntime` 的 bwrap 启动/单事件执行已经集中：`start_code_sandbox` 构造 `SandboxProcess`，`evaluate_signal_bar` 发 `bar` 消息；父进程不执行用户 CODE（除非显式走无 sandbox 的 replay 分支） | `strategy_live_runtime.py` 5043–5143 |
| `CodeLiveRuntime._sandbox_init_payload` 会把构造时的 `_bars` 历史灌入 worker；dry-run 若直接传样例 bars 会泄漏未来 bar，需要薄覆盖 history 注入 | `strategy_live_runtime.py` 5083–5110 |
| `live_sandbox_worker` 只回传声明动作 `actions`，不发布 `trade.order`；协议为 stdin/stdout JSONL（init/bar/fill/stop） | `live_sandbox_worker.py` main/handle_bar |
| `backtest_worker` 已有 **Redis List（LPUSH+BRPOP）+ 心跳 + 孤儿巡检** 的独立进程先例 | `processes/backtest_worker.py`、`backtest_service.enqueue` |
| `POST /validate` 唯一前端调用方是 `StrategyDetailView.vue:589`（详情页“运行检查”按钮）；向导使用的是 `/plan/validate`、`/ir/validate`，不是 `/validate` | `frontend/src/views/StrategyDetailView.vue`、`frontend/src/api/strategies.ts` |
| `api_dashboard` compose 段**没有** `cap_add: SYS_ADMIN`/`seccomp=unconfined`；`strategy_core`/`backtest_worker` 有 | `.devcontainer/docker-compose.devcontainer.yml` 188–330 |
| 架构规则：模块化单体，只有确实需要独立生命周期的入口才拆进程；processes 只做组合根，新增逻辑不得堆进 processes | `docs/agents/architecture.md §1/§2` |

## 3. 不变量（逐条可检验）

- **INV-B2-01 单一代码编辑器**：详情源码编辑与历史版本预览只能使用 CodeMirror 6（`.cm-editor`），
  不得存在源码 `textarea`；高亮/行号/缩进由组件提供。
- **INV-B2-02 只读边界**：存在运行中实例（STARTING/RECOVERING/RUNNING）时版本只读；历史版本预览只读；
  只读状态必须能**动态切换**（不能只在初始化时生效）。
- **INV-B2-03 参数四类结构化**：`PARAM_SCHEMA` 按 number（含 int/float 校验区分）、boolean、enum、text
  渲染结构化控件；参数值表单只显示 label，不显示内部 key。
- **INV-B2-04 内联错误**：非法参数值在对应字段内联显示中文错误，不再只靠页面级错误；保存前阻断。
- **INV-B2-05 结构化 payload**：保存/运行检查提交的 `params`、`params_schema` 是结构化对象；
  不得恢复裸 JSON 文本框作为主路径，不得把 JSON 字符串塞进 `params`。
- **INV-B2-06 快照一致**：保存 `prepared`、落库 `version`、dry-run 输入使用同一份
  plan/ir/code/entrypoints/params_schema/params；启动使用版本冻结快照 + 实例 `runtime_config`。
- **INV-B2-07 触发点**：创建/加版本在**写库前**、启动/批量启动在写 `STARTING` 前执行 dry-run；
  失败不产生版本、不进入 `STARTING`、不冻结 `risk_limits`。
- **INV-B2-08 CODE 只在 bwrap**：用户 CODE 只在真实 bwrap worker 内执行；父进程不得 `exec`/`load_code_entrypoints`
  执行用户代码；dry-run 不得走 `CodeLiveRuntime` 的父进程 replay 分支。
- **INV-B2-09 沙箱硬边界**：bwrap 内无网络、无 DB/Redis/CTP 凭证、只读源码、`uid/gid 1000`、
  `cap-drop ALL`、rlimit、启动/单事件/总预算超时；参数与生产 live 沙箱同源。
  validation 父进程只持验证 Redis 通道，不持 DB/CTP（见 INV-B2-23）。
- **INV-B2-10 零副作用**：任何 dry-run 路径不写 `trade.order`、`strategy_order_intents`、orders、positions、
  protective_orders；不写生产运行态 Redis；不生成回测 run/report；不改变 live ownership/发单语义。
- **INV-B2-11 fail-closed**：静态/沙箱/样例模拟任一层失败、超时、不可用、超限、并发过载，一律拒绝保存/启动；
  禁止跳过、禁止降级、禁止父进程兜底。
- **INV-B2-12 不可用明确报错**：bwrap 缺失/无命名空间权限返回 `STRATEGY_DRY_RUN_UNAVAILABLE`；
  不得把“检查不可用”当通过，也不得静默回退旧校验。
- **INV-B2-13 LIVE 门禁不被绕过**：dry-run 失败绝不启动 LIVE；dry-run 通过也不替代现有 LIVE
  权限/能力/账号/对账门禁。
- **INV-B2-14 样例确定性**：样例 bar 固定品种/周期/时间/OHLC/`final=true`，不依赖实时行情/网络；
  样例不可构造（品种元数据缺失等）明确失败。
- **INV-B2-15 有界资源**：代码/请求大小、样例规模、并发数、总耗时均有上限；超时终止 worker 并回收。
- **INV-B2-16 原子性**：dry-run 在长耗时阶段不持有写锁；任何失败无残留版本/`STARTING`/`risk_limits`；
  重复保存/启动可重试且幂等。
- **INV-B2-17 旧调用兼容**：新增 `/dry-run` 不破坏旧前端/外部调用；`POST /validate` 按
  INV-B2-26 处理（默认删除；确认外部调用才 `deprecated` 保留）；错误体沿用
  `{code,message,path?,context}`。
- **INV-B2-18 单一实现/删除旧路径**：无第二套 dry-run、无第二套参数渲染分支、无隐藏旧入口；
  旧 textarea/旧“仅语法检查”UI 兜底与旧断言同步删除。
- **INV-B2-19 独立进程隔离**：dry-run 在独立 `strategy_validation` 进程执行；该进程不得
  import/连接 DB、CTP、trade_gateway、交易账号凭证，不得写交易/运行态表或生产运行态 Redis；
  只允许读写验证命名空间。`strategy_core` 不新增 dry-run 模式/命令/分支。
  **文件系统边界**：容器只挂 `../backend:/workspace/backend`，不挂仓库根——`Settings` 会从
  `backend/src/futures_trading/common/settings.py` 回溯到 `/workspace/.devcontainer/.env`，
  挂仓库根会使该进程读到 JWT/加密密钥/Redis 默认密码，绕过 Redis ACL 隔离。
- **INV-B2-20 单一 dry-run 实现**：全仓只有一个 `strategy_dry_run.run_dry_run` 编排入口、
  一套 `dry_run_samples`、一套 bwrap/worker 协议；API、保存/启动门禁、worker、测试全部调用它，
  不得在 router/worker/client 复制执行逻辑。
- **INV-B2-21 API 不执行用户代码**：`api_dashboard` 不增加 `SYS_ADMIN`/`seccomp=unconfined`；
  API 只做鉴权、版本快照读取、投递、等待、错误映射；任何失败都不得回退 API 本地执行。
- **INV-B2-22 传输有界**：请求/响应大小、Redis key TTL、队列长度、并发数、总耗时、启动/单事件
  超时均有上限；超限分别返回 413/429/503/504，禁止无限排队/无限等待。
- **INV-B2-23 无业务凭证/不泄密**：validation 容器环境变量白名单，无 `DATABASE_URL`、无
  `CTP_*`/`TTS_*` 业务凭证；用户源码/参数不写入日志、不落盘；Redis 中源码请求 key 短 TTL，
  处理完即删或过期。
- **INV-B2-24 协议版本化**：请求/响应均带 `schema_version`；API 与 worker 版本不匹配时
  fail-closed（503），不得按旧字段猜测或把缺字段响应当 PASS。
- **INV-B2-25 可观测**：validation worker 心跳、队列积压、处理耗时、失败码可查；请求丢失/
  超时/worker 崩溃必须显式失败，禁止静默丢弃或把“无响应”当通过。
- **INV-B2-26 旧入口删除**：`POST /api/strategies/validate` 在前端运行检查切换到 `/dry-run`
  后，确认无外部调用方即删除（路由 + 前端方法 + 测试）；若主 agent 确认必须保留，只能标
  `deprecated` 且仅做静态语法检查，不得再被前端当作运行检查。
- **INV-B2-27 部署栈验收**：E2E 必须打到真实 `api_dashboard` + `strategy_validation` 栈，
  证明“API 无 bwrap 权限仍能 dry-run PASS、validation 有 bwrap 权限”；只在 privileged `app`
  容器跑 pytest 只能证明 worker 边界，不能作为 R-09 部署验收。

## 4. 关键决策

### D1 dry-run API 形状

新增 `POST /api/strategies/dry-run`，同时被保存/启动门禁内部复用。请求支持两种互斥输入：

- **已保存版本**：`{"strategy_id": "...", "version": 3}`；服务端按 owner/admin 鉴权读取版本快照。
- **草稿**：`{"mode": "CODE|IR", "plan": {...}, "ir": {...}, "source_code": "...", "code": {"entrypoints": {...}}, "params_schema": {...}, "params": {...}, "runtime_config": {...}}`；
  用于详情页“运行检查”和保存前检查，不落库；`runtime_config` 可省略，由 PLAN 推导。
- **启动门禁内部调用**：除版本快照外，额外带实例 `runtime_config`、`initial_capital`（资金切片）、
  将冻结的 `risk`；这些字段来自实例/版本只读快照，不接受 HTTP 任意覆盖（显式 `/dry-run` 不传实例 id）。

两者同时出现 → 422 `DRY_RUN_INPUT_CONFLICT`；草稿缺契约字段 → 422 现有契约错误码。

**B1 传输边界**：已保存版本的 DB 读取/owner 鉴权只发生在 API；API 把解析后的完整快照
（kind/plan/ir/source_code/entrypoints/params_schema/params/runtime_config）放进请求 payload，
validation worker **不接收 strategy_id/version 去读 DB**，也不持 DB 凭证。这样同一 dry-run service
既能服务草稿，也能服务已保存版本，避免 worker 引入数据库依赖。

### D2 执行位置（**2026-12-02 用户已确认 B 方向；推荐 B1**）

**结论：B1 —— 新增独立 `strategy_validation` 进程（同镜像、无公开端口、Redis 请求/响应），
dry-run 在该进程内执行；`api_dashboard` 不获得 bwrap 权限。**

选择理由（逐条对应问题 1/3）：

1. **职责不匹配**：`strategy_core` 是 live supervisor，生命周期由 PG 活动实例驱动，主循环同时承担
   行情选源、ownership、outbox、恢复、发单。交互式 dry-run 是一次性、用户可触发、可被滥用的请求；
   把命令通道塞进 supervisor 会让实时交易进程承担非交易负载。
2. **凭证/爆炸半径**：`strategy_core` 持 DB/Redis 并可通过 DB 取交易账号；用户可控代码虽在 bwrap，
   但 dry-run 编排/父进程仍在该容器。validation 进程只持验证 Redis 通道，不持 DB/CTP，
   即使被攻破也不直接接触交易账号。
3. **资源隔离**：dry-run 叠加 bwrap 内存/CPU，若与 live 实例共享 4g/4cpu 容器和事件循环，可能拖慢
   实盘；独立容器可单独限 mem/cpus/pids，并限制并发 2。
4. **生命周期/运维**：validation 可独立重启、限流、停用；supervisor 崩溃不应由 dry-run 触发，
   dry-run 失败也不应影响 live。
5. **符合架构规则**：`architecture.md §1` 允许“确实需要独立生命周期的入口”拆进程；新增的是
   同镜像进程 + 现有 Redis，不是新 HTTP 微服务/新中间件，符合 INV-ARCH-17。

**拒绝 A（reuse `strategy_core`）**：需要改 supervisor 主循环/命令通道，增加 live 进程代码膨胀与
故障面；违反“processes 不新增业务逻辑”的迁移方向；无法独立限流/重启；凭证边界最差。**不采用**。
（若未来强行复用同一 binary，唯一可接受形态是**独立入口模式** `python -m strategy_core --validate-worker`
而不是在 `StrategySupervisor._run` 里加 dry-run 分支；但本批仍不采用，因为它与 live 共享 DB/CTP 凭证容器。）

**拒绝 B2（sidecar/UDS）作为默认**：当前 compose 无服务网格，sidecar 需共享卷 + 自定义 UDS 协议，
跨容器生命周期耦合，收益仅是“worker 不持 Redis 凭证”；该收益可用 ACL/独立 Redis DB 达成。
若 ops 明确要求 validation 进程不得持任何业务中间件凭证，则 B2 升级为备选（见 §12 待确认 #1）。

**拒绝“API 内短命子进程”**：每次请求启动 Python + import + 沙箱，延迟与并发不可控，无心跳/观测；
validation 必须常驻消费队列。

**历史评估（2026-12-02 前，保留）**：

> 推荐 **A：给 `api_dashboard` 增加与 `strategy_core`/`backtest_worker` 相同的
> `cap_add: SYS_ADMIN` + `seccomp=unconfined`**，dry-run 在 API 进程内同步执行 bwrap。理由：改动最小、
> 复用现有 `SandboxProcess`、请求内可同步 fail-closed；风险是公网 API 进程获得命名空间权限。
>
> 备选 **B：新增独立 `strategy_validation` 进程/容器 + Redis 请求-响应**，API 不持沙箱权限；代价是新进程、
> compose 服务、超时/重启/队列语义，超出本批最小范围。
>
> **不采用**：API 无权限时直接父进程执行、跳过检查、把不可用当通过；也不把开发 `app` 容器的 privileged
> 当作生产方案。若 A/B 均未获批准，2-B 记 **BLOCKED**，不得判 R-09 DONE。

> 该历史评估的 A 已被用户 2026-12-02 的 B 决策取代；B 的“代价”由本修订通过“复用执行库、
> 只新增薄传输层”收敛，不再视为超出范围。

### D3 CODE/IR 执行策略（**2026-12-02 细化：共享执行，不建第二套运行时**）

- **CODE（在 validation 进程内）**：新增 `trading/application/strategy_dry_run.py` 内
  `_DryRunCodeRuntime(CodeLiveRuntime)` 子类，**只覆写 `_sandbox_init_payload` 使 worker 初始
  `history=[]`**（防止未来 bar 泄漏）；其余全部复用父类：
  `start_code_sandbox()` 启动真实 bwrap（`SandboxProcess` + `live_sandbox_worker`）、
  `register_bar`/`advance_to`/`evaluate_signal_bar`/`on_execution_bar`/`execution_window` 驱动；
  fake broker 在 execution bar 以 `bar.open` 全量成交，仅调用 runtime 已有
  `apply_execution_fill`/`apply_fill`，不实现第二套撮合/订单状态机；
  `drain_events()`/`drain_intents()` 中 `severity=ERROR`、`STATE_INVALID`、`INTENT_REJECTED`、
  私有访问、非法 action 等视为失败。
  **不修改** `strategy_live_runtime.py`/`strategy_core.py`/ownership/发单语义。
  若实现发现必须复制父类驱动序列，应停回 architect，优先提取只读 helper 而不是复制。
- **IR（在 validation 进程内）**：IR 是受信 DSL，生产也在父进程执行；dry-run 使用
  `IrLiveRuntime.replay()` 在内存中短模拟，不启动 bwrap、不写库；失败判定看 replay 事件中的
  错误/拒绝。validation 进程已隔离，IR 在该进程父进程执行不接触 DB/CTP。
  文档与响应必须标注 IR/CODE 差异，不宣称两者等价。
- **单一实现证明清单（reviewer/test 可执行）**：
  - `rg "def run_dry_run"` 只有 1 处；`rg "dry_run_samples"` 只有 1 套实现。
  - `rg "build_sandbox_command|SandboxProcess\\("` 只允许 `sandbox.py`、`strategy_live_runtime.py`；
    dry-run/validation 代码不得直接构造 bwrap argv 或 `SandboxProcess`。
  - `rg "live_sandbox_worker|LIVE_CODE_WORKER_MODULE"` 只经 runtime 常量引用。
  - `processes/strategy_validation.py` 不得 import `strategy_core`、`strategy_live_store`、
    `strategy_service` 的写函数、`trade_gateway`、broker/CTP 模块。
  - `git diff -- strategy_core.py` 为空（本批不允许改 live supervisor）。
  - spy 测试：dry-run 必须调用 `CodeLiveRuntime.start_code_sandbox/evaluate_signal_bar` 与
    `IrLiveRuntime.replay`，证明没有另起执行路径。

### D4 分层结果

每次 dry-run 固定先做**最小启动层**（静态 + worker `ready` + 空/单 bar 短跑），再做**短样例模拟层**
（多品种/多周期 + fake broker）。两层分别返回 `ok/code/message/duration_ms`；任一层失败即整体失败。
`sample_profile=minimal` 只跑最小层（测试/快速检查），保存/启动门禁固定 `default`。

### D5 fake broker 与基本风控

- fake broker 只做确定性撮合（execution bar `open` 全量成交），不连 CTP/网络，不产生真实订单。
- 基本风控读取版本 `params.risk`（`parse_risk_config` 已存在），用样例价格/合约乘数/样例资金切片估算
  symbol/total 保证金占比；超过阈值返回 `RISK_DENIED` 并整体失败。响应与证据标注 `simulated=true`：
  **这是样例级基本检查，不承诺与生产 R-10 数值等价；生产 R-10 链路不变**。
- ownership 复用运行时已测试的 intent book 语义（同 symbol 单一 ownership、跨 rule 冲突拒绝）。

### D6 样例数据

- `default`：取 PLAN universe 前 2 个品种；取 evaluation 前 2 个周期 + execution 周期；每组合 24 根；
  固定起始 `2026-01-05 09:00`（本地 naive，遵容器时区约定），确定性 OHLC/volume，`final=True`，
  `contract=<symbol>2601`。
- `minimal`：1 品种 × execution 周期 × 0/1 根，仅验证 worker 启动/退出。
- 不接真实行情；品种/合约元数据不可用 → `DRY_RUN_SAMPLE_UNAVAILABLE`，fail-closed。

### D7 缓存

v1 **不做缓存**。每次保存/启动都真实跑 dry-run，保证“沙箱不可用”不会被旧 PASS 绕过。若后续性能证据
不足，再评估内容哈希 + 短 TTL 缓存；届时必须单独过架构评审，且缓存命中仍要能发现 bwrap 不可用。

### D8 前端复用

详情页保存 payload 与“运行检查”payload 抽同一 `buildVersionPayload()`；参数渲染统一走
`StrategyParamForm`（详情页不再自建一套控件分支）；`CodeEditor` 支持动态 `readonly` 与测试 id。
参数 schema 状态改为对象（`version.params_schema`），删除 `schemaText` JSON 字符串作为编辑/解析路径。

## 5. API 契约

### 5.1 请求

```json
POST /api/strategies/dry-run
{
  "strategy_id": "s-...",          // 与草稿互斥
  "version": 3,
  "mode": "CODE",                 // 草稿必填
  "plan": { "...": "..." },
  "ir": null,
  "source_code": "from futures_trading.strategy_sdk import Strategy\n...",
  "code": { "entrypoints": { "main": "MainRule" } },
  "params_schema": { "fast": { "type": "int", "label": "快线周期", "default": 10 } },
  "params": { "fast": 10, "risk": { "...": "..." } },
  "runtime_config": null,         // 可选；省略由 PLAN 推导，启动门禁用实例冻结值
  "sample_profile": "default"     // default|minimal，默认 default
}
```

### 5.2 成功响应（200）

```json
{
  "ok": true,
  "verdict": "PASS",
  "layers": {
    "static": { "ok": true, "duration_ms": 8, "warnings": [] },
    "sandbox": { "ok": true, "worker_started": true, "empty_run_ok": true, "duration_ms": 420 },
    "simulation": {
      "ok": true, "bars": 96, "symbols": ["rb", "hc"], "timeframes": ["1m", "15m"],
      "intents": 2, "fills": 2, "rejected": 0, "duration_ms": 610
    }
  },
  "actions": [
    { "symbol": "rb", "rule_id": "main", "action": "OPEN", "direction": "LONG",
      "quantity": "1", "status": "EXECUTED", "reason": "breakout", "intent_key": "..." }
  ],
  "logs": [{ "level": "INFO", "message": "..." }],
  "errors": [],
  "duration_ms": 1038,
  "sample": {
    "profile": "default", "simulated": true,
    "symbols": ["rb", "hc"], "timeframes": ["1m", "15m"],
    "contracts": ["rb2601", "hc2601"], "bars": 96
  }
}
```

### 5.3 失败响应

统一错误体 `{"detail":{"code","message","path?","context"}}`；`context` 至少含
`verdict=FAIL`、`layer`、`layers`、`actions`、`logs`、`errors`、`duration_ms`、`sample`：

| HTTP | code | 含义 |
|---|---|---|
| 422 | `STRATEGY_DRY_RUN_FAILED` | 静态/沙箱/模拟层失败（语法、import、敏感名、入口、异常、非法 intent、ownership、风控拒绝等） |
| 413 | `STRATEGY_DRY_RUN_TOO_LARGE` | 源码/plan/params 超过大小上限 |
| 429 | `STRATEGY_DRY_RUN_BUSY` | 并发 dry-run 已满，拒绝而非无限排队 |
| 503 | `STRATEGY_DRY_RUN_UNAVAILABLE` | bwrap 缺失/无命名空间权限/worker 未启动/Redis 不可用/协议版本不匹配；不得降级 |
| 504 | `STRATEGY_DRY_RUN_TIMEOUT` | 启动/单事件/总预算超时，worker 已终止 |
| 404 | `STRATEGY_NOT_FOUND` | 已保存版本不存在或无权访问（不泄露存在性） |
| 422 | `DRY_RUN_INPUT_CONFLICT` / 现有契约码 | 输入二选一冲突、模式非法、缺 PLAN/IR/entrypoints |

`errors` 每项：`{ "layer", "code", "message", "symbol?", "rule_id?", "bar_ts?" }`，message 中文可读，
不得包含凭证、绝对路径或完整源码。

### 5.4 触发矩阵

| 操作 | 触发位置 | 输入 |
|---|---|---|
| `POST /api/strategies` 创建 | `_prepare_contract` 成功后、写库前 | `prepared` 快照 |
| `POST /api/strategies/{id}/versions` 加版本 | 同上 | `prepared` 快照 |
| `POST /api/strategies/instances/{id}/start` | 账号/LIVE/配额门禁后、写 `STARTING` 前 | 版本冻结快照 + 实例 `runtime_config` + 将冻结的 risk |
| `POST /api/strategies/{id}/start` 批量 | 逐个实例同上 | 同上 |
| 显式 `/dry-run` | 请求内 | 已保存版本或草稿 |

### 5.5 上限与超时（建议值，待确认）

- 源码 ≤ 256 KiB；plan/params JSON ≤ 64 KiB；样例 default ≤ 2 品种 × 2 评估周期 + 1 执行周期 × 24 根。
- 总预算 20s、worker 启动 10s、单事件 5s；validation 全局并发信号量 2；排队等待 1s 后返回 429。
- 前端保存/启动/运行检查使用 `LONG_REQUEST_TIMEOUT_MS`（60s），后端总预算更短，避免前端先超时。
- **传输层（B1）**：Redis 请求/响应 key TTL 90s（源码请求 key 可 60s），处理完删除；队列最大长度 16，
  超过直接 429 `STRATEGY_DRY_RUN_BUSY`；请求/响应 JSON ≤ 512 KiB；响应带 `schema_version`，
  API 校验失败按 503 处理，不透传 worker 堆栈/路径/凭证。

### 5.6 保存/启动错误映射

- 保存失败：不创建策略/版本，返回 422/503/504；调用方可写 `audit_log`（仅审计，不含代码/凭证），
  **不写**交易/运行态表。
- 启动失败：实例保持 `STOPPED`，不写 `STARTING`、不冻结/改写 `risk_limits`；可写
  `strategy.start_rejected` 审计（现有模式）。
- 显式 `/dry-run` 本身**不写任何业务表/生产运行态 Redis**；B1 仅写 validation 命名空间的临时
  请求/响应 key（短 TTL、处理完删除），不写 `md.*`/实例运行态/outbox/ownership key。

## 6. 影响面与改动顺序

### 6.1 模块/文件级“复用 vs 新增 vs 删除”（B1 口径）

| 文件/模块 | 处理 | 说明 |
|---|---|---|
| `sandbox.py`（`SandboxProcess`/`SandboxLimits`/`SandboxUnavailable`/`build_sandbox_command`/`sandbox_preexec`） | **复用，不改** | validation 进程也调用同一构造；禁止复制 bwrap argv/rlimit/uid/clearenv |
| `sandbox_protocol.py`（`bar_to_payload`/`bar_from_payload`/`FillOrder`） | **复用，不改** | 样例 bar 与 worker 协议同源 |
| `processes/live_sandbox_worker.py`（`LiveCodeWorker`/`main`） | **复用，不改** | 作为 bwrap 内 worker module；dry-run 不新增 worker 分支 |
| `trading/application/strategy_live_runtime.py`（`load_live_spec`/`CodeLiveRuntime`/`IrLiveRuntime`/常量） | **复用，尽量不改** | dry-run 子类只覆写 history 注入；如必须改，只能提取只读 helper 并回 architect |
| `trading/application/strategy_dry_run.py` | **新增** | **唯一** dry-run 编排：静态层、CODE 驱动、IR replay、fake broker、layers/errors/actions/logs、错误码 |
| `trading/application/dry_run_samples.py` | **新增** | **唯一** 确定性样例 bar/profile；不接行情 |
| `backend/src/futures_trading/validation_protocol.py` | **新增** | 跨进程纯协议（同 `sandbox_protocol.py` 定位）：key 命名、请求/响应 dataclass、`schema_version`、TTL/大小/并发上限；client/worker/test 共用；不 import application/DB/Redis |
| `trading/infrastructure/validation_client.py` | **新增** | Redis adapter：API 侧投递/等待/清理/超时；不执行用户代码、不 import runtime |
| `trading/application/strategy_dry_run_gate.py` | **新增** | 保存/启动门禁：取快照 → 注入的 client → 错误映射；client 默认由组合根注入 infrastructure 实现，测试注入 fake；service 只调用此入口 |
| `processes/strategy_validation.py` | **新增** | 常驻 worker host：Redis 队列 + `asyncio.Semaphore(2)` + 总预算看门狗 + 心跳 + `run_dry_run`；不 import DB/CTP/trade_gateway/supervisor |
| `processes/strategy_core.py` | **零改动** | 不新增 dry-run 命令/模式；`git diff` 必须为空 |
| `trading/application/strategy_service.py` | **改调用点** | `create_strategy`/`add_version` 写库前调 gate；`start_instance` 只读 preflight 调 gate、短写事务重检；不复制执行逻辑 |
| `trading/application/strategy_live_store.py`/`strategy_live_service.py`/`order_outbox` | **不 import** | validation/dry-run 不得接触 ownership/outbox/发单落库 |
| `trading/router/strategies.py` | **改** | 新增 `POST /dry-run`；`/validate` 按 §10 删除/降级 |
| `frontend/src/api/strategies.ts` | **改** | 新增 `dryRun()`；删除 `validate()`（确认后） |
| `frontend/src/views/StrategyDetailView.vue` | **改** | 运行检查改 `/dry-run`，展示 layers/actions/logs/errors；保存/启动错误映射 |
| `frontend/src/components/CodeEditor.vue`/`StrategyParamForm.vue`/`lib/paramsSchema.ts` | **复用/增强** | 2-A 已推进；不新增第二套编辑器/参数渲染 |
| `.devcontainer/docker-compose.devcontainer.yml` | **新增 service，`api_dashboard` 不动** | 见 §6.2 |
| DB/迁移 | **无 schema 变更** | dry-run 不落业务表 |

### 6.2 部署边界（B1）

- **`api_dashboard`**：保持现状，**不**加 `cap_add: SYS_ADMIN`、**不**加 `seccomp=unconfined`。
- **`strategy_validation`**：同镜像新服务；`user: "0:0"`、`cap_add: [SYS_ADMIN]`、
  `security_opt: [seccomp=unconfined]`；`mem_limit`/`cpus`/`pids_limit` 与 `strategy_core` 同量级
  （默认 4g/4cpu/8192，可 env 覆盖）；`depends_on: redis`（不依赖 db）；
  `environment` **只**显式给 `TZ=Asia/Shanghai`、`PYTHONPATH=src`、`REDIS_URL`（指向验证专用
  Redis/DB，供 `ProcessBase` 心跳与队列使用）；**不得** `env_file: [.env]`（避免把 DB/CTP 凭证注入）；
  无 `ports`；`restart: unless-stopped`；command 指向 `futures_trading.processes.strategy_validation`。
- **`strategy_validation` / `strategy_validation_e2e` 文件系统**：只挂
  `../backend:/workspace/backend:delegated`，**不挂仓库根** `..:/workspace`，也不挂
  `.devcontainer/.env`。原因：pydantic `Settings` 的 `_default_env_file()` 按源码位置回溯到
  `/workspace/.devcontainer/.env`；挂仓库根会让 validation 容器读到 JWT/会话密钥、
  `SETTINGS_ENCRYPTION_KEY`、Redis 默认密码等业务密钥，绕过 validation Redis ACL。
  `backend` 内已含所需全部资产：`PYTHONPATH=src`（进程与沙箱源码 `SANDBOX_SOURCE=backend/src`）、
  `backend/data`（若需沙箱数据挂载）、`backend/config`、`common/instrument_catalog.json`；
  dry-run 样例数据由 `dry_run_samples` 进程内构造，不依赖 frontend/scripts/docs。
- **API 端投递 URL**：`api_dashboard` **必须显式配置 `VALIDATION_REDIS_URL`**（validation ACL 用户），
  validation client 只连该 URL；**为空即 fail-closed**（`STRATEGY_DRY_RUN_UNAVAILABLE`），
  **不回退 `REDIS_URL`、不在 API 本地执行用户代码**。worker 使用 `REDIS_URL`（同一 validation ACL 用户），
  两套变量互不复用，避免连接配置漂移。
  **〔实现修订，2026-12-03：原设计写“默认回退 `REDIS_URL`”，与代码/ops 的 fail-closed 口径不符，
  已覆盖为必填；历史表述见 git。〕**
- **Redis 通道**：validation 使用独立 ACL 用户，只允许
  `{prefix}:validation:*` 与 `{prefix}:proc:strategy_validation:*`，命令白名单仅
  `GET/SET/DEL/EXPIRE/LPUSH/BRPOP/LREM/LRANGE/LLEN` 及连接握手所需命令（无 `+@all`/`FLUSHALL`）；
  ACL 由 `scripts/dev/redis_acl_entrypoint.sh` 从环境变量生成（只写 SHA-256，不落明文、不进日志）。
  **〔实现确认，2026-12-03：ACL 已落地（生产与 E2E 各自前缀/用户），不再使用“独立 DB + 弱隔离”兜底；
  历史表述见 git。〕**
- **源码传输**：plan/ir/code/params 随请求经 Redis 传递；请求 key TTL 60–90s，worker 读取后
  处理完删除；不写磁盘、不进日志、不进审计正文。

**Redis 请求/响应协议（v1，key 前缀 `{redis_key_prefix}:validation:`）**：

| key | 类型 | 写入方 | 语义 |
|---|---|---|---|
| `validation:req:{request_id}` | string(JSON) | API | 完整请求快照（含 code/plan/params），TTL 60s |
| `validation:jobs` | list | API | `LPUSH request_id`；worker `BRPOP` |
| `validation:resp:{request_id}` | string(JSON) | worker | 完整结果/错误，TTL 90s |
| `validation:processing` | list | worker | `BRPOPLPUSH`/`LMOVE` 可选；崩溃后启动清理（v1 可先不做，靠 TTL+API 超时） |

心跳复用 `ProcessBase` 的 `{redis_key_prefix}:proc:strategy_validation:hb`，不另造 key。

流程：
1. API 鉴权 + 读版本快照（如需）→ 生成 `request_id` → `SET req` → `LPUSH jobs` →
   轮询 `GET resp`（50ms 间隔）至总预算 20s。
2. worker `BRPOP jobs` → `GET req` → 校验 `schema_version`/大小/字段 → 获取信号量（并发 2）→
   `run_dry_run` → `SET resp` → `DEL req` → 释放信号量。
3. API 读到 resp → 校验 `schema_version`/大小 → `DEL resp` → 映射 HTTP 响应；超时/缺失 → 504；
   Redis 异常 → 503。API 进程关闭时未清理的 key 由 TTL 兜底。
4. 队列长度 `LLEN jobs` > 16 → 429，不无限入队；worker 只消费本前缀，不读写 `md.*`/实例运行态。
5. 信任边界：worker 不信任 API payload（二次校验 schema/大小/入口）；API 不信任 worker 响应
   （校验类型/版本/大小，异常按 503，不把半截 JSON 当 PASS）；worker 无公开端口，只由 Redis 队列驱动。

### 6.3 历史影响面表（2026-12-02 前 A 方案口径，保留）

| 层 | 文件/接口 | 改动 | 顺序 |
|---|---|---|---|
| 部署 | `.devcontainer/docker-compose.devcontainer.yml`（`api_dashboard`） | P0 决策 A：增加 `cap_add: SYS_ADMIN` + `seccomp=unconfined`；决策 B 则新增 validation 进程 | 1（决策后） |
| 后端 | 新增 `trading/application/strategy_dry_run.py` | 静态层、CODE 驱动、IR replay、fake broker、结果对象、错误码 | 2 |
| 后端 | 新增 `trading/application/dry_run_samples.py` | 确定性样例 bar/profile | 2 |
| 后端 | `trading/application/strategy_service.py` | `create_strategy`/`add_version` 写库前调用；`start_instance` 拆只读 preflight + 短写事务 | 3 |
| 后端 | `trading/router/strategies.py` | 新增 `POST /dry-run`；错误映射；`/validate` 保留 | 3 |
| 后端 | `trading/application/strategy_live_runtime.py` | **不改**；dry-run 子类只读复用 | — |
| 后端 | DB/迁移 | 无 schema 变更 | — |
| 前端 | `components/CodeEditor.vue` | 动态 readonly、可选测试 id/高度、行号/高亮保持 | 2（可并行） |
| 前端 | `components/StrategyParamForm.vue` | 四类统一、label、`errors` 内联、只读 | 2 |
| 前端 | `views/StrategyDetailView.vue` | 源码/历史预览换 CodeMirror；参数改用统一组件；删除 `schemaText` JSON 路径；运行检查 UI；保存/启动错误映射 | 2 |
| 前端 | `lib/paramsSchema.ts` | number/boolean/enum/text 归一层、字段级 `validateParamField`、结构化 payload | 2 |
| 前端 | `api/strategies.ts` | `dryRun` 类型/方法；保存/启动长超时 | 3 |
| 测试 | 后端 dry-run/门禁/真实 bwrap；前端 Vitest/E2E/UI 审计 | 见 §9/§10 | 4 |
| 脚本 | `scripts/test/ui_audit.sh` | 支持第二参数指定 spec；新增策略编辑器审计 spec | 4 |
| 文档 | `docs/features/*`、`backlog.md`、`product.md` | 由 product 按实现回写，不阻塞派发 | 闭环 |

## 7. 失败路径（fail-closed 优先）

| 场景 | 行为 |
|---|---|
| 语法/import/敏感名/入口映射失败 | 422 `STRATEGY_DRY_RUN_FAILED`（layer=static）；不落库/不 STARTING；不启动 worker |
| bwrap 缺失/validation 容器无命名空间权限 | 503 `STRATEGY_DRY_RUN_UNAVAILABLE`；保存/启动拒绝；不父进程执行；证据记 BLOCKED（API 容器无权限是预期，不是失败） |
| worker init 失败/ready 超时 | 503/504；关闭 worker；不落库 |
| 单事件/总预算超时 | 504 `STRATEGY_DRY_RUN_TIMEOUT`；强制 stop/close；不落库 |
| 策略代码异常/私有访问 | 422 layer=sandbox/simulation；错误含 rule/symbol/bar；不落库 |
| 非法 intent（动作/方向/lots/保护价） | 422 layer=simulation，`ACTION_INVALID`/`CODE_INVALID`；不静默丢弃 |
| ownership 冲突 | 422 layer=simulation，`OWNERSHIP_CONFLICT`；不产生第二 ownership |
| 基本风控拒绝 | 422 layer=simulation，`RISK_DENIED` + 阈值/估算明细；`simulated=true` |
| 样例不可构造（品种元数据缺失） | 503 `DRY_RUN_SAMPLE_UNAVAILABLE`；不落库 |
| 请求过大/并发过载 | 413/429；拒绝，不排队无限 |
| 保存 dry-run 通过但写库失败 | 无版本落库；前端提示；不启动 |
| 启动 dry-run 通过但写 `STARTING` 失败 | 实例保持 STOPPED；`risk_limits` 不残留；可重试 |
| **validation 进程未启动/重启中/心跳缺失** | API 投递前/等待中检测 → 503 `STRATEGY_DRY_RUN_UNAVAILABLE`；保存/启动拒绝；**不**回退 API 执行、不跳过 |
| **Redis 不可用/连接失败** | API 503；保存/启动拒绝；worker 告警重连；不把不可用当 PASS |
| **请求入队后 worker 未取/执行中崩溃** | API 总预算超时 → 504；请求 key TTL 过期；processing/队列残留由 worker 启动清理；结果绝不默认 PASS；可安全重试（dry-run 无副作用） |
| **响应丢失/畸形/超限** | API 503/504（按 schema_version/大小校验）；不解析半截结果；记录 request_id/worker 实例 |
| **并发已满** | API 等待 1s 后 429 `STRATEGY_DRY_RUN_BUSY`；worker 信号量不无限排队 |
| **源码/请求超过上限** | API 预检 413；worker 二次校验 413/拒绝；不截断后执行 |
| **worker 无 bwrap 权限** | worker 返回 503 `STRATEGY_DRY_RUN_UNAVAILABLE`；证据记录容器 cap/seccomp；不父进程执行 |
| **worker 意外尝试 DB/CTP** | 视为实现缺陷：启动即失败/测试拦截（无 `DATABASE_URL`/`CTP_*` 环境）；不得静默使用生产凭证 |
| **协议版本不匹配** | 503；不得按旧字段猜测或降级 |
| **清理 key 失败** | TTL 兜底；响应不因清理失败变成成功；记录告警 |
| 任意路径 | 不写交易表/保护单/持仓/生产运行态 Redis；不生成回测 run/report；不改 live ownership；不写 strategy_core 状态 |

## 8. 批次划分（2026-12-02 修订：2-A 已完成；2-B/2-C/2-D）

> **2026-12-03 实现完成：下表 2-A/2-B/2-C/2-D 全部 DONE，最终状态与证据见 §15；本节保留设计期矩阵不删。**

| 子批 | 范围 | 依赖 | 必须守住 | 交付物 | 独立验收 |
|---|---|---|---|---|---|
| **2-A 前端编辑器/参数表单（已完成）** | CodeMirror 详情源码+历史预览；动态只读；参数四类/label/内联错误/结构化 payload；删除 JSON/textarea 主路径 | 无 | INV-01～05、17、18 | 前端改动 + Vitest + 定向 E2E + `vue-tsc` | 既有 E12-2-01/02/05；本修订不重开 |
| **2-B 后端 dry-run 核心（不接进程/不接 API）** | `strategy_dry_run.py` + `dry_run_samples.py`；静态层、CODE 共享 runtime、IR replay、fake broker、layers/错误码/上限；真实 bwrap 测试 | 无（2-A 已完成） | INV-06～15、18、20；不碰 live/DB/Redis | 两个新模块 + `tests/application/test_strategy_dry_run.py` + `tests/processes/test_strategy_dry_run_bwrap.py` + 真实 bwrap/零副作用证据 | `pytest ... -k static`、`pytest ...test_strategy_dry_run_bwrap.py`（在具备 bwrap 的 app/validation 容器）；不需要 API/worker |
| **2-C transport/integration** | `validation_protocol.py`、`infrastructure/validation_client.py`、`strategy_dry_run_gate.py`、`processes/strategy_validation.py`；compose 新服务；API `/dry-run`；create/add/start 门禁；`/validate` 前后端切换/删除 | 2-B | INV-07、10～12、16、17、19、21～26 | worker host + protocol + client + gate + router/service + compose + 队列/超时/并发/隔离测试 | `pytest tests/processes/test_strategy_validation_worker.py tests/application/test_strategy_dry_run_gate.py`；`docker compose config`；worker env/cap 检查；API 契约测试 |
| **2-D E2E/UI/收口** | 前端运行检查 UI；保存/启动错误展示；E2E；UI 截图；旧测试迁移；`r0f`；真实部署栈证明；文档回写 | 2-C（2-A 已完成） | 全部 INV，尤其 21/23/26/27 | 前端集成 + 新 E2E + UI 签收 + 部署栈证据 + 旧断言删除记录 | `run_e2e.sh` 打到真实 `api_dashboard`+`strategy_validation`；`r0f`；`ui_audit.sh batch2-strategy-editor`；`vue-tsc -b` |

**2-C/2-D 关键边界**：

- 2-C **不得**修改 `strategy_core.py`/`strategy_live_runtime.py` 的执行语义；发现需要复制驱动序列 → 停回 architect。
- 2-C 的 worker 单测可在 `app` 容器跑，但**部署栈验收**必须等 2-D 用 compose 真实服务证明
  （API 无 cap、validation 有 cap）。
- 2-D 只做集成/验收/迁移，不新增 dry-run 功能；发现缺口记 `NEXT-BATCH` 或回 2-C，不扩范围。
- `/validate` 删除必须在 2-C 前端切换完成后执行；若外部调用方未确认，先保留 deprecated，2-D 再收口（§10）。

**历史批次矩阵（2026-12-02 前，保留）**：

| 子批 | 范围 | 依赖 | 必须守住 | 交付物 | 并行性 |
|---|---|---|---|---|---|
| **2-A 前端编辑器/参数表单** | CodeMirror 详情源码+历史预览；动态只读；参数四类/label/内联错误/结构化 payload；删除 JSON/textarea 主路径 | 无（可先做） | INV-01～05、16、17、18 | 前端改动 + Vitest + 定向 E2E + `vue-tsc` | 与 2-B 可并行 |
| **2-B 后端 dry-run** | 新服务/样例/API；create/add_version/start 门禁；真实 bwrap；fake broker；错误码/上限 | D2 决策；2-A 非必需 | INV-06～15、17 | 后端服务 + 定向 pytest + 真实 bwrap 证据 + 零副作用证据 | 与 2-A 可并行（决策后） |
| **2-C 集成/E2E/UI/门禁** | 前端运行检查 UI；保存/启动错误展示；E2E；UI 截图；测试迁移收口；`r0f` | 2-A + 2-B | 全部 INV | 集成改动 + E2E + UI 签收 + 证据 | 串行，最后 |

**每批硬约束（沿用项目 wave 流程）**：

1. 实现前 1 页设计（本页对应子批不变量/影响面/失败路径）。
2. 只改本子批范围；不顺手修批次外 P2。
3. 受影响测试 + R1 一次（按改动选 `r1a/r1b/r1c`）；不重复跑全量。
4. reviewer 只审本子批 diff，最多 2 轮修复；第 2 轮后只修 P0。
5. 证据落盘 `backend/data/acceptance/202612/batch2/`（gitignored）；UI 子批必须有真实截图 + ui 签收。
6. 每子批可独立开会话执行；本页 + 上表即跨会话交接物。

**停止/阻塞条件（计划 §5.5 延续）**：

- 需要修改 live 执行链路/ownership/发单语义才能实现 → **立即停，回 architect**。
- 真实 bwrap 在目标环境不可用 → 2-B 记 **BLOCKED**，不降级父进程执行；2-A 可先验收，但批次 2/R-09 不得判 DONE。
- 样例多品种/多周期必须接真实行情/柜台 → 停，回 architect。
- dry-run 失败仍允许启动（尤其 LIVE）→ P0，停并立即回 reviewer/architect。
- 需要修改 `strategy_core.py` 主循环/命令通道才能承载 dry-run → **停**；本项目已拒绝 A。
- validation 进程必须持有 DB/CTP 凭证才能完成 dry-run → **停**；说明执行边界被破坏。
- 为了接 worker 复制 `build_sandbox_command`/`SandboxProcess`/`live_sandbox_worker`/runtime 驱动 →
  **停**，回 architect 提取共享函数。
- 编辑器替换导致历史只读/保存回归 2 轮未收敛 → 停。

## 9. 验收矩阵（E12-2-01～12，供 test 消费）

> 验收口径固定 **PASS(SIM)**；不做真实 CTP/真实实盘 T3。P0 跳过需用户书面同意。

| 编号 | 覆盖 | 命令/操作路径 | 判定/证据 |
|---|---|---|---|
| **E12-2-01** | 详情源码/历史版本 CodeMirror；无源码 textarea；高亮/行号/缩进；运行中只读 | `bash scripts/test/run_e2e.sh npx playwright test tests/e2e/strategy_editor.spec.ts` | `.cm-editor` 可见、`.cm-gutters` 行号存在、历史预览为 CodeMirror、`textarea[data-testid=strategy-code]` 数量 0、运行中 `contenteditable=false`；截图入证据目录 |
| **E12-2-02** | 参数四类、label、内联错误、结构化 payload | `cd frontend && npx vitest run tests/params_schema.spec.ts tests/strategy_detail.spec.ts`；同 E2E spec | 四类控件渲染；只显示 label；非法值字段内联中文错误；网络捕获 `params`/`params_schema` 为对象；无 JSON textarea |
| **E12-2-03** | 静态校验：语法/import 白名单/敏感名/入口映射；保存前拒绝 | `bash scripts/agent/test.sh pytest tests/application/test_strategy_dry_run.py -q -k static` | 422 `STRATEGY_DRY_RUN_FAILED`、layer=static；错误码/中文路径可读；无版本落库 |
| **E12-2-04** | 最小启动层：真实 bwrap、无网络/凭证、只读源码、rlimit、超时；空/单 bar | `bash scripts/agent/test.sh pytest tests/processes/test_strategy_dry_run_bwrap.py -q` | worker ready；空/单 bar 返回；沙箱命令含 `--unshare-net/--clearenv/--ro-bind`、uid 1000；超时终止；**真实 bwrap 下零 trade.order/intent/orders/positions/protective_orders 写**；bwrap 缺失 503 不降级 |
| **E12-2-05** | 详情/新建/版本切换/回测入口回归；旧 textarea 断言删除；类型检查 | `cd frontend && npx vue-tsc -b`；定向 E2E `strategy_editor.spec.ts`、`strategy_wizard_create.spec.ts`、`strategy_ir_detail.spec.ts`、`backtest_strategy_switch.spec.ts` | vue-tsc 0 error；受影响 E2E 全绿；`rg 'type="textarea"' StrategyDetailView.vue` 为 0（除无关字段）；旧断言迁移记录 |
| **E12-2-06** | 批次门禁 + 真实 bwrap + UI 截图 + 部署栈 | 按改动先跑 `bash scripts/agent/test.sh r1a`/`r1b`/`r1c`（每子批一次）；`bash scripts/agent/test.sh r0f`；受影响 E2E；`bash scripts/test/ui_audit.sh batch2-strategy-editor`；`docker compose config`/`inspect` | T1 全绿、r0f 全绿；validation 容器真实 bwrap 通过；**api_dashboard 容器内 bwrap 失败但 `/dry-run` 仍 PASS（证明走 worker）**；UI 真实 Chromium 截图 0 P0/P1 + ui 签收；证据落盘；**结论 PASS(SIM)** |
| **E12-2-07** | 短样例模拟层：多品种/多周期 + fake broker；异常/非法 intent/ownership/风控/超时明确错误 | `bash scripts/agent/test.sh pytest tests/application/test_strategy_dry_run.py -q -k "simulation or ownership or risk or timeout"` | 返回动作/日志/耗时；各类错误码明确；`simulated=true`；零真实交易/零网络；不写生产运行态 |
| **E12-2-08** | dry-run fail-closed：保存/启动拒绝；不启动 LIVE；不可用明确报错；不父进程执行 | `bash scripts/agent/test.sh pytest tests/processes/test_strategy_dry_run_gate.py -q` | 保存失败无版本；启动失败实例仍 STOPPED、无 `STARTING`/`risk_limits` 残留；LIVE 未启动；503 明确；spy 断言父进程未 `exec`/`load_code_entrypoints` 用户代码 |
| **E12-2-09** | validation 进程隔离/无业务凭证/单一实现 | `docker compose config`；`docker exec strategy_validation env`；`rg` 单一实现清单；`pytest tests/processes/test_strategy_validation_worker.py` | validation 环境无 `DATABASE_URL`、无 `CTP_*`/`TTS_*`；容器有 `SYS_ADMIN`/`seccomp=unconfined`，`api_dashboard` 无；worker 不 import supervisor/DB/CTP；`rg "def run_dry_run"`=1、`rg "SandboxProcess\\("` 仅 `sandbox.py`/runtime；`strategy_core.py` diff 为空 |
| **E12-2-10** | Redis 队列语义：投递/等待/超时/并发/清理/协议版本 | `pytest tests/processes/test_strategy_validation_worker.py -q -k "queue or timeout or busy or cleanup or schema"` | 正常请求返回 OK；Redis 停止 → 503；worker 停止 → 504/503；并发满 → 429；请求/响应 key TTL 到期清理；缺 `schema_version`/版本不符 → 503；请求源码不进日志/不落盘 |
| **E12-2-11** | 部署栈 dry-run 端到端（非 privileged app 容器） | 真实 compose 栈：`curl`（或 E2E）`POST /api/strategies/dry-run`；`docker exec api_dashboard bwrap ...`；`docker exec strategy_validation bwrap ...` | API 容器 bwrap 无权限，但 `/dry-run` 返回 PASS；validation 容器 bwrap 成功；DB/Redis 前后计数零交易写；证据落盘 |
| **E12-2-12** | 旧 `/validate` 删除/降级无残留 | `rg "/validate|strategiesApi.validate|CodeValidate" frontend/src backend/src backend/tests`；OpenAPI 检查 | 若删除：前端无调用、路由/模型/测试删除、`rg` 仅剩 `/plan/validate`/`/ir/validate`；若保留：标 `deprecated` 且仅静态，详情页不再调用 |

**证据规范**：命令、退出码、pytest 计数、E2E 结果、DB 前后计数 SQL、Redis key 检查、真实截图/README、
bwrap 可用性（容器/CapAdd）、`docker inspect` 的 cap/seccomp、validation 容器 env 白名单、队列 key TTL
必须落盘；外部依赖不可得记 BLOCKED/EXEMPT，不判代码失败。
**注意（2026-12-02 修订）**：
1. 2-B 的真实 bwrap 测试跑在 `test.sh` 的 app 容器（开发环境 privileged），**只证明 dry-run 核心/worker 边界**；
   不能证明 `api_dashboard` 端点可用。真正的部署验收在 2-D/E12-2-11：必须证明 API 无权限、validation 有权限。
2. `test.sh` 若默认在 app 容器跑，2-C 的 worker 测试还需要在 `strategy_validation` 容器（或等价 cap 的容器）
   复跑一次；否则记 BLOCKED，不判假绿。
3. 任何“worker 未启动/Redis 不可用”路径必须是显式失败（503/504），不得因为测试环境无 worker 就 monkeypatch 成 PASS；
   单测可注入 fake client，但 2-D 必须有真实栈证据。
4. 若 E2E 使用 `api_dashboard_e2e`/`frontend_e2e` 隔离栈，必须同时提供 `strategy_validation` 服务
   （同镜像/同 cap）或指向同一个 validation worker；否则 dry-run E2E 会 503，不得用 mock 冒充部署验收。

## 10. 旧测试迁移

| 旧测试/断言 | 处理 |
|---|---|
| `frontend/tests/e2e/strategy_ir_detail.spec.ts` | textarea 选择器改 `.cm-editor`/`.cm-content`；版本只读/切换断言保留 |
| `frontend/tests/e2e/strategies.spec.ts` | 列表与导航断言保留；涉及保存/检查的流程补 dry-run mock/响应 |
| `frontend/tests/e2e/strategy_wizard_create.spec.ts` | 已用 `.cm-editor`，保留；补参数 form 四类断言 |
| `frontend/tests/e2e/strategies-risk.spec.ts`、`strategies_submit_guard.spec.ts` | 风控/提交守卫断言保留；补 dry-run 失败时的保存阻断 |
| `frontend/tests/e2e/ui_acceptance_offline.spec.ts` | F-25 `version-code-content` 由 textarea 改 CodeMirror；断言 `.cm-content` 含 `class Demo`，截图保留 |
| `frontend/tests/params_schema.spec.ts` | 保留纯函数测试；新增四类归一/字段级错误/结构化 payload |
| `frontend/tests/strategy_detail.spec.ts` | mock `CodeEditor.vue`（同 wizard）；补保存 payload/运行检查失败展示；删除 textarea 假设 |
| 后端 `test_strategy_contract_create.py`、`test_strategy_versions.py`、`test_strategies_router.py` | 合法路径 monkeypatch/注入 fake dry-run client 返回 PASS（测试接缝）；静态非法仍 422；新增 dry-run 失败门禁断言；保留账号隔离/失败路径主断言 |
| `POST /validate` 相关 | 2-C 前端切到 `/dry-run` 后，确认无外部调用即删除路由 `CodeValidate`、前端 `strategiesApi.validate`、详情页语法检查分支与对应测试；若确认必须保留，改标 `deprecated` 且只做静态检查，并保留一条“不得用于运行检查”的断言 |
| `frontend/src/views/StrategyDetailView.vue` 运行检查测试 | 断言改为调用 `/dry-run` 并展示 layers/actions/logs/errors；不再 mock `/validate` |
| 新增 | `frontend/tests/e2e/strategy_editor.spec.ts`、`strategy_editor_dry_run.spec.ts`、`strategy_editor_ui_audit.spec.ts`；`backend/tests/application/test_strategy_dry_run.py`、`tests/processes/test_strategy_dry_run_bwrap.py`、`tests/processes/test_strategy_dry_run_gate.py`、`tests/processes/test_strategy_validation_worker.py`、`tests/test_validation_protocol.py` |

**迁移纪律**：只删除确实被本批替代的断言；账号隔离、ownership、失败路径、生产语义断言必须迁入新测试。
新增 E2E 命名必须通过 `backend/tests/processes/test_e2e_file_naming.py`（禁止批次/需求号前缀）。
**删除旧入口的检验**：`rg -n "/validate|strategiesApi\\.validate|CodeValidate" frontend/src backend/src backend/tests`
只允许命中 `/plan/validate`、`/ir/validate` 及其前端方法；详情页不得再出现 `strategiesApi.validate`。

## 11. 风险

1. **bwrap 资源/超时**：validation 进程并发 dry-run 叠加 bwrap 内存/CPU；策略死循环；缓解：全局信号量 2、
   256MB/10s CPU/64 进程、启动 10s、单事件 5s、总 20s、超时强杀、容器级 mem/cpus 上限；证据记录 p95。
2. **样例代表性**：固定样例只能证明“可加载/可运行/意图合法/基本 ownership/风控”，不能覆盖真实行情、
   换月、流动性、柜台差异；策略依赖特定价格形态可能误报；缓解：响应/证据列明样例品种/周期/bar 数，
   标注 `simulated=true`，不宣称真实 T3。
3. **保存性能**：每次保存都跑 bwrap + 短模拟，用户连续保存会变慢；缓解：静态层快速失败、样例上限、
   前端进度提示、长请求超时；v1 不缓存，性能不达标再评审。
4. **版本未落库 dry-run**：草稿/保存前版本尚无 PK；不得先落临时版本再删（污染版本号/审计）；
   缓解：`load_live_spec` 直接接受快照，保存/启动/dry-run 三处 spec 一致性测试。
5. **启动门禁与配置保存原子性**：dry-run 长耗时若在写锁内会阻塞；若先冻结 `risk_limits` 再失败会残留；
   缓解：只读 preflight + 短写事务重检；dry-run 在赋值/STARTING 前；失败回滚测试。
6. **历史版本只读**：CodeMirror readonly 初始化后不可切换、历史版本空 code/schema、LEGACY 无 PLAN；
   缓解：动态 readonly（compartment/重建）、只读断言、历史预览不触发保存。
7. **测试隔离**：真实 bwrap 只在具备权限的容器运行；CI 无 bwrap 必须 BLOCKED 而不是 skip 成假绿；
   测试不得写生产 Redis/DB；缓解：独立测试库/事务、DB/Redis 前后计数、E2E 隔离栈。
8. **API 容器权限（P0，2026-12-02 已决策 B）**：不给 API `SYS_ADMIN`，dry-run 经独立 validation 进程；
    剩余风险是 validation 容器持 `SYS_ADMIN` 与 Redis 通道，缓解见 §6.2/§11 #18；不得因 API 无权限而回退
    父进程执行或把不可用当 PASS。（历史：曾评估给 API 加权限的 A 方案，已作废。）
9. **CODE/IR 口径差异**：CODE 走 bwrap + runtime 驱动，IR 走父进程 replay；两者失败判定不完全相同；
   缓解：文档/响应标注，分别测试，不宣称等价。
10. **基本风控误报**：样例价格/资金切片与真实不同，可能拒绝合法策略；缓解：`simulated=true`、明细可读、
    测试用显式阈值探测；生产 R-10 不变。
11. **UI 审计脚本不可用**：`ui_audit.sh` 当前硬编码 `trading_desk_ui_audit.spec.ts`，批次 2 截图命令会跑错；
    缓解：2-C 增加第二参数/新 spec，否则 E12-2-06 不可执行。
12. **零副作用被审计写破坏**：显式 `/dry-run` 不得写业务表；保存/启动失败只允许审计；缓解：测试区分
    trade/order/intent/position/protective/backtest 与 audit，证据给出前后计数。
13. **缓存绕过沙箱可用性**：若后续加缓存，可能旧 PASS 掩盖 bwrap 不可用；缓解：v1 不缓存；未来缓存
    必须每次仍检查沙箱可用性或明确接受风险并评审。
14. **回测耦合**：dry-run 不得复用 `run_sandboxed_strategy_job` 的回测落库路径；缓解：独立模块 +
    DB 无 run/report 增量断言。
15. **validation 进程成为新单点**：worker 挂掉/未部署会让保存/启动全阻断（这是 fail-closed 的预期）；
    缓解：心跳/就绪检查、`restart: unless-stopped`、错误码明确、ops 巡检；不得为可用性回退 API 执行。
16. **Redis 队列丢失/重复**：BRPOP 后 worker 崩溃会丢请求；重复请求可能重复执行（dry-run 无副作用）。
    缓解：请求/响应短 TTL、worker 启动清理 processing/队列残留、API 超时显式 504；
    若要求严格 at-least-once，升级 Redis Stream consumer group（见 §12 #4）。
17. **源码经 Redis 明文**：worker 与 API 都可能读到请求 payload；缓解：独立命名空间/TTL/处理完删除、
    不写日志/审计正文、ACL/独立 DB；若合规要求加密，另立设计（不在本批静默加）。
18. **validation worker 权限被滥用**：validation 容器仍有 `SYS_ADMIN`，若被攻破可创建命名空间；
    缓解：只跑同一套 bwrap 限制、无 DB/CTP 凭证、无公开端口、只消费验证队列、独立资源上限；
    不以“API 没权限”替代 worker 内部边界。
19. **部署漂移**：compose 的 `strategy_validation` 未同步到其他环境会导致 2-D 假绿；
    缓解：E12-2-11 用真实 compose 栈、`docker inspect` 证据、启动日志/心跳检查；缺服务记 BLOCKED。

## 12. 待确认问题（附推荐默认）

| # | 问题 | 推荐默认 |
|---|---|---|
| 1 | **dry-run 在哪执行**（2026-12-02 已决策） | **已确认 B 方向；推荐 B1：独立 `strategy_validation` 进程 + Redis 请求/响应，API 不加权限**。历史推荐 A 已作废，理由见 D2。若 ops 要求 worker 不持任何 Redis 凭证，升级 B2 UDS sidecar（见 #13） |
| 2 | 模拟层出现策略业务异常/风控拒绝时，是否整体拒绝保存/启动？ | **是**（fail-closed，计划 §5.2/§5.5 已定）；显式 `/dry-run` 返回完整明细供调整 |
| 3 | 样例是否允许请求自定义 bar/品种？ | **v1 不允许**；固定 `default/minimal`，避免外部数据/网络与不可复现 |
| 4 | 基本风控用样例 profile 还是 DB 只读成本模型？ | **样例 profile + `simulated=true`**；DB 只读模型缺失会误伤保存，且生产 R-10 不变 |
| 5 | dry-run 失败 HTTP 码 | **422 失败 / 503 不可用 / 504 超时 / 413 过大 / 429 过载**；保存/启动复用 |
| 6 | 是否缓存 dry-run PASS？ | **v1 不缓存**；性能证据不足再评审 |
| 7 | 保留 `POST /api/strategies/validate`？（2026-12-02 修订，原“保留兼容”作废） | **默认删除**；见 #15。前端运行检查改用 `/dry-run`，不再把语法检查当完整运行检查；若确认外部调用，保留但 `deprecated` 且仅静态 |
| 8 | 启动 dry-run 放写事务内还是只读 preflight？ | **只读 preflight + 短写事务重检**；避免 bwrap 长耗时持锁 |
| 9 | 批量启动是否每实例都 dry-run？ | **是**；同一次请求内按 `(kind, version_pk)` 去重结果，避免同版本重复 bwrap |
| 10 | `ui_audit.sh` 是否支持第二参数指定 spec？ | **是**；2-C 交付脚本增强 + `strategy_editor_ui_audit.spec.ts` |
| 11 | 历史版本是否允许“另存为新版本”？ | **保持现状**：只允许当前版本保存；历史只读预览，另立需求再改 |
| 12 | 时长/大小上限具体值 | **总 20s、启动 10s、单事件 5s、源码 256KiB、plan/params 64KiB、并发 2**；以实测调整但不得放宽 fail-closed |
| 13 | **validation 的 Redis 权限模型**：ACL 用户 / 独立 DB / 独立实例 / UDS sidecar？ | **优先 ACL（只允许 `autotrade:validation:*`）**；做不到则独立 DB + 强制前缀，并在证据中标注“弱隔离”；若要求无 Redis 凭证 → B2 UDS |
| 14 | **队列语义**：Redis List + TTL，还是 Stream consumer group（at-least-once）？ | **v1 用 List + BRPOP + 请求/响应 TTL + worker 启动清理**（dry-run 无副作用，丢失即 API 504）；要求请求不丢再升级 Stream |
| 15 | **`POST /validate` 是否保留**：唯一前端调用方是详情页运行检查 | **默认删除**（前端切 `/dry-run` 后）；若确认外部调用，保留但标 `deprecated` 且仅静态，不得再当运行检查 |
| 16 | **validation worker 常驻还是每请求短命进程** | **常驻**（队列 + 信号量 + 心跳）；短命进程启动/import 成本和并发不可控 |
| 17 | **源码是否允许经 Redis 传输** | **允许**，请求 key 短 TTL、处理完删除、不写日志/审计；合规要求加密则另立设计 |
| 18 | **validation 容器资源/并发** | **默认 `mem_limit=4g`、`cpus=4`、`pids_limit=8192`、全局并发 2**；与 `strategy_core` 同量级但不共享容器 |
| 19 | **实例创建 `create_instance` 是否也跑 dry-run** | **否**；保存/启动已覆盖，实例创建只做现有契约/账号门禁，避免重复长耗时 |
| 20 | **worker 健康检查方式** | **Redis 心跳（ProcessBase）+ 启动日志 + compose restart**；不新增 HTTP 端口；ops 巡检纳入 healthz |

## 13. 非目标

- 不修改 live 执行链路、ownership、发单语义、订单状态机、资金/持仓口径、账号隔离规则。
- 不修改 `strategy_core.py`（不加 dry-run 命令/模式/分支），不把 dry-run 编排堆进 live supervisor。
- 不新增第二套 bwrap/worker 协议/runtime/样例/参数渲染；validation 只做传输与编排。
- 不新增独立 HTTP 微服务/新消息中间件/新数据库；validation 是同镜像进程 + 现有 Redis。
- 不把 `POST /validate` 继续当作“运行检查”；删除或降级为 deprecated 静态检查。
- 不接真实 CTP/行情/外部网络；不做真实实盘 T3；不宣称 PASS(SIM) 等价真实实盘。
- 不复用回测任务生成 run/report；不做 R-11.9/11.12；不改回测报告。
- 不做策略多文件/依赖管理、新行情源、新策略模板、常用策略清单内容。
- 不恢复裸 JSON schema/参数主路径；不新增第二套参数渲染或第二套 dry-run。
- 不做 dry-run 结果缓存；不做自定义样例输入；不做 dry-run UI 大改版。
- 不顺手修批次外 P2/UI 债；发现问题记 `NEXT-BATCH`。
- 不 commit/push（未获用户明确授权）。

## 14. 生命周期与交接

本页是批次 2 实现前的唯一设计契约；批次执行中只允许“删/改未开始子批”，已开始子批不扩范围。
批次闭环后：product 将永久教训沉淀到 `docs/agents/{architecture,frontend,backend,test,ui}.md` 与
`current.md`/`product.md`，随后删除本页（git 历史保留）。沉淀时必须把
`strategy_validation` 加入 `architecture.md §1` 的“独立生命周期进程”清单，并把 B1 执行位置/
无 DB/CTP 凭证/Redis 验证命名空间写入 §10；本页不先改永久架构文档，避免未批准决策入库。
证据目录 `backend/data/acceptance/202612/batch2/` gitignored，不随仓库分发。

## 15. 实现完成记录（IMPLEMENTED / PASS(SIM)，2026-12-03）

**结论**：2-A/2-B/2-C/2-D 全部 DONE，验收矩阵 E12-2-01～12 全部 PASS；按计划 §0 固定口径记
**PASS(SIM)**（SIM/隔离栈，无真实 CTP/实盘 T3，不宣称真实实盘验收）。§2–§14 为设计期契约与历史，
保留不删；本节为最终实现与证据。

### 15.1 子批状态

| 子批 | 范围 | 状态 | 说明 |
|---|---|---|---|
| 2-A | 前端编辑器/参数表单 | **DONE** | CodeMirror 详情/历史预览、动态只读、参数四类/label/内联错误/结构化 payload；旧 textarea/JSON 主路径删除 |
| 2-B | 后端 dry-run 核心 | **DONE** | 唯一 `run_dry_run` + `dry_run_samples`；CODE 复用 `CodeLiveRuntime`、IR 复用 `IrLiveRuntime.replay`；真实 bwrap/零副作用 |
| 2-C | transport/integration | **DONE** | `validation_protocol` + `validation_client` + `strategy_dry_run_gate` + `processes/strategy_validation` + compose + API `/dry-run` + 保存/启动门禁 + `/validate` 删除 |
| 2-D | E2E/UI/收口 | **DONE** | 运行检查 UI、失败/阻断展示、E2E、UI 真实截图、旧测试迁移、`r0f`、真实部署栈证据 |

### 15.2 最终证据

| 证据项 | 结果 | 来源/说明 |
|---|---|---|
| 后端批次门禁 | **PASS，3994 passed** | `bash scripts/agent/test.sh r0f` |
| 前端类型检查 | **PASS，0 error** | `cd frontend && npx vue-tsc -b` |
| 前端全量单测 | **PASS，102 files / 1056 tests** | `cd frontend && npx vitest run` |
| 受影响 E2E | **PASS，7 passed** | `bash scripts/test/run_e2e.sh`（策略编辑器/运行检查/回归 spec） |
| 真实 API + worker | **PASS** | 真实栈 `POST /api/strategies/dry-run` 经 `strategy_validation` 返回；`api_dashboard` 无 bwrap 权限仍 PASS |
| Redis ACL | **PASS** | validation 用户仅允许 `{prefix}:validation:*` 与 `{prefix}:proc:strategy_validation:*`，无 `+@all`/`FLUSHALL` |
| UI 审 | **7 图真实 Chromium 截图复审通过，0 P0/P1** | `backend/data/acceptance/20261202/batch2-strategy-editor/`（7 PNG + `README.md`，gitignored） |
| reviewer | **PASS** | 只审本批 diff；无严重项 |
| 2-B 核心证据 | 已落盘 | `backend/data/acceptance/202612/batch2/`（pytest/import-boundary/lint/scope） |

### 15.3 实现落位与关键边界（覆盖设计期表述）

- **B1 执行位置**：独立 `strategy_validation` 进程（同镜像、无公开端口、Redis 请求/响应），
  `api_dashboard` **不**加 `SYS_ADMIN`/`seccomp=unconfined`。
- **单一实现**：全仓 `run_dry_run` 唯一入口；CODE 复用 `CodeLiveRuntime.start_code_sandbox`/
  `evaluate_signal_bar`，IR 复用 `IrLiveRuntime.replay`，bwrap 只经 `sandbox.py`/runtime 构造；
  `strategy_core.py` 零改动（无 dry-run 命令/分支）。
- **ACL/凭证边界**：validation 容器只持有 validation ACL 用户的 `REDIS_URL`；不注入
  `DATABASE_URL`/`CTP_*`/`TTS_*`，不挂 `env_file`；无 DB/CTP/trade_gateway 依赖。
- **volume 边界**：`strategy_validation`/`strategy_validation_e2e` 只挂
  `../backend:/workspace/backend:delegated`，**不挂仓库根**；容器内不存在
  `/workspace/.devcontainer/.env`，避免读到 JWT/加密密钥/Redis 默认密码。
- **`VALIDATION_REDIS_URL`**：API 侧**必填 fail-closed**，为空直接
  `STRATEGY_DRY_RUN_UNAVAILABLE`，**不回退 `REDIS_URL`**、不本地执行；已覆盖 §6.2 旧“默认回退”表述。
- **旧入口**：`POST /api/strategies/validate` 已删除；前端运行检查只调 `/dry-run`，
  `rg` 仅剩 `/plan/validate`、`/ir/validate`。

### 15.4 验收矩阵结论

| 编号 | 结论 | 证据摘要 |
|---|---|---|
| E12-2-01 | PASS | 详情/历史版本 `.cm-editor`，无源码 textarea；行号/高亮/只读可切换；UI 01/02/04 + E2E |
| E12-2-02 | PASS | 四类参数控件、label、字段内联错误、结构化 payload；UI 03 + Vitest |
| E12-2-03 | PASS | 静态层语法/import/敏感名/入口校验，失败 422 且不落库 |
| E12-2-04 | PASS | 真实 bwrap worker ready/空/单 bar；无网络/凭证/只读源码/rlimit；零交易表写 |
| E12-2-05 | PASS | `vue-tsc -b` 0 error；详情/新建/版本/回测回归；旧 textarea 断言删除 |
| E12-2-06 | PASS(SIM) | `r0f` 3994；受影响 E2E 7；UI 7 图复审；真实栈 API 无 cap、validation 有 cap |
| E12-2-07 | PASS | 多品种/多周期样例 + fake broker；异常/非法 intent/ownership/风控/超时明确错误；`simulated=true` |
| E12-2-08 | PASS | dry-run 失败拒绝保存/启动、不写 `STARTING`；sandbox/worker 不可用 503，不父进程兜底 |
| E12-2-09 | PASS | validation 无 `DATABASE_URL`/CTP 凭证；`run_dry_run` 唯一；`strategy_core.py` diff 为空 |
| E12-2-10 | PASS | 队列投递/等待/超时/并发/清理/协议版本；Redis 不可用/worker 停止显式 503/504 |
| E12-2-11 | PASS | 真实 compose 栈：API 容器 bwrap 无权限但 `/dry-run` PASS；validation 容器 bwrap 成功 |
| E12-2-12 | PASS | `/validate` 前后端/路由/测试删除，无残留调用 |

### 15.5 残余一般项 / P2（2026-12-03 收口；不阻塞，批次 3 不承接）

| 项 | 级别 | 收口 | 说明 / 当前行为 |
|---|---|---|---|
| B2-UI-01 主操作按钮绿色与旧基线不一致 | P2 | **ACCEPTED（主题口径）** | 用户已定：主操作用主题 primary（当前绿色，成功/主按钮），`--accent` 蓝色用于导航/信息强调；旧「主操作统一蓝色」基线作废，口径见 `docs/agents/ui.md`「已批准设计基线」 |
| B2-UI-02 折行续行缩进不符合预期 | P2 | **FIXED** | `CodeEditor` 启用 `lineWrapping` + `.cm-line` 悬挂缩进（`padding-left`/`text-indent`）；长行完整可读、续行可辨，不改全局主题 |
| B2-UI-03 错误位置/重复提示 | P2 | **FIXED** | 运行检查错误按 layer/字段定位；保存/启动门禁错误只由运行检查卡展示，操作卡不再重复同一条 |
| B2-UI-04 文案“下方”指向不清 | P2 | **FIXED** | 运行检查提示改为明确指向结果面板/动作，去掉含糊的“下方” |
| B2-UI-05 账号上下文截图差异 | P2 | **FIXED** | UI 审计截图前统一激活 `E2E-W3-A` 账号；仅改测试编排，不改业务断言 |
| IR 与 CODE 执行路径不同 | 一般项（已知边界） | **ACCEPTED** | CODE 走真实 bwrap，IR 在 validation 父进程 `replay`；响应/文档已标注，不宣称两者等价 |
| 队列语义为 Redis List + BRPOP | 一般项 | **DEFERRED** | v1 非 at-least-once；worker 崩溃/请求丢失由 API 超时 504 + key TTL 兜底，dry-run 无副作用可安全重试；如需严格至少一次再评审 Stream |
| v1 不缓存 dry-run | 一般项 | **DEFERRED** | 每次保存/启动真实执行，连续保存耗时上升；靠静态层快速失败 + 20s 总预算 + 并发 2 控制，缓存优化延后 |
| 基本风控为样例级 | 一般项 | **ACCEPTED** | 使用样例价格/资金切片估算，响应标注 `simulated=true`；不等价生产 R-10 数值，生产 R-10 未改 |
| `strategy_validation` 为新单点 | 一般项（预期） | **ACCEPTED** | 未启动/心跳缺失时保存/启动 fail-closed 503；这是设计预期，不因可用性回退 API 执行 |
| 文档状态回写 | 交接 | **保留** | `current.md`/`backlog.md` 的 R-01/R-03/R-09 状态由 **product** 回写；滞后不改变代码/测试结论 |

**E2E 文件拆分（2026-12-03）**：原单体 `frontend/tests/e2e/ui_acceptance_offline.spec.ts` 已删除，
按业务域拆为 4 个语义 spec——`strategies_ui_management.spec.ts`、`settlements_records_import.spec.ts`、
`settlements_equity_range.spec.ts`、`protective_order_precision.spec.ts`；登录/激活/截图/清理等编排
抽到共享 `ui_acceptance_helpers.ts`。§10 中「`ui_acceptance_offline.spec.ts` 内改选择器」的历史表述
以本次拆分为准，历史内容不改；拆分不改业务断言。

### 15.6 交接

- 下一批：**批次 3（回测 R-11.9/11.12）**，见 `docs/plans/2026-12-execution.md §6`。
- 批次 3 只读执行计划 §1 + §6；不得复用/扩改 dry-run validation 通道，不得把 batch2 残余项带入扩范围。
- 证据目录：2-B 核心 `backend/data/acceptance/202612/batch2/`；2-D UI
  `backend/data/acceptance/20261202/batch2-strategy-editor/`；均 gitignored。
