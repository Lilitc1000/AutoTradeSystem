# 需求实现矩阵 v2（五层模型 · 唯一活矩阵）

> **版本**：`v2-active`（2026-11-14）。历史版本只存在于 git 提交历史，不另立活文档。
> **唯一真相**：需求状态只以本文件为准；实际行为以代码/运行/测试为准；
> `page-actions.md`、`test-coverage.md`、`inventory.md`、`baseline-findings.md`
> 只作为证据输入，不反向定义需求状态；baseline 历史不回写。
> **证据输入**：`docs/features/requirements/page-actions.md`（页面/动作静态审计，313 条 ACT）、
> `docs/features/requirements/test-coverage.md`（动作→测试覆盖，25 E2E/57 Vitest）。两者均未提交，
> 本文件只引用其章节号与 ACT ID，**不复制成平行真相**。
> **判定以代码与可复核证据为准**（AGENTS #8）；历史文档 DONE 不作为状态来源。
> **本次只改文档**：未改代码/DB/容器，未 commit。

## 0. v2 结构与判定规则

### 0.1 五层模型

| 层 | 回答的问题 | 本文位置 | 真相源 |
|---|---|---|---|
| L1 需求源 | 用户到底要什么、哪版口径 | §1 | `backlog.md §3/§4`、`inventory.md §六`、`product.md` 用户偏好、本轮用户原话 |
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

**v2 三条硬规则**：

1. **旧 DONE 不继承**：每条按代码与证据重判；本轮回测/结算条目**只允许** `PARTIAL` /
   `IMPLEMENTED_UNVERIFIED` / `MISSING`，不得因文档旧 DONE 保留 `VERIFIED_DONE`。
2. **E2E-MOCK 上限为 `IMPLEMENTED_UNVERIFIED`**：`page.route` mock 只能证明前端分支，
   不能证明后端字段契约（coverage §9.5）。既有判定中依赖 `strategies.spec.ts` 的 5 条因此降级。
3. **无独立证据不合并**：一个需求行内混有已实现子项与缺失子项时，必须拆子项（本轮 R-11/R-17）。

**证据等级**：`T3` 真实链路/真实行情/真机验收；`T2-REAL` 真实后端 E2E；`T2-MOCK` mock E2E；
`T1` Vitest；`T0` 仅后端 pytest/静态代码。

### 0.3 v2 总览（叶子条目，含拆分后的子项）

| 分组 | 行数 | VERIFIED_DONE | PARTIAL | IMPLEMENTED_UNVERIFIED | MISSING | SUPERSEDED | BLOCKED |
|---|---:|---:|---:|---:|---:|---:|---:|
| R-01～R-23（R-11/R-17 已拆子项；R-20～R-23 为本轮新增） | 39 | 10 | 11 | 5 | 11 | 2 | 0 |
| U-01～U-15 | 15 | 7 | 0 | 7 | 0 | 1 | 0 |
| F 用户可见 | 51 | 33 | 0 | 18 | 0 | 0 | 0 |
| S-11 子项 | 1 | 0 | 1 | 0 | 0 | 0 | 0 |
| P2 用户可见 | 6 | 1 | 0 | 5 | 0 | 0 | 0 |
| W-MA | 3 | 0 | 0 | 2 | 0 | 0 | 1 |
| F-80 | 5 | 2 | 2 | 1 | 0 | 0 | 0 |
| **合计** | **120** | **53** | **14** | **38** | **11** | **3** | **1** |

### 0.4 本版判定变更（历史靠 git，不设平行账本）

| 变更 | 内容 |
|---|---|
| 新增子项 | R-11 拆 12 条（`R-11.1`～`R-11.12`）、R-17 拆 6 条（`R-17.1`～`R-17.6`） |
| 新增需求 | R-20（流动性六档规范）、R-21（`retail_eligible` 散户资格与默认选择）、R-22（默认策略普通用户副本）、R-23（多周期独立周期与看大做小/看小做大） |
| 需求替代 | R-11.11（内置只读策略入口）由 R-22 承接，标 `SUPERSEDED`；内置 `TREND_ATR` 是否保留为回测/扫描内核见 Q16 |
| 整项降级 | R-17 → `PARTIAL`（3 子项 MISSING）；R-11 保持 `PARTIAL`（5 MISSING / 4 PARTIAL / 2 IU / 1 SUPERSEDED） |
| 证据不成立降级 | F-22/F-23/F-24/F-25/F-53 → `IMPLEMENTED_UNVERIFIED`（`strategies.spec.ts` 实际只有 4 个 B-016 用例，见 coverage §9.1） |

---

## 1. L1 需求源（原话 → 冻结口径 → 版本）

| 源 ID | 用户原话 / 需求摘要 | 冻结口径 | 来源与版本 | v2 处理 |
|---|---|---|---|---|
| `SRC-R11` | 「任务列表→详情；交易明细**拆交易列表 + K 线/副图买卖点**；买红卖绿平灰文字白；平多/平空区分」 | 列表与详情分离；明细拆两页；颜色/平多平空按约定 | `backlog.md §4` R-11（CONFIRMED）；`inventory.md §六`；W12-C1 `7210f1d` | 本轮追加原话（列表独立页、详情独立页、日期范围、成交行点击定位、摘要压缩、按钮右对齐、扫描品种/参数/网格表单化、多周期、流动性分类、内置策略可见、报告字段映射），拆为 R-11.1～R-11.12 |
| `SRC-R17` | 「右侧改交易账号按日权益曲线 + 12 项指标卡（悬浮说明/公式）；指标后端算；默认第一笔成交、可选日期范围；手动文件导入必做」 | 12 指标 + 日期范围 + 文件导入；「每日自动生成并导入」可做则做 | `backlog.md §4` R-17（CONFIRMED）；`inventory.md §六`；W12-C1 | 本轮新增原话「总盈亏金额、结算两 Tab（权益/结算记录）、结算记录总视图/明细」，拆为 R-17.1～R-17.6 |
| `SRC-U15` | 布局/留白/副图统一 | U-15 全局布局规范 | `docs/agents/ui.md`「全局布局规范」；`2a15cb7` | 口径不变；成交量副图仍缺口（P-08） |
| `SRC-S11` | 删除用户/账号需二次确认 + 影响说明 | 破坏性操作确认 + 级联说明 | `inventory.md §六` S-11 | 状态见 §8.4（P-06/P-07） |
| `SRC-R10` | 策略单品种/总持仓保证金占比并纳入风控 | 默认 30%/90%，版本可覆盖 | `wave-12-scene.md §8.2`；C2 `e0cf3d1` | 口径不变，状态见 §8.1 |
| `SRC-F80` | LIVE 只认 active 账号 CTP 行情，缺失 fail-closed | `md:last` TQ-only；CTP 账号+合约键；`quote_unavailable` | `inventory.md §8.8/§8.9`；`4dfdb60` | 口径不变；C/E 仍缺口（P-09） |
| `SRC-WMA` | 切换账号不停旧实例，旧敞口继续保护 | active + retained；取消 OPEN PENDING、保留 CLOSE | `live-multi-account-execution-design.md`；`bcfb99f` | 口径不变；W-MA-F BLOCKED |
| `SRC-0914` | 本轮用户追加（2026-11-14）：回测报告周期/换月显示 `-`；内置策略在策略库不可见；结算总盈亏缺失；流动性拆两维；默认策略改普通用户副本 | 以本文件 §6/§7/§7.1 子项为验收粒度，不做场景 DONE 覆盖；默认品种选择 = `retail_eligible` + HIGH/MEDIUM | 本轮对话原话（无独立文档） | **新增**，见 R-11.12/R-17.1/R-20/R-21/R-22/R-23 |

---

## 2. L2 页面/旅程

| 页面 | 路由 | 入口 | 用户目标 | 旅程（页面 → 分支） | ACT 范围 |
|---|---|---|---|---|---|
| 回测工作台 | `/backtest` | 侧栏「回测」 | 建任务、看报告、定位成交、扫描参数 | 进入 → 列表 → 点行 → 右侧详情 → 交易明细 Tab / K 线 Tab → 导出/扫描/取消 | `BT-ACT-01`～`51` |
| 回测任务详情（期望独立） | 无路由 | 期望：列表行 → 详情页 | 深链、返回、单任务专注 | **MISSING**：`router.ts:19` 只有 `/backtest`，列表与详情同页左右栏 | 无（`BT-ACT-MISSING-*`） |
| 结算工作台 | `/settlements` | 侧栏「结算」（仅 admin） | 看记录、看权益/指标、导入结算单 | 进入 → 记录列表 → 选中 → 右侧详情 → 权益曲线/指标 → 导入弹窗 | `SETTLE-ACT-01`～`16` |
| 策略库 | `/strategies` | 侧栏「策略库」 | 管理用户策略与实例 | 进入 → 列表 → 详情 | `STRAT-ACT-01`～`16` |
| 回测新建/扫描弹窗 | `/backtest` 内 `n-modal` | 「新建回测」/「参数扫描」 | 选品种/周期/参数 | 弹窗 → 表单 → 提交 | `BT-ACT-03`、`BT-ACT-25`～`50` |

**旅程级结论**：回测的「列表→详情」是同页分栏而非两级页面；结算的「权益」与「结算记录」是同页区块而非两个 Tab。两者都与本轮原话不一致（见 R-11.1/2、R-17.2）。

---

## 3. L3 动作（直接引用 PAGE-ACT）

> 本节只做「需求子项 → ACT」映射；动作细节、触发 API、边界一律以 `page-actions.md` 为准。

| 需求子项 | 相关 ACT | 动作层现状 |
|---|---|---|
| R-11.1 列表独立页 | `BT-ACT-07`（行点击切换右侧详情） | 无 `router.push` 到详情路由 |
| R-11.2 详情独立页 | `BT-ACT-10/11/12/14` | 详情操作全在 `/backtest` 内 |
| R-11.3 日期范围 | 无 ACT（`page-actions.md §18.1`） | 表单与 payload 均无 `start/end` |
| R-11.4 成交行→K 线定位 | `BT-ACT-15/16`（仅切 Tab） | 成交行无点击、无 `selectedTrade` |
| R-11.5 任务摘要压缩 | 无 ACT（详情区 `1189-1233`） | meta 一行 + 6 指标卡 |
| R-11.6 按钮右对齐 | `BT-ACT-01/02/03`、详情按钮组 | `n-space` 右对齐；窄屏纵向；视觉未验 |
| R-11.7 扫描品种表单化 | `BT-ACT-43` | `n-input` 逗号文本 |
| R-11.8 扫描参数/网格表单化 | `BT-ACT-45/46` | 两处 JSON textarea |
| R-11.9 多周期 | `BT-ACT-28/29/30/44` | 新建支持多信号周期；扫描仅单 `interval` |
| R-11.10 流动性分组展示 | `BT-ACT-27`（品种树） | 已按 `liquidity_tier` 六档分组并显示计数；默认选择改由 R-21 定义 |
| R-11.11 内置策略只读入口 | 无 ACT（策略库列表仅 DB 行） | `SUPERSEDED`：用户入口由 R-22 的普通用户策略副本承接；回测弹窗仍有固定「内置趋势策略（TREND_ATR）」 |
| R-11.12 报告字段映射 | 详情 meta/指标/权益 note | 内置回测缺 `execution_interval/signal_intervals/roll_*` |
| R-17.1 总盈亏金额 | 无 ACT（指标区 `631-641`） | 12 指标无金额总盈亏 |
| R-17.2 结算两 Tab | 无 ACT（`SETTLE-ACT-04/09` 同页） | 无 `n-tabs` |
| R-17.3 记录总视图 | `SETTLE-ACT-01/04` | 本人仅 active 单账号；admin 他人按 owner 聚合 |
| R-17.4 记录明细 | `SETTLE-ACT-04/09` | 右侧详情：标签/4 指标/资金/持仓差异 |
| R-17.5 权益+12 指标+日期 | `SETTLE-ACT-05/06/07/08` | 有；E2E-MOCK |
| R-17.6 文件导入 | `SETTLE-ACT-11`～`16` | 有；E2E-MOCK |

---

## 4. L4 语义契约

### 4.1 回测任务与报告

| 显示项 | 来源 API / DB | 格式 | 空值 / 异常口径 | 现状 |
|---|---|---|---|---|
| 任务状态/进度/错误 | `GET /api/backtest/runs` → `backtest_runs.status/progress/error` | 中文状态映射 + `%` | `error` 非空显示错误条；状态未知原样 | 正常 |
| 任务创建/开始/结束时间 | `backtest_runs.created_at/started_at/finished_at` | 本地时间 `YYYY-MM-DD HH:mm` | `null` 不显示 | 列表只显示 `created_at`，未显示起止 |
| 回测区间 | `backtest_runs.start_date/end_date`（创建=now，完成后=权益首尾） | 日期 | 前端无字段 | **前端未映射**（R-11.3） |
| 总收益/回撤/夏普/胜率/交易数 | `backtest_runs.report.metrics.*` | 百分数 2 位 / 比率 3 位 | 缺失 `--` | 正常 |
| 执行周期 | `report.config.execution_interval` | 字符串 | `null` → `-` | **内置回测无该键 → `-`** |
| 信号周期 | `report.config.signal_intervals[]` | `join(" / ")` | 空数组 → `-` | **内置回测无该键 → `-`** |
| 换月调价方式 | `report.config.roll_adjust` | 字符串 | 缺失 → `-` | **内置回测 `-`** |
| 换月计数/校验 | `report.config.roll_count/roll_verified/roll_unverified` | 整数 | 缺失 → `0` | 内置回测 `0`（伪 0，非“不适用”） |
| 换月边界来源 | `roll_tqsdk/roll_mapping_exceptions` | 整数告警 | 缺失不显示 | 内置回测无 |
| 换月事件表 | `report.config.roll_events[]` | 表格（合约/日期/来源） | 空不渲染 | 仅用户策略 |
| 流动性分层 | `GET /api/market/instruments` → `liquidity_tier` | 六档标签 + 计数 | 数据不足 → `其他（数据不足）` | 前端分组已实现（R-11.10）；六档命名/阈值语义待 R-20 规范 |
| 散户可交易资格 | **无来源**（待 R-21） | `retail_eligible` + 原因（字段名待 architect） | 缺失按未知，不默认 true | **MISSING**（R-21） |
| 品种默认勾选 | `lib/instrumentGroups.ts` | 多选树 | 无品种 → 重试 | 现为 HIGH+MEDIUM；目标 = `retail_eligible` + HIGH/MEDIUM（R-21）；实际计数未验 |

**契约结论**：内置回测（`runner.py:98-112` 的 `config`）不含多周期/换月键，前端用 `?? "-"` / `?? 0`
兜底，导致用户看到「周期 `-`、换月 0/`-`」。这是**契约缺口而非显示 bug**：需要在报告里显式写入
「执行周期 = `run.interval_minutes` 推导」「换月 = 不适用」，或前端按任务类型映射（Q13）。

### 4.2 结算

| 显示项 | 来源 API / DB | 格式 | 空值 / 异常口径 | 现状 |
|---|---|---|---|---|
| 记录列表 | `GET /api/trading/settlements` → `settlements(date,source,diff_summary,imported_at)` | 日期 + 来源名 + 持仓数 | 无记录空态；失败清空+错误+重试 | 有；`limit=50` 无分页 |
| 记录账号范围 | 本人：`account_id=activeId`；admin 他人：`owner_id` 聚合 | — | 本人无 active → 空态 | **无「本人多账号汇总」入口**（R-17.3） |
| 对账通过/差异 | `diff_summary.ok` | 标签「通过/差异」 | 缺失按差异处理 | 有 |
| 结算权益 | `diff_summary.equity` | 金额 2 位 | 缺失 `--` | 有 |
| 资金字段 | `diff_summary.balance/available/margin/commission…` | 金额 | 无字段显示「无资金字段」 | 有 |
| 持仓差异 | `diff_summary.position_diffs[]` | 逐条合约/方向/本地/结算 | 无差异显示「一致」 | 有 |
| 权益曲线点 | `GET /settlements/equity-curve` → `points[{date,equity}]` | 日粒度，不插值 | 无数据空态 | 有 |
| 12 项指标 | 同上 `metrics`（后端 empyrical-reloaded） | 比例 ×100 + `%`；金额/次数格式化 | `null` → `--`（不得伪装 0） | 有 |
| 缺失日提示 | `missing.days_without_equity` | 文案 | 无缺失不显示 | 有 |
| 总盈亏金额 | **无来源**（`metrics` 只有 `total_return` 比例；`diff_summary` 无 pnl 汇总） | — | — | **MISSING**（R-17.1） |
| 自动导入 | `trade_gateway` 15:05 快照 `source=ctp:<id>` | 列表来源映射账号名 | 账号不存在 → 「CTP 柜台」 | 有；「每日自动导入」仍为可做则做 |

---

## 5. L5 状态组合矩阵与覆盖缺口

### 5.1 组合轴

`角色`（本人 / admin 本人 / admin 他人只读）× `数据态`（正常 / 空 / 部分失败 / 错误 / 过期）×
`品种`（单 / 多）× `周期`（单 / 多）× `日期`（有 / 无）× `行情`（可用 / 不可用）×
`策略类型`（内置 / 用户）。

### 5.2 回测（12 个必测组合）

| # | 组合 | 期望行为 | 现有证据 | 覆盖 |
|---|---|---|---|---|
| B1 | 本人 / 正常 / 多品种 / 单周期 / 无日期 / 内置 | 报告 6 指标 + 交易明细 + K 线 | `backtest.spec.ts`（真实后端） | ✅ E2E-REAL |
| B2 | 本人 / 正常 / 多品种 / 多周期 / 无日期 / 用户 | 信号周期/执行周期/换月链路可见 | `backtest_settlement.spec.ts:506`（mock） | 🟡 E2E-MOCK |
| B3 | 本人 / 空 / 无任务 | 「还没有回测任务」 | `backtest.spec.ts` 间接 | 🟡 部分 |
| B4 | 本人 / 错误 / 列表 500 | 错误条 + 重试 | 无 | ❌ GAP |
| B5 | 本人 / 部分失败 / 报告成功但成交失败 | `Promise.allSettled` 独立错误 | `:350-504`（mock） | 🟡 E2E-MOCK |
| B6 | 本人 / 过期 / 运行中轮询 | 进度更新、取消可用 | `backtest_settlement.spec.ts:298` | 🟡 E2E-MOCK |
| B7 | 本人 / 行情不可用 / K 线 bars 失败 | 错误条 + 空态 | 无 | ❌ GAP |
| B8 | admin 他人只读 / 正常 | 范围/指定用户，只读 | 无（仅单测断言普通用户无 scope） | ❌ GAP |
| B9 | 单品种 / 多周期 / 有日期 | 日期区间与多周期组合 | 无（日期无字段） | ❌ GAP（功能缺失） |
| B10 | 成交行点击 → K 线定位 | 聚焦对应 bar | 无 | ❌ GAP（功能缺失） |
| B11 | 内置策略 / 报告字段 | 周期/换月显示正确 | 无；实际显示 `-`/0 | ❌ GAP（功能缺失） |
| B12 | 扫描 / 表单化 / 多周期 | 无 textarea、分组多选、多周期 | `backtest.spec.ts:45` 仅预填单周期 | 🟡 E2E-REAL（旧形态） |

**回测覆盖统计**：E2E-REAL 2、E2E-MOCK 3、部分 1、GAP 6（B4/B7/B8/B9/B10/B11）。

### 5.3 结算（8 个必测组合）

| # | 组合 | 期望行为 | 现有证据 | 覆盖 |
|---|---|---|---|---|
| S1 | admin 本人 / 正常 / 单账号 / 有日期 | 记录 + 权益 + 12 指标 | `backtest_settlement.spec.ts:568`（mock） | 🟡 E2E-MOCK |
| S2 | 普通用户 / 正常 | 可看本人，导入被拒 | 无 E2E（P2-01 仅单测） | ❌ GAP |
| S3 | admin 他人只读 / owner 聚合 | 只读横幅 + 汇总记录 | 无 | ❌ GAP |
| S4 | 本人 / 多账号 / 总视图 | 跨账号汇总 | 功能缺失 | ❌ GAP |
| S5 | 空 / 无激活账号 / 无记录 | 空态 + 前往账号页 | 无 | ❌ GAP |
| S6 | 错误 / 列表失败 / 导入失败 | 错误条 + 重试 + 弹窗内错误 | 部分（导入弹窗有） | 🟡 部分 |
| S7 | 部分 / 权益缺失日 | 缺失提示，不插值 | `:568`（mock） | 🟡 E2E-MOCK |
| S8 | 过期 / 对账快照滞后 | 明确标注快照时间 | 无（仅 `imported_at`） | ❌ GAP |

**结算覆盖统计**：E2E-MOCK 2、部分 1、GAP 5。

### 5.4 状态覆盖缺口汇总

- 回测 12 组合中 **6 个无证据**，其中 3 个是功能缺失（日期、成交定位、字段映射）。
- 结算 8 组合中 **5 个无证据**，其中 2 个是功能缺失（两 Tab、总视图）。
- 角色维度最薄弱：admin 他人只读在回测/结算都没有 E2E（仅 Vitest 断言「不渲染 scope」）。
- 过期维度全站无证据（回测轮询、结算快照、行情质量）。

---

## 6. R-11 子项（回测，12 条）

| ID | 需求（用户原话/冻结口径） | 代码入口 | ACT | 语义契约要点 | 证据 | 状态 | 缺口 |
|---|---|---|---|---|---|---|---|
| R-11.1 | 任务列表独立页 | `router.ts:19` 仅 `/backtest`；`BacktestView.vue:1108-1338` 左右栏 | `BT-ACT-07` | 列表行需 `router.push` | `backtest.spec.ts` 走同页 | **MISSING** | 无独立列表路由/页面 |
| R-11.2 | 任务详情独立页（可深链、返回） | 同上 | `BT-ACT-10/11/12/14` | 详情参数 `:runId`、刷新保持 | 无 | **MISSING** | 同页分栏，无 `/backtest/:runId` |
| R-11.3 | 日期范围（新建可选/详情展示） | 表单 `1354-1465`、`api/backtest.ts:70-82`、`backtest_runs.start_date/end_date` | 无 ACT（inventory §18.1） | DB 有起止（创建=now、完成后覆盖）；前端未映射 | 无 | **MISSING** | 无输入控件、无请求字段、列表不显示起止 |
| R-11.4 | 成交行点击 → K 线买卖点定位 | `BacktestView.vue:1245-1258`、`578`、`KLineChart.vue:475-477` | `BT-ACT-15/16` | 标记需 `trade_pk`；`focusTs` 应取选中成交 | 无 | **MISSING** | 行无点击、marker 无热区、`focusTs=markers[0]` |
| R-11.5 | 任务摘要压缩 | 详情 `1189-1233` | 无 ACT | 摘要需定义“压缩”形态（键指标一行/可折叠） | 无 | **MISSING** | 现为 meta + 6 指标卡，无摘要块（Q12） |
| R-11.6 | 按钮右对齐 | 页头 `1089-1099`、详情头 `1189-1203`、`@media ≤760` | `BT-ACT-01/02/03` | 右侧操作组、窄屏不溢出 | 静态 CSS 右对齐；无截图 | **IMPLEMENTED_UNVERIFIED** | 需浏览器截图（1440/1024/760） |
| R-11.7 | 扫描品种表单化（分组多选，不手输） | `BacktestView.vue:1535-1537`（`scanForm.symbols` 逗号） | `BT-ACT-43` | 复用 `instrumentGroups`；至少 1 个 | `backtest.spec.ts` 只用预填 | **PARTIAL** | 仍逗号 `n-input` |
| R-11.8 | 扫描基础参数/网格表单化 | `1544-1549` 两处 JSON textarea | `BT-ACT-45/46` | schema 表单 + 网格结构化行 | `backtest.spec.ts` 预填未改 | **PARTIAL** | 两处仍是 JSON 文本域 |
| R-11.9 | 多周期（信号/执行/扫描/展示） | 新建 `signalIntervals` 多选 + `executionInterval`；扫描 `scanForm.interval` 单值 | `BT-ACT-28/29/30/44` | 扫描需支持多周期；报告需正确映射 | 新建字段零测试；扫描单周期 | **PARTIAL** | 扫描单周期；信号周期字段无 E2E |
| R-11.10 | 流动性分组展示（六档 + 计数） | `lib/instrumentGroups.ts`；后端 `market.py:125-160` | `BT-ACT-27` | 近 20 日日均成交额六档；标签带计数；默认选择由 R-21 定义 | `instrument_groups.spec.ts`（T1）；`backtest_settlement.spec.ts:506`（mock） | **IMPLEMENTED_UNVERIFIED** | 六档命名/阈值语义待 R-20 规范；无真实响应计数证据 |
| R-11.11 | 内置策略只读入口 | 策略列表 `list_strategies` 只查 `strategies` 表；内置 `TREND_ATR` 在 `strategy.py:166` | 无 ACT | 用户入口由 R-22 普通用户策略副本承接；内置内核是否保留待 Q16 | `StrategiesView` 无内置项；回测弹窗固定项 | **SUPERSEDED** | 由 R-22 替代；不再要求策略库出现只读内置项 |
| R-11.12 | 报告执行/信号/换月字段映射 | `runner.py:98-112`（内置 config 无相关键）；`BacktestView.vue:226-233/1228` | 详情 meta/权益 note | 内置：周期由 `interval_minutes` 推导；换月显式「不适用」 | 无 | **PARTIAL** | 内置报告周期 `-`、换月 0/`-`（Q13） |

**R-11 整项汇总**：`PARTIAL`（12 子项中 5 MISSING / 4 PARTIAL / 2 IU / 1 SUPERSEDED）。

---

## 7. R-17 子项（结算，6 条）

| ID | 需求（用户原话/冻结口径） | 代码入口 | ACT | 语义契约要点 | 证据 | 状态 | 缺口 |
|---|---|---|---|---|---|---|---|
| R-17.1 | 总盈亏金额 | `lib/settlementMetrics.ts` 12 项；`equity_curve` metrics；`diff_summary` | 无 ACT | 需定义口径：权益差 / 平仓盈亏合计 / 含手续费 / 含浮盈（Q10） | 无 | **MISSING** | 只有比例收益，无金额总盈亏 |
| R-17.2 | 结算两 Tab（权益 / 结算记录） | `SettlementsView.vue:488-783` 单页布局 | `SETTLE-ACT-04/09` | Tab 切换不丢选中记录；深链可选 | 无 | **MISSING** | 无 `n-tabs`，权益/记录同页区块 |
| R-17.3 | 结算记录总视图（本人/管理员全量） | 列表 `accounts.activeId`；admin 他人 `owner_id` 聚合 | `SETTLE-ACT-01/04` | 本人跨账号汇总；admin 全量；过期标注 | 无 | **MISSING** | 本人仅 active 单账号；无总视图入口 |
| R-17.4 | 结算记录明细（对账/资金/持仓差异） | 右侧详情 `556-680` | `SETTLE-ACT-04/09` | 差异按行展示；资金缺失标注 | `backtest_settlement.spec.ts`（mock）+ `reconciliation*.spec.ts`（T1） | **IMPLEMENTED_UNVERIFIED** | 无真实后端 E2E |
| R-17.5 | 按日权益曲线 + 12 指标 + 日期范围 | `210-360/629-648`、`equity_curve.py`、`trading.py:2028` | `SETTLE-ACT-05/06/07/08` | 日期预设/自定义；null → `--`；缺失日不插值 | `:568`（mock）+ `settlement_metrics.spec.ts`（T1） | **IMPLEMENTED_UNVERIFIED** | 无真实后端/真实结算单 E2E |
| R-17.6 | 手动文件导入（文件选择/拖拽/自动识别） | `386-459/707-780` | `SETTLE-ACT-11`～`16` | 读取文本后 POST；失败留在弹窗 | `:568`（mock） | **IMPLEMENTED_UNVERIFIED** | 无真实文件/真实后端导入 E2E |

**R-17 整项汇总**：`PARTIAL`（3 子项 MISSING）。

---

## 7.1 R-20～R-23 新增需求（2026-11-14，冻结前待确认）

> 来源：本轮用户明确要求「流动性拆两维」「默认策略改普通用户策略副本」「多周期独立周期 + 看大做小/看小做大」。
> 本节只冻结需求与验收粒度，**不猜具体散户名单、默认策略代码/参数、周期组合**；数据缺口见 §11.1。

### 7.1.1 R-20 `liquidity_tier` 六档规范

| 项 | 内容 |
|---|---|
| 需求 | 流动性分层固定六档：`HIGH` / `MEDIUM` / `TIER_100K` / `TIER_500K` / `LOW` / `UNKNOWN`；每档阈值、单位、命名语义必须可解释；数据不足/异常只能 `UNKNOWN`，不得伪 `HIGH`/`LOW` |
| 现状 | 已实现六档（`market.py:125-160`：近 20 个交易日日均成交额 `close × volume × multiplier`，阈值 50 亿 / 10 亿 / 5 亿 / 2 亿）；前端分组与计数已接（`instrumentGroups.ts`） |
| 现有问题（必须标注） | ① `TIER_100K` / `TIER_500K` 标签为「10 万门槛 / 50 万门槛」，实际按成交额 2 亿 / 5 亿分档，**命名混用保证金门槛与成交额两种语义**；② 阈值从高到低为 `HIGH(50亿) → MEDIUM(10亿) → TIER_500K(5亿) → TIER_100K(2亿)`，但标签顺序为「10 万 → 50 万」，**与门槛数值直觉相反**；③ `UNKNOWN` 与 `LOW` 的区别只在数据是否足够，页面需能解释原因 |
| 状态 | `PARTIAL` |
| 验收 | 1）代码/接口文档写清每档阈值、单位、命名语义，六个枚举值稳定；2）单测覆盖边界：恰好阈值、少于 20 日、成交额缺失/异常、乘数缺失 → 期望档位，`UNKNOWN` 不误判；3）对真实 `/api/market/instruments` 统计 86 品种各档计数并落证据，**不预设 66**；4）前端分组标签、计数与接口一致，六档全部可选 |
| 非目标 | 不定义散户名单；不新增六档以外的因子；不改回测/交易风控 |

### 7.1.2 R-21 `retail_eligible` 散户可交易资格与默认选择

| 项 | 内容 |
|---|---|
| 需求 | 新增独立维 `retail_eligible`：综合 **交易权限 / 合约价值 / 保证金 / 交易时段 / 波动** 五维判断散户是否可交易；**默认品种选择 = `retail_eligible=true` 且 `liquidity_tier ∈ {HIGH, MEDIUM}`**，不是「66 个 HIGH」 |
| 现状 | `MISSING`：接口无 `retail_eligible`，前端默认仍为 HIGH+MEDIUM（`instrumentGroups.ts:31/70-74`） |
| 验收 | 1）接口返回资格值 + 原因（至少可区分「有资格 / 无资格 / 未知」，字段名由 architect 定）；2）五维任一不满足即无资格；数据缺失为未知，**不默认 true**，默认选择不选未知；3）默认勾选纯函数用「六档 × 三态」夹具断言：返回集合 = 有资格且 HIGH/MEDIUM；代码中不得硬编码 66 或只按 `HIGH` 判定；4）前端展示资格徽标与原因；手动仍可选全部品种（资格只影响默认，不禁止选择）；5）单测 + E2E 断言默认集合与「全选」行为 |
| 非目标 | 不猜具体散户名单；资格最终以柜台/交易所规则为准；页面只展示平台判定与原因 |
| 数据缺口 | 五维判定数据源、阈值、更新频率、final list 均未冻结（§11.1 D-01） |

### 7.1.3 R-22 默认策略改为普通用户策略副本

| 项 | 内容 |
|---|---|
| 需求 | 默认策略不再是只读内置入口，而是归属于当前用户的**普通策略副本**：可编辑、可删除、可回测、可创建实例并运行；副本按用户隔离，不同于全局只读 `SYSTEM` 策略 |
| 现状 | `MISSING`：策略库只列 DB 用户策略；回测弹窗固定「内置趋势策略（TREND_ATR）」；无用户级默认副本 |
| 验收 | 1）新用户或当前无策略的用户在 `/strategies` 看到默认副本，`owner=本人`，类型为普通用户策略（非只读 `SYSTEM`）；2）副本可编辑并保存新版本、可删除、可作为回测输入、可创建实例并启动（仍受配额/账号/风控约束）；3）删除副本后行为明确（不无限自动重建或按 Q19 规则重建）；4）不暴露只读内置策略入口；回测默认策略与副本口径一致（Q19）；5）E2E：新用户登录 → 看到副本 → 编辑保存 → 回测 → 删除；后端 pytest + `vue-tsc` 通过 |
| 非目标 | 不规定默认策略代码内容/参数/名称（Q19）；不决定内置 `TREND_ATR` 是否继续作为回测/扫描内核（Q16） |
| 关联 | R-11.11 标 `SUPERSEDED`，用户入口由本项承接 |

### 7.1.4 R-23 多周期独立周期 + 看大做小 / 看小做大

| 项 | 内容 |
|---|---|
| 需求 | 策略副本可配置多个周期，**每个周期独立周期值与参数**；支持「看大做小」（大周期定方向、小周期入场）与「看小做大」（小周期触发、大周期执行/过滤）；回测与实盘共用同一配置 |
| 现状 | `MISSING`：新建回测/实例只支持一组 `signal_intervals` + 单 `execution_interval`，不支持每周期独立参数，也无跨周期角色声明 |
| 验收 | 1）配置结构支持 n 个周期条目（周期、参数、角色/用途），不要求各周期相同；保存后回测与运行读取同一配置；2）回测按各周期闭合 bar 对齐，不使用未来 bar；实盘订阅对应周期；「看大做小」「看小做大」各至少 1 个可复现回测样例（规则由策略代码声明，平台提供调度与数据）；3）报告展示各周期、信号来源与触发周期；同一配置回测与运行行为一致（同构证据）；4）所需周期在目标品种上数据不足时明确提示，不静默降级；5）单测（多周期对齐/缺数据）+ 回测 E2E（真实后端）或 T3 证据 |
| 非目标 | 不定义具体交易规则/指标参数；不做跨品种套利；不承诺所有周期组合盈利 |
| 待确认 | 「看大做小/看小做大」的精确定义与配置形态（Q18）；周期集合与数据覆盖（§11.1 D-02） |

---

## 8. 其余条目状态承接（按本文件规则复核）

> 本节给状态与一句缺口；完整证据链见各条目引用的代码、测试与验收记录。本节对证据冲突项（F-22/23/24/25/53）按 §0.2 改判。

### 8.1 R 组（除 R-11/R-17）

| ID | 需求摘要 | 等级 | 状态 | 缺口 |
|---|---|---|---|---|
| R-01 | 策略代码编辑器 | T1 | PARTIAL | 仍 textarea（P-01） |
| R-02 | 回测品种下拉/分组，扫描同样改 | T2-MOCK | PARTIAL | 新建已分组；扫描仍逗号（P-02） |
| R-03 | 参数/结算输入表单化 | T2-MOCK | PARTIAL | 扫描 JSON/策略品种逗号（P-02） |
| R-04 | 新建弹窗宽度适中 | T2-REAL | VERIFIED_DONE | 620px 断言 |
| R-05 | 移动止损改为新中枢 | — | SUPERSEDED | 由 R-08 取代 |
| R-06 | 成交详情 + K 线标记可点 | T3 | VERIFIED_DONE | 配对聚合非目标 |
| R-07 | 数量 −10/−5/+5/+10 | T2-REAL | VERIFIED_DONE | 无 |
| R-08 | 保护单手动更新止损，策略侧同理 | T3 | PARTIAL | SDK 无更新已有保护单 API（P-03） |
| R-09 | 列表/详情分离、编辑器、运行检查、多品种多周期 | T2-MOCK | PARTIAL | 编辑器/运行检查/结构化订阅（P-01/P-16） |
| R-10 | 策略保证金占比风控 | T2-MOCK | VERIFIED_DONE | 保证金率为注册表估算 |
| R-12 | OCO 成组改价、K 线拖线 | T3 | PARTIAL | 拖线只改单腿（P-05） |
| R-13 | 用户/账号显示与 active 唯一 | T2-MOCK | VERIFIED_DONE | 删除确认另见 S-11 |
| R-14 | 404/错误提示 | T2-MOCK | VERIFIED_DONE | 无 |
| R-15 | 成交动态只含成交 | T2-MOCK | VERIFIED_DONE | 无 |
| R-16 | 五档/最高最低/夜盘分时 | T3 | VERIFIED_DONE | 02:30 未单独回放 |
| R-18 | 黄线/单根 K | T2-MOCK | VERIFIED_DONE | 无 |
| R-19 | 当前挂单 + 撤单/改价/改量 | T3 | VERIFIED_DONE | 改价/改量为探针级 |

### 8.2 U 组

| ID | 状态 | 缺口 |
|---|---|---|
| U-01/U-07/U-09/U-12/U-13/U-14 | IMPLEMENTED_UNVERIFIED | 仅 T1，无 E2E |
| U-02 | VERIFIED_DONE | U-15 截图矩阵签收 |
| U-03 | SUPERSEDED | 由 R-06/R-15 承接 |
| U-04/U-05/U-06/U-10/U-11 | VERIFIED_DONE | 无 |
| U-15 | IMPLEMENTED_UNVERIFIED | 成交量副图/540px 留白未复现（P-08） |

### 8.3 F 组（51 条）

| 状态 | 条目 |
|---|---|
| VERIFIED_DONE（33） | F-01/02/03/06/09/10/18/26/28/29/33/34/42/43/45/65/66/67/69/71/72/73/74/75/76/78/83/87/98/99/101/114/115 |
| 降级为 IMPLEMENTED_UNVERIFIED（5，本版改判） | **F-22/F-23/F-24/F-25/F-53**：既有判定引用 `strategies.spec.ts`，但该文件仅 4 个 B-016 用例（实例绑定账号/日志中文化/启动被拒），不覆盖刷新、竞态、版本代码预览、删除 API |
| 其余 IMPLEMENTED_UNVERIFIED（13） | F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-77/F-97/F-102/F-107/F-109/F-113 |

> F 组计数校对：33 VD + 5 改判 + 13 既有 IU = 51。

### 8.4 S-11 / P2 / W-MA / F-80

| ID | 状态 | 缺口 |
|---|---|---|
| S-11 | PARTIAL | 账号删除无确认/无级联提示；用户删除级联说明不全（P-06/P-07） |
| P2-01/P2-02/P2-03/P2-04/P2-08 | IMPLEMENTED_UNVERIFIED | 仅 T1 或 T0 |
| P2-05 | VERIFIED_DONE | 无 |
| W-MA-A/B/C/D | IMPLEMENTED_UNVERIFIED | 真实双账号未验（P-11） |
| W-MA-E | IMPLEMENTED_UNVERIFIED | E2E-MOCK |
| W-MA-F | BLOCKED | 窗口 + 双账号 |
| F-80-A/D | VERIFIED_DONE | 真实券商段 DEFERRED |
| F-80-B | IMPLEMENTED_UNVERIFIED | 后端 key 单测 |
| F-80-C/E | PARTIAL | 闪烁风险（P-09） |

---

## 9. 假 DONE 与缺口统计

### 9.1 假 DONE（15 条）

> 判定：文档曾标 `DONE/PASS`，但核心子项未实现、证据不成立，或只有 mock。

| # | 项 | 旧状态 | v2 | 核心缺口 |
|---|---|---|---|---|
| 1 | R-01 编辑器 | DONE | PARTIAL | 高亮/缩进/行号/错误定位 |
| 2 | R-09 编辑器/运行检查 | DONE | PARTIAL | 同上 + 沙箱 dry-run |
| 3 | R-02 扫描品种 | DONE | PARTIAL | 仍逗号手输 |
| 4 | R-03 扫描参数 | DONE | PARTIAL | 仍 JSON textarea |
| 5 | R-08 策略侧止损 | DONE | PARTIAL | SDK 无更新 API |
| 6 | R-11 明细拆两页 | DONE | PARTIAL | 12 子项中 5 MISSING/4 PARTIAL/2 IU/1 SUPERSEDED（R-11.11 由 R-22 承接） |
| 7 | R-12 拖线整组 | DONE | PARTIAL | 只 PATCH 单腿 |
| 8 | S-11 删除确认 | DONE | PARTIAL | 账号无确认、用户级联说明不全 |
| 9 | U-15 副图/留白 | DONE | IMPLEMENTED_UNVERIFIED | 未复现、无专项 E2E |
| 10 | **R-17 结算** | DONE | PARTIAL | 总盈亏/两 Tab/总视图 MISSING |
| 11 | **F-22 策略刷新** | DONE | IMPLEMENTED_UNVERIFIED | 证据 spec 不含该用例 |
| 12 | **F-23 切换竞态** | DONE | IMPLEMENTED_UNVERIFIED | 同上 |
| 13 | **F-24 busy 禁用** | DONE | IMPLEMENTED_UNVERIFIED | 同上 |
| 14 | **F-25 版本代码预览** | DONE | IMPLEMENTED_UNVERIFIED | 同上 |
| 15 | **F-53 删除 API** | DONE | IMPLEMENTED_UNVERIFIED | 后端有 API，无 E2E |

### 9.2 缺口统计

| 类别 | 数量 | 明细 |
|---|---:|---|
| MISSING（功能未实现） | 11 | R-11.1/2/3/4/5；R-17.1/2/3；R-21/R-22/R-23 |
| PARTIAL（部分实现） | 14 | R-01/02/03/08/09/11.7/11.8/11.9/11.12/R-12/R-20、S-11、F-80-C/E |
| IMPLEMENTED_UNVERIFIED（证据不足） | 38 | 见 §0.3 与 §8 |
| SUPERSEDED | 3 | R-05、R-11.11、U-03 |
| BLOCKED | 1 | W-MA-F |
| 需求级缺口合计（MISSING+PARTIAL） | 25 | 回测 9、结算 3、策略/保护单 6、删除 1、行情 2、流动性 1、默认策略/多周期 3 |
| 状态覆盖缺口 | 11 个组合 | 回测 6、结算 5（§5.4） |

---

## 10. 问题清单（v2 新增/更新）

> 严重度：**P0** 资金/数据不可逆；**P1** 核心需求缺口或高概率误判；**P2** 体验/一致性/证据债。

| ID | 问题 | 用户可见影响 | 证据 | 严重度 | owner | 下一步 | 验收标准 |
|---|---|---|---|---|---|---|---|
| P-17 | 回测无日期区间（R-11.3） | 无法限定回测区间，只能跑全历史；列表看不到实际起止 | `BacktestView.vue:1354-1465`、`api/backtest.ts:70-82`、DB `start_date/end_date` | P1 | frontend/backend | 新建加起止日期；列表/详情展示实际区间；payload 增 `start/end` | E2E `backtest-date-range.spec.ts`：选区间 → 请求带参 → 详情显示区间；非法区间阻止提交；`vue-tsc` 通过 |
| P-18 | 成交行无法定位 K 线（R-11.4） | 用户看到一笔亏损成交，无法在图上找到对应买卖点 | `BacktestView.vue:1245-1258,578`、`KLineChart.vue:475-477` | P1 | frontend/backend | 成交表加 `@click`；标记补 `trade_pk`；`focusTs` 取选中成交并切 K 线 Tab | E2E：点成交行 → 切图表 → 聚焦 bar（不同周期/平仓行各 1 条）；`vue-tsc` 通过 |
| P-19 | 回测列表/详情未独立路由（R-11.1/2） | 无法深链/分享/刷新保持单个任务 | `router.ts:19` | P2 | frontend | 若需求坚持：`/backtest` 列表 + `/backtest/:runId` 详情 | 新路由可达、刷新保持、浏览器返回回列表；`backtest.spec.ts` 断言两 URL |
| P-20 | 默认策略供给形态（R-22，替代 R-11.11） | 用户没有可直接编辑/回测/运行的默认策略，只能在回测时偶然看到内置项 | `strategy_service.list_strategies` 只查 DB；`BacktestView.vue:843-844` | P1 | product/backend/frontend | 先定默认副本初始化时机与模板（Q19），再实现普通用户策略副本 | 新用户策略库出现本人默认副本，可编辑/删除/回测/运行；E2E 断言 owner 与可写性；`vue-tsc` 通过 |
| P-21 | 报告周期/换月字段映射缺失（R-11.12） | 内置回测显示「执行周期 -、信号周期 -、换月 0/-」，用户误以为数据丢失 | `runner.py:98-112`、`BacktestView.vue:226-233/1228` | P1 | backend/frontend | 后端补 `interval`/`roll.applicable` 或前端按任务类型映射；换月非用户策略显示「不适用」 | E2E：内置报告显示周期（由 `interval_minutes`）、换月「不适用」；用户策略显示真实周期/换月；截图 |
| P-22 | 摘要未压缩 + 按钮对齐未验（R-11.5/6） | 详情头部信息多，窄屏按钮可能换行/错位 | 详情 `1189-1233`；`@media ≤760` | P2 | ui/frontend | 先定摘要形态（Q12）；补 1440/1024/760 截图矩阵 | 截图 3 档：按钮右对齐不换行；摘要区按 Q12 定义存在；无横向溢出 |
| P-23 | 流动性六档命名/阈值与默认选择（R-20/R-21） | 用户看到「流动性高 66 种」与预期不符；`TIER_100K`/`TIER_500K` 标签与实际成交额阈值语义混淆，可能误选/漏选 | `instrumentGroups.ts`；`market.py:125-160`；`instrument_groups.spec.ts` | P1 | product/backend/frontend | 先规范六档命名/阈值（R-20），再实现 `retail_eligible` 五维与默认选择（R-21） | 记录 86 品种实际分档计数；六档标签/阈值自洽；默认集合 = 有资格且 HIGH/MEDIUM；E2E 断言资格徽标、原因与默认勾选，代码无 `66` 硬编码 |
| P-24 | 结算缺总盈亏金额（R-17.1） | 用户只知道百分比，不知道赚了多少钱 | `settlementMetrics.ts`；`equity_curve` metrics | P1 | product/backend/frontend | 先冻结口径（Q10），后端增加金额字段 | 指标卡出现「总盈亏金额」；空值 `--`；hover 显示公式；E2E 断言金额/空值 |
| P-25 | 结算无两 Tab、无记录总视图（R-17.2/3） | 权益与记录混在一页；本人多账号无法汇总看 | `SettlementsView.vue:488-783`；列表按 `activeId` | P1 | product/frontend | 定 Tab 结构与总视图范围（Q11），再实现 | E2E：Tab 切换保留选中；总视图含多账号记录并标注账号；空/错误态正常 |
| P-26 | 结算明细/指标/导入仅 mock 证据（R-17.4/5/6） | 真实后端字段契约未证明，可能运行期不一致 | `backtest_settlement.spec.ts:568`（mock） | P2 | test/backend | 用真实结算文件 + 真实后端补 E2E | 1 条 E2E-REAL：导入→列表→权益→指标→详情；证据写入本文件 |
| P-27 | F-22/23/24/25/53 证据不成立需补测 | 策略列表刷新/竞态/版本预览/删除可能回归 | `strategies.spec.ts` 仅 4 用例 | P1 | test/frontend | 新增 `strategy-versions.spec.ts` / 扩 `strategies.spec.ts` | 断言版本列表/切换确认/删除确认/代码预览/刷新重拉；E2E 通过 |
| P-28 | 多周期独立周期与跨周期角色缺失（R-23） | 无法表达「看大做小/看小做大」；回测与实盘配置不同构 | 新建回测/实例只有一组 `signal_intervals` + 单 `execution_interval` | P1 | product/architect/backend/frontend | 先定配置形态与语义（Q18），再实现多周期配置、回测调度与报告映射 | 配置支持 n 个独立周期与角色；回测/实盘共用；「看大做小」「看小做大」各 1 个回测样例；报告显示周期来源；`vue-tsc` + 后端 pytest + E2E |

既有 P-01～P-16 全部保留（问题未关闭）；P-04（R-11 拆页）并入 P-19。

---

## 11. 需用户决策项（未定前不得升级状态）

| # | 决策点 | 选项 | 推荐 | 影响 |
|---|---|---|---|---|
| Q1 | U-15 副图/540 指什么 | A 分时副图 / B K 线留白 / C 两者 | C | P-08 |
| Q2 | 编辑器技术路线 | A CodeMirror/Monaco / B 增强 textarea | 视依赖政策定 | P-01 |
| Q3 | 扫描改造范围 | A 仅品种 / B 品种+参数+网格 | B | P-02 |
| Q4 | 策略更新止损语义 | A 新增 SDK API / B 明确非目标 | 待 architect | P-03 |
| Q5 | 「运行检查」深度 | A 语法/导入 / B 沙箱 dry-run | A 兜底 | P-16 |
| Q6 | 删除确认是否本轮 | A 做 / B 继续 DEFERRED | A | P-06/P-07 |
| Q7 | 结算每日自动导入 | A 升级 / B 保持可做则做 | B | P-15 |
| Q8 | R-11 是否接受同页两 Tab | A 接受（改需求） / B 拆页 | 由 Q9 一并定 | P-04/P-19 |
| Q9 | 真实券商双账号是否本轮 | A 继续 DEFERRED / B 提供账号 | A | W-MA-F |
| **Q10** | 结算「总盈亏金额」口径 | A 期末权益−期初权益 / B 平仓盈亏合计（含手续费） / C 含浮动盈亏 | A（与权益曲线同源）；B 作次级 | P-24/R-17.1 |
| **Q11** | 结算两 Tab 与总视图范围 | A Tab=权益/结算记录，总视图=本人多账号 / B 再加 admin 全量 / C 保持单账号 | A | P-25/R-17.2/3 |
| **Q12** | 回测「任务摘要压缩」形态 | A 主要指标一行 + 折叠次要 / B 固定摘要卡（6 指标精简） / C 保持现状只压缩头部 | A | P-22/R-11.5 |
| **Q13** | 内置回测周期/换月显示 | A 周期由 `interval_minutes` 推导、换月显「不适用」 / B 只显示「—」并加 tooltip / C 不显示换月指标 | A | P-21/R-11.12 |
| **Q14** | 流动性默认选择口径（已定，剩余数据缺口） | 已定：默认 = `retail_eligible=true` 且 `liquidity_tier∈{HIGH,MEDIUM}`，**不是**「66 个 HIGH」/单纯 HIGH+MEDIUM | 按已定口径实现 | P-23/R-20/R-21 |
| **Q15** | 回测日期范围是否本轮立项 | A 本轮 / B 下一批 | A（与 F-59 合并） | P-17/R-11.3 |
| **Q16** | 内置 `TREND_ATR` 内核是否保留 | A 保留为回测默认/扫描内核、用户入口走 R-22 副本 / B 全部改为用户副本、移除内置入口 / C 暂保留现状 | A（用户入口由 R-22 承接） | P-20/R-22 |
| **Q17** | 回测扫描多周期范围 | A 仅单周期（现状） / B 多信号周期 + 单执行周期 / C 完整多周期网格 | B | P-02/R-11.9 |
| **Q18** | 多周期配置形态与「看大做小/看小做大」定义 | A 每周期一条（周期+参数+角色：方向/入场/执行）/ B 固定两周期（大/小）+ 角色开关 / C 自由 DAG | 需 architect 先出数据模型；不猜规则 | P-28/R-23 |
| **Q19** | 默认策略副本初始化时机与模板 | A 新用户首次登录自动创建 / B 用户首次进入策略库时创建 / C 管理员手动发放；模板=内置 `TREND_ATR` 的副本/其他 | 需用户确认；不猜代码/参数 | P-20/R-22 |

### 11.1 仍无法冻结的决策 / 数据缺口（不猜具体名单）

| ID | 缺口 | 影响 | 需要谁提供 |
|---|---|---|---|
| D-01 | `retail_eligible` 五维数据源与阈值：交易权限（柜台/交易所）、合约价值、保证金率、交易时段、波动口径与更新频率 | R-21 无法实现默认选择；final list 无法冻结 | 用户 + architect/backend；**不猜具体散户名单** |
| D-02 | 多周期数据覆盖：目标品种在 1m/3m/5m/15m/60m/日线的可用历史与缺口 | R-23 回测样例与「看大做小/看小做大」可复现性 | backend/quant |
| D-03 | 默认策略副本的代码内容、参数、名称、初始化时机（Q19） | R-22 验收无法开始 | 用户 + product |
| D-04 | 六档 `liquidity_tier` 的最终命名与阈值（是否保留 `TIER_100K`/`TIER_500K` 名称） | R-20 只能标 PARTIAL | 用户 + backend |
| D-05 | 多周期语义与配置形态（Q18） | R-23 设计无法冻结 | 用户 + architect |
| D-06 | 回测/结算 Q10～Q13、Q15、Q17 仍未确认 | 对应 P-17/P-21/P-22/P-24/P-25 无法升级状态 | 用户 |

---

## 12. 唯一真相声明

- 本文件是**需求状态的唯一活矩阵**：§0 统计、§6/§7/§7.1 子项、§9 缺口为准；`product.md`/`backlog.md`
  中的进度摘要与本文冲突时，以本文为准（主 agent 同步）。
- **实际行为**只以代码、运行结果、测试证据为准；`page-actions.md` / `test-coverage.md`
  是证据输入，不定义需求状态；`baseline-findings.md` 是历史验收记录，**不回写**本矩阵。
- **冻结前必须用户确认**：§11 的 Q1～Q19（Q14 已只留数据缺口；Q18/Q19 为新增）。
- 本文件只做文档重整；`page-actions.md` / `test-coverage.md` 为未提交输入，
  合入时需一并提交，避免 ACT ID 悬空。
- **未改代码/DB/容器，未 commit**。
