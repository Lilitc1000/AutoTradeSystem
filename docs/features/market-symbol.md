# 行情详情页（/market/:symbol）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

`/market/:symbol` 是单个品种的交易工作台：上方是行情头部，中部是分时/K 线图（K 线可叠加当前品种持仓成本线），右侧是五档盘口与下单面板。页面本身不提供订单列表或撤单入口；操作区只有三键：买开、卖开、平仓，均通过 `OrderPanel` 提交。平仓方向不由按钮固定，而是按当前平仓合约的实际持仓解析：仅多单自动平多、仅空单自动平空、多空双边时需在该合约上显式选择平多/平空、无仓禁用。开仓同步走统一交易出口，平仓创建后台任务（202）。

**数据来源**

- 品种元数据：`GET /api/market/instruments`（注册表 + 日线 Parquet），取名称、交易所、乘数、最小变动价位、保证金率、昨收。
- 实时行情：`GET /api/market/quote?symbol=` 经 `QuoteSnapshotReader` 按账号环境选源：SIM/研究读 TQ `md:last:{symbol}`，LIVE 只读当前 active 账号的 `md:ctp:last:{account_id}:{contract}`；响应带 `source/quality/environment/account_id`。LIVE 无 CTP 时显式 `quote_unavailable`，价格/涨跌幅显示 `--`，不回退 TQ/日线。前端同时订阅 `/api/stream?channels=md.tick.{symbol}`（payload 带 `source`），并每 10s 轮询快照；同源才续接，不同源整块切换。
- K 线/分时：`GET /api/market/bars?symbol=&interval=&limit=`；`day` 读日线 Parquet，分钟周期优先读对应周期 Parquet，缺失时用 5m 重采样；页面额外加载 1m 作为分时回退数据。分时按交易日归属（夜盘归下一交易日）。**day forming**：当日尚未有官方 day 行时，REST 从 1m 聚合返回 `final=false` 的 forming 行；缺窗口首根（夜盘 21:00/日盘首根）时额外 `partial=true`，表示 `open/high/low/volume` 可能失真，只供展示；官方 day 行到达后以官方为准，历史行/其他周期 `partial=false`。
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

## 已知限制/例外

- **SimNow 深度降级**：SimNow/部分时段常只提供一档深度，五档盘口按 `depth_levels` 实际档位渲染并用 `--` 占位；不补假数据、不跨源补档，属数据源能力限制。
- **LIVE 行情不可用是正常状态**：LIVE 只读本账号 CTP 快照，未订阅/无 tick/无权限/过期时返回 `quote_unavailable`，页面显示 `--` + 原因徽标，开仓/保护单/R-10 前端入口禁用（后端仍 fail-closed）；不得用 TQ/日线/旧价替代。SIM 以 TQ 为主，CTP 可用时整体兜底。
- **打开详情页会动态订阅 CTP**：页面进入后按当前 active 账号调 `POST /api/market/ctp/manual-view` 登记该品种主力合约，停留期间每 30s 续租；离开/切品种/切账号停止续租，后端租约默认 60s 到期后退订。无固定 `rb2701` bootstrap；无权限/无 tick/会话关闭由能力探测如实显示原因，不冒充有行情。优先用持仓/策略已有订阅来源，`MANUAL_VIEW` 不替代它们。
- **收盘后为 `closed`**：最近一段 session 已结束且无新 tick 时，最后一份同源快照质量 `closed`——保留最近收盘价、同源 `pre_settlement` 涨跌幅与盘口展示，徽标「已收盘」、`executable=false`，开仓/保护单入口禁用；`stale` 只用于盘中异常停更。快照 TTL 14 天，跨周末/长假仍可展示上一交易日收盘。
- **日线 partial**：当日日线由 1m 聚合的 forming 行在盘中随行情变化；若启动晚于窗口首根（夜盘 21:00 / 商品日盘 09:00 / CFFEX 09:30）或存在数据缺口，后端标 `partial=true`，`open/high/low/volume` 可能失真，**只供展示、不落盘、不驱动策略**。前端 `lib/realtime_bar.ts` 对 partial 行只更新 `close`，不覆盖 REST 完整 OHLCV；工具栏显示「日线数据不完整」（`data-testid="bar-partial-hint"`），不把 partial 登记为定稿。完整 day final/官方日线到达后标记与 tag 消失。**待 13:30 日盘真实链路补验。**
- **行情回退仅限非 LIVE**：无 active 账号或 SIM 且 TQ 无快照时，后端可回落日线静态展示（无 `source/quality`、不用于执行），页面不应把它显示为实时涨跌；LIVE 不回落日线。
- **三键下单**：`OrderPanel` 操作区只有“买开”“卖开”“平仓”三个按钮；平仓方向由当前平仓合约的持仓解析（单边自动定向、双边显式选择、无仓禁用），切换平仓合约会清空旧方向；平仓目标合约取自实际持仓合约（`heldContractsOf`/`closeContracts`），多合约持仓时可显式选择，打开确认框即固定；平仓创建后台任务（202），确认框确认后立即关闭；页面不显示可平量数字。
- **平仓任务完全隐藏（F-10）**：页面不显示任务 ID、重试次数、子单或“平仓中”；失败只 toast 品种+剩余手数；不自动撤单，遗留挂单到总览“当前挂单”处理。真实 CTP 平仓任务 2026-11-12 已 PASS。
- **无独立订单列表/撤单入口**：本页与全站前端都没有订单/成交列表页；撤单在总览“当前挂单”卡内完成。
- **P2-01 admin 多 owner `activeId`**：`tradeAccounts.activeId` 取账号列表第一个 `is_active`，admin 可能显示/下单到其他 owner 账号；本轮不重复判 ❌。
- **P2-02 下单 POST 无 `account_id`**：服务端按当前用户激活账号执行，admin/多账号场景账号不可控；本轮不重复判 ❌。
- **P2-03 请求无客户端超时**：下单、持仓、行情请求挂起时按钮可能长时间 loading；本轮不重复判 ❌。
- **P2-06 重启瞬态**：网关重启窗口内柜台快照可能短暂 `ok=false`，平仓会收到 409“快照不可用”；已自动恢复，本轮不重复判 ❌。
- **下单合约选择**：**开仓**用 `activeContract`（优先行情 `contract`、其次当前持仓合约，最后回退 `${symbol}2701`，`SymbolView.vue`），无实时快照且无持仓时非 2701 主力合约可能显示/提交错误月份合约；**平仓**只取实际持仓合约，不再受行情主力影响。
- **下单面板状态跨品种保留**：`OrderPanel` 只在 `contract`/最新价变化时重置 `manualPrice`，价型、数量、止损/止盈/移动止损不重置（`OrderPanel.vue:62-72`）；同一 `SymbolView` 实例切换品种时可能把旧合约的保护参数带到新合约。
- **确认价与报单价不一致**：`displayPrice` 对 `OPPONENT` 固定显示卖一（买开视角），卖开/平仓的确认弹窗也显示卖一，而实际 payload 用买一（`OrderPanel.vue:77-99`）。
- **平仓时的保护参数被静默忽略**：止损/止盈/移动止损输入对所有动作都显示，但 `buildOrderPayload` 只在 `action !== CLOSE` 时附加（`OrderPanel.vue:229-234`、`lib/order.ts:102-111`）。
- **行情/K 线错误不可见**：`market.loadBars` 失败返回 `null`，`barsHint` 保持 `null`，图表区停在“加载中…”（`SymbolView.vue:176-190`、`284-286`）；quote 失败时头部显示“--”、五档区空白，无页面级错误。
- **迟到历史 final 与 canvas 可能短暂不一致**：当迟到/修正的 `final` 落在**非末根历史**时，前端会更新 store 与窗口数组、重算顶部指标/成交标记，但 klinecharts v10 无历史根增量 API，为避免丢失用户缩放/滚动位置不执行 `resetData`，已装载的 canvas 历史根仍是旧值。二者在下一次切周期/换品种/REST 重载前可能不一致；不影响交易/风控（执行链不读图表数据）。登记 `backlog.md §2 P2-14`。
- **K 线窗口只覆盖 3000 根**：图表只持有窗口，成交标记也只画窗口内；早于窗口首根的成交不会吸附显示（与旧行为一致）。需要查看更早成交时靠回测/成交详情时间定位（focus 会把窗口前移）。其他周期数据仍在 store，不受影响。
- **持仓线仅 K 线模式**：`TimeShareChart` 不接收 `positions`，分时模式不显示持仓成本线；属当前设计。
- **人工下单不过策略风控**：服务端只做合约注册/方向/开平/手数/限价/锁仓等基础校验，并全量写 `audit_log`；这是“人工优先”的设计行为，不是缺陷。
- **保护单入口**：本页没有独立“新建保护单”按钮，只能在下单面板附带止损/止盈/移动止损，成交后由后端生成保护单；保护单的查看与撤销在 `/protective-orders`。
- **未知品种**：`/market/notexist` 的 quote/bars 请求返回 400，页面没有专门的“品种不存在”提示，只显示原文/“--”/“加载中…”。
