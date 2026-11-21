# 实盘自动移仓（RollPlan）设计页

> 状态：**设计已确认（2026-11-20）；实施中（2026-11-21 回写）**。
> 实施进度（2026-11-21 更新）：**RC-F / RC-G / RC-G3 / RC-H 完成**（H 已补保护单/策略/持仓/回测联动标记与 `/rolls?plan_id=` 深链）；**RC-I 真实 T3 待交易时段**；**账号隔离 T3 验收 BLOCKED**（缺第二真实账号/环境，维持 BLOCKED，不判 PASS）。
> **代码完成 ≠ T3 / 需求 DONE**：W-RC-R20～R28 全部未执行。实现偏差与已知 P2 见 §15.1。
> 已提交：后端 `46e2bdf`、前端基础 `258154f`、换月后 CLOSE 按 ownership 合约 `8a1c39a`；SIM 已部署、迁移 `c7d8e9f0a1b2`、`dry_run` 409 `OLD_CONTRACT_NO_POSITION` 无副作用；H 联动与成本接入在**工作区未提交**。
> 用户确认口径：系统外仓有柜台均价即按账号持仓纳入移仓（仅均价缺失标 `COST_UNKNOWN`）；
> 16:30 maintenance 更新 `roll_events_validated` 后判定、下一可交易时段执行；
> 保护单按价差迁移；失败复用普通开/平仓风险处理，有限重试后转人工/停止实例；
> 超策略上限时旧仓全平、新仓缩到上限并记录。
> 关联设计：`docs/features/trading-cost-model-design.md`（本页所有移仓成交按该页 `CostProfile` 计费）。
> 上游真相：`AGENTS.md` 设计原则②④⑤、`live-multi-account-execution-design.md`（active/retained）、
> `system-trading.md`（唯一交易出口/对账/保护单）、`protective-orders.md`、`strategy-ir-and-runtime.md`、
> `inventory.md §8.8/§8.9`、`docs/agents/architect.md` 高频陷阱。
> 代码锚点（设计前基线，只读核对 2026-11-20；实现后现状见 §14/§15.1，锚点不随实现改写）：
> - `infrastructure/backtest/engine.py::_rollover`：回测已有"bar.contract 变化 → 平旧开新"，数量一致、市价、下一根成交；
> - `application/strategy_ir_backtest.py`：IR 回测 `roll_mode="none"`，**未实现换月**；
> - `application/strategy_runtime.py::_normalize_contract`：只把连续合约代码换成本地主力，不主动移仓；
> - `application/main_contract_service.py::resolve`：TQ 快照 `underlying_symbol` 优先 + `data/main_contracts.json` 兜底；
> - `strategy_position_ownership`：活动唯一索引 `(COALESCE(account_id,-1), symbol) WHERE released_at IS NULL`，
>   `strategy_live_recovery.py::_recover_ownership_delta` 已有 OPEN 成交时 `existing.contract = row.contract` 的先例；
> - 手工单 `instance_id="manual"`、人工平仓 `instance_id="manual-close"`；
> - `protective_orders`：`instance_id` 非空=策略维护；`ARMED/TRIGGERED/EXECUTING` 为活动态；OCO 按 `oco_group`；
> - `trade_gateway._AccountRouter`：retained 只允许 reduce-only；`reconciled=False` 只阻断新开仓；
> - `processes/maintenance.py`：每日 16:30 维护；成功时经 `scripts/data/refresh_roll_data.py` 刷新
>   `data/roll_events.json` / `roll_events_validated.json`（现有周/滞后策略，失败保留旧文件）；
> - `application/broker_position_snapshot.py`：柜台持仓快照读取；设计需补齐持仓均价映射
>   （柜台持仓行均价口径，不把结算价当开仓均价）；
> - `common/trading_calendar.py`：交易日/下一交易日可判定。
> 生命周期：闭环后由 product 沉淀永久口径（`inventory.md`/角色卡）→ 删除本文件，git 历史保留。

---

## 1. 背景与目标

一句话：当品种主力合约切换时，系统像回测一样自动把**该账号该品种的持仓**从旧合约平掉、在新合约按策略上限等量或缩量开回，同时按价差迁移保护单与持仓归属（ownership），全过程显式状态、可重试、可人工接管、可审计。

现状问题：

1. 回测（经典引擎）会在 `bar.contract` 变化时自动平旧开新；实盘完全依赖人工，换月后旧合约流动性下降、持仓与保护单留在旧合约，无人值守目标不成立。
2. IR/CODE 回测 `roll_mode="none"`，与实盘"应该怎么移仓"没有共享语义，回测与实盘不同构。
3. 策略仓（`strategy_position_ownership`）、平台手工仓（无 ownership、`instance_id=manual`）与系统外仓（柜台有仓但本地无成交流水）需要统一归属；旧口径把系统外仓一律转人工，无法无人值守。
4. 保护单绑定 `contract`，换月后不会跟随；直接平旧会让保护单瞬间失效（裸仓）；外部终端保护单系统不可见，不能假装已迁移。
5. 移仓涉及"平旧（减仓）+ 开新（开仓）"两笔方向相反的交易，在 `retained` 账号/对账未完成/行情不可用/部分成交下极易出现净敞口翻倍或重复下单，必须有显式状态机与幂等。
6. 旧口径在 16:30 收盘后立即判断/下单，既缺少验证事件，也容易在不可交易窗口产生无效委托。

目标：

- 以 16:30 maintenance 刷新/校验后的 `roll_events_validated` 为事件源；按账号维度生成 `RollPlan`，状态机驱动执行。
- 策略仓、平台手工仓、系统外仓（有柜台均价）都覆盖；系统外仓按账号持仓处理，统一计划模型。
- 保护单按价差迁移，OCO 整组迁移；外部终端保护单不可见则不迁移，只告警/人工。
- 16:30 只判定并生成计划；执行在事件后第一个可交易执行 bar 的 open；实盘成交允许晚于该 bar，但不追价。
- 部分成交、拒单、断线、对账未通过、行情不可用均有明确、fail-closed 的处理；失败复用普通开/平仓风险处理，有限重试后转人工/停止实例。
- 移仓超过策略单品种最大持仓时：旧仓全部平掉，新仓只开到不超过策略上限，记录 `ROLL_REDUCED_BY_POSITION_LIMIT`。
- 回测与实盘共享 `RollDecision`/`RollPolicy` 语义；回测报告单列换月成本与事件。
- 全过程写 `audit_log` 与 `risk_events`，提供 API/前端查看与人工介入。

---

## 2. 术语

| 术语 | 定义 | 可检验口径 |
|---|---|---|
| **主力切换** | `roll_events_validated` 中 `verified=true`/`validation=ok` 的事件，且与 `resolve(symbol)` 校验一致 | 16:30 maintenance 后读取；事件 `event_ts` 属于最近已收盘交易日；采样只作校验 |
| **RollPlan** | 一次"该账号该品种从旧合约搬到新合约"的持久化计划 | `(account_id, symbol, old_contract, new_contract)` 至多一个非终态计划 |
| **策略仓** | 有活动 `strategy_position_ownership` 行、`contract=old_contract` 的持仓部分 | `remaining_qty > 0` |
| **手工仓** | 平台手工仓：本地 `trades` 可追溯、但无活动 ownership 覆盖的持仓部分（含 `instance_id=manual`） | `broker_net − Σownership.remaining − 系统外仓 > 0` |
| **系统外仓** | 柜台有仓但本地无成交投影；系统通过 `broker_positions` 捕获合约/方向/数量/均价 | 有均价按柜台均价纳入移仓；均价缺失标 `COST_UNKNOWN`，不自动迁移 |
| **外部终端保护单** | 外部终端挂出、系统不可见的保护单 | 不迁移，只告警/人工；不得声称已迁移 |
| **移仓数量** | 本次计划搬迁的数量 = 策略仓 + 手工仓 + 系统外仓（有均价），且 ≤ 柜台净持仓；开新量还受策略单品种上限约束 | 三处勾稽一致；超限缩量有记录 |
| **平旧腿** | 旧合约反向平仓，SHFE 类按今昨桶拆 `CLOSE_TODAY/CLOSE_YESTERDAY` | `roll_legs.leg_type=CLOSE_OLD` |
| **开新腿** | 新合约同向开仓 `OPEN` | `roll_legs.leg_type=OPEN_NEW` |
| **保护单价差** | 旧触发价相对旧仓开仓基准价的偏移 | `新触发价 = 新仓成交均价 + (旧触发价 − 旧仓开仓基准价)`；多空同一公式，方向由价差符号表达 |
| **执行 bar** | 事件日 16:30 判定后，下一可交易时段的第一根 1m final bar | 其 `open` 为执行基准；实盘成交允许晚于该 bar |
| **裸仓窗口** | 开新成交到新保护单 `ARMED` 之间的时间 | 目标 ≤ 5s；超时 P0 |
| **retained 账号** | `AccountRuntimeRegistry` 判定的非 active 但有敞口账号 | 本设计**不自动移仓**，只告警 |

---

## 3. 不变量（INV-ROLL，逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-ROLL-1 | 事件源唯一：只有"16:30 `roll_events_validated` 验证事件 + 与主力解析一致 + 账号在旧合约有可追溯持仓"才生成 `RollPlan`；策略代码、前端、手工请求只能"申请"计划，不能直接触发平旧开新 | 检测单测；API 无绕过路径；审计唯一 |
| INV-ROLL-2 | 一个 `(account_id, symbol, old_contract, new_contract)` 至多一个非终态计划；重复检测/重复请求复用同一计划 | DB 部分唯一索引 + 并发单测 |
| INV-ROLL-3 | 先平旧、后开新：**旧腿未全部成交（或未确认撤单）前禁止发起开新**；任何时刻该品种同方向净敞口不得超过移仓前 | 状态机单测；净敞口断言 |
| INV-ROLL-4 | 数量勾稽：平旧累计成交 = 计划移仓量；开新累计成交 = `min(计划移仓量, 策略单品种上限余额)`；超策略上限的差额只缩新仓并记 `ROLL_REDUCED_BY_POSITION_LIMIT`，不得超量、不得把剩余留在旧合约；超量写 P0 并停止 | 成交汇总单测；`ORDER_OVERFILL` 复用 |
| INV-ROLL-5 | 策略仓与非策略账号仓分开计量：策略仓按 ownership `remaining_qty` 精确搬迁并更新同一 ownership 行；手工仓/系统外仓按 `broker_net − Σownership` 搬迁且**不得创建 ownership**；系统外仓记录 `cost_basis_source=BROKER_AVG` | ownership 单测；SQL 断言手工/系统外仓无新行 |
| INV-ROLL-6 | `retained` 账号不自动移仓（开新会被 Router 拒绝）；写 P1 `ROLL_RETAINED_SKIPPED`，只允许人工平旧 | 单测 + 真实 retained 账号 |
| INV-ROLL-7 | 系统外仓（本地无成交投影、柜台有仓）通过 `broker_positions` 的合约/方向/数量/均价识别：**有均价按柜台均价纳入自动移仓**；仅均价缺失标 `COST_UNKNOWN` 并转人工；外部终端保护单不可见，不迁移，只告警/人工 | 单测：柜台有仓+有均价纳入；无均价 `COST_UNKNOWN`；外部保护单告警 |
| INV-ROLL-8 | 保护单迁移按价差：旧仓平掉时撤旧保护单（`CANCELLED`，`reason=ROLL_PROTECTIVE_MIGRATED`），新仓成交后按 `新触发价=新仓成交均价+(旧触发价−旧仓开仓基准价)` 重建 `ARMED`；OCO 整组同成同败；数量按归属截断，超归属/无法表达价差转人工；外部终端保护单不迁移 | 保护单单测；OCO 组断言；多空价差例 |
| INV-ROLL-9 | 价差迁移边界：新触发价必须 tick 对齐且在交易所允许价格范围；旧仓开仓基准价缺失 → `COST_UNKNOWN`；价差导致止损/止盈穿越新均价等不合法 → 不迁移、恢复旧单并转人工；不做任意放宽/收紧 | 价格边界单测；多空反向例 |
| INV-ROLL-10 | 移仓期间 ownership 行标 `rolling_plan_id`，策略实例的新 OPEN/CLOSE 意图一律拒绝 `ROLL_IN_PROGRESS`；防止与移仓腿重复平/开 | 策略门控单测 |
| INV-ROLL-11 | ownership 迁移只发生在开新成交确认后：`contract=new`、`remaining_qty=策略组实际开新成交量`（正常=策略计划；缩量按分配顺序扣减）、清 `rolling_plan_id`；旧腿平仓成交**不递减** `remaining_qty`（记 `closed_for_roll_qty`） | 状态迁移单测；活动唯一索引不冲突 |
| INV-ROLL-12 | 幂等：计划/腿/订单/成交/审计全部可重复执行不产生第二次副作用；订单 `idempotency_key` 以 `plan_id` 派生；`orders.signal_id ≤ 32` 字符 | 重复调用/重启单测 |
| INV-ROLL-13 | 重启恢复：非终态计划从 DB + 柜台快照重建；恢复前先完成对账；无法判定时 `MANUAL_REQUIRED`，不猜测继续 | 重启单测 |
| INV-ROLL-14 | 行情 fail-closed：执行只读该账号 CTP 执行源（LIVE）/TQ（SIM 按现有选源）；不可用即延后，禁止用旧 tick/TQ 替代 LIVE | 注入无行情单测 |
| INV-ROLL-15 | 账号隔离：计划、腿、订单、保护单、审计、风险事件全部带 `account_id`；A 账号计划不得读写 B 账号仓位/保护单 | `account_id` 链路检查 + R1 |
| INV-ROLL-16 | 时间口径：容器 TZ=Asia/Shanghai，一律 `datetime.now()`；执行窗口/交易日判定用 `trading_calendar`，不手写节假日 | 代码审查 |
| INV-ROLL-17 | 人工介入只能"重试/确认完成/取消未执行计划"，不得修改已发生成交；所有人工操作写审计（actor/原因） | API 单测 + 审计 |
| INV-ROLL-18 | 与回测同源：`RollPolicy.decide()` 是唯一触发/数量/方向/执行 bar 判定；回测 adapter 与实盘 adapter 实现同一 `RollPort`；回测报告与实盘计划字段同构 | domain 单测；两 adapter 契约测试 |
| INV-ROLL-19 | 移仓成本必须单列：平旧/开新按 `CostProfile` 正常计费，报告/计划记录 `roll_cost`，不得吞进普通成交统计 | 报告/计划金额勾稽 |
| INV-ROLL-20 | 不做静默降级：任何"跳过/延迟/放弃"必须写状态与风险事件；禁止只打日志 | 代码审查 + 事件断言 |
| INV-ROLL-21 | 事件时点：换月事件只在 16:30 maintenance 完成 `roll_events_validated` 刷新/校验后判定；文件缺失、校验失败或事件未 `verified` 不生成计划；16:30 收盘后不得立即下单 | 单测：维护失败不生成；成功只建计划不下单 |
| INV-ROLL-22 | 执行时点：实盘与回测共用 `RollPolicy`，目标执行价为事件后第一个可交易执行 bar 的 `open`；实盘成交允许晚于该 bar，但触发顺序/方向/数量/成本口径不变，不市价追单 | 两 adapter 契约测试；无目标 bar 延后 |
| INV-ROLL-23 | 超限缩量：旧仓全部平掉；新仓总量 ≤ 策略单品种最大持仓；差额写 `ROLL_REDUCED_BY_POSITION_LIMIT`，不留在旧合约、不超限补开；缩量在策略/非策略组间的分配顺序由实现裁决，但总量不得超限 | 单测 + 风险事件断言 |

---

## 4. 触发与事件源

### 4.1 事件源（唯一）

- 实盘：以 16:30 maintenance 刷新/校验后的 `backend/data/roll_events_validated.json` 为唯一换月事件源；只取 `verified=true`、`validation=ok`、`ts` 属于最近已收盘交易日的事件。不得用未校验 `roll_events.json` 直接执行。
- maintenance 步骤成功刷新，或明确 `validate=SKIP` 且现有 validated 文件可读、覆盖当日事件，才允许判定；刷新失败/文件缺失/事件未验证 → 不生成计划，写 P1 `ROLL_VALIDATED_UNAVAILABLE`，等下一交易日维护；不得猜测，也不得在 16:30 后立即下单。
- 权威主力解析仍用 `main_contract_service.resolve(symbol)` 同口径（TQ 快照 `underlying_symbol` 优先，`data/main_contracts.json` 兜底）；实盘轻量解析器与 `subscription_manager._default_main_contract` 同口径，用于校验 validated 事件的 `old/new` 与当前主力一致；不一致 → 不生成计划，写 P1。
- 回测：同一 `RollPolicy`；事件日 16:30 为决策点，读取同结构事件（可由 `bar.contract` 变化构造），在事件后第一个可交易 bar 的 `open` 成交。

### 4.2 事件校验与去抖

- 同一 `(symbol, old_contract, new_contract, event_ts)` 只生成一个计划；同日同品种多条矛盾事件 → `MANUAL_REQUIRED`，不猜。
- 新主力合约必须可下单（`is_contract_of` 校验通过、非 `9999` 占位）；否则不生成计划。
- 事件日旧合约无持仓 → 只记录 `roll.observed`（不建计划），避免噪音。
- 盘中主力采样/连续 3 次一致**只用于校验与观测，不再作为执行触发**；执行触发收敛到 16:30 maintenance 的 validated 事件。维护时刻/采样参数可配，默认 16:30。

### 4.3 执行时点

- 16:30 maintenance 只判定并生成 `RollPlan`，不在收盘后立即下单。
- 执行目标：事件后第一个可交易执行 bar 的 `open`。该 bar 由 `trading_calendar` + 品种 session + 账号 `ctp_session_profile` 计算；实盘与回测共用 `RollPolicy` 的同一判定。
- 实盘允许成交晚于目标 bar（延迟/排队/部分成交），但触发、先平旧后开新、方向/数量/成本口径不变；不市价追单，不无限重试。
- 不执行窗口：集合竞价、涨跌停封板、`ctp_session_profile` 窗口外（`SIMNOW_7X24` 白天不服务）、会话未 ready/对账未完成（开新延后；平旧可按 reduce-only 规则放行）。
- 回测：事件日 16:30 后为决策点，事件后第一个可交易 bar 的 `open` 成交；报告记录 `event_ts`、`decision_ts`、`exec_bar_ts`、`exec_price`。

---

## 5. 仓归属识别（唯一算法）

输入（同一账号、同一 symbol、旧合约）：

1. 柜台持仓快照 `trade:broker_positions:<account_id>`（必须 `ok=true`、`checked_at` 新鲜 180s、账号 reconcile `ok=true`），含合约/方向/数量/今昨桶/**持仓均价**；
2. 活动 `strategy_position_ownership`（`account_id`、`symbol`、`released_at IS NULL`）；
3. 本地成交投影（`trades` join `orders`，`coalesce(trade.account_id, order.account_id)`）；
4. `roll_events_validated` 的 `(old_contract, new_contract, event_ts)` 验证事件。

算法（语义）：

```
broker_net = 柜台旧合约该方向净持仓（权威）
broker_avg = 柜台该合约方向持仓均价（今昨分行时按数量加权；不得用结算价代替）
ownership = 活动行（同 symbol 至多 1 行，INV-ROLL-11）
strategy_qty = ownership.remaining_qty（若 ownership.contract == old，否则 0 并告警）
non_strategy_qty = broker_net - strategy_qty
manual_qty = 本地可追溯手工仓（trades 投影，instance_id=manual 或非策略实例）
system_external_qty = non_strategy_qty - manual_qty
if broker_net == 0: 无仓，结束
if strategy_qty < 0 or non_strategy_qty < 0 or manual_qty < 0: 数据不一致 → MANUAL_REQUIRED
if ownership.contract != old 且 strategy_qty > 0: 归属与柜台不一致 → MANUAL_REQUIRED
if system_external_qty > 0:
    if broker_avg is None: COST_UNKNOWN → 该部分不自动迁移，转人工
    else: 纳入移仓，cost_basis_source=BROKER_AVG, cost_basis_price=broker_avg
```

- **策略仓**：`ownership` 行必须存在且 `contract=old`；移仓数量取 `remaining_qty`；开新受策略单品种上限约束。
- **手工仓 / 系统外仓**：统一非策略账号仓；手工仓必须有本地成交投影，系统外仓以柜台 `broker_positions` 为准且必须有均价；移仓后**不创建 ownership**。
- 同一旧合约同时有策略仓与非策略仓：允许，但生成**两个 leg 组**（`STRATEGY` / `MANUAL`，后者含系统外仓）分开记录，保护单按归属匹配；两组仍受"先平旧后开新"约束。
- 超策略上限：旧仓全部平掉；新仓总量只开到不超过策略上限，差额记 `ROLL_REDUCED_BY_POSITION_LIMIT`；平台手工仓/系统外仓统一按账号持仓处理，不因非策略属性豁免上限。
- 混合无法拆分（保护单数量 > 对应归属数量、同方向均价无法加权等）→ `MANUAL_REQUIRED`，不猜测。

---

## 6. RollPlan 数据模型与状态机

### 6.1 表（新增）

`roll_plans`：

| 列 | 说明 |
|---|---|
| `id` / `plan_id` | `plan_id = roll-<12hex>`（订单 signal_id 派生后 ≤32） |
| `owner_id` / `account_id` | 归属与账号隔离 |
| `symbol` / `old_contract` / `new_contract` | 品种与合约 |
| `trigger_source` | `validated_event`（实盘 16:30）/ `manual` / `backtest` |
| `status` | 见 §6.2 |
| `ownership_kind` | `STRATEGY` / `MANUAL` / `MIXED`（`MANUAL` 含手工仓与系统外仓；混合时计划下挂两个组） |
| `planned_qty` | 移仓计划总量 |
| `strategy_qty` / `manual_qty` / `external_qty` | 分组数量；`external_qty` 为其中系统外仓数量 |
| `cost_unknown_qty` | 均价缺失、不自动迁移的数量（默认 0） |
| `reduced_qty` | 超策略上限导致的新仓缩减量（默认 0） |
| `close_filled` / `open_filled` | 累计成交（勾稽） |
| `event_ts` / `decision_ts` / `exec_bar_ts` | 事件、16:30 判定、目标执行 bar |
| `attempts` / `last_error` | 重试 |
| `detected_at` / `started_at` / `finished_at` | 时间 |
| `created_at` / `updated_at` | 审计 |

约束：部分唯一索引 `(account_id, symbol, old_contract, new_contract) WHERE status NOT IN (终态)`；索引 `(owner_id, status, detected_at desc)`。

`roll_legs`：

| 列 | 说明 |
|---|---|
| `id` / `plan_id` | 关联 |
| `leg_group` | `STRATEGY` / `MANUAL`（后者含手工仓与系统外仓） |
| `leg_type` | `CLOSE_OLD` / `OPEN_NEW` / `PROTECTIVE_CANCEL` / `PROTECTIVE_REBUILD` |
| `seq` | 同一组同类型的腿序号；OCO 多保护单靠它区分 |
| `contract` / `direction` / `quantity` | 计划 |
| `filled_qty` | 累计 |
| `cost_basis_source` / `cost_basis_price` | `OWNERSHIP` / `TRADES` / `BROKER_AVG`；旧仓开仓基准价（保护单价差迁移用） |
| `order_id` / `protective_id` | 关联订单/保护单 |
| `status` / `error` | `PENDING/SUBMITTED/PARTIAL/FILLED/REJECTED/CANCELLED/FAILED` |
| `attempts` / `updated_at` | 重试 |

约束：`unique(plan_id, leg_group, leg_type, contract, seq)`（OCO 多保护单不冲突）；`filled_qty <= quantity`。

`protective_orders` 增列：`roll_plan_id`（nullable）、`roll_source_protective_id`（nullable，指向被迁移的旧单）。
`strategy_position_ownership` 增列：`rolling_plan_id`（nullable）、`closed_for_roll_qty`（QTY，默认 0）。

### 6.2 状态机

```
DETECTED
  ├─ PRECHECK_BLOCKED ──────────────────────────────→ MANUAL_REQUIRED
  └─ PRECHECK_OK
       → WAITING_EXEC_BAR（16:30 后等下一可交易 bar，不在收盘后下单）
       → PROTECTIVE_SUSPENDING（撤旧）
       → CLOSE_SUBMITTED
       → CLOSE_PARTIAL ──补单/撤单重报──→ CLOSE_SUBMITTED
       → CLOSE_FILLED
       → OPEN_SUBMITTED
       → OPEN_PARTIAL ──补单──→ OPEN_SUBMITTED
       → OPEN_FILLED
       → PROTECTIVE_REBUILDING
       → PROTECTIVE_REBUILT
       → COMPLETED

任意执行态 --有界重试耗尽/不可恢复--> MANUAL_REQUIRED
未提交平旧的计划 --人工/账号禁用--> CANCELLED
```

- 终态：`COMPLETED` / `MANUAL_REQUIRED` / `CANCELLED`。
- `WAITING_EXEC_BAR`：计划已生成但目标执行 bar 尚未到/不可交易；可被人工取消，不得在该状态直接下单。
- `CLOSE_PARTIAL` 允许"剩余撤单重报"；`OPEN_PARTIAL` 只补未成交量，不超过计划。
- 状态转换写 `audit_log(action=roll.*)`；`MANUAL_REQUIRED` 同时写 `risk_events`。

---

## 7. 执行流程（逐步失败行为）

执行基准价：事件后第一个可交易执行 bar 的 `open`。实盘允许成交晚于该 bar，但不得改为追价；成本口径按该 bar + `CostProfile` 记录。

| 步骤 | 动作 | 失败行为 |
|---|---|---|
| 0 等待执行 bar | 16:30 判定后进入 `WAITING_EXEC_BAR`；等事件后第一个可交易执行 bar，不在 16:30 收盘后下单 | 无可用 bar/窗口外 → 延后到下一个可交易 bar；超时 P1 `ROLL_EXEC_BAR_MISSED`；不降级用 TQ/旧 tick |
| 1 预检 | 校验 active 账号、会话 ready、快照新鲜、对账状态、行情可执行、旧/新合约合法、validated 事件、柜台均价、归属可拆分、策略上限 | 任一失败：不进入执行；可恢复的延后（行情/对账），不可恢复的 `MANUAL_REQUIRED`；均价缺失标 `COST_UNKNOWN` |
| 2 撤旧保护单 | 按归属匹配活动保护单；OCO 整组；置 `CANCELLED(reason=ROLL_PROTECTIVE_MIGRATED)`，写 `roll_source_protective_id`；外部终端保护单不可见，只告警 | 撤单失败（非 ARMED）→ 延后重试；持续失败 → `MANUAL_REQUIRED`，旧仓保护仍在 |
| 3 平旧提交 | 数量 = 该组计划量（旧仓全部平掉）；SHFE 类按今昨桶拆分；`offset=CLOSE_TODAY/CLOSE_YESTERDAY`；`instance_id` 保持策略实例 id 或 `manual`（不新造） | 复用普通平仓风险处理：拒单/行情不可用按普通规则退避重试；有限重试后恢复旧保护单并转人工/停止实例 |
| 4 平旧成交 | 累计成交；部分成交则撤剩余、重报剩余；确认旧腿 `filled == planned` | 超时/未确认 → 保持 `CLOSE_PARTIAL`，不开新；超过重试上限 → `MANUAL_REQUIRED`（旧保护单按剩余重建） |
| 5 开新提交 | 仅当旧腿全部成交；开新总量 = `min(计划, 策略上限余额)`；方向 = 原持仓方向；价格类型默认 MARKET（以目标 bar open 为基准，受执行滑点上限保护），可配置为对价 LIMIT | 复用普通开仓风险处理：对账未通过延后；拒单/保证金/涨跌停按普通规则有限重试；超限缩量并记 `ROLL_REDUCED_BY_POSITION_LIMIT`；不无限市价追单 |
| 6 开新成交 | 部分成交继续补；累计不超过计划/上限；写 `open_filled`；超限缩量部分不再补 | 行情不可用 → 延后；成交后立即进入保护重建；不追价 |
| 7 保护重建 | 按价差在新合约创建 `ARMED`：`新触发价=新仓成交均价+(旧触发价−旧仓开仓基准价)`；tick 对齐；OCO 整组事务；`created_by=roll`、`roll_plan_id` | 任一失败：新仓裸仓 → P0 `ROLL_PROTECTIVE_REBUILD_FAILED`；暂停该实例新开仓；重试/人工 |
| 8 ownership 迁移 | 策略组：`contract=new`、`remaining_qty=策略组实际开新成交量`、清 `rolling_plan_id`、`closed_for_roll_qty=0`；缩量差额记 `reduced_qty`；手工/系统外组：不建 ownership | 唯一索引冲突 → 不篡改，P1 `ROLL_OWNERSHIP_CONFLICT` + `MANUAL_REQUIRED` |
| 9 完成 | 写 `COMPLETED`、审计、释放策略门控；报告/计划记录 `roll_cost` | — |

关键顺序：**等执行 bar → 撤保护 → 平旧 → 开新 → 建保护 → ownership 迁移 → 完成**。禁止"先开新后平旧"（净敞口翻倍），禁止 16:30 收盘后立即下单。

---

## 8. 保护单迁移规则

- 匹配：`account_id + contract=old + status IN (ARMED, TRIGGERED, EXECUTING)`，且 `instance_id` 与归属一致（策略仓对应实例；手工仓 `instance_id IS NULL`）。外部终端保护单系统不可见，无法匹配；写 P1 `ROLL_EXTERNAL_PROTECTIVE_UNKNOWN`，只告警/人工，不得声称已迁移。
- 存在 `TRIGGERED/EXECUTING`：说明保护单正在平仓，**本轮不移仓**；等其终态后下一轮重新评估（写 `roll.deferred`）。
- 数量：`migrate_qty = min(protective.quantity, 归属可移数量)`；若 `protective.quantity > 归属数量` → `MANUAL_REQUIRED`（混仓无法安全拆分）。
- 触发价：**价差迁移**，不是绝对值。旧仓开仓基准价优先取 `broker_positions` 柜台均价，其次本地成交加权均价；新仓开仓价取新仓成交均价；公式：
  `新触发价 = 新仓成交均价 + (旧触发价 − 旧仓开仓基准价)`。
  多头例：旧开仓 3000、旧止损 2900（价差 −100），新开仓 3100 → 新止损 3000。
  空头例：旧开仓 3000、旧止损 3100（价差 +100），新开仓 3100 → 新止损 3200；止盈同理，价差符号保持。
- 旧仓开仓基准价缺失 → `COST_UNKNOWN`，不迁移并转人工；新仓成交均价未出前不得提前重建保护单。
- 新触发价必须 tick 对齐且在交易所允许价格范围；价差导致止损/止盈穿越新均价等不合法 → 不迁移，恢复旧单并 `MANUAL_REQUIRED`；不做任意放宽/收紧。
- OCO：同一 `oco_group` 的 ARMED 兄弟单整组迁移；新组 id 由 `plan_id` 派生；任一腿失败则整组不提交，恢复旧组。
- 新单字段：保留 `kind/trigger_price/trigger_when/quantity/position_direction/instance_id`；`created_by="roll"`；`parent_order_id` 置空（旧合约订单不可复用）；写 `roll_plan_id` 与 `roll_source_protective_id`。
- 旧单在平旧时撤为 `CANCELLED` 历史行，不删除；旧仓平掉后旧单不再有效；前端显示"已迁移至 <new_contract>"。

---

## 9. ownership 迁移规则（含部分成交）

- 开始执行前：`ownership.rolling_plan_id = plan_id`；`closed_for_roll_qty = 0`。
- 平旧成交：**不递减** `remaining_qty`，只累加 `closed_for_roll_qty`（INV-ROLL-11）。这样 `remaining_qty` 始终代表"本计划应搬迁的总量"，不会因 CLOSE 变 0 触发既有 FLAT 释放逻辑。
- 开新成交：`contract = new_contract`，`remaining_qty = 策略组实际开新成交量`，`closed_for_roll_qty = 0`，`rolling_plan_id = NULL`；写 `audit_log(roll.ownership_migrated)`。
- 超策略上限缩量：旧仓全部平掉；新仓 `open_filled <= 策略上限余额`；差额写 `reduced_qty` 与 `ROLL_REDUCED_BY_POSITION_LIMIT`；`remaining_qty=策略组实际开新成交量`；不保留旧仓、不自动补开；缩量在策略/非策略组间的分配顺序由实现裁决。
- 计划失败/人工中止：
  - 旧腿有剩余（`closed_for_roll_qty < planned`）→ `contract=old`、`remaining_qty=planned−closed_for_roll_qty`、清 rolling；
  - 旧腿已全平且新腿未开 → 释放 ownership（`release_reason=ROLL_FLAT`）；
  - 旧腿已全平、新腿因异常部分开 → `contract=new`、`remaining_qty=open_filled`；未开部分写 `MANUAL_REQUIRED`（不再自动补，避免与人工决策冲突）。
- 手工仓 / 系统外仓：全程不写 ownership；计划完成后仍为手工/系统外仓；系统外仓腿记录 `cost_basis_source=BROKER_AVG`。
- 策略门控：`rolling_plan_id` 非空期间，该实例对该 symbol 的 OPEN/CLOSE 意图返回 `ROLL_IN_PROGRESS`（不落单）；实例状态展示 `ROLLING`（派生，不新增 `strategy_instances.status` 枚举，避免扩散）。

---

## 10. 幂等与重启恢复

- 事件唯一：`(symbol, old_contract, new_contract, event_ts)` 派生幂等键；同一 validated 事件重复维护不重复建计划。
- 计划唯一：部分唯一索引 + 检查前先查非终态计划；重复请求返回同一 `plan_id`（API 200 + `reused=true`）。
- 腿唯一：`unique(plan_id, leg_group, leg_type, contract, seq)`；重复执行"确保腿存在"。
- 订单：`idempotency_key = roll:{plan_id}:{leg_group}:{leg_type}:{seq}`；`signal_id` 同键并截断 ≤32；重复发布被 trade_gateway 幂等丢弃。
- 成交：沿用 `trades(account_id, trade_id)` 幂等；腿累计按订单成交回报聚合，重复回报不重复累加。
- 审计：同一状态转换写固定 `action + plan_id + to_status`；重复写用 `detail.dedup_key` 或查询后跳过（最多一次）。
- 重启：gateway 启动完成 resync 后扫描非终态计划：
  - `WAITING_EXEC_BAR` → 重新计算目标 bar；已错过则顺延到下一可交易 bar，不补历史 bar 成交；
  - 无成交记录 → 按当前状态重试；
  - 有成交但订单状态不明 → 等对账收敛；超时 `MANUAL_REQUIRED`；
  - 保护单重建中 → 先查该合约活动保护单，存在则视为已重建，避免重复建。
- 禁止：重启后重新生成新 `plan_id`（会重复下单）；禁止在重启时用市价追单。

---

## 11. 失败回退、重试与人工

| 失败 | 重试策略 | 终态 |
|---|---|---|
| 平旧拒单（资金/持仓不足） | 复用普通平仓风险处理：退避重试；先重新查柜台持仓 | 有限重试后 `MANUAL_REQUIRED`/停止实例，恢复旧保护单 |
| 平旧部分成交 | 撤剩余 → 按实际剩余重报；有限轮 | 仍未清 → `MANUAL_REQUIRED`，按剩余重建旧保护单 |
| 开新拒单（对账/保证金/涨跌停） | 复用普通开仓风险处理：对账类延后至 reconciled；保证金/涨跌停按普通规则；有限重试 | 超时 `MANUAL_REQUIRED`/停止实例（旧仓已平、新仓未开，净敞口下降）；不无限市价追单 |
| 开新部分成交 | 补剩余，有限轮；不追价 | 剩余转人工；已成交部分建保护单 |
| 开新超策略上限 | 缩量到上限，不重试补开 | 记录 `ROLL_REDUCED_BY_POSITION_LIMIT`；旧仓已全平，不转人工（归属无法拆分除外） |
| 系统外仓均价缺失 | 不迁移该部分 | `COST_UNKNOWN` + P1；已知均价部分可继续，计划记录 `cost_unknown_qty` |
| 外部终端保护单不可见 | 不迁移 | P1 `ROLL_EXTERNAL_PROTECTIVE_UNKNOWN`，人工确认；不阻断已知可迁移部分 |
| 保护重建失败 | 重试有限次（5s 起，上限 60s） | P0 裸仓 + `MANUAL_REQUIRED`；暂停实例新开仓 |
| 目标执行 bar 未到/错过 | 顺延到下一可交易 bar；不补历史 bar | 超时 P1 `ROLL_EXEC_BAR_MISSED`；不降级用 TQ/旧 tick |
| 行情不可用 | 不改状态，周期延后；超 300s 写 P1 | 恢复后继续；不降级用 TQ |
| 对账持续失败 | 平旧可 reduce-only；开新等待；超 300s P1 | `MANUAL_REQUIRED`（不猜测） |
| 账号 disabled/删除 | 立即 `CANCELLED`（未提交平旧）或 `MANUAL_REQUIRED`（已成交） | 硬关闭会话 + P1 |
| 账号 retained | 不自动移仓 | P1 `ROLL_RETAINED_SKIPPED` |

人工入口：`retry`（仅 `MANUAL_REQUIRED`/`RETRY_WAIT`）、`manual-resolve`（确认已线下处理，写原因）、`cancel`（仅未提交平旧）。人工操作不得修改成交/成交价。

---

## 12. 风险事件与审计

`audit_log` actions：`roll.detected`、`roll.precheck_blocked`、`roll.protective_migrated`、`roll.close_submitted`、`roll.close_filled`、`roll.open_submitted`、`roll.open_filled`、`roll.protective_rebuilt`、`roll.ownership_migrated`、`roll.completed`、`roll.retry`、`roll.manual_required`、`roll.cancelled`、`roll.manual_resolve`。

`risk_events`：

| rule | 级别 | 触发 |
|---|---|---|
| `ROLL_PARTIAL_STUCK` | P1 | 部分成交超过重试上限 |
| `ROLL_PROTECTIVE_REBUILD_FAILED` | P0 | 新仓无保护单 |
| `ROLL_OWNERSHIP_CONFLICT` | P1 | 活动 ownership 冲突/无法迁移 |
| `ROLL_QUOTE_UNAVAILABLE` | P1 | 执行行情不可用持续 |
| `ROLL_NET_EXPOSURE_DOUBLE` | P0 | 检测到新旧合约同向净敞口同时超阈值 |
| `ROLL_COST_UNKNOWN` | P1 | 系统外仓/旧仓均价缺失，不自动迁移 |
| `ROLL_EXTERNAL_PROTECTIVE_UNKNOWN` | P1 | 外部终端保护单不可见，未迁移 |
| `ROLL_REDUCED_BY_POSITION_LIMIT` | P2 | 超策略单品种上限，新仓缩量 |
| `ROLL_VALIDATED_UNAVAILABLE` | P1 | 16:30 validated 事件缺失/校验失败，不判定 |
| `ROLL_EXEC_BAR_MISSED` | P1 | 目标执行 bar 未到/错过，顺延 |
| `ROLL_MANUAL_REQUIRED` | P1 | 任何转人工 |
| `ROLL_RETAINED_SKIPPED` | P1 | retained 账号有仓未移 |
| `ROLL_OVERFILL` | P0 | 腿成交超过计划 |
| `ROLL_OUTSIDE_WINDOW` | P2 | 窗口外检测到切换，延后 |

所有事件带 `account_id`、`plan_id`、`symbol`、`old/new_contract`。

---

## 13. 与回测同源

- domain `RollPolicy.decide(snapshot) -> RollDecision`：
  - 输入：`symbol`、`old_contract`、`new_contract`、`event_ts`、`decision_ts`、`net_qty`、`strategy_qty`、`manual_qty`、`external_qty`、`cost_basis`、`direction`、`today_qty/yesterday_qty`、`protectives[]`、`strategy_position_limit`、`trade_date`；
  - 输出：移仓数量/方向、目标执行 bar、平旧桶计划、开新计划（含超限缩量）、保护单价差迁移计划、阻断原因。
- 两个 adapter 实现 `RollPort`：
  - `BacktestRollAdapter`：从 bar 序列/内存持仓/内存 ownership/IR 保护单构造快照；事件日 16:30 为决策点，事件后第一个可交易 bar 的 `open` 成交 + `CostProfile` 滑点（默认 0）；无拒单，只有数据缺口/停牌。
  - `LiveRollAdapter`：从 `roll_events_validated`/柜台快照/DB ownership/`protective_orders`/`QuoteSnapshotReader` 构造；16:30 只建计划，目标 bar 执行，走 `trade.order` 唯一出口；成交可晚于 bar，不追价。
- 经典回测：`_rollover` 改为读取事件并调用 `RollPolicy`（不再直接写死 reverse/OPEN）；执行映射到事件后第一个可交易 bar 的 `open`，不在 16:30 后立即成交。
- IR 回测：`roll_mode` 从 `none` 改为 `auto`；在 `IrRuntime` 事件循环中注入换月事件，迁移 `IrOwnership.contract` 与保护单（价差迁移）；`roll_events` 写入报告。
- 回测报告：`config.roll_events[]` 字段与实盘 `roll_plans` 同构（`symbol/old_contract/new_contract/qty/direction/event_ts/decision_ts/exec_bar_ts/source/close_price/open_price/cost/reduced_qty/cost_basis_source`）；`config.roll_cost` 单列。
- 一致性边界：回测与实盘共用触发/顺序/成本口径；实盘有 maintenance 时序、执行窗口与成交延迟，允许成交晚于目标 bar。报告/计划都记录 `trigger_source`、`event_ts`、`exec_bar_ts`，不宣称逐秒一致。

---

## 14. 影响面（文件/接口/表，按改动顺序）

### 14.1 后端

> 实施状态列按 2026-11-21 代码事实标注；"完成"指该文件已按本范围改动并经 R1/MIG/门禁，不等于该批 T3 验收。

| 顺序 | 文件 | 改动 | 实施状态 |
|---|---|---|---|
| 1 | `trading/domain/roll_policy.py`（新增） | `RollDecision`/`RollPolicy` 纯函数，回测/实盘共用；含事件时点/执行 bar/超限缩量/价差保护单判定 | 完成（`46e2bdf`） |
| 2 | `trading/application/roll_service.py`（新增） | 计划创建/`WAITING_EXEC_BAR` 状态机/幂等/重试/人工入口 | 完成 |
| 3 | `trading/application/roll_detector.py`（新增） | 读 16:30 `roll_events_validated` + 轻量主力校验 + active 账号持仓/均价评估；不再以 30s 采样作为执行触发 | 完成 |
| 4 | `trading/application/roll_executor.py`（新增） | 目标 bar open 执行、平旧/开新/价差保护单迁移/ownership 迁移/超限缩量；调 `ExecutionService`/`ProtectiveOrderService` | 完成 |
| 5 | `processes/trade_gateway.py` | 维护后触发 `_roll_detector`（或消费维护信号）与重启恢复；策略门控 `ROLL_IN_PROGRESS`；retained 跳过；不无限市价追单 | 完成；已知 P2：换月报单门控与普通订单路径两份顺序代码（见 §15.1） |
| 6 | `processes/maintenance.py` | 16:30 维护完成 `roll_events_validated` 后发出换月判定信号/状态；失败不判定 | 完成（`run_detection` 每日 16:30） |
| 7 | `trading/application/broker_position_snapshot.py` | 补齐柜台持仓均价映射（`OpenPrice`/`PositionPrice` 口径，今昨加权）；系统外仓识别依赖 | 完成（`OpenPrice` 优先、`PositionPrice` 兜底） |
| 8 | `trading/application/strategy_live_store.py` / `strategy_live_runtime.py` | `rolling_plan_id` 期间拒绝 OPEN/CLOSE 意图；状态展示 | 完成（`ROLL_IN_PROGRESS` 门控；`8a1c39a` CLOSE 按 ownership 合约报单） |
| 9 | `trading/application/strategy_live_recovery.py` | 重启时 ownership `contract` 迁移的审计与冲突处理 | **未按本项单独改动**（重启恢复在 `roll_service`/`roll_executor` 内重建） |
| 10 | `trading/application/protective_order_service.py` | 内部迁移路径（`created_by=roll`、`allow_strategy_managed=True` 的受控入口、OCO 整组事务、价差迁移） | 完成 |
| 11 | `trading/infrastructure/backtest/engine.py` | `_rollover` 改走 `RollPolicy` + `CostModel`；事件后第一个可交易 bar open；报告单列 `roll_cost` | 完成：`RollPolicy`/执行 bar + `CostModel` 接入，换月事件 `cost` 按成本页口径计算（成本 A2 已收口） |
| 12 | `trading/application/strategy_ir_backtest.py` / `strategy_ir_runtime.py` | IR 换月、ownership/保护单迁移、成本接入 | 完成：换月/ownership/保护单迁移 + 成本接入（`cost_report(roll_cost=…)`） |
| 13 | `trading/application/runner.py` | 经典回测报告 `roll_events/roll_cost` 映射 | 完成（`roll_events` 与 `roll_cost` 已映射） |
| 14 | `trading/router/rolls.py`（新增） | 计划列表/详情/手动触发/重试/人工解决/取消；返回目标 bar/缩量/COST_UNKNOWN | 完成（prefix `/api/rolls`；列表未分页，见 §15.1） |
| 15 | `trading/infrastructure/persistence/models.py` | `roll_plans`/`roll_legs`；`protective_orders.roll_plan_id/roll_source_protective_id`；`strategy_position_ownership.rolling_plan_id/closed_for_roll_qty` | 完成（迁移 `c7d8e9f0a1b2`） |
| 16 | `common/settings.py` | 维护时刻/执行 bar 偏移、重试上限、裸仓告警阈值、执行窗口参数、策略上限来源（均有默认） | **未按本项改 settings**：常量内置于 `trade_gateway`/`roll_executor`（P2：可配置项未外置） |

### 14.2 数据表/迁移

- 新表：`roll_plans`（含 `event_ts/decision_ts/exec_bar_ts/external_qty/cost_unknown_qty/reduced_qty`）、`roll_legs`（含 `cost_basis_source/cost_basis_price`），带 owner/account 索引与部分唯一索引。**已实现**（迁移 `c7d8e9f0a1b2`，SIM 已执行）。
- 改表：`protective_orders` 两列；`strategy_position_ownership` 两列。**已实现**。
- 一个 alembic revision，接当前 head `b3c4d5e6f7a8`（实现时以 `alembic heads` 为准）；无数据回填；`downgrade` 删列/表。
- 回滚风险：旧代码不识别 `rolling_plan_id`，回滚前必须把所有非终态计划收敛为 `MANUAL_REQUIRED`/`CANCELLED`（运维清单）。

### 14.3 接口

> 实施状态：已实现（`46e2bdf`），实际 prefix `/api/rolls`；`GET` 另支持 `owner_id`/`aggregate` 且**未分页**，`POST` 非 `dry_run` 只建计划不下单。详见 §15.1。

| 方法/路径 | 用途 | 权限 |
|---|---|---|
| `GET /api/rolls?account_id=&status=` | 计划列表（默认本人 active+retained 账号） | owner；admin 显式 owner 只读 |
| `GET /api/rolls/{plan_id}` | 详情（腿/事件/成本/失败原因） | 同上 |
| `POST /api/rolls` | 手工创建/触发计划（body：`account_id, symbol, old_contract, new_contract, dry_run`），用于 SIM 验收/运维；`dry_run` 只返回预检结果 | owner（自有账号）或 admin |
| `POST /api/rolls/{plan_id}/retry` | 重试 | owner/admin |
| `POST /api/rolls/{plan_id}/manual-resolve` | 人工确认已处理（需原因） | owner/admin |
| `POST /api/rolls/{plan_id}/cancel` | 取消未提交平旧的计划 | owner/admin |

错误码：`ROLL_PLAN_EXISTS`（200 复用，不报错）、`ROLL_PRECHECK_BLOCKED`（409 + 原因）、`ROLL_NOT_FOUND`（404）、`ROLL_STATE_INVALID`（409）、`ROLL_FORBIDDEN`（403）。

### 14.4 前端

> 实施状态（2026-11-21 更新）：**RC-H 完成**（`258154f` 基础：`/rolls` 页面、`api/rolls.ts`、路由、E2E `rolls.spec.ts` 5 passed；联动标记工作区未提交）。
> 联动路径：共用 `components/RollPlanTag.vue` + `lib/roll_marks.ts`（`rollsPath(planId)` → `/rolls?plan_id=`）+ `stores/activeRolls.ts`；
> 落点 `ProtectiveOrdersView.vue`（迁移中/已迁移/外部不可见）、`StrategyDetailView.vue`（`ROLLING` 与计划标签）、`HomeView.vue`（持仓/总览"待移仓/移仓中"、retained"不自动移仓"）、`BacktestView.vue`（换月事件"成本"列 `backtest-roll-cost`）；`RollsView.vue` 首次消费 `plan_id` 深链开抽屉（刷新不重开）。

- 新增 `/rolls` 页面（`RollsView.vue`）：计划列表（账号/品种/旧→新/状态/数量/进度/检测时间/目标执行 bar）、详情抽屉（腿状态、成交、成本、保护单价差迁移、系统外仓/均价缺失、缩量、风险事件）、操作（重试/人工解决/取消）与 `dry_run` 预检结果。
- 保护单页：显示"换月迁移中/已迁移至 X/外部保护单不可见"标记；链接到 roll 详情。
- 策略详情：实例面板显示 `ROLLING` 与最近移仓计划；`ROLL_IN_PROGRESS` 拒绝原因中文。
- 持仓/总览：旧合约持仓标记"待移仓/移仓中"；retained 账号显示"不自动移仓"提示。
- 回测详情：换月事件表增加 `成本` 列与 `roll_cost` 汇总（与成本页联动）。
- 路由与 `App.vue TITLES` 同步；`npx vue-tsc -b`；E2E 隔离 lane `rolls.spec.ts`。

---

## 15. 批次矩阵（每批可独立验收、独立开会话执行）

批次与 `trading-cost-model-design.md` 的 Wave RC-A～E 共用编号空间；本页为 F～I。

每批硬约束流程：**实现前 1 页设计 → 只改本批 → 受影响测试 + R1a/R1b（受影响）+ MIG（涉及迁移时）→ reviewer 只审本批 diff → 最多 2 轮修复**；R0 只在批次收口跑一次。

| 批次 | 范围 | 依赖 | 退出条件 | 实施状态（2026-11-21） |
|---|---|---|---|---|
| **Wave RC-F** 移仓领域与回测同源 | `RollPolicy`/`RollDecision`（16:30 事件、执行 bar、系统外仓/均价、价差保护单、超限缩量）、`roll_plans/roll_legs` 表与迁移、经典回测改造、IR 回测换月、报告字段；全部离线单测 | RC-A；RC-B（表/迁移规范） | 单测全绿；`mig` 通过；经典/IR 回测换月事件/执行 bar/成本一致；无实盘写路径 | **完成**（`46e2bdf`；换月成本已随成本 A2 接入，`roll_cost` 有值，不再 `NOT_APPLICABLE`） |
| **Wave RC-G** 实盘 SIM 执行 | `roll_detector`、`roll_executor`、maintenance 16:30 后判定、trade_gateway 执行/重启恢复、broker 均价映射、系统外仓纳入、价差保护单、超限缩量、有限重试/人工；SIM 账号 | F | 单测 + 定向回归；SIM 手工触发 `dry_run`/真实成交通过；系统外仓有均价可移、无均价 `COST_UNKNOWN`；保护单/OCO 价差迁移；超限缩量；失败回退/人工 | **完成（含 G3）**：检测/执行/价差保护单/系统外仓/超限缩量已实现；SIM `dry_run` 409 无副作用。**账号隔离 T3 验收 BLOCKED；真实成交 T3 未做**（归 I） |
| **Wave RC-H** 前端与人工介入 | `/rolls` 页面、保护单/策略/持仓标记（系统外仓/COST_UNKNOWN/缩量/目标 bar）、E2E（隔离 lane） | G；RC-C（前端规范） | `vue-tsc`；`rolls.spec.ts`；既有保护单/策略 E2E 回归 | **完成（工作区未提交）**：`/rolls` 页面/详情/重试/人工解决/取消 + `vue-tsc` + `rolls.spec.ts` 5 passed；保护单/策略/持仓/回测成本列联动与 `/rolls?plan_id=` 深链已补（路径见 §14.4）；既有页面 E2E 回归本轮未单独出具证据 |
| **Wave RC-I** T3 真实 CTP 验收 | 真实主力切换或受控手工触发；系统外仓（有均价/无均价）、16:30→下一时段执行、价差保护单、超限缩量、部分成交/拒单/断线/retained/窗口外；成本核对 | G、H；RC-D（实盘成本同源） | 验收矩阵 T3 项 PASS 或外部条件 BLOCKED 有证据；清场（orders=0/测试仓=0） | **未开始**：待交易时段；W-RC-R20～R28 全部未执行 |

依赖说明：F 可与成本 B/C 并行；G 必须等 F 的状态机与表冻结；H 只依赖 G 的 API；I 依赖实盘成本 D（代码已就绪，E 校准未做）与前端 H（已完成）。注：G3 指 RC-G 内"保护单价差/系统外仓/超限缩量"子批，不再单列批次。

### 15.1 实施偏差与已知风险（2026-11-21 回写）

实现偏差（只记事实，不改设计口径）：

1. **实际路由**：`trading/router/rolls.py`，prefix `/api/rolls`（与 §14.3 一致）；`GET` 额外支持 `owner_id`/`aggregate`，**无 `limit/offset` 分页**，计划多时返回全量。`POST` 非 `dry_run` 只创建/复用计划（`WAITING_EXEC_BAR`），不直接下单；SIM `dry_run` 因旧合约无仓返回 409 `OLD_CONTRACT_NO_POSITION`，无 `roll_plans/orders/positions` 副作用。
2. **执行顺序**：`roll_executor.run_once` 由 gateway 30s `_roll_loop` 推进，顺序为 撤旧保护 → 平旧 → 开新 → 重建保护 → ownership 迁移 → 完成，与 §7 一致；不新增独立执行进程。
3. **系统外仓**：`roll_detector` 以 `broker_positions` 合约/方向/数量/均价识别，`external_qty = 非策略仓 − 本地手工仓`；有柜台均价纳入且 `cost_basis_source=BROKER_AVG`，均价缺失 `COST_UNKNOWN` 不迁移。
4. **保护单价差**：`protective_order_service` 按 §8 价差公式重建；新触发价交易所范围校验在 gateway `_roll_price_validator`，无报价返回延后（不误判非法）。
5. **T3 未验**：真实成交、16:30→下一时段执行、部分成交/拒单/断线、retained、超限缩量等只有离线/SIM dry-run 证据；**账号隔离 T3 因缺第二真实账号/环境记 BLOCKED**（离线单测已过，不等于 T3）；不得据此升需求 DONE。

已知 P2 风险（不阻塞本批，记录备查）：

1. **价格带 ±20% 兜底**：`ROLL_PRICE_LIMIT_BAND=0.2`，无涨跌停字段时以昨结 ±20% 校验新保护价，非交易所真实涨跌停；极端行情可能误放行/误拒，T3 需观察。
2. **两份顺序代码**：`trade_gateway._execute_roll_order` 复制了普通订单路径的权限→行情→R-10→幂等占位顺序；后续改普通路径若漏改换月路径会造成门控不一致。
3. **列表未分页**：`GET /api/rolls` 返回账号范围内全部计划，计划累积后响应增长；前端一次性渲染。
4. **配置未外置**：§14.1 第 16 项的维护时刻/重试上限/执行窗口等仍为模块常量，未进 `common/settings.py`。
5. **~~回测成本缺口~~（已收口）**：成本 A2 已接入，经典/IR 换月 `cost`/`roll_cost` 有值；仍以未出 T3 验收报告为准，不宣称实盘同源已校准。
6. **H 联动的入口依赖 `GET /api/rolls` 全量未分页**（见第 3 条）：多账号多计划时多个页面共用同一 store，需在计划累积前补分页，否则首屏查询放大。

---

## 16. 验收标准（编号 W-RC-Rxx，供 test 消费）

> 编号与判定保持不变。实施状态（2026-11-21）：R01～R19 的对应测试已随 `46e2bdf`/`258154f`/H 联动（工作区）入库，最新门禁 R1 2678 passed、MIG 71 passed、`vue-tsc`、`rolls.spec.ts` 5 passed 通过（未逐条出具验收报告，不据此判 PASS）；**R20～R28（§16.3 T3）全部未执行**，账号隔离 T3（R12 真实侧）BLOCKED，维持未完成状态。

### 16.1 离线（单测/回测）

| 编号 | 场景 | 命令/操作 | 判定与证据 |
|---|---|---|---|
| W-RC-R01 | 16:30 事件判定 | `bash scripts/agent/test.sh pytest tests/application/test_roll_detector.py -x` | 只读 `roll_events_validated`；校验失败/未 verified 不生成；成功只建计划不下单；旧合约无仓不生成；`9999` 拒绝 |
| W-RC-R02 | 归属识别（含系统外仓） | `... pytest tests/application/test_roll_service.py -x` | 策略仓/手工仓/系统外仓有均价/无均价/混合/数据不一致结果正确；有均价按 `BROKER_AVG` 纳入；无均价 `COST_UNKNOWN` |
| W-RC-R03 | 计划唯一与幂等 | 同上 | 重复事件/重复 API 复用同一 plan；并发只有一个成功 |
| W-RC-R04 | 状态机 happy path | 同上 | DETECTED→WAITING_EXEC_BAR→…→COMPLETED；每步审计一次 |
| W-RC-R05 | 先平旧后开新 + 执行 bar | 同上 | 旧腿未 FILLED 时无开新订单；无 16:30 后立即下单；目标 bar open 记录；净敞口不翻倍 |
| W-RC-R06 | 部分成交补单/不超量 | 同上 | 累计=计划/上限；超量 P0 停止 |
| W-RC-R07 | 保护单价差迁移/OCO | `... pytest tests/application/test_roll_protective.py -x` | 多头 3000/2900→3100/3000、空头 3000/3100→3100/3200；旧单 CANCELLED、新单 ARMED；OCO 整组；失败回滚 |
| W-RC-R08 | 保护价不合法/无均价转人工 | 同上 | tick 未对齐/越过均价边界/旧仓基准价缺失 → 不迁移 + 恢复旧单 |
| W-RC-R09 | ownership 迁移与缩量 | `... pytest tests/application/test_roll_ownership.py -x` | CLOSE 不递减 remaining；OPEN 后 contract=new；活动唯一索引不冲突；手工/系统外仓不建 ownership；超限 `remaining_qty=open_filled` |
| W-RC-R10 | 移仓期间策略门控 | 同上 | OPEN/CLOSE 意图被 `ROLL_IN_PROGRESS` 拒绝；完成后恢复 |
| W-RC-R11 | 失败回退/重试/人工 | `... pytest tests/processes/test_trade_gateway_roll.py -x` | 拒单/部分/超时按普通开平仓风险处理；有限重试后人工/停实例；不无限市价追单 |
| W-RC-R12 | 账号隔离/retained/窗口 | 同上 | retained 不自动移仓 + P1；A 计划不动 B；窗口外延后 |
| W-RC-R13 | 重启恢复 | 同上 | `WAITING_EXEC_BAR` 重算目标 bar；不重复下单；不明状态转人工；不补历史 bar |
| W-RC-R14 | 回测经典/IR 换月同源 | `... pytest tests/application/test_strategy_ir_roll.py tests/infrastructure/test_backtest_roll.py -x` | 两引擎事件/执行 bar/数量/方向一致；IR 保护单按价差迁移；报告 `roll_cost` 与成交勾稽 |
| W-RC-R15 | 成本单列 | `... pytest tests/application/test_backtest_roll_cost.py -x` | 换月平旧/开新手续费、滑点计入 `roll_cost`，不重复计入普通统计 |

### 16.2 迁移/API/前端

| 编号 | 场景 | 命令/操作 | 判定 |
|---|---|---|---|
| W-RC-R16 | 迁移可升可降 | `bash scripts/agent/test.sh mig` | 建表/加列/索引；降级干净 |
| W-RC-R17 | API 权限/契约 | `... pytest tests/application/test_roll_api.py -x` | 列表按 owner/account；admin 只读；非法状态 409；`dry_run` 无副作用 |
| W-RC-R18 | 前端移仓页/E2E | `bash scripts/agent/test.sh e2e tests/e2e/rolls.spec.ts` | 列表/详情/重试/人工解决可见；无控制台错误；截图 |
| W-RC-R19 | 既有页面标记回归 | `bash scripts/agent/test.sh e2e tests/e2e/protective_orders.spec.ts tests/e2e/strategies.spec.ts` | 保护单/策略页无回归 |

### 16.3 真实链路（T3，窗口内执行；外部不可得记 BLOCKED）

| 编号 | 场景 | 操作路径 | 判定/证据 |
|---|---|---|---|
| W-RC-R20 | SIM 受控移仓（含系统外仓） | `POST /api/rolls`（`dry_run=true` → `dry_run=false`，SIM 账号、rb；含一笔系统外仓有均值） | 预检 OK；平旧/开新成交；系统外仓按柜台均价纳入；保护单价差迁移；`roll_plans COMPLETED`；证据落 `backend/data/acceptance/<日期>/roll-sim/` |
| W-RC-R21 | 真实主力自然切换 | 等待/记录真实主力切换 + 16:30 validated | 维护后自动检测并生成计划；下一可交易 bar 执行；或窗口不配合记 BLOCKED；不得伪造切换 |
| W-RC-R22 | 部分成交/拒单/断线 | 注入或真实断线；观察状态 | 按普通开/平仓风险处理转态；不重复下单；有限重试后人工/停实例；保护单恢复/重建；P0/P1 事件有记录 |
| W-RC-R23 | retained 账号 | 切走 active 后触发旧账号换月 | 不自动移仓；P1；页面提示 |
| W-RC-R24 | 成本与结算核对 | 移仓日结算单导入 | `roll_cost` 与结算单手续费差异 <5% 或说明原因；保证金占用与 `CurrMargin` 偏差告警符合预期 |
| W-RC-R25 | 清场 | 验收后 SQL/柜台查询 | `orders` 活动委托=0、测试仓=0、测试账号/计划清理（或记录保留原因） |
| W-RC-R26 | 超限缩量 | 构造策略上限小于移仓量；执行移仓 | 旧仓全平；新仓=上限；`ROLL_REDUCED_BY_POSITION_LIMIT`；旧合约 0 仓 |
| W-RC-R27 | 系统外仓无均价/外部保护单 | 构造柜台有仓无均价；外部终端挂保护单 | 无均价部分 `COST_UNKNOWN` + 不迁移；外部保护单 `ROLL_EXTERNAL_PROTECTIVE_UNKNOWN`；不阻断已知部分 |
| W-RC-R28 | 16:30 不立即下单 | 维护后观察 16:30–下一时段 | 16:30 只生成计划；首笔委托在目标执行 bar 附近；无收盘后立即下单 |

---

## 17. 非目标

- 不做跨账号/跨品种/组合级移仓、锁仓互认、价差套利移仓。
- 不做交割月强制平仓/移仓（只跟随 validated 换月事件）；不做非主力合约的自动迁移。
- 系统外仓：有柜台均价按账号持仓纳入自动移仓；只有均价缺失才 `COST_UNKNOWN` 不迁移。外部终端保护单不可见，不迁移，只告警/人工。
- 不做 retained 账号的自动移仓（受 INV-MA-2 约束）。
- 保护单按价差迁移，不做任意放宽/收紧；价差无法表达/不合法转人工。
- 不在 16:30 收盘后立即下单；执行在事件后第一个可交易 bar 的 open，实盘成交可晚于 bar 但不追价。
- 超策略上限时只缩新仓、旧仓全平，不把剩余留在旧合约、不超限补开。
- 不做盘口深度/逐笔排队/成交概率模型（滑点仍是价格假设）。
- 不改 R-10 阈值、保护单状态机既有状态（不新增 `SUSPENDED`）、不改 F-80 行情分源、不改 LIVE 启用决策。
- 本页只定义移仓范围内的系统外仓处理；策略实例启动/恢复是否接管系统外仓，沿用既有规则，不在本页变更。
- 不做移仓的税务/交割/仓单处理。

---

## 18. 与既有决策的关系 / 已确认口径

用户 2026-11-20 已确认（覆盖原 Q-R1/Q-R3/Q-R4/Q-R7/Q-R8）：

| 原问题 | 确认口径 |
|---|---|
| Q-R1 | 同账号同品种主力切换自动移仓，覆盖 `live-multi-account-execution-design.md §15` 的"不做自动移仓"非目标；不涉及跨账号/组合 |
| Q-R3 | 移仓 OPEN 不再一律豁免 R-10：移仓整体受策略单品种上限，超限时旧仓全平、新仓缩到上限并记录；平台手工仓/系统外仓统一按账号持仓处理 |
| Q-R4 | 保护单按价差迁移（非绝对值）；旧仓平掉时撤旧单、新仓成交后重建；不合法转人工 |
| Q-R7 | 复用普通开/平仓风险处理，有限重试后转人工/停止实例；不无限市价追单 |
| Q-R8 | 手工仓/系统外仓不创建 ownership；系统外仓有柜台均价即纳入，缺均价 `COST_UNKNOWN` |

仍需实现前确认/由实现角色裁决：

| 编号 | 问题 | 建议 | 影响 |
|---|---|---|---|
| Q-R2 | retained 账号旧仓不自动移仓，是否允许"只平旧不开新"的自动降风险 | 默认只告警不动作；如需自动平旧，另立需求（涉及未授权减仓） | 风险/交互 |
| Q-R5 | 移仓执行价：MARKET vs 对价 LIMIT | 默认 MARKET，但以目标 bar open 为基准并受执行滑点上限保护；可配置 LIMIT；不追价 | 成交质量 |
| Q-R6 | 16:30 maintenance 后的执行 bar 计算/采样参数 | 以 validated 事件 + 交易日历 + 品种 session + 账号 `ctp_session_profile` 为准；采样只用于校验 | 误触发 |
| Q-R9 | 柜台持仓均价取 `OpenPrice` 还是 `PositionPrice`、今昨多行如何加权 | 建议按柜台持仓均价口径、今昨按数量加权，单一函数出口；实现细节由 backend 裁决 | 系统外仓/价差 |

与现有决策的关系：本设计**不改变** active/retained、柜台快照权威、F-80 分源、单一交易出口、账号隔离；仅新增"主力切换时的自动移仓"能力。Q-R1 已由用户确认覆盖既有非目标；本页不改变策略实例启动/恢复是否接管系统外仓的既有规则。

---

## 19. 风险

1. **净敞口翻倍**：任何"先开新"或重复开新都会放大风险；用状态机 + 唯一索引 + 净敞口 P0 兜底。
2. **保护单裸仓窗口**：开新成交到保护重建之间的秒级窗口；价差迁移也需要新仓成交均价，窗口仍存在；用 P0 告警 + 实例暂停开仓 + 快速重试兜底，无法完全消除。
3. **ownership 语义复杂**：`remaining_qty` 在移仓期间不再等于"当前持仓"，所有读取方（策略面板、恢复、R-10、对账）必须识别 `rolling_plan_id`；漏一处会误判（reviewer 检查表必列）。
4. **16:30 维护时序/文件新鲜度**：validated 事件缺失、维护失败或文件滞后会导致当日不判定；必须显式 `ROLL_VALIDATED_UNAVAILABLE`，不能回退未校验事件。
5. **系统外仓均价口径**：柜台 `OpenPrice`/`PositionPrice`、今昨分行加权若实现不一致，会直接导致价差保护单错误；需单测固定口径。
6. **外部终端保护单不可见**：系统无法迁移或确认外部保护单；只能 P1 告警 + 人工，存在裸仓/重复保护风险。
7. **retained 长期仓**：不自动移仓会持续留在旧合约，流动性下降；需 UI 强提示 + backlog 决策。
8. **回测/实盘不完全逐秒一致**：回测无 16:30 维护时序与拒单，实盘成交可晚于目标 bar；只保证触发/顺序/成本口径一致，报告需标注 `event_ts/exec_bar_ts`。
9. **重启窗口**：执行中重启可能造成"订单已发、状态未落"；依赖对账收敛与人工兜底，不能假设零窗口。
10. **与成本模型耦合**：移仓成本依赖 `CostProfile` 版本；若费率未校准，`roll_cost` 只是估算（报告标注 `source`）。
