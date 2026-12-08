# G-08 模块边界提取设计（不一次性搬目录）

> 状态：设计待主 agent/用户确认（2026-12-08）；owner=architect；实现前不得派发。
> 输入：`docs/agents/architecture.md §2–§4`、`docs/agents/quality-baseline.md §3.4/§7.1`、
> `backend/.importlinter`、`backend/src/futures_trading` 只读盘点（125 个 application 模块、60,469 行；
> 22 条 `infrastructure → application` 例外）。本文只读盘点得出，未改业务代码、未 commit。
> 生命周期：项目期执行文档；G-08 闭环后由 product 沉淀永久教训进角色卡/架构文档并删除，git 历史保留。

---

## 0. 背景与目标（一句话）

在不一次性搬迁 `trading/` 大包、不改行为/API/DB 的前提下，先用“文件→逻辑域映射 + AST import 图 + baseline”
冻结并阻止新增跨域内部依赖，再按 settlement→account→market_data→roll→execution→risk_protection→strategy
逐域建立真实子包与公开 application 接口，最终逐条清掉 22 条 `infra → application` 例外，使 8 个逻辑域
可由 import-linter 持续约束。

**核心判断：G-08-A 不能用 import-linter 直接写 7 条域契约。** 当前 7 个业务域不是真实 package，而是
`trading.application` 下的 125 个平铺文件；import-linter 只能约束真实模块/包路径。A 阶段必须用自建
文件级 ratchet 过渡；等域子包真实存在后，才切换到 import-linter 的 `forbidden`/`layers` 契约（见 §5.3）。

---

## 1. 不变量（设计必须始终成立，逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| G08-INV-01 | **单一 domain 核心不拆**：`trading/domain/**` 不按业务域拆分、不迁移；domain 只依赖标准库与 `common/`（kernel） | reviewer 检查 domain diff；`rg -e "from .*application" -e "from .*infrastructure" backend/src/futures_trading/trading/domain` 为 0 |
| G08-INV-02 | **kernel 无业务规则**：`common/` 只放跨模块无业务规则契约（DTO/错误/settings/加密/品种/日历/端口协议）；不 import 业务模块 | `rg "futures_trading.trading" backend/src/futures_trading/common` 为 0；reviewer |
| G08-INV-03 | **跨域只经公开接口**：模块 A 只能 import 模块 B 的包根 `application/<domain>/__init__.py`（或 B 的 kernel 端口），禁止 import B 的内部子模块、ORM model、私有函数 | 新 checker；`rg "application\.[a-z_]+\.(?!__init__)"` 审查；reviewer |
| G08-INV-04 | **禁止新增跨域内部 import**：A 阶段 baseline 冻结存量；任何新增跨域边（无论方向）失败；B 起每批只能减少向上边 | `module_boundaries.py check`；baseline diff |
| G08-INV-05 | **目标层序只减不增**：`kernel < account < market_data < risk_protection < execution < settlement < roll < strategy`；新增向上边失败 | checker `upward` 规则；域级 SCC 检查 |
| G08-INV-06 | **禁止跨域 JOIN/直写对方表**：G-08 不改既有查询，但新增代码不得跨域 JOIN/UPDATE；模块自提供查询投影 | reviewer；SQL/ORM diff 审查；G-08 不承诺消除存量 |
| G08-INV-07 | **行为/API/DB 不变**：每批数据表 0 变更、API path/method/schema 0 变更、状态机/键/TTL/门控顺序/保护单口径/对账口径不变 | OpenAPI diff；定向负路径；R0f 0 failed/0 error |
| G08-INV-08 | **每批原子**：包与同名模块不可共存（`strategy.py` vs `strategy/`）；每批一个完整 commit，禁止半迁移/中间态合并 | git diff 文件树；reviewer |
| G08-INV-09 | **不保留兼容 shim**：旧文件不 re-export 保留；包 `__init__.py` 是公开接口，不是旧路径别名；旧路径残留为 0 | `rg` 旧路径；INV-ARCH-04；reviewer |
| G08-INV-10 | **ratchet 只减不增**：file_size/duplication/import-linter 例外/checker baseline 均不得上升；baseline 只允许路径重写或减少 | `ratchet.sh backend`；baseline diff；reviewer |
| G08-INV-11 | **失败 fail-closed**：映射缺失/解析失败/baseline 损坏/工具缺失一律非 0，禁止静默跳过或空 baseline 放行 | 负向注入；checker 自测；CI |
| G08-INV-12 | **新增文件必须映射到域**；已提取域不得再在平铺 `application/` 根新增文件（必须进子包） | checker 映射完整性；reviewer |

---

## 2. 现状与约束（只读盘点）

### 2.1 已有层契约

`backend/.importlinter` 现有 3 条契约，全部 `kept`（G-01 收口时）：

1. `domain-purity`：domain 不得依赖 application/infrastructure/router/processes。
2. `application-boundary`：application 不得依赖 router/processes。
3. `infrastructure-boundary`：infrastructure 不得依赖 application；**22 条 `ignore_imports` 存量例外**（只减不增）。

22 条例外成因（`.importlinter` 注释已登记）：

- **12 条 DTO**：`Bar/Tick/OrderCommand` 仍在 `application.dtos`；
- **2 条行情环境归一化**：`normalize_environment` 仍在 `application.account_environment`；
- **5 条回测引擎直连 application 编排**：`builtin_semantics`/`roll`/`roll_execution`/`signal_pipeline`/`strategy`；
- **3 条 CTP 适配直连 application 服务/端口**：`account_service`/`ports`/`ctp_subscription_registry`。

### 2.2 平铺规模

| 区域 | 文件数 | 行数（仅 application） | 说明 |
|---|---:|---:|---|
| `trading/application` | 126（含 `__init__`） | 60,469（不含 `__init__`） | 125 个业务模块，7 域平铺 |
| `trading/domain` | 21 | — | 单一 domain 核心，不按域拆 |
| `trading/infrastructure` | 35 | — | 已有 `market_data/`、`backtest/`、`ctp/` 子包，其余平铺 |
| `trading/router` | 29 | — | api 适配层 |
| `processes` | 15 | — | 组合根/生命周期 |
| `common` | 12 | — | 逻辑 kernel |

application 各域文件/行数（G-08 逻辑归属，不含 `__init__`）：

| 逻辑域 | 文件数 | 行数 |
|---|---:|---:|
| strategy | 67 | 28,880 |
| execution | 23 | 12,924 |
| settlement | 7 | 4,942 |
| roll | 5 | 5,398 |
| risk_protection | 13 | 4,534 |
| account | 6 | 2,837 |
| market_data | 2 | 753 |
| kernel（暂存 `dtos`/`ports`） | 2 | 201 |

### 2.3 现状域级依赖矩阵与循环

按本文映射（kernel 暂含 `dtos/ports`）用 AST 统计，application 内部跨域模块边如下（T=模块顶层 import，
M=仅函数内 import；kernel 边单列）：

| 源域→目标域 | 边数 | 典型 |
|---|---:|---|
| account→execution | 3 | `account_runtime/account_service → broker_snapshot/projections` |
| account→strategy | 6 | `account_runtime/account_service/user_service → strategy_service/strategy_intent_service` |
| execution→account | 1 | `manual_close_service → account_service` |
| execution→kernel | 8 | `→ dtos/ports`（允许共享契约） |
| execution→risk_protection | 7 | `broker_sync/fill_writer/manual_close_runner/reconciliation_service → protective_order_service`；`outbox_* → margin_risk` |
| execution→strategy | 1 | `outbox_consumer_support → strategy_service` |
| risk_protection→execution | 2 | `margin_risk/protective_query → projections` |
| risk_protection→kernel | 1 | `margin_risk → dtos` |
| risk_protection→settlement | 1 | `margin_risk → cost_profile_service` |
| roll→account | 1 | `roll_detector → account_runtime` |
| roll→execution | 5 | `roll_detector/roll_executor → broker_position_snapshot/lock_guard/projections/execution` |
| roll→kernel | 3 | `→ dtos` |
| roll→risk_protection | 1 | `roll_executor → protective_order_service` |
| settlement→execution | 3 | `day_roll/equity_curve/settlement → projections` |
| strategy→account | 9 | `quota_service/account_environment/account_runtime` |
| strategy→execution | 9 | `order_outbox/projections/broker_position_snapshot/lock_guard` |
| strategy→kernel | 27 | `→ dtos/ports` |
| strategy→market_data | 1（M） | `strategy_runtime → main_contract_service` |
| strategy→risk_protection | 5 | `margin_risk` |
| strategy→roll | 14 | `roll/roll_execution` |
| strategy→settlement | 1 | `backtest_service → cost_profile_service` |

**统计口径：**

- 业务域间边（不含 kernel）：**70 条**；
- application→kernel（`dtos/ports`）允许共享契约边：**39 条**；
- 违反目标层序的向上边：**13 条**（account→execution 3、account→strategy 6、execution→strategy 1、
  risk→execution 2、risk→settlement 1）。

**存量模块级 import 环 3 个**（同域内，A 阶段冻结，不新增）：

- `strategy_live_ir_core / strategy_live_ir_execution / strategy_live_ir_gate / strategy_live_ir_snapshot / strategy_live_runtime_helpers`（5）；
- `strategy_live_code_context / strategy_live_code_core`（2）；
- `roll_executor / roll_service`（2）。

**存量域级 SCC 为 6 域大环**：`account / roll / strategy / settlement / risk_protection / execution` 互相可达。
因此 G-08-A **不能直接禁止域级环**；只能冻结存量边，并按目标层序在提取批逐条消除向上边，最终收口时 SCC 为空。

### 2.4 为什么 import-linter 不能直接写 7 条逻辑域契约

| 原因 | 说明 |
|---|---|
| 逻辑域不是真实 package | import-linter 的 `source_modules`/`forbidden_modules` 只认真实模块/包路径；当前 7 域文件平铺在 `trading.application`，无法把“文件名集合”声明为一个域 |
| 逐文件枚举不可维护 | 若用 `forbidden` 逐文件列，需 125×域组合；新增文件不会自动归域，契约会随文件增减频繁失效 |
| 没有“文件→域”概念 | import-linter 没有包内逻辑分组；`layers` 只能按真实包分层 |
| 需要文件级 baseline ratchet | 存量 70 条跨域边要逐条冻结/减少，并检测 stale；import-linter 的 `ignore_imports` 只能按真实模块列，没有“只减不增/stale”语义 |
| 需要区分“新增边”与“搬迁路径重写” | 域提取会改模块路径但逻辑边不变；import-linter 无法表达“只允许路径重写、不允许新增逻辑边” |
| public 子模块边界 | 目标要求“跨域只能 import 包根，不能 import 子模块”；import-linter 层契约按包，无法区分包根与子模块，需要额外 checker |

**结论：** A 阶段用 checker；域包真实存在后逐步切 import-linter；最终 layers 管方向、checker 管 public/映射/
防平铺新增，避免两套规则重复（切换条件见 §5.3）。

---

## 3. 逻辑域映射表

### 3.1 映射原则

1. **按文件显式映射，不按前缀猜**：前缀规则只用于生成初稿，最终清单写入 `backend/.module-boundaries.toml`；
   未映射文件一律 fail。
2. **kernel 是共享契约，不是业务垃圾桶**：`dtos/ports` 暂映射 kernel（A 阶段），B0 物理下沉 `common/`；
   业务规则（成本模型、保证金、保护单）不得进 kernel。
3. **domain 只贴标签、不搬迁**：`trading/domain/**` 保持单一核心；映射表只用于说明“该 domain 文件服务的
   业务域”，不参与 G-08 文件移动，也不参与跨域 import 检查（application 可依赖任意 domain，这是单一 domain
   核心的既定架构）。
4. **infrastructure/router/processes 按目录/文件映射**：G-08 只迁与某域强相关的 infra 子目录；混合文件
   （`ctp/adapters.py`、`persistence/models.py`）不强行拆，列入边界模糊。

### 3.2 application 文件映射（125 个模块）

> 路径均相对 `backend/src/futures_trading/trading/application/`。kernel 两项在 B0 后移到 `common/`。

**kernel（2）**

```text
dtos.py  ports.py
```

**account（6）**

```text
account_environment.py  account_runtime.py  account_service.py  account_write_scope.py
quota_service.py  user_service.py
```

**market_data（2）**

```text
ctp_subscription_registry.py  main_contract_service.py
```

**risk_protection（13）**

```text
margin_risk.py  protective_closed.py  protective_create.py  protective_edit.py
protective_flat_sweep.py  protective_models.py  protective_order_service.py
protective_quantity_markers.py  protective_quantity_sync.py  protective_query.py
protective_roll.py  protective_strategy_update.py  protective_trigger.py
```

**settlement（7）**

```text
cost_profile_service.py  day_roll.py  equity_curve.py  settlement.py
settlement_export.py  settlement_fetch.py  settlement_sections.py
```

**roll（5）**

```text
roll.py  roll_detector.py  roll_execution.py  roll_executor.py  roll_service.py
```

**execution（23）**

```text
broker_position_snapshot.py  broker_snapshot.py  broker_sync.py  execution.py
fill_writer.py  legacy_repair.py  lock_guard.py  manual_close_runner.py
manual_close_service.py  order_outbox.py  order_outbox_consumer.py
order_outbox_dispatch.py  order_outbox_observability.py  order_projection.py
outbox_cancel_execution.py  outbox_consume_status.py  outbox_consumer_support.py
outbox_order_execution.py  projections.py  reconcile_status.py
reconcile_status_store.py  reconciliation.py  reconciliation_service.py
```

**strategy（67）**

```text
backtest_service.py  builtin_semantics.py  builtin_signal_runtime.py
default_strategies.py  dry_run_samples.py  metrics.py  pending_execution.py
report_meta.py  runner.py  scan_service.py  signal_pipeline.py  strategy.py
strategy_backtest.py  strategy_catalog.py  strategy_contract_prepare.py
strategy_contract_schema.py  strategy_dry_run.py  strategy_dry_run_gate.py
strategy_dto.py  strategy_instance_batch.py  strategy_instance_lifecycle.py
strategy_instance_query.py  strategy_instance_service.py  strategy_intent_service.py
strategy_ir_backtest.py  strategy_ir_runtime.py  strategy_ir_validate.py
strategy_live_account_binding.py  strategy_live_bar_payload.py
strategy_live_bar_source.py  strategy_live_code_bars.py
strategy_live_code_context.py  strategy_live_code_core.py
strategy_live_code_fills.py  strategy_live_code_gate.py
strategy_live_code_protective.py  strategy_live_code_requests.py
strategy_live_code_sandbox.py  strategy_live_execution.py
strategy_live_flush.py  strategy_live_gate.py  strategy_live_intent_book.py
strategy_live_intent_fills.py  strategy_live_intent_orders.py
strategy_live_ir_core.py  strategy_live_ir_execution.py
strategy_live_ir_fills.py  strategy_live_ir_gate.py  strategy_live_ir_orders.py
strategy_live_ir_snapshot.py  strategy_live_outbox_plan.py
strategy_live_recovery.py  strategy_live_runtime.py
strategy_live_runtime_helpers.py  strategy_live_runtime_roll.py
strategy_live_runtime_spec.py  strategy_live_runtime_types.py
strategy_live_service.py  strategy_live_store.py  strategy_runtime.py
strategy_runtime_observation.py  strategy_runtime_state.py  strategy_service.py
strategy_state_dto.py  strategy_state_payload.py  strategy_state_service.py
strategy_version_service.py
```

### 3.3 边界模糊文件单列（必须显式裁决）

| 文件 | 候选归属 | 本文决定 | 理由 | 处理批 |
|---|---|---|---|---|
| `dtos.py` | kernel / market_data / execution | **拆为 kernel 契约**：`common/market_data_dto.py`（Bar/Tick）+ `common/order_dto.py`（OrderCommand） | 被 infra 与多域共同依赖；必须离开 application 才能清 12 条例外；Bar/Tick 无业务规则，OrderCommand 是跨域命令契约 | B0 |
| `ports.py` | kernel | **下沉 `common/ports.py`** | 端口协议是 domain/adapter 唯一契约，arch §3 明确放 kernel | B0 |
| `account_environment.py` | account / kernel | **拆分**：`ENVIRONMENT_*` 枚举 + `normalize_environment`（纯归一化、无 I/O）下沉 `common/account_environment.py`；`effective_environment`/`environment_warning`（含 fail-closed 业务判定）留 account，C 批进 account 包 | infra 只依赖归一化/枚举，可用 kernel 契约移除例外；业务判定不能进 kernel（G08-INV-02） | B0（归一化）+ C（业务判定） |
| `cost_profile_service.py` | settlement / risk / kernel | **settlement 拥有实现**；kernel 提供 `CostProfileSnapshot` + `CostProfileReadPort` | 版本化落库属结算/成本口径；risk 只消费只读快照，不得 import settlement 内部 | G（risk 改用端口）；B 批先成包 |
| `lock_guard.py` | execution / risk_protection | **execution** | arch §2：execution 负责组合净敞口裁决；risk 负责保证金/保护单 | F |
| `pending_execution.py` | strategy / execution | **strategy** | 回测 signal<execution 的慢执行状态机，属回测/策略语义；实盘 pending 由 intent/outbox 管 | H |
| `main_contract_service.py` | market_data / kernel | **market_data** 公开只读查询 | 主力合约解析是行情/品种能力；strategy、router 经公开接口使用 | D |
| `signal_pipeline.py` | strategy / execution / risk | **strategy** | 回测“信号→组合预检→仓位→风控→报单”链路，属回测运行时；实盘走 execution | H |
| `legacy_repair.py` | execution / 运维 | **execution**（一次性订单行修复） | 只修 `orders/projections`，随 execution 包；后续可再下沉运维工具，非 G-08 范围 | F |
| `ctp_subscription_registry.py` | market_data | **market_data** | CTP 动态订阅需求注册表；infra `subscription_manager` 依赖它，需通过端口消除例外 | D（E22） |
| `infrastructure/ctp/adapters.py` | execution / market_data 混合 | **G-08 不拆文件**，只移除其对 application 的依赖 | 2,102 行混合交易/行情适配；拆文件会触发体量与行为风险，另立批次 | C/D 改依赖；不搬 |
| `infrastructure/persistence/models.py` | 全域 | **G-08 不拆**，单文件跨域 ORM 保留 | 1,897 行跨域模型；拆表文件超出“边界提取”，且会改 import/迁移风险；G-08 只要求新增代码不跨域 JOIN | 非目标 |
| `strategy.py` | strategy | **strategy**；与 `strategy/` 包同名冲突，H 批移为 `strategy/signals.py` | `SignalGenerator` 契约模块；保留包根 re-export 即可外部 import 不变 | H |
| `router/trading_shared.py` | api / kernel shared | **api 层共享**，不迁业务域 | 路由公共 DB patch 点/鉴权 helper，不属业务域 | I 保留 |
| `processes/trade_gateway.py` | execution + risk_protection | **组合根/生命周期**；G-08 只改 import，不下沉业务 | G-01-E2 已下沉部分业务；继续下沉属“触碰即迁”，不在 G-08 强制 | F/G 改 import |

### 3.4 domain 映射（只贴标签，不搬迁）

> 单一 domain 核心；以下不是搬迁计划。

| domain 文件 | 业务域标签 | 处理 |
|---|---|---|
| `errors.py`、`model/instrument.py` | kernel | 不搬 |
| `model/order.py`、`model/position.py`、`model/portfolio.py` | execution | 不搬 |
| `model/signal.py`、`model/strategy.py` | strategy | 不搬 |
| `service/position_sizer.py` | strategy | 不搬 |
| `service/risk_engine.py` | risk_protection | 不搬 |
| `service/cost_model.py` | settlement（成本口径） | 不搬；risk 通过 kernel 成本快照端口使用 |
| `roll_policy.py` | roll | 不搬 |
| `strategy_contract.py`、`strategy_ir/**`、`strategy_plan/**` | strategy | 不搬 |

### 3.5 infrastructure 映射

| 逻辑域 | 现状文件 | G-08 处理 |
|---|---|---|
| market_data | `bar_accumulator.py`、`bar_aggregation.py`、`bar_aggregator.py`、`bar_canonical_arbiter.py`、`contract_chain.py`、`parquet_store.py`、`market_data/**`、`replay/**`、`ctp/ctp_bar_aggregation.py`、`ctp/mapping.py`、`ctp/subscription_manager.py`、`ctp/worker.py`、`trading_sessions.py` | D 批移入 `infrastructure/market_data/**`（`ctp/*` 保留 ctp 目录，按域标注）；`ctp/adapters.py` 不拆 |
| execution | `ctp/adapters.py`（混合）、`ctp/field_limits.py`、`messaging/bus_order_port.py` | F 批标注；`bus_order_port` 依赖 B0 的 `common/order_dto` |
| strategy | `backtest/**`、`validation_client.py` | H 批：`engine.py` 上移 `application/strategy/backtest/`；`backtest/**` 仅保留 broker/store/clock/market_data |
| kernel/shared | `messaging/bus.py`、`persistence/base.py`、`persistence/database.py` | 不搬；`persistence/models.py` 跨域保留 |
| account | `ctp/ctp_session_profile.py` | 标注 account；不搬 |

### 3.6 router / processes / 顶层文件映射

| 目标 | 文件 |
|---|---|
| api（account） | `auth.py`、`users.py`、`accounts.py`、`account_scope.py`、`account_summary.py`、`preferences.py` |
| api（market_data） | `market.py`、`stream.py` |
| api（execution） | `orders.py`、`order_amend.py`、`trades.py`、`positions.py`、`close_tasks.py`、`manual_order.py`、`reconciliation.py`、`outbox.py`、`heartbeat.py` |
| api（risk_protection） | `protective_orders.py` |
| api（strategy） | `strategies.py`、`backtest.py` |
| api（settlement） | `settlements.py`、`settlement_imports.py`、`settlement_observability.py`、`cost_profiles.py` |
| api（roll） | `rolls.py` |
| api 共享 | `trading.py`（聚合器）、`trading_shared.py`、`error_handlers.py`、`__init__.py` |
| processes（market_data） | `tq_stream.py`、`md_gateway.py`、`derived_repair.py`、`maintenance.py`、`repair_worker.py` |
| processes（settlement） | `settlement_fetcher.py` |
| processes（strategy） | `strategy_core.py`、`backtest_worker.py`、`backtest_sandbox_worker.py`、`live_sandbox_worker.py`、`strategy_validation.py` |
| processes（execution/risk） | `trade_gateway.py`（含保护单循环，属历史现状） |
| processes（组合根） | `api_dashboard.py`、`base.py`、`__init__.py` |
| 顶层（strategy/kernel） | `strategy_sdk.py`（strategy 公开 SDK）、`sandbox.py`/`sandbox_protocol.py`（strategy 沙箱）、`validation_protocol.py`（strategy） |

---

## 4. 目标依赖方向与公开接口

### 4.1 目标层序（用于 checker 与最终 import-linter `layers`）

**高层可依赖低层；禁止反向。** 该顺序由现有向上边推导，不是新增业务规则：

```text
strategy
  → roll
    → settlement
      → execution
        → risk_protection
          → market_data
            → account
              → kernel(common/)
```

等价层列表（import-linter `layers` 从上到下）：

```text
futures_trading.trading.application.strategy
futures_trading.trading.application.roll
futures_trading.trading.application.settlement
futures_trading.trading.application.execution
futures_trading.trading.application.risk_protection
futures_trading.trading.application.market_data
futures_trading.trading.application.account
futures_trading.common
```

> 说明：`market_data` 与 `account` 无业务依赖，谁在谁上面不影响正确性；放 `account` 下方是为了让
> `market_data` 可公开依赖 account 的账号环境契约（若需要），同时禁止 account 反向依赖 market_data。

允许/禁止速查：

| 场景 | 允许 | 禁止 |
|---|---|---|
| strategy 编排 | 依赖 account/execution/risk/roll/settlement/market_data 公开接口 | 被任何下层反向 import |
| roll 换月 | 依赖 account/execution/risk 公开接口 | 被 execution/settlement 反向 import |
| settlement | 依赖 execution 只读投影公开接口 | 被 execution/risk 反向 import |
| execution | 依赖 account/risk/market_data 公开接口 | 被 risk/account 反向 import |
| risk_protection | 依赖 kernel + 注入的 `PositionReadPort`/`CostProfileReadPort`/`ExecutionPort` | import execution/settlement application 内部 |
| account | 依赖 kernel + 注入的 `RetainedProbePort`/`AccountSummaryReadPort` | import execution/strategy application |
| kernel | 无 | import 任何业务模块 |

### 4.2 每域公开 application 接口形态

统一约定：`trading/application/<domain>/__init__.py` 是**唯一公开入口**，显式 re-export 稳定 API（`__all__`）；
子模块为内部实现。跨域/ router / processes 只 import 包根。

| 域 | 目标包 | 公开入口主要内容 |
|---|---|---|
| account | `application/account/` | `AccountService`、`AccountRuntimeRegistry`/`AccountRuntimeSnapshot`、`QuotaService`、`UserService`、`AccountWriteScope` |
| market_data | `application/market_data/` | 订阅注册表公开查询/命令、主力合约查询 |
| risk_protection | `application/risk_protection/` | 保护单创建/改/撤/查询/触发、R-10 评估公开函数 |
| execution | `application/execution/` | 订单/成交/持仓投影只读查询、outbox 投递/消费公开入口、对账公开入口、手动平仓服务 |
| settlement | `application/settlement/` | 结算导入/查询/导出/拉取 job、日切、权益曲线、成本配置公开查询 |
| roll | `application/roll/` | 换月检测/计划/执行公开服务 |
| strategy | `application/strategy/` | 策略目录/版本/实例/生命周期、intent、live runtime 公开入口、回测/扫描/dry-run |
| kernel | `common/` | Bar/Tick/OrderCommand DTO、端口协议、账号环境归一化、错误/settings/日历 |

**禁止**：`__init__.py` 变成“全量 barrel”把所有实现模块 eager import，导致启动耦合/循环；只导出稳定 API。

### 4.3 现有向上边（必须在提取批消除，共 13 条）

| 编号 | 向上边 | 消除批 | 消除方式 |
|---|---|---|---|
| U-01 | `account_runtime → broker_snapshot` | C | `RetainedProbePort`（kernel）读取持仓快照摘要；processes 注入 |
| U-02 | `account_service → broker_snapshot` | C | 同上；账号摘要经端口 |
| U-03 | `account_service → projections` | C | `AccountSummaryReadPort`（成交/持仓摘要） |
| U-04 | `account_runtime → strategy_intent_service` | C | `RetainedProbePort` 返回“有未完成 intent”布尔/计数 |
| U-05 | `account_runtime → strategy_service` | C | 同上，返回“在线实例”状态集合 |
| U-06 | `account_service → strategy_intent_service` | C | `AccountSummaryReadPort` |
| U-07 | `account_service → strategy_service` | C | `AccountSummaryReadPort` |
| U-08 | `user_service → strategy_intent_service` | C | `AccountSummaryReadPort`（删除用户前检查） |
| U-09 | `user_service → strategy_service` | C | 同上 |
| U-10 | `outbox_consumer_support → strategy_service`（`PERMISSION_REVOKED_RULE`） | F | 规则码常量下沉 kernel；execution 不 import strategy |
| U-11 | `margin_risk → projections` | G | `PositionReadPort`（kernel），实现复用 execution 投影，禁止复制规则 |
| U-12 | `protective_query → projections` | G | 同上；保护单查询只读持仓投影 |
| U-13 | `margin_risk → cost_profile_service` | G | `CostProfileReadPort` + `CostProfileSnapshot`；不再 select `InstrumentCostProfile` ORM |

> account 批是“向上边最多”的批（9 条），必须拆成 C1/C2 子批；禁止把 account 业务整体上移 processes 来绕过。
> C 批时 execution（F）/strategy（H）尚未成包：kernel 端口的**临时适配器放 processes 组合根**（只转发现有
> `broker_snapshot/projections/strategy_*` 查询，不含业务规则），F/H 成包后把适配器归位对应域；这样 C 批
> 不被后续批次阻塞，也不让 account 反向 import。

---

## 5. G-08-A：不搬目录的边界 ratchet

### 5.1 目标与产物

**目标：** 在不动业务文件的前提下，建立“文件→域”唯一映射、AST import 图、baseline 与失败门禁；
新增跨域内部 import 立即失败；存量只减不增。

**产物：**

```text
scripts/quality/module_boundaries.py          # check / baseline / explain
backend/.module-boundaries.toml               # 域映射、public 集合、目标层序、baseline 路径
scripts/quality/baseline/module_boundaries.json
scripts/quality/README.md                     # 命令与失败路径
docs/agents/quality-baseline.md               # 新增 §3.10 G-08-A 状态
```

**接入：** `scripts/quality/ratchet.sh backend` 在 `run_import_contract` 前后调用 checker；checker 失败即非 0。
不改 `.importlinter` 契约（A 阶段仍 3 条 + 22 例外）。

### 5.2 checker 规则（可执行设计，不含业务代码）

输入：

- `backend/.module-boundaries.toml`：
  - `[domains.<name>]`：`files`（显式文件清单，相对 `backend/src/futures_trading`）或 `prefixes`（仅用于生成初稿）；
  - `[public]`：A 阶段仅 kernel（`dtos/ports`）；域包根在对应成包批加入（见下）；
  - `[target_layers]`：§4.1 顺序；
  - `[baseline]`：JSON 路径。
- 源码：对 `trading/application/**/*.py` 做 AST 解析；区分模块顶层 import 与函数/类内 import（都算边，标注 `top`/`nested`）。

配置示意（只列形态，不代替 125 文件全清单）：

```toml
[meta]
root = "backend/src/futures_trading"
baseline = "scripts/quality/baseline/module_boundaries.json"
target_layers = ["strategy", "roll", "settlement", "execution",
                 "risk_protection", "market_data", "account", "kernel"]

[domains.kernel]
files = ["trading/application/dtos.py", "trading/application/ports.py"]

[domains.account]
files = [
  "trading/application/account_environment.py",
  "trading/application/account_runtime.py",
  "trading/application/account_service.py",
  "trading/application/account_write_scope.py",
  "trading/application/quota_service.py",
  "trading/application/user_service.py",
]

# 其余域按 §3.2 显式文件清单；A 阶段 public 仅 kernel，域包根在成包批加入
[public]
kernel = ["trading/application/dtos.py", "trading/application/ports.py"]
```

判定：

1. **映射完整性**：每个 application `.py`（含新增）必须命中恰好一个域；未命中/重复 → 失败。
2. **跨域边**：
   - 源/目标同域 → 允许；
   - 目标为 `kernel` → 允许（共享契约）；
   - 目标文件在 `[public]` 白名单 → 允许（A 阶段临时出口）；
   - 其余跨域边：必须在 baseline 中；不在 → **新增跨域内部 import，失败**；
   - baseline 中的边实际不存在 → **stale，失败**（要求收紧 baseline）；
   - baseline 边的源/目标域与当前映射不一致 → 失败（路径搬迁必须同批重写 baseline，且逻辑边不变）。
3. **向上边**：按 `[target_layers]` 计算 `src_layer < dst_layer` 的边；baseline 冻结存量 13 条；
   新增向上边即使指向 public → 失败；baseline 向上边减少 → 通过并要求更新 baseline。
4. **模块级环**：对全部 application import 图做 SCC；baseline 冻结 3 个存量环；新增环 → 失败。
5. **平铺新增**：若某域已有目标子包（`application/<domain>/`），该域新文件出现在平铺根 → 失败。
6. **输出**：违规清单（源文件、目标文件、源/目标域、方向、是否 public、baseline 状态、修复建议）。

**public 白名单（A 阶段仅 kernel；域包根从对应成包批开始启用）：**

- A 阶段 `[public]` 只含 kernel 的 `dtos/ports`；**其他域一律不启用**，因此 70 条业务跨域边全部进 baseline，
  新增任何跨域（即使指向现有 facade）都失败——这是最严格的过渡态。
- 每批成包时，把该域包根 `application/<domain>` 加入 `[public]`；调用方从旧文件改为包根，
  baseline 同批路径重写/减少。下表是 B 批起逐步启用的目标白名单，不是 A 阶段的放行清单。

| 域 | 成包后 public（可被其他域 import） |
|---|---|
| kernel | `common/*_dto.py`、`common/ports.py`、`common/account_environment.py`（B0 后） |
| account | `application/account`（C 批） |
| market_data | `application/market_data`（D 批） |
| risk_protection | `application/risk_protection`（G 批） |
| execution | `application/execution`（F 批） |
| settlement | `application/settlement`（B 批） |
| roll | `application/roll`（E 批） |
| strategy | `application/strategy`（H 批） |

> `public` 只解除“跨域内部 import”失败；**向上边规则优先**：即使目标在 public，新增向上边仍失败。
> A 阶段临时 facade 白名单不启用，避免“新增到 facade 也放行”削弱 ratchet；facade 在对应成包批直接收敛为包根。

**不检查范围：** checker 只扫描 `trading/application/**/*.py` 之间的 import；domain/infrastructure/router/
processes 的层方向继续由 import-linter 管，A 阶段不重复实现。

baseline JSON 结构（示意）：

```json
{
  "version": 1,
  "commit": "<生成时 commit>",
  "cross_domain_edges": [
    {"src": "trading/application/account_runtime.py",
     "dst": "trading/application/broker_snapshot.py",
     "src_domain": "account", "dst_domain": "execution", "upward": true}
  ],
  "module_cycles": [
    ["strategy_live_ir_core", "strategy_live_ir_execution", "..."]
  ],
  "notes": "kernel 边不冻结；A 阶段业务边全部冻结；域成包后包根 public 边不冻结"
}
```

**A 阶段现状统计（A 基线冻结 70 条业务边；必须与实现输出一致）：**

| 项 | 数量 |
|---|---:|
| 业务域跨域边（不含 kernel） | 70 |
| 其中向上边 | 13 |
| application→kernel 允许边（不冻结，仅记录） | 39 |
| 存量模块级环 | 3 |

> 数量以 checker 实际输出为准；若与本文差异 >5%，实现者停批回报，先核对映射，不擅自“调 baseline 对齐”。

### 5.3 为什么不用 import-linter 直接做，何时切换

**A 阶段不用：** 见 §2.4（逻辑域非 package、逐文件不可维护、无文件级 baseline/stale、无法区分路径重写与新增、
无法表达 public 子模块边界）。

**切换路线（三阶段）：**

| 阶段 | 触发条件 | 门禁 |
|---|---|---|
| P1（A–H） | 域子包尚未全部建立 | checker 管域边界；import-linter 管层方向 + 22 例外递减 |
| P2（可选；每域成包且其依赖目标也成包） | 如 settlement 包 + execution 包都存在 | 为该域加 import-linter `forbidden`：禁止本域 import 其他域的**内部子模块**；其他域包根 public 不在禁止清单。若逐域子模块清单维护成本高于收益，可跳过 P2，P3 用 layers + checker public 覆盖 |
| P3（I 收口） | 8 域全部成包、22 例外 0、域级 SCC 空 | 新增 import-linter `layers` 契约（§4.1）；checker 的域方向规则由 layers 替代；checker 只保留 public/映射完整性/防平铺新增/模块环 |

**最终不保留两套重复规则**：方向由 `layers` 管；public 子模块边界与 baseline ratchet 由 checker 管（成本低，
且 import-linter 无法区分包根与子模块）。若后续 import-linter 版本支持包内 public 通配，再评估删除 checker。

### 5.4 建议 G-08-A 实现范围（本次只做这些）

**做：**

- 新增 `scripts/quality/module_boundaries.py`（AST + 配置 + baseline + `check`/`baseline`/`explain`）；
- 新增 `backend/.module-boundaries.toml`（按 §3.2/§3.5/§3.6 的显式文件清单）；
- 生成 `scripts/quality/baseline/module_boundaries.json`（70/13/39/3）；
- 接入 `ratchet.sh backend`；更新 `scripts/quality/README.md` 与 `quality-baseline.md §3.10`；
- checker 自测：新增跨域边、新增向上边、stale baseline、未映射文件、新增模块环 5 类负向注入均非 0；
- 全量 `check` 退出 0；`baseline` 生成幂等。

**不做：**

- 不搬任何业务文件、不改任何业务 import、不改 `.importlinter` 的 22 条例外、不改 router/processes/tests；
- 不建域子包、不新增 import-linter contract（P2/P3 才做）；
- 不把 checker 接入 pre-commit 的 staged 模式（A 阶段全量扫描已足够快；staged 语义复杂，避免误判）；
- 不解决存量 70 条边/3 个环，只冻结。

---

## 6. 批次矩阵（每批可独立验收、独立开会话执行）

### 6.1 每批硬约束流程（所有批次统一）

> 跨会话派发：主 agent 只读 §6.2 本批行 + §6.3 本批小节 + §7 相关例外行 + §8/§9 对应验收；
> 不要把整份设计页全文塞进实现会话。

1. **实现前 1 页本批设计**：只写本批文件落点、public API、import 迁移清单、例外移除编号、测试清单、停止条件。
2. **只改本批范围**：不顺手拆文件、不改业务逻辑、不改 API/DB/状态机；跨批需求停批回 architect。
3. **实现顺序**：`git mv`（保留 rename）→ 建包 `__init__` public → 改 import（src/router/processes/tests 同批）
   → 删除旧文件 → 更新 checker baseline/`.importlinter` 例外 → 定向测试。
4. **测试**：受影响定向 + R1a/R1b（按域选组）一次；本批收口跑一次 R0f（T2）；不改 migrations/persistence
   则不跑 MIG（若触碰 `persistence/**` 才跑）。
5. **质量门禁**：`ratchet.sh backend`、checker、import-linter、OpenAPI diff；证据落
   `backend/data/acceptance/<日期>/g08-<批>/`。
6. **reviewer 只审本批 diff**：重点看包根 public、旧路径残留、跨域 import 方向、测试 patch、baseline 只减不增；
   最多 2 轮修复。
7. **交付物**：本批设计 1 页、代码 diff、测试证据、`ratchet`/checker/import-linter 输出、OpenAPI diff、
   reviewer 结论、知识回写（本文件批次状态 + `quality-baseline.md`）、commit（Conventional Commits，`Refs: G-08-x`）。

### 6.2 批次表

> 文件数为 application 文件（不含 `__init__`）；“例外”指 22 条 `infra→app`；“向上边”指 §4.3 的 13 条。

| 批次 | 范围 | 依赖 | 应用文件/行 | 例外移除 | 向上边消除 | 主要验收 | 停止条件 |
|---|---|---|---|---|---|---|---|
| **G-08-A** | 边界 ratchet（不改业务） | G-01 收口 | 0 / 0 | 0 | 0 | AC-01～05 | 映射无法覆盖/基线差异 >5% → 停 |
| **G-08-B0** | kernel 契约下沉：`dtos/ports/account_environment` → `common/` | A | 3 / 260（`account_environment` 仅移出纯归一化约 20 行） | **15**（E01–E14、E21） | 0 | AC-02、AC-04、AC-05、AC-07～11 | DTO/端口语义变化 → 停；测试 patch 无法同批收敛 → 停 |
| **G-08-B** | settlement 成包 | B0 | 7 / 4,942 | 0 | 0 | AC-06～11 | 需改结算口径/API → 停 |
| **G-08-C** | account 成包 + 消除 account 向上边 | B0 | 6 / 约 2,817（B0 后；`account_environment` 仅剩业务判定） | **1**（E20） | **9**（U-01～09） | AC-06～11 | retained 判定口径变化 → 停；端口注入无法保持行为 → 停 |
| **G-08-D** | market_data 成包 + infra 行情收拢 + 端口清除 E22 | B0 | 2 / 753 + infra 若干 | **1**（E22） | 0 | AC-06～11 | bar 聚合/仲裁/缓存键变化 → 停；`ctp/adapters.py` 需拆 → 停（另立） |
| **G-08-E** | roll 成包 | B0 | 5 / 5,398 | 0 | 0 | AC-06～11 | 换月执行语义/保护单迁移变化 → 停 |
| **G-08-F** | execution 成包 + 消除 execution→strategy | B0、C、D | 23 / 12,924 | 0 | **1**（U-10） | AC-06～11 | outbox 门控顺序/对账口径变化 → 停 |
| **G-08-G** | risk_protection 成包 + 消除 risk 向上边 | F（端口实现） | 13 / 4,534 | 0 | **3**（U-11～13） | AC-06～11 | 保护单状态机/OCO/R-10 口径变化 → 停；端口复制规则 → 停 |
| **G-08-H** | strategy 成包 + 回测引擎上移 | A–G（所有下层已就绪） | 67 / 28,880 | **5**（E15–E19） | 0 | AC-06～11、AC-13 | 回测/实盘分叉、SDK 契约变化 → 停；单批过大 → 拆 H1–H4 |
| **G-08-I** | 收口：layers 契约 + 删除过渡规则 | A–H | 0（清理） | 0（累计 22→0） | 0（累计 13→0） | AC-05、AC-11～16 | 域级 SCC 非空/旧路径残留 → 停 |

> 顺序约束：roll（E）在 execution（F）/risk（G）之前，但 roll 对 execution/risk 是**向下**依赖；E 批
> 暂保留旧平铺路径的 import，待 F/G 成包后改包根，不阻塞 E 批。settlement（B）对 execution 同理。

### 6.3 每批详情

#### G-08-B0：kernel 契约下沉（建议前置，需确认）

**目标：** 把被 infra 依赖的三类 application 契约移到 `common/`，一次性移除 15 条例外，避免后续每批重复
处理 `dtos/ports/account_environment`。

**文件落点：**

```text
common/market_data_dto.py      # Bar/Tick（从 application/dtos.py 原样搬）
common/order_dto.py            # OrderCommand（从 application/dtos.py 原样搬）
common/ports.py                # AccountPort/MarketDataPort/OrderPort 等（从 application/ports.py 原样搬）
common/account_environment.py  # 仅 ENVIRONMENT_* 枚举 + normalize_environment（纯归一化）
保留 application/account_environment.py 的 effective_environment/environment_warning（业务判定，C 批进 account 包）
删除 application/dtos.py、application/ports.py
```

**迁移 import：**

- infra 18 处（`.importlinter` 列出的 dtos/ports/account_environment 源）；infra 只用 `normalize_environment`/`ENVIRONMENT_LIVE`，改 `common/account_environment`；
- application ~45 处引用 `dtos/ports`（strategy 27、execution 8、roll 3、risk 1、settlement?、account 等），改 `common/*`；
- 引用 `effective_environment`/`environment_warning` 的模块仍从 `application/account_environment` 导入，C 批再收敛到 account 包；
- `.importlinter` 删除 E01–E14、E21，`ignore_imports` 22→7（剩 E15–E20、E22）。

**行为不变断言：** DTO 字段/默认值/构造/序列化不变；端口协议方法签名不变；`normalize_environment` 逐字搬；
`effective_environment`/`environment_warning` 逻辑不动；无 DB/API 变化。

**验收：** AC-02/04/05（checker 映射/负向/层契约）、AC-07（定向 dtos/ports/account_environment 测试）、
AC-08（R0f）、AC-09（OpenAPI）、AC-10（file_size/duplication）、AC-11（例外 15→7）。
B0 后 checker baseline 会减少（`account_environment` 的 2 条 strategy→account 边变 strategy→kernel；
`dtos/ports` 边 A 阶段已按 kernel 允许，B0 只是物理迁移），按“只减不增”同批收紧；AC-03 仅用于 A 阶段初始基线。

**停止：** 任何 DTO 字段/端口签名变化；测试 patch 路径无法同批收敛；import-linter 出现新 broken。

#### G-08-B：settlement

**包结构：**

```text
application/settlement/
├── __init__.py          # public：import_service / sections / export / fetch / day_roll / equity_curve / cost_profile
├── import_service.py    # 原 settlement.py
├── sections.py          # 原 settlement_sections.py
├── export.py            # 原 settlement_export.py
├── fetch.py             # 原 settlement_fetch.py
├── day_roll.py
├── equity_curve.py
└── cost_profile.py      # 原 cost_profile_service.py（settlement 拥有）
```

**公开接口：** 包根 re-export 现有外部使用的函数/类；跨域只能 `from ..application.settlement import X`。
`cost_profile` 的只读快照契约在 G 批前仍可由 risk 直接 import（存量边），G 批改端口。

**迁 import：** `router/settlements.py`、`settlement_imports.py`、`settlement_observability.py`、`cost_profiles.py`；
`processes/settlement_fetcher.py`、`strategy_core.py`（day_roll 调度）；tests 8 个文件。

**例外：** 0。**向上边：** settlement→execution 3 条是向下允许；execution 尚未成包，暂 import `projections`
（execution 内部），在 F 批改为 `application.execution` 公开接口；checker baseline 同批路径重写。

**行为不变：** 结算导入/解析/CSV/拉取 job/日切/权益曲线口径不变；`cost_profile` 版本化/默认交易所标准不变。

**验收：** AC-06（包根/public）、AC-07（结算定向 + R1a）、AC-08、AC-09（OpenAPI 0 diff）、AC-10。

#### G-08-C：account

**包结构：**

```text
application/account/
├── __init__.py          # public：AccountService / AccountRuntimeRegistry / Snapshot / QuotaService / UserService / WriteScope
├── service.py           # 原 account_service.py
├── runtime.py           # 原 account_runtime.py
├── write_scope.py
├── quota.py
└── users.py
```

`account_environment.py` 已在 B0 下沉 `common/`；account 域通过 common 使用。

**消除 9 条向上边（C1/C2 子批）：**

- C1：定义 kernel 端口 `RetainedProbePort`（返回持仓快照新鲜度/未完成 intent 计数/在线实例状态）和
  `AccountSummaryReadPort`（成交/持仓摘要）；`AccountRuntimeRegistry` 构造注入 probes，禁止直接 new；
  processes 注入 execution/strategy 实现。**行为不变**：retained 四类来源判定、快照新鲜度、active 选择不变。
- C2：`AccountService`/`UserService` 的关联摘要改为端口；删除对 `broker_snapshot/projections/strategy_*` 的 import；
  E20：`ctp/adapters` 不再 import `AccountService`，改为 kernel 账号凭证 DTO/端口，由组合根注入。

**迁 import：** router 6 文件；processes `settlement_fetcher.py`、`md_gateway.py`、`trade_gateway.py`、`api_dashboard.py`；
tests 10 文件；`roll_detector`/`strategy_*` 对 account 的向下 import 改为 `application.account` 包根。

**验收：** AC-06～11；额外负路径：retained/active 判定、账号切换、用户删除前检查、账号摘要分页/权限。

**停止：** 端口无法返回与现有 snapshot 完全一致的数据；账号隔离/owner scope 行为变化。

#### G-08-D：market_data

**包结构：**

```text
application/market_data/
├── __init__.py              # public
├── subscription_registry.py # 原 ctp_subscription_registry.py
└── main_contracts.py        # 原 main_contract_service.py

infrastructure/market_data/
├── bar_accumulator.py / bar_aggregation.py / bar_aggregator.py / bar_canonical_arbiter.py
├── contract_chain.py / parquet_store.py
├── quote_reader.py（已在）
├── ctp/（ctp_bar_aggregation.py / mapping.py / subscription_manager.py / worker.py 可按域留 ctp/）
└── replay/
```

**例外：** E22 `subscription_manager → ctp_subscription_registry`：把 registry 的公开查询/命令抽象为 kernel
`SubscriptionDemandPort` + DTO；`subscription_manager` 只依赖端口，processes 注入 registry 实现。
`ctp/adapters.py` **不拆、不搬**（混合职责/2,102 行），仅确保它不再 import application（B0 已解决 dtos/ports；
account 在 C 解决）。

**迁 import：** processes `tq_stream.py`、`md_gateway.py`、`derived_repair.py`、`maintenance.py`、`repair_worker.py`；
router `market.py`、`stream.py`；tests 21 文件。

**行为不变：** bar 聚合/仲裁/canonical 发布/Parquet 落盘路径/`md:last`/`md:ctp:last` 键/TTL/健康检查不变。

**停止：** 需要改行情键或聚合语义；`adapters.py` 必须拆分才能继续 → 停，另立 G-08-D3。

#### G-08-E：roll

**包结构：**

```text
application/roll/
├── __init__.py          # public
├── book.py              # 原 roll.py
├── detector.py          # 原 roll_detector.py
├── execution.py         # 原 roll_execution.py（回测共享）
├── executor.py          # 原 roll_executor.py
└── service.py           # 原 roll_service.py
```

`domain/roll_policy.py` 不搬。roll_executor/roll_service 存量模块环保留在同包（baseline），不新增环。

**迁 import：** `router/rolls.py`；processes `trade_gateway.py`、`strategy_core.py`；strategy 回测对 roll 的
向下 import 改为 `application.roll` 包根；tests 25 文件。roll 自身对 execution/risk 的向下 import 暂保留
旧平铺路径（execution/risk 尚未成包），待 F/G 批改为包根；这是存量边，不新增。

**行为不变：** 换月事件口径/计划状态机/执行/保护单迁移/回测标记不变。

#### G-08-F：execution

**包结构（示意）：**

```text
application/execution/
├── __init__.py              # public：订单/成交/持仓投影查询、outbox、对账、手动平仓
├── executor.py              # 原 execution.py
├── fill_writer.py
├── order_projection.py
├── order_outbox/            # order_outbox*.py、outbox_*.py（可子包）
├── manual_close/            # manual_close_service.py / manual_close_runner.py
├── reconciliation/          # reconciliation.py / reconcile_status*.py / reconciliation_service.py
├── broker/                  # broker_snapshot.py / broker_position_snapshot.py / broker_sync.py
├── projections.py
├── lock_guard.py
└── legacy_repair.py
```

**向上边 U-10：** `outbox_consumer_support → strategy_service` 的 `PERMISSION_REVOKED_RULE` 下沉 kernel
（规则码是跨域事件/审计契约，不含业务实现）；execution 不再 import strategy。

**公开接口：** `projections`/订单查询/对账/outbox 作为 public re-export。F 批时 settlement（B）、account（C）、
roll（E）已成包，调用方改包根；risk 待 G、strategy 待 H 成包后再收敛，F 批只保留旧路径存量、不新增边。
`messaging/bus_order_port` 已在 B0 改为 `common/order_dto`。

**迁 import：** router 9 文件；processes `trade_gateway.py`（23 处 application import）、`api_dashboard.py`；
tests 35 文件。

**行为不变：** outbox 门控顺序（终态→账号→过期→intent→allowed→ready→permission→quote→margin→reserve→execute）、
订单状态机、对账键/TTL、手动平仓任务状态机不变。

#### G-08-G：risk_protection

**包结构：**

```text
application/risk_protection/
├── __init__.py              # public：保护单 CRUD/OCO/查询/触发、R-10 评估
├── order_service.py         # 原 protective_order_service.py（facade，保留为包内公开门面）
├── models.py / create.py / edit.py / query.py / trigger.py / ...
├── quantity_*.py / flat_sweep.py / closed.py / roll.py / strategy_update.py
└── margin_risk.py
```

**消除 3 条向上边：**

- U-11/U-12：`PositionReadPort`（kernel）返回本地成交投影/持仓只读视图；execution 实现复用现有
  `project_trades/project_account_trades`；risk 不 import `projections`，不复制投影规则。
- U-13：`CostProfileReadPort` + `CostProfileSnapshot`（kernel）；settlement 实现；margin_risk 不再 select
  `InstrumentCostProfile` ORM，不再 import `cost_profile_service`；缺 profile/默认交易所标准的 fail-closed 口径不变。

**迁 import：** router `protective_orders.py`；processes `trade_gateway.py`（保护单循环）；execution 对 risk 的
向下 import 改为 `application.risk_protection` 包根；strategy/roll 对 risk 的向下 import 同步；tests 保护单相关。

**行为不变：** 保护单状态机/OCO 成组改价/触发/部分成交 rearm/数量同步/R-10 默认 30%/90%/策略覆盖不变；
策略侧更新保护单唯一入口不变。

#### G-08-H：strategy

**包结构（分层子包，H1–H4）：**

```text
application/strategy/
├── __init__.py          # public：strategy_service facade 等价 API
├── catalog.py / version.py / contract/ / instance/ / state/
├── intent.py            # strategy_intent_service
├── signals.py           # 原 strategy.py（SignalGenerator/make_generator）
├── pending_execution.py
├── default_strategies.py
├── dry_run/             # dry_run_samples / strategy_dry_run / gate
├── backtest/            # runner / backtest_service / scan / metrics / report_meta / builtin_* / engine（从 infra 上移）
└── live/                # strategy_live_* / strategy_ir_* / strategy_runtime*
```

**例外 E15–E19：** `infrastructure/backtest/engine.py` 上移 `application/strategy/backtest/engine.py`；
infra/backtest 只保留 `backtest_broker.py`/`backtest_store.py`/`clock.py`/`market_data.py`/`timeline_store.py`，
且只依赖 `common/`/domain。这样回测引擎不再 infra→app，且回测/实盘共用同一策略语义（INV-ARCH-01）。

**子批：** H1 策略目录/版本/契约/实例/状态；H2 回测（runner/service/scan/metrics/report/builtin/engine 上移）；
H3 live runtime（code/ir/store/recovery/flush）；H4 intent/dry-run/default/收尾。

**迁 import：** router `strategies.py`/`backtest.py`；processes `strategy_core.py`（20 处）、`backtest_worker.py`、
`backtest_sandbox_worker.py`、`live_sandbox_worker.py`、`strategy_validation.py`；tests 50 文件；
`strategy_service.py` 旧路径改为包根 public。

**行为不变：** 策略/版本/实例生命周期、回测/扫描、dry-run 零副作用、SDK v2、保护单更新边界、
回测/实盘同构不变。

#### G-08-I：收口

- 新增 import-linter `layers` 契约（§4.1）；逐域 `forbidden` 内部子模块契约（P2 已建则保留）；
- checker 域方向规则由 layers 替代；checker 保留 public/映射完整性/防平铺新增/模块环；
- `.importlinter` 22 条例外清零；`ignore_imports` 为空；
- 旧平铺路径残留 0；`application/` 根只允许 `__init__.py` + 各域子包；
- 域级 SCC 为空；3 个模块级环不新增（同域允许保留，baseline 记录）；
- 回写 `architecture.md §4`（已提取状态）、`quality-baseline.md §3.10`、`backend.md` 命令；
- 验收 AC-05、AC-12～16。

---

## 7. 22 条 `infra → application` 例外逐条移除表

> 编号对应 `.importlinter` 当前顺序；E01–E12 = dtos，E13–E14 = account_environment，
> E15–E19 = 回测引擎，E20–E22 = CTP 适配。移除后 **只减不增**。

| 编号 | 源（infra） | 目标（application） | 成因 | 移除批 | 移除方式 | 验证 |
|---|---|---|---|---|---|---|
| E01 | `bar_aggregator` | `dtos` | Bar/Tick | B0 | 改 `common/market_data_dto` | 定向 bar 聚合 + import-linter |
| E02 | `bar_canonical_arbiter` | `dtos` | Bar | B0 | 同上 | 定向仲裁 |
| E03 | `parquet_store` | `dtos` | Bar | B0 | 同上 | 定向落盘 |
| E04 | `contract_chain` | `dtos` | Bar | B0 | 同上 | 定向合约链 |
| E05 | `bar_aggregation` | `dtos` | Bar | B0 | 同上 | 定向聚合 |
| E06 | `backtest/backtest_broker` | `dtos` | Bar/OrderCommand | B0 | 改 `common/market_data_dto`/`order_dto` | 回测定向 |
| E07 | `backtest/engine` | `dtos` | Bar | B0 | 改 `common/market_data_dto` | 回测定向 |
| E08 | `backtest/market_data` | `dtos` | Bar | B0 | 改 `common/market_data_dto` | 回测定向 |
| E09 | `ctp/adapters` | `dtos` | Bar/OrderCommand/Tick | B0 | 改 `common/*_dto` | CTP 定向 |
| E10 | `ctp/ctp_bar_aggregation` | `dtos` | Bar/Tick | B0 | 改 `common/market_data_dto` | CTP bar 定向 |
| E11 | `ctp/mapping` | `dtos` | OrderCommand/Tick | B0 | 改 `common/*_dto` | CTP 映射定向 |
| E12 | `messaging/bus_order_port` | `dtos` | OrderCommand | B0 | 改 `common/order_dto` | outbox 定向 |
| E13 | `bar_canonical_arbiter` | `account_environment` | 环境归一化 | B0 | 改 `common/account_environment` | 行情环境定向 |
| E14 | `ctp/ctp_bar_aggregation` | `account_environment` | 环境归一化 | B0 | 同上 | CTP bar 定向 |
| E15 | `backtest/engine` | `builtin_semantics` | 回测引擎复用编排 | H | engine 上移 `application/strategy/backtest/` | 回测全量定向 |
| E16 | `backtest/engine` | `roll` | 回测换月 | H | 同上；engine 在 strategy 包内 import roll public | 回测换月 |
| E17 | `backtest/engine` | `roll_execution` | 回测换月执行 | H | 同上 | 回测换月 |
| E18 | `backtest/engine` | `signal_pipeline` | 回测信号链路 | H | 同上 | 回测信号 |
| E19 | `backtest/engine` | `strategy` | SignalGenerator | H | 同上；改 `application.strategy` 包根 | 回测策略 |
| E20 | `ctp/adapters` | `account_service` | 账号服务直连 | C | kernel 账号凭证 DTO/端口；组合根注入 | 账号/CTP 定向 |
| E21 | `ctp/adapters` | `ports` | 端口协议 | B0 | 改 `common/ports` | CTP 定向 |
| E22 | `ctp/subscription_manager` | `ctp_subscription_registry` | 订阅需求注册表 | D | kernel `SubscriptionDemandPort` + 注入实现 | 订阅定向 |

**累计：** B0 15 条 → 剩 7；C 1 条 → 6；D 1 条 → 5；H 5 条 → 0。

---

## 8. 失败路径（fail-closed）

| 场景 | 行为 |
|---|---|
| 映射配置缺失/TOML 损坏 | checker 非 0，提示缺失文件；不得按空前缀推断放行 |
| 文件未映射/重复映射 | 非 0，列出文件；新增文件必须先登记域 |
| baseline 缺失/JSON 损坏 | 非 0，提示 `module_boundaries.py baseline`；不得空 baseline 放行 |
| 新增跨域内部 import | 非 0，输出源/目标/域/方向/建议 public 接口；reviewer 拒绝 |
| baseline 条目 stale | 非 0，要求收紧 baseline；禁止“留着以后用” |
| 新增向上边 | 非 0，即使目标在 public 白名单；必须先调整设计 |
| 新增模块级环 | 非 0；存量 3 环仅 baseline 放行 |
| 搬迁导致路径变化但逻辑边不变 | 允许同批重写 baseline 路径；reviewer 核对 diff 仅路径变化；新增逻辑边仍失败 |
| 包与同名模块冲突 | 批次失败/回滚；禁止保留旧模块 + 新包共存合并 |
| 旧路径 shim/re-export 残留 | reviewer 拒绝；INV-ARCH-04 |
| 测试仍 patch 旧路径 | 定向失败 → 停批，同批迁移；不得跳过 |
| R0f 失败/error | 停批，保留第一次现场；不得重试覆盖 |
| import-linter broken | 停批；不得改 `ignore_imports` 掩盖新增 |
| file_size 把移动判为新增 | 停批，修正 `git mv`/rename 识别或 baseline 路径；不得放宽阈值/写入例外规避 |
| 需要改 API/DB/状态机/契约 | 停批回 architect；不在实现批“顺手改” |
| 工具缺失 | fail-closed；容器/宿主缺失均非 0；禁止打印“跳过”当通过 |

---

## 9. 验收标准（供 test 消费）

> 所有命令输出落 `backend/data/acceptance/<日期>/g08-<批>/`；回报只写退出码与关键行。
> 每批按矩阵引用；I 批必须全部通过。

| 编号 | 验收项 | 命令 / 操作 | 通过判定 |
|---|---|---|---|
| G08-AC-01 | checker 可执行且 baseline 幂等 | `python3 scripts/quality/module_boundaries.py check --config backend/.module-boundaries.toml`；连续两次 `baseline` | 退出 0；两次 baseline 内容一致（commit 字段除外） |
| G08-AC-02 | 映射完整性 | checker `check` | 125 个 application 模块 0 UNMAPPED、0 重复；新增未映射文件非 0 |
| G08-AC-03 | A 阶段 baseline 数量 | checker `explain --summary` | 业务跨域边 70（其中向上 13）、kernel 允许边 39、模块环 3；baseline 冻结非 kernel 的 70 条；与本文差异 ≤5% |
| G08-AC-04 | 负向注入 | 临时新增跨域边/向上边/stale 条目/未映射文件/模块环，跑 checker | 5 类均非 0；还原后 0 |
| G08-AC-05 | 层契约 | `cd backend && PYTHONPATH=src lint-imports --config .importlinter`；I 批加 `layers` 后同命令 | A–H：3 kept / 0 broken；I：layers + 3 kept / 0 broken |
| G08-AC-06 | 包结构与 public | `find backend/src/futures_trading/trading/application -maxdepth 2 -type f -name '*.py'`；`rg "from .*application\.[a-z_]+\.(?!__init__)"`；checker `explain --summary` | 目标域文件在子包；跨域 import 只到包根；旧平铺文件 0；I 批 checker 内部跨域边 0 |
| G08-AC-07 | 受影响定向 + R1 | `bash scripts/agent/test.sh r1a` / `r1b`（按域选） | 0 failed / 0 error；定向负路径通过 |
| G08-AC-08 | 全量行为不变 | `bash scripts/agent/test.sh r0f`（每批收口一次） | 0 failed / 0 error；无 warnings summary |
| G08-AC-09 | API 契约不变 | 批前/批后 `curl -s http://127.0.0.1:8000/openapi.json` diff | path/method/schema 0 diff |
| G08-AC-10 | 体量/重复不上升 | `bash scripts/quality/ratchet.sh backend` | 退出 0；file_size/duplication/metrics ≤ baseline；rename 识别正确 |
| G08-AC-11 | 22 条例外递减 | `.importlinter` `ignore_imports` 行数；checker 例外清单 | B0 后 7；C 后 6；D 后 5；H 后 0；无新增 |
| G08-AC-12 | 旧路径残留 0 | `rg -e "trading\.application\.settlement" -e "trading\.application\.account_service" -e "trading\.application\.strategy_service" -e "trading\.application\.roll_executor" -e "trading\.application\.execution" -e "trading\.application\.projections" backend/src backend/tests`（按批调整） | 目标旧路径 0；包根 public 命中除外 |
| G08-AC-13 | 域级无环 | checker `check --cycles`；I 批 `layers` 契约 | 域级 SCC 空；模块级仅 3 个存量环 |
| G08-AC-14 | 启动 smoke | 8 进程容器启动；`healthz`；`python -c "import futures_trading.processes..."` | 全部 import 成功；healthz 200；无 ImportError/循环 |
| G08-AC-15 | 无兼容 shim | `rg` 旧模块文件仍存在/re-export；reviewer | 旧文件已删除；包根仅 public API；无“以后再说”别名 |
| G08-AC-16 | 文档回写 | 检查 `architecture.md §4`、`quality-baseline.md §3.10`、`backend.md` 命令 | 状态/命令/例外数与代码一致 |

**每批最低门禁：** AC-01/02/03（A 之后）、AC-05、AC-06、AC-07、AC-08、AC-09（不改路由也必须 diff 0）、AC-10；
涉及例外/向上边的批加 AC-11/12；I 批全部。

---

## 10. 非目标（明确不做）

- **不做一次性目录大搬迁**（不把 `trading/` 整体改成顶层 `market_data/execution/...`）；只按域分批建子包。
- **不拆 `trading/domain`**；单一 domain 核心不变。
- **不拆 `infrastructure/persistence/models.py`**；不承诺 G-08 后跨域表访问为零。
- **不拆 `infrastructure/ctp/adapters.py`**（2,102 行混合）；只移除其对 application 的依赖。
- **不把 processes 业务继续下沉**（G-01-E2 已做）；G-08 只改 import/装配。
- **不改 API/DB/状态机/交易口径/保护单口径/对账口径/账号隔离/时区**。
- **不解决存量 70 条跨域边以外的重构**；不新增业务功能。
- **不引入微服务/独立 DB/消息中间件/CQRS/event sourcing**（INV-ARCH-17）。
- **不把 checker 做成通用架构平台**；只服务 G-08 过渡与 public/映射 ratchet。
- **不在 G-08 内清理 G-09 注释/命名债务**；落点稳定后再做。

---

## 11. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 域级存量 6 域环 | 直接禁环会全面失败 | A 只冻结；目标层序只减不增；提取批逐条消 13 条向上边；I 批 SCC 空 |
| account 9 条向上边改动大 | retained/账号摘要行为回归 | C1/C2 子批；kernel 端口注入；snapshot 字段/阈值逐项对比；负路径测试 |
| risk 端口化复制规则 | 回测/实盘/风控口径分叉（P0） | 端口实现必须复用 execution/settlement 现有函数；禁止复制；INV-ARCH-01；reviewer 重点审 |
| 跨域 JOIN/ORM 存量 | G-08 后仍有表耦合 | 非目标；新增禁止；reviewer 审 SQL/ORM diff；后续另立表所有权/查询投影批次 |
| processes 装配（trade_gateway 23 处、strategy_core 20 处 application import） | 路径变更导致启动/装配失败 | 每批列 import 清单；api_dashboard/trade_gateway/strategy_core 启动 smoke；AC-14 |
| 测试 patch 488 处/158 文件 | 迁移遗漏、测试假绿 | 包根 re-export 减少外部 import；同批 `rg` 清单；定向失败即停；不保留旧路径 shim |
| 包与同名模块冲突 | 半迁移导致 import 解析不确定 | 每批原子 `git mv` + 删除旧模块；禁止中间态合并；INV-08 |
| file_size rename 误判 | 大文件移动被判新增 >600 | `git mv`；`git diff -M`；`ratchet --staged` 先验证；baseline 只允许路径重写 |
| `__init__` barrel 化 | 启动 eager import、循环、耦合 | 只导出稳定 public API；不 import 全部实现；AC-14 |
| import-linter 例外路径漂移 | 例外数假降/新增 broken | 每批更新 `ignore_imports`；只减不增；AC-11 |
| baseline 成为“永久豁免” | ratchet 失效 | 每条边带移除批/理由；stale 即 fail；reviewer 拒绝无依据例外 |
| 批次范围膨胀 | 单批不可审、回归面失控 | 矩阵文件数上限；超过 1.5 倍停批拆子批；H 拆 H1–H4 |
| 文档/批次漂移 | 跨会话交接错误 | 本文件为矩阵交接物；每批回写状态/证据路径；product 收口沉淀 |

---

## 12. 待确认问题（交主 agent/用户裁决）

1. **architecture §4.3 冲突**：原文“一次性目录重构不属 2026-12 执行计划范围；需要时另立批次并交用户确认”。
   G-08 是分域建包（非一次性），但是否批准其在本发布期执行？不批准则 G-08 只能停在 A ratchet。
2. **G-08-B0 前置**：是否批准在 settlement 前先做 kernel 契约下沉（`dtos/ports/account_environment` → `common/`）？
   不批准则 15 条例外并入 D/H 批，D 批显著膨胀。
3. **目标层序**：`kernel < account < market_data < risk_protection < execution < settlement < roll < strategy`
   是否接受？它要求 account 不再 import strategy/execution（通过端口），risk 不再 import execution/settlement
   （通过端口），execution 不再 import strategy。与 architecture §3 的“公开接口”兼容，但比现状更严格。
4. **同名包替换**：是否接受 `application/settlement/` 直接替换 `settlement.py`、`application/strategy/` 替换
   `strategy.py`（一次性、无旧文件 shim）？不接受则需另定过渡命名，但不推荐。
5. **CTP adapters**：G-08 是否只移除依赖、不拆 `ctp/adapters.py`（2,102 行混合）？拆分另立 G-08-D3/F3。
6. **persistence models**：确认 `models.py` 跨域 ORM 留到 G-08 之后；G-08 不承诺数据隔离。
7. **端口注入方式**：`RetainedProbePort`/`AccountSummaryReadPort`/`PositionReadPort`/`CostProfileReadPort`/
   `SubscriptionDemandPort` 由 processes 注入，还是允许 account/risk 在函数内延迟 import 现有实现？
   本文要求端口注入（避免环），但会改 `AccountRuntimeRegistry()` 直接 new 的调用点，需确认。
8. **测试 patch 迁移**：接受每批同批修改相关测试 patch 路径（不保留旧路径 shim）？若不接受，提取批无法通过。
9. **checker 接入强度**：A 阶段直接 block（用户要求“新增跨域内部 import 失败”），还是先 report-only 一周？
   本文建议直接 block + 5 类负向注入验收。
10. **G-09 顺序**：G-08 落点稳定后再做 G-09 清理，是否确认？搬迁会改注释/命名盘点路径。

---

## 13. 设计过程经验教训（回报主 agent 同步）

1. **import-linter 不能表达“逻辑域”**：先文件级 ratchet、后真实 package，是模块化单体渐进提取的必要过渡；
   直接写 7 条域契约不可执行。
2. **域级 SCC 是 6 域大环**，不能把“禁止环”作为 A 阶段门禁；必须 baseline + 目标层序只减不增，收口再清零。
3. **22 条例外中 15 条可由 kernel DTO/端口一次下沉解决**（B0），先做收益最大；剩余 7 条按 account/market_data/
   strategy 批逐条清。
4. **包与同名模块冲突**（`settlement.py` vs `settlement/`、`strategy.py` vs `strategy/`）决定批次必须原子，
   不能跨会话半迁移。
5. **`strategy.py` 前缀映射陷阱**：脚本按 `strategy_` 前缀会把 `strategy.py` 漏掉（本次盘点出现 1 个 UNMAPPED）；
   映射必须显式清单 + 未映射 fail。
6. **向上边数量可直接用 AST 盘点验证**（13 条），account 占 9 条，是 G-08 最重批；不要把 account 当“小批”。
7. **file_size 的 rename 识别是移动大文件的前置条件**；否则 600 行限制会把纯移动判成新增，批次会假失败。
