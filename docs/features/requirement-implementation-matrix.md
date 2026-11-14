# 需求实现矩阵 v1 基线（需求原文 → 代码 → 证据）

> **版本**：`v1`（2026-11-14，**冻结候选**，待用户确认后冻结）。
> **用途**：用户反馈「此前需求只在聊天中、后续反复改/细化」。本矩阵按**需求原文粒度**逐条核对，
> 不再以场景 DONE 代替子需求完成。
> **判定以代码与可复核证据为准**（AGENTS 硬性约定 #8）；文档旧状态只作对照。
> **本次只改文档**：未改代码/DB/容器，未 commit。

## 0. 范围、判定口径与 v1 冻结规则

**范围**：R-01～R-19、U-01～U-15、S-11 子项、当前标 DONE/PASS 且用户可见的 F/P2/W-MA/F-80 项。
纯后端数据管道/运维项（F-88～F-96、F-104～F-106、F-108、P2-07/10/12/13 等）不在本表；
若其行为直接影响用户可见结果，以关联行备注。

**状态枚举（唯一）**：

| 状态 | 定义 |
|---|---|
| `VERIFIED_DONE` | 代码实现 + **证据等级 ≥ T2** + 未发现需求缺口 |
| `IMPLEMENTED_UNVERIFIED` | 代码存在，但只有 T0/T1 证据（单测/组件测试），未在真实浏览器或真实链路验证 |
| `PARTIAL` | 部分实现；核心子项缺失，或只覆盖部分输入/路径 |
| `MISSING` | 未实现 |
| `BLOCKED` | 外部条件不可得，不判代码失败 |
| `SUPERSEDED` | 被新需求替代 |

**证据等级**（静态判定，依据仓库内已有测试文件与已记录证据）：

| 等级 | 含义 | 判定依据 |
|---|---|---|
| `T3` | 真实链路 / 真实行情 / 真实浏览器截图签收 | 真实 CTP/Redis/窗口复跑/验收截图，文档有记录 |
| `T2` | 容器 E2E（真实浏览器，API mock） | `frontend/tests/e2e/*.spec.ts` 通过记录 |
| `T1` | Vitest 组件/单元测试 | `frontend/tests/*.spec.ts` 非 e2e 目录 |
| `T0` | 仅后端 pytest / 仅代码 | 无前端运行证据 |

**v1 冻结规则**：

1. `VERIFIED_DONE` 必须至少 `T2`；**只有 T0/T1 的用户可见项一律 `IMPLEMENTED_UNVERIFIED`**。
2. **未在真实浏览器复现/未跑真实行情的项目不得 `VERIFIED_DONE`**；行情类需 `T3`。
3. 需求原文存在未落地子项（即使主路径可用）一律 `PARTIAL`，不得用「场景 DONE」覆盖。
4. 禁止「待修复/待验证/待裁决」作状态；下一步必须落到问题清单行。
5. 文档旧状态与代码冲突时以代码为准，并在「缺口/说明」写清冲突点。

**v1 总览**：

| 分组 | 行数 | VERIFIED_DONE | PARTIAL | IMPLEMENTED_UNVERIFIED | SUPERSEDED | BLOCKED | MISSING |
|---|---:|---:|---:|---:|---:|---:|---:|
| R-01～R-19 | 19 | 11 | 7 | 0 | 1 | 0 | 0 |
| U-01～U-15 | 15 | 7 | 0 | 7 | 1 | 0 | 0 |
| F 用户可见 | 51 | 38 | 0 | 13 | 0 | 0 | 0 |
| S-11 子项 | 1 | 0 | 1 | 0 | 0 | 0 | 0 |
| P2（用户可见） | 6 | 1 | 0 | 5 | 0 | 0 | 0 |
| W-MA | 3 | 0 | 0 | 2 | 0 | 1 | 0 |
| F-80 | 5 | 2 | 2 | 1 | 0 | 0 | 0 |
| **合计** | **100** | **59** | **10** | **28** | **2** | **1** | **0** |

---

## 1. R-01～R-19（用户需求原文）

> 原文/冻结口径取自 `docs/backlog.md §4`、`docs/features/inventory.md §六`。
> 「文档旧状态」指 backlog/inventory/product 当前标注。

| ID | 用户需求原文 / 冻结口径 | 代码入口 | 页面/组件 | 证据 | 等级 | 文档旧状态 | v1 状态 | 缺口/说明 | owner | 下一步 |
|---|---|---|---|---|---|---|---|---|---|---|
| R-01 | 策略代码是 textarea 粘贴 → **代码编辑器（语法高亮、缩进、基本错误提示）**；策略先做单文件；历史版本可查看/切换/回滚 | 仅 `n-input type="textarea"`：`StrategyDetailView.vue:955-966`；无高亮/缩进/行号；`strategiesApi.validate` 仅语法与导入白名单（`router/strategies.py`） | `/strategies/:id` 源码 Tab | `vue-tsc`；无编辑器专项 | T1 | DONE（S-08/C2） | **PARTIAL** | 语法高亮、缩进、行号、错误定位均未实现，只有提交后校验；**假 DONE** | frontend/ui | P-01 |
| R-02 | 回测品种不要逗号手输 → 下拉/多选面板，按流动性/保证金门槛分组；所有品种可选；**扫描同样改** | 新建：`lib/instrumentGroups.ts` + `BacktestView.vue:1380-1400` 分组树；扫描：`scanForm.symbols` 为 `n-input` 逗号文本（`:1536`、`:767` split） | `/backtest` 新建/扫描弹窗 | `backtest.spec.ts`、`backtest_scan_permission.spec.ts` | T2 | DONE（C1） | **PARTIAL** | 新建已分组；**扫描仍逗号手输**，未复用分组面板；**假 DONE** | frontend | P-02 |
| R-03 | 回测参数用 JSON textarea；结算单粘贴 CSV/CTP 文本 → 参数改表单字段；**结算单改文件上传/选择**；其他同类输入一并改 | 新建回测：schema 表单 `BacktestView.vue:1430-1464`；扫描：基础参数/扫描网格 textarea（`:1544-1548`）；结算：`input type=file` + 拖拽 `SettlementsView.vue:708-745`（读文本后 import） | `/backtest`、`/settlements` | `backtest_settlement.spec.ts`、`file_text.spec.ts` | T2 | DONE（C1） | **PARTIAL** | 结算上传、新建回测参数为真；**扫描两处仍 JSON textarea**；策略/实例品种仍逗号文本（`StrategiesView.vue:423`、`StrategyDetailView.vue:1147`）；**假 DONE** | frontend/ui | P-02 |
| R-04 | 新建回测弹窗宽度固定/适中，不接近整页 | `BacktestView.vue:1340-1346` `width:620px; max-width:94vw` | `/backtest` 新建弹窗 | `backtest.spec.ts` 断言 620 + 截图 | T2 | DONE（`7210f1d`） | **VERIFIED_DONE** | 无 | frontend | — |
| R-05 | 移动止损改为「价格形成新中枢后可移动到新支撑位」 | — | — | — | — | SUPERSEDED（由 R-08 取代） | **SUPERSEDED** | 旧方向作废 | product | — |
| R-06 | 每笔成交可点开详情（品种/方向/开平/时间/价格/手数/订单号/手续费或盈亏，缺失显示未知）；K 线买卖标记，点击标记打开同一详情 | `trading.py:1462`；`TradeDetailModal.vue`；`lib/trade_markers.ts`、`SymbolView.vue:31/146` | `/dashboard` 成交动态、`/market/:symbol` K 线 | `trade_detail.spec.ts`（E2E）；B-002/B-006 真实成交；B-012 双写 | T3 | DONE（W12-B） | **VERIFIED_DONE** | 开平配对聚合视图为后续讨论（非目标） | frontend/backend | — |
| R-07 | 成对 −10/−5/+5/+10；数量整数；保留直接输入 | `lib/order.ts`；`components/OrderPanel.vue` 数量行 | `/market/:symbol` 下单面板 | `order_confirm.spec.ts`（E2E）；`order.spec.ts`、`order_panel.spec.ts`（单测） | T2 | DONE（`7210f1d`） | **VERIFIED_DONE** | 无 | frontend | — |
| R-08 | 保护单不再设移动止损，改为手动更新止损价；**策略同理，由策略代码按情况更新止损**；移除各界面移动止损入口/参数 | UI/手动：`ProtectiveOrdersView.vue`、`SymbolView.vue` 拖线；后端 `TRAILING_DEPRECATED`、`PATCH /protective-orders/{id}`、`PATCH /oco/{group}`；**SDK 仅 `buy/sell(..., stop_loss=)`，无更新已有保护单触发价的 API**（`strategy_sdk.py:165-238`） | `/protective-orders`、`/market/:symbol`；策略 SDK | `protective_order_workflow.spec.ts`（E2E）；331 单腿/OCO 改价真实读回 | T3 | DONE（W12-B） | **PARTIAL** | 保护单/手动侧为真；**策略侧无 `update_stop` 类 SDK/API**，无法满足「策略代码更新止损」；**策略侧假 DONE** | backend/architect | P-03 |
| R-09 | 列表与详情分离；列表只显示策略与启停；代码编辑器、编译/运行检查；历史版本左栏查看/切换；一条目=一个运行配置，多品种多周期；删除 API | 列表/详情分离、版本查看/切换/删除、删除 API 均真；`validate` 仅语法+导入；实例 `subscriptions` 逗号文本 | `/strategies`、`/strategies/:id` | `strategies.spec.ts`、`strategies-risk.spec.ts`、`strategy_labels_view.spec.ts` | T2 | DONE（C2） | **PARTIAL** | **代码编辑器仍 textarea**；无「运行检查」（仅语法/导入）；多品种多周期为逗号文本；**假 DONE** | frontend/backend | P-01/P-16 |
| R-10 | 策略可设单品种保证金占比上限、总持仓占比上限并纳入风控 | 后端 R-10 守卫/审计；`RiskLimitForm.vue`、`lib/risk_limits.ts`；默认 30%/90%，版本可覆盖 | `/strategies/:id` 风控区 | `strategies-risk.spec.ts`（E2E）；后端定向 85 passed | T2 | DONE（C2） | **VERIFIED_DONE** | 保证金率来自 registry 近似值，UI/审计标注「估算」；真实柜台费率接入非目标 | backend/frontend | — |
| R-11 | 任务列表→详情；交易明细**拆「交易列表 + K 线/副图买卖点」**；买红卖绿平灰文字白；平多/平空区分 | `BacktestView.vue` 列表/详情 + `detailTab` trades/chart（**同页两 Tab**）；`tradeMarkerTone` | `/backtest` | `backtest.spec.ts`；C1 E2E 7/7 | T2 | DONE（`7210f1d`） | **PARTIAL** | 需求原文与 backlog 均写「拆两页」，实际为同页两 Tab；颜色/平多平空已符合；**假 DONE（页面拆分）** | frontend/product | P-04 |
| R-12 | 保护单不显示账号名；每行一字段；合约下拉；K 线止损/止盈线可拖、二次确认；买多止损≤均价−1tick（买空反之）；精度；**OCO 可成组并更新止损/止盈价**；不做移动止损 | `ProtectiveOrderModal.vue`（合约下拉/OCO 成组）；`SymbolView.vue:146-305`（拖线/PATCH）；`lib/protective.ts`（tick 边界）；**拖线 PATCH 只传单腿 `row.id`** | `/protective-orders`、`/market/:symbol` | `protective_order_workflow.spec.ts`（E2E）；331 STOP 3044 真实触发 + OCO 兄弟撤销/整组改价 PASS | T3 | DONE（`7210f1d`） | **PARTIAL** | 列表页 OCO 整组改价真；**K 线拖线只改单腿**，另一腿不联动，保护不对称；**假 DONE（拖线子项）** | frontend/backend | P-05 |
| R-13 | 用户列表删 `#ID`、保留创建日期；用户显示 `username`；配额弹窗不显示用户名；账号列表只显示名称；每用户唯一「使用中」；admin 不混显他人 active；`/me` 返回 `id`、`TradeAccountView.owner_id` | `/me` 返回 `id`；`UsersView.vue` 无 `#ID`、有「创建于」；`AccountsView.vue` 按 owner 判使用中；`ownerScope.ts` | `/users`、`/accounts`、`/dashboard` | `users.spec.ts`、`accounts.spec.ts`（E2E）；`accounts_owner_scope.spec.ts`、`account_usage.spec.ts` | T2 | DONE（W12-A/P2-01） | **VERIFIED_DONE** | 账号删除确认不在本行，见 S-11/F-04 | frontend/backend | — |
| R-14 | 404 图标居中 +「页面不存在」+ 返回总览；错误提示友好、可读、自动消失（阻断性可关闭） | `NotFoundView.vue`；`ErrorNotice.vue`；`router.ts` catch-all | 全局 / `/login` / `/password` | `app.spec.ts`、`error_feedback.spec.ts`（E2E）；`auth.spec.ts` | T2 | DONE（W12-A） | **VERIFIED_DONE** | 无 | frontend | — |
| R-15 | 成交动态只显示成交（开仓/平仓），不混挂单/撤单；状态中文化；每笔可点详情；挂单在持仓区单独显示 | `HomeView.vue:119-152/653-680`；`OpenOrdersCard.vue` | `/dashboard` | `trade_detail.spec.ts`、`open_orders.spec.ts`（E2E）；`home_view.spec.ts` | T2 | DONE（W12-A） | **VERIFIED_DONE** | 无 | frontend | — |
| R-16 | 五档价格/涨幅对齐；最高/最低有值；价格与涨幅留空格；夜盘分时左侧正常 | `OrderBook.vue`；`SymbolView.vue:444-446`；`TimeShareChart.vue`；`tq_stream.py` highest/lowest 映射 | `/market/:symbol` | `market_quotes.spec.ts`（E2E）；F-71 真实 Redis；F-72 夜盘 22:08 复跑 PASS | T3 | DONE（W12-A） | **VERIFIED_DONE** | 跨零点 02:30 夜盘未单独回放（F-72 备注） | frontend/backend | — |
| R-17 | 右侧改交易账号按日权益曲线 + 12 项指标卡（悬浮说明/公式）；指标后端算；默认第一笔成交、可选日期范围；手动文件导入必做 | `SettlementsView.vue:210-360/629-648`；`lib/settlementMetrics.ts`；后端 `application/equity_curve.py`、`trading.py:2028` | `/settlements` | `backtest_settlement.spec.ts`（E2E，12 指标/日期/文件导入）；F-31/F-32/F-33 | T2 | DONE（C1） | **VERIFIED_DONE** | 「每日自动生成并导入」为「可做则做」，未实现（需求允许探索）；见 P-15 | backend/frontend | — |
| R-18 | 查清交易明细 K 线下黄线/单根 K 并修正 | 回测页 `initialOverlay=[]` 避免 MA5 黄线（`KLineChart.vue:42`）；单根 K 路径已处理 | `/backtest` 明细 K 线 | `backtest.spec.ts`（E2E）；C1 闭环 | T2 | DONE（`7210f1d`） | **VERIFIED_DONE** | 无 | frontend | — |
| R-19 | 持仓区「当前挂单」列表（合约/方向/开平/价格/数量/状态），撤单、改价、改量（撤单+重下，二次确认+失败提示）；动态不混挂单 | `OpenOrdersCard.vue`；`HomeView.vue:214-418`；`GET /orders?open`（`trading.py:571-608`）、`POST /orders/{id}/amend`（`:965`） | `/dashboard` | `open_orders.spec.ts`（E2E）；B-001 真实撤单、C05 改单 PASS | T3 | DONE（W12-A） | **VERIFIED_DONE** | 改价/改量真实链路为探针级（202 旧单 CANCELLED/新单出现并撤销） | frontend/backend | — |

---

## 2. U-01～U-15（用户原话 / 体验需求）

> 原文取自 `docs/backlog.md §3`。U 项是体验规范，以代码 + 组件测试/E2E 判定。

| ID | 用户需求原文 / 冻结口径 | 代码入口 | 页面/组件 | 证据 | 等级 | 文档旧状态 | v1 状态 | 缺口/说明 | owner | 下一步 |
|---|---|---|---|---|---|---|---|---|---|---|
| U-01 | 总览持仓隔十几秒刷新图标抢注意力 → 例行轮询静默：无 spinner/布局位移，新鲜度用「最后更新时间」 | `HomeView.vue:99-105/612-613`；`account.refresh({silent:true})` | `/dashboard` | `account_silent_refresh.spec.ts`、`home_view.spec.ts`（Vitest） | T1 | DONE | **IMPLEMENTED_UNVERIFIED** | 无 E2E 断言静默刷新/无布局位移；需真实浏览器补验 | frontend/test | P-10 |
| U-02 | 不同分辨率布局不一致/K 线侧栏空白 → 统一栅格、内容占满、留白有语义 | `App.vue`、`theme.css`、各页 `@media`；规范 `docs/agents/ui.md` | 全站 | U-15 截图矩阵签收；`vue-tsc` | T3 | DONE（由 U-15 覆盖） | **VERIFIED_DONE** | 1024 非重点；fullPage sticky 伪影不判缺陷 | ui/frontend | — |
| U-03 | 实时动态成交可下钻详情 | 并入 R-06/R-15 | `/dashboard` | `trade_detail.spec.ts` | T2 | SUPERSEDED | **SUPERSEDED** | 由 R-06/R-15 承接 | product | — |
| U-04 | 界面不显示 `e2e_数字` → 用户显示 `username`，交易账号只显示名称 | `/me` 不含展示 ID；`AccountSwitcher.vue`；`UsersView.vue` | 顶栏、`/users`、`/accounts` | `users.spec.ts`、`accounts.spec.ts`（E2E，断言无 `#ID`） | T2 | DONE（W12-A） | **VERIFIED_DONE** | 无 | frontend | — |
| U-05 | 未知路由要有「页面不存在」标识 | `NotFoundView.vue`、`router.ts` catch-all | 全局 | `app.spec.ts`（E2E） | T2 | DONE（W12-A） | **VERIFIED_DONE** | 无 | frontend | — |
| U-06 | error toast 应过一段时间消失；旧错误不应与新操作并存 | `ErrorNotice.vue`（自动消失/可关闭）；`OrderPanel.vue` 阻断 alert 可关闭 | `/login`、`/password`、下单/平仓 | `error_feedback.spec.ts`（E2E）；`auth.spec.ts`、`order_panel.spec.ts` | T2 | DONE（W12-A S-12） | **VERIFIED_DONE** | 非阻断提交类 5s 消失；阻断类保持可关闭，符合冻结口径 | frontend | — |
| U-07 | 「按了就 loading 的东西尽量加取消；轮询不要 loading 图标，静默刷新」 | `api/client.ts` 超时/AbortSignal；账号测试、回测 scan、策略日志控制器 | `/accounts`、`/backtest`、`/strategies/:id` | `api_client.spec.ts`、`backtest_scan.spec.ts`（Vitest） | T1 | DONE | **IMPLEMENTED_UNVERIFIED** | 取消/超时为单测；无 E2E 断言取消按钮真实路径 | frontend/test | P-10 |
| U-08 | 结算对账通过（差异 0）仍显示红色 | `SettlementsView.vue:550-551/576-577/663`：通过 `success`/`text-flat`，差异 `error`/`text-up` | `/settlements` | `backtest_settlement.spec.ts`（E2E） | T2 | DONE（C1） | **VERIFIED_DONE** | 「差异」仍用涨红 `text-up`，与业务状态色分离不完全一致（P2，见 P-13） | frontend/ui | — |
| U-09 | 保护单/结算小数位过多（`1.00000000`） | `lib/order.ts` `fmt`、`lib/protective.ts` tick 精度、结算格式化 | `/protective-orders`、`/settlements` | `protective.spec.ts`、`settlement_metrics.spec.ts`（Vitest） | T1 | DONE（`7210f1d`） | **IMPLEMENTED_UNVERIFIED** | 格式化单测覆盖；无 E2E 断言页面实际显示位数 | frontend/test | P-10 |
| U-10 | 市场搜索空态大片留白；「共 86 个品种」不随搜索变化 | `MarketView.vue:39-56/157-172`：空态占满、计数联动 | `/market` | `market_quotes.spec.ts`（E2E）；`market_view.spec.ts` | T2 | DONE（D 批） | **VERIFIED_DONE** | 无 | frontend | — |
| U-11 | 用户管理删除按钮暗色对比低；顶栏与卡片双标题冗余 | `UsersView.vue:226` 单页标题；按钮样式 | `/users` | `users.spec.ts`（E2E） | T2 | DONE（`6d66773`） | **VERIFIED_DONE** | 删除仍为 `window.confirm`（见 S-11，非 U-11 范围） | frontend | — |
| U-12 | 策略页实例 STOPPED 时 toast/说明英文 | `lib/strategy_display.ts`、`status_text.ts` | `/strategies/:id` | `strategy_labels_view.spec.ts`（Vitest） | T1 | DONE | **IMPLEMENTED_UNVERIFIED** | 中文映射有单测；无 E2E 断言 toast 文本 | frontend/test | P-10 |
| U-13 | 创建策略成功 toast 仍显示 `STOPPED` 英文 | 同上，中文状态映射 | `/strategies` | `strategy_labels_view.spec.ts`（Vitest） | T1 | DONE | **IMPLEMENTED_UNVERIFIED** | 同上 | frontend/test | P-10 |
| U-14 | 策略类型 `USER` 显示英文 | 同上，类型中文化 | `/strategies` | `strategy_labels_view.spec.ts`（Vitest） | T1 | DONE | **IMPLEMENTED_UNVERIFIED** | 同上 | frontend/test | P-10 |
| U-15 | 不同页面布局/断点/留白不统一 → 全局布局规范：栅格、间距、断点、内容区占满、窄屏策略 | `theme.css` 令牌；`App.vue`；各页 `@media`；规范 `docs/agents/ui.md` | 全站 | `2a15cb7` 实施；`ecd9e0b` 补 E2E；截图矩阵；`vue-tsc` | T3 | DONE（`2a15cb7`） | **IMPLEMENTED_UNVERIFIED** | **成交量副图空白/固定 `min-height:540px`（`SymbolView.vue:678`，图表 460px）未真实复现**；KLineChart 主动移除 VOL；分时图副图 `TimeShareChart.vue` grid 高度 20% 已实现但无数据/无 E2E 断言 | ui/frontend | P-08 |

---

## 3. F 用户可见项（当前标 DONE/PASS）

> 仅列用户可见行为；证据引用 `baseline-findings.md §0` 的 CLOSED 事实与测试文件。
> 纯后端数据/运维项不列。**只有 T0/T1 的行按 v1 规则降级为 IMPLEMENTED_UNVERIFIED。**

| ID | 用户需求 / 冻结口径 | 代码入口 | 页面/组件 | 证据 | 等级 | 文档旧状态 | v1 状态 | 缺口/说明 | owner |
|---|---|---|---|---|---|---|---|---|---|
| F-01 | 详情页平多/平空都要能平；不能固定 `SHORT+CLOSE` | `OrderPanel.vue`、`lib/order.ts` | `/market/:symbol` | `order_confirm.spec.ts`（E2E）；`order_panel.spec.ts` | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-02 | 总览持仓行平仓无二次确认 | 行内平仓已移除；持仓表只读、点击进详情 | `/dashboard` | F-03 定向 E2E 15；`home_view.spec.ts` | T2 | CLOSED | **VERIFIED_DONE** | 原行内入口被移除而非加确认，符合现行口径 | frontend |
| F-03 | 平仓按实际持仓合约，不按行情主力 | `lib/position_table.ts`、`OrderPanel.vue` | `/market/:symbol` | 定向 E2E 15；`83f3832` | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-06 | 保护单创建校验合约/持仓/数量 | `protective_order_service.py` | `/protective-orders` | `protective_orders.spec.ts`（E2E）；pytest | T2 | CLOSED | **VERIFIED_DONE** | 无 | backend |
| F-08 | 快照损坏不得伪装空持仓 | `trading.py:339-355`、`broker_snapshot.py` | `/dashboard` | pytest（`trading_router`） | T0 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 后端 fail-closed 有单测；无 E2E/真实快照损坏复现 | backend/test |
| F-09 | 对账失败只阻断新开仓，不减仓/保护单 | `trade_gateway._session_for(reduce_only)` | 交易链路 | `test_trade_gateway.py`；F-10 真实只减仓 | T3 | CLOSED | **VERIFIED_DONE** | 无 | backend |
| F-10 | 人工平仓异步任务：202、完全隐藏、失败 toast、不自动撤单 | `manual_close*`、`close-tasks`；`lib/manual_close.ts` | `/market/:symbol` | `manual-close-async.spec.ts`（E2E）；331 真实 CTP PASS | T3 | CLOSED | **VERIFIED_DONE** | 无 | backend/frontend |
| F-11 | SSE 跨用户越权隔离 | `stream.py`、`bus.py`、作用域频道 | 全站 | `store.spec.ts`（Vitest）；双用户 pytest | T1 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 安全断言有双用户 pytest；无真实浏览器双会话 E2E | backend/test |
| F-18 | 行情列表盘中价格/涨跌幅实时，不回退日线 | `MarketView.vue`、`stores/market.ts` | `/market` | `market_quotes.spec.ts`（E2E）；13:30 真实 PASS | T3 | CLOSED | **VERIFIED_DONE** | 仅 13:30 时段验，未覆盖全部时段 | frontend/backend |
| F-22 | 策略刷新要重拉详情/实例 | `StrategiesView.vue` | `/strategies` | `strategies.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-23 | 切换策略旧响应不得覆盖新详情 | 请求序号 | `/strategies/:id` | `strategies.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-24 | busy 时其他实例按钮禁用 | `StrategiesView.vue` | `/strategies` | `strategies.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-25 | 版本列表展示每版 code | `StrategyDetailView.vue` 版本代码预览 | `/strategies/:id` | `strategies.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 只读文本预览与 R-01 编辑器缺口不同 | frontend |
| F-26 | 回测轮询静默 | `BacktestView.vue` | `/backtest` | `backtest.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-28 | 普通用户不显示参数扫描按钮 | `BacktestView.vue:1200` `isAdmin` | `/backtest` | `backtest_scan_permission.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-29 | 取消回测二次确认 | `BacktestView.vue:1475-1496` | `/backtest` | `backtest_settlement.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-31 | CSV equity 透传 | `settlement.py`、`trading.py` | `/settlements` | pytest 17 | T0 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 后端单测；无页面文件导入 E2E 断言 CSV 透传 | backend/test |
| F-32 | 无日期按 CST 自然日 | `settlement.py:153` | `/settlements` | pytest 17 | T0 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 后端单测；无 E2E | backend/test |
| F-33 | 差异颜色按业务语义 | `SettlementsView.vue` | `/settlements` | `backtest_settlement.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 差异仍用 `text-up`（P2，见 P-13） | frontend |
| F-34 | 登录/改密失败不显示 API 原文、自动消失 | `ErrorNotice.vue`、`api/auth.ts` | `/login`、`/password` | `error_feedback.spec.ts`（E2E）；`auth.spec.ts` | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-42 | 404 页 | `NotFoundView.vue`、`router.ts` | 全局 | `app.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-43 | 亮色主题图表坐标轴/网格/提示可读 | `KLineChart.vue:155`、`TimeShareChart.vue:54` 读 CSS 变量 | `/market`、`/market/:symbol`、`/backtest` | `symbol_view.spec.ts`；亮色截图签收 | T3 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-44 | 分时平盘不用红线 | `TimeShareChart.vue`、`lib/order.ts` | `/market/:symbol` | `intraday.spec.ts`（Vitest） | T1 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 纯函数/组件单测；无 E2E 断言平盘颜色 | frontend/test |
| F-45 | 生产页面接入 SSE signal/fill | `stores/trading.ts`、`HomeView.vue` | `/dashboard` | `store.spec.ts`；B-012 真实信号 | T3 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-53 | 策略/实例/版本删除 API | `strategies.py:203/275/294` | `/strategies/:id` | `strategies.spec.ts`（E2E）；pytest | T2 | CLOSED | **VERIFIED_DONE** | 无 | backend |
| F-63 | Decimal 原样展示 | `fmt`/tick 精度 | 保护单/结算 | `protective.spec.ts`、`settlement_metrics.spec.ts`（Vitest） | T1 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 格式化单测；无页面 E2E 位数断言 | frontend/test |
| F-65 | 确认框在视口内 | `OrderConfirmModal.vue` teleport/居中 | `/market/:symbol` | `order_confirm.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-66 | 弹窗不再全宽 | modal 令牌/620 | `/backtest`、策略、账号 | `backtest.spec.ts`（E2E）+ 截图 | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-67 | OCO 可成组并更新止损/止盈价 | `ProtectiveOrderModal.vue`、`ProtectiveOrdersView.vue` | `/protective-orders`、`/market/:symbol` | `protective_order_workflow.spec.ts`（E2E）；331 OCO 真实 PASS | T3 | CLOSED | **VERIFIED_DONE** | 列表页整组改价；K 线拖线单腿问题见 R-12 | backend/frontend |
| F-69 | 无 `#ID`、每用户唯一使用中 | `/me id`、`ownerScope`、`AccountsView` | `/users`、`/accounts` | `users.spec.ts`、`accounts.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend/backend |
| F-70 | 五档列对齐 | `OrderBook.vue` | `/market/:symbol` | `orderbook.spec.ts`（Vitest） | T1 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 组件单测；无 E2E 列对齐断言 | frontend/test |
| F-71 | 最高/最低有值 | `tq_stream.py` highest/lowest 映射 | `/market`、详情 | 真实 Redis + `market_quotes.spec.ts`（E2E） | T3 | CLOSED | **VERIFIED_DONE** | F-80 后 `md:last` 为 TQ-only | backend |
| F-72 | 夜盘分时左侧正常 | `SymbolView.vue`、`TimeShareChart.vue` | `/market/:symbol` | 夜盘 22:08 复跑 PASS（真实） | T3 | CLOSED | **VERIFIED_DONE** | 跨零点 02:30 未单独回放 | frontend |
| F-73 | 成交动态只含成交、状态中文、可点详情 | `HomeView.vue` | `/dashboard` | `trade_detail.spec.ts`（E2E）；`home_view.spec.ts` | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-74 | 黄线/单根 K 处理 | 回测 `initialOverlay=[]` | `/backtest` | `backtest.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-75 | 数量 −10/−5/+5/+10 | `OrderPanel.vue` | `/market/:symbol` | `order_confirm.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-76 | 当前挂单 + amend | `OpenOrdersCard.vue`、`trading.py:571/965` | `/dashboard` | `open_orders.spec.ts`（E2E）；`open_orders_card.spec.ts`、`order_amend.spec.ts` | T2 | CLOSED | **VERIFIED_DONE** | 同 R-19 | frontend/backend |
| F-77 | 结算权益曲线/指标 | `SettlementsView.vue`、`equity_curve.py` | `/settlements` | `settlement_metrics.spec.ts`（Vitest） | T1 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 指标/曲线有单测；E2E 覆盖见 R-17，但本行独立证据不足 | backend/frontend |
| F-78 | SSE 裸频道无前缀 | `stream.ts`、`stores/trading.ts` | 全站 | B-012 tick 6s/无前缀真实 PASS | T3 | CLOSED | **VERIFIED_DONE** | 无 | frontend/backend |
| F-83 | 保护单用持仓合约级行情触发 | `trade_gateway` 合约级 + `QuoteSnapshotReader` | `/protective-orders` | 331 rb STOP 3044 真实触发 | T3 | CLOSED | **VERIFIED_DONE** | 无 | backend |
| F-87 | 禁用用户/live 权限变更即时收敛 | 实例停止 + 出口拒绝 + 审计 | 交易链路 | B-011 真实运行态 PASS | T3 | CLOSED | **VERIFIED_DONE** | 有 PENDING 的真实禁用路径 N/A | backend |
| F-97 | 浮盈/保证金以后端权威快照，缺失标未知/估算 | `HomeView.vue:194`、`lib/field_source.ts` | `/dashboard` | `field_source.spec.ts`、`home_view.spec.ts`（Vitest） | T1 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 单测覆盖字段来源；无 E2E 真实缺失字段展示 | frontend/test |
| F-98 | 结算账号切换竞态 | `SettlementsView` 请求序号 | `/settlements` | `backtest_settlement.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-99 | 保护单账号切换竞态 | `ProtectiveOrdersView` 序号 | `/protective-orders` | `protective_orders.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-101 | 回测策略版本竞态 | `BacktestView` 序号 | `/backtest` | `backtest_strategy_switch.spec.ts`（E2E） | T2 | CLOSED | **VERIFIED_DONE** | 无 | frontend |
| F-102 | 重复提交/实盘双开 | 前端提交锁 + 后端唯一约束/配额 | `/strategies` | `strategies_double_submit.spec.ts`（Vitest）；pytest | T1 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 无 E2E 连点/双开断言 | frontend/backend |
| F-107 | Setup 提交绕过校验 | `SetupView.vue:24-32` in-flight + valid | `/setup` | `setup_view.spec.ts`（Vitest） | T1 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 无 E2E | frontend/test |
| F-109 | 确认框摘要与最终 payload 同源；可平量降 0 不静默关闭 | `OrderPanel.vue:122-131` | `/market/:symbol` | `order_panel.spec.ts`（Vitest） | T1 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 无 E2E 断言同源摘要 | frontend/test |
| F-113 | 交易时段/夜盘/国债 15:15 | `lib/trading_sessions.ts`、后端数据驱动 | `/market/:symbol`、回测 | `market_store.spec.ts`、`time_display.spec.ts`、pytest | T1 | CLOSED | **IMPLEMENTED_UNVERIFIED** | 纯函数单测；无 E2E | frontend/backend |
| F-114 | CTP 认证失败自愈/窗口恢复 | `trade_gateway`/`md_gateway` 重建 | 运行态（恢复后行情/对账） | B-013 16:00 窗口恢复 PASS | T3 | CLOSED | **VERIFIED_DONE** | 无 | backend |
| F-115 | CTP UserID 长度 / AuthCode 新建必填 | `AccountsView.vue:425/1007`；后端校验 | `/accounts` | `accounts.spec.ts`（E2E）；pytest；生产 318 恢复 | T3 | CLOSED | **VERIFIED_DONE** | warning 两条保留（升级 2.1.8 无效） | backend/frontend/ops |

---

## 4. S-11 子项（用户/权限/配额场景中的删除语义）

| ID | 需求原文 / 冻结口径 | 代码入口 | 页面/组件 | 证据 | 等级 | 文档旧状态 | v1 状态 | 缺口/说明 | owner | 下一步 |
|---|---|---|---|---|---|---|---|---|---|---|
| S-11 | 用户/权限/配额场景：建用户/改配额/禁用；建/编辑/激活交易账号；只看自己的数据；**删除用户/账号需二次确认 + 影响说明** | `UsersView.vue:207-212` 用 `window.confirm` 且仅提示「策略/实例/回测一并删除」，未提交易账号/保护单级联；`AccountsView.vue:669-675` 直接 `DELETE` **无确认** | `/users`、`/accounts` | `users.spec.ts`、`accounts.spec.ts`（E2E，主路径）；无删除确认 E2E | T2 | DONE（A 门禁 PASS） | **PARTIAL** | 主路径真；**账号删除无二次确认/级联提示，用户删除用原生 confirm 且级联说明不完整**；F-04/F-05 仍 DEFERRED；**场景 DONE 掩盖子项缺失** | frontend/product | P-06/P-07 |

---

## 5. P2 / W-MA / F-80 用户可见项

### 5.1 P2（当前标 DONE）

| ID | 需求 / 冻结口径 | 代码入口 | 页面/组件 | 证据 | 等级 | 文档旧状态 | v1 状态 | 缺口/说明 | owner |
|---|---|---|---|---|---|---|---|---|---|
| P2-01 | admin 多 owner `activeId` 取第一个 → 默认只看自己；显式 owner 才看他人且只读 | `stores/ownerScope.ts`、`AccountsView`/各数据页 | `/accounts`、`/dashboard`、`/settlements`、`/protective-orders` | `accounts_owner_scope.spec.ts`、`owner_scope_pages.spec.ts`（Vitest） | T1 | DONE（`b24836e`） | **IMPLEMENTED_UNVERIFIED** | 无 E2E 断言跨 owner 只读路径 | frontend/backend/test |
| P2-02 | 下单 POST 无 `account_id` → 必填、前端显式携带 | `ManualOrderIn`、`CloseTaskIn`；`lib/manual_order.ts` | `/market/:symbol`、`/dashboard` | `manual_order.spec.ts`、`api_owner_params.spec.ts`（Vitest） | T1 | DONE（`b24836e`） | **IMPLEMENTED_UNVERIFIED** | 无 E2E 断言请求体必填/缺失 422 | frontend/backend |
| P2-03 | 请求挂起无超时 → 统一 `apiFetch` 15s/长请求 60s/AbortSignal | `api/client.ts` | 全站 | `api_client.spec.ts`（Vitest） | T1 | DONE（`cb05621`） | **IMPLEMENTED_UNVERIFIED** | 单测覆盖超时；无 E2E 慢请求路径 | frontend |
| P2-04 | 拒单 `reject_reason` 为空 | `trade_gateway` StatusMsg/ErrorID/ErrorMsg | 成交/订单展示 | 后端 pytest | T0 | DONE | **IMPLEMENTED_UNVERIFIED** | 无前端展示 E2E（见 P-14） | backend/frontend |
| P2-05 | `InsertTime` 与本地差约 6.5 分钟 → 同时展示柜台时间 + 本地接收时间，原样落库 | `TradeDetailModal.vue:147-152`、`lib/time_display.ts` | `/dashboard` 成交详情 | `trade_detail.spec.ts`（E2E）；`time_display.spec.ts` | T2 | DONE（`b292c15`） | **VERIFIED_DONE** | 无 | frontend/backend |
| P2-08 | Balance 缺失不得回落 Available | 后端资金摘要 | `/dashboard` 资金来源 | `field_source.spec.ts`（Vitest）；pytest | T1 | DONE | **IMPLEMENTED_UNVERIFIED** | 无 E2E 真实缺失字段 | backend/frontend |

### 5.2 W-MA 多账号在线执行（用户可见行为）

| ID | 需求 / 冻结口径 | 代码入口 | 页面/组件 | 证据 | 等级 | 文档旧状态 | v1 状态 | 缺口/说明 | owner |
|---|---|---|---|---|---|---|---|---|---|
| W-MA-A/B/C/D | 切换不再停旧实例：旧实例 `DRAINING`、旧账号 `retained` 继续保护/减仓/撤单/对账；新单走新 active；切换取消旧 OPEN/UNKNOWN PENDING、保留 CLOSE | `AccountRuntimeRegistry`、`trade_gateway`、`md_gateway`（`bcfb99f` + `3b9067c`） | 运行态；账号页运行态展示 | 后端定向 292/269/273/294/381 passed；R0 1936 | T0 | DONE（代码） | **IMPLEMENTED_UNVERIFIED** | 真实 SimNow 双账号切换/retained 保护/断线恢复未验（W-MA-F） | backend/test |
| W-MA-E | 账号页 ACTIVE/RETAINED/IDLE 三态、retained 原因、切换预检/容量阻断、DRAINING/继续保护提示、admin 他人只读 | `AccountsView.vue:244-251/563-644/1080-1135`、`lib/accountUsage.ts`、`lib/accountSwitch.ts` | `/accounts` | `accounts_retained.spec.ts`、`accounts_switch_retained.spec.ts`（E2E，mock） | T2 | DONE（`ecd9e0b`） | **IMPLEMENTED_UNVERIFIED** | 真实后端联调依赖 W-MA-F；mock 不足以证明运行态 | frontend/test |
| W-MA-F | 真实 SimNow 双账号 + 真实券商（真实券商段 DEFERRED） | — | 运行态 | 无 | — | OPEN（SimNow）/ DEFERRED（券商） | **BLOCKED** | 需 16:00–09:00 窗口 + 双账号；不判代码失败 | backend/test |

### 5.3 F-80 行情分源（用户可见结果）

| ID | 需求 / 冻结口径 | 代码入口 | 页面/组件 | 证据 | 等级 | 文档旧状态 | v1 状态 | 缺口/说明 | owner |
|---|---|---|---|---|---|---|---|---|---|
| F-80-A | 按环境分源：LIVE 只认 active 账号 CTP；LIVE 无 CTP → `quote_unavailable` fail-closed，禁止 TQ/旧价替代 | `QuoteSnapshotReader`、`trade_gateway`、`R-10` 守卫 | `/market/:symbol`、`/dashboard` | `market-source.spec.ts`（E2E）；`test_quote_snapshot_reader.py`；B-013 PASS | T3 | DONE（`4dfdb60`） | **VERIFIED_DONE** | 真实券商 LIVE 双账号未验（W-MA-F 券商段 DEFERRED） | backend |
| F-80-B | key 分离：`md:last` TQ-only；`md:ctp:last:{account_id}:{contract}` 仅 md_gateway 写；禁双写/跨源拼接 | `tq_stream.py`、`md_gateway` | 行情展示 | `test_ctp_quote_keys.py`、`test_md_gateway.py` | T0 | DONE | **IMPLEMENTED_UNVERIFIED** | 后端 key 单测；无真实 Redis 双源并发 E2E | backend/test |
| F-80-C | UI 来源徽标、涨跌幅只按同源 `pre_settlement`（缺失 `--`）、五档不补档、LIVE 不可执行时开仓/保护单入口禁用 | `QuoteSourceBadge.vue`、`SymbolView.vue`、`OrderPanel.vue:526-527` | `/market`、`/market/:symbol` | `market-source.spec.ts`（6 项 mock E2E）；`quote.spec.ts` | T2 | DONE | **PARTIAL** | 展示规则真；**REST `unavailable` 与 SSE tick（可能无 `quality`）合流存在反复切换/闪烁风险**，未真实行情复现；见 P-09 | frontend/backend |
| F-80-D | 账号 `ctp_session_profile`（`STANDARD`/`SIMNOW_7X24`）显式选择，同时门控行情+交易 | `ctp_session_profile.py`、`AccountsView.vue`、migration `b9c0d1e2f3a4` | `/accounts` | `ctp_session_profile.spec.ts`；`accounts.spec.ts`（E2E） | T2 | DONE | **VERIFIED_DONE** | 无 | backend/frontend |
| F-80-E | 行情展示稳定性：同一品种在 REST 轮询与 SSE tick 之间不得出现来源/质量反复切换、价格闪断 | `stores/market.ts:144-181`（tick 合并）、`lib/quote.ts:281-330`（`mergeTickQuote`） | `/market`、`/market/:symbol` | 无真实行情闪烁复现；`quote.spec.ts` 仅单测 | T1 | 未单列 | **PARTIAL** | tick 不保证带 `quality`；REST 每 10s 写 `unavailable`，`mergeTickQuote` 保留 prev.quality 或按 source 判可展示，存在「不可用↔可展示」反复；见 P-09 | frontend/backend |

---

## 6. 假 DONE 汇总

> 判定：文档标 `DONE/PASS`，但需求原文的核心子项未实现，或只覆盖部分路径。

| # | 项 | 文档旧状态 | v1 状态 | 核心缺口 | 证据 |
|---|---|---|---|---|---|
| 1 | R-01 策略代码编辑器 | DONE（S-08/C2） | PARTIAL | 仍 `n-input type=textarea`；无高亮/缩进/行号/错误定位 | `StrategyDetailView.vue:955-966` |
| 2 | R-09 策略编辑器/运行检查 | DONE（S-08/C2） | PARTIAL | 同 R-01；无「运行检查」（仅语法/导入白名单）；多品种多周期逗号文本 | 同上；`strategies.py` validate |
| 3 | R-02 扫描品种选择 | DONE（C1） | PARTIAL | 新建回测已分组；**扫描仍逗号手输** | `BacktestView.vue:1536` |
| 4 | R-03 扫描参数表单化 | DONE（C1） | PARTIAL | 结算上传/新建参数真；**扫描基础参数/网格仍 JSON textarea** | `BacktestView.vue:1544-1548` |
| 5 | R-08 策略侧更新止损 | DONE（W12-B） | PARTIAL | 保护单 UI/手动真；**策略 SDK 无更新已有保护单触发价 API** | `strategy_sdk.py:165-238` |
| 6 | R-11 交易明细拆两页 | DONE（C1） | PARTIAL | 需求/backlog 写「拆两页」，实际同页两 Tab | `BacktestView.vue:171/484` |
| 7 | R-12 OCO 拖线整组改价 | DONE（W12-B） | PARTIAL | 列表页 OCO 整组改价真；**K 线拖线只 PATCH 单腿** | `SymbolView.vue:280-291` |
| 8 | S-11 用户/账号删除确认 | DONE（A 门禁） | PARTIAL | 账号删除无确认/无级联提示；用户删除原生 confirm 且级联说明不全 | `AccountsView.vue:669-675`、`UsersView.vue:207-212` |
| 9 | U-15 成交量副图/布局 | DONE（`2a15cb7`） | IMPLEMENTED_UNVERIFIED | 成交量副图空白/固定 `min-height:540px` 未真实复现；无专项 E2E | `SymbolView.vue:678`、`TimeShareChart.vue:120-124` |

**不是假 DONE（本次核对为真）**：结算文件上传、保护单 OCO 成组/列表整组改价、成交详情、当前挂单 amend、回测弹窗 620、新建回测分组/表单化。

---

## 7. 当前问题清单

> 每条必须有可执行的下一步与验收标准，禁止「待修复」。严重度定义：
> **P0** 资金/数据不可逆损失或交易安全；**P1** 核心需求缺口或高概率用户受阻/误判；**P2** 体验/一致性/证据债。

| ID | 问题 | 用户可见影响 | 证据（代码/测试/记录） | 严重度 | owner | 下一步 | 验收标准 |
|---|---|---|---|---|---|---|---|
| P-01 | 策略代码编辑器仍是纯 textarea，无高亮/缩进/行号/错误定位（R-01/R-09） | 编写策略易缩进错、难定位语法错误；与「代码编辑器」需求不符 | `StrategyDetailView.vue:955-966`；无编辑器 E2E | P1 | frontend/ui | 用户先定编辑器技术（Q2）→ 单批实现 | `npx vue-tsc -b` 通过；新增 `strategy-editor.spec.ts` E2E：`/strategies/:id` 源码 Tab 断言行号、缩进、高亮 class、校验错误定位；`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/strategy-editor.spec.ts` 通过 |
| P-02 | 参数扫描仍逗号手输品种 + 两处 JSON textarea（R-02/R-03） | 扫描需手写品种/JSON，易格式错误；与「不要手输/不写 JSON」需求不符 | `BacktestView.vue:1536/1544-1548/767` | P2 | frontend | 复用 `instrumentGroups` 分组面板；基础参数按版本 schema 表单、扫描网格改结构化行编辑 | `backtest_scan.spec.ts` 或新 E2E 断言扫描弹窗无 `textarea`、品种为分组多选；`vue-tsc` 通过；`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/backtest.spec.ts` 通过 |
| P-03 | 策略 SDK 无更新已有保护单止损价 API（R-08 策略侧） | 策略无法按行情移动/调整已存在保护单止损，只能开仓时一次性带止损；无人值守风控不完整 | `strategy_sdk.py:165-238`；API 已有 `PATCH /protective-orders/{id}`、`PATCH /oco/{group}` 但 SDK 未暴露 | P1 | backend/architect | 先由 architect 冻结 SDK 契约（Q4）：新增 `update_stop`/`update_protective` 或明确「不可更新」为非目标 | 契约冻结文档 1 份（SDK 方法名/参数/幂等/失败语义）；若实现：`pytest` 新增 SDK 单测 + 策略沙箱集成测试；文档同步 `inventory.md` |
| P-04 | 回测交易明细为同页两 Tab，未按需求拆两页（R-11） | 交易列表与 K 线买卖点同页切换，深链/返回路径与需求不符 | `BacktestView.vue:171/484`；backlog R-11 原文「拆两页」 | P2 | frontend/product | 确认是否接受同页 Tab；若坚持拆页，加路由 `/backtest/:id/trades`、`/backtest/:id/chart` | 新路由可达且刷新保持；`backtest.spec.ts` 断言两个 URL + 浏览器返回；`vue-tsc` 通过 |
| P-05 | K 线拖线改 OCO 保护单只改单腿，另一腿不联动（R-12） | OCO 组止损/止盈不对称，一腿已改、另一腿仍旧值，保护失效或误触发 | `SymbolView.vue:280-291` 只传 `row.id`；后端已有整组 PATCH | P1 | frontend/backend | 拖线时若 `oco_group` 非空，确认框显示整组两腿旧→新价，提交走 `PATCH /oco/{group}` 或逐腿原子更新 | E2E：两条 OCO 腿 ARMED → 拖动一腿 → 确认框出现两腿摘要 → 提交后列表两腿 `trigger_price` 均为新值；失败时两腿均回弹；`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/protective_order_workflow.spec.ts` 通过 |
| P-06 | 账号删除无二次确认、无级联影响提示（S-11/F-04） | 误点即删账号；用户不知道会级联删保护单、orders/trades 外键置空、审计断链 | `AccountsView.vue:669-675` 直接 DELETE；F-04 DEFERRED | P1 | frontend/product | 改为居中二次确认，列出「保护单删除、历史订单/成交 account_id 置空、不可恢复」；删除按钮需输入账号名或勾选确认 | E2E：点击删除 → 出现确认框含级联文案 → 取消不发 DELETE → 确认才发；`accounts.spec.ts` 通过 |
| P-07 | 删除用户级联删除全部交易账号与保护单，历史订单/成交断链（F-05） | 普通用户删除后看不到自己的历史成交/订单；审计链断裂 | `UsersView.vue:207-212`；`models.py` 级联；F-05 DEFERRED | P1 | product/backend | 产品先定生命周期语义（软删除/归档/禁止删有数据用户），再改后端级联 | 决策记录 1 份；若软删除：`pytest` 断言删除后订单/成交仍可按 owner 查、审计保留；前端 E2E 断言删除后不可登录但历史可查 |
| P-08 | 成交量副图空白 / 图表卡固定 `min-height:540px` 与图表 460px 留白（U-15） | 分时成交量副图可能整段空白；K 线下方固定留白，窄屏观感差 | `SymbolView.vue:678`（540px）、`:722`（460px）；`TimeShareChart.vue:120-124`（副图 20%）；`KLineChart.vue:300-301` 移除 VOL | P2 | ui/frontend | 先在真实浏览器复现并截图定位：是分时副图无数据、还是 K 线卡高度差；再决定补数据/调高度/补规范 | 复现截图（正常行情 + 休市 + 无 tick 三种）；修复后 `SymbolView` 无固定空白（截图对比）；新增 E2E 断言分时副图 canvas 高度 > 0 且成交量 series 有点；`vue-tsc` 通过 |
| P-09 | 行情闪烁：REST `unavailable` 与 SSE tick（可能无 `quality`）合流导致展示反复（F-80-C/E） | 价格/来源徽标在「行情不可用」与实时价之间跳动；用户误判行情中断或已恢复 | `stores/market.ts:144-181`；`lib/quote.ts:281-330`；tick 不保证 `quality` | P1 | frontend/backend | 后端 tick payload 补 `quality/source/environment`；前端合流以「同源 + 质量单调不升级」为准，REST 失败不得被无 quality tick 直接升级为可展示 | 新 E2E `market-flicker.spec.ts`：REST 返回 `unavailable` + SSE tick 无 quality → 价格保持 `--`、徽标不闪；tick 带 `quality=unavailable` 亦不展示；真实行情 10 分钟录屏/日志无 source 反复；`vue-tsc` 通过 |
| P-10 | 28 项用户可见需求仅有 T0/T1 证据，未真实浏览器/真实链路验证 | 「DONE」来自单测或 mock，真实页面可能不一致（本轮已降级 28 项） | 见 §3/§5 各 `IMPLEMENTED_UNVERIFIED` 行 | P2 | test/各 owner | 按批次补 E2E 或 T3 证据；优先行情/交易/删除类 | 每项至少一条 E2E（T2）或真实链路记录（T3）写入本矩阵；状态升级需附命令与退出码 |
| P-11 | W-MA-F 真实 SimNow 双账号 retained/切换/断线未验（B-017） | 多账号在线执行的真实行为未证明；切换后旧账号保护是否持续在线无真实证据 | 矩阵 §5.2；product.md 当前阶段 | P1 | test/backend | 16:00–09:00 窗口执行双账号脚本；真实券商段维持 DEFERRED | 证据目录：两账号 A/R 三态、切换后旧账号保护单触发、断线恢复各 1 条；`backend/data/acceptance/<date>/wma-f/` 落盘；结论写入本矩阵 |
| P-12 | 弹窗内失败仍写页面级 alert，可能被遮罩挡住（F-30） | 用户在弹窗内操作失败看不到原因 | 矩阵旧 §6 Q8；`modalError` 仅部分页面 | P2 | frontend | 统一弹窗错误槽（`modalError`） | E2E：策略/结算/回测弹窗内触发失败 → 错误在弹窗内可见、可关闭；`error_feedback.spec.ts` 扩展通过 |
| P-13 | 结算「差异」用涨红 `text-up`，业务状态色与涨跌色未分离（U-08/F-33） | 差异=0 通过时也会被红色误导为亏损/异常 | `SettlementsView.vue:550-551/663` | P2 | frontend/ui | 差异用中性/业务色（成功绿、异常红），与涨跌色令牌分离 | 截图 + `backtest_settlement.spec.ts` 断 class 非 `text-up`；`vue-tsc` 通过 |
| P-14 | 拒单原因 `reject_reason` 无前端展示 E2E（P2-04） | 拒单时用户可能看不到具体原因 | 后端 pytest；无前端 E2E | P2 | frontend/backend | 成交/订单详情展示拒因；补 E2E | E2E：mock 拒单 `reject_reason` → 详情可见中文原因；`open_orders.spec.ts` 或新 spec 通过 |
| P-15 | 结算「每日自动生成并导入」未实现（R-17 可做则做） | 用户仍需手动导入结算文件 | `SettlementsView.vue`；需求原文「可做则做」 | P2 | product/backend | 用户决定是否升级为正式需求 | 决策记录；若做：定时任务 + 幂等 + 失败告警；`pytest` + 真实结算文件样例验收 |
| P-16 | 策略「运行检查」仅语法/导入白名单，非沙箱 dry-run（R-09） | 策略能保存但运行时才暴露逻辑/环境错误；用户以为已检查 | `strategies.py` validate；`strategy_sdk.py` | P1 | backend/product | 先定 Q5：语法校验是否足够；若需运行检查，设计沙箱 dry-run（只读行情、禁下单） | 契约/决策记录；若实现：`pytest` 沙箱 dry-run 通过/失败用例；前端按钮与错误展示 E2E |

---

## 8. MISSING / PARTIAL 汇总

**MISSING（整项未实现）**：0 项。

**PARTIAL（10 项）**：

| ID | 缺失子项 | 所属问题 |
|---|---|---|
| R-01 | 代码编辑器（高亮/缩进/行号/错误定位） | P-01 |
| R-02 | 扫描品种仍逗号手输 | P-02 |
| R-03 | 扫描基础参数/网格仍 JSON textarea | P-02 |
| R-08 | 策略侧更新已有保护单止损价 | P-03 |
| R-09 | 代码编辑器 + 运行检查 + 结构化多品种多周期 | P-01/P-16 |
| R-11 | 交易明细未拆两页（同页两 Tab） | P-04 |
| R-12 | OCO 拖线只改单腿 | P-05 |
| S-11 | 账号删除无二次确认/级联提示；用户删除级联说明不全 | P-06/P-07 |
| F-80-C | REST unavailable 与 SSE tick 合流闪烁风险 | P-09 |
| F-80-E | 行情展示稳定性未真实复现 | P-09 |

**IMPLEMENTED_UNVERIFIED（28 项）**：U-01/U-07/U-09/U-12/U-13/U-14/U-15；F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-77/F-97/F-102/F-107/F-109/F-113；P2-01/P2-02/P2-03/P2-04/P2-08；W-MA-A/B/C/D、W-MA-E；F-80-B。

**BLOCKED（1 项）**：W-MA-F（真实 SimNow 双账号，外部窗口/账号条件）。

**SUPERSEDED（2 项）**：R-05（由 R-08 取代）、U-03（由 R-06/R-15 承接）。

---

## 9. 需用户决策项（未定前不得升级状态）

| # | 决策点 | 选项 | 推荐 | 影响项 |
|---|---|---|---|---|
| Q1 | U-15「成交量副图空白/540」具体指什么 | A. 分时图成交量副图；B. K 线图下方固定留白；C. 两者都要 | 先复现再定，倾向 C | P-08 |
| Q2 | 策略代码编辑器技术路线 | A. 引入 CodeMirror/Monaco（需新增依赖）；B. 增强 textarea（行号/缩进/括号/错误定位） | 若允许新增依赖选 A；否则 B 先满足需求 | P-01/R-09 |
| Q3 | 参数扫描改造范围 | A. 仅品种分组；B. 品种分组 + 参数/网格表单化 | B（与 R-02/R-03 原文一致） | P-02 |
| Q4 | 策略更新止损语义 | A. 新增 SDK `update_stop` 类 API；B. 策略只能开仓时带止损，已有保护单不可改（明确非目标） | 需 architect 评估 A 的沙箱/幂等成本；若无人值守优先 A | P-03 |
| Q5 | R-09「运行检查」深度 | A. 语法/导入白名单即可；B. 沙箱 dry-run 实际执行 | A 作为当前语义兜底；B 另立需求 | P-16 |
| Q6 | 用户/账号删除确认是否本轮做 | A. 纳入本轮 UI 债；B. 继续 DEFERRED | A（资金/数据风险） | P-06/P-07 |
| Q7 | 结算每日自动导入是否升级为正式需求 | A. 升级；B. 保持「可做则做」 | 保持 B，除非用户明确 | P-15 |
| Q8 | R-11 是否接受同页两 Tab | A. 接受 Tab（改需求原文）；B. 拆两页 | 若深链/返回非刚需选 A；否则 B | P-04 |
| Q9 | 真实券商双账号是否本轮接入 | A. 继续 DEFERRED；B. 提供两个券商账号 | A | W-MA-F/F-80-A |

---

## 10. v1 冻结候选的确认与回滚

- 本文件为 **v1 冻结候选**：状态统计与问题清单以本文件为准；旧 `product.md`/`backlog.md` 中与此冲突的「DONE」以本文件降级结果为准，待主 agent 同步。
- **冻结前必须用户确认**：§9 的 Q1～Q9；确认后本文件转为 `v1 FROZEN`，后续变更走「验收变更控制」（实现缺陷/标准缺陷/需求变更/UX 摩擦），旧项标 `SUPERSEDED`。
- **未真实浏览器/真实行情项不得 VERIFIED_DONE**：本轮已把 28 项降为 `IMPLEMENTED_UNVERIFIED`；任何升级必须附 E2E/T3 证据与命令退出码。
- 本文件只做文档重整，未改代码/DB/容器，未 commit。

## 11. 本次核对方法与限制

- 逐项读了：`backlog.md §3/§4`、`inventory.md §一/§六/§八`、`baseline-findings.md §0`、`wave-12-scene.md` 执行记录、`docs/agents/ui.md`，以及 `frontend/src/views|components|lib|api` 与 `backend/src/futures_trading` 路由/服务/SDK 代码。
- **本轮新增代码核对点**：`StrategyDetailView.vue` textarea、`BacktestView.vue` 扫描表单、`SymbolView.vue` 拖线 PATCH 单腿、`AccountsView.vue`/`UsersView.vue` 删除、`TimeShareChart.vue` 副图 grid、`stores/market.ts` SSE tick 合流、`lib/quote.ts` `mergeTickQuote`、`strategy_sdk.py` 无 update_stop。
- **限制**：未运行 pytest/E2E/容器；证据等级为静态判定（依据仓库内测试文件与既有验收记录）。P-09/P-08 的「闪烁/空白」需真实浏览器与真实行情复现，本轮未复现，故不得 DONE。
- 未改动代码/DB/容器，未 commit；仅更新本文件。
