# 数据/换月残留接受决定与口径（2026-12-27）

## 决定

用户 2026-12-27 确认：**按建议接受数据/换月残留，不再用现有数据继续推断换月**。

- `canonical-tdx-history-20261227b` 中 **106 条**无法可靠归因到 TDX L8/L9 的历史事件，作为 **永久 TQ fallback（`legacy_tq_unresolved`）** 保留。
- 不再基于同一批 TDX 日线/1m 反复调阈值、规则或做“看起来更确定”的推断；**不删除、不猜、不冒充 TDX**。
- 这些事件在所有报告中继续以 `roll_tq_daily` 披露；含 legacy 的臂必须标注“TDX + accepted legacy”，不得称纯 TDX。

## 106 条构成

| 品种 | 条数 | 未解决原因 |
|---|---:|---|
| IC | 32 | TDX L8 日线 2025-06-23～07-16 停在到期 IC2506，TDX 1m 无可靠新合约切换证据；旧 2025-06-19 IC2506→IC2509 来自 TQ mainmap，不能冒充 TDX |
| rr | 35 | TDX L8 日线振荡/缺口/歧义，1m 首根未通过 |
| bb | 15 | TDX L8 日线大面积 `kq.m`/振荡/歧义（窗口前仅 15 根 L8 可用） |
| RS | 11 | TDX L8 部分日期 unmatched（2022-09-02、2022-11-23 等）与振荡 |
| wr | 10 | TDX L8 振荡/歧义（窗口前仅 1 条 TDX daily-only 事件） |
| PM | 1 | 全期无 TDX L8/L9 |
| RI | 1 | 全期无 TDX L8/L9 |
| WH | 1 | 全期无 TDX L8/L9 |
| **合计** | **106** | 占窗口内历史事件 106/1365 = **7.77%** |

## 分层标注（正式口径）

| 层级 | 判定依据 | 用途 |
|---|---|---|
| **T1 `tdx_*_1m_first_bar`** | 事件日 TDX 1m 首根/对应 bar 的 contract 验证通过 | 最高可信 TDX 事件 |
| **T2 `tdx_daily_only`** | 仅 TDX L8/L9 日线 OHLCV/volume 对 TQ 具体合约日线指纹确认 | 可接受；单独统计数量 |
| **T2-warmup `tdx_daily_only`** | 窗口前 2022-06-10～2022-12-02 的 TDX 预热事件，无 1m | 仅用于窗口前预热，单独披露 |
| **T3 `legacy_tq_unresolved`** | 无法用 TDX 确认，保留原 `tq_daily` 事件 | 已接受 fallback；报告 `roll_tq_daily` 披露 |

canonical b 的源码级标注：`source=tdx_l8_inferred`（T1/T2；窗口前另有 `warmup=true`）或 `source=tq_daily`（T3，106 条）。

## 各臂 legacy 暴露（已重跑报告 `roll_tq_daily`）

| 臂 | legacy / roll_count | 占比 | 结论口径 |
|---|---:|---:|---|
| 静态 PIT40 主窗 | 0 / 297 | 0 | 纯 TDX |
| 静态 PIT40 全窗 | 45 / 738 | 6.1% | 含 rr(35)+wr(10)，TDX + accepted legacy |
| 静态 PIT42 主窗/全窗 | 0 / 309；0 / 773 | 0 | 纯 TDX |
| 静态 PIT45 主窗 | 25 / 334 | 7.5% | 含 rr/wr/bb，TDX + accepted legacy |
| 静态 PIT45 全窗 | 60 / 833 | 7.2% | 含 rr/wr/bb，TDX + accepted legacy |
| 静态 CUR50 主窗/全窗 | 0 / 325；0 / 789 | 0 | 纯 TDX |
| default40 Box 主窗 | 0 / 272 | 0 | 纯 TDX |
| auto 四臂主窗 | 0 / 303（cap40/uncapped） | 0 | 纯 TDX |
| auto q10 主窗 | 0 / 145 | 0 | 纯 TDX（但 member_limit=10，门槛结果见验证评审文档） |
| auto cap40 全窗 | 0 / 766 | 0 | 纯 TDX（member_limit=40，无 legacy；OOS 前探索性） |
| 2026 OOS 静态 Box / auto Box | 0 / 241；0 / 282 | 0 | 纯 TDX；2026 无 accepted legacy |

说明：`roll_tq_daily` 是报告配置字段（已过滤到回测区间后的 legacy 事件计数）；同一品种的 legacy 事件如不在区间内则不计。

## TDX-only 敏感性（排除 legacy 品种的对照）

为量化残留影响，对含 legacy 的静态臂另做更严格的“TDX-only 子池”对照（不是替换正式臂，只是敏感性）：

- PIT45 主窗：剔除 rr/wr/bb 后 42 品种。
- PIT45 全窗：剔除 rr/wr/bb 后 42 品种。
- PIT40 全窗：剔除 rr/wr 后 38 品种。

| 臂 | 正式（含 accepted legacy） | TDX-only 子池 | 差异 |
|---|---|---|---|
| PIT45 主窗 | +94.54万 / PF1.399 / DD20.33（25 legacy） | **+110.99万 / PF1.473 / DD19.41**（=PIT42 主窗，42 品种，10/10 PASS） | 剔除 legacy 后 net1 **+16.45万**、PF +0.074、DD −0.92pp |
| PIT45 全窗 | +82.29万 / PF1.134 / DD34.76（60 legacy） | **+153.65万 / PF1.271 / DD30.25**（=PIT42 全窗，42 品种） | 剔除 legacy 后 net1 **+71.36万**、PF +0.137、DD −4.51pp |
| PIT40 全窗 | +22.25万 / PF1.038 / DD33.13（45 legacy） | **+79.57万 / PF1.143 / DD30.25**（38 品种） | 剔除 legacy 后 net1 **+57.32万**、PF +0.105、DD −2.88pp |

**解读**：

- legacy 残留 **没有抬高**任何含它的臂；三处剔除后都更好。按“接受残留”的保守口径，保留它的正式结果更差，不会制造虚假优势。
- PIT45 的额外 3 个品种 rr/wr/bb 全部是 legacy；剔除后就是 PIT42 的 42 品种，结果与 PIT42 完全一致（主窗 429 笔、+130.85 万、PF1.6197；全窗 1035 笔、+198.81 万、PF1.3946）。即 **PIT45 的 TDX-only 证据实际上就是 PIT42**；PIT45 相对 PIT42 的差异全部来自 accepted legacy。
- PIT40 全窗纯 TDX 子池 +79.57 万/PF1.143/DD30.25%，仍低于旧口径全窗且 DD>25%、集中度高（2023-07 34.5%、ag 54.6%、去最大月+品种仅 +8.66 万、t 检验 p=0.27），仅探索性、不构成晋级证据。
- 结论：接受 106 条残留是**保守**选择；混合臂（PIT45/PIT40 全窗）的数字只作含 legacy 的正式披露，纯 TDX 结论以剔除子池及 PIT42/CUR50 为准。

## 接受后的处理原则

1. **不再把 106 条列为阻塞项**；在 Q-10 / 研究文档中标记为“accepted residual (won't-fix without new authoritative data)”。
2. **纯 TDX 研究声明**：若需要“全 86 品种纯 TDX”，只能排除 7 个品种或排除对应区间；当前 canonical 不满足该声明。
3. **报告强制披露**：含 legacy 的臂结论必须同时给 `roll_tq_daily/roll_count`；主窗结论优先看 legacy=0 的臂（PIT40/42/CUR50、default40、auto q10/cap40 主窗）作为纯 TDX 证据。
4. **重审触发条件**：只有出现新的权威逐合约日线/结算数据、修正后的 TDX 原始 1m/day，或可验证的历史 1m 数据时才重新评估这 106 条；不因例行维护重审。
5. **保留的边界**：窗口前预热事件只有 TDX daily-only，没有 1m；bb 15 根/IM 90 根不足 120 根；2026 前段 74 条振荡剔除/5 个无 TQ 日线品种跳过等 2026 既有残留继续披露。

## 与后续验证的关系

- 接受残留后，不再让数据考古阻塞验证：主窗纯 TDX 证据（PIT40/42/CUR50、default40 Box、auto 主窗）可直接用于下一阶段验证；
- PIT45/PIT40 全窗只作“TDX + accepted legacy”的探索性结果，并与 TDX-only 子池敏感性并列报告；
- 验证与晋级的下一决定点是 **2026 封存/OOS 授权** 与 **自动跟踪配额口径（q10 当前默认 vs cap40 已验证）**，而不是继续清 106 条。
