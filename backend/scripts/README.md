# backend/scripts/ 目录语义

只放**后端领域脚本**：依赖 `backend` 环境、`PYTHONPATH=src`、数据库或行情数据。
跨模块 / 开发环境 / agent 工作流脚本见仓库根 `scripts/README.md`。

运行约定：命令从 `backend/` 目录执行，脚本路径写作 `scripts/<分类>/xxx.py`；
容器内工作目录是 `/workspace/backend`。`maintenance.py` 也按这个相对路径调用。

| 子目录 | 内容 |
|---|---|
| `data/` | 行情数据管道（stable） |
| `repair/` | 一次性修复（oneoff） |
| `seed/` | E2E 测试播种 |
| `dev/` | 调试与环境验证 |
| `oneoff/` | 一次性/项目期脚本 |
| `ctp_probe/` | CTP 探针（被镜像引用，禁止移动） |

## 数据管道（data，stable）

| 脚本 | 用途 | 注意 |
|---|---|---|
| `backfill.py` | 校验数据新鲜度，只补缺口，不重拿已最新数据；ExHq 后残留 day 做有界 TQ 回退 | `maintenance.py` 每日 16:30 调用；`--tq-day-fallback-only --target-day <day>` 供 maintenance 在 roll_map 刷新后复查残留 day 缺口（不跑 ExHq） |
| `build_intervals.py` | 1m 聚合 3m/5m/15m/30m/60m/4h | `maintenance.py` 调用 |
| `finalize_last_bar.py` | TQ 无状态末根补拉：最近 12h session 末根，只补本地缺的 1m（`source=tq`） | `maintenance.py` 16:30（build 前，兜底）与各收盘后短窗口重试（收盘 +30s，失败 2/5/10/20/30 分钟）；不常驻、无 pending；`--symbols/--target-ts` 手工补 |
| `build_roll_events.py` | 用 TQ 具体合约日线 open 生成换月事件（唯一入口） | L7/L8 仅离线校验；不覆盖生产需显式 `--out` |
| `refresh_roll_data.py` | 换月映射刷新编排（TQ map → 换月事件 → validate） | maintenance 在 backfill/future 后、build/contract_labels 前调用；fetch 显式传 `--days 1500`（与 fetch 默认同源）；本次新增/变更事件 unverified 记 `roll_validate=FAIL` 并保留旧 validated |
| `fetch_contract_map.py` | 主力合约历史映射 → `main_contract_history.json` | 依赖 TQ 凭证；默认 `--days 1500`（约 6 年，2026-12 覆盖到 2020-10）；**勿退回 800**，否则 2023-07 前换月映射被截断；refresh 编排显式传 `--days 1500` |
| `fetch_exhq.py` | 通达信扩展行情取数（定时任务主数据源） | 匿名协议，端口 7727；新行显式 `source=tdx`，合并保留既有行来源 |
| `tq_day_backfill.py` | ExHq 后残留 day 缺口的有界 TQ 日线定向回退（供 backfill 调用） | KQ.m 只取数 + `wait_update` 等首帧；`contract/series` 必须由 `MainContractMap.has_mapping` 严格覆盖目标日的具体合约；只写缺失目标日 `source=tq`/不碰 1m；单品种 45s、连续 2 次超时熔断、整批 300s；解析/未列异常边界只记 deferred |
| `fetch_history.py` | akshare 历史行情 → Parquet | 与 `fetch_tq.py` 分工见文件头 |
| `fetch_instruments.py` | 品种目录 → `instrument_catalog.json` | `instrument_registry.py` 依赖 |
| `fetch_tq.py` | TQSDK 主力连续行情导入 | 与新浪/通达信口径差异见文件头 |
| `import_tdx.py` | 通达信 `.lc1` / `.day` → Parquet | day 锚定拼接，勿随意改 |
| `merge_tdx_cache.py` | 期货通缓存 minline 合并进主目录 | 原子替换，支持 `--dry-run` |
| `lifecycle.py` | tick/1m 保留最近 N 天并清理 | `maintenance.py` 调用 |
| `resolve_roll_fallbacks.py` | 用 tqsdk 合约报价兜底未验证换月事件 | 只处理 `verified=false` |
| `validate_roll_events.py` | 换月事件校验 | — |
| `audit_roll_alignment.py` | 只读审计换月事件与 1m bar 价格对齐（new/old/both/unknown/no_bar） | 输出 JSON+Markdown；不修改 Parquet；无 1m 的旧事件记 no_bar |
| `verify_data.py` | OHLC/间隔/收盘覆盖/聚合一致性/跳变校验 | `maintenance.py` 调用；失败不阻断维护 |
| `reconcile_intervals.py` | session bucket 派生 5m/15m/60m，TDX/TQ/重叠三段对账 + 差异分类 | 只读不写生产；默认报告落 `data/acceptance/20261116/reconcile-v2/`；`--days` 默认 30，`--compare-tq` 可选 |
| `repair_bar_metadata.py` | 一次性补派生 Parquet 的 `symbol`/`interval_minutes`（默认 dry-run） | 只改这两列，OHLCV/series/contract/source 不动；`--apply` 前备份 + manifest，`--rollback` 可逆 |
| `repair_bar_contract_labels.py` | 按主力映射只修 K 线 `contract` 标签（默认 dry-run） | 默认最近 7 天（`--days`）或 `--start/--end`；`--symbols` 默认全部（无映射/NO_SOURCE 跳过）；只改 contract，OHLCV/series/source 不动；`--apply` 前备份 + manifest，`--rollback` 可逆；apply 后仍有映射缺失行（`blocked>0`）即非零退出并列出 symbol/day；maintenance 每日在 roll_map 刷新后、build 后调用 |
| `repair_bar_series.py` | 按来源证据补 K 线空 `series`（默认 dry-run） | 默认最近 7 天（`--days`）或 `--start/--end`；只补空/空串/NaN 且 `source∈{ctp,tq,tdx,tick}`、`contract` 非空的行成 `series=contract`；非空 series、OHLCV/contract/source 不动；`legacy`/NO_SOURCE/无 contract 跳过不猜（不算失败）；`--apply` 前备份 + manifest，`--rollback` 可逆；apply 后来源已知仍空即非零退出；maintenance 在 contract_labels 之后、integrity 之前调用 |

## 一次性脚本（oneoff）

| 脚本 | 用途 | 注意 |
|---|---|---|
| `repair_legacy_duplicate_orders.py` | P0-4 历史重复订单行修复 | 幂等；只补字段/迁移成交，不删行 |
| `repair_mislinked_broker_order.py` | B6 柜台快照误关联修复 | 不删账本，可重复执行 |
| `repair_stale_submitted_orders.py` | B7 把柜台已撤单标记为 CANCELLED | 依据柜台快照，幂等 |
| `normalize_parquet_contract_case.py` | P2-12 历史 `data/bars` Parquet contract 列统一小写 | 默认 dry-run；`--apply` 前备份 + manifest sha256；`--rollback` 可逆；不碰 `/mnt/d/ds` |

> 历史一次性脚本 `fetch_batched.py`（TQSDK 分批）、`reimport_all.sh`（全品种 5m 重导）、
> `soak_m4f2.py`（M4-F-2 SHADOW soak）已于 2026-11-22 删除：TQSDK 已退役、SHADOW 已移除、
> B-004 已 `SUPERSEDED`；需要历史行为时查 git 历史，不再保留可执行副本。

## 测试与环境辅助（seed / dev）

| 脚本 | 用途 | 注意 |
|---|---|---|
| `seed_e2e_user.py` | 创建/重置/删除 E2E 临时账号 | 幂等；凭据必填、弱口令与非测试库默认拒绝（`E2E_ALLOW_DB` 显式放行）；`E2E_DELETE=1` 删除 |
| `seed_e2e_trading_data.py` | 播种/清理假 CTP 账号、保护单、结算记录 | 只服务 Wave 3 E2E，禁止真实凭证；账号须 `e2e_` 前缀，复用 seed_e2e_user 的库守卫 |
| `verify_env.sh` | 环境重建后一键验证（CTP import / alembic / pytest / SimNow / 回放） | 容器内运行 |
| `kill_proc.py` | 按 cmdline 关键字杀进程 | 容器无 pkill/pgrep 的替代 |
| `reset_strategy_domain.py` | 开发期清空策略域 10 张表，并按当前默认模板为 active 用户重新 seed 普通 CODE 策略 | 默认 dry-run；`--apply` 单事务、失败整体回滚；只读 `DATABASE_URL`；在线实例或 PENDING/RUNNING 回测需 `--force`、活动保护单（ARMED/TRIGGERED/EXECUTING）需 `--allow-orphan-protectives`（保护单不在删除范围）；只读归档 `strategy_pending_signals_archive` 不删除，受影响行数记入 audit detail |

## CTP 探针（probe，镜像直接引用）

| 脚本 | 用途 | 注意 |
|---|---|---|
| `fake_dmidecode.sh` | 假 dmidecode（WSL2 无 DMI 表） | **Dockerfile COPY，禁止移动** |
| `fetch_ctp_headers.sh` | 拉 openctp 头文件/预编译 so 到 `/opt/ctp` | **Dockerfile COPY，禁止移动** |
| `patch_gbk.sh` | 二进制 patch locale `zh_CN.GB18030` → `C` | **Dockerfile COPY，禁止移动** |
| `py_login.py` | Python 版 CTP 登录探针 | 容器内运行 |
| `py_md_sub.py` | 实时行情订阅探针 | 夜盘窗口验证 |
| `py_order_probe.py` | 报单探针（挂单/撤单） | 价格远离市价，避免成交 |
| `py_close_probe.py` | 平仓诊断探针（B-009）：打印实际报单字段/回调来源/ErrorID | test-only；默认限价远离市价，不接生产 DB/Redis |
| `td_gateway_probe.py` | td worker 真连验证（生产路径） | 与独立探针的区别见文件头 |
| `run_chain.sh` / `stop_chain.sh` | 影子链路启停 | 容器内运行 |
| `run_order_test.sh` | 批量报单探针 | 绕开外层 shell 引号 |

## 移动/重命名脚本前

仓库内至少四类引用源，必须全部 grep 确认：

1. `.devcontainer/Dockerfile`（`ctp_probe` 的 3 个 shell，COPY 路径）
2. `backend/src/.../processes/maintenance.py`（`scripts/data/backfill.py` /
   `build_intervals.py` / `lifecycle.py` / `verify_data.py`）
3. `scripts/test/run_e2e.sh`（`scripts/seed/seed_e2e_user.py` /
   `seed_e2e_trading_data.py`）
4. `docs/`、`AGENTS.md`、`docs/backlog.md`、验收记录中的命令示例

移动后跑相关测试（至少 R1）并更新上述引用；不要在没有引用清单的情况下批量移动。

## 新增脚本

按根 `scripts/README.md` 的决策树和准入清单执行。一次性脚本在文件头标注
`@stability: oneoff`，闭环后删除或归档，不长期占用目录。
