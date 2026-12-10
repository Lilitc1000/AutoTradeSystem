# 回测（/backtest）功能基线

> **需求状态以 `docs/features/requirements/current.md`（`v2 FROZEN 2026-11-14`）为准**
> （相关条目：R-11/R-17/R-20/R-21/R-23 等）。**2026-12-04 批次 3 后：R-11.9（扫描多信号周期 +
> 单执行周期）与 R-11.12（报告周期/换月 meta）已 `VERIFIED_DONE`（PASS(SIM)，回测离线批次，
> 不要求真实 CTP T3）**；R-11 整项 11 VD / 0 PARTIAL / 1 SUPERSEDED。
> 冻结口径：品种选择按门槛三组（10 万 / 50 万 / 散户可做）、默认散户组高+中、前端不显示 `NO_GATE`。
> **多周期多规则（R-23）设计契约见 `docs/features/strategy-ir-and-runtime.md`**：`STRATEGY_PLAN` + `Strategy IR v1` / `CODE`，
> 规则 = 多周期条件树 + 命名状态机 + 动作 + 执行/冷却；`next_open` 单根窗口、无 TTL。
> **R-23.1～R-23.8 均已 `VERIFIED_DONE`（PASS(SIM)）**；本文描述的是**当前**回测行为（含 IR 多周期回测与 IR/CODE 参数扫描）。

> 当前代码事实（2026-12-04 批次 3 后）：`/backtest` 与 `/backtest/:runId` 已分离；成交行可点击定位 K 线；
> 详情头按钮同一行；新建弹窗有可选起止日期，列表/详情显示后端实际区间；详情顶部有一行压缩摘要条；
> **扫描对 IR/CODE 最新 runnable 版本均可使用**：CODE 为多信号周期（1–4 多选）× 参数网格 × 单执行周期，
> `execution_interval` 真实参与成交，候选线性串行、不并行持仓，`signal>=execution` 快执行、`signal<execution` 支持慢执行
> （A2c：pending + 下一根 execution bar open 截断重确认后成交，非 422）；IR 为 **int 参数网格**，品种/信号/执行周期以版本 PLAN 冻结为准，
> 候选数 = 网格组合（不乘信号周期），不复权、前端不显示复权项；两者请求体均为 `signal_intervals[]` + `execution_interval`，不提供单值 `interval` 控件；
> **API 只投递，候选在 `backtest_worker` 执行（CODE 走 bwrap，IR 直接执行 `IrBacktestEngine`，API 无 SYS_ADMIN）**；
> **报告详情显示执行周期/信号周期/换月三态，历史报告显示「不适用（历史任务未记录）」**。
> 证据 `20261114/b2*`、`20261115/b6`、`20261115/b6-retest`、`20261115/b65`、`202612/batch3/{a0..a4,a2c}`、
> `20261203/batch3-backtest`、`20261204/batch3-backtest`；实现提交 `cbe27c5`、`a69e281` 与批次 3 工作区改动（未提交）。

## 功能描述

`/backtest` 是回测任务列表页：展示当前用户最近的任务（run_id、状态、品种、进度、创建时间），点击任务进入 `/backtest/:runId` 详情页；详情页展示报告摘要、权益曲线、K 线买卖点、换月事件与逐笔交易明细；支持新建回测（使用策略 `current_version`，默认策略为普通 CODE 用户策略）、取消运行中任务、任务对比、IR/CODE 策略参数扫描（CODE：多信号周期 × 参数网格 × 单执行周期；IR：int 参数网格、品种/周期按 PLAN 冻结；候选线性执行，可选日期范围），以及导出 JSON/CSV。任务创建只入队并立即返回，实际执行由 `backtest_worker` 完成。

**数据来源**

- 任务列表：`GET /api/backtest/runs?limit=50`；后端按 `created_at desc` 返回最近任务，普通用户只返回本人，管理员返回全部（`backtest.py:135-153`）；`RUNNING` 任务的 `progress` 实时读 Redis（`backtest_service.py:230-239`）。
- 新建任务：`POST /api/backtest/jobs` 返回 202 + `{run_id, status: PENDING}`，写入 `backtest_runs` 后 `LPUSH` 到 Redis 队列；`backtest_worker` 执行状态机 `PENDING → RUNNING → SUCCEEDED/FAILED/CANCELLED`（`backtest.py:65-101`、`backtest_service.py:190-238`）。
- 回测区间（R-11.3）：请求可选 `start_date`/`end_date`（`YYYY-MM-DD` 自然日、含起止；缺省/`null` = 全部历史）。创建时只校验参数与「起 > 止 → 422」；**区间内无数据或不足 2 根 bar 不在创建时拒绝**，任务仍 202 入队，由 worker 抛 `ValidationError` 异步失败（`FAILED`，`error` 含品种、区间与根数）。数据加载按 `bar.ts` 自然日过滤；**回测与策略回测均** `RollBook.within(start, end)` 裁剪（同源加载，见下条「换月事件」），区间前换月不会在区间首根被批量执行，`roll_count`/`roll_events` 只统计区间内事件。**`/scan` 同样接受 `start_date`/`end_date`（B6.5）**：同步扫描按日过滤，逆序 422「起始日期不能晚于结束日期」，区间无数据 422「无 day 历史数据」，不足 2 根 422；**请求体为 `signal_intervals[]`（1–4，去重按分钟升序）+ 单值必填 `execution_interval`（真实参与成交），`extra="forbid"` 不接受单值 `interval`，`signal>=execution` 走快执行、`signal<execution`（执行周期慢于最短信号周期）走慢执行 pending + 重确认（A2c，**不再 422**），慢执行缺前序数据返回 `SCAN_DATA_MISSING(cycle=confirmation)`；候选 = 信号周期 × 参数网格，线性串行、不并行持仓；单候选失败返回 `failures` + `partial=true`，0 成功 422 `SCAN_ALL_CANDIDATES_FAILED`**。列表/详情 `start_date`/`end_date` 为**后端实际区间**（创建时=创建时刻，完成后=权益首尾），前端按浏览器本地日显示 `YYYY-MM-DD`，缺失 `--`（`backtest_display.ts`）。
- 换月事件（R-11.13）：回测（含 `/scan`）与策略回测**同源**加载 `roll_events_validated.json`（文件不存在回落 `roll_events.json`），统一经 `backtest_service._load_scoped_roll_book` 按 `start_date`/`end_date` 裁剪；事件文件损坏不再静默降级为空 book，直接 `ValidationError` → 任务 `FAILED`。触发时点 = **事件所属交易日的首根 bar**（`trading_day_of(bar.ts) == trading_day_of(event.ts)`；有夜盘品种落在前一自然日 21:00、无夜盘商品落在 09:00、金融 CFFEX 落在 09:30；CFFEX 09:25 集合竞价不生成事件），**仅按交易日首根锚点判定，`bar.contract` 变化不触发**。`roll_events`/`roll_events_validated` 中 CFFEX 锚点为 09:30（只影响 `ts`，不影响价格）。执行价全部取自主连 bar：平旧 = 前一根 bar `close`，开新 = 该根 bar `open`（`price_source="bars"`）；事件里的 `old_price`/`new_price` 降级为参考，只记录 `event_price_diff`/`event_price_diff_pct`，任一腿偏差 >5% 才记 `price_check="suspicious"`（不阻断）。`roll_cost` 只含平/开两腿手续费；换月基差（`basis` = 实际开新价 − 实际平旧价）由真实平/开自然进 PnL，**主连回测含换月基差损益**，不单列价差成本项。合约归一：`rbl8` 等非月份合约统一为 `{symbol}9999`；同品种同一时刻只允许一个合约持仓，违反 fail-closed（记 `OPPOSITE_POSITION`/`CONTRACT_CONFLICT` 风险事件，不抛异常中断任务）。报告新增 `roll_count`/`roll_executed_count`/`roll_applicable`/`roll_status`/`roll_reason`/`roll_gap`/`roll_basis`/`period`，并以三态区分 `NO_ROLL_DATA`（事件文件缺失）/`NO_EVENT_DATA`（该品种无事件 key）/`NO_EVENT_IN_RANGE`（有 key 但区间内 0 条）。失败分层：数据层归一不合法抛 `ValidationError`（任务 `FAILED`），运行层报单前记风险事件并拒单，broker `on_bar` 兜底拒反向 OPEN；三处都不得让 `InvariantViolationError` 冒到任务状态。同一收盘事件内 `_apply_fills` 按 `(offset is OPEN, 提交序号)` **稳定排序**，同类保序、先平后开。
- 任务详情：`GET /api/backtest/runs/{run_id}`；报告：`GET /api/backtest/reports/{run_id}`（`report` JSONB 摘要 + `backtest_trades` 明细）；权益：`GET /api/backtest/runs/{run_id}/equity?max_points=2000`（Parquet `backend/data/backtest/{run_id}/equity.parquet`；**唯一来源为 Parquet，无文件返回空曲线，不回退 `report.equity_curve`**）。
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
- 权限与配额：普通用户每日回测任务数默认 20，超限 422；管理员绕过配额；扫描仅管理员且**不占每日回测配额**；非本人任务返回 404（`quota_service.py:145-153`、`backtest.py:61-63`）。

**页面联动**

- 策略库版本是策略回测的输入；回测不会修改策略。
- 报告中的换月来源（TDX/tqsdk/mapping 例外）与数据管道 `roll_events_validated.json`/`roll_events.json` 对应，未验证事件会在页面顶部提示。回测与策略回测加载同一份事件、同一区间裁剪（`_load_scoped_roll_book`），差异只在执行/复权路径；报告的三态字段（`roll_status`/`roll_reason`）与逐条 `roll_events` 已由后端返回，前端换月三态文案已接入 `features/backtest/reportMeta.ts`。
- 任务列表与报告只读；回测结果不写交易账本，也不产生真实订单。

## 操作走查清单

| # | 操作 | 预期 | 现状与证据 |
|---|---|---|---|
| 1 | 登录后打开 `/backtest`。 | 页头标题「回测」、副标题、右上「对比」「刷新」「新建回测」；任务列表展示最近任务（run_id、状态 tag、品种、进度、创建时间）；点击任务行跳转 `/backtest/:runId`（`BacktestView.vue` 列表/详情分离）。 | 2026-11-15 B2 真实浏览器：listUrl `/backtest`、detailUrl `/backtest/<run_id>`。 |
| 2 | 当前用户没有任何回测任务。 | 列表区显示「还没有回测任务」；「新建回测」「刷新」仍可用。 | 现状如左侧所述；无任务空态未实测。 |
| 3 | 模拟任务列表接口失败。 | 页面顶部出现 error alert（可关闭，无重试按钮）；列表保留上一次结果或空态；2.5s 轮询会持续重试并可能反复刷新错误提示（`refreshRuns`、`560-577`）。 | 现状如左侧所述；D-06 反馈待确认。 |
| 4 | 点击「新建回测」，默认使用用户默认策略（普通 CODE 用户策略）。 | 弹窗字段：策略（默认用户默认 CODE 策略）、品种（分组树多选，默认高/中流动性）、周期（日线/15m/1m）、**回测区间（可选，起/止日期）**、初始资金、单笔风险比例/止损倍数；**固定使用策略 `current_version`（最新版本），不提供历史版本选择**；信号周期、执行周期（1m/3m/5m）与**按版本 `params_schema` 渲染的参数表单（无 JSON 文本域）**。 | B6 真实浏览器：日期控件可见、正序提交请求带 `start_date/end_date`（`ui/01-create-request-body.json`）；默认策略为普通 CODE 用户策略，参数按 schema 表单渲染。 |
| 5 | 起始日期晚于结束日期时提交。 | 表单即时提示「开始日期不能晚于结束日期」，提交按钮不发出 POST；直接调 API 返回 422「起始日期不能晚于结束日期」；日期格式非法 422。 | B6：`ui/02-create-reversed-blocked.png`（无 POST）、`08-backtest-reversed.json`、`09-backtest-invalid-format.json`；b6-retest E2E B6-1 真实 API 422。 |
| 6 | 填写合法参数提交策略回测。 | `POST /api/backtest/jobs` 返回 202；toast「回测任务已提交」；弹窗关闭、列表刷新并自动选中新任务；新任务状态 `PENDING`、进度 0%，报告区暂为空（`submitCreate`、`selectRun`）。 | 实测：backtest-20261106-0120 提交 202、`RUNNING→SUCCEEDED`。 |
| 7 | 提交策略回测。 | 使用策略 `current_version`（不提供历史版本选择）；信号周期默认 `15m,60m`；参数按版本 `params_schema` 渲染为表单，未声明 schema 时使用版本默认参数；信号周期留空时后端 422「CODE 版本回测必须选择至少一个信号周期」，错误显示在页面顶部、弹窗不关闭（可能被遮罩挡住）。 | 实测：backtest-20261106-0120 策略回测 16/16 命中 bar。 |
| 8 | 触发创建校验、每日配额或队列故障。 | 品种为空、资金/风险/止损非法由后端 422；普通用户当日超过 20 个回测任务返回 422；Redis 队列不可用返回 503「回测队列不可用，请稍后重试」；三种错误都写页面顶部 alert，弹窗保持打开（当前行为）。 | 现状如左侧所述；D-05 反馈待确认。 |
| 9 | 观察运行中任务的进度。 | 列表任务 tag 与行内进度按 2.5s 轮询刷新；选中任务头部显示进度 tag（PENDING/RUNNING）；RUNNING 时权益曲线随轮询增长；页面没有进度条动画、预计剩余时间或开始/结束时间展示（`BacktestView.vue:560-577`、`642-643`）。 | 实测：2.5s 轮询进度刷新正常。 |
| 10 | 对 `PENDING` 或 `RUNNING` 任务点击「取消」。 | 按钮只在 PENDING/RUNNING 显示；点击无二次确认；toast「已提交取消」；PENDING 立即变 `CANCELLED`，RUNNING 需等 worker 在检查点退出、期间可能仍显示 RUNNING；列表与详情随后刷新（`cancelRun`、`backtest_service.py:241-262`）。 | 现状如左侧所述；D-06 反馈待确认。 |
| 11 | 查看失败任务。 | 状态 tag 为 `FAILED`，详情顶部显示 `run.error` 红色 alert；没有报告指标、交易明细与权益曲线；页面没有「重试」按钮，只能新建任务（`BacktestView.vue:651`）。 | 现状如左侧所述；FAILED 任务展示未实测。 |
| 12 | 查看成功任务报告指标。 | 详情顶部先有一行摘要条（总收益/最大回撤/夏普/胜率/交易数 + 区间 + 换月 N，次要信息 tooltip）；其下六张指标卡：总收益（带 %，正数红、负数绿）、最大回撤（固定绿色 %，模板用 `text-down`）、夏普（3 位小数）、胜率（%）、交易数、换月次数；数值为空显示「-」。 | B6：`ui/04-detail-1440-trades.png`（摘要 5 项 + 6 指标卡）；760 宽 `ui/06-detail-760.png` 断言无横向滚动；b6-retest E2E B6-2。**批次 3：详情新增执行周期/信号周期/换月 meta 行（`backtest-meta-execution/signals/rolls`）；换月三态与历史 fallback 见「报告 meta（R-11.12）」段。** |
| 13 | 查看换月提示与换月事件表。 | `roll_unverified > 0` 显示 warning、`roll_tqsdk > 0` 显示 info、`roll_mapping_exceptions > 0` 显示 warning 三条 alert；换月事件表显示时间、品种、旧合约 → 新合约、旧价、新价、来源 tag（TDX/tqsdk 边界价/mapping 例外）（`BacktestView.vue:652-660`、`696-714`）。 | 现状如左侧所述；换月提示/事件表未实测。后端已按 R-11.13 返回 `roll_status/roll_reason/roll_count/roll_executed_count/roll_gap/roll_basis/period` 与逐条 `roll_events`（`exec_ts`/`price_source`/`basis`）；前端三态文案与「不适用」展示已由批次 3（R-11.12）实现（`backtest-meta-rolls`）。 |
| 14 | 查看权益曲线。 | 使用 echarts 时间轴折线，绘制 `equity.parquet` 降采样后的最多 2000 个点；有数据时显示面积图，无数据时只显示空坐标轴、无「暂无数据」文案；RUNNING 任务每 2.5s 追加刷新（`drawEquity`、`BacktestView.vue:671-677`）。 | 实测：权益曲线/权益点齐全。 |
| 15 | 查看 K 线 / 买卖点。 | 顶部可选品种（来自任务 universe）与周期（日线/60m/15m/1m）；图上标记开多 `B`（红）、开空 `S`（绿）、平仓「平」（橙）、换月「换/例/T」；**点击交易明细行后切到 K 线 Tab，并聚焦该笔成交对应 bar**；成交时间必须落在当前已加载的 bar 上才显示，1m 仅加载 5000 根（`markers`、`focusTs`、`KLineChart.vue`）。 | 2026-11-15 B2-retest：两笔 2015 成交真实 chart `inRange=true`，视窗滚到 2015；历史走查见黄线为 MA5、单根 K 未生成（F-74/R-18）。 |
| 16 | 查看交易明细表。 | 列为时间、品种/合约、方向（多/空）、开平（开/平）、手数、价格、手续费、盈亏；按成交时间升序；盈亏红涨绿跌；**点击行切换到 K 线 Tab 并定位该笔成交**；0 笔时只显示表头与「0 笔」，没有单独空态（`BacktestView.vue`）。 | 2026-11-15 B2-retest 真实浏览器点击两行均定位成功。 |
| 17 | 点击「导出 JSON」。 | 按钮只在 `report` 存在时显示；下载 `<run_id>.json`，内容包含当前 `run` 摘要、`report`、`trades`、`equity` 四个字段；失败任务或报告未加载时按钮不存在（`exportReport`）。 | 现状如左侧所述；导出 JSON 未实测。 |
| 18 | 点击「导出 CSV」。 | 按钮只在 `trades.length > 0` 时显示；下载 `<run_id>-trades.csv`，UTF-8 BOM，表头为 `ts,symbol,contract,direction,offset,quantity,price,commission,pnl`；只导出交易明细，不含权益曲线（`exportTradesCsv`）。 | 现状如左侧所述；导出 CSV 未实测。 |
| 19 | 在 IR/CODE 策略成功任务上点击「参数扫描」。 | 按钮在策略最新版本为 **IR 或 CODE 且 `runnable`** 且报告存在时显示；弹窗预填当前任务品种（分组多选，可全选/清空）、**信号周期（多选 1–4 个）与执行周期（单值，真实参与成交）**、基础参数（读取当前任务 `config.params`）、资金/风险/止损与可选起止日期；**扫描字段与网格由该版本 `params_schema` 动态生成，只接受整数（int）字段**；网格为结构化行，值用逗号/空格分隔整数，按 schema `min`/`max` 校验（越界不发请求），最多 2 个参数；**`signal<execution` 允许提交并显示慢执行提示**；候选 = 信号周期 × 网格实时预览，超 100 组阻断；**IR 版本时品种/信号/执行周期只读展示 PLAN，不显示复权控件，候选数 = 网格组合（不乘信号周期），无 int 参数禁用提交**；扫描为同步 HTTP（API 校验/投递，`backtest_worker` 内执行；CODE 走 bwrap、IR 直接执行 `IrBacktestEngine`），期间按钮 loading、可取消等待（只停前端等待，后端继续）；结果行同时标注信号周期/执行周期/候选序号，单候选失败独立列表（`partial=true`），0 成功 422；普通用户点击会被后端 403，错误显示在页顶。 | **B6.5 真实浏览器 + 真实 API**（表单化/日期/权限基线）+ **批次 3**：`backtest_multitimeframe_scan` **3 passed**（多信号周期 + 单执行周期请求/结果两周期/失败列表、数据缺失 422 不伪装候选失败）、`20261203/batch3-backtest/scan-*.png`、`202612/batch3/a3/A3_REPORT.md`（线性 `max_active_candidates=1`、稳定排序/可复现、单值 `interval` 请求 422、`signal<execution` 慢执行 pending/重确认，非 422）；**S10 IR**：`backtest_scan_permission.spec.ts` **3 passed**（IR 入口/PLAN 只读/无复权/候选数；页面 mock API），真实 IR 引擎由后端 `test_scan_ir.py` 集成测试覆盖。 |
| 20 | 勾选 2–3 个任务后点击「对比」。 | 每行左侧 checkbox 勾选；少于 2 个时按钮禁用；超过 3 个时 toast「最多同时对比 3 个任务」；对比弹窗按任务列显示总收益、最大回撤、夏普、胜率、交易数、换月 verified/unverified、策略/版本；缺失指标或未完成任务显示「-」（`toggleCompare`/`openCompare`）。 | 现状如左侧所述；任务对比未实测。 |
| 21 | 查看历史任务与刷新行为。 | 列表只请求最近 50 条，没有分页、搜索、筛选或删除；更早任务无法从页面打开；选中任务后点击「刷新」或等待轮询，左侧列表刷新但右侧详情保持已加载内容；若选中任务不在最新 50 条内，轮询不再更新其详情（`runs()`、`refreshRuns`）。 | 现状如左侧所述；历史任务/刷新语义未实测。 |
| 22 | 分别用普通用户与管理员登录，并尝试访问他人任务。 | 普通用户只看到本人任务，非本人任务详情/报告/权益/取消返回 404；管理员看到全部任务；普通用户每日最多 20 个任务（超限 422），管理员不受限；扫描仅管理员（前端按钮按角色隐藏；后端非 admin 返回 403）。 | 现状如左侧所述；F-28/F-60 已复验。 |
| 23 | 观察轮询与请求挂起。 | 每 2.5s 的 `refreshRuns` 静默刷新，不再把列表 `loading` 置真、不再周期性闪 spinner（F-26）；请求层统一 15s 超时/`AbortSignal`（P2-03，`cb05621`），页面级取消按钮仍属 U-07。 | 现状如左侧所述；F-26/P2-03 已接。 |
| 24 | 在页面上寻找日期范围、重试、删除入口。 | **起止日期已提供**（新建弹窗与参数扫描弹窗，留空=全部历史）；**没有**失败重试按钮、没有删除任务入口；失败任务只能新建。 | B6 已实现新建日期范围（R-11.3）；B6.5 已补扫描日期范围；重试/删除仍缺口（F-59）。 |

## 慢执行 pending（A2c，批次 3 增量）

> 后端 `trading/application/pending_execution.py` + `builtin_signal_runtime.py`；前端慢执行提示/结果视图/pending 统计。证据 `backend/data/acceptance/202612/batch3/a2c/`、`backend/data/acceptance/20261204/batch3-backtest/`。

- **合法区间**：`signal>=execution` 走快执行（信号周期收盘产生、下一根执行 bar open 成交，无 pending）；`signal<execution`（信号周期慢于执行周期）**合法**，走慢执行，不再 422。
- **等待与入册**：signal 在信号周期收盘产生后先进入 pending 队列；execution bar open 时按 `created_ts <= exec_bar.ts` 入册；单 `(instance,symbol,rule)` 键唯一，同一时刻最多一个 pending。
- **重确认（无未来函数）**：确认使用 **execution bar open 之前截断**的信号输入，`confirmation_input_ts <= decision_bar_ts`；下一根 execution bar open 校验「趋势仍成立 / ATR 止损仍触及」，默认 fail-closed，通过后按该 execution bar open 成交（`fill_ts = decision_bar_ts`、`fill_price = exec open`），重复运行结果一致。
- **失效丢弃与优先级**：等待期间被新信号覆盖/反向记 `SUPERSEDED`；换月先取消记 `CANCELLED_ROLL`；风控拒单记 `RISK_REJECTED`；归属不符记 `REJECTED`；无后续 execution bar 记 `EXPIRED`（不重试、不跨日补单）；终态不可变；逐笔 `pending_audit` 与 `pending_stats`，快执行 `pending_audit` 为空、统计为零。
- **真实离线验收**：`backend/data/bars` 2025-09，rb/TA/MA × `1m→15m`/`5m→30m`/`15m→60m` **9/9 组合成功、created_total=1704**；抽样覆盖 FILLED/SUPERSEDED/INVALIDATED/RISK_REJECTED/CANCELLED_REVERSE/EXPIRED/REJECTED。**该验收为离线历史数据，非实盘、无 CTP/网络，不构成真实 CTP T3**；`CANCELLED_ROLL` 在该真实样本未触发，仅由固定样本用例覆盖，不以真实数据冒充。
- **门禁**：定向 pytest **150 passed**、ruff/mypy 通过、快执行对拍 A2b `diffs=0`；后端 `r0f` **4102 passed**；前端 `vue-tsc -b` 0 error、全量 Vitest **103 files/1083 tests**；UI 复审通过、reviewer 通过。

## 报告 meta（R-11.12，批次 3）

> 后端 `trading/application/report_meta.py` 统一三路报告（历史任务 `runner.run_backtest`、CODE `build_strategy_report`、IR `build_ir_report`）；前端 `features/backtest/reportMeta.ts` 纯函数展示。证据 `202612/batch3/a4/`、`20261203/batch3-backtest/report-meta-*.png`。

- **周期字段**：`execution_interval` + `signal_intervals[]`，并附 `execution_interval_applicable` / `signal_intervals_applicable`。历史任务由 bar 的 `interval_minutes` 推导（标准标签 `1m/3m/5m/15m/30m/60m/4h/day`，不再生成 `1h`）；CODE/IR 用任务/快照真实值；无法推导时 `applicable=false`，前端显示「不适用（历史任务未记录）」。
- **换月四态**（三态语义 + 真实事件）：`UNAVAILABLE/NO_ROLL_DATA`（事件文件缺失）、`NOT_APPLICABLE/NO_EVENT_DATA`（该品种无事件 key）、`APPLIED/NO_EVENT_IN_RANGE`（有 key、区间 0 事件）、`APPLIED`（真实事件）；`roll_mode=none` 为 `NOT_APPLICABLE/ROLL_DISABLED`。统一输出 `roll_count`/`roll_executed_count`/`roll_applicable`/`roll_status`/`roll_reason`。
- **历史 fallback**：旧报告 JSONB 缺字段时**后端不补值、不伪造**；前端显示「不适用（历史任务未记录）」，不得用 `-`/`0` 冒充。仅存在 `roll_count` 的旧报告显示次数并标注「历史任务未记录适用性」；连 `roll_count` 都没有则显示「不适用（历史任务未记录）」。
- **证据**：后端 `test_report_meta.py` 10 passed、受影响 137 passed；前端 `report_meta.spec.ts` + `backtest_scan.spec.ts` 32 passed；E2E 新报告三态 + 历史 fallback 通过；`r0f` 4080 passed（批次 3 门禁）。

## 已知限制/例外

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
- **backtest_worker 运行版本可能落后**：容器进程 `python3 -m futures_trading.processes.backtest_worker` 启动于 2026-11-03 14:50:25，晚于 `backtest_service.py`（11-03 10:45）但早于 `backtest_broker.py`（11-03 14:51）和 `signal_pipeline.py`（11-03 16:42），且任务约定标注为旧代码；走查看到的执行结果/进度/报告可能不代表当前源码。任务提交与报告读取走 `api_dashboard`（进程 2026-11-05 12:33，路由源码 11-03），与本条无关。
- **B-004 / B-005 soak 未执行**：M4-F-2 24h SHADOW soak 与最终综合 soak 均为 TODO；回测 worker 崩溃恢复、队列长稳与内存没有 soak 证据。
- **无报告缓存/分页展示**：交易明细一次性渲染全部成交，没有分页/虚拟滚动；大任务可能造成长列表卡顿（当前行为）。
- **无任务删除/重命名**：页面上没有删除或重命名任务的操作，后端也没有对应路由。
