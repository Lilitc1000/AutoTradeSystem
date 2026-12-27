# 自动跟踪品种池策略回测审计（2026-12-27）

> **2026-12-27 后续（最新）**：本文 auto 主窗数字基于旧 `canonical-tdx-history-20261227`；切到 `canonical-tdx-history-20261227b` 并统一窗口前 TDX 预热后，auto 四臂 cap40/uncapped 已重跑，最新结果见 `prewindow-tdx-unification-rerun-2026-12-27.md`。本文旧数字仅历史对照。

> 性质：首次对“自动跟踪品种池（rolling universe）+ 既有策略”做正式回测补跑；**in-sample、非 OOS、2026 封存**；主窗 2024-11-11～2025-12-31。首轮 auto 结果被 rolling 回测引擎异常阻断（§4，不能当策略绩效）；**异常已修复并重跑，修复后的有效结果见 §6**。

## 1. 之前有没有测过

没有正式测过。Q-09 的自动跟踪基础设施有大量单测/mock E2E 与 smoke，但唯一 visible 的自动回测是 `RU_SMOKE_AUTO_CODE_20261226` 的 smoke（`bt-824c3566adaf`，结果 −90.70%/DD91.54%），未做价格口径审计，不应作为策略绩效。本轮补跑确认该 smoke 数字可复现，但它反映的是下面的引擎 bug。

## 2. 本次补跑设定

- Canonical：`canonical-tdx-history-20261227`（2645 条）。
- 策略：Box、WM（复用 `stg-ea4d7cf78a57`，S05R3/Box 入场逻辑 + 54 品种元数据），主窗 2024-11-11～2025-12-31，固定 22k/200k、priority=liquidity、1M、sector_cap=1、warmup=120。
- 自动规则：`auto_turnover`，RETAIL，20 交易日，min_avg_turnover_yuan=2,000,000,000（20 亿），after_close / next_trading_day_first_session / exit_only。
- 为与 PIT40（40 品种）可比，回测期间临时把当前用户 `max_symbols_per_instance` 设为 **40**（`member_limit=40`）；结束后已恢复为 10。
- 自动初始 active = **PIT_MAIN as-of 2024-11-08 的同一 40 品种**；区间 member_union 41（新增 ps）、adjustment_count=26、evaluated_days=280。
- S02c/S02ref 另创建了自动变体（`stg-bb7b220e3e6b` / `stg-e74370d8c33b`，54 品种元数据），但在确认引擎 bug 后已取消其回测（未得到有效结果）。

## 3. 本轮观测（仅作引擎异常证据，不可当策略绩效）

| 自动臂 | runs | 回合/成交 | 报告口径净/PF | 报告 DD | 1跳 PF/净 | 保证金拒单 | 同板块最大 |
|---|---:|---:|---:|---:|---:|---:|---:|
| Auto Box | bt-3e5626c03cb5 | 130/260 | −90.70万 / 0.4480 | 91.54% | 0.389 / −96.52万 | 492 | 2（有重叠） |
| Auto WM | bt-9c3a9066bf31 | 136/272 | −87.20万 / 0.4575 | 88.32% | 待分析 | 待分析 | 待分析 |

Auto Box 的报告指标与旧 smoke `bt-824c3566adaf` **逐项完全一致**（−90.6961%、DD91.5445%、130 回合/260 成交、PF0.4480），说明不是旧数据/旧版本偶发。

## 4. 已定位的引擎异常

### 4.1 Entry 成交价用了未来换月复权价，而非 raw 执行价

自动回测的 entry 价格 = raw 价 × **该 entry 之后到窗口末的所有 ratio 换月因子乘积**（即未来信息）；static 同策略、同时间、同符号的 entry 是 raw 执行价。例：

| 品种/时间(UTC) | 原始 1m 对应价 | 自动 entry | 静态 PIT40 entry | 自动/原始 | 后续窗口内换月因子乘积 |
|---|---:|---:|---:|---:|---:|
| ru 2025-02-14 02:30 | 17930 | **19087.093** | 17930 | 1.06454 | (16875/16790)×(15450/14520)×(15200/15270)=1.06454 |
| MA 2025-06-16 02:30 | 2488 | **2653.407** | 2488 | 1.06647 | (2440/2341)×(2116/2068)=1.06647 |
| FG 2025-07-25 02:30 | 1361 | **1727.663** | 1361 | 1.26941 | (1239/1072)×(1039/946)=1.26941 |

- 同一 trade 的 exit 价 auto 与 static 完全相同（ru 17585.56、MA 2460.50、FG 1338.20）；即 entry 在复权空间、exit 在 raw 空间，产生系统性虚假亏损：ru 单笔 auto −90,092 vs static −20,666；MA auto −144,684 vs static −20,629；FG auto −295,995 vs static −17,331。
- 这是 rolling 回测/撮合路径的问题，不是策略逻辑与 PIT 的真实差异；static 主窗结果使用 raw 执行价，不受此 bug 影响。

### 4.2 滚动回测未走 priority batch，板块/排序约束失效

- `rolling_backtest.py` 的 signal 循环只逐个调用 `runtime.on_signal_bar`，没有像 static `MultiPeriodBacktestEngine` 那样在 `allocation_mode=priority` 时收集同时间戳信号并调用 `runtime.on_signal_batch`（`priority_mode` / `on_signal_batch` 在 rolling 代码中无调用）。
- 结果：Auto Box 出现 `max_same_category=2`、sector overlap=yes，保证金拒单 492；而 static 同参数应 max_same_category=1、无重叠。说明 priority 分配与板块上限在 rolling 路径未生效，进一步使 auto 结果不可比。

## 5. 首轮结论与修复前阻断（历史）

- **不能**据本轮说“自动跟踪品种池下策略表现差/好”；当前 auto Box/WM 的数字由 entry 复权价错配 + priority batch 缺失主导，**不是策略绩效**。
- 需要先修 rolling 回测引擎：
  1. CODE entry fill 必须走 raw 执行 bar（与 static 一致），不得把 `adj=True` 信号 bar 价格带入撮合；
  2. rolling signal 循环补充 priority batch / 同时间戳排序与板块/资金约束，与 static 一致；
  3. 增加 parity 回归：同一策略、同一品种池、同一窗口，auto 初始成员=固定 static 池时应能对齐交易/权益（或解释差异），再跑自动跟踪策略绩效。
- 修复并重跑前，自动跟踪品种池无有效策略结论；Q-09 状态应保持 OPEN。
- 产物：`m0/runs/auto_box_main_lim40_*`、`auto_wm_main_lim40_*`、`m0/tdx_res_auto_box_main.json`、`auto_s02*_strategy.json`；自动测试策略已创建（`stg-bb7b220e3e6b`、`stg-e74370d8c33b`），回测已取消；用户 quota 已恢复 10。

---

## 6. 修复与重跑（2026-12-27 16:00 后）

### 6.1 代码修复

`rolling_backtest.py` 的 `run_rolling_code` 补齐两处与 static 引擎不一致之处：

1. **成交价口径**：`StrategyRuntime` 默认 `order_price_type=LIMIT`；static `MultiPeriodBacktestEngine` 会设 `PriceType.MARKET`，rolling 漏设，导致 CODE 以复权信号 bar 的 close 成交（即首轮 entry=raw×未来换月因子）。现按 static 同口径，在 `preserve_order_price_type` 为假时设 `runtime.order_price_type = PriceType.MARKET`，按下一根 raw 执行 bar 的开盘价撮合。
2. **priority batch**：rolling 的 signal 循环改为在 `priority_mode` 下按时间戳收集未暂停信号并调用 `runtime.on_signal_batch`（与 static 相同），恢复 priority 排序、max_positions 与同板块 cap=1；非 priority 仍逐条 `on_signal_bar`。

新增回归测试：

- `test_rolling_code_market_fill_uses_next_raw_open`：信号 bar close 与下一执行 bar open 不同，验证成交价走 raw open（旧 LIMIT 实现会失败）；
- `test_rolling_code_priority_batch_enforces_sector_cap`：priority 下同时间戳 rb/hc 同板块最多开一个（旧逐个处理会同时开）。
- `tests/application/test_rolling_backtest.py` + `tests/processes/test_rolling_backtest_api.py` + `tests/processes/test_rolling_sdk.py`：32 passed；全量 **R0f 4994 passed（406.51s）**；backend ratchet 全绿。

### 6.2 修复后自动跟踪回测结果（主窗 2024-11-11～2025-12-31）

同政策（RETAIL 20d≥20亿，member_limit=40；初始 active=PIT_MAIN40，member_union41，adjustment_count=26），in-sample、非 OOS：

| 臂（auto） | run_id | 回合/成交 | 0跳 PF/净 | 1跳 PF/净 | 2跳 PF/净 | 最大回撤 | Sharpe | 拒单 | 最大并发/同板块/重叠 | 最集中月/品种（1跳） | 去最大月+品种后1跳 | 多/空 1跳 | H1/H2 1跳 | 主窗10项 |
|---|---|---:|---:|---:|---:|---:|---:|---|---|---|---:|---|---|---|
| Box | bt-bdf3b7e13d24 | 228/459 | 1.564 / +136.27万 | **1.455 / +116.33万** | 1.357 / +96.40万 | 17.20% | 2.44 | 7 | 6/1/否 | 2025-12 21.9% / lh 17.1% | +70.92万 | +43.91/+72.42 | +22.65/+93.68 | **10/10 PASS** |
| WM | bt-c3fcd94d3ff2 | 248/499 | 1.309 / +87.86万 | 1.216 / +65.04万 | 1.133 / +42.23万 | 20.24% | 1.75 | 9 | 7/1/否 | 2025-03 28.0% / ao 35.2% | +43.23万 | -0.14/+65.19 | +46.89/+18.16 | **9/10**（LONG 1跳 -0.14万） |
| S02c | bt-bacfb28d1ec8 | 278/559 | 1.511 / +149.10万 | **1.405 / +125.15万** | 1.310 / +101.19万 | 16.23% | 2.47 | 10 | 7/1/否 | 2025-07 28.2% / MA 15.7% | +70.16万 | +43.10/+82.04 | +40.69/+84.46 | **10/10 PASS** |
| S02ref | bt-7704a5d67f36 | 279/561 | 1.520 / +150.46万 | **1.414 / +126.81万** | 1.319 / +103.15万 | 17.81% | 2.39 | 10 | 7/1/否 | 2025-07 27.8% / ao 18.2% | +68.46万 | +46.63/+80.17 | +40.50/+86.31 | **10/10 PASS** |

- 修复后入口价已回到 raw：Auto Box 的 ru 2025-02-14 02:30 成交 17930.00（修复前 19087.09）、MA 2025-06-16 02:30 2488.00（修复前 2653.41）、FG 2025-07-25 02:30 1361.00（修复前 1727.66）；与 static 同策略/同池的 entry 一致。
- 修复后同板块最大=1、无重叠；拒单 7–10（修复前 492）；最大并发 6–7。
- 修复前后对比：Auto Box 1跳 PF 0.389/净 -96.52万/DD91.54% → 1.455/+116.33万/DD17.20%；Auto WM 报告净 -87.20万/DD88.32% → 1跳 PF1.216/+65.04万/DD20.24%。
- 与 static TDX canonical 主窗对照（同 S05R3/S02 入场；static 为固定池）：Box default40 +120.80万/PF1.515/DD22.19%；static PIT40 +92.64万/PF1.366/DD18.09%；static WM +83.75万/PF1.292/DD21.65%；static S02c +113.12万/PF1.369/DD16.66%；static S02ref +114.83万/PF1.381/DD17.82%。自动跟踪主窗在 Box/S02c/S02ref 上并不比固定池差（in-sample），WM 低于 static 且 LONG 方向未过；此前“auto 巨亏”是引擎 bug，不是自动跟踪品种池的真实表现。

### 6.3 边界

- 全部为 **in-sample、主窗、非 OOS**；auto 只有本次重跑，未做随机对照（随机对照未预注册、auto 无 random 入口）；full 窗未跑。
- auto policy 固定为 RETAIL 20d≥20亿、member_limit=40；若用产品默认 quota=10（Top10 市值/成交额截断），结果会不同，需另测。
- 自动策略记录：Box/WM 用既有 `RU_SMOKE_AUTO_CODE_20261226`（`stg-ea4d7cf78a57`）；S02c/S02ref 用本轮新建 `RU_AUTO_S02R2_causal_20261227`（`stg-bb7b220e3e6b`）/`RU_AUTO_S02_ref_20261227`（`stg-e74370d8c33b`）。用户 quota 已恢复 10；worker/容器资源保持不变（10GiB/9216）。
- Q-09 仍 OPEN（随机/OOS/部署验证未完成）；本次修复只解决 rolling CODE 回测与 static 的两处不一致，不能替代预注册晋级流程。

---

## 7. 无成员上限对照（仅规则门槛，2026-12-27 17:00 后）

上一节 §6 的结果是 **有成员上限 `member_limit=40`**（临时 quota=40）：初始 active=PIT_MAIN40，2025-01-24 ps 达标后仍只保留前 40，故 adjustment_count=26、max active=40、member_union=41。**没有测过无上限**，本节补测。

### 7.1 如何表达“没有上限”

- 系统没有“∞”配额值：`max_symbols_per_instance=0` 代表空名单；旧任务缺 `member_limit` 字段（None）才是无上限。
- 本次把创建者 `max_symbols_per_instance` 临时设为 **200**（远大于 RETAIL 候选 54 / 最大合格成员 41），创建任务后恢复为 10；任务冻结 `member_limit=200`，对本次政策等价于**无成员上限、凡满足规则都做**。
- 报告/artifact 核对：`member_limit=200`、`member_union_count=41`、`adjustment_count=17`、`evaluated_days=280`、**max active=41**；与旧无上限 smoke 的 timeline 摘要（union41/17 adjustments/maxactive41）一致，说明 200 未截断任何合格成员（若 cap40 则 adjustment=26、maxactive40）。
- 规则门槛不变：RETAIL、20 交易日、20 日均成交额 ≥20 亿元、after_close / 次日首节 / exit_only；只去掉成员数量上限。

### 7.2 有上限 40 vs 无上限（主窗 2024-11-11～2025-12-31，in-sample）

| 臂 | capped 40：1跳 PF/净，2跳净，DD，10项 | uncapped：run_id | uncapped 1跳 PF/净，2跳净，DD，Sharpe，10项 | 1跳净差（uncapped−capped） |
|---|---|---:|---|---:|
| Box | 1.455 / +116.33万，+96.40万，17.20%，10/10 | bt-35c6db7e9d05 | 1.381 / **+99.93万**，+79.63万，19.29%，2.22，10/10 | **−16.40万** |
| WM | 1.216 / +65.04万，+42.23万，20.24%，9/10（LONG −0.14万） | bt-d2ab66a8bab5 | 1.224 / **+69.15万**，+45.95万，18.80%，1.79，9/10（LONG −2.56万） | **+4.11万** |
| S02c | 1.405 / +125.15万，+101.19万，16.23%，10/10 | bt-27091314c073 | 1.317 / **+101.69万**，+77.48万，16.23%，2.22，10/10 | **−23.46万** |
| S02ref | 1.414 / +126.81万，+103.15万，17.81%，10/10 | bt-f2077ef7afc5 | 1.324 / **+103.35万**，+79.45万，17.81%，2.15，10/10 | **−23.46万** |

- 无上限臂全部：同板块最大=1、无重叠；拒单 Box7 / WM9 / S02c10 / S02ref10；最大并发 6–7；roll 全窗未跑。
- 无上限集中度（1跳）：Box 最集中月2025-12 25.5%、最集中品种 ao 16.7%，去最大月+品种 +61.73万；WM 2025-03 26.4%、ao 33.1%，去集中 +47.33万；S02c 2025-07 34.7%、MA 19.4%，去集中 +46.71万；S02ref 2025-07 34.1%、ao 22.3%，去集中 +45.01万。相比 capped，S02c/S02ref 集中度上升（去集中后明显下降）。
- 方向（1跳 LONG/SHORT 净）：无上限 Box +43.91/+56.01、WM −2.56/+71.70、S02c +43.10/+58.59、S02ref +46.63/+56.72；WM 仍只有 LONG 不过门槛。
- 解读：无上限不是更好。Box/S02c/S02ref 在 cap40 下 1跳净利更高、Box 回撤更低；WM 无上限略好（+4.11万）但仍 9/10。原因是 2025-01-24 后 ps 达标导致 41 个合格，cap40 会剔除一名最低成交额成员并随成交额排名轮换（26 次调整），无上限则全收（17 次调整、max41）；cap40 的收益提升与集中度下降同时出现，但仍是 in-sample 单次比较，不能当因果或 OOS 结论。

### 7.3 边界

- 本次“无上限”= **去掉 member_limit，保留 RETAIL 20d≥20亿规则**；不是“完全不设成交额门槛、全部 RETAIL 59 个都做”。后者是另一个 policy（需另跑并预注册）。
- 所有 capped/uncapped 结果均 main-window、in-sample、无随机对照、无 full 窗/OOS；不能作为晋级/OOS 或实盘收益预期。
- quota 测试后恢复 10；无上限臂用 `member_limit=200` 仅作本次等价实现，不改变产品默认（默认 quota=10）。
