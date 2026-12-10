# IR 参数扫描（S10）需求基线

> 状态：**VERIFIED_DONE（2026-12-10）**。S10 代码已落地并有真实浏览器 + 真实后端 IR E2E 覆盖，本文描述 `/api/backtest/scan` 对 IR 策略版本的当前行为。
> 需求编号：**未改 `docs/features/requirements/current.md` 冻结版本号/冻结统计口径**；本批由 `current.md §0.4` 的 2026-12-10 S10 delta 记录叶子 **R-11.9.1（扫描支持 IR 参数网格）**，不改历史矩阵。
> 相关事实源：`docs/features/backtest.md`（`/scan` 现状）、`docs/features/strategy-ir-and-runtime.md`（IR/`params_schema` 现状）、代码 `application/strategy/backtest/{scan,scan_ir,ir_backtest}.py`、`router/backtest.py`、`processes/backtest_scan_consumer.py`。

## 1. 背景

- `/scan` 已改为 **API 只投递、`backtest_worker` 执行**；CODE 候选在 worker 内 bwrap 沙箱执行，`api_dashboard` 无 SYS_ADMIN。
- 新建回测/扫描统一取策略 `current_version`，不选历史版本；`LEGACY`/`NULL` 版本不可扫描。
- IR 已是可回测、可创建实例的主路径，用户需要从同一入口做 IR 参数寻优。
- IR 回测由 `IrBacktestEngine` 原生执行，**不需要 bwrap**；IR 的 universe/timeframes 在 PLAN 中冻结（INV-PLAN-03）。

## 2. 目标与非目标

**目标**

- G1：策略最新版本为 `IR` 且 `runnable` 时，`/scan` 可执行参数网格扫描。
- G2：扫描参数与网格来自该 IR 版本 `params_schema`；候选 = **参数组合**（IR 的品种/周期由 PLAN 冻结，不作为扫描维度）。
- G3：响应结构、排序、上限、失败列表、错误语义与 CODE 扫描保持一致（前端同一结果区）。
- G4：扫描仍为同步 HTTP；API 只预检/投递，候选在 `backtest_worker` 执行；**API 进程不执行用户代码、无 SYS_ADMIN**。
- G5：`LEGACY` 版本仍被拒；CODE 扫描行为不回退。

**非目标**

- N1 不扫规则结构/条件树/状态机/动作定义（不生成新 IR）。
- N2 不做「信号周期 × 执行周期」组合扫描；IR 的周期与品种以 PLAN 冻结快照为准，不提供覆盖。
- N3 第一期不扫 `number`(float)/`bool`/`string`/`enum` 参数（见决策 D1/D2）。
- N4 不做自动调参、遗传算法、多目标优化、滚动优化。
- N5 不把扫描任务化、不落库、不进配额、不新增进度条/任务 ID。
- N6 不修改 IR 回测/实盘执行语义、不新增复权能力。
- N7 不新增 DB 表/迁移/审计表；不新增独立扫描 worker/队列。

## 3. 用户可见行为（当前确定口径）

1. **入口**：沿用回测任务详情页「参数扫描」按钮。条件 = 该策略最新版本 `kind∈{IR,CODE}` 且 `runnable` 且存在已完成报告；`LEGACY`/不可运行版本不出现。非 admin 不渲染，后端仍 403。IR 策略与 CODE 一样需先有一次成功回测才能从该任务进入扫描。
2. **表单**：字段来自**当前 IR 版本** `params_schema`；基础参数取版本 `params`/schema default。品种、信号周期、执行周期对 IR 只读展示（来自 PLAN），不提供编辑；**不展示规则摘要**。
3. **无可扫描参数**：最新 IR 版本没有任何 `type=int` 字段时，前端禁用「开始扫描」并提示「该策略暂无可扫描的整数参数」；后端同样拒绝（422 `SCAN_NO_SCANNABLE_PARAMS`），不得返回空结果。
4. **网格与上限**：**int-only**；网格字段 ≤2、单字段值 ≤20、候选 ≤100；值按 schema `min`/`max` 校验，越界前端阻断、后端 422。
5. **候选与结果**：一个候选 = 一组参数覆盖，**候选数 = 网格组合数（不乘信号周期）**；结果行含 `candidate_index`/`signal_interval`（取 PLAN 最短评估周期，仅展示）/`execution_interval`（取 PLAN）/`params`/`total_return_pct`/`max_drawdown_pct`/`sharpe`/`round_trips`；排序与 CODE 相同。响应含 `strategy_id`/`strategy_version`（**实际值**）/`candidate_count`/`evaluated_count`/`partial`/`results[]`/`failures[]`/`grid`。
6. **候选失败**：单候选异常进 `failures[]` 且 `partial=true`，不丢整批；0 成功返回 422 `SCAN_ALL_CANDIDATES_FAILED`（携带 failures）。
7. **同步/超时/取消**：与 CODE 相同——同步等待；API 等待超时 504 `SCAN_TIMEOUT`、worker 缺失 503 `SCAN_UNAVAILABLE`、队列满 429 `SCAN_BUSY`、请求过大 413 `SCAN_TOO_LARGE`；前端「取消」只停止等待，不保证后端停止。
8. **不复权**：IR 回测实际口径固定 `roll_adjust=none`（配对 IR 报告标 `roll_adjust_applicable=false`）。IR 扫描不暴露复权选项，**扫描响应与 CODE 同结构、不新增复权字段**，结果不得声称已按 ratio/difference 复权。
9. **PLAN 冻结**：请求携带的 `symbols`/`signal_intervals`/`execution_interval` 仅作一致性校验；与 PLAN 不一致直接 422 `SCAN_PLAN_MISMATCH`，不静默改写。网格字段被任一 `rule.params` 覆盖时 422 `SCAN_PARAM_SHADOWED`，避免假扫描。
10. **错误码**：`SCAN_NO_SCANNABLE_PARAMS`（无可扫整数参数，422）、`SCAN_PLAN_MISMATCH`（品种/周期与 PLAN 不一致，422）、`SCAN_PARAM_SHADOWED`（规则级覆盖网格字段，422）；`LEGACY` 继续 `LEGACY_BACKTEST_READONLY`（422）。正常 IR 路径不再返回“IR 不支持扫描”的专用错误。
11. **无副作用**：扫描不建 `BacktestRun`、不写 DB/ownership/审计、**不占每日回测配额**；同一请求可安全重试。

## 4. 产品决策

| 编号 | 决策 | 理由 |
|---|---|---|
| D1 | 第一期 **int-only**：只扫 `type=int` 字段 | 与 CODE 扫描同一套解析/校验/前端组件，最小实现、无浮点网格精度歧义 |
| D2 | `number`(float)/`bool`/`string`/`enum` 参数**不参与扫描**，表单标「不可扫描」 | 避免第一期引入浮点步长/相等比较 |
| D3 | IR **不适用 `roll_adjust`**：扫描不暴露、响应不新增复权字段、结果不宣称复权 | IR 引擎固定 `roll_adjust=none`，IDE 与回测同源 |
| D4 | IR 的品种/周期以 **PLAN 冻结快照**为准，请求不一致 **422 fail-closed** | 遵守 INV-PLAN-03；避免扫描悄悄改变策略语义 |
| D5 | 扫描对象固定 `current_version`，不提供历史版本选择 | 与新建回测一致（用户既定口径） |
| D6 | 复用现有扫描队列/协议/超时配置，IR 与 CODE 由请求内 `strategy_kind` 分流 | 不新增进程/队列/配置面 |
| D7 | 权限、配额、无副作用、失败即用户重试，全部沿用 CODE 扫描 | 保持一个入口一套语义 |
| D8 | 入口固定任务详情页（需先有一次成功回测），不新增策略详情页无报告入口 | 与 CODE 一致，避免无报告的扫描入口 |
| D9 | 不展示规则级扫描摘要，只展示 PLAN 派生的只读周期/品种 | 规则级扫描属非目标 |
| D10 | 响应 `strategy_id`/`strategy_version` 返回实际策略版本值 | 前端/对拍可识别扫描对象 |

## 5. 验收标准（可执行，已验收口径）

> 最新验收（2026-12-10，VERIFIED_DONE）：后端定向 **115 passed**（含 `tests/application/test_scan_ir.py` 真实 `IrBacktestEngine` 候选执行）、前端单测 **48 passed**、真实浏览器 + 真实后端 IR E2E `frontend/tests/e2e/backtest_ir_scan.spec.ts` **1 passed**（真实 IR 策略 `e2e-ir-detail` → 真实 IR 回测任务 → 页面扫描 → 真实 `/api/backtest/scan` 200，结果 `15m → 3m` / `lookback=5` / 308 笔 / `partial=false`），另有既有回测相关 E2E **5 passed**（含 `backtest_scan_permission.spec.ts` 3 条）。门禁：`r0f` **4372 passed**、前端 **110 files / 1149 tests**、质量四项全通过。证据落 `backend/data/acceptance/20261210/s10/e2e-real/`（`e2e-run.log` + 3 张截图，gitignored）。
>
> 复跑命令：`bash scripts/test/run_e2e.sh tests/e2e/backtest_ir_scan.spec.ts`（隔离栈真实后端 + 真实浏览器；seed 见 `backend/scripts/seed/seed_e2e_strategy_ir.py`）。

| 编号 | 验收项 | 命令 / 操作路径 | 判定 |
|---|---|---|---|
| S10-AC-01 | IR 扫描成功 | `bash scripts/agent/test.sh pytest backend/tests/application/test_scan_ir.py -k "scan_ir or real_engine"`；真实 E2E `bash scripts/test/run_e2e.sh tests/e2e/backtest_ir_scan.spec.ts` | `0 failed`；响应 `evaluated_count==candidate_count`、`partial=false`；真实 E2E 1 passed（`15m → 3m`、`lookback=5`、308 笔） |
| S10-AC-02 | 参数覆盖正确 | `test_scan_ir.py -k "cartesian or override"`：断言每个候选 `params` = 版本 params 叠加网格组合，候选数 = 网格笛卡尔积 | 逐一比对通过；无候选串参；IR 候选数不乘信号周期 |
| S10-AC-03 | 候选失败隔离 | 测试注入 1 个非法/失败候选 | 该候选进 `failures[]`、`partial=true`、其余结果保留 |
| S10-AC-04 | 全部失败 | 全部候选失败 | 422 `SCAN_ALL_CANDIDATES_FAILED` 且携带 `failures` |
| S10-AC-05 | 无 int 参数 | IR 版本 schema 仅 `number/bool/string/enum` | 后端 422 `SCAN_NO_SCANNABLE_PARAMS`；前端按钮禁用 + 中文提示 |
| S10-AC-06 | LEGACY 拒绝 | 对 `LEGACY` 版本调 `/scan` | 422 `LEGACY_BACKTEST_READONLY`；正常 IR 路径不再返回旧的“IR 不支持扫描”错误 |
| S10-AC-07 | PLAN 不被改写 | 请求携带与 PLAN 不同的 `signal_intervals`/`execution_interval`/`symbols` | 422 `SCAN_PLAN_MISMATCH`（带 expected/actual）；实际执行不启动 |
| S10-AC-08 | CODE 扫描回归 | `bash scripts/agent/test.sh pytest -k scan`；`bash scripts/test/run_e2e.sh tests/e2e/backtest.spec.ts` | 后端 `0 failed`；E2E PASS；CODE 候选仍 = 信号周期 × 网格 |
| S10-AC-09 | API 无 SYS_ADMIN/IR 不走 bwrap | `rg -n "run_sandboxed_scan|build_sandbox_command|subprocess" backend/src/futures_trading/trading/router/backtest.py`（期望无命中）；compose 中 `api_dashboard(_e2e)` 无 `cap_add` | 无命中（退出码 1）；`cap_add` 计数 0 |
| S10-AC-10 | worker 执行 | 隔离栈停 `backtest_worker_e2e` 后扫描 | 503 `SCAN_UNAVAILABLE`；恢复后成功 |
| S10-AC-11 | 超时/取消语义 | `test_scan_ir.py -k "timeout or cancel"`；前端取消等待 | 504 `SCAN_TIMEOUT`/`SCAN_EXEC_TIMEOUT`；取消后 loading 退出、后端不承诺停止 |
| S10-AC-12 | 结果/排序一致 | 对同一 IR 版本分别跑 IR 扫描与 CODE 扫描响应结构比对；断言 `strategy_id/strategy_version` 为实际值 | 字段集合/排序键/`failures` 结构一致；两路均返回实际策略版本 |
| S10-AC-13 | 与单次 IR 回测对拍 | 固定参数/区间/品种，取 1 个扫描候选与同参数 IR 回测 | 指标一致（或明确记录的数值容差内），无漂移 |
| S10-AC-14 | 不复权 | 检查扫描响应与前端表单 | 扫描响应无复权字段；页面不展示可编辑复权项；配对 IR 报告 `roll_adjust_applicable=false` |
| S10-AC-15 | 前端入口与表单 | `bash scripts/test/run_e2e.sh tests/e2e/backtest_scan_permission.spec.ts`；真实链路 `bash scripts/test/run_e2e.sh tests/e2e/backtest_ir_scan.spec.ts` | IR `runnable` 出现入口、`LEGACY` 不出现、非 admin 不出现；品种/信号/执行周期只读；字段来自 schema；无复权控件；候选数 = 网格组合；无 JSON 文本域；真实 E2E 走真实 `/api/backtest/scan` 200 |
| S10-AC-16 | 日期范围 | 扫描提交 `start_date`/`end_date`；逆序与空数据 | 正序生效；逆序 422；区间无数据/不足 2 根按 CODE 同口径拒绝 |
| S10-AC-17 | 质量门禁 | `python3 scripts/quality/domain_registry.py check`、`module_boundaries.py check`、`cd backend && PYTHONPATH=src lint-imports`、`bash scripts/quality/ratchet.sh backend`、前端 `npx vue-tsc -b` + `ratchet.sh frontend` | 全部退出码 0 |
| S10-AC-18 | 测试分层门禁 | 受影响 T1 子集 + 提交前 `r0f` 一次；E2E 隔离 lane | `0 failed / 0 error`（E2E 允许既有 skip） |

## 6. 已裁决问题（无）

以下事项均已裁决并落入实现：

1. **float 参数**：第一期不纳入，维持 int-only（D1/D2）。
2. **IR 网格参数上限**：维持最多 2 个参数。
3. **请求覆盖 PLAN 的品种/周期**：422 `SCAN_PLAN_MISMATCH`（D4），不静默覆盖。
4. **入口位置**：仅任务详情页（D8）。
5. **需求编号**：未改 `current.md` 冻结版本号/统计口径；本批由 2026-12-10 S10 delta 记录叶子 **R-11.9.1（扫描支持 IR 参数网格）**，不改历史矩阵。
6. **G-16 定义**：已在 `docs/backlog.md §6` 补录（state severity 统一为 CRITICAL），见 G-16。
7. **是否展示 IR 规则摘要**：不展示（D9）。
8. **配额**：不建任务、不占每日回测配额（D7）。
9. **响应 `strategy_id`/`strategy_version`**：返回实际值（D10）。

## 7. 实现后需回写的现状文档（已完成）

- `docs/features/backtest.md`（扫描段）
- `docs/features/strategy-ir-and-runtime.md`（顶部扫描口径）
- `docs/agents/product.md`（S10 状态与证据）
- `docs/backlog.md`（S10 条目 + G-15/G-16）
- `docs/features/requirements/current.md §0.4`（2026-12-10 S10 delta，R-11.9.1）

## 8. 经验教训（供主 agent 沉淀）

- **G-16 已有唯一账本条目**：`docs/backlog.md §6` G-16（`strategy_state_events` severity 统一 CRITICAL，commit `5eecebc`），跨会话不再悬空。
- **IR `roll_adjust` 固定 `none`**：`ir_backtest.py` 实参与请求值分离，报告用 `roll_adjust_applicable` 显式标不支持；扫描 UI 不得再提供复权覆盖。
- **IR `/jobs` 已覆盖请求的 symbols/timeframes**：S10 复用该口径，避免另造一套 IR 扫描语义。
- **扫描响应 `strategy_id/strategy_version` 返回实际值**：前端/对拍可按该字段识别扫描对象。
- **IR 候选数 = 网格组合（不乘信号周期）**：与 CODE（信号周期 × 网格）不同，前端预览/结果区必须区分。
- **真实 IR E2E 的成本在数据与时长**：`e2e-ir-detail` seed 需真实 rb 15m/3m 历史（2025 年）并缩短回测区间，真实扫描一次约 13s；新增 IR 扫描 E2E 复用该 seed，勿再 mock `/api/backtest/scan`。
