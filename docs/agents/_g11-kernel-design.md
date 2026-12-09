# G-11 kernel 解耦设计：解除 `common ↔ trading.domain` 双向依赖

> 状态：设计页（待主 agent/用户确认后派发）；只读审计，不含实现代码。
> 日期：2026-12-09；适用：`backend/src/futures_trading/common/` 与 `trading/domain/`。
> 纪律来源：`docs/agents/architect.md`、`AGENTS.md`「业务域路由」、`docs/agents/architecture.md §3`。
> 现状证据：G-08 收口后 `quality-baseline.md §3.11` 明确「common 与 domain 的共享类型依赖保留现状；
> 完整 layers 暂不把 common/domain 纳入」。G-11 即清零该残余。

## 0. 背景与目标（一句话）

把 kernel（`common/`）对 `trading.domain` 的 4 处直接 import 清零，使依赖方向恢复为
**`domain → kernel` 单向**，并把 `common`/`domain` 纳入 import-linter 全层契约。

## 1. 现状审计（全量符号）

### 1.1 `common → domain` 直接 import（4 个文件、6 条 import、10 个直接符号）

| # | 来源（common） | 导入符号 | 目标（domain） | 分类 |
|---|---|---|---|---|
| 1 | `common/order_dto.py:12` | `Offset`、`PriceType`、`make_idempotency_key` | `trading/domain/model/order.py` | 枚举 ×2 + 纯函数 ×1 |
| 2 | `common/order_dto.py:13` | `Direction` | `trading/domain/model/signal.py` | 枚举 |
| 3 | `common/ports.py:17` | `Order` | `trading/domain/model/order.py` | 实体/聚合根 |
| 4 | `common/ports.py:18` | `Position` | `trading/domain/model/position.py` | 实体 |
| 5 | `common/risk_ports.py:24` | `CostProfile` | `trading/domain/service/cost_model.py` | 值对象/冻结 dataclass |
| 6 | `common/instrument_registry.py:15` | `ContractStatus`、`Exchange`、`Instrument` | `trading/domain/model/instrument.py` | 枚举 ×2 + 实体/元数据值对象 |

**契约间接依赖**（未直接 import，但随上述符号进入 kernel 的类型）：

- `CostProfile` 字段依赖：`CommissionMode`、`CloseBucket`、`SlippageMode`、`CostSource`
  （`domain/service/cost_model.py` 顶部枚举）。
- `Instrument` 依赖：`TradingSession` 值对象、`is_contract_of()` 纯函数、
  `SHFE_LIKE_EXCHANGES` 常量、`ContractStatus`/`Exchange` 枚举。
- `Order` 依赖：`OrderStatus` 枚举、`make_idempotency_key()`（状态机/幂等规则仍属 domain）。

**端口分类**：

- `OrderPort`、`AccountPort`（`common/ports.py`）：端口契约本身在 kernel，但方法签名引用域实体
  `Order`/`Position`，是本轮 `common → domain` 的直接来源。
- `MarketDataPort`、`ClockPort`（`common/ports.py`）：只依赖 kernel `Bar`/标准库，无 domain 依赖。
- `PositionReadPort`、`CostProfileReadPort`（`common/risk_ports.py`）：kernel 端口；
  `PositionSnapshot` 已是 kernel DTO，`CostProfileReadPort` 依赖 `CostProfile`（K1 后消除）。

### 1.2 `domain → common` 直接 import（14 个文件、12 个去重符号）

| 符号 | 分类 | 使用文件（domain 内） |
|---|---|---|
| `Price` / `Quantity` / `Money` | 纯值类型（NewType[Decimal]） | `model/order.py`、`model/position.py`、`model/instrument.py`、`model/portfolio.py`、`model/strategy.py`、`service/cost_model.py`、`service/risk_engine.py`、`service/position_sizer.py`、`roll_policy.py`、`strategy_ir/indicators.py`（仅 ZERO） |
| `ZERO` / `ONE` | 纯常量 | 全部上述模型/服务 |
| `round_to_tick` / `floor_to_int` | 纯函数 | `model/instrument.py`、`roll_policy.py`、`service/position_sizer.py` |
| `DomainError` / `ValidationError` / `InvariantViolationError` | 错误基类 | `domain/errors.py`、`model/instrument.py`、`model/portfolio.py`、`model/strategy.py`、`service/cost_model.py`、`service/position_sizer.py`、`strategy_contract.py`、`roll_policy.py` |
| `known_symbols` / `NO_SOURCE_SYMBOLS` | 注册表查询/数据常量 | `strategy_plan/validator.py` |

### 1.3 环（当前可运行但架构上不成立）

- **C1**：`common.order_dto → domain.model.order/signal → common.types/errors`
- **C2**：`common.ports → domain.model.order/position → common.types/errors`
- **C3**：`common.risk_ports → domain.service.cost_model → common.types/errors`
- **C4（显式双向）**：`domain.strategy_plan.validator → common.instrument_registry →
  domain.model.instrument → common.errors/types`，同时 `common.instrument_registry` 反向依赖 domain。

> 说明：`common` 内的 `.trading_calendar` 是 kernel 内部模块，不属于 `trading.domain`，不计入本问题。

### 1.4 G-08 结果与本设计的关系

G-08 已完成：跨域业务边 0、向上边 0、`infra→application` 例外 0、4 条 import-linter 契约 kept；
`common/` 已成为 kernel 的物理落点。G-08 的残留是非业务包之间的共享类型依赖，
不是业务域路由问题。G-11 只做 kernel/domain 收口，不改业务域包、不改 DB/API/状态机。

## 2. 不变量（设计必须始终成立）

| 编号 | 不变量 | 检验 |
|---|---|---|
| G11-INV-01 | `common/` 不得 import `trading.domain`（含相对 import 与间接链） | `lint-imports` 的 `kernel-purity` 契约 kept；§8 命令为 0 |
| G11-INV-02 | 依赖方向唯一：`domain → kernel`；`domain` 不 import application/infrastructure/router/processes（G-08 既有） | `domain-purity` + `full-layers` kept |
| G11-INV-03 | 以域实体为契约的端口只能依赖 domain 实体；kernel 端口只依赖 kernel DTO/值 | `common/ports.py` 不出现 `Order`/`Position`；`domain/ports.py` 只 import kernel + domain |
| G11-INV-04 | 共享契约只允许一个物理归属：kernel（`common/`）；禁止同一枚举/值对象在 kernel 与 domain 各定义一份 | 旧定义路径 grep 为 0；reviewer 检查 |
| G11-INV-05 | 枚举语义不变：仍为 `StrEnum`，枚举值字符串、`str(enum)` 结果、`is` 比较不变 | `test_order.py`、`test_ctp_mapping.py`；幂等键断言 |
| G11-INV-06 | 幂等键字节级不变：`make_idempotency_key` 的输入顺序、拼接符、sha256 截断长度不变 | 同 key 重算结果一致；R1a 订单/回测用例 |
| G11-INV-07 | `CostProfile` 快照 JSON 的 key、值格式（Decimal→str、date→ISO、枚举→value）不变 | `test_cost_model.py`；cost_snapshot_hash 对拍 |
| G11-INV-08 | `Instrument` 元数据字段、校验规则、`instrument_catalog.json` 路径与内容不变 | `test_instrument.py`；品种/行情用例 |
| G11-INV-09 | 替换即删：不保留旧模块 re-export/兼容 shim/别名；旧 import 路径为 0 | §8 的 grep 验收 |
| G11-INV-10 | 本改造不改业务行为、DB schema、API、交易状态机、账号隔离、时区口径 | R0f/R1 全绿；reviewer 只审 diff |

## 3. 方案

### 3.1 归属总原则

- **kernel（`common/`）**：跨模块共享、无交易业务规则的类型/枚举/纯函数/序列化契约/端口协议。
- **domain（`trading/domain/`）**：承载交易不变量的聚合根、实体、领域服务、状态机、计算规则。
- 规则：**能不放 kernel 的不放**；放进 kernel 的必须不 import domain、不含订单/持仓/行情规则。

### 3.2 符号归属决策

| 符号/能力 | 当前归属 | 目标归属 | 理由 |
|---|---|---|---|
| `Direction`、`Offset`、`PriceType` | domain | **kernel** `common/order_contract.py` | `OrderCommand` 的字段类型；纯枚举，无业务行为（`Direction.opposite` 仅派生） |
| `make_idempotency_key` | domain | **kernel** 同上 | `OrderCommand.idempotency_key` 需要；纯函数，是跨模块幂等契约 |
| `OrderStatus` | domain | **留 domain** | 订单状态机的合法迁移表属于聚合根规则；kernel 不需要 |
| `Order`、`Position`、`Fill`、`Signal`、`Portfolio`、`Strategy` | domain | **留 domain** | 聚合根/实体，含状态迁移、持仓驱动、盈亏等业务不变量 |
| `CostProfile` + `CommissionMode`/`CloseBucket`/`SlippageMode`/`CostSource` + `SlippageConfig` | domain | **kernel** `common/cost_contract.py` | 只读配置值对象，被 risk/settlement/backtest 共享；不含计算规则 |
| `profile_to_payload` / `profile_from_payload` 及 Decimal/date/enum 序列化 helper | domain | **kernel** 同上 | JSON 快照契约被 bwrap/报告共用；只依赖 `CostProfile` |
| `CostProfileIncompleteError` | domain | **kernel** `common/errors.py`（或 `cost_contract.py`） | `CostProfile.__post_init__` 需要它；属于配置不完整，不是交易业务规则 |
| `CostModel`、`CommissionDetail`、`cost_model_to_snapshot/from_snapshot/hash`、`profile_report_value` | domain | **留 domain** `service/cost_model.py` | 手续费/保证金/滑点计算规则；依赖 `CostModel` 的编排 |
| `OrderPort`、`AccountPort` | common | **`trading/domain/ports.py`（推荐）** | 契约直接使用域实体 `Order`/`Position`；端口由 domain 定义、infra 实现，符合依赖倒置 |
| `MarketDataPort`、`ClockPort` | common | **留 kernel** `common/ports.py` | 只依赖 kernel `Bar`/标准库；无域实体 |
| `PositionReadPort`、`PositionSnapshot` | common | **留 kernel** `common/risk_ports.py` | 已是 DTO 契约；execution 实现、risk 消费 |
| `CostProfileReadPort`、`CostProfileSnapshot`、`CostProfileUnavailable` | common | **留 kernel** `common/risk_ports.py` | K1 上移 `CostProfile` 后自动只依赖 kernel |
| `Exchange`、`ContractStatus`、`TradingSession`、`Instrument`、`is_contract_of`、`SHFE_LIKE_EXCHANGES` | domain | **kernel** `common/instrument.py` | 品种元数据是 kernel 职责（architecture §2 明确「品种注册表」）；校验仅数据完整性 |
| `instrument_registry`、`get_instrument`、`known_symbols`、`NO_SOURCE_SYMBOLS`、`instrument_catalog.json` | common | **留 kernel**，仅改 import 来源 | 注册表含文件 I/O，不能进 domain；router/processes/application 共 35 处使用 |
| `OrderCommand`、`Bar`、`Tick`、账号凭证 DTO/端口 | common | **不变** | G-08 已下沉，无 domain 依赖（K1 后 `OrderCommand` 彻底无） |

### 3.3 端口方案：分家，不泛型化（推荐）

推荐把 `OrderPort`/`AccountPort` 移到 `trading/domain/ports.py`：

- `OrderPort.submit(OrderCommand) -> Order`、`cancel/query -> Order`；
- `AccountPort.balance() -> Money`、`positions() -> Sequence[Position]`。

`common/ports.py` 只保留 `MarketDataPort`/`ClockPort`（依赖 `Bar`、`datetime`、`Money`），
不再 import `Order`/`Position`/`OrderCommand`。实现方（`ctp/adapters.py`、`backtest_broker.py`、
`bus_order_port.py`）改为实现/导入 domain 端口；`infra → domain` 是 architecture 允许方向。

**为什么不选泛型化（备选）**：

- `OrderPort(Protocol[OrderT])` / `AccountPort(Protocol[PositionT])` 可以让 `common` 不 import domain，
  但端口契约会从「唯一可移植契约」降为「需调用方绑定域类型」，mypy 收窄能力下降；
  且 `@runtime_checkable` 与参数化泛型组合有边界坑。
- 现有生产代码唯一的 `isinstance` 是对具体 `BusOrderPort`，不改 Protocol；因此泛型在运行时可行，
  但收益低、类型表达更绕。仅当主 agent/用户不接受「端口移回 domain」时启用。

> **架构冲突点**：G-08 设计页与 `architecture.md §3` 有「端口协议放 kernel」的表述。
> 本设计将其精确化为：**跨模块端口放 kernel；以域实体为参数的 domain 端口归 domain**。
> 这是对字面的收窄，不推翻「存在环时端口放 kernel」的原则。需用户确认（见 §10）。

### 3.4 `instrument_registry` 如何归位

**结论：注册表留在 kernel（`common/instrument_registry.py`），把 `Instrument` 等元数据类型上移 kernel。**

- registry 的职责是「内置 `_SPECS` + `instrument_catalog.json` + 查询函数」，含文件读取；
  domain 不应做 I/O（`cost_model.py` 的注释也明确 domain 不依赖交易日历 I/O）。
- registry 被 router、processes、7 个 application 域共 35 处使用；搬到 domain 会把「kernel 数据服务」
  变成「domain 实现」，迫使 application/processes 反向依赖 domain 的 I/O，反而扩大耦合。
- 上移 `Instrument` 后，registry 只依赖 `common.instrument`，C4 环消失；
  `domain/strategy_plan/validator.py` 继续 import `common.instrument_registry` 的
  `known_symbols`/`NO_SOURCE_SYMBOLS`（数据查询，不是实现细节），方向为 domain→kernel，合法。
- 不把注册表改成 Protocol/端口：没有第二个实现，也无回测/实盘分叉需求；引入 Protocol 只增加装配成本。

### 3.5 是否引入 `trading/contracts` 中间层

**不引入。** 理由：

1. 架构基线是模块化单体，明确「不过度 DDD、不新增层」；当前 `common/` 就是 kernel 的物理落点。
2. 新增 `trading/contracts` 会形成 `kernel ← contracts ← domain` 的第四层共享包，
   必须重写 import-linter layers，并迁移 router/processes/platform 的引用；收益仅是「文件更分散」。
3. 真正要解决的是「kernel 反向依赖 domain」，把共享类型放进 kernel 即可；
   多一个中间层不会自动消除反向依赖，反而增加「类型放 contracts 还是 kernel」的裁决成本。
4. 若未来 kernel 文件过多，**在 `common/` 内按主题建子包**（如 `common/contracts/order.py`、
   `common/contracts/cost.py`）仍属于 kernel，不改变层序；不新建顶层包。

### 3.6 目标依赖图

```text
processes / router / infrastructure
        │  （装配/实现）
        ▼
trading/application/<domain>  （7 域，层序不变）
        │
        ▼
trading/domain   ──只允许──▶  common（kernel）
        │                         ▲
        └──── 不得反向 ────────────┘

common（kernel）：不 import 任何 trading.*
```

## 4. 影响面与改动顺序

| 批次 | 新增 | 主要修改 | 删除/旧路径 |
|---|---|---|---|
| K1 | `common/order_contract.py`、`common/cost_contract.py` | `common/order_dto.py`、`common/risk_ports.py`、`common/errors.py`、`domain/model/order.py`、`domain/model/signal.py`、`domain/service/cost_model.py`；所有引用枚举/`CostProfile` 的文件与测试 | `domain` 内 `Offset/PriceType/Direction/make_idempotency_key/CostProfile/CommissionMode/SlippageMode/CostSource/CloseBucket/SlippageConfig` 定义 |
| K2 | `trading/domain/ports.py` | `common/ports.py` 收缩；`infrastructure/ctp/adapters.py`、`application/execution/executor.py`、`application/strategy/backtest/signal_pipeline.py`、`infrastructure/messaging/bus_order_port.py`、`infrastructure/backtest/backtest_broker.py` 及测试 | `common/ports.py` 中 `OrderPort/AccountPort` 与 `Order/Position` import |
| K3 | `common/instrument.py` | `common/instrument_registry.py`、`domain/strategy_plan/validator.py`、全量 `domain.model.instrument` 引用（src 约 20+ 文件、tests 约 33 文件） | `trading/domain/model/instrument.py` |
| K4 | — | `.importlinter`（`full-layers` 替换 `module-layers` + `kernel-purity`）；`quality-baseline.md`、`architecture.md §3/§8`、`AGENTS.md` 域路由、`workflow.md` preflight | 本设计页（闭环后由 product 删除） |

改动顺序：K1 → K2 → K3 → K4；K2 与 K3 技术上无互相依赖，但按序执行可让每批 diff 更小、
reviewer 更易审；不建议合并。

## 5. 失败路径（fail-closed，禁止静默降级）

| 步骤 | 失败表现 | 行为 |
|---|---|---|
| K1 枚举上移 | `str(enum)`/序列化/幂等键断言变化；订单/CTP 映射失败 | **停批**；恢复枚举基类与值、补判别测试；不得用 `__str__` 兼容或旧值映射兜底 |
| K1 CostProfile 上移 | 构造错误类型变化、快照 hash 变化、缺字段不再 fail-closed | **停批**；优先恢复错误类型与字段校验，不放宽为默认值 |
| K2 端口移动 | 出现新的 `common → domain` 或 `infra → application`；import-linter 失败 | **停批**；删除本批 diff；禁止新增 `ignore_imports`（计划内临时例外仅 K1/K2 的 kernel-purity 两条，K4 必须清零） |
| K2 端口移动 | 回测 broker/CTP adapter 契约测试失败 | **停批**；按端口契约修正实现签名，不改业务语义 |
| K3 Instrument 上移 | 漏改 import 导致 `ImportError`；`instrument_catalog.json` 路径失效导致品种缺失 | **停批**；修 import/路径；不得保留 `domain/model/instrument.py` 兼容 shim，也不得让 registry 在缺目录时静默返回空表 |
| K3 注册表 | `domain.strategy_plan.validator` 无法获得品种数据 | **停批**；registry 留 kernel 并修 import，不把 registry 搬进 domain |
| K4 full-layers | 暴露存量跨层依赖（如 `platform → domain`、`infrastructure` 的合法/非法边） | **停批**；登记 baseline（只减不增）或另立批次；不得把存量依赖塞进本批、不得静默 ignore |
| 测试 patch | patch 目标随模块移动失效 | 更新 patch 目标并保持断言；不得删断言或改业务代码迁就测试 |
| 任意批次 | 需要改 DB/API/状态机/账号隔离/时区口径才能通过 | **停批**，回 architect/主 agent；G-11 不允许改业务契约 |

## 6. 批次矩阵（可独立开会话执行）

> 每批硬约束流程（项目惯例）：实现前 1 页设计 → 只改本批范围 → 受影响测试 + R1 一次 →
> reviewer 只审本批 diff → 最多 2 轮修复。矩阵即跨会话交接物。

### K1 · 纯枚举/值对象上移

| 项 | 内容 |
|---|---|
| 范围 | `Direction`/`Offset`/`PriceType`/`make_idempotency_key` → `common/order_contract.py`；`CostProfile`/四个枚举/`SlippageConfig`/profile 快照 helper/`CostProfileIncompleteError` → `common/cost_contract.py`（错误可放 `common/errors.py`）；`OrderStatus`/`Order`/`Position`/`CostModel` 留 domain |
| 依赖 | 无 |
| 必须守住 | G11-INV-01（本条完成后 `common` 仅剩 `ports.py`、`instrument_registry.py` 两处 domain import）、G11-INV-05/06/07、G11-INV-09 |
| 测试 | `bash scripts/agent/test.sh pytest tests/domain/test_order.py tests/domain/test_cost_model.py tests/infrastructure/test_ctp_mapping.py tests/infrastructure/test_backtest_cost.py -q`；`bash scripts/agent/test.sh r1a` |
| import-linter | 新增 `kernel-purity`（forbidden: `common` → `trading.domain`），临时 `ignore_imports` 只列 `common.ports`、`common.instrument_registry` 两条；K1 后不得新增 |
| 交付物 | 两个 kernel 模块；domain 旧定义删除；引用点 import 更新；上述测试绿；本批 1 页设计（实现者写） |
| 独立验收 | 见 G11-AC-05/06/07/08 |

### K2 · 端口归位

| 项 | 内容 |
|---|---|
| 范围 | 新增 `trading/domain/ports.py`（`OrderPort`/`AccountPort`）；`common/ports.py` 只留 `MarketDataPort`/`ClockPort`；更新 5 个生产文件与相关测试 import |
| 依赖 | K1（`OrderCommand` 已无 domain 依赖） |
| 必须守住 | G11-INV-03、G11-INV-09；domain 不得 import `common.ports` 的实体端口；`infra → application` 不得新增 |
| 测试 | `bash scripts/agent/test.sh pytest tests/infrastructure/test_ctp_adapters.py tests/infrastructure/test_bus_order_port.py tests/infrastructure/test_backtest_broker.py tests/application/test_execution.py -q`；`bash scripts/agent/test.sh r1c` |
| import-linter | `kernel-purity` 删除 `common.ports` 例外（仅剩 `instrument_registry` 一条）；`domain-purity`/`infrastructure-boundary` 保持 |
| 交付物 | domain 端口模块；common 端口收缩；实现方/调用方 import 更新；测试绿 |
| 独立验收 | G11-AC-09 |

### K3 · `instrument_registry` 收口

| 项 | 内容 |
|---|---|
| 范围 | 新增 `common/instrument.py`（`Exchange`/`ContractStatus`/`TradingSession`/`Instrument`/`is_contract_of`/`SHFE_LIKE_EXCHANGES`）；`common/instrument_registry.py` 改 import kernel；删除 `domain/model/instrument.py`；全量更新 src/tests 引用 |
| 依赖 | K1（kernel 已有 `errors/types`；无 K2 硬依赖） |
| 必须守住 | G11-INV-01（本批后 common → domain 为 **0**）、G11-INV-08、G11-INV-09；registry 不得进 domain |
| 测试 | `bash scripts/agent/test.sh pytest tests/domain/test_instrument.py tests/domain/test_strategy_plan.py tests/processes/test_main_contract.py tests/application/test_runner.py -q`；`bash scripts/agent/test.sh r1a` + `r1c` |
| import-linter | `kernel-purity` 删除最后一条例外，达到 **0 ignore**；可加 `allow_indirect_imports = false`（默认） |
| 交付物 | kernel instrument 模块；registry 改 import；旧模块删除；全量旧路径 0；测试绿 |
| 独立验收 | G11-AC-04、G11-AC-05 |

### K4 · layers 收口与文档

| 项 | 内容 |
|---|---|
| 范围 | `.importlinter`：用 `full-layers` 替换 `module-layers`（7 个 application 域 + `trading.domain` + `common`），新增/锁定 `kernel-purity`；更新 `quality-baseline.md §3.11`、`architecture.md §3/§8`、`AGENTS.md`「业务域路由」、`workflow.md` preflight；设计页闭环 |
| 依赖 | K1–K3 |
| 必须守住 | G11-INV-01/02/04/09；不得保留两套重复方向规则（`module-layers` 被替换而非并存） |
| 测试 | `bash scripts/quality/ratchet.sh backend`；`bash scripts/agent/test.sh r0f` 一次；注入违规自测（见 G11-AC-11） |
| import-linter | 5 条契约 kept：`domain-purity`、`application-boundary`、`infrastructure-boundary`、`kernel-purity`、`full-layers` |
| 交付物 | 契约更新；文档更新；本章节闭环后由 product 沉淀教训并删除本设计页（git 保留） |
| 独立验收 | G11-AC-01/02/03/11/12/13 |

## 7. 风险与缓解

| 风险 | 触发点 | 缓解 |
|---|---|---|
| 循环依赖 | K1 若只改 import 而不搬 `CostProfile` 定义，或 K3 只改 registry 不搬 `Instrument`，仍会 `common→domain` | 每批以「符号定义搬走 + 旧定义删除」为完成条件；不接受 re-export 过渡 |
| 序列化 | `CostProfile` 快照 key/值格式、`Instrument` catalog JSON、`OrderCommand` 字段顺序 | 保持字段名/默认值/序列化 helper 不变；`cost_snapshot_hash` 对拍不变（B-4 基线 `ddd1da08` 若可复现） |
| 幂等键 | 枚举 `str()` 行为变化（StrEnum → Enum 会变成 `Offset.OPEN`） | 保持 `StrEnum` 与值字符串；`make_idempotency_key` 输入顺序/分隔符/截断长度不变；加判别测试 |
| CTP/回测兼容 | `OrderStatus`/`Offset`/`PriceType` 的值被 CTP 映射使用；回测 broker 依赖实体类型 | `OrderStatus` 留 domain；上移枚举保持值；CTP mapping/回测 broker 定向测试 |
| 测试 patch | 33 文件/67 处测试 import 路径变化；monkeypatch 依赖模块局部名 | 只改 import 路径与 patch 目标；不移除断言；`grep`/`pytest` 兜底 |
| `isinstance`/运行时 | 端口泛型化（备选）与 `@runtime_checkable` | 推荐主方案不用泛型；若用，保留具体类 `isinstance` 现状并加类型检查 |
| 平台层 | `platform/sandbox_protocol.py` 仍 import `Direction/Offset` | 上移后改 import kernel，属机械改动；不在本批引入 `platform` 层序（另立） |
| 大 diff 审查 | K1/K3 引用点很多 | 每批只做一种移动；reviewer 只审本批 diff；最多 2 轮 |

## 8. 验收标准（供 test 消费）

> 默认 workdir：`/home/autotoll/repos/AutoTradeSystem`；命令均给出退出码判定。
> 证据按 `docs/agents/test.md` 落盘（`--evidence g11-k<n>` 或日志）。

| 编号 | 验收项 | 命令/操作 | 判定 |
|---|---|---|---|
| G11-AC-01 | kernel/全层契约 | `cd backend && PYTHONPATH=src lint-imports --config .importlinter` | 退出 0；输出 5 条契约 `KEPT`（K4 后） |
| G11-AC-02 | 模块边界 ratchet | `python3 scripts/quality/module_boundaries.py check` | 退出 0；跨域业务边 0、向上边 0、无新增模块环 |
| G11-AC-03 | 后端质量总门禁 | `bash scripts/quality/ratchet.sh backend` | 退出 0 |
| G11-AC-04 | common 0 domain import | `cd backend/src/futures_trading && grep -rnF -e "from ..trading.domain" -e "futures_trading.trading.domain" common --include=*.py` | 无输出（0 行）；`-F` 忽略 docstring 中的普通叙述 |
| G11-AC-05 | 旧定义路径 0 | `test ! -f backend/src/futures_trading/trading/domain/model/instrument.py`；`cd backend/src/futures_trading && grep -rn -e "class Offset" -e "class PriceType" -e "class Direction" -e "class CostProfile" -e "class CommissionMode" -e "class SlippageMode" -e "class CostSource" -e "class CloseBucket" -e "def make_idempotency_key" trading/domain --include=*.py` | 文件不存在；grep 无输出 |
| G11-AC-06 | 旧 import 路径 0 | `cd backend && grep -rn -e "domain.model.instrument" -e "domain.service.cost_model import .*CostProfile" -e "common.ports import .*OrderPort" -e "common.ports import .*AccountPort" src tests --include=*.py` | 无输出（测试负路径除外） |
| G11-AC-07 | 幂等键/订单语义 | `bash scripts/agent/test.sh pytest tests/domain/test_order.py tests/infrastructure/test_ctp_mapping.py -q` | 0 failed/0 error；幂等键断言通过 |
| G11-AC-08 | 成本快照/序列化 | `bash scripts/agent/test.sh pytest tests/domain/test_cost_model.py tests/infrastructure/test_backtest_cost.py tests/application/test_equivalence_baseline.py -q` | 0 failed/0 error；`cost_snapshot_hash` 与基线一致（可得时） |
| G11-AC-09 | 端口/适配器契约 | `bash scripts/agent/test.sh pytest tests/infrastructure/test_ctp_adapters.py tests/infrastructure/test_bus_order_port.py tests/infrastructure/test_backtest_broker.py tests/application/test_execution.py -q` | 0 failed/0 error |
| G11-AC-10 | 品种/注册表 | `bash scripts/agent/test.sh pytest tests/domain/test_instrument.py tests/domain/test_strategy_plan.py tests/processes/test_main_contract.py -q` | 0 failed/0 error；catalog 路径有效 |
| G11-AC-11 | 契约有判别力（注入违规） | 临时在 `common/__init__.py` 追加 `from ..trading.domain.model.order import OrderStatus`，运行 G11-AC-01，然后撤销（不提交） | 注入后退出 **非 0**；撤销后 0 |
| G11-AC-12 | 全量回归 | `bash scripts/agent/test.sh r0f`（K4 批次门禁一次） | 0 failed/0 error；记录 collected/passed/skipped/耗时 |
| G11-AC-13 | 文档同步 | `grep -n -e "common.*domain" -e "kernel-purity" -e "full-layers" docs/agents/architecture.md docs/agents/quality-baseline.md AGENTS.md` | 文档明确「kernel 0 domain import；full layers 含 common/domain」 |

### 8.1 完成定义（DoD，三条缺一不可）

1. **common 0 domain import**：`lint-imports` 的 `kernel-purity` kept 且 0 ignore；
   G11-AC-04 无输出。
2. **full layers 纳入 common/domain**：`full-layers` 契约包含 7 个 application 域 +
   `trading.domain` + `common`，与 `kernel-purity`/`domain-purity` 一起 kept。
3. **旧路径 0**：`domain/model/instrument.py` 不存在；`Offset/PriceType/Direction/CostProfile`
   等旧定义不在 domain；旧 import 路径 grep 为 0；不保留 re-export/shim。


## 9. 非目标

- 不做 `trading/` → 顶层 `kernel/` 的大目录搬迁；`common/` 继续作为 kernel 物理落点。
- 不拆分 `trading/domain`（单一 domain 核心），不按业务域拆 domain 包。
- 不引入 `trading/contracts` 中间层、事件总线、CQRS/Repository 泛型。
- 不改业务行为、DB schema、API、订单状态机、账号隔离、时区口径。
- 不处理 `platform/`、`processes/`、`infrastructure/` 自身的层序债务（另立批次）。
- 不把 `instrument_registry` 改成 Protocol/端口（无第二实现）。
- 不新增兼容 shim/re-export；旧路径直接删除。

## 10. 需确认点

1. **端口归属**：推荐 `OrderPort`/`AccountPort` 移入 `trading/domain/ports.py`（以域实体为契约）。
   这与 G-08/architecture「端口协议放 kernel」的字面表述有冲突；本设计的收窄解释是
   「跨模块端口放 kernel，domain 实体端口归 domain」。若用户要求保持端口在 kernel，
   则改用泛型 `OrderPort[OrderT]`/`AccountPort[PositionT]`（备选，K2 范围与类型表达不同）。
2. **`Instrument` 上移 kernel**：architecture §2 已把「品种注册表」列 kernel，但 `Instrument`
   含校验与名义价值/保证金 helper。本设计认为其校验仅为数据完整性、不含交易规则，允许上移。
   若用户要求 `Instrument` 留 domain，则 registry 需改为返回 kernel DTO 或在 kernel 定义 Protocol，
   方案成本更高（不推荐）。
3. **`CostProfileIncompleteError` 归属**：随 `CostProfile` 上移 kernel 会改变异常类型所在模块；
   测试/调用点需同步。若不希望 kernel 携带该错误，可让 `CostProfile.__post_init__` 只抛
   `ValidationError`，把「配置不完整」语义留给 `CostModel`（需确认现有测试断言是否接受）。
4. **`full-layers` 替换 `module-layers`**：推荐替换而非并存，避免两套重复规则（quality-baseline
   原则）。若希望保留 `module-layers` 供 G-08 历史追溯，可并存但需明确 `full-layers` 为主规则。

## 11. 经验教训

- G-08 的 `rg "futures_trading.trading" common` 检查漏掉了相对 import（`from ..trading...`），
  导致「kernel 0 domain import」在 G-08 被误判为已满足。后续质量检查应以 AST/import-linter
  为准，不用字符串 grep 作为唯一门禁。
- 「kernel 允许引用 domain 纯类型」是过渡妥协，不是稳态；共享类型必须在 kernel **定义**，
  而不是从 domain 反向 import。类型移动应与「旧定义删除」同批，避免 re-export 长期化。
