# 待办与阻塞项

> 用途：记录已验收批次之外的补测、外部阻塞、P2 优化；不写进度流水账（进度在 product.md）。
> **唯一真相**：需求状态以 `docs/features/requirements/current.md` 为准；实际行为以
> 代码/运行/测试为准；`page-actions.md`、`test-coverage.md`、`inventory.md`
> 只作证据；git 历史/backend/data/acceptance 是历史验收记录，**不回写**。本表只记录待办、阻塞与批次归属，
> **不承担需求完成状态**；本表中的 DONE 仅表示该待办项已领取/处理，不代表需求已验证。
> **状态口径（待办项，不替代需求状态）**：
> - `DONE`：有证据/已签收 → **移出本表**，历史/证据在 git 历史/`backend/data/acceptance`。
> - `OPEN`：当前真实待办，必须写 owner + 触发/下一步。
> - `PARTIAL`：代码/门禁已过，真实链路/清场待定；写清剩余条件与 owner。
> - `BLOCKED`：外部条件（时段/样例/环境）不可得；写触发条件，**不判代码失败**。
> - `DEFERRED`：不属于当前 12 场景 / B / C1 / D 范围；保留但标注“非当前阻塞 + 触发条件”。
> - `SUPERSEDED`：被新方案替代；写明替代项，不再作为待办。
> - `EXEMPT`：数据源不可得等书面豁免；写原因与复核条件。
>
> 禁止用模糊的“待裁决/待修复/待验证”作为唯一状态；此类条必须落到上述状态并补 owner/触发。
> **完成处理**：验收通过后置 `DONE` 并在同批移出（git 保留）；结果性知识归角色卡，进度归 product.md。

## 1. 待补测（真实链路）

| ID | 项 | 状态 | owner | 触发条件 | 下一步/证据 |
|---|---|---|---|---|---|
| B-002 | W3-05 真实探针建仓→系统平仓 | DONE | test/backend | — | **PASS**：331 rb2701 LONG 开仓 FILLED 3043、系统平仓 FILLED 3042；最终 0 仓/0 活动单；证据 `20261111/protective-trigger-direct/` 与 b-c1-gate |
| B-003 | W2-07 手续费真实汇总 | EXEMPT | backend | 仿真账号提供结算单/资金流水时复核 | `CThostFtdcTradeField` 无 Commission；当前只能 `commission_source=missing` 告警 |
| B-004 | M4-F-2 24 小时 SHADOW soak | SUPERSEDED | test | — | 替代项：B-005 综合 soak（SHADOW 已由 B-015 移除）；历史脚本 `soak_m4f2.py` 已于 2026-11-22 删除，需要时查 git 历史 |
| B-005 | 最终综合 soak（全链路，2026-11-14 重定义） | DEFERRED（非当前阻塞） | test/ops | **W-MA-F（SimNow 双账号 + NSight）通过 + 代码冻结**；冻结期间不改交易/行情/风控/账户/migration | **只跑本重定义范围，不跑旧 soak**（B-004 已 SUPERSEDED；历史 `soak_m4f2.py` 已于 2026-11-22 删除）。范围见 §1.1 |
| B-006 | CFFEX / INE 正式时段复测 | DONE | test/backend | — | **PASS**：CFFEX IF2612 开/平仓 FILLED、IH? 0 仓；INE sc2612 开/平仓 FILLED；331 最终 0 仓 |
| B-007 | 结算单 Excel / 券商专有格式 | **EXEMPT（按用户 2026-11-25 决定，券商只提供文本，不要求 Excel/PDF/专有格式）** | backend/product | 无（不再等待样例） | CTP 标准文本/中英文 CSV 已支持；CITIC 真实单为 CTP 标准文本。Excel/PDF/券商专有格式无接口/样例，按非目标 EXEMPT，不阻塞 S-10/T3-SETTLE。 |
| B-008 | 云端权限与配置验证 | BLOCKED | ops | 有云 VM | 验证 bwrap `SYS_ADMIN+seccomp=unconfined`；单实盘 2C8G 优先 |
| B-012 | F-78 前端 E2E/运行态 | DONE | frontend/test | — | **PASS**：tick 6s/无前缀、真实 signal.outcome、331 `trade.order.status.acct` 3 条 + `trade.fill.acct` 2 条双写捕获 |
| B-013 | F-114 CTP 认证失败自愈 T3 | DONE | backend/test | — | **PASS**：2026-11-13 16:00 窗口恢复；trade 自动重建并完成柜台查询/对账，md 恢复 CTP tick；证据 `backend/data/acceptance/20261113/b013/` |
| B-017 | W-MA-F 多账号真实链路验收（SimNow + 真实券商） | **PASS(SIM)（用户裁定真实券商段以 SimNow 双账号替代）** | backend/test | 真实券商段已由用户裁定替代，不再等待 | **SimNow 段已验证**：`20261118/intraday-accounts` 318↔1458 真实切换、md 会话建立/退订、行情/持仓隔离；2026-11-25 双账号持仓/保护/trade_gateway 重启（`20261125/t3-wma-dual/`）、W-MA-14 页面真实态（`20261125/t3-wma14/`，1 passed）。 |
| F-10 | 人工平仓异步任务真实 CTP 验收 | DONE | backend/test | — | **PASS**：2026-11-12 SimNow 331 实盘仿真 rb2701 开 1 手 @3027 FILLED → `POST /api/trading/close-tasks` 202 → 平仓 FILLED @3025 → 331 持仓 1→0，任务 COMPLETED；重复提交 409 `CLOSE_NOT_AVAILABLE` 无第二笔委托；不自动撤单；清理后 318 active。switch-preflight 修复后 318 有 2 个 BROKER 持仓时返回 2/available=true。F-10 定向 E2E 4 passed、UI 签收 PASS。证据 `backend/data/acceptance/20261112/f10-real-ctp/`、`f10-ui/`、`f10/`；永久口径见 `inventory.md §8.7`、`system-trading.md` 第 31–36 条 |
| B-018 | 结算每日自动导入（柜台拉取） | **DONE(PASS(SIM))**：CITIC 真实单已导入 + 1690 DAY_ONLY G 通道 SUCCESS；真实全窗口/断线/竞态转非阻塞观察 | backend/product/test | 无（真实账号不可得，按 PASS(SIM) 收口） | **2026-11-25 现状**：第三批已实现 `settlement_fetch_jobs` 队列 + `settlement_fetcher` 进程 + G（复用 `trade_gateway` 会话）/D（非 active/retained、非交易时段直连）双通道 + 窗口（2026-11-25 当时 `18:30–23:00`/`08:00–08:50`，2026-11-26 已改按 profile 精确窗口）+ owner lease/节流/错峰 + 登录幂等入队 + 观测 API/CLI/healthz。**CITIC 真实结算单已拉取导入**（`sections_status=parsed`，funds 8 项 + cash_flows 1 行；导出 CSV 200/BOM/17 列；真实行 870），证明柜台可拉取、代码可用。**未完**：真实 CTP 端到端 T3（交易时段 G/D 双通道、窗口边界、断线/空内容、账号切换竞态）、R0 全量、真实券商样例。**B-018 的 SimNow 7x24 空内容现象仍存在**（`ErrorID=0`/`Content` 空，按 `EMPTY` 处理非失败），**但 CITIC 有内容**——不能因 SimNow 空内容判代码失败，也不能因 CITIC 单次导入直接判 DONE。历史行 `settlements.id=396`（2026-11-11）`settlement_positions=NULL`（`source_missing`）保留不删除、不回填。口径见 `settlements.md`、`inventory.md §8.10`；T3 登记 §1.4 T3-SETTLE。**2026-11-26 追加（仍 `PARTIAL`）**：结算拉取改为按账号 `ctp_session_profile` 精确窗口（全局信封 `18:30–23:00`/`08:00–09:30`）——`STANDARD` 主窗 `20:55–23:00`/次日补拉 `08:55–09:20`，`DAY_ONLY` 无主窗/次日工作日 `09:00–09:30`（周五顺延周一），`SIMNOW_7X24` **不拉结算单**（入队/登录补拉/启动补拉/人工 retry 全跳过，遗留 job `CANCELLED(UNSUPPORTED_PROFILE)`）；自动入队覆盖所有有凭证的 `STANDARD`/`DAY_ONLY`（active+inactive）；inactive 在精确窗口内走 D 直连，retry 允许；SIMNOW 仍跳过。证据（实现者报告，非 T3）：backend 定向 283 passed、MIG 10 passed、前端 `vue-tsc` exit 0 + Vitest 11 passed、reviewer 复审通过（严重 0），迁移 `c6d7e8f9a0b1`（down_revision `e9f0a1b2c3d4`）。**2026-11-26 开盘实测（1690 DAY_ONLY）**：08:19 部署迁移并显式设 1690=`DAY_ONLY`；td **08:55:06** ready、md **08:55:12** ready、08:55:17 对账通过；09:03:15 `job=3 / 2026-11-25` 经 G 通道 **SUCCESS**（9599B），导入 `settlements.id=875`（`source=ctp`、`parse_status=parsed`、Balance=997850.57、Commission=2649.43）；证据 `backend/data/acceptance/20261126/t3-settle-dayonly/`。**2026-11-26 追加代码**：fetcher 新增每本地交易日一次定时入队（窗口外执行、日历异常 fail-closed）；`settlement_fetch_jobs` 增加 `ctp_session_profile` 快照列（迁移 `d7e8f9a0b1c2`），profile 切换重写旧 PENDING 窗口；证据：定向 85 passed、MIG 101 passed、R0f 3697 passed、reviewer 通过。**331 STANDARD（inactive）直连探针**：2026-11-25 正式结算有内容，导入 `settlements.id=876`（m2701+rb2701、trades 8/closes 4、CSV 20 行/BOM/17 列），证明 STANDARD 内容可得；但 331 未激活，G/窗口未测。**2026-11-26 追加代码 `e146369`**：inactive 账号也自动入队，并允许在精确窗口内走 D 直连（交易时段允许）；331 11-26 job 已排到 21:12–23:00，待真实 D 验证。**未做**：STANDARD 夜盘/补拉真实 G、D 真实链路、断线/空内容、账号切换竞态、retained-only 真实 T3。**代码/单账号窗口实测完成 ≠ 全量 T3，B-018 仍 `PARTIAL`。** |
| B-019 | CTP 行情 / CTP bar / 策略选源 / 保护单回退（CTP-A～E，F-80 扩展） | **PARTIAL（代码/离线完成；真实 T3 未做；R0 未跑）** | backend/frontend/test | 真实 CTP 交易时段 + 标准仿真账号 + 可控断线环境 | **代码完成**：`md.bar.ctp.*` 源频道/MD 健康键、canonical 仲裁 + Parquet `source`（只补缺不覆盖）、LIVE 策略 CTP 优先/TQ 回退 `bar_source`、无 bar 暂停、保护单 MD/TD 独立健康 + TQ≤5s reduce-only、前端来源徽标。**门禁**：R1 2814 passed / MIG 77 / CTP-E E2E 6 / `vue-tsc`。**未做项已完整收敛至 §1.4 T3-CTP**（真实 CTP T3/断线、标准 SimNow 时段、保护单 P0 真实链路、R0 全量、CTP-E 真实证据、AC-CTP-14/18/19/20 留证）。永久口径见 `inventory.md §8.8`、`system-trading.md`「执行行情源（F-80）」、`docs/agents/backend.md`「行情分源（F-80）」；设计页已删除。**R1/MIG/E2E 不等于 T3，不判代码失败** |
| B-021 | SQL/业务日期统一 CST helper | OPEN(P2，非阻塞) | backend | 当前 DB 默认时区已改 `Asia/Shanghai`，但代码里仍有分散的 `astimezone(CST)`/`ZoneInfo`/SQL 日期表达式；未来新增查询容易漏掉北京时间边界。 | **增量化**新增 `now_cst`/`day_bounds_cst`/`trading_day_of`/`sql_cst_date` helper，只覆盖新代码与高风险日期查询（结算/回测/审计统计），不一次性替换全部历史调用；改后补 CST/UTC 跨日边界回归。不要因为 DB 时区已 CST 就删除业务层显式转换。 |

> **2026-12-05 批次 4/5 完成（R-08/R-12 关闭，非阻塞残余）**：**R-08（策略侧更新保护单）/ R-12（OCO 成组表单改价 + K 线单腿拖线）已升 `VERIFIED_DONE`（PASS(SIM)）**，不再是需求缺口；证据 `backend/data/acceptance/202612/batch4/`、`20261205/e12-4-05-strategy-protective-sim/`。**真实 CTP T3（真实柜台触发/成交联动、断线）按用户 PASS(SIM) 口径不做**，作非阻塞观察项登记 §1.4 `T3-PROTECTIVE`；`R1/E2E/真实测试 PG/SIM ≠ 真实 T3`，不宣称真实验收。**B-020（部分平仓后保护单数量联动）已于 2026-12-06 独立完成（见下条），不属本批；B-019/T3-CTP 等既有真实环境项状态不变。**

> **2026-12-06 B-020 完成（部分平仓后保护单数量联动，方案 A，PASS；已移出活跃表）**：`trade_gateway` 在**成功的柜台持仓快照**后统一收敛 ARMED 保护单数量——同一事务内先 `cancel_flat_armed_protectives`（scope 归零→`CANCELLED`），再 `sync_armed_protective_quantities`（active scope→按剩余持仓缩量）；手工单口径=「账号 + 合约（`contract_key` 归一）+ 方向」柜台快照，策略单口径=`instance_id` 本地 trades 投影（会话未 resync 则该组 deferred）。守住的边界：**只缩不增**、零持仓不写 0（交 flat sweep）、OCO 同组取最小后同值、换月非终态跳过、目标行 `SELECT ... FOR UPDATE`、`audit_log(action=protective.quantity.sync)`、同值幂等、失败限频 `RiskEvent(PROTECTIVE_QUANTITY_SYNC, P2, 60s)`、收敛异常不拖垮成交/对账/触发。**宽限口径**：新单只认 `created_at`（`PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS=30`，缺失 fail-closed），成交扩量另用 Redis `{prefix}:protective:qty_expanded:<protective_id>`（TTL = 30s 宽限 + 30s 余量，仅数量扩大时写，读失败整批 deferred）；**不得用 `updated_at` 做宽限**（trailing/策略高频改价会持续刷新，导致部分平仓后保护单永久不缩）。**证据**：`r0f` **4313 passed / 0 failed / 0 error（458.73s，无 warnings summary）**、定向 **32 passed** + 补充 **5 passed**、B020-01～13 **PASS**，B020-14 真实 CTP 部分平仓 **BLOCKED(EXTERNAL)**（2026-12-06 周日非交易时段、无真实 CTP）；证据 `backend/data/acceptance/202612/b020/`（`result.md`、`r0f*.log`、`pytest-*`；另有自动生成 `20261206/b020/`）。**残余**：① 真实 CTP T3 未验，登记 §1.4 `T3-B020`，非阻塞观察、不判代码失败；② 同 scope 多张 ARMED 单只保证单张 ≤ 持仓，总量仍可能超配，靠 `_execute_protective` 的 `min(单量, 持仓)` 兜底（设计明确非目标）。设计页已按生命周期删除（见 git 历史）。**本文档回写未改代码/测试，未 commit。**

### 1.1 B-005 综合 soak 范围（2026-11-14 重定义）

> 触发：**W-MA-F（SimNow 双账号 + NSight）通过 + 代码冻结**。冻结窗口内禁止改交易/行情/风控/账户/migration；任何改动需退出 soak、重新冻结。
> 原则：只覆盖当前真实架构（F-80 分源 + TQ 全量 86 + W-MA 多账号 retained），**不跑旧 soak**（B-004 SHADOW 24h 已 SUPERSEDED；历史 `soak_m4f2.py` 已于 2026-11-22 删除，不作为证据）。

| # | 覆盖域 | 必须验证 | 判定/证据 |
|---|---|---|---|
| SOAK-01 | F-80 行情分源 | `md:last:{symbol}` 仅 `tq_stream` 写；CTP 仅写 `md:ctp:last:{account_id}:{contract}`；`QuoteSnapshotReader` 执行源选择正确；LIVE 无 CTP tick 时开仓/保护单/R-10 均 `quote_unavailable` fail-closed，不回退 TQ/旧价/跨源拼接 | Redis 键写者抽查（grep/日志）+ 定向注入 + 风险事件；长稳期间无跨源字段拼接 |
| SOAK-02 | TQ 全量 86 品种（`52238d7`） | 86 品种 quote + 86×4 K 线（1m/5m/15m/60m）持续订阅/落盘；内存/RSS、重连、`tq_stream` 崩溃恢复；夜盘/日盘切换无缺口或缺口有记录 | `docker stats` 定时采样、进程启动/RSS、Parquet 落盘新鲜度；RSS 无持续增长；证据落 `backend/data/acceptance/<日期>/b005/` |
| SOAK-03 | W-MA 多账号/retained | A active、B retained 并存；retained 判定四类来源（POSITION/PROTECTIVE/CLOSE PENDING/未完成委托）；retained 会话不被切换 stop；敞口清零后 300s drain 才关闭；判定失败按 retained=true 保守；账号 disabled/删除硬关闭 + 取消 PENDING | `account.retained`/`account.hard_closed` 审计、`/api/accounts` runtime_state、会话计数；无 OPEN 误放行 |
| SOAK-04 | CTP 多 md/trade 会话 | 每账号独立 td/md worker 与 `flow_dir`；`MD_MAX_ACCOUNTS`（默认 4）容量上限；超限不挤占旧会话、新账号 `MD_SESSION_CAPACITY` + 切换预检阻断；账号间行情/订单/成交/持仓/对账键不混算 | 进程/目录/键隔离抽查；容量注入测试；A/B 数据不串 |
| SOAK-05 | 切换与保护单 | 切换后旧账号转 DRAINING：不产新 OPEN、继续消费 CLOSE PENDING 与保护单；切换取消旧账号 OPEN/UNKNOWN PENDING、保留 CLOSE；保护单在 retained 会话真实在线触达；回切不自动 RUNNING；切换原子性与幂等 | 切换前后 PENDING/保护单 SQL、审计、真实保护触发；重复 activate 幂等 |
| SOAK-06 | fail-closed | 对账未通过阻断报单；retained 账号 OPEN 拒绝；resync 未完成仅 reduce-only；行情/容量/判定异常全部保守拒绝并写限频风险事件；禁止静默降级到 TQ 或关旧会话 | 故障注入 + 日志/`risk_events`；每个拒绝有可解释原因 |
| SOAK-07 | 重启/断线/对账 | trade/md 网关进程重启、md worker 崩溃、CTP 断线、窗口边界（16:00/09:00）：active+retained 从 DB+柜台快照重建；DRAINING 恢复并继续消费；resync/对账恢复；保护单保持 ARMED 或按规则延后；无重复下单/重复审计 | 重启前后会话/持仓/订单/对账一致；`RESYNC_STALL` 等告警按预期；真实 CTP 窗口内执行 |
| SOAK-08 | 日切/结算 | 日切、DailyPnl、结算与对账覆盖 active+retained 全部会话；跨交易日（含夜盘）不跳过、不降频到失效；时间口径 `datetime.now()` 本地时间 | 日切前后 SQL/日志/结算快照；跨日无重复或漏记 |
| SOAK-09 | 长稳观测 | 心跳、内存、CPU、文件句柄、日志轮转、风险事件/告警可观测；`RLIMIT_CPU` 累计 CPU 是否会杀长稳实例（F-17）；掉线/重连次数与原因可追溯 | 周期采样表 + 日志；F-17 给出结论（足够/需调整，按实现缺陷另立） |

- **验收输出**：逐项 PASS/FAIL/BLOCKED + 证据路径；外部时段不可得记 BLOCKED，不判代码失败；P0 跳过需用户书面同意。
- **非目标**：不替代 W-MA-F 功能验收（B-017 必须先过）；不做真实券商双账号（B-017 真实券商段另列）；不做新功能开发/性能调优；不把旧 soak 结果当证据。

> 已移出本表（DONE，证据见 `git 历史/backend/data/acceptance`）：B-001（真实撤单 PASS）、B-010（F-88/F-89 真实行情 PASS）、B-011（F-87 运行态 PASS）、B-014（账号环境/手动单 PASS）、B-015（SHADOW 移除/BACKTEST PASS）、B-016（绑定/受控切换 PASS）、F-10（人工平仓异步真实 CTP PASS，证据 `20261112/f10-real-ctp/`）。

### 1.2 B8 批次（Strategy IR / 多周期多运行时，已实现，证据收口中）

> 需求：`requirements/current.md` R-23.1～R-23.8（**2026-11-18 夜盘/T3 回写：R-23.1/23.5/23.6/23.7/23.8 `VERIFIED_DONE`，R-23.2/23.3/23.4 `PARTIAL`（R-23.3 仅 LIVE 子段 BLOCKED）**，父项 `PARTIAL`）；契约源：`docs/features/strategy-ir-and-runtime.md`；UI：`docs/features/strategies.md`《策略向导与详情 UI（B8-D）》。
> 本表只记录批次待办与阻塞，**不承担需求完成状态**；验收编号 `W-B8-01`～`W-B8-64`，证据目录 `backend/data/acceptance/<YYYYMMDD>/b8{a,b,c,d,e,f}/`（实际证据在 `20261116/tick-*`、`20261117/*`、`20261118/{c5-*,b8f}`）。
> 共同门禁：`ruff check`、`mypy`、受影响 pytest；R0 只在 B8-E 收口跑一次（不双跑）。每批实现前出 1 页设计，reviewer 只审本批 diff（最多 2 轮）。
> **2026-11-18 回写**：B8-A～E 代码已提交（`3a38a4f`、`f3d446b`、`1254c62`、`62d5279`、`06f3055`、`06c7c50`、`d8f5f8c`、`6c8eb37`）；`D-B8-01` tick 压测 PASS、`D-B8-02` 停运窗口已执行；**B8-F 证据收口已执行（`20261118/b8f`），B8-F-01/02/03 PASS，B8-F-04 保持 BLOCKED（需用户书面决定启用 LIVE）**；后续轮次已修规则卡 `undefined`（P-31 关闭，R-23.6 VD）并补断线/缺口注入、真实 bwrap 越权证据；**本轮 `TestRealBwrapZeroTradeOrderBus` 4 passed（真实 bwrap + 生产 supervisor + 总线替身零发布）→ R-23.5 VD；R-23.2 仍 PARTIAL（bar 缺口注入非真实网络断线）**；R-23.4 夜盘 318 无持仓/无第二 active，未真实下单，保持 PARTIAL。
> **2026-11-20 回写**：**R-23.4 新增两个 T3 PASS**——手工平到 0 释放 ownership（`20261120/r234-limited`，`ce550b6` 基线）与外部持仓不接管（`20261120/r234-external`）；但**换月当时仅 T1 探针发现 CLOSE 合约/价格/回填一致性问题，修复补丁未提交**，**账号隔离仍 BLOCKED**，故 R-23.4 继续 `PARTIAL`，不升 VD。**R-23.2 真实网络断线在隔离 E2E 栈不可注入，记 `BLOCKED`**；bar 缺口注入 3 用例仍只是 T1。B8-F-04 仍 BLOCKED（LIVE 需用户书面决定）。
> **2026-11-21 回写**：**换月已从「stash 未提交」更新为「已实现 + 已部署 SIM」**——`46e2bdf`（后端 RollPolicy/RollPlan/回测/检测/执行/API）、`258154f`（前端 `/rolls`）、`8a1c39a`（换月后 CLOSE 按 ownership 合约报单；原 `git stash@{0}` 已重放并 drop），后端已部署 SIM、主库迁移 `c7d8e9f0a1b2`；门禁 R1 2493 passed / MIG 57 / `vue-tsc` / rolls E2E 5 passed，SIM dry-run 409 `OLD_CONTRACT_NO_POSITION` 无 roll_plans/orders/positions 副作用。**换月真实 T3 仍未验（W-RC-R20～R28 待交易时段），成本模型、前端保护单/策略/持仓联动标记未完成，账号隔离仍 BLOCKED；R-23.4 继续 `PARTIAL`，不得因已提交/已部署升 VD。**
> **2026-11-21 追加（换月 H + 成本离线）**：**换月 F/G/G3/H 完成**——H 的 `/rolls` 页面之外，保护单/策略/持仓/回测详情联动标记已完成；**换月真实 T3（W-RC-R20～R28）仍待交易时段**。**成本模型离线批次 A1/B1/B2/A2/C1/C2/D 完成**（seed 86 全品种：21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似、`effective_from=2020-01-01`；R1 2678 passed、MIG 72、成本页 E2E 10、回测成本 E2E 4、`vue-tsc`），**成本 E 真实结算单校准/T3 未做（仍缺真实结算单与合约级精确费率）**（见 §1.3）。**R-23.4 保持 `PARTIAL`；离线/代码完成不等于 T3。**换月 T3、成本校准、W-MA-F 的真实环境项已集中 §1.4。

| 批次 | 范围 | 状态 | owner | 依赖/触发 | 下一步/证据 |
|---|---|---|---|---|---|
| B8-A | PLAN/IR v1 契约与编译；validate/expand；PLAN↔IR/CODE 一致性；`strategy_versions`/`strategy_instances` 新列；四个新表与索引；旧版本回填 `LEGACY`；旧 pending 重命名归档；数据覆盖检查；**不切换运行时** | **DONE（代码/迁移/单测 + 真实负路径）** | backend/architect | — | `3a38a4f`+`6c8eb37`；迁移 `b8a1c2d3e4f5`/`e8f9a0b1c2d3`；真实 API 负路径 8 项 422 + expand 回灌 hash 一致（`20261118/b8f/f01`）；R-23.1 VD |
| B8-B | IR 回测运行时：事件时钟/排序、闭合 bar/as-of、per-symbol state、单根执行窗口、ownership、lookahead、`IrBacktestEngine`、timeline Parquet、报告扩展 | **DONE（真实样例齐全）** | backend/test | — | `20261118/b8f/f02`：rb 15m→3m、rb 60m→15m、rb+IF 双品种，lookahead/execution PASS、timeline 齐全；R-23.8 VD |
| B8-C | IR/CODE 实盘运行时；tick 执行时钟；`strategy_order_intents` 单根窗口；ownership 实盘；SDK v2 + 私有属性防护；断线/迟到/恢复；账号切换/DRAINING；状态事件/Redis；风控出口 | **SIM 段 PASS；LIVE 能力门禁已启用（2026-11-24 用户授权）；真实实盘段 BLOCKED(EXTERNAL：无真实账号)** | backend/ops/test | LIVE 能力门禁已设 `PASS` 并重载 api_dashboard/strategy_core；真实 `next_open` 待接入真实实盘账号 | `20261118/c5-day-final` IR/CODE 1m→1m 并发 ownership/重启对账 PASS；`20261116/tick-*` tick 压测 PASS；`b8f/f04` LIVE 启动 422 `EXECUTION_CAPABILITY_UNAVAILABLE`；真实 bwrap 5 用例零 intent；**`TestRealBwrapZeroTradeOrderBus` 4 passed（真实 bwrap + 生产 supervisor，总线替身断言零 `trade.order`/零 intent）→ R-23.5 VD**；**LIVE 能力门禁已启用；真实实盘账号未接入，R-23.3 保持 `PARTIAL`（SIM 段 PASS，仅 LIVE 子段 BLOCKED(EXTERNAL)）** |
| B8-D | state/events/ownership/timeline API；前端 IR 规则/条件树/状态机表格/动作/执行/冷却/参数；CODE PLAN 元数据；常用策略自动 PLAN；预设预览；实例状态面板；回测时间线；LEGACY 只读；未声明；`vue-tsc`/Vitest/E2E | **DONE（P-31 已修复，R-23.6 VD）** | frontend/ui/test | — | `3a38a4f` 前端组件 + 真实浏览器规则页/实例面板 2 passed（`b8f/f03`）；`irActionLabels` 回查完整 IR、`irRuleActions` 遍历 `state.on[].actions`，真实浏览器断言 `开多（按风险）` 且无 `undefined`，Vitest 25 passed（工作区） |
| B8-E | 旧实例硬停运与 LEGACY 只读切换；旧 pending 归档/重命名；旧运行时/旧 pending 引用删除；历史回测只读；报告/事件版本兼容；性能/写放大；迁移演练；R-23/R-11.9 回写材料 | **DONE（LEGACY 真实拒绝已补）** | backend/ops/test | — | `d8f5f8c` 删 `strategy_worker`/旧 pending；LEGACY 启动真实 422 + supervisor 拒绝/审计/RiskEvent、首 IR SIM RUNNING（`b8f/f03`）；R-23.7 VD |

| 剩余证据项 | 内容 | 状态 | owner | 触发/下一步 |
|---|---|---|---|---|
| B8-F-01 | R-23.1 真实 API 负路径 + expand 一致性 | **DONE/PASS** | backend/test | `20261118/b8f/f01`；R-23.1 VD |
| B8-F-02 | R-23.2/8 多品种与规定样例 | **DONE/PASS（R-23.2 仍 PARTIAL）** | backend/test | `20261118/b8f/f02`；R-23.8 VD；`TestMultiRuleGapRecovery` 3 用例（bar 缺口注入）。**2026-11-20：真实网络断线场景 `BLOCKED`**——隔离 E2E 栈不启动/不注入真实 `md_gateway`/TQ 断线，现有注入仅 T1，不足以升 VD；触发=可控真实行情网关断线环境 |
| B8-F-03 | R-23.6/7 前端真实浏览器 + LEGACY 拒绝/首实例运行 | **DONE/PASS（P-31 已修复）** | frontend/test | `20261118/b8f/f03`；R-23.7 VD；R-23.6 已由后续轮次修 `undefined` 并升 VD（真实浏览器断言 + Vitest 25） |
| B8-F-04 | R-23.3 LIVE 能力门禁启用决策：tick 压测已 PASS，是否设 `live_execution_capability=PASS` 并做真实 LIVE `next_open` | **决策已执行（2026-11-24 用户授权）：`settings.live_execution_capability` 默认值已改为 `PASS`，当前 env 未设置该键，走代码默认值；已重载 api_dashboard/strategy_core；真实 LIVE `next_open` 仍 BLOCKED(EXTERNAL：无真实实盘账号)** | user/ops | 能力门禁已开放，不再以 422 拒绝 LIVE 实例；接入真实账号后补真实 `next_open`/双账号带仓证据；R-23.3 已按用户裁定 PASS(SIM)/VD |
| B8-T3-01 | R-23.5 订单总线 T3：恶意 CODE 经生产 supervisor 不发布 `trade.order` | **DONE/PASS（工作区未提交）** | backend/test | `TestRealBwrapZeroTradeOrderBus` 4 passed：真实 bwrap、不 mock `SandboxProcess`，走 `StrategySupervisor._consume_live_bars`；私有属性/负数手数/抢归属/平他人四类均零总线发布、零 intent（总线替身断言零调用）；R-23.5 VD |
| B8-F-05 | R-23.4 持仓归属子场景（手工平到 0 / 外部不接管 / 换月 / 账号隔离） | **PARTIAL**：手工平到 0、外部不接管 **T3 PASS**；换月 **F/G/G3/H 完成（H 含保护单/策略/持仓/回测联动标记），真实 T3 待交易时段（W-RC-R20～R28）**；账号隔离 **BLOCKED** | backend/test | **PASS 证据**：`20261120/r234-limited`（实例 1 手 LONG FILLED @9858 → 手工平 FILLED @9855 → `OWNERSHIP_RELEASED external=true reason=FLAT` → 柜台 0 仓；代码基线 `ce550b6`）、`20261120/r234-external`（外部手工 1 手、ownership 0 行；IR 实例 3 根 bar 均 `RECOVERY_OPEN_BLOCKED`、实例订单 0/ownership 0、柜台未加仓，结束平至 0）。**换月**：已提交 `46e2bdf`（后端 RollPolicy/RollPlan/回测/检测/执行/API）、`258154f`（前端 `/rolls`）、`8a1c39a`（换月后 CLOSE 按 ownership 合约报单；原 stash 已重放并 drop），部署 SIM、迁移 `c7d8e9f0a1b2`，门禁 R1 2493 passed / MIG 57 / `vue-tsc` / rolls E2E 5 passed，dry-run 409 `OLD_CONTRACT_NO_POSITION` 无副作用；**真实 T3 未验（待交易时段）；成本模型离线批次已完成但 E 真实结算单校准/T3 未做（§1.3）；前端保护单/策略/持仓/回测联动标记已完成**；**账号隔离**：需第二 active/真实双账号带仓，当前 BLOCKED。**R-23.4 保持 PARTIAL，不得因 2 子场景 PASS 或已提交/已部署升 VD** |

### 1.3 交易成本模型批次（RC-A～D 完成；RC-E/T3-COST 按用户裁定不做）

> 口径：`docs/features/system-trading.md`「交易成本模型（CostProfile）」（批次编号 Wave RC-A1/A2/B/C/D/E，非需求号）；真实环境验收见 §1.4。
> **2026-11-21 状态**：离线批次 **A1/B1/B2/A2/C1/C2/D 完成**——领域 `CostModel`、`instrument_cost_profiles` 落库与 API、经典+IR 回测接入、前端成本配置页/回测披露、实盘同源；seed **86 全品种**（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似，合约级费率仍为近似值）、`effective_from=2020-01-01`；门禁 **R1 2678 passed / MIG 72 / 成本配置页 E2E 10 / 回测成本 E2E 4 / `vue-tsc`**。**2026-11-26 用户裁定：T3-COST/RC-E 不再做真实结算单自动校准；成本配置只保留管理员手工维护，保证金率等无可靠接口字段由人工维护；结算不嵌入成本页。**

| 批次 | 范围 | 状态 | 剩余/触发 |
|---|---|---|---|
| RC-A1 | 成本领域内核（手续费/保证金/滑点/fail-closed） | **完成（离线）** | — |
| RC-A2 | 经典 + IR 回测接入、换月 `roll_cost` | **完成（离线）** | 与换月 T3 一并核对成本 |
| RC-B1/B2 | 费率落库/migration/seed、profile service、admin API、报告快照 | **完成（离线）** | — |
| RC-C1/C2 | 成本配置页、回测成本披露、E2E | **完成（离线）** | 页面 E2E 10 / 回测成本 E2E 4 |
| RC-D | 实盘 R-10/出口同源、偏差告警 | **完成（离线）** | 需真实链路观察，不单独记 T3 |
| RC-E | 真实结算单校准 ≥3 品种 + T3（W-RC-C17） | **EXEMPT（用户 2026-11-26 决定不做）** | 不再等待真实结算单/自动校准；成本配置改为管理员手工维护，保证金率无可靠接口时人工维护。C09 旧任务清理已完成（数据删除、equity 只读 Parquet）；RC-E 不计为 DONE，只记录用户豁免 |

> **不判定为 PASS**：RC-E 按用户裁定 `EXEMPT`，不是“已完成”；成本模型真实校准与换月日结算核对（W-RC-R24）不再作为当前验收阻塞。不得用离线 R1/MIG/E2E 冒充 T3。

### 1.4 待真实环境验收（T3 / BLOCKED / EXTERNAL）

> 用途：集中登记「离线/代码完成、只差真实环境证据」的项。换月/成本/CTP 行情永久口径见 `system-trading.md`「自动移仓（RollPlan）」「交易成本模型（CostProfile）」「执行行情源（F-80）」与 `inventory.md §8.8`（三份项目期设计页均已删除）；结算拉取口径见 `settlements.md` 与 `backend.md`（设计页已归档）；真实 T3 见 T3-SETTLE / T3-ROLL / T3-COST / T3-CTP。
> **状态原则**：外部条件不可得（交易时段/真实结算单/第二真实账号/券商账号）记 `BLOCKED` 或 `DEFERRED`，**不判代码失败**；数据源不可得可书面 `EXEMPT`。R1/MIG/E2E/已提交/已部署/SIM dry-run **一律不等于 T3**；P0 跳过需用户书面同意。
> **2026-12-05 R-08/R-12 收口**：批次 4 保护单策略侧更新（R-08）与 OCO 成组表单改价 + K 线单腿拖线（R-12）已 **PASS(SIM)** 并升 `VERIFIED_DONE`（详见 `current.md §8.1/§9`、`product.md` 当前阶段）；**真实 CTP T3（真实柜台触发/成交联动/断线）按用户 PASS(SIM) 口径不做**，作非阻塞观察项登记下表 `T3-PROTECTIVE` 行；落库/审计/权限/幂等边界永久口径见 `docs/agents/backend.md`「保护单」「SDK v2 与 CODE 沙箱」。

| ID | 项 | 原编号/关键场景 | 状态 | owner | 触发条件 | 判定/证据要求 |
|---|---|---|---|---|---|---|
| T3-SETTLE | 结算自动拉取真实 CTP T3（第一批列表/快照 + 第二批原文/板块/CSV + 第三批队列/双通道） | **B-018 / 结算 S1～S3** | **PASS(SIM)（用户裁定；真实账号不可得）** | backend/test | 不再等待真实账号；剩余仅观察 | **需验**：G 通道经 `trade_gateway` 现有会话拉取；active/retained 只 G；inactive/non-retained 在 job 精确窗口+profile 服务窗口内走 D（含交易时段）；`GATEWAY_UNAVAILABLE`/`SESSION_NOT_READY` 不降级 D；**注意 `is_trading_session` 日盘 08:55–15:20 已覆盖国债期货 15:15 收盘及收盘后回报**；全局信封 18:30–23:00/08:00–09:30 与按 profile 的账号精确窗口边界；空内容 `EMPTY` 可重试；同账号同日幂等（正式单跳过拉取）；原文只入 `settlement_documents` 不出 API/日志/CSV；15:30 快照与正式单隐藏口径；详情/CSV 单文件 17 列。**已有离线证据**：S2 sections/export/detail/import、S3 fetch jobs/fetcher/gateway/auth/observation，MIG 95、r1a/r1b、前端 Vitest/E2E（实现者报告，非 T3）。**CITIC 真实单**已导入（`sections_status=parsed`、funds 8 + cash_flows 1、导出 200/BOM/17 列、真实行 870）。**仍未做**：真实 T3、R0 全量、真实券商样例。设计页 `settlements-v2-design.md`/`settlement-fetch-design.md` 保留待收口。R1/MIG/E2E/单次导入 ≠ T3。**2026-11-26 追加**：结算拉取窗口改为按账号 `ctp_session_profile` 精确窗口——`STANDARD` 主窗 20:55–23:00/次日补拉 08:55–09:20、`DAY_ONLY` 无主窗/次日工作日 09:00–09:30（周五顺延周一）、`SIMNOW_7X24` 不拉（各入口跳过、遗留 job `UNSUPPORTED_PROFILE`）；自动入队覆盖 active+inactive 的 STANDARD/DAY_ONLY；inactive 在窗口内走 D；retained-only 自动入队但仍只走 G。证据：backend 定向 283 passed、MIG 98 passed、R0f 3687 passed、前端 `vue-tsc`+Vitest 11、reviewer 复审通过（严重 0），迁移 `c6d7e8f9a0b1`。**2026-11-26 开盘实测（1690 DAY_ONLY）**：08:19 部署并显式设 `DAY_ONLY`；td **08:55:06** ready、md **08:55:12** ready、08:55:17 对账通过；09:03:15 `job=3 / 2026-11-25` 经 G 通道 **SUCCESS**（9599B），导入 `settlements.id=875`（`source=ctp`、`parse_status=parsed`、Balance=997850.57、Commission=2649.43）；证据 `backend/data/acceptance/20261126/t3-settle-dayonly/`。**2026-11-26 追加**：每日定时入队 + job profile 快照列已完成（`ada4f96`，迁移 `d7e8f9a0b1c2`；定向 85/MIG 101/R0f 3697，reviewer 通过）；331 STANDARD 直连探针拿到 2026-11-25 正式结算（id=876，m2701+rb2701，trades 8/closes 4，CSV 20 行/BOM/17 列，证据 `20261126/settlement-331-multiproduct`），但 331 inactive，STANDARD 20:55/08:55 G 通道与激活后窗口仍未测。**2026-11-26 追加代码 `e146369`**：inactive 账号也自动入队，并允许在精确窗口内走 D 直连（交易时段允许）；331 11-26 job 已排到 21:12–23:00，待真实 D 验证。**按用户 PASS(SIM) 口径收口：剩余 STANDARD 夜盘/补拉真实 G、D 真实链路、断线/空内容、账号切换竞态、retained-only 仅作非阻塞观察。** |
| T3-ROLL | 换月真实链路 T3 | **W-RC-R20～R28** | **PASS(SIM)（R20 core+protective/R21/R22/R23/R25/R26/R27/R28；R24 BLOCKED external）** | backend/test | 交易时段 + 真实/受控主力切换 + SIM 账号 | **R20** SIM 受控移仓（含系统外仓有均价）预检 OK→平旧/开新成交→保护单价差迁移→`COMPLETED`；**R21** 真实主力自然切换（窗口不配合记 BLOCKED，禁止伪造切换）；**R22** 部分成交/拒单/断线按普通风险处理、不重复下单、保护恢复；**R23** retained 账号不自动移仓 + P1；**R24** 移仓日结算单核对 `roll_cost` 手续费差异 <5% 或说明、保证金 vs `CurrMargin` 偏差告警符合预期；**R25** 清场 `orders` 活动委托=0、测试仓=0；**R26** 超限缩量（旧仓全平、新仓=上限、旧合约 0 仓）；**R27** 系统外仓无均价 `COST_UNKNOWN` 不迁移 / 外部保护单 P1；**R28** 16:30 只建计划、首笔委托在目标 bar 附近。**2026-11-24 R20 core+protective/R25**：ag2702→ag2706 受控移仓 COMPLETED（旧平/新开）；旧 STOP 10000 CANCELLED，新 ag2706 STOP 10032 ARMED 并回指 plan/旧单；清场通过；证据 `20261124/t3-roll-r20`。**R22/R26/R27/R23/R28 受控场景已跑通**（R22 5、R26 3、R27 6、R23/R28 3 passed；证据 `20261124/t3-roll-controlled`）；按 PASS(SIM) 口径计入功能验收。`OBSERVE-ROLL-NATURAL`（R21 真实自然换月）、`OBSERVE-16:30`（R28 真实 16:30）为非阻塞观察项。R24 仍 BLOCKED（真实结算单）。**账号隔离 T3**（R12 真实侧）仍 BLOCKED：需第二 active/真实双账号带仓 |
| T3-COST | 成本真实结算单校准 + T3 | **RC-E / W-RC-C17**（含 **C09** 旧任务清理） | **EXEMPT（用户 2026-11-26 决定不做）** | product/backend/test | 不再等待真实结算单/自动校准 | **用户裁定：不做真实结算单自动校准；成本配置改为管理员手工维护，保证金率等无可靠接口字段人工维护；结算只在结算界面展示，不嵌入成本页。C09 旧任务清理已完成。** 不计为 DONE；不得用离线/R1/MIG/E2E 冒充 T3 |
| T3-WMAF | 多账号真实 CTP 验收 | **W-MA-F / B-017** | **PASS(SIM)（SimNow 双账号/带仓/保护/重启/页面 PASS；真实券商 DEFERRED）** | backend/test | 带仓段需真实持仓 + 完整交易窗口；真实券商段需接入两个真实券商账号 | 已验证：`20261118/intraday-accounts` 318↔1458 真实切换、md 会话建立/退订、1458 CTP tick、行情/持仓按账号隔离、容量 4/preflight OK。**W-MA-E（前端运行态/切换预检）已于 2026-11-22 由 `20261122/wma-e` 真实后端 E2E 升 VD**（定向 5 passed、受影响 29 passed、全量隔离 191 passed/3 skipped/0 failed；改隔离栈 `autotrade_test` 真实 API/DB，删除账号域 mock；柜台持仓 Redis/真实 CTP 双账号未伪装）。剩余 **W-MA-11**（A/B 切换后 A 保护单仍在 A 会话、A OPEN 被拒、A 平仓成功）、**W-MA-12**（retained 行情持续更新）、**W-MA-13**（断线恢复/保护保持）、**W-MA-14**（页面展示的真实会话状态）与 W-MA-A/B/C/D 的真实双账号 CTP/柜台持仓证据；BLOCKED 期间不判代码失败。**2026-11-25 补充：W-MA-11/12 PASS(SIM)、W-MA-13 md_gateway PASS(SIM)、trade_gateway 重启保留双账号持仓/保护单 PASS(SIM，1690 首次 query_position 超时 fail-closed，切回 active 后恢复）；W-MA-A/B/C/D 双账号持仓 PASS(SIM)（1690 IF2612 + 331 m2701，证据 `20261125/t3-wma-dual/`）。W-MA-14 页面真实会话状态已于 2026-11-25 14:12 由真实浏览器 + 真实后端 PASS（`20261125/t3-wma14/`，1 passed，截图 `accounts-331-active-1690-retained.png`；1690 RETAINED 页面显示“保护中/持仓、保护单”，331 显示“使用中”）。另：1690 m2701 1 手 @3097 已真实成交并由 F-10 平仓（`20261125/ctp-tq-compare/`）；rb/ag/cu/ni 的 1690 CTP 行情与 TQ 严重偏离，不宜使用。** |
| T3-CTP | CTP 行情 / CTP bar / 策略选源 / 保护单回退真实 T3 | **CTP-A～E / AC-CTP-17** | **PASS(SIM)（17a/17b/17c/09-10/CTP-E-REAL；受控 LIVE-path 测试通过）** | backend/test | 交易时段 + 真实/标准仿真 CTP 账号 + 可控断线环境 | 证据目录 `backend/data/acceptance/<日期>/ctp-md/`。**逐条剩余项见 §1.4.1**（真实 T3/断线、标准 SimNow 时段、保护单 P0 真实链路、R0、CTP-E 真实证据、AC 留证、口径确认）。**不得用 R1/MIG/CTP-E E2E 6 冒充 T3**。**2026-11-22 状态**：隔离 lane 全量 172 passed 不含 `@ctp`；`@ctp` 标签当前 **0 用例**，真实 CTP 柜台 lane 仍 **OPEN（未实跑）**；建 `trade_gateway_e2e`/`md_gateway_e2e`/`strategy_core_e2e` 隔离栈需 fake CTP/账号（见 G-05 C 类），在此之前不得把离线/隔离 E2E 记为 CTP 验收。**2026-11-24 标准 SimNow**：331 STANDARD 登录/对账、CTP MD ready、rb/ag/cu 1m final bar；17b health 翻转/首 tick 恢复 PASS，但 TQ fallback/LIVE 策略未验；证据 `20261124/t3-ctp-standard`；17a/17b LIVE-path 受控测试通过；09/10 P0 受控测试通过（TD/MD/TQ 注入）；真实 LIVE 只作为 OBSERVE-LIVE 非阻塞观察。**CTP-E 真实 UI lane 已补** `frontend/tests/e2e/market_bar_source_real.spec.ts`（@ctp）；改进 spec 等实时源后，真实登录/真实后端 1 passed，源徽标=`TQ 回退`，CTP-E-REAL 记 PASS(SIM)。**用户 2026-11-25 明确 PASS(SIM) 算功能验收、不再等真实场景；AC-CTP-16/14/18/19/20 与 CTP-DECISION 为留证/口径项，不计剩余功能验收。** **2026-12-01：F-80-C（LIVE 无行情 UI）已按用户决定 `EXEMPT`/关闭（见 §1.4.1），不属 T3-CTP 待办。** |
| T3-UI-IU | UI 类验收（2026-11-25 PASS(SIM)） | **U-01/U-07、P2-03/P2-04/P2-08**（原 U-15 已 VD、移出） | **PASS(SIM)** | frontend/test | 真实网关（trade/md）+ 真实长耗时链路或可控断线/竞态环境 | 离线 `20261122/ui-iu`（真实浏览器 + 真实后端、5 passed + U-09 定向 1 passed）**只覆盖 R-17.4/5/6、F-22/F-25/F-53、U-09/U-12/U-13/U-14**；`20261122/ui-iu2`（5 passed，仅交易类（下单/平仓）与 start 请求截获）已升级 P2-02、F-23、F-24 → VD；`20261122/f-iu` 已升级 F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-97/F-102/F-107/F-109/F-113 → VD、F-77 → SUPERSEDED。**2026-11-25 收盘补证：`20261125/t3-ui-iu/` 前端定向 6 files/40 passed、后端定向 81 passed/109 deselected、`vue-tsc` exit 0；U-01/U-07/P2-03/P2-04/P2-08 已在 `current.md` 升 VD。** 收盘后 P2-04/P2-08 无真实 CTP 边界可复现，按用户确认 `PASS(SIM)` 算功能验收通过、不等真实场景，以代码级定向测试补证，不冒充真实 T3。**U-15 已于 2026-11-22 由 `20261122/u15-layout` 540/760 真实浏览器 6 passed 升 VD，P-08 540px 留白无复现路径 → `SUPERSEDED`，移出本行**。**2026-11-22 W-MA-E 已由 `20261122/wma-e` 真实后端 E2E（定向 5 passed、全量隔离 191 passed/3 skipped）升 VD，不属本行；2026-11-25 后矩阵 IU 0 条；W-MA-A/B/C/D 已由双账号持仓/重启证据升 VD，F-80-B 随 T3-CTP PASS(SIM) 关闭** |
| T3-PROTECTIVE | 保护单策略侧更新（R-08）/ OCO 成组表单改价 + K 线单腿拖线（R-12）真实 T3 | **R-08/R-12** | **PASS(SIM)（代码/门禁/真实测试 PG 集成 + 真实浏览器 E2E(mock) 已过；真实 CTP T3 未做，非阻塞观察项）** | backend/frontend/test | 真实交易时段 + 真实/标准仿真 CTP 账号 | **已过**：`r0f` 4274 passed、定向 192 passed、受影响 E2E 31 passed、`vue-tsc` 0；E12-4-05 = 真实测试 PG 集成（进程内 `LiveCodeWorker` 真跑 `on_bar` → 生产父进程 → 真实 service/PG → 触发价/数量落库 + `audit_log(protective.update, source=strategy)` + 人工 409）+ 真实浏览器 E2E（mock API）；证据 `202612/batch4/`、`20261205/e12-4-05-strategy-protective-sim/`。**未做（按用户 PASS(SIM) 口径不做）**：真实 CTP 柜台触发/成交联动、CTP 断线；唯一外部替身为 CTP 持仓快照 + 前端 mock API。**R1/E2E/真实测试 PG/SIM ≠ 真实 T3，不宣称真实验收。** |
| T3-B020 | 部分平仓后保护单数量联动真实 CTP T3 | **B-020** | **BLOCKED(EXTERNAL)** | backend/test | 真实交易时段 + 真实/标准仿真 CTP 账号，柜台部分平仓 | **代码/门禁已过**：`r0f` 4313 passed、定向 32 + 补充 5、B020-01～13 PASS；证据 `202612/b020/`。**未做**：2026-12-06 为周日非交易时段且无真实 CTP，真实柜台部分平仓未执行；属外部条件不可得，记 `BLOCKED(EXTERNAL)`，非阻塞观察、不判代码失败。**不得用单元/SIM 证据宣称真实 T3。** |

#### 1.4.1 T3-CTP 剩余项明细（原 CTP 行情设计页已删除，§12/§17 剩余项在此收敛）

> 设计页已删除；下表是 CTP 行情/bar/选源/保护单回退唯一待办清单，保留原验收编号供 test 消费。永久口径见 `inventory.md §8.8`、`system-trading.md`「执行行情源（F-80）」、`docs/agents/backend.md`「行情分源（F-80）」。

| 编号 | 待办项 | 状态 | 判定/证据要求 |
|---|---|---|---|
| AC-CTP-17a | **真实 CTP T3**：交易时段启动 `md_gateway`+`tq_stream`，真实/标准仿真账号联调 | **PASS(SIM)（CTP 源 bar + LIVE 策略受控测试）** | canonical 源切换（CTP→TQ 回退）、LIVE 策略 `bar_source` 落库、无 bar 暂停、SimNow 仿真 bar 不入正式历史；证据 `backend/data/acceptance/<日期>/ctp-md/` |
| AC-CTP-17b | **真实 CTP 断线/恢复**：可控断线注入（非 mock） | **PASS(SIM)（health 消失/首 tick 恢复 + TQ fallback/LIVE 策略受控测试）** | MD 健康翻转、canonical 回退 TQ、LIVE 策略标 `tq_fallback`、恢复后不重复下单、迟到源 `BAR_LATE_SOURCE_DROPPED` 不重评；证据同上 |
| AC-CTP-17c | **标准 SimNow 仿真交易时段联调**（非 7x24 前置、非 mock） | **DONE/PASS（2026-11-24；331 STANDARD，CTP 1m final；canonical=false 符合 SimNow 口径）** | 真实 1m/派生 bar 与 `canonical_eligible` 判定；7x24 前置仅调试，不作为正式历史证据 |
| AC-CTP-09/10 | **保护单 P0 真实链路**：TD 断 / TQ 过期 / 无 CTP → 保持 ARMED + P0 不报单；MD 断 + TQ≤5s → reduce-only 真实触发 | **PASS(SIM)（受控 LIVE-path 20 passed）** | `PROTECTIVE_TD_UNAVAILABLE`/`PROTECTIVE_QUOTE_UNAVAILABLE`/`PROTECTIVE_QUOTE_FALLBACK` 事件、`protective_orders.trigger_quote_source/ts` 落库、审计齐全；真实触发后清场 |
| AC-CTP-16 | **R0 全量一次**（提交前/批次门禁） | OPEN | 全绿；不得与 R1 重复跑冒充 T3 |
| AC-CTP-14/18/19/20 | 补留证：`ruff`+`mypy`、`build_intervals` 默认行为（只补空白/不生成 mixed）、凭据扫描、文档一致性 | OPEN | 命令输出/退出码或 SQL/截图；`--replace` 未执行 |
| CTP-E-REAL | **CTP-E 真实证据**：真实链路页面 bar 来源/`TQ 回退`/缺口/保护单来源徽标可见 | **PASS(SIM)** | 真实浏览器截图 + 真实数据；证据 `20261124/market-bar-source-real/`（1 passed，source_text=TQ 回退）；mock E2E 6 passed 不算 |
| CTP-DECISION | **口径确认**：CTP bar 宽限 5s、连续性阈值（首 tick 5s/最大间隔 30s）、`tq_stream` 停机时 CTP bar 不落盘、retained 保护单可触发（原 DEV-CTP-03） | OPEN（owner=product） | 用户/product 确认后回写永久文档；未确认前按现有代码默认值执行，不另开代码分支 |
| F-80-C | **LIVE 无 CTP 行情时的页面展示**（非 CTP 链路待办） | **EXEMPT / 关闭（2026-12-01 用户决定；本轮复核维持）** | 用户决定跳过该 UI 验收、不补页面、不冒充真实 T3；`current.md §8.4` 已记 EXEMPT 与决定人；证据边界保留 `20261119/f80c-1635`（CTP subscribe/unsubscribe `error_id=0`）。**不再作为待办；未来接入真实 LIVE 账号并要求该 UI 时另立新需求，不自动复活** |

**非目标/边界**：不重写 `md_gateway`/`tq_stream` 架构；不做 CTP 历史 tick 回补；不改变回测/RollPlan/成本模型；不承诺真实 LIVE 下单已验证；`live_execution_capability` 默认 `PASS`，显式空/FAIL 才阻断；不做交易资格表。

### 1.5 2026-11-22 验收证据索引

> 只索引证据目录与结论，**不定义需求状态**（状态以 `current.md` 为准）；离线/隔离证据不冒充真实 CTP/长链路验收。

| 证据目录（`backend/data/acceptance/20261122/`） | 内容 | 结果/上限 |
|---|---|---|
| `u15-layout/` | 540/760 × 有数据 K 线/分时/空态 6 张截图 + `README.md`/`run.log`；`frontend/tests/e2e/symbol_layout_breakpoints.spec.ts` | **6 passed**；两视口无横滚、绘图区高>200、无未解释底空 → U-15 升 VD；P-08 540px 留白无复现路径 → `SUPERSEDED` |
| `f-iu/` | 剩余 F 类 IU 离线审计（`README.md`/`run.log`、F-70 五档对齐、F-97 来源标注）；Vitest/E2E `ui_regression_offline.spec.ts` | pytest **157/38/34 passed**、Vitest **127/12 passed**、真实浏览器 F-70/F-97 → F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-97/F-102/F-107/F-109/F-113 **12 条升 VD**，F-77 → `SUPERSEDED` |
| `ui-iu/` | UI-IU 离线补证：`README.md`、`run.log`、12 张截图；`ui_acceptance_offline.spec.ts` | 首轮 **5 passed** + U-09 修复后定向 **1 passed**；真实浏览器 + 真实后端（无业务 mock）→ R-17.4/5/6、F-22/F-25/F-53、U-09/U-12/U-13/U-14 **10 条升 VD** |
| `ui-iu2/` | `README.md`、`manifest.json`、截图；真实后端 E2E（仅交易类下单/平仓与 start 请求截获） | **5 passed** → P2-02、F-23、F-24 升 VD；P-27/P2-17/P2-18 关闭 |
| `e2e-isolated/` | 隔离栈全量门禁日志（`run_isolated_final2.log` 等） | 最新全量 **191 passed / 3 skipped / 0 failed**（早期快照 172 passed/3 skipped，见 `run_isolated_final.log`）；仅离线门禁 |
| `ctp-ui/` | CTP bar 来源/回退/partial、保护单来源、rolls 详情 1440/900/760 截图 + `command*.txt`/`failures.tsv` | 截图证据齐全；当时全量 **146 passed / 33 failed / 3 skipped**，失败类别均为 `EACCES_HISTORIC_SCREENSHOT`(22) 与真实账号/worker 依赖（7+1+1+1+1），**非本批代码失败**；不作为真实 CTP T3 |
| `wma-e/` | W-MA-E 真实后端改造：`summary.md` + `01-targeted-real-backend.log`/`02-affected-regression.log`/`03-isolated-full-gate.log` | 定向 **5 passed**、受影响 **29 passed**、全量隔离 **191 passed / 3 skipped / 0 failed**；删除账号域 mock，真实 API/DB → **W-MA-E 升 VD**（W-MA-A/B/C/D/F 真实 CTP/柜台持仓未验） |

> 门禁口径：隔离 E2E 默认排除 `@real-feed`/`@ctp`（`run_e2e.sh`）；真实行情/CTP 走 `run_e2e_real.sh`。**R0 全量本轮未在证据目录留档，按 `test.md` 门禁在提交前执行**；隔离 E2E 通过 ≠ 真实 CTP 验收（见 T3-CTP）。
### 1.5.1 2026-11-24 T3-CTP / T3-ROLL 证据

| 证据目录（`backend/data/acceptance/20261124/`） | 内容 | 结果/上限 |
|---|---|---|
| `t3-ctp-standard/` | 331 STANDARD SimNow；CTP MD ready、rb/ag/cu 1m final、17b 停 md_gateway 35s 恢复 | 17c PASS；17a/17b 后续由 `t3-ctp-live-path` PASS(SIM)；09-10/CTP-E-REAL 另行 PASS(SIM)；canonical=false（SimNow） |
| `t3-roll-r20/` | 331 ag2702→ag2706 受控 RollPlan、旧平/新开、保护单价差迁移、R25 清场 | R20 core+protective/R25 PASS；R21/R22/R23/R24/R26/R27/R28 OPEN |
| `t3-roll-controlled/` | R22 部分成交/拒单/quote、R26 position cap、R27 external no-avg/protective、R23/R28 retained/target future | 受控 PASS（5+3+6+3）；按 PASS(SIM) 计入功能验收 |
| `market-bar-source-real/` | CTP-E 真实 UI lane 截图 + JSON | 1 passed；source_text=TQ 回退；CTP-E-REAL PASS(SIM) |
| `t3-ctp-live-path/` | 17a/17b bar source、LIVE bars、09/10 protective fallback/P0 | 16 + 8 + 20 passed；受控 LIVE-path PASS(SIM) |

> **2026-11-24 PASS(SIM) 口径**：R22/R26/R27/R23/R28 受控场景通过；CTP-E 真实 UI lane 通过（TQ 回退）；T3-UI 前端 35 + 后端 30 定向通过。真实自然换月/16:30/真实 CTP 作为 `OBSERVE-*` 非阻塞项；R24 真实结算单仍 BLOCKED(EXTERNAL)。**T3-CTP 17a/17b/09-10 受控 LIVE-path 已通过（16+8+20），不再作为剩余组。**


### 1.5.2 2026-11-25 T3-UI-IU 收盘补证

| 证据目录（`backend/data/acceptance/20261125/`） | 内容 | 结果/上限 |
|---|---|---|
| `t3-ui-iu/` | `README.md`、`frontend-targeted.log`、`backend-targeted.log/full`、`vue-tsc.log/full` | 前端定向 **6 files / 40 passed**、后端定向 **81 passed / 109 deselected**、`vue-tsc` exit 0；U-01/U-07/P2-03/P2-04/P2-08 → VD；P2-04/P2-08 真实 CTP 边界未复现，按用户确认 PASS(SIM) 记功能验收，不冒充真实 T3 |

### 1.5.3 2026-11-25 P2-04 真实拒单 / 1690 开仓诊断

| 证据目录（`backend/data/acceptance/20261125/`） | 内容 | 结果/上限 |
|---|---|---|
| `t3-p204-1690/` | `README.md`、m/rb 订单 JSON、DB 订单行、对账 JSON、trade_gateway 日志 | **P2-04 PASS**：1690 `rb2701` 1 手 LIMIT 3061 → REJECTED，`reject_reason=CTP 拒单（柜台未提供原因；OrderStatus=5，OrderSubmitStatus=4）` 非空；无仓/无活动委托。1690 诊断：m2701 柜台 SUBMITTED 但 4 次可成交价均不成交，CTP MD `bid1=3315/ask1=null` 异常；撤单回报延迟期间对账 fail-closed 会 409。需中信确认 1690 品种/撮合/行情权限。 |

### 1.6 交易指令 DB outbox（O1，2026-11-22）

> 目标：手动/策略交易指令不再只靠 Redis Pub/Sub；DB outbox + ack/重试/幂等。永久口径见 `docs/features/system-trading.md`「交易指令可靠投递（DB Outbox）」；原设计页已归档（删除，git 历史保留）。**O4-D 已硬切：分层开关全部删除，手动/策略/撤单/amend 只走 outbox；F-10/roll/保护单为永久例外。**

| ID | 项 | 状态 | owner | 触发/下一步 |
|---|---|---|---|---|
| O1-A/B/C | `order_outbox` 表/迁移/服务；手动 OPEN 单腿同事务写 outbox；trade_gateway dispatcher/ack/重试/过期/重复抑制 | **DONE（离线；reviewer 复审通过 + test 验收通过）** | backend | 证据 `backend/data/acceptance/20261122/o1-abc-*`；未启用，旧路径保持 |
| O1-D | outbox summary/list/detail、healthz 摘要、鉴权/脱敏/降级 | **DONE（离线；test 验收通过）** | backend/test | 证据 `20261122/o1d-o2-o4-offline`；告警/重放/保留清理仍在 O3 |
| O2-A/B | 策略单同事务 outbox + ownership；停止/重启取消、intent 门控、终态回灌 | **DONE（硬切；reviewer 复审通过）** | backend | 真实策略 T3：已出单 SUBMITTED；成交/ownership 仍待验证 |
| O4-A/B/C | 撤单 outbox；`client_request_id`；旧 CLOSE 409；amend 两腿 outbox | **DONE（硬切；reviewer 通过）** | backend | 真实撤单/amend T3 已过；策略成交/ownership 仍待验证 |
| O4-D | 删除旧 direct publish/legacy consume/旧 CLOSE/全部分层开关；grep 门禁 | **DONE（硬切；reviewer 通过）** | backend | 旧开关 grep 0；R1/R0 门禁待跑 |
| O4-P1 | O4 review 一般项（409 审计、CANCEL 回执 status 口径、迁移表缺失 fail-closed、指纹 Decimal 归一化等） | **DONE（代码卫生，2026-12-06；工作区已修，未提交）** | backend | 409 并发窗口补 `order.cancel.request` 审计（`result=unavailable/already_terminal`，审计失败只用日志、不掩盖 409）；CANCEL 回执 `outbox_status` 与业务 `status` 分离（ACKED/REJECTED）；e4 迁移表缺失 `raise` fail-closed；指纹与 payload 冲突的数值字段 Decimal 去尾零归一化。**实测**：`test_cancel_outbox.py` + `test_order_cancel.py` + `test_order_outbox*.py` 定向 **72 passed**、`test_order_outbox_migration.py` **13 passed**。详见 `system-trading.md` outbox 小节。**提交后说明**：未改依赖，无需重建镜像；提交并重启 trade_gateway/api 相关进程即生效。**残余**：真实生产库重复 `upgrade` 未演练；极端 DB 故障下 409 审计可能只留日志、无补偿重试 |
| F10-OWN-P1 | F-10 外部平仓后策略 ownership 未释放，阻塞同账号/品种再开仓 | **DONE（真实 T3；reviewer 复审通过）** | backend/test | 2026-11-24 ag 策略成交→停/删→F-10 平仓，ownership 自动 FLAT + audit；精确匹配 account/symbol/contract/direction，排除 rolling/reserved |
| O1-P1 | O1-A review 一般项（迁移可重入校验、`requeue(force)` 语义、`last_ack_at`、配置下限、payload 字段冲突等） | **DONE（代码卫生，2026-12-06；工作区已修，未提交）** | backend | 迁移可重入/`last_ack_at` 已自然修复；`requeue(force)` 对过期行重开有效期（显式 `expires_at` 必须晚于当前时间，或按原 TTL 从当前重算；未过期行不改期）；outbox 运行参数下限在 Settings 构造期 fail-closed；payload 被信封覆盖同源字段（instance/contract/symbol/direction/offset/quantity/signal_id/source）冲突 `raise`；Decimal 等价文本不判冲突。**实测**：`test_settings.py` **13 passed**、`test_order_outbox.py`/`test_order_outbox_observability.py` 与 O4 合计 **72 passed**。详见 `system-trading.md` outbox 小节。**提交后说明**：未改依赖，无需重建镜像；提交并重启相关进程即生效。**残余**：`requeue` 仍只作内部骨架、需 O3 才对外暴露；迁移可重入已有单测（`test_upgrade_head_is_idempotent`），真实库重复 upgrade 未演练；409 审计极端 DB 见 O4-P1 |
| REDIS-P1 | Redis 停机维护后 md_gateway 可能不自愈 | **PARTIAL（代码/脚本已修，待部署重启验证）** | ops/backend | 根因：`md_gateway._heartbeat()` 无异常保护，Redis 断连首个 `ConnectionError` 即杀死心跳 task（2026-12-02 22:13 实证：日志出现 `await client.close()` finally 后心跳永久缺失）。已修：心跳写失败只告警续写 + 主循环停滞看门狗（`MD_GATEWAY_STALL_TIMEOUT_SECONDS`，默认 180s；停写心跳→`os._exit(1)`→compose 重启）；新增 `scripts/agent/md_gateway_recover.sh`（默认 dry-run，`--apply` 重启并等心跳）。**实测**：`test_md_gateway.py` **31 passed**（含 Redis 断连续写、停滞退出、env 覆盖/非法回退）。**未部署**：`md_gateway` 容器 Up 8 天、早于源码 mtime（2026-12-06），仍在跑旧代码；需维护窗口重启才生效。**残余**：事件循环整体阻塞时看门狗无法调度，只能靠外部巡检/脚本；启动阶段 DB 查询卡住也可能无心跳 |
| OUTBOX-DEPLOY | 硬切代码已按 producer→gateway 重启；R0 3555 passed；待下一交易时段做硬切后 T3 | **PARTIAL** | ops/test | 00:30 手动 OPEN 被 `QUOTE_UNAVAILABLE` fail-closed（rb 夜盘已收，无订单）；下一开盘复测手动 OPEN/amend |

> **硬切后边界**：旧 direct publish/legacy consume/旧 CLOSE 已删除；F-10 `manual_close_runner`、`roll_executor`、保护单触发为永久例外（DB 任务/直接执行）。不得新增交易 Pub/Sub 发布点；新交易动作只能走 outbox 或 DB 任务。

### 1.7 内置策略回测接入换月事件（R-11.13，2026-11-26）

> 用途：内置策略回测（含 `/scan`）由「按 `bar.contract` 变化机械换月」改为与用户策略同源读换月事件。永久口径已回写 `docs/features/backtest.md`、`system-trading.md`「自动移仓（RollPlan）」、`system-data-strategy.md` §18；本行只记录批次结论与 NEXT-BATCH。**不改 `current.md`**（R-11.12 UI 状态由用户后续裁定）。

| ID | 项 | 状态 | owner | 证据 | 关键结论 |
|---|---|---|---|---|---|
| R-11.13 | 内置回测 + `/scan` 换月事件接入：同源加载 `roll_events_validated.json`（`_load_scoped_roll_book`，按区间裁剪）；触发=事件所属交易日首根 bar（夜盘 21:00/无夜盘 09:00/金融 CFFEX 09:30）；平旧=前一根 close、开新=本根 open（`price_source=bars`）；`roll_cost` 仅两腿手续费、basis 进 PnL；合约归一 `{symbol}9999` + 同品种单合约 fail-closed；报告 `roll_count/roll_executed_count/roll_applicable/roll_status/roll_reason/roll_gap/roll_basis/period` 三态 | **DONE（PASS-SIM：T0/T1a/T2 通过；T3 不适用）** | backend/test | `backend/data/acceptance/20261126/btroll/` | rb 1m 全历史（173,473 根）、生产 DB 成本口径 `BY_NOTIONAL` 0.0001：`roll_count=6`、`roll_executed_count=2`、`roll_cost=618.869`（独立复算 diff 0）、`roll_basis=135`（60+75）、总收益 **+19.1687%**、maxDD **11.645%**、定向 **222 passed**；`risk_events=[]`、成交合约 `{rb9999}`、6 条 `exec_ts` 全部为所属交易日首根（均落前一自然日 21:00）。**T3 真实 CTP 不适用本批**（纯回测侧改动）；前端「换月不适用」三态显示归 **R-11.12 UI 批（未做）**。 |

**NEXT-BATCH（本批不做）**

| 编号 | 项 | 状态 | owner | 触发/下一步 |
|---|---|---|---|---|
| B-1 | 指标序列换月后复权、成交保持真实价（路 A，TB 语义） | DONE(PASS-SIM) | backend | 三条路径口径统一：指标吃**后复权序列**（换月点连续）、撮合/平旧价/权益/展示吃**真实主连序列**（`Bar.adj` 打标 + 撮合/平旧价/权益三处 fail-fast 防混用）。**根因修复**：旧 `adjust_bars` 用 `event.ts > bar.ts` 时钟比较，夜盘品种换月日夜盘段被错误 +gap——改为交易日比较（fail-closed）。内置 engine raw/adj 双 history；CODE signal=adj/execution=raw；实盘 `strategy_core` per-bar 触发 `shift_symbol_history`（重启幂等、事件缺失 fail-closed）。TrendATR 均价-止损折算改同根 adj/raw 比值（difference 差值 / ratio 因子同源），修复假止损+账本竞态；`engine._trading_day_of_event` 日历失败统一 fail-closed。验收：跨根 TR 断言 raw 换月根 TR≈gap 尖峰存在、adj 尖峰消失、ATR(18) 连续（6 边界全测）；合成 slow=60 跨边界 SMA60 差 16 点（=gap×20/60 解析）证明 adj 生效；三方对拍（内置探针/CODE adjust_bars/live IR）MA5/ATR5 逐位一致；rb 全历史 +19.1687% 逐位不变（归因：窗口 34/18 根 ÷ 17 万根 ≈ 0 窗口跨边界，长周期信号才体现差异）。门禁 ruff/mypy 过、定向 586 passed、全量 3866 passed（13 例 real-bwrap ENOENT 系统 python 复跑过）。证据 `backend/data/acceptance/20261127/adj/`（设计页已按生命周期删除，见 git 历史；TB 参考：RolloverBackWard/RolloverRealPrice/AutoSwapPosition）。遗留：CODE 用户策略若用 ctx.history 的 adj 价推导**绝对价位** stop_loss，跨段语义需自查（文档已警示）；真实 SIM 全链路复权平移待下批补跑 |
| B-2 | 29 个大写 key 对用户路径复核 | **DONE（e3f5981 + 本次代码卫生修复）** | backend | `RollBook._key_for` 大小写兜底在内置路径验证；事件文件 81 个 key 中 29 个为大写，CODE/IR 用户策略路径已逐条复核命中。**e3f5981** 先按回测实际 symbol 复制 `RollEvent.symbol` 修 CODE KeyError/只平旧与 IR 静默不换月；**本次修复**新增唯一入口 `RollBook.events_for(symbol)`（查询命中 + `event.symbol` 绑定查询 symbol），`strategy_backtest`/`strategy_ir_backtest`/`backtest_service` 全部复用，删除引擎内重复 `replace(event, symbol=...)` 与报告手工归一；job 级 spy 改为断言 `event.symbol`（不只是 ts）；注释统一为「回测实际 symbol（普通小写、CZCE 大写）」 |
| B-3 | R-11.12 UI：换月「不适用」/三态显示 | **DONE（批次 3，2026-12-04）** | frontend/product | 后端 `roll_*` + 前端 `features/backtest/reportMeta.ts` + 详情 meta 行已接入：新报告显示执行/信号/换月三态，历史报告显示「不适用（历史任务未记录）」；证据 `202612/batch3/a4/`、`20261203/batch3-backtest/report-meta-*.png`、E2E `backtest_multitimeframe_scan` 报告 meta 用例；matrix R-11.12=`VERIFIED_DONE` |
| B-5 | 前端：复权配置入口 + 换月日 K 线标记 | **DONE（a3d1007 + 代码卫生，2026-12-06）** | frontend/backend | a3d1007 已落地：回测/扫描弹窗暴露 `roll_adjust`（difference/ratio/none，默认 ratio），CODE/经典/扫描透传，IR 报告显式 `roll_adjust_applicable=false`；`GET /api/market/roll-events` + 前端 `lib/trade_markers.ts` 在真实价 K 线按事件对齐画橙色换月标记（不可点击、失败不阻断行情）。**本次后端代码卫生**：`application/roll.py` 集中 `ROLL_ADJUST_MODES`/`DEFAULT_ROLL_ADJUST`/`validate_roll_adjust` 与 `resolve_roll_events_path`/`RollBook.load_default`（validated 优先、缺失回落），替换 market/backtest_service/scan_service/strategy_core 四处重复路径与 router/spec/scan/builtin/roll 重复校验；`/roll-events` 有 key 但 0 事件改为 `NO_EVENT_IN_RANGE`（不再称 OK），补 `ROLL_DATA_INVALID`/不静默回落用例。验收：定向 161 passed、r1b 1428 passed、ruff/mypy 过。**前端标记口径**：事件 `ts` 是换月交易日首根锚点（有夜盘品种 = 前一自然日 21:00；无夜盘商品 = 09:00；金融 CFFEX = 09:30），仅用于价格校验与前端标记，前端按「不晚于事件的最后一根 bar」吸附，**不代表执行/成交时刻**（执行在事件所属交易日首根 bar）；详见 `backtest.md` §K 线、`system-data-strategy.md` #18。 |
| B-4 | 换月后策略实例状态同步（合约映射/活价/反查） | DONE(PASS-SIM) | backend | **范围订正（设计页已证伪）**：`StrategyRuntime` 是 CODE 回测内核，live 走 `strategy_live_runtime`（无 `_last_prices`、合约按 bar 每根解析、CLOSE 用 `ownership.contract`，结构性免疫，本批只加回归锁不改代码）。实际缺陷面 = CODE 回测内核：① `roll_position` 两腿成交后原子刷新 5 项状态（`instruments`/`pipeline._instruments`/`_contract_symbols`/写新价/条件删旧价+P1 `ROLL_OLD_PRICE_RETAINED`）；② **顺带修复 CZCE 换月从未生效的盲区**（原守卫 `startswith(symbol)` 对小写 `ta2701` 恒假整段跳过）；③ 抽公共 `common/contract_key.py`（无 pandas），`strategy_runtime`/`signal_pipeline`/`roll`/`parquet_store` 四处共用一份身份键——评审发现 `signal_pipeline` 未归一时 CZCE 有仓平仓会「无可平持仓」静默丢单、`net_direction` 取不到会重复开仓，已修（旧码 4/6 用例必 FAIL 的判别力测试锁住）。门禁：ruff/mypy 过；roll 376、backtest 222、全量 3868 passed 0 failed；对拍 rb 1m 全历史 `roll_cost=618.869`/`+19.1687%` 逐位不变、CODE 权益 sha256 `ddd1da08` 不变；真实 TA 事件 2024-12-16 `TA501→TA505` EXECUTED。证据 `backend/data/acceptance/20261126/btroll/`（B-4 对拍随附；设计页已按生命周期删除，见 git 历史）。NEXT-BATCH：B-1 复权（已完成）、B-2、B-3（已完成，余 B-5） |
| B-6 | 换月条件换月（最近信号裁决检查，A 方案演进） | DONE(PASS-SIM) | backend | 换月时刻读**最近一根已收信号 bar 的裁决缓存**（内置 `engine.py` step5 后 `_update_verdicts` / CODE `on_signal_bar` 后 `_update_roll_verdict`，存 `(action,direction,ts,seq)`，只读不重算）：`HOLD 且 direction==持仓方向` → 原子换月零空窗；反向/缺失/超时（lag>3 信号 bar）→ **CLOSE_ONLY** 只平旧（价格口径不变、本轮不重试开新），等下一信号 bar 重开；缺失 fail-closed（恢复持仓/从未出信号）+ P1 `RISK_ROLL_VERDICT_MISSING`；行级 reason SIGNAL_EXIT/VERDICT_MISSING/VERDICT_STALE + verdict 快照，报告新增 `roll_close_only_count`。实盘本批不做（RollExecutor 无条件移仓 + 下一信号 bar 自然重估自我纠正），条件化立独立批次。验收：rb 全历史 equity sha `916c9a6b`/+19.1687%/executed=2 逐位不变（两换月点裁决均 HOLD 同向，close_only=0）；CODE demo A/B（stash 基线）sha `2e7c8159` 逐位一致；新增 11 例含 flip 旧码必 FAIL 用例；评审 GO（无 P0/P1）。门禁 ruff/mypy 过、定向 594 passed（persistence 既有互踩单跑全绿）。NEXT-BATCH：①CODE 分支触发的对拍用例（demo 6 事件全空仓未触发分支）②实盘条件换月（等回测分歧率数据）③B-2、B-5、SIM 全链路补跑、推 origin |
| B-7 | persistence 迁移用例共享测试库状态互踩 | DONE | backend/test | — | **PASS（独立临时库隔离，2026-11-26）**：迁移用例不再触碰共享库——`tests/persistence/conftest.py` 会话启动对空库 fresh replay 建一次性 head 模板库 `autotrade_test_mig_template`（52 个迁移实测 16s，与共享库状态无关、确定性）；每个迁移用例 `CREATE DATABASE … TEMPLATE` 克隆独立库，模块内 import 的 `resolve_test_db_url` 在用例期间被替换为返回临时库 URL（monkeypatch 还原），用例 fixture 里的 `upgrade head` 由此成为 no-op、downgrade/upgrade 只重放用例区间（与旧方案等速）；teardown `DROP DATABASE WITH (FORCE)` 兜底泄漏连接，用例失败也不留痕；会话结束清理全部 `autotrade_test_mig_*`，崩溃残留由下轮会话启动自动清。用例间（含同模块先后）与全量后段彻底隔离，顺序无关性由"每用例全新库"结构性保证（pytest-randomly 未安装，无需插件）。**验收**：persistence 单跑 107 passed；全量 `pytest tests -q` **连续 3 次 0 failed**（3893 passed，14m11–14m26s；迁移隔离开销 ≈ 模板 16s + 每用例 ~0.7s，全量 +11%，远低于 2x 红线）；三轮后共享库 stamp=head、`strategy_pending_signals_archive` 在、无临时库残留。门禁 ruff/mypy 过（顺手补了 conftest 既有 `item.module` 的 mypy 报错 ignore）。恢复手册 `docs/agents/test.md` 重复劳动预警表已补「迁移用例失败后的状态判别」（看 `alembic_version` 是否等于 head + 归档表存在性；污染=环境问题先恢复再复判），并把 2026-11-25 TooManyColumnsError 条目标注为 B-7 修后仅旧版本/手动操作适用。未动迁移链本身、未 commit |
| B-8 | 换月事件价格锚移到夜盘首根（口径精确化） | **SUPERSEDED（f47b80b + c3a41a7，2026-12-06）** | backend | 历史现状（已替代）：事件价格锚 = TDX L7/L8 换月日首个 09:00 分钟 bar 的 open（`build_roll_events.py` 约定），真实成交在夜盘 21:00 → `roll_cost/basis` 有基差级近似。**范围已评估（2026-11-27）**：① 平移逻辑代码**不用改**——`trading_day_of` 比较对 ts 是 09:00 还是 21:00 不敏感（同一交易日）；② 需改 `build_roll_events.py`/`validate_roll_events.py` 锚点规则为「换月交易日首根 bar 的 L7/L8 open」（有夜盘品种=21:00、无夜盘品种=日盘首根，需先验证 L7/L8 文件含夜盘 bar）；③ `roll_events_validated.json` 全量重生成（ts/old_price/new_price 变化）；④ roll_cost/basis 数字自动跟随，既有 acceptance 归档数字不回改、新验收注明口径差异。收益：成本统计精度（基差级），不影响信号正确性。**2026-11-28 更新**：旧 TDX L7/L8 锚路径已被 TQ 具体合约日线 open 生成器（`build_roll_events.py`）替代，本项不再按旧路径实施。**2026-12-06 审计回写**：本项由 `f47b80b`（TQ 日线重建换月事件、收口 L7 工具）与 `c3a41a7`（事件价格锚移交易日首根、修 `within()` 交易日裁剪）替代，标 **SUPERSEDED**；文档统一 `ts` 口径为「换月交易日首根锚点（有夜盘 21:00 / 无夜盘 09:00 / 金融 CFFEX 09:30），仅校验与前端标记、不代表执行时刻」。**本轮不重生成 `roll_events` 数据**，旧 acceptance 数字不回改。**2026-12-06 CFFEX 09:30 数据卫生修复（P3）**：`build_roll_events.py` 事件锚点从 `has_night` bool 改为「可交易日盘首根」——有夜盘 21:00、无夜盘商品 09:00、CFFEX 金融（IF/IH/IC/IM/T/TF/TS/TL）09:30，09:25 集合竞价不生成事件；复用旧 ts 时 CFFEX 09:00/09:25 自动纠正为 09:30。`roll_events.json`/`roll_events_validated.json` 各迁移 92 条 CFFEX 事件 `ts 09:00:00→09:30:00`（仅 ts，old/new price/source/verified 等不变），备份 `backend/data/backups/roll/cffex-0930-20261206-195420/`；`verify_data.py` 按品种区分 CFFEX 09:30 盘中口径，`engine.py`/`roll.py`/`build_intervals.py` 注释同步。定向 124 passed、ruff/mypy 过 |

### 1.8 R-26 交易工作台（2026-12-01 立项；2026-12-02 批次 1 + 尾项完成，PASS(SIM)）

> 需求定义：`requirements/current.md` R-26（**`VERIFIED_DONE`（PASS(SIM)），2026-12-02**）、§1 `SRC-1201-WB`、§0.4 2026-12-01/2026-12-02 delta、§11.1 Q21。本表只记批次/待办与验收，不承担需求状态。
> **批次 1 + 尾项已完成**：`/dashboard` 就地升级为交易工作台五 Tab、分页/筛选、工作台内 K 线抽屉（**默认周期 `day`**，与 `/market/:symbol` 共享 `ats.market.interval.v1` 及可用周期集合含 4h、同 bar 聚合）、行详情、保护单唯一入口、挂单/保护单行详情、时区 UTC ISO、跨日重置；旧 `/trading`、`/protective-orders` 已 404，HomeView/ProtectiveOrdersView/OpenOrdersCard 删除、旧测试迁移。**尾项交付**：**F-116 CLOSED**（`kind` 服务端全量过滤，列表/total/统计同集合）、**F-117 CLOSED**（`oco_group` 按组读取完整腿、跨页可改价、半组 fail-closed）。**验收证据**：`vue-tsc -b` **0 error**、全量 Vitest **100 files/1032 tests passed**、定向 E2E **25 passed**（drawer 4 + protective/workflow 21，分两次运行）、后端保护单定向 **50 passed**、`r0f` **3912 passed（332s）**；reviewer 通过（无严重，周期 fallback/可用集合一般项已修）；**UI 审（真实 Chromium 截图）复审通过**——初次 4 条 P1 已由 frontend 修复、复验 **0 P0/P1**，残余 5 条 P2 仅记录（见下方「UI 审」表，不进批次 2、不阻塞）。截图证据 `backend/data/acceptance/20261202/r26-batch1-ui/`（gitignored，7 张 PNG + `README.md`），脚本 `scripts/test/ui_audit.sh`（隔离 E2E 栈 Chromium，1440×900 / 760×900，fixture 约 120 根日线）。**R-26 不要求真实 T3。下一批仍为批次 2 = R-01/R-03/R-09 策略编辑器 + 完整方向沙箱 dry-run（PASS(SIM)），见 git 历史（执行计划已归档）。**
> 用户已确认口径：**路由 = `/dashboard` 就地升级（方案 A：原 HomeView 页面路径保留为工作台；不新增 `/trading`、不做重定向）**；Tab=持仓/挂单/委托/成交/保护单，默认持仓；每 Tab 分页；成交按时间范围筛选（**默认今日**）；行右侧图标看详情、持仓行跳品种；挂单可撤单/改价；委托只读；保护单独立 Tab 且是**唯一**管理入口、**允许新建**；旧 `/protective-orders` **直接删除（不重定向）**、侧栏独立入口删除；下单面板随开仓创建止损/止盈保留；K 线定位改为**工作台内 K 线抽屉**（成交行 K 线图标打开、定位对应周期/成交；关闭回原 Tab/分页/筛选并高亮原行；不走浏览器返回；同 bar 多笔成交聚合一个标记，点开列表高亮目标成交；**抽屉内保护线只读**）。

| 批次 | 范围 | 状态 | owner | 依赖/触发 | 验收/证据 |
|---|---|---|---|---|---|
| R26-B1 | 后端契约：委托（全部委托含终态）/成交/持仓/挂单/保护单列表统一分页与时间范围筛选参数；成交周期/合约字段可定位；保护单 API 复用现有 `protective-orders`（含 `PATCH /oco/{group}`）；**不新增下单/平仓路径** | **DONE（PASS(SIM)）** | backend/architect | 已定路由（`/dashboard` 就地升级） | 后端 `r0f` **3901 passed（302s）**；接口契约与 `docs/features/*.md` 现状页同步；分页/筛选边界（非法区间、空结果、最大页）单测通过；时区统一 UTC ISO、跨日重置由 reviewer 第二轮修复并补测试 |
| R26-B2 | 前端工作台：`/dashboard` 就地升级为 5 Tab（默认持仓）、每 Tab 分页、成交时间范围筛选（默认今日）、行右侧详情图标、持仓行跳 `/market/:symbol`、挂单撤单/改价（二次确认）、委托只读、成交详情、保护单 Tab（新建/编辑/撤销/OCO 成组改价，复用原页能力）、工作台内 K 线抽屉（保护线只读）与同 bar 聚合标记 | **DONE（PASS(SIM)）** | frontend/ui | R26-B1 契约；路由已定 `/dashboard` 就地升级 | `npx vue-tsc -b` exit 0；全量 Vitest **99 files/1012 tests passed**；K 线抽屉（尾项已将默认改为 `day` 并与详情共享）、同 bar 聚合、行详情、挂单/保护单行详情、UTC ISO、跨日重置完成；定向 E2E `trading_desk*.spec.ts` **9 passed** |
| R26-B3 | 删旧入口与迁移：删除 `/protective-orders` 路由、侧栏入口、`TITLES` 映射与旧页面组件；迁移 `protective_orders.spec.ts` 等受影响用例；同步 `global-shell.md`/`protective-orders.md`/`dashboard.md`/`market-symbol.md` 现状描述 | **DONE（PASS(SIM)）** | frontend/test/product | R26-B2 可用 | 旧 `/trading`、`/protective-orders` 已 **404**；侧栏无独立入口；HomeView/ProtectiveOrdersView/OpenOrdersCard 已删除；旧测试已迁移；`vue-tsc` + Vitest 全量通过 |
| R26-E2E | 工作台验收 E2E（真实浏览器 + 真实后端业务接口；交易类提交可截获防真实成交，但契约/列表/分页/筛选必须真实） | **DONE（PASS(SIM)）** | test | R26-B2/B3 | 定向 E2E `trading_desk*.spec.ts` **9 passed**（隔离栈真实后端）；覆盖五 Tab/分页/成交时间筛选/行详情/挂单撤改/委托只读/保护单唯一入口/K 线抽屉回原 Tab 高亮 |
| R26-B1-tail | 批次 1 尾项（后端）：`GET /api/protective-orders` 新增 `kind`/`oco_group` 服务端过滤，列表/total/统计同一 SQL 链路；`PATCH /oco/{group}` 契约不变 | **DONE / F-116·F-117 CLOSED** | backend | R26-B1 | 保护单定向 **50 passed**、`r0f` **3912 passed（332s）**；非法 kind/空 oco_group 422、分页/total 一致性单测通过 |
| R26-B2-tail | 批次 1 尾项（前端）：周期默认 `day` 且详情↔抽屉共享；删除“类型筛选作用于当前页”文案；OCO 按组读取完整腿、跨页可改价、半组 fail-closed | **DONE / F-116·F-117 CLOSED** | frontend/ui | R26-B2 | `vue-tsc -b` 0 error、全量 Vitest **100 files/1032 tests**、定向 E2E **25 passed**（drawer 4 + protective/workflow 21）；reviewer 通过、UI 审（真实 Chromium 截图）复审通过（4 条 P1 已修、复验 0 P0/P1） |

**验收清单（可执行；批次 1 已满足，保留为回归基线）**

1. 前端类型检查：`cd frontend && npx vue-tsc -b` exit 0。
2. 工作台 E2E：`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/<workbench>.spec.ts` 通过；断言：
   - 进入即「持仓」Tab，另 4 Tab 可切换且 URL/状态不丢；
   - 每个 Tab 有分页，翻页后 Tab/筛选保持；成交 Tab 默认「今日」，起止日期筛选生效，逆序/非法区间被拦截；
   - 持仓行点击进入 `/market/:symbol`；行右侧详情图标打开详情；
   - 挂单行撤单/改价二次确认后列表更新；委托行无撤改入口（只读）；成交详情字段齐全；
   - 保护单 Tab 可新建/编辑/撤销/OCO 成组改价，且工作台外无保护单入口；
   - K 线抽屉：点成交行 K 线图标 → 抽屉打开并定位到目标成交所在 bar；**抽屉内保护线只读（不可拖拽/改价）**；关闭后回到**原 Tab/页码/筛选**且原行高亮；**浏览器历史不新增条目**（未走浏览器返回）；
   - 同一 bar 多笔成交只渲染一个聚合标记，点开列表后可高亮目标成交。
3. 旧入口删除：访问 `/protective-orders` 不出现保护单页；侧栏无「保护单」独立入口；`grep -rn "protective-orders" frontend/src` 无路由/侧栏/标题残留（测试/文档除外）。
4. 后端（R26-B1 有改动时）：`cd backend && pytest <受影响用例>` 通过。
5. 文档：`docs/features/*.md` 现状页与 `global-shell.md` 路由表同步；不得只改代码留下文档旧入口。

**非目标/边界**：不改下单/平仓语义与 F-10；不改保护单触发/OCO 撮合算法；不做移动止损；**不新增 K 线成组拖线**（拖线只改被拖单腿）；不做旧路由重定向；不新增工作台之外的第二套列表页。

**已定（2026-12-01）**：工作台路由 = `/dashboard` **就地升级**（方案 A：原 HomeView 页面路径保留为工作台；不新增 `/trading`、不做重定向），侧栏沿用总览/交易工作台入口。

**已定（批次 1 实现时落定）**：工作台路由 = `/dashboard` **就地升级**（方案 A：原 HomeView 页面路径保留为工作台；不新增 `/trading`、不做重定向），侧栏沿用总览/交易工作台入口；委托 = 含终态全部委托、只读；成交默认今日；K 线抽屉默认 **`day`**（与详情页共享 `ats.market.interval.v1`，含 4h）；保护单 Tab 保留状态/类型筛选（类型筛选已由后端 `kind` 服务端全量，F-116 CLOSED）；admin 他人 owner 维持只读边界。

**批次 1 尾项已完成（F-116/F-117 均 CLOSED，不阻塞 PASS(SIM)）**：F-116 保护单 `kind` 已下推 SQL 服务端过滤，列表/total/统计同集合；F-117 已支持按 `oco_group` 读取完整组，跨页组可改价，非恰好 2 条 ARMED/止损止盈非各一/含策略或旧 trailing/存在不可编辑腿时 fail-closed、不提交半组。

**UI 审（真实 Chromium 截图复审通过；残余 P2 仅记录不修）**

> 证据：`backend/data/acceptance/20261202/r26-batch1-ui/`（gitignored，7 张 PNG + `README.md`；Chromium 1440×900 / 760×900；fixture 约 120 根日线）。生成脚本：`bash scripts/test/ui_audit.sh [任务名]`（隔离 E2E 栈跑 `tests/e2e/trading_desk_ui_audit.spec.ts`，默认任务 `r26-batch1-ui`）。

**初次审出、已修复的 P1（frontend 修复后复验 0 P0/P1）**

| 编号 | 问题 | 级别 | 状态 |
|---|---|---|---|
| R26-UI-P1-01 | 保护单统计“已平仓/失败/0”复用涨跌色 | P1 | **FIXED**：改为中性/警示色（已复验） |
| R26-UI-P1-02 | OCO 当前值被裁切 | P1 | **FIXED**：当前值独立行 + 对象信息（已复验） |
| R26-UI-P1-03 | 5 根日线 fixture 下 K 线主副图误读 | P1 | **FIXED**：UI 审计 fixture 改为约 120 根日线（已复验） |
| R26-UI-P1-04 | 760 宽抽屉不显示成交列表 | P1 | **FIXED**：抽屉打开自动展开目标 bar 成交列表并高亮（已复验） |

**残余 P2（本轮真实截图审，仅记录、不进批次 2、不阻塞 R-26）**

| 编号 | 问题 | 级别 | 状态 |
|---|---|---|---|
| R26-UI-06 | OCO 输入无千分位 | P2 | OPEN（记录，不阻塞） |
| R26-UI-07 | 主操作按钮青绿色与基线文字不一致（待确认以 theme 为准） | P2 | OPEN（待确认，不阻塞） |
| R26-UI-08 | 风险度绿色标记语义需确认 | P2 | OPEN（记录，不阻塞） |
| R26-UI-09 | 买卖点密度偏高 | P2 | OPEN（记录，不阻塞） |
| R26-UI-10 | 日线 bar 标题含 `00:00:00` | P2 | OPEN（记录，不阻塞） |

**上一轮离线审 P2 记录（保留，未在本轮真实截图审逐一复验）**：R26-UI-01 loading 时 total/统计先显 0；R26-UI-02 业务状态色复用涨跌色；R26-UI-03 OCO 阻断错误 toast 3s 自动消失；R26-UI-04 列表空态高度不统一；R26-UI-05 成交 Tab 切走再回第 1 页（与“保留分页”不一致）。

### 1.9 批次 2：策略编辑器 R-01/R-03/R-09（2026-12-03 完成，PASS(SIM)）

> 需求状态以 `requirements/current.md` 为准（R-01/R-03/R-09 已 `VERIFIED_DONE`，PASS(SIM)，**不要求真实 T3**）；执行计划与设计页已按生命周期归档（见 git 历史），本表只记批次与残余待办。

| 项 | 内容 | 状态 | 证据/备注 |
|---|---|---|---|
| B2-EDITOR | 详情源码/历史版本 CodeMirror；参数四类结构化；运行检查面板；保存/启动门禁 | **DONE（PASS(SIM)）** | `vue-tsc -b` 0 error；全量 Vitest **102 files/1056 tests**；定向 E2E `strategy_editor` + `strategy_editor_dry_run` **7 passed**；旧 `/validate`、旧 textarea/`schemaText` 删除 |
| B2-DRYRUN | 分层沙箱 dry-run：最小启动层（真实 bwrap、无网络/无凭证/只读源码/超时）+ 短样例模拟层（多品种/多周期样例 bar + fake broker），零副作用、fail-closed | **DONE（PASS(SIM)）** | 后端 `r0f` **3994 passed**；真实部署栈 API→`strategy_validation` dry-run **200 PASS**（API 无 bwrap 权限、validation 有 bwrap）；零 `trade.order`/intent/订单/持仓/保护单写 |
| B2-ACL | `strategy_validation` 独立进程（无公开端口、Redis 请求/响应），无 DB/CTP、不读 `.env`、只挂 backend；validation ACL 不能访问 trade key；`api_dashboard` 不加 cap | **DONE** | 部署栈验收通过；**`VALIDATION_REDIS_URL` 必填 fail-closed（不回退 `REDIS_URL`）** |
| B2-DOC-P2 | 设计页曾写 `VALIDATION_REDIS_URL` 默认回退 `REDIS_URL`，与实现“必填 fail-closed”不一致 | **CLOSED（2026-12-03）** | 设计页/执行计划已归档（见 git 历史），最终口径为**必填 fail-closed、不回退 `REDIS_URL`**，与实现一致 |

**批次 2 UI 审 P2 收口（2026-12-03 最终收口；真实截图 7 张，复审 0 P0/P1）**

> 证据：`backend/data/acceptance/20261202/batch2-strategy-editor/`（gitignored，7 张 PNG + README）；复审结论 0 P0/P1。**2026-12-03 收口**：02/03/04/05 已修，01 按主题口径裁定不判缺陷；本表状态更新，不再作为 OPEN 待办。

| 编号 | 问题 | 级别 | 状态 |
|---|---|---|---|
| B2-UI-01 | 主操作按钮绿色与基线不一致 | P2 | **ACCEPTED（主题口径）**：保留现有 Naive primary 绿色主操作；蓝色 `--accent` 用于信息强调/导航；不再判为缺陷（见 `docs/agents/ui.md` 主题基线） |
| B2-UI-02 | 折行续行缩进不符合预期 | P2 | **FIXED**：CodeMirror `.cm-line` 悬挂缩进 + 真实 Chromium 几何断言 |
| B2-UI-03 | 错误位置/重复提示 | P2 | **FIXED**：移除操作卡重复错误；保存表单顶部 `formError` 保留（属不同错误源） |
| B2-UI-04 | 文案“下方”指向不清 | P2 | **FIXED**：“下方”改“上方” |
| B2-UI-05 | 账号上下文截图差异 | P2 | **FIXED**：截图统一激活 E2E-W3-A |

**批次 2 技术残余（已接受设计限制，不属批次 2 缺陷，不阻塞）**

| 项 | 处置 | 说明 |
|---|---|---|
| Redis List 非 at-least-once | ACCEPTED | 已接受的设计限制，非本批缺陷 |
| v1 无缓存 | DEFERRED | 已接受的设计限制，后续按需演进 |
| 样例级风控 | ACCEPTED | dry-run 短样例仅做基本风控，非生产级校验 |
| validation 单点 | ACCEPTED | `strategy_validation` 单进程，已接受 |
| 无真实 T3 | ACCEPTED | 本批明确不要求真实 T3，PASS(SIM) |


### 1.10 批次 3：回测多周期 R-11.9/R-11.12（2026-12-04 完成，PASS(SIM)）

> 需求状态以 `requirements/current.md` 为准（**R-11.9/R-11.12 已 `VERIFIED_DONE`（PASS(SIM)），R-11 整项 VD**）；执行/设计页已按生命周期归档（见 git 历史），本表只记批次交付、证据与残余待办。
> **口径**：扫描多信号周期 + 单执行周期，`execution_interval` 真实参与成交；候选线性、不并行持仓；**`signal>=execution` 快执行、`signal<execution` 支持慢执行（A2c：pending + 下一根 execution bar open 截断重确认后成交，覆盖/反向/换月/风控/过期全落审计，不再 422）**；**回测离线批次，不要求真实 CTP T3**。

| 子批 | 范围 | 状态 | 证据/结论 |
|---|---|---|---|
| 3-A0 | 不改业务代码采集旧单周期基线（固定样本 + 真实 rb、4 次真实换月） | **DONE/PASS** | `202612/batch3/a0/`：不可接受漂移 0、固定样本 8 例重复一致、真实数据 1m/5m/15m/60m/day 覆盖；结论 `signal>=execution` 可证下一根执行 bar open 成交；`signal<execution` 原始口径判有未来函数风险（**后经 A2c 以截断输入重确认实现合法慢执行，覆盖此风险判定**） |
| 3-A1 | 共享执行/换月机制抽取（`roll_execution.py`），经典/CODE 注入不同决策/锚/时点 | **DONE/PASS** | `202612/batch3/a1/`：A0 回放 diff 0、ruff/mypy/pytest 通过 |
| 3-A2a | `MultiPeriodBacktestEngine` runtime 协议化 + `BuiltinSignalRuntime`，内置真双周期 | **DONE/PASS** | `202612/batch3/a2/`：`signal==execution` 对拍 A0 零漂移；`signal>execution` 手写样本下一根执行 bar 成交；`signal<execution` fail-closed；60m `POSITION_MISMATCH` 保持 |
| 3-A2b | 内置语义去重（换月编排/成交入账/复权/ATR/裁决/风险/日切下沉共享层）**强制门** | **DONE/PASS** | `202612/batch3/a2b/`：六域（指标/权益/成交/换月/成本/运行语义）逐项零漂移、单一实现静态门禁通过；before/after 对拍一致 |
| 3-A2c | 慢执行 pending/revalidation：`pending_execution.py` 状态机、`builtin_signal_runtime` 慢执行队列/截断重确认/open 成交/优先级、`SignalGenerator.confirm_pending`、结果 `pending_audit/pending_stats`、扫描移除慢执行 422 | **DONE/PASS** | `202612/batch3/a2c/A2C_REPORT.md`：E01～E10 PASS；定向 pytest **150 passed**、ruff/mypy 通过、快执行对拍 A2b **diffs=0**；真实离线 rb/TA/MA × `1m→15m`/`5m→30m`/`15m→60m` **9/9 成功、created_total=1704**（2025-09，非实盘/无 CTP）；审计覆盖 FILLED/SUPERSEDED/INVALIDATED/RISK_REJECTED/CANCELLED_REVERSE/EXPIRED/REJECTED |
| 3-A3 | 扫描契约/线性候选：独立 `ScanRequest`（删 `interval`）、`scan_service.scan_candidates`、数据覆盖/部分失败/稳定排序/可复现 | **DONE/PASS** | `202612/batch3/a3/A3_REPORT.md`：旧 `interval` 422、`max_active_candidates=1`、同输入逐字符串一致、单 interval 对拍旧 `grid_scan` 0 差异、0 成功 422；`scanner.py` 删除；**`signal<execution` 422 已由 A2c 移除（改为慢执行），慢执行缺前序数据返回 `SCAN_DATA_MISSING(cycle=confirmation)`** |
| 3-A4 | 报告 meta（R-11.12，独立轨道）：`report_meta.py` 周期标签 + 换月三态；三路报告字段 | **DONE/PASS** | `202612/batch3/a4/`：`test_report_meta.py` 10 passed、受影响 137 passed；字段只增不改，历史报告后端不回填 |
| 3-A5 | 前端 `features/backtest`（ScanModal/scan/reportMeta/api）+ `BacktestView` 接入 + 慢执行提示/结果视图/pending 统计 + E2E/UI | **DONE/PASS** | `20261204/batch3-backtest/`：`vue-tsc` 0、Vitest 全量 **103 files/1083**、`backtest_multitimeframe_scan` **3 passed** + 旧回测相关 **16 passed**；**2026-12-04 本轮实跑 3 passed**；UI 截图（扫描表单/结果、慢执行提示/结果、报告 meta 新/旧、760/1440）复审通过。**UI P2 注意**：审计截图为隔离 E2E 栈真实 Chromium，但数据为 fixture/mock，只用于视觉/交互走查，不代表真实业务数据；本次复审无 P0/P1 阻断，P2 仅记录不阻断 |

**门禁与证据汇总**：后端 `r0f` **4102 passed**（A2c 后）；A0 六域零漂移 + 单一实现门禁 + A2c 快执行对拍 `diffs=0`；前端 `vue-tsc` 0 error、全量 Vitest **103 files/1083 tests**；reviewer 通过（2 严重已修；A2c 通过）。**旧断言/旧实现删除**：后端旧 `interval` 扫描字段、`grid_scan`/`scanner.py`、旧扫描测试入口；前端 `lib/backtest_scan.ts`、`api/backtest.ts` 扫描类型/方法、单信号周期提示与「执行周期不存在」断言；`backtest.spec.ts`/`backtest_scan.spec.ts` 迁移到新契约，权限/结算/成本主断言保留。

**残余（不阻塞 VD）**：

| 项 | 状态 | owner | 说明 |
|---|---|---|---|
| `SCAN_SIGNAL_INTERVAL_INVALID` 契约回写 | **OPEN** | architect | 实现使用 `SCAN_SIGNAL_INTERVAL_INVALID`（非法信号周期），设计页 §5.3 只列 `SCAN_SIGNAL_INTERVALS_EMPTY`/`TOO_MANY`；需 architect 在 §5.3 补该错误码，代码不改 |
| 真实离线扫描数据验收（E12-3-05） | **CLOSED（A2c，不阻塞 R-11.9 VD）** | backend/test | `202612/batch3/a2c/`：`backend/data/bars` 2025-09，rb/TA/MA × `1m→15m`/`5m→30m`/`15m→60m` **9/9 成功、created_total=1704**；**非实盘、无 CTP/网络**（离线历史数据，不作真实 CTP T3） |
| `CANCELLED_ROLL` 真实换月样本缺失 | **OPEN（不阻塞 VD）** | test | 2025-09 区间内无可触发换月的 pending，`CANCELLED_ROLL` 由固定样本 `test_roll_cancels_pending_before_confirmation` 覆盖，**未以真实数据冒充**；待更长区间/跨换月样本补验 |
| A2b 证据为外部来源 | **OPEN（不阻塞 VD）** | product/test | A2c 报告的 A2b 六域零漂移对拍证据来自外部归档，非本仓库固定样本直跑；需补归档或复跑留证 |
| 真实多品种范围有限 | **OPEN（不阻塞 VD）** | test | 真实离线仅 2025-09、3 品种（rb/TA/MA）；更多品种/更长区间尚未扫描，勿据此宣称全品种覆盖 |
| B-5 复权入口/换月日 K 线标记 | **DONE（a3d1007 + 代码卫生，2026-12-06）** | frontend/backend | 复权配置入口与 K 线换月标记已随 a3d1007 落地；后端路径/校验常量与 `/roll-events` 空事件状态已卫生化（见 §1.7 B-5） |

### 1.11 S10：IR 参数扫描（2026-12-10 VERIFIED_DONE）

> 需求基线见 `docs/features/ir-scan.md`；**未改 `requirements/current.md` 冻结版本号/统计口径**，本批由 `current.md §0.4` 的 2026-12-10 S10 delta 记录叶子 **R-11.9.1（扫描支持 IR 参数网格）**。**状态 `VERIFIED_DONE`**：真实浏览器 + 真实后端 IR E2E 已补齐（真实 `/api/backtest/scan` 200）。

| 项 | 范围 | 状态 | 证据/结论 |
|---|---|---|---|
| S10 后端契约+执行 | `/api/backtest/scan` 按版本 `kind` 分流：IR/CODE 最新 `runnable` 版本可扫、LEGACY 422；IR int-only 网格、PLAN 不一致 422 `SCAN_PLAN_MISMATCH`、规则遮蔽 422 `SCAN_PARAM_SHADOWED`、无 int 参数 422 `SCAN_NO_SCANNABLE_PARAMS`；worker 内直接执行 `IrBacktestEngine`、无 bwrap；API 只投递、无 SYS_ADMIN；不复权；候选 = 网格组合；响应 `strategy_id/strategy_version` 为实际值 | **DONE** | 后端定向 **115 passed**（含 `tests/application/test_scan_ir.py` 真实 `IrBacktestEngine` 候选执行）、`r0f` **4372 passed**；代码 `scan_ir.py`、`router/backtest.py`、`backtest_scan_consumer.py` |
| S10 前端 | 任务详情页 IR 入口、PLAN 品种/周期只读、无复权控件、无 int 参数禁用、候选数 = 网格组合、结果区复用 | **DONE** | 前端单测 **48 passed**、全量 **110 files / 1149 tests**；`useBacktestDetail.ts`、`ScanModal.vue`、`scan.ts` |
| S10 E2E | 真实浏览器 + 真实后端：真实 IR 策略 `e2e-ir-detail` → 真实 IR 回测任务 → 页面扫描 → 真实 `/api/backtest/scan` 200；seed 新增 int 参数 `lookback` | **DONE** | `frontend/tests/e2e/backtest_ir_scan.spec.ts` **1 passed**（`15m → 3m`、`lookback=5`、308 笔、`partial=false`）；既有回测 E2E **5 passed**（含 `backtest_scan_permission.spec.ts` 3 条）；证据 `backend/data/acceptance/20261210/s10/e2e-real/` |
| 残余 | 真实 IR 扫描端到端 | **CLOSED（2026-12-10）** | 已由 `backtest_ir_scan.spec.ts` 真实链路补齐；S10 现以真实浏览器 + 真实后端为验收口径 |

## 2. P2 优化（不阻塞主账本）

> **2026-11-18 关闭移出**：`P2-16`（行情真实盘中高频 tick 性能未取得）已由真实夜盘证据
> `backend/data/acceptance/20261118/night-live/` **PASS 关闭**——单 `md.quotes.batch` SSE 1 连接、
> 86 品种、1.62 帧/s、hover p95 1ms、点击 174ms、返回再点 72ms、返回长任务 70ms、
> K 线窗口 1500/末根实时。**P2-15 仍 OPEN**（同一证据显示返回瞬间长任务 70ms，与基线 62–88ms 同量级）。
>
> **2026-11-20 长稳 soak（真实 lane，均 PASS）**：① `20261120/keepalive-soak-real`（6.0m、28 采样）：
> DOM 4033→4032（−0.02%）、listeners 644→644（0%）、行情 EventSource 恒 1、KLine 身份稳定/canvas 新建 Δ0、
> 86/86 卡片复用；详情静置 5min DOM +0.07%/listeners +2.02%（一次性）/heap +3.69%；
> 隐藏冻结/恢复 4ms 补报价；FPS 60.6–61.9；仅 warmup 1 次 74ms 长任务。② `20261120/worker-soak-real`
> （20 往返 + 5min 静置 + hidden/visible，11.4m）：`nodeGrowth=-0.07%`、`listenerGrowth=0`、`heapGrowth=+7.5%`、
> 行情 ES 恒 1、`klineIdentityStable=true`/canvas Δ0、worker 响应比 1（355/355）、隐藏期间 0 请求/恢复 5ms、
> 长任务仅 1×70ms、`failures=[]`。结论：**无泄漏/无持续增长**；唯一长任务仍属 P2-15 既有项，不新增需求叶子。

| ID | 项 | 影响 | 下一步 |
|---|---|---|---|
| P2-01 | admin 多 owner `activeId` 取第一个 `is_active` | admin 可能显示/下单到其他 owner 账号 | DONE（`b24836e`）：admin 默认只看自己账号；显式 owner_id 筛选；查看他人只读 |
| P2-02 | 下单 POST 无 `account_id` 字段 | admin/多账号场景下单账号不可控 | DONE（`b24836e`）：`account_id` 必填；普通用户只能自有，admin 显式指定并校验存在；前端显式携带。**2026-11-22 真实浏览器 + 真实后端 E2E 补证（`20261122/ui-iu2/`，5 passed；仅交易类（下单/平仓）与 start 请求截获防真实成交）→ 矩阵升 VD** |
| P2-03 | 前端请求挂起无客户端超时 | 页面可能长时间 loading | DONE：统一 `apiFetch`，默认 15s，长请求 60s/豁免，支持调用方 AbortSignal；Vitest 9 passed |
| P2-04 | B9 拒单 `reject_reason` 为空 | 审计/展示信息不足 | DONE：StatusMsg/ErrorID/ErrorMsg 统一补非空原因，迟到真实原因可覆盖占位 |
| P2-05 | B10 `InsertTime` 与本地差约 6.5 分钟 | 时间核对偏差 | DONE（`b292c15`）：订单/成交显示柜台时间 + 本地接收时间；原样落库不换算；migration `a9b0c1d2e3f4` 已执行 |
| P2-06 | B11 重启瞬态 `ok=false` | 重启窗口短暂阻断 | 观察项：已自动恢复，暂不抑制 |
| P2-07 | B12 重启 CANCELLED 无 audit_log | 审计缺口 | DONE：已复核，审计/测试通过 |
| P2-08 | Balance 缺失回落 Available | 权益口径边界 | DONE：已复核，缺 Balance 显式未知不回落 Available |
| P2-09 | 保护单用品种级行情而非合约级 | 跨月价差可能影响触发价 | **SUPERSEDED/CLOSED**：并入 F-83（合约级行情已提交 `7210f1d`，331 rb STOP 3044 真实触发 PASS）；F-80 起保护单经 `QuoteSnapshotReader` 取执行源。本行不再单列 |
| P2-10 | `DailyPnl`/`Settlement` NULL 唯一键 | 历史 NULL 行并发重复风险 | DONE：migration `d2e3f4a5b6c7` 已执行，两索引上线 |
| P2-11 | `accounts.spec.ts:515` admin 环境纠正用例 | 保存后立即 `listAccounts` 偶发取不到新账号，导致 undefined 竞态 | DONE：`expect.poll` 等真实列表落库；环境纠正 E2E 6/6（repeat 3） |
| P2-12 | TDX/ExHq 历史 `contract` 大小写混存 | 历史行精确比较可能漏匹配（F-105 遗留） | DONE：入口统一 `normalize_contract_label`；历史 184 个 Parquet 仅 contract 规范化，dry-run 0；备份 `data/backups/contract_case/20261113T212507/manifest.json` |
| P2-13 | 对账可观测性一般项（reviewer `31df2ab`） | ① `next_retry_at` 与实际调度不一致；② 预检 degraded 被账号旧键掩盖；③ Redis 写失败无补偿；④ 非 dict payload 500 | DONE（`31df2ab`）：周期 60s/预检 10-30s/resync 2-30s 同源；全局 degraded 覆盖单账号+聚合；pending dirty 恢复补写；非 dict 按 unknown |
| P2-14 | 迟到历史 `final` 在 K 线图不重绘历史根（2026-11-18） | 收盘/断线补发的 `final` 若落在非末根历史，store 与窗口数组已更新、顶部指标/成交标记按新值重算；但 klinecharts v10 无历史根增量 API，为避免丢缩放/滚动不 `resetData`，canvas 历史根仍是旧值，二者在下一次切周期/换品种/REST 重载前可能不一致。不影响交易/风控（执行链不读图表） | OPEN（owner=frontend）：`lib/kline_window.ts`/`KLineChart.vue`；触发=用户需要精确历史指标或出现误解。修复方向：记录"窗口含未重绘历史"标记，在用户空闲/停止缩放后合并一次 `resetData`，或等图表库支持历史根更新；不得改为每帧全量重载 |
| P2-15 | 行情列表返回瞬间长任务（2026-11-18） | `/market/:symbol` 返回 `/market` 时仍有长任务；真实夜盘 `night-live` 实测 **1 次 70ms**（基线收盘/注入 62–88ms），持续高频 tick 的点击/hover 已由 `4a530e5` 明显缓解（夜盘点击 174ms、返回再点 72ms、hover p95 1ms），非回归。**2026-11-20 长稳复核**：`keepalive-soak-real`（真实 lane，6.0m/28 采样）仅首屏 warmup 1 次 **74ms**，20 往返 + 5min 静置期间 `longtaskDeltaCount=0`；`worker-soak-real`（20 往返 + 5min 静置 + hidden/visible）全程仅 1 次 **70ms**，未恶化 | OPEN（owner=frontend）：`20261118/night-live/EVIDENCE.md`、`20261118/market-back-lag/summary.md`、`20261120/{keepalive-soak-real,worker-soak-real}/result.md`；触发=用户对返回手感仍不满意。下一步：拆因 SSE 重连/组件挂载/缓存重建，按需优化首帧；不得改回全量重载 |
| P2-17 | 账号列表仍为卡片、未行化（原设计确认“列表行，不做单独卡片”） | 违反 S-11 设计基线与全局布局一致性（U-15）；仅展示层，不影响数据/交易正确性 | **DONE（2026-11-22）**：`AccountsView.vue` 已按列表行重排（名称/环境/服务窗口/测试结果/操作），Vitest/E2E 通过、`vue-tsc` 通过；`docs/features/accounts.md` 已知限制同步移除 |
| P2-18 | S-01 改价/改量失败补偿文案未按错误码细化 | 后端已返回 `ORDER_NOT_AMENDABLE*`/`AMEND_*`/`CANCEL_NOT_CONFIRMED`/`REPLACE_FAILED` 等明确 code，前端目前多为通用提示；不阻塞功能，但用户下一步指引不足 | **DONE（2026-11-22）**：已按 `system-trading.md`「挂单 amend 与撤单失败语义」逐码给中文下一步提示（含 504 不重下、502 需手动重下），组件测试通过、`vue-tsc` 通过 |

## 2A. UI 文案清理（2026-12-13 立项，owner=product/frontend/ui/test）

> 规范唯一真相源：`docs/agents/product.md`「用户可见文案规范」（术语表/内部词替换表/裁决）。
> 来源审计：`/tmp/ui-copy-audit.md`（**过程报告，不作长期真相源**；本表是执行清单）。
> 批次顺序：批次 0（product 规范 + ui 验收清单，本轮完成）→ 批次 1（P0 单批，frontend）→
> 批次 2（P1 分 3 批，frontend）→ 批次 3（P2 随改动顺带，不单独占批）。
> 只改用户可见字符串/映射函数，不改逻辑、不改组件结构、不改业务代码。每批只审本批 diff。
> 验收：P0 禁用词扫描 0 命中、`vue-tsc` 0、ratchet 通过、受影响 E2E 全绿、
> `bash scripts/test/ui_audit.sh <任务名>` 截图经 ui 判定（无截图只能 PARTIAL）。
>
> **分级规则（2026-12-13 ui 复核后对齐，禁止同一禁用词跨页面同级不一致）**：
> ① **禁用清单词 = P0**（`product.md`「更新机制」的禁用词扫描清单：bwrap、sandbox/沙箱、Redis、
> PostgreSQL、canonical、final、outbox、fail-closed、idempotent、ownership、DRAINING、PRECHECK、
> next_open、R-10、M4-F-2/M4-F-3、kind=CODE、STRATEGY_PLAN、retained、reduce-only、ARMED、`bar` 裸词、
> 需求编号，以及主错误中的 API 原文/英文 detail）；
> ② **替换表词 = P1**（如 schema、severity、custom_code/form_generated、L7/L8 等，非主错误位）；
> ③ **风格/标点/单位/引号 = P2**。
> **注**：审计报告 P0 原 34 条（P0-01～P0-34）+ ui 复核升级 16 条（P1-* 升 P0，保留原编号）
> = 确定 P0 **50 条**；另有 P1-22 曾待 frontend 确认，本轮已确认并修复（条目不删、状态见下）。
>
> **执行结果（2026-12-14 final，2026-12-14 UI 最终签收）**：**P0 50/50 DONE**、**P1 11/11 DONE**；
> **P1-22 已确认主错误可能含 API 原文，已按 P0 修复**；**P2-01～06 DONE、P2-11～17 DONE**；
> P2-07～10 按保持项未改（理由见批次 3）。
> **P2-18 DONE**（结算最大回撤改中性、结算差异数改 `n-tag` 状态标签；回测/扫描最大回撤一并移除 `text-down`）；
> **P2-19 保持 DEFERRED**（账号切换核对属 UX 增强）；**P2-20 CLOSED**（760/1440 实测无 footer 遮挡）；
> **P2-21 保持 CLOSED**（业务 ID 留详情页上屏）；**P2-UI-01～08 全部 DONE**（时间、分页、确认图标、
> 保护单旧列、柜台时间、措辞、改价/保护单价格千分位）。
> **P2-OBS-03/04/05 已修复 → DONE**（换月 6 字文本态右缘 gap 13px/0 越界/卡等高 82px；回测交易明细
> `min-width:820` 1440 九列可见、末列距容器右缘 4.02px、容器无横滚；`NConfigProvider` 配 `zhCN`/`dateZhCN`，
> 日期值/请求不变）；**P2-OBS-01/02 保持 ACCEPTED**（已知可接受，不改）。
> **P2-OBS-06 已修复 → DONE**（`account_summary._settlement_date_cst` 用 `to_cst(...).date().isoformat()`
> 输出 CST 自然日：aware UTC 16:00 → CST 次日，naive 按本地日期；单测 21+18 passed）；
> **P2-OBS-08/09 转 ACCEPTED**（可选证据，不判缺陷、不阻塞 PASS）；**P2-OBS-07 保持 ACCEPTED**。
> **门禁（2026-12-14 UI PASS 收口）**：Vitest **114 files / 1180 tests** 通过；`vue-tsc`/lint/`ui_copy`/`ratchet frontend`
> 全 0；受影响 E2E **53 passed / 0 failed / 0 skipped（exit 0）**；截图 spec **13 passed**（16 PNG）。
> **UI 最终签收 = 完整 PASS，无 P0/P1**。证据 `backend/data/acceptance/20261214/ui-pass-closure/`
> （`README.md` + 16 PNG + `layout-assertions.json` + `vitest/vue-tsc/lint/ui-copy/ratchet-frontend/e2e-*` 日志）。
> 原「未覆盖 760 亮色、760 保护单/结算/回测、结算折叠展开、弹窗提交/错误、1100/900」**已在 `ui-pass-closure`
> 补测通过，旧缺口表述作废**；首启引导功能本身不存在，已移出缺口清单。剩余仅非阻塞 P2 观察（见批次 3），
> 不阻塞 PASS。**文案规范与清理工作已收口**，不再有未完成的文案条目。

### 批次 1 · P0（必须改：看不懂/内部实现泄露；frontend 一批完成）——**50/50 DONE（UI 完整 PASS，无 P0/P1）**

| # | 位置 | 当前 → 建议（简） | 状态 |
|---|---|---|---|
| P0-01 | `strategy/StrategiesView.vue:271` | bwrap 沙箱/DB/Redis → 「策略在隔离运行环境中执行，无法访问数据库、交易凭证或网络」 | DONE |
| P0-02 | `strategy/components/InstanceStatePanel.vue:470` | 来源 Redis/数据库 → 删除该标签或「状态更新于 HH:mm:ss」 | DONE |
| P0-03 | `cost/CostProfilesView.vue:419` | fail-closed → 未配置则阻断 | DONE |
| P0-04 | `cost/CostProfilesView.vue:516` | fail-closed → 将被阻断 | DONE |
| P0-05 | `cost/CostProfilesView.vue:327` | fail-closed → 回测/实盘将阻断 | DONE |
| P0-06 | `cost/components/CostProfileCard.vue:75` | 未配置（fail-closed）→ 未配置（将阻断） | DONE |
| P0-07 | `cost/components/CostProfileFormModal.vue:492,505,518,531` | fail-closed → 回测/实盘将阻断 | DONE |
| P0-08 | `account/components/AccountFormCard.vue:251` | 实盘 fail-closed 校验 → 按实盘从严校验 | DONE |
| P0-09 | `account/components/AccountRow.vue:77` | fail-closed → 按实盘从严校验 | DONE |
| P0-10 | `users/UsersView.vue:247` | M4-F-2/M4-F-3 → 删或「策略隔离与账号隔离」 | DONE |
| P0-11 | `lib/bar_source.ts:68` | final → 完整行情 | DONE |
| P0-12 | `lib/bar_source.ts:77` | tick 兜底 → 实时逐笔估算（非正式 K 线） | DONE |
| P0-13 | `lib/bar_source.ts:88,98,106` | canonical → 正式行情/正式来源 | DONE |
| P0-14 | `lib/bar_source.ts:171` | 磁盘/ts/定稿 → 该 K 线已存在正式数据，未覆盖 | DONE |
| P0-15 | `lib/bar_source.ts:181` | 同 ts/canonical → 同一 K 线多源，保留首个正式来源 | DONE |
| P0-16 | `lib/quote.ts:289` | R-10 → 保证金风控 | DONE |
| P0-17 | `account/AccountsView.vue:538` | `/me 未返回 id` → 删除 API 路径，写身份未知 | DONE |
| P0-18 | `strategy/components/StrategyRulesTab.vue:73` | `execution.mode`→ 下一根开盘 | DONE |
| P0-19 | `strategy/components/StrategyRulesTab.vue:35,43` | STRATEGY_PLAN/PLAN → 执行计划 | DONE |
| P0-20 | `strategy/StrategyWizardView.vue:212` | kind=CODE → 代码策略 | DONE |
| P0-21 | `strategy/StrategyWizardView.vue:441` | next_open/TTL → 下一根开盘；删 TTL | DONE |
| P0-22 | `strategy/components/VersionListCard.vue:40` | `version.kind` → `strategyKindLabel()`（规则/代码/历史策略） | DONE |
| P0-23 | `strategy/components/StrategyMonitorTab.vue:61` | ROLLING → 换月中 | DONE |
| P0-24 | `backtest/components/BacktestDetailHeader.vue:67` | tqsdk/TDX L7/L8 → 天勤/通达信 | DONE |
| P0-25 | `backtest/components/BacktestDetailHeader.vue:70,107` | vendor mapping → 数据映射 | DONE |
| P0-26 | `lib/protective.ts:288,305` | reduce-only → 只减仓 | DONE |
| P0-27 | `protection/ProtectiveOrdersPanel.vue:346` | ARMED → 保护中 | DONE |
| P0-28 | `account/components/AccountRow.vue:241` | PENDING 待执行信号 → 待执行信号 | DONE |
| P0-29 | `account/components/AccountSwitchModal.vue:132` | DRAINING → 退出中（保护执行） | DONE |
| P0-30 | `lib/instance_monitor.ts:134,143` | bar/final → K 线/正式行情 | DONE |
| P0-31 | `components/BacktestTimeline.vue:193` | trigger 周期闭合 bar → 触发周期 K 线收盘 | DONE |
| P0-32 | `backtest/composables/useBacktestDetail.ts:69,70,82` | L7/L8 换月 → 换月校验 | DONE |
| P0-33 | `backtest/ScanModal.vue:648` | roll_adjust=none → 固定不复权 | DONE |
| P0-34 | `backtest/ScanModal.vue:625` | 执行 bar open → 执行周期 K 线开盘 | DONE |
| P1-01（由 P1 升 P0） | `lib/instance_monitor.ts:254,272,273,385,388` | bar 评估/迟到 bar 丢弃/bar 冲突/信号 bar 闭合/最近 bar → K 线（`bar` 裸词属禁用清单） | DONE |
| P1-02（由 P1 升 P0） | `strategy/components/InstanceStatePanel.vue:534,580,589,599,607,617` | 本次/最近 bar、bar 源暂停、后端未返回 bar_source → K 线/未返回 K 线来源 | DONE |
| P1-03（由 P1 升 P0） | `trading-desk/components/KLineDrawer.vue:396` | 该 bar 的成交明细 → 该 K 线的成交明细 | DONE |
| P1-04（由 P1 升 P0） | `roll/RollsView.vue:122` 及表头「目标执行 bar」 | 目标执行 bar → 目标执行周期 | DONE |
| P1-05（由 P1 升 P0） | `roll/lib/roll_display.ts:19` | 等待执行 bar → 等待执行周期 | DONE |
| P1-06（由 P1 升 P0） | `api/rolls.ts:288,329,327` | retained/错过目标执行 bar → 已切出（保留在线）/错过目标执行周期 | DONE |
| P1-09（由 P1 升 P0） | `strategy/StrategyWizardView.vue:307,480,525` | STRATEGY_PLAN 规则/PLAN → 执行计划（`STRATEGY_PLAN` 属禁用清单） | DONE |
| P1-10（由 P1 升 P0） | `strategy/StrategyWizardView.vue:480,525,397` | PLAN · custom_code/form_generated → 执行计划 · 自定义代码/表单生成 | DONE |
| P1-15（由 P1 升 P0） | `strategy/lib/detail_display.ts:63` | 下一根开盘执行（next_open）→ 下一根开盘执行（删英文，`next_open` 属禁用清单） | DONE |
| P1-19（由 P1 升 P0） | `account/components/AccountRow.vue`（`last_test_msg`） | 原样显示 `last_test_msg`（主错误含英文 API 原文）→ errorText 映射，原文放 title | DONE |
| P1-20（由 P1 升 P0） | `trading-desk/TradingDeskView.vue:107` | 最近连接测试失败：`last_test_msg` 原文 → 中文摘要 + 原文 tooltip | DONE |
| P1-21（由 P1 升 P0） | `market/MarketView.vue:549` | 品种列表加载失败：`{{ market.error }}`（API 原文）→ `errorText(market.error)` | DONE |
| P1-25（由 P1 升 P0） | `roll/RollsView.vue:456` | `{{ risk.severity }}` 裸出 → `severityLabel()`（严重/警告） | DONE |
| P1-26（由 P1 升 P0） | `protection/ProtectiveOrdersPanel.vue:818` | `{{ riskOf(row).severity }}` 裸出 → `severityLabel()` | DONE |
| P1-28（由 P1 升 P0） | `strategy/components/StrategyRunCheckCard.vue:30` / `StrategyCodeTab.vue:25` | 分层检查（静态 → 沙箱 → 样例模拟）/隔离沙箱 → 静态检查 → 隔离环境 → 样例模拟（`沙箱` 属禁用清单） | DONE |
| P1-29（由 P1 升 P0） | `backtest/ScanModal.vue:540` / `components/BacktestTimeline.vue:193` | trigger 周期 → 触发周期 | DONE |
| P1-22（原 P0/P1 待确认） | `backtest/ScanModal.vue:519,847` 等直接 `{{ error }}` | 已确认主错误可能含 API 原文，已按 P0 修复（统一 `errorText` 包装） | DONE（按 P0 修复） |

### 批次 2 · P1（应改：中英混杂/同义不同词/状态不统一；按页面分 3 批）——**11/11 DONE（UI 完整 PASS）**

| 批次 | 范围 | 编号 | 状态 |
|---|---|---|---|
| 2a 策略系 | 向导/详情/版本/规则/监控/运行检查 | P1-07、P1-08、P1-11、P1-12、P1-16、P1-17、P1-18 | DONE |
| 2b 回测系 | 副标题/详情头/时间线/扫描/创建 | P1-13、P1-14 | DONE |
| 2c 换月+保护单+账号+成本+行情+工作台 | 剩余 | P1-23、P1-24 | DONE |

> **P1 共 11 条，全部 DONE**（07、08、11、12、13、14、16、17、18、23、24）。已移出：P1-01/02/03/04/05/06/09/10/15/19/20/21/25/26/28/29 共 16 条升 P0（均 DONE）；
> P1-22 已确认主错误可能含 API 原文、按 P0 修复；P1-27 与 P2-01 合并归 P2（`180s`→3 分钟，不重复）。
> P1-16/P1-17 保持 P1（`machineStateLabel`/`phaseTagText` 用户自定义值可用「未知（原值）」），本轮已实现。
> P1 细分见审计报告 §2 P1 表（`/tmp/ui-copy-audit.md`，过程凭证）；执行以 `product.md`
> 替换表为准。P1 典型：`schema`→参数定义、`severity`→严重/警告、`custom_code/form_generated`→
> 自定义代码/表单生成、`EXCHANGE_DEFAULT`→交易所基准值。

### 批次 3 · P2（随改动顺带，不单独占批）——**P2-01～06 DONE；P2-07～10 保持；P2-11～17 DONE；P2-18 DONE、P2-19 DEFERRED、P2-20 CLOSED、P2-21 CLOSED；P2-UI-01～08 DONE；另列 P2 观察**

- **P2-01～P2-06：DONE**（`180s`→3 分钟、`EXCHANGE_DEFAULT`→交易所基准值、`归一化 CSV`→标准 CSV、
  标点/引号统一等，已随本批实现）。**P1-27 并入 P2-01**（`SourceBadge.vue:50`「快照超过 180s」→「超过 3 分钟」），不重复立条。
  **其中 P2-04（时间/来源单位口径）与 P2-06（空态/占位文案）已于本批复核确认修复（DONE）**，不再单独跟踪。
- **P2-07～P2-10：保持，未改（有理由）**：P2-07「暗色/亮色」、P2-08「异常」与「数据缺口」、
  P2-09「导出 JSON/CSV」均语义已区分且正确，非文案缺陷；P2-10「更新于 HH:mm:ss」重复是必要的新鲜度标识，保留。
- **UI 债 P2-11～P2-17：DONE（2026-12-14 修复）**：

| ID | 页面/位置 | 修复摘要 | 状态 |
|---|---|---|---|
| P2-11 | `/users` | 最近登录补秒（`HH:mm:ss`） | DONE |
| P2-12 | `/market` | 说明文字去 ASCII `--`，改中文标点/破折号 | DONE |
| P2-13 | `/cost` | 1440 统计条加分隔，避免误读 | DONE |
| P2-14 | `/cost` 卡片 | 「历史 1」补「版本」；来源「手工录入（手工）」去重 | DONE |
| P2-15 | 策略详情 | 执行计划摘要卡空值显示「—」占位 | DONE |
| P2-16 | `/rolls` | 空态与页头「预检 / 创建计划」措辞统一 | DONE |
| P2-17 | `/accounts` | BrokerID/9999 从主告警降级为诊断；「凭证必填」改独立标签，不与状态徽标同形 | DONE |

- **额外 UI 复核文案修复（同批，均已实现）**：回测空态「回溯」、保护单「已落库」、换月子单提示、
  胜率正号、结算指标说明、行情已收盘重复、行情错误数量、回测分组说明、策略向导逗号文本、
  换月 `COST_UNKNOWN` 下一步。
- **P2-18～P2-21：product 裁决（2026-12-14，依据 `docs/agents/product.md` 文案规范 + `ui.md`
  「视觉不变量」V2/V3 + 当前代码行为）**：

| ID | 项 | 裁决 | 理由 / 后续动作 |
|---|---|---|---|
| P2-18 | 结算指标颜色语义 | **DONE（2026-12-14）** | 规范依据不变：涨跌类按 `ui.md` V2「涨红跌绿平灰、0/缺失灰」，业务状态按 V3「与涨跌色分离」。已收口：① `settlementMetricClass` 仅对方向性指标（`total_pnl/total_return/annual_return/profit_factor/expectancy`）着色，**最大回撤是风险幅度、不再泛用 `text-down`**；② `SettlementDetailPanel` 差异数改为 `n-tag` 状态标签（差异=warning、通过=success），不复用涨跌色；③ **回测/扫描最大回撤同步移除 `text-down`**。未新增视觉令牌，无需主题规范 |
| P2-19 | 账号切换核对入口 | **DEFERRED**（非文案，UX 增强） | 现有 `AccountSwitchModal.vue` 已提供核对：来源→目标账号名、切换政策、行情会话容量、运行实例数、旧账号持仓/挂单/保护单/待执行信号计数与不可用降级提示，**「切换前确认信息缺失」的原始事实已不成立**。剩余仅「目标账号环境（仿真/实盘）/服务窗口在确认框内显式展示」属 UX 增强，**不混入本轮 frontend 文案批次**。触发条件=用户反馈在 SIM/LIVE 账号间误切，或实盘多账号启用后产品要求二次核对；届时由 product 转 UX 需求单 |
| P2-20 | backtest 新建弹窗末字段被 footer 遮挡 | **CLOSED（2026-12-14）** | 760/1440 真实 Chromium 打开新建弹窗滚动到底实测，末字段与 footer 几何无覆盖、可点击，原「末字段被遮挡」**不成立**，关条；不作为布局 P1 |
| P2-21 | 策略/版本业务 ID 是否收进诊断 | **ACCEPTED/CLOSED**（保持详情页上屏） | `product.md` 已裁决「业务 ID（strategy_id/instance_id/run_id）**可上屏**（用户需定位）」。现状策略详情头 `StrategyDetailView.vue:333` 显示 `strategy_id`，符合规范；**结论：留在详情/头部与诊断信息中，主列表不展示、不收进折叠诊断**。无进一步动作 |

- **新增 8 项文案/呈现问题（2026-12-14 UI 复核，编号 P2-UI-01～08，避免与 P2-18～21 混淆）**：
  原 owner=frontend、状态 OPEN；只改用户可见字符串/格式/状态标签，不改业务逻辑。**P2-04/P2-06 已修（见上）**。
  **2026-12-14 收口：8/8 DONE**（已按代码核验，非虚标）。

| ID | 页面/位置（代码事实） | 问题 | owner | 状态 |
|---|---|---|---|---|
| P2-UI-01 | 保护单 `ProtectiveOrdersPanel.vue:280-281,802,869`、`ProtectiveOrderDetailModal.vue:88-97` | 列名/值「跟踪止损（旧数据）」「旧数据 · N tick」「旧数据 · 距离未知」把内部兼容态当列名上屏，空值与正常值同形，用户不知是否为异常 | frontend | **DONE**：列名/值改「已下线 · N tick / 已下线 · 距离未知」，历史值与正常值不同形，不再把「旧数据」当列名 |
| P2-UI-02 | `settlementDisplay.fmtTime`（结算记录「导入 HH:mm」）、`reconciliation.ts:158`（`MM-DD HH:mm:ss` 无年份）、策略列表 `fmtTime` | 时间格式不统一：部分缺秒、部分缺年份，违反 `product.md`「日期 `YYYY-MM-DD`、时间 `HH:mm:ss`」 | frontend | **DONE**：`settlementDisplay.fmtTime` 统一 `YYYY-MM-DD HH:mm:ss`；对账与策略列表 `fmtTime` 同步补年份/秒 |
| P2-UI-03 | `OpenOrdersTab.vue` 改价 `n-input-number`、OCO 改价输入 | 价格输入无千分位/无 `tick` 对齐提示，违反「金额千分位 + 价格按 tick 对齐」 | frontend | **DONE**：改价输入加千分位显示（`groupedInputText`/`parseGroupedInput`）+ tick 对齐提示；保护单改价按 `alignToTick` 对齐 |
| P2-UI-04 | `OrderConfirmModal.vue`（撤单/平仓确认） | 确认弹窗图标语义不一致（撤单/平仓同类破坏性操作图标不统一），易误读动作性质 | frontend | **DONE**：确认弹窗图标按 `destructive ? warning : info` 统一，破坏性操作同图标 |
| P2-UI-05 | `OpenOrdersTab.vue:468`「目标总数量」 | 仅有 `min=filled+1`，无范围提示（上限/剩余量/不得≤已成交），用户无法预判可改范围 | frontend | **DONE**：改量弹窗补范围提示「须大于已成交 N 手（原单剩余 M 手）」+ 改单语义说明 |
| P2-UI-06 | `shared/composables/usePagedList.ts` + 各 Tab `n-pagination` | 分页显示英文「20 / page」（Naive 默认 slot 未中文化），违反中文优先 | frontend | **DONE**：`usePagedList` 增中文每页条数选项，各 Tab 分页不再显示英文「N / page」 |
| P2-UI-07 | `time_display.ts` `brokerOrderTime` → 挂单「柜台时间」列 | 全缺时显示「未知」，与「本地接收时间」并列时无原因说明，用户不知是未回报还是字段缺失；「未知」本身不违反规范（禁 0/`--` 冒充），待 ui 判定是否需补 hover/说明；若判已合规则回 product 关条 | frontend | **DONE**：保留「未知」（合规），并在挂单列加 hover「柜台未回报报单时间时为『未知』，请以本地接收时间为准」，ui 判为合规收口 |
| P2-UI-08 | `OrderPanel.vue:631`「市价（出口按对手价转换）」；同文件 `:313`「市价（对手价追单）」 | 同一含义两种写法；「出口」是实现词，按 `product.md` 总原则「技术细节降级（不上主界面）」收口，主界面统一为「市价（按对手价追单）」（短提示不加句号） | frontend | **DONE**：主界面与副标题统一「市价（按对手价追单）」，删除「出口」实现词 |

- **剩余 P2 观察（2026-12-14 UI 完整 PASS 后；不阻塞签收、不混入已 DONE）**：
  owner/触发如下；`ACCEPTED`/`DEFERRED` 项不主动改，新发现项待触发再排期/取证。
  **2026-12-14 回写：P2-OBS-06 → DONE（代码已修）；P2-OBS-08/09 → ACCEPTED（可选证据，不阻塞）；
  P2-OBS-01/02/07 保持 ACCEPTED。**

| ID | 观察项 | owner | 状态 | 触发条件 / 下一步 |
|---|---|---|---|---|
| P2-OBS-01 | 760 宽度挂单 Tab 操作列超宽，需表格内横向滚动 | frontend/ui | ACCEPTED | 760 下操作列需横滚属已知可接受；若用户反馈操作列易误触/不可见 → ui 判冻结操作列或精简列后 frontend 修 |
| P2-OBS-02 | 扫描弹窗内部滚动/结果区高度不自适应 | frontend/ui | ACCEPTED | 现结果区高度可接受；若用户需频繁滚动或出现双滚动条 → ui 给高度规范、frontend 修 |
| P2-OBS-03 | 回测换月信息贴边（无内边距） | frontend/ui | **DONE（2026-12-14）** | 6 字文本态右缘距卡片右缘 **13px**（≥8）、0 越界、6 卡等高 **82px**（`backtest_roll_metric_1440_{dark,light}.png`） |
| P2-OBS-04 | 回测交易明细末列被截断 | frontend/ui | **DONE（2026-12-14）** | 明细 `min-width:820`：1440 九列可见、末列「盈亏」距容器右缘 **4.02px**、容器 `scrollWidth-clientWidth=0`（`backtest_trades_1440_light.png`） |
| P2-OBS-05 | Naive 全局日期面板/分页 locale 若仍存在英文 | frontend/ui | **DONE（2026-12-14）** | `NConfigProvider` 已配 `zhCN`/`dateZhCN`；面板「2026年 12月 / 一…日 / 清除 / 确认」、分页「20 条/页」无英文，日期值与请求不变（`settlement_records_760_dark_datepanel.png` + spec 文本断言） |
| P2-OBS-06 | 工作台「最后结算 2026-01-14」与结算记录「2026-01-15」差一天 | product/backend | **DONE（2026-12-14）** | `account_summary._settlement_date_cst` 改用 `to_cst(...).date().isoformat()` 输出 CST 自然日：aware UTC 16:00 → CST 次日，naive 按本地日期；单测 21+18 passed；不改 UI |
| P2-OBS-07 | S13 末列距容器右缘仅 4.02px，属留白债 | frontend/ui | **ACCEPTED** | 末列完整可见、无截断/无横滚；若 ui 判定视觉拥挤或 1100 下出现截断 → frontend 调列宽/内边距并补截图 |
| P2-OBS-08 | S3 760 结算资金表头贴容器右缘（数值完整） | test/ui | **ACCEPTED（2026-12-14）** | 当前数值完整、无溢出、无页面横滚；可选近景截图/表头右缘断言，不阻塞 PASS，不判缺陷 |
| P2-OBS-09 | S3b 日期面板 popper 未入近景截图，locale 由断言文本支持 | test/ui | **ACCEPTED（2026-12-14）** | locale 已有 `zhCN` 配置 + 文本断言覆盖；可选 viewport 级日期面板截图，不阻塞 PASS |

### 门禁（2026-12-14：已落地并通过）

- `scripts/quality/ui_copy.py check --scope frontend` **已落地**：扫描 `.vue` `<template>` 文本/静态属性与
  `.ts`/`.vue` `<script>` 中文串中的 P0 禁用词、需求编号与裸 `PLAN/IR/CODE` 等；排除
  `frontend/tests`、`*.spec.ts`、`node_modules`、生成文件；命中 exit 1，未知 scope/路径错误 exit 2。
- **结果（2026-12-14）＝ 0 命中**；已接入 `bash scripts/quality/ratchet.sh frontend` 并通过。
  命令：`python3 scripts/quality/ui_copy.py check --scope frontend`。
- 自测 `scripts/quality/tests/test_ui_copy.py` **8 passed**。
- 质量门禁（2026-12-14 UI PASS 收口）：全量 Vitest **114 files / 1180 tests passed**（`vitest.log`）；
  `vue-tsc`/lint/`ui_copy`/`ratchet frontend` **全 0**（`vue-tsc.log`/`lint.log`/`ui-copy.log`/`ratchet-frontend.log`）；
  受影响 E2E **53 passed / 0 failed / 0 skipped，exit 0**（`e2e-affected.log`）；截图 spec **13 passed**（`e2e-ui-pass-closure-final.log`）。
- 文案批次验收必须含 `bash scripts/test/ui_audit.sh <任务名>` 截图，ui 逐张判定（见下「截图证据」；
  最终签收任务名 `ui-pass-closure`）。

> **ui 页面矩阵 / 截图要求**：P0 批必须覆盖 ui 复核报告列出的页面与状态（主标题/主状态/主错误/
> 空态/阻断态），本表暂不复制页面矩阵；页面级矩阵与截图矩阵由 ui 维护并落到
> `docs/agents/ui.md`「文案规范落地」，未写入前标「待 ui 补」。

### 截图证据（2026-12-14 UI 完整 PASS 收口）

- **主签收证据：`backend/data/acceptance/20261214/ui-pass-closure/`**（gitignored）：
  `README.md` + **16 张 PNG** + `layout-assertions.json` + 门禁日志（`vitest.log`/`vue-tsc.log`/`lint.log`/
  `ui-copy.log`/`ratchet-frontend.log`/`e2e-affected.log`/`e2e-ui-pass-closure*.log`）。
  方式：隔离 E2E 栈真实 Chromium，覆盖 S1～S13（760/900/1100/1440 × 亮/暗）；13 用例 PASS，16 PNG
  （含 `order_cancel_submitting_760.png` 提交中现场与换月指标暗/亮两张）。
- **覆盖矩阵（原未覆盖项已补齐，旧缺口表述作废）**：
  - 760 亮色（S1 工作台、S4 回测详情）、760 暗色（S2 保护单、S3 结算记录+日期面板、S6/S7/S8 改价/撤单弹窗）；
  - 结算详情折叠展开（S5，`settlement_detail_collapse_1440_dark.png`）；
  - 弹窗提交/错误态（S6 提交中、S7 409 错误、S8 撤单提交中→成功）；
  - 1100 断点（S9 工作台、S11 行情详情）、900 断点（S10 回测列表→详情）；
  - 换月 6 字文本态（S12 暗/亮）、回测交易明细九列（S13 1440 亮）。
  - **首启引导**：该功能不存在，已移出缺口清单，不再要求截图。
- **action 截图（历史，2026-12-14 09:35，1440，真实 Chromium + API route mock）**：
  `open_orders_1440`、`order_amend_1440`、`order_cancel_confirm_1440`、`protective_list_1440`、
  `protective_create_1440`、`protective_oco_1440`、`close_confirm_1440`；仅验证弹窗/动作展示，
  **未提交任何真实委托/撤单/保护单写请求**（route mock）。
- **开盘实测（历史）**：`backend/data/acceptance/20261214/open-market/`（`README.md` + 6 张 PNG）——
  2026-12-14 09:20 真实 Chrome 1440，中信期货仿真 1690 DAY_ONLY；`trade_gateway` 08:55 建连并对账通过；
  `/market`、`/market/rb`、`/dashboard`、`/rolls`、`/backtest` 正常、无 Console error。
- **P0 文案截图（历史）**：`backend/data/acceptance/20261214/copy-audit-final/`（`README.md` + 50 张 PNG）。
- 结论：**整体 UI = 完整 PASS（2026-12-14 最终签收），无 P0/P1**；残余仅 P2 观察（批次 3 表），不阻塞。
- **保留登记（不判失败）**：
  - `BLOCKED(seed)`：S5「多板块」——seed 结算单 `snapshot_only` 仅 `funds` 一个板块，无法覆盖多板块展开；
    已覆盖「对账差异 + funds 板块」。
  - `EXEMPT`：S3 日期面板「今天」——Naive `daterange` 按设计不渲染 `now` 动作，不判缺陷。
  - `EXEMPT`：真实 CTP 写链路——交易类截图仅 route mock，未发起真实委托/撤单/保护单写请求。
  - `ACCEPTED`：S2 760 保护单表格容器横滚（900/512），页面不横滚，符合 `ui.md` V-L11。
- **设计事实（不判 UI 回归）**：SIM 下 `quote quality=display_only` 时开仓入口仍允许，属现有
  `liveOpenBlockedReason` 设计（仅 LIVE 阻断）；如需更严安全策略，另立产品决策。

### 下一批（UI 完整 PASS；无文案阻塞；只列 P2-19 DEFERRED、真实 CTP / 多板块 seed 等观察）

1. **无文案阻塞**：P0/P1/P2 文案条目全部 DONE，UI 已完整签收，不再派发文案批次；
   P2-OBS-06 日期口径已确认并修复（`account_summary._settlement_date_cst` CST 自然日），
   P2-OBS-08/09 转 `ACCEPTED`（可选证据，不阻塞 PASS）。
2. **frontend/ui（P2 观察，按触发条件）**：P2-OBS-01/02/07/08/09 均为 `ACCEPTED`，不主动改；触发条件成立时
   由 ui 先判、frontend 再改，改后跑 `npx vue-tsc -b`、`bash scripts/quality/ratchet.sh frontend`、
   受影响 Vitest 并补截图。**不得把 P2 观察混入已 DONE 条目。**
3. **登记在案（无动作）**：P2-19 账号切换核对（DEFERRED，触发=用户反馈 SIM/LIVE 误切或实盘多账号启用后
   product 提 UX 需求单）；P2-21 业务 ID（CLOSED，留在详情页上屏）；P2-20（CLOSED，实测无遮挡）。
4. **保留观察（不判失败）**：S5 多板块 `BLOCKED(seed)`（seed 结算单 `snapshot_only` 仅 `funds` 一个板块；
   触发=出现带 positions 的多板块 seed 结算单再补展开截图）；S3 日期面板「今天」`EXEMPT`
   （Naive `daterange` 按设计不渲染 `now` 动作）；真实 CTP 写链路 `EXEMPT`
   （交易类截图仅 route mock，未发起真实委托/撤单/保护单写请求）。
5. **门禁复核**：无代码改动复用本轮已通过证据（Vitest 114 files / 1180 tests、`vue-tsc`/lint/`ui_copy`/
   `ratchet frontend`、受影响 E2E 53 passed、截图 13 passed）；仅当 P2 观察有代码改动时重跑。

## 3. UX 摩擦日志（走查/日常使用中的体验问题；提炼后进 ui.md「UX 设计规范」）

> 记录格式：现象用用户原话级描述（不需要术语），"翻译"列由 agent 补（违反的体验原则 + 正确范式）。
> 同类摩擦重复出现 → 提炼为 UX 规范条款（见 `docs/agents/ui.md` / `workflow.md` 的规范提炼流程）。
> **2026-11-22 UI-IU 离线补证**：`frontend/tests/e2e/ui_acceptance_offline.spec.ts`（隔离 lane 真实浏览器 + 真实后端、无业务接口 mock）首轮 **5 passed** + U-09 修复后定向 **1 passed**；证据 `backend/data/acceptance/20261122/ui-iu/`（`README.md`/`run.log`/截图）。**U-09/U-12/U-13/U-14 已在矩阵升 VD**；**U-01/U-07/U-15 仍 IU**（真实环境项 / 待 product 复核）。
> **2026-11-22 UI-IU 二次补证**：`20261122/ui-iu2/` 真实浏览器 + 真实后端 **5 passed**（仅交易类（下单/平仓）与 start 请求截获防真实成交）；**P2-02、F-23、F-24 升 VD**，P2-17/P2-18 关闭。
> **2026-11-22 U-15 布局 + 剩余 F 类补证**：`20261122/u15-layout/`（540/760 × 有数据 K 线/分时/空态，6 张截图）**6 passed → U-15 升 VD，P-08 540px 留白无复现路径 → `SUPERSEDED`**（≤760 侧栏固定属 F-46/F-51 DEFERRED）；`20261122/f-iu/`（pytest 157/38/34、Vitest 127/12、真实浏览器 F-70/F-97）**F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-97/F-102/F-107/F-109/F-113 升 VD，F-77 → SUPERSEDED**（被 R-17.5 取代）。

| ID | 现象（用户原话级） | 翻译（违反的体验原则 / 正确范式） | 状态 |
|---|---|---|---|
| U-01 | 总览持仓隔十几秒出现刷新图标然后刷新，例行刷新抢注意力、观感跳动 | 例行数据轮询应**静默更新**：不引起布局位移、不抢焦点，新鲜度用"最后更新时间"表达；持仓页的「来源标签 + 对账时间」已是正确范式，总览页未沿用 | DONE：轮询静默 + 最后更新时间；Vitest 通过 |
| U-02 | “不同分辨率下这个布局好像不一样，而且我不明白为什么市场具体品种K线图那里那个侧边栏为什么有一段空间空了出来，K线图也是，就是这个UI布局很奇怪…至少不能让界面有一些奇怪的空白空间未占满吧” | **布局一致性与空间利用**：页面应使用统一栅格，内容区占满可用空间，留白必须有布局语义（分组/间距），不得出现未解释的空洞；sticky 侧栏在长页面需保证背景/边界连续。已确认实际浏览器无明显空白，fullPage 截图会放大 sticky 侧栏伪影；`SymbolView` 在 `<=1100px` 单列、1280 三栏属现状。1024 不是重点分辨率。 **2026-11-13 仅文档收口**：当前布局事实（外壳/间距/各页断点/内容区占满）已写入 `docs/agents/ui.md`；全局统一栅格/断点规范已由 U-15 落地（`2a15cb7`），本项诉求由 U-15 覆盖。 | DONE(由 U-15 覆盖；规范已落 `ui.md`「全局布局规范（U-15）」) |
| U-03 | “实时动态的显示我觉得有没有可能去设计一个详情呢，因为这是成交记录，我还是希望看到这个品种成交时我是在哪里开仓哪里平仓，具体是在什么时间开平仓的” | **成交可追溯性**：每笔成交需可下钻详情（品种、方向、开平、成交时间、价格、手数、订单号、手续费/盈亏），详情以弹窗承载；当前“实时动态”只取最近 6 条成交摘要，无详情入口。用户进一步确认：当前打开哪个品种的 K 线图，就在该图上标注这个品种的成交买卖点（按成交时间定位对应周期的 K 线，按成交价定位价格轴位置；悬浮显示摘要，点击标记打开同一成交详情）；按品种聚合的开平配对视图作为后续增强（改动较大，后续讨论）。后端现有 `/trades`、`/orders` 列表，无单笔详情接口。 | SUPERSEDED(并入 R-06/R-15；B 批已提交 `7210f1d`) |
| U-04 | “界面所有的e2e_数字的显示也有点奇怪…应该按照用户名去显示的”；确认“交易账号也是如此，因为交易账号有设置名称的，只显示名称就可以” | **身份展示规范**：界面禁止展示用户 ID；用户账号直接显示 `username`（不显示 `#ID`）；交易账号只显示 `trade_accounts.name`，不显示资金账号、前置地址、broker_id/user_id。当前 `web_users` 已有 `id`（主键）与 `username`（唯一），不是表结构缺失；问题是 `/me` 未返回 `id`、前端 `TradeAccountView` 未声明 `owner_id`，无法判断“我的账号”。 | DONE(W12-A S-11 PASS；证据见 git 历史，原 12 场景矩阵 §9) |
| U-05 | “没有页面的地方我觉得可以加个页面不存在之类的标识让用户知道” | **错误路由**：路由表无 catch-all；已登录访问未知路径时外壳保留、内容区空白、标题回退默认值。正确范式：渲染明确的 404 页面（“页面不存在”+当前路径提示），并提供返回总览/上一页入口。 | DONE(W12-A S-12 PASS) |
| U-06 | “页面上的error toast应该要显示完一段时间后就消失，不然一直存在界面然后用户又做其它操作它还存在就很奇怪”；补充场景：平仓数量与当前持仓不一致时的错误提示不会自动消失 | **反馈生命周期**：提交类操作失败提示应自动消失（建议 5–8s）；阻断性错误（未激活账号、对账失败、数据不可用）可保留为可关闭的持久提示；开始新操作前清理旧错误，避免旧错误与新操作状态并存。当前实现不统一：总览行内平仓用 `message.error`（默认短时），详情页 `OrderPanel.vue:184` 的 `errorMsg` 是持久 `n-alert`，后者即用户看到的“不消失”场景；登录失败同样是持久 `n-alert`（实测 3 秒后仍可见）且显示 API 原文 `API /login -> 401: {...}`。 | DONE(W12-A S-12 PASS) |
| U-07 | “有些按了就loading的东西如果可以加取消就尽量加取消，然后轮询这种机制也不要让界面有loading的图标，尽量保持静默刷新” | **可取消与静默刷新**：轮询不得显示 spinner/刷新图标、不得引发布局位移（与 U-01 同类）；长耗时操作需提供取消或超时。已核对的现状与目标：① `/accounts` 连接测试 `POST /api/accounts/{id}/test` 无取消/超时；② `/backtest` 参数扫描 `POST /api/backtest/scan` 为同步请求、无取消/进度；③ `/strategies` 运行日志 `GET .../logs` 无取消/超时；④ 回测运行任务已有“取消”（`POST /api/backtest/runs/{id}/cancel`），但无二次确认；⑤ 请求层已统一 `apiFetch`，默认超时/AbortSignal（P2-03 DONE；页面取消按钮仍属 U-07）；⑥ 下单/平仓提交属交易语义，不提供“取消请求”，提交后只能走撤单。 | DONE：P2-03 请求层超时 + 账号测试/回测 scan/策略日志页面取消已接 |
| U-08 | 结算对账通过（差异 0）仍显示红色 | 状态色语义应区分“涨跌”与“业务状态”；对账通过/差异应使用中性或语义色，不沿用红涨绿跌 | DONE(C1 已提交 `7210f1d`；S-10 复验) |
| U-09 | 保护单/结算数值小数位过多（如触发价 `1.00000000`、数量 `1.0000`） | 数值展示应按字段/品种统一精度，避免 Decimal 原样透出 | DONE（`7210f1d`；S-05/S-06 复验）；**2026-11-22 真实 E2E 补证/修复**：首轮 `test.fail` 取证暴露保护单 API 仍返回 `1.00000000`/`1.0000` 且页面直接插值；修复 `frontend/src/lib/protective.ts`（`fmtPrice`/`fmtQuantity`）+ `ProtectiveOrdersView.vue` 后定向 E2E **1 passed**（`frontend/tests/e2e/ui_acceptance_offline.spec.ts`；证据 `backend/data/acceptance/20261122/ui-iu/`）。**修复仍在工作区未提交** |
| U-10 | 市场搜索空态大面积留白，顶部“共 86 个品种”不随搜索变化 | 空态布局应占满内容区或给出引导；结果计数应随筛选联动 | DONE：D 批后 UX 收口；空态/计数测试通过 |
| U-11 | 用户管理“删除”按钮暗色下对比偏低；顶栏与卡片双标题“用户管理”冗余 | 操作按钮对比度需达可辨识标准；页面标题层级应去重 | DONE：已在 `6d66773` 修复；回归断言通过 |
| U-12 | C2 策略页：实例 STOPPED 时 toast/状态说明为英文 | 状态/提示文案应统一中文、面向用户；与 S-12 错误反馈规范一致 | DONE：中文状态/提示回归断言通过；**2026-11-22 真实浏览器 + 真实后端 E2E**：列表状态「已停止」无 `STOPPED` 枚举（`20261122/ui-iu/U12-U14-list-labels.png`） |
| U-13 | C2 策略页：创建策略成功 toast 仍显示 `STOPPED` 英文状态 | 成功提示用中文语义，不直接暴露内部状态枚举 | DONE：中文状态/提示回归断言通过；**2026-11-22 真实 E2E** 同 U-12（`ui_acceptance_offline.spec.ts` 5 passed） |
| U-14 | C2 策略页：策略类型 `USER` 显示为英文 | 类型标签中文化（用户策略/系统策略），不暴露枚举 | DONE：中文状态/提示回归断言通过；**2026-11-22 真实 E2E**：列表类型「用户策略」无 `USER` 枚举（同上截图） |
| U-15 | 不同页面布局/断点/留白不统一 | 需要全局布局规范：栅格、间距、断点、内容区占满、窄屏策略 | （规范实施已 DONE：`2a15cb7`；`ecd9e0b` 补 E2E；规范与例外**唯一维护在** `docs/agents/ui.md`「全局布局规范（U-15）」）**矩阵需求状态 `VERIFIED_DONE`（2026-11-22）**：`frontend/tests/e2e/symbol_layout_breakpoints.spec.ts` 540/760 × 有数据 K 线/分时/空态 **6 passed**，证据 `20261122/u15-layout/`；P-08「540px 留白」无复现路径 → `SUPERSEDED`；≤760 侧栏固定属 F-46/F-51 DEFERRED、不属 U-15 |
| U-16 | 结算详情里“资金”和“资金状况”两个标题语义重复，看不出区别 | 同类信息应合并，或明确区分口径（例如“对账资金摘要”vs“结算单资金板块”）；标题必须能说明数据来源/用途，不能让用户猜 | DONE（2026-11-26：UI 评审确认 `diff_summary.cash` 是 `funds` 子集；funds parsed 时隐藏摘要，legacy/无 funds 才回退显示；新增「结算单板块」分组标题，避免跨 collapse 补线；余额统一「期末结存」；Vitest 23 + 定向 E2E 2 passed） |

## 4. 验收发现的需求变更（待 product 转写；验收期不改代码）

> 来源：用户对功能/交互的整体反馈；这些不是“缺陷判定”，而是“产品应该怎么做”的变更需求。
> 验收结束后由 product 转写为任务说明与验收标准，ui/architect 出方案，不在走查中直接改代码。
> **状态口径**：本表“已确认”表示需求已冻结（不是实现完成）；**需求状态以 `requirements/current.md`（`v2 FROZEN 2026-11-14`）为准**；
> §4.1 批次表只记录实现/提交证据，不定义需求完成状态（见该节顶部说明）。

| ID | 来源 | 现状 | 期望 | 状态 |
|---|---|---|---|---|
| R-01 | 策略库 | 策略代码是 `textarea` 粘贴 | 代码编辑器（语法高亮、缩进、基本错误提示）；策略先做单文件；历史版本可查看/切换/回滚 | **已实现（批次 2，2026-12-03，PASS(SIM)）**：详情源码/历史预览统一 CodeMirror 6（`.cm-editor`、高亮/行号/缩进、运行中只读），旧 textarea 删除；matrix R-01=`VERIFIED_DONE`。证据：`vue-tsc` 0、Vitest 102 files/1056 tests、E2E 7 passed、7 张截图复审 0 P0/P1（`batch2-strategy-editor`） |
| R-02 | 回测 | 品种用逗号分隔文本输入；扫描同样 | 下拉/多选面板，按**门槛三组（10 万 / 50 万 / 散户可做）**分组；**默认选择 = 散户组「高 + 中」**（Top20 高、21-40 中），10/50 组不参与默认排名；`UNKNOWN` 不默认；**所有品种都可手动选**；不要手输逗号列表；前端不显示 `NO_GATE`；**不猜散户 final list**（需求与验收见 matrix R-20/R-21） | 已实现（B6.5，`a69e281`）：新建回测与扫描均为分组多选（扫描 86 全选/清空/单选真实验证），matrix R-02=`VERIFIED_DONE`；三组门槛/默认选择语义已由 B7.1 关闭（matrix R-20/R-21/R-11.10=`VERIFIED_DONE`） |
| R-03 | 回测/结算/其他 | 回测参数用 JSON textarea；结算单用粘贴 CSV/CTP 文本 | 参数改表单字段；结算单改文件上传/选择；其他页面同类输入一并改，不要求用户手写 JSON/CSV | **已实现（批次 2，2026-12-03，PASS(SIM)）**：回测参数/扫描参数与网格/结算文件上传此前已表单化，本批补**策略详情参数四类结构化**（数字/布尔/枚举/文本）、label 不显示 key、非法值内联错误、payload 结构化生成，旧 `schemaText` 裸 JSON 主路径删除；matrix R-03=`VERIFIED_DONE` |
| R-04 | 回测 | 新建回测弹窗宽度偏大 | 固定/适中宽度，视觉上不要接近整页宽度 | CONFIRMED(实现状态见 §4.1) |
| R-05 | 保护单 | 移动止损是固定百分比/ATR 距离的跟踪止损 | 用户预期：价格上涨形成新中枢/支撑后，可把止损移动到附近新的支撑位（手动/条件移动），不是单纯固定距离跟踪；需重新定义交互 | **SUPERSEDED**：由 R-08「更新止损价」取代（2026-11-06）；不再作为待办 |
| R-06 | 总览/行情详情 | 实时动态只有成交摘要；K 线只有持仓成本线 | 每笔成交可点开详情弹窗（品种/方向/开平/时间/价格/手数/订单号/手续费或盈亏，缺失显示未知）；K 线显示成交买卖标记，点击标记打开同一详情；开平配对视图后续讨论 | CONFIRMED(实现状态见 §4.1) |
| R-07 | 行情详情下单面板 | 数量旁有 −/+ 与 5/10 快捷按钮，5/10 语义不明确，只有加没有减 | 成对提供 −10/−5/+5/+10；数量必须整数；保留直接输入 | CONFIRMED(实现状态见 §4.1) |
| R-08 | 保护单/策略 | 当前移动止损是固定 tick/百分比跟踪 | 保护单不再设移动止损，改为用户根据当前行情手动更新止损价；策略同理，由策略代码按情况更新止损；所有界面的移动止损入口/参数需移除或改造 | CONFIRMED(实现状态见 §4.1) |
| R-09 | 策略库 | 列表与代码详情同页；代码是 textarea；无编译/运行检查；版本无切换/回滚；有“运行实例”独立概念 | 一个策略条目对应一个运行配置，支持多品种、多周期；列表只显示策略与启动/停止按钮；点击进详情页；代码编辑器、编译/运行检查（**含尽量完整的沙箱 dry-run：bwrap 启动/样例 bar/fake broker/无网络/超时，失败 fail-closed，PASS(SIM)**）；历史版本在代码左侧可查看/切换；列表条目直接启动/停止，简化“运行实例”概念 | **已实现（批次 2，2026-12-03，PASS(SIM)）**：列表/详情分离 + CodeMirror + 参数表单（R-01/R-03）；分层沙箱 dry-run（最小启动层 + 多品种/多周期短样例 + fake broker + 零副作用 + fail-closed），`strategy_validation` 独立进程、无 DB/CTP、不读 `.env`、API 不加 cap；真实部署栈 dry-run 200 PASS、`r0f` 3994 passed；matrix R-09=`VERIFIED_DONE`。**不要求真实 T3** |
| R-10 | 策略风控 | 未看到策略级保证金占比上限 | 策略可设置单品种保证金占比上限、总持仓保证金占比上限，并纳入风控 | 已确认（2026-11-06）；**2026-11-09 用户确认纳入本轮 C2** |
| R-11 | 回测 | 任务列表与详情同页；交易明细混在报告页；买卖点颜色不符合约定 | 任务列表→点击详情；交易明细拆两页（交易列表 + 品种 K 线/副图买卖点）；买点红、卖点绿、平仓灰、文字白；平多/平空需区分（图标或标签）；K 线下方黄线/单根 K 线含义查清 | CONFIRMED(实现状态见 §4.1) |
| R-12 | 保护单 | 表单显示交易账号名；字段同排；合约手输；止损/止盈线不在 K 线；OCO 只能开仓时自动生成 | 不显示交易账号名；每行一个字段；合约用下拉（品种映射合约）；止损/止盈线在品种详情页 K 线上显示并支持拖动；买多止损不得超过持仓线−1 tick（买空反之）；拖动后二次确认；价格整数/按品种精度，数量整数；**OCO 可成组，允许更新止损价和止盈价**；**不做移动止损**（见 R-08，R-05 已作废） | CONFIRMED(实现状态见 §4.1)；**2026-12-01 口径收口：OCO 成组改价走表单 `PATCH /api/protective-orders/oco/{group}`；K 线拖线只改被拖单腿、不新增成组拖线（原 P-05 关闭）；R-12 需求状态仍 `PARTIAL`，待页面级 OCO 成组改价 E2E 后升 VD，见 `current.md §8.1`** |
| R-13 | 用户/交易账号 | 用户列表显示 #ID；配额弹窗标题下显示用户名；账号列表显示资金账号/前置；出现两个“使用中” | 删除用户 #ID、保留创建日期；用户直接显示 `username`（不新增 display_name，后续需要再加）；配额弹窗不显示用户名；账号列表只显示名称；每个登录用户只有一个当前激活交易账号（用户选择的那一个），admin 不混显其他 owner 的 active；`/me` 返回 `id`、`TradeAccountView` 补 `owner_id`、前端按 owner 判断“我的账号”；两个“使用中”是显示层问题 | CONFIRMED(实现状态见 §4.1) |
| R-14 | 全局 | 404 为空内容区；密码错误提示显示 API 原文且持久 | 404 页图标居中 + “页面不存在” + “返回总览”；错误提示友好、可读、自动消失（阻断性可关闭） | CONFIRMED(实现状态见 §4.1) |
| R-15 | 总览/成交 | 动态只有 FILLED 成交摘要，状态英文；无详情；挂单/撤单混入问题 | 动态只显示成交记录（开仓/平仓），不混入挂单/撤单；状态中文化；每笔成交可点开详情；当前挂单在持仓区域单独显示（R-19） | CONFIRMED(实现状态见 §4.1) |
| R-16 | 行情 | 五档当前价/涨幅未对齐；最高/最低显示 `--`；品种价格与涨幅无空格；夜盘分时左侧缺失 | 五档价格/涨幅对齐；查清最高/最低为空与分时左侧缺失原因；价格与涨幅之间留空格 | CONFIRMED(实现状态见 §4.1) |
| R-17 | 结算 | 右侧卡片用途不明；结算只有粘贴文本 | 右侧改为交易账号权益曲线（按日）+ 核心指标卡片：累计收益、年化收益、最大回撤、回撤持续期、夏普、Sortino、Calmar、盈亏比、胜率、期望值、交易次数、最大连续亏损；每个指标卡片鼠标悬浮显示指标说明与计算公式；**指标由后端计算**（可用 `empyrical-reloaded` 依赖，不引入 `quantstats` 到主服务）；默认从第一笔成交开始，可选日期范围；结算记录详情待定；手动文件导入必做，每日自动生成并导入可做则做，否则标探索；导入改文件选择 | CONFIRMED(实现状态见 §4.1) |
| R-18 | 回测交易明细 | K 线下方有黄线和单根 K 线，含义不明 | 查清并修正交易明细 K 线展示；明细页按 R-11 拆分 | CONFIRMED(实现状态见 §4.1) |
| R-19 | 总览/持仓 | 当前持仓区没有当前挂单列表，无法就地撤单/改价/改量 | 持仓区域增加“当前挂单”列表，显示合约/方向/开平/价格/数量/状态，支持撤单、修改挂单价格与开仓数量（CTP 通常撤单+重下，需二次确认与失败提示）；成交动态不混入挂单/撤单 | CONFIRMED(实现状态见 §4.1) |
| R-20 | 回测/行情 | 现有六档 `liquidity_tier` 分组，无「散户可做」组；前端会暴露 `TIER_*`/`NO_GATE` 等内部 key | 品种选择器固定三组：10 万门槛 / 50 万门槛 / 散户可做；`NO_GATE` 仅内部使用、前端不显示；数据缺失归 `UNKNOWN`；真实接口统计三组+UNKNOWN 计数（不预设数字） | 已实现（B7.1 `6411535`）：硬编码适当性映射 + 三组树 + `NO_GATE` 隐藏；真实 86 = 9/18/59；matrix R-20/R-11.10=`VERIFIED_DONE` |
| R-21 | 回测/行情 | 默认只按 HIGH+MEDIUM 勾选，无评分排名 | **仅散户组内**按评分排名：Top20 高、21-40 中、其余低；10/50 组不参与；默认 = 散户组高+中；`UNKNOWN` 不默认；不猜 final list/权重 | 已实现（B7.1 `6411535`）：20 日日均成交额组内排名；真实 HIGH20/MEDIUM20/LOW14/UNKNOWN5，默认 40；matrix R-21=`VERIFIED_DONE`；stale 真实数据分支未验（非阻塞） |
| R-22 | 策略库 | 策略库只有用户策略/DB 行，默认策略只在回测弹窗以内置项出现 | 用户**创建时** seed 普通策略副本（owner=本人），可编辑/删除/回测/运行；**删后不重建**；不暴露只读内置入口 | 已实现（B7.2 `02f9bf9`）：模板注册表 + 创建 seed 普通副本 + 删除不重建；迁移 `b7d2e3f4a5b6` 已执行主库；matrix R-22=`VERIFIED_DONE` |
| R-23 | 策略/回测 | 回测/实例只有一组信号周期 + 单执行周期，无法表达每周期独立参数与持仓归属；无 PLAN/IR、无执行窗口、无状态事件 | **STRATEGY_PLAN + Strategy IR v1 / CODE**：多规则多周期（同时 15m→3m、1h→15m）；每周期独立指标/ATR；只用闭合 bar/as-of；持仓归属开仓规则、平到 0 释放；默认不反手/不叠加/不接管外部；`next_open` 单根窗口、无 TTL；无旧运行时兼容层 | **B8 已实现，B8-F 收口**：matrix R-23.1/23.5/23.6/23.7/23.8=`VERIFIED_DONE`，R-23.2/23.3/23.4=`PARTIAL`（R-23.3 仅 LIVE 子段 BLOCKED）；证据 `20261118/b8f`、`c5-day-final`、注入/bwrap 用例与 `TestRealBwrapZeroTradeOrderBus` 4 passed；父项仍 `PARTIAL`（LIVE 真实账号未接入/能力门禁已于 2026-11-24 启用，及剩余证据）；详见 §1.2 |
| R-24 | 策略库 | 新建策略是「代码 + schema/参数 JSON」；无常用策略表单、无 CodeMirror6 | 新建二选一：常用策略（只表单）/ 自定义策略（CodeMirror6 + `PARAM_SCHEMA`）；表单显示 label 不显示 key；禁止 JSON | 已实现（B7.2 `02f9bf9`）：双入口 + CodeMirror6 + `PARAM_SCHEMA` + 无 JSON；matrix R-24=`VERIFIED_DONE` |
| R-25 | 账号 | 账号认证码/AuthCode 一律必填，NSight 等非看穿式柜台无法创建空认证账号 | 新增 `auth_required`（默认 true）；false 时 AppID/AuthCode 可空、空值不加密不回显、CTP 仍发空认证；不按 BrokerID 猜测；编辑省略不改、false→true 缺值 422 | 后端 `fa9d25f` + 前端 `e1108e2`；**真实浏览器 E2E 2 passed + Vitest → matrix R-25=`VERIFIED_DONE`；P-30 关闭**（E2E 用例 `frontend/tests/e2e/accounts.spec.ts` 仍在工作区未提交） |
| F-10-P1 | 保护单 / 人工平仓 | 人工平仓任务 F-10 完成后**不自动撤销**同账号/同合约/同方向的 ARMED 保护单；当前文档明确「F-10 不自动撤单」 | 人工平仓到 0 后自动撤销同账号/同合约/同方向 ARMED 保护单（含同 `oco_group` 兄弟单），并写审计。主流软件对「持仓关联止损」多在持仓归零时删除，独立条件单/画线单不自动撤；**策略维护的保护单是否一并撤销的边界待定**。 | **DONE(PASS-SIM，T0/T1a/T2-E2E 通过；T3 真实 CTP 待交易时段排期)**；批次 **F-10-P1-A**：任务 `COMPLETED` 且实时柜台持仓≤0 时，同一事务把同 `account_id + contract + position_direction`、`status='ARMED'`、`roll_plan_id IS NULL` 的保护单置 `CANCELLED` 并逐行写 `protective.auto_cancel` 审计（`reason=MANUAL_CLOSE_FLAT`、`manual_close_task_id`），不写 `error`、**不撤交易所挂单**；scope 存在非终态 `RollPlan`（换月期）时整体跳过并留痕。决策 Q1 策略维护单单一并撤；Q2 未成交 OPEN 挂单本批只探测不处置（>0 写 P1 `MANUAL_CLOSE_PENDING_OPEN`）；Q3 同事务阻塞；Q4 换月排除；Q5 仅 F-10 完成触发；Q6 前端不动；Q7 0 条不写汇总审计。证据 `backend/data/acceptance/20261126/f10p1/`（W-P1-1～5 PASS、203 passed；W-P1-6 隔离栈真实后端+真实 DB 25 passed×2 遍，对照 hc2701 仍 ARMED；变异检查删 `status='ARMED'` / `roll_plan_id IS NULL` 分别 2 / 1 failed）。**S3/T3 未做：W-P1-7 BLOCKED(EXTERNAL：真实 CTP 需真实/标准仿真交易时段)**。NEXT-BATCH：claim 条件更新 / Q2 挂单处置 / 前端撤销原因 / 其它归零来源 / 孤儿 ARMED 清扫。不新增需求叶子、不改 F-10 `DONE` 主结论。**F-10-P1-C（2026-11-28）**：柜台持仓归零统一 sweep（人工 F-10-P1-A 完成路径复用同一 helper，`target_scopes` 在 SELECT 阶段按 `lower(trim(contract)) + direction` 收窄并只锁目标行，`reason=MANUAL_CLOSE_FLAT`、`write_audit=False` 由 `_finish` 同事务写审计，行为/审计契约不变）——成交后即时快照（`_refresh_position_snapshot`）与 60s 周期对账（`_reconcile_session`/`_reconcile_once`）成功拿到柜台快照后，调用 `protective_order_service.cancel_flat_armed_protectives`，对 scope=`account_id+contract+position_direction` 不在 active（累计持仓>0）的 `ARMED` 保护单置 `CANCELLED`；覆盖人工/策略/触发/外部终端全来源，实例停止但持仓仍在不撤；**retained 外部终端静默平仓不做周期轮询**——重新激活/重连走 resync→`_reconcile_session` sweep，或保护单触价时 `_protective_position` 确认 total<=0 直接把当前行 `ARMED→CANCELLED`（`protective.result`，reason=`NO_POSITION_BEFORE_TRIGGER`，不 claim/不执行/不写 error）、反方向/异合约/异账号不误撤、非终态 `RollPlan` 或行 `roll_plan_id` 仍属非终态计划才跳过（skipped），终态换月残留行按 flat scope 清理，只改 DB 不撤交易所单，逐行 `protective.auto_cancel` 审计（`reason=BROKER_FLAT_CONFIRMED`、`source=FILL_SNAPSHOT|RECONCILE_SNAPSHOT`、`snapshot_at`），0 行不写审计、重复 sweep 幂等，快照失败绝不按 flat 处理；`PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS=30` 新单宽限（`created_at` 过新或缺失不撤），防旧 flat 快照误撤新开仓保护单。状态 **PARTIAL(PASS-SIM：净室 T1 `test_protective_order_status_audit.py`+`test_trade_gateway.py`+`test_manual_close_runner.py` 213 passed（真实 PG）；T3 真实 CTP 仍 BLOCKED(EXTERNAL) 待交易时段)**。 |

## 4.1 R 需求实施批次（设计已通过 2026-11-07）

> **状态说明**：本表只记录批次归属与实现证据；**需求状态以 `requirements/current.md`（`v2 FROZEN 2026-11-14`）为准**，
> 表内历史 `DONE`/`PASS` 不作需求完成状态，避免与矩阵形成第二真相源。**R-11/R-17 需求子项状态不因旧 DONE 改判**：
> 见 matrix R-11.*（0 MISSING / 2 PARTIAL / 1 IU / 1 SUPERSEDED / 8 VD）与 R-17.*（0 MISSING / 6 VD，2026-11-15 B6 回写后 17.1/17.2/17.3 VD；**2026-11-22 UI-IU 真实 E2E 后 17.4/17.5/17.6 亦 VD，证据 `20261122/ui-iu/`**；B6.5 另升级 R-11.7/11.8）。
> 原则：设计已通过，按批次实现；批次 A/A1 已闭环，**W12-A 已提交 `6d66773`**；**W12-B/C1 最终已提交 `7210f1d`（R0 1489），真实链路已直测通过**；**W12-C2 功能/UI/test PASS 且已提交 `e0cf3d1`**；**W12-D 全量门禁 PASS（R0 1661、R1b 421、E2E 96 passed；`market_quotes` 114/160 复跑 PASS、F-72 22:08 复跑 PASS）**，本地遗留修复随 `021a050`/`83f3832` 提交。批次间可并行，批次内按优先级串行。
> **2026-11-15 B7.1/B7.2（`6411535`/`02f9bf9`）**：R-20/R-21（流动性三组 + 散户评级/默认）、R-22（默认副本）、R-24（双入口）已实现并 T3 验收；matrix 对应 `VERIFIED_DONE`；**R-23 多周期多规则仍 MISSING，留 B8**。
> **2026-11-15 B8/R-23 拆分**：R-23 由单条拆为 R-23.1～R-23.8（父项与子项均 `MISSING`），配置形态改为 `STRATEGY_PLAN + Strategy IR v1 / CODE`；**设计已冻结、实现未开始**，批次与阻塞见 §1.2；本表 R-23 行不再使用 `context→trigger` 作为实现口径。
> **2026-11-18 B8-F 收口**：B8-A～E 已实现并提交；B8-F-01/02/03 PASS、F-04 BLOCKED（LIVE 未启用）；**2026-11-18 夜盘/T3 回写后 matrix R-23.1/23.5/23.6/23.7/23.8 `VERIFIED_DONE`，R-23.2/23.3/23.4 `PARTIAL`（R-23.3 仅 LIVE 子段 BLOCKED，F-04 决策项仍 BLOCKED）**，父项 `PARTIAL`。
> 标记：🎨 = 需 ui 设计稿；🏛 = 需 architect 设计页；⚙ = 后端/前端局部修复，无需设计稿。
> 统一验收门禁：前端 `npx vue-tsc -b` + `bash scripts/test/run_e2e.sh`；后端对应 pytest；交易/行情类需真实或仿真证据，环境不可得记 BLOCKED。
> **本表只保留未完成项**；已 DONE 条目（F-01/F-78/F-81/F-82/F-87/F-88/F-89/F-90～F-96/F-104～F-106/F-108）已移出，证据见 `git 历史/backend/data/acceptance` 与 git。

### 批次 A：P0/P1 止血（未完成项）

| ID | 项 | 目标 | 非目标 / 依赖 | 验收标准摘要 | 优先级 | 状态 |
|---|---|---|---|---|---|---|
| F-65 | 确认框在视口外 | 确认弹窗 teleport 到 body 并垂直居中，任何常见视口完整可见 | 非目标：不改下单/平仓表单字段；依赖：无 | 1280×720 视口下确认框完整可见（截图/视频），E2E 断言元素在视口内 | P1 | DONE：W12-B 已提交 `7210f1d`；E2E 断言确认框在视口内 |
| F-03 | 平仓按行情合约而非实际持仓合约 | 详情页平仓取实际持仓合约（多合约可显式选择、确认时固定）；开仓仍按行情合约；不显示可平量数字；总览移除行内平仓 | 非目标：不改开仓合约逻辑；依赖：无 | 换月/多合约时平仓落到持仓合约；`vue-tsc` + Vitest + 定向 E2E 通过 | P1 | DONE：已提交 `83f3832`（总览只读、详情页按持仓合约平仓；`vue-tsc` 通过、全量 Vitest 250 passed、定向 E2E 15 passed；证据 `20261112/dashboard-no-inline-close/`） |
| F-83 | 保护单用品种级行情 | 保护单触发/平仓改用持仓合约级行情 | 非目标：不做全品种合约行情订阅改造（先覆盖持仓合约）；依赖：行情源设计 | 非主力合约持仓的保护单按合约价触发；平仓追价不偏离合约行情；给出仿真/模拟证据 | P1 | DONE：W12-B 已提交 `7210f1d`；331 rb STOP 3044 合约级真实触发 PASS |
| F-97 | 总览浮盈/保证金前端自算 | 浮盈/保证金以后端权威快照为准；缺失时显式“未知/估算”并标来源 | 非目标：不改持仓/权益口径本身；依赖：后端 positions 补权威字段/资金摘要标识（持仓行 `float_pnl` 已落地） | 总览持仓行与 `/api/trading/positions` 同源同值；缺失显示“未知”而非 0；截图 + E2E | P1 | DONE：D 批复验；前端来源/估算标识通过 |
| F-98 | 结算账号切换竞态 | `refresh()` 加请求序号/`AbortController`，旧账号在途响应丢弃 | 非目标：不改结算接口与页面结构；依赖：无 | E2E 快速切换两账号，最终列表为新账号数据、无旧数据闪现；`vue-tsc` 通过 | P1 | DONE：D 批复验 E2E 7 passed |
| F-99 | 保护单账号切换竞态 | 保护单列表加请求序号/取消，旧账号响应丢弃 | 非目标：不改保护单接口；依赖：无 | E2E 快速切换账号，列表只显示新账号保护单；`vue-tsc` 通过 | P1 | DONE：D 批复验 E2E 14 passed |
| F-100 | 部署安全基线 | 移除硬编码 `vscode:vscode`；禁 root 密码登录；收敛 NOPASSWD sudo；去掉 `privileged`；SSH 端口绑 127.0.0.1/受控网段 | 非目标：不改 compose 服务拓扑与开发流程；依赖：ops 部署安全基线 + 用户密钥 | `grep -rE "PermitRootLogin yes\|vscode:vscode" .devcontainer` 为空；`docker inspect` `Privileged=false`；2223 仅绑 localhost/受控网段 | P0（云上）/P1 | DEFERRED(本地；云部署前升 OPEN；owner=ops) |
| F-101 | 回测策略版本竞态 | 新建回测快速切换策略时，旧策略详情/版本响应不得覆盖新选择 | 非目标：不改回测接口；依赖：无 | E2E 快速 A→B 切换后，提交 strategy_id 与 version 均属于 B；`vue-tsc` 通过 | P1 | DONE：D 批复验竞态组件测试通过 |
| F-102 | 策略重复提交 / Admin 实盘实例双开 | 策略创建/新版本/建实例加提交锁；后端对实盘账号实例加唯一约束/幂等，admin 不跳过活跃实例上限 | 非目标：不改策略语义；依赖：后端唯一约束/配额校验 | 双击创建只产生一个实例；admin 不能创建第二个同配置的实盘账号实例；E2E + pytest | P1 | DONE：D 批复验；双击锁 3 passed + admin 配额 pytest 通过 |
| F-103 | 云端口暴露公网 | 云部署 profile 将 5432/6379/8000/8673 绑 127.0.0.1 或去掉 ports，仅受控反代 | 非目标：不改本机开发网络；依赖：ops 云部署基线 | 云上 `ss -ltnp` 无 0.0.0.0 的 DB/Redis/API/前端监听 | P1（云上 P0） | DEFERRED(本地；云部署前升 OPEN；owner=ops) |
| F-107 | Setup 提交绕过校验 | `submit()` 首行 in-flight guard，提交前 valid 复核；后端 bootstrap 密码策略同步 ≥8（并入 F-13） | 非目标：不改首启流程；依赖：F-13 | Enter 连按只发一次；弱口令被前后端拒绝；E2E | P1 | DONE（`b292c15`）：in-flight + valid 复核；Setup 组件测试通过 |

### 批次 A1：已闭环（2026-11-08）

> A1 结果：F-01/F-104/F-82 CLOSED；F-88/F-89 后续由 B-010 真实行情 PASS；F-87/F-78 后续由 B-011/B-012 运行态 PASS。
> 不再在此维护状态，统一见 `git 历史/backend/data/acceptance`。新发现进 §7。

### 批次 B：体验 / 身份 / 错误（依赖 ui 设计稿）

> **状态**：R-13/R-14/R-15/R-19 已随 W12-A 交付并签收（`6d66773`），不再是待办；R-04/R-06/R-07 随 W12-B/C1 **已提交 `7210f1d`**，真实链路已直测通过。

| ID | 项 | 目标 | 非目标 / 依赖 | 验收标准摘要 | 优先级 | 状态 |
|---|---|---|---|---|---|---|
| R-04 | 弹窗宽度 | 弹窗固定/适中宽度，去除 scoped 样式失效，不再接近整页宽 | 非目标：不改弹窗内容；依赖：ui 弹窗尺寸规范 | 回测/策略/账号弹窗实际宽度符合规范（截图）；`vue-tsc` + E2E 通过 | P2 | DONE：W12-C1 已提交 `7210f1d`；回测弹窗 620；S-09 E2E |
| R-07 | 数量快捷按钮 | 成对 −10/−5/+5/+10，数量必须整数，保留直接输入 | 非目标：不做数量模板/记忆；依赖：无 | 按钮增减正确、越界/非法输入被拦截；E2E 覆盖 | P1 | DONE：W12-B 已提交 `7210f1d`；E2E |
| R-06 | 成交详情 + K 线买卖标记 | 每笔成交可点开详情；当前品种 K 线按成交时间/价格标注买卖点，点击标记打开同一详情 | 非目标：开平配对聚合视图（后续讨论）；依赖：后端单笔成交详情接口 + ui 详情设计 | 详情字段齐全（品种/方向/开平/时间/价格/手数/订单号/手续费或盈亏，缺失显示未知）；标记定位正确、悬浮摘要、点击同详情 | P1 | DONE：W12-B 已提交 `7210f1d`；B-002/B-006 真实成交已捕获 |
| R-13 | 身份展示与“我的账号”判定 | 界面只显示名称：用户 `username`（无 `#ID`，不新增 display_name）、交易账号 `name`；删资金账号/前置；每用户仅一个“使用中” | 非目标：不改权限/多账号模型；依赖：`/me` 返回 `id`、`TradeAccountView` 补 `owner_id` | `/me` 含 `id`；按 `owner_id === me.id` 判“我的账号”；各页无用户 ID/资金账号/前置；截图 + E2E | P1 | DONE(W12-A S-11 PASS) |
| R-14 | 404 / 错误提示 | catch-all 渲染 404；错误文案友好、可读、自动消失，阻断性可关闭 | 非目标：不做全局错误中心；依赖：ui 文案/反馈生命周期规范 | 未知路径 404 并可返回总览；登录失败无 API 原文、5–8s 自动消失；E2E | P1 | DONE(W12-A S-12 PASS) |
| R-15 | 成交动态 | 动态只显示成交，状态中文化，每笔可点详情；不混入挂单/撤单 | 非目标：不做开平配对；依赖：R-06 详情接口 | 动态内无挂单/撤单；状态中文；点击打开 R-06 同一详情；E2E | P1 | DONE(W12-A S-01 PASS；详情联动 R-06 随 B) |
| R-19 | 当前挂单列表 | 持仓区展示当前挂单（合约/方向/开平/价格/数量/状态），支持撤单、改价、改量（撤单+重下，二次确认+失败提示） | 非目标：不做条件单/算法单；依赖：`GET /orders?open`、amend 流程 | 挂单列表与柜台一致；撤单成功；改价/改量二次确认且失败有提示；成交动态不混入；E2E | P1 | DONE(W12-A S-01 PASS；C03/C05) |

### 批次 C：行情 / 回测 / 结算

> **状态**：本批 R-11/R-17/R-18/R-02/R-03 属 W12-C1，**已提交 `7210f1d`**（C1 不依赖开盘）；R-16 已随 W12-A（S-02）交付签收；R-10 属 W12-C2，**已提交 `e0cf3d1`，DONE**；F-102 等 F 项保留 PARTIAL 仅指 D 批复验。**2026-11-15 B6.5（`a69e281`）补齐扫描品种/参数/网格表单化与日期范围**。

| ID | 项 | 目标 | 非目标 / 依赖 | 验收标准摘要 | 优先级 | 状态 |
|---|---|---|---|---|---|---|
| R-02 | 回测品种选择 | 下拉/多选面板，按流动性/保证金门槛分组（高流动性默认选、中流动性默认选、10 万/50 万门槛组标注默认不选、低流动性默认不选）；所有品种可选；扫描同改 | 非目标：不做自选品种保存；门槛只提示，权限以柜台为准；依赖：品种元数据（活跃度/门槛）后端支持 | 新建回测与扫描均无逗号手输；分组/默认选择生效；所有品种可选；E2E | P2 | DONE：W12-C1 `7210f1d`（新建）；**扫描表单化 B6.5 `a69e281`**；matrix R-02=`VERIFIED_DONE`（三组门槛语义由 B7.1 关闭，见 matrix R-20/R-21） |
| R-03 | 表单化输入 | 回测参数改表单字段；结算单改文件上传/选择；同类输入一并改造 | 非目标：不改回测内核/结算解析规则；依赖：ui 表单设计 + 后端 multipart 上传 | 参数表单校验通过可提交；结算文件上传导入成功；E2E | P2 | **实现 DONE，批次 2 收口（2026-12-03，PASS(SIM)）**：回测参数/结算上传（W12-C1）、扫描参数/网格（B6.5）此前完成；本批补策略详情参数四类结构化（数字/布尔/枚举/文本）、label 不显示 key、非法值内联错误、payload 结构化生成，旧 `schemaText` 裸 JSON 主路径删除；**matrix R-03=`VERIFIED_DONE`** |
| R-16 | 行情 UI 修复 | 五档价格/涨幅对齐；最高/最低有值；价格与涨幅间留空格；夜盘分时左侧正常 | 非目标：不做行情源架构改造（F-80 单列）；依赖：F-71 字段修复、F-78 SSE 修复后复测 | 五档列对齐、最高/最低非空、间距符合规范；夜盘分时左侧复测通过；截图 | P2 | DONE(W12-A S-02 PASS；F-71/F-72) |
| R-11 | 回测列表/详情 + 交易明细拆分 | 任务列表点击进详情；交易明细拆「交易列表 + 品种 K 线/副图买卖点」两页；买红卖绿平灰文字白；平多/平空可区分 | 非目标：不做指标编辑器；依赖：ui 页面/颜色设计 | 列表与详情分离；明细两页可达；颜色与平多平空标注符合约定；E2E | P2 | 批次实现 DONE：W12-C1 `7210f1d`；**需求子项见 matrix R-11.*（0 MISSING/0 PARTIAL/0 IU/1 SUPERSEDED/11 VD，整项 `VERIFIED_DONE`；批次 3 关闭 R-11.9 扫描多周期/R-11.12 报告 meta）**。**多周期扫描（R-11.9）已完成，见 §1.10** |
| R-18 | 交易明细黄线/单根 K | 查清 MA5 黄线并修正/移除，按约定展示；复现并修正单根 K | 非目标：不改回测内核；依赖：R-11 页面拆分 | 黄线含义明确且符合约定；单根 K 按预期生成/不生成；截图证据 | P2 | DONE：W12-C1 已提交 `7210f1d` |
| R-17 | 结算权益曲线 + 指标卡 | 右侧改交易账号按日权益曲线 + 核心指标卡（累计/年化/最大回撤/回撤持续期/夏普/Sortino/Calmar/盈亏比/胜率/期望值/交易次数/最大连续亏损，悬浮显示说明与公式）；指标后端算（可使用 empyrical-reloaded，不引入 quantstats）；默认从第一笔成交起、可选日期范围；手动导入必做；导入改文件选择 | 非目标：可选指标不进主卡片（次级面板后续）；结算记录详情待定；自动导入尽力做；依赖：新增按日 equity-curve 接口（architect/backend） | 曲线与指标计算正确；悬浮显示公式；日期范围过滤生效；文件导入可用；E2E | P2 | 批次实现 DONE：W12-C1 已提交 `7210f1d`；**需求子项见 matrix R-17.*（0 MISSING/0 IU/6 VD；2026-11-15 B2/B6 升级 17.1/17.2/17.3；2026-11-22 UI-IU 真实浏览器 + 真实后端 E2E 升级 17.4/17.5/17.6，证据 `backend/data/acceptance/20261122/ui-iu/`）** |
| R-10 | 策略级保证金风控 | 策略可设单品种保证金占比上限、总持仓保证金占比上限并纳入风控 | 非目标：不做组合级风险预算；依赖：architect 风控模型设计；**2026-11-09 用户确认纳入本轮，排期 C2** | 超限下单被拒绝并落审计；单测覆盖阈值边界/缺失数据 fail-closed；S-08 E2E | P2（功能级）/本期必做 | DONE：W12-C2 已提交 `e0cf3d1`；**默认 30%/90%、策略版本可覆盖、手工单不限制**；D 批复验 |

### 批次 D：策略 / 保护单大改（历史批次命名，已并入 12 场景批次）

> **命名归一**：本节“批次 D”是 2026-11-06 的 R 需求批次命名，**不是** 原 12 场景矩阵的 D 批（D 批=全量门禁 + 12 场景复验；原 `wave-12-scene.md` 已收口删除，执行记录见 git 历史）。对应关系：
> - R-01 / R-09（策略编辑器/列表详情/版本/启停）→ 归 **W12-C2（S-08）**，功能/UI/test PASS、已提交 `e0cf3d1`，DONE；D 批复验；
> - R-12（保护单表单/K 线拖线/OCO 成组）、R-08（移除移动止损）→ 归 **W12-B（S-05/S-06）**，已提交 `7210f1d`，331 真实触发/OCO PASS。

| ID | 项 | 目标 | 非目标 / 依赖 | 验收标准摘要 | 优先级 | 状态 |
|---|---|---|---|---|---|---|
| R-01 / R-09 | 策略编辑器与列表/详情 | 列表只显示策略与启动/停止，点击进详情；代码编辑器、编译/运行检查、历史版本查看/切换/回滚、先做单文件；一个策略条目=一个运行配置（多品种多周期）；补删除 API | 非目标：多文件/依赖管理；依赖：ui 设计稿 + 版本/实例模型重构（含删除 API） | 列表直接启停；详情编辑与编译检查；版本切换/回滚；多品种多周期配置保存；删除可用；E2E | P2 | **实现 DONE，批次 2 收口（2026-12-03，PASS(SIM)）**：详情 CodeMirror 源码/历史预览、参数四类结构化、运行检查面板、保存/启动门禁；分层沙箱 dry-run（真实 bwrap + fake broker + 零副作用 + fail-closed）、`strategy_validation` 独立进程（无 DB/CTP、不读 `.env`、API 不加 cap）、`VALIDATION_REDIS_URL` 必填 fail-closed；旧 `/validate` 与旧 textarea/`schemaText` 删除。证据 `r0f` 3994 passed、`vue-tsc` 0、Vitest 1056、E2E 7 passed、真实部署栈 dry-run 200 PASS、7 张截图 0 P0/P1。**matrix R-01/R-09=`VERIFIED_DONE`，不要求真实 T3** |
| R-12 | 保护单表单 / K 线拖线 / OCO 成组（F-67） | 不显示交易账号名；每行一个字段；合约下拉；止损/止盈线在详情页 K 线显示并支持拖动、二次确认；买多止损 ≤ 持仓价−1 tick（买空反之）；价格/数量精度校验；OCO 可成组并更新止损/止盈价 | 非目标：不做移动止损（R-08 删除）；不改 OCO 触发/撮合算法 | OCO 组可修改止损价/止盈价并生效；组内一腿触发或成交后另一腿自动撤销；字段/下拉/拖动/二次确认/精度符合约定；E2E + 截图 | P2 | 批次 DONE：W12-B 已提交 `7210f1d`；331 止损触发/OCO 兄弟撤销/整组改价读回 PASS。**2026-12-01 口径：OCO 成组改价 = 表单 `PATCH /oco/{group}`（后端 `update_oco_group` 已实现，前端已有“更新 OCO 组”表单）；K 线拖线只改被拖单腿、不新增成组拖线。需求状态仍 `PARTIAL`，仅缺一次页面级真实浏览器 E2E（OCO 成组表单改价 + 单腿拖线 + 二次确认 + 读回），补齐后升 VD（`current.md §8.1`）** |
| R-08 | 移除移动止损 | 删除保护单与策略的移动止损入口/参数，改为用户（或策略代码）更新止损价 | 非目标：不保留旧移动止损 UI；依赖：后端 `TRAILING_MODES` 处理与旧数据兼容 | 界面无移动止损入口；可更新止损价生效；旧数据不报错；E2E | P2 | DONE：W12-B 已提交 `7210f1d`（C07 `TRAILING_DEPRECATED`）；PATCH 读回 PASS |

> 覆盖核对：R-01～R-19 均已在批次中归属；**R-05 SUPERSEDED**（由 R-08 取代）。
> **2026-11-08 新决策**：B-015/B-016 已完成并验收（见 `git 历史/backend/data/acceptance`）；需求语义见 `inventory.md §8.6`，此处不重复。
> 批次 A 已覆盖 2026-11-07 §5.1 两轮扫描新增 P0/P1；其中 F-87～F-96、F-104～F-108 已闭环并移出，未完成项见本章批次 A 表。
> 未纳入本批的 P1：**F-11 已 PASS（W12-A）**；**F-80 行情分源与执行隔离** DONE(owner=backend；已提交 `4dfdb60`，reviewer/UI PASS；F-18 13:30 PASS；B-013 16:00 PASS；永久口径 `inventory.md §8.8/§8.9`)；E-04 已由 F-114 修复并随 B-013 窗口复验闭环。P2 项见 §2。

## 6. 工程治理（待排期，2026-11-07）

> 目标：防止 agent 修 bug/加功能时保留旧代码、新旧并行，导致代码库只增不减。

| ID | 项 | 现状 | 目标 | 状态 |
|---|---|---|---|---|
| G-01 | 质量/架构 Ratchet（vulture/knip/ESLint/import-linter/jscpd/体量/重复） | 质量门禁原先只覆盖 lint/类型；存量死代码、重复、巨型文件与依赖方向无冻结基线 | 建立“存量冻结、新增只减不增”的 Ratchet；A/B/C/D 工具与基线，E1 路由拆分，E2 进程业务下沉，E3 巨型 service 拆分，F 前端债务收敛 | **DONE（2026-12-08，owner=backend/frontend/architect）**：A/B/C/D **DONE**（基线、工具、22 条 import 例外、jscpd/helper/体量 ratchet）；E1 **DONE**（`trading.py` 3213→42）；E2 **DONE**（trade_gateway 6698→4486、strategy_core 2552→1948）；E3 **DONE**（strategy_service 4182→118、strategy_live_runtime 5991→120、protective_order_service 2906→356；R1a 1750/R1b 1432，reviewer 通过）；F **DONE**（F1 API 统一、F2 格式化、F3 helper、F4 strategy feature、F5 StrategyDetail 2810→610/Backtest 2344→475；vue-tsc 0、Vitest 1133、ratchet 0）。**剩余 22 条 infra→app 例外转入 G-08，不再阻塞 G-01。** |
| G-02 | 改造纪律 | 旧实现可能被保留 | 同一变更内删除被替换的旧函数/类/路由/DTO/store/component/type/test/imports；禁止新旧并行；兼容层须批准+移除期限；批次门禁扫描 | DONE(已写入 workflow/角色卡，2026-11-07) |
| G-03 | A1 观察项 | tq_stream pause 补写逐根重写 parquet；`depthLevels` 无生产引用 | 批量落盘优化；死导出清理 | **PARTIAL(owner=backend/test；唯一账本在本行)**：代码/离线 DONE——`9a40762` 按 (symbol, interval) 批量 append final、启动从 Parquet 最后 row group 恢复水位并回补 pause/重启缺口、`ATS_TICK_FORMING` 秒级 1m forming（默认关，不落盘）；旧 `depthLevels` 死导出已随 `4dfdb60` 改为生产字段 `depth_levels`（`git log -S` 可查）。离线验证：定向 133 passed、R0 2045 passed、86 品种 60s 合成压测通过。**剩余**：周一真实 TQ 灰度验证 pause/restart/86 品种落盘与水位（触发=周一交易窗口/维护窗口）；不判代码失败 |
| G-04 | 交易测试基建 | ① R1 清单缺口；② 318/331 同投资者不能并行探针；③ 缺行情/柜台事件回放注入 | A R1 补齐 `test_order.py`（r1a 642 passed）；B 新增 tests/support/replay（tick/订单/成交/持仓/断线重连）+ 3 离线场景 66 passed；C 第二测试账号 NSight/TTS；D 真实 CTP 多会话/断线验收 | **PARTIAL(owner=test；唯一账本在本行)**：A/B **DONE**——`12f04d2` 补齐 R1 清单与 `tests/support/replay.py`；R1 caplog 顺序耦合 8 假红**已修**——`5ecf89f` 非破坏式日志配置 + conftest 隔离，r1 1413 passed / 0 failed、r1c 238 passed（删除旧“8 假红待修”）。**剩余**：C 依赖 NSight/TTS；D 真实 CTP 多会话/断线验收待 W-MA-F（B-017） |
| G-05 | E2E 环境隔离（2026-11-19 登记） | 原 `bash scripts/test/run_e2e.sh` 直连生产库与生产服务栈；E2E 写生产库并触发 CTP 重连，产生 `4097`/`ready_timeout` 噪声（曾被误读为代码失败）；早期 agent 还直接 `npx playwright test` 打生产，绕过脚本与数据隔离 | 独立 `autotrade_test` 数据库 + **独立 API/前端测试栈**（Redis 前缀 `autotrade_e2e`、临时测试账号、**不映射宿主端口**），E2E 只打测试栈；生产服务/前缀不参与。真实行情/CTP 用例**不塞隔离栈**，走独立真实 lane（显式 `E2E_ALLOW_PRODUCTION=1` + `E2E_BASE_URL`，只跑 `@real-feed`/`@ctp`，不 seed 测试库） | **DONE(owner=test/ops，2026-11-19)**（仅指隔离 lane）：`run_e2e.sh` 改为 `profile=e2e` 隔离栈——`api_e2e`（对 `autotrade_test` 执行 alembic/seed/cleanup）、`api_dashboard_e2e`（`DATABASE_URL=…/autotrade_test`、`REDIS_KEY_PREFIX=autotrade_e2e`）、`frontend_e2e`（`API_TARGET=http://api_dashboard_e2e:8000`），Playwright 容器默认 `E2E_BASE_URL=http://frontend_e2e:8673`；四个 E2E 服务**无 ports 映射**，不启动 `trade_gateway`/`md_gateway`，生产 `app`/`api_dashboard`/`frontend`/`db`/`redis` 及其默认前缀全程不参与。防误连：DB 名必须精确 `autotrade_test`（拒绝 `_test/e2e` 子串，如 `autotrade_test_backup`）、Redis 前缀必须精确 `autotrade_e2e`、`E2E_BASE_URL`/`E2E_ALLOW_DB` 非隔离值直接拒绝；写操作前二次断言库名。退出只 `stop` 本轮 `api_e2e`/`api_dashboard_e2e`/`frontend_e2e` 并清理 E2E-W3 数据与自动生成的临时账号（Playwright 容器 `--rm` 自删）。**验证（2026-11-19）**：`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/app.spec.ts tests/e2e/market_responsive.spec.ts` → **14 passed**；测试库/临时数据已清理，生产容器未动。**边界**：E2E 栈不启动交易网关，依赖真实 `trade_gateway`/CTP 的链路仍走真实链路验收，不属 E2E；独立 `trade_gateway` 测试实例未建（现有 E2E 用例不依赖）。**2026-11-20 双 lane 口径**：隔离 lane `run_e2e.sh` 默认排除 `@real-feed`/`@ctp`；真实行情/CTP 走 `run_e2e_real.sh`（显式 `E2E_ALLOW_PRODUCTION=1` + `E2E_BASE_URL`，只跑上述标签，不 seed 测试库）。**双 lane 已落地（2026-11-20）**：`run_e2e.sh` 默认排除 `@real-feed`/`@ctp`；`run_e2e_real.sh` 与标签已实现，`--list` 显示 7 个真实链路用例（3 文件）。**真实行情 lane 已实跑**（`market_quotes` 5 passed、keepalive/worker soak 各 1 passed），**真实 CTP 柜台 lane 尚未实跑**；真实 lane 证据与隔离 lane DONE 分开记录，不混用。直接 `npx playwright test` 打生产已由 Playwright guard 拒绝（必须显式开关且走真实 lane）。**本行 OPEN 子项（2026-11-20 更新）**：真实 lane 脚本 `run_e2e_real.sh` 与 `@real-feed`/`@ctp` 标签已实现（`--list` 7 用例/3 文件）。**真实行情 lane 已实跑**：`market_quotes` **5 passed**（真实 lane，`227ab1d` 验证），另 `keepalive_soak`（6.0m）与 `worker_soak`（11.4m）真实 lane 各 1 passed（`20261120/*`）。**仍 OPEN**：`@ctp` 交易柜台 lane 尚未在真实 CTP 窗口实跑（无真实委托/持仓验收证据）；owner=test/ops，触发=真实 CTP 交易窗口；**不新增独立「开盘清单」条目**。口径见 `docs/agents/test.md`「E2E 双 lane」、`inventory.md §三`。**2026-11-22 隔离 lane 全量门禁 PASS**：`--grep-invert "@real-feed|@ctp"` **172 passed / 3 skipped / 0 failed（7.2m）**，证据 `backend/data/acceptance/20261122/e2e-isolated`（`f3c4c0a`）：截图统一 `shot_dir.ts`→`/tmp/e2e-shots`（EACCES 0）、e2e compose 增 `backtest_worker_e2e`+`seed_e2e_cost_history`（`backtest.spec.ts` pass）、修 accounts/strategies/risk/workbench 旧 fixture。**B 类（真实 lane 标签）**：`@real-feed` 7 用例/3 文件，真实行情 lane 已实跑；`@ctp` **0 用例**，真实 CTP lane 仍 OPEN（见 §1.4 T3-CTP）。**C 类（仍未建，2026-11-22 评估为高成本暂缓）**：`trade_gateway_e2e`/`md_gateway_e2e`/`strategy_core_e2e` 三个独立网关测试栈需 fake CTP/测试账号/隔离，评估高成本，**暂不建**；继续靠 T1/回放 + 真实 lane 覆盖网关链路，未建前网关链路只能走真实 lane。。**2026-11-22 UI 类 IU 二次补证**：隔离 lane `20261122/ui-iu2/` 真实浏览器 + 真实后端 **5 passed**（仅交易类（下单/平仓）与 start 请求截获防真实成交），据此 P2-02/F-23/F-24 升 VD（见 `current.md §8.3/§8.4`）。 |

| G-06 | 测试反馈回路（2026-11-25 登记） | ① T1a 目标"10–30s"与实测不符（r1a 208s / r1b 169s，差 7–10 倍）；② 迁移集 101 用例占 R0 的 55%（582s/1055s）；③ 整包不能并行（`db` fixture 逐表 `DELETE` 互踩，实测 474 failed + 251 errors）；④ `mark.db` 仅覆盖 33/411 个连库用例，无法按 marker 分道 | A 新增 `r0f`（全量−迁移）车道，T2 默认 `r0f`、`mig` 按 diff 命中触发；T1a 目标改为实测基线表（`test.md`「预算基线」）。B 补齐 `mark.db`→ 无 DB 车道 `-n 8`（实测纯单测 40s→19.8s）。C `db` fixture 改会话级 engine + `TRUNCATE ... RESTART IDENTITY CASCADE`（现 250ms/条）。D 迁移用例 `_alembic()` 改进程内 `alembic.command`（单条 9s→~2.5s 预估） | **PARTIAL(owner=test；唯一账本在本行)**：A **DONE 2026-11-25**（`r0f` 448s / 3642 passed，`934ed99`）；C **DONE 2026-11-25**（`db` fixture 会话级建表 + 测试库 `synchronous_commit=off`：`r0f` 448s→221s、`r0` 1055s→858s，独立 reviewer 通过）；D **DONE 2026-11-25**（迁移测试进程内 alembic：`mig` 624s→412s、`r0` 858s→679s；3 个验证 CLI 输出/跨进程隔离的模块显式豁免，独立 reviewer 通过）；B 未排期（实测并行对连库用例为负收益，见 G-06 备注） |
| G-07 | 项目期设计页收口（2026-12-01 登记） | B-1 复权 / B-4 换月后实例状态 / B-6 条件换月的项目期设计页核心永久口径已提炼到 `docs/agents/backend.md`；settlement 两份已按 PASS(SIM) 口径收口 | 项目期设计页完成提炼后删除，git 历史保留 | **CLOSED（2026-12-09，owner=product）**：`_adj/_b4/_b6` 已删除；`settlement-v2-design.md`/`settlement-fetch-design.md` 永久口径已落入 `settlements.md`/`backend.md`，按用户 PASS(SIM) 口径归档删除。 |
| G-08 | 模块边界提取（2026-12-07 登记） | 原 `trading/application` 平铺，跨域内部 import 无法机器约束 | 逻辑域 ratchet → kernel 下沉 → settlement/account/market_data/roll/execution/risk_protection/strategy 成包 → import-linter layers | **DONE（2026-12-08，owner=architect/backend）**：A 边界 ratchet；B0 kernel 契约下沉；B settlement；C account；D market_data；E roll；F execution；G risk_protection；H strategy；I layers 收口。现状：跨域业务边 **0**、向上边 **0**、import-linter 例外 **0**、4 条契约 kept；`common/__init__` 补齐。剩余 3 个**域内**模块环（roll executor/service、code context/core、IR core 链）保留 baseline，不阻塞包级层序；后续触碰即消。域路由已写入 AGENTS.md/workflow.md。 |
| G-09 | 注释与命名治理（2026-12-07 登记） | 后端初扫 305 处、全量盘点 2234 处批次/日期/兼容/过渡命中；前端测试标题/标识符有批次前缀 | A 只读盘点；B 门禁 + 按模块清理；C 保留永久规则/事故证据 | **DONE-B（2026-12-09，owner=backend/frontend）**：`naming_comments.py` 接入 ratchet；存量 2234→1148（后端 1771→914、前端 463→234）；前端测试标题 38→0、代码标识符批次前缀 11→0（后端 A0 测试函数 10→0）；`R10_*`/`INV-*`/事故日期保留；剩余 1148 全部为注释/技术标记词，已冻结只减不增。G-06 已被测试反馈回路占用，不复用。 |
| G-10 | 平台层收口（2026-12-09 登记） | `sandbox.py`/`sandbox_protocol.py`/`validation_protocol.py` 与目录并列 | 平台设施收进 `platform/`；`strategy_sdk` 保持顶层公开 API | **DONE（2026-12-09，owner=backend）**：3 文件迁入 `futures_trading/platform/`，旧路径/shim 0；`strategy_sdk.py` 保持顶层。定向 400、R1a 1750、R1b 1432、OpenAPI 0 diff。 |
| G-11 | kernel 纯化（2026-12-09 登记） | `common ↔ domain` 双向类型依赖，full layers 无法纳入 common/domain | 共享纯枚举/值对象上移 kernel；端口分家；instrument_registry 只依赖 kernel | **DONE（2026-12-09，owner=backend/architect）**：K1 Direction/Offset/PriceType/CostProfile/Instrument；K2 OrderPort/AccountPort→domain.ports；K3 registry 归位；K4 full-layers+kernel-purity。common→domain 0，5 契约 0 broken；R1a/R1b/R1c、OpenAPI 哈希一致。 |
| G-12 | 前端 feature 边界闭环（2026-12-09 登记） | 前端部分 feature 化，views 遗留且无跨 feature 门禁 | feature map + checker/baseline；按 market/settlement/account/roll/cost/users 迁移；views 只留应用壳 | **DONE（2026-12-09，owner=frontend）**：10 features/4 views；跨 feature deep import 0；vue-tsc 0、Vitest 1133、定向 E2E 通过；`frontend_boundaries.py` 接入 ratchet。 |
| G-13 | 域内模块环清理（2026-12-09 登记） | 3 个存量域内环（roll、code context/core、IR core 链） | 用共享 helper/Protocol 消环，不改行为 | **DONE（2026-12-09，owner=backend）**：3→0；module_boundaries 0 环；定向 162、R1a 1750、R1b 1432、5 契约 kept。 |
| G-14 | 域注册一致性检查（2026-12-09 登记） | 新增业务域需人工同步 module-boundaries/full-layers/包/public，可能漏项 | `domain_registry.py` 四者一致性 fail-closed，接入 ratchet | **DONE（2026-12-09，owner=backend）**：校验 domains/target_layers/public、full-layers、实际包入口、public 路径；未登记目录/缺包/缺层/缺 public 均失败。 |
| G-15 | E2E 隔离 lane 稳定性（2026-12-10 登记） | `r0f` 的 `create_all` 会在 `autotrade_test` 建表但不写 `alembic_version`，随后 E2E `alembic upgrade head` 撞 `relation already exists`；`api_e2e` 退出后 cleanup 静默失败残留临时账号；回测 worker 未就绪时首个扫描/回测请求 503 | 迁移前精确重置测试库 schema；清理兜底 + 残留核对；等待 `backtest_worker_e2e` 心跳 | **DONE（2026-12-10，owner=ops，`322f326`）**：`run_e2e.sh` 迁移前对 `autotrade_test` 执行 `DROP SCHEMA public CASCADE; CREATE SCHEMA public`（库名双重断言）；`cleanup_e2e_data` 自动拉起 `api_e2e` 并核对 `e2e_` 残留、清 root 回测产物；`backtest_worker_ready` 心跳等待。证据：`backend/data/acceptance/20261210/g15-e2e-stability/`（含 `fix/`，`create_all` 后 E2E 2 passed、停 api_e2e 清理、心跳等待）；口径写入 `docs/agents/test.md`「隔离 lane 稳定性（G-15）」。 |
| G-09-D | 兼容/临时标记清零与旧路径清理（2026-12-10 登记） | 开发期遗留 157 处 `comment_marker`（兼容 134/临时 23），含旧响应回退、旧变量/shim/死代码、旧数据兼容与误报 | 按 DELETE_CODE/MIGRATE/REWORD/KEEP/TEMP_* 分类；删旧路径、补发送端字段、数据清理/保留；扩充临时 allowlist；写入门禁与角色卡 | **DONE（2026-12-10，owner=backend/frontend/ops）**：`comment_marker` 157→0；删除旧 liquidity_tier/ATS_PERSIST_MIN1/broker_snapshot shim/CTP 死兼容/旧纯 code LEGACY、旧响应回退、成本双读、保护单旧字段等；settlement 未知方向/填充缺字段 fail-closed；Parquet series 补齐；保留旧全局对账键、外部 CTP/结算格式等当前契约。`r0f` 4370 passed、前端 1143 tests、全量隔离 E2E 232+1 passed、ratchet/domain/module/lint-imports 全通过。 |
| G-09-E | 删除两项历史数据兼容（2026-12-10 登记） | 开发库 `trades.account_id IS NULL=0`、`settlements.account_id IS NULL=0`；`uq_trades_legacy_trade_id` 与结算 NULL 历史行读取已无数据 | 迁移 drop legacy index；删除 NULL 成交查询/回退；结算 list/detail 强制 account_id 非空；前端删除“已删除账号”分支 | **DONE（2026-12-10，owner=backend/frontend）**：迁移 `a0b1c2d3e4f5`；MIG **109 passed**、`r0f` **4371 passed**、结算相关定向/E2E **11 passed**、前端 **110 files/1142 tests**、ratchet/domain/module/lint-imports 全通过。 |
| G-16 | 状态事件 severity 统一 CRITICAL（2026-12-10 登记） | 全局风险严重度已统一为 CRITICAL/HIGH/MEDIUM/LOW/INFO，`strategy_state_events` 仍保留 P0；P0 仅存在于状态事件校验/DB 约束，无写入路径依赖 | `StrategyStateEvent` check 改为 INFO/WARNING/ERROR/CRITICAL；迁移把 P0 行转 CRITICAL；服务/迁移测试 | **DONE（2026-12-10，owner=backend，`5eecebc`）**：`STATE_EVENT_SEVERITIES` 拒绝 P0、接受 CRITICAL；迁移 `e8f9a0b1c2d4` 转 P0→CRITICAL、重建约束、downgrade 可逆；定向 state service/router **21 passed**、severity migration **2 passed**、MIG **107 passed**、`r0f` **4334 passed**；ratchet/domain_registry/module_boundaries/lint-imports 全通过。 |


### 6.1 已知限制与非目标（原 wave-12 设计页收口，2026-11-22）

> 原 `docs/features/wave-12-scene.md` 已删除（git 历史保留）；本表承接其中**未闭环、明确后置或非目标**项，保留原编号/场景与外部依赖，不丢信息。已闭环/已由别处承接的项见各表与 `current.md`。

| ID | 项（原编号） | 状态/口径 | owner | 触发/下一步 |
|---|---|---|---|---|
| DEF-W12-01 | 账号级保证金上限（覆盖手工单 + 多策略合计；原 Q-B1-2） | **DEFERRED（非目标）**：R-10 只约束策略实例 OPEN；手工单不受限、不写 R-10 审计。若做需新增账号级配置、分母=账号权益、独立 migration 与高风险 reviewer，**另立批次** | product/architect | 用户明确要求时另立需求；不得塞回 R-10 |
| DEF-W12-02 | 组合级风险预算 / 跨策略统一风险 / 自动减仓调仓（原 R-10 非目标） | **DEFERRED（非目标）** | product/architect | 新需求另立；R-10 不扩展 |
| DEF-W12-03 | R-10 真实柜台保证金率接入（当前用 `get_instrument` 估算率） | **DEFERRED**：裁决逻辑已固化，只换数据源；审计/UI 必须标注“估算保证金率”。缺口见 `current.md §8.1` R-10「保证金率为注册表估算」 | backend | 柜台保证金率/结算单可得时替换数据源（与 `T3-COST` 一并核对），不改 R-10 不变量 |
| DEF-W12-04 | 全局 401 统一处理 + 登录错误可手动关闭（原 S-12 后置） | **DEFERRED**：S-12 提交类 5s 自动消失、阻断类可关闭已做；全局 401 后置，未做 | frontend | 触发=鉴权会话体系改造；当前行为见 `docs/agents/ui.md` V16 与 `frontend.md` 已知现状 |
| DEF-W12-05 | 场景明确后置项（非本轮判据）：S-01 开平配对聚合视图/动态历史分页；S-04 整行默认数量/新价格类型；S-05 条件单/算法单；S-07 开平一对一配对/按品种聚合；S-08 多文件与依赖管理；S-09 指标编辑器/自选品种保存（扫描取消/进度见 §1.4 T3-UI-IU 的 U-07）；S-10 结算记录详情；S-11 `display_name`（账号列表行化见 §2 P2-17）；S-12 全局错误中心 | **DEFERRED（非目标）**：多数已由后续 R-11/R-17/R-23 批次或新需求承接，不属原 12 场景通过判据 | product | 需要时按新需求/新 ID 立项，不复活旧文档 |
| DEF-W12-06 | 原 §9 遗留：真实柜台撤单/改单/成交未验；`strategy_core`/`trade_gateway` 旧进程部署窗口重启 | **已闭环（历史）**：B-001 真实撤单 PASS；C05 改单探针 202/旧单 CANCELLED；B-002/B-006 真实成交 PASS；旧进程重启已过窗口 | test/ops | 无需再排期；证据见 `git 历史/backend/data/acceptance` 与 git |
| DEF-W12-07 | C2 UI P2 D1/D2/D3（STOPPED toast/说明、USER 类型英文）、admin 跨 owner 切换入口、账号删除确认 | **已闭环**：U-12/U-13/U-14 真实 E2E 升 VD（`20261122/ui-iu/`）；P2-01 admin 显式 owner 只读 DONE；账号删除确认 B1 DONE | frontend/product | 无需再排期；账号列表行化另见 §2 P2-17 |

> 外部条件项不在此重复：B-007 EXEMPT（仅文本）、B-008（云 VM）、B-018（柜台结算单内容）见 §1；B-005 综合 soak 见 §1.1；F-100/F-103 云部署安全见 §4.1；换月/成本/CTP 真实 T3 见 §1.4。

## 7. 新发现队列（NEXT-BATCH，2026-11-07）

> 修复/评审中发现的新 F 先入此队列，不扩展当前批次；只有 P0（资金/数据/安全）可由主控决定打断当前批次。

| F-ID | 来源 | 级别 | 建议批次 | 状态 |
|---|---|---|---|---|
| F-109 | F-01 review：确认框摘要可能落后于最终 payload；可平量降 0 时静默关闭 | P2 | A2 | DONE（`b292c15`）：确认框冻结同源 payload；可平量降 0 可见提示不静默关闭 |
| F-114 | 318 事件：CTP 认证失败 7/8 后 session/worker 不主动重建，epoch 冻结；非服务窗口 4097 后窗口恢复也不自愈 | P1 | A2 | DONE：代码 `854efbe`、链路 PASS；B-013 16:00 窗口恢复 PASS |
| F-116 | R-26 review：保护单类型筛选仅作用于当前页（后端列表不支持 `kind`） | P2 | R-26 尾项 | **CLOSED（DONE/PASS(SIM)，2026-12-02）**：`GET /api/protective-orders` 新增 `kind`，列表/total/统计下推 SQL 服务端过滤；前端删除“类型筛选作用于当前页”文案。证据：保护单定向 **50 passed**、`r0f` **3912 passed** |
| F-117 | R-26 review：OCO 组腿跨页时当前页组不完整，组改价可能只更新半组 | P2 | R-26 尾项 | **CLOSED（DONE/PASS(SIM)，2026-12-02）**：列表支持 `oco_group`，点击 OCO 入口按组读取完整腿、跨页组可改价；非恰好 2 条 ARMED/止损止盈非各一/含策略或旧 trailing/存在不可编辑腿时 fail-closed、不提交半组；`PATCH /oco/{group}` 未变。证据：定向 E2E **25 passed**（drawer 4 + protective/workflow 21） |

> 已 DONE 并移出：F-113（交易时段单测 PASS）、F-115（UserID 长度功能/部署 PASS）；证据见 `git 历史/backend/data/acceptance`。

## 7A. 需求矩阵覆盖闭环缺口（2026-11-14 delta，账本 `requirements/current.md §13`）

> 来源：313 条 `PAGE-ACT` × 需求归属 × 测试证据交叉检查（`current.md §13`）。
> 本节只列待办，不改需求状态；需求状态唯一源仍是 `current.md`。
> **2026-11-15 回写**：R-11.1/2/4/6、R-17.1/2、P2-01 已升级 `VERIFIED_DONE`；**B6 再升级 R-11.3/11.5/R-17.3；B6.5 再升级 R-11.7/11.8、R-02；B7 再升级 R-20/R-21/R-22/R-24 与 R-11.10**（见 `current.md §0.4`）；**B8 仅把 R-23 拆为 R-23.1～R-23.8，父项与子项均 `MISSING`，未实现**；
> 本节 D-09 的 7 项浏览器 FAIL 已全部关闭（S-11 P-07 于 2026-11-26 补文案/E2E）。
> 统计（11-14 快照，动作层未复算）：动作级闭环 **94/313 = 30.0%**；有测试 112/313；有需求归属 154/313；
> 120 条动作只有页面级覆盖；81 条逐动作 GAP；**11-14 为 38 IU 中 29 条无有效测试；B6.5 后 IU 36、B7 后 IU 35；2026-11-22 UI-IU 首轮后 IU 25、二次补证后 IU 22、U-15 + 剩余 F 类补证后 IU 8、W-MA-E 真实后端补证后 IU 7（D-07）**。

| ID | 项 | 状态 | owner | 触发/下一步 | 证据 |
|---|---|---|---|---|---|
| D-01 | 需求→动作映射不全：64 个非完成行中仍有 27 行无任何 ACT；`R-17.2` 已实现两 Tab 但无独立 Tab 动作（§3 已写"无独立 ACT"，§7 仍引用 `SETTLE-ACT-04/09`，两者口径不一致） | OPEN | product | 逐行补 ACT，或明确标注"无页面动作（后端/非交互）"；`R-17.2` 统一为"页面级 / 需新增 Tab 动作" | `current.md §13.2` |
| D-02 | 39 条动作无需求归属：16 条锚点 `—`（`SYMBOL-ACT-11～18`、`BT-ACT-23/24`、`ACCT-ACT-20/21/25～28`），23 条只有内部批次号 | OPEN | product/test | 每条标需求 ID 或"无需求（纯展示/工具）"；`SYMBOL-ACT-11～18` 需用户/product 定性（是否属 R-16/R-18/U-15） | `test-coverage.md §2-5` 锚点列 |
| D-03 | 120 条动作只有页面级覆盖，无逐条测试行：SETTLE 16、PROT 19、DASH 22、USERS 24、SHELL 14、LOGIN/PWD/MARKET/SETUP/NF 31 | OPEN | test | 先补 SETTLE/PROT 逐动作表；未补前不得以页面级 E2E 声称动作覆盖 | `current.md §13.3.2` |
| D-04 | 81 条逐动作 GAP：BT 25、STRATD 27、SYMBOL 13、STRAT 11、ACCT 5 | OPEN | test | 按 `test-coverage.md §8` 排期；P1 优先 strategy-versions / instances-actions / delete-confirm / editor | `current.md §13.3.1` |
| D-05 | `page-actions.md` 编号口径自相矛盾：`BT-ACT-22/23/24` 是 `SYMBOL-ACT-11/12/13` 复用引用却单独编号（违反 §0"复用不重复编号"），独立动作实为 310 | OPEN | product | 统计口径注明 313=310 独立+3 复用，或改回引用格式 | `page-actions.md §0`、`§10` |
| D-06 | 无动作层证据形态（另 `R-17.2` 口径冲突）：`F-80-E`、`U-01`、`P2-03/04/08`、`W-MA-A～D`、`F-80-B`（**R-17.1、R-11.3/11.5 已 VD，移出**；**2026-11-22：U-09/U-14 已 VD，移出；F-11/F-23/F-31/F-32/F-63/F-70/F-97/F-107/F-113 已 VD，移出；F-77 → SUPERSEDED，移出**；**2026-12-04：R-11.12 已 VD（批次 3），移出**；R-11.3/11.5 证据形态 = 页面动作 + 后端接口 + 真实队列任务） | OPEN | product | 补"证据形态"列：页面动作 / 后端接口 / 运行态观测；禁止留空 | `current.md §13.2` |
| D-07 | IU 证据分级（11-14 快照 38 条；2026-11-15 B6.5 后 **36 条**、B7 后 **35 条**；2026-11-22 首轮后 **25 条**、二次补证后 **22 条**、U-15 + 剩余 F 类补证后 **8 条**、**W-MA-E 真实后端补证后 7 条**）：原 GAP 锚点中 **F-22/F-23/F-24/F-25/F-53 已升 VD**；本轮另升 R-17.4/17.5/17.6、U-09/U-12/U-13/U-14、P2-02（共 14 条）；**2026-11-22 再升 U-15 与 F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-97/F-102/F-107/F-109/F-113（13 条），F-77 → SUPERSEDED**；**W-MA-E 由 E2E-MOCK 改真实后端 E2E（`20261122/wma-e`）升 VD**。**2026-11-25 后余 0 条；U-01/U-07、P2-03/P2-04/P2-08 已由 T3-UI-IU 收盘补证升 VD，F-80-B 随 T3-CTP PASS(SIM) 升 VD，W-MA-A/B/C/D 由双账号持仓/重启证据升 VD** | OPEN | test | 余项均需真实长链路/双账号 CTP，离线证据不得升级 | `current.md §9.2`、`20261122/wma-e` |
| D-08 | 状态口径冲突：`U-09`/`U-14`/`F-97` 在本表 §3 记 DONE、`F-11` 在 `product.md` 记 PASS，但矩阵仍 IU；`F-11` 另有 B-012 运行态证据。**2026-11-22：U-09/U-14 已按真实 E2E 升 VD；F-97/F-11 已按 `20261122/f-iu` 真实浏览器/pytest 升 VD，冲突全部解除** | DONE（冲突解除） | product | 无 | `current.md §13.8`、`§0.4`、`backend/data/acceptance/20261122/f-iu/` |
| D-09 | 浏览器闭环发现 7 项用户可见 FAIL：**已关闭**——回测列表/详情分离（R-11.1/2）、时间含年份、成交行→K 线定位（R-11.4）、头部按钮同一行（R-11.6）、分时图空白（U-15 副图）、账号删除确认（S-11 账号侧）、owner 只读（P2-01）、结算两 Tab/总盈亏（R-17.1/2）、回测日期范围（R-11.3）、任务摘要压缩（R-11.5）、结算本人多账号总视图（R-17.3）——**11-15 B6 后 7 项已全部关闭；2026-11-26 用户删除确认文案（S-11 P-07）已补并 E2E 断言，D-09 全部关闭** | DONE（2026-11-26） | product | 无；场景 20「带交易账号用户的真实级联删除」作为非阻塞证据缺口另记 | `current.md §0.4/§8.4`；`frontend/tests/users_view.spec.ts`、`frontend/tests/e2e/users.spec.ts` |

## 5. 完成标准

- 补测项：对应验收标准 PASS + 证据路径写入本表 + product.md 当前阶段更新。
- P2：有明确修复/接受结论；接受则写原因，不再反复讨论。
