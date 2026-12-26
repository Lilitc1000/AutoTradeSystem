# 需求实现矩阵 v2 FROZEN（五层模型 · 唯一活矩阵）

> **版本**：`v2 FROZEN 2026-11-14`。冻结点之后只做 delta（新增/改判按新 ID 或新版本），不重写全量矩阵；
> 历史版本只存在于 git 提交历史，不另立活文档、不保留旧版候选口径。
> **唯一真相**：需求状态只以本文件为准；实际行为以代码/运行/测试为准；
> `page-actions.md`、`test-coverage.md` 是**证据输入**，不定义需求状态；
> git 历史/backend/data/acceptance 是**历史账本**，不回写本矩阵；`docs/features/*.md` 只描述现状；
> `backlog.md` 只放待办/阻塞，不承担需求完成状态。
> **判定以代码与可复核证据为准**（AGENTS #8）；旧文档 DONE 不作为状态来源。
> **本次冻结只改文档**：未改代码/DB/容器，未 commit。

## 0. v2 结构与判定规则

### 0.1 五层模型

| 层 | 回答的问题 | 本文位置 | 真相源 |
|---|---|---|---|
| L1 需求源 | 用户到底要什么、哪版口径 | §1 | git 历史需求源记录、`docs/features/README.md`、`product.md` 用户偏好、本轮用户冻结原话 |
| L2 页面/旅程 | 用户在哪个页面、从哪进、达成什么 | §2 | `page-actions.md §1-§15`、`router.ts` |
| L3 动作 | 用户能点/输/拖什么，触发什么 API | §3 | `page-actions.md` 的 `*-ACT-*`（直接引用，不重编） |
| L4 语义契约 | 每个显示字段/金额/周期/分类从哪来、什么格式、空值/异常怎么显示 | §4 | 代码 + API 响应 + DB 列 |
| L5 状态组合 | 角色×数据态×品种×周期×日期×行情×策略类型的组合是否有实现与证据 | §5 | `test-coverage.md` + 代码分支 |

### 0.2 状态与证据（v2 收紧规则）

| 状态 | 定义 |
|---|---|
| `VERIFIED_DONE` | 代码实现 + 证据 ≥ T3 真实链路，或 **T2-E2E-REAL（真实浏览器 + 真实后端业务接口）**，且未发现需求缺口 |
| `PARTIAL` | 部分实现：核心子项缺失，或只覆盖部分输入/路径/状态组合 |
| `IMPLEMENTED_UNVERIFIED` | 代码存在，但只有 T0/T1 单测、组件测试，或 **T2-E2E-MOCK（后端被 `page.route` mock）** |
| `MISSING` | 未实现（静态可确认，无需运行） |
| `BLOCKED` | 外部条件不可得，不判代码失败 |
| `SUPERSEDED` | 被新需求替代 |
| `EXEMPT` | 用户书面决定不做/跳过，不计为完成、不计为缺口；须写原因、决定人与证据边界（不得冒充真实 T3） |

**v2 三条硬规则**：

1. **旧 DONE 不继承**：每条按代码与证据重判；回测/结算条目**不得因文档旧 DONE 保留 `VERIFIED_DONE`**。
   冻结时无新增真实链路证据的，只允许 `PARTIAL` / `IMPLEMENTED_UNVERIFIED` / `MISSING`；
   **冻结后新增 T2-E2E-REAL/T3 证据的，可按 §0.2 的 VD 定义升级**（2026-11-15 B1/B2/B3 回写按此执行）。
2. **E2E-MOCK 上限为 `IMPLEMENTED_UNVERIFIED`**：`page.route` mock 只能证明前端分支，
   不能证明后端字段契约（coverage §9.5）。既有判定中依赖 `strategies.spec.ts` 的 5 条因此降级。
3. **无独立证据不合并**：一个需求行内混有已实现子项与缺失子项时，必须拆子项（本轮 R-11/R-17）。

**证据等级**：`T3` 真实链路/真实行情/真机验收；`T2-REAL` 真实后端 E2E；`T2-MOCK` mock E2E；
`T1` Vitest；`T0` 仅后端 pytest/静态代码。

### 0.3 v2 总览（叶子条目，含拆分后的子项）

| 分组 | 行数 | VERIFIED_DONE | PARTIAL | IMPLEMENTED_UNVERIFIED | MISSING | SUPERSEDED | BLOCKED | EXEMPT |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| R-01～R-26（R-11/R-17/R-23 已拆子项；R-20～R-26 为冻结版需求，R-25/R-26 为 delta） | 49 | 47 | 0 | 0 | 0 | 2 | 0 | 0 |
| U-01～U-15 | 15 | 14 | 0 | 0 | 0 | 1 | 0 | 0 |
| F 用户可见 | 51 | 50 | 0 | 0 | 0 | 1 | 0 | 0 |
| S-11 子项 | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 0 |
| P2 用户可见 | 6 | 6 | 0 | 0 | 0 | 0 | 0 | 0 |
| W-MA | 3 | 3 | 0 | 0 | 0 | 0 | 0 | 0 |
| F-80 | 5 | 4 | 0 | 0 | 0 | 0 | 0 | 1 |
| **合计** | **130** | **125** | **0** | **0** | **0** | **4** | **0** | **1** |

### 0.4 冻结变更记录（历史）

当前只保留 active 状态行；冻结后的历史 delta、统计变更与验收回写查 git 提交历史与 `backend/data/acceptance/`，不在本表追加流水。

## 1. L1 需求源（原话 → 冻结口径 → 版本）

| 源 ID | 用户原话 / 需求摘要 | 冻结口径 | 来源与版本 | 处理 |
|---|---|---|---|---|
| `SRC-R11` | 「任务列表→详情；交易明细**拆交易列表 + K 线/副图买卖点**；买红卖绿平灰文字白；平多/平空区分」 | 列表与详情分离；明细拆两页；颜色/平多平空按约定 | 历史 R-11 需求源（CONFIRMED，git 历史）；`docs/features/README.md`；W12-C1 `7210f1d` | 拆为 R-11.1～R-11.12；**2026-11-15：R-11.1/2/4/6 已 VD，其余见 §6** |
| `SRC-R17` | 「右侧改交易账号按日权益曲线 + 12 项指标卡（悬浮说明/公式）；指标后端算；默认第一笔成交、可选日期范围；手动文件导入必做」 | 12 指标 + 日期范围 + 文件导入；「每日自动生成并导入」可做则做 | 历史 R-17 需求源（CONFIRMED，git 历史）；`docs/features/README.md`；W12-C1 | 拆为 R-17.1～R-17.6；**2026-11-15：R-17.1/17.2 已 VD，其余见 §7** |
| `SRC-U15` | 布局/留白/副图统一 | U-15 全局布局规范 | `docs/agents/ui.md`「全局布局规范」；`2a15cb7` | 口径不变；成交量副图仍缺口（P-08） |
| `SRC-S11` | 删除用户/账号需二次确认 + 影响说明 | 破坏性操作确认 + 级联说明 | `docs/features/README.md` S-11 | 状态见 §8.4（P-06/P-07） |
| `SRC-R10` | 策略单品种/总持仓保证金占比并纳入风控 | 默认 30%/90%，版本可覆盖；手工单不适用、平仓/保护单豁免、缺失数据 fail-closed | `system-trading.md`「R-10 策略级保证金风控（永久口径）」；C2 `e0cf3d1`（原 `wave-12-scene.md §8.2` 已随文档收口删除，git 历史保留） | 口径不变，状态见 §8.1 |
| `SRC-F80` | LIVE 只认 active 账号 CTP 行情，缺失 fail-closed | `md:last` TQ-only；CTP 账号+合约键；`quote_unavailable` | `system-trading.md / accounts.md`；`4dfdb60` | 口径不变；**E（tick 闪烁锁）已由 B1 关闭；C（LIVE 真实 CTP 无行情展示）按用户决定跳过（P-09 SKIPPED，不再补 UI 验收）；CTP subscribe/unsubscribe 已实测 `error_id=0`（`20261119/f80c-1635`）**。**2026-11-22 扩展（CTP-A～E，永久口径见 `system-trading.md`「CTP bar / 策略选源 / 保护单回退」、`system-trading.md`）**：允许 CTP 发布带 source/account 的源频道 `md.bar.ctp.*`（canonical `md.bar.*` 仍只由 tq_stream 发布）；LIVE 策略 CTP bar 优先、TQ final 回退并标 `bar_source`；保护单 TQ≤5s **reduce-only** 回退为窄例外；普通开仓/系统平仓仍只认 CTP。**SimNow 仿真 bar `canonical_eligible=false` 不落正式历史（7x24 仅调试）；生产历史 真实 CTP>TQ>TDX；不做交易资格表，无资格品种行情 CTP 优先/TQ 回退，下单由券商/CTP 拒绝**（真实 T3 未做，状态见 §0.3/§8.4）。 |
| `SRC-WMA` | 切换账号不停旧实例，旧敞口继续保护 | active + retained；取消 OPEN PENDING、保留 CLOSE | `system-trading.md`「多账号在线执行（W-MA）」；`bcfb99f` | 口径不变；W-MA-F 真实环境项见 `backlog.md §1.4`（T3-WMAF，BLOCKED 段不判代码失败） |
| `SRC-1114-LIQ` | 「流动性门槛分 10 万 / 50 万 / 散户可做；散户组内 Top20 高、21-40 中、其余低；默认选散户组高+中；UNKNOWN 不默认；前端不显示 NO_GATE」 | **门槛三组 + 散户组内评分排名**；10/50 组不参与排名；默认 = 散户组高+中；数据缺失 `UNKNOWN` 不默认；不猜 final list | 本轮用户冻结原话（2026-11-14） | 冻结为 R-20/R-21 |
| `SRC-1114-STRAT` | 「新建策略分常用策略/自定义策略；常用只表单；自定义 CodeMirror6 + PARAM_SCHEMA；表单显示 label 不显示 key；禁止 JSON；默认策略创建用户时 seed 普通策略，可编辑/删除/回测/运行，删后不重建」 | **双入口 + 新用户默认策略 seed 口径（普通 CODE）**；2026-12-26 起模板/来源/默认 tag 特殊口径移除 | 本轮用户冻结原话（2026-11-14）+ 2026-12-26 用户决策 | 冻结为 R-22/R-24 |
| `SRC-1114-MTF` | 「一个策略多规则 context→trigger，可同时 15m→3m、1h→15m；每周期独立指标/ATR；只用闭合 bar；同品种持仓归属开仓规则，平仓到 0 才释放；默认不反手/不叠加/不接管外部持仓」 | 原多周期多规则 + 持仓归属 + 默认保守开关；**配置形态（context→trigger 二段式）已由 `SRC-1115-STRATIR` 替代** | 用户原话（2026-11-14） | 实质验收语义仍由 R-23.1～R-23.8 承接；二段式配置形态标 `SUPERSEDED` |
| `SRC-1115-STRATIR` | 「重写 B8 设计，以 STRATEGY_PLAN + Strategy IR v1 / CODE 替代旧 context→trigger 二段式；取消 TTL 与兼容层；自定义代码必填 PLAN；实盘 next_open 以 tick 压测为能力门禁」 | **STRATEGY_PLAN + IR/CODE + 单根执行窗口 + 无兼容层** | 用户指令（2026-11-15） | 冻结为 R-23.1～R-23.8；设计页 `docs/features/strategy-ir-and-runtime.md` |
| `SRC-0914` | 回测报告周期/换月显示 `-`；结算总盈亏缺失；默认策略改普通用户策略 | 以 R-11.12/R-17.1/R-22 子项为验收粒度（R-22 模板/默认副本特殊口径已于 2026-12-26 移除，仅保留普通 seed），不做场景 DONE 覆盖 | 本轮对话原话（无独立文档） | 由 SRC-1114-* 细化；旧「六档 + HIGH/MEDIUM」口径已作废 |
| `SRC-1201-WB` | 「新建交易工作台：持仓/挂单/委托/成交/保护单 Tab，默认持仓，每 Tab 分页，成交按时间范围筛选；行右侧图标看详情，持仓行跳品种；挂单可撤单/改价，委托只读；保护单独立 Tab 且为唯一管理入口，旧 `/protective-orders` 直接删除、侧栏入口删除；K 线定位改为工作台内抽屉，关闭回到原 Tab/分页/筛选并高亮原行，同 bar 成交聚合标记」 | 工作台信息架构 + 工作台内 K 线抽屉；保护单唯一入口；旧入口硬删除（不重定向） | 用户 2026-12-01 确认（Phase 0 盘点） | 冻结为 R-26；实现批次与验收见 `backend/data/acceptance/20261202/r26-batch1-ui/` 与 git 历史 |

---

## 2. L2 页面/旅程

| 页面 | 路由 | 入口 | 用户目标 | 旅程（页面 → 分支） | ACT 范围 |
|---|---|---|---|---|---|
| 回测工作台 | `/backtest` | 侧栏「回测」 | 建任务、看任务列表、进入报告 | 进入 → 列表 → 点行 → `/backtest/:runId` 详情 → 交易明细 Tab / K 线 Tab → 导出/扫描/取消 | `BT-ACT-01`～`51` |
| 回测任务详情 | `/backtest/:runId` | 列表行点击/深链 | 深链、返回、单任务专注 | 进入 → 详情头（返回/导出/扫描）→ 报告指标/权益/交易明细/K 线 | `BT-ACT-10`～`16` |
| 结算工作台 | `/settlements` | 侧栏「结算」（仅 admin） | 看记录、看权益/指标、导入结算单 | 进入 → 「权益」Tab（日期范围 + 指标 + 曲线）/「结算记录」Tab（列表 + 详情/对账）→ 导入弹窗 | `SETTLE-ACT-01`～`16` |
| 策略库 | `/strategies` | 侧栏「策略库」 | 管理用户策略与实例 | 进入 → 列表 → 详情；新建时选「常用策略 / 自定义策略」 | `STRAT-ACT-01`～`16` |
| 回测新建/扫描弹窗 | `/backtest` 内 `n-modal` | 「新建回测」/「参数扫描」 | 选品种/周期/参数 | 弹窗 → 表单（品种三组 + 周期规则）→ 提交 | `BT-ACT-03`、`BT-ACT-25`～`50` |
| 交易工作台（R-26） | `/dashboard`（**方案 A：就地升级**——原 HomeView 页面路径保留为工作台；**不新增 `/trading`、不做重定向**） | 侧栏沿用总览/交易工作台入口 | 在一页内看持仓/挂单/委托/成交/保护单并完成管理 | 进入 → 默认「持仓」Tab → 分页/筛选（成交默认今日）→ 行右侧图标看详情 / 持仓行跳品种 / 挂单撤单改价 / 委托只读 / 保护单 Tab 可新建 / 成交行 K 线图标开抽屉定位（抽屉内保护线只读）→ 关闭抽屉回原 Tab/分页/筛选并高亮原行 | R-26（验收见 `backend/data/acceptance/20261202/r26-batch1-ui/` 与 git 历史） |




---

## 3. L3 动作（直接引用 PAGE-ACT）

> 本节只做「需求子项 → ACT」映射；动作细节、触发 API、边界一律以 `page-actions.md` 为准。

| 需求子项 | 相关 ACT | 动作层现状 |
|---|---|---|
| R-11.1 列表独立页 | `BT-ACT-07` | **已实现**：行点击 `router.push('/backtest/:runId')`；`/backtest` 只留列表（B2 listUrl/detailUrl） |
| R-11.2 详情独立页 | `BT-ACT-10/11/12/14` | **已实现**：`/backtest/:runId` 可深链/刷新保持；详情操作在详情路由内 |
| R-11.3 日期范围 | 无 ACT（`page-actions.md §18.1`）；新建/扫描弹窗表单控件 | **已实现**：新建弹窗起止 `n-date-picker`，payload 显式发 `start_date/end_date`（null=全历史）；列表/详情显示后端实际区间；逆序提交前阻止（前端中文提示 + 后端 422）；B6 真实浏览器 + 真实后端；**扫描弹窗同样支持起止日期（B6.5：按日过滤、逆序 422、无数据 422）** |
| R-11.4 成交行→K 线定位 | `BT-ACT-15/16`（切 Tab + `focusTs`） | **已实现**：成交行点击 → 切 K 线 Tab，`focusTs` 取选中成交；B2-retest 真实 chart `inRange=true` |
| R-11.5 任务摘要压缩 | 无 ACT（详情区摘要条） | **已实现（Q12=A）**：详情顶部摘要条 = 总收益/最大回撤/夏普/胜率/交易数一行；换月及边界价等次要信息收进 tooltip；原 6 指标卡保留；B6 760 宽断言无横向滚动 |
| R-11.6 按钮右对齐 | `BT-ACT-01/02/03`、详情按钮组 | **已验**：B2 真实浏览器详情头三按钮同一行（`tops=[171,171,171]`）；窄屏 1024/760 未单独截图 |
| R-11.7 扫描品种表单化 | `BT-ACT-43` | **已实现**：`n-tree-select` 分组多选 + 全选/清空，复用 `instrumentTree`；真实浏览器 86 全选/清空/单选；B6.5 真实 API |
| R-11.8 扫描参数/网格表单化 | `BT-ACT-45/46` | **已实现**：参数数字表单（load 当前任务 params）；网格结构化行（最多 2 参数，值列表非 JSON）；组合校验 `fast<slow`、`atr>=2`；B6.5 真实浏览器 |
| R-11.9 多周期 | `BT-ACT-28/29/30/44` | **已实现（批次 3 / A5）**：扫描弹窗为**多信号周期（1–4，checkbox）× 参数网格 × 单执行周期**；`execution_interval` 真实参与成交；候选线性串行、`signal<execution` 支持慢执行（pending + 下一根 execution bar open 重确认，非 422）、`signal>=execution` 快执行；结果行同时标注信号/执行周期、候选序号与失败列表；旧单值 `interval` 与假执行周期控件删除（`features/backtest/ScanModal.vue`） |
| R-11.10 品种分组展示 | `BT-ACT-27`（品种树） | **已实现（B7.1）**：按三组 `liquidity_group` 分组并显示计数；散户组显示评级；默认选择由 R-21 定义 |
| R-11.11 内置策略只读入口 | 无 ACT（策略库列表仅 DB 行） | `SUPERSEDED`：用户入口由新用户默认 seed 的普通策略承接（2026-12-26 起无模板/默认副本特殊口径）；**B7.2 起回测弹窗已移除固定「内置趋势策略（TREND_ATR）」** |
| R-11.12 报告字段映射 | 详情 meta/指标/权益 note | **已实现（批次 3 / A4+A5）**：详情显示执行周期/信号周期/换月三态（`backtest-meta-execution/signals/rolls`）；内置由 `interval_minutes` 推导，用户/IR 真实值，历史缺字段显示「不适用（历史任务未记录）」 |
| R-17.1 总盈亏金额 | 指标区（无独立动作） | **已实现**：后端 `metrics.total_pnl`；权益 Tab 指标卡「总盈亏 +2,948.51」 |
| R-17.2 结算两 Tab | 无独立 ACT（`SETTLE-ACT-04/09`） | **已实现**：`n-tabs`「权益 / 结算记录」；B2 两 Tab 均可达、记录详情可选中 |
| R-17.3 记录总视图 | `SETTLE-ACT-01/04` | **已实现**：「当前账号 / 全部账号」切换；本人总视图 `aggregate=true`（不带 `account_id`）= 本人现存账号（含停用）+ `account_name`；无激活账号也可用；admin 全量才出现 `account_id=null` 的“已删除账号”行；B6/b6-retest 真实 API + 真实页面 |
| R-17.4 记录明细 | `SETTLE-ACT-04/09` | 「结算记录」Tab 详情：标签/4 指标/资金/持仓差异；B2 真实记录详情已验（对账通过） |
| R-17.5 权益+指标+日期 | `SETTLE-ACT-05/06/07/08` | 有；B2 真实 `equity-curve` 200 + 13 指标已验；日期预设/自定义切换未验 |
| R-17.6 文件导入 | `SETTLE-ACT-11`～`16` | 有；仅 E2E-MOCK；B2 未验真实文件导入 |
| R-20 门槛分组 | `BT-ACT-27` | **已实现（B7.1）**：`GET /api/market/instruments` 返回 `liquidity_group` 三组（`GATE_500K`/`GATE_100K`/`RETAIL`），`NO_GATE` 只序列化为 `RETAIL`；前端树三组 + 计数、无内部 key；真实 86：9/18/59（b71-real） |
| R-21 散户组评分与默认 | `BT-ACT-03`、`BT-ACT-27` | **已实现（B7.1）**：仅散户组按 20 日日均成交额排名 Top20 高 / 21-40 中 / 其余低；默认 = 散户高+中（真实 40）；`UNKNOWN` 不默认；门槛组不参与排名 |
| R-22 新用户默认策略 | `STRAT-ACT-01`、`STRAT-ACT-16` | **已调整（2026-12-26）**：模板/默认副本特殊口径与来源列已移除；用户创建/bootstrap 时 seed 普通 `type=USER`、`kind=CODE` 策略（无默认 tag/来源标记/单副本 409），可编辑/删除/回测/运行；删除后不重建；回测/扫描显式 `strategy_id` |
| R-23.1 PLAN/IR 契约与编译 | `STRAT-ACT-12`（详情/编辑入口）、`STRAT-ACT-01`（Wizard）；validate/expand 为后端契约 | **`VERIFIED_DONE`（B8-A + B8-F-01）**：PLAN/IR schema、validate、compile/`compiled_hash`、`kind/plan/ir` 已实现；真实 API 负路径 8 项 422（错误码/`path` 正确，`20261118/b8f/f01`）+ expand 200 且回灌 `compiled_hash` 一致；定向 pytest 121 passed |
| R-23.2 多周期多品种运行时 | `BT-ACT-28/29/30`（信号/执行周期）、`STRAT-ACT-12` | **`VERIFIED_DONE`（PASS(SIM)）**：IR 回测真实 `15m→3m`、`60m→15m`、rb+IF 双品种（lookahead/execution PASS，`20261118/b8f/f02`）、per-symbol/rule 状态/闭合 bar 已实现；**新增 3 个 IR 注入用例（断线/缺口按 `(symbol,rule)` 隔离、恢复不补历史不重复决策、无未来函数/迟到丢弃）**；但注入的是 bar 缺口而非真实网络断线，仍不升 VD |
| R-23.3 执行语义（trigger≠execution/next_open/无 TTL/异常取消） | `BT-ACT-28/29/30/44`；实盘执行无页面动作（后端） | **`VERIFIED_DONE`（PASS(SIM)）**：真实 IR/CODE SIM 1m→1m `next_open` 成交、单根执行窗口、无 TTL、恢复取消/UNKNOWN 撤单；tick 压测三档 + 86×30min PASS（`20261116`）；LIVE 能力门禁已于 2026-11-24 设为 `PASS` 并重载；**用户 2026-11-25 裁定 LIVE 子段以 PASS(SIM) 计，不再等真实实盘账号** |
| R-23.4 持仓归属与保守策略 | `STRAT-ACT-12`（实例状态/归属只读展示） | **`VERIFIED_DONE`（PASS(SIM)）**：并发同品种 ownership 仅 1 行、CODE 下单前 `OWNERSHIP_CONFLICT` 阻断、SIM 重启对账（差异注入）真实 PASS（`c5-day-final`）；**2026-11-20 手工平到 0 释放 ownership T3 PASS**（`20261120/r234-limited`：实例 LONG FILLED @9858 → 手工平 @9855 → `OWNERSHIP_RELEASED external=true reason=FLAT` → 柜台 0 仓）、**外部持仓不接管 T3 PASS**（`20261120/r234-external`：外部 1 手、ownership 0 行；IR 实例 3 根 bar `RECOVERY_OPEN_BLOCKED`、实例订单 0/ownership 0、柜台未加仓）；**仍 PARTIAL：换月代码已实现并提交（`46e2bdf` 后端 RollPolicy/RollPlan/回测/检测/执行/API、`258154f` 前端 `/rolls`、`8a1c39a` 换月后 CLOSE 按 ownership 合约报单；stash 已重放并 drop），后端已部署 SIM、主库迁移 `c7d8e9f0a1b2`，但真实 T3 未验（W-RC-R20～R28 待交易时段）、成本模型与前端保护单/策略/持仓联动标记未完成；账号隔离 BLOCKED**。不得因两子场景 PASS 升 VD |
| R-23.5 自定义代码 SDK/OrderIntent/风控 | `STRAT-ACT-01`（新建自定义策略）、`STRAT-ACT-12` | **`VERIFIED_DONE`（B8-C + 真实 bwrap + T3 总线）**：SDK v2/OrderIntent/沙箱 live worker 已实现，CODE SIM 执行链路真实 PASS（`20261118/c5-day-final`）；真实 bwrap 5 用例（私有属性代码无法启动、绕过 `ctx` 负数手数被父进程复核拒绝、直接 OPEN 抢归属被拒、直接 CLOSE 平他人被拒、篡改运行态状态被拒）零 intent；**新增 `TestRealBwrapZeroTradeOrderBus` 4 passed**（真实 bwrap、不 mock `SandboxProcess`，走生产 `StrategySupervisor._consume_live_bars`；总线替身断言 `publish_order_command` **零调用**、落库 intent 为空）：私有属性、负数手数 `LOTS_INVALID`、抢归属 `POSITION_HELD_BLOCKED`、平他人 `NO_POSITION` 均零 `trade.order`/零 intent（合法规则 A 的既有一单除外）。总线为断言「不发布」的替身而非真实 Redis 消费，已如实记录；测试工作区未提交 |
| R-23.6 可观测性（状态事件/时间线） | `STRAT-ACT-12`（实例监控）、回测详情时间线（无 ACT） | **`VERIFIED_DONE`（B8-B/C/D + B8-F-03 + 本轮 P-31 修复）**：state/events/ownership API 与回测 timeline 真实（1540/476/2646 条）；真实浏览器规则页 + 实例状态面板 2 passed（`20261118/b8f/f03`）；**规则卡动作改用 `irActionLabels` 回查完整 IR（`irRuleActions` 遍历 `state.on[].actions`），真实浏览器 wizard/IR 规则卡断言 `开多（按风险）` 且无 `undefined`，Vitest 25 passed；未声明字段由 Vitest 覆盖；P-31 关闭；**前端修复与测试仍在工作区未提交** |
| R-23.7 数据模型/迁移/版本兼容/旧运行时退役 | 无页面动作（后端/迁移/运维） | **`VERIFIED_DONE`（B8-A/E + B8-F-03）**：四表/新列/旧 pending 归档/旧运行时删除/LEGACY 只读；LEGACY 实例启动真实 422 `LEGACY_STRATEGY_RETIRED`，supervisor 实际拒绝并写 `strategy.live_rejected` + `risk_events P1`；首 IR SIM 实例 STARTING→RUNNING（`20261118/b8f/f03`） |
| R-23.8 回测/验收样例（15m→3m、1h→15m、多品种、lookahead） | `BT-ACT-28/29/30/44` | **`VERIFIED_DONE`（B8-B/D + B8-F-02）**：真实回测 A rb 15m→3m（lookahead 19254 PASS、execution 288 PASS、timeline 1540/302 成交）、B rb 60m→15m（lookahead 6018 PASS、timeline 476/92）、C rb+IF 双品种 15m→3m（lookahead 32808 PASS、IF 事件 1106、timeline 2646/518）；`next_open` 09:30 信号→09:33 执行 bar open 成交（`20261118/b8f/f02`） |
| R-24 新建策略双入口 | `STRAT-ACT-01`（新建） | **已实现**：常用策略仅三种预设（单周期/方向+触发/多阶段，表单生成 IR）/ 自定义策略 CodeMirror6 + `PARAM_SCHEMA` 结构化参数；label 中文、无 JSON 输入；2026-12-26 模板 API/来源/兼容已彻底移除（见 §7.1.5 注记） |
| R-25 账号认证开关（`auth_required`） | `ACCT-ACT-*`（创建/编辑账号表单，已提交 `e1108e2`） | **`VERIFIED_DONE`（`fa9d25f` 后端 + `e1108e2` 前端）**：默认 true；false 可空 AppID/AuthCode、空值不加密不回显、CTP 仍发空认证；编辑省略不改、`false→true` 缺值 422。前端开关/联动/卡片标签已提交；**真实浏览器 E2E 2 passed**（临时账号 false 创建、编辑回显、`false→true` 前端中文拦截 0 PUT、真实后端 422 中文且不写库、SimNow 默认 true、恢复原 active）+ Vitest `accounts_auth_required.spec.ts`；**E2E 用例文件 `frontend/tests/e2e/accounts.spec.ts` 仍在工作区未提交** |

---

## 4. L4 语义契约

### 4.1 回测任务与报告

| 显示项 | 来源 API / DB | 格式 | 空值 / 异常口径 | 现状 |
|---|---|---|---|---|
| 任务状态/进度/错误 | `GET /api/backtest/runs` → `backtest_runs.status/progress/error` | 中文状态映射 + `%` | `error` 非空显示错误条；状态未知原样 | 正常 |
| 任务创建/开始/结束时间 | `backtest_runs.created_at/started_at/finished_at` | 本地时间 `YYYY-MM-DD HH:mm` | `null` 不显示 | 列表只显示 `created_at`，未显示起止 |
| 回测区间 | `backtest_runs.start_date/end_date`（创建=创建时刻，完成后=权益首尾） | 列表/详情 `YYYY-MM-DD`，双端 `A ~ B`、单端 `A 起`/`B 前`、缺失 `--`（浏览器本地日） | 旧后端缺字段 → `--` | **已映射**：新建可选区间（自然日含起止），列表/详情展示后端实际区间；**注意**页面「区间」是实际数据首尾，可能比用户所选自然日窄/晚（B6 观察：选 2015-01-01~03-31 显示 2015-01-06~04-01），不属于缺陷（R-11.3）；**扫描接口同样接受 `start_date/end_date`**（B6.5：按日过滤，逆序 422，无数据/不足 2 根同步 422） |
| 总收益/回撤/夏普/胜率/交易数 | `backtest_runs.report.metrics.*` | 百分数 2 位 / 比率 3 位 | 缺失 `--` | 正常 |
| 执行周期 | `report.config.execution_interval` + `execution_interval_applicable` | 字符串 | `applicable=false`/缺失 → 「不适用（历史任务未记录）」 | **已映射（批次 3 / R-11.12）**：内置由 `interval_minutes` 推导（`60m`/`4h`/`day`，不再生成 `1h`），CODE/IR 用真实执行周期；旧报告缺字段不回填 |
| 信号周期 | `report.config.signal_intervals[]` + `signal_intervals_applicable` | `join(" / ")` | 空数组/`applicable=false` → 「不适用（历史任务未记录）」 | **已映射（批次 3 / R-11.12）**：内置为 `[推导周期]`，CODE/IR 为真实信号周期列表 |
| 换月调价方式 | `report.config.roll_adjust` | 字符串 | 缺失 → 「不适用（历史任务未记录）」 | **已映射（批次 3）**：内置/CODE/IR 统一 `roll_*` meta；无换月数据/无事件/区间无事件/真实事件四态可区分 |
| 换月计数/校验 | `report.config.roll_count/roll_executed_count/roll_applicable/roll_status/roll_reason` | 整数 + 三态 | 缺失 → 「不适用（历史任务未记录）」；**不得填 0** | **已映射（批次 3 / R-11.12）**：`UNAVAILABLE/NO_ROLL_DATA`、`NOT_APPLICABLE/NO_EVENT_DATA`、`APPLIED/NO_EVENT_IN_RANGE`、`APPLIED`；历史报告只有 `roll_count` 时显示次数并标注「历史任务未记录适用性」 |
| 换月边界来源 | `roll_tqsdk/roll_mapping_exceptions` | 整数告警 | 缺失不显示 | 内置回测无 |
| 换月事件表 | `report.config.roll_events[]` | 表格（合约/日期/来源） | 空不渲染 | 仅用户策略 |
| 品种门槛分组 | `GET /api/market/instruments` → `liquidity_group` / `liquidity_group_label` / `liquidity_meta.default_symbols` | **三组：50 万门槛（`GATE_500K`）/ 10 万门槛（`GATE_100K`）/ 散户可做（`RETAIL`）**；组标题带计数 | `NO_GATE` 只序列化为 `RETAIL`，**前端不显示 `NO_GATE` 或内部 key**；未注册/无评分 → `UNKNOWN` | **已实现（B7.1）**：硬编码交易所适当性映射 + 来源元数据；真实 86 = 9/18/59；b71-real 真实浏览器三组树 + 计数 |
| 散户组评级 | 散户组内 `retail_score` / `retail_rank` / `retail_grade` / `retail_grade_label` | 高 / 中 / 低（Top20 / 21-40 / 其余）；并列按品种代码升序、不共享名次 | 未评分/数据缺失 → `UNKNOWN`（`NO_SCORE`），不参与排名、不默认 | **已实现（B7.1）**：真实 86 散户组 HIGH 20 / MEDIUM 20 / LOW 14 / UNKNOWN 5；UNKNOWN 仅 tooltip 原因、无可见徽标（非阻塞口径差） |
| 品种默认勾选 | `liquidity_meta.default_symbols`（后端权威）；`lib/instrumentGroups.ts` | 多选树；`default_selected` 标记 | 无品种 → 重试；stale 快照 → 提示且默认空、可手动选 | **已实现（B7.1）**：默认 = 散户组高+中，真实 **40**；门槛组 27 个不默认；stale 分支仅旧 fixture 证据、真实数据无 `stale`（非阻塞） |

**契约结论（2026-12-04 批次 3 收口）**：该契约缺口已关闭。三路报告统一经 `report_meta` 输出
`execution_interval`/`signal_intervals`（含 `*_applicable`）与 `roll_applicable/roll_status/roll_reason/roll_count/roll_executed_count`；
内置周期由 `run.interval_minutes` 推导，CODE/IR 输出真实值；换月缺失不再以 `0`/`-` 冒充，
旧报告缺字段由前端显示「不适用（历史任务未记录）」（后端不伪造）。R-11.12 → `VERIFIED_DONE`。

### 4.2 结算

| 显示项 | 来源 API / DB | 格式 | 空值 / 异常口径 | 现状 |
|---|---|---|---|---|
| 记录列表 | `GET /api/trading/settlements` → `settlements(date,source,diff_summary,imported_at)` | 日期 + 来源名 + 持仓数 | 无记录空态；失败清空+错误+重试 | 有；`limit=50` 无分页；位于「结算记录」Tab |
| 记录账号范围 | 本人单账号：`account_id=activeId`；本人总视图：`aggregate=true`（无 `account_id`）；admin：`aggregate=true` 全量 / `owner_id` 聚合 | — | 本人无 active：单账号视图空态，「全部账号」仍可用 | **已实现**：本人总视图只含本人现存账号（含停用）；`account_id=NULL` 历史行仅 admin 全量返回（`account_name=null`→“已删除账号”）；`aggregate` 与 `account_id` 同传 422（R-17.3） |
| 对账通过/差异 | `diff_summary.ok` | 标签「通过/差异」 | 缺失按差异处理 | 有 |
| 结算权益 | `diff_summary.equity` | 金额 2 位 | 缺失 `--` | 有 |
| 资金字段 | `diff_summary.balance/available/margin/commission…` | 金额 | 无字段显示「无资金字段」 | 有 |
| 持仓差异 | `diff_summary.position_diffs[]` | 逐条合约/方向/本地/结算 | 无差异显示「一致」 | 有 |
| 权益曲线点 | `GET /settlements/equity-curve` → `points[{date,equity}]` | 日粒度，不插值 | 无数据空态 | 有 |
| 12 项指标 + 总盈亏 | 同上 `metrics`（后端 empyrical-reloaded） | 比例 ×100 + `%`；金额/次数格式化 | `null` → `--`（不得伪装 0） | 有；现为 **13 项**（含 `total_pnl`）；指标按交易日归日（B3.5） |
| 缺失日提示 | `missing.days_without_equity` | 文案 | 无缺失不显示 | 有 |
| 总盈亏金额 | `metrics.total_pnl`（= 期末权益 − 期初权益；与权益曲线同源） | 金额 2 位 | `null` → `--` | **已实现**；B2 真实页面 `+2,948.51` |
| 自动导入 | `trade_gateway` 15:30 快照 `source=ctp:<id>`；第三批 `settlement_fetcher` 服务端拉取正式单（G/D 双通道） | 列表来源映射账号名；同账号同日有正式单时隐藏快照 | 账号不存在 → 「CTP 柜台」 | 有；快照 15:30（覆盖国债 15:15 收盘）。**2026-11-19：SimNow 7x24 前置 `ReqQrySettlementInfo` 连续 9 天（11-11～11-19）`ErrorID=0` 无 `Content`**；**2026-11-25：自动拉取代码/离线完成、CITIC 真实单已导入，真实 CTP T3 未做，B-018 记 `PARTIAL`（`backlog.md B-018`/`§1.4 T3-SETTLE`）** |

### 4.3 策略库（R-24；模板/默认副本特殊口径已于 2026-12-26 移除）

| 显示项 | 来源 API / DB | 格式 | 空值 / 异常口径 | 现状 |
|---|---|---|---|---|
| 新用户默认策略（普通 seed） | `GET /api/strategies` → `type=USER`、`kind=CODE`；`web_users.default_strategy_seeded_at` | 普通策略同形展示（**无「默认」tag**、无来源字段）；详情参数中文 label | 用户创建时 seed；seed 失败整体回滚（fail-closed）；删除后 `default_strategy_seeded_at` 不重置、策略 0 且不重建 | **已实现**；2026-12-26 起为普通 CODE 策略，`default_strategies.py` 仅保留内部 seed 常量 |
| 模板 API（已移除） | 无 `GET /api/strategies/templates`；`POST /api/strategies` 不再接受 `template_key`/`mode=TEMPLATE`/顶层 `universe_policy` | — | `/templates` 落入 404；未知字段/非法 mode → 422；无模板错误码/409/默认 tag | **已移除（2026-12-26）**；迁移 `b0c1d2e3f4a5` 删 `source_template_key` 列与唯一索引，既有策略保留为普通策略；同时将既有 seed 版本 changelog `默认模板副本` 清洗为 `初始版本`（downgrade 不恢复旧文案） |
| 自定义策略参数 | `PARAM_SCHEMA`（前端 `ParamSchemaEditor` + `paramsSchema.ts`） | 表单显示 `label`/`title`，不显示字段 key；类型 int/float/bool/string | 缺 label → 422 `PARAM_SCHEMA_LABEL_REQUIRED`（中文「参数定义缺少显示名称」）；新建路径无 JSON textarea | **已实现**；CodeMirror6 真实 `.cm-editor` |
| 删除阻塞 | `DELETE /api/strategies/{id}` | 中文 409 提示 | 仅 `PENDING`/`RUNNING` 回测阻塞（`STRATEGY_IN_BACKTEST`）；实例阻塞（`STRATEGY_HAS_INSTANCES`）；历史 `SUCCEEDED/COMPLETED` 不阻塞 | **已实现**；历史回测保留策略名称快照 |
| 回测策略下拉 | `GET /api/strategies` | 默认选中列表第一条用户策略（不按来源/默认标记区分）；提交显式 `strategy_id` | 无用户策略 → 提示且提交禁用；缺失 `strategy_id` → 422 `STRATEGY_REQUIRED`；不再出现「内置趋势策略（TREND_ATR）」 | **已实现**；后端显式必填，前端只做普通第一条选择 |

### 4.4 R-23 Strategy IR/PLAN 运行时契约（**已实现，子项已 VD**）

> 本节由「计划」转为当前契约；实现见 `docs/features/strategy-ir-and-runtime.md` §9/§10、`backtest.md`。状态按 §7.1.4 逐项证据判定，未达 VD 的子项不因本节可显示而升级。

| 显示项 | 计划来源 API / DB | 格式 | 空值 / 异常口径 | 现状 |
|---|---|---|---|---|
| 版本 kind | `GET /api/strategies/{id}` → `kind` | `IR` / `CODE` / `LEGACY` 中文化（IR 策略 / 自定义代码 / 历史策略） | 缺失 → 「未声明」；`LEGACY` 只读 banner | **已实现**（B8-A/D）；LEGACY 启动拒绝真实 422 + supervisor 拒绝/RiskEvent（B8-F-03，R-23.7 VD） |
| STRATEGY_PLAN 摘要 | `plan` / `plan_snapshot`（`source=form_generated/custom_code`） | 规则名/摘要/执行周期；标注来源 | `plan=null` → 「未声明」；不得据摘要推断执行 | **已实现**（B8-A/D）；真实浏览器规则页已验（B8-F-03）；规则卡动作文案已修复，`irActionLabels` 回查完整 IR，无 `undefined`（P-31 关闭） |
| 规则与周期 | `plan_snapshot` + `runtime_config` | 规则 id/名称、评估周期、执行周期 | 缺失 → 「未声明」，不得用单 `signal_intervals` 冒充 | **已实现**（B8-B/D）；真实回测报告已返回 rules/timeframes |
| 执行状态 | `strategy_order_intents` + 状态事件 | 待执行/执行中/已成交/已取消 + 取消原因 | 无 intent → 「无」；不得前端推算成交 | **已实现**（B8-B/C）；SIM 真实 intent/撤单/UNKNOWN 已验 |
| 持仓归属 | `strategy_position_ownership` | 规则、合约、方向、剩余数量、获得时间 | 无活动归属 → 空列表（不返回 null 项） | **已实现**（B8-B/C）；并发阻断/重启对账真实 PASS |
| 品种×规则状态 | `GET /api/strategies/instances/{id}/state`（Redis 当前态 + DB 回源） | machine_state/phase/reason/cooldown/data_gap | 未声明字段 `null` + `declared=false` → 「未声明」 | **已实现**（B8-C/D）；实例状态面板真实浏览器已验（B8-F-03）；未声明字段展示未逐一验 |
| 状态事件/时间线 | `.../events`、`/api/backtest/runs/{id}/timeline` | 分页、按 event_type/symbol/rule 过滤；与成交对齐 | 无事件 → 空态；旧报告显示「旧版本任务无时间线」 | **已实现**（B8-B/C/D）；真实 timeline 1540/476/2646 条（B8-F-02） |
| 回测报告扩展字段 | `backtest_runs.report.config` | `kind/plan_schema_version/plan_hash/plan_source/ir_schema_version/compiled_hash/rules/lookahead_check/execution_price_source/intent_cancelled_reason` | 缺失 → 「未声明」；不得填 0/false | **已实现**（B8-B/D）；真实报告 `lookahead_check/execution_check=PASS`、rules/timeframes/timeline 齐全（B8-F-02） |
| 隐藏 `LEGACY` 版本 | 详情 `runnable=false`、`plan=null`、`ir=null` | 「历史策略（只读，需迁移）」 | 启动/重跑 → 422 中文提示 | **已实现**（B8-A/E）；LEGACY 实例启动真实 422 `LEGACY_STRATEGY_RETIRED` + 审计/RiskEvent（B8-F-03，R-23.7 VD） |

---

## 5. L5 状态组合矩阵与覆盖缺口

### 5.1 组合轴

`角色`（本人 / admin 本人 / admin 他人只读）× `数据态`（正常 / 空 / 部分失败 / 错误 / 过期）×
`品种`（单 / 多）× `周期`（单 / 多）× `日期`（有 / 无）× `行情`（可用 / 不可用）×
`策略类型`（常用 / 自定义；新用户默认策略同属普通用户策略，无单独类型/标记）。

### 5.2 回测（12 个必测组合）

| # | 组合 | 期望行为 | 现有证据 | 覆盖 |
|---|---|---|---|---|
| B1 | 本人 / 正常 / 多品种 / 单周期 / 无日期 / 内置 | 报告 6 指标 + 交易明细 + K 线 | `backtest.spec.ts`（真实后端）+ B2 真实页面 | ✅ E2E-REAL |
| B2 | 本人 / 正常 / 多品种 / 多周期 / 无日期 / 用户 | 信号周期/执行周期/换月链路可见 | `backtest_settlement.spec.ts:506`（mock） | 🟡 E2E-MOCK |
| B3 | 本人 / 空 / 无任务 | 「还没有回测任务」 | `backtest.spec.ts` 间接 | 🟡 部分 |
| B4 | 本人 / 错误 / 列表 500 | 错误条 + 重试 | 无 | ❌ GAP |
| B5 | 本人 / 部分失败 / 报告成功但成交失败 | `Promise.allSettled` 独立错误 | `:350-504`（mock） | 🟡 E2E-MOCK |
| B6 | 本人 / 过期 / 运行中轮询 | 进度更新、取消可用 | `backtest_settlement.spec.ts:298` | 🟡 E2E-MOCK |
| B7 | 本人 / 行情不可用 / K 线 bars 失败 | 错误条 + 空态 | 无 | ❌ GAP |
| B8 | admin 他人只读 / 正常 | 范围/指定用户，只读 | 无（仅单测断言普通用户无 scope） | ❌ GAP |
| B9 | 单品种 / 多周期 / 有日期 | 日期区间与多周期组合 | B6 真实浏览器 + 真实后端：单品种用户策略 15m 信号 + 1m 执行、短区间/含换月/无区间三组真实任务与详情区间；**多信号周期 × 日期组合未单独验** | 🟡 部分（日期已 E2E-REAL，多周期×日期未验） |
| B10 | 成交行点击 → K 线定位 | 聚焦对应 bar | B2-retest：真实 chart 视窗 `inRange=true`，两笔 2015 成交均定位 | ✅ E2E-REAL |
| B11 | 内置策略 / 报告字段 | 周期/换月显示正确 | 批次 3：内置报告周期由 `interval_minutes` 推导、换月三态（`backtest-meta-*`），历史报告显示「不适用（历史任务未记录）」；证据 `20261203/batch3-backtest/report-meta-{applied,legacy}.png` + `report_meta.spec.ts` | ✅ E2E-REAL（报告 meta） |
| B12 | 扫描 / 表单化 / 多周期 | 无 textarea、分组多选、多周期 | 批次 3：多信号周期 checkbox × 参数网格 × 单执行周期，候选预览/线性执行/结果两周期/失败列表；`backtest_multitimeframe_scan` **3 passed**（隔离栈真实后端契约，扫描响应为确定性 fixture） | ✅ E2E-REAL（扫描契约；真实数据成功率归 test） |

**回测覆盖统计**（批次 3 后）：E2E-REAL 4（B1/B10/B11/B12）、E2E-MOCK 3（B2/B5/B6）、部分 2（B3/B9）、GAP 3（B4/B7/B8）。

### 5.3 结算（8 个必测组合）

| # | 组合 | 期望行为 | 现有证据 | 覆盖 |
|---|---|---|---|---|
| S1 | admin 本人 / 正常 / 单账号 / 有日期 | 记录 + 权益 + 12 指标 | B2 真实浏览器：两 Tab、`total_pnl`、13 指标、真实 `equity-curve` 200 | ✅ E2E-REAL |
| S2 | 普通用户 / 正常 | 可看本人，导入被拒 | 无 E2E（S2 结算页普通用户未验；P2-01 已由 B1/B3c 关闭） | ❌ GAP |
| S3 | admin 他人只读 / owner 聚合 | 只读横幅 + 汇总记录 | 真实 API 已验（b6-retest `20-admin-owner.json`：`scope=owner`、只含该 owner 记录）；**页面无 E2E** | ❌ GAP（仅 API 证据） |
| S4 | 本人 / 多账号 / 总视图 | 跨账号汇总 | B6/b6-retest：普通用户 `aggregate=true` 真实 API 返回本人两账号（含停用）、不返回 NULL 行；真实页面切「全部账号」；E2E B6-3 | ✅ E2E-REAL |
| S5 | 空 / 无激活账号 / 无记录 | 空态 + 前往账号页 | 无 | ❌ GAP |
| S6 | 错误 / 列表失败 / 导入失败 | 错误条 + 重试 + 弹窗内错误 | 部分（导入弹窗有） | 🟡 部分 |
| S7 | 部分 / 权益缺失日 | 缺失提示，不插值 | `:568`（mock） | 🟡 E2E-MOCK |
| S8 | 过期 / 对账快照滞后 | 明确标注快照时间 | 无（仅 `imported_at`） | ❌ GAP |

**结算覆盖统计**（B6 后）：E2E-REAL 2（S1/S4）、E2E-MOCK 1、部分 1、GAP 4（S2/S3/S5/S8）。

### 5.4 状态覆盖缺口汇总

- 回测 12 组合中 **3 个无证据（B4/B7/B8）**；报告字段映射（B11）与扫描多周期（B12）已由批次 3 关闭（R-11.9/R-11.12 → VD）；成交定位（B10）由 B2-retest 关闭，日期组合（B9）由 B6 部分关闭（多周期×日期未验）。
- 结算 8 组合中 **4 个无证据（S2/S3/S5/S8）**，功能缺失 0；两 Tab/总盈亏（S1）、本人多账号总视图（S4）已由 B2/B6 关闭。
- 角色维度：账号页 owner 只读已有真实页面（B1）+ 真实 HTTP（B3c）证据；**结算页 admin 他人 owner 聚合仍无 E2E**。
- 过期维度：行情 quality 锁已有 B1 单测 + 真实页面证据（unavailable 不被 tick 升级）；回测轮询、结算快照滞后仍无证据。
- 新增维度（门槛三组 / 散户评级 / 常用策略 / 多周期多规则）：**门槛三组、散户评级与默认选择已由 B7.1 真实 API + 真实 Chromium 覆盖（R-20/R-21/R-11.10）；常用/自定义策略已由 B7.2 真实 API + 真实 Chromium 覆盖（R-22/R-24）；**默认副本/模板特殊口径已于 2026-12-26 移除，仅保留普通 CODE seed**；**多周期多规则（R-23）已由 B8-F 补齐真实 IR 回测（rb 15m→3m、rb 60m→15m、rb+IF 双品种）、LEGACY 拒绝/首实例、前端真实浏览器；R-23.6 前端文案修复、R-23.5 真实 bwrap + T3 总线零发布均已升 VD；剩余真实网络断线（R-23.2，BLOCKED）、换月/账号隔离（R-23.4 的手工释放与外部不接管已 T3 PASS；换月代码已提交 `46e2bdf`+`258154f`+`8a1c39a` 并部署 SIM，真实 T3 未验；账号隔离 BLOCKED）为 PARTIAL，LIVE 真实账号未接入（能力门禁已启用）属 R-23.3 PARTIAL（LIVE 子段 BLOCKED(EXTERNAL)）**。

---

## 6. R-11 子项（回测，12 条 · 冻结时状态不变）

| ID | 需求（用户原话/冻结口径） | 代码入口 | ACT | 语义契约要点 | 证据 | 状态 | 缺口 |
|---|---|---|---|---|---|---|---|
| R-11.1 | 任务列表独立页 | `router.ts` `/backtest` + `/backtest/:runId`；`BacktestView.vue` 列表/详情分离 | `BT-ACT-07` | 列表行 `router.push` 到详情路由 | B2 `e2e-run-all3-passed.log`：listUrl `/backtest`、detailUrl `/backtest/bt-4a948b8f17de`；`01-backtest-list.png` | **VERIFIED_DONE** | 无 |
| R-11.2 | 任务详情独立页（可深链、返回） | 同上 | `BT-ACT-10/11/12/14` | 详情参数 `:runId`、刷新保持 | B2 `02-backtest-detail-head.png`；b2-retest 直达详情 URL | **VERIFIED_DONE** | 无 |
| R-11.3 | 日期范围（新建可选/详情展示） | 新建弹窗 `n-date-picker`；`api/backtest.ts` `BacktestJobPayload.start_date/end_date`；`lib/backtest_display.ts`（`formatRunRange`/`validateDateRange`）；后端 `backtest.py` `JobRequest`、`backtest_service.py` `_parse_optional_date`/`_filter_bars_by_day`/`_load_range_bars`、`RollBook.within` | 新建弹窗表单控件（`page-actions.md §18.1` 待补 ACT） | ① 请求 `start_date/end_date` = 自然日 `YYYY-MM-DD`，含起止，null=全部历史；② 逆序拒绝（前端提示 + 后端 422「起始日期不能晚于结束日期」），格式非法 422；③ 列表/详情展示后端**实际区间**（创建=创建时刻，完成后=权益首尾）；④ 过滤按 `bar.ts` 自然日；⑤ 用户策略 `RollBook` 同步裁剪，区间前换月不在首根批量执行，`roll_count/roll_events` 只含区间内；⑥ **区间内无数据/不足 2 根不是创建 422**：创建 202 入队，worker 加载时抛 `ValidationError` → 任务异步 `FAILED`，error 带品种/区间/根数；⑦ **`/scan` 也接受 `start_date/end_date`（B6.5）**：同步扫描按日过滤，逆序 422「起始日期不能晚于结束日期」，区间无数据 422「无 day 历史数据」，不足 2 根 422；执行周期不参与扫描结果 | 提交 `cbe27c5`/`a69e281`；B6：`ui/01-create-request-body.json`（含 2026-11-01/2026-11-14）、`ui/02-create-reversed-blocked.png`、`ui/03-list-range.png`、`08-backtest-reversed.json`、`09-backtest-invalid-format.json`；b6-retest 真实任务：短区间 `roll_count=0`（`06-job-range-report.json`）、含换月 1（`11-job-inrange-report.json`）、无区间 6（`10-job-full-report.json`）、详情实际区间（`05/09-*.json`）；E2E B6-1/B6-2 3 passed；后端定向 100 passed；**B6.5：`20261115/b65/api_scan_{full,early,recent,startonly,y2016,y2020}.json` 均 200 且区间结果不同、`api_scan_reverse/nodata/single` 均 422、`api_status.txt`；真实浏览器 payload 含 `start_date=2016-01-01/end_date=2016-12-31`（`ui_evidence.json`）** | **VERIFIED_DONE** | 无（页面“区间”=实际数据首尾，与所选自然日不同属口径而非缺陷；扫描日期范围已由 B6.5 补齐） |
| R-11.4 | 成交行点击 → K 线买卖点定位 | `BacktestView.vue` 成交行点击 + `selectedTrade`；`KLineChart.vue` `focusTs`/`_focusWhenReady` | `BT-ACT-15/16` | 点击成交行切 K 线 Tab，`focusTs` 取选中成交 | B2-retest：两笔 2015 成交真实 chart `inRange=true`、视窗滚到 2015；`01-backtest-2015-m/p.png` | **VERIFIED_DONE** | 无 |
| R-11.5 | 任务摘要压缩 | 详情顶部 `.summary-strip`（`data-testid=backtest-summary`） | 无 ACT（详情区） | **Q12=A**：摘要条一行 = 总收益/最大回撤/夏普/胜率/交易数；次要信息（换月已验证/未验证/tqsdk 边界价/mapping 例外/复权方式）收进 `n-tooltip`，摘要条内只常显 `换月 N` 与区间；原 6 指标卡与结构保留 | 提交 `cbe27c5`；B6：`ui/04-detail-1440-trades.png`（摘要 5 项 + 6 指标卡 + 4 笔成交）、`ui/05-detail-1440-kline.png`（K 线 canvas 仍在）、`ui/06-detail-760.png`（760 宽断言 `scrollWidth<=clientWidth`）；b6-retest E2E B6-2（`ui/b6-retest-summary.png`：区间 + 换月 0 + 6 指标卡）；Vitest `backtest_routes.spec.ts` 5 passed | **VERIFIED_DONE** | 无（1024 宽未单独截图；摘要为单行，未做折叠交互——Q12=A 未要求） |
| R-11.6 | 按钮右对齐 | 详情头按钮组 | `BT-ACT-01/02/03` | 右侧操作组、窄屏不溢出 | B2 `B2_EVIDENCE_1`：导出 JSON/CSV/参数扫描 `tops=[171,171,171]` 同一行；`02-backtest-detail-head.png` | **VERIFIED_DONE** | 无（1440 已验；1024/760 未单独截图，未见溢出） |
| R-11.7 | 扫描品种表单化（分组多选，不手输） | `frontend/src/lib/backtest_scan.ts`；`BacktestView.vue` 扫描弹窗 `n-tree-select checkable`（复用 `instrumentTree`，全选/清空） | `BT-ACT-43` | 复用品种分组；至少 1 个；不得出现逗号 textarea | 提交 `a69e281`；B6.5 真实 Chromium：`ui_evidence.json` `textarea_count=0`、`select_all_count=86`、清空 0、单选 rb 后已选 1；`ui_scan_result.png`；前端 `backtest_scan.spec.ts` 12 passed；真实 API `symbols:["rb"]` 200；临时验收 E2E 1 passed（已删除），仓库 `backtest.spec.ts` 已改为结构化表单断言 | **VERIFIED_DONE** | 无（分组口径三组/默认选择见 R-20/R-21，不阻塞本条） |
| R-11.8 | 扫描基础参数/网格表单化 | `lib/backtest_scan.ts`（数字参数、`gridRows`、组合校验）；`BacktestView.vue` 扫描弹窗参数/网格控件 | `BT-ACT-45/46` | schema 表单 + 网格结构化行；值列表不接受 JSON；`fast<slow`、`atr>=2` 非法不发请求；最多 2 参数 | 提交 `a69e281`；B6.5：`ui_evidence.json` `params_loaded={12,34,18}`、网格 1→2→1 行、逆序 `requests_after_reverse=0`、正序 payload 含 `grid.fast_window=[5,10,20]`、真实结果 3 行；`ui_scan_result.png`；Vitest 12 passed；后端 `test_backtest_router.py` 19 passed | **VERIFIED_DONE** | 无（网格仍最多 2 参数，属既有产品约束） |
| R-11.9 | 多周期（信号/执行/扫描/展示） | 扫描 `features/backtest/ScanModal.vue` + `scan.ts`；`trading/application/scan_service.py`、`builtin_signal_runtime.py`、`strategy_backtest.py`（`MultiPeriodBacktestEngine`）；报告 meta `report_meta.py` | `BT-ACT-28/29/30/44` | 扫描 = 多信号周期（1–4，去重按分钟升序）× 参数网格 × **单执行周期**；候选 = `(signal_interval, params)` 笛卡尔积，线性串行、同刻最多 1 个活跃候选、不并行持仓、不写 DB/ownership；`execution_interval` **真实参与成交**（信号周期收盘产生；`signal>=execution` 快执行、下一根执行 bar open 成交；`signal<execution` **慢执行**——signal 入 pending，下一根 execution bar open 用截断输入重确认后按该 open 成交，覆盖/反向/换月/风控/过期全落审计，**不再 422**）；稳定排序 + 同输入可复现；单候选失败 `failures/partial`，0 成功 422 | **批次 3**：A0 对拍门 PASS（固定样本 8 例 + 真实 rb、4 次真实换月，不可接受漂移 0，`202612/batch3/a0/`）；A1/A2/A2b（六域零漂移 + 单一实现门禁）/A3（契约/线性/可复现/旧契约 422）各自 PASS；后端 `r0f` **4080 passed**、定向 E2E `backtest_multitimeframe_scan` **3 passed**、旧回测相关 **16 passed**、UI 截图复审通过（`20261203/batch3-backtest/`） | **VERIFIED_DONE（PASS(SIM)）** | 无（回测离线批次，不要求真实 CTP T3；真实数据成功率/耗时由 test 门禁另记）。**约束**：运行时（实例）仍保持同账号同品种单一 ownership，扫描多周期不放开并行实盘持仓 |
| R-11.10 | 品种分组展示（门槛三组 + 计数） | `lib/instrumentGroups.ts`；后端 `market.py` `liquidity_group`/`retail_*`/`liquidity_meta` | `BT-ACT-27` | 三组 + 散户组评级；组计数；默认选择由 R-21 定义 | 提交 `6411535`；b71-real 真实 API + 真实 Chromium：新建/扫描品种树三组标题与计数（50 万（9）/10 万（18）/散户可做（59））、散户评级、默认勾选 40、无内部 key；`instrument_groups.spec.ts`（T1） | **VERIFIED_DONE** | 无（stale 真实数据分支未验、UNKNOWN 无可见徽标，见 §7.1.2，非阻塞） |
| R-11.11 | 内置策略只读入口 | 策略列表 `list_strategies` 只查 `strategies` 表；内置 `TREND_ATR` 在 `strategy.py:166` | 无 ACT | 用户入口由新用户默认 seed 的普通策略承接（模板/默认副本特殊口径已移除） | `StrategiesView` 无内置项；回测弹窗固定项 | **SUPERSEDED** | 由 R-22 替代；不再要求策略库出现只读内置项 |
| R-11.12 | 报告执行/信号/换月字段映射 | `trading/application/report_meta.py`；`runner.py`/`strategy_backtest.py`/`strategy_ir_backtest.py`；前端 `features/backtest/reportMeta.ts` + `BacktestView.vue` meta 行 | 详情 meta/权益 note | 内置：执行/信号周期由 `interval_minutes` 推导（`60m`/`4h`/`day`）；CODE/IR 真实值；换月四态 `UNAVAILABLE/NO_ROLL_DATA`、`NOT_APPLICABLE/NO_EVENT_DATA`、`APPLIED/NO_EVENT_IN_RANGE`、`APPLIED`；旧报告缺字段前端「不适用（历史任务未记录）」，后端不伪造、不用 `-`/`0` 冒充 | **批次 3 / A4+A5**：`test_report_meta.py` **10 passed**、受影响 **137 passed**；前端 `report_meta.spec.ts` + `backtest_scan.spec.ts` **32 passed**；E2E 新报告/历史报告三态 `2 passed`；截图 `report-meta-applied*.png`、`report-meta-legacy.png`；证据 `202612/batch3/a4/`、`20261203/batch3-backtest/` | **VERIFIED_DONE（PASS(SIM)）** | 无（历史报告按字段缺失 fallback，不重跑旧任务） |

**R-11 整项汇总**：`VERIFIED_DONE`（12 子项中 0 MISSING / 0 PARTIAL / 0 IU / 1 SUPERSEDED / 11 VERIFIED_DONE〔11.1～11.10、11.12；11.9 已由批次 3 升 VD〕）。**2026-12-04 批次 3 关闭最后 2 个 PARTIAL（R-11.9/R-11.12），R-11 整项升 `VERIFIED_DONE`（PASS(SIM)）。**

> R-11.9/11.12 **曾 `PARTIAL`**（历史）：扫描单信号周期、内置报告缺字段映射；B6.5/B8-F 的真实证据不构成扫描多周期/报告映射通过。R-11.7/11.8 的扫描品种逗号/参数 JSON 缺口已由 B6.5 关闭；R-11.10 的六档分组已由 B7.1 关闭。

---

## 7. R-17 子项（结算，6 条 · 冻结时状态不变）

| ID | 需求（用户原话/冻结口径） | 代码入口 | ACT | 语义契约要点 | 证据 | 状态 | 缺口 |
|---|---|---|---|---|---|---|---|
| R-17.1 | 总盈亏金额 | `lib/settlementMetrics.ts`；`equity_curve.py` `metrics.total_pnl` | 指标区（无独立动作） | 口径：期末权益 − 期初权益（与权益曲线同源）；空值 `--` | B2 真实页面 `pnlText="总盈亏 +2,948.51"`；后端 `equity-curve` 200 `total_pnl=2948.51`；`04-settlements-equity-tab.png`；B3.5 交易日归日 | **VERIFIED_DONE** | 无 |
| R-17.2 | 结算两 Tab（权益 / 结算记录） | `SettlementsView.vue` `n-tabs` | 无独立 ACT（`SETTLE-ACT-04/09`） | Tab 切换不丢选中记录；深链可选 | B2 `B2_EVIDENCE_2`：`tabs=["权益","结算记录"]`；`04/05` 截图 | **VERIFIED_DONE** | 无 |
| R-17.3 | 结算记录总视图（本人/管理员全量） | `SettlementsView.vue`（当前账号/全部账号切换）；`trading.py` `list_settlements` + `_account_name_map` | `SETTLE-ACT-01/04` | 本人总视图 = `aggregate=true` 且不带 `account_id`，仅本人现存账号（含停用），`scope=self`、`owner_id=本人`，返回 `account_name`；**`account_id=NULL` 历史行不返回**（无 owner 快照，不能安全归属）。已删除账号历史仅 admin 全量可见（`account_name=null` → “已删除账号”）；`aggregate` 与 `account_id/owner_id` 同传 → 422；普通用户 `owner_id` 查他人 → 403；无激活账号也能切「全部账号」；不新增迁移 | 提交 `cbe27c5`；b6-retest 真实 API 12/12（`21-settlement-summary.json`；`16-user-aggregate.json` 本人两账号无 NULL 行、`15` 单账号带 `account_name`、`19-admin-aggregate.json` 含 `account_id=null` 行、`20-admin-owner.json` `scope=owner`、`17/18` 422/403）；真实页面 `ui/08-settlements-aggregate.png`、`ui/09-settlements-back-to-account.png`；E2E B6-3；前端 Vitest `settlements_view.spec.ts` 5 passed | **VERIFIED_DONE** | 无（B6 首轮按旧口径判 FAIL 属验收标准冲突，已按现行 R-17.3 契约复验 PASS；如用户要回退“普通用户也看 NULL 行”口径须另立需求） |
| R-17.4 | 结算记录明细（对账/资金/持仓差异） | 「结算记录」Tab 详情 | `SETTLE-ACT-04/09` | 差异按行展示；资金缺失标注 | **真实浏览器 + 真实后端 E2E `ui_acceptance_offline.spec.ts`**：记录详情对账通过、结算权益 1000000、本地/结算持仓、差异 0、资金 Balance 均可见（`20261122/ui-iu/R17.4-record-detail.png`）；run.log 5 passed | **VERIFIED_DONE** | 无（原「资金/持仓差异全字段未逐一断言」已由真实记录详情断言关闭） |
| R-17.5 | 按日权益曲线 + 指标 + 日期范围 | `SettlementsView.vue` 权益 Tab、`equity_curve.py`、`trading.py` | `SETTLE-ACT-05/06/07/08` | 日期预设/自定义；null → `--`；缺失日不插值 | **真实浏览器 + 真实后端 E2E**：全部无区间 → 近1月/近3月带 `start/end` → 自定义 2026-11-01~11-20 确认后真实请求（`R17.5-equity-{all,1m,custom-controls,custom-range}.png`） | **VERIFIED_DONE** | 无（原「日期预设/自定义切换无真实 E2E」已关闭） |
| R-17.6 | 手动文件导入（文件选择/拖拽/自动识别） | `386-459/707-780` | `SETTLE-ACT-11`～`16` | 读取文本后 POST；失败留在弹窗 | **真实浏览器 + 真实后端 E2E**：隐藏 file input 选真实 CSV → 已读取 → `import-auto` 200 `imported=1` → 结果含 `1000500.25` → 记录列表出现 2026-01-20（`R17.6-{file-picked,import-result,record-list}.png`） | **VERIFIED_DONE** | 无（原「无真实文件/真实后端导入 E2E」已关闭） |

**R-17 整项汇总**：`VERIFIED_DONE`（0 MISSING / 0 PARTIAL / 0 IU / 6 VERIFIED_DONE〔17.1～17.6〕）。**2026-11-22 UI-IU 离线补证后 3 个子项由 IU 升 VD，整项由 `PARTIAL` 升 `VERIFIED_DONE`**（证据 `backend/data/acceptance/20261122/ui-iu/`）。

---

## 7.1 R-20～R-24 冻结需求（v2 FROZEN 2026-11-14）

> 本节口径直接采用用户 2026-11-14 冻结原话；**不猜具体散户名单、评分权重、默认策略代码/参数、常用策略清单**。模板概念/兼容/来源/默认 tag 已于 2026-12-26 按用户决策移除；仅保留内部新用户默认 seed（普通 CODE 策略）。
> 数据缺口见 §11.3。字段名/数据结构由 architect 定，但语义与验收按本节执行。

### 7.1.1 R-20 品种筛选门槛分组

| 项 | 内容 |
|---|---|
| 需求 | 品种选择器固定三组：**10 万门槛 / 50 万门槛 / 散户可做**；内部 `NO_GATE`（或等价无门槛标记）只允许存在于后端/数据层，**前端不得显示该枚举或任何内部 key**；数据缺失/异常只能归 `UNKNOWN`，不得落进任一门槛组或散户组 |
| 现状 | `VERIFIED_DONE`（B7.1）：`instrument_eligibility.py` 硬编码交易所适当性映射 `GATE_500K`/`GATE_100K`/`NO_GATE`/`UNKNOWN`（带来源元数据）；`market.py` 输出 `liquidity_group`/`liquidity_group_label`，`NO_GATE` 只序列化为 `RETAIL`；前端树固定三组 + 计数，无内部 key |
| 证据 | 提交 `6411535`；b71-real 真实 API（86 条：`GATE_500K 9` / `GATE_100K 18` / `RETAIL 59`，组 `UNKNOWN 0`）+ 真实 Chromium（新建/扫描三组树、无 `NO_GATE`/`GATE_*`/`TIER_*`/`HIGH/MEDIUM/LOW`）；`test_instrument_eligibility.py` 覆盖门槛映射/大小写/UNKNOWN/`NO_GATE` 不出现在公开元数据 |
| 验收 | 1）`GET /api/market/instruments` 输出可区分三组的分组字段（字段名 architect 定），`UNKNOWN` 独立；2）前端品种树只出现三组标题 + 计数，不得出现 `NO_GATE`/`TIER_*`/`LOW`/`HIGH`/`MEDIUM` 等内部值；3）单测覆盖三组边界、缺失/异常 → `UNKNOWN` 不误判；4）对真实接口统计 86 品种三组 + `UNKNOWN` 计数并落证据，**不预设任何数字**；5）手动勾选任一品种均成功，组标题勾选=组内全选；6）前端快照/断言夹具中不出现 `NO_GATE` |
| 非目标 | 不定义散户 final list；不新增门槛三组以外的分组维度；不改回测/交易风控；门槛只影响展示与默认，不禁止手动选择 |

### 7.1.2 R-21 散户组评分排名与默认选择

| 项 | 内容 |
|---|---|
| 需求 | **仅「散户可做」组内**按评分排名：**Top20 = 高、21–40 = 中、其余 = 低**；10 万/50 万组**不参与**该排名与默认勾选；**默认勾选 = 散户组「高 + 中」**；未评分/数据缺失 = `UNKNOWN`，不默认勾选；评分来源、权重、更新频率不在本轮猜测 |
| 现状 | `VERIFIED_DONE`（B7.1）：仅 `RETAIL` 组按 20 日日均成交额排名（Top20 高 / 21-40 中 / 其余低）；`GATE_*` 组不参与；默认 = 散户高+中；无评分 `NO_SCORE` → `UNKNOWN` 不默认；并列按品种代码升序、不共享名次 |
| 证据 | 提交 `6411535`；b71-real 真实 86：散户组 HIGH 20 / MEDIUM 20 / LOW 14 / UNKNOWN 5；真实浏览器默认勾选 **40** = 高 20 + 中 20，LOW 14 与门槛组 27 均未勾选；`test_instrument_eligibility.py` 覆盖 45 品种 20/20/5、门槛组高分不排名、UNKNOWN 不默认、可复现性 |
| 未验/口径差（非阻塞） | **真实 `liquidity_meta` 无 `stale` 字段，stale（数据过期 → 提示且默认空、可手动选）只用旧 fixture E2E 证据，未用真实数据触发**；散户 `UNKNOWN` 叶子仅 tooltip「评分数据缺失」、无可见徽标，与「显示评级与原因」的可见评级有口径差（未判缺陷，如需可见徽标另立 P2） |
| 验收 | 1）数据层输出每品种评分与排名档位（字段名 architect 定），并列分数的排名规则确定且可复现；2）纯函数夹具：散户组 45 个品种 → 1–20 高、21–40 中、41–45 低；10/50 组品种即使评分更高也不进入高/中；`UNKNOWN` 不默认；3）默认集合 = 散户组高+中，断言代码无 `66`、无「所有 HIGH」硬编码；4）前端显示评级与原因（评分/数据缺失），不显示内部 key；10/50 组标注「不参与默认排名」；5）E2E：新建回测 → 默认勾选集合正确 → 手动全选可选；6）单测 + E2E 均通过 |
| 非目标 | 不猜具体品种名单（final list）；不承诺排名等价于收益；资格/评分只影响默认，不禁止选择；最终交易权限以柜台/交易所为准 |
| 数据缺口 | `D-01` 已由 B7.1 落地（硬编码适当性映射 + 20 日成交额排名，见 §11.3）；**不猜 final list** |

### 7.1.3 R-22 新用户默认策略（模板/默认副本特殊口径已移除）

| 项 | 内容 |
|---|---|
| 需求 | **用户创建时** seed 一份普通策略：`owner=本人`、类型为普通用户策略（非只读 `SYSTEM`）；可编辑、可删除、可回测、可运行；**删除后不自动重建**（仅新用户创建时 seed）。2026-12-26 用户补充：模板只曾是新用户首次创建时的默认策略来源，该策略就是普通策略，与其它新建策略同形；模板概念/兼容/来源字段/默认 tag/单副本特殊规则全部移除。 |
| 现状 | **已实现（2026-12-26 调整）**：`default_strategies.py` 仅保留内部 seed 常量；用户创建/bootstrap/E2E seed 时 `seed_default_strategy` 生成 `owner=本人`、`type=USER`、`kind=CODE`、`source=custom_code`、`changelog=初始版本` 的普通策略；无模板 API/`template_key`/`source_template_key`/默认 tag/单副本 409；`web_users.default_strategy_seeded_at` 仍作幂等标记，删除后不重建；`source_template_key` 列与 `(owner_id, source_template_key)` 唯一索引由迁移 `b0c1d2e3f4a5` 删除，既有策略保留为普通策略；该迁移同时将既有 seed 版本 changelog `默认模板副本` 清洗为 `初始版本`（downgrade 不恢复）。 |
| 证据 | 历史 B7.2：提交 `02f9bf9`；迁移 `b7d2e3f4a5b6_default_strategy_copies`（已执行主库，作为历史）。当前：`test_default_strategy_seed.py`、`test_auth_router.py`、`test_default_strategy_migration.py`（历史迁移行为）、`test_drop_template_key_migration.py`（删列/索引与策略保留）、`test_reset_strategy_domain.py`；模板移除相关定向测试已过；全量 R0f 4983 passed（412.33s）、全量 `test.sh mig` 118 passed（777.19s）、迁移定向 5 passed、backend ratchet 全绿；受影响 E2E 20 passed/3 skipped；全量 Vitest 119 文件/1251 passed。 |
| 验收 | 1）新用户创建后 `/strategies` 出现本人默认策略，owner=本人、type=USER、kind=CODE，列表无「默认」tag/来源字段；2）可编辑保存新版本、可删除、可作为回测输入（显式 `strategy_id`）、可创建实例并启动（仍受配额/账号/R-10/风控约束）；3）删除后刷新/重新登录**不重建**；只有新建用户才 seed；4）不暴露只读内置策略入口；回测/扫描缺失 `strategy_id` 返回 422 `STRATEGY_REQUIRED`；5）后端定向覆盖普通契约/seed/迁移；旧「默认」tag 断言已移除；受影响 E2E 20 passed/3 skipped。 |
| 非目标 | 不规定默认策略代码内容/参数/名称（§11.3 D-03）；不再保留模板/兼容 API/来源列/默认 tag/单副本规则；不决定内置 `TREND_ATR` 是否继续作为回测/扫描内核（Q16 已冻结：源码仅作为默认 seed 内容，不暴露只读入口） |
| 关联 | R-11.11 标 `SUPERSEDED`，用户入口由本项的新用户默认策略承接 |

### 7.1.4 R-23 多周期多规则（STRATEGY_PLAN + Strategy IR v1 / CODE；2026-11-15 v3 delta）

> **口径替代（用户 2026-11-15 指令）**：原「每条规则 = `context → trigger` 二段式」**被替代**为
> 「**规则 = 多周期条件表达式树 + 命名状态机 + 动作 + 执行/冷却**」，配置载体为 `STRATEGY_PLAN` + `Strategy IR v1`（常用策略）
> 或 `STRATEGY_PLAN` + 代码（自定义代码）。原 context/trigger 语义由「条件叶子显式 `tf` + `evaluate_on`」表达。
> **被替代的配置形态标 `SUPERSEDED`，R-23 的实质验收语义（多周期、每周期独立指标、只用闭合 bar、持仓归属、
> 默认不反手/不叠加/不接管外部、重启/手工平仓/多账号隔离、15m→3m 与 1h→15m 样例）全部保留。**
> 设计契约见 `docs/features/strategy-ir-and-runtime.md`（保留为契约源）；**实现已提交（2026-11-18），但本节状态按证据逐项判定、不因代码存在而升级**。

| 项 | 内容 |
|---|---|
| 需求 | 一个策略版本 = **STRATEGY_PLAN（必填，展示/报告/监控，不参与执行）** + 可执行体（`IR` 规则或 `CODE` 自定义代码）。可**同时**存在 `15m→3m`、`1h→15m` 等多规则；**每周期独立指标/ATR**（操作数带 `tf`/params，缓存按 `(symbol,tf)` 隔离）；**只用闭合 bar/as-of**；**同品种持仓归属开仓规则，平到 0 才释放**；默认**不反手、不叠加、不接管外部持仓**（v1 仅允许 false）；执行 **trigger≠execution、`next_open` 单根窗口、无 TTL**；回测/实盘共用同一 IR/事件排序/ownership/intent/风控/事件 schema |
| 现状 | **父项 `VERIFIED_DONE`（PASS(SIM)）；R-23.1～R-23.8 全部 `VERIFIED_DONE`**（R-23.2/R-23.3/R-23.4 按用户 2026-11-25 裁定以 PASS(SIM) 计；逐项见下方子项表）。代码事实：`strategy_versions.kind/plan/ir`、四个新表、IR/CODE live runtime、SDK v2、ownership/intent/状态事件/timeline API 均已上线；`strategy_core` 只路由 IR/CODE，LEGACY/NULL 拒绝；旧 `strategy_worker`/旧 pending 已删除/归档。B8-F 已补真实 API 负路径/expand、`15m→3m`/`60m→15m`/多品种回测、LEGACY 拒绝/首实例运行、真实浏览器；已修规则卡动作 `undefined`（P-31 关闭）、补断线/缺口注入、真实 bwrap 越权负路径与 **T3 总线零发布**（R-23.5 VD）。**2026-11-20 新增 R-23.4 T3 两子场景 PASS**（手工平到 0 释放 ownership、外部持仓不接管）。**2026-11-21：换月已实现并提交**（`46e2bdf` 后端、`258154f` 前端 `/rolls`、`8a1c39a` 换月后 CLOSE 按 ownership 合约报单；原 `git stash@{0}` 已重放并 drop），后端已部署 SIM（主库迁移 `c7d8e9f0a1b2`），门禁 R1 2493 passed / MIG 57 / `vue-tsc` / rolls E2E 5 passed；SIM dry-run 返回 409 `OLD_CONTRACT_NO_POSITION` 且无 roll_plans/orders/positions 副作用。**2026-11-21 追加：换月 F/G/G3/H 完成（前端保护单/策略/持仓/回测详情联动标记已完成），成本模型离线批次完成（A1/B1/B2/A2/C1/C2/D；seed 86 全品种（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似）`effective_from=2020-01-01`；R1 2678、MIG 72、成本页 E2E 10、回测成本 E2E 4、`vue-tsc`），成本 E 真实结算单校准按用户 2026-11-26 裁定 `EXEMPT`**。**换月 T3、账号隔离、真实网络断线均已按 PASS(SIM)/受控模拟口径关闭；LIVE 真实账号未接入，真实 LIVE `next_open` 仅作观察项。离线批次完成不等于真实 T3，但功能验收已按用户 PASS(SIM) 口径收口。** |
| 子项拆分 | 见下表（8 项；设计页 §16.2 原建议的 R-23.9「能力门禁与切换」已并入 R-23.3/R-23.7） |

| 子 ID | 需求 | 设计页 | 验收映射 | 状态（证据 / 缺口） |
|---|---|---|---|---|
| R-23.1 | **IR/PLAN 契约与编译**：PLAN v1 必填与校验、IR v1 schema、条件树/状态机/预设编译、validate/expand、PLAN↔IR/CODE 一致性、错误码 | §4、§3.1/§3.1.1 | W-B8-01～11、58～63 | **`VERIFIED_DONE`（B8-A + B8-F-01）**：`3a38a4f`+`6c8eb37`；真实 API 负路径 8 项 422（`PLAN_MISSING`/`PLAN_SCHEMA_VERSION_UNSUPPORTED`/`IR_SCHEMA_VERSION_UNSUPPORTED`/`PLAN_RULE_MISMATCH`/`IR_POLICY_UNSUPPORTED`/`IR_INVALID`/`IR_PRESET_NOT_FOUND`/`IR_EXECUTION_TIMEFRAME_INVALID`，`path` 正确）+ expand 200 且回灌 `/ir/validate` 的 `compiled_hash` 一致（`20261118/b8f/f01`）；定向 pytest 121 passed |
| R-23.2 | **多周期多品种运行时**：事件排序、闭合 bar/as-of、per-`(symbol,rule)` 独立状态、去重水位、断线/缺数据/恢复、无未来函数 | §5、§3.2 | W-B8-15～22、32～36 | **`VERIFIED_DONE`（PASS(SIM)）**：IR 回测真实 `15m→3m`（lookahead 19254 PASS）、`60m→15m`（6018 PASS）、rb+IF 双品种（32808 PASS，IF 事件 1106）；SIM 多根 bar 运行；`TestMultiRuleGapRecovery` 3 用例按 `(symbol,rule)` 隔离 bar 缺口/迟到丢弃/不重复决策。**用户 2026-11-25 裁定受控断线/缺口模拟按 PASS(SIM) 计，不再等真实网络断线** |
| R-23.3 | **执行语义**：trigger≠execution、`next_open`、单根执行窗口、**无多根 TTL**、异常/不可交易/无行情立即取消；**tick 压测能力门禁** | §6、§3.3、INV-EX-09 | W-B8-28～31、64 | **`VERIFIED_DONE`（PASS(SIM)）**：SIM IR/CODE 1m→1m next_open 成交、单根执行窗口、UNKNOWN 撤单、无 TTL；tick 压测三档+86×30min PASS（`20261116`）；LIVE 能力门禁已启用并重载；用户 2026-11-25 裁定 LIVE 子段以 PASS(SIM) 计，不再等真实实盘账号 |
| R-23.4 | **持仓归属与保守策略**：ownership 生命周期、`CLOSE scope=rule`、`reverse/stack/adopt_external=false`、手工/外部/换月/账号隔离 | §5.4、§3.4 | W-B8-23～27 | **`VERIFIED_DONE`（PASS(SIM)）**：并发同品种 ownership 仅 1 行、CODE 下单前 `OWNERSHIP_CONFLICT` 阻断、SIM 重启对账（差异注入）真实 PASS（`c5-day-final`）。**2026-11-20 新增 T3 PASS**：① 手工平到 0——331/STANDARD + 真实 ag 行情，实例 1 手 LONG FILLED @9858 → 手工平 FILLED @9855 → `OWNERSHIP_RELEASED external=true reason=FLAT`（remaining 1→0）→ 柜台 0 仓/0 活动委托（`20261120/r234-limited`，代码基线 `ce550b6`）；② 外部持仓不接管——手工开 ag2702 LONG 1 手、ownership 0 行，IR 实例连续 3 根 bar `INTENT_REJECTED RECOVERY_OPEN_BLOCKED`、实例订单 0/ownership 0、柜台仍 1 手未加仓，结束手工平至 0（`20261120/r234-external`）。**仍 PARTIAL 的原因**：**换月代码已实现并提交**（`46e2bdf` RollPolicy/RollPlan/回测/检测/执行/API 后端、`258154f` 前端 `/rolls`、`8a1c39a` 换月后 CLOSE 按 ownership 合约报单；原 `git stash@{0}` 已重放并 drop），后端已部署 SIM（主库迁移 `c7d8e9f0a1b2`），门禁 R1 2493 passed / MIG 57 / `vue-tsc` / rolls E2E 5 passed，SIM dry-run 409 `OLD_CONTRACT_NO_POSITION` 无 roll_plans/orders/positions 副作用；**2026-11-21 追加：换月 F/G/G3/H 完成（`/rolls` + 保护单/策略/持仓/回测详情联动标记），成本模型离线批次完成（A1/B1/B2/A2/C1/C2/D；seed 86 全品种（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似）`effective_from=2020-01-01`；R1 2678 / MIG 72 / 成本页 E2E 10 / 回测成本 E2E 4 / `vue-tsc`），但成本 E 真实结算单校准/T3 未做**；**换月真实 T3 仍未验（W-RC-R20～R28 待交易时段）**；**账号隔离 BLOCKED**（需第二 active/真实双账号带仓）。**换月 T3 已 PASS(SIM)（T3-ROLL）；账号隔离已由 2026-11-25 双账号持仓 PASS(SIM)；人工平到 0/外部不接管 T3 PASS**；因此 R-23.4 按 PASS(SIM) 关闭 |
| R-23.5 | **自定义代码 SDK v2/OrderIntent/风控**：PLAN 必填、SDK v2 只读/意图 API、私有属性防护、沙箱、只经 OrderIntent→风控 | §7、§3.5 | W-B8-37～41、58～63 | **`VERIFIED_DONE`（B8-C + 真实 bwrap + T3 总线）**：`62d5279`；SDK v2/私有属性防护/live sandbox worker 已实现，CODE SIM 执行链真实（`c5-day-final`）；`TestRealBwrapSecurityInjection` 5 用例零 intent；**新增 `TestRealBwrapZeroTradeOrderBus` 4 passed**（真实 bwrap、不 mock `SandboxProcess`，走生产 `StrategySupervisor._consume_live_bars`）：私有属性（启动失败 + replay 静态门禁）、绕过 `ctx` 负数手数（父进程 `LOTS_INVALID`）、直接 OPEN 抢归属（`POSITION_HELD_BLOCKED`）、直接 CLOSE 平他人（`NO_POSITION`）均**零 `trade.order`/零 intent**；断言点为总线替身 `publish_order_command` 零调用 + 落库 intent 为空（替身用于证明「不发布」，非真实 Redis 消费）；测试工作区未提交 |
| R-23.6 | **可观测性**：状态事件 schema、Redis 当前态、DB 历史、state/events/ownership/timeline API、未声明显示、PLAN 来源标注 | §8、§3.6 | W-B8-34～36、42～45 | **`VERIFIED_DONE`（B8-B/C/D + B8-F-03 + 本轮 P-31 修复）**：state/events/ownership API 与回测 timeline（1540/476/2646）真实；真实浏览器规则页 + 实例状态面板 2 passed（`b8f/f03`）；规则卡动作改 `irActionLabels` 回查完整 IR（`irRuleActions` 遍历 `state.on[].actions`），`lots` 缺失降级「开多」、`risk`→「按风险」；真实浏览器 wizard/IR 规则卡断言 `开多（按风险）` 且无 `undefined`，Vitest 25 passed；未声明字段 `declared=false` 由 Vitest 覆盖；P-31 关闭（修复与测试工作区未提交） |
| R-23.7 | **数据模型/迁移/版本兼容/旧运行时退役**：`kind/plan/ir` 列、四个新表、旧 pending 归档、LEGACY 只读、旧实例硬停运、无兼容层 | §9、§3.7、§7.4 | W-B8-12～14、53～55 | **`VERIFIED_DONE`（B8-A/E + B8-F-03）**：迁移 `b8a1c2d3e4f5`/`e8f9a0b1c2d3`、四表、旧 pending 归档、`d8f5f8c` 删旧 runtime；LEGACY 启动真实 422 `LEGACY_STRATEGY_RETIRED` + supervisor 拒绝/审计/RiskEvent，首 IR SIM 实例真实 RUNNING（`b8f/f03`） |
| R-23.8 | **回测/验收样例**：IR 回测引擎、`15m→3m`、`1h→15m`、多品种、lookahead 检查、报告/时间线 | §15.2/§15.4、§5.7 | W-B8-19～20、51～52 | **`VERIFIED_DONE`（B8-B/D + B8-F-02）**：真实 A rb 15m→3m（lookahead/execution PASS、timeline 1540/302 成交）、B rb 60m→15m（6018 PASS、476/92）、C rb+IF 15m→3m（32808 PASS、2646/518，IF 事件 1106）；`next_open` 实据完整 |

| 项 | 内容 |
|---|---|
| 验收（父项汇总，可执行） | 1）`POST /api/strategies/plan/validate` 与 `POST /api/strategies/ir/validate` 对合法 PLAN+IR 返回 `valid=true`、稳定 `compiled_hash`；缺 PLAN/未知 schema/规则与入口不一致/true 保守开关均 422 且不写库（W-B8-01～11、58～63）；2）IR 回测中信号只在 `evaluate_on` 周期闭合 bar 产生、执行在下一根执行 bar `open` 成交，执行 bar 缺失/不可交易即 `CANCELLED` 且无 TTL 字段（W-B8-28～31）；3）lookahead 检查 `PASS`，注入未来 bar 时任务 `FAILED`（W-B8-19～20）；4）同品种多规则：开仓规则持有 ownership，未平到 0 其他规则不得新开、反向不反手；手工平到 0 释放、未到 0 保持（W-B8-23～27）；5）多品种：单品种缺口/异常不阻断其他品种（W-B8-21～22）；6）重启从 DB+柜台恢复不重复开仓、恢复只允许保护性平仓（W-B8-33）；7）`GET .../state`、`/events`、`/ownership` 与回测 `timeline` 返回契约字段，未声明为 `null`+`declared=false`（W-B8-34～36、42～45）；8）`LEGACY` 版本启动/重跑 422、历史报告可读（W-B8-12～14、53～55）；9）`15m→3m` 与 `1h→15m` 各 1 个可复现回测样例 + 报告规则/周期/信号来源（W-B8-51）；10）LIVE 实盘启动前 tick 压测 PASS，否则 422 `EXECUTION_CAPABILITY_UNAVAILABLE`，不得降级为 bar 收盘（W-B8-64）；11）单测 + 后端 pytest + 回测 E2E（真实后端）+ 前端 `vue-tsc`/Vitest/指定 E2E 通过 |
| 非目标 | 不定义具体指标/交易规则参数；不做跨品种套利/净额/期权多腿/HFT；不承诺任何周期组合盈利；不做原始状态机画布；不做多根 TTL/追价；不做旧 pending/旧运行时兼容层；不重跑历史回测；数据结构由 architect 定，但不改变本节语义 |
| 决策/门禁状态（2026-11-18 更新） | `D-B8-01` **已 PASS**：`20261116/tick-load`（1/10/86 品种 5–10min）与 `20261116/tick-long`（86×30min：129007 tick、p95 1003ms、dropped 0、RSS 峰值 242.6MB、重连 0）均 PASS；**LIVE 能力门禁默认值已于 2026-11-24 改为 `PASS`，并重载 api_dashboard/strategy_core**；但无真实实盘账号，真实 LIVE `next_open` 未验，不得宣称实盘 `next_open` 已可用。`D-B8-02` **已执行**：`d8f5f8c` 完成旧运行时退役与生产切换；**B8-F-03 已补 LEGACY 真实拒绝/首实例运行证据，R-23.7 升 VD**。**B8-F-04：LIVE 能力门禁默认值已由用户 2026-11-24 改为 `PASS`（`.env` 不再依赖显式项；显式空/FAIL 仍可阻断），已重载 api_dashboard/strategy_core；但无真实实盘账号，真实 LIVE 段仍 BLOCKED(EXTERNAL)。因此 R-23.3 保持 `PARTIAL`，SIM 段证据有效、不判代码失败。** R-23.2 断线/缺口注入 3 用例仅补证据、不升级；**R-23.5 已由 `TestRealBwrapZeroTradeOrderBus` 4 个 T3 总线用例升 VD**。**2026-11-20 追加**：R-23.4 手工平到 0 与外部持仓不接管 **T3 PASS**（`20261120/r234-limited`、`20261120/r234-external`）；**2026-11-21 追加**：换月已实现并提交（`46e2bdf`/`258154f`/`8a1c39a`，stash 已重放并 drop），后端部署 SIM、迁移 `c7d8e9f0a1b2`，但**换月真实 T3 未验（W-RC-R20～R28 待交易时段）**、账号隔离 **BLOCKED**，R-23.4 仍 `PARTIAL`；R-23.2 真实网络断线 **BLOCKED**（隔离栈不能注入真实断线）。**不得把子场景 PASS 或「已提交/已部署」当整项 VD，也不得把换月 T1/开发门禁当 T3 PASS。** |

### 7.1.5 R-24 新建策略双入口（常用策略 / 自定义策略）

> 2026-12-26 用户决策：模板概念与兼容彻底移除；模板只曾作为新用户默认策略的初始来源，该 seed 生成普通 CODE 策略（R-22），与其它新建策略同形。前端新建向导「常用策略来源」仅三种预设（单周期 / 方向+触发 / 多阶段），另有自定义策略；`GET /api/strategies/templates`、`template_key`、`createFromTemplate`、默认 tag 等全部删除。下表 B7.2 模板表单/后端清单描述为历史记录，当前契约见 `docs/features/strategies.md`。

| 项 | 内容 |
|---|---|
| 需求 | 新建策略二选一：**常用策略**（只呈现表单）/ **自定义策略**（**CodeMirror 6** 编辑器 + `PARAM_SCHEMA` 驱动参数表单）；表单**显示 label，不显示 key**；新建路径**禁止 JSON 文本输入** |
| 现状 | **已实现（2026-12-26 模板移除后）**：`/strategies/new` 全页三步向导；常用策略仅三种预设（单周期/方向+触发/多阶段）生成 PLAN+IR；自定义 CODE 用 CodeMirror 6 + `PARAM_SCHEMA` 结构化参数；表单中文 label、无内部 key；模板清单/模板来源/模板创建 API 已删除 |
| 证据 | 历史 B7.2：提交 `02f9bf9`、`strategy_create_form.spec.ts`/`params_schema.spec.ts`/`test_strategy_templates_router.py`（已由 `test_strategy_create_router.py` 取代）；2026-12-26：前端定向 `strategy_wizard.spec.ts`、`strategy_wizard_rolling_universe.spec.ts`、`strategy_create_form.spec.ts` 等通过；后端 `test_strategy_create_router.py`/`test_strategy_contract_create.py` 通过 |
| 验收 | 1）新建入口为「常用策略 / 自定义策略」；常用仅三种预设生成 PLAN+IR，无模板选项；2）自定义使用 CodeMirror 6；参数按 `PARAM_SCHEMA` 渲染；3）表单标签取 schema 的 label/title，**不显示字段 key**；4）全路径无 JSON textarea/JSON 粘贴；5）`POST /api/strategies` 只接受 IR/CODE，未知字段（含 `template_key`/`universe_policy`）422；6）单测/E2E：常用策略/自定义策略创建成功、页面无 JSON 输入、无模板入口；`vue-tsc` 通过 |
| 非目标 | 不做多文件策略/依赖管理；不改回测/实例契约；不定义默认策略内容与参数（内部 seed 常量，D-03）；`R-01` 详情编辑器仍单独记缺口 |

---

## 8. 其余条目状态承接（按本文件规则复核）

> 本节给状态与一句缺口；完整证据链见各条目引用的代码、测试与验收记录。本节对证据冲突项（F-22/23/24/25/53）按 §0.2 改判。

### 8.1 R 组（除 R-11/R-17）

| ID | 需求摘要 | 等级 | 状态 | 缺口 |
|---|---|---|---|---|
| R-01 | 策略代码编辑器 | T2-REAL | **VERIFIED_DONE（PASS(SIM)）** | **批次 2 完成（2026-12-03）**：策略详情源码与历史版本预览统一为 **CodeMirror 6**（`.cm-editor`，高亮/行号/缩进；运行中版本只读），旧源码 `textarea` 删除；证据：`vue-tsc -b` 0 error、全量 Vitest **102 files/1056 tests**、定向 E2E `strategy_editor`/`strategy_editor_dry_run` **7 passed**、UI 真实截图 7 张（`backend/data/acceptance/20261202/batch2-strategy-editor/`）复审 0 P0/P1；**不要求真实 T3**。UI P2 已收口（02/03/04/05 FIXED、01 按主题口径 ACCEPTED） |
| R-02 | 回测品种下拉/分组，扫描同样改 | T2-REAL | VERIFIED_DONE | 无（新建与扫描均为分组多选，B6.5 真实浏览器 + 真实 API；三组门槛/默认选择口径归 R-20/R-21） |
| R-03 | 参数/结算输入表单化 | T2-REAL | **VERIFIED_DONE（PASS(SIM)）** | **批次 2 完成（2026-12-03）**：策略详情参数按 `PARAM_SCHEMA` 渲染**四类结构化字段**（数字/布尔/枚举/文本），显示 label 不显示 key、非法值内联错误、payload 结构化生成，旧 `schemaText` 裸 JSON 主路径删除；扫描参数/网格（B6.5）与回测参数、结算文件上传（B6）此前已表单化；证据同 R-01（`vue-tsc` 0 / Vitest 1056 / 定向 E2E 7 passed / 7 张截图复审 0 P0/P1）。UI P2 已收口（02/03/04/05 FIXED、01 按主题口径 ACCEPTED） |
| R-04 | 新建弹窗宽度适中 | T2-REAL | VERIFIED_DONE | 620px 断言 |
| R-05 | 移动止损改为新中枢 | — | SUPERSEDED | 由 R-08 取代 |
| R-06 | 成交详情 + K 线标记可点 | T3 | VERIFIED_DONE | 配对聚合非目标 |
| R-07 | 数量 −10/−5/+5/+10 | T2-REAL | VERIFIED_DONE | 无 |
| R-08 | 保护单手动更新止损，策略侧同理 | T2-REAL | **VERIFIED_DONE（PASS(SIM)）** | **批次 4 完成（2026-12-05）**：SDK v2 `ctx.update_protective`（仅记录 `PROTECTIVE_UPDATE` 意图），父进程注入 `spec.instance_id/account_id` 调专用 `update_strategy_protective_order`——只更新**本实例创建且 ARMED** 的保护单触发价/数量；定位键 `(instance_id, account_id, ownership.contract, symbol, kind)` 唯一（0 张 NOT_FOUND、多张 AMBIGUOUS 均 fail-closed）、数量 ≤ 父单剩余、tick/边界与人工同口径、旧 trailing 拒绝、不同步 CTP（本地条件单）；`audit_log(protective.update, source=strategy, before/after)` 同事务 + 拒绝 `RiskEvent P1/P0` + `INTENT_REJECTED` 不中断整根 bar + 同值幂等 `changed=false`；**删除 `allow_strategy_managed` 布尔旁路**（人工 API 对策略单仍 409 `PROTECTIVE_STRATEGY_MANAGED`）。dry-run 对 `PROTECTIVE_UPDATE` no-op 零副作用。证据：`r0f` **4274 passed**、定向 **192 passed**、E12-4-05 = 真实测试 PG 集成 + 真实浏览器 E2E（mock API）；**非真实 T3/CTP**（`202612/batch4/`、`20261205/e12-4-05-strategy-protective-sim/`） |
| R-09 | 列表/详情分离、编辑器、运行检查、多品种多周期 | T2-REAL | **VERIFIED_DONE（PASS(SIM)）** | **批次 2 完成（2026-12-03）**：列表/详情分离、CodeMirror 编辑器与结构化参数已由 R-01/R-03 完成；**R-09 核心新增分层沙箱 dry-run**——保存/启动策略触发运行检查：① 最小启动层（代码加载、语法/import 白名单/敏感名/入口映射、真实 bwrap worker、无网络/无凭证/只读源码/超时）；② 短样例模拟层（多品种/多周期样例 bar + fake broker，覆盖异常/intent 合法性/基本 ownership/风控/超时）；**零副作用**（不写 `trade.order`/`strategy_order_intents`/订单/持仓/保护单、不连真实 CTP/行情），**失败 fail-closed、拒绝保存/启动、不得启动 LIVE**；`strategy_validation` 独立进程（无 DB/CTP、不读 `.env`、只挂 backend、validation ACL 不能访问 trade key），API 不加 cap、不回退本地执行；`VALIDATION_REDIS_URL` **必填 fail-closed（不回退 `REDIS_URL`）**。证据：`r0f` **3994 passed**、真实部署栈 API→validation dry-run **200 PASS**（API 无 bwrap 权限、validation 有 bwrap）、定向 E2E 7 passed、7 张截图复审 0 P0/P1。多品种/多周期**实盘运行时**由 R-23 承接（已 VD），本批不重做执行链路。**不要求真实 T3**；原残余一般项 `VALIDATION_REDIS_URL` 设计页回退表述已于 2026-12-03 统一为必填 fail-closed（已收口（历史验收见 git/`backend/data/acceptance/20261202/batch2-strategy-editor/`）） |
| R-10 | 策略保证金占比风控 | T2-MOCK | VERIFIED_DONE | 保证金率为注册表估算 |
| R-12 | OCO 成组改价、K 线拖线 | T2-REAL | **VERIFIED_DONE（PASS(SIM)）** | **批次 4 完成（2026-12-05）**：OCO 成组改价只走表单 `PATCH /api/protective-orders/oco/{group}`（整组事务、任一失败整体回滚、旧值保留、表单读回），K 线拖线只 `PATCH /{id}` 被拖单腿（兄弟腿不变、无成组拖线、抽屉零 PATCH；原 P-05「拖线只改单腿」是设计选择、非缺陷），唯一入口仍工作台保护单 Tab（`/protective-orders` 404、无第二页/隐藏入口）；补齐 mock `protectivePatchCalls/ocoPatchCalls` 计数与目标 id 网络断言。证据：受影响 E2E **31 passed**（`protective_order_workflow` 16 + `trading_desk_kline_drawer` 5 + `trading_desk_protective` 7 + `trading_desk` 3）、`vue-tsc` 0、`r0f` 4274 passed；**PASS(SIM)，非真实 T3**（`202612/batch4/`） |
| R-13 | 用户/账号显示与 active 唯一 | T2-MOCK | VERIFIED_DONE | 删除确认另见 S-11 |
| R-14 | 404/错误提示 | T2-MOCK | VERIFIED_DONE | 无 |
| R-15 | 成交动态只含成交 | T2-MOCK | VERIFIED_DONE | 无 |
| R-16 | 五档/最高最低/夜盘分时 | T3 | VERIFIED_DONE | 02:30 未单独回放 |
| R-18 | 黄线/单根 K | T2-MOCK | VERIFIED_DONE | 无 |
| R-19 | 当前挂单 + 撤单/改价/改量 | T3 | VERIFIED_DONE | 改价/改量为探针级 |
| R-20 | 门槛三组 + 前端不显示 `NO_GATE` | T2-REAL | VERIFIED_DONE | 无（B7.1 真实 API 86：9/18/59；真实浏览器三组树、无内部 key；P-23 关闭） |
| R-21 | 散户组评分排名与默认选择 | T2-REAL | VERIFIED_DONE | 无（B7.1 真实 86：HIGH20/MEDIUM20/LOW14/UNKNOWN5，默认 40；stale 真实数据分支未验、UNKNOWN 无可见徽标，非阻塞） |
| R-22 | 新用户默认策略 | T2-REAL | **已移除模板/默认副本特殊口径（2026-12-26）** | 仅保留内部普通 CODE seed（无来源列/默认 tag/单副本 409；删后不重建）；迁移 `b0c1d2e3f4a5` 删除来源列与唯一索引，并清洗既有 seed 版本 changelog `默认模板副本`→`初始版本`（downgrade 不恢复）；定向测试通过；全量 R0f 4983 passed（412.33s）、全量 mig 118 passed、迁移定向 5 passed；旧 B7.2 证据为历史 |
| R-23 | 多周期多规则（父项，已拆 8 子项） | — | **VERIFIED_DONE（PASS(SIM)）** | R-23.1～R-23.8 全部关闭：R-23.3 LIVE 子段按用户裁定 PASS(SIM)；R-23.2 真实断线按受控断线/缺口模拟 PASS(SIM)；R-23.4 双账号/保护/重启/换月 PASS(SIM)。**父项无剩余 PARTIAL。** |
| R-23.1～R-23.8 | PLAN/IR 编译、多周期多品种运行时、执行语义、ownership、SDK v2、可观测性、迁移/退役、回测样例 | — | **8 VD / 0 PARTIAL** | **R-23.1～R-23.8 全部 `VERIFIED_DONE`**（R-23.1/R-23.5/R-23.7/R-23.8 见 `b8f/f01`、`f03`、`f02`；R-23.5 为真实 bwrap + T3 总线零发布 4 passed；R-23.6 为 P-31 修复 + 真实浏览器 + Vitest；**R-23.2/R-23.3/R-23.4 按用户 2026-11-25 裁定以 PASS(SIM) 计**）；逐项见 §7.1.4；不得用提交/production health 冒充 LEGACY 证据（该证据已由 f03 补齐） |
| R-24 | 新建策略双入口 | T2-REAL | VERIFIED_DONE | 无（常用策略仅三预设 + 自定义 CODE、CodeMirror6、`PARAM_SCHEMA`、无 JSON；模板来源/API 已移除；P-29 历史关闭） |
| R-25 | 账号认证开关 `auth_required`（默认 true；false 允许 AppID/AuthCode 为空，空值不加密/不回显；编辑省略不改、false→true 缺值 422；不按 BrokerID 猜测） | T2-REAL | VERIFIED_DONE | `fa9d25f` 后端/迁移/单测 + 真实 API 创建 NSight 1458；前端开关/联动/标签已提交 `e1108e2`，**真实浏览器 E2E 2 passed + Vitest `accounts_auth_required.spec.ts`**（临时账号 false 创建、编辑回显、false→true 前端拦截 0 PUT、真实后端 422 中文且不写库、SimNow 默认 true、恢复原 active）；替代 F-115 AuthCode 必填子项（accounts.md 同步） |
| R-26 | 交易工作台（持仓/挂单/委托/成交/保护单 Tab；分页；成交时间筛选；行详情；挂单撤改；委托只读；保护单唯一入口；工作台内 K 线抽屉） | T2-REAL | **VERIFIED_DONE（PASS(SIM)）** | **批次 1 + 尾项完成**：`/dashboard` 就地升级五 Tab、每 Tab 分页、成交时间筛选（默认今日）、行右侧详情、持仓行跳品种、挂单撤改（二次确认）、委托只读、保护单 Tab（唯一入口，可新建/编辑/撤销/OCO 成组改价）、工作台内 K 线抽屉（默认周期 **`day`**、与详情页共享 `ats.market.interval.v1`（含 4h、非法值降级 day）、同 bar 聚合、保护线只读、关闭回原 Tab/页码/筛选并高亮原行）；旧 `/trading`、`/protective-orders` 已 404，HomeView/ProtectiveOrdersView/OpenOrdersCard 删除、旧测试迁移。**证据**：`vue-tsc -b` 0 error、全量 Vitest **100 files/1032 tests**、定向 E2E **25 passed**（drawer 4 + protective/workflow 21）、后端保护单定向 **50 passed**、`r0f` **3912 passed（332s）**；reviewer 通过（无严重，周期 fallback/可用集合一般项已修）。**F-116/F-117 已 CLOSED**（`kind` 服务端全量、OCO 按组读取跨页可改价、半组 fail-closed）；**UI 审（真实 Chromium 截图）复审通过**：初次 4 条 P1 已修复、复验 0 P0/P1，残余 5 条 P2 仅记录（证据 `backend/data/acceptance/20261202/r26-batch1-ui/`，脚本 `scripts/test/ui_audit.sh`，见 `backend/data/acceptance/20261202/r26-batch1-ui/` 与 git 历史）。**不要求真实 T3**。 |

### 8.2 U 组

| ID | 状态 | 缺口 |
|---|---|---|
| U-01/U-07 | VERIFIED_DONE | **2026-11-25 T3-UI-IU 收盘补证**：`backend/data/acceptance/20261125/t3-ui-iu/` 前端定向 6 files / **40 passed**（U-01 15s 轮询静默、U-07 账号测试/扫描/日志取消）+ 用户确认 PASS(SIM) 算功能验收通过；P2-03 同批覆盖 |
| U-09/U-12/U-13/U-14 | VERIFIED_DONE | **2026-11-22 UI-IU 离线补证**：真实浏览器 + 真实后端 E2E（`frontend/tests/e2e/ui_acceptance_offline.spec.ts`，首轮 5 passed + U-09 修复后定向 1 passed；证据 `backend/data/acceptance/20261122/ui-iu/`）——U-09 保护单触发价/数量按字段精度展示（`fmtPrice`/`fmtQuantity`，无 Decimal 尾零）、U-12/U-13/U-14 列表状态「已停止」/类型「用户策略」等中文、无 `STOPPED`/`USER` 枚举 |
| U-02 | VERIFIED_DONE | U-15 截图矩阵签收 |
| U-03 | SUPERSEDED | 由 R-06/R-15 承接 |
| U-04/U-05/U-06/U-08/U-10/U-11 | VERIFIED_DONE | 无（U-08 结算对账通过仍红色已由 C1 `7210f1d` 修复、S-10 复验） |
| U-15 | VERIFIED_DONE | **2026-11-22 U-15 布局补证**：`frontend/tests/e2e/symbol_layout_breakpoints.spec.ts`（隔离 lane 真实浏览器，540/760 × 有数据 K 线/分时/空态）**6 passed**，证据 `backend/data/acceptance/20261122/u15-layout/`——两视口无横滚、绘图区高>200、卡片内容底部差≤24px（以 `.kline-wrap/.ts-wrap` 为界，排除有语义的 MACD 选择器）；分时副图已由 B1/B2 关闭；≤760 侧栏固定属 F-46/F-51 DEFERRED、不属 U-15。**P-08「540px 留白」无独立复现路径、540 从未被断言 → `SUPERSEDED`**，不再作为 U-15 缺口 |

### 8.3 F 组（51 条）

| 状态 | 条目 |
|---|---|
| VERIFIED_DONE（50） | F-01/02/03/06/09/10/18/26/28/29/33/34/42/43/45/65/66/67/69/71/72/73/74/75/76/78/83/87/98/99/101/114/115/**22/25/53/23/24**/**08/11/31/32/44/63/70/97/102/107/109/113** |
| SUPERSEDED（1） | **F-77**（结算权益曲线已被 R-17.5 取代，R-17.5 已 VD） |
| 其余 IMPLEMENTED_UNVERIFIED（0） | 无 |

> F 组计数校对：50 VD + 1 SUPERSEDED = 51。**2026-11-22 U-15/F 类离线补证：F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-97/F-102/F-107/F-109/F-113 由 IU 升 VD**（pytest 157/38/34、Vitest 127/12、真实浏览器 F-70/F-97；证据 `backend/data/acceptance/20261122/f-iu/`、`frontend/tests/e2e/ui_regression_offline.spec.ts`）；**F-77 → `SUPERSEDED`**（被 R-17.5 取代且已 VD）。**2026-11-22 UI-IU 二次补证：F-23（切换竞态）/F-24（busy 禁用）由 IU 升 VD**（`backend/data/acceptance/20261122/ui-iu2/`，真实浏览器 + 真实后端 5 passed；仅交易类（下单/平仓）与 start 请求截获）。**2026-11-22 UI-IU 离线补证：F-22/F-25/F-53 由 IU 升 VD**（`frontend/tests/e2e/ui_acceptance_offline.spec.ts` 真实浏览器 + 真实后端，5 passed；证据 `backend/data/acceptance/20261122/ui-iu/{F25,F53}-*.png`）。**2026-11-18：F-115 的「AuthCode 新建必填」子项由 R-25（账号认证开关）替代**，UserID 长度/脱敏部分仍 VD；F-115 行不再作为认证必填的唯一口径。

### 8.4 S-11 / P2 / W-MA / F-80

| ID | 状态 | 缺口 |
|---|---|---|
| S-11 | VERIFIED_DONE | **2026-11-26 关闭用户删除确认缺口**：`UsersView.vue` 原生 confirm 已明确“策略/实例/回测、交易账号及保护单一并删除；历史订单/成交/结算保留但失去账号归属；不可恢复”；`users_view.spec.ts` 5 passed（含取消不发 DELETE、确认发 DELETE），`users.spec.ts` 真实页面 1 passed（dialog 文案关键词 + 删除成功）。账号侧确认已由 B1 关闭。**场景 20（带交易账号用户的真实级联删除）未单独实测，属非阻塞证据缺口；S-11 文案/确认要求已满足。** |
| P2-01 | VERIFIED_DONE | B1 真实页面「他人 owner 无编辑/纠正/删除/测试/设为使用入口、无写请求」+ B3c-http 6/6（`CROSS_OWNER_SCOPE_REQUIRED`/`READ_ONLY_OWNER_SCOPE`/`scope=global`/`SCOPE_CONFLICT`） |
| P2-02 | VERIFIED_DONE | **2026-11-22 UI-IU 二次补证**：真实浏览器 + 真实后端 E2E（`20261122/ui-iu2/`，5 passed；仅交易类（下单/平仓）与 start 请求截获防真实成交）覆盖下单 `account_id` 必填/多账号边界；原 T1 缺口关闭 |
| P2-03/P2-04/P2-08 | VERIFIED_DONE | **2026-11-25 T3-UI-IU 收盘补证**：前端定向 40 passed（P2-03 超时/取消）+ 后端定向 **81 passed / 109 deselected**（P2-04 拒单原因、P2-08 Balance 缺失不回落 Available，同生产代码路径）；收盘后无真实 CTP 边界，用户确认 PASS(SIM) 算功能验收通过，证据 README 明确不冒充真实 T3。**2026-11-25 13:36 CST 真实 1690 rb2701 拒单补充：订单 REJECTED、`reject_reason` 非空（柜台无原因时系统补占位），无仓/无活动委托；证据 `20261125/t3-p204-1690/`。** |
| P2-05 | VERIFIED_DONE | 无 |
| W-MA-A/B/C/D | VERIFIED_DONE | **2026-11-25 真实双账号持仓 PASS(SIM)**：1690 IF2612 1 手 @3862.2 + 止损 3700；切 331 后 1690 RETAINED（POSITION,PROTECTIVE），331 m2701 1 手 @3097 + 止损 3000；账号持仓隔离。重启 trade_gateway 后 331 对账通过，1690 持仓/保护单保留（首次 query_position 10s 超时，fail-closed；切回 active 后恢复）。清场完成。证据 `20261125/t3-wma-dual/` |
| W-MA-E | VERIFIED_DONE | **2026-11-22 真实后端补证**：`frontend/tests/e2e/accounts_retained.spec.ts`/`accounts_switch_retained.spec.ts` 删除账号域 mock，改隔离栈 `autotrade_test` 真实后端 + 独立 WMAE owner；定向 **5 passed**（三态/retained 四原因中文、owner 只读、容量阻断 0 activate、旧账号敞口转保护不阻断、DRAINING+retained 结果）、受影响 29 passed、全量隔离 **191 passed/3 skipped/0 failed**；证据 `backend/data/acceptance/20261122/wma-e/`（`summary.md`/三段 log）。`runtime_state` 由后端按 DB 派生；柜台持仓 Redis/真实 CTP 双账号仍属 W-MA-A/B/C/D/F，未伪装 |
| W-MA-F | VERIFIED_DONE | SimNow 双账号段 PASS(SIM)：318↔1458 真实切换（`20261118/intraday-accounts`）、2026-11-25 双账号持仓/保护/重启（`20261125/t3-wma-dual`）、W-MA-14 页面真实态（`20261125/t3-wma14`，1 passed）。**用户 2026-11-25 裁定真实券商双账号以 SimNow 双账号替代，W-MA-F 无外部 BLOCKED。** |
| F-80-A/D | VERIFIED_DONE | 真实券商段 DEFERRED；**2026-11-17 增补（`daeca3b`/`567650a`/`79b2181`）：TQ 只订阅 quote+1m、其余周期本地聚合，`closed` 收盘质量与 MANUAL_VIEW 短租归入本子项；真实证据 `20261117/night-remaining`、`20261117/day-open`、`20261118/close-1500`（收盘 quality=closed/`executable=false`、最后桶 final、MANUAL_VIEW TTL 清理）**；**2026-11-18 增补（`75e73a1`/`4a530e5`）：列表单频道 `md.quotes.batch`（0.4s 去重汇总）+ 前端 250ms 合并/K 线 1500-750-3000 窗口；真实证据 `20261118/market-back-lag`（注入盘中点击 746→283ms、返回再点 330→106ms）、`market-click-block`（加载遮罩定位，骨架替代已提交）**；**2026-11-20 增补：显示修复已提交 `227ab1d`（sparkline `minute*60000` 修 1970 时间戳、SIM `prev=TQ` 拒绝 CTP tick 覆盖、tooltip 按 series 去重、hover 80ms、图表卡填满/等高）与 `9266aee`（分时 tick 同分钟更新末点、列表走势按当前交易日过滤、跨日重拉 instruments、KeepAlive 跨日清旧 tickSeries；Vitest 209 passed）；两个真实 lane 长稳 soak PASS：`20261120/keepalive-soak-real`（6.0m/28 采样，DOM −0.02%、listeners 0%、行情 ES 恒 1、KLine 身份稳定/canvas Δ0、86/86 卡片复用、静置 5min heap +3.69%、隐藏冻结/恢复 4ms 补报价、FPS 60.6–61.9）与 `20261120/worker-soak-real`（20 往返 + 5min 静置，nodeGrowth −0.07%、listenerGrowth 0、heap +7.5%、worker 响应比 1、隐藏期间 0 请求/恢复 5ms、failures=[]）** |
| F-80-B | VERIFIED_DONE | **2026-11-25 按用户裁定 T3-CTP PASS(SIM) 关闭**：`md.bar.ctp.*` 源频道、MD 健康键、CTP tick→1m/派生聚合、canonical 仲裁与 Parquet `source` 已由 CTP-A/B 实现；17a/17b/17c/09-10 受控 LIVE-path 与标准 SimNow CTP bar 通过，CTP-E-REAL 1 passed；用户明确 PASS(SIM) 算功能验收、不等真实场景。证据 `20261124/{t3-ctp-standard,t3-ctp-live-path,market-bar-source-real}` |
| F-80-C | **EXEMPT（2026-12-01 用户决定）** | LIVE 真实 CTP 无行情时的页面展示：**按用户决定跳过、不再补 UI 验收，不冒充真实 T3**。决定人：用户（2026-12-01 Phase 0 确认）；不计为完成、不计为缺口。**保留证据边界**：CTP 订阅/退订真实协议路径已实测成功——`20261119/f80c-1635` 16:40:16 subscribe `error_id=0`、16:47:12 unsubscribe `error_id=0`（Redis `state=unsubscribed`、`want` 清空、无失败日志、未产生测试委托）；closed/MANUAL_VIEW/TTL 由 `close-1500` 补强；真实盘中高频 tick 性能见 `night-live`（P2-16）。**复核条件**：若未来接入真实 LIVE 账号并要求该 UI，另立需求（新 ID），不自动复活本项 |
| F-80-E | **VERIFIED_DONE** | E（unavailable 不被 tick 升级）已由 B1 单测 + `05-unavailable-tick-not-price.png` 关闭；**2026-11-26 新增 `frontend/tests/e2e/market-flicker.spec.ts`（2 passed）：REST `unavailable` 后注入无 quality/显式 unavailable 的 SSE tick，头部价格保持 `--`、徽标不闪回，E 证据补齐为 PASS(SIM)**。**2026-11-22 CTP 扩展**（LIVE 策略 CTP bar 优先/TQ 回退、保护单 TQ≤5s reduce-only、前端 bar 来源徽标）代码完成，其真实 T3 归 §1.4 T3-CTP，不改变 E 的 VD |
| P2-14 | OPEN | 迟到历史 `final` 在 K 线非末根不重绘（klinecharts v10 无历史根增量 API；不影响交易/风控）；见 `backlog.md §2`。**P2-14/15/16 为运维待办，不计入 §0.3 叶子统计** |
| P2-15 | OPEN | 行情列表返回瞬间仍有长任务；`night-live` 真实夜盘实测 1 次 **70ms**（与基线 62–88ms 同量级），未回归但也未消除。**2026-11-20 长稳复核**：`keepalive-soak-real` 仅首屏 warmup 1 次 **74ms**、20 往返与 5min 静置 `longtaskDeltaCount=0`；`worker-soak-real` 全程仅 1 次 **70ms**（20 往返 + 5min 静置），未恶化；仍 OPEN（owner=frontend，见 `backlog.md §2`） |
| P2-16 | VERIFIED_DONE | **真实夜盘 `20261118/night-live` PASS（2026-11-18 关闭）**：单 `md.quotes.batch` SSE 1 连接、86 品种、1.62 帧/s（16s 26 帧、每帧 count=86、54 个夜盘活跃品种）、hover p95 1ms、点击 174ms、返回再点 72ms、返回长任务 70ms、K 线窗口 1500/末根实时（10s 内 2 个不同值）/切 5m 1819ms/详情返回 119ms；限制：仅覆盖 21:36–21:41 夜盘片段、详情只验 rb |

---

## 9. 缺口统计（当前）

当前需求矩阵无 `MISSING` / `PARTIAL` / `IMPLEMENTED_UNVERIFIED` / `BLOCKED` 叶子；`SUPERSEDED` 4（R-05、R-11.11、U-03、F-77），`EXEMPT` 1（F-80-C）。历史假 DONE 复核与状态覆盖流水已清理，查 git 提交历史。

## 10. 问题清单（v2 FROZEN）

> 严重度：**P0** 资金/数据不可逆；**P1** 核心需求缺口或高概率误判；**P2** 体验/一致性/证据债。

| ID | 问题 | 用户可见影响 | 证据 | 严重度 | owner | 下一步 | 验收标准 |
|---|---|---|---|---|---|---|---|
| P-17 | **已关闭（B6）**：回测无日期区间（R-11.3） | 原：无法限定回测区间，只能跑全历史；列表看不到实际起止 | 提交 `cbe27c5`；证据 `20261115/b6`（`ui/01-create-request-body.json`、`03-list-range.png`、`08-backtest-reversed.json`）+ `b6-retest`（三组真实区间任务） | P1 | frontend/backend | 已实现：新建可选起止日期、payload `start_date/end_date`、列表/详情实际区间、逆序阻止；`/scan` 日期 422 留 B6.5 | 已满足：真实浏览器 + 真实后端区间提交/展示/逆序 422；`vue-tsc` 0；区间无数据为异步 FAILED（非 422） |
| P-18 | 成交行无法定位 K 线（R-11.4） | 用户看到一笔亏损成交，无法在图上找到对应买卖点 | `BacktestView.vue:1245-1258,578`、`KLineChart.vue:475-477` | P1 | frontend/backend | 成交表加 `@click`；标记补 `trade_pk`；`focusTs` 取选中成交并切 K 线 Tab | E2E：点成交行 → 切图表 → 聚焦 bar（不同周期/平仓行各 1 条）；`vue-tsc` 通过 |
| P-19 | 回测列表/详情未独立路由（R-11.1/2） | 无法深链/分享/刷新保持单个任务 | `router.ts:19` | P2 | frontend | 若需求坚持：`/backtest` 列表 + `/backtest/:runId` 详情 | 新路由可达、刷新保持、浏览器返回回列表；`backtest.spec.ts` 断言两 URL |
| P-20 | **已关闭（B7.2）；2026-12-26 模板/默认副本特殊口径已移除**：默认策略供给形态（R-22，替代 R-11.11） | 原：用户没有可直接编辑/回测/运行的默认策略 | 提交 `02f9bf9`；证据 `20261115/b72`（`strategies-list.json`、`ui-default-detail.txt`、`api-strategies-after-delete.json`、`sql-after-delete.txt`） | P1 | product/backend/frontend | 历史实现：模板注册表 + 用户创建/bootstrap seed 普通副本；`source_template_key` 唯一；删除不重建；迁移 `b7d2e3f4a5b6` 已执行主库。**2026-12-26 起模板/来源列/默认 tag/单副本已移除，仅保留普通 CODE seed；迁移 `b0c1d2e3f4a5` 删列/索引** | 当前验收：新用户出现普通默认策略（无默认 tag）；可编辑/删除/回测/运行；删除后刷新不重建；定向测试通过 |
| P-21 | **（已关闭，批次 3 / R-11.12）** 报告周期/换月字段映射缺失（R-11.12） | 内置回测显示「执行周期 -、信号周期 -、换月 0/-」，用户误以为数据丢失 | `report_meta.py`、`features/backtest/reportMeta.ts` | P1 | backend/frontend | 已由 `report_meta` 统一三路报告：内置由 `interval_minutes` 推导、换月三态、历史 fallback「不适用（历史任务未记录）」 | E2E `backtest_multitimeframe_scan` 报告 meta 用例 + `report_meta.spec.ts`；证据 `20261203/batch3-backtest/report-meta-*.png` |
| P-22 | **已关闭（B2+B6）**：摘要未压缩 + 按钮对齐未验（R-11.5/6） | 详情头部信息多，窄屏按钮可能换行/错位 | 提交 `cbe27c5`；B2 按钮同一行；B6 `ui/04/05/06-*.png`（1440 摘要+指标卡+成交/K 线；760 无横向滚动） | P2 | ui/frontend | 已实现 Q12=A 摘要条（总收益/回撤/夏普/胜率/交易数 + 换月 tooltip），6 指标卡保留 | 已满足：1440/760 截图；760 `scrollWidth<=clientWidth`；1024 未单独截图 |
| P-23 | **已关闭（B7.1）**：门槛三组 + 散户评分排名/默认选择（R-20/R-21） | 原：用户看到「流动性高 66 种」与预期不符；三组与散户评级缺失 | 提交 `6411535`；证据 `20261115/b71-real`（`instruments-raw.json`、`groups-summary.json`、`ui-create-tree-dump.json`、`ui-scan-tree-dump.json`）+ `b71`（stale/旧响应兼容 fixture） | P1 | product/backend/frontend | 已实现：硬编码适当性映射 + 散户组内 20 日成交额排名；默认 = 散户高+中；`NO_GATE` 仅内部 | 已满足：真实 86 = 9/18/59，默认 40；前端三组无内部 key；45 品种夹具 20/20/5；真实浏览器新建/扫描 |
| P-24 | 结算缺总盈亏金额（R-17.1） | 用户只知道百分比，不知道赚了多少钱 | `settlementMetrics.ts`；`equity_curve` metrics | P1 | product/backend/frontend | 先冻结口径（Q10），后端增加金额字段 | 指标卡出现「总盈亏金额」；空值 `--`；hover 显示公式；E2E 断言金额/空值 |
| P-25 | **已关闭（B2+B6）**：结算无两 Tab、无记录总视图（R-17.2/3） | 权益与记录混在一页；本人多账号无法汇总看 | 提交 `cbe27c5`；B2 两 Tab；B6 真实 API 12/12 + `ui/08/09-settlements-*.png` + E2E B6-3 | P1 | product/frontend | 已实现：两 Tab；本人「全部账号」`aggregate=true`（含停用账号、`account_name`），无激活账号可用；admin 全量才显示“已删除账号” | 已满足：真实 API + 真实页面 + E2E；`aggregate` 与 `account_id` 同传 422；普通用户 `owner_id` 403 |
| P-26 | **已关闭（2026-11-22）**：结算明细/指标/导入仅 mock 证据（R-17.4/5/6） | 原：真实后端字段契约未证明 | `20261122/ui-iu/`（真实浏览器 + 真实后端：R-17.4 记录详情、R-17.5 日期预设/自定义真实请求、R-17.6 真实 CSV 导入 200/记录出现）+ `ui_acceptance_offline.spec.ts` 5 passed | P2 | test/backend | 已补 T2-E2E-REAL：导入→记录→权益→指标→详情全链路；R-17.4/5/6 均升 VD | 已满足：1 条真实链路 E2E 覆盖导入/详情/日期切换；证据写入本文件 |
| P-27 | **已关闭（2026-11-22）**：策略列表刷新/竞态/版本预览/删除（F-22/F-23/F-24/F-25/F-53） | 原：策略列表刷新/竞态/版本预览/删除可能回归 | `20261122/ui-iu/`（F-22 刷新重拉、F-25 版本代码预览、F-53 删除确认→DELETE→列表移除）+ `ui_acceptance_offline.spec.ts` 5 passed；`20261122/ui-iu2/`（F-23 切换竞态、F-24 busy 禁用）真实浏览器 + 真实后端 5 passed（仅交易类（下单/平仓）与 start 请求截获） | P2 | test/frontend | 已全部关闭：F-22/F-25/F-53 由首轮、F-23/F-24 由二次补证升 VD | 已满足：F-23/F-24 断言切换竞态与 busy 禁用；F-22/F-25/F-53 断言刷新/版本预览/删除确认 |
| P-28 | 多周期多规则与持仓归属（R-23，已拆 R-23.1～R-23.8） | 旧缺口（无 PLAN/IR、无执行窗口、无 ownership/状态事件、回测实盘不同构）已由 B8-A～E 实现；B8-F 与后续轮次已补真实 API 负路径、`15m→3m`/`60m→15m`/多品种回测、LEGACY 拒绝/首实例、真实浏览器、规则卡文案、断线/缺口注入、真实 bwrap 越权负路径、**T3 订单总线零发布**；**2026-11-20 再补 R-23.4 手工平到 0/外部持仓不接管 T3 PASS**；剩余证据缺口收窄为：**换月真实 T3 未验（代码已提交 `46e2bdf`/`258154f`/`8a1c39a`、已部署 SIM、迁移 `c7d8e9f0a1b2`；W-RC-R20～R28 待交易时段；成本模型离线批次已完成但 E 真实结算单校准/T3 未做；前端保护单/策略/持仓/回测联动标记已完成）、账号隔离（BLOCKED）、真实网络断线（BLOCKED）、LIVE 真实账号未接入（能力门禁已启用）** | B8 代码已提交；`b8f/f01～f04`、`c5-open-final`/`c5-day-final`、`20261120/r234-limited`（手工平到 0）、`20261120/r234-external`（外部不接管）；3 个 IR 注入 + 5 个真实 bwrap 用例 + **`TestRealBwrapZeroTradeOrderBus` 4 passed（工作区）** + 换月提交 `46e2bdf`/`258154f`/`8a1c39a`（R1 2493 passed、MIG 57、`vue-tsc`、rolls E2E 5 passed；SIM dry-run 409 `OLD_CONTRACT_NO_POSITION` 无副作用） | P1 | product/architect/backend/frontend/test | **OPEN（已收窄）**：R-23.1/23.5/23.6/23.7/23.8 已 VD；R-23.2/23.4 仍 PARTIAL（R-23.4 换月 T3 待交易时段、账号隔离 BLOCKED；R-23.2 真实断线 BLOCKED）；R-23.3 PARTIAL（仅 LIVE 子段 BLOCKED(EXTERNAL：无真实实盘账号；能力门禁已启用）；不新增实现批次，只补换月 T3/成本 E（真实结算单校准 T3） | 父项保持 `PARTIAL` 直到剩余子项证据齐全或明确非目标 |
| P-30 | **已关闭（2026-11-18）**：R-25 前端认证开关 | 原：用户无法在页面创建 NSight 式空认证账号，也无法切换已有账号 `auth_required` | 前端 `e1108e2`（`AccountsView.vue`/`api/accounts.ts`/`lib/accountAuth.ts`）；真实浏览器 E2E 2 passed（`frontend/tests/e2e/accounts.spec.ts` R-25 用例）+ Vitest `accounts_auth_required.spec.ts` | P1 | product/ui/frontend | 已实现并验证：新建默认 true、false 可空并清空预填、编辑回显、false→true 缺值前端中文拦截 0 PUT、真实后端 422 中文且不写库、恢复原 active；R-25 已升 VD | 已满足：真实浏览器 + 真实后端 + Vitest；R-25=`VERIFIED_DONE` |
| P-31 | **已关闭（2026-11-18）**：策略规则卡动作文案 `开多（undefined 手）`（R-23.6） | 原：用户看到 `undefined`，状态机表格同规则显示正常「按风险」 | `frontend/src/lib/strategy_ir.ts` 新增 `irRuleActions`/`irActionLabels`，`StrategyDetailView.vue` 回查完整 IR；Vitest 25 passed（`strategy_ir.spec.ts`/`strategy_detail.spec.ts`）；真实浏览器 `strategy_ir_detail.spec.ts` 断言 `开多（按风险）` 且无 `undefined` | P2 | frontend/ui | 已修复：`lots="risk"`→「按风险」、正整数→「N 手」、缺失→仅「开多」；只收集顶层 `actions` 与 `state.on[].actions`，不把转移对象当动作 | 已满足：规则卡与状态机表格文案一致，无 `undefined`；真实浏览器断言通过；R-23.6 升 VD |
| P-32 | 行情列表返回瞬间长任务（真实盘中性能已验） | 真实盘中高频 tick 已由 `20261118/night-live` 取得（P2-16 关闭：1.62 帧/s、hover 1ms、点击 174ms、返回再点 72ms）；**仅返回 `/market` 瞬间仍有 70ms 长任务**（基线 62–88ms，同量级） | `20261118/night-live/EVIDENCE.md`、`probe.json`；`20261118/market-back-lag/summary.md`；`4a530e5` | P2 | frontend | 拆因 SSE 重连/组件挂载/缓存重建（P2-15） | 返回首帧长任务可解释或有优化；真实盘中性能项已 PASS，不得再记 BLOCKED |
| P-29 | **已关闭（B7.2）；2026-12-26 模板来源/API 已移除**：新建策略无常用/自定义双入口（R-24） | 原：用户必须手写代码与 JSON | 提交 `02f9bf9`；证据 `20261115/b72`（`ui-create-template.png`、`ui-create-custom-invalid.png`、`ui-create-template-text.txt`、`api-invalid-schema.json`） | P1 | product/ui/frontend/backend | 历史实现：常用只表单（当时服务端注入模板）/ 自定义 CodeMirror6 + `PARAM_SCHEMA`；当前：常用仅三预设生成 IR，无模板来源/API | 已满足：真实浏览器 `.cm-editor`、无内部 key；非法 schema 422；`vue-tsc` 0；当前模板移除定向测试通过 |

既有 P-01～P-16 全部保留（问题未关闭），**例外：P-05（R-12「拖线整组」）已于 2026-12-01 按新口径关闭——拖线只改被拖单腿是设计选择，不新增成组拖线**；P-04（R-11 拆页）并入 P-19。





---

## 11. 决策项（冻结后只留未决；已冻结项不再作为问题）

### 11.1 已冻结口径（不再征询，按本节实现）

| # | 决策点 | 冻结口径 | 落点 |
|---|---|---|---|
| **Q14** | 流动性分组与默认选择 | 三组：10 万门槛 / 50 万门槛 / 散户可做；仅散户组内 Top20 高、21-40 中、其余低；默认 = 散户组高+中；`UNKNOWN` 不默认；前端不显示 `NO_GATE` | R-20/R-21/P-23 |
| **Q16** | 默认 seed 的 `TREND_ATR` 源码 | 保留为默认 seed 普通 CODE 策略源码与回测/扫描内核；不暴露只读内置入口；模板概念/API 已移除 | R-22 |
| **Q18** | 多周期配置形态 | **2026-11-15 更新（替代旧 `context→trigger` 二段式，旧形态标 `SUPERSEDED`）**：配置 = `STRATEGY_PLAN`（必填，不参与执行）+ 可执行体（`IR` 多周期条件树 + 命名状态机 + 动作 + 执行/冷却，或 `CODE` + SDK v2）；每周期独立指标/ATR；只用闭合 bar/as-of；持仓归属开仓规则、平到 0 释放；默认不反手/不叠加/不接管外部（v1 仅 false）；执行 `next_open` 单根窗口、无 TTL；取消旧 pending 双表/旧运行时兼容层 | R-23.1～R-23.8/P-28 |
| **Q19** | 新用户默认策略初始化时机 | 用户创建时 seed 一份普通 CODE 策略；删后不重建；无模板/来源/默认 tag/单副本规则 | R-22/P-20 |
| **Q20** | 新建策略入口 | 常用策略仅三种预设（单周期/方向+触发/多阶段，表单生成 IR）/ 自定义策略（CodeMirror6 + `PARAM_SCHEMA`）；label 不显示 key；禁止 JSON；无模板来源/API | R-24/P-29 |
| **Q17** | 回测扫描多周期范围（2026-12-01 冻结） | **B：多信号周期 + 单执行周期**；候选按线性顺序评估、**不并行持仓**；运行时仍保持同账号同品种单一 ownership | R-11.9（**2026-12-04 批次 3 已实现并升 VD**） |
| **Q21** | 交易工作台信息架构（2026-12-01 冻结） | Tab=持仓/挂单/委托/成交/保护单，默认持仓，每 Tab 分页，成交按时间范围筛选（默认今日）；行右侧图标详情、持仓行跳品种；挂单撤改、委托只读、保护单 Tab 允许新建；保护单唯一入口在 Tab，旧 `/protective-orders` 硬删除（不重定向）；**路由采用方案 A：`/dashboard` 就地升级、不新增 `/trading`、不重定向（原 HomeView 路径保留）**；K 线定位为工作台内抽屉（保护线只读），关闭回原 Tab/分页/筛选并高亮原行，同 bar 成交聚合标记 | R-26 |

### 11.2 仍未决（不决定则对应项不得升级）

| # | 决策点 | 选项 | 推荐 | 影响 |
|---|---|---|---|---|
| Q1 | U-15 副图/540 指什么 | A 分时副图 / B K 线留白 / C 两者 | C | P-08；**2026-11-22 已关闭**：分时副图已由 B1/B2 关闭；540px 留白无复现路径且从未被断言 → **P-08 `SUPERSEDED`**；540/760 布局已由 `20261122/u15-layout` 真实浏览器 6 passed 补证，**U-15 升 `VERIFIED_DONE`**；≤760 侧栏固定属 F-46/F-51 DEFERRED |
| Q2 | 编辑器技术路线（详情编辑器） | A CodeMirror/Monaco / B 增强 textarea | 与 R-24 统一 CodeMirror6 | P-01 |
| Q3 | 扫描改造范围 | A 仅品种 / B 品种+参数+网格 | B | P-02 |
| Q4 | 策略更新止损语义 | A 新增 SDK API / B 明确非目标 | 待 architect | P-03 |
| Q5 | 「运行检查」深度 | A 语法/导入 / B 沙箱 dry-run | **B（2026-12-01 确认：尽量完整；PASS(SIM)、失败 fail-closed、不要求真实 CTP/实盘 T3）** | P-16 |
| Q6 | 删除确认是否本轮 | A 做 / B 继续 DEFERRED | A | P-06/P-07 |
| Q7 | 结算每日自动导入 | A 升级 / B 保持可做则做 | B | P-15；**2026-11-19 探针：SimNow 7x24 `ReqQrySettlementInfo` 连续 9 天 `ErrorID=0` 无 `Content`，当前不可行（外部条件，`backlog.md B-018`）** |
| Q8 | R-11 是否接受同页两 Tab | A 接受（改需求） / B 拆页 | 由 Q9 一并定 | P-04/P-19 |
| Q9 | 真实券商双账号是否本轮 | A 继续 DEFERRED / B 提供账号 | A | W-MA-F |
| Q10 | 结算「总盈亏金额」口径 | A 期末权益−期初权益 / B 平仓盈亏合计（含手续费） / C 含浮动盈亏 | A（与权益曲线同源）；B 作次级 | P-24/R-17.1 |
| Q11 | 结算两 Tab 与总视图范围 | A Tab=权益/结算记录，总视图=本人多账号 / B 再加 admin 全量 / C 保持单账号 | A | P-25/R-17.2/3 |
| Q12 | 回测「任务摘要压缩」形态 | A 主要指标一行 + 折叠次要 / B 固定摘要卡（6 指标精简） / C 保持现状只压缩头部 | A | P-22/R-11.5 |
| Q13 | 内置回测周期/换月显示 | A 周期由 `interval_minutes` 推导、换月显「不适用」 / B 只显示「—」并加 tooltip / C 不显示换月指标 | A | P-21/R-11.12 |
| Q15 | 回测日期范围是否本轮立项 | A 本轮 / B 下一批 | A（与 F-59 合并） | P-17/R-11.3 |

### 11.3 数据缺口（不猜具体名单/权重/默认策略内容）

| ID | 缺口 | 影响 | 需要谁提供 |
|---|---|---|---|
| D-01 | 散户评分数据源、权重、阈值、更新频率（交易权限/合约价值/保证金/交易时段/波动）；final list **不猜** | **已由 B7.1 落地（不改冻结语义）**：采用硬编码交易所适当性映射 + 20 日日均成交额组内排名，来源元数据随 `liquidity_meta` 返回；不再阻塞 R-21 | 用户 + architect/backend（后续如需外部评分源另立需求） |
| D-02 | 多周期数据覆盖：目标品种在 1m/3m/5m/15m/60m/日线的可用历史与缺口 | **已由 B8-F-02 落地（不改冻结语义）**：rb 15m→3m（2026-05-01～11-17，lookahead 19254 PASS）、rb 60m→15m（6018 PASS）、rb+IF 15m→3m（32808 PASS）均以真实完整数据完成；后续新增品种/区间按同一口径复验 | backend/quant |
| D-03 | 新用户默认策略 seed 的代码内容、参数、名称 | **已落地**：`default_strategies.py` 仅保留内部 seed 常量（code/params_schema/default_params/默认品种/周期）；无模板 API/清单（模板已移除），常用策略为前端三种预设；不再阻塞 R-22/R-24 | 用户 + product（如需调整默认 seed 内容改内部常量） |
| D-04 | R-23 多周期规则的数据模型与调度实现细节 | **已关闭（B8-A）**：迁移 `b8a1c2d3e4f5`（`kind/plan/ir` + 四个新表）与 `e8f9a0b1c2d3`（ownership reserved_qty）已落地；代码事实为准 | architect |
| D-05 | Q10～Q13、Q15 对应回测/结算子项口径（Q17 已于 2026-12-01 冻结，移出本缺口） | P-17/P-21/P-22/P-24/P-25 无法升级状态 | 用户 |

---

## 12. 唯一真相声明

- 本文件是**需求状态的唯一活矩阵**：§0 统计、§6/§7/§7.1 子项、§9 缺口为准；`product.md`/`backlog.md` 中的摘要与本文冲突时，以本文为准。
- **实际行为**只以代码、运行结果、测试证据为准；`page-actions.md`/`test-coverage.md` 是证据输入，不定义需求状态；git 历史/`backend/data/acceptance/` 是历史验收记录，不回写本矩阵；`docs/features/*.md` 只描述现状，不标需求 DONE/PARTIAL。
- **冻结状态**：`v2 FROZEN 2026-11-14`；此后按新 ID/版本更新 active 行，不追加按日期历史 delta 流水，历史查 git。
- 当前 active 状态与行内证据为唯一维护内容；历史验收统计、覆盖闭环快照（原 §13）和变更流水查 git 与 `backend/data/acceptance/`。
