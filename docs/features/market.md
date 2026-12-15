# 行情中心（/market）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 门槛三组与散户评级（B7.1）

> 回测/扫描品种选择器的分组与默认勾选口径。**以代码为准**，需求编号见 `requirements/current.md`（R-20/R-21/R-11.10）。

- **代码真相源**：`backend/src/futures_trading/common/instrument_eligibility.py`（门槛映射、散户排名/评级、默认选择、审计元数据）；API 序列化在 `backend/src/futures_trading/trading/router/market.py`（`GET /api/market/instruments`）；前端分组 `frontend/src/lib/instrumentGroups.ts`。
- **集合**：`GATE_500K = {IF, IH, IC, IM, T, TF, TS, TL, SC}`；`GATE_100K = {I, P, A, B, M, Y, TA, OI, RM, PK, PX, PR, PF, NI, NR, LU, BC, EC, LC}`；其余已注册普通商品兜底 `RETAIL`（内部值 `NO_GATE`）；未注册/无法归类/来源非法 → `UNKNOWN`。门槛只读适当性映射，**不得**按价格/成交额/保证金反推；symbol 先规范化（大写、去首尾空格）再匹配。
- **来源元数据**：每条映射带 `source_url` / `effective_date` / `last_verified`，随 `liquidity_meta.mapping` 返回；设计口径的 `gate_map_version`（映射版本）与 `stale` / `stale_reason` 保证批次一致性。来源缺失/非法/过期 → 该品种 `UNKNOWN`；快照缺失/过期或交易日历不可用 → 全部 `UNKNOWN` 且默认空（fail-closed，不静默回退旧六档）。**当前后端未输出 `gate_map_version`/`stale` 字段，前端兼容 stale 但真实数据未产出**（见 `current.md §7.1.2`），以代码为准待补。
- **API 字段**：每条含 `liquidity_group` / `liquidity_group_label` / `retail_score` / `retail_rank` / `retail_grade` / `retail_grade_label` / `default_selected`；`liquidity_meta.default_symbols` 是默认勾选权威。评级仅在散户组内按 20 日日均成交额降序：1–20 `HIGH`、21–40 `MEDIUM`、41+ `LOW`、无评分 `UNKNOWN`（不参与排名、不默认）；门槛组 `retail_rank/grade=null`。
- **默认与展示**：默认 = 散户组 `HIGH` + `MEDIUM`；门槛组不参与默认排名；所有品种可手动选。前端固定三组标题 + 计数，**不显示** `NO_GATE` / `GATE_*` / `HIGH|MEDIUM|LOW` 等内部值（`NO_GATE` 只序列化为 `RETAIL`）。

## 功能描述

`/market` 是行情中心列表页：按板块分组展示全部已知品种卡片（名称、交易所、代码、最新价/涨跌幅、迷你走势），支持按代码/名称搜索，点击卡片进入 `/market/:symbol` 详情页。页面只读，没有交易、订阅管理或手动刷新操作。

**数据来源**

- 品种列表：`GET /api/market/instruments`（`MarketView.vue:41` → `stores/market.ts:28`）。后端按注册表 `known_symbols()`（内置 + 目录并集，排序后返回）遍历，读日线 Parquet；每条返回 `symbol`/`name`/`exchange`/`multiplier`/`tick_size`/`margin_rate`/`last_close`/`prev_close`/`change_pct`/`closes`/`today_closes`/`today_ts`/`day_start`/`has_night`/`has_minute`。
- 价格与涨跌幅：卡片价格/涨跌幅**只取实时快照**（`market.quotes`）——**优先由 SSE `md.quotes.batch` 实时写入，5s REST 批量轮询兜底**；无有效快照显示 `--`；涨跌幅只按快照同源 `pre_settlement` 计算，缺失显示 `--`，**不再回退日线 `last_close`/`prev_close`**（F-80-C2/F-18）。顶部计数仍来自 `instruments`。
- 迷你走势：优先 `today_closes` + `today_ts` + `day_start`（当日 5m 分时，按交易日归属、含夜盘），否则回退 `closes`（最近 30 根日线）；盘中再叠加 SSE 批量行情累积的分时点（每品种最多 600 点）。渲染组件 `Sparkline.vue`；`up` 由涨跌幅决定（红涨绿跌、平盘灰）。走势数据固定 **1s** 刷新（独立于价格 250ms 窗口），避免 86 条 SVG path 高频重算。
- 批量行情（列表唯一 SSE 频道）：`md.quotes.batch`，payload `{type:"quotes.batch", source:"tq", count, ts, quotes:{[symbol]:QuoteSnapshot}}`；每个 entry 带 `last/pre_settlement/change/change_pct/depth_levels/source/quality/available/executable/live`，**无 `environment`**（前端按当前 active 账号环境判定，不跨源拼接）。订阅失败品种仍以 `quality=unavailable` 占位，列表品种集合稳定。
- 报价轮询（兜底）：`GET /api/market/quotes?symbols=`（经 `QuoteSnapshotReader` 按账号环境选源，最多 100 个品种）；`MarketView.vue` 每 5s 调用一次。SIM/无账号展示走 TQ，LIVE 只走当前账号 CTP；LIVE 无 CTP 时该品种不进入 `quotes`，卡片显示 `--` + 「行情不可用」徽标，不混排 TQ 价格。**收盘后** REST 快照质量置 `closed`：保留最近收盘价与同源 `pre_settlement` 涨跌幅展示（`available=true`、`executable=false`），徽标显示「已收盘」；`stale` 只用于盘中异常超时。
- 行情来源徽标：卡片按快照 `source/quality/environment` 显示「CTP 实盘 / CTP 仿真 / TQ 仿真 / TQ 研究 / 已收盘 / 行情不可用 / 已过期」（`QuoteSourceBadge.vue`）；不可用/研究/过期不冒充实时价，已收盘不冒充实时但保留收盘价。
- 实时流：本页**只订阅** `/api/stream` 的 `md.quotes.batch` 一个频道（`stores/market.ts::watchQuotes`）；详情页仍用 `md.tick.{symbol}` + `md.bar.{symbol}`，与列表互不复用连接。
- 渲染性能：卡片模型/sparkline 放在模块级缓存（离开列表 60s 内返回直接复用），未变化品种复用同一模型对象并由 `v-memo` 跳过 patch；首次加载用骨架屏，已有品种时任何刷新都**不遮罩、不禁用**列表，卡片始终可点击。
- 板块：`lib/product_categories.ts` 的静态映射，9 个板块固定顺序，未收录品种归「其他」；组内顺序沿用接口返回的代码排序，没有二次排序。
- 页面联动：点击卡片 `router.push('/market/<symbol>')`（`MarketView.vue:34-36`、`73`）；`has_night` 会写入 `lib/trading_sessions` 的夜盘表，供迷你走势与详情分时共用（`stores/market.ts:35-38`）；`/dashboard` 持仓行也可进入同一详情页。

**权限与状态**

- 路由守卫要求登录（`frontend/src/router.ts` 的 `beforeEach`）；`/api/market/*` 在 `api_dashboard.py:81` 统一挂 `Depends(get_current_user)`。
- 行情列表不按 owner 隔离，普通用户与管理员看到同一份品种列表。
- 本页没有写操作，因此没有提交中的按钮三态；只有列表加载态与搜索空态。

## 已知限制/例外

- **列表价格只认实时快照**：SSE `md.quotes.batch`（SIM/无账号）与 5s REST 批量（兜底；LIVE 唯一有效来源）把快照写入 `market.quotes`，卡片用 `quoteDisplayLast`/`quoteChangePct` 渲染；无有效快照即 `--`，不再回退 `instruments.last_close`/`change_pct`。涨跌幅只认同源 `pre_settlement`，缺失 `--`。F-80 已提交 `4dfdb60`；F-18 13:30 运行态复验通过（依赖 `tq_stream` 新进程写入 `source`/`depth_levels`；旧进程会令 reader 判 `INVALID_PAYLOAD`）。
- **列表批量行情**：`tq_stream` 每 0.4s（注释口径 200–500ms）汇总一次，**内容与上次完全相同不重发**（收盘/休市/心跳不刷屏），启动强制发一次初值；单帧含全部注册品种（当前 86），订阅失败品种以 `unavailable` 占位。每项 `quality` 规则：**非交易时段（含午休、收盘后）→ `closed`**（可展示、保留 last/pre_settlement/涨跌、`executable=false`）；交易时段内 60s 内有更新 → `display_only`；超过 60s → `stale`；无最新价 → `unavailable`。TQ 永不 `executable`（`live` 仅表示盘中可展示），LIVE 只认本账号 CTP。
- **列表 SSE 单频道 + REST 兜底**：列表页只订阅 `md.quotes.batch` 一条连接（后端 SSE 白名单对该频道做精确匹配，`md.quotes.batch.evil` 等变形 400）；断线自动重连，5s `GET /api/market/quotes` 始终保留。**LIVE 列表仍靠 REST**：batch 为 TQ 源，`mergeTickQuote` 在 LIVE 环境整条拒绝其成为主报价，价格只能由 REST（CTP）刷新；无 CTP 则 `--` + 「行情不可用」。
- **列表内存与缓存边界**：批量分时每品种最多 600 点（详情品种 3000）；分时序列驻留品种上限 128，超出按旧序列淘汰；离开列表后序列保留 60s 供返回复用，超时释放；卡片/sparkline 模块级缓存同样 60s；sparkline 1s 节流、卡片按品种引用缓存 + `v-memo`，避免 86 条路径每帧重算。
- **快照 TTL 14 天、收盘为 `closed` 而非 `stale`**：Redis 快照 TTL 为 14 天（覆盖周末/长假），**实时性不靠 TTL**，由 reader 按 age 判定（执行 120s / 展示 600s）。收盘后最后一份同源快照返回 `quality=closed`：`available=true`、`executable=false`，保留 `last`/`pre_settlement`/`change`，前端徽标「已收盘」且保留涨跌幅；盘中无新 tick 超时才是 `stale`（不显示涨跌幅）。`closed` 状态锁定：残留 executable tick 不能把它抬回实时，跨源 tick 整条拒绝。
- **行情来源不混排**：LIVE 只展示本账号 CTP 快照；SIM/无账号展示 TQ。TQ `research_only` 可展示但徽标必须标注「TQ 研究」，不可执行；`unavailable`/`stale` 不显示为实时价。**CTP 不写 canonical `md.bar`**，canonical 仍由 tq_stream 仲裁发布、bar 唯一 canonical 写者仍是 tq_stream，页面 K 线/分时不受 CTP 聚合影响。F-80-C2 的 mock E2E（`market-source.spec.ts`，6 项）与截图 `backend/data/acceptance/20261112/f80-c2-ui/` 已覆盖不可用、SIM TQ、基准缺失、1 档不补、过期、列表无行情；closed 分支为 2026-11-17 新增，尚无真实页面证据。
- **加载失败无错误提示/无重试**：`stores/market.ts` 把错误写入 `error`，但 `MarketView.vue` 没有渲染该字段；接口失败与搜索无命中共用「未找到匹配品种」，用户无法区分（`MarketView.vue:66`、`99-101`）。
- **SSE/轮询失败静默**：batch 帧结构非法/订阅外品种被忽略；quotes 批量请求失败直接吞掉，只有下一次轮询或 SSE 重连自动恢复；没有新鲜度标识或「刷新失败」提示。
- **无排序/分页/手动刷新**：分组顺序与组内顺序固定；所有品种一次性渲染，没有分页或虚拟滚动；刷新只能重载页面。
- **列表 SSE 只服务展示**：`md.quotes.batch` 不是权限边界，也不参与执行；执行链（开仓/保护单/R-10）仍走 `QuoteSnapshotReader` + 后端 fail-closed。断线时页面无「已断开」提示，只表现为价格停更。
- **数据侧已知问题（回测输入不可信）**：12 个夜盘品种的 1m 数据在 2026-11-05 18:29 时点已存在 21:41–23:58 的「未来时间戳」行（实测：`ad/ag/al/ao/au/cu/ni/pb/sc/sn/ss/zn`），疑似前一交易日夜盘被错写到 11-05；同日重复行未在 1m 文件内检出，但数据可信度仍需按数据侧结论处理。受影响交易日的迷你走势/详情分时可能异常。
- **请求超时后的错误不可见**：请求层已由 P2-03 统一 `apiFetch`（默认 15s 超时）；超时/失败仍不渲染错误，页面可能停在骨架屏或空态，只有刷新浏览器可重试。
- **B-004 / B-005 soak 未执行**：M4-F-2 24h SHADOW soak 与最终综合 soak 均为 TODO；本页依赖的行情/网关长时间稳定性没有 soak 证据。
- **无写操作**：本页不存在提交/订阅/交易按钮，因此没有写操作三态可走查；订阅联动只在详情页 `/market/:symbol` 内发生。
