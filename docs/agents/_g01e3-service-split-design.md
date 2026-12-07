# G-01-E3 application 巨型 service 拆分设计（临时）

> 范围：`backend/src/futures_trading/trading/application/` 下三个巨型 service：
> `strategy_live_runtime.py`（5,991 行）、`strategy_service.py`（4,182 行）、
> `protective_order_service.py`（2,906 行）。
> 基线：`docs/agents/quality-baseline.md` §3.4/§7.1 E3、`architecture.md` §2/§3/§4、
> `_g01e2-process-downsink-design.md` 的边界经验。
> 性质：**等价拆分**，行为/API/DB 状态机/事务边界/Redis 键与 payload 全部不变；
> 本文只做设计，不改业务代码、不 commit。
> 生命周期：闭环后由 product 沉淀永久教训并删除，git 历史保留。

## 1. 背景与目标

一句话：把三个 application 巨型 service 按“纯函数/数据类 → 独立类 → 编排”分批拆成
**目标模块可识别、单文件 ≤600 行**的模块，原文件退化为公开命名空间 facade，为 G-08
`strategy` / `risk_protection` 模块提取消除二次拆分成本，且不改任何业务契约。

## 2. 不变量（逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| E3-INV-01 | 行为不变：函数/方法体逐字等价；判定顺序、错误码、异常类型、日志语义、返回值与 side effect 不变 | 每批受影响定向测试断言不改 + R1a/R1b；reviewer 只审本批 diff |
| E3-INV-02 | 契约不变：不改 DB schema/migration、HTTP API/OpenAPI、订单/保护单/策略实例状态机、事务边界、Redis 键/TTL/payload | `git diff --name-only` 无 `backend/migrations/**`；OpenAPI before/after 为空；键常量审查 |
| E3-INV-03 | 依赖方向：application 不 import `router`/`processes`；新模块之间单向、无运行时循环 import；同批新模块不得反向 import 原 facade | `cd backend && PYTHONPATH=src lint-imports --config .importlinter`；`rg "from .*(router|processes)" backend/src/futures_trading/trading/application` 不新增 |
| E3-INV-04 | 单一实现：原文件 (`*_service.py` / `strategy_live_runtime.py`) 退化为 facade 后，只允许 `from .x import name as name` 与 `__all__`，**不得保留同名 `def`/`class` 业务定义、`try/except ImportError` 回退、隐藏别名** | `rg -n "^(async )?def |^class " <facade>` 为空；`rg "try:.*import" <facade>` 为空 |
| E3-INV-05 | 体量：所有**新增文件 ≤600 行**（warn）/≤800（fail）；被改原文件净增 ≤0；两个 frozen 文件拆分后退出 >3000 冻结清单；`protective_order_service` 不得被改到 ≥3000 | `python3 scripts/quality/file_size.py check --scope backend`；`git diff --numstat` |
| E3-INV-06 | fail-closed 不变：查询/凭证/行情/账号/持仓快照失败不得被拆成空值、跳过或默认放行 | 现有负路径测试不改断言；新增位置仅搬函数体 |
| E3-INV-07 | `account_id` 全链路与本地时区不变：不新增 +8/utc/astimezone；保护单/实例/持仓/恢复查询仍带账号维度 | 多账号定向测试；`rg "hours=8\|utcnow\|astimezone" backend/src` 不新增 |
| E3-INV-08 | 幂等/事务不变：策略实例启停、保护单 OCO、数量同步、换月迁移仍保持原事务边界与幂等键 | 现有事务/回滚测试；reviewer |
| E3-INV-09 | 测试不降级：不得删/跳过测试、放宽断言、把业务代码挪到 `tests/`；`database`/私有 helper 的 monkeypatch 目标随符号迁移 | 测试 diff 审查；R0f `0 skipped`；patch 目标清单 |
| E3-INV-10 | 目标模块对齐：新文件名前缀即 G-08 归属——`strategy_*` → `strategy`，`protective_*` → `risk_protection`；不得在旧文件继续新增业务 | 文件名清单；reviewer |
| E3-INV-11 | 每批范围隔离：一批只改一个原文件；非本批原文件与 domain/infrastructure/migrations 零 diff | `git diff --stat`；reviewer 拒收扩范围 |
| E3-INV-12 | 可独立交接：每批有本批 1 页设计、符号迁移表、测试 patch 清单、停止条件，可单独开会话执行 | 批次矩阵逐项核对 |

## 3. 目标模块对齐与落点

### 3.1 结论：扁平文件 + 目标前缀（方案 B）

- 与 E1/E2 一致，本批**只在 `trading/application/` 包内拆分**，不建子包、不做目录大搬迁
  （quality-baseline §3.4 规则；architecture §4 迁移规则 3）。
- 新文件名前缀固定目标归属：`strategy_*` 未来整体移入 G-08 `strategy/`；
  `protective_*` 未来整体移入 `risk_protection/`。**文件本身已按单一职责切好，G-08 只做目录移动，不再二次拆分。**
- 已有 `strategy_live_gate.py` / `strategy_live_execution.py` / `strategy_live_store.py` 等
  顶层文件本批不动；G-08 与 E3 新模块一起迁移。

### 3.2 子包化备选（方案 A，交用户裁决，见 §11 待确认 1）

若用户要求现在就子包化，文件清单与批次**完全不变**，仅路径改为
`trading/application/strategy/` 与 `trading/application/risk_protection/`，
原 facade 留在 `trading/application/` 顶层 re-export。路径映射见附录 A。

### 3.3 facade 规则

- 三个原文件保留为**稳定公开命名空间**：router、processes、其他 application 模块和测试
  继续 `from ...strategy_service import create_strategy` 等，不强制全量改 import。
- facade 只允许 re-export：
  ```python
  from .strategy_contract_schema import StrategyContractError as StrategyContractError
  from .strategy_catalog import create_strategy as create_strategy
  __all__ = [...]
  ```
- facade 不是“新旧并行实现”：实现只有一份；reviewer 以 E3-INV-04 的 `rg` 命令判定。

## 4. 影响面：拆分清单

> 行数预算为按当前行号区间估算，实测以 `wc -l` 为准；每批以“单文件 ≤600”为切分依据，
> 超过即继续拆，不靠注释/空行压行数。

### 4.1 `strategy_live_runtime.py`（5,991 → facade ≈100）

| 新模块 | 职责 | 预算 | 依赖 |
|---|---|---|---|
| `strategy_live_runtime_types.py` | `LiveRuntimeSpec`/`OwnershipView`/`LiveIntent`/`LateFill`/`_OrderLegs`/`DecidedBar`/`SymbolStateSnapshot`/`LiveRuntimeSnapshot`/`LiveReplayResult`/`_ExternalCloseLedger` + 状态/拒绝常量 | ≈330 | domain、common、dtos |
| `strategy_live_runtime_helpers.py` | `_local_naive`/`_local_bar`/`_latest_bar_source`/`_shift_bar`/`bar_rejection_reason`/`_protection_price_error`/`_is_shfe_symbol`/`_runtime_config_from_plan`/`_plan_symbols`/`_runtime_text`/`_runtime_list`/`_resolved_params`/`_ownership_views`/`_string_dict`/`_entrypoint_map`/`_SignalRequest`/`_signal_request`/`_build_code_events`/`replay_ir` | ≈400 | types、domain、strategy_sdk |
| `strategy_live_runtime_spec.py` | `load_live_spec`/`load_live_spec_from_snapshot`/`_ir_accepted_params_schema`/`create_live_runtime` | ≈320 | types、helpers、domain validators |
| `strategy_live_runtime_roll.py` | `LiveRollAdjuster` | ≈90 | types、helpers |
| `strategy_live_intent_book.py` | `LiveIntentBook` 存储、只读属性、`create`、`execution_window`、`finalize` | ≈450 | types、helpers |
| `strategy_live_intent_fills.py` | `LiveIntentBook` 成交/ownership/外部平仓（`apply_fill`/`_apply_ownership_delta`/`apply_external_close_fill`） | ≈400 | intent_book、types |
| `strategy_live_intent_orders.py` | `LiveIntentBook` 订单映射、撤单、ack、late fill、快照/恢复 | ≈400 | intent_book、types |
| `strategy_live_ir_core.py` | `IrLiveRuntime` 构造、公开只读 API、含 `super()` 的薄方法 | ≈500 | types、helpers、各 Ir mixin |
| `strategy_live_ir_gate.py` | Ir 门控：quote/bar/live block、rolling、draining、外部持仓 | ≈300 | types、helpers |
| `strategy_live_ir_execution.py` | Ir bar 注册/历史/执行窗口/意图创建/`_execute_trade_action`/`_emit`/`replay` | ≈500 | types、helpers、ir_gate |
| `strategy_live_ir_fills.py` | Ir 成交回填/ownership/外部平仓/撤单/ack/迟到成交 | ≈500 | types、helpers、ir_execution |
| `strategy_live_ir_orders.py` | Ir 订单身份映射/终态/过期/拒单 | ≈350 | types、helpers、ir_fills |
| `strategy_live_ir_snapshot.py` | Ir `export_snapshot`/`restore_snapshot`/`complete_recovery` | ≈350 | types、helpers |
| `strategy_live_code_core.py` | `CodeLiveRuntime` 构造、公开只读 API、委托壳 | ≈450 | types、helpers、intent_book、Code mixin |
| `strategy_live_code_gate.py` | Code 门控：quote/bar/live block、rolling、draining、bar source | ≈300 | types、helpers |
| `strategy_live_code_bars.py` | Code bar 注册/历史/执行窗口/信号接受/`replay` | ≈450 | types、helpers、intent_book |
| `strategy_live_code_fills.py` | Code 成交/订单/外部平仓/快照/恢复 | ≈450 | intent_book、intent_fills、intent_orders |
| `strategy_live_code_sandbox.py` | `_ensure_entrypoints`/`_call_entrypoint`/`start/stop_code_sandbox`/`evaluate_signal_bar`/`_apply_worker_result` | ≈450 | types、helpers、sandbox |
| `strategy_live_code_requests.py` | `_handle_requests`/`_resolve_open_quantity`/`_cancel_request`/`_state_error`/`_ensure_started` | ≈450 | code_sandbox、intent_book |
| `strategy_live_code_protective.py` | `_handle_protective_updates`/`_context` | ≈200 | protective_order_service 公开 API |
| `strategy_live_code_context.py` | `_CodeContextAccess` | ≈180 | types、strategy_sdk |

**拆分技术规则（本文件最复杂）：**

1. `LiveIntentBook` 无 `super()`，优先用 **mixin** 拆成 3 个文件；`self._book` 调用点不变。
2. `IrLiveRuntime`/`CodeLiveRuntime` 有 9 处 `super()`（`register_bar`/`on_signal_bar`/
   `on_execution_bar`/`advance_to`/`_create_intent`/`_execute_trade_action`/`_emit` 等）。
   **含 `super()` 的方法默认留在 core**，不改写为显式基类调用（避免 MRO 语义变化）；
   仅在原型批验证通过后才允许改写。若 core 因此 >600，把**无 `super()` 的公开只读 API**
   再拆到 `strategy_live_ir_api.py` / `strategy_live_code_api.py`（≈300），
   不把含 `super()` 的方法迁出。
3. mixin 方法用显式 `self: "CoreClass"` 注解；类型 import 放 `if TYPE_CHECKING:`，
   运行时无 import，避免运行时环。`import-linter` 当前无 circular 契约；若未来加 circular，
   改用 Protocol 或改为组合。
4. 禁止长期使用 `self: Any`；`Any` 只允许出现在原型验证分支，不得合并。

### 4.2 `strategy_service.py`（4,182 → facade ≈100）

| 新模块 | 职责 | 预算 | 依赖 |
|---|---|---|---|
| `strategy_contract_schema.py` | `StrategyContractError`、参数 schema 校验（`_reserve_risk_schema`/`_validate_schema_labels`/`_param_type`/`_enum_*`/`_param_bound`/`_param_value_error`/`_merge_template_params`） | ≈250 | common.errors、domain contract |
| `strategy_contract_prepare.py` | `_PreparedContract`、`_prepare_contract`、模板契约、`normalize_strategy_mode`、`plan_subscriptions`/`parse_subscriptions` | ≈420 | contract_schema、strategy_ir_validate、strategy_sdk |
| `strategy_catalog.py` | 策略 CRUD：`create_strategy`/`seed_default_strategy`/`list_strategies`/`get_strategy`/`delete_strategy` | ≈520 | contract_prepare、query、dto、quota、margin_risk |
| `strategy_version_service.py` | 版本：`add_version`/`switch_current_version`/`delete_version`/`_latest_code_entrypoints` | ≈420 | contract_prepare、query、dto |
| `strategy_instance_service.py` | 实例 CRUD：`create_instance`/`list_instances`/`delete_instance`/`_get_*_row` | ≈240 | contract_prepare、query、dto |
| `strategy_instance_lifecycle.py` | 启停：`_StartDryRunSnapshot`/`_preflight_start_dry_run`/`start_instance`/`stop_instance`/`_get_active_account`/`ensure_risk_limits_frozen`/`_lock_active_owner` | ≈430 | instance_service、state_service、strategy_live_gate、strategy_dry_run_gate |
| `strategy_instance_batch.py` | 批量/owner 停止：`_run_strategy_instances`/`start_strategy_instances`/`stop_strategy_instances`/`stop_instances_by_owner`/`_stop_instances_by_owner`/`list_permission_revoked_owners` | ≈320 | lifecycle、state_service |
| `strategy_runtime_observation.py` | 运行观测：`get_active_instances`/`load_runtime_payload`/`owner_exists`/`record_audit`/`record_risk_event`/`get_instance_status`/`heartbeat`/`set_instance_status`/`log_message`/`list_logs` | ≈260 | database、models、strategy_runtime_state |
| `strategy_state_service.py` | 状态事件：`append_state_event`/`set_symbol_phase`/`set_symbol_reason`/`_load_instance_with_strategy`/`_load_symbol_state`/`_instance_rule_ids`/`_ownership_dict`/`_position_dict` | ≈400 | database、models、dto |
| `strategy_state_payload.py` | 状态 payload：`_instance_state_payload`/`_state_base_payload`/`_with_observability_fields`/`_cached_state_payload`/`get_instance_state`/`list_instance_events` | ≈400 | state_service、strategy_runtime_state |
| `strategy_instance_query.py` | 去重/权限/owner：`_find_recent_*`/`_is_duplicate_*`/`_ensure_access`/`_has_active_instances`/`_owner_username*`/`_instance_summaries`/`load_version_snapshot_for_dry_run` | ≈350 | database、models、dto |
| `strategy_dto.py` | 策略/实例 DTO：`_fmt_decimal`/`_strategy_brief`/`_strategy_dict`/`_instance_brief`/`_instance_dict`/`_rule_summaries`/`_runtime_config_from_version`/`strategy_version_run_mode` | ≈450 | models、domain contract |
| `strategy_state_dto.py` | 状态 DTO：`_instance_state_payload` 辅助、`_rule_action_types`、`_instance_universe`、`_dedupe_symbols` | ≈350 | models、state_service |

**依赖方向（单向）：**
`contract_schema` → `contract_prepare` → `catalog` / `version_service` / `instance_service`；
`query`/`dto`/`state_dto` 为低层；`state_service` → `state_payload` → `observation`；
`instance_service` → `lifecycle` → `batch`；facade 在最上层 re-export。

### 4.3 `protective_order_service.py`（2,906 → facade ≈100）

| 新模块 | 职责 | 预算 | 依赖 |
|---|---|---|---|
| `protective_models.py` | 常量、`ProtectiveError`、`_view`/`_trigger_when`/`_validate`/`_normalize_contract`/`_tick_size`/`_check_tick_alignment`/`_check_trigger_range`/`_fmt`/`_ensure_not_strategy_managed` | ≈260 | common、instrument_registry |
| `protective_query.py` | 只读：`_account`/`_broker_position_snapshot`/`_local_avg_price`/`_require_position_and_price`/`_get`/`_latest_p0_risks`/`list_protective_orders`/`list_armed`/`list_stuck`/`protective_order_statuses` | ≈420 | models、database、models ORM |
| `protective_closed.py` | 平仓投影：`_closed_quantity`/`_closed_projection_state`/`protective_closed_quantity`/`protective_parent_remaining`/`list_residual_protective_orders` | ≈250 | query、projections |
| `protective_quantity_markers.py` | 数量同步标记：`_protective_order_within_new_order_grace`/`_warn_marker_issue`/`_quantity_expanded_marker_key`/`_marker_redis_client`/`_mark_quantity_expanded`/`_read_quantity_expanded_markers`/`_parse_authoritative_quantity`/`_quantity_text`/`_note_quantity_sync_deferred` | ≈260 | models、settings、database |
| `protective_create.py` | `create_protective_order`、`_UpsertBracketValues`/`_upsert_bracket`/`upsert_bracket_from_fill`/`advance_trailing_stop` | ≈420 | models、query、database |
| `protective_edit.py` | `cancel_protective_order`/`update_protective_order`/`update_oco_group` | ≈280 | models、query、database |
| `protective_strategy_update.py` | `_strategy_update_error`/`update_strategy_protective_order`/`record_strategy_protective_update_rejection` | ≈320 | models、query、database |
| `protective_trigger.py` | `claim_triggered`/`rearm_protective`/`mark_triggered_result`/`cancel_armed_protective_without_position` | ≈360 | models、query、closed、database |
| `protective_flat_sweep.py` | `_normalized_scopes`/`_scope_filter`/`_roll_skip_index`/`cancel_flat_armed_protectives` + AUTO_CANCEL 常量 | ≈360 | models、query、database |
| `protective_quantity_sync.py` | `_QuantitySyncLeg`/`sync_armed_protective_quantities`/`_quantity_sync_row_detail` | ≈440 | quantity_markers、query、closed、database |
| `protective_roll.py` | `cancel_for_roll`/`restore_for_roll`/`create_roll_protectives`/`list_roll_protectives` | ≈220 | models、query、database |

**依赖方向（单向）：**
`models` ← `query` ← `closed` ← `trigger`；`query` ← `create`/`edit`/`strategy_update`；
`quantity_markers` ← `quantity_sync`；`roll` 依赖 `models`/`query`；facade 在最上层 re-export。

### 4.4 测试 patch 迁移规则

| 现状 patch 目标 | 迁移动作 |
|---|---|
| `monkeypatch.setattr(strategy_service, "database", db)` | 改为本批函数实际所在模块；facade 不再保留 `database` 属性 |
| `monkeypatch.setattr(protective_order_service, "database", db)` | 同上 |
| `monkeypatch.setattr(strategy_live_runtime, "SandboxProcess", ...)` | 改为 `strategy_live_code_sandbox` |
| `monkeypatch.setattr(strategy_service, "_owner_usernames"/"_owner_username", ...)` | 改为 `strategy_instance_query` |
| `monkeypatch.setattr(strategy_service, "read_runtime_state", ...)` | 改为 `strategy_runtime_observation`（或实际模块） |
| `monkeypatch.setattr(strategy_service, "create_strategy", ...)` | 若测试直接调用 facade 公开属性可保留；若验证内部调用链，改为 `strategy_catalog` |
| `strategy_service.<public>` / `pytest.raises(strategy_service.StrategyContractError)` | facade re-export 保留，不改 |
| `IrLiveRuntime` `__init__`/`_handle_requests` 的实例 patch | 随方法迁移目标模块；测试文件 `test_strategy_live_runtime.py` 已 frozen，迁移只允许净减或新建测试文件 |

**硬边界：** 禁止在 facade 保留同名 `database` 别名来“让旧 patch 继续生效”；这会制造第二实现入口，
违反 E3-INV-04。

## 5. 失败路径（fail-closed）

| 场景 | 必须行为 |
|---|---|
| 新模块 import 失败/形成循环 | 停批回退；禁止延迟 import、`try/except ImportError` 掩盖；回 architect 调整切分 |
| mixin 原型 mypy 报 `has no attribute` 且 1 轮内无法用 `self: CoreClass`/Protocol 解决 | 停 A3 原型，改用组合或模块函数；不得用 `self: Any` 合并 |
| 含 `super()` 方法迁出后 MRO/调用链变化 | 停批；该方法留在 core，不顺手改写基类调用 |
| facade re-export 被 vulture/ruff 判未使用 | 用显式 `name as name` + `__all__`；仍失败则停批调整导出，不删规则 |
| 测试 patch 目标遗漏导致用例失败 | 迁移 patch 目标到实际模块；禁止在 facade 留同名副本来“让测试过” |
| `database` patch 失效 | 逐测试迁移；一批 patch 迁移 >15 个测试文件则拆批 |
| 拆分后函数隐式依赖原模块全局状态 | 停批；将状态显式化为参数/对象后再设计，禁止复制全局变量 |
| 行为差异（日志/错误分类/事务边界） | 停批，以原函数体为准修正；不得改断言迁就实现 |
| 新增文件 >600（warn）或 >800（fail） | 继续拆细；不得靠注释/空行压行数 |
| 原文件本批净减 <300 行且仍 >3000 | 停批评估切分是否够内聚，回 architect 调整 |
| 两轮修复后 R1a/R1b/R0f 仍失败 | 回滚该批，登记阻塞，回 architect 缩小范围 |
| 工具/baseline 缺失 | 按 quality-baseline §6 fail-closed；禁止打印“跳过”当通过 |

## 6. 批次矩阵（E3，共 15 批）

> 每批硬约束流程：**实现前 1 页本批设计 → 只改本批范围 → 受影响测试 + R1 一次 →
> reviewer 只审本批 diff → 最多 2 轮修复 → 证据落盘 → 知识回写**。
> 每批**只改一个原文件**；每批独立 commit、独立可验收、可独立开会话执行。

### 6.1 批次表

| 批次 | 原文件 | 新模块（本批） | 依赖 | 必须守住的不变量 | 测试集 | 停止条件 |
|---|---|---|---|---|---|---|
| **E3-B1** 契约纯函数/数据类 | `strategy_service.py` | `strategy_contract_schema`、`strategy_contract_prepare`、`strategy_dto`、`strategy_state_dto` | 无 | INV-01/02/03/04/05/09/11 | 定向契约/模板/版本用例；R1a、R1b；R0f | 契约错误类型/422 文案变化 → 停 |
| **E3-B2** 只读查询/状态 | `strategy_service.py` | `strategy_instance_query`、`strategy_runtime_observation`、`strategy_state_service`、`strategy_state_payload` | B1 | INV-01/03/04/05/06/09 | 状态/事件/观测/去重用例；patch 迁移；R1a、R1b；R0f | `database` patch 迁移 >15 文件 → 拆批 |
| **E3-B3** 策略/版本/实例 CRUD | `strategy_service.py` | `strategy_catalog`、`strategy_version_service`、`strategy_instance_service` | B1、B2 | INV-01/02/04/05/06/08 | 策略/版本/实例 CRUD 与配额用例；R1a、R1b；R0f | 事务边界/唯一性变化 → 停 |
| **E3-B4** 启停/批量 + facade 收口 | `strategy_service.py` | `strategy_instance_lifecycle`、`strategy_instance_batch`；facade 删除剩余实现 | B2、B3 | INV-01/03/04/05/06/08 | 启停/dry-run/批量停止用例；R1a、R1b；R0f | 启停状态机/账号门控变化 → 停 |
| **E3-C1** 保护单纯校验/只读 | `protective_order_service.py` | `protective_models`、`protective_query`、`protective_closed` | 无 | INV-01/02/03/04/05/06/09 | 保护单列表/详情/平仓投影用例；R1a、R1b；R0f | 快照 fail-closed 变松 → 停 |
| **E3-C2** 创建/改撤 | `protective_order_service.py` | `protective_quantity_markers`、`protective_create`、`protective_edit` | C1 | INV-01/02/04/05/08 | 创建/改价/OCO/标记用例；R1a、R1b；R0f | OCO 事务/触发价校验变化 → 停 |
| **E3-C3** 策略更新/触发/归零 | `protective_order_service.py` | `protective_strategy_update`、`protective_trigger`、`protective_flat_sweep` | C1 | INV-01/02/04/05/06/07/08 | 策略更新负路径/触发/归零 sweep 用例；R1a、R1b；R0f | 状态机/409/归属判定变化 → 停 |
| **E3-C4** 数量同步/换月 + facade 收口 | `protective_order_service.py` | `protective_quantity_sync`、`protective_roll`；facade 删除剩余实现 | C1、C2、C3 | INV-01/02/04/05/06/08 | 数量同步/换月保护单用例；R1a、R1b；R0f | 数量/归属/事务变化 → 停 |
| **E3-A1** 运行时纯函数/数据类 | `strategy_live_runtime.py` | `strategy_live_runtime_types`、`_helpers`、`_spec`、`_roll` | 无 | INV-01/02/03/04/05/09 | `test_strategy_live_runtime.py -k "spec or roll or snapshot"`；R1a、R1b；R0f | 类型/常量迁移导致 import 面 >8 模块外溢 → 拆批 |
| **E3-A2** intent book 独立类 | `strategy_live_runtime.py` | `strategy_live_intent_book`、`_fills`、`_orders` | A1 | INV-01/03/04/05/08 | `test_strategy_live_runtime.py`（intent/fills）；R1a、R1b；R0f | book 调用点/事件顺序变化 → 停 |
| **E3-A3** Ir 门控/快照（mixin 原型） | `strategy_live_runtime.py` | `strategy_live_ir_gate`、`_ir_snapshot`；原类改为继承两个 mixin，core 仍留在原文件 | A1、A2 | INV-01/03/04/05 | `test_strategy_live_runtime.py`（gate/snapshot）；R1a、R1b；R0f | mixin mypy 不过且 1 轮无法修 → 停，改组合 |
| **E3-A4** Ir 执行/成交/订单 | `strategy_live_runtime.py` | `strategy_live_ir_execution`、`_ir_fills`、`_ir_orders`（mixin） | A3 | INV-01/03/04/05/08 | `test_strategy_live_execution.py`、`test_strategy_live_runtime.py`；R1a、R1b；R0f | 含 `super()` 方法迁移导致语义变化 → 停 |
| **E3-A5** Ir core 收口 | `strategy_live_runtime.py` | `strategy_live_ir_core`（`IrLiveRuntime` 类定义移入，继承全部 Ir mixin；原文件只剩 Code 侧实现与 Ir facade re-export） | A4 | INV-01/03/04/05 | `test_strategy_live_runtime.py`；R1a、R1b；R0f | core 仍 >800 或 MRO 变化 → 停 |
| **E3-A6** Code 门控/bar/成交 | `strategy_live_runtime.py` | `strategy_live_code_gate`、`_code_bars`、`_code_fills`、`_code_context`（mixin） | A2、A5 | INV-01/03/04/05 | `test_strategy_live_runtime.py`（code）；R1a、R1b；R0f | 沙箱/protective 更新语义变化 → 停 |
| **E3-A7** Code 沙箱/请求/保护单 + facade 收口 | `strategy_live_runtime.py` | `strategy_live_code_sandbox`、`_code_requests`、`_code_protective`、`_code_core`；facade 删除剩余实现 | A6 | INV-01/03/04/05/08 | `test_strategy_dry_run.py`、`test_strategy_dry_run_bwrap.py`、`test_strategy_live_runtime.py`；R1a、R1b；R0f | 沙箱 fail-closed/`PROTECTIVE_UPDATE` 语义变化 → 停 |

### 6.2 推荐执行顺序

**推荐 `B → C → A`**：B 风险最低（纯 CRUD/契约，无交易状态机）且可先建立
“facade + 测试 patch 迁移 + baseline 收口”模板；C 次之（保护单状态机但模块单一）；
A 最复杂（运行时状态机 + 父类继承 + mixin），放在模板成熟后执行。
若主 agent 要求按 A→B→C，矩阵不变，但 **A3 的 mixin 原型必须先做且通过后才能排 A4–A7**。

### 6.3 每批硬约束细节

1. **实现前 1 页设计**：写清本批符号迁移表、目标模块、调用点、测试 patch 清单、不会改的东西。
2. **只改本批原文件 + 本批新模块 + 本批测试**；`git diff --stat` 越界即拒。
3. **受影响测试 + R1 一次**：定向测试 → 按域 R1a 或 R1b → R0f 一次；不得 R1+R0f 双跑全量。
4. **reviewer 只审本批 diff**：重点看是否删净定义、是否新增循环、是否改行为、测试是否降级、
   facade 是否只有 re-export。
5. **最多 2 轮修复**：第 3 轮仍失败即回滚/停批，回 architect。

### 6.4 每批交付物清单

- 1 页本批设计（可并入本文件批次状态或单独临时页）；
- 代码 diff（只本批）；
- 测试新增/更新与证据路径（`/tmp` 或 `backend/data/acceptance/`）；
- `file_size` / `ratchet.sh check` 输出与净减说明；
- `lint-imports` 输出；
- reviewer 结论（E3 全部视为高风险，必须有独立 review）；
- commit（Conventional Commits，`Refs: G-01-E3`）；
- 知识回写：本文件批次状态、`quality-baseline.md` 追加 E3 落地、必要时 `architect.md` 预警。

## 7. 第一批详细：E3-B1（契约纯函数/数据类）

### 7.1 选型结论

**第一批 = `strategy_service.py` 的契约校验/准备、DTO 下沉。**

理由：

1. 契约校验与 DTO 是纯函数/数据类，**零 I/O、零 DB session、零状态机**；
2. 不触发 `database` patch 迁移（本批新模块不直接访问 DB）；
3. `StrategyContractError` 可安全移到 `strategy_contract_schema`，facade re-export 后
   router/测试的 `strategy_service.StrategyContractError` 不变；
4. 建立 facade + `__all__` + 显式 re-export 模板，后续 B2–B4 复用；
5. 可立即把 `strategy_service.py` 从 4,182 降到约 2,760（退出 frozen，进入 warn）。

> 不选 A1 作第一批：A1 的 `LiveIntent`/`LiveRuntimeSnapshot` 被 8+ 个应用模块 import，
> 第一批会引入较大 import 迁移面；B1 的迁移面最小，适合做模板。

### 7.2 迁移符号与目标

| 现符号（`strategy_service.py`） | 目标模块 | 目标名 |
|---|---|---|
| `StrategyContractError` | `strategy_contract_schema.py` | 同名 |
| `_reserve_risk_schema` | 同上 | `reserve_risk_schema` |
| `_validate_schema_labels` | 同上 | `validate_schema_labels` |
| `_param_type` / `_enum_token` / `_enum_values` / `_param_bound` / `_param_value_error` / `_merge_template_params` | 同上 | 去 `_` 前缀 |
| `_PreparedContract` | `strategy_contract_prepare.py` | `PreparedContract` |
| `normalize_strategy_mode` / `_normalize_code_entrypoints` / `_prepare_contract` / `_strategy_class_name` / `_template_execution_timeframe` / `_template_plan` / `_prepare_template_contract` / `_require_str` / `plan_subscriptions` / `_subscription_set` / `parse_subscriptions` | 同上 | 去 `_` 前缀（`plan_subscriptions`/`parse_subscriptions` 保持公开名） |
| `_fmt_decimal` / `_strategy_brief` / `strategy_version_run_mode` / `_runtime_config_from_version` / `_rule_action_types` / `_rule_summaries` / `_strategy_dict` / `_plan_source` / `_instance_brief` / `_instance_universe` / `_dedupe_symbols` / `_instance_dict` | `strategy_dto.py` | 去 `_` 前缀 |
| `_rule_action_types` / `_instance_universe` / `_dedupe_symbols` | `strategy_state_dto.py` | 去 `_` 前缀 |

> `_instance_state_payload` / `_state_base_payload` / `_with_observability_fields` /
> `_cached_state_payload` 属 B2 的 `strategy_state_payload.py`，本批不迁。

**明确不迁（留给后续批次）**：所有 `async def` 含 `database.session()` 的 CRUD/查询/状态写入；
`_owner_usernames`/`_owner_username`（B2）；`start_instance` 等启停（B4）。

### 7.3 本批行为不变量

- 函数体逐字等价（仅去 `_` 前缀、改模块路径、改调用点 import）。
- `StrategyContractError` 仍继承 `ValidationError`；构造参数/属性不变。
- 参数类型/枚举/区间/模板合并的错误码与中文文案不变；未知类型仍 fail-closed。
- `normalize_strategy_mode` 对非法输入仍返回 `None`（由调用方决定拒绝），不得改成抛错。
- 不新增日志、不新增 DB/Redis 访问、不新增异常吞噬。

### 7.4 调用点与测试迁移

- `strategy_service.py` 内所有调用改为 import 新模块；原定义删除；facade `__all__` 保留
  `StrategyContractError` 等公开符号。
- `router/strategies.py` 继续 `from ..application.strategy_service import StrategyContractError`
  （facade re-export），不改。
- `tests/processes/test_strategy_versions.py` 等 `strategy_service.StrategyContractError` 引用不变。
- 直接调用私有校验函数的测试（若有）改为从新模块 import；不得在 facade 留同名私有别名。
- 本批不涉及 `database` patch。

### 7.5 测试集（本批）

```bash
# 定向
bash scripts/agent/test.sh pytest tests/processes/test_strategy_contract_create.py -q
bash scripts/agent/test.sh pytest tests/processes/test_strategy_templates_router.py -q
bash scripts/agent/test.sh pytest tests/processes/test_strategy_versions.py -q

# 受影响子集（实现者）
bash scripts/agent/test.sh r1a
bash scripts/agent/test.sh r1b

# 批次门禁一次
bash scripts/agent/test.sh r0f

# 质量门禁
python3 scripts/quality/file_size.py check --scope backend
cd backend && PYTHONPATH=src lint-imports --config .importlinter
bash scripts/quality/ratchet.sh check
```

通过判定：全部 `0 failed, 0 error`；无 `warnings summary`；`file_size` 退出 0；
`strategy_service.py` 行数净减；四个新文件均 ≤600；`lint-imports` 3 kept / 0 broken。

## 8. 验收标准（供 test 消费）

| 编号 | 验收项 | 命令 / 操作 | 通过判定 |
|---|---|---|---|
| E3-AC-01 | 行为不变（定向） | 每批 §6.1 测试集 | `0 failed, 0 error`；无 warnings summary |
| E3-AC-02 | R1a/R1b 受影响子集 | `bash scripts/agent/test.sh r1a`；`r1b` | 均 `0 failed, 0 error` |
| E3-AC-03 | 全量快速回归 | `bash scripts/agent/test.sh r0f`（每批门禁一次） | `0 failed, 0 error`；无 warnings summary |
| E3-AC-04 | 契约不变 | `git diff --name-only` 不含 `backend/migrations/**`；涉及公开 API 时 OpenAPI before/after diff | 无 migration diff；OpenAPI diff 为空 |
| E3-AC-05 | 体量只降 | `python3 scripts/quality/file_size.py check --scope backend`；`git diff --numstat` | 退出 0；原文件净减；新文件 ≤600（>800 即失败） |
| E3-AC-06 | 依赖方向 | `cd backend && PYTHONPATH=src lint-imports --config .importlinter` | 退出 0；无新增 broken |
| E3-AC-07 | facade 无重复实现 | `rg -n "^(async )?def \|^class " backend/src/futures_trading/trading/application/strategy_service.py backend/src/futures_trading/trading/application/protective_order_service.py backend/src/futures_trading/trading/application/strategy_live_runtime.py` | facade 收口批次后输出为空（仅 import/`__all__`） |
| E3-AC-08 | 测试 patch 迁移 | `rg -n "monkeypatch.setattr\((strategy_service\|protective_order_service\|strategy_live_runtime), \"database\"" backend/tests` | 迁移后为 0；私有 helper patch 指向实际模块 |
| E3-AC-09 | 账号/时区不新增 | `rg -n "hours=8\|utcnow\|astimezone" backend/src`；多账号定向测试 | 不新增；账号隔离测试全过 |
| E3-AC-10 | 目标模块命名 | 检查本批新文件名前缀 | 均在 `strategy_*` / `protective_*` 前缀内 |
| E3-AC-11 | 质量 Ratchet | `bash scripts/quality/ratchet.sh check`（批次门禁） | 退出 0；指标不高于 baseline |
| E3-AC-12 | baseline 收紧 | `python3 scripts/quality/file_size.py baseline --scope backend --update --reason "G-01-E3 <批次>"` | 只收紧不放大；frozen 条目随拆分减少 |
| E3-AC-13 | 无兼容旁路 | `rg -n "try:.*import\|ImportError" <facade>` | 为空 |
| E3-AC-14 | 每批独立可交接 | 本文件 §6 矩阵逐项核对 | 文件清单/依赖/测试集/停止条件齐全 |
| E3-AC-15 | E3 完成（结构） | 三个原文件均为 facade；新模块单文件 ≤600；无新业务定义留在旧文件 | reviewer 判定 + 文件清单 |
| E3-AC-16 | E3 完成（体量） | 三个原文件行数 | `strategy_live_runtime.py`/`strategy_service.py` 退出 >3000 frozen；`protective_order_service.py` <1500（目标，非硬门禁） |

## 9. 停止条件（任一触发即停批）

1. 需要改 DB schema/migration、订单/保护单/策略实例状态机、HTTP API/OpenAPI、Redis 键/TTL/payload。
2. 需要 application import `processes`/`router`，或出现新的运行时循环依赖。
3. 需要修改 `IrRuntime`/`LiveIntentBook`/`CodeLiveRuntime` 的字段语义或 `super()` 调用链才能拆。
4. 新增文件 >600（warn 且无法继续拆）或 >800（fail）。
5. 原文件本批净减 <300 行且仍 >3000（切分不内聚）。
6. 单批新增模块 >4 个，或测试 patch 迁移 >15 个文件。
7. 出现行为差异（日志/错误分类/重试节奏/事务边界），且不能在不改断言的情况下修复。
8. mixin 原型 mypy 1 轮内无法解决，或必须用 `self: Any` 才能过。
9. 两轮修复后 R1a/R1b/R0f 仍失败。
10. 发现设计前提错误（例如函数实际有 I/O、依赖原模块全局状态）→ 回 architect 重设计。

## 10. 非目标

- 不做一次性目录重构（`trading/` → 顶层 `strategy`/`risk_protection`）；G-08 才做目录迁移。
- 不改 DB schema/migration、订单/保护单/策略实例状态机、事务边界、账号隔离、时区口径。
- 不合并 `IrLiveRuntime` 与 `CodeLiveRuntime` 的业务语义（两套运行时保持独立）。
- 不重写/优化运行时算法、不统一两套 intent 实现、不删兼容字段。
- 不追求一次把原文件降到 ≤600；允许核心类作为过渡 >600（warn），但不得 >800（fail）。
- 不把业务代码挪到 `tests/` 或注释掉规避体量。
- 不顺手修无关 bug、格式、日志文案；发现问题登记 backlog。
- 不新增进程、HTTP 服务、消息中间件、CQRS/event sourcing。

## 11. 风险与待确认

### 11.1 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| mixin 拆分改变 MRO/`super()` 语义 | 运行时行为漂移（P0） | 含 `super()` 方法留 core；A3 先做单 mixin 原型；不改写基类调用 |
| facade re-export 被当成“新旧并行” | reviewer 误判/门禁失败 | E3-INV-04 明确规则；`rg` 命令判定；facade 只 import + `__all__` |
| `database` patch 迁移遗漏 | 测试红/隐式连真实 DB | 每批列 patch 清单；E3-AC-08 检查 |
| 测试文件 frozen 净增 | `file_size` 失败 | 迁移只删不增；新增测试放新文件（≤800） |
| 运行时类型迁移波及 8+ 应用模块 | 单批膨胀 | A1 只迁类型并机械改 import；>8 模块外溢则拆批 |
| 拆分后事务边界被无意拆开 | 保护单/策略落库不一致（P0） | 只搬函数体，不合并/拆事务；现有回滚测试不改 |
| baseline 更新滞后 | 门禁误红 | 每批收口 `file_size.py baseline --update`；只收紧 |
| 15 批成本高 | 周期长 | 批次可独立开会话；B/C/A 可并行由不同会话执行（不同原文件），但同文件必须串行 |

### 11.2 待确认（交主 agent/用户裁决）

1. **落点方案**：采用方案 B（扁平 + 目标前缀，推荐），还是方案 A（现在建
   `application/strategy/`、`application/risk_protection/` 子包）？
2. **执行顺序**：是否接受推荐 `B → C → A`？还是按用户列出的 A → B → C？
3. **原文件最终形态**：是否接受三个原文件最终为 facade（≈100 行）+ 新模块 ≤600？
   还是要求原文件也 ≤600 且不允许核心类过渡 >600？
4. **mixin 方案**：A3 若 mypy 受阻，是否允许改用“模块级函数 + runtime 参数”而非组合？
   （两者都不改行为，但 diff 面不同。）
5. **测试修改边界**：确认允许修改测试文件的 patch/import 目标（不改断言语义）；
   `test_strategy_live_runtime.py` frozen 时新增用例放新文件。
6. **批次合并**：15 批是否接受？是否允许把同文件相邻小批合并（如 B1+B2），
   以减少 commit 数？合并后单批新增模块 >4 个则不建议。
7. **A 阶段是否本轮执行**：A 的 mixin 批次风险最高，是否先只批准 B/C，A 另行审批？
8. **baseline 收紧时机**：每批收口立即 `--update`，还是 E3 全部完成后一次收紧？

## 12. 证据落盘约定

- 每批证据目录：`backend/data/acceptance/202612/g01e3-<批次>/`（gitignored），或 `/tmp/g01e3-<批次>/`。
- 必存：测试命令与退出码、关键日志行、`file_size` 前后行数、`lint-imports` 输出、
  `ratchet.sh check` 输出、reviewer 结论。
- 不存凭据/密钥；不 `cat` `.env`；只引用变量名。
- 回报只写结论/证据路径/风险/待确认，不贴长日志。

## 附录 A 子包化路径映射（方案 A）

若用户选择子包化，路径替换如下，文件内容/批次不变：

| 方案 B（本设计默认） | 方案 A（子包） |
|---|---|
| `application/strategy_live_runtime_types.py` | `application/strategy/live_runtime_types.py` |
| `application/strategy_live_runtime_helpers.py` | `application/strategy/live_runtime_helpers.py` |
| `application/strategy_live_runtime_spec.py` | `application/strategy/live_runtime_spec.py` |
| `application/strategy_live_runtime_roll.py` | `application/strategy/live_roll.py` |
| `application/strategy_live_intent_*.py` | `application/strategy/live_intent_*.py` |
| `application/strategy_live_ir_*.py` | `application/strategy/live_ir_*.py` |
| `application/strategy_live_code_*.py` | `application/strategy/live_code_*.py` |
| `application/strategy_contract_*.py` / `strategy_catalog.py` / `strategy_version_service.py` / `strategy_instance_*.py` / `strategy_runtime_observation.py` / `strategy_state_*.py` / `strategy_dto.py` | `application/strategy/contract_*.py` / `catalog.py` / `version.py` / `instance_*.py` / `observation.py` / `state_*.py` / `dto.py` |
| `application/protective_*.py` | `application/risk_protection/*.py` |
| 三个原 facade 文件 | 位置不变，`from .strategy...`/`.risk_protection...` re-export |

## 附录 B 行数预算与 baseline 收口

| 原文件 | 当前 | 目标（E3 完成） | baseline 状态 |
|---|---|---|---|
| `strategy_live_runtime.py` | 5,991 | facade ≈100（+ 各新模块 ≤600） | frozen → 退出 |
| `strategy_service.py` | 4,182 | facade ≈100（+ 各新模块 ≤600） | frozen → 退出 |
| `protective_order_service.py` | 2,906 | facade ≈100（+ 各新模块 ≤600） | warn → 退出 warn |

> 行数收益按“原文件净减 + 新模块总行数”核对；不允许新模块靠复制原文件整段制造
> “看起来变小”。E2 的教训：以结构条件为主、行数为辅；本设计以 E3-AC-15/16 双条件收口。
