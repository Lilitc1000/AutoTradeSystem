# 全局壳与导航功能基线
状态：2026-11-12 按当前代码/验收进度更新；顶栏账号切换器只显示账号名称（D-03 旧口径已更新）；F-38/F-41/F-37 保持 DEFERRED

## 功能描述

### 外壳结构

- 非登录/首启页由 `App.vue` 渲染统一外壳：左侧固定侧栏（品牌“ATS 交易工作台”、导航、底部“AutoTradeSystem · P1”）+ 右侧主区（sticky 顶栏 + 内容区）；内容区最大宽度 1440px、居中（`App.vue:77-108、113-224`；`styles/theme.css:25-29`）。
- `/login`、`/setup` 不套外壳：`isAuthPage` 按 `route.name` 判断，直接渲染 `router-view`（`App.vue:22、74-76`）。
- 顶栏标题由 `route.name` 映射 `TITLES`：`dashboard/trading` → 总览、`market` → 行情中心、`symbol` → 行情详情、`strategies` → 策略库、`protective-orders` → 保护单、`backtest` → 回测、`settlements` → 结算、`manual` → 行情中心、`accounts` → 交易账号、`users` → 用户管理、`password` → 修改密码；未命中回退“ATS 交易工作台”（`App.vue:42-57`）。
- 顶栏右侧固定五项：交易账号切换器、主题切换标签、当前用户名、改密按钮、退出按钮（`App.vue:92-103`）。
- 侧栏导航为静态数组：总览 `/`、行情中心 `/market`、策略库 `/strategies`、保护单 `/protective-orders`、回测 `/backtest`、交易账号 `/accounts`；管理员追加结算 `/settlements`、用户 `/users`（`App.vue:24-40`）。`/password` 只从顶栏进入，不在侧栏。
- 当前路由高亮使用 `router-link` 的 `active-class="active"`，激活样式为 `--accent-soft` 背景 + `--accent` 文字（`App.vue:84、158-177`）。`/` 是重定向路由，`/market/:symbol` 与 `/market` 是两条独立路由记录，二者是否保持高亮见走查第 2 条。
- 侧栏固定宽度 `--sidebar-w: 208px`，无折叠按钮、无窄屏断点；`App.vue` 内没有 `@media`（`App.vue:113-224`；`styles/theme.css:26`）。全局紧凑模式不存在，只有详情页 `OrderPanel` 的 `compact` 形态（隐藏卡片标题与右上 tag，内容仍全量；`OrderPanel.vue:30-31、41、163-166`；`SymbolView.vue:305`）。

### 账号切换器

- 数据来自 `GET /api/accounts` → `tradeAccounts` store；`activeId` 只认 `owner_id === /me.id` 的 active 账号，下拉 label 只显示账号 `name`（不暴露资金账号/user_id/前置）（`stores/tradeAccounts.ts:12-42`；`api/accounts.ts:54-61`）。
- 组件挂载时调用 `store.load()`；有账号（`options.length > 0`）才渲染 200px 的 `n-select`，`value=activeId`，无激活账号时 placeholder 为“未激活账号”；无账号时渲染静态文本“未激活交易账号”（`AccountSwitcher.vue:21-22、46、51-62`）。
- 切换流程：`onSwitch` 先置 `switching` 防重入，随后立即 `accountStore.reset()` + `tradingStore.reset()`（清空旧账号数据），调用 `POST /api/accounts/{id}/activate`；成功后 `store.load()` 并派发 `trade-account-changed` 事件 + success toast“已切换激活交易账号（交易网关将自动重连）”；失败时 `message.error(e.message)`，再次 `store.load()` 并派发事件；`finally` 解除 loading（`AccountSwitcher.vue:24-44`）。
- 切换后页面数据如何恢复由各页面监听 `trade-account-changed` 实现，详见 `dashboard.md` 第 13 条、`accounts.md` 第 14 条、`market-symbol.md` 第 16 条等；本节只核对切换器控件本身的状态。
- 账号激活状态由后端 `is_active` 保存，刷新页面后重新拉取列表得到同一激活账号；切换器本身不额外持久化选择（`stores/tradeAccounts.ts:18-29`）。

### 主题与色板

- 主题 store 初始值读 `localStorage` 的 `ats-theme`，只有 `"light"` 为亮色，其余（含无值）默认暗色；`watch` 把模式写回 localStorage，并设置 `document.documentElement.dataset.theme`；顶栏 `n-tag` 显示当前模式（“暗色”/“亮色”），点击 toggle；暗色时 `n-config-provider` 使用 naive-ui `darkTheme`（`stores/theme.ts:7-30`；`App.vue:72、96-98`）。
- CSS 色板定义 `--up: #f0304a`（红）、`--down: #0bab77`（绿）、`--flat: #8a8f99`，并提供 `text-up/text-down/text-flat` 工具类（`styles/theme.css:13-18、128-143`）。`changeClass` 对 null/0 返回 `text-flat`，正数 `text-up`，负数 `text-down`（`lib/order.ts:156-160`）。
- 图表硬编码与 CSS 相同的涨跌色：K 线阳线红/阴线绿（`KLineChart.vue:63-64、158-177`），分时价格线按昨收判红/绿（`TimeShareChart.vue:40-41、60-61、144-148`）。
- 盘口卖价用绿色、买价用红色（`OrderBook.vue:40、54`）；下单按钮买多红、卖空绿（`OrderPanel.vue:259-269、381-384`）；持仓方向 Tag 多=error 红、空=success 绿（`HomeView.vue:142-143`）。来源/状态类 Tag 的 success/warning 不代表涨跌（`SourceBadge.vue:35-38`）。
- 图表坐标轴、网格、提示框使用硬编码暗色色值（`KLineChart.vue:140-152、186-187`；`TimeShareChart.vue:98-126、197-199`），不随亮色主题变量变化；切换亮色后图表背景随主题变白，但刻度/网格/图例仍为暗色常量，见已知限制。

### 路由与守卫

- 路由：`/` → `/dashboard`；`/trading` → `/dashboard`（旧交易监控并入总览）；`/manual` → `/market`（手动下单并入品种详情页）；其余为 `/login`、`/setup`、`/dashboard`、`/market`、`/market/:symbol`、`/strategies`、`/backtest`、`/settlements`、`/accounts`、`/protective-orders`、`/users`、`/password`；没有 catch-all/404 路由（`router.ts:4-21`）。
- 全局守卫：`router.beforeEach` 在 `!auth.ready` 时先 `await auth.bootstrap()`；`resolveGuardTarget` 的规则是：`ready=false` 放行；`needsSetup=true` 时除 `/setup` 外都去 `/setup`；未登录时除 `/login` 外都去 `/login`；已登录访问 `/login` 或 `/setup` 去 `/dashboard`。随后对 `/users` 额外检查 `auth.user.role === "admin"`，非管理员回 `/dashboard`（`router.ts:28-53`）。
- `bootstrap` 先 `GET /api/auth/status` 取 `needs_setup`；非首启再 `GET /api/auth/me`；`/status` 失败（后端未起/超时）时置 `user=null`、`needsSetup=false`、`ready=true`，守卫因此把业务页送到 `/login`（`stores/auth.ts:14-29`）。
- 已登录访问未知路径：无匹配路由，守卫放行，外壳保留、内容区空白，标题回退“ATS 交易工作台”；未登录访问未知路径：按未登录规则重定向 `/login`（`router.ts:4-21、30-39、41-53`；`App.vue:57`）。

### 全局反馈与流

- 请求层：`api/client.ts` 的 `get` 与 `api/auth.ts`、`api/accounts.ts` 的 `req` 都是裸 `fetch`，非 2xx 抛错；未设置 `AbortSignal`/超时；没有全局 401 拦截器（`api/client.ts:27-33`；`api/auth.ts:10-22`；`api/accounts.ts:31-52`）。页面各自用 alert/toast/error 展示。
- SSE：`/api/stream` 由路由依赖 `get_current_user` 统一鉴权（`processes/api_dashboard.py:83`；`router/auth.py:57-81`）；`subscribeStream` 用 `EventSource` 原生断线重连，`onError` 为可选；`account` store 与 `market` store 均未传 `onError`，没有断线/重连 UI；总览 15s、详情页 10s 轮询兜底（`api/stream.ts:10-25`；`stores/account.ts:119-130`；`stores/market.ts:78-97`）。`trading` store 的 `startStream` 在生产代码中无调用（仅单测覆盖），`signalFeed`/`fillFeed` 未接入页面（`stores/trading.ts:91-96`；`tests/store.spec.ts`）。
- 首屏：`main.ts` 直接 mount，`index.html` 只有空 `#app`，App 内没有全局 loading/骨架；`resolveGuardTarget` 在 `ready=false` 时放行，首屏可能先渲染空外壳再完成守卫跳转（`main.ts:1-7`；`index.html:9`；`App.vue:74-108`；`router.ts:34`）。
- 错误边界：`main.ts` 未设置 `app.config.errorHandler`，`App.vue` 未使用 `onErrorCaptured`；页面级错误由各页面自行呈现，没有全局错误页或统一异常提示（`main.ts:7`；`App.vue`）。

### 页面联动

- 顶栏切换账号后派发 `trade-account-changed`，总览、品种详情、保护单、结算等页面监听并刷新；退出登录时先停 `account`/`trading` 流、重置三个 store，再调 logout 并跳 `/login`（`App.vue:59-68`；`HomeView.vue:221-228`；`SymbolView.vue:200-208`）。
- 主题偏好跨刷新保存在 localStorage；账号激活状态保存在后端 `is_active`，两者刷新后都能恢复；侧栏折叠/紧凑模式没有对应状态可恢复。
- 登录、首启、会话失效的详细流程见 `docs/features/login.md`、`docs/features/setup.md`。

## 操作走查清单

| # | 操作 | 预期 | 用户判定 |
|---|---|---|---|
| 1 | 登录后进入 `/dashboard`，观察侧栏、顶栏、内容区；再依次打开 `/market/rb`、`/password`。 | 非登录/首启页统一显示左侧 208px 侧栏、sticky 顶栏、最大 1440px 内容区；页标题分别为“总览”“行情详情”“修改密码”；`/login`、`/setup` 不显示外壳（`App.vue:22、42-57、74-108、113-224`；`styles/theme.css:25-29`）。 | ✅（D-01，待确认） |
| 2 | 依次点击侧栏“总览/行情中心/策略库/保护单/回测/交易账号”；再直接打开 `/market/rb` 观察“行情中心”是否高亮。 | 六项导航都可见，点击后 URL 与内容区切换；激活项使用 `.nav-item.active` 的 accent 背景/文字。当前实现中 `/` 是 redirect 路由、`/market/:symbol` 与 `/market` 是独立路由记录，RouterLink 按 matched record 判断 active，进入 `/dashboard` 后“总览”是否高亮、进入详情页后“行情中心”是否高亮需以实际观察为准（`App.vue:24-40、84、158-177`；`router.ts:5、10-11`）。 | ⏸ DEFERRED（F-41：侧栏高亮体验问题本期后置，未修；不重复判 ❌） |
| 3 | 普通用户登录查看侧栏，并直接输入 `/users`；管理员登录查看侧栏；普通用户再直接输入 `/settlements`。 | 普通用户侧栏只有 6 项、没有“结算/用户”；管理员额外看到“结算/用户”。普通用户访问 `/users` 被守卫重定向 `/dashboard`；`/settlements` 路由本身没有角色守卫，普通用户可打开页面（侧栏入口隐藏，导入操作由后端 403 拦截，详见 `settlements.md` 第 18 条与已知限制；`App.vue:24-40`；`router.ts:50-51`）。 | ⏸ DEFERRED（F-37：普通用户 `/settlements` 路由可达属体验问题，本期后置，未修） |
| 4 | 查看顶栏右侧区域；点击“改密”；点击“退出”。 | 从左到右为账号切换器、主题标签（暗色/亮色）、用户名、“改密”、“退出”；账号切换器与用户名只显示名称，不显示用户 ID、资金账号或前置；“改密”进入 `/password`；“退出”停止账户/交易流、重置交易域 store、回到 `/login`（退出细节见 `login.md` 第 11 条；`App.vue:59-68、92-103`、`stores/tradeAccounts.ts:35-42`）。 | ✅（D-03 旧口径已更新：顶栏仅显示名称，不暴露 ID/资金账号/前置） |
| 5 | 点击顶栏主题标签，观察页面变化；刷新页面后再次观察。 | 标签在“暗色”与“亮色”间切换；页面 CSS 变量与 Naive UI 主题立即变化；localStorage 写入 `ats-theme`，刷新后保持上次选择；无保存值时默认暗色。图表背景随主题变化，但刻度/网格/图例仍为暗色常量（见已知限制；`stores/theme.ts:7-30`；`App.vue:72、96-98`；`styles/theme.css:35-66`）。 | ✅ PASS（主题切换+localStorage 持久化；F-43 图表暗色单列） |
| 6 | 用没有任何交易账号的用户登录（或删除该用户全部交易账号），观察顶栏。 | 顶栏显示静态文本“未激活交易账号”，不是下拉；点击无反应；没有“去添加账号”快捷入口；侧栏“交易账号”仍可进入（`AccountSwitcher.vue:51-62`；`stores/tradeAccounts.ts:14-16`）。 | ⬜ 待场景确认（无账号顶栏静态文本未实测） |
| 7 | 分别准备单账号和多账号（同 owner 多账号或 admin 多 owner），观察顶栏下拉。 | 只要本人账号列表非空就显示 200px 下拉；单账号也仍是下拉而不是静态文本；多账号列出全部账号 `name`（不显示资金账号/user_id）；本人 `is_active` 账号为选中值；有账号但全部未激活时显示 placeholder“未激活账号”；admin 只能看到自己账号的切换项（`AccountSwitcher.vue:21-22、51-61`；`stores/tradeAccounts.ts:26-43`）。 | ✅（D-03 旧口径已更新：下拉只显示名称，不暴露资金账号/ID/前置） |
| 8 | 将所有交易账号设为未激活，观察顶栏及总览/详情页。 | 下拉仍显示但值为空，placeholder 为“未激活账号”；`activeId=null`；交易页面进入未激活空态或禁用下单（各页面详细文案见 `dashboard.md` 第 3 条等；本节只核对顶栏文案；`stores/tradeAccounts.ts:12`；`AccountSwitcher.vue:53-58`）。 | ⬜ 待场景确认（全部未激活 placeholder 未实测） |
| 9 | 多账号下在顶栏选择另一个账号，观察切换瞬间、toast 和新账号选中状态。 | 下拉显示 loading；旧账号数据立即清空（页面进入 loading/empty）；`POST /api/accounts/{id}/activate` 成功后重新加载账号列表，派发 `trade-account-changed`，出现 success toast“已切换激活交易账号（交易网关将自动重连）”；新账号成为选中值；切换过程中再次选择会被 `switching` 直接忽略（`AccountSwitcher.vue:24-44`；`api/accounts.ts:60`）。 | ⬜ 待场景确认（切换 toast/选中态未实测） |
| 10 | 模拟切换失败：让 activate 返回 4xx/5xx，或断网后选择另一账号。 | 出现 error toast，文本为后端错误或网络错误；随后重新 `GET /api/accounts` 并派发事件。后端可响应时列表恢复、activeId 仍为原账号、页面按旧账号刷新；若断网导致账号列表也加载失败，切换器变为“未激活交易账号”静态文本，页面进入错误/空态（`AccountSwitcher.vue:36-43`；`stores/tradeAccounts.ts:23-29`）。 | ⬜ 待场景确认（切换失败恢复未实测） |
| 11 | 在任意页面寻找侧栏折叠/紧凑模式开关；进入 `/market/:symbol` 观察下单面板；刷新页面。 | 全局没有折叠按钮或紧凑模式开关；侧栏固定 208px，窄窗口不折叠；详情页 `OrderPanel` 以 `compact` 形态渲染（隐藏卡片标题与右上 tag，内容仍全量）；只有主题偏好会持久化，侧栏/紧凑状态没有可恢复项，刷新后外观不变（`App.vue:113-224`；`styles/theme.css:26`；`OrderPanel.vue:30-31、163-166`；`SymbolView.vue:305`）。 | ⏸（D-01；期望：布局占满/对齐，ui 布局规范后确认；待确认） |
| 12 | 观察行情列表、详情页、盘口、下单按钮、持仓方向、分时图；分别看上涨/下跌/平盘，再切换亮色主题。 | 涨/正数红、跌/负数绿、平盘/0 灰；K 线阳线红、阴线绿；盘口卖价绿/买价红；买多按钮红、卖空绿；持仓方向 Tag 多红空绿；分时线按 `last >= prevClose` 判红/绿，因此平盘线也显示红色，而文本平盘为灰色，二者可能不一致（`TimeShareChart.vue:60-61`；`lib/order.ts:157-160`）。主题切换不改变图表硬编码色值（`styles/theme.css:13-18、128-143`；`KLineChart.vue:63-64、158-177`；`OrderBook.vue:40、54`；`OrderPanel.vue:259-269、381-384`；`HomeView.vue:142-143`）。 | ❌ FAIL（F-44：分时平盘也显示红线，与文本灰不一致） |
| 13 | 已登录后依次访问 `/`、`/trading`、`/manual`。 | `/` 重定向到 `/dashboard`；`/trading` 重定向到 `/dashboard`；`/manual` 重定向到 `/market`；页面标题按目标路由显示（总览/行情中心）；redirect 不保留额外 query（`router.ts:5、9、16`；`App.vue:42-57`）。 | ✅（D-04，待确认） |
| 14 | 已登录后访问 `/not-exist`；退出登录后再访问 `/not-exist`；观察页面和 Console。 | 已登录：外壳仍在，内容区空白，标题回退“ATS 交易工作台”，没有 404 页面或提示；开发模式 Console 可能出现 “No match found” 警告。未登录：重定向 `/login`（`router.ts:4-21、30-39、41-53`；`App.vue:57`）。 | ❌（D-04；期望：显示“页面不存在”+ 返回入口；待确认） |
| 15 | 退出登录后访问 `/dashboard`；已登录访问 `/login` 和 `/setup`；停后端后刷新业务页；当前环境访问 `/setup`。 | 未登录业务页 → `/login`；已登录 `/login`、`/setup` → `/dashboard`；`/status` 失败时 `ready=true`、用户为空，业务页落 `/login`；`needs_setup=true` 时除 `/setup` 外都被送到 `/setup`（当前环境 `needs_setup=false`，该分支条件不可得，按 `setup.md` 处理）（`router.ts:30-53`；`stores/auth.ts:14-29`；`login.md`、`setup.md`）。 | ✅ PASS（守卫矩阵代码 + 实测；needs_setup 分支按 setup.md EXEMPT） |
| 16 | 刷新 `/dashboard` 观察首屏；用 DevTools 将交易接口设为长时间挂起或停后端，再点击页面刷新按钮。 | 首屏在 `/status`、`/me` 完成前可能先显示空外壳（侧栏可见、用户名空白、内容区空白），没有全局 spinner/骨架；请求挂起时按钮持续 loading，无客户端超时或取消入口（P2-03，见已知限制；`main.ts:1-7`；`index.html:9`；`App.vue:74-108`；`router.ts:34`；`api/client.ts:27-33`）。 | ❌（D-06；期望：长操作可取消/超时，轮询静默无 loading；待确认） |
| 17 | 登录后使会话失效（删除/篡改 cookie、等待过期或让管理员改密），继续在业务页点击刷新或操作；再整页刷新。 | 业务接口 401 时当前页显示各页面自己的错误 alert/toast，不自动跳 `/login`；只有整页刷新触发 `bootstrap`（`/me` 401）才回 `/login`；没有全局错误页或统一错误提示（`api/client.ts:27-33`；`api/auth.ts:10-22`；`stores/auth.ts:14-29`；`main.ts:7`；后端统一鉴权见 `processes/api_dashboard.py:77-86`、`router/auth.py:57-81`；`login.md` 已知限制）。 | ⏸ DEFERRED（F-38：全局 401 跳转本期后置，未修；不重复判 ❌） |
| 18 | 打开 `/dashboard` 或 `/market/rb`，在 DevTools 断网/停后端，观察是否出现断线提示；恢复网络后观察数据。 | 没有“连接断开/重连中”提示；`EventSource` 按浏览器原生行为自动重连，服务端每 15s 发送保活注释（`api/stream.ts:10-25`；`stream.py:33-34、61-68`）；总览 15s、详情页 10s 轮询兜底，恢复后数据继续刷新；SSE 只在总览/详情页挂载期间订阅，离开页面即停止；`trading` store 的 `startStream` 生产代码未调用（`stores/account.ts:119-130`；`stores/market.ts:78-97`；`stores/trading.ts:91-96`；`HomeView.vue:221-228`；`SymbolView.vue:200-208`）。 | ✅（D-06，待确认） |

## 已知限制/例外

- **2026-11-07 设计确认**：侧栏底部 “AutoTradeSystem · P1” 去掉“P1”；账号展示用列表行，不做单独卡片。实现后按场景复验。

- **P2-03 请求挂起无客户端超时**：所有请求使用裸 `fetch`，没有 `AbortSignal`/超时/取消入口；页面可能长时间 loading（`backlog.md:33`；`api/client.ts:27-33`；`api/auth.ts:10-22`）。本轮不重复判 ❌。
- **全局 401 无跳转（F-38，DEFERRED）**：业务接口返回 401 时没有统一拦截，页面显示错误但不跳登录；只有整页刷新触发 `bootstrap` 才回 `/login`（`login.md` 已知限制；`api/client.ts:27-33`；`stores/auth.ts:14-29`）。本期后置，不重复判 ❌。
- **SSE 跨用户频道疑似越权（疑似 P1）**：`/api/stream` 只做频道前缀白名单，`trade.fill`、`trade.order.status`、`signal.outcome` 为全局频道，未按 owner/account 过滤；普通用户可能收到其他账号/用户的成交、订单结果与信号；前端 `trading` store 直接写入 feed，不按账号过滤（`stream.py:24-45、48-83`；`stores/trading.ts:81-89`）。该问题已登记在 `system-account-ops.md` 第 17 条及已知限制，本轮不重复判 ❌；需两账号复核，若确认 P1 应立即升级。
- **旧路由兼容现状**：`/trading` → `/dashboard`（旧交易监控并入总览），`/manual` → `/market`（手动下单并入品种详情页）；全站仍没有 `/orders`、`/trades` 独立列表页（`router.ts:9、16`；`docs/agents/ui.md`、`docs/agents/frontend.md` 重复劳动预警）。本轮不重复判 ❌。
- **未知路径无 404/兜底**：路由表没有 catch-all；已登录访问未知路径时渲染空内容区、标题回退默认值，没有 404 页面或提示；未登录时回 `/login`（`router.ts:4-21、30-39`）。待用户裁决。
- **侧栏高亮疑似失效（F-41，DEFERRED）**：`NAV` 第一项 `to="/"`，而 `/` 是 redirect 记录；`RouterLink` 的 active 判定基于 matched record，进入 `/dashboard` 后“总览”预计不高亮；`/market/:symbol` 与 `/market` 是独立记录，详情页“行情中心”预计也不高亮（`App.vue:27-28、84`；`router.ts:5、10-11`）。本期后置，未修。
- **全局紧凑模式/侧栏折叠不存在**：只有详情页 `OrderPanel` 的 `compact` 形态；侧栏固定 208px、无折叠入口、无 `@media` 断点；主题偏好持久化到 `ats-theme`，紧凑/折叠没有对应持久化项（`App.vue:113-224`；`styles/theme.css:26`；`OrderPanel.vue:30-31`；`SymbolView.vue:305`）。`baseline-plan.md §5.0.2` 将“紧凑模式”列为规范维度，但当前代码没有全局实现，记录现状、不作为缺陷判定。
- **亮色主题下图表刻度/网格/图例仍为暗色**：K 线/分时的背景随 `data-theme` 变为白色，但坐标轴、网格、提示框、文字仍使用硬编码暗色值（`KLineChart.vue:140-152、186-187`；`TimeShareChart.vue:98-126、197-199`）。待用户裁决。
- **分时平盘颜色与文本不一致**：分时线用 `last >= prevClose` 判为红，平盘也显示红线；全局 `changeClass(0)` 返回灰色 `text-flat`（`TimeShareChart.vue:60-61`；`lib/order.ts:157-160`）。待用户裁决。
- **首屏无全局 loading/骨架**：`index.html` 只有空 `#app`，App 没有全局 spinner；`ready=false` 时守卫放行，首屏可能短暂显示空外壳再跳转（`index.html:9`；`App.vue:74-108`；`router.ts:34`）。待用户裁决。
- **无全局错误边界**：`main.ts` 未设置 `app.config.errorHandler`，`App.vue` 未使用 `onErrorCaptured`，没有全局错误页；组件渲染异常只能看 Console 或表现为局部空白，页面级接口错误由各页面自行呈现（`main.ts:7`；`App.vue`）。待用户裁决。
- **`trading` store 的 SSE 未接入**：`trading.startStream` 只被单测调用，生产页面未调用；`signalFeed`/`fillFeed` 不会由真实 SSE 填充（`stores/trading.ts:91-96`；`tests/store.spec.ts`）。属于现状记录，可能是遗留代码或未完成接入。
- **`/settlements` 侧栏隐藏但路由可达（F-37，DEFERRED）**：普通用户侧栏没有“结算”入口，但直接输入 URL 可打开页面；导入操作最终由后端 403 拦截（`settlements.md` 已知限制；`App.vue:24-40`；`router.ts`）。本期后置，不重复判 ❌。
- **P2-01 admin 多 owner `activeId`**：账号列表可能有多个 owner 各自的 `is_active`，顶栏 `activeId` 取列表第一个，可能不是当前 owner 的账号（`backlog.md:31`；`stores/tradeAccounts.ts:12`）。本轮不重复判 ❌。
- **登录后不回到原页面**：守卫不保存原路径/redirect 参数，登录成功固定去 `/dashboard`（`login.md` 已知限制；`router.ts:30-39`；`LoginView.vue`）。本轮不重复判 ❌。
- **无账号时无快捷入口**：账号切换器在无账号时只是静态文本“未激活交易账号”，不能从顶栏直接进入 `/accounts`，需从侧栏“交易账号”进入（`AccountSwitcher.vue:62`）。现状记录。
