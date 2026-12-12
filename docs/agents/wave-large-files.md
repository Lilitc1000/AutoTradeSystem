# Wave LF · 四个大文件拆分设计（行为不变）

> 设计页。只做设计，不含实现。经主 agent / 用户确认后按 §7 矩阵逐批派发；
> 每批可独立开会话执行（矩阵即跨会话交接物）。
> 基线依据：`docs/agents/quality-baseline.md` §3.23/§3.28/§3.30、`backend/.module-boundaries.toml`、
> `backend/.importlinter`、`docs/agents/wave-noqa-cleanup.md` §14。

## 0. 背景与目标

把 4 个处于 `file_size` warn 区（1500–2999）的大文件拆到单文件 <1500、退出预警清单，
**行为不变、可分批、每批可独立回滚**，且不破坏 DDD 域边界、import-linter、ratchet 与
WQ-SLF/WQ-TYPE-C 已收口的成果。

| 文件 | 当前行数 | 性质 | 目标 |
|---|---:|---|---|
| `strategy/live/strategy_ir_runtime.py` | 2743 | 回测 IR 内存运行时 `IrRuntime`（无 IO） | 主文件 <600，新文件各 <600 |
| `strategy/live/strategy_runtime.py` | 2267 | CODE 回测内核 `StrategyRuntime`（无 IO） | 主文件 <600，新文件各 <600 |
| `execution/manual_close_runner.py` | 2234 | 人工平仓执行器 `ManualCloseRunner`（async + DB） | 主文件 <400，新文件各 <600 |
| `roll/executor.py` | 2047 | 实盘换月执行器 `RollExecutor`（async + DB） | 主文件 <400，新文件各 <600 |

## 1. 已核实事实（设计输入）

1. **file_size 硬规则**（`scripts/quality/file_size.py`）：`backend/src` 新增文件 **600 warn / 800 fail**；
   被改文件净增 ≤ +100；当前 <3000 改动后不得 ≥3000。**拆出的每个新文件必须 <800，目标 <600**，
   否则新文件自身成为 fail/warn。
2. **mixin 拆分已是项目先例**：`strategy_live_ir_core.py` 的 `IrLiveRuntime` 由
   `IrGateMixin/IrSnapshotMixin/IrExecutionMixin/IrFillsMixin/IrOrdersMixin + IrRuntime` 组合，
   且每个 mixin 配 `_XxxBase` 类级声明依赖属性、跨 mixin 方法以 `Callable[..., ...]` 声明。
   `IndicatorCacheMixin` 也是类级属性声明。**本设计沿用该形态，不引入新范式**。
3. **含 `super()` 的方法不能抽 mixin**：`IrLiveRuntime` 明确把含 `super()` 的方法留在 core 保 MRO
   逐字不变。本设计对四文件的 mixin 抽离同规则。
4. `IrRuntime`/`StrategyRuntime`/`ManualCloseRunner` 内**没有任何 `super()` 调用**
   （仅两个异常类的 `super().__init__`），四文件可按方法簇自由抽 mixin，但 mixin **禁止定义
   `__init__/__new__/__init_subclass__`**。
5. **跨模块私有依赖**：`strategy_ir_runtime` 的 `_bar_close_ts/_intent_key/_RuleState/_Position/
   _IndicatorSeries` 已被同包 live 模块与测试 `import`；拆分必须把这些符号迁到显式落点并
   更新全部 import，**不得在新旧模块双份定义/再导出**。
6. **域登记硬约束**：`module_boundaries.py` 对未映射 application 文件直接非 0；每个新文件必须
   加入 `.module-boundaries.toml` 对应 `[domains.<域>].files` 恰好一次。`domain_registry.py`
   校验包根 `[public]` 路径存在且属于该域。
7. **外部 import 契约**（不能被拆分打断）：
   - `processes/strategy_core.py` → `strategy_runtime.HISTORY_LIMIT`；
   - `backtest_service.py`/`scan.py` → `strategy_runtime.StrategyRuntime`、`ROLL_ORDER_ID_PREFIXES`；
   - `processes/trade_gateway.py` → `execution.manual_close_runner.ManualCloseRunner`；
   - `execution/__init__.py` lazy 表 → `.manual_close_runner.{ManualCloseRunner,RealtimePosition}`；
   - `roll/__init__.py` → `.executor` 的 20+ 常量/函数/类；`roll/service.py` 函数内延迟
     `from .executor import retry_plan/manual_resolve_plan/cancel_plan`；
   - 测试直接 import：`_PendingSignal/_wilder_atr14`（runtime）、`_IndicatorSeries`（ir_runtime）、
     `order_signal_id` 与 `RISK_*`（roll.executor）、`RealtimePosition`（manual_close）。
8. **测试分层**（`docs/agents/test.md`）：T0 单文件、T1a 受影响子集（`r1a/r1b/r1c`）、
   T2 全量 `r0f`（批次门禁一次）。交易/风控/对账/换月路径**必须 T2**。

## 2. 不变量（拆分必须始终成立）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-LF-01 | 行为等价：同一输入下事件序列、成交/订单、审计/风险事件、导出的 state/payload 逐字一致 | 既有测试断言不变；T1/T2 0 failed |
| INV-LF-02 | 四类公开契约不变：构造签名、公开方法名/返回类型、模块级公开常量与函数 | import 冒烟 + `__all__`/lazy 表检查 |
| INV-LF-03 | 状态机顺序不变：IR phase（roll<execution<protection<signal<persist）、manual close 任务/leg/attempt 三层、roll 撤旧→平旧→开新→重建保护→迁移 ownership | 相关测试 + reviewer 对照 diff |
| INV-LF-04 | fail-closed 语义不变：异常抛出点、错误码、风险规则、拒绝分支逐字保留（含 `LookaheadViolation`、`RollOrderBlocked`、`CompletionRequiresRealtimePosition`） | 定向负向用例 |
| INV-LF-05 | 事务边界不变：每个方法内 `async with database.session()` 的开合位置、提交时机不变 | diff 只移动定义不改方法体 |
| INV-LF-06 | 账号隔离不变：所有 DB 查询/写入的 `account_id` 条件不变 | `grep account_id` + T2 |
| INV-LF-07 | 无新增运行时环：依赖单向 `types → helpers → mixins → runtime`；mixin 之间不运行时互相 import，跨 mixin 依赖用 `_XxxBase` 声明 | `module_boundaries.py check`（新增环即失败） |
| INV-LF-08 | 不新增 `# type: ignore`、不新增目录级 ruff 忽略；mypy 0 | `mypy src` + `ruff check` |
| INV-LF-09 | 每个新文件 <800 行（目标 <600）；主文件最终 <1500 | `file_size.py check` |
| INV-LF-10 | 不新增兼容 shim / 旧路径 re-export；被移动符号的所有调用方 import 迁到权威落点 | reviewer 对照 grep |
| INV-LF-11 | 每批只改本批文件；批次之间不夹带无关改动，可单独 `git revert` | 每批 diff 范围审查 |

## 3. 影响面与改动顺序

- **域**：全部在 `strategy` / `execution` / `roll` 三个 application 域内；无跨域新边、无 data migration、
  无 API/router 变更。
- **文件**：4 个主文件 + 约 25 个新 mixin/types/helpers 文件 + 相关 import 调用方（同域 live 模块、
  `execution/__init__.py`、`roll/__init__.py`、`roll/service.py`、测试 import）。
- **配置**：`backend/.module-boundaries.toml` 的 `[domains.strategy|execution|roll].files` 增加新文件。
  `.importlinter` **无需改动**（无新跨域边、无层序变化）。
- **改动顺序**：先抽 `types/helpers`（零行为），再按方法簇抽 mixin，最后主类只留 `__init__` + 属性 +
  组合声明。**每个 wave 内部先完成 types/helpers 批，后续 mixin 批依赖它。**

## 4. 失败路径与停止条件（fail-closed 优先）

| 失败点 | 行为 |
|---|---|
| 拆分后 import 失败 / 循环依赖 | 整批 `git revert`；回到设计调整落位，**禁止用函数内延迟 import 掩盖长期环**（仅真实延迟依赖可保留并补原因） |
| mypy / ruff / import-linter / module-boundaries 非 0 | 修到 0 或回滚；**禁止加 ignore、例外、排除目录** |
| file_size 新文件 ≥800 | 该批判失败，重新切块；**禁止放宽阈值或写入 frozen** |
| T1/T2 出现 failed/error | 先判行为差异；行为差异回滚该批，**不得改断言掩盖**；仅“断言依赖私有符号位置”可改 import，需 reviewer 二审 |
| 发现某方法必须 `super()` 或依赖 `__init__` 顺序 | 该方法不抽 mixin，留主类（同 `IrLiveRuntime` core 先例） |
| 单批 diff 超预期（新文件 >600 或主文件意外变大） | 停止并回到设计重新切分，不硬推 |

每批硬约束流程（沿用项目 wave 形态）：**实现前 1 页设计 → 只改本批范围 → 受影响测试 T0/T1a +
回归一次 → reviewer 只审本批 diff → 最多 2 轮修复**。

## 5. 四文件拆分设计（职责 / 可拆边界 / 不可拆）

### 5.1 `strategy_ir_runtime.py`（2743）

**职责**：IR v1 回测内存运行时；事件时钟、闭合 bar/as-of、三值逻辑、ownership、next_open 单根执行窗口、
无未来函数。不访问 DB/Redis/网络。

**可拆边界（按方法簇）**

| 簇 | 成员（行号） | 行数≈ | 落点 |
|---|---|---:|---|
| 类型/常量 | `LookaheadViolation, IrEvent, IrOwnership, IrIntent, IrProtection, _RuleState, _Position, ConditionResult, _IndicatorSeries`（73–268） | 230 | `strategy_ir_types.py` |
| 纯函数 helper | `_comparable_ts/_bar_close_ts/_as_int/_fingerprint/_intent_key/_compare/_indicator_refs`（2611–2743）+ 常量 `TRUE/FALSE/UNKNOWN/PHASE_*/STALE_GAP_MULTIPLIER/MAX_LOOKAHEAD_VIOLATIONS` | 140 | `strategy_ir_helpers.py` |
| 换月执行 | `_apply_pending_rolls/_execute_roll/_apply_roll_open/_apply_roll_close/_release_roll_ownership/_roll_position_cap`（627–642、1036–1063、1163–1223） | 330 | `strategy_ir_roll.py`（mixin） |
| 成交/apply | `_execute_intent/_fill_open/_apply_open/_fill_close/_apply_close/_trade_row/_execution_price`（888–1107、1224–1265） | 340 | `strategy_ir_fills.py`（mixin） |
| 成本/保证金 | `_commission/cost_report/_update_margin_peak/_occupied_margin/_margin_available/_trading_date/_close_bucket`（1266–1345、1346–1381、1291–1325） | 150 | `strategy_ir_cost.py`（mixin） |
| 保护单 | `_register_protections/_check_protections/_release_rule_pending_for_manual_close`（1382–1551） | 180 | `strategy_ir_protection.py`（mixin） |
| 条件评估 | `evaluate_condition/_eval_node/_operand/_bar_field/_latest_bar/_stale/_position_value/_record_lookahead`（1723–2002） | 290 | `strategy_ir_eval.py`（mixin） |
| 动作执行 | `_execute_actions/_execute_trade_action/_cooldown_blocked/_open_quantity/_stop_distance/_take_profit_distance/_default_stop_distance/_atr_value/_create_intent/_next_execution_open/_supersede_rule_intent/_cancel_pending_open/_cancel`（2003–2463） | 470 | `strategy_ir_actions.py`（mixin） |
| 信号/状态机/事件 | `_drop_pending/on_signal_bar/_run_state_machine/_update_data_gap/_emit`（1552–1558、1559–1722、2470–2546） | 270 | `strategy_ir_signal.py`（mixin） |
| 初始化配置 | `_state_key/_new_state/_resolve_params/_collect_indicator_specs/_series_key`（2547–2610） | 70 | `strategy_ir_config.py`（mixin） |
| 主类 | `IrRuntime`：`__init__` + 只读属性 + `finalize` + 组合声明（269–456、2464–2469） | <600 | 原文件 |

**不能拆 / 特殊约束**
- `__init__` 必须留在主类（唯一初始化点），且 mixin 不得定义 `__init__`。
- `_execute_roll` 内对 `_fill_close/_apply_close/_release...` 的调用顺序、`_emit` 的 phase 顺序不可重排。
- `_IndicatorSeries` 有状态演进（`append` 原地写），随类型模块迁移，但**不得复制**。
- `IrLiveRuntime` 的 MRO 依赖 `IrRuntime` 作为最后一个基类；`IrRuntime` 改为继承内部 mixin 后，
  `IrLiveRuntime` 自有方法与自有 mixin 仍排在 `IrRuntime` 之前，语义不变。

### 5.2 `strategy_runtime.py`（2267）

**职责**：CODE 回测内核；加载用户代码、维护多周期历史、SDK `CodeContext` 调用、SignalPipeline、
回测成交/换月重放与恢复。无 IO。

**可拆边界**

| 簇 | 成员（行号） | 行数≈ | 落点 |
|---|---|---:|---|
| 类型/常量 | `RollPositionResult, _PendingSignal, _LocalProtection, StrategyRuntimeError`（134–148、233–291、332–347）+ 模块常量（76–130） | 260 | `strategy_runtime_types.py` |
| 纯函数 helper | `_is_close_intent/_positive_decimal/_aligned_contract/_wilder_atr14/_comparable_ts/_same_bar_values/_optional_datetime/_pending_from_payload/_minutes/_interval_name`（150–369） | 150 | `strategy_runtime_helpers.py` |
| 换月 | `_update_roll_verdict/roll_position/_sync_instrument/_has_open_contract/_apply_roll_state`（682–941） | 260 | `strategy_runtime_roll.py`（mixin） |
| bar 观测/去重 | `_cached_same_ts/_is_duplicate_final/_observe_missing_final/_observe_provisional_final/_observe_final_conflict`（1032–1153） | 120 | `strategy_runtime_observe.py`（mixin） |
| PENDING | `load_pending/drain_pending_ops/_order_contract/_is_tradable_moment/_park_signal/_gap_thresholds/_net_intent/_execute_pending/_pending_expired/_expire_pending/_execute_pending_signal/_gap_decision/_stop_valid/_discard_pending`（1312–1858） | 560 | `strategy_runtime_pending.py`（mixin） |
| 信号/动作 | `_call_strategy/_signals_from_actions/_cancel_pending_action`（1154–1311） | 120 | `strategy_runtime_signal.py`（mixin） |
| 成交/保护单 | `_remember_trade_id/_apply_fills/_protect_from_fill/_process_protections/_close_from_protection`（1995–2153） | 160 | `strategy_runtime_fills.py`（mixin） |
| ATR/context/bar | `_atr/_context/_start_bar/_last_bar/_append/_normalize_contract/_symbol_of`（1859–1994） | 135 | `strategy_runtime_bars.py`（mixin） |
| 回测视图 | `_BacktestCodeRuntimeView`（2154–2267） | 114 | `strategy_runtime_view.py` |
| 主类 | `StrategyRuntime`：`__init__` + 生命周期/查询入口 + 组合声明（370–615、942–1031） | <600 | 原文件 |

**不能拆 / 特殊约束**
- `HISTORY_LIMIT`、`ROLL_ORDER_ID_PREFIXES` 必须继续可从 `strategy_runtime` import（`processes`/
  `backtest_service`/`scan` 契约）。权威定义放 `strategy_runtime_types.py`，主模块显式 import。
- `_PendingSignal`/`_wilder_atr14` 被测试 import；迁到 types/helpers 后同批更新测试 import。
- `load_pending` 在 `__init__` 末尾被调用，方法可在 mixin；但 mixin 不得定义 `__init__`。
- `roll_position` 是回测换月关键路径，批次门禁必须 T2（R0f）。

### 5.3 `manual_close_runner.py`（2234）

**职责**：F-10 人工平仓任务执行器；任务租约/三层状态机/attempt 幂等/实时持仓裁剪/retry/审计/风险/
ownership 释放/保护单取消。async + DB。

**可拆边界**

| 簇 | 成员（行号） | 行数≈ | 落点 |
|---|---|---:|---|
| 类型/常量/helper | `CompletionRequiresRealtimePosition, RealtimePosition`（168–214）+ 常量（97–165）+ `_fmt/_dec/_position_direction/_sum_realtime_position/_backoff` | 210 | `manual_close_runner_types.py` |
| 主循环/租约/任务状态机 | `run_once/_escalate_deadline/_claim/_renew_lease/_advance/_load/_load_legs/_load_legs_with/_current_leg/_account_active/_session_for/_query_position/_safe_position/_fresh_tick/_note_snapshot_checked`（250–637） | 390 | `manual_close_claim.py`（mixin；`run_once` 留主类） |
| 成交刷新/完成判定 | `_orders_for_signals/_signal_orders/_inflight_ids/_refresh_fills/_maybe_complete`（638–793） | 160 | `manual_close_fills.py`（mixin） |
| 计划生成 | `_build_plans/_plan/_trim_leg`（794–989） | 200 | `manual_close_plan.py`（mixin） |
| attempt 解析/提交 | `_unresolved_attempt/_attempt_orders/_cancel_source/_resolve_attempt/_handle_outcome/_mark_attempt_resolved/_submit_attempt/_order_by_key/_wait_ledger`（990–1590） | 600 | 拆两块：`manual_close_attempt_read.py`（查询/解析/取消来源）与 `manual_close_attempt_submit.py`（提交/等待/落库） |
| overlap/重试 | `_overlap/_defer_by_pk/_defer`（1591–1844） | 260 | `manual_close_retry.py`（mixin） |
| 完成收尾 | `_finish/_release_ownership_in_session/_cancel_protectives_in_session/_pending_open_order_ids`（1845–2204） | 360 | `manual_close_finish.py`（mixin） |
| 限频/审计/风控 | `_throttled/_audit/_persist_risk`（2205–2234） | 30 | `manual_close_events.py`（mixin） |
| 主类 | `ManualCloseRunner.__init__ + run_once + 属性 + 组合声明`（221–279、2205 前少量） | <400 | 原文件 |

**不能拆 / 特殊约束**
- `run_once` 是公开入口与异常兜底伞，留主类；其 `except` 分支与 `_escalate_deadline/_defer_by_pk`
  调用顺序不可变。
- `_finish` 内 ownership 释放与保护单取消必须在**同一事务**内；抽 mixin 只移动定义，事务体逐字保留。
- attempt 幂等键、`ATTEMPT_UNRESOLVED_STATUSES`、`claim_order_idempotency` 语义不可变。
- `RealtimePosition` 是 `__all__` 与 lazy 表公开名；落 types 后更新 lazy 表指向权威模块。

### 5.4 `roll/executor.py`（2047）

**职责**：实盘换月执行器；消费已落库计划/腿，驱动 `roll_plans` 状态机，撤旧保护→平旧→开新→
重建保护→迁移 ownership；有限重试/人工转交；账号隔离。

**可拆边界**

| 簇 | 成员（行号） | 行数≈ | 落点 |
|---|---|---:|---|
| 类型/常量/时间 helper | `RollOrderBlocked, RollAccountState, RollExecutionDeps, RollExecutionReport`（126–179）+ 常量（82–124）+ `_naive_local/_as_local/_symbol_of/_symbol_is_shfe_like/_tick_size/_next_exec_bar/_is_trading_day_safe/_trading_day_ok/_next_trading_day_safe/_default_in_window`（180–302） | 250 | `executor_types.py` |
| 数据访问 helper | `_active_plan_ids/_load_plan/_load_legs/_find_order_by_command/_result_from_order/_load_orders_by_signal/_fallback_account_state/_order_id_of/_remaining_close_qty/_snapshot_direction_qty/_close_direction/_group_filled`（1662–1841） | 200 | `executor_repository.py` |
| 状态机：等待/保护单 | `_handle_waiting/_handle_protective`（373–578） | 210 | `executor_waiting.py`（mixin） |
| 状态机：平旧 | `_begin_execution/_handle_close`（484–695） | 220 | `executor_close.py`（mixin） |
| 状态机：开新 | `_handle_open`（696–833） | 140 | `executor_open.py`（mixin） |
| 状态机：重建/完成 | `_handle_rebuild/_handle_finish`（834–1014） | 190 | `executor_rebuild.py`（mixin） |
| 下单/成交同步 | `_order_command/_submit/_remember_leg_order/_sync_plan_filled/_group_fill_avg/_leg_weighted_avg/_price_validator/_strategy_instance/_reconcile_legs/_leg_order_active/_close_slices`（1257–1505、1794–1841） | 350 | `executor_orders.py`（mixin） |
| ownership/失败迁移 | `_migrate_ownership/_failed_attempt/_restore_old_protectives/_overfill/_mark_manual/_risk_if_absent/_restore_ownership/_mark_cancelled`（1015–1256） | 240 | `executor_ownership.py`（mixin） |
| 持久化/事件 | `_account_state/_snapshot/_rolling_ownership/_protective_rows/_update_plan/_update_leg/_finish_leg/_finish_leg_by_id/_set_status/_defer/_audit/_risk/_in_window`（1506–1661） | 160 | `executor_persist.py`（mixin） |
| 公开入口 | `run_once/_require_plan/retry_plan/manual_resolve_plan/cancel_plan`（1842–2047） | 210 | `executor_admin.py`（模块函数；`run_once`/`_require_plan` 留主模块或 admin） |
| 主类 | `RollExecutor.__init__ + _advance + 组合声明`（303–372） | <400 | 原文件 |

**不能拆 / 特殊约束**
- 换月顺序硬约束（撤旧→平旧→开新→重建→迁移）不可重排；`_advance` 的 8 次循环与异常捕获留主类。
- `_submit` 是唯一下单出口（注入 `deps.submit`）；`signal_id` 由 `order_signal_id` 派生，长度约束
  ≤32 不可变。
- `roll/service.py` 的三处 `from .executor import ...` 延迟导入与 `roll/__init__.py` 的 20+ 导出
  必须同批更新到新落点。
- `tests/processes/test_trade_gateway_roll.py` monkeypatch `executor.RollExecutor._snapshot`：
  `_snapshot` 抽入 mixin 后仍是 `RollExecutor` 的继承属性，monkeypatch 继续生效（MRO）。

## 6. 接口与模块落位

### 6.1 落点原则

- 新文件与主文件**同域同目录**（`strategy/live/`、`execution/`、`roll/`），不新建子包、不改目录，
  避免新包根/域登记复杂化。
- 依赖方向单向：`*_types.py` ← `*_helpers.py` ← `*_mixin.py` ← 主模块。mixin 之间**不运行时互相
  import**；跨 mixin 的 `self` 方法用 `_XxxBase` 的 `Callable[..., ...]` 或方法签名声明。
- 跨 mixin 需要的类型仅在 `TYPE_CHECKING` 下 import（与 `strategy_live_ir_execution.py` 先例一致）。
- **禁止**：旧模块保留被移走符号的重复定义/再导出；用兼容 shim 绕过调用方更新。

### 6.2 包根 public API

- `strategy/__init__.py`：不变（只 re-export 稳定 facade，不含 IrRuntime/StrategyRuntime）。
- `execution/__init__.py`：`ManualCloseRunner/RealtimePosition` 的 `_LAZY_IMPORTS` 目标改为权威模块
  （`RealtimePosition` → `.manual_close_runner_types`，`ManualCloseRunner` → `.manual_close_runner`）；
  `__all__` 不变。
- `roll/__init__.py`：`from .executor import (...)` 拆成从 `executor_types/executor_admin/executor_*`
  导入，导出名与 `__all__` 不变；`LiveRollExecutor = executor.RollExecutor` 不变。

### 6.3 配置变更

- `backend/.module-boundaries.toml`：把每个新文件加入对应 `[domains.strategy]` / `[domains.execution]` /
  `[domains.roll].files`（示例见 §6.4）。**`.importlinter` 不改**（无新跨域边/层序变化）。
- `file_size` baseline：每 wave 收口执行一次 `python3 scripts/quality/file_size.py baseline --scope backend
  --update --reason "Wave LF<N> 拆分 <文件>"`，让主文件退出/收紧预警；新文件 <600 不进 warn。

### 6.4 新增文件登记清单（完整）

```toml
# [domains.strategy].files 追加（strategy/live/）
"trading/application/strategy/live/strategy_ir_types.py",
"trading/application/strategy/live/strategy_ir_helpers.py",
"trading/application/strategy/live/strategy_ir_roll.py",
"trading/application/strategy/live/strategy_ir_fills.py",
"trading/application/strategy/live/strategy_ir_cost.py",
"trading/application/strategy/live/strategy_ir_protection.py",
"trading/application/strategy/live/strategy_ir_eval.py",
"trading/application/strategy/live/strategy_ir_actions.py",
"trading/application/strategy/live/strategy_ir_signal.py",
"trading/application/strategy/live/strategy_ir_config.py",
"trading/application/strategy/live/strategy_runtime_types.py",
"trading/application/strategy/live/strategy_runtime_helpers.py",
"trading/application/strategy/live/strategy_runtime_roll.py",
"trading/application/strategy/live/strategy_runtime_observe.py",
"trading/application/strategy/live/strategy_runtime_pending.py",
"trading/application/strategy/live/strategy_runtime_signal.py",
"trading/application/strategy/live/strategy_runtime_fills.py",
"trading/application/strategy/live/strategy_runtime_bars.py",
"trading/application/strategy/live/strategy_runtime_view.py",

# [domains.execution].files 追加（execution/）
"trading/application/execution/manual_close_runner_types.py",
"trading/application/execution/manual_close_claim.py",
"trading/application/execution/manual_close_fills.py",
"trading/application/execution/manual_close_plan.py",
"trading/application/execution/manual_close_attempt_read.py",
"trading/application/execution/manual_close_attempt_submit.py",
"trading/application/execution/manual_close_retry.py",
"trading/application/execution/manual_close_finish.py",
"trading/application/execution/manual_close_events.py",

# [domains.roll].files 追加（roll/）
"trading/application/roll/executor_types.py",
"trading/application/roll/executor_repository.py",
"trading/application/roll/executor_waiting.py",
"trading/application/roll/executor_close.py",
"trading/application/roll/executor_open.py",
"trading/application/roll/executor_rebuild.py",
"trading/application/roll/executor_orders.py",
"trading/application/roll/executor_ownership.py",
"trading/application/roll/executor_persist.py",
"trading/application/roll/executor_admin.py",
```

> 实现角色可在不改变“同目录、单向依赖、<600 行”前提下微调文件名，但必须同批更新本清单与 toml。

## 7. 批次矩阵

| 批 | 范围 | 主文件目标 | 依赖 | 风险 | T1 | T2 | 停止/回滚条件 |
|---|---|---|---:|---|---|---|---|
| **LF1-A** | `strategy_ir_runtime` 抽 types + helpers | 2743→~2450 | 无 | 低 | `r1a` + 定向 pytest | 批次收口 R0f | mypy/环/import 失败即回滚 |
| **LF1-B** | `+ roll`、`fills` mixin | →~1750 | LF1-A | 中（换月/成交） | `r1a` + `test_strategy_ir_roll/cost/backtest` | **R1 + R0f** | 事件/成交顺序差异即回滚 |
| **LF1-C** | `+ eval`、`actions` mixin | →~1000 | LF1-B | 中（条件/动作） | `r1a` + `test_strategy_ir_runtime/scan_ir` | 批次收口 R0f | 条件三值逻辑差异即回滚 |
| **LF1-D** | `+ protection`、`signal`、`config` mixin | <600 | LF1-C | 中（保护单/状态机） | `r1a` + `test_strategy_ir_runtime/live_runtime` | **R1 + R0f** | 保护单/phase 顺序差异即回滚 |
| **LF2-A** | `strategy_runtime` 抽 types + helpers + view | 2267→~1750 | 无 | 低 | `r1a` + `test_strategy_runtime/state/pending` | 批次收口 R0f | 同上 |
| **LF2-B** | `+ pending`、`roll` mixin | →~900 | LF2-A | 中（PENDING/换月） | `r1a` + `test_strategy_runtime_pending/roll_state/backtest_service` | **R1 + R0f** | PENDING 幂等/换月差异即回滚 |
| **LF2-C** | `+ observe`、`signal`、`fills`、`bars` mixin | <600 | LF2-B | 中（成交/保护） | `r1a` + `test_strategy_backtest/draining` | 批次收口 R0f | 同上 |
| **LF3-A** | `manual_close_runner` 抽 types + claim + fills | 2234→~1550 | 无 | 中（租约/DB） | `r1b` + `test_manual_close_runner` | **R1b + R0f** | 租约/事务差异即回滚 |
| **LF3-B** | `+ plan`、attempt 两块 | →~900 | LF3-A | 高（attempt 幂等） | `r1b` + `test_manual_close_runner/service` | **R1b + R0f** | 幂等键/审计差异即回滚 |
| **LF3-C** | `+ retry`、`finish`、`events` | <400 | LF3-B | 高（ownership/收尾） | `r1b` + `test_manual_close_runner` + `test_trade_gateway` | **R1b + R0f** | ownership 释放/取消差异即回滚 |
| **LF4-A** | `roll/executor` 抽 types + repository | 2047→~1550 | 无 | 低/中 | `r1a` + `test_roll_executor/ownership` | 批次收口 R0f | import/行为差异即回滚 |
| **LF4-B** | `+ waiting/close/open/rebuild/ownership/persist` handler mixin | →~700 | LF4-A | 高（换月顺序） | `r1a` + `test_roll_executor/protective` + `r1b test_trade_gateway_roll` | **R1 + R0f** | 换月顺序/成交差异即回滚 |
| **LF4-C** | `+ orders`、admin 公开入口 | <400 | LF4-B | 高（下单/幂等/人工入口） | `r1a` + `test_roll_api/service/executor` | **R1 + R0f** | 订单 signal_id/人工入口差异即回滚 |

> 每批收口：`bash scripts/quality/ratchet.sh backend`（含 file_size/metrics/noqa/typeignore/
> domain-registry/module-boundaries/import-linter/vulture）+ `file_size baseline --update`（仅本 wave 收口）。

## 8. 前两批可执行方案（LF1-A / LF1-B）

### 8.1 LF1-A：`strategy_ir_runtime` 抽 types + helpers

**目标**：把 230 行类型/常量与 140 行纯函数移出，主文件降到 ~2450；**零行为**。

**步骤**
1. 新建 `strategy_ir_types.py`：搬 `LookaheadViolation, IrEvent, IrOwnership, IrIntent, IrProtection,
   _RuleState, _Position, ConditionResult, _IndicatorSeries` 及 `TRUE/FALSE/UNKNOWN/PHASE_*` 常量。
   `_IndicatorSeries` 依赖 `timeframe_minutes`，import 同源。
2. 新建 `strategy_ir_helpers.py`：搬 `_comparable_ts/_bar_close_ts/_as_int/_fingerprint/_intent_key/
   _compare/_indicator_refs` 与 `STALE_GAP_MULTIPLIER/MAX_LOOKAHEAD_VIOLATIONS`。
3. `strategy_ir_runtime.py` 从两模块 import 并在类中继续使用；**删除原定义**，不保留同名再导出。
4. 更新所有引用方 import：
   - `strategy_live_ir_core.py`：`IrEvent/IrIntent/_RuleState` ← types，`_bar_close_ts` ← helpers，
     `IrRuntime` 仍 ← runtime；
   - `strategy_live_ir_execution.py`：`IrIntent/_IndicatorSeries` ← types，`_bar_close_ts` ← helpers；
   - `strategy_live_ir_snapshot.py`：`IrOwnership/_Position/_RuleState` ← types；
   - `strategy_live_ir_fills.py`、`strategy_live_ir_orders.py`、`strategy_live_ir_gate.py`、
     `strategy_live_runtime_types.py`、`strategy_live_runtime_helpers.py`、`strategy_live_code_core.py`、
     `strategy_live_runtime.py`、`strategy_live_intent_book.py`（`_intent_key` ← helpers）；
   - 测试：`test_strategy_live_ctp_bars.py`（`IrOwnership`）、`test_strategy_live_runtime.py`
     （`_IndicatorSeries`）、`test_strategy_ir_runtime.py`（`IrIntent`）、`test_strategy_runtime_roll_state.py`
     （`IrRuntime` 不变）。
5. `backend/.module-boundaries.toml` `[domains.strategy].files` 加两文件。

**验证（T0/T1a）**
```bash
cd backend && PYTHONPATH=src lint-imports --config .importlinter
python3 scripts/quality/domain_registry.py check
python3 scripts/quality/module_boundaries.py check
backend/.venv/bin/ruff check backend/src/futures_trading/trading/application/strategy/live --no-cache
# 容器内 mypy
pytest -q tests/application/test_strategy_ir_runtime.py tests/application/test_strategy_live_runtime.py \
  tests/application/test_strategy_ir_roll.py tests/application/test_strategy_ir_cost.py \
  tests/application/test_strategy_runtime_roll_state.py
```

**停止条件**：出现运行时环、mypy 非 0、`module_boundaries.py` 新增环 → 回滚本批。

### 8.2 LF1-B：抽 `roll` + `fills` mixin（换月/成交路径，T2）

**目标**：主文件 2450→~1750；`strategy_ir_roll.py`（~330）、`strategy_ir_fills.py`（~340）。

**步骤**
1. 新建 `_IrRollBase`/`IrRollMixin`：类级声明 `_ownership/_positions/_pending_rolls/_roll_events/
   _roll_policy/_position_cap_per_symbol/_exec_bars/_exec_open_ts/_exec_close_ts/_trades/_balance/
   _symbols/_instruments/_cost_model/_commission_total/_slippage_total/_margin_peak/_margin_rejects/
   _protections/_protection_stats/_states/_pending/_seq` 等，以及跨 mixin 方法
   `_emit/_cancel/_drop_pending/_execute_intent/_fill_close/_apply_close/_trade_row/_margin_available`
   的 `Callable`/签名声明；实现 `_apply_pending_rolls/_execute_roll/_apply_roll_open/_apply_roll_close/
   _release_roll_ownership/_roll_position_cap`。
2. 新建 `_IrFillsBase`/`IrFillsMixin`：声明 `_emit/_cancel/_drop_pending/_state_key/_trading_date/
   _commission/_execution_price` 等；实现 `_execute_intent/_fill_open/_apply_open/_fill_close/
   _apply_close/_trade_row/_execution_price`。
3. `IrRuntime` 继承改为 `class IrRuntime(IrRollMixin, IrFillsMixin, ...)`；`__init__`/只读属性/
   `finalize` 留主类。**mixin 不定义 `__init__`、不写 `super()`**。
4. 确认 `IrLiveRuntime` MRO：其自有 core 与自有 mixin 仍排在 `IrRuntime` 之前；`_emit/_create_intent/
   _execute_trade_action` 等 core 方法覆盖链不变。
5. toml 登记两文件。

**验证（含 T2）**
```bash
cd backend && PYTHONPATH=src lint-imports --config .importlinter
python3 scripts/quality/module_boundaries.py check
pytest -q tests/application/test_strategy_ir_roll.py tests/application/test_strategy_ir_cost.py \
  tests/application/test_strategy_ir_backtest.py tests/application/test_strategy_runtime_roll_state.py \
  tests/application/test_strategy_live_runtime.py
bash scripts/agent/test.sh r1
bash scripts/agent/test.sh r0f        # 批次门禁 T2，只跑一次
bash scripts/quality/ratchet.sh backend
```

**停止条件**：换月事件顺序、`roll_cost`、ownership 迁移、成交均价任一断言差异 → 回滚本批；
不得改断言口径迁就实现。

## 9. 其余批次要点（执行时按 §7 矩阵，不在此重复）

- **LF1-C/D**：eval 与 actions 分开，避免单文件 >600；protection/signal/config 收尾到主 <600。
- **LF2**：先 types/helpers/view，再 pending/roll（T2），最后 observe/signal/fills/bars。
- **LF3**：attempt 必须拆两块（read/submit），否则单文件 ~600 且事务边界复杂；finish 批必跑 T2。
- **LF4**：handler 按状态阶段拆，`_advance` 留主类；`executor_orders` 与 `executor_admin` 最后一批，
  同批更新 `roll/__init__.py` 与 `roll/service.py` 的 import。

## 10. 行为等价验收标准（供 test 消费）

| 编号 | 验收项 | 命令/路径 | 判定 |
|---|---|---|---|
| LF-01 | import 契约不变 | `python -c "from futures_trading.trading.application.strategy.live.strategy_ir_runtime import IrRuntime"` 等四类冒烟 | 退出码 0 |
| LF-02 | 域/边界门禁 | `python3 scripts/quality/domain_registry.py check && python3 scripts/quality/module_boundaries.py check` | 均 0，无未映射/新增环 |
| LF-03 | import-linter | `cd backend && PYTHONPATH=src lint-imports --config .importlinter` | 5 kept / 0 broken |
| LF-04 | 静态检查 | `ruff check ... --no-cache` + 容器内 `mypy src` | 0，且无新增 `type: ignore` |
| LF-05 | 文件体量 | `python3 scripts/quality/file_size.py check --scope backend` | 主文件 <1500，新文件 <800（目标 <600） |
| LF-06 | ratchet | `bash scripts/quality/ratchet.sh backend` | 0 |
| LF-07 | IR 行为等价 | `pytest -q tests/application/test_strategy_ir_runtime.py tests/application/test_strategy_ir_roll.py tests/application/test_strategy_ir_cost.py tests/application/test_strategy_ir_backtest.py` | 0 failed / 0 error |
| LF-08 | CODE 行为等价 | `pytest -q tests/application/test_strategy_runtime.py tests/application/test_strategy_runtime_pending.py tests/application/test_strategy_runtime_roll_state.py tests/application/test_strategy_backtest.py tests/application/test_strategy_draining.py` | 0 failed / 0 error |
| LF-09 | 人工平仓行为等价 | `pytest -q tests/processes/test_manual_close_runner.py tests/application/test_manual_close_service.py tests/processes/test_manual_close_router.py` | 0 failed / 0 error |
| LF-10 | 换月行为等价 | `pytest -q tests/application/test_roll_executor.py tests/application/test_roll_protective.py tests/application/test_roll_ownership.py tests/processes/test_trade_gateway_roll.py` | 0 failed / 0 error |
| LF-11 | T2 全量 | `bash scripts/agent/test.sh r0f`（每 wave 收口一次） | 0 failed / 0 error |
| LF-12 | 无 shim / 双份定义 | `git grep -n "from .*strategy_ir_runtime import _bar_close_ts\|_RuleState\|_IndicatorSeries"` 与人工 diff | 旧落点无残留定义/再导出 |
| LF-13 | 公开 API 不变 | 冒烟 import `execution.RealtimePosition/ManualCloseRunner`、`roll.LiveRollExecutor` 及 `roll/__init__` 全部导出名 | 全部可 import |
| LF-14 | 回滚可行性 | 每批独立 commit；`git revert <本批>` 后 T1 复绿 | 可 revert |

## 11. 风险与缓解

| 风险 | 说明 | 缓解 |
|---|---|---|
| 循环依赖 | mixin ↔ 主模块、types ↔ helpers | 严格单向；mixin 跨调用用 `_XxxBase`/`TYPE_CHECKING`；门禁新增环即失败 |
| MRO 变化 | `IrLiveRuntime` 依赖 `IrRuntime` 为末位基类 | 主类改为组合内部 mixin；`IrLiveRuntime` 自有方法与 mixin 仍优先；含 `super()` 方法留主类 |
| 私有 API 暴露 | `_bar_close_ts/_RuleState/_IndicatorSeries` 被 live/测试 import | 迁权威落点并同批更新 import；不双份定义 |
| 事务边界漂移 | manual close/roll 的 session 开合 | 只移动定义，方法体逐字保留；reviewer 对照 CLI diff |
| 事件/phase 顺序 | IR `_emit`、roll 审计/风险顺序 | 不重排调用；相关测试 + T2 |
| fail-closed 语义 | 异常/错误码/拒绝分支 | 不删不改分支；负向用例 |
| file_size 新文件超标 | 单块 >600 进 warn、>800 fail | 每块预估 <600；超标即重新切块，不放宽阈值 |
| 测试 import 变更 | 断言依赖私有符号位置 | 同批更新 import，不改断言语义；reviewer 二审 |
| 基线 rename 限制 | file_size 无 key 迁移能力 | 本设计不动文件路径（只拆内容），不触发 rename 问题 |

## 12. 非目标

- 不改任何业务逻辑、状态机、错误码、风险规则、事务语义。
- 不移动文件目录（`strategy_ir_runtime.py` 仍留 `strategy/live/`，即使它服务回测）。
- 不合并/重命名四文件的公开类与公开函数。
- 不改 `.importlinter`、不放宽 `file_size` 阈值、不新增兼容 shim。
- 不引入异步/并发模型变化，不改 DB schema/migration。
- 不重构 `IrLiveRuntime`/`CodeLiveRuntime` 的现有拆分（仅更新 import）。

## 13. 待确认问题（交主 agent / 用户裁决）

1. **拆分形态**：采用「`_XxxBase` + mixin」沿用 `IrLiveRuntime` 先例，而非协作对象/phase 类。
   是否认可？（协作类改动更大、事务共享更难，不建议本 wave 采用。）
2. **测试 import 同批更新**：是否允许同批修改测试对 `_PendingSignal/_wilder_atr14/_IndicatorSeries`
   等私有符号的 import 路径？（这是不产生 shim 的唯一方式；断言语义不变。）
3. **T2 频率**：用户要求交易/风控/对账/换月路径必须 T2。本设计对 LF1-B/D、LF2-B、LF3-*、LF4-B/C
   每批跑 `r0f`（约 5–8 分钟）。是否接受每批一次，而非每 wave 一次？
4. **公开名落位**：`RealtimePosition`、`RISK_*`/`HISTORY_LIMIT`/`ROLL_ORDER_ID_PREFIXES` 等是否允许
   「权威定义在 types 模块、主模块 import 后继续对外可见」？（非重复定义、非 shim；可减少调用方 diff。）
5. **目录不迁移**：`strategy_ir_runtime.py`/`strategy_runtime.py` 放在 `strategy/live/` 但服务回测，
   是否本 wave 保持不动？（迁移到 `strategy/backtest/` 会扩大 diff 且触及包根，建议另立 wave。）

## 14. 生命周期

- 本设计页在派发前需主 agent / 用户确认；确认后按 §7 矩阵逐批执行，每批独立会话。
- 每批完成：收紧 `file_size` baseline → 更新 `docs/agents/quality-baseline.md` 落地状态 →
  reviewer 只审本批 diff。
- 四个 wave 全部收口后：由 product 把「大文件拆分纪律 + mixin 落位规则」沉淀进 `backend.md`/
  `reviewer.md`，删除本设计页，git 历史保留。
- 命名：Wave `LF1`～`LF4`，批次 `LF1-A/…`，验收 `LF-01`～`LF-14`；不与现有 Wave/WQ 编号复用。
