# Wave TG（LF7）· trade_gateway core class 拆分设计（行为不变）

> 设计页。只做设计，不含实现。经主 agent / 用户确认后按 §5 矩阵逐批派发；
> 每批可独立开会话执行（矩阵即跨会话交接物）。
> 基线：`trade_gateway.py` 3254 行 / `TradeGateway` 类 3069 行 / 76 个方法；
> 支持层 `trade_gateway_{helpers,guards,margin,support}.py` 已拆出（模块 docstring 标注 LF6；
> 实际提交见 git 历史）。
> 参照先例：`docs/agents/wave-large-files.md`、LF5 `strategy_core` 的 mixin + `_XxxBase` 形态、
> `docs/agents/quality-baseline.md` §3.28/§3.32。

## 0. 背景与目标

**一句话**：把 frozen 的 `processes/trade_gateway.py` 按方法簇拆成同目录 mixin，
先使主文件 <3000 退出 frozen，最终 <1500；只移动定义，行为、订单状态机、账务口径与
CTP 会话生命周期不变。

- 当前 `file_size` 事实：`backend/src/.../trade_gateway.py` frozen=3254；
  `backend/tests/processes/test_trade_gateway.py` frozen=6254。
- 当前主类结构：`__init__` + 75 个业务方法，按语义已可清晰分组（§4）。
- 已存在支持层模块（LF6）：`trade_gateway_support.py`（`GatewaySession/_AccountRouter/_ScopedBus`）、
  `trade_gateway_helpers.py`（常量/纯函数/启动预检）、`trade_gateway_guards.py`（报单守卫）、
  `trade_gateway_margin.py`（R-10/持仓投影）。本 wave 只继续拆 **TradeGateway 类方法**。
- 项目门禁事实：`processes/` 不在 `backend/.module-boundaries.toml` 的 application 域扫描范围，
  `.importlinter` 也不约束 processes 内部；因此本 wave **无域登记/import-linter 配置变更**，
  以 `file_size`、`ratchet`、pytest、lint/mypy 与实际 import 为门禁。

## 1. 已核实事实（设计输入）

1. **唯一 `super()`** 在 `TradeGateway.__init__`（L179）。除 `__init__` 外没有任何方法调用 `super()`。
2. **无裸 `except:`**；所有宽泛捕获均带 `# noqa: BLE001` 与原因注释，迁移时必须逐字保留。
3. **事务点仅 8 处** `async with database.session()`：
   `_cancel_account_pending`、`_record_executor_cancel`、`_persist_overfill`、
   `_audit_account_runtime`、`_persist_risk_event`、`_refresh_session_orders`、
   `_account_profiles`、`_converge_protectives`。
   另有 `_settlement_fetch_semaphore` 的 `async with`（非 DB 事务）。
4. **跨簇调用已存在且稳定**：保护单触发 → 执行 → 异常处理；对账 → 保护单收敛；
   会话同步 → resync → 对账；换月 → 报单守卫/行情；成交快照 → 保护单收敛。
   拆分后仍由 `self` 解析，**不得改写调用关系**。
5. **测试直接访问私有方法**：`gateway._check_protectives`（51 处）、`_sync_sessions`（20）、
   `_reconcile_session`（20）、`_refresh_position_snapshot`、`_roll_once`、`_resync_session`、
   `_settlement_fetch_loop` 等。mixin 化后实例仍可调用，**方法名不可改**。
6. **测试依赖模块全局名做 monkeypatch**（关键风险）：
   - `test_trade_gateway.py` 直接 `monkeypatch.setattr(tg_module, "database", db)`、
     `"should_snapshot"`、`"trade_connection_allowed"`、`_run_startup_preflight`、
     `"PROTECTIVE_*_SECONDS"`、`"SETTLEMENT_FETCH_*"`、`"RESYNC_STALL_ALERT_SECONDS"` 等；
   - `test_trade_gateway_roll.py` patch `gateway_module._order_permission_denied/_order_quote_check/
     _order_margin_check`；
   - `test_trade_gateway_protective_fallback.py` / `test_protective_engine.py` / `test_cancel_outbox.py` /
     `test_trade_gateway_outbox.py` 直接 patch 主模块 `database`。
   **方法移到哪个模块，patch 目标就必须迁到哪个模块**；否则 patch 静默失效（测试红或误用主库）。
7. **已有集中 patch helper**：`tests/processes/_outbox_gateway_support.py::patch_gateway_db`
   遍历一组模块 patch `database`。本 wave 每批新增 mixin 后必须扩展该列表，
   并把直接 patch `tg_module.database` 的用例改为调用该 helper。
8. **mixin 先例**（LF5 `strategy_core`）：同目录模块、`_XxxBase` 类级声明依赖属性/跨 mixin
   `Callable`、mixin 不定义 `__init__`/不写 `super()`、主类多继承并在 `__init__` 初始化状态。
   本设计沿用，不引入协作对象/DI 重构。
9. **日志通道**：支持层模块用 `logger = logging.getLogger(__package__ + ".trade_gateway")`
   保持与主模块同名 logger；新 mixin 同样如此，禁止另起 logger 名。
10. **file_size 规则**：新增 backend src 文件 600 warn / 800 fail；被改文件净增 ≤ +100；
    当前 ≥3000 的 frozen 文件净增必须 ≤ 0。拆分只会减少主文件行数，天然满足；
    但**测试文件 frozen 净增也必须 ≤0**，改测试 import 时不得净增。

## 2. 不变量（拆分必须始终成立）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-TG-01 | 行为等价：同一输入下订单/成交/持仓/审计/风险事件序列与 payload 逐字一致 | 既有断言不变；T1/T2 0 failed |
| INV-TG-02 | 订单状态机不变：保护单 `ARMED→TRIGGERED→EXECUTING→FILLED/REARMED/REJECTED`、`claim_triggered` 前 TD/报价/持仓门控、换月订单唯一出口 | 保护单/换月定向测试 + reviewer 对照 diff |
| INV-TG-03 | 权限与风控前置不变：`_order_permission_denied/_order_quote_check/_order_margin_check/_reserve_order` 的调用点与顺序不变，异常 fail-closed | `test_trade_gateway`、`test_margin_guard`、换月测试 |
| INV-TG-04 | 账号隔离不变：所有 DB 查询/写入、行情键、Redis key 的 `account_id` 条件与作用域不变 | `grep -n account_id` + T2 |
| INV-TG-05 | 对账/结算语义不变：epoch/resync_complete 门控、柜台快照权威、`equity=Balance`、日终快照窗口与幂等 | resync/settlement 定向 + T2 |
| INV-TG-06 | 事件/审计顺序不变：`_persist_risk_event`、`_audit_account_runtime`、claim、rearm、成交投影的先后顺序不重排 | reviewer 对照 `git diff --color-moved` + 定向测试 |
| INV-TG-07 | 事务边界不变：8 处 `database.session()` 的开合位置、提交时机、同一事务内“先 flat sweep 再缩量”不变 | diff 只移动定义；`_converge_protectives` 测试 |
| INV-TG-08 | fail-closed 不变：异常抛出点、错误码、拒绝分支、`noqa: BLE001` 宽泛捕获与原因逐字保留；不新增静默降级 | 负向用例 + diff |
| INV-TG-09 | CTP 会话生命周期不变：`_sync_sessions/_resync_session/_hard_close_session` 的方法体不拆内部；窗口门控、retained/drain、时钟对齐不变 | session/window/retained 定向 + T2 |
| INV-TG-10 | 公开契约不变：`TradeGateway` 构造签名、公开方法、模块级可 import 名（`GatewaySession/_AccountRouter/_ScopedBus` 等）保持可用 | import 冒烟 + 调用方 grep |
| INV-TG-11 | 无 shim / 无双份定义：被移方法只在 mixin 定义一次；主模块不保留仅为测试的再导出；调用方与测试 import 迁到权威模块 | `git grep "def <method>"` 唯一 + reviewer |
| INV-TG-12 | 依赖单向：`support/helpers ← mixin ← 主模块`；mixin 之间不互相 import；跨 mixin 依赖用 `_XxxBase` 声明；不新增运行时环 | import 冒烟 + `python -c "import futures_trading.processes.trade_gateway"` |
| INV-TG-13 | 无新增 `# type: ignore`/目录级 ruff 忽略；mypy/ruff 0 | `mypy src` + `ruff check` |
| INV-TG-14 | 每个新文件 <800 行（目标 <600）；主文件按批次下降，A 批后 <3000、D1 批后 <1500 | `file_size.py check` |
| INV-TG-15 | 每批只改本批方法与对应测试 patch/import；批次可单独 `git revert` | 每批 diff 范围审查 |
| INV-TG-16 | 不删除、不跳过、不放宽任何测试断言；测试拆分只移动函数与 import | pytest 收集数 + reviewer |

## 3. 影响面与改动顺序

- **涉及模块**：仅 `backend/src/futures_trading/processes/` 下新增 `trade_gateway_*.py`，
  改 `trade_gateway.py` 主类组合与 import；改 `backend/tests/processes/test_trade_gateway*.py`
  的 import/patch 目标与（可选）测试拆分。**不涉及** `trading/application|domain|infrastructure`、
  不涉及 DB schema/migration、API/router、前端。
- **配置**：`backend/.module-boundaries.toml` 不改（processes 不在扫描范围）；
  `.importlinter` 不改（无新跨域/层序边）；`file_size` 阈值不改，仅批次收口时收紧 baseline。
- **改动顺序**：
  1. 每批先写 1 页批内设计（方法清单、`_XxxBase` 声明、测试 patch 清单）；
  2. 新建 mixin 文件（方法体逐字移动）；
  3. 主类改为多继承，删除原方法定义，裁剪不再使用的主模块 import；
  4. 同批迁移测试 import 与 monkeypatch 目标、扩展 `patch_gateway_db`；
  5. 定向 T1 + T2 一次 + 门禁；
  6. reviewer 只审本批 diff。
- **批次之间不夹带**：每批只允许新增本批 mixin 文件、改主类组合/import、改对应测试 patch。

## 4. 方法簇矩阵（完整归属，76 个方法）

> 行数为方法定义行数（AST，含 decorator/签名/docstring），批次目标行数为估算（方法行 + 空行）；
> 「依赖」只列跨簇关键调用，簇内调用不列。风险：低/中/高（高=交易状态机/会话生命周期/事务）。
>
> **逐簇风险与 T1/T2 映射**：recovery 中、trigger 中、execute 高、settlement_fetch 中、
> reconcile 中、session_sync 高、session_resync 高、quotes 中、events 中、fill_snapshot 中、
> roll 高；对应 T1 定向与 T2 见 §5 批次矩阵（每批一次 `r0f`）。

### 4.1 主类保留（不抽 mixin）

| 方法 | 行数 | 原因 |
|---|---:|---|
| `__init__` | 49 | 唯一 `super().__init__()`；实例状态、Redis/QuoteReader 构造顺序 |
| `_run` | 134 | 进程组合根：任务创建/取消顺序、闭包注入、`finally` 清理、异常传播 |
| `_manual_close_loop` | 20 | 薄循环入口，保留在主类作为组合根一部分（可后续并入 F 批，非必须） |
| `main()` | 7（模块函数） | 进程入口 |

### 4.2 保护单恢复（`trade_gateway_protective_recovery.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_recover_protective_orders` | 187 | `_persist_risk_event`（事件）、`_protective_position`（本簇） |
| `_protective_rearm_allowed` | 3 | — |
| `_note_protective_rearm` | 11 | — |
| `_cancel_residual_protective_orders` | 43 | — |
| `_wait_protective_closed_quantity` | 23 | — |
| `_protective_position` | 47 | `_session_resynced`、`_note_resync_wait`（对账） |
| **合计** | **314** | 新文件约 380–400 行 |

### 4.3 保护单触发/行情判定（`trade_gateway_protective_trigger.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_protective_loop` | 7 | `_check_protectives`（本簇） |
| `_check_protectives` | 94 | `_execute_protective`（执行）、`_protective_tick`（行情）、`_log_throttled`（事件） |
| `_protective_td_healthy` | 11 | — |
| `_protective_quote` | 71 | `_protective_tick`（行情）、`_log_throttled`、`_spawn_risk_event` |
| `_note_protective_fallback` | 25 | `_spawn_risk_event` |
| `_note_protective_fallback_rejected` | 25 | `_spawn_risk_event` |
| `_alert_protective_quote_unavailable` | 27 | `_log_throttled`、`_spawn_risk_event` |
| `_note_protective_alert` | 35 | `_log_throttled`、`_persist_risk_event` |
| `_spawn_risk_event` | 14 | `_persist_risk_event` |
| `_tick_stale` | 15 | — |
| **合计** | **324** | 新文件约 390–410 行 |

### 4.4 保护单执行（`trade_gateway_protective_execute.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_execute_protective` | 408 | 恢复簇的 `_cancel_residual/_note_rearm/_protective_position/_wait...`、`_persist_risk_event` |
| `_handle_protective_execution_exception` | 130 | 同上 |
| **合计** | **538** | 预计 600–630；若实测 >600，同批拆为 `_execute` 与 `_handle` 两 mixin 文件（不改方法体） |

### 4.5 结算拉取只读通道（`trade_gateway_settlement_fetch.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_settlement_fetch_loop` | 44 | `self._bus/_settlement_fetch_*`（`__init__` 状态） |
| `_handle_settlement_fetch_request` | 151 | `_query_settlement`、`_finish_settlement_fetch` |
| `_query_settlement` | 9 | — |
| `_finish_settlement_fetch` | 52 | — |
| **合计** | **256** | 新文件约 300–320 行；`semaphore/inflight` 语义不可拆 |

### 4.6 对账/结算循环（`trade_gateway_reconcile.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_reconcile_loop` | 10 | `_settlement_once`（本簇） |
| `_settlement_once` | 46 | — |
| `_settlement_loop` | 7 | — |
| `_reconcile_session` | 23 | `_converge_protectives`（成交快照簇） |
| `_reconcile_all_loop` | 7 | — |
| `_settlement_session` | 38 | — |
| `_settlement_all_loop` | 11 | — |
| `_cached_broker_account` | 19 | — |
| `_session_resynced` | 7 | — |
| `_note_resync_wait` | 33 | `_persist_risk_event`（事件） |
| `_note_snapshot_stale` | 12 | `_persist_risk_event`（事件） |
| **合计** | **213** | 新文件约 260–280 行 |

### 4.7 会话同步（`trade_gateway_session_sync.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_sync_sessions` | 224 | `_active_configs/_resync_session`、`_hard_close_session`、事件方法；**整体搬，不拆内部** |
| `_hard_closed_reason` | 9 | —（`@staticmethod`） |
| `_hard_close_session` | 37 | `_cancel_account_pending`、事件方法 |
| `_cancel_account_pending` | 14 | — |
| **合计** | **284** | 新文件约 330–350 行；CTP 生命周期风险高 |

### 4.8 会话 resync/预检（`trade_gateway_session_resync.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_wait_for_preflight` | 32 | 模块级预检函数（helpers） |
| `_active_configs` | 12 | — |
| `_account_sync_loop` | 13 | `_sync_sessions`（会话同步） |
| `_schedule_resync` | 41 | `_delayed_resync`、`_resync_done` |
| `_delayed_resync` | 4 | — |
| `_cancel_resync_tasks` | 11 | — |
| `_resync_done` | 40 | `_reschedule_status_rewrite`、`_schedule_resync` |
| `_reschedule_status_rewrite` | 9 | — |
| `_resync_session` | 77 | `_reconcile_session`、`_recover_protective_orders`、`_refresh_session_orders`；**整体搬** |
| `_ensure_symbol` | 29 | — |
| `_account_environment` | 5 | — |
| **合计** | **273** | 新文件约 320–340 行 |

### 4.9 行情/报价（`trade_gateway_quotes.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_read_quote` | 11 | `_account_environment`（resync 簇） |
| `_quote_payload` | 10 | `_read_quote` |
| `_tick_from_snapshot` | 7 | `_read_quote` |
| `_protective_tick` | 47 | `_account_environment`、`_quote_payload`、`_log_throttled`、`_note_contract_mismatch` |
| `_note_contract_mismatch` | 31 | `_persist_risk_event`（事件） |
| **合计** | **106** | 新文件约 145–160 行 |

### 4.10 事件/订单投影（`trade_gateway_events.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_record_order_projection` | 4 | — |
| `_record_overfill_event` | 7 | `_persist_overfill` |
| `_record_executor_cancel` | 19 | — |
| `_persist_overfill` | 13 | — |
| `_audit_account_runtime` | 13 | — |
| `_persist_risk_event` | 21 | — |
| `_log_throttled` | 8 | — |
| `_consume_order_records` | 11 | — |
| `_refresh_session_orders` | 48 | — |
| **合计** | **144** | 新文件约 190–210 行 |

### 4.11 成交快照/保护单收敛（`trade_gateway_fill_snapshot.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_fill_snapshot_loop` | 20 | `_schedule_fill_snapshot` |
| `_on_manual_close_filled` | 3 | — |
| `_schedule_fill_snapshot` | 10 | — |
| `_fill_snapshot_after` | 11 | `_refresh_position_snapshot` |
| `_refresh_position_snapshot` | 35 | `_cached_broker_account/_note_snapshot_stale`（对账） |
| `_converge_protectives` | 96 | `_session_resynced`（对账）；**同事务“先 sweep 再缩量”不可拆** |
| **合计** | **175** | 新文件约 220–240 行 |

### 4.12 换月（`trade_gateway_roll.py`）

| 方法 | 行数 | 依赖（跨簇） |
|---|---:|---|
| `_roll_loop` | 13 | `_roll_once` |
| `_roll_once` | 40 | `_account_profiles`、`_execute_roll_order`、`_tick_from_snapshot`（行情） |
| `_execute_roll_order` | 73 | 报单守卫/行情/`_cached_broker_account`；**唯一换月下单出口，不拆** |
| `_roll_price_validator` | 14 | `_read_quote`（行情） |
| `_account_profiles` | 17 | — |
| **合计** | **157** | 新文件约 200–220 行 |

> 行数合计：2784（方法定义）+ 类体空行/装饰器约 285 = 3069（当前类体）。
> 主类最终只留 `__init__`、`_run`、`_manual_close_loop`、import 区与 `main`，约 350–450 行。

## 5. 批次矩阵

> 每批硬约束流程（沿用项目 wave 形态）：**实现前 1 页设计 → 只改本批方法/对应测试 patch →
> 受影响 T1 + T2 一次 → reviewer 只审本批 diff → 最多 2 轮修复**。
> T1 统一入口 `bash scripts/agent/test.sh pytest <文件> [参数]`；T2 统一
> `bash scripts/agent/test.sh r0f`（交易核心，每批一次）。

| 批 | 范围（新增文件） | 主文件目标 | 依赖 | 风险 | T1 定向 | T2 | 停止/回滚 |
|---|---|---|---:|---|---|---|---|
| **LF7-A** | 保护单恢复 + 触发（`protective_recovery`, `protective_trigger`） | 3254→**约 2600（<3000）** | 无 | 中 | `test_trade_gateway.py -k "protective or trigger or rearm or recover"` + `test_protective_engine.py` + `test_trade_gateway_protective_fallback.py` | r0f | 恢复/触发顺序差异或 patch 失效即回滚 |
| **LF7-B** | 保护单执行 + 异常伞（`protective_execute`；必要时拆两文件） | →**约 2050** | A（复用恢复簇方法） | 高 | 同上 + `-k "execution or protective"` + `test_trade_gateway_roll.py` | r0f | 状态机/异常/事务差异即回滚 |
| **LF7-C** | 结算拉取 + 对账/结算循环（`settlement_fetch`, `reconcile`） | →**约 1570** | 无强依赖；建议 A/B 后 | 中 | `test_trade_gateway_settlement_fetch.py` + `test_settlement_fetcher.py` + `test_trade_gateway.py -k "settlement or reconcile"` | r0f | 结算/对账/收敛差异即回滚 |
| **LF7-D1** | 会话 resync/预检（`session_resync`） | →**约 1290（<1500 达成）** | C（`_reconcile_session` 在 C 已移或仍主类均可） | 高 | `test_trade_gateway.py -k "resync or session or account_router"` + `test_trade_gateway_retained.py` + `test_trade_gateway_roll.py` | r0f | 三类查询/epoch/重试差异即回滚 |
| **LF7-D2** | 会话同步/硬关闭（`session_sync`） | →**约 1000** | D1 | 高 | `test_trade_gateway.py -k "sync_sessions or window or retained"` + `test_trade_gateway_retained.py` + `test_cancel_outbox.py` + `test_order_cancel.py` | r0f | CTP 生命周期/窗口/drain 差异即回滚 |
| **LF7-E** | 事件/outbox + 成交快照（`events`, `fill_snapshot`） | →**约 670** | B/C（收敛回调） | 中 | `test_trade_gateway.py -k "fill_snapshot or sweep"` + `test_protective_engine.py` + `test_trade_gateway_outbox.py` + `test_cancel_outbox.py` | r0f | 审计/风险/收敛顺序差异即回滚 |
| **LF7-F** | 换月 + 行情（`roll`, `quotes`） | →**约 400** | A-D | 中/高 | `test_trade_gateway_roll.py` + `test_trade_gateway.py -k "roll or quote"` + `test_manual_close_runner.py` + `test_protective_engine.py` | r0f | 换月下单/行情选源差异即回滚 |
| **LF7-G** | 收口：baseline 收紧、文档落地状态 | 约 350–450 | A-F | 低 | 全量冒烟 | 可选 r0f 已绿 | 只更新基线/文档，不改代码 |

**阶段目标**：

- **LF7-A 单独即退出 frozen（<3000）**；若希望余量更大，可 A 批同时完成 recovery+trigger（本设计已按此）。
- **LF7-D1 后主文件 <1500**，满足长期目标；E/F 为把主类进一步收敛到“组合根”的可选优化批，
  不达成也不影响 <1500 目标。若时间/风险受限，可停在 D1/D2。

**每批交付物清单**（缺一不可，供 reviewer/验收核对）：

1. 本批新增的 mixin 文件（含 `_XxxBase` 声明，方法体逐字迁移）；
2. 主类组合声明与 import 裁剪 diff（无重复定义、无未使用 import）；
3. 测试 import / monkeypatch 目标更新 + `patch_gateway_db` 扩展（净增 ≤0）；
4. 定向 T1 日志与 `r0f` T2 日志（0 failed / 0 error，含退出码）；
5. `file_size` 行数证据与 `ratchet.sh backend` 0；
6. reviewer 只审本批 diff 的记录与（最多 2 轮）修复记录；
7. 独立 commit（命名 `refactor(backend): LF7-x ...`，由主 agent/用户授权后提交）。

## 6. 前两批可执行方案

### 6.1 LF7-A：保护单恢复 + 触发

**目标**：主文件 3254→约 2600；新增两个 mixin，各 <450 行；零行为变化。

**步骤**

1. 新建 `trade_gateway_protective_recovery.py`：
   - `class _ProtectiveRecoveryBase`：声明 `logger`、`_log_throttled`、`_persist_risk_event`、
     `_session_resynced`、`_note_resync_wait`、`_execute_protective` 等跨 mixin `Callable`/属性；
   - `class ProtectiveRecoveryMixin(_ProtectiveRecoveryBase)`：搬 §4.2 六个方法，方法体逐字。
2. 新建 `trade_gateway_protective_trigger.py`：搬 §4.3 十个方法；`_ProtectiveTriggerBase` 声明
   `_execute_protective`、`_persist_risk_event`、`_log_throttled`、`_spawn_risk_event`、
   `_protective_tick`、`_session_resynced` 等。**不定义 `__init__`、不写 `super()`**。
3. 主类改为：
   `class TradeGateway(ProtectiveRecoveryMixin, ProtectiveTriggerMixin, ProcessBase)`；
   `__init__/_run/_manual_close_loop/main` 留主类；删除两个文件已搬的方法定义。
4. 主模块 import：加入两个 mixin；裁剪只被被移方法使用的 import（逐个确认 ruff 不报 F401）。
   保留 `_run/__init__` 仍使用的 `_reserve_order/_reject_order/_order_permission_denied/
   _ensure_not_locked/MessageBus/consume_orders/GatewaySession/_AccountRouter/_ScopedBus` 等。
5. 测试同批：
   - `patch_gateway_db` 增加两个新模块；
   - `tg_module.PROTECTIVE_*` 常量 patch 改到实际使用模块（保护触发/执行）；
   - `tg_module.database` 直接 patch 的保护单用例改用 `patch_gateway_db`；
   - 测试 import 若引用仅被移方法使用的常量，迁到 helpers 权威模块；
   - **测试文件净增必须 ≤0**（必要时删除已无用 import/压缩）。
6. 跑 §8 验收与 T1/T2。

**行为等价检查**：`git diff --color-moved=plain` 确认方法体只移动不改写；`_check_protectives`
内 TD→报价→持仓→claim→fallback 事件→`_execute_protective` 顺序逐行不变。

### 6.2 LF7-B：保护单执行 + 异常伞

**目标**：主文件约 2600→2050；新增执行 mixin；风险最高的一批。

**步骤**

1. 新建 `trade_gateway_protective_execute.py`：搬 `_execute_protective`（408）与
   `_handle_protective_execution_exception`（130）；`_ProtectiveExecuteBase` 声明
   `_cancel_residual_protective_orders/_note_protective_rearm/_protective_position/
   _wait_protective_closed_quantity/_persist_risk_event` 等。
2. 若文件 ≥600：同批拆为 `trade_gateway_protective_execute.py`（`_execute_protective`）与
   `trade_gateway_protective_exception.py`（异常处理）；**不得拆方法体**，只按方法边界分文件。
3. 主类多继承加入执行 mixin；`_execute_protective` 的 `try/except` 与
   `_handle_protective_execution_exception` 调用保持逐字。
4. 测试同批：`patch_gateway_db` 扩展；`PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS/
   PROTECTIVE_CANCEL_CONFIRM_SECONDS/PROTECTIVE_REARM_*` 的 patch 目标改到执行/恢复模块；
   `test_trade_gateway.py` 中 `mark_triggered_result/rearm_protective` 等如被 patch，按实际模块调整。
5. 验证：保护单执行/部分成交/rearm/异常/零成交用例必须全绿；T2 r0f。

## 7. 测试拆分建议（`test_trade_gateway.py` 6254 行）

**结论：应拆，但不阻塞 core 的前两批。** 理由：

- 测试文件已 frozen（6254），改 import/patch 时净增必须 ≤0，维护成本高；
- core 拆分后每批需要“按簇”定位测试与 patch，单文件 6254 行定位差、reviewer diff 噪声大；
- 拆成与 mixin 对齐的文件后，每批只改本簇测试，符合“reviewer 只审本批 diff”。

**建议时机**：作为独立批次 **LF7-T0**，在 `LF7-A` 之前或与之并行（纯移动，不改断言）；
若用户坚持“优先 core”，可先做 A/B，但 A/B 的测试 patch 改动会集中在大文件，需严格控制净增。

**拆法**（目标每文件 400–800 行，新测试文件 fail 800、无 warn）：

| 新文件 | 内容（按现有语义/函数簇） | 共享 helper |
|---|---|---|
| `test_trade_gateway_preflight.py` | 启动预检、reconcile status、schema/DB/Redis 失败、`_wait_for_preflight` | `_outbox_gateway_support.py` |
| `test_trade_gateway_orders.py` | payload/命令 roundtrip、占位/幂等、权限/行情门、`TestOrderPermission`、`TestExecutionQuoteGate*` | `_outbox_gateway_support.py` |
| `test_trade_gateway_session.py` | `_AccountRouter`、session stop/drain、resync、window、epoch、retained、scoped bus | `_outbox_gateway_support.py` |
| `test_trade_gateway_protective_core.py` | 保护单恢复/触发/执行/rearm/部分成交（与已有 `protective_fallback`、`test_protective_engine` 不重复） | `_protective_gateway_support.py` |
| `test_trade_gateway_fill_snapshot.py` | 成交快照、flat sweep、数量缩量、`TestSweepGateway` | `tests/support/protective.py` |
| `test_trade_gateway_settlement.py` | 日终快照、结算/对账、broker snapshot 新鲜度（结算拉取已有独立文件） | `_outbox_gateway_support.py` |
| `test_trade_gateway_roll.py`（已有） | 换月 | — |
| `test_trade_gateway_outbox.py` / `_retained.py` / `_protective_fallback.py`（已有） | 保持 | — |

### 7.1 LF7-T0 落地记录（2026-12-13，基于 `f2846af`）

已按“纯移动”完成拆分：原 `test_trade_gateway.py` 6243 → **527 行**，退出 frozen；
`pytest --collect-only` 拆分前后均为 **157**，无新增 skip；测试函数体/断言/parametrize 经 AST
逐定义对比与 HEAD 完全一致（198 个顶层定义无丢失、无改写）。

| 文件 | 行数 | 内容 |
|---|---:|---|
| `test_trade_gateway.py` | 527 | 基础：payload/命令、outbox 消费、幂等占位、账号路由、scoped bus、锁仓/刷新会话 |
| `test_trade_gateway_preflight.py` | 418 | 启动预检、reconcile status、schema/DB/Redis 失败 |
| `test_trade_gateway_session.py` | 641 | 会话同步、服务窗口、账号切换、drain/stop、consumer 先启动 |
| `test_trade_gateway_resync.py` | 614 | 重启 resync、退避、resync 门控、周期对账 epoch |
| `test_trade_gateway_protective.py` | 580 | 保护单触发/执行/rearm/部分成交/tick |
| `test_trade_gateway_protective_recovery.py` | 389 | 保护单重启恢复、无持仓触发取消 |
| `test_trade_gateway_protective_sweep.py` | 587 | 成交/对账快照 flat sweep 与数量缩量 |
| `test_trade_gateway_settlement.py` | 430 | 结算 equity、对账交易日、对账日志、broker snapshot 新鲜度 |
| `test_trade_gateway_orders.py` | 692 | 手动单 outbox → FillWriter、`TestOrderPermission` |
| `test_trade_gateway_quote_gate.py` | 435 | 行情选源、R-10 绑定、`TestExecutionQuoteGate*` |

共享 helper 抽到同目录三个 support 模块（新文件 <800，符合 backend_tests 阈值）：

- `_trade_gateway_core_support.py`（263）：`FakeBus`/`FakeExecutor`/`PAYLOAD`/`_OUTBOX_ROWS`/autouse
  `_stub_outbox_store`/`_RouterSession`/`_CaptureBus`/`_StopGateway` 等；
- `_trade_gateway_resync_support.py`（422）：账号/快照种子、`_ResyncGateway`/`_FlakyResyncGateway`、
  `_silence_redis`、窗口替身、对账日志 helper；
- `_trade_gateway_protective_support.py`（426）：`_ProtectiveGateway`/`_seed_protective` 系列、
  `_ScriptedExecutor`/`_SequenceProtectiveGateway`、恢复 helper。

收口证据：T1 10 文件 **157 passed**；T2 `r0f` **4560 passed**；`ruff check src tests` 0；
`mypy src` 0（352 files）；`ratchet.sh backend` 0；`file_size.py check --scope backend` 0，
`file_size.json.frozen` 清空。`regression-r1b.txt` 已登记全部新测试文件。

### 7.2 LF7-D2/E/F 落地记录（2026-12-13，基于 `f2846af` + T0）

主文件 **1250 → 308 行**（仅 `__init__`/`_run`/`_manual_close_loop`/`main`），
36 个方法中 33 个整体迁移；AST 逐方法对比：方法体逐字一致、无丢失、无重复定义。

| 新文件 | 行数 | 方法 |
|---|---:|---|
| `trade_gateway_session_sync.py` | 341 | `_sync_sessions`（整体）、`_hard_closed_reason`、`_hard_close_session`、`_cancel_account_pending` |
| `trade_gateway_events.py` | 186 | `_record_*`/`_persist_*`/`_audit_account_runtime`/`_log_throttled`/`_consume_order_records`/`_refresh_session_orders` |
| `trade_gateway_fill_snapshot.py` | 226 | 即时快照 5 方法 + `_converge_protectives`（同事务块整体搬） |
| `trade_gateway_roll.py` | 227 | `_roll_loop`/`_roll_once`/`_execute_roll_order`/`_roll_price_validator`/`_account_profiles` |
| `trade_gateway_quotes.py` | 155 | `_read_quote`/`_quote_payload`/`_tick_from_snapshot`/`_protective_tick`/`_note_contract_mismatch` |

patch 重定向：`patch_gateway_db` 增加 events/fill_snapshot/roll/session_sync（不再 patch 主模块，
主模块已无 `database`）；`trade_connection_allowed`、换月守卫函数、`ExecutionQuoteDenial` 与
`tg.database` 类 patch 改指向实际模块（模块对象或 dotted path）。测试净增相对 T0 基线 **-4 行**。

收口证据：T1 定向 342 passed；D2/E/F 各一次 `r0f` 均 **4560 passed**（约 344–346s）；
`ruff check src tests` 0；`mypy src` 0（357 files）；`lint-imports` 5 kept/0 broken；
`domain_registry`/`module_boundaries` 0；`file_size check --scope backend` 0；
`ratchet.sh backend --base HEAD` 0。

**约束**：

- 只移动测试函数/类与 import，不删除、不合并、不改断言与 fixture 语义；
- 模块级共享状态（如 `_OUTBOX_ROWS`、`PAYLOAD`）按“使用方最小集”随迁；重复 helper 抽到
  `tests/processes/_outbox_gateway_support.py` / `_protective_gateway_support.py`，
  不得复制两份（duplication 门禁）；
- 测试拆分批次必须 `pytest --collect-only` 对比拆分前后用例数一致；
- 拆分后主测试文件行数下降，frozen 条目可随 `file_size baseline --update` 收紧；
  新测试文件 <800。

## 8. 接口与落位

- **落点**：全部与主文件同目录 `backend/src/futures_trading/processes/`，不建子包、不迁移目录。
- **命名**：`trade_gateway_<簇>.py`；mixin 类 `XxxMixin`，依赖声明基类 `_XxxBase`；
  沿用 LF5 `strategy_core_*` 形态。
- **mixin 形态**：
  - 不定义 `__init__/__new__/__init_subclass__`、不写 `super()`；
  - 类级声明本 mixin 使用的实例属性与跨 mixin 方法（`Callable[..., Coroutine[Any, Any, Any]]`
    或方法签名）；类型不精确时沿用 LF5 的 `Callable[..., ...]`，不新增 `type: ignore`；
  - 文件头 `from __future__ import annotations`；`logger = logging.getLogger(__package__ + ".trade_gateway")`；
  - 方法内延迟 import 与 `# noqa: PLC0415` 原因逐字保留；
  - 宽泛捕获 `# noqa: BLE001` 与原因逐字保留。
- **主类**：`class TradeGateway(<各 Mixin>, ProcessBase)`；`__init__/_run/_manual_close_loop` 留主类；
  不重复定义任何已移方法。
- **依赖方向**：`support/helpers ← mixin ← 主模块`；mixin 之间不运行时互相 import；
  跨 mixin 只经 `self` + `_XxxBase` 声明。**禁止**旧主模块保留被移方法/再导出（shim）。
- **公开名**：`TradeGateway`、`GatewaySession/_AccountRouter/_ScopedBus` 等现有可 import 名保持；
  测试若 import 仅被移方法使用的常量，迁到 `trade_gateway_helpers` 等权威模块。
- **配置**：`.importlinter`、`.module-boundaries.toml`、`file_size` 阈值均不改。

## 9. 失败路径与停止条件（fail-closed）

| 失败点 | 行为 |
|---|---|
| 新模块 import 失败 / 运行时环 | 整批 `git revert`；回设计调整落位；禁止用函数内延迟 import 长期掩盖环（真实延迟依赖保留并写明原因） |
| `mypy` / `ruff` / `ratchet` / `import-linter` 非 0 | 修到 0 或回滚；禁止新增 `type: ignore`、`noqa` 或排除目录 |
| 新文件 ≥800 行 | 该批判失败，按方法边界重新切块；禁止放宽阈值或写入 frozen |
| 新文件 600–799 行 | 允许（warn 不失败），但目标 <600；若连续两批超 600，回到设计重切 |
| 主文件未按目标下降 / 仍 ≥3000（A 批） | 停止，重新核实行数与方法归属，不硬推 |
| T1/T2 出现 failed/error | 先判行为差异；行为差异回滚该批；仅“测试 import/patch 目标位置”可改，且不得改断言，需 reviewer 二审 |
| 测试 patch 未重定向导致误用主库/常量失效 | 视为批失败（P0 风险）；补齐 `patch_gateway_db` 与 patch 目标后重跑，不得跳过 |
| 测试文件 frozen 净增 >0 | 批失败；删除无用 import/改 helper 使其净增 ≤0，或先完成 LF7-T0 拆分 |
| 发现方法依赖 `__init__` 顺序 / `super()` / 生命周期 | 该方法留主类（同 LF5 先例），不强行抽 mixin |
| 单批 diff 超预期（多簇/测试大改） | 停止并回到设计重新切分，不夹带 |

## 10. 不可拆 / 高风险方法清单

以下方法**只能整体移动，不得拆内部阶段**；含 `super()` 或生命周期/异常伞的留主类：

1. `__init__`：`super().__init__()` + 实例状态 + Redis/QuoteReader 构造顺序。
2. `_run`：任务创建/取消顺序、闭包注入、`finally` 清理、`raise exc` 异常传播。
3. `_manual_close_loop`：薄循环，留主类。
4. `_sync_sessions`：CTP 会话生命周期、retained/drain、窗口门控、`CtpConfig/ExecutionService`
   装配顺序与闭包绑定。
5. `_resync_session`：订单/成交/持仓三类柜台查询与 epoch 对齐顺序。
6. `_reconcile_session`：service 注入、epoch/阻断/`reconciled` 语义。
7. `_converge_protectives`：同一事务内“先 flat sweep 再缩量”，顺序与事务边界不可拆。
8. `_check_protectives`：TD 健康→报价→持仓→claim→fallback 事件→execute 的顺序。
9. `_execute_protective`：订单状态机、部分成交/rearm、异常伞；与
   `_handle_protective_execution_exception` 同批移动。
10. `_settlement_fetch_loop`：`semaphore/inflight`、订阅重连、异常隔离语义。
11. 所有含 `database.session()` 的 8 个方法：事务开合位置与提交时机逐字保留。
12. `_execute_roll_order`：换月唯一订单出口，权限/行情/R-10/幂等占位顺序不可拆。

## 11. 验收标准（供 test 消费）

| 编号 | 验收项 | 命令/路径 | 判定 |
|---|---|---|---|
| LF7-01 | 公开 import 契约不变 | `cd backend && .venv/bin/python -c "from futures_trading.processes.trade_gateway import TradeGateway, GatewaySession, _AccountRouter, _ScopedBus"` | 退出码 0 |
| LF7-02 | 主文件体量 | `python3 scripts/quality/file_size.py check --scope backend` | A 批后主文件 <3000；D1 后 <1500；新文件 <800 |
| LF7-03 | 静态检查 | `cd backend && .venv/bin/ruff check src tests --no-cache && .venv/bin/mypy src` | 0，且无新增 ignore |
| LF7-04 | 域/边界门禁 | `python3 scripts/quality/domain_registry.py check && python3 scripts/quality/module_boundaries.py check` | 均 0，且与批前一致（processes 不新增未映射） |
| LF7-05 | import-linter | `cd backend && PYTHONPATH=src lint-imports --config .importlinter` | 5 kept / 0 broken |
| LF7-06 | ratchet | `bash scripts/quality/ratchet.sh backend` | 0（file-size/metrics/noqa/typeignore/naming/duplication/module-boundaries/import-linter/vulture） |
| LF7-07 | 保护单行为等价 | `bash scripts/agent/test.sh pytest tests/processes/test_trade_gateway.py -k "protective or trigger or rearm or recover"` + `tests/processes/test_protective_engine.py` + `tests/processes/test_trade_gateway_protective_fallback.py` | 0 failed / 0 error |
| LF7-08 | 会话/resync 行为等价 | `bash scripts/agent/test.sh pytest tests/processes/test_trade_gateway.py -k "resync or session or account_router or window or retained"` + `tests/processes/test_trade_gateway_retained.py` | 0 failed / 0 error |
| LF7-09 | 结算/对账行为等价 | `bash scripts/agent/test.sh pytest tests/processes/test_trade_gateway_settlement_fetch.py tests/processes/test_settlement_fetcher.py` + `-k "settlement or reconcile"` | 0 failed / 0 error |
| LF7-10 | 换月/outbox/手动平仓 | `bash scripts/agent/test.sh pytest tests/processes/test_trade_gateway_roll.py tests/processes/test_trade_gateway_outbox.py tests/processes/test_cancel_outbox.py tests/processes/test_manual_close_runner.py` | 0 failed / 0 error |
| LF7-11 | T2 全量 | `bash scripts/agent/test.sh r0f`（每批一次） | 0 failed / 0 error |
| LF7-12 | 无 shim / 无双份定义 | `git grep -n "def _recover_protective_orders\|def _execute_protective\|def _sync_sessions"` 应只在 mixin；主模块无再导出 | 每个方法定义唯一 |
| LF7-13 | 行为等价（移动而非改写） | `git diff --color-moved=plain <base>..HEAD -- backend/src/futures_trading/processes` + reviewer 对照 | 方法体无逻辑行变化 |
| LF7-14 | monkeypatch 重定向完整 | `git grep -n "setattr(tg_module\|setattr(tg,\|setattr(gateway_module"` 逐条核对目标模块；`patch_gateway_db` 覆盖所有新模块 | 无指向旧模块的失效 patch |
| LF7-15 | 测试覆盖不减 | `pytest --collect-only` 拆分前后用例数一致 | 数量一致、无 skip 新增 |
| LF7-16 | 可回滚 | 每批独立 commit；`git revert <本批>` 后 T1 复绿 | 可独立 revert |

## 12. 风险与缓解

| 风险 | 说明 | 缓解 |
|---|---|---|
| monkeypatch 命名空间迁移（高） | 测试 patch 主模块全局名，方法移走后失效 | 每批列 patch 清单；扩展 `patch_gateway_db`；必要时新增 `patch_order_guards` 遍历主模块+roll 模块 |
| DB patch 遗漏（高） | 直接 `setattr(tg_module, "database", db)` 只影响主模块，移走的方法仍用真实库 | 统一改 `patch_gateway_db`；批内 grep 所有直接 patch；T2 验证 |
| 事务/顺序漂移（高） | 保护收敛、rearm、对账顺序 | 只移动定义；`_converge` 同事务块整体搬；reviewer 对照 moved diff + T2 |
| MRO/方法重名（中） | 多 mixin 同名会遮蔽 | 方法名唯一性检查；主类不重复定义；mixin 不写 `__init__/super()` |
| 循环 import（中） | mixin 互相 import 或回导主模块 | 严格单向；mixin 只 import support/helpers/application；跨 mixin 用 `_XxxBase` |
| 新文件 600–799 warn（中） | 执行簇预计 600–630 | 目标 <600；超限按方法边界拆两文件（不拆方法体） |
| 测试文件 frozen 净增（中） | 主测试 6254 frozen | 改 import/patch 时净增 ≤0；或先做 LF7-T0 拆分释放额度 |
| 延迟 import 位置变化（低） | 顶层加载 CTP/ExecutionService 影响启动 | 方法内延迟 import 与 noqa 原因逐字保留 |
| duplication/ruff 回归（低） | 新文件 import/base 重复 | 跑 ratchet；按需收紧 duplication 基线（只降不升） |

## 13. 非目标

- 不拆任何方法内部阶段（尤其 `_execute_protective/_sync_sessions/_reconcile_session/_converge_protectives`）。
- 不改订单状态机、权限/风控、账号隔离、对账/结算、事件/审计顺序、事务边界、fail-closed 分支、
  错误码、日志文案、常量值。
- 不把 processes 业务逻辑下沉 application/domain（另立 wave）。
- 不迁移文件目录、不改 `TradeGateway` 公开类名/构造签名/公开方法。
- 不改 `.importlinter`、`.module-boundaries.toml`、`file_size` 阈值。
- 不新增兼容 shim/旧路径 re-export/双份定义。
- 不重构 CTP 适配器、`ManualCloseRunner`、`RollExecutor`（已有 LF3/LF4/LF5 范围）。
- 不删除/跳过/放宽测试；测试拆分只移动，不改断言。
- 不引入协作对象/依赖注入/异步模型变化。

## 14. 不建议做的任务（明确排除）

1. 为行数拆 `_execute_protective`/`_handle_protective_execution_exception` 内部（订单状态机+异常伞，
   拆内部收益低、风险极高）。
2. 为行数拆 `_sync_sessions`/`_resync_session`/`_reconcile_session` 内部（CTP 生命周期与 epoch 语义）。
3. 把保护单/对账/结算从 processes 下沉 application 域（跨域契约变更，需另立 ADR/wave）。
4. 把 mixin 改成协作对象/服务类/依赖注入（会扩大 diff、破坏事务共享与 MRO 先例）。
5. 为通过 file_size 放宽阈值、写入 frozen、加目录排除或 `# noqa`。
6. 把测试断言改宽/删除重复断言来“消除”失败。
7. 一次性全拆（单批 2000+ 行 diff）——必须按 §5 矩阵分批、可独立回滚。

## 15. 待确认问题（交主 agent / 用户裁决）

1. **编号**：支持层 docstring 已用 LF6；本 wave 建议沿用 **LF7** / 批次 `LF7-A…`，验收 `LF7-xx`。
   是否认可，还是改用独立 `TG-*` 编号？
2. **测试拆分时机**：建议独立 `LF7-T0` 先拆 `test_trade_gateway.py`（纯移动）；
   若坚持“优先 core”，则 A/B 批需在 6254 行 frozen 文件上做 patch 重定向（净增必须 ≤0）。
   选择哪一种？
3. **patch 重定向**：方法迁移必然要求测试 patch 目标从 `trade_gateway` 迁到 mixin 模块，
   并扩展 `patch_gateway_db`。是否作为每批强制项（不产生 shim 的唯一方式）？
4. **新文件体量**：执行簇预计 600–630 行（warn 不失败）。是接受单个执行 mixin（warn），
   还是必须拆成 `_execute` 与 `_exception` 两个文件以保持 <600？
5. **阶段边界**：LF7-D1 达成 <1500 后，是否继续 E/F 把主类降到约 400（组合根），
   还是停在 D1/D2 以降低批次风险？
6. **主类保留**：`_manual_close_loop` 是否保留在主类（本设计建议保留；移出无收益）。
7. **测试 import 迁移**：允许把测试从主模块 import 的 `INACTIVE_DRAIN_SECONDS/
   SETTLEMENT_FETCH_*/PROTECTIVE_*/RESYNC_STALL_ALERT_SECONDS` 等迁到 helpers/mixin 权威模块
   （非 shim、非重复定义）？

## 16. 生命周期

- 本设计页在派发前需主 agent / 用户确认；确认后按 §5 矩阵逐批执行，每批独立会话。
- 每批完成：`file_size baseline --update --reason "LF7-x 拆分 <簇>"` 收紧主文件；
  更新 `docs/agents/quality-baseline.md` 落地状态；reviewer 只审本批 diff。
- 全部收口后：由 product 把“processes core class mixin 拆分规则 + patch_gateway_db 纪律”
  沉淀进 `backend.md`/`reviewer.md`，删除本设计页，git 历史保留。
- 命名与验收编号：`LF7-A…G`，`LF7-01…16`；不与既有 LF1–LF6、WQ、Wave 编号复用。
