# 交易链路系统行为基线
状态：2026-11-14 按当前代码事实更新；W12-D 全量门禁 PASS（R0 1661、R1b 421）；**B-001 真实撤单、B-002 探针建仓→系统平仓、B-006 CFFEX/INE 正式时段均已 PASS**；F-10 人工平仓异步 **DONE/PASS**（UI/任务/定向 E2E PASS + 真实 CTP 2026-11-12 验证）；**F-80 行情源权威与执行隔离：已提交 `4dfdb60`（reviewer/UI PASS）**，永久口径见本文「执行行情源（F-80）」与 `inventory.md §8.8/§8.9`；**P2-01/P2-02 admin 多账号收口 DONE（`b24836e`）、P2-03 请求超时 DONE（`cb05621`）**；**W-MA 多账号在线执行已提交（`bcfb99f`+`3b9067c`），摘要见本文「多账号在线执行（W-MA）」**；**自动移仓 RollPlan 已实现并部署 SIM（`46e2bdf`/`258154f`/`8a1c39a`，迁移 `c7d8e9f0a1b2`）、交易成本模型离线批次完成（迁移 `a9b8c7d6e5f4`），永久口径见本文「自动移仓（RollPlan）」「交易成本模型（CostProfile）」，真实环境验收待办见 `backlog.md §1.4`**
> **2026-11-17 行情链路按当前代码更新（未提交）**：CTP 不发布 canonical `md.bar.{symbol}`（2026-11-22 起发布源频道 `md.bar.ctp.{symbol}`，canonical 仍由 tq_stream 仲裁发布，bar 唯一 canonical 写者仍是 tq_stream）；快照 TTL 600s→14 天并新增 `closed` 质量（收盘可展示、不可执行，`stale` 仅盘中）；MANUAL_VIEW 默认 TTL 60s/前端 30s 续租，无固定 `rb2701` bootstrap，无权限如实展示。

> 本文件由 test 角色从代码与运行态 OpenAPI 反向生成（2026-11-05），**描述现状，不描述愿望**。
> 2026-11-12 更新：人工平仓已改为“受理 202 + 网关后台隐藏任务”，本文件同步现状；
> 旧端点 `POST /api/trading/orders` 的 `CLOSE*` 同步分支仍保留兼容（feature flag 默认关闭），
> 用户 UI 已改走 `POST /api/trading/close-tasks`。页面级 UX/展示条目见 `docs/features/*.md`。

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
11. 执行行情源（F-80）：TQ/CTP 分源、账号级 CTP 快照、`quote_unavailable` fail-closed、快照 TTL 14 天与 `closed` 收盘语义、动态订阅（含 MANUAL_VIEW 短租）与账号 **CTP 服务窗口** profile（`trade_accounts.ctp_session_profile`，同管行情+交易连接）。CTP 不发布 canonical `md.bar.{symbol}`，2026-11-22 起另发布源频道 `md.bar.ctp.{symbol}`；canonical 仍由 tq_stream 仲裁发布，bar 唯一 canonical 写者仍是 tq_stream。永久规则见 `inventory.md §8.8/§8.9`；旧临时设计页 `f80-md-last-authority-design.md` 已删除。
12. 多账号在线执行（W-MA）：active + retained 并存、DRAINING 实例、retained 会话 OPEN 门控与只减仓放行、`md_gateway` 多账号行情会话。永久口径见本文「多账号在线执行（W-MA）」，行情分源永久口径见 `inventory.md §8.8/§8.9`。
13. 自动移仓（RollPlan）：16:30 validated 事件判定、下一可交易 bar 执行、先平旧后开新、保护单价差迁移、系统外仓均价纳入。永久口径见本文「自动移仓（RollPlan，2026-11-21）」；真实 T3 待办见 `backlog.md §1.4`。
14. 交易成本模型（CostProfile）：版本化费率/保证金/滑点，回测与实盘共用 `CostModel` 单一出口。永久口径见本文「交易成本模型（CostProfile，2026-11-21）」；真实结算单校准待办见 `backlog.md §1.4`。
15. R-10 策略级保证金风控：策略实例 OPEN 前按单品种/总持仓保证金占比硬校验，超限或数据不可用 fail-closed。永久口径见本文「R-10 策略级保证金风控（永久口径）」，真实柜台保证金率接入为 DEFERRED（`backlog.md §6.1`）。
16. 挂单 amend（改价/改量）：两段式“撤单确认后重下剩余量”与撤单失败语义。永久口径见本文「挂单 amend 与撤单失败语义（永久口径）」，S-01 失败文案细化为待办（`backlog.md §2 P2-18`）。

### 执行行情源（F-80，2026-11-13）

**分源与键**

- `{prefix}:md:last:{symbol}` **只由 `tq_stream` 写**，语义为 TQ-only（品种级，历史键名保留）；payload 含 `source="tq"`、`depth_levels`，`contract` 为当前主力合约。
- `{prefix}:md:ctp:last:{account_id}:{contract}` **只由 `md_gateway` 写**，是当前 active 账号的合约级 CTP 快照；payload 含 `source="ctp"`、`account_id`、同源 `pre_settlement`/盘口，`depth_levels` 为柜台实际档数。**CTP 源不发布 canonical `md.bar`**（2026-11-17）：bar 唯一 canonical 写者仍是 `tq_stream`（1m final + 本地 session 聚合，canonical 由 tq_stream 仲裁发布），避免 CTP tick 聚合的 OHLCV 覆盖 TQ final；**2026-11-22 起** CTP 另发布源频道 `md.bar.ctp.{symbol}`（带 `source=ctp/account_id/contract`，不写 canonical/Parquet），并继续发 `md.tick` 与账号级快照。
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
- **收盘（`closed`，2026-11-17）**：最近一段 session 已结束且无新 tick 时，最后一份同源快照质量置 `closed`——`available=true`、`executable=false`，保留 `last`/`pre_settlement`/`change` 供展示；**`stale` 只用于盘中异常超时**。`closed` 只在非研究用途生效，且不得被残留 executable tick 抬回实时。快照 TTL 14 天（保留到下一交易日/长假后），实时性由 reader 按 age 判定（执行 120s / 展示 600s），不以 Redis TTL 判定新鲜度。

**交易出口 fail-closed**

- `trade_gateway` 仍是唯一交易出口。LIVE 开仓/保护单/R-10 必须拿到本账号 CTP 可执行快照；不可用即拒绝（`QUOTE_UNAVAILABLE`/`MARGIN_DATA_UNAVAILABLE`）或保护单本轮延后保持 ARMED，**不得**用 TQ、日线、旧 tick、其他合约或品种价替代。
- 撤单不依赖行情；平仓若需系统参考价必须来自执行源（LIVE=CTP）；系统自动平仓在行情不可用时延后，用户显式市价平仓的口径按 Q-4 待确认。
- 动态订阅来源：持仓/策略实例/ARMED 保护单/未完成委托/手动查看；保护单与持仓为硬保留，引用归零宽限 300s 后才可退订；快照 TTL 14 天。手动查看（MANUAL_VIEW）默认 TTL 60s，前端 30s 续租。能力探测按交易时段区分 `no_tick`/`market_closed`，柜台拒绝记 `denied`；不假设实盘一定有某交易所行情，无权限如实展示。

**CTP bar / 策略选源 / 保护单回退（F-80 扩展，永久口径，2026-11-22 固化）**

> 来源：已删除的项目期 CTP 行情设计页；本文 + `inventory.md §8.8` + `docs/agents/backend.md`「行情分源（F-80）」为永久口径，真实环境待办见 `backlog.md §1.4.1`。

- **源频道与唯一写者**：`tq_stream` 发布 `md.bar.tq.{symbol}` 与 canonical `md.bar.{symbol}`；`md_gateway` 每账号发布 `md.bar.ctp.{symbol}`（带 `source=ctp/account_id/contract`）与 `md:ctp:health:{account_id}`，**不写 canonical、不写 Parquet**。LIVE 策略直读源频道并按绑定账号过滤，避免跨账号污染；canonical 仍只由 `tq_stream` 仲裁发布。
- **CTP 末根语义（S-1，永久口径）**：CTP 1m 末根由本地 `CtpMinuteAggregator.flush_due` 在段末（午休/收盘/夜盘）闭合，`_close` 的 coverage/first_tick/gap 守卫决定 final/partial；**不新增 CTP finalizer，也无 TQ finalizer**。断线/重启 `reset()` 丢弃未闭合桶、零 tick 无桶不产 final，两者都是 gap，不发布伪 final；CTP 历史缺口由 TQ/ExHq backfill 回补，不作为 CTP 实时 final。TQ 迟到末根由 maintenance 16:30 与各收盘后短窗口（收盘 +30s，失败 2/5/10/20/30 分钟）的 `finalize_last_bar.py` 无状态单次扫描补写（只补本地缺的 session 末根，`source=tq`，失败只日志）。
- **canonical 选择与落盘**：同一 `(symbol,interval,ts)` 优先级 **真实 CTP final > TQ > TDX**；宽限内 CTP 优先，否则 TQ；迟到源不回改已发/已落盘行（`BAR_LATE_SOURCE_DROPPED`）。Parquet 增 `source` 列，**只补缺失 ts、不覆盖既有 1m final**，同一根 bar 单源不拼接；`provisional/partial/非 final` 永不落盘、不驱动策略。SimNow 仿真 bar `canonical_eligible=false`，不进入正式历史（7x24 前置仅调试）。
- **LIVE 策略选源**：优先本账号 CTP final；无 CTP final 时允许 TQ final 回退并持久化 `strategy_order_intents.bar_source=tq_fallback`；CTP/TQ 均无可用 final 时该 `(symbol,timeframe)` 暂停新 OPEN（`DATA_GAP/BAR_SOURCE_UNAVAILABLE`），CLOSE/保护单不受影响。SIM 策略仍只消费 TQ bar，不因 CTP 可用改变决策链。回退只影响 bar 源，执行价仍经 `QuoteSnapshotReader` 取本账号 CTP。
- **保护单回退**：MD 健康与 TD 健康独立判定。TD 不健康 → 保持 ARMED、CRITICAL `PROTECTIVE_TD_UNAVAILABLE`、不报单；MD 不健康且 TQ 同合约、`available=true`、非 `closed`、tick 年龄 ≤5s → 允许 **reduce-only** 触发，HIGH `PROTECTIVE_QUOTE_FALLBACK`；TQ 过期/缺失/合约不符 → 保持 ARMED、CRITICAL `PROTECTIVE_QUOTE_UNAVAILABLE`，不得静默跳过。触发成功写 `protective_orders.trigger_quote_source/ts` 并审计。普通开仓/系统平仓仍只认 CTP，TQ 回退是保护单的窄例外。
- **不做交易资格表**：无交易资格品种只要 CTP 有行情即读、无则按上述规则 TQ 回退，不拦截行情；下单由券商/CTP 拒绝。
- **非目标**：不重写 `md_gateway`/`tq_stream` 架构；不做 CTP 历史 tick 回补；不改变回测/RollPlan/成本模型；不承诺真实 LIVE 下单已验证；`live_execution_capability` 默认 `PASS`，显式空/FAIL 才阻断。

### 多账号在线执行（W-MA，2026-11-14）

（实施状态见 `docs/agents/product.md` W-MA 行；行情分源口径见 `inventory.md §8.8/§8.9`；真实链路验收见 `backlog.md §1.4`）：

- **active + retained 并存**：切换账号不再要求先停旧实例。新账号为 active（新单默认）；旧账号若仍有敞口（持仓 / 保护单 / CLOSE PENDING / 未完成委托）转 retained，继续在线执行减仓、撤单、保护单触发、对账、日切与结算。retained 是派生状态、不落库，由 `AccountRuntimeRegistry` 统一判定；判定查询失败按 `retained=true` 保守保留并限频告警。
- **DRAINING 实例**：旧账号绑定的策略实例转 `DRAINING`，不再产生新 OPEN 意图；切换时取消旧账号未执行的 OPEN/UNKNOWN PENDING，保留 CLOSE（减仓）与保护单。回切不自动恢复 RUNNING。
- **retained 会话**：`trade_gateway` 保留旧账号会话；新开仓/非减仓拒绝（OPEN 拒绝），只减仓、撤单、保护单、对账放行；无 retained 敞口的旧账号才进入 300s drain 窗口。账号 disabled/删除时硬关闭会话并写 HIGH。
- **多账号行情**：`md_gateway` 单进程内按账号建独立 CTP md 会话（独立 `flow_dir`/worker/订阅），容量默认 4，超限 fail-closed；`md:last` 仍 TQ-only，CTP 快照仍按 `account_id + contract` 隔离，不为 retained 新建行情账号。
- **切换预检**：`switch_preflight` 返回 retained/容量与 `blocked_reason`；服务端复核 owner 与 md 会话容量（超限 409、判定未知 422），禁止用“只知道 target”的低估放行。
- **状态**：W-MA-A/B/C/D 已提交；W-MA-E 前端 + Vitest + E2E 完成（`accounts_retained`/`accounts_switch_retained` 5 passed，`ecd9e0b`）；W-MA-F SimNow 双账号真实链路待验（B-017），真实券商段 DEFERRED。双账号切换 318↔1458 真实 PASS（`20261118/intraday-accounts`：md 会话建立/退订、1458 CTP tick、行情/持仓按账号隔离）；带仓 retained/保护/减仓/撤单/断线仍待验，见 `backlog.md §1.4`。

### 保护单归零统一 sweep（F-10-P1-C，2026-11-28）

> 以**成功的柜台持仓快照**为权威。成交后即时快照（`_refresh_position_snapshot`，1s 节流）与 60s 周期对账（`_reconcile_session` / 单账号兼容 `_reconcile_once`）拿到快照后，调用 `protective_order_service.cancel_flat_armed_protectives` 统一收敛。人工平仓完成（F-10-P1-A）也复用同一 helper（`target_scopes` 限定 task scope），两套撤销只有一份 SQL/状态机实现；人工路径的 `MANUAL_CLOSE_FLAT` 审计、`manual_close_task_id`、`protective_auto_cancel_*` 契约不变。

- **scope**：`account_id + contract + position_direction`。快照里该 scope 的柜台累计持仓 `> 0` 才算 active；不在 active 的 scope 下所有 `ARMED` 保护单一律置 `CANCELLED`（快照返回空列表 = 整账号 flat，全部撤销候选）。
- **覆盖全来源**：人工、策略维护（`instance_id` 非空）、保护单触发、外部终端等任何导致归零的来源都按同一 scope 收敛，不按 `instance_id`/`created_by` 过滤。
- **触发前无持仓**：`_check_protectives` 在 `claim_triggered` 之前用 `_protective_position` 确认 total<=0 时，不进入 claim→execute→`REJECTED`，而是只把当前行 `ARMED→CANCELLED` 并写 `protective.result`（`reason=NO_POSITION_BEFORE_TRIGGER`，不写 `error`、不调交易所撤单、不按账号批量撤其它行）；行状态已变则幂等 no-op。
- **retained 边界**：retained 账号的外部终端静默平仓不做周期轮询；在重新激活/断线重连时由 `_resync_session → _reconcile_session` sweep 收敛，或该保护单触价时按上一行自动取消。
- **不撤什么**：实例停止但持仓仍在 → scope 仍 active，不撤；其它账号/其它合约/反方向 scope 不受牵连；`TRIGGERED`/`EXECUTING`/`FILLED`/`CANCELLED`/`REJECTED` 不动。
- **换月跳过**：scope 命中非终态 `RollPlan`（old/new 合约）、或行 `roll_plan_id` 仍属于非终态计划 → 跳过并记录 skipped（`ROLL_IN_PROGRESS` / `ROLL_ROW`），不撤换月保护单。计划已终态或不存在的残留 `roll_plan_id` 不再永久保护，按 flat scope 正常撤销（终态换月残留行可被 sweep 清理）。
- **只改 DB**：`ARMED → CANCELLED`、不写 `error`、不调交易所撤单；逐行写 `audit_log(action="protective.auto_cancel")`，detail 含 account/contract/direction/protective_id/instance_id/symbol/oco_group/kind/quantity、`before_status/after_status`、`reason=BROKER_FLAT_CONFIRMED`、`source=FILL_SNAPSHOT|RECONCILE_SNAPSHOT`、`snapshot_at`。0 行不写审计，重复 sweep 幂等不重复审计。
- **fail-closed**：会话未 ready / 持仓查询失败 / 快照不可用 → 绝不按 flat 处理，保护单保持原状态；sweep 异常只告警，不拖垮成交/对账/保护单，下一轮重试。
- **新单宽限**：`PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS=30`，`created_at` 晚于 `now-30s` 的 ARMED 与 `created_at` 缺失（fail-closed）一律不撤。成交后 CTP 持仓查询可能尚未反映新开仓，旧 flat 快照不得误撤 FillWriter 刚创建的保护单；宽限对所有来源一致（不按 `instance_id` 区分），下一轮成功快照再判断。
- 不新增高频 CTP 查询：只用现有成交后快照与周期对账快照；也不做历史孤儿单独清扫批次（新 sweep 首次看到旧 ARMED + 柜台 flat 时按同一逻辑撤销，无需迁移）。

### 自动移仓（RollPlan，2026-11-21）

> 永久口径（原设计页已删除）。实现：`46e2bdf`（后端）/`258154f`（前端 `/rolls`）/`8a1c39a`（换月后 CLOSE 按 ownership 合约报单）；迁移 `c7d8e9f0a1b2`。真实 T3 未验，待办见 `backlog.md §1.4`。

- **触发唯一**：事件源为 16:30 maintenance 刷新/校验后的 `roll_events_validated`（`verified=true`、`validation=ok`、`ts` 属最近已收盘交易日），且与 `main_contract_service.resolve(symbol)` 一致。未验证/文件缺失/校验失败/矛盾 → 不生成计划，写 HIGH `ROLL_VALIDATED_UNAVAILABLE`；盘中采样只作校验与观测，不触发。**`ts` 语义**：`ts` 是**换月交易日首根锚点**（有夜盘品种 = 前一自然日 21:00；无夜盘商品 = 09:00；金融 CFFEX = 09:30），仅用于价格校验与前端标记，**不代表执行/成交时刻**；回测/实盘按事件所属交易日的首根 bar 执行，不得按 `bar.contract` 变化或 `ts` 当根触发（差约 12 小时，会产生约等于价差的单根假浮亏）。
- **时序**：16:30 只判定并建 `RollPlan`（`WAITING_EXEC_BAR`），**不在收盘后立即下单**；执行在事件后第一个可交易 1m final bar 的 `open`；实盘成交允许晚于该 bar，但不市价追单、不补历史 bar。执行窗口由 `trading_calendar` + 品种 session + 账号 `ctp_session_profile` 决定。
- **强制顺序**：等执行 bar → 撤旧保护 → 平旧 → 开新 → 重建保护 → ownership 迁移 → `COMPLETED`。旧腿未全部成交（或未确认撤单）前禁止开新；任何时刻该品种同向净敞口不得超过移仓前。终态仅 `COMPLETED`/`MANUAL_REQUIRED`/`CANCELLED`。
- **归属**：策略仓按活动 `strategy_position_ownership.remaining_qty` 精确搬迁并更新同一行；平旧成交**不递减** `remaining_qty`（记 `closed_for_roll_qty`），开新成交后 `contract=new`、`remaining_qty=策略组实际开新量`。手工仓/系统外仓统一按非策略账号仓搬迁，**不创建 ownership**。系统外仓以 `broker_positions` 的合约/方向/数量/**柜台均价**识别：有均价按 `BROKER_AVG` 纳入，均价缺失标 `COST_UNKNOWN` 不自动迁移并转人工；外部终端保护单系统不可见，不迁移、只 HIGH 告警/人工，不得声称已迁移。
- **超限缩量**：旧仓全平，新仓 ≤ 策略单品种上限，差额记 `ROLL_REDUCED_BY_POSITION_LIMIT`；不把剩余留在旧合约、不超限补开。
- **保护单**：按**价差**迁移，`新触发价 = 新仓成交均价 + (旧触发价 − 旧仓开仓基准价)`（旧基准价优先柜台均价）；OCO 整组同成同败；tick 未对齐/越过允许范围/基准价缺失 → 不迁移、恢复旧单并 `MANUAL_REQUIRED`；开新后保护重建失败 = 裸仓 CRITICAL `ROLL_PROTECTIVE_REBUILD_FAILED` 并暂停该实例新开仓。
- **retained 账号不自动移仓**（开新会被 Router 拒绝），写 HIGH `ROLL_RETAINED_SKIPPED`，只允许人工平旧。
- **失败与幂等**：拒单/部分成交/断线/对账未过复用普通开/平仓风险处理，有限重试后转人工或停实例；幂等键由 `plan_id` 派生；重启从 DB + 柜台快照重建、先对账，无法判定转 `MANUAL_REQUIRED`。策略门控：`rolling_plan_id` 非空期间该实例对该品种 OPEN/CLOSE 意图返回 `ROLL_IN_PROGRESS`。
- **同源与成本**：回测与实盘共用 domain `RollPolicy`（16:30 决策、执行 bar、数量/方向、价差保护单、超限缩量）；平旧/开新按 `CostProfile` 计费，报告/计划单列 `roll_cost`。内置回测（含 `/scan`）与用户策略同源加载 `roll_events_validated.json`（`_load_scoped_roll_book`，按区间裁剪），按交易日首根 bar 执行；`roll_cost` 只含两腿手续费，换月基差由真实平/开进 PnL、不单列。
- **接口/表**：`roll_plans`/`roll_legs`、`protective_orders.roll_plan_id/roll_source_protective_id`、`strategy_position_ownership.rolling_plan_id`/`closed_for_roll_qty`；`GET/POST /api/rolls` 与 `retry`/`manual-resolve`/`cancel`，`dry_run` 只返回预检。

### 交易成本模型（CostProfile，2026-11-21）

> 永久口径（原设计页已删除）。实现：A1/B1/B2/A2/C1/C2/D 离线批次完成（R1 2678、MIG 72、成本页 E2E 10、回测成本 E2E 4、`vue-tsc`），迁移 `a9b8c7d6e5f4`；真实结算单校准未做，待办见 `backlog.md §1.4`。

- **单一出口**：`CostModel` 是唯一实现点（经典回测、IR/CODE 回测、实盘 R-10/保证金校验、移仓成本共用），禁止在 broker/executor 复制公式；金额一律 `Decimal`，乘数必须来自 `Instrument.multiplier`。
- **默认口径**：手续费 = 交易所标准 + 0.01 元/手（按额模式先算成交额再加 0.01 元/手）；保证金默认交易所标准、不加收；滑点默认 0（可配 `TICKS`/`BPS`）；节假日保证金按交易所公告/规则，回测与实盘同源。旧回测任务不保留 legacy 1 tick/10 元兼容。
- **版本化与可复现**：`instrument_cost_profiles(symbol, effective_from)` 唯一，同 symbol 取 `effective_from <= trade_date` 的最新版本；回测启动冻结全部 profile 版本 + 滑点参数到 `backtest_runs.request.cost_snapshot`，报告引用同一快照并披露 `source`/版本/成本合计/保证金峰值。
- **source 语义**：`EXCHANGE_DEFAULT`（交易所标准近似）/`MANUAL`（手工近似）/`BROKER_SETTLEMENT`（经真实结算单校准）。seed 覆盖 registry 全 86 品种（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似，`effective_from=2020-01-01`），近似行不得标 `EXCHANGE_DEFAULT`；未经结算单校准时报告只作相对比较，禁止对外宣称"逐笔实盘同源"。
- **同源边界**：同源指费率配置/计算公式同源，不指逐笔金额同源——CTP 成交回报无 `Commission`（B-003 EXEMPT），实盘金额以柜台/结算单为权威，禁止从 profile 反推写入 `trades.commission`。
- **实盘校验**：R-10 与出口使用 profile 保证金率；估算 vs 柜台 `CurrMargin` 偏差 >10% 写 HIGH `MARGIN_ESTIMATE_DRIFT`（只告警，柜台权威）。
- **管理员手工维护（2026-11-26 用户裁定）**：成本配置仅管理员可访问/修改（与用户管理同权），普通用户不可见/不可改；不做真实结算单自动校准。保证金率等无可靠接口字段由人工维护；结算只在结算界面展示，不嵌入成本页。`BROKER_SETTLEMENT` 校准与 `publish-settlement` 不再作为当前验收阻塞（T3-COST `EXEMPT`）。
- **验收口径**：离线计算/配置 UI/回测同源已验；真实结算单自动校准按用户 2026-11-26 裁定 `EXEMPT`，不阻塞当前交付。

### R-10 策略级保证金风控（永久口径，2026-11-22 固化）

> 来源：原 `wave-12-scene.md §8.2`（已随 12 场景文档收口删除，git 历史保留）；实现 W12-C2 `e0cf3d1`；需求状态 `VERIFIED_DONE` 见 `requirements/current.md §8.1`。真实柜台保证金率接入为 DEFERRED（`backlog.md §6.1`）。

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

### 挂单 amend 与撤单失败语义（永久口径，2026-11-22 固化）

> 来源：原 `wave-12-scene.md §8.1.4`（已收口删除）；实现 W12-A（C03/C05）；失败文案细化为 `backlog.md §2 P2-18`。

- **活动单过滤**：`GET /api/trading/orders?open=true` 由后端过滤 `status IN ('PENDING','SUBMITTED','PARTIAL') AND filled_quantity < quantity`；同时传 `status` → 422 `ORDER_FILTER_CONFLICT`；账号越权 404。
- **撤单**：仅 `PENDING/SUBMITTED/PARTIAL` 可撤；成功 202，同一事务写 `order.cancel.request` 审计与 `order_outbox`（`command_type=CANCEL`），由 dispatcher 投递；重复撤单/终态 409，订单/账号不存在或越权 404，无激活账号 409；审计/outbox 写入失败 500 且审计已留痕（审计先行）。前端轮询 `GET /orders` 至 `CANCELLED`，超时只提示刷新，不重发撤单。
- **amend 语义**：请求 `{limit_price?, quantity?, reason?}` 至少一项且必须产生变化；语义 = **撤单 + 重下剩余量**。仅 `instance_id='manual'`；仅 `PENDING/SUBMITTED`（**PARTIAL 不允许**，409 `ORDER_NOT_AMENDABLE`）；策略单只允许撤单（409 `ORDER_NOT_AMENDABLE_STRATEGY`）；改价仅 `LIMIT` 单；`quantity` 是目标总数量且必须 `> filled_quantity`，重下量 = `quantity - filled_quantity`。后端写 `order.amend.request` 审计 → 撤单 outbox → 10s 内轮询 PG 至 `CANCELLED` → 以新 `signal_id` 写重下 outbox（不复用旧幂等键）。
- **失败硬约束**：撤单未确认 → **绝不重下**，返回 504 `CANCEL_NOT_CONFIRMED`（旧单可能仍活动）；重下失败 → 旧单已撤，返回 502 `REPLACE_FAILED` 并提示“原挂单已撤销，请手动重新下单”；审计失败即不撤单。新增端点错误体统一为 `{"detail":{"code","message","context"}}`，`message` 为可直接展示的中文，不含 API 原文/堆栈/凭据。
- **前端契约**：撤单/改价/改量居中二次确认；改价/改量 = 撤单+重下；撤单失败不下新单；重下失败提示补偿；成交动态不混入挂单/撤单。

### 交易指令可靠投递（DB Outbox，永久口径，2026-11-24 固化）

> 来源：原 `docs/agents/order-outbox-design.md`（O1～O4 已闭环，设计页按生命周期删除，git 历史保留）。实现提交 `f0b20d4`/`2b41fd5`/`7c1564e`；迁移 `e4f5a6b7c8d9`。永久口径以本节为准。

- **权威与事务**：PostgreSQL `order_outbox` 是交易指令投递意图的唯一权威；Redis 只做传输。producer 的业务记录（`audit_log` 或 `strategy_order_intents`）与 outbox 行必须同一 DB 事务提交，任一失败全回滚，不得事务外补写。
- **硬切边界**：手动 OPEN、策略单、撤单、amend、策略恢复撤单一律写 `order_outbox`，由 `trade_gateway.outbox_dispatch_loop` 投递；不存在 direct publish 或分层回退开关。F-10 `manual_close_runner`、`roll_executor`、保护单触发是**永久例外**（DB 任务/状态机 + 租约 + 幂等，gateway 内直接执行），不得以“统一”为由迁入 outbox。
- **信封与幂等**：消息必须带 `outbox_id`；gateway 对无 `outbox_id` 的旧消息 CRITICAL 级丢弃，不猜。`outbox_id` 与 `idempotency_key` 双唯一；重试/重放复用同一行同一 key；最终防重闸仍是 `orders.idempotency_key` 原子占位。多腿每腿独立行、独立幂等键，批次不保证原子。
- **状态机**：`PENDING → CLAIMED → PUBLISHED → ACKED/REJECTED`；`PENDING/CLAIMED/PUBLISHED` 可因 `expires_at` 到点转 `EXPIRED`，重试耗尽/毒 payload/孤儿占位转 `DEAD`，上层撤销转 `CANCELLED`；非终态行永不删除，终态超过保留期才可清理。dispatcher 用 `FOR UPDATE SKIP LOCKED` + lease，进程崩溃后租约过期重新抢占。手工重放（O3）只允许 `DEAD → PENDING`，且过期行必须 `force` 并重开 `expires_at`（显式传入，或沿用原 TTL 从当前时刻重算），否则 claim 前的 `expire_due` 会立即再次置 EXPIRED。
- **ACK 时机**：`ACKED` = 出口已占位并接管（或订单已存在且已下发），**不等待成交**。柜台拒单仍 `ACKED + BROKER_REJECTED`，订单状态机是拒单权威；出口前业务拒绝写 `REJECTED` 不重发；DB/Redis/CTP 未就绪等基础设施暂态不写终态，退避重发或最终 `DEAD`。`trade.order.status` 回执里 `outbox_status` 是 outbox 行状态（ACKED/REJECTED），`status` 是业务回执（CANCEL_REQUESTED/目标订单终态），两者不得混用。
- **策略单**：`source=STRATEGY` 与 intent/ownership 同一事务；`persist_intents` 跳过的 intent 不写 outbox；实例停止/删除/账号切换/DRAINING 必须把该实例 `PENDING/CLAIMED` 行置 `CANCELLED`；gateway 执行前再次校验关联 intent 仍为 `EXECUTING/UNKNOWN`；outbox 终态回灌 intent，不得永久卡 `EXECUTING`。过期指令绝不执行。
- **撤单/amend**：撤单行以 `target_order_id` 在途部分唯一索引保证同一订单最多一个在途撤单；审计与 outbox 同事务；ACK 表示撤单请求已交柜台，不等待 `orders.status=CANCELLED`。amend = 撤单确认后重下剩余量，旧 CLOSE 同步分支已退役（一律 409 `LEGACY_CLOSE_DISABLED`），平仓只走 F-10。撤单 409（预检终态，或入队时并发窗口 `CancelTargetUnavailable`）必须写 `order.cancel.request` 审计（`result=already_terminal/unavailable`），审计失败不得掩盖 409。
- **配置与归一化**：`outbox_poll_seconds>0`、各计数/时长 `>=1`、`cancel_max_age<=cancel_ttl` 在 Settings 构造期 fail-closed；参数指纹与 payload 冲突比较对数值字段（quantity/价格/距离）做 Decimal 去尾零，等价文本不视为冲突；payload 中与行同源的 `instance_id/contract/symbol/direction/offset/quantity/signal_id/source` 冲突一律 raise，不静默覆盖；迁移 `e4f5a6b7c8d9` 在 `order_outbox` 表缺失时 fail-closed（不静默跳过）。
- **观测与回滚**：结构化日志含 `outbox_id/batch_id/leg_no/idempotency_key/account_id/source/status_from/status_to/attempt/error_code/age_ms`；admin 可查 summary/list/detail；healthz 带只读摘要。硬切后没有“关开关回旧 publish”；回滚只能 `git revert` 删除批并人工处理未终态行，禁止自动忽略 `PENDING/PUBLISHED` 或 downgrade 删除非空表。
- **门禁**：R1 交易子集 + MIG；旧 direct publish/legacy consume/旧 CLOSE/开关 grep 0；真实 T3 覆盖手动 OPEN/撤单/amend/策略单/重启补发（`backend/data/acceptance/20261124/`）。

### 数据来源与关键键

- **PostgreSQL**：`orders`、`trades`、`daily_pnl`、`settlements`、`protective_orders`、`audit_log`、`risk_events`，以及 F-10 的 `manual_close_tasks`、`manual_close_legs`、`manual_close_attempts`。`positions` 表只是可重建快照，API 持仓从柜台快照/`trades` 投影，不读该表。
- **PostgreSQL outbox**：`order_outbox` 是交易指令投递权威（见上节）；生产者不得直接发布 `trade.order`/`trade.order.cancel`。
- **Redis Pub/Sub**：仅作为 outbox dispatcher 的传输通道：`trade.order`（下单指令）、`trade.order.cancel`（撤单请求）、`trade.order.status`（执行/撤单结果）、`trade.fill`（成交回报）、`trade.account`（账号变更）；F-10/roll/保护单例外不走交易指令总线。
- **Redis 快照键**：`{prefix}:trade:account_snapshot:<account_id>`（TTL 14 天，**只读展示最后已知资金**，不参与平仓/锁仓门禁）、`{prefix}:trade:broker_positions:<account_id>`（TTL 180s）、`{prefix}:trade:reconcile:<account_id>`（TTL 120s）、`{prefix}:trade:reconcile:block:<account_id>`（TTL 120s）、`{prefix}:md:last:<symbol>`（TQ-only，TTL 14 天）、`{prefix}:md:ctp:last:<account_id>:<contract>`（账号级 CTP，TTL 14 天）。本项目 `prefix=autotrade`。应用读行情统一经 `QuoteSnapshotReader`，不直读 key；**行情 TTL 只管保留时长，实时性由 reader 按 age 判定**。
- **CTP 柜台**：订单/成交/持仓三家查询（`ReqQryOrder`、`ReqQryTrade`、`ReqQryInvestorPosition`）、资金查询（`ReqQryTradingAccount`）、实时 `OnRtnOrder`/`OnRtnTrade`。
- **Parquet**：日线收盘用于 `DailyPnl` 的浮动盈亏估算（`backend/data/bars/`）。

### 与其他进程 / 页面的关系

- `trade_gateway` 是**唯一交易出口**：人工开仓与策略单先写 DB `order_outbox`，由 gateway 内 dispatcher 投递 `trade.order`，不由 API 直连 CTP；保护单触发与 F-10 人工平仓任务均由该进程执行。切换账号后旧账号若有敞口以 retained 会话继续执行减仓/保护/对账（OPEN 拒绝），旧实例 DRAINING；见「多账号在线执行（W-MA）」。人工平仓任务不经过 `trade.order` 总线：网关 `_manual_close_loop` 按 DB 任务/租约领取，直接调用 `session.executor.execute`（只减仓路径）。
- `api_dashboard` 的 lifespan 启动 `FillWriter`（`trade.fill → orders/trades`）与 `BarAccumulator`；`FillWriter` 停机期间 pub/sub 成交会丢，由 trade_gateway 重启同步补拉。
- `strategy_core` 每 60 秒调用日切，北京时间 21:00 后才写 `DailyPnl`；`maintenance` 每日 16:30 只做行情补缺、周期聚合、生命周期清理与数据校验，**不写 `DailyPnl`、不做交易结算**。
- 页面关系：`/market/:symbol` 下单面板创建人工平仓任务（`close-tasks`），平仓按实际持仓合约（F-03 已提交 `83f3832`）；`/dashboard` 持仓表只读、点击行进入品种详情（无行内平仓）；开仓仍调用人工下单 API；`/dashboard` 工作台「保护单」Tab 展示/管理保护单（旧 `/protective-orders` 已删除、深链 404，后端 API 保留）；`/settlements` 展示/导入结算单；`/accounts` 决定当前激活账号。页面自身的操作/展示条目见对应 `docs/features/*.md`，本文件不重复。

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

## 操作走查清单

| # | 验证项 | 操作/证据（API/命令/日志/SQL） | 预期 | 用户判定 |
|---|---|---|---|---|
| 1 | 人工下单审计先行与单一出口 | `R1:test_manual_order.py::test_manual_order_writes_audit_log`、`test_manual_order.py::test_place_order_publishes_command`；`SQL:SELECT action,actor,detail FROM audit_log WHERE action='manual_order' ORDER BY id DESC LIMIT 5;`；代码 `manual_order.py:265-452`、`bus.py:65-70` | `POST /api/trading/orders` 在同一事务写 `audit_log(action=manual_order, actor=当前用户)` 与 `order_outbox`，detail 含 contract/direction/offset/quantity/price_type/limit_price/signal_id/account_id/plans/position_source/broker_snapshot_checked_at；dispatcher 再投递 `trade.order`；审计/outbox 失败不投递；API 不直连 CTP。 | ⬜ 运行态待复验（R1 全量已通过 `5ecf89f`；交易写操作真实链路见 backlog） |
| 2 | 下单请求契约与基础校验 | `R1:test_manual_order.py::test_unknown_contract_rejected`、`test_limit_without_price_rejected`、`test_market_with_price_rejected`；代码 `manual_order.py:79-93, 268-298`；授权后 `API:POST /api/trading/orders` 分别提交非法样例 | `contract` 1–32、`direction` LONG/SHORT、`offset` OPEN/CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY、`quantity` 1–1000 整数、`price_type` LIMIT/MARKET；未知合约 400；LIMIT 缺 `limit_price` 400；MARKET 带 `limit_price` 400；字段越界/枚举非法 422；非 OPEN 带止损/止盈/移动止损 422；移动止损缺初始止损或 `trail_distance` 422。 | ⬜ 运行态待复验（R1 全量已通过 `5ecf89f`；真实链路见 backlog） |
| 3 | 账号归属与激活账号 | `R1:test_manual_order.py`（文件级）；`API:GET /api/accounts`；`API:POST /api/trading/orders` 在无激活账号时预期 409；代码 `manual_order.py:83-85,158-168,202-204`；`backlog P2-01/P2-02` | 普通用户无激活交易账号时下单返回 409；`ManualOrderIn.account_id` **必填**，普通用户只能下到自有账号，admin 必须显式指定且只校验账号存在（P2-02 DONE `b24836e`）；鉴权/账号列表默认只返回本人账号，admin 显式 `owner_id` 才看他人且只读（P2-01 DONE）。 | ✅ PASS（R0 + 后端定向；P2-01/P2-02 `b24836e`） |
| 4 | 锁仓拦截（应用层禁止锁仓） | `R1:test_lock_guard.py`、`test_manual_order.py::test_opposite_open_rejected`、`test_close_allowed_with_opposite_position`、`test_same_direction_open_allowed`；代码 `lock_guard.py:118-162`、`manual_order.py:302-312`、`trade_gateway.py:606-613` | 已有反向持仓时反向 `OPEN` 返回 409“禁止锁仓”；平仓放行；柜台快照 `ok=false/损坏` 时反向开仓 fail-closed 409；快照完全缺失才回退本地投影并打 warning（来源不可靠）；策略单入口同样检查。 | ⬜ 运行态待复验（R1 全量已通过 `5ecf89f`；真实链路见 backlog） |
| 5 | 平仓前柜台快照与对账可用性（两条路径） | `R1:test_manual_close_service.py`、`test_manual_close_runner.py`、`test_manual_order.py` 快照用例；`REDIS` 读 `trade:broker_positions:<id>` 与 `trade:reconcile:<id>`；代码 `manual_order.py`、`manual_close_service.py`、`manual_close_runner.py` | **用户路径（close-tasks）**：创建时快照可用则按柜台今昨仓规划 legs；快照/对账不可用**不 409**，仍建 `PENDING/UNPLANNED` 任务由后台等待；执行器每轮 attempt 前必须实时柜台持仓查询成功，只减仓、量已裁剪；**不得**用创建时过期 Redis 快照或本地 trades 估算。**旧端点 `POST /orders` 的 CLOSE 分支**仍保留同步 409 fail-closed（flag 默认关闭）。 | ✅ PASS（F-10 真实 CTP；旧端点保持原行为） |
| 6 | 平仓拆单、可平量与执行串行 | `R1:test_manual_close_service.py`、`test_manual_close_runner.py`；代码 `projections.py:346-373`、`manual_close_service.py`、`manual_close_runner.py` | SHFE 类交易所 `offset=CLOSE` 按柜台今昨仓拆为“先平昨、再平今”（legs 串行）；非 SHFE 单笔 `CLOSE`；显式 `CLOSE_TODAY/CLOSE_YESTERDAY` 只生成/校验对应桶；可平不足时创建请求返回 400 并带可平量（toast 的 `remaining` 来源）。任务以 attempt 串行报单，上一 attempt 未决不新报；legs 计划量只减不增。**旧端点逐笔 publish 非原子属于历史路径**（用户 UI 已不调用）。 | ✅ PASS（E2E + F-10 真实 CTP） |
| 7 | 执行结果回流与受理语义 | `R1:test_trade_gateway.py::test_consume_orders_publishes_status`、`test_partial_fill_status`、`test_execution_error_publishes_error_status`；`R1:test_manual_close_runner.py`；`LOG:docker logs --tail 200 devcontainer-trade_gateway-1`；`API:GET /api/trading/orders`、`GET /api/trading/close-tasks/{id}` | **OPEN**：`POST /api/trading/orders` 返回 200 `accepted=true` 只代表已投递，成交由 `trade.order.status`/`trade.fill` 回流。**人工平仓**：`POST /api/trading/close-tasks` 返回 `202 accepted=true + task_id`，由网关后台执行；成交仍走同一订单/成交投影，最终以 `orders`/`trades` 为准；页面无任务 UI。 | ✅ PASS（R1 单测 + F-10 真实 CTP：202 → 平仓 FILLED，任务 COMPLETED） |
| 8 | 订单投影、状态机与订单身份 | `R1:test_order_projection.py` 全部；`test_manual_order.py::test_manual_orders_get_unique_signal_ids`、`test_manual_signal_id_fits_orders_column`；代码 `order_projection.py:51-58, 164-345`、`order.py:72-89`、`adapters.py:549-603`；`SQL:SELECT order_id,status,quantity,filled_quantity,order_ref,front_id,session_id FROM orders ORDER BY id DESC LIMIT 10;` | 提交投影即插入 PENDING 行（三件套可为空，后续补齐）；状态按优先级只向更终态推进：PENDING→SUBMITTED→PARTIAL→CANCELLED/REJECTED→FILLED（迟到成交可把 CANCELLED/REJECTED 纠正为 FILLED）；`orders.quantity` 只来自提交/委托回报，成交累计不会撑大；`order_id=instance_id-idempotency_key`；人工单每次请求唯一 `signal_id`（`manual-` + 24 hex，31 字符，不超 varchar(32)）；执行器每轮 `round_id` 唯一；重复投影按 order_id 幂等。 | ⬜ 运行态待复验（R1 全量已通过；只读订单历史见 system-readonly-0104） |
| 9 | 成交落库（FillWriter） | `R1:test_fill_writer.py::test_persist_creates_order_and_trade`、`test_per_fill_quantity_and_cumulative_order_total`、`test_duplicate_trade_id_is_idempotent`、`test_missing_submit_projection_marks_quantity_unknown`、`test_fill_account_mismatch_rejected`、`test_bracket_failure_rolls_back_fill`、`test_fill_with_stop_loss_creates_oco_bracket`；代码 `fill_writer.py:190-363`、`api_dashboard.py:52-68`；`SQL:SELECT trade_id,quantity,commission,trade_date FROM trades ORDER BY id DESC LIMIT 10;` | `trade.fill.quantity` 是本笔量、`filled_quantity` 是订单累计量；`trades.quantity` 只落本笔；`(account_id, trade_id)` 幂等，重复回报不重复插入/不重复累计；缺提交投影时成交仍落库，但订单以本笔量占位、状态 PARTIAL、`reject_reason` 标记“委托量未知”；成交账号与订单归属不一致拒绝落库并写 CRITICAL `FILL_ACCOUNT_MISMATCH`；开仓成交与保护单创建同事务，保护单失败回滚成交；api_dashboard 停机期间 `trade.fill` 会丢，靠重启补拉。 | ⬜ 待复核：历史 6 条 trades trade_date/trade_id 为空（system-readonly-0104/25-26）；R1 全量已通过 `5ecf89f` |
| 10 | 超量成交与委托量不变量 | `R1:test_order_projection.py::test_overfill_is_reported_and_quantity_unchanged`、`test_reconciliation.py::test_overfilled_local_order_is_reported_by_reconciliation`、`test_execution.py` 超量用例；代码 `order_projection.py:267-345`、`execution.py:270-293`；`SQL:SELECT rule,severity,detail FROM risk_events WHERE rule='ORDER_OVERFILL' ORDER BY id DESC LIMIT 5;` | 成交累计超过委托量时写 CRITICAL `ORDER_OVERFILL`，`orders.filled_quantity` 被限制在 `orders.quantity` 内，订单保持/推进到 PARTIAL 而非 FILLED，对账可报出超量；执行层超量另有 `overfill_sink` CRITICAL。 | ⬜ 运行态待复验（R1 全量已通过 `5ecf89f`；真实链路见 backlog） |
| 11 | 本地持仓投影（今昨 / 桶 / 双向） | `R1:test_projections.py` 全部；代码 `projections.py:30-36, 107-320`；`SQL:SELECT o.contract,o.direction,o.offset,t.quantity,t.price,t.ts FROM trades t JOIN orders o ON t.order_pk=o.id ORDER BY t.ts;` | 交易日 21:00 边界；历史成交按**每笔自身交易日**滚动今昨桶，重放不会用单一 now 误判；`CLOSE_TODAY` 只扣今仓、`CLOSE_YESTERDAY` 只扣昨仓、通用 `CLOSE` 先昨后今；`OPEN` 反向先抵消对向腿（净额法，与“应用层禁止锁仓”一致）；输出 LONG/SHORT 两腿，`avg_price` 按桶成本结转。 | ⬜ 运行态待复验（R1 全量已通过 `5ecf89f`；真实链路见 backlog） |
| 12 | 柜台 / 本地持仓来源与聚合 | `API:GET /api/trading/positions?account_id=$ACCOUNT_ID`；`R1:test_trade_gateway.py::test_local_snapshot_returns_three_tuple`；代码 `trading.py:163-313`；`REDIS` 读 `trade:broker_positions:<id>` | 返回 `positions`、`local_positions`、`broker_positions`、`source=BROKER/LOCAL`、`broker_available`、`broker_ok`、`broker_checked_at`、`aggregate`；有柜台快照即用柜台作为展示权威（今昨以柜台 `TodayPosition/YdPosition` 为准），本地投影只保留诊断；`instance_id` 过滤时只返回本地；默认只返回当前用户自有账号（`scope=self`），admin 需显式 `owner_id`/`account_id`/`aggregate=true` 才查看他人或聚合，且只读（P2-01 `b24836e`）。快照键存在但 JSON 损坏时显式返回不可用（`broker_available=false` + `error=corrupt_snapshot`），不再伪装成 `BROKER` 空持仓（F-08 已修）。 | ✅ PASS（F-08 已随 D 批提交 `021a050`；`test_trading_router.py` 覆盖） |
| 13 | 对账状态键与查询 | `REDIS` 读 `trade:reconcile:<id>` 与 `trade:reconcile:block:<id>`；`API:GET /api/trading/reconciliation?account_id=$ACCOUNT_ID`（仅 admin）；`R1:test_trade_gateway.py::test_write_reconcile_status_uses_per_account_keys`；代码 `trade_gateway.py:93-101, 500-539`、`trading.py:787-893` | 账号级键 `trade:reconcile:<account_id>` 含 `ok/status/checked_at/position_diffs/order_diffs/trade_diffs/warnings`，TTL 120s；`trade:reconcile:block:<account_id>` 值 `0/1`，TTL 120s；A 账号失败不覆盖 B；查询接口仅 admin；无 `account_id` 时聚合全部账号，`ok` 要求所有已知账号都 true；账号键缺失时兼容旧全局键并标注 `source=legacy`，legacy 只展示、不参与 `ok` 聚合；未知键返回 `ok=false/status=unknown`。 | ✅ PASS（E-03 复核 2026-11-06 22:36 ok=true；perm_reconciliation 403） |
| 14 | 对账判定规则 | `R1:test_reconciliation.py` 全部；代码 `reconciliation.py:100-121, 166-307, 351-398` | 持仓按 `(contract, direction)` 比较净数量：**总持仓不一致才阻断**；今昨仓不一致只进 `warnings`，不阻断报单（7x24 虚拟交易日以柜台为准）；委托按 `(FrontID, SessionID, OrderRef)` 三件套匹配状态/委托量/成交量，缺三件套明确报 diff；成交按 `(contract, direction, offset)` 聚合，以柜台 `TradeDate` 为对账口径；柜台 `OrderStatus=5` 仅在本地已撤/快照 `5+3` 等条件下视为撤单，不用本地终态掩盖柜台活动单。 | ✅ PASS（E-03 复核 2026-11-06 22:36 position/order/trade_diffs 全空） |
| 15 | fail-closed 阻断范围与恢复 | `R1:test_trade_gateway.py::test_account_router_rejects_missing_or_unreconciled`、`test_router_rejects_old_reconciled_after_session_restart`、`test_account_router_allows_reduce_only_when_unreconciled`、`test_account_router_rejects_reduce_only_when_resync_incomplete`、`test_failed_resync_blocks_periodic_reconcile_and_protective_stays_armed`、`test_failed_resync_retries_until_success_and_router_allows`；代码 `trade_gateway.py` `_AccountRouter._session_for(reduce_only=...)`、`cancel(..., reduce_only=True)`；`SQL:SELECT rule,severity,detail,created_at FROM risk_events WHERE rule='RESYNC_STALLED' ORDER BY id DESC LIMIT 5;` | 新报单要求：`account_id` 存在、账号会话存在且 active、epoch 与网关一致、`reconciled=true`、`resync_complete=true`，任一不满足即拒绝并发布 ERROR。**F-09 决策 B**：`reconciled=False` 只阻断新开仓/非减仓；普通平仓/平今/平昨/撤单等只减仓动作在 `resync_complete=true` 时放行（避免对账差异导致无法降风险）；账号未激活、epoch 不一致、resync 未完成仍一律拒绝。保护单执行绕过该路由，只减仓不受 `reconciled` 门控，仍要求会话 ready 与持仓可信；resync 失败按 2/4/8/16/30s 退避重试，持续 >300s 写 CRITICAL `RESYNC_STALLED`。 | ✅ PASS（单测覆盖 B 口径；K-07 文档已统一；F-09 CLOSED） |
| 16 | 保护单服务端校验与状态机 | `R1:test_protective_orders.py` 全部；代码 `protective_order_service.py:29-100, 110-275`、`protective_orders.py:26-115`；`SQL:SELECT protective_id,status,kind,trigger_price,trigger_when,quantity,trailing_mode FROM protective_orders ORDER BY id DESC LIMIT 10;` | 创建校验账号/实例归属、`trigger_price>0`、`quantity>0`、合约元数据、tick 对齐、无持仓 409 `NO_POSITION`、方向相对均价边界；`trigger_when` 由持仓方向+类型决定（多止损 LTE、多止盈 GTE，空反之）；移动止损入口已移除（旧数据可读可撤不可编辑，`TRAILING_DEPRECATED`）；只有 ARMED 可改/撤；状态机为 ARMED/TRIGGERED/EXECUTING/FILLED/CANCELLED/REJECTED，**没有 PAUSED**；创建/修改/撤销写 `audit_log`。 | ✅ CLOSED（F-06 已随 `7210f1d` 的 C07 校验闭环） |
| 17 | 保护单触发、OCO、超量截断、无持仓 REJECTED | `R1:test_protective_engine.py::test_stop_triggers_close_and_cancels_oco`、`test_trade_gateway.py::test_protective_triggers_when_reconciled_false_and_is_idempotent`、`test_protective_partial_fill_rearms_remaining_until_fully_closed`、`test_protective_stale_tick_defers_without_submitting`；代码 `trade_gateway.py:1929-2081, 2099-2508`、`protective_order_service.py:475-533`；`SQL:SELECT status,kind,quantity,error FROM protective_orders WHERE status IN ('TRIGGERED','EXECUTING','FILLED','REJECTED');` | 每 1s 扫描 ARMED；**行情经 `QuoteSnapshotReader` 按账号环境取执行源：LIVE 只读本账号 CTP，SIM 为 TQ/整体切 CTP**；tick 超过 120s、会话未 ready、持仓数据不可信或 LIVE CTP 不可用时保持 ARMED 延后（绝不回退 TQ/品种价）；满足触发价后原子 `ARMED→TRIGGERED`，同 `oco_group` 的 ARMED 兄弟置 CANCELLED；执行计划取 `min(本单数量, 柜台/本地持仓)`，SHFE 类拆今/昨，非 SHFE 单笔 `CLOSE`；触发时持仓为 0 → REJECTED；成交超过计划量写 CRITICAL `PROTECTIVE_ORDER_OVERFILL` 并按计划量截断；部分成交/撤单未确认时剩余量重新 ARMED；触发/OCO/重新武装已补 `protective.trigger`、`protective.oco.cancel`、`protective.rearm`、`protective.result` 审计（已随 D 批提交 `021a050`；F-07 审计单测覆盖）；触发执行真实链路已 PASS（见 B-002/B-006）。 | ✅ PASS（F-07 审计已随 D 批提交 `021a050`，审计单测覆盖） |
| 18 | 移动止损推进 | `R1:test_protective_orders.py::test_trailing_stop_only_moves_favorably`；代码 `protective_order_service.py:398-441`、`trade_gateway.py:2063-2069`；`SQL:SELECT protective_id,trailing_mode,trail_distance,trail_reference,trigger_price FROM protective_orders WHERE trailing_mode<>'NONE';` | 仅 ARMED 移动止损单推进；多头止损只上移、空头只下移；TICKS 距离 = `trail_distance × tick_size`，PERCENT 距离 = `next_reference × trail_distance / 100`；`trail_reference` 持久化；移动发生在触发判断之前，未触发也会更新参考价；移动止损单手改触发价时多头只能上移、空头只能下移。 | ➖ EXEMPT（R-08 已确认移除移动止损） |
| 19 | 保护单崩溃恢复 | `R1:test_trade_gateway.py` 的 `test_restart_restores_protective_params_and_fill_creates_brackets`、保护单 rearm/resync 用例；`test_broker_sync.py::test_broker_snapshot_rebuilds_protective_orders_idempotently`；代码 `trade_gateway.py:1472-1670, 2509-2640`；`SQL:SELECT rule,severity,detail FROM risk_events WHERE rule LIKE 'PROTECTIVE_%' ORDER BY id DESC LIMIT 10;` | 重启同步完成后扫描 TRIGGERED/EXECUTING 的卡单：对账后无持仓 → FILLED；本单剩余 = 父单累计成交量 − 本单已平量，再与当前持仓取小；无父单、成交投影不完整、查询不可信 → 保持原状态 + CRITICAL `PROTECTIVE_RECOVERY_UNVERIFIED`；rearm 前必须撤掉本单残留活动订单，撤单确认不了 → 保持原状态 + CRITICAL `PROTECTIVE_RECOVERY_BLOCKED`；连续 rearm 无进展按 5s 起、上限 60s 冷却，超过 3 次写 CRITICAL `PROTECTIVE_REARM_EXHAUSTED`。 | ⬜ 运行态待复验（R1 全量已通过 `5ecf89f`；真实链路见 backlog） |
| 20 | 撤单 API 契约与审计 | `R1:test_order_cancel.py::test_cancel_route_returns_202`、`test_cancel_publishes_event_and_writes_request_audit`、`test_cancel_terminal_order_is_409_and_idempotent`、`test_cancel_missing_order_is_404`、`test_cancel_without_active_account_is_409`、`test_cancel_audit_failure_blocks_publish`；代码 `trading.py:346-475`；`API:POST /api/trading/orders/<order_id>/cancel` | 非终态（PENDING/SUBMITTED/PARTIAL）返回 202 `accepted=true`；body 可省略，可带 `account_id/reason`；不存在 404；普通用户订单不属于自己 404（不泄露存在性）；终态重复撤单 409 并写 `order.cancel.request(result=already_terminal)`；无激活账号 409；审计先行，同一事务写入 `order.cancel.request` 与 `order_outbox(CANCEL)` 后由 dispatcher 投递，API 不直连 CTP。 | ✅ PASS（R1 单测覆盖 + B-001 真实撤单 PASS） |
| 21 | 撤单执行与终态（B-001） | `R1:test_order_cancel.py` 的 gateway 用例（`test_consume_cancel_routes_to_account_and_audits`、`test_consume_cancel_fail_closed_states`、`test_cancel_end_to_end_projects_cancelled_and_reconciles_clean`）；`LOG` 观察“执行撤单/撤单请求已处理”；代码 `trade_gateway.py`、`backlog B-001` | trade_gateway 按订单账号路由，要求会话 active/reconciled/resync 完成；用提交时的 `FrontID+SessionID+OrderRef` 三件套撤单，缺 OrderRef/会话未就绪/对账未通过一律 fail-closed：写 `order.cancel.result(failed)` 并发布 `trade.order.status(ERROR)`；成功只返回 `CANCEL_REQUESTED`，终态 CANCELLED 由 `OnRtnOrder` 或周期对账 `apply_cancelled_orders_from_snapshot` 落库；前端无订单列表/撤单入口。B-001 真实撤单 `202→CANCELLED` 已 PASS（`backend/data/acceptance/20261109/sim-account-matrix/`）。 | ✅ PASS（B-001 真实撤单 PASS，已移出 backlog） |
| 22 | trade_gateway 重启同步 | `R1:test_trade_gateway.py::test_restart_resync_applies_snapshot_then_reconciles`、`test_restart_resync_query_timeout_keeps_fail_closed`、`test_sync_sessions_runs_full_resync_on_first_connect`；`test_broker_sync.py` 相关；`LOG` 观察“会话重建/重启同步完成/重启同步失败”；代码 `trade_gateway.py:1398-1470`、`broker_sync.py:721-1021` | READY/断线后 session epoch 递增，立即 `reconciled=false/resync_complete=false`；查询 `ReqQryOrder`+`ReqQryTrade`+`ReqQryInvestorPosition`；`apply_broker_snapshot` 补订单/成交，成交按 `(account_id, trade_id)` 幂等，补拉成交**只落 PG、不发布 `trade.fill`**（避免策略重复加仓）；按订单表保护参数重建保护单；完成后 `resync_complete=true` 并恢复卡住的保护单；查询超时/ErrorID 保持阻断并按退避重试，不把“查询失败”当“柜台无数据”。 | ⬜ 运行态待复验（R1 全量已通过 `5ecf89f`；真实链路见 backlog） |
| 23 | 重启 CANCELLED 审计缺口（P2-07） | `SQL:SELECT o.order_id,o.status,o.updated_at FROM orders o WHERE o.status='CANCELLED' ORDER BY o.updated_at DESC LIMIT 10;` 与 `SQL:SELECT detail,created_at FROM audit_log WHERE action='order.cancelled_from_broker_snapshot' ORDER BY id DESC LIMIT 10;` 对照；代码 `broker_sync.py:135-216`、`trade_gateway.py:1422, 1794`；`backlog P2-07` | 周期对账路径（`apply_cancelled_orders_from_snapshot`，柜台 `OrderStatus=5 & OrderSubmitStatus=3`）会写 `audit_log(order.cancelled_from_broker_snapshot)`；**重启同步路径**的 `apply_broker_snapshot → upsert_order` 同样可把活动单置 CANCELLED；现两条路径都会写 `order.cancelled_from_broker_snapshot`（已随 D 批提交 `021a050`）。 | ✅ PASS（P2-07 已随 D 批提交 `021a050`） |
| 24 | 日切 DailyPnl（21:00 边界） | `R1:test_day_roll.py` 全部；代码 `day_roll.py:36-196`、`strategy_core.py:158-173`、`maintenance.py:26-98`；`SQL:SELECT account_id,instance_id,date,realized,unrealized,equity FROM daily_pnl ORDER BY date DESC,id DESC LIMIT 10;` | `strategy_core` 每 60s 调用；北京时间 <21:00 直接跳过（reason `before 21:00 boundary`）；21:00 后按交易日起点写 `DailyPnl`，按 `(account_id, instance_id, date)` 幂等；realized 取实例 `daily_pnl`，unrealized 按持仓 × 最新日线收盘 × 乘数，equity = `capital_slice + realized + unrealized`；写后 `instance.daily_pnl=0`；同一实例成交跨多个账号 → 不写不清零，实例 STOPPED + CRITICAL `DAY_ROLL_ACCOUNT_AMBIGUOUS` + audit。`maintenance` 16:30 只做行情数据维护，不是日切。 | ⬜ 运行态待复验（daily_pnl 实测 0 行，F-77；R1 全量已通过） |
| 25 | 日终结算快照（15:05 后） | `R1:test_trade_gateway.py::test_settlement_session_equity_uses_balance`；`LOG` 观察“日终结算快照”；`SQL:SELECT account_id,date,source,diff_summary FROM settlements WHERE source LIKE 'ctp:%' ORDER BY id DESC LIMIT 10;`；代码 `trade_gateway.py:1883-1926`、`settlement.py:346-349` | 每个 active 账号每 60s 检查，`should_snapshot` 为北京时间 15:05 后；进程存活期间每账号每天至多写一次，进程重启后可能再次写同一 `(account_id,date,source)` 并覆盖；`source=ctp:<account_id>`；持仓来自柜台快照，`equity` 取 `Balance`（P2-08 缺失时存在回落边界）；写入失败只告警，不阻断交易；同一 `(account_id,date,source)` 覆盖 `diff_summary`。 | ⬜ 运行态待复验（依赖交易时段/会话；E-02 已 SUPERSEDED，见 `git 历史/backend/data/acceptance`） |
| 26 | 结算单导入与对账（B-007） | `R1:test_settlement.py` 全部；`API:POST /api/trading/settlements/import-ctp`、`/import-csv`、`/import`（仅 admin）；代码 `trading.py:656-759`、`settlement.py:181-247, 311-349`；`SQL:SELECT account_id,date,source,diff_summary FROM settlements ORDER BY id DESC LIMIT 10;` | 三个导入 API 均要求 `account_id`；非 admin 403；CTP 标准文本/中英文 CSV/归一化 JSON；对账仅比较该账号本地持仓；结果写 `diff_summary.ok/position_diffs/local_position_count/settlement_position_count/equity/cash`；同 `(account_id,date,source)` 覆盖；CSV 导入已透传行内/表头 `equity`，缺失才显示 `--`（F-31 DONE）；无日期按 Asia/Shanghai 当天回退（F-32 DONE）；不支持 Excel/PDF/券商专有格式（B-007 BLOCKED）；手续费仅作为结算单汇总字段（B-003）。 | ✅ PASS（F-31/F-32 DONE；B-007 扩展格式 BLOCKED） |
| 27 | MARKET 追价与 LIMIT 不追价 | `R1:test_execution.py` 全部；代码 `execution.py:40-60, 136-171, 320-430, 587-653`、`trade_gateway.py:2049-2060`；`LOG` 观察“追价提交/追价结束/撤单未确认”；`backlog P2-09` | 用户显式 `LIMIT+limit_price` 原价提交一次，**不追价、不撤单**，未成交部分留在柜台；`MARKET` 有行情时转为对手价 ± N tick 的 LIMIT 追单，最多 4 轮，累计滑点上限 12 tick；每轮未成交先撤单并等待终态/撤单确认，确认不了就停止重发（宁可少开）；无行情时原样提交一次（`LimitPrice=0` 的风险路径）；保护单必须使用触发时的 tick，tick 过期不发单；**行情由 `QuoteSnapshotReader` 按账号环境选择：LIVE 只本账号 CTP 合约级，SIM 为 TQ/整体切 CTP；LIVE 无 CTP 时不得用 TQ 定价**。 | ⬜ 运行态待复验（R1 `test_execution` 已通过；P2-09 已 SUPERSEDED 并入 F-83/F-80） |
| 28 | 手续费来源与汇总（B-003） | `R1:test_fill_writer.py::test_ctp_commission_persisted_with_source`、`test_missing_commission_persists_zero_with_warning`、`test_zero_commission_persists_zero_with_warning`、`test_broker_sync.py::test_trade_snapshot_missing_commission_counts_and_warns`；代码 `mapping.py:163-211`、`worker.py:101-112`、`fill_writer.py:63-109`、`broker_sync.py` 手续费统计；`SQL:SELECT count(*) FILTER (WHERE commission=0) AS zero_rows,count(*) AS total FROM trades;` | `CThostFtdcTradeField` **没有 Commission 属性**；正常成交经 mapping 落 `commission=0` 且 `commission_source=missing`，补拉按 0 落库并统计缺失；FillWriter 按 0 落库并告警；broker_sync 统计 `commission_missing/commission_zero`；`SUM(trades.commission)` 不能当作真实手续费汇总，只能用结算单/资金流水核对。B-003 状态 EXEMPT（数据源不可得）。 | ➖ EXEMPT（B-003 数据源不可得） |
| 29 | 多账号隔离与越权防护 | `R1:test_trade_gateway.py::test_account_router_routes_by_account_id`、`test_account_router_isolates_reconciled_state`、`test_fill_writer.py::test_fill_account_mismatch_rejected`、`test_protective_orders.py::test_owner_isolated_and_admin_list`；代码 `trading.py:67-72, 267-343, 478-504, 762-784`、`fill_writer.py:228-260`、`protective_order_service.py:101-107, 140-149`；`SQL:SELECT account_id,count(*) FROM orders GROUP BY account_id ORDER BY account_id;` | 下单/成交/持仓/结算/对账全链路带 `account_id`；普通用户只能查本人账号，指定他人 `account_id` 返回 404；管理员可聚合，列表类响应显式 `aggregate=true`（对账接口用 `accounts` 汇总）；成交账号与订单归属不一致拒绝落库并写 CRITICAL；撤单必须匹配订单账号；保护单按 owner/account 隔离；P2-01/P2-02 已 DONE（`b24836e`）：账号/持仓/订单/成交/结算/保护单/摘要默认本人账号，admin 显式 owner 只读；下单/平仓 `account_id` 必填。 | ✅ PASS（multiuser-20261106-012248 iso_*） |
| 30 | 当前环境：对账阻塞（P1-1 环境阻塞） | `REDIS` 读 `trade:reconcile:<active_id>`、`trade:reconcile:block:<active_id>`、`trade:broker_positions:<active_id>`；`API:GET /api/trading/reconciliation?account_id=$ACCOUNT_ID`（需 admin 鉴权后执行）；`LOG:docker logs --tail 60 devcontainer-trade_gateway-1`；`trade_gateway.py:1398-1432`；本次已用 Redis/日志只读核实（2026-11-05 18:38 CST），API 调用待鉴权后执行 | 当前运行态：`trade:reconcile:318` 为 `ok=false`、`status=error`、`error=重启同步失败: 交易会话未就绪`，`trade:reconcile:block:318=1`，无 `trade:broker_positions:318`；trade_gateway 日志每 30s 重试并持续报“交易会话未就绪”；因此平仓预期 409、新报单预期 ERROR/拒绝。按 **P1-1 环境阻塞**处理，不判代码失败；待 SimNow 时段或会话恢复后复验第 5/7/13 条及 B-001/B-002/B-006。 | ✅ PASS（E-03 复核 2026-11-06 22:36 ok=true/block=0，原 P1-1 解除；交易写操作待复验） |

| 31 | F-10 平仓任务创建与 202 | `R1:test_manual_close_service.py`、`test_manual_close_router.py`（若有）；`API:POST /api/trading/close-tasks`；代码 `router/close_tasks.py`、`manual_close_service.py` | 创建任务只做本地校验 + 可选快照读取，落 `manual_close_tasks/legs` 并写审计后返回 `202`；快照/对账不可用仍创建 `PENDING/UNPLANNED`，**不 409 阻塞页面**；同 `account_id+contract+position_direction` 最多一个活跃任务；`client_request_id` 唯一索引防双击；`OPEN` 请求/响应/幂等语义完全不变。 | ✅ PASS（定向 E2E/单测 + 真实 CTP 202 → FILLED） |
| 32 | F-10 重试预算 5 次 / 30 分钟 | `R1:test_manual_close_runner.py`；SQL `SELECT task_id,status,retryable_failure_count,next_retry_at,deadline_at FROM manual_close_tasks ORDER BY id DESC LIMIT 5;` | 同一任务真实失败（`RETRYABLE`）最多 **5 次**；总时限 **30 分钟**（自创建起算，`WAIT` 计时间但不计失败次数）；任一上限到点转 `MANUAL_REQUIRED` 并写 `risk_events`/`audit_log`，不得第 6 次自动报单；`UNKNOWN` 不计数但受 30 分钟约束。 | ✅ PASS（单测；真实 CTP 任务一次成功，重试/超时预算由单测覆盖） |
| 33 | F-10 任务完全隐藏与不自动撤单 | `frontend/tests/e2e/manual-close-async.spec.ts`；DOM/URL 断言；代码审查 runner/gateway | 用户可见区域（持仓表/弹窗/toast/URL/DOM/存储）不出现 `task_id`、重试次数、attempt/leg/子单状态、“平仓中”；确认后弹窗立即关闭、提交非阻塞；失败 toast 仅 `{contract} 平仓失败，剩余 {remaining} 手`，处理中为 `{contract} 平仓处理中`；任务任何阶段不调用撤单接口，遗留挂单由用户“当前挂单”处理。 | ✅ PASS（E2E 4 passed + UI 签收；真实 CTP 全程未撤单） |
| 34 | F-10 重复提交保护 | `R1:test_manual_close_service.py`；API 并发/重复调用 | 四道闸：`client_request_id` 幂等回同一 `task_id`；活跃任务 `409 CLOSE_TASK_ACTIVE`；同账号同合约减仓方向存在非终态委托 `409 CLOSE_IN_FLIGHT`；柜台可平 0 `409 CLOSE_NOT_AVAILABLE`。前端仅提示“处理中”，不产生第二笔超平委托；最终安全边界在网关实时持仓裁剪。 | ✅ PASS（单测/E2E + 真实 CTP 重复提交 409 `CLOSE_NOT_AVAILABLE`，无第二笔委托） |
| 35 | F-10 对账失败 B 口径与开仓 fail-closed | `R1:test_manual_close_runner.py`、`test_trade_gateway.py`；代码 `manual_close_runner.py` | 人工平仓任务可报单前提：会话 active、网关 ready、**实时柜台持仓查询成功**、合约/方向匹配、量已裁剪、offset 只减仓；任一不满足 `WAIT`，不得用过期快照或本地 trades。开仓/非减仓仍走 `_AccountRouter` fail-closed（INV-F10-13/19）。 | ✅ PASS（单测 + 真实 CTP 只减仓路径） |
| 36 | 持仓 `float_pnl` 后端契约 | `R1:test_trading_router.py`/positions 用例；`API:GET /api/trading/positions` | 每行返回 `float_pnl`（字符串或 `null`）与 `float_pnl_source`（`BROKER`/`DERIVED`/`null`）；柜台逐持仓 `PositionProfit` 优先，缺失时后端按快照均价+后端行情计算并标注，均不可得为 `null`；前端只渲染，不自行扣减/计算。 | ✅ PASS（单测；真实 CTP 持仓 BROKER 来源） |

## 已知限制/例外

### 外部阻塞与环境（B-007/B-008 仍 BLOCKED；B-001/B-002/B-006 已 PASS）

- **B-001 真实撤单 `202→CANCELLED`（已 PASS）**：撤单 API、事件、审计、三件套、fail-closed 均有单测与服务端行为；真实柜台终态流转已在 SimNow 7x24 完成（证据 `backend/data/acceptance/20261109/sim-account-matrix/`），backlog 已移出。回归仍可按第 20/21 条复核：挂单 → cancel → 轮询 `CANCELLED`，审计含 `order.cancel.request/result`，对账 `order_diffs=[]`。
- **B-002 真实探针建仓 → 系统平仓（已 PASS）**：331 rb2701 LONG 开仓 FILLED 3043、系统平仓 FILLED 3042，最终 0 仓/0 活动单；证据 `20261111/protective-trigger-direct/` 与 b-c1-gate。历史 E-02 环境阻塞已 SUPERSEDED。
- **B-006 CFFEX / INE 正式时段复测（已 PASS）**：CFFEX IF2612 开/平仓 FILLED、INE sc2612 开/平仓 FILLED，331 最终 0 仓；backlog 已移出。非交易时段失败仍不计代码错误。
- **B-003 手续费真实汇总（EXEMPT：数据源不可得）**：`CThostFtdcTradeField` 没有 `Commission` 属性，逐笔手续费不可得；当前只能落 `commission=0` + `commission_source=missing` 并告警。汇总核对只能依赖结算单/资金流水；第 28 条只验证“缺失可见”，不验证真实金额。
- **B-007 结算单 Excel / 券商专有格式（BLOCKED：样例）**：当前只支持 CTP 标准文本、中英文 CSV 与归一化 JSON；Excel/PDF/券商专有格式需拿到真实样例后再适配。
- **B-008 云端权限与配置（BLOCKED：无云 VM）**：bwrap `SYS_ADMIN+seccomp=unconfined`、2C8G 容量未在云端验证，不判代码失败。
- **P1-1 历史环境：CTP 会话未就绪导致对账阻塞（2026-11-05 快照，已解除）**：2026-11-05 18:38 CST 只读核实：`autotrade:trade:reconcile:318` = `{"ok":false,"status":"error","checked_at":"2026-11-05T10:38:32Z","error":"重启同步失败: 交易会话未就绪"}`，`autotrade:trade:reconcile:block:318=1`，无 `autotrade:trade:broker_positions:318`。**2026-11-06 22:36 复核 `ok=true`、`block=0`，原 P1-1 已解除**；该段仅保留为历史证据，不再代表当前运行态。
- **P2-06 重启瞬态 `ok=false`**：网关重启窗口内柜台快照可能短暂 `ok=false`，页面/验收会看到“对账不一致”或 409；已自动恢复，属于重启瞬态，不单独判代码失败。

### 已登记代码限制（backlog，引用不重复判 ❌）

- **P2-04 拒单 `reject_reason` 为空**：柜台 `OnRtnOrder` 拒单时用 `StatusMsg` 填原因，`StatusMsg` 为空则落库为空；`OnRspOrderInsert/OnErrRtnOrderInsert` 路径会写“CTP 报单错误 …”。当前无法保证每条拒单都有可读原因（`adapters.py:1316-1341, 1380-1408`、`order_projection.py:140`）。
- **对账可观测性与启动预检（`31df2ab`）**：`GET /api/trading/reconciliation` 在旧字段之外返回 `error_class`（NONE/QUERY_UNAVAILABLE/LOCAL_DB/LOCAL_REDIS/SCHEMA_MISMATCH/CONFIG_ERROR/BROKER_DIFF/EXTERNAL_BACKFILL/UNKNOWN）、`last_sync_at`、`last_success_at`、`retry_count`、`next_retry_at`、`external_orders`、`external_trades`、`backfill_stats`；trade_gateway 启动先预检 DB/Redis/关键 schema，失败时写 degraded、退避重试、不建 CTP 会话且不放行开仓。前端账号页有只读对账卡（故障分类/最近成功/重试/补账/差异），没有强制放行入口。fail-closed 不变。reviewer 通过，P2-13 一般项已收口：`next_retry_at` 与周期/预检/resync 实际退避同源；全局 degraded 覆盖账号旧键与聚合；Redis 写失败 pending 补偿；非 dict payload 按 unknown 返回；payload 增加 `block`。
- **P2-05 `InsertTime` 与本地差约 6.5 分钟**：`InsertTime` 是柜台报单时间，`created_at/local_received_at` 是本地接收时间；7x24 SimNow 虚拟时间会造成偏移。已提交 `b292c15`：订单/成交同时显示柜台时间与本地接收时间，原样落库不换算；对账时间窗仍为 600s。
- **P2-07（已修）**：重启同步路径 `apply_broker_snapshot → upsert_order` 把活动单置 CANCELLED 时也会写 `order.cancelled_from_broker_snapshot`；已随 D 批提交 `021a050`。第 23 条保留为回归检查。
- **P2-08 `Balance` 缺失的权益口径**：柜台资金快照缺 `Balance` 时，`account_summary` 保持本地日切/估算权益，`adapters.balance_snapshot()` 内部回落 `_balance`（可能来自 `Available`），结算快照可能把可用资金当权益；展示值可能与柜台不一致（`trading.py:575-596`、`adapters.py:908-931`）。
- **P2-10 `DailyPnl`/`Settlement` NULL 唯一键**：唯一约束包含 `account_id`，PostgreSQL 对 NULL 不冲突；历史/兼容 NULL 行存在并发重复风险，低优先级；当前 API 新写入均要求 `account_id`，不再产生新的 NULL 归属行（`models.py:330-355`、`settlement.py:181-247`）。
- **P2-09 保护单合约级行情（已 SUPERSEDED/CLOSED）**：F-83 已改为合约级确认，F-80 起 LIVE 直接读本账号 `md:ctp:last:{account_id}:{contract}`、SIM 读 TQ 并经 payload `contract` 确认；不再使用品种级价格替代执行（`trade_gateway.py` 的 `_protective_tick` 已接入 reader）。本行只保留历史编号。

### 现状差异与疑似缺陷（只记录，不修复）

- **人工平仓拆单投递非原子（已消除，O4-D 硬切）**：旧端点 `POST /api/trading/orders` 的 `CLOSE*` 同步分支已删除，`offset != OPEN` 在任何副作用前 409 `LEGACY_CLOSE_DISABLED`；平仓只能走 `POST /api/trading/close-tasks`（F-10：任务持久化、attempt 幂等占位、串行重试）。不再存在逐笔 `publish_order_command` 路径，也不保留开关/回滚兼容。
- **F-10 人工平仓异步（DONE/PASS）**：任务表/202 API、后台 5 次/30 分钟、任务完全隐藏、失败 toast、不自动撤单、定向 E2E 4 passed 已实现；**真实 CTP 平仓任务 2026-11-12 PASS**：331 rb2701 开 1 手 @3027 FILLED → `close-tasks` 202 → 平仓 FILLED @3025，持仓 1→0、任务 COMPLETED；重复提交 409 `CLOSE_NOT_AVAILABLE` 无第二笔委托；不自动撤单；清理后 318 active；switch-preflight 修复后 318 有 2 个 BROKER 持仓时返回 2/available=true；UI 签收 PASS；证据 `backend/data/acceptance/20261112/f10-real-ctp/`、`f10-ui/`、`f10/`。开仓 `OPEN` 保持同步不变。**已知边界（F-10-P1 已实现，不改 F-10 DONE 结论）**：人工平仓到 0 **不撤交易所挂单**；同账号/合约/方向的 ARMED **保护单**在归零时自动撤销（审计 `protective.auto_cancel`，含 OCO 兄弟与策略维护单），换月期（非终态 RollPlan）跳过，只改 DB 状态、不写 `error`；真实 CTP T3 待交易时段（`backlog.md` `F-10-P1`，证据 `backend/data/acceptance/20261126/f10p1/`）。
- **保护单自动状态审计（F-07，已修）**：`claim_triggered`（ARMED→TRIGGERED + 取消 OCO 兄弟）、`mark_triggered_result`（FILLED/REJECTED）、`rearm_protective` 现在同事务写 `audit_log`（`protective.trigger`/`protective.oco.cancel`/`protective.result`/`protective.rearm`），已随 D 批提交 `021a050`，并有定向审计单测。
- **持仓接口损坏快照（F-08，已修）**：快照 JSON 损坏时接口显式返回 `broker_available=false` 与 `error=corrupt_snapshot`，不再返回 `source=BROKER` 的空列表；已随 D 批提交 `021a050`，`test_trading_router.py::test_corrupt_snapshot_is_explicitly_unavailable` 覆盖。
- **知识文件与代码冲突（按 AGENTS.md #8，以代码为准）——2026-11-13 已收口**：
  - ~~`docs/agents/ops.md` 写 `trade:reconcile:<account_id>` 新鲜度/TTL 180s~~ **已修**：`ops.md` 现写 120s，`broker_positions` 才 180s（代码 `_write_reconcile_status` 120s）。
  - ~~`docs/agents/backend.md` 账本不变量写“对账失败只阻断新开仓”~~ **已修**：`backend.md` 已按 **F-09 决策 B** 更新为 `_AccountRouter._session_for(reduce_only=...)`——只阻断新开仓/非减仓，只减仓在 `resync_complete` 后放行；见第 15 条。
  - 派发措辞把 `maintenance 16:30` 与“日切”关联；代码 `maintenance.py` 只做行情补缺/门禁/聚合/清理/校验，不写 `DailyPnl`；交易盈亏日切在 `strategy_core` 的 21:00 边界（`strategy_core.py:158-173`、`day_roll.py:42-46`）。本文件按代码描述。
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
