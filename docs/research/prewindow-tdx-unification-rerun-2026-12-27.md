# 窗口前 TDX 日线统一与非 default40 TDX 换月切换后的重跑（2026-12-27）

## 结论

1. **窗口前日线统一为 TDX L8/L9，保留策略所需的 120 根日线预热。** 用户确认“策略需要靠前面日线判断信号时保留比较好，但口径要统一”。原窗口前日线混有 TDX L8（2021-08-02 起）和 TQ `kq.m@`（更早，及 bb/RS 等个别品种部分区间），本次删除全部预窗口 `kq.m` 与超过 120 根的更早日线；每个有历史的品种保留**最近 120 根 TDX L8/L9 日线**（大多数品种起点 2022-06-10；IM 仅 90 根自 2022-07-22，bb 仅 15 根自 2021-09-09 全留；新上市品种无预窗口日线）。
2. **窗口前换月事件一并统一为 TDX 日线指纹（daily-only，无 1m 可验证）。** 原窗口前 775 条 `tq_daily` 全部移除；保留的预热区间用 TDX L8 日线 + TQ 具体合约日线指纹重建 **164 条** `tdx_l8_inferred`（`validation=ok_tdx_daily_only`），61 个品种；预热区间外旧事件 595 条随日线一起删除。
3. **active canonical 切为 `canonical-tdx-history-20261227b`（2021 条 / 86 品种，2022-06-10～2026-12-28）。** 2022-12-05 起：窗口内 TDX 推断 1259 条（default40 674 + 非 default40 接受 585）＋legacy `tq_daily` 106 条；2026 前段 TDX 439 条；2026-12-10 起 `main_contract_schedule` 53 条；另有窗口前预热 TDX 164 条。`roll_events_meta.json` 与 rebuild 版本/rule 已同步；未解决的 106 条 legacy 保留在历史原位，不猜不删不冒充 TDX。
4. **重跑结果：受影响主窗（PIT40/42/45、CUR50、auto 四臂）普遍改善且通过/保持结论；全窗 PIT40/42/45/CUR50 全部走弱，仍仅探索性、无 OOS。** 具体见下表。全窗同时受（a）非 default40 TDX 替换与（b）窗口前 120 根预热/换月口径统一影响；主窗只受（a）影响（预热都在 2022-12-05 之后）。**全窗旧结果不可作为当前结论。**
5. **维护审计：** `verify_data --future-only` 0 问题；`verify_data --cross` 850 组合 4 条已知豁免、0 新问题；`rebuild_roll_events_canonical.py --apply --preserve-before 2026-12-10` 成功且幂等；维护/重建/roll-preopen 定向测试 **128 passed**；`refresh_roll_data.py --dry-run` 完整跑通：`roll_map=OK roll_events=OK validate=SKIP roll_events_skipped=73 mapping_latest=2026-12-25`，事件 2668 条“新增0/更新0/不变2668”。窗口前数据不会在 `--preserve-before 2026-12-10` 的每日重建中回流，也不会触发新的 verify 审计问题。全量 dry-run 耗时约 22 分钟（主要在 `build_roll_events` 全历史取数，约 4GB RSS；非本次改动新增步骤，建议在维护窗口留意耗时）。

## 数据口径与变更明细

### 窗口前日线（bars/day）

| 项 | 变更前 | 变更后 |
|---|---:|---:|
| bars/day 总行数 | 181,032 | 85,291 |
| 2022-12-05 前日线 | 103,286 | 7,545 |
| 其中 TDX L8/L9 预热 | — | 7,545 |
| 其中 TQ kq.m / 超龄 L8 | 95,741 | 0 |
| 每个品种预热 | 混合（最多约 1600 行） | 最近 120 根 TDX L8/L9（2022-06-10 起） |
| 默认40 中窗口前无 TDX L8 的品种 | — | PL/SH/ao/br/bz/ps/si（未上市或上市晚，天然无预热） |
| 非默认中不足 120 根 / 无 L8 的品种 | — | IM 90 根；bb 15 根；RS 部分；PM/RI/WH/JR/LR 等保留 0 根 |

- 统一规则：`ts < 2022-12-05` 仅保留 `series` 含 `l8|l9|l7` 且落在该品种最近 120 根 L8 的行；所有预窗口 `kq.m@` 和更早 L8 行删除；`ts >= 2022-12-05` 不动。
- 备份：`backend/data/backups/day/pre-window-20261227-2015/day/`；canonical/meta 旧版备份：`backend/data/backups/roll/canonical-pre-nondefault-20261227-2015/`；rebuild 自动备份：`backend/data/backups/roll/canonical-tdx-history-20261227-201246/`。
- 未改动 `bars_l7/day`（辅助层）与 `bars/1m`、`3m/5m/…` 等分钟级数据；1m 首日仍为 2022-12-05 交易日起点（含 12-02 夜盘）。

### 窗口前换月事件（预热）

- 旧窗口前 775 条 `tq_daily` 全部删除：其中 180 条在保留的预热区间、595 条早于预热起点。
- 预热重建：读取各品种保留的 TDX L8 日线与 TQ 具体合约日线，指纹匹配 **63 品种 / 175 个原始 switch**；剔除振荡/缺口/不匹配后接受 **164 条 / 61 品种**（`source=tdx_l8_inferred`，`validation=ok_tdx_daily_only`，`warmup=true`，无 1m 可验证）；匹配旧事件 163 条、extra 1 条。
- 残余：预热段旧事件中 17 条无对应 TDX daily 确认（主要是 RS 3、y 1、bb 及部分晚于 bb 最后保留日的旧事件等），按统一口径不保留 TQ 事件；RS/day 的 2 个交易日始终 unmatched、SF 1 天 unmatched。预热段的事件覆盖不完整会轻微影响 2022-12 起始的日线指标预热，是全窗早期结果走弱的原因之一。
- default40 预热事件对比旧 `tq_daily`：75→75 条，71 条 pair+日期一致，4 条 TDX 指纹日期相对旧事件移动（SM 08-24→08-25、au 07-06→07-11、bu 11-04→11-02、lh 08-05→08-08）。因此 **default40 全窗**也会受预热换月微调影响；本次只对 default40 主窗做精确校验（见下），default40 全窗旧结果标记为不可直接对比、未重跑。

### 窗口内 canonical（2022-12-05 起）

| 区间/来源 | 条数 |
|---|---:|
| 2022-12-05～2025-12-31 `tdx_l8_inferred` | 1,259（default40 674 + 非 default40 接受 585） |
| 2022-12-05～2025-12-31 legacy `tq_daily`（未解决保留） | 106 |
| 2022-06-10～2022-12-02 预热 `tdx_l8_inferred` daily-only | 164 |
| 2026-01-01～2026-12-09 `tdx_l8_inferred` | 439 |
| 2026-12-10 起 `main_contract_schedule` | 53 |
| **合计** | **2,021**（86 品种） |

- 未解决 106 条（IC 32、bb 15、RS 11、rr 35、wr 10、PM/RI/WH 各 1）仍保留 legacy，未用 TDX 猜测覆盖；按报告披露：PIT45 主窗仍有 25 条 `roll_tq_daily`、PIT40 全窗 45、PIT45 全窗 60，其余本次重跑臂为 0。
- `roll_events_meta.json`：version=`canonical-tdx-history-20261227b`；coverage events=2021、first=2022-12-05、last=2026-12-28；history_sources=`tdx_l8_inferred:1862, tq_daily:106`（1862 含预热 164 与 2026 前段 439）；recent_sources=`main_contract_schedule:53`；`history_events_preserved=1968`（=1529 历史+439 2026 前段）、`recent_events_mainmap=53`、`symbols_missing_1m=[]`、`events_ts_not_first_1m_bar=0`。

## 重新测试（维护）

| 检查 | 结果 |
|---|---|
| `verify_data.py --future-only` | 850 品种/周期组合，0 问题 |
| `verify_data.py --cross` | 850 组合，4 条已知豁免（RS/bb/ec/jd），**0 新问题**；全部通过 |
| `rebuild_roll_events_canonical.py --preserve-before 2026-12-10`（dry-run + apply） | 成功；version=b、2,021 条、86 品种、first=2022-12-05、last=2026-12-28；预热/历史事件原样保留、近期 53 条正常重建 |
| 定向 pytest：`test_rebuild_roll_events_canonical`、`test_maintenance`、`test_maintenance_roll_map`、`test_maintenance_consistency`、`test_roll_preopen` | **128 passed** |
| `refresh_roll_data.py --dry-run` | **完成**：`roll_map=OK roll_events=OK validate=SKIP`；映射 86/86 成功（latest=2026-12-25）；事件 2668 条、新增/更新 0/不变 2668、缺失 73；约 22 分钟（`build_roll_events` 全历史取数约 4GB RSS；重跑期间曾中止一次，结束后完整复测通过） |
| 审计口径 | 删除的窗口前旧事件/日线不被 rebuild 恢复（`--preserve-before` 仅保留现有历史 + 现有近期重建）；day gap 检查不适用于 day 层，删除预窗口 day 不产生 verify gap；1m 数据未动，1m 审计结果不变 |

## 重跑范围与结果

所有重跑均使用新 active canonical（`canonical-tdx-history-20261227b`）与新日线数据；主窗 2024-11-11～2025-12-31，全窗 2022-12-05～2025-12-31；**全部 in-sample，没有 OOS/random 新证据**。净收益为 1 tick/边扣成本后的 `net1`；PASS=10/10 门槛（仅主窗适用）。

### 1. 静态研究臂：主窗（旧→新）

| 臂 | 轮数 | net1 | PF1 | MaxDD | Sharpe | 门槛 |
|---|---:|---:|---:|---:|---:|---|
| PIT40 | 221→218 | +92.64万→**+96.05万** | 1.366→**1.389** | 18.09%→**17.77%** | 2.18→**2.26** | 10/10→**10/10 PASS** |
| PIT42 | 222→213 | +95.37万→**+110.99万** | 1.381→**1.473** | 20.19%→**19.41%** | 2.25→**2.51** | 10/10→**10/10 PASS** |
| PIT45 | 219→209 | +75.26万→**+94.54万** | 1.296→**1.399** | 21.63%→**20.33%** | 2.02→**2.35** | 10/10→**10/10 PASS** |
| CUR50 | 238→226 | +81.90万→**+102.66万** | 1.303→**1.410** | 22.25%→**21.44%** | 2.00→**2.33** | 10/10→**10/10 PASS** |

- 旧 → 新均为同一策略/参数/公式；变化只来自 canonical 换月事件（及预热选择，但主窗预热在 2022-12-05 后，不涉及窗口前口径）与随机种子不变。
- 主窗四臂均改善；PIT45 主窗仍含 25 条 legacy `tq_daily`，其余三臂为纯 TDX。均为 in-sample，不应把改善当样本外结论。

### 2. 静态研究臂：全窗（旧→新，仅探索性，无 PASS 门槛）

| 臂 | 轮数 | net1 | PF1 | MaxDD | Sharpe |
|---|---:|---:|---:|---:|---:|
| PIT40 | 506→498 | +49.36万→**+22.25万** | 1.084→**1.038** | 30.53%→**33.13%** | 0.88→**0.65** |
| PIT42 | 526→516 | +178.92万→**+153.65万** | 1.315→**1.271** | 30.53%→**30.25%** | 1.54→**1.36** |
| PIT45 | 535→532 | +132.84万→**+82.29万** | 1.222→**1.134** | 30.53%→**34.76%** | 1.30→**0.95** |
| CUR50 | 542→529 | +165.45万→**+145.32万** | 1.281→**1.249** | 30.53%→**30.25%** | 1.48→**1.33** |

- 四个全窗均走弱：PIT40 的 2 tick 净收益转负（−20.77 万），PIT45 2 tick 仅 +34.16 万，PIT40/PIT45 的 DD 上升至 33–35%；CUR50/PIT42 仍为正但低于旧结果。
- 全窗从 2022-12-05 起始，受（a）窗口内非 default40 事件替换和（b）窗口前 120 根预热日线/换月 TDX 化双重影响；**不可将全窗变化单独归因于换月，也不能与旧全窗结果直接比较**。不构成“策略变差需要回滚”的证据，但说明旧全窗“正收益”依赖窗口前混合口径，当前探索性结果更弱。
- 全窗本身存在事后固定品种池/PIT42/PIT45/CUR50 选择等既有问题；旧文档的限制继续有效。

### 3. Auto 四臂（主窗，in-sample）

**cap40（quota=40，成员上限生效；旧→新）**

| 臂 | 轮数 | net1 | PF1 | MaxDD | Sharpe | 门槛 |
|---|---:|---:|---:|---:|---:|---|
| Box | 228→225 | +116.33万→**+119.72万** | 1.455→**1.480** | 17.20%→**16.91%** | 2.44→**2.51** | 10/10→**10/10 PASS** |
| WM | 248→248 | +65.04万→**+64.11万** | 1.216→**1.214** | 20.24%→**20.34%** | 1.75→**1.73** | 9/10→**9/10 FAIL（LONG −2.26 万）** |
| S02c | 278→279 | +125.15万→**+123.00万** | 1.405→**1.399** | 16.23%→**19.56%** | 2.47→**2.43** | 10/10→**10/10 PASS** |
| S02ref | 279→280 | +126.81万→**+119.99万** | 1.414→**1.389** | 17.81%→**20.48%** | 2.39→**2.26** | 10/10→**11/11 PASS** |

- cap40 主窗：Box 略改善；WM 几乎持平但 long 腿仍为负（−2.26 万，FAIL）；S02c/S02ref 净收益下降、DD 上升但仍 PASS。四臂报告均为纯 TDX（`roll_tq_daily=0`）。

**uncapped（quota=200，无成员上限；旧→新）**

| 臂 | 轮数 | net1 | PF1 | MaxDD | Sharpe | 门槛 |
|---|---:|---:|---:|---:|---:|---|
| Box | 229→226 | +99.93万→**+103.31万** | 1.381→**1.403** | 19.29%→**18.96%** | 2.22→**2.29** | 10/10→**10/10 PASS** |
| WM | 250→250 | +69.15万→**+68.22万** | 1.225→**1.223** | 18.80%→**18.89%** | 1.79→**1.78** | 9/10→**9/10 FAIL（LONG −4.67 万）** |
| S02c | 279→280 | +101.69万→**+99.55万** | 1.317→**1.310** | 16.23%→**19.56%** | 2.22→**2.18** | 10/10→**10/10 PASS** |
| S02ref | 280→281 | +103.35万→**+96.53万** | 1.324→**1.301** | 17.81%→**20.48%** | 2.15→**2.02** | 10/10→**11/11 PASS** |

- uncapped 主窗：Box 改善；WM 基本持平且 long 腿仍为负（−4.67 万，FAIL）；S02c/S02ref 净收益下降、DD 上升但仍 PASS。四臂报告均为纯 TDX（`roll_tq_daily=0`）。
- 汇总：auto 两档共 8 次重跑中，Box 两档均改善，WM 两档均维持 9/10（long 腿为负 FAIL），S02c/S02ref 两档均为净收益略降、DD 上升但 PASS；无新增/消除 FAIL（WM 仍为唯一 FAIL）。

- auto 主窗预热均在 2022-12-05 之后，不涉及窗口前口径；所有 auto 结果仍为 in-sample，仅主窗，未做 auto 全窗/随机/OOS。

### 4. default40 主窗抽查（精确一致性）

- 用新 canonical/新日线重跑静态 default40 Box 主窗（`v2_box_main_spot`）：**435 笔交易、216 轮、net1=+120.80 万、PF1=1.5152、MaxDD=22.19%、Sharpe=2.58、10/10 PASS**，与旧 `tdx_box_main` **交易明细逐条完全相同**（`trades equal = True`）。
- 说明：默认40 主窗不受本次 nondefault 事件替换/预窗口径影响；default40 全窗因预热换月 4 条日期微调，旧结果不应继续当作当前结果使用（本次未重跑）。

## 限制与后续

- 未解决 106 条 legacy 仍然存在，报告按 `roll_tq_daily` 披露；PIT45/PIT40 全窗包含 legacy，不应宣称全 TDX。
- 预热段无 1m 验证，仅有 TDX L8 日线指纹（daily-only）；RS/y/bb 等无/少预热事件，IM/bb 不足 120 根；预热指标连续性弱于窗口内。
- 全窗旧结果已被新口径取代；新全窗仍为探索性，无随机对照/OOS。
- 未重跑：default40 全窗（见上）、auto 全窗（历史未做）、random 种子；本次选择范围为“受影响臂全部重跑 + default40 抽查”。
- 每日维护：窗口前删数不会回流；`refresh_roll_data --dry-run` 全量耗时需在维护窗口继续观察；建议保持当前 10GiB worker 配置直到交付后按运维安排恢复。

## 产物

- 代码提交：`29ff6ea fix(trading): 统一窗口前TDX日线并切换canonical-20261227b`
- active：`backend/data/roll_events_validated.json`、`backend/data/roll_events_meta.json`
- 备份：`backend/data/backups/roll/canonical-pre-nondefault-20261227-2015/`、`.../canonical-tdx-history-20261227-201246/`、`backend/data/backups/day/pre-window-20261227-2015/`
- 机器产物：`m0/runs/v2_*`（payload/submit/run/report/equity/trades/universe）、`m0/v2_res_*`（canon_analyze JSON）、`m0/runs/v2_suite_runids.json`
- 数据审计脚本/日志：`m0/tdx_history/`（plan_warmup / fetch_tq_warmup / infer_tdx_warmup / build_warmup_events / apply_final_canonical_day / compare_warmup_old）；容器 `/tmp/*warmup*`、`/tmp/final_canonical`
