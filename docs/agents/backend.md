# backend 角色知识 · AutoTradeSystem

> 主 agent 派发后端任务时必读本文。本文件自足：操作性内容全部在此，
> 决策历史在 git 提交记录中（原 PROJECT.md 已归档移除），不作为操作依据。

## 仓库结构（backend）

```
backend/src/futures_trading/
├── common/             # Price/Quantity/Money + 设置/加密/品种注册表
├── trading/
│   ├── domain/         # 聚合根 + 领域服务（PositionSizer/RiskEngine）
│   ├── application/    # ports.py / dtos.py
│   └── infrastructure/ # parquet_store（行情落盘）/ backtest
├── processes/          # md_gateway / tq_stream / maintenance / strategy_core / api_dashboard
```

## 环境与命令

- 开发容器 app（SSH 2223，/workspace 挂载仓库）+ db + redis；进程容器 8 个：
  md_gateway / tq_stream / maintenance / strategy_core / backtest_worker / api_dashboard / frontend / trade_gateway
- 容器内地址：PostgreSQL `db:5432`（宿主 127.0.0.1:5432）、Redis `redis:6379`（宿主 6379）、
  api_dashboard `app:8000`（宿主 8000）、前端 `frontend:8673`（宿主 8673）
- 一次性启动：`cd /home/autotoll/repos/AutoTradeSystem && python3 scripts/ensure_env.py --env dev && docker compose -f .devcontainer/docker-compose.devcontainer.yml up -d --build`
- Windows 侧执行命令：先 `export MSYS_NO_PATHCONV=1`，再用 `ats.py exec`（见 AGENTS.md）
- 后端测试：`ats.py exec "cd backend && PYTHONPATH=src python3 -m pytest tests -q"`

## Windows/WSL 开发环境坑

- UNC（\\wsl.localhost）不能覆盖已存在文件 → 改仓库内已有文件走 WSL/容器内
- `.devcontainer/startup.sh` 不能加 `set -e`：PID 1 下任一失败会杀掉整个容器
- 脚本统一 644：chmod +x 会让 WSL 侧 git 显示 modified，以 WSL 侧 `git status` 为准
- `docker cp` 必须在 WSL 里执行（Git Bash 侧无 docker CLI，会静默失败）
- sshd 不继承 compose env：ats.py exec 已自动 source `.devcontainer/.env`

## 依赖变更（pyproject.toml 改动必读）

- 10 服务共用镜像 `devcontainer-app:latest`，依赖构建时固化 → 改 pyproject 必须重建镜像：
  `docker compose -f .devcontainer/docker-compose.devcontainer.yml --env-file .devcontainer/.env build && ... up -d`
- 验证：`docker exec devcontainer-maintenance-1 python3 -c "import <新依赖>"`
- ❌ 不要用「运行时 uv run --with 注入」当长期方案——镜像才是唯一真相源

## 时区（最容易错，全项目统一）

- 所有容器 `TZ=Asia/Shanghai`，容器内本地时间即北京时间
- 代码一律 `datetime.now()` / `pd.Timestamp.now()`，**禁止自行 +8 或 tz 转换**（会重复偏移）
- 历史：容器曾为 UTC → 夜盘 `hour>=21` 判断永不成立、00:00–08:00 交易日错一天
- 新增服务/新 compose 文件必须带 `TZ=Asia/Shanghai`，改完 `docker exec <容器> date` 确认 CST
- 例外：tqsdk kline datetime 是 UTC 纳秒纪元，走协议层转换（`tq_stream._to_beijing`），勿混淆

## K 线时间约定（标准已定，勿再讨论）

- 统一 tqsdk 约定 = 自然时间 + **START 戳**；TDX 戳是 END，导入已统一 −1 分钟
- 夜盘归属自然时间（周五夜盘 = 周五 21:00），不移动；跨零点夜盘（02:30）不动
- 大周期 resample `label="left"`，自然整点起点标注
- 日盘收盘过滤用 `hour < 21`（不要 `<=900`，会截断国债 15:15）
- 回测：当根 close 出信号 → **下一根 open 成交**（防前视）；bar 信息区间 `[ts, ts+周期)`

## 回测引擎要点

- 内置 TrendATR 走单品种单周期 `BacktestMarketData`；用户策略多周期走 `MultiPeriodBacktestEngine`
  （同一时间戳先 1m 撮合，再触发 15m/60m 信号）
- 换月：回测 API/worker 自动加载 `data/roll_events.json` + `data/main_contract_history.json`；
  换月平旧开新、L7/L8 价差后复权、`roll_pause_bars`
- 回测报告含 `roll_count/roll_verified/roll_unverified/roll_tdx/roll_tqsdk/roll_mapping_exceptions` 与 `engine_version`
- 回测默认 `PriceType.MARKET`（下一根 open ± 滑点）；实盘仍走限价
- 平仓按 bar 的真实 contract 匹配（勿用 `rb9999` 直接匹配）；平今/平昨计入指标
- mapping 例外走 `backend/config/roll_mapping_overrides.json` 显式配置 `action=accept_tqsdk`，
  重跑校验用 `PYTHONPATH=src python3 scripts/resolve_roll_fallbacks.py`（可 `--dry-run`）；
  `validate_roll_events.py` 每品种结束即写回、建议 10~15 品种分批（防 OOM 丢进度）

## 数据管道

- 数据源结论：历史分钟只能靠通达信客户端盘后下载（API 补全不可行：ExHQ 失效 / akshare 1023 根 / tqsdk 1m 仅 1.5 月）；日线与实时靠 tqsdk
- TDX 二进制：`D:\ds\minline\{市场}#{合约}.lc1`、`D:\ds\lday\{市场}#{合约}.day`；**无持仓量字段**（TDX 格式本身没有，持仓量只在 tqsdk 来源行）
  - 市场码：28=CZCE 29=DCE 30=SHFE 47=CFFEX 66=GFEX
  - `.lc1`（32B）：`u2 日期码((年-2004)*2048+月*100+日)` + `u2 时间码(时*60+分)` + `f4 OHLC` + `f4 成交额` + `i4 成交量` + `i4 保留`
  - `.day`（32B）：`i4 日期(YYYYMMDD)` + `f4 OHLC` + `f4 成交额` + `i4 成交量` + `i4 保留`
- 期货通缓存（`D:\new_tdxqh\vipdoc\ds`）会滚动淘汰旧数据，盘后须及时合并进 `D:\ds`（merge_exec2.py 幂等）
- 主力连续：以 L8（主连）为准 ≡ tqsdk KQ.m；不能按日选成交量最大拼主力（AP 假跳变 13.7%）；day 锚定拼接保证分钟/日线对应
- 换月：`roll_events.json` 948 verified；mapping 例外走 `backend/config/roll_mapping_overrides.json` 显式配置，不写死 Python
- 覆盖率限制（**不可修**）：bb/wr/RS/fb 分钟缺失；日线高低价约 2.3% 品种·日未被覆盖；2024-10-25 等缺口
- 盘后 SOP：`merge_exec2.py` → `import_tdx.py --intervals 1m --full-replace` → `build_intervals.py --replace`（必须 full-replace/replace，防错行残留）
- 定时任务（maintenance，每日 16:30）：pause tq_stream → backfill（只补 day/1m，`--only-today`）→ resume → build_intervals → lifecycle 清理 → verify_data `--cross`；**只拉 1m+day**，其余本地聚合
- tq_stream 常驻订阅 33 品种 1m/5m

## CTP / 交易（踩坑定论）

- PyPI 包 `openctp-ctp`（模块 `openctp_ctp`）；import 需 locale，已二进制 patch（`backend/scripts/ctp_probe/patch_gbk.sh`）；升级 openctp 必须重验 patch
- **Python 必须 3.12**：3.13 下 SWIG `CreateFtdcTraderApi` 30–50% 概率 -11（2026-11-01 定位，勿再怀疑 WSL2/账号/前置）
- SimNow 前置：仿真 `182.254.243.31:30011/30001`，7x24 `40011/40001`；7x24 前置只在 16:00–次日 09:00 服务，4097 多为此因
- SimNow AuthCode 必须填 `0000000000000000`
- OpenCTP TTS：需换 TTS 版 .so（`tts_6.7.11.zip` 替换 `openctp_ctp.libs/libthost*_se-*.so`）；TTS 平仓需补 `ExchangeID`；混合 SimNow+TTS 需独立 provider/镜像（未部署）
- MARKET 单语义必须落为 LIMIT 追价（SHFE/SimNow 不支持市价）；OrderRef 用会话内递增数字；OnRtnOrder 状态 3/5 是过渡回报不能直接置 CANCELLED；持仓查询字段是 `PosiDirection`
- 成交时间：CTP TradeTime 是北京时间，FillWriter 已按 Asia/Shanghai→UTC，勿直接贴 UTC
- 手动单幂等键每次请求生成 UUID（旧实现同合约/方向/开平会撞键丢单）

## M4-F 沙箱守则（后续开发必读）

1. 沙箱 worker 禁止引入 pandas/numpy/akshare 等重依赖（worker RSS 约 20MB 基线）
2. worker 只做策略计算；DB/Redis/CTP/文件 IO 留父进程；勿把凭证/socket 传进 bwrap
3. 默认内存上限 512MB；新功能先测 RSS 再调
4. 单实例崩溃退避 4/8/16/30s，防重启风暴
5. 云端 VM/Docker 需支持 `SYS_ADMIN + seccomp=unconfined`；勿用 privileged
6. 用户策略回测必须走 `run_sandboxed_strategy_job`，勿绕过沙箱
7. 交易账号每激活账号一个 CTP 会话；禁止同账号重复连接
8. 增加事件持久化频率前先评估写放大

## 子系统地图（现状与关键机制，扩展前必读对应小节）

### 策略 SDK 与实例
- `futures_trading.strategy_sdk.Strategy + Context`：用户代码只允许标准库 + SDK 导入
- 实例 = 策略版本 + 订阅（symbol@interval）+ mode + 资金切片；多活动实例并发（每实例一个沙箱 worker）
- `strategy_core --from-db` 是 supervisor：加载实例/代码/state/持仓，预热历史后订阅 md.bar；
  崩溃恢复只允许保护性平仓，事故写 strategy_logs + audit_log
- API：`/api/strategies`（代码/版本/实例/start/stop/logs/validate）

### 回测任务化
- `POST /api/backtest/jobs` 只写 PENDING + Redis 队列即返 202；`backtest_worker` 执行状态机
  PENDING → RUNNING → SUCCEEDED/FAILED/CANCELLED；进度/取消走 Redis key
- 启动时遗留 RUNNING 自动重排（从零重跑，最多 3 次，超限才 FAILED）
- 权益曲线落 `backend/data/backtest/{run_id}/equity.parquet`；报告 JSONB 只存摘要

### 日切与结算
- `application/day_roll.py`：21:00 后按交易日起点、按 account_id + 实例幂等写 `DailyPnl`；
  跨账号歧义实例 fail-closed（STOPPED + RiskEvent），不写不清零；unrealized 按持仓 × 最新日线收盘 × 乘数估算
- 结算导入三通道：JSON / 中英文 CSV / CTP 标准文本；新导入必须带 account_id，历史 NULL 行只兼容读取、
  不做 diff；`equity` 取 Balance（客户权益），`available` 取 Available；trade_gateway 15:05 后自动写 `ctp:<account_id>` 快照

### 多用户与配额
- `/api/users` 管理员管理（创建/角色/禁用/实盘授权/配额/重置密码/删除）；普通用户 `GET /api/users/me/quota`
- 配额项：策略数/单策略版本数/实例数/实盘实例数/订阅品种数/每日回测数，管理员绕过；
  写入用 per-user advisory lock（计数+插入同事务）
- 安全闸门：禁用立即 401；改密/重置递增 `token_version` 使旧 JWT 失效；
  最后一名可用管理员不可禁用/降级/删除；删除用户级联清理策略/版本/实例/回测任务

### 账户隔离与多账号路由
- `trade_accounts.owner_id` 每 owner 独立激活；`trade_gateway` 同进程按 `account_id` 路由
  独立 CTP 会话，每 5s 同步激活变更；账号停用有 **5 分钟 drain 窗口**（旧会话收延迟成交、新订单立即拒绝）
- orders/trades/positions/settlements 全链路带 `account_id` 过滤
- Wave 2-A 起 orders/trades/positions/settlements/daily_pnl 全链路带 account_id；日切/结算/策略恢复按账号隔离；
  策略实例启动时绑定账号，运行中切换账号会 STOPPED + P0 RiskEvent
- `/api/trading/positions`：有柜台快照时以柜台为权威（今昨仓以柜台为准，本地差异只告警不阻断）；
  对账状态按账号写 `trade:reconcile:<account_id>`
- 外部终端成交：Wave 1 已有重启补拉；W2-11/12/13 扩展到启动/重连/账号切换/平仓前全量回填

### 保护单（止损/止盈/OCO/移动止损）
- 表/状态机/API + owner/account/instance 隔离；手动开仓 `stop_loss_price/take_profit_price` →
  FillWriter 成交后建 OCO；trade_gateway 固定价格触发 + 只减仓平仓引擎
- 策略 SDK `ctx.buy/sell` 支持 `stop_loss/take_profit`、`trailing_ticks/trailing_percent`（阈值只向有利方向移动并持久化 `trail_reference`）
- 回测/影子运行时成交后注册本地保护单，按执行 bar 的 high/low 触发，写入回测 trade_log
- 管理页 `/protective-orders`；保护单触发时 CTP 持仓查询瞬时 0 做 3 次重试防误判

## 重复劳动预警

| 可能重复做的事 | 结论/别再试 | 日期 |
|---|---|---|
| 想用 API 自动补通达信历史 | 不可行（ExHQ 失效/akshare 1023/tqsdk 1m 1.5 月） | — |
| 核对 TDX 与 tqsdk 差一分钟 | 已定：TDX=END、tqsdk=START，导入 −1 分钟 | — |
| 查"最后一根是 23:00" | 已修：夜盘归前一交易日自然日，末根应为 14:59 | — |
| 用具体合约按日拼主力 | 会选到非主力（AP 假跳变 13.7%），必须 L8+day 锚定 | — |
| "修"分钟与日线不一致 | 82/86 ≥99%，剩余是 TDX 源限制不可修 | — |
| 查定时任务超时 | 已改只拉 1m+day 本地聚合 | — |
| 排查 parquet PermissionError | 已用临时文件 + os.replace 原子写根治 | — |
| 问该用哪种 K 线时间标准 | tqsdk START，全链路一致 | — |
| 查 SimNow 认证失败 63 | 先看 AuthCode 是否为 16 个 0 | — |
| 查第二笔人工单没反应 | 幂等键已改每次 UUID | — |
| 查成交时间差 8 小时 | CTP TradeTime 北京时间，FillWriter 已转 UTC | — |
| 休市时 md_gateway 4097 刷屏 | 已加时段门控；OpenCTP 7x24 可设 `CTP_MD_SESSION_GATE=0` | — |
| 想 TTS 账号直连当前镜像 | 当前镜像仍是官方 CTP .so，TTS 需独立 .so/镜像 | — |
| TDX glob 前缀污染 | `47#T*` 会命中 TF/TL/TS，按品种精确过滤 | — |
| pd.to_datetime 报错 | 需 year/month/day/hour/minute 列名 | — |
| 把 `trade.fill.filled_quantity` 当本笔成交量 | 它是订单累计成交量；本笔是 `quantity`。FillWriter/沙箱 FillOrder/策略 `_apply_fills` 当前都取错 | 2026-11-04 |
| 用 `order_id[-12:]` 当 CTP `OrderRef` 对账 | `order_id` 是 instance+24 位 hash，`OrderRef` 是会话递增数字（≤9 位），永不匹配；订单表必须存真实 OrderRef/FrontID/SessionID | 2026-11-04 |
| 认为 `trade.order.status` 会落库 | 不会，只发 Redis；本地 orders 只在成交时由 FillWriter 写入，撤单/拒单/挂单缺失 | 2026-11-04 |
| 认为对账失败只阻断开仓 | 保护单也被 `session.reconciled` 门控，止损/止盈会一起停 | 2026-11-04 |
| 以为 `position_snapshot` 是独立查询通道 | 与 `_consume` 共用 `_mp_queue`；`POSITION` 消息会被消费协程取走并丢弃，不能作为稳定持仓来源 | 2026-11-04 |
| 以为 `project_trades` 会按 `offset` 平今/平昨 | 忽略 offset，平仓先扣昨仓；SHFE 平今投影会与柜台相反 | 2026-11-04 |
| 以为结算/日切/策略恢复按账号隔离 | `settlement._local_positions`、`day_roll`、`load_runtime_payload` 都不带 `account_id`，多账号会混算 | 2026-11-04 |
| 以为结算快照的 `equity` 是客户权益 | 实际取 `Available`（可用资金），`Balance` 才接近权益 | 2026-11-04 |
| 以为测试库隔离就能隔离 CTP 风险 | PG 测试库隔离，但真实报单会进同一 SimNow 账户；系统没有测试单标记 | 2026-11-04 |
| 想靠 Redis AOF 救 pub/sub 丢单 | pub/sub 无回放语义，AOF 不补齐订阅者停机期间的消息 | 2026-11-04 |
| 用 SimNow 7x24 的 TradeDate 分今昨仓 | 它是虚拟交易日（可能 20261102 而实际 11-04）；今昨仓不一致只降级 warning，总持仓不一致才阻断对账 | 2026-11-04 |
| 用 `_chase_price` 处理用户 LIMIT 单 | LIMIT 必须原价提交，只有 MARKET/OPPONENT/LAST 才追价；否则挂单验收永远构造不出来 | 2026-11-04 |
| 认为 `signal_id` 超长只是字段问题 | 提交投影 INSERT 失败会连带丢 OrderRef/挂单状态/撤单三件套；写入点必须按列宽截断 | 2026-11-04 |
| 用业务键关联无 OrderRef 的外部订单 | 只允许活动单 + 时间可验证 + 无三件套；历史 FILLED/CANCELLED 回填三件套会误关联 | 2026-11-04 |
| 用单一 `now` 重放历史 trades 判今昨仓 | 必须按成交所属交易日滚动 today→yesterday；否则跨日重放必出虚假持仓 | 2026-11-04 |
| 保护单数量用账户/实例总持仓做锚 | 本单剩余 = 父单累计成交量 − 本单已平量；总持仓差只能做 sanity check | 2026-11-04 |
| 只在保护单侧检查 `resync_complete` | Router/周期对账必须一起门控；否则 resync 失败后周期对账会错误放行新开仓 | 2026-11-04 |
| 认为 CTP `OrderStatus=5` 都一样 | 实时回报 5 可能是过渡；撤单终态需 `pending_cancel` 或 ReqQryOrder 快照 `5/3` 判定 | 2026-11-04 |
| R1 只跑旧文件集 | 新增 broker_sync/execution/order_projection/lock_guard 测试必须加入 R1，否则回归是假绿 | 2026-11-04 |
| 给 `_TRADE_FIELDS` 加 Commission 想获得逐笔手续费 | `CThostFtdcTradeField` 无 Commission 属性；逐笔不可得，只能用资金账户汇总/结算单核对 | 2026-11-05 |
| 看容器 Up 时间判断新代码已加载 | 必须对比进程启动时间与源码 mtime；旧进程会打旧日志/旧逻辑 | 2026-11-05 |
| 平仓前只检查 `broker_positions.ok` | 还要检查 `checked_at` 新鲜度（180s）和账号级 reconcile 键；否则对账失败后 180s 内 fail-open | 2026-11-05 |
| 策略实例每批重新取激活账号 | 启动时绑定一次；运行中切换账号必须 STOPPED + P0 RiskEvent，避免旧持仓订单发到新账号 | 2026-11-05 |
| 唯一键加 account_id 后忽略 NULL | PostgreSQL NULL 不冲突；需部分唯一索引 + IntegrityError 处理 | 2026-11-05 |
