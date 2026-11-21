# 交易成本模型（回测/实盘同源）设计页

> 状态：**设计已确认（2026-11-20）；实施中（2026-11-21 回写）**。
> 实施进度（2026-11-21 更新）：**RC-A1（`CostModel` 领域内核）、RC-A2（经典/IR/CODE 接入）、RC-B1/B2（表/迁移/API/seed）、
> RC-C1/C2（成本配置页/回测成本披露）、RC-D（R-10/出口/偏差告警）完成（工作区未提交）**；**RC-E（真实结算单校准）未做**；
> **T3（W-RC-C17）未执行**。门禁证据：R1 2678 passed、MIG 72 passed、成本页 E2E 10 passed、回测成本 E2E 4 passed、`vue-tsc` 通过；seed 已覆盖 registry 全品种 86 个（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似）
> （未逐条出具验收报告）。**代码完成 ≠ T3 / 需求 DONE**。
> 实现偏差与已知风险见 §12.1；W-RC-C01～C17 状态见 §13。
> 用户确认口径：新任务滑点默认 0；手续费默认交易所标准 + 0.01 元/手（百分比先算成交额再加
> 0.01 元/手）；保证金默认交易所标准、不加收；节假日保证金按交易所公告/规则，回测与实盘同源；
> 旧回测任务不考虑、不保留 legacy 1 tick 兼容，可备份后删除，所有任务按新成本模型。
> 关联设计：`docs/features/live-roll-execution-design.md`（移仓成本消费本页 `CostProfile`）。
> 上游真相：`AGENTS.md` 硬性约定（TZ/Decimal/迁移）、`backtest.md`、`strategy-ir-and-runtime.md`、
> `system-trading.md`、`inventory.md §8.8/§8.9`、`docs/agents/architect.md`。
> 代码锚点（设计前基线，只读核对 2026-11-20；实现后现状见 §12.1，锚点不随实现改写）：
> - `infrastructure/backtest/slippage_model.py`：仅 `ticks` + `commission_per_lot`；
> - `infrastructure/backtest/engine.py::BacktestConfig`：现状 `slippage_ticks=1`、`commission_per_lot=10`（本设计改为新任务默认 0 / 交易所标准+0.01，不再兼容旧值）；
> - `application/strategy_ir_runtime.py`：现状默认 1 tick / 10 元，与经典引擎共用 `SlippageModel`（本设计改为 `CostModel`，默认 0）；
> - `application/strategy_ir_backtest.py`：`IrBacktestConfig` 无成本参数，报告 `roll_mode="none"`；
> - `common/instrument_registry.py`：`margin_rate` 为**近似值**，注释明确"实盘前应以期货公司标准校正"；
> - `application/margin_risk.py` / `router/trading.py:164`：R-10 与风险度用 `instruments.margin_rate` 估算；
> - `application/settlement.py`：结算单可解析 `commission`/`margin` 汇总；
> - `infrastructure/ctp/mapping.py`：`CThostFtdcTradeField` 无逐笔手续费（B-003 EXEMPT）；
> - `common/trading_calendar.py`：`is_trading_day/next_trading_day/previous_trading_day` 可用。
> 生命周期：闭环后由 product 沉淀永久口径（`inventory.md`/角色卡）→ 删除本文件，git 历史保留。

---

## 1. 背景与目标

一句话：把"手续费/保证金/滑点"从散落的近似常量收敛为**版本化、可复现、回测与实盘共用同一份费率配置**的成本模型，并让回测报告显式披露成本口径。

要解决的现状问题：

1. 回测只有"每手固定手续费"，无法表达按成交额、平今/平昨差异、最低手续费，也无法表达"交易所标准 + 0.01 元/手"的默认口径；换月平旧开新的成本混在普通成交里，无法单列。
2. 保证金只有 `margin_rate` 单值近似，未区分交易所标准与期货公司加收，也没有节假日前按交易所公告/规则的调整；回测**完全不校验保证金占用**。
3. 滑点默认 1 tick，与新目标（默认 0、可配 tick/bps）冲突；IR 回测未暴露成本参数；旧任务不保留 legacy 1 tick 兼容。
4. 回测报告只记 `slippage_ticks/commission_per_lot` 两个字符串，没有费率版本、成本合计、保证金峰值，无法审计"这份收益扣了什么"。
5. 实盘 R-10/风险度用的是近似 `margin_rate`；结算单已有真实手续费/保证金汇总却只用于对账，没有回流校准费率。

目标：

- 一份 `CostProfile` 契约同时服务：经典回测、IR/CODE 回测、实盘出口（R-10/保证金校验）、移仓成本核算。
- 回测支持：手续费按手/按额/两者组合、开仓/平仓/平今/平昨分别费率、最低手续费；默认交易所标准 + 0.01 元/手，百分比先算成交额再加 0.01 元/手；保证金默认交易所标准、不加收，可配置期货公司加收；节假日保证金按交易所公告/规则，回测与实盘同源；滑点默认 0，可配 tick 或 bps。
- 每次回测冻结成本快照并落库，报告可复现；实盘成交手续费不伪造，以柜台/结算单为准，`CostProfile` 只做费率配置同源与估算。
- 旧回测任务不考虑、不迁移；不保留 legacy 1 tick/10 元兼容，旧任务可备份后删除；所有新任务按新成本模型。
- 不实现逐笔排队/撮合队列/资金利息/强平引擎（见 §14）。

---

## 2. 术语与口径

| 术语 | 定义 | 可检验口径 |
|---|---|---|
| **CostProfile** | 某品种在某生效日适用的费率与保证金配置版本 | `(symbol, effective_from)` 唯一；同 symbol 取 `effective_from <= trade_date` 的最新版本 |
| **交易额** | `price × multiplier × quantity` | 与 `Instrument.notional_per_lot` 同口径 |
| **交易所标准手续费** | 交易所公布的按手/按额费率（开/平/平今/平昨可不同） | `open/close/close_today/close_yesterday` 的 per-lot/rate 字段 |
| **券商每手加收** | 在交易所标准之上叠加的固定每手费用，默认 0.01 元/手 | `broker_per_lot_fee`；所有 offset 均加收 |
| **默认手续费** | 交易所标准 + 0.01 元/手；按额模式先算成交额再加 0.01 元/手 | `source=EXCHANGE_DEFAULT` 的 profile |
| **按手费率** | 每手固定金额（开/平/平今/平昨可不同） | 单笔成交手续费 = `qty × 对应费率 + broker_per_lot_fee × qty` |
| **按额费率** | 成交额比例（开/平/平今/平昨可不同） | 单笔成交手续费 = `交易额 × 对应费率 + broker_per_lot_fee × qty` |
| **组合模式** | 按手 + 按额同时收取 | 两者相加 + 每手加收后再取 `min_commission_per_order` |
| **交易所保证金率** | 交易所要求的最低比例，默认值 | `margin_exchange_rate` |
| **期货公司保证金率** | 券商实收比例（≥ 交易所）；默认空 = 不加收 | `margin_broker_rate`；空 = 仅用交易所 |
| **有效保证金率** | `max(exchange, broker)`；broker 为空时即交易所标准；节假日按交易所公告/规则 | 计算函数单一出口 |
| **节前最后交易日** | 当日为交易日，且 `next_trading_day(今日)` 与今日之间至少隔 1 个非交易日；保证金取值按交易所公告/规则 | `trading_calendar.next_trading_day` 识别日期，费率来自交易所 |
| **交易日** | 沿用项目日切口径（21:00 起点，夜盘归前一交易日） | 与 `day_roll`/`projections` 一致，不另造口径 |
| **滑点模式** | `NONE`（默认，0）/ `TICKS` / `BPS`，三选一 | 配置校验互斥，报告记录 mode+value |
| **成本快照** | 回测启动时冻结的全部 profile 版本 + 滑点参数 | 写入 `backtest_runs.request.cost_snapshot`，报告引用同一快照 |

明确边界：**"与实盘同源"指费率配置/计算公式同源，不指逐笔手续费金额同源**——CTP 成交回报没有 `Commission` 字段，逐笔金额不可得（B-003）。实盘展示与对账仍以柜台资金账户/结算单为权威。

---

## 3. 不变量（INV-COST，逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-COST-1 | 成本计算只有一个实现出口（domain `CostModel`）：经典回测、IR/CODE 回测、实盘保证金校验、移仓成本都调用它；禁止在 broker/executor 内复制公式 | `grep` 费率常量；domain 单测；reviewer 只审一个公式点 |
| INV-COST-2 | 所有金额用 `Decimal`/`Money`，禁止 float；价格乘数来自 `Instrument.multiplier`，不得回落到 1 | mypy + 单测（缺 multiplier 必须报错） |
| INV-COST-3 | 费率版本按**交易日**解析：`effective_from <= trade_date` 取最新；同一 bar/成交在回测中始终使用同一版本；跨节假/跨版本按日期自然切换 | 单测：跨 `effective_from` 的 bar 序列；版本边界日 |
| INV-COST-4 | 回测启动即冻结成本快照并落库；报告只引用快照，不重新查库；表后续修改不影响已生成报告复现 | 报告 JSON 含 `cost_snapshot_id/hash`；改表后同一新任务快照重算一致 |
| INV-COST-5 | 平今/平昨费率必须按持仓桶选择；无法判定桶（缺今昨信息）时 **fail-closed**：回测任务失败/实盘拒绝，不得默认按平昨或平今 | 注入缺桶数据单测 |
| INV-COST-6 | 保证金率 = `max(交易所, 期货公司)`；默认期货公司为空/等于交易所（不加收）；若两者都缺失 fail-closed，不得按 0 或跳过 | 单测 `COST_PROFILE_INCOMPLETE` |
| INV-COST-7 | 节假日保证金按交易所公告/交易所规则：优先取该公告对应的 `margin_holiday_rate`；仅在交易所规则明确按基础率倍数时使用 `margin_holiday_multiplier`（不得本地自造上调）；回测与实盘读取同一 profile 版本，不另造节假日表 | 单测：普通日/周五/长假前；回测/实盘同版本；缺失 fail-closed |
| INV-COST-8 | 滑点默认 `NONE`（0）；`TICKS` 与 `BPS` 互斥；滑点只在成交价上体现，并单独记录 `slippage_cost`，不得混进手续费；旧 1 tick 不作为默认或兼容值 | 单测：0/tick/bps；报告金额勾稽 |
| INV-COST-9 | 回测必须做保证金可用性校验：开仓前 `可用 = 权益 − 已占用保证金 − 本笔手续费`，不足则拒绝该笔（记录 `MARGIN_INSUFFICIENT`），不静默缩量 | 单测：边界相等通过、超 1 分拒绝；报告计数 |
| INV-COST-10 | 同源边界：实盘成交手续费不从 profile 反推写入 `trades.commission`；柜台/结算单为唯一权威 | 代码审查 + 实盘成交留痕 |
| INV-COST-11 | 账号/环境隔离：实盘成本校验按 `account_id` 读取账号资金/持仓，不得用其他账号或全局快照；SIM/LIVE 选源沿用 F-80 | 单测 + `account_id` 链路检查 |
| INV-COST-12 | 时间口径：交易日/生效日一律 `datetime.now()`（容器 TZ=Asia/Shanghai），禁止 +8/tz 转换；夜盘归属沿用项目日切 | 代码审查 |
| INV-COST-13 | 成本缺失/损坏/版本不覆盖 → fail-closed：回测任务 `FAILED`（`COST_PROFILE_UNAVAILABLE`），实盘开仓拒绝；禁止用旧值/内置默认静默兜底（默认 profile 必须显式标注 `source=EXCHANGE_DEFAULT`） | 注入缺表/坏数据单测 |
| INV-COST-14 | 报告与导出必须披露成本口径：profile 版本、来源、手续费合计、滑点成本、保证金峰值；缺失字段显示"不适用"而非 0 | API JSON + 前端断言 |
| INV-COST-15 | 默认手续费 = 交易所标准（按手/按额/组合）+ `broker_per_lot_fee`（默认 0.01 元/手）；按额模式先算成交额再加 0.01 元/手；默认保证金 = 交易所标准、`margin_broker_rate` 为空即不加收；均可配置但不得改变公式顺序 | 单测：按手/按额/组合默认值；配置覆盖 |
| INV-COST-16 | 旧回测任务不兼容：不读取旧 `slippage_ticks=1`/`commission_per_lot=10` 作为默认或重跑口径，不生成 legacy profile；旧任务备份后删除，所有新任务使用新 `CostProfile` | grep 无 legacy 路径；旧任务不调度/重跑 410；新任务报告无 legacy 分支 |

---

## 4. 成本模型契约（domain）

### 4.1 CostProfile 字段（版本化，只读契约）

```
symbol                 str       # 品种（不是合约）
effective_from         date      # 生效交易日（含）
exchange               str
commission_mode        str       # PER_LOT | BY_NOTIONAL | PER_LOT_PLUS_NOTIONAL（交易所标准计费模式）
open_per_lot           Decimal   # 开仓交易所标准每手
open_rate              Decimal   # 开仓交易所标准按额比例
close_per_lot          Decimal   # 通用平仓交易所标准每手（非今昨细分时的兜底）
close_rate             Decimal
close_today_per_lot    Decimal
close_today_rate       Decimal
close_yesterday_per_lot Decimal
close_yesterday_rate   Decimal
broker_per_lot_fee     Decimal   # 券商每手加收，默认 0.01，所有 offset 叠加
broker_rate            Decimal   # 券商按额加收，默认 0
min_commission_per_order Decimal # 单笔最低手续费，默认 0
margin_exchange_rate   Decimal   # 交易所标准，(0,1]
margin_broker_rate     Decimal|None  # 默认空 = 交易所标准，不加收
margin_holiday_rate    Decimal|None  # 交易所公告/规则对应的节假日保证金率
margin_holiday_multiplier Decimal  # 仅交易所规则明确按倍数时使用；默认 1.0，不自行上调
slippage_mode          str       # NONE | TICKS | BPS
slippage_value         Decimal   # ticks 数或 bps
source                 str       # EXCHANGE_DEFAULT | EXCHANGE_RULE | BROKER_SETTLEMENT | MANUAL
version                int
note                   str|None
```

`PER_LOT` 只用 `*_per_lot`；`BY_NOTIONAL` 只用 `*_rate`；`PER_LOT_PLUS_NOTIONAL` 两者相加；随后统一加 `broker_per_lot_fee × qty`（默认 0.01 元/手）与 `broker_rate × 交易额`（默认 0）。除 `broker_per_lot_fee`（默认 0.01）与 `margin_holiday_multiplier`（默认 1.0）外，未配置的字段按 0 处理；`margin_exchange_rate` 缺失是硬错误。

### 4.2 计算接口（语义，非实现）

- `commission(offset, close_bucket, price, quantity, multiplier) -> Money`
  - `offset=OPEN` → open 费率；
  - `offset=CLOSE_TODAY` → close_today；
  - `offset=CLOSE_YESTERDAY` → close_yesterday；
  - `offset=CLOSE`（通用）→ 调用方必须给出 `close_bucket`；给不出即 fail-closed；
  - 按 `commission_mode` 先算交易所标准手续费；按额模式先用成交额算，再加 `broker_per_lot_fee × quantity`（默认 0.01 元/手）+ `broker_rate × 交易额`（默认 0）；
  - 结果不足 `min_commission_per_order` 时取最低值（按单笔成交）。
- `margin_required(price, quantity, multiplier, trade_date) -> Money`
  - 取该交易日适用 profile；
  - 节前最后交易日：按交易所公告/规则取 `margin_holiday_rate`；仅在交易所规则明确按倍数时用 `max(exchange, broker) × margin_holiday_multiplier`；
  - 其他交易日：`max(exchange, broker)`；`broker` 为空时即交易所标准、不加收。
- `slippage_price(intended, direction, tick_size) -> Price`
  - `NONE` 原价；`TICKS` 不利方向 N 个 tick；`BPS` 不利方向 `intended × bps / 10000`，再按 tick 向下/向上取整（方向不利）。
- `resolve_cost_snapshot(symbols, start, end) -> {versions, hash}`：回测启动冻结。

> 实施注记（2026-11-21）：A1 已落地 `trading/domain/service/cost_model.py`；`commission()`/`margin_required()` 额外要求 keyword-only `symbol`、`trade_date`；平仓桶缺字段不拿 `close_*` 兜底；`broker_rate` 允许 `None`（视为 0）；`CostSource` 无 `LEGACY`。详见 §12.1。

### 4.3 版本解析与快照

- 表按 `(symbol, effective_from)` 版本化；新增费率 = 插新版本，不改旧行。
- 默认 profile 由迁移生成：`source=EXCHANGE_DEFAULT`；手续费 = 交易所标准 + `broker_per_lot_fee=0.01`；保证金 = `margin_exchange_rate`（交易所标准）、`margin_broker_rate=NULL`（不加收）；滑点 `NONE`。交易所标准值不可得的品种不 seed `EXCHANGE_DEFAULT`，可显式补 `source=MANUAL` 近似行（必须 note 标注，**不是逐合约精确**）；既不 seed 也无法近似时首次使用 fail-closed；不得用旧 10 元/1 tick 冒充，也不得把近似值标成 `EXCHANGE_DEFAULT`。
- 节假日费率单独版本/字段，`source=EXCHANGE_RULE`，取值来自交易所公告/规则；回测与实盘读同一版本。
- 回测任务创建时把用到的全部版本写入 `request.cost_snapshot`（含 `hash`）；worker 只读快照。
- 报告写 `report.cost.profile_versions` 与 `snapshot_hash`。
- 不生成 `LEGACY_SEED`/旧 1 tick/10 元 profile；旧任务不迁移，备份后删除。

---

## 5. 回测接入

### 5.1 经典回测（`BacktestEngine`/`BacktestBroker`）

| 改动点 | 设计 |
|---|---|
| 配置 | `BacktestConfig` 新增 `cost_snapshot` + `slippage_override`；旧 `slippage_ticks/commission_per_lot` 不再读取、不作为默认，新路径禁止直接读 |
| 成交计费 | `BacktestBroker._apply_fill` 调 `CostModel.commission`；平仓时由持仓桶给出 `close_bucket`（复用 `Position` 今昨逻辑），不得一律按通用 CLOSE |
| 滑点 | `_execution_price` 调 `CostModel.slippage_price`；默认 0 |
| 保证金 | `submit` 或成交前检查可用保证金；占用按最新价重估，记录峰值；默认交易所标准、不加收 |
| 换月 | `_rollover` 的平旧/开新按两次正常成交计费；报告单列 `roll_cost` |
| 报告 | 新增 `cost` 块（见 §7）；不再输出旧 `slippage_ticks/commission_per_lot` 兼容键 |

兼容说明：**不保留 `SlippageModel` 1 tick/10 元默认路径**；新回测/实盘只走 `CostModel`。旧类如保留仅供测试夹具，不得参与新任务计算；RC-A 收口时用 `grep` 确认没有新代码直接构造旧默认。

### 5.2 IR/CODE 回测

- `IrBacktestConfig` 增加 `cost_snapshot` + `slippage_override`；`IrRuntime` 的 `_apply_open/_apply_close` 不再用默认 1 tick/10 元，改调同一 `CostModel`；默认滑点 0。
- 平仓桶：`IrOwnership` 需带今昨信息或由持仓建立日推导；无法判定即 fail-closed（INV-COST-5）。
- 报告 `config.cost` 与经典回测同构；`roll_mode` 由 `none` 改为实际值（见移仓设计）。

### 5.3 旧任务处置（不兼容）

- 旧 `request` 无成本快照的任务不再支持重跑/对比；可备份后删除，不进入新批次。
- 不生成 legacy 虚拟 profile，不读取旧 1 tick/10 元；所有新任务按新 `CostProfile`。
- 前端不再展示"旧成本口径不可横比"分支；旧任务列表清空/归档。

---

## 6. 实盘同源与边界

| 用途 | 使用方式 |
|---|---|
| R-10 单品种/总保证金占比 | 用 `CostModel.margin_required` 替代 `instrument.margin_rate` 粗估；默认交易所标准、不加收；分母仍为实例 `capital_slice` |
| 出口保证金/可用资金校验 | 交易出口（`trade_gateway`）按 profile 估算，与柜台 `Available` 取更保守值；柜台字段权威展示 |
| 节假日保证金 | 回测与实盘读同一 `CostProfile` 版本的 `margin_holiday_rate`（交易所公告/规则），不另设一套实盘规则 |
| 成交手续费 | **不计算、不反推**；`trades.commission` 仍来自成交回报（可能 0/缺失）；默认 profile 仅用于估算/报告 |
| 结算校准 | 结算单导入后生成 `BROKER_SETTLEMENT` 候选版本（需人工在配置页确认发布；不自动覆盖） |
| 滑点 | 实盘不扣滑点成本；`execution.max_slippage_ticks` 可选以 profile 值为默认，允许账号/实例覆盖 |

差异告警：本地估算保证金与柜台 `CurrMargin` 偏差超过阈值（默认 10%）写 P1 风险事件 `MARGIN_ESTIMATE_DRIFT`（只告警，不阻断；柜台为权威）。

---

## 7. 报告与参数落库

`report.cost`（新增，JSONB）：

```
{
  "snapshot_hash": "...",
  "profile_versions": [{"symbol":"rb","version":3,"effective_from":"2026-01-01","source":"BROKER_SETTLEMENT"}],
  "commission_mode": "PER_LOT_PLUS_NOTIONAL",
  "broker_per_lot_fee": "0.01",
  "commission_total": "12345.60",
  "slippage_mode": "NONE",
  "slippage_total": "0",
  "roll_cost": "240.00",
  "margin_peak": "180000.00",
  "margin_peak_utilization_pct": "62.5",
  "margin_insufficient_rejects": 2
}
```

- `backtest_trades` 增加 `slippage_cost`（MONEY，可空）与 `fee_detail`（JSONB：模式、交易所标准、每手加收、今昨桶、最低值触发）。
- 前端详情：摘要条旁增"成本"折叠块；交易明细手续费列可展开明细；CSV 追加 `slippage_cost`（追加在末尾，不改旧列顺序）。
- 导出 JSON 含 `cost` 块；旧任务不再出现在新报告/对比中。

---

## 8. 数据与迁移

新增表 `instrument_cost_profiles`：

- 列：`id`、`symbol`、`effective_from`、`exchange`、`commission_mode`、各费率、`broker_per_lot_fee`、`broker_rate`、`min_commission_per_order`、`margin_exchange_rate`、`margin_broker_rate`、`margin_holiday_rate`、`margin_holiday_multiplier`、`slippage_mode`、`slippage_value`、`source`、`version`、`note`、`created_by`、`created_at`。
- 约束：`unique(symbol, effective_from)`；`margin_exchange_rate > 0 AND <= 1`；`margin_broker_rate IS NULL OR margin_broker_rate >= margin_exchange_rate`；`commission_mode/slippage_mode` check；`slippage_value >= 0`；`broker_per_lot_fee >= 0`。
- 索引：`(symbol, effective_from desc)`。

改表：

| 表 | 变更 | 理由 |
|---|---|---|
| `backtest_trades` | `slippage_cost`、`fee_detail` | 逐笔成本披露 |
| `strategy_instances` | 无 | `risk_limits` 已可承载；不新增 |
| `trade_accounts` | 无 | 成本是品种级，不是账号级 |

迁移：新增一个 alembic revision，接当前 head `b3c4d5e6f7a8`（实现时以 `alembic heads` 为准）；`upgrade` 建表 + 为可取得交易所标准的 21 个品种 seed `EXCHANGE_DEFAULT` 版本（手续费=交易所标准+0.01 元/手，保证金=交易所标准、不加收）；registry `known_symbols()` 其余 65 个品种补 `MANUAL` 近似版本（商品默认 3 元/手、股指/国债按交易所口径近似，保证金取 registry/catalog，`note` 明示"近似，不是逐合约官方标准"），合计 86 个；仅缺乘数/交易所/有效保证金无法形成 profile 的品种跳过；`downgrade` 删表/列（seed 数据不回写）。迁移后跑 `bash scripts/agent/test.sh mig`。

**旧任务处置**：旧回测任务不迁移、不兼容；备份后删除。迁移不生成 `LEGACY_SEED`，不写 1 tick/10 元默认。

**默认 profile 不是"券商实收费率"**：页面必须显示 `source`；21 个 `EXCHANGE_DEFAULT` 是交易所标准近似，65 个 `MANUAL` 是 3 元/手等默认近似（保证金取 catalog），均须 note 警示；校准前报告只用于相对比较，`BROKER_SETTLEMENT` 版本才视为已校准，近似不是逐合约精确。

---

## 9. 接口

| 方法/路径 | 用途 | 权限 |
|---|---|---|
| `GET /api/cost-profiles?symbol=&as_of=` | 查询当前/指定日生效版本与历史版本 | 登录用户只读 |
| `GET /api/cost-profiles/{symbol}/versions` | 版本列表 | 登录用户只读 |
| `POST /api/cost-profiles/{symbol}` | 新增版本（`effective_from` 必须晚于现有最新或等于未来日） | admin |
| `POST /api/cost-profiles/{symbol}/publish-settlement` | 从结算单生成候选版本（本期可只落草稿） | admin |
| `POST /api/backtest/jobs` | 增加可选 `cost_profile`（`{"mode":"SYSTEM"\|"OVERRIDE","overrides":{...}}`，默认 `SYSTEM`）与 `slippage`（`{"mode","value"}`，默认 `NONE/0`） | 现有回测权限 |

错误码：`COST_PROFILE_NOT_FOUND`（404）、`COST_PROFILE_INCOMPLETE`（422）、`COST_PROFILE_OVERLAP`（409）、`COST_PROFILE_FORBIDDEN`（403）、`COST_HOLIDAY_RULE_MISSING`（422/任务 FAILED）。

实施状态（2026-11-21）：前三项已实现（`trading/router/cost_profiles.py`）；`publish-settlement` **未实现**，结算单候选版本与校准归 E，不提前宣布同源已校准。

回测创建时校验：`slippage.mode` 与 `value` 匹配；override 字段不得缺 `margin_exchange_rate`；否则 422。

---

## 10. 前端影响

- 新增成本配置入口（建议 `/settings/costs` 或账号页二级 tab，仅 admin 可见）：品种列表、当前版本、source 徽标、有效期、编辑弹窗（表单，禁止 JSON 文本域）、历史版本；默认值显示"交易所标准 + 0.01 元/手、保证金不加收"。
- 回测新建弹窗：新增"成本模型"折叠区——默认"系统费率（版本 N，默认滑点 0）"；滑点单选项 `无 / N 跳 / bps`；高级覆盖只允许滑点与手续费模式，保证金默认只读（避免误改风控）。
- 回测详情：成本明细块（手续费合计/滑点/换月成本/保证金峰值/拒绝次数）与 `source` 警告；不展示旧任务"不可横比"分支，旧任务已归档/删除。
- 交易明细与 CSV：手续费明细 tooltip（交易所标准 + 每手加收）、滑点成本列。
- 页面骨架沿用 `page-head/page-title/page-sub`；新页面同时改 `router.ts` 与 `App.vue TITLES`；改完 `npx vue-tsc -b`。

---

## 11. 失败路径（fail-closed 优先）

| 场景 | 行为 | 可观测 |
|---|---|---|
| 某 symbol 无 profile 且无 `EXCHANGE_DEFAULT` | 回测创建/执行失败 `COST_PROFILE_UNAVAILABLE`；实盘开仓拒绝 | API 422/任务 FAILED + 报告 error |
| profile 缺 `margin_exchange_rate` / 非法比例 | 创建/更新 422；已有坏行视为不可用 | 校验错误 + 风险事件 |
| `effective_from` 重叠/乱序 | 409，不允许覆盖已有版本 | 审计 |
| 回测快照缺某交易日版本 | 任务 FAILED，不按最近版本静默外推 | 报告 error 含 symbol/date |
| 节假日保证金规则/公告缺失 | 不猜测；回测 FAILED、实盘开仓拒绝；不得静默按未调整 | `COST_HOLIDAY_RULE_MISSING` |
| 平仓桶缺失（今昨不明） | 回测 FAILED；实盘拒绝并提示对账 | `COST_BUCKET_UNKNOWN` |
| 保证金不足 | 回测拒绝该笔并计数；实盘出口拒绝 | `MARGIN_INSUFFICIENT` |
| 本地估算与柜台保证金偏差 > 阈值 | 只告警 P1，不阻断（柜台权威） | `MARGIN_ESTIMATE_DRIFT` |
| 滑点配置冲突（tick+bps 同时） | 422 | 校验错误 |
| 结算单生成候选版本失败 | 草稿不发布，原版本不变 | 审计 + 错误 |
| 旧任务无成本快照 | 不支持重跑/对比；标记 RETIRED/返回 410；备份后删除 | API/报告 |

---

## 12. 批次矩阵（每批可独立验收、独立开会话执行）

每批硬约束流程：**实现前 1 页设计 → 只改本批 → 受影响测试 + R1a/R1b（受影响）+ MIG（涉及迁移时）→ reviewer 只审本批 diff → 最多 2 轮修复**；R0 只在批次收口跑一次。

| 批次 | 范围 | 依赖 | 退出条件 | 实施状态（2026-11-21） |
|---|---|---|---|---|
| **Wave RC-A1** 成本领域内核 | domain `CostModel`/`CostProfile`/`SlippageConfig`：手续费按手/按额/组合 + 默认 0.01 元/手、保证金交易所标准与节假日谓词注入、滑点默认 0、平仓桶 fail-closed；纯单测 | 无 | 单测全绿；不涉及 DB/接口；默认口径与公式顺序有固定样例 | **完成（工作区未提交）**：`trading/domain/service/cost_model.py` + `tests/domain/test_cost_model.py`（47 用例），领域测试通过 |
| **Wave RC-A2** 回测接入 | 经典回测 `BacktestBroker`/`_rollover`、IR/CODE 回测 `_apply_open/_apply_close` 改用 `CostModel`；保证金可用性校验；报告 `cost` 块；换月 `roll_cost`；逐笔 `fee_detail/slippage_cost` | A1 | 单测全绿；默认滑点 0；两引擎同口径；换月成本单列 | **完成（工作区未提交）**：经典/IR/CODE 已调 `CostModel`；`cost` 报告含 `roll_cost`；`backtest_trades` 新增 `slippage_cost/fee_detail`（迁移 `f4a5b6c7d8e9`） |
| **Wave RC-B** 费率落库与 API | `instrument_cost_profiles` 表 + migration + `EXCHANGE_DEFAULT` seed、profile service、admin API、回测快照落库、报告持久化、旧任务备份/删除清单（不保留 legacy） | A1、A2 | `test.sh mig` 通过；API 契约测试；报告含 `cost` 块；旧任务不进入新批次 | **B1/B2 完成、退出条件未全满足（工作区未提交）**：迁移 `a9b8c7d6e5f4`、`GET /api/cost-profiles`、`/{symbol}/versions`、`POST /{symbol}`、快照落库；B2 seed 全品种 86 个（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似）、`effective_from=2020-01-01`、note 标注回溯基准/近似的合约例外。**`publish-settlement` 与旧任务清理清单未做（归 E）** |
| **Wave RC-C** 前端成本配置与回测披露 | 成本配置页、回测新建/详情/CSV、`vue-tsc`、E2E（隔离 lane） | B | 真实浏览器走查；E2E `backtest_cost.spec.ts` 通过；默认口径显示正确 | **C1/C2 完成（工作区未提交）**：`/settings/costs` 配置页（E2E 10 passed）；回测详情成本块/换月成本列/CSV 末尾追加 `slippage_cost`（E2E 4 passed）；`vue-tsc` 通过。**旧任务归档/删除分支未做** |
| **Wave RC-D** 实盘同源校验 | R-10/出口改用 profile；默认交易所标准、不加收；节假日同源；偏差告警；结算单候选版本（只读/草稿） | B | 单测 + 定向回归；SIM 出口不误拒 | **R-10/出口/偏差告警完成（工作区未提交）**：`margin_risk`/`trade_gateway` 调 `CostModel.margin_required`；估算 vs 柜台 `CurrMargin` 偏差 >10% 写 P1 `MARGIN_ESTIMATE_DRIFT`（只告警，柜台权威）；不反推 `trades.commission`。**结算单候选版本未做（归 E）** |
| **Wave RC-E** 校准与 T3 | 用真实结算单校准至少 3 个活跃品种；真实回测/实盘对照；交易所节假日规则核对 | C、D | T3 证据；`source=BROKER_SETTLEMENT` 的品种清单；节假日保证金差异 <5% 或说明原因 | **未做**：`publish-settlement` 端点与真实结算单校准均未实现；T3 未执行 |

### 12.1 实施偏差与已知风险（2026-11-21 回写）

实现偏差（只记事实，不改设计口径）：

1. **领域路径**：`backend/src/futures_trading/trading/domain/service/cost_model.py`（设计 §4 未指定目录，按 DDD `domain/service/` 落位）；单测 `backend/tests/domain/test_cost_model.py`。
2. **`CostProfile` 字段**：相对早期契约草案新增 `broker_per_lot_fee`（默认 `0.01`）与 `broker_rate`（默认 0，允许 `None` 视为 0），本页 §4.1 已并入；两者参与手续费公式：交易所标准 + `broker_per_lot_fee × qty` + `broker_rate × 成交额`。
3. **`CostSource` 无 `LEGACY`**：实现仅 `EXCHANGE_DEFAULT / EXCHANGE_RULE / BROKER_SETTLEMENT / MANUAL`（与 §4.1 一致）；不生成 legacy profile。
4. **接口签名**：`commission()` / `margin_required()` 必须显式传 keyword-only `symbol` 与 `trade_date`（设计 §4.2 签名未列）；版本解析不靠调用方猜日期。
5. **平仓桶 fail-closed**：`offset=CLOSE` 缺 `close_bucket` 直接报错；`close_today_*`/`close_yesterday_*` 默认 `None`，未配置该桶即报错，**不拿通用 `close_*` 兜底**（设计仅说"不得默认按平昨/平今"，实现进一步禁止兜底）。
6. **节假日谓词注入**：domain 不 import `trading_calendar`（含文件/网络 IO），由构造参数 `holiday_margin_day: Callable[[date], bool]` 注入；profile 配了节假日费率但未注入谓词 → fail-closed。
7. **滑点默认 `NONE`**：`SlippageConfig` 默认 `NONE/0`；`NONE` 时 value 非 0 拒绝；`TICKS` 必须整数；`BPS` 按 tick 向不利方向取整，负价拒绝。
8. **构造校验**：多 profile 滑点配置不一致时必须显式传 `slippage`，避免静默取某品种值；`(symbol, effective_from)` 重复拒绝；`multiplier` 缺失 fail-closed，不回落 1。
9. **~~未接入事实~~（已被 A2 收口，见第 10 条）**：A1 落地时 `grep -rn "CostModel"` 仅命中自身；2026-11-21 更新后已由经典/IR/CODE 回测、R-10、出口调用。
10. **A2 接入现状**：`backtest_broker`/`engine`/`runner`/`strategy_ir_runtime`/`strategy_runtime`/`backtest_service`/`margin_risk` 均调用 `CostModel`；报告 `cost` 块含 `roll_cost`，换月事件 `cost` 不再写 `NOT_APPLICABLE`；逐笔落 `backtest_trades.slippage_cost`（MONEY 可空）与 `fee_detail`（JSONB：模式/交易所标准/每手加收/今昨桶/最低费触发），迁移 `f4a5b6c7d8e9`。
11. **B1 落库/API**：迁移 `a9b8c7d6e5f4` 建表；API 实现 `GET /api/cost-profiles`、`GET /api/cost-profiles/{symbol}/versions`、`POST /api/cost-profiles/{symbol}`（admin，非 admin 403、重叠 409、缺保证金 422）；**设计 §9 的 `POST /{symbol}/publish-settlement` 未实现**，结算单候选版本归 E。
12. **B2 seed 口径（事实）**：已确认交易所标准的第一版 21 个品种为 `EXCHANGE_DEFAULT`，`effective_from=2020-01-01`；其余 registry 品种 65 个补 `MANUAL` 近似（商品默认 3 元/手，股指按额 0.000023/平今 0.00023、国债 3 元/手/平今 0，保证金取 registry/catalog），合计 86 个，note 明示"近似，不是逐合约官方标准、未逐项核实"。所有行均标注**合约例外不参与计算**（如 RB 1/5/10 与非 1/5/10 手续费/平今不同、国债平今 0）与保证金待校准；迁移已应用库不会自动补行，由幂等脚本 `backend/scripts/data/seed_cost_profiles.py` 补缺（`ON CONFLICT DO NOTHING`）。**近似行不得标成 `EXCHANGE_DEFAULT`**。
13. **D 实盘同源**：`margin_risk` R-10 与 `trade_gateway` 出口统一调 `CostModel.margin_required`；本地估算与柜台 `CurrMargin` 偏差超阈值（默认 10%）写 P1 `MARGIN_ESTIMATE_DRIFT`，只告警不阻断，柜台字段权威；不向 `trades.commission` 反推写入。
14. **C 前端**：`/settings/costs` 成本配置页（版本/来源/有效期/历史/未配置桶，E2E 10 passed）；回测详情成本折叠块、换月事件成本列、"不适用"不渲染为 0、CSV 末尾追加 `slippage_cost`（E2E 4 passed）。

已知 P2 风险：

1. **~~领域内核无调用方~~（已收口）**：A2/D 接入后经典/IR/CODE 回测、R-10、出口均调用；仍以未逐条验收报告为准，不宣称 T3。
2. **`broker_rate` 可空**：实现允许 `None` 表示 0，DB 契约/API 已在 B1 统一为可空并校验，序列化仍需保持单一语义。
3. **节假日谓词边界**：domain 只接受布尔谓词，真实"节前最后交易日"判定仍在调用方；A2/B 接入时必须传同一交易日历实现，回测/实盘不得各写一份。
4. **单测未入回归清单**：成本相关测试（`test_cost_model.py`、`test_backtest_cost.py`、`test_strategy_ir_cost.py`、`test_cost_profile_api.py`、`test_cost_profile_service.py`、`test_backtest_cost_report.py`、迁移/seed 测试）已随 R1 2678 passed 跑过；提交前需确认纳入受影响回归子集。
5. **旧任务清单未落地**：旧回测任务不兼容/删除清单仍为设计文字（§5.3/§8），代码未实现 410/RETIRED；**归 E，不得写成已完成**。
6. **seed 只是回溯基准/近似**：`effective_from=2020-01-01` 不代表历史逐日费率；86 个品种中 65 个是 `MANUAL` 近似（商品 3 元/手默认、保证金取 catalog），不是逐合约精确值；早期区间回测只能相对比较，合约例外（RB 1/5/10、国债平今 0 等）未建模，报告/页面必须按 `source` + note 区分警示，不得把近似行当 `EXCHANGE_DEFAULT`。
7. **E 依赖的外部输入**：真实结算单、交易所节假日公告不可得时记 BLOCKED/EXEMPT，不判代码失败，也不得用 seed 值冒充已校准。

---

## 13. 验收标准（编号 W-RC-Cxx，供 test 消费）

> 编号与判定保持不变。实施状态（2026-11-21）：C01～C08、C10～C16 代码已落地并随 R1 2678/MIG 72/E2E 14 通过门禁，但**未逐条出具验收报告**，不据此判 PASS；**C09（旧任务清理）与 C17（真实结算单校准/T3）未做**。

### 13.1 离线

| 编号 | 场景 | 命令/操作 | 判定与证据 | 实施状态（2026-11-21） |
|---|---|---|---|---|
| W-RC-C01 | 按手/按额/组合计费 + 最低手续费 + 默认 0.01 | `bash scripts/agent/test.sh pytest tests/domain/test_cost_model.py -x` | 四种 offset × 三种 mode 数值正确；按额先算成交额再加 0.01 元/手；最低值生效；Decimal 无精度丢失 | **已实现**（领域单测 + R1 2678；未逐条出报告） |
| W-RC-C02 | 平今/平昨费率与缺桶 fail-closed | 同上 | 今/昨取不同费率；缺桶抛错且不成交 | **已实现**（含 `close_*` 不兜底断言） |
| W-RC-C03 | 保证金取高与节假日交易所规则 | 同上 | 默认 `max(exchange,broker=空)=exchange`；周五/长假前用交易所公告值；回测/实盘同版本；普通日不用 | **已实现**（A1 谓词注入 + A2/D 接入；节假日真实公告值待 E） |
| W-RC-C04 | 滑点 NONE/TICKS/BPS | `... pytest tests/infrastructure/test_backtest_cost.py -x` | 默认 0；tick/bps 方向不利；互斥校验 422；无 legacy 1 tick 默认 | **已实现**（领域 + 经典/IR 接入 + 422） |
| W-RC-C05 | 经典回测保证金拒绝 | 同上 | 余额不足拒绝该笔并计数；恰好等于通过 | **已实现**（A2 单测） |
| W-RC-C06 | IR 回测成本与经典同口径 | `... pytest tests/application/test_strategy_ir_cost.py -x` | 同一组 bar 两引擎手续费/滑点一致 | **已实现**（A2；10 用例） |
| W-RC-C07 | 版本按交易日解析 | `... pytest tests/application/test_cost_profile_service.py -x` | 边界日切换；跨节假；无版本报错 | **已实现**（B1） |
| W-RC-C08 | 报告 cost 块与快照 hash | `... pytest tests/application/test_backtest_cost_report.py -x` | 字段齐全；改表后旧任务不再重跑；新任务快照一致 | **已实现**（A2/B1；快照落 `request.cost_snapshot`） |
| W-RC-C09 | 旧任务不兼容/清理 | 同上 | 旧任务 RETIRED/410；无 legacy profile 路径；备份清单存在 | **未做**：代码无 410/RETIRED，清单仍为设计文字（归 E） |
| W-RC-C10 | 实盘 R-10 改用 profile | `... pytest tests/application/test_margin_risk.py -x` | 默认交易所标准、不加收；缺 profile 拒绝；偏差告警 | **已实现**（D；SIM 真实出口未验） |

### 13.2 迁移/契约

| 编号 | 场景 | 命令/操作 | 判定 | 实施状态（2026-11-21） |
|---|---|---|---|---|
| W-RC-C11 | 迁移可升可降 | `bash scripts/agent/test.sh mig` | 升级建表+全品种 seed（21 `EXCHANGE_DEFAULT` + 0.01/手、保证金不加收；65 `MANUAL` 近似）；降级干净；无脏行；旧任务备份/删除清单 | **已通过**（MIG 72 passed；seed 86 品种；近似行 `source=MANUAL`；旧任务清单仍缺，见 C09） |
| W-RC-C12 | profile API 权限与校验 | `... pytest tests/application/test_cost_profile_api.py -x` | 非 admin 写 403；重叠 409；缺字段 422 | **已实现**（6 用例） |
| W-RC-C13 | 回测创建带 override | 同上 | 默认滑点 0；非法滑点组合 422；快照写入 `request` | **已实现**（A2/B1；`build_job_cost_model` + `request.cost_snapshot`） |

### 13.3 前端/T3

| 编号 | 场景 | 操作路径 | 判定与证据 | 实施状态（2026-11-21） |
|---|---|---|---|---|
| W-RC-C14 | 成本配置页 | 浏览器 `/settings/costs` | 版本/来源/有效期可见；`EXCHANGE_DEFAULT` 警告；默认 +0.01/手与保证金不加收可见；保存后列表刷新；无控制台错误 | **已实现**（C1；`cost_profiles.spec.ts` 10 passed） |
| W-RC-C15 | 回测成本披露 | `/backtest` 新建→详情 | 成本块、交易明细、CSV 一致；默认滑点 0；手续费构成显示交易所标准+每手加收；旧任务已归档/删除 | **C2 完成**（成本块/换月成本列/费用明细/CSV；`backtest_cost.spec.ts` 4 passed）；**旧任务归档未做** |
| W-RC-C16 | E2E（隔离 lane） | `bash scripts/agent/test.sh e2e tests/e2e/backtest_cost.spec.ts` | 全绿；证据截图 | **已通过**（成本页 10 + 回测成本 4；截图待补） |
| W-RC-C17 | 真实结算单校准（T3） | 导入一份真实结算单 → 生成候选版本 → 人工发布 → 重跑回测 | 至少 3 个品种 `source=BROKER_SETTLEMENT`；数值与结算单汇总差异 <5% 或说明原因；节假日保证金按交易所规则核对 | **未做**（E；`publish-settlement` 未实现，外部输入不可得记 BLOCKED） |

---

## 14. 非目标

- 不做逐笔撮合排队、盘口深度吃单、成交概率模型；滑点仍是价格偏移假设。
- 不做资金利息、借券费、交割/行权费、交易所返还、手续费减免阶梯。
- 不做自动强平引擎；保证金不足只拒绝新开仓，不强制平仓。
- 不用 profile 反推/覆盖实盘 `trades.commission`；不做逐笔手续费伪造。
- 不做多币种/跨境税务；不做跨品种组合保证金（SPAN 等）。
- 不改变 R-10 阈值语义（30%/90%）与 `capital_slice` 口径。
- 不改变回测引擎的"下一根 bar 开盘成交"与无 TTL 执行语义。
- 不保留旧回测任务兼容/legacy 1 tick/10 元分支；旧任务备份后删除，不迁移。

---

## 15. 与既有决策的关系 / 已确认口径

用户 2026-11-20 已确认（原 Q-C1/Q-C2/Q-C3 关闭）：

| 原问题 | 确认口径 |
|---|---|
| Q-C1 | 新任务滑点默认 0；旧任务不考虑、不保留 legacy 1 tick 兼容，可备份后删除 |
| Q-C2 | 默认手续费 = 交易所标准 + 0.01 元/手（按额先算成交额再加）；默认保证金 = 交易所标准、不加收；均可配置；默认 profile `source=EXCHANGE_DEFAULT`，缺失 fail-closed |
| Q-C3 | 节假日保证金按交易所公告/交易所规则，回测与实盘同源；不再按本地"全天/结算起"猜测 |

仍需实现前确认/由实现角色裁决：

| 编号 | 问题 | 建议 | 影响 |
|---|---|---|---|
| Q-C4 | "与实盘同源"是否要求逐笔手续费一致 | 明确为费率配置同源；逐笔金额以结算单/资金账户为准（CTP 无该字段） | 验收口径 |
| Q-C5 | 结算单自动生成费率版本是否允许自动发布 | 只生成草稿，人工确认发布（费率影响风控，不能静默） | 安全性 |
| Q-C6 | 手续费最低值按"单笔成交"还是"单笔委托" | 按成交（与交易所多数口径一致）；如有券商按委托，配置增加 `min_fee_basis` | 计费精度 |

与现有重大决策的关系：本设计**不改变**「回测与实盘共用策略/风控」「账户隔离」「柜台快照权威」；仅把费率来源从近似常量升级为版本化配置。默认 profile 未经券商结算单校准时，报告只用于相对比较，不宣称逐笔实盘同源。

---

## 16. 风险

1. **默认/近似 profile 被误当券商实收**：页面/报告必须显著标注 `source`；21 个 `EXCHANGE_DEFAULT` 与 65 个 `MANUAL` 近似均非券商实收费率，未校准时禁止对外宣称"实盘同源"。B2 seed 的 `effective_from=2020-01-01` 是回溯基准而非历史逐日费率，且合约例外只在 note、不参与计算，早期区间回测只能相对比较；近似行尤其不应被当作逐合约精确口径。
2. **版本切换导致回测跳变**：跨 `effective_from` 的费率变化会让同一策略不同区间成本不同，属于预期；报告需给出各版本生效区间。
3. **保证金口径分歧**：交易所盘中临时上调、券商加收、组合保证金优惠都可能使估算偏离柜台；以偏差告警兜底，不做自动纠偏。
4. **交易所标准/节假日公告数据缺失**：单品种无法形成 profile 时 fail-closed，可能阻塞新回测/实盘开仓。全品种 86 个已 seed 覆盖，但 65 个是 `MANUAL` 近似，上线前仍需对活跃品种逐项核实交易所标准并校准。
5. **0.01 元/手加收仍可能与券商实际不同**：以结算单校准为准；未校准前只作估算。
6. **旧任务清理**：旧任务备份/删除需有清单与恢复路径，避免误删仍被引用的报告。
