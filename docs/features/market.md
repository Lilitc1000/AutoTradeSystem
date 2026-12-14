# 行情中心（/market）功能基线

> **需求状态以 `docs/features/requirements/current.md`（`v2 FROZEN 2026-11-14`）为准**
> （相关条目：R-16/R-20/R-21/R-23 等）。冻结口径：门槛三组（10 万 / 50 万 / 散户可做），
> 仅散户组内 Top20 高、21-40 中、其余低，默认散户组高+中，`UNKNOWN` 不默认，前端不显示 `NO_GATE`。
> **多周期运行时的行情消费契约见 `docs/features/strategy-ir-and-runtime.md §5.2/§3.2`**：只消费 `final=true` 闭合 bar、
> 跨周期 as-of、`stale_gap` 超限返回 `UNKNOWN`/`DATA_GAP`；**该运行时已实现（R-23.1/23.5/23.6/23.7/23.8 VD、R-23.2/23.3/23.4 PARTIAL，R-23.3 仅 LIVE 子段 BLOCKED）**，本页描述的是当前行情行为。
> 本文只描述当前行为与证据，不标需求 DONE/PARTIAL；历史验收记录见 git。

> 当前代码事实（2026-11-17 更新）：行情分源与来源徽标已接（F-80-C2，`4dfdb60`）；
> **快照 TTL 已改为 14 天并新增 `closed`（已收盘）质量**（收盘保留 last/pre_settlement/change、可展示不可执行；
> `stale` 只用于盘中异常）；**CTP 不发布 canonical `md.bar`**（2026-11-22 起发布源频道 `md.bar.ctp.{symbol}`，canonical 仍由 tq_stream 仲裁发布，bar 唯一 canonical 写者仍是 tq_stream）；**MANUAL_VIEW** 打开详情页动态订阅 CTP
> （默认 TTL 60s、前端 30s 续租），无固定 `rb2701` bootstrap。列表实时化已于 13:30 运行态复验；F-19/F-38 仍为缺口。
> **日线 partial（2026-11-17）**：详情页 `day` 盘中缺窗口首根时后端返回/发布 `partial=true, final=false` forming，只展示、不覆盖完整 OHLCV；本列表页迷你走势走 `today_closes`/日线收盘，不受影响。
> **2026-11-18 状态**：行情链路已提交 `daeca3b`/`567650a`/`79b2181`/`2a6ff26`/`4b1b836`；真实证据 `20261117/night-remaining`（收盘 `closed` 跨源不被 CTP 残留 tick 覆盖，E2E 1 passed）、`20261117/day-open`（8 周期实时、MANUAL_VIEW、日线末根 FAIL 已修）、`20261117/day-partial-page`（盘中 partial 真实 SSE PASS；R1 页面 OHLC 被 partial 覆盖已随 `1ef33c0` 修）、`20261117/day-partial-final`（修复后逻辑/提示条件渲染 PASS；**13:30 实时项因休市仍待补验，非代码失败**）。
>
> **2026-11-18 列表批量行情（已提交 `75e73a1`/`4a530e5`）**：列表页不再为 86 个品种各订阅 `md.tick.{symbol}`
> （旧实现按 20 频道/连接拆成 5 条 SSE）。改为**单频道 `md.quotes.batch`**：`tq_stream` 每 200–500ms
> 汇总全品种为一条消息（内容与上次完全相同不重发，启动发一次初值），SSE 连接数恒为 1；
> 前端按 **250ms 合并窗口**写入 `quotes`/`tickSeries`（窗口内同品种多帧全部按序应用，不丢点），
> 并对整批重发中内容未变的品种按签名跳过；卡片模型/sparkline 按引用缓存，价格随 250ms 窗口、
> 走势固定 1s 刷新。5s `GET /api/market/quotes` 保留为断线/慢网兜底。
> **LIVE 列表的权威价格仍只来自 REST（CTP）**：batch 固定 `source=tq`，LIVE 下
> `mergeTickQuote` 一律拒绝 TQ 成为主报价，列表实际由 5s REST（`QuoteSnapshotReader` 选 CTP）刷新；
> 这是 F-80 分源的预期行为，不是批量行情失效。
> **性能证据（`20261118/market-back-lag`）**：真实收盘态可用；注入盘中≈300 msg/s 下，修复版点击
> 746→283ms、返回再点 330→106ms、hover 98→28ms、tick 处理 123→263/s；加载期不可点已由骨架替代全页 `n-spin` 消除（`market-click-block`）。
> **真实夜盘性能（`20261118/night-live`，2026-11-18 21:36–21:41）PASS**：列表仅 **1 条** `md.quotes.batch` SSE（created=1/closed=0/active=1）、
> 86 品种卡片/spark/路径齐全、16s 26 帧 = **1.62 帧/s**（每帧 `count=86`，54 个夜盘活跃品种、26 个 last 变化）、
> hover p95/max **1ms**、首次点击 **174ms**、返回再点 **72ms**、返回长任务 **70ms**；
> 详情 K 线 `windowBars=1500`/末根 10s 内 2 个不同值/切 5m 1819ms/详情返回 119ms。**P2-16 已因此关闭**；
> 返回瞬间长任务（70ms，与基线 62–88ms 同量级）仍记 `backlog.md §2 P2-15`。限制：仅覆盖 21:36–21:41 夜盘片段，
> 详情只验 `rb`，未覆盖 23:00 后流动性下降段。
>
> **2026-11-20 显示修复（已提交）**：`227ab1d` 修 sparkline 时间戳（`minute*60000`，消除 1970 导致走势整宽）、
> SIM 详情拒绝 CTP tick 覆盖 TQ 价格（`prev=TQ` 时 CTP 不成为主报价）、tooltip 按 series 去重、hover 80ms、
> 分时/K 线卡片 flex 填满并与右栏等高（图表卡与下单卡对齐）；`9266aee` 修分时 tick 按分钟聚合
> （同分钟更新末点、新分钟 append）、列表 `today_ts`/Sparkline 按当前交易日过滤、跨日每 60s 重拉
> `instruments` 且 SSE 数不变、KeepAlive 跨日清旧 `tickSeries`（20–21 点保留刚收盘日盘；Vitest 209 passed）。
> **长稳复核（真实 lane）**：`20261120/keepalive-soak-real`（6.0m/28 采样）DOM −0.02%、listeners 0%、
> 行情 ES 恒 1、KLine 身份稳定/canvas Δ0、86/86 卡片复用、静置 5min heap +3.69%、隐藏冻结/恢复 4ms 补报价、
> FPS 60.6–61.9、仅 warmup 1 次 74ms 长任务；`20261120/worker-soak-real`（20 往返 + 5min 静置）
> nodeGrowth −0.07%、listenerGrowth 0、heap +7.5%、worker 响应比 1、隐藏期间 0 请求/恢复 5ms、`failures=[]`。
> E2E 真实行情 lane `market_quotes` **5 passed**；双 lane 口径见 `docs/agents/test.md`。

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

## 操作走查清单

| # | 操作 | 预期 | 现状与证据 |
|---|---|---|---|
| 1 | 登录后打开 `/market`。 | 顶部搜索框 + 文案「共 N 个品种 · 走势预览为当日分时；价格/涨幅取行情快照，已收盘显示最近行情，无行情时显示「暂无」」（有搜索词时「匹配 M / 共 N 个品种」）；下方按板块分组的卡片网格；每卡显示名称、交易所 tag、代码、最新价、带符号涨跌幅、来源徽标、迷你走势（`GET /api/market/instruments` + SSE `md.quotes.batch`，5s `GET /api/market/quotes` 兜底）。 | 现状如左侧所述；PR-08 截图/S-02 已核，U-10 计数联动，F-80-C2 徽标已接；2026-11-18 批量行情已提交 `75e73a1`（后端）/`4a530e5`（前端）。 |
| 2 | 首次进入时观察加载过程。 | **仅首次无品种时**显示骨架卡（`data-testid="market-loading"`），不渲染真实卡片；数据到达后骨架消失、卡片出现。已有品种时的任何刷新（`loading=true`）都**不再遮罩/禁用列表**，卡片始终可点击（旧 `n-spin` 会给内容加 `pointer-events:none`，已移除）。 | 现状如左侧所述；`market_view.spec.ts` 覆盖首次骨架与慢刷新可点击；`market_responsive.spec.ts` E2E 覆盖。 |
| 3 | 模拟品种列表接口失败（停 API、断网或让接口 500）。 | 页面没有错误文案或重试按钮；骨架/加载结束后显示「未找到匹配品种」（即使没有输入搜索词），看起来像搜索无结果（当前行为，见已知限制）。刷新浏览器可重试。 | 现状如左侧所述；F-19 记录该缺口。 |
| 4 | 查看没有实时行情/快照的品种卡片。 | 最新价与涨跌幅显示「--」，显示「行情不可用」徽标；迷你走势位置显示「--」或日线走势；卡片仍保留名称/交易所/代码（`quoteDisplayLast`/`quoteChangePct` 对无有效快照返回 null）。**收盘后**若仍有最后一份同源快照，则显示最近收盘价与涨跌幅 + 「已收盘」徽标（灰、不可执行），不显示为实时。 | 现状如左侧所述；F-18 13:30 复验，无行情卡片 `--` 由 F-80-C2 E2E 覆盖；closed 分支为 2026-11-17 新增。 |
| 5 | 在搜索框输入 `rb`。 | 列表按代码过滤且不区分大小写；只保留代码包含 `rb` 的品种；分组与组计数同步减少；清空输入恢复全部品种（`MarketView.vue:15-21`）。 | 现状如左侧所述；代码搜索未实测。 |
| 6 | 在搜索框输入 `螺纹钢`，再输入带前后空格的代码。 | 名称包含关键词的品种被保留（名称匹配区分大小写，中文名不受影响）；代码匹配前会 `trim`；清空后恢复。 | 现状如左侧所述；名称/空格搜索未实测。 |
| 7 | 输入一个不存在的关键词（如 `zzzz`）。 | 卡片区清空，显示居中提示「未找到匹配品种」；顶部计数随搜索联动，显示「匹配 0 / 共 N 个品种」。 | 现状如左侧所述；U-10 计数联动已修。 |
| 8 | 观察板块分组与顺序。 | 分组顺序固定为贵金属、有色、黑色、能源、化工、工业品、农副、金融、其他；空组不显示；每组标题右侧显示「X 个品种」；未收录代码归「其他」（`product_categories.ts`）。 | 现状如左侧所述；板块分组顺序未实测。 |
| 9 | 观察同一板块内的排序。 | 组内按接口返回的代码字母序排列（`known_symbols` 排序结果）；页面没有排序下拉或表头排序，无法按涨跌幅/名称排序（当前行为）。 | 现状如左侧所述；组内按代码序、无排序控件。 |
| 10 | 查看有当日分时的品种迷你走势。 | 走势优先使用 `today_closes` 并按交易分钟定位；交易日只走了一部分时曲线只占左侧一段；夜盘数据归属下一交易日、不被自然日零点截断；颜色与涨跌幅同源（涨红、跌绿、平灰）。 | 现状如左侧所述；当日分时迷你走势未实测。 |
| 11 | 查看没有当日分时、只有日线历史的品种迷你走势。 | 回退到 `closes` 最近 30 根日线，点在 x 轴均匀分布（不按交易分钟）；颜色仍由 `change_pct` 决定（`Sparkline.vue:28-41`）。 | 现状如左侧所述；日线回退走势未实测。 |
| 12 | 点击任一品种卡片。 | 跳转到 `/market/<symbol>` 详情页，详情页显示该品种；不打开新标签页；列表页状态（搜索词）在返回时由浏览器历史保留（组件重新挂载时搜索词重置）。 | 现状如左侧所述；卡片跳转未实测。 |
| 13 | 停留在列表页，观察盘中价格与走势。 | **SIM/无账号**：`md.quotes.batch` 每 200–500ms 推送全品种汇总，前端 250ms 合并后更新变动品种的价格/涨跌幅/徽标（走势固定 1s 刷新）；整批重发中内容未变的品种不重复写、不重复追加分时点。**LIVE**：TQ batch 被 F-80 拒绝成为主报价，价格实际由 5s `GET /api/market/quotes`（CTP）刷新；无 CTP 时保持 `--` + 「行情不可用」。没有「更新中」提示。 | 现状如左侧所述；F-18 13:30 复验，F-80-C2 已接（`4dfdb60`）；批量行情已提交 `75e73a1`/`4a530e5`，`market_store.spec.ts`/`quote_batch.spec.ts` 覆盖；性能证据见 `20261118/market-back-lag` 与真实夜盘 `20261118/night-live`（1.62 帧/s、86 品种、hover 1ms、点击 174ms）。 |
| 14 | 模拟 Redis 不可用、行情网关停止、SSE 断开或 quotes 接口失败。 | 列表 SSE 断开由 `subscribeStream` 自动重连；5s 轮询静默失败（catch 为空），页面无错误提示、无重试按钮；卡片显示上一次快照或 `--`，不回落日线价格冒充实时；恢复后 SSE/轮询自动继续。批量帧坏结构/订阅外品种整帧或单项忽略，不写行情。 | 现状如左侧所述；F-18 13:30 复验；重连/迟到帧/坏帧由 `market_store.spec.ts` 覆盖。 |
| 15 | 未登录直接访问 `/market`，或会话过期后刷新。 | 未登录被路由守卫重定向到 `/login`；会话过期时接口返回 401，当前页面不显示错误、列表进入空态「未找到匹配品种」（当前行为，见已知限制）。 | 现状如左侧所述；F-38 记录该缺口。 |
| 16 | 分别用普通用户与管理员登录查看。 | 两者看到相同品种列表与相同数据；没有 owner/账号过滤；顶栏账号切换不影响本页（本页不发交易类请求）。 | 现状如左侧所述；行情列表不按 owner 隔离。 |
| 17 | 在本页寻找刷新、排序、订阅入口或写操作。 | 当前没有手动刷新按钮、没有排序控件、没有「订阅/取消订阅」入口，也没有任何写操作；页面只保留搜索与点击进入详情（当前行为）。 | 现状如左侧所述；无刷新/排序/订阅/写操作。 |
| 18 | 调整浏览器窗口宽度。 | 卡片网格按 `minmax(220px, 1fr)` 自适应列数；搜索框最大宽度 360px；窄屏下卡片单列/双列，文字不溢出。 | 现状如左侧所述；D-01 待确认；`market_responsive.spec.ts` 覆盖。 |
| 19 | 打开浏览器 DevTools 的 Network→EventSource，检查列表页连接。 | 列表页只有 **1 条** SSE 连接，订阅频道是 `md.quotes.batch`（不再按 20 频道拆成 5 条 `md.tick.*` 连接）；详情页另开自己的 `md.tick.{symbol}`+`md.bar.{symbol}` 连接。 | 现状如左侧所述；`market_responsive.spec.ts`「SSE 连接数」断言；`market_store.spec.ts` 单连接断言；真实夜盘 `20261118/night-live` 实测 created=1/closed=0/active=1，URL 仅 `channels=md.quotes.batch`。 |
| 20 | 从列表进入某品种详情，再返回列表。 | 返回时不重建 86 条 sparkline/卡片（模块级缓存 + store 保留分时序列 60s）；60s 内再次进入直接复用，超时无观看才释放。详情页正在看的品种序列始终保留。 | 现状如左侧所述；`market_list_cache.spec.ts`、`market_store.spec.ts` 空闲清理用例、`market_responsive.spec.ts` 返回缓存用例覆盖。 |

## 已知限制/例外

- **列表价格只认实时快照**：SSE `md.quotes.batch`（SIM/无账号）与 5s REST 批量（兜底；LIVE 唯一有效来源）把快照写入 `market.quotes`，卡片用 `quoteDisplayLast`/`quoteChangePct` 渲染；无有效快照即 `--`，不再回退 `instruments.last_close`/`change_pct`。涨跌幅只认同源 `pre_settlement`，缺失 `--`。F-80 已提交 `4dfdb60`；F-18 13:30 运行态复验通过（依赖 `tq_stream` 新进程写入 `source`/`depth_levels`；旧进程会令 reader 判 `INVALID_PAYLOAD`）。
- **列表批量行情（`md.quotes.batch`，2026-11-18 已提交 `75e73a1`）**：`tq_stream` 每 0.4s（注释口径 200–500ms）汇总一次，**内容与上次完全相同不重发**（收盘/休市/心跳不刷屏），启动强制发一次初值；单帧含全部注册品种（当前 86），订阅失败品种以 `unavailable` 占位。每项 `quality` 规则：**非交易时段（含午休、收盘后）→ `closed`**（可展示、保留 last/pre_settlement/涨跌、`executable=false`）；交易时段内 60s 内有更新 → `display_only`；超过 60s → `stale`；无最新价 → `unavailable`。TQ 永不 `executable`（`live` 仅表示盘中可展示），LIVE 只认本账号 CTP。
- **列表 SSE 单频道 + REST 兜底**：列表页只订阅 `md.quotes.batch` 一条连接（后端 SSE 白名单对该频道做精确匹配，`md.quotes.batch.evil` 等变形 400）；断线自动重连，5s `GET /api/market/quotes` 始终保留。**LIVE 列表仍靠 REST**：batch 为 TQ 源，`mergeTickQuote` 在 LIVE 环境整条拒绝其成为主报价，价格只能由 REST（CTP）刷新；无 CTP 则 `--` + 「行情不可用」。
- **列表内存与缓存边界**：批量分时每品种最多 600 点（详情品种 3000）；分时序列驻留品种上限 128，超出按旧序列淘汰；离开列表后序列保留 60s 供返回复用，超时释放；卡片/sparkline 模块级缓存同样 60s；sparkline 1s 节流、卡片按品种引用缓存 + `v-memo`，避免 86 条路径每帧重算。
- **快照 TTL 14 天、收盘为 `closed` 而非 `stale`（2026-11-17）**：Redis 快照 TTL 为 14 天（覆盖周末/长假），**实时性不靠 TTL**，由 reader 按 age 判定（执行 120s / 展示 600s）。收盘后最后一份同源快照返回 `quality=closed`：`available=true`、`executable=false`，保留 `last`/`pre_settlement`/`change`，前端徽标「已收盘」且保留涨跌幅；盘中无新 tick 超时才是 `stale`（不显示涨跌幅）。`closed` 状态锁定：残留 executable tick 不能把它抬回实时，跨源 tick 整条拒绝。
- **行情来源不混排**：LIVE 只展示本账号 CTP 快照；SIM/无账号展示 TQ。TQ `research_only` 可展示但徽标必须标注「TQ 研究」，不可执行；`unavailable`/`stale` 不显示为实时价。**CTP 不写 canonical `md.bar`**（2026-11-22 起只写源频道 `md.bar.ctp.{symbol}`），canonical 仍由 tq_stream 仲裁发布、bar 唯一 canonical 写者仍是 tq_stream，页面 K 线/分时不受 CTP 聚合影响。F-80-C2 的 mock E2E（`market-source.spec.ts`，6 项）与截图 `backend/data/acceptance/20261112/f80-c2-ui/` 已覆盖不可用、SIM TQ、基准缺失、1 档不补、过期、列表无行情；closed 分支为 2026-11-17 新增，尚无真实页面证据。
- **加载失败无错误提示/无重试**：`stores/market.ts` 把错误写入 `error`，但 `MarketView.vue` 没有渲染该字段；接口失败与搜索无命中共用「未找到匹配品种」，用户无法区分（`MarketView.vue:66`、`99-101`）。
- **SSE/轮询失败静默**：batch 帧结构非法/订阅外品种被忽略；quotes 批量请求失败直接吞掉，只有下一次轮询或 SSE 重连自动恢复；没有新鲜度标识或「刷新失败」提示。
- **无排序/分页/手动刷新**：分组顺序与组内顺序固定；所有品种一次性渲染，没有分页或虚拟滚动；刷新只能重载页面。
- **列表 SSE 只服务展示**：`md.quotes.batch` 不是权限边界，也不参与执行；执行链（开仓/保护单/R-10）仍走 `QuoteSnapshotReader` + 后端 fail-closed。断线时页面无「已断开」提示，只表现为价格停更。
- **数据侧已知问题（回测输入不可信）**：12 个夜盘品种的 1m 数据在 2026-11-05 18:29 时点已存在 21:41–23:58 的「未来时间戳」行（实测：`ad/ag/al/ao/au/cu/ni/pb/sc/sn/ss/zn`），疑似前一交易日夜盘被错写到 11-05；同日重复行未在 1m 文件内检出，但数据可信度仍需按数据侧结论处理。受影响交易日的迷你走势/详情分时可能异常。
- **请求超时后的错误不可见**：请求层已由 P2-03 统一 `apiFetch`（默认 15s 超时）；超时/失败仍不渲染错误，页面可能停在骨架屏或空态，只有刷新浏览器可重试。
- **B-004 / B-005 soak 未执行**：M4-F-2 24h SHADOW soak 与最终综合 soak 均为 TODO；本页依赖的行情/网关长时间稳定性没有 soak 证据。
- **走查时代码版本**：行情 API 由 `api_dashboard` 提供（进程 2026-11-05 12:33 启动，晚于 `router/market.py` 的 2026-10-29 修改），本页接口行为代表当前代码；实时数据是否新鲜取决于 `md_gateway`/`tq_stream` 运行状态，不由本页代码决定。
- **无写操作**：本页不存在提交/订阅/交易按钮，因此没有写操作三态可走查；订阅联动只在详情页 `/market/:symbol` 内发生。
