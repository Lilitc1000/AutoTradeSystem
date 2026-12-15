# 页面动作清单（需求矩阵 v2 输入）

> 审计类型：前端只读审计。基线 commit `a7163a4`。审计对象：`frontend/src/App.vue`、`router.ts`、14 个 `views/*.vue`，以及这些页面实际使用的 15 个 `components/*.vue`。
> 本文只回答「用户能做什么、触发什么、看到什么、边界是什么、代码在哪」，不评判需求是否合理，不改代码。
> 与既有 `docs/features/README.md` / `requirements/current.md` 冲突时，以本文引用的当前代码为准（AGENTS.md #8）。

## 0. 覆盖统计与读法

- 覆盖页面/外壳：**15 个**（App 外壳 + 14 个 view）。
- 覆盖组件：**15 个**（全部被上述页面使用，见 §16 组件动作索引）。
- 动作条目：**313 条**（含页面内按钮、链接、输入、下拉、Tab、表格行、图表点击/拖拽、弹窗、确认框、快捷键；不含纯展示徽标/指标卡）。此数为 R-26 之前的历史基线；R-26 后的页面结构见 §19。
- 路由清单：`/login`、`/setup`、`/dashboard`（**R-26 交易工作台**）、`/market`、`/market/:symbol`、`/strategies`、`/strategies/new`、`/strategies/:strategyId`、`/backtest`、`/backtest/:runId`、`/settlements`、`/accounts`、`/settings/costs`、`/rolls`、`/users`、`/password`、`/`（重定向）、`/manual`（重定向）、catch-all 404。
  - **R-26（2026-12-01）已删除**：`/protective-orders`（保护单独立页）与 `/trading`（旧重定向）已从路由移除，直接访问落入 catch-all 404、不重定向；侧栏「保护单」入口同步删除。旧 `HomeView.vue`、`ProtectiveOrdersView.vue`、`OpenOrdersCard.vue` 已删除，工作台/保护单能力分别迁入 `features/trading-desk`、`features/protection`（见 §19、§16 迁移清单）。
- ID 规则：`<页面简称>-ACT-<两位序号>`。同一组件在多个页面复用时，动作只在首个宿主页编号，其他页面写 `引用`，避免重复计数。
- 「无法静态确认」统一收录在 §17；静态可确认的缺口/不一致收录在 §18。

动作等级约定（阅读辅助，不改变需求矩阵判定）：

- **写操作**：会改变后端状态（下单、撤单、启停、导入、删除等）。
- **读操作**：刷新/重试/切范围/选行。
- **纯前端**：只改本地展示状态（Tab、折叠、主题、输入草稿）。
- **展示态**：无交互，仅用于说明分支。

---

## 1. App 外壳（App Shell）

- 路由：所有非 `/login`、`/setup` 页面共用；`App.vue` 根据 `route.name` 决定是否套外壳。
- 页面状态：
  - 鉴权页（login/setup）只渲染 `router-view`，不显示侧栏/顶栏。
  - 业务页：左侧固定导航 + 顶栏（账号切换、owner 只读标记、主题、用户名、改密、退出）+ 主内容区。
  - 管理端差异：`NAV` 仅 admin 显示「结算」「用户」；`/users` 路由守卫对非 admin 重定向 `/dashboard`。
  - owner 只读：admin 在账号页选择他人后，顶栏出现「只读查看 X · 返回我的账号」。
  - 主题：默认暗色，`localStorage["ats-theme"]` 持久化。
- 只读展示：品牌、当前页标题（`TITLES`）、用户名、侧栏版本脚注。
- 代码位置：`frontend/src/App.vue:24-73`（导航/标题/登出）、`76-126`（模板）、`frontend/src/router.ts:4-60`（路由与守卫）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| SHELL-ACT-01 | 侧栏「总览」 | `router-link to="/"` → 重定向 `/dashboard` | 进入总览页，导航高亮 | 未登录由守卫送登录页 | `App.vue:29`、`router.ts:5` |
| SHELL-ACT-02 | 侧栏「行情中心」 | `/market` | 进入行情列表 | 同上 | `App.vue:30` |
| SHELL-ACT-03 | 侧栏「策略库」 | `/strategies` | 进入策略列表 | 同上 | `App.vue:31` |
| SHELL-ACT-04 | 侧栏「保护单」 | `/protective-orders` | 进入保护单页 | **R-26 已删除侧栏入口与路由（直接 404）**；保护单管理改到工作台「保护单」Tab（见 §19） | `App.vue:32`（历史） |
| SHELL-ACT-05 | 侧栏「回测」 | `/backtest` | 进入回测工作台 | 同上 | `App.vue:33` |
| SHELL-ACT-06 | 侧栏「交易账号」 | `/accounts` | 进入账号管理 | 同上 | `App.vue:34` |
| SHELL-ACT-07 | 侧栏「结算」（仅 admin） | `/settlements` | 进入结算页 | 普通用户不渲染入口；直接访问不由前端路由拦截 | `App.vue:35-40`、`router.ts:20` |
| SHELL-ACT-08 | 侧栏「用户」（仅 admin） | `/users` | 进入用户管理 | 非 admin 守卫重定向 `/dashboard` | `App.vue:35-40`、`router.ts:59` |
| SHELL-ACT-09 | 顶栏账号切换器 | `AccountSwitcher.onSwitch(id)` → `POST /api/accounts/{id}/activate` | 成功 toast「已切换激活交易账号（交易网关将自动重连）」；各页监听 `trade-account-changed` 刷新 | 切换前清空 account/trading store；失败 toast 中文并恢复原账号数据；`/me.id` 缺失时不出下拉 | `components/AccountSwitcher.vue:35-56`、`App.vue:100` |
| SHELL-ACT-10 | 账号归属未知「重试」 | `auth.retryMe()` → `GET /api/auth/me` + `tradeAccounts.load()` | 成功后恢复账号下拉/交易上下文 | `/me` 仍失败保持未知态；按钮 loading | `AccountSwitcher.vue:29-33,74-84` |
| SHELL-ACT-11 | 「只读查看 X · 返回我的账号」 | `ownerScope.select(null)` | 退出他人 owner 作用域，各页恢复本人数据 | 仅 `viewingOther` 时显示 | `App.vue:101-110`、`stores/ownerScope.ts:90-103` |
| SHELL-ACT-12 | 主题徽标「暗色/亮色」 | `theme.toggle()` | 全站亮暗切换并持久化 | 图表/坐标轴随主题重绘 | `App.vue:111-113`、`stores/theme.ts:17-28` |
| SHELL-ACT-13 | 顶栏「改密」 | `router.push("/password")` | 进入修改密码页 | 无 | `App.vue:115` |
| SHELL-ACT-14 | 顶栏「退出」 | `logout()`：停 SSE、清 account/trading/tradeAccounts/ownerScope → `auth.logout()` → `/login` | 回到登录页，旧账号数据不残留 | 登出接口失败也本地清态 | `App.vue:63-73,116`、`stores/auth.ts:128-150` |

---

## 2. 登录页（Login）

- 路由：`/login`（name `login`）。
- 页面状态：空闲 / 提交中（按钮 loading、输入可编辑但按钮禁用）/ 失败（`ErrorNotice`，5 秒自动消失，可手动关闭）/ 成功（跳 `/dashboard`）。
- 空态：无（表单页）。
- 无权限：已登录访问 `/login` 由守卫重定向 `/dashboard`；首启未初始化由守卫送 `/setup`。
- 代码位置：`frontend/src/views/LoginView.vue:12-28`（状态/提交）、`31-77`（模板）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| LOGIN-ACT-01 | 用户名输入 | `v-model=form.username`；`autocomplete=username` | 输入即时回显 | Enter 可提交；浏览器可自动填充 | `LoginView.vue:46-53` |
| LOGIN-ACT-02 | 密码输入 / 点击眼睛 | `v-model=form.password`；`show-password-on="click"` | 明文/密文切换 | Enter 可提交 | `LoginView.vue:54-63` |
| LOGIN-ACT-03 | 用户名框 Enter | `@keyup.enter="submit"` | 触发登录 | 空用户名/密码时 `submit` 不因按钮 disabled 而阻断，但输入为空请求会失败并展示错误 | `LoginView.vue:51,16-28` |
| LOGIN-ACT-04 | 密码框 Enter | 同上 | 触发登录 | 同上 | `LoginView.vue:61` |
| LOGIN-ACT-05 | 「登录」按钮 | `submit()` → `auth.login()` → `POST /api/auth/login`，随后 `GET /api/auth/me` | 成功跳总览；按钮 loading，防重复提交 | 失败展示 `ErrorNotice`（5s）；`/me` 失败不影响登录态但账号归属未知 | `LoginView.vue:16-28,65-72`、`stores/auth.ts:100-115` |
| LOGIN-ACT-06 | 错误提示关闭/自动消失 | `@close="errorMsg=null"`；`auto-dismiss-ms=5000` | 错误条消失 | 提交中 `busy` 时不可关闭 | `LoginView.vue:38-44`、`components/ErrorNotice.vue:51-70` |

---

## 3. 首启初始化（Setup）

- 路由：`/setup`（name `setup`）。
- 页面状态：空闲 / 表单校验失败（顶部错误条）/ 提交中 / 成功（跳 `/dashboard`，随后守卫按已登录处理）。
- 无权限：系统已有用户时后端 `bootstrap` 返回 409，错误条展示；守卫在 `needsSetup=false` 时不允许停留 `/setup`。
- 代码位置：`frontend/src/views/SetupView.vue:12-41`、`44-101`。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| SETUP-ACT-01 | 管理员用户名输入 | `v-model=form.username` | 输入回显 | `autocomplete=off` | `SetupView.vue:63-67` |
| SETUP-ACT-02 | 密码输入 | `v-model=form.password`，可点眼睛 | 明文/密文切换 | 至少 8 位提示 | `SetupView.vue:69-76` |
| SETUP-ACT-03 | 确认密码输入 | `v-model=form.passwordConfirm` | 输入回显 | Enter 触发提交 | `SetupView.vue:78-87` |
| SETUP-ACT-04 | 确认密码框 Enter | `submit()` | 触发创建 | `validate()` 复核用户名/长度/一致性（防 disabled 被 Enter 绕过，F-107） | `SetupView.vue:17-41,85` |
| SETUP-ACT-05 | 「创建并登录」 | `submit()` → `auth.setup()` → `POST /api/auth/bootstrap` + `/me` | 成功跳总览；失败错误条 | 按钮在提交中/校验不通过时 disabled | `SetupView.vue:24-40,89-97`、`stores/auth.ts:117-128` |
| SETUP-ACT-06 | 错误提示关闭/自动消失 | `@close` + 5s | 错误条消失 | 提交中不可关闭 | `SetupView.vue:53-59` |

---

## 4. 修改密码（Password）

- 路由：`/password`（name `password`，外壳内）。
- 页面状态：空闲 / 校验提示（新密码不足 8 位、两次不一致）/ 提交中 / 成功（绿色成功条，表单清空）/ 失败（错误条 5s）。
- 无权限：未登录由守卫送 `/login`。
- 代码位置：`frontend/src/views/PasswordView.vue:15-39`、`42-92`。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| PWD-ACT-01 | 当前密码输入 | `v-model=form.oldPassword` | 输入回显 | `autocomplete=current-password` | `PasswordView.vue:57-64` |
| PWD-ACT-02 | 新密码输入 | `v-model=form.newPassword` | 输入回显；不足 8 位显示提示 | 与旧密码相同则提交按钮 disabled | `PasswordView.vue:66-74,15-21` |
| PWD-ACT-03 | 确认新密码输入 | `v-model=form.confirm` | 输入回显；不一致显示提示 | Enter 可提交 | `PasswordView.vue:75-84` |
| PWD-ACT-04 | 确认框 Enter | `submit()` | 触发改密 | `valid` 不满足时按钮 disabled，但 `submit` 本身无二次复核（与 F-107 同类风险需关注） | `PasswordView.vue:23-39,82` |
| PWD-ACT-05 | 「确认修改」 | `authApi.changePassword()` → `POST /api/auth/change-password` | 成功显示「密码已更新（下次登录使用新密码）」并清空表单 | 失败错误条 5s；不改会话 | `PasswordView.vue:23-39,86`、`api/auth.ts:43-47` |
| PWD-ACT-06 | 错误提示关闭/自动消失 | `@close` + 5s | 错误条消失 | 提交中不可关闭 | `PasswordView.vue:48-54` |

---

## 5. 总览（Dashboard / Home）

> **⚠ 已被 R-26 取代（2026-12-01）**：`/dashboard` 已就地升级为**交易工作台**（`features/trading-desk/TradingDeskView.vue`），`HomeView.vue` 已删除；本节 DASH-ACT-* 的动作编号与代码位置**仅作历史证据**。现行动作见 **§19 R-26 交易工作台**。

- 路由：`/dashboard`（name `dashboard`）；`/trading` 重定向到此。（历史：R-26 前）
- 页面状态：
  - 账号上下文：账号列表加载中 / 账号加载失败（可重试）/ 无激活账号（引导去账号页）/ 查看他人 owner（只读横幅）/ 当前账号信息（含最近连接测试失败提示）。
  - 交易数据：首屏 `n-spin` / `ready` / `empty`（无账号、无持仓）/ `error`（保留上次数据并标注「可能是上次成功数据」）。
  - SSE：连接错误条；401 引导重新登录；可重试错误保留 15s 轮询兜底。
  - 当前挂单：独立 loading/empty/error/read-only；首屏加载不闪「暂无挂单」。
  - 成交动态：只显示最近 8 条；加载中、失败可重试、无账号、暂无成交四态。
- 无权限：查看他人 owner 时只读；撤单/改单被前端拦截并 toast「正在只读查看他人账号」。
- 行情不可用：本页不展示行情报价，持仓浮盈来自后端权威字段，不用前端行情自算。
- 代码位置：`frontend/src/views/HomeView.vue:52-456`（逻辑）、`459-788`（模板）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| DASH-ACT-01 | 账号加载失败「重试」 | `retry()` → `tradeAccounts.load()` + `account.refresh()` | 重新加载账号与交易数据 | 仍失败保持错误条 | `HomeView.vue:431-434,465-470` |
| DASH-ACT-02 | 无激活账号「前往交易账号页」 | `router.push("/accounts")` | 进入账号页激活账号 | 无 active 时不发交易请求 | `HomeView.vue:480-484` |
| DASH-ACT-03 | 交易数据失败「重试」 | `retry()` | 重新拉资金/持仓/挂单/成交 | 有旧数据时仍展示并标注可能过期 | `HomeView.vue:492-497` |
| DASH-ACT-04 | SSE 错误「重新登录 / 立即重试」 | `handleStreamAction()`：401 停流并跳 `/login`；否则 `retryStream()` | 重连实时流或重新登录 | 非 401 可重试错误保留定时刷新兜底 | `HomeView.vue:71-94,500-515` |
| DASH-ACT-05 | 当前持仓「刷新」 | `retry()` | 手动刷新资金/持仓/挂单/成交；按钮自身 loading | 首屏由表格遮罩表达；轮询静默 | `HomeView.vue:611-614` |
| DASH-ACT-06 | 持仓行点击 | `positionRowProps.row.onClick` → `/market/{symbol}` | 进入品种详情，可在下单面板平仓 | 行只读，不提供行内平仓 | `HomeView.vue:156-164,627-635` |
| DASH-ACT-07 | 当前挂单「刷新挂单」 | `refreshOrders()` → `account.refresh()` | 重新拉活动单 | 改单提交中禁用 | `HomeView.vue:363-366`、`OpenOrdersCard.vue:177-187`（**R-26 已迁移**：`features/trading-desk/components/OpenOrdersTab.vue`，见 §19） |
| DASH-ACT-08 | 挂单行「改价/改量」 | `openAmend(order)` | 打开改价/改量弹窗，预填当前限价与总量 | 仅 manual + PENDING/SUBMITTED + LIMIT；只读/其他状态不渲染 | `HomeView.vue:343-354,648`、`OpenOrdersCard.vue:43-50,138-150`（**R-26 已迁移**：`OpenOrdersTab.vue`，见 §19） |
| DASH-ACT-09 | 挂单行「撤单」 | `askCancel(order)` → 二次确认 | 弹出撤单确认（合约/方向/开平/数量/已成交） | 所有活动单可撤；只读/其他撤单中拦截；PARTIAL 可撤 | `HomeView.vue:262-269,640-650`、`OpenOrdersCard.vue:151-163`（**R-26 已迁移**：`OpenOrdersTab.vue`，见 §19） |
| DASH-ACT-10 | 撤单/改单确认框「取消」 | `@negative-click` / `@close` 清空 `confirmState` | 关闭确认，不提交 | 提交中禁用 | `HomeView.vue:687-707` |
| DASH-ACT-11 | 确认框「确认撤单」 | `_submitCancel()` → `POST /api/trading/orders/{id}/cancel` | toast「撤单已提交」；随后轮询至 CANCELLED | 409/失败中文 toast；10 秒未确认提示刷新；账号切换停止轮询 | `HomeView.vue:298-341` |
| DASH-ACT-12 | 确认框「确认改单」 | `_submitAmend()` → `POST /api/trading/orders/{id}/amend` | toast「改单已投递，新单尚未确认，请刷新订单列表核对」 | 504 提示不自动重下；502 提示手动重下；错误在改单弹窗 | `HomeView.vue:386-412` |
| DASH-ACT-13 | 改单弹窗「限价」 | `v-model=amendPrice` | 输入新限价 | 必须 >0；无变化不允许提交 | `HomeView.vue:730-740,243-250` |
| DASH-ACT-14 | 改单弹窗「目标总数量」 | `v-model=amendQuantity` | 输入目标总量（≥已成交+1） | 非整数/≤已成交拦截 | `HomeView.vue:741-752,243-250` |
| DASH-ACT-15 | 改单弹窗「提交改单」 | `askAmend()` → 再弹确认 | 打开确认框，显示旧单与新限价/总量 | 校验失败错误在弹窗内；提交中禁用 | `HomeView.vue:271-283,773-781` |
| DASH-ACT-16 | 改单弹窗「取消」 | `closeAmend()` | 关闭并清空目标 | 提交中不可关闭 | `HomeView.vue:356-361,772` |
| DASH-ACT-17 | 改单失败「刷新订单」 | `refreshFromAmendError()` → 静默刷新 + 关闭弹窗 | 拉回真实挂单状态 | 504/502 自动静默刷新一次 | `HomeView.vue:368-371,756-770` |
| DASH-ACT-18 | 改单错误条关闭 | `@dismiss-error` / 新错误覆盖 | 错误消失 | 5s 自动消失 | `HomeView.vue:756`、`OrderConfirmModal.vue:59-68` |
| DASH-ACT-19 | 成交动态行点击 | `openTradeDetail(trade)` | 打开成交详情弹窗 | 只对 `id` 有限的成交；最多显示 8 条 | `HomeView.vue:128-132,656-670` |
| DASH-ACT-20 | 成交加载失败「重试」 | `retry()` | 重新加载成交 | 首屏加载中不显示空态 | `HomeView.vue:676-679` |
| DASH-ACT-21 | 成交详情「重试」（组件） | `TradeDetailModal._load()` → `GET /api/trading/trades/{id}` | 重新加载详情 | 无选择时不请求；错误在弹窗内 | `components/TradeDetailModal.vue:66-88,117-124` |
| DASH-ACT-22 | 成交详情「关闭」（组件） | `emit("update:show", false)` | 关闭弹窗 | 无提交中状态 | `TradeDetailModal.vue:35-37,191-195` |

只读展示：资金来源/更新时间、六项资金、持仓来源、逐行浮盈来源、对账不一致标记、成交动作色、挂单柜台/本地时间。

---

## 6. 行情中心（Market）

- 路由：`/market`（name `market`）。
- 页面状态：品种加载中（整块 spinner）/ 加载失败（错误条 + 重试）/ 无可交易品种（空态 + 重新加载）/ 搜索无匹配（空态 + 清除搜索）/ 正常按板块分组。
- 行情不可用：价格/涨幅显示 `--`，徽标显示来源/质量；列表不显示研究数据价格，不用日线收盘冒充实时。
- 轮询：5 秒批量快照；切换激活账号立即重拉，旧响应由 store epoch 丢弃。
- 代码位置：`frontend/src/views/MarketView.vue:15-99`（逻辑）、`102-176`（模板）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| MARKET-ACT-01 | 搜索框输入 | `v-model=keyword`，本地过滤 symbol/name | 卡片与计数实时过滤 | 大小写不敏感；中文名称匹配 | `MarketView.vue:18-26,105` |
| MARKET-ACT-02 | 搜索框清除（clearable） | 清空 `keyword` | 恢复全部品种与「共 N 个品种」 | 无 | `MarketView.vue:105` |
| MARKET-ACT-03 | 品种列表失败「重试」 | `retryInstruments()` → `GET /api/market/instruments`，成功后 `pollQuotes()` | 错误条消失并恢复列表 | 仍失败保持错误 | `MarketView.vue:58-61,111-118` |
| MARKET-ACT-04 | 空列表「重新加载」 | `retryInstruments()` | 重新拉品种 | 仍为空保持空态 | `MarketView.vue:156-166` |
| MARKET-ACT-05 | 搜索无结果「清除搜索」 | `keyword=""` | 恢复全部品种 | 无 | `MarketView.vue:167-173` |
| MARKET-ACT-06 | 品种卡片点击 | `_open(symbol)` → `/market/{symbol}` | 进入品种详情 | 任何卡片均可点，无权限拦截 | `MarketView.vue:46-48,127` |

只读展示：板块分组/数量、交易所标签、最新价与涨幅（同源 `pre_settlement`）、`QuoteSourceBadge`（compact，仅标签不显示原因）、`Sparkline` 当日分时预览（无数据 `--`）。

---

## 7. 品种详情（Symbol）

- 路由：`/market/:symbol`（name `symbol`）。
- 页面状态：
  - 行情头部：价格可见 / 不可用（所有行情字段 `--` + 来源徽标原因）/ 来源质量（CTP 实盘、TQ 仿真、TQ 研究、已过期等）。
  - 图表：K 线 / 分时；K 线 bars 为空显示 `barsHint ?? 加载中…`；成交标记/保护单加载失败各自错误条 + 重试。
  - 账号：无激活（可看行情不可下单）/ 持仓加载失败（可重试、可关闭）/ owner 只读（隐藏下单面板，显示只读提示）。
  - 下单：无账号、行情不可执行（LIVE 阻断开仓/保护单，平仓保留并提示柜台校验）、持仓来源 BROKER/LOCAL、平仓合约多合约选择、无仓/双边未选（平仓禁用 + 可见灰字原因）。
  - 保护单：无持仓、合约元数据缺失、只读/策略维护/旧 trailing 不可改。
- 代码位置：`frontend/src/views/SymbolView.vue:41-427`（逻辑）、`429-617`（模板）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| SYMBOL-ACT-01 | 「分时」模式 | `chartMode="timeshare"` | 切换到分时图（价格/均价/昨结算/成交量副图） | 无 tick/1m 数据时显示「当日分时数据暂缺」 | `SymbolView.vue:477-480,511-519` |
| SYMBOL-ACT-02 | 「K线」模式 | `chartMode="kline"` | 切换回 K 线图 | 无 bars 显示提示 | `SymbolView.vue:477-480,520-548` |
| SYMBOL-ACT-03 | 周期按钮组（1分/3分/5分/15分/1时/4时/日线） | `interval = p.key`；watch 调 `market.loadBars(symbol, interval)` | 重新加载对应周期 K 线；按钮高亮 | 空数据 `barsHint`；已知 F-84 旧响应覆盖风险（无 epoch） | `SymbolView.vue:51-60,378-381,481-490` |
| SYMBOL-ACT-04 | 工具栏「保护单」 | `openProtectiveModal()` | 打开新建保护单弹窗 | 只读/无账号/行情不可执行时按钮 disabled 并给 title；程序化调用再兜底 toast | `SymbolView.vue:216-231,491-508` |
| SYMBOL-ACT-05 | K 线成交标记 hover | `hoverMarker = spot` | 显示标记 tooltip（标签/合约/价格/盈亏/原因） | 仅带 `trade_pk` 的标记生成热区 | `KLineChart.vue:468-495,748-778` |
| SYMBOL-ACT-06 | K 线成交标记点击 | `emit("marker-click", marker)` → `openTradeDetail()` | 打开成交详情弹窗 | 无 `trade_pk` 的标记不可点 | `KLineChart.vue:748-759`、`SymbolView.vue:140-144` |
| SYMBOL-ACT-07 | 拖动止损/止盈线松手 | `onPressedMoveEnd` → `emit("protective-drag")` → `onProtectiveDrag()` | 校验通过弹出确认框（合约/方向/旧价→新价/手数） | 只读线锁定不响应；tick 缺失/越界直接回弹 + toast；策略维护/旧 trailing 不进入确认 | `KLineChart.vue:342-381`、`SymbolView.vue:238-270` |
| SYMBOL-ACT-08 | 拖线确认「确认更新」 | `confirmProtectiveDrag()` → `PATCH /api/protective-orders/{id}` | 成功 toast「止损价/止盈价已更新」，线按新价重绘 | 失败保留旧值、弹窗内「未生效」、回弹；账号切换丢弃旧响应 | `SymbolView.vue:272-307,604-615` |
| SYMBOL-ACT-09 | 拖线确认「取消」 | `cancelProtectiveDrag()` | 关闭确认并回弹真实价格 | 无 | `SymbolView.vue:309-313,604-615` |
| SYMBOL-ACT-10 | 拖线确认错误关闭 | `@dismiss-error` | 弹窗内错误消失 | 5s 自动 | `SymbolView.vue:614`、`OrderConfirmModal.vue:59-68` |
| SYMBOL-ACT-11 | K 线主图指标多选 | `v-model=overlay`（MA/EMA/BOLL，可全不选） | 即时重绘主图指标并在工具条显示数值 | 指标参数来自全局/服务端同步 | `KLineChart.vue:53-59,708-716,682-689` |
| SYMBOL-ACT-12 | K 线主图「齿轮」 | `openParamModal()` | 打开自绘指标参数浮层 | 无 | `KLineChart.vue:211-223,717-723` |
| SYMBOL-ACT-13 | K 线副图下拉 | `v-model=stack`（无/MACD/KDJ/RSI） | 增加/移除副图并显示数值 | 无副图时显示「未选择副图指标」 | `KLineChart.vue:60-61,783-798` |
| SYMBOL-ACT-14 | K 线副图「齿轮」 | `openParamModal()` | 打开同一参数浮层 | 与主图共用 | `KLineChart.vue:792-798` |
| SYMBOL-ACT-15 | 参数浮层「保存」 | `doSaveParams()` → 本地 `saveParams` + `saveParamsRemote` | 参数生效并重绘指标；失败仅本地保存 | 非法值回退默认；浮层关闭 | `KLineChart.vue:225-260` |
| SYMBOL-ACT-16 | 参数浮层「恢复默认」 | `doResetParams()` | 恢复默认并重新打开浮层回显 | 无 | `KLineChart.vue:262-266,820` |
| SYMBOL-ACT-17 | 参数浮层「取消」/点遮罩 | `showParamModal=false` | 关闭浮层，不保存 | 无 | `KLineChart.vue:810-827` |
| SYMBOL-ACT-18 | K 线画布滚动/缩放/十字光标 | klinecharts 原生交互 + `mousemove` → `convertFromPixel` | 缩放/滚动；顶部 OHLC 跟随悬停 bar | 热区随可见区间重算；悬停价格轴回最后一根 | `KLineChart.vue:630-658,272-284` |
| SYMBOL-ACT-19 | 分时图 hover | ECharts `tooltip.trigger=axis` | 显示时间/价格/均价/成交量 | 仅展示，无点击 | `TimeShareChart.vue:227-249` |
| SYMBOL-ACT-20 | 持仓错误「重试」 | `retryAccount()` → `tradeAccounts.load()` + `account.refresh()` + `loadProtectiveOrders()` | 重新加载持仓/保护单 | 可关闭错误条；再次失败自动恢复显示 | `SymbolView.vue:335-339,460-471` |
| SYMBOL-ACT-21 | 无激活账号「前往交易账号页」 | `router.push("/accounts")` | 进入账号页 | 行情仍可看 | `SymbolView.vue:454-459` |
| SYMBOL-ACT-22 | 价型「对价」 | `priceType="OPPONENT"` | 委托价显示对手价（买用卖一/卖用买一） | 行情不可见时 `--` | `OrderPanel.vue:147,222-233,556-567` |
| SYMBOL-ACT-23 | 价型「挂价」 | `priceType="LIMIT"` | 显示限价输入框 | 手输价格必须 >0 | `OrderPanel.vue:575-582` |
| SYMBOL-ACT-24 | 价型「市价」 | `priceType="MARKET"` | 显示「市价（出口按对手价转换）」 | 默认价型 | `OrderPanel.vue:104,583-585` |
| SYMBOL-ACT-25 | 价型「最新」 | `priceType="LAST"` | 显示最新价 | 无实时行情 `--` | `OrderPanel.vue:222-233` |
| SYMBOL-ACT-26 | 限价输入 | `v-model=manualPrice` | 输入限价 | 合约/最新价变化时重置为最新价 | `OrderPanel.vue:165-174,575-582` |
| SYMBOL-ACT-27 | 止损价（可选） | `v-model=stopLossPrice` | 输入止损价 | 不填不设置 | `OrderPanel.vue:587-588` |
| SYMBOL-ACT-28 | 止盈价（可选） | `v-model=takeProfitPrice` | 输入止盈价 | 不填不设置 | `OrderPanel.vue:589-590` |
| SYMBOL-ACT-29 | 数量「−10」 | `_adjust(-10)` | 数量减 10，钳制 1–1000 | 数量 ≤1 时禁用 | `OrderPanel.vue:497-501,606-613` |
| SYMBOL-ACT-30 | 数量「−5」 | `_adjust(-5)` | 数量减 5 | 数量 ≤1 时禁用 | `OrderPanel.vue:614-621` |
| SYMBOL-ACT-31 | 数量输入 | `v-model=quantity`，watch 归一整数 1–1000 | 输入整数手数 | 清空/小数/越界归一 | `OrderPanel.vue:176-180,623-632` |
| SYMBOL-ACT-32 | 数量「+5」 | `_adjust(5)` | 数量加 5 | 数量 ≥1000 时禁用 | `OrderPanel.vue:633-640` |
| SYMBOL-ACT-33 | 数量「+10」 | `_adjust(10)` | 数量加 10 | 数量 ≥1000 时禁用 | `OrderPanel.vue:641-648` |
| SYMBOL-ACT-34 | 平仓合约选择 | `v-model=closeContract` | 多合约/换月时选择实际持仓合约 | 仅持仓合约池；无持仓回退面板合约交后端拒绝 | `OrderPanel.vue:182-204,651-663` |
| SYMBOL-ACT-35 | 「买开」 | `_submit("OPEN_LONG")` → 确认框 → `POST /api/trading/orders` | 打开买开确认；确认后提交，成功提示拆单/已提交 | 无账号/行情不可执行/校验失败拦截；确认期间行情门复核 | `OrderPanel.vue:324-459,741-750` |
| SYMBOL-ACT-36 | 「卖开」 | `_submit("OPEN_SHORT")` | 同上，方向 SHORT | 同上 | `OrderPanel.vue:752-761` |
| SYMBOL-ACT-37 | 「平仓」（单边自动定向） | `_submitClose()` → `resolvedCloseAction` → 确认 → `POST /api/trading/close-tasks` | 确认后立即关闭弹窗不等结果；202 后 ≤3s toast「`{contract} 平仓已提交`」；失败 toast 品种+剩余手数并提示重试/到总览处理挂单 | 仅 BROKER 且 `brokerOk`、`checked_at` 新鲜时按可平量截断；REAL 行情不可执行仍可提交但提示柜台校验 | `OrderPanel.vue:262-323,381-429,461-531,763-773` |
| SYMBOL-ACT-38 | 「平仓方向（多空双向）」 | `closeActionChoice` → `CLOSE_LONG`/`CLOSE_SHORT` | 仅双边持仓时出现；未选时平仓禁用并显示灰字「请选择平仓方向」 | 切换平仓合约会清空选择；title 与灰字不暴露 direction 内部字段 | `OrderPanel.vue:223-246,300-307,712-737` |
| SYMBOL-ACT-39 | 下单确认「确认提交」 | `_confirm()` | 开仓等待结果；平仓 fire-and-forget | 提交中 loading；账号/可平量/行情门复核失败时保留弹窗并提示 | `OrderPanel.vue:339-385`、`OrderConfirmModal.vue:83-86` |
| SYMBOL-ACT-40 | 下单确认「取消」/ESC/遮罩 | `_cancelConfirm()` | 关闭确认，不提交 | 提交中不可关闭；F-109 复核失败时吞掉自动 cancel | `OrderPanel.vue:487-495`、`OrderConfirmModal.vue:73-81` |
| SYMBOL-ACT-41 | 下单确认错误自动消失 | `dismiss-error` 5s | 错误条消失，弹窗保持 | 提交中不消失？定时器仍会触发，但提交中一般不展示错误 | `OrderConfirmModal.vue:59-68` |
| SYMBOL-ACT-42 | 下单面板无账号「前往交易账号页」 | `$router.push("/accounts")` | 进入账号页 | 四个下单按钮 disabled | `OrderPanel.vue:510-518` |
| SYMBOL-ACT-43 | 保护单弹窗「合约」 | `v-model=form.contract` | 选择有持仓合约；方向/持仓/数量联动 | 无持仓时 `hasPosition=false` 并显示警告 | `ProtectiveOrderModal.vue:285-307` |
| SYMBOL-ACT-44 | 保护单「数量」 | `v-model=form.quantity` | 输入 1–持仓数量 | 校验失败字段下方提示 | `ProtectiveOrderModal.vue:308-318` |
| SYMBOL-ACT-45 | 保护单「OCO 成组」 | `v-model=form.oco` | 切换为同时填止损+止盈 | 取消后回到单腿类型/触发价 | `ProtectiveOrderModal.vue:319-323` |
| SYMBOL-ACT-46 | 保护单「类型」 | `v-model=form.kind` | 止损/止盈切换 | 仅非 OCO 显示 | `ProtectiveOrderModal.vue:358-379` |
| SYMBOL-ACT-47 | 保护单「触发价」 | `v-model=form.price` | 输入触发价 | 按 tick 对齐；越界字段错误 | `ProtectiveOrderModal.vue:362-377` |
| SYMBOL-ACT-48 | 保护单 OCO「止损价」 | `v-model=form.stopPrice` | 输入止损腿价格 | 多头 ≤ 均价−tick，空头反向 | `ProtectiveOrderModal.vue:324-340` |
| SYMBOL-ACT-49 | 保护单 OCO「止盈价」 | `v-model=form.takePrice` | 输入止盈腿价格 | 多头 ≥ 均价+tick，空头反向 | `ProtectiveOrderModal.vue:341-356` |
| SYMBOL-ACT-50 | 保护单「创建」 | `submit()` → `POST /api/protective-orders`（OCO 两条腿） | 成功 toast；关闭弹窗并刷新列表 | OCO 第二条失败自动撤销第一条；错误在弹窗内；无持仓/元数据缺失禁用 | `ProtectiveOrderModal.vue:215-263,384-397` |
| SYMBOL-ACT-51 | 保护单「取消」/ESC/遮罩 | `_close()` | 关闭弹窗 | 提交中不可关闭 | `ProtectiveOrderModal.vue:149-152,267-276,386` |
| SYMBOL-ACT-52 | 保护单错误/无持仓提示（展示） | `error` / `!hasPosition` | 弹窗内红色或黄色提示 | 错误优先于无持仓提示 | `ProtectiveOrderModal.vue:277-282` |

只读展示：报价头部（今开/最高/最低/昨结算/成交量/持仓）、`QuoteSourceBadge` 质量原因、五档（`OrderBook`，不足档用 `--`，不补档）、持仓来源/柜台时间、K 线 OHLC、指标数值、成交标记图例。

---

## 8. 策略库（Strategies）

- 路由：`/strategies`（name `strategies`）。
- 页面状态：加载中 / 加载失败（错误条 + 重试）/ 空列表（「还没有策略」）/ 正常；admin 额外「范围（我的/指定用户/全部）」与用户下拉；无激活账号警告；启停中按钮 loading；部分实例失败显示错误条。
- 无权限：普通用户无 owner 筛选；admin 默认只看自己，可切全部/指定用户；启动用户策略前无激活账号且非 admin 时 toast 拦截。
- 代码位置：`frontend/src/views/StrategiesView.vue:51-129`（数据）、`167-273`（启停/新建）、`293-450`（模板）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| STRAT-ACT-01 | 「刷新」 | `refresh()` → `GET /api/strategies` + `GET /api/strategies/instances` | 重新加载列表与运行状态 | 失败错误条+重试 | `StrategiesView.vue:114-129,301` |
| STRAT-ACT-02 | 「新建策略」 | `openCreate()` | 打开新建策略弹窗，填入默认代码 | 无 | `StrategiesView.vue:224-232,302` |
| STRAT-ACT-03 | 错误条「重试」 | `refresh()` | 重新加载 | 无 | `StrategiesView.vue:306-311` |
| STRAT-ACT-04 | admin「范围」 | `onScopeChange` → 设 `scope` 后 `refresh()` | 列表按我的/全部/指定用户切换 | `owner` 时加载用户下拉；非 admin 不渲染 | `StrategiesView.vue:96-107,326-335` |
| STRAT-ACT-05 | admin「指定用户」下拉 | `onOwnerChange` → `refresh()` | 只显示该用户策略 | 无候选显示「暂无可选用户」 | `StrategiesView.vue:109-112,336-347` |
| STRAT-ACT-06 | 策略行点击 | `openDetail(item)` → `/strategies/{id}` | 进入策略详情 | 行内按钮 `@click.stop` 不触发行跳转 | `StrategiesView.vue:161-163,360-365` |
| STRAT-ACT-07 | 行内「启动」 | `toggleStrategy(item,"start")` → `POST /api/strategies/{id}/start` | 成功 toast；列表刷新；部分失败错误条 | 无实例不渲染；无激活账号且非 admin toast 拦截；busy 防重 | `StrategiesView.vue:167-196,384-392` |
| STRAT-ACT-08 | 行内「停止」 | `toggleStrategy(item,"stop")` → `POST /api/strategies/{id}/stop` | 成功 toast；列表刷新 | 已停止不渲染；部分失败错误条 | `StrategiesView.vue:393-402` |
| STRAT-ACT-09 | 行内「详情」 | `openDetail(item)` | 进入详情 | 无 | `StrategiesView.vue:404` |
| STRAT-ACT-10 | 新建弹窗「策略名称」 | `v-model=createForm.name` | 输入名称 | 空名称提交报错 | `StrategiesView.vue:419-421,251` |
| STRAT-ACT-11 | 新建弹窗「品种」 | `v-model=createForm.universe` | 逗号分隔品种 | 空品种导致 `universe=[]`，后端可能拒绝 | `StrategiesView.vue:422-424,253-256` |
| STRAT-ACT-12 | 新建弹窗「参数 schema（JSON）」 | `v-model=createForm.schema` | 输入 JSON 文本 | `parseJson` 要求对象；错误在弹窗内 | `StrategiesView.vue:425-427,234-245` |
| STRAT-ACT-13 | 新建弹窗「默认参数（JSON）」 | `v-model=createForm.params` | 输入 JSON 文本 | 同上 | `StrategiesView.vue:428-430` |
| STRAT-ACT-14 | 新建弹窗「策略代码」 | `v-model=createForm.code` | 代码文本域（默认示例） | 空代码提交报错 | `StrategiesView.vue:431-438,252` |
| STRAT-ACT-15 | 新建弹窗「创建」 | `submitCreate()` → `POST /api/strategies` | 成功 toast「策略已创建，版本 1 已冻结」并跳详情 | 提交中 loading；失败错误在弹窗 | `StrategiesView.vue:247-273,446` |
| STRAT-ACT-16 | 新建弹窗「取消」/关闭 | `createOpen=false` | 关闭弹窗 | 提交中未禁用关闭（当前实现） | `StrategiesView.vue:412-449` |

只读展示：策略名/ID/类型、品种周期摘要、运行状态标签与 running/total、更新时间、无实例禁用按钮。

---

## 9. 策略详情（Strategy Detail）

- 路由：`/strategies/:strategyId`（name `strategy-detail`）。
- 页面状态：加载中 / 加载失败（错误条 + 重试）/ 不存在或无权访问（空态）/ 正常；运行中或 `risk_editable=false` 时代码/参数/风控只读；保存/检查/切换/删除确认中各自 loading；实例日志独立 loading/error/empty。
- 无权限：后端 403 通过 `errorText` 展示；admin 看他人策略显示归属用户名；普通用户归属未知显示「其他用户」。
- 代码位置：`frontend/src/views/StrategyDetailView.vue:78-792`（逻辑）、`795-1306`（模板）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| STRATD-ACT-01 | 「← 策略库」 | `router.push("/strategies")` | 返回列表 | 无 | `StrategyDetailView.vue:799-801` |
| STRATD-ACT-02 | 「刷新」 | `load()` → `GET /api/strategies/{id}` + `/instances` | 重新加载详情与实例 | 旧响应按序号丢弃；失败错误条 | `StrategyDetailView.vue:266-286,815` |
| STRATD-ACT-03 | 错误条「重试」 | `load()` | 重新加载 | 无 | `StrategyDetailView.vue:819-824` |
| STRATD-ACT-04 | 历史版本行点击 | `selectVersion(version)` | 编辑器切到该版本，显示代码/schema/参数/风控 | 版本不存在回退当前；运行中可查看但不可改 | `StrategyDetailView.vue:196-200,835-842` |
| STRATD-ACT-05 | 版本行「代码」 | `openCodePreview(version)` | 打开只读源码弹窗 | 无 | `StrategyDetailView.vue:398-400,849-859` |
| STRATD-ACT-06 | 版本行「设为当前」 | `requestSwitchVersion()` → 确认 → `PUT /current-version` | 确认后 toast「当前版本已切换为 vN」 | 运行中 toast 先拦截；确认失败错误在弹窗 | `StrategyDetailView.vue:341-354,402-433,862-869` |
| STRATD-ACT-07 | 版本行「删除」 | `requestDeleteVersion()` → 确认 → `DELETE /versions/{v}` | 确认后 toast 删除并刷新 | 运行中拦截；当前版本/被引用由后端 409；错误在确认弹窗 | `StrategyDetailView.vue:356-369,870-878` |
| STRATD-ACT-08 | 编辑区 Tab「参数」 | `editorTab="params"` | 显示 schema 驱动表单 | 无参数显示空态 | `StrategyDetailView.vue:906-948` |
| STRATD-ACT-09 | 编辑区 Tab「源码」 | `editorTab="code"` | 显示代码与 schema 文本域 | 只读态禁用输入 | `StrategyDetailView.vue:950-975` |
| STRATD-ACT-10 | 编辑区 Tab「运行实例」 | `editorTab="instances"` | 显示实例列表/空态 | 无实例显示「还没有运行实例」 | `StrategyDetailView.vue:977-1032` |
| STRATD-ACT-11 | 参数表单数字输入 | `setNumberField` | 修改参数草稿 | 只读禁用；保存时按 schema 校验 | `StrategyDetailView.vue:911-921` |
| STRATD-ACT-12 | 参数表单布尔开关 | `setBoolField` | 切换布尔值 | 只读禁用 | `StrategyDetailView.vue:922-927` |
| STRATD-ACT-13 | 参数表单枚举下拉 | `setSelectField` | 选择枚举值 | 只读禁用 | `StrategyDetailView.vue:928-934` |
| STRATD-ACT-14 | 参数表单字符串输入 | `setFieldValue` | 修改字符串参数 | 只读禁用 | `StrategyDetailView.vue:935-940` |
| STRATD-ACT-15 | 参数页「编辑源码 / schema」 | `editorTab="code"` | 跳到源码 Tab | 无 | `StrategyDetailView.vue:944-947` |
| STRATD-ACT-16 | 源码文本域 | `v-model=editor.code` | 编辑代码 | 无运行中实例才可编辑 | `StrategyDetailView.vue:955-962` |
| STRATD-ACT-17 | 参数 schema 文本域 | `v-model=editor.schemaText` | 编辑 schema JSON | 解析失败即时错误条 | `StrategyDetailView.vue:963-975` |
| STRATD-ACT-18 | 右栏「检查代码」 | `checkCode()` → `POST /api/strategies/validate` | 成功显示 code_hash 检查通过；失败显示错误 | 仅语法/导入白名单，不执行 | `StrategyDetailView.vue:437-452,1044-1060` |
| STRATD-ACT-19 | 右栏「保存新版本」 | `saveVersion()` → `POST /versions` | 成功 toast「新版本已保存，并设为当前版本」并刷新 | schema/参数/风控校验失败定位 Tab；RISK_CONFIG_INVALID 显示风控错误；运行中禁用 | `StrategyDetailView.vue:454-506,1061-1069` |
| STRATD-ACT-20 | 「启动全部实例」 | `toggleStrategy("start")` → `POST /{id}/start` | 成功 toast；刷新实例/详情；部分失败错误条 | 无实例不显示；无激活账号且非 admin toast 拦截 | `StrategyDetailView.vue:514-541,1071-1080` |
| STRATD-ACT-21 | 「停止全部实例」 | `toggleStrategy("stop")` → `POST /{id}/stop` | 成功 toast；刷新 | 无实例不显示 | `StrategyDetailView.vue:1081-1090` |
| STRATD-ACT-22 | 右栏「新建实例」 | `openInstance()` | 打开新建实例弹窗，默认当前版本/`rb@15m`/1000000 | 无实例时也显示 | `StrategyDetailView.vue:589-598,1095` |
| STRATD-ACT-23 | 右栏「删除策略」 | `requestDeleteStrategy()` → 确认 → `DELETE /strategies/{id}` | 确认后 toast 删除并回列表 | 有实例/回测记录后端 409；确认失败错误在弹窗 | `StrategyDetailView.vue:371-380,402-433,1110-1119` |
| STRATD-ACT-24 | 风控「单品种保证金」开关 | `patch({symbolEnabled})` | 关闭后输入禁用并提示「保存为 null」 | 只读禁用 | `RiskLimitForm.vue:90-99` |
| STRATD-ACT-25 | 风控「单品种保证金占比」 | `setSymbolPercent` | 输入 0.01–100% | 只读/关闭禁用；步长 1%、2 位小数 | `RiskLimitForm.vue:100-115` |
| STRATD-ACT-26 | 风控「策略总保证金」开关 | `patch({totalEnabled})` | 同上 | 同上 | `RiskLimitForm.vue:117-126` |
| STRATD-ACT-27 | 风控「策略总保证金占比」 | `setTotalPercent` | 输入 0.01–100% | 同上 | `RiskLimitForm.vue:128-143` |
| STRATD-ACT-28 | 实例行「日志」 | `openLogs(inst)` → `GET /instances/{id}/logs?limit=200` | 打开日志弹窗；无日志空态；错误+重试 | 可取消在途请求；关闭弹窗自动取消 | `StrategyDetailView.vue:657-699,1018-1019` |
| STRATD-ACT-29 | 实例行「启动/停止」 | `toggleInstance(inst)` → `POST /instances/{id}/start` 或 `/stop` | 成功 toast；刷新实例/详情 | 其他实例操作中禁用；无激活账号且非 admin 启动拦截 | `StrategyDetailView.vue:543-571,1020-1029` |
| STRATD-ACT-30 | 日志弹窗「取消加载」 | `cancelLogs()` → abort | 停止等待，弹窗保持 | 只读请求，不影响实例 | `StrategyDetailView.vue:677-681,1189-1197` |
| STRATD-ACT-31 | 日志弹窗「重试」 | `retryLogs()` | 重新拉日志 | 无 | `StrategyDetailView.vue:691-693,1200-1205` |
| STRATD-ACT-32 | 新建实例「策略版本」 | `v-model=instanceForm.version` | 选择版本 | 默认当前版本 | `StrategyDetailView.vue:582-587,1143-1145` |
| STRATD-ACT-33 | 新建实例「订阅」 | `v-model=instanceForm.subscriptions` | 输入 `symbol@interval` 逗号分隔 | 格式错误弹窗内提示；至少一个 | `StrategyDetailView.vue:600-612,1146-1148` |
| STRATD-ACT-34 | 新建实例「资金切片」 | `v-model=instanceForm.capital` | 输入正数 | 非正数弹窗内错误 | `StrategyDetailView.vue:621-623,1149-1151` |
| STRATD-ACT-35 | 新建实例「创建实例」 | `submitInstance()` → `POST /{id}/instances` | 成功 toast；跳实例 Tab；刷新 | 失败错误在弹窗；提交中禁用 | `StrategyDetailView.vue:616-637,1168-1176` |
| STRATD-ACT-36 | 新建实例「取消」 | `instanceOpen=false` | 关闭弹窗 | 提交中未禁用关闭 | `StrategyDetailView.vue:1167` |
| STRATD-ACT-37 | 危险确认「取消」 | `closeConfirm()` | 关闭确认，不执行 | 提交中不可关闭 | `StrategyDetailView.vue:382-386,1284-1291` |
| STRATD-ACT-38 | 危险确认「确认切换/删除」 | `runConfirm()` | 执行对应 API；成功 toast/删除回列表 | 失败错误在确认弹窗；提交中 loading | `StrategyDetailView.vue:402-433,1292-1301` |
| STRATD-ACT-39 | 源码预览「关闭」 | `codePreviewVersion=null` | 关闭只读源码弹窗 | 无 | `StrategyDetailView.vue:1238-1242` |
| STRATD-ACT-40 | 表单错误关闭 | `@close="formError=null"` | 错误条消失 | 无 | `StrategyDetailView.vue:902-904` |
| STRATD-ACT-41 | 操作错误关闭 | `@close="actionError=null"` | 错误条消失 | 无 | `StrategyDetailView.vue:1098-1107` |
| STRATD-ACT-42 | 页面错误关闭 | `@close="error=null"` | 页面错误条消失 | 无 | `StrategyDetailView.vue:819-824` |

只读展示：运行状态、版本当前/查看中标签、code_hash、实例绑定账号/环境、冻结风控、最近 bar、last_error、日志级别/时间。

---

## 10. 回测（Backtest）

- 路由：`/backtest`（name `backtest`）。**任务列表与详情在同一路由内左右分栏，不是独立详情路由。**
- 页面状态：
  - 列表：加载中 / 失败（错误条+重试）/ 空（「还没有回测任务」）/ 正常；admin 可切范围与用户。
  - 详情：未选任务（「选择左侧任务查看报告」）/ 首包加载占位 / 详情失败（错误条+重试）/ 正常；报告、分页成交、权益曲线三者独立失败（`Promise.allSettled`），互不拖垮。
  - 任务运行中：列表进度、详情进度标签、取消按钮；2.5s 静默轮询权益；状态变化后重载详情。
  - 报告可用：6 项指标 + 权益曲线 + 交易明细/K 线买卖点两个 Tab + 换月告警/折叠表。
  - 对比：最多 3 个任务；少于 2 个不可打开；部分报告缺失显示警告。
  - 参数扫描：仅 admin + 内置策略 + 有报告；打开后 JSON 文本域；同步长请求可取消等待。
- 无权限：admin 范围筛选；参数扫描入口对非 admin 不渲染（后端 403 兜底）。
- 行情不可用：K 线加载失败显示错误条；无 K 线显示空态；权益无数据空态。
- 重点静态核查结论见本节末。
- 代码位置：`frontend/src/views/BacktestView.vue:75-1085`（逻辑）、`1087-1598`（模板）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| BT-ACT-01 | 顶部「对比 N」 | `openCompare()` | 打开对比弹窗，加载所选任务报告 | 少于 2 个 disabled；最多 3 个；部分报告不可用显示警告 | `BacktestView.vue:661-701,1095,1498-1530` |
| BT-ACT-02 | 顶部「刷新」 | `manualRefresh()` → `refreshRuns()` + 当前 `loadDetail()` | 列表与当前详情一起重载 | 按钮 loading；轮询仍静默 | `BacktestView.vue:343-347,1096` |
| BT-ACT-03 | 顶部「新建回测」 | `openCreate()` | 打开新建弹窗；重置表单；按需加载策略/品种 | 无 | `BacktestView.vue:915-933,1097` |
| BT-ACT-04 | 列表错误「重试」 | `refreshRuns()` | 重新加载任务列表 | 无 | `BacktestView.vue:1101-1106` |
| BT-ACT-05 | admin「范围」 | `onScopeChange` | 我的/全部/指定用户切换，清空详情 | 非 admin 不渲染 | `BacktestView.vue:136-149,1111-1119` |
| BT-ACT-06 | admin「指定用户」 | `onOwnerChange` | 加载该用户任务，清空详情 | 无候选为空下拉 | `BacktestView.vue:151-157,1120-1129` |
| BT-ACT-07 | 任务行点击 | `selectRun(runId)` → `GET /runs/{id}` + 报告/成交/权益 | 右侧详情切换到该任务；当前任务可重复点重试 | 切换任务先清空旧详情；详情序号丢弃旧响应 | `BacktestView.vue:331-341,1136-1143` |
| BT-ACT-08 | 任务行复选框 | `toggleCompare(runId, checked)` | 勾选/取消对比；顶部按钮计数变化 | 超过 3 个 toast 警告；`@click.stop` 不触发行选择 | `BacktestView.vue:661-671,1146-1151` |
| BT-ACT-09 | 任务行「取消」 | `askCancel(item)` | 打开取消确认弹窗 | 仅 PENDING/RUNNING 显示；`@click.stop` | `BacktestView.vue:365-368,1163-1172` |
| BT-ACT-10 | 详情错误「重试」 | `loadDetail()` | 重新加载当前任务详情 | 首包失败也显示错误（不被空态吞掉） | `BacktestView.vue:1182-1187` |
| BT-ACT-11 | 详情「导出 JSON」 | `exportReport()` | 浏览器下载 `{run_id}.json`（run/report/trades/equity） | 仅 `report` 存在时显示 | `BacktestView.vue:712-719,1198` |
| BT-ACT-12 | 详情「导出 CSV」 | `exportTradesCsv()` | 下载 `{run_id}-trades.csv`（带 BOM） | 仅 `allTrades.length>0` 显示 | `BacktestView.vue:721-730,1199` |
| BT-ACT-13 | 详情「参数扫描」 | `openScan()` | 打开扫描弹窗，预填品种/周期/参数/资金/风险 | 仅内置策略+有报告+admin；否则不渲染/静默 return | `BacktestView.vue:732-746,1200,1532-1596` |
| BT-ACT-14 | 详情「取消」 | `askCancel(run)` | 打开取消确认 | 仅运行中显示 | `BacktestView.vue:1201` |
| BT-ACT-15 | 详情 Tab「交易明细」 | `onTabChange("trades")` | 显示分页成交表 | 无成交空态 | `BacktestView.vue:483-486,1234-1275` |
| BT-ACT-16 | 详情 Tab「K 线买卖点」 | `onTabChange("chart")` | 显示 K 线；若 bars 为空则加载 | 加载失败错误条；无数据空态 | `BacktestView.vue:483-512,1277-1313` |
| BT-ACT-17 | 交易明细错误「重试」 | `loadTradePage(tradePage)` | 重新拉当前页 | 无 | `BacktestView.vue:1239-1244` |
| BT-ACT-18 | 成交分页页码 | `@update:page="loadTradePage"` | 切换成交页 | 每页 100/200/500；切换任务重置第 1 页 | `BacktestView.vue:176-182,1264-1274` |
| BT-ACT-19 | 成交每页条数 | `onTradePageSize` | 修改 pageSize 并回第 1 页 | 同上 | `BacktestView.vue:477-481,1269` |
| BT-ACT-20 | K 线「品种」下拉 | `v-model=chartSymbol` + `loadChart()` | 加载该品种 K 线与标记 | 来自任务 universe | `BacktestView.vue:1283-1289` |
| BT-ACT-21 | K 线「周期」下拉 | `v-model=chartInterval` + `loadChart()` | 加载日线/60m/15m/1m | 空数据空态 | `BacktestView.vue:488-493,1290` |
| BT-ACT-22 | 回测 K 线主图指标多选 | 引用 `SYMBOL-ACT-11` | 叠加/移除 MA/EMA/BOLL | 回测默认 `initialOverlay=[]`，不叠加黄线 | `KLineChart.vue:59,708-716`、`BacktestView.vue:1309` |
| BT-ACT-23 | 回测 K 线「齿轮」 | 引用 `SYMBOL-ACT-12` | 打开指标参数浮层 | 无 | `KLineChart.vue:717-723` |
| BT-ACT-24 | 回测 K 线副图下拉 | 引用 `SYMBOL-ACT-13` | 切换 MACD/KDJ/RSI/无 | 无 | `KLineChart.vue:783-798` |
| BT-ACT-25 | 新建弹窗「策略」 | `onStrategyChange` → `GET /api/strategies/{id}` | 选内置策略或用户策略；用户策略加载版本与 schema | 旧详情响应按序号丢弃（F-101）；加载失败弹窗内提示 | `BacktestView.vue:935-955,1355-1364` |
| BT-ACT-26 | 新建弹窗「策略版本」 | `onVersionChange` | 选择版本并清空参数草稿 | 仅用户策略显示 | `BacktestView.vue:957-960,1366-1374` |
| BT-ACT-27 | 新建弹窗「品种」树 | `v-model=symbolKeys`，分组多选/可搜索 | 勾选回测品种；默认高/中流动性 | 至少一个；品种加载失败显示重试 | `BacktestView.vue:826-828,897-913,1376-1397` |
| BT-ACT-28 | 新建弹窗「信号周期」 | `v-model=signalIntervals` 多选 | 选择至少一个信号周期 | 用户策略必填 | `BacktestView.vue:1404-1407` |
| BT-ACT-29 | 新建弹窗「执行周期」 | `v-model=executionInterval` | 选 1m/3m/5m | 用户策略 | `BacktestView.vue:1408-1410` |
| BT-ACT-30 | 新建弹窗「周期」（内置） | `v-model=createForm.interval` | 选日线/15m/1m | 仅内置策略显示 | `BacktestView.vue:1399-1403` |
| BT-ACT-31 | 新建弹窗「初始资金」 | `v-model=createForm.capital` | 输入初始资金 | 必须 >0 | `BacktestView.vue:988-996,1413-1415` |
| BT-ACT-32 | 新建弹窗「单笔风险比例」 | `v-model=createForm.riskPct` | 输入 0~1 | 非法弹窗内错误 | `BacktestView.vue:1416-1421` |
| BT-ACT-33 | 新建弹窗「止损倍数」 | `v-model=createForm.stopMultiplier` | 输入 ATR 倍数 | 必须 >0 | `BacktestView.vue:1422-1427` |
| BT-ACT-34 | 新建弹窗参数枚举 | `setParam` | 选择枚举参数 | schema 驱动 | `BacktestView.vue:1434-1439` |
| BT-ACT-35 | 新建弹窗参数布尔 | `setParam` | 切换布尔参数 | schema 驱动 | `BacktestView.vue:1440-1444` |
| BT-ACT-36 | 新建弹窗参数数字 | `setParam` | 输入数字 | min/max/step/precision 来自 schema | `BacktestView.vue:1445-1454` |
| BT-ACT-37 | 新建弹窗参数文本 | `setParam` | 输入字符串 | schema 驱动 | `BacktestView.vue:1455-1459` |
| BT-ACT-38 | 新建弹窗「提交回测」 | `submitCreate()` → `POST /api/backtest/jobs` | 成功 toast；刷新列表并选中新任务 | 客户端校验失败错误在弹窗；提交中 loading | `BacktestView.vue:988-1045,1470` |
| BT-ACT-39 | 新建弹窗「取消」 | `createOpen=false` | 关闭弹窗 | 提交中禁用 | `BacktestView.vue:1469` |
| BT-ACT-40 | 品种加载失败「重试」 | `loadInstruments()` | 重新拉品种 | 无 | `BacktestView.vue:1391-1394` |
| BT-ACT-41 | 取消确认「保留任务」 | `closeCancel()` | 关闭确认，不取消 | 提交中禁用 | `BacktestView.vue:370-374,1492` |
| BT-ACT-42 | 取消确认「确认取消」 | `confirmCancel()` → `POST /runs/{id}/cancel` | toast「已提交取消，任务将在检查点停止」；刷新列表/详情 | 失败 toast；提交中 loading | `BacktestView.vue:376-393,1493` |
| BT-ACT-43 | 扫描弹窗「品种」 | `v-model=scanForm.symbols` | 输入逗号分隔品种 | 空数组会提交，后端校验 | `BacktestView.vue:1535-1537` |
| BT-ACT-44 | 扫描弹窗「周期」 | `v-model=scanForm.interval` | 选日线/15m/1m | 无 | `BacktestView.vue:1538-1543` |
| BT-ACT-45 | 扫描弹窗「基础参数 JSON」 | `v-model=scanForm.params` | 文本域编辑 | `parseJson` 必须对象 | `BacktestView.vue:1544-1546,748-757` |
| BT-ACT-46 | 扫描弹窗「扫描网格 JSON」 | `v-model=scanForm.grid` | 文本域编辑 | 必须非空对象；提示最多 2 个参数但前端未强制 | `BacktestView.vue:1547-1549,764-765` |
| BT-ACT-47 | 扫描弹窗「资金/风险/止损」 | `v-model` 三个输入 | 输入三个字符串参数 | 无前端数值校验 | `BacktestView.vue:1550-1556` |
| BT-ACT-48 | 扫描弹窗「开始扫描」 | `submitScan()` → `POST /api/backtest/scan`（timeout null） | 成功 toast「扫描完成：N 组参数」并表格展示 | 失败错误在弹窗；JSON 解析错误中文 | `BacktestView.vue:759-795,1585-1593` |
| BT-ACT-49 | 扫描中「取消扫描」 | `cancelScan()` → abort | toast「已取消等待参数扫描；后端可能仍在计算」 | 只停止前端等待 | `BacktestView.vue:798-800,1576-1584` |
| BT-ACT-50 | 扫描弹窗「关闭」 | `closeScan()` | 关闭并取消在途等待 | 无结果/有结果都可关闭 | `BacktestView.vue:802-810,1575` |
| BT-ACT-51 | 换月事件折叠 | `n-collapse-item` | 展开/收起换月事件表 | 无换月事件不渲染 | `BacktestView.vue:1316-1332` |

### 10.1 回测重点静态核查结论

1. **任务列表/详情分离**：实际是同一路由 `/backtest` 左右两栏，列表 Card 与详情 Card 同页；详情里再用 `交易明细` / `K 线买卖点` 两个 Tab 分离。没有 `/backtest/:runId` 详情路由。代码：`router.ts:19`、`BacktestView.vue:1108-1338`。需求矩阵若要求「列表页 → 详情页」独立路由，此项应判 PARTIAL。
2. **日期**：新建回测表单没有开始日期/结束日期/回测区间字段，`BacktestJobPayload` 也没有 `start/end/date` 字段；列表只显示 `created_at`，`started_at/finished_at` 未渲染。代码：`BacktestView.vue:1354-1465`、`api/backtest.ts:70-82`、`BacktestView.vue:1156-1162`。若需求要求用户指定回测日期区间，此项为 MISSING（前端静态确定）。
3. **成交行 → K 线定位**：成交表行没有任何点击处理，也没有 `selectedTrade` 状态；K 线 `focusTs` 固定取 `markers.value[0]?.ts`（第一笔标记），不是用户点选成交。回测标记也没有 `trade_pk`，因此 KLineChart 不会生成可点击热区。代码：`BacktestView.vue:1245-1258`、`578`、`531-576`、`KLineChart.vue:475-477`。此项为 MISSING（前端静态确定）。
4. **摘要**：详情只有 6 个指标卡（总收益/最大回撤/夏普/胜率/交易/换月）、配置 meta 与三类换月告警；没有独立「回测摘要」文本块或摘要卡。代码：`BacktestView.vue:1189-1233`。若需求要求摘要区，应按「指标卡 + meta」定义验收口径。
5. **按钮对齐**：页头与详情头均使用 `n-space` 右对齐；窄屏 `≤760` 页头改纵向。静态代码未见按钮错位逻辑，但视觉对齐需浏览器截图确认（见 §17）。代码：`BacktestView.vue:1089-1099,1189-1203,1673-1676`。
6. **参数扫描 JSON**：入口仅 `isBuiltinRun && report && isAdmin`；弹窗两个 JSON 文本域（基础参数、扫描网格），`parseJson` 只校验对象；扫描网格提示「最多 2 个参数」但前端未做数量校验，依赖后端；`/scan` 使用 `timeoutMs:null`，取消只 abort 前端等待。代码：`BacktestView.vue:732-810,1532-1596`、`api/backtest.ts:149-153`。

---

## 11. 结算（Settlements）

- 路由：`/settlements`（name `settlements`；侧栏仅 admin 显示，但路由未做 admin 守卫）。
- 页面状态：列表加载中 / 加载失败（错误条+重试）/ 未激活账号（空态+去账号页）/ 无结算记录 / 正常；详情未选记录 / 正常；权益曲线 loading/error/有效点不足/缺失日提示/无数据空态；owner 只读横幅；导入弹窗未选文件/读取中/导入中/错误/成功结果。
- 无权限：导入按钮仅 admin 且本人激活账号且非 owner 只读；非 admin 直接调用 `openImport` 仍会被 `error` 拦截「仅管理员可导入结算单」。
- 代码位置：`frontend/src/views/SettlementsView.vue:62-485`（逻辑）、`488-783`（模板）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| SETTLE-ACT-01 | 「刷新」 | `refresh()` → `GET /api/trading/settlements` + 权益曲线 | 重新加载记录与曲线 | 账号切换序号丢弃旧响应；失败错误条 | `SettlementsView.vue:146-196,496` |
| SETTLE-ACT-02 | 「导入结算单」 | `openImport()` | 打开导入弹窗 | 非 admin/无激活/owner 只读时 disabled 且 title 说明；程序化调用再拦截 | `SettlementsView.vue:362-384,497-506` |
| SETTLE-ACT-03 | 列表错误「重试」 | `refresh()` | 重新加载 | 无 | `SettlementsView.vue:520-525` |
| SETTLE-ACT-04 | 结算记录行点击 | `selected=row` | 右侧显示该记录详情/指标/曲线 | 无记录空态；选中行高亮 | `SettlementsView.vue:540-556` |
| SETTLE-ACT-05 | 日期范围下拉 | `rangePreset` + `onRangeChange()` | 近 1 月/3 月/1 年/全部/自定义重载曲线 | 自定义需再选日期 | `SettlementsView.vue:102-108,609-616` |
| SETTLE-ACT-06 | 自定义日期范围 | `n-date-picker` → `onCustomRangeChange()` | 选择起止日后重载曲线 | 清空回退全部 | `SettlementsView.vue:617-625` |
| SETTLE-ACT-07 | 指标卡 hover | `n-tooltip` | 显示指标计算公式 | 12 项指标 | `SettlementsView.vue:631-641` |
| SETTLE-ACT-08 | 权益曲线 hover | ECharts axis tooltip | 显示日期/权益 | 无点不渲染图 | `SettlementsView.vue:305-348,648` |
| SETTLE-ACT-09 | 「结算详情」折叠 | `n-collapse-item` | 展开/收起对账差异/资金/持仓差异 | 无差异显示「一致」 | `SettlementsView.vue:657-680` |
| SETTLE-ACT-10 | 无账号「前往交易账号页」 | `router.push("/accounts")` | 进入账号页 | 无 active 不发结算请求 | `SettlementsView.vue:530-535` |
| SETTLE-ACT-11 | 导入弹窗选择/拖拽文件 | `pickFile()` / `onDrop()` / `setFile()` | 浏览器读取文本；显示文件名/大小/字符数 | 空文件错误；读取失败错误；不支持 multipart | `SettlementsView.vue:386-415,707-739` |
| SETTLE-ACT-12 | 已选文件「移除」 | `clearFile()` | 清空文件与导入结果/错误 | 导入中禁用 | `SettlementsView.vue:417-424,730` |
| SETTLE-ACT-13 | 导入「来源」 | `v-model=form.source` | SimNow / 券商 | 仅影响 payload | `SettlementsView.vue:97-100,741-743` |
| SETTLE-ACT-14 | 导入「日期」 | `v-model=form.date` | 输入 `YYYY-MM-DD` 或留空 | 非格式错误在弹窗 | `SettlementsView.vue:437-440,744-746` |
| SETTLE-ACT-15 | 导入「导入」 | `submitImport()` → `POST /api/trading/settlements/import-auto` | 成功 toast「已导入 N 组，识别格式…」并刷新列表；弹窗显示结果 | 未选文件/无账号/日期错误/导入失败错误在弹窗；按钮在无文本时 disabled | `SettlementsView.vue:426-459,764-780` |
| SETTLE-ACT-16 | 导入弹窗「取消/完成」 | `importOpen=false` | 关闭弹窗 | 导入中禁用；有结果时文案为「完成」 | `SettlementsView.vue:764-768` |

只读展示：记录日期/来源/持仓数/导入时间、通过/差异标签、12 项指标、资金来源、结算权益/本地持仓/结算持仓/差异数、资金字段、逐条持仓差异、导入结果逐条明细。

---

## 12. 交易账号（Accounts）

- 路由：`/accounts`（name `accounts`）。
- 页面状态：整页 loading / 加载失败（错误条+重试）/ owner 身份未知提示+重试 / 空列表（本人/他人不同文案）/ 正常；对账卡加载/无记录/错误/正常（仅 admin）；新建/编辑表单内联展开；切换确认弹窗、环境纠正弹窗、连接测试中/可取消。
- 无权限：owner 筛选仅 admin 且 `/me.id` 已知；普通用户不渲染；仅本人非 active 账号显示「设为使用」；「纠正环境」仅 admin；删除按钮所有人可见（后端校验）。
- 重要静态事实：**删除账号没有二次确认**，点击即 `DELETE /api/accounts/{id}`。用户管理页的删除则有 `window.confirm`。
- 代码位置：`frontend/src/views/AccountsView.vue:98-717`（逻辑）、`719-1246`（模板）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| ACCT-ACT-01 | admin「owner 筛选」 | `onOwnerScopeChange(value)` → `ownerScope.select` | 切换本人/他人账号列表；顶栏出现只读标记 | 仅 admin 且 `myId!==null` 渲染；普通用户无 | `AccountsView.vue:235-237,728-736` |
| ACCT-ACT-02 | 「添加账号」 | `openCreate()` | 展开新建表单，默认 UNKNOWN/SimNow 前置 | admin 查看他人时隐藏；普通用户始终可建 | `AccountsView.vue:177-183,381-393,737-745` |
| ACCT-ACT-03 | 错误条「重试」 | `refresh()` | 重新加载账号 | 无 | `AccountsView.vue:749-759` |
| ACCT-ACT-04 | 身份未知「重试」 | `retryIdentity()` → `auth.retryMe()` + `refresh()` | 恢复身份与「使用中」判定 | 失败保持未知提示 | `AccountsView.vue:255-258,761-772` |
| ACCT-ACT-05 | 对账卡「刷新」 | `refreshReconciliation()` → `GET /api/trading/reconciliation` | 更新对账状态 | 仅 admin 请求/渲染；owner 切换清空 | `AccountsView.vue:211-233,775-784`、`ReconciliationCard.vue:97-107` |
| ACCT-ACT-06 | 对账卡「重试」 | `refreshReconciliation()` | 重新加载 | 失败保留旧数据并标注 | `ReconciliationCard.vue:109-131` |
| ACCT-ACT-07 | 账号卡「连接测试」 | `test(row)` → `POST /api/accounts/{id}/test` | 成功/失败 toast；卡片更新上次测试时间/消息 | 测试中其他账号按钮禁用；可取消等待；超时 60s | `AccountsView.vue:680-706,860-868` |
| ACCT-ACT-08 | 测试中「取消测试」 | `cancelTest()` → abort | toast「已取消等待连接测试…」 | 柜台可能仍在后台完成 | `AccountsView.vue:708-711,869-877` |
| ACCT-ACT-09 | 「设为使用」 | `requestActivate(row)` → `GET /switch-preflight`；无风险直接 `POST /activate`，有风险开确认弹窗 | 成功 toast（含转保护/停止实例说明）；数据切到新账号 | 仅本人 inactive；预检失败错误页；容量/owner 禁用阻断；活动实例/旧账号敞口需确认 | `AccountsView.vue:600-667,878-889` |
| ACCT-ACT-10 | 账号卡「编辑」 | `openEdit(row)` | 展开编辑表单，环境只读，密码/认证码留空不修改 | 环境不可改；表单字段回填 | `AccountsView.vue:395-413,890` |
| ACCT-ACT-11 | 账号卡「纠正环境」（admin） | `openCorrection(row)` | 打开纠正弹窗（环境 SIM/LIVE + 必填原因） | 非 admin 不渲染；有绑定实例后端 409；错误在弹窗 | `AccountsView.vue:498-538,891-898` |
| ACCT-ACT-12 | 账号卡「删除」 | `remove(row)` → `DELETE /api/accounts/{id}` | 成功刷新列表与顶栏下拉 | **无二次确认**；失败错误条；删除 active 账号后端规则未在前端呈现 | `AccountsView.vue:669-678,899-907` |
| ACCT-ACT-13 | 表单「名称」 | `v-model=form.name` | 输入名称 | 必填 | `AccountsView.vue:917-923` |
| ACCT-ACT-14 | 表单「BrokerID」 | `v-model=form.broker_id` | 输入 BrokerID | 必填 | `AccountsView.vue:924-926` |
| ACCT-ACT-15 | 表单「账号环境」（仅新建） | `onEnvironmentChange` | 未设置/仿真/实盘选择；未设置提示 fail-closed；仿真+Broker 9999 提示 | 编辑态只读标签；创建后不可改 | `AccountsView.vue:927-976,349-351` |
| ACCT-ACT-16 | 表单「CTP 服务窗口」 | `onCtpSessionProfileChange` | 标准/SimNow 7×24 选择与说明 | 创建/编辑均可改 | `AccountsView.vue:977-990,353-355` |
| ACCT-ACT-17 | 表单「投资者账号」 | `v-model=form.user_id` | 输入资金账号 | 必填 | `AccountsView.vue:991-997` |
| ACCT-ACT-18 | 表单「交易密码」 | `v-model=form.password` | 输入密码；编辑时留空不修改 | 新建必填；编辑空值不提交 | `AccountsView.vue:998-1006,424-451` |
| ACCT-ACT-19 | 表单「AuthCode」 | `v-model=form.auth_code` | 输入认证码；编辑时留空不修改 | 新建必填；编辑纯空白不提交 | `AccountsView.vue:1007-1020` |
| ACCT-ACT-20 | 表单「AppID」 | `v-model=form.app_id` | 输入 AppID | 无 | `AccountsView.vue:1021-1023` |
| ACCT-ACT-21 | 表单「行情前置」 | `v-model=form.md_front` | 输入 `tcp://...` | 无 | `AccountsView.vue:1024-1026` |
| ACCT-ACT-22 | 表单「交易前置」 | `v-model=form.trade_front` | 输入 `tcp://...`；提示 SimNow 30011/30001 时段限制 | 无 | `AccountsView.vue:1027-1038` |
| ACCT-ACT-23 | 表单「保存」 | `save()` → `POST /api/accounts` 或 `PUT /api/accounts/{id}` | 成功关闭表单、刷新列表与顶栏；失败错误条 | 必填校验；422 字段错误中文翻译；编辑不提交 environment | `AccountsView.vue:420-474,1041` |
| ACCT-ACT-24 | 表单「取消」 | `closeForm()` | 关闭表单，清错误 | 无 | `AccountsView.vue:415-418,1044` |
| ACCT-ACT-25 | 切换确认「取消」 | `closeSwitch()` | 关闭弹窗，不切换 | 无 | `AccountsView.vue:595-598,1151-1158` |
| ACCT-ACT-26 | 切换确认「让实例转入保护并切换」 | `performSwitch(true)` → `POST /activate {stop_instances:true}` | 切换成功；旧实例转 DRAINING；toast 说明 | 仅活动实例>0 显示；容量/owner 阻断时按钮不出现 | `AccountsView.vue:638-667,1159-1169` |
| ACCT-ACT-27 | 切换确认「仍要切换」 | `performSwitch(false)` | 切换成功；旧账号敞口 retained 在线保护 | 无活动实例时显示；阻断时只显示「知道了」 | `AccountsView.vue:1170-1180` |
| ACCT-ACT-28 | 切换阻断「知道了」 | `closeSwitch()` | 关闭弹窗 | 仅 `switchBlocked` | `AccountsView.vue:1140-1149` |
| ACCT-ACT-29 | 纠正弹窗「纠正后的环境」 | `onCorrectionEnvironmentChange` | 选 SIM/LIVE | 只读展示当前环境 | `AccountsView.vue:492-495,1210-1217` |
| ACCT-ACT-30 | 纠正弹窗「纠正原因」 | `v-model=correctForm.reason` | 多行输入 | 必填；空原因弹窗内错误 | `AccountsView.vue:513-519,1218-1225` |
| ACCT-ACT-31 | 纠正弹窗「确认纠正」 | `submitCorrection()` → `PATCH /accounts/{id}/environment` | 成功 toast「账号环境已纠正」；刷新列表 | 403/409 错误在弹窗；纠正中 loading | `AccountsView.vue:513-538,1233-1241` |
| ACCT-ACT-32 | 纠正弹窗「取消」 | `closeCorrection()` | 关闭弹窗 | 无 | `AccountsView.vue:507-511,1230-1232` |

只读展示：运行态标签（使用中/保护中/空闲）、环境标签、实际校验环境、CTP 服务窗口、环境警告、上次测试结果/时间、RETAINED 原因、对账聚合/逐账号明细。

---

## 13. 保护单（Protective Orders）

> **⚠ 已被 R-26 取代（2026-12-01）**：独立 `/protective-orders` 路由与 `ProtectiveOrdersView.vue` 已删除（直接 404、不重定向）；保护单**唯一用户管理入口**是工作台「保护单」Tab（`features/protection/ProtectiveOrdersPanel.vue`）。本节 PROT-ACT-* 的动作编号与代码位置**仅作历史证据**，现行动作见 **§19 R-26 交易工作台**。

- 路由：`/protective-orders`（name `protective-orders`）。（历史：R-26 前）
- 页面状态：加载中 / 加载失败（错误条+重试）/ 无激活账号（空态+去账号页）/ 无保护单 / 正常；状态/类型筛选；owner 只读横幅；创建弹窗（复用组件）；更新单腿/OCO 弹窗；二次确认；提交中 loading。
- 无权限：查看他人 owner 时只读（不渲染写按钮，`canEditPrice/canCancel` 返回 false）；策略生成的保护单只读（可撤销）；旧 trailing 只读（可撤销）。
- 代码位置：`frontend/src/views/ProtectiveOrdersView.vue:50-527`（逻辑）、`530-789`（模板）。

> 下表所有 `PROT-ACT-*` 的「代码位置」保留 R-26 前的 `ProtectiveOrdersView.vue` 行号作为历史证据；对应能力已迁移至 `features/protection/ProtectiveOrdersPanel.vue`（**已迁移**，见 §19），新分页口径以 §19 为准。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| PROT-ACT-01 | 「刷新」 | `refresh()` → `GET /api/protective-orders` + 持仓/品种元数据 | 重新加载列表与统计 | 请求序号+activeId 双重丢弃旧响应；失败清空并错误条 | `ProtectiveOrdersView.vue:170-211,539` |
| PROT-ACT-02 | 「新建保护单」 | `openCreate()` | 打开保护单弹窗 | 无激活/只读 disabled；程序化调用错误条 | `ProtectiveOrdersView.vue:226-237,540-549` |
| PROT-ACT-03 | 错误条「重试」 | `refresh()` | 重新加载 | 无 | `ProtectiveOrdersView.vue:563-568` |
| PROT-ACT-04 | 状态筛选 | `v-model=filterStatus` | 按保护中/已触发/执行中/已平仓/已撤销/失败过滤 | 可清空 | `ProtectiveOrdersView.vue:58,69-76,579` |
| PROT-ACT-05 | 类型筛选 | `v-model=filterKind` | 按止损/止盈过滤 | 可清空 | `ProtectiveOrdersView.vue:59,77-80,580` |
| PROT-ACT-06 | 行内「更新止损价/止盈价」 | `openUpdate(row)` | 打开单腿改价弹窗，预填当前价 | 仅 ARMED、非旧 trailing、非策略维护、非只读 | `ProtectiveOrdersView.vue:299-305,637-644` |
| PROT-ACT-07 | 行内「更新 OCO 组」 | `openOco(row)` | 打开 OCO 组改价弹窗，预填止损/止盈 | 仅组头、组内全部腿可编辑 | `ProtectiveOrdersView.vue:359-375,645-652` |
| PROT-ACT-08 | 行内「撤销」 | `requestCancel(row)` | 打开撤销确认（对象/方向/类型/手数） | 仅 ARMED；只读 false | `ProtectiveOrdersView.vue:498-508,668` |
| PROT-ACT-09 | 单腿改价「新触发价」 | `v-model=updatePrice` | 输入价格，显示均价边界提示 | tick 元数据缺失/越界/同价阻止下一步 | `ProtectiveOrdersView.vue:688-721` |
| PROT-ACT-10 | 单腿改价「下一步」 | `requestUpdate()` | 打开二次确认，展示旧价→新价 | 校验失败字段错误；不直接 PATCH | `ProtectiveOrdersView.vue:307-341,725` |
| PROT-ACT-11 | 单腿改价「取消」 | `showUpdate=false` | 关闭改价弹窗 | 无 | `ProtectiveOrdersView.vue:724` |
| PROT-ACT-12 | OCO「止损价」 | `v-model=ocoStop` | 输入组内止损价 | 无止损腿不显示 | `ProtectiveOrdersView.vue:741-751` |
| PROT-ACT-13 | OCO「止盈价」 | `v-model=ocoTake` | 输入组内止盈价 | 无止盈腿不显示 | `ProtectiveOrdersView.vue:752-762` |
| PROT-ACT-14 | OCO「下一步」 | `requestOcoUpdate()` | 打开二次确认，展示组内变化 | 至少一项变化；越界/同价阻止；错误在弹窗 | `ProtectiveOrdersView.vue:377-440,768` |
| PROT-ACT-15 | OCO「取消」 | `showOco=false` | 关闭 OCO 弹窗 | 无 | `ProtectiveOrdersView.vue:767` |
| PROT-ACT-16 | 二次确认「确认更新/确认撤销」 | `confirmChange()` → `PATCH /{id}` 或 `PATCH /oco/{group}` 或 `POST /{id}/cancel` | 成功 toast；刷新列表；失败保留旧值并提示「未生效/撤销未生效」 | 提交中 loading；失败错误在弹窗；失败后自动 refresh 读回真实值 | `ProtectiveOrdersView.vue:462-496,774-786` |
| PROT-ACT-17 | 二次确认「取消」 | `cancelChange()` | 关闭确认，不提交 | 无 | `ProtectiveOrdersView.vue:510-514` |
| PROT-ACT-18 | 二次确认错误关闭 | `@dismiss-error` | 错误消失 | 5s 自动 | `ProtectiveOrdersView.vue:785`、`OrderConfirmModal.vue:59-68` |
| PROT-ACT-19 | 无账号「前往交易账号页」 | `router.push("/accounts")` | 进入账号页 | 无 | `ProtectiveOrdersView.vue:584-590` |

只读展示：四项统计、状态/合约/方向/类型/触发条件/数量/旧 trailing/来源/创建时间、策略维护/只读标签、失败信息 title。

---

## 14. 用户管理（Users）

- 路由：`/users`（name `users`）。**路由守卫：非 admin 重定向 `/dashboard`。**
- 页面状态：加载中 / 加载失败（错误条+重试）/ 空列表（「暂无用户」）/ 正常；新建/权限/配额/重置密码四个弹窗；保存中禁用关闭。
- 无权限：仅 admin；后端仍校验。最后一个 active admin 的删除按钮 disabled。
- 代码位置：`frontend/src/views/UsersView.vue:21-219`（逻辑）、`222-414`（模板）。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| USERS-ACT-01 | 「新建用户」 | `openCreate()` | 打开新建弹窗并清空表单/错误 | 无 | `UsersView.vue:100-104,229` |
| USERS-ACT-02 | 错误条「重试」 | `refresh()` | 重新加载用户 | 无 | `UsersView.vue:232-234` |
| USERS-ACT-03 | 行内「权限」 | `openEdit(user)` | 打开权限弹窗，回填角色/状态/实盘开关 | 无 | `UsersView.vue:126-135,284` |
| USERS-ACT-04 | 行内「配额」 | `openQuota(user)` | 打开配额弹窗，回填 6 项 | 无 | `UsersView.vue:153-158,285` |
| USERS-ACT-05 | 行内「重置密码」 | `openPassword(user)` | 打开重置密码弹窗 | 无 | `UsersView.vue:176-182,286` |
| USERS-ACT-06 | 行内「删除」 | `remove(user)` + `window.confirm` → `DELETE /api/users/{id}` | 确认后删除并 toast「用户已删除」 | 最后一个 active admin disabled；取消 confirm 不删除；失败页面错误条 | `UsersView.vue:207-217,287-295` |
| USERS-ACT-07 | 新建「用户名」 | `v-model=createForm.username` | 输入用户名 | 必填 | `UsersView.vue:322` |
| USERS-ACT-08 | 新建「初始密码」 | `v-model=createForm.password` | 输入密码 | 至少 8 位 | `UsersView.vue:323,109-112` |
| USERS-ACT-09 | 新建「角色」 | `v-model=createForm.role` | 管理员/普通用户 | 无 | `UsersView.vue:324` |
| USERS-ACT-10 | 新建「实盘授权」开关 | `v-model=createForm.live_enabled` | 切换是否允许实盘实例 | 无 | `UsersView.vue:325-328` |
| USERS-ACT-11 | 新建「创建」 | `create()` → `POST /api/users` | 成功 toast「用户已创建」并刷新 | 校验失败/接口失败错误在弹窗；提交中 loading | `UsersView.vue:106-124,331` |
| USERS-ACT-12 | 新建「取消」 | `showCreate=false` | 关闭弹窗 | 提交中禁用 | `UsersView.vue:330` |
| USERS-ACT-13 | 权限「角色」 | `v-model=editForm.role` | 修改角色 | 无 | `UsersView.vue:351` |
| USERS-ACT-14 | 权限「状态」 | `v-model=editForm.status` | 正常/禁用 | 禁用后旧会话失效（页面提示） | `UsersView.vue:352` |
| USERS-ACT-15 | 权限「实盘授权」开关 | `v-model=editForm.live_enabled` | 切换实盘授权 | 无 | `UsersView.vue:353-356` |
| USERS-ACT-16 | 权限「保存」 | `saveEdit()` → `PATCH /api/users/{id}` | 成功 toast「用户权限已更新」并刷新 | 失败错误在弹窗 | `UsersView.vue:137-151,359` |
| USERS-ACT-17 | 权限「取消」 | `showEdit=false` | 关闭弹窗 | 提交中禁用 | `UsersView.vue:358` |
| USERS-ACT-18 | 配额 6 项输入 | `v-model=quotaForm[field]` | 修改最大策略/版本/实例/实盘/日回测/订阅品种 | 0–100000 | `UsersView.vue:57-73,378-381` |
| USERS-ACT-19 | 配额「保存」 | `saveQuota()` → `PUT /api/users/{id}/quota` | 成功 toast「配额已更新」并刷新 | 失败错误在弹窗 | `UsersView.vue:160-174,384` |
| USERS-ACT-20 | 配额「取消」 | `showQuota=false` | 关闭弹窗 | 提交中禁用 | `UsersView.vue:383` |
| USERS-ACT-21 | 重置密码「新密码」 | `v-model=passwordForm.password` | 输入新密码 | 至少 8 位 | `UsersView.vue:404,187-189` |
| USERS-ACT-22 | 重置密码「确认密码」 | `v-model=passwordForm.confirm` | 再次输入 | 不一致错误 | `UsersView.vue:405,191-194` |
| USERS-ACT-23 | 重置密码「重置」 | `savePassword()` → `POST /api/users/{id}/reset-password` | 成功 toast「密码已重置」并关闭 | 失败错误在弹窗 | `UsersView.vue:184-205,408` |
| USERS-ACT-24 | 重置密码「取消」 | `showPassword=false` | 关闭弹窗 | 提交中禁用 | `UsersView.vue:407` |

只读展示：用户/角色/状态/实盘/配额摘要/最近登录、管理员人数脚注。

---

## 15. 404（NotFound）

- 路由：catch-all `/:pathMatch(.*)*`（name `not-found`），必须在外壳内渲染。
- 页面状态：静态。未知路径显示 404 图标、标题、当前路径、返回总览。
- 代码位置：`frontend/src/views/NotFoundView.vue:5-21`、`router.ts:28`。

| ID | 交互元素 / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| NF-ACT-01 | 「返回总览」 | `router.push("/dashboard")` | 回到总览 | 未登录由守卫送登录页 | `NotFoundView.vue:18-20` |

---

## 16. 组件动作索引（15 个组件全覆盖）

> 组件动作不重复编号；「复用动作」列指向宿主页已编号条目。纯展示组件在此说明其可见分支。
>
> **R-26 迁移清单（2026-12-01）**：`HomeView.vue` 已删除（工作台改用 `features/trading-desk/TradingDeskView.vue`）；`ProtectiveOrdersView.vue` 已删除（能力迁至 `features/protection/ProtectiveOrdersPanel.vue`）；`OpenOrdersCard.vue` 已删除（能力迁至 `features/trading-desk/components/OpenOrdersTab.vue`）。下表保留旧行仅为历史索引，现役组件见 §19。

| 组件 | 使用页面 | 动作/交互 | 复用动作 ID | 空态/错误/不可用分支 | 代码位置 |
|---|---|---|---|---|---|
| `AccountSwitcher.vue` | App 外壳 | 账号下拉切换、归属未知重试 | SHELL-ACT-09/10 | 无账号显示「未激活交易账号」；`/me.id` 缺失显示「账号归属未知，重试」 | `AccountSwitcher.vue:24-85` |
| `ErrorNotice.vue` | Login、Setup、Password、OrderPanel | 关闭错误、可选 action 按钮、自动消失 | LOGIN-ACT-06、SETUP-ACT-06、PWD-ACT-06、SYMBOL-ACT-41 | `busy` 时禁止关闭；`autoDismissMs=0` 常驻 | `ErrorNotice.vue:37-90` |
| `KLineChart.vue` | Symbol、Backtest | 主图指标多选、参数浮层、副图选择、成交标记 hover/click、保护线拖拽、画布缩放/悬停 | SYMBOL-ACT-05…18；Backtest 引用 22-24 | bars 为空由宿主显示空态；参数浮层非法值回退；只读保护线锁定；无 `trade_pk` 标记不可点 | `KLineChart.vue:53-71,211-268,342-381,468-520,704-828` |
| `OpenOrdersCard.vue`（**已删除**） | Dashboard（历史） | 刷新挂单、改价/改量、撤单 | DASH-ACT-07/08/09（历史） | **R-26 已删除，迁移到 `features/trading-desk/components/OpenOrdersTab.vue`**；见 §19 | `OpenOrdersCard.vue:23-50,73-167,170-220`（历史） |
| `OrderBook.vue` | Symbol | 无点击；hover 无 tooltip | —（纯展示） | 无行情「暂无行情」；不可见时不显示档位；不足 5 档 `--` 占位；过期/延迟提示 | `OrderBook.vue:35-101,104-146` |
| `OrderConfirmModal.vue` | Symbol、保护单 | 确认、取消、错误自动消失 | SYMBOL-ACT-39/40/41、PROT-ACT-16/17/18 | 提交中禁止关闭/ESC/遮罩；错误在弹窗内 | `OrderConfirmModal.vue:59-120` |
| `OrderPanel.vue` | Symbol | 价型、限价/止损/止盈、数量增减/输入、平仓合约、三键（买开/卖开/平仓）、双边平仓方向选择、确认 | SYMBOL-ACT-22…41 | 无账号/持仓错误/行情不可执行/无仓或未选方向（禁用+灰字）/校验失败分支；平仓 fire-and-forget | `OrderPanel.vue:97-537,540-800` |
| `ProtectiveOrderModal.vue` | Symbol、保护单 | 合约/数量/OCO/类型/触发价/创建/取消 | SYMBOL-ACT-43…52 | 无持仓警告；无账号/元数据缺失/越界错误；OCO 第二条失败回滚第一条 | `ProtectiveOrderModal.vue:57-263,266-398` |
| `QuoteSourceBadge.vue` | Market、Symbol、OrderPanel | 无点击（纯展示） | — | 无快照显示 `emptyLabel`；不可用/过期/延迟/研究原因；compact 隐藏原因文本 | `QuoteSourceBadge.vue:28-56` |
| `ReconciliationCard.vue` | Accounts | 刷新、重试 | ACCT-ACT-05/06 | 加载/无记录/错误+旧数据提示；无强制放行入口 | `ReconciliationCard.vue:54-107,109-254` |
| `RiskLimitForm.vue` | StrategyDetail | 两项开关与百分比输入 | STRATD-ACT-24…27 | 只读提示；关闭保存 null；错误展示 | `RiskLimitForm.vue:35-146` |
| `SourceBadge.vue` | Dashboard、OrderPanel | 无点击（纯展示） | — | BROKER/LOCAL；失败/超过 180s 陈旧提示 | `SourceBadge.vue:8-47` |
| `Sparkline.vue` | Market | 无点击（纯展示） | — | 少于 2 点显示 `--`；无时间信息退化为均匀分布；涨/跌/平色 | `Sparkline.vue:28-88` |
| `TimeShareChart.vue` | Symbol | hover tooltip | SYMBOL-ACT-19 | 无数据显示「当日分时数据暂缺」；成交量柱+均量线；平盘灰 | `TimeShareChart.vue:72-301,303-308` |
| `TradeDetailModal.vue` | Dashboard、Symbol | 重试、关闭 | DASH-ACT-21/22 | 加载/错误/正常；字段缺失「未知」；不显示 account_id | `TradeDetailModal.vue:35-101,104-196` |
| `HomeView.vue`（视图，**已删除**） | Dashboard（历史） | 原总览持仓/挂单/成交 | DASH-ACT-01…22（历史） | **R-26 已删除；`TradingDeskView` 为工作台入口**，见 §19 | `views/HomeView.vue`（历史） |
| `ProtectiveOrdersView.vue`（视图，**已删除**） | `/protective-orders`（历史） | 原保护单管理页 | PROT-ACT-01…19（历史） | **R-26 已删除并迁移到 `features/protection/ProtectiveOrdersPanel.vue`；旧路由直接 404**，见 §19 | `views/ProtectiveOrdersView.vue`（历史） |

---

## 17. 无法静态确认项（需要运行/E2E/后端契约验证）

以下不是「没做」，而是仅靠当前前端源码不能下结论；需求矩阵 v2 不应据此判 DONE 或 FAIL。

1. **后端响应字段完整性**：`owner_id`、`environment`、`effective_environment`、`ctp_session_profile`、`runtime_state`、`risk_editable`、`risk_source`、`quality/source/pre_settlement/depth_levels`、回测 `report.config.roll_*` 等，前端都有旧响应兜底；真实字段是否齐全需查 `/openapi.json` 或真实响应。
2. **权限边界**：前端只渲染/拦截，最终 403/409 由后端决定。尤其：非 admin 直接访问 `/settlements`、普通用户看他人策略/回测、owner 只读页的写入口、`live_enabled` 对实盘实例/手动单的影响。
3. **切换账号预检的真实分支**：容量不足、owner 禁用、旧账号 retained、活动实例 DRAINING 等依赖后端 `switch-preflight` 返回值；静态只能确认弹窗文案与按钮分支。
4. **SSE 真实可达性**：账号 store 订阅 `trade.fill.acct.*` / `trade.order.status.acct.*`，行情 store 订阅 `md.tick.*`；历史上存在频道前缀/owner 过滤问题（frontend 角色卡 F-78/F-11）。静态不能确认生产环境是否收到 tick/成交。
5. **行情质量分支**：`quality=unavailable/stale/display_only/research_only` 的展示与开仓门禁依赖后端字段；无法静态确认每种组合实际出现。
6. **图表交互**：klinecharts `convertFromPixel` 悬停对齐、滚动/缩放、保护线拖拽、标记热区位置、ECharts tooltip 均需真实浏览器验证；静态只能确认事件绑定。回测 K 线标记没有 `trade_pk`，静态可确认「不可点击」，但视觉位置仍需截图。
7. **响应式与对齐**：`≤760/900/1100` 断点下的按钮是否换行、表格是否横滚、弹窗是否全宽（F-66）需浏览器截图；静态只能确认 CSS 规则。
8. **回测同步扫描耗时**：`POST /scan` 无客户端超时，可能长时间等待；取消只 abort 前端等待，后端是否继续计算需运行确认。
9. **回测「日期」语义**：当前前端没有日期字段；若后端 `BacktestJobPayload` 允许日期但前端未传，静态只能确认前端缺失，不能确认后端默认区间。
10. **文件导入兼容性**：结算文件仅浏览器 `FileReader` 读文本再 POST JSON；大文件、编码（GBK/UTF-8）、拖拽在目标浏览器行为需 E2E/真实文件验证。
11. **账户删除的真实约束**：账号页删除无二次确认是静态事实；后端是否允许删除 active/有绑定实例账号、返回何种 409，需真实调用确认。
12. **弹窗错误可见性**：代码多处已将错误放入弹窗（F-30），但遮罩层级/滚动位置需浏览器确认。
13. **`/settlements` 路由权限**：侧栏仅 admin 显示，但 `router.ts` 没有 `/settlements` 的 admin 守卫；直接输入 URL 是否由后端 403 兜底需运行确认。
14. **`PasswordView` Enter 绕过**：按钮 `disabled` 但确认框 Enter 直接 `submit()`，且 `submit()` 内没有 `valid` 复核（与 F-107 同类）；实际能否提交需浏览器/接口验证。
15. **owner 作用域与 activeId 解耦**：查看他人账号不调用 activate，但各页数据请求是否都按 `owner_id` 聚合、是否有个别页面漏传，需逐接口抓包确认。
16. **首页交易信号**：`stores/trading.ts` 订阅 signal 频道，但 HomeView 没有渲染 `signalFeed`；是否为未使用预留，需产品确认，静态不能判为缺陷或需求已实现。

---

## 18. 静态可确认的缺口 / 不一致（供矩阵 v2 直接引用）

1. **回测没有日期区间输入**：新建表单与 payload 均无 `start/end/date`；列表仅显示 `created_at`，未显示 `started_at/finished_at`。证据：`BacktestView.vue:1354-1465`、`api/backtest.ts:70-82`、`BacktestView.vue:1156-1162`。若需求要求日期选择/展示，判 MISSING。
2. **回测成交行不能定位到 K 线**：成交行无 `@click`，`focusTs` 固定第一笔标记，回测标记无 `trade_pk` 热区。证据：`BacktestView.vue:1245-1258,578,531-576`、`KLineChart.vue:475-477`。判 MISSING。
3. **回测列表/详情未拆路由**：同页左右栏 + 详情内两 Tab；需求若写「列表页/详情页」独立，判 PARTIAL。证据：`router.ts:19`、`BacktestView.vue:1108-1338`。
4. **交易账号删除无二次确认**：`remove(row)` 直接 `DELETE`，与用户管理 `window.confirm` 不一致，也违背破坏性操作确认习惯。证据：`AccountsView.vue:669-678,899-907`；对照 `UsersView.vue:207-217`。
5. **行情感官「tick/quality」没有独立可见指标**：Market 列表的 `QuoteSourceBadge` 为 compact，不显示质量原因；Symbol 有 `QuoteSourceBadge` 原因文本，但 tick 点数/质量只写入 `dataset`（`TimeShareChart.vue:259-269`），用户不可见。若需求要求展示 tick 数/质量等级，判 PARTIAL/MISSING。
6. **K 线没有成交量副图**：`KLineChart._applyIndicators()` 主动移除 `VOL`（`KLineChart.vue:300-301`）。分时图有成交量柱+均量线（`TimeShareChart.vue:199-225`），但 K 线周期没有成交量。若需求写「行情成交量」不限分时，需明确验收口径。
7. **回测详情没有独立摘要块**：只有指标卡 + meta + 换月告警。证据：`BacktestView.vue:1189-1233`。
8. **策略列表页没有分页/搜索**：策略多时靠滚动；回测列表限 `limit=50` 且无分页。证据：`BacktestView.vue:97-106`、`StrategiesView.vue:114-129`。
9. **用户列表没有分页/搜索**：`UsersView.vue:88-98`。
10. **首页无全页刷新按钮**：只有持仓卡「刷新」与挂单卡「刷新挂单」；资金/成交依靠这两处或轮询刷新。证据：`HomeView.vue:363-366,611-614`。
11. **`PasswordView` 无提交前 `valid` 复核**：`submit()` 只检查 `submitting`，Enter 可绕过 disabled（F-107 同类）。证据：`PasswordView.vue:23-39,82`。
12. **策略新建弹窗提交中可关闭**：`n-modal` 未设置 `mask-closable/close-on-esc/closable` 为 `!createBusy`，只在按钮上 loading；与其它弹窗「提交中禁关闭」不一致。证据：`StrategiesView.vue:412-449`。
13. **保护单列表「失败信息」仅 title**：`row.error` 只显示「失败信息」文本，完整原因在 hover title，触屏不可见。证据：`ProtectiveOrdersView.vue:669`。
14. **回测参数扫描「最多 2 个参数」仅提示**：前端未校验网格 key 数量。证据：`BacktestView.vue:1547-1549,764-765`。

---

## 19. R-26 交易工作台（2026-12-01 起）

> 本节是 **R-26 实现后的现行动作口径**，取代 §5（总览）与 §13（保护单）的旧编号；旧节保留为历史证据，代码位置不删除。

### 19.1 路由与入口

- 路由：`/dashboard`（name `dashboard`），**就地升级**为交易工作台，组件 `frontend/src/features/trading-desk/TradingDeskView.vue`；**不新增 `/trading`、不做重定向**。
- 侧栏：「总览」更名为「交易工作台」，指向 `/dashboard`；「保护单」入口已删除。代码：`App.vue:26-44`。
- 旧入口：`/protective-orders`（保护单独立页）与 `/trading`（旧重定向）已从 `router.ts` 删除，直接访问落入 catch-all 404，**不重定向**。代码：`router.ts:5-47`。
- 保护单**唯一用户管理入口**为工作台「保护单」Tab；旧 `ProtectiveOrdersView.vue` 已删除，能力迁至 `features/protection/ProtectiveOrdersPanel.vue`。代码：`TradingDeskView.vue:4-8`、`ProtectiveOrdersTab.vue:1-21`。
- 页面结构：账号上下文/资金摘要（迁移自 HomeView）+ 五 Tab（持仓/挂单/委托/成交/保护单），默认「持仓」；各 Tab 用 `v-show` 保留自身分页/筛选状态。代码：`TradingDeskView.vue:50-59,188-244`。

### 19.2 页面状态与边界

- 账号上下文三态：加载中 / 加载失败（可重试）/ 无激活账号（引导去 `/accounts`）/ 正常；账号或 owner 切换时关闭 K 线抽屉并重置全部 Tab 状态，避免展示他人数据。代码：`TradingDeskView.vue:80,86-97`、`useDeskAccount.ts:1-20`。
- owner 只读：查看他人时显示横幅「正在查看 X（只读）：数据为该用户全部账号汇总，不能下单、撤单、改单」；挂单/委托/保护单不渲染写操作列，但**行详情入口仍保留可读**。代码：`TradingDeskView.vue:96-97`。
- 无激活账号：不发送交易类请求，各 Tab 显示「未激活交易账号」空态。
- 数据态：每个 Tab 独立 loading / empty / error（错误条 + 重试）/ 正常；分页使用后端 `page/limit/total`，筛选变化回第 1 页。

### 19.3 五 Tab 动作

| ID | Tab / 动作 | 触发/函数 → API | 预期用户可见结果 | 分支/边界 | 代码位置 |
|---|---|---|---|---|---|
| DESK-ACT-01 | Tab 切换（持仓/挂单/委托/成交/保护单） | `activeTab = key`；`v-show` 面板 | 切换面板；默认持仓；切走再切回保留分页/筛选/局部状态 | 账号/owner 切换才重置全部状态 | `TradingDeskView.vue:52-59,188-244` |
| DESK-ACT-02 | 持仓「刷新」 | `refreshAll()` → 持仓等数据重拉 | 刷新当前持仓列表 | 按钮 loading；分页保留 | `PositionsTab.vue:184-187` |
| DESK-ACT-03 | 持仓行点击 / 行右侧「详情」 | `goSymbol(row)` → `/market/:symbol` | 进入品种详情，可在下单面板平仓 | owner 只读仍可看品种；行本身不提供行内平仓 | `PositionsTab.vue:98,114,162-175` |
| DESK-ACT-04 | 持仓分页 / 每页条数 | `list.setPage/setLimit` | 切换页码或每页数量 | 数据来自 `GET /api/trading/positions?page&limit`，`total` 为全量 | `PositionsTab.vue:6,39-53,245-255` |
| DESK-ACT-05 | 挂单「刷新」/ 合约筛选 | `list.load()`；合约输入过滤 | 重拉活动单或按合约缩小列表 | 活动单由后端 `open=true` 过滤 | `OpenOrdersTab.vue:49-56,389-401` |
| DESK-ACT-06 | 挂单行「改价/改量」 | `openAmend(row)` → 改单弹窗 → 二次确认 → `POST /api/trading/orders/{id}/amend` | 预填当前限价/总量；确认后提交改单 | 仅 manual + PENDING/SUBMITTED + LIMIT 可改；只读不渲染；提交中禁用 | `OpenOrdersTab.vue:99-120,172,364,484-510` |
| DESK-ACT-07 | 挂单行「撤单」 | `askCancel(row)` → 二次确认 → `POST /api/trading/orders/{id}/cancel` | 弹出撤单确认；确认后提交撤单 | 活动单可撤；只读/其他撤单中拦截；PARTIAL 可撤 | `OpenOrdersTab.vue:127-169,378,465-477` |
| DESK-ACT-08 | 挂单分页 / 每页条数 | `list.setPage/setLimit` | 切换页码或每页数量 | 保留筛选条件 | `OpenOrdersTab.vue:448-459` |
| DESK-ACT-09 | 委托筛选 + 查询 | 合约/状态/方向/开平 + `applyFilter()` | 按条件重新查询订单历史 | 清空条件恢复全部；筛选变化回第 1 页 | `AllOrdersTab.vue:40-41,199-212` |
| DESK-ACT-10 | 委托行右侧「详情」 | `openDetail(row)` → `OrderDetailModal` | 只读展示订单字段 | **委托 Tab 只读**，不渲染撤单/改价、不发写请求 | `AllOrdersTab.vue:43-44,128-129,177-190`、`OrderDetailModal.vue:1-100` |
| DESK-ACT-11 | 委托分页 / 每页条数 | `list.setPage/setLimit` | 切换页码或每页数量 | 含活动单与终态单 | `AllOrdersTab.vue:253-259` |
| DESK-ACT-12 | 成交日期范围 / 「今日」/ 合约/方向/开平筛选 + 查询 | `dateRange`、`resetToToday()`、`applyFilter()` | 默认今日；修改范围后查询 | 开始晚于结束显示「开始时间不能晚于结束时间」；筛选变化回第 1 页 | `TradesTab.vue:56-57,75-90,146-157,274-295` |
| DESK-ACT-13 | 成交行右侧「详情」 | `openDetail(row)` → `TradeDetailModal` | 打开成交详情弹窗 | 只对有 `id` 的成交；字段缺失显示「未知」 | `TradesTab.vue:173-174,245-250,360` |
| DESK-ACT-14 | 成交行右侧「K 线」 | `openKline(row)`：设置行高亮 + `emit("open-kline")` → `useKLineDrawer.openTrade` | 打开工作台内 K 线抽屉并定位该成交 | 不写 URL/history；关闭回原 Tab/分页/筛选，原行保持高亮 | `TradesTab.vue:54,163-179,195-198,256-261`、`TradingDeskView.vue:50` |
| DESK-ACT-15 | 成交分页 / 每页条数 | `changePage` / `clearHighlightOnPageSize` | 切换页码或每页数量 | 翻页/改每页清空行高亮 | `TradesTab.vue:162-170,346-356` |
| DESK-ACT-16 | 保护单 Tab 状态/类型筛选、分页 | `filterStatus/filterKind`；`usePagedList` | 过滤保护单并分页 | 类型筛选为**当前页口径**（后端无 `kind` 参数，F-116）；统计基于最近 500 条并提示 | `ProtectiveOrdersPanel.vue:1-18,74,95-111,143-161` |
| DESK-ACT-17 | 保护单 Tab 新建/单腿改价/撤销/OCO 组改价 | 复用保护单能力：`openCreate/openUpdate/requestCancel/openOco/requestOcoUpdate` | 与旧保护单页一致：新建、改价、撤销、OCO 表单成组改价 | 无激活/只读禁用；仅 ARMED 可改/撤；策略维护单只读；OCO 组跨页不完整时禁用组改价（F-117） | `ProtectiveOrdersPanel.vue:1-18`、`ProtectiveOrdersTab.vue:1-21` |
| DESK-ACT-18 | 账号 / owner 切换 | `useDeskAccount` + `resetDrawer()` | 关闭抽屉、重置五 Tab 状态并重拉当前作用域数据 | 避免抽屉指向他人成交；无 active 不发交易请求 | `TradingDeskView.vue:80,86-97`、`useKLineDrawer.ts:24-34` |
| DESK-ACT-19 | 挂单行右侧「详情」 | `openDetail(row)` → `OrderDetailModal` | 只读展示订单字段（合约/方向/开平/价格/数量/成交/状态/订单号/来源/柜台与本地时间） | **不受 readOnly 限制**，无写权限也能看；与改价/撤单并存、放在操作列最右；不改行点击行为 | `OpenOrdersTab.vue:31,101-107,333-416,494`、`OrderDetailModal.vue:1-104` |
| DESK-ACT-20 | 保护单行「详情」 | `openDetail(row)` → `ProtectiveOrderDetailModal` | 只读展示合约/品种/方向/类型/触发价/触发条件/数量/trailing/状态/OCO/来源/父订单/换月标记/触发行情来源/错误/创建更新时间 | 策略维护单、旧 trailing、owner 只读均可打开；缺失显示「未知」；**详情内无写操作**（改价/撤销仍走原按钮） | `ProtectiveOrdersPanel.vue:236-240,858,890-899`、`ProtectiveOrderDetailModal.vue:1-211` |

只读展示：资金摘要（来源/更新时间/六项资金）、持仓浮盈来源、挂单柜台/本地时间、委托状态色、成交动作色、保护单统计/触发来源/换月迁移标记、挂单/委托/保护单行详情、成绩字段缺失「未知」。

### 19.4 K 线抽屉口径

- 打开方式：仅成交 Tab 行内「K 线」图标；抽屉由工作台父级 `v-if` 控制，关闭即卸载图表（销毁 canvas/监听）。
- 默认周期 **60m**；可选 1m/3m/5m/15m/30m/60m/day。代码：`KLineDrawer.vue:58-63,85-86,269-276`。
- **同 bar 聚合**：按 `(contract, bar_ts)` 将多笔成交聚合为一个标记（`buildTradeMarkers(..., { aggregate: true })`）；点聚合标记展开该 bar 成交列表，目标成交高亮并滚动可见。代码：`KLineDrawer.vue:5-8,97,195-209,324-333`。
- 成交列表项点开成交详情弹窗；目标成交超出拉取范围或成交数达上限（500）时明确提示，不伪装完整。代码：`KLineDrawer.vue:10,208-209,287-293`。
- **关闭保留状态**：关闭只清抽屉自身状态，不写 URL/localStorage、不产生 history；Tab、页码、筛选、行高亮由成交 Tab 持有，关闭后原样保留。代码：`useKLineDrawer.ts:1-34`、`TradesTab.vue:54,178`。
- 抽屉内保护线只读：抽屉只渲染 `protective-lines` 且未绑定 `protective-drag`，不产生保护单改价请求。代码：`KLineDrawer.vue:303-318`。

---

## 20. 审计声明

- 本次只读审计**未修改任何代码**、未运行 E2E、未 commit、未 push。
- 新增文件仅：`docs/features/requirements/page-actions.md`。
- 需求状态基线：`docs/features/requirements/current.md` `v2 FROZEN 2026-11-14`（本文为页面/动作静态审计证据）。
- 统计口径：动作条目 313 条；页面/外壳 15 个；组件 15 个；静态可确认缺口 14 条；无法静态确认项 16 条。
