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
| B-024 | 48 个首根不可安全修复日 + 2 个旧 raw5m 首根边界 | EXEMPT（数据源不可得） | backend/data（研究侧 quant 披露） | 原因：当前只有 TDX 本地 day/1m 与 TQ 免费接口；default40 内 12 日（al3/ao1/br1/eg1/sn1/ss3/zn2）首根 open/close 在日线范围外，TQ 免费 1m 仅最近 10000 根且无历史 tick/分钟源，无法安全还原；非 default40 36 日（pb22/RS9/sc2/IF1/IH1/bb1）不在研究池且部分日线 high=low。处置：保留原值、不 clamp/不伪造、不剔除样本，研究披露；2 个旧段 raw5m 边界（al 2023-08-25 23:05、ss 2023-08-22 21:00）为旧 5m 缺段/实际首根差异，按 raw5m 协议取实际首根、不伪造。复核条件：获得权威历史分钟/tick/日线或付费 TQ 全历史后，用 `repair_tdx_history.py --first-bars`/`--events` 复跑并更新清单；证据 `docs/research/strategy-revalidation-post-repair-2026-12-25.md` §1/§6、`backups/tdx-history-*`。**不写入 `data_quality_exceptions.json`**（该配置仅匹配 `verify_data` 的精确问题；48 日属跨周期/日线口径限制，`verify_data` default40 已通过）。 |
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

## 5. 策略研究

> 当前研究方法论见 `docs/research/realistic-single-account-protocol.md`，修复后重验见 `docs/research/strategy-revalidation-post-repair-2026-12-25.md`，研究纪律/已排除路线见 `docs/agents/quant.md`；旧文档归档见 `docs/research/archive/README.md`。当前口径：1M 单账户、40 个默认 RETAIL、同板块最多 1 品种；数据修复后旧段 2022-12-05～2024-10-24 已按 TDX L8 统一换月/标签/首根（48 个首根日见 B-024 EXEMPT），当前决策级主窗口仍为 **2024-11-11～2025-12-31**，全修复窗口 2022-12-05～2025-12-31 仅作预注册探索性扩展；2026 未用于策略/绩效（审计曾打印合约标签、未用于决策）。当前无实盘就绪候选；**Box 为下一轮独立验证候选**，S-02-causal 主窗口过但全修复窗口 FAIL；2026-12-25 百分比/缩放 11 臂经 Q-06 修复 v2 重测：`risk22_mfix`/`scale_025`/`scale_05` 过主窗口门槛但均不全面优于固定基线，双百分比/高杠杆 DD>25% 仍不过；主候选仍固定 22k/200k Box（v1/v2 固定路径逐笔一致）；全部结果 in-sample、非 OOS。

| ID | 项 | 状态 | owner | 触发 / 下一步 |
|---|---|---|---|---|
| Q-01 | 可上线策略 edge 缺口 | OPEN | quant/product | 当前无实盘就绪候选；2026-12-25 修复后预注册重验（`strategy-revalidation-post-repair-2026-12-25.md`）：主窗口 Box 1 跳 +102.36 万/PF1.431/DD20.62% 全门槛+随机对照通过、全修复窗口 +151.33 万/PF1.275/DD29.69% 正向；S-02-causal 主窗口 +108.40 万但全修复窗口 -25.74 万/DD55.5%/拒单 267 FAIL 不晋级；WM 基线 DD29.73% 不达标。Box 仅进入独立验证（见 Q-05），不是上线结论；2026 封存、需用户另行授权。 |
| Q-05 | Box 独立验证与下一步（S-02 全窗口失败、B-024 EXEMPT 边界） | OPEN | quant | **2026-12-27 TDX canonical 重验（`canonical-tdx-history-20261227`：历史 TDX 推断 2153 + 2026-12-10+ mainmap 53 + 2026 前段 TDX L8 指纹 439；in-sample、非 OOS；旧 raw5m 与旧 mainmap 全历史数字均仅历史/不可用）**：Box 固定基线主窗 216回合/435成交，1跳 **+120.80万/PF1.515/DD22.19%/Sharpe2.58**；0/2跳 +139.69/+101.91万；去最大月+品种 +70.77万；多/空 +36.38/+84.42万；H1/H2 +54.32/+66.48万；拒单10、最大并发6/同板块1/无重叠 → **主窗 10/10 通过**。随机对照 seeds1/2/3 1跳 -22.38/-1.99/+26.71万，中位 -1.99万、最大 +26.71万；Box +120.80万 > 中位且 >= 最大 → **随机条件 PASS**。全窗（探索性、无25%门槛）511回合/1025成交，0/1/2跳 +196.02/+152.50/+108.98万（PF 1.370/1.272/1.184），DD29.80%/Sharpe1.34，拒单4，最集中月2025-12 19.8%/ag 28.5%，去最大月+品种 +79.16万，旧段/真实段 +50.49/+102.02万；**全窗DD>25%仅作风险披露**。结论：Box 仍为主窗唯一 10/10+随机通过候选，但仅 in-sample 筛选资格，需独立验证/OOS；规则/参数未改，2026封存。旧 raw5m（主窗 +102.36/全窗 +151.33，事件集不同、主窗仅220/272相同）仅历史对照；旧 mainmap +92.90 作废。详见 `docs/research/canonical-tdx-history-revalidation-2026-12-27.md`。 **全窗补跑（2026-12-27）**：7 个原未跑全窗臂全部 SUCCEEDED（PIT40 full 经 `RLIMIT_AS=9216`+10GiB 重试成功；根因沙箱默认 6GiB AS，非容器 OOM）；全窗探索性无门槛：PIT42/CUR50/PIT45 1跳 +178.92/+165.45/+132.84万，WM +92.80、S02c +72.36、PIT40 full +49.36、S02ref +8.32万；全窗 DD 30.5%～54.9% 仅风险披露；PIT42/45/CUR50 有 universe look-ahead；非 Box 随机对照仍未跑。详见 `docs/research/full-window-reruns-2026-12-27.md`。 |
| Q-07 | PIT 品种池重建残余偏差（幸存者/滚动/全窗口） | OPEN | quant/data | **2026-12-27 TDX canonical 重验（`canonical-tdx-history-20261227`；in-sample/非OOS；旧 mainmap 全历史数字作废、旧 raw5m 仅历史）**：PIT40 主窗 221/445，1跳 **+92.64万/PF1.366/DD18.09%/Sharpe2.18**，去集中 +59.28万，多/空 +24.45/+68.19，H1/H2 +39.17/+53.47，拒单7 → **主窗 10/10 PASS**（随机对照未运行，只能记“门槛通过、随机待补”）。PIT42 +95.37万/PF1.381/DD20.19% PASS；PIT45 +75.26万/PF1.296/DD21.63% PASS；CUR50 +81.90万/PF1.303/DD22.25% PASS；均低于 Box +120.80万。PIT40 roll 297=tdx_l8_inferred 265 + tq_daily 32（PIT42/45/CUR50 新增品种历史仍 tq_daily，未逐一做 TDX 指纹；default40 研究池全部 TDX 推断）。残余偏差仍在：当前注册库不含退市、资格映射2026回填、静态冻结未滚动；**全窗已补跑**：PIT40 full（PIT_FULL as-of 2022-12-02，口径与旧 OOM 臂一致）1跳 +49.36万/PF1.084/DD30.53%、2跳 +5.34万、真实段 -1.46万、ag 占 1 跳净 88.1%、去最大月+品种 -18.18万，仅风险披露；旧 6GiB/8GiB MemoryError 根因为沙箱 RLIMIT_AS 默认 6GiB（8GiB容器仍失败），设 `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`+10GiB 后成功；PIT42/45/CUR50 全窗见 Q-08。；不调参、2026封存。详见 `docs/research/canonical-tdx-history-revalidation-2026-12-27.md`。 |
| Q-08 | 宽基 RETAIL 硬编码边界/扩池验证 | OPEN | quant | **2026-12-27 TDX canonical 重验（`canonical-tdx-history-20261227`；in-sample/非OOS；旧 mainmap 全历史数字作废）**：PIT42 主窗 **PASS 10/10**（222/447；1跳 +95.37万/PF1.381/DD20.19%/Sharpe2.25；去集中 +47.28万）；PIT45 **PASS 10/10**（219/441；+75.26万/PF1.296/DD21.63%；去集中 +27.99万）；CUR50 **PASS 10/10**（238/480；+81.90万/PF1.303/DD22.25%；去集中 +34.83万）；三池均低于 default40 Box +120.80万/PF1.515。“扩池不增益/极低流动有害、1亿日均成交额边界有依据”的定性仍成立；但旧 mainmap“PIT40/PIT42 FAIL”结论作废，旧“PIT42 过10/10”仅历史（当前 TDX 推断下也过，但事件集不同）。完整54品种分类映射复核：三池同板块最大并发1、无重叠（旧40品种 CAT 复算“是”是缺类误报）。随机对照未运行；历史事件中非 default40 新增品种仍 tq_daily（未逐一TDX指纹）；**PIT42/45/CUR50 全窗已补跑**：1跳 +178.92/+132.84/+165.45万，PF 1.315/1.222/1.281，DD 均30.53%，2跳 +132.56/+85.43/+118.17万；仅探索性风险披露，且品种集 as-of 2024-11-08/2026-12-24 覆盖 2022–2024 有 universe look-ahead，不可与 PIT40 full 直接并列；不替换 Box、不调参；2026封存。详见 `docs/research/canonical-tdx-history-revalidation-2026-12-27.md`。 |
| Q-09 | 自动跟踪品种范围（Rolling Universe）验收与部署 | OPEN | backend/frontend/test/ui/ops | 已实现：契约/严格 resolver/预览/快照/API/SDK；自动回测/逐日门禁/逐日 artifact/流式预算；实盘收盘后评估/20:30 预置/21:00 边界应用/exit-only/订阅释放/恢复；向导/详情/实例/监控/回测前端；模板特性彻底移除（2026-12-26）：前端新建向导不暴露模板选择/模板 auto，常用策略来源仅三种预设（单周期/方向+触发/多阶段）；后端删除模板 API、`template_key`/`mode=TEMPLATE`/顶层 `universe_policy`、`source_template_key` 列/唯一索引与 `TEMPLATE_*` 错误码（迁移 `b0c1d2e3f4a5`；该迁移同时将既有 seed 版本 changelog `默认模板副本` 清洗为 `初始版本`，downgrade 不恢复旧文案），仅保留内部新用户默认 seed（普通 CODE 策略，无默认 tag/来源标记）；前端模板入口移除后 Vitest 118 文件/1249 passed、vue-tsc/quality/ratchet 通过、最终受影响 E2E 20 passed/3 skipped（backtest/backtest_rolling_universe/rolling_universe_wizard/strategies_submit_guard/strategy_wizard_create/rolls；3 为截图跳过；backtest.spec 取普通策略 strategy_id；rolls 新增异常标签断言）；评审修复 `b2d1070`（exit-only 待生效重入 `PENDING_REENTRY` 不释放；staged 历史/新鲜度失败仅 defer、既有 active/exit-only 成员失败→全局 blocked `UNIVERSE_DATA_UNAVAILABLE` + `UNIVERSE_HISTORY_FAILED`；恢复/重启按 gate 以 `UNIVERSE_REMOVED`/`UNIVERSE_ENTRY_BLOCKED` 取消移出 OPEN；E 边界 apply 失败不标记并重试；IR/CODE 重入重置预热；回测右端点按最后交易日 21:00 截断；release 记录最初移出生效日）；自动名单配额上限规则（2026-12-26，工作区实现）：`max_symbols_per_instance`（用户管理页配额，默认 10）成为自动名单上限——快照仍保存全量合格成员；预览 `members` 截取并返回 `member_limit`/`qualified_member_count`（`counts` 仍全量）；自动回测创建时把创建者配额冻结进请求 `member_limit`、逐日 `active/members` 截取前 N、summary 含 `member_limit`；实盘首次种子/staged target 按实例 owner 当前配额截取；0 允许空名单；管理员同样受自动上限约束（其他配额不变）；已过新增 `backend/tests/processes/test_universe_quota_limit.py` 6 passed、相关受影响定向合并 99 passed；真实 API 配额=10 时 preview as_of=2024-11-08 返回 `member_limit=10`/`qualified_member_count=40`/前 10 且为原 40 排名前缀，配额改 12→preview 12、恢复 10→10；真实短窗 auto 回测 `bt-985e2380285f`（2024-11-11～11-29）summary `member_limit=10`、15 日 max active=10；前端配额摘要/提示断言与全量 Vitest 1251 passed、vue-tsc/quality/ratchet 通过。已过定向测试/ratchet：各批定向单测/组件测试 A 98、B 30、C 15、D 64、模板 64（历史；模板相关测试已随特性移除下线，D 另有 mock E2E 5）通过；评审修复合并定向 88 passed（回测/实盘/模板/恢复/CTP demand，含 `test_rolling_review_fixes.py`、`test_strategy_live_recovery.py`、`test_strategy_core_auto_start.py`、`test_ctp_universe_release.py`），ruff/mypy/ratchet backend 全绿（84 clones/1660 lines ≤ 基线）；前端 `vue-tsc`/quality、全量 Vitest 119 文件/1251 测试、ratchet frontend 通过（模板入口移除后 最终受影响 E2E 20 passed/3 skipped（backtest/backtest_rolling_universe/rolling_universe_wizard/strategies_submit_guard/strategy_wizard_create/rolls；3 为截图跳过；backtest.spec 取普通策略 strategy_id；rolls 新增异常标签断言），见前）；**本轮最终证据：全量 R0f 4983 passed（412.33s）；全量 `test.sh mig` 118 passed（777.19s）；`test_roll_preopen.py` 10 passed；roll 定向（含 preopen）193 passed；迁移测试 `test_roll_plan_abnormal_reason_migration.py` 2 passed；受影响 E2E 20 passed/3 skipped；backend ratchet 全绿；全量 Vitest 119 文件/1251 passed。**独立 reviewer 复审 **P0=0/P1=0，可验收**；原 P2-1..P2-5 关闭；原残留 P2-A/P2-B/进程级 recovery 接线已收口（见下）。UI 最终签收通过（`7b15d4d` 重拍后亮色三张 + 5 项 P2 复核；剩余 P2 仅 760 表格容器横滚提示/断言）；UI 审计 E2E 10 passed、67 PNG+README，证据在 `backend/data/acceptance/20261226/rolling-universe-ui/`（真实浏览器 + mock 业务接口）。真实验证（2026-12-26，开发环境）：备份 `backend/data/backups/ru_dev_20261226-092501.dump`；alembic 升至 `f0a1b2c3d4e5`（并应用 `b1c2d3e4f5a6`）；当前迁移 head `d9e0f1a2b3c4`（down_revision `b0c1d2e3f4a5`；`roll_plans.abnormal_reason`、`trigger_source` 增 `live_preopen`；新增 `test_roll_plan_abnormal_reason_migration.py`）；重启 api_dashboard/strategy_core/backtest_worker/maintenance/strategy_validation。真实 API `POST /api/universe/preview` as_of=2024-11-08 返回 40 成员且与 research PIT40 完全一致；真实 API 创建 auto CODE 策略 `stg-ea4d7cf78a57` 并运行主窗口 auto 回测 `bt-824c3566adaf`（2024-11-11～2025-12-31）：artifact 摘要 280/280 交易日 APPLIED、17 次调整、候选 union 54、成员 union 41、无 blocked/degraded/zero-member、gate 拦截 0、估算峰值≈63.4MB/预算 1536MB，gzip artifact 位于 `backend/data/backtest/bt-824c3566adaf/universe_timeline.json.gz`；该 smoke 策略非主候选，绩效指标不作研究/实盘结论；其长窗结果早于 Q-10 换月定义切换（当前 mainmap canonical；旧 raw5m 口径），与当前换月定义不可比，不作为新基线。**全量 E2E 本轮尝试（第一次，未绿）**：241 passed / 9 failed / 4 skipped；其中 4 条陈旧文案/标签断言（cost_profiles 阻断文案、strategies 日志 PENDING/换月标签、strategy_ir_detail 规则策略标签）已修复并隔离重跑 17 passed；其余 5 条（account_context 新鲜度、accounts_retained、market_quotes @real-feed、worker_soak）已修复/明确 skip（定向 4 spec 15 passed/2 skipped；无实时行情时 F-18 与 worker soak 跳过不冒充通过）；**2026-12-27 全量 E2E 重跑**：**246 passed / 1 failed / 8 skipped（20.0m）**；唯一失败 `market_responsive.spec.ts:380` 走势区缓存断言，隔离重跑 8 passed（疑似并发/负载 flake），未宣称全量全绿。**2026-12-27 收口**：P2-A 新实例无 current 帧 staged SDK 视图修复（预置帧；on_start/ctx/init payload 均见 staged，E 后清零）；P2-B 既有成员 1m 历史缺失/空 fail-closed（全局 blocked + UNIVERSE_HISTORY_FAILED），staged 缺失/空仅 defer，真实 Parquet 参数化 4 例；进程级 recovery 接线测试走 `StrategySupervisor._run_live_instance`→真实 `recover_instance_intents`（removed→UNIVERSE_REMOVED、blocked→UNIVERSE_ENTRY_BLOCKED，CLOSE/保护不变）；新增/相关 14 passed、合并定向 125 passed；R0f **4990 passed（446.38s）**。UI 审计刷新 69 PNG（50 重拍+19 旧 backtest），新增 4 张配额摘要（1440/760/暗/亮），移除旧模板截图。**仍待**：全量 E2E 唯一负载敏感 flake 复跑全绿（当前 246 passed/1 failed/8 skipped；失败项隔离重跑 8 passed）、真实 CTP 端到端、部署验证 / 独立纸面；19 张 backtest 审计截图未重拍；保留限制：滚动策略研究需预注册；换月 canonical 为 `canonical-tdx-history-20261227`（2645 条：历史 2022-12-05～2025-12-31 TDX 推断 2153 + 2026 前段 TDX L8/L9 指纹 439 + 2026-12-10 起 TQ mainmap 53；旧 mainmap 全历史 1798 条作废）；TDX canonical 下 7 个全窗臂已补跑完成（见 `full-window-reruns-2026-12-27.md`），非 Box 随机对照仍未跑；旧 raw5m 与旧 mainmap 结果均仅历史/不可比；实盘新增盘前 preopen 主路径（Q-11，真实 T3 未做），16:30 normal 自动兜底并标记异常。验收口径：验证性回测 `end_date≤2025-12-31`、2026 封存；自动跟踪基础设施非 OOS/绩效验证。详见 `docs/features/strategy-ir-and-runtime.md §16`、`docs/research/README.md`。 **2026-12-27 首次自动跟踪策略回测审计（引擎阻断，无有效绩效）**：Q-09 之前仅基础设施单测/mock/smoke，未做策略绩效。补跑 auto Box/WM（RETAIL 20d≥20亿、member_limit40、初始=PIT_MAIN40）得到 −90.70%/−87.20%；审计发现 rolling 回测 entry 成交价按未来换月 ratio 复权（ru 17930→19087=×1.06454、MA 2488→2653=×1.06647、FG 1361→1727=×1.26941），而 static raw entry，exit 相同；且 rolling 未调用 `on_signal_batch`，priority/板块上限失效（auto 同板块最大2 vs static 1、拒单492）。故 auto 结果不能当策略结论；需修 rolling 撮合 raw 价与 priority batch 后重跑（见 `docs/research/rolling-universe-auto-backtest-audit-2026-12-27.md`）。 **2026-12-27 修复并重跑（替代上条阻断状态）**：`rolling_backtest.py` 补 `order_price_type=MARKET`（entry 按下一根 raw 执行 bar 开盘价，不再用复权信号价）与 `on_signal_batch` priority 分配（恢复板块 cap=1）；新增 2 个回归测试（market fill / priority sector cap），rolling 定向 32 passed。修复后 auto 主窗（RETAIL 20d≥20亿、member_limit40、初始=PIT_MAIN40）：Box 1跳 PF1.455/+116.33万/DD17.20%/10项PASS；WM PF1.216/+65.04万/DD20.24%/9项（LONG -0.14万）；S02c PF1.405/+125.15万/DD16.23%/PASS；S02ref PF1.414/+126.81万/DD17.81%/PASS；同板块最大1/无重叠、拒单7–10。in-sample、full窗/随机/OOS 未做；Q-09 仍 OPEN。详见 `docs/research/rolling-universe-auto-backtest-audit-2026-12-27.md` §6。 **2026-12-27 无成员上限补测（仅规则门槛）**：系统无∞配额，0=空名单；临时把 quota 设 200（>候选59/合格41，等价无上限），任务冻结 member_limit=200，核对 adjustment_count=17、member_union=41、max active=41（cap40 时为26/41/40）。主窗 1跳：uncapped Box +99.93万/PF1.381/DD19.29/10项PASS；WM +69.15万/PF1.224/DD18.80/9项（LONG −2.56万）；S02c +101.69万/PF1.317/DD16.23/PASS；S02ref +103.35万/PF1.324/DD17.81/PASS。相对 capped40：Box−16.40万、WM+4.11万、S02c−23.46万、S02ref−23.46万；无上限并非更好。仍 in-sample、full/随机/OOS 未做。详见 audit §7。 |
| Q-10 | 换月事件唯一事实源与自动跟踪候选对齐 | OPEN | data/backend/quant | **2026-12-27 口径纠正并恢复 TDX 推断历史**：2026-12-26 mainmap 全历史方案作废（逐条审计 1798 事件仅 799 条事件当根 1m bar 为新合约，999 条缺新合约价/延后；见 `docs/research/canonical-mainmap-revalidation-2026-12-26.md` §14）。历史 2022-12-05～2025-12-31 恢复 TDX 推断 canonical：TDX raw 数据 + TQ 具体合约日线指纹推断 L8/L9 底层合约（**TQ 日线只用于推断真实合约，TQ mainmap 只用于 2026-12-10 起近期/实盘，不重写历史**）；default40 研究池 272 主窗/615 全窗有 bar 事件 100% 与 TDX 1m bar contract 匹配（`tdx_l8_inferred` 674），其它品种历史沿 `tq_daily` 1479；仅 2026-12-10 起 `main_contract_schedule` 53。当前 canonical `canonical-tdx-history-20261227`（schema_version=2，2645 条/86 品种），历史 <2026 与备份 `canonical-20261226-174652` 逐事件一致。维护：`rebuild_roll_events_canonical.py --apply --preserve-before 2026-12-10`（保留历史 TDX、仅重建 2026-12-10 起；备份位于 `backend/data/backups/roll/canonical-tdx-history-*`）；maintenance 已接入该参数；新增 `_merge_preserved_history`/`_filter_recent_event_bar_mismatch` 单测与 maintenance 断言。定向 roll/canonical/maintenance/scripts 测试通过（约 284+ 项）；旧 raw5m 与旧 mainmap 全历史结果均仅历史；当前重跑结果见 `docs/research/canonical-tdx-history-revalidation-2026-12-27.md`。剩余：真实 T3、独立验证/OOS、非 Box 随机对照（全窗已补跑）。 **2026 切点补正（用户提醒 TQ 1m 仅近期）**：本地 TQ 1m 自 2026-12-10 交易日覆盖全 86 品种（12-09 夜盘 21:00 起算 12-10；46 品种 12-09、27 品种 12-10、10 品种 11-23/24 等）；2026-01-01～12-09 用 TDX L8/L9 指纹推断（候选 513、稳定子集 439；default40 212；validation 288/126/25；历史同法 674/674），2026-12-10 起 mainmap 53 条（过滤 4 条 JR/PM/RI/WH 无新合约 bar）；canonical 2645 条（历史 2153 + 前段 439 + 近期 53）；cutover `2026-12-10` 与 recent mismatch gate 已入 maintenance/rebuild。研究窗口 2022-12-05..2025-12-31 历史未变，重跑结果不受影响。 **2026 前段已完成 TDX L8/L9 指纹推断**：用 TDX 日线 OHLCV/volume 对 TQ 具体合约日线指纹匹配，候选 513 条（default40 212、非default40 301）；剔除 bb/fb/op/rr/wr 74 条 L8 振荡，canonical 采用稳定子集 439 条（default40 212）；历史同法 674/674 与 backup 一致、2026 推断 2025-12 标签 920/920 一致；旧 490 forward-fill（49 条 kq.m 伪事件）全部替换；JR/LR/PM/RI/WH 无 TQ 日线跳过。 **全窗补跑与内存测试（2026-12-27）**：PIT40 full、WM、S02c、S02ref、PIT42/PIT45/CUR50 broad 七臂全窗均 SUCCEEDED；PIT40 full 旧 MemoryError 根因为沙箱 `RLIMIT_AS` 默认 6144MiB（8GiB容器也失败），临时设 `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`+10GiB 后成功（峰值 4.82GiB），测试期间停用的服务已重启；随后把本地 dev worker 持久配置为 `BACKTEST_WORKER_MEM=10g` + `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`（gitignored `.devcontainer/.env`，见 ops.md）以便后续全窗测试；非 Box 随机对照仍未跑；全窗均探索性无门槛、DD 30.5%～54.9%，详见 `full-window-reruns-2026-12-27.md`。 |
| Q-11 | 实盘换月盘前 preopen 主路径与回测时点对齐（16:30 自动兜底保留，待真实 T3） | OPEN | backend/architect/quant/ops | **用户拍板（2026-12-26）**：保留 16:30 fallback 自动移仓，不转人工、不关闭；漏检/首段后补检的计划必须标记异常。**盘前 preopen（primary）**：`roll/preopen.py` + `trade_gateway._roll_once` 每 30s；首段前 35 分钟至首段后 5 分钟均检测（`PREOPEN_LOOKAHEAD=35min`、`PREOPEN_GRACE=5min`，仅本地小时 8/9/20/21）；首段前正常计划 `trigger_source=live_preopen`、`abnormal_reason=null`；首段后 grace 内补检 `PREOPEN_LATE_AFTER_FIRST_BAR`，执行器仍用 `_next_exec_bar` 尽快执行，不再必须等 16:30。逐品种比较「history 上一交易日主力」vs「目标日显式映射（若有）否则只读 TQ 实时快照主力（不回退配置/规则）」；不同且合约有效 → `ok_live_main_contract` 事件 → `run_detection(mode='preopen', events=...)` 在首根前建计划；水位 `roll:checked:{day}:preopen` 独立 normal。长假后首日锚点修复：`_first_session_bar` 仅在 previous→target 交易日 gap 为 1（相邻）或 3（周末）用夜盘 21:00；gap 2/4+（长假后首日）取日盘 09:00 / CFFEX 09:30，避免误判非首段漏检。**16:30 normal 兜底**：保留并仍可能晚一个交易日；若复用已有 preopen 计划不重标；新建（非复用）计划 `abnormal_reason=PREOPEN_MISSED_FALLBACK`；16:30 fallback 计划仍自动移仓，不转人工。**异常/文案/迁移**：`roll_plans.abnormal_reason` nullable、`trigger_source` 增 `live_preopen`（迁移 `d9e0f1a2b3c4`，down_revision `b0c1d2e3f4a5`）；API 返回 `abnormal_reason`；换月列表显示「异常」标签+中文原因、详情显示「异常：<原因>」；触发标签 `validated_event`→「盘后补检换月」、`live_preopen`→「盘前主力检测」。无 TQ 快照/旧映射缺失/品种不是首段时跳过；`events>0` 但 `planned/reused/manual` 全为 0 时 trade_gateway 打 WARNING（检查 TQ 快照/CTP 对账/账号就绪）并打印 observations。**验证**：`test_roll_preopen.py` 10 passed（含长假后首日、5min grace、异常分类）；roll 定向（含 preopen）193 passed；迁移测试 `test_roll_plan_abnormal_reason_migration.py` 2 passed；全量 R0f 4983 passed（412.33s）；全量 `test.sh mig` 118 passed（777.19s）；backend ratchet 全绿。真实 TQ/CTP T3 仍未做，未验证前不得宣称实盘/回测已同刻验证；旧 raw5m 299/242/57 时点统计随口径切换作废，旧 raw5m 结果不可比。 |
| Q-03 | 2026 最终 OOS | DEFERRED | quant | 触发=当前现实口径候选通过预注册门槛与独立验证 + 用户单独授权；2024Q4 已纳入当前窗口（不再 sanity/不读）；2026 不用于策略/绩效/OOS；审计曾打印合约标签（未用于决策），后续审计须先截断。 |
| Q-04 | 现实单账户试点所需能力/资源 | OPEN | backend/architect/quant | 触发=S-05R 预注册/对照运行暴露的阻塞；换月事实源已切至 mainmap canonical（Q-10；旧 raw5m 事件/结果不可比）；当前关注单账户共享现金/保证金与同 bar 因果流动性优先级分配（当前基线 `priority_mode=liquidity`，无 S7；S7 veto/rank 仅探索性对照，2025 对照未改进）、待成交开仓预留品种/板块/仓数、固定/百分比风险与保证金、40 品种连续窗口的内存/耗时与拒单披露；已落地历史（B-01/B-02/warmup 等）见 archive `structural-completions-plan.md` 与 features/backend，以代码/测试/运行证据为准。 |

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
