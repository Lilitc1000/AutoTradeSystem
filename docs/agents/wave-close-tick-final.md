# Wave T · 收盘末根 tick final 持久化与定稿覆盖（设计页）

> 状态：待主 agent/用户确认 ｜ 角色：architect ｜ 日期：2026-12-11
> 目标一句话：session 结束即让前端/Parquet 看到末根，后到 TQ/CTP final 能覆盖并重建派生，策略仍只消费定稿。

## 1. 方案结论（A/B/C 对比）

**选 A：session-end tick final 持久化为 `source=tick`（1m + 派生），定稿来源覆盖 tick 行并重建派生；读端 `source=tick ⇔ provisional`；dirty 兜底。**

| 方案 | 满足收盘即见 | 重启可见 | TQ 后到可修正 | 策略不误驱动 | 结论 |
|---|---|---|---|---|---|
| **A：tick 行落 Parquet** | 是（session 末根同步写） | 是（磁盘） | 是（定稿覆盖 tick + dirty 重建） | 是（读端映射 provisional，load_bars 默认过滤） | **推荐** |
| B：Redis 保留 + REST fallback | 是 | 否（pub/sub 不持久；用户明确拒绝“只在 Redis 内存”） | 需另建覆盖链 | 可 | 否 |
| C：定时 backfill 补齐 | 否（延迟到下一时段/定时器） | 是（事后） | 是 | 可 | 仅作 A 的 TQ 永不达兜底，非主方案 |

A 的核心语义：`source=tick` 是**唯一允许落盘的 provisional 终态**；tick 只允许出现在 session 末根 1m 及其所属派生桶；TQ/CTP final 同 ts 到达时必须覆盖 tick 行（即使数值相同），并写 dirty 触发派生重建。Parquet 仍不写其他 provisional/partial/forming。

## 2. 不变量（逐条可检验）

| 编号 | 不变量 |
|---|---|
| INV-T-01 | tick final 仅在精确 session 段末、`coverage>=MIN_TICK_COVERAGE`、该分钟有真实成交/有效价、`contract` 非空时产生；否则不写、不发伪 final，发 `md.data_gap`。 |
| INV-T-02 | Parquet 唯一允许的 provisional 行是 `source=tick`；只允许 session 末根 1m 及其所属派生桶；不得写成 `tq/ctp/tdx` 冒充定稿。 |
| INV-T-03 | 读端 `source=tick ⇒ provisional=true, final=true`；`load_bars` 默认剔除 provisional（策略/回测历史入口）；REST 保留并显式返回 `source/provisional`。 |
| INV-T-04 | 定稿来源（tq/ctp）同 ts 必须覆盖 `source=tick` 行（即使 OHLCV 相同，用于清 provisional 与改 source）；除 tick 外保持 `skip_existing` 不覆盖。 |
| INV-T-05 | 覆盖 tick 行必须写该 interval 的 dirty entry（1m 触发全派生重建）；进程内即时重算派生，repair_worker/maintenance 用 `--replace-start` 兜底；numeric 未一致前不得清 dirty。 |
| INV-T-06 | tick 不进入 TQ 源频道、不推进策略 `final_watermarks`、不写策略历史、不驱动决策；TQ final 同 ts 到达时必须可正常决策一次。 |
| INV-T-07 | 派生桶含任一 tick 1m 即 `source=tick/provisional=true`；TQ 覆盖 1m 后重建为定稿来源；桶内 ctp/tq 混合仍按现有规则剔除留 gap。 |
| INV-T-08 | 落盘/覆盖失败不得静默：发事件 + ERROR；dirty 保留（可写时）；tick 展示可降级但必须可观测。 |
| INV-T-09 | 回滚安全：回滚旧代码前必须确认无未覆盖的 `source=tick` 行，或先由 TQ/CTP 覆盖/删除；旧版本会把 tick 读成 legacy/final。 |
| INV-T-10 | 不伪造无成交末根；不覆盖已有 tq/ctp/tdx 行；`overwrite_sources` 默认空，旧行为不变。 |

## 3. 影响面与改动顺序

| 顺序 | 位置 | 改动 | 批次 |
|---|---|---|---|
| 1 | `market_data/parquet_store.py` | `BAR_SOURCES` 加 `tick`；`append_bars` 新增 `overwrite_sources`（只覆盖列出的既有来源）+ `on_overwrote` 回调；`df_to_bars` 读 source→provisional；`load_bars` 默认过滤 provisional（可显式保留） | T1 |
| 2 | `processes/tq_stream.py` | `_emit_tick_final` 将 1m+派生 tick final 入 pending（source=tick，**先落盘后发布**）；`_queue_persist_bars`/`_publish_aggregated` 允许 tick 持久化；`_flush_pending_bars` 定稿来源传 `overwrite_sources={'tick'}` 并在覆盖时写 dirty；`_seed_symbol` 拒绝 tick seed（沿用 `aggregator.seed`） | T1 |
| 3 | `scripts/data/build_intervals.py` | source 传播加入 tick：桶内含 tick → 派生 `source=tick`；mixed ctp/tq 规则不变 | T1 |
| 4 | `trading/router/market.py` | `_rows` 输出 `source` 与 `provisional`（tick 行 `final=true`）；1m/派生 REST 直接可见 | T1 |
| 5 | `processes/derived_repair.py` / `derived_consistency.py` / `maintenance.py` | 覆盖 tick 的 dirty reason；血缘接受 tick；TQ 覆盖后、派生修复前 numeric FAIL 为预期中间态，dirty 不清；repair 后归零 | T1/T2 |
| 6 | `strategy/live` / `backtest` / `scan` / `processes/strategy_core.py` | 统一经 `load_bars` 默认剔除 provisional；provisional 不决策/不入历史/不推进水位；补单测 | T1/T2 |
| 7 | `frontend/src/api/market.ts`、`lib/bar_source.ts`、`lib/realtime_bar.ts` | REST 已有 `source/provisional` 类型；确认 tick 徽标、TQ 同 ts final 覆盖；`finalizedAfterRest` 不把 provisional 登记为“已定稿”（建议） | T1/T2 |

改动顺序：T1 先落 parquet 原语与写盘/覆盖/REST（**T1 必须同时含 `df_to_bars`+`load_bars` 过滤，否则重启后策略历史会把 tick 当 final，不得上线**）；T2 补一致性门禁/前端/回归；T3 真实数据验收与回滚演练。

## 4. 失败路径（fail-closed 优先）

| 场景 | 行为 | 证据 |
|---|---|---|
| tick 覆盖不足 / 无成交 / contract 空 | 不写 Parquet、不发伪 final；保持 forming，发 `md.data_gap` | gap key + 日志 |
| tick 落盘失败 | 事件 `md.bar.persist_failed` + ERROR；Redis provisional 仍可显示；重启可见性不保证（显式告警，不静默） | 事件 + Parquet 缺失 |
| TQ/CTP 覆盖写盘失败 | 发事件；dirty 保留；REST 暂时 tick；repair 下轮重试 | dirty key + 事件 |
| dirty 写入失败（Redis 不可用） | 告警 + 事件；行情继续；maintenance numeric FAIL 阻断清 dirty | warning + gate FAIL |
| TQ final 永不达 | tick 行长期 provisional；策略不消费；回测/历史过滤；巡检报告 | 巡检 JSON |
| 交易日历异常 | 不 flush tick final（不猜 session 结束） | 日志 |
| 进程在发布与落盘之间崩溃 | 设计规定先落盘成功再发布；失败即事件，重启后以 Parquet 为准 | 顺序单测 |
| 并发 repair/build 与实时写 | 沿用全局构建锁/单写者；repair 仅休市；append 原子替换 | 锁日志 |
| 旧版本回滚 | 回滚前必须无未覆盖 tick 行，或先覆盖/删除；否则禁止回滚 | 回滚检查清单 |

## 5. 数据 / 兼容 / 回滚

- **source 枚举**：新增 `tick`（前端类型已支持）。`tq/ctp/tdx/legacy` 不变；旧文件缺列仍按 `legacy`。无历史数据迁移，仅新行。
- **skip_existing 兼容**：`overwrite_sources` 默认空，所有旧调用行为不变；只有定稿来源路径显式覆盖 tick。tick 自身写入仍 `skip_existing`，不得覆盖任何已有行。
- **旧行/巡检**：上线后扫描 `source=tick`：必须只出现在 session 末根 1m 及含该分钟的派生桶；若同 ts 已有定稿行仍为 tick → 视为未覆盖缺陷，写 dirty/告警。
- **一致性中间态**：TQ 覆盖 1m 后、派生 repair 前，1m=tq、派生=tick，numeric 会 FAIL；这是预期，dirty 必须保留，repair `--replace-start` 后必须归零。不得为过门禁放宽容差或直接改 source。
- **回滚**：写前备份受影响品种 1m+派生文件；回滚代码前先跑覆盖/删除 tick 行演练；旧版本读 tick 会归一为 legacy（数值仍在但会被当 final），必须文档化。

## 6. 批次矩阵（每批可独立验收/独立会话）

统一硬约束：实现前 1 页设计 → 只改本批 → 受影响 T0/T1 + 批次门禁 `r0f` 一次 → reviewer 只审本批 diff → 最多 2 轮修复。

| Wave | 范围 | 依赖 | 必须守住 | 交付物 | 独立验收 |
|---|---|---|---|---|---|
| **T1**（当日收盘后 15:15–20:55 或 23:00 后，约 2h） | parquet 原语 + tq_stream tick 1m/派生落盘 + 定稿覆盖 + dirty + build_intervals 传播 + `_rows` + `df_to_bars/load_bars` 过滤 + 单测 | 无 | INV-T-01～08/10 | diff、T0/T1 日志、样本行 | W-T-01/02/03/05/07/08/09 |
| **T2**（次日休市/盘前 08:45 前） | derived_consistency/maintenance 门禁、前端 finalized/徽标、回测/scan/live history 回归、R0f | T1 | INV-T-03/05/06/07 | diff、回归日志、前端截图 | W-T-04/06/10/11/12 |
| **T3**（次日盘前/盘后） | 真实 22:59/00:59/02:29 验收、重启、TQ 后到、repair、巡检、回滚演练 | T1/T2 | 全部 | 证据 JSON/日志/回滚记录 | W-T-13/14 |

**当日可行性结论**：可以当日收盘后实施，但只上线 T1 最小闭环（含 TQ 覆盖与读端过滤）；T2 必须在次日 08:45 前完成。若 T2 无法保证，T1 不上线，整体顺延到次日休市一次完成（避免“tick 已落盘但策略历史按 final 读”的 P0 窗口）。

## 7. 验收标准（命令在 app 容器 `/workspace`；凭据只引用 `.env`）

| 编号 | 检查 | 命令/操作 | 判定 | 证据 |
|---|---|---|---|---|
| W-T-01 | append 覆盖语义 | `bash scripts/agent/test.sh pytest tests/infrastructure/test_parquet_store.py -q` | tick 可被 tq/ctp 覆盖；tq/ctp/tdx 之间仍 skip；tick→tick 幂等 | 日志 |
| W-T-02 | tick 写盘与覆盖不足 | `bash scripts/agent/test.sh pytest tests/processes/test_tq_stream.py -q` | 覆盖足才写；不足/无成交/contract 空不写且发 gap | 单测 |
| W-T-03 | 收盘后 API 1m | 登录后 `GET /api/market/bars?symbol=<s>&interval=1m&limit=5` | 最后 ts=22:59/00:59/02:29，`source=tick, provisional=true, final=true` | JSON |
| W-T-04 | 派生同样可见 | 同上 `interval=3m/15m` | 含末根的桶 `source=tick, provisional=true` | JSON |
| W-T-05 | 重启后仍存在 | 重启 tq_stream/api 后重复 W-T-03/04 | 末根仍在（来自 Parquet） | JSON + 时间戳 |
| W-T-06 | TQ 后到覆盖 | 等待/注入 TQ final 后查 1m 与派生 | 1m `source=tq, provisional=false`；数值=TQ；审计事件 | JSON + 事件 |
| W-T-07 | 派生重建 | 覆盖后触发 repair/maintenance，再查派生 | 派生 `source=tq`，numeric=0，dirty 清 | 日志/报告 |
| W-T-08 | 策略不误驱动 | 单测 runtime 收 `final=true,provisional=true`；日志 | 不决策、不写历史、不推进水位；TQ final 后决策一次 | 单测 + 日志 |
| W-T-09 | 回测/历史安全 | `load_bars` 读取含 tick 行文件；回测/scan 单测 | 默认剔除 provisional；回测结果不含 tick 值 | 单测 |
| W-T-10 | 写盘失败可观测 | 注入只读/写失败 | 事件+ERROR；dirty 保留；不静默 | 日志/事件 |
| W-T-11 | 一致性中间态 | TQ 覆盖后、repair 前跑 consistency/maintenance | numeric FAIL、dirty 不清；repair 后 numeric=0 | 报告 |
| W-T-12 | 前端徽标/覆盖 | 页面收盘后看末根；TQ 到后刷新 | 显示 tick 暂定徽标；同 ts 变 TQ，不出现两根 | 截图 |
| W-T-13 | source 巡检 | pandas 扫描各品种 1m/派生 `source=tick` | 只 session 末根；无同 ts 定稿共存；contract 非空 | 巡检 JSON |
| W-T-14 | 回滚演练 | 备份→恢复→旧代码读取（隔离环境） | 回滚前无未覆盖 tick 或已清理；数值/行数可恢复 | 回滚记录 |

## 8. 非目标

- 不改 CTP 选源/仲裁、不改变 TQ 与 CTP 的现有优先级；不做全库 `--replace`。
- 不把 tick 行当策略历史/回测输入；不因 TQ 永不达而伪造定稿。
- 不新增 DB migration/表；不改 backfill 定时；不覆盖已有 tq/ctp/tdx 行（tick 除外）。
- 不修复 TQ 自身“预 final”与最终值不一致的 skip_existing 问题（本设计只覆盖 tick 行）。

## 9. 待确认（需用户/主 agent 裁决）

1. **契约变更**：允许 Parquet 持久化 `source=tick` provisional 行，替换旧“provisional 永不落盘”口径；确认后由 product 沉淀新永久规则。
2. **回滚窗口**：是否接受旧版本回滚前必须先覆盖/删除 tick 行的强约束。
3. **派生修复延迟**：TQ final 后到若进程已重启，派生最坏到下一休市 repair 才转定稿（期间前端 tick、策略忽略）；是否接受，或要求 TQ final 到达即触发 repair。
4. **当日实施**：T1 最小闭环约 2h，T2 次日盘前；是否按此窗口执行。
5. **前端语义**：`finalizedAfterRest` 是否把 tick provisional 排除出“已定稿”集合（建议排除，避免前端误显示已定稿）。
