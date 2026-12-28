# 日线 OI 补齐与 L 系列合约解析执行记录（2026-12-28）

> 用户决定（2026-12-28 18:00）：把缺失 OI 的日线补上；对不知道具体合约的日线（TDX L 系列连续码）尽量改成对得上具体合约，实在补不了保持原样。
> 执行：2026-12-28 18:46 首次 → 20:05 二次（中间态）→ **21:05 按 `main_contract_history` 主映射纠正（最终态）**；脚本 `backend/scripts/data/enrich_day_contract_oi.py` + 二次/纠正脚本；数据版本标记 **`day-enriched-20261228`**。

## 0. 先厘清 canonical 映射（`main_contract_history` vs `roll_events`）

- **`main_contract_history.json`＝每日主力合约的权威映射**（来自 TQ KQ.m 历史主连，每个交易日对应真实主力合约）。按 `repair_bar_contract_labels.py` 的既定口径，**`contract` 标签以这张 map 为准**。
- **`roll_events_validated.json`＝换月事件表**（用于换月执行/回测）：其中历史段是保留的 **TDX L8/L9 推断**事件，`roll_date` 是事件日，可能与 TQ 主映射切换日相差一天；薄品种还可能漏掉若干换月事件。**不能用 roll_events 的日期重建“canonical 每日映射”**。
- 以 bb 为例，主映射本身是连续的（并不停在 bb2605）：

| 区间（起始日） | 主映射合约 | TQ 该合约最后日线 |
|---|---|---|
| 2026-03-26 及之前 | bb2605 | 2026-03-26 |
| 2026-03-27～2026-06-02 | bb2607 | 2026-06-02 |
| 2026-06-03～2026-07-27 | bb2609 | 2026-07-27 |
| 2026-07-28～2026-10-12 | bb2611 | 2026-10-12 |
| 2026-10-13～2026-12-07 | bb2701 | 2026-12-07 |
| 2026-12-08 起 | bb2703 | 进行中 |

- bb 本地 rows 的 contract 标签与上表**一致**（如 2026-05-20 本地 bb2607＝主映射 bb2607；2026-07-28 起 bb2611）。此前回复把 2026-05-20 说成“canonical 仍映射 bb2605”，是**误用 roll_events 时间线（漏了 bb2605→bb2607 等历史 TDX 事件）**造成的，已纠正。`roll_events_validated` 的 bb 事件只有 18 个，缺 03-27/06-03/07-28 等切换，不能当逐日映射。
- AP/CF/IF 等同理：TQ 主映射切换可能比历史 TDX L8 推断事件早 1 天（如 AP 2024-04-11 主映射已 AP410，TDX L8 事件日 04-12），本地 day 的 `contract` 标签跟随主映射，而本地 OHLCV 仍可能是旧合约价格；这是**价格源滞后**，不是 contract 标签滞后。

## 1. 结果摘要（最终态）

| 指标 | 执行前 | 首次后 | 最终（21:05 纠正后） |
|---|---:|---:|---:|
| 主层 `bars/day` 行数 | 85,453 | 85,453 | 85,453（不变） |
| 有 OI 行数 | 8,168（9.56%） | 84,395（98.76%） | **85,439（99.98%）** |
| 缺 OI 行数 | 77,285 | 1,058 | **14（0.02%）** |
| 具体月份合约行 | 67,631 | 84,531 | **84,531（全部有 OI）** |
| L 系列未知合约行 | 16,914 | 14 | **14（缺 OI）** |
| NO_SOURCE 旧行（`kq.m@...`） | 908 | 908 | 908（均有 OI） |

- **补 OI：77,271 行**（首次 76,227 + 二次 1,044；其中 41 行按 TQ `close_oi=0` 填 0，均为到期日/最后交易日附近）。
- **改 contract：16,900 行**（全部是首次把 2022–2024 L8/L9 连续码改为 TQ OHLCV 匹配的具体合约；二次没有改任何已有具体合约）。
- **未改动已有 OI**：7,260 行具体合约行原有 OI 全部保持；其中 6 行与 TQ `close_oi` 有微小差异（cu 1、fu 2、sc 1、sp 1、zn 1，差 1–21 手），保留原值。
- **未改动其他列**：OHLCV、volume、series、source、symbol、interval、ts 全部不变；行数/顺序不变。
- **最终仍缺 OI：14 行**，全部是 L 系列未解析（bb 10、RS 2、wr 1、zn 1；见 §3.1）。

## 2. 方法与安全边界

### 2.1 数据来源

- TQ **具体合约日线**：`api.get_kline_serial(f"{exchange}.{contract}", 86400, data_length=1600)`，取 `open/high/low/close/volume/open_oi/close_oi`；当前与已到期合约均可取。
- 候选合约：该品种 `main_contract_history` 出现过的具体合约 + 现有 day 的具体合约 + 既有 roll events old/new + 已出现交割月份；L 行无法匹配时按月份生成未来 0–15 个月候选（如 y 只 1/5/9 月）。
- 缓存：`backend/data/acceptance/20261228/day-oi-enrich/tq_daily_cache.json.gz`（2,092+ 合约键；含失败/空缓存标记）。

### 2.2 具体合约行（已有 contract）

- 只补 `open_interest` 为空的行；**已有 OI 不覆盖**。
- **首次**：要求 TQ 同日同合约 OHLCV 全匹配（open/high/low/close + volume ±1），避免把不同合约的 OI 贴到本地行；结果留 1,044 行 `price_mismatch`。
- **二次（最终）**：复核发现这 1,044 行**原来全部已满足 `contract == main_contract_history[day]`**；TQ 对每个 map 合约当日都有日线且有 `close_oi`。因此直接按 **map 合约**的 TQ `close_oi` 补齐，**contract 保持主映射不变**。本地 OHLCV 与 TQ map 合约价不一致（历史 TDX L8 价滞后/薄品种无成交平盘）作为独立的价格源问题记录，不再据此改 contract。
- 关键反例（此前中间态处理错误，已纠正）：
  - AP 2024-04-11：主映射 **AP410**，本地 day contract=ap410；本地 close 7569 实际与 TQ **AP405** 一致（TDX L8 旧价），TQ AP410 close 7979。最终 contract 保持 **ap410**，OI 取 TQ **AP410** 的 55,589，而不是把 contract 改成 ap405。
  - CF 2023-07-20：主映射 **CF401**；本地 close 17145 实为 TQ CF309，TQ CF401 为 17195；最终保持 cf401、OI 取 CF401。
  - IF 2023-07-20：主映射 **IF2308**；本地 3824.8 实为 TQ IF2307；最终保持 if2308、OI 取 IF2308。
  - lh 2026-11-23：主映射 **lh2703**；本地 price 10060 实为 lh2701；最终保持 lh2703（已有 OI 未改）。

### 2.3 L 系列行（contract= apl8 等）

- 候选具体合约中找当日 TQ 日线与本地 `high/low/close/volume` 唯一匹配者；`open` 只用于消歧/记录，不作硬条件（TQ KQ.m open 与 TDX L8 偶有差异）。
- 唯一匹配：`contract` 改为小写具体合约（保持与现有 day 一致，如 `ap210`），`series` 保留原 L8/L9 标签（价格来源未变），并补缺失 OI。
- 多个匹配：优先 main map 合约；仍不唯一则保持原样并记 `ambiguous`（本次 0）。
- 无匹配：**保持原样（不猜、不改 contract、不补 OI）**。
- 示例：AP `apl8` 2022-06-10 → `ap210`；rb → `rb2210`；i → `i2209`；TA → `ta209`；IF → `if2206`；y → `y2209`。

## 3. 残留与口径

### 3.1 L 系列未解析：14 行（保留原 L 标签、OI 保持空）

| 品种 | 行数 | 示例日期 | 原因 |
|---|---:|---|---|
| bb | 10 | 2021-09-09～2021-09-29 | 候选 TQ 具体合约与本地 OHLCV 均不匹配（最近 close 差 8.65 点起） |
| RS | 2 | 2022-09-02、2022-11-23 | close 相同候选但 volume/高低价不符；无唯一匹配 |
| wr | 1 | 2023-05-05 | close 4450 与 wr2307 相同但 volume/高低价不符 |
| zn | 1 | 2023-02-06 | close 23515 与 zn2303 相同但 volume（本地 205178 vs TQ 205188）/高价不符 |

### 3.2 二次补齐的错误中间态与纠正（must read）

- **20:05 中间态（已被 21:05 取代）**：误用 `roll_events_validated` 的日期生成“canonical 映射”，对 1,044 行中 492 行（本地价格恰好匹配另一合约）改了 `contract`，并把 bb/rr/RS/fb/wr 等 32 行误判为“map 合约无 TQ 日线”；当时留存 `second_pass_manifest.json`。
- **21:05 最终纠正**：改用权威 `main_contract_history` 映射：
  1. 逐行确认 1,044 行的**原始 `contract` 均 == map**；
  2. 将中间态 492 行 contract **全部恢复为 map**（与首次后备份一致），并把其 OI 换成 **map 合约**的 TQ `close_oi`；
  3. 对剩余 65 行（原 32+33 误分类）按 map 合约补 OI；
  4. 487 行原本已按 map 补 OI，保持。
- 最终相对首次后备份：**只填了 1,044 行 OI；contract 改动 0 行；其他列 0 行；已有 OI 改动 0 行**。相对中间态：回退 492 行 contract、替换 491 行 OI、补 65 行 OI。
- 最终 manifest：`backend/data/acceptance/20261228/day-oi-enrich/map_correction_manifest.json`；`second_pass_manifest.json` 仅作中间态审计，不可作为最终口径。

### 3.3 残留/需注意的其他口径

- **1,044 行价格与 OI 合约口径不一致**：这些行 local OHLCV/volume 来自 TDX L8/L9 或薄品种平盘价，与 TQ 主映射合约日线不一致；本次按主映射合约补 OI（contract/OI 自洽），但**价格仍是旧价格源**。若策略需要严格同合约 OHLCV+OI，应另案重建这 1,044 行的价格（或从研究中剔除）。
- **212 行既有具体合约与 map 不一致**：不在本次 1,044 行缺 OI 范围（这些行已有 OI），多为 2022–2023 换月边界；本次未动。
- **6 行已有 OI 与 TQ 不同**：cu 1、fu 2、sc 1、sp 1、zn 1；未覆盖。
- **166 行已有 OI 但本地价格与 TQ 不匹配**：未动 OI/contract；使用 OI 因子时需注意。
- **换月事件表未改**：`roll_events_validated` 仍 `canonical-tdx-history-20261227b`；薄品种 roll events 与 main map 的差异（bb 等）留待换月专题评估，不混入本次 day OI 改动。

### 3.4 主映射合约 vs 本地 day OHLCV 一致性审计（缓存口径，21:xx）

以 `main_contract_history` 逐日合约为主映射，用 TQ 缓存对比本地 `bars/day` 具体合约行（84,531 行）：

| 对比结果 | 行数 | 占可对比 80,370 行 | 说明 |
|---|---:|---:|---|
| OHLCV/volume 全匹配 | 77,589 | 96.54% | 主映射合约与 TQ 日线一致 |
| close+volume 匹配，但 open/high/low 有差 | 1,374 | 1.71% | 全部在 2026 年，主要是 tick/日线聚合口径差，不是换了合约 |
| OHLCV 全量不一致（含 close 差） | 1,407 | 1.75% | 含 492 行本地 OHLCV 与**另一合约**的 TQ 日线完全一致（换月边界 TDX L8 旧价，如 AP 2024-04-11 本地价=AP405，但主映射/标签=AP410）；其余为 vendor/换月边界差异 |
| 缓存无 map 合约该日 TQ bar，未分类 | 4,161 | — | 需补取 TQ 才能定量（占全部具体行 4.9%） |

- 另有 **212 行既有具体合约 `contract != 主映射`**（已有 OI，未动）；其中至少 **205 行**本地 OHLCV 与另一个缓存合约完全一致，属于历史换月标签滞后（如 AP 2023-04-18 本地 ap305/OI 行，主映射 ap310；本地价量=TQ ap305）。
- 结论：**不一致是少数但非可忽略**——严格同合约 OHLCV+OI 口径下，至少 1,407 行 full mismatch + 212 行标签≠map 需处理或过滤；1,374 行仅高低开差、close/volume 同，通常不需整段重建；4,161 行尚未判定。
- 是否重建：**本次未改 OHLCV**（保持历史 TDX L8 连续口径与既有回测/OOS 不变）。若研究要求 OHLCV 与 OI 同合约：
  1. 先补取 4,161 行缺失 TQ bar 并生成完整问题清单；
  2. 对 full mismatch/标签不等行，从 TQ 主映射合约日线重建 day OHLCV（可另起版本 `day-v2`，保留原 TDX 版本；`source` 标 tq）；
  3. 重建后重跑 verify、受影响的回测/预注册；不应在未确认前覆盖主数据。
- 若仅用 close/volume 做日频信号且 OI 作独立特征，可先按 quality flag 过滤上述异常行（至少1,407+212），无需全量重建。

## 4. 产物、备份与回滚

- 首次前备份：`backend/data/backups/day-pre-oi-enrich-20261228-1800/day/`。
- 二次前（首次后）备份：`backend/data/backups/day-pre-oi-secondpass-20261228-2005/day/` —— **回滚整个二次/纠正改动请用此目录**（当前=首次后+1,044 行 OI 补齐，contract 与首次后一致）。
- 中间态备份（含错误的 492 行 contract 修改，仅审计）：`backend/data/backups/day-pre-oi-map-correct-20261228-2105/day/`。
- manifests：
  - 首次：`acceptance/20261228/day-oi-enrich/manifest.json`；
  - 最终：`acceptance/20261228/day-oi-enrich/map_correction_manifest.json`；
  - 中间态（已废弃）：`second_pass_manifest.json`。
- 缓存：`acceptance/20261228/day-oi-enrich/tq_daily_cache.json.gz`（含二次所需的 map 合约日线）。
- 早先校验脚本输出（首次后、中间态前）：`validate_day_oi_enrich.py`：`contract_changed=16900, oi_filled=76227, oi_existing_changed=0, other_cols_changed=0, oi_before=8168, oi_after=84395, rows=85453, l_before=16914, l_after=14, oi_zero_filled=41`。
- 最终校验（相对首次后备份）：`rows_contract_changed=0, rows_oi_filled=1044, 其他列0, 已有OI 0`；当前 `specific=84531（全部有OI）, L=14（全缺）, other=908（全有）, 缺OI=14`。`verify_data --cross`：850 组合、4 已知豁免、0 新问题、全部通过。

## 5. 对研究/回测的影响

- **OHLCV 未变**：依赖价格/成交量的既有回测输入不变；1m/派生、roll_events 未变，**2026 OOS 结果无需重跑且未被本次修改**。
- **changed 字段**：2022–2024 L 系列 16,900 行 `contract` 由 L8/L9 更正为具体合约（首次）；`open_interest` 77,271 行由缺失补为 TQ `close_oi`。若研究使用 `contract` / `open_interest`，需以 `day-enriched-20261228` 重新预注册/重跑；不得回改 2026 OOS 结论。
- **数据注意点**：1,044 行的 OI 按主映射合约补齐，但其 OHLCV 仍与 TQ 同合约存在价格源差异（§3.3）；另 212 行既有 contract≠map、6 行 OI 与 TQ 差异、166 行既有 OI 行价格不符，使用前需按需过滤/复核。
- **不改变 canonical/roll events**：本次只在 day 层增强；薄品种换月事件的差异另案评估。

## 6. 另发现的当日数据问题（与本次改动无关，需单独处理）

- 2026-12-28 17:13 的 maintenance 日志已记录 **`integrity=FAIL`（末根/末桶不完整 132 项）**，随后 `每日维护失败`；涉及 AP/CJ 等多数品种 4h/5m/30m 最后桶缺 1m（如 AP 4h 12:00 桶缺 89 根，首个 13:30）。
- 18:50 检查：今日 1m 在 85 个品种有数据，但**81 个品种的今日 1m 稀疏/不完整**（如 AP 仅 3 根、IM 2 根、TL 2 根；CF/TA/au/sc 等 225–240 根完整）；`bars/1m/wr` 今日末根 14:54。
- 因此 18:xx 全量 `verify_data --cross` 报 6 条 `wr` 今日覆盖新问题；在 `--as-of 2026-12-28T12:00`（跳过今日盘中覆盖）下 4 条已知豁免、0 新问题，证明**日线 OI/合约改动本身未引入 verify 新问题**。
- 时间线：maintenance integrity 失败发生在 17:13，早于本次 18:46 apply，且本次未触碰 1m/派生，故不是本次日线改动造成。**根因已查明并修复（Q-15 关闭）**：上一轮 11-12 手工修复脚本把 21 个 1m 文件 ts 写成字符串，tq_stream 09:01–15:15 累计 4,832 次 append 失败；19:31–19:33 已用 TQ 修复 21 品种今日 1m/派生，verify 全过；并加 `append_bars` ts 归一 + `verify_data` `ts_dtype` 门禁。详见 `incident-2026-12-28-1m-ts-dtype.md`。不混入 Q-13 结论。
