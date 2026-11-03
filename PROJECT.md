# AutoTradeSystem · 项目说明

期货自动交易系统：**多品种 · 多策略 · 回测实盘同构 · 无人值守全自动**。
架构基线：DDD + port-adapter（复刻 doc_process_studio 分层约定）。

> **最后更新：2026-11-03**（M4-G 止损/止盈 + 保护单管理页 + CTP 持仓快照展示）。
> 新会话请先读 §0 上手、§4 数据管道、**§9 重复劳动预警**——这三节能避免绝大多数返工。

---

## 0. 五分钟上手

| 想做的事 | 入口 |
|---|---|
| 在容器里跑命令/测试 | `ats.py exec "<命令>"`（见 §3） |
| 跑历史行情导入 | §4.3 日常运维 SOP |
| 看定时任务是否正常 | §5（maintenance 容器日志） |
| 改前端图表 | §6（klinecharts v10，端口 8673） |
| 跑前端 E2E | `bash scripts/run_e2e.sh`（独立 Playwright e2e 容器，自动播种临时账号；不要在 frontend 容器装浏览器） |
| 写回测策略 | §7（注意 K 线时间约定，见 §4.4） |
| 提交代码 | §10（Conventional Commits + husky） |

**当前状态**：dev 分支领先 origin **15 个提交未推送**；近两年分钟历史已导入 86 个品种（见 §4.6）。

---

## 1. 项目定位与架构

- 后端 Python 3.13 + FastAPI + SQLAlchemy + alembic；DDD 分层（domain / application / infrastructure / processes）
- 前端 Vue 3 + Vite + TS（端口 8673）；图表 **klinecharts v10**
- 存储：PostgreSQL + Redis；行情落盘 **Parquet**（`backend/data/bars/{周期}/{品种}.parquet`，gitignore）
- 行情源：tqsdk（快期，实时 + 日线）+ 通达信本地导出（历史分钟，见 §4）
- 交易：CTP / SimNow（`--mode sim`），见 §2 M2-b/c

---

## 2. 当前进度

| 阶段 | 内容 | 状态 |
|---|---|---|
| M0-a/b | 领域模型 + 五聚合根 + PG 持久层 + 进程骨架 | ✅ |
| M1 | 回测引擎 + TrendATR + Parquet 数据层 + 回测 API | ✅ |
| M2-a | Redis 总线 + BarAggregator + CTP 骨架 + 影子链路 | ✅ |
| M2-b/c | SimNow 真连 + openctp locale patch + 环境固化 | ✅ |
| M2-d | CTP 真连（md_gateway/strategy_core） | ✅（真连实跑见 §2.1） |
| M3 | 前端工作台：鉴权、行情中心、K 线/分时图、下单、设置页 | ✅ |
| **数据** | **通达信两年分钟历史接入（86 品种 × 7 周期）** | ✅ 2026-10-26 |
| **M4-0** | **回测内核正确性：下一根成交/乘数/权益/平仓/多品种/时间** | ✅ 2026-11-02 |
| **M4-A** | **回测任务化：worker/队列/状态/进度/取消/权益落 Parquet** | ✅ 2026-11-02 |
| **M4-B** | **策略代码/版本/SDK/supervisor/重启恢复** | ✅ 2026-11-02 |
| **M4-C1** | **策略管理前端：代码/版本/实例/日志** | ✅ 2026-11-02 |
| **M4-D** | **多周期回测 + L7/L8 换月链 + 用户策略回测 API** | ✅ 2026-11-02 |
| **M4-C2** | **回测前端：任务/新建/报告/权益/K 线买卖与换月标注/扫描/导出** | ✅ 2026-11-02 |
| **M4-E-A** | **CTP 持仓/委托/成交对账 + 报单阻断/状态接口** | 🟡 SimNow 验收通过 |
| **M4-E-B** | **日切 + DailyPnl 持久化** | ✅ 功能/注入验收通过 |
| **M4-E-C** | **结算单导入/对账与结算快照** | 🟡 CTP文本/CSV/自动快照/页面基础完成 |

### 2.1 遗留验证
- CTP 真连实跑建议在日盘活跃期（9:00–15:00）观察 tick → 聚合 → 信号链路。
- M4-E-A 已加对账纯函数、CTP 持仓/委托/成交快照查询、交易出口 60s 对账和 Redis 状态接口 `GET /api/trading/reconciliation`；对账未通过会阻断报单。日切/结算尚未实现。
- M4-E-A SimNow 验收：rb 单品种非空持仓/成交通过；rb+hc 多品种、trade_gateway 重启后对账通过；平仓后曾出现约 1 分钟持仓投影滞后，报单被 fail-closed 阻断，随后自动恢复。成交查询实测按当前交易日范围匹配。
- M4-E-B：新增 `application/day_roll.py`，21:00 后按交易日起点幂等写 `DailyPnl` 并清零实例 `daily_pnl`；`realized` 取实例 daily_pnl，`unrealized` 按持仓×最新日线收盘×乘数估算，`equity=capital+realized+unrealized`；`save_state` 持久化 runtime daily_pnl；SIM/LIVE bar 跨日自动今仓转昨仓；strategy_core 每 60s 检查日切。测试覆盖早于 21:00 跳过、写入/幂等、runtime 跨日重置。
- M4-E-B 已用临时策略实例 daily_pnl=1234 在 `2026-11-03 21:00 +08` 注入验证：写入 realized=1234 / equity=1001234，实例 daily_pnl 归零；验收用临时 HTTP 接口已删除，测试数据已清理。
- M4-E-C 基础：`POST /api/trading/settlements/import` JSON、`import-csv` 中英文 CSV、`import-ctp` CTP 标准文本（资金汇总/持仓明细）三种导入；与本地 trades 投影对账并幂等写 `settlements.diff_summary`；`GET /api/trading/settlements` 查询；导入写 audit。trade_gateway 在 15:05 后自动抓取 CTP 持仓/权益写 `ctp:<user>` 快照。
- M4-E-C 实测：CSV（rb2701 LONG 1）正确报出本地空仓 vs 结算 1 手差异；用 SimNow 第一套真实结算文本验证 CTP 解析（equity/资金对账通过）；自动快照通过临时注入接口验证（CTP 持仓/权益写入 `ctp:278266`）。测试数据与临时接口已删除。
- 前端新增 `/settlements`：结算记录列表/详情、持仓差异、资金字段、CTP/CSV 粘贴导入。
- trade_gateway 改为方案 1 + 按需订阅：执行器从 Redis `md:last:{symbol}` 取价，不再固定 `--symbols`；订单出现新 symbol 时通过 `md.subscribe` 让 tq_stream 动态补订阅。
- M4-E-C 剩余：Excel/具体券商专有格式、实际 15:05 自动快照与 21:00 日切长跑观察。

---

## 3. 开发环境与常用命令

三服务 + 若干进程：**app**（开发容器，/workspace 挂载仓库，SSH **2223**）、**db**、**redis**；
进程容器：md_gateway / tq_stream / maintenance / strategy_core / backtest_worker / api_dashboard / frontend / trade_gateway（profile）。

### 一次性启动
```bash
cd /home/autotoll/repos/AutoTradeSystem
python3 scripts/ensure_env.py --env dev
docker compose -f .devcontainer/docker-compose.devcontainer.yml up -d --build
```

### 日常（Windows 侧）
```bash
export MSYS_NO_PATHCONV=1     # 必须：否则 /workspace 被转成 Windows 路径 → SFTP ENOENT
PY="C:/Users/autotoll/.workbuddy/binaries/python/envs/default/Scripts/python.exe"
ATS="C:/Users/autotoll/.workbuddy/bin/ats.py"
"$PY" "$ATS" exec "cd backend && PYTHONPATH=src python3 -m pytest tests -q"
"$PY" "$ATS" exec "cd backend && PYTHONPATH=src python3 scripts/build_intervals.py --replace"
```

### 依赖变更工作流（pyproject.toml 改动必读）

**改 `backend/pyproject.toml` 依赖后必须重建镜像**——10 个服务共用同一镜像
`devcontainer-app:latest`，依赖在构建时固化进系统 python3，只改 pyproject 不
rebuild 则所有容器都拿不到新依赖（2026-10-28 教训：加 pytdx 未 rebuild，
定时任务 backfill 0/128 全挂、当日日线缺失）。

```bash
docker compose -f .devcontainer/docker-compose.devcontainer.yml \
  --env-file .devcontainer/.env build
docker compose -f .devcontainer/docker-compose.devcontainer.yml \
  --env-file .devcontainer/.env up -d
```

- build 有层缓存，只重跑依赖安装层（约 1-2 分钟）；up -d 滚动重建容器
- 重建会重启全部进程（tq_stream 断连后自动重订阅、行情短暂中断属正常）
- 验证：`docker exec devcontainer-maintenance-1 python3 -c "import pytdx"`（以实际新增依赖为准）
- ❌ 不要用「运行时 uv run --with 注入」作为长期方案（临时应急可以）——
  双轨环境迟早漂移，镜像才是唯一真相源

### 容器内地址
| 服务 | 容器内 | 宿主 |
|---|---|---|
| PostgreSQL | `db:5432` | 127.0.0.1:5432 |
| Redis | `redis:6379` | 127.0.0.1:6379 |
| api_dashboard | `app:8000` | 127.0.0.1:8000 |
| 前端 | `frontend:8673` | 127.0.0.1:8673 |

### ⏰ 容器时区 = 北京时间（统一约定，勿改）

**所有容器（app / db / redis / md_gateway / tq_stream / maintenance / strategy_core /
api_dashboard / frontend / trade_gateway）都在 compose 里设置 `TZ=Asia/Shanghai`**，
容器内本地时间即北京时间。

- **代码一律直接用本地时间**：`datetime.now()` / `pd.Timestamp.now()`，
  **禁止自行 +8 或 tz 转换**（会造成重复 +8 偏移）
- 历史教训（2026-10-27）：容器未设 TZ 时为 UTC，导致
  ①夜盘判断 `hour >= 21` **永不成立**（北京 21:00-23:00 = UTC 13:00-15:00）
  ②北京时间 00:00-08:00 期间 `.date()` 算成**前一天** → 交易日整体错一天
  （表现为"夜盘开了但分时图还显示上一交易日"）
- 新增服务/新 compose 文件必须带上 `TZ=Asia/Shanghai`；改完用
  `docker exec devcontainer-<服务>-1 date` 确认输出 `CST`
- tqsdk 的 kline `datetime` 是 UTC 纳秒纪元，仍需按协议转北京时间
  （`tq_stream._to_beijing`）——那是**协议层转换**，与容器时区无关，勿混淆

---

## 4. 行情数据管道（核心，改动前必读）

### 4.1 数据源对比与选型结论

| 源 | 能力 | 结论 |
|---|---|---|
| **通达信本地导出**（D:\ds） | 近两年全品种 1 分钟 + 日线 | **历史分钟的唯一免费完整源**（需客户端"盘后数据下载"） |
| **期货通缓存**（D:\new_tdxqh\vipdoc\ds） | 近期窗口（客户端运行时） | 增量补充；**会滚动淘汰旧数据**，须及时合并 |
| tqsdk（KQ.m） | 日线 10 年 + 实时；1m 仅约 1.5 个月（10000 根上限） | 日线/主力映射/持仓量/实时 |
| akshare（新浪） | 每合约仅 1023 根 | 不可用于历史补全 |
| 通达信公开协议 pytdx/mootdx | 期货通道**已失效** | 放弃（ExHQ 无响应，mootdx 官方标注失效） |

**结论：历史分钟只能靠通达信客户端盘后下载（人工/半自动），日线与实时靠 tqsdk。**

### 4.2 目录与二进制格式

```
D:\ds\minline\{市场}#{合约}.lc1    1 分钟（市场码 28=CZCE 29=DCE 30=SHFE 47=CFFEX 66=GFEX）
D:\ds\lday\{市场}#{合约}.day       日线
```
- `.lc1`（32B）：`u2 日期码((年-2004)*2048 + 月*100 + 日)` + `u2 时间码(时*60+分)` + `f4 OHLC` + `f4 成交额` + `i4 成交量` + `i4 保留`
- `.day`（32B）：`i4 日期(YYYYMMDD)` + `f4 OHLC` + `f4 成交额` + `i4 成交量` + `i4 保留`
- **无持仓量字段**（TDX 格式本身没有）；持仓量只存在于 tqsdk 来源行

### 4.3 日常运维 SOP（盘后下载后）

```
1) 合并缓存 → 主库：  python analysis/merge_exec2.py        （幂等，可重复跑）
2) 全量重建 1m：      python scripts/import_tdx.py --intervals 1m --full-replace
3) 重建派生周期：      python scripts/build_intervals.py --replace
```
> 为什么必须 `--full-replace/--replace`：历史数据若含错误时间戳，merge 会残留错行（见 §4.4）。

### 4.4 K 线时间约定（**最容易出错，已定标准**）

统一采用 **tqsdk 约定 = 自然时间 + START 戳**（tqsdk 官方文档：`datetime` 为"K线起点时间"）。

| 维度 | 通达信(TDX) | tqsdk/快期（本项目标准） | 转换（import_tdx 已完成） |
|---|---|---|---|
| 1m 戳含义 | **结束**时刻（首根 9:01、末根 23:00） | **开始**时刻（首根 9:00、末根 22:59） | TDX 戳 **−1 分钟** |
| 夜盘归属 | 归到**交易日**日期（周五夜盘存在周一文件里） | **自然时间**（周五夜盘 = 周五 21:00） | 21:00 后的 bar **移回前一交易日自然日** |
| 跨零点夜盘（金银 02:30） | — | 00:00–02:59 本就在当日凌晨 | **不移动** |
| 大周期标注 | 按"60 分钟纯交易时间"切（10:00/11:15/14:15/15:00） | 自然整点、**起点标注** | resample **label="left"**（15m：09:00…10:00、10:30…；60m：09:00/10:00/11:00/13:00/14:00/21:00/22:00，与快期逐根一致） |

- 日盘收盘过滤用 `hour < 21`（**不要**用 `<= 900`，会把国债 15:15 收盘截断）
- 休盘 10:15–10:30 无成交 → 该区间无 bar 自动丢弃；历史上一度出现的"10:30 幽灵 bar"是 END/START 混存所致（1m 已归一干净，起点标注安全）

### 4.5 主力连续：L8 + day 锚定

- TDX：L0/L1/L2/L3 = 当月/下月/下季/隔季；**L7=次主连、L8=主连、L9=加权指数**（实测 L8/L7 换月前后角色互换）
- 实测 **L8 ≡ tqsdk KQ.m 真主力**（日盘收盘吻合 97–100%），故导入以 L8 为主
- **不能用"具体合约按日选成交量最大"拼早段**：早期真实主力（如 AP2601）未作为具体合约导出，会选到刚挂牌的非主力合约（实测 AP 假跳变 13.7%）
- **day 锚定拼接**：逐日在全部候选（具体合约 + L0–L9）中选"分钟全日聚合 ≈ day 层 OHLC"的序列，保证分钟与日线严格对应

### 4.6 覆盖率与已知限制

- 86 品种 × 2024-10-28 ~ 2026-10-26；收盘与日线一致率 **82/86 ≥ 99%**，<90% 已清零
- 剩余 bb 93.5 / wr 94.9 / RS 95.3 / fb 98.3：**TDX 侧无对应合约分钟数据**，不可修
- 日线高低价未被分钟覆盖约 **2.3% 品种·日**：TDX L 系列分钟自身裁剪极值（PL 例：分钟比自家日线少 78 点），且无具体合约分钟文件（AP/PK 只有 L7/L8/L9），**不可修**
- 剩余日期缺口：2024-10-25（无源）、2025-11-06（仅 PD/PT/RS）

---

## 5. 定时任务与常驻进程

**maintenance 容器**（每日 16:30 北京时间；容器 TZ=Asia/Shanghai，本地时间即北京时间，代码直接用 `datetime.now()`）：
```
pause tq_stream（释放订阅配额）
  → backfill.py        只补 day/1m 缺口（--only-today --max-bars）
  → resume tq_stream
  → build_intervals.py 由 1m 本地聚合 3m/5m/15m/30m/60m/4h
  → lifecycle.py       清理旧 tick/1m（保留 7 天）
  → verify_data.py --cross
```
- **只拉 1m + day**，其余周期本地聚合（请求量降 75%+，避免限流超时）
- tq_stream 常驻订阅 33 个品种 1m/5m 实时落盘
- 已知坑：全量 `fetch_batched` 曾 3600s 超时被 kill；`data/bars` 曾有 root 属主文件 → `save_bars` 已改为临时文件 + `os.replace` 原子写

---

## 6. 前端

- Vue 3 + Vite + Naive UI；图表 **klinecharts v10**（`frontend/src/components/KLineChart.vue`）
- 页面：`/dashboard` 总览、`/market` 行情中心、`/market/:symbol` 详情（K 线 + 下单）、`/strategies` 策略库、`/accounts`、`/login`、`/setup`
- **悬停 OHLC 对齐**：用官方 `chart.convertFromPixel([{x,y}])` 取 `dataIndex`。
  - ❌ 不要用 mousemove 坐标手工换算（曾按"bar 均匀分布 + 猜价格轴宽 58px"，系统性偏一根）
  - ❌ 不要订阅 `onCrosshairChange` 取 `dataIndex`（v10 实际只传 `{x,y,paneId}`）
- **分时图 x 轴 = 交易分钟坐标**（`lib/trading_sessions.ts` 的 `sessionLayout/toTradingMinute`）：
  各时段首尾相接（休盘自动连接不留缺口）、间距按实际交易时长比例；
  刻度只标时段起点 + 收盘（有夜盘：21:00/09:00/10:30/13:30/15:00；中金所：09:30/13:00/15:00）；
  ❌ 不要用 ECharts `type:"time"` 轴（夜盘到 09:00 的真实 12 小时会拉长间隔）
- **列表迷你走势与详情分时图同源**：后端 `today_closes` 按交易日取（含前一自然日夜盘，
  见 `infrastructure/trading_sessions.py`）；❌ 不要按自然日零点截取（漏夜盘）
- 验证方式：真实 Chromium + 真实数据，用 `convertToPixel` 定位第 N 根 K 线像素后移动鼠标，检查返回索引（新逻辑 5/5、旧逻辑 0/5）

---

## 7. 回测与策略

用户既定偏好：**15 分钟 K 线做开仓信号 + 3 分钟确认 + 更大级别判断趋势**；多品种 + 多策略；
震荡市高抛低吸、趋势市跟随持有。回测与实盘共用同一套策略/风控代码。

**回测时间约定（务必遵守）**：
- 采用 START 戳（与 tqsdk 一致）；每根 bar 信息区间 = `[ts, ts+周期)`，**close 产生于 ts+周期**
- 防前视偏差：**当根 close 出信号 → 下一根 open 成交**，不要按标签时刻直接撮合
- 不要混用通达信"交易时间小时线"与自然整点小时线（统计含义不同）

**M4-0 已落地（2026-11-02）**：
- 事件时间 = `ts + interval`；只把当前收盘时刻的新 bar 喂给策略/撮合器
- 回测默认 `PriceType.MARKET`：信号后下一根 bar 的 open ± 滑点成交；实盘仍走限价
- 乘数/最小变动价位按 symbol 或 contract 都能查到；权益按最新价计入浮盈
- 平仓按 bar 的真实 contract 匹配（修复 `rb9999` 匹配不到 `rb2510`）
- 成交时间用 bar 时间而非物理时钟；平今/平昨计入指标
- 报告 config 写入 `engine_version`，仅用于排查/复现，不作为产品的新旧报告区分
- 基础 `BacktestMarketData` 仍只支持单品种单周期；用户策略多周期走 `MultiPeriodBacktestEngine`，内置 TrendATR 仍单周期

**M4-D 已落地（2026-11-02）**：
- `MultiPeriodBacktestEngine`：同一时间戳先执行 1m 撮合，再触发 15m/60m 信号；信号订单下一根执行 bar 成交
- 用户策略多周期回测报告（execution_interval / signal_intervals / code_hash）
- `MainContractMap` + `scripts/fetch_contract_map.py`：tqsdk `query_his_cont_quotes` 拉取历史主力映射
- 已生成本地 `backend/data/main_contract_history.json`（85 品种 × 近 800 交易日，gitignore）
- 验证 TDX L7=次主连、L8=主连、L9=加权；换月后 L7=旧主力、L8=新主力（rb/hc/TA 样本）
- `build_roll_events.py` 已生成 `data/roll_events.json`（81 品种，含 ec）；回测换月平旧开新、L7/L8 价差后复权、`roll_pause_bars`
- `rb` 端到端验证：6 次换月均按 L7 平旧/L8 开新，手续费计入
- 回测 API/worker 已支持 `strategy_id + strategy_version + signal_intervals + execution_interval`，自动加载 roll_events/contract_map
- 修正 `ec` 交易所元数据（GFEX→INE），主力映射/换月事件已覆盖 ec
- 已合并 `D:\new_tdxqh\vipdoc\ds\minline` 到 `D:\ds`（原目录硬链接备份），并重新导入 1m/派生周期
- `fetch_exhq.py --with-secondary` + `backfill.py --with-secondary`：定时任务补 L7 到 `data/bars_l7`
- 2026-11-02 已从 TDX L7 历史文件补 10/27–11/02 的 1m 到 `data/bars_l7`；maintenance 旧进程未带 `--with-secondary` 的问题已通过重启修复
- 已合并 `D:\new_tdxqh\vipdoc\ds\lday`（2026-10-26~11-02）并导入 day 层
- `validate_roll_events.py` 用 tqsdk 具体合约 3m/15m 校验换月事件；初版 948 个事件：716 verified，232 未验证
- 232 未验证审计：167 `same_day_swapped`、6 `date_shift_ok`、5 `date_shift_swapped`、54 `mismatch`；逐事件结果见 `data/roll_events_audit.json`（gitignore）
- 167 `same_day_swapped` 已修正：事件日期保持不变，交换 L7/L8 的 `old_price/new_price`（TDX 在 tqsdk 映射日仍是换月前）；lh/sc/PF/IC 抽样复验 56/68 ok
- 剩余 65 个用 tqsdk 合约级 15m/3m 开盘价兜底（`scripts/resolve_roll_fallbacks.py`，快期日期不变）：61 个普通兜底 + 4 个 mapping 例外均写回 `source=tqsdk/validation=ok_tqsdk`
- 当前 `roll_events.json`/`roll_events_validated.json`：948 verified，0 未验证；其中 883 个价格来自 TDX L7/L8，65 个来自 tqsdk 合约级边界报价
- 4 个 mapping 例外通过 `backend/config/roll_mapping_overrides.json` 显式配置 `action=accept_tqsdk` 处理，不写死在 Python；这是明确的 vendor mapping 策略，不是强制伪装 TDX 验证
- IC 2024-12-20 / RS 2025-12-11 / RS 2026-01-12 / fb 2026-08-04 的 mapping 回切按 tqsdk 历史映射接受并回填合约价；原因是 TDX L8 已跟随 tqsdk 映射，若拒绝回切会导致执行 bar 合约标签与价格脱节
- 按 TqSdk 官方规则（成交量+持仓量均最大、切换后不回切）复核：IC 当日 IC2501 成交量 47k > IC2503 29k，但持仓 78k < 105k，不是“双最大”；RS/fb 两个合约成交极低；当前 tqsdk 3.10.3 重新拉取 mapping 仍返回同样回切，属于 vendor mapping/流动性数据异常，不是 TDX 价格异常
- 因此这些不是“强制验证通过”，而是显式接受 vendor mapping；后续若切换为“双最大严格规则”，需要同时重建 mapping 和 bar 合约标签
- 兜底脚本：`PYTHONPATH=src python3 scripts/resolve_roll_fallbacks.py`（可 `--dry-run`；快期日期不变，仅写回合约级开盘价）
- TqSdk 免费版 10000 根足够校验换约边界：按单个合约生命周期取 15m，缺失回退 3m；不使用 1m（1m 才受限）
- 回测报告含 `roll_count/roll_verified/roll_unverified/roll_tdx/roll_tqsdk/roll_mapping_exceptions`；前端会提示 tqsdk 边界价和 mapping 例外
- 修复内置回测 API 收到 `strategy_version=null` 时 `int(None)` 失败（前端内置策略不传版本）
- `validate_roll_events.py` 改为每个品种结束即写回，避免全品种校验 OOM 丢进度；建议 10~15 品种分批
- 剩余：固化 `roll_mapping_overrides.json` 的重跑流程；10/27 后 L7 持续补数

**M4-C2 已落地（2026-11-02）**：
- `/backtest` 页面：任务列表、新建回测、进度轮询、取消、详情
- 新建支持内置 TrendATR（单周期）与用户策略（策略版本 + 多信号周期 + 执行周期 + JSON 参数）
- 详情展示指标、权益曲线、交易明细、K 线买卖/平仓/换月标记；K 线周期可切日线/60m/15m/1m
- 支持最多 3 个任务对比（收益/回撤/夏普/胜率/交易数/换月验证）
- 支持内置策略参数扫描（同步，最多 2 个参数）与报告 JSON/交易 CSV 导出
- 修复内置回测 `strategy_version=null` 导致 `int(None)` 失败；补 `BacktestJobSpec` 空值回归测试
- 用户策略回测报告写入 `roll_events`，前端按时间桶映射到 K 线；未验证换月事件显示提示
- 正式容器侧 E2E：`frontend/tests/e2e/backtest.spec.ts`，`bash scripts/run_e2e.sh npx playwright test tests/e2e/backtest.spec.ts` 通过
- 临时 E2E 账号清理已支持回测任务/成交/权益目录，防止外键残留

**M4-C1 已落地（2026-11-02）**：
- `/strategies` 页面：策略列表、代码/版本查看、新建策略、保存新版本、创建实例、启停、运行日志
- 依赖 M4-B API；沙箱未就绪时启动失败会直接显示后端原因

**M4-B 已落地（2026-11-02）**：
- 策略代码/参数 schema 存 PG；每次保存生成不可变 `strategy_versions`（代码 hash）
- SDK：`futures_trading.strategy_sdk.Strategy + Context`，只允许标准库 + SDK 导入
- 实例 = 策略版本 + 订阅（symbol@interval）+ mode + 资金切片；全局只允许一个活动实例
- `strategy_core --from-db` 为 supervisor：加载实例/代码/state/持仓，预热历史后订阅 md.bar
- 崩溃恢复：重启后从 PG 恢复持仓/state/历史，恢复模式只允许保护性平仓；事故写 strategy_logs + audit_log
- strategy_core 的 15m/60m 订阅由 tq_stream 直接推送（TQ_INTERVALS 默认 1m,5m,15m,60m）
- API：/api/strategies（代码/版本/实例/start/stop/logs/validate）
- 多用户基础：strategies/strategy_instances/backtest_runs 带 owner_id；API 按 owner 隔离，admin 可见全部
- 代码执行收口：沙箱未就绪前仅“实例所有者管理员”可启动策略；非管理员/他人实例返回 422

**M4-A 已落地（2026-11-02）**：
- `POST /api/backtest/jobs` 只写 PENDING + 入 Redis 队列，立即返回 run_id（202）
- `backtest_worker` 进程执行：PENDING → RUNNING → SUCCEEDED/FAILED/CANCELLED
- 进度/取消走 Redis key，不高频写 PG；`GET /runs/{id}`、`/runs` 可轮询进度
- `POST /runs/{id}/cancel` 取消；PENDING 直接 CANCELLED，RUNNING 由引擎每 1% 检查
- 权益曲线落 `backend/data/backtest/{run_id}/equity.parquet`；报告 JSONB 只存摘要
- 启动时把遗留 RUNNING 任务自动重排（从零重跑，最多 3 次；超限才 FAILED）
- 修复历史派生文件 5m/15m/60m 的 symbol/interval 为 NaN 导致 `load_bars` 失败
- 修复 `orders/backtest_trades.offset` String(8) 存不下 CLOSE_TODAY/CLOSE_YESTERDAY

---

## 8. 踩坑清单

### 环境 / devcontainer
1. **Git Bash MSYS 路径转换**：`ats.py ls /workspace` 会被转成 Windows 路径 → `export MSYS_NO_PATHCONV=1`
2. **UNC 写限制**：WSL 9p 下不能覆盖已存在文件 → 用 devcontainer 内修改
3. **startup.sh 不能 `set -e`**：PID 1 下失败会杀掉整个容器
4. **文件执行位**：chmod +x 会让 WSL 侧 git 显示 modified；脚本统一 644，以 WSL 侧 `git status` 为准
5. **sshd 不继承 compose env**：ats.py exec 已自动 source `.devcontainer/.env`
6. **`docker cp` 必须在 wsl 里执行**（Git Bash 侧 docker CLI 不存在，会静默失败）
7. **前端 dev server 有 Vite Host 校验**：容器访问 `frontend:8673` 返回 403；Playwright 又禁止覆盖 Host 头

### 数据
8. TDX glob 前缀污染：`47#T*` 命中 TF/TL/TS → 解析后按品种精确过滤
9. `pd.to_datetime` 需 `year/month/day/hour/minute` 列名
10. **勿用 `save_bars` 覆盖既有 1m**（历史上曾毁掉 10321 根实时数据，data/ 在 gitignore 无备份）
11. 期货通缓存**会滚动淘汰**，盘后须及时合并进 D:\ds

### 前端 / 验证
12. Vue 单文件改完要跑 `npx vue-tsc -b`（package.json 有 `type: module`，临时脚本用 `.cjs`）
13. 前端 E2E 已容器化：`bash scripts/run_e2e.sh`（app 容器播种临时账号 → 独立 `e2e` Playwright 容器跑 `frontend/tests/e2e/*.spec.ts`）。**不要**在 `frontend` 容器里临时安装 Chromium/系统依赖：容器重建即丢失，且会污染开发容器；回测页用例为 `tests/e2e/backtest.spec.ts`，运行 `bash scripts/run_e2e.sh npx playwright test tests/e2e/backtest.spec.ts`。不再需要在 WSL 主机装浏览器/拷 `.so`；Vite 已允许 `frontend` Host

### CTP（M2-b/c）
14. PyPI 包名 `openctp-ctp`（模块 `openctp_ctp`）；import 需 locale，已用二进制 patch（"zh_CN.GB18030"→"C"，脚本 `backend/scripts/ctp_probe/patch_gbk.sh`）
15. 升级 openctp 版本必须重验 patch 匹配
16. SimNow 2025-06 迁址：新前置 182.254.243.31:30011/30001（仿真）、40011/40001（7x24）
17. **「WSL2 交易登录不可用」旧结论已推翻（2026-11-01 复测）**：真因是 openctp-ctp 6.7.11 SWIG 在 **Python 3.13** 下 `CreateFtdcTraderApi` 阶段约 30–50% 概率 -11（与 WSL2/账号/前置无关；空跑也会崩）。镜像降到 Python 3.12 后 SimNow 30001/40001 认证/登录 6/6 稳定；OpenCTP TTS 7x24 报单→撤单 3/3 PASS。**仿真测试本地 WSL2 完全可用**；云服务器/Windows 真机仍是生产部署建议（网络/在线率/看穿式合规），但不是仿真必需。旧 63 码更像服务端/授权码瞬时问题，本次未复现
18. OpenCTP TTS：前置以 openctp.cn 最新文档为准（`trading.openctp.cn:30001/30011` 7x24；`:30002` 仿真）。**4097 不是 wheel 版本问题**：PyPI openctp-ctp 自带官方 CTP .so，连 TTS 必须换 TTS 版 CTPAPI——下载 `tts_6.7.11.zip`，用 `lin64/thosttraderapi_se.so`/`thostmduserapi_se.so` 替换 `openctp_ctp.libs/libthost*_se-*.so`（SWIG `_thost*.so` 不动）。TTS 不校验看穿式终端信息，7x24/仿真账号已实测
19. **Linux 云服务器实证交易链路可用（2026-10-29）**：Debian 10 小机型（1G 内存）+ uv + openctp-ctp 6.7.11 → SimNow 30001 认证/登录成功（TradingDay=20261029，2/2 稳定）。部署要点：①SE 引擎内部构造 `std::locale("zh_CN.GB18030")`，缺失时 **Init 直接崩溃**（std::runtime_error）——容器内靠 binary patch 绕过，服务器部署需 locale-gen 或沿用 patch；②dmidecode 缺失会使 Disk_ID/BIOS_ID 采集为空（`CTP_GetRealSystemInfo` 返回码非 0）但仍能登录成功，建议安装真 dmidecode；③系统 python 需 ≥3.8（老系统用 uv 安装独立 python）；④采集诊断脚本：ctypes 直调 SE so 的 `_Z21CTP_GetRealSystemInfoPcRi`（返回码 0=完整）；⑤云 2/2 只能证明云可用，不能反证 WSL2 不可用——本地 -11 已定位为 Python 3.13 SWIG 问题（见 17）

---

## 9. 重复劳动预警（新会话先查这里）

| 可能重复做的事 | 结论 / 别再试 | 出处 |
|---|---|---|
| 想用 API 自动补全通达信期货历史 | **不可行**：ExHQ 已失效、akshare 仅 1023 根、tqsdk 1m 仅 1.5 个月 | §4.1 |
| 又去核对"TDX 与 tqsdk 差一分钟" | 已定：TDX=END、tqsdk=START，导入统一 −1 分钟 | §4.4 |
| 又去查"为什么最后一根是 23:00" | 已修：夜盘移回前一交易日自然日；现在最后一根应为 14:59 | §4.4 |
| 又想用具体合约按日拼主力 | 会选到刚挂牌非主力（AP 假跳变 13.7%），必须用 L8 + day 锚定 | §4.5 |
| 又去"修"分钟与日线价格不一致 | 82/86 ≥99%；剩余为 TDX 数据源限制，不可修 | §4.6 |
| 又去改前端悬停价格错位 | 已用 `convertFromPixel` 修好并验证；勿改回手工换算 | §6 |
| 又去查定时任务超时 | 已改为只拉 1m+day，其余本地聚合 | §5 |
| 又去排查 parquet PermissionError | 已用原子写根治；容器已 1000:1000 | §5 |
| 又去问"该用哪种 K 线时间标准" | 用 tqsdk START 约定，全链路一致 | §4.4 / §7 |
| 又去查 SimNow 认证失败 63 | 先看账号页 AuthCode 是否为空；SimNow 需 `0000000000000000`（2026-11-01 实证，已补） | §8.17 |
| 又去查第二笔人工单没反应 | 幂等键含 signal_id；manual 单已改为每次请求生成 UUID（旧实现同合约/方向/开平会撞键被丢弃） | `manual_order.py` |
| 又去查成交时间差 8 小时 | CTP TradeTime 是北京时间，FillWriter 已按 Asia/Shanghai→UTC；勿直接贴 UTC | `fill_writer.py` |
| 又在休市时被 md_gateway 4097 刷屏 | 已加交易时段门控；OpenCTP 7x24 可设 `CTP_MD_SESSION_GATE=0` | §5 / `md_gateway.py` |
| 又想用 OpenCTP TTS 账号直连当前镜像 | 当前镜像仍是官方 CTP .so；TTS 需独立 TTS .so/镜像，账号本身已实测可报单 | §8.18 |
| 又去手工搭 Windows Playwright | 已容器化：`bash scripts/run_e2e.sh npx playwright test`（12 个用例，自动临时账号） | §8.13 |

---

## 10. 提交与分支规范

- **Conventional Commits** + husky/commitlint；作用域：`frontend|backend|chat|skill|incident-report|knowledge-base|auth|infra`
- ⚠️ subject **不能以全大写开头**（如 "TDX ..." 会被 `subject-case` 拦截，已踩过）
- 用户偏好：**少量大 commit**（一个完整逻辑变更），修 bug 可 `--amend` 并入同主题的未推送提交
- 分支：`dev` 为工作分支（当前领先 origin 15 个提交，待 `git push origin dev`）

---

## 11. 结构

```
backend/src/futures_trading/
├── common/            # Price/Quantity/Money + 设置/加密/品种注册表
├── trading/
│   ├── domain/        # 聚合根 + 领域服务（PositionSizer/RiskEngine）
│   ├── application/   # ports.py / dtos.py
│   └── infrastructure/# parquet_store（行情落盘）/ backtest
├── processes/         # md_gateway / tq_stream / maintenance / strategy_core / api_dashboard
frontend/src/
├── components/KLineChart.vue（klinecharts v10）
├── views/（Dashboard/Market/Symbol/Accounts/Login/Setup）
```

**设计原则**：
1. 单一 domain 核心、双端口适配——回测与实盘共用策略/风控
2. 风控前置 fail-closed——违反不变量即拒绝
3. 策略与组合分层——实例只产意图，组合统一裁决净敞口
4. 显式状态优于隐式假设——订单状态机 + 重启对账
5. 可观测即默认——信号与风控拒绝全量落库

---

## 12. 下一步

1. `git push origin dev`（含 M4-0/M4-A/M4-B/M4-C1/M4-D/M4-C2）
2. **M4-D 数据收尾**：固化 mapping override 重跑流程、10/27 后 L7 持续补数
3. **M4-E 收尾**：提交 trade_gateway 动态定价改动、Excel/具体券商结算单适配、实际 15:05 自动快照与 21:00 日切观察
4. **M4-F 多用户**：用户管理、配额、容器沙箱、live 权限
5. 可选：把"盘后下载 → merge → import"半自动化（客户端 UI 自动化/本地代理 127.0.0.1:7709 待验证）


---

## 13. M4-F 执行检查点（2026-11-03）

### 决策
- M4-F-3 采用**多用户各自实盘账号**：`trade_accounts.owner_id`，每用户独立激活账号；`trade_gateway` 按账号隔离连接/订单，不做全局单账号。
- M4-F-2 采用**每实例沙箱 worker**（优先 bwrap，不把用户代码放回主进程）：只读代码、无 DB/Redis/CTP 凭证、无 Docker socket、CPU/内存/时长/进程数限制；失败 fail-closed。
- M4-F-1 先落用户/角色/状态/配额/用户管理页面，再开放普通用户执行。
- 执行顺序：F-1 用户与配额 → F-2 沙箱 → F-3 账户归属与 live 授权；每一步：规划 → 实现 → 真实环境验证 → checkpoint/恢复 → 下一阶段。

### M4-F-1 已完成（2026-11-03）
- 迁移：`d0e1f2a3b4c5`（状态/配额）、`e1f2a3b4c5d6`（token_version）、`f2a3b4c5d6e7`（删除用户级联）；旧管理员自动 `live_enabled=true`。
- 后端 `/api/users`：管理员列表/创建/角色/禁用/实盘授权/配额/重置密码/删除；普通用户 `GET /api/users/me/quota`。
- 安全闸门：禁用用户登录/旧会话立即 401；改密/重置密码递增 `token_version` 使旧 JWT 失效；最后一名可用管理员不可禁用/降级/删除；自己不可禁用/删除。
- 删除用户会级联清理策略/版本/实例/回测任务；已修复删除有策略用户时的 FK 500。
- 配额执行：策略数、单策略版本数、实例数、实盘实例数、单实例订阅品种数、每日回测任务数；管理员绕过。
- 配额写入使用 PostgreSQL per-user advisory lock，计数与插入在同一事务内完成；已加并发创建回归测试。
- 用户创建/权限/配额/重置密码/删除写入 `audit_log`，不记录密码；真实 API 已验证动作完整。
- 在 M4-F-3 账户隔离完成前，`/api/accounts`、`/api/trading`、`/api/trading/orders`（手动单）先仅管理员可用；普通用户交易入口 fail-closed。
- 前端 `/users` 用户管理页（管理员导航可见），支持创建、权限、配额、重置密码、删除。
- 验收入口：后端相关 64 tests 通过；前端 39 tests + `vue-tsc`/`vite build` 通过；E2E 8 passed（用户管理/改密/主流程）；真实 API 检查全部通过（含配额、禁用/重置旧会话、级联删除、普通用户 403、审计、并发配额），临时用户/策略/审计已清理。
- 生产库已升级到 `f2a3b4c5d6e7`，api_dashboard 已重启。

### M4-F-2 主要功能完成（2026-11-03）
- 新增 `sandbox.py`：bwrap 独立 PID/net/IPC/UTS 命名空间、`--clearenv`、只读源码、tmpfs `/tmp`、uid 1000、drop caps；不传 DB/Redis/CTP 凭证。
- 新增 `strategy_worker.py` + `sandbox_protocol.py`：单实例 JSONL stdio 协议；用户代码/状态/持仓/历史 bar 由父进程送入；订单/日志/状态/outcome 回传。用户 print 捕获为日志，协议 fd 与用户 stdout 隔离。
- `strategy_core` supervisor 改为**多活动实例**：每个实例一个独立 bwrap worker 并发运行；父进程保留 DB/Redis/行情订阅；单实例崩溃只影响自己并进入恢复/退避。
- 资源限制：RLIMIT_CPU/AS/NPROC/NOFILE/FSIZE + 父进程单事件 20s watchdog；bwrap 不可用/权限不足 fail-closed。
- 性能优化：`strategy_runtime` 延迟导入 pandas/main_contract；worker 冷启动 RSS 实测约 20MB（原会拉起 pandas/OpenBLAS），默认内存上限从 1GB 收到 512MB；worker 崩溃重试增加 4/8/16/30s 退避，避免无人值守时刷日志/抢 CPU。
- `strategy_core` 容器改为 root + `SYS_ADMIN` + `seccomp=unconfined`（仅为创建 bwrap 命名空间；worker 运行时降为 uid 1000、drop caps）。
- 普通用户现在可以启动自己的实例（LIVE 仍需 `live_enabled`）；已移除全局单活动实例限制，配额仍限制实例总数。
- 验收入口：沙箱隔离测试 2 passed（无 env 密钥、网络阻断、宿主密钥不可读）；512MB 下 600MB 分配被 MemoryError 拦截；普通用户 SHADOW 启动单元测试通过；**两个活动 SHADOW 实例并发 RUNNING、各自日志独立、分别停止/删除通过**；故障代码进入 RECOVERING 并保留错误；前端构建通过。
- 24h soak 已按计划停止（改为 M4-F-3 完成后的最终综合 soak）；F-2 短时多实例/隔离/OOM/恢复已验证。真实云权限验收仍待执行。
- 用户策略回测已接入 bwrap：`backtest_sandbox_worker` 只读挂载行情数据，无 DB/Redis/网络；父进程负责进度/取消/落库。普通用户回测已开放。
- 未纳入：长时间 soak、真实云权限验收；固定资源上限（后续可按用户配额下发）。

### 下一步
- M4-F-3：`trade_accounts.owner_id`、每用户激活账号、账户级 trade_gateway/订单路由；M4-F-1 只做了 live 权限闸门，不代表账户已隔离。
- 可选收尾：按用户下发 sandbox/backtest 资源上限、长时间 soak、真实云权限验收。

### M4-F-3 核心实现（2026-11-03）
- `trade_accounts.owner_id` + 每 owner 独立激活；迁移 `a3b4c5d6e7f8`；历史账号归首个管理员；`b4c5d6e7f8a9` 回填历史订单账号。
- 交易账号 API/服务改为 owner 隔离：普通用户只见/管自己的账号，管理员可看全部；每个 owner 独立自动激活。
- `orders.account_id` + FillWriter 落库；策略订单由父进程按实例 owner 注入当前激活账号；手动单使用当前用户激活账号，无账号直接 409。
- `trade_gateway` 改为同进程多账号会话：按 `account_id` 路由到独立 CTP/ExecutionService；账号激活变更每 5s 同步；对账/结算按账号过滤；`trade.fill` 注入 account_id。
- 前端交易账号导航/顶栏对普通用户可见；手动下单入口不再仅管理员。
- 普通用户账户级查询已补：`/api/trading/positions|orders|trades|signals|account-summary|settlements` 按 owner/account 过滤；结算按 `ctp:{account_id}` source 过滤，导入仍仅管理员。
- 已测：账号 owner 隔离/独立激活、账号路由、FillWriter account_id、manual/trade_gateway、普通用户 trading 查询回归通过；后端相关 61 tests、前端 39 tests + build 通过。
- SimNow 两条记录是同一 user_id 278266 的两套前置，不算独立账号；双账号验收使用 OpenCTP 20998/20241 的临时 TTS 栈完成会话/订单路由验证。TTS 库未进生产镜像。
- 账号切换验收：同步 TTS 历史委托/成交到测试 DB 后，A(20998) 停用 → 旧 worker 终止，B(20241) 登录并对账通过。切换后 A 新订单被拒且 status 仍带 account_id=1；B 新订单 status 带 account_id=2。重启 trade_gateway 后 B 重新登录/对账，A 仍拒绝、B 正常。
- 已加入账号停用 **5 分钟 drain 窗口**：旧会话保留接收延迟成交，Router 立即拒绝旧账号新订单；窗口结束才断连。
- 确定性代码验收已补：`_ScopedBus` 对延迟 `trade.fill` 保留原 account_id；drain 窗口内旧会话不 stop、新订单被 Router 拒绝，超时后才 stop。
- 真实 TTS 延迟成交未稳定构造（回放成交时点不可控），已用确定性测试覆盖代码路径；最终综合 soak 未跑；TTS 生产 provider/镜像未接入。
- TTS 测试账号在 M4-G 验收后残留测试持仓（20998 多 1、20241 多 1）；TTS 平仓返回 1009，未能清理，不影响生产。TTS 历史委托/成交仍在。
- 热切换会话验证：测试栈 A(20998) 停用后旧 worker 被终止，B(20241) 登录；A 的新订单返回 account_id=1 的未激活错误。B 的本地测试 DB 与 TTS 历史成交未同步，B 对账 fail-closed，B 侧新订单/成交归属仍未完成。
- 4097 已定位：账号 318 使用 SimNow 7x24 前置 40001，而该前置只在 16:00–次日09:00 服务；11:47 切换到账号 331（仿真 30001）后 CTP 登录就绪并对账通过。浏览器/工作台页面不直接占用 CTP 会话，不是 4097 原因。
- OpenCTP TTS 隔离验收已做：用 TTS 6.7.11 的 `lin64/thost*_se.so` 替换临时 `openctp_ctp.libs` 后，20998（7x24）与 20241（仿真）两个独立 TTS 会话同时登录成功，余额分别为 1000 万/1100 万，均无持仓。
- 临时 TTS 应用级测试栈（独立测试 DB/Redis）已跑：`trade_gateway` 同时连接账号 1/2，两笔 `trade.order` 分别带 `account_id=1/2`，返回的 `trade.order.status` 各自保持对应 account_id；测试栈、临时库/Redis/库文件已清理。
- TTS 实际成交回报已落入独立测试 DB：账户 20998/20241 的 rb2701 成交分别写入 `account_id=1/2` 的 orders/trades，positions 和按用户过滤的 orders/trades/positions/settlements 查询均只返回各自账号。测试栈、临时库/Redis/库文件已清理。
- `trade.order.status` 的 PARTIAL 是追单执行器在成交回报到达前返回的超时状态；后续 TTS 实际成交仍正确产生。
- 该验收只使用了临时 `/tmp` 库副本；仓库/生产镜像仍是官方 CTP .so，混合 SimNow+TTS 需增加 provider 和 TTS 专用镜像/worker，当前未部署。

### M4-F 性能与运维守则（后续开发必读）
1. **沙箱 worker 不要引入 pandas/numpy/akshare 等重依赖**：`strategy_runtime` 对 `main_contract_service` 已延迟导入；常规路径 worker RSS 约 20MB，新增依赖会放大每个实例的内存。
2. worker 只做策略计算：DB/Redis/CTP/文件行情读写留在父进程；不要为省事把父进程凭证或 socket 传进 bwrap。
3. 默认 sandbox 内存上限 512MB；新增功能先测 RSS，再决定是否调整，不要随意调回 1GB。
4. 每个活动实例独立 worker；单实例崩溃退避 4/8/16/30s，不能让故障实例刷爆日志或重启风暴。
5. 多实例容量按“每 worker 20–512MB + 父进程约 100MB + tq_stream 波动”估算；tq_stream 通常是大头，避免重复行情进程。
6. 云端必须使用支持 `SYS_ADMIN + seccomp=unconfined` 的 VM/Docker；不要改成 `privileged`，也不要在 Cloud Run/Fargate/受限 K8s 上部署沙箱。
7. 用户策略回测必须走 `run_sandboxed_strategy_job`（父进程只负责队列/进度/落库）；不要绕过沙箱回到线程内执行用户代码。
8. 增加事件/状态持久化频率前先评估写放大；当前 worker 每个事件回传 state，父进程按事件写 PG。
9. 交易账号每个激活账号一个 CTP 会话/td worker；多账号先测柜台并发、内存和 flow_dir 隔离，禁止同一账号重复连接。

### M4-G 保护单（止损/止盈）进展

- 已完成保护单表/状态机/API、owner/account/instance 隔离。
- 已完成手动开仓的 `stop_loss_price` / `take_profit_price` 字段、成交后 FillWriter 创建 OCO 保护单、trade_gateway 固定价格触发与平仓引擎。
- 已完成 OCO、账户路由、只减仓平仓计划的单元测试。
- 第三步已接入：策略 `ctx.buy/sell` 支持可选 `stop_loss` / `take_profit`，SignalPipeline 传递到 OrderCommand；FillWriter 按成交创建策略实例级保护单；gateway 触发引擎支持账户级/实例级只减仓平仓。
- 第四步已接入：STOP_LOSS 支持 TICKS/PERCENT 移动止损；阈值只向有利方向移动并持久化 trail_reference；手动 API/UI、策略 SDK（trailing_ticks/trailing_percent）均可传入；ATR 暂未实现。
- 第五步核心已完成：回测/影子运行时在成交后注册本地保护单，按执行 bar 的 high/low 触发固定止损/止盈和移动止损；成交写入回测 trade_log；已补回测触发测试。
- 保护单管理页已完成：`/protective-orders`，包含状态统计、账号/状态/类型筛选、列表、新建、编辑未触发单、撤销、移动止损显示；页面复用现有主题/表格/弹窗规范。
- 回归：后端保护单/执行/对账/CTP/多交易所相关 98 tests 通过；前端 39 tests + build 通过；保护单页 E2E 1 passed。
- 2026-11-03 SimNow 真实触发验收（账号 318，7x24 40001，真实 CTP）：
  - 16:00 后登录成功，初始持仓 0；通过 `trade_gateway` → Redis `trade.order` → CTP → FillWriter 真实开仓，随后由保护单引擎触发平仓。
  - 已覆盖固定止损、固定止盈、TICKS 移动止损（trail_reference 3029 / 触发价 3027）、OCO（止损 FILLED 后止盈 CANCELLED）。
  - 全部保护单结果：STOP_LOSS FILLED ×3、TAKE_PROFIT FILLED ×1、TAKE_PROFIT CANCELLED ×1；真实平仓后 SimNow 持仓回读为 0；本地 orders/trades 全部 FILLED，account_id 均隔离为测试账号。
  - TTS 侧登录/行情/开仓已验证；TTS 平仓（多空两个方向、LIMIT、数值 OrderRef、无并发会话）均返回 1009。标准 CTP 1009 是银期转账“连接主机失败”，不是报单错误；TTS 的 OnRspOrderInsert 返回该非标准码且 ErrorMsg 为空。补上 `ExchangeID=SHFE` 后买平空头成功，但卖平多头仍 1009；判断为 TTS CTPAPI 平仓兼容层/持仓冻结问题，非止损逻辑错误。已补适配器 ExchangeID 字段；TTS 测试账号残留多头 1 手/账号，需 TickTrader 手工清理。
  - 验收中发现并修复：① ExecutionService 的 MARKET 语义必须落为 LIMIT 追价（SHFE/SimNow 不支持市价）；② CTP OrderRef 改用会话内递增数字（哈希尾号会被 SimNow 当重复）；③ OnRtnOrder 状态 3/5 是 TTS 的过渡回报，不能直接置 CANCELLED；④ 持仓查询字段 `PosiDirection`（不是 Direction）；⑤ 账户级对账需跨策略实例净额聚合（保护单平仓 instance_id=protective）；⑥ CTP 成交 OffsetFlag 保留平今/平昨语义。
- 未完成：最终综合 soak；TTS provider/独立镜像；TTS 测试账号残留持仓清理。
- 2026-11-03 多交易所验收（SimNow 318 7x24，真实 CTP）：
  - DCE `i2701`、CZCE `TA701`、GFEX `si2612`：开仓成交 → 保护单固定止损触发 → 真实平仓 `FILLED`，最终持仓归零。
  - CFFEX `IF2612`：17:00 左右在 7x24 环境开仓成交，但平仓/手工 CLOSE/CLOSE_TODAY 返回 CTP 错误 30（平仓量超过持仓）。CFFEX 正式交易时段为 9:30–11:30 / 13:00–15:15；这是非交易时段+7x24 回放仓位的限制，需正式时段用第一套环境复测，不能据此判定 CFFEX 代码错误。残留 IF 多头 1 手，需 TickTrader 手工平仓。
  - INE `sc2612`：17:00 左右开仓失败；官方 SimNow 产品页明确 7x24 支持六所（含 INE），INE 夜盘 21:00–次日02:30，当前不在可交易时段；需 21:00 后复测。INE 的 `SHFE_LIKE` 代码修复已有单测，但真实平仓未验收。
  - 结论：DCE/CZCE/GFEX 已通过；CFFEX/INE 的失败主要是测试时段不对，不能宣称全交易所验收完成；待 CFFEX 日盘、INE 夜盘分别复测。
- 持仓展示修复（2026-11-03）：
  - `trade_gateway` 每次对账后把 CTP 持仓快照写入 Redis `trade:broker_positions:{account_id}`（TTL 180s，含 checked_at/ok）。
  - `/api/trading/positions` 支持 `account_id` 过滤；有柜台快照时以柜台为展示权威，同时返回 `local_positions/broker_positions/source/broker_checked_at/broker_ok`；无快照回退本地 trades 投影。
  - 前端持仓页显示来源标签（CTP 柜台/本地投影）和对账时间；账号切换会刷新持仓。
  - 后台 API 不直接连 CTP，避免第二交易会话；本地投影继续用于策略实例归因/PnL。
  - 注意：这笔修复只增加“柜台快照展示”，不会自动把外部终端（TickTrader）成交回填到本地 orders/trades；如需完整回填，仍需 CTP 成交查询同步。
  - 后续修复：`orders/trades` 查询增加 account_id 过滤；账号切换会按激活账号刷新总览实时动态；持仓页 15s 轮询兜底柜台快照。
  - 权益：`account-summary` 支持 account_id，优先使用 trade_gateway 从 CTP 查询的 Balance/Available/CurrMargin/PositionProfit/CloseProfit；无柜台快照才回退本地估算，前端不再把本地估算强制显示为 0。
  - K 线持仓线：原来自定义 overlay 用 `timestamp=-Infinity` 且图表初始化后未重绘；改用 klinecharts 内置 `simpleTag` 水平线，初始化/持仓变化/数据加载都会重绘。
  - 行情 `contract` 去掉 `CFFEX.` 等交易所前缀；下单面板使用真实 contract，修复非 `2701` 合约的平仓按钮；E2E 已验证 IF2612 可平量和持仓线标记。
  - 持仓线标签改为自定义 overlay：有效首根 bar 时间戳、整宽虚线、左侧完整“多/空N手 @均价”文字，避免右侧价格轴截断；图表初始化/行情/持仓变化都会重绘。
  - 总览持仓行支持点击进入 `/market/{symbol}` 详情页；行内平仓按钮阻止冒泡，不会误跳转。
- 平仓校验修复（2026-11-03 夜盘发现）：
  - 手动平仓不再只按本地 trades 验可平量；有 `trade:broker_positions:{account_id}` 快照时以柜台持仓拆分平仓计划，修复“柜台有仓、本地无仓时 API 400”的隐藏 bug。
  - 保护单触发时对 CTP 持仓查询瞬时返回 0 做 3 次重试，避免把真实仓位误判为“无持仓”。
  - 总览“实时动态”仍来自本地 `trade.fill`/orders/trades 投影，不直接读取 CTP 成交；TickTrader 等外部终端的成交不会出现在该列表。要展示外部成交需另做 CTP ReqQryTrade 同步。
