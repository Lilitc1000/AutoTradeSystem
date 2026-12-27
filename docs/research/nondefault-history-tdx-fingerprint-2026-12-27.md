# 非 default40 历史换月事件 TDX L8/L9 指纹推断与验证（2026-12-27）

> **2026-12-27 后续（最新）**：候选已按用户决定激活为 `canonical-tdx-history-20261227b`，并进一步统一窗口前日线/预热换月；下文“active canonical 未切”与“窗口前 775 不动”是候选阶段记录。最新口径与重跑结果见 `prewindow-tdx-unification-rerun-2026-12-27.md`。

> 状态：**候选完成、active canonical 未切换**。本轮对 2022-12-05～2025-12-31 研究窗口内非 default40 的 `tq_daily` 事件执行 TDX 日线指纹推断与 1m 首根验证；产出候选 `canonical-nondefault-tdx-candidate-20261227`。active 仍为 `canonical-tdx-history-20261227`（2645 条），避免在未确认覆盖/未重跑受影响策略前静默改变已有结果。

## 1. “1479 条”的真实构成（重要口径）

按交易日归属统计，`tq_daily` 1479 条并非全部是“研究窗口内非 default40”：

| 区间（按交易日） | default40 | 非 default40 | 合计 | 说明 |
|---|---:|---:|---:|---|
| < 2022-12-05（2020-10～2022-12-02） | 347 | 428 | **775** | 研究窗口之前；TDX 1m 尚无覆盖；本轮不动 |
| 2022-12-05～2025-12-31 | 0 | 704 | **704** | 全部 42 个非 default40 品种；本轮目标 |
| > 2025-12-31 | 0 | 0 | 0 | 无 |

- 因此“非 default40 的 1479 条”实际是 **非 default40 共 1132 条**（704 在窗 + 428 之前）；另 347 条是 default40 在 2022-12-05 之前的 `tq_daily`。
- 按事件时间戳日期字符串会看到 703 条在 2022-12-05 之后；差 1 条是 PF 2022-12-02 21:00 夜盘，归属交易日 2022-12-05，本轮按交易日口径计入窗口。
- 窗口内 704 条全部属于 42 个非 default40 品种；default40 窗口内 674 条已是 `tdx_l8_inferred`，未动。
- 775 条窗口前事件（347 default40 + 428 非 default40）不在研究窗口，且本地 TDX 1m 从 2022-12-05 才有，本轮保持 `tq_daily`，不冒充 TDX 推断。其日线 series：490 条为 L8/L9/L7、283 条为 kq.m（2020-2021 早期）、3 条无 day 行；如需研究更早历史，应另立窗口与口径。

## 2. 关于“近期是否只有 TQ、没有 TDX”

- 当前 canonical 的 TQ 1m-only 近期段从 **2026-12-10** 开始；`main_contract_schedule` 只用于该段及之后，不重写历史。
- 1479 条的最晚事件是 **2025-12-26 21:00**；**没有任何一条落在 2026 或 TQ-only 近期段**。窗口内 704 条最晚为 2025-12，早于 TQ 1m cutover，全部属于历史 TDX 日线覆盖期。
- 但仍存在“部分事件所处品种/时段没有 TDX L8/L9”的情况，已逐个核对：
  - 窗口内 704 条中：655 条有 TDX L8 日线 + 1m 首根；40 条有 TDX L8 日线但当日无 1m；**9 条当日 day series 是 kq.m（无 TDX L8/L9）且无 1m**：PM / RI / WH 各 1（2025-12-05）、RS 1（2022-12-12）、bb 5（2023-04-07、2023-08-10、2023-12-05、2024-04-08、2025-04-07）。
  - PM/RI/WH：TDX day 全期 series=kq.m、1m 到 2026-08-13 才有，TQ 具体合约日线多为空；无 TDX 可用 → 保留 legacy，不伪造 TDX。
  - 2026-01-01～2026-12-09 的非 default40 已在 439 条 TDX 指纹中（227 条）处理；不属本轮 1479。

## 3. 推断与验证方法

脚本/数据均在 `m0/tdx_history/`（`data/` 为输入/审计，`candidate/` 为候选）：

1. **TQ 具体合约日线**：对 42 个目标品种拉取候选合约日线（`tq_hist_nondefault_daily.json`，2022-11-20～2025-12-31）：
   - 候选合约来自 TDX day/1m 的 specific labels、main_contract_history、canonical 旧事件与 2026 缓存，共 **1037 个**候选；成功返回 **923 个**有数据合约，114 个空（主要是 2026 合约/无历史数据）；0 fail。
   - TQ 仅作为“具体合约日线指纹对照”，不用于重写历史；历史仍由 TDX raw 日线推断。
2. **TDX 日线指纹**：对每个交易日，把 TDX day OHLCV（`bars/day`）与候选 TQ 具体合约当日 OHLCV 做指纹匹配（exact 价格容差 max(0.02,5e-6×价)，量容差 max(1,1e-6×量)）；本轮 42 品种合计 **25,947 个交易日 exact 匹配**；按日标签变化得到 **904 个原始 switch（39 个品种）**。
3. **验证**：每个 switch 检查 roll 日 TDX 1m 首根（先找交易日首根，fallback 到同交易日旧事件 ts / 09:00 或 09:30）：
   - `ok_tdx_l8_1m_first_bar`：1m 首根 series 为 L8/L9 且 open == 新合约 TQ 日线 open；
   - `ok_tdx_contract_1m_first_bar`：1m 首根为新具体合约且 open == 新合约 TQ open；
   - `ok_tdx_daily_only`：无 1m 首根/为 L7 等，只有日线指纹确认（明确降级）。
4. **稳定性/链路筛选**：
   - 原始 904 中有 **251 条 oscillation**（bb/rr/RS/fb/lu/sc/PK/nr/wr/IC/IM 等价格/量相同的低流动合约导致 L8 标签回摆）、21 条跨 unmatched/ambiguous 缺口。
   - 不把回摆当 canonical 事件：先取非回摆、无缺口、有 TDX L8 日线的 clean switches；若 clean 链断裂，最多用一个最早的回摆事件作为桥接（保留真实初始切换，剔除后续回摆）；最终链必须满足 old=上一 new。
   - 筛选后：**34 个品种、585 个事件**；链断 0。

### 3.1 原始推断质量概览

| 项目 | 数量 |
|---|---:|
| 目标窗口 tq_daily 事件 | 704（42 品种） |
| 原始 TDX switches（39 品种） | 904 |
| 原始 validation：l8_1m / contract_1m / daily_only | 675 / 187 / 42 |
| 原始 oscillation | 251 |
| 原始 matched 旧事件 / extra / 旧事件未匹配 | 671 / 233 / 33 |
| 接受事件 | **585（34 品种）** |
| 接受 validation：l8_1m / contract_1m / daily_only | **388 / 164 / 33** |
| 1m 确认率 | **552/585 = 94.4%**（33 条 daily-only：sc16、ni9、pb8） |
| 接受事件中 exact pair+date / 日期修正 / pair 变更 / extra | 360 / 215 / 0 / 10 |
| 被替换旧事件 / 新增 TDX / 净变化 | 598 / 585 / **−13** |

## 4. 候选结果与未解决事件

- 候选 canonical：**2632 条**（active 2645，净 −13）。
  - 历史 `tdx_l8_inferred`：674 → **1259**；
  - 历史 `tq_daily`：704 → **106**；
  - 窗口前 `tq_daily` 775、2026 前段 `tdx_l8_inferred` 439、2026-12-10+ `main_contract_schedule` 53 **全部未动**。
- 585 个接受事件全部来自 TDX L8/L9 日线指纹，且价格完整；0 对 pair 变更（ETD/contract 都沿同一对），215 个日期修正（例如 IF/IH 2022-12-15→2022-12-19 等 TDX L8 实际切换日晚于旧 TQ 主力映射），10 个 TDX 额外事件，23 个旧事件被清理（IF6、IH6、IM6、PF2、fb3，多为旧映射多出的错误中间合约/回摆）。
- **未解决、保留旧 `tq_daily` 的 106 条**：

| 品种 | 保留旧事件 | 原因 |
|---|---:|---|
| IC | 32 | TDX 日线 731/749 匹配；2025-06-23～07-16 连续 18 日 unmatched（TDX L8 在 IC2506 到期后仍停留在旧合约，旧 tq_daily 的 2025-06-19 IC2506→IC2509 是正确的；不能采用 TDX 的 2025-07-17）。另 2 条 osc。 |
| RS | 11 | 676/749 匹配；67 unmatched + 6 ambiguous、57 switch、49 osc；低流动性同行合约 OHLCV/量相同，无法唯一指纹。 |
| bb | 15 | 362/749 匹配；342 ambiguous、45 unmatched、44 switch、40 osc；早期 kq.m + 低价低流动性合约不可唯一。 |
| rr | 35 | 723/749 匹配；26 unmatched、138 switch、117 osc；反复回摆。 |
| wr | 10 | 731/749 匹配；18 unmatched、12 switch、3 osc。 |
| PM / RI / WH | 各 1（2025-12-05） | 无 TDX L8/L9 日线（全期 kq.m）、无 1m（2026-08-13 才有）、TQ 具体合约日线多为空；无法做 TDX 指纹。 |

- 这些未解决事件不得冒充 TDX；候选中保留原 `tq_daily`，并在本文件/Q-10 标注。对 IC 的 TDX 7/17 事件明确不采用。
- 对 lu/PK/nr/sc 的短振荡簇，候选保留簇内最早一次切换（与旧映射日期一致）并剔除回摆；IM/fb 的纯回摆全部剔除。这些桥接事件本身均 l8_1m 验证通过。

## 5. 验收/使用边界

- **active canonical 未改**：仍为 `canonical-tdx-history-20261227`（2645 条）；候选仅存于 `m0/tdx_history/candidate/` 与 `backend/data/backups/roll/nondefault-tdx-candidate-20261227/`，summary 为 `canonical-nondefault-tdx-candidate-20261227`。
- 候选未触发任何策略重跑；旧 PIT40/PIT42/PIT45/CUR50、auto 四臂结果均基于 active 旧事件，**若采纳候选必须重跑受影响臂**（default40 静态 Box/WM/S02c/S02ref 的 674 条 TDX 与 2026 段不变，可视为不受影响；PIT/宽基/auto 会变）。
- 候选覆盖 **585/704（83.1%）** 窗口内旧事件；剩余 106 条保留 legacy；窗口前 775 条未动。不能宣称“1479 条全部已 TDX 验证”。
- 1m 确认 552 条；33 条仅日线确认（`ok_tdx_daily_only`），已降级标注；1m 无覆盖的事件不应描述为“分钟级验证”。
- 本轮不改变预注册/窗口/策略；in-sample，非 OOS；2026 封存未动。

## 6. 建议下一步

1. 审阅候选（重点看 IC/RS/bb/rr/wr 是否接受为长期 legacy，或需另一套 1m/成交量规则补推）；
2. 若接受：备份 active → 切候选 canonical（更新 meta/version/文档）→ 重跑 PIT40/PIT42/PIT45/CUR50 与 auto Box/WM/S02c/S02ref（主窗 + full）→ 更新 Q-07/Q-08/Q-09/Q-10；
3. 可选：对窗口前 775 条另做 daily-only TDX（其中 490 条日线有 L8，283 条 kq.m），但已超出 2022-12-05 研究窗口与 TDX 1m 覆盖。
