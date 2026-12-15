# 数据与策略系统行为基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

本文件覆盖**没有独立页面、以后台进程与数据链路为主**的功能：行情采集与落盘、数据质量维护、回测任务执行、策略运行时与沙箱、多用户配额与资源限制、长稳 soak。`/market`、`/backtest`、`/strategies` 页面已有的界面操作条目不在本文件复述；本文件只描述页面背后的进程、队列、文件与接口行为。

**覆盖范围与数据流**

- **行情源（F-80 分源）**：`tq_stream`（TQSDK → Redis 总线 + Parquet）常驻订阅全部注册品种（当前 86），**只向 TQSDK 订阅 quote + 1m K 线**（86 quote + 86 个 1m 序列），写 `md.tick.{symbol}`、`md.bar.{symbol}`、`md.quotes.batch`（列表全品种汇总，单频道）、`md:last:{symbol}`（**TQ-only**，payload 带 `source="tq"`/`depth_levels`）；3m/5m/15m/30m/60m/4h/day 由 `MultiIntervalAggregator` 从 1m **本地按精确交易 session 分桶聚合**（day 按交易日归属，夜盘归下一交易日），final 落 Parquet、forming 只发布；**day 缺窗口首根**（启动晚于夜盘 21:00/日盘首根或数据缺口）时盘中仍发 `partial=true, final=false` forming（只展示、不落盘、不驱动策略），首根完整且到收盘/backfill 后才 final；**启动 seed** 用本地 1m Parquet 当前交易日完整窗口打底，再与 TQ 200 根同 ts 合并（保留本地独有首根、同 ts 以 TQ 为准），避免 day open/high/volume 失真；1m final 仍以 TQ Kline 为准。`md_gateway` 支持 `replay` 与 `ctp` 两种源：CTP 源发 `md.tick`、账号级快照与**源频道 `md.bar.ctp.{symbol}`**（带 `source=ctp/account_id/contract`，不写 canonical/Parquet），**不发布 canonical `md.bar`**（bar 唯一 canonical 写者仍是 tq_stream，canonical 由 tq_stream 仲裁发布，避免 CTP tick 聚合覆盖 TQ final）；CTP 快照写**当前 active 账号**的 `md:ctp:last:{account_id}:{contract}`，按持仓/策略/保护单/未完成委托/手动查看动态订阅/退订，受账号 **CTP 服务窗口**（`trade_accounts.ctp_session_profile`）门控。**手动查看（MANUAL_VIEW）**是短租：打开品种详情页经 `POST /api/market/ctp/manual-view` 登记该品种主力合约，默认 TTL 60s、前端每 30s 续租，离开/切品种/切账号即停续租并自然退订；无固定 `rb2701` bootstrap，compose 的 `--symbols` 留空，期望集合完全由动态注册表决定；无权限/无 tick 由能力探测如实返回 `denied`/`no_tick`/`session_down` 等原因展示，不冒充有行情。应用读行情统一经 `QuoteSnapshotReader`：SIM 以 TQ 为主、CTP 可用时整体兜底；LIVE 只读本账号 CTP，不可用即 `quote_unavailable` fail-closed。
- **落盘数据**：`backend/data/bars/{1m,3m,5m,15m,30m,60m,4h,day,min1}/{symbol}.parquet`。`tq_stream` 实时落 1m 并由 1m 聚合落 3m/5m/15m/30m/60m/4h（落盘开关 `ATS_PERSIST_BARS`，兼容旧名 `ATS_PERSIST_MIN1`，语义是全周期；**`provisional`/`partial` 一律不落盘**，其中 day 缺首根 partial forming 只进 Redis 展示）；`maintenance` 每日 16:30 先用 `backfill.py` 补 day/1m，再由 `build_intervals.py` 从 1m 本地聚合其余周期。**`build_intervals.py` 默认合并口径是既有官方 K 优先、1m 聚合只补既有数据没有的空白 ts**（1m 缺根桶不覆盖已有行）；只有 `--replace` 才按 1m 聚合整文件重建（1m 时间约定修正后必须用）。
- **数据质量**：`maintenance` 在 backfill + build 之后执行**末根/末桶完整性门禁**（1m 末根与 3m/5m/15m/30m/60m/4h 最后桶缺失即 FAIL，跳过 lifecycle/verify，fail-closed），链路末尾再执行 `verify_data.py --cross`；问题清单只进日志，不阻断其余维护。
- **回测**：`POST /api/backtest/jobs` 只写 `PENDING` 并入 Redis 队列；`backtest_worker` 取任务、执行状态机、写 `backtest_runs`/`backtest_trades`，权益曲线落 `backend/data/backtest/{run_id}/equity.parquet`。内置策略在 worker 进程内执行；用户策略回测走 `run_sandboxed_strategy_job`（bwrap，只读行情，2048MB 上限）。
- **策略运行时**：`strategy_core --from-db` 是 supervisor，每 2 秒巡检活动实例，为每个实例拉起一个 bwrap worker；实例绑定不可变策略版本、订阅、模式、资金切片与运行期交易账号。用户代码只允许标准库 + `futures_trading.strategy_sdk`。
- **多用户边界**：策略/版本/实例/回测任务均按 `owner_id` 过滤；`quota_service` 用 per-user PostgreSQL advisory lock 做配额原子校验；沙箱内无 DB/Redis/CTP 凭据、无网络、只读源码。
- **综合 soak 未执行**：B-005 当前 DEFERRED（触发=代码冻结）；多实例长稳、崩溃恢复、内存/心跳暂无 soak 证据。

**与其他页面/进程的关系**

- `/market`、`/market/:symbol` 读取实时快照（SIM/研究 TQ `md:last:{symbol}`；LIVE 本账号 CTP `md:ctp:last:{account_id}:{contract}`，经 `QuoteSnapshotReader`）与 Parquet 历史；本文件不重复其展示/轮询条目。
- `/backtest` 的任务创建、进度、取消、报告、导出已按页面基线走查；本文件补充队列可靠性、worker 重启重排、权益文件落盘、换月数据来源等后台行为。
- `/strategies` 的版本/实例/日志界面操作已按页面基线走查；本文件补充 supervisor、沙箱限制、崩溃退避、恢复模式、代码版本绑定等运行时行为。
- `trade_gateway` 经 `QuoteSnapshotReader` 取执行源做保护单触发（SIM 读 TQ `md:last:{symbol}`、LIVE 只读本账号 `md:ctp:last:{account_id}:{contract}`；见 P2-09/F-80）；`trade_gateway` 还会按需向 `tq_stream` / CTP 订阅注册表发布订阅需求。

## 已知限制/例外

- **P1-2 12 个夜盘品种未来时间戳/重复（数据侧，P1）**：2026-11-05 的 1m 数据在 18:38 时点已包含 21:41–23:58 的未来行，涉及 `ad/ag/al/ao/au/cu/ni/pb/sc/sn/ss/zn`；实测行数 ad 130、ag/au/sc 24、al/ao/cu/ni/sn/ss/zn 114、pb 115。部分品种与 11-04 同时刻夜盘 OHLCV 完全一致（al 51、cu 34、ni 10、sn 1、zn 41 根），其余不完全一致。`build_intervals.py` 会把这些行聚合到 5m/15m/60m/4h；`verify_data.py` 没有未来时间检查，不会报出。回测/策略预热会原样读入，相关时段指标不可信。修复前不据此判回测或策略代码失败。
- **P2-1 verify_data 失败（数据侧，P2）**：最近一次维护（11-05 16:32）退出码 1；日志显示 `day/sn` high<max(open,close) 3 根、`day/wr` high<max(open,close) 2 根、`day/wr` low>min(open,close) 4 根。`maintenance.py` 只把子进程 stdout 末 3 行写日志，完整问题清单需手动执行 `python3 scripts/data/verify_data.py --cross`；校验失败不阻断后续维护，也不会自动修复。
- **B-005 综合 soak 已重定义并 DEFERRED（触发=W-MA-F+代码冻结，范围 backlog §1.1）（TODO）**：要求代码冻结后覆盖多实例/沙箱、worker 崩溃恢复、网关重启对账、日切/结算、心跳/内存；当前没有执行记录和证据，不能与 B-004 互相替代。
- **P2-09 保护单行情**：F-83 改为合约级确认，F-80 起保护单经 `QuoteSnapshotReader` 取执行源（LIVE 只读本账号 `md:ctp:last:{account_id}:{contract}`，SIM 读 TQ/整体切 CTP）；不再用品种级价格替代执行。本行只保留历史编号。
- **F-80 行情分源与 CTP 服务窗口**：`md:last` 语义是 TQ-only，CTP 只写账号级 `md:ctp:last:{account_id}:{contract}`；应用读行情统一经 `QuoteSnapshotReader`，LIVE 无 CTP 行情 `quote_unavailable` 并 fail-closed，禁止用 TQ/日线/旧价替代。**快照 TTL 为 14 天**（覆盖周末/长假，供收盘展示），实时性由 reader 按 age 判定（执行 120s / 展示 600s）；**收盘后**最后一份同源快照质量 `closed`（可展示、`executable=false`，保留 last/pre_settlement/change），`stale` 只用于盘中异常。**CTP 不发布 canonical `md.bar`**，bar 唯一 canonical 写者仍是 tq_stream（canonical 由 tq_stream 仲裁发布）；**MANUAL_VIEW** 打开品种详情动态订阅、默认 60s 短租且前端 30s 续租，无固定 `rb2701` bootstrap，无权限如实展示。账号 **CTP 服务窗口**来自 `trade_accounts.ctp_session_profile` 三档（`STANDARD`/`DAY_ONLY`/`SIMNOW_7X24`），**同时控制行情与交易连接**：`STANDARD` 工作日日盘 08:55–15:16 + 夜盘 20:55–次日 02:35、`DAY_ONLY` 仅工作日 08:55–15:16（无夜盘）、`SIMNOW_7X24` 每天 16:00–次日 09:00；三档窗口外 `md_gateway` pause、`trade_gateway` 不启动/不重连并 INFO 下次开启（`STANDARD` 亦受窗口约束）；**不按账号名/前置地址/env 猜测**。永久口径见 `system-trading.md / accounts.md`。结算自动拉取的 profile 窗口属结算功能（见 `settlements.md`），不在本文件断言。已提交 `4dfdb60`；F-18 13:30 PASS、B-013 16:00 PASS。
- **day 缺首根 partial forming**：启动晚于夜盘 21:00/日盘首根或数据缺口时，day 桶首根缺失、`open/high/volume` 会失真。盘中仍发布 `partial=true, final=false` 的 day forming 供页面实时跳动，但**只展示、不落盘、不驱动策略**（`BarAccumulator`/`StrategyRuntime`/落盘队列均过滤 `partial`）；REST `/api/market/bars?interval=day` 的 forming 同口径，官方 day 行始终优先，历史行/其他周期 `partial=false`。首根完整且到收盘/backfill 后才产出 day final 并落盘。tq_stream 启动 seed 用本地 1m 当前交易日完整窗口打底、再与 TQ 200 根同 ts 合并（本地独有首根保留、同 ts 以 TQ 为准），避免日盘重启时 day `open/high/volume` 失真；日历不可用则跳过本地 seed，day 按 partial 展示。前端 partial 只更新 `close`、不覆盖 REST OHLCV，并显示「日线数据不完整」tag。**待 13:30 日盘真实链路补验 partial→final 转换与页面提示消失。**
- **列表批量行情 `md.quotes.batch`**：`tq_stream` 以 0.4s 最小间隔汇总全品种，**内容去重**（收盘/休市/30s 心跳不重发）；启动 `force` 只发一次初值且仍去重。payload 无 `environment`，前端按当前 active 账号环境判定来源；每项带 `quality/available/executable/live`，**TQ 永不 executable**。质量口径：**非交易时段（含午休、收盘后）`closed`**，盘中 60s 内 `display_only`、超 60s `stale`，无 last `unavailable`；`change/change_pct` 只按同源 `pre_settlement` 计算，缺失为 `null`。`router/stream.py` 对频道做**精确白名单**（不是前缀），避免 `md.quotes.batch.*` 变形放行。**LIVE 列表仍靠 REST**：batch 为 TQ 源，LIVE 下被 `mergeTickQuote` 整条拒绝，不是批量行情故障。列表端 250ms 合并窗口只合并响应式写入时机，不丢同品种多帧。
- **tq_stream 订阅数量与角色卡**：`tq_stream` **只向 TQSDK 订阅 quote + 1m**（当前 86 quote + 86 个 1m 序列），3m/5m/15m/30m/60m/4h/day 全部由 1m 本地 session 聚合；不再有 86×4=344 个多周期序列订阅。`docs/agents/backend.md`/`ops.md` 已同步此口径。
- **maintenance 触发与交易日**：`maintenance.py` 的 `RUN_AT=(16,30)` 每天 16:30 触发，但 `daily_maintenance` 先 `is_trading_day`：非交易日只记 `skipped_non_trading_day` 并整条跳过，日历不可用 fail-closed。角色卡已同步，不再写“不判断交易日”。
- **lifecycle 清理的是 `min1` 而非 `1m`**：`maintenance.py` 执行 `lifecycle.py --interval min1 --days 7 --apply`，`backend/data/bars/1m` 主历史不受生命周期清理；`ops.md` 已修正。`lifecycle.py` 模块 docstring/argparse 的“tick/1m 短期保留”仍是旧文案（**代码注释债，owner=backend**）。
- **回测沙箱内存上限是 2048MB，不是 512MB**：`backtest_service.py:540` 的 `run_sandboxed_strategy_job` 显式使用 `SandboxLimits(memory_mb=2048)`；512MB 是策略实例 `SandboxProcess` 的默认值。两者 CPU 上限同为 1800 秒。回测沙箱还只读挂载 `DATA_ROOT`，无网络。
- **策略实例 CPU 上限是累计 CPU 时间**：`SandboxLimits.cpu_seconds=1800` 通过 `RLIMIT_CPU` 生效；长期运行实例的累计 CPU 达到上限会被内核终止，再由 supervisor 按退避恢复。B-004（SHADOW 24h）已 SUPERSEDED；B-005 综合 soak 已重定义并 DEFERRED（触发=W-MA-F+代码冻结），当前没有累计 CPU 是否足够的 soak 证据（不判代码失败）。
- **没有代码热更新、服务端导出、历史回测删除**：保存新版本不会影响运行实例（需要新建实例）；回测导出只在前端基于已加载数据生成；后端没有回测删除/批量清理路由。页面基线已记录 UI 侧行为，本文件只说明后台能力边界。
- **healthz 只覆盖 5 个 worker**：`GET /healthz` 只检查 `md_gateway`、`strategy_core`、`trade_gateway`、`backtest_worker`、`settlement_fetcher` 心跳；`tq_stream`、`maintenance`、`api_dashboard` 不在 `WORKER_PROCESSES` 中。tq_stream 断流时 healthz 仍可能为 ok，需要直接看容器/日志（`api_dashboard.py:47-48,89-112`）。
- **当前环境残留与空数据**：SQL 中 `backtest_runs`/`strategies`/`strategy_versions`/`strategy_instances`/`strategy_logs` 均为 0 行；Redis 队列 0，但残留 32 个回测 progress 键、3 个 cancel 键（7 天 TTL），`/tmp/m4f2_soak.log` 为旧短跑日志。这些是环境事实，不是代码缺陷；走查新建任务/实例/soak 前需用户单独授权并准备清理。
- **bwrap 云端权限未验证（B-008）**：当前开发容器内 bwrap 0.8.0 可用；云端 VM/Docker 需要 `SYS_ADMIN + seccomp=unconfined`（不能用 privileged），尚未验证，属环境阻塞。
