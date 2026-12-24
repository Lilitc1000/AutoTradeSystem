# 结构性补全路线图（2026-12-19）

> **历史归档（2026-12-24）**：本文属旧 4×2M / 30 品种 / 分段窗口口径，已被 `docs/research/realistic-single-account-protocol.md` 取代；不用于当前判读、门槛或基线。文中指向已删除研究日志的链接不再维护，请查 Git 历史（`git log -- docs/research`）；数据边界/方法教训仍可参考 `docs/research/archive/README.md`。

> 状态：**方案/执行中**（2026-12-20 用户确认先回测找策略）；S-01 已 FAIL（`s01-2r-pressure-tp.md` §7；WM PF 1.080、1 跳 0.998 仍略负、空头/早段负）；S-02 旧样本 near-miss FAIL（PF 1.217/1 跳 1.126，但 p=.068/CI 跨 1、2022-12 预热无交易、B2 负），S-02-A 2025 复现亦 FAIL（PF 1.110/1.140、净利下降、p=.43/.35、CI 跨 1、B2 再负）；均未读 2024Q4/2026、未调参。依据 2025 机械探针、2022-12～2024-10 旧样本（换月补全后 §7）以及对 CODE SDK/回测/实盘/数据库的代码核对整理。
> 关联：`docs/research/archive/2025-pdf-alignment-probe.md`、`docs/research/archive/2022-2024-pdf-v2-robustness.md` §7、`docs/agents/quant.md`、`docs/backlog.md` §5 Q-01/Q-02/Q-04。
> 目标：把“若继续 PDF，就做结构性 v3”从一句愿望拆成**可逐项验证、可控成本、不会把基础代码和策略猜测混在一起**的执行顺序。

## 0. 先给结论

1. **不要一上来做左侧交易/整套 v3。** 左侧入场需要对 CODE/回测/实盘/DB 的订单生命周期做跨层改造，成本最高；在还没有证明“结构性选择条件提高了净胜率”前先改它，等于用基础设施投入替代假设检验。
2. **先做不需要改基础代码的结构性假设**：2R 压力位全仓止盈 → day/均线/量能过滤 → 新增形态（头肩/趋势线/三角形）→ 筹码/区间近似。每轮只动一个主变量，先预注册再跑，失败就记录，不再调 TP/SL/room/seed/品种。
3. **只有某个已冻结的假设明确要求“跨 bar 挂单”或“部分退出”时，才启动基础代码**：
   - 需要分批/减仓 → **B-01 部分平仓**（2026-12-19 第一版已落地 CODE `ctx.close(lots=N)` + IR `CLOSE.lots`；复用已有 B-020 保护单缩量/后端部分平仓基础）；
   - 有明确的左侧限价假设 → **B-02 resting entry**：P1（CODE 回测 LIMIT + TTL + cancel + 观测）已落地；P2a（intent 持久化字段 + 恢复基础）与 P2b（LIVE/SIM 接线）已落地，P2c 事件时间线展示、活动 resting 只读 API 与实例面板 resting 列表已补，LIVE 报告/soak 待做；不把 STOP、改单、多腿 OCO 一次塞进来；
   - 加仓/单账户资金管理/30 品种 1m 单次/逐笔盘口分别作为独立能力，不能当第一批结构补全的前置条件。
4. **数据与样本现状决定了验证顺序**：2025 和换月补全后的 2022-12～2024-10 都已经被看过；真正未看的是 **2024Q4**（2024-10-21～2024-12-31）和封存的 **2026**。任何新结构性探索在 2025/旧样本上都只能算探索性；2024Q4 只做预注册后的 sanity，2026 必须等用户单独授权。
5. 旧样本换月补全后的结果反而是**更弱的 FAIL**（WM PF 1.0513/+166.6 万、Box PF 0.9836/-40.5 万；1 跳/边均负；2022-12～2023-07 前段由正转负）。因此结构性补全的定位是**继续检验“PDF 的选择条件是否产生净胜率优势”**，不是给一个已知 edge 补最后一块拼图。

## 1. 已确认的事实基线

### 1.1 数据

- TDX 1m 历史最早 2022-12-05（2022-12-02 21:00）；研究池 30 品种 2022-12-05 仅 19 个有 1m，2023-07 起 23、2023-08 起 26、2023-09-15 起 27，**全 30 品种自 2024-03-18 才齐**。
- 1m/派生数据来自 TDX，**没有持仓量 OI 字段**；day OI 早段也大量缺失。OI 只能作为有源区间的辅助过滤，不能写成 2022-12 起全样本的硬条件。
- 没有历史逐笔、盘口/L2、成交队列。任何“盘口择优/云止损/筹码分布”只能做 1m OHLCV 代理，必须明确标注为代理，不能声称精确复刻 PDF。
- 换月数据已补全：`main_contract_history` 1500 天（2020-10-19→2026-12-21，86 品种）；`roll_events_validated` 2659 条（2612 verified / 47 unverified）；研究池 857 条全部 verified，2022-12-05～2023-07-13 研究池 71 条全部 verified。旧样本 §7 已按此重跑，2026 未读取。
- 分钟周期（30m/15m/5m/1m）最早均为 2022-12-02 21:00，**更早年份没有 30m/1m 历史**；day 数据已有 2015-01-05 起（以 rb 实测；各品种从上市日起），可用于更早的日线过滤/日线级问题，但不能替代分钟触发与 1m 执行。若结构性 v3 要覆盖 2019–2024 的 30m+5m 形态，需要另补更早分钟源；否则只能做 day 级问题或限制在 2022-12 起。

### 1.2 CODE/SDK 与回测/实盘边界

- `strategy_sdk.CodeContext.open()` 只有 `symbol/direction/lots/stop_loss/take_profit/reason`；没有 order type、限价、触价、TTL、挂单/撤改单参数。
- `ctx.close(symbol, scope="rule")` 没有数量，语义是**全平本规则持仓**；`ctx.cancel()` 只取消本规则 `PENDING` intent，不是交易所 resting order。
- `ctx.update_protective(kind, trigger_price, quantity)` 只能改本实例**已存在且仍 ARMED** 的 STOP_LOSS/TAKE_PROFIT 腿；不能新建保护腿、不能改方向/合约/OCO 分组。`ctx.open` 时预设的单腿 SL/TP 和 bar 级 `update_protective` 已可用于策略层。
- CODE 回测默认 `next_open`：信号 bar 收盘 → 下一根执行 bar 开盘 MARKET ± 滑点；`INTENT` 只活到紧邻下一根执行 bar，**没有 TTL/跨 bar 等待**。`BacktestBroker` 已有 LIMIT 价格穿越撮合的原语，但 CODE 链路当前不走这条路径；没有 STOP 入场单。
- 实盘 CODE 已有 LIMIT 下单通道，但目前是信号收盘的一次性追价/意图，不是可由策略撤改、跨 bar 存活的 resting order；CTP 的挂单/撤改/成交回报/重启恢复需要单独核对和补齐。
- ownership 为单品种单规则活动仓位（`stack=false`），不支持同向加仓/金字塔；研究侧当前是 4 批独立 2M，不是 PDF 的单账户 2M/10 仓/年度重置/跌破 60 万加金。后端已有 B-020“部分平仓后保护单数量联动”，但 CODE SDK/回测/实盘意图没有暴露部分平仓。
- 规模：30 品种 × 1m 单次全年仍超约 3GB 内存（Q-04）；目前 30 品种 5m 单次可跑、8 品种 1m 可跑；22 个月旧样本更大。需要 1m 全量时优先按品种/时间分批，而不是先做内存优化。

## 2. 全量路线总表

| ID | 事项 | 需改基础代码 | 当前能力/前置 | 建议优先级 |
|---|---|---|---|---|
| S-01 | 2R 后压力位**全仓**止盈 | **否** | `ctx.open(take_profit)` + `ctx.update_protective`；`ctx.close` 整仓；5m 即可 | **P0 先做** |
| S-02 | day/均线/量能过滤（OI 视数据可用性） | **否** | `ctx.bars(symbol, "day")` + 标准库；OI 不可全时段 | **P0 先做** |
| S-03 | 新增形态：头肩/趋势线/三角形等 | **否** | 30m/5m OHLC + 标准库；需把“形状”写成固定算法，不能人工/模糊判断 | P1（一次一类） |
| S-04 | 筹码密集区/30–35% 区间/盘口择优 | **否**（代理）/ 真要盘口则需基础+数据 | 1m 成交量价分布近似；无 L2；1m 部分品种 2024-03-18 才齐 | P1/P2 |
| B-01 | 分批止盈/部分平仓 | **是** | **2026-12-19 第一版已落地（CODE + IR）**：`ctx.close(lots=N)`、回测/`LIVE`/`SIM`、保护单缩量；IR `CLOSE.lots` 可选部分平仓 | 已可用；策略层仍先测 S-01/S-02 |
| B-02 | 左侧限价/触价入场、TTL、撤单 | **是** | **2026-12-19 P1 已落地（CODE 回测）**：`open_limit`/`cancel_order`、TTL、撤单、换月撤单、成交后保护单、`ctx.orders`/报告观测；**P2a 已落地**：`strategy_order_intents` resting 字段/迁移/持久化/恢复；**P2b 已落地**：LIVE/SIM 接受 resting、用户限价提交、TTL tick、CANCEL outbox、换月/DRAINING 撤单、`ctx.orders`；P2c 收尾待做（报告/API/UI/soak） | P1+P2a+P2b 可用；P2c 待后续 |
| B-03 | 加仓/金字塔 | **是** | ownership `stack=false`；需账本、保证金、保护单、风控改造 | P2，暂缓 |
| B-04 | 单账户 2M/10 仓、年度重置、60 万加金 | **是** | 当前 4×2M 近似；不是 edge，是资金管理/报告保真 | P2，有候选后再做 |
| B-05 | 30 品种 × 1m 单次 | **否（语义）/**是（性能） | 1m 执行已支持；内存/样本长度超限 | P2，有 1m 假设后再做 |
| B-06 | 逐笔/盘口触价、真实队列、tick 云止损 | **是 + 需数据** | 历史逐笔/盘口不可得 | **不做真实承诺**；仅 1m 代理 |

## 3. Wave 1：先做不改基础代码的假设（P0）

### S-01 2R 压力位全仓止盈（首推）

- **要验证的问题**：把“固定 3.2R 上限”改成“到 2R 后若遇到客观压力位就全仓止盈”，能否提高净胜率/期望，而不只是把赢家截短？
- **可用能力**：`ctx.open(stop_loss=..., take_profit=...)` 建立初始单腿保护；`ctx.update_protective("TAKE_PROFIT", trigger_price=压力价)` 修改已有 ARMED 腿；或 `ctx.close()` 下一执行 bar 全平。两者都不需要新代码。注意 `update_protective` 不能新建腿，所以初始 `take_profit` 必须先存在。
- **建议的原型定义（须在预注册中冻结 N/ATR/tolerance，不能跑后改）**：
  - 压力位：信号周期最近 80 根摆动高/低点，或 1m/5m 成交量价分布的上/下沿；定义要可计算、无未来函数；
  - 触发：浮盈达到 2R 后，若压力位距离当前价 ≤ 0.5R，则把该腿的 TP 调到压力价（或下根 bar 全平）；若压力位更远，保持原 v2 的 3.2R/保本/锁利条；
  - 对比基线：冻结 v2（3.2R + 1R 保本 + 2.6R 锁 2R）；一次只测“2R 压力全仓止盈”一个变量。
- **先做 5m 执行**；若通过预注册门槛，再考虑 1m 执行近似。**不改基础代码。**
- **接受标准**：沿用 §1 门槛：PF≥1.2、1 跳/边后 PF≥1.0、t p<0.05、PF bootstrap CI 下限>1、剔除最大月/品种后仍>1.1、多空/子段不靠单一来源；同时看净胜率、TP/BE/SL 分布和全场次数。达不到就记为 FAIL，不调 N/阈值。

### S-02 day/均线/量能过滤（与 S-01 分开测，别同时加）

- **要验证的问题**：PDF 的人工“选机会”是否大部分可由 day 趋势/均线/量能过滤代理；净胜率能否从 31.7% 向 34%+ 靠近？
- **实现**：`ctx.bars(symbol, "day", n)` 取日线；MA20/斜率、ATR、量比、前高/前低等用标准库算；作为 `on_bar` 的开关，不触发额外信号。若使用 day 数据，需处理 day bar 的 bar_close_ts 与防前视（只读已收 day）；预热不足时不交易。
- **OI**：先做**不带 OI** 的 day/均线/量能版；OI 另做数据可用性核对后，只在实际有源区间/品种上作为单独假设，不能把 TDX 缺失当 0。
- **接受标准**：与同基线相比，净胜率、PF、成本后、集中度、多空/子段均要报告；若只减少交易次数但 PF 不升，不能算“选择条件有效”。

### S-03 新增形态（头肩、趋势线、三角形；一次一类）

- **核心难点不是代码，而是把形态写成无歧义规则**：pivot 窗口、左右肩高度/时间容差、颈线斜率、突破确认、失效条件都必须固定；不能“看上去像头肩”。建议先写一个可计算的 pivot/zigzag 定义，再在其上识别头肩底（左肩-头-右肩+颈线），不要一次上 3 类。
- **实现**：只用 30m 信号 + 5m/1m 执行；标准库；与 S-01/S-02 组合时先测单形态增量，避免“形态+filter+新退出”一锅端，否则无法归因。
- **接受标准**：除通用门槛外，要求每类形态有足够独立回合（不只靠 1–2 个品种/月份），报告原始形态触发数、被风控拒绝数、实际成交数；避免样本内精挑参数。
- **数据范围**：30m/5m/1m 从 2022-12 起；更早年份只有 day（2015-01-05 起），不能假装已做 2019–2024 的 30m 形态。

### S-04 筹码密集区回踩 / 30–35% 区间 / 盘口择时（明确只能代理）

- **能不能做**：可以用 1m/5m 成交量价分布（volume profile）近似“筹码密集区”，定义 2R 后价格回到密集区上/下沿的止盈或回踩入场；但**没有逐笔/盘口，不能验证“盘口择优/真实挂单队列”**。
- **30–35%**：既有 v2 的 2.6R→+2R 锁利是近似；若要做 30–35% 浮盈带/22% 回撤带，用现有 `update_protective` 做 bar 级规则即可（策略层），但 1m 级别真实盘中触发仍需 1m 执行近似；不要声称是真 tick/盘口。
- **成本约束**：筹码/1m 特征需要 1m 或大量 5m 数据；先选 8 品种 1m 或 30 品种 5m 代理，不全量跑 30×1m；1m 数据 2024-03-18 才齐，之前无法全品种。
- **优先级**：放在 S-01/S-02/S-03 之后；如果 S-01/S-02 都没有增量，不要先做最贵的筹码/盘口代理。

## 4. Wave 2：需要改基础代码的能力

> 原则：这些是**能力建设**，不是策略结论的替代品。先有明确的预注册假设，再按最小切口实现；不要同时改 SDK、回测、实盘和 DB。

### B-01 分批止盈/部分平仓（2026-12-19 第一版已落地：CODE `ctx.close(lots=N)` + IR `CLOSE.lots`）

**为什么需要**：`ctx.close` 无数量 → CODE runtime 的 CLOSE 全平；现有后端 B-020 的部分平仓后保护单数量联动只在手工/保护单路径，没有 CODE 的 SDK/回测入口。若 S-01/S-03 的假设需要“2R 先减 1/2、剩余移动止损”，就必须补。

**建议最小设计**：

- SDK：新增显式 `ctx.reduce_position(symbol, lots=..., reason="")`（名字可定），或让 `ctx.close(..., lots=...)` 支持手数；**只接受正整数手数或全平**，不接受模糊比例；`lots > 可平` 明确拒绝，不能静默夹到 0/全平。
- `IntentAction`/父进程：`CLOSE` 增加数量字段；runtime 将部分平仓映射为“平今/平昨按既定顺序的小计数量”，复用 broker 的平仓记账/手续费口径；保持 `scope="rule"`、ownership 只能平本规则。
- 后端实盘：复用已有部分平仓/保护单缩量同步（B-020），补 CODE 意图→订单/成交→保护单数量的链路；处理部分成交、拒单、撤单、重启与对账。
- 回测：回合统计要如实反映部分退出后的剩余仓位与后续保护单；不能把“减仓”记成新开仓或把保护单数量留大。
- 测试矩阵：0/负数/超量/全平；减仓后保护单数量同步；部分成交/拒单；换月时“先撤挂单再平仓”的顺序；重启幂等；旧的全平路径与既有测试零回归。
- 不作为 Wave 1 前提；先看 S-01 是否真的需要分批。若 PDF 的原文并没有明确分批、只是“2R 后看压力”，可以先只做 S-01，不急着改 B-01。

**2026-12-19 已落地第一版（CODE；IR 随后补齐可选 `CLOSE.lots`）**：

- SDK：`ctx.close(symbol, lots=N)`，`lots` 省略/None=全平；只接受正整数，`"risk"`/bool/小数/负数运行时与常量 AST 都拒绝；内部映射现有 `IntentAction.quantity`，worker payload 不需新增字段。
- 回测：`Signal.close_lots` → `SignalPipeline._emit_close` 只平 N 手；超过可平返回 `REJECTED`（不截断）；SHFE 混合今昨的全平与部分平仓统一先平昨再平今；部分成交后本地 STOP_LOSS/TAKE_PROFIT 数量按剩余持仓缩量（只缩不增）。
- LIVE/SIM：`ownership.remaining_qty` 校验：超过剩余量 → `INTENT_REJECTED:QUANTITY_EXCEEDS_POSITION`；部分平仓 intent `quantity_mode=FIXED`、`requested_lots=N`，恰好等于剩余量时 `ALL`；SHFE 使用既有 `split_close_plans_for_intent`，成交后由 B-020 缩保护单。PENDING 镜像保留 `close_lots`，执行时不退化为全平。
- 测试：SDK 运行时/AST、回测（仓位/保护单缩量/超量拒绝）、live CODE（部分 intent/ownership/全部释放/超量拒绝）及 worker quantity 解析/ pending 保持。
- **IR 部分平仓（2026-12-19 补齐）**：IR `CLOSE` 动作可选 `lots=正整数`（只平本规则 ownership 的指定手数；省略=全平；超 remaining_qty 写 `INTENT_REJECTED:QUANTITY_EXCEEDS_POSITION` 且不改变 ownership）；回测/实盘 IR 共用 `IrRuntime` 动作与 ownership 路径；不做反向开仓/加仓。
- **未做/已知边界**：不支持加仓（`stack=false`）；SHFE 混合今昨的全平与部分平仓已统一为先平昨再平今（与实盘 `split_close_plans`、人工平仓、换月拆单一致），旧的全平先平今回测口径已移除；未改变部分成交/保护单的其他既有语义。

### B-02 左侧 resting entry（限价/触价入场 + TTL + 撤单）

**为什么必须改**：left-side 不是“在低点买”的模糊概念；可回测的左侧需要：价格在信号 bar 收盘前已知 → 挂 LIMIT/STOP → 后续 bar 成交 → TTL 失效/撤单 → 成交后保护单 → 换月撤单。当前 `ctx.open` 没有价格/类型/TTL，CODE 默认 next_open 没有跨 bar 等待；只改策略代码会引入前视或退化成右侧。

**建议的最小切口（v1）**：

- 只做 **LIMIT resting entry**（先不做 STOP/STOP_LIMIT）；新增 `ctx.open_limit(symbol, direction, price, lots="risk", stop_loss=..., take_profit=..., ttl_bars=N, reason="")`，以及 `ctx.cancel_order(order_id)` 与 `ctx.orders` 中的 resting 状态；默认 `ctx.open` 的 next_open 语义**保持不变**，不能悄悄改变既有策略结果。
- `IntentAction`/协议：增加显式 order type、limit price、TTL/expire bar、client order id；TTL 用交易日计数，不依赖自然时间；不可变限制、不可同时重复下同方向同品种多张单（v1 限一单/规则）。
- 回测：`BacktestBroker` 已有 LIMIT 撮合原语，需要接入 CODE 执行循环并补：
  - 限价买单：bar low ≤ limit 才可能成交；开盘跳空低于 limit 时按 open（更优）成交；无 low ≤ limit 不成交；
  - 保守假设：不假设排队优先/部分成交（回测按全成或全不成，并明确记录）；若 bar 内先触发止损/保护单，顺序必须有固定规则；无法从 OHLC 判定时用最保守解释并在文档披露；
  - TTL：挂单存活 N 根执行 bar，到期撤销；换月/样本结束/策略 close 时撤单；成交后原子创建保护单与 ownership；撤单后 intent 状态终态；
  - 禁止用“信号 bar 的 low”在收盘后反推成交（前视）；只能从挂单之后的执行 bar 开始撮合。
- 实盘：核实/扩展 trade_gateway 的 LIMIT 下单、订单状态回报、撤单、部分成交、拒单、对账与重启恢复；CTP 支持限价单，但“策略可撤改 resting order”不是现有一次性 LIMIT 意图；若是本地条件单（STOP 类）还需本地触发与 fail-closed，v1 不做 STOP。
- 数据模型：`strategy_order_intents`/订单表需要 order_type、limit_price、expire、exchange_order_id、状态流转、撤单原因；migration + API/报告；审计/重启幂等。
- 契约与测试：更新 `docs/features/strategy-ir-and-runtime.md` 的 INV-EX（保留既有 next_open 不变；新能力单独定义）；SDK AST/静态校验、dry-run、回测 fill matrix（未触价/跳空/恰好触价/TTL/撤单/换月/成交后保护/拒单/部分成交）、实盘仿真（不接真钱）通过前不对实盘开放；IR/PLAN 是否跟进单独决策。
- **工作量判断：L（跨 SDK/runtime/回测/实盘/DB/测试/文档）**。不要把它当 Wave 1 的前置；只有预注册的 left-side 假设（例如头肩底右肩限价、TTL=2–3 根、跳空/成交保守假设）明确后才启动。

**2026-12-19 P1 已落地（CODE 回测）；P2a/P2b 见下（LIVE/SIM 已接线）**：

- SDK：`ctx.open_limit(symbol, direction, *, price, ttl_bars, lots="risk", stop_loss=None, take_profit=None, client_order_id=None, reason="") -> str`；`ctx.cancel_order(client_order_id)`。
  `IntentAction` 增加 `OPEN_LIMIT` / `CANCEL_ORDER` 动作与 `limit_price`/`ttl_bars`/`client_order_id`；AST 校验常量参数；client_order_id ≤32、实例内不可复用。
- 回测 `strategy_runtime_resting.py`（挂到 `StrategyRuntime`）：信号 bar 收盘后入队；**`on_bar` 必须在 `broker.on_bar` 之后才 flush 挂单**，多周期 `on_signal_bar` 挂单到下一执行 bar 才可成交（防同 bar 前视）；复用 `BacktestBroker` 的 LIMIT 撮合（买低≤limit、卖高≥limit，按限价成交；不假设排队/部分成交，跳空不改善，属保守假设）。
  TTL 按执行 bar 数：`ttl_bars=1` 只在下一执行 bar 可成交，该 bar 收盘未成即撤；`ctx.cancel_order` 可在提交前后撤单（只影响本实例）；换月前清本品种旧 resting，再走既有 `cancel_pending`；成交后走既有 `_apply_fills → _protect_from_fill` 建保护单，B-01 部分平仓缩量继续适用。样本结束未成交的挂单由 TTL 到期/无后续 bar 自然留作未成交；`ctx.orders` 可查看排队/活动 resting 挂单（status=`PENDING_SUBMIT`/`RESTING`），报告 `config["resting"]` 记录 queued/submitted/filled/expired/cancelled/cancelled_by_roll/rejected/active_at_end。
- LIVE/SIM：P1 阶段 worker/父进程已透传新字段，`_handle_requests` 曾显式 `RESTING_ENTRY_LIVE_UNSUPPORTED` 拒绝；**P2b 已替换为接受 OPEN_LIMIT/CANCEL_ORDER**（见下，扩展现有 intent 表，不建新表）。
- 未做/边界：STOP/STOP_LIMIT、改单、多挂单、IR；历史已终态 resting 不保留在回测 `ctx.orders`（只显示当前活动/排队），回测报告只给生命周期计数不含逐笔 resting 时间线；不改变原有 `ctx.open`/next_open/全平/部分平仓/roll/B-020 语义；未启动策略回测、未读 2024Q4/2026。LIVE/SIM 见 P2b。

**2026-12-19 P2a 已落地（持久化 + 恢复基础；LIVE/SIM 接线见 P2b）**：决策与契约见 `docs/research/b02-resting-entry-p2-adr.md`。
- 扩展现有 `strategy_order_intents`（不另建新表）：迁移 `b1c2d3e4f5a6` 增加 `order_kind/limit_price/ttl_bars/ttl_remaining/client_order_id/cancel_requested_at` 与 CHECK、client id 部分唯一索引；`LiveIntent`/`persist_intents` 透传并在活动态更新、终态冻结；旧行默认 `NEXT_OPEN`。
- 恢复：PENDING resting 走 `RESTART_DROPPED` 不复活；已挂/UNKNOWN 走既有订单投影判定并在活动单/缺投影时写 CANCEL outbox + UNKNOWN；已成交按既有 `_recover_ownership_delta` 重建 ownership；迁移降级在存在 resting 数据时 fail-closed。

**2026-12-19 P2b 已落地（LIVE/SIM 接线；P2c 收尾待做）**：
- `_handle_requests` 接受 `OPEN_LIMIT`（以 limit_price 为 sizing/保护价基准，client id 唯一、active/open/ownership/recovering/draining 校验不变）与 `CANCEL_ORDER`；PENDING 撤单直接终态，已挂/UNKNOWN 写 `cancel_requested_at`。
- `LiveIntentBook` resting 创建/提交/续挂/TTL；`execution_window`/`_publish_live_intents` 用用户限价（非 bar.open/CTP 追价）；`tick_resting` 每根执行 bar 开始扣 TTL（首次提交 bar 不扣），归零写 `RESTING_EXPIRED`+cancel 请求但仍保持 EXECUTING 等订单终态。
- 父进程 `_apply_resting_cancels` 将撤单请求写 `order_outbox` CANCEL（幂等；缺 orders 行/已终态保持活动并重试）；DRAINING/换月对活动 resting 写撤单请求；`ctx.orders` LIVE/SIM 返回 `OPEN_LIMIT` 及 limit/ttl/client/order_id。
- P2c 进展：前端事件时间线已支持 `INTENT_EXECUTING`/`RESTING_CANCEL_REQUESTED`/`RESTING_EXPIRED` 标签/分类/筛选/摘要（现有 events API）；新增只读 `GET /api/strategies/instances/{instance_id}/resting-orders` 返回活动 resting（limit/ttl/remaining/client/order_ids/cancel_requested_at；owner/admin 鉴权）；`InstanceStatePanel` 新增“活动限价挂单”面板（随状态刷新/5s 轮询）；未做：LIVE 报告/soak；对账复核沿用既有 5s 监控/恢复链；部分成交/迟到成交/保护单沿用既有回报链路；TQ 回退且 CTP 报价不可用时仍按既有 OPEN 规则 fail-closed 取消本轮。

### B-03 加仓/金字塔：P2

ownership `stack=false`，同品种同方向已有活动仓位时不允许加仓。若做，需要：多笔成交/平均成本、保证金/可用资金、加仓后的保护单数量与止损价、risk 限制、报告与实盘对账；不是当前结构补全的第一步。**在单个方向/退出规则没有 edge 前，不建议做。**

### B-04 单账户 2M/10 仓、年度重置、60 万加金：P2

当前研究是 4 批 × 2M 独立账户，与 PDF 单账户/10 仓/年度重置/跌破 60 万追加 100 万不同。这影响回撤、复利和年度收益表观，但**不是 edge 来源**；此前已确认资金管理只是放大器。建议在出现候选 edge 后再建账户级引擎/报告（并且实盘不得自动加金扛亏，加金必须用户授权）；当前研究继续披露 “4×2M 独立批次” 限制。

### B-05 30 品种 × 1m / 更长样本的性能：P2

30 品种 1m 单次全年内存超限（Q-04）；旧样本 22 个月更大。替代：按品种/时间分批（8 品种 1m 已可跑）、5m 先验、或后续做性能优化。**不要先为了全量 1m 改引擎**，先证明 1m 假设在可跑子集有价值。

### B-06 tick/盘口/真实队列：不做真实承诺

历史逐笔/L2/盘口不可得。可以做 1m OHLCV 的保守近似（成交价/触发价/成本压力），但不能声称验证了 PDF 的“盘口择优/真实云止损”。如果未来有逐笔/盘口数据，再单独立项；当前把资源放在可检验的 5m/1m 代理上。

## 5. 预注册与数据切分（所有结构性假设共用）

1. **先写假设，再运行**：每轮写清：入场/出场/仓位/风控；固定参数、品种池、执行周期；没有“看起来”“大致”的模糊词；冻结后不因结果调参。
2. **数据身份**：
   - 2025：原开发/验证段，已看过；新结构性假设只能算探索（exploratory），用于选方向；
   - 2022-12-05～2024-10-18：换月补全后已重跑并看过（§7），同样是“已见”样本，不能再称干净 OOS；
   - **2024Q4（2024-10-21～2024-12-31）**：尚未触碰；只在预注册 gate 通过后做 sanity；
   - **2026**：封存，只有用户明确授权后一次性 OOS；任何中间探索不得读取。
3. **一次一个主变量**：以冻结 v2 或上一阶段为基线；先测单因素增量，再看组合；组合不过不能反推单因素；不要把所有结构项打包跑“v3”后无法归因。
4. **指标**：净胜率（PDF 自报 36.5% vs 机械 31.7% 是核心）、PF、1 跳/边后 PF/净收益、t/p、bootstrap PF CI、剔除最大月/最大品种、子段/多空、TP/BE/SL 分布、年笔数/频率；不以总收益单指标判定。门槛沿用此前：绝对 PF≥1.2、1 跳/边 PF≥1.0、t p<0.05、PF CI 下限>1、集中度/子段/方向通过。
5. **失败处理**：FAIL 就归档为该假设的负面证据；不进入参数网格，不因 2024Q4/2026 的观感改门槛；同一数据反复调参属于隐式过拟合。
6. **样本/数据披露**：30m/1m 2022-12 起、1m 2024-03-18 才全 30；day 2015 起；TDX 无 OI；无盘口；换月数据已补但 2020-10 前无映射；更早年份无分钟数据。

## 6. 建议的下一步顺序（等用户确认）

**推荐路径 A（低成本先探路）**：
1. 写 S-01（2R 压力全仓止盈）预注册与 CODE 策略；5m、冻结 v2 参数、旧样本/2025 作为探索集，不改基础代码；**2026-12-20：S-01 FAIL；S-02 已独立预注册并 near-miss FAIL（`s02-day-volume-filter.md` §7；旧样本 8 批全部 SUCCEEDED；PF 1.217/1 跳 1.126，但 p=.068/CI 跨 1/B2 负/2022-12 预热无交易；不调参）；S-02-A 2025 已见段复现 FAIL（`s02-day-volume-filter.md` §9；WM PF 1.110、净 -43.8 万 vs baseline；CI 跨 1、B2 再负）；回测预热数据（`warmup_bars`，2026-12-20）已补：CODE 回测 `start_date` 前历史可 preload 至 `ctx.bars`，不触发 on_bar/成交；S-03a 头肩底/顶已跑完并 FAIL（`s03-head-shoulders.md` §7；886 回合/30 品种/23 月，PF 0.936、净 -73.97 万、1 跳 0.865、空头 831、剔月/品种 0.87–0.90）；12 批正式全 SUCCEEDED + 4 批实现失败轮已披露；不调参；S-03b 对称三角形已跑完：严格 FAIL 但为探索性正向线索（`s03b-symmetric-triangle.md` §7；238 回合，PF 1.137、1 跳 1.054 正、2 跳 0.980；相对 baseline WM PF/1 跳更高；但 p=.563/CI 跨 1/剔除月品种 0.96–1.02/多头与 2024 负）；S-03b-A 2025 复现 FAIL（`s03b-symmetric-triangle.md` §9；127 回合，PF 0.707、净 -48.1 万、1 跳 0.654、多头/空头均负、B1/B4 大亏）；旧样本正向线索不稳健，S-03b 系列归档 FAIL；S-03c 单条斜率趋势线突破已跑完 FAIL（`s03c-trendline-breakout.md` §7；1497 回合，PF 1.025、净 +47.0 万、1 跳 0.947、2 跳 0.877；相对 baseline WM 无增量；2024/pre-roll/full-30 负、B2 0.827、剔月/品种 0.98–1.00）；S-03 三类形态（H&S/对称三角形/单条趋势线）全部检验完毕，均非候选；下一步候选 S-04 筹码/区间代理（独立预注册），或停止 PDF 机械复刻/换 edge 来源；2024Q4/2026 暂不读**；
2. 写 S-02（day/均线/量能，不带 OI）预注册；与 S-01 分开评估；
3. 若 S-01/S-02 出现稳定增量 → 评估是否值得做 B-01（部分平仓）或 S-03（形态），再决定 2024Q4 sanity；仍不碰 2026。

**如果用户明确要先验证左侧**：路径 B = 先做 B-02 的最小设计/ADR（只做 LIMIT + TTL + cancel；SDK→回测→实盘仿真→DB→测试），但在此之前冻结一个左侧假设，并先接受“回测只能 OHLC 保守撮合、无法证明真实排队/盘口”的限制。

**不建议**：直接做整套 v3（六类形态+双侧+分批+单账户+1m 全量）后再看总 PF；这样既无法归因，也很容易把基础设施/资金管理效果误当 edge。

## 7. 本次范围

- 原方案梳理（2026-12-19）后，按用户指示先落地 **B-01 CODE 部分平仓第一版**（见 §4），随后落地 **B-02 P1 CODE 回测 resting LIMIT**、**B-01 IR 可选 `CLOSE.lots` 补齐**、**B-02 P1 回测观测（`ctx.orders` / 报告 `config["resting"]`）**、**B-02 P2a 持久化/恢复基础**与 **B-02 P2b LIVE/SIM 接线**；**未改 B-03/B-04/B-05，未启动策略回测，未读取 2026 或 2024Q4 数据**。
- B-01 已覆盖 CODE 路径并补齐 IR 可选 `CLOSE.lots`；B-02 已覆盖 CODE 回测 P1（含观测）、P2a/P2b（intent 持久化/恢复 + LIVE/SIM 接线）与 P2c（事件时间线展示、活动 resting 只读 API、实例面板活动挂单列表）；P2c 其余（LIVE 报告、soak）待做；后续顺序见 §6。
- 任何 S-xx 开始前，先写预注册并把本轮范围/门槛落在 `docs/research/` 下的新文档或本节补充；Q-02 的触发条件仍是用户明确选择继续 PDF 结构性探索。

## 2026-12-20 研究阶段结论（决策点）

- 7 项预注册检验（S-01、S-02/S-02-A、S-03a/S-03b/S-03b-A/S-03c）全部无候选；旧样本唯一探索性正向 S-03b 在 2025 复现 FAIL；baseline WM 0 跳 PF 1.050 但 1 跳/边 0.972。完整总表、共同失败模式与限制见 `docs/research/archive/strategy-search-synthesis-2026-12-20.md`。
- 按 §3/§5 的优先级（S-01/S-02 无增量则不先做最贵筹码/盘口代理），S-04 **未默认执行**；它是待决策选项，不是已完成事项。
- 下一步需用户选择：**A 换 edge 来源/数据驱动发现（推荐）**、**B 做 S-04 筹码/区间代理（成本较高）**、**C 停止 PDF 机械复刻**、**D 先补 OI/1m/盘口等数据**。不继续调已失败形态参数。2024Q4/2026 继续未读。
- S-04 数据支持审计（2026-12-20，`s04-data-support.md`）：支持 OHLCV volume-profile/区间代理版；1m/5m/30m 全 30 品种齐备从 2024-03-18 起（2025 全年齐备）；旧样本前段仅 19 品种全期、28 品种到 2024-03-13；OI 全 null、无逐笔/L2/盘口。若选 B，须明确是代理版并选择 2024-03-18～10-18 全 30 或固定 19 品种子集；未启动 S-04。
- 2026-12-20 已按方案 A 跑完 S-04a（`s04a-volume-profile-pullback.md` §7）：2024-03-18～2024-10-18 全 30、5m volume-profile 价值区边缘回踩、30m 信号/5m 执行、warmup=240、同窗口 baseline；12 批全 SUCCEEDED；283 回合/30 品种/8 月，PF 0.8155、净 -65.83 万、1 跳 0.7565、早段 0.511、多头 0.674、仅后段/B2 正；相对 baseline WM 1.0563 无增量 → **FAIL**；不调参数、不读 2024Q4/2026。

- 2026-12-20 用户提出 S-05：**日线方向 + 30m 入场 + 5m 反向动能衰减**，已独立预注册（`s05-day-30m-5m-momentum-decay.md`）：旧样本 2022-12-05～2024-10-18、warmup=120、5m 执行；三层对照为冻结 v2 baseline（复用 s03_baseline_pdf2）、S-02 warmup 控制、S-05；5m 只做 MACD 柱反向动能衰减的否决过滤（不等待、不改退出）；待执行；2024Q4/2026 不读。

- 2026-12-20 S-05 旧样本首次通过全部预注册门槛（`s05-day-30m-5m-momentum-decay.md` §7）：WM 627 回合/PF 1.4019/净 +292.4 万/1 跳 1.2964/p=.0057/CI [1.114,1.733]；相对 baseline WM(1.0498) 与 S-02 warmup(1.2017) 均增；B2 PF .861 负、旧样本已见/多重比较保留；§8 已预注册 2025 已见段复现（S-02 warmup 与 S-05 各 8 批，baseline 复用 s03b_a_baseline_pdf2；warmup=120），待执行；2024Q4/2026 不读。

- 2026-12-20 S-05-A 2025 已见段复现 FAIL（`s05-day-30m-5m-momentum-decay.md` §9）：WM 346 回合/PF 1.0377/净 +16.6 万/1 跳 0.9638/p=.799/CI [.774,1.377]，低于 baseline WM 1.0511 与 S-02 warmup 1.0746；空头 .921/H1 .897/B3 .810 负；旧样本正向未复现 → S-05 系列归档不稳健；§10 附 1m/5m/30m/day 波动/趋势诊断（日线单根波动更大但年化相近；1m 噪音最重，日线无强趋势 VR 证据）；2024Q4/2026 未读。

- 2026-12-20 用户提出检验 30m 执行是否更好，已预注册 S-06（`s06-execution-timeframe.md`）：S-06（S-05 逻辑，30m 执行）vs S-05 5m、S-06b（S-02 逻辑，30m 执行）vs S-02 5m；旧样本+2025 各 8 批（共 32 新批）；主判读 WM；配对改善需两样本 PF/1 跳均更高且过绝对门槛；不读 2024Q4/2026；待执行。

- 2026-12-20 S-06 30m 执行对照结果（`s06-execution-timeframe.md` §7/§8；CODE PLAN 30m 支持 `d8063f6`）：32 批全 SUCCEEDED、roll 全通过；30m 非普适更好：S-06 vs S-05 旧样本变差（1.235/1.146 vs 1.402/1.296）、2025 变好（1.084/1.006 vs 1.038/.964）；S-06b vs S-02 两样本小幅改善（1.233/1.144 vs 1.202/1.111；1.096/1.017 vs 1.075/.996）但 2025 未过绝对门槛；旧样本 S-06/S-06b 过门槛、2025 均 FAIL；§8 分析旧样本过/2025 失败原因；不调参、不读 2024Q4/2026。
