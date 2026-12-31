# 交易链路系统行为基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

### 覆盖范围

本基线覆盖以下**没有独立页面入口、但有明确预期行为**的交易链路：

1. 人工下单 API：`POST /api/trading/orders` 的 `OPEN` 分支保持同步契约；`CLOSE*` 用户路径改走 `POST /api/trading/close-tasks`（202 + 后台任务）。含服务端校验、锁仓、柜台快照/实时持仓校验、审计、执行与状态回流。
2. 人工平仓异步任务（F-10）：`manual_close_tasks/legs/attempts`、网关 `_manual_close_loop`、重试预算 5 次/30 分钟、幂等/防重复、任务完全隐藏、不自动撤单、对账失败 B 口径。
3. 撤单 API `POST /api/trading/orders/{order_id}/cancel`：契约、202 受理、`trade.order.cancel`、trade_gateway 三件套撤单、`202 → CANCEL_REQUESTED → CANCELLED` 异步流转、审计。
4. 成交与持仓投影：FillWriter 落库、订单生命周期投影、本地 trades 投影、柜台持仓快照、今昨仓、双向持仓、来源标签。
5. 对账：`trade:reconcile:<account_id>` 状态、fail-closed 阻断范围、重启同步、查询异常处理。
6. 日切与结算：`DailyPnl`（21:00 交易日边界）、日终结算快照（15:05 后）、结算单导入/对账（JSON / CTP 文本 / CSV）。
7. 保护单引擎：服务端校验、触发、OCO、超量截断、无持仓 `REJECTED`、状态机（无 `PAUSED`）、崩溃恢复、柜台持仓归零统一 sweep（F-10-P1-C）；移动止损已移除（R-08，改“更新止损价”）。
8. 风控：锁仓检查、平仓前柜台查询、MARKET 追价、幂等键、fail-closed 语义。
9. 重启恢复：trade_gateway 重启/断线后的订单/成交/持仓补拉、保护单恢复、重启 `CANCELLED` 审计缺口。
10. 手续费：`commission_source` 现状与 `B-003 EXEMPT` 的限制。
11. 执行行情源（F-80）：TQ/CTP 分源、账号级 CTP 快照、`quote_unavailable` fail-closed、快照 TTL 14 天与 `closed` 收盘语义、动态订阅（含 MANUAL_VIEW 短租）与账号 **CTP 服务窗口** profile（`trade_accounts.ctp_session_profile`，同管行情+交易连接）。CTP 不发布 canonical `md.bar.{symbol}`，2026-11-22 起另发布源频道 `md.bar.ctp.{symbol}`；canonical 仍由 tq_stream 仲裁发布，bar 唯一 canonical 写者仍是 tq_stream。永久规则见 `system-trading.md / accounts.md`；旧临时设计页 `f80-md-last-authority-design.md` 已删除。
12. 多账号在线执行（W-MA）：active + retained 并存、DRAINING 实例、retained 会话 OPEN 门控与只减仓放行、`md_gateway` 多账号行情会话。永久口径见本文「多账号在线执行（W-MA）」，行情分源永久口径见 `system-trading.md / accounts.md`。
13. 自动移仓（RollPlan）：盘前 preopen 实时主力检测为主、16:30 validated 自动兜底（漏检/晚检标异常）、目标交易日首根 1m bar 执行、先平旧后开新、保护单价差迁移、系统外仓均价纳入。永久口径见本文「自动移仓」；真实 T3 待办见 `backlog.md §1.4`，换月时点见 Q-11。
14. 交易成本模型（CostProfile）：版本化费率/保证金/滑点，回测与实盘共用 `CostModel` 单一出口。永久口径见本文「交易成本模型」；真实结算单校准待办见 `backlog.md §1.4`。
15. R-10 策略级保证金风控：策略实例 OPEN 前按单品种/总持仓保证金占比硬校验，超限或数据不可用 fail-closed。永久口径见本文「R-10 策略级保证金风控（永久口径）」，真实柜台保证金率接入为 DEFERRED（`backlog.md §6.1`）。
16. 挂单 amend（改价/改量）：两段式“撤单确认后重下剩余量”与撤单失败语义。永久口径见本文「挂单 amend 与撤单失败语义（永久口径）」；失败文案已按 `P2-18` 收口，当前待办见 `backlog.md §2`。
17. 交易保护（Trade Guard）：最小内嵌的报撤单限额、重复报单、暂停/全部暂停、程序化实盘确认、最终指令预检与挂单批量撤单。永久口径见本文「交易保护（Trade Guard）」；不新增路由、一级导航或独立合规中心。

### 执行行情源

**分源与键**

- `{prefix}:md:last:{symbol}` **只由 `tq_stream` 写**，语义为 TQ-only（品种级，历史键名保留）；payload 含 `source="tq"`、`depth_levels`，`contract` 为当前主力合约。
- `{prefix}:md:ctp:last:{account_id}:{contract}` **只由 `md_gateway` 写**，是当前 active 账号的合约级 CTP 快照；payload 含 `source="ctp"`、`account_id`、同源 `pre_settlement`/盘口，`depth_levels` 为柜台实际档数。**CTP 源不发布 canonical `md.bar`**：bar 唯一 canonical 写者仍是 `tq_stream`（1m final + 本地 session 聚合，canonical 由 tq_stream 仲裁发布），避免 CTP tick 聚合的 OHLCV 覆盖 TQ final；**2026-11-22 起** CTP 另发布源频道 `md.bar.ctp.{symbol}`（带 `source=ctp/account_id/contract`，不写 canonical/Parquet），并继续发 `md.tick` 与账号级快照。
- 动态订阅辅助键：`md:ctp:want:{account_id}`（期望集合）、`md:ctp:subs:{account_id}`（订阅状态）、`md:ctp:capability:{account_id}:{contract}`（首 tick 能力探测）；控制频道 `md.ctp.subscribe`/`md.ctp.unsubscribe`。两源禁止双写同一 key、禁止跨账号读 CTP 快照。**无固定 `rb2701` bootstrap**：compose 的 md_gateway 不传 `--symbols`，期望集合完全由动态注册表决定；`MD_CTP_BOOTSTRAP_CONTRACTS` 只是可选冷启动/排障基线。
- **手动查看（MANUAL_VIEW）**：`POST /api/market/ctp/manual-view`（`{symbol|contract, ttl?, account_id?}`）向注册表登记短租，默认 TTL 60s（`MD_CTP_MANUAL_VIEW_TTL_SECONDS` 上限 600s），重复请求即续租；前端打开品种详情每 30s 续租，离开/切品种/切账号停止续租后自然过期退订。`MANUAL_VIEW` **不替代**持仓/策略/保护单/未完成委托来源；主力解析失败（`9999` 占位）返回 409 要求显式 `contract`；无权限/无 tick 由能力探测如实返回。
- 配置项 `MD_CTP_UNSUB_GRACE_SECONDS`/`MD_CTP_FIRST_TICK_TIMEOUT_SECONDS`/`MD_CTP_MANUAL_VIEW_TTL_SECONDS`/`MD_CTP_SYNC_INTERVAL_SECONDS`/`MD_CTP_CAPABILITY_TTL_SECONDS`/`MD_CTP_BOOTSTRAP_CONTRACTS` 只控制订阅/探测行为；**CTP 服务窗口不是 env 配置**（账号字段 `ctp_session_profile`，同管行情+交易），见 §8.9。

**选源（应用只经 `QuoteSnapshotReader`）**

| 环境 / 用途 | 来源 | 行为 |
|---|---|---|
| LIVE + EXECUTION | 只本账号 CTP | 无 CTP/过期/合约不符 → `quote_unavailable`；TQ 永不进入候选 |
| LIVE + DISPLAY | 本账号 CTP | 不可用显示 `--` + 原因；TQ 研究数据默认不返回 |
| SIM + EXECUTION/DISPLAY | TQ 主 | TQ 落后超过 5s 才**整体**切 CTP；不拼接字段 |
| RESEARCH / 回测 | TQ / Parquet | 只用于研究，不参与执行 |
| 无 active 账号 | TQ（仅展示） | `quality=research_only`；执行 `NO_ACTIVE_ACCOUNT` |

- 一份快照的 `last/ts/pre_settlement/盘口/contract` 必须同源；禁止跨源补字段。
- 涨跌幅基准只取同源 `pre_settlement`；缺失/为 0 → `change_pct=null`、展示 `--`，禁止用 `pre_close`/日线补。
- 盘口按 `depth_levels` 实际档数返回/渲染；CTP 有几档给几档，禁止用 TQ 补档。
- 所有行情响应带 `source/quality/environment/account_id/available/executable`；SSE `md.tick` payload 增 `source/account_id`，前端按源分流、不混排。
- **收盘**：最近一段 session 已结束且无新 tick 时，最后一份同源快照质量置 `closed`——`available=true`、`executable=false`，保留 `last`/`pre_settlement`/`change` 供展示；**`stale` 只用于盘中异常超时**。`closed` 只在非研究用途生效，且不得被残留 executable tick 抬回实时。快照 TTL 14 天（保留到下一交易日/长假后），实时性由 reader 按 age 判定（执行 120s / 展示 600s），不以 Redis TTL 判定新鲜度。

**交易出口 fail-closed**

- `trade_gateway` 仍是唯一交易出口。LIVE 开仓/保护单/R-10 必须拿到本账号 CTP 可执行快照；不可用即拒绝（`QUOTE_UNAVAILABLE`/`MARGIN_DATA_UNAVAILABLE`）或保护单本轮延后保持 ARMED，**不得**用 TQ、日线、旧 tick、其他合约或品种价替代。
- 撤单不依赖行情；平仓若需系统参考价必须来自执行源（LIVE=CTP）；系统自动平仓在行情不可用时延后，用户显式市价平仓的口径按 Q-4 待确认。
- 动态订阅来源：持仓/策略实例/ARMED 保护单/未完成委托/手动查看；保护单与持仓为硬保留，引用归零宽限 300s 后才可退订；快照 TTL 14 天。手动查看（MANUAL_VIEW）默认 TTL 60s，前端 30s 续租。能力探测按交易时段区分 `no_tick`/`market_closed`，柜台拒绝记 `denied`；不假设实盘一定有某交易所行情，无权限如实展示。

**CTP bar / 策略选源 / 保护单回退**

- **源频道与唯一写者**：`tq_stream` 发布 `md.bar.tq.{symbol}` 与 canonical `md.bar.{symbol}`；`md_gateway` 每账号发布 `md.bar.ctp.{symbol}`（带 `source=ctp/account_id/contract`）与 `md:ctp:health:{account_id}`，**不写 canonical、不写 Parquet**。LIVE 策略直读源频道并按绑定账号过滤，避免跨账号污染；canonical 仍只由 `tq_stream` 仲裁发布。
- **CTP 末根语义（S-1，永久口径）**：CTP 1m 末根由本地 `CtpMinuteAggregator.flush_due` 在段末（午休/收盘/夜盘）闭合，`_close` 的 coverage/first_tick/gap 守卫决定 final/partial；**不新增 CTP finalizer，也无 TQ finalizer**。断线/重启 `reset()` 丢弃未闭合桶、零 tick 无桶不产 final，两者都是 gap，不发布伪 final；CTP 历史缺口由 TQ/ExHq backfill 回补，不作为 CTP 实时 final。TQ 迟到末根由 maintenance 16:30 与各收盘后短窗口（收盘 +30s，失败 2/5/10/20/30 分钟）的 `finalize_last_bar.py` 无状态单次扫描补写（只补本地缺的 session 末根，`source=tq`，失败只日志）。
- **canonical 选择与落盘**：同一 `(symbol,interval,ts)` 优先级 **真实 CTP final > TQ > TDX**；宽限内 CTP 优先，否则 TQ；迟到源不回改已发/已落盘行（`BAR_LATE_SOURCE_DROPPED`）。Parquet 增 `source` 列，**只补缺失 ts、不覆盖既有 1m final**，同一根 bar 单源不拼接；`provisional/partial/非 final` 永不落盘、不驱动策略。SimNow 仿真 bar `canonical_eligible=false`，不进入正式历史（7x24 前置仅调试）。
- **LIVE 策略选源**：优先本账号 CTP final；无 CTP final 时允许 TQ final 回退并持久化 `strategy_order_intents.bar_source=tq_fallback`；CTP/TQ 均无可用 final 时该 `(symbol,timeframe)` 暂停新 OPEN（`DATA_GAP/BAR_SOURCE_UNAVAILABLE`），CLOSE/保护单不受影响。SIM 策略仍只消费 TQ bar，不因 CTP 可用改变决策链。回退只影响 bar 源，执行价仍经 `QuoteSnapshotReader` 取本账号 CTP。
- **保护单回退**：MD 健康与 TD 健康独立判定。TD 不健康 → 保持 ARMED、CRITICAL `PROTECTIVE_TD_UNAVAILABLE`、不报单；MD 不健康且 TQ 同合约、`available=true`、非 `closed`、tick 年龄 ≤5s → 允许 **reduce-only** 触发，HIGH `PROTECTIVE_QUOTE_FALLBACK`；TQ 过期/缺失/合约不符 → 保持 ARMED、CRITICAL `PROTECTIVE_QUOTE_UNAVAILABLE`，不得静默跳过。触发成功写 `protective_orders.trigger_quote_source/ts` 并审计。普通开仓/系统平仓仍只认 CTP，TQ 回退是保护单的窄例外。
- **不做交易资格表**：无交易资格品种只要 CTP 有行情即读、无则按上述规则 TQ 回退，不拦截行情；下单由券商/CTP 拒绝。
- **非目标**：不重写 `md_gateway`/`tq_stream` 架构；不做 CTP 历史 tick 回补；不改变回测/RollPlan/成本模型；不承诺真实 LIVE 下单已验证；`live_execution_capability` 默认 `PASS`，显式空/FAIL 才阻断。

### 多账号在线执行

（实施状态见 `docs/agents/product.md` W-MA 行；行情分源口径见 `system-trading.md / accounts.md`；真实链路验收见 `backlog.md §1.4`）：

- **active + retained 并存**：切换账号不再要求先停旧实例。新账号为 active（新单默认）；旧账号若仍有敞口（持仓 / 保护单 / CLOSE PENDING / 未完成委托）转 retained，继续在线执行减仓、撤单、保护单触发、对账、日切与结算。retained 是派生状态、不落库，由 `AccountRuntimeRegistry` 统一判定；判定查询失败按 `retained=true` 保守保留并限频告警。
- **DRAINING 实例**：旧账号绑定的策略实例转 `DRAINING`，不再产生新 OPEN 意图；切换时取消旧账号未执行的 OPEN/UNKNOWN PENDING，保留 CLOSE（减仓）与保护单。回切不自动恢复 RUNNING。
- **retained 会话**：`trade_gateway` 保留旧账号会话；新开仓/非减仓拒绝（OPEN 拒绝），只减仓、撤单、保护单、对账放行；无 retained 敞口的旧账号才进入 300s drain 窗口。账号 disabled/删除时硬关闭会话并写 HIGH。
- **多账号行情**：`md_gateway` 单进程内按账号建独立 CTP md 会话（独立 `flow_dir`/worker/订阅），容量默认 4，超限 fail-closed；`md:last` 仍 TQ-only，CTP 快照仍按 `account_id + contract` 隔离，不为 retained 新建行情账号。
- **切换预检**：`switch_preflight` 返回 retained/容量与 `blocked_reason`；服务端复核 owner 与 md 会话容量（超限 409、判定未知 422），禁止用“只知道 target”的低估放行。

### 保护单归零统一 sweep

> 以**成功的柜台持仓快照**为权威。成交后即时快照（`_refresh_position_snapshot`，1s 节流）与 60s 周期对账（`_reconcile_session` / 单账号兼容 `_reconcile_once`）拿到快照后，调用 `protective_order_service.cancel_flat_armed_protectives` 统一收敛。人工平仓完成（F-10-P1-A）也复用同一 helper（`target_scopes` 限定 task scope），两套撤销只有一份 SQL/状态机实现；人工路径的 `MANUAL_CLOSE_FLAT` 审计、`manual_close_task_id`、`protective_auto_cancel_*` 契约不变。

- **scope**：`account_id + contract + position_direction`。快照里该 scope 的柜台累计持仓 `> 0` 才算 active；不在 active 的 scope 下所有 `ARMED` 保护单一律置 `CANCELLED`（快照返回空列表 = 整账号 flat，全部撤销候选）。
- **覆盖全来源**：人工、策略维护（`instance_id` 非空）、保护单触发、外部终端等任何导致归零的来源都按同一 scope 收敛，不按 `instance_id`/`created_by` 过滤。
- **触发前无持仓**：`_check_protectives` 在 `claim_triggered` 之前用 `_protective_position` 确认 total<=0 时，不进入 claim→execute→`REJECTED`，而是只把当前行 `ARMED→CANCELLED` 并写 `protective.result`（`reason=NO_POSITION_BEFORE_TRIGGER`，不写 `error`、不调交易所撤单、不按账号批量撤其它行）；行状态已变则幂等 no-op。
- **执行结果订单引用（2026-12-31）**：保护单触发执行的结果写入 `protective_orders.executed_order_id` 时必须是**真实 `orders.order_id`**（优先首个已成交订单；无成交则首个已提交订单；FILLED/REJECTED 均按此口径），不得再写业务 `signal_id`。多轮追价/分批执行的**全部订单**通过 `orders.signal_id='protective-{protective_id}'` 查询（含成功、撤单、拒单轮次）；`executed_order_id` 只作结果摘要。历史行可能存过旧 `signal_id` 值，**不做回填迁移**；后续展示/跳转订单必须按真实订单 ID 查询。
- **retained 边界**：retained 账号的外部终端静默平仓不做周期轮询；在重新激活/断线重连时由 `_resync_session → _reconcile_session` sweep 收敛，或该保护单触价时按上一行自动取消。
- **不撤什么**：实例停止但持仓仍在 → scope 仍 active，不撤；其它账号/其它合约/反方向 scope 不受牵连；`TRIGGERED`/`EXECUTING`/`FILLED`/`CANCELLED`/`REJECTED` 不动。
- **换月跳过**：scope 命中非终态 `RollPlan`（old/new 合约）、或行 `roll_plan_id` 仍属于非终态计划 → 跳过并记录 skipped（`ROLL_IN_PROGRESS` / `ROLL_ROW`），不撤换月保护单。计划已终态或不存在的残留 `roll_plan_id` 不再永久保护，按 flat scope 正常撤销（终态换月残留行可被 sweep 清理）。
- **只改 DB**：`ARMED → CANCELLED`、不写 `error`、不调交易所撤单；逐行写 `audit_log(action="protective.auto_cancel")`，detail 含 account/contract/direction/protective_id/instance_id/symbol/oco_group/kind/quantity、`before_status/after_status`、`reason=BROKER_FLAT_CONFIRMED`、`source=FILL_SNAPSHOT|RECONCILE_SNAPSHOT`、`snapshot_at`。0 行不写审计，重复 sweep 幂等不重复审计。
- **fail-closed**：会话未 ready / 持仓查询失败 / 快照不可用 → 绝不按 flat 处理，保护单保持原状态；sweep 异常只告警，不拖垮成交/对账/保护单，下一轮重试。
- **新单宽限**：`PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS=30`，`created_at` 晚于 `now-30s` 的 ARMED 与 `created_at` 缺失（fail-closed）一律不撤。成交后 CTP 持仓查询可能尚未反映新开仓，旧 flat 快照不得误撤 FillWriter 刚创建的保护单；宽限对所有来源一致（不按 `instance_id` 区分），下一轮成功快照再判断。
- 不新增高频 CTP 查询：只用现有成交后快照与周期对账快照；也不做历史孤儿单独清扫批次（新 sweep 首次看到旧 ARMED + 柜台 flat 时按同一逻辑撤销，无需迁移）。

### 自动移仓

> 永久口径（原设计页已删除）。实现：`46e2bdf`（后端）/`258154f`（前端 `/rolls`）/`8a1c39a`（换月后 CLOSE 按 ownership 合约报单）；迁移 `c7d8e9f0a1b2`。真实 T3 未验，换月时点见 Q-11，待办见 `backlog.md §1.4`。

- **事实源与触发**：canonical 事件源为 `roll_events_validated.json`（`canonical-tdx-history-20261227`、schema_version=2；历史 2022-12-05～2025-12-31 为 TDX 推断 2153 条，2026-12-10 起为 TQ mainmap 53 条 + 2026 前段 TDX L8 指纹 439 条；共 2645 条/86 品种，见 Q-10）；`roll_events.json` 仅 maintenance TQ staging、不作执行事实，`roll_source` 仅历史别名。**`ts` 语义**：`ts` 是**该交易日第一根 1m bar**（夜盘 = 前一自然日 21:00、无夜盘 = 09:00、CFFEX = 09:30；自动适配），仅用于锚点/价格校验/前端标记，**不代表实际成交时刻**；回测按事件所属交易日首根 bar 执行，实盘 preopen 目标首根（见下）；都不得按 `bar.contract` 变化或 `ts` 当根触发。未验证/缺失/校验失败/矛盾 → 不生成计划（normal 写 HIGH `ROLL_VALIDATED_UNAVAILABLE`）；盘中采样只作校验与观测，不触发。
- **盘前实时检测（preopen，主路径）**：`trade_gateway._roll_once` 每 30s（默认换月循环）调用 `run_preopen_detection`；首段前 35 分钟至首段后 5 分钟均保持检测（`PREOPEN_LOOKAHEAD=35min`、`PREOPEN_GRACE=5min`；仅本地小时 8/9/20/21，覆盖夜盘 21:00、日盘 09:00、CFFEX 09:30 首段）。逐品种比较「history 上一交易日主力」vs「目标日显式映射（若有）否则只读 TQ 实时快照主力（不回退配置/规则）」；不同且合约有效 → 生成 `ok_live_main_contract` 事件 → `run_detection(mode='preopen', events=...)` 在首根 bar 前建 `RollPlan`（`trigger_source=live_preopen`、`abnormal_reason=null`）；首段后 grace 内补检则计划标 `PREOPEN_LATE_AFTER_FIRST_BAR`，执行器仍用 `_next_exec_bar` 尽快执行（不必等 16:30）。长假后首日：`_first_session_bar` 仅在 previous→target 交易日 gap=1（相邻）或 3（周末）时取夜盘 21:00；gap 2/4+（长假后首日）取日盘 09:00/CFFEX 09:30，避免误判漏检。水位 `roll:checked:{day}:preopen` 与 normal 独立。无 TQ 快照/旧映射缺失/品种不是首段时跳过；`events>0` 但 `planned/reused/manual` 全为 0 时记录 WARNING（提示查 TQ 快照/CTP 对账/账号就绪）并打印 observations。
- **16:30 normal 自动兜底与时点差异（Q-11，已实现盘前 primary + 待真实 T3）**：用户拍板保留 16:30 fallback 自动移仓，不转人工、不关闭；16:30 maintenance `normal` 检测保留为兜底（仍按 canonical 读取）。若复用已有 preopen 计划不重标；若新建（非复用 preopen）则 `abnormal_reason=PREOPEN_MISSED_FALLBACK`，仍可能在 D 收盘后建计划并由 `_next_exec_bar` 落到下一时段（夜盘 D 21:00、日盘 D+1 09:00/09:30），**仍可能晚一个交易日**。回测按事件交易日 D 首根执行；preopen 主路径以 D 首根为执行目标（对齐回测目标首根），但真实 TQ/CTP T3 未做，未验证前不得宣称实盘/回测已同刻验证；旧 raw5m 299/242/57 时点统计随口径切换作废。详见 `backlog.md §5` Q-11。
- **异常标记、触发文案与迁移（Q-11）**：`roll_plans.abnormal_reason`（nullable）与 `trigger_source` 新增 `live_preopen`（迁移 `d9e0f1a2b3c4`，down_revision `b0c1d2e3f4a5`）。盘前正常计划 `live_preopen`/`abnormal_reason=null`；首段后 grace 补检 `PREOPEN_LATE_AFTER_FIRST_BAR`；16:30 normal 新建（非复用 preopen）`PREOPEN_MISSED_FALLBACK`；复用已有 preopen 计划不重标。API 返回 `abnormal_reason`；换月列表显示「异常」标签 + 中文原因（`盘前漏检，16:30 盘后补检（晚于首段）` / `首段后补检（晚于首段）`），详情显示「异常：<原因>」；触发标签 `validated_event`→「盘后补检换月」、`live_preopen`→「盘前主力检测」。
- **强制顺序**：等执行 bar → 撤旧保护 → 平旧 → 开新 → 重建保护 → ownership 迁移 → `COMPLETED`。旧腿未全部成交（或未确认撤单）前禁止开新；任何时刻该品种同向净敞口不得超过移仓前。终态仅 `COMPLETED`/`MANUAL_REQUIRED`/`CANCELLED`。
- **归属**：策略仓按活动 `strategy_position_ownership.remaining_qty` 精确搬迁并更新同一行；平旧成交**不递减** `remaining_qty`（记 `closed_for_roll_qty`），开新成交后 `contract=new`、`remaining_qty=策略组实际开新量`。手工仓/系统外仓统一按非策略账号仓搬迁，**不创建 ownership**。系统外仓以 `broker_positions` 的合约/方向/数量/**柜台均价**识别：有均价按 `BROKER_AVG` 纳入，均价缺失标 `COST_UNKNOWN` 不自动迁移并转人工；外部终端保护单系统不可见，不迁移、只 HIGH 告警/人工，不得声称已迁移。
- **移仓预检归属勾稽（逐实例投影）**：预检使用 `roll/detector.py::local_positions` 的逐实例本地持仓投影（保留真实 `instance_id`），`local_manual` 只统计 `instance_id` 为空或 `manual` 的人工单投影——策略实例（含已删除/退休实例遗留的本地跟踪仓）与 `broker`/`account` 占位行均不计入；系统外仓 = 柜台净持仓 − 策略 ownership 仓位 − 本地手工投影。纯策略仓不再因账号级净额被误报 `LOCAL_TOTAL_EXCEEDS_BROKER`。锁仓检查仍使用 `lock_guard.local_positions` 的账号级净额口径，两者互不影响。
- **超限缩量**：旧仓全平，新仓 ≤ 策略单品种上限，差额记 `ROLL_REDUCED_BY_POSITION_LIMIT`；不把剩余留在旧合约、不超限补开。
- **保护单**：按**价差**迁移，`新触发价 = 新仓成交均价 + (旧触发价 − 旧仓开仓基准价)`（旧基准价优先柜台均价）；OCO 整组同成同败；tick 未对齐/越过允许范围/基准价缺失 → 不迁移、恢复旧单并 `MANUAL_REQUIRED`；开新后保护重建失败 = 裸仓 CRITICAL `ROLL_PROTECTIVE_REBUILD_FAILED` 并暂停该实例新开仓。
- **retained 账号不自动移仓**（开新会被 Router 拒绝），写 HIGH `ROLL_RETAINED_SKIPPED`，只允许人工平旧。
- **失败与幂等**：拒单/部分成交/断线/对账未过复用普通开/平仓风险处理，有限重试后转人工或停实例；幂等键由 `plan_id` 派生；重启从 DB + 柜台快照重建、先对账，无法判定转 `MANUAL_REQUIRED`。策略门控：`rolling_plan_id` 非空期间该实例对该品种 OPEN/CLOSE 意图返回 `ROLL_IN_PROGRESS`。
- **同源口径与成本（同目标首根，非 T3 同刻保证）**：回测与实盘共用 domain `RollPolicy` 的**数量/方向、价差保护单、超限缩量**等规则；盘前 preopen 主路径以事件交易日首根为目标，回测亦按事件交易日首根（Q-11；首段后 grace/16:30 兜底可能晚一交易日并标异常、真实 T3 未做，不宣称已同刻验证）。平旧/开新按 `CostProfile` 计费，报告/计划单列 `roll_cost`。所有回测（内置含 `/scan`、用户策略、自动 IR/CODE 与预热）统一读 canonical `roll_events_validated.json`（`_load_scoped_roll_book`，按区间裁剪；`roll_source` 仅兼容别名，旧 raw5m 定义与结果不可比）；`roll_cost` 只含两腿手续费，换月基差由真实平/开进 PnL、不单列。
- **接口/表**：`roll_plans`/`roll_legs`、`protective_orders.roll_plan_id/roll_source_protective_id`、`strategy_position_ownership.rolling_plan_id`/`closed_for_roll_qty`；`GET/POST /api/rolls` 与 `retry`/`manual-resolve`/`cancel`，`dry_run` 只返回预检。

### 交易成本模型

> 永久口径（原设计页已删除）。实现：A1/B1/B2/A2/C1/C2/D 离线批次完成（R1 2678、MIG 72、成本页 E2E 10、回测成本 E2E 4、`vue-tsc`），迁移 `a9b8c7d6e5f4`；真实结算单校准未做，待办见 `backlog.md §1.4`。

- **单一出口**：`CostModel` 是唯一实现点（经典回测、IR/CODE 回测、实盘 R-10/保证金校验、移仓成本共用），禁止在 broker/executor 复制公式；金额一律 `Decimal`，乘数必须来自 `Instrument.multiplier`。
- **默认口径**：手续费 = 交易所标准 + 0.01 元/手（按额模式先算成交额再加 0.01 元/手）；保证金默认交易所标准、不加收；滑点默认 0（可配 `TICKS`/`BPS`）；节假日保证金按交易所公告/规则，回测与实盘同源。旧回测任务不保留 legacy 1 tick/10 元兼容。
- **版本化与可复现**：`instrument_cost_profiles(symbol, effective_from)` 唯一，同 symbol 取 `effective_from <= trade_date` 的最新版本；回测启动冻结全部 profile 版本 + 滑点参数到 `backtest_runs.request.cost_snapshot`，报告引用同一快照并披露 `source`/版本/成本合计/保证金峰值。
- **source 语义**：`EXCHANGE_DEFAULT`（交易所标准近似）/`MANUAL`（手工近似）/`BROKER_SETTLEMENT`（经真实结算单校准）。seed 覆盖 registry 全 86 品种（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似，`effective_from=2020-01-01`），近似行不得标 `EXCHANGE_DEFAULT`；未经结算单校准时报告只作相对比较，禁止对外宣称"逐笔实盘同源"。
- **同源边界**：同源指费率配置/计算公式同源，不指逐笔金额同源——CTP 成交回报无 `Commission`（B-003 EXEMPT），实盘金额以柜台/结算单为权威，禁止从 profile 反推写入 `trades.commission`。
- **实盘校验**：R-10 与出口使用 profile 保证金率；估算 vs 柜台 `CurrMargin` 偏差 >10% 写 HIGH `MARGIN_ESTIMATE_DRIFT`（只告警，柜台权威）。
- **管理员手工维护**：成本配置仅管理员可访问/修改（与用户管理同权），普通用户不可见/不可改；不做真实结算单自动校准。保证金率等无可靠接口字段由人工维护；结算只在结算界面展示，不嵌入成本页。`BROKER_SETTLEMENT` 校准与 `publish-settlement` 不再作为当前验收阻塞（T3-COST `EXEMPT`）。
- **验收口径**：离线计算/配置 UI/回测同源已验；真实结算单自动校准按用户 2026-11-26 裁定 `EXEMPT`，不阻塞当前交付。

### R-10 策略级保证金风控

- **配置归属**：策略版本 `strategy_versions.params.risk`（JSONB），不新增独立风控表；键缺失=默认值，键值为 `null`=显式关闭该上限，十进制字符串=启用。默认 `max_symbol_margin_pct="0.30"`、`max_total_margin_pct="0.90"`；策略版本可覆盖两个参数。校验 `Decimal`、范围 `(0,1]`、最多 6 位小数；`"0"`/负数/`>1`/非数字/未知键 → 422 `RISK_CONFIG_INVALID`，版本不落库。`params_schema.risk` 由后端保留并覆盖为只读 schema（写审计 `strategy.risk_schema_reserved`）。
- **绑定与冻结**：实例创建时绑定 `strategy_version_pk`；启动 `start_instance` 在同一事务读取该版本 `params.risk`，校验后写入 `strategy_instances.risk_limits`（含 `source_version/frozen_at`）。配置非法/读取失败 → 422、实例保持 `STOPPED`。运行期只读启动冻结值，不随 `current_version` 切换变化；配置非法才不可运行。
- **计算**：分母恒为实例 `capital_slice`（>0，不读柜台权益/可用资金/组合权益）。分子按 `symbol` 聚合该实例保证金占用：
  `保证金 = price × multiplier × margin_rate × quantity`；
  `symbol_margin_after = 现有持仓 + 在途 OPEN 单未成交剩余 + 本次 OPEN 委托`；
  现有持仓用该实例/该账号本地 `trades` 投影（含今昨）`avg_price`；在途/本次 LIMIT 用 `limit_price`、MARKET 用执行源最新价。策略 PENDING 信号**不计入**；平仓单/保护单不计入且**永不被 R-10 拒绝**。多空不净额、按双边累加；单品种按 `symbol` 跨合约聚合（换月新旧合约合并）。全程 `Decimal`，比较用未量化值，**严格大于上限才拒绝（等于上限通过）**，展示/审计量化 6 位。
- **守卫位置与边界**：唯一守卫点在 `trade_gateway._consume_orders`，`permission_check` 之后、幂等 `reserve` 之前；不得放 API/ExecutionService。策略单（`instance_id != "manual"` 且 `offset=OPEN`）适用；**手工单 `instance_id="manual"` 不适用**、不写 R-10 审计；平仓/保护单即使来自策略实例也豁免。出口更早规则（账号未激活、对账失败、锁仓）仍先于 R-10。
- **fail-closed 与错误码**：单品种超限 `MARGIN_SYMBOL_LIMIT`；总持仓超限 `MARGIN_TOTAL_LIMIT`；输入缺失/过期/非法 `MARGIN_DATA_UNAVAILABLE`；配置非法/启动读取失败 `RISK_CONFIG_INVALID`。任一缺失/过期（行情、持仓均价、乘数、保证金率、切片、配置）→ 拒绝 OPEN，禁止按 0/空值放行。行情估值必须经 `QuoteSnapshotReader` 执行源（SIM TQ/CTP，LIVE 仅本账号 CTP；120s 新鲜度、合约一致校验），LIVE 不得用 TQ 替代。
- **审计与观测**：拒绝不投递 CTP、不占幂等键（`reserve` 之前）；同时写 `risk_events(rule=MARGIN_* 或 RISK_CONFIG_INVALID, severity=HIGH)` 与 `audit_log(action=strategy.order.risk_rejected)`，detail 含 instance/account/symbol/contract/offset/quantity/price/price_source/multiplier/margin_rate/denominator/前后占用/limits/source_version/frozen_at/result。`trade.order.status` 增 `error_code/risk_rule/risk_detail`、`status=ERROR`，`msg` 为用户中文文案；审计写失败仍拒绝（拒绝优先）。
- **不变量（INV-R10）**：服务端单点计算（客户端保证金值不参与裁决）；运行期配置不可变；分母固定 `capital_slice`；计入范围仅“现有持仓+在途 OPEN+本次 OPEN”；双边占用；执行源价格口径；精确比较；全程 fail-closed；平仓/保护单豁免；手工单不适用；拒绝不占幂等键；拒绝必可追溯；不跨实例串算；行情合约一致。
- **保证金率口径**：`common.instrument_registry.get_instrument(symbol)` 的估算率（不读 PG `instruments`），审计/UI 标注“估算保证金率”；真实柜台保证金率接入为 DEFERRED，只替换数据源、不改裁决逻辑。
- **非目标**：组合级风险预算、跨策略统一风险、账号级保证金上限（含手工单）、自动减仓/调仓、动态调整上限；手工单不因 R-10 被拒。

### 挂单 amend 与撤单失败语义

- **活动单过滤**：`GET /api/trading/orders?open=true` 由后端过滤 `status IN ('PENDING','SUBMITTED','PARTIAL') AND filled_quantity < quantity`；同时传 `status` → 422 `ORDER_FILTER_CONFLICT`；账号越权 404。
- **撤单**：仅 `PENDING/SUBMITTED/PARTIAL` 可撤；成功 202，同一事务写 `order.cancel.request` 审计与 `order_outbox`（`command_type=CANCEL`），由 dispatcher 投递；重复撤单/终态 409，订单/账号不存在或越权 404，无激活账号 409；审计/outbox 写入失败 500 且审计已留痕（审计先行）。前端轮询 `GET /orders` 至 `CANCELLED`，超时只提示刷新，不重发撤单。
- **amend 语义**：请求 `{limit_price?, quantity?, reason?}` 至少一项且必须产生变化；语义 = **撤单 + 重下剩余量**。仅 `instance_id='manual'`；仅 `PENDING/SUBMITTED`（**PARTIAL 不允许**，409 `ORDER_NOT_AMENDABLE`）；策略单只允许撤单（409 `ORDER_NOT_AMENDABLE_STRATEGY`）；改价仅 `LIMIT` 单；`quantity` 是目标总数量且必须 `> filled_quantity`，重下量 = `quantity - filled_quantity`。后端写 `order.amend.request` 审计 → 撤单 outbox → 10s 内轮询 PG 至 `CANCELLED` → 以新 `signal_id` 写重下 outbox（不复用旧幂等键）。
- **失败硬约束**：撤单未确认 → **绝不重下**，返回 504 `CANCEL_NOT_CONFIRMED`（旧单可能仍活动）；重下失败 → 旧单已撤，返回 502 `REPLACE_FAILED` 并提示“原挂单已撤销，请手动重新下单”；审计失败即不撤单。新增端点错误体统一为 `{"detail":{"code","message","context"}}`，`message` 为可直接展示的中文，不含 API 原文/堆栈/凭据。
- **前端契约**：撤单/改价/改量居中二次确认；改价/改量 = 撤单+重下；撤单失败不下新单；重下失败提示补偿；成交动态不混入挂单/撤单。

### 交易保护（Trade Guard）

- **产品边界与入口**：只嵌入既有流程——顶栏“交易保护”常驻状态/未读徽标与弹层、设置/控制弹窗、人工下单的错误与恢复指引、工作台挂单 Tab 多选/“撤所选”/“撤全部”。不新增路由或侧栏入口；不向用户展示原始日志；状态/配置/控制/批量撤单只在 `/api/trade-guard/*`。管理员可维护全局模式与程序化实盘确认，普通用户只能维护本人账号；写操作必填原因。
- **模式**：`ACTIVE`（正常）、`SUSPEND_OPEN`（暂停新开仓）、`HALT_ALL`（全部暂停）。有效模式取全局与账号的较严者；缺行按 `ACTIVE`，非法持久值按 `HALT_ALL` fail-closed。`SUSPEND_OPEN` 只阻断 `offset=OPEN` 的新报单（含策略新开仓），允许平仓/减仓、保护单减仓触发与所有撤单；`HALT_ALL` 阻断全部新报单（含开仓、平仓、保护单触发），但**不自动平仓、不自动撤单，撤单始终允许**。恢复 `ACTIVE` 不自动补偿被阻断的意图。
- **LIVE 程序化确认**：仅非 `SIM` 账号需要管理员填写依据后标记 `programmatic_approved=true`；未确认时**只阻断新开仓** `offset=OPEN`（错误码 `LIVE_PROGRAMMATIC_APPROVAL_REQUIRED`），平仓/减仓与保护单减仓仍放行；`HALT_ALL` 的阻断优先于本项。SIM 账号不要求该确认。修改阈值不会自动改变确认状态。
- **可配置阈值（非监管固定数值）**：12 项每账号配置——`max_order_lots`（单笔最大手数）、报单每秒告警/拦截、报单每日告警/拦截、撤单每秒告警/拦截、撤单每日告警/拦截、重复报单窗口秒数与窗口内告警/拦截。默认值：单笔 1,000 手；报单 10/20 每秒、1,000/5,000 每日；撤单 10/20 每秒、1,000/5,000 每日；重复窗口 10 秒、3/20 次。全部必须为正整数，且每组告警 ≤ 拦截、`duplicate_warn ≤ duplicate_block`；未知字段/非法值 422，缺省字段按默认值合并。
- **计数与边界**：真实出口前先落一条 `PENDING` 的 `trade_order_attempts` 再调用适配器，随后更新为 `SUBMITTED`/`NOT_SENT`/`UNKNOWN`；当前计数包含 `PENDING/SUBMITTED/UNKNOWN`，已交给适配器（含柜台拒单）即计入。尝试键由账号与 outbox/幂等键/轮次确定性派生，同一键重放不重复计数；同一账号的计数与插入用 advisory lock 串行化，不跨 CTP 持 DB 锁。报单：**达到告警阈值**（新累计 `>= warn`）写告警；新累计等于 `block` 时写“已达拦截阈值、下一笔将被拒绝”；**新累计 `> block` 才拒绝本次报单**。撤单同样计数/告警，但**永不因阈值被阻断**；计数记录失败仍放行撤单并写 CRITICAL 审计/风险事件。重复报单按账号+动作+合约在滑动窗口内统计最大同签名次数，达到阈值后同理。
- **最终权威在真实出口**：人工/策略/保护单触发/追价等所有真实报单都经 `ExecutionService` 的异步 submit 校验，真实撤单（手工、批量、追价、保护单）同样在出口前记录尝试；同步路径一旦注入 guard 也必须 fail-closed。人工下单 API 在写审计/outbox 前做同规则预检，只为快速返回 409/422 中文错误，**不写 attempt、不计阈值**；最终判决仍以出口为准，因此不会出现“预检通过就绕过出口”或“预检拒绝却已计数”。outbox 遇 guard 拒绝使用稳定错误码、不重试；手动/策略错误必须可读并给出恢复指引。追价保护单每轮使用独立轮次键（历史重放幂等），中途被 guard 阻断时返回已提交/已成交的部分结果并写 CRITICAL `PROTECTIVE_TRIGGER_BLOCKED`，按实际剩余量重新 `ARMED`，不丢失已提交轮次，也不静默撤销保护单/OCO。
- **异步拒单回显（手工单）**：开仓 API 的 200 只代表 outbox 已受理，最终行情/权限/策略门控/执行期拦截等拒绝由 `trade_gateway` 以 `trade.order.status`（`status=ERROR` 或 `REJECTED`，含 `error_code`（兼容回退 `code`/`result_code`）、`msg`、`signal_id`、`contract`、`account_id`）回执；手工单相关拒绝路径必须带稳定错误码与可读原因。**真实柜台/交易所拒单**（订单投影为 `REJECTED` 且有 `order_ref` 或明确 CTP 拒单原因）由 gateway 订单记录消费者发布 `BROKER_REJECTED`（账号作用域），并写 `risk_events(rule=BROKER_REJECTED)` 与 `audit_log(action=order.broker_rejected)`；同 order_id 只通知一次，本地 unit/占位拒绝不重复发布。**断链/网关未就绪导致 outbox 到期**（`expires_at` 到期后仍未投递）时，dispatcher 仅对 `source=MANUAL`、`instance_id=manual` 且 `orders` 中**无对应订单行**（确认未报入柜台）的 ORDER 行发布 `status=REJECTED`、`outbox_status=EXPIRED`、`error_code=ORDER_EXPIRED` 的账号作用域回执（不写 orders/attempt），前端按同一手工单拒绝链撤回成功提示并提示“报单已过期，未送达交易出口”；若已有订单行（占位/已报/成交/本地拒绝，可能发生在 PUBLISHED 后 ACK 写回丢失/提交后崩溃）或核对订单行失败，则不发布该回执，避免把可能已报入柜台的订单误称为“未报入柜台”而诱发重复下单；策略单、F-10 平仓与撤单走各自反馈链，不得误弹手工单提示。前端对**当前 active 账号保持一条** `trade.order.status.acct.<id>` 订阅（App 挂载/切号/重新登录建立，owner 只读/注销/卸载关闭，不能按每个待处理单新建连接），并保留覆盖 outbox 有效期（手工单 outbox 默认 TTL 60s）的手工单观察窗（当前 180s，必须大于 outbox TTL 与到期投递调度余量）以覆盖“拒绝事件早于提交响应/订阅建立”的竞态及“60s 到期回执落在提交满 60s 之后”的时序；手工开仓成功返回 `signal_id` 后，匹配到缓冲或后续到达的 `instance_id=manual`、`status=ERROR|REJECTED`、当前 `signal_id` 与账号时，以 toast 和下单面板可见错误展示可读原因、错误码与下一步，并清除“已提交”成功提示；同一单同一错误码去重；收到匹配终态/错误、切号、owner 只读或卸载时清理。策略单和 F-10 平仓任务走各自反馈链，不得误弹本提示。`jd` 等无夜盘/已收盘合约在夜盘提交是可复现的真实异步行情拒绝样本：API 接受入队，出口行情门以 `QUOTE_UNAVAILABLE` 拒绝、不生成订单，UI 必须能看见该原因；`BROKER_REJECTED` 需通过真实柜台拒单路径验证（手数须先满足合约限价单手数上限，避免被前置 `CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS` 拦截）。
- **柜台拒单原因清洗（2026-12-31）**：`StatusMsg`/`ErrorMsg` 在进入 `orders.reject_reason`、`BROKER_REJECTED` 的 `msg`/`reject_reason`、`risk_events`/`audit_log` detail 与前端回显前，统一经 `mapping.sanitize_ctp_text`：去 ANSI/控制字符、换行/Tab 折叠为空格、压缩连续空白、单行、限长 300 字符（超长末尾 `…`）；`ErrorID` 与“CTP 拒单/CTP 报单错误”可读前缀保留。原始原因为空时仍落占位/通用下一步，不谎称有柜台原因。
- **最终指令校验**：预检/出口对最终 `OrderCommand` 校验——合约须为 1–4 位字母+3–4 位数字、月份 01–12、前缀与 `symbol` 一致、品种在注册表、手数为正整数且不超过单笔上限、限价为正数且为最小变动价位整数倍、价格类型合法；错误码如 `CONTRACT_CODE_INVALID/CONTRACT_MONTH_INVALID/CONTRACT_SYMBOL_MISMATCH/CONTRACT_NOT_REGISTERED/ORDER_QUANTITY_INVALID/ORDER_LOTS_EXCEEDED/LIMIT_PRICE_*/INSTRUMENT_TICK_INVALID/PRICE_TYPE_INVALID`（422）。**合约主数据校验**：真实合约还须在 `contract_masters` 中且当前可交易（`is_trading`/生命周期）、未到上市日、未过期（按 `trading_day_cst`，到期日当天仍可交易）；LIMIT 单若 `lower_limit/upper_limit` 非空，限价必须在区间内（MARKET 跳过；CFFEX 缺失涨跌停时不校验）；LIMIT 单若主数据提供 `min_limit_order_volume/max_limit_order_volume`，手数须在闭区间内，否则 `CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS`（422；MARKET 跳过；字段缺失时不判定）。错误码 `CONTRACT_NOT_LISTED/CONTRACT_NOT_YET_LISTED/CONTRACT_EXPIRED/CONTRACT_NOT_TRADING/LIMIT_PRICE_OUT_OF_BOUNDS/CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS`（422）与 `CONTRACT_MASTER_UNAVAILABLE`（409）；预检与真实出口共用同一逻辑，撤单豁免，平仓/保护单新报单同样校验；主数据缺失 fail-closed，不能以“表为空就跳过”。**开仓限额校验（仅 OPEN，2026-12-31）**：`contract_masters` 新增 `open_limit`、`open_max_limit_order_volume`、`open_min_limit_order_volume`、`open_max_market_order_volume`、`open_min_market_order_volume`（迁移 `b5c6d7e8f9a0`，TQ `query_symbol_info` 补；`open_min_*` 仅入库保留、不裁决）。`offset=OPEN` 时：单笔按最终指令 `price_type`，LIMIT 用 `open_max_limit_order_volume`、MARKET 用 `open_max_market_order_volume`，超限返回 422 `CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS`；当日累计对同 `account_id+contract+trading_day` 的 `trade_order_attempts`（`action=ORDER`、`offset=OPEN`、`status IN (PENDING,SUBMITTED,UNKNOWN)`，不含 `NOT_SENT`）`quantity` 求和再加本次数量，超过 `open_limit` 返回 409 `CONTRACT_OPEN_LIMIT_EXCEEDED`。字段缺失**不拒绝**，但预检/出口写 WARNING；真实出口在 `attempt.detail.open_limit_missing` 记录缺失字段（预检不写 attempt）。带行情参考价的 MARKET 会由执行器先转成 LIMIT 追价，真实出口按最终 LIMIT 指令复核；无行情原样 MARKET 才按市价开仓上限校验。平仓/减仓、保护单与撤单不受开仓限额约束。**仍未校验**：持仓限额、`公众号级限额`（待定义）与套保/做市额度；当前报单固定投机 `CombHedgeFlag=1`，无套保/做市报单路径；实时 CTP 连接态仍仅对账就绪（`session` 仅表示对账就绪，不是实时连接态）。
- **合约主数据来源与刷新**：`contract_masters` 以**CTP `ReqQryInstrument` 为运行时权威主源**（`trade_gateway` 在登录/重连 resync 完成后**后台单飞**全量查询并 upsert，不阻塞 `resync_complete`/保护单恢复；任务内写库前与事务提交前复核 epoch、session 身份；查询字段含 InstrumentID 去交易所前缀为裸合约代码、ExchangeID、ProductID、OpenDate、ExpireDate、InstLifePhase、IsTrading、PriceTick、VolumeMultiple、限仓/保证金率等；失败只告警、保留旧主数据、不阻断交易），**TQ 合约服务为批量/日终补充**（`scripts/data/sync_contract_master.py`：`query_quotes(ins_class="FUTURE", expired=False)` + `query_symbol_info`，只保留 SHFE/DCE/CZCE/CFFEX/INE/GFEX；补齐涨跌停/到期/tick/乘数/`open_limit`/`open_max_*`）。两者按 `(symbol, contract)` 幂等合并：CTP 生命周期/日期字段优先，TQ 补涨跌停/缺失字段，空值不覆盖已有值；合约代码必须是裸代码（如 `ag2702`），不得带 `SHFE.` 前缀。主数据缺失时新报单按上述错误码 fail-closed；上线/新增合约前需完成刷新。**TQ 日终同步已接入 maintenance**：每个交易日 16:30 在 `tq_stream` 暂停窗口内、`backfill` 之后执行 `sync_contract_master.py --batch-size 100`，默认启用（`ATS_AUTO_CONTRACT_MASTER=0` 可关闭）；**独立超时 180s**（`CONTRACT_MASTER_SYNC_TIMEOUT_SECONDS`），超时/失败只告警并保留旧主数据，不阻断其他维护步骤，`finally` 仍恢复 `tq_stream`；非交易日不运行；同时保留手动 CLI 可立即刷新。**合约可见性/到期（迁移 `c6d7e8f9a0b2`）**：CTP/TQ 成功同步均把 `expire_date < CST 当日` 的行置 `EXPIRED`/`is_trading=false`（到期日当天仍可交易）；CTP 成功刷新记录 `last_seen_ctp_at`，**不因单账号快照缺席降级**；TQ 全量成功同步（非 `--limit`、无批次失败、结果非空）中，曾由 CTP 见过（`last_seen_ctp_at IS NOT NULL`）且当前活跃、本次缺席的合约累计 `tq_absent_count`；该计数**仅用于观测 TQ 覆盖度，不得据此置 `DELISTED`/停交易**（TQ 返回集合不是全市场挂牌清单，远月/低流动性合约可能不在其中；全合约交易生命周期/交易状态以 CTP 为权威，到期仍由 `expire_date` 统一处理）；TQ-only 不计数；`--limit`/失败/空结果不推进缺席计数。当前合约主数据迁移链 head 为 `c6d7e8f9a0b2`（`a4b5c6d7e8f9 → b5c6d7e8f9a0 → c6d7e8f9a0b2`）。CTP 后台刷新与 TQ 日终同步的失败不阻塞后续维护/交易。
- **状态与预警**：`GET /api/trade-guard/status?account_id=` 返回 `environment`、`modes{effective,global,account}`、`approval`、12 项 `config`、`counts{trading_day,today,last_minute,duplicate_window}`、`recent_risk_events`（每条含当前登录用户的 `acknowledged`）、`session`。`session` 来自账号级对账 Redis 状态（`reconcile_status`），只表示对账就绪，不是实时 CTP 连接态；连接/关闭边沿写审计。告警/阻断/撤单记录失败/阈值提示写 `risk_events` 与 `audit_log`；顶栏定时轮询状态，新风险事件按 id 去重后用 toast + 常驻徽标主动提示，首屏已有事件只进徽标，不每轮重复弹 toast。切换激活账号或 owner 只读作用域时立即清空旧状态/未读并重新加载；旧请求按序号与账号双重丢弃。
- **已读状态**：`risk_events` 保持 append-only，不写更新；已读是派生读状态，按 `(user_id, risk_event_id)` 存入 `trade_guard_event_acks`，按账号/当前登录用户隔离。前端以 status 的 `acknowledged` 为唯一权威：“全部标为已读”调用 `POST /api/trade-guard/ack`（`account_id` + `event_ids`），仅成功才清未读，失败在弹层内报错并保留未读；成功后刷新、切号、重新登录仍为已读，只有之后新产生的事件才成为未读并提示。不同用户互不影响；不得用本地清空或 `localStorage` 冒充跨会话已读，也不得修改/删除 `risk_events` 原始行。ack 写 `audit_log(action=trade_guard.risk.ack)`。
- **API/权限**：`GET /status`、`PUT /config`（owner/admin，部分字段合并校验）、`PUT /approval`（仅 admin；批准必须有依据/文号）、`POST /control`（账号 owner/admin，`global` 仅 admin 且不可带 `account_id`，必须填原因）、`POST /batch-cancel`（owner/admin，202）、`POST /ack`（owner/admin；`event_ids` 只允许该账号的交易保护事件，幂等，整批校验失败不写入）。业务错误统一 `detail={code,message,context?}`，中文可读。控制/确认/阈值修改、批量撤单与已读写入写审计；阈值/控制行 1:1 账号或全局。
- **批量撤单**：挂单 Tab 多选后“撤所选”只撤销勾选的当前页订单；“撤全部”若已应用合约筛选则只撤该合约，未筛选才撤账号全部活动挂单，确认框展示实际数量/范围，readOnly/无账号/占位态禁用按钮。后端先校验选择归属，再在账号原为 `ACTIVE` 时持久化 `SUSPEND_OPEN`（防止撤单期间新开仓，**不会自动恢复**，需到顶栏“交易保护”恢复），然后逐单走既有 `enqueue_cancel` 写 cancel outbox。**未指定 `order_ids` 的“撤所选以外/撤全部/按合约撤全部”只查询当前可撤状态且仍有剩余量的活动单，历史终态单不进入候选也不进入 `skipped`；** 显式 `order_ids` 中已终态/无剩余量/不存在/跨账号/不符合筛选的仍记为 `skipped` 或整批 422；并发竞态下不可撤单静默跳过（不写 `skipped`）。`order_ids=[]` 422；`accepted` 仅表示撤单请求已入队，必须刷新/轮询到 `CANCELLED`；`accepted=[]` 时对 `ACTIVE` 账号仍已完成 `SUSPEND_OPEN`（API 为空调用时的安全副作用，UI 已在确认框说明状态变化）。**中断/恢复语义**：批量撤单 202 之后若网关不可用或重启，订单必须保持活动态，前端只能显示“已提交、等待柜台确认”，不得假撤销；cancel outbox 持久化在 DB，网关恢复后继续处理并最终转 `CANCELLED`，计数在真实出口处理时增加；恢复后仍需人工恢复模式。

### 交易指令可靠投递

- **权威与事务**：PostgreSQL `order_outbox` 是交易指令投递意图的唯一权威；Redis 只做传输。producer 的业务记录（`audit_log` 或 `strategy_order_intents`）与 outbox 行必须同一 DB 事务提交，任一失败全回滚，不得事务外补写。
- **硬切边界**：手动 OPEN、策略单、撤单、amend、策略恢复撤单一律写 `order_outbox`，由 `trade_gateway.outbox_dispatch_loop` 投递；不存在 direct publish 或分层回退开关。F-10 `manual_close_runner`、`roll_executor`、保护单触发是**永久例外**（DB 任务/状态机 + 租约 + 幂等，gateway 内直接执行），不得以“统一”为由迁入 outbox。
- **信封与幂等**：消息必须带 `outbox_id`；gateway 对无 `outbox_id` 的旧消息 CRITICAL 级丢弃，不猜。`outbox_id` 与 `idempotency_key` 双唯一；重试/重放复用同一行同一 key；最终防重闸仍是 `orders.idempotency_key` 原子占位。多腿每腿独立行、独立幂等键，批次不保证原子。
- **状态机**：`PENDING → CLAIMED → PUBLISHED → ACKED/REJECTED`；`PENDING/CLAIMED/PUBLISHED` 可因 `expires_at` 到点转 `EXPIRED`，重试耗尽/毒 payload/孤儿占位转 `DEAD`，上层撤销转 `CANCELLED`；非终态行永不删除，终态超过保留期才可清理。dispatcher 用 `FOR UPDATE SKIP LOCKED` + lease，进程崩溃后租约过期重新抢占。手工重放（O3）只允许 `DEAD → PENDING`，且过期行必须 `force` 并重开 `expires_at`（显式传入，或沿用原 TTL 从当前时刻重算），否则 claim 前的 `expire_due` 会立即再次置 EXPIRED。
- **ACK 时机**：`ACKED` = 出口已占位并接管（或订单已存在且已下发），**不等待成交**。柜台拒单仍 `ACKED + BROKER_REJECTED`，订单状态机是拒单权威；出口前业务拒绝写 `REJECTED` 不重发；DB/Redis/CTP 未就绪等基础设施暂态不写终态，退避重发或最终 `DEAD`。`trade.order.status` 回执里 `outbox_status` 是 outbox 行状态（ACKED/REJECTED），`status` 是业务回执（CANCEL_REQUESTED/目标订单终态），两者不得混用。
- **订单投影占位标记清理（2026-12-31）**：`orders.reject_reason='idempotency_reservation'` 是出口占位内部标记；订单推进到任何非 `REJECTED` 状态（`SUBMITTED/PARTIAL/FILLED/CANCELLED` 等）后，旧行或迟到投影不得继续保留该标记，统一清为 NULL；真实柜台拒单原因照旧保留；`idempotency_reservation_failed:` 仍表示占位失败后的本地拒绝原因。不得把占位标记当柜台拒单展示。
- **订单状态回执与策略 intent 收敛（2026-12-31）**：出口执行完成回执（`FILLED`/`PARTIAL`）必须携带真实 `order_id` 与 `idempotency_key`（不能只有 `signal_id`）；CTP 订单终态的 `CANCELLED` 由 gateway 订单记录消费者在落库后发布一次 `trade.order.status`（含 `order_id/signal_id/instance_id/filled/filled_quantity/requested`），供策略 intent 在无成交撤单时收敛为 `CANCELLED`；重复回报按 `order_id` 去重。`REJECTED` 仍由真实拒单链发布，`FILLED` 的成交累计仍由 `trade.fill`/成交回执收敛，不重复发布；无 `order_id` 的回执继续只把 EXECUTING 置 UNKNOWN，不得凭 signal 猜测累计成交。
- **策略单**：`source=STRATEGY` 与 intent/ownership 同一事务；`persist_intents` 跳过的 intent 不写 outbox；实例停止/删除/账号切换/DRAINING 必须把该实例 `PENDING/CLAIMED` 行置 `CANCELLED`；gateway 执行前再次校验关联 intent 仍为 `EXECUTING/UNKNOWN`；outbox 终态回灌 intent，不得永久卡 `EXECUTING`。过期指令绝不执行。
- **策略 ownership 预留释放/实例删除（2026-12-31）**：`release_instance_reservations_in_session` 只释放 `reserved_qty>0`、`remaining_qty=0`、无活动 OPEN intent 的纯占位；若同 `(instance, symbol)` 仍有活动订单（`PENDING/SUBMITTED/PARTIAL`）或活动策略 outbox（`PENDING/CLAIMED/PUBLISHED`，含在途 PUBLISHED）则保留；已 `FILLED/CANCELLED/REJECTED` 的历史终态订单不阻塞。停止/删除/恢复路径共用该口径。`delete_instance` 若实例仍有活动 OPEN intent、活动订单或活动策略 outbox 返回 409 `INSTANCE_ACTIVE_EXECUTION`，待收敛后再删除并释放；`locked`/预留锁定语义不变（`reserved_qty>0` 仍保持占位锁定）。
- **撤单/amend**：撤单行以 `target_order_id` 在途部分唯一索引保证同一订单最多一个在途撤单；审计与 outbox 同事务；ACK 表示撤单请求已交柜台，不等待 `orders.status=CANCELLED`。amend = 撤单确认后重下剩余量，旧 CLOSE 同步分支已退役（一律 409 `LEGACY_CLOSE_DISABLED`），平仓只走 F-10。撤单 409（预检终态，或入队时并发窗口 `CancelTargetUnavailable`）必须写 `order.cancel.request` 审计（`result=already_terminal/unavailable`），审计失败不得掩盖 409。
- **配置与归一化**：`outbox_poll_seconds>0`、各计数/时长 `>=1`、`cancel_max_age<=cancel_ttl` 在 Settings 构造期 fail-closed；参数指纹与 payload 冲突比较对数值字段（quantity/价格/距离）做 Decimal 去尾零，等价文本不视为冲突；payload 中与行同源的 `instance_id/contract/symbol/direction/offset/quantity/signal_id/source` 冲突一律 raise，不静默覆盖；迁移 `e4f5a6b7c8d9` 在 `order_outbox` 表缺失时 fail-closed（不静默跳过）。
- **观测与回滚**：结构化日志含 `outbox_id/batch_id/leg_no/idempotency_key/account_id/source/status_from/status_to/attempt/error_code/age_ms`；admin 可查 summary/list/detail；healthz 带只读摘要。硬切后没有“关开关回旧 publish”；回滚只能 `git revert` 删除批并人工处理未终态行，禁止自动忽略 `PENDING/PUBLISHED` 或 downgrade 删除非空表。
- **CTP 断链/恢复边界**：人工下单 API 只做业务/合约保护预检，不是实时会话门控；CTP 断开期间提交仍可能成功写入 outbox（API 200 只代表入队）。网关 `ready_check`/resync 未就绪时保持 outbox 待重试，超过有效期转 `ORDER_EXPIRED`（不生成订单/不计数）；恢复后是否补发取决于 outbox 有效期与就绪时机。验收时必须区分“API 入队”“柜台已报”“最终拒绝/过期”，不能把断链期间的 200 当作已报入柜台；若产品要求断链立即拒绝而非排队，应另行设计 API 层会话门控。

### 数据来源与关键键

- **PostgreSQL**：`orders`、`trades`、`daily_pnl`、`settlements`、`protective_orders`、`audit_log`、`risk_events`，F-10 的 `manual_close_tasks`、`manual_close_legs`、`manual_close_attempts`，Trade Guard 的 `account_trade_guards`（账号阈值/实盘确认，1:1）、`trade_controls`（全局/账号模式，`GLOBAL` / `ACCOUNT:<id>`）、`trade_order_attempts`（真实报撤单尝试，`PENDING/SUBMITTED/NOT_SENT/UNKNOWN`，含幂等 `attempt_id` 与索引）与 `trade_guard_event_acks`（用户×风险事件已读，派生读状态；不修改 append-only 的 `risk_events`）；以及 `contract_masters`（权威合约主数据：挂牌/到期/生命周期/涨跌停/tick/乘数/限仓字段/来源/来源时间，CTP+TQ 合并；含 `open_limit/open_max_*`、`last_seen_ctp_at/last_seen_tq_at/tq_absent_count`）。`positions` 表只是可重建快照，API 持仓从柜台快照/`trades` 投影，不读该表。
- **PostgreSQL outbox**：`order_outbox` 是交易指令投递权威（见上节）；生产者不得直接发布 `trade.order`/`trade.order.cancel`。
- **Redis Pub/Sub**：仅作为 outbox dispatcher 的传输通道：`trade.order`（下单指令）、`trade.order.cancel`（撤单请求）、`trade.order.status`（执行/撤单结果）、`trade.fill`（成交回报）、`trade.account`（账号变更）；F-10/roll/保护单例外不走交易指令总线。
- **Redis 快照键**：`{prefix}:trade:account_snapshot:<account_id>`（TTL 14 天，**只读展示最后已知资金**，不参与平仓/锁仓门禁）、`{prefix}:trade:broker_positions:<account_id>`（TTL 180s）、`{prefix}:trade:reconcile:<account_id>`（TTL 120s）、`{prefix}:trade:reconcile:block:<account_id>`（TTL 120s）、`{prefix}:md:last:<symbol>`（TQ-only，TTL 14 天）、`{prefix}:md:ctp:last:<account_id>:<contract>`（账号级 CTP，TTL 14 天）。本项目 `prefix=autotrade`。应用读行情统一经 `QuoteSnapshotReader`，不直读 key；**行情 TTL 只管保留时长，实时性由 reader 按 age 判定**。
- **CTP 柜台**：订单/成交/持仓三家查询（`ReqQryOrder`、`ReqQryTrade`、`ReqQryInvestorPosition`）、资金查询（`ReqQryTradingAccount`）、实时 `OnRtnOrder`/`OnRtnTrade`。
- **Parquet**：日线收盘用于 `DailyPnl` 的浮动盈亏估算（`backend/data/bars/`）。

### 与其他进程 / 页面的关系

- `trade_gateway` 是**唯一交易出口**：人工开仓与策略单先写 DB `order_outbox`，由 gateway 内 dispatcher 投递 `trade.order`，不由 API 直连 CTP；保护单触发与 F-10 人工平仓任务均由该进程执行。切换账号后旧账号若有敞口以 retained 会话继续执行减仓/保护/对账（OPEN 拒绝），旧实例 DRAINING；见「多账号在线执行（W-MA）」。人工平仓任务不经过 `trade.order` 总线：网关 `_manual_close_loop` 按 DB 任务/租约领取，直接调用 `session.executor.execute`（只减仓路径）。
- `api_dashboard` 的 lifespan 启动 `FillWriter`（`trade.fill → orders/trades`）与 `BarAccumulator`；`FillWriter` 停机期间 pub/sub 成交会丢，由 trade_gateway 重启同步补拉。
- `strategy_core` 每 60 秒调用日切，北京时间 21:00 后才写 `DailyPnl`；`maintenance` 每日 16:30 只做行情补缺、周期聚合、生命周期清理与数据校验，**不写 `DailyPnl`、不做交易结算**。
- 页面关系：`/market/:symbol` 下单面板创建人工平仓任务（`close-tasks`），平仓按实际持仓合约；`/dashboard` 持仓表只读、点击行进入品种详情（无行内平仓）；开仓仍调用人工下单 API；`/dashboard` 工作台「保护单」Tab 展示/管理保护单（旧 `/protective-orders` 已删除、深链 404，后端 API 保留）；挂单 Tab 支持多选批量撤单；`/settlements` 展示/导入结算单；`/accounts` 决定当前激活账号；顶栏内嵌“交易保护”状态/控制/设置，不新增导航。页面自身的操作/展示条目见对应 `docs/features/*.md`，本文件不重复。

### 证据约定

- **鉴权**：系统用 httpOnly cookie 会话。凭据只引用 `.env` 的 `$ATS_ADMIN_USER` / `$ATS_ADMIN_PASS`，**禁止把值写入命令或文档**；若变量未配置，改用 `scripts/test/run_e2e.sh` 播种的临时账号，或请用户现场登录。
- **AUTH**：`curl -s -c /tmp/ats_cookies.txt -X POST http://127.0.0.1:8000/api/auth/login -H 'Content-Type: application/json' -d "{\"username\":\"$ATS_ADMIN_USER\",\"password\":\"$ATS_ADMIN_PASS\"}"`；后续请求带 `-b /tmp/ats_cookies.txt`；会话文件验收后删除。
- **R1**：`docs/agents/test.md` 定义的交易子集命令；条目中写作 `R1:<文件>::<测试名>`，只跑该项或所在文件，不重复跑全量。
- **SQL**：`docker exec -i devcontainer-db-1 psql -U autotrade -d autotrade -c "<SQL>"`（只读；不改账本）。
- **REDIS**：在 api_dashboard 容器内用 settings 的连接串读取，不打印凭据（下面命令可整体复制）：

```bash
docker exec -i devcontainer-api_dashboard-1 python3 - <<'PY'
import asyncio
import redis.asyncio as redis
from futures_trading.common.settings import settings

async def main():
    c = redis.from_url(settings.redis_url, decode_responses=True)
    key = f"{settings.redis_key_prefix}:trade:reconcile:318"
    print(await c.get(key))
    await c.aclose()

asyncio.run(main())
PY
```
- **API**：`curl -s -b /tmp/ats_cookies.txt 'http://127.0.0.1:8000/<path>'`；OpenAPI 真相源 `http://127.0.0.1:8000/openapi.json`。
- **LOG**：`docker logs --tail 200 devcontainer-trade_gateway-1`。
- **账号变量**：`$ACCOUNT_ID` 从 `GET /api/accounts` 的当前激活账号获取；文中 `318` 只是当前环境示例，不写死在命令里。
- **写操作边界**：本清单中的下单/撤单/保护单触发等写操作，必须由用户明确授权后在仿真账号执行；当前环境对账阻塞见第 30 条与已知限制 P1-1。
- **统一入口**：测试/日志/证据采集优先用 `bash scripts/agent/test.sh`、`bash scripts/agent/logs.sh`、`bash scripts/agent/evidence.sh`（见 `scripts/agent/README.md`）；完整日志落 `/tmp/ats-agent/`，上下文只回显尾部（`docs/agents/workflow.md §8.1`）。

## 已知限制/例外

### 外部阻塞与环境（B-007/B-008 仍 BLOCKED；B-001/B-002/B-006 已 PASS）

- **B-001 真实撤单 `202→CANCELLED`（已 PASS）**：撤单 API、事件、审计、三件套、fail-closed 均有单测与服务端行为；真实柜台终态流转已在 SimNow 7x24 完成（证据 `backend/data/acceptance/20261109/sim-account-matrix/`），backlog 已移出。回归仍可按第 20/21 条复核：挂单 → cancel → 轮询 `CANCELLED`，审计含 `order.cancel.request/result`，对账 `order_diffs=[]`。
- **B-002 真实探针建仓 → 系统平仓（已 PASS）**：331 rb2701 LONG 开仓 FILLED 3043、系统平仓 FILLED 3042，最终 0 仓/0 活动单；证据 `20261111/protective-trigger-direct/` 与 b-c1-gate。历史 E-02 环境阻塞已 SUPERSEDED。
- **B-006 CFFEX / INE 正式时段复测（已 PASS）**：CFFEX IF2612 开/平仓 FILLED、INE sc2612 开/平仓 FILLED，331 最终 0 仓；backlog 已移出。非交易时段失败仍不计代码错误。
- **B-003 手续费真实汇总（EXEMPT：数据源不可得）**：`CThostFtdcTradeField` 没有 `Commission` 属性，逐笔手续费不可得；当前只能落 `commission=0` + `commission_source=missing` 并告警。汇总核对只能依赖结算单/资金流水；第 28 条只验证“缺失可见”，不验证真实金额。
- **B-007 结算单 Excel / 券商专有格式（BLOCKED：样例）**：当前只支持 CTP 标准文本、中英文 CSV 与归一化 JSON；Excel/PDF/券商专有格式需拿到真实样例后再适配。
- **B-008 云端权限与配置（BLOCKED：无云 VM）**：bwrap `SYS_ADMIN+seccomp=unconfined`、2C8G 容量未在云端验证，不判代码失败。
- **P2-06 重启瞬态 `ok=false`**：网关重启窗口内柜台快照可能短暂 `ok=false`，页面/验收会看到“对账不一致”或 409；已自动恢复，属于重启瞬态，不单独判代码失败。

### 已登记代码限制（backlog，引用不重复判 ❌）

- **P2-04 拒单 `reject_reason` 为空/原始文本清洗**：柜台 `OnRtnOrder` 拒单时用 `StatusMsg` 填原因，`StatusMsg` 为空则落库为空；`OnRspOrderInsert/OnErrRtnOrderInsert` 路径会写“CTP 报单错误 …”。2026-12-31 起 `mapping.sanitize_ctp_text` 统一去 ANSI/控制字符、折叠空白、单行并限长 300（`reject_reason_from_ctp`/`ctp_error_reason` 与 gateway `BROKER_REJECTED` 共用），订单/风险/审计/前端均用清洗后文本；**原始原因仍可能为空**（如 SimNow ErrorID=31），UI 给通用下一步，无法编造柜台未提供的原因。
- **对账可观测性与启动预检（`31df2ab`）**：`GET /api/trading/reconciliation` 在旧字段之外返回 `error_class`（NONE/QUERY_UNAVAILABLE/LOCAL_DB/LOCAL_REDIS/SCHEMA_MISMATCH/CONFIG_ERROR/BROKER_DIFF/EXTERNAL_BACKFILL/UNKNOWN）、`last_sync_at`、`last_success_at`、`retry_count`、`next_retry_at`、`external_orders`、`external_trades`、`backfill_stats`；trade_gateway 启动先预检 DB/Redis/关键 schema，失败时写 degraded、退避重试、不建 CTP 会话且不放行开仓。前端账号页有只读对账卡（故障分类/最近成功/重试/补账/差异），没有强制放行入口。fail-closed 不变。reviewer 通过，P2-13 一般项已收口：`next_retry_at` 与周期/预检/resync 实际退避同源；全局 degraded 覆盖账号旧键与聚合；Redis 写失败 pending 补偿；非 dict payload 按 unknown 返回；payload 增加 `block`。
- **P2-11 持仓限额/套保做市额度未校验（数据缺口/未裁决）**：`position_limit` 不在 TQ `query_symbol_info`（需 `get_quote` 订阅行情）且 CTP 标准查询无此字段，当前未接入；系统固定 `CombHedgeFlag=1`（投机），无套保/做市报单路径，套保/做市额度不适用；`公众号级限额` 定义待产品确认。不得把已实现的开仓限额校验当作持仓限额/套保额度已校验。
- **P2-05 `InsertTime` 与本地差约 6.5 分钟**：`InsertTime` 是柜台报单时间，`created_at/local_received_at` 是本地接收时间；7x24 SimNow 虚拟时间会造成偏移。已提交 `b292c15`：订单/成交同时显示柜台时间与本地接收时间，原样落库不换算；对账时间窗仍为 600s。
- **P2-07**：重启同步路径 `apply_broker_snapshot → upsert_order` 把活动单置 CANCELLED 时也会写 `order.cancelled_from_broker_snapshot`；已随 D 批提交 `021a050`。第 23 条保留为回归检查。
- **P2-08 `Balance` 缺失的权益口径**：柜台资金快照缺 `Balance` 时，`account_summary` 保持本地日切/估算权益，`adapters.balance_snapshot()` 内部回落 `_balance`（可能来自 `Available`），结算快照可能把可用资金当权益；展示值可能与柜台不一致（`trading.py:575-596`、`adapters.py:908-931`）。
- **P2-10 `DailyPnl`/`Settlement` NULL 唯一键**：唯一约束包含 `account_id`，PostgreSQL 对 NULL 不冲突；历史/兼容 NULL 行存在并发重复风险，低优先级；当前 API 新写入均要求 `account_id`，不再产生新的 NULL 归属行（`models.py:330-355`、`settlement.py:181-247`）。
- **P2-09 保护单合约级行情**：F-83 已改为合约级确认，F-80 起 LIVE 直接读本账号 `md:ctp:last:{account_id}:{contract}`、SIM 读 TQ 并经 payload `contract` 确认；不再使用品种级价格替代执行（`trade_gateway.py` 的 `_protective_tick` 已接入 reader）。本行只保留历史编号。

### 现状差异与疑似缺陷（只记录，不修复）

- **人工平仓拆单投递非原子（已消除，O4-D 硬切）**：旧端点 `POST /api/trading/orders` 的 `CLOSE*` 同步分支已删除，`offset != OPEN` 在任何副作用前 409 `LEGACY_CLOSE_DISABLED`；平仓只能走 `POST /api/trading/close-tasks`（F-10：任务持久化、attempt 幂等占位、串行重试）。不再存在逐笔 `publish_order_command` 路径，也不保留开关/回滚兼容。
- **F-10 人工平仓异步**：任务表/202 API、后台 5 次/30 分钟、任务完全隐藏、失败 toast、不自动撤单、定向 E2E 4 passed 已实现；**真实 CTP 平仓任务 2026-11-12 PASS**：331 rb2701 开 1 手 @3027 FILLED → `close-tasks` 202 → 平仓 FILLED @3025，持仓 1→0、任务 COMPLETED；重复提交 409 `CLOSE_NOT_AVAILABLE` 无第二笔委托；不自动撤单；清理后 318 active；switch-preflight 修复后 318 有 2 个 BROKER 持仓时返回 2/available=true；UI 签收 PASS；证据 `backend/data/acceptance/20261112/f10-real-ctp/`、`f10-ui/`、`f10/`。开仓 `OPEN` 保持同步不变。**已知边界**：人工平仓到 0 **不撤交易所挂单**；同账号/合约/方向的 ARMED **保护单**在归零时自动撤销（审计 `protective.auto_cancel`，含 OCO 兄弟与策略维护单），换月期（非终态 RollPlan）跳过，只改 DB 状态、不写 `error`；真实 CTP T3 待交易时段（`backlog.md` `F-10-P1`，证据 `backend/data/acceptance/20261126/f10p1/`）。
- **保护单自动状态审计**：`claim_triggered`（ARMED→TRIGGERED + 取消 OCO 兄弟）、`mark_triggered_result`（FILLED/REJECTED）、`rearm_protective` 现在同事务写 `audit_log`（`protective.trigger`/`protective.oco.cancel`/`protective.result`/`protective.rearm`），已随 D 批提交 `021a050`，并有定向审计单测。
- **持仓接口损坏快照**：快照 JSON 损坏时接口显式返回 `broker_available=false` 与 `error=corrupt_snapshot`，不再返回 `source=BROKER` 的空列表；已随 D 批提交 `021a050`，`test_trading_router.py::test_corrupt_snapshot_is_explicitly_unavailable` 覆盖。
- **对账写快照与展示权威的边界**：周期对账在 `report.ok=false` 时仍写 `trade:broker_positions`（payload `ok=false`），`GET /positions` 仍以柜台 `positions` 为展示项、本地留诊断（`trade_gateway.py:1844`、`trading.py:300-313`）。展示“柜台优先”与“对账不可信”同时存在，页面以 `broker_ok` 标识；平仓路径不会因此放行。
- **撤单 API 已受理不等于已撤销**：API 202 后 trade_gateway 仍可能因会话未对账/未 ready/缺三件套而失败并发布 `ERROR`；调用方必须轮询 `GET /api/trading/orders` 到终态，不能把 202 当 CANCELLED（`trading.py:392-475`、`trade_gateway.py:255-350`）。
- **自动快照的权益来源**：结算快照的 `equity` 来自 `balance_snapshot()`（Balance），资金字段缺失时存在 P2-08 回落；同时 `settlements.diff_summary` 的 `ok` 只表示持仓数量一致，不表示权益/手续费正确（`settlement.py:214-223`）。

### 设计行为（禁止误报清单）

- **人工下单不过策略风控**：只做合约注册/方向/开平/手数/限价/锁仓/平仓前柜台校验，不套用策略 ATR/仓位风控；这是“人工优先”的既定设计，不是缺陷。
- **订单/成交无独立页面**：订单与成交列表收敛为交易工作台 `/dashboard` 的挂单/委托/成交 Tab；挂单 Tab 可撤单/改价量，委托/成交 Tab 只读。旧“总览实时动态”与独立列表页均不再存在。
- **保护单无 PAUSED**：状态机只有 ARMED/TRIGGERED/EXECUTING/FILLED/CANCELLED/REJECTED；工作台「保护单」Tab 也没有暂停/恢复操作（与 `protective-orders.md` 基线一致；旧 `/protective-orders` 页面已删除）。
- **保护单/人工平仓任务不受普通 `reconciled` 门控**：只减仓的止损/止盈与 F-10 平仓任务在对账失败时可放行；但要求会话 ready、实时柜台持仓可信、offset 只减仓、量已裁剪，否则 `WAIT` 不报单。开仓/非减仓仍 fail-closed（F-09 B 口径）。
- **今昨仓差异只告警**：7x24 SimNow 的 `TradeDate` 是虚拟交易日，本地无法可靠推算今昨；总持仓不一致才阻断，今昨以柜台 `TodayPosition/YdPosition` 为准。
- **对账失败阻断报单是保护行为**：不是故障；恢复后自动放行（resync 退避重试），不要为了“能下单”绕过 `reconcile` 键。
- **重启瞬态与延迟回报**：账号停用有 5 分钟 drain 窗口接收延迟成交，期间新报单立即拒绝；网关重连期间 `ready/reconciled` 失效属于设计。
- **账本 append-only**：`orders`/`trades`/`audit_log` 不做 SQL 删除；验收产生的临时账号/策略/保护单/结算需按 `docs/agents/test.md` 清理：先清交易数据，再恢复/删除账号与用户，避免 `trade_accounts.owner_id` 级联误删；不得删除真实账本行。
- **行情/数据维护与交易结算分离**：`maintenance` 16:30 的补缺/聚合/清理不影响订单、持仓、日切和结算快照；不要把行情任务失败当成交易链路失败。
