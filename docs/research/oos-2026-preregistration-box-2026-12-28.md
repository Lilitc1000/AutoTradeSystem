# 2026 最终 OOS 预注册：静态 Box 与自动跟踪 Box（cap40）

> 预注册时间：2026-12-28 01:35（Asia/Hong_Kong），**提交后方运行**。
> 授权：用户 2026-12-28 明确选择“授权 2026 最终 OOS：静态 Box + auto Box（cap40）”，并选择“把自动跟踪配额提高到 40”。
> 数据边界：2026-01-01～2026-12-25 此前未用于任何策略绩效、排序、调参或 OOS；本次只作一次最终 OOS。窗口截止 2026-12-25（提交时最后一个已完成交易日；2026-12-28 尚无完整行情）。不读取 2026-12-26 之后数据用于本预注册。

## 1. 冻结候选与配置

### 1.1 静态 Box（default40）

- 策略：`stg-a192b1d6f5dd`，version 1；`entry_mode=box`、`allocation_mode=priority`、`priority_mode=liquidity`、`max_positions=0`、`sector_cap=1`、`cooldown_hours=4`、`seed=1`、`random_trigger_pct=2.0`、`risk_mode=fixed`、`risk_amount=22000`、`margin_mode=fixed`、`margin_per_product=200000`、`roll_adjust=ratio`、`warmup_bars=120`、`initial_capital=1000000`、`risk_limits` 1.0、`signal_intervals=[30m,5m,day]`、`execution_interval=5m`。
- 品种：default40 固定 40 品种（与主窗 payload 完全一致）。
- 窗口：2026-01-01～2026-12-25；warmup=120。
- payload 模板：`m0/runs/tdx_box_main_payload.json`，仅改 `start_date/end_date`。

### 1.2 自动跟踪 Box（cap40）

- 策略：`stg-ea4d7cf78a57`，version 1；params 与主窗 auto Box 完全一致：`entry_mode=box`、`allocation_mode=priority`、`priority_mode=liquidity`、`max_positions=0`、`sector_cap=1`、`cooldown_hours=4`、`seed=1`、`random_trigger_pct=2.0`、`risk_mode=fixed`、`risk_amount=22000`、`margin_mode=fixed`、`margin_per_product=200000`、`roll_source=validated`。
- 自动跟踪 policy：`auto_turnover`；资格组 `RETAIL`；20 交易日日均成交额 ≥ 20 亿元；`window_trading_days=20`；`evaluation=after_close`；`effective=next_trading_day_first_session`；`removed_policy=exit_only`。
- 配额：用户 `max_symbols_per_instance=40`（2026-12-28 按用户决定从 10 提升到 40）；任务 `member_limit=40`（创建时冻结），不额外覆盖名单。
- 初始 active：引擎按区间首日（2026-01-05）的前一交易日 2025-12-31 资格名单生成并截取前 40；之后逐日按内建 policy 调整，不人工干预。
- 窗口：2026-01-01～2026-12-25；warmup=120。
- payload 模板：`m0/runs/v2_auto_box_main_payload.json`，仅改 `start_date/end_date`。

## 2. 数据与换月口径

- canonical：`canonical-tdx-history-20261227b`（冻结；2021 条）。
- 2026 事件：2026-01-01～2026-12-09 为 TDX L8/L9 指纹稳定子集（`tdx_l8_inferred`，含 daily-only）；2026-12-10 起为 TQ `main_contract_history`（`main_contract_schedule`）；106 条 legacy 全在 2025 及以前，**2026 OOS 不含 legacy**。
- 2026 段历史 74 条振荡剔除、5 个无 TQ 日线品种跳过等既有数据限制继续披露，不因 OOS 重评。
- 2026 未用于本次候选选择/调参；此前数据审计曾打印 2026 合约标签但未用于绩效/决策。本轮授权后一次性读取 2026 绩效。

## 3. 预注册指标与通过条件（不事后修改）

对每个候选，2026 OOS 使用与主窗相同的 10 项门槛（1 跳/边主判读）：

1. `net1 > 0`
2. `PF1 >= 1.20`
3. `net2 > 0`（2 跳/边压力）
4. `max_drawdown_pct <= 25%`
5. `rounds >= 100`
6. `ex_top_both_net1 > 0`（剔除 2026 净贡献最大单月与最大单品种）
7. `LONG net1 > 0`
8. `SHORT net1 > 0`
9. `H1 2026 net1 > 0`（2026-01-01～06-30）
10. `H2 2026 net1 > 0`（2026-07-01～12-31）

**判定规则**：
- 两个候选各自独立按 10/10 判定；全部满足 = **OOS PASS**，任一不满足 = **OOS FAIL**。
- 不因结果调整参数、品种、门槛、成本或区间；不新增候选/不挑子区间。
- 同时报告：0/1/2 跳净与 PF、Sharpe、成本打平跳数、最大回撤、回合/成交、拒单/保证金、集中度、多空/H1/H2、逐月与逐品种、t 检验与 bootstrap（仅作描述，不替代 10 项判定）、换月来源与 `roll_tq_daily`、auto 名单 `member_limit/member_union/adjustment_count`。
- 若 PASS：晋级下一阶段 = 进入上线/纸面决策评审（仍需用户确认，不等于直接实盘）。若 FAIL：该候选不得以本轮参数晋级，也不用 2026 重调；保留为 in-sample 研究记录。
- 多重检验：本次 OOS 只跑这两个已冻结候选；不跑其它臂/seed/变体（random 对照不用于 2026 OOS 判定，避免额外机会）。

## 4. 执行与留痕

- 提交前本预注册文档先 commit；提交后记录 run_id/时间。
- 标签：`oos2026_box_static`、`oos2026_auto_box_cap40`。
- 原始 payload/report/equity/trades 存在 `m0/runs/`；结果与分析另写 `docs/research/oos-2026-box-final-2026-12-28.md`。
- 若任务基础设施失败（超时/内存/数据缺失）：记基础设施失败并报告，不把失败写为策略 FAIL，也不换参数重跑；只有修复基础设施后的同配置重跑计入。
