# TDX canonical 全窗口补跑与 PIT40 内存测试（2026-12-27）

> **2026-12-27 后续（最新）**：本文全窗数字基于旧 `canonical-tdx-history-20261227` 与窗口前混合口径；新 canonical b/统一 TDX 预热后的 PIT40/42/45/CUR50 全窗结果见 `prewindow-tdx-unification-rerun-2026-12-27.md`，旧全窗数字仅历史、不可直接对比。

> 性质：**in-sample、非 OOS、2026 封存**；全窗（2022-12-05～2025-12-31）为探索性，**不设预注册 10 项门槛、不设 25% 回撤门槛**，仅风险披露；预注册主窗（2024-11-11～2025-12-31）结果见 `canonical-tdx-history-revalidation-2026-12-27.md`，未被本轮覆盖。
>
> 本轮补齐上一轮未运行的 **7 个全窗臂**：PIT40 full（旧 OOM 臂）、WM、S02c、S02ref、PIT42 broad、PIT45 broad、CUR50 broad。
> **PIT40 full 内存测试**：8GiB 容器仍 MemoryError 的根因是沙箱 `RLIMIT_AS`（`ATS_BACKTEST_SANDBOX_MEMORY_MB` 默认 6144MiB），不是容器 cgroup OOM；临时设置 `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216` + worker 10GiB + 停 8 个非必要容器后重试成功（峰值 4.82GiB）。测试期间临时停用的 8 个服务已重启；**随后为后续测试，已把该 dev 环境 worker 持久配置为容器 10GiB + `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`（本地 gitignored `.devcontainer/.env`，见 `docs/agents/ops.md`）**。要重现大回测必须同时设置沙箱 env 与容器内存（仅调容器无效）；日常主窗/小回测可改回 4GiB + 默认 6144。
>
> 随机对照：本轮未新增；PIT40 随机未预注册且无对应 random 入口；其它非 Box 随机仍未运行。主窗随机仍只有 Box seeds1-3 PASS。
>
> 产物：`m0/runs/tdx_remaining_summary.{json,md}`、`m0/runs/tdx_full_memory_monitor.csv`、`m0/runs/tdx_full_worker_config.txt`、`m0/tdx_res_*_full.json`、各臂 `m0/runs/tdx_*_full_{payload,submit,run,report,equity,trades}.json`。

---

- 生成时间: 2026-12-27T06:49:24
- 事实源: `backend/data/roll_events_validated.json` / `roll_events_meta.json`，version `canonical-tdx-history-20261227`（未改动；2026 事件未读取、不影响 2022-2025 回测）。
- 范围: 补齐上一轮 `tdx_rerun_summary.md` 中未运行的全窗臂（**2022-12-05..2025-12-31**）；全部 in-sample、非 OOS。主窗（2024-11-11..2025-12-31）结果不变，见 `tdx_rerun_summary.*`。
- 口径: 0 跳 = 扣引擎手续费后、加滑点前；1 跳/边 = 每边 1 tick；2 跳/边 = 每边 2 tick 压力；净收益单位万元（人民币）。同板块/并发用 `canon_analyze.py` 完整 54 品种映射。
- 全窗判读: **不设预注册 10 项门槛、不设 25% 回撤门槛**，仅做风险披露（净收益/回撤/集中度）。
- 与上一轮关系: 本文件只汇总本轮新增的 full 窗臂；**未覆盖** `runs/tdx_rerun_summary.json` / `.md`。上一份 `unrun_arms` 中的 `tdx_*_full` 项以本文件为准。

## 0. 关键结论

- **PIT40 全窗在 8GiB 下仍 MemoryError，定位为沙箱 RLIMIT_AS=6GiB；worker 重建为 10GiB + `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`（RLIMIT_AS=9GiB）后重试 SUCCEEDED**: run `bt-c932d2b51fd2`，耗时 502.5s；回合/成交 506/1015，1 跳 PF/净 1.084 / +49.36万，2 跳净 +5.34万，最大回撤 30.53%，Sharpe 0.88；重试运行峰值 memory.current = 4.82 GiB（2026-12-26T22:01:48Z），cgroup peak 0.27→4.82 GiB，oom_kill 增量 0。
- PIT40 全窗 8GiB 尝试（`tdx_pit40_full`, `bt-e7d3f217c3c4`）FAILED：MemoryError，耗时 360.5s；memory.current 峰值 4.84 GiB（平台期），cgroup peak 4.84→4.84 GiB 未刷新、oom_kill 增量 0 → 非容器 cgroup OOM，而是沙箱 RLIMIT_AS（默认 6144MiB）触顶（详见第 4 节）。
- 本轮全窗成功 7 个臂: PIT40、WM、S02c、S02ref、PIT42 broad、PIT45 broad、CUR50 broad。
- 未完成/未运行: PIT40 (8GiB attempt) full = FAILED（原因见第 6 节）。
- 全窗全部不设门槛：下表“判读”仅提示回撤是否高于主窗 25% 线等风险事实，不构成 PASS/FAIL，也不能替代独立 OOS。
- **全窗风险披露要点**（仅事实罗列，不是门槛）: PIT40: DD 30.53%>25%、去最大月+品种后1跳 -18.18万≤0、最集中品种 ag 88.1%、最集中月 2025-04 48.8%；WM: DD 36.84%>25%、最集中品种 ag 48.2%；S02c: DD 43.69%>25%、去最大月+品种后1跳 -29.06万≤0、保证金拒单 61≥50、最集中品种 SA 81.5%、最集中月 2025-07 58.7%；S02ref: DD 54.94%>25%、去最大月+品种后1跳 -82.89万≤0、保证金拒单 191≥50、2跳净 -49.81万≤0、最集中品种 SA 531.1%、最集中月 2025-07 565.6%；PIT42 broad: DD 30.53%>25%；PIT45 broad: DD 30.53%>25%；CUR50 broad: DD 30.53%>25%。
- 未改仓库代码 / canonical 数据；未 commit；单 worker 顺序提交，无并发 run。docker 资源调整由 lead 执行：第一次 8GiB→10GiB，第二次重建 worker 注入 `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`（memory=10GiB、memory+swap=20GiB）。

## 1. 全窗指标表（2022-12-05..2025-12-31）

| 臂 | 回合/成交 | 0跳 PF/净 | 1跳 PF/净 | 2跳 PF/净 | 最大回撤 | Sharpe | 保证金拒单 | 最大并发/同板块最大/重叠 | 最集中月(1跳占比) | 最集中品种(1跳占比) | 去最大月+品种后1跳净 | 多/空 1跳净 | 旧段/真实段 1跳净 | 日历H1/H2 1跳净 | 全窗判读 |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---:|---|---|---|---|
| PIT40 | 506/1015 | 1.168 / +93.38 | 1.084 / +49.36 | 1.009 / +5.34 | 30.53% | 0.88 | 17 | 7/1/否 | 2025-04 48.8% | ag 88.1% | -18.18 | +51.17 / -1.81 | +50.82 / -1.46 | +29.87 / +19.49 | 仅风险披露（DD>25%） |
| WM | 602/1207 | 1.224 / +145.09 | 1.135 / +92.80 | 1.056 / +40.52 | 36.84% | 0.99 | 7 | 7/1/否 | 2025-03 22.1% | ag 48.2% | +25.32 | +0.57 / +92.23 | +28.02 / +64.79 | +2.25 / +90.55 | 仅风险披露（DD>25%） |
| S02c | 735/1473 | 1.172 / +135.45 | 1.087 / +72.36 | 1.010 / +9.26 | 43.69% | 0.84 | 61 | 7/1/否 | 2025-07 58.7% | SA 81.5% | -29.06 | -7.89 / +80.25 | -43.91 / +116.27 | -48.29 / +120.65 | 仅风险披露（DD>25%） |
| S02ref | 686/1375 | 1.090 / +66.45 | 1.011 / +8.32 | 0.940 / -49.81 | 54.94% | 0.59 | 191 | 7/1/否 | 2025-07 565.6% | SA 531.1% | -82.89 | -8.17 / +16.48 | -72.32 / +80.64 | -54.57 / +62.88 | 仅风险披露（DD>25%） |
| PIT42 broad | 526/1055 | 1.420 / +225.28 | 1.315 / +178.92 | 1.220 / +132.56 | 30.53% | 1.54 | 17 | 7/1/否 | 2025-04 17.5% | ag 24.3% | +104.12 | +71.91 / +107.01 | +94.67 / +84.25 | +66.28 / +112.64 | 仅风险披露（DD>25%） |
| PIT45 broad | 535/1073 | 1.320 / +180.25 | 1.222 / +132.84 | 1.135 / +85.43 | 30.53% | 1.30 | 17 | 7/1/否 | 2025-04 23.0% | ag 32.7% | +58.86 | +70.24 / +62.61 | +70.43 / +62.41 | +51.86 / +80.98 | 仅风险披露（DD>25%） |
| CUR50 broad | 542/1088 | 1.383 / +212.73 | 1.281 / +165.45 | 1.190 / +118.17 | 30.53% | 1.48 | 17 | 7/1/否 | 2025-04 18.3% | ag 26.3% | +91.66 | +62.68 / +102.77 | +94.67 / +70.78 | +66.28 / +99.16 | 仅风险披露（DD>25%） |

- 全窗旧段/真实段: 旧段 2022-12-05..2024-10-24，真实段 2024-10-25..2025-12-31（预注册全窗口径）；日历 H1 = 2022-12-05..2024-06-30，H2 = 2024-07-01..2025-12-31。
- 最大并发/同板块最大/重叠由完整 54 品种映射计算（旧 CAT40 对 PIT42/PIT45/CUR50 会误报同板块重叠；以本表为准）。
- 去最大月+品种后1跳净 = 剔除 1 跳净最大月份与最大品种后的 1 跳净（全窗不设门槛，仅披露集中度）。
- PIT40 全窗行 = 10GiB + RLIMIT_AS=9GiB 重试 `tdx_pit40_full_10g`（口径与旧 `canonical_pit40_full` 相同：`stg-94988f1d3b7c` + PIT_FULL as-of 2022-12-02 40 品种）；8GiB 失败记录见第 4 节。

- 最大回撤时段（权益曲线峰→谷、0 跳基准）: PIT40 2023-01-03→2023-03-06（报告 DD 30.53% / 权益重算 29.62%）；WM 2022-12-20→2023-03-02（报告 DD 36.84% / 权益重算 36.38%）；S02c 2022-12-20→2023-03-06（报告 DD 43.69% / 权益重算 43.06%）；S02ref 2023-12-07→2024-11-06（报告 DD 54.94% / 权益重算 54.08%）；PIT42 broad 2023-01-03→2023-03-06（报告 DD 30.53% / 权益重算 29.62%）；PIT45 broad 2023-01-03→2023-03-06（报告 DD 30.53% / 权益重算 29.62%）；CUR50 broad 2023-01-03→2023-03-06（报告 DD 30.53% / 权益重算 29.62%）。
- **相同 DD 的说明**: PIT40 / PIT42 / PIT45 / CUR50 全窗的权益曲线在 2023-04-03T10:45 之前完全一致（共同最大回撤 2023-01-03→2023-03-06 发生在分岔之前），故四者报告 DD 同为 30.5264%、权益重算同为 29.62%；之后才因品种集差异分岔（PIT45 是 PIT_FULL 超集，多 SH/ao/bb/br/si；PIT42/CUR50 与 PIT_FULL 的差异包含去掉 rr/wr 等），并非复制/分析错误。
- 全窗高回撤主要来自早段（PIT/WM/S02c 的 2022-12~2023-03，或 S02ref 的 2023-12~2024-11）；全窗收益则主要来自 2024–2025 段（见第 3 节），整体呈“前段深回撤、后段修复/走强”的形态；仅作探索性风险披露。

### 1.1 滚动事件校验（全窗）

| 臂 | roll_count | roll_unverified | mapping_exceptions | sources | validations |
|---|---:|---:|---:|---|---|
| PIT40 | 741 | 3 | 0 | {"tdx_l8_inferred": 587, "tq_daily": 154} | {"ok_tdx_l8_1m_first_bar": 351, "ok_tdx_contract_1m_first_bar": 177, "ok_tdx_daily_only": 59, "ok": 48, "ok_tq_daily": 103, "price_mismatch": 2, "missing_contract_3m": 1} |
| WM | 674 | 0 | 0 | {"tdx_l8_inferred": 674} | {"ok_tdx_daily_only": 59, "ok_tdx_l8_1m_first_bar": 407, "ok_tdx_contract_1m_first_bar": 208} |
| S02c | 674 | 0 | 0 | {"tdx_l8_inferred": 674} | {"ok_tdx_daily_only": 59, "ok_tdx_l8_1m_first_bar": 407, "ok_tdx_contract_1m_first_bar": 208} |
| S02ref | 674 | 0 | 0 | {"tdx_l8_inferred": 674} | {"ok_tdx_daily_only": 59, "ok_tdx_l8_1m_first_bar": 407, "ok_tdx_contract_1m_first_bar": 208} |
| PIT42 broad | 776 | 3 | 0 | {"tdx_l8_inferred": 667, "tq_daily": 109} | {"ok_tdx_daily_only": 59, "ok_tdx_l8_1m_first_bar": 406, "ok_tdx_contract_1m_first_bar": 202, "ok": 37, "ok_tq_daily": 69, "price_mismatch": 2, "missing_contract_3m": 1} |
| PIT45 broad | 836 | 3 | 0 | {"tdx_l8_inferred": 667, "tq_daily": 169} | {"ok_tdx_daily_only": 59, "ok_tdx_l8_1m_first_bar": 406, "ok_tdx_contract_1m_first_bar": 202, "ok": 59, "ok_tq_daily": 107, "price_mismatch": 2, "missing_contract_3m": 1} |
| CUR50 broad | 792 | 3 | 0 | {"tdx_l8_inferred": 674, "tq_daily": 118} | {"ok_tdx_daily_only": 59, "ok_tdx_l8_1m_first_bar": 407, "ok_tdx_contract_1m_first_bar": 208, "ok": 42, "ok_tq_daily": 73, "missing_contract_3m": 1, "price_mismatch": 2} |

- 说明: 汇总 json 的 `metrics.roll` 给出每臂的 canonical 换月事件校验计数；`roll_unverified` 是引擎标记的未完全验证事件（仍按 roll 执行），所有臂 `mapping_exceptions=0`。本轮成功臂的 roll_unverified: PIT40 3、WM 0、S02c 0、S02ref 0、PIT42 broad 3、PIT45 broad 3、CUR50 broad 3。PIT40 全窗（PIT_FULL 含 fb/CY/rr/wr）的明细见第 4.5 节。

## 2. 全窗 vs 主窗参照（同一臂；主窗结果来自 `tdx_rerun_summary.*`，未改动）

| 臂 | 主窗 回合/成交 | 主窗 1跳 PF/净 | 主窗 2跳净 | 全窗 回合/成交 | 全窗 1跳 PF/净 | 全窗 2跳净 | 主窗 DD | 全窗 DD | 主窗 Sharpe | 全窗 Sharpe | 主窗10项门槛 | 备注 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| PIT40 | 221/445 | 1.366 / +92.64 | +71.71 | 506/1015 | 1.084 / +49.36 | +5.34 | 18.09% | 30.53% | 2.18 | 0.88 | PASS (10/10) | PIT 品种口径不同: 主窗=PIT_MAIN(as-of 2024-11-08, stg-094718504d1f)，全窗=PIT_FULL(as-of 2022-12-02, stg-94988f1d3b7c) |
| WM | 244/491 | 1.292 / +83.75 | +61.56 | 602/1207 | 1.135 / +92.80 | +40.52 | 21.65% | 36.84% | 2.02 | 0.99 | PASS (10/10) | 同策略同品种 |
| S02c | 276/555 | 1.369 / +113.12 | +89.38 | 735/1473 | 1.087 / +72.36 | +9.26 | 16.66% | 43.69% | 2.42 | 0.84 | PASS (10/10) | 同策略同品种 |
| S02ref | 274/551 | 1.381 / +114.83 | +91.77 | 686/1375 | 1.011 / +8.32 | -49.81 | 17.82% | 54.94% | 2.30 | 0.59 | PASS (10/10) | 同策略同品种 |
| PIT42 broad | 222/447 | 1.381 / +95.37 | +74.44 | 526/1055 | 1.315 / +178.92 | +132.56 | 20.19% | 30.53% | 2.25 | 1.54 | PASS (10/10) | 同策略同品种 |
| PIT45 broad | 219/441 | 1.296 / +75.26 | +54.91 | 535/1073 | 1.222 / +132.84 | +85.43 | 21.63% | 30.53% | 2.02 | 1.30 | PASS (10/10) | 同策略同品种 |
| CUR50 broad | 238/480 | 1.303 / +81.90 | +60.05 | 542/1088 | 1.281 / +165.45 | +118.17 | 22.25% | 30.53% | 2.00 | 1.48 | PASS (10/10) | 同策略同品种 |

- 主窗 10 项门槛是预注册主窗判据，**不适用于全窗**；全窗仅观察方向/回撤/集中度变化。PIT40 的主窗与全窗品种集不同（as-of 日不同），不是严格的同臂延长对照；其余臂同策略、同品种集。
- **品种集时点口径差异（重要）**: PIT40 全窗用 PIT_FULL（as-of 2022-12-02，与旧 OOM 臂一致，品种选择时点在回测起点前，较严格）；PIT42/PIT45 broad 用 as-of 2024-11-08 的固定 42/45 品种集、CUR50 用 as-of 2026-12-24 的固定 50 品种集，覆盖 2022-2024 段时存在 universe look-ahead（品种集是事后选出的）。因此 PIT42/PIT45/CUR50 全窗的强/弱结果与 PIT40 full 不是同一 universe 口径，不能直接并列推断；全窗结果整体仅作探索性风险披露。

## 3. 全窗分段细节（1 跳，净万元 / PF / n）

| 臂 | 旧段 2022-12-05..2024-10-24 | 真实段 2024-10-25..2025-12-31 | 日历H1 ..2024-06-30 | 日历H2 2024-07-01.. | 2024Q4 | 2025 | 2023 | 2024 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| PIT40 | +50.82 / 1.16 (n=296) | -1.46 / 0.99 (n=210) | +29.87 / 1.12 (n=232) | +19.49 / 1.06 (n=274) | +9.13 / 1.52 (n=20) | -0.46 / 1.00 (n=184) | +14.43 / 1.09 (n=140) | +35.96 / 1.19 (n=180) |
| WM | +28.02 / 1.07 (n=348) | +64.79 / 1.21 (n=254) | +2.25 / 1.01 (n=264) | +90.55 / 1.24 (n=338) | +0.05 / 1.00 (n=25) | +70.16 / 1.26 (n=223) | -4.24 / 0.98 (n=156) | +22.90 / 1.11 (n=217) |
| S02c | -43.91 / 0.91 (n=446) | +116.27 / 1.36 (n=289) | -48.29 / 0.89 (n=356) | +120.65 / 1.29 (n=379) | +12.68 / 1.53 (n=26) | +106.53 / 1.38 (n=252) | -2.15 / 0.99 (n=218) | -29.33 / 0.90 (n=254) |
| S02ref | -72.32 / 0.86 (n=424) | +80.64 / 1.29 (n=262) | -54.57 / 0.87 (n=348) | +62.88 / 1.17 (n=338) | +8.99 / 1.32 (n=27) | +72.28 / 1.30 (n=225) | -12.04 / 0.95 (n=214) | -49.23 / 0.82 (n=236) |
| PIT42 broad | +94.67 / 1.31 (n=299) | +84.25 / 1.32 (n=227) | +66.28 / 1.27 (n=233) | +112.64 / 1.35 (n=293) | +4.86 / 1.22 (n=22) | +84.75 / 1.37 (n=200) | +29.68 / 1.19 (n=136) | +65.06 / 1.36 (n=188) |
| PIT45 broad | +70.43 / 1.21 (n=310) | +62.41 / 1.23 (n=225) | +51.86 / 1.20 (n=240) | +80.98 / 1.24 (n=295) | +4.86 / 1.22 (n=22) | +61.84 / 1.27 (n=196) | +13.48 / 1.08 (n=144) | +58.09 / 1.30 (n=193) |
| CUR50 broad | +94.67 / 1.31 (n=299) | +70.78 / 1.25 (n=243) | +66.28 / 1.27 (n=233) | +99.16 / 1.29 (n=309) | +4.86 / 1.22 (n=22) | +71.28 / 1.29 (n=216) | +29.68 / 1.19 (n=136) | +65.06 / 1.36 (n=188) |

- 2022 年 12 月仅有 2022-12-05..12-30 少量样本（含在旧段/H1 中），单列年度未展示。

## 4. PIT40 全窗内存测试（重点）

- **口径核对**: 上一轮 OOM 的 `canonical_pit40_full` = strategy `stg-94988f1d3b7c`（`M0_S05R3_Q06fix_PIT40_20221202`）+ PIT_FULL（as-of 2022-12-02 选出的 40 品种，含 fb/CY/rr/wr），2022-12-05..2025-12-31。脚本 `--kind pit_main` 实际是 `stg-094718504d1f` + PIT_MAIN（as-of 2024-11-08 的 40 品种），**与旧 PIT40 full 不符**；`--kind pit_full` 的 strategy/symbols/params/dates 与旧 `canonical_pit40_full_payload.json` 完全一致（本轮 `tdx_pit40_full` 与 `tdx_pit40_full_10g` 的 payload 均与旧 payload 逐字段相等）。因此本轮 PIT40 全窗用 `--kind pit_full`，与旧 OOM 臂同口径；主窗 `tdx_pit40_main` 保持 PIT_MAIN 口径不变。

### 4.1 失败尝试记录（旧 4GiB / 6GiB / 本轮 8GiB）

| label | run_id | 容器内存设置 / 沙箱 RLIMIT_AS | 状态 | 失败类型 | 开始(UTC) | 结束(UTC) | 耗时(s) |
|---|---|---|---|---|---|---|---:|
| canonical_pit40_full | bt-b15b6878588f | 4GiB container (RLIMIT_AS 6GiB default) | FAILED | exit137 | 2026-12-26T15:49:57.666718+00:00 | 2026-12-26T15:53:40.161987+00:00 | 222.5 |
| canonical_pit40_full_retry | bt-955efcf1f22d | 6GiB container (RLIMIT_AS 6GiB default) | FAILED | MemoryError | 2026-12-26T16:35:24.443405+00:00 | 2026-12-26T16:42:20.477458+00:00 | 416.0 |
| tdx_pit40_full | bt-e7d3f217c3c4 | 8GiB container (RLIMIT_AS 6GiB default; ATS_BACKTEST_SANDBOX_MEMORY_MB unset) | FAILED | MemoryError | 2026-12-26T21:37:28.076770+00:00 | 2026-12-26T21:43:28.540837+00:00 | 360.5 |

- 旧 4GiB（`bt-b15b6878588f`）: “回测沙箱未返回报告（exit=137）”；旧 6GiB（`bt-955efcf1f22d`）与本轮 8GiB（`bt-e7d3f217c3c4`）: `StrategyRuntimeError: on_bar 异常：MemoryError`。三次均无完整全窗报告。

### 4.2 8GiB 失败根因：沙箱 RLIMIT_AS=6GiB（不是容器 cgroup OOM）

- 8GiB 尝试（`tdx_pit40_full`，`bt-e7d3f217c3c4`，05:37:28–05:43:28，360.5s）的 10s 采样: memory.current 在 05:41:09 起稳定在 **4.83–4.84 GiB** 平台期，直到 05:43:28 报 MemoryError（当时进度约 52%）；cgroup `memory.peak` 全程 4.84GiB（基线 4.84GiB，未刷新）、`oom_kill` 仍=2（无增量）、`memory.events max` 仍=7309（无新增）→ **没有触到 8GiB 容器上限**。
- 代码证据（worker 容器内只读查看）: `backend/src/futures_trading/trading/application/strategy/backtest/backtest_service.py:1290` 读取 `os.environ.get("ATS_BACKTEST_SANDBOX_MEMORY_MB", "6144")` 构造 `SandboxLimits(memory_mb=...)`；`platform/sandbox.py:128` 在 `sandbox_preexec` 中执行 `resource.setrlimit(resource.RLIMIT_AS, memory_mb * 1024 * 1024)`。8GiB 时 worker 环境变量里**没有** `ATS_BACKTEST_SANDBOX_MEMORY_MB`（`docker exec env` 只有 ATS_ADMIN_*）→ RLIMIT_AS 固定 6144MiB；RSS 4.84GiB + Python/映射虚拟地址开销≈6GiB 触顶 → Python `MemoryError`。这也解释了为什么 6GiB/8GiB 容器都报同样的 MemoryError（不是容器内存不够，而是沙箱地址空间上限）。
- 因此 **仅把容器从 8GiB 提到 10GiB 不会改变该上限**；lead 按此发现重建 worker 并注入 `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`（RLIMIT_AS=9GiB），容器 memory=10GiB、memory+swap=20GiB（swap.max=10GiB）。
- 8GiB 尝试的 worker 日志（旧容器重建前的现场摘录；重建后旧容器日志不可再取，存 `runs/tdx_full_worker_log_8gib_excerpt.txt`）:
  - `2026-12-27T05:37:28+0800 INFO     [backtest_worker] 开始回测 bt-e7d3f217c3c4`
  - `2026-12-27T05:43:28+0800 ERROR    [backtest_worker] 回测 bt-e7d3f217c3c4 失败: 回测沙箱失败：StrategyRuntimeError: on_bar 异常：MemoryError: `
  - `2026-12-27T05:43:29+0800 INFO     [backtest_worker] 开始回测 bt-2c6a7f906f2b`

### 4.3 重试配置（worker 重建后）

- worker 容器: Memory=10737418240 B（10.0 GiB），MemSwap=21474836480 B（memory+swap=20GiB，swap.max=10GiB）；`ATS_BACKTEST_SANDBOX_MEMORY_MB=9216` → RLIMIT_AS=9.0 GiB。
- 配置捕获时间(UTC): 2026-12-26T21:53:31Z；原始记录 `runs/tdx_full_worker_config.txt`（含 cgroup memory.max/swap.max、env、limits）。
- 重建时 cgroup 计数归零（memory.events max/oom/oom_kill 全新=0，memory.peak 基线 0.27GiB）；旧 8GiB 容器的 cgroup 峰值 4.84GiB 不再计入。重建过程被 10s 监控采样到（`runs/tdx_full_memory_monitor.csv` 05:52:20 附近 worker 短暂 removing，05:52:30 起新容器运行）。
- 重建前 worker 配置（8GiB 尝试时）: memory=8GiB、MemorySwap=8GiB；10s 采样峰值 4.84 GiB。

### 4.4 10GiB + RLIMIT_AS=9GiB 重试结果

- label: `tdx_pit40_full_10g`；run_id: `bt-c932d2b51fd2`；status: **SUCCEEDED**；耗时: 502.5s；起止(UTC): 2026-12-26T21:53:32.560679+00:00 .. 2026-12-26T22:01:55.048452+00:00
- payload 与旧 `canonical_pit40_full_payload.json` 逐字段相同（label 除外）: strategy `stg-94988f1d3b7c`、40 品种 PIT_FULL、2022-12-05..2025-12-31。
- 内存监测（10s）: 最大 memory.current = **4.82 GiB**（5173145600 B，2026-12-26T22:01:48Z）；窗口样本 50 个；最大 swap.current = 0.0 GiB；host MemAvailable 最低 6708 MB。
- cgroup memory.peak: 重试前 0.27 GiB → 重试后 4.82 GiB；oom_kill: 0 → 0（增量 0）。
- worker 日志相关行（全文见 `runs/tdx_full_worker.log`）:
  - `2026-12-27T05:53:32+0800 INFO     [backtest_worker] 开始回测 bt-c932d2b51fd2`
  - `2026-12-27T06:01:55+0800 INFO     [backtest_worker] 回测 bt-c932d2b51fd2 完成，状态 SUCCEEDED`

**结论**: 8GiB（RLIMIT_AS 6GiB）下 MemoryError；给 worker 注入 `ATS_BACKTEST_SANDBOX_MEMORY_MB=9216`（RLIMIT_AS 9GiB）+ 10GiB 容器后，**PIT40 全窗成功完成**，峰值 memory.current 4.82 GiB、无 oom_kill 增量、无 exit137。此前 4GiB exit137 / 6GiB MemoryError / 8GiB MemoryError 的根因是容器内存与沙箱 RLIMIT_AS 两层限制叠加；8GiB 阶段把容器提到 8GiB 只能消除 exit137，不能解除 RLIMIT_AS=6GiB。

### 4.5 PIT40 全窗滚动事件校验（风险附注）

- roll_count=741; roll_status=APPLIED; roll_unverified=3; mapping_exceptions=0; roll_executed_count=42; roll_close_only_count=0。
- sources={"tdx_l8_inferred": 587, "tq_daily": 154}; validations={"ok_tdx_l8_1m_first_bar": 351, "ok_tdx_contract_1m_first_bar": 177, "ok_tdx_daily_only": 59, "ok": 48, "ok_tq_daily": 103, "price_mismatch": 2, "missing_contract_3m": 1}。
- 即 741 个换月事件中 587 来自 `tdx_l8_inferred`、154 来自 `tq_daily`（canonical 全窗历史回退源）；3 个 unverified = `price_mismatch` 2 + `missing_contract_3m` 1，`mapping_exceptions=0`。主窗 `tdx_pit40_main` 的 roll_unverified=0。PIT40 全窗的 3 个未验证事件来自 PIT_FULL 额外品种/更长历史，属需要披露的局限：不影响“RLIMIT_AS 提升后 PIT40 全窗跑通”的主结论，但提示全窗 PIT40 的换月校验强度略低于主窗。

## 5. 随机对照

### 5.1 已有 Box 主窗随机对照（来自 `tdx_rerun_summary.*`，非本轮新增）

| seed | label | run_id | 回合 | 1跳净 | 1跳PF | 2跳净 | DD | Sharpe | 拒单 |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|
| 1 | tdx_box_random_seed1 | bt-28f34aa76200 | 53 | -22.38 | 0.660 | -27.28 | 24.66% | -0.78 | 0 |
| 2 | tdx_box_random_seed2 | bt-49cbe4ef42d4 | 52 | -1.99 | 0.966 | -6.61 | 13.59% | 0.15 | 0 |
| 3 | tdx_box_random_seed3 | bt-d60083ae94c7 | 52 | +26.71 | 1.514 | +22.66 | 16.42% | 1.42 | 0 |

- 判定（预注册，仅 Box 主窗）: 候选 Box 主窗 1 跳净 +120.80万；随机中位数 -1.99万、最大值 +26.71万；`candidate > median`=True，`>= max`=True → **PASS: candidate > median and >= max**；主窗门槛通过=True；是否晋级=True。

### 5.2 本轮新增随机对照

- **PIT40 主窗随机 seeds 1-3: NOT_RUN（跳过）**。原因: ① PIT40 随机对照未预注册；② 现有 `s05rand` 策略 `stg-03c2a88a3774` 只覆盖 DEFAULT40 的 Box 随机入口（`--kind s05rand` 的 symbols 固定为 DEFAULT40），而 PIT40 的 `pit_main`/`pit_full` 策略 `entry_mode` 仅支持 wm/box，不支持 random；新建 PIT40-random 策略属于新增预注册外口径，且本轮时间盒优先用于 OOM 后首次跑通全窗臂。故跳过并如实列明。
- **其它非 Box 臂（WM/PIT42/PIT45/CUR50/S02c/S02ref）主窗随机对照: NOT_RUN**；上一轮仅 Box 跑了 seeds 1-3。这些臂的判定维持“主窗 10 项门槛通过、随机对照待补”，不能按完整预注册规则宣称晋级。
- **任何全窗随机 / Box random 全窗: NOT_RUN**（未要求）。
- 因此本轮**没有新的随机判定**；主窗随机只保留已有 Box 的 PASS 结论（见 5.1）。

## 6. 失败 / 未运行清单

### 6.1 本轮全窗臂/尝试状态

| 臂 | label | 状态 | run_id | 说明 |
|---|---|---|---|---|
| PIT40 (8GiB attempt) | tdx_pit40_full | FAILED | bt-e7d3f217c3c4 | FAILED: MemoryError（沙箱 RLIMIT_AS=6GiB 默认上限；详见 4.1–4.2）；耗时 360.5s；错误原文见 runs/tdx_pit40_full_run.json |
| PIT40 | tdx_pit40_full_10g | SUCCEEDED | bt-c932d2b51fd2 | 完成；耗时 502.5s；峰值 memory.current 4.82 GiB |
| WM | tdx_wm_full | SUCCEEDED | bt-2c6a7f906f2b | 完成；耗时 499.5s；峰值 memory.current 4.64 GiB |
| S02c | tdx_s02c_full | SUCCEEDED | bt-adf97eaa42c6 | 完成；耗时 523.9s；峰值 memory.current 4.61 GiB |
| S02ref | tdx_s02ref_full | SUCCEEDED | bt-4b5b67825c53 | 完成；耗时 499.0s；峰值 memory.current 4.64 GiB |
| PIT42 broad | tdx_pit42_full | SUCCEEDED | bt-f4ab9015ba71 | 完成；耗时 509.5s；峰值 memory.current 5.12 GiB |
| PIT45 broad | tdx_pit45_full | SUCCEEDED | bt-0de76ed7416b | 完成；耗时 537.2s；峰值 memory.current 5.32 GiB |
| CUR50 broad | tdx_cur50_full | SUCCEEDED | bt-274d0dafa8d3 | 完成；耗时 531.7s；峰值 memory.current 5.28 GiB |

### 6.2 其它未运行项

- PIT40 (PIT_MAIN as-of 2024-11-08 universe, pit_main) / full / `tdx_pit40_main_universe_full`: **NOT_RUN** — 非上一轮 OOM 的 canonical_pit40_full 口径（该臂 full 用 PIT_FULL as-of 2022-12-02）; 时间盒内未运行，未改变 PIT40 定义
- PIT40 / main-random / `tdx_pit40_random_seed1..3`: **NOT_RUN** — 未预注册且无 PIT40-random 策略入口；跳过（详见 random_control）
- WM/PIT42/PIT45/CUR50/S02c/S02ref / main-random / `non_box_random_controls`: **NOT_RUN** — 未预注册/未运行；时间盒优先全窗
- Box etc. / full-random / `full_window_random`: **NOT_RUN** — 未要求；未运行

- 失败/OOM 逐项原因: 见 6.1 与 4.1–4.4；没有任何“把失败当成功”或静默跳过的项。

## 7. 运行产物与 run id

| 臂 | label | status | run_id | 开始(UTC) | 结束(UTC) | 耗时(s) | 峰值 memory.current(GiB) |
|---|---|---|---|---|---|---:|---:|
| PIT40 (8GiB attempt) | tdx_pit40_full | FAILED | bt-e7d3f217c3c4 | 2026-12-26T21:37:28.076770+00:00 | 2026-12-26T21:43:28.540837+00:00 | 360.5 | 4.84 |
| PIT40 | tdx_pit40_full_10g | SUCCEEDED | bt-c932d2b51fd2 | 2026-12-26T21:53:32.560679+00:00 | 2026-12-26T22:01:55.048452+00:00 | 502.5 | 4.82 |
| WM | tdx_wm_full | SUCCEEDED | bt-2c6a7f906f2b | 2026-12-26T21:43:29.754149+00:00 | 2026-12-26T21:51:49.296359+00:00 | 499.5 | 4.64 |
| S02c | tdx_s02c_full | SUCCEEDED | bt-adf97eaa42c6 | 2026-12-26T22:01:59.469454+00:00 | 2026-12-26T22:10:43.404573+00:00 | 523.9 | 4.61 |
| S02ref | tdx_s02ref_full | SUCCEEDED | bt-4b5b67825c53 | 2026-12-26T22:10:46.109121+00:00 | 2026-12-26T22:19:05.084406+00:00 | 499.0 | 4.64 |
| PIT42 broad | tdx_pit42_full | SUCCEEDED | bt-f4ab9015ba71 | 2026-12-26T22:19:08.072675+00:00 | 2026-12-26T22:27:37.607878+00:00 | 509.5 | 5.12 |
| PIT45 broad | tdx_pit45_full | SUCCEEDED | bt-0de76ed7416b | 2026-12-26T22:27:39.605254+00:00 | 2026-12-26T22:36:36.791605+00:00 | 537.2 | 5.32 |
| CUR50 broad | tdx_cur50_full | SUCCEEDED | bt-274d0dafa8d3 | 2026-12-26T22:36:41.331982+00:00 | 2026-12-26T22:45:33.058070+00:00 | 531.7 | 5.28 |

- 产物: 每臂 `m0/runs/tdx_<arm>_full_{payload,submit,run,report,equity,trades}.json`（PIT40 重试为 `tdx_pit40_full_10g_*`，8GiB 失败为 `tdx_pit40_full_*`）；逐臂指标 `m0/tdx_res_<arm>_full.json`；汇总 `m0/runs/tdx_remaining_summary.json` + `.md`；内存采样 `m0/runs/tdx_full_memory_monitor.csv`；队列日志 `m0/tdx_full_queue.log`；worker 日志 `m0/runs/tdx_full_worker.log`（自队列开始）；worker 重建配置 `m0/runs/tdx_full_worker_config.txt`。
- 脚本: `m0/tdx_full_queue.sh`（第一段：PIT40 8GiB + WM full）、`m0/tdx_full_queue2.sh`（第二段：PIT40 10GiB 重试 + 轻量全窗）、`m0/tdx_full_memmon.sh`、`m0/tdx_remaining_build_summary.py`、`m0/tdx_remaining_write_md.py`；沿用 `run_postrepair.py` / `canon_analyze.py` 口径。
- 未改仓库代码、未改 canonical 数据；docker 资源调整由 lead 执行（非本 agent 修改）；未 git commit/push；未覆盖 `runs/tdx_rerun_summary.*` 或任何旧 `canonical_*`/`postrepair_*` 产物。

