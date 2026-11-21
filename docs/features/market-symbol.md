# 行情详情页（/market/:symbol）功能基线

> **需求状态以 `docs/features/requirements/current.md`（`v2 FROZEN 2026-11-14`）为准**
> （相关条目：R-16/R-20/R-21 等）。本文只描述当前行为与证据，不标需求 DONE/PARTIAL；历史验收记录见 git。
>
> 当前代码事实（2026-11-13）：平仓为异步任务（`POST /api/trading/close-tasks` 返回 202）；
> 平仓按实际持仓合约、不显示可平量数字；F-80-C2 行情分源/不混源展示已提交 `4dfdb60`。
> **2026-11-18 增补（已提交 `567650a`/`79b2181`）**：打开详情经 `POST /api/market/ctp/manual-view` 动态订阅 CTP（默认 TTL 60s、前端 30s 续租、无固定 `rb2701` bootstrap），离开/切品种自然过期；快照 `closed` 收盘质量可展示不可执行；8 周期（1m/3m/5m/15m/30m/60m/4h/day）末根实时更新，day 缺首根时 REST/SSE `partial=true/final=false` 只展示、前端只更新 close 并显示「日线数据不完整」。真实证据 `20261117/{night-remaining,day-open,day-partial-page,day-partial-final}`；**CTP 订阅/退订真实协议路径已实测成功（`20261119/f80c-1635`：16:40:16 subscribe `error_id=0`、16:47:12 unsubscribe `error_id=0`，Redis `state=unsubscribed`、`want` 清空、无失败日志、未产生测试委托）**。
>
> **2026-11-20 显示修复（已提交 `227ab1d`/`9266aee`）**：SIM 详情在 `prev=TQ` 时拒绝 CTP tick 覆盖 TQ 价格；
> 分时 tick 按分钟聚合（同分钟更新末点、新分钟 append）、tooltip 按 series 去重、hover 80ms；
> 分时/K 线卡片 flex 填满并与右栏等高（消除副图/卡片底部空白、图表卡与下单卡不齐）；
> 列表 Sparkline/`today_ts` 按当前交易日过滤并跨日重拉（走势不再回折/叠加旧交易日）。
> 真实 lane 长稳：`20261120/keepalive-soak-real` 与 `20261120/worker-soak-real` 均 PASS
> （KLine 身份稳定、canvas 新建 Δ0、详情静置 5min 无持续增长、隐藏冻结/恢复补报价）；
> 真实行情 lane `market_quotes` 5 passed。
>
> **2026-11-18 K 线窗口化（已提交 `4a530e5`）**：详情页图表不再把 store 全历史（单 key 最多 20k 根）一次性交给 klinecharts。
> 初始只装载尾部 **1500** 根；用户滚到最左时按 **750** 根/页向前分页，最多持有 **3000** 根（到上限后不再声明还有更早）；
> 全历史仍留在 `market` store，早于窗口的成交标记不画。实时 forming/final 只通过 `subscribeBar`
> 更新/追加**末根**（不 resetData，保留缩放/滚动）；只有切周期、换品种、REST 重载或 focus 越界才重置窗口。
> store 的 `bars[key]` 改为按 key 原地写，其他周期/品种的 `md.bar` 不会让当前图 computed 失效重算。
> **真实夜盘证据（`20261118/night-live`，2026-11-18 21:36–21:41，PASS）**：`rb` 详情 `day` 2887 根/25ms、`1m` 20000 根/98ms；
> 图表 `windowBars=1500`、`windowStart=1387`；末根 10s 内 `.ohlc-row` 出现 2 个不同值（同期 `md.bar.rb` 64 帧/13s、`md.tick.rb` 25 帧/13s，真实 forming `final:false`）；
> 切 5m 1819ms（`windowBars=1501` 含实时末根、0 次长任务）；返回列表 119ms（1 次 83ms 长任务）。

## 功能描述

`/market/:symbol` 是单个品种的交易工作台：上方是行情头部，中部是分时/K 线图（K 线可叠加当前品种持仓成本线），右侧是五档盘口与下单面板。页面本身不提供订单列表或撤单入口；操作区只有三键：买开、卖开、平仓，均通过 `OrderPanel` 提交。平仓方向不由按钮固定，而是按当前平仓合约的实际持仓解析：仅多单自动平多、仅空单自动平空、多空双边时需在该合约上显式选择平多/平空、无仓禁用。开仓同步走统一交易出口，平仓创建后台任务（202）。

**数据来源**

- 品种元数据：`GET /api/market/instruments`（注册表 + 日线 Parquet），取名称、交易所、乘数、最小变动价位、保证金率、昨收。
- 实时行情：`GET /api/market/quote?symbol=` 经 `QuoteSnapshotReader` 按账号环境选源：SIM/研究读 TQ `md:last:{symbol}`，LIVE 只读当前 active 账号的 `md:ctp:last:{account_id}:{contract}`；响应带 `source/quality/environment/account_id`。LIVE 无 CTP 时显式 `quote_unavailable`，价格/涨跌幅显示 `--`，不回退 TQ/日线。前端同时订阅 `/api/stream?channels=md.tick.{symbol}`（payload 带 `source`），并每 10s 轮询快照；同源才续接，不同源整块切换。
- K 线/分时：`GET /api/market/bars?symbol=&interval=&limit=`；`day` 读日线 Parquet，分钟周期优先读对应周期 Parquet，缺失时用 5m 重采样；页面额外加载 1m 作为分时回退数据。分时按交易日归属（夜盘归下一交易日）。**day forming（2026-11-17）**：当日尚未有官方 day 行时，REST 从 1m 聚合返回 `final=false` 的 forming 行；缺窗口首根（夜盘 21:00/日盘首根）时额外 `partial=true`，表示 `open/high/low/volume` 可能失真，只供展示；官方 day 行到达后以官方为准，历史行/其他周期 `partial=false`。
- K 线渲染窗口：`KLineChart.vue` 只从 store 取尾部 1500 根（`lib/kline_window.ts`），滚动到最左按 750 根/页前插、上限 3000；顶部指标值/成交标记/持仓线只算窗口内。实时 `md.bar.{symbol}` 由 `subscribeBar` 只更新末根或追加一根，不重置视窗；切周期/换品种/REST 重载/focus 越界才 `resetData`。成交标记对齐用 `lib/bar_lookup.ts` 二分（不再逐根扫描 20k 历史），`SymbolView` 只把最近 3000 根传给标记构建。
- 持仓：`GET /api/trading/positions?account_id=<activeId>`；`source=BROKER` 时来自 Redis `trade:broker_positions:{account_id}`（trade_gateway 周期写入，TTL 180s），否则回退本地 `trades` 投影（`source=LOCAL`）。返回 `broker_ok`、`broker_checked_at`、`local_positions`、`broker_positions`；每行含后端权威 `float_pnl`/`float_pnl_source`（本页不展示浮盈，仅用于权威口径）。页面不显示可平量数字，只用持仓判断平仓可用性与合约池。
- 开仓：`POST /api/trading/orders`（`OPEN`），服务端写 `audit_log`（action=`manual_order`），再发布 Redis `trade.order` 由 trade_gateway 执行，返回 200 `accepted=true`。
- 平仓：`POST /api/trading/close-tasks`，秒回 `202` 并创建后台隐藏任务；前端确认框立即关闭，失败只 toast `{contract} 平仓失败，剩余 {n} 手`，处理中为 `{contract} 平仓处理中`；任务不自动撤单。
- 保护单：开仓时可附带 `stop_loss_price`/`take_profit_price`/`trailing_mode`；成交后由后端写入 `protective_orders`（同时设置止损+止盈时生成 OCO），在 `/protective-orders` 查看。
- 账号上下文：`GET /api/accounts`（tradeAccounts store）决定 `activeId`；无 `activeId` 时不下发交易类请求。

**页面联动**

- 从 `/market` 行情中心进入；`/dashboard` 持仓行点击进入本页（总览无行内平仓）。
- 顶栏 `AccountSwitcher` 切换账号后，页面监听 `trade-account-changed` 刷新持仓与持仓线。
- 下单成交/保护单执行结果通过 `trade.order.status`/`trade.fill` 回流；本页只显示提交结果，不在本页展示订单列表。

## 操作走查清单

| # | 操作 | 预期 | 用户判定 |
|---|---|---|---|
| 1 | 从行情中心点击品种卡片，或直接访问 `/market/rb`。 | 头部显示品种名称、交易所标签、代码、来源徽标（CTP 实盘/CTP 仿真/TQ 仿真/TQ 研究/行情不可用/已过期）；最新价、涨跌幅、今开/最高/最低/昨结算/成交量/持仓均显示；涨跌幅只按同源 `pre_settlement`，基准缺失显示 `--`；LIVE 无 CTP 时价格/涨跌幅 `--` 且开仓/保护单入口禁用，不回落 TQ。 | 🟡 已提交（F-80-C2 `4dfdb60`；mock E2E `market-source.spec.ts` + 截图 `20261112/f80-c2-ui/`）；真实 CTP 实时价由 F-18 13:30 / B-013 覆盖，五档 CTP 单独采样见第 6 条 |
| 2 | 观察页面初始加载过程。 | 图表区默认“K线/日线”；页面不显示可平量数字；持仓/账号未加载完成时买开/卖开/平仓按钮禁用，加载完后恢复。 | ⬜ 待场景确认（加载态视效未实测） |
| 3 | 点击图表工具栏“分时”。 | 显示当日价格线、均价线、昨收基准线、成交量副图；无数据时显示“当日分时数据暂缺（非交易时段或数据尚未导入）”；分时只含当前/最近交易日，不含往日。 | ✅ PASS（F-72 夜盘分时 2026-11-12 22:08 复跑，1 passed；夜盘左侧正常） |
| 4 | 切回“K线”，依次点击 1分/3分/5分/15分/1时/4时/日线。 | 图表按所选周期刷新；分钟数据缺失时显示后端 `hint`（如“分钟数据由 fetch_tq.py 导入…”）；周期按钮高亮当前选择。 | ❌ FAIL（F-48/K-09：分钟数据 hint 仍引用旧脚本 fetch_tq.py） |
| 5 | 调整主图/副图指标（MA/EMA/BOLL 多选，MACD/KDJ/RSI/无），打开参数弹窗修改并保存。 | 图表即时重绘；刷新页面后指标参数仍保留（localStorage）。 | ⬜ 待场景确认（指标参数持久化未实测） |
| 6 | 查看右侧“五档盘口”。 | 卖五→买五按价格排列，显示价格/挂单量/量条；只按当前快照 `depth_levels` 渲染实际档数，不足档用 `--` 占位，**不跨源补档**（CTP 常 1 档、TQ 常 5 档）；中间显示最新价与涨跌幅；不可用/过期显示对应说明，不显示研究/历史档位。 | 🟡 已提交（F-80-C2 `4dfdb60`；`OrderBook.vue` 按 depth_levels 渲染；mock E2E 覆盖 CTP 1 档 vs TQ 5 档）；真实 CTP 五档采样证据仍缺（不判失败，待窗口补证） |
| 7 | 在“未激活交易账号”状态下打开本页。 | 顶部 warning“未激活交易账号——可查看行情，但无法下单/平仓”+“前往交易账号页”；下单面板 warning“未激活交易账号，无法下单”；买开/卖开/平仓按钮禁用。 | ⬜ 待场景确认（未激活账号态未实测） |
| 8 | 制造持仓接口错误（如停网关、断 Redis 或模拟 500）。 | 顶部 error“持仓数据加载失败：…”+“重试”；下单面板显示“持仓数据加载失败：…”；点击重试后恢复；失败期间保留上次持仓数据并标注“刷新失败，展示的可能是上次数据”，平仓按钮按旧数据可用性处理。 | ✅（D-05，待确认） |
| 9 | 有激活账号且柜台快照可用时查看持仓与平仓可用性。 | 页面**不显示“可平：多 X / 空 Y”数字**；数量行旁只显示持仓来源徽标“CTP 柜台”+快照时间（HH:mm:ss）/“本地投影”+“非柜台权威”；快照超过 180s/时间缺失显示“可能陈旧”；平仓按钮只有一个：仅多单自动平多、仅空单自动平空；多空双边显示“平多/平空”方向选择，未选时禁用；无仓禁用，悬停提示“无可平持仓”。 | ✅（F-10 用户口径 + F-03 定向 E2E；证据 `20261112/dashboard-no-inline-close/`） |
| 10 | 依次切换价格类型“对价/挂价/市价/最新”。 | 对价显示卖一（买多视角）；挂价出现可编辑输入框；市价显示“市价（出口按对手价转换）”；最新显示最新价；无行情时对价/最新不可用并提示“无行情，对价不可用”/“无最新价”。 | ⬜ 待场景确认（价型切换未实测） |
| 11 | 调整数量：点“−”/“+”、输入框、5/10 快捷键。 | 最小 1、最大 1000；数量为 1 时“−”禁用；输入非法值被组件约束。 | ❌ FAIL（R-07/F-75：5/10 语义不明、只有加没有减） |
| 12 | 设置止损价/止盈价（可选），点“买开”或“卖开”。 | 弹出“下单确认”，内容含合约、动作、手数、价格、价型；点“取消”不提交；点“确认提交”后按钮进入提交中，成功显示“已提交，执行结果见成交回流”或拆单提示；失败显示后端错误。 | ✅（D-06，待确认） |
| 13 | 点“平仓”。 | 目标合约取自**实际持仓合约**（`heldContractsOf`/`closeContracts`），不取行情主力；多合约持仓时面板提供“平仓合约”选择，切换合约会重算平仓方向；打开确认框即固定合约与方向（持仓刷新/换月/改选方向不改变已确认目标）。方向解析：该合约仅多单 → 平多（报 `SHORT`）、仅空单 → 平空（报 `LONG`）、多空双边 → 面板显示“平多/平空”选择且未选时平仓禁用、无仓 → 平仓禁用；`offset=CLOSE`，数量为面板数量（默认 1 手）。确认后立即关闭（不阻塞页面），后台创建 `POST /api/trading/close-tasks` 任务（202）；**不显示可平量数字**，BROKER 快照仅用于数量截断；可平不足返回 400、处理中/失败返回 409/400，均只 toast 品种+剩余手数；不显示任务信息；不自动撤单。 | ✅ PASS（定向 E2E 15 passed：多合约选择/确认固定/不显示可平量；真实 CTP：331 rb2701 开 1 手 @3027 → 平仓 FILLED @3025） |
| 14 | 在本页寻找订单列表或“撤单”按钮。 | 当前页面没有订单列表/撤单入口；提交结果只能看提示，订单状态需到总览“实时动态”或调 `POST /api/trading/orders/{order_id}/cancel`（页面未接入），详见已知限制。 | ❌（D-02；期望：成交详情弹窗 + 当前品种 K 线买卖标记；待确认） |
| 15 | 有当前品种持仓时查看 K 线。 | 图上显示持仓成本线，标签“多/空 N 手 @均价”；分时模式不显示持仓线（当前行为）。 | ❌（D-02；期望：成交详情弹窗 + 当前品种 K 线买卖标记；待确认） |
| 16 | 顶栏切换交易账号。 | 页面不跳转；持仓/持仓线刷新为新账号；旧账号持仓不残留；切换失败时提示错误并恢复原账号数据。 | ⬜ 待场景确认（切账号刷新未实测） |
| 17 | 从 `/market/rb` 切换到另一个品种（同一组件复用，例如浏览器前进/后退到 `/market/ag`）。 | 行情、图表、持仓线切换；下单面板的价型/数量/止损/止盈/移动止损保留上一次输入（当前行为，见已知限制）。 | ✅ PASS（记录现状：价型/数量/保护参数跨品种保留，见已知限制） |
| 18 | 观察行情/K 线请求失败或未知品种（如 `/market/notexist`）。 | 头部显示代码原文/“--”，五档区空白，下单面板“暂无行情”；K 线区可能停留在“加载中…”，页面无明确错误提示（当前行为，见已知限制）。 | ❌ FAIL（F-86：quote/bars 失败无错误提示/重试） |
| 19 | 开仓时同时填写止损价和止盈价并成交后，到 `/protective-orders` 查看。 | 生成对应的止损/止盈保护单，来源显示“手动”，同一父单的止损+止盈显示 OCO；本页无独立“新建保护单”按钮。 | ⏸ BLOCKED（需真实成交，B-002/E-03 交易窗口） |
| 20 | 普通用户/管理员分别登录查看。 | 普通用户只能看到本人账号的持仓；管理员可见全部账号，但顶栏 `activeId` 取列表中第一个 `is_active`，可能不是当前 owner 的账号（见已知限制）。 | ✅ PASS（多用户读隔离 PASS；P2-01 admin activeId 见已知限制） |
| 21 | 卖开或平仓时观察确认弹窗中的价格。 | 当前实现显示卖一价（买多视角），与实际报单使用的买一价可能不同（当前行为，见已知限制）。 | ✅ PASS（记录现状：确认弹窗显示卖一价，见已知限制） |
| 22 | 平仓时填写止损/止盈/移动止损。 | 这些输入被页面忽略，不会随平仓任务提交（保护参数只能随开仓单设置）。 | ✅ PASS（设计行为） |
| 23 | 持有与当前行情主力不同的合约（换月场景）时查看下单面板。 | 平仓合约池只来自实际持仓：面板显示“平仓合约”选择（如旧合约），默认选中持仓量最大的合约，确认时固定；平仓可正常落到旧合约。开仓仍按行情/当前合约。页面不显示可平量数字。 | ✅ PASS（F-03 已提交 `83f3832`；定向 E2E 15 passed；证据 `20261112/dashboard-no-inline-close/`） |
| 24 | 日盘/夜盘盘中查看日线，且当日缺窗口首根（如盘中重启 tq_stream、订阅晚于夜盘 21:00）。 | 日线末根仍随 1m 实时跳动，但 `partial=true`、`final=false`：前端只更新 close，**不覆盖 REST 已加载的 open/high/low/volume**；工具栏显示「日线数据不完整」warning tag；该 partial 行不登记为已定稿。收盘/backfill 产出完整 day final（或官方日线到达）后，partial 标记消失、tag 隐藏，日线恢复完整 OHLCV。 | 🟡 部分 PASS（已提交 `daeca3b`/`1ef33c0`）：盘中 partial SSE/API/页面已验（`20261117/day-partial-page`），R1 覆盖已修；修复后逻辑/条件渲染 PASS（`day-partial-final`）；**13:30 实时项因休市待补验，非代码失败** |
| 25 | 加载 20k 根历史后查看 K 线：滚轮缩放、向左滚到最早、切周期、观察实时末根。 | 首屏只装载尾部 1500 根（`data-window-bars`），向左滚动每次追加 750 根、最多 3000 根，到上限后不再加载；实时末根更新不重置缩放/滚动；切周期按新周期重建窗口；其他周期的 `md.bar` 只更新自己的 store key，不触发当前图重载。顶部指标/成交标记只覆盖窗口内。 | ✅ 已提交 `4a530e5`；`kline_window.spec.ts`、`kline_chart_window.spec.ts`、`bar_lookup.spec.ts` 覆盖；`kline_window_perf.spec.ts` E2E 1 passed；**真实夜盘 `20261118/night-live` PASS**：`windowBars=1500`、末根实时、切 5m 1819ms/0 长任务、返回 119ms（P2-16 关闭）；返回瞬间 83ms 长任务仍属 P2-15。 |
| 26 | 盘中收到一条迟到/修正的历史 `final` bar（非末根）。 | 该 bar 已并入 store 与窗口数组，顶部指标按新窗口值重算；但 klinecharts v10 没有历史根增量 API，图表已装载的历史根**不重绘、也不 resetData**（保视窗），因此指标值与 canvas 历史根可能短暂不一致，直到切周期/换品种/REST 重载。 | 🟡 已知一般项（见已知限制；`backlog.md §2 P2-14`）。 |

## 已知限制/例外

- **SimNow 深度降级**：SimNow/部分时段常只提供一档深度，五档盘口按 `depth_levels` 实际档位渲染并用 `--` 占位；不补假数据、不跨源补档，属数据源能力限制。
- **LIVE 行情不可用是正常状态**：LIVE 只读本账号 CTP 快照，未订阅/无 tick/无权限/过期时返回 `quote_unavailable`，页面显示 `--` + 原因徽标，开仓/保护单/R-10 前端入口禁用（后端仍 fail-closed）；不得用 TQ/日线/旧价替代。SIM 以 TQ 为主，CTP 可用时整体兜底。
- **打开详情页会动态订阅 CTP（MANUAL_VIEW，2026-11-17）**：页面进入后按当前 active 账号调 `POST /api/market/ctp/manual-view` 登记该品种主力合约，停留期间每 30s 续租；离开/切品种/切账号停止续租，后端租约默认 60s 到期后退订。无固定 `rb2701` bootstrap；无权限/无 tick/会话关闭由能力探测如实显示原因，不冒充有行情。优先用持仓/策略已有订阅来源，`MANUAL_VIEW` 不替代它们。
- **收盘后为 `closed`（2026-11-17）**：最近一段 session 已结束且无新 tick 时，最后一份同源快照质量 `closed`——保留最近收盘价、同源 `pre_settlement` 涨跌幅与盘口展示，徽标「已收盘」、`executable=false`，开仓/保护单入口禁用；`stale` 只用于盘中异常停更。快照 TTL 14 天，跨周末/长假仍可展示上一交易日收盘。
- **日线 partial（2026-11-17，13:30 补验 PENDING）**：当日日线由 1m 聚合的 forming 行在盘中随行情变化；若启动晚于窗口首根（夜盘 21:00 / 商品日盘 09:00 / CFFEX 09:30）或存在数据缺口，后端标 `partial=true`，`open/high/low/volume` 可能失真，**只供展示、不落盘、不驱动策略**。前端 `lib/realtime_bar.ts` 对 partial 行只更新 `close`，不覆盖 REST 完整 OHLCV；工具栏显示「日线数据不完整」（`data-testid="bar-partial-hint"`），不把 partial 登记为定稿。完整 day final/官方日线到达后标记与 tag 消失。**待 13:30 日盘真实链路补验。**
- **行情回退仅限非 LIVE**：无 active 账号或 SIM 且 TQ 无快照时，后端可回落日线静态展示（无 `source/quality`、不用于执行），页面不应把它显示为实时涨跌；LIVE 不回落日线。
- **三键下单**：`OrderPanel` 操作区只有“买开”“卖开”“平仓”三个按钮；平仓方向由当前平仓合约的持仓解析（单边自动定向、双边显式选择、无仓禁用），切换平仓合约会清空旧方向；平仓目标合约取自实际持仓合约（`heldContractsOf`/`closeContracts`），多合约持仓时可显式选择，打开确认框即固定；平仓创建后台任务（202），确认框确认后立即关闭；页面不显示可平量数字。
- **平仓任务完全隐藏（F-10）**：页面不显示任务 ID、重试次数、子单或“平仓中”；失败只 toast 品种+剩余手数；不自动撤单，遗留挂单到总览“当前挂单”处理。真实 CTP 平仓任务 2026-11-12 已 PASS（DONE）。
- **无独立订单列表/撤单入口**：本页与全站前端都没有订单/成交列表页；撤单在总览“当前挂单”卡内完成。
- **F-03（已 CLOSED，commit `83f3832`）**：平仓不再使用行情 `contract`，改为按实际持仓合约（`heldContractsOf`/`closeContracts`）；持仓合约与行情主力不一致（换月）时，平仓合约选择默认持仓量最大的实际持仓合约，确认时固定；开仓仍按行情/当前合约。不再显示可平量数字。前端 `vue-tsc` 通过、全量 Vitest 250 passed、定向 E2E 15 passed；证据 `backend/data/acceptance/20261112/dashboard-no-inline-close/`。
- **P2-01 admin 多 owner `activeId`**：`tradeAccounts.activeId` 取账号列表第一个 `is_active`，admin 可能显示/下单到其他 owner 账号；本轮不重复判 ❌。
- **P2-02 下单 POST 无 `account_id`**：服务端按当前用户激活账号执行，admin/多账号场景账号不可控；本轮不重复判 ❌。
- **P2-03 请求无客户端超时**：下单、持仓、行情请求挂起时按钮可能长时间 loading；本轮不重复判 ❌。
- **P2-06 重启瞬态**：网关重启窗口内柜台快照可能短暂 `ok=false`，平仓会收到 409“快照不可用”；已自动恢复，本轮不重复判 ❌。
- **下单合约选择**：**开仓**用 `activeContract`（优先行情 `contract`、其次当前持仓合约，最后回退 `${symbol}2701`，`SymbolView.vue`），无实时快照且无持仓时非 2701 主力合约可能显示/提交错误月份合约；**平仓**只取实际持仓合约（F-03 已提交 `83f3832`），不再受行情主力影响。
- **下单面板状态跨品种保留**：`OrderPanel` 只在 `contract`/最新价变化时重置 `manualPrice`，价型、数量、止损/止盈/移动止损不重置（`OrderPanel.vue:62-72`）；同一 `SymbolView` 实例切换品种时可能把旧合约的保护参数带到新合约。
- **确认价与报单价不一致**：`displayPrice` 对 `OPPONENT` 固定显示卖一（买开视角），卖开/平仓的确认弹窗也显示卖一，而实际 payload 用买一（`OrderPanel.vue:77-99`）。
- **平仓时的保护参数被静默忽略**：止损/止盈/移动止损输入对所有动作都显示，但 `buildOrderPayload` 只在 `action !== CLOSE` 时附加（`OrderPanel.vue:229-234`、`lib/order.ts:102-111`）。
- **行情/K 线错误不可见**：`market.loadBars` 失败返回 `null`，`barsHint` 保持 `null`，图表区停在“加载中…”（`SymbolView.vue:176-190`、`284-286`）；quote 失败时头部显示“--”、五档区空白，无页面级错误。
- **迟到历史 final 与 canvas 可能短暂不一致（已知一般项，2026-11-18）**：当迟到/修正的 `final` 落在**非末根历史**时，前端会更新 store 与窗口数组、重算顶部指标/成交标记，但 klinecharts v10 无历史根增量 API，为避免丢失用户缩放/滚动位置不执行 `resetData`，已装载的 canvas 历史根仍是旧值。二者在下一次切周期/换品种/REST 重载前可能不一致；不影响交易/风控（执行链不读图表数据）。登记 `backlog.md §2 P2-14`。
- **K 线窗口只覆盖 3000 根**：图表只持有窗口，成交标记也只画窗口内；早于窗口首根的成交不会吸附显示（与旧行为一致）。需要查看更早成交时靠回测/成交详情时间定位（focus 会把窗口前移）。其他周期数据仍在 store，不受影响。
- **持仓线仅 K 线模式**：`TimeShareChart` 不接收 `positions`，分时模式不显示持仓成本线；属当前设计。
- **人工下单不过策略风控**：服务端只做合约注册/方向/开平/手数/限价/锁仓等基础校验，并全量写 `audit_log`；这是“人工优先”的设计行为，不是缺陷。
- **保护单入口**：本页没有独立“新建保护单”按钮，只能在下单面板附带止损/止盈/移动止损，成交后由后端生成保护单；保护单的查看与撤销在 `/protective-orders`。
- **未知品种**：`/market/notexist` 的 quote/bars 请求返回 400，页面没有专门的“品种不存在”提示，只显示原文/“--”/“加载中…”。
