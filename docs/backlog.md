# 待办与阻塞项

> 用途：只记录**当前未完成/阻塞/豁免**项；已完成/已关闭项同批移出，历史与验收记录查 git 提交历史与 `backend/data/acceptance/`，不在本文件维护进度流水。
> **唯一真相**：需求状态以 `docs/features/requirements/current.md` 为准；实际行为以代码/运行/测试为准；`page-actions.md`、`test-coverage.md` 只作证据输入；`docs/features/README.md` 是行为契约索引；本表不承担需求完成状态。
> **状态口径**：`OPEN` 当前待办；`PARTIAL` 已实现但真实链路/清场待定；`BLOCKED` 外部条件不可得（写触发）；`DEFERRED` 非当前范围（写触发）；`EXEMPT` 书面豁免（写原因/复核条件）；`DONE/CLOSED` 不作为待办保留，移出本表。

## 1. 待补测 / 阻塞项

| ID | 项 | 状态 | owner | 触发 / 下一步 |
|---|---|---|---|---|
| B-003 | W2-07 手续费真实汇总 | EXEMPT | backend | 仿真账号提供结算单/资金流水时复核；当前 `commission_source=missing` 告警 |
| B-005 | 最终综合 soak（全链路） | DEFERRED（非当前阻塞） | test/ops | W-MA-F（SimNow 双账号 + NSight）通过 + 代码冻结；范围见 §1.1；冻结期不改交易/行情/风控/账户/migration |
| B-007 | 结算单 Excel / 券商专有格式 | EXEMPT | backend/product | 用户 2026-11-25 决定只要求文本/CSV，不等待样例；未来接入专有格式另立需求 |
| B-008 | 云端权限与配置验证 | BLOCKED | ops | 有云 VM 时验证 bwrap `SYS_ADMIN+seccomp=unconfined`；单实盘 2C8G 优先 |
| B-019 | CTP 行情 / CTP bar / 策略选源 / 保护单回退 | PARTIAL | backend/frontend/test | 真实 CTP 剩余项见 §1.4.1；代码/离线已完成，不使用 R1/MIG/E2E 冒充 T3 |
| B-021 | SQL/业务日期统一 CST helper | OPEN(P2，非阻塞) | backend | 增量化新增 `now_cst`/`day_bounds_cst`/`trading_day_of`/`sql_cst_date` helper，只覆盖新代码与高风险日期查询；补 CST/UTC 跨日边界回归 |
| F-100 | 部署安全基线 | DEFERRED（云部署前升 OPEN） | ops | 移除硬编码 `vscode:vscode`、root 密码登录、收敛 sudo、去掉 `privileged`、SSH 绑受控网段 |
| F-103 | 云端口暴露公网 | DEFERRED（云部署前升 OPEN） | ops | 云部署时 5432/6379/8000/8673 只绑 127.0.0.1 或去掉 ports，仅受控反代 |

### 1.1 B-005 综合 soak 范围

> 触发：W-MA-F（SimNow 双账号 + NSight）通过 + 代码冻结。冻结窗口内禁止改交易/行情/风控/账户/migration；任何改动需退出 soak、重新冻结。
> 范围：覆盖当前真实架构（F-80 分源 + TQ 全量 86 + W-MA 多账号 retained），只跑本重定义范围；证据落 `backend/data/acceptance/<日期>/b005/`。

| # | 覆盖域 | 必须验证 | 判定/证据 |
|---|---|---|---|
| SOAK-01 | F-80 行情分源 | TQ 只写 `md:last`；CTP 只写账号+合约键；LIVE 无 CTP 时开仓/保护单/R-10 `quote_unavailable` fail-closed，不跨源拼接 | Redis 写者抽查 + 定向注入 + 风险事件 |
| SOAK-02 | TQ 全量 86 品种 | quote + 1m 订阅/落盘、内存 RSS、重连、崩溃恢复、日夜盘切换 | 定时采样、Parquet 新鲜度；无持续增长 |
| SOAK-03 | W-MA 多账号/retained | active + retained 并存、四类 retained 判定、会话不被切换 stop、drain、硬关闭 | 审计/`runtime_state`/会话计数；无 OPEN 误放行 |
| SOAK-04 | CTP 多 md/trade 会话 | 每账号独立 worker/flow_dir、容量上限、账号间数据隔离 | 进程/目录/键抽查 + 容量注入 |
| SOAK-05 | 切换与保护单 | 旧账号 DRAINING 不产新 OPEN、保留 CLOSE/保护单；回切不自动 RUNNING；切换幂等 | SQL/审计/真实保护触发 |
| SOAK-06 | fail-closed | 对账失败/未 resync/行情或容量异常保守拒绝并写限频风险事件，不静默降级 | 故障注入 + 日志/`risk_events` |
| SOAK-07 | 重启/断线/对账 | active+retained 从 DB+柜台重建；DRAINING 继续消费；保护单保持/延后；无重复下单 | 重启前后一致性 + 真实 CTP 窗口 |
| SOAK-08 | 日切/结算 | active+retained 会话均覆盖日切/DailyPnl/结算；跨交易日不漏记 | 日切前后 SQL/日志/结算快照 |
| SOAK-09 | 长稳观测 | 心跳、内存、CPU、句柄、日志轮转、告警可观测；RLIMIT_CPU 结论 | 周期采样 + 日志；F-17 结论 |

### 1.4 待真实环境验收（T3 / BLOCKED / EXTERNAL）

> 外部条件不可得记 `BLOCKED`/`DEFERRED`，不判代码失败；数据源不可得可书面 `EXEMPT`；R1/MIG/E2E/SIM dry-run 不等于 T3。

| ID | 项 | 状态 | owner | 触发 / 下一步 |
|---|---|---|---|---|
| T3-CTP | CTP 行情 / CTP bar / 策略选源 / 保护单回退 | PARTIAL | backend/test | 剩余 OPEN/留证项见 §1.4.1；不使用 R1/MIG/E2E 冒充 T3 |
| T3-B020 | 部分平仓后保护单数量联动真实 CTP T3 | BLOCKED(EXTERNAL) | backend/test | 真实交易时段 + 真实/标准仿真账号 + 柜台部分平仓；代码/门禁已过，证据 `202612/b020/` |
| T3-ROLL-R24 | 移仓日结算单核对（R24） | BLOCKED(EXTERNAL) | backend/test | 真实结算单可得时核对 `roll_cost` 手续费差异 <5% 或说明、保证金 vs `CurrMargin` 偏差告警 |
| T3-WMAF-REAL | 真实券商双账号段 | DEFERRED | backend/test | 接入两个真实券商账号时验证；SimNow 双账号段已按用户裁定 PASS(SIM) |

#### 1.4.1 T3-CTP 剩余项明细

| 编号 | 待办项 | 状态 | 判定/证据要求 |
|---|---|---|---|
| AC-CTP-16 | R0 全量一次（提交前/批次门禁） | OPEN | 全绿；不得与 R1 重复跑冒充 T3 |
| AC-CTP-14/18/19/20 | 补留证：`ruff`+`mypy`、`build_intervals` 默认行为、凭据扫描、文档一致性 | OPEN | 命令输出/退出码或 SQL/截图；`--replace` 未执行 |
| CTP-DECISION | 口径确认：CTP bar 宽限 5s、连续性阈值、停机时 CTP bar 不落盘、retained 保护单可触发 | OPEN（owner=product） | 确认后回写永久文档；未确认前按现有代码默认值 |

### 1.6 交易指令 DB outbox

> 永久口径见 `docs/features/system-trading.md`「交易指令可靠投递（DB Outbox）」。旧 direct publish/legacy consume/旧 CLOSE 已删除；F-10 `manual_close_runner`、`roll_executor`、保护单触发为永久例外。不得新增交易 Pub/Sub 发布点；新交易动作只能走 outbox 或 DB 任务。

| ID | 项 | 状态 | owner | 触发 / 下一步 |
|---|---|---|---|---|
| OUTBOX-DEPLOY | 硬切后下一交易时段手动 OPEN/amend 复测与收口 | PARTIAL | ops/test | 下一开盘复测手动 OPEN/amend；真实 T3 证据归档后移出本表 |

### 1.8 R-26 交易工作台

已收口（PASS(SIM)），无待办；残余 P2 见 §2。验收证据 `backend/data/acceptance/20261202/r26-batch1-ui/`，历史执行清单查 git。

### 1.9 批次 2 策略编辑器

已收口（PASS(SIM)），无待办；验收证据 `backend/data/acceptance/20261202/batch2-strategy-editor/`，历史执行清单查 git。

### 1.10 批次 3 回测多周期

已收口（PASS(SIM)），无待办；验收证据 `backend/data/acceptance/202612/batch3/`，历史执行清单查 git。

### 1.11 S10 IR 参数扫描

已收口（VERIFIED_DONE），无待办；验收证据 `backend/data/acceptance/20261210/s10/e2e-real/`，历史执行清单查 git。

## 2. P2 优化 / 观察项

| ID | 项 | 状态 | owner | 触发 / 下一步 |
|---|---|---|---|---|
| P2-06 | 重启瞬态 `ok=false` 自动恢复 | 观察项 | backend/ops | 已自动恢复，暂不抑制；出现持续阻断时再处理 |
| P2-14 | 迟到历史 `final` 不重绘 K 线非末根 | OPEN | frontend | 用户需要精确历史指标或出现误解时处理；不得每帧全量重载 |
| P2-15 | 行情列表返回瞬间长任务 | OPEN | frontend | 用户对返回手感仍不满意时拆因 SSE 重连/组件挂载/缓存重建；不得改回全量重载 |
| P2-19 | 账号切换核对入口增强 | DEFERRED | product/frontend | 用户反馈 SIM/LIVE 误切或实盘多账号启用后产品要求二次核对；另行转 UX 需求 |
| R26-UI-06 | OCO 输入无千分位 | OPEN（P2，仅记录） | frontend | 文案/格式批次按需处理 |
| R26-UI-07 | 主操作按钮青绿色与基线文字不一致 | OPEN（待主题确认） | ui/product | 以 theme 规范确认为准 |
| R26-UI-08 | 风险度绿色标记语义需确认 | OPEN（仅记录） | ui/product | 确认后再决定是否改 |
| R26-UI-09 | 买卖点密度偏高 | OPEN（仅记录） | frontend/ui | 用户反馈密集时优化 |
| R26-UI-10 | 日线 bar 标题含 `00:00:00` | OPEN（仅记录） | frontend | 按日期展示规范统一 |
| P2-OBS-01 | 760 挂单 Tab 操作列横向滚动 | ACCEPTED | frontend/ui | 用户反馈易误触/不可见时再改 |
| P2-OBS-02 | 扫描弹窗内部滚动/结果区高度 | ACCEPTED | frontend/ui | 用户需频繁滚动/双滚动条时再改 |
| P2-OBS-07 | S13 末列距容器右缘 4.02px 留白债 | ACCEPTED | frontend/ui | 判视觉拥挤或 1100 截断时再改 |
| P2-OBS-08 | S3 760 资金表头贴右缘（数值完整） | ACCEPTED | test/ui | 可选项，不阻塞 PASS |
| P2-OBS-09 | S3b 日期面板 popper 未入近景截图 | ACCEPTED | test/ui | locale 已有断言；可选项，不阻塞 PASS |

## 2A. UI 文案清理

状态：**2026-12-14 完整 PASS，无 P0/P1**。文案规范唯一真相源为 `docs/agents/product.md`「用户可见文案规范」；执行清单与历史明细已从本表清理，验收证据见 `backend/data/acceptance/20261214/ui-pass-closure/`。当前无 OPEN 文案阻塞；P2-19 DEFERRED 见 §2。

## 3. UX 摩擦日志

> 记录格式：现象用用户原话级描述（不需要术语），"翻译"列由 agent 补（违反的体验原则 + 正确范式）。
> 同类摩擦重复出现 → 提炼为 UX 规范条款（`docs/agents/ui.md` / `workflow.md` 规范提炼流程）；已关闭/已提炼的摩擦项移出本日志，历史查 git。

当前无 OPEN 摩擦项。

## 4. 需求变更批次历史

需求变更与批次实现历史已清理；当前需求状态见 `docs/features/requirements/current.md`，历史提交与验收查 git / `backend/data/acceptance/`。当前无待办项。

### 4.1 需求实施批次

无待办；历史批次（已 DONE/已收口）不在此维护。

## 5. 策略研究

> 研究结论与证据见 `docs/research/2025-pdf-alignment-probe.md`；研究纪律/已排除路线见 `docs/agents/quant.md`。当前无候选可上线策略；2026 仍留作最终 OOS。

| ID | 项 | 状态 | owner | 触发 / 下一步 |
|---|---|---|---|---|
| Q-01 | 可上线策略 edge 缺口 | BLOCKED | quant/product | 2025 六个机械假设（S1/S1-ATR/S2/S3/PDF v1/v2）均无统计稳健 edge；2026-12-19 预注册旧样本复核（2022-12-05～2024-10-18，`docs/research/2022-2024-pdf-v2-robustness.md`）：旧 roll 口径 §6 为 WM PF 1.083/Box 1.009；换月数据补全后 §7 重跑（2026-12-19，补入 2022-12～2023-07 验证事件）为 **WM PF 1.051/+166.6 万、Box PF 0.984/-40.5 万**，CI 跨 1、利润更集中于 2024-09 与 SA（剔后 WM PF≈1.00、Box 转大亏）、1 跳/边后两版均负、2022-12～2023-07 前段由正转负，五项门槛全 FAIL；用户 2026-12-20 确认先回测找策略；S-01 2R 压力全仓止盈已预注册并跑完（WM PF 1.080/+263.1 万、1 跳 0.998 仍略负、CI 跨 1、剔除后≈1.03、空头负，五项全 FAIL；探索性正向增量，不调参）；S-02 near-miss FAIL（PF 1.217/1 跳 1.126，但 p=.068/CI 跨 1/B2 负/2022-12 无交易）；不调参；S-02-A 2025 复现 FAIL；S-02 系列归档 FAIL；回测预热已补；S-03a H&S FAIL；S-03b 对称三角形 FAIL 但 PF 1.137/1 跳 1.054 为探索性正向线索；S-03b-A 2025 复现 FAIL；S-03b 系列归档 FAIL；S-03c 趋势线 FAIL；S-03 类全部检验完毕；2026-12-20 研究阶段结论（`docs/research/strategy-search-synthesis-2026-12-20.md`）：7 项预注册均无候选，S-04 按计划优先级未默认执行，用户提出 S-05（日线方向 + 30m 入场 + 5m 反向动能衰减）新假设，2026-12-20 预注册并跑完旧样本（`docs/research/s05-day-30m-5m-momentum-decay.md` §7）：16 批全 SUCCEEDED；S-05 WM 627 回合、PF 1.4019、净 +292.4 万、1 跳 1.2964、p=.0057、CI [1.114,1.733]、剔月/品种 1.284/1.359、多空/六子段正；相对 baseline WM(1.0498) 与 S-02 warmup(1.2017) 双对照均增；B2 PF .861 为负；**首次过旧样本全门槛**；S-05-A 2025 复现 2026-12-20 跑完（`s05-day-30m-5m-momentum-decay.md` §9）：16 批全 SUCCEEDED；WM 346 回合/PF 1.0377/净 +16.6 万/1 跳 0.9638/p=.799/CI [.774,1.377]，低于 baseline WM 1.0511 与 S-02 warmup 1.0746；空头 .921/H1 .897/B3 .810 负；旧样本正向未复现 → **S-05 系列归档不稳健 FAIL**；§10 时间周期诊断：日线单根绝对波动更大（0.65–0.71%）但年化 20–23%，1m 负自相关/VR<1 噪音最重，日线 VR(5d) 0.967/0.995 无强趋势证据；不调参、不读 2024Q4/2026；已补 S-04 数据支持审计（`docs/research/s04-data-support.md`，2026-12-20）：支持 OHLCV volume-profile/区间代理版；1m/5m/30m 全 30 品种仅从 2024-03-18 起（旧样本全 30 窗口 1m 1.53M 行；2025 2.64M 行）；旧样本前段仅 19 品种全期/28 品种到 2024-03-13；OI 全 null、无逐笔/L2/盘口，不支持真实筹码/盘口择优；2026-12-20 按方案 A 预注册并跑完 S-04a（`docs/research/s04a-volume-profile-pullback.md` §7；旧样本尾部 2024-03-18～2024-10-18 全 30，5m volume-profile 价值区回踩，warmup=240，baseline 同窗口重跑）：12 批全 SUCCEEDED；283 回合/30 品种/8 月，PF 0.8155、净 -65.83 万、1 跳 0.7565（负）、早段 0.511、多头 0.674、仅后段/B2 正；相对 baseline WM 1.0563 无增量 → **FAIL**；不调 profile 参数；未读 2024Q4/2026；S-06 30m 执行对照 2026-12-20 跑完（`docs/research/s06-execution-timeframe.md` §7/§8；CODE PLAN 30m 支持 `d8063f6`）：32 批全 SUCCEEDED、roll 全通过；**30m 非普适更好**：S-06 vs S-05 WM 旧样本变差（1.235 vs 1.402/1 跳 1.146 vs 1.296）、2025 变好（1.084 vs 1.038）；S-06b vs S-02 两样本小幅改善（1.233 vs 1.202；1.096 vs 1.075）但 2025 未过 PF/统计/集中度门槛；旧样本 S-06/S-06b 过门槛、2025 均 FAIL；§8 分析旧样本过/2025 失败原因（多重比较/winner curse、2025 赢家更小/成本、regime、覆盖、成本/执行）；不调参、不读 2024Q4/2026；；新 edge 来源研究（2026-12-20）：数据审计完成（`docs/research/new-edge-sources-plan-2026-12-20.md`）——日线 2015+、validated 换月事件 2020-10+（old/new price 可构造 roll yield）、2021–2024-10 可用日线窗口（25→30 品种）、无全期 OI/tick/L2；候选优先级 S-07 日线 TSMOM → S-08 carry/展期 → S-09 横截面动量；发现集 2021–2022-12-02、验证旧样本、2025 探索、2024Q4/2026 不读；**当前仅审计/方案，尚未跑新假设**；不先做 B-03/B-04。；S-07 日线 TSMOM 2026-12-20 跑完发现集（`docs/research/s07-daily-time-series-momentum.md` §7）：25 品种、19 个月（2021-05～2022-11）；1 跳净 Sharpe **0.338**、年化 +4.78%、DD -14.72%；2 跳 +4.40%；CF 占 PnL 59.05%；**D1/D4 FAIL → 归档，按预注册不读验证/2025、不调参**；只做多等权基准 1 跳 Sharpe 0.577/年化 8.15%，TSMOM 未显示独立 edge；未读 2024Q4/2026；下一项 S-08 carry/展期收益；S-08 carry/展期收益 2026-12-20 跑完发现集（`docs/research/s08-carry-roll-yield.md` §7）：19 个月（2021-05～2022-11）；1 跳 Sharpe **0.856**、年化 +14.31%、2 跳 +13.95%、DD **-16.69%**；p 贡献 49.56%、剔除后 +11.95%；**D3（DD≤15%）FAIL → 归档，不读验证/2025、不调参**；只做多基准 Sharpe 0.573/年化 8.09%；收益集中于 2022、2021 负、空腿 -12.48%；不读 2024Q4/2026；下一项 S-09 横截面动量/波动；S-09 横截面动量/低波动 2026-12-20 跑完发现集（`docs/research/s09-cross-sectional-momentum-volatility.md` §7）：S-09A 19 个月 1 跳 Sharpe 0.350/年化 +5.58%/DD -23.01%、p 占 PnL 106.29% → FAIL；S-09B 21 个月 1 跳 Sharpe -0.985/年化 -22.65%/DD -37.59%、空腿 -45.42% → FAIL；两臂均按预注册不读验证/2025、不调参；未读 2024Q4/2026；新 edge 四项（S-07/S-08/S-09A/S-09B）发现集均未过门槛；固定数据下一步计划（2026-12-21，`docs/research/fixed-data-next-phase-plan-2026-12-21.md`）：补审 86 品种——70 个旧窗口≥400 日、86 个有换月事件（2020-10 前不可重建）、日线 OI 2019–2021 后空、无 tick/L2/完整期限结构；剩唯一实质新维度为宽品种+组合风险预算，拟做一次 S-10 并设停止线；S-10 不过则转风险 overlay/人机结合/paper/接受无稳定高收益，不再换指标调参；不读 2024Q4/2026；S-10 宽品种组合/风险预算 2026-12-21 跑完发现集（`docs/research/s10-broad-portfolio-risk-budget.md` §7）：60 品种；19 个月 1 跳 Sharpe 0.743/年化 +11.41%/DD -10.14%、2 跳 +10.97%，基准 0.483/+5.59%；D1/D2/D3/D5 PASS，**D4 FAIL（2021-08 单月占 PnL 70.64% >50%）** → S-10 FAIL，不读验证/2025、不调参；停止线触发，建议 B1 风险 overlay + B3 paper 跟踪 + B4 预期管理（不继续固定数据换指标；不读 2024Q4/2026）；B 路径实测（2026-12-21，`docs/research/b1-risk-overlay-and-b-paths.md`）：60 品种等权只做多 base 2021-05～2024-09 年化 +5.58%/Sharpe .507/DD -14.40%；vol10 overlay +4.54%/.506/DD -10.98%（只降风险）；trend/carry breadth overlay 负或弱；2025 base -2.43%；B1 只适合低目标配置/风控辅助（5%–10%，非 20%）；B2 人机结合可做但不可回测、B3 paper、B4 等新数据；不读 2024Q4/2026；不重开固定数据指标搜索 |
| Q-02 | PDF 对齐探针结构性补全 | ACTIVE | quant/backend | 用户已选择先回测找策略；2026-12-20 S-01 预注册并执行完毕（`docs/research/s01-2r-pressure-tp.md` §7）：旧样本、5m、16 批全 SUCCEEDED；WM PF 1.051→1.080、1 跳/边 0.973→0.998（仍略负）、CI 跨 1、剔除月/品种 PF≈1.03、空头/早段负，五项门槛全 FAIL，仅探索性正向增量；2024Q4/2026 未读，不调参。S-02 day/均线/量能过滤 2026-12-20 预注册并跑完（`docs/research/s02-day-volume-filter.md` §7）：旧样本 8 批全 SUCCEEDED；WM PF 1.051→1.217、1 跳/边 PF 1.126（转正）、多空均正、剔月/品种后 1.14/1.17；但 p=.0676、PF CI [0.994,1.476] 跨 1、2022-12 预热无交易、B2 两形态 PF≈0.75 负 → 严格预注册 **FAIL（near-miss）**，不调参、不读 2024Q4/2026；S-02-A 2025 已见段探索性复现 2026-12-20 跑完（`s02-day-volume-filter.md` §9）：16 批全 SUCCEEDED；WM PF 1.110/净 +53.9 万、Box 1.140/+60.9 万（baseline 1.065/+97.7、1.081/+100.8），1 跳 PF 转正但净利下降、p=.43/.35、CI 跨 1、剔月/品种 PF 1.02–1.07、B2 再负、空头优势被滤掉 → 复现 FAIL；S-02 系列归档 FAIL；不调参、不读 2024Q4/2026；回测预热数据（start_date 前历史，`warmup_bars`，默认 0）已落地（2026-12-20）；S-03a 头肩底/顶（H&S）2026-12-20 预注册并跑完（`docs/research/s03-head-shoulders.md` §7）：886 回合/30 品种/23 月，PF 0.936、净 -73.97 万、1 跳/边 0.865、空头 0.831、剔除月/品种 0.87–0.90；除样本量外全门槛 FAIL；旧样本 12 批正式全 SUCCEEDED（另有 4 批实现 NameError 失败轮已披露）；不调参、不读 2024Q4/2026；S-03b 对称三角形 2026-12-20 预注册并跑完（`docs/research/s03b-symmetric-triangle.md` §7）：238 回合/30 品种/23 月，PF 1.137、净 +40.9 万、1 跳 PF 1.054（正）、2 跳 0.980；相对 baseline WM PF/1 跳均更高（增量方向 PASS）；但 t p=.563、CI [0.741,1.708]、剔月/品种 0.96/1.02、多头 0.967、2024/pre-roll 负 → 严格 FAIL，仅探索性正向线索；不调参、不读 2024Q4/2026；S-03b-A 2025 已见段复现 2026-12-20 跑完（`s03b-symmetric-triangle.md` §9）：12 批全 SUCCEEDED；127 回合/30 品种/12 月，PF 0.707、净 -48.1 万、1 跳 0.654、净胜率 17.32%、多头 .509/空头 .878、B1/B4 大亏；旧样本正向线索未复现，S-03b 系列归档 FAIL；不调参、不读 2024Q4/2026；S-03c 趋势线突破 2026-12-20 预注册并跑完（`docs/research/s03c-trendline-breakout.md` §7）：1497 回合/30 品种/23 月，PF 1.025、净 +47.0 万、1 跳 PF 0.947（负）、2 跳 0.877；相对 baseline WM PF/1 跳均更低；2024/pre-roll/full-30 负、B2 0.827、剔月/品种 0.979/0.995 → **FAIL，无增量**；至此 S-03 三类形态（H&S/对称三角形/单条趋势线）全部检验完毕，S-03 类不作为候选；不调参、不读 2024Q4/2026；2026-12-20 研究阶段结论（`strategy-search-synthesis-2026-12-20.md`）：7 项预注册无候选、成本/统计/集中度/复现均未过；S-04 按计划优先级未默认执行；等待用户选择 A 换 edge 来源 / B 做 S-04 代理 / C 停止；B-01 部分平仓已实现（2026-12-19，CODE `ctx.close(lots=N)` + IR 可选 `CLOSE.lots`）；B-02 P1 CODE 回测 resting LIMIT 已实现（`ctx.open_limit`/`cancel_order`、TTL/撤单/换月撤单）；B-02 P2a/P2b 持久化/恢复与 LIVE/SIM 接线已落地（用户限价、TTL、CANCEL outbox、换月/DRAINING、`ctx.orders`）；P2c 事件时间线标签/摘要、活动 resting 只读 API 与实例面板挂单列表已补；2025/旧样本均已见，先作探索；2024Q4 仅预注册后 sanity，2026 需用户单独授权；2026-12-20 S-01 FAIL 归档，S-02 near-miss FAIL 归档，S-02-A 2025 复现 FAIL；S-03a H&S FAIL，S-03b/S-03b-A FAIL（不稳健），S-03c 趋势线 FAIL；S-03 类全部检验完毕；研究阶段结论等待用户选择方向（`strategy-search-synthesis-2026-12-20.md`）；S-04 数据审计已完成（`s04-data-support.md`）：仅代理版可行，全 30 品种 1m 从 2024-03-18 起，OI 全 null、无 L2；S-04a 代理已跑完 FAIL（`s04a-volume-profile-pullback.md` §7）；S-05 旧样本 PASS 但 2025 复现 FAIL（不稳健），S-05 系列归档；9 项预注册均无候选 |
| Q-03 | 2024Q4 sanity / 2026 OOS | DEFERRED | quant | 触发=2025 候选过 PF≥1.2 且通过成本/集中度/统计稳健性；2024Q4 先 sanity，2026 最后由用户授权后一次性 OOS |
| Q-04 | 回测 P0-lite 剩余能力 | DEFERRED | backend/architect | 触发=已冻结的策略假设需要且 Q-02 路线确认；能力与依赖见 `docs/research/structural-completions-plan.md` §4：B-01 部分平仓已实现第一版（2026-12-19；CODE + IR；余全平 SHFE 顺序既有差异）；B-02 P1 CODE 回测 resting LIMIT 已落地（2026-12-19；含观测）；B-02 P2a/P2b 持久化/恢复与 LIVE/SIM 接线已落地（2026-12-19；ADR 见 docs/research/b02-resting-entry-p2-adr.md）；回测预热 `warmup_bars`（CODE，start_date 前历史 preload）已落地（2026-12-20）；余 B-02 P2c LIVE 报告/soak（事件时间线、活动挂单只读 API、实例面板活动挂单列表已提供），B-03 加仓、B-04 单账户资金管理、B-05 30 品种 1m 性能；30 品种 5m/8 品种 1m 已可跑；tick/盘口无数据不做真实承诺；R-10/真实保证金/T3/soak 另行 |

## 6. 工程治理

| ID | 项 | 状态 | owner | 触发 / 下一步 |
|---|---|---|---|---|
| G-03 | A1 观察项（批量落盘/水位/`ATS_TICK_FORMING`） | PARTIAL | backend/test | 真实 TQ 窗口验证 pause/restart/86 品种落盘与水位；代码/离线已完成 |
| G-04 | 交易测试基建（R1 清单、replay、第二账号/真实 CTP 多会话） | PARTIAL | test | A/B 已完成；C 依赖 NSight/TTS；D 需真实 CTP 多会话/断线环境 |
| G-06 | 测试反馈回路（r0f/mig 车道、DB fixture、迁移进程内 alembic） | PARTIAL | test | A/C/D 已完成；B 并行对连库用例未排期（实测负收益） |

### 6.1 已知限制与非目标

| ID | 项 | 状态 / 口径 | owner | 触发 / 下一步 |
|---|---|---|---|---|
| DEF-W12-01 | 账号级保证金上限 | DEFERRED（非目标）：R-10 只约束策略实例 OPEN；手工单不受限 | product/architect | 用户明确要求时另立需求 |
| DEF-W12-02 | 组合级风险预算 / 跨策略统一风险 / 自动减仓调仓 | DEFERRED（非目标） | product/architect | 新需求另立；R-10 不扩展 |
| DEF-W12-03 | R-10 真实柜台保证金率接入 | DEFERRED | backend | 柜台保证金率/结算单可得时替换估算数据源；审计/UI 标注“估算保证金率” |
| DEF-W12-04 | 全局 401 统一处理 + 登录错误可手动关闭 | DEFERRED | frontend | 触发=鉴权会话体系改造 |
| DEF-W12-05 | 场景明确后置项 | DEFERRED（非目标） | product | 多数已由后续需求承接；新需求另立，不属原 12 场景通过判据 |

## 7A. 需求矩阵动作覆盖缺口（仍 OPEN）

> 来源：`page-actions.md` × `test-coverage.md` × 需求矩阵交叉检查；只列待办，不改需求状态。

| ID | 项 | 状态 | owner | 下一步 |
|---|---|---|---|---|
| D-01 | 需求→动作映射不全：仍有行无任何 ACT；`R-17.2` 口径不一致 | OPEN | product | 逐行补 ACT，或明确标注“无页面动作（后端/非交互）” |
| D-02 | 部分动作无需求归属（`SYMBOL-ACT-11～18`、`BT-ACT-23/24`、`ACCT-ACT-20/21/25～28` 等） | OPEN | product/test | 每条标需求 ID 或“无需求”；需定性的动作由 product 确认 |
| D-03 | 页面级覆盖但无逐条测试行的动作 | OPEN | test | 先补 SETTLE/PROT 逐动作表；未补前不得以页面级 E2E 声称动作覆盖 |
| D-04 | 逐动作 GAP 项 | OPEN | test | 按 `test-coverage.md §8` 排期；优先 strategy-versions/instances-actions/delete-confirm/editor |
| D-05 | `page-actions.md` 编号口径：复用引用被单独编号，独立动作实为 310 | OPEN | product | 统计注明 313=310 独立+3 复用，或改回引用格式 |

## 8. 完成标准

- 补测项：对应验收标准 PASS + 证据路径写入本表 + product.md 当前阶段更新。
- P2：有明确修复/接受结论；接受则写原因，不再反复讨论。
- 关闭项：更新唯一状态账本 + `grep` 清理旧引用 + 同批提交；DONE/CLOSED 同批移出本表。
