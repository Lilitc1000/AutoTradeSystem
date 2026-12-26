# STRATEGY_PLAN / Strategy IR v1 与多周期多品种运行时契约

> 需求状态以 `docs/features/requirements/current.md` 为准；待办/阻塞以 `docs/backlog.md` 为准。本文是领域契约，不记录历史验收/批次流水。
> 范围：`STRATEGY_PLAN` + `Strategy IR v1` / `CODE` 的 schema、多周期多品种运行时、执行/归属/失败语义、数据模型与 API 契约。
> 当前扫描口径：支持策略最新 `IR` 或 `CODE` 且 `runnable`；参数由版本 `params_schema` 生成（仅 int）；CODE 候选 = 信号周期 × 网格，IR 候选 = 网格组合（不乘信号周期），IR 品种/周期以 PLAN 冻结为准、不复权、不走 bwrap。
> 口径说明：本契约采用「规则 = 多周期条件表达式树 + 命名状态机 + 动作 + 执行/冷却」，替代旧 `context→trigger` 二段式；历史验收与实现过程查 git 与 `backend/data/acceptance/`。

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
| INV-PLAN-04 | 保存时基本校验必过：`universe` 非空且 symbol 已注册；`timeframes.evaluation` 非空且周期受支持；`execution` ∈ `{1m,3m,5m,15m}`（IR/模板；CODE `custom_code` 额外允许 `30m`，用于 30m 执行研究）且不大于 `min(evaluation)`；`rules` 非空、`rule.id` 唯一且匹配 `^[a-z][a-z0-9_]{1,63}$`；每条 rule 的 `name/summary` 非空、`execution.timeframe` 与顶层一致、`mode` 仅 `next_open`。任一失败 422 `PLAN_INVALID`/`PLAN_DUPLICATE_RULE_ID`/`PLAN_TIMEFRAME_INVALID`，整体不写库。 |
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
| INV-EX-05 | 取消路径必须显式且落事件：反向新 intent、规则禁用（`CANCELLED`）、状态机退出（`CANCELLED`）、账号切换/DRAINING（OPEN `CANCELLED`，CLOSE 保留）、换月合约失效（`CANCELLED`）、账号不匹配（`REJECTED`）、数据缺口（`CANCELLED`）、执行开盘未到/不可交易/行情异常（`CANCELLED` + 原因码）、风控拒绝（`REJECTED`）。v1 不产生 `EXPIRED`。 |
| INV-EX-06 | 实盘执行必须经 `OrderIntent → 风控（R-10/保证金/对账/行情新鲜度/账号门控）→ OrderCommand`；任何风控拒绝写 `INTENT_REJECTED` + 原因码，不重试、不降级为市价。只减仓动作按 F-09 决策 B 放行。 |
| INV-EX-07 | 回测成交价 = 下一根执行 bar 的 `open ± 滑点`，不得用信号 bar 的 close 成交；实盘以执行 bar 开盘后的首个可交易 tick/盘口为参考价，开盘窗口取不到则立即取消。回测/实盘报告均记录 `execution_price_source`。 |
| INV-EX-08 | 订单提交结果未知（超时/无回报）时 intent 进入 `EXECUTING/UNKNOWN`，由订单状态机与对账收敛；禁止在未知状态重复下单；收敛后写终态事件。 |
| INV-EX-09 | 实盘 `next_open` 是**能力门禁**：只有 tick 执行时钟通过 2026-11-16 压测（订阅/延迟/开盘可交易性/86 品种负载）并产出 PASS 证据后，才可宣称实盘可用。未 PASS 前不得以「bar final 后下单」等降级路径冒充 `next_open`；LIVE 实盘启动 fail-closed（`EXECUTION_CAPABILITY_UNAVAILABLE`），降级语义须重新裁决；SIM/回测可用合成 tick 做受控验证，但不得作为实盘能力证据。 |

### 3.4 持仓归属与保守策略

| ID | 不变量 |
|---|---|
| INV-OWN-01 | 同 `(account_id, symbol)` 最多一条活动 ownership（`released_at IS NULL`）；ownership 记录 `rule_id/contract/direction/opened_qty/remaining_qty/acquired_at`。 |
| INV-OWN-02 | 开仓成交后 ownership 归开仓规则；未平到 0 前其他规则不得对同品种新开/加仓（`stack=false`）；平到 0 才置 `released_at` 并释放。 |
| INV-OWN-03 | IR 的 `CLOSE` 只能平本规则 ownership 的数量（`scope=rule`）；可选 `lots` 为部分平仓，数量 ≤ remaining_qty，超过 fail-closed；规则不得平其他规则持仓。平台手工平仓/保护单走独立通道，不受此限，但必须更新 ownership。 |
| INV-OWN-04 | 手工/外部平仓以柜台/成交回报为准：平到 0 → 释放 ownership + 事件；未到 0 → 保持归属，且其他规则不得新开。 |
| INV-OWN-05 | `adopt_external=false`：启动/运行中发现同账号同品种已有非本实例持仓时，本实例不得开仓、不建立 ownership，写 `EXTERNAL_POSITION_BLOCKED`；不得静默接管。 |
| INV-OWN-06 | ownership 必须带 `account_id` 并按账号隔离；账号切换后旧账号 retained 持仓的 ownership 不迁移到新账号，新账号规则不得读取/平掉旧账号持仓。 |
| INV-OWN-07 | 换月（roll）时 ownership 的 `contract` 随持仓迁移更新；旧合约上的活动 intent 必须先 `CANCELLED`；迁移写 `ROLL_OWNERSHIP_MOVED`。 |
| INV-OWN-08 | 重启恢复后 ownership 必须与柜台持仓/本地成交投影一致；不一致时实例进入 `RECOVERING`，只允许保护性平仓/减仓，禁止新开，等待对账/人工确认。 |

### 3.5 当前 SDK（`strategy_sdk`）与沙箱

| ID | 不变量 |
|---|---|
| INV-SDK-01 | SDK 只暴露声明式只读/意图 API：`bars()`、`indicator()`、`position()`、`orders()`、`state()`、`set_phase()`、`set_reason()`、`open()`、`open_limit()`、`cancel_order()`、`close()`、`cancel()`、`update_protective()`；返回值必须不可变（frozen/只读视图）。 |
| INV-SDK-02 | 自定义代码可实盘，但只能通过 `OrderIntent` 出口；禁止直接改持仓/账户、发网络请求、读写文件、访问 DB/Redis、创建子进程、动态导入。保存时静态校验 + 运行时沙箱双重 fail-closed。 |
| INV-SDK-03 | SDK 代码必须在每实例 bwrap 沙箱 worker 内执行；父进程独占 DB/Redis/CTP/文件 IO；worker 不接收凭证/socket；崩溃退避沿用 4/8/16/30s。 |
| INV-SDK-04 | 当前 SDK 禁止访问 `_` 开头的内部属性（`ctx._runtime` 等）；`Context` 不得持有可写 runtime 引用；静态校验命中即 422 `SDK_PRIVATE_ACCESS`，运行时命中即终止该实例并写事件。 |
| INV-SDK-05 | `CODE` 只允许当前 SDK API（`open/open_limit/cancel_order/close/cancel/set_phase/set_reason/state`），不得使用 `buy/sell/close` 路径；`open_limit`/`cancel_order` 在 CODE 回测与 CODE LIVE/SIM（B-02 P2b）启用，IR 未支持 resting。 |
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
| `universe` | object | 是 | `{"mode":"symbols","symbols":[...]}` 或 `{"mode":"auto_turnover",...}`（§16，自动跟踪品种范围）；两种形态严格互斥，未实现 `group`。 |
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

1. `universe` 为 `symbols`（非空、symbol 已注册且非 NO_SOURCE）或 `auto_turnover`（7 键 policy、缺省值规范化时物化、auto/static 严格互斥，见 §16）；`timeframes.evaluation` 非空且周期受支持。
2. `execution` ∈ `{1m,3m,5m,15m}`（IR/模板；CODE `custom_code` 额外允许 `30m`，仍须不大于 `min(evaluation)`）。
3. `rules` 非空、≤64；`id` 唯一且匹配 `^[a-z][a-z0-9_]{1,63}$`；`name/summary` 非空。
4. 每条 rule 的 `execution.timeframe` = 顶层 `execution`，`mode=next_open`。
5. `IR`：PLAN 与 IR 的 rule id 集合、universe、timeframes 完全一致（auto 的 universe 必须与 PLAN 规范化对象全字段相等）；`CODE`：PLAN rule id 集合 = `code.entrypoints` key 集合。
6. PLAN 不得含可执行字段；不得以 PLAN 替代 `PARAM_SCHEMA` 做参数校验。

### 4.1 IR 顶层（仅 kind=IR）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | int | 是 | 固定 `1`。 |
| `meta` | object | 否 | `name/description/tags`；不参与交易语义。 |
| `universe` | object/array | 是 | 必须与 PLAN 完全一致；`{"mode":"symbols","symbols":["rb","i"]}`（旧数组简写仅静态）或 `{"mode":"auto_turnover",...}`（§16）。 |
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
| `CLOSE` | `scope: "rule"`（v1 只允许）；可选 `lots: 正整数` | 产生平仓 OrderIntent；数量 = 本规则 ownership.remaining_qty（省略 `lots`）或 `lots` 指定的部分手数；超过可平 → `INTENT_REJECTED:QUANTITY_EXCEEDS_POSITION`；无持仓 → NOOP+事件。 |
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
2. 部分平仓（保护单/手工/**CODE `ctx.close(lots=N)`**）→ 更新 `remaining_qty`；到 0 → `released_at` + `release_reason`。v1 `stack=false`，不允许加仓。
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
| `ctx.orders(symbol=None)` | 未完成 intent/order 只读列表 | 不含其他账号/实例；CODE 回测还包含当前排队/活动 resting LIMIT（`PENDING_SUBMIT`/`RESTING`，带 `limit_price/ttl_bars/client_order_id/order_id`）。 |
| `ctx.membership()` | `MembershipView {active, exit_only, staged, entry_blocked, effective_trading_day}`（不可变 frozenset/bool/date） | 只读名单视图；static 默认 `active`=实例订阅品种、`exit_only/staged=∅`、`entry_blocked=false`；auto 由父进程注入冻结 membership state（live 每 bar 注入；回测/沙箱 worker 同语义；auto dry-run 用合成样本 `rb/i/TA`）。 |
| `ctx.instrument(symbol)` | `InstrumentView {symbol,name,exchange,multiplier,tick_size,margin_rate}` 或 `None` | 只读品种元数据；`Decimal` 金额/乘数；未知/未订阅返回 `None`（不抛错、不建仓）；来自当前 registry/目录（非 PIT，见 §16）。 |
| `ctx.instruments()` | `Mapping[str,InstrumentView]`（只读 MappingProxy） | 当前 active ∪ exit-only ∪ staged 的元数据全集；static 默认=订阅品种；auto 需父进程注入，不完整时只含已知项。 |
| `ctx.state(symbol=None)` | 当前 symbol/rule 的 state dict 副本 | 只读副本；修改需 `save_state`/`set_*`。 |
| `ctx.set_phase(value, symbol=None)` | 写 phase + `PHASE_CHANGED` | 不改变状态机。 |
| `ctx.set_reason(value, symbol=None)` | 设置后续 intent 原因 | 人类可读，长度上限。 |
| `ctx.open(symbol, direction, *, lots="risk", stop_loss=None, take_profit=None, reason="")` | 创建 OrderIntent | 经 ownership/intent/风控；不直接下单。 |
| `ctx.open_limit(symbol, direction, *, price, ttl_bars, lots="risk", stop_loss=None, take_profit=None, client_order_id=None, reason="")` | 声明 CODE resting LIMIT 入场，返回 `client_order_id` | CODE 回测（P1）与 CODE LIVE/SIM（P2b）；信号 bar 不成交，下一执行 bar 起以**用户限价**挂 LIMIT；TTL 按执行 bar 数；不降级 next_open；STOP/改单/多挂单/IR 未支持。 |
| `ctx.cancel_order(client_order_id)` | 撤销本实例的 resting 限价挂单 | 只影响本实例；回测按 client id 撤 broker 单；LIVE/SIM：PENDING 直接 CANCELLED，已挂单写 `cancel_requested_at`→CANCEL outbox，保持 EXECUTING 等订单终态；找不到/已终态记日志/事件不抛；需保留 `open_limit` 返回值或自行提供 ID。 |
| `ctx.close(symbol, *, lots=None, scope="rule", reason="")` | 创建平仓 OrderIntent；`lots` 省略/None=全平，正整数=部分平仓 | 只平本规则 ownership；`lots` 超过可平手数 fail-closed；由 worker 现有 `quantity` 字段透传。 |
| `ctx.cancel(symbol, *, intent_id=None, scope="rule")` | 取消 PENDING intent | 只能本规则本 symbol。 |

- 所有交易 API 返回 intent 句柄（id/status），不返回订单/持仓可写对象。
- **B-01 IR 部分平仓（2026-12-19）**：IR `CLOSE` 动作支持可选 `lots=正整数`（只平本规则 ownership 的指定手数；省略=全平；超过 remaining_qty 写 `INTENT_REJECTED:QUANTITY_EXCEEDS_POSITION`），与 CODE `ctx.close(lots=N)` 语义对齐；仍保持 `scope=rule` 与无 TTL 的既有 next_open 执行语义。
- **B-02 P1 resting LIMIT（2026-12-19，CODE 回测）**：`ctx.open_limit`/`ctx.cancel_order` 进入回测 resting 管理器；信号 bar 不成交、下一执行 bar 起撮合，TTL 到期撤单、换月前撤旧合约挂单；`ctx.orders` 可看当前排队/活动 resting，报告 `config["resting"]` 给生命周期计数。
- **B-02 P2a/P2b resting LIMIT（2026-12-19，LIVE/SIM）**：扩展 `strategy_order_intents`（`order_kind/limit_price/ttl_bars/ttl_remaining/client_order_id/cancel_requested_at`）；`OPEN_LIMIT` 以用户限价报送、首执行 bar 提交、TTL 每执行 bar 递减、到期/active `CANCEL_ORDER` 写 `order_outbox` CANCEL（不伪造终态）；DRAINING/换月撤单；PENDING 重启不复活，已挂/UNKNOWN 走现有恢复/对账；`ctx.orders` 含 `OPEN_LIMIT`。P2c（LIVE 报告/API/UI/soak）与 STOP/改单/多挂单未做。
- **B-01 部分平仓（2026-12-19，CODE）**：`ctx.close(symbol, lots=N)` 仅平 N 手；SDK 写入现有 `IntentAction.quantity`（不新增协议字段/不迁移 DB），回测 `Signal.close_lots` → `SignalPipeline._emit_close` 按 N 手拆单并同步缩本地保护单；LIVE/SIM 在 ownership 剩余量内校验，超过则 `INTENT_REJECTED:QUANTITY_EXCEEDS_POSITION`，部分 intent 以 `quantity_mode=FIXED` 落库（恰好等于剩余量仍为 `ALL`）。保护单缩量沿用 B-020。IR 仍只走既有全平语义。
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
| `POST /api/strategies/plan/validate` | 校验 PLAN（IR/CODE 共用） | 200 `{valid, normalized_plan, plan_hash, warnings[], required_data[], universe_policy, policy_hash, dynamic_required_data}`；static 旧字段保持（`universe_policy=null`、`dynamic_required_data=false`）；422 `{code,message,path}`。 |
| `POST /api/strategies/ir/validate` | 校验/编译 IR（并校验 PLAN 一致性） | 200 `{valid, normalized_plan, normalized_ir, compiled_hash, plan_hash, warnings[], required_data[], universe_policy, policy_hash, dynamic_required_data}`；auto 时 `required_data=[]` 但 `dynamic_required_data=true`；422 `{code,message,path}`。 |
| `POST /api/strategies/ir/expand` | 预设展开预览 | 200 `{normalized_ir, preset_ref, compiled_hash, required_data[], universe_policy, policy_hash, dynamic_required_data}`；只读，不写库。 |
| `GET /api/universe/catalog` | 自动跟踪元数据（任意登录用户） | 组枚举（`RETAIL/GATE_100K/GATE_500K`+不可选 `UNKNOWN`）、默认 policy、窗口/金额边界、资格映射生效日/来源；不返回 `default40`/默认池；§16。 |
| `POST /api/universe/preview` | 自动跟踪参考名单预览 | 200 `{policy,policy_hash,as_of_trading_day,effective_trading_day,evaluated_at,catalog_digest,input_digest,snapshot_hash,source,members[],exclusions[],counts}`；`source=stored|computed`；不落库、无 owner/account 维度；§16。 |
| `GET /api/universe/snapshots` | 快照历史（任意登录用户） | 过滤 `policy_hash/as_of/limit(1..200)`；项含 id/policy_hash/日期/member_count/candidate_count/digests/hash/evaluated_at；非法/不存在 404。 |
| `GET /api/universe/snapshots/{id}` | 快照明细（任意登录用户） | 含 `policy/members/items/window_bars(bars)/scores/exclusions/counts`；非法/不存在 404。 |
| `GET /api/strategies/instances/{id}/universe` | 实例当前/待生效/仅平仓/已释放状态 | owner/admin；static → 422 `UNIVERSE_NOT_APPLICABLE`；auto 读 DB state（创建初始 empty/blocked；之后由协调器按收盘后评估/预置/应用更新），不实时算名单；§16。 |
| `GET /api/strategies/instances/{id}/universe/history` | 实例 applications/releases 状态流水 | owner/admin；`limit` 1..200；static → 422 `UNIVERSE_NOT_APPLICABLE`。 |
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
`LEGACY_STRATEGY_RETIRED`、`LEGACY_BACKTEST_READONLY`、`EXECUTION_CAPABILITY_UNAVAILABLE`、
`UNIVERSE_POLICY_INVALID`、`UNIVERSE_GROUP_UNSUPPORTED`、`UNIVERSE_WINDOW_INVALID`、`UNIVERSE_THRESHOLD_INVALID`、
`UNIVERSE_AS_OF_INVALID`、`UNIVERSE_DATA_NOT_READY`、`UNIVERSE_DATA_UNAVAILABLE`、`UNIVERSE_CATALOG_UNAVAILABLE`、
`UNIVERSE_SUBSCRIPTIONS_DERIVED`、`UNIVERSE_NOT_APPLICABLE`、`UNIVERSE_SNAPSHOT_NOT_FOUND`、`UNIVERSE_TEMPLATE_CONFLICT`（§16）。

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

#### Rolling Universe 表（§16）

新增 `universe_snapshots` / `universe_snapshot_items` / `strategy_instance_universes` /
`strategy_instance_universe_applications` / `strategy_instance_universe_releases` 五表
（迁移 `f0a1b2c3d4e5`，down_revision `b1c2d3e4f5a6`）；字段/约束/幂等/降级规则见 §16.3。
`strategy_instances` 列不变；`strategy_versions.plan` 与实例 `plan_snapshot` 原样承载 auto policy。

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

- `mode`：`template`（后端模板兼容分支，原 R-24 模板表单；**前端新建向导已移除模板入口、不再调用**）/`ir`（常用策略预设表单生成 IR）/`custom_code`（自定义代码）。`template` 写 `kind=CODE`（模板生成 PLAN + code/entrypoints）；`ir` 写 `kind=IR`；`custom_code` 写 `kind=CODE`。
- `IR`：`plan` 必填（可由表单自动生成后提交）；`ir` 必填；`code` 必须为空。后端校验 PLAN 与 IR 一致后编译。
- `CODE`：`plan` 必填（用户声明，`source=custom_code`）；`code.entrypoints` 必填且 key 集合 = PLAN rule id；无 IR。
- `template_key`（后端模板兼容/内部 seed 路径，无 `mode` 或 `mode=TEMPLATE`；**非前端新建入口**）：服务端从模板生成 `kind=CODE` 的 PLAN/code/entrypoints。请求可选 `universe_policy`（auto_turnover policy，字段同 `plan.universe`）：
  - 提供时生成 `plan.source=form_generated`、`plan.universe=<规范化 auto policy>`、无 `symbols`；模板的规则 id/名称/周期/默认参数/源码仍由模板生成；`params` 可覆盖模板默认值。
  - **自动模式不得同时提交手选品种**：`universe` 必须省略或 `[]`；非空 → 422 `UNIVERSE_TEMPLATE_CONFLICT`（path `/universe`）。`plan/ir/code/source_code` 与模板同传仍是既有 422 `TEMPLATE_CODE_CONFLICT`（即使同时带 `universe_policy`）。
  - `universe_policy` 缺省/`null` 时 static 模板行为与 payload 不变（`universe` 缺省仍用模板 `default_universe`；显式列表仍规范化）；不会生成 auto 标记。
  - `universe_policy` 只允许模板创建；`mode=IR/CODE` 或自定义 CODE 请求顶层带该字段 → 422 `UNIVERSE_POLICY_INVALID`（path `/universe_policy`），IR/CODE 的 auto policy 只能写在 `plan.universe`。
  - 响应除既有字段外带 `universe_mode=auto_turnover`、`universe_policy`、`policy_hash`、`dynamic_required_data=true`（`plan`/版本行同带）；`universe=[]`（auto 无静态品种）；static 响应保持 `universe_mode=symbols`、`universe_policy=null`、`dynamic_required_data=false`。写入前仍走 `validate_plan_payload`（mode=custom_code + entrypoints）与真实 dry-run（合成 `rb/i/TA` 标记 active）；生成后的自动 PLAN 送 `POST /api/strategies/plan/validate` 时返回 `required_data=[]`、`dynamic_required_data=true` 与相同 `policy_hash`/`plan_hash`。
  - 自动 policy 的 422 码/path 与 §16.1 相同，但请求字段路径为 `/universe_policy/...`（如 window 越界 → `UNIVERSE_WINDOW_INVALID` / `/universe_policy/window_trading_days`；缺 `mode` → `UNIVERSE_POLICY_INVALID` / `/universe_policy/mode`）。
- 返回：`strategy_id/version/kind/plan_hash/plan/ir_schema_version/compiled_hash/normalized_ir(仅 IR)`；auto 另带 `universe_mode/universe_policy/policy_hash/dynamic_required_data`。
- `POST /api/strategies/{id}/versions` 同样接受 `plan + (ir|code)`；`LEGACY` 版本不能作为新版本基底。
- 任何 `kind=LEGACY` 创建请求返回 422 `LEGACY_STRATEGY_RETIRED`。

`POST /api/strategies/plan/validate`：

- 请求：`{plan, mode}`；`mode` 为 `ir|custom_code`，用于校验 PLAN 与 IR/entrypoint 的对应关系。
- 成功：`{valid: true, normalized_plan, plan_hash, warnings[], required_data: [{symbol, timeframe}], universe_policy, policy_hash, dynamic_required_data}`；auto 时 `required_data=[]`、`dynamic_required_data=true`、`universe_policy` 为规范化 policy。
- 失败：422 `{code, message, path, context}`；`path` 为 JSON Pointer（如 `/rules/1/id`）。

`POST /api/strategies/ir/validate`：

- 请求：`{plan, ir, params_schema?}`；`plan` 必填，后端校验 PLAN↔IR 一致（rule id/universe/timeframes/execution）。
- 成功：`{valid: true, normalized_plan, plan_hash, normalized_ir, compiled_hash, warnings[], required_data: [{symbol, timeframe}], universe_policy, policy_hash, dynamic_required_data}`（同 §8.4）。
- 失败：422 `{code, message, path, context}`；`path` 为 JSON Pointer（如 `/rules/0/conditions/args/1/left/tf`）。

`POST /api/strategies/ir/expand`：

- 请求：`{stage:{preset,preset_version,params}, universe, timeframes, params_schema?}`。
- 返回：`{normalized_ir, preset_ref, compiled_hash}`；不写库；前端据展开结果生成/预览 PLAN。

### 10.2 实例

`POST /api/strategies/{id}/instances`：

- `IR`/`CODE` 版本：static `subscriptions` 可省略，由服务端从 PLAN 推导（universe × (timeframes.evaluation ∪ execution)）；显式提供必须与推导一致，否则 422 `INSTANCE_SUBSCRIPTIONS_MISMATCH`。auto_turnover 实例：不接受客户端 subscriptions（非空 422 `UNIVERSE_SUBSCRIPTIONS_DERIVED`），成员由实例 universe state 维护；创建时写空/blocked 初始 state（`UNIVERSE_SNAPSHOT_MISSING`、`initial_seed_allowed=true`），并返回 `universe_mode=auto_turnover`、`universe_status=BLOCKED`；启动后由 strategy_core 的 universe 协调器在收盘后/边界推进预置与生效（§16）。
- 创建时写 `plan_snapshot/plan_hash/plan_schema_version/runtime_kind/runtime_config`（IR 另写 `ir_snapshot/compiled_hash`）；`runtime_config` 从 PLAN/IR 复制，运行时不再解析 PLAN。auto 的 `runtime_config.universe={"mode":"auto_turnover","policy":{...}}`（无 `symbols`），static 字节级保持原状。
- 配额：auto 实例创建按 0 校验“单实例订阅品种数”（不因动态订阅数阻断创建；实例数/其他配额仍校验），但自动名单上限取实例 owner 的 `max_symbols_per_instance`（默认 10；管理员同样适用；0 允许空名单；§16.4/§16.6）；static 仍按去重品种数校验且管理员豁免不变。返回 `universe_mode`/`universe_status`（static 为 `symbols`/`null`；旧行可 `null`）。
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
- 内部枚举显示中文映射；原始值只在调试/原始 JSON 视图出现。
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

## 14. 非目标（明确不做）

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

## 15. 命名与生命周期

- 本设计页：`docs/features/strategy-ir-and-runtime.md`（用户指定路径）。
- B8 执行交接物（建议）：`docs/agents/b8-execution.md`，按 `B8-A/B/C/D/E` 分节，只写每批范围/不变量/交付物/证据命令；本页作为契约源。
- 验收编号：`W-B8-01`～`W-B8-64`；证据目录 `backend/data/acceptance/<YYYYMMDD>/b8a|b8b|b8c|b8d|b8e/`。
- PLAN/IR JSON Schema（实现批）：建议 `.../trading/domain/strategy_plan/schema_v1.json` 与 `.../strategy_ir/schema_v1.json`；预设版本常量同目录。
- migration：按现有 12 位 hash 命名，新增一条（或按批最多 2 条）；不得修改已执行 migration。
- 生命周期：B8 验收闭环后，由 product 把永久教训沉淀到 `docs/agents/backend.md`/`frontend.md`/`architect.md` 的「重复劳动预警」与设计基线，然后删除本页与 `b8-execution.md`；git 历史保留。需求状态由 product 按 §16 回写 `current.md`。
- 本页不写实现代码；实现中的技术细节（类名、函数拆分、SQL 细节）由实现角色裁决，但不得违反 §3 不变量与 §16 口径。

## 16. Rolling Universe（自动跟踪品种范围）— 当前行为契约

> 范围：policy/hash、strict resolver/preview、快照与实例状态、SDK 只读视图、auto dry-run 合成样本（§16.1–16.5）；自动回测/逐日门禁、实盘调度/预置/边界应用/exit-only/订阅释放与前端接入（§16.6）；已知限制/风险（§16.7）；模板自动跟踪（§16.8，仅后端兼容/seed 内部，非前端入口）。用户可见行为见 `strategies.md`/`backtest.md`，后台进程见 `system-data-strategy.md`；剩余验收/部署项统一见 `docs/backlog.md §5` Q-09。旧 static `symbols` 计划的规范化/hash/回测/报告/扫描及 LEGACY 只读路径逐位不变。

### 16.1 universe policy（STRATEGY_PLAN / IR）

`universe` 二选一，严格互斥（`mode` 必填，仅 `symbols|auto_turnover`）：

```json
{
  "mode": "auto_turnover",
  "eligibility_groups": ["RETAIL"],
  "window_trading_days": 20,
  "min_avg_turnover_yuan": 2000000000,
  "evaluation": "after_close",
  "effective": "next_trading_day_first_session",
  "removed_policy": "exit_only"
}
```

- auto 仅允许上述 7 键；缺省值在规范化时显式物化。`eligibility_groups` 默认 `["RETAIL"]`，非空、去重、按 `RETAIL → GATE_100K → GATE_500K` 规范化（`UNKNOWN` 不可选）；`window_trading_days` 默认 20，整数 1..250；`min_avg_turnover_yuan` 默认 2,000,000,000（20 亿元，整数元），整数 1..10^15；`evaluation/effective/removed_policy` 仅接受 `after_close`/`next_trading_day_first_session`/`exit_only`；bool/浮点/未知字段/越界一律 422。
- 422 码：`UNIVERSE_POLICY_INVALID`（结构/未知字段/互斥/固定枚举）、`UNIVERSE_GROUP_UNSUPPORTED`、`UNIVERSE_WINDOW_INVALID`、`UNIVERSE_THRESHOLD_INVALID`。旧 `PLAN_UNIVERSE_INVALID`/`IR_REFERENCE_UNKNOWN` 保留给 static 符号/结构错误。
- static 固定 `{"mode":"symbols","symbols":[...]}`，禁止出现任何 auto 字段；static 的规范化、`plan_hash` 与静态回测/报告保持逐位不变。
- `policy_hash = sha256_hex(canon_json(normalized_universe))`；`plan_hash = sha256_hex(canon_json(normalized_plan))` 不变；快照/应用 ID 不进入任何 plan hash。新版本可改 policy（改规则=新版本），不影响运行实例历史报告。
- IR：`universe` 必须与 PLAN 规范化后的对象**全字段相等**（不一致 422 `PLAN_RULE_MISMATCH`，path `/universe`）；auto 规则 `symbols: null` 表示动态全量（未来成员自动纳入）；显式列表可为任意已注册且有行情源品种（非当前成员由运行时门禁过滤；static 仍必须 ⊆ universe）。两者 `universe` 均通过同一规范化/码表。
- `required_data(plan)`：auto 返回 `[]` 且 `dynamic_required_data(plan)=true`；校验响应带 `required_data`、`universe_policy`、`policy_hash`、`dynamic_required_data`；调用方不得把空 `required_data` 当“无需数据”。static 旧响应字段保持。
- `RETAIL` 仅表示无交易所适当性门槛，**不校验账户验资/权限**；`GATE_100K/GATE_500K` 为交易所门槛组；`HIGH/MEDIUM/LOW`、`default_selected`、`default40` 只属于静态选择，绝不作为 auto 候选/回退/历史基准；`UNKNOWN`/数据不足永不入选。

### 16.2 strict resolver 与 preview

- 实现位置：纯策略/窗口/排序/hash 在 `trading/domain/universe`；目录/日历/Parquet 编排在 `trading/application/strategy/universe/resolver.py`。市场页 `_avg_turnover_20d` 保持不变且不被调用；二者只共享 `close × volume × multiplier` 数学。
- 窗口：`as_of` 必须是交易日；窗口恰为 `as_of` 及之前 N−1 个 `common.trading_calendar` 交易日；`effective_trading_day=next_trading_day(as_of)`；只读 `load_bars_range(symbol,"day", [window_start 00:00, as_of+1 00:00))`，按 `bar.ts.date()` 分桶，忽略窗口外/非交易日/未来行；**无 `tail(N)` 兜底**。
- 原因码：`GROUP_NOT_SELECTED`/`GROUP_UNKNOWN`/`NO_SOURCE`/`NO_INSTRUMENT_METADATA`/`NO_DAY_DATA`/`INSUFFICIENT_HISTORY`/`MISSING_DAY_BAR`/`DUPLICATE_DAY_BAR`/`INVALID_DAY_BAR`/`THRESHOLD_NOT_MET`/`DATA_READ_ERROR`/`MEMBER`；每注册品种都有 item（`MEMBER/EXCLUDED/NOT_CANDIDATE` 与原因）。缺窗口开头连续日 → `INSUFFICIENT_HISTORY`；缺窗口中间/末尾日 → `MISSING_DAY_BAR`；`missing_days` 列出缺失日期。读文件失败单品种 `DATA_READ_ERROR`，不拖垮其他候选。
- 评分只用窗口内合法 `close × volume × multiplier`；`volume=0` 合法（计 0）；`total_turnover_yuan >= threshold_yuan` 且 `threshold_yuan = min_avg_turnover_yuan × N` 为精确 `Decimal` 比较；`avg_turnover_yuan` 仅展示。快照不设 top-N/排名门槛/最低人数，全部合格品种入快照；成员按 `total_turnover_yuan` 降序、同分 symbol 升序保存（下游配额截取前 N 用该顺序）；`exclusions`/`scores`/`items` 按 symbol 升序。
- `counts={registered,in_selected_groups,evaluated,members,excluded}`；合法零成员 = 至少一个候选完成完整窗口但全部低于阈值（`evaluated>0`、`members=[]`）；`evaluated_count==0` 一律 503 `UNIVERSE_DATA_UNAVAILABLE`，**不落零成员快照**。
- 严格目录：`common.instrument_registry.load_strict_catalog()` 校验 `instrument_catalog.json` 缺失/损坏/条目非法 → 503 `UNIVERSE_CATALOG_UNAVAILABLE`；不沿用市场页空表/仅内置回退。日历/数据根不可用 → 503 `UNIVERSE_DATA_UNAVAILABLE`；`as_of` 非交易日 → 422 `UNIVERSE_AS_OF_INVALID`。资格映射、注册表、乘数均为当前快照，**非 PIT**（见 §16.7）。
- digest：`catalog_digest` 覆盖注册品种/资格分组/乘数/资格映射元数据（含生效日）；`item.input_digest` 覆盖 catalog + 该品种窗口原始观察；`input_digest` 覆盖 catalog + 全部 item 输入；`snapshot_hash=sha256_hex({schema_version:1,policy_hash,as_of,effective,catalog_digest,input_digest,members,exclusions:[{symbol,code}],scores:[{symbol,total_turnover_yuan,observed_days}]})`，不含 `evaluated_at`；重算一致。快照行保存完整 members（含分数/分组/窗口），明细落 items（含 `window_bars` 紧凑观察、`name`、原因、digest）。
- `POST /api/universe/preview`：仅认证用户，无 owner/account 维度，不落库、不排期。`as_of_trading_day` 省略：最新 `DATA_ROOT/universe/maintenance_finalized.json` → 否则最新快照 `as_of` → 都没有 422 `UNIVERSE_DATA_NOT_READY`；显式日期必须为交易日且 ≤ 最新 finalized 日（无 marker 时以最新快照日为上界），否则 422 `UNIVERSE_AS_OF_INVALID`。同 `(policy_hash, as_of)` 已有快照直接回 `source="stored"`（不重算，保证预览=实际应用），否则 resolver 计算并回 `source="computed"`；`members/exclusions/counts` 与本节一致；金额/阈值为十进制字符串（`*_yuan`）。`counts.evaluated==0` → 503 `UNIVERSE_DATA_UNAVAILABLE`。preview 只读该 marker；maintenance 在数据维护完成时原子写入（`universe/marker.py`），preview 本身不写。

### 16.3 持久化

迁移 `backend/migrations/versions/f0a1b2c3d4e5_rolling_universe.py`（`down_revision=b1c2d3e4f5a6`；设计稿拟用的 `c2d3e4f5a6b7` 已被历史 CTP-D 迁移占用，复用会触发 Alembic revision 重复/环，实际使用唯一 ID `f0a1b2c3d4e5`）：

| 表 | 关键列/约束 |
|---|---|
| `universe_snapshots` | `id`、`policy_hash`、`as_of_trading_day`、`effective_trading_day`、`policy`、`members`、`member_count`、`candidate_count`、`catalog_digest/input_digest/snapshot_hash`、`evaluated_at/created_at`；UNIQUE(policy_hash,as_of)、UNIQUE(snapshot_hash)；counts≥0；`ix_universe_snapshots_as_of`。 |
| `universe_snapshot_items` | `snapshot_id` FK CASCADE→snapshots、`symbol`、`name`（展示名快照）、`eligibility_group`、`decision(MEMBER/EXCLUDED/NOT_CANDIDATE)`、`reason_code/reason_detail`、`multiplier`、`observed_days`、`total_turnover_yuan/avg_turnover_yuan`（text）、`threshold_yuan`（bigint）、`window_start/window_end`、`window_bars` JSONB、`input_digest`；UNIQUE(snapshot_id,symbol)。 |
| `strategy_instance_universes` | `instance_id` PK/FK CASCADE→strategy_instances；`policy_hash/policy`、`current_application_id`、`staged_application_id`、`initialized_at`、`initial_seed_allowed`、`active_symbols/exit_only_symbols/staged_members/staged_removed`、`entry_blocked(+reason)`、`revision≥0`、`last_evaluated_for`、`updated_at`。 |
| `strategy_instance_universe_applications` | `instance_id` FK CASCADE、`snapshot_id` FK **RESTRICT**→snapshots（nullable，全局失败可无快照）、`policy_hash`、`as_of/effective`、`status(PENDING/APPLIED/BLOCKED_GLOBAL/MISSED/CANCELLED/SUPERSEDED)`、`target_members/deferred_members/applied_active/applied_exit_only`、`reason/error`、`staged_at/applied_at/created_at`；UNIQUE(instance_id,effective_trading_day)；`ix_..._instance_status`。 |
| `strategy_instance_universe_releases` | `instance_id` FK CASCADE、`symbol`、`removed_effective_day`、`released_at`、`reason`；UNIQUE(instance_id,symbol,removed_effective_day)；`ix_..._instance`。 |

- 幂等/不可变：`ON CONFLICT(policy_hash,as_of) DO NOTHING` + 同事务 items；重复/并发生成只保留第一份且不改写既有 snapshot/items（`store_resolution` 返回 existing,created=false）。应用 `snapshot_id` 为 RESTRICT，删除实例只级联 application/release，不级联删除快照；application items 随 snapshot 级联。
- 降级 fail-closed：任一上表存在数据即 `RuntimeError` 拒绝并保留表/版本；空表可 `downgrade -1` 后再次 `upgrade head`（可重入）。迁移/回归登记见 `regression-mig.txt`。
- `strategy_instances` 表不新增列；版本/实例冻结 `plan/plan_hash` 不变；快照/应用 ID 不进入 plan hash。`strategy_instances.subscriptions` 仍是 CTP demand 的来源，由实例 universe 状态事务内同步。

### 16.4 API 与实例状态

- `GET /api/universe/catalog`、`POST /api/universe/preview`、`GET /api/universe/snapshots(+/id)`：全部经 `Depends(get_current_user)`；无 owner/account 过滤（公共行情）；非法/不存在快照或查询参数 404 `UNIVERSE_SNAPSHOT_NOT_FOUND`；列表 `limit` 1..200（默认 50）。catalog 返回组枚举/标签（`RETAIL` 强调无交易所适当性门槛）、默认 policy、窗口/金额边界、资格映射生效日/来源与 PIT caveat；不返回 `default40`/默认池。预览按当前登录用户的 `max_symbols_per_instance` 配额截取 `members` 并返回 `member_limit`（上限，0 允许）与 `qualified_member_count`（截取前全量合格数），`counts` 仍为全量评估计数；快照/快照明细仍保存并返回全量成员（不因用户配额改写）。
- 实例端点：`GET /api/strategies/instances/{id}/universe`、`GET .../universe/history?limit=1..200`；owner/admin（越权/不存在 404）；static 实例（`plan_snapshot.universe.mode=symbols` 或旧行）→ 422 `UNIVERSE_NOT_APPLICABLE`。
- auto 实例创建：`subscriptions` 省略/空列表；非空 → 422 `UNIVERSE_SUBSCRIPTIONS_DERIVED`；同事务写 `strategy_instance_universes` 初始行：空 active/exit-only/staged、`entry_blocked=true`、`entry_blocked_reason=UNIVERSE_SNAPSHOT_MISSING`、`initial_seed_allowed=true`、`revision=0`；返回 `universe_mode=auto_turnover`、`universe_status=BLOCKED`。`runtime_config={"universe":{"mode":"auto_turnover","policy":{...}}, "evaluation_timeframes":[...],"execution_timeframe":"...","mode":"next_open"}`，无 `symbols`；static 保持原状。auto 创建按 0 校验“单实例订阅品种数”（不按当前订阅数阻断；实例总数/其他配额照常），但自动名单上限取 owner 的 `max_symbols_per_instance`（默认 10；管理员同样；0 允许空名单）：首次种子/预置 target 按排名截取前 N，快照仍全量（§16.6）。
- 列表 `GET /api/strategies/instances` 每行新增 `universe_mode`（auto_turnover|symbols|null）与 `universe_status` 摘要：auto 为 `UNINITIALIZED`（无 state 行）/`BLOCKED`（entry_blocked）/`STAGED`（有预置待生效）/`ACTIVE`（有 active）/`EMPTY`（无 active 且未阻断）；static/LEGACY 为 `null`。摘要仅供列表提示，监控以 `/universe` 为准。
- `/universe` 响应：`instance_id, universe_mode, policy, policy_hash, active[], exit_only[], staged[], entry_blocked, entry_blocked_reason, current, pending, released[], subscriptions[], revision, last_evaluated_for, initialized_at, initial_seed_allowed`；active/exit_only/staged/entered/removed/released 按 symbol 升序；`current/pending` 含 `id/status/snapshot_id/.../target_members/deferred_members/applied_active/applied_exit_only/members/scores/entered/removed/exit_only_reasons` 与 snapshot digests（有快照时）。auto 无 state 行时返回一致空/blocked 默认（不写 DB）；不实时评估。`/history` 返回 `{instance_id, universe_mode, applications[], releases[], limit}`（applications 按生效日/id 倒序、releases 按 released_at 倒序/symbol）。
- 状态映射（内部 → 用户可见）：`active` → 当前生效名单；`staged`/PENDING application → 待生效名单（下一交易日生效）；`exit_only` → 仅平仓（退出中）；`released[]` → 已移出 · 订阅已释放（仅以它为准，不凭空列表/订阅推断）；`entry_blocked` → 评估未生效/暂停新开仓；`current=null`/`entry_blocked` 且无生效名单 → 尚无生效名单；`active=[]` 且无 exit-only、未阻断 → 合法空名单。`current/pending` 的 `exit_only_reasons` 给出原因码（如 `THRESHOLD_NOT_MET`/`INSUFFICIENT_HISTORY`/`UNIVERSE_REMOVED`，前端映射成可读结论）。application `status`：`PENDING`（待预置/待生效）、`APPLIED`、`BLOCKED_GLOBAL`/`MISSED`（全局失败/错过预置边界）、`CANCELLED`/`SUPERSEDED`。
- 策略/版本/详情响应：新增派生字段 `universe_mode/universe_policy/policy_hash/dynamic_required_data`（static 为 `symbols/null/<hash>/false`；LEGACY 为 `null`），`plan` 原样带出；GET 策略详情/版本不变。创建/新版本校验响应字段同 §8.4/§10.1。

### 16.5 SDK 与 dry-run

- `strategy_sdk` 新增不可变只读视图：`MembershipView(active, exit_only, staged, entry_blocked, effective_trading_day)`、`InstrumentView(symbol,name,exchange,multiplier,tick_size,margin_rate)`（Decimal）与 `ctx.membership()`/`ctx.instrument(symbol)`/`ctx.instruments()`；`CodeContext._PUBLIC_API` 白名单同步。`instrument` 未知/未订阅返回 `None`，`instruments` 返回 MappingProxy；私有访问拦截/保存门禁不变。
- static 默认（live parent、CODE 回测、sandbox worker）：`active`=实例订阅/PLAN 品种、`exit_only/staged=∅`、`entry_blocked=false`、`effective_trading_day=null`；元数据来自当前 registry/目录。auto 的 live 运行时每 bar 由父进程注入冻结 `universe`/`instruments`（`active/exit-only/staged` 与 `entry_blocked` 来自 DB 权威 state；E 前当前帧的 `staged` 即待纳入集合，E 生效后成员转 active、staged 清空）；回测/沙箱 worker 同语义注入；未注入走 static 默认。
- auto dry-run：固定合成样本 `rb/i/TA` 全部标记 active（`minimal` 仅 `rb`），不读真实名单/DB/网络；仅内存中把运行时副本的 universe 设为合成 symbols，冻结 PLAN/IR/hash 不变；IR/CODE auto PLAN 均可通过 dry-run 契约校验。static dry-run 原有行为/样例不变。
- 配额/安全：auto 名单上限取 owner 的 `max_symbols_per_instance`（管理员同样；0 允许空名单），SDK 只读名单/元数据不改变配额；`final`/数据来源/沙箱/私有访问/零副作用边界不变。

### 16.6 回测、实盘调度与前端接入

**共享时间轴与门禁（回测/实盘同源）**

- `backtest/rolling_plan.build_rolling_timeline` 对区间内每个交易日 T 以 `as_of=previous_trading_day(T)` 调共享 strict resolver，生成 T 的 `active/exit_only/entry_blocked`；评估成功日 `APPLIED`，全局失败日 `DEGRADED`（沿用上一份成员/仅平仓，并置 `entry_blocked=true`；该日不开新仓，下一成功评估日恢复，连续失败则继续阻断）；合法零成员日为空 active；全区间无任一成功评估 → 任务 `FAILED UNIVERSE_NO_EVALUABLE_DAY`；日历异常 → `FAILED`。区间右端点按最后一个交易日 21:00 截断（仅 `trading_day_of(bar.ts) <= end_date` 的 bar，`end_date` 为周末/节假日时取其前一交易日 21:00）；元数据缺失（`NO_INSTRUMENT_METADATA`）的排除项不入 `candidate_union`（仍保留 exclusions/评分），避免 runtime 元数据构造失败。逐日 `active/members` 按 `member_limit` 取排名前 N（0 → 空名单）；`member_limit` 非 None 时 `counts.members` 为截取后数、`counts.qualified_members` 为全量合格数，`scores` 只含截取成员（`exclusions` 仍全量）；旧任务/无上限时 counts 保持原值；`member_union` 按截取后统计，`candidate_union` 仍全量。`timeline_hash` 覆盖逐日核心内容，重跑可复现。换月事件统一读 canonical `roll_events_validated.json`（Q-10；`roll_source` 仅兼容别名），详见 `backtest.md`。
- `rolling_replay.RollingReplaySource` 只为曾 active/仅平仓的品种惰性加载分钟数据：active 前加载 warmup 入指标缓存（不调规则/不产信号）；重入（exit-only 清仓后再次纳入）先清空该品种 closed/series/指标缓存再重新预热，`warmup.actual` 记录映射/过滤后实际登记根数；移出后继续喂 bar 直到本实例清仓且无活动/未知订单/intent 再停止该品种流；**不造全候选并集×全区间事件**；warmup 不进入 signal/execution 时间轴。峰值并发 × 窗口估算常驻，预算 `ATS_ROLLING_BACKTEST_BUDGET_MB` 默认 **1536 MB**，超预算直接 `FAILED ROLLING_BACKTEST_MEMORY_LIMIT`，不依赖 OOM、不静默回退全量加载。auto 的 IR/CODE 均允许 `warmup_bars`（0..1000，需 `start_date`）；static IR 仍拒绝 `warmup_bars>0`。
- 门禁分层：IR 在信号→intent 与执行/撮合前、CODE 在动作→Signal 与 PENDING/resting 执行前拒绝被阻断/仅平仓品种的开仓（OPEN/OPEN_LIMIT/加仓/反手）；T 首根前取消被拒品种的 PENDING OPEN、对 resting OPEN 撤单；CLOSE/部分平仓/保护单放行；迟到开仓成交只形成仅平仓持仓；区间末仍未清完的仅平仓持仓记 `exit_only_held_at_end`，不伪造成交。回测无真实订阅，不执行释放。
- auto 回测请求：必须显式 `start_date`/`end_date`（422 `ROLLING_BACKTEST_RANGE_REQUIRED`）、客户端 `symbols` 必须省略/为空（422 `UNIVERSE_SYMBOLS_FORBIDDEN`）；auto 一律禁用 `/scan`（422 `UNIVERSE_SCAN_UNSUPPORTED`，即使带 symbols）；所有 auto（IR/CODE）回测统一读 canonical `roll_events_validated.json`（与 static 回测、`/scan`、预热同一表）；`params.roll_source`（含 `raw_5m`）仅兼容别名，不再切换事件表或拒绝；回测按 TradingDayFirstBarScheduler 在事件交易日首根执行，实盘执行时点晚一交易日（见 Q-11）。任务创建时把创建者当前 `max_symbols_per_instance` 冻结为请求 `member_limit`（0 允许空名单，旧任务缺字段=None 无上限）；配额后改不影响已创建任务。
- 报告 `config.universe` 只存摘要（policy/hash/member_limit/catalog_digest(s)/timeline_hash/成员并集/候选并集/调整次数/zero_member_days/blocked_windows/degraded_days/evaluated_days/warmup/gate/exit_only_held_at_end/exit_only_released/memory/non_pit_note；旧任务缺 `member_limit` 不补）；逐日完整名单写 `{DATA_ROOT}/backtest/{run_id}/universe_timeline.json.gz`，`GET /api/backtest/runs/{run_id}/universe` 读取（static/旧报告 422 `UNIVERSE_NOT_APPLICABLE`，artifact 缺失/损坏 404 `UNIVERSE_TIMELINE_NOT_FOUND`，不伪造）。`GET /api/backtest/runs` / `GET /api/backtest/runs/{run_id}` 派生 `universe_mode/universe_policy/universe_summary`：待跑/运行中 `GENERATING`、失败/取消且无报告 `UNAVAILABLE`；旧行/static 不补字段。报告/artifact 使用当前注册表/资格映射/乘数，`non_pit=true` 并带 `non_pit_note` 警示。

**换月事件事实源（Q-10）**

- 所有回测（auto IR/CODE、static、`/scan`）与预热统一读 canonical `roll_events_validated.json`（meta version `canonical-raw5m-20261226`；真实段 2024-10-25～2025-12-31 内 545 条 `raw_5m_switch` 替换 559 条旧事件；default40 276 条与 54 个 RETAIL 候选 362 条审计 0 mismatch/0 missing/0 extra、窗口内非 raw5m 0）；`roll_source` 仅兼容别名，不再现场构造 raw5m；`roll_events.json` 仅 maintenance TQ staging；canonical 缺失也不回落 legacy。真实段外旧 validated 事件保留并披露（非 default40 旧段未重做 TDX L8 推断；2026 实盘 TQ 段仍用 TQ）；回测按事件交易日首根，实盘 16:30 检测→下一时段执行晚一交易日（Q-11）。

**实盘调度、预置与恢复**

- `maintenance` 在 core finalize/build + 数据完整性后原子写 `DATA_ROOT/universe/maintenance_finalized.json`（`trading_day/finalized_at/verify_ok`；verify 失败也写并记录真实结果；写 marker 失败只日志不改维护结论）。`strategy_core` 内的 `UniverseCoordinator` 每 5s tick，只认 `trading_day == trading_day_of(now)` 且 `now >= 15:00` 的当日 marker；按不同 `policy_hash` 幂等写 `as_of=marker.trading_day` 快照（同一 `(policy_hash,as_of)` 只有一份，不因后到数据回写）。无 marker/旧 marker/周末不评估、绝不拿旧数据冒充今日；无当日 marker 且已过 cutoff 则全局阻断下一交易日 E。
- `E=next_trading_day(as_of)`；`first_session_boundary(E)=previous_trading_day(E) 21:00`（周五夜盘归周一）；`staging_cutoff(E)=boundary(E)-30min=20:30`；均为本地 naive 时间，与 `trading_day_of` 同源。维护写 marker 后协调器 5s 内识别并评估（目标 16:35 前完成待生效生成），不等到 20:30；20:30 是硬截止。
- 对每个活跃 auto 实例（`STARTING/RECOVERING/RUNNING/DRAINING`）维护 E 的 application：cutoff 前有 snapshot → `PENDING`（target 成员由快照全量合格名单按实例 owner 当前 `max_symbols_per_instance` 截取前 N），订阅扩展为 `active ∪ exit_only ∪ 待纳入`（只提前取行情、不授权开仓；订阅由 `subscriptions` 同步 CTP demand）；运行任务优雅重启加载新 state，并在 cutoff 前确认 `staged_at`。`staged_at` 只能由任务在 cutoff 前确认，cutoff 后即使加载完成也不得确认；DB `staged_at` 统一转本地 naive 后与 cutoff 比较。E 首根（21:00）起运行时 gate 按 `trading_day_of(bar.ts)` 使用 E 名单（当前帧 + 已预置 E 帧）；若进入比最后已知帧更晚的交易日却未加载新名单，gate 一律 `entry_blocked=UNIVERSE_SYNC_REQUIRED`，绝不用旧 active 在 E 继续开仓。E 边界 `apply_due_universe` 幂等；runtime 仅在 DB apply 成功后标记已应用，apply 抛错/日历不可用返回失败并保留 due，下一根 bar/协调器重试。
- 移出/阻断 OPEN 取消：启动、预置重启与恢复收敛活动 intent 时按 gate 执行——待生效 PENDING 的 `pending_removed` 品种 OPEN 用 `UNIVERSE_REMOVED`、全局阻断的 OPEN 用 `UNIVERSE_ENTRY_BLOCKED`（PENDING 与活动订单撤单 outbox 同一可审计原因，CLOSE/保护走既有恢复原因）；运行中 E 首根 `prepare_universe_bar` 再按 gate denial 取消剩余 PENDING OPEN 并对 resting OPEN 请求撤单（`UNIVERSE_EXIT_ONLY`/`UNIVERSE_ENTRY_BLOCKED`），不等成交。新纳入（staged）符号预热/历史加载/新鲜度脏标记/instrument 元数据失败 → 仅将该符号本次纳入 deferred（`ADD_DEFERRED`，写 `deferred_members`、从订阅/staged 移除并重算 revision），不拖垮实例；任一既有 active/exit-only 成员上述失败 → 全局 blocked：`entry_blocked=true`、`entry_blocked_reason=UNIVERSE_DATA_UNAVAILABLE`、PENDING 预置转 `BLOCKED_GLOBAL`（`universe.application.blocked` + `universe.existing_history_failed` 审计），保留订阅与退出/保护、清 staged、阻断全部新开并写 `UNIVERSE_HISTORY_FAILED` 风险事件，直到下一次成功名单在其未来 E 预置应用才恢复。
- 配额上限（`max_symbols_per_instance`，默认 10；0 允许空名单；管理员同样受自动上限）：快照全量合格成员不裁剪；协调器在生成/更新 E 的 target 与 `restore_initial_seed` 时按实例 owner 当前配额取排名前 N。已 `APPLIED` 或已确认预置（`staged_at` 早于 cutoff）的 PENDING 不改写；配额变更最早在下一轮可更新评估（下一次 E）生效，cutoff 前未确认的 PENDING 可按新配额重算；生效时超出新 target 的既有 active 进入 exit-only；exit-only 可暂时使 `subscriptions` 数 >N 直至释放。
- 初始化：仅 `current_application_id IS NULL AND initial_seed_allowed` 的新实例，若存在 `E==trading_day_of(now)` 且 `as_of==previous_trading_day(E)` 的已存快照，可按 owner 当前配额截取前 N 后把该 E 的 PENDING（如有）推进为 `APPLIED` 或新建并作为初始生效名单（可盘中首次启动；属初始化，不是盘中换名单）；否则 active=∅、`entry_blocked=UNIVERSE_SNAPSHOT_MISSING`。首次应用/首次 BLOCKED/MISSED 即关闭捷径，之后只能按已有 application 恢复或等新 PENDING。auto 实例允许运行期 0 成员/0 订阅（RUNNING 但不消费 bar、不开仓），不得因空订阅停止。
- 失败/恢复：全局数据/快照失败在 cutoff 前重试；到 cutoff 仍未确认预置/无快照/错过边界 → `BLOCKED_GLOBAL`/`MISSED`，保留旧成员/旧订阅，取消全部 PENDING/resting OPEN，阻断该实例全部新开（允许退出/保护）；下一成功名单须在其未来 E 的 cutoff 前预置并应用才解除；cutoff 后到达的快照只落快照、不追补。日历不可用立即全局阻断。不排空全部符号、不停实例、不改 CLOSE/保护/手工平仓语义。
- 退出与释放（INV-RU-10）：E 起目标 members 替换 active；`旧 active − 新 active` 及旧 exit-only 中仍有仓/未终态单者进入 exit-only，记录状态/审计。释放必须同时满足：无本实例活动 ownership、本实例该 symbol `positions.quantity=0`、无活动/未知 intent（`PENDING/EXECUTING/UNKNOWN`）、无活动订单（`PENDING/SUBMITTED/PARTIAL`）/outbox/活动保护单、投影收敛，**且该 symbol 不在待生效 PENDING 的 target 中**（重新纳入 → 阻止项 `PENDING_REENTRY`，不释放、保留运行态与订阅）；**按本实例+当前绑定 account 判定，不要求账号级柜台持仓为零**（其他策略/手工仓不阻塞释放，也不作为本实例已清仓证据；`POSITION` demand 仍持有真实合约）。任一检查异常/未知 → 保留订阅下一轮重试；释放幂等（唯一键 + 事务），先释放后重试不重复；释放后的订阅集为 `active ∪ 剩余 exit_only ∪ pending additions`，`removed_effective_day` 取该 symbol 当前这段仅平仓**最初**进入的生效日（跨多次 application 不变，供幂等键/审计）；释放后在运行中原地移除该 symbol 的 bar 输入/状态（不重启任务、不打断其他 active 符号），worker 残留元数据仅下次重启清理。
- 可观测：审计 `universe.snapshot.created/failed`、`universe.application.staged/applied/blocked/missed/released/deferred`、`strategy.universe.released`；实例日志人类可读中文；全局失败/错过边界写去重 `risk_events`（`(instance,E,code)` 粒度，不逐 bar）；不新增 worker/Prometheus。

**前端接入（向导/详情/实例/监控/回测）**

- 向导：品种来源二选一（手动/自动），自动隐藏品种树与默认勾选、只读跟踪条件 + 评估说明 + 参考名单；切换保留手动草稿；自动不发 `symbols`；**前端新建向导已按用户决策移除模板来源/模板加载/模板分支与 `createFromTemplate` 调用；「常用策略来源」仅三种预设（单周期/方向+触发/多阶段），与自定义策略同一来源开关；模板 auto 仅后端兼容 API（`template_key + universe_policy`，§16.8），不是 UI 入口**。参考名单失败/未就绪仍可创建，但不得把旧数据标成最新。
- 详情/实例弹窗：自动版本只读展示跟踪条件与评估说明，无原地编辑；实例弹窗隐藏可编辑订阅，只读品种来源/周期/当前生效名单摘要，只提交版本与资金切片；手动版弹窗不变。
- 监控：只读「跟踪名单」卡展示当前生效/待生效/仅平仓（退出中）/已移出·订阅已释放/评估未生效/合法空名单/加载失败；以 `/universe` 的 active/exit_only/staged/released 为准，不按订阅或空列表推断释放；`subscriptions` 仅作行情需求摘要。
- 回测：自动版本新建弹窗隐藏品种树并要求起止日期；列表/详情摘要「自动跟踪 · 成员并集数 · 调整次数」；详情「跟踪名单」逐日区块、零成员/blocked/degraded 文案、图表品种取曾进入 ∪ 实际成交；扫描按钮禁用 + 常驻说明；旧报告/static 不显示新术语、不补字段。

### 16.7 已知限制/风险

- **非 PIT**：资格映射（生效日 2026-11-15）、合约乘数、注册表均为当前快照；用其回测/预览历史存在幸存者/资格/乘数偏差，v1 不提供版本化 PIT 目录，不构成 PIT 历史结论。
- **CODE 写死品种不自动迁移**：既有 CODE 中写死的符号清单/判断（如 `INSTRUMENTS` 等常量）不会因自动跟踪而扩展；父进程 gate 是最终权威（越权开仓仍被拒）。要交易新纳入品种，需新建版本并改用 `ctx.membership()/ctx.instrument()/ctx.instruments()`；不从父进程注入/改写用户模块。`ctx.instruments()` 元数据来自当前目录，不完整时只含已知项。
- **模板 R-22（仅后端兼容 API）**：前端向导不暴露模板选择，R-22 409 仅在通过兼容 `template_key` API（可带 `universe_policy`）创建且已有同模板副本时出现；每用户同一 `source_template_key` 最多一份副本（含默认 seed 副本），副本唯一规则保持不变。模板 auto 仅通过顶层 `universe_policy`（不接受 `auto_universe` 别名，`null`/缺省按 static，非模板请求带该字段 422 `UNIVERSE_POLICY_INVALID`）。`POST /api/strategies/{id}/versions` 未新增 `universe_policy`，给自动策略保存新版本仍走既有 `plan + (ir|code)`，auto policy 写在 `plan.universe`。
- **扫描/回测限制**：auto 禁用 `/scan`（422）；auto 回测必须显式起止日期、不接受客户端 `symbols`；换月事件统一读 canonical `roll_events_validated.json`（`roll_source=raw_5m` 仅兼容别名），真实段外旧段（非 default40 未重做 TDX L8 推断）与 2026 实盘 TQ 段保留披露；流式内存预算超限为显式 `FAILED ROLLING_BACKTEST_MEMORY_LIMIT`，不静默降级；预热不足按真实可用根数记录、不补造。
- **调度边界**：评估基于维护 marker 的 final 日线；无 marker/未 final/错过 20:30 不追补、不盘中重选；16:35 是目标而非单独硬保证（20:30 为硬截止）。新实例首次启动可用当日已存快照作初始名单（初始化捷径）；首应用/首次失败后关闭。
- **换月时点差异（Q-11，待决）**：回测按 `TradingDayFirstBarScheduler` 在事件交易日 D 首根（夜盘 D-1 21:00、日盘 D 09:00/09:30）执行；实盘在 D 16:30 才按 validated 建 `RollPlan`，`_next_exec_bar` 取下一可交易时段（夜盘 D 21:00、日盘 D+1 09:00/09:30）→ 晚一个交易日，D 开盘前不知道 D 换月。PIT40 真实段 299 条 canonical 事件中 242 条 ts=21:00（约 81%）、57 条 ts=09:00；dev DB `roll_plans` 仅 2 条测试/手工，无真实 T3；未决前不得宣称回测/实盘换月同刻。
- **验收边界**：自动跟踪基础设施已实现；定向单测/组件测试/mock E2E、后端全量 R0f（4978 passed；2026-12-26 配额变更后）与开发库迁移/真实 API preview/自动回测 smoke 的当前证据见 `docs/backlog.md §5` Q-09；独立 reviewer 复审 P0=0/P1=0、可验收（原 P2-1..P2-5 关闭；残留 P2-A/P2-B/进程级 recovery 接线测试缺口见 Q-09），UI 最终签收通过（真实浏览器 + mock 业务接口；剩余 P2 仅 760 表格横滚提示/断言）。**真实 UI + 真实后端全链路 E2E、seed 默认副本/模板兼容路径真实 E2E（前端向导不暴露模板）、真实 CTP 端到端、完整 `test.sh mig`、部署验证/独立纸面尚未完成**；当前 UI E2E 仅使用 mock 业务接口；smoke 只验证链路，不构成策略/OOS/实盘绩效结论。2026 数据封存：验证/研究用回测 `end_date ≤ 2025-12-31`，当前数据/参考名单预览可用当前日期；该约束不是产品日期控件硬编码。自动名单配额上限规则（2026-12-26）已过新增/受影响定向测试、后端全量 R0f、前端全量 Vitest 与真实 API 预览/短窗回测；新增前端配额文案/摘要仅单测/typecheck，未重拍 UI 审计截图；见 Q-09。换月 canonical 重建（Q-10）已落地并有 default40/54 候选审计、`test_roll_canonical.py` 1 passed 与受影响 rolling 定向 34 passed；真实短窗 raw5m auto 回测 `bt-5deda18fe1a7` SUCCEEDED（15 日、member_limit=10）。真实段外旧段与 2026 实盘 TQ 段仍保留；实盘/回测换月时点差异 Q-11 未决。
- **市场页旧行为不变**：`_avg_turnover_20d` 仍仅用于市场页展示与静态分组默认勾选；resolver/回测/实盘不调用它，也不回退 `default40`/静态默认池。static/LEGACY 的规范化、hash、回测、报告、扫描、UI 与既有报告字段不变；旧报告缺字段不补。
- **配额上限**：自动名单受用户「单实例最大订阅品种数」`max_symbols_per_instance`（默认 10；0 允许空名单）上限；快照仍保存全量合格成员，预览/自动回测/实盘生效名单按 `total_turnover_yuan` 降序、同额 symbol 升序取前 N。**管理员同样受自动上限约束**（与 static 管理员豁免不同），其他配额不变；实例创建不按动态订阅数校验该配额。已 APPLIED/已确认预置 PENDING 不改写，配额变更下一次评估生效；既有 active 超出进入 exit-only，exit-only 可暂时使订阅数 >N。`DRAINING`/用户 stop 仍走原有全实例退出语义，全局失败只禁新开、不清仓、不停实例。

### 16.8 模板创建自动跟踪（`template_key + universe_policy`，后端兼容/非 UI 入口）

> **入口限定（用户 2026-12-26 决策）**：前端新建向导已移除模板来源选项、模板加载、模板分支与 `createFromTemplate` 调用；「常用策略来源」仅保留三种预设（单周期 / 方向+触发 / 多阶段）。模板仅用于新用户默认 seed 副本（R-22/R-24 内部）与后端兼容 API；本节为后端兼容契约，不是当前 UI 入口。

常用模板（`GET /api/strategies/templates`，当前 `DEFAULT_TREND_ATR`）为**后端兼容/seed 内部能力**（非前端新建主路径）；`POST /api/strategies` 在既有模板 payload 上新增可选顶层字段 `universe_policy`（与前端口径 `RollingUniversePolicy` 同名同构）：

```json
{
  "name": "我的自动趋势",
  "template_key": "DEFAULT_TREND_ATR",
  "params": {"fast_window": 8, "slow_window": 34, "atr_window": 18, "stop_multiplier": 2},
  "universe_policy": {
    "mode": "auto_turnover",
    "eligibility_groups": ["RETAIL", "GATE_100K"],
    "window_trading_days": 20,
    "min_avg_turnover_yuan": 2000000000,
    "evaluation": "after_close",
    "effective": "next_trading_day_first_session",
    "removed_policy": "exit_only"
  }
}
```

- `universe` 省略或 `[]`；非空 → 422 `UNIVERSE_TEMPLATE_CONFLICT`（path `/universe`）。`universe_policy` 可只传 `mode=auto_turnover` + 需要覆盖的条件，其余缺省在规范化时物化（分组顺序按 `RETAIL→GATE_100K→GATE_500K`）；错误码/字段路径：`UNIVERSE_POLICY_INVALID`、`UNIVERSE_GROUP_UNSUPPORTED`、`UNIVERSE_WINDOW_INVALID`、`UNIVERSE_THRESHOLD_INVALID`，path 前缀 `/universe_policy`（如 `/universe_policy/window_trading_days`）。`undefined`/`null` 一律按 static。
- 服务端生成 `kind=CODE` 版本：`source=form_generated`、`plan.universe=<规范化 7 键 policy>`（无 symbols）、`plan.rules=[{id: template.key.lower(), name, summary, execution:{timeframe, mode:"next_open"}}]`、`plan.timeframes={execution: template_execution_timeframe(evaluation), evaluation: [...]}`（与 static 模板完全相同）；`code`/entrypoints/`params_schema` 来自模板，`params` 先按模板默认值合并再按规则校验（含 `risk` 保留键）。模板只提供静态默认品种 `default_universe` 给手动模式；自动模式**不**读取/回退它。
- 返回值/落库：`plan` 与版本快照实际保存 auto policy；`plan_hash`/`policy_hash` 由规范化 PLAN/policy 计算；`universe=[]`；`universe_mode=auto_turnover`、`universe_policy`、`policy_hash`、`dynamic_required_data=true`；`source_template_key=template.key`。`GET /api/strategies/{id}`、版本列表、实例创建/回测/监控据此识别 auto；不依赖响应标记。
- 写库前校验链：`prepare_template_contract` → `validate_plan_payload(plan, mode="custom_code", entrypoints=...)` → `ensure_prepared_dry_run`（真实 validation worker；auto 使用合成 `rb/i/TA` 的 bwrap CODE dry-run，失败 fail-closed；不改冻结 PLAN/hash）。`POST /api/strategies/plan/validate` 对生成后的 auto PLAN（`mode=custom_code` + entrypoints）返回 `required_data=[]`、`dynamic_required_data=true` 及相同 `plan_hash/policy_hash`；`POST /api/strategies/dry-run` 草稿走同一 auto dry-run 机制。
- 冲突与隔离：`template_key` 与 `plan/ir/code/source_code` 同传 → 既有 422 `TEMPLATE_CODE_CONFLICT`；`universe_policy` 与 `mode=IR/CODE`（非模板）同传 → 422 `UNIVERSE_POLICY_INVALID`（path `/universe_policy`）；模板 `universe_policy` 与 `mode=IR/CODE` 同传优先 `TEMPLATE_CODE_CONFLICT`。任何失败都不写策略/版本（不消耗配额/不触发唯一索引）。
- 静态模板不变：不带 `universe_policy` 或传 `null` 时的 payload、生成 PLAN（`symbols`）、默认品种、参数/规则/周期、响应字段与存量行为全部保持逐位不变。
- 模板 auto 生成后走与 IR/CODE auto 相同的实例/回测/调度链路：创建 auto 实例不接受 subscriptions（422 `UNIVERSE_SUBSCRIPTIONS_DERIVED`），初始 universe state 为空/blocked，启动后由 universe 协调器按维护 marker 评估/应用；回测按逐日重建；扫描禁用。**模板 auto 仅由后端兼容 API（`template_key + universe_policy`）创建；前端向导不暴露模板选择、不提交 `template_key`**；兼容调用已有同模板副本时仍返回 409 `TEMPLATE_INSTANCE_EXISTS`。模板 auto 生成后的预览/实例/回测同样按当前用户或实例 owner 的 `max_symbols_per_instance` 截取自动名单（管理员同样；0 允许空名单）；模板只决定代码/规则，不绕过自动配额，也不改变快照全量合格口径。
- 顶层 `universe_policy` 仅适用于模板创建 `POST /api/strategies`；`POST /api/strategies/{id}/versions` 不接受顶层 `universe_policy`，给自动策略保存新版本仍走既有 `plan + (ir|code)` 契约（auto policy 写在 `plan.universe`）。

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
