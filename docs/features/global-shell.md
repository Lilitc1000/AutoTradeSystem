# 全局壳与导航功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

### 外壳结构

- 非登录/首启页由 `App.vue` 渲染统一外壳：左侧固定侧栏（品牌“ATS 交易工作台”、导航、底部“AutoTradeSystem · P1”）+ 右侧主区（sticky 顶栏 + 内容区）。布局令牌、断点、内容区占满与留白规则统一见 `docs/agents/ui.md`「全局布局规范（U-15）」，**本文件不复述具体数值**；外壳代码 `App.vue:137,215,231,240`，令牌定义 `styles/theme.css:26-28`。
- `/login`、`/setup` 不套外壳：`isAuthPage` 按 `route.name` 判断，直接渲染 `router-view`（`App.vue:22、74-76`）。
- 顶栏标题由 `route.name` 映射 `TITLES`：`dashboard/trading` → 总览、`market` → 行情中心、`symbol` → 行情详情、`strategies` → 策略库、`protective-orders` → 保护单、`backtest` → 回测、`settlements` → 结算、`manual` → 行情中心、`accounts` → 交易账号、`users` → 用户管理、`password` → 修改密码；未命中回退“ATS 交易工作台”（`App.vue:42-57`）。
- 顶栏左侧标题旁内嵌 `TradeGuardBar`（交易保护状态/未读徽标入口），不占侧栏导航、不新增路由；仅本人活跃账号且未处于 owner 只读查看时渲染。右侧五项保持为交易账号切换器、主题切换标签、当前用户名、改密按钮、退出按钮。
- 顶栏右侧固定五项：交易账号切换器、主题切换标签、当前用户名、改密按钮、退出按钮（`App.vue:92-103`）。
- 侧栏导航为静态数组：总览 `/`、行情中心 `/market`、策略库 `/strategies`、保护单 `/protective-orders`、回测 `/backtest`、交易账号 `/accounts`；管理员追加结算 `/settlements`、用户 `/users`（`App.vue:24-40`）。`/password` 只从顶栏进入，不在侧栏。
- 当前路由高亮使用 `router-link` 的 `active-class="active"`，激活样式为 `--accent-soft` 背景 + `--accent` 文字（`App.vue:84、158-177`）。`/` 是重定向路由，`/market/:symbol` 与 `/market` 是两条独立路由记录，二者是否保持高亮见走查第 2 条。
- 侧栏固定宽度 `--sidebar-w: 208px`，无折叠按钮；≤760 只调整顶栏（隐藏用户名、缩小 padding），不折叠侧栏（`App.vue:240-253`；布局规则见 `docs/agents/ui.md`「全局布局规范（U-15）」）。全局紧凑模式仍不存在（F-46 DEFERRED），只有详情页 `OrderPanel` 的 `compact` 形态（隐藏卡片标题与右上 tag，内容仍全量；`OrderPanel.vue:54-76`）。

### 账号切换器

- 数据来自 `GET /api/accounts` → `tradeAccounts` store；`activeId` 只认 `owner_id === /me.id` 的 active 账号，下拉 label 只显示账号 `name`（不暴露资金账号/user_id/前置）（`stores/tradeAccounts.ts:12-42`；`api/accounts.ts:54-61`）。
- 组件挂载时调用 `store.load()`；有账号（`options.length > 0`）才渲染 200px 的 `n-select`，`value=activeId`，无激活账号时 placeholder 为“未激活账号”；无账号时渲染静态文本“未激活交易账号”（`AccountSwitcher.vue:21-22、46、51-62`）。
- 切换流程：`onSwitch` 先置 `switching` 防重入，随后立即 `accountStore.reset()` + `tradingStore.reset()`（清空旧账号数据），调用 `POST /api/accounts/{id}/activate`；成功后 `store.load()` 并派发 `trade-account-changed` 事件 + success toast“已切换激活交易账号（交易网关将自动重连）”；失败时 `message.error(e.message)`，再次 `store.load()` 并派发事件；`finally` 解除 loading（`AccountSwitcher.vue:24-44`）。
- 切换后页面数据如何恢复由各页面监听 `trade-account-changed` 实现，详见 `dashboard.md` 第 13 条、`accounts.md` 第 14 条、`market-symbol.md` 第 16 条等；本节只核对切换器控件本身的状态。
- 账号激活状态由后端 `is_active` 保存，刷新页面后重新拉取列表得到同一激活账号；切换器本身不额外持久化选择（`stores/tradeAccounts.ts:18-29`）。

### 交易保护入口（顶栏内嵌）

- 常驻入口显示“交易保护”和当前模式（正常/暂停新开仓/全部暂停），有未读风险时显示徽标；点击打开弹层，不跳转路由。弹层展示当前账号、全局/账号/生效模式、程序化实盘确认、对账/会话状态、报单撤单计数、重复报单窗口、阈值摘要与近期风险事件；提供“暂停新开仓”“全部暂停”“恢复”“设置”；管理员可见全局作用域和程序化实盘确认维护。普通用户只能操作本人账号，owner 只读查看他人时入口整体隐藏。
- 主动预警：组件定时轮询 `/api/trade-guard/status?account_id=`；新风险事件按 id 去重后 toast + 顶栏常驻徽标，首屏已有事件只进徽标不重复弹。账号切换（`activeId`）或 owner 只读作用域变化时同步清空旧状态/旧风险/弹层与未读，再按新账号加载；旧响应由请求序号和账号双重丢弃，避免“新账号名 + 旧账号状态/旧告警”。
- 控制/设置弹窗：原因必填（控制）、全部暂停二次确认并明确“阻止开仓/平仓/保护单新报单，不自动平仓/撤单，撤单仍允许”；阈值前端校验正整数、告警 ≤ 拦截，最终以服务端校验为准；错误在弹窗内可读展示，提交中禁止重复提交/关闭。保存阈值与程序化确认分两步（先配置后审批），部分失败提示已保存部分。完整规则与 API 见 `system-trading.md`「交易保护（Trade Guard）」。
- 不提供原始日志/独立合规中心；不改变现有路由表、侧栏和 owner 只读语义。“全部标为已读”由 `POST /api/trade-guard/ack` 持久化到当前登录用户（`trade_guard_event_acks`），刷新、切号或重新登录后已读事件不再变未读；只有之后新产生且未确认的事件才提示/进徽标。ack 失败时保留未读并在弹层内显示错误。已读状态按用户与账号隔离，不改 `risk_events` 原始行。

### 主题与色板

- 主题 store 初始值读 `localStorage` 的 `ats-theme`，只有 `"light"` 为亮色，其余（含无值）默认暗色；`watch` 把模式写回 localStorage，并设置 `document.documentElement.dataset.theme`；顶栏 `n-tag` 显示当前模式（“暗色”/“亮色”），点击 toggle；暗色时 `n-config-provider` 使用 naive-ui `darkTheme`（`stores/theme.ts:7-30`；`App.vue:72、96-98`）。
- CSS 色板定义 `--up: #f0304a`（红）、`--down: #0bab77`（绿）、`--flat: #8a8f99`，并提供 `text-up/text-down/text-flat` 工具类（`styles/theme.css:13-18、128-143`）。`changeClass` 对 null/0 返回 `text-flat`，正数 `text-up`，负数 `text-down`（`lib/order.ts:156-160`）。
- 图表硬编码与 CSS 相同的涨跌色：K 线阳线红/阴线绿（`KLineChart.vue:63-64、158-177`），分时价格线按昨收判红/绿（`TimeShareChart.vue:40-41、60-61、144-148`）。
- 盘口卖价用绿色、买价用红色（`OrderBook.vue:40、54`）；下单按钮买开红、卖开绿、平仓中性（`OrderPanel.vue`）；持仓方向 Tag 多=error 红、空=success 绿（`HomeView.vue:142-143`）。来源/状态类 Tag 的 success/warning 不代表涨跌（`SourceBadge.vue:35-38`）。
- 图表坐标轴、网格、提示框已改为读取主题 CSS 变量（`KLineChart.vue:_styles()`/`TimeShareChart.vue:_cssVar()`），并 `watch(theme.mode)` 重绘；`styles/theme.css` 是唯一颜色真相源（F-43 CLOSED，W12-A S-02）。

### 路由与守卫

- 路由：`/` → `/dashboard`；`/trading` → `/dashboard`（旧交易监控并入总览）；`/manual` → `/market`（手动下单并入品种详情页）；其余为 `/login`、`/setup`、`/dashboard`、`/market`、`/market/:symbol`、`/strategies`、`/backtest`、`/settlements`、`/accounts`、`/protective-orders`、`/users`、`/password`；末尾 catch-all `/:pathMatch(.*)*` → `NotFoundView`（S-12，F-42 CLOSED；`router.ts:27-28`）。
- 全局守卫：`router.beforeEach` 在 `!auth.ready` 时先 `await auth.bootstrap()`；`resolveGuardTarget` 的规则是：`ready=false` 放行；`needsSetup=true` 时除 `/setup` 外都去 `/setup`；未登录时除 `/login` 外都去 `/login`；已登录访问 `/login` 或 `/setup` 去 `/dashboard`。随后对 `/users` 额外检查 `auth.user.role === "admin"`，非管理员回 `/dashboard`（`router.ts:28-53`）。
- `bootstrap` 先 `GET /api/auth/status` 取 `needs_setup`；非首启再 `GET /api/auth/me`；`/status` 失败（后端未起/超时）时置 `user=null`、`needsSetup=false`、`ready=true`，守卫因此把业务页送到 `/login`（`stores/auth.ts:14-29`）。
- 已登录访问未知路径：命中 not-found 路由，外壳保留、内容区显示 404（“页面不存在” + 当前路径 + “返回总览”）；未登录访问未知路径：按未登录规则重定向 `/login`（`router.ts:28、41-53`；`NotFoundView.vue`）。

### 全局反馈与流

- 请求层：`api/client.ts` 统一 `apiFetch`——cookie 会话、默认 15s 超时、支持调用方 `AbortSignal`；长请求按 60s 或豁免；超时/取消抛中文错误，不回显 API 原文。仍没有全局 401 拦截器（F-38 DEFERRED）。页面各自用 alert/toast/error 展示（`api/client.ts:1-140`）。
- SSE：`/api/stream` 由路由依赖 `get_current_user` 统一鉴权（`processes/api_dashboard.py:83`；`router/auth.py:57-81`）；`subscribeStream` 用 `EventSource` 原生断线重连，`onError` 为可选；`account` store 与 `market` store 均未传 `onError`，没有断线/重连 UI；总览 15s、详情页 10s 轮询兜底（`api/stream.ts:10-25`；`stores/account.ts:119-130`；`stores/market.ts:78-97`）。`trading` store 的 `startStream` 在生产代码中无调用（仅单测覆盖），`signalFeed`/`fillFeed` 未接入页面（`stores/trading.ts:91-96`；`tests/store.spec.ts`）。
- 首屏：`main.ts` 直接 mount，`index.html` 只有空 `#app`，App 内没有全局 loading/骨架；`resolveGuardTarget` 在 `ready=false` 时放行，首屏可能先渲染空外壳再完成守卫跳转（`main.ts:1-7`；`index.html:9`；`App.vue:74-108`；`router.ts:34`）。
- 错误边界：`main.ts` 未设置 `app.config.errorHandler`，`App.vue` 未使用 `onErrorCaptured`；页面级错误由各页面自行呈现，没有全局错误页或统一异常提示（`main.ts:7`；`App.vue`）。

### 页面联动

- 顶栏切换账号后派发 `trade-account-changed`，总览、品种详情、保护单、结算等页面监听并刷新；退出登录时先停 `account`/`trading` 流、重置三个 store，再调 logout 并跳 `/login`（`App.vue:59-68`；`HomeView.vue:221-228`；`SymbolView.vue:200-208`）。
- 主题偏好跨刷新保存在 localStorage；账号激活状态保存在后端 `is_active`，两者刷新后都能恢复；侧栏折叠/紧凑模式没有对应状态可恢复（F-46 DEFERRED）。
- 登录、首启、会话失效的详细流程见 `docs/features/login.md`、`docs/features/setup.md`。

## 已知限制/例外

- **2026-11-07 设计确认（部分未实现）**：侧栏底部 “AutoTradeSystem · P1” 去掉“P1”（已实现）；账号展示原计划用列表行、不做单独卡片，但 `/accounts` 仍为卡片布局，列表行化未实现，记 UI 债（见 `accounts.md` 第 1 条）。

- **P2-03 已 DONE（`cb05621`）**：`api/client.ts` 统一 `apiFetch`，默认 15s 超时、长请求 60s/豁免、支持调用方 `AbortSignal`；超时/取消文案面向用户。首屏无骨架属于 F-39，另记 DEFERRED。
- **全局 401 无跳转（F-38，DEFERRED）**：业务接口返回 401 时没有统一拦截，页面显示错误但不跳登录；只有整页刷新触发 `bootstrap` 才回 `/login`（`login.md` 已知限制；`api/client.ts:27-33`；`stores/auth.ts:14-29`）。本期后置，不重复判 ❌。
- **SSE 跨用户频道越权（F-11，已 CLOSED）**：`/api/stream` 已改为按账号/用户作用域频道并双写；普通用户只收到本人/本人账号的成交、订单结果与信号（W12-A；B-012 真实双写捕获）。历史“全局频道未过滤”描述作废。
- **旧路由兼容现状**：`/trading` → `/dashboard`（旧交易监控并入总览），`/manual` → `/market`（手动下单并入品种详情页）；全站仍没有 `/orders`、`/trades` 独立列表页（`router.ts:9、16`；`docs/agents/ui.md`、`docs/agents/frontend.md` 重复劳动预警）。本轮不重复判 ❌。
- **404（F-42，已 CLOSED）**：路由末尾 `/:pathMatch(.*)*` 渲染 `NotFoundView`（“页面不存在” + 当前路径 + “返回总览”）；已登录未知路径不再空白，未登录仍回 `/login`（`router.ts:27-28`；`NotFoundView.vue`）。
- **侧栏高亮疑似失效（F-41，DEFERRED）**：`NAV` 第一项 `to="/"`，而 `/` 是 redirect 记录；`RouterLink` 的 active 判定基于 matched record，进入 `/dashboard` 后“总览”预计不高亮；`/market/:symbol` 与 `/market` 是独立记录，详情页“行情中心”预计也不高亮（`App.vue:27-28、84`；`router.ts:5、10-11`）。本期后置，未修。
- **全局紧凑模式/侧栏折叠不存在（F-46，DEFERRED）**：只有详情页 `OrderPanel` 的 `compact` 形态；侧栏固定 208px、无折叠入口，≤760 仅隐藏用户名；历史 `baseline-plan.md §5.0.2`（已删除，见 git）已将“紧凑模式”标为 DEFERRED，布局事实以 `docs/agents/ui.md`「全局布局规范（U-15）」为准。不得写成既有能力。
- **亮色主题图表色（F-43，已 CLOSED）**：K 线/分时坐标轴、网格、提示框、文字已改读主题 CSS 变量并随 `data-theme` 重绘（W12-A S-02 PASS）。
- **分时平盘颜色（F-44，已 CLOSED）**：分时线改用 `trendTone`，平盘为 `flat` 灰，与 `changeClass(0)` 一致（W12-A UI 返工）。
- **首屏无全局 loading/骨架**：`index.html` 只有空 `#app`，App 没有全局 spinner；`ready=false` 时守卫放行，首屏可能短暂显示空外壳再跳转（`index.html:9`；`App.vue:74-108`；`router.ts:34`）。待用户裁决。
- **无全局错误边界**：`main.ts` 未设置 `app.config.errorHandler`，`App.vue` 未使用 `onErrorCaptured`，没有全局错误页；组件渲染异常只能看 Console 或表现为局部空白，页面级接口错误由各页面自行呈现（`main.ts:7`；`App.vue`）。待用户裁决。
- **`trading` store 的 SSE 已接入（F-45，已 CLOSED）**：`HomeView.vue` 启动时调用 `trading.startStream()`，`signalFeed`/`fillFeed` 由真实作用域 SSE 填充（W12-A B-012 信号接线 PASS）。
- **`/settlements` 侧栏隐藏但路由可达（F-37，DEFERRED）**：普通用户侧栏没有“结算”入口，但直接输入 URL 可打开页面；导入操作最终由后端 403 拦截（`settlements.md` 已知限制；`App.vue:24-40`；`router.ts`）。本期后置，不重复判 ❌。
- **P2-01**：账号/持仓/订单/成交/结算/保护单/摘要默认本人账号；admin 显式 `owner_id` 才看他人且只读，查看他人不切 active、不写交易；顶栏 `activeId` 只认本人 active 账号（`account_scope.py`；`accounts.py`；`stores/tradeAccounts.ts`）。
- **登录后不回到原页面**：守卫不保存原路径/redirect 参数，登录成功固定去 `/dashboard`（`login.md` 已知限制；`router.ts:30-39`；`LoginView.vue`）。本轮不重复判 ❌。
- **无账号时无快捷入口**：账号切换器在无账号时只是静态文本“未激活交易账号”，不能从顶栏直接进入 `/accounts`，需从侧栏“交易账号”进入（`AccountSwitcher.vue:62`）。现状记录。
