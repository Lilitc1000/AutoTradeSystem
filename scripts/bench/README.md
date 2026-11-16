# scripts/bench/：tick 订阅压测

`tick_load.py` 用于在接真实行情前/开盘时压测 **TQ tick 订阅 → 队列 → 1m/3m/15m 聚合**
链路，量化吞吐与资源占用。只读行情、只在内存统计：**不写 Redis / Parquet / 数据库，
不启动业务进程，不影响运行时**。

- 真实模式：同步 `TqApi + get_quote_list`（与 `processes/tq_stream.py` 同款订阅），
  断线显式重建连接并计数。
- `--dry-run`：本地合成 tick，无网络、无第三方依赖，周日/离线可自测脚本本身。
- 聚合复用生产 `BarAggregator`（`backend/src/.../bar_aggregator.py`），
  3m/15m 由同一 tick 流分桶，与 `md_gateway`/`tq_stream` 的语义一致。

## 凭据（铁律）

- 只从环境变量 `TQ_USER` / `TQ_PASS` 读取，**不读 .env 文件、不打印、不落盘**。
- 运行前只检查变量是否存在，不查看值：

  ```bash
  test -n "$TQ_USER" && test -n "$TQ_PASS" && echo "TQ env present"
  ```

- 不要在命令行里内联 `TQ_USER=... TQ_PASS=...`（会进 shell history / 进程列表）；
  使用容器或当前 shell 已注入的环境变量。缺失时脚本退出码 `2`，只报变量名。

## 快速自测（--dry-run，周日可跑）

```bash
# 1 品种 × 10s；--sim-speed 120 让行情时间加速，跨分钟验证 1m/3m/15m 聚合
python3 scripts/bench/tick_load.py --dry-run --symbols rb \
  --duration 10 --rate-per-symbol 20 --sim-speed 120

# 10 品种 × 10s
python3 scripts/bench/tick_load.py --dry-run --count 10 --duration 10

# 86 品种 × 30s（粗略冒烟，非正式压测）
python3 scripts/bench/tick_load.py --dry-run --count 86 --duration 30

# 报告落盘（建议 /tmp，避免污染仓库）
python3 scripts/bench/tick_load.py --dry-run --count 86 --duration 10 \
  --json-out /tmp/tick-load-dryrun-86.json
```

> `--sim-speed` 只推进 **tick 的行情时间**（用于闭合 K 线），不改变真实调度速率，
> 因此 tick/s、到达间隔、RSS 等指标仍按真实时间测量。

## 真实 TQ 模式（交易时段）

在 app 容器内运行（镜像已装 `tqsdk`，主机不装依赖）：

```bash
# 容器内，确保 TQ_USER/TQ_PASS 已在环境中
cd /workspace
PYTHONPATH=backend/src python3 scripts/bench/tick_load.py \
  --symbols rb,hc,i --duration 600 \
  --json-out /tmp/tick-load-3-10m.json
```

- 省略 `--symbols` 时订阅注册表全部品种（当前 86 个）；`--count 10` 取排序前 10 个
  （排序靠前未必活跃，正式压测建议显式列品种）。
- 品种大小写不敏感匹配，与 `tq_stream` 一致；未注册品种会打印跳过。
- **休市/非交易时段不会产生 tick**：脚本判 `FAIL(no_ticks)` 并退出 `1`，这是环境
  限制而非代码失败；请在日盘/夜盘时段复测，或记 `EXEMPT`。
- 真实模式只订阅 quote，不额外订阅 TQ K 线序列（避免配额与启动开销）；
  K 线条数由脚本内 `BarAggregator` 从 tick 聚合得出。

## 压测矩阵（建议）

先 dry-run 全矩阵，开盘后按 1 → 10 → 86 阶梯上量：

| 品种数 | 时长 | 目的 |
|---|---|---|
| 1 | 10 min | 基线：单品种吞吐/延迟/聚合正确性 |
| 10 | 10 min | 中小组合常见规模 |
| 86 | 10 min | 全市场订阅，队列与 RSS 主要门槛 |
| 1 | 30 min | 长稳：内存增长、重连 |
| 10 | 30 min | 长稳：中小组合 |
| 86 | 30 min | 全市场长稳（发布前门禁） |

命令模板：

```bash
# 1 品种 10 分钟
python3 scripts/bench/tick_load.py --symbols rb --duration 600
# 10 品种 10 分钟
python3 scripts/bench/tick_load.py --symbols rb,hc,i,j,jm,m,y,TA,MA,CF --duration 600
# 86 品种 10 分钟（全部注册品种）
python3 scripts/bench/tick_load.py --duration 600
# 30 分钟把 --duration 改 1800
```

## 指标口径

| 指标 | 口径 |
|---|---|
| `ticks.per_sec` | 消费端收到 tick 数 / 实际运行秒数（drain 阶段不计入） |
| `arrival_interval_ms` | **同一品种相邻 tick 到达间隔**（生产端 monotonic 时间差），合并所有品种算 p50/p95/max；样本 <20 时不参与判定 |
| `dispatch_latency_ms` | 入队 → 消费者取出/处理的延迟 p50/p95，用于观察队列健康 |
| `queue` | 主线程每 `--sample-interval` 采样 `qsize()`：peak / avg / 结束时值；队列满时生产端丢弃并计 `dropped` |
| `rss_mb` | `/proc/self/status` 的 VmRSS + VmHWM（峰值）；`delta` = end - start |
| `reconnects` | 真实模式重建 TqApi 的次数（首次连接不算） |
| `bars` | 本次运行内闭合的 1m/3m/15m K 线条数（由 tick 聚合） |

## 阈值与失败判定（默认）

| 判定项 | 参数 | 默认阈值 | FAIL 条件 |
|---|---|---|---|
| 到达间隔 p95 | `--max-p95-ms` | 2000 ms | p95 > 阈值（且间隔样本 ≥20） |
| 队列积压 | `--max-queue` | 1000 | 采样峰值 > 阈值 |
| tick 丢弃 | 无开关（硬失败） | 0 | `dropped > 0` |
| RSS 峰值 | `--max-rss-mb` | 600 MB | peak > 阈值 |
| 重连次数 | `--max-reconnects` | 2 | reconnects > 阈值 |
| 无行情 | 无开关 | — | `received == 0` |

- 退出码：`0` = PASS；`1` = 任一 FAIL（含 `no_ticks`）；`2` = 参数 / 凭据 / 依赖错误。
- 聚合条数只作观测，不设硬门槛：受交易时段、品种活跃度、`--sim-speed` 影响。
- 真实模式若 `p95` 偏大但 `dispatch_latency` 很小，通常是**品种本身成交稀疏**，
  应结合 `per_symbol_median/max` 与活跃品种数解读，而非直接判链路问题。
- `--sim-speed 1` 的短时 dry-run 若不足 1 分钟，`bars` 为 0 属正常（没有跨周期边界）。

## 结果落盘与清理

- 默认只打印；`--json-out` 才写文件，建议 `/tmp/tick-load-<scenario>.json`，不进仓库。
- 脚本不产生业务数据；无需清理 DB/Redis/Parquet。若写了 `/tmp` 报告，验收后按需删除。

## 与生产 `tq_stream` 的差异（解读注意）

1. 本脚本**不发布 Redis、不落 Parquet、不驱动策略**，只测订阅与聚合吞吐。
2. 真实模式为单线程 `TqApi` + 后台消费者线程；生产 `tq_stream` 是单进程同步循环 + Redis I/O，
   因此本脚本的 tick/s 是**行情与聚合链路的上界参考**，不等于生产端到端吞吐。
3. 重连由脚本显式重建 `TqApi` 并计数；生产端由 `tq_stream` 自身循环处理。
