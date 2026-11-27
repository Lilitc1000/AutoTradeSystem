# B-4 设计页：换月后策略实例状态同步（1 页）

**目标一句话**：换月两腿成交后，让策略实例的「合约/价格/反查」三类状态与新主力原子一致；缺价必须显式，不得静默回退。

## 0. 事实校正（与 backlog 描述冲突，以代码为准 · AGENTS.md #8）

| 事实 | 位置 | 结论 |
|---|---|---|
| `StrategyRuntime` 是 **CODE 回测内核**，B8-E 后 live 入口已删除 | `strategy_runtime.py:1-5` | B-4「实盘/SIM 运行时」表述**不成立** |
| live/SIM（IR 与 CODE 均走此）为 `IrLiveRuntime`，无 `_last_prices`；合约按 bar 每根解析、CLOSE 用 `ownership.contract` | `strategy_live_runtime.py:4616-4623, 4797` | live 侧**结构性免疫**，不改代码，仅加回归锁 |
| IR 回测 `strategy_ir_runtime` 的 `_last_prices` 只按 symbol 索引 | `strategy_ir_runtime.py:588,630` | 换月不产生 contract 陈旧键，不改 |
| `roll_executor` 只搬柜台仓位，不触达任何策略内核 | 已核实 | 与 B-4 无调用关系 |

**真实缺陷面**：仅 `strategy_runtime.roll_position`（回测）。残留通道 = ①换月瞬间存在「活仓指向 new_contract 但 `_last_prices` 无该键」→ `BacktestBroker.equity:401,404` contract 缺失回退 symbol 键（上一根旧合约价）；②`_last_prices[old_contract]` 永不清除 → 「无活仓却仍有活价」的静默错值源。

## 1. Q1 刷新时机 → 结论：(c) 事件点自愈，落两个收口

- **收口 A（主）**：`roll_position` 两腿成交后，用事件自带 `new_price` 一次性原子刷新（不依赖下一根 bar 是否存在/合法）。
- **收口 B（兜底）**：`_append`/`_normalize_contract` 见到**合法月份合约**（`is_contract_of`）且与 `instruments[symbol].contract` 不一致时，以 bar.contract 为准单向回写（只信真实月份合约，永不信 `KQ/RBL8/9999`）。
- **不选 (a)**：`StrategyRuntime` 设计为无 IO 内核（模块 docstring 明写），跨进程通知会破坏「回测内核无 IO」，且 `roll_executor` 在回测中不存在。
- **不选 (b)**：回测无 DB ownership；逐 bar 查库使回测 I/O 化，性能与纯函数可测性双失。(b) 只适用 live，live 已有 `strategy_core._refresh_roll_gate:1207-1230`，本批不动。

## 2. Q2 状态清单（5 项，逐项后果）

| # | 字段 | 不更新/不清理的后果 |
|---|---|---|
| 1 | `instruments[symbol]`（contract=new） | 主连 bar 被 `_normalize_contract:1612` 归一为**旧合约** → 下单/平仓指向旧合约 |
| 2 | `pipeline._instruments[symbol]`（同一对象） | 与 1 分叉：`SignalPipeline:77,84-86` 在 bar.contract 非法时二次回退旧合约，覆盖 1 的修复 |
| 3 | `_contract_symbols[new_contract]` | `_symbol_of:1632` 剥数字兜底对小写合约返回 `ta`≠`TA`（CZCE）→ `position('TA')` 返 None → 策略误判空仓后重复开仓 |
| 4 | `_last_prices[new_contract] = new_price` | equity 走 symbol 键回退（旧合约价位）；backwardation 时虚增权益并污染 `update_peak` |
| 5 | 删除 `_last_prices[old_contract]` | 「无活仓仍有活价」；任何 contract-first 取价路径（`BacktestBroker.equity:401`）可读到冻结价静默估值 |

**键归一**：写 `_last_prices` 前统一 `normalize_contract_label`（`parquet_store.py:79`，与 P2-12 同源），避免 `TA/ta` 双键。

## 3. Q3 旧价残留 → 删除，但条件化

- **删 `_last_prices[old_contract]`**；**保留 `_contract_symbols[old_contract]`**（`_symbol_of` 反查与 trades 审计需要，删了也无收益）。
- 删除条件（不变量化）：仅当 `open_positions()` 中不存在 `contract == old_contract` 的非平仓位时删；否则保留（说明该腿未换，删价会让 equity 静默漏算）并记 `WARNING` + 风险事件。
- **迟到成交无冲突**：`drain_late_fills` 只存在于 live runtime（`strategy_live_runtime.py:2013`），live 无 `_last_prices`；回测无迟到成交。trades 审计行自带 `contract` 字段，不依赖 `_last_prices`。

## 4. Q4 与 `_normalize_contract` 的关系 + fail-closed

- 换月成功后 `instruments[symbol].contract == new_contract` ⇒ 主连 bar（`KQ.m@SHFE.rb`/`RBL8`）归一结果 = new_contract，符合预期。
- **失败路径（按序 fail-closed，绝不半更新）**：
  1. `new_contract` 空或 `not is_contract_of(symbol, new_contract)` → **不执行**两腿成交，抛 `StrategyRuntimeError`（回测作业失败可见），旧状态保留。
  2. `get_instrument(symbol, contract=new_contract)` 抛 `KeyError`（symbol 无元数据而非 contract 问题，见 `instrument_registry.py:84-89`）→ 同上；**先 dry-resolve 再成交**，禁止成交后才发现。
  3. `_normalize_contract` 无可用合约（instrument 缺 + `resolve_main_contract` 空）→ 保留原 bar（现有行为不变），但必须 `log(..., 'WARNING')`，禁止静默。
- 顺序：**先解析 → 再成交 → 最后一次性写 5 项状态**（`_apply_roll_state` 单点）。

## 5. Q5 双（三）runtime 覆盖

- **必改**：`strategy_runtime.py`（CODE 回测，唯一使用方 `backtest_service.py:859`、`strategy_backtest.py:133`）。
- **不改，加断言**：`strategy_ir_runtime.py`（symbol 键语义）、`strategy_live_runtime.py`（per-bar 解析 + `ownership.contract`）。各加 1 条「换月后无旧合约缓存」回归，防回归而非修 bug。

## 6. Q6 不变量

- **INV-B4-1**：两腿成交完成后 `instruments[symbol].contract == new_contract`，且 `pipeline._instruments[symbol] is instruments[symbol]`（同一对象）。
- **INV-B4-2**：`_last_prices` 中任何 `is_contract_of(sym,k)` 为真的键 k 都必须有活仓 `contract==k`（symbol 键不受限）。
- **INV-B4-3**：换月当根 equity 无 `|new-old|×qty×multiplier` 量级单根跳变（沿用 `test_backtest_roll.py:379` 口径）。
- **INV-B4-4**：换月后 NEW 单 `contract == new_contract`；CLOSE 单 `contract` 必须等于持仓所在合约；比较前统一 `normalize_contract_label`。
- **INV-B4-5**：状态变更要么 5 项全写、要么 0 项（原子性，禁止部分更新）。

## 7. Q7 影响面与验收

**改动点**：`strategy_runtime.py` `roll_position:622-682`（抽出 `_apply_roll_state`，含预解析与条件删键）、`_normalize_contract:1612-1628`（WARNING + 单向自愈钩子）、`_append:1606-1610`（键归一，行为不变）、新增 `_sync_instrument(symbol, contract)` 供 `:484`/`:671` 共用。

**T0**：`_apply_roll_state` 纯状态单测 4 例（正常换月 / 新旧互换 / 无活仓 / 大写合约）。
**T1**：双合约小样本端到端 3 例——①主连 bar 归一为 new（INV-1）；②换月根 equity 无跳变（INV-3）；③平仓单 contract=new（INV-4）且 `_last_prices` 无旧键（INV-2）。
**T2**：`tests/infrastructure/test_backtest_roll.py`、`tests/application/test_strategy_backtest.py`、`tests/application/test_strategy_live_runtime.py` 定向；随后 R1 + R0 各一次。
**对拍（必需）**：rb 1m 全历史重跑，`roll_count=6 / roll_executed_count=2 / roll_cost=618.869 / roll_basis=135 / +19.1687% / maxDD 11.645%` **逐位 diff 必须为 0**（本批只补状态，不改语义与结果）。

## 8. 批次

**Wave B4-A（单批）**：范围 = 上述 4 处 + 3 个测试文件；依赖：无。流程：本页确认 → 只改本批 → 受影响测试 + R1 + R0 一次 → reviewer 只审本批 diff → 最多 2 轮修复。交付物：代码 diff + 对拍证据 + 测试输出。

## 9. 非目标

不做复权（B-1/路 A）、不做 A 方案（只平旧不换新）、不改策略语义与回测结果预期、不改 live 侧代码、不动 `roll_executor`。

## 10. 为复权批预留的接口

- 「换月状态迁移」收敛为 `_apply_roll_state` 单点：复权批只需在 `_append` 前插价格调整，无需再动状态迁移。
- `_last_prices` 键语义固定为「**活仓**最新价」，复权只改 `bar.close`、不改键与生命周期 → 两批无重叠写点。
- `_normalize_contract` 的「只信真实月份合约」单向自愈，使复权调整价不会反向污染合约解析。
