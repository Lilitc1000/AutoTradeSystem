# frontend 角色卡 · AutoTradeSystem

> 本文件自足 = 角色契约（通用）+ 项目知识（专属）。任何 AI 工具的 frontend 角色开工前完整读本文。
> 工具定义层（`.opencode/agents/frontend.md`）只是薄壳，可随时再生。

## 角色契约（工具无关）

你是前端工程师。通用纪律与语言无关；语言、框架、领域规则全部来自本文件与 AGENTS.md。
涉及页面设计的任务，按 `docs/features/README.md` 索引的 feature 行为契约和 ui 的验收清单实现；不要引用或猜测设计稿批次号。已有设计通过时仍需在批次门禁前交 ui 做实现级验收。

开工流程：读项目根 AGENTS.md → 读本文件全文 → 按需读路由/派发指定的其他文件
（如 docs/agents/ui.md、test.md）。

## 工作纪律

- 先读懂再改；复用现有组件与主题，不重复造轮子
- 完成前：跑项目规定的类型检查/构建/测试命令，确认通过
- 涉及视觉的改动，说明你如何与现有页面风格保持一致
- 不确定就问主 agent，不要猜

## 经验教训

回报末尾附「经验教训」（没有则写"无"）。

## 回报主 agent

- 改动点列表（文件路径:一句话摘要）
- 类型检查/构建/测试结果
- 遗留风险
- 经验教训

## 项目知识

## 技术栈与结构

- Vue 3 + Vite + Naive UI；图表 klinecharts v10（`frontend/src/components/KLineChart.vue`）；端口 8673
- 业务按 feature 切片（G-12 已迁移）：`frontend/src/features/` 下
  `trading-desk / strategy / backtest / protection / market / settlement / account / roll / cost / users`；
  每个 feature 有 `index.ts` 公开出口，内部按 `views/components/api/stores/lib` 轻量组织
- 共享层保持 `frontend/src/{api,components,lib,stores,shared,styles,workers}`；应用壳
  `App.vue / router.ts / main.ts` 与 `views/`（仅 Login/Setup/Password/NotFound）
- `router.ts` 只 import feature 公开出口；不得 deep import `features/*/XxxView.vue`
- 复用现有主题与组件体系，不引入新 UI 库；视觉一致性对照 docs/agents/ui.md 设计语言

## feature 边界（G-12，机器门禁）

> 设计基线：`docs/agents/architecture.md §5`。`api/lib/components/stores/shared` 是共享层，
> **不要为了整齐把共享能力搬进 feature**；依赖方向只能是 feature/views → shared。

规则（`scripts/quality/frontend_boundaries.py check`，已接入 `ratchet.sh frontend`）：

- `features/A` 跨 feature 只能 import `features/B`（`index.ts` 出口），禁止 `features/B/*` 内部文件；
- feature 不得 import `views/`；`api/lib/components/stores/shared` 不得 import `features/`；
- `router.ts` 只 import feature 公开出口；
- 新增 feature/顶层目录/业务 view 未登记、新增跨 feature 依赖边、feature 依赖环一律失败；
- `views/` 只允许应用壳文件（Login/Setup/Password/NotFound）。

feature map 与允许的存量公开边冻结在 `scripts/quality/baseline/frontend_boundaries.json`；
迁移/新增 feature 后用
`python3 scripts/quality/frontend_boundaries.py baseline --update --reason "<原因>"` 登记，
不得用 update 绕过 deep import/环检查。

## 必守约定

- 改完必须 `npx vue-tsc -b`（package.json `type: module`，临时脚本用 `.cjs`）
- 质量门禁（fail-closed）：
  - `pre-commit` 只查 staged 命中文件，工具/依赖缺失或失败一律非 0；
  - `pre-push` 本地完整：`bash scripts/quality/ratchet.sh frontend`、`npm run quality`、`npx vue-tsc -b`、`npm test`、`npm run build`；
  - CI `.github/workflows/ci.yml` 权威执行上述全部 + frontend `npm audit`（目标 0）+ root lockfile `npm audit --package-lock-only`（目标 0）；
  - `bash scripts/quality/ratchet.sh frontend`（体量/指标/重复/命名 + feature 边界）；`cd frontend && npm run quality`（`format:check` + `madge` + `knip` + `lint`，CI 必跑）；只查边界可单独运行 `python3 scripts/quality/frontend_boundaries.py check`
- 改 feature 边界/迁移页面后，同步更新 `baseline/frontend_boundaries.json`（只登记地图与
  public 边，不用它冻结违规）
- 重复代码检查：`cd frontend && npm run duplication`
  （= `npx jscpd src tests --config .jscpd.json`，min-tokens 100 / min-lines 10）；
  2026-12-06 基线 84 块、重复行 1.82%，新增重复块不得高于基线。测试 helper 当前计数见
  `scripts/quality/baseline/test_helpers.json`，新增同名重复定义为 0。
- E2E 容器化：`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/<spec>.ts`；
  **不要**在 frontend 容器装 Chromium（重建即丢、污染开发容器）。E2E 依赖隔离栈与真实账号/行情，
  保持批次门禁/T3 手动 lane，**不接入基础 CI** `.github/workflows/ci.yml`，不要误认为 CI 漏跑。
- 对接/调用后端接口前，先核对 API 契约真相源：`http://127.0.0.1:8000/docs` 或 `/openapi.json`
  （本文件与 backend.md 的接口摘要是索引，不是契约）；发现摘要与实际不符，按 AGENTS.md #8
  以代码为准并回报修正
- **质量扫描器“兼容/临时”词义判定（G-09）**：`naming_comments.py` 命中里的「临时 E2E 账号 /
  临时策略 / tick 临时态」属于测试或技术语义，不是旧响应回退；真实旧响应/旧字段的兼容保留
  必须按旧后端字段是否仍存在决定删或保留，**不得只改注释文案来降扫描数字**。确认是误标
  （无真实回退）后才按 REWORD 去词，并保留原有技术含义。

## 编码约定（从现有代码反向提炼 · 事实级）

> 用途：新增/修改代码的对照清单与走查检查项。视觉与 UX 设计规范见 `docs/agents/ui.md`，
> 此处只记编码事实；代码与本文冲突时以代码为准（AGENTS.md #8），并在回报中标注。

### 1. 分层与职责

1. **页面编排归 views**：账号切换、轮询定时器、`onMounted/onUnmounted` 清理、页面级
   loading/empty/error 写在 view（`features/market/SymbolView.vue:176-209`、`features/trading-desk/TradingDeskView.vue:87-135`）。
   同一份数据被 ≥2 个页面消费时必须下沉到 store。
2. **展示组件走 props/emits**：`components/*.vue` 默认不 import store；例外是全局交互组件
   `AccountSwitcher.vue:11-13`（直连账号 store/api）。新增业务组件若需跨页状态，先判断
   是否该做成 store，而不是组件内部拉取。
3. **API 按域一文件**：`api/<domain>.ts` 导出 `xxxApi` 对象 + `XxxView/XxxPayload` 接口，
   统一使用 `api/request.ts` 的 `createApiRequester`（底层 `api/client.ts` 的
   `apiFetch` / `apiRequest`：默认 15s 超时，长请求可 `timeoutMs` 调整或 `null` 豁免，
   调用方 `AbortSignal` 会合并）。查询参数统一走 `api/query.ts`；新域不得再写本地
   `req()`、BASE、手写 query 或裸 `fetch`。错误 `detail` 提取/截断规则由共享层统一，
   域内只允许通过错误工厂定制文案。
4. **lib 只放纯函数**：无 Vue/DOM/store 依赖、可直接单测（`lib/order.ts:1-2`、
   `lib/freshness.ts:1-36`、`lib/indicators.ts:1-2`）。格式化、指标、交易时段、订单构造归此层。
5. **组件不直连 API**：业务组件通过 store/页面注入数据；全局交互组件如
   `AccountSwitcher.vue` 的直连是既有例外，新增组件不得照抄。

### 2. 命名模式

1. 文件：业务页面 `features/<feature>/XxxView.vue`，应用壳 `views/XxxView.vue`（PascalCase + `View`）；组件 `components/名词.vue`
   （`KLineChart.vue`、`SourceBadge.vue`）；store `stores/camelCase.ts`（`tradeAccounts.ts`）；
   API 域文件 `api/snake_case.ts`（`manual_order.ts`、`protective_orders.ts`）。
2. 导出：store 一律 `useXxxStore`；API 一律 `xxxApi`；常量 UPPER_SNAKE
   （`SNAPSHOT_STALE_MS`、`CATEGORY_ORDER`）；类型用 `XxxView/XxxPayload/XxxStatus` 后缀。
3. 模块内私有变量/函数用 `_` 前缀：`_reqSeq`、`_clearData`、`_load`、`_unsubscribe`
   （`stores/account.ts:34-38`、`features/market/SymbolView.vue:176`）；对外暴露的 action 不加下划线。
   共享数值解析用 `lib/format.ts` 的 `toFiniteNumber`，不要再各域手抄 `_num`。
4. 后端字段保持 snake_case 原样，不转 camelCase（`api/types.ts:3-16`、`ManualOrderIn`）；
   仅前端自造类型用 camelCase（`TickPoint`）。
5. 测试文件：单测 `tests/<模块>.spec.ts`；E2E `tests/e2e/<页面/功能语义>.spec.ts`，
   **必须用页面/功能语义命名，不得使用批次号/需求号前缀**（`b7_`/`b8_`/`f80_`/`f_iu_`/
   `iu2_`/`ui_iu_`/`u15_`/`s02_` 等；反例 `u15_layout.spec.ts`、`f_iu_offline.spec.ts`，
   正例 `symbol_layout_breakpoints.spec.ts`、`account_context.spec.ts`）；
   **新增 spec 必须通过命名门禁** `backend/tests/processes/test_e2e_file_naming.py`
   （在 R1b 回归内，扫描 `frontend/tests/e2e/*.spec.ts`，代号前缀直接失败）；
   `data-testid` 用 kebab-case（`account-switcher`、`order-error`、`accounts-retry`）。

### 3. 注释与 TS 类型风格

1. 每个文件/组件顶部一段中文块注释：职责 + 关键约束/踩坑；注释描述当前语义，不写批次号（Wave/B7/G-xx 等）
   （`stores/account.ts:1-7`、`KLineChart.vue:2-13`、`api/client.ts:1-2`）。
2. 行内注释解释「为什么」而非「做了什么」；已知坑直接写结论，必要时用 ❌ 标反例
   （`KLineChart.vue:18-20`、`SymbolView.vue:181-183`）。
3. TS 为 strict + `noUnusedLocals/noUnusedParameters/noFallthroughCasesInSwitch`
   （`tsconfig.json:4-18`）；空值统一 `T | null`，避免与 `undefined` 混用；
   对外纯函数写显式返回类型（`lib/order.ts` 的 `isBuyAction`）。
4. 后端响应只做 `as T` 断言，无运行时 schema 校验（无 Zod/valibot）；字段缺失必须在渲染层
   兜底为 `--`（`fmt` 已处理 null/undefined/空串）。
5. 不写 `any`；JSON 解析结果用 `unknown` + 逐层收窄（`api/accounts.ts:43-48`）。
6. 代码格式统一由 **Prettier** 负责（`frontend/.prettierrc`：`printWidth=160`、双引号、分号、
   `trailingComma=all`、LF；`eslint.config.js` 末尾接 `eslint-config-prettier/flat`）。
   提交前跑 `cd frontend && npm run format:check`；需要改写用 `npm run format`。
   `.prettierignore` 只排除生成文件、构建产物与锁文件，不为业务源码保留例外。
   `npm audit` 当前为 0（`npm audit --omit=dev` 也为 0），CI 权威执行 frontend `npm audit` 与
   root lockfile `npm audit --package-lock-only`（目标 0）；工具链基线为 Node >=22.12、
   Vite 8 / Vitest 5 / vue-tsc 3 / plugin-vue 6。`package.json` 的 `overrides` 将
   `js-beautify` 的 `editorconfig`/`glob` 临时提到已修复版本，待上游放宽依赖后可移除；
   不得用 `npm audit fix --force` 盲目升级。

### 4. 错误处理与用户反馈

1. **API 层抛 `Error`**，消息模板 `API <path> -> <status>: <detail 前 200/300 字>`；
   FastAPI 字符串 `detail` 优先直出，数组 `detail` 保留原文交页面翻译
   （`api/accounts.ts:38-50`、`api/strategies.ts:83-93`）。
2. **store 记错误不吞**：`error.value = e instanceof Error ? e.message : String(e)` + 独立
   `status`（`stores/account.ts:109-115`）；页面必须渲染并提供重试——失败时同时标注
   「可能是上次成功数据」（`features/trading-desk/TradingDeskView.vue:110-118` 带「重试」按钮）。
3. 写操作成功用 `useMessage().success()`（依赖 `App.vue:72-73` 的 `NMessageProvider`）；
   表单/页面级失败用 `n-alert`（`views/LoginView.vue:35`、`components/OrderPanel.vue:184`、
   `features/strategy/StrategiesView.vue:349-351`）。`n-alert` 是可关闭的持久提示，不设自动消失。
4. **已知现状（勿当范例）**：登录/改密/下单失败直接展示 `API /login -> 401: {...}` 原文且持久
   （F-34）；项目**没有统一错误映射层**，只有 `AccountsView.vue:21-41` 对 422 字段错误做中文
   翻译。新代码至少做到：面向用户的中文文案 + 下一步动作，API 原文只作调试信息。
5. 弹窗内写操作失败时，错误必须渲染在弹窗内；页面级 `n-alert` 会被遮罩挡住
   （F-30：`features/protection/ProtectiveOrdersPanel.vue:695-700`、`features/backtest/BacktestView.vue:603`、
   `features/users/UsersView.vue:215`）。
6. 用户可见文案门禁：`python3 scripts/quality/ui_copy.py check --scope frontend`
   （已接入 `bash scripts/quality/ratchet.sh frontend`）。扫描 `.vue` `<template>` 文本/静态属性与
   `.ts`/`.vue` `<script>` 中文串中的 P0 禁用词及裸 `PLAN/IR/CODE`；口径见
   `docs/agents/product.md`「用户可见文案规范」，命中即失败。
7. **后端稳定错误码映射必须与实现同步**：`errorText`/交易保护错误表只列后端实际抛出的 `code`，改名或删除时同批清理死映射并补单测；不要凭界面文案猜 code（例如实际是 `ORDER_DAY_BLOCKED`/`DUPLICATE_ORDER_BLOCKED`，不是 `ORDER_DAILY_LIMIT_BLOCKED`）。错误要给出可读中文与下一步，不显示原始日志/堆栈；批量撤单 `order_ids` 空数组、guard 稳定码、LIVE 仅新开仓阻断等语义要与后端契约一致。
8. **合约主数据与柜台拒单新码要同步映射**：`CONTRACT_NOT_LISTED`/`CONTRACT_NOT_YET_LISTED`/`CONTRACT_EXPIRED`/`CONTRACT_NOT_TRADING`/`CONTRACT_MASTER_UNAVAILABLE`/`LIMIT_PRICE_OUT_OF_BOUNDS`/`CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS`/`CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS`/`CONTRACT_OPEN_LIMIT_EXCEEDED` 与 `BROKER_REJECTED` 都必须在 `tradeGuard/view.ts` 的标题/下一步/风险回退中可读；`BROKER_REJECTED` 由真实柜台拒单经 `trade.order.status`（`status=REJECTED`，`error_code/code/result_code` 可能为 `BROKER_REJECTED`）进入全局 Notifier + 下单面板，不能只显示通用“拒单”。柜台原始原因可能为空，文案须给通用下一步（核对限价/交易时段/资金/持仓）。人工单 outbox 过期回执 `ORDER_EXPIRED`（`status=REJECTED`、`outbox_status=EXPIRED`）也按手工单异步拒绝链展示，`orderStatusNotice.ts` 标题/下一步用“报单已过期，未送达交易出口/确认会话恢复后重新下单”，并清除成功提示；后端仅在确认 `orders` 无对应订单行时才发布该回执（已有订单/ACK 丢失场景不误发），策略/F-10/撤单不得误弹。新码 `CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS`（开仓单笔超限，422）与 `CONTRACT_OPEN_LIMIT_EXCEEDED`（当日累计开仓超限，409）仅对 `offset=OPEN` 生效，平仓/减仓/撤单不拦；标题/下一步/风险回退均已映射。柜台拒单原文在进入前端前已清洗（去 ANSI/控制字符、折叠空白、≤300），`msg` 里保留 ErrorID/可读前缀；前端仍按 `msg` 过滤堆栈并截断（`MAX_MESSAGE_LEN=120`），空原因保留通用下一步。
9. **保护单 `executed_order_id` 展示契约（2026-12-31）**：`api/protective_orders.ts` 的 `executed_order_id` 只透传后端字段；语义是真实 `orders.order_id`（首个已成交；无成交则首个已提交），不是 `signal_id`。多轮追价/分批订单按 `orders.signal_id='protective-{protective_id}'` 查询。当前 UI 未展示该字段（见 `docs/features/protective-orders.md`）；若后续展示/跳转订单，必须按真实订单 ID 查询，禁止把 `signal_id` 当订单号；历史行可能为旧 signal 值，不做回填。

### 5. 测试规范

1. 单测：`npm test` = `vitest run`，jsdom 环境，只收 `tests/**/*.spec.ts`、排除
   `tests/e2e/**`（`vite.config.ts:19-23`）。覆盖纯函数与 store；现有用例用
   `vi.stubGlobal("fetch")`、FakeEventSource，不启动后端（`tests/auth.spec.ts:17-25`、
   `tests/store.spec.ts:40-50`）。
   **实现者只跑相关单测**（如 `npx vitest run tests/quote.spec.ts`），不要每次改动跑全量 Vitest；
   全量 Vitest 由批次门禁/test 收口时跑一次。
2. E2E 入口唯一：`bash scripts/test/run_e2e.sh [npx playwright test tests/e2e/<spec>.ts]`。
   **旧 `scripts/run_e2e.sh` 不存在**；脚本自动播种临时账号、启动独立 Playwright 容器并在
   结束时清理（`scripts/test/run_e2e.sh:1-59`）。实现者只跑受影响 spec，不跑全量 E2E。
3. E2E 配置固定：`testDir=./tests/e2e`、`workers=1`（共享临时账号，改密用例串行）、
   `baseURL=http://127.0.0.1:8673`、不起 `webServer`（`playwright.config.ts:5-16`）；
   凭据来自 `E2E_USERNAME/E2E_PASSWORD`，缺失时用例 `test.skip`
   （`tests/e2e/e2e_helpers.ts:8-12`）。
4. 类型检查门禁：R2 = `bash scripts/agent/test.sh r2`（vue-tsc 退出码 0）+ 指定 E2E 全绿
   （见 `docs/agents/test.md` R2）；本地最简即 `npx vue-tsc -b`，`npm run build` 已串联该步骤
   （`frontend/package.json`）。
5. E2E 用用户可见语义定位（`getByRole`/`getByPlaceholder`/`getByTestId`），`test.describe`
   用中文场景名（`tests/e2e/accounts.spec.ts:67-124`）；假数据用 `page.route` mock，
   涉及账号/交易的用例只能使用 E2E 专用假账号。

### 6. 配置、常量与格式化

1. 数字/文本展示统一从 `lib/format.ts` 取：`fmt(value, digits=2)`（千分位、`--` 兜底）、
   `fmtPct(value)`（带 `+`、两位小数）、`fmtFixed(value)`（无千分位，指标值专用）；
   涨跌色统一 `changeClass()`：正 → `text-up`（红）、负 → `text-down`（绿）、0/null →
   `text-flat`（灰）。**禁止在模板里手写涨跌三元表达式**
   （现状违例：`OrderPanel.vue:101-104`；`TimeShareChart.vue:60-61` 平盘判红，F-44）。
2. 数值/价格/时间展示加 `.num`（`tabular-nums`，防跳位，`styles/theme.css:129-132`）；
   常量集中定义在 `lib/*.ts` 并具名导出（`SNAPSHOT_STALE_MS=180_000`、`TICK_SERIES_CAP=3000`、
   `STORAGE_KEY="ats-theme"`、`CATEGORY_ORDER`），不在组件里重复字面量。
3. 新页面必须同时改两处：`router.ts` 加带 `name` 的路由，`App.vue:42-57` 的 `TITLES` 加同名
   标题；侧栏入口在 `App.vue:24-40` 的 `NAV`（结算/用户仅 admin）。当前无 catch-all/404（F-42）。
4. 页面骨架复用 `page-head / page-title / page-sub`（`features/backtest/BacktestView.vue:591-594,865-867`）
   与 `theme.css` CSS 变量（暗色默认、`data-theme` 切换、`stores/theme.ts:17-28`）。
5. **弹窗宽度陷阱**：`n-modal preset="card"` 会 teleport 到 body，scoped `.modal-card{width:…}`
   不生效（F-66，`BacktestView.vue:739,897`、`StrategiesView.vue:449,701-702`、
   `SettlementsView.vue:265,329` 实际全宽；工作台保护单 Tab（`features/protection`，
   替代原 `views/ProtectiveOrdersView.vue`）弹窗 881/908 已用内联宽度）。新弹窗宽度用
   内联 `style="width: 480px"` 或 `:style`（`UsersView.vue:289-345` 是现状可用写法）。

### 7. API 调用、刷新与竞态

1. 读多接口用 `Promise.all` 并发，避免串行瀑布（`stores/account.ts:91-96`）；确有依赖的
   （先 run 再 report/equity）允许串行（`BacktestView.vue:397-412`，注意 F-27 的失败中断风险）。
2. **账号上下文不变量**：先 `tradeAccounts.load()`；`activeId === null` 时不发任何交易类请求并
   进入 `empty`；切换账号先 `_clearData()` 再请求（`stores/account.ts:61-116`、
   `stores/trading.ts:46-79`）。账号切换广播 `window.dispatchEvent(new CustomEvent("trade-account-changed"))`
   只作通知，各页面监听后 refresh（`SymbolView.vue:200-209`、`SettlementsView.vue:154-160`）；
   一致性最终靠 store 的 epoch，不靠事件时序。`AccountsView.vue:232-234` 直渲 `is_active`
   显示「使用中」——它只是后端字段，不等于「当前用户正在使用」；admin 会混显多 owner（F-69），
   `TradeAccountView` 尚无 `owner_id`，不要在前端自行推断。
3. **异步竞态必须用 epoch**：`let _reqSeq=0; const seq=++_reqSeq; …; if (seq !== _reqSeq) return;`，
   `finally` 也只允许最新请求关 loading（`stores/account.ts:34,86,97,110,114`）。新加载逻辑用
   同一模板或 `AbortController`；**现状违例**：`SymbolView.vue:187-194`（barsHint 旧响应覆盖，
   F-84）、`BacktestView.vue:397-418`（旧任务详情覆盖，F-85）、`StrategiesView.vue:85-93`（F-23）。
4. 轮询周期是事实约定：总览交易数据 15s（`stores/account.ts:129`）、行情列表 5s
   （`MarketView.vue` 的 `pollQuotes`）、详情报价 10s（`stores/market.ts` 的 `refreshQuote`）、回测任务 2.5s
   （`BacktestView.vue:562-577`）；有 SSE 时轮询只作断线兜底。轮询/静默刷新不要每周期置
   `loading=true`（F-26 的 spinner 闪烁），用独立 refreshing 标志。**列表页 5s 轮询不是主通道**：
   SIM/无账号由 `md.quotes.batch` 实时推送；LIVE 因 batch 是 TQ 源被拒绝，5s REST（CTP）才是唯一来源。
5. **列表/详情高频帧的合并与预算（2026-11-19）**：SSE 回调只入队，不逐帧写响应式状态。
   - 列表页（`md.quotes.batch`）：后端每 200–500ms 一条全品种帧；store 按
     `BULK_TICK_FLUSH_MS=250` 合并，每帧最多 `BULK_TICK_MAX_SYMBOLS_PER_FRAME=24` 个品种，
     其余顺延下一 rAF（`MarketView` 用 IntersectionObserver `rootMargin:160px` 收集视口内卡片，
     叠加搜索命中构成优先集，rAF 合并一次写 store 优先级）；每品种按内容签名去重、分时 600 点。
     卡片模型/sparkline 用引用缓存 + `v-memo`，sparkline 独立 `SPARK_REFRESH_MS=1000` 刷新。
   - 详情页（`md.tick`/`md.bar`）：`lib/realtime_queue.ts` 合并——tick 同品种保留 ts 最新；
     bar 同 key 保留「**按 ts 去重的 final 列表** + 最新帧」，flush 先按 ts 升序应用全部 final，
     再应用 latest（连续多根 final 一根都不能丢，同 ts 只应用一次）。flush 由 rAF +
     `REALTIME_FLUSH_FALLBACK_MS=100` 兜底触发，单次预算 `REALTIME_FLUSH_MAX_ITEMS=200` 帧 /
     `REALTIME_FLUSH_BUDGET_MS=8`；超预算时**只回填未应用的 final 与末根**到下一帧，不得整
     entry 回填（会把已应用的帧再应用一遍）。
   - 路由预取（`lib/route_prefetch.ts`）：列表稳定后空闲加载 `SymbolView`（loader 由 MarketView
  注入 `import("./SymbolView.vue")`，lib 不得反向 import feature）；
     rIC `timeout=2000ms` + `setTimeout(1000ms)` 兜底。失败静默并清空缓存 promise，允许后续重试，
     总尝试 `SYMBOL_VIEW_PREFETCH_MAX_ATTEMPTS=2`（初试 + 1 次）后放弃，避免坏 chunk 风暴。
   - 卸载 guard：`MarketView` 的 `loadInstruments().then(...)` 必须检查 `_disposed`；离页后
     不得 `refreshList()` 重建 `watchQuotes`（否则 SSE 连接在离开列表后复活）。
6. SSE 用 `subscribeStream(channels, handlers)`，返回值是取消函数；组件/`stopStream()` 必须调用
   （`api/stream.ts:15-25`、`stores/account.ts:119-139`、`SymbolView.vue:200-209`）。市场 store 的两档订阅
   **不要混用**：列表页 `watchQuotes` 只订阅单频道 `md.quotes.batch`（86 品种一条连接，250ms 合并写入、
   按品种内容签名去重、分时每品种 600 点）；详情页 `watchSymbol` 订阅 `md.tick.{symbol}` + `md.bar.{symbol}`
   （分时 3000 点）。两者各自 `stop*` 重建，迟到帧靠 `seq`/`epoch` 丢弃；不要再给 86 品种分别订阅 `md.tick`。
   **历史约束（F-78 已修，B-012 运行态 PASS）**：早期前端订阅物理频道名（带 `autotrade:` 前缀）导致
   tick/成交/订单/信号收不到；现由后端映射逻辑频道名，前端订阅不带前缀。SSE **仍不能作为权限边界或
   唯一数据源**（后端按白名单校验频道，但不按 owner/account 过滤），页面必须保留 REST 轮询/刷新兜底；
   改 SSE 后需复测夜盘分时（F-72）。
7. **行情来源不混排（F-80-C2）/收盘状态（2026-11-17）**：行情响应带 `source`/`quality`/`environment`，前端按源整块渲染，
   **禁止用 TQ tick/价格覆盖 CTP 主报价**；`quality=unavailable/stale/research_only` 时价格区显示
   `--` + 原因，不显示 TQ 价冒充 CTP；**`quality=closed`（已收盘）例外：保留最近收盘价与同源
   `pre_settlement` 涨跌幅展示，但徽标「已收盘」（灰）、`executable=false`、不得标注实时**；
   涨跌幅只读同源 `pre_settlement`（`quoteBase()` 不得回退
   `pre_close/prev_close/日线`）；五档按 `depth.levels` 渲染实际档数、不用 TQ 补档；LIVE
   `quality!=executable` 时禁用开仓（后端仍强制校验）。`closed` 与 `unavailable/stale/research_only`
   一样是锁定质量：残留 executable tick 不得把它抬回实时，跨源 tick 整条拒绝。徽标用 `QuoteSourceBadge`
   （`CTP 实盘`/`TQ 仿真`/`TQ 研究`/`已收盘`/`行情不可用`/`已过期`）。口径见 `system-trading.md`。
   品种详情打开时前端每 30s 调 `POST /api/market/ctp/manual-view` 续租（后端 TTL 60s），离开/切品种/切账号停止续租。
8. **day forming `partial` 合并（2026-11-17）**：后端 day 缺窗口首根时 SSE/REST 行带 `partial=true, final=false`，
   表示 `open/high/low/volume` 可能失真。前端 `lib/realtime_bar.ts` 规则：
   - `partial` 行**只更新 `close`**，不得覆盖 REST 已加载的完整 OHLCV（REST 从本地完整 1m 聚合，SSE 启动 seed 可能缺首根）；
   - `partial` 无论 `final` 字段如何都**不得登记 `finalized`**，也不得覆盖已定稿行；
   - REST 同 ts 为 partial 而 SSE 同 ts 已完整时，以 SSE 为准（`bars` 重载不能把正确日 K 回退成 partial 值）；
   - 日线末根 partial 时详情页显示「日线数据不完整」warning tag（`data-testid="bar-partial-hint"`），完整 day final/官方日线到达后消失。
   **13:30 日盘补验 PENDING**：真实盘中验证 partial→完整 final 转换、close 跳动但不污染 OHLCV、tag 消失。
9. **K 线窗口化与历史分页（2026-12-13 更新）**：详情页 `KLineChart.vue` 只持有可视窗口——
   初始 `KLINE_WINDOW_BARS=1000`；本地切片页 `KLINE_WINDOW_PAGE=500`；无外部分页源（回测/抽屉）时
   `KLINE_WINDOW_MAX=2000` 封顶；详情页传 `loadOlder` 时本地耗尽后按 `KLINE_WINDOW_HISTORY_PAGE=2000`
   向 store 继续拉更早历史，直到后端 `has_more=false`，窗口安全上限 `KLINE_WINDOW_HISTORY_MAX=300_000`
   （覆盖 1m 全历史）。窗口计算/二分定位在 `lib/kline_window.ts`、`lib/bar_lookup.ts`。
   - **分页契约**：`GET /api/market/bars` 的 `before` 是**严格小于**的上界（naive 本地时间，后端拒绝带时区），
     响应 `has_more` 表示该页之前仍有更早 bar；`market.loadOlderBars(symbol, interval, beforeTs, limit=2000)`
     负责调用、去重前置、维护每 key `hasMore`，同 key 在途保护 + 序号丢弃旧响应；`releaseSymbol` 清理
     `hasMore`/在途。`loadBars` 首屏仍只拉尾部 `BARS_PER_KEY_CAP=20_000`，不得首屏拉全历史。
   - **store 内存**：向前分页可超过 20k（硬上限 `BARS_PER_KEY_HARD_CAP=300_000`，只防失控）；
     `loadBars` 尾部重载必须保留已加载的更早历史（`mergeLoadedHistory`），SSE 末根追加不得把历史裁回 20k。
   - **窗口不跳尾**：store 前置历史导致 `props.bars` 头部新增（`prev` 成为 `next` 后缀）时，只平移
     `_winStart/_winEnd`，不得 `resetData` 跳回尾部；forward 页若已前插到图表则 `headInWindow` 保持索引 0。
   - **末根增量**：forming/final 只走 `subscribeBar`（同 ts 替换/更大 ts 追加），不 `resetData`，保留缩放/滚动；
     只有切周期、换品种、REST 重载、focus 越界才重置窗口。
   - **其他周期不失效**：store 的 `bars.value[key]` 必须按 key 原地写（不要 `bars.value = {...}`），
     否则其他周期的 `md.bar` 会让当前图的 computed 全部重算。
   - 指标/成交标记/持仓线只算窗口内；成交标记对齐用二分、`SymbolView` 只传最近 `KLINE_WINDOW_MAX` 根；
     标记按 `markerSignature` 内容去重，避免每秒新数组重绘 overlay。
   - 列表页：卡片模型/sparkline 引用缓存 + `v-memo`，首屏骨架屏，**已有数据时刷新不得遮罩列表**
     （`n-spin` 会给内容加 `pointer-events:none`，已移除）；批帧预算（250ms / 24 品种 / 1s 走势）见 §7.5。
    - **已知一般项**：迟到 final 落在非末根时，窗口数组/指标会更新但 klinecharts 无历史根增量 API、不 `resetData`，
      canvas 历史根可能短暂与指标不一致，直到下次全量重载。登记 `backlog.md §2 P2-14`，不要为此改成每帧 `resetData`。
10. **轮询状态随 `activeId`/owner 作用域重置**：`TradeGuardBar` 类按账号轮询的组件不能只 `watch(visible)`；`visible` 在 A→B 时仍为 true，会短暂显示“B 账号名 + A 状态/旧未读”。必须同时 watch `[activeId, () => ownerScope.viewingOther]`，同步清空 status/error/弹层/`_seenIds`/`_baselineDone`/未读徽标并重新加载；旧响应按请求序号 + 账号双重丢弃。风险事件按 id 去重，首次基线只进徽标不 toast，新事件才 toast+徽标。**已读状态以服务端 `recent_risk_events[].acknowledged` 为唯一权威**：“全部标为已读”调用 `POST /api/trade-guard/ack`（`account_id` + `event_ids`），仅成功才移除本次 acked 的本地未读，失败弹层内报错并保留未读；成功后用强制 status 刷新递增请求序号，丢弃 ack 前的在途旧响应，避免旧 `acknowledged=false` 回弹或误清 ack 期间新到事件。刷新/切号/新会话保持已读，只有之后新产生且未确认的事件才再次未读。不要用本地清空/`localStorage` 冒充已读；对旧响应没有 `acknowledged` 时才走回退基线。
11. **批量撤单的提交/范围语义**：确认框必须显示实际笔数与筛选范围；已应用合约筛选时“撤全部”只传 `contract`，未筛选才撤账号全部；显式 `order_ids` 只取当前页勾选，绝不能发送空数组；`202`/`accepted` 只表示“已提交等待柜台确认”，不能当已撤销。批量成功后账号可能被后端切到 `SUSPEND_OPEN`（不自动恢复），确认框/提示必须告知用户到顶栏“交易保护”恢复；readOnly/无账号隐藏选择与禁用批量按钮。
12. `NModal preset="dialog"` 的 `@positive-click` 在 async 完成后默认自动关闭；需要失败时保持弹窗（批量撤单/设置保存）时，处理函数必须显式 `return false` 或等价阻止自动关闭，并在弹窗内展示错误。
13. **手工开仓的异步拒单必须有全局回显**：开仓 API 200 只表示入队；行情/权限/执行期 guard 等会在 `trade_gateway` 异步拒绝并发布 `trade.order.status`（`instance_id=manual`、`status=ERROR` 或 `REJECTED`、`signal_id`、`error_code`/`code`/`result_code`、`msg`/`error`、`contract`、`account_id`）。Notifier 对当前 active 账号只保留**一条**状态订阅（挂载/切号建立、owner 只读/注销/卸载关闭），并维护覆盖 outbox 有效期（手工单默认 TTL 60s）的手工单拒绝缓冲/观察窗（当前 180s），既覆盖 SSE 早于 HTTP 响应/订阅的竞态，也保证 60s 到期才发布的 `ORDER_EXPIRED` 回执到达时 pending 尚未被清理；后端调大 `outbox_manual_ttl_seconds` 时必须同步调大前端观察窗（保持明显大于 TTL + 投递调度余量），否则到期回执会被当作“无 pending”的缓冲忽略；手工开仓成功拿到 `signal_id` 后派发提交事件，匹配缓冲或后续到达的当前单/账号 `ERROR|REJECTED` 时 toast，并让下单面板清除“已提交”成功提示、展示同一可读错误；同一单同错误码去重，FILLED/CANCELLED/错误/超时/切号/owner 只读/卸载清理。不要为每个待处理单新建 EventSource。策略单与 F-10 平仓走各自链路，不得误弹。错误码回退顺序 `error_code→code→result_code`；`QUOTE_UNAVAILABLE` 等须显示原因、错误码和下一步，过滤堆栈/原始日志。

### 8. 回测与参数扫描（当前事实，2026-12-10 收口）

1. **只使用策略最新版本**：新建回测与参数扫描都以策略 `current_version` 为准（缺失时取最大可运行版本），不提供历史版本选择，也不把历史任务绑定的版本当作扫描对象。
2. **扫描参数动态生成**：字段来自最新版本 `params_schema` 中 `type=int` 的项（`features/backtest/scan.ts`），基础参数与网格共用；`0`/负数是否合法只看字段 `min/max`，不要写死 fast/slow/atr 或“正整数”规则；float/bool/string/enum 不进入扫描。
3. **扫描入口按最新版本判定**：仅当策略最新版本为 `CODE` 且 runnable 时，admin 才看到入口（IR/历史只读版本不可扫描）；前端隐藏入口，后端仍以 403/422 兜底。
4. **同步请求、worker 执行**：`POST /api/backtest/scan` 仍同步等待结果，但 API 只投递队列，实际由 `backtest_worker` 在 bwrap 沙箱执行（`scan_dispatch.py` → `run_sandboxed_scan`）；前端取消只停止等待，不保证后端停止。
5. **E2E 沙箱**：`scripts/test/run_e2e.sh` 会启动 `backtest_worker_e2e` 提供 CODE 沙箱；缺少该服务时回测/扫描任务会一直 PENDING，不是前端轮询问题。

## klinecharts v10（踩坑定论，勿回退）

- 悬停 OHLC 对齐：官方 `chart.convertFromPixel([{x,y}])` 取 dataIndex
  - ❌ mousemove 坐标手工换算（系统性偏一根）
  - ❌ 订阅 `onCrosshairChange` 取 dataIndex（v10 只传 `{x,y,paneId}`）
- 分时图 x 轴 = 交易分钟坐标（`lib/trading_sessions.ts` 的 `sessionLayout/toTradingMinute`）：
  时段首尾相接不留缺口、间距按实际交易时长比例；刻度只标时段起点 + 收盘
  - ❌ 不要用 ECharts `type:"time"` 轴（夜盘到 09:00 的真实 12 小时会拉长间隔）
- 列表迷你走势与详情分时同源：后端 `today_closes` 按交易日取（含前一自然日夜盘）
  - ❌ 不要按自然日零点截取（漏夜盘）
- K 线持仓线：用内置 `simpleTag` 或初始化/数据变化时重绘的自定义 overlay
  （勿用 `timestamp=-Infinity` 的一次性 overlay，初始化后不会重绘）
- K 线数据装载：`getBars` 首次只给尾部窗口，`type:"forward"` 分页；`subscribeBar` 只推末根
  - ❌ 把 store 全历史（20k）每次映射成 `KLineData` 交给 klinecharts（卡顿主因）
  - ❌ 每次 `props.bars` 变化 `resetData`（丢缩放/滚动，且抵消末根增量）
  - ❌ 用 `bars.value = {...bars.value, [key]: ...}` 更新 store（其他周期也会重算当前图）
- 下单面板用真实 contract（行情 contract 已去交易所前缀），否则非 `2701` 合约平仓按钮失效

## 图表验证方式

- 图表类改动用真实 Chromium + 真实数据验证：`convertToPixel` 定位第 N 根后移动鼠标检查返回索引
- 视觉/布局验收标准由 ui 角色产出，实现后交 test/ui 逐条核对

## 改造纪律（2026-11-07）

- 改功能/修 bug 必须在同一变更内删除被替换的旧组件、store、API 封装、类型、测试、import；禁止新旧并行或注释保留。
- 兼容层必须经用户/产品批准，注明移除条件与期限；无批准不保留旧路径。
- 提交前 `npx vue-tsc -b` 与 `cd frontend && npm run quality`；`knip` 已接入 quality/CI（`src/features/*/index.ts` 为公开出口，其余无用导出/依赖需清理，不得用宽泛 ignore 掩盖死代码）。
- reviewer 检查旧组件/旧 store/旧 API/旧路由是否删除；新增抽象前先确认现有实现不能直接修改。

- 写表单的 `submit()` 必须有 in-flight guard 和 valid 复核；按钮 `:disabled` 不能阻止确认框 `@keyup.enter` 直接调用提交（F-107）。

- 修复交付必须带定向回归/E2E 或截图证据；关闭账本更新前不宣告完成。

## 重复块处理准则（2026-12-13）

- jscpd 的 `clones`/`duplicated_lines` 是冻结债，不是必须清零的 lint 错误；基线只减不增。
- **优先**：`frontend/src` 生产组件/API/类型中 >=30 行、近期有改动、影响交互/数据口径的重复。
- **低优先**：`frontend/tests` 的 mock/fixture/setup、截图/soak 骨架、稳定 CSS；先抽 helper，不按行数硬拆。
- **不做**：为了降 clone 改变 DOM/testid/交互/类型契约，或引入 `any`/`eslint-disable`；不得 ignore/exclude。
- 判断顺序：生产 vs tests → 重复行数 → 近期 churn → 重构风险。
- 新增重复块必须被 `duplication.py check` 拦截；降低后由 `baseline --update` 收紧。

## 重复劳动预警

> 2026-11-07 轻量整理：可检验规则已固化到正文「编码约定/巡检清单/视觉规范」；本表只保留尚未固化的案例，已固化条目保留作历史证据，不再作为唯一依据。

| 可能重复做的事 | 结论/别再试 | 日期 |
|---|---|---|
| 又去改前端悬停价格错位 | 已用 convertFromPixel 修好并验证，勿改回手工换算 | — |
| 手工搭 Windows Playwright | 已容器化 `scripts/test/run_e2e.sh`（自动临时账号），勿再搭 | — |
| frontend 容器访问 Vite 403 | Host 校验所致；E2E 走独立 e2e 容器，Vite 已允许 frontend Host | — |
| 无 activeId 时省略 `account_id` | 后端缺省是"本人全部账号"，admin 是全部账号；无 `activeId` 时必须显式禁用交易请求或走空态 | 2026-11-04 |
| 在工作台（`features/trading-desk/TradingDeskView.vue`；原总览 `views/HomeView.vue` 现由它取代）用前端行情自算持仓浮盈/保证金并当权威 | 后端 `summary`/柜台 `PositionProfit`/`CurrMargin` 才是权威；自算还必须同步刷新行情 | 2026-11-04 |
| 切换账号只 dispatch 事件、等各页面自己 refresh | 旧 store 不清空 + 无请求序号会产生"新账号名 + 旧数据"和旧响应覆盖；必须先清空/loading + 请求 epoch 丢弃旧响应 | 2026-11-04 |
| 以为存在独立 `/orders`、`/trades` 页面 | 订单/成交列表现为工作台 `/dashboard` Tab，从未有独立页面 | 2026-11-04（2026-12 更新口径） |
| 以为 `trade.fill` 能覆盖外部终端成交 | 不会；`_match_order` 找不到本地订单直接丢弃，只能依赖柜台快照/对账查询 | 2026-11-04 |
| 用本地 positions 拦截平仓 | 可平量只用于展示；仅 `positionSource=BROKER` 且无错误时可禁用/截断，LOCAL/失败允许提交并展示后端 409 | 2026-11-07 |
| E2E seed 直接用真实账号 | 只用 E2E 专用假账号；seed 后恢复原激活账号，清理先交易数据后用户 | 2026-11-05 |
| E2E 假 user_id 超 12 字节 | CTP 限制 `user_id ≤12`（UTF-8，且同时作 InvestorID）；统一用 `uniqueUserId()` 并断言字节数 | 2026-11-08 |
| 账号 E2E 保存后立刻查列表 | 点击保存后先等卡片可见再 `listAccounts`；否则 admin 环境纠正等用例会 flaky | 2026-11-08 |
| admin 的 activeId 取第一个 is_active | 可能是其他 owner 账号；需后端提供当前用户 id/激活账号 | 2026-11-05 |
| 继续找 `scripts/run_e2e.sh` | 入口是 `scripts/test/run_e2e.sh`；旧路径不存在，别再按旧路径跑或改文档引用 | 2026-11-06 |
| 用 scoped `.modal-card` 控制 `n-modal` 宽度 | `preset="card"` teleport 后 scoped 样式不生效，弹窗实际全宽（F-66）；宽度用内联 `style`/`:style` | 2026-11-06 |
| 把登录/下单失败改成 `message` 自动消失，或继续回显 API 原文 | 现有登录/下单/改密是持久 `n-alert`；项目无统一错误映射（F-34）。文案须面向用户，API 原文只作调试 | 2026-11-06 |
| 用 `is_active` 表示「当前用户正在使用」 | 前端直渲后端字段，admin 会混显多 owner 的 active（F-69）；需 owner 视角字段，不要自行加前端推断 | 2026-11-06 |
| 以为行情列表还要 5s 轮询为主 / 给 86 品种各订阅 `md.tick` | 列表只订阅 `md.quotes.batch` 单频道（250ms 合并、内容去重）；5s REST 只是兜底，LIVE 下才是唯一来源（batch 是 TQ 源被拒） | 2026-11-18 |
| 详情页 K 线卡顿就去换图表库/加虚拟滚动 | 先做窗口化：初始 1000、滚到最左再分页，全历史留 store；末根走 `subscribeBar`，只有切周期/换品种/REST 重载才 `resetData`；store 按 key 原地写 | 2026-11-18 |
| 用户向左拉历史到 2000 根/12 月初就停，或首屏一次拉全历史 | 详情页必须传 `loadOlder` → `market.loadOlderBars` 按 `before` 分页直到 `has_more=false`；首屏仍只拉 20k；store 前置历史时只平移窗口索引，不 `resetData` 跳尾；无 loadOlder（回测）才沿用本地 2000 上限 | 2026-12-13 |
| 成交 `ts` 是 UTC aware 却直接去掉时区后缀展示 | 中国区会早 8 小时；`trade.ts` 必须按项目时区 Asia/Shanghai 格式化，K 线 bar 的 naive ts 才原样展示。不要把 UTC 历史数据改成“本地时间”，显示层修即可 | 2026-12-13 |
| K 线定位只按“成交次日”拉 `before`，或只取尾部页 | 大周期会把目标压到页尾，成交后的 K 线几乎不可见；改用 `/api/market/bars?around=<本地 naive 成交时间>`，后端按 bar 序号居中返回，前端再用 `focusTs` 定位 | 2026-12-13 |
| 非交易时段/柜台断线时把本地策略日切当账户总权益 | 只有柜台 `Balance` 才是账户权益；`DailyPnl` 是策略切片，不是账户资金。无柜台资金快照时前端显示 `--` 和「柜台资金不可用」，不要用 200000 等初始/日切值冒充；后端优先用长 TTL 的最后已知柜台资金，其次用最近结算单资金，均标注历史快照；不要在非交易时段隐藏为 --，也不要用初始/日切资金冒充 | 2026-12-13 |
| 在 `NDrawer` 内嵌 `NModal` 时动态改 `NDrawer` 的 `trap-focus` 解决焦点冲突 | `trap-focus` 变化会重建抽屉内容，内部 `TradeDetailModal` 以 `show=true` 重新挂载；若加载 watch 非 immediate 就停在空白弹窗（只有标题/关闭，无请求）。不要用动态 `trap-focus`；详情加载 watch 加 `immediate: true` 兜底。工作台 K 线抽屉固定 `trap-focus=false`，详情 Modal 移到抽屉 DOM 外，由 NModal 单独管理焦点，并在 `NDrawerContent` 手动 `@keydown.esc` 保留 Esc 关闭；详情 loading 用普通 CSS spinner，不用 NSpin 的 SVG SMIL（部分 Chrome/GPU 下动画会看起来停住） | 2026-12-13 |
| 修 SSE 前依赖 tick/成交实时链路 | F-78 已修：后端把物理频道映射为逻辑名，前端订阅不带 `autotrade:` 前缀；不要再按旧前缀问题排查。SSE 仍不可作权限边界（不按 owner/account 过滤），必须 REST 兜底 | 2026-11-06（2026-11-18 更新） |
| 图表/回测异步加载不加请求序号 | 已出现旧响应覆盖新选择（barsHint/回测详情，F-84/F-85）；新逻辑用 epoch 或 `AbortController` | 2026-11-06 |
| 详情页 bar 合并只保留一个 final 槽位 | 一轮 flush 前可能连续定稿多根；final 必须按 ts 去重存列表，flush 先应用全部 final（升序）再 latest；预算超限只回填未应用帧 | 2026-11-19 |
| 预取失败后把 promise 永久留在缓存 | chunk 在发布瞬间 404 很常见；失败要清空 promise 允许重试（初试 + 1 次封顶），否则本会话永不加载详情页 | 2026-11-19 |
| 页面卸载后 `loadInstruments().then(refreshList)` 仍建 SSE | await 返回时页面可能已卸载；必须加 `_disposed` guard，否则 `watchQuotes` 在离页后复活 | 2026-11-19 |
| 扫描 UI 再写死 fast/slow/atr 或“正整数” | 扫描参数必须从策略最新版本 `params_schema` 动态生成（仅 `int`），`0`/负数按字段 `min/max` 判定；入口按最新版本 CODE 判定，请求同步但后端由 worker 执行 | 2026-12-10 |
