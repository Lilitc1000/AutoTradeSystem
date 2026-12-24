# 研究文档归档（历史参考；不是当前方法论）

> 生效：2026-12-24。当前方法论见 `docs/research/realistic-single-account-protocol.md`；现实试点见 `docs/research/s05r-single-account-pilot.md`；当前待办/阻塞见 `docs/backlog.md §5`。
> 本目录只保留具有**数据审计事实 / 方法教训 / 当前规则来源**价值的旧文档；旧 **4×2M / 8M 汇总 / 30 固定品种 / 分段窗口**口径已废止，本目录内容**不用于当前判读、门槛、基线或实盘预期**，不得把旧 PF/收益/8M 汇总/30 品种覆盖数字当当前结果。

## 为什么保留这 9 篇

| 归档文档 | 保留理由（仍有效的部分） | 已失效/不再使用的部分 |
|---|---|---|
| `2025-pdf-alignment-probe.md` | 2025 旧基线、PDF 原文口径与 §10 收益拆解、成本/集中度/随机对照方法教训 | 旧 30 品种/5m/4×2M/8M 数值与旧样本划分 |
| `2022-2024-pdf-v2-robustness.md` | 换月补全与 roll 验证记录（旧 30 品种 857 条历史口径）、旧样本冻结 v2 复核对账 | 旧样本分段、8M 汇总、旧时间切分为当前判据 |
| `structural-completions-plan.md` | B-01 部分平仓、B-02 resting、warmup 等已落地能力边界与 B-03～B-06 限制 | S-01～S-04 旧路线与旧执行顺序（已由现实口径取代） |
| `s04-data-support.md` | **数据审计**：OI 全 null、无逐笔/L2/盘口、1m/5m/30m 覆盖限制，决定不能声称真实筹码/盘口择优/OI 过滤 | 30 品种具体覆盖数字；新 40 RETAIL 覆盖以当前 protocol/pilot 审计为准 |
| `new-edge-sources-plan-2026-12-20.md` | **数据审计**：日线 2015+、换月事件 2020-10+、2021 前不可重建干净连续、无全期 OI/tick/L2/库存/宏观 | 候选优先级、2021–2022 发现集/分段方案 |
| `fixed-data-next-phase-plan-2026-12-21.md` | **数据审计**：86 品种中 70 个旧窗口≥400 日、86 个有换月事件、日线 OI 2019–2021 后空、无 tick/L2/完整期限结构 | S-10 宽品种/停止线决策与旧因子路线 |
| `strategy-search-synthesis-2026-12-20.md` | **方法教训**：共同失败模式、成本硬约束、统计/集中度/复现、旧样本过/2025 失败归因、B1 overlay 结论 §21 | 旧 S-01～S-10 结果、旧决策菜单/停止线 |
| `s02-day-volume-filter.md` | 当前 S-05R 沿用的日线 MA20/斜率/量能过滤冻结规则原文 | 旧 30 品种 8 批/2025 16 批数值与旧分段结论 |
| `s05-day-30m-5m-momentum-decay.md` | 当前 S-05R 的假设来源、S-05 旧样本规则与 §10 周期诊断 | 旧 30 品种/4×2M 的 627 回合/PF 1.4019 等数值（不是 S-05R 当前结果） |

## 已从工作树删除（11 篇，Git 历史保留）

以下文档已被删除，不再保留工作副本；其结论摘要仍在 `strategy-search-synthesis-2026-12-20.md`、`docs/agents/quant.md` 与 Git 历史中：

| 删除文档 | 删除理由 |
|---|---|
| `s01-2r-pressure-tp.md` | S-01 2R 压力全仓止盈 FAIL；S-05R 不叠加该退出；旧运行日志 |
| `s03-head-shoulders.md` | S-03a H&S 形态代理 FAIL、已关闭 |
| `s03b-symmetric-triangle.md` | S-03b 旧样本仅探索性正向、2025-A 复现 FAIL；S-03 系列关闭 |
| `s03c-trendline-breakout.md` | S-03c 趋势线突破 FAIL；S-03 三类形态检验完毕 |
| `s04a-volume-profile-pullback.md` | S-04a 代理 FAIL；旧 30 品种尾段运行日志；数据审计保留在 `s04-data-support.md` |
| `s06-execution-timeframe.md` | 30m vs 5m 执行对照关闭；S-05R 继续 5m 执行；教训在 synthesis §10/quant |
| `s07-daily-time-series-momentum.md` | 旧 25 品种/2021–2022 分段 TSMOM 发现集 FAIL；旧因子路线不再复用 |
| `s08-carry-roll-yield.md` | 旧分段 carry/展期因子发现集 FAIL；同上 |
| `s09-cross-sectional-momentum-volatility.md` | 旧分段横截面动量/低波动发现集 FAIL；同上 |
| `s10-broad-portfolio-risk-budget.md` | 旧 60 品种组合/风险预算 FAIL；停止线已被用户新现实口径取代；结论见 synthesis §20/§21 |
| `b1-risk-overlay-and-b-paths.md` | 旧 60 品种 B1 overlay 实测与 B 路径菜单；数值口径过时；B1 只降风险不改 Sharpe 的结论保留在 synthesis §21/quant |

取回历史（只读，不恢复工作树）：

```bash
git log --all --diff-filter=D -- docs/research/<name>.md
git show <cleanup-commit>^:docs/research/<name>.md
# 或直接按提交查看：
git log --all --oneline -- docs/research/<name>.md
git show <commit>:docs/research/<name>.md
```

## 引用纪律与已知断链

- 本目录文档顶部均有“历史归档（2026-12-24）”横幅；引用时注明“历史口径/数据边界/方法教训”，不得作为当前预注册门槛、基线或结果。
- 8 篇归档文档正文仍保留约 **36 处**对已删除日志的历史引用/裸文件名（`strategy-search-synthesis` 21、`structural-completions-plan` 8、`fixed-data-next-phase-plan` 3、`new-edge-sources-plan`/`s02`/`s04-data-support`/`s05` 各 1；完整的 `docs/research/<已删除>.md` 路径已替换为“已删除，见 Git 历史”说明，仅余裸文件名与历史叙述）；这些旧引用不再维护，按 Git 历史理解。
- 当前研究应引用 `docs/research/realistic-single-account-protocol.md`、`docs/research/s05r-single-account-pilot.md` 与 `docs/research/archive/README.md`；旧数值只可出现在“历史/已排除路线”排雷说明中，且必须标明口径。
- 2024-11-11 前旧 l8 段、旧 4×2M/8M/30 品种/分段结果不作为当前判据；当前决策级主窗口为 2024-11-11～2025-12-31（含 2024Q4 的 11–12 月与 2025），2026 未用于策略/绩效（审计曾打印合约标签、未用于决策）。详见 protocol §2。