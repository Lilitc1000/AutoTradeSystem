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
| L1 需求源 | 用户到底要什么、哪版口径 | §1 | `backlog.md §3/§4`、`inventory.md §六`、`product.md` 用户偏好、本轮用户冻结原话 |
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

> **2026-12-05 delta（批次 4 保护单 R-08/R-12 收口完成 + 批次 5 F-80-C 豁免/收口清理，不改冻结号）**：**R-08、R-12 由 `PARTIAL` 升 `VERIFIED_DONE`（PASS(SIM)）**。统计：**VD 123→125、PARTIAL 2→0**（R 组 VD 45→47、PARTIAL 2→0）；MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130 不变；**§9.2 需求级缺口合计 2→0**（R 组 PARTIAL 归零，无其它缺口）。**R-08 交付**：SDK v2 新增声明式 `ctx.update_protective(symbol, kind, *, trigger_price=None, quantity=None, reason="")`（仅记录 `PROTECTIVE_UPDATE` 意图），父进程 `_handle_protective_updates` 注入 `spec.instance_id/spec.account_id` 调专用 `update_strategy_protective_order`——只更新**本实例创建且仍 ARMED**的保护单触发价/数量；定位键 `(instance_id, account_id, ownership.contract, symbol, kind)` 必须唯一（0 张 NOT_FOUND、多张 AMBIGUOUS 均 fail-closed）；数量强制 `≤ protective_parent_remaining`；tick/边界与人工 C08 同口径；`trailing_mode!=NONE` 拒绝；不同步 CTP（本地条件单，下一轮 `list_armed_protective_orders` 生效）；写 `audit_log(action="protective.update", actor=instance_id, detail.source="strategy", before/after)`（同事务）；拒绝写 `RiskEvent(P1，身份不一致 P0)` + `INTENT_REJECTED` 且不中断整根 bar；同值幂等 `changed=false`。**删除 `allow_strategy_managed` 布尔旁路**（人工 API 对策略单仍 409 `PROTECTIVE_STRATEGY_MANAGED`，无隐藏放行开关）。**R-12 交付**：OCO 成组改价只走表单 `PATCH /api/protective-orders/oco/{group}`（整组事务、失败回滚、旧值保留），K 线拖线只 `PATCH /{id}` 被拖单腿（兄弟腿不变、无成组拖线、抽屉零 PATCH），唯一入口仍工作台保护单 Tab（`/protective-orders` 404）；补齐 mock 的 `protectivePatchCalls/ocoPatchCalls` 计数与目标 id 网络断言。**dry-run 缺陷修复（本批引入后当日闭环）**：`strategy_dry_run._DryRunCodeRuntime` 新增 `_handle_protective_updates` no-op——含 `ctx.update_protective` 的 CODE 策略保存/启动 dry-run **零副作用通过**（不访问 DB、不写 protective/audit/risk、不因无账号判 FAIL），补 `test_update_protective_is_skipped_without_db_side_effects`/`test_save_and_start_gate_accept_update_protective_code`/bwrap 用例。**批次 4 证据**：`r0f` **4274 passed / 0 failed / 0 error（445s，含迁移无关）**、定向 **192 passed**、`vue-tsc` 0 error、受影响 E2E **31 passed**（`protective_order_workflow` 16 + `trading_desk_kline_drawer` 5 + `trading_desk_protective` 7 + `trading_desk` 3）；**E12-4-05 = 真实测试 PG 集成（`test_worker_update_persists_real_pg_and_manual_patch_is_409`：进程内 `LiveCodeWorker` 真跑 `on_bar` → 生产父进程 → 真实 service/PG → 触发价 3480→3490、数量 1→2 落库 + 审计 + 人工 409）+ 真实浏览器 E2E（mock API）组合**（唯一外部替身：CTP 持仓快照 + 前端 mock API；**非真实 T3/CTP，不宣称真实柜台触发/成交联动**）；证据 `backend/data/acceptance/202612/batch4/`、`20261205/e12-4-05-strategy-protective-sim/`。**批次 5 证据**：`r0` **4388 passed / 0 failed / 0 error（1019s，含迁移）**、全量隔离 E2E **228 passed / 0 failed / 3 skipped（9.8m）**、`vue-tsc` 0 error；F-80-C EXEMPT 记录完整（`current §8.4` + `backlog §1.4`）、旧入口/旧实现 grep 0、domain 依赖方向与前端 feature 出口规则通过；证据 `backend/data/acceptance/202612/batch5/`。**未做**：真实 CTP T3（真实柜台触发/成交联动/断线）按用户 PASS(SIM) 口径不做，登记 `backlog.md §1.4`。**E12-5-05 已执行：执行计划与批次 4/5 设计页已于提交后删除（见 git 历史）。** **只改文档；未改代码/测试；未 commit。**

> **2026-12-04 delta 追加（批次 3 · A2c 慢执行/pending 完成，不改冻结号、不升级统计）**：**R-11.9、R-11.12 保持 `VERIFIED_DONE`，统计不变（VD 123 / PARTIAL 2 / 其余不变，合计 130）**；本条覆盖此前「`signal<execution` 422 fail-closed、不实现慢执行/排队」口径——**现 `signal<execution` 合法并已支持慢执行**。**交付**：① **慢执行引擎**——signal 先在信号周期收盘产生并入 pending 队列，execution bar open 按 `created_ts <= exec_bar.ts` 入册；确认用 **execution bar open 之前截断**的信号输入（无未来函数），下一根 execution bar open 重确认（趋势仍成立 / ATR 止损仍触及，默认 fail-closed）后按该 open 成交；覆盖/反向记 `SUPERSEDED`、换月先取消记 `CANCELLED_ROLL`、风控拒单 `RISK_REJECTED`、无后续 execution bar 记 `EXPIRED`，终态不可变、单 `(instance,symbol,rule)` 键唯一，逐笔审计与 `pending_stats`。② **快执行零回归**：`signal>=execution` 对拍 A2b `before.json` 六域 **diffs=0**，不产生 pending 记录。③ **A3 扫描契约增量**：移除慢执行 422；慢执行缺前序数据返回 `SCAN_DATA_MISSING(cycle=confirmation)`；候选行/响应带 `pending_stats`。④ **前端**：慢执行提示、结果视图、pending 统计接入。**真实离线数据验收**：`backend/data/bars` 2025-09，rb/TA/MA × `1m→15m`/`5m→30m`/`15m→60m` **9/9 组合成功、created_total=1704**（46 条抽样覆盖 FILLED/SUPERSEDED/INVALIDATED/RISK_REJECTED/CANCELLED_REVERSE/EXPIRED/REJECTED，逐笔 `confirmation_input_ts <= decision_bar_ts`、`fill_ts >= decision_bar_ts` 全过）；**非实盘、无 CTP/网络**。**证据**：定向 pytest **150 passed**、ruff/mypy 通过；后端 `r0f` **4102 passed**；前端 `vue-tsc -b` **0 error**、全量 Vitest **103 files/1083 tests**；UI 复审通过；reviewer 通过；证据 `backend/data/acceptance/202612/batch3/a2c/`、`backend/data/acceptance/20261204/batch3-backtest/`。**已知残余**：`CANCELLED_ROLL` 在 2025-09 真实样本未触发（由固定样本用例覆盖，不冒充真实数据）；A2b 证据为外部来源；真实离线仅 2025-09、3 品种，更长区间/更多品种换月 pending 取消待后续扩展；本批未 commit。更新 §3、§9.1 中「`signal<execution` 422 / 不支持慢执行」表述与 `docs/features/backtest.md`、`docs/backlog.md`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。**

> **2026-12-04 delta（批次 3 · 回测多周期 R-11.9/R-11.12 完成，不改冻结号）**：**R-11.9、R-11.12 由 `PARTIAL` 升 `VERIFIED_DONE`（PASS(SIM)，回测离线批次，不要求真实 CTP T3）**。统计：**VD 121→123、PARTIAL 4→2**（R 组 VD 43→45、PARTIAL 4→2）；MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130 不变；§9.2 需求级缺口合计 4→2（**余 R-08/R-12**）。**交付**：① **R-11.9** 扫描升级为「多信号周期（1–4，去重按分钟升序）× 参数网格 × **单执行周期**」，`execution_interval` **真实参与成交**（A2 真双周期引擎，`signal>=execution`；`signal<execution` 预检 **422 fail-closed**，不实现慢执行/排队）；候选 = 信号周期 × 参数组合，**线性串行、同刻最多 1 个活跃候选、不并行持仓**，每候选独立 portfolio/broker/runtime、不写 DB/ownership；稳定排序键 `(-sharpe, -total_return_pct, max_drawdown_pct, interval_minutes(signal_interval), params_tuple)`，同输入可复现；单候选失败进 `failures` + `partial=true`，0 成功 422；旧单值 `interval`/旧 `grid_scan`/旧前端 `lib/backtest_scan.ts` 与假执行周期控件**同批删除**，前端扫描迁入 `features/backtest`。② **R-11.12** 内置/CODE/IR 三路报告统一输出 `execution_interval`/`signal_intervals`（新增 `*_applicable`）与 `roll_applicable/roll_status/roll_reason/roll_count/roll_executed_count`；内置周期由 `interval_minutes` 推导（`60m`/`4h`/`day`），用户/IR 用真实值；换月三态 `UNAVAILABLE/NO_ROLL_DATA`、`NOT_APPLICABLE/NO_EVENT_DATA`、`APPLIED/NO_EVENT_IN_RANGE`、`APPLIED`；**历史报告缺字段后端不回填**，前端显示「不适用（历史任务未记录）」，不再用 `-`/`0` 冒充。**证据**：后端 `r0f` **4080 passed**；A0 对拍门 PASS（固定样本 8 例 + 真实 rb 2025-01-01～11-30、4 次真实换月，不可接受漂移 0；`backend/data/acceptance/202612/batch3/a0/`）；A1/A2/A2b/A3/A4 各自 PASS，**A0 六域（指标/权益/成交/换月/成本/运行语义）零漂移**、单一实现门禁通过；前端 `vue-tsc -b` **0 error**、全量 Vitest **103 files/1076 tests**、定向 E2E `backtest_multitimeframe_scan` **3 passed** + 旧回测相关 **16 passed**（`backtest` 2 + `backtest_scan_permission`/`backtest_settlement`/`backtest_cost`/`backtest_strategy_switch` 14）；UI 真实截图复审通过，证据 `backend/data/acceptance/20261203/batch3-backtest/`；reviewer 通过（2 严重已修；残余 1 一般：实现使用 `SCAN_SIGNAL_INTERVAL_INVALID`，设计页 §5.3 未列该码，**契约文档待 architect 回写**）。**历史报告/旧请求兼容口径**：旧扫描请求（含 `interval` 或缺失 `signal_intervals`/`execution_interval`）直接 422，不做隐式映射；旧回测报告按字段缺失 fallback，不重跑旧任务。更新 §0.3/§0.4/§3/§4.1/§5.2/§5.4/§6/§8.1/§9.1/§9.2/§12 与 `docs/features/backtest.md`、`docs/backlog.md`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。**

> **2026-12-03 delta（批次 2 · 策略编辑器 R-01/R-03/R-09 完成，不改冻结号）**：**R-01、R-03、R-09 由 `PARTIAL` 升 `VERIFIED_DONE`（PASS(SIM)，不要求真实 T3）**。统计：**VD 118→121、PARTIAL 7→4**（R 组 VD 40→43、PARTIAL 7→4）；MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130 不变；§9.2 需求级缺口合计 7→4（余 R-08/R-11.9/R-11.12/R-12）。**交付**：① **R-01** 策略详情源码与历史版本预览统一 CodeMirror（`.cm-editor`，高亮/行号/缩进；运行中版本只读），旧源码 textarea 删除；② **R-03** 参数按 `PARAM_SCHEMA` 渲染四类结构化字段（数字/布尔/枚举/文本），显示 label 不显示 key、非法值内联错误、payload 结构化生成，旧 `schemaText` 裸 JSON 主路径删除；③ **R-09** 保存/启动策略触发**分层沙箱 dry-run**（最小启动层：代码加载、语法/import 白名单/敏感名/入口映射、真实 bwrap worker、无网络/无凭证/只读源码/超时；短样例模拟层：多品种/多周期样例 bar + fake broker、异常/intent 合法性/基本 ownership/风控/超时），**零副作用**（不写 `trade.order`/`strategy_order_intents`/订单/持仓/保护单、不连真实 CTP/行情），**失败 fail-closed、拒绝保存/启动、不得启动 LIVE**；旧 `/validate` 前后端切换与旧“仅语法检查”主路径删除，运行检查面板展示语法/导入/沙箱结果。**ACL/worker 隔离**：`strategy_validation` 独立进程（同镜像、无公开端口、Redis 请求/响应），**无 DB/CTP、不读取 `.env`、只挂 backend**，validation 专用 ACL user、仅持验证 Redis 权限、**不能访问 trade key**；`api_dashboard` **不加 cap**（无 bwrap 权限），dry-run 只在 validation 执行、不回退 API 本地执行。**`VALIDATION_REDIS_URL` 为必填 fail-closed（不回退 `REDIS_URL`）**——设计页/执行计划口径已于 2026-12-03 统一为必填 fail-closed，与实现一致（`backlog.md §1.9 B2-DOC-P2 CLOSED`）。**证据**：后端 `r0f` **3994 passed**；前端 `vue-tsc -b` **0 error**、全量 Vitest **102 files/1056 tests passed**；定向 E2E **7 passed**（`strategy_editor` + `strategy_editor_dry_run`）；**真实部署栈 API→`strategy_validation` dry-run 200 PASS**（API 容器无 bwrap 权限、validation 容器 bwrap 成功）；reviewer 通过（2 条严重已修；原一般项 `VALIDATION_REDIS_URL` 文档口径已于 2026-12-03 统一为必填 fail-closed）；**UI 真实截图 7 张**（`backend/data/acceptance/20261202/batch2-strategy-editor/`）复审通过，**0 P0/P1**；**UI P2 已于 2026-12-03 最终收口**：B2-UI-02/03/04/05 已修（折行续行缩进、操作卡重复错误、文案“下方”、截图统一激活），B2-UI-01 按主题口径 **ACCEPTED**（保留 Naive primary 绿色主操作、蓝色 `--accent` 用于信息强调/导航），不再判缺陷；技术残余（Redis List 非 at-least-once、v1 无缓存、样例级风控、validation 单点、无真实 T3）为已接受设计限制，不阻塞。**E2E 已拆分**：`ui_acceptance_offline.spec.ts` 拆为 `settlements_equity_range.spec.ts`/`settlements_records_import.spec.ts`/`protective_order_precision.spec.ts`/`strategies_ui_management.spec.ts` + `ui_acceptance_helpers.ts`，旧文件删除；拆分后 4 spec **5 passed**、策略 dry-run **6 passed**、命名门禁 **6 passed**。详见 `backlog.md §1.9`。**R-12/R-11.9/R-11.12/R-08 等其余需求状态不变。**

> **2026-12-02 delta（R-26 批次 1 尾项完成，覆盖批次 1 主体 delta）**：**R-26 交易工作台保持 `VERIFIED_DONE`（PASS(SIM)）**，统计不变：**VD 118 / PARTIAL 7 / MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130**。**尾项交付**：① **周期口径**——K 线默认周期由 60m 改为 **`day`**；`/market/:symbol` 详情页与工作台 K 线抽屉共享同一模块级状态与 `localStorage` key `ats.market.interval.v1`，共享后端可用周期集合（含 4h）；无存储、读取异常、非法值一律降级 `day`，打开抽屉/切换成交沿用当前共享周期不重置；详情↔抽屉双向联动，不写 URL/history。② **F-116 CLOSED**——`GET /api/protective-orders` 新增 `kind`，列表/total/统计**下推 SQL 服务端过滤**，前端删除“类型筛选作用于当前页”文案。③ **F-117 CLOSED**——列表支持 `oco_group`，前端点击 OCO 入口后按组读取完整腿；仅「恰好 2 条、均为 ARMED、止损/止盈各一、可编辑、无策略/旧 trailing」才打开组改价，否则 **fail-closed** 提示且不提交半组；跨页组可操作，`PATCH /oco/{group}` 契约未变。**证据**：后端保护单定向 **50 passed**、`r0f` **3912 passed（332s）**；前端 `vue-tsc -b` **0 error**、全量 Vitest **100 files/1032 tests passed**；定向 E2E **25 passed**（drawer 4 + protective/workflow 21，分两次运行）；reviewer 通过（无严重；周期 fallback/可用集合两条一般项已由前端修正）；**UI 审（真实 Chromium 截图）复审通过**——初次 4 条 P1（保护单统计色、OCO 当前值裁切、5 根 fixture 下 K 线主副图误读、760 抽屉不显示成交列表）已由 frontend 修复，复验 **0 P0/P1**；残余 5 条 P2（OCO 输入无千分位、主操作按钮青绿色与基线文字不一致待以 theme 为准、风险度绿色标记语义、买卖点密度、日线 bar 标题含 `00:00:00`）仅记录不阻断。证据目录 `backend/data/acceptance/20261202/r26-batch1-ui/`（gitignored，7 张 PNG + `README.md`），截图脚本 `scripts/test/ui_audit.sh`（隔离 E2E 栈 Chromium，1440×900 / 760×900 两视口，fixture 约 120 根日线）。旧 `/trading`、`/protective-orders` 404、五 Tab/分页/抽屉等主体交付不变。**R-12/R-09/R-11.9 等其余需求状态不变。**

> **2026-12-01 delta（覆盖 2026-11-26 的 117/8 口径）**：① 新增 **R-26 交易工作台**（叶子 129→130、MISSING 0→1，状态 `MISSING`）；② **F-80-C 由 `PARTIAL` 转 `EXEMPT`**（用户决定跳过 LIVE 无行情 UI，不冒充真实 T3），PARTIAL 8→7、EXEMPT 0→1；VD 117 / SUPERSEDED 4 / BLOCKED 0 不变，合计仍按新叶子为 130。**R-26 未实现不得记 VD；F-80-C 不得记 DONE。**（本条已被 2026-12-02 R-26 批次 1 完成 delta 覆盖）

> **2026-11-26 计数口径修正（不改冻结号）**：以逐行状态为真相源重算——R 组 `PARTIAL` = `R-01/R-03/R-08/R-09/R-11.9/R-11.12/R-12` 共 **7** 条（R-23.1～R-23.8 已全部 `VERIFIED_DONE`，见 §7.1.4 子项表）；`S-11` 已 VD；`F-80-C`（1，E 已 VD）= **8**，故 **VD 117 / PARTIAL 8**。此前总表把 R 组误记 6 条、F-80 误记 2 PARTIAL，属计数口径不一致；中间口径 115/10、116/9 均已被本行覆盖。合计 129、SUPERSEDED 4、BLOCKED 0 不变。**（本条已被 2026-12-01 R-26/EXEMPT 口径覆盖：VD 117 / PARTIAL 7 / MISSING 1 / EXEMPT 1 / 合计 130）**

> 2026-11-15 B6 回写：R-11.3/R-11.5/R-17.3 由 `MISSING` 升级 `VERIFIED_DONE`（MISSING 7→4、VD 60→63）。
> 2026-11-15 B6.5 回写：R-11.7/R-11.8、R-02 由 `PARTIAL` 升级 `VERIFIED_DONE`（VD 63→66、PARTIAL 14→11）；R-11.9 仍 `PARTIAL`（明确单信号，多周期扫描留 B8/R-23）；R-03 保持 `PARTIAL`（扫描参数/网格已表单化，策略新建 JSON 归 R-24）。
> 2026-11-15 **B7.1/B7.2 回写**：R-20/R-21/R-22/R-24 与 **R-11.10** 由 `PARTIAL`/`MISSING`/`IMPLEMENTED_UNVERIFIED` 升级 `VERIFIED_DONE`（VD 66→71、PARTIAL 11→10、IU 36→35、MISSING 4→1）；**R-23 多周期多规则仍 `MISSING`**（本批未涉及，留 B8）。R-21 真实数据 stale 分支未验（非阻塞，见 §7.1.2）。
> 2026-11-15 **B8/R-23 拆分（v3 delta，不改冻结号）**：R-23 按 `docs/features/strategy-ir-and-runtime.md §16.2` 与用户 2026-11-15 指令拆为 **R-23.1～R-23.8**（配置形态由 `context→trigger` 二段式替代为 **STRATEGY_PLAN + Strategy IR v1 / CODE**；旧二段式标 `SUPERSEDED`）。**父项 R-23 与 8 个子项均为 `MISSING`**（计划 B8-A～E，尚未实现）；叶子条目 121→128、MISSING 1→8，其余计数不变。**设计完成不等于实现完成，本 delta 不升级任何子项。**
> 2026-11-17 **行情链路 delta（不改冻结号/不改叶子状态）**：`SRC-F80` 口径按当前代码增补——tq_stream 只订阅 quote+1m（其余周期本地 session 聚合）、快照 TTL 14 天 + `closed` 收盘质量（可展示不可执行、`stale` 仅盘中）、CTP 不发 canonical `md.bar`（2026-11-22 起发布源频道 `md.bar.ctp.{symbol}`，canonical 仍由 tq_stream 仲裁发布）、MANUAL_VIEW 默认 60s 短租且前端 30s 续租且无固定 bootstrap、`build_intervals` 默认保留官方 K 只补空白 + maintenance 末根/末桶门禁、**day 缺首根盘中发布 `partial=true/final=false` forming（只展示、不落盘、不驱动策略；REST 同口径；前端 partial 只更新 close、不覆盖 REST OHLCV 并显示「日线数据不完整」）**、tq_stream 启动用本地完整当日 1m + TQ 覆盖 seed 避免 day open/high/volume 失真。**本 delta 不新增/升级任何需求叶子，不改变 §0.3 统计**；实现已提交 `daeca3b`/`567650a`/`79b2181`/`2a6ff26`/`4b1b836`，真实证据 `20261117/night-remaining`（rb closed 跨源 1 passed）、`20261117/day-open`（8 周期实时、MANUAL_VIEW、日线末根 FAIL 后修复）、`20261117/day-partial-page`（盘中 partial PASS，R1 页面覆盖失真已随 `1ef33c0` 修）、`20261117/day-partial-final`（修复后逻辑/条件渲染 PASS，**13:30 实时项因休市仍待补验**）。MANUAL_VIEW/CLOSED/全周期归入既有 F-80 子项，不新增叶子。
> 2026-11-18 **B8 批次回写（不改冻结号）**：依据 `3a38a4f`（B8-A/B/D 契约/IR 回测/可观测前端）、`f3d446b`/`1254c62`/`62d5279`/`06f3055`/`06c7c50`/`d8f5f8c`（B8-C1～C5/B8-E）、`6c8eb37`（补齐 `code_entrypoints` 迁移）与证据 `20261116/tick-load`、`20261117/{day-open,night-b8-ir,night-remaining,c5-ag-retest}`、`20261118/{c5-ag-final,c5-open-final,c5-day-final}`：**R-23.1～R-23.8 由 `MISSING` 全部升级 `PARTIAL`，父项 R-23 同步 `PARTIAL`**；MISSING 8→0、PARTIAL +8（R 组 7→15）。依据不足不升级 `VERIFIED_DONE` 的点：① 真实 API 仅覆盖 validate/create 成功路径，错误码/expand/一致性负路径仍只有单测（R-23.1）；② 真实多品种运行未验、断线/缺数据部分仅单测（R-23.2）；③ LIVE `next_open` 未启用（`EXECUTION_CAPABILITY_UNAVAILABLE` 仍为当前行为），实盘段未宣称（R-23.3）；④ 手工/外部/换月/账号隔离的 ownership 未全验（R-23.4）；⑤ 私有属性/沙箱越权与 PLAN 一致性负路径仅单测（R-23.5）；⑥ 前端状态面板/规则编辑器无真实浏览器证据（R-23.6）；⑦ **LEGACY 运行时拒绝与首实例运行缺真实运行证据**，生产切换只证明无旧 worker（R-23.7）；⑧ 真实回测样例是 `15m→1m`/`3m+15m+60m→1m` 单品种，非规定的 `15m→3m`/`1h→15m` 与多品种（R-23.8）。**B8-E 已完成不等于 R-23.7 DONE；不得用提交 hash 或生产健康检查冒充 LEGACY 拒绝证据。**
> 2026-11-18 **auth_required delta（新增 R-25）**：依据 `fa9d25f`（账号级可选认证码）新增 **R-25 账号认证开关 `auth_required`**（默认 true；false 时 AppID/AuthCode 可为空，CTP 仍 ReqAuthenticate 发空值；不按 BrokerID 猜测）。**状态 `PARTIAL`**：后端字段/迁移/校验/单测与真实 API 创建 NSight 1458 已完成（提交说明），但**前端账号表单无该开关，页面无法创建/切换 auth_required**；原 F-115「AuthCode 新建必填」口径被 R-25 替代（UserID 长度部分仍 VD）。叶子 128→129、PARTIAL 10→19（含 R-23 8 项与 R-25）。
> 2026-11-18 **B8-F 证据收口 delta（不改冻结号）**：依据 `backend/data/acceptance/20261118/b8f/README.md` 与 `f01`～`f04` 证据、`20261118/{c5-open-final,c5-day-final,intraday-accounts}`：**R-23.1、R-23.7、R-23.8 由 `PARTIAL` 升 `VERIFIED_DONE`**——① R-23.1：真实 API 负路径 8 项 422（`PLAN_MISSING`/`PLAN_SCHEMA_VERSION_UNSUPPORTED`/`IR_SCHEMA_VERSION_UNSUPPORTED`/`PLAN_RULE_MISMATCH`/`IR_POLICY_UNSUPPORTED`/`IR_INVALID`/`IR_PRESET_NOT_FOUND`/`IR_EXECUTION_TIMEFRAME_INVALID`，错误 `path` 均正确）+ expand 200 且回灌 `compiled_hash` 一致；② R-23.7：LEGACY 实例启动 API 422 `LEGACY_STRATEGY_RETIRED`、supervisor 实际拒绝并写 `strategy.live_rejected` + `risk_events P1`，首 IR SIM 实例真实 STARTING→RUNNING（状态 API RUNNING/SIM/rb）；③ R-23.8：真实回测 A `bt-6c9eba408671`（rb 15m→3m，lookahead 19254 PASS、execution 288 PASS，timeline 1540）、B `bt-366b4a0ab146`（rb 60m→15m，lookahead 6018 PASS、timeline 476）、C `bt-2b19d75dc1d7`（rb+IF 双品种 15m→3m，lookahead 32808 PASS、IF 事件 1106），`next_open` 实据信号 09:30→执行 09:33 bar open。**R-23.2/23.3/23.4/23.5/23.6 保持 `PARTIAL`**：LIVE 未启用（R-23.3）；断线/单品种缺口不阻断（R-23.2）、手工平到 0/换月/账号隔离（R-23.4）、SDK 私有属性越权负路径（R-23.5）、前端规则页动作文案 `undefined` 与未声明字段展示（R-23.6）仍缺证据或存在用户可见缺陷。**R-25 由 `PARTIAL` 降为 `IMPLEMENTED_UNVERIFIED`**：前端 `auth_required` 开关已在工作区实现（`AccountsView.vue`/`api/accounts.ts`/`lib/accountAuth.ts` + Vitest `accounts_auth_required.spec.ts`），但**未提交、且无真实浏览器 E2E**，不能标 VD。统计：VD 71→74、PARTIAL 19→15、IU 35→36。
> 2026-11-18 **R-23.3 状态口径纠正（不改冻结号）**：R-23.3 **由 `BLOCKED` 纠正为 `PARTIAL`**——其 SIM 段 `next_open` 成交、单根执行窗口、无 TTL、UNKNOWN 撤单取消均已 PASS，tick 压测三档 + 86×30min 亦 PASS；只有 LIVE 子段因用户未启用 `live_execution_capability` / 无真实实盘环境而无法执行（`20261118/b8f/f04` 422 `EXECUTION_CAPABILITY_UNAVAILABLE`）。整项不应因单一外部子条件记 `BLOCKED`，应保持 `PARTIAL` 并在证据中注明 **LIVE BLOCKED**。统计：PARTIAL 13→14、BLOCKED 2→1。**不得为对齐统计而改状态。**
> 2026-11-18 **夜盘性能 + R-23.5 T3 总线 delta（不改冻结号）**：① 依据 `backend/data/acceptance/20261118/night-live/`（真实夜盘 21:36–21:41，单 `md.quotes.batch` SSE 1 连接、86 品种、1.62 帧/s、hover p95 1ms、点击 174ms、返回再点 72ms、返回长任务 70ms、K 线窗口 1500/末根实时），**P2-16 由 `BLOCKED` 关闭（PASS）**；真实盘中性能不再记 BLOCKED，`P2-15` 的返回瞬间长任务（本轮 70ms、基线 62–88ms）仍 OPEN。② 依据 `backend/tests/processes/test_strategy_live_core.py::TestRealBwrapZeroTradeOrderBus` **4 passed**（真实 bwrap、不 mock `SandboxProcess`，走生产 `StrategySupervisor._consume_live_bars`；总线替身断言 `publish_order_command` 零调用、落库 intent 为空），**R-23.5 由 `PARTIAL` 升 `VERIFIED_DONE`**；该测试为工作区未提交。③ **R-23.4 保持 `PARTIAL`**：318 夜盘窗口内在线但无持仓、无第二 active 账号，未造仓/未真实下单，不构成 T3 证据。统计 VD 76→77、PARTIAL 14→13；R 组 VD 32→33、PARTIAL 11→10。
> 2026-11-22 **CTP 行情/bar/选源/保护单回退 delta（F-80 扩展；不改冻结号/不改叶子统计）**：永久口径（`system-trading.md`「CTP bar / 策略选源 / 保护单回退」、`inventory.md §8.8`、`docs/agents/backend.md`「行情分源（F-80）」）下 **CTP-A～E 代码已完成**——md_gateway 按账号将 CTP tick 聚合为 1m 并派生 3/5/15/30/60/4h/day，发布 `md.bar.ctp.{symbol}`（带 `source=ctp/account_id/contract`，不写 canonical、不写 Parquet）并写 MD 健康键；tq_stream 发布 `md.bar.tq.*`，内部 canonical 仲裁（宽限内 CTP 优先、否则 TQ、迟到源不回改），Parquet 增 `source` 列且只补缺不覆盖；strategy_core LIVE 按绑定账号 CTP 优先、TQ final 回退并持久化 `strategy_order_intents.bar_source`（`ctp` / `tq` / `tq_fallback`），无可用 bar 时该 `(symbol,timeframe)` 暂停新 OPEN（`DATA_GAP/BAR_SOURCE_UNAVAILABLE`），SIM 仍只消费 TQ；保护单 MD/TD 独立健康，MD 不可用且 TQ 新鲜 ≤5s 时仅 **reduce-only** 回退，`protective_orders.trigger_quote_source/ts` 可审计，TD 不可用/TQ 过期记 P0；前端 bar 来源/回退/缺口徽标。**落盘口径**：SimNow 仿真前置 bar 标 `canonical_eligible=false`，不进入正式历史（7x24 仅调试）；生产历史优先级 **真实 CTP > TQ > TDX**，同一 `(symbol,interval,ts)` 单源、不拼接。**门禁**：R1 **2814 passed**、MIG **77**、CTP-E E2E **6 passed**、`vue-tsc` 通过；**R0 未跑**。**未做**：真实 CTP T3、CTP 断线/恢复注入、标准仿真交易时段联调（AC-CTP-17）。因此 CTP 仅达代码 + 离线/契约证据（最高 `IMPLEMENTED_UNVERIFIED`），**不升级 F-80 任一子项**：F-80-B 仍 IU、F-80-C/E 仍 PARTIAL；**统计不变（VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129）**。**不做交易资格表**：无资格品种行情仍 CTP 优先、TQ 回退，不拦截行情；下单由券商/CTP 拒绝。
> 2026-11-22 **UI 类 IU 二次离线补证 delta（不改冻结号）**：依据 `backend/data/acceptance/20261122/ui-iu2/` 与新增真实浏览器 + 真实后端 E2E（**5 passed**，仅交易类（下单/平仓）与 start 请求被截获以防真实成交，其余走真实业务接口）——**P2-02（下单 `account_id` 必填）、F-23（策略切换竞态）、F-24（busy 禁用）共 3 条 `IMPLEMENTED_UNVERIFIED` → `VERIFIED_DONE`**。据此 F 组 VD 36→38、IU 15→13；P2 组 VD 2→3、IU 4→3。**U-15 保持 `IMPLEMENTED_UNVERIFIED`**；**P-08 建议 `SUPERSEDED`**（代码复核 540px 留白无复现路径、540 从未被断言；≤760 侧栏固定属 F-46/F-51 DEFERRED，不属 U-15）；U-15 若要升 VD 仍需 540/760 截图。统计：**VD 87→90、IU 25→22**，PARTIAL 13 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 不变，合计仍 129。
> 2026-11-22 **U-15 布局 + 剩余 F 类 IU 离线补证 delta（不改冻结号）**：依据 `backend/data/acceptance/20261122/u15-layout/`（540/760 × 有数据 K 线/分时/空态，6 张截图 + `README.md`/`run.log`）与 `20261122/f-iu/`（pytest 157+38+34、Vitest 127+12、真实浏览器 F-70/F-97），新增 `frontend/tests/e2e/symbol_layout_breakpoints.spec.ts`、`ui_regression_offline.spec.ts`，并将 E2E 代号文件重命名——**U-15 由 `IMPLEMENTED_UNVERIFIED` 升 `VERIFIED_DONE`**（540/760 两视口无横滚、图表有高度、无未解释底空；P-08「540px 留白」无复现路径，按 `SUPERSEDED` 关闭）；**F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-97/F-102/F-107/F-109/F-113 共 12 条 `IMPLEMENTED_UNVERIFIED` → `VERIFIED_DONE`**（pytest/Vitest/真实浏览器，证据 `20261122/f-iu`）；**F-77 → `SUPERSEDED`**（结算权益曲线已被 R-17.5 取代且 VD）。统计：**VD 90→103、IU 22→8、SUPERSEDED 3→4**，PARTIAL 13 / MISSING 0 / BLOCKED 1 不变，合计仍 129。
> 2026-11-22 **UI 类 IU 离线补证 delta（不改冻结号）**：依据 `backend/data/acceptance/20261122/ui-iu/`（`README.md`、`run.log`、12 张截图）与 `frontend/tests/e2e/ui_acceptance_offline.spec.ts`（隔离 lane `autotrade_test` + `frontend_e2e` + `api_dashboard_e2e`，**真实浏览器 + 真实后端业务接口、无 `page.route` mock**）——**首轮 5 passed**（R-17.4/17.5/17.6、F-22/F-25/F-53、U-12/U-13/U-14），U-09 首轮以 `test.fail` 取证暴露 Decimal 尾零未修；**U-09 修复后定向 E2E 1 passed**。据此按 §0.2 `T2-E2E-REAL` 定义升级：**R-17.4 / R-17.5 / R-17.6、F-22、F-25、F-53、U-09、U-12、U-13、U-14 共 10 条 `IMPLEMENTED_UNVERIFIED` → `VERIFIED_DONE`**（R-17 六个子项至此全部 VD）。**不升级真实环境项**：U-01/U-07（离线栈未覆盖静默刷新/取消的真实长耗时链路）、P2-02/P2-03/P2-04/P2-08（下单 `account_id`/超时等真实链路未验）、F-23/F-24（切竞态/busy 禁用无本轮真实 E2E）；**U-15 仍待 product 复核**（P-08 540px 留白未复现，保持 IU）。统计：**VD 77→87、IU 35→25**、PARTIAL 13 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 不变，合计仍 129。U-09 缺陷记录关闭（缺陷单随本轮修复关闭，见 §9.1/§10）。

### 0.4 冻结变更记录（历史靠 git，不设平行账本）

| 变更 | 内容 |
|---|---|
| 版本冻结 | `v2 FROZEN 2026-11-14`：删除旧版本名与旧版候选表述；此后只做 delta |
| 新增子项 | R-11 拆 12 条（`R-11.1`～`R-11.12`）、R-17 拆 6 条（`R-17.1`～`R-17.6`） |
| 冻结需求 | R-20（品种筛选门槛分组，前端不显示 `NO_GATE`）、R-21（散户组评分排名与默认选择）、R-22（默认策略普通用户副本，删后不重建）、R-23（多周期多规则 `context→trigger`；**配置形态已由 2026-11-15 B8 delta 替代为 PLAN+IR/CODE，实质语义保留**）、R-24（新建策略双入口：常用表单 / 自定义 CodeMirror6+`PARAM_SCHEMA`；本轮新增） |
| 需求替代 | R-11.11（内置只读策略入口）由 R-22 承接，标 `SUPERSEDED` |
| 口径替代 | 原「六档 `HIGH/MEDIUM/TIER_100K/TIER_500K/LOW/UNKNOWN` + 默认 HIGH/MEDIUM」口径由 R-20/R-21 的门槛三组 + 散户组评分排名替代；不再保留旧六档需求表述 |
| 整项降级 | R-17 → `PARTIAL`（3 子项 MISSING）；R-11 保持 `PARTIAL`（5 MISSING / 4 PARTIAL / 2 IU / 1 SUPERSEDED）；**不因旧 DONE 改判**（历史口径；2026-11-15 回写后当前计数见下行） |
| 证据不成立降级 | F-22/F-23/F-24/F-25/F-53 → `IMPLEMENTED_UNVERIFIED`（`strategies.spec.ts` 实际只有 4 个 B-016 用例，见 coverage §9.1） |
| 决策收敛 | Q14/Q16/Q18/Q19 已由用户冻结口径关闭，改为「已冻结」行；仅保留 Q10～Q13/Q15 作为回测/结算子项待决；**Q17 已于 2026-12-01 冻结（多信号周期 + 单执行周期，见 §11.1）** |
| delta 追加（2026-11-14，不改冻结号） | 新增 §13 覆盖闭环检查：313 动作×需求归属×测试证据交叉统计、27 行需求无 ACT（另 1 行口径冲突）、120 条动作仅页面级、38 IU 证据分级、12 MISSING/14 PARTIAL 复核仍成立；新增待办 `D-01`～`D-08`（同步 `backlog.md §7A`）。**不改 §0.3 总览与 §9.2 缺口统计** |
| **B1/B2/B3/B3.5 回写（2026-11-15，不改冻结号）** | 依据提交 `8231f88`（门禁/mypy）、`cc7f3c8`（B1-B3）、`c5d4fc5`（B3.5）与证据 `b1`/`b2`/`b2-retest`/`b3c-http`：**R-11.1/11.2/11.4/11.6、R-17.1/17.2、P2-01 → `VERIFIED_DONE`**；R-11.3/R-11.5/R-17.3 仍 `MISSING`（回测无日期范围、无摘要压缩、无结算总视图）；R-17.4/17.5/17.6 仍 `IMPLEMENTED_UNVERIFIED`（真实记录详情/权益曲线部分证据已补，文件导入与日期预设切换未验）；S-11/U-15/F-80-C/E 仍 `PARTIAL`/`IU`（账号删除确认、分时副图、tick 闪烁锁已关闭对应子缺口，其余未验）；R-20～R-24 无功能不变。更新 §0.3/§2/§3/§4/§5/§6/§7/§8/§9/§10；**§13 为 11-14 快照，冲突以本轮 §0.4 与 §6/§7 为准** |
| **B6 回写（2026-11-15，不改冻结号）** | 依据提交 `cbe27c5`（B6 实现）与证据 `backend/data/acceptance/20261115/b6`（首轮 T3，3.5/4，结算总视图 FAIL）+ `b6-retest`（失败项复验 PASS，3/3）：**R-11.3（日期范围）、R-11.5（摘要压缩，Q12=A）、R-17.3（结算本人总视图）→ `VERIFIED_DONE`**。要点：① 回测 job 接受可选 `start_date/end_date`（自然日含起止），按日过滤 bars，列表/详情展示后端**实际区间**（创建=创建时刻、完成后=权益首尾），逆序 422、格式非法 422；用户策略同步 `RollBook.within` 裁剪，区间前换月不在首根批量执行且 roll 统计只含区间内（短区间 0 / 含换月 1 / 无区间 6）；**区间内无数据/不足 2 根不是创建 422，而是任务 202 入队后 worker 异步 FAILED**（错误文案带品种/区间/根数）；`/scan` 传日期仍 422（B6.5 再做）。② 摘要条 = 总收益/回撤/夏普/胜率/交易数一行 + 换月次要信息 tooltip，原 6 指标卡保留，760 宽无横向滚动。③ 普通用户 `aggregate=true` = 本人全部账号（含停用），`account_name` 展示，`account_id=NULL` 历史行不返回；仅 admin 全量 `aggregate=true` 返回 NULL 行并显示“已删除账号”；`aggregate` 与 `account_id` 同传 422。**R-11.7/11.8/11.9 仍 `PARTIAL`**；R-11.12 仍 `PARTIAL`；R-17.4/17.5/17.6 仍 `IMPLEMENTED_UNVERIFIED`。更新 §0.3/§2/§3/§4/§5/§6/§7/§9/§10 与 §13.5/§13.9 的过期注；**§13.1～§13.8 数值仍为 11-14 快照** |
| **B6.5 回写（2026-11-15，不改冻结号）** | 依据提交 `a69e281`（扫描表单化 + 日期范围）与证据 `backend/data/acceptance/20261115/b65`（真实 API + 真实 Chromium，备注见 `run_notes.txt`）：**R-11.7（扫描品种分组多选）、R-11.8（扫描参数/网格表单化）→ `VERIFIED_DONE`；R-02（回测/扫描品种选择）→ `VERIFIED_DONE`**。要点：① 扫描品种改为复用 `instrumentTree` 的 `n-tree-select checkable`，真实浏览器全选 86 / 清空 0 / 单选 rb 后已选 1；无品种 textarea。② 基础参数为数字表单（加载当前任务 `config.params` 12/34/18），网格为结构化行（默认 1 行，增/删 1↔2，最多 2 参数），值列表不接受 JSON；组合校验 `fast<slow`、`atr>=2`，非法不发请求。③ 扫描弹窗新增可选起止日期，payload 带 `start_date/end_date`；真实 API 覆盖 full/early/recent/startonly/y2016/y2020 均 200 且区间收益/交易数不同，逆序 422「起始日期不能晚于结束日期」，无数据 422「无 day 历史数据」，单根 422。④ 执行周期假控件移除（扫描不受其影响）。⑤ **R-11.9 仍 `PARTIAL`**：本批明确单信号周期（真实浏览器 `signal_interval_multiple=0`、选项无 checkbox），多周期扫描留 B8/R-23。⑥ **R-03 保持 `PARTIAL`**：扫描参数/网格与回测参数/结算文件已表单化，但策略新建的品种仍逗号输入、schema/参数/代码仍 JSON（另由 R-24 承接）。⑦ 回归说明：b65 验收时旧 `backtest.spec.ts` 仍操作已删除的 JSON textarea 而超时，已随 `a69e281` 改为新结构化表单断言（E2E 1 passed）；`regression_backtest_spec_fail.md` 为修复前快照，不作为现存缺口。更新 §0.3/§2/§3/§4/§5/§6/§8/§9/§12；R-17 本轮无变化 |
| **B7.1/B7.2 回写（2026-11-15，不改冻结号）** | 依据提交 `6411535`（B7.1 流动性门槛分组）、`02f9bf9`（B7.2 默认策略与双入口）与证据 `backend/data/acceptance/20261115/{b71-real,b72,b71}`：**R-20/R-21/R-22/R-24 与 R-11.10 → `VERIFIED_DONE`；R-23 仍 `MISSING`**。要点：① **R-20/R-21**：新增硬编码交易所适当性映射 `GATE_500K`/`GATE_100K`/`NO_GATE`/`UNKNOWN`（带来源元数据）；API 输出 `liquidity_group`/`liquidity_group_label`/`retail_score`/`retail_rank`/`retail_grade`/`default_selected` 与 `liquidity_meta.default_symbols`，`NO_GATE` 只序列化为 `RETAIL`。真实 86 品种（b71-real，真实 API + 真实 Chromium）：`GATE_500K 9` / `GATE_100K 18` / `RETAIL 59`；散户组内 `HIGH 20` / `MEDIUM 20` / `LOW 14` / `UNKNOWN 5`（无评分 `NO_SCORE` 不参与排名、不默认）；默认勾选 **40**（仅散户高+中，门槛组不默认）；回测新建/扫描品种树均三组 + 计数，DOM 无 `NO_GATE`/`GATE_*`/`TIER_*`/`HIGH/MEDIUM/LOW` 内部值。**真实数据 `liquidity_meta` 无 `stale` 字段，stale 分支只有旧 fixture 证据、未用真实数据验证；散户 `UNKNOWN` 仅有 tooltip 原因、无可见徽标——两项记录为非阻塞口径差（§7.1.2）**。② **R-22**：内置模板注册表 `default_strategies.py`；用户创建/bootstrap/E2E seed 时生成 `owner=本人`、`type=USER`、`source_template_key=DEFAULT_TREND_ATR` 的普通副本，可编辑/删除/回测/运行；`web_users.default_strategy_seeded_at` 标记已 seed，**删除后不重建**；迁移 `b7d2e3f4a5b6` **已在主库执行（`alembic current` = head，备份保留）**。③ **R-24**：`GET /api/strategies/templates`（不返回 code）；常用策略只表单、服务端注入模板 code/schema；自定义策略 `CodeMirror 6`（真实 `.cm-editor`）+ `PARAM_SCHEMA` 结构化参数行；表单显示中文 label、不显示 key；新建路径无 JSON textarea；非法 schema 422 `PARAM_SCHEMA_LABEL_REQUIRED`。④ **删除规则**：仅 `PENDING`/`RUNNING` 回测阻塞（409 `STRATEGY_IN_BACKTEST`），历史 `SUCCEEDED/COMPLETED` 不阻塞；实例仍阻塞（409 `STRATEGY_HAS_INSTANCES`）；历史回测保留策略名称快照（b72 真实 API + 真实 Chromium 4/4）。⑤ 回测新建策略下拉不再有「内置趋势策略（TREND_ATR）」，默认选中用户默认副本；无用户策略时提示并禁用提交。⑥ R-23 本批未实现（无规则列表/持仓归属）。更新 §0.3/§0.4/§2/§3/§4/§4.3/§5/§6/§7/§7.1/§8/§9/§10/§11.3/§12 与 `backlog.md §4/§4.1/§7A`、`docs/features/strategies.md`、`docs/features/accounts.md`、`requirements/README.md`。**未改冻结版本号；未 commit。** |
| **B8/R-23 拆分 delta（2026-11-15，不改冻结号）** | 依据 `docs/features/strategy-ir-and-runtime.md`（设计页）与用户 2026-11-15 指令「以 STRATEGY_PLAN + Strategy IR v1 / CODE 重写 R-23，替代 context→trigger 二段式」：**R-23 拆为 R-23.1～R-23.8（父项与 8 子项均 `MISSING`）**；`SRC-1114-MTF` 原 context→trigger 口径标 `SUPERSEDED`，新增 `SRC-1115-STRATIR` 记录新指令；§7.1.4 重写为 PLAN+IR/CODE 需求，旧表述保留为 SUPERSEDED 历史。统计：叶子 121→128、MISSING 1→8，VD/PARTIAL/IU/SUPERSEDED/BLOCKED 不变。**本 delta 只做需求拆分与口径冻结，未实现、未升级任何子项；B8-A～E 计划见 `backlog.md §1.2`。** 更新 §0.3/§0.4/§3/§4/§6/§7/§8/§9/§10/§11/§12 与原 b8 规格（已收口，永久口径见 `docs/features/strategies.md`）、`docs/backlog.md`、`docs/features/{strategies,backtest,market}.md` 顶部引用。**未改代码/DB/容器；未 commit。** |
| **B8 批次回写（2026-11-18，不改冻结号）** | 依据提交 `3a38a4f`（B8-A/B/D）、`f3d446b`/`1254c62`/`62d5279`/`06f3055`/`06c7c50`（B8-C1～C5）、`d8f5f8c`（B8-E）、`6c8eb37`（补 `code_entrypoints` 迁移）与证据 `20261116/{tick-load,tick-long}`、`20261117/{day-open,night-b8-ir,night-remaining,c5-ag-retest}`、`20261118/{c5-ag-final,c5-open-final,c5-day-final}`：**R-23.1～R-23.8 全部 `MISSING`→`PARTIAL`，父项 R-23 `PARTIAL`**（详见 §7.1.4 逐项证据/缺口）。判定要点：B8-A validate/create 真实 200 但负路径/expand 仅单测；B8-B IR 回测真实 SUCCEEDED（`lookahead_check=PASS`、`execution_check=PASS`、timeline 352/555）但样例是 `15m→1m`/`3m+15m+60m→1m` 单品种，非 `15m→3m`/`1h→15m` 多品种；B8-C IR/CODE SIM 1m→1m 执行链、并发 ownership 阻断、SIM 重启对账（含差异注入）真实 PASS，LIVE 仍 `EXECUTION_CAPABILITY_UNAVAILABLE`；B8-D 前端代码/单测完成但无状态面板/规则编辑器的真实浏览器验收；B8-E 代码已删旧运行时且生产切换无旧 worker，但 **LEGACY 运行时拒绝/首实例运行缺真实证据**。D-B8-01（tick 压测）已 PASS（三档 + 86×30min，dropped 0/p95≤1003ms/RSS≤243MB），D-B8-02 停运窗口已执行。统计：MISSING 8→0、PARTIAL 10→18（R 组 7→15）。更新 §0.3/§0.4/§3/§4.4/§6/§7/§7.1.4/§8/§9/§10/§11.3 与 `docs/backlog.md §1.2`、`docs/features/{strategies,market,market-symbol,strategy-ir-and-runtime}.md`、`docs/agents/product.md`。**未改代码；未 commit。** |
| **auth_required delta（2026-11-18，新增 R-25，不改冻结号）** | 依据 `fa9d25f`（账号级可选认证码）：新增 **R-25 账号认证开关**，默认 `true`（SimNow/看穿式认证），`false`（NSight 等）时 AppID/AuthCode 可空、空值不加密不回显、CTP 仍 `ReqAuthenticate` 发空值；编辑省略=不修改，`true→false` 可清空，`false→true` 缺值 422。状态 **`PARTIAL`**：后端字段/migration `f9a0b1c2d3e4`/服务与路由/单测/真实 API 创建 NSight 1458 完成；**前端账号表单无 `auth_required` 控件**，页面不能创建/切换该开关。原 F-115「AuthCode 新建必填」口径由 R-25 替代（UserID 长度子项仍 VD）。叶子 128→129、PARTIAL 18→19。更新 §0.3/§0.4/§3/§8.1/§8.3/§9/§11.3 与 `docs/features/accounts.md`、`docs/agents/product.md`。**未改代码；未 commit。** |
| **B8-F 证据收口 delta（2026-11-18，不改冻结号）** | 依据 `20261118/b8f`（F-01 API 负路径/expand、F-02 真实回测、F-03 LEGACY 拒绝+首 IR+真实浏览器、F-04 LIVE 422）与 `20261118/{c5-open-final,c5-day-final,intraday-accounts}`：**R-23.1/R-23.7/R-23.8 → `VERIFIED_DONE`**（证据见 §7.1.4）；R-23.2/23.3/23.4/23.5/23.6 保持 `PARTIAL`（LIVE 未启用、断线/缺口/手工释放/换月/隔离/越权负路径/前端文案缺陷）；**R-25 → `IMPLEMENTED_UNVERIFIED`**（前端开关仅工作区 + Vitest，未提交且无真实 E2E）。父项 R-23 仍 `PARTIAL`。统计 VD 71→74、PARTIAL 19→15、IU 35→36。更新 §0.3/§0.4/§3/§4.4/§5.4/§6/§7/§7.1.4/§8.1/§8.4/§9/§10/§11.3 与 `backlog.md §1.2`、`docs/features/{strategies,strategy-ir-and-runtime,backtest,market,market-symbol,system-data-strategy,accounts}.md`、`docs/agents/product.md`。**未改代码；未 commit。** |
| **行情批量/K线性能回写（2026-11-18，不改冻结号）** | 依据已提交 `75e73a1`（后端 `md.quotes.batch` 单频道）、`4a530e5`（前端单 SSE + 250ms 合并 + K 线 1500/750/3000 窗口 + 骨架替代全页 spin）、`4b3583f`（文档），以及 `20261118/{market-back-lag,market-click-block,close-1500,intraday-accounts}`：**不新增需求叶子、不改 §0.3 统计**；`md.quotes.batch`/K 线窗口/`closed`/MANUAL_VIEW 归 F-80 子项（§8.4）。性能证据：真实收盘态可测，修复版盘中注入（≈300 msg/s）点击 746→283ms、返回再点 330→106ms、hover 98→28ms、tick 处理 123→263/s；**真实盘中高频 tick 未取得记 BLOCKED**，返回瞬间仍有 62–88ms 长任务（P2-15 OPEN）。更新 §8.4/§10/§12 与 `market.md`/`market-symbol.md`/`system-data-strategy.md`/`backlog.md §2`。**未改代码；未 commit。** |
| **R-25/R-23.6 收口 + R-23.2/R-23.5 证据补强 delta（2026-11-18，不改冻结号）** | 依据已提交 `e1108e2`（R-25 前端认证开关）与本轮真实浏览器 E2E（`frontend/tests/e2e/accounts.spec.ts` R-25 用例 2 passed）及 `frontend/tests/{strategy_ir,strategy_detail}.spec.ts`（Vitest 25）、`frontend/tests/e2e/strategy_ir_detail.spec.ts`（真实浏览器 `开多（按风险）`/无 `undefined`）、`backend/tests/application/{test_strategy_ir_runtime,test_strategy_live_runtime}.py`（新增 3 个 bar 缺口注入 + 5 个真实 bwrap 用例）：**R-25 → `VERIFIED_DONE`、R-23.6 → `VERIFIED_DONE`（P-31 关闭）**；**R-23.2/R-23.5 保持 `PARTIAL`（仅补证据：前者不是真实网络断线，后者未做订单总线 T3）**；**R-23.3 → `BLOCKED`（LIVE 未启用需用户书面决定，SIM 段已 PASS）**。父项 R-23 仍 `PARTIAL`。统计 VD 74→76、PARTIAL 15→13、IU 36→35、BLOCKED 1→2。（**后经口径纠正：R-23.3 整项改回 `PARTIAL`，见 §0.3/§0.4 纠正条**）更新 §0.3/§0.4/§3/§4.4/§5.4/§7.1.4/§8.1/§9/§10/§12 与 `requirements/README.md`、`docs/features/{accounts,strategies,strategy-ir-and-runtime,backtest,market}.md`、`docs/backlog.md §1.2/§4`、`docs/agents/product.md`。**本轮只改文档；代码/测试未提交（见 §12）。** |
| **R-23.3 状态口径纠正（2026-11-18，不改冻结号）** | 依据 §7.1.4 现有证据与用户口径：**R-23.3 由 `BLOCKED` 纠正为 `PARTIAL`**。SIM 段 `next_open` 成交、单根执行窗口、无 TTL、UNKNOWN 撤单/取消已 PASS，tick 压测三档 + 86×30min PASS；仅 LIVE 子段因用户未启用 `live_execution_capability`、无真实实盘环境而不可执行（`b8f/f04` 422 `EXECUTION_CAPABILITY_UNAVAILABLE`），在证据中注明 **LIVE BLOCKED**。统计 PARTIAL 13→14、BLOCKED 2→1（仅余 W-MA-F）。更新 §0.3/§0.4/§3/§5.4/§7.1.4/§8.1/§9/§10/§12 与 `requirements/README.md`、`docs/features/{strategies,backtest,strategy-ir-and-runtime,market}.md`、`docs/backlog.md §1.2/§4`、`docs/agents/product.md`。**本轮只改文档；未 commit。** |
| **夜盘性能 + R-23.5 T3 总线 delta（2026-11-18，不改冻结号）** | ① 依据 `backend/data/acceptance/20261118/night-live/`（`EVIDENCE.md`、`probe.json`、`probe-run.log`、`sse-quotes-batch-summary.md`；真实夜盘 21:36–21:41）：**P2-16 → PASS/关闭**——/market 仅 1 条 `md.quotes.batch` SSE（created=1/closed=0/active=1）、86 品种卡片/spark/路径齐全、16s 26 帧=**1.62 帧/s**（每帧 count=86，54 个夜盘活跃品种）、hover p95/max **1ms**、首次点击 **174ms**、返回再点 **72ms**、返回长任务 **70ms**、K 线 `windowBars=1500`/末根 10s 内 2 个不同值/切 5m 1819ms/详情返回 119ms；`P2-15` 返回瞬间长任务仍 OPEN（70ms，与基线 62–88ms 同量级）。② 依据 `backend/tests/processes/test_strategy_live_core.py::TestRealBwrapZeroTradeOrderBus` **4 passed**（2026-11-18 21:46 实跑，exit=0；真实 bwrap、不 mock `SandboxProcess`；走生产 `strategy_core.StrategySupervisor._consume_live_bars`，**总线替身**断言 `publish_order_command` 零调用、落库 intent 为空）：私有属性读取（启动失败 + replay 静态门禁）、负数手数绕过（父进程 `LOTS_INVALID`）、直接 OPEN 抢归属（`POSITION_HELD_BLOCKED`）、直接 CLOSE 平他人（`NO_POSITION`）均**零 trade.order/零 intent**（合法规则 A 的既有一单除外）；**R-23.5 → `VERIFIED_DONE`**；测试文件工作区未提交。③ **R-23.4 保持 `PARTIAL`**：2026-11-18 夜盘 318 有窗口但无持仓、无第二 active 账号，未造仓/未真实下单，不能作为手工平到 0/换月/账号隔离的 T3 证据。统计 **VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129**；父项 R-23 仍 `PARTIAL`。更新 §0.3/§0.4/§3/§5.4/§7.1.4/§8.1/§8.4/§9/§10/§12 与 `requirements/README.md`、`docs/features/{strategies,backtest,strategy-ir-and-runtime,market,market-symbol}.md`、`docs/backlog.md §1.2/§2/§4`、`docs/agents/product.md`。**本轮只改文档；未 commit。** |
| **结算自动导入/E2E 隔离 delta（2026-11-19，不改冻结号）** | ① 依据用户 2026-11-19 事实与 `settlements.md`/`inventory.md §8.10`：SimNow 7x24 前置 `ReqQrySettlementInfo` 在 2026-11-11～2026-11-19 连续 9 天返回 `ErrorID=0` 但 `Content` 为空，**每日自动导入结算单当前不可行**；保留手动文件导入与 15:05 自动持仓快照（快照非正式结算单），恢复需正式柜台或外部结算单，记 `backlog.md B-018 BLOCKED`（不判代码失败）。② 历史行 `settlements.id=396`（2026-11-11）`settlement_positions=NULL`（`source_missing`）**保留不删除、不回填**；该日 CTP 探针无历史。③ E2E 隔离登记（2026-11-19 当日已落地，见下行 delta）：`run_e2e.sh` 已改为 `autotrade_test` 库 + `autotrade_e2e` 前缀 + 独立 `api_dashboard_e2e`/`frontend_e2e`/`api_e2e`（无宿主端口、不启动交易网关），`backlog.md G-05 DONE`。**需求状态与统计全部不变**：R-17 整项仍 `PARTIAL`（17.1/17.2/17.3 VD、17.4/17.5/17.6 IU），S-10 场景 DONE 不变，自动导入为探索项不纳入判据。更新 §0.4/§4.2/§7 与 `docs/features/{settlements,inventory}.md`（原 `wave-12-scene.md` 已收口删除）、`docs/backlog.md`。**只改文档；未 commit。** |
| **E2E 隔离落地 delta（2026-11-19，不改冻结号）** | 依据本轮实现与验证（与 `backlog.md G-05` 同步）：`scripts/test/run_e2e.sh` 改为 `profile=e2e` 隔离栈——`api_e2e` 对 `autotrade_test` 执行 alembic/seed/cleanup；`api_dashboard_e2e` 用 `DATABASE_URL=…/autotrade_test` + `REDIS_KEY_PREFIX=autotrade_e2e`；`frontend_e2e` 用 `API_TARGET=http://api_dashboard_e2e:8000`；Playwright 容器默认 `E2E_BASE_URL=http://frontend_e2e:8673`。**E2E 服务不映射宿主端口，不启动 `trade_gateway`/`md_gateway`，生产服务与默认前缀不参与**；脚本强制精确库名 `autotrade_test`（拒绝 `_test/e2e` 子串）、精确前缀 `autotrade_e2e`，并对 `E2E_BASE_URL`/`E2E_ALLOW_DB` 做隔离校验，写前二次断言库名；退出只 `stop` 本轮 `api_e2e`/`api_dashboard_e2e`/`frontend_e2e` 并清理 E2E-W3 数据与自动生成临时账号。**验证**：`app.spec.ts + market_responsive.spec.ts` **14 passed**，测试库/临时数据已清理，生产容器未动。**需求状态与统计全部不变**（VD 77/PARTIAL 13/IU 35/MISSING 0/SUPERSEDED 3/BLOCKED 1，合计 129）；E2E 不覆盖真实 `trade_gateway`/CTP 链路，独立 `trade_gateway` 测试实例未建。更新 §0.4/§12 与 `docs/backlog.md §6`、`docs/features/inventory.md`（原 `wave-12-scene.md` 已收口删除）。**只改文档；未 commit。** |
| **R-23.4 T3 + 长稳 soak + E2E 双 lane 实跑 delta（2026-11-20，不改冻结号）** | ① **R-23.4 两个子场景 T3 PASS，整项仍 `PARTIAL`**：手工平到 0（`20261120/r234-limited`，331/STANDARD + 真实 ag 行情：实例 1 手 LONG FILLED @9858 → 手工平 FILLED @9855 → `OWNERSHIP_RELEASED external=true reason=FLAT` → 柜台 0 仓/0 活动委托；`ce550b6` 代码基线）与外部持仓不接管（`20261120/r234-external`：手工开 ag2702 LONG 1 手、ownership 0 行；IR 实例连续 3 根 bar `INTENT_REJECTED RECOVERY_OPEN_BLOCKED`、实例订单 0/ownership 0、柜台仍 1 手未加仓；结束手工平至 0）。**换月 T1 探针暴露 CLOSE 合约/价格/回填一致性问题**，修复补丁仅存于 `git stash@{0}`（未提交、未验收）；**账号隔离仍 BLOCKED**（需第二 active/真实双账号带仓，当前不可得）。因此 R-23.4 不升 VD。② **R-23.2 真实网络断线**：隔离栈不可注入真实断线，真实网络断线场景 **BLOCKED**；现有 3 个 bar 缺口注入仅 T1，不升 VD。③ **两个长稳 soak PASS（真实 lane，`20261120/*`）**：keepalive（6.0m/28 采样：DOM −0.02%、listeners 0%、行情 ES 恒 1、KLine 身份稳定/canvas 新建 Δ0、86/86 卡片复用、静置 5min DOM +0.07%/heap +3.69%、隐藏冻结+恢复 4ms 补报价、FPS 60.6–61.9、仅 warmup 1 次 74ms 长任务）与 worker（20 往返 + 5min 静置 + hidden/visible：nodeGrowth −0.07%、listenerGrowth 0、heap +7.5%、ES=1、KLine 身份稳定/canvas Δ0、worker 响应比 1、隐藏期间 0 请求/恢复 5ms、长任务仅 1×70ms、failures=[]）。④ **E2E 双 lane 与显示修复**：`run_e2e.sh` 默认排除 `@real-feed`/`@ctp`、`run_e2e_real.sh` 只跑真实标签；真实行情 lane `market_quotes` **5 passed**；`227ab1d` 修复 sparkline 1970/CTP 覆盖 TQ/tooltip 重复/卡片对齐并落地双 lane，`9266aee` 修复分时 tick 按分钟聚合与列表跨日（Vitest 209 passed）；`ce550b6` 修复手工平仓释放 ownership。⑤ F-80-C 协议路径 PASS（subscribe/unsubscribe `error_id=0`）、LIVE 无行情 UI 按用户决定跳过；B-018 自动导入仍 BLOCKED（外部条件）。**统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129**；R-23.4/R-23.2 保持 PARTIAL，不新增叶子。更新 §0.3/§0.4/§7.1.4/§8.4/§9/§10/§12 与 `backlog.md §1.2/§2/§6`、`docs/features/{strategy-ir-and-runtime,market,market-symbol,inventory}.md`、`docs/agents/{product,test}.md`。**本轮只改文档；换月修复当时仍在 stash 未提交（该补丁已于 2026-11-21 重放并提交 `8a1c39a`），未 commit 任何代码。** |
| **成本模型离线 + 换月 H 完成 delta（2026-11-21，不改冻结号）** | ① **交易成本模型离线批次完成**（口径 `docs/features/system-trading.md`「交易成本模型（CostProfile）」）：A1 领域内核、B1/B2 费率落库与 API、A2 经典+IR 回测接入、C1/C2 前端成本页与回测披露、D 实盘同源；seed **86 全品种**（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似）、`effective_from=2020-01-01`；门禁 **R1 2678 passed / MIG 72 / 成本配置页 E2E 10 / 回测成本 E2E 4 / `vue-tsc` 通过**。**仍缺真实结算单校准与合约级精确费率**。**成本 E（真实结算单校准 + T3，W-RC-C17）未做**——离线批次完成不等于 T3，不得据此宣称成本模型已验收。② **换月 F/G/G3/H 完成**：H 在 `/rolls` 页面之外，**保护单/策略/持仓/回测详情联动标记已完成**；**换月真实 T3（W-RC-R20～R28）仍待交易时段**。③ **R-23.4 保持 `PARTIAL`**：成本离线完成与换月 H 属代码/离线证据，不替代换月真实 T3 与账号隔离（BLOCKED）。**不新增/冻结需求号，不升 R-23.4；§0.3 统计不变（VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129）。** 等待实盘/真实事件的项（换月 T3、成本校准、W-MA-F）集中 `backlog.md §1.4`。更新 §7.1.4/§8.1/§9.2/§10/§12 与 `backlog.md §1.2/§1.3/§1.4`、`docs/agents/product.md`。**只改文档；未 commit。** |
| **CTP 行情/bar/选源/保护单回退 delta（2026-11-22，F-80 扩展，不改冻结号）** | 依据永久口径（`system-trading.md`「CTP bar / 策略选源 / 保护单回退」、`inventory.md §8.8`）与 **CTP-A～E 代码完成**：md_gateway 每账号 CTP tick→1m/派生周期、`md.bar.ctp.*`、MD 健康键（不写 canonical/Parquet）；tq_stream `md.bar.tq.*` + canonical 仲裁（宽限 CTP 优先、TQ 回退、迟到不回改）+ Parquet `source`（只补缺不覆盖）；LIVE 策略按绑定账号选源并持久化 `strategy_order_intents.bar_source`，无 bar 暂停该品种 OPEN，SIM 仍只消费 TQ；保护单 MD/TD 独立健康 + TQ≤5s **reduce-only** 回退 + `protective_orders.trigger_quote_source/ts`；前端来源/回退/缺口徽标。**落盘口径**：SimNow 仿真 bar `canonical_eligible=false` 不落正式历史（7x24 仅调试），生产历史 **真实 CTP > TQ > TDX**，同 bar 单源不拼接。**门禁**：R1 **2814 passed** / MIG **77** / CTP-E E2E **6 passed** / `vue-tsc`；**R0 未跑**。**未做**：真实 CTP T3、断线恢复、标准仿真交易时段联调（AC-CTP-17）。**不新增/升级需求叶子，F-80-B 仍 IU、F-80-C/E 仍 PARTIAL；§0.3 统计不变（VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129）**；真实环境项登记 `backlog.md §1`（B-019）/`§1.4`（T3-CTP）。**不做交易资格表**：无资格品种行情 CTP 优先/TQ 回退，下单由券商/CTP 拒绝。更新 §0.3/§1/§8.4/§9.2/§12 与 `backlog.md §1/§1.4`、`docs/agents/product.md`。**只改文档；未 commit。** |
| **旧回测任务清理 + equity 回退移除 delta（2026-11-22，不改冻结号）** | 依据用户 2026-11-22 事实：① **C09 旧回测任务数据已删除**（`backtest_runs`/trades/Parquet/Redis），**不保留 410/归档**，故 `/api/backtest/runs/{id}/equity` 去掉「从 `report.equity_curve` 回退旧任务」分支，**只读 Parquet**；定向测试 **43 passed**。② **不新增/升级需求叶子**：旧任务退役属已冻结 R-23.7（旧运行时/数据退役）下的清理，不改变 §0.3 统计（VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129）；**成本 RC-E/C17 真实结算单校准与 T3 仍 OPEN，C09 完成 ≠ T3**。③ **B/C 类 E2E**：`trade_gateway_e2e`/`md_gateway_e2e`/`strategy_core_e2e` 三网关隔离栈评估为高成本、**暂不建**，继续靠 T1/回放 + 真实 lane；**不得把离线/隔离 E2E 记为真实 CTP 验收**。更新 §0.4/§12 与 `backlog.md §1.4（T3-COST）/§6（G-05）`、`docs/agents/{product,test}.md`。**只改文档；未 commit。** |
| **UI 类 IU 二次离线补证 delta（2026-11-22，不改冻结号）** | 依据 `backend/data/acceptance/20261122/ui-iu2/` 与新增真实浏览器 + 真实后端 E2E（隔离 lane，**5 passed**；仅交易类（下单/平仓）与 start 请求被截获防真实成交，其余真实后端业务接口）：**P2-02（下单 `account_id` 必填/多账号边界）、F-23（策略切换竞态）、F-24（busy 禁用）→ `VERIFIED_DONE`**。**U-15 保持 IU**：代码复核 540px 留白无复现路径、540 从未被断言，≤760 侧栏固定属 F-46/F-51 DEFERRED，不属 U-15；**P-08 建议 `SUPERSEDED`**，540 截图缺口仍在。统计 VD 87→90、IU 25→22，其余不变，合计 129。更新 §0.3/§0.4/§8/§9/§10/§12 与 `backlog.md §1.4/§2`、`docs/agents/product.md`。**只改文档；未 commit。** |
| **UI 类 IU 离线补证 delta（2026-11-22，不改冻结号）** | 依据 `backend/data/acceptance/20261122/ui-iu/`（`README.md`、`run.log`、12 张截图）与新增 `frontend/tests/e2e/ui_acceptance_offline.spec.ts`（隔离 lane 真实浏览器 + 真实后端、无业务接口 mock；**5 passed**）：**R-17.4（记录详情）/R-17.5（权益日期切换）/R-17.6（真实 CSV 文件导入）、F-22（详情刷新重拉）、F-25（版本代码只读预览）、F-53（删除确认→DELETE→列表移除）、U-12/U-13/U-14（状态/类型中文展示）→ `VERIFIED_DONE`**。**U-09 数值精度**首轮 `test.fail` 取证（API 仍 `1.00000000`/`1.0000`、页面直接插值），修复 `lib/protective.ts`（`fmtPrice`/`fmtQuantity`）与 `ProtectiveOrdersView.vue` 后**定向 E2E 1 passed → `VERIFIED_DONE`**，缺陷记录关闭。**真实环境项不升**：U-01/U-07、P2-02/P2-03/P2-04/P2-08、F-23/F-24 保持 IU；**U-15 保持 IU 待 product 复核**（P-08 540px 留白未复现）。统计 VD 77→87、IU 35→25、合计 129 不变。更新 §0.3/§0.4/§7/§8/§9/§10/§12 与 `docs/backlog.md §3/§4.1/§7A`、`docs/agents/product.md`。**只改文档；未 commit。** |
| **U-15 布局 + 剩余 F 类 IU 离线补证 delta（2026-11-22，不改冻结号）** | 依据 `20261122/u15-layout/`（540/760 × 有数据 K 线/分时/空态，6 张截图）与 `20261122/f-iu/`（pytest 157/38/34 passed、Vitest 127/12 passed、真实浏览器 F-70 五档对齐/F-97 来源标注），新增 `frontend/tests/e2e/symbol_layout_breakpoints.spec.ts`、`ui_regression_offline.spec.ts` 并重命名 E2E 代号文件：**U-15 → `VERIFIED_DONE`**（540/760 无横滚、图表有高度、无未解释底空；P-08 540px 留白无复现路径 → `SUPERSEDED`）；**F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-97/F-102/F-107/F-109/F-113 共 12 条 → `VERIFIED_DONE`**；**F-77 → `SUPERSEDED`**（被 R-17.5 取代且 R-17.5 已 VD）。统计 VD 90→103、IU 22→8、SUPERSEDED 3→4、PARTIAL 13 / MISSING 0 / BLOCKED 1 不变，合计 129。**剩余 IU 8 条**：U-01/U-07、P2-03/P2-04/P2-08、W-MA-A/B/C/D、F-80-B（真实环境项），以及 W-MA-E（E2E-MOCK，非真实环境项，唯一例外）。更新 §0.3/§0.4/§8.2/§8.3/§9.1/§9.2/§11.2/§12 与 `docs/backlog.md §1.4/§2/§7A`、`docs/agents/product.md`。**只改文档；未 commit。** |
| **W-MA-E 真实后端补证 delta（2026-11-22，不改冻结号）** | 依据 `backend/data/acceptance/20261122/wma-e/`（`01-targeted-real-backend.log`、`02-affected-regression.log`、`03-isolated-full-gate.log`、`summary.md`）：`accounts_retained.spec.ts`/`accounts_switch_retained.spec.ts` 删除账号域 `page.route` mock，改为隔离栈 `autotrade_test` 真实后端 + 独立 WMAE owner + 真实 DB 夹具（ACTIVE/RETAINED/IDLE/TARGET、四类本地敞口、RUNNING 实例、第二 owner），**定向 5 passed**、受影响回归 29 passed、全量隔离 **191 passed / 3 skipped / 0 failed**；`runtime_state`/`retained_reasons`/容量 preflight 均由后端按 DB 派生，不依赖 `trade_gateway`。**W-MA-E → `VERIFIED_DONE`**（真实后端 E2E，达 §0.2 `T2-REAL`）。**不升级真实环境项**：W-MA-A/B/C/D 仍需真实双账号 CTP md/柜台持仓（`positions_available=false` 降级已在用例显式断言、未伪造），W-MA-F 带仓 retained 仍 `BLOCKED`。统计 **VD 103→104、IU 8→7**，PARTIAL 13 / MISSING 0 / SUPERSEDED 4 / BLOCKED 1 / 合计 129 不变。剩余 IU 7 条全部为真实环境项：U-01/U-07、P2-03/P2-04/P2-08、W-MA-A/B/C/D、F-80-B。更新 §0.3/§0.4/§8.4/§9.2/§12 与 `backlog.md §1.4`、`test-coverage.md §5`、`docs/agents/product.md`。**只改文档；未 commit。** |
| **LIVE 能力门禁启用 + Outbox 设计页归档 delta（2026-11-24，不改冻结号）** | ① 用户 2026-11-24 明确：不是禁止实盘，而是没有实盘账号可测；授权启用 LIVE 能力门禁。已将 `settings.live_execution_capability` 默认值改为 `PASS`（不再依赖部署时记得加 env），并重载 api_dashboard/strategy_core（当前 env 未设置该键，走代码默认值），`live_capability_passed()==True`，LIVE 启动不再因能力门禁 422；显式空/FAIL 仍可阻断；owner `live_enabled`、账号显式 `LIVE`、CTP 行情/对账/交易会话门禁保持不变。**无真实实盘账号，真实 LIVE `next_open`/双账号带仓仍未验，R-23.3 保持 `PARTIAL`，LIVE 子段记 BLOCKED(EXTERNAL)；不升级任何需求。** ② Outbox 设计页 `docs/agents/order-outbox-design.md` 按文档生命周期归档：永久口径已沉淀到 `system-trading.md`「交易指令可靠投递（DB Outbox）」，设计页删除（git 历史保留）；backlog §1.6 引用同步。**统计不变（VD 104 / PARTIAL 13 / IU 7 / MISSING 0 / SUPERSEDED 4 / BLOCKED 1 / 合计 129）。** 更新 `backlog.md §1.2/§1.6`、`docs/features/system-trading.md`、`docs/agents/product.md`。**只改代码/测试/文档；未 commit。** |
| **结算第一/二/三批扩展 delta（2026-11-25，不改冻结号）** | 依据 2026-11-25 代码与运行态（未提交）：第一批快照 15:05→15:30、列表 `start_date/end_date` + `page/limit` + `total` + 稳定排序、同账号同日有正式单时隐藏 `ctp:<id>` 快照（数据保留）、前端默认当前激活账号 + 账号下拉 + 日期范围 + 20/50/100 分页 + 筛选回第 1 页；第二批 `settlement_documents` 原文独立表（`raw_text` 不出前端/日志/audit/CSV）、七板块三态 sections、详情 API、单文件 CSV 导出（17 列/BOM/固定板块顺序/注入防护）、旧行/快照/JSON 降级；第三批 `settlement_fetch_jobs` + `settlement_fetcher` + G/D 双通道 + 窗口 `18:30–23:00`/`08:00–08:50` + owner lease/节流/错峰 + 登录幂等入队 + 观测 API/CLI/healthz。CITIC 真实结算单已导入（`sections_status=parsed`，导出 200/BOM/17 列）。**这些属 R-17 之外的扩展能力，不改变 R-17.1～R-17.6 既有 `VERIFIED_DONE` 口径，不新增/升级任何需求叶子，§0.3 统计不变（VD 104 / PARTIAL 13 / IU 7 / MISSING 0 / SUPERSEDED 4 / BLOCKED 1 / 合计 129）**；**真实 CTP 端到端 T3 未做**（真实交易时段 G/D 通道、窗口边界、断线/空内容、账号切换竞态），B-018 记 `PARTIAL`（证据待补），**不虚假升 DONE**；SimNow 7x24 空内容仍存在但 CITIC 有内容；B-007（Excel/券商专有格式）仍 `BLOCKED(样例)`、B-003 仍 `EXEMPT`。设计页 `settlement-v2-design.md`/`settlement-fetch-design.md` 保留待真实 T3 收口。更新 `docs/features/settlements.md`、`docs/backlog.md`、`docs/agents/product.md`。**只改文档；未 commit。** |
| **计数口径修正 delta（2026-11-26，不改冻结号/不改需求状态）** | §0.3 总表与 §9.2 明细长期不一致：总表 R 组 `PARTIAL 6`、合计 `PARTIAL 9`，但 §9.2 明细已列 `R-01/03/08/09/11.9/11.12/R-12`（7）+ `S-11`（1）+ `F-80-C/E`（2）= 10。以逐行状态为真相源核对：R 组实际 PARTIAL 7（R-23.1～R-23.8 已全部 `VERIFIED_DONE`，见 §7.1.4 子项表）；故修正 §0.3 R 组 VD 40→39、PARTIAL 6→7，合计 VD 116→115、PARTIAL 9→10；§9.2 PARTIAL 与需求级缺口合计 9→10；同步 §8.1 过期的「7 VD / 1 PARTIAL」为「8 VD / 0 PARTIAL」、`requirements/README.md` 统计（VD 115 / PARTIAL 10）。**仅修正计数口径，未新增/删除叶子、未改变任何需求的实际状态；合计 129、SUPERSEDED 4、BLOCKED 0、IU 0、MISSING 0 不变。本条 115/10 口径已被同日「F-80-E 补测 + 计数二次修正」覆盖，最终为 116/9。** |
| **F-80-E 补测 + 计数二次修正（2026-11-26，不改冻结号/不改其他需求状态）** | 新增 `frontend/tests/e2e/market-flicker.spec.ts`：REST `unavailable` 后注入不带 `quality` 与显式 `quality=unavailable` 的 SSE tick，两次均保持价格 `--`、徽标「行情不可用」、`applied≥1`，**2 passed**；不连真实 CTP、不依赖交易时段。**F-80-E → `VERIFIED_DONE`（PASS(SIM)）**；F-80-C 仍按用户决定 SKIPPED/PARTIAL。§0.3 F-80 3/2→4/1，合计 VD 115→116、PARTIAL 10→9；§9.2 缺口 10→9；`requirements/README.md` 统计同步；`test-coverage.md` `SYMBOL-STATE-03` 由 GAP 改 `E2E-MOCK`。**只改测试/文档；未 commit。** |
| **S-11 用户删除确认文案 delta（2026-11-26，不改冻结号）** | `UsersView.vue` 删除用户确认由“其策略/实例/回测会一并删除”改为完整影响说明：策略/实例/回测、交易账号及保护单一并删除；历史订单/成交/结算保留但失去账号归属；不可恢复。仍为单次原生 `window.confirm`，无后端/DB 逻辑改动（级联由既有 FK 保证）。补 `users_view.spec.ts` 2 例（文案关键词、取消不发 DELETE、确认发 DELETE）与 `users.spec.ts` 真实页面 dialog 文案断言。**S-11 → `VERIFIED_DONE`（PASS(SIM)）**；统计 VD 116→117、PARTIAL 9→8（R 组 7 + F-80-C 1）。场景 20「带交易账号用户的真实级联删除」仍未单独实测，作为非阻塞证据缺口保留。**只改前端测试/文档；未 commit。** |
| **Phase 0 盘点 + R-26 登记/口径 delta（2026-12-01，不改冻结号）** | ① **新增 R-26 交易工作台**（叶子 129→130，`MISSING`）：Tab = 持仓/挂单/委托/成交/保护单，默认持仓，每 Tab 分页，成交支持时间范围筛选；行右侧图标打开详情（持仓行点击跳品种）；挂单可撤单/改价，委托只读，成交有详情，保护单为独立 Tab 且为保护单管理唯一入口；旧 `/protective-orders` 路由与侧栏入口**直接删除（不重定向）**；下单面板随开仓创建止损/止盈保留；**K 线定位改为工作台内 K 线抽屉**（成交行 K 线图标打开，定位对应周期/成交；关闭回抽屉前的 Tab/分页/筛选并高亮原行；不走浏览器返回；同 bar 多笔成交聚合为一个标记，点开列表高亮目标成交）。② **R-12 口径收口**：OCO 成组改价统一走表单 `PATCH /api/protective-orders/oco/{group}`（代码已实现 `update_oco_group`，前端已有“更新 OCO 组”表单）；**K 线拖线只改被拖的那条腿，不新增 K 线成组拖线**——原 P-05「拖线只改单腿」不再是缺陷。R-12 暂不虚升 VD（仍缺一次页面级真实浏览器 E2E 覆盖“OCO 成组表单改价 + 单腿拖线”），建议状态：补齐该 E2E 后升 VD；当前保持 `PARTIAL`。③ **R-09 口径**：最小沙箱 dry-run 纳入核心范围（bwrap 样例 bar、无交易、无网络、超时）；当前未实现，保持 `PARTIAL`。④ **R-11.9 口径**：扫描支持多信号周期 + 单执行周期，候选按线性顺序评估、**不并行持仓**；运行时仍保持同账号同品种单一 ownership。⑤ **F-80-C 转 `EXEMPT`**（用户决定跳过 LIVE 无行情 UI，不补 UI 验收、不冒充真实 T3；CTP subscribe/unsubscribe 真实协议路径 `20261119/f80c-1635` 证据保留在备注）。统计：**VD 117 / PARTIAL 7 / MISSING 1 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130**。更新 §0.2/§0.3/§1/§2/§6/§8.1/§8.4/§9.1/§9.2/§11.1/§11.2/§12。**只改文档；未改代码/测试；未 commit。** |
| **R-26 路由就地升级 + R-09 dry-run 升级 delta（2026-12-01，不改冻结号）** | ① **R-26 路由裁决**：采用**方案 A**——`/dashboard` **就地升级**为交易工作台，**不新增 `/trading`、不做重定向**；原 HomeView 页面路径 `/dashboard` 保留为工作台。Tab/分页/筛选/工作台内 K 线抽屉/保护单唯一入口等口径不变；旧 `/protective-orders` 仍硬删除（不重定向）。② **R-09 沙箱 dry-run 升级为尽量完整方向**：保存/启动策略时运行检查——代码加载、语法/import、真实 bwrap 启动、样例 bar 多品种/多周期短模拟、fake broker（无真实交易）、无网络、检查异常/intent 合法性/基本 ownership/风控/超时；**dry-run 失败 fail-closed、不允许启动 LIVE**；验收口径 **PASS(SIM)**，**不要求真实 CTP/实盘 T3**。R-09 仍 `PARTIAL`（当前未实现），不得用语法/import 检查冒充完整 dry-run。③ 其余已定口径维持：委托只读、成交默认今日、保护单 Tab 允许新建、K 线抽屉内保护线只读、R-12 不做 K 线成组拖线、F-80-C `EXEMPT`。统计不变：**VD 117 / PARTIAL 7 / MISSING 1 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130**。更新 §2/§8.1/§9.1/§11.1/§11.2 与 `backlog.md §1.8/§4.1`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。** |
| **R-26 批次 1 完成 delta（2026-12-02，不改冻结号）** | 依据前端 `npx vue-tsc -b` 通过、全量 Vitest **99 files/1012 tests passed**、定向 E2E `trading_desk*.spec.ts` **9 passed**、后端 `r0f` **3901 passed（302s）**，且 reviewer 第二轮严重项（跨日默认区间）已修复、测试覆盖修复：**R-26 交易工作台 `MISSING` → `VERIFIED_DONE`（PASS(SIM)）**。交付：`/dashboard` 就地升级五 Tab（持仓/挂单/委托/成交/保护单，默认持仓）、分页/筛选、K 线抽屉默认 60m（尾项已改为 `day` 并与详情共享）、同 bar 聚合、行详情、保护单唯一入口、挂单/保护单行详情、时区 UTC ISO、跨日重置；旧 `/trading`、`/protective-orders` 已 404，HomeView/ProtectiveOrdersView/OpenOrdersCard 删除、旧测试迁移。统计：**VD 117→118、MISSING 1→0**，PARTIAL 7 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130 不变；§9.2 缺口合计 8→7。**残余边界（已由同批次尾项关闭，见下行）**：F-116/F-117 于批次 1 尾项完成并 CLOSED。`R-12/R-09/R-11.9` 等其余状态不变。更新 §0.3/§2/§8.1/§9.2 与 `backlog.md §1.8`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。** |
| **R-26 批次 1 尾项完成 delta（2026-12-02，不改冻结号）** | 依据后端保护单定向 **50 passed**、`r0f` **3912 passed（332s）**、前端 `vue-tsc -b` **0 error**、全量 Vitest **100 files/1032 tests passed**、定向 E2E **25 passed**（drawer 4 + protective/workflow 21，分两次运行），reviewer 通过（无严重，周期 fallback/可用集合一般项已修）：**R-26 保持 `VERIFIED_DONE`（PASS(SIM)）**；**F-116 → CLOSED**（`kind` 下推 SQL 服务端过滤，列表/total/统计同一集合）、**F-117 → CLOSED**（`oco_group` 按组读取完整腿，跨页组可改价；非恰好 2 条 ARMED、止损/止盈非各一、含策略或旧 trailing、存在不可编辑腿时 fail-closed，不提交半组）。周期改为默认 `day`，详情页与抽屉共享 `ats.market.interval.v1`（含 4h，无存储/异常/非法值降级 day，打开/切成交不重置，不写 URL/history）。**UI 审：有条件通过，0 P0/P1；5 条 P2 仅记录不阻塞**（**已被同日「R-26 UI 真实截图复审 delta」覆盖：初次 4 条 P1 已修、复验 0 P0/P1；下列为当时离线记录**）（loading 时 total/统计先显 0、业务状态色复用涨跌色、OCO 阻断 toast 3s 消失、列表空态高度不统一、成交 Tab 切走再回第 1 页与“保留分页”不一致；见 `backlog.md §1.8` R26-UI-01～05）。统计不变：**VD 118 / PARTIAL 7 / MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130**。更新 §0.3/§0.4/§2/§8.1/§9.2/§12 与 `backlog.md §1.8/§7`、`docs/features/{dashboard,protective-orders}.md`、`requirements/README.md`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。** |
| **R-26 UI 真实截图复审 delta（2026-12-02，不改冻结号）** | 依据 `scripts/test/ui_audit.sh` 产出的 `backend/data/acceptance/20261202/r26-batch1-ui/`（gitignored，7 张 PNG + `README.md`；Chromium 1440×900 / 760×900 两视口，fixture 改约 120 根日线）与 ui 角色逐张复核：**初次审出 4 条 P1**——① 保护单统计“已平仓/失败/0”复用涨跌色（改为中性/警示色）；② OCO 当前值被裁切（改为独立行 + 对象信息）；③ 5 根日线 fixture 下 K 线主副图误读（fixture 改约 120 根日线）；④ 760 宽抽屉不显示成交列表（打开时自动展开目标 bar 成交列表并高亮）。**frontend 修复后复验 0 P0/P1，真实 Chromium 截图复审通过**；残余 5 条 P2 仅记录（OCO 输入无千分位、主操作按钮青绿色与基线文字不一致待以 theme 为准、风险度绿色标记语义、买卖点密度、日线 bar 标题含 `00:00:00`）。**R-26 保持 `VERIFIED_DONE`（PASS(SIM)），统计不变：VD 118 / PARTIAL 7 / MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130。** 更新 §8.1/§9.2 与 `backlog.md §1.8`、`docs/features/{dashboard,protective-orders}.md`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。** |
| **批次 2 · 策略编辑器 delta（2026-12-03，不改冻结号）** | 依据后端 `r0f` **3994 passed**、前端 `vue-tsc -b` **0 error**、全量 Vitest **102 files/1056 tests**、定向 E2E **7 passed**（`strategy_editor` + `strategy_editor_dry_run`）、真实部署栈 API→`strategy_validation` dry-run **200 PASS**（API 无 bwrap 权限、validation 有 bwrap）、reviewer 通过（2 严重已修；原残余 1 一般：`VALIDATION_REDIS_URL` 必填 vs 设计回退——**2026-12-03 已统一**：设计页/执行计划口径均为必填 fail-closed、不回退 `REDIS_URL`，与实现一致，见 `backlog.md §1.9 B2-DOC-P2 CLOSED`），以及 `backend/data/acceptance/20261202/batch2-strategy-editor/`（7 张真实截图，复审 0 P0/P1；UI P2 已于 2026-12-03 收口：02/03/04/05 FIXED、01 按主题口径 ACCEPTED）：**R-01/R-03/R-09 由 `PARTIAL` 升 `VERIFIED_DONE`（PASS(SIM)，不要求真实 T3）**。交付 CodeMirror 源码/历史预览、参数四类结构化、运行检查面板、保存/启动门禁；分层 dry-run（真实 bwrap、fake broker、零副作用、fail-closed）；旧 `/validate`、旧 textarea/`schemaText` 删除；`strategy_validation` 独立、无 DB/CTP、不读 `.env`、只挂 backend、validation ACL 不能访问 trade key、API 不加 cap；`VALIDATION_REDIS_URL` 必填 fail-closed（不回退 `REDIS_URL`）。统计：**VD 118→121、PARTIAL 7→4**，MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130 不变；§9.2 缺口 7→4。**2026-12-03 最终收口（只改文档）**：UI P2 02/03/04/05 FIXED、01 按主题口径 ACCEPTED，技术残余记为 ACCEPTED/DEFERRED 不阻塞；`ui_acceptance_offline.spec.ts` 拆为 `settlements_equity_range.spec.ts`/`settlements_records_import.spec.ts`/`protective_order_precision.spec.ts`/`strategies_ui_management.spec.ts` + `ui_acceptance_helpers.ts`（旧文件删除，4 spec **5 passed**、策略 dry-run **6 passed**、命名门禁 **6 passed**）；统计不变 VD 121 / PARTIAL 4。更新 §0.3/§0.4/§8.1/§9.1/§9.2/§12 与 `backlog.md §1.9`、`docs/features/strategies.md`、`docs/agents/product.md`、`docs/agents/ui.md`。**只改文档；未改代码/测试；未 commit。** |
| **批次 3 · 回测多周期 delta（2026-12-04，不改冻结号）** | 依据 `r0f` **4080 passed**、`vue-tsc -b` **0 error**、全量 Vitest **103 files/1076 tests**、定向 E2E `backtest_multitimeframe_scan` **3 passed** + 旧回测相关 **16 passed**（`backtest` 2 + `backtest_scan_permission`/`backtest_settlement`/`backtest_cost`/`backtest_strategy_switch` 14）、A0 对拍门 PASS（`202612/batch3/a0/`）、A1/A2/A2b/A3/A4 各自 PASS 且 **A0 六域零漂移 + 单一实现门禁**、UI 真实截图复审通过（`20261203/batch3-backtest/`）、reviewer 通过（2 严重已修）：**R-11.9、R-11.12 由 `PARTIAL` 升 `VERIFIED_DONE`（PASS(SIM)）**。R-11.9：扫描多信号周期（1–4）× 参数网格 × 单执行周期，`execution_interval` 真实参与成交；`signal<execution` 422 fail-closed；候选线性、不并行持仓、同输入可复现；单候选失败 `failures/partial`，0 成功 422；旧 `interval`/`grid_scan`/前端 `lib/backtest_scan.ts`/假执行周期控件删除。R-11.12：三路报告统一周期 meta + 换月三态；内置由 `interval_minutes` 推导，用户/IR 真实值；旧报告缺字段前端「不适用（历史任务未记录）」，不用 `-`/`0` 冒充。**残余一般项**：实现 `SCAN_SIGNAL_INTERVAL_INVALID` 未在设计页 §5.3 列出，待 architect 回写契约（不阻塞 VD）。统计：**VD 121→123、PARTIAL 4→2**（余 R-08/R-12），MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130；缺口 4→2。更新 §0.3/§0.4/§3/§4.1/§5.2/§5.4/§6/§8.1/§9.1/§9.2/§12 与 `docs/features/backtest.md`、`docs/backlog.md`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。** |
| **S10 · IR 参数扫描 delta（2026-12-10，不改冻结版本号）** | 依据真实浏览器 + 真实后端 IR E2E `frontend/tests/e2e/backtest_ir_scan.spec.ts` **1 passed**（真实 IR 策略 `e2e-ir-detail` → 真实 IR 回测任务 → 页面扫描 → 真实 `/api/backtest/scan` 200；`15m → 3m`、`lookback=5`、308 笔、`partial=false`）、后端定向 **115 passed**、前端单测 **48 passed**、`r0f` **4372 passed**、前端 **110 files / 1149 tests**、质量四项全通过；seed `backend/scripts/seed/seed_e2e_strategy_ir.py` 新增 int 参数 `lookback`；证据 `backend/data/acceptance/20261210/s10/e2e-real/`（`e2e-run.log` + 3 张截图）。**叶子 `R-11.9.1`（扫描支持 IR 参数网格）→ `VERIFIED_DONE`**：IR 最新 `runnable` 版本可扫 `type=int` 网格，PLAN 冻结、不复权、候选 = 网格组合，worker 内直接执行 `IrBacktestEngine`，LEGACY 仍 422。**不改冻结版本号，不重写历史矩阵；统计口径由本 delta 记录**（既有叶子 `R-11.9.1` 记 VD，不回改 §0.3 冻结总表）。更新 `docs/features/ir-scan.md`（状态 `VERIFIED_DONE（2026-12-10）`）、`docs/agents/product.md`、`docs/backlog.md §1.11`。本 delta 随 S10 代码/测试一并提交。 |

> **2026-11-25 双账号持仓/重启补证（不改冻结号）**：1690 IF2612 1 手 @3862.2 + 331 m2701 1 手 @3097；切换后 1690 RETAINED（POSITION,PROTECTIVE），账号持仓隔离；trade_gateway 重启后 331 对账通过、1690 持仓/保护单保留（首次 query_position 超时 fail-closed，切回 active 恢复）；清场完成。**W-MA-A/B/C/D → `VERIFIED_DONE`**；当时统计 **VD 111 / PARTIAL 13 / IU 0 / SUPERSEDED 4 / BLOCKED 1（W-MA-F）**；W-MA-14 页面补证并关闭 W-MA-F 后为 **VD 112 / BLOCKED 0**。证据 `20261125/t3-wma-dual/`。

> **2026-11-25 T3-UI-IU 收盘补证（不改冻结号）**：依据 `backend/data/acceptance/20261125/t3-ui-iu/`（前端定向 6 files / **40 passed**、后端定向 **81 passed / 109 deselected**、`vue-tsc` exit 0）——**U-01/U-07、P2-03/P2-04/P2-08 共 5 条 `IMPLEMENTED_UNVERIFIED` → `VERIFIED_DONE`**。用户 2026-11-25 明确 `PASS(SIM)` 算功能验收通过、不等真实场景；收盘后 P2-04 拒单原因/P2-08 Balance 缺失边界无真实 CTP 可复现，以同生产代码路径的代码级定向测试补证，并在证据 README 标注不冒充真实 T3。统计：**T3-UI-IU 补证后 VD 104→109、IU 7→2；再按 T3-CTP PASS(SIM) 关闭 F-80-B 后 VD 110、IU 1**；PARTIAL 13 / MISSING 0 / SUPERSEDED 4 / BLOCKED 1 / 合计 129 不变。当时剩余 IU 仅 `W-MA-A/B/C/D`；该条已由 2026-11-25 双账号持仓/重启证据关闭。更新 §0.3/§8.2/§8.4/§9.2 与 `backlog.md §1.4/§1.5`、`docs/agents/product.md`。

---

## 1. L1 需求源（原话 → 冻结口径 → 版本）

| 源 ID | 用户原话 / 需求摘要 | 冻结口径 | 来源与版本 | 处理 |
|---|---|---|---|---|
| `SRC-R11` | 「任务列表→详情；交易明细**拆交易列表 + K 线/副图买卖点**；买红卖绿平灰文字白；平多/平空区分」 | 列表与详情分离；明细拆两页；颜色/平多平空按约定 | `backlog.md §4` R-11（CONFIRMED）；`inventory.md §六`；W12-C1 `7210f1d` | 拆为 R-11.1～R-11.12；**2026-11-15：R-11.1/2/4/6 已 VD，其余见 §6** |
| `SRC-R17` | 「右侧改交易账号按日权益曲线 + 12 项指标卡（悬浮说明/公式）；指标后端算；默认第一笔成交、可选日期范围；手动文件导入必做」 | 12 指标 + 日期范围 + 文件导入；「每日自动生成并导入」可做则做 | `backlog.md §4` R-17（CONFIRMED）；`inventory.md §六`；W12-C1 | 拆为 R-17.1～R-17.6；**2026-11-15：R-17.1/17.2 已 VD，其余见 §7** |
| `SRC-U15` | 布局/留白/副图统一 | U-15 全局布局规范 | `docs/agents/ui.md`「全局布局规范」；`2a15cb7` | 口径不变；成交量副图仍缺口（P-08） |
| `SRC-S11` | 删除用户/账号需二次确认 + 影响说明 | 破坏性操作确认 + 级联说明 | `inventory.md §六` S-11 | 状态见 §8.4（P-06/P-07） |
| `SRC-R10` | 策略单品种/总持仓保证金占比并纳入风控 | 默认 30%/90%，版本可覆盖；手工单不适用、平仓/保护单豁免、缺失数据 fail-closed | `system-trading.md`「R-10 策略级保证金风控（永久口径）」；C2 `e0cf3d1`（原 `wave-12-scene.md §8.2` 已随文档收口删除，git 历史保留） | 口径不变，状态见 §8.1 |
| `SRC-F80` | LIVE 只认 active 账号 CTP 行情，缺失 fail-closed | `md:last` TQ-only；CTP 账号+合约键；`quote_unavailable` | `inventory.md §8.8/§8.9`；`4dfdb60` | 口径不变；**E（tick 闪烁锁）已由 B1 关闭；C（LIVE 真实 CTP 无行情展示）按用户决定跳过（P-09 SKIPPED，不再补 UI 验收）；CTP subscribe/unsubscribe 已实测 `error_id=0`（`20261119/f80c-1635`）**。**2026-11-22 扩展（CTP-A～E，永久口径见 `system-trading.md`「CTP bar / 策略选源 / 保护单回退」、`inventory.md §8.8`）**：允许 CTP 发布带 source/account 的源频道 `md.bar.ctp.*`（canonical `md.bar.*` 仍只由 tq_stream 发布）；LIVE 策略 CTP bar 优先、TQ final 回退并标 `bar_source`；保护单 TQ≤5s **reduce-only** 回退为窄例外；普通开仓/系统平仓仍只认 CTP。**SimNow 仿真 bar `canonical_eligible=false` 不落正式历史（7x24 仅调试）；生产历史 真实 CTP>TQ>TDX；不做交易资格表，无资格品种行情 CTP 优先/TQ 回退，下单由券商/CTP 拒绝**（真实 T3 未做，状态见 §0.3/§8.4）。 |
| `SRC-WMA` | 切换账号不停旧实例，旧敞口继续保护 | active + retained；取消 OPEN PENDING、保留 CLOSE | `system-trading.md`「多账号在线执行（W-MA）」；`bcfb99f` | 口径不变；W-MA-F 真实环境项见 `backlog.md §1.4`（T3-WMAF，BLOCKED 段不判代码失败） |
| `SRC-1114-LIQ` | 「流动性门槛分 10 万 / 50 万 / 散户可做；散户组内 Top20 高、21-40 中、其余低；默认选散户组高+中；UNKNOWN 不默认；前端不显示 NO_GATE」 | **门槛三组 + 散户组内评分排名**；10/50 组不参与排名；默认 = 散户组高+中；数据缺失 `UNKNOWN` 不默认；不猜 final list | 本轮用户冻结原话（2026-11-14） | 冻结为 R-20/R-21 |
| `SRC-1114-STRAT` | 「新建策略分常用策略/自定义策略；常用只表单；自定义 CodeMirror6 + PARAM_SCHEMA；表单显示 label 不显示 key；禁止 JSON；默认策略创建用户时 seed 普通副本，可编辑/删除/回测/运行，删后不重建」 | **双入口 + 默认副本 seed 口径** | 本轮用户冻结原话（2026-11-14） | 冻结为 R-22/R-24 |
| `SRC-1114-MTF` | 「一个策略多规则 context→trigger，可同时 15m→3m、1h→15m；每周期独立指标/ATR；只用闭合 bar；同品种持仓归属开仓规则，平仓到 0 才释放；默认不反手/不叠加/不接管外部持仓」 | 原多周期多规则 + 持仓归属 + 默认保守开关；**配置形态（context→trigger 二段式）已由 `SRC-1115-STRATIR` 替代** | 用户原话（2026-11-14） | 实质验收语义仍由 R-23.1～R-23.8 承接；二段式配置形态标 `SUPERSEDED` |
| `SRC-1115-STRATIR` | 「重写 B8 设计，以 STRATEGY_PLAN + Strategy IR v1 / CODE 替代旧 context→trigger 二段式；取消 TTL 与兼容层；自定义代码必填 PLAN；实盘 next_open 以 tick 压测为能力门禁」 | **STRATEGY_PLAN + IR/CODE + 单根执行窗口 + 无兼容层** | 用户指令（2026-11-15） | 冻结为 R-23.1～R-23.8；设计页 `docs/features/strategy-ir-and-runtime.md` |
| `SRC-0914` | 回测报告周期/换月显示 `-`；结算总盈亏缺失；默认策略改普通用户副本 | 以 R-11.12/R-17.1/R-22 子项为验收粒度，不做场景 DONE 覆盖 | 本轮对话原话（无独立文档） | 由 SRC-1114-* 细化；旧「六档 + HIGH/MEDIUM」口径已作废 |
| `SRC-1201-WB` | 「新建交易工作台：持仓/挂单/委托/成交/保护单 Tab，默认持仓，每 Tab 分页，成交按时间范围筛选；行右侧图标看详情，持仓行跳品种；挂单可撤单/改价，委托只读；保护单独立 Tab 且为唯一管理入口，旧 `/protective-orders` 直接删除、侧栏入口删除；K 线定位改为工作台内抽屉，关闭回到原 Tab/分页/筛选并高亮原行，同 bar 成交聚合标记」 | 工作台信息架构 + 工作台内 K 线抽屉；保护单唯一入口；旧入口硬删除（不重定向） | 用户 2026-12-01 确认（Phase 0 盘点） | 冻结为 R-26；实现批次与验收见 `backlog.md §1.8` |

---

## 2. L2 页面/旅程

| 页面 | 路由 | 入口 | 用户目标 | 旅程（页面 → 分支） | ACT 范围 |
|---|---|---|---|---|---|
| 回测工作台 | `/backtest` | 侧栏「回测」 | 建任务、看任务列表、进入报告 | 进入 → 列表 → 点行 → `/backtest/:runId` 详情 → 交易明细 Tab / K 线 Tab → 导出/扫描/取消 | `BT-ACT-01`～`51` |
| 回测任务详情 | `/backtest/:runId` | 列表行点击/深链 | 深链、返回、单任务专注 | 进入 → 详情头（返回/导出/扫描）→ 报告指标/权益/交易明细/K 线 | `BT-ACT-10`～`16` |
| 结算工作台 | `/settlements` | 侧栏「结算」（仅 admin） | 看记录、看权益/指标、导入结算单 | 进入 → 「权益」Tab（日期范围 + 指标 + 曲线）/「结算记录」Tab（列表 + 详情/对账）→ 导入弹窗 | `SETTLE-ACT-01`～`16` |
| 策略库 | `/strategies` | 侧栏「策略库」 | 管理用户策略与实例（含默认副本） | 进入 → 列表 → 详情；新建时选「常用策略 / 自定义策略」 | `STRAT-ACT-01`～`16` |
| 回测新建/扫描弹窗 | `/backtest` 内 `n-modal` | 「新建回测」/「参数扫描」 | 选品种/周期/参数 | 弹窗 → 表单（品种三组 + 周期规则）→ 提交 | `BT-ACT-03`、`BT-ACT-25`～`50` |
| 交易工作台（R-26） | `/dashboard`（**方案 A：就地升级**——原 HomeView 页面路径保留为工作台；**不新增 `/trading`、不做重定向**） | 侧栏沿用总览/交易工作台入口 | 在一页内看持仓/挂单/委托/成交/保护单并完成管理 | 进入 → 默认「持仓」Tab → 分页/筛选（成交默认今日）→ 行右侧图标看详情 / 持仓行跳品种 / 挂单撤单改价 / 委托只读 / 保护单 Tab 可新建 / 成交行 K 线图标开抽屉定位（抽屉内保护线只读）→ 关闭抽屉回原 Tab/分页/筛选并高亮原行 | R-26（见 `backlog.md §1.8`） |

**旅程级结论**（2026-11-15 B6.5 回写）：回测「列表→详情」已分离为 `/backtest` 与 `/backtest/:runId`（R-11.1/2 已验，B2 真实浏览器 + 真实后端）；新建弹窗已有可选回测区间，列表/详情展示后端实际区间（R-11.3 已验，B6）；**扫描弹窗已改分组多选品种、参数数字表单、结构化网格行与可选日期范围，且不再有 JSON textarea（R-11.7/11.8 已验，B6.5 真实浏览器 + 真实 API）**；详情有 Q12=A 压缩摘要条（R-11.5 已验）；结算「权益 / 结算记录」两 Tab（R-17.2 已验）且「结算记录」支持「当前账号 / 全部账号」本人总视图（R-17.3 已验，B6/b6-retest）。**上述为 2026-11-15 历史快照；批次 3（2026-12-04）已补齐扫描多信号周期 + 单执行周期（R-11.9）与报告周期/换月三态（R-11.12），R-17.4/17.5/17.6 也已 VD。**

**旅程级结论（2026-11-15 B7 回写）**：回测新建/扫描的品种选择器已改为**三组（50 万门槛 / 10 万门槛 / 散户可做）+ 组计数**，散户组显示高/中/低评级，默认勾选 = 散户组高+中（真实 86 品种默认 40，门槛组不默认），前端不显示 `NO_GATE` 等内部 key（R-20/R-21/R-11.10 已验，b71-real 真实 API + 真实 Chromium）；策略库新建已改为**常用策略（只表单）/ 自定义策略（CodeMirror 6 + `PARAM_SCHEMA`）**双入口、无 JSON 输入，用户创建时自动出现可编辑/可删除的默认策略副本，删除后不重建（R-22/R-24 已验，b72 真实 API + 真实 Chromium）；回测新建策略下拉不再出现只读内置项，默认指向用户默认副本。**R-23 多周期多规则仍未实现。**

**旅程级结论（2026-12-02 R-26 尾项回写，覆盖 2026-12-01 delta）**：**交易工作台已落地**——`/dashboard` 就地升级为单页 5 Tab（持仓/挂单/委托/成交/保护单，默认持仓）+ 每 Tab 分页 + 成交时间筛选（默认今日）+ 工作台内 K 线抽屉（默认周期 **`day`**、与详情页共享 `ats.market.interval.v1`、同 bar 聚合、保护线只读）；保护单 Tab 为唯一管理入口，旧 `/trading`、`/protective-orders` 已 404、侧栏独立入口与 HomeView/ProtectiveOrdersView/OpenOrdersCard 已删除、旧测试已迁移。**状态 `VERIFIED_DONE`（PASS(SIM)）**，证据 `vue-tsc -b` 0 error + Vitest 100 files/1032 tests + 定向 E2E 25 passed（drawer 4 + protective/workflow 21）+ 后端保护单定向 50 passed + `r0f` 3912 passed；**F-116/F-117 已 CLOSED**（`kind` 服务端全量、OCO 按组读取跨页可改价、半组 fail-closed），不阻断 PASS(SIM)（见 `backlog.md §1.8`）。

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
| R-11.11 内置策略只读入口 | 无 ACT（策略库列表仅 DB 行） | `SUPERSEDED`：用户入口由 R-22 的普通用户策略副本承接；**B7.2 起回测弹窗已移除固定「内置趋势策略（TREND_ATR）」，默认指向用户副本** |
| R-11.12 报告字段映射 | 详情 meta/指标/权益 note | **已实现（批次 3 / A4+A5）**：详情显示执行周期/信号周期/换月三态（`backtest-meta-execution/signals/rolls`）；内置由 `interval_minutes` 推导，用户/IR 真实值，历史缺字段显示「不适用（历史任务未记录）」 |
| R-17.1 总盈亏金额 | 指标区（无独立动作） | **已实现**：后端 `metrics.total_pnl`；权益 Tab 指标卡「总盈亏 +2,948.51」 |
| R-17.2 结算两 Tab | 无独立 ACT（`SETTLE-ACT-04/09`） | **已实现**：`n-tabs`「权益 / 结算记录」；B2 两 Tab 均可达、记录详情可选中 |
| R-17.3 记录总视图 | `SETTLE-ACT-01/04` | **已实现**：「当前账号 / 全部账号」切换；本人总视图 `aggregate=true`（不带 `account_id`）= 本人现存账号（含停用）+ `account_name`；无激活账号也可用；admin 全量才出现 `account_id=null` 的“已删除账号”行；B6/b6-retest 真实 API + 真实页面 |
| R-17.4 记录明细 | `SETTLE-ACT-04/09` | 「结算记录」Tab 详情：标签/4 指标/资金/持仓差异；B2 真实记录详情已验（对账通过） |
| R-17.5 权益+指标+日期 | `SETTLE-ACT-05/06/07/08` | 有；B2 真实 `equity-curve` 200 + 13 指标已验；日期预设/自定义切换未验 |
| R-17.6 文件导入 | `SETTLE-ACT-11`～`16` | 有；仅 E2E-MOCK；B2 未验真实文件导入 |
| R-20 门槛分组 | `BT-ACT-27` | **已实现（B7.1）**：`GET /api/market/instruments` 返回 `liquidity_group` 三组（`GATE_500K`/`GATE_100K`/`RETAIL`），`NO_GATE` 只序列化为 `RETAIL`；前端树三组 + 计数、无内部 key；真实 86：9/18/59（b71-real） |
| R-21 散户组评分与默认 | `BT-ACT-03`、`BT-ACT-27` | **已实现（B7.1）**：仅散户组按 20 日日均成交额排名 Top20 高 / 21-40 中 / 其余低；默认 = 散户高+中（真实 40）；`UNKNOWN` 不默认；门槛组不参与排名 |
| R-22 默认策略副本 | `STRAT-ACT-01`、`STRAT-ACT-16` | **已实现（B7.2）**：用户创建/bootstrap 时 seed `type=USER` 普通副本（`source_template_key=DEFAULT_TREND_ATR`），可编辑/删除/回测/运行；删除后不重建；列表有「默认」tag |
| R-23.1 PLAN/IR 契约与编译 | `STRAT-ACT-12`（详情/编辑入口）、`STRAT-ACT-01`（Wizard）；validate/expand 为后端契约 | **`VERIFIED_DONE`（B8-A + B8-F-01）**：PLAN/IR schema、validate、compile/`compiled_hash`、`kind/plan/ir` 已实现；真实 API 负路径 8 项 422（错误码/`path` 正确，`20261118/b8f/f01`）+ expand 200 且回灌 `compiled_hash` 一致；定向 pytest 121 passed |
| R-23.2 多周期多品种运行时 | `BT-ACT-28/29/30`（信号/执行周期）、`STRAT-ACT-12` | **`VERIFIED_DONE`（PASS(SIM)）**：IR 回测真实 `15m→3m`、`60m→15m`、rb+IF 双品种（lookahead/execution PASS，`20261118/b8f/f02`）、per-symbol/rule 状态/闭合 bar 已实现；**新增 3 个 IR 注入用例（断线/缺口按 `(symbol,rule)` 隔离、恢复不补历史不重复决策、无未来函数/迟到丢弃）**；但注入的是 bar 缺口而非真实网络断线，仍不升 VD |
| R-23.3 执行语义（trigger≠execution/next_open/无 TTL/异常取消） | `BT-ACT-28/29/30/44`；实盘执行无页面动作（后端） | **`VERIFIED_DONE`（PASS(SIM)）**：真实 IR/CODE SIM 1m→1m `next_open` 成交、单根执行窗口、无 TTL、恢复取消/UNKNOWN 撤单；tick 压测三档 + 86×30min PASS（`20261116`）；LIVE 能力门禁已于 2026-11-24 设为 `PASS` 并重载；**用户 2026-11-25 裁定 LIVE 子段以 PASS(SIM) 计，不再等真实实盘账号** |
| R-23.4 持仓归属与保守策略 | `STRAT-ACT-12`（实例状态/归属只读展示） | **`VERIFIED_DONE`（PASS(SIM)）**：并发同品种 ownership 仅 1 行、CODE 下单前 `OWNERSHIP_CONFLICT` 阻断、SIM 重启对账（差异注入）真实 PASS（`c5-day-final`）；**2026-11-20 手工平到 0 释放 ownership T3 PASS**（`20261120/r234-limited`：实例 LONG FILLED @9858 → 手工平 @9855 → `OWNERSHIP_RELEASED external=true reason=FLAT` → 柜台 0 仓）、**外部持仓不接管 T3 PASS**（`20261120/r234-external`：外部 1 手、ownership 0 行；IR 实例 3 根 bar `RECOVERY_OPEN_BLOCKED`、实例订单 0/ownership 0、柜台未加仓）；**仍 PARTIAL：换月代码已实现并提交（`46e2bdf` 后端 RollPolicy/RollPlan/回测/检测/执行/API、`258154f` 前端 `/rolls`、`8a1c39a` 换月后 CLOSE 按 ownership 合约报单；stash 已重放并 drop），后端已部署 SIM、主库迁移 `c7d8e9f0a1b2`，但真实 T3 未验（W-RC-R20～R28 待交易时段）、成本模型与前端保护单/策略/持仓联动标记未完成；账号隔离 BLOCKED**。不得因两子场景 PASS 升 VD |
| R-23.5 自定义代码 SDK/OrderIntent/风控 | `STRAT-ACT-01`（新建自定义策略）、`STRAT-ACT-12` | **`VERIFIED_DONE`（B8-C + 真实 bwrap + T3 总线）**：SDK v2/OrderIntent/沙箱 live worker 已实现，CODE SIM 执行链路真实 PASS（`20261118/c5-day-final`）；真实 bwrap 5 用例（私有属性代码无法启动、绕过 `ctx` 负数手数被父进程复核拒绝、直接 OPEN 抢归属被拒、直接 CLOSE 平他人被拒、篡改运行态状态被拒）零 intent；**新增 `TestRealBwrapZeroTradeOrderBus` 4 passed**（真实 bwrap、不 mock `SandboxProcess`，走生产 `StrategySupervisor._consume_live_bars`；总线替身断言 `publish_order_command` **零调用**、落库 intent 为空）：私有属性、负数手数 `LOTS_INVALID`、抢归属 `POSITION_HELD_BLOCKED`、平他人 `NO_POSITION` 均零 `trade.order`/零 intent（合法规则 A 的既有一单除外）。总线为断言「不发布」的替身而非真实 Redis 消费，已如实记录；测试工作区未提交 |
| R-23.6 可观测性（状态事件/时间线） | `STRAT-ACT-12`（实例监控）、回测详情时间线（无 ACT） | **`VERIFIED_DONE`（B8-B/C/D + B8-F-03 + 本轮 P-31 修复）**：state/events/ownership API 与回测 timeline 真实（1540/476/2646 条）；真实浏览器规则页 + 实例状态面板 2 passed（`20261118/b8f/f03`）；**规则卡动作改用 `irActionLabels` 回查完整 IR（`irRuleActions` 遍历 `state.on[].actions`），真实浏览器 wizard/IR 规则卡断言 `开多（按风险）` 且无 `undefined`，Vitest 25 passed；未声明字段由 Vitest 覆盖；P-31 关闭；**前端修复与测试仍在工作区未提交** |
| R-23.7 数据模型/迁移/版本兼容/旧运行时退役 | 无页面动作（后端/迁移/运维） | **`VERIFIED_DONE`（B8-A/E + B8-F-03）**：四表/新列/旧 pending 归档/旧运行时删除/LEGACY 只读；LEGACY 实例启动真实 422 `LEGACY_STRATEGY_RETIRED`，supervisor 实际拒绝并写 `strategy.live_rejected` + `risk_events P1`；首 IR SIM 实例 STARTING→RUNNING（`20261118/b8f/f03`） |
| R-23.8 回测/验收样例（15m→3m、1h→15m、多品种、lookahead） | `BT-ACT-28/29/30/44` | **`VERIFIED_DONE`（B8-B/D + B8-F-02）**：真实回测 A rb 15m→3m（lookahead 19254 PASS、execution 288 PASS、timeline 1540/302 成交）、B rb 60m→15m（lookahead 6018 PASS、timeline 476/92）、C rb+IF 双品种 15m→3m（lookahead 32808 PASS、IF 事件 1106、timeline 2646/518）；`next_open` 09:30 信号→09:33 执行 bar open 成交（`20261118/b8f/f02`） |
| R-24 新建策略双入口 | `STRAT-ACT-01`（新建） | **已实现（B7.2）**：常用策略只表单（服务端注入模板 code/schema）/ 自定义策略 CodeMirror6 + `PARAM_SCHEMA` 结构化参数；label 中文、无 JSON 输入 |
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

### 4.3 策略库（R-22 / R-24，2026-11-15 B7.2）

| 显示项 | 来源 API / DB | 格式 | 空值 / 异常口径 | 现状 |
|---|---|---|---|---|
| 默认策略副本 | `GET /api/strategies` → `type=USER`、`source_template_key=DEFAULT_TREND_ATR`；`web_users.default_strategy_seeded_at` | 列表「默认」tag；详情参数中文 label | 用户创建时 seed；seed 失败整体回滚（fail-closed）；删除后 `default_strategy_seeded_at` 不重置、副本 0 | **已实现**；b72 真实 API + 真实 Chromium |
| 常用策略模板 | `GET /api/strategies/templates`（不返回 code） | 模板 key/name/description/参数 schema/默认参数/默认品种/支持周期 | 未登录 401；模板不可用 → 422，禁止回退前端内置模板 | **已实现**；常用创建由服务端注入 code/schema |
| 自定义策略参数 | `PARAM_SCHEMA`（前端 `ParamSchemaEditor` + `paramsSchema.ts`） | 表单显示 `label`/`title`，不显示字段 key；类型 int/float/bool/string | 缺 label → 422 `PARAM_SCHEMA_LABEL_REQUIRED`（中文「参数定义缺少显示名称」）；新建路径无 JSON textarea | **已实现**；CodeMirror6 真实 `.cm-editor` |
| 删除阻塞 | `DELETE /api/strategies/{id}` | 中文 409 提示 | 仅 `PENDING`/`RUNNING` 回测阻塞（`STRATEGY_IN_BACKTEST`）；实例阻塞（`STRATEGY_HAS_INSTANCES`）；历史 `SUCCEEDED/COMPLETED` 不阻塞 | **已实现**；历史回测保留策略名称快照 |
| 回测策略下拉 | `GET /api/strategies` | 默认选中用户默认副本并标「默认」 | 无用户策略 → 提示且提交禁用；不再出现「内置趋势策略（TREND_ATR）」 | **已实现**；b72 真实浏览器 |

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
`策略类型`（常用 / 自定义 / 默认副本）。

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
- 新增维度（门槛三组 / 散户评级 / 常用策略 / 多周期多规则）：**门槛三组、散户评级与默认选择已由 B7.1 真实 API + 真实 Chromium 覆盖（R-20/R-21/R-11.10）；常用/自定义策略与默认副本已由 B7.2 真实 API + 真实 Chromium 覆盖（R-22/R-24）**；**多周期多规则（R-23）已由 B8-F 补齐真实 IR 回测（rb 15m→3m、rb 60m→15m、rb+IF 双品种）、LEGACY 拒绝/首实例、前端真实浏览器；R-23.6 前端文案修复、R-23.5 真实 bwrap + T3 总线零发布均已升 VD；剩余真实网络断线（R-23.2，BLOCKED）、换月/账号隔离（R-23.4 的手工释放与外部不接管已 T3 PASS；换月代码已提交 `46e2bdf`+`258154f`+`8a1c39a` 并部署 SIM，真实 T3 未验；账号隔离 BLOCKED）为 PARTIAL，LIVE 真实账号未接入（能力门禁已启用）属 R-23.3 PARTIAL（LIVE 子段 BLOCKED(EXTERNAL)）**。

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
| R-11.11 | 内置策略只读入口 | 策略列表 `list_strategies` 只查 `strategies` 表；内置 `TREND_ATR` 在 `strategy.py:166` | 无 ACT | 用户入口由 R-22 普通用户策略副本承接 | `StrategiesView` 无内置项；回测弹窗固定项 | **SUPERSEDED** | 由 R-22 替代；不再要求策略库出现只读内置项 |
| R-11.12 | 报告执行/信号/换月字段映射 | `trading/application/report_meta.py`；`runner.py`/`strategy_backtest.py`/`strategy_ir_backtest.py`；前端 `features/backtest/reportMeta.ts` + `BacktestView.vue` meta 行 | 详情 meta/权益 note | 内置：执行/信号周期由 `interval_minutes` 推导（`60m`/`4h`/`day`）；CODE/IR 真实值；换月四态 `UNAVAILABLE/NO_ROLL_DATA`、`NOT_APPLICABLE/NO_EVENT_DATA`、`APPLIED/NO_EVENT_IN_RANGE`、`APPLIED`；旧报告缺字段前端「不适用（历史任务未记录）」，后端不伪造、不用 `-`/`0` 冒充 | **批次 3 / A4+A5**：`test_report_meta.py` **10 passed**、受影响 **137 passed**；前端 `report_meta.spec.ts` + `backtest_scan.spec.ts` **32 passed**；E2E 新报告/历史报告三态 `2 passed`；截图 `report-meta-applied*.png`、`report-meta-legacy.png`；证据 `202612/batch3/a4/`、`20261203/batch3-backtest/` | **VERIFIED_DONE（PASS(SIM)）** | 无（历史报告按字段缺失 fallback，不重跑旧任务） |

**R-11 整项汇总**：`VERIFIED_DONE`（12 子项中 0 MISSING / 0 PARTIAL / 0 IU / 1 SUPERSEDED / 11 VERIFIED_DONE〔11.1～11.10、11.12；11.9 已由批次 3 升 VD〕）。**2026-12-04 批次 3 关闭最后 2 个 PARTIAL（R-11.9/R-11.12），R-11 整项升 `VERIFIED_DONE`（PASS(SIM)）。**

> **2026-12-04 批次 3 收口**：R-11.9（扫描多信号周期 + 单执行周期、线性候选、`signal<execution` 422）与 R-11.12（三路报告周期 meta + 换月三态 + 历史 fallback）已实现并验收，二者 `VERIFIED_DONE`；R-11 整项升 VD。**旧的「扫描仍单信号周期」「内置报告周期 `-`/换月 0」表述自此失效**（保留为历史记录，不作为现状）。
> R-11.9/11.12 **曾 `PARTIAL`**（历史）：扫描单信号周期、内置报告缺字段映射；B6.5/B8-F 的真实证据不构成扫描多周期/报告映射通过。R-11.7/11.8 的扫描品种逗号/参数 JSON 缺口已由 B6.5 关闭；R-11.10 的六档分组已由 B7.1 关闭。
> **2026-11-15 B8 delta**：R-23 拆为 R-23.1～R-23.8。**2026-11-18 B8 回写**：IR 多周期回测/报告真实通过，但 R-11.9 的扫描多周期与 R-11.12 的内置报告映射**均未实现，状态保持 `PARTIAL`**，不得用 IR 回测/rules 字段冒充。**2026-11-18 B8-F 回写**：真实 `15m→3m`/`60m→15m`/rb+IF 回测已补（R-23.8 VD），但扫描多周期仍未实现，R-11.9 保持 `PARTIAL`；R-11 其余子项不变。
> **2026-11-18 收口回写**：R-23.6 已 VD（规则卡文案修复），但 R-11.9 的**扫描多周期**仍未实现，状态保持 `PARTIAL`；R-11 其余子项不变。

---

## 7. R-17 子项（结算，6 条 · 冻结时状态不变）

> 2026-11-15 B6.5 回写：本轮只改回测扫描（R-11.7/11.8、R-02），**R-17 六个子项状态无变化**（仍 17.1/17.2/17.3 VD、17.4/17.5/17.6 IU）。
> 2026-11-15 **B7 回写**：本批只改流动性分组（R-20/R-21）与策略库（R-22/R-24），**R-17 六个子项状态无变化**（仍 17.1/17.2/17.3 VD、17.4/17.5/17.6 IU）；R-11 仅 R-11.10 升级 VD。
> 2026-11-15 **B8/R-23 delta**：R-17 六个子项**无变化**；R-23 由单条拆为 8 子项，见 §7.1.4。
> **2026-11-18 B8 回写**：**R-17 六个子项仍无变化**（17.1/17.2/17.3 VD、17.4/17.5/17.6 IU）；R-23 父项与 8 子项全部由 `MISSING` 升级 `PARTIAL`，逐项证据/缺口见 §7.1.4，**不升级 `VERIFIED_DONE`**。
> **2026-11-18 B8-F 回写**：B8-F 证据只涉及 R-23 与行情性能，**R-17 六个子项仍无变化**（17.1/17.2/17.3 VD、17.4/17.5/17.6 IU）。
> **2026-11-18 收口回写**：本轮只涉及 R-23/R-25 与前端文案，**R-17 六个子项仍无变化**（17.1/17.2/17.3 VD、17.4/17.5/17.6 IU）。
> **2026-11-19 结算自动导入探针**：**不变更 R-17 六个子项状态**（17.1/17.2/17.3 VD、17.4/17.5/17.6 IU）；自动导入属探索项，SimNow 7x24 前置连续 9 天无 `Content`，当前不可行（见 §0.4、`inventory.md §8.10`、`backlog.md B-018`）；历史行 `id=396` 保留不删。
> **2026-11-22 UI-IU 离线补证**：依据 `backend/data/acceptance/20261122/ui-iu/` 与 `frontend/tests/e2e/ui_acceptance_offline.spec.ts`（真实浏览器 + 真实后端、无 mock；5 passed）——**R-17.4/R-17.5/R-17.6 由 `IMPLEMENTED_UNVERIFIED` 升 `VERIFIED_DONE`**，R-17 六个子项至此全部 VD（整项升 `VERIFIED_DONE`）。
> **2026-11-25 结算扩展**：快照 15:30、列表筛选/分页/隐藏、原文独立表/七板块/详情/CSV、fetch jobs/fetcher/双通道属 R-17 之外的扩展能力，**R-17.1～R-17.6 仍全部 `VERIFIED_DONE`，不改叶子统计**；真实 CTP T3 未做，B-018 记 `PARTIAL`，不虚假升 DONE。详见 §0.4 同名 delta 与 `docs/features/settlements.md`。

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

> 本节口径直接采用用户 2026-11-14 冻结原话；**不猜具体散户名单、评分权重、默认副本代码/参数、常用策略清单**。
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

### 7.1.3 R-22 默认策略普通用户副本

| 项 | 内容 |
|---|---|
| 需求 | **用户创建时** seed 一份普通策略副本：`owner=本人`、类型为普通用户策略（非只读 `SYSTEM`）；副本**可编辑、可删除、可回测、可运行**；**删除后不自动重建**（仅新用户创建时 seed） |
| 现状 | `VERIFIED_DONE`（B7.2）：`default_strategies.py` 内置模板注册表；用户创建/bootstrap/E2E seed 时生成 `owner=本人`、`type=USER`、`source_template_key=DEFAULT_TREND_ATR` 的普通副本；`web_users.default_strategy_seeded_at` 标记已 seed，删除后不重建；`(owner_id, source_template_key)` 唯一 |
| 证据 | 提交 `02f9bf9`；迁移 `b7d2e3f4a5b6_default_strategy_copies` **已在主库执行（`alembic current`=head，备份保留）**；b72 真实 API + 真实 Chromium：副本存在且列表「默认」tag、详情参数中文 label、可作为回测输入并 SUCCEEDED、删除后 reload 列表 0 且 `default_strategy_seeded_at` 不重置；`test_default_strategy_seed.py` + `test_default_strategy_migration.py` |
| 验收 | 1）新用户创建后 `/strategies` 出现本人默认副本，owner=本人、类型为普通用户策略；2）副本可编辑并保存新版本、可删除、可作为回测输入、可创建实例并启动（仍受配额/账号/R-10/风控约束）；3）删除后刷新/重新登录**不重建**；只有新建用户才 seed；4）不暴露只读内置策略入口；回测默认策略口径与副本一致；5）E2E：新用户登录 → 看到副本 → 编辑保存 → 回测 → 删除 → 刷新仍为空；后端 pytest + `vue-tsc` 通过 |
| 非目标 | 不规定副本代码内容/参数/名称（§11.3 D-03）；不决定内置 `TREND_ATR` 是否继续作为回测/扫描内核（Q16 已冻结：保留内核，用户入口走副本） |
| 关联 | R-11.11 标 `SUPERSEDED`，用户入口由本项承接 |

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

| 项 | 内容 |
|---|---|
| 需求 | 新建策略二选一：**常用策略**（只呈现表单）/ **自定义策略**（**CodeMirror 6** 编辑器 + `PARAM_SCHEMA` 驱动参数表单）；表单**显示 label，不显示 key**；新建路径**禁止 JSON 文本输入** |
| 现状 | `VERIFIED_DONE`（B7.2）：新建弹窗双入口「常用策略 / 自定义策略」；常用策略只渲染表单（无代码框、无 JSON 框），服务端注入模板 code/schema；自定义策略 `CodeMirror 6`（`.cm-editor`）+ `PARAM_SCHEMA` 结构化参数行；表单显示中文 label、不显示字段 key；`GET /api/strategies/templates` 供清单，不在前端硬编码 |
| 证据 | 提交 `02f9bf9`；b72 真实 API + 真实 Chromium：常用/自定义均真实创建成功、`textarea count 0`、`.cm-editor` 存在、无内部 key、非法 schema 422 `PARAM_SCHEMA_LABEL_REQUIRED`；`strategy_create_form.spec.ts`/`params_schema.spec.ts`/`test_strategy_templates_router.py` |
| 验收 | 1）新建弹窗有「常用策略 / 自定义策略」选择；常用策略只渲染表单，无代码框、无 JSON 框；2）自定义策略使用 CodeMirror 6 编辑器；参数按 `PARAM_SCHEMA` 渲染表单；3）表单标签取自 schema 的 label/title，**不显示字段 key**；4）全路径无 JSON textarea/JSON 粘贴；提交 payload 由表单结构化生成；5）常用策略清单来自后端（清单内容见 §11.3 D-03，不在前端硬编码）；6）单测：`PARAM_SCHEMA → 表单(label)` 映射；E2E：常用策略创建成功、自定义策略创建成功、页面无 JSON 输入；`vue-tsc` 通过 |
| 非目标 | 不做多文件策略/依赖管理；不改回测/实例契约；不定义常用策略清单内容与参数；`R-01` 详情编辑器仍单独记缺口 |

---

## 8. 其余条目状态承接（按本文件规则复核）

> 本节给状态与一句缺口；完整证据链见各条目引用的代码、测试与验收记录。本节对证据冲突项（F-22/23/24/25/53）按 §0.2 改判。
> **2026-11-15 B6 回写**：R-11/R-17 子项状态只在 §6/§7 维护，不在本节重复；本节 R/U/F/S-11/P2/W-MA/F-80 行不受 B6 影响（R-11.3/11.5/R-17.3 原不在本节）。
> **2026-11-15 B6.5 回写**：本节 **R-02 升级 `VERIFIED_DONE`**（扫描品种同改分组多选）；**R-03 保持 `PARTIAL`**（扫描参数/网格已表单化，策略新建 JSON/逗号仍存，R-24 承接）。
> **2026-11-15 B7 回写**：**R-20/R-21/R-22/R-24 升级 `VERIFIED_DONE`**，**R-23 保持 `MISSING`**（P-28）；R-03 仍 `PARTIAL`，但其「策略新建 JSON」缺口已由 R-24 关闭，仅余详情编辑器（R-01）。（**2026-11-18 覆盖：R-23 已升 `PARTIAL`，见下行**）
> **2026-11-15 B8 delta**：**R-23 拆为 R-23.1～R-23.8，父项与 8 子项均 `MISSING`**（历史）。（**2026-11-18 覆盖：B8-A～E 已实现；收口后 R-23.1/23.5/23.6/23.7/23.8 VD、R-23.2/23.3/23.4 PARTIAL（R-23.3 的 LIVE 子段 BLOCKED）、R-25 已 VD**）本节其余 R/U/F/S-11/P2/W-MA/F-80 行按 §8.1/§8.4 当前值。
> **2026-12-03 批次 2 delta**：**R-01/R-03/R-09 由 `PARTIAL` 升 `VERIFIED_DONE`（PASS(SIM)）**——详情 CodeMirror、参数四类结构化、分层沙箱 dry-run（真实 bwrap + fake broker + 零副作用 + fail-closed）、`strategy_validation` 独立进程、`VALIDATION_REDIS_URL` 必填 fail-closed；旧 `/validate` 与旧 textarea/`schemaText` 删除。R 组 PARTIAL 余 `R-08/R-12`（×R-11.9/11.12 在 §6）。
> **2026-12-04 批次 3 delta**：**R-11.9/R-11.12 由 `PARTIAL` 升 `VERIFIED_DONE`（PASS(SIM)，见 §6）**；本节 R 组剩余 PARTIAL 仍为 **R-08/R-12**（批次 4 承接），其余状态不变。
> **2026-12-05 批次 4/5 delta**：**R-08/R-12 由 `PARTIAL` 升 `VERIFIED_DONE`（PASS(SIM)）**，R 组 **PARTIAL 归零**（R 组 VD 47/SUPERSEDED 2/合计 49）；批次 5 F-80-C 豁免复核与收口清理通过（`r0` 4388 passed/含迁移、全量隔离 E2E 228 passed/0 failed、`vue-tsc` 0、旧入口/架构检查通过）。详见 §0.3 2026-12-05 delta。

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
| R-09 | 列表/详情分离、编辑器、运行检查、多品种多周期 | T2-REAL | **VERIFIED_DONE（PASS(SIM)）** | **批次 2 完成（2026-12-03）**：列表/详情分离、CodeMirror 编辑器与结构化参数已由 R-01/R-03 完成；**R-09 核心新增分层沙箱 dry-run**——保存/启动策略触发运行检查：① 最小启动层（代码加载、语法/import 白名单/敏感名/入口映射、真实 bwrap worker、无网络/无凭证/只读源码/超时）；② 短样例模拟层（多品种/多周期样例 bar + fake broker，覆盖异常/intent 合法性/基本 ownership/风控/超时）；**零副作用**（不写 `trade.order`/`strategy_order_intents`/订单/持仓/保护单、不连真实 CTP/行情），**失败 fail-closed、拒绝保存/启动、不得启动 LIVE**；`strategy_validation` 独立进程（无 DB/CTP、不读 `.env`、只挂 backend、validation ACL 不能访问 trade key），API 不加 cap、不回退本地执行；`VALIDATION_REDIS_URL` **必填 fail-closed（不回退 `REDIS_URL`）**。证据：`r0f` **3994 passed**、真实部署栈 API→validation dry-run **200 PASS**（API 无 bwrap 权限、validation 有 bwrap）、定向 E2E 7 passed、7 张截图复审 0 P0/P1。多品种/多周期**实盘运行时**由 R-23 承接（已 VD），本批不重做执行链路。**不要求真实 T3**；原残余一般项 `VALIDATION_REDIS_URL` 设计页回退表述已于 2026-12-03 统一为必填 fail-closed（见 `backlog.md §1.9 B2-DOC-P2 CLOSED`） |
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
| R-22 | 默认策略普通副本 | T2-REAL | VERIFIED_DONE | 无（B7.2 真实 API + 浏览器；迁移 `b7d2e3f4a5b6` 已执行主库；P-20 关闭） |
| R-23 | 多周期多规则（父项，已拆 8 子项） | — | **VERIFIED_DONE（PASS(SIM)）** | R-23.1～R-23.8 全部关闭：R-23.3 LIVE 子段按用户裁定 PASS(SIM)；R-23.2 真实断线按受控断线/缺口模拟 PASS(SIM)；R-23.4 双账号/保护/重启/换月 PASS(SIM)。**父项无剩余 PARTIAL。** |
| R-23.1～R-23.8 | PLAN/IR 编译、多周期多品种运行时、执行语义、ownership、SDK v2、可观测性、迁移/退役、回测样例 | — | **8 VD / 0 PARTIAL** | **R-23.1～R-23.8 全部 `VERIFIED_DONE`**（R-23.1/R-23.5/R-23.7/R-23.8 见 `b8f/f01`、`f03`、`f02`；R-23.5 为真实 bwrap + T3 总线零发布 4 passed；R-23.6 为 P-31 修复 + 真实浏览器 + Vitest；**R-23.2/R-23.3/R-23.4 按用户 2026-11-25 裁定以 PASS(SIM) 计**）；逐项见 §7.1.4；不得用提交/production health 冒充 LEGACY 证据（该证据已由 f03 补齐） |
| R-24 | 新建策略双入口 | T2-REAL | VERIFIED_DONE | 无（B7.2 常用/自定义双入口、CodeMirror6、`PARAM_SCHEMA`、无 JSON；P-29 关闭） |
| R-25 | 账号认证开关 `auth_required`（默认 true；false 允许 AppID/AuthCode 为空，空值不加密/不回显；编辑省略不改、false→true 缺值 422；不按 BrokerID 猜测） | T2-REAL | VERIFIED_DONE | `fa9d25f` 后端/迁移/单测 + 真实 API 创建 NSight 1458；前端开关/联动/标签已提交 `e1108e2`，**真实浏览器 E2E 2 passed + Vitest `accounts_auth_required.spec.ts`**（临时账号 false 创建、编辑回显、false→true 前端拦截 0 PUT、真实后端 422 中文且不写库、SimNow 默认 true、恢复原 active）；替代 F-115 AuthCode 必填子项（accounts.md 同步） |
| R-26 | 交易工作台（持仓/挂单/委托/成交/保护单 Tab；分页；成交时间筛选；行详情；挂单撤改；委托只读；保护单唯一入口；工作台内 K 线抽屉） | T2-REAL | **VERIFIED_DONE（PASS(SIM)）** | **批次 1 + 尾项完成**：`/dashboard` 就地升级五 Tab、每 Tab 分页、成交时间筛选（默认今日）、行右侧详情、持仓行跳品种、挂单撤改（二次确认）、委托只读、保护单 Tab（唯一入口，可新建/编辑/撤销/OCO 成组改价）、工作台内 K 线抽屉（默认周期 **`day`**、与详情页共享 `ats.market.interval.v1`（含 4h、非法值降级 day）、同 bar 聚合、保护线只读、关闭回原 Tab/页码/筛选并高亮原行）；旧 `/trading`、`/protective-orders` 已 404，HomeView/ProtectiveOrdersView/OpenOrdersCard 删除、旧测试迁移。**证据**：`vue-tsc -b` 0 error、全量 Vitest **100 files/1032 tests**、定向 E2E **25 passed**（drawer 4 + protective/workflow 21）、后端保护单定向 **50 passed**、`r0f` **3912 passed（332s）**；reviewer 通过（无严重，周期 fallback/可用集合一般项已修）。**F-116/F-117 已 CLOSED**（`kind` 服务端全量、OCO 按组读取跨页可改价、半组 fail-closed）；**UI 审（真实 Chromium 截图）复审通过**：初次 4 条 P1 已修复、复验 0 P0/P1，残余 5 条 P2 仅记录（证据 `backend/data/acceptance/20261202/r26-batch1-ui/`，脚本 `scripts/test/ui_audit.sh`，见 `backlog.md §1.8`）。**不要求真实 T3**。 |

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

## 9. 假 DONE 与缺口统计

### 9.1 假 DONE（15 条；2026-12-05 后全部关闭〔R-08/R-12 已由批次 4 升 VD〕；R-01/R-03/R-09 已由批次 2 关闭、R-11 已由批次 3 关闭，R-02/R-17/F-22/F-23/F-24/F-25/F-53/U-15 此前已关闭）

> 判定：文档曾标 `DONE/PASS`，但核心子项未实现、证据不成立，或只有 mock。

| # | 项 | 旧状态 | v2 | 核心缺口 |
|---|---|---|---|---|
| 1 | R-01 编辑器 | DONE | **VERIFIED_DONE（2026-12-03 批次 2）** | 已关闭：详情源码/历史版本统一 CodeMirror（`.cm-editor`，高亮/行号/缩进、运行中只读），旧 textarea 删除；证据 `strategy_editor`/`strategy_editor_dry_run` E2E 7 passed + Vitest 1056 + 7 张截图复审 0 P0/P1（`batch2-strategy-editor`）。UI P2 已收口（02/03/04/05 FIXED、01 按主题口径 ACCEPTED） |
| 2 | R-09 编辑器/运行检查 | DONE | **VERIFIED_DONE（2026-12-03 批次 2）** | 已关闭：分层沙箱 dry-run（真实 bwrap + fake broker + 多品种/多周期短样例 + 零副作用 + fail-closed）、保存/启动门禁、`strategy_validation` 独立进程；真实部署栈 dry-run 200 PASS、`r0f` 3994 passed；**PASS(SIM)，不要求真实 T3**；`VALIDATION_REDIS_URL` 文档口径已于 2026-12-03 统一为必填 fail-closed（`B2-DOC-P2 CLOSED`） |
| 3 | R-02 扫描品种 | DONE | **VERIFIED_DONE**（B6.5） | 已关闭：扫描品种改分组多选/全选/清空，真实浏览器 + 真实 API；三组门槛/默认选择归 R-20/R-21 |
| 4 | R-03 扫描参数 | DONE | **VERIFIED_DONE（2026-12-03 批次 2）** | 已关闭：策略详情参数按 `PARAM_SCHEMA` 渲染四类结构化字段（数字/布尔/枚举/文本）、label 不显示 key、非法值内联错误、payload 结构化生成，旧 `schemaText` 裸 JSON 主路径删除；扫描参数/网格（B6.5）、回测参数/结算上传（B6）此前已表单化；证据同 R-01 |
| 5 | R-08 策略侧止损 | DONE | **VERIFIED_DONE（2026-12-05 批次 4）** | 已关闭：SDK v2 `ctx.update_protective`（声明意图）→ 父进程注入实例/账号身份 → 专用 `update_strategy_protective_order` 只更新**本实例 ARMED** 单；定位唯一、数量 ≤ 父单剩余、审计 `protective.update(source=strategy)`、同值幂等、失败 `RiskEvent`+`INTENT_REJECTED` 不中断 bar、删除 `allow_strategy_managed` 旁路；dry-run no-op 零副作用。证据：`r0f` 4274 passed、定向 192 passed、E12-4-05 真实测试 PG 集成 + 真实浏览器 E2E（mock API）；**PASS(SIM)，非真实 T3** |
| 6 | R-11 明细拆两页 | DONE | **VERIFIED_DONE（2026-12-04 批次 3）** | 已关闭：12 子项中 0 MISSING/0 PARTIAL/0 IU/1 SUPERSEDED/11 VD；最后 2 项 R-11.9（扫描多信号周期 + 单执行周期、线性候选、`signal<execution` 422）与 R-11.12（三路报告周期 meta + 换月三态 + 历史 fallback）已由批次 3 升 VD；证据 `r0f` 4080 passed、A0 六域零漂移、定向 E2E 3+16 passed（=19）、UI 截图复审通过 |
| 7 | R-12 拖线整组 | DONE | **VERIFIED_DONE（2026-12-05 批次 4）** | 已关闭：OCO 成组改价只走表单 `PATCH /oco/{group}`（整组事务、失败回滚、旧值保留），K 线拖线只 `PATCH /{id}` 被拖单腿（兄弟腿不变、无成组拖线、抽屉零 PATCH；原 P-05「拖线只改单腿」是设计选择、非缺陷），唯一入口仍工作台 Tab（`/protective-orders` 404）；补齐 mock 计数/目标 id 网络断言。证据：受影响 E2E 31 passed、`vue-tsc` 0、`r0f` 4274 passed；**PASS(SIM)，非真实 T3** |
| 8 | S-11 删除确认 | DONE | **VERIFIED_DONE**（2026-11-26） | 账号确认已关闭（B1）；用户删除确认文案已补全并由 `users_view.spec.ts` 5 passed + `users.spec.ts` 1 passed 验证 |
| 9 | U-15 副图/留白 | DONE | **VERIFIED_DONE**（2026-11-22） | 已关闭：分时副图 B1/B2 关闭；540/760 × 有数据 K 线/分时/空态 6 passed（`20261122/u15-layout`）；P-08 540px 留白无复现路径 → `SUPERSEDED` |
| 10 | **R-17 结算** | DONE | **VERIFIED_DONE**（2026-11-22） | 已关闭：R-17.4/17.5/17.6 由真实浏览器 + 真实后端 E2E 补证（`20261122/ui-iu`），六个子项全 VD |
| 11 | **F-22 策略刷新** | DONE | **VERIFIED_DONE**（2026-11-22） | 已关闭：详情「刷新」真实重拉 `GET /api/strategies/{id}`（`ui_acceptance_offline.spec.ts`） |
| 12 | **F-23 切换竞态** | DONE | **VERIFIED_DONE**（2026-11-22） | 已关闭：真实浏览器 + 真实后端 E2E（`20261122/ui-iu2/`，5 passed；仅交易类（下单/平仓）与 start 请求截获防真实成交）覆盖异常切换竞态 |
| 13 | **F-24 busy 禁用** | DONE | **VERIFIED_DONE**（2026-11-22） | 已关闭：同一真实 E2E 覆盖 busy 期间禁用/防重复提交 |
| 14 | **F-25 版本代码预览** | DONE | **VERIFIED_DONE**（2026-11-22） | 已关闭：版本「代码」只读预览弹窗真实可见（`F25-version-code-preview.png`） |
| 15 | **F-53 删除 API** | DONE | **VERIFIED_DONE**（2026-11-22） | 已关闭：删除确认→DELETE 200→列表移除（`F53-*.png`） |

> **2026-11-18 B8 注**：B8 未新增假 DONE——R-23 子项是从 `MISSING` 升 `PARTIAL`（不是旧 DONE 复核），不进入本表；**但禁止把 B8-E 提交 `d8f5f8c`/生产切换 health 当作 LEGACY 运行时拒绝或首实例运行的验收证据**（R-23.7 的 LEGACY 拒绝证据已由 B8-F-03 单独补齐，不是用提交 hash）。
> **2026-11-18 B8-F 注**：新增 3 项 VD 均来自真实 API/真实回测/真实浏览器（`b8f/f01/f02/f03`）；**R-23.6 前端虽有真实浏览器通过，但规则卡动作文案 `undefined` 属用户可见缺陷，故不 VD；R-25 前端未提交且仅 Vitest，按 IU 而非 VD。**
> **2026-11-18 收口注（覆盖上条对 R-23.6/R-25 的判断）**：**R-23.6 → `VERIFIED_DONE`**（规则卡 `undefined` 已修：`irActionLabels` 回查完整 IR、`irRuleActions` 遍历 `state.on[].actions`；真实浏览器断言 `开多（按风险）` 且无 `undefined`，Vitest 25；P-31 关闭）；**R-25 → `VERIFIED_DONE`**（前端已提交 `e1108e2`，真实浏览器 E2E 2 passed + Vitest）。两者不是「假 DONE 复核」，是缺陷修复后按 §0.2 补充证据升级；**R-23.2 仍不 VD**（bar 缺口注入非真实网络断线）；**R-23.5 已由真实 bwrap + 生产 supervisor 的 T3 总线零发布 4 passed 升 VD**（总线替身证明零调用，不代表真实 Redis 消费路径已跑）。

### 9.2 缺口统计

| 类别 | 数量 | 明细 |
|---|---:|---|
| MISSING（功能未实现） | 0 | 无。**R-26 交易工作台 2026-12-02 由 `MISSING` 升 `VERIFIED_DONE`（PASS(SIM)）**；R-23.1～R-23.8 均已 VD，不再有功能未实现叶子。 |
| PARTIAL（部分实现） | 0 | **2026-12-05 批次 4 后**：**R-08/R-12 已升 VD（PASS(SIM)），R 组 PARTIAL 归零**；R-11.9/R-11.12 已于批次 3 升 VD，R-01/R-03/R-09 已于批次 2 升 VD，F-80-C 已 `EXEMPT`；S-11/F-80-E/R-23 全部子项/R-25 已 VD。 |
| IMPLEMENTED_UNVERIFIED（证据不足） | 0 | 无（2026-11-25 T3-UI-IU 补证后 U-01/U-07、P2-03/P2-04/P2-08 升 VD；T3-CTP PASS(SIM) 后 F-80-B 升 VD；双账号持仓/重启证据后 W-MA-A/B/C/D 升 VD）。 |
| SUPERSEDED | 4 | R-05、R-11.11、U-03、**F-77**（结算权益曲线被 R-17.5 取代） |
| BLOCKED | 0 | 无。W-MA-F 已按用户裁定用 SimNow 双账号替代真实券商段并关闭；R-23.3 LIVE 子段已按用户 2026-11-25 裁定以 PASS(SIM) 计并升 VD，无整项 BLOCKED；真实 LIVE 仅作 OBSERVE 观察项。 |
| EXEMPT | 1 | **F-80-C**（2026-12-01 用户决定跳过 LIVE 无行情 UI，不冒充真实 T3；不计完成、不计缺口；证据边界见 §8.4） |
| 需求级缺口合计（MISSING+PARTIAL） | 0 | **2026-12-05 批次 4 后**：**R-08/R-12 已升 VD，需求级缺口归零**（回测 0 / 结算 0 / 策略·保护单 0 / 行情 0）；R-11.9/11.12、R-01/03/09 已升 VD，R-26 已 VD、F-116/F-117 已 CLOSED，F-80-C 已 EXEMPT 不计缺口。 |
| 状态覆盖缺口 | 7 个组合 | 回测 3（B4/B7/B8）、结算 4（S2/S3/S5/S8），另有 B9 多周期×日期、S3 仅 API 证据（§5.4）；B11/B12 已由批次 3 关闭 |

> 2026-11-15 B7 回写：MISSING 4→1、PARTIAL 11→10、IU 36→35（R-20/R-21/R-22/R-24 与 R-11.10 升级 `VERIFIED_DONE`）；**R-23 仍为唯一 MISSING**。
> 2026-11-15 **B8/R-23 delta**：MISSING 1→8（R-23 拆为 R-23.1～R-23.8）；PARTIAL/IU/VD/SUPERSEDED/BLOCKED 不变。
> **2026-11-18 B8 回写**：MISSING 8→0、PARTIAL 10→19（R-23 8 项 + R-25）；VD 71 不变、IU 35 不变。**提交 hash/生产 health 不等于验收证据；R-23 全部保持 PARTIAL 直到 §7.1.4 缺口补齐。**
> **2026-11-18 B8-F 回写**：VD 71→74（R-23.1/23.7/23.8）、PARTIAL 19→15（R-23 去 3、R-25 去 1）、IU 35→36（R-25 转入）。仍 PARTIAL：R-23.2～R-23.6；仍 IU：R-25（前端未提交/无真实 E2E）。
> **2026-11-18 收口回写**：VD 74→76（R-25、R-23.6）、PARTIAL 15→13（R-23.6 去 1、R-23.3 转 BLOCKED）、IU 36→35（R-25 转出）、BLOCKED 1→2（R-23.3）。仍 PARTIAL：R-23.2/R-23.4/R-23.5；BLOCKED：W-MA-F、R-23.3。**统计预期：VD 76 / PARTIAL 13 / IU 35 / SUPERSEDED 3 / BLOCKED 2 / 合计 129。**
> **2026-11-18 R-23.3 口径纠正（覆盖上条对 R-23.3 的转类）**：R-23.3 不应因单一 LIVE 外部子条件整项记 BLOCKED——其 SIM 段 `next_open`/单根窗口/无 TTL/UNKNOWN 撤单已 PASS、tick 压测 PASS，仅 LIVE 子段 BLOCKED。**R-23.3 纠正为 `PARTIAL`**（证据中注明 LIVE BLOCKED）。PARTIAL 13→14、BLOCKED 2→1。**当时统计：VD 76 / PARTIAL 14 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129。**
> **2026-11-18 夜盘 + R-23.5 T3 回写**：**R-23.5 → `VERIFIED_DONE`**（真实 bwrap + 生产 supervisor + 总线替身零发布 4 passed；工作区未提交），VD 76→77、PARTIAL 14→13。**当前统计：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129。** R-23.2/23.3/23.4 仍 PARTIAL（R-23.3 仅 LIVE 子段 BLOCKED）；独立 P2-16 已由真实夜盘证据关闭，P2-15 返回瞬间长任务仍 OPEN。
> **2026-11-20 R-23.4 T3 + soak 回写**：R-23.4 手工平到 0、外部持仓不接管两子场景 **T3 PASS**，但换月当时仅 T1 发现问题、修复未提交，账号隔离 **BLOCKED**，故 **R-23.4 保持 `PARTIAL`，不升 VD**；R-23.2 真实网络断线 **BLOCKED**，保持 `PARTIAL`。两个长稳 soak（keepalive/worker）与 E2E 双 lane/`market_quotes` 5 passed/显示修复均为证据补充，**不改任何需求叶子状态**。**统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129。**
> **2026-11-21 换月落地回写**：换月已实现并提交（`46e2bdf` 后端 RollPolicy/RollPlan/回测/检测/执行/API、`258154f` 前端 `/rolls`、`8a1c39a` 换月后 CLOSE 按 ownership 合约报单；原 `git stash@{0}` 已重放并 drop），后端已部署 SIM（主库迁移 `c7d8e9f0a1b2`）；门禁 R1 2493 passed / MIG 57 / `vue-tsc` / rolls E2E 5 passed，SIM dry-run 409 `OLD_CONTRACT_NO_POSITION` 无副作用。**但换月真实 T3 未验（W-RC-R20～R28 待交易时段），成本模型、前端保护单/策略/持仓联动标记未完成；R-23.4 仍 `PARTIAL`，账号隔离 BLOCKED。统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129。**
> **2026-11-21 成本离线 + 换月 H 回写（覆盖上条「成本模型未完成」的表述）**：成本模型离线批次 **A1/B1/B2/A2/C1/C2/D 完成**（seed 86 全品种（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似）、`effective_from=2020-01-01`；R1 2678 passed、MIG 72、成本页 E2E 10、回测成本 E2E 4、`vue-tsc`），**成本 E 真实结算单校准/T3 未做（仍缺真实结算单与合约级精确费率）**；**换月 H 完成**（`/rolls` + 保护单/策略/持仓/回测详情联动标记）。**换月真实 T3（W-RC-R20～R28）仍待交易时段、账号隔离 BLOCKED，R-23.4 保持 `PARTIAL`；不新增需求号，统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129。离线完成 ≠ T3。**
> **2026-11-22 CTP 行情回写**：CTP-A～E 代码完成（CTP bar 源频道、canonical 仲裁/`source` 落盘、LIVE 选源与 `bar_source`、保护单 MD/TD 独立健康 + TQ≤5s reduce-only、前端徽标），门禁 **R1 2814 / MIG 77 / CTP-E E2E 6 / `vue-tsc`**；**R0 未跑、真实 CTP T3/断线/标准仿真交易时段联调未做（AC-CTP-17）**。属 F-80 扩展，**不新增叶子、不升级任何未验需求**（F-80-B 仍 IU、F-80-C/E 仍 PARTIAL），**统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129**。口径：SimNow 仿真 bar `canonical_eligible=false` 不落正式历史（7x24 仅调试）、生产历史 真实 CTP>TQ>TDX、不做交易资格表（无资格品种行情 CTP 优先/TQ 回退，下单由券商/CTP 拒绝）。真实环境项见 `backlog.md B-019`/`§1.4 T3-CTP`，设计页已删除。
> **2026-11-22 UI 类 IU 离线补证回写**：依据 `backend/data/acceptance/20261122/ui-iu/` 与 `frontend/tests/e2e/ui_acceptance_offline.spec.ts`（真实浏览器 + 真实后端、无业务 mock；5 passed；U-09 修复后定向 1 passed）：**R-17.4/17.5/17.6、F-22、F-25、F-53、U-09、U-12、U-13、U-14 → `VERIFIED_DONE`**（10 条），R-17 整项升 VD；**U-01/U-07、P2-02/P2-03/P2-04/P2-08、F-23/F-24 保持 IU（真实环境项）；U-15 保持 IU 待 product 复核**。**当时统计（已被 2026-11-22 二次补证覆盖）：VD 87 / PARTIAL 13 / IU 25 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129。**
> **2026-11-22 U-15 + 剩余 F 类离线补证回写**：依据 `20261122/u15-layout/`（540/760 布局 6 张截图 + 断言）与 `20261122/f-iu/`（pytest 157/38/34、Vitest 127/12、真实浏览器 F-70/F-97）：**U-15 → `VERIFIED_DONE`**（P-08 540px 留白无复现路径 → `SUPERSEDED`）；**F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-97/F-102/F-107/F-109/F-113 → `VERIFIED_DONE`**（12 条）；**F-77 → `SUPERSEDED`**（被 R-17.5 取代）。**当时统计（已被 2026-11-22 W-MA-E 补证覆盖）：VD 103 / PARTIAL 13 / IU 8 / MISSING 0 / SUPERSEDED 4 / BLOCKED 1（仅 W-MA-F）/ 合计 129。** 当时剩余 IU 8 条 = U-01/U-07、P2-03/P2-04/P2-08、W-MA-A/B/C/D、F-80-B（真实环境项）+ W-MA-E（E2E-MOCK，唯一非真实环境例外）；**不得据离线证据升级真实环境项**。
> **2026-11-22 W-MA-E 真实后端补证回写**：依据 `20261122/wma-e/`（`summary.md`、`01-targeted-real-backend.log`、`02-affected-regression.log`、`03-isolated-full-gate.log`）：账号运行态/切换预检 E2E 由 `page.route` mock 改为隔离栈 `autotrade_test` 真实后端（独立 WMAE owner + 真实 DB 夹具），定向 **5 passed**、受影响 29 passed、全量隔离 **191 passed / 3 skipped / 0 failed**。**W-MA-E → `VERIFIED_DONE`**；W-MA-A/B/C/D 与 W-MA-F 的真实柜台持仓/CTP 双账号仍未验，不升级。**当前统计：VD 104 / PARTIAL 13 / IU 7 / MISSING 0 / SUPERSEDED 4 / BLOCKED 1（仅 W-MA-F）/ 合计 129。** 剩余 IU 7 条全部为真实环境项：U-01/U-07、P2-03/P2-04/P2-08、W-MA-A/B/C/D、F-80-B。
> **2026-12-02 R-26 尾项回写**：**R-26 交易工作台保持 `VERIFIED_DONE`（PASS(SIM)）**——前端 `vue-tsc -b` **0 error**、全量 Vitest **100 files/1032 tests**、定向 E2E **25 passed**（drawer 4 + protective/workflow 21）、后端保护单定向 **50 passed**、`r0f` **3912 passed（332s）**；reviewer 通过（无严重，周期 fallback/可用集合一般项已修）。**F-116/F-117 已 CLOSED**（`kind` 服务端全量、OCO 按组读取跨页可改价、半组 fail-closed），周期默认 `day` 且详情↔抽屉共享。**当前统计：VD 118 / PARTIAL 7 / IU 0 / MISSING 0 / SUPERSEDED 4 / BLOCKED 0 / EXEMPT 1 / 合计 130**；缺口合计 7。UI 审（真实 Chromium 截图）复审通过：初次 4 条 P1 已修复、复验 0 P0/P1，残余 5 条 P2 仅记录不阻塞（证据 `backend/data/acceptance/20261202/r26-batch1-ui/`，脚本 `scripts/test/ui_audit.sh`）。**不要求真实 T3**。
> **2026-12-03 批次 2 回写**：**R-01/R-03/R-09 → `VERIFIED_DONE`（PASS(SIM)）**——详情 CodeMirror、参数四类结构化、分层沙箱 dry-run（真实 bwrap + fake broker + 零副作用 + fail-closed）、`strategy_validation` 独立进程、`VALIDATION_REDIS_URL` 必填 fail-closed。**当前统计：VD 121 / PARTIAL 4 / IU 0 / MISSING 0 / SUPERSEDED 4 / BLOCKED 0 / EXEMPT 1 / 合计 130**；需求级缺口合计 7→4（R-08/R-11.9/R-11.12/R-12）。证据：`r0f` 3994 passed、`vue-tsc` 0 error、Vitest 102 files/1056 tests、定向 E2E 7 passed（`strategy_editor` + `strategy_editor_dry_run`）、真实部署栈 dry-run 200 PASS、7 张截图复审 0 P0/P1（`batch2-strategy-editor`）；**不要求真实 T3**。
> **2026-12-04 批次 3 回写**：**R-11.9/R-11.12 → `VERIFIED_DONE`（PASS(SIM)）**——扫描多信号周期 × 参数网格 × 单执行周期（执行周期真实参与成交、候选线性不并行持仓、`signal<execution` 422、同输入可复现、部分失败显式）；三路报告周期 meta + 换月三态 + 历史 fallback。**当前统计：VD 123 / PARTIAL 2 / IU 0 / MISSING 0 / SUPERSEDED 4 / BLOCKED 0 / EXEMPT 1 / 合计 130**；需求级缺口合计 4→2（余 R-08/R-12）。证据：`r0f` 4080 passed、A0 对拍门 + A1/A2/A2b/A3/A4 各自 PASS（A0 六域零漂移、单一实现门禁）、`vue-tsc` 0 error、Vitest 103 files/1076 tests、定向 E2E 3+16 passed（=19）、UI 截图复审通过（`20261203/batch3-backtest/`）、reviewer 通过（2 严重已修；残余一般项 `SCAN_SIGNAL_INTERVAL_INVALID` 契约待 architect 回写，不阻塞 VD）。**回测离线批次，不要求真实 CTP T3。**
> **2026-12-05 批次 4/5 回写**：**R-08/R-12 → `VERIFIED_DONE`（PASS(SIM)）**——R-08：SDK v2 `ctx.update_protective` 声明意图 → 父进程注入实例/账号身份 → 专用服务只更新本实例 ARMED 单（定位唯一、数量 ≤ 父单剩余、审计 `protective.update(source=strategy)`、同值幂等、失败 `RiskEvent`/`INTENT_REJECTED` 不中断 bar、删除 `allow_strategy_managed` 旁路、dry-run no-op 零副作用）；R-12：OCO 成组改价只走表单 `PATCH /oco/{group}`、K 线拖线只 `PATCH /{id}` 单腿、抽屉零 PATCH、唯一入口仍工作台 Tab（旧路由 404），补齐 mock 计数/目标 id 网络断言。**当前统计：VD 125 / PARTIAL 0 / IU 0 / MISSING 0 / SUPERSEDED 4 / BLOCKED 0 / EXEMPT 1 / 合计 130**；**需求级缺口合计 2→0**。证据：批次 4 `r0f` **4274 passed/0 failed/0 error**、定向 **192 passed**、`vue-tsc` 0、受影响 E2E **31 passed**、E12-4-05 = 真实测试 PG 集成 + 真实浏览器 E2E（mock API）；批次 5 `r0` **4388 passed（含迁移）**、全量隔离 E2E **228 passed/0 failed/3 skipped**、`vue-tsc` 0、F-80-C EXEMPT 完整、旧入口/架构检查 PASS（`202612/batch4/`、`20261205/e12-4-05-*`、`202612/batch5/`）。**两批均为 PASS(SIM)，真实 CTP T3 未做（按用户口径不做，登记 `backlog.md §1.4`），不宣称真实验收。**

---

## 10. 问题清单（v2 FROZEN）

> 严重度：**P0** 资金/数据不可逆；**P1** 核心需求缺口或高概率误判；**P2** 体验/一致性/证据债。

| ID | 问题 | 用户可见影响 | 证据 | 严重度 | owner | 下一步 | 验收标准 |
|---|---|---|---|---|---|---|---|
| P-17 | **已关闭（B6）**：回测无日期区间（R-11.3） | 原：无法限定回测区间，只能跑全历史；列表看不到实际起止 | 提交 `cbe27c5`；证据 `20261115/b6`（`ui/01-create-request-body.json`、`03-list-range.png`、`08-backtest-reversed.json`）+ `b6-retest`（三组真实区间任务） | P1 | frontend/backend | 已实现：新建可选起止日期、payload `start_date/end_date`、列表/详情实际区间、逆序阻止；`/scan` 日期 422 留 B6.5 | 已满足：真实浏览器 + 真实后端区间提交/展示/逆序 422；`vue-tsc` 0；区间无数据为异步 FAILED（非 422） |
| P-18 | 成交行无法定位 K 线（R-11.4） | 用户看到一笔亏损成交，无法在图上找到对应买卖点 | `BacktestView.vue:1245-1258,578`、`KLineChart.vue:475-477` | P1 | frontend/backend | 成交表加 `@click`；标记补 `trade_pk`；`focusTs` 取选中成交并切 K 线 Tab | E2E：点成交行 → 切图表 → 聚焦 bar（不同周期/平仓行各 1 条）；`vue-tsc` 通过 |
| P-19 | 回测列表/详情未独立路由（R-11.1/2） | 无法深链/分享/刷新保持单个任务 | `router.ts:19` | P2 | frontend | 若需求坚持：`/backtest` 列表 + `/backtest/:runId` 详情 | 新路由可达、刷新保持、浏览器返回回列表；`backtest.spec.ts` 断言两 URL |
| P-20 | **已关闭（B7.2）**：默认策略供给形态（R-22，替代 R-11.11） | 原：用户没有可直接编辑/回测/运行的默认策略 | 提交 `02f9bf9`；证据 `20261115/b72`（`strategies-list.json`、`ui-default-detail.txt`、`api-strategies-after-delete.json`、`sql-after-delete.txt`） | P1 | product/backend/frontend | 已实现：模板注册表 + 用户创建/bootstrap seed 普通副本；`source_template_key` 唯一；删除不重建；迁移 `b7d2e3f4a5b6` 已执行主库 | 已满足：新用户出现本人默认副本，可编辑/删除/回测/运行；删除后刷新不重建；真实 API + 真实浏览器 |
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
| P-29 | **已关闭（B7.2）**：新建策略无常用/自定义双入口（R-24） | 原：用户必须手写代码与 JSON | 提交 `02f9bf9`；证据 `20261115/b72`（`ui-create-template.png`、`ui-create-custom-invalid.png`、`ui-create-template-text.txt`、`api-invalid-schema.json`） | P1 | product/ui/frontend/backend | 已实现：常用只表单（服务端注入模板）/ 自定义 CodeMirror6 + `PARAM_SCHEMA`；label 中文、无 JSON | 已满足：真实浏览器 `.cm-editor`、`textarea count 0`、无内部 key；非法 schema 422；`vue-tsc` 0 |

既有 P-01～P-16 全部保留（问题未关闭），**例外：P-05（R-12「拖线整组」）已于 2026-12-01 按新口径关闭——拖线只改被拖单腿是设计选择，不新增成组拖线**；P-04（R-11 拆页）并入 P-19。

**2026-11-15 B1/B2/B3 回写后的 P 项状态**：P-18（成交定位）、P-19（列表/详情路由）、P-24（总盈亏）**已关闭**（B2/B2-retest 真实页面 + 真实后端）；P-22 拆分——按钮对齐已关闭（R-11.6），摘要压缩仍 OPEN（R-11.5/Q12）；P-25 部分关闭——两 Tab 已验（R-17.2），本人多账号总视图仍 OPEN（R-17.3）；P-26 部分补齐——R-17.4/5 已有真实后端证据，文件导入（R-17.6）仍缺；P-17（日期范围）、P-20（R-22）、P-21（R-11.12）、P-23（R-20/21）、P-27/P-28/P-29 状态不变。

**2026-11-15 B6 回写后的 P 项状态（覆盖上段）**：**P-17（R-11.3 日期范围）、P-22（R-11.5 摘要压缩部分）、P-25（R-17.3 总视图部分）已关闭**——B6/b6-retest 真实浏览器 + 真实后端 + 真实队列任务；P-22/P-25 余下部分均已清空（按钮对齐 B2、两 Tab B2、摘要 B6、总视图 B6）。仍 OPEN：P-20（R-22）、P-21（R-11.12）、P-23（R-20/21）、P-26（R-17.4/5/6 证据）、P-27/P-28/P-29。

**2026-11-15 B6.5 回写后的 P 项状态**：**P-02（扫描表单化：品种/参数/网格）已关闭**——R-11.7/11.8 由 `a69e281` + b65 真实浏览器/真实 API 升级 VD；P-02 余下的多周期扫描归 R-11.9（留 B8/R-23），不属 P-02 表单化范围。其他 P 项状态不变。

**2026-11-15 B7 回写后的 P 项状态**：**P-20（R-22 默认副本）、P-23（R-20/R-21 三组与散户评级）、P-29（R-24 双入口）已关闭**——B7.1/B7.2 真实 API + 真实 Chromium；R-11.10 同步升级 VD。**2026-11-18：P-28 仍 OPEN（已收窄为剩余证据收口，R-23.1/23.5/23.6/23.7/23.8 已 VD，R-23.2/23.4 仍 PARTIAL、R-23.3 PARTIAL（仅 LIVE 子段 BLOCKED））；P-30/P-31 已关闭（R-25 与 R-23.6 升 VD）；P-32 的「真实盘中性能未验」子项已由 `night-live` 关闭（P2-16 PASS），仅余返回瞬间 70ms 长任务（P2-15）**；P-21（R-11.12，**已于 2026-12-04 批次 3 关闭**）、P-26（R-17.4/5/6 证据）、P-27；P-01/P-03/P-16 等既有项不变（**P-05 已于 2026-12-01 按 R-12 新口径关闭：拖线只改单腿是设计选择**）。**2026-11-22：P-27 已全部关闭（F-22/F-23/F-24/F-25/F-53 均 VD）；P-26 已关闭（R-17.4/5/6 VD）；P-08 建议 `SUPERSEDED`（540px 留白无复现路径、540 从未被断言；≤760 侧栏固定属 F-46/F-51 DEFERRED；540/760 截图缺口仍在）**。
> **2026-11-15 B8 delta**：P-28 只更新为「设计冻结、B8 计划」，**不关闭**。（**2026-11-18 覆盖：实现完成且 B8-F 收口；P-28 进一步收窄为剩余证据 OPEN；R-23.1/23.5/23.6/23.7/23.8 VD、R-23.2/23.3/23.4 PARTIAL、R-23.3 仅 LIVE 子段 BLOCKED（整项记 PARTIAL）**）

---

## 11. 决策项（冻结后只留未决；已冻结项不再作为问题）

### 11.1 已冻结口径（不再征询，按本节实现）

| # | 决策点 | 冻结口径 | 落点 |
|---|---|---|---|
| **Q14** | 流动性分组与默认选择 | 三组：10 万门槛 / 50 万门槛 / 散户可做；仅散户组内 Top20 高、21-40 中、其余低；默认 = 散户组高+中；`UNKNOWN` 不默认；前端不显示 `NO_GATE` | R-20/R-21/P-23 |
| **Q16** | 内置 `TREND_ATR` 内核 | 保留为回测/扫描内核；用户入口由 R-22 普通副本承接，不暴露只读入口 | R-22 |
| **Q18** | 多周期配置形态 | **2026-11-15 更新（替代旧 `context→trigger` 二段式，旧形态标 `SUPERSEDED`）**：配置 = `STRATEGY_PLAN`（必填，不参与执行）+ 可执行体（`IR` 多周期条件树 + 命名状态机 + 动作 + 执行/冷却，或 `CODE` + SDK v2）；每周期独立指标/ATR；只用闭合 bar/as-of；持仓归属开仓规则、平到 0 释放；默认不反手/不叠加/不接管外部（v1 仅 false）；执行 `next_open` 单根窗口、无 TTL；取消旧 pending 双表/旧运行时兼容层 | R-23.1～R-23.8/P-28 |
| **Q19** | 默认副本初始化时机 | 用户创建时 seed；删后不重建 | R-22/P-20 |
| **Q20** | 新建策略入口 | 常用策略（只表单）/ 自定义策略（CodeMirror6 + `PARAM_SCHEMA`）；label 不显示 key；禁止 JSON | R-24/P-29 |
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

### 11.3 数据缺口（不猜具体名单/权重/模板）

| ID | 缺口 | 影响 | 需要谁提供 |
|---|---|---|---|
| D-01 | 散户评分数据源、权重、阈值、更新频率（交易权限/合约价值/保证金/交易时段/波动）；final list **不猜** | **已由 B7.1 落地（不改冻结语义）**：采用硬编码交易所适当性映射 + 20 日日均成交额组内排名，来源元数据随 `liquidity_meta` 返回；不再阻塞 R-21 | 用户 + architect/backend（后续如需外部评分源另立需求） |
| D-02 | 多周期数据覆盖：目标品种在 1m/3m/5m/15m/60m/日线的可用历史与缺口 | **已由 B8-F-02 落地（不改冻结语义）**：rb 15m→3m（2026-05-01～11-17，lookahead 19254 PASS）、rb 60m→15m（6018 PASS）、rb+IF 15m→3m（32808 PASS）均以真实完整数据完成；后续新增品种/区间按同一口径复验 | backend/quant |
| D-03 | 默认副本/常用策略模板的代码内容、参数、名称、常用策略清单 | **已由 B7.2 落地**：`default_strategies.py` 注册 `DEFAULT_TREND_ATR` 模板（code/params_schema/default_params/默认品种/支持周期），常用策略清单经 `GET /api/strategies/templates` 返回；不再阻塞 R-22/R-24 | 用户 + product（如要新增常用模板按新模板 key 追加） |
| D-04 | R-23 多周期规则的数据模型与调度实现细节 | **已关闭（B8-A）**：迁移 `b8a1c2d3e4f5`（`kind/plan/ir` + 四个新表）与 `e8f9a0b1c2d3`（ownership reserved_qty）已落地；代码事实为准 | architect |
| D-05 | Q10～Q13、Q15 对应回测/结算子项口径（Q17 已于 2026-12-01 冻结，移出本缺口） | P-17/P-21/P-22/P-24/P-25 无法升级状态 | 用户 |

> **2026-11-15 B7 注**：D-01/D-03 已落地（硬编码适当性映射 / `DEFAULT_TREND_ATR` 模板），不再是 R-20～R-24 的阻塞；D-02（多周期数据覆盖）与 D-04（R-23 数据模型）仍 OPEN，R-23 未开工。D-05 的历史影响已被 B2/B6 部分关闭（P-17/P-22/P-24/P-25），仅 P-21/Q13 仍 OPEN，本表保留原记录不重写。**2026-12-04：P-21/Q13 已由批次 3（R-11.12）关闭。**
> **2026-11-18 B8-F 注**：D-02 已由 B8-F-02 真实回测落地；D-04 已随 B8-A 关闭。R-23.8 已 VD；R-23 剩余缺口是 LIVE/断线/ownership 扩展场景与前端文案，不再是数据覆盖或数据模型。

---

## 13. delta · 覆盖闭环检查（2026-11-14）

> **性质**：只做 delta 追加。**不改版本号 `v2 FROZEN 2026-11-14`、不重写 §0–§12 既有判定、
> 不改任何 MISSING/PARTIAL/IU 结论**——§13.5 只复核"是否仍成立"，不改状态。
> **快照提示（2026-11-15）**：本节是 2026-11-14 的覆盖闭环快照；B1/B2/B3/B3.5 回写后
> §13.5/§13.9 中 R-11.1/2/4/6、R-17.1/2、P2-01、S-11/U-15/F-80-C/E 的部分结论已过时；
> **B6 回写后 R-11.3/R-11.5/R-17.3 亦已关闭**；**B6.5 后 R-11.7/11.8、R-02 已关闭**；
> **B7 后 R-20/R-21/R-22/R-24 与 R-11.10 已关闭**。（**2026-11-18：R-23 已由 MISSING 升 PARTIAL，见 §7.1.4**）
> **以 §0.4 变更记录与 §6/§7 当前状态为准**；§13.1–§13.4 动作统计仍为 11-14 口径。
> **输入**：`page-actions.md`（313 动作）、`test-coverage.md`（193 条逐行动作 + 120 条仅页面级）、
> 本文件 §6/§7/§8，以及前端/后端代码只读核对（工作区基于 `ca06341`）。
> **本次只改文档**：未改代码/DB/容器，未 commit。
> **口径（明确写出，避免两套算法）**：
> - 动作"有测试" = `test-coverage.md` 判定不属于 `GAP` / `GAP-ERROR` / `GAP-CONFIRM` / `FEATURE-MISSING`；
> - 动作"有需求归属" = 该动作在 `test-coverage.md` 矩阵锚点含 `R/U/S/F` 前缀，或本文件行内显式引用该 ACT；
> - **页面级覆盖（`test-coverage.md §6`）不计入逐动作闭环**，单列，不得用来升级需求状态；
> - 不预设数字、不猜测未验证项；冲突项列入 §13.8。

### 13.1 动作覆盖统计（313 条，按页面）

| 页面前缀 | 动作数 | 逐行动作测试行 | 有测试证据 | GAP 类 | 有需求归属 | 无需求归属 | 仅页面级覆盖 |
|---|---:|---:|---:|---:|---:|---:|---:|
| BT | 51 | 51 | 26 | 25 | 44 | 7 | 0 |
| SYMBOL | 52 | 52 | 39 | 13 | 43 | 9 | 0 |
| STRAT | 16 | 16 | 5 | 11 | 14 | 2 | 0 |
| STRATD | 42 | 42 | 15 | 27 | 36 | 6 | 0 |
| ACCT | 32 | 32 | 27 | 5 | 17 | 15 | 0 |
| SETTLE | 16 | 0 | 0 | 0 | — | — | 16 |
| PROT | 19 | 0 | 0 | 0 | — | — | 19 |
| DASH | 22 | 0 | 0 | 0 | — | — | 22 |
| USERS | 24 | 0 | 0 | 0 | — | — | 24 |
| SHELL / LOGIN / PWD / MARKET / SETUP / NF | 14/6/6/6/6/1 | 0 | 0 | 0 | — | — | 39 |
| **合计** | **313** | **193** | **112** | **81** | **154** | **39** | **120** |

**读数**：逐动作证据只存在于 5 个重点页（193 条）；其余 120 条动作（38.3%）**没有任何逐条测试行**，
只有 `test-coverage.md §6` 的页面级结论。**页面级 E2E-REAL 不等于该页每条动作都被覆盖**。

### 13.2 需求→动作映射（64 个非完成状态行）

统计对象：§6/§7/§8 中全部 `PARTIAL`(14) + `MISSING`(12) + `IMPLEMENTED_UNVERIFIED`(38)。

| 归属形态 | 行数 | 说明 |
|---|---:|---|
| 本文件行内显式写 ACT（`§3`/`§6`/`§7` ACT 列） | 14 | R-11.1/2/4/6/7/8/9/10、R-17.3、R-20～R-24 |
| 仅能由 `test-coverage.md` 矩阵锚点反推 | 22 | R-01/02/03/08/09/12、S-11、F-80-C、U-07/12/13/15、F-08/22/24/25/44/53/102/109、P2-01、W-MA-E |
| **无任何 ACT 归属** | **27** | 见下 |
| 有 ACT 但动作不成立（口径冲突） | 1 | `R-17.2`（D-01） |
| 合计 | 64 | 14 + 22 + 27 + 1 |

**无 ACT 归属的 27 行**：

- MISSING（3）：`R-11.3`（日期范围）、`R-11.5`（摘要压缩）、`R-17.1`（总盈亏金额）
  ——本文件 §3 已写"无 ACT"，属**功能缺失导致无动作**。
- PARTIAL（2）：`R-11.12`（报告字段映射，仅详情 meta 展示，无独立动作）、`F-80-E`（行情闪烁，无动作）。
- IU（22）：`U-01`、`U-09`、`U-14`、`F-11`、`F-23`、`F-31`、`F-32`、`F-63`、`F-70`、`F-77`、
  `F-97`、`F-107`、`F-113`、`P2-02`、`P2-03`、`P2-04`、`P2-08`、`W-MA-A`～`W-MA-D`（4）、`F-80-B`。

**口径冲突 1 行（不计入上面 27 行）**：`R-17.2` 在 §3 写"无 ACT"，但 §7 ACT 列填成
`SETTLE-ACT-04/09`；这两个动作是"记录行选中""详情折叠"，**不是 Tab 动作**，两处必须统一（D-01）。

> 其中多数是**后端/非交互语义**（`P2-02/03/04/08`、`W-MA-A～D`、`F-80-B`、`F-23` SSE 竞态），
> 不应强行绑定动作；但文档必须显式标注"无页面动作（后端/非交互）"，不能留空让人误读为已映射。

### 13.3 动作→需求 / 测试缺口

#### 13.3.1 有逐行动作行但判定 GAP 的 81 条（重点页）

| 页面 | 条数 | 动作 ID |
|---|---:|---|
| BT | 25 | 02/04/06/12/17/18/19/20/21/22/23/24/28/29/30/31/34/35/37/38/40/41/44/47/51 |
| STRATD | 27 | 01/02/03/04/05/06/07/09/12/13/14/15/16/17/18/20/21/23/31/34/36/37/38/39/40/41/42 |
| SYMBOL | 13 | 10/11/12/13/14/15/16/17/18/19/20/21/42 |
| STRAT | 11 | 01/03/04/05/07/08/10/11/13/14/16 |
| ACCT | 5 | 03/04/18/20/32 |

#### 13.3.2 仅页面级、无逐动作证据的页面

| 页面 | 动作数 | 页面级证据上限 | 与需求的关系 |
|---|---:|---|---|
| SETTLE | 16 | `E2E-MOCK`（`backtest_settlement.spec.ts:568`） | R-17.4/5/6 为 IU；R-17.1/2/3 为 MISSING。**16 条动作全部没有逐条测试** |
| PROT | 19 | `E2E-MOCK`（`protective_orders.spec.ts` 仅加载冒烟） | R-12 PARTIAL；列表筛选/改价/OCO/撤销确认无逐条证据 |
| DASH | 22 | `E2E-MOCK` + T1 | U-01/U-07、R-19 部分 |
| USERS | 24 | `E2E-REAL` | S-11 用户删除确认文案已补并 E2E 断言；带账号真实级联删除未单独实测 |
| SHELL | 14 | `E2E-REAL` | 管理端入口隐藏无 E2E |
| LOGIN / PWD / MARKET / NF | 6/6/6/1 | `E2E-REAL` | 基本满足；个别分支未测 |
| SETUP | 6 | `T1-ONLY` | F-107 |

#### 13.3.3 有测试但无需求归属的 39 条

16 条在 `test-coverage.md` 中锚点为 `—`（即清单自身承认没有需求对应）：

- `SYMBOL-ACT-11`～`18`（主图指标多选、指标齿轮、副图下拉/齿轮、参数保存/恢复/取消、画布缩放十字光标）
- `BT-ACT-23/24`（回测 K 线齿轮、副图）
- `ACCT-ACT-20/21`（AppID、行情前置）、`ACCT-ACT-25`～`28`（切换确认/阻断按钮）

另 23 条只有内部批次锚点（`P2-01`/`B-014`/`B-016`/`W-MA-E`/`C17`/`W3-03`）而无需求 ID。
**这些动作目前无法回答"为哪条需求服务"，也无法从需求侧反向验收**（D-02）。

### 13.4 状态→证据（38 个 IU）

**先说结论**：按 §0.2 定义，38 个 IU **全部**缺 T3 / T2-E2E-REAL 证据；下面区分"有较弱证据"与"完全无测试"。

| 类别 | 条数 | 条目 |
|---|---:|---|
| 有 T1 / E2E-MOCK 证据（仍不达 VD） | 14 | U-07、U-12、U-13、U-15、F-08、F-22、F-24、F-25、F-44、F-53、F-102、F-109、P2-01、W-MA-E |
| **无任何对应测试证据** | 24 | R-11.6、R-11.10、U-01、U-09、U-14、F-11、F-23、F-31、F-32、F-63、F-70、F-77、F-97、F-107、F-113、P2-02、P2-03、P2-04、P2-08、W-MA-A、W-MA-B、W-MA-C、W-MA-D、F-80-B |

上表"有证据"中需再打折的（与 §8.3 降级一致，**不因表内锚点升级**）：

- `F-22`/`F-24` 只有 `STRATD-ACT-29` 的 `PARTIAL`（启动被拒），成功启停仍无用例；
- `F-25`/`F-44`/`F-53` 的锚点动作判定全部是 `GAP`/`GAP-CONFIRM`，**实际没有有效用例**；
- `R-11.10` 仅 `instrument_groups.spec.ts` 纯函数（T1）+ `BT-ACT-27` mock，无真实接口三组统计。

因此**真实可判"有证据但不达标"的只有 9 条**：U-07、U-12、U-13、U-15、F-08、F-102、F-109、P2-01、W-MA-E。

### 13.5 12 MISSING / 14 PARTIAL 复核（结论：**全部仍成立**）

> **2026-11-15 注**：本表是 11-14 快照。B1/B2/B3 回写后：R-11.1/2/4/6 已升级 VD；
> R-17.1/2 已升级 VD。**B6 回写后 R-11.3/R-11.5/R-17.3 亦已升级 VD**；
> **B6.5 回写后 R-11.7/11.8、R-02 亦已升级 VD（本表对应“PARTIAL 成立”行已过期，保留为快照）**；
> **B7 回写后 R-20/R-21/R-22/R-24 与 R-11.10 亦已升级 VD（本表 R-21/R-22/R-24 的“MISSING 成立”与 R-20/R-11.10 行已过期，保留为快照）**；
> **2026-11-18 B8 回写：R-23.1～R-23.8 由 `MISSING` 升 `PARTIAL`（本表对应“MISSING 成立/无证据”行已过期，保留快照）；不升级 VD。** S-11/U-15/F-80-C/E 仅缩窄缺口。以 §6/§7/§8 当前状态为准。

复核方式：只读代码 + `test-coverage.md` 现有用例，不运行。

| 条目 | 复核证据（工作区） | 结论 |
|---|---|---|
| R-11.1/2 列表/详情独立 | `router.ts:19` 仍只有 `/backtest`；`BacktestView.vue` 左右分栏 | MISSING 成立 |
| R-11.3 日期范围 | `api/backtest.ts`、`BacktestView.vue` 均无 `start/end/date` | MISSING 成立 |
| R-11.4 成交行→K 线 | `BacktestView.vue` 无 `selectedTrade`/行点击 | MISSING 成立 |
| R-11.5 摘要压缩 | `BacktestView.vue` 仅"指标"卡 + meta，无摘要块 | MISSING 成立 |
| R-17.1 总盈亏金额 | `settlementMetrics.ts`/`SettlementsView.vue` 无 `总盈亏`/`total_pnl` | MISSING 成立 |
| R-17.2 结算两 Tab | `SettlementsView.vue` 无 `n-tabs`/`n-tab-pane` | MISSING 成立 |
| R-17.3 记录总视图 | 仅 `ownerScope.ownerId` 聚合他人；无本人多账号汇总入口 | MISSING 成立 |
| R-21 散户评分 | 前后端均无 `retail_score`/`retail_rank` | MISSING 成立 |
| R-22 默认副本 seed | 前后端均无 seed/默认副本逻辑 | MISSING 成立 |
| R-23 多规则 | 前后端均无 `context_interval`/`trigger_interval`/`adopt_external` | **已实现（2026-11-18 收口：R-23.1/23.5/23.6/23.7/23.8 VD、R-23.2/23.3/23.4 PARTIAL，R-23.3 仅 LIVE 子段 BLOCKED，见 §7.1.4）** |
| R-24 双入口 | `package.json`/`src` 无 `codemirror`；新建弹窗仍 JSON + textarea | MISSING 成立 |
| R-01 编辑器 | `StrategyDetailView.vue:957/964` 仍 `type="textarea"` | PARTIAL 成立 |
| R-02/R-03/R-11.7/11.8 | `scanForm.symbols` 逗号 `n-input`、`scanForm.params/grid` JSON 文本域 | PARTIAL 成立（**B6.5 后 R-02/R-11.7/R-11.8 已升级 VD；R-03 仍 PARTIAL**，见 §0.4/§6/§8.1） |
| R-08 策略侧止损 | 后端有 `update_protective_order`，但 `strategy_sdk.py` 无更新接口 | PARTIAL 成立 |
| R-09 编辑器/运行检查 | 同 R-01 + 无完整沙箱 dry-run | PARTIAL 成立（**2026-12-01 升级为尽量完整 dry-run 方向，见 §0.4 delta；仍未实现**） |
| R-11.9 多周期 | 新建支持多信号周期；扫描仍单 `interval` | PARTIAL 成立 |
| R-11.12 报告映射 | `?? "-"` / `?? 0` 兜底仍在；内置 config 无多周期/换月键 | PARTIAL 成立 |
| R-12 OCO 拖线 | `KLineChart` 拖拽仍只发单腿 payload | PARTIAL 成立（**2026-12-01 口径收口：拖线只改单腿是设计选择、非缺陷，P-05 关闭；见 §8.1 R-12**） |
| R-20 门槛三组 | `instrumentGroups.ts` 仍六档 `liquidity_tier`，无 `NO_GATE` 处理 | PARTIAL 成立 |
| S-11 删除确认 | 账号侧已有 `n-popconfirm`；用户侧 `UsersView.vue` 已补确认文案与真实页面 dialog 断言 | 已关闭（2026-11-26） |
| F-80-C/E | `quote_unavailable` 已实现；`market-flicker.spec.ts` 不存在、无我测 | PARTIAL 成立 |

> 未发现任何一条需要上调或下调。**本次 delta 不改变 §0.3 总览与 §9.2 缺口统计。**
> **2026-12-03 注（批次 2 后）**：本节为 11-14 快照；其中 `R-01 编辑器`、`R-03 参数/结算`、`R-09 编辑器/运行检查` 三行已被批次 2 关闭（R-01/R-03/R-09 → `VERIFIED_DONE`，PASS(SIM)），以 §8.1/§9.1/§9.2 当前值为准。本节仍成立的 PARTIAL 为 R-08/R-11.9/R-11.12/R-12。**2026-12-04：R-11.9/R-11.12 已由批次 3 关闭；2026-12-05：R-08/R-12 已由批次 4 关闭——本节所列 PARTIAL 至此全部关闭，仅作历史快照。**

### 13.6 闭环率

| 指标 | 计算 | 值 |
|---|---|---:|
| 动作级测试覆盖 | 112 / 313 | **35.8%** |
| 动作有需求归属 | 154 / 313 | **49.2%** |
| **动作级闭环（需求归属 ∧ 有测试）** | 94 / 313 | **30.0%** |
| 需求级有 ACT 归属 | 36 / 64 | **56.3%** |
| 需求级显式写在 `current.md` | 14 / 64 | **21.9%** |
| 需求状态→真实链路证据 | 0 / 64 非完成行 | **0%**（IU 定义使然） |
| 页面级上界（含 120 条页面级 E2E-REAL 57 条） | (112+57) / 313 | 54.0%（**不可当动作级**） |

**高风险缺口（按用户可见影响排序）**：

1. **结算整页（R-17）**：16 条动作零逐条测试 + 3 个 MISSING 子项 + 3 个仅 mock 的 IU；
   `SETTLE-ACT-02/11～16` 导入链路（真实文件）从未在真实后端验证。
2. **回测**：功能缺失 2 条（日期、成交定位）导致动作层无法验收；UI 提交（`BT-ACT-38`）、
   表单字段（28～31/34/35/37）、K 线联动（20～24）、错误态（02/04/17/40）共 25 条 GAP。
3. **策略版本与启停**：`STRATD-ACT-04～07/23` 版本切换/预览/删除、`STRAT-ACT-07/08` 启停
   全部零用例；F-22/24/25/53 因此只能 IU。
4. **账号删除确认（S-11）**：`ACCT-ACT-12` 无确认，E2E 还把"无确认"固化成预期。
5. **流动性三组/散户评级（R-20/R-21）**：新冻结需求**零组合证据**（无接口字段、无夹具、无 E2E）。
6. **多周期多规则（R-23）与双入口（R-24）**：零代码、零测试，属需求未开工而非测试缺口。**（11-14 快照：R-24 已由 B7.2 关闭；R-23 已由 B8 实现并在 B8-F 后 3 项 VD/5 项 PARTIAL，2026-11-18。）**

### 13.7 新增 delta 条目（不改冻结版本号；状态与 owner 供主 agent 派发）

| D-ID | 缺口 | 证据/范围 | 严重度 | owner | 下一步（可执行） |
|---|---|---|---|---|---|
| D-01 | 需求→动作映射不全 | 64 非完成行中 27 行无任何 ACT；R-17.2 两处口径冲突 | P1 | product | 逐行补 ACT 或明确写"无页面动作（后端/非交互）"；R-17.2 删掉 `SETTLE-ACT-04/09` 并登记"需新增 Tab 动作" |
| D-02 | 动作无需求归属 | 39 条（16 条锚点 `—`，23 条仅内部批次号） | P2 | product/test | 为每条标注需求 ID 或"无需求（纯展示/工具）"；`SYMBOL-ACT-11～18` 需说明是否属 R-16/R-18/U-15 |
| D-03 | 120 条动作只有页面级覆盖 | SETTLE 16、PROT 19、DASH 22、USERS 24、SHELL 14、LOGIN/PWD/MARKET/SETUP/NF 31 | P1 | test | 至少补 SETTLE/PROT 的逐动作表；未补前不得以"页面级 E2E 通过"声称动作覆盖 |
| D-04 | 81 条逐动作 GAP | BT 25、STRATD 27、SYMBOL 13、STRAT 11、ACCT 5 | P1 | test | 按 `test-coverage.md §8` P1/P2 清单排期；P1 先做 version/instances/delete-confirm/editor |
| D-05 | `page-actions.md` 编号口径自相矛盾 | `BT-ACT-22/23/24` 是 `SYMBOL-ACT-11/12/13` 的复用引用却单独编号，违反 §0"复用不重复编号"；独立动作实为 310 | P2 | product | 统计口径注明"313 = 310 独立 + 3 复用"；或改回引用格式 |
| D-06 | 27 行状态无动作层证据形态（另 1 行口径冲突） | `R-11.3/11.5/17.1`、`R-11.12`、`F-80-E`、`U-01/U-09/U-14/F-11/F-23/F-31/F-32/F-63/F-70/F-77/F-97/F-107/F-113`、`P2-02/03/04/08`、`W-MA-A～D`、`F-80-B`；口径冲突 `R-17.2` | P1 | product | 补"证据形态"列：页面动作 / 后端接口 / 运行态观测；禁止留空 |
| D-07 | 38 IU 中 29 条无有效测试，仅 9 条有弱证据 | 无任何测试 24 条：R-11.6、R-11.10、U-01、U-09、U-14、F-11、F-23、F-31、F-32、F-63、F-70、F-77、F-97、F-107、F-113、P2-02～04/08、W-MA-A～D、F-80-B；仅 GAP 锚点 5 条：F-22、F-24、F-25、F-44、F-53；有弱证据 9 条：U-07、U-12、U-13、U-15、F-08、F-102、F-109、P2-01、W-MA-E（见 §13.4） | P1 | test | 能补 T2-REAL 的补；纯后端的补 pytest 证据并注明；仍无证据的保持 IU，禁止升级 |
| D-08 | 状态口径冲突（需裁决，不猜） | `U-09`/`U-14`/`F-97` 在 `backlog.md` 记 DONE、`F-11` 在 `product.md` 记 PASS，但本矩阵仍为 IU；`F-11` 另有 B-012 运行态证据 | P1 | product | 按 AGENTS #8 以代码/运行证据逐条复核后**单条改判**；未复核前保持 IU 并在 §13.8 登记 |

### 13.8 仍不能确认清单（不猜、不升级）

1. `F-11`：B-012 运行态证据是否覆盖"总览实时动态 SSE 频道"全部验收点——需 test 回看证据目录后确认。
2. `U-09`/`U-14`/`F-97`：`backlog.md` 的 DONE 与本矩阵 IU 冲突，缺逐条证据链接。
3. `R-11.10`/`R-20`：真实 `GET /api/market/instruments` 当前返回的分组字段名与 86 品种计数未落证据
   （`test-coverage.md` 只有 T1 夹具），**不能据此判三组已实现**。
4. `F-80-C/E`：CTP 无行情 + SSE tick 的闪烁组合无任何自动化证据，只有静态推断。**（2026-12-01 更新：E 已由 `market-flicker.spec.ts` 2 passed 补证为 VD；C 已转 `EXEMPT`，见 §8.4）**
5. `W-MA-A～D`：只有后端定向 pytest 与 Vitest，真实双账号 retained 行为属 B-017，仍 OPEN/BLOCKED。
6. `SETTLE-ACT-11～16`：真实结算文件导入只做过 pytest，浏览器侧真实文件/编码（GBK/UTF-8）未验。
7. `BT-ACT-38`：UI"提交回测"按钮从未被真实点击过（`backtest.spec.ts` 用 `page.request.post` 绕过）。
8. `ACCT-ACT-20/21`、`SYMBOL-ACT-11～18`：是否属需求范围未定，需 product 与用户确认后再决定补测试或标"无需求"。

> **2026-11-22 注**：上列第 1/2 条已解除——`F-11`/`F-97` 已由 `20261122/f-iu` 真实浏览器/pytest 升 VD，`U-09`/`U-14` 已由 `20261122/ui-iu` 真实 E2E 升 VD；`R-20/R-21` 已由 B7.1 真实 86 品种证据关闭（第 3 条历史快照）。第 5/6/7/8 条仍为历史快照，最新状态以 §0.4/§8/§9.2 为准。

### 13.9 浏览器闭环发现（2026-11-14，delta）

> **2026-11-15 注**：下列 1/2/3/4/5/6/7 中，回测列表/详情分离、时间年份、成交行定位、头部按钮、
> 分时图空白、账号删除确认、结算两 Tab/总盈亏已由 B1/B2/B3 关闭或部分关闭；
> **回测日期范围（R-11.3）、摘要压缩（R-11.5）、结算总视图（R-17.3）已由 B6 关闭**；
> 本文列出的 7 项均已闭环，见 §0.4。

真实浏览器走查新增用户可见 FAIL：

1. 回测任务列表/详情仍同页，URL 不变。
2. 回测时间只显示 `MM-DD HH:mm`，无年份。
3. 交易明细行无点击/无定位 K 线；K 线买卖点无标记定位。
4. 回测详情头部按钮纵向堆叠；长 universe 挤压右侧。
5. 分时图容器 694×460 但 canvas/svg=0，整块空白，无空态提示。
6. 账号删除无确认；查看他人 owner 仍可编辑/删除并实际成功（高风险）。
7. 结算无总盈亏金额/无两 Tab。

对应：R-11.1～R-11.5、R-17.1/R-17.2、S-11、U-15、F-80-C/E，另新增 owner 只读写操作缺口（D-09）。

## 12. 唯一真相声明

- 本文件是**需求状态的唯一活矩阵**：§0 统计、§6/§7/§7.1 子项、§9 缺口为准；`product.md`/`backlog.md`
  中的进度摘要与本文冲突时，以本文为准（主 agent 同步）。
- **实际行为**只以代码、运行结果、测试证据为准；`page-actions.md` / `test-coverage.md`
  是证据输入，不定义需求状态；git 历史/backend/data/acceptance 是历史验收记录，**不回写**本矩阵；
  `docs/features/*.md` 只描述现状，不标需求 DONE/PARTIAL。
- **冻结状态**：`v2 FROZEN 2026-11-14`；此后只做 delta（新 ID/新版本），不重写全量矩阵，
  不恢复旧版候选口径。
- **§13 为 2026-11-14 delta**：追加覆盖闭环统计与待办 `D-01`～`D-08`，
  **不改变 §0.3 总览、§6/§7 子项状态与 §9.2 缺口统计**；§13 的统计口径以 §13 开头声明为准。
- **2026-11-15 B1/B2/B3/B3.5 delta**：按 `8231f88`/`cc7f3c8`/`c5d4fc5` 与
  `backend/data/acceptance/20261114/{b1,b2,b2-retest}`、`20261115/b3c-http` 证据，
  更新 §0.3/§2/§3/§4/§5/§6/§7/§8/§9/§10；**§13 仍是 11-14 快照，冲突以 §0.4 与 §6/§7 为准**。
- **2026-11-15 B6.5 delta**：按 `a69e281` 与 `backend/data/acceptance/20261115/b65` 证据，更新 §0.3/§2/§3/§4/§5/§6/§8/§9/§10/§12；R-11.7/11.8、R-02 → `VERIFIED_DONE`，R-03 保持 `PARTIAL`，R-11.9 保持 `PARTIAL`（多周期扫描留 B8/R-23）。
- **2026-11-15 B7 delta**：按 `6411535`/`02f9bf9` 与 `backend/data/acceptance/20261115/{b71-real,b72,b71}` 证据，更新 §0.3/§0.4/§2/§3/§4/§5/§6/§7/§7.1/§8/§9/§10/§11.3/§12 与 `backlog.md §4/§7A`、`docs/features/strategies.md`；**R-20/R-21/R-22/R-24 与 R-11.10 → `VERIFIED_DONE`，R-23 仍 `MISSING`**。R-21 stale 真实数据分支未验、散户 UNKNOWN 无可见徽标，记录为非阻塞口径差；B7.2 迁移 `b7d2e3f4a5b6` 已在主库执行。**未改冻结版本号；未改代码/DB/容器；未 commit。**
- **2026-11-15 B8/R-23 拆分 delta**：依据 `docs/features/strategy-ir-and-runtime.md` 与用户 2026-11-15 指令，**R-23 拆为 R-23.1～R-23.8（父项与 8 子项均 `MISSING`，计划 B8-A～E）**，配置形态改为 `STRATEGY_PLAN + Strategy IR v1 / CODE`，旧 `context→trigger` 标 `SUPERSEDED`；更新 §0.3/§0.4/§1/§3/§4/§6/§7/§7.1.4/§8/§9/§10/§11.3/§12 与原 b8 规格（已收口，永久口径见 `docs/features/strategies.md`）、`docs/backlog.md §1.2`、`docs/features/{strategies,backtest,market}.md` 顶部引用。统计：叶子 121→128、MISSING 1→8；**未升级任何子项，未改代码/DB/容器，未 commit。**
- **2026-11-18 B8-F 证据收口 delta**：按 `backend/data/acceptance/20261118/b8f`（F-01 API 负路径/expand、F-02 `15m→3m`/`60m→15m`/rb+IF 回测、F-03 LEGACY 拒绝/首实例/真实浏览器、F-04 LIVE 422）与 `20261118/{c5-open-final,c5-day-final,intraday-accounts}`：**R-23.1/R-23.7/R-23.8 → `VERIFIED_DONE`；R-23.2/23.3/23.4/23.5/23.6 保持 `PARTIAL`；R-25 → `IMPLEMENTED_UNVERIFIED`**。更新 §0.3/§0.4/§3/§4.4/§5.4/§6/§7/§7.1.4/§8.1/§8.4/§9/§10/§11.3/§12 与 `backlog.md §1.2`、`docs/features/{strategies,strategy-ir-and-runtime,backtest,market,market-symbol,system-data-strategy,accounts}.md`、`docs/agents/product.md`。**未改代码；未 commit。**
- **2026-11-18 行情批量/K线性能 delta**：按 `75e73a1`/`4a530e5`/`4b3583f` 与 `20261118/{market-back-lag,market-click-block,close-1500}` 证据，记录 F-80 的 `md.quotes.batch` 单频道、前端 250ms 合并、K 线 1500/750/3000 窗口、`closed`/MANUAL_VIEW；**不新增叶子、不改 §0.3 统计**；真实盘中高频 tick 记 BLOCKED，返回瞬间长任务 P2-15/P-32 OPEN。**未改代码；未 commit。**
- **2026-11-18 R-25/R-23.6 收口 + R-23.2/R-23.5 证据补强 delta**：按已提交 `e1108e2`（R-25 前端）+ 真实浏览器 E2E 2 passed、Vitest 25（`strategy_ir`/`strategy_detail`）、真实浏览器 `strategy_ir_detail`（`开多（按风险）`/无 `undefined`）、后端 `TestMultiRuleGapRecovery` 3 用例与 `TestRealBwrapSecurityInjection` 5 用例：**R-25、R-23.6 → `VERIFIED_DONE`（P-30/P-31 关闭）；R-23.2/R-23.5 保持 `PARTIAL`（仅补证据）；R-23.3 → `BLOCKED`（LIVE 需用户书面决定）**。父项 R-23 仍 `PARTIAL`。统计 VD 76 / PARTIAL 13 / IU 35 / SUPERSEDED 3 / BLOCKED 2 / 合计 129。（**后经口径纠正：R-23.3 整项改回 `PARTIAL`，当前统计 VD 76 / PARTIAL 14 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1，见下条**）**本轮未提交代码/测试；工作区未提交文件见回报（`frontend/tests/{e2e/accounts,e2e/strategy_ir_detail,e2e/strategy_wizard_create,strategy_detail,strategy_ir}.spec.ts`、`frontend/src/{lib/strategy_ir.ts,views/StrategyDetailView.vue}`、`backend/tests/application/{test_strategy_ir_runtime,test_strategy_live_runtime}.py`）。**
- **2026-11-18 R-23.3 状态口径纠正**：R-23.3 的 SIM 段执行语义（`next_open` 成交、单根窗口、无 TTL、UNKNOWN 撤单/取消）与 tick 压测均 PASS，仅 LIVE 子段因用户未启用 `live_execution_capability`、无真实实盘环境而不可执行（`b8f/f04` 422）。**整项由 `BLOCKED` 纠正为 `PARTIAL`**，证据注明 **LIVE BLOCKED**；不因单一外部子条件把整项记 BLOCKED，也不得宣称实盘 `next_open` 已验证。统计 **VD 76 / PARTIAL 14 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129**。更新 §0.3/§0.4/§3/§5.4/§7.1.4/§8.1/§9/§10/§12、`requirements/README.md`、`docs/features/{strategies,backtest,strategy-ir-and-runtime,market}.md`、`docs/backlog.md §1.2/§4`、`docs/agents/product.md`。**只改文档；未 commit。**
- **2026-11-18 夜盘性能 + R-23.5 T3 总线 delta**：按 `backend/data/acceptance/20261118/night-live`（真实夜盘 21:36–21:41）与 `backend/tests/processes/test_strategy_live_core.py::TestRealBwrapZeroTradeOrderBus`（4 passed，真实 bwrap + 生产 supervisor + 总线替身零发布）：**P2-16 → PASS/关闭**；**R-23.5 → `VERIFIED_DONE`**（VD 76→77、PARTIAL 14→13）；**R-23.4 保持 `PARTIAL`**（318 夜盘窗口无持仓/无第二 active 账号，未造仓/未下单）。父项 R-23 仍 `PARTIAL`；R-23.2/23.3/23.4 仍 PARTIAL（R-23.3 仅 LIVE 子段 BLOCKED）。**当前统计：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129。** 更新 §0.3/§0.4/§3/§5.4/§7.1.4/§8.1/§8.4/§9/§10/§12 与 `requirements/README.md`、`docs/features/{strategies,strategy-ir-and-runtime,market,market-symbol}.md`、`docs/backlog.md §1.2/§2/§4`、`docs/agents/product.md`。**本轮只改文档；R-23.5 测试文件仍工作区未提交；未 commit。**
- **2026-11-19 E2E 隔离落地 delta**：`run_e2e.sh` 改走 `profile=e2e` 隔离栈（`autotrade_test` + `autotrade_e2e` 前缀 + `api_dashboard_e2e`/`frontend_e2e`/`api_e2e`，无宿主端口、不启动交易网关），生产服务/前缀不参与；验证 `app.spec + market_responsive` 14 passed、测试库/临时数据已清理、生产容器未动；账本 `backlog.md G-05 DONE`。**不新增/升级任何需求叶子，不改 §0.3 统计**。
- **2026-11-20 R-23.4 T3 + soak + E2E 双 lane 实跑 delta**：按 `backend/data/acceptance/20261120/{r234-limited,r234-external,keepalive-soak-real,worker-soak-real}` 与提交 `ce550b6`/`227ab1d`/`9266aee`：**R-23.4 手工平到 0、外部持仓不接管 T3 PASS，但换月 T1 发现 CLOSE 合约/价格/回填问题（修复仅 `git stash@{0}`）、账号隔离 BLOCKED，R-23.4 保持 `PARTIAL`（不假 VD）**；**R-23.2 真实网络断线 BLOCKED，保持 `PARTIAL`**；两个长稳 soak PASS（keepalive DOM −0.02%/listeners 0%/ES 恒 1/静置 heap +3.69%/长任务仅 warmup 74ms；worker nodeGrowth −0.07%/listenerGrowth 0/heap +7.5%/worker 响应比 1/长任务 1×70ms/failures=[]）；E2E 双 lane 已落地且真实行情 lane `market_quotes` **5 passed**；显示修复（分时分钟聚合/列表跨日/sparkline/tooltip/卡片对齐）已提交。**统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129。** 更新 §0.3/§0.4/§6/§7.1.4/§8.4/§9.2/§10/§12 与 `backlog.md §1.2/§2/§6`、`docs/features/{strategy-ir-and-runtime,market,market-symbol,inventory}.md`、`docs/agents/{product,test}.md`。**本轮只改文档；换月修复当时在 stash 未提交（该补丁已于 2026-11-21 重放并提交 `8a1c39a`）；未 commit。**
- **2026-11-21 换月落地 delta**：按提交 `46e2bdf`（后端 RollPolicy/RollPlan/回测/检测/执行/API）、`258154f`（前端 `/rolls`）、`8a1c39a`（换月后 CLOSE 按 ownership 合约报单；原 `git stash@{0}` 已重放并 drop）：**换月从「stash 未提交」更新为「已实现 + 已部署 SIM」**（主库迁移 `c7d8e9f0a1b2`；R1 2493 passed、MIG 57、`vue-tsc`、rolls E2E 5 passed；SIM dry-run 409 `OLD_CONTRACT_NO_POSITION` 无 roll_plans/orders/positions 副作用）。**R-23.4 仍 `PARTIAL`**：换月真实 T3 未验（W-RC-R20～R28 待交易时段）、成本模型未完成、前端保护单/策略/持仓联动标记未完成、账号隔离 BLOCKED。**统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129。** 更新 §0.3/§0.4/§3/§7.1.4/§8.1/§9.2/§10 与 `backlog.md §1.2`、`docs/agents/product.md`。**只改文档；未改代码；未 commit。**
- **2026-11-21 成本模型离线 + 换月 H delta**：按 `docs/features/system-trading.md`「自动移仓（RollPlan）」「交易成本模型（CostProfile）」（原设计页已删除）：成本模型离线批次 **A1/B1/B2/A2/C1/C2/D 完成**（seed 86 全品种（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似）、`effective_from=2020-01-01`；R1 2678 passed、MIG 72、成本配置页 E2E 10、回测成本 E2E 4、`vue-tsc` 通过）；**成本 E 真实结算单校准/T3（W-RC-C17）未做（仍缺真实结算单与合约级精确费率）**。换月 **F/G/G3/H 完成**（H 含 `/rolls` 与保护单/策略/持仓/回测详情联动标记）；**换月真实 T3（W-RC-R20～R28）待交易时段**。**R-23.4 保持 `PARTIAL`，不新增/冻结需求号，不把离线批次完成当 T3；统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129。** 更新 §0.4/§7.1.4/§8.1/§9.2/§10/§12 与 `backlog.md §1.2/§1.3/§1.4`、`docs/agents/product.md`。**换月 T3/成本校准/W-MA-F 待真实环境项集中 `backlog.md §1.4`；R-23.4 仍 `PARTIAL`。只改文档；未 commit。**
- **2026-11-22 CTP 行情/bar/选源/保护单回退 delta**：按永久口径（`system-trading.md`「CTP bar / 策略选源 / 保护单回退」、`inventory.md §8.8`）与 **CTP-A～E 代码完成**：CTP bar 源频道（`md.bar.ctp.*`）/MD 健康键、canonical 仲裁与 Parquet `source`（只补缺不覆盖）、LIVE 策略 CTP 优先 + TQ 回退 `bar_source`、无 bar 暂停、保护单 MD/TD 独立健康 + TQ≤5s reduce-only、前端来源徽标。门禁 **R1 2814 / MIG 77 / CTP-E E2E 6 / `vue-tsc`**；**R0 未跑**。**未做**：真实 CTP T3、断线恢复、标准仿真交易时段联调（AC-CTP-17）。**F-80 扩展，不新增叶子、不升级未验需求（F-80-B 仍 IU、F-80-C/E 仍 PARTIAL）；统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129。** 口径：SimNow 仿真 bar `canonical_eligible=false` 不落正式历史（7x24 仅调试）、生产历史 真实 CTP>TQ>TDX、不做交易资格表（无资格品种行情 CTP 优先/TQ 回退，下单由券商/CTP 拒绝）。真实环境项见 `backlog.md B-019`/`§1.4 T3-CTP`；设计页已删除。更新 §0.3/§0.4/§1/§8.4/§9.2/§12 与 `docs/backlog.md`、`docs/agents/product.md`。**只改文档；未 commit。**
- **2026-11-22 旧回测任务清理 + equity 回退移除 delta**：按用户 2026-11-22 事实，**C09 旧回测任务数据已删除**（`backtest_runs`/trades/Parquet/Redis，不保留 410/归档）；`/api/backtest/runs/{id}/equity` 去掉从 `report.equity_curve` 回退旧任务的分支，**只读 Parquet**，定向 **43 passed**。**不新增/升级需求叶子**（属 R-23.7 旧数据退役清理），**统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129**；**C09 完成 ≠ 成本 RC-E/C17 真实结算单校准/T3（仍 OPEN）**。**B/C 类 E2E**：三网关隔离栈（`trade_gateway_e2e`/`md_gateway_e2e`/`strategy_core_e2e`）评估高成本 **暂不建**，继续 T1/回放 + 真实 lane；**离线/隔离 E2E 不记为真实 CTP 验收**。更新 §0.4/§12 与 `backlog.md §1.4/§6`、`docs/agents/{product,test}.md`。**只改文档；未 commit。**
- **2026-11-22 UI 类 IU 二次离线补证 delta**：按 `backend/data/acceptance/20261122/ui-iu2/` 与真实浏览器 + 真实后端 E2E（隔离 lane，**5 passed**；仅交易类（下单/平仓）与 start 请求被截获防真实成交，其余真实后端业务接口）：**P2-02、F-23、F-24 → `VERIFIED_DONE`**，P-27 随之全部关闭。**U-15 保持 IU**：代码复核 540px 留白无复现路径、540 从未被断言，≤760 侧栏固定属 F-46/F-51 DEFERRED、不属 U-15；**P-08 建议 `SUPERSEDED`**，540/760 截图缺口仍在。**当前统计：VD 90 / PARTIAL 13 / IU 22 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129。** 更新 §0.3/§0.4/§8.2/§8.3/§8.4/§9.1/§9.2/§10/§11.2/§12 与 `docs/backlog.md §1.4/§2/§6`、`docs/agents/product.md`。**只改文档；未 commit。**
- **2026-11-22 UI 类 IU 离线补证 delta**：按 `backend/data/acceptance/20261122/ui-iu/`（`README.md`、`run.log`、12 张截图）与新增 `frontend/tests/e2e/ui_acceptance_offline.spec.ts`（隔离 lane 真实浏览器 + 真实后端、无业务接口 mock；**5 passed**；U-09 修复后定向 **1 passed**）：**R-17.4/17.5/17.6、F-22、F-25、F-53、U-09、U-12、U-13、U-14 → `VERIFIED_DONE`**，R-17 整项升 VD。**真实环境项不升**：U-01/U-07、P2-02/P2-03/P2-04/P2-08、F-23/F-24 保持 IU；**U-15 仍待 product 复核**。**U-09 缺陷记录关闭**（`lib/protective.ts` `fmtPrice`/`fmtQuantity` + `ProtectiveOrdersView.vue` 修复；首轮 `test.fail` 取证已在 `run.log`）。**当时统计（已被 2026-11-22 二次补证覆盖）：VD 87 / PARTIAL 13 / IU 25 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129。** 更新 §0.3/§0.4/§7/§8.2/§8.3/§9.1/§9.2/§10/§12 与 `docs/backlog.md §3/§4.1/§7A`、`docs/agents/product.md`。**只改文档；未 commit。**
- 本文件只做文档重整；`page-actions.md` / `test-coverage.md` 为未提交证据输入，
  合入时需一并提交，避免 ACT ID 悬空。
- **2026-11-22 U-15 + 剩余 F 类 IU 离线补证 delta**：按 `backend/data/acceptance/20261122/u15-layout/`（540/760 × 有数据 K 线/分时/空态，6 张截图 + 断言）与 `20261122/f-iu/`（pytest 157/38/34、Vitest 127/12、真实浏览器 F-70/F-97），新增 `frontend/tests/e2e/symbol_layout_breakpoints.spec.ts`、`ui_regression_offline.spec.ts` 并重命名 E2E 代号文件：**U-15 → `VERIFIED_DONE`**（P-08 540px 留白无复现路径 → `SUPERSEDED`）；**F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-97/F-102/F-107/F-109/F-113 → `VERIFIED_DONE`**（12 条）；**F-77 → `SUPERSEDED`**（被 R-17.5 取代）。**统计：VD 90→103 / PARTIAL 13 / IU 22→8 / MISSING 0 / SUPERSEDED 3→4 / BLOCKED 1（仅 W-MA-F）/ 合计 129。** 剩余 IU 8 条为真实环境项（U-01/U-07、P2-03/P2-04/P2-08、W-MA-A/B/C/D、F-80-B）+ W-MA-E（E2E-MOCK，唯一例外）。更新 §0.3/§0.4/§8.2/§8.3/§9.1/§9.2/§11.2/§12 与 `docs/backlog.md`、`docs/agents/product.md`。**只改文档；未 commit。**
- **2026-11-22 W-MA-E 真实后端补证 delta**：按 `backend/data/acceptance/20261122/wma-e/`（`summary.md` 与三段 log）：`accounts_retained.spec.ts`/`accounts_switch_retained.spec.ts` 删除账号域 mock，改隔离栈 `autotrade_test` 真实后端 + 独立 WMAE owner + 真实 DB 夹具（ACTIVE/RETAINED/IDLE/TARGET、四类敞口、RUNNING 实例、第二 owner）；定向 **5 passed**、受影响 **29 passed**、全量隔离 **191 passed / 3 skipped / 0 failed**。**W-MA-E → `VERIFIED_DONE`**。**不升级真实环境项**：W-MA-A/B/C/D（真实双账号 CTP md/柜台持仓 `positions_available=false` 降级已显式断言）、W-MA-F（带仓 retained）保持原状态。**统计：VD 103→104、IU 8→7**，PARTIAL 13 / MISSING 0 / SUPERSEDED 4 / BLOCKED 1 / 合计 129 不变；剩余 IU 7 条全部为真实环境项（U-01/U-07、P2-03/P2-04/P2-08、W-MA-A/B/C/D、F-80-B）。更新 §0.3/§0.4/§8.4/§9.2/§12 与 `backlog.md §1.4`、`test-coverage.md §5`、`docs/agents/product.md`。**只改文档；未 commit。**
- **2026-12-01 Phase 0 盘点 + R-26/口径 delta**：按用户 2026-12-01 确认，新增 **R-26 交易工作台**（`MISSING`，叶子 129→130）；**R-12 口径收口**（OCO 成组改价走表单 `PATCH /oco/{group}`，K 线拖线只改单腿、不新增成组拖线，P-05 关闭，R-12 暂不虚升 VD）；**R-09 纳入最小沙箱 dry-run**（保持 `PARTIAL`）；**R-11.9 确认为多信号周期 + 单执行周期、线性候选、不并行持仓、运行时单一 ownership**（保持 `PARTIAL`）；**F-80-C 转 `EXEMPT`**（用户决定跳过 LIVE 无行情 UI，不冒充真实 T3，证据 `20261119/f80c-1635` 保留）。统计：**VD 117 / PARTIAL 7 / MISSING 1 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130**。更新 §0.2/§0.3/§0.4/§1/§2/§6/§8.1/§8.4/§9.1/§9.2/§11.1/§11.2/§12 与 `requirements/README.md`、`docs/backlog.md §1.4/§1.8/§6`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。**
- **2026-12-02 R-26 批次 1 完成 delta**：依据前端 `vue-tsc -b` 通过、全量 Vitest **99 files/1012 tests**、定向 E2E `trading_desk*.spec.ts` **9 passed**、后端 `r0f` **3901 passed（302s）**，reviewer 第二轮严重项（跨日默认区间）已修复：**R-26 交易工作台 `MISSING` → `VERIFIED_DONE`（PASS(SIM)）**。交付工作台五 Tab/分页/筛选/K 线抽屉（默认 60m，尾项改为 `day` 并与详情共享、同 bar 聚合）/行详情/保护单唯一入口/UTC ISO/跨日重置；旧 `/trading`、`/protective-orders` 已 404、HomeView/ProtectiveOrdersView/OpenOrdersCard 删除、旧测试迁移。统计：**VD 118 / PARTIAL 7 / MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130**，缺口合计 8→7。F-116/F-117 见下行尾项 delta；R-12/R-09/R-11.9 等不变。更新 §0.3/§0.4/§2/§8.1/§9.2/§12 与 `docs/backlog.md §1.8`、`docs/agents/product.md`。
- **2026-12-02 R-26 批次 1 尾项完成 delta**：依据后端保护单定向 **50 passed**、`r0f` **3912 passed（332s）**、前端 `vue-tsc -b` **0 error**、全量 Vitest **100 files/1032 tests**、定向 E2E **25 passed**（drawer 4 + protective/workflow 21，分两次运行），reviewer 通过（无严重，周期 fallback/可用集合一般项已修）：**R-26 保持 `VERIFIED_DONE`（PASS(SIM)）**；**F-116 → CLOSED**（`GET /api/protective-orders` 新增 `kind`，列表/total/统计下推 SQL 服务端过滤，前端删“类型筛选作用于当前页”文案）、**F-117 → CLOSED**（列表支持 `oco_group`，点击 OCO 入口按组读取完整腿，跨页组可改价；非恰好 2 条 ARMED、止损/止盈非各一、含策略或旧 trailing、存在不可编辑腿时 fail-closed，不提交半组；`PATCH /oco/{group}` 未变）。K 线周期默认由 60m 改为 **`day`**，详情页与抽屉共享 `ats.market.interval.v1`（含 4h、无存储/异常/非法值降级 day、打开/切成交不重置、双向联动、不写 URL/history）。**UI 审：有条件通过，0 P0/P1；5 条 P2 仅记录不阻塞**（**已被同日「R-26 UI 真实截图复审 delta」覆盖：初次 4 条 P1 已修、复验 0 P0/P1；下列为当时离线记录**）（见 `backlog.md §1.8` R26-UI-01～05）。统计不变：**VD 118 / PARTIAL 7 / MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130**。更新 §0.3/§0.4/§2/§8.1/§9.2/§12 与 `backlog.md §1.8/§7`、`docs/features/{dashboard,protective-orders}.md`、`requirements/README.md`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。**
- **2026-12-02 R-26 UI 真实截图复审 delta**：依据 `scripts/test/ui_audit.sh` 产出 `backend/data/acceptance/20261202/r26-batch1-ui/`（gitignored，7 张 PNG + `README.md`；Chromium 1440×900 / 760×900，fixture 改约 120 根日线）：**初次 4 条 P1**——保护单统计“已平仓/失败/0”复用涨跌色、OCO 当前值裁切、5 根 fixture 下 K 线主副图误读、760 抽屉不显示成交列表；**frontend 修复后复验 0 P0/P1，真实 Chromium 截图复审通过**。残余 5 条 P2 仅记录（OCO 输入无千分位、主操作按钮青绿色与基线文字不一致待以 theme 为准、风险度绿色标记语义、买卖点密度、日线 bar 标题含 `00:00:00`）。**R-26 保持 `VERIFIED_DONE`（PASS(SIM)），统计不变：VD 118 / PARTIAL 7 / MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130。** 更新 §8.1/§9.2 与 `backlog.md §1.8`、`docs/features/{dashboard,protective-orders}.md`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。**
- **2026-12-03 批次 2（策略编辑器 R-01/R-03/R-09）delta**：依据 `r0f` 3994 passed、`vue-tsc` 0 error、Vitest 102 files/1056 tests、定向 E2E 7 passed（`strategy_editor`+`strategy_editor_dry_run`）、真实部署栈 API→`strategy_validation` dry-run 200 PASS、reviewer 通过（2 严重已修；`VALIDATION_REDIS_URL` 设计回退表述已于 2026-12-03 统一为必填 fail-closed，`B2-DOC-P2 CLOSED`）、7 张截图复审 0 P0/P1：**R-01/R-03/R-09 → `VERIFIED_DONE`（PASS(SIM)，不要求真实 T3）**。交付 CodeMirror 源码/历史预览、参数四类结构化、运行检查面板、分层 dry-run（真实 bwrap + fake broker + 零副作用 + fail-closed）、保存/启动门禁；`strategy_validation` 独立、无 DB/CTP、不读 `.env`、只挂 backend、validation ACL 不能访问 trade key、API 不加 cap；旧 `/validate`、旧 textarea/`schemaText` 删除。**统计：VD 118→121、PARTIAL 7→4**，MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130 不变；缺口 7→4。更新 §0.3/§0.4/§8.1/§9.1/§9.2/§13.5 与 `backlog.md §4/§4.1/§1.9`、`docs/features/strategies.md`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。**
- **2026-12-04 批次 3（回测多周期 R-11.9/R-11.12）delta**：依据 `r0f` **4080 passed**、`vue-tsc -b` 0 error、全量 Vitest **103 files/1076 tests**、定向 E2E `backtest_multitimeframe_scan` **3 passed** + 旧回测相关 **16 passed**（`backtest` 2 + `backtest_scan_permission`/`backtest_settlement`/`backtest_cost`/`backtest_strategy_switch` 14）、A0 对拍门 PASS（`202612/batch3/a0/`）、A1/A2/A2b/A3/A4 各自 PASS 且 **A0 六域零漂移 + 单一实现门禁**、UI 真实截图复审通过（`20261203/batch3-backtest/`）、reviewer 通过（2 严重已修）：**R-11.9、R-11.12 → `VERIFIED_DONE`（PASS(SIM)，回测离线批次，不要求真实 CTP T3）**。R-11.9 交付扫描多信号周期（1–4）× 参数网格 × 单执行周期，`execution_interval` 真实参与成交，候选线性串行、不并行持仓、同输入可复现，`signal<execution` 422 fail-closed，单候选失败 `failures/partial`、0 成功 422；旧 `interval`/`grid_scan`/前端 `lib/backtest_scan.ts`/假执行周期控件删除。R-11.12 交付三路报告周期 meta（`*_applicable`）+ 换月三态；内置由 `interval_minutes` 推导、用户/IR 真实值；旧报告缺字段前端「不适用（历史任务未记录）」。**统计：VD 121→123、PARTIAL 4→2**，MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130；缺口 4→2。残余一般项：`SCAN_SIGNAL_INTERVAL_INVALID` 未在设计页 §5.3 列出，待 architect 回写（不阻塞 VD）。更新 §0.3/§0.4/§3/§4.1/§5.2/§5.4/§6/§8.1/§9.1/§9.2/§12 与 `docs/features/backtest.md`、`docs/backlog.md`、`docs/agents/product.md`。**只改文档；未改代码/测试；未 commit。**
- **2026-12-05 批次 4（保护单 R-08/R-12）+ 批次 5（F-80-C 豁免/收口清理）delta**：依据批次 4 `r0f` **4274 passed/0 failed/0 error**、定向 **192 passed**、`vue-tsc` 0 error、受影响 E2E **31 passed**、E12-4-05 **真实测试 PG 集成（进程内 `LiveCodeWorker` 真跑 `on_bar`→生产父进程→真实 service/PG→触发价/数量落库+审计+人工 409）+ 真实浏览器 E2E（mock API）**（`backend/data/acceptance/202612/batch4/`、`20261205/e12-4-05-strategy-protective-sim/`），以及批次 5 `r0` **4388 passed（含迁移）**、全量隔离 E2E **228 passed/0 failed/3 skipped**、`vue-tsc` 0、F-80-C EXEMPT 完整、旧入口/架构检查通过（`backend/data/acceptance/202612/batch5/`）：**R-08/R-12 由 `PARTIAL` 升 `VERIFIED_DONE`（PASS(SIM)）**，R-08 交付 SDK v2 `ctx.update_protective` 声明动作 + 父进程专用更新服务（本实例 ARMED、定位唯一、数量 ≤ 父单剩余、审计/幂等/失败可观测、删除 `allow_strategy_managed` 旁路、dry-run no-op 零副作用），R-12 交付 OCO 成组表单改价 + K 线单腿拖线 + 抽屉只读的唯一入口页面级 E2E 网络断言。**统计：VD 123→125、PARTIAL 2→0**，MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130；**需求级缺口 2→0**。**不宣称真实 T3**：E12-4-05 唯一外部替身为 CTP 持仓快照 + 前端 mock API，真实柜台触发/成交联动未做（用户 PASS(SIM) 口径，登记 `backlog.md §1.4`）；**E12-5-05 已执行：执行计划与批次 4/5 设计页已于提交后删除（见 git 历史）。** 同步 §0.3/§0.4（delta 记录）/§8/§8.1/§9.1/§9.2 与 `docs/agents/{product,backend,test}.md`、`docs/backlog.md`；执行计划已按生命周期归档（见 git 历史）。**只改文档；未改代码/测试；未 commit。**
- **未改代码/DB/容器，未 commit**。
