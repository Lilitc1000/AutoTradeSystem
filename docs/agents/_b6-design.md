# B-6 设计页：换月条件换月（最近信号裁决检查，1 页）

**状态：已实施（c183d71）+ CODE 分支真实触发对拍补证（8716891，CLOSE_ONLY/FLAT/SIGNAL_EXIT 真实事件 rb2510→rb2601）**

**目标一句话**：换月执行时点读**最近一根已收信号 bar** 的策略裁决——持有且与持仓同向 → 原子换月（零空窗）；平仓/反向/裁决缺失 → 只平旧、等下一信号 bar 重开。不用未收线换月 bar 算信号，不重放 CODE `on_bar`。

## 0. 事实基础（以代码为准）

| 事实 | 位置 | 结论 |
|---|---|---|
| 内置路径信号在每根已收 bar 收盘计算，outcome 逐个进 `result.outcomes`，**无常驻裁决状态** | `engine.py:294-334`（step 4/5） | 需新增逐 bar 更新的裁决缓存 |
| 换月先于本根 bar 撮合/信号执行（step 2 在 step 4 前） | `engine.py:280,294` | 换月时刻读到的缓存 = 上一根已收 bar 的裁决，天然无未来函数 |
| CODE 回测 roll 在当根 bar 喂给 runtime **之前**执行 | `strategy_backtest.py:139-176` | 同上；裁决缓存挂 runtime（`on_signal_bar`→`_call_strategy` 之后更新） |
| `roll_position` 返回 int（处理桶数），事件行 status 只有 EXECUTED/SKIPPED_NO_POSITION | `strategy_runtime.py:653`、`strategy_backtest.py:158-172` | 返回值需扩展表达 CLOSE_ONLY 分支 |
| 实盘换月走 RollExecutor（柜台状态机），不经 `strategy_runtime.roll_position` | 全仓 grep 唯一调用点=回测 | 实盘零改动即可达成 Q4 结论 |
| 报告级 `roll_status` 三态：UNAVAILABLE/NOT_APPLICABLE/APPLIED | `runner.py:158-164` | 事件行级已有细分，报告级三态不动 |

## 1. Q 结论

- **Q1 裁决从哪读**：两内核各挂一个**逐已收信号 bar 更新**的裁决缓存 `last_verdict[symbol] = (action, direction, verdict_ts)`，动作枚举 HOLD/EXIT/FLAT。内置：`engine.py` step 5 后按「outcome（EXECUTED 开/平、IGNORED 同向持有）+ 当前持仓」推导写入；CODE：`strategy_runtime.on_signal_bar`/`on_bar` 在 `_call_strategy` 返回 outcomes 后同样推导。推导规则通用：本根产出 EXECUTED 开仓→HOLD(dir)；EXECUTED 平仓→FLAT；无信号且持仓→HOLD(持仓方向)；无信号且空仓→FLAT。**不重算、不重放**——只读上根已收 bar 已得出的结论，内置/CODE 同构。裁决缺失（有仓但缓存无该品种记录，如恢复持仓后尚未过任何信号 bar）→ fail-closed：按 CLOSE_ONLY 执行 + P1 风险事件（rule=RISK_ROLL_VERDICT_MISSING），禁止臆测 HOLD。
- **Q2 判定式**：`verdict.action == HOLD and verdict.direction == position.direction` → EXECUTED 分支；其余（EXIT/FLAT/反向 HOLD/缺失/过期）→ CLOSE_ONLY。**裁决时效**：实现为同品种信号 bar 计数 lag>3 → 视同缺失走 CLOSE_ONLY+P1（`_verdict_seq` 逐 bar 计数，2026-11-27 与实现对齐；lag=3 新鲜、4 过期）。理由：容忍节假日与偶发缺数据，且随周期自适应（周线策略不会被误伤）；会话内缓存逐 bar 更新，正常回测永不触发，仅数据缺口时兜底。
- **Q3 接入点**：内置 `_roll_symbol`（`engine.py:471`）在持仓校验后、force_fill 前问一次裁决 → 分支；CODE `roll_position`（`strategy_runtime.py:653`）在构造 close/open 两单前问一次 → 分支。CLOSE_ONLY 分支：保留平旧腿（`force_fill` close + `_apply_fills` + `cancel_pending`），跳过开新腿；内置需把 `_apply_roll_state` 改为平仓收尾（合约表清理不留新仓）。事件行级 status 新增 **`CLOSE_ONLY`**（不用 SKIPPED_SIGNAL_EXIT——平旧腿实际成交，SKIPPED 会误导对账），reason 区分 `SIGNAL_EXIT`/`VERDICT_MISSING`/`VERDICT_STALE`（实现命名以 VERDICT_MISSING 为准，2026-11-27 同步）。**报告级 `roll_status` 三态不动**（兼容既有消费方），新增计数 `roll_close_only_count`，且 CLOSE_ONLY 不计入 `roll_executed_count`（未完成完整换月）。`roll_position` 返回值改为结果对象（handled/branch），`strategy_backtest.py:146-172` 同步映射行级 status。
- **Q4 实盘不做**：本批实盘保持无条件移仓。理由：RollExecutor 柜台状态机已稳定，换月后策略在下一信号 bar 以新合约持仓自然重估（止损/交叉重算），反向情形一个信号周期内自我纠正；条件化需改 RollExecutor 前置问询 + live 风险事件链路，验证成本高。回测/实盘换月点行为差异（条件 vs 无条件+下一信号点重估）作为**已知近似**记入报告口径（roll_close_only_count 仅回测产生），待回测语义与对拍归因跑稳后立独立批次。
- **Q5 语义交互**：裁决是方向/动作，非价格——与 B-1 复权空间、`roll_adjust=difference|ratio` 切换**零换算**：缓存只存 (action, direction, ts)，无任何价格字段；B-1 保证信号序列换月点连续 → 裁决无跨换月假翻转。持仓方向是合约侧属性，不受复权影响。
- **与 `roll_pause_bars`**：CLOSE_ONLY 后既有 pause 语义保留——重开还须等 pause 结束后的下一信号 bar，两重门取交集（更保守），文档注明。

## 2. 不变量

- INV-B6-1：裁决只来自**已收信号 bar** 的既有结论；换月执行根自身不参与信号计算（无未来函数）。
- INV-B6-2：不重放 CODE `on_bar`——裁决缓存只读不触发用户代码，CODE 状态零双重计数。
- INV-B6-3：裁决缺失/过期一律 fail-closed CLOSE_ONLY + P1 事件，禁止静默按 HOLD 换月。
- INV-B6-4：CLOSE_ONLY 必须完整平旧（成交、记账、pending 撤单、合约状态收尾），不留旧仓残留。
- INV-B6-5：无仓品种换月行为不变（SKIPPED_NO_POSITION 路径零改动）。

## 3. 影响面（4 源 + 2 测试）

`engine.py`（裁决缓存+分支+行级 status）、`strategy_runtime.py`（裁决缓存+分支+返回值）、`strategy_backtest.py`（事件行映射）、`runner.py`（roll_close_only_count 汇总）；测试 `test_backtest_roll.py`、`test_strategy_backtest.py`（新增裁决分支用例）。单批执行：本页确认 → 只改本批 → 受影响测试+R1+R0 → reviewer 只审本批 diff → ≤2 轮修复。

## 4. 验收

- T0：裁决推导单测——EXECUTED 开/平、无信号持仓/空仓四态逐条核对；时效过期（构造 4 周期前旧裁决）→ CLOSE_ONLY。
- T1：①裁决=同向 HOLD → 事件行 EXECUTED，平旧/开新同 bar 成交（零空窗）；②裁决=反向/EXIT → CLOSE_ONLY，下一信号 bar 产出重开信号并成交；③裁决缺失（手工清缓存）→ CLOSE_ONLY + P1 事件落库；④无仓品种 roll 事件行仍为 SKIPPED_NO_POSITION；⑤报告含 roll_close_only_count，roll_status 仍三态、旧消费方不报错。
- 对拍：rb 全历史重跑，`roll_executed_count` 预期 2→可能减少。**归因标准**：每一处 EXECUTED→CLOSE_ONLY 变化必须能对应到该换月事件前一根已收信号 bar 的裁决快照（direction 与持仓反向，或裁决缺失/过期）；差异之外权益与 trade_log 逐位一致，close-only 之后的新开仓差异均可归因到空窗期无持仓。裁决快照随 roll_events 行落盘（verdict_action/verdict_direction/verdict_ts 三字段），归因可审计。

## 5. 非目标

实盘条件换月（Q4 立后续批次）、改换月执行时点（交易日首根）、改 RollExecutor/`_refresh_roll_gate`、改 B-1 复权与 ratio 切换、动 `roll_pause_bars` 既有语义（只叠加）。

## 6. 最大风险

回测与实盘换月点语义出现已知分叉（条件 vs 无条件）：若某品种换月频繁恰逢反向裁决，回测收益与实盘轨迹偏差放大——靠 roll_close_only_count 与裁决快照量化该事件频率，超预期（如 >20% 换月事件触发 close-only）时升级回主 agent 复议实盘条件化优先级。
