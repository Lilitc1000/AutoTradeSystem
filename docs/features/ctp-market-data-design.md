# CTP 行情 / CTP bar / TQ 回退设计页

> 项目期设计页（实现闭环后由 product 沉淀永久口径并删除，git 历史保留）。
> 状态：**实现完成 · 局部验收 2026-11-22**。CTP-A～E 代码已完成；R1 2814 passed、MIG 77、
> `vue-tsc` 通过、CTP-E mock E2E 6 passed。**真实 T3 / 断线联调 / R0 全量未做，不作 T3 DONE**；
> 偏差与剩余项见 §17。
> 关系：**F-80 的扩展，不替换 F-80**；仅显式覆盖 F-80 的两条字面口径（见 §15）。

## 1. 背景与目标

一句话：在保持 tq_stream 为历史 bar 唯一写入者的前提下，增加 **CTP 行情源实时聚合 bar**，
让 **LIVE 策略优先消费本账号 CTP bar、缺失时按规则回退 TQ 并显式标记**，同时给保护单定义
**MD/TD 独立健康 + TQ≤5s reduce-only 回退** 的 fail-closed 状态机。

用户已确认口径（2026-11-22）：

1. 实时报价/执行：CTP 优先；CTP MD 不可用可回退 TQ 用于展示/策略；**普通开仓仍必须
   CTP MD + CTP TD**；TD 不可用实盘不能下单。
2. CTP tick 聚合 1m，并由 1m 派生 3/5/15/30/60/4h/day；day 按现有交易日/夜盘/完整性守卫；
   partial 只展示、不落盘、不驱动策略。
3. 落盘后作为历史；优先级 **CTP final > TQ > TDX**；只补缺，不覆盖已有 1m final；
   同一根 bar 单一 source，不拼接。
4. LIVE 策略 CTP bar 优先；CTP bar 缺失可 TQ 回退，标记 `bar_source=tq_fallback`；
   无 TQ 则策略**该品种** fail-closed/暂停。
5. 保护单：TD 正常时 CTP MD 优先；MD 不可用且 TQ 新鲜（≤5s）→ TQ 回退触发，**只允许
   reduce-only**；TD 不可用 → P0，无法报单；TQ 过期/缺失 → P0，不静默跳过。
6. CTP MD/TD 健康状态独立；不假设原子可用。
7. 普通开仓不允许 TQ 降级；手工平仓是否允许 TQ 后续单列。
8. 不重写 md_gateway/tq_stream 架构；复用现有 bus/Redis/QuoteSnapshotReader/BarAggregator。

## 2. 现状与目标链路

### 2.1 现状（代码事实）

- `tq_stream` 只订阅 quote+1m；3m/5m/15m/30m/60m/4h/day 由
  `bar_aggregation.MultiIntervalAggregator` 从 1m final 本地聚合；TQ final 直接落 Parquet
  （`append_bars`），tick 兜底末根 `provisional` 与 day 缺首根 `partial` 只发布不落盘。
- `md_gateway` 每账号独立 CTP MD 会话：只写 `md.tick.{symbol}` 与
  `md:ctp:last:{account_id}:{contract}`；`CtpMarketData` 内部有 `BarAggregator` 只服务
  `latest_bar` 端口，**不发布 bar**（F-80 S3）。
- 应用读报价统一经 `QuoteSnapshotReader`：LIVE 只认本账号 CTP，TQ 永不进入执行候选；
  SIM 为 TQ 主、CTP 整体兜底。
- 策略只消费 `md.bar.{symbol}` 的 `final=true` 且非 `provisional/partial` 的 bar；
  `partial/provisional` 只展示。
- 保护单 `trade_gateway._protective_tick` 经 `QuoteSnapshotReader` 读执行快照，
  LIVE 无 CTP 即延后 + 限频告警，不使用 TQ。

### 2.2 目标链路

```
TQSDK quote+1m ──► tq_stream ──┬─► md.bar.tq.{symbol}      原始 TQ 源（final/forming）
                               ├─► canonical 仲裁 ──► md.bar.{symbol}   展示/落盘唯一来源
                               └─► Parquet（仅 final；skip_existing；带 source 列）

CTP MD tick ──► md_gateway（每账号会话）──┬─► md.tick.{symbol} + md:ctp:last
                                          ├─► CTP BarAggregator ──► md.bar.ctp.{symbol}
                                          │      payload: source=ctp, account_id, final/partial
                                          └─► md:ctp:health:{account_id}（MD 健康，独立于 TD）

LIVE strategy_core：md.bar.ctp（仅本账号）+ md.bar.tq → 选源 → intent(bar_source)
SIM  strategy_core：md.bar.tq（TQ 主，不消费 CTP bar）
trade_gateway 保护单：TD 健康 + CTP MD 健康 → CTP / TQ≤5s reduce-only / P0
前端：md.bar.{symbol} canonical + 行情/bar 来源徽标；策略页展示 bar_source
```

关键取舍：

- **canonical `md.bar.{symbol}` 仍由 tq_stream 唯一发布**，新增 `md.bar.tq.*` 与
  `md.bar.ctp.*` 为**源频道**；前端与 `BarAccumulator` 继续消费 canonical，不改旧消费面。
- LIVE 策略**不依赖 canonical**，直接订阅源频道并按本账号过滤，避免“canonical 选了别的
  账号 CTP bar”导致跨账号污染；tq_stream 停机时 LIVE 策略仍可用 CTP 源 bar。
- `tq_stream` 内部新增 canonical 仲裁器（扩展，不重写进程拓扑）：接收 CTP 源 bar，
  在宽限窗口内优先 CTP，否则 TQ；只把选中的 final 落盘（只补缺）。

## 3. 不变量（INV-CTP）

| 编号 | 不变量（必须始终成立，可检验） |
|---|---|
| INV-CTP-01 | 源频道单一写者：`md.bar.ctp.*` 只由 `md_gateway` 写；`md.bar.tq.*` 与 canonical `md.bar.*` 只由 `tq_stream` 写。禁止双写同一频道。 |
| INV-CTP-02 | CTP bar payload 必须带 `source="ctp"`、合法 `account_id`、`contract`；缺失/非法即不发布（fail-closed）。 |
| INV-CTP-03 | CTP bar 只针对**当前主力/执行合约（含策略、保护单、换月显式引用的合约）**进入 canonical；其他非引用合约候选可发布但 canonical 必须拒绝，并记录原因。 |
| INV-CTP-04 | 一根 bar 的 OHLCV/OI/contract 必须同源；禁止从 TQ 补 CTP bar 的字段，或反之。 |
| INV-CTP-05 | CTP 1m final 必须通过**时段对齐 + 连续性 + 覆盖度**守卫；不满足只能标记 `partial=true, final=false`，只展示、不落盘、不驱动策略。 |
| INV-CTP-06 | 3m/5m/15m/30m/60m/4h/day 只从**同一 source 的完整 1m final** 聚合；桶内缺根/跨 source 一律不出 final（只可 partial 展示）。 |
| INV-CTP-07 | day 沿用现有交易日归属（夜盘归下一交易日）、夜盘/日盘边界与完整性守卫；day partial 不落盘、不驱动策略。 |
| INV-CTP-08 | 落盘优先级 CTP final > TQ > TDX，但只补**缺失 ts**；已存在的 1m final 永不覆盖；同一 `(symbol,interval,ts)` 只有一行、一个 source。 |
| INV-CTP-09 | 落盘单一写者：实时 canonical 由 tq_stream 写；离线 backfill/build 由 maintenance 写；二者不并发写同一文件。 |
| INV-CTP-10 | `provisional` / `partial` / 非 `final` 永不进入 Parquet（1m 与派生周期一致）。 |
| INV-CTP-11 | LIVE 策略只使用绑定账号的 CTP bar；其他账号 CTP bar 一律不可见/不可用，不得跨账号补位。 |
| INV-CTP-12 | LIVE 策略优先 CTP final；无 CTP final 时允许 TQ final 回退，并持久化 `bar_source=tq_fallback`。 |
| INV-CTP-13 | LIVE 策略在 CTP 与 TQ 均无可用 final 时，该 `(symbol, timeframe)` fail-closed：不求值、不产生新 OPEN、写 `DATA_GAP/BAR_SOURCE_UNAVAILABLE`；CLOSE/保护单不受影响。 |
| INV-CTP-14 | SIM 策略继续以 TQ 为 bar 源，不消费 CTP bar；不得因 CTP 可用改变 SIM 决策链。 |
| INV-CTP-15 | 普通开仓/系统平仓仍由 `QuoteSnapshotReader` 只认本账号 CTP（LIVE）；TQ 只有保护单 reduce-only 的显式窄例外。 |
| INV-CTP-16 | 保护单必须 MD/TD 独立判定：TD 不健康即 P0 且不报单；MD 不健康时按 TQ≤5s 规则回退或 P0；不得静默跳过。 |
| INV-CTP-17 | 保护单 TQ 回退只允许 reduce-only，且必须同合约、`available=true`、非 `closed`、tick 年龄 ≤5s；任一不满足即不触发。 |
| INV-CTP-18 | MD 健康、TD 健康、`QuoteSnapshotReader` 可用性、TQ 新鲜度是四个独立事实；不得由其一推断另一。 |
| INV-CTP-19 | 所有 ts 为容器本地 naive 北京时间（TZ=Asia/Shanghai）；禁止自行 +8/tz 转换。 |
| INV-CTP-20 | 任何源不可用/不确定/冲突均 fail-closed（阻断或暂停），禁止静默降级、用旧价、用其他合约/品种替代。 |
| INV-CTP-21 | `bar_source` 只能是 `ctp|tq|tq_fallback`；LIVE 新 OPEN 的 intent 必须有 `bar_source`，缺失视为异常并阻断。 |
| INV-CTP-22 | 保护单触发来源必须可审计：`trigger_quote_source=ctp|tq_fallback` 与触发 ts 落库；回退必须产生风险事件。 |

## 4. 影响面与改动顺序

| 层 | 文件/对象 | 改动 |
|---|---|---|
| md_gateway | `processes/md_gateway.py`、`ctp/adapters.py`、`bar_aggregator.py`、`bar_aggregation.py` | 每账号 CTP tick→1m 及派生周期聚合；发布 `md.bar.ctp.{symbol}`；写 MD 健康键；不写 Parquet、不写 canonical。 |
| tq_stream | `processes/tq_stream.py` | 发布 `md.bar.tq.{symbol}`；内部 canonical 仲裁（CTP 宽限优先，TQ 回退）；canonical 落盘带 source、`skip_existing=True`；冲突/迟到事件。 |
| 存储 | `trading/infrastructure/parquet_store.py` | `BAR_COLUMNS` 增 `source`（可空，兼容旧文件）；读端容忍缺失；不覆盖既有行。 |
| 策略 | `processes/strategy_core.py`、`strategy_live_runtime.py`、`models.py`、migration | LIVE 订阅源频道并按账号/来源选 bar；`LiveIntent.bar_source`；`strategy_order_intents.bar_source`（nullable）。 |
| 保护单 | `processes/trade_gateway.py`、`models.py`、migration | MD/TD 独立健康；TQ≤5s reduce-only 回退；`protective_orders.trigger_quote_source/trigger_quote_ts`；P0 事件。 |
| 前端 | `components/KLineChart.vue`、`QuoteSourceBadge.vue`（复用）、新增 bar 来源徽标、`InstanceStatePanel.vue`、`ProtectiveOrdersView.vue`、`stores/market.ts` | 展示 canonical bar source、TQ 回退、partial/缺口、保护单触发来源。 |
| 文档/需求 | `docs/features/market.md`、`system-trading.md`、`docs/agents/backend.md`、`requirements/current.md` | 更新 F-80 子项 delta；不改冻结需求号层级。 |

改动顺序：**CTP-A → CTP-B → CTP-C → CTP-D → CTP-E**（D 在 A 之后可与 B/C 并行，但矩阵按序交接）。

## 5. Canonical bar 存储 / 优先级 / 回填规则

### 5.1 键与频道契约

| 频道/键 | 生产者 | 消费者 | 语义 |
|---|---|---|---|
| `md.bar.tq.{symbol}` | tq_stream | LIVE 策略（回退）、canonical 仲裁 | TQ 源 bar；payload 必带 `source="tq"`、`final`、`provisional`、`partial` |
| `md.bar.ctp.{symbol}` | md_gateway | LIVE 策略、canonical 仲裁 | CTP 源 bar；payload 必带 `source="ctp"`、`account_id`、`contract`、`final`、`partial` |
| `md.bar.{symbol}` | tq_stream | 前端、BarAccumulator、历史消费 | canonical：每 `(interval,ts)` 单 source；展示/落盘口径 |
| `md:ctp:health:{account_id}` | md_gateway | trade_gateway、tq_stream 仲裁 | MD 健康：`session_up/last_tick_ts/epoch/updated_at`，TTL 30s |
| `md:ctp:last:{account_id}:{contract}` | md_gateway | QuoteSnapshotReader | 执行报价快照（不变） |
| `md.bar.final_conflict` | tq_stream | 审计/前端提示 | 同 ts 不同源 final 冲突，保留首个 canonical，迟到源丢弃 |

### 5.2 Parquet 规则

- `BAR_COLUMNS` 增 `source`，允许值 `ctp|tq|tdx`；历史/旧文件缺失按 `legacy` 读，**不重写**。
- 实时 canonical 写入：只写 `final=true` 且非 `provisional/partial`；`append_bars(skip_existing=True)`。
- 已存在 ts：**保留原行与 source，不覆盖**（即使新候选优先级更高）；写 `BAR_PERSIST_SKIPPED_EXISTING` 观测。
- 派生周期落盘：canonical 仲裁产出已选源的 final 后写入；离线 `build_intervals` 默认仍“只补空白 ts”，且新生成桶若 1m 窗口跨 source 则不写该桶（留 gap 并记日志），不得生成 `mixed` 行。
- `--replace` 仅用于数据修复/重建，不纳入实时链路；执行前必须人工确认并单独留证。

### 5.3 优先级与回填

1. 同一 `(symbol,interval,ts)` 的**候选选择**：CTP final > TQ final > TDX。
2. 实时 canonical：在周期收盘后等待 `CTP_BAR_GRACE_SECONDS`（默认 5s；day 用现有 final 时限，
   仍受 D-82-3 ≤30s 约束）：
   - CTP final 到达 → 选 CTP；
   - CTP 未到、TQ final 到达 → 选 TQ；
   - 两者都未到 → 只发 partial/forming（展示），不落盘、不驱动策略。
3. 迟到 CTP：若 canonical 已按 TQ 发出/落盘，**不回改、不二次决策**；发行情事件
   `BAR_LATE_SOURCE_DROPPED`，计数并 P2 告警。
4. 历史回填顺序：CTP（仅当日实时可得，不提供历史 tick）→ TQ（`backfill.py`）→ TDX
   （`import_tdx.py`）；每步都只补缺失 ts。
5. `maintenance` 16:30 流程不变；CTP 不参与盘后回填。

## 6. CTP bar 聚合器与 TQ/TDX 边界

### 6.1 CTP 聚合器

- 位置：`md_gateway` 每账号会话内；复用 `BarAggregator`（1m）与
  `MultiIntervalAggregator`（3m/5m/15m/30m/60m/4h/day）。
- 输入：`CtpMarketData` 的 tick（naive 北京时间，`volume` 为当日累计量、OI 为存量），
  按**合约**维护聚合器，避免换月混桶；发布时 `contract` 取桶内最后一笔 tick 合约。
- 1m final 守卫：
  - 桶起点对齐交易分钟；首 tick 不得晚于桶起点 + `CTP_BAR_FIRST_TICK_GRACE_SECONDS`（默认 5s）；
  - 桶内最大 tick 间隔 ≤ `CTP_BAR_MAX_GAP_SECONDS`（默认 30s）；
  - 非基准 tick 覆盖 ≥ `MIN_TICK_COVERAGE`（沿用现有常量）；
  - 段末（午休/收盘/夜盘段末）由 session 表主动 flush；跨时段不合并。
  - 任一不满足 → `partial=true, final=false`，只发源频道，不进 canonical、不落盘。
- 派生周期：仅消费 CTP 1m final；桶内缺根/跨合约/跨 source → 不产 final，最多 partial。
- 非主力/非引用合约：可发布候选但 `canonical_eligible=false`；canonical 仲裁拒绝。
- 多账号：每账号独立聚合（容量默认 4）；同一合约重复计算可接受，不做跨账号共享状态。

### 6.2 边界

- **TQ**：继续承担 SIM bar、历史/回填、CTP 缺失时的回退源；TQ final 是 canonical 的次优候选。
- **TDX**：只用于离线分钟历史补齐；不进入实时 canonical，不覆盖已有 1m final。
- **CTP**：只做实时，不保存原始 tick，不提供历史回填；进程重启后的 CTP 缺口由 TQ/backfill 补。
- **禁止**：CTP 直接写 Parquet；TQ 与 CTP 双写同一 `(symbol,interval,ts)`；用 TQ 字段补齐 CTP bar。

## 7. 策略 bar 选源与 source 标记

### 7.1 消费规则

| 环境 | 订阅 | 选源 | 无可用 bar |
|---|---|---|---|
| LIVE | `md.bar.ctp.{symbol}`（仅本账号）+ `md.bar.tq.{symbol}` | 每 `(timeframe, bar_ts)`：本账号 CTP final 优先；宽限后无 CTP 用 TQ final，标 `tq_fallback` | 该 `(symbol,timeframe)` 暂停新 OPEN，写 `DATA_GAP/BAR_SOURCE_UNAVAILABLE`，CLOSE/保护单保留 |
| SIM | `md.bar.tq.{symbol}` | TQ final（原行为） | 原行为：缺 bar 不评估，不引入 CTP |
| 回测 | Parquet | 历史（source 仅作披露） | 原行为 |

- LIVE 选源按 `(symbol, timeframe, bar_ts)` 独立；**同一根 bar 不得二次决策**（沿用
  INV-RT-08 水位）。CTP 在宽限内到达则只评估 CTP；宽限后评估 TQ 后，迟到 CTP 只记
  `BAR_LATE_SOURCE_DROPPED`，不重评、不改已发 intent。
- 多周期策略允许不同周期分别落在 CTP/TQ（每根 bar 单源）；每次评估必须记录所引用各周期
  bar 的 `source` 与 `bar_ts`，供审计；不得把不同源字段拼进同一根 bar。
- `bar_source` 写入 `LiveIntent` 与 `strategy_order_intents.bar_source`（nullable，活动 intent
  必须有值）；同时写策略事件 payload，前端/审计可查。
- 恢复/重启：历史预热只读 Parquet；`bar_source` 不影响恢复语义，但重放/决策必须重新按当前
  源频道选源，不从旧 intent 复活。

### 7.2 fail-closed

- LIVE 在预期 `close_ts` 后 `BAR_AVAILABILITY_TIMEOUT_SECONDS`（默认 = 宽限 + 2s）仍无任何
  final → 该品种暂停新 OPEN；写一次 `DATA_GAP`，恢复后写 `DATA_GAP_RECOVERED`，下一根重评。
- 暂停粒度为 `(instance, symbol)`（不是整实例），与 INV-RT-12 多品种隔离一致。
- 无 `bar_source` 的 LIVE intent 一律 `INTENT_REJECTED/BAR_SOURCE_MISSING`。

## 8. 保护单回退状态机与事件

### 8.1 健康事实

- **MD 健康**：`md:ctp:health:{account_id}.session_up=true` 且该合约最近 tick age ≤
  `PROTECTIVE_CTP_TICK_MAX_AGE_SECONDS`（沿用 120s）；capability `session_down` 直接判不健康。
- **TD 健康**：`trade_gateway` 会话 `active && ready`；与 MD 完全独立。
- **TQ 新鲜**：TQ payload 的 `ts` age ≤ `PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS=5`，且
  `available=true`、`quality!=closed`、`contract` 与保护单合约一致、`last>0`。

### 8.2 状态机

```
ARMED ──价格条件满足──► 解析来源
  ├─ TD 不健康 ─────────────────────► 保持 ARMED，P0 PROTECTIVE_TD_UNAVAILABLE，限频重试
  ├─ TD 健康 + CTP MD 健康 + CTP tick 有效 ─► claim TRIGGERED → 报单(source=ctp)
  ├─ TD 健康 + CTP MD 不健康 + TQ 新鲜≤5s 且同合约 ─► claim TRIGGERED →
  │      reduce-only 报单(source=tq_fallback) + P1 PROTECTIVE_QUOTE_FALLBACK
  └─ TD 健康 + CTP MD 不健康 + TQ 过期/缺失/合约不符/closed
         ─► 保持 ARMED，P0 PROTECTIVE_QUOTE_UNAVAILABLE，限频重试，不静默跳过

TRIGGERED ──报单失败──►
  ├─ 明确未报出（TD 会话失效/拒绝且无委托）→ 回 ARMED + 冷却，P0，可重试
  └─ 委托状态未知 → 保持 TRIGGERED/UNKNOWN，进入对账/人工，不重复报单
```

- claim 前必须同时满足来源与 TD 健康；**不得先 claim 再等行情**。
- TQ 回退订单在 OrderCommand/审计中显式带 `quote_source=tq_fallback`、`reduce_only=true`；
  任何非减仓动作一律拒绝。
- TD 不可用时的 P0 与 TQ 过期的 P0 事件分开命名，便于告警分流；同一保护单同一原因限频，
  但**每个检查周期都继续尝试**，直到恢复或人工处理。
- 现有“保护单不受对账门控”保持不变；MD/TD 健康不改变该语义。

### 8.3 落库与事件

- `protective_orders` 增 `trigger_quote_source`（`ctp|tq_fallback`，nullable）与
  `trigger_quote_ts`（nullable，北京时间）；仅触发成功时写。
- 风险事件：`PROTECTIVE_QUOTE_FALLBACK`（P1）、`PROTECTIVE_QUOTE_UNAVAILABLE`（P0）、
  `PROTECTIVE_TD_UNAVAILABLE`（P0）、`PROTECTIVE_FALLBACK_REJECTED`（P1）。
- 审计 payload 带 `account_id/protective_id/contract/quote_source/quote_ts/reason`。

## 9. 前端徽标与缺口

- 详情 K 线新增 **bar 来源徽标**（复用 `QuoteSourceBadge` 风格）：
  `CTP` / `TQ` / `TQ 回退（实盘）` / `不完整` / `历史`；`partial` 已显示「日线数据不完整」，
  增加对应周期提示。
- LIVE 详情若 canonical 为 TQ 回退，徽标必须显式「TQ 回退」，不得显示为 CTP 实时。
- 策略实例面板：展示最近 bar `source/bar_ts` 与本次评估的 `bar_source`；TQ 回退标黄；
  暂停态显示 `BAR_SOURCE_UNAVAILABLE` 原因。
- 保护单页：展示 `trigger_quote_source`；P0 状态显示原因（TD 不可用 / TQ 过期 / 无 CTP），
  不显示“已触发”除非订单已受理。
- 缺口展示：canonical 缺桶/迟到源丢弃时，详情页显示非阻塞提示；不新增列表页高频刷新逻辑。

## 10. 失败矩阵

| 失败点 | 行为 | 是否落盘/驱动 | 告警/证据 |
|---|---|---|---|
| CTP MD 会话断/无 tick | 无 CTP 候选；canonical 回退 TQ；LIVE 策略标 `tq_fallback` 或暂停 | TQ 可落盘；CTP 不落 | `PROTECTIVE_*`/`DATA_GAP`；MD 健康 false |
| CTP tick 稀疏/首 tick 晚/间隔超限 | 该 1m `partial`，派生周期不 final；canonical 回退 TQ | partial 不落 | `CTP_BAR_PARTIAL` 计数 |
| CTP 1m 缺根导致 3m–4h 不完整 | 不产 final；只可 partial 展示 | 不落 | `DATA_GAP`（interval） |
| day 缺首根/未收盘 | 沿用 partial forming | 不落、不驱动 | 前端“日线数据不完整” |
| CTP bar 迟到（canonical 已用 TQ） | 不回改、不重评 | 保持 TQ | `BAR_LATE_SOURCE_DROPPED` |
| CTP 与 TQ 同 ts 均 final 且在宽限内 | 选 CTP，单 source | 只落 CTP | `md.bar.final_conflict`（若值不同） |
| 磁盘已有同 ts final | 保留原行/source | 不覆盖 | `BAR_PERSIST_SKIPPED_EXISTING` |
| tq_stream 停机 | canonical/落盘/前端暂停；LIVE 策略仍用 CTP 源频道；SIM 无 bar | 不写 | P1；恢复后 backfill |
| md_gateway 停机 | CTP 源消失；canonical TQ；LIVE 策略回退/暂停 | TQ 可落 | P1；MD 健康 false |
| 两账号 CTP bar 并存 | 各自带 account_id；LIVE 只读绑定账号 | 各自候选，canonical 选一 | 跨账号消费即为 P0 缺陷 |
| 保护单 TD 不健康 | 保持 ARMED，P0，不报单 | — | `PROTECTIVE_TD_UNAVAILABLE` |
| 保护单 MD 不健康 + TQ 新鲜 | TQ reduce-only 触发 | — | `PROTECTIVE_QUOTE_FALLBACK` |
| 保护单 MD 不健康 + TQ 过期/缺失/合约不符 | 保持 ARMED，P0，继续重试 | — | `PROTECTIVE_QUOTE_UNAVAILABLE` |
| 保护单 claim 后 TD 失效 | 未报出回 ARMED+冷却；未知转对账/人工 | — | P0 + 审计 |
| 普通开仓无 CTP | `quote_unavailable` 拒绝；不得用 TQ | — | 现有 R-10/执行拒绝事件 |
| 凭证/日志泄露风险 | 只记录变量名/账号 id | — | 验收禁止明文 |

## 11. 批次矩阵（CTP-A～E）

> 每批硬约束（沿用项目纪律）：实现前 1 页设计 → 只改本批范围 → 受影响测试 + R1 一次 →
> reviewer 只审本批 diff → 最多 2 轮修复；每批独立验收、可独立开会话执行；本矩阵即交接物。

| 批次 | 范围 | 依赖 | 退出条件 | 测试层级 | 状态（2026-11-22） |
|---|---|---|---|---|---|
| **CTP-A** CTP bar 生产 | md_gateway 每账号 tick→1m/派生聚合；`md.bar.ctp.*`；MD 健康键；主力/合约守卫；partial 规则 | 无 | CTP 源频道契约稳定；不写 canonical/Parquet；单测覆盖时段/连续性/day/换月；现有 md 行为不回归 | T0 + T1a | **代码完成**：tick→1m/派生/day、`md.bar.ctp`、MD 健康、按合约隔离；T3 未做 |
| **CTP-B** canonical 仲裁与落盘 | tq_stream 发布 `md.bar.tq.*`；canonical 仲裁（宽限/优先级/迟到）；Parquet `source` + skip_existing；冲突事件 | CTP-A | 优先级/单源/不覆盖/partial 不落盘全部单测通过；backfill/build 默认行为不变；R1 一次 | T1a + T1b | **代码完成**：canonical 仲裁 CTP>TQ、Parquet `source`、只补缺不覆盖、`build_intervals` 修正 |
| **CTP-C** 策略选源与标记 | strategy_core LIVE/SIM 分流；本账号过滤；TQ 回退；`bar_source` 落 intent（migration）；无 bar 暂停 | CTP-A、CTP-B | 账号隔离/回退标记/无 bar fail-closed/迟到不重评测试通过；R1 一次 | T1a + T1b | **代码完成**：LIVE CTP 优先 / TQ 5s 回退 / `bar_source`；无 bar 只暂停 OPEN；回退执行价仍 CTP |
| **CTP-D** 保护单回退 | trade_gateway MD/TD 独立健康；TQ≤5s reduce-only；P0 事件；`trigger_quote_*`（migration） | CTP-A | 状态机全分支测试；无静默跳过；普通开仓不受影响；R1 一次 | T1a + T1b | **代码完成**：MD/TD 独立；TD 正常+MD 断+TQ≤5s reduce-only；TD 断/TQ 失效 P0；retained 可触发；真实 P0 链路未验 |
| **CTP-E** 前端与收口 | bar 来源徽标/缺口/实例面板/保护单来源；文档与需求 delta；真实链路证据 | CTP-B/C/D | Vitest + `vue-tsc` + mock E2E；真实 SIM/T3（LIVE 受能力门禁则记 BLOCKED）；R0 一次 | T0 + T2 + T3 | **部分完成**：前端徽标/partial 合并/实例 `bar_source`/保护单来源/P0 原因 + mock E2E 6 passed；真实 T3 与 R0 未做 |

批次实施状态补充：SimNow CTP bar `canonical_eligible=false`，不落正式历史；真实 CTP T3 与断线恢复未完成。

批次依赖与并行：A 完成后，B 与 D 可并行（写文件不冲突），C 依赖 B 的 canonical 契约；
E 最后。若并行，reviewer 仍按批只审本批 diff。

每批交付物：

- CTP-A：源频道契约说明、聚合守卫单测、md_gateway 变更、MD 健康键、无 canonical 写证明。
- CTP-B：仲裁器与落盘测试、Parquet 兼容测试、冲突/迟到事件、回填边界测试。
- CTP-C：选源/账号隔离测试、`bar_source` migration、fail-closed 场景、SIM 不消费 CTP 证明。
- CTP-D：保护单状态机测试、健康独立性测试、TQ 5s 边界测试、P0/审计证据。
- CTP-E：前端改动、Vitest/vue-tsc/E2E 证据、真实链路证据目录、文档更新清单。

## 12. 验收标准（可执行）

> 命令中的新测试文件由实现批次创建；编号供 test 消费，未实现前不得勾选。

验收状态（2026-11-22，仅记已跑证据，不逐条推断）：

| 范围 | 状态 |
|---|---|
| AC-CTP-01～11（后端单测） | 随 R1 2814 passed 覆盖；未逐条留独立证据 |
| AC-CTP-12 | `vue-tsc` 通过；Vitest 未单独留证 |
| AC-CTP-13 | mock E2E 6 passed |
| AC-CTP-14（ruff/mypy） | 未单独留证 |
| AC-CTP-15（R1 一次） | 已跑，2814 passed；MIG 77 |
| AC-CTP-16（R0 全量） | **未跑** |
| AC-CTP-17（真实 SIM/T3 断线） | **未做**，不可标 DONE |
| AC-CTP-18～20 | `build_intervals` 已修正但默认行为未复核留证；凭据扫描/文档一致性待复核 |

| 编号 | 验收操作/命令 | 判定 |
|---|---|---|
| AC-CTP-01 | `pytest backend/tests/trading/infrastructure/test_ctp_bar_aggregation.py -q` | 1m OHLCV/量/OI 正确；段末 flush；午休/夜盘不混桶；换月不混合约 |
| AC-CTP-02 | `pytest backend/tests/processes/test_md_gateway_ctp_bars.py -q` | 仅发 `md.bar.ctp.{symbol}`；payload 含 `source=ctp/account_id/contract/final`；**不发 canonical `md.bar`**；无 account_id 不发布 |
| AC-CTP-03 | `pytest backend/tests/trading/infrastructure/test_bar_canonical_arbiter.py -q` | 宽限内 CTP 胜；无 CTP 时 TQ 胜；同 ts 不双发；迟到 CTP 不重评/不覆盖 |
| AC-CTP-04 | `pytest backend/tests/trading/infrastructure/test_parquet_store.py -q`（含 source 用例） | 旧文件缺 source 可读；写新行带 source；`skip_existing` 不覆盖；`source` 值受控 |
| AC-CTP-05 | `pytest backend/tests/trading/infrastructure/test_bar_accumulator.py -q` | `provisional/partial/final!=true` 均不落盘；canonical 落盘仍只 1m |
| AC-CTP-06 | `pytest backend/tests/processes/test_strategy_live_ctp_bars.py -q` | LIVE 只消费绑定账号 CTP；账号 A 的 bar 不被账号 B 实例使用；SIM 只消费 `md.bar.tq` |
| AC-CTP-07 | 同上 + `pytest backend/tests/trading/application/test_strategy_live_runtime.py -q` | 无 CTP 仅 TQ → intent `bar_source=tq_fallback`；无 bar → 不产生 OPEN，写 `DATA_GAP/BAR_SOURCE_UNAVAILABLE`，恢复后重评 |
| AC-CTP-08 | 同上；SQL 查询 `strategy_order_intents` | LIVE 活动 OPEN intent `bar_source` 非空且属于允许集合；无值被拒 |
| AC-CTP-09 | `pytest backend/tests/processes/test_trade_gateway_protective_fallback.py -q` | TD 正常+CTP→ctp；MD 断+TQ 4s→tq_fallback reduce-only；TQ 6s→P0 不触发；TD 断→P0 不报单 |
| AC-CTP-10 | 同上；检查风险事件/审计 | `PROTECTIVE_*` 事件齐全、限频但持续重试；`trigger_quote_source/ts` 落库正确 |
| AC-CTP-11 | `pytest backend/tests/processes/test_trade_gateway.py -q`（定向） | 普通开仓/系统平仓仍只认 CTP；TQ 回退不泄漏到开仓路径 |
| AC-CTP-12 | `cd frontend && npx vue-tsc -b && npx vitest run` | bar 来源/回退/缺口徽标用例通过；无类型错误 |
| AC-CTP-13 | `bash scripts/test/run_e2e.sh --grep "market-source|bar-source|protective"`（新 mock 用例） | 回退/缺口/保护单来源可见；TQ 回退不显示为 CTP；失败无静默 |
| AC-CTP-14 | `ruff check backend/src backend/tests` + `mypy`（项目现有范围） | 无新增错误；死代码未保留 |
| AC-CTP-15 | 批次门禁：R1 全组一次 | 全绿；无 P0 回归 |
| AC-CTP-16 | 提交前/批次门禁：R0 全量一次 | 全绿 |
| AC-CTP-17 | 真实 SIM/T3：交易时段启动 md_gateway+tq_stream，构造 CTP 断线/恢复 | 证据含 canonical source 切换、TQ 回退标记、保护单 P0/回退记录；目录 `backend/data/acceptance/<date>/ctp-md/` |
| AC-CTP-18 | 检查 `build_intervals.py` 默认运行 | 仍只补空白 ts；不生成 mixed-source 桶；`--replace` 未被执行 |
| AC-CTP-19 | 凭据扫描：`git grep -nE "(password|auth_code|passwd)\\s*=" docs backend/src` 定向 | 无明文凭证；只允许变量名/占位 |
| AC-CTP-20 | 文档一致性：`docs/features/market.md`、`system-trading.md`、`docs/agents/backend.md`、`current.md` | F-80 扩展口径一致；无“CTP 绝不发任何 bar”与本文并存的矛盾表述 |

## 13. 非目标

- 不重写 `md_gateway`/`tq_stream` 进程架构、动态订阅、账号服务窗口、QuoteSnapshotReader 选源主逻辑。
- 不让 TQ 成为普通开仓/系统平仓的执行源；手工平仓 TQ 例外另立需求。
- 不实现 CTP 历史 tick 存储/回补；不从 CTP 重建历史。
- 不改变 TQ/TDX 历史数据既有文件；不执行 `build_intervals --replace` 作为本设计一部分。
- 不改变回测引擎、RollPlan、成本模型、账号环境/switch 语义。
- 不新增交易品种订阅策略；不把 CTP bar 用于 SIM 策略决策。
- 不承诺 LIVE 实盘执行能力；`live_execution_capability` 门禁不变。
- 不做前端性能重构；不改变列表 `md.quotes.batch` 单频道结构。

## 14. 风险

- **CTP tick 稀疏/采样间隔**导致大量 partial 与 TQ 回退；需以真实夜盘/日盘统计回退率，避免“看似 CTP 实为 TQ”。
- **多账号重复聚合**增加 CPU；容量 4 内可接受，需在 CTP-A 观测 tick→bar 延迟与 CPU。
- **保护单 TQ 5s 回退**存在轻微旧价风险；仅 reduce-only + 同合约 + 新鲜度门限，仍需 P1 告警与人工复核。
- **canonical 宽限**增加展示/落盘延迟；受 D-82-3 ≤30s 预算约束，需观测最坏路径。
- **Parquet 新列**兼容旧文件/旧读取方；所有读端必须容忍缺失。
- **跨周期源不同**（如 15m CTP + 60m TQ）可能造成策略上下文口径差异；按“每根 bar 单源”允许，但必须记录每次评估引用的 source，后续如要求“整个评估同源”需另行裁决。
- **tq_stream 停机**时 canonical/落盘/前端暂停；LIVE 策略仍可用 CTP，但恢复后需 backfill，存在短缺口。
- **迟到源**无法回改已决策 intent；以“不二次决策”优先，可能牺牲个别 CTP 更优价格。

## 15. 与现有 F-80 的关系（扩展，不替换）

- 保留 F-80：`md:last` TQ-only、CTP 账号+合约级快照、`QuoteSnapshotReader` 选源、
  LIVE 执行 fail-closed、账号 CTP 服务窗口、动态订阅、收盘 `closed`、快照 TTL、MANUAL_VIEW。
- **显式覆盖 1**：F-80 “CTP 源不发布 `md.bar`” → 本设计允许 CTP 发布**带 source/account 的源频道**
  `md.bar.ctp.*`，canonical `md.bar.*` 仍只由 tq_stream 发布。原意“禁止无 source 混写”被更严格实现。
- **显式覆盖 2**：F-80 “LIVE 执行 TQ 永不进入候选” → 仅保护单 reduce-only 的 TQ≤5s 回退例外；
  普通开仓/系统平仓不变。
- 需求归属：作为 F-80 子项 delta，不新增冻结叶子；验收证据与既有 `SRC-F80` 行并列记录。
- 待 product 将上述两条例外写入永久口径（`system-trading.md`/`backend.md`/`inventory.md §8.8`）。

## 16. 剩余决策（待主 agent/用户确认）

1. **宽限参数**：`CTP_BAR_GRACE_SECONDS=5`、`PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS=5`
   是否作为正式默认？day 是否沿用 30s final 上限？
2. **CTP 连续性阈值**：首 tick 5s、最大间隔 30s 是否可接受？稀疏品种是否允许更宽但仍标 partial？
3. **`bar_source` 落库**：采用 `strategy_order_intents.bar_source`（本设计，migration）还是仅事件
   payload？前者可查询、后者改动小。
4. **canonical 落盘可用性**：tq_stream 停机时 CTP 源 bar 不落盘（仅策略可用）是否接受，
   还是要求 md_gateway 直接补写？

## 17. 实施偏差与剩余项（2026-11-22）

### 17.1 与设计口径的偏差

| 编号 | 偏差 | 影响/待裁决 |
|---|---|---|
| DEV-CTP-01 | 用户简化口径：**不做交易资格表**；无交易资格品种只要 CTP 有行情就读、无则 TQ 回退，下单由券商/CTP 拒绝 | 放宽 INV-CTP-03 的 canonical 合约守卫；需 product 确认是否仅按“有 tick/有合约”放行、并要求后续把 `canonical_eligible` 判据写死 |
| DEV-CTP-02 | SimNow CTP bar `canonical_eligible=false`，不落正式历史 | 真实链路无法在 SimNow 验证 CTP canonical 落盘/`source` 行；T3 必须留证或记 BLOCKED |
| DEV-CTP-03 | 保护单 `retained` 状态也可触发 | 设计 §8.2 未列该入口；需确认与“claim 前先验来源+TD 健康”一致 |
| DEV-CTP-04 | CTP-C “无 bar 只暂停 OPEN”；TQ 回退仅影响 bar 源，执行价仍取 CTP | 与 INV-CTP-15 一致，记录为口径澄清，非偏离 |
| DEV-CTP-05 | CTP-B `build_intervals` 修正 | 需复核仍满足 §5.2“跨 source 不生成 mixed 桶、只补空白 ts” |

### 17.2 剩余项（未完成，不得记 DONE）

1. 真实 CTP T3：交易时段 md_gateway+tq_stream 联调，证据落 `backend/data/acceptance/<date>/ctp-md/`。
2. 真实 CTP 断线/恢复：canonical source 切换、TQ 回退标记、MD 健康翻转。
3. SimNow 标准仿真交易时段联调（非仅 mock）。
4. 保护单 P0 真实链路（TD 断 / TQ 过期 / 无 CTP）。
5. R0 全量一次；AC-CTP-14/18/19/20 补留证。
6. DEV-CTP-01/03 口径待用户/product 裁决后回写本文与永久口径（`system-trading.md`/`backend.md`）。
