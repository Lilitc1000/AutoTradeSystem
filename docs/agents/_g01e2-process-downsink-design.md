# G-01-E2 进程业务下沉设计（临时）

> 范围：`backend/src/futures_trading/processes/trade_gateway.py`（6,698 行）与
> `backend/src/futures_trading/processes/strategy_core.py`（2,552 行）的业务下沉。
> 基线：`docs/agents/quality-baseline.md` §3.4/§7.1 E2、`architecture.md` §2/§3/§4。
> 性质：**等价重构**，行为/API/DB/状态机/Redis 键与 payload 全部不变；本文只做设计，不改业务代码。
> 生命周期：闭环后由 product 沉淀永久教训并删除，git 历史保留。

## 1. 背景与目标

一句话：把 `trade_gateway` 与 `strategy_core` 中可在 application 层独立测试的业务判定/编排，
按“纯函数/数据类 → 编排”分批下沉到 `trading/application/`，`processes/` 只保留组合根、生命周期、
定时循环壳与 adapter 装配；不改任何业务契约。

## 2. 不变量（逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| E2-INV-01 | 行为不变：订单/撤单/对账/保护单/换月/结算/策略运行的判定顺序、错误码、日志语义、Redis 键与 TTL、DB 写入与事务边界全部不变 | 每批受影响定向测试 + R1a/R1b；reviewer 只审本批 diff |
| E2-INV-02 | 契约不变：不改 DB schema/migration、HTTP API/OpenAPI、Redis 键名与 payload 字段、订单/保护单状态机、`account_id` 维度 | `git diff` 无 `backend/migrations/**`；OpenAPI before/after diff 为空（涉及路由时）；键常量审查 |
| E2-INV-03 | 依赖方向：`processes` → `application` 单向；application 新模块不得 import `processes`/`router`；不得新增循环依赖 | `cd backend && PYTHONPATH=src lint-imports --config .importlinter`；`rg "from \\.\\.processes|from futures_trading.processes" backend/src/futures_trading/trading/application` 为空 |
| E2-INV-04 | 不保留兼容旁路：下沉后不在 `processes` 留同名私有副本、`try/except ImportError` 回退、隐藏别名；测试 monkeypatch 目标随符号迁移 | `rg "<被迁符号>" backend/src/futures_trading/processes` 仅剩 import/调用，无定义 |
| E2-INV-05 | 体量只降不升：`trade_gateway.py` frozen（净增 ≤0）；`strategy_core.py` warn（净增 ≤0，且不得 ≥3000）；新文件 ≤600 行 | `python3 scripts/quality/file_size.py check --scope backend` 退出 0 |
| E2-INV-06 | 失败仍 fail-closed：对账/预检/凭证/行情/账号绑定异常不得被下沉改成空值、跳过或默认放行；Redis 写失败仍进 pending 补偿 | 现有负路径测试不改断言；新增位置仅搬函数体 |
| E2-INV-07 | `processes` 不新增业务规则：新逻辑一律落 application；进程只做装配、循环、信号、心跳、adapter 生命周期 | reviewer + QG-05；`git diff` 中 `processes/**` 只允许删除/import/装配 |
| E2-INV-08 | 每批范围隔离：只改本批文件；非本批的 application/domain/infrastructure/migrations 零 diff | `git diff --stat`；reviewer 拒收扩范围 |
| E2-INV-09 | 测试不降级：不得为过门禁删/跳过测试、改断言放宽、把业务代码挪到 `tests/` | 测试 diff 审查；R0f `0 skipped`（既有 skip 例外不变） |
| E2-INV-10 | 账号/时区口径不变：`account_id` 仍全链路；只使用容器本地 `datetime.now()`，禁止新增 +8/tz 转换 | 多账号定向测试；`rg "hours=8|utcnow|astimezone"` 不新增 |
| E2-INV-11 | 幂等/事务不变：outbox/intent/ownership 同事务、Redis pending 补偿、对账 epoch 失效语义不变 | 现有 outbox/对账测试；reviewer |
| E2-INV-12 | 可独立交接：每批有本批 1 页设计、文件清单、不变量、测试集、停止条件；可单独开会话执行 | 批次矩阵逐项核对 |

## 3. 影响面与域选择

### 3.1 域选择结论（E2 只选 2 + 2 个域）

**`trade_gateway` 选 2 个域：**

| 域 | 内容 | 为什么选 | 为什么不全选 |
|---|---|---|---|
| A. 对账域 `reconciliation` | 对账纯函数/签名/状态写入/对账编排（`_reconcile_trade_date`、`_write_reconcile_status`、`_local_snapshot`、`_reconcile_session` 等） | 现状 1,000+ 行全在进程；application 已有纯比较 `reconciliation.py` 与无 I/O 的 `reconcile_status.py`，接缝清晰 | — |
| B. outbox 消费域 `outbox consume` | outbox 状态 payload 纯函数、订单/撤单消费编排（`_consume_outbox_order`、`_consume_orders`、`_consume_cancel_outbox`） | application 已有 `order_outbox`/`order_outbox_dispatch`（写/投递），缺“消费执行”半边；下沉后 dispatcher 与 consumer 同层 | — |
| 保护单域 | `_execute_protective`/`_converge_protectives`/`_check_protectives` 等 | 已有 `application/protective_order_service.py`（2,906 行）；进程内主要是装配/触发胶水，且属 E3 拆分对象 | **E2 不选**：动它会触碰保护单状态机与触发判定，超出“纯下沉” |
| 换月域 | `_roll_loop`/`_roll_once`/`_execute_roll_order` | 已有 `application/roll_executor.py`（2,201 行）；进程内是低频循环壳 | **E2 不选**：收益低、触碰换月执行语义 |
| 结算域 | `_settlement_*`/`_settlement_fetch_*` | 已有 `application/settlement*.py`；quality-baseline §3.4 明确 settlement“暂不动” | **E2 不选**：属 settlement 模块边界，另批 |
| 会话/账号路由 | `GatewaySession`/`_AccountRouter`/`_sync_sessions`/resync | 是 CTP 连接与账号热切换的组合根 | **不选**：必须留在 processes |

**`strategy_core` 选 2 个域：**

| 域 | 内容 | 为什么选 | 为什么不全选 |
|---|---|---|---|
| C. 报单计划/纯函数域 `live outbox plan` | `LiveOutboxLeg`/`LiveOutboxPlan`/`_build_live_outbox_legs`、`_ownership_reservations`、账号绑定 `resolve_runtime_account`/`ensure_runtime_account`、bar payload 解析纯函数 | 零 I/O 或只读运行态；application 已有 `strategy_live_store`/`strategy_live_service`，数据类放同层最自然 | — |
| D. 落库/outbox 事务编排域 `live flush` | `_flush_live`/`_persist_live_rows`/`_flush_live_outbox`/`_reserve_ownership_in_session`/`_enqueue_live_outbox`/`_write_live_runtime_state` | 现状约 380 行事务编排堆在进程，是 strategy_core 最大业务块；application 已有 store/outbox 原语 | — |
| bar 消费/选源、执行门控、恢复、monitor、换月复权 | `_consume_live_bars`/`_process_live_bar`/`_apply_live_execution_gate`/`_monitor_live` 等 | 核心判定已在 `strategy_live_bar_source`/`live_gate`/`live_execution`/`live_recovery`；进程内是订阅/协程壳 | **E2 不选**：胶水与生命周期强耦合，收益/风险比低；留待后续批次 |

> 结论：E2 的域清单固定为 **trade_gateway: A+B；strategy_core: C+D**。保护单/换月/结算/会话不在 E2 内，
> 不得以“顺手”名义扩范围。

### 3.2 目标文件与改动顺序

| 批次 | 新/改文件 | 目标内容 | 依赖 |
|---|---|---|---|
| E2-1 | `application/reconciliation.py`、`application/reconcile_status.py`、`processes/trade_gateway.py`、受影响测试 | 对账纯函数与签名（无 I/O） | 无 |
| E2-2 | `application/reconcile_status_store.py`（新）、`application/reconcile_status.py`、`processes/trade_gateway.py`、`trading/router/reconciliation.py`（仅键统一）、测试 | 对账状态写入 + Redis 键统一 | E2-1 |
| E2-3 | `application/strategy_live_outbox_plan.py`（新）、`application/strategy_live_account_binding.py`（新）、`application/strategy_live_bar_payload.py`（新）、`processes/strategy_core.py`、测试 | 策略报单计划数据类、账号绑定、bar payload 纯函数 | 无（可与 E2-1 并行） |
| E2-4 | `application/outbox_consume_status.py`（新）、`processes/trade_gateway.py`、测试 | outbox 状态 payload 纯函数 | 无 |
| E2-5 | `application/strategy_live_flush.py`（新）、`processes/strategy_core.py`、测试 | 落库/outbox 同事务编排 | E2-3 |
| E2-6 | `application/reconciliation_service.py`（新）、`processes/trade_gateway.py`、测试 | 对账编排（本地快照/报告/状态/持仓快照/epoch） | E2-1、E2-2 |
| E2-7 | `application/order_outbox_consumer.py`（新）、`processes/trade_gateway.py`、测试 | 订单/撤单 outbox 消费编排 | E2-4 |
| E2-8（可选） | `application/execution_session.py`（新）或 `application/account_runtime.py` 扩展 | 仅当 E2-6/E2-7 需要 `GatewaySession` 类型时下沉；否则用 Protocol | E2-6/E2-7 |

> 顺序理由：E2-1/E2-3/E2-4 是纯函数/数据类，先建立“新模块落点 + 测试迁移 + import 方向”模板；
> E2-2/E2-5/E2-6/E2-7 才动 I/O 与编排。每批只做一个域的一个层次。

数据表：**无变更**。API：**无变更**（E2 不碰 router 端点；E2-2 仅让 router 引用同一键构造，path/响应不变）。

## 4. 失败路径（每步 fail-closed）

| 场景 | 必须行为 |
|---|---|
| 新模块 import 失败 / 形成循环依赖 | 停批，回退该批；不得用延迟 import 或 `try/except` 掩盖；回 architect 重新切分 |
| 下沉后发现函数隐式依赖 processes 模块状态 | 停批；将该状态显式化为参数/端口后再设计，禁止复制全局变量 |
| 测试 patch 目标遗漏导致用例失败 | 迁移测试到新模块；禁止在 processes 保留同名副本“让测试过” |
| 对账状态写 Redis 失败 | 保持现状：payload 进 pending、返回失败、下一轮 flush 补写；不得抛出杀循环、不得丢状态 |
| 对账/预检查询异常 | 保持 fail-closed：`reconciled=False`、写 QUERY_UNAVAILABLE；不得当成“柜台无数据”放行 |
| 策略 outbox/intent/ownership 事务失败 | 整体回滚，不留“ownership 已占、outbox 未写”；禁止拆成多事务 |
| 账号绑定为空/离线 | 保持 `NoActiveAccountError`/`AccountBindingChanged` 的 fail-closed；不得默认 active 账号 |
| 行为差异（日志节流/键 TTL/错误分类） | 停批，按“行为不变”修正；不得更新测试断言来迁就实现 |
| 本批 diff 超出文件清单或触碰状态机/DB | 停批，拆批或回 architect；不顺手改 |
| 两轮修复后 R1a/R1b/R0f 仍失败 | 回滚该批，登记阻塞，回 architect 缩小范围 |
| 工具/baseline 缺失 | 按 quality-baseline §6 fail-closed；不得打印“跳过”后当通过 |

## 5. 批次矩阵（E2）

> 每批硬约束流程（沿用 `architect.md`）：**实现前 1 页本批设计 → 只改本批范围 →
> 受影响测试 + R1 一次 → reviewer 只审本批 diff → 最多 2 轮修复 → 证据落盘 → 知识回写**。
> 每批独立 commit、独立可验收、可独立开会话执行；矩阵即跨会话交接物。

| 批次 | 范围 | 依赖 | 必须守住的不变量 | 测试集 | 交付物 |
|---|---|---|---|---|---|
| **E2-1** 对账纯函数/签名（最保守） | `trade_gateway` 中 `_first_broker_trade_date`、`_reconcile_trade_date`、`_coerce_failure_class`、`_report_checked_at`、`_reconcile_log_day`、`_reconcile_failure_signature`、`_reconcile_warning_signature`、`_position_direction`、`_broker_scope_totals` → `reconciliation.py`/`reconcile_status.py` | 无 | E2-INV-01/03/04/05/08 | 定向 `test_trade_gateway.py -k "reconcile or local_snapshot"`、`test_reconciliation.py`、`test_reconcile_status.py`；R1a、R1b；R0f | 代码 diff、测试迁移、`file_size` 净减证据、reviewer 结论 |
| **E2-2** 对账状态写入 + 键统一 | 新增 `ReconcileStatusStore`；`reconcile_key`/`reconcile_block_key`/`RECONCILE_*`/`_RECONCILE_TRACKER/_PENDING/_LAST`/`_status_key`/`_reset_reconcile_status_state`/`_store_reconcile_payload`/`_flush_pending_reconcile_status`/`_remember_reconcile_status`/`_rewrite_reconcile_schedule`/`_write_reconcile_status`/`_write_preflight_status` 下沉；`router/reconciliation.py` 改用同一键构造 | E2-1 | E2-INV-01/02/04/05/06/08 | 定向对账状态 6 个用例、预检 pending 用例、`test_reconciliation_router.py`；R1a、R1b；R0f | 同上 + Redis 键/TTL/payload 等价证据 |
| **E2-3** 策略报单计划数据类/账号绑定/bar payload | `LiveOutboxLeg`/`LiveOutboxPlan`/`_build_live_outbox_legs`/`_ownership_reservations` → `strategy_live_outbox_plan.py`；`NoActiveAccountError`/`AccountBindingChanged`/`resolve_runtime_account`/`ensure_runtime_account` → `strategy_live_account_binding.py`；`_payload_to_bar`/`_parse_live_bar`/`_symbol_from_contract`/`_decimal`/`_int_or_none`/`_is_close_fill`/`_TF_BY_MINUTES` → `strategy_live_bar_payload.py` | 无（可与 E2-1 并行） | E2-INV-01/03/04/05/08/10 | `test_strategy_core_account_binding.py`、`test_strategy_core_draining.py`、`test_strategy_live_outbox.py`、`test_strategy_live_ctp_bars.py`、`test_strategy_live_core.py`（仅类型引用迁移）；R1a、R1b；R0f | 代码 diff、测试迁移、净减证据、reviewer |
| **E2-4** outbox 状态 payload 纯函数 | `_outbox_id_from_payload`、`_outbox_status_payload`、`_outbox_order_state`、`_strategy_outbox_intent_state`、`_cancel_outbox_status_payload` → `outbox_consume_status.py` | 无 | E2-INV-01/03/04/05/08 | `test_trade_gateway_outbox.py`、`test_cancel_outbox.py`；R1a、R1b；R0f | 同上 |
| **E2-5** 策略落库/outbox 同事务编排 | `_flush_live`/`_persist_live_rows`/`_flush_live_outbox`/`_reserve_ownership_in_session`/`_enqueue_live_outbox`/`_write_live_runtime_state` → `strategy_live_flush.py`；锁注册表留在进程或显式注入 | E2-3 | E2-INV-01/06/07/11 | `test_strategy_live_store.py`、`test_strategy_live_outbox.py`、`test_strategy_live_core.py`；R1a、R1b；R0f | 同上 + 事务边界证据 |
| **E2-6** 对账编排 | `_local_snapshot`/`_write_broker_positions`/`_reconcile_once`/`_reconcile_session`/`_reconcile_all_loop` 主体 → `reconciliation_service.py`；循环壳留进程；用 Protocol 注入 broker 快照/保护单收敛 | E2-1、E2-2 | E2-INV-01/02/06/07/10/11 | `test_trade_gateway.py -k reconcile`、`test_reconciliation_router.py`；R1a、R1b；R0f | 同上 + epoch/阻断语义证据 |
| **E2-7** outbox 消费编排 | `_consume_outbox_order`/`_consume_orders`/`_consume_cancel_outbox`/`_consume_cancels`/`_record_cancel_result`/`_load_cancel_target`/`_record_intent_not_active` → `order_outbox_consumer.py`；进程只装配回调 | E2-4 | E2-INV-01/06/07/11 | `test_trade_gateway_outbox.py`、`test_order_cancel.py`、`test_margin_guard.py`；R1a、R1b；R0f | 同上 + 门控顺序证据 |
| **E2-8（可选）** `GatewaySession` 下沉 | 仅当 E2-6/E2-7 无法在 processes 外表达类型时，把 `GatewaySession` 移到 `application/execution_session.py` | E2-6/E2-7 | E2-INV-03/05/07 | R1b 定向；R0f | 同上；默认不做 |

### 5.1 每批硬约束细节

1. **实现前 1 页设计**：写清本批文件清单、迁移符号表、调用点、测试 patch 目标、不会改的东西。
2. **只改本批范围**：`git diff --stat` 必须只含本批文件；禁止顺手修注释/格式/无关 import。
3. **受影响测试 + 回归一次**：定向测试 → 本批 R1a 或 R1b（按域）→ R0f 一次；不得 R1+R0f 双跑全量。
4. **reviewer 只审本批 diff**：重点看定义是否真的删除、是否新增循环、是否改行为、测试是否降级。
5. **最多 2 轮修复**：第 3 轮仍失败即回滚/停批，回 architect。

### 5.2 每批交付物清单

- 1 页本批设计（可并入本文件 §6 或单独临时页）；
- 代码 diff（只本批）；
- 测试新增/更新与证据路径（`/tmp` 或 `backend/data/acceptance/`）；
- `file_size` / `ratchet check` 输出与净减说明；
- reviewer 结论（E2 全部视为高风险，必须有独立 review）；
- commit（Conventional Commits，`Refs: G-01-E2`）；
- 知识回写：本文件批次状态、`quality-baseline.md` §3.7 追加 E2 落地、必要时 `architect.md` 重复劳动预警。

## 6. 第一批最保守方案（E2-1 详细）

### 6.1 选型结论

**第一批 = `trade_gateway` 对账纯函数/签名下沉（E2-1），不含状态写入。**

理由：

1. 零 I/O：不碰 DB、Redis、总线、CTP、文件；不做状态写入。
2. 零状态：不搬 `_RECONCILE_TRACKER/_PENDING/_LAST`，不搬键常量；不存在进程内可变状态迁移。
3. 零契约：不改 Redis 键/TTL/payload、不改状态机、不改 API、不改 DB。
4. 符合 `quality-baseline.md` §7.1 “先 `trade_gateway` 选一个域”的批次顺序。
5. 建立 E2 模板：新模块落点、`processes → application` import、测试 monkeypatch 迁移、体量净减证据；
   后续 E2-2/E2-6 复用同一套做法。
6. 可完全单测：纯函数输入/输出可枚举，失败面小。

> 不选 `LiveOutboxPlan`/账号绑定作为第一批：它同样保守，但会把第一批引到 `strategy_core`，
> 与 §7.1 “先 trade_gateway”不一致；放到 E2-3，作为 strategy_core 的纯函数样板。

### 6.2 迁移符号与目标

| 现符号（processes/trade_gateway.py） | 目标模块 | 目标名（草案） | 依赖 |
|---|---|---|---|
| `_first_broker_trade_date` | `application/reconciliation.py` | `first_broker_trade_date` | 无 |
| `_reconcile_trade_date` | 同上 | `reconcile_trade_date` | 上者 |
| `_position_direction` | 同上 | `position_direction` | 无 |
| `_broker_scope_totals` | 同上 | `broker_scope_totals` | `broker_position`、`contract_key`、`ZERO` |
| `_reconcile_log_day` | 同上 | `reconcile_log_day` | `now_cst` |
| `_reconcile_failure_signature` | 同上 | `reconcile_failure_signature` | `ReconciliationReport` |
| `_reconcile_warning_signature` | 同上 | `reconcile_warning_signature` | 同上 |
| `_coerce_failure_class` | `application/reconcile_status.py` | `coerce_failure_class` | `ReconcileFailureClass` |
| `_report_checked_at` | 同上 | `report_checked_at` | `datetime` |

**明确不迁（本批）**：`reconcile_key`/`reconcile_block_key`/`RECONCILE_KEY`/`RECONCILE_BLOCK_KEY`、
`_status_key`、`_reset_reconcile_status_state`、`_RECONCILE_*` 全局状态、`_store_reconcile_payload`、
`_flush_pending_reconcile_status`、`_remember_reconcile_status`、`_rewrite_reconcile_schedule`、
`_write_reconcile_status`、`_write_preflight_status`、`StartupPreflight`。这些属 E2-2。

### 6.3 行为不变量（本批）

- 函数体逐字等价（仅去掉 `_` 前缀、改模块路径）；参数名/默认值/返回类型/异常类型不变。
- `_reconcile_trade_date` 仍“资金快照 TradingDay 优先，成交 TradeDate 回退”；空值不回退到自然日。
- `_coerce_failure_class` 未知字符串仍归 `UNKNOWN`；`_report_checked_at` 非法输入仍回退 `fallback`。
- `reconcile_log_day` 仍优先 TradingDay、缺失回退北京自然日（`now_cst`）。
- `broker_scope_totals` 仍按 `(contract_key, direction)` 累加、含 0、绝不把查询失败当 flat。
- 不新增日志、不新增 Redis/DB 访问、不新增异常吞噬。

### 6.4 调用点与测试迁移

- `trade_gateway` 内所有调用点改为 import 新符号；删除原定义。
- `tests/processes/test_trade_gateway.py` 中 `tg_module._reconcile_trade_date` 等直接调用改为从
  `futures_trading.trading.application.reconciliation` / `reconcile_status` import；
  不得在 `tg_module` 留同名别名。
- `tests/application/test_reconciliation.py` / `test_reconcile_status.py` 新增/迁移对应纯函数用例。
- 若某测试依赖 `monkeypatch.setattr(tg_module, "_reconcile_trade_date", ...)`，改为 patch 新模块。

### 6.5 失败路径（本批）

- 若发现这些函数隐式依赖 `trade_gateway` 模块级常量（当前无），停批，不复制常量。
- 若迁移后 `_reconcile_session` 行为变化（如异常分类不同），停批，以原函数体为准修正。
- 若测试迁移导致大量无关改动（>10 个测试文件），拆批：先只迁 `reconcile_trade_date` 一族，
  再迁签名一族。

### 6.6 测试集（本批）

```bash
# 定向
bash scripts/agent/test.sh pytest tests/processes/test_trade_gateway.py -q
bash scripts/agent/test.sh pytest tests/application/test_reconciliation.py tests/application/test_reconcile_status.py -q

# 受影响子集（实现者）
bash scripts/agent/test.sh r1a
bash scripts/agent/test.sh r1b

# 批次门禁一次
bash scripts/agent/test.sh r0f

# 质量门禁
python3 scripts/quality/file_size.py check --scope backend
cd backend && PYTHONPATH=src lint-imports --config .importlinter
```

通过判定：定向/ R1a / R1b / R0f 均 `0 failed, 0 error`；无 `warnings summary`；`file_size` 退出 0；
`trade_gateway.py` 行数净减；新文件 ≤600 行。

## 7. 迁移后 `processes/` 保留什么

### 7.1 `trade_gateway` 保留（组合根 / 生命周期 / adapter）

- **进程生命周期**：`TradeGateway(ProcessBase)` 的 `__init__`、`_run`、`main`、`_wait_for_preflight`
  的循环壳、停止信号、task 取消与 `bus.close`/`quote_redis.close`。
- **CTP 会话与账号路由**：`GatewaySession`、`_ScopedBus`、`_AccountRouter`、`_sync_sessions`、
  `_account_sync_loop`、resync 调度/退避、`_hard_close_session`、`_cancel_account_pending`。
- **adapter 装配**：`QuoteSnapshotReader`、`_read_quote`/`_quote_payload`/`_tick_from_snapshot`、
  `_account_environment`、`_cached_broker_account`、`_account_profiles`。
- **定时循环壳**：`_reconcile_all_loop`/`_protective_loop`/`_manual_close_loop`/`_roll_loop`/
  `_settlement_all_loop`/`_settlement_fetch_loop`/`_fill_snapshot_loop` 只做 sleep/调度与调用
  application 用例；不承载判定。
- **进程内运行态容器**：`_live_status` 式的进程级缓存（如 resync/节流/会话状态）可留；
  但业务判定必须取 application 返回值。

### 7.2 `strategy_core` 保留（supervisor / 调度 / 订阅壳）

- **supervisor 生命周期**：`StrategySupervisor.run`、`_run`、`_run_instance_guarded`、
  `_enforce_active_permissions`、`_rollover_loop`、`_run_instance`、`main`。
- **实例任务装配**：`_run_live_instance` 的启动门禁顺序（调用 application `evaluate_live_gate`/
  `load_live_instance` 等）、`_run_live_loop` 的 task 创建/取消、flush 锁注册表与身份校验。
- **消息订阅壳**：`_consume_live_bars` 的 feed/queue/grace task 机制、`_consume_sim_bars`、
  `_watch_live_bar_sources` 的定时触发；bar 解析/选源调用 application。
- **monitor 壳**：`_monitor_live` 的周期/心跳/恢复重试调度；判定调用 application recovery/store。
- **不保留**：报单计划构造、账号绑定判定、落库事务、outbox 状态 payload 的业务实现。

### 7.3 边界判据（reviewer 用）

- `processes` 文件里的 `if/elif` 若在做交易/风控/对账/保护单/结算判定 → 违规，要求下沉。
- `processes` 文件里创建 DB session 并读写业务表 → 违规（除组合根初始化/健康检查）。
- `processes` 里只出现：`asyncio` 循环、task、信号、adapter 构造、application 调用 → 合规。

## 8. 验收矩阵（供 test 消费）

| 编号 | 验收项 | 命令 / 操作 | 通过判定 |
|---|---|---|---|
| E2-AC-01 | 行为不变（对账/outbox/策略 flush） | 每批定向测试 + `bash scripts/agent/test.sh r1a` + `r1b` | `0 failed, 0 error`；无 warnings summary |
| E2-AC-02 | 全量快速回归 | `bash scripts/agent/test.sh r0f`（每批门禁一次） | `0 failed, 0 error`；无 warnings summary |
| E2-AC-03 | 契约不变 | `git diff --name-only` 不含 `backend/migrations/**`；涉及路由时 OpenAPI before/after diff | 无 migration diff；OpenAPI diff 为空 |
| E2-AC-04 | 体量只降 | `python3 scripts/quality/file_size.py check --scope backend`；`git diff --numstat` | 退出 0；`trade_gateway.py` 净减；`strategy_core.py` 净减；新文件 ≤600 |
| E2-AC-05 | 依赖方向 | `cd backend && PYTHONPATH=src lint-imports --config .importlinter` | 退出 0；无新增 broken |
| E2-AC-06 | 无兼容旁路 | `rg "_reconcile_trade_date|_reconcile_failure_signature|_write_reconcile_status|LiveOutboxPlan|resolve_runtime_account" backend/src/futures_trading/processes` | 只匹配 import/调用，无 `def/class` 定义 |
| E2-AC-07 | 质量 Ratchet | `bash scripts/quality/ratchet.sh check --staged`（提交前）；批次门禁 `bash scripts/quality/ratchet.sh check` | 退出 0；指标不高于 baseline |
| E2-AC-08 | 对账状态等价（E2-2） | 定向 6 个状态写入用例 + 预检 pending 用例；检查 Redis 键/TTL=120/payload 字段 | 现有断言全过；键名/TTL/字段不变 |
| E2-AC-09 | outbox 消费等价（E2-7） | `test_trade_gateway_outbox.py`、`test_order_cancel.py`、`test_margin_guard.py` | 门控顺序/状态码/回执不变 |
| E2-AC-10 | 策略 flush 事务等价（E2-5） | `test_strategy_live_store.py`、`test_strategy_live_outbox.py` | ownership/intent/outbox 同事务、回滚语义不变 |
| E2-AC-11 | 进程不承载新业务 | reviewer 检查本批 `processes/**` diff | 只有删除/import/装配；无新判定 |
| E2-AC-12 | 每批独立可交接 | 本文件 §5 矩阵逐项核对 | 文件清单/依赖/测试集/停止条件齐全 |

## 9. 停止条件（任一触发即停批）

1. 需要改 DB schema/migration、订单/保护单状态机、HTTP API/OpenAPI、Redis 键/TTL/payload 契约。
2. 需要 application import `processes`，或出现新的循环依赖。
3. 需要修改 `GatewaySession`/`LiveRuntime` 等核心对象的字段语义才能下沉。
4. 新文件 >600 行，或拆分后原文件仍 ≥3000（`trade_gateway`）或 ≥3000（`strategy_core`）。
5. 单批测试迁移 >15 个文件，或 diff 超出本批文件清单。
6. 出现行为差异（日志/错误分类/重试节奏/事务边界），且不能在不改断言的情况下修复。
7. 两轮修复后 R1a/R1b/R0f 仍失败。
8. 发现设计前提错误（例如函数实际有 I/O、依赖 processes 状态）→ 回 architect 重设计。

## 10. E2 完成定义（建议）

### 10.1 不是“清空”

`processes/` 按 architecture §2 必须保留组合根与生命周期，**不可能也不应该清空到 0**。
E2 的目标是“业务判定/编排离开进程”，不是“进程只剩 main”。

### 10.2 建议采用“双条件”完成定义

**条件 A（结构性，主判据）**：
- `trade_gateway` 的对账域与 outbox 消费域：判定/编排位于 `application/`，`processes` 只剩循环壳与装配；
- `strategy_core` 的报单计划/账号绑定与落库事务：位于 `application/`，`processes` 只剩 supervisor/订阅/调度；
- `processes/**` 本批 diff 无新增业务判定（reviewer 判定）。

**条件 B（体量，辅助判据）**：
- `trade_gateway.py` ≤ **5,000 行**（从 6,698 净减 ≥25%）；
- `strategy_core.py` ≤ **2,200 行**（从 2,552 净减 ≥14%）；
- 新增文件均 ≤600 行，无新增 800 行以上文件。

> 建议：**不要把“每进程至少一个域”当完成定义**——那会让 E2 在只做纯函数后虚报完成。
> 也不要把“清空到阈值”当唯一标准——行数可被注释/空行操纵。以条件 A 为主、条件 B 为辅，
> 两者同时满足才算 E2 完成；若用户要求更严，可把条件 B 收紧为各净减 ≥30%。

### 10.3 分批完成与整体完成

- 每个批次可独立验收、独立 commit；批次完成不等于 E2 完成。
- E2 完成的判定由主 agent/test 在**最后一个编排批次（E2-6/E2-7）收口**时执行，
  证据包括：§8 全矩阵、两进程行数、`processes` 残留审查、R0f 全绿。
- 若 E2-6/E2-7 因风险被用户裁掉，则 E2 完成定义降级为“纯函数/数据类 + 状态写入/计划构造”范围，
  必须在 `quality-baseline.md §3.7` 明确记录未下沉的编排域与原因，不得宣称“processes 已无业务”。

## 11. 非目标

- 不做一次性目录重构（`trading/` → 顶层 `kernel`/`execution` 等）。
- 不改 DB schema/migration、订单/保护单状态机、结算/换月/保护单触发语义。
- 不拆 `application/strategy_live_runtime.py`/`strategy_service.py`/`protective_order_service.py`（属 E3）。
- 不新增进程、HTTP 服务、消息中间件、CQRS/event sourcing。
- 不把保护单/换月/结算/会话生命周期纳入 E2。
- 不追求 `processes` 清空；不为了行数把业务代码挪到 `tests/` 或注释掉。
- 不保留兼容 re-export/隐藏别名/新旧并行实现。
- 不顺手修无关 bug、格式、日志文案；发现的问题登记 backlog。

## 12. 风险与待确认问题

### 12.1 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 对账状态写入下沉改变 Redis 键/TTL/payload | 前端对账页/阻断判定异常（P0） | E2-2 前后键/payload 快照对比；现有 6 个状态用例不改断言 |
| outbox 消费编排下沉改变门控顺序 | 发单/拒绝回执错误（P0） | E2-7 只搬编排、不合并/重排判定；定向门禁用例 |
| strategy flush 下沉拆散事务 | ownership/intent/outbox 不一致（P0） | E2-5 保持单 `database.session()`；现有事务回滚测试 |
| 测试 patch 目标迁移量大 | 批次膨胀/漏改 | 每批先列 patch 目标清单；>15 文件拆批 |
| `GatewaySession` 类型阻碍下沉 | E2-6/E2-7 卡住 | 优先用 Protocol；必要时 E2-8 单独下沉类型 |
| `trade_gateway` frozen 净增 | 门禁失败 | 每批只删不增；新增逻辑放新文件 |

### 12.2 待确认（交主 agent/用户裁决）

1. **第一批选择**：是否同意 E2-1 = `trade_gateway` 对账纯函数/签名（而非先做 `strategy_core` 的
   `LiveOutboxPlan`）？本文建议前者，以符合 §7.1 “先 trade_gateway”。
2. **E2 域范围**：是否同意只选 trade_gateway 的对账 + outbox 消费、strategy_core 的报单计划 + 落库事务？
   保护单/换月/结算是否明确排除到 E3 或后续？
3. **E2 完成定义**：是否接受“结构条件 A 为主 + 行数条件 B（trade_gateway ≤5,000、strategy_core ≤2,200）为辅”？
   还是要求各净减 ≥30%？
4. **E2-2 键统一**：是否允许顺带把 `router/reconciliation.py` 的键构造改为引用 application 常量
   （行为不变、小 diff）？若不允许，E2-2 只改 processes，router 保持存量重复。
5. **`GatewaySession` 下沉**：E2-6/E2-7 若需要类型，是否同意 E2-8 把 `GatewaySession` 移到
   `application/execution_session.py`？还是必须用 Protocol、类型留在 processes？
6. **测试修改边界**：E2 允许修改测试文件的 patch/import 目标（不改变断言语义）是否确认？
7. **批次数量**：E2-1～E2-7（+可选 E2-8）是否接受？是否希望合并纯函数批次以减少 commit 数？
8. **编排批次是否本轮执行**：E2-5/E2-6/E2-7 风险较高，是否先只批准 E2-1～E2-4，编排批次另行审批？

## 13. 验收证据落盘约定

- 每批证据目录：`backend/data/acceptance/202612/g01e2-<批次>/`（gitignored），或 `/tmp/g01e2-<批次>/`。
- 必存：测试命令与退出码、关键日志行、`file_size` 前后行数、`lint-imports` 输出、reviewer 结论。
- 不存凭据/密钥；不 `cat` `.env`；只引用变量名。
- 回报只写结论/证据路径/风险/待确认，不贴长日志。
