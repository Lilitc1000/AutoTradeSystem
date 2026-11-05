# frontend 角色知识 · AutoTradeSystem

> 主 agent 派发前端任务时必读本文。页面设计方案与视觉验收标准由 ui 角色产出
> （见 docs/agents/ui.md：页面清单、设计语言），实现按派发指令附带的方案执行。

## 技术栈与结构

- Vue 3 + Vite + Naive UI；图表 klinecharts v10（`frontend/src/components/KLineChart.vue`）；端口 8673
- 结构：`frontend/src/components/`（KLineChart.vue 等）+ `views/`（Dashboard/Market/Symbol/
  Strategies/Backtest/Accounts/Settlements/ProtectiveOrders/Users/Login/Setup）+ `lib/` + `tests/`
- 复用现有主题与组件体系，不引入新 UI 库；视觉一致性对照 docs/agents/ui.md 设计语言

## 必守约定

- 改完必须 `npx vue-tsc -b`（package.json `type: module`，临时脚本用 `.cjs`）
- E2E 容器化：`bash scripts/run_e2e.sh npx playwright test tests/e2e/<spec>.ts`；
  **不要**在 frontend 容器装 Chromium（重建即丢、污染开发容器）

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
- 下单面板用真实 contract（行情 contract 已去交易所前缀），否则非 `2701` 合约平仓按钮失效

## 图表验证方式

- 图表类改动用真实 Chromium + 真实数据验证：`convertToPixel` 定位第 N 根后移动鼠标检查返回索引
- 视觉/布局验收标准由 ui 角色产出，实现后交 test/ui 逐条核对

## 重复劳动预警

| 可能重复做的事 | 结论/别再试 | 日期 |
|---|---|---|
| 又去改前端悬停价格错位 | 已用 convertFromPixel 修好并验证，勿改回手工换算 | — |
| 手工搭 Windows Playwright | 已容器化 `run_e2e.sh`（自动临时账号），勿再搭 | — |
| frontend 容器访问 Vite 403 | Host 校验所致；E2E 走独立 e2e 容器，Vite 已允许 frontend Host | — |
| 无 activeId 时省略 `account_id` | 后端缺省是"本人全部账号"，admin 是全部账号；无 `activeId` 时必须显式禁用交易请求或走空态 | 2026-11-04 |
| 在 HomeView 用前端行情自算持仓浮盈/保证金并当权威 | 后端 `summary`/柜台 `PositionProfit`/`CurrMargin` 才是权威；自算还必须同步刷新行情 | 2026-11-04 |
| 切换账号只 dispatch 事件、等各页面自己 refresh | 旧 store 不清空 + 无请求序号会产生"新账号名 + 旧数据"和旧响应覆盖；必须先清空/loading + 请求 epoch 丢弃旧响应 | 2026-11-04 |
| 以为 HomeView 渲染了 `account.error` | 没有；`Promise.all` 任一失败会静默保留旧数据或空表 | 2026-11-04 |
| 以为存在 `/orders`、`/trades` 页面 | 只有总览 `recentFeed` 摘要，订单/成交列表页从未实现 | 2026-11-04 |
| 以为 `trade.fill` 能覆盖外部终端成交 | 不会；`_match_order` 找不到本地订单直接丢弃，只能依赖柜台快照/对账查询 | 2026-11-04 |
| 用本地 positions 拦截平仓 | 可平量以后端 broker positions 为准；平仓 409 原样展示 | 2026-11-05 |
| E2E seed 直接用真实账号 | 只用 E2E 专用假账号；seed 后恢复原激活账号，清理先交易数据后用户 | 2026-11-05 |
| admin 的 activeId 取第一个 is_active | 可能是其他 owner 账号；需后端提供当前用户 id/激活账号 | 2026-11-05 |
