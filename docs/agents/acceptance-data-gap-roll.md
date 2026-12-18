# 数据补缺/日线来源/换月检测修复 · 设计页

**目标**：修 ExHq 丢 `source`；day 缺口做有界 TQ 回退；换月检测按交易日归属、与 verify 解耦、幂等补判。

**状态**：A/B/C 已实现、测试通过并经独立评审通过，按设计记录归档；永久契约已同步 `docs/agents/backend.md` 与 `docs/features/system-data-strategy.md`。D1–D4 已决；历史 source 大修、H/L 阈值分级、1m→day 派生诊断另立后续批次。

## 不变量
I1 只写可证 `source`，无证据保持 legacy，不伪造历史。I2 不覆 1m；future/roll_map/build/series/contract/integrity 失败仍 fail-closed；verify 失败不假绿。I3 roll 不因 verify/单品种 day 缺口跳过，roll_map 失败仍阻断。I4 事件归属用 `trading_day_of(event_ts)`，不用 `.date()`。I5 检测/补判幂等，同（交易日,事件/缺口）副作用至多一次。I6 TQ 补拉有超时/熔断/预算，不拖垮实时。I7 day 是锚点，默认不由 1m 派生。

## 决策（已确认）
- **D1**：ExHq/TDX 补缺行 `source` 用现有合法值 `"tdx"`，不新增 source 枚举/不改读取口径；`fetch_exhq.fetch_one` 显式写入，`fetch_tq.fetch_one` 显式 `source="tq"`。
- **D2**：12-16~18 最近换月不补造任何历史计划/订单（当前 `roll_plans` 仅 2026-11-24 两条已完成 ag，`strategy_instances=0/ownership=0/positions=0`）；提供 `run_detection(day, mode="replay")` 入口，只写观察/审计、不建计划；本批**未自动执行**历史 replay、未写生产 DB；最近 N 交易日缺水位自动扫描后续另立。
- **D3**：2026-12-18 18:49 人工/其他 AI 写入的 `wr` day 行（`series=wrl8 contract=wrl8 source=NaN`）保留；无 TQ/ExHq 重拉 OHLCV 比对证据不覆盖、不伪造 source；后续修复脚本需 dry-run/manifest/回滚与重拉证据。
- **D4**：不做 day 缺失 H/L 分级（H/L 阈值后续另立）；day 缺失仍由 `verify_data` 报告非零（不假绿），但 `verify` 失败不阻断 `roll_detect`；TQ 定向补拉有界（单品种 45s、连续 2 次超时熔断、整批 300s，参数可注入），其余仍 fail-closed。

## 方案（当前实现）
1) **source**：`fetch_exhq.fetch_one` 新行 `source="tdx"`；`fetch_tq.fetch_one` 新行 `source="tq"`；合并保留既有行来源（含 legacy 空值）。历史大面积为空属 legacy，只读统计，不批量改。
2) **补缺**：`backfill.py` 仍先 ExHq 批量；完成后 `find_day_gaps` 只查目标交易日 day，残留交 `scripts/data/tq_day_backfill.py`：
   - `KQ.m@EX.symbol` 只取数（`get_kline_serial` 后 `wait_update(deadline=now+10s)` 等首帧，受 45s 超时保护），`contract/series` 必须来自 `MainContractMap.has_mapping(symbol, target_day)` 的目标日显式具体月份合约（缺失/非具体合约不写）；
   - 只写缺失目标日 day：本地已有任意行直接跳过，落盘 `append_bars([bar], ..., skip_existing=True, source="tq")`；不碰 1m/派生；
   - TQ 日线 datetime 是 UTC 16:00（下一 CST 交易日 00:00），统一转 CST 后按目标交易日筛选，不写错日期/占位日；
   - 单品种 45s 超时、连续 2 次超时熔断、整批 300s 预算（可注入时钟）；超限/失败/映射缺失/异常（含 OI/日期解析与未列异常边界）只记 deferred 日志，不抛给 backfill/maintenance；
   - `maintenance` 在 `_refresh_roll_map` 成功后、finalize/build 前调用 `backfill.py --tq-day-fallback-only --target-day <day>` 复查残留 day 缺口（使用刷新后的严格目标日映射；失败只日志不阻断）；
   - 1m 主路径仍由 ExHq/实时负责，本批不改；1m→day 派生诊断另立。
3) **verify/roll 解耦**：`maintenance.daily_maintenance` 仍把 `verify_data.py --cross` 失败报告为维护 FAIL（不假绿），但 `roll_map` 刷新成功时继续调用 `roll_detect`；`roll_map` 刷新失败/`roll_validate=FAIL` 仍提前返回不判定；`roll_detect` 异常仍不影响核心维护返回；resume finally 不变。
4) **roll**：
   - `detector.event_trading_day` 复用 `trading_day_cst`（naive 按本地时间不 +8、aware 转 CST；21:00 归下一交易日；日历不可用抛 `TradingCalendarError` fail-closed 不判定）；`_latest_events`/`_conflicted_symbols` 按交易日归属；
   - `service.run_detection(day, refresh_ok=True, event_path=None, mode="normal"|"replay")`：`audit_log(action="roll.checked")` 水位幂等；normal 用 `roll:checked:{day}`，replay 用 `roll:checked:{day}:replay`（互不抑制）；观察/风险/计划保留既有 dedup；文件级 `validated_missing:`/`validated_invalid:`、可恢复前置观察（accounts/snapshot/main-contract/candidate-failed）或候选创建失败不写完成水位，允许同日修复后重判；单行/单 symbol 脏事件不阻断水位；
   - replay 候选转 `RollObservation(reason="REPLAY_ONLY")`（仅 `roll.observed` 审计，无风险/无计划，`record_observation(emit_risk=False)`）。

## 失败路径
ExHq/TQ 失败→保留旧行、缺口入 `verify_data` 报告，backfill resume 由 maintenance finally 保证；映射缺失不写；DB 不可用→日志 + P1（maintenance 捕获 roll 异常）；replay 异常不写计划不破坏已有审计；历史 source 不盲改。

## 批次与证据口径
A roll：detector/service/maintenance + 单测（21:00/09:00 归属、verify 失败仍执行 roll_detect、roll_map 失败不判定、replay 不建计划、重复调用幂等/不重复观察）；只读 SQL 核 roll_plans。
B source：单测 df.source/merge 保留既有 source；只读统计存量 legacy 与近期缺失。
C 补缺：单测 TQ 回退成功补行/映射缺失不写/不覆旧行/超时熔断/预算/错误日期过滤/source；`verify_data.py --cross` 缺口仍非零；真实 12-18 TQ 重跑不可得记 BLOCKED（本批用 mock/单测，不写生产数据）。
D 后续（另立）：day 缺失 H/L 阈值、历史 source 大修（重拉比对 + dry-run/manifest/回滚）、1m→day 派生诊断、最近 N 交易日缺水位自动补判。
每批跑受影响 pytest、`PYTHONPATH=src lint-imports`、`bash scripts/quality/ratchet.sh backend`。
