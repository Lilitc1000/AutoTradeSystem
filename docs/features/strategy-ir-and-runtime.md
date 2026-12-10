# STRATEGY_PLAN / Strategy IR v1 与多周期多品种运行时（B8 设计页）

> **状态（2026-11-20）**：设计已按 B8-A～E 实现并提交（`3a38a4f`/`f3d446b`/`1254c62`/`62d5279`/`06f3055`/`06c7c50`/`d8f5f8c`/`6c8eb37`）；**R-23.1/23.5/23.6/23.7/23.8 `VERIFIED_DONE`，R-23.2/23.3/23.4 `PARTIAL`（R-23.3 仅 LIVE 子段 BLOCKED，LIVE 需用户书面决定；证据缺口见 `requirements/current.md §7.1.4`）**。**2026-11-20 R-23.4 补两个 T3 PASS**：手工平到 0 释放 ownership（`20261120/r234-limited`，`ce550b6` 基线）与外部持仓不接管（`20261120/r234-external`，恢复保护期 `RECOVERY_OPEN_BLOCKED` 阻断、实例零订单/零 ownership）；**换月 T1 探针发现 CLOSE 报单合约/价格/回填一致性问题，修复补丁仅在 `git stash@{0}`（未提交/未验收），账号隔离 BLOCKED**，故 R-23.4 仍 `PARTIAL`；**R-23.2 真实网络断线 BLOCKED**。本页保留为契约源，不是需求状态账本。
> **范围**：R-23（多周期多规则）重写为 **STRATEGY_PLAN + Strategy IR v1 / CODE**，并覆盖 R-11.9（多周期扫描/报告映射）的承接部分。
> **当前扫描口径**：参数扫描支持策略最新版本为 `IR` 或 `CODE` 且 `runnable`。CODE 扫描参数由该版本 `params_schema` 动态生成（仅 int 字段），候选 = 信号周期 × 网格；IR 扫描为 **int-only 参数网格**，候选 = 网格组合（不乘信号周期），品种/信号/执行周期以版本 PLAN 冻结（请求不一致 422 `SCAN_PLAN_MISMATCH`），网格被 `rule.params` 覆盖 422 `SCAN_PARAM_SHADOWED`；IR 在 `backtest_worker` 内直接执行 `IrBacktestEngine`、不走 bwrap、不复权（固定 `roll_adjust=none`，响应/页面无复权字段）。网格值为整数并按 schema `min`/`max` 校验，上限 ≤2 参数、单参数 ≤20、候选 ≤100。
> **口径替代声明（2026-11-15 用户指令）**：本设计**替代** R-23 冻结口径中的「每条规则 = context → trigger 二段式」。
> 新口径为「**规则 = 多周期条件表达式树 + 命名状态机 + 动作 + 执行/冷却**」；原 context→trigger 的语义
> 由「条件叶子显式 `tf` + `evaluate_on` 评估时点」表达，不再有固定的 context/trigger 两级结构。
> 该替代改变的是**配置形态与运行时模型**，不改变 R-23 的实质验收语义（多周期、每周期独立指标、只用闭合 bar、
> 持仓归属、默认不反手/不叠加/不接管外部、重启/手工平仓/多账号隔离、15m→3m 与 1h→15m 样例）。
> **基线事实（以当前代码为准）**：
> - `strategy_sdk.py`：`Strategy + Context`，回调 `on_bar`，`ctx.history/sma/atr/position/buy/sell/close/save_state`；
>   导入白名单 + AST 校验；`Context._runtime` 仍可被用户代码触达（B8-C 需收口）。
> - `strategy_runtime.py`：单实例运行内核；`final` 水位去重、PENDING 挂起、gap 校验、恢复只允许保护性平仓；
>   `state` 是**实例级单一 dict**，未按 symbol/rule 隔离。当前策略仅以 `IR` / `CODE` 运行时执行。
> - `strategy_versions` 的历史 `code` 只读留存；当前策略类型为 `IR` / `CODE`，默认策略是普通 `CODE` 用户策略。
> - `strategy_backtest.py`：`MultiPeriodBacktestEngine` 已支持「多信号周期 + 独立执行周期」，所有信号周期共用
>   同一策略代码/state；同 `close_ts` 先执行 bar 成交、再信号回调；信号订单在下一根执行 bar 开盘成交。
> - `backtest_service.py`：用户策略订阅 = `symbols × signal_intervals`；执行周期独立；报告 `config` 含
>   `signal_intervals/execution_interval`，无规则/时间线。
> - 数据：`backend/data/bars/` 已有 `1m/3m/5m/15m/30m/60m/4h/day`；`build_intervals.py` 从 1m 聚合；
>   部分品种分钟历史存在源限制缺口（bb/wr/RS/fb 等，见 `backend.md`）。
> - DB：`strategy_versions` 已有 `params/code/code_hash/params_schema`（code nullable）；`strategy_instances`
>   已有 `subscriptions/state/risk_limits/account_id/last_bar_ts`；`strategy_pending_signals` 的 PENDING 语义是
>   「final 后不可交易挂起」，与「下一根执行开盘」不是同一语义；migration head = `b7d2e3f4a5b6`。
> - 需求状态以 `docs/features/requirements/current.md`（v2 FROZEN 2026-11-14）为准；**R-23.1/23.5/23.6/23.7/23.8 `VERIFIED_DONE`，R-23.2/23.3/23.4 `PARTIAL`（R-23.3 仅 LIVE 子段 BLOCKED）**；R-23.5 的 T3 证据为真实 bwrap + 生产 supervisor + 总线替身零 `trade.order`/零 intent（4 passed）。**2026-11-20**：R-23.4 手工平到 0/外部不接管 T3 PASS；换月问题（CLOSE 合约/价格/回填）修复在 `git stash@{0}` 未提交；账号隔离、R-23.2 真实网络断线 BLOCKED。
> **本页不修改 `current.md`**；R-23 拆分建议见 §16，由 product 在 B8 派发前冻结 delta、验收后回写。

## 1. 背景与目标

一句话：把「一个策略只能写一段 `on_bar` 代码、所有周期共享一份状态」升级为
「**一个策略版本 = 一份可编译、可版本化、可观测的 Strategy IR（多规则 × 多品种 × 多周期）**」，
使回测与实盘共用同一份 IR、同一事件运行时、同一 OrderIntent/风控出口，并让持仓归属、状态迁移、
执行延迟与取消行为在生产上可解释。

现状与目标的差距：

- 无法表达「同品种多规则、每规则独立指标/状态」：`StrategyRuntime.state` 与 `StrategyInstance.positions`
  是实例级，多个信号周期共用一个 `on_bar` 上下文。
- 无持仓归属：`SignalPipeline` 按组合净敞口裁决，无法回答「这笔持仓由哪条规则持有、何时释放」。
- 无执行语义层：信号 bar 收盘与执行时点混在一起；实盘 PENDING 以同一周期下一根 final 执行，
  与「下一根执行周期开盘」不一致；无「执行开盘未到/失效/行情异常即取消」的显式状态机。
- 无可观测状态：只有 `strategy_logs` 与实例级 `state` JSONB，前端无法展示每品种/每规则的阶段、
  状态机、冷却、归属与最近事件。
- 用户代码是唯一扩展方式：无声明式规则、无编译校验、无法在前端结构化编辑（R-24 只解决了新建入口）；
  自定义代码也没有统一的策略说明（PLAN），UI/报告/监控只能靠代码与日志猜测。

目标：

1. 定义 **Strategy IR v1** 的稳定契约（schema_version、rules、universe、conditions、state machine、
   stages 预设、actions、execution、cooldown、params/schema）。
2. 定义**多周期多品种运行时**：事件排序、只用闭合 bar、每品种独立状态、持仓归属、去重、断线恢复、
   无未来函数。
3. 定义**执行语义**：trigger ≠ execution；pending 只活到下一根执行周期开盘；未到/失效/行情异常立即取消，
   不设多根 TTL、不追价、不静默顺延。
4. 定义**自定义代码与 STRATEGY_PLAN**：自定义代码必须声明 STRATEGY_PLAN；PLAN 不参与执行，只服务
   UI/报告/监控；自定义代码走当前 SDK（`strategy_sdk`），只经 OrderIntent/风控出口；禁止直接改持仓/网络/文件。
5. 定义**可观测性**：状态事件 schema、Redis 当前态、DB 状态迁移历史、API、回测时间线、未声明显示；
   报告与监控以 PLAN 为展示骨架，但不得据 PLAN 推断交易语义。
6. 定义**数据模型/迁移/版本兼容**：策略版本 PLAN/IR、实例 per-symbol state、状态事件；取消旧 pending
   双表与旧运行时兼容层，历史回测只读保留。
7. 划定**前端/后端/UI 契约边界**，给出 B8 分批与可执行验收矩阵。
8. 明确**非目标**：原始状态机画布、跨品种净额、期权多腿、HFT。

## 2. 术语与关键决策

| 术语 | 定义 |
|---|---|
| Strategy IR | 策略版本的声明式中间表示（JSON），`schema_version=1`；**仅 `IR` kind** 可编译为内部 RuleProgram 并参与执行。 |
| STRATEGY_PLAN | 策略版本的展示/报告/监控契约（JSON），`schema_version=1`；所有新版本必填；**不参与执行**，运行时不得据其产生信号。 |
| Rule | IR 内一条规则：`id` + `symbols` + `timeframes` + `evaluate_on` + `conditions` + 可选 `state_machine` + `actions` + `execution` + `cooldown` + `params`；PLAN 内的 rule 只有 `id/name/summary/execution`，不是可执行规则。 |
| Condition tree | AND/OR/NOT/CMP 组成的布尔表达式树；叶子操作数可引用 bar 字段、指标、常量、参数、持仓只读字段。 |
| Named state machine | 规则内显式的有限状态机；状态与转移必须命名并声明，状态迁移持久化。 |
| Stage preset | 编译期预设（如趋势回踩/突破/均值回归），展开为 conditions + state machine + actions；运行时不依赖预设代码。 |
| Event clock | 运行时全局事件排序器；以 bar 的 `close_ts = ts + interval` 为事件时间。 |
| OrderIntent | 运行时产生的交易意图；只表达「想做什么」，不保证成交；由风控与执行层裁决。 |
| Ownership | 某个持仓由哪条规则开仓并持有；平到 0 才释放。 |
| Pending intent | 已创建但尚未到执行时点的 OrderIntent；生命周期只到下一根执行周期开盘，开盘时未提交即取消。 |
| CODE | 自定义代码策略：必填 `STRATEGY_PLAN` + `code` + `params_schema`；由当前 SDK（`strategy_sdk`）在每实例沙箱执行，只产 OrderIntent。 |
| LEGACY | 历史策略只读标记：无 PLAN/IR；可读历史报告，但不可创建、不可启动、不可重跑回测。 |

### 2.1 为什么替代 context→trigger 二段式

旧二段式把「大周期定方向、小周期定触发」写死为两级结构，无法表达：

- 多条件组合（OR、NOT、嵌套）；
- 同一规则引用 3 个以上周期；
- 不同规则使用不同周期组合，且每规则独立状态；
- 「条件满足后进入等待确认」这类需要命名状态的逻辑；
- 同一份配置在回测与实盘中的事件顺序与取消语义一致。

IR 不把周期写成固定角色，而是：

- 规则声明 `timeframes`（规则引用的全部周期）与 `evaluate_on`（哪些周期的闭合 bar 触发重新评估）；
- 条件叶子显式声明 `tf`，运行时用 **as-of 最近闭合 bar** 对齐；
- 执行周期独立声明，且必须不大于最短评估周期；
- 命名状态机表达「等待/确认/持仓/冷却」，避免用隐式变量堆叠。

旧语义映射（保证 R-23 实质不变）：

| 旧口径 | IR v1 表达 |
|---|---|
| context 周期（如 15m/1h 定方向） | 条件树中 `tf=15m/60m` 的叶子；可用 AND 组合多个周期。 |
| trigger 周期（如 3m/15m 出信号） | 规则的 `evaluate_on`（通常等于最短条件周期）；条件满足后进入动作。 |
| 每周期独立指标/ATR | 每个指标操作数带 `tf` 与独立 `params`；指标缓存按 `(symbol,tf,name,params)` 隔离。 |
| 只用闭合 bar | 运行时只消费 `final=true` 且 `close_ts<=event_ts` 的 bar；见 INV-RT。 |
| 持仓归属开仓规则，平到 0 释放 | `position_policy.ownership=open_rule` + `strategy_position_ownership` 表；见 INV-OWN。 |
| 默认不反手/不叠加/不接管外部 | `position_policy.reverse/stack/adopt_external` 默认 false；v1 只允许 false。 |

### 2.2 两条执行路径（必须互斥、不得混用）

| kind | 配置 | 运行时 | 用途 |
|---|---|---|---|
| `IR` | `STRATEGY_PLAN` + 可执行 IR（rules/conditions/actions） | 新 `IrRuntime`（声明式解释器） | 常用策略：表单编辑，后端编译 IR；PLAN 由表单自动生成。 |
| `CODE` | `STRATEGY_PLAN` + `code` + `params_schema` | 当前 `CodeRuntime`（每实例沙箱 + 当前 SDK） | 自定义代码：不出现规则表单；代码只产 OrderIntent，执行语义/归属/风控与 IR 一致。 |

约束：

- 同一策略版本只能有一种 `kind`；同一实例只能加载一种 runtime。
- `IR` 与 `CODE` 都必须有 `STRATEGY_PLAN`；`PLAN` 只用于 UI/报告/监控，**不作为评估/信号输入**；执行调度在实例创建时复制为 `runtime_config`，运行时不解析 PLAN。
- `IR` 的 PLAN 由表单自动生成并与 IR 规则一一对应；`CODE` 的 PLAN 由用户声明，`code.entrypoints`
  必须与 PLAN 规则一一对应。
- 当前策略类型只有 `IR` 与 `CODE`。

## 3. 不变量（设计必须始终成立，逐条可检验）

### 3.1 IR 契约与编译

| ID | 不变量 |
|---|---|
| INV-IR-01 | 每个 IR 顶层必须有整数 `schema_version`；v1 只接受 `1`。未知版本返回 422 `IR_SCHEMA_VERSION_UNSUPPORTED`，**不得**猜测/回退到旧解释器。 |
| INV-IR-02 | IR 在保存策略版本前必须通过「schema 校验 + 编译校验」；任一失败整体不写库（策略/版本/IR 均无新行），返回 422 `IR_INVALID` / `IR_COMPILE_ERROR`，错误体含 JSON Pointer 路径与中文 message。 |
| INV-IR-03 | `(strategy_id, version)` 的 IR、`ir_schema_version`、`compiled_hash`、`preset_ref` 一经写入不可修改；任何修改只能新增版本。 |
| INV-IR-04 | IR 内所有引用必须可解析：`rule.id` 全局唯一；条件引用的状态/参数/指标/周期必须已声明；`universe` 非空且 symbol 已注册。未知引用 422 `IR_REFERENCE_UNKNOWN`。 |
| INV-IR-05 | 条件树只允许白名单节点 `AND/OR/NOT/CMP` 与白名单指标 `sma/ema/atr/rsi/macd/boll/volume_ma`；禁止任意表达式字符串、`eval`、反射或用户自定义函数。 |
| INV-IR-06 | 条件树深度 ≤ 8、节点数 ≤ 200、单规则指标引用数 ≤ 64（可配置上限）；超限 422 `IR_CONDITION_LIMIT_EXCEEDED`，不得在运行时截断/丢弃。 |
| INV-IR-07 | 每条规则必须声明非空 `evaluate_on` 与 `timeframes`，且 `evaluate_on ⊆ timeframes`；`timeframes` 必须精确等于「条件树叶子 + 状态机转移条件 + 动作 stop/take_profit 引用」的 `tf` 并集；每个条件叶子必须显式声明 `tf`。缺省 `tf` 不允许（fail-closed），避免隐式未来函数。 |
| INV-IR-08 | 执行周期 `execution.timeframe` 属于 `{1m,3m,5m,15m}`，且不大于 `min(evaluate_on)`；不满足 422 `IR_EXECUTION_TIMEFRAME_INVALID`。v1 不支持规则级独立执行周期（全策略一个执行周期）。 |
| INV-IR-09 | 参数解析顺序固定：`rule.params` > 顶层 `params` > `params_schema.default`。未知参数、类型不符、越界、缺 `label` 均 422；不得静默忽略。 |
| INV-IR-10 | `stages` 预设编译必须是纯函数且确定：同一 `preset_id + preset_version + params` 两次编译的 `compiled_hash` 完全相同（稳定排序、无时间/随机量）。未知 preset/版本 422 `IR_PRESET_NOT_FOUND`。 |
| INV-IR-11 | 保存预设时**保存展开后的 IR**（rules/conditions/actions）并记录 `preset_ref`（id/version/params/hash）；运行时不得依赖预设实现代码。预设升级不改变已保存 IR。 |
| INV-IR-12 | `position_policy.reverse/stack/adopt_external` 在 v1 只允许 `false`；提交 `true` 返回 422 `IR_POLICY_UNSUPPORTED`。保守值不可被规则级覆盖。 |
| INV-IR-13 | 每个 IR 必须有可确定的 `compiled_hash`（对规范化 IR + 编译选项做 sha256），并写入策略版本、实例快照、回测报告；hash 不一致的实例/回测拒绝启动或标记 `STALE`。 |

### 3.1.1 STRATEGY_PLAN 契约

| ID | 不变量 |
|---|---|
| INV-PLAN-01 | 所有新建策略版本（`IR`/`CODE`）必须有 `STRATEGY_PLAN`；缺失 422 `PLAN_MISSING`，不得以 IR/universe 字段隐式代替或自动补空。 |
| INV-PLAN-02 | PLAN 顶层固定 `schema_version/universe/timeframes/rules`；`schema_version=1`，未知版本 422 `PLAN_SCHEMA_VERSION_UNSUPPORTED`。 |
| INV-PLAN-03 | PLAN **不参与执行**：实例创建时把 PLAN/IR 的 universe/timeframes/execution 校验后复制为 `runtime_config` 快照；运行时、回测引擎、风控只读 `runtime_config`，不得在评估时解析 PLAN 产生信号/状态/订单。PLAN 与执行结果不一致时以 IR/代码执行路径为准，并写 `PLAN_DRIFT` 告警，不得反向修改执行。 |
| INV-PLAN-04 | 保存时基本校验必过：`universe` 非空且 symbol 已注册；`timeframes.evaluation` 非空且周期受支持；`execution` ∈ `{1m,3m,5m,15m}` 且不大于 `min(evaluation)`；`rules` 非空、`rule.id` 唯一且匹配 `^[a-z][a-z0-9_]{1,63}$`；每条 rule 的 `name/summary` 非空、`execution.timeframe` 与顶层一致、`mode` 仅 `next_open`。任一失败 422 `PLAN_INVALID`/`PLAN_DUPLICATE_RULE_ID`/`PLAN_TIMEFRAME_INVALID`，整体不写库。 |
| INV-PLAN-05 | PLAN 与执行路径必须一一对应：`IR` 的 PLAN rule id 集合 = IR rule id 集合，且 universe/timeframes/execution 完全一致；`CODE` 的 PLAN rule id 集合 = `code.entrypoints` key 集合。不一致 422 `PLAN_RULE_MISMATCH`，不得仅告警。 |
| INV-PLAN-06 | PLAN 是版本不可变快照：写入后修改只能新增版本；实例创建时冻结 `plan_snapshot/plan_hash`；报告/监控读取快照，不回读当前策略名或最新 PLAN。 |
| INV-PLAN-07 | PLAN 与 `PARAM_SCHEMA` 分工固定：PLAN 只描述策略结构、规则标识、人类可读摘要与执行周期；参数 key/类型/默认值/范围/label 只能由 `PARAM_SCHEMA` 定义，PLAN 不得定义参数类型或作为参数校验来源。 |
| INV-PLAN-08 | PLAN 不得包含 `conditions/actions/state_machine/params` 等可执行字段（`additionalProperties=false`）；出现即 422，防止 PLAN 被误当 IR 执行。 |

### 3.2 运行时、闭合 bar 与无未来函数

| ID | 不变量 |
|---|---|
| INV-RT-01 | 事件时间唯一：`close_ts = bar.ts + interval`；只有 `final=true` 且 OHLCV 完整（close>0、high≥low 等）的 bar 可进入决策。forming/缺 `final` 只更新缓存，不评估（沿用 F-82）。 |
| INV-RT-02 | 评估只能读取 `bar.close_ts <= event_ts` 的 bar；跨周期对齐用「该 (symbol,tf) 最近已闭合 bar」（as-of），不得读取同一 `event_ts` 尚未闭合的更高周期 bar。 |
| INV-RT-03 | 若某周期最近闭合 bar 的 `close_ts` 距 `event_ts` 超过 `stale_gap = 2 × interval`，该周期条件返回 `UNKNOWN`（数据缺口），不得继续使用旧值冒充最新值。 |
| INV-RT-04 | 全局事件排序固定为 `(close_ts, phase_rank, timeframe_minutes, symbol, rule_id)`；`phase_rank` 为：换月 0 < 执行成交 1 < 保护单 2 < 信号评估 3 < 持久化 4。同一 `close_ts` 的执行 bar 成交必须先于信号评估。回测与实盘共用同一排序常量/函数。 |
| INV-RT-05 | 三值逻辑固定：`AND` 任一 FALSE→FALSE，否则任一 UNKNOWN→UNKNOWN，否则 TRUE；`OR` 任一 TRUE→TRUE，否则任一 UNKNOWN→UNKNOWN，否则 FALSE；`NOT` 的 UNKNOWN 仍为 UNKNOWN。动作只在条件结果为 TRUE 时触发；UNKNOWN 一律不触发。 |
| INV-RT-06 | 每个 `(instance_id, symbol, rule_id)` 的状态独立：machine_state、phase、reason、cooldown、last_evaluated_by_tf、data_gap、错误状态全部按 symbol/rule 隔离；单品种异常不得阻断其他品种。 |
| INV-RT-07 | 同品种多规则共享账户/持仓事实，但**规则内部 state 不得互相读取**；规则只能通过 `position()`/`orders()` 只读视图和 ownership 事实影响彼此。 |
| INV-RT-08 | 去重水位：`(instance_id, symbol, timeframe, bar_ts)` 的已决策 final 唯一；同一 final 重复投递不二次评估。跨重启由 DB 状态表水位 + 唯一约束保证；冲突事件写 `BAR_FINAL_CONFLICT`，保留首个决策。 |
| INV-RT-09 | 实盘迟到 bar：`close_ts <= event_watermark` 的 bar 不重放（写 `LATE_BAR_DROPPED`）；恢复模式只能从 DB 水位 + 历史数据重放，不得把迟到 bar 插入已推进的状态。 |
| INV-RT-10 | 指标值只依赖 `bar.close_ts <= event_ts` 的 bar；指标缓存键 = `(symbol, tf, indicator, params, bar_close_ts)`；同一事件重复计算必须返回同一值。重启后指标从历史数据确定性重建；重建失败/数据缺口 → `DATA_GAP`，禁止用零值/空值继续。 |
| INV-RT-11 | 回测必须执行 lookahead 检查：每个事件记录所用的各周期 bar `close_ts`，断言全部 `<= event_ts`；检查失败任务直接 `FAILED`，报告不得标成功。报告写 `lookahead_check=PASS` + 检查点数。 |
| INV-RT-12 | 多品种隔离：单品种行情中断/缺数据/用户代码异常只影响该 `(symbol, rule)`；全局事件循环继续推进其他品种；异常写 `STATE_INVALID`/`DATA_GAP` 事件并按策略退避重试。 |

### 3.3 执行语义

| ID | 不变量 |
|---|---|
| INV-EX-01 | trigger ≠ execution：信号 bar 只产生 OrderIntent，绝不在同一 bar、同一 `close_ts` 成交。执行只发生在下一根执行周期 bar 的 `next_open`。 |
| INV-EX-02 | `execution.mode` 仅 `next_open`，**不设 TTL/等待根数**；intent 的 PENDING 生命周期只到紧邻下一根执行 bar 的开盘事件。开盘事件到达时：可交易且有行情 → 提交；执行 bar 未到/不可交易/无行情/行情异常 → 立即 `CANCELLED`，不得留到第二根、不得追价、不得静默顺延。 |
| INV-EX-03 | 同品种同一时刻最多一个活动 `OPEN` intent（含 `PENDING/EXECUTING/UNKNOWN`）；`stack=false` 下同方向不叠加；`reverse=false` 下反向信号只允许产生 `CLOSE`，不得自动反开。 |
| INV-EX-04 | intent 必须有确定性幂等键 `intent_key = hash(instance_id, rule_id, symbol, action, direction, signal_bar_close_ts)`；同键重复创建返回既有记录，不重复下单；DB 唯一约束兜底。 |
| INV-EX-05 | 取消路径必须显式且落事件：反向新 intent（`SUPERSEDED`）、规则禁用（`CANCELLED`）、状态机退出（`CANCELLED`）、账号切换/DRAINING（OPEN `CANCELLED`，CLOSE 保留）、换月合约失效（`CANCELLED`）、账号不匹配（`REJECTED`）、数据缺口（`CANCELLED`）、执行开盘未到/不可交易/行情异常（`CANCELLED` + 原因码）、风控拒绝（`REJECTED`）。v1 不产生 `EXPIRED`。 |
| INV-EX-06 | 实盘执行必须经 `OrderIntent → 风控（R-10/保证金/对账/行情新鲜度/账号门控）→ OrderCommand`；任何风控拒绝写 `INTENT_REJECTED` + 原因码，不重试、不降级为市价。只减仓动作按 F-09 决策 B 放行。 |
| INV-EX-07 | 回测成交价 = 下一根执行 bar 的 `open ± 滑点`，不得用信号 bar 的 close 成交；实盘以执行 bar 开盘后的首个可交易 tick/盘口为参考价，开盘窗口取不到则立即取消。回测/实盘报告均记录 `execution_price_source`。 |
| INV-EX-08 | 订单提交结果未知（超时/无回报）时 intent 进入 `EXECUTING/UNKNOWN`，由订单状态机与对账收敛；禁止在未知状态重复下单；收敛后写终态事件。 |
| INV-EX-09 | 实盘 `next_open` 是**能力门禁**：只有 tick 执行时钟通过 2026-11-16 压测（订阅/延迟/开盘可交易性/86 品种负载）并产出 PASS 证据后，才可宣称实盘可用。未 PASS 前不得以「bar final 后下单」等降级路径冒充 `next_open`；LIVE 实盘启动 fail-closed（`EXECUTION_CAPABILITY_UNAVAILABLE`），降级语义须重新裁决；SIM/回测可用合成 tick 做受控验证，但不得作为实盘能力证据。 |

### 3.4 持仓归属与保守策略

| ID | 不变量 |
|---|---|
| INV-OWN-01 | 同 `(account_id, symbol)` 最多一条活动 ownership（`released_at IS NULL`）；ownership 记录 `rule_id/contract/direction/opened_qty/remaining_qty/acquired_at`。 |
| INV-OWN-02 | 开仓成交后 ownership 归开仓规则；未平到 0 前其他规则不得对同品种新开/加仓（`stack=false`）；平到 0 才置 `released_at` 并释放。 |
| INV-OWN-03 | IR 的 `CLOSE` 只能平本规则 ownership 的数量（`scope=rule`）；规则不得平其他规则持仓。平台手工平仓/保护单走独立通道，不受此限，但必须更新 ownership。 |
| INV-OWN-04 | 手工/外部平仓以柜台/成交回报为准：平到 0 → 释放 ownership + 事件；未到 0 → 保持归属，且其他规则不得新开。 |
| INV-OWN-05 | `adopt_external=false`：启动/运行中发现同账号同品种已有非本实例持仓时，本实例不得开仓、不建立 ownership，写 `EXTERNAL_POSITION_BLOCKED`；不得静默接管。 |
| INV-OWN-06 | ownership 必须带 `account_id` 并按账号隔离；账号切换后旧账号 retained 持仓的 ownership 不迁移到新账号，新账号规则不得读取/平掉旧账号持仓。 |
| INV-OWN-07 | 换月（roll）时 ownership 的 `contract` 随持仓迁移更新；旧合约上的活动 intent 必须先 `CANCELLED`；迁移写 `ROLL_OWNERSHIP_MOVED`。 |
| INV-OWN-08 | 重启恢复后 ownership 必须与柜台持仓/本地成交投影一致；不一致时实例进入 `RECOVERING`，只允许保护性平仓/减仓，禁止新开，等待对账/人工确认。 |

### 3.5 当前 SDK（`strategy_sdk`）与沙箱

| ID | 不变量 |
|---|---|
| INV-SDK-01 | SDK 只暴露声明式只读/意图 API：`bars()`、`indicator()`、`position()`、`orders()`、`state()`、`set_phase()`、`set_reason()`、`open()`、`close()`、`cancel()`；返回值必须不可变（frozen/只读视图）。 |
| INV-SDK-02 | 自定义代码可实盘，但只能通过 `OrderIntent` 出口；禁止直接改持仓/账户、发网络请求、读写文件、访问 DB/Redis、创建子进程、动态导入。保存时静态校验 + 运行时沙箱双重 fail-closed。 |
| INV-SDK-03 | SDK 代码必须在每实例 bwrap 沙箱 worker 内执行；父进程独占 DB/Redis/CTP/文件 IO；worker 不接收凭证/socket；崩溃退避沿用 4/8/16/30s。 |
| INV-SDK-04 | 当前 SDK 禁止访问 `_` 开头的内部属性（`ctx._runtime` 等）；`Context` 不得持有可写 runtime 引用；静态校验命中即 422 `SDK_PRIVATE_ACCESS`，运行时命中即终止该实例并写事件。 |
| INV-SDK-05 | `CODE` 只允许当前 SDK API（`open/close/cancel/set_phase/set_reason/state`），不得使用 `buy/sell/close` 路径。 |
| INV-SDK-06 | SDK 指标只读闭合 bar，缓存与 IR 指标同源同语义；不得访问未来 bar、不得直接读 Parquet/Redis、不得自行计算未闭合 bar。 |
| INV-SDK-07 | 用户代码异常只影响当前 `(symbol, rule)` 或当前实例，不杀死 supervisor；连续异常达到阈值 → 实例 `STOPPED/RECOVERING`，写审计与 `STATE_INVALID`。 |

### 3.6 可观测性

| ID | 不变量 |
|---|---|
| INV-OBS-01 | 状态事件 schema 固定（§8.1），append-only；每条事件含 `schema_version/instance_id/seq/event_type/ts/symbol/rule_id/timeframe/payload`；`seq` 按实例单调递增，跨重启不重置。 |
| INV-OBS-02 | Redis 只存当前态（§8.2），DB 存状态迁移历史（§8.3）；Redis 丢失必须能由 DB + 水位重建，且不影响交易正确性。 |
| INV-OBS-03 | 落库粒度：状态转移、phase/reason 变化、动作/intent 生命周期、ownership 变化、数据缺口、恢复、风控拒绝**全量落库**；纯 `BAR_EVALUATED` 默认不落库（防写放大），仅在 `IR_EVENT_EVAL=1` 调试或回测时间线开启。 |
| INV-OBS-04 | 状态事件写失败时：开仓 intent 不得执行（fail-closed）；减仓/保护性平仓可继续，但必须重试写并告警。 |
| INV-OBS-05 | API 对未声明字段返回 `null`（或字段级 `declared=false`），不得填 `0/false/""`；前端必须显示「未声明」，不得推断默认值。 |
| INV-OBS-06 | 回测时间线与实盘事件使用同一 `event_type`/字段 schema；报告必须记录 PLAN/规则、周期、信号来源、intent 状态、ownership；`CODE` 报告的规则/摘要来自 `plan_snapshot` 并标注 `plan_source=custom_code`，不得把代码行为反推为 PLAN 事实。时间线可按 run_id 分页读取/导出。 |
| INV-OBS-07 | 状态/事件必须带 `account_id` 或可经实例追溯到唯一账号；跨账号查询必须显式过滤，禁止混排。 |
| INV-OBS-08 | 监控/报告展示 PLAN 时必须标注来源（`form_generated` / `custom_code`）；`custom_code` 的规则状态/阶段只信运行事件，PLAN 只提供名称与摘要骨架，不得用摘要推断阶段。 |

### 3.7 数据模型、迁移与版本兼容

| ID | 不变量 |
|---|---|
| INV-MIG-01 | 新增列必须 nullable 或有安全默认；历史策略/版本只能以 `LEGACY` 只读方式读取元数据与历史报告，**不得启动、不得重跑回测、不得被新版本继承运行语义**；无 PLAN/IR 时不得静默回退到旧 `StrategyRuntime`。 |
| INV-MIG-02 | 版本快照冻结：实例创建时写 `plan_snapshot/plan_hash`（以及 IR 版本的 `ir_snapshot/compiled_hash`）；启动时校验 hash 与快照一致，不一致 fail-closed（禁止用新版本 PLAN/IR 驱动旧实例）。 |
| INV-MIG-03 | `strategy_symbol_states` 唯一键 `(instance_id, symbol, rule_id)`；`strategy_position_ownership` 活动唯一键 `(COALESCE(account_id,-1), symbol) WHERE released_at IS NULL`；`strategy_state_events` 唯一键 `(instance_id, seq)`。 |
| INV-MIG-04 | `strategy_order_intents` 是唯一活动 intent 表：活动唯一键 `(instance_id, symbol, action, COALESCE(account_id,-1)) WHERE status IN ('PENDING','EXECUTING','UNKNOWN')`；旧 `strategy_pending_signals` 立即停写并在切换 migration 中归档/重命名，**不存在双表并存窗口**，任何代码不得双写。 |
| INV-MIG-05 | downgrade 必须区分数据性质：删除/回滚状态、ownership、事件、归属、intent 类数据时先统计非空行并 fail-closed（沿用 F-108）；仅删除 `kind/ir/plan/hash` 等可从版本重新推断的元数据列时可降级，但必须备份并记录；旧 pending 归档表非空时拒绝降级。 |
| INV-MIG-06 | 报告/事件固化 `plan_schema_version/plan_hash/ir_schema_version/compiled_hash/engine_version`；未知版本拒绝运行但历史报告仍可读。 |
| INV-MIG-07 | 数据覆盖校验前置：保存允许（可编辑），但回测/启动前必须检查所需 `(symbol,timeframe)` 数据；缺失返回 422 `IR_DATA_COVERAGE_MISSING` 并列出缺失项，不得静默降级到其他周期。 |
| INV-MIG-08 | 同一实例只能加载 `IR` 或 `CODE` 运行时；`LEGACY` 不可加载。切换 kind 必须新建版本/实例，原实例保留原 kind 快照；切换流程统一停止原实例，不自动迁移运行态。 |

### 3.8 前后端契约

| ID | 不变量 |
|---|---|
| INV-UI-01 | 后端是 IR 语义唯一真相源：schema/编译/引用校验/数据覆盖/指标计算/状态机求值/风控全部在后端；前端不得实现或复制这些语义。 |
| INV-UI-02 | 前端只编辑结构化 IR（规则列表/条件树/状态机表格/动作/执行/冷却/参数），提交前调用 `POST /api/strategies/ir/validate`；422 必须按 JSON Pointer 定位到字段。 |
| INV-UI-03 | v1 前端不做原始状态机画布/自由拖拽图；状态机以「状态 × 转移」表格 + 条件子树编辑呈现。 |
| INV-UI-04 | 实例状态页按 `symbol × rule` 展示 machine_state/phase/reason/last_bar/cooldown/ownership/intent；缺失显示「未声明」；不得展示内部枚举原值。 |
| INV-UI-05 | 回测详情展示规则表、周期、信号来源、时间线；时间线字段全部来自后端，前端不推断/补全。 |
| INV-UI-06 | 未知 `ir_schema_version`/`plan_schema_version`：前端只读展示 + 提示「需要升级前端」，禁用编辑/保存；不得按 v1 强行解析。 |
| INV-UI-07 | 常用策略：表单只编辑 IR；PLAN 由后端从表单/IR 自动生成并只读展示，不提供独立 PLAN 编辑表单（避免双真相）。 |
| INV-UI-08 | 自定义代码：只提供 `STRATEGY_PLAN` 元数据表单（规则名/摘要/执行周期）与代码/参数编辑，**不出现 IR 规则/条件/状态机表单**；PLAN 的规则行与代码入口一一对应，缺失即保存失败。 |
| INV-UI-09 | 前端不得据 PLAN 展示「信号将发生」「预计成交」等执行推断；执行/取消状态只能来自后端 intent/事件。 |

## 4. STRATEGY_PLAN 与 Strategy IR v1 schema

> JSON 是契约示例，不是实现代码。所有对象默认 `additionalProperties=false`（实现批以 JSON Schema 固化）。

### 4.0 STRATEGY_PLAN（所有新版本必填）

PLAN 是版本级独立契约，**不是 IR 的子对象**，也不参与信号/评估；执行调度在实例创建时复制为 `runtime_config`。IR 与 CODE 共用同一份 schema。

```json
{
  "schema_version": 1,
  "source": "form_generated",
  "universe": {"mode": "symbols", "symbols": ["rb", "i"]},
  "timeframes": {"execution": "1m", "evaluation": ["3m", "15m", "60m"]},
  "rules": [
    {
      "id": "trend_pullback",
      "name": "趋势回踩",
      "summary": "1h 多头趋势下，15m 回踩 EMA20 后 3m 转强建仓；ATR 止损，平到 0 释放",
      "execution": {"timeframe": "1m", "mode": "next_open"}
    }
  ]
}
```

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | int | 是 | 固定 `1`；未知版本 `PLAN_SCHEMA_VERSION_UNSUPPORTED`。 |
| `source` | string | 是 | `form_generated`（常用策略，后端生成）/ `custom_code`（用户声明）；只影响展示与审计，不影响执行。 |
| `universe` | object | 是 | 与 IR 相同的 `symbols/group`；group 由后端解析并快照。 |
| `timeframes` | object | 是 | `{execution, evaluation[]}`；`execution` 全策略唯一，`evaluation` 为该策略评估周期并集。 |
| `rules` | array | 是 | 1..64 条；每条只有 `id/name/summary/execution`；**不得含 conditions/actions/state_machine/params**。 |
| `rules[].id` | string | 是 | 与 IR rule id 或 CODE entrypoint key 一一对应；全局唯一。 |
| `rules[].name` | string | 是 | UI/报告显示名，≤40 字。 |
| `rules[].summary` | string | 是 | 人类可读摘要，≤500 字；不参与执行、不被解析。 |
| `rules[].execution` | object | 是 | `{timeframe, mode}`；`timeframe` 必须等于顶层 `timeframes.execution`，`mode` 仅 `next_open`。 |

分工（PLAN vs `PARAM_SCHEMA`）：

| 关注点 | PLAN | `PARAM_SCHEMA` |
|---|---|---|
| 策略做什么/规则清单/执行周期 | 是（人读） | 否 |
| 参数 key/类型/默认值/范围/label | 否 | 是（唯一真相源） |
| 执行信号/条件/状态机 | 否（禁止出现） | 否 |
| UI 表单结构 | 只读摘要/规则骨架 | 参数表单字段 |
| 保存校验 | 品种/周期/执行周期/规则 ID/规则一一对应 | 参数类型/范围/未知 key |

基本校验（保存时，fail-closed）：

1. `universe` 非空，symbol 均已注册且属于可用品种池；`timeframes.evaluation` 非空且周期受支持。
2. `execution` ∈ `{1m,3m,5m,15m}` 且不大于 `min(evaluation)`。
3. `rules` 非空、≤64；`id` 唯一且匹配 `^[a-z][a-z0-9_]{1,63}$`；`name/summary` 非空。
4. 每条 rule 的 `execution.timeframe` = 顶层 `execution`，`mode=next_open`。
5. `IR`：PLAN 与 IR 的 rule id 集合、universe、timeframes 完全一致；`CODE`：PLAN rule id 集合 = `code.entrypoints` key 集合。
6. PLAN 不得含可执行字段；不得以 PLAN 替代 `PARAM_SCHEMA` 做参数校验。

### 4.1 IR 顶层（仅 kind=IR）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | int | 是 | 固定 `1`。 |
| `meta` | object | 否 | `name/description/tags`；不参与交易语义。 |
| `universe` | object/array | 是 | 必须与 PLAN 完全一致；`{"mode":"symbols","symbols":["rb","i"]}` 或 group。 |
| `timeframes` | object | 是 | 必须与 PLAN 完全一致；`{"execution":"1m","evaluation":["3m","15m","60m"]}`。 |
| `params_schema` | object | 否 | 复用 R-24 `PARAM_SCHEMA`：`{key:{label,type,default,min,max,options,group,unit}}`。 |
| `params` | object | 否 | 顶层参数值；规则可覆盖。 |
| `stage` | object | 否 | 预设编译入口：`{preset, preset_version, params}`；见 §4.8。保存时展开为 `rules`，`preset_ref` 留痕。 |
| `rules` | array | 是 | 1..64 条规则；见 §4.2。预设编译时由服务端生成。 |
| `position_policy` | object | 是 | `{"ownership":"open_rule","reverse":false,"stack":false,"adopt_external":false,"max_open_per_symbol":1}`；v1 后三项只允许 false。 |
| `risk` | object | 否 | `per_trade_pct/stop_multiplier/max_symbol_margin_pct/max_total_margin_pct`；缺省沿用实例 `risk_limits`。 |

> `kind` 是策略版本字段（`IR`/`CODE`/`LEGACY`），不写入 IR 本体。`CODE` 版本没有 IR，只有 PLAN + code。

### 4.2 Rule

```json
{
  "id": "trend_15m_3m",
  "enabled": true,
  "symbols": null,
  "timeframes": ["3m", "15m", "60m"],
  "evaluate_on": ["3m"],
  "conditions": { "op": "AND", "args": [] },
  "state_machine": { "initial": "IDLE", "states": {} },
  "actions": [],
  "execution": { "mode": "next_open" },
  "cooldown": { "after_open_bars": 1, "after_close_bars": 1, "scope": "entry" },
  "params": {}
}
```

| 字段 | 规则 |
|---|---|
| `id` | 策略内唯一，`^[a-z][a-z0-9_]{1,63}$`；用于状态/事件/归属，不可变。 |
| `symbols` | `null` = 继承 universe；数组 = 规则级子集，必须 ⊆ universe。 |
| `timeframes` | 规则引用的全部周期；必须精确等于「条件树叶子 + 状态机转移条件 + 动作 stop/take_profit 引用」的 `tf` 并集。 |
| `evaluate_on` | 评估触发周期，非空且 ⊆ timeframes；通常为最短条件周期；多个时每个该周期闭合都评估。 |
| `conditions` | §4.3；必须至少一个 `CMP/AND/OR/NOT` 节点（不允许空条件恒真）。 |
| `state_machine` | §4.4，可选；无状态机时规则为「条件真即动作」的纯触发规则。 |
| `actions` | §4.5；至少 1 个动作，或状态转移内动作；不得为空转。 |
| `execution` | §4.6；`mode` 仅 `next_open`；无 TTL/等待根数。 |
| `cooldown` | §4.6；以执行周期 bar 数计；不阻止保护性平仓。 |
| `params` | 覆盖顶层参数；未知 key 422。 |

### 4.3 conditions 表达式树

节点：

```json
{ "op": "AND", "args": [ <node>, ... ] }
{ "op": "OR",  "args": [ <node>, ... ] }
{ "op": "NOT", "arg": <node> }
{ "op": "CMP", "left": <operand>, "cmp": "GT|GTE|LT|LTE|EQ|NE|CROSS_OVER|CROSS_UNDER", "right": <operand> }
```

操作数：

```json
{ "kind": "BAR_FIELD", "field": "open|high|low|close|volume", "tf": "3m", "offset": 0 }
{ "kind": "INDICATOR", "name": "ema", "params": {"period": 20}, "tf": "15m", "offset": 0 }
{ "kind": "CONST", "value": "0" }
{ "kind": "PARAM", "name": "fast_window" }
{ "kind": "POSITION", "field": "quantity|net_direction|unrealized_pct|ownership_rule", "symbol": "self" }
```

规则：

- `tf` 必填（`POSITION`/`CONST`/`PARAM` 除外）；`offset` 非负，`offset=0` 表示最近闭合 bar。
- `CROSS_OVER/CROSS_UNDER` 需要左右操作数各提供「当前 + 前值」；指标/bar 字段都能给出前值。
- 指标参数必须落在白名单范围（如 `period>=2`）；未知指标/参数 422。
- `POSITION.symbol="self"` 表示当前评估品种；`ownership_rule` 返回当前 ownership 的 rule_id 或 null。
- 条件树不允许赋值、函数调用、字符串表达式、正则、循环。

### 4.4 named state machine

```json
{
  "initial": "IDLE",
  "states": {
    "IDLE": {
      "on": [
        { "to": "ARMED", "when": { "op": "CMP", "left": {"kind":"BAR_FIELD","field":"close","tf":"3m"}, "cmp":"GT", "right": {"kind":"INDICATOR","name":"ema","params":{"period":20},"tf":"3m"} } }
      ]
    },
    "ARMED": {
      "on": [
        { "to": "IDLE", "when": { "op": "NOT", "arg": { "op": "CMP", "left": {"kind":"BAR_FIELD","field":"close","tf":"3m"}, "cmp":"GT", "right": {"kind":"INDICATOR","name":"ema","params":{"period":20},"tf":"3m"} } } },
        { "to": "ENTERING", "when": { "op": "CMP", "left": {"kind":"BAR_FIELD","field":"close","tf":"3m"}, "cmp":"CROSS_OVER", "right": {"kind":"INDICATOR","name":"ema","params":{"period":20},"tf":"3m"} }, "actions": [ {"type":"OPEN","direction":"LONG","lots":"risk","stop":{"kind":"ATR","mult":2,"tf":"15m"}} ] }
      ]
    },
    "IN_POSITION": {
      "on": [
        { "to": "IDLE", "when": { "op": "CMP", "left": {"kind":"POSITION","field":"quantity","symbol":"self"}, "cmp":"LTE", "right": {"kind":"CONST","value":"0"} } }
      ]
    }
  }
}
```

规则：

- 状态名唯一、非空；`initial` 必须存在；转移目标必须存在；每个状态必须有 `on`（可为空数组）。
- 转移按声明顺序求值，**首个 TRUE 生效**；无匹配保持当前状态；UNKNOWN 不匹配。
- 转移动作在状态更新后执行；动作创建 intent 失败 → 转移不提交（回测内存回滚/实盘 DB 事务回滚），写 `STATE_INVALID`。
- 状态机状态与 `phase` 不同：`machine_state` 是逻辑状态；`phase` 是用户可见阶段（`set_phase`），不改变状态机。
- 规则可以无状态机；此时 actions 在 conditions 为 TRUE 时直接执行，冷却负责抑制重复。
- 状态机的「持仓态」不自动推断：`IN_POSITION` 只能由动作/ownership 事件驱动；不得在求值时隐式改状态。

### 4.5 actions

| type | 字段 | 语义 |
|---|---|---|
| `OPEN` | `direction: LONG / SHORT`、`lots: 1..N / "risk"`、`stop: {kind: ATR / TICKS / PERCENT / FIXED, mult/value, period?, tf?}`、`take_profit: 同 stop 结构 + RR` | 产生开仓 OrderIntent；`lots="risk"` 走现有仓位计算（四层取小）；有 ownership/活动 OPEN intent 时拒绝。 |
| `CLOSE` | `scope: "rule"`（v1 只允许） | 产生平仓 OrderIntent；数量 = 本规则 ownership.remaining_qty；无持仓 → NOOP+事件。 |
| `CANCEL` | `scope: "rule"` | 取消本规则本品种的 PENDING intent。 |
| `SET_PHASE` | `value: string` | 更新用户可见阶段；写 `PHASE_CHANGED` 事件，不产生交易。 |
| `SET_REASON` | `value: string` | 设置后续 intent 的 reason（人类可读）；不产生交易。 |
| `NOOP` | 无 | 仅用于状态转移占位/观测。 |

- 同一转移/同一评估内的动作按声明顺序执行；最多 1 个交易动作（OPEN/CLOSE/CANCEL）每评估每规则，防止一次评估多单。
- `OPEN` 与 `CLOSE` 不能在同一次评估同时出现；需要先平后开时由状态机分两步（v1 不支持反手）。
- 所有动作产生的事件必须带 `rule_id/symbol/reason`。

#### 4.5.1 stop / take_profit 距离语义

`stop` 与 `take_profit` 结构完全一致，均表达**距离**，不是绝对价格：

| kind | 字段 | 距离口径 |
|---|---|---|
| `ATR` | `mult`，可选 `period` / `tf` | 最近闭合 ATR × mult；`tf` 缺省为信号周期，`period` 缺省 14 |
| `TICKS` | `value` | `value` × 品种最小变动价位 |
| `PERCENT` | `value` | 价格 × `value / 100`；止损基准为信号 bar 收盘价，止盈基准为**开仓成交价** |
| `FIXED` | `value` | 固定价格距离（不是绝对价） |
| `RR` | `mult`（ratio） | **必须同时声明 `stop`**；距离 = 止损距离 × `mult`；不接受 `value/period/tf` |

- `take_profit` 不再接受裸绝对价格（旧 `take_profit: 3600` 明确 422，不做兼容）。
- 开仓成交后按**成交价**换算绝对触发价：多头止盈 = 成交价 + 距离、空头止盈 = 成交价 − 距离；
  止损方向相反（多头减、空头加）。
- 换算结果必须 >0 且方向优于成交价；距离无效（含 RR 的 stop 距离为 0）、方向错误时拒绝该保护腿并计入
  报告 `protective_orders.rejected`，不回滚已成交的开仓。
- 保护单注册事件 `PROTECTION_REGISTERED` 落**绝对** `stop_price` / `take_profit_price`（含 kind）；
  回测报告 `protective_orders.take_profit_basis = "fill_price"`，并按注册/触发/拒绝计数。
- `stop` / `take_profit` 引用的 `tf`（ATR）计入规则 `timeframes` 精确并集。

### 4.6 execution 与 cooldown

```json
"execution": {
  "mode": "next_open",
  "max_slippage_ticks": 2
}
```

```json
"cooldown": {
  "after_open_bars": 1,
  "after_close_bars": 1,
  "scope": "entry"
}
```

- `mode` 仅 `next_open`；`next_tick`/市价/冰山/多根等待等为非目标。
- **不设 TTL**：intent 只活到紧邻下一根执行 bar 的开盘事件；开盘时未提交即取消，不允许配置等待根数/秒数。
- `max_slippage_ticks` 只用于实盘限价保护；回测按滑点模型，不读此字段。
- `cooldown.scope`：`entry`（只抑制开仓）/`exit`（只抑制平仓）/`all`；v1 默认 `entry`。
- 冷却按 `(rule, symbol, action)` 独立计数，以执行周期 bar 计；`after_open_bars` 从开仓成交 bar 起算。
- 冷却不阻止保护性平仓、风控强平、手工平仓。

### 4.7 params 与 schema

- `params_schema` 复用 R-24 的 `PARAM_SCHEMA`：每个字段必须有非空 `label` 或 `title`；`type` ∈ `int/number/string/bool/enum`；`default` 必须通过自身校验。
- 顶层 `params` 提供默认值；规则 `params` 覆盖；运行时只解析一次并冻结到实例快照。
- 参数可作为条件操作数（`kind=PARAM`）和动作数量/止损倍数；不得作为 `tf`/`rule.id`/指标名（防止结构注入）。
- 未知参数 422；未使用参数仅 warning（不阻断），因为预设展开可能暂时不用。

### 4.8 stages 预设编译

`stages` 是**编译期便捷入口**，不是运行时结构：

```json
{
  "stage": {
    "preset": "trend_pullback",
    "preset_version": 1,
    "params": {
      "entry_tf": "3m",
      "confirm_tf": "15m",
      "trend_tf": "60m",
      "fast": 20,
      "slow": 60,
      "atr": 14,
      "atr_mult": 2
    }
  }
}
```

编译流程（后端）：

1. 校验 preset/version/params；未知/越界 422。
2. 预设声明 `required_timeframes`，与顶层 `timeframes` 取并集；`execution` 必须 ≤ 最短评估周期。
3. 展开为 `timeframes/evaluate_on/conditions/state_machine/actions/execution/cooldown`。
4. 执行与手写 IR 相同的 schema/引用/深度校验。
5. 输出 `normalized_ir + compiled_hash + preset_ref`；保存展开结果，`preset` 字段只保留来源留痕。

v1 预设清单（实现批可增，但必须有 version）：

| preset | 语义（编译后） | 关键参数 |
|---|---|---|
| `trend_pullback` | 高周期趋势（EMA 快>慢）→ 回踩确认（低周期收盘重回快线）→ OPEN；ATR 硬止损；平到 0 进冷却 | `entry_tf/confirm_tf/trend_tf/fast/slow/atr/atr_mult` |
| `breakout` | 高周期区间上沿 + 低周期收盘突破 + 成交量放大 → OPEN；ATR 止损 | `entry_tf/range_tf/lookback/volume_mult/atr_mult` |
| `mean_reversion` | 偏离均值（Z/RSI）+ 回归确认 → OPEN；固定/ATR 止损；短冷却 | `entry_tf/mean_tf/period/z_entry/atr_mult` |

- 预设编译必须确定性；预设代码升级不能改变已保存 IR。
- 前端可通过 `POST /api/strategies/ir/expand` 预览展开结果（只读）；保存推荐提交原始 IR，后端展开并返回 normalized。
- 常用策略的 PLAN 由表单字段（universe/timeframes/规则名与摘要/执行周期）自动生成；预设展开只影响 IR，不改变 PLAN 的展示契约，二者 rule id 必须一致。

### 4.9 完整示例（两规则：15m→3m 趋势回踩 + 60m→15m 突破）

```json
{
  "schema_version": 1,
  "kind": "IR",
  "meta": {"name": "多周期组合示例", "description": "一根策略同时跑两条独立规则"},
  "universe": {"mode": "symbols", "symbols": ["rb", "i"]},
  "timeframes": {"execution": "1m", "evaluation": ["3m", "15m", "60m"]},
  "params_schema": {
    "fast": {"label": "快线周期", "type": "int", "default": 20, "min": 2},
    "slow": {"label": "慢线周期", "type": "int", "default": 60, "min": 5},
    "atr_mult": {"label": "ATR 止损倍数", "type": "number", "default": 2, "min": 0.5}
  },
  "params": {"fast": 20, "slow": 60, "atr_mult": 2},
  "rules": [
    {
      "id": "trend_pullback",
      "enabled": true,
      "symbols": null,
      "timeframes": ["3m", "15m", "60m"],
      "evaluate_on": ["3m"],
      "conditions": {
        "op": "AND",
        "args": [
          {"op": "CMP", "left": {"kind": "INDICATOR", "name": "ema", "params": {"period": 20}, "tf": "60m"}, "cmp": "GT", "right": {"kind": "INDICATOR", "name": "ema", "params": {"period": 60}, "tf": "60m"}},
          {"op": "CMP", "left": {"kind": "BAR_FIELD", "field": "close", "tf": "3m"}, "cmp": "GT", "right": {"kind": "INDICATOR", "name": "ema", "params": {"period": 20}, "tf": "15m"}}
        ]
      },
      "state_machine": {
        "initial": "IDLE",
        "states": {
          "IDLE": {"on": [{"to": "ARMED", "when": {"op": "CMP", "left": {"kind": "BAR_FIELD", "field": "close", "tf": "3m"}, "cmp": "GT", "right": {"kind": "INDICATOR", "name": "ema", "params": {"period": 20}, "tf": "15m"}}}]},
          "ARMED": {"on": [
            {"to": "IDLE", "when": {"op": "CMP", "left": {"kind": "BAR_FIELD", "field": "close", "tf": "3m"}, "cmp": "LT", "right": {"kind": "INDICATOR", "name": "ema", "params": {"period": 20}, "tf": "15m"}}},
            {"to": "IN_POSITION", "when": {"op": "CMP", "left": {"kind": "BAR_FIELD", "field": "close", "tf": "3m"}, "cmp": "CROSS_OVER", "right": {"kind": "INDICATOR", "name": "ema", "params": {"period": 20}, "tf": "15m"}}, "actions": [{"type": "OPEN", "direction": "LONG", "lots": "risk", "stop": {"kind": "ATR", "mult": 2, "tf": "15m"}}]}
          ]},
          "IN_POSITION": {"on": [{"to": "IDLE", "when": {"op": "CMP", "left": {"kind": "POSITION", "field": "quantity", "symbol": "self"}, "cmp": "LTE", "right": {"kind": "CONST", "value": "0"}}}]}
        }
      },
      "actions": [{"type": "CLOSE", "scope": "rule"}],
      "execution": {"mode": "next_open"},
      "cooldown": {"after_open_bars": 1, "after_close_bars": 1, "scope": "entry"},
      "params": {"fast": 20, "slow": 60, "atr_mult": 2}
    },
    {
      "id": "breakout_15m",
      "enabled": true,
      "symbols": null,
      "timeframes": ["15m", "60m"],
      "evaluate_on": ["15m"],
      "conditions": {
        "op": "AND",
        "args": [
          {"op": "CMP", "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"}, "cmp": "GT", "right": {"kind": "INDICATOR", "name": "boll", "params": {"period": 20, "std": 2}, "tf": "60m"}},
          {"op": "CMP", "left": {"kind": "BAR_FIELD", "field": "volume", "tf": "15m"}, "cmp": "GT", "right": {"kind": "INDICATOR", "name": "volume_ma", "params": {"period": 20}, "tf": "15m"}}
        ]
      },
      "actions": [{"type": "OPEN", "direction": "LONG", "lots": "risk", "stop": {"kind": "ATR", "mult": 2, "tf": "15m"}}],
      "execution": {"mode": "next_open"},
      "cooldown": {"after_open_bars": 2, "after_close_bars": 1, "scope": "entry"}
    }
  ],
  "position_policy": {"ownership": "open_rule", "reverse": false, "stack": false, "adopt_external": false, "max_open_per_symbol": 1},
  "risk": {"per_trade_pct": "0.01", "stop_multiplier": "2", "max_symbol_margin_pct": "0.30", "max_total_margin_pct": "0.90"}
}
```

> 示例只展示 IR 本体；实际保存时还必须提交与 IR 一致的 `STRATEGY_PLAN`（§4.0），此处省略。
> 示例中 `volume` 与 `volume_ma` 直接比较量比语义不明；实现批（B8-A）必须在 schema 中固定 `volume_ma` 返回绝对均量，量比用 `BAR_FIELD.volume / volume_ma` 表达。示例只展示结构，不固化该比较的最终语法。

## 5. 多周期多品种运行时

### 5.1 事件时钟与排序

运行时接收所有订阅 `(symbol, timeframe)` 的 bar，先归一化为事件：

| 事件类型 | 时间 | phase_rank | 行为 |
|---|---|---|---|
| `ROLL` | 事件 ts | 0 | 换月：平旧开新、ownership 合约迁移、取消旧合约 intent。 |
| `EXECUTION_BAR` | `close_ts` | 1 | 用 `open` 撮合上一事件留下的 intent；更新权益/保护单。 |
| `PROTECTION` | `close_ts` | 2 | 保护单触发/更新（只减仓）。 |
| `SIGNAL_BAR` | `close_ts` | 3 | 规则评估：更新指标 as-of、求值条件/状态机、产生 intent。 |
| `PERSIST` | 事件处理后 | 4 | 批量写状态/事件/心跳（可异步，但开仓前必须完成关键写入）。 |

排序键：`(close_ts, phase_rank, timeframe_minutes, symbol, rule_id)`。

- 同一 `close_ts` 的执行 bar 先成交（上一根信号产生的 intent），再评估信号；这保证「next_open」不会在同一事件内成交。
- 同一 `close_ts` 的多个信号周期按 `timeframe_minutes` 升序评估；跨周期条件使用 as-of，不受顺序影响（同一 close_ts 的更高周期 bar 已闭合，可使用）。
- 同 `close_ts` 多 symbol 按 symbol 字典序；组合级风控在执行 intent 时按账户快照重新裁决，不依赖跨 symbol 原子顺序。
- 回测严格按此排序；实盘单 symbol 内严格，跨 symbol 允许到达乱序，但每个事件仍按自身 `close_ts` 推进 `event_watermark`，迟到事件丢弃并记录。

### 5.2 只用闭合 bar 与 as-of

- `final=true` + OHLCV 合法才入缓存；forming 只更新 `last_forming`，不参与计算。
- `as_of(symbol, tf, event_ts)` 返回该周期最近一根 `close_ts <= event_ts` 的 final bar；无 bar 或 stale 超阈值 → `UNKNOWN` + `DATA_GAP`。
- 指标计算输入 = `bars(symbol, tf, n, as_of=event_ts)`；缓存键含 `bar_close_ts`，缓存不跨事件复用不同 as-of 的结果。
- 同一 `close_ts` 的执行 bar 与信号 bar：执行成交使用执行 bar 的 `open`（已闭合事件的属性），信号评估使用信号 bar 的 `close`；两者都不读取未来。
- 回测中禁止用「当前 bar 的 high/low 判断成交后再用同一 bar 的 close 出信号」；执行与信号分离（INV-EX-01）。

### 5.3 每品种独立状态

状态分层：

| 层 | 存储 | 内容 |
|---|---|---|
| 实例级 | `strategy_instances.state`（IR/CODE 实例只放全局元数据） | `schema_version/global/last_event_seq`；不放大 per-symbol。 |
| 品种×规则 | `strategy_symbol_states` | `machine_state/phase/reason/state JSONB/last_bars JSONB/cooldown JSONB/data_gap/error_state/last_event_seq`。 |
| 品种 | `strategy_position_ownership` | 活动归属；只读投影进 `position()`。 |
| 实例×账号 | `strategy_instances` + `account_id` | 账号绑定；切换账号走 DRAINING。 |

- `state()` 给用户代码返回的 dict 只属于当前 `(symbol, rule)`；用户可写 JSON 可序列化值（大小上限 64KB），不得写不可序列化对象/二进制。
- 规则 A 不得读取规则 B 的 state；`POSITION.ownership_rule` 只返回 rule_id 字符串。
- 单品种进入 `DATA_GAP/ERROR` 只暂停该品种的规则；其他品种继续；事件写 `DATA_GAP`/`STATE_INVALID`。
- `last_bars` 记录每周期最后决策 close_ts，用于去重与恢复；不得用单实例 `last_bar_ts` 代替 per-(symbol,tf) 水位。

### 5.4 持仓归属（ownership）

生命周期：

1. `OPEN` intent 成交 → 创建 ownership（`rule_id`、`contract`、`direction`、`opened_qty=remaining_qty=成交量`、`account_id`）。
2. 部分平仓（保护单/手工）→ 更新 `remaining_qty`；到 0 → `released_at` + `release_reason`。v1 `stack=false`，不允许加仓。
3. 平仓 intent 只能由 ownership 规则发起；数量 ≤ `remaining_qty`。
4. 换月 → `contract` 更新；旧合约 intent 取消；写 `ROLL_OWNERSHIP_MOVED`。
5. 手工/外部平仓 → 以成交/柜台为准更新；到 0 释放；未到 0 保持。
6. 账号切换 → ownership 留在旧账号（retained）；新账号不读取、不接管。
7. 重启 → 与柜台持仓/成交投影对账；不一致 → 只减仓模式，禁止新开。

不变量补充：

- 同一 `(account_id,symbol)` 活动 ownership 唯一；多规则竞争由 DB 部分唯一索引 + 运行时检查双重保证。
- ownership 不是「仓位计算器」：实际持仓仍以订单/成交/柜台为准；ownership 只回答归属与释放。
- `max_open_per_symbol=1` 在 v1 固定；同账户同品种只允许**单向**活动 ownership。双向持仓（锁仓）不在 v1 支持范围；若柜台已存在双向持仓，按 `EXTERNAL_POSITION_BLOCKED` 处理，只减仓、不自动合并/接管。

### 5.5 去重与水位

| 层级 | 键 | 机制 |
|---|---|---|
| bar 决策 | `(instance_id, symbol, timeframe, bar_ts)` | `strategy_symbol_states.last_bars[tf]` + 运行时水位；重复 final 不二次评估；冲突写 `BAR_FINAL_CONFLICT`。 |
| intent | `intent_key` | DB unique；重复创建返回既有；不重复下单。 |
| 活动意图 | `(instance_id, symbol, action, COALESCE(account_id,-1)) WHERE status IN (...)` | 部分唯一索引；同品种同动作唯一。 |
| 状态事件 | `(instance_id, seq)` | append-only + 唯一；重试写同 seq 幂等。 |
| 换月 | `(symbol, old_contract, new_contract, ts)` | 现有 roll 幂等；ownership 迁移同事务。 |

### 5.6 断线、缺数据与恢复

| 场景 | 行为 |
|---|---|
| 实盘 md 中断 | 该 symbol 无新 bar；`last_bar_ts` 停止推进；超过 `stale_gap` → `DATA_GAP`，暂停开仓；平仓/保护单仍可（若行情可得；LIVE 无 CTP 行情按 `quote_unavailable` fail-closed）。 |
| 迟到 bar（`close_ts <= event_watermark`） | 丢弃 + `LATE_BAR_DROPPED`；不重放、不回滚状态。 |
| 缺 bar（下一根 close_ts 跳空） | 不对齐到缺失 bar；用最近闭合 bar as-of；缺口跨过评估时点 → `DATA_GAP`，不得跨缺口计算指标。 |
| 恢复流程 | supervisor 从 DB 读 `strategy_symbol_states`/`strategy_position_ownership`/`strategy_order_intents` + 历史 bars 预热；与柜台对账；恢复模式只允许保护性平仓（沿用）；写 `RECOVERY_STARTED/COMPLETED` + audit。 |
| 状态非法（machine_state 不在 IR states） | 实例 `RECOVERING` + 禁止新开；写 `STATE_INVALID`；人工确认后重置/停止；不得自动猜状态。 |
| Redis 丢失 | 从 DB 当前态重建 Redis；交易不受影响；写 INFO 日志。 |
| DB 不可用 | 开仓 fail-closed（intent 无法持久化）；减仓/保护单按现有能力继续并重试；实例告警。 |
| 用户代码异常 | 只影响当前 symbol/rule；连续异常达阈值 → 实例停止/恢复退避；写 `STATE_INVALID`。 |

### 5.7 无未来函数检查（回测）

- 每个评估事件记录 `used_bars: [{tf, bar_close_ts}]`；断言 `bar_close_ts <= event_ts`。
- 指标缓存构建时记录每个输入 bar 的 close_ts；任何输入 close_ts > event_ts → 检查失败。
- 回测结束输出 `lookahead_check: {status: PASS|FAIL, checks: N, violations: [...]}`；FAIL 时任务 `FAILED`，报告不生成成功指标。
- 单测夹具必须包含「未来 bar 已加载但尚未闭合」的场景；断言信号/指标不受影响。
- 强制换月/调整价差（L7/L8 difference）不得把未来换月事件应用到当前 bar；沿用现有 `roll_book.adjust_bars` 的 as-of 语义，并在验收中覆盖。

## 6. 执行语义

### 6.1 trigger ≠ execution

- **信号事件**（`SIGNAL_BAR`）：只做评估、状态迁移、intent 创建；不调用 broker、不发订单。
- **执行事件**（`EXECUTION_BAR`）：只处理本执行窗口内的 PENDING intent；使用该 bar 的 `open`（回测）或首个可交易 tick（实盘）作为执行参考，处理完即清空窗口。
- 同一 `close_ts` 内，执行事件先于信号事件（INV-RT-04），因此本根信号产生的 intent 最早在下一根执行 bar 成交。
- 回测/实盘共用 `OrderIntent` 端口与风控；价格源不同但语义一致，报告记录 `execution_price_source=bar_open|tick`。

### 6.2 next_open 与单根执行窗口

| 阶段 | 回测 | 实盘 |
|---|---|---|
| 创建 | 信号 bar 闭合时创建内存 intent，`signal_bar_close_ts` 固定 | 信号 bar 闭合时创建 DB intent（PENDING），父进程写入 |
| 执行时点 | 下一根执行 bar 的 `open` | 下一根执行 bar 的 `start_ts` 后首个可交易 tick/盘口 |
| 成交 | `open ± 滑点` | LIMIT 保护价（参考 tick ± `max_slippage_ticks`）；风控/柜台拒绝 → REJECTED |
| 窗口结束 | 下一根执行 bar 的 open 处理完即结束 | 执行 bar 开盘处理完即结束；不得跨 bar 保留 PENDING |
| 不可交易 | 该 bar 不可成交（涨跌停/无量）→ 立即取消 | 无行情/停牌/窗口外/`quote_unavailable` → 立即取消；LIVE 无 CTP 行情 fail-closed |

- PENDING 的唯一合法寿命 = 「信号 bar 闭合」到「紧邻下一根执行 bar 开盘处理完成」；没有 TTL 参数、没有第二根、没有秒级等待。
- `next_open` 要求执行 bar 的 open 事件必须可判定：回测缺该执行 bar（数据缺口）→ 取消；实盘到预计开盘时仍无 tick/bar/可交易状态 → 取消。
- 取消原因码固定：`EXECUTION_BAR_MISSING`、`EXECUTION_WINDOW_MISSED`、`MARKET_NOT_TRADABLE`、`QUOTE_UNAVAILABLE`、`MARKET_ABNORMAL`、`DATA_GAP`、`SIGNAL_INVALIDATED`。
- 不允许把 intent 静默延后到第二根；若开盘已提交但未成交，属于订单生命周期（撤单/回报/对账），不得新建 intent 或复活旧 intent。
- 回测中若执行 bar 缺失，不得用更晚 bar 补成交；报告必须记录 `intent_cancelled_reason`。

### 6.3 取消/失效矩阵

| 触发 | intent 状态 | 是否落库 | 事件 | 备注 |
|---|---|---|---|---|
| 反向新信号 | `SUPERSEDED` | 是 | `INTENT_SUPERSEDED` | 旧 OPEN 立即失效；新 intent 独立。 |
| 规则被禁用/删除 | `CANCELLED` | 是 | `INTENT_CANCELLED` | 该规则所有 PENDING。 |
| 状态机退出（如回 IDLE） | `CANCELLED` | 是 | `INTENT_CANCELLED` | 只取消本规则本 symbol。 |
| 执行 bar 未到/开盘窗口错过 | `CANCELLED` | 是 | `INTENT_CANCELLED` | 原因 `EXECUTION_BAR_MISSING`/`EXECUTION_WINDOW_MISSED`；不追价、不延后。 |
| 开盘不可交易/行情异常 | `CANCELLED` | 是 | `INTENT_CANCELLED` | 原因 `MARKET_NOT_TRADABLE`/`QUOTE_UNAVAILABLE`/`MARKET_ABNORMAL`；立即取消。 |
| 账号切换/DRAINING | OPEN `CANCELLED`，CLOSE 保留 | 是 | `INTENT_CANCELLED` | 沿用 W-MA 语义。 |
| 账号不匹配 | `REJECTED` | 是 | `ACCOUNT_MISMATCH` | 禁止跨账号。 |
| 换月合约失效 | `CANCELLED` | 是 | `INTENT_CANCELLED` | 不自动追新合约。 |
| 数据缺口 | `CANCELLED` | 是 | `DATA_GAP` | 恢复后重新评估，不复活旧 intent。 |
| 风控拒绝 | `REJECTED` | 是 | `INTENT_REJECTED` | 原因码 + 规则。 |
| 订单未知 | `EXECUTING/UNKNOWN` | 是 | `INTENT_UNKNOWN` | 等对账/回报收敛；不重复下单。 |
| 手工平仓到 0 | 关联 CLOSE 无需再执行 | 是 | `OWNERSHIP_RELEASED` | intent 由执行层判定 NO_POSITION。 |

### 6.4 回测与实盘同构

- 同构的是：事件排序、条件/状态机求值、ownership、intent 生命周期、风控出口、事件 schema。
- 不同的是：价格源（bar.open vs tick）、成交延迟（确定 vs 网络）、行情可得性（Parquet vs CTP/TQ）。
- 报告必须标注 `engine_version/plan_schema_version/plan_hash/plan_source/ir_schema_version/compiled_hash/execution_price_source/intent_cancelled_reason`，禁止把回测成交直接当实盘预期。
- 回测不允许 `adopt_external`/外部持仓；实盘外部持仓按 INV-OWN-05 阻断。

## 7. 自定义代码（当前 SDK / `strategy_sdk`）

### 7.1 API 面（声明式、只读、意图）

`CODE` 边界（v1）：

- 版本 = `STRATEGY_PLAN` + `code` + `params_schema`；没有 IR，前端不出现规则/条件/状态机表单。
- `code.entrypoints` 的 key 必须与 PLAN `rules[].id` 一一对应；一个入口只服务一条规则，不得跨规则/跨品种。
- 代码在该规则的 `(symbol, ownership)` 上下文中执行；PLAN 提供规则 id/名称/摘要/执行周期，不提供条件或动作语义。
- 代码可自行判断条件并调用 `open/close/cancel`，但所有动作仍走该规则的 OrderIntent/ownership/风控；阶段/原因只能 `set_phase/set_reason`。
- 代码不得实现独立事件循环或绕过 PLAN 的 `timeframes.evaluation`；调用频率与 PLAN 的评估周期一致。
- 代码不得读取/修改 PLAN；PLAN 不参与执行，代码行为与 PLAN 摘要不一致时只写 `PLAN_DRIFT` 告警，不改变执行。

| API | 返回/语义 | 约束 |
|---|---|---|
| `ctx.bars(symbol, tf, n)` | 最近 n 根闭合 bar 只读列表 | `tf` 必须在 runtime_config evaluation 周期；不含 forming。 |
| `ctx.indicator(name, symbol, tf, **params)` | `IndicatorValue {value, prev, bar_close_ts}` 或 `None` | 白名单指标；参数校验；None 表示数据不足（条件 UNKNOWN）；`tf` 必须在 runtime_config。 |
| `ctx.position(symbol)` | `PositionView`（含 `ownership_rule` 只读字段） | frozen；不可写。 |
| `ctx.orders(symbol=None)` | 未完成 intent/order 只读列表 | 不含其他账号/实例。 |
| `ctx.state(symbol=None)` | 当前 symbol/rule 的 state dict 副本 | 只读副本；修改需 `save_state`/`set_*`。 |
| `ctx.set_phase(value, symbol=None)` | 写 phase + `PHASE_CHANGED` | 不改变状态机。 |
| `ctx.set_reason(value, symbol=None)` | 设置后续 intent 原因 | 人类可读，长度上限。 |
| `ctx.open(symbol, direction, *, lots="risk", stop_loss=None, take_profit=None, reason="")` | 创建 OrderIntent | 经 ownership/intent/风控；不直接下单。 |
| `ctx.close(symbol, *, scope="rule", reason="")` | 创建平仓 OrderIntent | 只平本规则 ownership。 |
| `ctx.cancel(symbol, *, intent_id=None, scope="rule")` | 取消 PENDING intent | 只能本规则本 symbol。 |

- 所有交易 API 返回 intent 句柄（id/status），不返回订单/持仓可写对象。
- SDK 代码在每个 `(symbol, rule)` 的上下文中调用；`ctx.state` 不跨品种共享。
- SDK 扩展点：`on_start/on_bar/on_intent_result/on_stop`；`on_bar` 只在 PLAN `timeframes.evaluation` 周期闭合时调用（与 IR 评估时点一致）。
- `CODE` 中代码不能禁用 ownership/单根执行窗口/风控语义；不得把 `next_open` 改成 bar 收盘立即下单或跨 bar 等待。

### 7.2 安全边界

| 层 | 措施 |
|---|---|
| 保存时 | AST 语法/导入白名单；禁止 `eval/exec/open/socket/subprocess/os.system/importlib`；禁止访问 `_` 开头属性；禁止 `getattr/setattr/delattr` 动态访问；禁止网络/文件/DB 模块。 |
| 运行时 | bwrap 沙箱；无凭证/socket；只读文件系统；内存上限 512MB；每实例独立 worker；崩溃退避 4/8/16/30s。 |
| 数据 | worker 只接收 bar/持仓/订单只读快照；DB/Redis/CTP/文件 IO 留父进程。 |
| 出口 | 所有交易动作 → OrderIntent → 父进程持久化 → 风控 → OrderCommand；worker 不得直接 publish `trade.order`。 |
| 防御 | 静态校验与运行时检查双重；命中即 fail-closed（实例停止/版本拒绝保存），不得只告警。 |

### 7.3 实盘路径

1. worker 在信号 bar 闭合时调用 IR/SDK，产生 OrderIntent。
2. worker 把 intent 通过受控消息回传父进程；父进程在事务内写 `strategy_order_intents` + 状态事件。
3. 执行时点由父进程/执行器在下一根执行 bar 开盘事件触发（实盘由 tick 执行时钟提供）；风控（R-10/保证金/对账/行情/账号）通过后发布 `OrderCommand`；未到/行情异常立即取消。
4. 成交回报 → 更新订单/持仓/ownership → 写 `INTENT_EXECUTED`/`OWNERSHIP_ACQUIRED`。
5. 任何拒绝/取消/过期写对应事件；不重试、不降级。

### 7.4 CODE 运行时边界（当前）

- `CODE` 策略只在每实例 bwrap 沙箱 worker 内执行，父进程独占 DB/Redis/CTP/文件 IO；worker 不接收凭证/socket。
- `CODE` 通过当前 SDK（`strategy_sdk`）只产 OrderIntent，经 ownership/风控出口；执行语义与 `IR` 一致。
- `CODE` 与 `IR` 的指标/状态/事件 schema 一致，共用同一套可观测性。

## 8. 可观测性

### 8.1 状态事件 schema

```json
{
  "schema_version": 1,
  "instance_id": "inst-...",
  "seq": 123,
  "event_type": "STATE_TRANSITION",
  "severity": "INFO",
  "ts": "2026-11-15T10:30:00+08:00",
  "bar_close_ts": "2026-11-15T10:30:00+08:00",
  "symbol": "rb",
  "rule_id": "trend_pullback",
  "timeframe": "3m",
  "account_id": 318,
  "payload": {"from": "ARMED", "to": "IN_POSITION", "reason": "cross_over_ema20"},
  "reason": "cross_over_ema20"
}
```

固定字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `schema_version` | 是 | 事件 schema 版本（v1）。 |
| `instance_id` | 是 | 实例。 |
| `seq` | 是 | 实例内单调递增；跨重启不重置。 |
| `event_type` | 是 | §8.1.1 清单。 |
| `severity` | 是 | INFO/WARNING/ERROR/CRITICAL。 |
| `ts` | 是 | 事件发生时间（本地时间，ISO 带 +08:00；内部 `datetime.now()`，禁止自行 +8）。 |
| `bar_close_ts` | 否 | 触发事件的 bar 闭合时间；非 bar 事件为 null。 |
| `symbol` | 否 | 品种；实例级事件为 null。 |
| `rule_id` | 否 | 规则；实例级事件为 null；`CODE` 使用 PLAN rule id。 |
| `timeframe` | 否 | 事件周期。 |
| `account_id` | 是 | 账号；无账号的启动前事件用实例绑定账号，未绑定为 null 并标 `declared=false`。 |
| `payload` | 是 | 事件类型相关字段；不放大段 OHLC。 |
| `reason` | 否 | 人类可读原因。 |

#### 8.1.1 event_type 清单（v1）

`BAR_EVALUATED`（debug）、`CONDITION_TRUE`、`STATE_TRANSITION`、`PHASE_CHANGED`、`ACTION_INTENT_CREATED`、
`INTENT_EXECUTED`、`INTENT_REJECTED`、`INTENT_CANCELLED`、`INTENT_SUPERSEDED`、
`INTENT_UNKNOWN`、`OWNERSHIP_ACQUIRED`、`OWNERSHIP_RELEASED`、`ROLL_OWNERSHIP_MOVED`、`PLAN_DRIFT`、
`POSITION_HELD_BLOCKED`、`EXTERNAL_POSITION_BLOCKED`、`DATA_GAP`、`DATA_GAP_RECOVERED`、
`LATE_BAR_DROPPED`、`BAR_FINAL_CONFLICT`、`RECOVERY_STARTED`、`RECOVERY_COMPLETED`、
`STATE_INVALID`、`RISK_REJECTED`、`ACCOUNT_MISMATCH`。

### 8.2 Redis 当前态

| key | 类型 | 字段/内容 | TTL |
|---|---|---|---|
| `strategy:runtime:{instance_id}` | hash | `schema_version/status/runtime_kind/plan_source/last_event_seq/heartbeat_at/last_error/account_id` | 90s（心跳 5s 刷新） |
| `strategy:runtime:{instance_id}:symbol:{symbol}` | hash | `last_bar:{tf}`、`ownership`、`data_gap`、`rule:{rule_id}` JSON | 90s |
| `strategy:runtime:{instance_id}:seq` | string | 最近事件 seq（与 DB 对账） | 无（实例删除时 DEL） |

- Redis 只作当前态缓存；任何交易判定不得只读 Redis。
- 实例停止/删除时 DEL 所有相关 key。
- Redis 丢失：supervisor 从 DB 当前态 + 事件 seq 重建；不产生交易事件。
- 前端状态 API 优先读 Redis；miss 时回源 DB 并回填（带 `source=redis / db`）。

### 8.3 DB 状态迁移历史

- `strategy_state_events` append-only；`seq` 按实例单调。
- 写入策略：
  - 全量：`STATE_TRANSITION/PHASE_CHANGED/ACTION_INTENT_CREATED/INTENT_*/OWNERSHIP_*/DATA_GAP/RECOVERY_*/RISK_REJECTED/ACCOUNT_MISMATCH/STATE_INVALID`。
  - 默认不写：`BAR_EVALUATED`（调试开关 `IR_EVENT_EVAL=1`）；`CONDITION_TRUE` 每根 bar 最多一条（首次进入 TRUE 时写）。
  - 聚合：Redis 中每 bar 计数（评估次数/UNKNOWN 次数），不落 DB。
- 保留：默认 180 天；实例删除同事务清理（与 `strategy_logs` 一致）；关键审计事件（OWNERSHIP/RECOVERY/RISK）可配置更长保留；清理必须记录行数。
- 与现有 `strategy_logs` 的关系：`strategy_logs` 保留用户 `ctx.log` 文本；`strategy_state_events` 是结构化状态历史。两者不互相替代。

### 8.4 API

| 方法/路径 | 用途 | 关键契约 |
|---|---|---|
| `POST /api/strategies/plan/validate` | 校验 PLAN（IR/CODE 共用） | 200 `{valid, normalized_plan, plan_hash, warnings[]}`；422 `{code,message,path}`。 |
| `POST /api/strategies/ir/validate` | 校验/编译 IR（并校验 PLAN 一致性） | 200 `{valid, normalized_ir, compiled_hash, plan_hash, warnings[]}`；422 `{code,message,path}`。 |
| `POST /api/strategies/ir/expand` | 预设展开预览 | 200 `{normalized_ir, preset_ref, compiled_hash}`；只读，不写库。 |
| `GET /api/strategies/instances/{id}/state` | 当前态 | 每 symbol/rule；字段级 `declared`；`source=redis / db`。 |
| `GET /api/strategies/instances/{id}/events` | 状态历史 | `since_seq/limit/symbol/rule_id/event_type`；按 seq 升序；`has_more`。 |
| `GET /api/strategies/instances/{id}/ownership` | 活动归属 | `account_id/symbol/contract/rule_id/direction/remaining_qty/acquired_at`。 |
| `GET /api/backtest/runs/{run_id}/timeline` | 回测时间线 | 分页；与事件同 schema；`source=parquet`。 |
| `GET /api/backtest/runs/{run_id}` | 报告 | `config.kind/plan_schema_version/plan_hash/plan_source/ir_schema_version/compiled_hash/rules/timeline_summary/lookahead_check/intent_cancelled_reason`。 |
| `GET /api/strategies/{id}` | 详情 | 版本含 `kind/plan/plan_hash/ir/ir_schema_version/compiled_hash/preset_ref/runnable`；`LEGACY` 的 `runnable=false`、`plan=null`。 |

错误码（统一 `{code,message,context,path?}`）：

`PLAN_MISSING`、`PLAN_SCHEMA_VERSION_UNSUPPORTED`、`PLAN_INVALID`、`PLAN_DUPLICATE_RULE_ID`、
`PLAN_TIMEFRAME_INVALID`、`PLAN_UNIVERSE_INVALID`、`PLAN_RULE_MISMATCH`、`PLAN_HASH_MISMATCH`、
`IR_SCHEMA_VERSION_UNSUPPORTED`、`IR_INVALID`、`IR_COMPILE_ERROR`、`IR_PRESET_NOT_FOUND`、
`IR_REFERENCE_UNKNOWN`、`IR_CONDITION_LIMIT_EXCEEDED`、`IR_DUPLICATE_RULE_ID`、
`IR_TIMEFRAME_UNSUPPORTED`、`IR_EXECUTION_TIMEFRAME_INVALID`、`IR_PARAM_INVALID`、
`IR_DATA_COVERAGE_MISSING`、`IR_POLICY_UNSUPPORTED`、`IR_SNAPSHOT_MISMATCH`、
`SDK_PRIVATE_ACCESS`、`SDK_IMPORT_FORBIDDEN`、`INTENT_CONFLICT`、
`LEGACY_STRATEGY_RETIRED`、`LEGACY_BACKTEST_READONLY`、`EXECUTION_CAPABILITY_UNAVAILABLE`。

### 8.5 回测时间线

- 存储：`backend/data/backtest/{run_id}/timeline.parquet`（列见 §9.1）；报告 JSONB 只存摘要。
- 内容：`STATE_TRANSITION/PHASE_CHANGED/ACTION_INTENT_CREATED/INTENT_*/OWNERSHIP_*/DATA_GAP/RECOVERY_*`；
  `BAR_EVALUATED` 默认关闭，`IR_EVENT_EVAL=1` 时写入。
- 摘要：`timeline_counts`（按 event_type/rule/symbol）、`first_ts/last_ts`、`intent_counts`。
- API 分页读取 Parquet（pyarrow/pandas 已在后端依赖内）；导出 JSON/CSV 由前端调用现有导出模式。
- 时间线必须能与 `backtest_trades`/signals 对齐：`INTENT_EXECUTED.payload.intent_id` ↔ 成交；`signal_bar_close_ts` 可定位信号来源。
- `LEGACY` 报告与时间线只读保留，可查看/导出，不重跑、不新增时间线。

### 8.6 未声明显示

- 后端：缺失字段返回 `null`，并在响应的 `declared` 映射中给 `false`；禁止填 `0/false/""`。
- 前端：`null/undefined` 统一显示「未声明」；数值 0、布尔 false 正常显示，不触发「未声明」。
- `LEGACY` 版本的字段：`plan=null`、`ir=null`、`ir_schema_version=null`、`compiled_hash=null`、`runnable=false`，前端显示「历史策略（只读，需迁移）」并禁用启动/重跑。
- 未知 `ir_schema_version`：只读 + 升级提示；不得按 v1 解析。

## 9. 数据模型、迁移与版本兼容

### 9.1 新表/列

#### `strategy_versions`（扩展）

| 列 | 类型 | 说明 |
|---|---|---|
| `kind` | `VARCHAR(16) NOT NULL DEFAULT 'LEGACY'` | `IR` / `CODE` / `LEGACY`；新 API 只接受 `IR`/`CODE`，`LEGACY` 仅由 migration 回填。 |
| `plan` | `JSONB NULL` | `STRATEGY_PLAN` 快照；`IR`/`CODE` 必填，`LEGACY` 为 null。 |
| `plan_schema_version` | `INTEGER NULL` | 与 `plan.schema_version` 一致。 |
| `plan_hash` | `VARCHAR(64) NULL` | 规范化 PLAN 的 sha256。 |
| `ir` | `JSONB NULL` | 展开后的 IR；仅 `IR` 非空。 |
| `ir_schema_version` | `INTEGER NULL` | 与 `ir.schema_version` 一致。 |
| `compiled_hash` | `VARCHAR(64) NULL` | 规范化 IR 编译 hash；`CODE`/`LEGACY` 为 null。 |
| `preset_ref` | `JSONB NULL` | `{preset, version, params, hash}`；手写 IR/CODE 为 null。 |

约束/校验：`kind IN ('IR','CODE','LEGACY')`；`IR` 时 `plan/plan_hash/ir/ir_schema_version/compiled_hash` 均非空且 rule id 集合一致；`CODE` 时 `plan/plan_hash/code` 非空且 `ir IS NULL`；`LEGACY` 时 `plan/ir/compiled_hash` 为 null 且 `runnable=false`（API 派生）。

#### `strategy_instances`（扩展）

| 列 | 类型 | 说明 |
|---|---|---|
| `plan_snapshot` | `JSONB NULL` | 创建时冻结的 PLAN；`IR`/`CODE` 必填。 |
| `plan_hash` | `VARCHAR(64) NULL` | 快照 PLAN hash；启动校验。 |
| `plan_schema_version` | `INTEGER NULL` | 快照 PLAN 版本。 |
| `ir_snapshot` | `JSONB NULL` | 创建时冻结的 IR；`CODE`/`LEGACY` 为 null。 |
| `ir_schema_version` | `INTEGER NULL` | 快照版本。 |
| `compiled_hash` | `VARCHAR(64) NULL` | 快照编译 hash；启动校验。 |
| `last_event_seq` | `BIGINT NOT NULL DEFAULT 0` | 实例事件 seq 水位。 |
| `runtime_kind` | `VARCHAR(16) NULL` | `IR` / `CODE` / `LEGACY`；与版本 kind 一致；`LEGACY` 不可启动。 |
| `runtime_config` | `JSONB NULL` | 创建时从 PLAN/IR 复制的执行调度快照：`universe/evaluation_timeframes/execution_timeframe/mode`；运行时只读此列。 |

`subscriptions` 对 IR/CODE 实例由服务端从 PLAN 推导（universe × (timeframes.evaluation ∪ execution)），用户不可编辑；保留列供 supervisor 订阅。`runtime_config` 对 `IR`/`CODE` 非空、`LEGACY` 为 null。

#### `strategy_symbol_states`（新）

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | BIGSERIAL | 主键。 |
| `instance_id` | VARCHAR(64) NOT NULL | 实例。 |
| `symbol` | VARCHAR(32) NOT NULL | 品种。 |
| `rule_id` | VARCHAR(64) NOT NULL DEFAULT '' | 规则；`IR`/`CODE` 必须为 PLAN rule id（非空）；空串仅历史行。 |
| `machine_state` | VARCHAR(64) NULL | 命名状态机当前状态；无状态机为 null。 |
| `phase` | VARCHAR(64) NULL | 用户可见阶段。 |
| `reason` | TEXT NULL | 最近原因。 |
| `state` | JSONB NOT NULL DEFAULT '{}' | 规则内部状态（≤64KB）。 |
| `last_bars` | JSONB NOT NULL DEFAULT '{}' | `{tf: last_decided_close_ts}`。 |
| `cooldown` | JSONB NOT NULL DEFAULT '{}' | 冷却截止（按 action）。 |
| `data_gap` | BOOLEAN NOT NULL DEFAULT false | 数据缺口标记。 |
| `error_state` | VARCHAR(16) NOT NULL DEFAULT 'NORMAL' | NORMAL/DATA_GAP/ERROR/PAUSED。 |
| `last_event_seq` | BIGINT NOT NULL DEFAULT 0 | 该 symbol/rule 最近事件 seq。 |
| `updated_at` | TIMESTAMPTZ NOT NULL | 更新时间。 |

唯一键 `(instance_id, symbol, rule_id)`；索引 `(instance_id, data_gap)`、`(instance_id, updated_at)`。

#### `strategy_position_ownership`（新）

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | BIGSERIAL | 主键。 |
| `instance_id` | VARCHAR(64) NOT NULL | 实例。 |
| `account_id` | INTEGER NULL | 账号；历史/无绑定可为 null。 |
| `symbol` | VARCHAR(32) NOT NULL | 品种。 |
| `contract` | VARCHAR(32) NOT NULL | 当前合约（换月更新）。 |
| `direction` | VARCHAR(8) NOT NULL | LONG/SHORT。 |
| `rule_id` | VARCHAR(64) NOT NULL | 归属规则。 |
| `opened_qty` | QTY NOT NULL | 开仓数量。 |
| `remaining_qty` | QTY NOT NULL | 剩余数量。 |
| `acquired_at` | TIMESTAMPTZ NOT NULL | 开仓成交时间。 |
| `released_at` | TIMESTAMPTZ NULL | 释放时间；活动为 null。 |
| `release_reason` | VARCHAR(32) NULL | FLAT/MANUAL/ROLL/ACCOUNT_SWITCH/CONFIG。 |
| `created_at/updated_at` | TIMESTAMPTZ NOT NULL | 审计时间。 |

活动唯一索引：`(COALESCE(account_id,-1), symbol) WHERE released_at IS NULL`；索引 `(instance_id, symbol)`。

#### `strategy_order_intents`（新）

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | BIGSERIAL | 主键。 |
| `intent_id` | VARCHAR(64) NOT NULL UNIQUE | 意图 ID。 |
| `intent_key` | VARCHAR(64) NOT NULL UNIQUE | 幂等键。 |
| `instance_id` | VARCHAR(64) NOT NULL | 实例。 |
| `account_id` | INTEGER NULL | 账号快照。 |
| `rule_id` | VARCHAR(64) NOT NULL | 规则。 |
| `symbol` | VARCHAR(32) NOT NULL | 品种。 |
| `contract` | VARCHAR(32) NOT NULL | 信号时合约。 |
| `action` | VARCHAR(8) NOT NULL | OPEN/CLOSE/CANCEL。 |
| `direction` | VARCHAR(8) NOT NULL | LONG/SHORT。 |
| `quantity_mode` | VARCHAR(16) NOT NULL | RISK/FIXED/ALL。 |
| `requested_lots` | INTEGER NULL | 固定手数；risk 模式为 null。 |
| `signal_bar_close_ts` | TIMESTAMPTZ NOT NULL | 信号 bar 闭合时间。 |
| `signal_bar_close` | MONEY NOT NULL | 信号 bar 收盘价（快照，不重算）。 |
| `signal_timeframe` | VARCHAR(8) NOT NULL | 信号周期。 |
| `execution_timeframe` | VARCHAR(8) NOT NULL | 执行周期。 |
| `execution_open_ts` | TIMESTAMPTZ NOT NULL | 下一根执行 bar 开盘时间，也是 PENDING 的硬截止；无 TTL 扩展。 |
| `status` | VARCHAR(16) NOT NULL | PENDING/EXECUTING/EXECUTED/CANCELLED/REJECTED/SUPERSEDED/UNKNOWN；v1 不产生 EXPIRED。 |
| `cancel_reason` | VARCHAR(64) NULL | 取消原因码（§6.2）。 |
| `reason` | TEXT NULL | 人类可读原因。 |
| `error_code` | VARCHAR(64) NULL | 拒绝/错误码。 |
| `order_ids` | TEXT NULL | 关联订单。 |
| `created_at/updated_at` | TIMESTAMPTZ NOT NULL | 审计时间。 |

活动唯一索引：`(instance_id, symbol, action, COALESCE(account_id,-1)) WHERE status IN ('PENDING','EXECUTING','UNKNOWN')`；索引 `(instance_id, status)`、`(execution_open_ts) WHERE status='PENDING'`。

#### `strategy_state_events`（新）

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | BIGSERIAL | 主键。 |
| `instance_id` | VARCHAR(64) NOT NULL | 实例。 |
| `seq` | BIGINT NOT NULL | 实例内单调。 |
| `event_type` | VARCHAR(40) NOT NULL | §8.1.1。 |
| `severity` | VARCHAR(8) NOT NULL | INFO/WARNING/ERROR/CRITICAL。 |
| `ts` | TIMESTAMPTZ NOT NULL | 事件时间。 |
| `bar_close_ts` | TIMESTAMPTZ NULL | bar 闭合时间。 |
| `symbol` | VARCHAR(32) NULL | 品种。 |
| `rule_id` | VARCHAR(64) NULL | 规则。 |
| `timeframe` | VARCHAR(8) NULL | 周期。 |
| `account_id` | INTEGER NULL | 账号。 |
| `schema_version` | INTEGER NOT NULL | 事件 schema 版本。 |
| `payload` | JSONB NOT NULL DEFAULT '{}' | 类型相关。 |
| `reason` | TEXT NULL | 原因。 |
| `created_at` | TIMESTAMPTZ NOT NULL | 入库时间。 |

唯一键 `(instance_id, seq)`；索引 `(instance_id, ts)`、`(instance_id, symbol, ts)`、`(instance_id, rule_id, ts)`、`(instance_id, event_type, ts)`。

#### `backtest_runs`（扩展）

新增 `plan_snapshot JSONB NULL`、`plan_hash VARCHAR(64) NULL`、`plan_schema_version INTEGER NULL`、`ir_snapshot JSONB NULL`、`ir_schema_version INTEGER NULL`、`compiled_hash VARCHAR(64) NULL`、`kind VARCHAR(16) NULL`、`timeline_uri TEXT NULL`；报告 `config` 增加 `kind/plan_schema_version/plan_hash/plan_source/ir_schema_version/compiled_hash/rules/timeline_summary/lookahead_check/execution_price_source/intent_cancelled_reason`。

#### 回测时间线文件

`backend/data/backtest/{run_id}/timeline.parquet` 列：`seq, ts, bar_close_ts, symbol, rule_id, timeframe, event_type, severity, machine_state, phase, intent_id, intent_status, reason, payload_json`。

### 9.2 迁移步骤（建议顺序）

**切换前（ops，非 migration）**：停止所有策略实例与 `strategy_core`（B8-E 后旧 `strategy_worker` 已删除）；确认无 RUNNING；备份 DB 与策略版本代码。此步是硬切换，不保留旧运行时在线。

1. 新增 `strategy_versions.kind/plan/plan_schema_version/plan_hash/ir/ir_schema_version/compiled_hash/preset_ref`；历史行回填 `kind='LEGACY'`、PLAN/IR 全 null。
2. 新增 `strategy_instances.plan_snapshot/plan_hash/plan_schema_version/ir_snapshot/ir_schema_version/compiled_hash/last_event_seq/runtime_kind/runtime_config`；历史实例 `runtime_kind='LEGACY'`、`last_event_seq=0`、`runtime_config=null`；migration 发现 RUNNING 实例 → 整体 fail-closed。
3. 新建 `strategy_symbol_states`、`strategy_position_ownership`、`strategy_state_events`、`strategy_order_intents` 及索引（intent 无 TTL 列）。
4. 新增 `backtest_runs` PLAN/IR/kind 列；历史行 null，报告只读。
5. 旧 pending 收口：`ALTER TABLE strategy_pending_signals RENAME TO strategy_pending_signals_archive`；撤销应用写权限，代码不再引用。归档表只读，不是活动双表。
6. 代码切换：删除旧 `StrategyRuntime`/旧 pending 写入路径；新版本写 PLAN + (`IR`|`CODE`)；`LEGACY` 只能读、不可启动/重跑。
7. 收口校验：`strategy_pending_signals` 旧名不存在；grep/模型无旧表引用；`LEGACY` 启动返回 `LEGACY_STRATEGY_RETIRED`。

迁移测试：`test_*_migration.py` 覆盖 upgrade/downgrade、唯一索引、NULL 语义（PostgreSQL NULL 不冲突，必须部分唯一索引）、历史行读取、RUNNING 实例 fail-closed、旧 pending 归档与重命名；登记 `scripts/agent/regression-mig.txt`。downgrade 在归档表非空时 fail-closed，不恢复旧运行时。

### 9.3 历史策略只读数据（LEGACY）

- 历史 `strategy_versions`（无 PLAN/IR）→ `kind='LEGACY'`；只读元数据，不可创建新版本沿用、不可启动实例、不可重跑回测。
- 历史回测任务与报告只读保留（JSON/Parquet/页面可查）；重新执行返回 `LEGACY_BACKTEST_READONLY`。
- LEGACY 实例 `runtime_kind='LEGACY'`，启动返回 `LEGACY_STRATEGY_RETIRED`，不自动恢复。
- 当前可创建的策略类型为 `CODE`（填写 PLAN + 代码）与 `IR`（填写 PLAN + IR）。
- **同一策略可以有多版本、不同 kind**；实例绑定版本，不跨 kind；`LEGACY` 不可绑定新实例。
- `LEGACY` 没有运行时，不写 `strategy_state_events`/`strategy_order_intents`。

### 9.4 版本兼容

| 对象 | 兼容规则 |
|---|---|
| IR schema | 读端支持 1；未知版本 fail-closed（拒绝保存/启动），但历史报告只读展示。 |
| 报告 | `engine_version='strategy-ir-v1'`（IR）或旧值（CODE）；前端按字段存在性展示，缺失显示「未声明」。 |
| 事件 | `schema_version=1`；新增字段必须可选，不得改变既有字段语义。 |
| 预设 | `preset_version` 独立；已保存 IR 不依赖预设升级。 |
| 前端 | 未知 `plan_schema_version`/`ir_schema_version` 只读；未知事件字段忽略但保留原始 JSON 查看。 |
| 旧 pending | 无活动旧表：`strategy_pending_signals_archive` 只读归档；所有新 intent 写 `strategy_order_intents`。 |
| 旧运行 | 无旧运行时兼容：`LEGACY` 不可启动；历史回测只读，不重跑。 |
| PLAN | `plan_schema_version=1`；`IR`/`CODE` 必填；`LEGACY` 为 null；升级不影响已保存快照。 |

## 10. API 契约

### 10.1 策略创建/版本

`POST /api/strategies` 扩展：

```json
{
  "name": "多周期组合",
  "mode": "ir",
  "plan": { "...": "STRATEGY_PLAN v1（表单可自动生成）" },
  "ir": { "...": "Strategy IR v1" },
  "params": {"fast": 20}
}
```

```json
{
  "name": "自定义趋势策略",
  "mode": "custom_code",
  "plan": { "...": "STRATEGY_PLAN v1（用户声明，source=custom_code）" },
  "code": {"entrypoints": {"trend_pullback": "TrendPullback"}},
  "source_code": "...",
  "params_schema": {"fast": {"label": "快线周期", "type": "int", "default": 20}}
}
```

- `mode`：`template`（常用策略表单，沿用 R-24 交互）/`ir`（表单生成 IR）/`custom_code`（自定义代码）。`template` 与 `ir` 最终写 `kind=IR`；`custom_code` 写 `kind=CODE`。
- `IR`：`plan` 必填（可由表单自动生成后提交）；`ir` 必填；`code` 必须为空。后端校验 PLAN 与 IR 一致后编译。
- `CODE`：`plan` 必填（用户声明，`source=custom_code`）；`code.entrypoints` 必填且 key 集合 = PLAN rule id；无 IR。
- 返回：`strategy_id/version/kind/plan_hash/plan/ir_schema_version/compiled_hash/normalized_ir(仅 IR)`。
- `POST /api/strategies/{id}/versions` 同样接受 `plan + (ir|code)`；`LEGACY` 版本不能作为新版本基底。
- 任何 `kind=LEGACY` 创建请求返回 422 `LEGACY_STRATEGY_RETIRED`。

`POST /api/strategies/plan/validate`：

- 请求：`{plan, mode}`；`mode` 为 `ir|custom_code`，用于校验 PLAN 与 IR/entrypoint 的对应关系。
- 成功：`{valid: true, normalized_plan, plan_hash, warnings[], required_data: [{symbol, timeframe}]}`。
- 失败：422 `{code, message, path, context}`；`path` 为 JSON Pointer（如 `/rules/1/id`）。

`POST /api/strategies/ir/validate`：

- 请求：`{plan, ir, params_schema?}`；`plan` 必填，后端校验 PLAN↔IR 一致（rule id/universe/timeframes/execution）。
- 成功：`{valid: true, normalized_plan, plan_hash, normalized_ir, compiled_hash, warnings[], required_data: [{symbol, timeframe}]}`。
- 失败：422 `{code, message, path, context}`；`path` 为 JSON Pointer（如 `/rules/0/conditions/args/1/left/tf`）。

`POST /api/strategies/ir/expand`：

- 请求：`{stage:{preset,preset_version,params}, universe, timeframes, params_schema?}`。
- 返回：`{normalized_ir, preset_ref, compiled_hash}`；不写库；前端据展开结果生成/预览 PLAN。

### 10.2 实例

`POST /api/strategies/{id}/instances`：

- `IR`/`CODE` 版本：`subscriptions` 可省略，由服务端从 PLAN 推导（universe × (timeframes.evaluation ∪ execution)）；显式提供必须与推导一致，否则 422 `IR_SUBSCRIPTIONS_MISMATCH`。
- 创建时写 `plan_snapshot/plan_hash/plan_schema_version/runtime_kind/runtime_config`（IR 另写 `ir_snapshot/compiled_hash`）；`runtime_config` 从 PLAN/IR 复制，运行时不再解析 PLAN。
- `LEGACY` 版本不可创建实例，返回 422 `LEGACY_STRATEGY_RETIRED`。
- 启动前检查数据覆盖；缺失 422 `IR_DATA_COVERAGE_MISSING`（列出 symbol/timeframe）。
- 启动前检查 PLAN/IR hash 与快照一致；不一致 422 `PLAN_HASH_MISMATCH`/`IR_SNAPSHOT_MISMATCH`。
- LIVE 实盘启动前检查 tick 执行能力门禁；未 PASS 返回 422 `EXECUTION_CAPABILITY_UNAVAILABLE`（见 INV-EX-09）；SIM 仅允许合成 tick 受控验证。

### 10.3 状态/事件/归属/时间线

见 §8.4。补充：

- 状态响应示例：

```json
{
  "instance_id": "inst-1",
  "schema_version": 1,
  "status": "RUNNING",
  "last_event_seq": 120,
  "heartbeat_at": "2026-11-15T10:31:00+08:00",
  "source": "redis",
  "symbols": {
    "rb": {
      "ownership": {"rule_id": "trend_pullback", "contract": "rb2601", "direction": "LONG", "remaining_qty": "2", "acquired_at": "2026-11-15T10:15:00+08:00"},
      "data_gap": false,
      "last_bars": {"3m": "2026-11-15T10:30:00+08:00", "1m": "2026-11-15T10:31:00+08:00"},
      "rules": {
        "trend_pullback": {"machine_state": "IN_POSITION", "phase": "holding", "reason": "cross_over", "last_event_seq": 118},
        "breakout_15m": {"machine_state": null, "phase": null, "reason": null, "last_event_seq": 119}
      },
      "declared": {"breakout_15m.machine_state": false, "breakout_15m.phase": false}
    }
  }
}
```

- 事件响应：`{items:[event...], has_more, next_seq}`；`since_seq` 不含边界（>）。
- 归属响应：`{items:[ownership...]}`；无活动归属返回空数组，不返回 null 项。
- 时间线响应：`{items:[...], has_more, total}`；`offset/limit` 上限 5000；大区间建议前端分批。

### 10.4 错误与权限

- 所有 PLAN/IR/CODE 错误使用统一错误体；不得返回堆栈/内部路径。
- 普通用户只能访问本人策略/实例/回测；admin 按现有 owner 规则只读他人；跨 owner 状态/事件/时间线一律 404/403，不泄露存在性。
- 事件/状态查询必须带实例 owner 校验；`account_id` 不能作为越权入口。

## 11. 前端/后端/UI 契约边界

| 能力 | 后端（唯一真相源） | 前端/UI |
|---|---|---|
| PLAN schema/校验 | PLAN JSON Schema、规则/周期/入口一致性、plan_hash | 常用策略只读展示自动 PLAN；自定义代码只编辑 PLAN 元数据；不本地解析执行 |
| IR schema/编译/引用校验 | JSON Schema、编译、preset 展开、compiled_hash | 只构造/展示结构化 IR；调用 validate；不本地实现语义校验 |
| 指标计算 | 指标白名单、as-of、缓存、UNKNOWN | 不计算指标；只展示后端返回值 |
| 条件/状态机求值 | 三值逻辑、转移顺序、动作 | 只编辑条件树/状态表；不预览求值结果（可展示后端 expand 结果） |
| 数据覆盖 | 检查所需 (symbol,timeframe)，返回缺失 | 展示缺失提示；不猜测替代周期 |
| 执行窗口/取消 | intent 状态机、风控、订单 | 只展示 intent 状态/原因；不本地倒计时推断成交或第二根等待 |
| 持仓归属 | ownership 事实、释放规则 | 只读展示；不本地计算归属 |
| 状态/事件 | Redis 当前态 + DB 历史 + API | 轮询/SSE 展示；缺失显示「未声明」 |
| 回测时间线 | Parquet + API + 摘要 | 表格/筛选/导出；不推断事件 |
| 权限/配额 | 现有 owner/账号/配额 | 只展示错误文案 |

### 11.1 前端页面与组件（设计建议，不实现）

| 区域 | 组件（建议） | 行为 |
|---|---|---|
| 策略详情 | `StrategyIrEditor.vue` | kind 只读展示；`IR` 显示规则编辑，`CODE` 显示 PLAN 元数据 + 代码，不显示规则表单；未知 schema 只读。 |
| 自定义代码 PLAN | `StrategyPlanForm.vue` | 规则 id/名称/摘要/执行周期；与代码入口校验；不出现条件树/状态机。 |
| 规则列表 | `RuleCard.vue` / `RuleList.vue` | 增删/排序/启用；每规则摘要（周期、动作、状态数）。 |
| 条件树 | `ConditionTreeEditor.vue` | 递归 AND/OR/NOT/CMP；operand 选择；tf 下拉来自 IR timeframes；本地仅做必填/类型提示。 |
| 状态机 | `StateMachineTable.vue` | 状态 × 转移表格；转移条件复用条件编辑器；不画布。 |
| 动作/执行/冷却 | `RuleActionsForm.vue` | OPEN/CLOSE/CANCEL/SET_*；执行周期/冷却；无 TTL；保守开关只读 false。 |
| 参数 | 复用 `ParamSchemaEditor.vue` / `StrategyParamForm.vue` | label 中文；不显示 key 作为值表单标签（沿用 R-24）。 |
| 预设 | `PresetPicker.vue` | 选择 preset → 参数 → 调 expand 预览 → 保存。 |
| 实例状态 | `InstanceStatePanel.vue` | symbol×rule 表格；ownership；data_gap/error；未声明。 |
| 事件 | `InstanceStateEvents.vue` | 分页/过滤；原始 payload 可展开。 |
| 回测 | `BacktestTimeline.vue` | 规则表 + 时间线；筛选 symbol/rule/type；导出。 |

### 11.2 UI 文案与交互约定

- 「未声明」用于 null；「无」用于空集合（如无活动归属）；两者不混用。
- 内部枚举（`ARMED/IN_POSITION/PENDING/SUPERSEDED`）显示中文映射；原始值只在调试/原始 JSON 视图出现。
- 422 定位：字段红框 + 顶部摘要；不得只显示「保存失败」。
- 保存前必须 validate（PLAN 与 IR/CODE 都校验）；validate 不通过禁止提交；expand 只读预览不影响已保存版本。
- 常用策略：PLAN 由表单自动生成，界面只读展示，不提供第二套 PLAN 编辑器。
- 自定义代码：显示 PLAN 元数据表单（规则 id/名称/摘要/执行周期）+ 代码 + 参数；不显示规则/条件/状态机表单；PLAN 规则与代码入口不匹配时就地报错。
- `CODE` 监控页标注「自定义代码：阶段/原因由代码声明，未声明显示未声明」；不得据 PLAN 摘要推断阶段。
- 删除/禁用规则/切换版本：运行中实例禁止；提示影响（实例继续使用快照）。
- `LEGACY` 版本：只读 banner「历史策略，需迁移后运行」，禁用启动/重跑。
- 前端不在浏览器缓存 PLAN/IR 作为真相；以服务端返回为准。

## 12. 失败路径（逐步 fail-closed，禁止静默降级）

| # | 步骤 | 失败 | 行为 | 可观测/证据 |
|---|---|---|---|---|
| 0 | 保存版本 | PLAN 缺失/版本未知/品种/周期/执行周期/规则 ID 重复/规则与入口不一致 | 422 `PLAN_*`，整体不写库；返回 `code/message/path` | API JSON；无新版本行（SQL） |
| 1 | 保存 IR | schema/引用/参数/深度校验失败 | 422，整体不写库；返回 `code/message/path` | API JSON；无新策略/版本行（SQL） |
| 2 | 保存 IR | 预设未知/版本未知/参数越界 | 422 `IR_PRESET_NOT_FOUND` / `IR_PARAM_INVALID` | API JSON |
| 3 | 保存 IR | 条件树含非白名单 op/indicator/字符串表达式 | 422 `IR_INVALID` / `IR_REFERENCE_UNKNOWN` | API JSON |
| 4 | 保存 IR | 策略/版本并发写冲突 | 现有唯一约束/事务回滚；不覆盖他人版本 | SQL + pytest |
| 5 | 回测/启动 | 所需 (symbol,timeframe) 数据缺失 | 422 `IR_DATA_COVERAGE_MISSING`，列出缺失；不换周期、不回退 | API JSON + 数据检查输出 |
| 6 | 回测/启动 | `compiled_hash`/`plan_hash` 与实例/版本快照不一致 | 422 `IR_SNAPSHOT_MISMATCH`/`PLAN_HASH_MISMATCH`；禁止启动 | API JSON + 审计 |
| 6a | 启动 | 版本/实例为 `LEGACY` | 422 `LEGACY_STRATEGY_RETIRED`；不加载旧运行时、不自动迁移 | API JSON + 审计 |
| 6b | LIVE 实盘启动 | tick 执行能力门禁未 PASS | 422 `EXECUTION_CAPABILITY_UNAVAILABLE`；不得降级为 bar 收盘执行；SIM 仅可合成 tick 受控验证 | API JSON + 门禁证据 |
| 7 | 运行时 bar | `final` 缺失/forming/字段非法 | 只更新缓存，不评估；写观测事件（沿用 F-82） | `BAR_SCHEMA_MISSING_FINAL` 事件 |
| 8 | 运行时 bar | 同 ts final 内容冲突/重复 | 保留首个决策，不二次评估；写 `BAR_FINAL_CONFLICT` | 风险事件 |
| 9 | 运行时 bar | 指标数据不足（lookback 不够） | 条件 UNKNOWN，不触发；首次写事件 | `BAR_EVALUATED`（调试）/条件统计 |
| 10 | 运行时 bar | 数据缺口/stale 超阈值 | 该 symbol/rule `DATA_GAP`，禁止开仓；平仓/保护按行情能力继续 | `DATA_GAP` 事件 + Redis |
| 11 | 运行时 bar | 迟到 bar（close_ts≤水位） | 丢弃，不重放；写 `LATE_BAR_DROPPED` | 事件 |
| 12 | 评估 | 用户代码异常/超时 | 该 symbol/rule 暂停/报错；其他品种继续；连续异常实例停止/恢复退避 | `STATE_INVALID` + strategy_logs + audit |
| 13 | 评估 | 状态机转移目标非法/状态不存在 | 实例 `RECOVERING`，禁止新开；写 `STATE_INVALID` | 事件 + audit |
| 14 | intent 创建 | DB 写失败/幂等冲突 | 不执行开仓；事务回滚；写风险事件；减仓可继续 | `RISK_REJECTED`/错误日志 |
| 15 | intent 执行 | 下一根执行 bar 未到/不可交易/无行情/行情异常 | 立即 `CANCELLED` + 原因码；不留第二根、不追价 | `INTENT_CANCELLED` + `cancel_reason` |
| 16 | intent 执行 | 账号不匹配/DRAINING | OPEN 取消/拒绝，CLOSE 按规则保留；不跨账号 | `ACCOUNT_MISMATCH`/`INTENT_CANCELLED` |
| 17 | intent 执行 | 换月合约失效 | `CANCELLED`；不自动追新合约；ownership 按 roll 迁移 | `INTENT_CANCELLED`/`ROLL_OWNERSHIP_MOVED` |
| 18 | 风控 | R-10/保证金/对账/行情不通过 | `REJECTED`，不重试、不降级；只减仓按 F-09-B 放行 | `INTENT_REJECTED` + risk_events |
| 19 | 订单 | 提交超时/无回报 | `EXECUTING/UNKNOWN`；对账/查询收敛；不重复下单 | 订单状态机 + `INTENT_UNKNOWN` |
| 20 | 恢复 | DB/柜台 ownership 不一致 | `RECOVERING`，只允许保护性平仓/减仓；禁止新开 | `RECOVERY_STARTED` + audit |
| 21 | 恢复 | 状态事件/状态写失败 | 开仓不执行；减仓继续并重试写；告警 | 事件写失败日志 |
| 22 | 可观测 | Redis 丢失 | 从 DB 重建；交易不受影响 | INFO 日志 + 重建计数 |
| 23 | 迁移 | upgrade 失败 | 整体回滚；不得留下半迁移 | MIG 输出 |
| 24 | 迁移 | downgrade 删除有数据的表/列 | 先统计并 fail-closed；有数据拒绝降级 | MIG 输出 + SQL 计数 |
| 25 | 迁移 | 切换时仍有 RUNNING 旧实例 | 整体 fail-closed，不执行重命名/归档；ops 先停实例再重试 | MIG 输出 + SQL 计数 |
| 26 | 迁移 | 旧 pending 归档失败/目标表已存在 | 事务回滚；旧表保持原样；不得先删后归档 | MIG 输出 + SQL 计数 |

## 13. 影响面与改动顺序

### 13.1 后端

| 层/模块（建议） | 改动 | 顺序 |
|---|---|---|
| `trading/domain/strategy_plan/`（新） | PLAN schema/校验/规范化/plan_hash；与 IR/CODE 入口一致性 | A |
| `trading/domain/strategy_ir/`（新） | IR 数据模型、schema、编译、条件树、状态机、预设、hash | A |
| `trading/application/strategy_ir_validate.py`（新） | 保存/validate/expand/数据覆盖；PLAN 与 IR/CODE 一致性 | A |
| `trading/infrastructure/persistence/models.py` + migration | 新列/新表/索引 | A |
| `trading/infrastructure/backtest/timeline_store.py`（新） | 时间线 Parquet 读写 | B |
| `trading/application/strategy_ir_runtime.py`（新） | 事件时钟、IR 评估、CODE 调度、intent、ownership、恢复 | B/C |
| `trading/application/strategy_ir_backtest.py`（新） | IR 回测引擎（新引擎；旧引擎不承接新策略） | B |
| `trading/application/backtest_service.py` | 按 kind 选择引擎；PLAN/IR 快照/报告/timeline；LEGACY 只读 | B |
| `trading/application/strategy_service.py` | PLAN/IR/CODE 创建/版本/实例/启动校验/状态/事件/归属查询；LEGACY 拒绝启动 | A/C |
| `trading/infrastructure/messaging/` | 可选 `strategy.state` 事件通道/Redis 当前态 | C |
| `processes/strategy_core.py` / `live_sandbox_worker.py` | IR/SDK worker 协议、intent 回传、恢复、tick 执行时钟（B8-E 删除旧 `strategy_worker.py`） | C |
| `processes/backtest_worker.py` / `backtest_sandbox_worker.py` | IR 引擎接入、timeline、lookahead | B |
| `trading/router/strategies.py` / `backtest.py` | validate/expand/state/events/ownership/timeline | A/B/C |
| `strategy_sdk.py` | 当前 SDK、私有属性防护 | C |
| `tests/` | 契约/编译/运行时/ownership/恢复/迁移/API | 各批 |

### 13.2 前端

| 模块（建议） | 改动 | 顺序 |
|---|---|---|
| `src/api/strategies.ts` / `backtest.ts` | PLAN/IR validate/expand/state/events/ownership/timeline 类型与调用 | D |
| `src/lib/strategy_plan.ts`（新） | PLAN 类型、规则/入口一致性提示、来源标注 | D |
| `src/lib/strategy_ir.ts`（新） | IR 类型、JSON Pointer 定位、状态/事件中文化 | D |
| `src/components/StrategyIrEditor.vue` / `StrategyPlanForm.vue` 等 | IR 规则/条件树/状态机/动作/执行/冷却/参数；CODE 的 PLAN 元数据；无 TTL | D |
| `src/views/StrategyDetailView.vue` | IR/CODE 编辑入口/PLAN 展示/实例状态/事件/归属；LEGACY 只读 | D |
| `src/views/BacktestView.vue` | 规则表/时间线 tab/导出 | D |
| `tests/e2e/strategy_ir.spec.ts`（新） | 创建 IR→回测→时间线→实例状态 | D/E |
| `tests/e2e/strategy_plan.spec.ts`（新） | 常用策略自动 PLAN；自定义代码 PLAN 校验；LEGACY 只读 | D/E |

### 13.3 UI

- 新增规则卡片/条件树/状态机表格的视觉规范：沿用现有 Naive UI 表单与卡片；不做画布。
- 状态/事件表格需有「未声明」「数据缺口」「恢复中」三种明确 badge；颜色遵循现有 semantic（warning/error/info）。
- 回测时间线与 K 线联动可选（非目标 v1）；先做表格/筛选/导出。

### 13.4 改动顺序（跨模块）

1. 冻结 PLAN/IR schema/错误码/事件 schema（本设计 + B8-A 一页实现设计）。
2. migration、旧版本 `LEGACY` 回填、旧 pending 归档/重命名与新表（B8-A）。
3. PLAN/IR 编译、validate/expand、PLAN↔IR/CODE 一致性（B8-A）。
4. 回测 IR 引擎 + timeline + lookahead + 单根执行窗口（B8-B）。
5. 实盘 IR/CODE runtime + 当前 SDK + tick 能力门禁 + intent/ownership/恢复（B8-C）。
6. 状态/事件/归属 API（B8-C/D）。
7. 前端 IR/CODE 编辑 + PLAN 展示 + 状态面板 + 回测时间线 + LEGACY 只读（B8-D）。
8. 旧实例停运/旧运行时删除/切换演练/全量验收（B8-E）。

## 14. B8 批次划分（可独立验收、可独立开会话执行）

> 每批硬约束流程沿用项目惯例：实现前 1 页设计 → 只改本批范围 → 受影响 pytest + R1（批次门禁）→
> reviewer 只审本批 diff → 最多 2 轮修复。每批可独立验收、可独立开会话执行；矩阵即跨会话交接物。
> 共同门禁：`ruff check`、`mypy`、受影响 pytest；R0 只在 B8-E 收口跑一次（R0 已覆盖 R1，禁止双跑）。

### B8-A：PLAN/IR 契约、编译、迁移与 LEGACY 只读

| 项 | 内容 |
|---|---|
| 范围 | STRATEGY_PLAN v1 JSON Schema/校验/plan_hash；IR v1 JSON Schema；条件树/状态机/参数/预设编译；validate/expand；PLAN↔IR/CODE 一致性；错误码；`strategy_versions`/`strategy_instances` 新列；四个新表与索引；旧版本回填 `LEGACY` 只读；数据覆盖检查纯函数；不切换运行时。 |
| 依赖 | 无；可与 B8-B 的引擎骨架并行，但 B8-B 合并前需 A 的编译产物。 |
| 必须守住 | INV-PLAN-01～08、INV-IR-01～13、INV-MIG-01/05/06/07/08、INV-OBS-05（响应 null 语义）。 |
| 交付物 | PLAN/IR JSON Schema；PLAN 正反例（品种/周期/执行/重复 ID/入口不一致）；编译/预设/参数/错误路径 pytest；migration（含 LEGACY 回填、旧 pending 重命名）+ 迁移/降级测试；plan/validate 与 ir/validate API；LEGACY 只读回归；`IR_EVENT_EVAL` 配置说明。 |
| 门禁 | 受影响 pytest + MIG；ruff/mypy。 |
| 独立验收 | 只靠 API/DB/单测即可判定；不需要前端/运行时。 |

### B8-B：IR 回测运行时、事件时钟、ownership 与时间线

| 项 | 内容 |
|---|---|
| 范围 | `IrRuntime` 回测实现；事件时钟/排序；闭合 bar/as-of；per-symbol state（内存）；intent 单根执行窗口（回测）；ownership（回测）；lookahead 检查；`IrBacktestEngine`；timeline Parquet；报告含 PLAN/取消原因。 |
| 依赖 | B8-A（schema/编译/模型）。 |
| 必须守住 | INV-RT-01～12、INV-EX-01～05/07（回测部分）、INV-OWN-01～05（回测/模拟）、INV-OBS-03/06、INV-MIG-06、INV-PLAN-03/06。 |
| 交付物 | 回测引擎与单测；15m→3m、1h→15m 样例；OR/NOT/三值逻辑夹具；执行开盘未到/不可交易→取消夹具；lookahead 失败夹具；timeline 读写/API；报告扩展；旧引擎不承接新策略的边界回归。 |
| 门禁 | R1（交易/回测相关）+ 受影响 pytest；不要求前端。 |
| 独立验收 | 回测 API + 报告 + timeline 可独立判定。 |

### B8-C：IR 实盘运行时、当前 SDK、intent 与恢复

| 项 | 内容 |
|---|---|
| 范围 | `strategy_core/strategy_worker` IR/CODE 接入；tick 执行时钟与 2026-11-16 能力门禁；`strategy_order_intents` 单根窗口；ownership 实盘；当前 SDK；私有属性防护；断线/迟到/恢复；账号切换/DRAINING；状态事件/Redis 当前态；风控出口。 |
| 依赖 | B8-B（事件/评估/intent 语义）。 |
| 必须守住 | INV-EX-01～09、INV-OWN-01～08、INV-SDK-01～07、INV-OBS-01～04/07、INV-MIG-02/03/04/08、INV-PLAN-03。 |
| 交付物 | 实盘运行时；intent 单根窗口状态机；tick 压测 PASS/未 PASS 门禁证据；恢复/断线用例；SDK 安全用例；CODE PLAN↔entrypoint 校验；状态/事件写库；Redis 当前态；风控拒绝用例；supervisor 回归。 |
| 门禁 | R1 + 受影响 pytest；真实 SIM 链路证据（无窗口则 BLOCKED 记录）。 |
| 独立验收 | 实例启动/状态/事件/归属/恢复可通过 API + SIM 链路判定。 |

### B8-D：可观测性 API、前端 IR 编辑器与回测时间线

| 项 | 内容 |
|---|---|
| 范围 | state/events/ownership/timeline API；前端 IR 规则/条件树/状态机/动作/执行/冷却/参数；CODE 的 PLAN 元数据表单；常用策略自动 PLAN 只读展示；预设预览；实例状态面板；回测时间线；LEGACY 只读；未声明文案；vue-tsc/Vitest/E2E。 |
| 依赖 | B8-A（契约）+ B8-B（回测 timeline）；B8-C（实盘状态）可与 D 并行，实盘面板验收需 C。 |
| 必须守住 | INV-UI-01～09、INV-OBS-05/06/08、INV-IR-01/02/07/12、INV-PLAN-01/04/05/07/08（前端不绕过）。 |
| 交付物 | API 契约测试；前端组件与页面（含 PLAN/CODE/LEGACY）；`npx vue-tsc -b`；Vitest；E2E（IR 创建、自定义代码 PLAN、PLAN 错误定位、回测 timeline、实例状态、LEGACY 只读）；截图/DOM 证据。 |
| 门禁 | `bash scripts/agent/test.sh r2` + 指定 E2E；后端 API 定向。 |
| 独立验收 | 真实浏览器 + 真实后端；不依赖 B8-E。 |

### B8-E：旧路径退役、切换与全量验收

> **代码退役现状（2026-11-18，未 commit）**：`strategy_core` 旧 sandbox 分支与
> `processes/strategy_worker.py` 已删除；IR/CODE 之外（含 NULL）一律拒绝启动；
> 旧 pending 仍只存在归档表且应用零写；`StrategyRuntime` 仅保留给 CODE 回测。
> 停止旧实例/切换演练与全量验收仍受 D-B8-02 窗口约束，不因本节代码改动宣称 B8 完成。

| 项 | 内容 |
|---|---|
| 范围 | 旧实例停运与 `LEGACY` 只读切换；旧 pending 归档/重命名；旧运行时与旧 pending 引用删除；历史回测只读；报告/事件版本兼容；性能/写放大评估；R-23/R-11.9 回写材料；迁移演练。 |
| 依赖 | B8-B/C/D。 |
| 必须守住 | INV-MIG-01～08、INV-OBS-03、INV-EX-02/05/06/09、INV-SDK-05、INV-PLAN-03/06；改造纪律（旧路径删除，不保留兼容层）。 |
| 交付物 | 切换演练；LEGACY 启动拒绝/回测只读/报告可读证据；旧 pending 归档与旧表不存在证据；旧运行时引用零残留；迁移升级/降级演练；R0 + R1 + MIG + R2 + 全量 E2E；验收汇总；产品回写建议。 |
| 门禁 | R0 一次 + R1 一次 + MIG + `vue-tsc` + Vitest + 指定 E2E；不重复跑全量。 |
| 独立验收 | 全部批次合并后整体验收；输出 W-B8 证据索引。 |

## 15. 验收标准矩阵（供 test 消费）

> 鉴权按 `docs/agents/test.md` 的验收鉴权流程；凭据只引用 `.env` 变量，不写入证据。
> 证据目录建议 `backend/data/acceptance/2026MMDD/b8a|b8b|b8c|b8d|b8e/`。
> 命令统一走 `bash scripts/agent/test.sh ...`；E2E 走容器化脚本，不在前端容器装浏览器。
> 编号 `W-B8-xx`；每条必须有判定与证据，不以「功能正常」代替。

### 15.1 IR 契约与编译（B8-A）

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B8-01 | `POST /api/strategies/ir/validate`：缺 `schema_version`、`schema_version=2` | 422 `IR_SCHEMA_VERSION_UNSUPPORTED`（缺失为 `IR_INVALID`）；`path` 指向顶层 | API JSON |
| W-B8-02 | 合法 IR（§4.9 示例）validate | 200 `valid=true`；`normalized_ir` 稳定；`compiled_hash` 非空且两次一致 | API JSON + 两次 diff |
| W-B8-03 | 非法引用：未知 rule 引用状态/参数/指标/周期；重复 rule.id | 422 对应码；`path` 精确定位；无 DB 写入 | API JSON + SQL |
| W-B8-04 | 条件树超深/超节点/含非白名单 op/字符串表达式 | 422 `IR_CONDITION_LIMIT_EXCEEDED` / `IR_INVALID`；不截断 | pytest 参数化 |
| W-B8-05 | 条件叶子缺 `tf`；`tf` 不在 timeframes；`evaluate_on` 不在 timeframes | 422 `IR_REFERENCE_UNKNOWN` / `IR_TIMEFRAME_UNSUPPORTED` | pytest |
| W-B8-06 | 执行周期非法（`30m`/`60m`）或大于 `min(evaluate_on)` | 422 `IR_EXECUTION_TIMEFRAME_INVALID`；不写库 | pytest |
| W-B8-07 | 参数解析顺序：顶层/规则/schema 默认三值 | 规则优先；越界/类型错/未知 key 422；未使用仅 warning | pytest |
| W-B8-08 | `position_policy.reverse/stack/adopt_external=true` | 422 `IR_POLICY_UNSUPPORTED`；false 通过 | pytest |
| W-B8-09 | `stages.trend_pullback` 两次编译 | `compiled_hash` 相同；展开 IR 含 conditions/state_machine/actions；`preset_ref` 正确 | pytest + JSON diff |
| W-B8-10 | 未知 preset/版本、预设参数越界 | 422 `IR_PRESET_NOT_FOUND` / `IR_PARAM_INVALID`；不写库 | pytest |
| W-B8-11 | 保存 IR 版本后再次修改同版本 | 只能新增版本；历史 IR/hash 不变；同版本篡改 409/422 | API + SQL |
| W-B8-12 | `GET /api/strategies/{id}` 历史策略 | `kind=LEGACY`、`plan=null`、`ir=null`、`runnable=false`；前端可读；启动/重跑被拒；无 500 | API JSON + 前端截图 |
| W-B8-13 | migration upgrade/downgrade（空库/有历史数据/有 RUNNING 实例） | 升级成功；历史行 `kind=LEGACY`；旧 pending 重命名为 archive 且旧名不存在；RUNNING 时整体拒绝；intent 无 TTL 列；状态/ownership/事件/归档有数据时 downgrade fail-closed；MIG 全绿 | `test.sh mig` + SQL |
| W-B8-14 | 数据覆盖检查：缺某 symbol 的 3m | 422 `IR_DATA_COVERAGE_MISSING`，列出 symbol/timeframe；不静默换周期 | API JSON |

### 15.2 运行时与无未来函数（B8-B）

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B8-15 | 条件树 AND/OR/NOT 真值表（含嵌套） | 与三值逻辑定义一致；UNKNOWN 不触发；OR 任一 TRUE 触发 | pytest 参数化 |
| W-B8-16 | 三值逻辑：指标不足 + AND/OR/NOT | AND 有 FALSE→FALSE；OR 有 TRUE→TRUE；NOT(UNKNOWN)=UNKNOWN | pytest |
| W-B8-17 | 闭合 bar：forming 更新不触发；final 触发一次；重复 final 不二次决策 | 只决策一次；forming 不写信号；重复写 `BAR_FINAL_CONFLICT`（内容不同） | pytest |
| W-B8-18 | 事件排序：同一 `close_ts` 执行成交先于信号评估；多周期按分钟升序 | 事件轨迹符合 `phase_rank`；回测/实盘共用排序函数（单测） | 单测输出 + timeline |
| W-B8-19 | lookahead：3m 事件时 15m 未来 bar 已加载未闭合 | 条件只读 as-of 最近闭合 15m；未来 bar 不影响；`lookahead_check=PASS` | pytest + 报告 |
| W-B8-20 | lookahead 注入违规（强制读未来） | 任务 `FAILED`；报告无成功指标；violations 列出事件/周期 | pytest + 任务状态 |
| W-B8-21 | 多品种：rb 缺数据/指标不足，i 正常 | rb 进入 `DATA_GAP`/UNKNOWN；i 正常触发；全局循环不中断 | pytest + timeline |
| W-B8-22 | 多品种持仓：rb/i 各自 ownership | 平 rb 不影响 i；ownership 行按 symbol 独立 | pytest + SQL |
| W-B8-23 | 同品种多规则：A 持仓、B 信号 | B 不得新开（stack=false）；A 平到 0 后 B 可开；B 反向信号不反手 | pytest + 事件 |
| W-B8-24 | ownership 生命周期：开仓→部分平→平 0 | `acquired_at/remaining_qty/released_at` 正确；释放事件一次 | pytest + SQL |
| W-B8-25 | 手工平仓：平到 0 / 未到 0 | 到 0 释放 ownership；未到 0 保持且其他规则不得新开 | pytest + 事件 |
| W-B8-26 | 外部持仓 + `adopt_external=false` | 拒绝开仓，`EXTERNAL_POSITION_BLOCKED`；ownership 不建立 | pytest |
| W-B8-27 | 账号隔离：A 账号持仓/ownership，切 B | B 规则不读取/不平 A；A retained 保留；事件正确 | pytest + SQL |
| W-B8-28 | 执行语义：信号 bar 收盘不成交；下一根执行 bar open 成交 | 成交价 = open ± 滑点；`trigger≠execution` 轨迹 | pytest + trades |
| W-B8-29 | 单根执行窗口：下一根执行 bar 缺失/不可交易/无行情；再给第二根可交易 bar | 开盘事件即 `CANCELLED` + 原因码；第二根不得成交/复活；无 `EXPIRED`/TTL 字段；不追价 | pytest + timeline + DB |
| W-B8-30 | 取消：反向新信号/规则禁用/状态退出/DRAINING | 旧 OPEN `SUPERSEDED/CANCELLED`；CLOSE 保留；事件齐全 | pytest |
| W-B8-31 | 换月：旧合约 intent + ownership | 旧 intent 取消；ownership.contract 更新；`ROLL_OWNERSHIP_MOVED` | pytest + SQL |
| W-B8-32 | 断线：md 中断/缺 bar 跨评估时点 | `DATA_GAP`；不评估/不开仓；恢复后从最近闭合 bar 对齐；不重复开仓 | pytest + timeline |
| W-B8-33 | 重启恢复：状态/ownership/intent | 不重复开仓；恢复只允许保护性平仓；audit/事件；水位不重置 | pytest + audit |
| W-B8-34 | 状态事件：seq 单调/跨重启不重置/append-only | 唯一键冲突不重复；事件字段完整；不可更新 | pytest + SQL |
| W-B8-35 | Redis 丢失重建 | 状态 API 回源 DB；交易不受影响；`source=db` | pytest + API |
| W-B8-36 | 回测 timeline：读写/分页/筛选/对齐 trades | 与事件 schema 一致；intent_id ↔ 成交；导出可用 | pytest + API + 文件 |

### 15.3 实盘、SDK 与可观测性（B8-C）

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B8-37 | 当前 SDK API 只读性：`position/orders/state` 返回 frozen | 修改抛错/无效；不改变运行时 | pytest |
| W-B8-38 | SDK 私有访问：`ctx._runtime`、`getattr`、`__dict__` | 保存 422 `SDK_PRIVATE_ACCESS`；运行时命中终止实例 | pytest + 事件 |
| W-B8-39 | SDK 禁止 import/网络/文件/子进程 | 保存拒绝；运行时沙箱无网络/无凭证；不产生副作用 | pytest + 沙箱证据 |
| W-B8-40 | SDK 下单只经 OrderIntent | worker 不直接 publish `trade.order`；父进程落库后执行；风控拒绝 → REJECTED | 单测 + 日志/事件 |
| W-B8-41 | 实盘风控：R-10/保证金/对账/行情 stale | 开仓拒绝；只减仓按 F-09-B 放行；不重试 | pytest + risk_events |
| W-B8-42 | 状态 API：每 symbol/rule、未声明、source | null 字段 `declared=false`；前端显示「未声明」；无 0 填充 | API JSON + 页面 |
| W-B8-43 | 事件 API：since_seq/过滤/分页 | 升序、无重复、has_more 正确；跨账号不可见 | API JSON |
| W-B8-44 | 归属 API：活动/已释放 | 只返回活动；字段完整；已释放不在 items | API JSON + SQL |
| W-B8-45 | 实例停止/删除 | Redis key 清理；事件保留/按策略清理；无残留心跳 | SQL + Redis 查询 |

### 15.4 前端与端到端（B8-D）

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B8-46 | 前端 IR 规则/条件树/状态机/动作/执行/冷却/参数；CODE 的 PLAN 表单 | 结构化控件；无画布；AND/OR/NOT 可嵌套；tf 仅来自 IR；CODE 不出现规则/条件表单；无 TTL 控件 | 真实浏览器 DOM + 截图 |
| W-B8-47 | 前端保存非法 PLAN/IR（PLAN 缺规则/重复 ID/执行周期非法/规则与入口不一致/IR 缺 tf/true 保守开关） | 422 定位字段；弹窗保留；不写库 | 浏览器 + API |
| W-B8-48 | 常用策略表单 → 自动 PLAN → expand 预览 → 保存 | PLAN `source=form_generated` 且与 IR 规则一一对应；预览只读；保存后版本 IR 为展开结果 + preset_ref；hash 一致 | 页面 + API |
| W-B8-49 | 实例状态面板 | 按 symbol×rule；ownership/data_gap；未声明；PLAN 来源；内部枚举中文化 | 浏览器 DOM + 截图 |
| W-B8-50 | 回测详情规则表/时间线 | PLAN/规则/周期/信号来源/取消原因；筛选/分页；与 API 一致 | 浏览器 + 截图 |
| W-B8-51 | E2E：创建 IR 策略 → 回测 15m→3m → 查看 timeline | 任务 SUCCEEDED；报告含 PLAN/规则/取消原因；timeline 有状态/intent/成交；`lookahead_check=PASS` | `test.sh e2e tests/e2e/strategy_ir.spec.ts` |
| W-B8-52 | E2E：创建 IR/CODE 实例（SIM）→ 启动 → 状态面板 | 实例进入 RUNNING；面板显示 runtime_kind/PLAN 来源/规则状态；门禁未 PASS 时仅允许合成 tick 受控验证、不得宣称实盘可用；停止后清理 | E2E + API + 门禁证据 |

### 15.5 旧路径退役、切换与门禁（B8-E）

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B8-53 | 历史策略：创建新版本/创建实例/启动/重跑回测 | 以 `LEGACY` 为基底或启动/重跑均 422 `LEGACY_STRATEGY_RETIRED`/`LEGACY_BACKTEST_READONLY`；历史报告可读；无旧运行时调用 | pytest + API + 日志 |
| W-B8-54 | 旧策略只读与 IR/CODE 策略同账号并存 | 旧策略不运行、不写事件/intent；IR/CODE 正常；账号切换语义一致；无旧 pending 写入 | pytest + SQL |
| W-B8-55 | 切换演练：停旧实例→备份→upgrade→启动新服务→LEGACY 读取→降级评估 | 停运后无 RUNNING；旧 pending 只存在 archive；旧表名/旧运行时引用不存在；历史回测只读；有数据时降级 fail-closed | MIG 输出 + SQL + grep 证据 |
| W-B8-56 | 全量门禁 + 能力门禁 | 受影响 pytest + R1（批次）+ R0（收口一次）、MIG、`vue-tsc`、Vitest、指定 E2E 全绿；tick 压测 PASS 或实盘启动被拒证据齐全 | 命令输出/退出码 + 压测报告 |
| W-B8-57 | 证据索引 | 每批证据目录/文件/命令/退出码齐全；BLOCKED/EXEMPT 有原因与负责人 | 验收汇总 |

### 15.6 STRATEGY_PLAN、自定义代码与切换（B8-A/C/E）

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B8-58 | `POST /api/strategies/plan/validate`：缺 PLAN、缺 `schema_version`、`schema_version=2` | 422 `PLAN_MISSING` / `PLAN_INVALID` / `PLAN_SCHEMA_VERSION_UNSUPPORTED`；`path` 指向顶层；不写库 | API JSON + SQL |
| W-B8-59 | PLAN：universe 空/未注册品种；evaluation 空/不支持周期；execution=`30m` 或大于 min(evaluation) | 422 `PLAN_UNIVERSE_INVALID` / `PLAN_TIMEFRAME_INVALID`；逐项 path；不写库 | pytest 参数化 |
| W-B8-60 | PLAN：rules 空/重复 id/name 或 summary 空；CODE entrypoints 缺 key/多 key | 422 `PLAN_INVALID` / `PLAN_DUPLICATE_RULE_ID` / `PLAN_RULE_MISMATCH`；不写库 | pytest |
| W-B8-61 | PLAN 注入 `conditions/actions/state_machine/params`；运行注入 PLAN 条件/动作 | 保存 422（`additionalProperties=false`）；即使绕过保存，运行时也不读 PLAN、不产生信号 | pytest + 运行轨迹 |
| W-B8-62 | 常用策略表单生成 PLAN；自定义代码创建页 | 表单生成 `source=form_generated` 且与 IR 规则一一对应；自定义代码只出现 PLAN 元数据 + 代码，不出现规则/条件/状态机表单 | 浏览器 DOM + 截图 + API |
| W-B8-63 | 保存后修改 PLAN/IR；实例启动；运行评估；报告/监控读取 | 同版本不可改；只能新版本；`plan_hash` 不一致启动 422；运行只读 `runtime_config`、不解析 PLAN；报告/监控用 `plan_snapshot`；CODE 标 `plan_source=custom_code` | API + SQL + 报告 + 运行轨迹 |
| W-B8-64 | tick 能力门禁：2026-11-16 压测（86 品种订阅/开盘延迟/可交易性/负载） | PASS → 可宣称实盘 `next_open` 可用；未 PASS/失败 → 实盘启动 422 `EXECUTION_CAPABILITY_UNAVAILABLE`，不得用 bar 收盘降级冒充；记录复裁结论 | 压测报告 + API JSON |

## 16. R-23 拆分 delta 建议（本页不修改 `current.md`）

> 本节只给 product 的更新建议；不改需求状态、不改冻结版本号。建议在 B8 派发前由 product 以
> **v3 delta** 方式冻结；B8 验收后按证据逐项回写。旧 R-23 的实质验收语义全部保留，仅配置形态改为 IR。

### 16.1 R-23 主条口径 delta

| 项 | 原（v2 FROZEN 2026-11-14） | 建议 delta |
|---|---|---|
| 配置形态 | 每条规则 `context → trigger` 二段式 | **STRATEGY_PLAN + Strategy IR v1 / CODE**：常用策略规则 = 多周期条件树 + 命名状态机 + 动作 + 执行/冷却；自定义代码 = PLAN + 代码；context/trigger 由条件叶子 `tf` + `evaluate_on` 表达。 |
| 自定义代码说明 | 仅代码/参数，无统一策略说明 | `CODE` 必填 `STRATEGY_PLAN`（universe/timeframes/rules name/summary/execution）；PLAN 不参与执行，只用于 UI/报告/监控。 |
| 执行等待 | 同周期下一根 final / TTL | pending 只活到下一根执行周期开盘；未到/失效/行情异常立即取消；不设 1–3 根 TTL。 |
| 兼容层 | 旧 pending 双表、旧运行时兼容 | 取消兼容层：无旧 pending 双表、无旧策略运行兼容；历史回测只读，旧实例停止，旧代码需迁移/重写。 |
| 每周期独立指标/ATR | 保留 | 保留；指标操作数带 `tf` 与独立 params；缓存按 `(symbol,tf)` 隔离。 |
| 只用闭合 bar | 保留 | 保留并加严：as-of、stale_gap、迟到丢弃、lookahead 检查。 |
| 持仓归属 | 「同品种持仓归属开仓规则，平到 0 释放」 | 保留；新增 ownership 表与唯一约束；`CLOSE scope=rule`。 |
| 默认保守开关 | `reverse=false/stack=false/adopt_external=false` | 保留；v1 只允许 false，true 422。 |
| 回测/实盘同构 | 「共用同一配置与 domain 代码」 | 保留；同构限定为事件/评估/ownership/intent/风控/事件 schema；价格源差异显式记录。 |
| 驳回/替代记录 | 无 | 记录「context→trigger 二段式」被本 IR 口径替代；旧表述标 SUPERSEDED，不删除历史。 |

### 16.2 建议子项拆分（供 current.md §7.1.4 / §3 / §4 / §6 使用）

| 建议 ID | 子项 | 对应本页 | 建议验收映射 |
|---|---|---|---|
| R-23.1 | PLAN + IR 契约与编译（PLAN schema、schema_version、rules、universe、conditions、stages、actions、execution、cooldown、params/schema） | §4、§3.1/§3.1.1 | W-B8-01～11、58～63 |
| R-23.2 | 多周期多品种运行时（事件排序、闭合 bar、独立状态、去重、断线、无未来函数） | §5、§3.2 | W-B8-15～22、32～36 |
| R-23.3 | 执行语义（trigger≠execution、next_open、单根执行窗口、取消矩阵） | §6、§3.3 | W-B8-28～31 |
| R-23.4 | 持仓归属与保守策略（ownership、reverse/stack/adopt_external） | §5.4、§3.4 | W-B8-23～27 |
| R-23.5 | 自定义代码 PLAN + 当前 SDK 与实盘风控（只读 API、OrderIntent、沙箱） | §7、§3.5 | W-B8-37～41、58～63 |
| R-23.6 | 可观测性（状态事件、Redis 当前态、DB 历史、API、回测时间线、未声明） | §8、§3.6 | W-B8-34～36、42～45 |
| R-23.7 | 数据模型/迁移/版本兼容/旧策略退役 | §9、§3.7 | W-B8-12～14、53～55 |
| R-23.8 | 回测样例与验收（15m→3m、1h→15m、报告/时间线） | §15.2/§15.4 | W-B8-19～20、51～52 |
| R-23.9 | 能力门禁与切换（tick 压测门禁、LEGACY 退役、旧 pending 归档） | §6.2、§9.2/§9.3 | W-B8-13、53～56、64 |

> 建议 R-23 主状态在 B8 派发时保持 `MISSING`；B8-A/B 完成后按子项回写 `IMPLEMENTED_UNVERIFIED`/`PARTIAL`；
> B8-E 全部证据齐全后才将主条升级 `VERIFIED_DONE`。不得用「单批回测通过」覆盖未完成的实盘/恢复/前端子项。

### 16.3 关联需求/Q/D 的 delta 建议

| 对象 | 当前 | 建议 |
|---|---|---|
| R-11.9 多周期（扫描/报告） | `PARTIAL`；扫描单信号周期 | 拆 `R-11.9.1` 扫描支持 IR 规则/多周期；`R-11.9.2` 报告映射（规则/周期/信号来源）；`R-11.9.3` 前端扫描表单多周期。由 B8-B/D 承接；扫描是否支持 IR 规则集需 product 确认（见 §18）。 |
| Q18 多周期配置形态 | 多规则 context→trigger | 更新为「STRATEGY_PLAN + IR 规则 + 条件树 + 状态机；自定义代码用 PLAN + 代码；context/trigger 由条件 `tf`/`evaluate_on` 表达」。 |
| P-28 | 多周期多规则与持仓归属缺失 | 按 R-23.1～R-23.9 拆分；B8-B 关闭回测部分、B8-C 关闭实盘/归属、B8-D 关闭前端、B8-E 关闭切换/退役。 |
| D-04 R-23 数据模型 | OPEN | 本设计 §9 给出数据模型，建议 D-04 关闭（由 architect 输出）。 |
| D-02 多周期数据覆盖 | OPEN | 不阻塞设计；B8-A 需 backend 提供「所需 (symbol,timeframe) 覆盖报告」；验收样例选覆盖完整品种，缺失明确 422。 |
| SRC-1114-MTF | 冻结上下文原话（context→trigger） | 保留原话作为历史；新增 `SRC-1115-STRATIR` 记录用户 2026-11-15 指令「重写 B8 设计，替代旧 context→trigger 二段式」；旧 SRC 标口径 SUPERSEDED。 |
| 冻结版本 | v2 FROZEN 2026-11-14 | 建议 product 开 v3 delta（只增 R-23 拆分、PLAN 口径、执行单根窗口、兼容层取消，不改其他冻结项）。 |

### 16.4 current.md 建议更新位置（供 product 执行）

- `§0.3` 需求计数：R-23 拆为 9 子项后重新计数，避免「场景 DONE ≠ 需求 DONE」。
- `§0.4` 回写记录：新增 B8-A～E delta 行。
- `§2` 需求总表：R-23 行改为子项索引；R-11.9 拆子项。
- `§3` 旅程/操作矩阵：`BT-ACT-28/29/30/44`、`STRAT-ACT-12` 增加 IR 入口与状态面板步骤。
- `§4/§5` 覆盖矩阵：新增 IR/运行时/ownership/断线/取消/OR/lookahead 组合。
- `§6` 验收矩阵：R-23.1～R-23.9 行；R-11.9.1～3 行。
- `§7.1.4`：替换为 PLAN+IR/CODE 口径 + 子项；保留旧口径 SUPERSEDED 说明。
- `§8/§9/§10`：状态/证据/门禁同步。
- `§11.3`：决策 Q18 更新；`§12` delta 追加 B8。
- `README.md`：稳定索引中的 R-23 描述同步。

## 17. 风险与冲突点（需主 agent/用户裁决）

1. **口径替代与冻结版本冲突（最高优先级）**：用户已明确要求以「PLAN + IR / CODE」替代 context→trigger、取消 TTL 与兼容层，但 `current.md` 仍为 v2 FROZEN，R-23 验收条款按旧二段式表述。若不在 B8 派发前冻结 v3 delta，test/reviewer 会按旧条款判 IR 设计「不符合需求」。**建议**：product 先按 §16 冻结 delta，再派 B8-A。
2. **实盘 `next_open` 的 tick 能力门禁（阻塞 B8-C 实盘宣称）**：现有 `strategy_core` 只消费 `md.bar`，PENDING 在下一根同周期 final 执行，无法在「执行 bar 开盘」发单。**2026-11-16 压测前不得宣称实盘 `next_open` 可用**；压测不 PASS 时实盘启动 fail-closed，不得退化为「bar 收盘后下单」，降级语义需用户重新裁决。
3. **旧实例切换是硬停运**：取消兼容层意味着切换时所有旧实例停止、旧代码策略需迁移/重写。风险是用户策略中断、需人工重建实例。**缓解**：切换前冻结策略清单、备份 DB/代码、提供 `LEGACY` 只读与迁移指引；migration 遇 RUNNING 整体 fail-closed，不做“边跑边迁”。
4. **PLAN 与代码行为漂移**：自定义代码的 PLAN 是用户声明，可能与实际代码不一致；PLAN 不参与执行，监控/报告只能展示声明骨架。**缓解**：PLAN 规则与 entrypoint 强校验、`plan_source=custom_code` 标注、执行事件优先、`PLAN_DRIFT` 告警；不得用 PLAN 验收交易行为。
5. **回测/实盘价格源差异**：`bar.open` 与首个 tick 不可能逐笔一致；同构只能保证语义/事件/风控一致。验收不得要求回测成交价等于实盘；报告必须标注 `execution_price_source`。
6. **跨品种原子性**：实盘多品种 bar 到达乱序，无法保证「同一时刻」跨品种原子。设计以单 symbol 事件水位 + 执行时账户快照风控替代；若产品要求跨品种净额/同刻裁决，属非目标（§19）。
7. **事件落库写放大**：`BAR_EVALUATED` 默认不落库，可能与「可观测即默认」原则产生张力。设计以「动作/状态/风控全量落库 + 调试开关 + 回测 timeline」折中；若审计要求全量评估落库，需要单独的写放大评估与存储方案。
8. **配额口径**：IR/CODE 订阅 = universe × timeframes，可能放大现有「订阅品种数」配额。建议配额仍按 symbol 去重（沿用现有口径），timeframes 不单独计费；需 product/后端确认，避免用户创建实例时被误拒。
9. **数据覆盖（D-02）**：部分品种分钟历史有源限制缺口；IR 样例必须选覆盖完整品种（如 rb/i），并在验收证据中列出覆盖报告；不得静默用其他周期替代。
10. **状态恢复与柜台对账**：ownership 与柜台不一致时只允许减仓；若长期不一致，需要人工处置流程（清仓/重置归属）。设计不自动清空/猜测，避免误释放。
11. **预设语义固化**：`trend_pullback` 等预设的具体条件/参数会直接影响策略行为；预设必须版本化并冻结编译结果，避免「升级预设导致历史 IR 行为变化」。本设计已要求保存展开 IR，但预设实现仍需 reviewer 重点审。
12. **前端复杂度与 UI 规格同步**：条件树 + 状态机 + 动作 + 执行表单信息量大，可能超出现有弹窗模式。建议 B8-D 在详情页内做分区/折叠，而不是单弹窗；是否改用独立编辑页需 UI 决策。UI 口径已由 `docs/features/strategies.md`《策略向导与详情 UI（B8-D）》收口（无 TTL、PLAN 展示、LEGACY 只读）。

## 18. 待决策（只列真正阻塞实现派发的项）

| # | 问题 | 选项 | 建议 | 阻塞范围 |
|---|---|---|---|---|
| D-B8-01 | 2026-11-16 tick 压测结果：tick 执行时钟能否支撑实盘 `next_open`（86 品种、开盘延迟、可交易性、负载）？ | A PASS，按本设计实盘；B 不 PASS，实盘停启并重新裁决降级语义 | **A 才能宣称实盘可用**；B 时不得用 bar 收盘/下一根 final 冒充，B8-C 实盘部分保持 BLOCKED | B8-C 实盘启动、W-B8-52/64、R-23.3 |
| D-B8-02 | 旧实例硬停运与旧代码迁移窗口由谁确认、何时执行？ | A 用户确认窗口后 B8-E 统一停运；B 暂不切换，继续旧系统 | **A**：本设计已取消兼容层；无明确窗口则 B8-E 不执行，旧系统维持现状，但不得宣称 B8 完成 | B8-E 切换、W-B8-53～55 |

> 已裁决、不再列入决策：自定义代码采用 `CODE` + 必填 PLAN（按「自定义代码不出现规则表单」收敛，原 `IR_PLUS_CODE` 不再保留；若产品坚持 IR+代码混合需另行裁决）；pending 无 TTL、单根执行窗口；取消旧 pending 双表与旧运行时兼容；常用策略自动生成 PLAN。非阻塞事项（扫描是否支持 IR 规则集、前端是否独立编辑页、事件全量评估落库审计）在对应批次内确认。

## 19. 非目标（明确不做）

1. **原始状态机画布/自由拖拽图编辑器**：v1 只做规则列表 + 条件树 + 状态×转移表格；不做可视化连线/节点画布。
2. **跨品种净额/组合对冲**：不做跨品种 netting、配对/价差/篮子策略；ownership 仍按单品种，组合风控沿用现有账户级 R-10/保证金。
3. **期权多腿**：不做期权、组合保证金、多腿策略；品种范围仍为期货。
4. **HFT/微秒级执行**：不做盘口级做市、低延迟撮合、亚毫秒调度；执行以 bar/tick 事件为粒度。
5. **任意脚本/DSL `eval`**：IR 条件树只允许白名单 op/indicator；不做用户自定义函数、正则、循环、表达式字符串。
6. **规则级独立执行周期**：v1 全策略一个执行周期；不做每条规则不同 execution timeframe。
7. **自动反手/加仓/接管外部持仓**：`reverse/stack/adopt_external` v1 只允许 false；true 属未来需求。
8. **前端指标编辑器/策略优化器**：不做指标公式编辑器、遗传算法/自动调参；扫描沿用现有能力。
9. **旧 pending/旧运行时兼容层**：不做双表、不做旧 `StrategyRuntime` 运行兼容；旧 pending 只归档，旧策略只读，旧代码需迁移/重写。
10. **多根 TTL/跨 bar 等待/追价**：pending 只到下一根执行周期开盘；不做 1–3 根 TTL、秒级等待、顺延或追价。
11. **IR 与代码混合（IR_PLUS_CODE）**：不做同一版本内 IR 规则 + 代码扩展；自定义代码走 `CODE` + PLAN，常用策略走 `IR`。
12. **重跑历史回测**：历史报告只读保留；不用旧运行时/旧代码重跑，避免新旧语义混算。
13. **回测与实盘逐笔成交一致**：不承诺；只承诺语义/事件/风控一致，价格源差异显式记录。
14. **跨账号持仓合并/迁移**：账号切换沿用 W-MA retained，不迁移 ownership 到新账号。
15. **实时推送大改**：v1 状态面板可用轮询；SSE/WebSocket 推送可作为后续优化，不是本设计前提。

## 20. 命名与生命周期

- 本设计页：`docs/features/strategy-ir-and-runtime.md`（用户指定路径）。
- B8 执行交接物（建议）：`docs/agents/b8-execution.md`，按 `B8-A/B/C/D/E` 分节，只写每批范围/不变量/交付物/证据命令；本页作为契约源。
- 验收编号：`W-B8-01`～`W-B8-64`；证据目录 `backend/data/acceptance/<YYYYMMDD>/b8a|b8b|b8c|b8d|b8e/`。
- PLAN/IR JSON Schema（实现批）：建议 `.../trading/domain/strategy_plan/schema_v1.json` 与 `.../strategy_ir/schema_v1.json`；预设版本常量同目录。
- migration：按现有 12 位 hash 命名，新增一条（或按批最多 2 条）；不得修改已执行 migration。
- 生命周期：B8 验收闭环后，由 product 把永久教训沉淀到 `docs/agents/backend.md`/`frontend.md`/`architect.md` 的「重复劳动预警」与设计基线，然后删除本页与 `b8-execution.md`；git 历史保留。需求状态由 product 按 §16 回写 `current.md`。
- 本页不写实现代码；实现中的技术细节（类名、函数拆分、SQL 细节）由实现角色裁决，但不得违反 §3 不变量与 §16 口径。

## 附录 A：IR 规则/预设展开片段（示意）

`trend_pullback` 展开后的关键结构（省略参数）：

```json
{
  "timeframes": ["3m", "15m", "60m"],
  "evaluate_on": ["3m"],
  "conditions": {
    "op": "AND",
    "args": [
      {"op": "CMP", "left": {"kind": "INDICATOR", "name": "ema", "params": {"period": 20}, "tf": "60m"}, "cmp": "GT", "right": {"kind": "INDICATOR", "name": "ema", "params": {"period": 60}, "tf": "60m"}},
      {"op": "CMP", "left": {"kind": "BAR_FIELD", "field": "close", "tf": "3m"}, "cmp": "GT", "right": {"kind": "INDICATOR", "name": "ema", "params": {"period": 20}, "tf": "15m"}}
    ]
  },
  "state_machine": {
    "initial": "IDLE",
    "states": {
      "IDLE": {"on": [{"to": "ARMED", "when": {"op": "CMP", "left": {"kind": "BAR_FIELD", "field": "close", "tf": "3m"}, "cmp": "GT", "right": {"kind": "INDICATOR", "name": "ema", "params": {"period": 20}, "tf": "15m"}}}]},
      "ARMED": {"on": [{"to": "IN_POSITION", "when": {"op": "CMP", "left": {"kind": "BAR_FIELD", "field": "close", "tf": "3m"}, "cmp": "CROSS_OVER", "right": {"kind": "INDICATOR", "name": "ema", "params": {"period": 20}, "tf": "15m"}}, "actions": [{"type": "OPEN", "direction": "LONG", "lots": "risk", "stop": {"kind": "ATR", "mult": 2, "tf": "15m"}}]}]},
      "IN_POSITION": {"on": [{"to": "IDLE", "when": {"op": "CMP", "left": {"kind": "POSITION", "field": "quantity", "symbol": "self"}, "cmp": "LTE", "right": {"kind": "CONST", "value": "0"}}}]}
    }
  },
  "actions": [{"type": "CLOSE", "scope": "rule"}],
  "execution": {"mode": "next_open"},
  "cooldown": {"after_open_bars": 1, "after_close_bars": 1, "scope": "entry"}
}
```

## 附录 B：状态/归属/意图状态机速查

| 对象 | 状态 | 迁移 |
|---|---|---|
| instance | `STOPPED/STARTING/RUNNING/RECOVERING/DRAINING` | 沿用现有；IR/CODE 实例有 `runtime_kind`；`LEGACY` 不可启动。 |
| symbol×rule | `NORMAL/DATA_GAP/ERROR/PAUSED` | 数据缺口/异常/人工暂停；恢复需数据补齐/人工确认。 |
| state machine | 由 IR 声明 | 转移按声明顺序首个 TRUE；状态持久化；非法状态 → RECOVERING。 |
| intent | `PENDING → EXECUTING → EXECUTED` | `PENDING` 只到下一根执行 bar 开盘：`PENDING → CANCELLED/REJECTED/SUPERSEDED`；无 `EXPIRED`；`EXECUTING → UNKNOWN → 终态`。 |
| ownership | `ACTIVE → RELEASED` | 平到 0/换月/账号切换/配置释放；释放原因必填。 |
| 事件 | append-only | `seq` 单调；不可更新/删除（保留策略清理除外）。 |

## 附录 C：与现有代码的映射（实现批参考，非实现代码）

| 现有 | IR 路径 | 处理 |
|---|---|---|
| `StrategyRuntime` + `Strategy.on_bar` | `IrRuntime` / `CodeRuntime` | 当前 runtime：`IR` 走 `IrRuntime`，`CODE` 走 `CodeRuntime`。 |
| `MultiPeriodBacktestEngine` | `IrBacktestEngine` | 当前回测引擎；历史报告只读。 |
| `strategy_pending_signals` | `strategy_order_intents` | 当前 intent 单表。 |
| `strategy_instances.state` | `strategy_symbol_states` | `IR`/`CODE` 实例的 per-symbol 状态在 `strategy_symbol_states`。 |
| `strategy_logs` | `strategy_state_events` + `strategy_logs` | 结构化事件在 `strategy_state_events`；用户文本日志在 `strategy_logs`。 |
| `SignalPipeline` | `OrderIntent` → 风控 → `OrderCommand` | 保留风控/仓位计算；intent 为当前入口。 |
| `BacktestReport.config.signal_intervals` | `config.rules/timeframes/ir_schema_version` | 当前报告字段。 |
| `strategy_backtest.build_strategy_report` | IR report builder | 当前 report builder。 |

---

> **经验教训（待主 agent 沉淀）**：本设计确认「多周期多规则」的真正难点不是配置字段，而是
> ①事件时钟与闭合 bar 的 as-of 语义；②持仓归属与手工/外部平仓的释放；③实盘 next_open 与现有
> bar-final 执行路径的差异（tick 是能力门禁，不是实现细节）；④PLAN 的边界——它只能服务展示/报告/监控，
> 执行调度必须复制为 runtime_config，否则「不参与执行」会在 CODE 路径自我矛盾；⑤取消兼容层后，
> 切换是硬停运+用户迁移，不是代码兼容问题。后续设计若只加字段不加运行时语义，会在
> lookahead/归属/取消/切换四处返工。




