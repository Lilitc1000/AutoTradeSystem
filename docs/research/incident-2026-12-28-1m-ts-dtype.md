# 2026-12-28 1m ts 字符串导致实时落盘失败（Q-15 复盘）

> 结论先说：**是上一轮 11-12 修复引入的副作用，不是新的外部/行情源故障。** 我在 08:30 用临时修复脚本重写 21 个品种的 1m parquet 时，为了按日期筛选把 `ts` 转成了字符串后写回，导致这些文件 `ts` 列变成 `large_string`；`tq_stream` 从 09:01 起每分钟 `append_bars` 都因 `Timestamp` 与 `str` 混排失败，整天未能落盘实时 1m；16:30 维护的补数/末根补拉只在损坏文件上写出 session 末根（3 根或 2 根），17:13 integrity=FAIL。**已修复数据并补上防复发门禁。**

## 1. 现象与时间线

| 时间 | 事件 |
|---|---|
| 08:30 | 上一轮 11-12 缺口修复（`m0/tdx_history/fix_1m_only_1112.py`）把 21 个品种的 1m 历史行 + 11-12 行合并写回；脚本误用 `astype(str)` 处理 `ts`，写出的 parquet `ts` 为字符串（large_string）。同批脚本此前用 `import_tdx` 导入 4,800 根 1m，数量/日期/verify 都通过，但**没有校验 ts dtype**。 |
| 09:01:06 | 开盘后 `tq_stream` 首次尝试写入这 21 品种 1m：`parquet 增量落盘失败 ec 1m: '<' not supported between instances of 'Timestamp' and 'str'`。 |
| 09:01–15:15 | `tq_stream` 累计 **4,832 条**同类失败日志，覆盖 **21 个品种**（AP/CJ/IM/PK/RS/SF/SM/TL/TS/UR/bb/ec/fb/lc/lg/lh/pd/ps/pt/si/wr），最后一条 15:15:01；这 21 品种当日实时 1m 未能正常写入。其余 64 个有源品种正常（1m 225/240/255 根）。 |
| 16:29:58–16:38:32 | maintenance 执行 `backfill.py --with-secondary`；tq_stream pause/resume。repair_worker 于 16:37:47 记录 `parquet 区间读取失败 wr 1m: Function 'greater_equal' has no kernel matching input types (large_string, timestamp[s])`，16:37–16:47 报 21 品种 `NEEDS_REBUILD / 窗口内无 1m 数据`。 |
| 16:38:42 | tq_stream 恢复订阅后报 `data_gap AP 1m 缺 25 分钟`、IM 缺 40、TL/TS 缺 55 等；随后 `TQ final 覆盖 tick 末根` 只补到 14:59/15:14 的末根。 |
| 16:56:54–17:03:36 | maintenance 执行 `finalize_last_bar.py`。对 21 个损坏文件，最终可见的 1m 仅剩 session 末根：商品 3 根（10:14/11:29/14:59）、CFFEX 2 根（11:29/14:59 或 11:29/15:14）。 |
| 17:03:51–17:13:06 | `build_intervals`、contract_labels、series 后，integrity 报 **132 项末根/末桶不完整**，maintenance 失败；skip lifecycle/verify/canonical/roll_detect。 |
| 18:xx | 我在日线 OI 执行后跑 `verify_data --cross`，首次看到 `wr` 今日覆盖 6 条新问题；当时误判为“与日线改动无关的既有问题”，随后排查出根因是上述 ts dtype（与日线改动确实无关，但**是我的另一处改动造成的**）。 |
| 19:31–19:33 | 用 TQ 1m 官方数据修复 21 品种今日 1m + 全部分钟派生周期。 |

## 2. 根因与证据

1. **直接根因**：`fix_1m_only_1112.py` 对 `ts` 执行 `astype(str)` 后写 parquet，21 个 1m 文件 ts 列由 `timestamp[us]` 变成 `large_string`。
2. **放大机制**：`append_bars` 读入 `existing` 后只把局部变量 `existing_ts` 转 datetime，却用原始 `existing`（ts 仍为字符串）与 `fresh`（ts 为 datetime）做 `pd.concat` + `sort_values("ts")`，混排抛 `TypeError`；异常被上层捕获并返回 0，于是**每分钟都失败、只记日志不修复 schema**，整天无实时 1m 落盘。
3. **为什么验证没拦住**：`verify_data._normalize_frame` 会先 `pd.to_datetime(ts)` 再校验，掩盖了字符串 dtype；当时 tests 也只测日期/数值，没有测 ts dtype 或“字符串 ts 的 append”场景。
4. **为什么正好这 21 个**：与 08:30 手工修复的 21 个品种（AP/CJ/IM/PK/RS/SF/SM/TL/TS/UR/bb/ec/fb/lc/lg/lh/pd/ps/pt/si/wr）完全一致；其余 64 个有源品种 1m 完整。tq_stream 日志中的 21 个失败品种与之一一对应。

## 3. 数据修复（已完成）

- 命令：`python3 scripts/data/repair_tq_recent.py --start-day 2026-12-28 --symbols AP,CJ,IM,PK,RS,SF,SM,TL,TS,UR,bb,ec,fb,lc,lg,lh,pd,ps,pt,si,wr`（19:31–19:33）。
- 结果：**21/21 repaired**；写入今日 1m：商品 225 根、IM 240 根、TL/TS 255 根；未丢形成/无效/缺合约；同时重建 3m/5m/15m/30m/60m/4h 派生周期。
- 备份/manifest：`backend/data/backups/tq-repair-20261228-193100/`（21 品种 1m+全部派生周期）；另保留事故态 1m 到 `backend/data/backups/damaged-1m-20261228-pre-repair/1m/`。
- 修复后：
  - 今日 1m：**85 个有源品种全部完整**（225/240/255 根）；仅 LR（NO_SOURCE）无今日 1m；事故前 81 个稀疏/缺根已消失。
  - `verify_data --cross`：850 组合、**新问题 0、已知豁免 4**、全部通过；`--future-only` 0。
  - 全库 `bars`/`bars_l7` 的 ts dtype 均为 timestamp（0 个 large_string）。
  - 历史行保留：如 AP `older_rows=221625`、今日 225 根；未丢 11-12 及更早行。
- 另：`fix_1m_only_1112.py` 已改为保持 datetime（用 `_d` 日期列筛选，不再 `astype(str)`）。

## 4. 防复发修复（代码）

1. `parquet_store.append_bars`：读入 existing 后先 `existing["ts"] = pd.to_datetime(existing["ts"])`，再 concat/sort；即使遇到历史字符串 ts 也能自愈，不再整天落盘失败。
   - 测试：`tests/infrastructure/test_parquet_store.py::test_append_bars_heals_string_timestamp_column`。
2. `verify_data`：新增 `KIND_TS_DTYPE = "ts_dtype"`，在 `_normalize_frame` 之前检查原始 ts dtype，字符串/object 直接报 `ts 列不是时间类型`，不再被 to_datetime 掩盖。
   - 测试：`tests/processes/test_verify_data_script.py::test_verify_symbol_string_ts_dtype_is_reported`。
3. 校验：parquet_store + verify_data + maintenance 测试通过；ruff/format、ratchet backend、docs_check 通过；修复后全量 `verify_data --cross` 通过。

## 5. 剩余影响/后续

- **已恢复**：今日 1m/派生数据、历史 1m 完整性、verify 通过。
- **今日 16:30 maintenance 已在失败状态**：它在 17:13 abort，`canonical` 重建与 `roll_detect` 未执行；但 `refresh_roll_data` 已把映射更新到 2026-12-28，抽查 AP/CF/ec/rb/IF/a/b/bz/eb/j/l/pp/sn 等 12-28 主力合约与 12-25 相同，**无新增换月事件**，不存在因此漏掉的今日换月。下一次 23:00 maintenance 会自动重做 canonical/roll；不需用旧失败日志判断数据仍坏。
- 今日 1m 修复落在 2026-12-28（OOS 窗口止于 2026-12-25），**不影响/不重跑 2026 OOS**；日线 OI/合约改动独立。
- `bars_l7` 今日 1m 仍无行（verify 按约定跳过 L7）；不是本次主层故障；如需要 L7 当日补齐另开事项（当前不作研究主层）。
- 记录：Q-15 已关闭（数据修复+防复发+验证完成）；本复盘 `docs/research/incident-2026-12-28-1m-ts-dtype.md`；提交见 `fix(backend)` 1m ts 防复发提交。
