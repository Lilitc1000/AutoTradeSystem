# 2026-12 批次 3 设计页：回测多周期扫描 R-11.9 + 报告 meta 映射 R-11.12

> 状态：**DONE / PASS(SIM)（2026-12-04；基础版 A0/A1/A2a/A2b/A3/A4/A5 ＋ 增量 A2c 慢执行全部 PASS）**
> **2026-12-04 增量已完成：3-A2c 慢执行 pending/revalidation 已实现并验收；A3 契约已移除
> `signal<execution` 422、允许慢执行；A5 已增加慢执行提示与 `pending_stats` 展示。
> 基础版历史 DONE 结论与证据保留，不回改。**
> 基础版证据：后端 `r0f` 4080 passed；前端 `vue-tsc -b` 0 error + `vitest` 103 files / 1076 tests；
> 受影响 E2E PASS；A2b 六域零漂移 + 单一实现静态门禁 + 变异探针；UI 真实浏览器复审通过；
> reviewer 通过。完成记录、已知证据边界与残余见 §16。
> **增量证据（2026-12-04）**：后端 `r0f` **4102 passed**；前端 `vue-tsc -b` 0 error +
> `vitest` **103 files / 1083 tests**；A2c 定向 **150 passed**；快执行对 A2b `before.json`
> 六域 `diff == 0`；真实离线 rb/TA/MA × 3 慢执行组合 **9/9**；UI 真实浏览器两视图复审通过、
> reviewer 通过。证据 `backend/data/acceptance/202612/batch3/a2c/` 与
> `backend/data/acceptance/20261204/batch3-backtest/`；完成记录见 §16.6、§17.12/§17.13。
> **现行口径（增量后）**：**多信号周期 × 参数网格 × 单执行周期，`execution_interval` 真实参与成交**；
> `signal >= execution` 保持原下一根执行 bar open 成交且 A0/A2 零漂移；`signal < execution` **允许**，
> 但信号只产生 pending intent，必须等到下一根 execution bar **open** 时，用信号周期截至该 open
> 已收盘的数据重新确认，仍有效才按该 bar open 成交；失效记 `SIGNAL_INVALIDATED`/`SIGNAL_EXPIRED`。
> 每个 `(instance, symbol, rule)` 最多一个 pending；同向覆盖、反向撤销，**不排队多个 pending**；
> 禁止用 execution bar 收盘数据决定该 bar open 成交。详细设计见 §17。
> 历史（保留不删）：2026-12-03 用户裁决路径 A · 真双周期；A0 对拍门 PASS；
> A2 曾因复制经典核心被 reviewer 判严重问题、须先完成 3-A2b 去重；原 3-A0 只读核对判
> BLOCKED 的发现见 §4.0.1。实施按 **A0 → A1 → A2a → A2b → A3 → A4 → A5** 完成。
> **A2b 放行门（2026-12-03 新增，2026-12-04 已通过，见 §16）**：A2 当前 `BuiltinSignalRuntime` 复制经典引擎约 500 行
> （换月编排/成交入账/复权/ATR/裁决/风险/日切），违反 INV-B3-17；A2b 必须把这些机制下沉到
> 共享层，六域零漂移 + 单一实现静态门禁通过后，A2 才算完成、才可派发 A3。A2b 未完成前
> A2/A3 不得标 DONE，也不得把 A2 的复制实现当作 A3 的依赖基线。**（历史口径；2026-12-04 已满足，见 §16.2。）**
> **A0 已于 2026-12-03 PASS**：固定样本 8 例 + 真实 rb（2025-01-01～2025-11-30，4 次真实换月），
> 证据 `backend/data/acceptance/202612/batch3/a0/`；**A0 基线零漂移是 A1 放行门**，
> A1 后经典/CODE 回放逐项不变才放行 A2a；**A2b 去重门**通过才放行 A3。**R-11.12（A4）可独立并行/先做，
> 但不能替代 R-11.9；R-11.9 未完成前不得标 VD**（2026-12-04 基础版＋ A2c 增量已完成，见 §16）。
> 归属批次 3，不进入批次 4/5。闭环后由 product 沉淀永久教训并删除（git 历史保留）。
> 真相源：代码与运行行为 > 测试 > 角色卡/本页（AGENTS.md #8）。
> 已读依据：`AGENTS.md`、`docs/agents/architect.md`、`docs/plans/2026-12-execution.md §6`、
> `current.md` R-11.9/R-11.12/Q13/Q17、`docs/features/backtest.md`、`docs/agents/backend.md`/`frontend.md`，
> 以及实际代码：`trading/router/backtest.py`、`trading/application/backtest_service.py`、
> `trading/infrastructure/scanner.py`、`trading/application/runner.py`、`strategy_backtest.py`、
> `strategy_ir_backtest.py`、`strategy_runtime.py`、`signal_pipeline.py`、
> `frontend/src/views/BacktestView.vue`、`api/backtest.ts`、`lib/backtest_scan.ts`、
> 相关 Vitest/E2E 与后端测试。

## 1. 背景与目标

一句话：扫描从「单信号周期 × 参数网格」升级为「多信号周期（多选）× 参数网格 × 单执行周期」，
候选**线性**执行且不并行持仓；同时让内置/用户/IR 报告正确显示执行周期、信号周期与换月三态，
不再用 `-` 或 `0` 冒充缺失。

| 需求 | 本批交付 | 主要验收 |
|---|---|---|
| R-11.9 多周期扫描 | 扫描表单多信号周期 + 单执行周期；候选 = 信号周期 × 参数网格；线性执行；结果可复现；**慢执行 pending 重确认** | E12-3-01/02/04 |
| R-11.9 慢执行（增量，已完成） | `signal<execution` 合法：pending intent、execution open 重确认、成交/失效显式、单 pending 覆盖/反向撤销、不排队 | E12-3-01/02 + A2c-E01～E10（PASS） |
| R-11.12 报告 meta | `execution_interval`/`signal_intervals`/`roll_*` 三路报告统一映射；内置推导、用户/IR 真实值、无字段显式「不适用」 | E12-3-03/04 |
| 契约与迁移 | 删除扫描旧单值 `interval` 与前端假控件；扫描逻辑迁入 `features/backtest`；**移除慢执行 422** | E12-3-01/03/05 |

## 2. 现状事实（实际阅读，不是推测）

| 事实 | 证据 |
|---|---|
| 扫描请求继承 `JobRequest`，只有单值 `interval`；`signal_intervals` 默认空、`execution_interval` 默认 `1m`，扫描实际不读执行周期 | `trading/router/backtest.py:41-63`、`ScanRequest` |
| 扫描同步、仅 admin；`create_scan` → `BacktestJobSpec` → `load_inputs`（单周期 bars）→ `grid_scan`；无 DB/任务写入 | `backtest.py:171-206`、`backtest_service.load_inputs` |
| `grid_scan` 每个参数组合跑一次 `run_backtest`，按 `sharpe` 降序；同 sharpe 的次序依赖组合输入顺序，无显式稳定排序键 | `trading/infrastructure/scanner.py:36-67` |
| 扫描响应只返回 `grid` + `params/总收益/回撤/夏普/交易数`，无信号周期/执行周期/候选序号/失败项 | `backtest.py:194-206` |
| 内置报告 `runner.py` 已写 `execution_interval`（=period）、`signal_intervals=[period]`、`roll_applicable/roll_status/roll_reason/roll_count/...`；period 优先 `config.interval`，否则由 bars 的 `interval_minutes` 推导 | `runner.py:117-213`、`_period_label` |
| CODE 报告 `strategy_backtest.build_strategy_report` 写 `signal_intervals`/`execution_interval`/roll stats，但**没有** `roll_applicable/roll_status/roll_reason` | `strategy_backtest.py:293-314` |
| IR 报告 `build_ir_report` 写 `signal_intervals`/`execution_interval`/`roll_events`/`roll_mode`，但**没有** `roll_count/roll_executed_count/roll_applicable/roll_status/roll_reason` | `strategy_ir_backtest.py:339-390` |
| 已有多周期回测骨架：`MultiPeriodBacktestEngine` 合并 signal/execution 事件轴，同一时刻先撮合执行 bar、再触发信号；信号订单下一根执行 bar open 成交；换月先于撮合 | `strategy_backtest.py:1-6、50-221` |
| 现有 `MultiPeriodBacktestEngine` 的 runtime 是 CODE 专用 `StrategyRuntime`；内置策略是 `TrendATRGenerator` + 经典 `BacktestEngine`（单周期，信号与成交同一序列） | `strategy_runtime.py`、`infrastructure/backtest/engine.py:226-380`、`application/strategy.py:57+` |
| 撮合/成本/滑点/风控可复用：`BacktestBroker`、`SignalPipeline`、`RiskEngine`、`RollBook`；内置与 CODE 共用同一套下一根 open 成交语义 | `backtest_broker.py`、`signal_pipeline.py:55+`、`runner.py` |
| 扫描前端为单信号周期 `n-select`，并明确提示「多周期扫描留待 B8」；刻意不设执行周期控件，避免假控件 | `BacktestView.vue:238-261、2314-2323`、`lib/backtest_scan.ts:8-10` |
| 报告 meta 前端直接 `cfg.signal_intervals ?? []`、`cfg.execution_interval ?? "-"`、`roll_count ?? 0`；信号周期空数组渲染成 `-`，换月不区分「不适用/无数据/区间无事件」 | `BacktestView.vue:275-288、1842、1848` |
| 扫描同步请求前端 `timeoutMs=null`，取消只 abort 等待，不取消后端计算 | `api/backtest.ts:249-252`、`BacktestView.vue:1117-1162` |
| 前端已有 feature 先例：`features/trading-desk`、`features/protection`，均经 `index.ts` 出口；`BacktestView.vue` 仍是 2601 行单体 | `frontend/src/features/*/index.ts`、`BacktestView.vue` |
| 旧测试明确断言「执行周期不参与扫描」「单信号周期」「请求不含 execution_interval」 | `frontend/tests/e2e/backtest.spec.ts:132-134`、`frontend/tests/backtest_scan.spec.ts:241-242、345`、`backend/tests/processes/test_backtest_router.py:581-613` |

## 3. 不变量（逐条可检验）

- **INV-B3-01 候选定义**：候选 = `(signal_interval, params)` 的笛卡尔积；`signal_intervals` 去重后
  按分钟升序规范化，参数 key 固定为 `fast_window/slow_window/atr_window`，参数值升序去重；
  `execution_interval` 是全局单值，不参与候选维度。
- **INV-B3-02 线性执行**：单个扫描请求内同一时刻最多 1 个候选活跃；必须同步串行，不得并发、
  线程池、多进程或 `asyncio.gather` 并行候选；任一候选开始前上一候选已结束。
- **INV-B3-03 不并行持仓**：每个候选创建独立的 portfolio/broker/runtime，初始空仓，候选结束即丢弃；
  候选之间不共享持仓、订单、账户或运行态；扫描不写 `trade.*`/`strategy_order_intents`/ownership/DB。
- **INV-B3-04 双周期时序**：候选内部信号在 signal bar 收盘产生，成交在下一根 execution bar open；
  同一时间戳先撮合执行 bar、后触发信号；换月先于撮合。该时序直接复用
  `MultiPeriodBacktestEngine`，不得另写一套撮合时序。
- **INV-B3-05 撮合/成本/日期/权限不变**：不改 `BacktestBroker` 的成交价、滑点、手续费、保证金、
  换月价语义；不改 `SignalPipeline`/`RiskEngine` 的仓位/风控；不改日期范围、品种分组、成本模型、
  scan 仅 admin 的权限口径。
- **INV-B3-06 可复现**：规范化顺序 + 结果排序键完全确定；同一请求重复执行，结果集合与每行数值
  字符串一致（浮点格式固定；若环境差异只能出现在不参与判定的末位，需在证据中说明）。
- **INV-B3-07 fail-closed 预检**：权限、周期集合、数据覆盖、日期、参数/网格、候选上限任一非法，
  在执行任何候选前返回 4xx；不得静默跳过无数据周期/品种，也不得用空结果冒充成功。
- **INV-B3-08 部分结果显式**：执行中单候选失败不静默丢弃：成功候选进 `results`，失败候选进
  `failures`，`partial=true`；0 个成功不得返回 200 空结果。
- **INV-B3-09 报告真实值**：内置/CODE/IR 报告统一输出 `signal_intervals`、`execution_interval`、
  `roll_applicable/roll_status/roll_reason/roll_count/roll_executed_count`；内置周期由
  `interval_minutes` 推导；用户/IR 显示真实值。
- **INV-B3-10 「不适用」三态**：换月必须可区分 `UNAVAILABLE/NO_ROLL_DATA`（无换月数据）、
  `NOT_APPLICABLE/NO_EVENT_DATA`（该品种无事件）、`APPLIED/NO_EVENT_IN_RANGE`（区间内 0 事件）、
  `APPLIED`（真实次数）；旧报告缺字段显示「不适用（历史任务未记录）」，禁止 `-` 或 `0` 冒充。
- **INV-B3-11 单一契约**：扫描请求删除旧单值 `interval` 与旧响应形状；不保留双路径/兼容层；
  旧前端控件、旧断言、旧提示同批迁移或删除。
- **INV-B3-12 前端边界**：本批触碰的扫描表单/结果、报告 meta 逻辑迁入 `features/backtest`，
  只经 `index.ts` 出口；`views/BacktestView.vue` 只做编排；不重写列表/详情/K 线/导出。
- **INV-B3-13 取消与重试**：同步扫描的取消只停止前端等待（后端继续）；扫描无副作用、幂等，
  可安全重试；前端提交中禁用重复提交，关闭弹窗 abort 并丢弃结果。
- **INV-B3-14 有界资源**：信号周期数、每参数值数、候选总数、请求体均有上限；超限 422；
  不得无界组合或无限等待。
- **INV-B3-15 守住运行时边界**：扫描多周期不改变策略实例的同账号同品种单一 ownership；
  不新增并行实盘持仓语义；不写 `strategy_instances`/`ownership`。
- **INV-B3-16 A0 对拍门**：A0 必须在**不改业务代码**的前提下采集固定样本 + 真实历史数据的
  旧单周期回测/扫描基线；A1/A2a/A2b 后同一 harness 回放，PnL/权益/成交序列/换月/成本零未解释差异。
  **A0 已于 2026-12-03 PASS**（§9.2）；A1 放行门为 A0 基线零漂移，A1 后逐项不变才可派发 A2。
- **INV-B3-17 共享层只抽机制**：A1 共享层只含订单/force_fill/成交回填/报告行/状态/成本等机制；
  `RollPolicy` 决策、CODE 逐仓全平全开、IR 引擎保持各自语义，锚/调度/时点通过注入实现；
  不得为共用而改变经典或 CODE 的既有结果。
- **INV-B3-18 R-11.12 独立但不替代**：A4/R-11.12 可先做/并行，只改报告字段/展示；
  A4 完成不等于 R-11.9 完成，R-11.9 必须在 A0-A3 + A5 且 E12-3-01～05 全 PASS 后才可评估 VD。
- **INV-B3-19 内置经典语义单一实现（A2b 新增）**：经典 `BacktestEngine` 与
  `BuiltinSignalRuntime` 共享同一份内置回测语义实现：换月编排（`RollPolicy` 决策/裁决/腿/状态/
  风险）、成交入账与今昨仓扣减、复权增量、ATR、B-6 裁决缓存、日切/日亏、拒单转发、合约归属
  判定，源码中**只能存在一处定义**。事件轴、历史喂入时机、执行序列取价来源、未来函数水位、
  runtime 协议与 CODE/IR 既有语义各自保留，通过注入区分。可检验门禁：
  `rg -n "def (_apply_fills|_reduce_instance_position|_record_roll_fill|_adjusted_bar|_atr_of|_roll_symbol|_skip_roll|_reject_roll|_derive_verdict|_update_verdicts|_drain_broker_rejections|_record_risk|_belongs_to)"`
  只允许命中共享模块；`BuiltinSignalRuntime`/`BacktestEngine` 不得再定义上述方法。
  **A2b 后 A0 六域（指标/权益/成交/换月/成本/运行语义）逐项零漂移，且变异探针证明两侧调用
  同一实现，才算去重成立。**
- **INV-B3-20 慢执行合法（2026-12-04 增量）**：`signal_interval < execution_interval` 是合法组合，
  A3 不得再返回 422。慢执行只走 pending/revalidation 分支；`signal >= execution` 必须继续走
  A2 原路径，事件顺序、成交价、成交时点、六域结果与 A0/A2b 基线逐位一致。
- **INV-B3-21 pending 唯一**：pending 键为 `(instance_id, symbol, rule_id)`；同一键任一时刻
  **至多一个 pending**。同向新信号覆盖旧 pending（旧记 `SUPERSEDED`），反向新信号撤销旧 pending
  （旧记 `CANCELLED_REVERSE`）并建立新反向 pending；**不排队多个 pending**。
- **INV-B3-22 重确认数据视图**：慢执行的决策时点 = execution bar 的 **open 时点**（`exec_bar.ts`）。
  重确认只能读取 `signal_close_ts <= exec_bar.ts` 且事件轴已完成的 signal bars；**不得**读取
  execution bar 的收盘数据、同一 bar 的 high/low/close、或 `close_ts > exec_bar.ts` 的 signal bar。
  该截断视图必须显式构造，不能直接复用 runtime 当前全量历史（其末尾可能已含执行 bar 收盘前数据）。
- **INV-B3-23 慢执行成交价与时点**：确认通过后，仅允许按该 execution bar 的 `open`（经成本模型滑点）
  成交；成交 ts 不得早于 pending 创建时刻与该 execution bar open 时点；同一 execution bar
  不得因重确认重复成交（按 pending key + signal_id 幂等）。
- **INV-B3-24 pending 状态显式**：`PENDING → CONFIRMED → FILLED` 与 `INVALIDATED / EXPIRED /
  SUPERSEDED / CANCELLED_REVERSE / CANCELLED_ROLL / RISK_REJECTED / REJECTED / SKIPPED` 全部
  可观测并进入 `signal_stats`/证据；禁止静默丢弃或把失效伪装成成交。
- **INV-B3-25 优先级**：同一 execution bar open 的处理顺序固定为
  **交易日切换 → 换月（`process_rolls`）→ 信号重确认有效性 → 风控/组合净敞口 → ownership/实例归属
  → 下单 → 撮合**。换月与风控不能被 pending 覆盖：换月优先取消跨合约 pending；风控拒绝直接
  终结 pending。扫描仍不写 `ownership`，ownership 仅做实例/品种归属与单一实例校验。
- **INV-B3-26 过期/重试**：pending 只等待**创建后的下一根** execution bar open，不跨多根重试、
  不排队；无可用 execution bar、区间结束、换月暂停/合约切换、数据缺口 → `EXPIRED` 或
  `CANCELLED_ROLL`，不自动重发。扫描请求本身无副作用，可整体重试；pending 不重试。
- **INV-B3-27 A2c 零漂移**：A2c 只能改变慢执行分支；`signal >= execution` 候选必须回放 A2b
  `before.json`，六域 D1-D6 `diff == []`，且 A0 固定样本/真实 rb 基线不变。慢执行不得以“新结果”
  反向修改 A0/A2b 历史证据。
- **INV-B3-28 慢执行可复现**：pending 决策只依赖规范化输入、显式事件时钟与固定版本数据；
  同一请求重复执行时，候选结果、pending 计数、确认/失效行完全一致（浮点格式固定）。

## 4. 关键决策

### 4.0 3-A0 可行性核对（历史）与现行路径 A 裁决

> **现行裁决（2026-12-03，用户明确）**：R-11.9 按**原口径**做——多信号周期 + 单执行周期，
> 执行周期**真实参与成交**，不接受只展示/降级。原 3-A0 只读核对判 BLOCKED 的结论仅作历史，
> 说明「原 3-A 小批」不可行，不等同于「路径 A 不可做」；路径 A 以 **A0 对拍门** 先证明可抽共享层
> 且旧单周期结果不漂移，再分批实施（§8）。
>
> 本节保留 2026-12-03 的代码事实与备选路径，供后续审计；当前执行以 §4.0.3 的 A0→A1→A2a→A2b→A3→A4→A5 顺序为准。

#### 4.0.1 3-A0 历史发现：判 BLOCKED 的代码事实（实际阅读，非推测；保留）

1. **内置策略固定走经典单序列引擎**：`runner.run_backtest → BacktestEngine`，行情源是
   `BacktestMarketData` 单序列；信号与成交在同一根 bar 上推进（`engine.py:226-380`）。
   设计页 D1「内置可接 `MultiPeriodBacktestEngine`」不成立。
2. **多周期引擎硬绑定 CODE runtime**：`MultiPeriodBacktestEngine.__init__(runtime: StrategyRuntime)`
   直接读写 `runtime.external_fills / order_price_type / on_signal_bar / on_execution_bar /
   roll_position / equity / broker / start`（`strategy_backtest.py:50-96`）。`StrategyRuntime`
   是用户策略内核，不是内置 `TrendATRGenerator` 的适配器；直接传内置 generator 不满足协议。
3. **两套换月语义不同，不能「复用同一裁决」**：
   - 经典换月 `_rollover/_roll_symbol` 走 `RollPolicy.decide`（net/strategy/manual/today/yesterday、
     position cap、cost basis、分腿 `close_legs/open_legs`），成交价用执行根 `bar.open` +
     前一根 `close` 覆盖事件价，并写 `_PendingRoll`、风险事件、分腿订单（`engine.py:477-737`）。
   - CODE `roll_position` 是逐持仓全平/全开，直接用事件 `old_price/new_price`，无 `RollPolicy`、
     无分腿、无仓位上限决策（`strategy_runtime.py:725-909`）。
   - 因此「抽共享换月执行器」不是提取公共函数，而是先统一两套决策/价格锚/报告口径的跨层改造。
4. **真双周期只有三条实现路，均超原 3-A**：
   ① 改经典 `BacktestEngine` 主循环为 signal/execution 双轴（触及撮合/换月/记账核心，违反
   INV-B3-04/05 的自我保护）；② 复制换月/撮合核心到适配器（双实现漂移）；③ 先抽共享换月执行器，
   再泛化 runtime 协议、再写 `BuiltinSignalRuntime`（跨 engine/application 两层的多批改造）。
5. **扫描当前确实不读执行周期**：`create_scan → load_inputs(spec.interval)` + `grid_scan`，
   `signal_intervals/execution_interval` 虽在 `JobRequest` 中但不参与扫描（`backtest.py:171-206`、
   `backtest_service.load_inputs`）。这解释了「假控件」风险；历史评估曾据此提出路径 C（不采用），
   现行用户已裁决路径 A，不能再用「只做扫描/展示」替代真实成交。

#### 4.0.2 历史备选路径（已裁决 A；B/C 不执行，仅留存审计）

| 路径 | 范围 | 为何不选/历史结论 |
|---|---|---|
| **A 真双周期（现行）** | 抽共享执行/换月机制 + `MultiPeriodBacktestEngine` runtime 协议泛化 + `BuiltinSignalRuntime` + 扫描接入 + 报告/前端 | 用户 2026-12-03 明确要求原口径；以 A0 对拍门控制风险，PASS 后分批实施 |
| **B 执行周期仅展示/降级** | 不做双周期成交；`execution_interval` 只读展示或由数据推导 | **不采用**：用户明确不接受只展示/降级；可编辑却无效即假控件 |
| **C 先做小批（原推荐）** | R-11.12 报告 meta + 多信号周期扫描（每候选以自身周期执行，signal=execution） | **不采用**：它是降级口径，不能替代 R-11.9 真双周期；其中 R-11.12 部分已吸收为独立 A4 |

#### 4.0.3 现行路径 A：子批、依赖与放行门（唯一执行顺序）

| 子批 | 范围 | 依赖 | 放行/停止门 | 不得越过 |
|---|---|---|---|---|
| **3-A0 对拍门** | 只做基线采集与可行性实验：固定样本 + 真实历史数据，现有单周期内置回测/扫描的 PnL、换月、成本、成交序列基线；双周期时序/价格锚实验；**不改业务代码** | 批次 2 完成 + 用户已裁决 A | **已 PASS（2026-12-03）**；证据 `backend/data/acceptance/202612/batch3/a0/`；任一不可接受漂移或价格锚不可实现 → 停，回 architect/用户 | 不得先改 engine/runtime/scanner/runner 再补对拍；A0 diff 仅限测试/探针/文档 |
| **3-A1 共享执行/换月抽取** | 抽 `RollExecutor`/`RollExecutionPlan`/`RollPriceAnchor`/`RollScheduler` 机制层；经典 `BacktestEngine` 与 CODE `StrategyRuntime` 共用机制、各自注入决策/锚/时点；IR 不动。**A1 只覆盖执行机制，未覆盖「内置经典语义编排」（成交入账/复权/ATR/裁决/日切/换月编排），该缺口由 A2b 补齐** | A0 PASS（2026-12-03）+ **A0 基线零漂移** | A1 后 A0 基线逐项不变（零漂移）才放行 A2a；无法同时保持经典/CODE 结果 → 停，不强行统一 | 不统一 `RollPolicy` 决策语义；不改 `BacktestBroker`/`SignalPipeline`/`RiskEngine` 撮合与成本 |
| **3-A2a 双周期主循环（语义）** | `MultiPeriodBacktestEngine` 依赖 runtime Protocol；新增 `BuiltinSignalRuntime` 适配器；双周期信号/执行时序、同 bar 撮合、换月锚、adj/raw 双序列；语义正确但**允许临时保留复制实现**（仅本子批，A2b 必须删除） | A1 | A2a「信号=执行」对拍 A0 基线不变、双周期手写样本正确才进入 A2b；`signal<execution` 不要求实现（A3 422 fail-closed，历史口径；慢执行已另立 A2c 并完成）；若需慢执行 → 停，另立 pending/排队设计 | 不复制事件时序；不改经典 `BacktestEngine` 主循环；不引入未来函数；不在 A2 顺手做慢执行 |
| **3-A2b 内置语义去重（强制重构，A2 完成门）** | 把 `BuiltinSignalRuntime` 复制的约 500 行经典语义下沉到共享层：换月编排（`RollPolicy`/B-6 裁决/腿/状态/风险）、成交入账与今昨仓扣减、复权增量、ATR、裁决缓存、日切/日亏、拒单转发、合约归属；经典与内置同时接入；删除两侧重复定义 | A2a | A2b 六域零漂移 + 单一实现静态门禁 + 变异探针全过，才算 A2 完成并放行 A3；任一批差异非空、需要统一 CODE 决策/锚/时点、出现循环依赖 → 停 | 不重抽事件轴/信号时机/执行历史；不改变任何 PnL/成交/换月/成本；不把 CODE/IR 拖入共享决策；不保留双实现 |
| **3-A2c 慢执行 pending/revalidation（2026-12-04 增量，已完成）** | 允许 `signal<execution`：signal bar 只登记 pending intent，不直接报单；到下一根 execution bar **open** 用截至该 open 已收盘的 signal 数据重确认；通过按 open 成交，失效记 `SIGNAL_INVALIDATED`/`SIGNAL_EXPIRED`；每 `(instance,symbol,rule)` 单 pending，同向覆盖/反向撤销，不排队；换月/风控/ownership 优先级 | **A2b + A2b-E01 六域基线** | INV-B3-20～28；`signal>=execution` 原路径零漂移；重确认截断视图无未来函数；状态机显式；扫描不写 ownership；A2c-E01～E10 任一失败 → 回滚本子批，不进入 A3 增量 | 不得出现未来函数、不得出现多 pending 排队、不得让 `signal>=execution` 漂移；不改 A0/A2b 历史证据；不写实现到 A3 之后的批次 |
| **3-A3 扫描契约/线性候选（增量已完成）** | 独立 `ScanRequest`（删 `interval`、`execution_interval` 真实参与）、`scan_candidates`、候选规范化/线性执行/数据覆盖/部分失败/稳定排序/可复现；**慢执行放行、已移除 `signal<execution` 422** | **A2c**（基础版历史依赖 A2b，已 DONE；本次契约修订依赖 A2c） | 契约/线性/复现/数据覆盖/旧契约 422 全过才放行 A5；**`signal<execution` 合法**；慢执行数据前序覆盖 fail-closed；E12-3-02/04 通过 | 候选并发、结果不可复现、旧契约残留、慢执行出现未来函数或多 pending → **停**；不得把慢执行重新 422；不写 DB/ownership |

| **3-A4 报告 meta（R-11.12，独立轨道）** | 内置/CODE/IR 报告 `execution_interval`/`signal_intervals`/`roll_*` 三态；前端 `reportMeta`；**不依赖 A0-A3，可先做/并行** | 批次 2 | 自身验收通过可按 R-11.12 评估；**不得据此把批次 3/R-11.9 标 DONE/VD**；若需改引擎/扫描契约 → 停 | 不改成交、不改扫描契约；不把 R-11.12 当 R-11.9 替代品 |
| **3-A5 前端/E2E/UI/门禁** | `features/backtest` 迁移、多信号周期+单执行周期表单、结果两周期标注/失败列表、**慢执行提示与 pending 结果展示**、E2E、真实数据、UI 审计、`r0f` | A3 + A4 | E12-3-01～05 全 PASS 才可判批次 3 交付；UI P0/P1、假控件、旧断言假绿任一出现 → 停 | 不保留双路径/假控件；不把「执行周期不参与」旧提示带入；不得把慢执行提示写成阻断错误 |

**放行硬规则**：

1. **A0 已于 2026-12-03 PASS**（证据 §9.2）；基础版 A1→A2a→A2b→A3→A5 已完成。
   **2026-12-04 增量顺序 A2c→A3 契约修订→A5 提示增量已全部完成**（证据 §16.6）；
   **A2c 放行门是 A2b 六域基线零漂移 + A2c-E01～E10（已 PASS）**，`signal>=execution` 始终走原路径，
   A2c 未改变 A0/A2b 历史结果。A4 可独立进行，但不得触碰 A0-A3/A2b/A2c 的范围。
2. 每批开始前写 1 页子设计；只改本批范围；受影响测试 + 本批回归跑一次；reviewer 只审本批 diff；最多 2 轮修复。
3. A1/A2a/A2b/A2c 每批完成必须回放 A0 基线（同一数据、同一参数、同一成本配置），差异必须为零；
   A2b 另须通过单一实现静态门禁与变异探针；A2c 另须通过无未来函数探针与 pending 状态机测试。
   不允许「先合入再观察」。
4. A1/A2a/A2b 对拍漂移、A2b 后仍有重复核心定义、A2c 出现未来函数/多 pending 排队/慢执行分支外溢、
   A3 契约未移除慢执行 422 或重新引入 422、A5 假控件——任一条触发即停，回 architect/用户，
   **不得静默降级为路径 B/C，也不得把未完成项标 VD**。

#### 4.0.4 现行路径 A 验收：A0 对拍门 + A1..A5（含 A2b）

> A0 是唯一放行门，**已于 2026-12-03 PASS**；A0 证据编号与判定见 §9.2。A1..A5（A2 拆为
> A2a/A2b）的完整批次矩阵见 §8；A2b 去重验收见 §9.3；
> 最终业务验收仍用 §9.1 的 E12-3-01～05（真双周期，不降级）。

**A0 对拍门（必须先做、只做证据，不改业务代码）**

| 项 | 要求 |
|---|---|
| **基线来源** | 从当前未改动 commit 采集；记录 commit hash、`backend/data/bars` 文件 hash、成本 profile 版本/hash、容器 TZ=Asia/Shanghai、Python/依赖版本 |
| **固定样本** | 覆盖趋势上涨/下跌/震荡、空仓换月、多仓/空仓换月、CLOSE_ONLY、`CONTRACT_CONFLICT`、`POSITION_MISMATCH`、无 bar 缺口、数据首根无前 close、夜盘 21:00 交易日归属、成本/滑点、日期区间边界 |
| **真实历史数据** | `rb` 至少覆盖 `1m/1m`、`5m/5m`、`15m/15m`、`60m/60m`、`day/day`；区间内**至少 1 次真实换月**（实际采集 2025-01-01～2025-11-30，**4 次真实换月执行**）；真实数据缺失记 BLOCKED，**不得只用合成数据判 A0 PASS** |
| **基线产物** | 单周期内置回测与 `/scan` 的：metrics 全字段、完整 equity 曲线（每个 ts/equity）、trades 全序列（ts/contract/direction/offset/qty/price/commission/order_id）、roll_events 全字段（status/qty/close_qty/open_qty/filled_*/old/new/basis/cost/reason/verdict_*）、cost summary、signal/outcome 状态计数、risk_events、bars_processed；另采集 CODE MultiPeriod（如 15m→5m）与 IR 现有报告/成交摘要作为 A1/A4 回归基线；同一输入连跑两次完全一致 |
| **对拍方式** | A0 采集旧基线 → A1/A2a/A2b 后用同一 harness/同一数据/同一参数重放 → 逐项 diff；A3 后同 interval 单候选扫描与旧 `grid_scan` 对拍；A4/A5 不改变成交结果 |
| **价格锚实验** | 双周期下平旧价候选：**执行序列前一根 close**（默认）/事件 `old_price`；开新价：**执行根 open**（默认）/事件 `new_price`；A0 必须用固定样本和真实换月给出结论并单测。内置/双周期默认采用经典口径（前一根 close + 执行根 open）；CODE/IR 现有事件价口径在 A1 保持不改，另行评估。**A0 结论：经典锚可用（1m/5m/day 锚校验 PASS）** |
| **时序实验** | 同 ts 顺序：换月 → 执行 bar 撮合 → 信号 bar；信号在 signal bar 收盘产生，下一根 execution bar open 成交；同 bar 不成交；覆盖 `signal<execution`、`signal=execution`、`signal>execution` 三方向；夜盘/交易日归属；无未来函数。**A0 结论：`signal>=execution` 可证；`signal<execution` 当前不可用——现有 `MultiPeriodBacktestEngine` 会把成交回填到早于信号收盘的执行 bar（未来函数）**。该结论是**基础版历史**；2026-12-04 方案 A 已裁决允许慢执行，由 A2c 以 pending/截断重确认实现（§17），A3 不再 422。 |
| **共享层可行性** | 用测试/探针证明 `RollExecutionPlan` 可分别重放经典与 CODE 的成交/报告行；不能证明则 A0 FAIL，A1 不启动。**A0 结论：可行，无需复制核心** |
| **代码边界** | A0 `git diff --stat` 仅测试/探针/文档；不得改 `engine.py`/`strategy_runtime.py`/`strategy_backtest.py`/`scanner.py`/`runner.py`/前端业务代码 |
| **结论报告** | A0 PASS/FAIL、锚结论、差异分类（零差异或书面批准）、复现命令、证据路径；FAIL 即停，不降级、不先写适配器 |

**A0 结论（2026-12-03，PASS）**

- **判定**：PASS，零不可接受漂移。证据目录 `backend/data/acceptance/202612/batch3/a0/`
  （`A0_REPORT.md`、`manifest.json`、`env.txt`/`env.json`、`baseline_real_rb.json`、
  `baseline_synthetic.json`、`baseline_scan.json`、`timing_probe.json`、`probes.json`、
  `risk_probes.json`、`date_boundary.json`、`pytest.log`；`manifest.json` 含逐文件 sha256）。
- **基线**：commit `e39d353f0632a17ad5873a17033e830768160845`；TZ=Asia/Shanghai；固定样本 8 例，
  重复运行一致；真实 rb 2025-01-01～2025-11-30；真实换月**执行 4 次**。
- **已知基线异常（A0 不改，A1/A2a/A2b 回放须保持一致）**：60m 2025-04-07T21:00 与 2025-08-29T21:00
  `status=REJECTED`、`blocked_reasons=['POSITION_MISMATCH']`；不得在 A1/A2 顺手“修”。
- **锚/共享层结论**：经典锚可用；`RollExecutionPlan` 可分别重放经典/CODE，无需复制核心。
- **时序结论（A0 历史）**：`signal>=execution` 可证明下一根执行 bar open 成交；`signal<execution`
  当时不可用（成交回填到信号收盘前 → 未来函数）。**该结论仅作基础版历史；2026-12-04 方案 A 已裁决
  允许慢执行，由 A2c 实现 pending/截断重确认（§17），A3 不再 422；不得按旧结论在 A3 重新拦截。**
- **测试支撑文件更名**：`backend/tests/support/backtest_equivalence_baseline.py`
  （原项目代号 `a0_baseline.py` 已按语义重命名）；`env.txt` 内记录的旧名是 A0 采集时快照，
  历史证据不回改。

**A0 不可接受漂移（硬 FAIL）**

| 类别 | 不可接受 |
|---|---|
| PnL/指标 | `total_pnl`、`total_return_pct`、`max_drawdown_pct`、`sharpe`、`win_rate_pct`、`profit_factor`、`trade_count`、`round_trips`、`avg_win`、`avg_loss`、`avg_loss_vs_budget_pct`、`years` 任一字符串/数值不等 |
| 权益 | 完整 equity 曲线长度、任一 `(ts, equity)`、`final_equity` 不等 |
| 成交 | trades 数量、顺序、ts/contract/direction/offset/qty/price/commission/order_id 任一不等；多/漏一笔即 FAIL |
| 换月 | 事件数量、状态、qty、close/open 计划与实际、old/new/basis/cost、exec_ts、reason/verdict 快照任一不等；漏/多事件即 FAIL |
| 成本 | 手续费、滑点、保证金峰值、拒单计数任一不等 |
| 其他语义 | signal/outcome 状态计数、risk_events、bars_processed、日期过滤、权限/403 任一不等 |
| CODE/IR 回归 | A1/A2a/A2b 后 CODE MultiPeriod 的 trades/equity/roll/cost 与 A0 摘要不等；IR 既有报告/测试变化（IR 本期不应改执行） |
| 数值容差 | A0 不设「差不多」容差；若仅因 Decimal/JSON 格式产生差异，必须证明十进制值相同并在报告中说明；不得用容差掩盖交易序列差异 |

**允许的展示差异（仅此）**

- 同 sharpe 的扫描结果行**展示顺序**可变；每行数值与结果集合必须一致（旧 `grid_scan` tie 顺序不是保真基准）。
- JSON 对象 key 顺序、日志行顺序、进度百分比、内部对象 id 等**不进入报告/API/DB**的展示细节。
- UI 排序/分页/格式化；不得改变成交、权益、换月、成本、指标数值。

**A1..A5 验收摘要**

| 编号 | 验收内容 | 命令/路径 | 判定 |
|---|---|---|---|
| A1 共享执行/换月 | 抽 `RollExecutor`/`RollExecutionPlan`/`RollPriceAnchor`/`RollScheduler` 机制层；经典与 CODE 共用机制、各自注入决策/锚/时点；IR 不动 | `pytest tests/application/test_roll_executor.py tests/backtest/test_engine_roll.py tests/application/test_strategy_backtest.py -q` | A0 基线逐项不变；经典空仓/多仓/CLOSE_ONLY/多合约冲突/POSITION_MISMATCH 六类一致；CODE 现有结果不变；IR 无改动 |
| A2a 双周期语义 | `MultiPeriodBacktestEngine` 依赖 Protocol；新增 `BuiltinSignalRuntime`；双周期时序/同 bar 撮合/换月锚/adj-raw 双序列 | `pytest tests/application/test_multiperiod_equivalence.py tests/application/test_builtin_signal_runtime.py tests/application/test_strategy_backtest.py -q` | 「信号=执行」对拍 A0 基线不变；`signal>execution` 手写样本正确；**`signal<execution` 当时不实现（A3 422）——历史口径，A2c 后已允许**；无未来函数；经典 engine 未改 |
| A2b 内置语义去重 | 500 行复制下沉共享层；经典/内置同时接入；删除重复定义；CODE/IR 不动 | `pytest tests/application/test_shared_mechanism_boundary.py tests/application/test_multiperiod_equivalence.py -q`；`rg` 单一实现门禁 | **六域 D1-D6 零漂移**；静态门禁只命中共享模块；变异探针双侧生效；CODE/IR 回归不变；A2 才算完成 |
| A2c 慢执行 pending（增量） | `signal<execution` 合法；pending intent、execution open 截断重确认、open 成交、失效/过期显式、单 pending 覆盖/反向、换月/风控/ownership 优先级 | `pytest tests/application/test_pending_execution.py tests/application/test_pending_state_machine.py tests/application/test_multiperiod_timing.py -q`；`pytest tests/application/test_scan_slow_execution.py -q` | **PASS（2026-12-04）**：A2c-E01～E10；无未来函数；最多 1 pending；`signal>=execution` 对 A2b `before.json` 零漂移；真实离线多品种数据 9/9 |
| A3 扫描契约/线性候选 | 独立 `ScanRequest`、`execution_interval` 真实参与、`scan_candidates`、线性/数据覆盖/部分失败/稳定排序/可复现；**慢执行放行、已移除 422** | `pytest tests/application/test_scan_candidates.py tests/application/test_scan_slow_execution.py tests/application/test_scan_equivalence.py tests/processes/test_backtest_router.py -q` | 旧 `interval` 422；**`signal<execution` 合法且端到端可跑（增量已完成）**；每行两周期；`max_active_candidates==1`；单 interval 结果对拍旧扫描；重复结果一致；0 成功 422 |
| A4 报告 meta（R-11.12，独立） | 三路报告 meta/三态换月；前端 `reportMeta` | `pytest tests/application/test_report_meta.py tests/application/test_strategy_backtest.py tests/application/test_strategy_ir_backtest.py -q`；`vitest run tests/report_meta.spec.ts` | 三态可区分；旧报告 fallback；无未解释 `-`/`0`；**不改变 R-11.9 状态** |
| A5 前端/E2E/UI/门禁 | 多信号周期+单执行周期、结果两周期标注/失败列表、E2E、真实数据、UI、`r0f` | `vue-tsc -b`；E2E；`r0f`；`ui_audit.sh batch3-backtest ...` | E12-3-01～05 全 PASS；无假控件；UI 0 P0/P1；证据落盘 |

#### 4.0.5 旧单周期扫描兼容删除策略（路径 A，统一执行）

- **不保留后端双路径**：`ScanRequest` 删除 `interval`；`signal_intervals[]` 必填、
  `execution_interval` 必填单值且**真实参与成交**。旧请求（带 `interval`，或缺失
  `signal_intervals`/`execution_interval`）直接 Pydantic 422，不做隐式映射兼容。
  外部调用方按发布说明改 `signal_intervals`（单值即 `[旧 interval]`）并显式给执行周期。
- **旧响应形状删除**：移除仅 `grid + 四指标` 的响应；新响应统一
  `signal_intervals/execution_interval/candidate_count/evaluated_count/partial/results/failures`；
  `results` 每行同时含 `signal_interval`/`execution_interval`。
- **旧入口删除**：`scanner.grid_scan` 改造/替换为 `scan_candidates`（内部单候选执行），不保留双入口。
- **前端同批迁移**：删除 `frontend/src/lib/backtest_scan.ts`（迁 `features/backtest/scan.ts`，无 re-export）；
  删除「多周期扫描留待 B8」「后端扫描不读执行周期」提示/注释/旧断言；**不得**保留任何可编辑但
  不参与成交的执行周期控件。
- **旧测试逐项迁移**：见 §10；只迁移被本批替代的断言，权限/日期/成本/换月主断言保留或迁入新 spec；
  回报列「旧用例 → 新用例/删除原因」。
- **等价性基准**：`signal_intervals=[旧 interval]` 且 `execution_interval=旧 interval` 时，
  A3 新扫描必须与 A0 旧 `grid_scan` 同 interval/同参数结果逐项一致（不含 tie 展示顺序）；
  这是删除旧契约的保真证据。

#### 4.0.6 现有 PnL/换月结果能否保持（路径 A 结论）

- **`signal_interval == execution_interval`：必须保持**。这是 A0 放行门与 A1/A2a/A2b 的回归基准：
  同一数据/参数/成本配置下，经典 `BacktestEngine` 的 trades/equity/metrics/roll_events/cost 必须逐项一致；
  A0 不允许任何未解释差异。
- **`signal_interval != execution_interval`：结果必然不同，不得宣称保持**。输入的时间轴/撮合机会已变，
  只能验收「双周期语义正确、可复现、成本/日期/权限不变」；不得拿旧单周期 PnL 当验收基准。
- **换月价格锚必须在 A0 定**：默认内置/双周期采用经典口径——平旧 = **执行序列前一根 close**，
  开新 = **执行根 open**；CODE/IR 现有事件价口径在 A1 保持不改，避免无关漂移。
  A0 必须给出锚结论与固定样本/真实换月单测；未定前 A1 不启动。
- **`signal < execution` 组合（2026-12-04 用户裁决方案 A：允许）**：A0 曾证实现有
  `MultiPeriodBacktestEngine` 会把成交回填到早于信号收盘的执行 bar（未来函数），因此基础版 A3
  曾对该组合 422。**增量后改为允许**：signal bar 只登记 pending intent；到下一根 execution bar
  **open** 时，用信号周期截至该 open 已收盘（`signal_close_ts <= exec_bar.ts`）的数据重新确认；
  仍有效才按该 bar open 成交；失效记 `SIGNAL_INVALIDATED`/`SIGNAL_EXPIRED`；每个
  `(instance, symbol, rule)` 最多一个 pending，同向覆盖/反向撤销，不排队。**不得**用 execution bar
  收盘数据决定该 bar open 成交，也不得把 A0 的未来函数路径直接复用。详见 §17。
  `signal >= execution` 继续保持基础版行为，A0/A2b 零漂移是 A2c 的硬门。
- **A 与 B/C 的边界**：本页不再提供降级路径；A0 失败即停回 architect/用户，不得静默改用 B/C，
  也不得把「展示执行周期」冒充 R-11.9。

### D0 共享层边界（A1）：先抽机制，不统一决策/锚/时点

> 本节是 A1 的硬边界。目标不是把三套回测合成一套，而是**只抽重复的执行机制**，
> 让经典/CODE 各自保持现有结果；IR 本期不纳入执行抽取。

| 维度 | 经典 `BacktestEngine`（内置） | CODE `StrategyRuntime` | IR `IrBacktestEngine` | A1 处理 |
|---|---|---|---|---|
| 事件轴 | 单序列 bar，信号/成交同一根推进 | `MultiPeriodBacktestEngine` 合并 signal/execution，同 ts 先执行后信号 | 独立 IR 事件轴（phase/rule） | **不抽事件轴**；A2a 只泛化 built-in 用的 MultiPeriod 引擎；A2b 不改事件轴；IR 不动 |
| 换月触发时点 | 事件所属交易日**首根 bar**（`_rollover` + `day_first`） | 事件 `ts <=` 当前合并时间戳（`roll_position` 由引擎调用） | IR 自有调度 | 抽 `RollScheduler` 接口；经典/内置注入「交易日首根执行 bar」，CODE 保持事件时钟；IR 不动 |
| 换月决策 | `RollPolicy.decide`：net/strategy/manual/today/yesterday、仓位上限、cost basis、分腿 close/open | 逐持仓全平/全开；无 RollPolicy/分腿/仓位上限 | IR 自有 | **不统一决策**；经典/内置用 RollPolicy，CODE 保持逐仓全平全开；只共享执行计划 |
| 价格锚 | 平旧 = 执行根前一根 close；开新 = 执行根 open | 事件 `old_price/new_price` | 现有口径 | 抽 `RollPriceAnchor`；经典/内置注入执行序列锚；CODE/IR 保持事件价；双周期内置用经典锚 |
| 订单/成交 | 构造 close/open 订单、`force_fill`、CLOSE 先于 OPEN、成交日志 | 同左但逐仓 | 自有 | **抽 `RollExecutor`**：订单构造/force_fill/成交应用/回填；不复制 |
| 报告行/状态/成本 | `_roll_event_row`、`_record_roll_fill`、`_roll_cost_of`、status/EXECUTED/CLOSE_ONLY/SKIPPED_* | 报告行在 `MultiPeriodBacktestEngine` 汇总 | 报告字段自有 | 抽行构造/状态/成本/统计；字段口径一致；IR 仅在 A4 补字段，不改执行 |
| 不抽/不动 | `SignalPipeline`/`RiskEngine`/`BacktestBroker` 撮合、`RollPolicy` 内部规则 | CODE 的 `on_signal_bar`/`on_execution_bar`/verdict | IR 引擎/规则 | 均不在 A1 改动；出现复制核心即停 |

**A1 完成判据**：经典与 CODE 的 A0 基线逐项不变；IR 测试不变；共享层只含机制，决策/锚/时点由调用方注入。

### D0b A2b 内置语义去重边界（2026-12-03 reviewer 问题修复）

> **问题事实**：A1 只抽出「换月执行机制」（`RollExecutionPlan`/`RollExecutor`/`RollFillLedger`/
> 锚/调度），未抽「经典内置回测语义编排」。A2 的 `BuiltinSignalRuntime` 因此从
> `engine.py` 逐字复制了换月编排、成交入账、复权、ATR、B-6 裁决、风险事件、日切等约 500 行，
> 且 `_belongs_to`/`_ROLL_OFFSET_TO_ORDER` 也重复定义。这违反 INV-B3-17「共享层只抽机制…
> 出现复制核心即停」，必须在 A2b 纠正；A2 在此之前不算完成。

#### D0b.1 必须继续下沉到共享层的机制（逐项）

| 机制 | 现复制位置（A2 现状） | 共享层归属（建议） | 差异注入点 | 为什么必须共享 |
|---|---|---|---|---|
| 成交入账 `_apply_fills` | `engine.py:789-849` 与 `builtin_signal_runtime.py:615-670` | `InstanceFillApplier` | `instruments`、`instance`、`broker`、风险 sink、`bars_now` | 直接改资金/持仓；INV-4/INV-6（CLOSE→OPEN、单合约标签、反向拒单）不得双实现 |
| 今昨仓扣减 `_reduce_instance_position` | `engine.py:851-874` 与 `builtin:672-695` | 同上 | 无 | SHFE 平今/平昨分桶顺序决定已实现盈亏，复制必漂移 |
| 换月成交回填 `_record_roll_fill` 外层 | `engine.py:876-889` 与 `builtin:697-710` | `RollFillBook`（复用 `RollFillLedger`） | 账本列表由调用方持有 | 报告行/成本回填口径唯一；A1 已有 ledger，只差外层编排 |
| 复权增量 `_adjusted_bar` | `engine.py:363-408` 与 `builtin:714-754` | `AdjustedBarSeries`（游标/timeline/factor） | `roll_adjust`、事件时间线、`bar_td` | INV-ADJ-1/3 要求逐位一致；ratio 连乘舍入/边界最容易分叉 |
| ATR `_atr_of` | `engine.py:891-904` 与 `builtin:775-789` | `atr_of(raw_history)` | 传入 raw 历史 | sizing 手数的唯一出口；一行差异即改手数 |
| 换月编排 `_roll_symbol` | `engine.py:521-736` 与 `builtin:317-518` | `BuiltinRollCoordinator` | `prev_close` getter、`bar label`/`last_contract`、`position_cap`、event/risk sink、返回行的消费方式 | 包含 `RollPolicy.decide`、B-6 裁决、合约/持仓校验、腿构造、状态/风险，是最大复制块 |
| 跳过/拒单 `_skip_roll`/`_reject_roll` | `engine.py:738-762` 与 `builtin:520-544` | 同上 | 无 | `SKIPPED_NO_BAR`/`REJECTED`/`blocked_reasons` 报告口径必须一致 |
| 风险事件 `_record_risk` + `_drain_broker_rejections` | `engine.py:764-787` 与 `builtin:546-563` | `RiskEventLog` | 事件 sink | 可观测即默认；拒单转 risk_events 不得漏 |
| B-6 裁决 `_update_verdicts`/`_derive_verdict`/`_symbol_position` | `engine.py:416-460` 与 `builtin:576-613` | `VerdictTracker` | 无 | CLOSE_ONLY/VERDICT_MISSING 语义直接决定换月是否开新腿 |
| 日切 `roll_to_new_trading_day` | `engine.py:410-414` 与 `builtin:180-184` | `roll_positions_to_new_day(instance, broker)` | 无 | 今昨仓两处持仓必须同源 |
| 日亏重置 `_maybe_reset_daily_pnl` | `engine.py:285-288` 与 `builtin:567-574` | `reset_daily_pnl(instance, day)` | 调用时机由事件轴决定 | 单日亏损限额不得因事件轴不同而失效 |
| 合约归属 `_belongs_to` / 换月 offset 映射 | `engine.py:907-920` 与 `builtin:792-805` | 领域 helper（如 `roll_execution`） | 无 | 主连标签/offset 映射重复即两套契约 |
| 事件游标 / `_trading_day_of_event` / `day_first` 判定 | `engine.py:462-519` 与 `builtin:186-222、756-762` | `BuiltinRollCoordinator.advance(...)` | 当前 bar 集合、执行序列 prev_close、事件日志 sink | 调度同源；避免「经典按 bars_now / 内置按 execution_bars」出现边界差异 |

**共享层实现约束**：
- 新共享模块只依赖 domain、`roll_execution`、`SignalPipeline`/`BacktestBroker` 的最小协议；
  **不得 import `BacktestEngine` 或 `BuiltinSignalRuntime`**，避免 application→infrastructure→application 循环。
- `RollPolicy` 决策、`RollExecutionPlan` 构造、`RollFillLedger` 回填仍集中在共享协调器；
  CODE 的逐仓全平全开/事件价/事件时钟**不接入**本协调器（继续走 `StrategyRuntime.roll_position`）。
- 共享协调器返回「本时间戳产生的报告行 + 风险事件」；经典自行 append 到 `_roll_events`，
  内置由 `process_rolls` 返回给引擎，消费方式差异不改变业务结果。

#### D0b.2 保留为经典/CODE 差异注入（不得下沉、不得统一）

| 差异点 | 经典 `BacktestEngine` | 内置 `BuiltinSignalRuntime` | A2b 处理 |
|---|---|---|---|
| 事件轴 | 单序列 `BacktestMarketData`，信号/成交同一根推进 | `MultiPeriodBacktestEngine` 合并 signal/execution，同 ts 先执行后信号 | 不抽；各自保留 |
| 历史喂入时机 | `run` step 1 将 `bars_now` 写入 `history/history_adj` | `on_signal_bar` 写入 signal 历史（raw/adj） | 保留调用点；只共享 `AdjustedBarSeries` 的增量算法 |
| 执行序列取价来源 | `history` 前一根 close | `_execution_history` 前一根 close | 注入 `prev_close` getter |
| 信号产生/pipeline 调用位置 | `run` step 4/5 | `on_signal_bar` | 保留；可共享纯 helper，但不得改时机 |
| 未来函数水位 | 无（单序列天然同根） | `_fill_floor` fail-closed | 保留内置特有 |
| 权益标记/进度/取消 | `run` step 6 | `on_event_complete` + 引擎回调 | 保留 |
| runtime 协议 | 无 | `equity/start/external_fills/order_price_type/preserve_order_price_type` | 保留 |
| CODE 换月 | — | — | `StrategyRuntime` 逐仓全平全开 + `EventRollPriceAnchor` + `EventClockScheduler` 完全不动 |
| IR | — | — | 不纳入 A2b |

#### D0b.3 六域零漂移证明方法（A2b 每个重构步骤必跑）

**六域定义**（与 A0 对拍同构）：

| 域 | 字段 |
|---|---|
| D1 指标 | `metrics` 全字段（total_pnl/total_return_pct/max_drawdown_pct/sharpe/win_rate_pct/profit_factor/trade_count/round_trips/avg_win/avg_loss/avg_loss_vs_budget_pct/years） |
| D2 权益 | `equity_curve` 全 `(ts, equity)` + `final_equity` |
| D3 成交 | `trades` 全序列：数量、顺序、ts/contract/direction/offset/qty/price/commission/order_id |
| D4 换月 | `roll_events` 全字段：status/qty/close_qty/open_qty/filled_*/old/new/basis/cost/reason/verdict_*/exec_ts；状态计数 |
| D5 成本 | `cost_summary`：手续费、滑点、保证金峰值、拒单计数 |
| D6 运行语义 | `signal_stats`、`risk_events`、`bars_processed`、日期过滤结果 |

**证明步骤（缺一不可）**：

1. **冻结重构前基线**：A2b 开始前用当前 A2 实现跑同一 harness（`test_equivalence_baseline.py`
   + `builtin_runtime_equivalence.py`），把六域输出存 `backend/data/acceptance/202612/batch3/a2b/before.json`；
   记录 commit、数据 hash、成本 profile、TZ、参数。若 A2 当前六域已存在差异，先修语义，**不得带差异重构**。
2. **每个重构步骤后回放**：同一数据/参数/成本 → `after.json` → `diff_payload(before, after) == []`；
   Decimal 字符串逐位相等，**不设容差**；任一差异即停并回滚本步。
3. **样本矩阵**：A0 synthetic 8 例（含空仓换月、多/空仓换月、CLOSE_ONLY、`CONTRACT_CONFLICT`、
   `POSITION_MISMATCH`、无 bar 缺口、数据首根无前 close）+ 真实 rb `1m/5m/15m/60m/day`
   （至少 1 次真实换月，沿用 A0 的 4 次换月区间）；另跑 `signal>execution` 双周期手写样本，
   断言时序与结果不因去重改变。
4. **单一实现静态门禁**：`rg -n "def (_apply_fills|_reduce_instance_position|_record_roll_fill|_adjusted_bar|_atr_of|_roll_symbol|_skip_roll|_reject_roll|_derive_verdict|_update_verdicts|_drain_broker_rejections|_record_risk|_belongs_to)" backend/src/futures_trading/trading`
   只允许命中共享模块；新增 `test_shared_mechanism_boundary.py` 做 AST 断言
   （`BuiltinSignalRuntime`/`BacktestEngine` 的方法集合不得含上述名称）。
5. **变异探针（证明同一实现而非碰巧相等）**：测试内 monkeypatch 共享协调器/成交入账的一处行为
   （如把 CLOSE 扣减方向翻转、或给 ATR 乘 2），断言**经典与内置输出同时变化**；再恢复并确认
   六域回到基线。若只有一侧变化，说明仍有一份复制实现，A2b 失败。
6. **外部回归**：CODE MultiPeriod 的 trades/equity/roll/cost 与 A0 摘要一致；IR 报告/测试不变；
   `pytest tests/application/test_roll_execution.py tests/application/test_engine_roll.py
   tests/application/test_strategy_backtest.py tests/application/test_strategy_ir_backtest.py -q`
   全绿；批次门禁 `r0f` 一次。

### D1 双周期实现路径（现行；A0 PASS 后按 A1→A2a→A2b→A3 实施）

> **2026-12-03 现行**：用户已裁决路径 A；D1 是 A1/A2a/A2b/A3 的实现约束。**A0 对拍门已于 2026-12-03 PASS**
> （证据 §9.2），A1 可启动；**A1 放行门为 A0 基线零漂移**。
> 原 3-A0 判 BLOCKED 的代码事实（§4.0.1）说明不能走「原 3-A 小批直接改 core」，必须按共享层抽取→
> 协议泛化→适配器→扫描接入分批推进。

扫描候选要真正按「信号周期 + 单执行周期」执行，不能保留假执行周期控件。方案：

1. **复用 `MultiPeriodBacktestEngine` 的事件轴/成交推进/换月顺序**：signal bars 与 execution bars
   合并时间轴；同一 ts 先 `on_execution_bar`（`BacktestBroker.on_bar` 撮合上一信号订单），
   再 `on_signal_bar`；信号订单在下一根 execution bar open 成交；换月事件先于本 ts 撮合。
2. **新增 `BuiltinSignalRuntime`（application 层）**：只做「双周期事件轴 ↔ 内置语义」的适配，
   内部复用 `TrendATRGenerator`、`SignalPipeline`、`RiskEngine`、`BacktestBroker`、
   `Portfolio`/`StrategyInstance`；`on_signal_bar` 用 signal 历史（后复权）产信号并走 pipeline，
   `on_execution_bar` 只撮合/更新最新执行价；换月语义通过 **A2b 共享 `BuiltinRollCoordinator`**
   注入 `prev_close`/执行根 bar/label，**不得在本类内复制 `RollPolicy` 决策、成交入账、复权、
   ATR、裁决、风险事件、日切等实现**。A2a 期间允许临时复制以验证时序，A2b 必须删除。
   本类保留的差异仅限：事件轴回调、signal/execution 双历史、执行序列 prev_close 来源、
   未来函数水位 `_fill_floor`、runtime 协议属性与权益回调。
3. **保真要求**：指标/止损吃后复权 signal 序列，sizing ATR 吃 raw signal 序列（与经典
   `BacktestEngine` 的 INV-ADJ-1/3 同口径）；不得用 execution bar 或后复权序列做 raw sizing。
4. **不改** `BacktestBroker`、`SignalPipeline`、`RiskEngine`、`RollBook` 的撮合/成本/风控语义；
   只允许对 `MultiPeriodBacktestEngine` 做「runtime 协议泛化」或注入，不得复制/改写事件时序。
5. **A0 对拍门先于 D1**：实现前必须先用同一份真实数据与旧单周期扫描做基准对照
   （信号=执行周期时结果必须等价；差异必须零或书面批准），并单测双周期时序/价格锚。
   2026-12-03 只读核对已判定「原 3-A 小批直接改 core」不可行；现行改为 A0→A1→A2a→A2b→A3 分批，
   **A0 已 PASS（2026-12-03）；不得跳过 A1 共享层先写 `BuiltinSignalRuntime`，也不得把 A2a 的
   复制实现带入 A2b/A3**。
6. **共享层边界（A1 + A2b）**：A1 抽执行机制（计划/订单/force_fill/成交回填/报告行/状态/成本）
   与可注入的锚/调度；A2b 继续抽「经典内置语义编排」（见 §D0b.1）。`RollPolicy` 决策本身仍归
   经典/内置共享协调器，CODE 逐仓全平全开、IR 引擎不接入。经典/内置用「交易日首根执行 bar +
   前一根 close/执行根 open」；CODE/IR 保持事件时钟/事件价，以避免无关结果漂移。
   A2b 后若 `engine.py`/`builtin_signal_runtime.py` 仍各自定义同一机制，视为未完成。

> 本页不再保留「执行周期只展示/降级」分支；该分支已被用户 2026-12-03 裁决排除。

### D2 扫描契约（删除旧单值路径）

> 本节请求/响应示例是**路径 A**：`execution_interval` 必填且真实参与成交；`interval` 删除；
> 不保留旧单值兼容/双路径。旧请求 422，前端同批迁移。

`POST /api/backtest/scan` 新请求（独立 `ScanRequest`，不再继承 `JobRequest`）：

```json
{
  "symbols": ["rb"],
  "signal_intervals": ["15m", "day"],
  "execution_interval": "5m",
  "params": { "fast_window": 10, "slow_window": 30, "atr_window": 20 },
  "grid": { "fast_window": [5, 10, 20] },
  "initial_capital": "1000000",
  "risk_per_trade_pct": "0.01",
  "stop_multiplier": "2",
  "start_date": null,
  "end_date": null
}
```

- 删除 `interval` 字段；`strategy_id` 仍禁止（422「参数扫描暂只支持内置趋势策略」）。
- `signal_intervals` 必填、去重、1..4 个；`execution_interval` 必填单值，
  允许集合默认 `{1m,3m,5m,15m,30m,60m,4h,day}`（见 §13 #1）。
- **慢执行合法（2026-12-04 增量，方案 A）**：`signal<execution` 不再 422。signal bar 只产生
  pending intent；下一根 execution bar **open** 时，用截至该 open 已收盘的 signal 数据重确认，
  仍有效才按该 bar open 成交；失效记 `SIGNAL_INVALIDATED`/`SIGNAL_EXPIRED`。
  每个 `(instance, symbol, rule)` 最多一个 pending，同向覆盖/反向撤销，不排队。
  详细状态机/优先级/无未来函数约束见 §17，验收见 §9.4。
- **慢执行数据前序覆盖**：每个品种、每个候选的 signal 周期，在首根可撮合 execution bar 的
  open 之前必须至少存在一根已收盘 signal bar；否则 422 `SCAN_DATA_MISSING`（context 带
  `symbol/interval/cycle=confirmation`），不得运行时空跑冒充成功。
- **响应新增 `pending_stats`**：慢执行候选每行新增
  `pending_stats={created,confirmed,filled,invalidated,expired,superseded,cancelled,rejected}`；
  快执行候选为零值/空对象。该字段不参与排序，旧前端缺省忽略。
- `grid` 仍最多 2 个参数、值非空；参数/网格校验保留 B6.5 全部规则。
- 成功响应：

```json
{
  "signal_intervals": ["15m", "day"],
  "execution_interval": "5m",
  "grid": { "fast_window": ["5", "10", "20"] },
  "candidate_count": 6,
  "evaluated_count": 6,
  "partial": false,
  "results": [
    {
      "candidate_index": 0,
      "signal_interval": "15m",
      "execution_interval": "5m",
      "params": { "fast_window": "5", "slow_window": "30", "atr_window": "20" },
      "total_return_pct": "1.2345",
      "max_drawdown_pct": "-2.3456",
      "sharpe": "0.9876",
      "round_trips": 12
    }
  ],
  "failures": []
}
```

- `candidate_index` = 规范化评估顺序（稳定）；`results` 按 §D3 排序键展示。
- 旧请求（只带 `interval`）不再兼容：Pydantic 422；前端同批迁移，不保留双路径。
- 错误体沿用 `{code,message,context}`；新增/复用错误码见 §5.3。

### D3 候选线性/排序/可复现

- 规范化：`signal_intervals` 去重后按分钟升序；`grid` key 按 `fast_window → slow_window →
  atr_window`；每个 key 的值升序去重；参数组合用固定 key 顺序的笛卡尔积。
- 评估：双层顺序 `for signal_interval in 规范化信号周期: for params in 规范化参数组合`，
  一次只跑一个候选；`candidate_index` 从 0 递增。
- 结果排序键（稳定、全确定）：
  `(-sharpe, -total_return_pct, max_drawdown_pct, interval_minutes(signal_interval),
  params_tuple)`；数值解析失败按候选失败处理，不参与成功排序。
- 返回 `candidate_count`/`evaluated_count`；前端可展示「按表现排序」与候选序号，
  不改变后端稳定顺序。
- 重复执行同一请求：`signals` 规范化后集合相同、`results` 字符串相同；
  后端测试用固定 fixture 跑两次断言相等。

### D4 报告 meta 统一（内置/CODE/IR）

> **A4 / R-11.12 是独立轨道**：不依赖 A0-A3，可先做或与 A0-A1 并行；只改报告字段/前端 meta，
> 不改成交、扫描契约或引擎。它**不能替代 R-11.9**：A0-A3/A5 未完成时，批次 3 与 R-11.9 不得标
> DONE/VD。若与 A5 并行，A4 只新增 `features/backtest/reportMeta.ts` 等独立文件，`index.ts` 由 A5
> 统一合并，避免同文件冲突。

- 新增只读 helper（位置由实现角色定，建议 `trading/application/report_meta.py`）：
  - `timeframe_meta(interval, signal_intervals=None, execution_interval=None)`；
  - `roll_meta(roll_book, universe, roll_events, executed_count)`，统一输出
    `roll_count/roll_executed_count/roll_applicable/roll_status/roll_reason`。
- 内置 `runner.py`：继续由 `_period_label`/`config.interval` 推导 `period`，输出
  `execution_interval=period`、`signal_intervals=[period]`、roll 三态；改为调用 helper，
  数值与现有语义保持一致。
- CODE `build_strategy_report`：保留 `signal_intervals`/`execution_interval`，增加
  `roll_applicable/roll_status/roll_reason`；`_run_strategy_job` 已有 `roll_book`，在构建
  `MultiPeriodBacktestConfig` 时计算并传入。
- IR `build_ir_report`：`IrBacktestConfig` 增加 roll 统计/来源字段；`_run_ir_job` 已有
  `roll_book`，计算后传入；报告输出与内置同口径的 roll 字段。
- 语义：
  - `UNAVAILABLE/NO_ROLL_DATA`：事件文件缺失 → 前端「无换月数据」；
  - `NOT_APPLICABLE/NO_EVENT_DATA`：该品种无事件 key → 「不适用」；
  - `APPLIED/NO_EVENT_IN_RANGE`：区间内 0 事件 → 「区间内无换月」；
  - `APPLIED`：显示真实 `roll_count`。
- 前端 `reportMeta.ts` 解析优先级：
  - `execution_interval` 有值 → 原值；内置任务缺失 → 由 `run.interval_minutes` 推导；
    用户/IR 缺失 → 「不适用（历史任务未记录）」。
  - `signal_intervals` 有值 → 原值；内置任务缺失 → `[推导周期]`；用户/IR 缺失 →
    「不适用（历史任务未记录）」。
  - 换月按 §D4 三态；旧报告缺 `roll_applicable/roll_status` 时，若 `roll_count` 存在则显示
    次数并标注「历史任务未记录适用性」；否则「不适用（历史任务未记录）」。
- 页面所有相关位置统一：摘要条「换月 N」、指标卡「换月」、权益 note
  「执行周期 … · 信号周期 … · 换月 …」，不得再出现未解释的 `-`。

### D5 前端迁移边界（触碰即迁）

- 新建 `frontend/src/features/backtest/`：
  - `scan.ts`：原 `lib/backtest_scan.ts` 迁入并改多周期（payload/校验/排序提示）；
  - `reportMeta.ts`：报告 meta 纯函数 + 单测；
  - `ScanModal.vue`：扫描弹窗（品种树/多信号周期/执行周期/网格/结果表/失败列表）；
  - `api.ts`：扫描请求/响应类型与 `scan()` 方法（复用 `apiFetch`）；
  - `index.ts`：只导出上述公共入口。
- `views/BacktestView.vue`：删除扫描弹窗内联模板/状态和 `selectedMeta` 内联计算，改为 import
  `features/backtest`；新建回测/列表/详情/K 线/导出保持原逻辑，不顺手重写。
- `src/api/backtest.ts`：删除扫描专用 `BacktestScanPayload`/`ScanResponse`/`scan()`（迁入 feature）；
  其余回测 API 不动。
- 删除 `frontend/src/lib/backtest_scan.ts`（不保留 re-export）；测试 import 改 feature。
- `lib/backtest_display.ts` 保持（纯日期/格式化工具，不属本批扫描语义）。
- 禁止 `shared` 反向 import feature；feature 跨目录只经 `index.ts`。

### D6 上限、取消、重试

- 上限（默认值，待确认）：信号周期 ≤4；单参数值 ≤20；候选数 ≤100；请求体沿用现有 API 限制。
  超限 422，不执行。
- 扫描仍是同步请求；前端 `timeoutMs=null` 保留；取消只 abort 等待，后端继续；关闭弹窗 abort。
- 扫描无 DB/文件副作用，失败可安全重试；前端提交中禁用按钮，避免重复候选并发。
- 不做异步扫描/任务化（非目标）；若真实数据扫描时长不可接受，另立需求。

## 5. API 契约

### 5.1 请求校验顺序（fail-closed）

> 本节是**路径 A** 的请求契约，`execution_interval` 必填且真实参与成交；不再有降级/展示分支。

1. 鉴权：非 admin → 403（现有文案）。
2. 结构：`strategy_id` → 422；`signal_intervals` 空/超限 → 422；非法信号周期（未知/格式错误）→
   422 `SCAN_SIGNAL_INTERVAL_INVALID`；`execution_interval` 缺失/非法 → 422；`symbols` 空 → 422。
3. 日期：格式/逆序 → 422（现有文案）。
4. 参数/网格：B6.5 规则（fast<slow、atr≥2、JSON、重复、最多 2 参数）。
5. 慢执行：`signal<execution` **合法，不再 422**；只校验执行周期在允许集合、数据覆盖与
   重确认前序数据存在（见第 7 条）。若实现时发现无未来函数不可保证 → 停回 A2c/architect，
   不得在 A3 层静默 422 或降级为“只展示”。
6. 候选数上限 → 422。
7. 数据覆盖：每个品种在**每个信号周期**与**执行周期**都有数据；日期区间过滤后每序列 ≥2 根；
   慢执行时首根可撮合 execution bar 的 open 前至少有一根已收盘 signal bar；任一缺失 → 422，
   context 带 `symbol/interval/cycle`（慢执行前序缺失记 `cycle=confirmation`）。
8. 成本模型构建失败 → 现有 `CostProfileError` 映射，不执行。

### 5.2 部分结果

- 执行中候选异常：捕获该候选异常，写入
  `failures[{candidate_index, signal_interval, execution_interval, params, code, message}]`；
  继续下一候选；HTTP 200，`partial=true`。
- 失败候选不参与 `results` 排序，不填 0；前端独立展示「失败 N 个」。
- `evaluated_count = candidate_count` 且 `failures=[]` 时为完整成功；`evaluated_count` 仍为
  已评估候选数；0 成功 → 422 `SCAN_ALL_CANDIDATES_FAILED`，不返回空 `results` 冒充成功。

### 5.3 错误码（沿用 `_error` 结构）

| HTTP | code | 含义 |
|---|---|---|
| 403 | 沿用现有 detail（「当前版本仅管理员可使用参数扫描」） | 非管理员 |
| 422 | `SCAN_SIGNAL_INTERVALS_EMPTY` | 未选择信号周期 |
| 422 | `SCAN_SIGNAL_INTERVALS_TOO_MANY` | 信号周期超上限 |
| 422 | `SCAN_SIGNAL_INTERVAL_INVALID` | 信号周期非法：不在允许集合/无法解析（单个或多个信号周期） |
| 422 | `SCAN_EXECUTION_INTERVAL_INVALID` | 执行周期缺失/非法/不在允许集合；**不再因慢执行（`signal<execution`）触发** |
| 422 | `SCAN_TOO_MANY_CANDIDATES` | 候选数超上限 |
| 422 | `SCAN_DATA_MISSING` | 某品种/周期无数据或区间不足 |
| 422 | `SCAN_GRID_INVALID` | 参数/网格非法（或沿用现有中文 422） |
| 422 | `SCAN_ALL_CANDIDATES_FAILED` | 全部候选执行失败 |
| 200 | —（`partial=true`） | 部分候选失败 |

## 6. 影响面与改动顺序

| 文件/模块 | 处理 | 说明 |
|---|---|---|
| `trading/application/roll_executor.py`（名称由实现定） | 新增（A1） | 共享机制：`RollExecutionPlan`/`RollExecutor`/`RollPriceAnchor`/`RollScheduler`；订单、force_fill、成交回填、报告行/状态/成本；经典与 CODE 注入不同决策/锚/时点 |
| `trading/application/builtin_backtest_mechanics.py`（名称由实现定，可拆模块） | 新增（A2b） | 内置经典语义单一实现：`BuiltinRollCoordinator`（换月调度/`RollPolicy` 决策/B-6 裁决/腿/状态/风险）、`InstanceFillApplier`（成交入账/今昨仓/拒单）、`AdjustedBarSeries`（复权+ATR）、`VerdictTracker`、`RiskEventLog`、日切/日亏/合约归属纯函数 |
| `trading/infrastructure/backtest/engine.py` | 改（A1/A2b，最小） | A1 调用共享换月执行；A2b 删除换月编排/成交入账/复权/ATR/裁决/风险/日切重复实现，改为调用共享层；**不改变**撮合/成本/风控/结果；A0 六域必须不变 |
| `trading/application/strategy_runtime.py` | 改（A1，最小） | `roll_position` 改为调用共享机制；保留 CODE 事件价/事件时钟语义与现有结果；**A2b 不接入**内置协调器 |
| `trading/application/strategy_backtest.py` | 改（A2a/A4） | A2a：`MultiPeriodBacktestEngine` 依赖 runtime Protocol、CODE 行为回归保护、不复制事件时序；A4：CODE 报告 roll meta 字段 |
| `trading/application/builtin_signal_runtime.py` | 新增（A2a）/ 改（A2b/A2c） | A2a：适配器；A2b：删除复制核心；A2c：慢执行分支登记 pending、执行 open 重确认、截断历史视图；`signal>=execution` 原路径不变 |
| `trading/application/pending_execution.py`（名称由实现定） | 新增（A2c） | `PendingIntent` 状态机、pending 键/唯一约束、同向覆盖/反向撤销、过期/换月/风控终结、审计行；不得依赖 broker/engine 形成循环 |
| `trading/application/strategy_backtest.py` | 改（A2c，最小） | 只增加“慢执行”分支协调：执行 bar open 决策时点、执行序列/open 传递；事件轴、同 ts 先执行后信号顺序不变；不改快执行路径 |
| `trading/router/backtest.py` | 改（A3） | `ScanRequest` 独立模型；`create_scan` 改调新 service；错误映射；删除旧 `interval` 扫描字段 |
| `trading/application/scan_service.py`（或 `backtest_service` 内新函数） | 新增/改（A3/A3 增量） | `ScanSpec` 校验、候选规范化、数据加载（per signal interval + execution）、**慢执行移除 422 + 前序数据覆盖**、调用双周期引擎（每候选独立 runtime/portfolio/broker）、线性执行、失败收集、响应组装（含 `pending_stats`） |
| `trading/infrastructure/scanner.py` | 改/替换（A3） | 旧 `grid_scan` 改为 `scan_candidates`（或内部单候选执行函数）；删除旧入口，测试同步迁移 |
| `trading/application/runner.py` | 改（A4） | 内置报告 meta 统一 helper；保持 period/roll 现有数值 |
| `trading/application/strategy_ir_backtest.py` + `backtest_service._run_ir_job` | 改（A4） | IR 报告补 roll count/applicable/status/reason；**不改 IR 引擎/换月执行** |
| `trading/application/backtest_service.py` | 改（A3/A4） | CODE 报告 roll meta；扫描数据加载/成本构建复用；不把扫描塞进 `BacktestJobSpec` 的旧单周期路径 |
| `frontend/src/features/backtest/*` | 新增（A4/A5） | `scan.ts`/`reportMeta.ts`/`ScanModal.vue`/`api.ts`/`index.ts` |
| `frontend/src/views/BacktestView.vue` | 改（A5） | 接 feature；删除扫描内联代码与单周期提示；meta 展示走 `reportMeta` |
| `frontend/src/api/backtest.ts` | 改（A5） | 删除扫描类型/方法（迁 feature）；其余不动 |
| `frontend/src/lib/backtest_scan.ts` | 删除（A5） | 迁入 feature；无 re-export |
| 后端测试/探针 | 改/新增 | A0 对拍基线/harness；共享执行/双周期等价/扫描契约/线性/可复现/数据覆盖/部分失败/报告 meta |
| 前端测试 | 改/新增 | `backtest_scan.spec.ts` 迁移；`reportMeta` 单测；E2E 更新 |
| DB/迁移 | 无 | 扫描无 DB 写入；报告字段为 JSONB，无需迁移 |

改动顺序：**A0 对拍（只证据）→ A1 共享执行/换月 → A2a 双周期语义 → A2b 内置语义去重 →
A2c 慢执行 pending（增量）→ A3 扫描契约/线性候选（含慢执行放行）→ A4 报告 meta（独立，可先做/并行）
→ A5 前端/E2E/UI/门禁（含慢执行提示增量）**。
**A2b 未完成不得派发 A3；A2c 未完成不得把慢执行接入 A3**（本批 A2b/A2c 均已完成，规则保留）；每个子批只改本批范围；
`git diff` 不得出现无关模块；A0/A2b 历史证据不得被增量改写的结论反向覆盖。

## 7. 失败路径（fail-closed 优先）

| 步骤 | 失败 | 行为 |
|---|---|---|
| A0 对拍 | 基线缺失/真实数据无换月/任一不可接受漂移/价格锚不可实现 | **停**；A0 FAIL 报告；不派发 A1，不降级 B/C |
| A1 共享层 | 经典或 CODE 任一对拍漂移；必须复制核心才能兼容 | **停**；保留 A0 基线；回 architect 重划，不强行统一 |
| A2a 双周期语义 | 信号=执行不对拍；出现未来函数；试图在 A2 支持慢执行 | **停**；A2a 只保证 `signal>=execution`（基础版历史范围）；**2026-12-04 增量慢执行由 A2c 承接，不在 A2a 回改**；A2a 复制核心不得带入 A2b 之后 |
| A2b 去重 | 六域任一差异；共享层引入循环依赖；需统一 CODE 决策/锚/时点；仍存在重复核心定义；变异探针只影响一侧 | **停**；回滚本步，保留重构前六域基线；不进入下一步；不把 A2 标完成、不派发 A3 |
| A2c 慢执行 | 出现未来函数/多 pending 排队/换月或风控被覆盖/快执行漂移/状态机静默丢单 | **停**；回滚本子批，保留 A2b 基线；不进入 A3 增量；不得把慢执行重新 422 |
| A3 扫描 | 候选并发/顺序不稳定/结果不可复现/旧契约未删/**慢执行重新 422/慢执行出现未来函数** | **停**；不做假线性/假稳定排序；慢执行必须端到端按 A2c 语义运行，不允许只删 422 而不接 pending |
| A4 报告 | 三态无法区分/需改引擎才能补字段 | **停**；报告字段只增不改，交 product/architect 定显示口径 |
| 鉴权 | 非 admin | 403，不执行任何候选 |
| 配额 | 扫描当前不占每日回测配额（仅 admin 可用） | 保持现状；若后续新增配额，超限必须 429/422 fail-closed，不得静默降级 |
| 结构/周期 | 空信号周期、执行周期缺失/非法、重复/超限 | 422，前端弹窗内错误，不发请求 |
| 慢执行 | `signal<execution` | **允许**；signal bar 只登记 pending，下一根 execution bar open 重确认；有效按 open 成交，失效记 `SIGNAL_INVALIDATED`/`SIGNAL_EXPIRED`；每键至多一个 pending，不排队 |
| pending 重确认失效 | 截至 execution open 的最后一根已收盘 signal bar 不再产生同向同 rule 信号，或方向反转 | 旧 pending 终态 `INVALIDATED`，不提交、不成交；方向反转由新 signal bar 建立新 pending，不在 open 时反手；记录审计行 |
| pending 无执行 bar | 数据缺口、区间结束、换月暂停导致下一根 execution bar 不存在/不可撮合 | `EXPIRED`（区间结束/无 bar）或 `CANCELLED_ROLL`（换月合约切换）；不重试、不排队 |
| pending 换月冲突 | 换月事件先于确认，pending 合约与执行 bar 合约不一致 | 换月优先；取消 pending 并记 `CANCELLED_ROLL`；不跨合约重映射、不按新合约成交 |
| pending 风控/组合冲突 | 重确认时风控拒绝、保证金不足、同品种反向持仓、实例/品种归属不符 | `RISK_REJECTED`/`REJECTED`；不提交订单、不静默缩量；风险事件落库 |
| pending 覆盖/反向 | 同键同向新信号；同键反向新信号 | 旧 pending 记 `SUPERSEDED`/`CANCELLED_REVERSE`；新 pending 唯一；不保留两个 pending |
| pending 重复决策 | 同一 execution bar 重复进入确认/撮合 | 按 `(pending_key, signal_id)` 幂等；已终态不得再次成交；重复执行结果一致 |
| 信号>=执行（回归） | A2c 改动误触快执行分支 | **停**；回放 A2b `before.json` 必须 `diff==[]`；A0 固定样本/真实 rb 不变 |
| 品种/数据 | 空品种、未注册、任一周期无数据、区间 <2 根 | 422，context 带品种/周期，不执行 |
| 日期 | 逆序/格式非法 | 422，沿用现有文案 |
| 参数/网格 | fast≥slow、atr<2、JSON、重复、>2 参数 | 422，沿用 B6.5 文案 |
| 候选上限 | 组合过多 | 422 `SCAN_TOO_MANY_CANDIDATES`，不执行 |
| 成本模型 | 缺 profile/构建失败 | 现有 `CostProfileError` 映射，不执行 |
| 单候选运行 | 指标计算/数据/内部异常 | 该候选进 `failures`，继续后续；`partial=true`；前端显式展示 |
| 全部候选失败 | 0 成功 | 422 `SCAN_ALL_CANDIDATES_FAILED`，不返回空成功 |
| 前端取消 | abort | 只停止等待；后端继续；丢弃结果；可重试 |
| 网络/超时 | 请求失败 | 前端错误，可重试；无副作用 |
| 报告字段缺失 | 旧任务无周期/换月字段 | 前端推导或「不适用（历史任务未记录）」；不得 500/显示 `-` |
| 报告换月无数据 | 事件文件缺失/品种无事件 | 按三态显示「无换月数据」/「不适用」/「区间内无换月」；不显示 0 |

## 8. 批次划分（DONE / PASS(SIM)；2026-12-04 增量 A2c + A3 契约修订已完成）

> **状态：DONE / PASS(SIM)（2026-12-04；基础版 A0/A1/A2a/A2b/A3/A4/A5 ＋ 增量 A2c 全部 PASS，
> 见 §16）。增量已完成：A2c 慢执行 pending 已实现，A3 已移除 `signal<execution` 422，
> A5 已增加慢执行提示与 `pending_stats` 展示。**
> 每批可独立开会话执行，矩阵即跨会话交接物。
> **历史执行记录（保留）**：A0 于 2026-12-03 PASS（§9.2，证据 `backend/data/acceptance/202612/batch3/a0/`）；
> A1 放行门为 A0 基线逐项零漂移；A2a 只证明双周期语义，A2b 强制去重；
> A2b 六域零漂移 + 单一实现门禁通过后 A2 才算完成、才可派发 A3。A4 独立可先做/并行，
> 但不得替代 R-11.9。原 3-A/3-B/3-C 表已作废，不再按原表派发；本节为唯一批次依据。
> **增量顺序（已完成）**：A2c → A3 契约修订 → A5 提示增量；A2c-E01～E10 全 PASS、A3 已放行慢执行。

### 8.1 批次表（范围/依赖/门禁）

| 子批 | 范围 | 依赖 | 必须守住的不变量 | 不可越过/停止条件 | 独立验收 | 交付物 |
|---|---|---|---|---|---|---|
| **3-A0 对拍门** | 旧单周期内置回测/扫描基线采集（固定样本 + 真实 rb）；双周期时序/价格锚实验；共享执行计划可行性探针；**不改业务代码** | 批次 2 + 用户裁决 A + 真实数据 | A0-1 基线可复现；A0-2 零未解释漂移；A0-3 真实数据至少 1 次换月；A0-4 价格锚/时序有结论；A0-5 共享计划可重放经典/CODE；A0-6 diff 仅测试/探针/文档 | **已 PASS（2026-12-03）**；任一不可接受漂移、无真实换月数据、价格锚不可实现、必须复制核心 → **停**；不得先改 core 再补对拍 | **A0-E01～E10（§9.2）PASS** | 基线 golden/JSON、harness、A0 结论报告、commit/数据/成本 hash、评审记录（已落盘 `a0/`） |
| **3-A1 共享执行/换月抽取** | 抽 `RollExecutionPlan`/`RollExecutor`/`RollPriceAnchor`/`RollScheduler` 机制层；经典 `BacktestEngine` 与 CODE `StrategyRuntime` 共用机制、各自注入决策/锚/时点；IR 不动 | A0 PASS（2026-12-03）+ **A0 基线零漂移** | A1-1 A0 基线逐项不变；A1-2 不统一 `RollPolicy` 决策；A1-3 锚/调度可注入；A1-4 不改 broker/pipeline/risk；A1-5 IR 无改动；A1-6 报告行/状态/成本一致 | 经典/CODE 任一漂移、必须复制核心、出现循环依赖 → **停**，不强行统一 | A0 基线回放零差异 + 六类换月 + CODE/IR 回归 | `roll_executor` 实现、engine/runtime 最小改造、单测、A0 diff 报告 |
| **3-A2a 双周期主循环（语义）** | `MultiPeriodBacktestEngine` 依赖 runtime Protocol；新增 `BuiltinSignalRuntime`；双周期信号/执行时序、同 bar 撮合、换月锚、adj/raw 双序列；**本子批允许临时复制，A2b 必须删除** | A1 | A2-1 信号=执行对拍 A0；A2-2 同 ts 换月→执行→信号；A2-3 下一根执行 bar open 成交、同 bar 不成交；A2-4 换月先于撮合；A2-5 指标/止损 adj、sizing raw；A2-6 日期/成本/权限不变；A2-7 无未来函数；A2-8 只保证 `signal>=execution`；`signal<execution` 不实现（A3 422，历史口径，A2c 后已允许） | 无法复现等价、出现未来函数、需改经典主循环、试图在 A2a 支持慢执行 → **停**；**A2a 复制实现不得作为 A2 完成依据** | 等价对拍（固定 + 真实）+ 双周期手写样本 + CODE 回归 | Protocol、`BuiltinSignalRuntime`（语义版）、时序/adj/raw 测试、A2b 待删清单、证据 |
| **3-A2b 内置语义去重（A2 完成门）** | 把复制到 `BuiltinSignalRuntime` 的约 500 行经典语义下沉共享层；经典/内置同时接入；删除重复定义；CODE/IR 不动 | A2a + **A2a 六域零漂移** | A2b-C1 共享 `BuiltinRollCoordinator`（`RollPolicy`/B-6/腿/状态/风险）；A2b-C2 共享 `InstanceFillApplier`（成交/今昨仓/拒单/回填）；A2b-C3 共享 `AdjustedBarSeries`/`atr_of`/`VerdictTracker`/`RiskEventLog`/日切/归属；A2b-C4 单一实现静态门禁 + 变异探针；A2b-C5 六域零漂移（D1-D6）；A2b-C6 CODE MultiPeriod/IR 回归不变；A2b-C7 不统一 CODE 决策/锚/时点；A2b-C8 无循环依赖 | 六域任一差异、循环依赖、CODE 漂移、需统一决策、仍存在重复核心、变异探针单侧变化 → **停**；回滚本步，不标 A2 完成、不派发 A3 | A2-E01～E08（§9.3）：六域 diff 为空 + 静态门禁 + 变异探针 + 真实 rb 换月 + CODE/IR 回归 | 共享机制模块、engine/builtin 去重 diff、六域 before/after 证据、静态门禁测试、变异探针测试、A2 评审记录 |
| **3-A2c 慢执行 pending/revalidation（增量，已完成）** | `signal<execution` 合法；signal bar 登记 pending；下一根 execution bar open 用截断信号历史重确认；open 成交；失效/过期显式；单 pending 覆盖/反向撤销；换月/风控/ownership 优先级 | **A2b + A2b-E01 六域基线** | A2c-E01～E10；INV-B3-20～28；重确认只用 `signal_close_ts <= exec_bar.ts`；`signal>=execution` 对 A2b before 零漂移；每键最多 1 pending | 无未来函数不成立、出现多 pending 排队、换月/风控被覆盖、快执行漂移 → **停**；回滚本子批，不进入 A3 增量 | **A2c-E01～E10 全 PASS（2026-12-04，§9.4/§16.6）**：状态机/重确认/优先级/真实离线数据 9/9/零漂移 | pending 状态机、截断历史视图、审计表、真实多品种证据、A2b before 回放 |
| **3-A3 扫描契约/线性候选（含增量，已完成）** | 独立 `ScanRequest`；`scan_candidates`；规范化/线性/数据覆盖/部分失败/稳定排序/可复现；旧契约删除；**慢执行放行、已移除 `signal<execution` 422**；新增慢执行前序数据覆盖与 `pending_stats` | **A2c（已完成）** | INV-B3-01～08、11、13～15、20～28；执行周期真实参与；旧请求 422；**`signal<execution` 合法**；慢执行数据前序覆盖 fail-closed | 候选并发、结果不可复现、旧契约残留、数据覆盖未 fail-closed、慢执行重新 422/出现未来函数 → **停** | E12-3-02/04（后端）+ A3 契约/等价性 + 慢执行扫描（**已完成，2026-12-04**） | router/service/scanner 增量、新旧契约测试、旧 `grid_scan` 删除、慢执行数据覆盖/pending_stats |
| **3-A4 报告 meta（R-11.12，独立轨道）** | 内置/CODE/IR 报告 `execution_interval`/`signal_intervals`/`roll_*` 三态；前端 `reportMeta`；**不依赖 A0-A3，可先做/并行** | 批次 2（独立） | INV-B3-09/10；字段只增不改；旧报告 fallback；不改引擎/扫描；不改变 R-11.9 状态 | 需改引擎才能补字段、三态无法区分、与 A3/A5 范围混写 → **停** | E12-3-03（报告部分）+ 自身单测；**不得据此判 R-11.9 VD** | helper、runner/CODE/IR 字段、`reportMeta`、测试 |
| **3-A5 前端/E2E/UI/门禁（含增量，已完成）** | `features/backtest` 迁移；多信号周期+单执行周期表单；候选/结果两周期/失败列表；**慢执行提示、pending_stats 展示**；E2E；真实数据；UI 审计；`r0f` | A3 + A4 | INV-B3-11/12；无假控件/双路径；旧测试迁移；报告 meta 统一；慢执行提示不阻断提交 | 假控件、旧断言假绿、UI P0/P1、真实数据缺失当 PASS、慢执行提示写成阻断错误 → **停** | E12-3-01/03/05 全 PASS + A5 增量（**已完成，UI 0 P0/P1、残余 P2**） | feature 文件、BacktestView 改造、E2E（含慢执行提示）、UI 截图、门禁证据 |

#### 8.1.1 A2b 重构子步（每步独立回放/回滚，矩阵即交接物）

| 步骤 | 范围 | 依赖 | 进入下一子步的硬条件 | 失败处理（停止条件） |
|---|---|---|---|---|
| **A2b-S1 纯机制** | `AdjustedBarSeries`（复权/ATR）、`VerdictTracker`、`RiskEventLog`、`roll_positions_to_new_day`、`reset_daily_pnl`、`belongs_to`、换月 offset 映射；经典/内置接入 | A2a + A2-E01 基线冻结 | 六域 diff == []；A2-E02/E03 | 任一差异/静态门禁失败 → 回滚本步，修复后重跑 |
| **A2b-S2 成交入账** | `InstanceFillApplier`：`_apply_fills`/`_reduce_instance_position`/反向与多合约拒单/`RollFillBook` 回填；经典/内置接入 | A2b-S1 通过 | 六域 diff == []；六类换月 A2-E05 通过 | 资金/持仓口径变化 → 回滚，不进入 S3 |
| **A2b-S3 换月编排** | `BuiltinRollCoordinator`：事件游标/调度/`RollPolicy`/B-6 裁决/腿/状态/风险；经典/内置接入；CODE 不接入 | A2b-S2 通过 | 六域 diff == []；真实 rb 换月 A2-E06 通过；CODE/IR A2-E07 不变 | CODE 漂移/循环依赖/需统一决策 → 回滚，回 architect |
| **A2b-S4 删除与门禁** | 删除两侧重复实现与 A2a 临时复制；静态门禁、变异探针、A2b-E01～E08 全跑；更新文档 | A2b-S3 通过 | A2-E01～E08 全 PASS；`r0f` 0 failed；reviewer 签收 | 仍有重复定义/变异单侧生效 → 停；A2 不标完成 |

### 8.2 每批硬约束流程（所有子批）

1. **实现前 1 页子设计**：只列本子批不变量/影响面/失败路径/验收；A0 子设计必须列基线字段与 diff 规则。
2. **只改本批范围**：不顺手修批次外 P2；`git diff` 出现无关模块即停。
3. **受影响测试 + 回归一次**：T0/T1 定向；批次门禁跑一次 `r0f`；A1/A2a/A2b 必须回放 A0 基线；
   **A2b S1～S3 每步回放六域 before/after；S4 删除复制后附静态门禁 + 变异探针输出**；不重复跑全量。
4. **reviewer 只审本批 diff**：最多 2 轮修复；第 3 轮未收敛停批复核；高风险（A1/A2a/A2b/A3）强制 review。
   **A2b 的 reviewer 必须核对：复制方法已删除、共享层为唯一实现、六域 diff 为空、变异探针双侧生效。**
5. **旧实现/旧测试迁移/死代码删除是本批完成条件**：不是收尾专属；迁移列「旧用例 → 新用例/删除原因」。
6. **证据落盘** `backend/data/acceptance/202612/batch3/`（gitignored；**A0 已落盘 `a0/`**）；UI 走
   `bash scripts/test/ui_audit.sh batch3-backtest <spec...>`；原始日志由 test/ops 归档。
7. **跨会话交接**：输入=前置批次产物 + 本批清单；输出=本批交付物 + 证据 + 未决项；不把未完成项悄悄带入下一批。

### 8.3 依赖与放行图

```text
批次 2 完成
   │
   ├── 3-A4 报告 meta（独立，可先做/并行；不改成交/扫描）
   │
    └── 3-A0 对拍门（PASS 2026-12-03；A1 放行门=基线零漂移）
          └── 3-A1 共享执行/换月
                 └── 3-A2a 双周期语义（允许临时复制）
                        └── 3-A2b 内置语义去重（强制；A2 完成门）
                               └── 3-A2c 慢执行 pending/revalidation（增量）
                                      └── 3-A3 扫描契约/线性候选（含慢执行放行）
                                             └── 3-A5 前端/E2E/UI/门禁（同时消费 A4；含慢执行提示）
                                                    └── 批次 3 交付；R-11.9 才可评估 VD
```

- **A0 已 PASS（2026-12-03）**：A1 可派发；A1 后回放 A0 基线零漂移才放行 A2a；A2b 去重门通过才放行 A3。
  A4 可独立做，但批次 3 未完成前不 DONE、R-11.9 不 VD。基础版 2026-12-04 已全部满足（§16）。
- **A2c 放行门（2026-12-04 增量，已完成）**：A2c-E01～E10 全 PASS + A2b `before.json` 六域零漂移（已满足）；
  慢执行已按 A2c 语义接入 A3，批次 3 慢执行范围已标 DONE/PASS(SIM)（见 §16.6）。
- **A4 完成**：R-11.12 可按自身证据评估；**不等于 R-11.9 完成**，不得用 A4 关闭批次 3。
- **A5 完成且 E12-3-01～05 全 PASS（含慢执行增量断言，2026-12-04 已完成）**：批次 3 已可判交付；
  R-11.9 已可进入 VD 评估。

## 9. 验收矩阵（E12-3-01～05，供 test 消费）

> **适用性（2026-12-04 增量）**：E12-3-01～05 是**路径 A（真双周期）**的最终业务验收，**不降级、
> 不改写为「执行=信号」**；**增量后 `signal<execution` 合法**，E12-3-01/02 必须覆盖慢执行提示与
> pending/无未来函数，不再断言慢执行 422。A0 对拍门已于 2026-12-03 PASS（§9.2）；
> E12-3-05 必须附 A0/A2b/A2c 证据。A4/R-11.12 可独立按 E12-3-03 的报告部分验收，但不得据此判
> R-11.9/批次 3 DONE。

### 9.1 E12-3-01～05（真双周期最终验收）

| 编号 | 验收内容 | 命令/路径 | 判定与证据 |
|---|---|---|---|
| **E12-3-01** | 扫描 UI 多信号周期（多选）+ 单执行周期；候选组合展示；非法/空选择拦截；请求字段新契约；**慢执行提示** | `cd frontend && npx vitest run tests/backtest_scan.spec.ts`；`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/backtest_multitimeframe_scan.spec.ts` | 至少 2 个信号周期可选、执行周期单选；空信号周期/空执行周期/参数非法时不发请求或显示明确 422；**执行周期慢于最短信号周期时显示提示「慢执行会等下一根执行 bar 并按 open 重确认」，不阻断提交**；网络捕获请求含 `signal_intervals[]`/`execution_interval`，不含 `interval`；慢执行请求正常发送并返回结果行；结果行含信号周期/执行周期（可选含 `pending_stats`）；截图入证据 |
| **E12-3-02** | 候选线性执行、同一时刻一个候选、不并行持仓；候选顺序/参数排序稳定；ownership 负路径不回归；**慢执行 pending 与无未来函数** | `bash scripts/agent/test.sh pytest tests/application/test_scan_candidates.py tests/application/test_scan_slow_execution.py -q`；`bash scripts/agent/test.sh pytest tests/processes/test_backtest_router.py -q`；`pytest tests/application/test_pending_execution.py tests/application/test_pending_state_machine.py -q` | 探针记录 `max_active_candidates == 1`；每候选初始空仓、独立 broker；`signal_intervals` 升序、参数值升序、`candidate_index` 稳定；扫描无 DB/ownership 写；既有 ownership 负路径仍绿；**`signal<execution` 扫描成功且每候选最多 1 个 pending；成交价=execution bar open；确认只用 `signal_close_ts <= exec_bar.ts`，无未来函数；失效/过期显式记录；`SCAN_EXECUTION_INTERVAL_INVALID` 仅用于缺失/非法周期** |
| **E12-3-03** | 报告 meta：内置周期由 `interval_minutes` 推导；换月「不适用/无数据/区间无事件」；用户/IR 真实值；无未解释 `-` | `bash scripts/agent/test.sh pytest tests/application/test_report_meta.py tests/application/test_strategy_backtest.py tests/application/test_strategy_ir_backtest.py -q`；`cd frontend && npx vitest run tests/report_meta.spec.ts`；`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/backtest.spec.ts tests/e2e/backtest_settlement.spec.ts` | 内置显示推导执行/信号周期；`roll_applicable=false` 显示「不适用」/「无换月数据」，不显示 0；CODE/IR 显示真实字段；页面断言无未解释 `-`；截图 |
| **E12-3-04** | 日期范围/品种分组/权限/成本回归；同输入重复结果一致 | `bash scripts/agent/test.sh pytest tests/processes/test_backtest_router.py -q`；`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/backtest_scan_permission.spec.ts tests/e2e/backtest_cost.spec.ts tests/e2e/backtest_strategy_switch.spec.ts`；后端重复执行测试 | 日期 422/无数据/不足 2 根语义不变；非 admin 403；成本/品种/切换回归全绿；同一 fixture 两次扫描 `results` 字符串一致 |
| **E12-3-05** | 批次门禁 + 真实历史数据 + UI 截图 + 证据落盘 + **A0 对拍证据 + A2b 去重证据 + A2c 慢执行证据** | `bash scripts/agent/test.sh r0f`；`bash scripts/agent/test.sh pytest tests/application/test_scan_real_data.py tests/application/test_scan_slow_execution_real_data.py -q`；`bash scripts/test/ui_audit.sh batch3-backtest tests/e2e/backtest.spec.ts tests/e2e/backtest_multitimeframe_scan.spec.ts` | `r0f` 0 failed/0 error（skip 列原因）；真实 `backend/data/bars` 的 rb/多品种多周期扫描成功、记录周期组合与耗时（数据缺失记 BLOCKED，不判代码失败）；**慢执行真实离线数据证据：多品种、多周期、pending 审计表、无未来函数断言**；真实 Chromium 截图 + ui 签收 0 P0/P1；**附 A0-E01～E10、A2-E01～E08、A2c-E01～E10 证据与 PASS 结论**；证据 `backend/data/acceptance/202612/batch3/`（基础版＋增量 2026-12-04 均已齐备，见 §16.6） |

### 9.2 A0 对拍证据（放行门；E12-3-05 必须附上）

| 编号 | 证据项 | 采集/判定 | 失败处理 |
|---|---|---|---|
| **A0-E01 基线定义** | commit hash、数据文件 hash、成本 profile 版本/hash、TZ/Python/依赖、固定样本清单、真实 rb 区间/周期/换月次数 | 证据目录含 `env.txt`/`manifest.json`；同一 harness 可重跑 | 缺失 → A0 BLOCKED，不判 PASS |
| **A0-E02 回测基线** | 单周期内置回测：metrics 全字段、完整 equity 曲线、trades 全序列、cost summary、signal/outcome、risk_events、bars_processed；另存 CODE MultiPeriod/IR 摘要 | 同一输入连跑 2 次完全一致；保存 golden JSON | 任一项缺失/不一致 → FAIL |
| **A0-E03 扫描基线** | 旧 `/scan` 同 interval/同参数：结果集合、每行 metrics、round_trips；tie 顺序单独记录 | 连跑 2 次结果集合/数值一致 | 结果集合或数值不一致 → FAIL |
| **A0-E04 换月基线** | roll_events 全字段：status/qty/close_qty/open_qty/filled_*/old/new/basis/cost/reason/verdict_*；roll_count/executed/close_only；真实数据至少 1 次换月 | 逐事件 diff；状态计数一致 | 漏/多事件或字段不等 → FAIL |
| **A0-E05 成本/日期/权限基线** | 手续费/滑点/保证金峰值/拒单；日期过滤（起止/逆序/不足 2 根）；非 admin 403 | 与现行为逐项一致 | 任一变化 → FAIL |
| **A0-E06 价格锚实验** | 双周期平旧/开新价锚：执行序列前一根 close / 执行根 open（默认）vs 事件价；固定样本 + 真实换月单测 | 明确采用经典锚；单测给出每笔 expected/actual | 锚不可实现/无法解释 → FAIL |
| **A0-E07 时序实验**（历史证据，保留） | 同 ts 换月→执行→信号；下一根执行 bar open 成交；同 bar 不成交；`signal>=execution` 可证；`signal<execution` 记录当前不可用（成交回填到信号收盘前 → 未来函数）；夜盘/交易日 | 手写 bars 单测 + 事件序列断言 | `signal>=execution` 时序不成立/出现未来函数 → FAIL；**A0 当时的 `signal<execution` 不可用结论仅作历史；2026-12-04 方案 A 已裁决允许慢执行，由 A2c 以 pending/截断重确认实现并验收（§9.4），不得再以 A0 旧结论在 A3 重新 422** |
| **A0-E08 共享层可行性** | 用 `RollExecutionPlan` 探针分别重放经典与 CODE 的订单/成交/报告行；不复制核心 | 输出 diff；零差异或书面批准 | 必须复制核心才能兼容 → FAIL，A1 不启动 |
| **A0-E09 代码边界** | `git diff --stat` 仅测试/探针/文档；业务文件无改动 | 命令输出入证据 | 改业务代码 → A0 作废 |
| **A0-E10 结论与签收** | A0 PASS/FAIL、锚结论、差异分类、复现命令、证据路径；architect/test/reviewer 签收 | 报告落盘 | FAIL 即停；不得降级 B/C 或先写适配器 |

真实数据验收补充：

- 优先用 `rb` 的 `15m`/`60m`/`day` + 执行 `1m`/`5m`，日期选有数据的区间（如
  `2026-05-01`～`2026-11-17`，以实际数据为准）；不依赖 CTP/网络。
- 数据缺口/无文件时测试输出明确 `BLOCKED` 原因并保留证据，不静默 skip 冒充 PASS。
- 夜盘异常 bar 的既有数据问题按 `docs/features/backtest.md` 已知限制记录，不作为本批缺陷判据。

**A0 判定（2026-12-03）：E01～E10 全 PASS。**

- 证据目录：`backend/data/acceptance/202612/batch3/a0/`，含 `A0_REPORT.md`、`manifest.json`（逐文件 sha256）、
  `env.txt`/`env.json`、`baseline_real_rb.json`、`baseline_synthetic.json`、`baseline_scan.json`、
  `timing_probe.json`、`probes.json`、`risk_probes.json`、`date_boundary.json`、`pytest.log`。
- 结论：固定样本 8 例（重复一致）+ 真实 rb 2025-01-01～2025-11-30、**4 次真实换月执行**；
  零不可接受漂移；经典锚可用；共享执行计划可重放经典/CODE。
- 已知基线异常（60m 两处 `POSITION_MISMATCH`）保持不变，A1/A2 回放须一致，不得顺手修。
- `signal<execution` 在 A0 当时实测不可用（成交回填到信号收盘前 → 未来函数）：这是**基础版历史**；
  **2026-12-04 方案 A 已裁决允许慢执行，由 A2c 以 pending/截断重确认实现（§17），A3 不再 422**。
  A0 旧结论不得作为重新引入 422 的依据。
- A0 测试支撑文件已按语义命名：`backend/tests/support/backtest_equivalence_baseline.py`
  （原项目代号 `a0_baseline.py` 已重命名；`env.txt` 内旧名是采集时快照，历史证据不回改）。

### 9.3 A2b 去重验收（A2 完成门，供 test/reviewer 消费）

> 前置：A2a 已 PASS 且六域零漂移。A2b S1～S3 每步跑 E01/E02（增量回放）；S2 另跑 E05，
> S3 另跑 E06/E07；**E03/E04 静态与变异门禁只在 S4 删除复制后跑**；S4 收口全跑 E01～E08。
> 证据目录 `backend/data/acceptance/202612/batch3/a2b/`。

| 编号 | 验收项 | 命令/路径 | 判定 |
|---|---|---|---|
| **A2-E01 重构前基线** | 冻结 A2 当前实现六域输出 | 运行 `pytest tests/application/test_equivalence_baseline.py tests/application/test_multiperiod_equivalence.py -q`；harness 写 `a2b/before.json` | 文件含 D1-D6 六域、commit/数据/成本/TZ/参数；A2a 六域 diff 为空；缺失或带差异 → 停 |
| **A2-E02 六域零漂移** | A2b 每个重构步骤后同一 harness 回放 | 同上；`after.json` 与 `before.json` 用 `diff_payload` 比较 | `diff == []`；Decimal 字符串逐位一致；不设容差；任一差异 → 回滚本步 |
| **A2-E03 单一实现静态门禁** | 复制方法不得再定义 | `rg -n "def (_apply_fills\|_reduce_instance_position\|_record_roll_fill\|_adjusted_bar\|_atr_of\|_roll_symbol\|_skip_roll\|_reject_roll\|_derive_verdict\|_update_verdicts\|_drain_broker_rejections\|_record_risk\|_belongs_to)" backend/src/futures_trading/trading`；`pytest tests/application/test_shared_mechanism_boundary.py -q` | 只命中共享模块；`BacktestEngine`/`BuiltinSignalRuntime` 方法集合不含上述名称（AST 断言）；否则 FAIL |
| **A2-E04 变异探针** | 证明两侧调用同一实现 | `pytest tests/application/test_shared_mechanism_boundary.py -q -k mutation` | monkeypatch 共享实现后，经典与内置输出**同时**变化；恢复后六域回基线；只一侧变化 → FAIL |
| **A2-E05 换月/成交专项** | 六类换月 + 今昨仓/复权/ATR | `pytest tests/application/test_builtin_signal_runtime.py tests/application/test_engine_roll.py tests/application/test_roll_execution.py tests/application/test_multiperiod_timing.py -q` | 空仓/多仓/CLOSE_ONLY/CONTRACT_CONFLICT/POSITION_MISMATCH/no-bar 六类状态与 A0 一致；复权 factor/ATR/今昨仓扣减与 A0 逐位一致 |
| **A2-E06 真实数据** | 真实 rb 多周期换月回归 | `pytest tests/application/test_multiperiod_equivalence.py -q`；真实数据缺失记 BLOCKED | `1m/5m/15m/60m/day` signal=execution 六域一致；真实 rb 至少 1 次 EXECUTED 换月；A0 已知 60m `POSITION_MISMATCH` 保持 |
| **A2-E07 CODE/IR 回归** | 不改变 CODE 决策/锚/时点；IR 不动 | `pytest tests/application/test_strategy_backtest.py tests/application/test_strategy_ir_backtest.py tests/application/test_roll_execution.py -q` | CODE trades/equity/roll/cost 与 A0 摘要一致；IR 报告/测试不变；CODE 仍走逐仓全平全开/事件价 |
| **A2-E08 门禁与评审** | `r0f` + reviewer 本批 diff | `bash scripts/agent/test.sh r0f`；reviewer 记录 | 0 failed/0 error；reviewer 只审 A2b diff 且确认「复制已删/共享唯一/六域为空/变异双侧」；最多 2 轮修复 |
| **A2-E09 A2c 后快执行回归（2026-12-04 增量）** | A2c 完成后，用 A2b `before.json` 重放 `signal>=execution` 六域 | `pytest tests/application/test_multiperiod_equivalence.py -q`；`pytest tests/application/test_pending_execution.py -q` | A2b `before.json` 对当前实现 D1-D6 `diff == []`；快执行没有 pending 状态/额外成交；A0 固定样本与真实 rb 不变。该行是 A2c 的守门项，**不回改 A2b 历史结论** |

**A2 完成判定**：A2a 时序/等价 PASS **且** A2b E01～E08 全 PASS；任一未过，A2 状态只能是
「语义通过、A2b 进行中」，不得标 DONE、不得派发 A3。

### 9.4 A2c 慢执行验收（2026-12-04 增量，供 test/reviewer 消费）

> 前置：A2b E01～E08 全 PASS；A2c 证据目录 `backend/data/acceptance/202612/batch3/a2c/`。
> 每个用例必须输出可复核的 pending 审计行（signal_id/created_ts/decision_bar_ts/
> confirmation_input_ts/fill_ts/fill_price/exec_bar_open/status），不得只断“跑通”。

| 编号 | 验收项 | 命令/路径 | 判定 |
|---|---|---|---|
| **A2c-E01 pending 状态机** | 创建/确认/成交/失效/过期/覆盖/反向/换月/风控/拒单全态转移 | `pytest tests/application/test_pending_state_machine.py -q` | 每个终态可达且有原因；终态不可再变更；同 `(instance,symbol,rule)` 任一时刻 ≤1 pending；无静默丢弃 |
| **A2c-E02 重确认截断视图（无未来函数）** | 慢执行 1m signal + 15m execution 手写样本；重确认只读 `signal_close_ts <= exec_bar.ts` | `pytest tests/application/test_pending_execution.py -q -k cutoff` | 构造 `exec_bar.ts` 之后才收盘的反向信号不得影响本 bar open 决策；读取全量历史/exec 收盘数据的变异探针必须失败；恢复后通过 |
| **A2c-E03 成交价/时点/幂等** | 确认通过按 execution bar open（±滑点）成交；同一 bar 重复确认不重复成交 | `pytest tests/application/test_pending_execution.py -q -k fill` | 每笔成交价 == exec_bar.open 经成本模型；fill_ts ≥ created_ts 且 ≥ exec_bar.ts；重复调用结果一致，无重复 trade/order |
| **A2c-E04 A2b 零漂移** | 快执行 `signal>=execution` 回放 A2b `before.json` | `pytest tests/application/test_multiperiod_equivalence.py -q`；`python scripts/agent/...`（沿用 A2b 比对入口） | D1-D6 `diff == []`；无 pending 记录；A0 固定样本/真实 rb 不变；A2-E09 PASS |
| **A2c-E05 多信号覆盖/反向/单 pending** | 同键同向新信号覆盖、反向新信号撤销；跨多个 signal bar 到达 | `pytest tests/application/test_pending_state_machine.py -q -k supersede` | 旧 pending `SUPERSEDED`/`CANCELLED_REVERSE`，新 pending 唯一；不排队；反向不在 execution open 直接反手，等新 signal bar 建 pending |
| **A2c-E06 优先级（换月/风控/ownership）** | 换月事件与 pending 同 bar；风控拒绝；实例/品种归属不符 | `pytest tests/application/test_pending_execution.py -q -k priority`；`pytest tests/application/test_builtin_signal_runtime.py -q` | 换月先执行；跨合约 pending 记 `CANCELLED_ROLL` 不成交；风控拒绝记 `RISK_REJECTED` 且零订单；ownership/实例不符拒绝；扫描无 ownership 写 |
| **A2c-E07 过期/不重试/数据缺口** | 下一根 execution bar 缺失、区间结束、换月暂停 | `pytest tests/application/test_pending_execution.py -q -k expire` | pending 记 `EXPIRED`/`CANCELLED_ROLL`；不跨多根重试、不排队；区间结束不伪造成交 |
| **A2c-E08 静态边界与单一实现** | pending 机制只在共享模块定义；快/慢分支清晰 | `rg -n "class Pending" backend/src/futures_trading/trading`；`rg -n "def .*pending" backend/src/futures_trading/trading`；`pytest tests/application/test_pending_state_machine.py -q -k boundary` | 无重复 pending 实现；慢执行逻辑不复制到 scanner/router/前端；`BacktestEngine`/快执行路径未被改写 |
| **A2c-E09 扫描集成（A3 契约）** | `signal<execution` 预检放行、数据前序覆盖、候选端到端、响应 `pending_stats` | `pytest tests/application/test_scan_slow_execution.py tests/processes/test_backtest_router.py -q` | 慢执行不再 422；非法周期仍 422；缺前序 signal 数据 422 `SCAN_DATA_MISSING(cycle=confirmation)`；每候选独立、线性；`pending_stats` 与实际审计一致；0 成功 422/部分失败 200+partial 语义不变 |
| **A2c-E10 真实离线数据/门禁/评审** | `backend/data/bars` 多品种多周期慢执行 + `r0f` + reviewer | `pytest tests/application/test_scan_slow_execution_real_data.py -q`；`bash scripts/agent/test.sh r0f`；reviewer 记录 | 至少 3 品种 × 3 慢执行组合成功（数据缺失记 BLOCKED，不判代码失败）；证据含 summary/审计表/重复运行一致；`r0f` 0 failed；reviewer 只审 A2c+A3 增量 diff，最多 2 轮修复 |

**A2c 完成判定（2026-12-04 已达成）**：E01～E10 全 PASS + A2-E09 快执行零漂移（`diffs=0`），
A2c 记 **DONE / PASS(SIM)**；A3 慢执行已放行、A5 已宣称慢执行提示/结果已验证。

**A2c 实际验收结果（2026-12-04）**

| 证据项 | 结果 | 来源 |
|---|---|---|
| A2c 定向 pytest | **PASS，150 passed** | `backend/data/acceptance/202612/batch3/a2c/pytest.log` |
| 快执行 A2b 零漂移 | **PASS，diffs=0** | `a2c/before_after_diff.txt` / `before_after_diff.json` |
| 真实离线多品种 | **PASS，9/9 组合，created_total=1704** | `a2c/summary.json`、`pending_audit.jsonl` |
| ruff / mypy | **PASS** | `a2c/ruff.log`、`a2c/mypy.log` |
| 批次门禁 `r0f` | **PASS，4102 passed** | 增量完成后门禁 |
| 前端类型/全量单测 | **PASS，0 error + 103 files / 1083 tests** | `vue-tsc -b` / `vitest run` |
| UI 真实浏览器复审 | **PASS，0 P0/P1，残余 P2** | `backend/data/acceptance/20261204/batch3-backtest/` |
| reviewer | **PASS（只审 A2c+A3 增量 diff）** | 见 §16.6 |

真实离线数据验收结果（A2c-E10 / E12-3-05，2026-12-04 已执行）：

- 数据根 `backend/data/bars`，**全程离线，不依赖 CTP/SimNow/网络，不是实盘**；区间
  `2025-09-01`～`2025-09-30`。
- 品种 `rb` + `TA` + `MA`；慢执行组合 `1m→15m`、`5m→30m`、`15m→60m`；**3 品种 × 3 组合 = 9/9 全部成功**；
  `created_total=1704`；`blocked=[]`。
- 46 条抽样审计覆盖 7 类状态（`FILLED/SUPERSEDED/INVALIDATED/RISK_REJECTED/CANCELLED_REVERSE/EXPIRED/REJECTED`）；
  逐笔满足 `confirmation_input_ts <= decision_bar_ts`、`fill_ts >= decision_bar_ts`。
- **已知边界 1（真实样本缺失）**：`CANCELLED_ROLL` 在本次真实样本**未触发**（区间内无可触发换月的 pending，
  `cancelled_roll=0`），由固定样本 `test_roll_cancels_pending_before_confirmation` 覆盖；**不冒充真实数据**。
- **已知边界 2（数据范围）**：真实数据仅覆盖 2025-09 单月；更长区间/更多品种的换月 pending 取消仍待扩展。
- **已知边界 3（非实盘）**：本验收是离线回测数据，不接 CTP、不产生真实委托；按项目口径记 PASS(SIM)，
  不宣称真实实盘验收。

真实离线数据建议（历史规划，保留）：

- 数据根：`backend/data/bars/{1m,3m,5m,15m,30m,60m,4h,day}`（当前 86 个品种/周期；无需 CTP/实盘）。
- 品种：`rb`（黑色，A0 已覆盖真实换月）+ `TA`/`MA`（化工）+ `i`/`ni`（黑色/有色）中至少 3 个；
  以文件实际存在为准，缺失记 BLOCKED。
- 慢执行组合：`1m→15m`、`5m→30m`、`15m→60m`（各至少一个品种）；对照快执行：
  `15m→5m`、`60m→15m` 回放 A2b 基线。
- 日期：优先 `2025-01-01`～`2025-11-30`（A0 已验证 rb 含 4 次真实换月）；其他品种按实际覆盖裁剪，
  证据记录每序列起止与根数。
- 证据：命令+退出码、`summary.json`（品种/周期/日期/bar 数/候选数/pending 计数/成交数/耗时）、
  `pending_audit.jsonl` 抽样逐笔、重复运行一致性 diff、数据 hash；原始 pytest 日志落盘。
  数据缺失/区间不足只记 BLOCKED 并附原因，不得用合成数据冒充真实数据 PASS。

## 10. 旧测试迁移/删除清单

| 旧测试/断言 | 处理 |
|---|---|
| `frontend/tests/e2e/backtest.spec.ts`（扫描段） | 删除「执行周期控件不存在」；改为断言执行周期控件存在且单选、信号周期多选；请求断言改 `signal_intervals`/`execution_interval`，无 `interval`；结果行含周期 |
| `frontend/tests/e2e/backtest_scan_permission.spec.ts` | 权限断言保留；新增多信号周期请求与非 admin 403 回归 |
| `frontend/tests/backtest_scan.spec.ts` | `buildScanPayload` 输入/断言迁移；删除单周期/无执行周期断言；新增空选择、非法执行周期、候选数、稳定排序、多选；**新增慢执行提示（execution>min(signal)）与请求仍发送断言；删除慢执行 422 断言** |
| `frontend/tests/e2e/backtest_settlement.spec.ts`/`backtest_strategy_switch.spec.ts`/`backtest_cost.spec.ts` | 报告 meta 断言更新：内置推导、用户真实值、换月三态、无 `-`；成本/切换主断言保留 |
| 新增 `frontend/tests/report_meta.spec.ts` | 纯函数：内置/用户/IR/旧报告/三态换月映射 |
| 新增 `backend/tests/application/test_equivalence_baseline.py`（A0） | 固定样本 + 真实 rb 采集/回放 A0 基线；metrics/equity/trades/roll/cost 逐项 diff；两次运行一致 |
| 新增 `backend/tests/support/backtest_equivalence_baseline.py`（A0 harness） | 已落盘；由原项目代号 `a0_baseline.py` 按语义重命名；`test_equivalence_baseline.py` 经此模块采集/写证据 |
| 新增 `backend/tests/application/test_multiperiod_timing.py`（A0/A2/A2c） | 同 ts 换月→执行→信号；下一根执行 bar open；同 bar 不成交；`signal>=execution` 可证；**`signal<execution` 改为 A2c pending 重确认用例**（原“不可用/A3 422”断言删除）；夜盘/交易日 |
| 新增 `backend/tests/application/test_pending_execution.py`（A2c） | pending 创建/确认/open 成交/截断视图/无未来函数/换月/风控/过期/幂等；含变异探针（读全量历史必须失败） |
| 新增 `backend/tests/application/test_pending_state_machine.py`（A2c） | 状态全集、单 pending 唯一、同向覆盖/反向撤销、终态不可变、审计行完整 |
| 新增 `backend/tests/application/test_scan_slow_execution.py`（A2c/A3） | `signal<execution` 预检放行、前序数据覆盖 422、候选端到端、`pending_stats`、线性/复现 |
| 新增 `backend/tests/application/test_scan_slow_execution_real_data.py`（A2c/A3） | `backend/data/bars` 多品种多周期慢执行；数据缺失 BLOCKED；证据 summary/审计表 |
| 新增 `backend/tests/application/test_roll_executor.py`（A1） | 共享执行机制：经典/CODE 各注入锚/调度/决策；空仓/多仓/CLOSE_ONLY/多合约冲突/POSITION_MISMATCH 六类；A0 基线不变 |
| 新增 `backend/tests/application/test_builtin_signal_runtime.py`（A2a/A2b） | `BuiltinSignalRuntime` 信号=执行对拍；adj/raw 不混用；verdict/protections/换月；无未来函数；A2b 后仅保留事件轴/双序列/运行时协议差异 |
| 新增 `backend/tests/application/test_shared_mechanism_boundary.py`（A2b） | AST 断言 `BacktestEngine`/`BuiltinSignalRuntime` 不再定义换月/成交/复权/ATR/裁决/风险方法；`rg` 单一实现计数；变异探针（patch 共享实现 → 经典/内置同时变化；恢复 → 六域回基线） |
| 新增/改 `backend/tests/application/test_multiperiod_equivalence.py`（A2a/A2b） | 六域 D1-D6 逐项 diff；A2b 前冻结 `before.json`、每步 `after.json` 为空；真实 rb 换月保持 |
| `backend/tests/processes/test_backtest_router.py` | `ScanRequest` 全部改用新字段；fake scan 改新 service 签名；日期用例保留；新增多周期/上限/部分失败/权限；旧 `interval` 请求 422；**删除 `signal<execution` 422 断言，改为慢执行 200/部分失败用例**；非法执行周期仍 422 |
| `backend/tests/application/test_runner.py` | `grid_scan` 用例迁移到 `scan_candidates`/单候选执行；新增报告 meta 断言 |
| 新增 `backend/tests/application/test_scan_candidates.py` | 候选规范化、线性探针、排序/可复现、候选失败、空结果；`execution_interval` 真实进入引擎 |
| 新增 `backend/tests/application/test_scan_equivalence.py` | `signal_intervals=[旧 interval]` + `execution_interval=旧 interval` 与 A0 旧 `grid_scan` 结果集合/每行数值一致（tie 顺序除外） |
| 新增 `backend/tests/application/test_report_meta.py` | 内置/CODE/IR/旧报告三态 |
| 新增 `backend/tests/application/test_scan_real_data.py` | 真实 `backend/data/bars` 多周期扫描（数据缺失 BLOCKED） |
| 新增 `frontend/tests/e2e/backtest_multitimeframe_scan.spec.ts` | 语义命名，禁止批次/需求号前缀（`test_e2e_file_naming.py`） |

迁移原则：只迁移确实被本批替代的断言；账号隔离、权限、日期、成本、状态机等主断言必须保留或迁入新 spec；
回报列「旧用例 → 新用例/删除原因」。

## 11. 死代码清单

- `frontend/src/lib/backtest_scan.ts`：迁入 `features/backtest/scan.ts` 后删除（不保留 re-export）。
- `frontend/src/api/backtest.ts`：`BacktestScanPayload`/`ScanResponse`/`scan()` 迁 feature 后删除；
  `BacktestJobPayload` 的回测任务字段保留。
- `BacktestView.vue`：`ScanFormState.signalInterval`、`scanForm.signalInterval`、扫描专用
  `builtinIntervalOptions`、内联扫描弹窗模板/状态、`selectedMeta` 内联计算。
- `lib/backtest_scan.ts` 头部「单信号周期/多周期留 B8」注释与测试断言。
- 后端 `scanner.grid_scan` 旧入口（迁移测试后删除或改造为内部单候选执行，不保留旧调用路径）。
- 扫描响应旧形状（仅 `grid/results` 四指标）与前端旧结果表解析。
- 任何「执行周期不参与扫描」的提示/注释/测试。
- `MultiPeriodBacktestEngine` 对具体 `StrategyRuntime` 的硬依赖（A2 改为 Protocol 后删除具体类型 import）。
- 经典 `BacktestEngine` 与 CODE `StrategyRuntime` 中重复的换月订单/回填/报告行实现（A1 抽共享后删除副本，不保留双实现）。
- **A2b：`BuiltinSignalRuntime` 中复制的经典语义**——`_apply_fills`/`_reduce_instance_position`/
  `_record_roll_fill`/`_adjusted_bar`/`_atr_of`/`_roll_symbol`/`_skip_roll`/`_reject_roll`/
  `_derive_verdict`/`_update_verdicts`/`_drain_broker_rejections`/`_record_risk`/`_belongs_to`/
  `_ROLL_OFFSET_TO_ORDER`；同时删除 `engine.py` 中对应的重复实现（改调共享层），不保留双实现。
- **A2b：任何以「复制一份先跑通」形式保留的临时适配代码**；A2a 复制件必须在 A2b-4 全部删除，
  不得以注释/未调用方法/兼容开关形式残留。
- 旧单周期 `ScanRequest` 继承 `JobRequest` 的 `interval` 扫描字段与旧 `/scan` 调用路径。
- **A2c/A3 增量删除**：`signal_service.normalize_scan` 中“执行周期慢于最短信号周期 → 422”的
  硬校验；后端/前端所有断言“慢执行必须 422/非法”的测试与提示；旧 `_fill_floor` 在慢执行下
  抛未来函数错误的直接路径（改为 pending 截断重确认；快执行仍保留 fail-closed 水位）。
  不得删除快执行 `signal>=execution` 的未来函数水位与 A0/A2b 基线。

## 12. 风险

1. **【已发生，2026-12-04 已由 A2b 闭环，见 §16.2】双周期适配器复制经典核心，双实现漂移（路径 A 最大风险）**：A2 当前
   `BuiltinSignalRuntime` 复制了 `BacktestEngine` 约 500 行——换月编排（`RollPolicy`/B-6/腿/状态/
   风险）、`_apply_fills`/今昨仓扣减、`_adjusted_bar`、`_atr_of`、裁决缓存、日切/日亏、拒单转发、
   `_belongs_to` 等；reviewer 已判违反 INV-B3-17。危险不在当前样本，而在未来任一资金/持仓/复权/
   换月修复只改一侧即静默漂移，扫描结果与经典回测/实盘不一致。缓解：**A2b 强制去重**（§D0b），
   A2a 复制件不得保留；A2b 六域零漂移 + 单一实现门禁 + 变异探针通过后 A2 才算完成；无法保证则
   **停回 architect/用户**，不得静默降级 B/C。
1b. **A2b 抽取边界失控**：为去重把事件轴/信号时机/CODE 决策一起统一，反而改变 CODE/IR 或引入
   循环依赖。缓解：A2b 只下沉 §D0b.1 列表；事件轴/信号时机/执行取价来源/未来函数水位/CODE 决策
   作为注入差异保留（§D0b.2）；每步六域回放，出现 CODE/IR 漂移即停。
2. **A0 基线本身不可复现/真实数据无换月**：基线若受环境/数据漂移影响，A1/A2 对拍会假阴性；
   缓解：**A0 已于 2026-12-03 PASS**（commit/数据 hash/成本 profile/TZ 已记录，固定样本两次运行一致，
   真实 rb 4 次换月）；A1/A2 仍须用同一 `manifest.json` 与 harness，不得换 hash 重跑。
3. **A1 共享层“抽过头”**：把 CODE 事件价/事件时钟强行统一到经典口径会改变既有 CODE 结果；
   缓解：锚/调度/决策全部注入，经典/CODE 各自保持；IR 不纳入 A1。出现复制核心即停。
4. **慢执行（`signal<execution`）未来函数/多 pending（2026-12-04 方案 A 后主要风险；A2c 已闭环）**：
   A0 已证实旧引擎会把成交回填到信号收盘前。缓解：A2c 只允许“signal bar 登记 pending → 下一根
   execution bar open 用截断历史重确认 → open 成交”；截断视图显式构造，禁止读取 execution bar
   收盘数据；无未来函数变异探针 + 真实离线数据证据；每键最多 1 pending、不排队；`signal>=execution`
   走原路径并对 A2b `before.json` 零漂移。**2026-12-04 A2c-E01～E10 已 PASS，风险转为“真实数据
   仅单月/`CANCELLED_ROLL` 真实样本缺失”的残余边界，不再是未来函数实现风险。**
5. **双周期下换月价锚**：平旧取执行序列前一根 close 还是事件价会直接改变 PnL；缓解：A0 定锚并单测，
   未定不启动 A1；内置/双周期采用经典锚，CODE/IR 保持事件价。
6. **扫描时长/组合爆炸**：多信号周期 × 参数网格线性执行可能分钟级；缓解：信号周期 ≤4、
   单值 ≤20、候选 ≤100、前端 loading/取消/防重复；不承诺异步。
7. **数据覆盖**：多周期数据不齐会导致 422；缓解：预检带品种/周期、错误可读；真实数据验收记录缺口。
8. **取消语义**：同步扫描无法后端取消，关闭弹窗仍占后端资源；缓解：文档明确「取消等待」，
   不宣称取消计算；如必须可取消另立异步任务需求。
9. **报告字段漂移**：内置/CODE/IR 三路字段不一致；缓解：统一 `report_meta` helper + 三路单测；
   旧报告前端 fallback，不显示 `-`/`0`。
10. **前端迁移回归**：`BacktestView.vue` 2601 行，抽扫描/meta 可能影响列表/详情/K 线；缓解：
    只迁触碰部分、保留主断言、定向 E2E + `vue-tsc` + UI 截图。
11. **旧测试假绿**：删除「执行周期不存在/单周期」断言可能掩盖失败；缓解：迁移清单逐项 +
    reviewer 只审迁移 diff + 新 spec 实际执行。
12. **执行周期默认值**：默认当前任务周期，若执行数据缺失会 422；缓解：错误文案明确指出
    品种/执行周期；前端允许用户改选。
13. **浮点可复现**：不同环境/Decimal 格式差异；缓解：固定小数位、字符串比较、排序键全确定；
    证据记录格式；A0 不设容差。
14. **IR 报告补 roll 字段**：可能影响既有 IR 报告断言；缓解：字段只增不改，回归 IR 测试；
    旧报告缺字段走前端 fallback。
15. **A4 与 A5 并行冲突**：`features/backtest/index.ts` 同文件；缓解：A4 只新增独立文件，
    `index.ts` 由 A5 统一合并；或 A4 先完成再派 A5。
16. **A0 只测合成数据**：已缓解——A0 使用真实 rb（2025-01-01～2025-11-30，**4 次真实换月执行**）
    且零漂移 PASS；但仍仅 rb 单品种，其他品种换月/夜盘/缺口需在 A1/A2 扩展样本。
17. **A2b 假去重（表面共享、实际仍复制）**：只把方法名挪到新文件、内部仍复制一份，或六域恰好相等
    但实现不同。缓解：A2-E03 静态门禁（原类不得再定义）+ A2-E04 变异探针（patch 共享实现必须
    双侧同时变化）；reviewer 核对共享模块被两侧 import/调用，不只核 diff 行数。
18. **A2b 未完成即进入 A3 的返工放大**：A3 扫描会直接调用 `BuiltinSignalRuntime`；若带着复制实现
    进入 A3，扫描结果与经典/实盘的对齐假设失效，A5 又基于扫描结果做 UI，返工面按批放大。
    缓解：A2b 是 A3 的硬前置；A2b 未过不得派发 A3，不得以「先做扫描、后补去重」推进。
19. **pending 读取到执行 bar 收盘数据**：runtime 内存中的 signal 历史在 `on_execution_bar` 调用时
    已包含 `(exec_bar.ts, exec_bar.close_ts]` 的信号，直接取末尾会构成未来函数。缓解：A2c 必须
    构造 `signal_close_ts <= exec_bar.ts` 的截断视图；A2c-E02 变异探针把 cutoff 改成 close_ts 必须
    失败；证据逐笔记录 `confirmation_input_ts <= decision_bar_ts`。
20. **pending 多队列/隐式重试**：慢执行最容易滑向“每根 signal 都排一个 pending”或跨多根重试。
    缓解：键 `(instance,symbol,rule)` 唯一；同向覆盖/反向撤销；只等下一根 execution bar；
    过期不重试；静态门禁 + 状态机测试断言同一时刻 ≤1 pending。
21. **换月与 pending 顺序错乱**：换月已 `cancel_pending(symbol)` 撤 broker 挂单，但 runtime pending
    若未同步清理，可能按新合约/旧意图成交。缓解：换月先于确认；跨合约 pending 记
    `CANCELLED_ROLL`；A2c-E06 覆盖换月同 bar/合约切换；不跨合约重映射。
22. **A3 契约“假放行”（A2c 已闭环）**：曾担心只删除 422 但运行时仍走旧路径 → 慢执行仍未来函数或直接异常。
    缓解：E12-3-02 要求端到端扫描成功、成交价=open、无未来函数、`pending_stats` 可观测；**2026-12-04
    A2c 已接入 pending 并验收，A3 放行为真实放行。**

## 13. 待确认问题（附推荐默认）

| # | 问题 | 推荐默认 |
|---|---|---|
| 1 | 扫描执行周期允许集合：仅 `1m/3m/5m`，还是与信号周期同集合（含 `15m/30m/60m/4h/day`）？ | **与信号周期同集合**，默认=当前任务周期；后端预检数据覆盖，前端展示全部合法周期 |
| 2 | `execution_interval` 是否必须真实参与成交（双周期），还是仅展示？**（已裁决）** | **已裁决（2026-12-03 用户）：必须真实参与成交，路径 A；不接受只展示/降级。** A0 对拍门未过则停回 architect/用户，不得静默改用 B/C；R-11.9 未完成不得标 VD |
| 3 | 扫描执行中单候选失败：200+`partial`，还是整体 422？ | **200+`partial` + `failures`**；0 成功 → 422；不静默丢弃 |
| 4 | 候选上限具体值 | 信号周期 ≤4、单参数值 ≤20、候选 ≤100；超限 422 |
| 5 | 是否保留旧单周期 `interval` 兼容 | **删除**；旧调用 422，前端同批迁移，不保留双路径 |
| 6 | 旧报告缺 meta 字段文案 | 「不适用（历史任务未记录）」；内置可按 `interval_minutes` 推导真实周期 |
| 7 | IR 报告是否补 roll 统计 | **补**（字段只增），与内置/CODE 同口径；**不改 IR 引擎/换月执行** |
| 8 | UI 审计任务名/截图范围 | `batch3-backtest`；扫描弹窗 + 内置详情 + 用户/IR 详情 + 窄屏 |
| 9 | `signal<execution`（执行更粗）是否允许 | **已裁决（2026-12-04 用户）：允许（方案 A）**。signal bar 只产生 pending；下一根 execution bar **open** 时，用信号周期截至该 open 已收盘的数据重确认；仍有效才按该 bar open 成交；失效记 `SIGNAL_INVALIDATED`/`SIGNAL_EXPIRED`；每 `(instance,symbol,rule)` 最多一个 pending，同向覆盖/反向撤销，不排队。A3 移除 422；A0 旧“不可用”结论仅作历史，不得据此重新 422。典型用法：信号 1m/5m/15m + 执行 15m/30m/60m。 |
| 12 | 重确认“截至执行前已收盘”的等号边界 | **推荐 `signal_close_ts <= execution_bar.ts` 可用，`>` 禁止**。慢执行下同刻收盘的 signal bar 事件在 execution bar 收盘事件之前完成；仍必须用截断视图显式过滤，禁止读取 `(exec_bar.ts, exec_bar.close_ts]` 数据。若 test 实测等号会造成同刻可见性争议，可收紧为 `<`，但需同步改 A2c-E02 与本页；不得放宽到使用 execution bar 收盘数据。 |
| 13 | pending 是否允许跨多根 execution bar 重试 | **不允许**。只等创建后的下一根 execution bar；无 bar/区间结束/换月暂停 → `EXPIRED`/`CANCELLED_ROLL`，不重试、不排队。若未来要 TTL，需另立设计并加队列上限/审计，不在 A2c 顺手做。 |
| 14 | 扫描响应是否新增 `pending_stats` | **新增**（慢执行非空、快执行零值），不参与排序；用于 E12-3-02 可观测与前端展示。旧前端缺省忽略；若实现评估契约成本高，可退为内部 `signal_stats`+证据，但必须保留 test 可断言的审计输出。 |
| 15 | 慢执行真实验收数据范围 | **使用 `backend/data/bars` 离线数据，不需要 CTP/实盘**。至少 3 个品种（rb + TA/MA/i/ni 中至少 2 个）× 至少 3 个慢执行组合（`1m→15m`、`5m→30m`、`15m→60m`）；数据缺失/区间不足记 BLOCKED，不判代码失败；证据含 summary/审计表/重复运行一致。 |
| 10 | A4/R-11.12 是否可与 A0-A3 并行 | **可并行/可先做**；只改报告字段/前端 meta，不改成交/扫描/引擎；A4 完成不关闭批次 3，不使 R-11.9 VD |
| 11 | A2b 去重是否计入 A2 完成门？（2026-12-03 reviewer 问题） | **计入**。A2a 只证明双周期语义；A2b 六域零漂移 + 单一实现静态门禁 + 变异探针全过，A2 才算完成，才可派发 A3。A2b 不是独立优化批，不允许延后到 A3/A5 之后。 |

## 14. 非目标

- **不重写经典 `BacktestEngine` 的撮合/成本/滑点/风控主循环**；不改变 `next_open` 成交语义。
  A1 只抽共享执行机制，A2a 只泛化 `MultiPeriodBacktestEngine` 的 runtime 协议，A2b 只抽内置语义
  编排；均不改经典主循环的事件顺序与结果。
- **A2b 不统一事件轴/信号时机/历史喂入/执行取价来源**：这些是经典与双周期的真实差异，通过注入
  保留；不以「去重」为名把两套事件驱动合成一套。
- **不保留 A2a 的复制实现**：不以注释、未调用方法、兼容开关、`# TODO` 等形式残留；A2b-4 必须
  删除干净，否则 A2 不算完成。
- **不统一 CODE/IR 的换月决策语义**：`RollPolicy` 分腿/仓位上限属经典/内置；CODE 逐仓全平全开、
  IR 引擎事件时钟各自保持；A1 只共享执行机制，不强行统一决策/锚/时点。
- **不把 IR 引擎纳入 A1 共享执行抽取**；IR 只做报告 meta（A4），换月执行另立需求。
- 不改变交易状态机、资金/持仓口径、ownership、多账号 active/retained 规则。
- 不新增异步扫描任务/队列/进度流；不新增扫描结果持久化/历史记录。
- 不扩展扫描到用户策略/IR 规则集（本批仍是内置 TREND_ATR 参数扫描）。
- 不保留单周期扫描双路径/可编辑但无效的执行周期假控件；旧契约同批删除。
- **支持慢执行，但只按方案 A 的受限语义**：`signal<execution` 允许；不排队多个 pending、
  不跨多根 execution bar 重试、不做实盘 pending 队列/撤单重发、不做同 bar 多信号竞价；
  未成交/失效不补单。跨多根 TTL、异步任务化需另立设计。
- **不改变快执行（`signal>=execution`）的既有语义与 A0/A2b 结果**：A2c 慢执行分支不得外溢到
  快执行；不以“统一”为名重写 `MultiPeriodBacktestEngine` 事件轴或 `BacktestBroker` 撮合。
- 不修与本批无关的 P2/UI 债；发现问题记 `NEXT-BATCH`。
- 不 commit/push（除非用户另行明确授权）。

## 15. 生命周期

- **基础版闭环（2026-12-04）**：A0/A1/A2a/A2b/A3/A4/A5 全部 PASS，E12-3-01～05 具备消费条件；
  批次 3 与 R-11.9 可进入 VD 评估，R-11.12 由 product 按自身证据独立回写。证据与已知边界见 §16。
  **该结论只覆盖基础版，不含 2026-12-04 增量慢执行范围**（增量已由下条闭环，整体最终结论为
  DONE/PASS(SIM)）。
- **增量闭环（2026-12-04 已完成）**：A2c（依赖 A2b）→ A3 契约修订（移除慢执行 422）→ A5 提示增量
  全部完成；A2c-E01～E10 全 PASS，慢执行已标 DONE/PASS(SIM)，E12-3-01/02 的慢执行断言已可标 PASS。
  A0/A1/A2a/A2b/A3 基础版历史记录与证据保留，不因增量回改。
- **历史执行期（2026-12-03 起，保留）**：基础版按 A0→A1→A2a→A2b→A3→A4→A5 推进；
  A0 已于 2026-12-03 PASS，A1 放行门为 A0 基线零漂移；A2b 是 A2 完成门、A3 硬前置——均已满足。
- **A0 失败（历史分支，当前不适用）**：停，回 architect/用户；不静默降级 B/C、不先写适配器。
- **A1/A2a/A2b 漂移**：停，保留上一子批六域基线，回 architect 重划；A2b 步骤失败只回滚本步，
  但不得把 A2 标完成或推进 A3。
- **A2b 去重后仍有重复定义/变异探针单侧生效**：停，视为 A2 未完成；不进入 A3。A2a 的复制实现是
  临时产物，不是可交付状态。
- **A2c 失败（停止条件，当前未触发）**：出现未来函数、多 pending 排队、换月/风控被覆盖、快执行漂移 → 停，
  回滚本子批，不进入 A3 增量；不得把慢执行 422 重新加回。
- **A5 完成且 E12-3-01～05 全 PASS（含慢执行增量断言，2026-12-04 已达成）**：批次 3 判交付；
  R-11.9 可评估 VD；R-11.12 可由 product 按自身证据独立回写，但不得据此关闭 R-11.9。
- 本页是批次 3 实现前的唯一设计契约；执行中只允许「删/改未开始子批」，已开始子批不扩范围。
- 批次闭环后：product 将永久教训沉淀到 `docs/agents/{architecture,backend,frontend,test,ui}.md`，
  更新 `current.md`/`product.md`；本页与 `2026-12-execution.md` 一并按生命周期删除（git 历史保留）。

## 16. 完成记录与证据（DONE / PASS(SIM)，2026-12-04）

> 本节是批次 3 的收口记录；历史 §4.0.1（BLOCKED 发现）、§4.0.3（放行门）、§9.2（A0 证据）
> 原样保留，不因收口而删除。真相源仍是代码与运行行为 > 测试 > 本页。

### 16.1 结论与验收证据

**结论**：基础版 A0/A1/A2a/A2b/A3/A4/A5 ＋ 增量 A2c 全部 PASS；E12-3-01～05（含慢执行断言）
具备消费条件。按项目口径记 **DONE / PASS(SIM)**（隔离栈/离线数据/SIM；无真实 CTP/实盘 T3，
不宣称真实实盘验收）。未 commit。增量完成记录见 §16.6。

| 证据项 | 结果 | 来源 |
|---|---|---|
| 后端批次门禁 | **PASS，4080 passed** | `bash scripts/agent/test.sh r0f` |
| 前端类型检查 | **PASS，0 error** | `cd frontend && npx vue-tsc -b` |
| 前端全量单测 | **PASS，103 files / 1076 tests** | `cd frontend && npx vitest run` |
| 受影响 E2E | **PASS** | A5_REPORT 记录 18 passed（`backtest_multitimeframe_scan` 2 + `backtest` 2 + 权限/结算/成本/切换 14） |
| A2b 六域零漂移 | **PASS** | `backend/data/acceptance/202612/batch3/a2b/`：`before.json`、`after_s1..s4.json`、`after.json`、`after_pytest.json` |
| 单一实现静态门禁 | **PASS** | `backend/tests/application/test_shared_mechanism_boundary.py`（AST 方法集合 + `rg`） |
| 变异探针 | **PASS** | 同测试：patch 共享实现后经典/内置输出同时变化，恢复后六域回基线 |
| 真实数据证据 | **PASS** | `a0/`（固定样本 8 例 + 真实 rb、4 次真实换月）、`a2/`、`a3/`、`a4/` |
| UI 真实浏览器复审 | **PASS，0 P0/P1** | `backend/data/acceptance/20261203/batch3-backtest/`（截图 + `A5_REPORT.md`） |
| reviewer | **PASS（只审本批 diff）** | 见 §16.2 已知证据边界 |
| **增量后门禁（2026-12-04）** | **PASS，r0f 4102 passed；前端 0 error + 103 files / 1083 tests** | A2c 增量完成 |
| **A2c 定向 + 真实离线** | **PASS，150 passed；9/9；diffs=0** | `backend/data/acceptance/202612/batch3/a2c/` |
| **增量 UI 复审（两视图/pending）** | **PASS，0 P0/P1，残余 P2** | `backend/data/acceptance/20261204/batch3-backtest/` |

### 16.2 A2b 去重边界与门禁（已实现，A2 完成门已关闭）

- **共享层落位**：A1 执行机制在 `trading/application/roll_execution.py`；A2b 内置经典语义编排在
  `trading/application/builtin_semantics.py`。经典 `BacktestEngine` 与 `BuiltinSignalRuntime`
  改调共享层并删除复制实现，源码只保留一处定义。
- **门禁口径（§9.3 A2-E01～E08）**：
  - AST 断言：`BacktestEngine`/`BuiltinSignalRuntime` 的方法集合不包含
    `_apply_fills/_reduce_instance_position/_record_roll_fill/_adjusted_bar/_atr_of/_roll_symbol/
    _skip_roll/_reject_roll/_derive_verdict/_update_verdicts/_drain_broker_rejections/_record_risk/
    _belongs_to` 等复制方法；
  - `rg` 只允许共享模块命中上述定义；
  - 六域 D1-D6（指标/权益/成交/换月/成本/运行语义）Decimal 字符串逐位相等，不设容差；
  - 变异探针必须双侧同时变化（只一侧变化即判失败）；
  - CODE/IR 不接入内置协调器：CODE 保持逐仓全平全开/事件价/事件时钟，IR 引擎保持自有语义。
- **已知证据边界（reviewer 存疑，接受并记录）**：A2b 六域 `before → after` 的零漂移由**证据目录外部
  比对**完成（`a2b/` 下 `before.json` 对 `after_s*.json`/`after_pytest.json`，按 `diff_payload`
  只比较业务区块）；仓库内 `test_multiperiod_equivalence.py` 冻结的是 `business_digest` 摘要
  （`six_domain_sha256`），**只能防回退，不能单独证明每次重构前后零漂移**。因此“零漂移”结论依赖
  证据目录全量文件与外部比对记录；后续重跑须保留 before/after 全量文件，不得用摘要替代。此边界
  是已知证据限制，不作为代码缺陷；若未来要求仓内自证，需新增可提交的 before/after 基线机制。

### 16.3 契约最终口径

- **`SCAN_SIGNAL_INTERVAL_INVALID`（本次补入 §5.3）**：信号周期不在允许集合/无法解析 → 422；
  单个或多个非法值均 fail-closed，不静默丢弃。
- **`signal<execution`（历史 422 口径已被 A2c 覆盖；2026-12-04 已完成）**：基础版预检阶段曾 422
  `SCAN_EXECUTION_INTERVAL_INVALID` fail-closed，A2 运行时以信号收盘为成交下限拒绝未来函数，
  **基础版不实现 pending/排队/慢执行**——以上仅保留为基础版历史记录。**2026-12-04 方案 A 已裁决
  并实现**：A2c pending + execution open 截断重确认已上线，A3 已移除 422；`signal<execution` 现为合法组合，
  不得据此回退为 422。 
- **扫描契约**：删除旧 `interval`、旧响应形状与旧 `grid_scan` 双入口；`signal_intervals[]` +
  单值 `execution_interval` 真实参与成交；候选线性、稳定排序、可复现；0 成功 422，部分失败
  200 + `partial=true`。
- **前端**：`features/backtest` 为唯一扫描/meta 入口；旧 `lib/backtest_scan.ts` 与旧断言/提示
  同批删除，无可编辑但无效的执行周期控件。

### 16.4 残余/非目标与交接

- **慢执行 pending（受限方案 A）已实现**（2026-12-04 A2c）；异步扫描/任务化、扫描结果持久化、
  用户策略/IR 规则扫描、多 pending 排队/跨多根 TTL 仍为非目标。
- **真实数据已知边界**：离线数据 rb/TA/MA × 3 慢执行组合 9/9，但仅 2025-09 单月；`CANCELLED_ROLL`
  真实样本缺失（固定样本覆盖）；A2b 零漂移由证据目录外部比对（见 §16.2），均为已知证据边界，
  不作为代码缺陷。真实数据仍以 rb 为主，其他品种夜盘/缺口/换月顺序未扩展。
- 信号周期规范化按**分钟升序**（A3 报告边界 1 已按设计硬约束实现）；如产品要求保留输入顺序，
  需同步修改本页与 E12-3-02，否则验收冲突。
- `current.md`/`backlog.md`/`product.md` 的状态回写由 **product** 负责，本页与
  `2026-12-execution.md` 不代改；product 沉淀永久教训后，本页与执行计划按生命周期删除（git 历史保留）。

### 16.5 证据路径

- 后端：`backend/data/acceptance/202612/batch3/{a0,a1,a2,a2b,a2c,a3,a4}/`（gitignored）；
  增量证据 `a2c/`（`A2C_REPORT.md`、`summary.json`、`pending_audit.jsonl`、`before_after_diff.txt`、
  `pytest.log`、`ruff.log`、`mypy.log`、`env.json`）。
- UI：基础版 `backend/data/acceptance/20261203/batch3-backtest/`；增量两视图
  `backend/data/acceptance/20261204/batch3-backtest/`（扫描视图扫描/慢执行/预检 + 报告 meta 视图
  新/旧报告 + 760/1440 断点，真实 Chromium）。
- 复现入口：`bash scripts/agent/test.sh r0f`；`cd frontend && npx vue-tsc -b && npx vitest run`；
  `bash scripts/test/run_e2e.sh npx playwright test tests/e2e/backtest_multitimeframe_scan.spec.ts`；
  `pytest tests/application/test_shared_mechanism_boundary.py -q`；
  `pytest tests/application/test_pending_state_machine.py tests/application/test_pending_execution.py -q`。

### 16.6 A2c 增量完成记录（2026-12-04，DONE / PASS(SIM)）

**结论**：A2c-E01～E10 全 PASS；快执行 `signal>=execution` 对 A2b `before.json` 六域 `diffs=0`；
A3 已移除 `signal<execution` 422 并接入慢执行；A5 已增加慢执行提示与 `pending_stats` 展示。
批次 3 整体记 **DONE / PASS(SIM)**（离线数据/隔离栈；**不是实盘、无 CTP**，不宣称真实实盘验收）。

**实现落点（工作区，未 commit）**

- `trading/application/pending_execution.py`（新增）：`PendingBook`/`PendingIntent`/`SignalIntent`，
  唯一键状态机、同向覆盖/反向撤销、终态不可变、换月取消、过期、逐笔审计与统计。
- `builtin_signal_runtime.py`：慢执行 signal 先入队；execution open 按 `created_ts <= exec_bar.ts` 入册；
  `_confirmation_cutoff = bar.ts` + 显式截断视图；换月先取消；确认后按 open 提交。
- `strategy.py`：`SignalGenerator.confirm_pending` 默认 fail-closed；`TrendATRGenerator` 实现“趋势仍成立/
  ATR 止损仍触及”。
- `strategy_backtest.py`：装配向 runtime 注入 execution interval；区间结束 finalize；结果携带
  `pending_audit/pending_stats`。
- `scan_service.py`：移除慢执行 422；慢执行前序覆盖 422 `SCAN_DATA_MISSING(cycle=confirmation)`；
  候选行/响应 `pending_stats`。`router/backtest.py` 契约文案更新。

**验收证据**

| 证据项 | 结果 | 来源 |
|---|---|---|
| A2c-E01～E10 | **全 PASS** | `a2c/A2C_REPORT.md` §3 |
| A2c 定向 pytest | **150 passed** | `a2c/pytest.log` |
| 快执行零漂移 | **diffs=0** | `a2c/before_after_diff.txt` / `.json` |
| 真实离线数据 | **9/9 组合，created_total=1704** | `a2c/summary.json`、`pending_audit.jsonl` |
| ruff / mypy | **PASS** | `a2c/ruff.log`、`a2c/mypy.log` |
| 批次门禁 | **r0f 4102 passed** | 增量完成后门禁 |
| 前端 | **0 error + 103 files / 1083 tests** | `vue-tsc -b` / `vitest run` |
| UI 复审 | **两视图 0 P0/P1，残余 P2** | `backend/data/acceptance/20261204/batch3-backtest/` |
| reviewer | **PASS（只审 A2c+A3 增量 diff，≤2 轮）** | 本批评审记录 |

**A5 前端两视图与 pending（2026-12-04 增量）**

- **扫描视图**：多信号周期 + 单执行周期表单；慢执行提示「会等下一根执行 bar 并按 open 重确认」可见且
  **不阻断提交**；预检缺数据提示；结果两周期标注 + `pending_stats`（创建/确认/成交/失效/过期/覆盖/撤销）
  与失败列表。
- **报告 meta 视图**：新报告执行/信号/换月三态；旧报告「不适用（历史任务未记录）」fallback；无未解释 `-`/`0`。
- **UI 复审**：真实 Chromium 覆盖 760/1280/1440 断点、扫描/慢执行/预检/报告新旧的截图；0 P0/P1，
  **残余 P2 记 NEXT-BATCH，不阻断本批**（不在本批顺手修 P2）。

**已知证据边界（不冒充、不判代码失败）**

1. **非实盘/无 CTP**：真实离线验收读 `backend/data/bars`，全程离线，不接 CTP/SimNow/网络；记 PASS(SIM)。
2. **`CANCELLED_ROLL` 真实样本缺失**：真实样本 `cancelled_roll=0`（2025-09 区间无触发换月的 pending），
   由固定样本 `test_roll_cancels_pending_before_confirmation` 覆盖，已在 `A2C_REPORT.md` 注明。
3. **A2b 零漂移外部证据**：A2b `before → after` 由 `a2b/` 证据目录外部比对（`diff_payload`），仓库内
   `test_multiperiod_equivalence.py` 冻结的是 `business_digest` 摘要，只能防回退；该边界继续保留（§16.2）。
4. **真实数据范围**：仅 2025-09 单月；更长区间/更多品种换月 pending 取消待后续扩展，不作为本次失败。

**交接**：批次 3 已闭环，**下一批仍为批次 4（保护单 R-08 + R-12 收口）**，可独立开会话执行；
本增量不改变 `current.md`/`backlog.md`/`product.md`，状态回写由 product 负责。未 commit。

## 17. A2c 慢执行 pending/revalidation（2026-12-04 增量设计，已实现）

> 本节是 2026-12-04 用户裁决**方案 A** 的唯一详细设计。它覆盖基础版“`signal<execution` 一律
> 422”的口径，但**不修改** A0/A1/A2a/A2b 的历史结论与证据。实现落点、模块命名由实现角色裁决，
> 本节只定契约、状态、优先级、失败路径与验收。**2026-12-04 已按本节实现并通过 A2c-E01～E10，
> 完成记录见 §16.6。**

### 17.1 背景与目标（一句话）

让 `signal < execution`（执行周期更粗）合法：信号只在 signal bar 登记 pending intent，到下一根
execution bar **open** 时用截至该 open 已收盘的 signal 数据重新确认，仍有效才按该 bar open 成交；
失效/过期/覆盖/反向全部显式记录，**不排队、不重试、不使用未来数据**。

### 17.2 适用范围与不变量

- 仅用于**内置 TREND_ATR 参数扫描**（本批）；CODE/IR 不接入 pending，不改变其语义。
- `signal >= execution` 走基础版原路径：signal bar 收盘产生订单，下一根 execution bar open 撮合；
  A2c 不得插入 pending 或改变成交/事件顺序，A0/A2b 六域逐位不变（INV-B3-27）。
- 不变量：INV-B3-20～28（§3）；本节补充的可检验条件：
  - **S1 单 pending**：`(instance_id, symbol, rule_id)` 唯一，任一时刻至多 1 个非终态 pending。
  - **S2 决策截断**：`confirmation_input_ts = max(signal_close_ts) <= exec_bar.ts`；
    任何 `signal_close_ts > exec_bar.ts` 的 bar 不得进入重确认视图。
  - **S3 成交价**：慢执行成交价只能是 `exec_bar.open` 经成本模型滑点；不得用 close/high/low 定价。
  - **S4 不重试**：同一 pending 只处理一根 execution bar；终态后不得复活。
  - **S5 可观测**：每个 pending 至少一条审计行（创建/终态/原因），进入 `signal_stats` 与证据。
  - **S6 扫描隔离**：候选独立 runtime/portfolio/broker；pending 不跨候选、不写 DB/ownership。

### 17.3 pending 键与数据结构（契约，不限定文件名）

| 字段 | 含义 | 约束 |
|---|---|---|
| `pending_key` | `(instance_id, symbol, rule_id)` | 唯一；**不含方向**，方向变化用覆盖/撤销表达 |
| `rule_id` | 产生意图的规则标识 | 内置固定 `trend_atr`；用户/IR 未来另定，本批不接入 |
| `signal_id` | 原信号确定性 ID | 重确认/下单幂等键，必须复用 |
| `created_ts` | signal bar 收盘时间 | `bar.ts + signal_interval` |
| `created_bar_ts` | 产生 pending 的 signal bar 起点 | 审计用 |
| `direction` | LONG/SHORT | 与 pending 意图一致 |
| `intent` | OPEN/CLOSE（或规则语义） | 内置由信号 reason/持仓状态判定 |
| `stop_loss/take_profit/trailing_*` | 信号快照 | 原样保留，确认时重算/复用 |
| `status` | 状态机（§17.4） | 终态不可变 |
| `reason` | 终态原因/规则原因 | 必填：失效/过期/风控/换月等 |
| `confirmation_input_ts` | 重确认最后一根 signal bar 的 close_ts | 必须 `<= exec_bar.ts` |
| `decision_bar_ts` | 实际决策的 execution bar open 时点 | 只允许创建后的第一根 |
| `fill_ts/fill_price` | 成交时点/价格 | 仅 FILLED 有；价格=exec open±滑点 |

### 17.4 pending 状态机

| 当前 | 事件 | 下一状态 | 副作用/记录 |
|---|---|---|---|
| — | signal bar 产生信号，无同键 pending | `PENDING` | 登记 intent；**不报单、不做 sizing** |
| PENDING | 同键同向新信号 | 旧 `SUPERSEDED`，新 `PENDING` | 旧审计行写新 signal_id；仍仅 1 个 pending |
| PENDING | 同键反向新信号 | 旧 `CANCELLED_REVERSE`，新 `PENDING`（反向） | 旧不成交；新等下一根执行 bar |
| PENDING | 下一根 execution bar open，重确认条件仍成立 | `CONFIRMED` | 构造截断历史；准备 pipeline |
| CONFIRMED | 组合预检/sizing/风控通过并提交 | `FILLED` | 按 exec open 成交；写 trade/order/pending 审计 |
| CONFIRMED | 风控/保证金/反向持仓/归属拒绝 | `RISK_REJECTED`/`REJECTED` | 零成交；风险事件落库；不重试 |
| PENDING/CONFIRMED | 重确认条件消失或方向反转 | `INVALIDATED` | 不提交；原因 `SIGNAL_INVALIDATED` |
| PENDING | 换月先于确认且合约不一致/换月暂停 | `CANCELLED_ROLL` | 不跨合约重映射 |
| PENDING | 下一根执行 bar 不存在/区间结束/数据缺口 | `EXPIRED` | 原因 `SIGNAL_EXPIRED`；不重试 |
| 任一终态 | 再次尝试转移 | 不允许 | 幂等返回原终态；不得重复成交 |

**状态命名与原因**：对外错误/统计至少区分 `PENDING / CONFIRMED / FILLED / INVALIDATED /
EXPIRED / SUPERSEDED / CANCELLED_REVERSE / CANCELLED_ROLL / RISK_REJECTED / REJECTED`。
`SIGNAL_INVALIDATED`/`SIGNAL_EXPIRED` 是原因码，不得与状态混用。

### 17.5 处理时序与优先级（同一 execution bar open）

固定顺序，前一步失败/终结即不再进入后一步：

1. **交易日切换**：今昨仓迁移（引擎既有；先于一切）。
2. **换月**：`process_rolls` 先执行；换月内部会 `cancel_pending(symbol)` 撤 broker 挂单。
   - pending 合约与换月后执行 bar 合约不一致 → `CANCELLED_ROLL`；不跨合约迁移。
   - 换月暂停（`roll_pause_bars`）期间不确认该品种 pending → `EXPIRED`（或保持到暂停结束？
     **默认只等下一根执行 bar，暂停即过期**；见 §17.15 #3）。
3. **信号重确认**：用 `S2` 截断视图重跑规则条件；不成立 → `INVALIDATED`。
4. **风控/组合净敞口**：`SignalPipeline` 的组合预检、sizing、`RiskEngine`；拒绝 → `RISK_REJECTED`。
5. **ownership/实例归属**：实例存在、symbol 属于该实例 universe、pending key 属于该实例；
   不符 → `REJECTED`。扫描**不写** ownership，不同实例不得抢占同一 pending。
6. **下单与撮合**：`submit` 后由 `BacktestBroker.on_bar(exec_bar)` 按 open 成交；记 `FILLED`。

**冲突裁决优先级**：换月 > 风控 > ownership > 信号覆盖/反向（覆盖只发生在 signal 阶段，
不参与 execution open 的裁决）。即：换月取消优先于任何 pending；风控拒绝不可被“信号仍有效”
覆盖；ownership 不符不得下单。

### 17.6 多信号覆盖/反向

- **覆盖发生在 signal bar 阶段**，不在 execution open 阶段排队：
  - 同键同向新信号：旧 `SUPERSEDED`，新 `PENDING`；旧不成交。
  - 同键反向新信号：旧 `CANCELLED_REVERSE`，新反向 `PENDING`；旧不成交。
- 反向信号在 execution open 只做“确认/失效”，**不现场反手**；反手必须由新的 signal bar 建立
  pending，避免用执行 bar 信息生成新意图。
- 多规则/多周期：
  - 同一候选只有一个 signal interval，因此同候选内不会因不同信号周期重复 pending；
  - 不同 `rule_id` 可有各自 pending，但同一实例/symbol 的下单仍由组合净敞口与风控裁决；
  - 扫描不同候选完全隔离，禁止跨候选共享 pending。
- 覆盖/撤销必须写审计：旧 pending 的 `signal_id`、新 `signal_id`、原因、时间戳。

### 17.7 重确认语义（内置 TREND_ATR，最小可验收定义）

重确认不是“在最新 bar 上重新等一次交叉”，而是**对 pending 的规则条件在截断数据上重新求值**：

- **开仓 pending（SMA 金叉/死叉）**：截至最后一根已收盘 signal bar，计算
  `fast_sma/slow_sma`；`fast > slow` 对应 LONG，`fast < slow` 对应 SHORT。
  仅当方向仍等于 pending.direction 时确认；相等/穿越消失 → `INVALIDATED`。
- **止损/平仓 pending（ATR 止损）**：要求原持仓仍存在，且截断视图最后一根 signal bar 的
  low/high 仍触及止损价（与生成器同口径、同容差）；否则 `INVALIDATED`。
- **反向 pending**：按反向方向的条件重新求值；不得使用 execution bar 的 high/low/close。
- **数据不足**：截断历史长度不足 `slow_window + 1` 或 ATR 不可计算 → `EXPIRED`
  （原因 `SIGNAL_EXPIRED`），不得用不足历史“猜”方向。
- 规则条件的具体实现由实现角色裁决；但必须满足 S1/S2/S3/S4，并有 A2c-E02/E05 用例覆盖
  确认/失效/覆盖/反向四个分支。

### 17.8 过期与重试

- pending 只等待**创建后的第一根** execution bar（`bar.ts >= created_ts` 且为该序列下一根）。
  该 bar 缺失、区间结束、换月暂停/合约切换 → `EXPIRED`/`CANCELLED_ROLL`。
- **不跨多根重试**：不允许把 pending 留到第二根、第三根 execution bar 再确认；不允许同一键
  排队多个 pending。若要 TTL/重试，必须另立设计（队列上限、审计、风控口径）。
- **不补单**：确认失败/成交失败后不自动重发；下一根 signal bar 产生新信号时按新 pending 处理。
- 扫描请求本身无副作用，可整体重试；重试产生相同结果/相同 pending 计数（INV-B3-28）。

### 17.9 无未来函数证明与证据（硬要求）

**定义**：`decision_cutoff = execution_bar.ts`（open 时点）；
`confirmation_view = {signal bars | close_ts <= decision_cutoff}`。
即使 runtime 内存中已有 `(exec_bar.ts, exec_bar.close_ts]` 的 signal bars，也不得进入视图。

**必须提供的证据**：

1. **逐笔审计行**：`signal_id, created_ts, decision_bar_ts, confirmation_input_ts,
   exec_bar_open, fill_ts, fill_price, status, reason`；断言
   `confirmation_input_ts <= decision_bar_ts`、`fill_ts >= created_ts`、
   `fill_price == exec_bar_open ± 成本模型滑点`。
2. **手写样本**：1m signal + 15m execution；在 `exec_bar.ts` 之后构造反向/止损信号，
   断言其不影响本 bar open 决策；下一根 execution bar 才体现。
3. **变异探针**：把 `decision_cutoff` 改为 `exec_bar.close_ts`（即读取执行 bar 收盘数据）或把
   截断视图换成全量历史，A2c-E02 必须失败；恢复后通过。
4. **快执行对照**：同一数据 `signal>=execution` 回放 A2b `before.json`，六域 `diff == []`；
   快执行路径无 pending 审计行。
5. **真实离线数据**：多品种多周期慢执行 summary + 抽样逐笔审计（§17.13）。

### 17.10 影响面与实现落点（文件名为建议）

| 文件/模块 | 处理 | 约束 |
|---|---|---|
| `trading/application/pending_execution.py`（建议） | 新增 | pending 状态机/键唯一/覆盖撤销/过期/审计；只依赖 domain/DTOS，不反向 import engine |
| `trading/application/builtin_signal_runtime.py` | 改（A2c） | signal bar 登记 pending；`on_execution_bar` 在 `broker.on_bar` 前重确认；快执行分支不动 |
| `trading/application/strategy_backtest.py` | 改（最小） | 传递 execution bar/open 与慢执行标志；事件轴与同 ts 顺序不变 |
| `trading/application/scan_service.py` | 改（A3 增量） | 移除慢执行 422；慢执行前序数据覆盖；响应 `pending_stats` |
| `trading/router/backtest.py` | 不改模型/仅契约说明 | `ScanRequest` 字段不变；错误码语义收缩 |
| `frontend/src/features/backtest/*` + `BacktestView.vue` | 改（A5 增量） | 慢执行提示、`pending_stats` 展示；不得阻断提交 |
| 后端测试 | 新增 | `test_pending_execution.py`/`test_pending_state_machine.py`/`test_scan_slow_execution.py`/`test_scan_slow_execution_real_data.py` |
| 前端测试 | 改/新增 | `backtest_scan.spec.ts` 慢执行提示；E2E `backtest_multitimeframe_scan.spec.ts` |

### 17.11 失败路径（A2c 专表，fail-closed 优先）

| 步骤 | 失败 | 行为 |
|---|---|---|
| 登记 pending | 同键已有非终态 pending | 同向覆盖/反向撤销（§17.6），不报错、不排队；审计 |
| 重确认 | 截断历史不足/ATR 不可算 | `EXPIRED`，不成交；原因 `SIGNAL_EXPIRED` |
| 重确认 | 条件消失/方向反转 | `INVALIDATED`，不成交；原因 `SIGNAL_INVALIDATED` |
| 重确认 | 读到 `close_ts > exec_bar.ts` 数据 | **禁止**；实现必须 fail-closed（测试探针失败），不得静默使用 |
| 换月 | 合约不一致/暂停 | `CANCELLED_ROLL`；不跨合约、不按新合约成交 |
| 风控 | 拒绝/保证金不足/反向持仓 | `RISK_REJECTED`/`REJECTED`；零订单；风险事件落库 |
| 归属 | 实例/品种不匹配 | `REJECTED`；零订单 |
| 撮合 | broker 拒单/未成交 | 终态 `REJECTED`/`EXPIRED`（按原因）；不重试 |
| 数据 | 下一根执行 bar 缺失 | `EXPIRED`；不跨根等待 |
| 重复 | 同 pending 重复确认/撮合 | 幂等返回终态；不得重复成交 |
| 快执行回归 | A2b `before.json` 任一差异 | **停**；回滚 A2c，不进入 A3 |

### 17.12 验收与测试矩阵

- 后端：A2c-E01～E10（§9.4，**2026-12-04 全 PASS**）；前端 E12-3-01（慢执行提示）与
  E12-3-02（慢执行扫描/无未来函数，**已完成**）。
- 证据：`backend/data/acceptance/202612/batch3/a2c/`（`A2C_REPORT.md`、`summary.json`、
  `pending_audit.jsonl`、`before_after_diff.txt`、`pytest.log`、`ruff.log`、`mypy.log`、`env.json`）。
- 门禁：A2b `before.json` 零漂移（`diffs=0`）+ `r0f` 4102 passed + reviewer 只审 A2c/A3 增量 diff
  （≤2 轮，已 PASS）。

### 17.13 真实离线数据验收（不需要 CTP/实盘；2026-12-04 已执行）

- **数据源**：`backend/data/bars/{1m,3m,5m,15m,30m,60m,4h,day}`；当前 86 个品种/周期，
  单文件 parquet，`load_bars` 现有入口；**全程离线**，不依赖 CTP/SimNow/网络。
- **建议品种**：`rb`（黑色，已验证真实换月）+ `TA`/`MA`（化工）+ `i`/`ni`（黑色/有色）；
  至少 3 个品种、覆盖不同交易所/夜盘。缺失品种记 BLOCKED，不判代码失败。
- **建议组合**：
  - 慢执行：`1m→15m`、`5m→30m`、`15m→60m`；
  - 对照快执行：`15m→5m`、`60m→15m`（回放 A2b 基线）。
- **日期**：优先 `2025-01-01`～`2025-11-30`（A0 已验证 rb 含 4 次真实换月）；其他品种按实际
  数据裁剪并记录起止/根数；区间不足 2 根记 BLOCKED。
- **建议命令**：
  - `pytest tests/application/test_scan_slow_execution_real_data.py -q`
  - `pytest tests/application/test_scan_slow_execution.py tests/processes/test_backtest_router.py -q`
  - `pytest tests/application/test_multiperiod_equivalence.py -q`
  - `bash scripts/agent/test.sh r0f`
- **证据要求**：
  1. `summary.json`：每品种/信号/执行/日期的 bar 数、起止、候选数、`pending_stats`、成交数、耗时；
  2. `pending_audit.jsonl`：抽样逐笔（至少覆盖 FILLED/INVALIDATED/EXPIRED/SUPERSEDED/
     CANCELLED_REVERSE 各 1 条；若真实数据未触发某状态，用固定样本补并注明）；
  3. 重复运行两次的 `results`/`pending_stats` 字符串一致；
  4. 数据缺失/区间不足的 BLOCKED 清单与原因，不得用合成数据冒充真实数据 PASS；
  5. 命令、退出码、日志、数据文件 hash 落盘。

**实际结果（2026-12-04）**：`rb`/`TA`/`MA` × `1m→15m`/`5m→30m`/`15m→60m` **9/9 成功**，
`created_total=1704`，`blocked=[]`，区间 `2025-09-01`～`2025-09-30`；46 条抽样审计覆盖 7 类状态
（FILLED/SUPERSEDED/INVALIDATED/RISK_REJECTED/CANCELLED_REVERSE/EXPIRED/REJECTED）；
`CANCELLED_ROLL` 真实样本未触发（`cancelled_roll=0`，固定样本覆盖，不冒充真实数据）。
全程离线，**不接 CTP、不是实盘**；证据 `a2c/summary.json`、`a2c/pending_audit.jsonl`。

### 17.14 非目标（A2c 增量）

- 不做实盘 pending 队列/撤单重发/盘中重试；不改变实盘策略实例/ownership/订单状态机。
- 不做多 pending 排队、跨多根执行 bar 的 TTL、同 bar 多信号竞价/优先级排序。
- 不把 CODE/IR 接入 pending；不改变 CODE 逐仓全平全开/事件价/事件时钟与 IR 引擎。
- 不重写 `MultiPeriodBacktestEngine` 事件轴、`BacktestBroker` 撮合/成本/滑点；不改变
  `signal>=execution` 的既有成交语义。
- 不做异步扫描/任务化/结果持久化；不新增数据库迁移。
- 不 commit/push（用户未授权）。

### 17.15 待确认（A2c 专项，附默认）

| # | 问题 | 推荐默认 |
|---|---|---|
| 1 | 重确认的等号边界：`signal_close_ts == exec_bar.ts` 是否可用？ | **可用**（慢执行下该 signal 事件已在执行 bar 事件前完成）；实现必须用显式截断视图，禁止 `(exec_bar.ts, exec_bar.close_ts]`。若 test 认为同刻可见性有争议，可收紧为 `<`，需同步改 A2c-E02。 |
| 2 | 重确认是“重新等交叉”还是“趋势条件仍成立”？ | **趋势条件仍成立**（§17.7）；否则交叉类策略在慢执行下几乎必然失效，违背需求本意。规则条件由策略 runtime 实现。 |
| 3 | 换月暂停期间 pending 是否保留到暂停结束？ | **默认不保留**：只等下一根 execution bar，暂停即 `EXPIRED`；若产品希望保留，需新增“暂停等待”状态与上限，另立设计。 |
| 4 | 慢执行扫描结果是否必须展示 `pending_stats`？ | **必须可观测**；API 字段 + 前端展示为默认；若实现评估成本高，至少保留内部 `signal_stats` 与证据，但 E12-3-02 仍需可断言。 |
| 5 | 真实离线数据品种/组合是否足够？ | **rb + 至少 2 个其他品种 × 3 个慢执行组合**；数据缺失 BLOCKED，不判代码失败；不要求 CTP/实盘。 |
