# 回测（/backtest）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

`/backtest` 是回测任务列表页：展示当前用户最近的任务（run_id、状态、品种、进度、创建时间），点击任务进入 `/backtest/:runId` 详情页；详情页展示报告摘要、权益曲线、K 线买卖点、换月事件与逐笔交易明细；支持新建回测（使用策略 `current_version`，默认策略为普通 CODE 用户策略）、取消运行中任务、任务对比、IR/CODE 策略参数扫描（CODE：多信号周期 × 参数网格 × 单执行周期；IR：int 参数网格、品种/周期按 PLAN 冻结；候选线性执行，可选日期范围），以及导出 JSON/CSV。任务创建只入队并立即返回，实际执行由 `backtest_worker` 完成。

**数据来源**

- 任务列表：`GET /api/backtest/runs?limit=50`；后端按 `created_at desc` 返回最近任务，普通用户只返回本人，管理员返回全部（`backtest.py:135-153`）；`RUNNING` 任务的 `progress` 实时读 Redis（`backtest_service.py:230-239`）。
- 新建任务：`POST /api/backtest/jobs` 返回 202 + `{run_id, status: PENDING}`，写入 `backtest_runs` 后 `LPUSH` 到 Redis 队列；`backtest_worker` 执行状态机 `PENDING → RUNNING → SUCCEEDED/FAILED/CANCELLED`（`backtest.py:65-101`、`backtest_service.py:190-238`）。
- 回测区间（R-11.3）：请求可选 `start_date`/`end_date`（`YYYY-MM-DD` 自然日、含起止；缺省/`null` = 全部历史）。创建时只校验参数与「起 > 止 → 422」；**区间内无数据或不足 2 根 bar 不在创建时拒绝**，任务仍 202 入队，由 worker 抛 `ValidationError` 异步失败（`FAILED`，`error` 含品种、区间与根数）。数据加载按 `bar.ts` 自然日过滤；**回测与策略回测均** `RollBook.within(start, end)` 裁剪（同源加载，见下条「换月事件」），区间前换月不会在区间首根被批量执行，`roll_count`/`roll_events` 只统计区间内事件。**`/scan` 同样接受 `start_date`/`end_date`（B6.5）**：同步扫描按日过滤，逆序 422「起始日期不能晚于结束日期」，区间无数据 422「无 day 历史数据」，不足 2 根 422；**请求体为 `signal_intervals[]`（1–4，去重按分钟升序）+ 单值必填 `execution_interval`（真实参与成交），`extra="forbid"` 不接受单值 `interval`，`signal>=execution` 走快执行、`signal<execution`（执行周期慢于最短信号周期）走慢执行 pending + 重确认（A2c，**不再 422**），慢执行缺前序数据返回 `SCAN_DATA_MISSING(cycle=confirmation)`；候选 = 信号周期 × 参数网格，线性串行、不并行持仓；单候选失败返回 `failures` + `partial=true`，0 成功 422 `SCAN_ALL_CANDIDATES_FAILED`**。列表/详情 `start_date`/`end_date` 为**后端实际区间**（创建时=创建时刻，完成后=权益首尾），前端按浏览器本地日显示 `YYYY-MM-DD`，缺失 `--`（`backtest_display.ts`）。
- 回测预热（`warmup_bars`）：请求可选 `warmup_bars`（整数 0～1000，默认 0）；>0 时要求同时给 `start_date`。static 仅 CODE 支持（static IR `warmup_bars>0` 拒绝），auto 回测的 IR/CODE 均支持（见下「自动跟踪名单回测」）；worker 对每个订阅的信号周期在 `start_date` 之前多取最后 N 根已闭合 bar，按同一 `roll_adjust`/合约映射处理，经 `runtime.preload` 写入 `ctx.bars/history` 的初始缓存；**预热 bar 不进入 `signal_bars`/`execution_bars` 时间轴、不调用 `on_bar`、不产生信号/成交/权益点**，只消除 day/均线/形态策略在样本首月的预热空窗（无 `start_date` 前历史时为空，不补造数据）。报告 `config.warmup_bars` 记录实际值；默认 0 与旧任务逐位一致。`/scan` 暂不接受该字段。
- 换月事件（R-11.13）：回测（含 `/scan`）与策略回测**同源**加载 `roll_events_validated.json`（文件不存在回落 `roll_events.json`），统一经 `backtest_service._load_scoped_roll_book` 按 `start_date`/`end_date` 裁剪；事件文件损坏不再静默降级为空 book，直接 `ValidationError` → 任务 `FAILED`。触发时点 = **事件所属交易日的首根 bar**（`trading_day_of(bar.ts) == trading_day_of(event.ts)`；有夜盘品种落在前一自然日 21:00、无夜盘商品落在 09:00、金融 CFFEX 落在 09:30；CFFEX 09:25 集合竞价不生成事件），**仅按交易日首根锚点判定，`bar.contract` 变化不触发**。`roll_events`/`roll_events_validated` 中 CFFEX 锚点为 09:30（只影响 `ts`，不影响价格）。执行价全部取自主连 bar：平旧 = 前一根 bar `close`，开新 = 该根 bar `open`（`price_source="bars"`）；事件里的 `old_price`/`new_price` 降级为参考，只记录 `event_price_diff`/`event_price_diff_pct`，任一腿偏差 >5% 才记 `price_check="suspicious"`（不阻断）。`roll_cost` 只含平/开两腿手续费；换月基差（`basis` = 实际开新价 − 实际平旧价）由真实平/开自然进 PnL，**主连回测含换月基差损益**，不单列价差成本项。合约归一：`rbl8` 等非月份合约统一为 `{symbol}9999`；同品种同一时刻只允许一个合约持仓，违反 fail-closed（记 `OPPOSITE_POSITION`/`CONTRACT_CONFLICT` 风险事件，不抛异常中断任务）。报告新增 `roll_count`/`roll_executed_count`/`roll_applicable`/`roll_status`/`roll_reason`/`roll_gap`/`roll_basis`/`period`，并以三态区分 `NO_ROLL_DATA`（事件文件缺失）/`NO_EVENT_DATA`（该品种无事件 key）/`NO_EVENT_IN_RANGE`（有 key 但区间内 0 条）。失败分层：数据层归一不合法抛 `ValidationError`（任务 `FAILED`），运行层报单前记风险事件并拒单，broker `on_bar` 兜底拒反向 OPEN；三处都不得让 `InvariantViolationError` 冒到任务状态。同一收盘事件内 `_apply_fills` 按 `(offset is OPEN, 提交序号)` **稳定排序**，同类保序、先平后开。
- 任务详情：`GET /api/backtest/runs/{run_id}`；报告：`GET /api/backtest/reports/{run_id}`（`report` JSONB 摘要 + `backtest_trades` 明细）；权益：`GET /api/backtest/runs/{run_id}/equity?max_points=2000`（Parquet `backend/data/backtest/{run_id}/equity.parquet`；**唯一来源为 Parquet，无文件返回空曲线，不回退 `report.equity_curve`**）。
- 策略拒绝原因聚合：报告新增 `signal_reject_reasons`（`{STATUS:规则码: count}`，如 `REJECTED:R05_PORTFOLIO_DRAWDOWN`、`SIZED_OUT:四层约束不足最小手数`、`IGNORED:组合已持有同向净敞口`），与 `signal_stats` 同源（`result.outcomes`）；仅聚合计数、不写逐条原因文本，旧报告缺字段不补。
- CODE 回测保护单更新：`ctx.update_protective` 声明的 `PROTECTIVE_UPDATE` 在回测本地保护单生效（按 `symbol + kind` 更新 `trigger`/`quantity`；复权信号 bar 的 `trigger_price` 先按 `_protection_price_to_raw` 换算回真实价；无匹配记 WARNING，不静默伪装成功）。与实盘父进程 DB 更新路径不同源但语义一致，用于 1R 保本等动态移损；回测仍不支持 trailing 的父进程 DB 语义。
- CODE 仓位口径：`ctx.open(lots=正整数)` 在回测按**固定手数**下单（与实盘 FIXED 对齐，不再被 ATR/风险预算放大）；`lots="risk"` 仍按 `SignalPipeline` 四层取小（`ATR × stop_multiplier`）。固定手数模式跳过 ATR 的 exposure/margin 四层上限（供 PDF 固定保证金/固定止损口径研究），风控终检（R01–R08）仍执行；应配 `stop_loss` 显式保护。
- **CODE 部分平仓（B-01，2026-12-19）**：`ctx.close(symbol, lots=N)` → `Signal.close_lots` → `SignalPipeline._emit_close` 只平 N 手（超过可平返回 `REJECTED`，不静默截断）；省略 `lots`/None 仍全平。部分成交回报后本地保护单数量按剩余持仓同步缩量（只缩不增）；SHFE 混合今昨的**全平与部分平仓一律先平昨再平今**（与实盘 `split_close_plans`、人工平仓、换月拆单同一口径）。
- **CODE 回测 resting LIMIT（B-02 P1，2026-12-19）**：`ctx.open_limit(..., price, ttl_bars)` 在信号 bar 收盘后入队，`on_bar` 要等 `broker.on_bar` 之后才提交（多周期 `on_signal_bar` 挂单，下一执行 bar 起才可成交，防同 bar 前视）；复用 broker LIMIT 撮合（买低≤limit/卖高≥limit，按限价成交，不假设排队/部分成交、跳空不改善）；TTL 按执行 bar 数，到期撤单；`cancel_order` 按 client id 撤单；换月前清旧合约挂单；成交后保护单/部分平仓缩量走既有路径。`ctx.orders` 返回当前排队/活动 resting 挂单（`status=PENDING_SUBMIT/RESTING`、`limit_price/ttl_bars/client_order_id/order_id` 扩展字段）；报告 `config["resting"]` 给出 queued/submitted/filled/expired/cancelled/cancelled_by_roll/rejected/active_at_end 生命周期计数。回测路径为 B-02 P1；LIVE/SIM 的 resting LIMIT 由 B-02 P2a/P2b 另行实现（用户限价提交、TTL、CANCEL outbox、换月/DRAINING 撤单、恢复不复活；ADR 见 `docs/research/b02-resting-entry-p2-adr.md`），两者共享 SDK/字段语义；STOP/改单/多挂单未做。
- 风控软阈值：`POST /api/backtest/jobs` 可传 `risk_limits`（`daily_loss_limit_pct`/`slice_drawdown_limit_pct`/`portfolio_drawdown_limit_pct`，各在 `(0, 1]`；缺省与 `RiskLimits` 默认 2%/15%/10% 一致）。规则 R05/R06/R07 本身**不可关闭**；研究/PDF 对齐探针传 `1.0` 近似停用熔断（阈值不可达，规则仍执行）。`BacktestJobSpec` 快照与 `to_dict()` 持久化 `risk_limits`，旧任务缺字段按默认；`/scan` 暂不支持该字段。阈值越界由 API Pydantic（422）与 `BacktestJobSpec.validate()` 双层拒绝。
- 取消：`POST /api/backtest/runs/{run_id}/cancel`；`PENDING` 直接置 `CANCELLED` 并移出队列；`RUNNING` 只写 Redis 取消标记，worker 在检查点退出（`backtest_service.py:241-262`）。
- 参数扫描：`POST /api/backtest/scan`；**同步 HTTP**、仅管理员、仅支持 **IR/CODE 策略最新版本（`runnable`）**、最多 2 个参数；请求体 `symbols`/`signal_intervals[]`/`execution_interval`/`params`/`grid`/资金/风险/止损/日期，**参数与网格由该版本 `params_schema` 动态生成，只接受整数（int）字段，网格值为整数并按 schema `min`/`max` 校验**；`signal_intervals` 1–4 个、`execution_interval` 必填；上限单参数值 ≤20、候选 ≤100；**API 只校验请求并投递到 Redis 协议/队列，实际候选在 `backtest_worker` 内执行，`api_dashboard` 不执行用户代码、无 SYS_ADMIN**。按最新版本 `kind` 分流：
  - **CODE**：`signal>=execution` 快执行、`signal<execution` 慢执行 pending 重确认（非 422），候选行带 `pending_stats`；候选 = **信号周期 × 参数网格**，线性串行（`max_active_candidates=1`）、不并行持仓、不写 DB/ownership；worker 内 bwrap 沙箱执行。
  - **IR**：候选 = **参数组合（网格组合，不乘信号周期）**；品种/信号/执行周期以版本 PLAN 冻结快照为准，请求不一致 422 `SCAN_PLAN_MISMATCH`；无 `type=int` 参数 422 `SCAN_NO_SCANNABLE_PARAMS`；网格字段被 `rule.params` 覆盖 422 `SCAN_PARAM_SHADOWED`；固定 `roll_adjust=none`，**扫描响应与页面均无复权项**；worker 内直接执行 `IrBacktestEngine`，不走 bwrap。
  - **LEGACY/NULL/不可运行版本**：422 `LEGACY_BACKTEST_READONLY`。
  - 响应含 `strategy_id`/`strategy_version`（实际值）/`signal_intervals`/`execution_interval`/`candidate_count`/`evaluated_count`/`partial`/`results[]`（每行带两周期与 `candidate_index`）/`failures[]`/`grid`；排序键 `(-sharpe,-total_return_pct,max_drawdown_pct,interval_minutes(signal_interval),params_tuple)`；前端由 `features/backtest/scan.ts` 生成。扫描不建任务、不写 DB/ownership、**不占每日回测配额**，不展示规则级扫描摘要。
- 策略下拉：`GET /api/strategies`；选择策略后 `GET /api/strategies/{strategy_id}` 取详情，**新建回测固定使用 `current_version`（最新版本），不提供历史版本选择**；默认策略为普通 CODE 用户策略；提交时携带 `strategy_id`/`signal_intervals`/`execution_interval`。
- 品种分组：`GET /api/market/instruments` 的 `liquidity_group` 三组（50 万门槛 / 10 万门槛 / 散户可做）+ 散户组评级/排名；前端 `lib/instrumentGroups.ts` 分组并显示计数，不显示内部 key（R-20/R-21/R-11.10）。
- 摘要条（R-11.5，Q12=A）：详情顶部 `.summary-strip` 一行显示总收益/最大回撤/夏普/胜率/交易数 + 区间；换月已验证/未验证、tqsdk 边界价、mapping 例外、复权方式收进 tooltip；下方原 6 张指标卡保留。
- K 线：`GET /api/market/bars?symbol=&interval=&limit=5000`（`BacktestView.vue:427-437`）；买卖点由 `trades` + 换月事件映射到 bar 起点，只有当前 K 线已加载对应 bar 时才渲染（`BacktestView.vue:471-503`、`KLineChart.vue:332-356`）。**换月标记口径（B-5）**：行情详情页的换月标记来自 `GET /api/market/roll-events`，事件 `ts` 是换月交易日首根锚点（有夜盘品种 = 前一自然日 21:00；无夜盘商品 = 09:00；金融 CFFEX = 09:30），仅用于价格校验与前端标记，**不代表执行/成交时刻**；前端 `lib/trade_markers.ts` 按「不晚于事件的最后一根 bar」吸附，**只用于展示**（回测执行在事件所属交易日首根 bar）；不可点击、加载失败不阻断行情。
- 轮询：页面每 2.5s 刷新任务列表；选中任务为 `PENDING`/`RUNNING` 时同步刷新权益曲线，任务状态变化时重新加载详情（`BacktestView.vue:560-577`）。
- 权限与配额：普通用户每日回测任务数默认 20，超限 422；管理员绕过每日回测次数配额；扫描仅管理员且**不占每日回测配额**；auto 任务另按创建者 `max_symbols_per_instance` 冻结 `member_limit`（管理员同样适用，见下）；非本人任务返回 404（`quota_service.py:145-153`、`backtest.py:61-63`）。

**页面联动**

- 策略库版本是策略回测的输入；回测不会修改策略。
- 报告中的换月来源（TDX/tqsdk/mapping 例外）与数据管道 `roll_events_validated.json`/`roll_events.json` 对应，未验证事件会在页面顶部提示。回测与策略回测加载同一份事件、同一区间裁剪（`_load_scoped_roll_book`），差异只在执行/复权路径；报告的三态字段（`roll_status`/`roll_reason`）与逐条 `roll_events` 已由后端返回，前端换月三态文案已接入 `features/backtest/reportMeta.ts`。
- 任务列表与报告只读；回测结果不写交易账本，也不产生真实订单。

## 慢执行 pending

- **合法区间**：`signal>=execution` 走快执行（信号周期收盘产生、下一根执行 bar open 成交，无 pending）；`signal<execution`（信号周期慢于执行周期）**合法**，走慢执行，不再 422。
- **等待与入册**：signal 在信号周期收盘产生后先进入 pending 队列；execution bar open 时按 `created_ts <= exec_bar.ts` 入册；单 `(instance,symbol,rule)` 键唯一，同一时刻最多一个 pending。
- **重确认（无未来函数）**：确认使用 **execution bar open 之前截断**的信号输入，`confirmation_input_ts <= decision_bar_ts`；下一根 execution bar open 校验「趋势仍成立 / ATR 止损仍触及」，默认 fail-closed，通过后按该 execution bar open 成交（`fill_ts = decision_bar_ts`、`fill_price = exec open`），重复运行结果一致。
- **失效丢弃与优先级**：等待期间被新信号覆盖/反向记 `SUPERSEDED`；换月先取消记 `CANCELLED_ROLL`；风控拒单记 `RISK_REJECTED`；归属不符记 `REJECTED`；无后续 execution bar 记 `EXPIRED`（不重试、不跨日补单）；终态不可变；逐笔 `pending_audit` 与 `pending_stats`，快执行 `pending_audit` 为空、统计为零。
- **真实离线验收**：`backend/data/bars` 2025-09，rb/TA/MA × `1m→15m`/`5m→30m`/`15m→60m` **9/9 组合成功、created_total=1704**；抽样覆盖 FILLED/SUPERSEDED/INVALIDATED/RISK_REJECTED/CANCELLED_REVERSE/EXPIRED/REJECTED。**该验收为离线历史数据，非实盘、无 CTP/网络，不构成真实 CTP T3**；`CANCELLED_ROLL` 在该真实样本未触发，仅由固定样本用例覆盖，不以真实数据冒充。

## 报告 meta

- **周期字段**：`execution_interval` + `signal_intervals[]`，并附 `execution_interval_applicable` / `signal_intervals_applicable`。历史任务由 bar 的 `interval_minutes` 推导（标准标签 `1m/3m/5m/15m/30m/60m/4h/day`，不再生成 `1h`）；CODE/IR 用任务/快照真实值；无法推导时 `applicable=false`，前端显示「不适用（历史任务未记录）」。
- **换月四态**（三态语义 + 真实事件）：`UNAVAILABLE/NO_ROLL_DATA`（事件文件缺失）、`NOT_APPLICABLE/NO_EVENT_DATA`（该品种无事件 key）、`APPLIED/NO_EVENT_IN_RANGE`（有 key、区间 0 事件）、`APPLIED`（真实事件）；`roll_mode=none` 为 `NOT_APPLICABLE/ROLL_DISABLED`。统一输出 `roll_count`/`roll_executed_count`/`roll_applicable`/`roll_status`/`roll_reason`。
- **历史 fallback**：旧报告 JSONB 缺字段时**后端不补值、不伪造**；前端显示「不适用（历史任务未记录）」，不得用 `-`/`0` 冒充。仅存在 `roll_count` 的旧报告显示次数并标注「历史任务未记录适用性」；连 `roll_count` 都没有则显示「不适用（历史任务未记录）」。

## 自动跟踪名单回测

> 用户可见行为见本节；状态/artifact 契约见 `strategy-ir-and-runtime.md §16.6`；进程与内存边界见 `system-data-strategy.md`。static/旧回测行为不变。

- **入口与品种来源**：策略 `current_version` 的 `universe.mode=auto_turnover` 时，新建回测弹窗隐藏手动品种树，显示只读「自动跟踪」条件摘要与「回测区间内按每个交易日收盘后评估的名单逐日运行…」说明；回测固定按版本冻结的 policy 重建名单，不发送手动 `symbols`、不读取向导参考名单、不回退 `default40`。未选齐起止日期时前端禁用创建并就近提示。
- **请求约束**：`POST /api/backtest/jobs` 对 auto 要求 `start_date`/`end_date` 同时给出（否则 422 `ROLLING_BACKTEST_RANGE_REQUIRED`）；`symbols` 必须省略或为空（非空 422 `UNIVERSE_SYMBOLS_FORBIDDEN`）；`warmup_bars`（0..1000）可用于 auto IR/CODE；`params.roll_source=raw_5m` 在 worker 阶段显式 `FAILED`（见下）。服务端在创建 auto 任务时读取创建者当前 `max_symbols_per_instance`（默认 10；0 允许空名单）并冻结写入请求快照 `member_limit`（客户端不指定；配额后改不影响已创建任务；旧任务缺字段视为无上限）。参数/数据错误不静默降级为固定品种或默认名单。
- **逐日重建与门禁**：对回测区间内每个交易日 T，以 `T` 的前一交易日为 `as_of` 调共享 strict resolver 得到 `T` 生效的名单；有效成员与 static 共用策略/执行门禁（§16.6）：移出品种在 T 起只禁新开/加仓/反手/限价新开，PENDING OPEN 取消、resting OPEN 撤单，已有持仓按策略退出、迟到成交为仅平仓；CLOSE/部分平仓/保护单放行。全局评估失败日沿用上一份名单并记 degraded，该日不开新仓；下一成功评估日恢复（连续失败则持续阻断）；合法零成员日为空名单日，不开新仓；区间内全部评估失败则任务 `FAILED`（`UNIVERSE_NO_EVALUABLE_DAY`）。仅平仓持仓到区间末未清完记 `exit_only_held_at_end`，不伪造成交。回测右端点严格取区间内最后一个交易日 21:00（`end_date` 落在周末/节假日时取其前一交易日 21:00），只保留 `trading_day_of(bar.ts) <= end_date` 的 bar，不把 `end_date` 21:00 起归属下一交易日的夜盘算入；元数据缺失（`NO_INSTRUMENT_METADATA`）的排除项不进候选并集（避免运行时元数据构造失败），仍保留在逐日 exclusions/评分。每日 `active/members` 按 `member_limit` 从全量合格成员中取 `total_turnover_yuan` 降序、同额 symbol 升序前 N（N=0 时为空名单）；`member_limit` 非 None 时 `counts.members` 为截取后数、`counts.qualified_members` 为全量合格数，`scores` 仅保留截取成员（`exclusions` 仍全量）；旧任务/无上限时 counts 保持原值；resolver 的合格判定/快照事实不因配额改变。
- **warmup**：auto 的 IR/CODE 均可在 `start_date` 前加载真实历史预热，只在符号进入 active 时注入；预热 bar 不产生信号/成交/权益点。曾在仅平仓清仓后**重新纳入**的品种先清空该品种行情/指标缓存再重新预热（不沿用退出前 closed/series、不把停读空档当连续历史），`warmup.actual` 按映射/过滤后实际登记根数统计；报告 `config.universe.warmup` 给出期望/实际/不足标记。static IR 仍拒绝 `warmup_bars>0`（static CODE 原有预热行为不变）。
- **报告与逐日名单**：auto 成功报告的 `config.universe` 固化 `policy_hash`、`member_limit`（冻结的成员上限；旧任务缺字段不补）、`catalog_digest(s)`、`timeline_hash`、成员并集/候选并集（成员并集按截取后名单统计，候选并集仍全量）、调整次数、`zero_member_days`、`blocked_windows`、`degraded_days`、`evaluated_days`、`gate`、`warmup`、`memory`、`exit_only_held_at_end`、`exit_only_released`、`non_pit`/`non_pit_note` 等；逐日完整成员/分数/原因/变更/blocked/degraded 落 `backend/data/backtest/{run_id}/universe_timeline.json.gz`。`GET /api/backtest/runs/{run_id}/universe` 读取该 artifact：任务不存在/不可见 404；static/旧报告 422 `UNIVERSE_NOT_APPLICABLE`；artifact 缺失/损坏/尚未生成 404 `UNIVERSE_TIMELINE_NOT_FOUND`，不伪造空表。`GET /api/backtest/runs` 与 `GET /api/backtest/runs/{run_id}` 对 auto 派生 `universe_mode/universe_policy/universe_summary`：待跑/运行中为 `GENERATING`（「名单生成中」），失败/取消且无报告为 `UNAVAILABLE`，旧行/static 保持 `symbols` 且不补字段。
- **详情 UI**：自动任务列表/详情/取消/对比显示「自动跟踪 · 成员并集数 · 调整次数」摘要（未就绪为「名单生成中」，失败保留「自动跟踪」+ 状态，不用 `-` 或空品种串）；详情新增「跟踪名单」逐日区块，默认只列有调整的交易日，可关「仅看有调整的交易日」查看每日；列为生效日期/评估日期/品种数/新纳入/移出/名单，展开显示成员（品种、准入分组、当日日均成交额），移出标「仅平仓」并说明不代表真实持仓已退出；零成员日显示「该交易日名单为空，当日不会新开仓」、区间始终为空显示整体空态；blocked/degraded 日显示对应提示；图表品种下拉取「区间内曾进入名单 ∪ 实际成交品种」，无则显示「回测区间内没有可显示品种」而不回退。手动/旧报告不显示该区块；旧自动报告缺少逐日名单时显示「不适用（历史任务未记录）」不补造。
- **参数扫描禁用**：自动跟踪策略的扫描按钮可见但禁用，常驻说明「自动跟踪策略暂不支持参数扫描…」，不打开弹窗、不发送请求；后端 `POST /api/backtest/scan` 对 auto 版本一律 422 `UNIVERSE_SCAN_UNSUPPORTED`（即使带 `symbols`），不启动候选、不落库；手动策略扫描（含最新版本/管理员/仅 IR/CODE、慢执行等）不变。
- **内存预算与 raw_5m**：auto 回测不构造「全候选并集 × 全区间」事件/分钟数据，只对曾 active/仅平仓的品种惰性加载；按峰值并发活跃数 × 窗口估算常驻，预算环境变量 `ATS_ROLLING_BACKTEST_BUDGET_MB` 默认 **1536 MB**；超预算直接任务 `FAILED`，错误含 `ROLLING_BACKTEST_MEMORY_LIMIT`，不依赖 OOM、不静默退回全量加载。auto CODE 回测显式拒绝 `params.roll_source=raw_5m`（任务 `FAILED`，全候选 5m 预加载与流式边界冲突；使用默认主连/`validated` 换月源）；auto IR 不读取该参数；研究侧 `raw_5m` 口径不在 API 自动回测中支持。
- **非 PIT 警示**：回测用「当前」注册表、资格分组映射（生效日 2026-11-15）与当前合约乘数重建历史名单，存在幸存者/资格/乘数偏差；报告 `config.universe.non_pit_note` 与逐日名单均带该提示，不能把结果当 PIT 历史结论。2026 数据不用于验证/研究验收；验证性回测 `end_date` 必须 ≤ 2025-12-31（当前数据/预览可用当前日期）。真实 CTP 端到端未验证，不代表实盘已就绪。

## 已知限制/例外

- **自动跟踪回测边界**：自动回测按逐日重建名单执行（见上「自动跟踪名单回测」）：必须显式起止日期、禁传 `symbols`、不支持 `/scan`（422）、CODE `roll_source=raw_5m` 不支持且受 `ATS_ROLLING_BACKTEST_BUDGET_MB`（默认 1536 MB）预算约束；名单历史用当前注册表/资格映射/乘数重建，**非 PIT**；不回落默认40、不把 `required_data=[]` 当无需数据。模板 `template_key + universe_policy` 生成的 auto 版本同样适用；旧 static PLAN 的回测/报告/扫描行为与 hash 不变。
- **预热边界**：预热只取回测区间之前的真实历史；若 `start_date` 早于该周期数据起点（如旧样本 2022-12 的 day/30m 全品种覆盖不足），该周期仍会预热不足，不能补造；预热 bar 不参与撮合/权益/roll 事件计数；static 仅 CODE 回测支持（static IR 拒绝 `warmup_bars>0`），auto IR/CODE 支持并由报告记录期望/实际根数；`/scan` 不支持该字段。
- **回测规模/内存边界**：`Bar` 为 `slots=True`（降低单根内存）；CODE 回测/扫描沙箱上限 **3072MB**（容器内存 4GB）。当前实测 **30 品种全年 5m 单次可跑**、**8 品种全年 1m 可跑**；30 品种全年 1m 单次仍超出 3GB（分 4 批 1m 可行但未全量验证）。大样本建议按 8/8/8/6 分批；内存失败表现为沙箱 `MemoryError` → 任务 `FAILED`。
- **任务列表只显示最近 50 条**：前端固定 `limit=50`，没有分页、搜索、按状态筛选或删除；更早任务无法从 UI 打开（`api/backtest.ts` 的 `runs(limit=50)`）。后端支持 `limit` 1–200，但页面未暴露。
- **区间内无数据 = 异步失败，不是创建失败**：日期区间过滤后无 bar 或不足 2 根时，`POST /api/backtest/jobs` 仍返回 202，任务在 worker 阶段变 `FAILED`，`error` 形如「品种 rb 在 2015-01-01 至 2015-03-31 内无 1m 历史数据」。用户需在列表看到 FAILED 后自行调整区间；页面没有创建前的数据可用性预检。
- **页面「区间」是实际数据首尾，不等于所选自然日**：创建时显示创建时刻，完成后显示权益首尾（可能因首个交易日/最后 bar 而偏离所选区间，例如选 2015-01-01~03-31 显示 2015-01-06~04-01）。这不是缺陷，前端不做「所选区间」单独回显。
- **扫描已支持多周期与慢执行（CODE）**：CODE 扫描弹窗为多信号周期（1–4，checkbox）+ 单执行周期；`execution_interval` **真实参与成交**；候选 = 信号周期 × 参数网格，**线性串行、不并行持仓**；`signal>=execution` 快执行，`signal<execution`（执行周期慢于最短信号周期）**支持慢执行**——signal 入 pending，下一根 execution bar open 用截断输入重确认后成交，等待期间覆盖/反向/换月/风控/过期分别记 `SUPERSEDED`/`CANCELLED_ROLL`/`RISK_REJECTED`/`EXPIRED`，**不再 422**（详见「慢执行 pending（A2c）」段）；单候选失败在结果区独立列出（`partial=true`），0 成功 422。扫描仍同步 HTTP、仅管理员、支持 **IR/CODE 最新版本**、最多 2 个参数，参数由该版本 `params_schema` 动态生成（仅 int）；API 只校验/投递，候选在 `backtest_worker` 执行（CODE 走 bwrap，IR 直接执行 `IrBacktestEngine`，API 无 SYS_ADMIN）。**IR 候选 = 网格组合（不乘信号周期），品种/信号/执行周期按 PLAN 冻结（请求不一致 422 `SCAN_PLAN_MISMATCH`），不复权、页面不展示复权项；CODE 候选 = 信号周期 × 网格，慢执行语义仅适用于 CODE。** 取消只停止前端等待（后端继续），扫描无副作用可安全重试。日期范围、品种分组多选、参数/网格表单化继续可用。
- **摘要条不做折叠**：Q12=A 只实现「一行主指标 + 次要信息 tooltip」，没有可折叠展开；1024 宽未单独截图。
- **取消无确认且不是即时终态**：点击取消立即发请求；`PENDING` 直接 `CANCELLED`，`RUNNING` 只写 Redis 标记，worker 在检查点才退出，期间页面仍可能显示 RUNNING（`backtest_service.py:241-262`）。
- **worker 重启自动重排**：启动时把遗留 `RUNNING` 任务从零重跑，最多 3 次，超限才 FAILED；页面不展示 `retry_count`，自动重试对用户不可见（`backtest_service.py:353-384`、`MAX_RETRIES=3`）。
- **错误提示被弹窗遮挡**：新建回测/参数扫描的错误写入页面顶部 `error` alert，失败时弹窗保持打开，遮罩挡住错误（`BacktestView.vue:603`、`362-388`、`239-263`）。
- **轮询每 2.5s 打开列表 loading**：`refreshRuns` 每次设置 `loading=true`，任务卡片 spinner 周期性闪动；没有请求序号/abort，慢请求可能重叠；属于与 U-01 同类的例行刷新抢注意力问题（`BacktestView.vue:296-305`、`560-577`）。
- **详情加载串行**：`loadDetail` 顺序请求 run → report → equity → bars → 绘图；任一步失败会中断后续（例如 equity 失败后 K 线不再加载），只显示页顶 error（`BacktestView.vue:397-418`）。
- **图表无空态文案**：权益曲线与 K 线区在无数据时是空坐标轴/空图，没有「暂无数据」提示。
- **买卖点受成交量窗口限制**：marker 只在当前周期已加载的 bar 上渲染；1m 只加载 5000 根，长历史任务的早期 1m 成交不会出现在图上（`BacktestView.vue:431`、`500-502`）。
- **扫描同步且仅管理员**：`POST /api/backtest/scan` 为同步 HTTP，组合多时前端一直等待（可取消等待，不取消后端计算）；支持 IR/CODE 策略最新版本、最多 2 个参数、仅管理员可用；IR 不占配额、不复权、品种/周期按 PLAN 冻结；支持可选日期范围；普通用户页面仍显示扫描按钮（`backtest.py`、`BacktestView.vue`）。
- **导出只覆盖当前已加载数据**：JSON 来自前端 `run/report/trades/equity` 内存值；CSV 只含交易明细；没有服务端导出接口，也没有导出进度/失败提示（`exportReport`/`exportTradesCsv`）。
- **对比上限 3 且不校验任务状态**：可以勾选 PENDING/RUNNING/FAILED 任务，报告缺失时对比表显示「-」；对比请求串行拉取报告，无取消（`toggleCompare`/`openCompare`）。
- **普通用户每日配额 20**：按北京时间自然日统计 `BacktestRun`；超限只返回 422，页面不展示剩余额度（`quota_service.py:145-153`）。
- **请求超时**：请求层统一 15s 超时/`AbortSignal`，长请求按 60s 或豁免；任务创建/取消/报告/扫描挂起会超时并显示友好中文错误（P2-03，`cb05621`）。
- **P2-01/P2-02 不适用**：回测不读取交易账号、不写订单账本，本页不涉及 `activeId`/下单 `account_id` 契约。
- **数据侧已知问题（回测输入不可信）**：12 个夜盘品种 2026-11-05 的 1m 数据存在未来时间戳（实测 `ad/ag/al/ao/au/cu/ni/pb/sc/sn/ss/zn`，18:29 时点已有 21:41–23:58 的行），疑似前一交易日夜盘被错写；同日重复行未在 1m 文件内检出。回测/扫描输入会包含这些异常 bar，相关时段的收益、回撤、买卖点不可作为缺陷判据，需先修数据。
- **B-005 综合 soak 未执行**：综合 soak 当前 DEFERRED（触发=代码冻结）；回测 worker 崩溃恢复、队列长稳与内存暂无 soak 证据。
- **无报告缓存/分页展示**：交易明细一次性渲染全部成交，没有分页/虚拟滚动；大任务可能造成长列表卡顿（当前行为）。
- **无任务删除/重命名**：页面上没有删除或重命名任务的操作，后端也没有对应路由。
