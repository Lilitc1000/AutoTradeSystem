> **历史账本声明（2026-11-14）**：本文只保留历史验收事实，不参与当前需求状态；当前状态以 `docs/features/requirements/current.md` 为准。

# 基线验收疑似问题汇总

> 来源：test 角色基线生成/补测回报、ops 巡检。
> **状态口径（唯一）**：`CLOSED`（有证据/已签收）/ `OPEN`（当前真实待办，带 owner+触发）/
> `PARTIAL`（代码/门禁过，真实链路/清场待定）/ `BLOCKED`（外部条件，不判代码失败）/
> `DEFERRED`（非当前 12 场景/B/C1/D 范围，带触发）/ `SUPERSEDED`（被新方案替代，写替代项）/
> `EXEMPT`（书面豁免）。
> 禁止用“待裁决/待修复/待验证”作为唯一状态；旧条目按事实归入上述类别，历史证据不删除。
> 完整基线条目见各 `docs/features/*.md`；本文件只汇总疑似缺陷、环境阻塞与知识文件冲突。
> **active 真相只在 §0 与「关闭账本」维护**；§A/§B 是 2026-11-06 时点清单，状态列已按当前事实归一。

## 当前范围（CURRENT SCOPE，2026-11-12）

> 用途：§A/§B/B-2 的 `OPEN` 不再混同「当前必须做」与「以后做」。本小节是分流的唯一口径，与 §0 active truth 并行、不替代。

- **current gate**：`12 场景（S-01～S-12） + W12-B/C1（当前批次） + W12-D（全量门禁与 12 场景复验） + P0/P1 安全/资金/交易/数据问题`。
- **OPEN 成立条件**（满足其一）：① 阻塞上述 current gate 的场景或批次；② 属于 P0/P1 安全/资金/交易/数据缺陷（即使不在 12 场景内也保留 OPEN，触发写清）。
- **DEFERRED 条件**：非当前 12 场景/批次的 P2、UX/交互打磨、云上部署项、旧技术债、文档修正、外部样例/soak。DEFERRED 只写触发条件，**不判当前失败、不阻塞当前门禁**。
  - 云上 P0（F-100/F-103）在本地/开发环境不阻塞，记 DEFERRED；**云部署前必须升回 OPEN 并完成**。
- **CLOSED**：commit + 定向回归/证据 + 原复现消失 + reviewer 复核，四者齐备。
- **SUPERSEDED**：被新方案替代并写明替代项；不再作为待办。
- **禁止**：把真实链路待清场（B-002/B-006/B-012）或待 reviewer 确认项（F-97～F-99/F-101）写成 DONE/CLOSED；待确认项保持 OPEN 并标「待 reviewer 确认」，不得猜 DONE。
- **当前计数（2026-11-14，D 批 `021a050` 回填后）**：OPEN **2**（F-61 + E-03）/ DEFERRED **36** / PARTIAL **1**（表内仅 F-30；旧计数 7 中另 2 项在表内无法定位，差额待核）/ CLOSED **80** / SUPERSEDED **5**（BLOCKED 仅 B-007/B-008；F-07/F-08/F-12/F-13/F-14/F-22～F-25/F-56 随 D 批复验闭环）。

## 0. 验收基线（active，单一真相源）

- **baseline-id**：`ATS-BASE-20261107-01`
- **commit**：`7210f1d`（W12-B/C1 最终提交；`f5f4d36`/`c374bdd` 为过程提交，不作最终 hash）
- **frozen**：2026-11-07（active 状态持续更新，变更记录见下）
- **active 阶段（2026-11-12）**：
  - **W12-A**：已提交 `6d66773`；S-01/S-02/S-11/S-12 + F-11 PASS，A UI 返工并签收。
  - **W12-B/C1**：最终已提交 `7210f1d`；后端 reviewer、UI、test、**R0 1489 passed**；C1 不依赖开盘。
  - **真实链路直测**：B-002 rb、B-006 CFFEX/INE 实际开/平仓 FILLED；S-05/S-06 rb 止损真实触发、OCO 兄弟撤销、单腿/OCO 改价通过；331 最终 0 仓/0 单/0 保护单，318 active。B-012 双写 3 status/2 fill 捕获 PASS。
  - **探针**：day/protective exit 1 来自旧快照/中断，不是交易失败；f114 今日无效；B-012 正式双写已捕获。
  - **W12-C2**：**DONE**（已提交 `e0cf3d1`；2026-11-11 功能/UI/test PASS）；R-10 默认 30%/90%，策略版本可覆盖，手工单不限制；backend 定向 85、r1a 495 / r1b 392、正式 E2E 8 passed（新增 `strategies-risk.spec.ts`）；ui 复签 5 P1 闭环，P2 D1/D2/D3 仅记录。C2 相关 F 项已随 D 批 `021a050` 闭环（见 v30）。
  - **W12-D（2026-11-12）**：R0 **1661 passed**、R1b **421 passed**；全量 E2E **96 passed**，2 项 `market_quotes`（114/160）后续已 PASS；**F-72 夜盘分时复跑 PASS**（2026-11-12 22:08，1 passed；21:00 时 bars 不足的 TIME-BLOCKED 已解除）。本地遗留修复（UI P2、F-22/23/24/25/28/98/99/101/107、F-07/08/12/13/14/31/32/56/60/P2-07/08/15 等）已随 W12-D 门禁提交 `021a050`（后端）与 `83f3832`（前端）落地。
  - **F-10（2026-11-12，真实 CTP PASS → DONE）**：人工平仓异步任务实现（三表/`POST /api/trading/close-tasks` 202、后台 5 次/30 分钟、任务完全隐藏、持仓表 4 列/后端 `float_pnl`、失败仅 toast、不自动撤单）之外，SimNow 331 实盘仿真完成真实链路：rb2701 开 1 手 @3027 FILLED → 平仓任务 202 → 平仓 FILLED @3025 → 331 持仓 1→0、任务 COMPLETED；重复提交 409 `CLOSE_NOT_AVAILABLE` 无第二笔委托；不自动撤单；清理后 318 active。switch-preflight 修复后 318 有 2 个 BROKER 持仓时返回 2/available=true。F-10 定向 E2E 4 passed、UI 签收 PASS；证据 `backend/data/acceptance/20261112/f10-real-ctp/`、`f10-ui/`、`f10/`。
  - **F-80 行情分源（2026-11-13，已提交 `4dfdb60`）**：`md:last` 改为 TQ-only（仅 `tq_stream` 写）；CTP 写账号+合约级 `md:ctp:last:{account_id}:{contract}`；应用统一经 `QuoteSnapshotReader` 选源，LIVE 无 CTP 即 `quote_unavailable` fail-closed（开仓/保护单/R-10）；SIM TQ 主、CTP 整体兜底。账号 **CTP 服务窗口**改为 `trade_accounts.ctp_session_profile`（`STANDARD`/`SIMNOW_7X24`），**同时门控行情与交易连接**：`SIMNOW_7X24` 两网关都仅 16:00–次日 09:00 服务，窗口外 `md_gateway` pause、`trade_gateway` 不启动/不重连并 INFO 下次开启；`STANDARD` 行情标准时段、交易常连；不按名/前置/env 猜测。migration `b9c0d1e2f3a4` 已执行（rename 自 `a8b9c0d1e2f3` 的列/约束），318 已显式 `SIMNOW_7X24`，20 项 E2E 通过。**reviewer/UI PASS；F-18 13:30 PASS、B-013 16:00 窗口恢复 PASS**。永久口径 `inventory.md §8.8/§8.9`。
  - **B8-F 证据收口（2026-11-18，`20261118/b8f`）**：F-01 真实 API 负路径 8 项 422 + expand hash 一致；F-02 真实回测 rb 15m→3m / 60m→15m / rb+IF 双品种（lookahead/execution PASS、timeline 齐全、next_open 实据）；F-03 LEGACY 启动 422 + supervisor 拒绝/审计/RiskEvent、首 IR SIM RUNNING、真实浏览器 2 passed；F-04 LIVE 启动 422 `EXECUTION_CAPABILITY_UNAVAILABLE`（未启用，需用户书面决定）。结论：R-23.1/23.7/23.8 VD；R-23.2～23.6 PARTIAL；R-25 前端工作区开关转 IU。**证据为真实 API/回测/浏览器，不是提交 hash 或生产 health 替代。**
  - **行情批量/K线性能（2026-11-18，已提交 `75e73a1`/`4a530e5`）**：单 `md.quotes.batch` + 250ms 合并；K 线 1500/750/3000 窗口；`closed`/MANUAL_VIEW 真实证据 `close-1500`；性能 `market-back-lag`（真实收盘 + 注入盘中，点击 746→283ms、返回再点 330→106ms、hover 98→28ms）。真实盘中 tick 未取得记 BLOCKED；返回瞬时长任务 P2-15。
- **规则**：active 状态只在本表维护；backlog 只放未完成/阻塞；变更按实现缺陷/验收标准缺陷/需求变更/UX 摩擦分类，旧项标 `SUPERSEDED`。**本表 `PASS`/`RESOLVED` 与 `DONE` 等价（有证据/已签收）**；PARTIAL/BLOCKED 必须带剩余条件。
- **当前计数（2026-11-14，D 批 `021a050` 回填后）**：本文件 OPEN **2** / DEFERRED **36** / PARTIAL **1**（表内仅 F-30；旧计数差额待核）/ CLOSED **80** / SUPERSEDED **5**；分流口径见「当前范围」小节；B-002/B-006/B-012 已完成；真实链路证据见 `20261111/`、`20261112/`。
- **需求语义**：F-82 PENDING/跳空、F-87 权限语义、F-88/F-89 优先级见 `inventory.md §八`；策略归属/实例绑定账号/受控切换见 `inventory.md §8.6`（本节不重复）。

| 项 | 状态 | 证据/commit | owner | 备注 |
|---|---|---|---|---|
| F-01 平仓方向 | **PASS** | `09e822d`；E2E + review | frontend/test | 原复现消失 |
| F-104 build_intervals | **PASS** | `09e822d`；pytest + review | backend/test | 历史行保留验证 |
| F-88 OI 落盘 | **DONE(PASS)** | B-010 夜盘 21:00–22:09 新写入 1m/5m/15m/60m OI>0；证据 `20261109/f88-f89-night/` | test | 60m 21:00 完整 |
| F-89 forming/完成 bar | **PASS(落盘一致性)** | 10min 583 发布；1m/5m/15m/60m rb/ag final ts 与 Parquet 一致、无缺口 | test | 真实 forming 0 条，转换仍单测 |
| F-82 final/去重/幂等 | **PASS(T3+真实柜台)** | `ce003c1`；`f82-t3-20261107/`；`f82-idempotency-20261107/` | backend/test | 同 key 双发 1 单，第二笔 DUPLICATE_ORDER；需求语义见 inventory §8.1 |
| F-82 PENDING/时段/跳空 | **PASS** | T3 注入 PASS；生产库 `e2f3a4b5c6d7`；备份/迁移证据 | test/ops | 生产 migration 已完成；需求语义见 inventory §8.1 |
| B-014 账号环境/手动单 | **PASS(运行态 SIM)** | 真实 manual_order audit：acct/eff=SIM、live_check=SIM_NOT_REQUIRED | backend/test | LIVE 拒绝无 live 账号，单测覆盖 |
| B-015 SHADOW 移除/BACKTEST | **PASS** | R0 915；migration SHADOW/PAUSED→SIM；前端无 SHADOW | backend/test | — |
| B-016 绑定/受控切换 | **PASS(核心+实际切换)** | 318 pending→preflight 331→实际 active 331→恢复 318；318 中断约 17s，最终 0 单/0 仓 | backend/test | 旧账号真实持仓提示未造仓 |
| F-115 CTP UserID 长度 / AuthCode 必填 | **PASS(功能/部署)** | R1a 392；隔离 API 422 脱敏；前端 12 E2E；生产 318 恢复 | backend/frontend/test/ops | AuthCode 新建必填；warning 两条保留（升级 2.1.8 无效） |
| F-95 最后管理员并发 | **PASS** | `pg_advisory_xact_lock` + 锁内计数；并发 disable/demote/delete 均 1 成功/1 拒绝；旧代码可复现 | backend/test | 29 passed；r1a 402 |
| F-81 backfill 路径/失败判定 | **PASS** | cwd parents[2]、失败/timeout exit 非 0；18:42 maintenance 自动回填 81/81 活跃品种 | backend/test | 5 个 NO_SOURCE 长期停更 |
| F-91 only-today 夜盘 | **PASS** | 交易日窗口 + only_today ≥600 根；maintenance 自动补 11-09，长夜盘覆盖 | backend/test | — |
| F-92 昨结算 VWAP | **DONE(PASS 单元)** | 前一自然日 21:00–15:15；夜盘/国债 15:15 测试 | backend/test | 运行态对比非当前阻塞 |
| F-93 verify_data NaN/缺列 | **PASS** | 缺列/NaN/全 null 入 Report；day 覆盖/聚合跳变/allowlist 门禁完成 | backend/test | known=9 |
| F-105 TDX/ExHq contract 格式 | **PASS** | 写入小写、L8 保留、is_contract_of 兼容；重建后验证 | backend/test | 历史大小写精确比较列 P2-12 |
| F-90 backfill 缺口基准 | **PASS** | 交易日历+全量 1m 最大 ts+stale guard；maintenance 模拟验证 | backend/test | 节假日 fail-closed 可 override |
| F-94 换月映射刷新 | **PASS(自动化)** | TQ 映射 86 品种/最新 11-10；ExHq 增量 948→952；validated 952；维护状态透传 | backend/ops/test | PF/PX 11-09 price_mismatch 记 unverified |
| F-113 交易时段 | **PASS** | NO_NIGHT 移除 CY/rr；国债 15:15；14 单测/86 vitest | frontend/test | 后端 has_night 由数据驱动 |
| F-96 ensure_env 凭据保留 | **PASS** | 合并保留未知键/值/CRLF；合法 Fernet key；非法存量 key 非零警告；22 passed | backend/test | 备份 0600/保留 5 |
| F-106 seed 弱口令守卫 | **PASS** | 无默认口令；e2e_ 前缀/强口令/显式库授权；37+ tests；E2E 12 | backend/test | 指定账号 W3 清理 |
| F-108 migration downgrade | **PASS** | 有数据默认拒绝、blocked audit、双开关+备份确认、空库可降级；6 迁移测试 | backend/test | r1a 含迁移测试 |
| B-009 TTS 1009 | **RESOLVED(探针级)** | `/tmp/opencode/tts-test/evidence-1009-20261107-054019/` | test | 探针级 RESOLVED；TTS 仅测试 |
| G-04a TTS test-only profile | **PASS** | `e45fcaa`（历史提交，不在当前 HEAD 祖先链）；构建/登录/隔离验证 | ops | G-04 A/B 已 DONE（`12f04d2`）；R1 caplog 假红已修（`5ecf89f`）；C 依赖 NSight/TTS，D 待 W-MA-F（唯一账本 `backlog.md §6`） |
| F-114 CTP 认证失败自愈 | **DONE/PASS** | 15:53 认证失败→15:55 自动重建 epoch；2026-11-13 16:00 窗口恢复 trade 对账通过、md tick 恢复 | backend/test | B-013 窗口边界 PASS |
| F-78 SSE 前缀 | **PASS** | 浏览器 EventSource 真实 tick 1.76s；channel=md.tick.rb 无前缀；B-012 补测 tick 174ms/裸频道 0 | backend/test | 前端信号接线已补；真实 signal.outcome PASS（探针 18:12）；真实成交/订单已由 B-002/B-006 复核（`7210f1d`） |
| F-87 权限撤销运行态 | **PASS** | 禁用/关 live/出口拒绝/审计/PENDING + 真实 no-op worker：149ms STOPPED、446ms 进程消失 | backend/test | bwrap defunct P2；有 PENDING 的真实禁用路径仍 N/A |
| F-11 SSE 跨用户越权 | **PASS** | 作用域频道 + 双写；未登录 401、越权 404、全局交易频道 400；双用户/真实 Redis 隔离 37+150 tests；331 实盘 `trade.fill.acct` 2 条 PASS | backend/frontend/test | 真实双写已验证；真实成交/订单已由 B-002/B-006 复核（`7210f1d`） |
| F-71 最高/最低空 | **PASS** | TQSDK `highest/lowest/average` 映射修正；真实 Redis ag `high=12762 low=12609 avg=12687` | backend/test | F-80 已改为 `md:last` TQ-only（已提交 `4dfdb60`） |
| F-72 夜盘分时左侧 | **PASS** | 21:00 起 1m bars 填充 + tick 接续；S-02 E2E/截图 | frontend/test | 跨零点 02:30 未单独回放 |
| R-20 策略归属/实例绑定 active 账号 | **DONE（已实现并验收）** | 用户决策 2026-11-08；实现 `ce1d9eb`；B-015/B-016 PASS；需求 `inventory.md §8.6` | backend/test | 策略/版本/回测归属用户、回测不要求账号；实例绑定 active 账号、受控切换；SHADOW 用户入口删除、内部 BACKTEST；PENDING 显示“待执行信号”；无账号允许创建 STOPPED、启动拒绝，回测不受限；D-16 其余按推荐，详见 `inventory.md §8.6` |
| R-21 账号 environment 不可变 | **DONE（已实现并验收）** | 用户决策 2026-11-08；B-014/B-016 PASS；需求 `inventory.md §8.3.1` | backend/test | 创建时确定、创建后不可改；owner 仅创建时选择；误标仅 admin 在无绑定实例时纠正并审计；有绑定实例拒绝；绑定实例不会因环境编辑产生 SIM→LIVE。旧 D-87-10=A 双向编辑口径已由本项取代，实现以代码为准 |
| W12-B 交易包（S-03～S-07） | **DONE** | `7210f1d`；B-002/B-006 CFFEX+INE 实盘 SIM 开平、保护单止损触发/OCO、B-012 双写 | backend/frontend/test | 331 最终 0 仓；B-012 双写 3 status/2 fill |
| W12-C1 回测/结算（S-09/S-10） | **DONE** | `7210f1d`；C1 前端 E2E 7/7、旧回测 1/1、R0 1489 | backend/frontend/test | B-007 专有格式仍 BLOCKED |
| W12-C2 策略/版本/启停 + R-10（S-08） | **DONE** | 已提交 `e0cf3d1`；功能/UI/test PASS；backend 定向 85、r1a 495 / r1b 392、正式 E2E 8 passed（新增 `strategies-risk.spec.ts`）；R-10 默认 30%/90%、策略版本可覆盖、手工单不限制 | backend/frontend/ui/test | D 批复验；P2 D1/D2/D3 仅记录 |
| W12-D 全量门禁 + 12 场景复验 | **DONE（门禁）** | 已提交 `021a050`（后端门禁与 F-10）＋`83f3832`（前端总览/F-03）；R0 1661 passed、R1b 421 passed；全量 E2E 96 passed；2 项 `market_quotes` 非交易时段 BLOCKED（后续 114/160 已 PASS）；F-72 夜盘分时 2026-11-12 22:08 复跑 **PASS**（1 passed，TIME-BLOCKED 解除），D 批无已知 E2E 失败 | test/frontend/backend | F-10 真实 CTP 已 PASS（见下行）；F-03 已提交（见下行） |
| F-10 人工平仓异步任务 | **DONE** | 三表/202 API、5 次/30 分钟、任务隐藏、持仓 4 列/后端浮盈、失败 toast、不自动撤单、定向 E2E 4 passed；**真实 CTP PASS**：331 rb2701 开 1 手 @3027 FILLED → 平仓 202 → FILLED @3025，持仓 1→0、任务 COMPLETED，重复提交 409 `CLOSE_NOT_AVAILABLE` 无第二笔委托，清理后 318 active；switch-preflight 修复后 318 两持仓返回 2/available=true；UI 签收 PASS | backend/frontend/test | 证据 `20261112/f10-real-ctp/`、`f10-ui/`、`f10/` |

### 影响矩阵（后续变更按此重跑）

| 改动文件/面 | 模块 | 验收项 | 回归 |
|---|---|---|---|
| `frontend/src/components/OrderPanel.vue`、`lib/order.ts` | 下单/平仓 | F-01、S-04 | 前端单测 + 定向 E2E |
| `tq_stream.py`、`build_intervals.py` | 行情/落盘 | F-88/F-89/F-104 | pytest + R1 + 运行态抽查 |
| `strategy_runtime.py`、`strategy_core.py`、`signal_pipeline.py` | 策略/PENDING | F-82 A1-3/6 | R0/R1 + 注入 bar T3 |
| `strategy_service.py`、`accounts.py`（activate）、`StrategiesView.vue`、`AccountsView.vue` | 策略归属/实例绑定账号/受控切换 | R-20、B-015、B-016 | 归属 pytest + 无账号/切换/停止 PENDING E2E |
| `trade_gateway.py`、`order_projection.py`、`execution.py` | 出口/幂等/对账 | F-82 A1-4 | R0/R1 + 柜台委托数 T3 |
| `trading_sessions.py` | 时段 | F-82 A1-6a | 单测 + 边界注入 |
| `migrations/`（pending/gap） | DB | F-82 A1-6b/6c | MIG + 测试库 upgrade/downgrade |
| `.devcontainer/openctp-test*`、CTP 诊断 | 测试基建/CTP | B-009/G-04 | TTS 登录/1 手探针 |

### 变更记录

| 版本 | 日期 | 类型 | 影响项 | 处理 | 重验 |
|---|---|---|---|---|---|
| v32 | 2026-11-18 | B8-F 证据收口 + 行情性能回写 | R-23.1～R-23.8/R-25/F-80 | `20261118/b8f`：R-23.1/23.7/23.8 VD、R-23.2～23.6 PARTIAL、R-25 转 IU；F-04 LIVE 未启用 BLOCKED；行情 `75e73a1`/`4a530e5` 记录 batch/K线窗口/closed/MANUAL_VIEW，真实盘中 tick BLOCKED | 仅文档回填；未改代码/DB/容器、未 commit |
| v1 | 2026-11-07 | 基线冻结 | A1/F-82/TTS/CTP | 记录 active 与影响矩阵 | 见上表 |
| v2 | 2026-11-07 | T3 注入验收 | F-82/F-88/F-89 | 复用 R0/R1；新增隔离注入证据；真实性/生产 migration 保留 BLOCKED | F-82 注入 PASS；其他见上表 |
| v3 | 2026-11-07 | 真实柜台+migration | F-82 | TTS 7x24 同 key 双发；生产 DB 备份后升级 head | F-82 PASS/CLOSED；F-88/F-89 DEFERRED |
| v4 | 2026-11-08 | 代码批次 B | F-114/F-78/F-87 | 三层权限/SSE/CTP 修复；R0 867 | 代码完成，待真实运行态 |
| v5 | 2026-11-08 | 状态一致性/需求固化 | F-87/F-78/F-88/F-89/B-009 | 关闭账本与 §0 对齐；F-88/F-89 统一 DEFERRED；B-009 改 RESOLVED；需求语义移入 inventory §八；product/inventory/backlog 去重 | 未新增代码；复验仍待 B-010～B-013 |
| v6 | 2026-11-08 | 用户决策固化 | F-87/F-82 | 手动单定 **B 按账号环境区分**（账号模式待 architect/B-014）；**D-82-3 接受 ≤30s**（只影响 PENDING 创建时机）；确立“收到决策即替换 active 行/删除过期待办，不追加状态”的维护规则；product/inventory/backlog/baseline 四处同源替换 | F-87 仍 FIXED_PENDING_VERIFY（待 B 实现+运行态）；F-82 仍 PASS |
| v7 | 2026-11-08 | 用户决策固化（需求变更） | 策略/回测归属、实例模式与账号绑定、PENDING 术语 | 需求与验收固化到 `inventory.md §8.6`；任务 `backlog.md` B-015/B-016；product 更新偏好/阶段/架构决策；§8.2 F-87 “实盘/仿真”改按**绑定账号环境**判定；SHADOW 用户入口与 `ShadowEngine`/`run_shadow` 列入删除，内部回测模式 BACKTEST（保留 BacktestBroker） | 未新增代码；待 architect 设计 + 实现后按 §8.6 E2E/pytest 复验 |
| v8 | 2026-11-08 | 用户决策补充（D-16） | R-20/B-015/B-016 | D-16-3=A 无账号允许创建 STOPPED、启动拒绝，回测不受限；D-16-1/2/4/5/6/7/8/9 按推荐；需求与验收更新见 `inventory.md §8.6`（本节不重复） | 未新增代码；待 architect 设计 + 实现后复验 |
| v9 | 2026-11-08 | 用户决策固化（需求变更） | R-21/B-014/B-016 | 账号 `environment` 创建后不可变，owner 仅创建时选择；误标仅 admin 在无任何绑定实例时纠正并审计；有绑定实例拒绝，绑定实例不会因环境编辑产生 SIM→LIVE；新增 `inventory.md §8.3.1`，`§8.6` 补第 9 点/验收 12，product/backlog 同源替换（旧 D-87-10=A 双向编辑口径作废）；设计页 §2A 待 architect 修订 | 未新增代码；待 B-014/B-016 实现后按 §8.3.1 pytest + E2E 复验 |
| v10 | 2026-11-09 | 用户确认 + 补测 | R-10/B-012/F-78 | R-10 纳入 12 场景批次 C2；B-012 tick/无前缀 PASS、信号 FAIL（`startStream` 未调用）；批次计划见原 `wave-12-scene.md`（已收口删除，git 历史保留） | 待批次 A 修复信号后复验 |
| v11 | 2026-11-10 | W12-A 门禁 | F-11/F-71/F-72/S-01/S-02/S-11/S-12/B-012 | A 代码门禁 PASS；F-11/F-71/F-72 PASS；C05 并发租约迁移 head `c0a1b2c3d4e5`；B-012 真实事件 BLOCKED | 真实柜台/成交/信号待外部条件；下一步 B/C1 |
| v12 | 2026-11-10 | 探针 + UI 追溯 | B-001/C05/B-002/B-006/双写/signal/A-UI | B-001/C05 PASS；双写 PASS；signal PASS（复用 318、无假账号）；B-002/B-006 实际成交但探针误判/待平仓；UI 发现 S-12 弹窗错误 P1 | 明早 331 pre_cleanup/复测；A UI 返工后复验 |
| v13 | 2026-11-10 | A UI 返工签收 | S-01/S-02/S-11/S-12 | UsersView 4 弹窗内错误/提交锁；侧栏 P1；分时平盘灰；改单确认；挂单 loading；ui 签收 + test 复验 PASS | F-72 外部 tick BLOCKED；账号删除/列表行/admin 切换移出 A |
| v14 | 2026-11-11 | B/C1 代码门禁 | S-03..S-10 / C07–C21 / 保护单只读锁 | B/C1 后端 reviewer、UI、test、R0 1483 通过；探针审查修 13 项；331 三仓待清 | B/C1 代码门禁过；最终 hash `7210f1d`、R0 1489 见 v18 |
| v15 | 2026-11-11 | 状态账本归一 | 全表 F/E/K | 统一六类状态并补 owner/触发；§0 只留 active truth；旧“待裁决”按事实归入 CLOSED/PARTIAL/SUPERSEDED/DEFERRED/OPEN；移出已 DONE 条目（证据保留 git）；补 W12-B/C1 当前状态 | 未改代码；B/C1 仍待清场与提交 |
| v16 | 2026-11-11 | 范围分流 | §A/§B/B-2 的 OPEN + C/D 同类 | 新增「当前范围」小节定义 current gate（12 场景 + B/C1/D + P0/P1 安全/资金/交易/数据）；非当前 P2/UX/云上/旧技术债/文档修正共 44 条移 DEFERRED 并写触发；OPEN 29 保留当前阻塞；F-97～F-99/F-101 保持 OPEN 标「待 reviewer 确认」；B-002/B-006/B-012 未关闭 | 未改代码、未 commit；计数见 §0 |
| v17 | 2026-11-11 | B/C1 真实直测 | B-002/B-006/S-05/S-06 | rb/IF/sc 实际开平仓 FILLED；保护单止损触发、OCO 撤销/改价通过；B-012 双写 PASS；331 清场 0；trade_diff 修复 | 最终提交 `7210f1d`（过程 `f5f4d36`）；INE/CFFEX 均完成 |
| v18 | 2026-11-12 | C2 功能门禁 + 账本归一 | S-08/R-10/B/C1 hash/R0 | C2 功能/UI/test PASS 但工作区未提交；R-10 默认 30%/90%、策略版本可覆盖、手工单不限制；backend 定向 85、r1a 495 / r1b 392、正式 E2E 8 passed；B/C1 最终 hash 校正为 `7210f1d`、R0 1489；14 项 B/C1 相关 PARTIAL 转 CLOSED，7 项 C2 相关 OPEN 转 PARTIAL | 未改代码、未 commit；C2 仍待提交 + D 批复验 |
| v19 | 2026-11-12 | C2 提交确认 | S-08/R-10/W12-C2 状态 | C2 代码已提交 `e0cf3d1`（`feat(trading): 完成12场景C2策略与保证金风控`）；W12-C2 全账本状态 PARTIAL → DONE；C2 相关 F 项保留 PARTIAL，仅指 D 批复验，不阻塞 C2 批次完成 | 未改代码、未 commit；D 批当时未开始（后续见 v20/W12-D） |
| v20 | 2026-11-12 | W12-D 门禁 + F-10 账本 | W12-D/F-09/F-10 | W12-D R0 1661、R1b 421、E2E 96 passed（2 项行情非交易时段 BLOCKED）；F-10 人工平仓异步任务实现并定向 E2E 4 passed，状态 OPEN→PARTIAL（真实 CTP 待验）；F-09 按 B 口径实现，OPEN→PARTIAL；F-10 设计页永久规则沉淀到 `system-trading.md`/`inventory.md §8.7`/`backlog.md` 后删除 | 未改代码、未 commit；剩余 BLOCKED 见 backlog |
| v21 | 2026-11-12 | F-10 真实 CTP PASS | F-10/W12-D/F-72 | F-10 PARTIAL→DONE（≈CLOSED）：SimNow 331 rb2701 开 1 手 @3027 FILLED → `close-tasks` 202 → 平仓 FILLED @3025，持仓 1→0、任务 COMPLETED，重复提交 409 `CLOSE_NOT_AVAILABLE` 无第二笔委托，不自动撤单，清理后 318 active；switch-preflight 修复后 318 两持仓返回 2/available=true；定向 E2E 4 passed、UI 签收 PASS。计数 PARTIAL 12→11、CLOSED 43→44；W12-D 两项 `market_quotes`（114/160）已 PASS，F-72 复跑 TIME-BLOCKED（21:00 bars 不足，不判失败，待 23:00/数据充足复跑） | 仅文档回填、未改代码/DB/容器、未 commit |
| v22 | 2026-11-12 | 总览持仓只读 + F-03 修复（工作区） | F-02/F-03/S-04 | 总览持仓表移除行内平仓/操作列，4 列只读，点击行进入详情；平仓只在详情页 `OrderPanel`（F-10 异步不变）。F-03：平仓按实际持仓合约（`heldContractsOf`/`closeContracts`），多合约可显式选择、确认时固定；开仓仍按行情合约；不显示可平量数字。`vue-tsc` 通过、全量 Vitest 250 passed、定向 E2E 15 passed；证据 `backend/data/acceptance/20261112/dashboard-no-inline-close/`。F-03 保持 OPEN（工作区已修、**未提交**），不计 CLOSED/DONE | 仅文档回填、未改代码/DB/容器、未 commit |
| v23 | 2026-11-12 | W12-D 复跑收口 + F-03 提交 | F-72/F-03/W12-D | F-72 夜盘分时于 22:08 复跑 **PASS**（1 passed），21:00 bars 不足的 TIME-BLOCKED 解除；W12-D 无已知 E2E 失败，`market_quotes` 114/160 已 PASS。F-03 提交 `83f3832`（总览只读 4 列、无行内平仓、点击行进详情；详情页按持仓合约平仓、多合约可选、确认固定；开仓不变），状态 OPEN→CLOSED/DONE；W12-D 遗留修复已随 `021a050`（后端）/`83f3832`（前端）提交。计数 OPEN 20→19、CLOSED 44→45 | 仅文档回填、未改代码/DB/容器、未 commit |
| v27 | 2026-11-13 | D 批复验收口 | F-97/F-98/F-99/F-101/F-102/F-53/F-54/F-31/F-32/F-28/F-15/F-60 | F-98/F-99/F-31/F-32/F-60 PASS；F-97/F-28 补前端来源与角色测试；F-101/F-102 补竞态/双击测试；F-53 实例 DELETE+日志清理；F-54 沙箱 TZ 修复；F-15 worker 重启加载；R0 1873 passed；计数 OPEN 18→8、PARTIAL 10→8、CLOSED 48→60 | 仅文档回填；代码已随 `4dfdb60` + D 批修复 |
| v26 | 2026-11-13 | F-80/B-013/F-18 提交与窗口复验收口 | F-80/F-114/F-18 | F-80 已提交 `4dfdb60`，reviewer/UI PASS；F-18 13:30 E2E PASS；B-013 16:00 窗口恢复 PASS（trade 自动重建/对账，md 恢复 CTP tick）；F-114/E-04 关闭，计数 OPEN 19→18、PARTIAL 12→10、CLOSED 45→48 | 仅文档回填；无代码/DB/容器改动 |
| v25 | 2026-11-13 | 账号字段正式定名 `ctp_session_profile` 并扩展为行情+交易服务窗口 | F-80/F-18/F-71 | 全仓 docs 将账号窗口字段统一为 `ctp_session_profile`；语义从单一行情连接门控升级为 CTP 服务窗口：`SIMNOW_7X24` 同时门控 md_gateway/trade_gateway，两网关都仅 16:00–次日 09:00，窗口外 trade 不启动/不重连并 INFO 下次开启；`STANDARD` 行情标准时段、交易常连；migration `b9c0d1e2f3a4` 已执行，318=`SIMNOW_7X24`，20 E2E 通过；同步更新巡检 SQL/日志、测试路径与限制 | 仅文档更新、未改代码/DB/容器、未 commit |
| v24 | 2026-11-13 | F-80 分源与账号 CTP 服务窗口文档回填 | F-80/F-18/F-71 | F-80 临时设计页永久口径沉淀到 `inventory.md §8.8/§8.9`；`md:last` TQ-only、CTP 账号+合约键、`QuoteSnapshotReader` 选源与 `quote_unavailable` fail-closed、单账号会话限制；账号窗口 `ctp_session_profile`（STANDARD/SIMNOW_7X24，migration `b9c0d1e2f3a4` 已执行，318 已显式 7x24）；F-80 OPEN→PARTIAL（**reviewer 严重项修复中，未 commit**）；F-18 DEFERRED→OPEN（13:30 复验） | 仅文档回填、未改代码/DB/容器、未 commit |
| v29 | 2026-11-13 | UX/P2/文档债收口 | U-10/U-11/U-12/U-13/U-14/K-05/K-09/F-48 | U-10 空态/计数、U-11 删除按钮/标题、U-12～U-14 中文状态补回归断言；K-05 lifecycle 代码文案、K-09/F-48 market hint 修正；计数 DEFERRED 38→36、CLOSED 68→70 | 仅 UX/文档/文案；未改 DB/容器 |
| v28 | 2026-11-13 | K 系列文档收口（逐项对代码事实） | K-01/K-03～K-09、F-09、F-48 | K-01/03/04/05/06/07/08 **CLOSED**：`ops.md`（reconcile 120s vs 180s、lifecycle min1）、`backend.md`（tq_stream 33×4 周期、maintenance 交易日判定、对账 F-09=B、K-06 docstring 已同步）、`ui.md`（新增布局/紧凑模式事实小节）按代码修正。**K-04 原结论已过期**：代码自 `2e162f2`（2026-11-09）起先 `is_trading_day`，非交易日跳过。K-05 残留 `lifecycle.py` docstring/argparse 旧文案为代码注释债（owner=backend）；K-09/F-48 行号 338→461、代码 hint 未改，保持 DEFERRED；F-09 由 PARTIAL→CLOSED（`reduce_only` 门控 + 单测 + F-10 真实 CTP） | 仅文档修改，未改代码/DB/容器、未 commit；计数 OPEN 8 / DEFERRED 38 / PARTIAL 7 / CLOSED 68 |
| v30 | 2026-11-14 | D 批提交事实回填（文档核对） | F-07/F-08/F-12/F-13/F-14/F-22～F-25/F-56 | 逐项对代码与 `021a050` 提交验证：保护单自动审计、损坏快照显式不可用、tq 凭据写 admin、bootstrap ≥8+advisory lock、鉴权/账号审计、strategies 刷新/竞态/按钮/版本代码、CSV 多空别名均已落地并有定向测试；6 项 OPEN + 4 项 PARTIAL → CLOSED。计数 UPDATE OPEN 8→2、PARTIAL 7→1（表内枚举）、CLOSED 70→80；F-30 保持 PARTIAL | 仅 docs 修改，未改代码/DB/容器、未 commit |
| v31 | 2026-11-14 | G-03/G-04 状态回填 + 文档去重 + hash 校验 | G-03/G-04/U-15 | G-03 → **PARTIAL**：`9a40762` 代码/离线 DONE（按 (symbol, interval) 批量 append final、启动从 Parquet 最后 row group 恢复水位并回补 pause/重启缺口、`ATS_TICK_FORMING` 秒级 1m forming；旧 `depthLevels` 死导出已随 `4dfdb60` 改为生产字段 `depth_levels`），剩余周一真实 TQ pause/restart/86 验证。G-04 → **PARTIAL**：A/B DONE（`12f04d2` R1 清单 + `tests/support/replay.py`）；R1 caplog 8 假红已修（`5ecf89f`，r1 1413 passed / 0 failed、r1c 238 passed）；C 依赖 NSight/TTS、D 待 W-MA-F。U-15 规则唯一维护在 `docs/agents/ui.md`，backlog/global-shell/baseline-plan 只引用不复述。<br>**文档 hash 校验**（`git merge-base --is-ancestor`）：`9a40762`/`b43a313`/`12f04d2`/`5ecf89f`/`2a15cb7`/`ecd9e0b` 等均在当前 HEAD 祖先链；`f5f4d36`/`c374bdd` 为已标注过程提交，`09e822d`/`ce003c1`/`e45fcaa` 为历史提交，均**不在当前 HEAD 祖先链**（语义不变，当前账本以 `7210f1d`/`9a40762` 为准）；`a8b9c0d1e2f3` 等为 migration revision id，非 commit hash，不参与校验 | 仅 docs 修改，未改代码/DB/容器、未 commit；计数不变（G 项不在 F 计数表内） |

## A. 高优先级（资金 / 权限 / 数据）

| ID | 来源 | 现象与影响 | 证据 | 状态 |
|---|---|---|---|---|
| F-01 | market-symbol | 详情页“平仓”固定 `direction=SHORT, offset=CLOSE`，只平多；空头持仓在本页无平仓入口。**用户已明确认定为严重 BUG** | `OrderPanel.vue:262-269`、`lib/order.ts:86-88` | CLOSED(A1 修复；commit 见 git log) |
| F-02 | dashboard | 持仓行“平仓”无二次确认，单击立即市价平整行持仓；与详情页确认弹窗不一致 | `HomeView.vue:161-198` | CLOSED(W12-B S-04 已提交 `7210f1d`；E2E) |
| F-03 | market-symbol | 合约优先用行情 `contract`，持仓合约与主力不一致时按行情合约计算可平量（可能为 0），平仓打到错误合约 | `backend/data/acceptance/20261112/dashboard-no-inline-close/`、commit `83f3832` | CLOSED(commit `83f3832`；平仓按实际持仓合约 `heldContractsOf`/`closeContracts`，多合约可显式选择、确认时固定，开仓仍按行情合约，不显示可平量数字；总览只读、无行内平仓；`vue-tsc` 通过 + 全量 Vitest 250 passed + 定向 E2E 15 passed) |
| F-04 | accounts | 删除交易账号无二次确认；级联删除保护单，并把 orders/trades 的 `account_id` 置空，审计断链 | `AccountsView.vue:170-179`、`models.py:199-201,254-256,428-430` | DEFERRED(owner=frontend；非当前 12 场景；账号删除二次确认属 UI 债；触发=账号管理 UI 债/审计整改批次) |
| F-05 | users | 删除用户会级联删除其全部交易账号与保护单；普通用户因此看不到自己的历史成交/订单 | `UsersView.vue:198-208`、`models.py:509-511,425-429`、`trading.py:316-345` | DEFERRED(owner=product/backend；删除用户级联语义；触发=账号/用户生命周期需求立项，非当前阻塞) |
| F-06 | protective-orders | 创建保护单不校验合约是否存在、是否有对应持仓、数量是否超过持仓；可能创建“看起来有保护但不可执行”的单 | `protective_order_service.py:110-190` | CLOSED(W12-B C07 无持仓 409；已提交 `7210f1d`) |
| F-07 | protective-orders | 保护单自动状态变更（ARMED→TRIGGERED、OCO 兄弟 CANCELLED、FILLED/REJECTED、rearm）不写 `audit_log` | `protective_order_service.py`（`claim_triggered`/`mark_triggered_result`/`rearm_protective`）、`trade_gateway.py` | CLOSED(D 批 `021a050`：触发/OCO 取消/FILLED/REJECTED/rearm 同事务写 `audit_log`；`tests/application/test_protective_order_status_audit.py` 覆盖) |
| F-08 | system-trading | Redis broker 快照 JSON 损坏时接口返回 `source=BROKER, positions=[]`，可能把“快照损坏”显示成“无持仓” | `trading.py:339-355`、`broker_snapshot.py` | CLOSED(D 批 `021a050`：损坏快照返回 `broker_available=false` + `error=corrupt_snapshot`，不再伪装空持仓；`tests/processes/test_trading_router.py` 覆盖) |
| F-09 | system-trading | 对账失败阻断所有经 router 的新报单（含旧端点普通平仓），与 backend.md“只阻断新开仓、不阻断保护单/只减仓”摘要不一致 | `trade_gateway.py` `_AccountRouter._session_for(reduce_only=...)`、`tests/processes/test_trade_gateway.py:657,676`、`tests/processes/test_order_cancel.py:499`、`manual_close_runner.py`、`docs/agents/backend.md` | CLOSED（F-09 决策 B 已实现且文档统一：`reconciled=False` 只阻断新开仓/非减仓；只减仓在 `resync_complete` 后放行，resync 未完成仍拒；保护单/F-10 任务绕过 router 只减仓放行；单测覆盖 + F-10 真实 CTP 只减仓路径 PASS；K-07 已收口） |
| F-10 | system-trading | 人工平仓旧端点逐笔 `publish_order_command` 无事务/补偿；用户路径已改为 `close-tasks` 持久任务（202） | `manual_order.py`、`close_tasks.py`、`manual_close_service.py`、`manual_close_runner.py` | CLOSED(DONE：UI/任务/定向 E2E PASS + **真实 CTP PASS** 2026-11-12：331 rb2701 开 1 手 @3027 → 平仓 FILLED @3025，持仓 1→0/任务 COMPLETED，重复提交 409 无第二笔委托；旧端点保留兼容) |
| F-11 | system-account-ops | `/api/stream` 只校验频道前缀，不按 owner/account 过滤；普通用户可收到他人成交、订单状态和策略信号（疑似 P1 越权读取） | `stream.py:44-83`、`bus.py:65-78`、`stores/trading.ts:83-93` | CLOSED(W12-A PASS；作用域频道+双写) |
| F-12 | system-account-ops | `POST /api/preferences/tq-credentials` 只要求登录，任意用户可改写全局 TQ 凭据（疑似 P1 越权写） | `preferences.py:157-175` | CLOSED(D 批 `021a050`：写接口要求 admin，普通用户 403；`tests/processes/test_preferences_router.py` 覆盖) |
| F-13 | system-account-ops | 首启 bootstrap 后端只校验密码 ≥1（前端 ≥8）；先 count 再插入、无锁，零用户窗口并发可建多个管理员 | `router/auth.py:52-63,176-201` | CLOSED(D 批 `021a050`：bootstrap 密码 8–128 + `pg_advisory_xact_lock` 同事务计数/插入；`tests/processes/test_auth_router.py` 覆盖；与 F-107 同源) |
| F-14 | system-account-ops | 登录/登出/bootstrap/自助改密/账号 CRUD 不写 `audit_log`，账号变更不可追溯 | `router/auth.py:135-283`、`account_service.py` | CLOSED(D 批 `021a050`：bootstrap/登录成功与失败/登出/自助改密/账号 CRUD 写 `audit_log`；`test_auth_router.py`、`test_account_switch.py` 覆盖) |
| F-15 | system-data-strategy | 回测任务可能永久卡 PENDING：BRPOP 后崩溃或 create_run 与 enqueue 非原子；恢复只扫 RUNNING | `backtest_worker.py:45-60`、`backtest_service.py:353-384`、`router/backtest.py:89-99` | CLOSED/DONE：D 批复验 5+2 passed；backtest_worker 已重启加载新代码 |

## B. 中优先级（数据 / 回测 / 展示 / UX）

| ID | 来源 | 现象与影响 | 证据 | 状态 |
|---|---|---|---|---|
| F-16 | system-data-strategy | 回测沙箱 `memory_mb=2048`，策略实例默认 512MB；容量规划口径不一致 | `backtest_service.py:540`、`sandbox.py:47` | DEFERRED(owner=backend；沙箱内存口径属旧技术债；触发=沙箱容量规划复核) |
| F-17 | system-data-strategy | 策略实例 `RLIMIT_CPU=1800s` 是累计 CPU 时间，长期运行实例可能被内核终止；B-004 soak 未跑无法证明 | `sandbox.py:47` | DEFERRED(owner=test/backend；触发=B-005 综合 soak，非当前阻塞) |
| F-18 | market | 行情列表 5s 轮询写入 `quotes`，卡片只渲染日线 `last_close/change_pct`；盘中价格/涨跌幅不是实时 | `MarketView.vue`、`stores/market.ts`、`market.md` | CLOSED/DONE：2026-11-13 13:30 F-18 E2E PASS，列表中实时价不回退日线 |
| F-19 | market | 品种列表加载失败与搜索无命中共用“未找到匹配品种”，无重试入口；quotes 轮询失败 catch 为空 | `MarketView.vue:99-101`、`stores/market.ts:50-52` | DEFERRED(owner=frontend；UX/空态；触发=行情列表体验批次) |
| F-20 | system-data-strategy | `verify_data` 不检查 `ts > now`，12 品种未来时间戳不会被报出；maintenance 只记录 verify_data 末 3 行 | `verify_data.py:115-155`、`maintenance.py:44-47` | DEFERRED(owner=backend；数据校验增强；E-05 已复核 future=0；触发=数据校验批次) |
| F-21 | system-data-strategy | lifecycle 清理的是 `data/bars/min1`，不是 `1m` 主历史；ops.md 的磁盘清理预期不成立 | `maintenance.py:82` | DEFERRED(owner=ops/backend；旧技术债，见 K-05；触发=lifecycle 清理路径修正批次) |
| F-22 | strategies | “刷新”只刷新列表，不重拉当前详情/实例；实例状态变更后页面长期陈旧 | `StrategiesView.vue` | CLOSED(D 批 `021a050`：刷新重拉详情/实例；W12-D 门禁覆盖) |
| F-23 | strategies | 切换策略无 loading/请求序号，旧响应可能覆盖后选中的详情 | `StrategiesView.vue` | CLOSED(D 批 `021a050`：切换策略请求序号防旧响应覆盖) |
| F-24 | strategies | `busyInstance` 非空时其他实例按钮未禁用，点击静默 return，用户以为按钮失效 | `StrategiesView.vue` | CLOSED(D 批 `021a050`：busyInstance 期间其他实例按钮禁用) |
| F-25 | strategies | 版本列表不展示每版 `code`，无法审阅/对比历史版本代码 | `StrategiesView.vue` | CLOSED(D 批 `021a050`：版本列表展示每版 code) |
| F-26 | backtest | 2.5s 轮询每次置 `loading=true`，任务卡片 spinner 周期性闪动；无请求锁/abort | `BacktestView.vue:296-305` | CLOSED(W12-C1 轮询静默；已提交 `7210f1d`) |
| F-27 | backtest | `loadDetail` 串行请求 run→report→equity→bars，任一步失败中断后续（如 equity 失败则 K 线不加载） | `BacktestView.vue:397-418` | DEFERRED(owner=frontend；回测页 UX；S-09 已交付；触发=回测 UI 打磨批次) |
| F-28 | backtest | 扫描按钮未按 admin 隐藏，普通用户可见，点击后才 422“仅管理员可用” | `BacktestView.vue:646`、`router/backtest.py:107-108` | CLOSED/DONE：普通用户扫描按钮隐藏；组件测试 2 passed |
| F-29 | backtest | 取消回测无二次确认；RUNNING 取消只写 Redis 标记，状态非即时 | `BacktestView.vue:507-517` | CLOSED(W12-C1 取消二次确认；已提交 `7210f1d`) |
| F-30 | 多页面 | 保护单/策略/回测/用户/结算的失败错误写在页面级 alert，弹窗保持打开时被遮罩挡住，用户看不到失败原因 | `ProtectiveOrdersView.vue:240-244`、`StrategiesView.vue:349-351`、`BacktestView.vue:603`、`UsersView.vue:215`、`SettlementsView.vue:147-148` | PARTIAL(UsersView 与保护单 OCO 已把错误移入弹窗/`modal-alert`；策略/结算/回测仍为页面级 alert，且无 D 批专项闭环证据，保留 PARTIAL) |
| F-31 | settlements | CSV 解析支持“权益/equity”列，但 `import-csv` 未把 `equity` 传入，结算权益固定为 `-` | `settlement.py:142-178`、`router/trading.py:742-760` | CLOSED/DONE：D 批复验 17 passed，CSV equity 已透传 |
| F-32 | settlements | CSV 无日期且未填表单日期时按 UTC `now`，北京时间 00:00–07:59 导入会落前一天 | `settlement.py:153` | CLOSED/DONE：D 批复验 17 passed，无日期按 CST 自然日 |
| F-33 | settlements | “差异”颜色反用：对账通过（0）红色、存在差异绿色，与红涨绿跌语义冲突 | `SettlementsView.vue:245` | CLOSED(W12-C1 差异颜色按业务语义；已提交 `7210f1d`) |
| F-34 | login/password | 登录/改密失败直接显示 `API /login -> 401: {...}` 原文，且为持久 `n-alert`（实测 3 秒后仍可见）。**用户要求错误文案友好、面向用户，不回显 API 原文** | `api/auth.ts:19`、`LoginView.vue:35`、`PasswordView.vue:46` | CLOSED(W12-A S-12 PASS；文案+5s 消失) |
| F-52 | password | “确认新密码”标签在 80px 宽度下换行成两行，表单标签宽度不足（低优先级布局） | `PasswordView.vue`（截图实测） | DEFERRED(owner=frontend；UX 布局低优先级；触发=密码页/表单规范批次) |
| F-53 | strategies | 策略/实例/版本没有删除 API：`DELETE /api/strategies/instances/{id}` 404、`DELETE /api/strategies/{id}` 405、`DELETE .../versions/{n}` 404；OpenAPI 无 DELETE，只能删用户级联；`strategy_logs.instance_id` 无外键不级联 | `strategy-20261106-0137/17-*.log`、`GET /openapi.json` | CLOSED/DONE：实例 DELETE 已补，OpenAPI 可见；日志显式清理测试通过 |
| F-54 | strategies | 策略日志时间偏早 8 小时：bwrap `--clearenv` 下 worker 的 `datetime.now()` 为 UTC naive，入库按 Asia/Shanghai 解释（本地 01:39:14 → 存 `2026-11-05T09:39:14+00:00`） | `strategy-20261106-0137/10-*.log` | CLOSED/DONE：沙箱显式 TZ=Asia/Shanghai；真实探针与宿主时间差 <120s |
| F-55 | protective-orders | 保护单路径参数是数字 `id`，业务标识 `protective_id` 为字符串；误传字符串返回 422 `int_parsing`。前端使用数字 `id`，正常 UI 路径不触发 | `crud-20261106-0138/`（PATCH/cancel 对比） | DEFERRED(owner=backend；API 参数体验低优先级；触发=保护单接口整理) |
| F-56 | settlements | CSV 方向别名缺少“多/空”：`_direction` 仅识别 `LONG/买/BUY/0`，中文“多”“空”都会落到 `SHORT`，存在方向错配风险 | `settlement.py:36-45` | CLOSED(D 批 `021a050`：`_LONG_ALIASES` 含“多”，中文“空”归 SHORT，未知值保留历史兼容；`tests/application/test_settlement.py` 覆盖) |
| F-57 | accounts | 创建交易账号传 `auth_code=""` 时，空串加密后仍非空，`has_auth_code=true` 误报 | `account_service.py:50`、`crud-20261106-0138/` | DEFERRED(owner=backend；低优先级；触发=账号 CTP 凭据校验批次) |
| F-58 | settlements/accounts | 删除账号/用户时 `settlements.account_id` 为 `ON DELETE SET NULL`：结算行保留但失去归属，普通用户不可见；清理测试数据必须显式删除 | `crud-20261106-0138/`、`models.py` | DEFERRED(owner=product/backend；数据归属旧债；触发=账号/用户删除语义整改) |
| F-59 | backtest | 回测 API 契约与文档/页面预期不一致：创建为 `POST /api/backtest/jobs`、报告 `GET /api/backtest/reports/{id}`、权益 `/runs/{id}/equity`；无起止日期参数，任何回测都跑品种全历史 | `backtest-20261106-0120/`、`router/backtest.py` | DEFERRED(owner=backend；旧回测 API 债；触发=回测日期范围需求立项) |
| F-60 | backtest | 普通用户调用 `POST /api/backtest/scan` 返回 422“当前版本仅管理员可使用参数扫描”，而非 403；权限确被拒绝但状态码不符合契约 | `multiuser-20261106-012248/perm_backtest_scan*.json` | CLOSED/DONE：D 批复验 403 PASS |
| F-61 | ops | 备份目录存在 0 字节 dump：`/tmp/opencode/autotrade-before-wave2a-20261105-004250.dump`；“文件存在”不能作为备份有效证据，需校验大小/可恢复性 | `system-readonly-20261106-0104/24-backup.txt` | OPEN(owner=ops；P1 数据/备份安全，保留当前 gate；触发=备份策略整改) |
| F-62 | strategies | 实例停止后容器内残留 `[bwrap] <defunct>`（非活动 worker，低优先级） | `strategy-20261106-0137/` | DEFERRED(owner=backend；旧技术债 P2；触发=bwrap 清理批次) |
| F-63 | protective/settlements | 保护单/结算的 Decimal 原样展示，触发价 `1.00000000`、数量 `1.0000`，可读性差 | `pages-rest-20261106-0112/` 截图 | CLOSED(W12-B/C1 数值精度；已提交 `7210f1d`) |
| F-64 | users | 用户管理“删除”按钮暗色对比偏低；顶栏与卡片双标题“用户管理”冗余（低优先级 UX） | `pages-rest-20261106-0112/01-users-default.png` | DEFERRED(owner=ui；UX；触发=用户管理 UI 打磨) |
| F-65 | market-symbol | 详情页点“平仓/买多”后确认框渲染在视口下方：S-04 `y=723.375 > 720` 完全不可见；S-03 底部超出 98px，需 `scrollIntoView` 才可见 | 视频 `scenarios-a-…/S-04-close-position.webm`、`scenarios-b-…/S-03-open-position.webm` | CLOSED(W12-B 确认框视口内 E2E；已提交 `7210f1d`) |
| F-66 | 全局弹窗 | `n-modal` 经 teleport 后，scoped `.modal-card{width:620/720px}` 不生效；回测/策略/账号等弹窗实际 1280px 全宽，用户看到“弹窗跟页面一样宽” | 视频 `scenarios-b-…/S-09-backtest.webm`、`S-11-users-accounts.webm` | CLOSED(W12-C1 回测弹窗 620；已提交 `7210f1d`) |
| F-67 | protective-orders | OCO 只能在开仓时同时设置止损+止盈自动生成；用户确认 OCO 可成组，且允许更新止损价和止盈价 | 视频 `S-05` | CLOSED(W12-B OCO 成组/更新；331 真实触发/OCO 撤销/改价 PASS；已提交 `7210f1d`) |
| F-68 | protective-orders | UI 移动止损仅 tick/百分比；后端 `TRAILING_MODES` 含 ATR 但显式报错“ATR 移动止损暂未实现”；知识文档提及 ATR 与实现不一致 | 视频 `scenarios-b-…/S-06-trailing-stop.webm` | SUPERSEDED(由 R-08 取代；B 批 C07 返回 TRAILING_DEPRECATED) |
| F-69 | accounts/users | 两个“使用中”：`web_users` 已有 `id`（主键）与 `username`（唯一），不是表结构缺失；`/me` 未返回 `id`、前端 `TradeAccountView` 无 `owner_id`，`AccountsView.vue:232-234` 直渲 `is_active`；普通用户实测 1 个使用中，admin 混显多 owner | 视频 `S-11`、tech-review | CLOSED(W12-A S-11 PASS；无 #ID/唯一使用中) |
| F-70 | market-symbol | 五档对齐：档位行用 grid `34px 1fr auto`（`OrderBook.vue:69-77`），中间价行用 flex space-between（`:44-51/:98-110`），两套列宽 | 视频 `S-02` | CLOSED(W12-A S-02 PASS；五档对齐) |
| F-71 | market-symbol | 最高/最低 `--`：`tq_stream.py:90-91` 取 TQSDK `high/low`，实际字段是 `highest/lowest`；实测 md:last high/low/avg 全 null。另有 md_gateway CTP 与 tq_stream 双写同一 key，CTP 侧字段也常为 None | `S-02`、Redis 实测、`tq_stream.py:335-339`/`bus.py:81-83` | CLOSED(PASS；highest/lowest 映射+真实 Redis) |
| F-72 | market | 夜盘分时左侧缺失：代码路径 `SymbolView.vue:48-75` 仍在（tick 非空即丢弃 1m bars）。当前因 SSE 前缀失效、tick 收不到，实际走 1m 回退，左侧暂不复现；修 SSE 后需复测 | `S-02`、tech-review | CLOSED(PASS；21:00 bars+tick 接续) |
| F-73 | dashboard | 成交动态：`HomeView.vue:67-90` 只取 trades 摘要，非 FILLED 订单混入且状态英文；无详情 | 视频 `S-07` | CLOSED(W12-B R-15 成交动态；已提交 `7210f1d`) |
| F-74 | backtest | 黄线+单根K：实测黄线是 MA5（klinecharts 默认 `#FF9600`），不是 MACD；单根 K 当前未生成（周五夜盘 forming bar 缺失，`market.py:248-257`），需按视频时间点复现 | `S-09`、tech-review | CLOSED(W12-C1 R-18 黄线/单根K；已提交 `7210f1d`) |
| F-75 | market-symbol | 数量快捷按钮 5/10 语义不明，只有加没有减；用户确认成对 −10/−5/+5/+10 | 视频 `S-04` | CLOSED(W12-B R-07 数量按钮；已提交 `7210f1d`) |
| F-76 | dashboard/positions | 无挂单列表；`GET /orders` 未实现 `open` 参数（`open=true` 被忽略），有未成交查询/撤单、无 amend；orders 是本地投影；CTP 只能撤单+重下 | `S-04`/`S-11`、tech-review | CLOSED(W12-B R-19 挂单列表/amend；已提交 `7210f1d`) |
| F-77 | settlements | 右侧卡片只是单条结算详情；`daily_pnl` 实测 0 行且只覆盖策略实例；settlements 有 equity 但日期稀疏；trades 无逐笔 pnl；需新增按日 equity-curve 接口 | `SettlementsView.vue:225-262`、`models.py:309-355` | CLOSED(W12-C1 R-17 权益曲线/指标；已提交 `7210f1d`) |
| F-35 | users | 仅剩 1 名 active 管理员时，已禁用管理员的删除按钮也被前端禁用，后端实际允许删除 | `UsersView.vue:71,274`、`user_service.py:241` | DEFERRED(owner=frontend；UX 按钮态；触发=用户管理 UI 打磨) |
| F-36 | users | 管理员重置自己密码后当前会话失效，但页面不跳转/不提示；前端无全局 401 跳登录 | `UsersView.vue:175-196`、`user_service.py:185-200`、`api/client.ts:19-21` | DEFERRED(owner=frontend；与 F-38 同类后置；触发=全局 401 方案落地) |
| F-37 | settlements | 普通用户侧栏隐藏“结算”，但 `/settlements` 路由可达、导入按钮可见，提交后才 403 | `App.vue:24-37`、`router.ts` | DEFERRED(owner=frontend；角色可见性 UX，后端已 403；触发=结算页体验批次) |
| F-38 | global-shell | 全局 401 无跳转；业务接口 401 时页面各自报错，只有整页刷新才回 `/login` | `api/client.ts:27-33`、`stores/auth.ts:14-29` | DEFERRED(owner=frontend；全局 401 本期后置，见 `backlog.md §6.1` DEF-W12-04) |
| F-39 | global-shell | 首屏无全局 loading/骨架；`ready=false` 时守卫放行，可能先渲染空外壳再跳转 | `index.html:9`、`App.vue:74-108`、`router.ts:34` | DEFERRED(owner=frontend；UX 首屏；触发=全局 shell 体验批次) |
| F-40 | global-shell | 未设置 `app.config.errorHandler`、未用 `onErrorCaptured`，组件渲染异常无统一兜底页 | `main.ts:7`、`App.vue` | DEFERRED(owner=frontend；稳定性兜底；触发=全局 shell 体验批次) |
| F-41 | global-shell | 侧栏第一项 `to="/"` 是 redirect 路由，进入 `/dashboard` 后“总览”预计不高亮；`/market/:symbol` 与 `/market` 独立记录，详情页“行情中心”预计不高亮 | `App.vue:27-28,84`、`router.ts:5,10-11` | DEFERRED(owner=frontend；UX 侧栏高亮；触发=全局 shell 体验批次) |
| F-42 | global-shell | 无 catch-all/404；`router.ts:4-21` 无 `/:pathMatch(.*)*`，`App.vue:42-57` 无 fallback 标题 | `GS/05` | CLOSED(W12-A S-12 PASS；404 页) |
| F-43 | global-shell | 亮色主题下 K 线/分时坐标轴、网格、提示框、文字仍为硬编码暗色，不随 `data-theme` 重绘 | `KLineChart.vue:140-152,186-187`、`TimeShareChart.vue:98-126,197-199` | CLOSED(W12-A S-02 PASS；亮色主题图表) |
| F-44 | global-shell | 分时线用 `last >= prevClose` 判红，平盘也显示红线；全局 `changeClass(0)` 为灰色，同一状态颜色不一致 | `TimeShareChart.vue:60-61`、`lib/order.ts:157-160` | CLOSED(W12-A UI 返工；分时平盘灰) |
| F-45 | global-shell | `trading.startStream` 只被单测调用，生产页面未接入；`signalFeed`/`fillFeed` 不会由真实 SSE 填充 | `stores/trading.ts:91-96`、`tests/store.spec.ts` | CLOSED(W12-A B-012 信号接线 PASS) |
| F-46 | global-shell | 全局没有侧栏折叠/紧凑模式开关，侧栏固定 208px；≤760 仅调整顶栏、不折叠侧栏；只有详情页 `OrderPanel` 的 compact 形态 | `App.vue:137,240-253`、`styles/theme.css:26`、`OrderPanel.vue:54-76` | DEFERRED(owner=ui；U-15 已完成全局布局规范但不含折叠/紧凑；触发=另立侧栏折叠/紧凑模式批次；事实见 `docs/agents/ui.md`） |
| F-47 | system-account-ops | `/healthz` 只覆盖 db/redis + 4 个进程；tq_stream、maintenance、api_dashboard 无心跳；无外部告警通道 | `api_dashboard.py:49,89-112`、`base.py:20-21` | DEFERRED(owner=ops；可观测增强；触发=运维可观测/云部署前) |
| F-48 | 代码提示 | `router/market.py:461` 的 hint 仍写“分钟数据由 fetch_tq.py 导入”，实际脚本在 `scripts/data/fetch_tq.py`（文案应指向新路径；原登记 `:338` 行号过期） | `router/market.py:461` | CLOSED：market hint 已改为 scripts/data/fetch_tq.py |
| F-49 | 测试脚本 | `seed_e2e_user.py` 的 `E2E_DELETE=1` 会删除该 actor 的 `audit_log`，与 append-only 审计约定冲突 | `backend/scripts/seed/seed_e2e_user.py` | DEFERRED(owner=test/backend；测试基建/审计约定；触发=测试脚本整理) |
| F-50 | accounts | `AccountsView.vue` 使用 `<n-empty>` 但未导入 `NEmpty`；控制台报 `Failed to resolve component: n-empty`，无账号空态可能渲染失败 | `AccountsView.vue`（截图任务 Console 实测） | DEFERRED(owner=frontend；账号页缺陷；触发=账号页复验) |
| F-51 | global-shell | 顶栏账号切换器固定 200px，较长账号名被截断为 `Simnow 7*24（27826…`，无法完整辨识账号与前置 | `AccountSwitcher.vue:21-22`（截图实测） | DEFERRED(owner=frontend；UX 截断；触发=全局 shell 体验批次) |

## C. 环境与数据阻塞

| ID | 现象 | 影响 / 证据 | 状态 |
|---|---|---|---|
| E-01 | B-001 撤单补测：用 tqsdk 实时价锚定 LIMIT 3035，SimNow 7x24 回放盘口约 3012，穿价成交；未形成可撤挂单 | 历史证据 `backend/data/acceptance/20261105/b001-b002/` | **SUPERSEDED**：B-001 后续真实撤单 PASS（`20261109/sim-account-matrix/`） |
| E-02 | B-002 系统平仓补测：成交后对账 `ok=false`，平仓 409 被 fail-closed 阻断；柜台已由独立探针平仓 | 历史证据同上 | **SUPERSEDED**：当前 B-002 为 PARTIAL（331 已成交、待清场后复测系统平仓） |
| E-03 | 对账 `trade_diffs` 4 条历史差异（7x24 虚拟交易日不推进 + 本地 append-only） | 2026-11-06 22:36 复核：`ok=true`、`block=0`、diffs 空；331 历史残留 rb/IF/sc 已清场（0 仓/0 单），trade_diff 回归待复核 | **OPEN(owner=ops/test；触发=331 清场后 trade_diffs=0 回归确认)** |
| E-04 | trade_gateway 长时间 4097 后认证失败即停止重连（epoch 不再增长），父进程只重试同步；21:54 重启后恢复 | P1；已由 F-114 修复（`854efbe`） | **DONE/PASS**：B-013 16:00 窗口恢复验证通过 |
| E-05 | 12 个夜盘品种 11-05 分钟数据未来时间戳/重复 | 2026-11-06 复核：86 品种 future=0、跨日 identical=0 | DEFERRED(owner=test；已复核 future=0；触发=夜盘/跨日边界回归) |
| E-06 | maintenance `verify_data --cross` 报 day/sn 3 根、day/wr 2+4 根 OHLC 异常 | P2；数据质量告警 | DEFERRED(owner=ops/backend；P2 数据质量告警；触发=数据质量批次) |
| E-07 | tq_stream 仍运行 11-02 代码（本次提交仅影响其 import 的 docstring，无行为差异） | P2；夜盘不重启，建议维护窗口对齐 | DEFERRED(owner=ops；运维 P2；触发=维护窗口重启对齐) |
| E-08 | B-004 24h 仿真账号实例 soak、B-005 综合 soak 均未执行 | B-004 SUPERSEDED（SHADOW 已移除）；B-005 DEFERRED（2026-11-14 重定义，范围见 `backlog.md §1.1`） | **SUPERSEDED / DEFERRED(B-005；触发=W-MA-F SimNow+NSight 通过 + 代码冻结；不跑旧 soak)** |
| E-09 | 历史快照：柜台资金 20,499,901.41、持仓 0、挂单 0 | 历史时点记录，非当前 truth | **SUPERSEDED**：331 已于 2026-11-11 清场 0 仓（见 §0） |

## D. 知识文件与代码冲突（按 AGENTS.md #8 以代码为准）

| ID | 冲突点 | 以代码为准的结论 | 状态 |
|---|---|---|---|
| K-01 | `ops.md` 写 reconcile 键 TTL 180s | 账号级 `trade:reconcile:<id>` 实际 120s（`trade_gateway.py:1516` `ex=120`）；180s 是 `broker_positions` 快照 TTL 与平仓快照最大时效 | **CLOSED**（`ops.md` 已写 120s/180s 区分；2026-11-13 对代码复核） |
| K-02 | `AGENTS.md` 技术栈写 Python 3.13 | 镜像/`pyproject.toml` 基础为 Python 3.12 | **CLOSED**（AGENTS.md 已写 3.12） |
| K-03 | `backend.md` 写 tq_stream 常驻 33 品种 1m/5m | 2026-11-13 起实际默认全部注册品种（86）× 1m/5m/15m/60m；运行中按需追加（脚本 argparse 默认才是 `1m,5m`） | **CLOSED**（`backend.md`/`ops.md` 已按启动配置修正；2026-11-13 全量重启 86 quote/344 kline） |
| K-04 | `backend.md` 写 maintenance 每天执行、不判断交易日 | **原结论已过期**：`maintenance.py` 在 `2e162f2`（2026-11-09）起先 `is_trading_day`，非交易日整条跳过、日历不可用 fail-closed；`RUN_AT=(16,30)` 只是每天触发时刻 | **CLOSED**（`backend.md` 已改为“每天 16:30 触发 + 交易日判定”；2026-11-13 复核代码） |
| K-05 | `ops.md` 写 lifecycle 清理 tick/1m | 实际清理 `data/bars/min1`，不清理 `1m` 主历史；`lifecycle.py` 模块 docstring/argparse 的“tick/1m 短期保留”仍是旧文案 | **CLOSED**：代码 docstring/argparse 已改为 min1 聚合层，1m 主历史不清理 |
| K-06 | `auth.py` docstring 称改密后旧会话仍有效 | 代码实际递增 `token_version`，旧会话失效；`change_password` docstring 已同步为“旧 JWT 立即失效” | **CLOSED**（代码注释已修；`backend.md` 旧“docstring 过时”描述已删；2026-11-13 复核） |
| K-07 | `backend.md` 摘要“对账失败只阻断新开仓” | 以代码为准（F-09 决策 B）：`_AccountRouter._session_for(reduce_only=...)` 只阻断新开仓/非减仓；只减仓（平仓/平今/平昨、撤单）在 `resync_complete=True` 时放行；账号未激活/epoch 不一致/resync 未完成仍拒 | **CLOSED**（`backend.md` 账本不变量/预警、`system-trading.md` §15 已按 B 口径统一） |
| K-08 | `ui.md` 无独立「布局/紧凑模式」事实级小节 | 代码没有全局紧凑模式/侧栏折叠；侧栏固定 208px，≤760 仅调整顶栏；唯一 `compact` 是 `OrderPanel` prop；`baseline-plan.md §5.0.2` 第 6 维标记为 DEFERRED | **CLOSED**（`ui.md` 新增“布局与紧凑模式事实”小节；U-15 全局布局规范已于 2026-11-14 实施 `2a15cb7`，紧凑/折叠仍 DEFERRED，见 F-46） |
| K-09 | `market.py` 用户可见 hint 引用旧脚本路径 | 应改为 `scripts/data/fetch_tq.py`（同 F-48）；实际代码位置 `router/market.py:461`（原登记 `:338` 行号过期），当前 hint 仍是“分钟数据由 fetch_tq.py 导入” | **CLOSED**：market hint 已改为 `scripts/data/fetch_tq.py` |

## E. 本轮动态验收记录（2026-11-06）

| 域 | 结论 | 证据 |
|---|---|---|
| 多用户读隔离 | PASS：普通用户传他人 `account_id` 的 positions/orders/trades/settlements/protective 全 404；保护单列表互不可见；admin 可见全部 | `multiuser-20261106-012248/iso_*.json` |
| 权限矩阵 | PASS：普通用户访问 users/reconciliation/heartbeat 等 403；scan 403（F-60 DONE）；无 cookie 401 | `multiuser-20261106-012248/perm_*` |
| SSE 跨用户 | **FAIL（P1）**：用户 A（owner 282）收到用户 B（account 396/owner 283）的 `trade.fill` 测试事件；`/api/stream` 只做频道前缀校验 | `multiuser-20261106-012248/sse_A.out` |
| P2-01 | 复现：admin owner 无激活账号时，列表首个 `is_active` 指向他人账号 | `multiuser-20261106-012248/accounts_admin_after.json` |
| 回测全链路 | PASS：创建→RUNNING→SUCCEEDED（约 0.4s）、报告/权益/买卖点齐全（16/16 命中 bar）、取消约 3s、清理归零 | `backtest-20261106-0120/` |
| 策略实例 | PASS：策略/版本/实例创建、实例启动（STOPPED→STARTING→RUNNING）、沙箱 bwrap、日志、停止均正常；删除 API 已补（F-53 DONE） | `strategy-20261106-0137/` |
| 保护单 CRUD | PASS：创建/列表/PATCH/撤销/OCO 均正常（数字 `id`）；触发执行未验证（BLOCKED，需真实行情/时段） | `crud-20261106-0138/A*` |
| 结算 CSV | PASS：导入/对账成功；equity 透传与无日期 CST 回退已由 D 批复验覆盖（F-31/F-32 DONE） | `crud-20261106-0138/B*` |
| 用户/账号 CRUD | PASS：创建/配额/禁用/删除、账号创建/编辑/激活/重复 409、删除级联保护单、结算 SET NULL 均与代码一致 | `crud-20261106-0138/C*` |
| 系统只读 | PASS：healthz、行情/数据文件、审计/迁移、容器/磁盘、资金一致性；登录态 API 由多用户任务补测 | `system-readonly-20261106-0104/` |
| 交易写操作 | **BLOCKED**：对账 `trade_diffs` 4 条（au2612 开/平、rb2701 开/平，本地 3 vs 柜台 1），`block=1`，fail-closed 阻断报单/撤单/平仓；另有 6 条 trades `trade_date/trade_id` 为空 | `system-readonly-20261106-0104/25-*`、`26-*` |
| 页面截图 | 21 张剩余页面截图已生成，待用户判定；无新 P0 | `pages-rest-20261106-0112/` |

## B-2. 第二轮扫描/补扫条目（F-78～F-108）

> 来源：2026-11-06 §5.1 两轮扫描与补扫；状态已与 §0 active 表对齐，已修项不再重复详情。

| ID | 来源 | 现象与影响 | 证据 | 状态 |
|---|---|---|---|---|
| F-78 | 全局实时链路 | SSE 订阅无前缀频道（`stream.py:63`），发布端发到 `autotrade:*`（`bus.py:51`/`tq_stream.py:187`）；实测 6s 内无前缀频道 0 条、`autotrade:md.tick.*` 54 条；前端 tick/成交/订单/信号全部收不到，退化为轮询 | `stream.py:63`、`bus.py:51`、tech-review `sse-prefix-evidence.txt` | CLOSED(B-012 tick/信号/双写 PASS；真实成交/订单已由 B-002/B-006 复核 `7210f1d`) |
| F-79 | market | 周五夜盘 forming 日 K 缺失：`market.py:248-257` 周末修正只改 `target` 未改 `td`，周五 21:00 后 `grp` 为空，日线最后一根停在 11-05 | `market.py:248-257` | DEFERRED(owner=backend；P2 行情 forming 日K；触发=行情数据批次) |
| F-80 | 行情 | md_gateway CTP 与 tq_stream 同时写 `md:last`，字段交替覆盖；pre_settlement/pre_close 可能丢失，影响涨跌幅基准 | `bus.py`、`tq_stream.py`、`ctp/adapters.py`；永久口径 `inventory.md §8.8/§8.9` | CLOSED/DONE：`md:last` TQ-only、CTP 写账号+合约键；`QuoteSnapshotReader` 选源；已提交 `4dfdb60`，reviewer/UI PASS；F-18/B-013 PASS |
| F-81 | 数据管道 | maintenance backfill 路径错误：`backend/scripts/data/backfill.py:203-204` 以 `cwd=parents[1]` 再执行 `scripts/data/fetch_exhq.py`，实际变成 `scripts/scripts/...`；子进程退出码 2，写入 0，但 `missed=0` 绕过失败判定，maintenance 误记 OK；全部 81 品种 day 停在 11-05 | `backend-remaining-20261106-2231/22-24,37` | CLOSED(PASS；backfill 路径/失败判定) |
| F-82 | 交易链路（reviewer 静态） | 未收盘 forming bar 反复发布 + 策略未去重 + 柜台 submit 不查幂等键：同一 `signal_id/bar.ts` 可能重复报单，造成敞口放大与订单号错配 | `tq_stream.py:349-362`、`strategy_core.py:486-493`、`strategy_runtime.py:271-286`、`signal.py:44-48`、`adapters.py:549-603` | CLOSED(T3 真实柜台+生产 migration) |
| F-83 | 保护单（reviewer 静态） | 保护单/平仓用品种级 `md:last:{symbol}` 价格，而非持仓合约价格；非主力合约可能错误触发/止损失效/追价偏离 | `trade_gateway.py:897-918,2034-2081,2161,2191`、`tq_stream.py:130-132` | CLOSED(W12-B 合约级行情；已提交 `7210f1d`；331 rb STOP 3044 合约级真实触发 PASS) |
| F-84 | market-symbol | 快速切换 rb→ag 后，图表 `barsHint` 被旧请求覆盖（行情/下单面板正常，仅提示错位）；无请求序号/取消 | `SymbolView.vue`（E2E 竞态 `B5`） | DEFERRED(owner=frontend；P2 竞态；触发=行情页 UI 打磨) |
| F-85 | backtest | 快速切换回测任务时，旧任务详情响应覆盖后选任务；无请求序号/取消 | `BacktestView.vue`（E2E 竞态 `B6`） | DEFERRED(owner=frontend；P2 竞态；触发=回测页 UI 打磨) |
| F-86 | market-symbol | quote/bars 500 时页面无错误提示/重试，图表停在加载中 | `frontend-remaining-20261106-223604` `A1/D13` | DEFERRED(owner=frontend；P2 错误态；触发=行情页 UI 打磨) |
| F-87 | 用户权限（reviewer 静态） | 管理员禁用用户/关闭 live_enabled 只改 WebUser + token_version，不停止已运行的 LIVE 策略实例；实例继续产信号/报单 | `user_service.py:166-173`、`strategy_core.py:253-284` | CLOSED(B-011 真实运行态 PASS) |
| F-88 | 数据管道（reviewer 静态） | `tq_stream._persist_row` 构造 Bar 未传 `open_interest`，落盘 1m/5m/15m/60m OI 恒为 0；发布 payload 却用 `close_oi` | `tq_stream.py:247-259` | CLOSED(B-010 真实夜盘 PASS；60m OI>0) |
| F-89 | 数据管道（reviewer 静态） | 完成 bar 与 forming bar 共用 `last_bar_ts` 去重键；forming bar 写入后，下一根完成 bar 被跳过，最终 OHLCV 不落盘 | `tq_stream.py:350-362` | CLOSED(B-010 落盘一致性 PASS；forming 转换单测) |
| F-90 | 数据管道（reviewer 静态） | backfill 用 1m 最新 ts 反推交易日做缺口基准；数据源停更时全部品种被判“已最新”，维护假成功 | `backfill.py:32-65,104` | CLOSED(PASS) |
| F-91 | 数据管道（reviewer 静态） | `fetch_exhq --only-today` 以最后一根所在自然日 0 点过滤，丢掉前一自然日 21:00–23:00 夜盘 | `fetch_exhq.py:121-122` | CLOSED(PASS) |
| F-92 | 行情（reviewer 静态） | `_prev_settlement` 按自然日过滤 1m 算昨结算 VWAP，夜盘 bar 被排除，涨跌幅基准偏差 | `router/market.py:82-97` | CLOSED(PASS) |
| F-93 | 数据校验（reviewer 静态） | `verify_data._check_ohlc` 不检查 NaN/字段缺失；high/low 全 null 也能通过 | `verify_data.py:69-83` | CLOSED(PASS) |
| F-94 | 维护（reviewer 静态） | maintenance docstring 称刷新主力合约映射，但 daily_maintenance 未调用 fetch_contract_map/build_roll_events；换月后回测映射过期 | `maintenance.py:71-85` | CLOSED(PASS 自动化) |
| F-95 | 多用户（reviewer 静态） | “至少保留一个可用管理员”check-then-act 无行锁；并发互相禁用/删除可留下 0 管理员 | `user_service.py:153-159,241-242` | CLOSED(PASS) |
| F-96 | 运维/配置（reviewer 静态） | `ensure_env.py` 重写 `.env` 只保留 6 个白名单键，未知键（TQ/ATS_ADMIN/CTP/E2E 凭据）被静默删除；重跑即丢凭据 | `scripts/dev/ensure_env.py:41-55` | CLOSED(PASS) |
| F-97 | dashboard（reviewer 静态） | 资金摘要的浮盈/保证金仍可能由前端/估算口径给出且未标估算；持仓行浮盈已改后端权威 `float_pnl`（`BROKER`/`DERIVED`/`null`） | `HomeView.vue:101-115,154-160`、`router/trading.py` positions | CLOSED/DONE：D 批复验；前端消费 field_sources/estimated_fields，估算/未知/柜台标识组件测试通过 |
| F-98 | settlements（reviewer 静态） | 账号切换时 `refresh()` 无 epoch/取消，旧账号在途响应可覆盖新账号结算列表 | `SettlementsView.vue:70-103` | CLOSED/DONE：D 批复验 E2E 7 passed |
| F-99 | protective-orders（reviewer 静态） | 账号切换时保护单列表无 epoch/取消，旧账号响应可覆盖新账号列表 | `ProtectiveOrdersView.vue:145-171` | CLOSED/DONE：D 批复验 E2E 14 passed |
| F-100 | 部署/安全（reviewer 静态） | Dockerfile 写死 `vscode:vscode`、`PermitRootLogin yes`、NOPASSWD sudo；app 容器 privileged、2223 绑定所有网卡 | `.devcontainer/Dockerfile:34-40`、compose:21,36-37 | DEFERRED(owner=ops；云上 P0，本地不阻塞；触发=云部署前必须升回 OPEN 并完成) |
| F-101 | backtest（reviewer 静态） | 回测新建弹窗快速切换策略时，`onStrategyChange` 的 await 结果直接写全局 `strategyDetail`/`version`；A 的迟到响应可覆盖 B，导致 `strategy_id=B + version=A_latest`，422 或静默跑错版本 | `BacktestView.vue:315-326,742` | CLOSED/DONE：D 批复验竞态组件测试通过 |
| F-102 | strategies（reviewer 静态） | 策略创建/新版本/建实例无提交锁；admin 跳过 max_live_instances 校验，双击可生成多个同策略同版本 LIVE 实例，重复报单/敞口翻倍 | `StrategiesView.vue:129-260,470,493,516`、`strategy_service.py:227` | CLOSED/DONE：双击锁组件测试 3 passed；admin 配额 pytest 通过 |
| F-103 | 部署（reviewer 静态） | compose 的 5432/6379/8000/8673 默认绑 0.0.0.0；云上照抄会把 PG/Redis/API/前端暴露到公网 | `.devcontainer/docker-compose.devcontainer.yml:199,214,244,263` | DEFERRED(owner=ops；云上 P0，本地不阻塞；触发=云部署前必须升回 OPEN 并完成) |
| F-104 | 数据管道（reviewer 补扫） | `build_intervals.py` 默认合并模式把 1m 聚合的 `contract/open_interest` 整列赋给 concat 后历史行；1m 未覆盖/标签不一致的历史行被覆盖为 NaN 或 L8，回测换月/持仓匹配失真 | `build_intervals.py:65-102` | CLOSED(A1 聚合合并修复) |
| F-105 | 数据管道（reviewer 补扫） | TDX/ExHq 写入的 `contract` 为大写或 L8 连续码（`RB2701`/`RBL8`），`is_contract_of` 只接受小写 symbol+数字；回测永不触发换月 | `import_tdx.py:193,214,318`、`fetch_exhq.py:110`、`instrument.py:113-116` | CLOSED(PASS 单元) |
| F-106 | 测试脚本（reviewer 补扫） | `seed_e2e_user.py` 默认 `e2e_admin/e2e_admin_123456` 管理员且无库名/env 守卫；共享环境下误运行即产生公开口令 admin | `scripts/seed/seed_e2e_user.py:33-34,55-59` | CLOSED(PASS) |
| F-107 | setup（reviewer 补扫） | `SetupView.submit()` 无 in-flight guard/valid 复核，确认密码框 Enter 可绕过按钮 disabled；弱口令/重复 bootstrap 请求 | `SetupView.vue:15-26,64,71` | CLOSED/DONE（`b292c15`）：in-flight + valid 复核，Setup 组件测试通过 |
| F-108 | migration（reviewer 补扫） | `f8a9`/`a3b4` downgrade 直接删除 trades/daily_pnl/settlements/orders 的 `account_id`，不 audit、不备份检查、无显式开关；回滚后归属不可恢复 | `f8a9b0c1d2e3_wave2_account_isolation.py:161-216`、`a3b4c5d6e7f8_account_ownership.py:54-61` | CLOSED(PASS) |

## 备注

- 本文件所有条目在验收走查结束前不修复、不进 backlog 排期；用户裁决后由主控统一分流。
- 交易类页面（market-symbol/dashboard/protective-orders）在下单/平仓条目上受 E-03 阻塞，走查时标 ⏸ 并注明原因。
- 角色卡/知识文件修正已获用户授权，安排在验收收尾统一执行。

## 关闭账本（CLOSURE LEDGER，2026-11-07）

> 由 product 维护；开批时把本批 F 从上方清单迁入。状态沿用 §0 口径：OPEN / PARTIAL / CLOSED / EXEMPT / BLOCKED / SUPERSEDED / DEFERRED。
> CLOSED 必须同时具备：修复 commit、定向回归测试/证据、原复现已消失、reviewer 复核；缺一不得关闭。
> EXEMPT/BLOCKED/ACCEPTED 必须写原因、负责人、复核/到期条件。

| F-ID | 根因类 | 复现 | 修复 commit | 回归测试/证据 | 复核 | 状态 | 关闭/豁免原因 |
|---|---|---|---|---|---|---|---|
| F-01 | 平仓方向硬编码 | 空头持仓详情页平仓 | A1 修复提交（见 git log） | backend/data/acceptance/20261107/a1-test/f01-* | reviewer 通过 | CLOSED | 代码+单测+E2E+review+commit；原复现消失 |
| F-88 | 落盘字段缺失 | 读新 1m Parquet OI=0 | A1 修复提交（见 git log） | B-010 真实夜盘：1m/5m/15m/60m OI>0（`20261109/f88-f89-night/`） | reviewer 通过 | **CLOSED** | B-010 PASS；60m 21:00 完整 |
| F-89 | 去重键共用 | forming 后完成 bar 丢失 | A1 修复提交（见 git log） | B-010：10min 583 发布；rb/ag final ts 与 Parquet 一致无缺口；forming 转换单测 | reviewer 通过 | **CLOSED** | B-010 PASS；forming 转换由单测覆盖 |
| F-104 | 聚合合并覆盖历史列 | 历史行 contract/OI 被清空 | A1 修复提交（见 git log） | backend/data/acceptance/20261107/a1-test/pytest.log | reviewer 通过 | CLOSED | 代码+单测+review+commit；历史行保留验证通过 |
| F-82 | 报单幂等缺失 | 同 signal_id/bar.ts 重复注入 | 39c88dc, 288a6ee；active §0 记 `ce003c1`（历史提交，不在当前 HEAD 祖先链） | R0 824; f82-t3; f82-idempotency; 生产 migration e2f3 | reviewer 通过 | CLOSED | 同 key 双发只 1 单；生产库已升级；`ce003c1` 为历史修复提交；当前账本 hash 以 `7210f1d` 为准 |
| F-87 | 权限撤销未联动运行态 | 禁用用户后 LIVE 仍报单 | `fea5c83` | B-011 真实 no-op worker：149ms STOPPED、446ms 进程消失；出口拒绝/审计/PENDING | reviewer 通过 | **CLOSED** | B-011 PASS；手动单按账号环境（B-014 PASS）；有 PENDING 的真实禁用路径 N/A |
| F-78 | SSE 频道前缀不一致 | 6s 内无前缀频道 0 条 | `7310150` | B-012：tick 6s/无前缀/信号接线/真实 signal.outcome/双写 PASS | reviewer 通过 | **CLOSED** | B-012 代码/信号/真实双写 PASS；B-002/B-006 真实成交已复核（`7210f1d`） |
| F-114 | CTP 认证失败后 session 不重建 | 认证失败 7/8 后 epoch 冻结 | `854efbe` | 链路 PASS：16:00 窗口恢复 trade 对账通过、md tick 恢复 | B-013 PASS | **DONE/PASS** | 窗口边界已复现并自愈 |
