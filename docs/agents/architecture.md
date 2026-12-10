# AutoTradeSystem 架构地图（永久）

> 状态：永久文档，随架构演进更新；最后更新 2026-12-09（G-12 前端 feature 边界收口）。
> 适用范围：后端模块边界、进程职责、前后端依赖方向、保护单唯一入口与跨模块不变量。
> 本文不替代代码与运行行为（AGENTS.md #8：代码 > 测试 > 文档）；发现冲突按代码修正本文。
> 设计页格式（不变量/影响面/失败路径/批次）见 `docs/agents/architect.md`；项目期批次执行记录查 git 历史（临时计划闭环后删除）。

## 1. 定位与总原则

本系统是**模块化单体（modular monolith）**，不是微服务：

- 单仓库、单 PostgreSQL、单 Redis、单镜像多进程；模块间默认进程内同步调用。
- 只有确实需要独立生命周期的入口才拆进程（行情、交易网关、策略 supervisor、回测 worker、维护、结算拉取）。
- **禁止**为“模块边界”新增独立 HTTP 服务、独立数据库、通用消息中间件或分布式事务。
  跨模块边界优先用函数调用与 DB Outbox，不引入网络 RPC。
- **不过度 DDD**：不引入 event sourcing、CQRS、command bus、每表一聚合根、通用 Repository 泛型。
  领域模型只承载必须守住的不变量（订单状态机、持仓、ownership、保护单、资金/结算口径）；
  其余用 application service + SQLAlchemy model + DTO 直写。
- **前端不照搬后端 DDD**：前端按业务 feature 切片（trading-desk / strategy / backtest / protection），
  用 view + store + api + lib 组织；不建 entity/value object/repository/domain service 层。
- 现有重大架构决策（多用户独立账号、每实例沙箱、318/331 单激活、equity=Balance、
  柜台快照权威、active+retained 并存等）继续有效；本文只补充模块边界，不推翻既有决策。

## 2. 后端模块边界

目标模块（逻辑边界优先，物理目录按第 4 节渐进迁移）：

| 模块 | 职责 | 拥有的核心数据/能力 | 明确不做 |
|---|---|---|---|
| `kernel` | 跨模块共享的**无业务规则**契约 | Price/Quantity/Money、错误基类、settings、加密、品种注册表、交易日/时区 helper、事件 topic/payload 协议、跨模块端口协议 | 不 import 任何业务模块；不写订单/持仓/行情规则；不放 ORM 业务表 |
| `market_data` | 行情接入、bar 聚合与选源、快照、订阅、K 线/分时读取 | TQ/CTP/TDX 源、`md.bar.*`、canonical 仲裁、`md:last` / `md:ctp:last`、Parquet bars、行情健康 | 不写订单/持仓/保护单；不替策略做交易决策 |
| `execution` | 订单命令与状态、成交落库、持仓投影、回报对账、撤改单、手动平仓任务、ownership、组合净敞口裁决 | `orders`、`trades`、持仓投影/柜台快照、outbox、订单/成交查询、ownership 表、平仓任务 | 不实现策略信号；不实现保护单触发判定；不绕过风控（发单前调用 risk_protection 公开评估） |
| `risk_protection` | 保护单全生命周期、OCO、触发判定、策略侧更新（仅本实例 ARMED 单腿）、R-10 保证金风控、风险事件 | `protective_orders`、OCO 组、触发状态机、风控拒绝事件/审计、保护单触发行情来源 | 不直接向柜台发单（触发减仓经 execution 端口并标 reduce-only，不递归创建保护单）；不提供独立管理页面；不提供策略侧整组更新/归属字段透传 |
| `strategy` | 策略/版本、IR/PLAN/CODE、SDK 校验、运行时评估、订单意图、回测/扫描/报告、沙箱调度业务 | `strategies`、`strategy_versions`、`strategy_instances`、`strategy_order_intents`、backtest runs/reports | 不直接发 `trade.order`；不持有 ownership 表（经 execution 公开接口声明）；不复制实盘执行/风控规则；回测与实盘不得分叉业务规则 |
| `settlement` | 结算单导入/解析/结构化/CSV、自动拉取 job、日切 DailyPnl、权益曲线、结算对账展示 | `settlements`、`settlement_documents`、`settlement_fetch_jobs`、`daily_pnl`、权益曲线 | 不改订单/持仓；不触发交易 |
| `account` | Web 用户/权限/配额、交易账号生命周期、环境/认证/凭证引用、激活切换、owner scope、retained 判定 | `web_users`、`trade_accounts`、quota、owner scope、`AccountRuntimeRegistry` | 不实现行情/交易业务；不直接 import 其他业务模块内部（用端口） |
| `roll` | 换月事件检测、RollPlan、换月执行、回测联动标记 | roll 事件/计划/执行状态、换月保护单迁移编排 | 不绕过 ownership/风控；不重复实现平/开仓链路 |

**接口适配层**（不是业务模块）：

- `api/`（现 `trading/router/`）：FastAPI 路由、鉴权、参数校验、HTTP 状态码/DTO 映射；
  按模块拆分，只调用模块 application 公开接口。业务模块**不得 import api**。
- `processes/`：只保留**组合根与生命周期**——启动/停止、信号、心跳、订阅循环、装配 adapter、
  调度 worker。业务判定必须下沉到模块 application；不得在进程里新增策略/风控/保护单/结算规则。
  存量进程内已有业务编排（如 `trade_gateway` 保护单循环、`strategy_core` 运行循环）按第 4 节
  “触碰即迁”，但**新增逻辑不得继续堆在 processes**。

## 3. 依赖方向（硬规则）

```
processes（组合根） ──装配──> api / module.application / adapter
api ──> module.application
module.application ──> module.domain / module.infrastructure / kernel
module.domain ──> kernel（仅）
module.infrastructure ──> module.domain / kernel
module A ──> module B 的公开 application 接口（B.public / B/__init__.py）
存在环时：无域实体的跨模块端口放 kernel，由 processes 注入实现；
以域实体为契约的端口放 domain（如 OrderPort/AccountPort），由 infra 实现
```

- **kernel 被所有模块依赖，但 kernel 不依赖任何业务模块。** G-11 后
  `common/` 对 `trading.*` 的直接 import 为 0（`kernel-purity` 契约锁定）；
  检查命令：`cd backend && PYTHONPATH=src lint-imports --config .importlinter`。
- **domain 纯净**：只能 import 标准库与 `kernel`、同模块 domain；禁止 application/infrastructure/api/processes。
  以域实体为契约的端口（`OrderPort`/`AccountPort`）定义在 `trading/domain/ports.py`，
  由 infrastructure 实现、组合根装配；kernel 只保留不依赖域实体的 `MarketDataPort`/`ClockPort`。
- **infrastructure 不得 import application**（避免反向环）；application 可调用 infrastructure。
- **模块间只经公开接口**：允许调用对方 application 用例/只读查询；禁止 import 对方
  domain/infrastructure/ORM model/私有函数。跨模块 JOIN/直写对方表一律禁止（模块自提供查询投影）。
- **禁止循环依赖**：出现环时不得“先 import 再说”，必须用 kernel 端口 + 组合根装配。
  典型：`risk_protection` 触发减仓不 import `execution` 实现，而通过 `kernel` 的
  `ExecutionPort` / `PositionReadPort` / `QuoteReadPort`；`execution` 发单前调用
  `risk_protection` 的公开评估接口（单向）。
- **数据库**：单库；模块拥有自己的表；migration 单线（alembic）；事务边界在 application；
  跨模块最终一致用 Outbox/幂等键，不用跨模块大事务。
- **异步事件**：topic + payload schema 放 kernel；发布方/订阅方只依赖契约，不 import 对方实现；
  事件投递失败必须可观测（outbox/告警），不得静默丢弃。

### 3.1 允许/禁止速查

| 场景 | 允许 | 禁止 |
|---|---|---|
| 路由调业务 | `api` → 模块 application | 路由内写状态机/风控/结算规则 |
| 进程调业务 | 组合根装配 application | 进程内新增策略/保护单/结算判定 |
| 模块 A 调 B | B 的公开 application 接口 | import B 的 domain/infrastructure/ORM/私有函数 |
| 读别模块数据 | B 暴露的查询方法/只读投影 | 直接 JOIN 或 UPDATE B 的表 |
| 跨模块异步 | kernel 事件契约 + outbox | 直接调用对方内部回调/全局单例 |
| 领域层 | 标准库 + kernel + 同模块 domain | application/infrastructure/api/processes |

## 4. 现状映射与迁移规则

当前物理结构仍以 `trading/` 大包为主；**本文件定义目标逻辑边界，不要求一次性目录大搬迁**。

| 现状路径（代表） | 目标模块 |
|---|---|
| `common/`（Price/Quantity/Money/settings/加密/品种注册表） | `kernel` |
| `trading/infrastructure/market_data/`、`bar_*`、`parquet_store.py`、`ctp_subscription_registry.py` | `market_data` |
| `application/execution.py`、`fill_writer.py`、`order_projection.py`、`order_outbox*`、`manual_close_*`、`reconciliation.py`、`broker_*` | `execution` |
| `application/protective_order_service.py`、`margin_risk.py`（R-10 评估）、`risk_*`（风控事件）、保护单触发相关编排 | `risk_protection` |
| `application/strategy*.py`、`backtest_service.py`、`strategy_ir_*`、`domain/strategy_*`、`infrastructure/backtest/`、`scanner.py` | `strategy` |
| `application/settlement*.py`、`day_roll.py`、`equity_curve.py` | `settlement` |
| `application/account_*.py`、`user_service.py`、`quota_service.py` | `account` |
| `application/roll*.py`、`domain/roll_policy.py` | `roll` |
| `trading/router/*` | `api`（按模块拆分） |
| `processes/*` | 组合根/生命周期（业务下沉到模块） |

迁移规则：

1. **新文件/新模块按目标边界落位**；不得在旧大包里新增跨模块内部依赖。
2. **触碰即迁**：修改旧文件时，若其职责明显属于另一模块，至少把新逻辑放到目标模块，
   旧调用点收敛到公开接口；不做无关大搬迁。
3. **一次性目录重构不属 2026-12 执行计划范围**；需要时另立批次并交用户确认。
4. 迁移完成前，旧路径视为“现状例外”：reviewer 检查新增 import 是否加深了跨模块内部依赖。

## 5. 前端 feature 边界

目标结构（新代码按此落位；旧代码触碰即迁，不强制一次性搬迁）：

```
frontend/src/
├── App.vue / router.ts              # 应用外壳：导航、路由注册、全局账号/主题
├── views/                           # 应用壳页面：Login/Setup/Password/NotFound
├── features/
│   ├── trading-desk/                # R-26 交易工作台：五 Tab、K 线抽屉、行详情
│   ├── strategy/                    # 策略库/详情/向导/编辑器/运行检查
│   ├── backtest/                    # 回测列表/详情/扫描/报告
│   ├── protection/                  # 保护单创建/编辑/OCO 组件、拖线纯函数
│   ├── market/                      # 行情列表与品种详情
│   ├── settlement/                  # 结算单/权益
│   ├── account/                     # 交易账号管理
│   ├── roll/                        # 换月计划
│   ├── cost/                        # 成本配置
│   └── users/                       # 用户管理
└── shared/                          # 跨 feature 复用：api/client、通用组件、lib、全局 store
```

规则：

- **G-12 已落地**：业务视图均在 `features/<feature>/` 且各有 `index.ts` 公开出口；
  `views/` 只保留应用壳（Login/Setup/Password/NotFound）。机器门禁
  `python3 scripts/quality/frontend_boundaries.py check`（已接入 `ratchet.sh frontend`），
  feature map/baseline 在 `scripts/quality/baseline/frontend_boundaries.json`。
- **feature 是业务切片**，不是 DDD 层：内部按 `views/components/api/stores/lib` 轻量组织，
  不建 entity/value object/repository/domain service。
- **跨 feature 只经 `index.ts` 出口**；禁止直接 import 另一个 feature 的内部文件。
  两个 feature 都要用的能力先下沉 `shared/`，再由双方引用。
- `shared/` 不 import 任何 feature；`shared/` 只放无业务归属或明确通用的能力
  （KLineChart、AccountSwitcher、SourceBadge、api client、格式化/指标纯函数）。
- **路由只在 `router.ts` 注册**；feature 不各自注册路由、不提供隐藏入口。
- **store 归属**：全局账号/主题/权限在 `shared/stores`；页面级状态在 feature 内；
  同一数据被 ≥2 页面消费时下沉 store，而不是组件内各自拉取。
- **API 按域**：跨 feature 的查询（订单/成交/持仓）放 `shared/api` 或单一 feature 出口，
  其他 feature 经出口使用；禁止复制 API 封装与错误翻译。
- **已知例外**：现有 `views/components/api/stores/lib` 扁平结构在迁移完成前继续可用；
  新增 R-26 页面不得再往旧 `views/` 里堆第二套工作台。

### 5.1 R-26 工作台路由定稿（2026-12-01）

- **唯一路由 = `/dashboard`**：原 `HomeView` 路径就地升级为交易工作台；侧栏名称“交易工作台”。
- **不新增 `/trading`**；**不做旧路由重定向**（不保留 `/trading → /dashboard` 一类兼容行）。
  历史 `/trading` 兼容行按 INV-ARCH-04 同批删除，不把 redirect 当作工作台入口。
- `/protective-orders` 直接 404（`NotFound`）：无重定向、无别名、无隐藏菜单。
- 路由只在 `router.ts` 注册；`features/trading-desk` 不自行注册路由、不提供隐藏入口。
- 检验：`/dashboard` 渲染工作台且默认持仓；`/trading` 不再渲染工作台（删除后为 404）；
  `rg 'path: "/trading"|path: "/protective-orders"|redirect: "/trading"' frontend/src/router.ts` 为 0
  （注释中的历史说明不算入口）。

## 6. 保护单唯一入口与删除规则

**唯一用户可见管理入口 = 交易工作台的「保护单」Tab。**

允许的创建/维护方式（不是“管理入口”）：

- 工作台保护单 Tab：新建、筛选、改价、撤销、OCO 组改价（唯一管理页）。
- 下单面板（品种详情 `/market/:symbol`）：开仓时附带止损/止盈，成交后由后端生成保护单（创建入口）。
- 策略代码/SDK：维护自己实例创建的保护单（程序入口，不是用户管理页）。
- K 线拖线：单腿快捷编辑手势，只 PATCH 被拖单腿；**不是独立管理入口**，不新增成组拖线。

删除规则：

- `/protective-orders` 路由、侧栏入口、页面标题映射、`ProtectiveOrdersView.vue`、专用测试
  在保护单 Tab 上线**同一批删除**；**直接 404，不做重定向、不保留别名、不保留隐藏菜单**。
- 后端 `/api/protective-orders` 是能力 API，**保留**；删除的只是前端独立管理页面。
- 禁止新增第二管理页/第二套管理弹窗；保护单组件放 `features/protection`，由 trading-desk 组合。
- 删除后必须无残留：`rg '"/protective-orders"' frontend/src` 为 0、
  `rg 'ProtectiveOrdersView|OpenOrdersCard' frontend/src frontend/tests` 为 0；
  `"/api/protective-orders"` 能力 API、mock 字符串与 404 验收用例（`trading_desk.spec.ts`）保留，不算入口残留。

### 6.1 策略侧更新保护单（R-08 程序入口，2026-12-05 定稿）

- **唯一程序入口**：当前 SDK `ctx.update_protective`（声明动作）→ 父进程专用
  `update_strategy_protective_order`；worker 只回传动作，不直连 DB；生产路径不变。
- **身份不可伪造**：只接受父进程注入的 `spec.instance_id/spec.account_id`（账号为空 fail-closed）；
  策略请求参数不得包含 `protective_id/instance_id/account_id/contract/owner_id`。
- **只动本实例 ARMED 单腿**：定位键 `(instance_id, account_id, ownership.contract, symbol, kind)`
  按 ARMED 行唯一匹配；0 行 `NOT_FOUND`（不泄露他人单）、多行 `AMBIGUOUS`，均不自动选；
  数量 ≤ 父单剩余，无法可信计算时只允许价格更新。
- **成组仍只走人工**：OCO 整组改价只 `PATCH /oco/{group}`；K 线拖线只 `PATCH /{id}` 单腿，
  不改兄弟腿；策略不提供整组更新。
- **人工只读不变**：人工 API 对策略维护单仍 409 `PROTECTIVE_STRATEGY_MANAGED`；
  服务层无 `allow_strategy_managed` 旁路，禁止以任何隐藏开关复活。

## 7. 跨模块不变量（INV-ARCH）

逐条可检验；违反任一条视为 P0。

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-ARCH-01 | **单一 domain 核心、双端口**：回测与实盘共用同一套策略/风控/执行契约，不为回测复制业务规则 | 回测/实盘入口共用 service；reviewer 检查分叉；相关回归 |
| INV-ARCH-02 | **单一 ownership**：同账号同品种同一时刻只有一条 ownership；策略/手动/保护单/换月均不得绕过 | ownership 唯一约束 + `OWNERSHIP_CONFLICT` 负路径测试；`rg "trade.order"` 发布点必须经统一执行入口 |
| INV-ARCH-03 | **单一实现入口**：每个用户可见能力只有一个路由/页面/组件入口 | 路由表与侧栏唯一；删除旧入口后 `rg` 为 0 |
| INV-ARCH-04 | **删除旧实现**：替换即删，禁止新旧并行、注释保留、隐藏别名、“以后再说” | `ruff`/`mypy`/`vue-tsc`；vulture/knip（引入后）；reviewer 检查旧调用点/旧路由/旧 DTO/旧测试 |
| INV-ARCH-05 | **fail-closed**：查询/对账/行情/凭证/权限/分页参数失败一律拒绝或显式错误，禁止静默空值/降级 | 错误路径测试；`except: pass`/空列表兜底审查 |
| INV-ARCH-06 | **时区唯一**：容器 `TZ=Asia/Shanghai`，只用本地 `datetime.now()`；禁止自行 +8/tz 转换；K 线统一 tqsdk START 戳 | `rg "hours=8|utcnow|astimezone" backend/src` 白名单审查；K 线测试 |
| INV-ARCH-07 | **account_id 全链路**：Trade/DailyPnl/Settlement/Position/查询/策略恢复/保护单/对账键均带账号维度 | 多账号隔离测试；查询参数/索引审查 |
| INV-ARCH-08 | **模块依赖单向**：禁止循环、禁止跨模块内部 import、processes 不承载业务规则 | `rg "import.*infrastructure" domain` 为空；reviewer 检查；后续可加架构检查脚本 |
| INV-ARCH-09 | **前端跨 feature 只经出口**；shared 不依赖 feature；不照搬 DDD | `python3 scripts/quality/frontend_boundaries.py check`（feature map/未归类/新增边/环）；import 审查；`vue-tsc`；reviewer |
| INV-ARCH-10 | **保护单唯一管理入口**：工作台 Tab；旧 `/protective-orders` 直接 404，无重定向/别名 | E2E 深链 404；`rg '"/protective-orders"' frontend/src` 为 0、`rg 'ProtectiveOrdersView|OpenOrdersCard' frontend/src frontend/tests` 为 0（API/mock 与 404 断言除外） |
| INV-ARCH-11 | **K 线定位在工作台内抽屉**：点成交行 K 线图标打开抽屉并定位；详情↔抽屉共享周期与存储键，**默认 day**（可切 1m/3m/5m/15m/30m/60m/4h/day），重开/切成交不重置；不引入跨页面返回链；关闭保留 Tab/分页/筛选/行高亮 | E2E：URL 不变、默认 day、含 4h、共享周期不重置、状态保留、目标 bar/行高亮 |
| INV-ARCH-12 | **R-12 口径**：OCO 成组改价只走表单 `PATCH /oco/{group}`；K 线拖线只改被拖单腿；不新增 K 线成组拖线 | E2E/单测断言 PATCH 目标与次数 |
| INV-ARCH-13 | **R-11.9 口径**：运行时同账号同品种单一 ownership 不变；扫描为多信号周期 + 单执行周期，候选线性执行，不并行持仓 | 扫描/回测并发断言；ownership 负路径 |
| INV-ARCH-14 | **委托只读、查看他人只读**：委托 Tab 无写操作；admin 查看他人 owner 时全部写操作禁用，后端兜底 | E2E 断言无按钮/无写请求；权限测试 |
| INV-ARCH-15 | **API 契约单一真相**：代码/OpenAPI > 文档；前端不自行重算权威字段（浮盈/权益/成交盈亏） | 契约测试；reviewer；文档与 OpenAPI 对照 |
| INV-ARCH-16 | **可观测即默认**：信号、风控拒绝、保护单触发/撤销、换月执行全量落库/审计 | 审计/风险事件测试与 SQL 证据 |
| INV-ARCH-17 | **不微服务/不过度 DDD/前端不照搬 DDD** | 架构评审；新增依赖/中间件需用户确认 |
| INV-ARCH-18 | **策略侧保护单更新唯一程序入口**：仅 `ctx.update_protective` → 父进程专用服务；只本实例/本账号 ARMED、按 `(instance, account, ownership.contract, symbol, kind)` 唯一定位；不暴露 `protective_id`/归属字段；数量 ≤ 父单剩余；人工 API 对策略单仍 409；无 `allow_strategy_managed` 旁路 | 负路径测试（越权/他人/非 ARMED/歧义/数量超限）；`rg "allow_strategy_managed" backend/src` 为 0（测试负路径除外）；审计 `detail.source="strategy"` |
| INV-ARCH-19 | **周期标签唯一**：SDK `ctx.interval`/`Bar.interval`、STRATEGY_PLAN、Parquet、扫描/报告统一 `1m/3m/5m/15m/30m/60m/4h/day`；**60 分钟为 `60m`，无 `1h` 别名** | 周期测试；`rg "['\"]1h['\"]" backend/src` 白名单审查；dry-run/回测/实盘同口径 |
| INV-ARCH-20 | **dry-run 保护单更新零副作用**：`_DryRunCodeRuntime` 跳过 `PROTECTIVE_UPDATE`（不访问 DB、不写审计/RiskEvent），不因无账号/归属把整次检查判 FAIL；生产 `StrategyLiveRuntime` 路径不变；其余写动作仍受 §10 零真实交易边界约束 | 含 `ctx.update_protective` 的保存/启动 dry-run 单测；dry-run 前后业务表行数不变 |

## 8. 已知例外与豁免

- **F-80-C（EXEMPT）**：LIVE 真实 CTP 无行情时的页面展示按用户决定 **EXEMPT/SKIPPED**，不再是待办；
  唯一入口仍是工作台保护单 Tab；CTP subscribe/unsubscribe 真实协议路径已 PASS（F-80-E 已 VD）；
  本架构文档不要求该 UI 真实验收，也不安排真实 T3。
- **保护单真实 T3（`T3-PROTECTIVE`）**：真实 CTP 触发/成交联动/断线恢复未做，登记 `backlog.md §1.4`；
  按用户 2026-12 的 PASS(SIM) 口径接受，属非阻塞例外；不得以隔离栈/mock E2E 宣称真实实盘已验证。
- **E2E 隔离栈**：全量 E2E 为隔离栈（mock API/真实后端混合），不是真实 CTP T3；证据口径见 `test.md`。
- **批次 4/5 收口后无兼容旁路**：`allow_strategy_managed`、前端独立 `/protective-orders` 路由、
  成组拖线均不存在，不保留别名/重定向/隐藏开关；发现残留按 INV-ARCH-04/10 处理。
- **processes 存量业务编排**：`trade_gateway`/`strategy_core` 等仍有保护单/策略循环逻辑，
  属历史现状；不得据此把新业务继续堆进 processes，按“触碰即迁”逐步下沉。
- **后端旧目录扁平结构**：后端 `trading/` 大包在迁移完成前继续存在；新增代码遵守目标边界即可，
  不要求一次搬迁。前端业务视图已在 G-12 迁入 `features/`，`views/` 只留应用壳。
- **数据源不可得**：真实 T3/外部账号等按 `docs/agents/test.md` 记 BLOCKED/EXEMPT，不判代码失败。

## 9. 架构变更流程

1. 修改本文必须同时给出：变更动机、受影响模块/依赖方向、迁移步骤、检验方式。
2. 与既有“重大架构决策”冲突时，列冲突点交主 agent/用户裁决，不自行推翻。
3. 新增跨模块依赖、引入新中间件/网络服务、改变保护单唯一入口、改变前端 feature 边界，
   均视为架构变更，需设计页 + 用户确认。
4. 批次执行中只允许按已批准计划推进；发现需要改架构边界，停批回 architect，
   不“顺手扩范围”。

## 10. R-09 dry-run 能力边界（策略编辑器批）

> 定位：策略编辑器批（R-01/03/09）内的**运行检查**能力，不是回测、不是实盘影子交易。
> 完整方向按用户 2026-12-01 确认；验收口径 `PASS(SIM)`，不宣称真实实盘 T3。

**能力范围（尽量完整，按可独立测试的子能力组织）**：

1. **触发时机**：保存/启动策略时执行运行检查；检查结果作为保存/启动的门禁证据。
2. **代码加载与静态检查**：加载版本源码；语法、import 白名单、敏感名、入口映射校验。
3. **bwrap 启动**：真实 bwrap 中启动策略 worker，复用 live sandbox 限制
   （无网络、无凭证、只读源码、rlimit、单事件超时）；沙箱不可用即失败，不降级父进程执行。
4. **样例短模拟**：用样例 bar 序列跑多品种/多周期短模拟（覆盖加载、运行、退出）；
   bar 序列为固定样例或显式输入，不依赖实时行情。
5. **fake broker**：模拟成交/回报，输出动作序列/拒绝原因/日志/耗时；不连真实 CTP。
6. **异常与合法性**：策略异常、非法 intent、基本 ownership 冲突、基本风控拒绝、超时均返回
   明确错误码/中文原因，不静默吞掉。

**硬边界（逐条可检验）**：

- **零真实交易/零网络**：不发布 `trade.order`，不写 `strategy_order_intents`、orders、positions、
  protective_orders；不连真实柜台/行情/外部网络。
- **保护单更新 no-op**：`_DryRunCodeRuntime` 对 `PROTECTIVE_UPDATE` 跳过执行
  （不访问 DB、不写审计/RiskEvent），生产 `StrategyLiveRuntime` 路径不变；dry-run 不因策略调用
  `ctx.update_protective` 而失败或产生副作用。
- **零运行态污染**：不写生产实例运行态 Redis（或写独立 dry-run 命名空间并在结束后清理）。
- **fail-closed**：dry-run 失败时拒绝保存/启动，**不得启动 LIVE 实例**；禁止跳过检查、
  禁止父进程执行用户代码兜底、禁止把“检查不可用”当作通过。
- **不冒充回测**：不生成回测 run/report，不替代 R-11.9/11.12；回测结果另由回测链路验收。

**验收口径（分层，供 test 消费）**：

- 最小启动层：bwrap 可启动 + 语法/import/入口检查 + 空/单 bar 短跑。
- 短样例模拟层：多品种/多周期样例 bar + fake broker，验证运行、intent 合法性、基本
  ownership/风控、异常/超时。
- 结论：两层 `PASS(SIM)` 即满足 R-09 运行检查验收；**不要求真实 CTP/真实实盘 T3**，
  也不得以此宣称真实实盘已验证。
