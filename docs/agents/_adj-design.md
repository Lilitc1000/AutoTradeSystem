# 路 A 设计页：后复权算信号 + 真实价成交（1 页）

**目标一句话**：三条回测/实盘路径统一「指标序列 = 后复权、成交/账本 = 真实价」，换月点指标连续；复权价永不进入撮合、权益与 roll_cost/basis。

## 0.1 状态更新（2026-11-27）

- **Q1 的默认值决策已更新**：用户拍板 `roll_adjust` 默认改为 **ratio**（对齐 TB 官方结论，提交 728fae1）；difference/none 保留为配置项。原 Q1 论证（点位型指标用 difference）按缩放不变性验证不成立的部分已修正——同段 factor 恒定下 MA 交叉/真实止损/手数逐位不变（rb 对拍 sha 916c9a6b 复核），ratio 对 sizing 无失真
- Q1~Q7 其余结论均已实施（875f461，路 A）；后复权口径铁律见 docs/agents/backend.md
- 平移边界（Q5）以交易日比较实施；夜盘品种换月日夜盘段不平移已实测（720 根差异全落 6 个换月日）

## 0. 事实校正（以代码为准）

| 事实 | 位置 | 结论 |
|---|---|---|
| CODE 回测**已是双序列**：signal_bars 走 `adjust_bars`，execution_bars 原始 | `strategy_backtest.py:74-83` | Q2 的形态 (b) 已存在，问题只剩边界 bug + 防混用断言 |
| `adjust_bars` 平移条件 `event.ts > bar.ts`（时钟比较），event.ts 一律 09:00 | `roll.py:216` + roll_events_validated.json | 夜盘品种换月交易日的**夜盘段（21:00 起，已是新合约）被错误 +gap**，且 09:00 处 adj 序列出现 -gap 人工跳变 → ATR 尖峰（Q5 核心 bug） |
| engine `history` 同时喂指标、prev_close、last_prices/equity | `engine.py:209-216,244,254` | prev_close（平旧价）与 equity 必须原始价 → engine 需拆双 history |
| live 换月门控按 DB ownership 的 rolling_symbols，仅在有持仓时关门 | `strategy_core.py:1214` `_refresh_roll_gate` | 空仓也要平移序列 → **不能**以 roll_executor（搬仓）/门控为触发源 |
| roll 执行时点 = 换月交易日首根 bar（`trading_day_of` + day_first） | `engine.py:192-206` | 复权边界与执行时点必须统一用交易日语义 |

## 1. Q 结论

- **Q1 默认 difference**：MA/ATR 是点位型指标，ATR 点值直接进 sizing（price×qty×multiplier）；difference 保持历史 ATR 点值可比，ratio 会缩放历史点值波动使 sizing 失真。TB 用 ratio 是为收益率类指标连续——差异文档记录。`roll_adjust=difference|ratio|none` 配置保留；ratio 因子 = ∏(new_price/old_price)（`roll.py:236` 现状）。
- **Q2 选 (b) 双序列 + Bar 打标防混用**：`Bar` 增加 `adj: bool = False`（`dtos.py:69`，`dataclasses.replace` 保留其余字段），`adjust_bars` 产物置 True；撮合/账本侧 fail-fast 断言 `not bar.adj`——覆盖 `broker.on_bar_all`、换月平旧 prev_close、`equity(last_prices)` 三处。指标侧不强制（无事件品种 adj=False 合法）。不选 (a)：单 Bar 双价字段最易被偷偷读错侧；不选 (c)：转换散在策略层无法审计。
- **Q3 接入点**：①CODE `strategy_backtest.py:76` 保持双序列（已是），只改 `adjust_bars` 边界 + 补 adj 断言；②内置 `engine.py`：`history` 拆为 raw（prev_close/last_prices/换月执行用）+ adj（喂 `generator.on_bars`/`_atr_of`），换月 `roll_position` 仍吃原始价；③实盘：在 bar 驱动路径（`strategy_core` 每根 bar 处理处，与 `_refresh_roll_gate:1109` 同级调用）按 roll_events 判定「本根 bar 属换月交易日首根」→ 对 CodeLiveRuntime/IrLiveRuntime 已注册历史窗口做**增量平移**（差分 += gap / ratio ×factor），空仓照做；roll_executor 完成与否不影响。B-4 对 live 的「结构性免疫」锁语义更新为：**原始序列不变 + adj 序列换月点连续**。
- **Q4 因子不持久化**：`roll_events_validated.json` 是唯一事实源，adjust 是纯函数——实盘重启时历史从 DB/Parquet 读、因子按全量事件重算（等价于从头 adjust），不做增量持久化；fail-closed：事件文件缺失/该品种无事件 → 不平移 + WARNING 风险事件，禁止静默用原始价装作已复权（沿用 `RollBook.source_present` 分流）。
- **Q5 边界修正（本批必须改）**：平移条件改为 `trading_day_of(bar.ts) < trading_day_of(event.ts)`（与 engine day_first/M-3 同源），夜盘品种换月日 21:00 首根起不再平移；换月根 adj 跳变 = 真实隔夜波动（保留），被抹平的只是合约切换差。平旧价取 raw 前一根 close（engine/CODE 现状已满足，加断言锁死）；`roll.py:160` `within()` docstring 同步更新。
- **Q6 不对齐 IgnoreSwapSignalCalc**：换月两腿是强制执行单，trade_log 逐笔保留 + `roll_events` 事件行已可核对；合并统计会破坏与实盘 trade_log 的对账同构。roll_cost/roll_basis 展示不变（本就只含手续费/basis 记录）。
- **Q7 等手数**：回测跟随实盘等手数（换月平旧/开新同手数，现状一致）；TB 等市值差异记录不采纳（市值口径依赖复权价，与「真实价账本」矛盾）。

## 2. 不变量

- INV-ADJ-1：任何进入撮合/账本/roll_cost 的价格都是真实价（adj=False 断言，违者抛异常）。
- INV-ADJ-2：换月点 adj 序列连续——换月交易日首根起不平移，日盘前历史 += gap（夜盘品种夜盘段不平移）。
- INV-ADJ-3：三路径（内置/CODE/实盘）同一品种同一参数的指标输入序列逐位一致。
- INV-ADJ-4：因子只从 roll_events 重算，不持久化中间因子；事件缺失 fail-closed。

## 3. 影响面与批次

**文件（6 源 + 4 测试）**：`roll.py`（边界+docstring）、`dtos.py`（Bar.adj）、`engine.py`（双 history）、`strategy_backtest.py`（断言）、`strategy_live_runtime.py`（窗口平移）、`processes/strategy_core.py`（触发挂点）；测试：`test_strategy_backtest.py`、`test_backtest_roll.py`、`test_strategy_live_runtime.py`、新增 adjust 边界单测。

**Wave A（单批）**：范围 = 上述全部；流程：本页确认 → 只改本批 → 受影响测试 + R1 + R0 → reviewer 只审本批 diff → ≤2 轮修复。

## 4. 验收

- T0：adjust 边界单测——夜盘品种换月日 21:00 bar 不平移、前一日日盘 bar 平移、ratio 因子逐位核对。
- T1：①换月点 ATR 无 gap 量级尖峰（「48 点」口径）；②三路径同品种同参数指标值一致（INV-3）；③权益与不复权口径差异可归因（复权只改信号，不改成交价/roll_cost）。
- 对拍（重定义）：rb 全历史重跑结果**预期变化**（本批目的）；生成新 baseline sha256，旧 baseline 保留为「不复权参照」；收益差异必须能归因到「换月点指标序列由断续变连续导致的信号变化」——方法：对比新旧实现的 adj 序列 diff（仅换月日夜盘段 ±gap）与由此产生的信号差异清单，差异之外逐位为 0。

## 5. 非目标

不改 A 方案（只平旧）语义、不改换月执行时点（交易日首根）、不合并换月两腿统计、不采纳 TB 等市值、不做前复权、不动 `roll_executor` 状态机与 `_refresh_roll_gate` 门控语义。

## 6. 最大风险

边界语义修正改变了**所有夜盘品种**的复权序列 → 全部策略回测结果变化；必须靠「adj 序列 diff 仅限换月日 + 归因清单」证明无实现 bug，否则不可验收。

## 4.1 对拍闭环（2026-11-27 收尾轮实测归因）

- **全历史 sha 不变是预期**：MA/ATR 比较与止损触发对「同 bar 四价同加 offset」是平移不变量——fast/slow SMA 处于同一常数偏移段时偏移在比较中抵消，信号差异只可能出现在「指标窗口跨换月边界」的 bar（6 边界 × ≤34 根 / 173,474 ≈ 0.1%）。
- **adj 生效证明（spy 实测）**：difference vs none 全历史——止损价在 adj 空间整体偏移 ≈306 点（raw 3434 vs adj 3711，同 ts 同向）；8 个金叉/死叉事件在换月夜盘首小时不同（raw 的 gap 假交叉被 adj 连续序列消除：边界事件 raw 16 vs adj 8），且全部被 R05 组合回撤熔断拒绝 → 52 笔成交与权益逐位一致（sha 916c9a6b，+19.1687%）。
- **720 根差异归因**：旧「时钟口径」vs 新「交易日口径」的 adj 序列差异恰为 720 根 = 6 个换月交易日的夜盘段（约 120 根/日），即本批边界修正的全部作用面。
- **合成用例**：slow=60 窗口跨边界时 SMA60 差值 = gap×20/60 = 16 点（解析确定）、跨根 ATR 换月根分叉（单根 TR raw = gap+2 vs adj = 4）——恒等旁路不可能通过。

## 7. ratio 默认（2026-11-27 收尾轮）

- 默认从 `difference` 切到 **`ratio`**（用户拍板，对齐 TB 官方选择）；`difference`/`none` 仍为合法配置项，difference 覆盖测试全部显式传 `mode="difference"` 保留。
- ratio 同段内 factor 恒定 → MA 交叉/真实止损逐位不变（缩放不变性）；sizing 止损距离必须真实点数：内置 engine sizing ATR 改吃 raw history，CODE `StrategyRuntime._atr` 与 IR `_atr_value` 按当根 bar 的 `Bar.adj_factor`（新增字段，adjust_bars/_adjusted_bar/_shift_bar 维护）折算回 raw。
- 对拍：rb 1m 全历史与 CODE demo 逐位不变（sha 见 data/acceptance/20261127/adj/）；换月日首根 factor 阶跃一次且方向 = new/old。
