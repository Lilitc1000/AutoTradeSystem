# Wave D · 派生一致性修复与 12-07～10 数据迁移（设计页）

状态：待主 agent/用户确认 ｜ 角色：architect ｜ 日期：2026-12-11
目标一句话：一致性按血缘/交易日正确判定，补齐 dirty 闭环与不完整桶守卫，在不覆盖 1m、不伪造合约的前提下修复 12-07～10 数据并打破 roll_map 循环。

## 1. 不变量（逐条可检验）

| 编号 | 不变量 |
|---|---|
| INV-D-1 | 数值一致性只在同一 `(contract, series, source)` 血缘内比较；无同血缘只记 `lineage_mismatch`，**不计 numeric FAIL**。 |
| INV-D-2 | 一致性与完整性一律按 `trading_calendar.trading_day_of` 的交易日窗口，不用自然日 `normalize()` 截断。 |
| INV-D-3 | 任何 1m 补写/更新（backfill、tq_stream `late_final`、缺根 `data_gap`、`_seed_symbol` 丢弃的 late）必须写 dirty entry（symbol/late_ts/late_interval/reason）；不得静默丢弃。 |
| INV-D-4 | 派生桶落盘前必须覆盖 `expected_minutes(symbol, bucket, bucket_end)`；不完整的**最后桶**不写/不覆盖已有行，记录 gap；完整历史行不得变化。 |
| INV-D-5 | 修复只在精确 session 外执行：`is_tradable(symbol, now)==False` 且品种已知（`static_sessions` 非空）；未知/判断异常保守延后。 |
| INV-D-6 | 清 dirty 必须同时满足：修复子进程成功 + 该品种每个 affected day numeric 一致 + compare-and-delete 快照匹配；任一不满足保留。 |
| INV-D-7 | 数据迁移只写有证据的 `(symbol, trading_day, contract)`；保持 `series/source/OHLCV` 不变；dry-run → 备份 → apply → 可回滚；不得伪造。 |
| INV-D-8 | consistency/integrity/dirty 全量清单结构化落盘；日志可截断，报告文件不可截断。 |
| INV-D-9 | 锁语义不变：全局构建锁覆盖派生写入；Redis 不可用时全量 build fail-closed、repair/clear fail-soft 保留 dirty。 |

## 2. 影响面与改动顺序

| 文件/函数 | 改动 | 批次 |
|---|---|---|
| `processes/derived_repair.py`：`_symbol_consistency_issues`/`consistency_issues`/`clear_dirty_entries` | 新增 `consistency_report`（numeric/lineage/skipped）；交易日窗口；血缘分组；dirty 写入唯一实现；按 affected day 清理 | D1/D2 |
| `processes/maintenance.py`：`_derived_consistency_gate`、6.3 清 dirty | gate 用 report，numeric FAIL、lineage WARN；报告落盘；清 dirty 前逐 affected day 检查 | D1 |
| `processes/tq_stream.py`：`_mark_data_gap`、`_seed_symbol`、`_record_late_bars` | 派生 interval 的 late/缺根写 dirty；seed 的 `pop_gaps`/`pop_late_bars` 不得丢弃 | D2 |
| `scripts/data/backfill.py`、`fetch_exhq.py` | `--report-json` 回报写入 symbol/interval/ts；backfill 对 1m 写入写 dirty；Redis 失败 exit 1 | D2 |
| `scripts/data/build_intervals.py` | 最后桶 `expected_minutes` 守卫；不完整不出行；`--replace-start` 同样守卫；输出 gap JSON | D2 |
| `processes/repair_worker.py` | `repair_allowed` 用 `static_sessions`+`is_tradable`，未知/异常延后；锁/compare-delete 不变 | D3 |
| 新一次性脚本 `scripts/data/repair_legacy_contract.py` | 12-07～09 contract 回填；dry-run/备份/回滚/报告/证据校验 | D3/D4 |
| 数据 | `backend/data/backups/...`、`main_contract_history.json`、12-10 派生文件 | D4 |

顺序：D0 → D1 → D2 → D3 → D4.1 映射 → D4.2 回填 → D4.3 重建 → D4.4 验收。D1 先落地才能让 12-07～09 从 numeric FAIL 降为 lineage 报告并解锁当天门禁。

## 3. 失败路径（fail-closed 优先）

| 场景 | 行为 | 证据/退出 |
|---|---|---|
| Redis 不可用（tq_stream 写 dirty） | 告警，行情主循环继续；`data_gap` 保留；一致性门禁兜底，不静默 | warning + Redis key 缺失 |
| Redis 不可用（backfill 写 dirty） | `dirty_mark_failed`，backfill exit 1；maintenance 记 FAIL，跳过 lifecycle/verify | exit 1 + 日志 |
| Redis 不可用（repair/clear） | 全部 deferred / 保留 dirty，下一轮重试 | `derived_repair=DEFERRED` |
| 全局构建锁被占/不可用 | 全量 build FAIL（跳过 lifecycle/verify）；逐品种 repair deferred | `build=FAIL` |
| TQ 无凭证 | `roll_map=FAIL` 保留旧映射；contract 回填缺证据的 symbol/day BLOCKED；12-10 重建仍可做 | `roll_map=FAIL` + BLOCKED 清单 |
| 1m 不完整 | 最后桶不写；numeric FAIL；dirty 保留；不得覆盖已有完整历史 | `incomplete_bucket` JSON |
| day 映射缺失/跨换月 | 按交易日查映射；缺失跳过并报告，不猜；换月按交易日首根分界 | BLOCKED 清单 |
| 历史 L8 无具体合约 | 不回填；只报 lineage mismatch；不伪造 | report |
| 重建失败/写坏 | 用备份回滚；dirty 保留；不得用坏数据清标记 | 回滚 manifest |
| 锁 token 不匹配 | 不删他人锁，依赖 TTL | warning |

## 4. 批次矩阵（每批可独立开会话执行）

统一硬约束：实现前 1 页设计 → 只改本批范围 → 受影响 T0/T1a + 批次门禁 `r0f` 一次（不双跑 R1/R0）→ reviewer 只审本批 diff → 最多 2 轮修复。

| Wave | 范围 | 依赖 | 必须守住 | 交付物 | 独立验收 |
|---|---|---|---|---|---|
| **D0**（现在–02:35） | 只读基线、备份、凭证可用性（只记 BOOLEAN）、dry-run 方案确认；不改业务代码 | 无 | INV-D-7/8 | baseline.json、备份 manifest、12-10 26 品种清单、12-07～09 映射样本 | W-D-01/02 |
| **D1**（02:35 后） | `derived_repair` 一致性 report/交易日窗口/血缘；`maintenance` gate+affected-day 清理+报告落盘；测试 | D0 | INV-D-1/2/6/8 | diff、单测日志、report JSON | W-D-03/04/07/08 |
| **D2**（日盘休市） | tq_stream dirty 闭环；backfill/fetch_exhq 回报+dirty；build_intervals 不完整桶守卫；测试 | D1 | INV-D-3/4/8/9 | diff、单测日志、dirty 证据 | W-D-03/05/06/09/10 |
| **D3**（休市） | `repair_worker` 精确 session；回填脚本 dry-run/备份/回滚；测试 | D2 | INV-D-5/7 | diff、dry-run 报告、回滚演练 | W-D-11/12 |
| **D4**（休市） | D4.1 刷新映射；D4.2 回填 contract；D4.3 重建 12-10 末桶；D4.4 gates/dirty/样本 | D1/D2/D3 + TQ 凭证 | INV-D-1/4/6/7 | 前后计数、样本行、日志、回滚点 | W-D-12～15 |

D4 执行顺序（不可颠倒）：
1. `refresh_roll_data.py --force-map --status-json <tmp>`（TQ 凭证来自环境，不落文档）→ 映射最新 ≥ 2026-12-10；失败则 D4.2 BLOCKED，仅保留已有证据样本。
2. 回填脚本 `--start 2026-12-07 --end 2026-12-10 --dry-run` → 人工核对 → `--apply`（写前备份）。
3. 确认 12-10 的 1m 末段完整（AP 14:59、TS/TF/TL 15:14 存在）→ 通过 `derived_repair.repair_symbols` 持全局锁执行 `build_intervals --symbols <26> --replace-start 2026-12-10`；禁止裸跑、禁止 `--replace`。
4. 重跑 consistency/integrity/traceability、SCAN dirty、读映射、样本行。

## 5. 验收标准（命令均在 app 容器内 `/workspace/backend`；测试用 `bash scripts/agent/test.sh`）

| 编号 | 检查 | 命令/操作 | 判定 | 证据 |
|---|---|---|---|---|
| W-D-01 | 备份完整 | `ls backend/data/backups/derived-repair-20261211/`；manifest 行数与 sha256 对比 | 26×6 派生 + 1m 样本 + 映射/roll 文件齐全 | manifest、sha256 |
| W-D-02 | 只读基线 | 容器内 pandas 统计 1m contract 空行、consistency numeric/lineage、dirty keys | baseline.json 生成，数字可复核 | baseline.json |
| W-D-03 | 单测 | `test.sh pytest tests/processes/test_derived_repair.py tests/processes/test_build_intervals.py tests/processes/test_repair_worker.py tests/processes/test_tq_stream.py -q` | 0 failed/0 error | 日志 |
| W-D-04 | T1 子集 | `test.sh pytest tests/processes tests/scripts -q` | 0 failed/0 error | 日志 |
| W-D-05 | 批次门禁 | `test.sh r0f`（每批一次，不跑 R0/R1 双份） | 0 failed/0 error | 日志 |
| W-D-06 | MIG | 本波无 `backend/migrations/**` diff → 不跑；若 diff 命中则 `test.sh mig` | 不适用/0 failed | 说明 |
| W-D-07 | lineage 不误报 | 构造 1m `(apl8, NULL, legacy)` 与派生 `(ap701, ap701, tq)`；`consistency_report` | numeric=0，lineage>0；gate 不因 lineage FAIL | 单测/report |
| W-D-08 | 交易日窗口 | au 02:30、TS 15:15、AP 15:00 最后桶按 `trading_day_of` 归属日比较 | 夜盘归属下一交易日；15:15 桶不被 15:00 截断 | 单测样本 |
| W-D-09 | dirty 闭环 | tq_stream 注入 late_final/缺根/seed late；Redis `SCAN *md:derived_dirty*` | 每个来源均产生 key/entry | key/entry JSON |
| W-D-10 | 不完整桶 | 构造缺 14:59 的 1m，跑 build；对比修复前后完整历史行数/最后桶 | 不写/不覆盖不完整最后桶；完整历史行数与 sha256 不变 | 前后计数 |
| W-D-11 | 精确 session | AP 21:00 判可修复；au 02:30 前判延后；未知品种/异常判延后；锁/compare-delete 用例 | 与 `is_tradable` 一致，不误修复 | 单测 |
| W-D-12 | 12-07～09 样本 | dry-run 报告读 AP：12-07 `ap701`、12-08/09 `ap705`；apply 后读 1m 行 | contract 覆盖；series/source/OHLCV 不变；dry-run 文件 sha256 不变 | 报告+样本行 |
| W-D-13 | 12-10 末桶 | AP 3m 14:57 桶 close=1m 14:59 close；TS/TF/TL 15m 15:00 桶 close=1m 15:14 close、volume 求和一致 | 全部 26 品种 numeric=0 | 样本行 |
| W-D-14 | dirty/一致性 | `SCAN *md:derived_dirty*` 为空；重跑 `_derived_consistency_gate`/`_integrity_gate`/`_traceability_gate` | dirty=0；numeric=0；lineage 仅报告 | 命令输出 |
| W-D-15 | roll_map | 读 `main_contract_history.json` 最新日期；`roll_map=` 日志 | 最新 ≥ 2026-12-10；`roll_map=OK`，无凭证记 BLOCKED 不判代码失败 | JSON/日志 |
| W-D-16 | 失败路径 | 注入 Redis 不可用、锁占用、无凭证、映射缺失、跨换月、历史 L8 无合约 | 按 §3 行为，无静默降级 | 单测/日志 |

## 6. 非目标

- 不做全库 `--replace`；不覆盖 1m OHLCV；不伪造合约；不删除/回滚历史。
- 不改 `fetch_exhq.merge_save` 的历史重拉标签语义（未来重拉历史需单独设计标签保留）；不新增 DB migration；不改前端。
- 不把 lineage mismatch 当 numeric FAIL；不为过门禁放宽数值容差。
- 不修与本链路无关的 tq_stream/CTP/策略问题。

## 7. 风险与待确认

1. **血缘口径**：严格按 `(contract, series, source)` 分组时，12-07～09 回填 contract 后 series 仍为 `apl8`、source 仍 legacy，与派生 `(ap701, ap701, tq)` 不同 → 仍报 `lineage_mismatch`（不 FAIL）。若要求 12-07～09 consistency 全绿，必须迁移 series/source，违反本次“保持 series/source”约束，需用户裁决。
2. **roll_map 解耦**：刷新仍绑在 `core_ok` 后；当天 traceability 依赖 tq_stream 写具体合约。是否允许手动/独立刷新，需 ops 确认 TQ 凭证可用。
3. **回填范围**：12-07～09 是只覆盖用户已给出证据的 AP，还是 26 品种全量；映射缺失品种只能 BLOCKED，不得猜。
4. **12-10 重建窗口**：`--replace-start 2026-12-10` 会覆盖 12-10 起（含 12-11 当天已聚合）的派生行，必须在休市且持全局锁执行；是否接受覆盖 12-11 当天派生。
5. **02:35 前完成判断**：D0 可以；D1 最小补丁可在 1 小时内编码，但测试/review 不足；D2/D3/D4 不可能。建议 02:35 仅重启 tq_stream（旧代码）恢复行情，代码在 02:35–08:55 与 15:15–20:55 完成；**关键截止 12-11 16:30 前部署 D1/D2**（当天维护才能修 12-10），最迟 20:55 前完成全部。若坚持 02:35 前全部完成：不现实，需用户接受高风险。
6. **reviewer**：D1/D2/D3 必须（门禁/跨模块/数据迁移）；D4 数据 apply 必须独立 reviewer 或 test 复核证据；D0 不需要。

## 8. 每批交付物清单

代码 diff + 受影响测试日志 + 证据 JSON/样本行 + reviewer 结论 + 回滚点；D4 另附前后计数和回滚演练记录。闭环后由 product 沉淀永久规则并删除本文件（git 历史保留）。
