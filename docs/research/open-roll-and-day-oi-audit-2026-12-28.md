# 2026-12-28 开盘换月检查、Q-12 日线覆盖门禁修复与日线 OI 方案审计

> 后续：Q-13 已执行（`day-contract-oi-enrichment-2026-12-28.md`）；当日 1m ts 字符串事故复盘见 `incident-2026-12-28-1m-ts-dtype.md`。

> 后续（2026-12-28 18:46）：Q-13 已按本方案执行，结果与残留见 `day-contract-oi-enrichment-2026-12-28.md`；本文件保留评估/方案原文。

> 时间：2026-12-28 12:00–12:35 CST（盘中检查；日线尚未收盘）。范围：只读检查实盘换月盘前路径、修复 verify_data 历史 day 覆盖盲区、评估日线 TQ/OI 方案；未改任何策略参数、OOS 证据或 2026 结果。

## 1. 2026-12-28 开盘换月检测检查

### 1.1 结论

**今天开盘没有换月事件，检测结果与市场数据一致；未发现漏检、错建计划或执行异常的证据。** 但这只是“无事件日”的零事件观察，不能替代 Q-11 的真实有事件 T3 演练。

### 1.2 证据

- **TQ 实时主力 vs 历史映射**：`main_contract_history.json` 最新映射日为 2026-12-25（覆盖 86 品种）；用 `live_main_contract` 读取当前 TQ 快照主力合约，**86/86 与 12-25 映射一致，0 差异、0 缺失**。快照 `ts=2026-12-28 11:29:59 CST`，是今日实时数据而非隔夜旧值。
- **首段前检测窗口**：`roll/preopen.py` 在本地小时 8/9/20/21、首段前 35 分钟至首段后 5 分钟检测；周末后首个交易日，夜盘品种首段为 12-25 21:00，日盘品种为 12-28 09:00/09:30。今日 TQ 主力与 12-25 映射完全相同，`build_preopen_events` 不会产生事件；按设计无事件时不写 `roll:checked:2026-12-28:preopen`、不打印“盘前换月检测”日志（已确认 Redis 无该 key）。
- **DB/执行侧**：`roll_events_validated.json` 最近事件为 2026-12-25（ec 等），无 2026-12-28 事件；`roll_plans` 仅 2 条历史手工计划（2026-11-24，`trigger_source=manual`，均 COMPLETED），无今日新增；今日 `orders=0`、`strategy_logs=0`；`strategy_instances=0`（当前无运行中策略实例），不存在待推进的自动换月计划。
- **网关日志**：trade_gateway 自 2026-12-27 06:52 起运行；今日 08:55:04 CTP 交易 worker 启动，08:55:21 账号 1690 因 `query_trade` 超时短暂 `reconciled=False`，08:55:24 恢复“CTP 对账恢复通过”，08:55 完成重启同步（订单 0）；之后 settlement 拉取正常。**未见任何 roll/换月错误日志**；今日无 roll 日志是因为 preopen 事件为 0、无计划可推进。
- **限制**：`_roll_once` 在 events=0 时不记录任何正日志/水位，因此无法从日志单独证明“循环确实执行过”；本次是通过实时主力对比 + 代码路径 + 无异常 DB/订单证据判定零事件正确。若要强审计，建议后续给 preopen 增加每日一次的无事件摘要（可选观测改进，不是数据/换月缺陷）。

## 2. Q-12 审计盲区修复：verify_data 历史日线覆盖门禁

### 2.1 修复内容

- `backend/scripts/data/verify_data.py` 新增：
  - `KIND_DAY_COVERAGE = "day_coverage"`；
  - `_check_day_coverage()`：对主层 `bars/day`，用 5m（缺失时回退 1m）按 `trading_day_of` 推导**已收盘历史交易日**，若该日有分钟数据但主层 day 无 bar，报告 `历史日线覆盖缺失`；跳过 L7（次主连不保证逐日同步）与 5 个 NO_SOURCE；`today` 仍由既有“收盘后今日覆盖”检查负责，避免盘中误报；`_minute_trading_days` 使用时间戳→交易日缓存。
  - 该门禁能发现“缺 day 但 5m/1m 在”的缺口（本次 11-12 对 60 个有 1m 的品种），补上了 Q-12 暴露的审计盲区。
- 测试：`backend/tests/processes/test_verify_data_script.py` 新增 `TestHistoricalDayCoverage`（缺历史 day 报错、缺 today 不报、完整覆盖通过、L7/NO_SOURCE 跳过、verify_symbol 集成）。
- 当前数据复跑：`verify_data --cross` 850 组合、**新问题 0、已知豁免 4**、全部通过；`--future-only` 0 问题。测试 `test_verify_data_script.py` + `test_maintenance.py` 共 180 项通过；ruff/format 通过；ratchet backend 通过。
- 限制（保留披露）：5 个 NO_SOURCE（JR/LR/PM/RI/WH）无源，不参与；L7 不参与；若某种资产**所有分钟周期与 day 同时缺失**，本门禁不会凭日历推断；该情况仍由分钟 gap/其他检查暴露。

### 2.2 状态

Q-12 的“day 覆盖审计盲区”已修复并验证；数据缺口（11-12）已于上一轮补齐。Q-12 可从 backlog 待办移出，历史保留在 git 与本文件。

## 3. 日线 TQ 替换 vs 在现有日线上新增 OI

### 3.1 当前 OI 覆盖

`backend/data/bars/day`（主层，86 品种，85,372 行）：

| 维度 | 有 OI | 总行数 | 覆盖率 |
|---|---:|---:|---:|
| 全部 | 8,087 | 85,372 | **9.47%** |
| 2022 | 128 | 8,922 | 1.4% |
| 2023 | 1,490 | 17,687 | 8.4% |
| 2024 | 1,291 | 18,751 | 6.9% |
| 2025 | 1,233 | 19,938 | 6.2% |
| 2026 | 3,945 | 20,064 | 19.7% |

- 缺 OI 共 **77,285 行**：其中 `contract` 为具体月份合约（可直连 TQ 合约）**60,371 行**；`contract` 为 L 系列连续码（`apl8`/`rbl8` 等，无法直接确定具体合约）**16,914 行**（集中在 2022–2023 年）；其余 908 行“other”已有 OI。
- 来源：历史 TDX day 行普遍 OI 为空；2026-12-07 后日线已基本是 TQ/tick/tdx 且 OI 完整；缺 OI 主要是 **2022–2026-11 的历史 TDX 日线**。
- 注意：已有 OI 并不全部可靠。例：`lh 2026-11-23` 本地行 `contract=lh2703` 但 `series=lh2701`、close=10060、OI=120272；TQ `DCE.lh2703` 当日 close=9700、close_oi=183833。该行本地价格/合约字段与 TQ 具体合约不一致，不能直接按 contract 补 OI 或替换。

### 3.2 全量替换成 TQ 日线：不建议

- 2022–2025-12-09 的研究 canonical 基于 **TDX L8** 主力/换月口径（换月事件由 TDX L8 + TQ 日线指纹验证）；TQ `KQ.m` 是 TQ 自己的主力连续，历史换月日/主力选择与 TDX L8 并非逐日相同；直接全量替换会把日线 `contract`、换月边界与价格口径换掉，**破坏 canonical 与全部 in-sample/OOS 的可比性**，需重跑所有验证，不能当作单纯补 OI。
- 实测 TQ 具体合约 OHLCV 与现有 TDX L8 也不完全一致：AP 2026-11-12 TQ `KQ.m` open=5980 vs TDX L8/TQ 具体合约 `AP701` open=5988；ec 部分日期 TQ 具体合约 close 与本地不同（例如 2026-11-02 本地 2553 vs TQ 2540）；lh 11-23 甚至存在本地 contract/series 不一致。
- 2026-12-10 起 canonical 已用 TQ mainmap，近期条本身品源已主要是 TQ/tick/tdx 且 OI 完整；“全量替换”只会影响 2022–2026 历史 TDX 段，收益低、回归风险大。

### 3.3 对现有日线新增 OI：技术可行，建议按“OI-only enrichment”分阶段做

- **TQ 具体合约日线确实有 OI**：探测当前及已到期合约均成功（`get_kline_serial(exchange.contract, 86400, data_length=800~1600)`，返回 `open_oi`/`close_oi`）：
  - `CZCE.AP701` 2026-11-12：close_oi=161475、open_oi=145921（与本地 TQ fallback 一致）；
  - `SHFE.rb2405` 2024-03-15：close_oi=2,324,008；`DCE.i2405`：478,660；
  - `SHFE.rb2310` 2023-06-01：close_oi=2,057,886；`CZCE.AP410` 2024-06-03：close_oi=177,712；`CZCE.AP605` 2026-05-06：144。
- **5 品种试跑**（AP/rb/i/ec/lh）：每品种 1,105 行（ec 813）；AP/rb/i/lh 各 839 行可解析具体合约、ec 813 行全部可解析；TQ 对已解析行 OI 可用；其余 266 行/品种为 2022–2023 L 系列，无法按 contract 直连。已有 OI 的对账：rb 39/39 全匹配、ec 39/39、AP 36/39、i 35/39、lh 34/39；不一致多来自本地 contract/series 与实际价格不一致（如 lh 11-23），不是单纯取数误差。
- **建议方案（尚未改数据，Q-13）**：
  1. **阶段 1（安全增量）**：只对 `contract` 为具体月份且 `contract`/`series`/价格与 TQ 合约能对齐的行补缺失 OI；保留原 OHLCV/source/contract/series 不动；新增独立导出/审计列（或 sidecar）记录 `oi_source=tq`、`oi_contract`；已有 OI 不直接覆盖，先对账差异并列出异常（如 lh 11-23）；先 dry-run 出覆盖率/差异/异常清单，备份后原子写入，再跑 verify_data。
  2. **阶段 2（L 系列 16,914 行）**：用已验证的换月时间线把 L8 行映射到实际具体合约，映射唯一且价格/合约校验通过才补；2022-06～2022-12 等无可靠映射的预热段保持空值并披露，不猜。
  3. **不做**：不要把 TQ `KQ.m` OI 按日期硬贴到不等合约的 TDX 行；不要用全量 TQ 日线替换现有 OHLCV。
- 影响：OI-only 不改 OHLCV/换月/已有策略结果；但仍属于日线数据内容变化，应记录数据版本（如 `day-oi-20261228`）与覆盖率/异常清单；如未来策略使用 OI 特征，需新预注册/重跑，不得回改 2026 OOS 结论。

## 4. 产物与证据

- 代码/测试：`backend/scripts/data/verify_data.py`、`backend/tests/processes/test_verify_data_script.py`（本提交）。
- 实盘只读证据：TQ Redis 快照 2026-12-28 11:29:59（86/86 合约）；trade_gateway 日志 08:55–09:18；DB `roll_plans`/`orders`/`strategy_logs` 检查；`main_contract_history.json` 映射 12-25。
- OI 探测脚本与输出：`m0/diag_tq_oi*.py`、`m0/pilot_day_oi.py`、`m0/oi_audit.py`、`m0/oi_contract_audit.py`（诊断用，未改数据）。
