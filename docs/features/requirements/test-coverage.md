# 页面/动作测试覆盖与动作验收清单（供 v2 FROZEN 矩阵）

> **性质**：test 角色只读验证产物。未改业务代码/DB/容器，未运行全量 E2E，未 commit。
> **需求状态基线**：`docs/features/requirements/current.md` `v2 FROZEN 2026-11-14`；
> 本文只作动作→测试覆盖的**证据输入**，不定义需求状态。
> **动作 ID 来源**：`docs/features/requirements/page-actions.md`（同日生成，规则 `<页面简称>-ACT-<两位序号>`；
> 该文件本身未提交）。本文不再自造页面动作前缀，直接沿用其 ID；inventory 未编号的展示态/缺失动作，
> 用 `*-STATE-*` / `*-MISSING-*` 明确标注为补充项。
> **判定依据**：仓库内测试文件与代码静态核对；不把“文档写了 DONE”当作覆盖证据（AGENTS #8）。

## 0. 方法与限制

- 只做静态核对：读 `frontend/src/router.ts`、`frontend/src/views/*.vue`、相关
  `components|stores|lib|api`，以及 `frontend/tests/*.spec.ts`、`frontend/tests/e2e/*.spec.ts`
  的用例名和断言。
- **未运行** Vitest/Playwright/真实行情；“覆盖判定”依据现有 spec 的断言范围，不代表当前全绿。
- 外部依赖（真实 CTP、SimNow 双账号、真实券商、B-007 结算格式）按 `BLOCKED` 记录，不判代码失败。
- 本文只回答“有没有测试、测到了什么、缺什么”，不修复缺口、不改验收口径。

### 0.1 测试资产快照（2026-11-14 静态统计）

| 项 | 实测 | 命令 |
|---|---:|---|
| Vitest spec 文件 | 57 | `find frontend/tests -maxdepth 1 -name '*.spec.ts' \| wc -l` |
| Vitest `it/test` 用例 | 469 | `grep -RhoE '\bit\(\|\btest\(' frontend/tests/*.spec.ts \| wc -l` |
| E2E spec 文件 | 25 | `find frontend/tests/e2e -name '*.spec.ts' \| wc -l` |
| E2E `test()` 用例 | 136 | `grep -RhoE '\btest(\.(skip\|only\|fixme))?\(' frontend/tests/e2e/*.spec.ts \| wc -l` |

> `docs/agents/test.md` 当前写“23 个 spec / 131 个 test”，与实测不一致；以本次为准，待主 agent 同步。
>
> **2026-11-22 门禁实测（覆盖快照口径）**：R0 **3429 passed**；隔离全量 E2E **191 passed / 3 skipped / 0 failed**（容量用例全量不播种时 skip，定向覆盖；证据 `backend/data/acceptance/20261122/wma-e/03-isolated-full-gate.log`）；`npx vue-tsc -b` 通过；E2E 命名门禁已加（spec 禁代号前缀，46 个 spec 通过）。`@real-feed` 走真实 lane、`@ctp` 仍 0 用例（真实 CTP lane OPEN）。

### 0.2 覆盖判定标签

| 标签 | 含义 |
|---|---|
| `E2E-REAL` | 真实浏览器 + 真实后端/真实业务接口（登录/数据由 E2E 播种或真实行情） |
| `E2E-MOCK` | 真实浏览器，但业务接口 `page.route` mock（证前端分支，不证后端契约） |
| `T1-ONLY` | 只有 Vitest 组件/纯函数测试，无真实浏览器 |
| `PARTIAL` | 有测试但只覆盖部分字段/分支/失败态 |
| `GAP` | 代码存在，但无对应用例 |
| `GAP-ERROR` | 无错误/失败/重试态用例 |
| `GAP-CONFIRM` | 无确认/取消用例，或功能本身无确认 |
| `FEATURE-MISSING` | 动作在代码中未实现（测试缺口同时也是功能缺口） |
| `BLOCKED` | 外部条件不可得，不判代码失败 |

### 0.3 与 PAGE-ACT 的对齐结论

- `page-actions.md` 就是矩阵 v2 的页面动作清单：共 313 条，ID 规则
  `<页面简称>-ACT-<两位序号>`（如 `BT-ACT-07`、`SYMBOL-ACT-06`、`STRATD-ACT-19`、`ACCT-ACT-12`）。
- 本文重点四页**逐条沿用这些 ID**；每条附「现有测试」「断言范围」「判定」「缺口」「矩阵锚点」。
- 以下动作在 inventory 中**没有 ID**，因为代码中不存在该交互（inventory §18 已判 MISSING）：
  - 回测日期区间：本文补 `BT-ACT-MISSING-01`；
  - 回测成交行点击定位 K 线：本文补 `BT-ACT-MISSING-02`。
- 以下展示态在 inventory 中归入“页面状态/只读展示”，无交互 ID；本文补 `SYMBOL-STATE-*`：
  - 行情 unavailable 全字段 `--`、分时成交量副图、unavailable+tick 闪烁、owner 只读。
- 若矩阵 v2 后续调整 inventory 编号，只需按“测试文件 + 断言范围”重排，语义不依赖本文编号。

---

## 1. 页面总览（测试资产 → 页面）

> **2026-11-20 双 lane 实跑**：真实行情 lane `market_quotes.spec.ts` **5 passed**（走 `run_e2e_real.sh`，
> 只跑 `@real-feed`/`@ctp`，不 seed 测试库）；`keepalive_soak`（6.0m）与 `worker_soak`（11.4m）真实 lane
> 各 1 passed（证据 `20261120/*`）。隔离 lane 默认排除真实标签，普通用例结果不再冒充真实链路证据。

| 页面 | 路由 | Vitest（`frontend/tests/`） | E2E（`frontend/tests/e2e/`） | 最高证据 |
|---|---|---|---|---|
| 登录 | `/login` | `auth.spec.ts`、`errors.spec.ts` | `app.spec.ts`、`error_feedback.spec.ts` | E2E-REAL |
| 初始化 | `/setup` | `setup_view.spec.ts` | 无 | T1-ONLY |
| 交易工作台 | `/dashboard` | `trading_desk.spec.ts`、`trading_desk_open_orders.spec.ts`、`owner_scope_pages.spec.ts`、`store.spec.ts`、`account_silent_refresh.spec.ts` | `account_context.spec.ts`、`open_orders.spec.ts`、`trade_detail.spec.ts`、`manual-close-async.spec.ts`、`follow_active_account.spec.ts`、`trading_desk.spec.ts`、`trading_desk_kline_drawer.spec.ts`、`app.spec.ts` | E2E-REAL / E2E-MOCK |
| 行情列表 | `/market` | `market_view.spec.ts` | `app.spec.ts`、`workbench.spec.ts`、`market-source.spec.ts`、`market_quotes.spec.ts` | E2E-REAL / E2E-MOCK |
| 品种详情 | `/market/:symbol` | `symbol_view.spec.ts`、`intraday.spec.ts`、`orderbook.spec.ts`、`order_panel.spec.ts`、`order.spec.ts`、`trade_markers.spec.ts`、`trade_detail_modal.spec.ts`、`protective.spec.ts` | `market_quotes.spec.ts`、`market-source.spec.ts`、`workbench.spec.ts`、`trade_detail.spec.ts`、`order_confirm.spec.ts`、`manual-close-async.spec.ts`、`protective_order_workflow.spec.ts`、`symbol_layout.spec.ts`、`symbol_layout_breakpoints.spec.ts`、`symbol_kline_interaction.spec.ts`、`symbol_realtime_burst.spec.ts`、`ui_regression_offline.spec.ts` | E2E-REAL / E2E-MOCK |
| 策略列表 | `/strategies` | `strategy_labels_view.spec.ts`、`strategies_double_submit.spec.ts`、`strategy_display.spec.ts`、`params_schema.spec.ts` | `strategies.spec.ts`、`strategies_submit_guard.spec.ts` | E2E-MOCK |
| 策略详情 | `/strategies/:strategyId` | `strategies_double_submit.spec.ts`、`strategy_labels_view.spec.ts`、`strategy_binding.spec.ts`、`risk_limits.spec.ts`、`params_schema.spec.ts` | `strategies.spec.ts`、`strategies-risk.spec.ts`、`strategies_submit_guard.spec.ts`、`strategy_ir_detail.spec.ts`、`strategy_wizard_create.spec.ts` | E2E-MOCK / E2E-REAL（risk/IR） |
| 回测 | `/backtest` | `backtest_scan.spec.ts`、`backtest_strategy_race.spec.ts`、`instrument_groups.spec.ts`、`params_schema.spec.ts`、`trade_markers.spec.ts` | `backtest.spec.ts`、`backtest_settlement.spec.ts`、`backtest_scan_permission.spec.ts`、`backtest_strategy_switch.spec.ts`、`backtest_cost.spec.ts`、`cost_profiles.spec.ts` | E2E-REAL（创建/扫描）+ E2E-MOCK |
| 结算 | `/settlements` | `settlement_metrics.spec.ts`、`file_text.spec.ts`、`owner_scope_pages.spec.ts`、`reconciliation*.spec.ts` | `backtest_settlement.spec.ts`（S-10）、`follow_active_account.spec.ts`、`ui_acceptance_offline.spec.ts` | E2E-MOCK / E2E-REAL（R-17.4/5/6） |
| 交易账号 | `/accounts` | `accounts_view.spec.ts`、`accounts_owner_scope.spec.ts`、`accounts_retained.spec.ts`、`accounts_reconciliation.spec.ts`、`account_usage.spec.ts`、`account_switch.spec.ts`、`ctp_session_profile.spec.ts` | `accounts.spec.ts`、`accounts_retained.spec.ts`、`accounts_switch_retained.spec.ts`、`account_context.spec.ts`、`account_trading_scope.spec.ts` | E2E-REAL（W-MA-E 真实后端） |
| 保护单（工作台 Tab） | `/dashboard`（保护单 Tab） | `protective.spec.ts`、`protective_modal.spec.ts`、`owner_scope_pages.spec.ts`、`reconciliation*.spec.ts` | `trading_desk_protective.spec.ts`、`protective_orders.spec.ts`（已迁移到工作台 Tab）、`protective_order_workflow.spec.ts`（同上）、`follow_active_account.spec.ts` | E2E-MOCK |
| 用户 | `/users` | `users_view.spec.ts`、`owner_scope.spec.ts` | `users.spec.ts` | E2E-REAL |
| 改密 | `/password` | `auth.spec.ts` | `password.spec.ts` | E2E-REAL |
| 404 | 任意未知路径 | 无 | `error_feedback.spec.ts`、`app.spec.ts` | E2E-REAL |

---

## 2. BacktestView（重点）

代码入口：`frontend/src/views/BacktestView.vue`（1677 行）。
测试资产：`e2e/backtest.spec.ts`（真实后端创建/扫描）、`e2e/backtest_settlement.spec.ts`（mock 列表/详情/失败态）、
`e2e/backtest_scan_permission.spec.ts`、`e2e/backtest_strategy_switch.spec.ts`、
`tests/backtest_scan.spec.ts`、`tests/backtest_strategy_race.spec.ts`、`tests/instrument_groups.spec.ts`、
`tests/params_schema.spec.ts`、`tests/trade_markers.spec.ts`。

| 动作 ID | 动作 | 现有测试 | 断言范围 | 判定 | 缺口 | 矩阵锚点 |
|---|---|---|---|---|---|---|
| BT-ACT-01 | 顶部「对比 N」 | `e2e/backtest.spec.ts:45` | 勾选 2 条 → “对比 2” → 弹窗总收益行 | `E2E-REAL` | 少于 2 条 disabled、超过 3 条警告、部分报告缺失未测 | S-09 |
| BT-ACT-02 | 顶部「刷新」 | 无 | — | `GAP` | 未测刷新后列表+当前详情同时重载/失败 | F-26 |
| BT-ACT-03 | 顶部「新建回测」 | `e2e/backtest_settlement.spec.ts:506`；`e2e/backtest.spec.ts:45` | 弹窗可见；标题/内置策略选项；品种默认勾选与 schema 参数渲染 | `E2E-MOCK` | 打开时策略/品种加载失败重试未测 | S-09/R-04 |
| BT-ACT-04 | 列表错误「重试」 | 无 | — | `GAP-ERROR` | 无 500→错误条→重试用例 | S-09 |
| BT-ACT-05 | admin「范围」 | 无直接用例；`tests/backtest_scan.spec.ts:129` 仅断言普通用户无 scope | 普通用户不渲染 scope | `PARTIAL` | 我的/全部/指定用户切换、清空详情未测 | P2-01 |
| BT-ACT-06 | admin「指定用户」 | 无 | — | `GAP` | 无 owner 请求参数、候选空/切换用例 | P2-01 |
| BT-ACT-07 | 任务行点击/详情切换 | `e2e/backtest_settlement.spec.ts:298`（含切换失败）；`e2e/backtest.spec.ts:45` | 详情标题/6 指标/权益/成交/切任务清空旧详情；旧响应不覆盖 | `E2E-REAL` | 当前任务重复点重试未单独断言 | S-09/F-85 |
| BT-ACT-08 | 任务行复选框 | `e2e/backtest.spec.ts:45` | 勾选 2 条后对比按钮计数 | `E2E-REAL` | 超过 3 条 toast/取消勾选未测 | S-09 |
| BT-ACT-09 | 任务行「取消」 | `e2e/backtest_settlement.spec.ts:298` | 取消确认弹窗含 run_id；未确认不发请求；确认调用一次 | `E2E-MOCK` | 真实后端取消、失败 toast 未测 | F-29 |
| BT-ACT-10 | 详情错误「重试」 | `e2e/backtest_settlement.spec.ts:350-504`（4 用例） | 报告失败/首包 500/切换失败；错误可见；重试恢复；不显示旧详情 | `E2E-MOCK` | 网络断开/超时未测 | S-09/F-85 |
| BT-ACT-11 | 「导出 JSON」 | `e2e/backtest.spec.ts:45` | 下载文件名 `${runId}.json` | `E2E-REAL` | 下载内容字段未断言 | S-09 |
| BT-ACT-12 | 「导出 CSV」 | 无 | — | `GAP` | 无下载/文件名/BOM/空成交隐藏用例 | S-09 |
| BT-ACT-13 | 「参数扫描」 | `tests/backtest_scan.spec.ts:123-133`；`e2e/backtest_scan_permission.spec.ts:76-101`；`e2e/backtest.spec.ts:45` | admin 可见；普通用户无按钮/无 scope；打开弹窗标题 | `E2E-MOCK` | 入口仅 admin 已覆盖；预填值未断言 | F-28 |
| BT-ACT-14 | 详情「取消」 | 同 BT-ACT-09 | 运行中才能看到取消；确认流 | `E2E-MOCK` | 与列表取消同缺口 | F-29 |
| BT-ACT-15 | Tab「交易明细」 | `e2e/backtest_settlement.spec.ts:298` | 共 2 笔、2 行成交、时间/品种/方向/开平/手数/价格/手续费/盈亏列存在 | `E2E-MOCK` | 单元格值未逐项断言；空态未测 | R-11 |
| BT-ACT-16 | Tab「K 线买卖点」 | `e2e/backtest_settlement.spec.ts:298`；`tests/trade_markers.spec.ts` | canvas 可见；图例；`未叠加指标`；数据层颜色/对齐 | `PARTIAL` | marker 实际数量/颜色/位置未断言 | R-11/R-18 |
| BT-ACT-17 | 交易明细错误「重试」 | 无 | — | `GAP-ERROR` | 无成交接口失败→错误条→重试用例 | C17 |
| BT-ACT-18 | 成交分页页码 | `e2e/backtest_settlement.spec.ts:331` | 仅初始 `offset=0&limit=200` | `GAP` | 翻页、切换任务回第 1 页未测 | C17 |
| BT-ACT-19 | 成交每页条数 | 无 | — | `GAP` | 100/200/500 切换未测 | C17 |
| BT-ACT-20 | K 线「品种」下拉 | 无 | — | `GAP` | 多品种切换、bars 请求参数未测 | R-11 |
| BT-ACT-21 | K 线「周期」下拉 | 无 | — | `GAP` | 日线/60m/15m/1m 切换未测 | R-11 |
| BT-ACT-22 | 回测 K 线主图指标 | 无 | — | `GAP` | 默认不叠加已在 BT-ACT-16 间接断言；指标切换未测 | R-18 |
| BT-ACT-23 | 回测 K 线「齿轮」 | 无 | — | `GAP` | 参数浮层未测 | — |
| BT-ACT-24 | 回测 K 线副图下拉 | 无 | — | `GAP` | MACD/KDJ/RSI/无 未测 | — |
| BT-ACT-25 | 新建「策略」 | `e2e/backtest_settlement.spec.ts:506`；`e2e/backtest_strategy_switch.spec.ts:71`；`tests/backtest_strategy_race.spec.ts:208` | 用户策略加载版本；A→B 快速切换旧响应不覆盖；提交 payload 属 B | `E2E-MOCK` | 策略加载失败弹窗内提示未测 | F-101 |
| BT-ACT-26 | 新建「策略版本」 | 同 BT-ACT-25 | 版本选择/schema 参数联动；切换清空草稿 | `E2E-MOCK` | 版本选择后参数重置未单独断言 | F-101 |
| BT-ACT-27 | 新建「品种」树 | `e2e/backtest_settlement.spec.ts:506`；`tests/instrument_groups.spec.ts` | 高/中流动性默认勾选、低流动性不选；rb/cu/i 分组 | `E2E-MOCK` | 搜索、至少一个校验、加载失败重试未测 | R-02 |
| BT-ACT-28 | 新建「信号周期」 | 无 | — | `GAP` | 用户策略必填/多选未测 | R-09 |
| BT-ACT-29 | 新建「执行周期」 | 无 | — | `GAP` | 1m/3m/5m 未测 | R-09 |
| BT-ACT-30 | 新建「周期」（内置） | 无 | — | `GAP` | 日线/15m/1m 未测 | S-09 |
| BT-ACT-31 | 新建「初始资金」 | 无 | — | `GAP` | >0 校验未测 | S-09 |
| BT-ACT-32 | 新建「单笔风险比例」 | `e2e/backtest_settlement.spec.ts:506` | 字段存在、独立说明文案 | `PARTIAL` | 输入/非法值/提交值未测 | R-04 |
| BT-ACT-33 | 新建「止损倍数」 | 同 BT-ACT-32 | 字段存在、独立说明文案 | `PARTIAL` | 输入/非法值未测 | R-04 |
| BT-ACT-34 | 参数枚举 | 无 | — | `GAP` | schema 枚举渲染/提交未测 | R-03 |
| BT-ACT-35 | 参数布尔 | 无 | — | `GAP` | 同上 | R-03 |
| BT-ACT-36 | 参数数字 | `e2e/backtest_settlement.spec.ts:506`；`tests/params_schema.spec.ts` | `快线周期` 数字字段渲染；min/max/step 单测 | `PARTIAL` | 页面输入/越界错误未测 | R-03 |
| BT-ACT-37 | 参数文本 | 无 | — | `GAP` | 文本参数未测 | R-03 |
| BT-ACT-38 | 「提交回测」 | 无 UI 提交；`e2e/backtest.spec.ts:45` 只用 `page.request.post` 创建 | 未点击提交按钮 | `GAP` | 成功 toast/刷新选中/校验失败/422 均未测 | S-09 |
| BT-ACT-39 | 新建「取消」 | `e2e/backtest.spec.ts:45` | 点“取消”关闭弹窗 | `E2E-REAL` | 提交中禁用关闭未测 | S-09 |
| BT-ACT-40 | 品种加载失败「重试」 | 无 | — | `GAP-ERROR` | 无失败→错误→重试用例 | R-02 |
| BT-ACT-41 | 取消确认「保留任务」 | 无 | — | `GAP` | 未测取消后不发 cancel | F-29 |
| BT-ACT-42 | 取消确认「确认取消」 | `e2e/backtest_settlement.spec.ts:298` | 确认后 cancel 调用一次 | `E2E-MOCK` | 失败 toast/真实后端未测 | F-29 |
| BT-ACT-43 | 扫描「品种」 | `e2e/backtest.spec.ts:45`（使用预填值） | 真实扫描成功使用预填品种 | `PARTIAL` | 未编辑逗号品种；空数组后端校验未测 | R-02/P-02 |
| BT-ACT-44 | 扫描「周期」 | 无 | — | `GAP` | 日线/15m/1m 切换未测 | R-03 |
| BT-ACT-45 | 扫描「基础参数 JSON」 | `e2e/backtest.spec.ts:45`（预填未改） | 预填参数参与真实扫描 | `PARTIAL` | 编辑/非法 JSON 未测 | R-03/P-02 |
| BT-ACT-46 | 扫描「扫描网格 JSON」 | `e2e/backtest.spec.ts:45` | 填 `{"fast_window":[5]}` 后提交成功 | `E2E-REAL` | 空对象/非对象/超过 2 个参数未测 | R-03/P-02 |
| BT-ACT-47 | 扫描「资金/风险/止损」 | 无 | — | `GAP` | 三个输入未编辑/无校验 | R-03 |
| BT-ACT-48 | 扫描「开始扫描」 | `e2e/backtest.spec.ts:45`；`tests/backtest_scan.spec.ts:135` | 结果行出现；长请求取消退出 loading | `E2E-REAL` | 失败错误在弹窗、空结果未测 | F-28/U-07 |
| BT-ACT-49 | 扫描「取消扫描」 | `tests/backtest_scan.spec.ts:135` | abort、退出 loading、取消入口消失、无错误提示 | `T1-ONLY` | 无真实浏览器点击取消 | U-07 |
| BT-ACT-50 | 扫描「关闭」 | `e2e/backtest.spec.ts:45` | 点“关闭”关闭弹窗 | `E2E-REAL` | 关闭时在途请求 abort 未测 | U-07 |
| BT-ACT-51 | 换月事件折叠 | 无 | — | `GAP` | 无展开/收起/无事件不渲染用例 | R-18 |
| BT-ACT-MISSING-01 | 回测日期区间（inventory 无 ID） | 无 | — | `FEATURE-MISSING` | `BacktestView` 新建表单与 `BacktestJobPayload` 无 `start/end/date`；列表只显示 `created_at`；F-59、inventory §18.1 | F-59 |
| BT-ACT-MISSING-02 | 成交行点击定位 K 线（inventory 无 ID） | 无 | — | `FEATURE-MISSING` | 成交行无 `@click`/无 `selectedTrade`；`focusTs=markers[0]`；回测 marker 无 `trade_pk` 热区；inventory §18.2 | R-11 |

### 2.1 BacktestView 重点结论

- **列表/详情主路径有真实浏览器证据**：`backtest.spec.ts` 用真实后端创建任务并走列表→详情→对比→导出→扫描；
  `backtest_settlement.spec.ts` 用 mock 覆盖取消确认、首包失败、报告失败、切换失败。详情错误态覆盖最好。
- **“日期”是功能缺口**：不是“时间列没测”而是页面/接口都没有起止日期；`BT-ACT-MISSING-01` 判 MISSING，
  不能以 `created_at` 显示代替。
- **“成交行→K 线定位”是功能缺口**：`BT-ACT-MISSING-02` 判 MISSING；现有 `focusTs` 只定位第一笔标记。
- **大量表单字段零测试**：信号周期、执行周期、内置周期、初始资金、参数枚举/布尔/文本、扫描品种/周期/资金风险止损。
- **UI 提交回测零测试**：真实创建绕过弹窗按钮，`BT-ACT-38` 无成功/失败/校验证据。
- **分页/K 线下拉/换月折叠零测试**：`BT-ACT-18~24`、`BT-ACT-51`。

---

## 3. SymbolView（重点）

代码入口：`frontend/src/views/SymbolView.vue`（759 行）、`TimeShareChart.vue`、`OrderBook.vue`、
`OrderPanel.vue`、`KLineChart.vue`、`ProtectiveOrderModal.vue`。
测试资产：`tests/symbol_view.spec.ts`、`tests/intraday.spec.ts`、`tests/orderbook.spec.ts`、
`tests/order_panel.spec.ts`、`tests/order.spec.ts`、`tests/trade_markers.spec.ts`、
`tests/trade_detail_modal.spec.ts`、`tests/protective.spec.ts`；
`e2e/market_quotes.spec.ts`、`e2e/market-source.spec.ts`、`e2e/workbench.spec.ts`、
`e2e/trade_detail.spec.ts`、`e2e/order_confirm.spec.ts`、`e2e/manual-close-async.spec.ts`、
`e2e/protective_order_workflow.spec.ts`。

| 动作 ID | 动作 | 现有测试 | 断言范围 | 判定 | 缺口 | 矩阵锚点 |
|---|---|---|---|---|---|---|
| SYMBOL-ACT-01 | 「分时」模式 | `e2e/workbench.spec.ts:60`；`e2e/market_quotes.spec.ts:249` | 按钮 active；分时图可见；夜盘 bars 填充/tick 接续（dataset） | `E2E-REAL` | 右侧 tick 断言依赖交易时段；无 tick 空态未测 | S-02/F-72 |
| SYMBOL-ACT-02 | 「K线」模式 | `e2e/workbench.spec.ts:60` | 切回 K 线按钮 active；日线按钮可见 | `E2E-REAL` | 无 bars 空态/加载失败未测 | S-02 |
| SYMBOL-ACT-03 | 周期按钮组 | `e2e/workbench.spec.ts:60` | 仅断言“日线”按钮存在 | `PARTIAL` | 各周期点击、bars 请求 interval、旧响应竞态未测 | S-02/F-84 |
| SYMBOL-ACT-04 | 「保护单」入口 | `e2e/protective_order_workflow.spec.ts:162/190` | 详情页入口打开弹窗；无持仓禁建；不可执行时 disabled | `E2E-MOCK` | 真实行情不可执行时按钮 title/禁用仅有 E2E mock | R-12/F-80-C |
| SYMBOL-ACT-05 | 成交标记 hover | `e2e/trade_detail.spec.ts:275`（点击定位，未显式 hover） | 标记按周期定位；点击打开详情 | `PARTIAL` | hover tooltip 内容/热区未断言 | R-06/S-07 |
| SYMBOL-ACT-06 | 成交标记点击 | `e2e/trade_detail.spec.ts:275` | 点标记打开同一成交详情；平多/平空区分 | `E2E-MOCK` | 无 `trade_pk` 标记不可点未测 | R-06 |
| SYMBOL-ACT-07 | 拖线松手 | `e2e/protective_order_workflow.spec.ts:408` | 二次确认、取消回弹、越界回弹、亮暗主题 | `E2E-MOCK` | canvas 坐标依赖；策略维护/旧 trailing 只读另有断言 | R-12 |
| SYMBOL-ACT-08 | 拖线「确认更新」 | `e2e/protective_order_workflow.spec.ts:76` | PATCH 成功读回新值；失败保留旧值；弹窗内错误 | `E2E-MOCK` | K 线拖 OCO 只改单腿（P-05），非本动作测试缺口 | R-12/P-05 |
| SYMBOL-ACT-09 | 拖线「取消」 | `e2e/protective_order_workflow.spec.ts:408` | 取消后回弹真实价格 | `E2E-MOCK` | 无 | R-12 |
| SYMBOL-ACT-10 | 拖线错误关闭 | 无 | — | `GAP` | 无 5s 自动消失/手动关闭断言 | U-06 |
| SYMBOL-ACT-11 | 主图指标多选 | 无 | — | `GAP` | MA/EMA/BOLL 叠加/移除未测 | — |
| SYMBOL-ACT-12 | 主图「齿轮」 | 无 | — | `GAP` | 指标参数浮层未测 | — |
| SYMBOL-ACT-13 | 副图下拉 | 无 | — | `GAP` | 无/MACD/KDJ/RSI 未测 | — |
| SYMBOL-ACT-14 | 副图「齿轮」 | 无 | — | `GAP` | 同上 | — |
| SYMBOL-ACT-15 | 参数浮层「保存」 | 无 | — | `GAP` | 本地/远端保存、非法值回退未测 | — |
| SYMBOL-ACT-16 | 参数浮层「恢复默认」 | 无 | — | `GAP` | 未测 | — |
| SYMBOL-ACT-17 | 参数浮层「取消」/遮罩 | 无 | — | `GAP` | 未测 | — |
| SYMBOL-ACT-18 | 画布滚动/缩放/十字光标 | 无 | — | `GAP` | 真实浏览器图表交互未测 | — |
| SYMBOL-ACT-19 | 分时图 hover | 无 | — | `GAP` | tooltip 时间/价格/均价/成交量未断言 | F-44 |
| SYMBOL-ACT-20 | 持仓错误「重试」 | 无 | — | `GAP-ERROR` | 无持仓/保护单加载失败→重试用例 | W3-03 |
| SYMBOL-ACT-21 | 无激活账号「前往交易账号页」 | 无 | — | `GAP` | 空态显示有代码，跳转未测 | S-01 |
| SYMBOL-ACT-22 | 价型「对价」 | `e2e/order_confirm.spec.ts:99`；`tests/order.spec.ts` | 三键（买开/卖开/平仓）与平仓方向选择沿用价型；对手价取买卖一 | `E2E-MOCK` | 开仓对价 UI 未单独断言 | R-07 |
| SYMBOL-ACT-23 | 价型「挂价」 | `e2e/workbench.spec.ts:35`；`tests/order.spec.ts` | 挂价输入并打开买开确认 | `E2E-REAL` | 价格非正/空值错误未测 | R-07 |
| SYMBOL-ACT-24 | 价型「市价」 | `e2e/order_confirm.spec.ts:43`；`tests/order_panel.spec.ts:390` | 默认市价；确认框/数量 | `E2E-MOCK` | 市价文案未单独断言 | R-07 |
| SYMBOL-ACT-25 | 价型「最新价」 | `tests/order.spec.ts:71` | payload 取 last | `T1-ONLY` | 无页面 E2E | R-07 |
| SYMBOL-ACT-26 | 限价输入 | `e2e/workbench.spec.ts:35` | 填 3000 后买开确认 | `E2E-REAL` | 非正/空值校验未测 | R-07 |
| SYMBOL-ACT-27 | 止损价（开仓可选） | `tests/order.spec.ts:167` | payload 不携带已下线移动止损；开仓保护价逻辑单测 | `T1-ONLY` | 页面输入/提交未测 | R-08 |
| SYMBOL-ACT-28 | 止盈价（开仓可选） | 同 SYMBOL-ACT-27 | 同上 | `T1-ONLY` | 同上 | R-08 |
| SYMBOL-ACT-29 | 数量「−10」 | `e2e/order_confirm.spec.ts:43`；`tests/order_panel.spec.ts:438` | 快捷键存在/钳制 1–1000 | `E2E-MOCK` | 边界 1/1000 禁用未逐项断言 | R-07 |
| SYMBOL-ACT-30 | 数量「−5」 | 同 SYMBOL-ACT-29 | 同上 | `E2E-MOCK` | 同上 | R-07 |
| SYMBOL-ACT-31 | 数量输入 | `e2e/order_confirm.spec.ts:43`；`tests/order_panel.spec.ts` | 整数归一/清空/小数 | `E2E-MOCK` | 上限 1000/非数字未测 | R-07 |
| SYMBOL-ACT-32 | 数量「+5」 | 同 SYMBOL-ACT-29 | 同上 | `E2E-MOCK` | 同上 | R-07 |
| SYMBOL-ACT-33 | 数量「+10」 | 同 SYMBOL-ACT-29 | 同上 | `E2E-MOCK` | 同上 | R-07 |
| SYMBOL-ACT-34 | 平仓合约选择 | `tests/order_panel.spec.ts:572` | 多合约默认最大持仓、可切换；提交持仓合约 | `T1-ONLY` | 无 E2E 下拉操作 | F-03 |
| SYMBOL-ACT-35 | 「买开」 | `e2e/workbench.spec.ts:35`；`e2e/order_confirm.spec.ts:43` | 打开确认框；可取消；失败只 toast | `E2E-REAL` | 真实提交在 B-002 外部证据，不在本 spec | S-03 |
| SYMBOL-ACT-36 | 「卖开」 | `tests/order.spec.ts:104`；`tests/order_panel.spec.ts` | payload SHORT/OPEN；确认文案 | `T1-ONLY` | 无 E2E 卖开点击 | S-03 |
| SYMBOL-ACT-37 | 「平仓」（自动平多） | `e2e/order_confirm.spec.ts:43`；`e2e/manual-close-async.spec.ts` | 异步平仓、确认后立即关闭、失败 toast、无任务 UI | `E2E-MOCK` | 真实平仓在 F-10 外部证据 | S-04/F-10 |
| SYMBOL-ACT-38 | 「平仓」（自动平空/双边选择） | `e2e/order_confirm.spec.ts:43` | 平空方向/可平量 0 禁用/沿用价型 | `E2E-MOCK` | 真实平空在 B-002/F-01 外部证据 | S-04/F-01 |
| SYMBOL-ACT-39 | 下单确认「确认提交」 | `e2e/order_confirm.spec.ts`；`e2e/manual-close-async.spec.ts` | 提交后行为、失败 toast、可平量复核 | `E2E-MOCK` | 开仓等待结果/平仓 fire-and-forget 的时序未全断言 | S-03/S-04 |
| SYMBOL-ACT-40 | 确认「取消」/ESC/遮罩 | `e2e/workbench.spec.ts:35`；`e2e/order_confirm.spec.ts` | 取消后弹窗关闭、不提交 | `E2E-REAL` | ESC/遮罩/提交中不可关闭未逐项测 | F-65 |
| SYMBOL-ACT-41 | 确认错误自动消失 | `e2e/error_feedback.spec.ts:92`；`e2e/order_confirm.spec.ts:184` | 平仓失败 toast 5s 消失、无 API 原文 | `E2E-MOCK` | 确认框内错误条自动消失未测 | U-06/F-109 |
| SYMBOL-ACT-42 | 面板无账号「前往交易账号页」 | 无 | — | `GAP` | 无跳转/按钮禁用面包用例 | S-01 |
| SYMBOL-ACT-43 | 保护单弹窗「合约」 | `tests/protective.spec.ts:160`；`e2e/protective_order_workflow.spec.ts` | 只列有持仓合约、去重、方向/数量联动 | `PARTIAL` | E2E 未逐项操作合约下拉 | R-12 |
| SYMBOL-ACT-44 | 保护单「数量」 | `tests/protective.spec.ts:133` | 不超过持仓整数；字段错误 | `T1-ONLY` | 无 E2E 数量校验 | R-12 |
| SYMBOL-ACT-45 | 保护单「OCO 成组」 | `e2e/protective_order_workflow.spec.ts:162` | OCO 成组创建两次 POST 同组 | `E2E-MOCK` | 取消 OCO 回到单腿未测 | R-12 |
| SYMBOL-ACT-46 | 保护单「类型」 | `tests/protective.spec.ts`；`e2e/protective_order_workflow.spec.ts:202` | 止损/止盈切换；越界拦截 | `PARTIAL` | E2E 类型切换未逐项断言 | R-12 |
| SYMBOL-ACT-47 | 保护单「触发价」 | `tests/protective.spec.ts:76`；`e2e/protective_order_workflow.spec.ts:202` | tick 对齐、多/空边界、越界中文原因 | `E2E-MOCK` | 真实 tick_size 缺失/精度未测 | R-12 |
| SYMBOL-ACT-48 | OCO「止损价」 | `tests/protective.spec.ts:76`；`e2e/protective_order_workflow.spec.ts:162` | 多头 ≤ 均价−tick、空头反向；越界 | `E2E-MOCK` | 同 tick 缺失边界 | R-12 |
| SYMBOL-ACT-49 | OCO「止盈价」 | 同 SYMBOL-ACT-48 | 多头 ≥ 均价+tick、空头反向 | `E2E-MOCK` | 同上 | R-12 |
| SYMBOL-ACT-50 | 保护单「创建」 | `e2e/protective_order_workflow.spec.ts:162` | OCO 两次 POST 同组；无持仓禁建；越界不发请求 | `E2E-MOCK` | OCO 第二腿失败自动撤销第一腿未测 | R-12 |
| SYMBOL-ACT-51 | 保护单「取消」/ESC/遮罩 | `e2e/protective_order_workflow.spec.ts` | 关闭弹窗、账号切换关闭 | `E2E-MOCK` | ESC/遮罩/提交中不可关闭未逐项测 | R-12 |
| SYMBOL-ACT-52 | 保护单错误/无持仓提示 | `e2e/protective_order_workflow.spec.ts:190` | 无持仓提示且提交禁用；错误优先 | `E2E-MOCK` | 错误与无持仓同时出现未测 | R-12 |
| SYMBOL-STATE-01 | 行情 unavailable：头部全字段 `--` | `tests/symbol_view.spec.ts:130`；`e2e/market-source.spec.ts:176` | 8 字段 `--`；不混排旧值；徽标“行情不可用”；五档 0；开仓/保护单 disabled | `E2E-MOCK` | 真实 CTP 无行情未复现；quote API 网络失败未测 | R-16/F-80-C |
| SYMBOL-STATE-02 | 分时成交量副图 | `tests/intraday.spec.ts:110-150`（数据层）；`tests/symbol_view.spec.ts:97`（stub）；`e2e/market_quotes.spec.ts:249`（仅 dataset） | tick 首点量差分/均价/VWAP 单测；E2E 未断言成交量柱/副图高度/tooltip | `T1-ONLY` | P-08/U-15：副图空白/固定高度未真实复现；无 UI 断言 | U-15/P-08 |
| SYMBOL-STATE-03 | 行情 unavailable + tick 闪烁稳定性 | `frontend/tests/e2e/market-flicker.spec.ts` | REST `unavailable` 后注入无 quality/显式 unavailable 的 SSE tick，价格保持 `--`、徽标不闪回、`applied≥1` | `E2E-MOCK` | 真实 CTP 无行情未复现（F-80-C 按用户决定跳过） | F-80-E/P-09 |
| SYMBOL-STATE-04 | owner 只读（隐藏下单面板） | 无 | — | `GAP` | `owner_scope_pages` 不覆盖 SymbolView；E2E 未测只读横幅/面板隐藏 | P2-01 |

### 3.1 SymbolView 重点结论

- **行情 unavailable 的静态展示覆盖较好**：Vitest 逐字段 `--` + E2E 徽标/禁用/五档为空，可防“价格 -- 但旧量残留”。
- **分时成交量副图只有数据层测试**：`intraday.spec.ts` 证明 volume/均价正确，但 `SymbolView` 单测 stub 掉
  `TimeShareChart`，E2E 只读 `data-bars/tick/points`，未断言成交量柱/副图高度/tooltip；P-08 仍为 `T1-ONLY`。
- **“unavailable + tick 闪烁”零自动化证据**：`market-flicker.spec.ts` 不存在；`quote.spec.ts` 只是纯函数。
- **图表交互大面积零测试**：指标多选、齿轮参数、副图切换、缩放/十字光标、分时 hover 均无用例。
- **K 线成交标记/拖线覆盖较好**：`trade_detail.spec.ts` 与 `protective_order_workflow.spec.ts` 覆盖点击/拖线/确认/失败；
  但 OCO 拖线单腿问题（P-05）是功能缺口，不是测试缺口。

---

## 4. Strategies（重点：列表 + 详情）

代码入口：`StrategiesView.vue`（602 行）、`StrategyDetailView.vue`（1615 行）。
测试资产：`e2e/strategies.spec.ts`、`e2e/strategies-risk.spec.ts`、`e2e/strategies_submit_guard.spec.ts`、
`tests/strategies_double_submit.spec.ts`、`tests/strategy_labels_view.spec.ts`、
`tests/strategy_display.spec.ts`、`tests/strategy_binding.spec.ts`、`tests/risk_limits.spec.ts`、
`tests/params_schema.spec.ts`。

### 4.1 策略列表 `/strategies`（STRAT-ACT-01～16）

| 动作 ID | 动作 | 现有测试 | 断言范围 | 判定 | 缺口 | 矩阵锚点 |
|---|---|---|---|---|---|---|
| STRAT-ACT-01 | 「刷新」 | 无 | — | `GAP` | 刷新列表+实例、失败错误条未测 | F-22 |
| STRAT-ACT-02 | 「新建策略」 | `e2e/strategies_submit_guard.spec.ts:68` | 打开弹窗 | `E2E-MOCK` | 默认代码/表单重置未断言 | S-08 |
| STRAT-ACT-03 | 错误条「重试」 | 无 | — | `GAP-ERROR` | 无列表/实例请求失败→重试用例 | S-08 |
| STRAT-ACT-04 | admin「范围」 | 无 | — | `GAP` | 我的/全部/指定用户切换未测 | P2-01 |
| STRAT-ACT-05 | admin「指定用户」 | 无 | — | `GAP` | 用户下拉/空候选未测 | P2-01 |
| STRAT-ACT-06 | 策略行点击 | `e2e/strategies.spec.ts:97` | 点击 `.strategy-item` 后进入详情并渲染实例 Tab | `E2E-MOCK` | URL/返回列表未断言 | S-08 |
| STRAT-ACT-07 | 行内「启动」 | 无 | — | `GAP` | 成功/无激活账号 toast/部分失败/busy 均未测 | F-22/F-24 |
| STRAT-ACT-08 | 行内「停止」 | 无 | — | `GAP` | 停止成功/部分失败未测 | F-22/F-24 |
| STRAT-ACT-09 | 行内「详情」 | `e2e/strategies.spec.ts:97`（点击整行，不是按钮） | 进入详情 | `PARTIAL` | 未单独点“详情”按钮/`@click.stop` 未测 | S-08 |
| STRAT-ACT-10 | 新建「策略名称」 | 无 | — | `GAP` | 空名称校验未测 | S-08 |
| STRAT-ACT-11 | 新建「品种」 | 无 | — | `GAP` | 逗号品种/空品种未测 | R-09 |
| STRAT-ACT-12 | 新建「参数 schema JSON」 | `tests/params_schema.spec.ts`（解析函数，不是弹窗） | schema 解析/校验纯函数 | `T1-ONLY` | 弹窗 JSON 编辑/错误定位未测 | R-09 |
| STRAT-ACT-13 | 新建「默认参数 JSON」 | 无 | — | `GAP` | JSON 编辑/错误未测 | R-09 |
| STRAT-ACT-14 | 新建「策略代码」 | 无 | — | `GAP` | 代码文本域/空代码校验未测 | R-01 |
| STRAT-ACT-15 | 新建「创建」 | `e2e/strategies_submit_guard.spec.ts:68`；`tests/strategies_double_submit.spec.ts:161`；`tests/strategy_labels_view.spec.ts:209` | 双击只发一次 POST；成功提示中文 | `E2E-MOCK` | 创建成功后跳详情/列表刷新、失败留在弹窗未测 | F-102/U-13 |
| STRAT-ACT-16 | 新建「取消」/关闭 | 无 | — | `GAP` | 取消清空/提交中可关闭（inventory §18.12）未测 | S-08 |

### 4.2 策略详情 `/strategies/:strategyId`（STRATD-ACT-01～42）

| 动作 ID | 动作 | 现有测试 | 断言范围 | 判定 | 缺口 | 矩阵锚点 |
|---|---|---|---|---|---|---|
| STRATD-ACT-01 | 「← 策略库」 | 无 | — | `GAP` | 返回列表未测 | S-08 |
| STRATD-ACT-02 | 「刷新」 | 无 | — | `GAP` | 详情+实例重载/失败未测 | F-22 |
| STRATD-ACT-03 | 错误条「重试」 | 无 | — | `GAP-ERROR` | 无详情 500/404→重试用例 | S-08 |
| STRATD-ACT-04 | 历史版本行点击 | 无 | — | `GAP` | 版本切换编辑内容/运行中只读未测 | F-25/R-09 |
| STRATD-ACT-05 | 版本行「代码」 | 无 | — | `GAP` | 只读源码预览打开/内容/关闭未测 | F-25 |
| STRATD-ACT-06 | 版本行「设为当前」 | 无 | — | `GAP` | 确认/成功 toast/运行中拦截/失败未测 | R-09 |
| STRATD-ACT-07 | 版本行「删除」 | 无 | — | `GAP-CONFIRM` | 确认/取消/409/运行中拦截未测 | F-53 |
| STRATD-ACT-08 | Tab「参数」 | `tests/params_schema.spec.ts` | schema 渲染/校验纯函数 | `T1-ONLY` | 页面表单渲染/只读未测 | R-09 |
| STRATD-ACT-09 | Tab「源码」 | 无 | — | `GAP` | 文本域渲染/只读禁用未测 | R-01 |
| STRATD-ACT-10 | Tab「运行实例」 | `e2e/strategies.spec.ts:148` | 实例绑定/环境/未绑定/历史 SHADOW/启动被拒 | `E2E-MOCK` | 空实例 Tab 未测 | B-016 |
| STRATD-ACT-11 | 参数数字输入 | `tests/params_schema.spec.ts` | 数字校验纯函数 | `T1-ONLY` | 页面输入/越界未测 | R-09 |
| STRATD-ACT-12 | 参数布尔开关 | 无 | — | `GAP` | 未测 | R-09 |
| STRATD-ACT-13 | 参数枚举下拉 | 无 | — | `GAP` | 未测 | R-09 |
| STRATD-ACT-14 | 参数字符串输入 | 无 | — | `GAP` | 未测 | R-09 |
| STRATD-ACT-15 | 参数页「编辑源码/schema」 | 无 | — | `GAP` | 跳 Tab 未测 | R-01 |
| STRATD-ACT-16 | 源码文本域 | 无 | — | `FEATURE-MISSING` | 仍为 `n-input type=textarea`，无高亮/缩进/行号/错误定位；且零测试 | R-01/P-01 |
| STRATD-ACT-17 | schema 文本域 | 无 | — | `GAP` | JSON 解析错误条/只读未测 | R-09 |
| STRATD-ACT-18 | 「检查代码」 | 无 | — | `GAP` | 检查通过/语法错误/导入白名单/请求失败未测 | R-09/P-16 |
| STRATD-ACT-19 | 「保存新版本」 | `e2e/strategies-risk.spec.ts:153`；`e2e/strategies_submit_guard.spec.ts:98`；`tests/strategies_double_submit.spec.ts:183` | 风险 25%+总持仓 null 提交/读回；双击一次；保存按钮禁用 | `E2E-REAL`（risk 子集） | code/changelog/params_schema 提交内容未断言；失败回滚未测 | R-10 |
| STRATD-ACT-20 | 「启动全部实例」 | 无 | — | `GAP` | 成功/部分失败/无激活账号未测 | F-22/C15 |
| STRATD-ACT-21 | 「停止全部实例」 | 无 | — | `GAP` | 成功/部分失败未测 | F-22/C15 |
| STRATD-ACT-22 | 「新建实例」 | `e2e/strategies.spec.ts:117` | 弹窗可见；无运行模式；绑定提示 | `E2E-MOCK` | 默认版本/订阅/资金默认值未逐项断言 | B-016 |
| STRATD-ACT-23 | 「删除策略」 | 无 | — | `GAP-CONFIRM` | 确认/取消/409/删除后回列表未测 | F-53 |
| STRATD-ACT-24 | 风控「单品种开关」 | `e2e/strategies-risk.spec.ts:153` | 关闭总持仓；单品种开关状态 | `E2E-REAL` | 单品种关闭/重新开启未单独断言 | R-10 |
| STRATD-ACT-25 | 风控「单品种占比」 | `e2e/strategies-risk.spec.ts:153` | 25% 保存/读回；非法值表单内中文错误；只读 | `E2E-REAL` | 边界 0.01%/100%/两位小数未逐项测 | R-10 |
| STRATD-ACT-26 | 风控「总开关」 | `e2e/strategies-risk.spec.ts:153` | 关闭总持仓提交 null | `E2E-REAL` | 重新开启未测 | R-10 |
| STRATD-ACT-27 | 风控「总占比」 | `e2e/strategies-risk.spec.ts:153` | 默认 90%；关闭后 null | `E2E-REAL` | 输入新值/非法值未逐项测 | R-10 |
| STRATD-ACT-28 | 实例「日志」 | `e2e/strategies.spec.ts:162`；`tests/strategy_labels_view.spec.ts:163` | 日志弹窗；PENDING→待执行信号；取消加载 | `E2E-MOCK` | 日志错误/重试/空态 E2E 未测 | U-12/U-07 |
| STRATD-ACT-29 | 实例「启动/停止」 | `e2e/strategies.spec.ts:179`（仅启动被拒） | 无激活账号 422 文案 | `PARTIAL` | 成功启动/停止、busy 互斥未测 | F-22/F-24 |
| STRATD-ACT-30 | 日志「取消加载」 | `tests/strategy_labels_view.spec.ts:163` | abort、关闭取消入口、不显示错误 | `T1-ONLY` | 无 E2E 点击取消 | U-07 |
| STRATD-ACT-31 | 日志「重试」 | 无 | — | `GAP-ERROR` | 日志失败→重试未测 | U-07 |
| STRATD-ACT-32 | 新建实例「策略版本」 | `e2e/strategies.spec.ts:117` | 请求 payload `version` 默认 1 | `PARTIAL` | 下拉切换版本未测 | B-016 |
| STRATD-ACT-33 | 新建实例「订阅」 | `e2e/strategies.spec.ts:117` | 默认 `rb@15m` 提交为 `subscriptions` | `PARTIAL` | 编辑/格式错误/至少一个未测 | B-016 |
| STRATD-ACT-34 | 新建实例「资金切片」 | 无 | — | `GAP` | 输入/非正数错误未测 | B-016 |
| STRATD-ACT-35 | 新建实例「创建实例」 | `e2e/strategies.spec.ts:117`；`e2e/strategies_submit_guard.spec.ts:113`；`tests/strategies_double_submit.spec.ts:194` | 提交不含 mode；payload；双击一次 | `E2E-MOCK` | 成功 toast/切实例 Tab/失败留在弹窗未测 | F-102 |
| STRATD-ACT-36 | 新建实例「取消」 | 无 | — | `GAP` | 取消清空/提交中未测 | B-016 |
| STRATD-ACT-37 | 危险确认「取消」 | 无 | — | `GAP` | 版本切换/删除/策略删除的取消未测 | R-09/F-53 |
| STRATD-ACT-38 | 危险确认「确认切换/删除」 | 无 | — | `GAP` | 三类危险操作执行均未测 | R-09/F-53 |
| STRATD-ACT-39 | 源码预览「关闭」 | 无 | — | `GAP` | 预览弹窗关闭未测 | F-25 |
| STRATD-ACT-40 | 表单错误关闭 | 无 | — | `GAP` | 错误条关闭未测 | S-12 |
| STRATD-ACT-41 | 操作错误关闭 | 无 | — | `GAP` | 同上 | S-12 |
| STRATD-ACT-42 | 页面错误关闭 | 无 | — | `GAP` | 同上 | S-12 |

### 4.3 Strategies 重点结论

- **代码编辑器是功能缺口**：`STRATD-ACT-16` 仍是 textarea；R-01/R-09 的“代码编辑器”未实现，`strategy-editor.spec.ts` 不存在。
- **版本操作全链路零测试**：`STRATD-ACT-04~07`（切换/预览/删除）与 `STRATD-ACT-23`（删除策略）没有任何用例。
- **实例启停只测“被拒”**：`STRATD-ACT-20/21/29` 的成功启动/停止、批量、部分失败均无测试；创建实例的主路径覆盖相对好。
- **风控 R-10 是详情页唯一 E2E-REAL 路径**：`strategies-risk.spec.ts` 通过真实策略 API 保存/读回，证据最可靠。
- **早期矩阵证据冲突**：F-22/F-23/F-24/F-25/F-53 引用 `strategies.spec.ts`，但该 spec 当前只有 4 个实例绑定用例，
  不包含列表刷新、竞态、版本预览、删除 API 断言；v2 应降级或补测。

---

## 5. Accounts（重点）

代码入口：`frontend/src/views/AccountsView.vue`（1303 行）。
测试资产：`e2e/accounts.spec.ts`、`e2e/accounts_retained.spec.ts`、`e2e/accounts_switch_retained.spec.ts`、
`e2e/account_context.spec.ts`；`tests/accounts_view.spec.ts`、`tests/accounts_owner_scope.spec.ts`、
`tests/accounts_retained.spec.ts`、`tests/accounts_reconciliation.spec.ts`、`tests/account_usage.spec.ts`、
`tests/account_switch.spec.ts`、`tests/ctp_session_profile.spec.ts`。

| 动作 ID | 动作 | 现有测试 | 断言范围 | 判定 | 缺口 | 矩阵锚点 |
|---|---|---|---|---|---|---|
| ACCT-ACT-01 | admin「owner 筛选」 | `tests/accounts_owner_scope.spec.ts`；`e2e/accounts_retained.spec.ts:67` | 默认不带 owner_id；筛选带 owner_id 且只显示该 owner；普通用户无筛选 | `E2E-MOCK` | 真实多 owner 后端数据未验 | P2-01 |
| ACCT-ACT-02 | 「添加账号」 | `e2e/accounts.spec.ts:205`；`e2e/accounts_retained.spec.ts:67` | 打开表单；他人 owner 查看时隐藏 | `E2E-REAL` | 普通用户首次开户空态未测 | S-11 |
| ACCT-ACT-03 | 错误条「重试」 | 无 | — | `GAP-ERROR` | 无列表 GET 失败→重试用例 | S-12 |
| ACCT-ACT-04 | 身份未知「重试」 | 无 | — | `GAP` | `accounts-owner-unknown` 组件/E2E 均未测 | S-11/F-69 |
| ACCT-ACT-05 | 对账卡「刷新」 | `tests/accounts_reconciliation.spec.ts`；`tests/reconciliation_card.spec.ts` | admin 聚合/明细；普通用户不请求；失败重试/旧数据标注 | `T1-ONLY` | 无浏览器 E2E | F-08 |
| ACCT-ACT-06 | 对账卡「重试」 | 同 ACCT-ACT-05 | 失败重试 | `T1-ONLY` | 同上 | F-08 |
| ACCT-ACT-07 | 「连接测试」 | `tests/accounts_view.spec.ts:176`（仅取消） | 取消中断等待、无错误、按钮恢复 | `T1-ONLY` | 成功/失败 toast、卡片上次测试回写无 E2E | U-07 |
| ACCT-ACT-08 | 「取消测试」 | `tests/accounts_view.spec.ts:176` | 同上 | `T1-ONLY` | 无 E2E | U-07 |
| ACCT-ACT-09 | 「设为使用」 | `e2e/accounts.spec.ts:205/332/373/399`；`e2e/accounts_retained.spec.ts:105/145`；`e2e/accounts_switch_retained.spec.ts:14` | 顶栏/账号页同步；活动实例确认；旧账号持仓提示；容量阻断；预检不可用仍可切；成功后三态 | `E2E-REAL` | W-MA 真实双账号 retained 属 W-MA-F `BLOCKED` | W-MA-E/B-016 |
| ACCT-ACT-10 | 「编辑」 | `e2e/accounts.spec.ts:302/464` | AuthCode 留空不提交；环境只读；保存不提交 environment | `E2E-REAL` | 非密码字段失败/并发修改未测 | B-014 |
| ACCT-ACT-11 | 「纠正环境」 | `e2e/accounts.spec.ts:508/559/597/614` | admin 成功提交 payload；有实例 409 留弹窗；owner 无入口；SIM+非 9999 警告 | `E2E-REAL` | 纠正成功后列表环境刷新未断言 | B-014 |
| ACCT-ACT-12 | **「删除」** | `e2e/accounts.spec.ts:238` | 点击后弹 popconfirm，确认文案说明停实例/取消 PENDING/清空历史归属；点“确认删除”才发 DELETE | `E2E-REAL` | 账号侧确认已关闭；用户侧见 `USERS-ACT-*` | S-11/P-06 |
| ACCT-ACT-13 | 表单「名称」 | `e2e/accounts.spec.ts:205` | 创建时填写并成功 | `E2E-REAL` | 空名称前端校验未测 | S-11 |
| ACCT-ACT-14 | 表单「BrokerID」 | `e2e/accounts.spec.ts:205` | 创建时填写并成功 | `E2E-REAL` | 必填/非法值未测 | F-115 |
| ACCT-ACT-15 | 表单「账号环境」 | `e2e/accounts.spec.ts:464/614` | 创建可选；编辑只读；SIM+非 9999 黄色警告不阻断 | `E2E-REAL` | 未设置 fail-closed 提示未测 | B-014 |
| ACCT-ACT-16 | 表单「CTP 服务窗口」 | `e2e/accounts.spec.ts:666/711`；`tests/ctp_session_profile.spec.ts` | 默认 STANDARD；编辑可改 DAY_ONLY / SIMNOW_7X24；非法值中文错误 | `E2E-REAL` | 创建时切换窗口未单独断言；DAY_ONLY 后端枚举随 2026-11-26 批次接入 | F-80-D |
| ACCT-ACT-17 | 表单「投资者账号」 | `e2e/accounts.spec.ts:205` | 创建时填写 | `E2E-REAL` | 必填/格式未测 | F-115 |
| ACCT-ACT-18 | 表单「交易密码」 | 无 | — | `GAP` | 新建必填/编辑留空不改仅 API 层间接 | F-115 |
| ACCT-ACT-19 | 表单「AuthCode」 | `e2e/accounts.spec.ts:264/302` | 空/纯空白前端拦截不发请求；编辑留空不提交空串 | `E2E-REAL` | 无 | F-115 |
| ACCT-ACT-20 | 表单「AppID」 | 无 | — | `GAP` | 可选字段未测 | — |
| ACCT-ACT-21 | 表单「行情前置」 | `e2e/accounts.spec.ts:205` | 创建时填写 | `E2E-REAL` | 格式/必填未测 | — |
| ACCT-ACT-22 | 表单「交易前置」 | `e2e/accounts.spec.ts:205`；`tests/accounts_view.spec.ts:207` | 创建时填写；字段纵向堆叠 760 不挤压 | `E2E-REAL` | 前置格式/时段时间提示未测 | U-15/F-80-D |
| ACCT-ACT-23 | 表单「保存」 | `e2e/accounts.spec.ts:205/242/464` | 成功关闭表单/刷新；409 友好提示；不提交空 AuthCode/environment | `E2E-REAL` | 422 字段错误翻译只有单测；网络失败未测 | F-115/B-014 |
| ACCT-ACT-24 | 表单「取消」 | `e2e/accounts.spec.ts:242` | 取消后错误消失 | `E2E-REAL` | 表单清空/未保存提示未测 | S-12 |
| ACCT-ACT-25 | 切换确认「取消」 | `e2e/accounts.spec.ts:373` | 旧账号有敞口时取消，不迁移 | `E2E-REAL` | 无 | W-MA-E |
| ACCT-ACT-26 | 切换「让实例转入保护并切换」 | `e2e/accounts.spec.ts:332` | 有活动实例显式确认后提交 `stop_instances` | `E2E-REAL` | W-MA 真实 DRAINING 在线保护 `BLOCKED` | W-MA-E |
| ACCT-ACT-27 | 切换「仍要切换」 | `e2e/accounts.spec.ts:373`；`e2e/accounts_retained.spec.ts:145` | 旧账号敞口提示继续在线保护，不阻断 | `E2E-REAL` | 真实 CTP retained 会话/保护单仍属 W-MA-F `BLOCKED`；本地敞口/retained 原因已由真实后端验证 | W-MA-E |
| ACCT-ACT-28 | 切换阻断「知道了」 | `e2e/accounts_retained.spec.ts`（W-MA-E 真实后端） | 容量不足中文阻断，不发起 activate（监听 POST=0） | `E2E-REAL` | owner 禁用阻断未单独测 | W-MA-E |
| ACCT-ACT-29 | 纠正弹窗「环境」 | `e2e/accounts.spec.ts:508` | 选择 SIM/LIVE 并提交 payload | `E2E-REAL` | 只读当前环境展示未断言 | B-014 |
| ACCT-ACT-30 | 纠正弹窗「原因」 | `e2e/accounts.spec.ts:508` | 填写原因；空原因弹窗内错误 | `E2E-REAL` | 未逐项测空原因 | B-014 |
| ACCT-ACT-31 | 纠正「确认纠正」 | `e2e/accounts.spec.ts:508/559` | 成功 payload；有实例 409 错误留弹窗 | `E2E-REAL` | 403/网络错误未测 | B-014 |
| ACCT-ACT-32 | 纠正「取消」 | 无 | — | `GAP` | 关闭弹窗未测 | B-014 |

### 5.1 Accounts 重点结论

- **W-MA-E 已转真实后端（2026-11-22）**：`accounts_retained.spec.ts`/`accounts_switch_retained.spec.ts` 删除账号域 `page.route` mock，改隔离栈 `autotrade_test` 真实 API/DB + 独立 WMAE owner + 真实夹具（ACTIVE/RETAINED/IDLE/TARGET、四类敞口、RUNNING 实例、第二 owner）；定向 **5 passed**、受影响 **29 passed**、全量隔离 **191 passed/3 skipped/0 failed**（证据 `backend/data/acceptance/20261122/wma-e/`）。`runtime_state` 由后端按 DB 派生；柜台持仓 Redis 缺失时 `positions_available=false` 已显式断言，未伪造；真实 CTP 双账号/带仓 retained 仍属 W-MA-F `BLOCKED`。
- **删除确认（用户重点）确认缺失**：`ACCT-ACT-12` 直接 `DELETE`，无任何确认弹窗；
  `e2e/accounts.spec.ts:238` 点击后立即断言卡片消失，**把“无确认”固化成了预期**。对应 P-06（P1）。
- **owner 只读只覆盖一半**：`e2e/accounts_retained.spec.ts:67` 只断言他人 owner 下无“设为使用/添加账号”；
  “编辑/删除”按钮在模板中无 owner 条件，测试也未断言。需产品先确认 admin 是否允许操作他人账号；
  在此之前记 `PARTIAL`，不要直接判越权。
- **对账卡只有 T1**：`accounts_reconciliation.spec.ts` / `reconciliation_card.spec.ts` 是组件测试，无真实浏览器。
- **连接测试只有取消路径**：成功/失败 toast 与“上次测试”回写无 E2E。
- **表单字段覆盖不均**：AuthCode/环境/CTP/前置覆盖较好；交易密码、AppID、必填/格式校验无直接用例。

---

## 6. 其他页面（简表）

| 页面/动作（inventory ID） | 现有测试 | 判定 | 缺口 | 锚点 |
|---|---|---|---|---|
| SHELL-ACT-01～08 侧栏导航 | `e2e/app.spec.ts:41` | `E2E-REAL` | 管理端菜单非 admin 隐藏仅有路由守卫，无 E2E | U-05 |
| SHELL-ACT-09 顶栏账号切换 | `e2e/accounts.spec.ts:205`；`e2e/account_context.spec.ts:90` | `E2E-REAL` | 真实 CTP 重连未验 | S-01 |
| SHELL-ACT-10 账号归属未知重试 | 无 | `GAP` | 无 | S-11 |
| SHELL-ACT-11 只读返回 | `tests/owner_scope.spec.ts` | `T1-ONLY` | 无 E2E | P2-01 |
| SHELL-ACT-12 主题切换 | `e2e/backtest_settlement.spec.ts:298`（回测图表）、`e2e/market_quotes.spec.ts:287` | `E2E-REAL` | 全站持久化未测 | F-43 |
| SHELL-ACT-13/14 改密/退出 | `e2e/password.spec.ts`；`e2e/error_feedback.spec.ts:121` | `E2E-REAL` | 登出接口失败清态只有 T1 | R-14 |
| LOGIN-ACT-01～06 登录表单 | `e2e/app.spec.ts:22`；`e2e/error_feedback.spec.ts:32`；`tests/auth.spec.ts` | `E2E-REAL` | Enter 提交/自动填充未测；`/me` 挂起只有 T1 | F-34 |
| SETUP-ACT-01～06 初始化 | `tests/setup_view.spec.ts` | `T1-ONLY` | 无 E2E；F-107 | F-107 |
| PWD-ACT-01～06 改密 | `e2e/password.spec.ts` | `E2E-REAL` | Enter 绕过 `valid` 仅 inventory §18.11 静态记录，无测试 | F-34 |
| DASH-ACT-01～05 错误/刷新 | `e2e/account_context.spec.ts:143`；`tests/account_silent_refresh.spec.ts` | `E2E-MOCK` / T1 | 静默刷新无 E2E 布局位移断言 | U-01 |
| DASH-ACT-06 持仓行点击 | `e2e/order_confirm.spec.ts:205` | `E2E-MOCK` | 无 | F-02 |
| DASH-ACT-07～18 挂单撤/改 | `e2e/open_orders.spec.ts`；`tests/order_amend.spec.ts` | `E2E-MOCK` | 真实撤单/改单为 B-001/C05 外部证据 | R-19 |
| DASH-ACT-19～22 成交详情 | `e2e/trade_detail.spec.ts:230`；`tests/trade_detail_modal.spec.ts` | `E2E-MOCK` | 真实成交在 B-002/B-006 外部证据 | R-06/R-15 |
| MARKET-ACT-* 列表搜索/重试 | `tests/market_view.spec.ts`；`e2e/app.spec.ts`；`e2e/workbench.spec.ts` | `E2E-REAL` | 列表网络错误重试仅 T1 | U-10 |
| SETTLE-ACT-* 结算 | `e2e/backtest_settlement.spec.ts:568`；`e2e/follow_active_account.spec.ts:166`；`tests/settlement_metrics.spec.ts` | `E2E-MOCK` | 真实文件上传/解析仅 pytest；B-007 `BLOCKED` | R-17 |
| PROT-ACT-* 保护单 Tab | `e2e/trading_desk_protective.spec.ts`；`e2e/protective_orders.spec.ts`（已迁移到 `/dashboard` 保护单 Tab）；`e2e/protective_order_workflow.spec.ts`（同上）；`tests/protective*.spec.ts` | `E2E-MOCK` | 工作台 Tab 冒烟；331 真实触发属 T3 外部证据 | R-12 |
| USERS-ACT-* 用户管理 | `e2e/users.spec.ts`；`tests/users_view.spec.ts` | `E2E-REAL` | 用户删除确认文案已断言（级联/历史归属/不可恢复）；P-07 关闭 | S-11 |
| 404 | `e2e/error_feedback.spec.ts:16` | `E2E-REAL` | 无 | R-14 |

---

## 7. 缺口汇总（供矩阵 v2 排序）

### 7.1 P1（核心动作无证据或功能缺失）

| # | 动作 ID | 类型 | 现状 | 对应矩阵条目 |
|---|---|---|---|---|
| 1 | `ACCT-ACT-12` | 已关闭（2026-11-26） | 账号 popconfirm + 用户 confirm 文案均已覆盖；真实带账号级联删除仍为场景 20 证据缺口 | S-11/P-06 |
| 2 | `SYMBOL-STATE-02` | 仅数据层 T1 | 无副图/成交量柱 UI 断言 | U-15/P-08 |
| 3 | `SYMBOL-STATE-03` | 已补 E2E-MOCK（2026-11-26） | `market-flicker.spec.ts` 2 passed；真实 CTP 无行情由 F-80-C 单独跳过 | F-80-E/P-09 |
| 4 | `STRATD-ACT-16` | 功能缺失 | textarea；无高亮/缩进/行号/错误定位 | R-01/R-09/P-01 |
| 5 | `BT-ACT-MISSING-02` | 功能缺失 | 成交行无点击/无定位逻辑 | R-11 |
| 6 | `STRATD-ACT-04~07/23` | 零测试 | 版本切换/预览/删除、策略删除 | F-23/F-25/F-53 |
| 7 | `STRAT-ACT-07/08`、`STRATD-ACT-20/21/29` | 零/部分测试 | 列表/实例成功启停与批量 | F-22/F-24/C15 |
| 8 | `ACCT-ACT-10/12` owner 只读边界 | 部分 + 语义待定 | UI 仍渲染编辑/删除；E2E 未断言 | P2-01/W-MA-E |

### 7.2 P2（错误态、数据、交互细节）

| # | 动作 ID | 缺口 |
|---|---|---|
| 1 | `BT-ACT-MISSING-01` | 回测日期区间未实现（F-59） |
| 2 | `BT-ACT-38` | UI 提交回测零测试 |
| 3 | `BT-ACT-43~47` | 扫描品种/周期/基础参数/资金风险止损未编辑/未校验 |
| 4 | `BT-ACT-02/04/17/40` | 列表/明细/品种错误态无测试 |
| 5 | `BT-ACT-18/19/20/21/24/51` | 分页、K 线品种/周期/副图、换月折叠无测试 |
| 6 | `BT-ACT-28~31/34/35/37` | 新建表单字段零测试 |
| 7 | `SYMBOL-ACT-03/05/11~19/20/21/42` | 周期、hover、指标、图表交互、错误/空态 |
| 8 | `STRAT-ACT-01/03/04/05/10/11/13/14/16` | 列表刷新/错误/owner/新建字段 |
| 9 | `STRATD-ACT-01~03/08~18/31~42` | 详情错误、参数页、检查、错误关闭 |
| 10 | `ACCT-ACT-03/04/07/08/18/20/32` | 账号错误态、连接测试、表单字段 |
| 11 | `SYMBOL-STATE-04` | SymbolView owner 只读无测试 |

### 7.3 BLOCKED / 外部依赖

| 项 | 原因 |
|---|---|
| 真实 CTP LIVE 无行情（`SYMBOL-STATE-01` 的 T3 部分） | 需交易时段/SimNow 前置；失败不判代码 |
| 真实双账号 retained/切换（`ACCT-ACT-09/26/27`） | W-MA-F：需 16:00–09:00 窗口 + 双账号真实 CTP；**W-MA-E 前端/预检已由真实后端 E2E 覆盖（2026-11-22），BLOCKED 仅剩真实柜台持仓/会话** |
| 真实下单/平仓/撤单/改单（`SYMBOL-ACT-35~39`、`DASH-ACT-07~18`） | B-002/B-006/B-001/C05 已有外部证据，不在 mock E2E 内 |
| B-007 专有结算格式（`SETTLE-ACT-*`） | 样例不可得 |

---

## 8. 矩阵 v2 建议新增/强化用例（动作 → spec）

| 优先级 | 建议 spec | 覆盖动作 | 核心断言 |
|---|---|---|---|
| P1 | `tests/e2e/accounts-delete-confirm.spec.ts`（或扩 `accounts.spec.ts`） | `ACCT-ACT-12` | 点击删除→居中确认框含“保护单/历史订单/不可恢复”；取消不发 DELETE；确认才发；失败留在弹窗 |
| P1 | `tests/e2e/market-timeshare-volume.spec.ts` | `SYMBOL-STATE-02`、`SYMBOL-ACT-01/19` | 分时副图 canvas 高度 > 0；成交量 series 点数 = points；tooltip 含成交量；休市/无 tick 也显示 |
| P1 | `tests/e2e/market-flicker.spec.ts` | `SYMBOL-STATE-03` | REST `unavailable` + SSE tick 无 `quality` → 价格保持 `--`、徽标不闪；tick `unavailable` 不展示 |
| P1 | `tests/e2e/strategy-versions.spec.ts` | `STRATD-ACT-04~07/23/37/38` | 版本列表/切换确认/删除确认/代码预览/删除策略确认；运行中禁用；加载失败重试；A→B 竞态 |
| P1 | `tests/e2e/strategy-instances-actions.spec.ts` | `STRAT-ACT-07/08`、`STRATD-ACT-20/21/29` | 列表启动/停止、详情单个/批量启动停止、部分失败提示、busy 互斥 |
| P1 | `tests/e2e/strategy-editor.spec.ts`（编辑器实现后） | `STRATD-ACT-16/17/18` | 行号/高亮 class/缩进保持/检查错误定位；检查通过/失败 toast |
| P1 | `tests/e2e/backtest-trade-locate.spec.ts`（定位实现后） | `BT-ACT-MISSING-02` | 点击成交行→切 K 线 Tab 并聚焦对应 bar；不同周期/平仓行均定位 |
| P2 | `tests/e2e/backtest-create-submit.spec.ts` | `BT-ACT-38`、`BT-ACT-28~37` | UI 提交载荷；成功刷新并选中；422/网络失败；空品种/非法参数 |
| P2 | `tests/e2e/backtest-scan-form.spec.ts` | `BT-ACT-43~49` | 扫描表单无 textarea/逗号手输（按 P-02 改造后）；空/非法 JSON；取消；失败弹窗 |
| P2 | `tests/e2e/accounts-owner-readonly.spec.ts` | `ACCT-ACT-10/12`、`ACCT-ACT-04` | 他人 owner 下编辑/删除不渲染或禁用；身份未知提示与重试；错误重试 |
| P2 | `tests/e2e/backtest-list-errors.spec.ts` | `BT-ACT-02/04/17/40` | 列表 500→重试；详情/明细/品种失败→重试 |
| P2 | `tests/e2e/backtest-pagination.spec.ts` | `BT-ACT-18/19/20/21` | 翻页/页大小/切换任务回第 1 页；K 线品种/周期 |
| P2 | `tests/e2e/symbol-errors-readonly.spec.ts` | `SYMBOL-ACT-20/21/42`、`SYMBOL-STATE-04` | 持仓/行情失败重试；owner 只读；无账号跳转 |
| P2 | `tests/e2e/strategies-scope.spec.ts` | `STRAT-ACT-04/05`、`STRAT-ACT-01/03` | admin owner 筛选参数、普通用户不渲染、切换清空、错误重试 |
| P2 | `tests/e2e/backtest-date-range.spec.ts`（若需求立项） | `BT-ACT-MISSING-01` | 起止日期控件、请求参数、全历史默认、非法区间 |

---

## 9. 证据冲突与经验教训

1. **早期矩阵的 F-22/F-23/F-24/F-25/F-53 证据指向不成立**：
   `requirements/current.md` 多行把 `strategies.spec.ts` 作为列表刷新、竞态、版本代码预览、
   删除 API 的 E2E 证据；但当前 `frontend/tests/e2e/strategies.spec.ts` 只有“实例绑定账号”4 个用例。
   v2 应降级或补测，不能继续引用。
2. **test.md 统计过时**：文档写 23 spec/131 test，实测 25/136。测试集变更需同步该节。
3. **“账号删除有确认”是错误假设**：现有 E2E 明确断言点击后直接消失；P-06 属实。任何 v2 验收不得以
   `accounts.spec.ts` 通过作为“删除确认已覆盖”。
4. **“分时成交量已覆盖”不成立**：`intraday.spec.ts` 只证明数据计算，`SymbolView` 单测 stub 掉
   `TimeShareChart`，E2E 未断言副图。P-08 仍是真实缺口。
5. **E2E-MOCK 不能升级为 VERIFIED_DONE**：`accounts_retained`、`strategies`、`symbol` 的大量用例走
   `page.route`，只能证明前端分支，不能证明真实后端/真实行情。v2 应继续区分 `E2E-REAL` 与 `E2E-MOCK`。
6. **动作清单与测试清单是两份未提交文档**：`page-actions.md` 提供 313 条动作，本文提供对应覆盖；
   两者都未 commit，v2 合入时需一起提交，避免 ID 悬空。

---

## 10. 未 commit / 未执行声明

- 本轮只新增本文档：`docs/features/requirements/test-coverage.md`。
- **未**修改 `frontend/src`、`frontend/tests`、后端、DB、容器；**未**运行 Vitest/Playwright/全量回归；
  **未** commit/push。
- 文中的“现有测试”按仓库文件静态核对；若需签收，请按矩阵 v2 指定层级执行
  （重点页建议受影响 spec 的 T2，不默认全量 E2E）。
