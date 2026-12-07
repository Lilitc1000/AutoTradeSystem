# G-01-F5 大组件拆分设计（StrategyDetailView / BacktestView）

> 只做设计，不改业务代码、不 commit。依据：`architecture.md §5`、`quality-baseline.md §7（F5 / QG-12/13/16 / §3.3）`、`frontend.md`。
> 本页闭环后由 product 沉淀永久教训并删除，git 历史保留。

## 0. 背景与目标（一句话）

在不改变任何路由、API、store、URL、页面行为与视觉的前提下，把两个超大视图按「纯函数 → composable → 子组件」拆成一组每个 ≤500 行的新文件，父视图退化为薄编排器，而不是按行数切模板。

## 1. 现状与 F4 前置（以工作区实测为准）

- `StrategyDetailView.vue` 已由 F4 从 `frontend/src/views/` 迁到 `frontend/src/features/strategy/StrategyDetailView.vue`（2810 行，工作区已 `git mv`，尚未提交）；路由已指向 `features/strategy`。
- `BacktestView.vue` 仍在 `frontend/src/features/backtest/BacktestView.vue`（2344 行），F4 目标为 `frontend/src/features/backtest/BacktestView.vue`（architecture §5 的 `backtest` feature）。
- 新文件一律落 feature 内 `components/`、`composables/`、`lib/`；跨 feature 只经 `index.ts`；`shared/` 不 import feature；feature 内部不照搬 DDD。
- 逻辑顺序：**F4 先**（确定路径、feature 出口、测试 import 指向）→ **F5 后**（在目标 feature 内拆分）。对两个超大文件存在机械性例外，见 §8 风险 R1，需主 agent 裁决。

## 2. 不变量（INV-F5，逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-F5-01 | **路由不变**：path/name/params/redirect 全不变，F5 不新增路由、不改 URL | `git diff --exit-code -- frontend/src/router.ts` 为 0 |
| INV-F5-02 | **API 契约不变**：调用的接口、参数、关键串行顺序不变（Backtest 详情 `run` 后再 `allSettled(report/trades/equity)`） | `git diff -- frontend/src/api` 为空；reviewer 核对加载编排 |
| INV-F5-03 | **store/账号语义不变**：账号事件监听、`tradeAccounts.load`、`rolls.ensure`、admin 门禁逻辑不动 | `git diff --exit-code -- frontend/src/stores` 为 0；E2E 账号切换 |
| INV-F5-04 | **页面行为不变**：tab 切换、启停、确认弹窗、日志取消、K 线定位、分页等行为与拆分前一致 | 受影响 Vitest + E2E 全绿 |
| INV-F5-05 | **测试锚点不变**：既有 `data-testid` 字面量只增不减 | 拆分前后收集字面量集合，缺失即失败（见 W-F5-06） |
| INV-F5-06 | **视觉不变**：CSS 随语义子树迁移；共享工具类改为根命名空间的 feature CSS（仿 `trading_desk.css`），不放大 `:deep` | ui 读 `ui_audit` PNG；reviewer 审样式 diff |
| INV-F5-07 | **只抽不改**：不改语义、不顺手修 bug（F-27/F-85/F-101 等在 F5 保持原状，发现即登记 backlog） | reviewer 审 diff；纯函数单测锁定旧输出 |
| INV-F5-08 | **并发控制不变**：epoch/seq/AbortController、`busy` 语义与归属保持等价 | 受影响竞态 Vitest（`backtest_strategy_race` 等） |
| INV-F5-09 | **子组件无副作用**：子组件只走 props/emits，不 import store/API（既有 AccountSwitcher 例外不复制） | reviewer + `rg` import 审查 |
| INV-F5-10 | **体量**：每个新文件 `< 500` 行（file_size 不产生「新增文件 WARN」）；被改父文件净减少 | `bash scripts/quality/ratchet.sh frontend --base <base>` |
| INV-F5-11 | **依赖方向**：composable 之间无环、无 feature 内部交叉 import；无裸 `fetch`、无新增重复类型 | `npm run quality`（madge/knip/lint）；`rg 'fetch\('` 计数不增 |
| INV-F5-12 | **类型与构建**：`vue-tsc -b` 退出 0，不引入 `any`/`as never` 绕过 | `bash scripts/agent/test.sh r2` |
| INV-F5-13 | **可独立验收**：每批单独成 commit，只含本批 diff，可独立开会话执行 | 批次矩阵 + commit 范围 |

## 3. 拆分清单（纯函数 / composable / 子组件）

> 原则：每个新文件是一个**语义单元**（版本列表、运行检查面板、交易明细表、新建弹窗…），不是「第 1300–1600 行」这种行号切分。子组件把对应模板 + 对应 scoped CSS 一起搬走；共享工具类下沉 feature CSS。

### 3.1 StrategyDetailView（父 → 薄编排器）

**纯函数（feature/strategy/lib，新增）**

| 目标文件 | 内容（从视图抽出） | 估行 |
|---|---|---|
| `lib/detail_form.ts` | `buildVersionPayload`（改为纯函数：输入 detail/version/params/risk/editor 状态，返回 `{ok,payload}` 或 `{ok:false,message,tab,riskError}`，副作用由调用方施加）、`buildDryRunDraft`、`validateSubscriptionRows`、`prefillSubscriptionRows`、`instancePlanOf`/`instanceSymbolsOf`/`instanceIntervalsOf` | ~220 |
| `lib/detail_display.ts` | `irRuleOf/irActions/irConditions/irTimeframes/irEvaluateOn/irExecution/irCooldown/actionLabels`、`kindLabel`、`statusType`、`runTagType`、`subscriptionsText`、`frozenRiskText`、`dryRunErrorScope`、`ownerText(item,{selfId,isAdmin})`、`fmtTime`（view 局部，不与 F2 合并语义） | ~220 |

**composable（feature/strategy/composables，新增；依赖通过参数注入回调，禁止相互 import 成环）**

| 目标文件 | 职责 | 估行 |
|---|---|---|
| `useStrategyDetailData.ts` | route→detail/instances、`versions/currentVersion/selected/kind/legacy/summary/running/riskEditable`、`load/refreshInstances/refreshDetailOnly/applyDetail/selectVersion`、`_detailSeq/_instancesSeq` | ~260 |
| `useStrategyDryRun.ts` | `report/errorText/hint`、`_dryRunEpoch/_controller`、`run(getPayload)`、`invalidate()`、`showFailure(e)`、verdict/sample computed；不自建 `busy`，接收注入 | ~150 |
| `useStrategyEditor.ts` | `editor/riskForm/paramFields/paramFormValues/paramErrors`、`loadEditor/setFieldValue/onRiskUpdate`、`getPayload/saveVersion`；依赖 `dryRun.invalidate/showFailure` | ~220 |
| `useStrategyInstances.ts` | 实例表单与订阅草稿、`submitInstance`、单实例 `start/requestStop`、日志加载/取消；停止确认经注入回调转交 confirm | ~230 |
| `useStrategyVersionActions.ts` | 统一确认弹窗状态与 `runConfirm`（switch/delete-version/delete-strategy/stop-instance/stop-all），注入各执行回调；保留失败明细保留弹窗语义 | ~170 |
| `useStrategyBacktestRuns.ts` | `backtestRuns/loading/error`、`loadBacktestRuns`（按 strategy_id 过滤）、`onEditorTab`、`openBacktest` | ~70 |

**子组件（feature/strategy/components，新增）**

| 目标文件 | 内容 | 估行 |
|---|---|---|
| `VersionListCard.vue` | 左「历史版本」卡（列表/高亮/预览/切换/删除/运行中提示） | ~180 |
| `StrategyEditorCard.vue` | 中卡外壳：头部、只读/运行/IR/CODE 提示、`n-tabs`、`formError` | ~170 |
| `StrategyRulesTab.vue` | 规则 tab（链路、规则卡、IR 条件/动作/状态表） | ~200 |
| `StrategyParamsTab.vue` | 参数表单 + 保存脚注 | ~90 |
| `StrategyCodeTab.vue` | CodeEditor + schema 只读列表 | ~120 |
| `StrategyMonitorTab.vue` | 实例监控行（启停/日志/换月联动/绑定/冻结风控） | ~230 |
| `StrategyBacktestTab.vue` | 该策略历史回测列表 | ~90 |
| `StrategyActionsCard.vue` | 右「操作」卡（检查/保存/启停全部/新建/删除/actionError） | ~180 |
| `StrategyRunCheckCard.vue` | 运行检查面板（层级/错误/动作/日志/取消/空态） | ~320 |
| `StrategyInstanceModal.vue` | 新建实例弹窗（版本、订阅、资金） | ~150 |
| `StrategyLogsModal.vue` | 运行日志弹窗（加载/取消/重试） | ~90 |
| `StrategyCodePreviewModal.vue` | 历史版本源码预览弹窗 | ~45 |
| `StrategyConfirmModal.vue` | 统一确认弹窗 | ~90 |

父 `StrategyDetailView.vue` 保留：页面头部/空态/布局、右侧三卡组合、各弹窗挂载、对 composable 的接线；目标 ≤500，若仍略超以「布局壳」为可接受余量并登记后续项。

### 3.2 BacktestView（父 → 薄编排器）

**纯函数（feature/backtest/lib，新增）**

| 目标文件 | 内容 | 估行 |
|---|---|---|
| `lib/cost_display.ts` | `costMissing/costValue/costMoneyText/brokerPerLotText/costPct/commissionModeLabel/slippageModeLabel/slippageSummary/costCalibrationText/costSourceText/costCalibrationTone/closeBucketLabel/feeDetailRows` | ~200 |
| `lib/trade_display.ts` | `offsetLabel/sideLabel/metricClass/fmtNum/statusType`（view 局部；F2 收敛时再评估与 `lib/format` 等价性，F5 不改输出） | ~80 |
| `lib/markers.ts` | `buildTradeMarkers({allTrades,rollEvents,bars,symbol,rollSourceLabel})`（纯函数，锁定多品种过滤 + bar 对齐 + 排序） | ~100 |
| `lib/selected_meta.ts` | `buildSelectedMeta(run,report)`（委托 `features/backtest/reportMeta` 与 scan 的 roll adjust） | ~80 |
| `lib/export.ts` | `buildReportExport(run,report,trades,equity)`、`buildTradesCsv(trades)` 返回 `{filename,content,type}`（DOM 下载留在 composable） | ~90 |

**composable（feature/backtest/composables，新增）**

| 目标文件 | 职责 | 估行 |
|---|---|---|
| `useBacktestList.ts` | runs/loading/scope/owner/adminUsers、`_runsQuery/refreshRuns/onScopeChange/onOwnerChange` | ~180 |
| `useBacktestEquityChart.ts` | echarts 初始化/主题重绘/resize/dispose（脱离视图 DOM 逻辑） | ~130 |
| `useBacktestDetail.ts` | run/report/allTrades/equity/bars/tab/成交分页、`loadDetail/loadTradePage/clearDetail/onTabChange/loadChart/locateTimelineEvent/openTradeOnChart`、各 seq | ~330 |
| `useBacktestCreate.ts` | 新建表单、strategies/instruments/liquidity、版本/参数校验、`submitCreate`、`_strategyDetailSeq` | ~320 |
| `useBacktestCompare.ts` | `compareIds/openCompare/compareRows` | ~80 |

**子组件（feature/backtest/components，新增）**

| 目标文件 | 内容 | 估行 |
|---|---|---|
| `BacktestRunList.vue` | 左任务列表卡（admin scope/owner、行、取消、compare 勾选） | ~150 |
| `BacktestDetailHeader.vue` | 详情头 + 状态/换月提示 + 主指标条 + report-meta + 6 指标卡 | ~230 |
| `BacktestCostBlock.vue` | 成本折叠块（profile/费用/校准） | ~150 |
| `BacktestEquityChart.vue` | 权益曲线容器（接收 equity，内部用 `useBacktestEquityChart`） | ~70 |
| `BacktestTradesTable.vue` | 交易明细表（fee 展开、分页、行点击定位） | ~180 |
| `BacktestChartTab.vue` | K 线买卖点 tab（品种/周期选择、KLineChart、提示/图例） | ~140 |
| `BacktestRollEvents.vue` | 换月事件折叠表 | ~60 |
| `BacktestCreateModal.vue` | 新建回测弹窗（策略/版本/品种树/日期/资金/风控/参数） | ~300 |
| `BacktestParamFields.vue` | 新建弹窗的参数表单子块（降 `BacktestCreateModal` 体量） | ~90 |
| `BacktestCompareModal.vue` | 回测对比弹窗 | ~70 |
| `BacktestCancelModal.vue` | 取消任务确认弹窗 | ~45 |

已有 `features/backtest/{ScanModal,api,reportMeta,scan,index}.ts` 复用不动；`components/BacktestTimeline.vue`、`KLineChart.vue` 仍按现状引用。

## 4. 影响面与改动顺序

1. 纯函数抽取（不改模板/CSS）：新增 feature `lib/*` + 单测，父视图调用点替换。
2. composable 抽取：父 `script setup` 改为组合调用；保持导出 ref/方法名与模板对齐，减少模板 diff。
3. 子组件抽取：按语义单元搬模板并搬对应 scoped CSS；共享工具类进 feature CSS。
4. 父视图收口：删已迁代码、清理无用 import；确认无新旧并行（INV-ARCH-04）。
5. 测试：保持既有测试 import 路径（F4 后路径）不变；为纯函数/关键 composable 增单测。

**样式落位规则**：新增 `features/strategy/strategy_detail.css` 与 `features/backtest/backtest.css`，以 `.strategy-detail` / `.backtest` 为根命名空间承载跨子组件的工具类（`.section-label/.section-hint/.chart-note/.alert-row/.page-alert/.num` 等），父视图 import；子组件只保留自身专属 scoped 样式。避免把 scoped 类留在父层导致子组件命中不到。

## 5. 失败路径（fail-closed，禁止静默降级）

- 纯函数签名不兼容或输出漂移 → `vue-tsc`/单测失败即阻断；只回退本批，不放宽为 `any`/`as never`。
- 子组件漏传 prop / 丢 emit → 行为漂移：受影响 Vitest/E2E 失败即阻断，回退本批。
- CSS 迁移造成视觉变化 → `ui_audit` 截图或 ui 目检不通过即阻断，不靠 `:deep` 或全局提升掩盖。
- composable 出现依赖环 → 停止本批，回到设计层重划依赖，不在实现里用 `setTimeout`/动态 import 解环。
- API 调用顺序被并行化（如详情 `run` 与 report 并发）→ 竞态测试失败即阻断。
- 新文件 `≥500` 行或父文件净增 → `ratchet.sh` 失败即拆分，不写 file_size 例外。
- E2E 因组件边界出现偶发 → 视为阻断，不加任意 `waitForTimeout` 掩盖。
- 发现既有 bug → 登记 `docs/backlog.md`，F5 不顺手修复（INV-F5-07）。

## 6. 批次执行矩阵

> 每批硬约束流程（所有批次统一）：实现前 1 页本批设计 → 只改本批范围 → 受影响测试 + 回归一次 → reviewer 只审本批 diff → 最多 2 轮修复 → 证据落盘 → 知识回写。每批独立成 commit、可独立开会话执行。

| 批次 | 范围 | 依赖 | 必须守住 | 交付物 | 独立验收 |
|---|---|---|---|---|---|
| **F5-A1** StrategyDetail 纯函数 | `lib/detail_form.ts`、`lib/detail_display.ts` + 调用点替换 + 单测 | F4 完成策略 feature 路径 | INV-05/07/10/11/12 | 2 个 lib + 新单测；父脚本净减 | W-F5-01、02、03、10、11 |
| **F5-A2** StrategyDetail composables | 6 个 composable，父脚本接线 | A1 | INV-04/08/11/12 | composables + 父脚本收敛 | W-F5-01、02、03、12 |
| **F5-A3** StrategyDetail 子组件 + 父瘦身 | 13 个子组件、feature CSS、删旧代码 | A2 | INV-05/06/09/10 | 子组件 + 父 ≤500 | W-F5-04、05、06、07、08 |
| **F5-B1** Backtest 纯函数 + 权益 composable | 5 个 lib + `useBacktestEquityChart` + 单测 | F4 完成 backtest feature 路径 | INV-02/05/10/11/12 | lib + 单测；父脚本净减 | W-F5-01、02、03、10、11 |
| **F5-B2** Backtest 展示子组件 | 列表/详情头/成本/权益/换月/对比/取消 | B1 | INV-04/05/06/09 | 7 个子组件 | W-F5-04、06、07、09 |
| **F5-B3** Backtest 交互子组件 + 父瘦身 | 交易表/图表/新建弹窗 + 3 个 composable + 父收口 | B2 | INV-02/04/05/06/09/10 | 子组件 + composables + 父 ≤500 | W-F5-04、05、06、07、08 |

默认 A1→A2→A3→B1→B2→B3 顺序执行；A 全部完成后才开 B。若 review 容量允许，A1+A2 可合并为一个 commit，但不得跨 A/B。

## 7. 验收标准（供 test 消费；命令在仓库根或 frontend 下执行）

- **W-F5-01 类型**：`cd frontend && npx vue-tsc -b` 退出 0。（等价 `bash scripts/agent/test.sh r2`）
- **W-F5-02 路由/契约不变**：`git diff --exit-code -- frontend/src/router.ts frontend/src/api frontend/src/stores` 为 0；F5 全批次不得触碰这三处。
- **W-F5-03 纯函数单测**：`cd frontend && npx vitest run tests/strategy_detail_form.spec.ts tests/strategy_detail_display.spec.ts tests/backtest_cost_display.spec.ts tests/backtest_markers.spec.ts tests/backtest_export.spec.ts` 全绿（新 spec 按模块命名，禁止批次号前缀）。
- **W-F5-04 受影响 Vitest**：`cd frontend && npx vitest run tests/strategy_detail.spec.ts tests/strategy_labels_view.spec.ts tests/strategy_ir.spec.ts tests/strategy_display.spec.ts tests/strategies_double_submit.spec.ts tests/condition_tree_editor.spec.ts tests/instance_monitor_events.spec.ts tests/backtest_routes.spec.ts tests/backtest_trade_markers.spec.ts tests/backtest_timeline.spec.ts tests/backtest_date_range.spec.ts tests/backtest_default_strategy.spec.ts tests/backtest_roll_adjust.spec.ts tests/backtest_scan.spec.ts tests/backtest_strategy_race.spec.ts tests/report_meta.spec.ts` 全绿。
- **W-F5-05 受影响 E2E**：`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/strategies.spec.ts tests/e2e/strategies-risk.spec.ts tests/e2e/strategies_submit_guard.spec.ts tests/e2e/strategies_ui_management.spec.ts tests/e2e/strategy_editor.spec.ts tests/e2e/strategy_editor_dry_run.spec.ts tests/e2e/strategy_ir_detail.spec.ts`；Backtest 批追加 `tests/e2e/backtest.spec.ts backtest_cost.spec.ts backtest_multitimeframe_scan.spec.ts backtest_scan_permission.spec.ts backtest_settlement.spec.ts backtest_strategy_switch.spec.ts`；全绿（0 failed）。
- **W-F5-06 测试锚点**：批次前后各自 `rg -o 'data-testid="[^"]+"' frontend/src/features/strategy frontend/src/features/backtest | sort -u`，用 `comm` 比对；既有字面量缺失即失败（允许新增）。
- **W-F5-07 体量 ratchet**：`bash scripts/quality/ratchet.sh frontend --base "$(git merge-base HEAD origin/main)"` 退出 0；输出不得出现「新增文件 … WARN」（即每个新文件 <500 行），父文件净减少。
- **W-F5-08 去重/死代码/依赖**：`cd frontend && npm run duplication` 不高于基线；`npm run quality`（madge 无环、knip 无新增未用导出/文件、lint 通过）退出 0；工具缺失按 quality-baseline §6 失败，不得「跳过并当通过」。
- **W-F5-09 无裸 fetch**：`rg 'fetch\(' frontend/src --glob '!api/client.ts'` 计数不高于 F5 前基线；新增文件 0。
- **W-F5-10 视觉**：`bash scripts/test/ui_audit.sh g01f5-strategy-detail` 与 `bash scripts/test/ui_audit.sh g01f5-backtest` 产真实 Chromium PNG；ui 逐项核对三栏布局、弹窗宽度（`var(--modal-w-*)`）、响应式断点、表格/成本块，确认无变化后签收。
- **W-F5-11 子组件纯净**：reviewer 审查新增 `components/*.vue` 不含 store/API import（既有例外除外）；`rg "stores/|api/" features/strategy/components features/backtest/components` 只允许 `components/` 内对 api 类型 import（如有）。
- **W-F5-12 composable 无环**：`cd frontend && npx madge --circular src/features/strategy src/features/backtest` 输出无新增环。
- **W-F5-13 每批回归一次**：实现批跑受影响集；批次收口由 test 跑 `bash scripts/agent/test.sh r0f` 一次，判据 `0 failed, 0 error`（不双跑 R1+R0）。
- **W-F5-14 无新旧并行**：被拆分后父视图不再保留旧内联实现与死 import；`knip` 无新增未用导出。

## 8. 依赖顺序、风险与冲突

**顺序**：F4（feature 迁移/出口/测试 import）先提交 → F5 六个子批在 feature 内执行。F5 不负责 feature 迁移本身。

- **R1（阻塞级，需裁决）file_size 与 rename 冲突**：`file_size.py` 用 `git diff --no-renames`，把 F4 的纯 rename 视为「新增 2810 行文件 ≥ fail 800」而 FAIL；且 `_validate_not_worse` 拒绝把 ≥fail 的新路径写入 baseline。因此 **F4 若单独提交两个超大文件的纯 rename，frontend ratchet 必失败**。两条出路：
  - 方案 A（推荐）：对这两个文件先拆分（F5）再把小后的父文件迁入 feature；即机械顺序「拆→迁」，逻辑依赖仍是 F4 先定路径。代价：F4/F5 提交边界需重排。
  - 方案 B：F4 将 rename 与「降到 <800」的同文件拆分合并在一个 commit（等价于 A 的合并提交）。
  - 方案 C：由主 agent/用户批准 architect 例外并改 `file_size.py` 支持 rename 识别；属工具变更，不在 F5 范围。
  - 未裁决前，F5 设计可执行，但 F4 的落地顺序需按 A/B 调整。
- **R2 CSS 作用域**：子组件无法命中父 scoped 工具类；用根命名空间 feature CSS 解决（仿 `trading_desk.css`），但需确认类名不泄漏到其它页面，ui 必检。
- **R3 composable 环**：dry-run 与 editor 易互相依赖；设计为 dry-run 只暴露 `run(getPayload)/invalidate/showFailure`，editor 依赖 dry-run，父层接线，禁止反向。
- **R4 echarts 生命周期**：权益图迁入子组件/composable 后，主题 watch、resize 监听、`dispose` 必须随组件卸载执行，避免内存泄漏与旧实例复用。
- **R5 props/emits 漂移**：子组件边界重命名事件或改变默认值会改变行为；以受影响测试与 testid 锚定。
- **R6 并行编辑冲突**：F4 与 F5 改同一文件会冲突；要求 F4 先提交，F5 再开分支/会话。

## 9. 待确认问题

1. R1 的 F4/F5 落地顺序选 A/B/C 哪一个？（阻塞 F4 提交）
2. 父视图是否必须压到 <500（离开 file_size WARN 列表），还是仅要求新文件 <500、父文件净减少？本设计按后者硬门禁、前者为质量目标。
3. StrategyDetail 现有 `fmtTime`、Backtest 现有 `fmtNum/metricClass` 与 F2 格式化收敛的边界：F5 先作为 view 局部纯函数是否可接受（本设计：可接受，不改输出）？
4. feature 内 `lib/` 与 `composables/` 目录命名是否按本设计采用（architecture §5 允许 feature 内 `lib`）？`trading_desk.css` 式 feature CSS 是否可作为先例复用？
5. `ui_audit` 是否已有这两个页面的历史截图基线；若无，视觉验收以 ui 目检签收为准。

## 10. 非目标（明确不做）

- 不改路由/URL/路由名/侧栏入口；不做旧路由重定向。
- 不改 API 封装或重复 `req()`（F1 范围）；不改格式化函数收敛（F2）；不改测试 helper（F3）。
- 不修已知 bug（F-27/F-85/F-101 等）；不新增 store；不迁其它 views；不改 SSE/K 线窗口/实时合并逻辑。
- 不改视觉设计、不引入新 UI 库/新依赖、不删既有 `data-testid`。
- 不用「挪到 tests/」「注释掉」「加 file_size 例外」规避体量规则。

## 11. 建议第一刀

**F5-A1：先抽 StrategyDetail 的纯函数**——新建 `features/strategy/lib/detail_form.ts`（`buildVersionPayload` 纯化 + `buildDryRunDraft` + 订阅校验/预填 + 实例 PLAN 派生）与 `lib/detail_display.ts`（IR/状态/标签/冻结风控/归属等展示函数），父视图只做薄包装调用，并补 `tests/strategy_detail_form.spec.ts`、`tests/strategy_detail_display.spec.ts`。
理由：纯函数无模板/CSS/路由风险，收益最大、最易独立验收，直接为后续 composable/子组件提供稳定契约，且先验证「纯函数返回 `{ok:false,message,tab}`、副作用留给调用方」这一关键边界不改变行为。
