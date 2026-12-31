# 策略研究知识库

> **2026-12-29 Stage-6 小周期反转/配对**：极端波动反转(3m–60m)毛利0–0.7bp/笔（z≥2）、提高阈值最多+2.6bp，成本约5.5bp，净全负；预指定7对产业链配对(3m–4h)毛利部分+1–12bp但两腿成本8–14bp，net几乎全负，j/jm60m仅打平。结论：现有数据/散户成本下无可稳定净盈利的小周期常见策略；4h慢趋势仅边际正。详见retail report §10。


> **2026-12-29 Stage-5 派生周期扫描**：3m/5m/15m/30m/60m/4h，MA(20/60,50/120,100/240)等权与ORB首30分钟区间突破。3m–30m趋势多为负；4h MA50/120仅年化3.8%/Sharpe0.56/DD8%；ORB各周期毛利已为负（−1~−2bp/笔），扣2tick后年化−15.5%~−17.5%。未找到可替代月度MA ensemble的派生周期策略。详见retail report §9。


> **2026-12-29 Stage-4 追加**：1m校验2260/2346入场事件，day open=首个1m open（差异0 tick；其余86个1m缺失用day open兜底）；补计旧持仓月末close→次开隔夜gap后，MA ensemble N8最终口径：年化22.1%、Sharpe1.05、逐日DD22.3%、分年+20.1/+29.6/+10.8/+24.7%；2tick+comm5年化17.8%/Sharpe0.92且四年全正；单MA10/30含gap后2025−1.3%，ensemble优势保持。回撤throttle测试失败（收益大降/回撤未改善），不采用。详见retail report §8。


> **2026-12-29 Stage-3 追加**：无远月数据下，roll-event carry proxy 单独为负、作为MA过滤Sharpe降至0.76；横截面动量60/120d单独年化4.3%/4.1%、DD36%、2026负；均不加。MA平台ensemble（MA9/30,10/30,10/32,10/35均值）N8整数版：年化23.0%、Sharpe1.08、逐日DD21.3%、2023+18.8/2024+32.2/2025+12.0/2026+25.8%；2tick+comm5年化21.2%/Sharpe0.99且四年全正；N7–9均四年正。候选升级为MA ensemble N8，仍为探索性、待1m/PIT/集中度/paper。详见retail report §7。


> **2026-12-29 散户10万趋势策略 Stage-1/2 探索**：51商品、2023–2026月度基准显示 MA10/30 分数版年化9.85%/Sharpe1.13/DD6.1%，周度与60/120d TSMOM、Donchian普遍为负或弱。Stage-2 100k整数手（N8、1手/品种、单品种保证金≤20%、总保证金≤55%、板块≤2、次开调仓、1tick+comm2）MA10/30：年化20.85%、Sharpe1.035、月末DD18.2%/逐日DD23.1%、2023+24.4/2024+29.4/2025+0.2/2026+28.1%（至11月）；2tick+comm5年化16.9%/Sharpe0.87。探索性候选、非干净OOS，2026已见；待1m执行/PIT/集中度验证+paper。详见 `retail-trend-lab-stage1-2026-12-29.md`。


> **2026-12-29 14:45 薄品种零成交历史全部补齐**：JR/PM/RI/WH 补2022-12-05~2025-12-04零成交2,894天×225根=651,150根（有量18天留空：JR4/WH14），并补全8/13部分日+500根、day早期kq.m→具体；派生重建；按mainmap补38条历史事件（总2092）；历史审计1786/1786/0 mismatch；链bad1仅a；近邻next=new1843/no1m248+1；内部缺口7品种79天=原61+JR4+WH14；verify --cross全过。见postfix §8.5。


> **2026-12-29 14:20 薄品种零成交历史1m补齐**：JR/PM/RI/WH 的2026-04/08换月日day vol/OI=0，属零成交；已补2025-12-05～2026-08-12全部166日/品种零成交1m（225根/日 flat前收、volume0，共149,400根，source=legacy），派生重建，补9条历史事件；总事件2058、历史审计1752/1752/0 mismatch、链审计bad1仅a、近邻next=new1809/no1m248+1、缺口仍5品种61天；verify --cross全过。更早JR4日/WH14日有量无1m不可合成，保留。见postfix §8.4。


> **2026-12-29 14:05 薄品种主连对齐**：JR/PM/RI/WH 2026-12-14按TQ mainmap应为*705（本地TQ1m标签滞后到12/15 14:58）；1m各399根共1,596根contract/series改*705，派生3m-4h重建，canonical新增4条12/14 09:25 roll事件（总2049/recent57）；近期1m/day vs map mismatch1596→0；`verify --cross`全过；链断4/2049=a+PM/RI/WH（其1m前历史事件缺失，未伪造）。见postfix §8.3。


> **2026-12-29 14:00 来源策略/同类路径审计**：历史<2026-12-10以TDX L8/L9+1m实际标签为准，>=2026-12-10新数据/换月走TQ mainmap；回测/扫描/warmup/roll.apply_contracts 全部经已修 apply_to_bars，无第二条TQ覆盖历史路径。canonical rebuild 增加历史1m审计（1740/1740匹配、0不一致、no_bar252；2045事件）并拒绝无preserve全量覆盖；repair_bar_contract_labels/repair_tq_recent 增加历史段apply护栏；测试35+16+6+108 passed，verify --cross全过。近期JR/PM/RI/WH 12-14 mainmap与TQ1m标签差已由canonical过滤、引擎保留bar标签。见postfix §8。


> **2026-12-29 13:15 回测合约贴标修复**：eb 2026-01-20错标（eb2603 vs行情eb2602）根因=TQ mainmap按交易日比TDX/canonical换月早一交易日，而回测执行层用TQ map覆盖了已有具体合约的bar。已修contract_chain.apply_to_bars（保留已有具体合约，mainmap只补连续/空标签）+单测35 passed；重启worker重跑Box，metrics逐项不变，仅eb开/平2条执行contract改回eb2602；OOS FAIL不变。见postfix文档§7/Q-19。


> **2026-12-29 12:30 追加**：RS 29个零成交内部缺口日（2022-12-06～2023-06-12）已补：按TQ零成交口径flat/volume=0 1m 6,525根、day contract改具体（rs307/rs311）、派生补建；备份bars-pre-rs-zero-rebuild-20261229-1230。零成交缺口29→0；内部缺口仍5品种、90→61天，全部有量（ss25/al16/pb13/sc4/RS3）；RS剩3个有量缺源日(2022-12-23/12-28/2023-01-04)。严格满足71,165/84,561；verify全过。见§3.12。


> **2026-12-29 12:10 换月可核对性审计**：现存1m自2022-12-05起全部有具体合约（22,861,780根，0根非具体），但并非每个品种从该日起有1m覆盖。roll_events 2,045条：2022-12-05后1,878条中 **1,788条next=new（可核对100%命中）、90条无1m可核对（89早于品种1m起点+1缺源）、0条不一致**；a链边界1条；此前warmup167条大多无1m。RS 2023-06-30已按6/29、6/30、7/3三次实际切换修正（事件2043→2045）。详见§3.11/Q-17。


> **2026-12-29 02:15 2026 数据/换月修复后复算**：原 OOS 两候选仍 FAIL——静态 Box net1 +18.71→+21.30万（PF1.053/DD52.72/4-10），auto Box +31.41→+33.87万（PF1.085/DD47.82/6-10）；另8候选臂+4品种池臂同窗 **12/12 全FAIL**。归因：数据≈0–5%、regime≈50–70%、策略/执行≈30–50%；非数据问题可修。详见 `postfix-2026-rerun-2026-12-29.md`、`regime-2026-diagnostics-2026-12-29.md`；原 OOS FAIL/不晋级/不调参不变。


> **2026-12-29 01:30 追加**：wr 2023-05-05 225根L已按人工裁决改wr2310；3笔无法对TQ1m，改用TQ日线OHLCV+TDX成交时点/量重建（14:20 2手、14:27 1手；O4452/H4455/L4443/C4455/V3/OI7；非tick实证），roll event从5/8提前到5/5。1m/派生L0，day L13，严格满足71,136/84,532，no1m13,396。见§3.10.2。


> **2026-12-29 01:05 追加**：零成交日已按TQ口径（上一有成交日收盘）重建203日/45,675根1m，day/series/派生同步，严格满足71,135/84,531，剩余no1m13,396。wr225根L根因：2023-05-05 TDX L8早盘无成交，4237为占位；尾盘成交2手4449+1手4450；TQ wr2310量3匹配但价格4452/4455/4443/4455不符，KQ.m映射仍wr2305；证据指向wr2310但不能由OHLCV严格确认，是否人工裁决见§3.10.2。


> **2026-12-29 00:30 追加**：零成交日根因=TDX L8直接省略该日、day回退取L9/kq.m（原始BBL8无2024-08-28记录，BBL9有flat178.45）——非结算规则差异；203行待按L8口径重建，未动。换月事件已按1m修正：46条shift+IF/IH/IM拆分+IC/PF/wr替换+补链18条，事件2021→2043；复核仅剩RS 1条不一致与a链边界1条；详见§3.9/Q-17。


> **2026-12-28 23:45 追加**：派生周期不自动恢复；60m/4h因桶时间戳前置偏移曾残留L(3,579/14,555)，已按交易日映射补齐，现派生L仅wr；无1m日派生态0行。零成交1m未合成（TDX day flat价≠前收，口径待定：按day flat或TQ前收）。换月事件复核：54条需修正/拆分（46 ts_shift_only、5 old_mismatch、3 new_contract_diff）+8条链不一致，roll_events未改，见 §3.8/Q-17。


> **2026-12-28 23:05 历史 day↔1m 一致性修复（Q-16）**：共修 **43,506 行**（43,493计划 + multi13；1m contract改约440万根、day重建43,506行/contract333/OI329、派生contract同步），严格满足 **70,932/84,531（83.9%）**；剩余 **13,599 全部无同日1m**（约13,300覆盖前无法核对、203零成交、45有量但1m源缺日）；multi13实为旧合约标签残留已修。roll_events未改；±2天有1m复核1711 next=new/54不一致(48旧+6其他)/256附近无1m（此前138为预热期误计）；verify_data --cross全过。详见day-contract-oi-enrichment-2026-12-28.md §3.7。


> 当前研究待办/阻塞只查 `docs/backlog.md §5`；研究纪律与已排除路线见 `docs/agents/quant.md`；当前方法论见 `docs/research/realistic-single-account-protocol.md`；现实试点见 `docs/research/s05r-single-account-pilot.md`；历史文档索引见 `docs/research/archive/README.md`。
> 本文与 `docs/research/*.md` 记录**研究假设、预注册、证据与结论**；不替代需求状态账本或功能契约。

## 当前口径（2026-12-24 起）
> **2026-12-28 日线 OI/合约补齐（最新）**：用户要求补缺失 OI 并把 L 系列日线尽量解析为具体合约。已执行 `enrich_day_contract_oi.py`（首次 18:46，备份 `backend/data/backups/day-pre-oi-enrich-20261228-1800`；二次 20:05 + 21:05 按 `main_contract_history` 主映射纠正）：day OI 8,168→**85,439/85,453（99.98%）**，补 **77,271 行**（首次 76,227 + 二次 1,044）；L 系列 16,914→**14**（仅首次改 16,900 行 contract；二次不再改具体合约）；剩余缺 OI **14 行**（全为 L 未解析：bb10/RS2/wr1/zn1），Q-14 EXEMPT。二次补齐的 1,044 行 OI 按主映射合约填、但本地 OHLCV 仍是 TDX 旧价；另 212 行既有 contract≠map、6 行既有 OI 与 TQ 差异，均未动。另：**17:13 maintenance integrity=FAIL（132 项）已查明并修复**：上一轮 11-12 手工修复脚本把 21 个 1m 文件 ts 写成字符串，tq_stream 09:01–15:15 连续 4,832 次 append 失败；已用 TQ 1m 修复 21 品种今日 1m/派生（19:31–19:33），verify 全过；并加 append_bars 自愈与 verify ts_dtype 门禁（Q-15 关闭）。详见 `incident-2026-12-28-1m-ts-dtype.md`。详见 `day-contract-oi-enrichment-2026-12-28.md`。

> **2026-12-28 验证与晋级 / 2026 最终 OOS（最新）**：用户授权 2026 最终 OOS 并决定将自动跟踪配额由 10 提至 40。预注册 `e579b2c` 后一次性执行：**静态 Box OOS FAIL（275轮/552笔，1跳 +18.71万/PF1.046/DD53.11%，4/10）**；**auto Box cap40 OOS FAIL（276轮/555笔，1跳 +31.41万/PF1.078/DD48.11%，6/10）**；均空头为负、去集中为负、Q2 大亏，**不晋级/不进实盘**。2026 OOS 已消耗，不得再用于调参/挑选。auto q10 主窗四臂全 FAIL，cap40 Box/S02c/S02ref 主窗 PASS（Box 随机 PASS、全窗 +168.13万探索性，S02c/S02ref 全窗/随机未跑；WM 淘汰）。OOS 期间暴露 2026-11-12 数据缺口（day 全缺、1m 21 品种缺；auto universe 20 日 DEGRADED），day 已用 TQ fallback 补 81 品种；21 活跃品种 1m/派生已从本地 TDX 原始 minline 补 4,800 根（仅插 11-12，历史恢复，verify 0 新问题），仅 5 个 NO_SOURCE 无源；Q-12 day 覆盖审计盲区已修（verify_data 历史 day 覆盖门禁，tests 180pass）。详见 `validation-promotion-review-2026-12-27.md`、`oos-2026-box-final-2026-12-28.md`。

> **2026-12-27 数据/换月残留接受决定**：106 条无法可靠归因 TDX 的 legacy 事件（IC32/RS11/bb15/rr35/wr10/PM/RI/WH各1）按用户决定接受为永久 `legacy_tq_unresolved` fallback，不再用现有数据继续猜换月；仅在新权威数据/修正 TDX 原始数据出现时重审。TDX-only 敏感性显示剔除 legacy 反而更好：PIT45 纯 TDX 子池=PIT42（主窗 +110.99万 10/10 PASS；全窗 +153.65万）；PIT40 全窗剔除 rr/wr 后 +79.57万（正式 +22.25万）；legacy 是拖累而非虚增。详见 `data-roll-residual-acceptance-2026-12-27.md`。


> **2026-12-27 最新换月/窗口前口径（active）**：canonical 已切至 `canonical-tdx-history-20261227b`（2021 条/86 品种）：窗口内 2022-12-05～2025-12-31 TDX 1259 + legacy tq_daily 106；窗口前 2022-06-10～2022-12-02 预热 TDX daily-only 164（仅保留最近 120 根 TDX L8/L9 日线；混用 kq.m 已删）；2026 前段 439；2026-12-10 起 TQ mainmap 53。受影响静态 PIT40/42/45/CUR50 主窗+全窗、auto 四臂主窗 cap40/uncapped 已重跑；详见 `prewindow-tdx-unification-rerun-2026-12-27.md`。旧窗口前 775 条事件、混用日线和旧全窗数字仅历史/不可比。维护 verify_data --future-only/--cross 0 新问题、rebuild --apply 成功、定向 128 tests passed。

> **2026-12-27 当前换月口径（TDX 历史 + 2026 近期 mainmap）**：历史 2022-12-05～2025-12-31 使用 **TDX 推断换月**（TDX raw 数据 + TQ 日线具体合约指纹推断 L8/L9 底层合约；default40 `tdx_l8_inferred` 674 + 其它历史 `tq_daily` 1479）；2026-01-01～2026-12-09 用同一套 TDX L8/L9 指纹推断（稳定子集 `tdx_l8_inferred` 439；default40 212；5 个无 TQ 日线品种跳过；74 条非 default40 L8 振荡剔除）；2026-12-10 起由 TQ `main_contract_history` 维护（`main_contract_schedule` 53）；canonical `canonical-tdx-history-20261227` 共 **2645 条**。2026-12-10 起才用 TQ mainmap（本地 TQ 1m 覆盖起点）；**2026-12-26 mainmap 全历史重验（1798 事件）因事件日新合约价格覆盖不足已作废，仅历史**；旧 raw5m 数字同样仅历史、不可比。 **重验结果**：Box 主窗 1跳 +120.80万/PF1.515/DD22.19%（10

> **2026 前段指纹推断与振荡剔除**：2026-01-01～12-09 用 TDX L8/L9 指纹推断（TDX 日线 OHLCV/volume 对 TQ 具体合约日线）；候选 513 条，其中非 default40 的 bb/fb/op/rr/wr 有 74 条 L8 底层振荡事件被剔除，canonical 采用稳定子集 439 条（default40 212、非 default40 227）；JR/LR/PM/RI/WH 无 TQ 具体合约日线跳过。旧 490 条 forward-fill（含 49 条 `kq.m@` 伪事件）已全部替换。

> **2026-12-27 全窗口补跑**：7 个原未跑全窗臂全部完成（PIT40 full 经沙箱 `RLIMIT_AS=9216`+10GiB 重试成功）；探索性无门槛：PIT42/CUR50/PIT45 1跳 +178.92/+165.45/+132.84万，WM +92.80、S02c +72.36、PIT40 +49.36、S02ref +8.32万；全窗 DD 30.5%～54.9%，仅风险披露；PIT42/45/CUR50 有 universe look-ahead；非 Box 随机对照仍未跑。详见 `full-window-reruns-2026-12-27.md`。

> **2026-12-27 自动跟踪品种池首次有效回测（rolling 引擎修复后）**：修正 rolling 回测 entry 用复权信号价、缺 priority batch 两处 bug 后，主窗 auto Box/S02c/S02ref 10/10 PASS（1跳 +116.33/+125.15/+126.81万，PF 1.455/1.405/1.414，DD 17.2%/16.2%/17.8%），auto WM 9/10（+65.04万，LONG -0.14万）；in-sample、member_limit40、full/随机/OOS 未做。详见 `rolling-universe-auto-backtest-audit-2026-12-27.md`。

> **2026-12-27 自动跟踪无成员上限对照**：临时 quota=200（>合格41，等价无上限；adjustment17/maxactive41），主窗 1跳 Box +99.93万/PF1.381/DD19.29/10项、WM +69.15万/PF1.224/DD18.80/9项（LONG −2.56万）、S02c +101.69万/PF1.317/DD16.23/10项、S02ref +103.35万/PF1.324/DD17.81/10项；相对 cap40：Box−16.40万、WM+4.11万、S02c−23.46万、S02ref−23.46万，无上限并非更好；in-sample，full/随机/OOS 未做。详见 audit §7。

> **2026-12-27 非 default40 历史 TDX 指纹补做（候选）**：窗口内 704 条 tq_daily（42 非 default40 品种）→ TDX 日线指纹 + 1m 首根验证，接受 34 品种 585 条（388 l8_1m +164 contract_1m +33 daily_only；1m 确认率 94.4%）；IC/RS/bb/rr/wr/PM/RI/WH 共 106 条无可靠 TDX 指纹保留 legacy；窗口前 775 条不动；候选 history tdx 674→1259、tq 704→106、总 2645→2632。**active canonical 未切换、未重跑**；详见 `nondefault-history-tdx-fingerprint-2026-12-27.md`。

> **（历史/已作废）2026-12-26 换月口径切换**：canonical 事实表已从 raw5m 标签重建切换为 TQ 主力映射 `main_contract_history` + 1m 首根（`canonical-mainmap-20261226`，覆盖 2022-12-05～2026-12-28、1798 条 `main_contract_schedule`；详见 Q-10）。这是有意的定义切换：旧 raw5m 口径的全部研究数字/基线（含下文 Box、S-02 等）与 `roll_source="raw_5m"` 协议均不可比，须按新 canonical 重跑并重新预注册；新结果出现前不得沿用旧数字作当前判据/OOS/基线。新 canonical 重验结果见 `canonical-mainmap-revalidation-2026-12-26.md`；旧 raw5m 数字全部仅历史、不可比。
> **（历史/已作废）2026-12-27 mainmap 重验结果**：`canonical-mainmap-revalidation-2026-12-26.md`（预注册+结果，in-sample/非OOS）——Box 主窗仍过 10/10+随机对照（1跳 +92.90万/PF1.336/DD22.47%/228回合），但较旧 -9.2%、统计不显著，全窗 DD39.72%/ag占60.1%/去集中+2.20万 → 仅“待独立验证的主窗候选”；**PIT40/PIT42 主窗转 FAIL**（DD25.34%，PIT42 月集中53.1%），PIT45/CUR50 FAIL；WM 主窗 FAIL、全窗明确失败（2跳负/DD72.85%/拒单317）；S-02c/S-02ref 主窗转 FAIL（PF1 1.150/DD28.77%）。PIT40 全窗两次资源失败（exit137/MemoryError），S02c 全窗取消、S02ref 全窗未跑；旧 raw5m 全部数字仅历史、不可比。
> **2026-12-27 复核暂停**：事件日新合约价格覆盖仅 799/1798（753 条无新合约 raw bar、196+50 条延后出现）；上条 mainmap 重验结果为“raw 主连近似”暂定结果，暂缓定稿；详见 `canonical-mainmap-revalidation-2026-12-26.md` §14。

> **2026-12-25 数据修复后更新**：旧段 2022-12-05～2024-10-24 已按 TDX L8 换月/标签/首根修复；
> 48 个首根日（default40 内 12 日）确认当前 TDX+TQ 免费源不可恢复、保留原值并披露（B-024 记 backlog EXEMPT；不写入 verify_data 豁免配置）。
> 主窗口仍 2024-11-11～2025-12-31；全修复窗口 2022-12-05～2025-12-31 可作探索性扩展。
> 预注册重验结论：**Box 通过主窗口全部门槛+随机对照且全窗口正向，为下一轮独立验证候选；
> S-02-causal 主窗口过但全窗口 FAIL（DD55.5%、拒单267）不晋级；WM 基线 DD29.73% 不过**。
> 全部 in-sample、非 OOS/非实盘就绪，2026 仍封存；详见
> `strategy-revalidation-post-repair-2026-12-25.md`。
>
> **2026-12-25 百分比/下注补充研究（Q-06 修复 v2 重测更新）**：v1 11 个百分比臂因 Q-06（risk=percent 时 BE/trail 仍用固定 22k）
> 的结论已被 v2 §7 取代；固定基线 v2 逐笔/权益/指标与 v1 完全一致。v2 主窗口通过原门槛的臂为
> `risk22_mfix`（1 跳 +93.77 万/PF1.385/DD21.91%）、`scale_025`（+14.20 万/PF1.247/DD8.58%）、
> `scale_05`（+58.76 万/PF1.374/DD15.89%），但均不全面优于固定基线（+102.36 万/PF1.431/DD20.62%）；
> 双百分比 2.2/20 1 跳 +174.97 万/PF1.490 但 DD29.47%>25%、拒单 41 不过；`scale_15` +239.01 万但
> DD36.31%/拒单 208 不过。全窗口条件扩展：`scale_05_full` 1 跳 +123.65 万/PF1.319/DD15.60%，
> 净收益低于固定基线全窗 +151.33 万但 PF/DD/Sharpe 更优（低回撤变体，非 OOS）；A1 full 弱于基线。
> 经验下注研究不变：Box 213 回合 R 的二元 Kelly 8.91%、经验 f*≈9.25% 风险/笔；i.i.d. bootstrap 全 Kelly
> 中位回撤 78.75%/ruin 13.76%，0.5×Kelly 49.65% 回撤，当前 2.2%≈0.24×Kelly 属保守；马丁格尔
> ruin 24.72%/DD81.7% 不建议。Q-06 已在 v2 修复并验证（v1 保留）；主候选仍固定 22k/200k Box，不替换。
> 详见 `box-percent-modes-and-betting-size-2026-12-25.md`（§6–§7）；仍 in-sample/非 OOS/非实盘就绪，2026 封存。
> **2026-12-25 PIT 品种池重建/选择偏差审计**：现行 default40 = RETAIL(NO_GATE) 按最近 20 日
> `close×volume×multiplier` 均值前 40；只用截至 as-of 的日线重建：2024-11-08 PIT40 与 current 重叠
> **37/40**（剔 PL/bz/ps；纳 pb/jd/cs；cs 23.30 亿 vs 下一名 fb 6.44 亿），2022-12-02 PIT40 仅重叠
> **33/40**（新增 CY,cs,fb,jd,pb,rr,wr；剔 PL,SH,ao,br,bz,ps,si）。主窗口 PIT Box 1 跳 **+84.70 万/
> PF1.336/DD23.05%/Sharpe1.92**（current +102.36 万/PF1.431/DD20.62%/2.20）：1 跳 **-17.2%**、0 跳 -13.0%、
> 2 跳 -23.5%，但**仍通过原 10 项全门槛**；全窗口 PIT(2022-12-02) 尝试因回测沙箱 exit=137 内存失败无报告，
> 全窗口 PIT 未定量。残余“当前注册库幸存者偏差/资格回填/静态冻结未滚动”见 Q-07；非 OOS。
> **2026-12-26 宽基 RETAIL 品种池/低流动性硬编码边界（主窗口探针）**：RETAIL 59（54 有日线，5 无）；
> 主窗口日均<1亿元仅 `RS,bb,rr,wr`，as-of 起点有效低流动仅 `rr,wr,bb`。主窗口 Box：current40 +102.36万/
> PF1.431/DD20.62%；PIT40 +84.70万/PF1.336/DD23.05%；**PIT42**（as-of 起点 RETAIL≥1亿：PIT40+fb+CY）
> **+87.42万/PF1.351/DD23.51%**，过10/10但较 current40 低14.6%、较 PIT40 仅+3.2%不稳；PIT45（连极低
> rr/wr/bb 纳入）+63.04万/PF1.250/**DD25.20%>25% FAIL**；CUR50（当前宽基+10，含8只未来上市）
> +78.83万/PF1.301/**DD29.26% FAIL**。结论：1亿元日均成交额硬边界有数据依据，排除极低流动性有益；
> 但扩池不提升 Box、硬编码不是收益增益；PIT42 ≠ OOS、不能直接当长期实盘名单。详见 `broad-retail-universe-probe-2026-12-26.md`。

用户已决定：旧 **4×2M 批次 / 8M 汇总 / 30 固定品种 / 分段窗口**方法论由**现实单账户**方法论取代。

- **账户/品种/板块**：单一账户初始 **100 万元**，一条共享权益曲线与共享保证金；品种池为行情中心默认活跃 **RETAIL 40 个**（HIGH 20 + MEDIUM 20）；market-center **同板块最多持有 1 个品种的仓位**（`sector_cap=1`）。
- **目标窗口**：连续 **2022-12-05～2025-12-31**，**包含 2024Q4**（不再是 held-out/sanity 段）；2026 不用于任何策略/绩效/OOS；换月审计脚本曾打印 2026 合约标签（未用于决策，后续审计须先截断）。
- **当前决策级主窗口**：**2024-11-11～2025-12-31**。原因：2024-10 下旬前的 5m/30m 多为 `l8` 伪连续合约，`validated` 换月事件与实际 raw 5m 合约切换存在大量错位（旧样本 7 笔同时间戳换月异常净 144.0 万元 = 旧 S-05 净收益的 49.24%；新连续窗口（validated 换月源）也复现 SH +12.14 万元假盈利）。因此 **2022-12-05～2024-11-11 前旧 l8 段暂不作现实判据，只作数据修复待办**（待修换月后再扩展，不得直接与当前窗口拼接）。详见 protocol §2。
- **执行口径**：历史 2022-12-05～2025-12-31 为 TDX 推断换月 + 2026-12-10 起 TQ mainmap（`canonical-tdx-history-20261227`；旧 mainmap 全历史/旧 raw-5m/`roll_source="raw_5m"` 仅历史、不可比）；S-05 日线过滤 + 30m W/M（主）/Box（描述）入场 + 5m MACD 柱衰减过滤；固定/百分比风险与保证金、待成交开仓预留槽位/板块；**当前基线为因果流动性优先级 `priority_mode=liquidity`（无 S7）**。2025 S7 三模式对照未显示改进：`veto_liquidity` net0 46.4 万/PF 1.216/DD 35.6%/Sharpe 1.22（1 跳 PF 1.129/净 29.33 万）、`s7_rank` net0 48.3 万/PF 1.226/DD 34.5%/Sharpe 1.28，均弱于 R2 静态基线（net0 69.4 万/PF 1.276/DD 26.6%/Sharpe 1.60）与 R3 因果流动性（net0 69.1 万/PF 1.274/DD 26.3%/Sharpe 1.61、1 跳 PF 1.184/净 49.15 万）；**S7 仅保留作探索性对照/未来独立预注册候选，不再是默认/推荐**；成本 0 跳为研究毛收益、**1 跳/边为主判读**、2 跳为压力，手续费与换月成本按引擎计入。 另补跑旧候选 S-05 Box（旧文档既有变体；因果流动性基线、固定 22k/200k、1M/40 默认、raw-5m、无 S7）：连续 2024-11-11～2025-12-31 0 跳净 +105.49 万/PF 1.479、1 跳 +86.38 万/PF 1.369、2 跳 +67.27 万/PF 1.271、最大回撤 18.85%、Sharpe 2.00；剔除最集中月与品种后 1 跳仍 +38.22 万，多空/H1/H2 均正。但这是同一数据上的单次补跑（未预注册、未在 Box 上重复资金/S7 对照），列为下一轮首要独立预注册候选，不是已验证 alpha/OOS。 旧候选新口径探索性重跑（S-01/S-02/S-03/S-03b/S-03c/S-04a，连续 2024-11-11～2025-12-31，机械适配40默认/同板块1/固定22k/200k/raw-5m/快照流动性priority，规则参数未改）：S-02 名义最强（1跳净+103.68万/PF1.316、2跳+79.52万/PF1.230、DD16.9%、Sharpe2.22；剔除集中月/品种后1跳仍+41.54万；多空/H1/H2均正）；S-01 0跳+112.80万但1跳+67.77万/2跳+22.75万，剔除集中月/品种后1跳-1.28万、H2为负；S-03/S-03b/S-03c/S-04a 均FAIL（0跳PF0.742/0.598/0.869/0.944，净-63.17/-57.72/-48.48/-16.03万）。S-02与Box并列下一轮独立预注册候选；这些是探索性补跑，不是预注册/OOS，旧结果仅历史。
- **证据边界**：S-05R 已多轮试点并已有 2025 与连续窗口结果，但均为**探索性、样本内（in-sample）、非 OOS**，不得称 OOS/实盘就绪；任何候选晋级需预注册门槛、成本后稳健性、集中度/方向/板块检查与独立验证（2026 需用户另行授权）。
- **旧口径结论**：旧 4×2M/8M、30 品种固定池、2022-12～2024-10 旧样本与 2025 分段数值**全部不再是当前判据、基线或门槛**；只在 `archive/` 作为数据事实/方法教训/规则来源保留，或由 Git 历史追溯。

## 术语：臂 / PIT / 策略记录

- **臂（arm）**：实验设计里的一个比较组；本库指同一 canonical、窗口、资金/成本/风控口径下的一重独立回测配置。**run** 是某一臂的一次具体执行（同一臂可重跑多次，如 PIT40 full 的 8GiB 失败 run 与 10GiB 成功 run）。
- **PIT = Point-In-Time（时点一致）品种池**：是构造品种池的方法/口径，不是入场 alpha 策略。
- **PIT40/PIT42/PIT45/CUR50 臂**在 ATS 里确实是**独立策略记录**（策略绑定品种列表），但复用了 S05R3/Box 的入场与风控模板，只替换 PIT 品种池/快照；研究上属于**品种池审计臂**，不是新的独立 alpha 策略，也不另计为“新发现策略”。
- **PIT40 main**（`stg-094718504d1f`，as-of 2024-11-08 PIT_MAIN，40 品种）与 **PIT40 full**（`stg-94988f1d3b7c`，as-of 2022-12-02 PIT_FULL，40 品种）是不同快照的两条策略记录，不是同一品种池；全窗对照不可直接当作“同品种集延长”。
- **WM / Box** 共用同一策略记录 `stg-a192b1d6f5dd`，仅 `entry_mode=wm` / `box` 不同；**S02c / S02ref** 是不同策略实现（因果版/参考版），不是品种池臂。
- PIT42/PIT45/CUR50 全窗的固定品种集为事后快照，覆盖 2022–2024 存在 universe look-ahead，仅探索性披露。

## 当前文档

| 文档 | 内容 |
|---|---|
| `canonical-tdx-history-revalidation-2026-12-27.md` | **换月历史恢复 TDX 推断后重验（2026-12-27）**：历史 2022-12-05～2025-12-31 用 TDX 推断（TDX raw + TQ 日线指纹；default40 `tdx_l8_inferred` 674 + 其它历史 `tq_daily` 1479），仅 2026-12-10 起 TQ mainmap（53）；2026 前段 TDX L8 指纹（439）；current canonical `canonical-tdx-history-20261227`（2645 条/86 品种；default40 主窗 272/272、全窗 615/615 有 bar 事件 contract 匹配）。Box 主窗 1跳 +120.80万/PF1.515/DD22.19%/Sharpe2.58（10/10 + 随机3seeds PASS）；全窗探索性 +152.50万/PF1.272/DD29.80%/去集中+79.16万；PIT40/PIT42/PIT45/CUR50/WM/S02c/S02ref 主窗均 10/10 PASS（分别 +92.64/+95.37/+75.26/+81.90/+83.75/+113.12/+114.83万，随机对照未跑、仅 Box 有）；mainmap 全历史与旧 raw5m 均仅历史。in-sample、非 OOS、2026 封存。 |
| `prewindow-tdx-unification-rerun-2026-12-27.md` | **窗口前 TDX 日线统一 + 非 default40 TDX 换月切换后重跑（2026-12-27，当前）**：canonical b 2021 条；窗口前仅留每品种最近 120 根 TDX L8/L9（7545 行，删除 95741 行混合/超龄日线，删除旧 775 条窗口前事件；TDX daily-only 预热 164 条）；未解决 106 条 legacy 保留。静态主窗 PIT40/42/45/CUR50 全 PASS 10/10（1跳 +96.05/+110.99/+94.54/+102.66 万，均改善）；全窗均走弱（+22.25/+153.65/+82.29/+145.32 万，仅探索性）；auto cap40/uncapped 共 8 次：Box 改善，WM 仍 9/10 FAIL（LONG 负），S02c/S02ref 略降但 PASS；default40 Box 主窗与新数据逐笔一致。维护 verify 0 新问题、rebuild 成功、128 tests passed。 |
| `data-roll-residual-acceptance-2026-12-27.md` | **数据/换月残留接受决定（2026-12-27）**：106 条 legacy（IC32、RS11、bb15、rr35、wr10、PM/RI/WH各1；占窗口内历史事件 7.77%）按用户决定接受为永久 `legacy_tq_unresolved` fallback，不再用现有数据猜换月；T1/T2/T3 分层与报告披露口径；TDX-only 敏感性：剔除 legacy 后 PIT45=PIT42（主窗 +110.99万 PASS、全窗 +153.65万）、PIT40 全窗 +79.57万（vs 正式含 legacy +22.25万），legacy 为拖累而非虚增。 |
| `validation-promotion-review-2026-12-27.md` | **验证与晋级评审 + 2026 OOS 结论（2026-12-28）**：静态 Box 主窗/随机/全窗逐笔复现；auto q10 四臂 FAIL → 用户决定 quota 40；cap40 Box/S02c/S02ref 主窗 PASS（Box 随机 PASS、全窗 +168.13万/PF1.289/DD31.98% 探索性；WM 淘汰；S02c/S02ref 全窗/随机未跑）；TDX-only 敏感性；**2026 OOS 两候选均 FAIL、不晋级**。 |
| `oos-2026-box-final-2026-12-28.md` | **2026 最终 OOS 结果（预注册 e579b2c）**：静态 Box 4/10 FAIL（+18.71万/PF1.046/DD53.11%）；auto Box cap40 6/10 FAIL（+31.41万/PF1.078/DD48.11%）；两者空头为负、去集中为负；2026 OOS 已消耗、不晋级；含 2026-11-12 数据缺口/修复披露。 |
| `open-roll-and-day-oi-audit-2026-12-28.md` | **2026-12-28 开盘换月检查 + Q-12 修复 + 日线 OI 方案**：今日 TQ 实时主力 86/86 同 12-25 映射，无换月事件；verify_data 新增历史 day 覆盖门禁（5 测试/180 测试通过）；日线 OI 覆盖 9.47%，TQ 具体合约可补但需 OI-only 分阶段；不建议全量 TQ 替换（Q-13）。 |
| `day-contract-oi-enrichment-2026-12-28.md` | **日线 OI 补齐与 L 系列合约解析（2026-12-28 18:46 首次 + 20:05/21:05 二次+主映射纠正）**：day OI 99.98%，补 77,271 行；L 16,914→14，contract 改 16,900 行（仅 L）；剩余 14 行 L 缺 OI（Q-14 EXEMPT）；记录 canonical=main_contract_history 与 roll_events 的区别、效率中间态纠正、1,044 行价格/OI 口径注意、备份/manifest；另记 maintenance integrity=FAIL（Q-15）。 |
| `incident-2026-12-28-1m-ts-dtype.md` | **2026-12-28 1m ts 字符串事故复盘（Q-15）**：08:30 手工修复脚本把 21 品种 1m 的 ts 写成 string→tq_stream 09:01 起 4,832 次 append 失败→当日 1m/派生缺失、maintenance integrity FAIL；19:31 TQ 修复 21 品种；append_bars 归一 ts + verify ts_dtype 门禁防复发；根因、证据与残留。 |
| `full-window-reruns-2026-12-27.md` | **TDX canonical 全窗口补跑与 PIT40 内存测试（2026-12-27）**：7 个原未跑全窗臂全部完成（PIT40 full 经 10GiB+RLIMIT_AS=9216 重试成功）；全窗探索性无门槛，7 臂 DD 30.5%～54.9%；PIT42/45/CUR50 存在 universe look-ahead；非 Box 随机对照未跑；含 PIT40 OOM 根因（RLIMIT_AS 6GiB）与实测内存峰值。 |
| `rolling-universe-auto-backtest-audit-2026-12-27.md` | **自动跟踪品种池策略回测审计与修复重跑（2026-12-27）**：首轮 auto Box/WM 巨亏暴露 rolling 回测 entry 复权价错配与 priority batch 缺失；修复后重跑 auto Box/WM/S02c/S02ref 主窗（RETAIL 20d≥20亿、member_limit40）：Box +116.33万/PF1.455/DD17.20% 10/10；WM +65.04万/9项（LONG 负）；S02c +125.15万/PF1.405/DD16.23% 10/10；S02ref +126.81万/PF1.414/DD17.81% 10/10；in-sample，full/随机/OOS 未做；另补无上限(member_limit=200>合格41)对照：Box +99.93/10项、WM+69.15/9项、S02c+101.69/10项、S02ref+103.35/10项，无上限并非更好。 |
| `nondefault-history-tdx-fingerprint-2026-12-27.md` | **非 default40 历史 TDX 指纹补做（候选，active 未切）**：窗口内 704 条 tq_daily（42品种）做 TDX 日线指纹+1m验证，接受34品种585条（1m确认94.4%）；IC/RS/bb/rr/wr/PM/RI/WH 共106条保留legacy；窗口前775条不动；候选 history tdx 1259、tq 106，总2632；active仍2645，未重跑受影响臂。 |
| `realistic-single-account-protocol.md` | **当前方法论权威（v1，2026-12-24）**：用户硬约束、40 RETAIL 与板块映射、raw-5m 换月修复、当前决策级主窗口 2024-11-11～2025-12-31、因果流动性优先级基线（S7 veto/rank 仅探索性对照）、固定与百分比风险/保证金、待成交预留、资金对照设计、报告与判读门槛 |
| `strategy-revalidation-post-repair-2026-12-25.md` | **2026-12-25 修复后策略重验（预注册+结果）**：B-024 不可恢复边界；主窗口/全修复窗口的 WM/Box/S-02-causal/S-02静态对照；随机对照；Box 晋级下一轮独立验证、S-02 主窗口候选但全窗口不稳 **（旧 raw5m 口径，数字已作废；新 canonical 结果见 `canonical-mainmap-revalidation-2026-12-26.md`）** |
| `canonical-mainmap-revalidation-2026-12-26.md` | **（历史/已作废：事件日新合约价格覆盖不足）换月 canonical 事实源切换后的策略重验（2026-12-26）**：Box 主窗仍过 10/10+随机对照（1 跳 +92.90万/PF1.336/DD22.47%/228 回合）；PIT40/PIT42 转 FAIL（DD25.34%，PIT42 月集中53.1%），PIT45/CUR50 仍 FAIL；WM 主窗 DD27.47% FAIL，S02c/S02ref 主窗转 FAIL（PF1 1.150/DD28.77%）；全窗 Box 0/1/2 仍正但 DD39.72%、ag 占60.1%、去集中仅+2.20万，WM 全窗明确失败（2跳负/DD72.85%/拒单317）；PIT 全窗两次 OOM/MemoryError 无报告；旧 raw5m 数字全部作废/仅历史，in-sample、非 OOS。 |
| `box-percent-modes-and-betting-size-2026-12-25.md` | **Box 百分比风险/保证金实测与正期望下注研究（v1 预注册+结果，v2 Q-06 修复重测 §7）**：v1 11 臂受 Q-06（percent 风险 BE/trail 固定 22k）污染；v2 固定基线逐笔/权益完全一致；v2 `risk22_mfix`/`scale_025`/`scale_05` 过主窗口门槛但不全面优于固定基线（主候选仍固定 22k/200k Box），双百分比/高杠杆 DD>25% 仍不过；scale_05 全窗口低回撤变体正向、A1 全窗弱于基线；Kelly f*≈9.25%、全 Kelly DD78.75%/ruin13.76%、马丁不建议；Q-06 已修复关闭；非 OOS **（旧 raw5m 口径，数字已作废；新 canonical 结果见 `canonical-mainmap-revalidation-2026-12-26.md`）** |
| `pit-universe-reconstruction-2026-12-25.md` | **PIT 时点品种池重建与 Box 品种池选择偏差审计（结果已追加）**：default40=RETAIL 20日均成交额前40；PIT 2024-11-08 与 current 重叠37/40（剔 PL/bz/ps，纳 pb/jd/cs），2022-12-02 仅33/40；主窗口 PIT Box 1跳 +84.70万/PF1.336/DD23.05%（current +102.36万/PF1.431/DD20.62%，-17.2%）但仍过原全门槛；全窗口 PIT exit137 OOM 无报告；残余注册库幸存者/滚动/退市未解（Q-07）；非 OOS **（旧 raw5m 口径，数字已作废；新 canonical 结果见 `canonical-mainmap-revalidation-2026-12-26.md`）** |
| `broad-retail-universe-probe-2026-12-26.md` | **宽基 RETAIL 品种池与低流动性硬编码边界研究（结果已追加）**：RETAIL 59（54有数据/5无）；<1亿主窗口仅 RS,bb,rr,wr；主窗口 Box：current40 1跳+102.36万/PF1.431/DD20.62%；PIT40 +84.70万/1.336/23.05%；PIT42（≥1亿，PIT40+fb+CY）+87.42万/1.351/23.51% 过10/10但低于current40 14.6%；PIT45（含rr/wr/bb）+63.04万/DD25.20% FAIL；CUR50（当前宽基，含8未来上市）+78.83万/DD29.26% FAIL；扩池不增益、硬编码需维护、非OOS **（旧 raw5m 口径，数字已作废；新 canonical 结果见 `canonical-mainmap-revalidation-2026-12-26.md`）** |
| `s05r-single-account-pilot.md` | **S-05R 现实单账户试点**：多轮试点/对照、2025 与连续窗口探索性结果、换月错位与旧 S-05 假盈利复核、S7 三模式对照（未改进；基线改因果流动性）、当前证据边界与下一步；不是 OOS |
| `b02-resting-entry-p2-adr.md` | B-02 P2 ADR（现行已落地能力）：扩展现有 `strategy_order_intents`；resting 字段/约束、TTL/撤单/换月/重启语义；P2a/P2b/P2c 已落地部分 |
| `archive/README.md` | 历史归档索引与保留理由、已删除日志清单、Git 取回方法、引用纪律 |

## 归档文档（历史参考；不作当前判据）

以下 9 篇已移至 `docs/research/archive/`，仅用于数据边界/方法教训/规则来源；不得把其中的旧 PF、收益、8M 汇总、30 品种覆盖或分段结论当作当前结果。

| 文档 | 仍可参考的内容 |
|---|---|
| `archive/2025-pdf-alignment-probe.md` | 2025 旧 30 品种基线、PDF 原文口径与 §10 收益拆解、成本/集中度/随机对照方法教训 |
| `archive/2022-2024-pdf-v2-robustness.md` | 旧样本冻结 v2 基线、换月补全与 roll 验证记录（30 品种历史口径） |
| `archive/structural-completions-plan.md` | B-01/B-02/warmup 等已落地能力边界与 B-03～B-06 限制（路线部分已被新口径取代） |
| `archive/s04-data-support.md` | **数据审计**：OI 全 null、无逐笔/L2/盘口；1m/5m/30m 覆盖限制（30 品种数字仅历史） |
| `archive/new-edge-sources-plan-2026-12-20.md` | **数据审计**：日线 2015+、换月事件 2020-10+、2021 前不可重建干净连续、无全期 OI/tick/L2/库存/宏观 |
| `archive/fixed-data-next-phase-plan-2026-12-21.md` | **数据审计**：86 品种覆盖、70 个旧窗口≥400 日、日线 OI 2019–2021 后空、无 tick/L2/完整期限结构 |
| `archive/strategy-search-synthesis-2026-12-20.md` | **方法教训**：共同失败模式、成本硬约束、统计/集中度/复现、旧样本过/2025 失败归因、B1 overlay 结论 |
| `archive/s02-day-volume-filter.md` | 当前 S-05R 沿用的日线 MA20/斜率/量能过滤冻结规则原文（旧样本/2025 结果不当前） |
| `archive/s05-day-30m-5m-momentum-decay.md` | 当前 S-05R 假设来源、S-05 旧样本规则与 §10 周期诊断（旧 30 品种/4×2M 结果不当前） |

**已从工作树删除（11 篇，Git 历史保留）**：`s01-2r-pressure-tp.md`、`s03-head-shoulders.md`、`s03b-symmetric-triangle.md`、`s03c-trendline-breakout.md`、`s04a-volume-profile-pullback.md`、`s06-execution-timeframe.md`、`s07-daily-time-series-momentum.md`、`s08-carry-roll-yield.md`、`s09-cross-sectional-momentum-volatility.md`、`s10-broad-portfolio-risk-budget.md`、`b1-risk-overlay-and-b-paths.md`。删除理由与取回命令见 `archive/README.md`。

## 新研究必须遵守

1. **先读**：`docs/agents/quant.md`、本索引、`realistic-single-account-protocol.md` 与 `archive/README.md`；先查 `docs/research/`、`archive/` 和 `git log`，确认不是重复已失败假设或旧口径重开。
2. **先预注册再跑**：把假设、规则（入场/出场/仓位/风控/成本/优先级）、样本窗口、对照、随机基准与判读门槛写入 `docs/research/<topic>.md` 的“预注册”节并先提交/留痕；结果后不得改门槛；参数不调网格。
3. **所有尝试都登记**：失败/放弃/数据或换月阻塞/基础设施失败都记录，并区分“策略 FAIL”与“数据/资源阻塞”；只报最好结果 = 选择偏差。
4. **证据分层**：原始 `runs/` 报告、trades、equity、策略脚本与行情体量大，不入库（按 `backend/data/acceptance/` 或研究环境留存）；入库的是预注册、假设/规则、全部尝试、聚合指标、统计/成本/集中度限制与结论。外部路径只作证据来源，项目知识必须回写本目录。
5. **当前窗口规则**：目标连续 2022-12-05～2025-12-31（含 2024Q4）；**当前决策级主窗口为 2024-11-11～2025-12-31**（2024-11-11 前旧 l8 段因换月/数据对齐未通过，只作数据修复待办，不作现实判据）；2024Q4 已纳入、不再写“2024Q4 只做 sanity/不读”；2026 未用于策略/绩效/OOS（审计脚本曾打印合约标签、未用于决策；严格零接触未做到，后续审计须先截断）；子段（2024Q4/2025/H1/H2）只作描述，不据此调参。
6. **状态与规则分离**：当前 OPEN/BLOCKED 只写 `docs/backlog.md §5`；历史/已排除路线写 `quant.md` 与 archive；旧 4×2M/30 品种/分段数值不得作为当前门槛、基线或实盘预期。
7. **单账户报告纪律**：必须报告 1M 单账户权益曲线、1 跳/边成本后 PF/净收益、回撤、保证金/拒单、最大并发、板块/月份/品种/方向集中度、多空与子段；不再用 4×2M/8M 汇总或旧 30 品种结果拼接比较。
8. **自动跟踪基础设施不等于研究结论**：`auto_turnover` 的配置/回测/实盘调度/监控（`docs/features/strategy-ir-and-runtime.md §16`）只是执行与名单维护能力，**未做 OOS/绩效验证**；任何滚动品种池/自动跟踪策略研究必须按本目录先预注册（假设、规则、窗口、门槛、对照、随机基准），不得把功能可用或静态宽基探针结果当作 OOS/实盘就绪，也不得用 2026 数据。
