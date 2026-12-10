# S10 · IR 参数扫描设计页（临时）

> 状态：架构设计（2026-12-10），待主 agent/用户确认后派发；实现验收后由 product 沉淀永久规则并删除本页，git 历史保留。
> 来源：`docs/features/ir-scan.md`（S10 需求草案）+ 当前代码事实（`router/backtest.py`、`scan.py`、`scan_dispatch.py`、`backtest_scan_consumer.py`、`ir_backtest.py`、`strategy_ir/validator.py`、`backtest_scan_protocol.py`）。
> 本页只做设计，不含实现代码；与产品草案的差异集中在 §8。

## 0. 背景与目标

让策略 `current_version` 为 `IR` 且可运行时，复用现有 `/api/backtest/scan` 同步入口与扫描队列，在 `backtest_worker` 内按参数网格直接执行 `IrBacktestEngine`，得到与 CODE 扫描同构的候选结果，同时不改写 PLAN 冻结的品种/周期、不执行用户代码、不新增进程。

## 1. 不变量（逐条可检验）

| 编号 | 不变量 |
|---|---|
| INV-S10-01 | **IR 扫描不执行用户代码**：IR 必须通过 `validate_ir` 白名单校验（禁止 code/source_code/entrypoints、表达式字符串、eval）；IR 路径不调用 bwrap、不 spawn 子进程；API 与 worker 均不得 import/执行 IR 之外的代码。 |
| INV-S10-02 | **PLAN 快照不可被改写**：`symbols`、`signal_intervals`、`execution_interval`、`plan`、`ir`、`plan_hash`、`compiled_hash` 全部来自策略版本；请求中非空且不一致的品种/周期一律 422，不静默覆盖；候选只允许深拷贝后替换 `ir.params`。 |
| INV-S10-03 | **int-only 网格**：只允许 schema 中 `type=int` 的字段；float/bool/string/enum 不扫描。网格 ≤2 个参数、单参数 ≤20 个值、候选 ≤100；越界/非整数/未知参数在加载与执行前 422。 |
| INV-S10-04 | **参数覆盖只动 params**：候选参数 = 版本基础参数（`ir.params`，剔除系统保留 `risk`）+ 请求 `params` + 网格组合；除 `ir.params` 外任何 IR/PLAN 字段不得逐候选变化；每个候选独立 `IrRuntime`/引擎/持仓，不共享状态。 |
| INV-S10-05 | **复用现有扫描链路**：API 只预检并 `submit_scan`；worker 经现有 Redis 队列、容量 1 执行槽、超时与关闭信号执行；不新增进程、队列、配置项、DB 表或迁移；协议 `SCHEMA_VERSION` 不变。 |
| INV-S10-06 | **响应同 CODE**：响应字段集合、`candidate_count/evaluated_count/partial/results/failures/grid` 结构、稳定排序语义与 CODE 一致；IR 无信号周期维度，故排序中周期分量恒等，`signal_interval` 行值取 PLAN 最短评估周期（展示用），顶层 `signal_intervals` 保留完整 PLAN 列表。 |
| INV-S10-07 | **失败显式、fail-closed**：预检失败在任何候选执行前 4xx；单候选异常进 `failures[]` 且 `partial=true`；0 成功 422 并携带 failures；超时/取消/worker 缺失/协议损坏均有明确状态码；禁止返回空成功结果。 |
| INV-S10-08 | **IR 不适用复权**：IR 扫描内部固定 `roll_adjust=none`，忽略请求值；扫描响应不新增复权字段（保持与 CODE 同结构）；配对 IR 单次回测报告 `roll_adjust_applicable=false`；不得宣称 ratio/difference 已生效。 |
| INV-S10-09 | **无副作用与凭证边界**：扫描不创建 `BacktestRun`、不写 DB、不占每日回测配额、不写 ownership、不写审计；请求/响应不携带 DB/Redis/CTP 凭证；IR 为纯数据执行，不进入沙箱。 |
| INV-S10-10 | **入口唯一**：固定 `current_version`；仅 `kind∈{IR,CODE}` 且 `runnable`；LEGACY/NULL/不可运行版本拒绝；不提供历史版本选择，不新增策略详情页扫描入口。 |
| INV-S10-11 | **与单次 IR 回测同源**：数据加载顺序、日期过滤、合约映射、`RollBook.within`、成本快照、指标计算与 `_run_ir_job` 一致；同参数/区间/品种的扫描候选与单次 IR 回测指标在记录容差内一致。 |
| INV-S10-12 | **规则级参数遮蔽显式拒绝**：若网格字段被任一 `rule.params` 覆盖（INV-IR-09 规则级优先），候选覆盖不会生效，必须 422 `SCAN_PARAM_SHADOWED`，不得静默跑出“假扫描”。 |

## 2. 影响面与改动顺序

| 顺序 | 位置 | 改动 |
|---|---|---|
| 1 | `trading/application/strategy/backtest/scan.py` | 抽取可复用的 `scannable_int_fields(schema)`、`normalize_int_grid(grid, schema)`；CODE 现有行为/错误码不变；新增 `SCAN_NO_SCANNABLE_PARAMS`、`SCAN_PARAM_SHADOWED` 常量/错误路径。 |
| 2 | `trading/application/strategy/backtest/scan_ir.py`（新） | `normalize_ir_scan(raw)`、`prepare_ir_scan`、`execute_ir_scan`、`run_ir_scan`；复用 `ScanPlan/ScanCandidate/build_scan_response/_sorted_results`；IR 专用预检（PLAN 一致性、int-only、遮蔽、候选上限）。 |
| 3 | `trading/application/strategy/backtest/backtest_service.py` | 抽取 `_run_ir_job` 的行情/合约/换月加载为共享函数（`load_ir_backtest_inputs`），供单次回测与 IR 扫描共用，保证 INV-S10-11；不改变回测行为。 |
| 4 | `trading/router/backtest.py` | `/scan` 增加 IR 分支：解析 `current_version`、kind 门禁、从版本构造 `raw`（plan/ir/hashes/params/schema）、`normalize_ir_scan`、`build_job_cost_model`、`submit_scan`；删除 `SCAN_IR_UNSUPPORTED`；请求模型与端点不变。 |
| 5 | `processes/backtest_scan_consumer.py` | 按 `raw.strategy_kind` 显式分流：`IR → run_ir_scan`、`CODE → run_sandboxed_scan`；未知/缺失 kind 写 503 `SCAN_PROTOCOL_INVALID`；沿用现有槽/超时/关闭逻辑。 |
| 6 | 后端测试 | 新增 `tests/application/test_scan_ir.py`；更新 `test_backtest_router.py`、`test_backtest_worker_scan.py`、`test_scan.py`。 |
| 7 | `frontend/src/features/backtest/composables/useBacktestDetail.ts` | 入口资格接受 IR/CODE；额外保存最新版本 `plan`；LEGACY/不可运行不出现。 |
| 8 | `frontend/src/features/backtest/scan.ts` | 纯函数支持 IR：网格候选数不含信号维度、PLAN 只读值、int-only 字段、IR 不发可编辑复权；保持 CODE 默认路径不变。 |
| 9 | `frontend/src/features/backtest/ScanModal.vue` | IR 分支：品种/信号/执行周期只读展示 PLAN；隐藏复权；无 int 参数禁用提交；结果区复用。 |
| 10 | `frontend/src/features/backtest/api.ts` | 类型兼容（`roll_adjust` 可缺省；不新增请求字段）。 |
| 11 | 前端测试/E2E/docs | Vitest + `tests/e2e/backtest_ir_scan.spec.ts`；按产品 §7 回写现状文档。 |

**明确不改**：`platform/backtest_scan_protocol.py`、`infrastructure/backtest/scan_client.py`、`application/strategy/backtest/scan_dispatch.py`、Redis key/TTL/队列上限、DB schema、`/api/backtest/jobs`、扫描请求模型。

## 3. 关键契约裁决

### 3.1 请求

- 端点、鉴权（仅 admin）、同步 HTTP、`extra="forbid"` 均不变；`strategy_id/strategy_version` 语义不变（缺省取 `current_version`）。
- IR 请求中的 `symbols`、`signal_intervals`、`execution_interval` 仅作一致性校验：
  - 必须等于 PLAN `universe.symbols` / `timeframes.evaluation` / `timeframes.execution`；否则 422 `SCAN_PLAN_MISMATCH`（携带 expected/actual）。
  - 前端 IR 表单从版本 `plan` 生成只读展示并原样提交，正常路径不会触发该错误。
- `params` 覆盖基础参数；`grid` 只允许 int 字段；`start_date/end_date` 与 CODE 同语义（逆序 422，区间无数据/不足 2 根 422 `SCAN_DATA_MISSING`）。
- IR 请求即使携带 `roll_adjust` 也被忽略并强制 `none`；前端 IR 不渲染复权控件。

### 3.2 响应

- 沿用 `build_scan_response`：`strategy_id/strategy_version`、`signal_intervals`、`execution_interval`、`grid`、`candidate_count`、`evaluated_count`、`partial`、`results[]`、`failures[]`。
- 每行：`candidate_index`、`signal_interval`（PLAN 最短评估周期，展示用）、`execution_interval`（PLAN execution）、`params`（字符串化）、`total_return_pct`、`max_drawdown_pct`、`sharpe`、`round_trips`。
- 排序：`(-sharpe, -total_return_pct, max_drawdown_pct, interval_minutes(最短评估周期), params_tuple)`；IR 的周期分量恒定，语义与 CODE 一致。
- 不新增 `roll_adjust`/`roll_adjust_applicable` 字段，避免破坏 CODE/IR 字段集合一致性；复权证据由配对 IR 单次回测报告提供。

### 3.3 执行

- 候选循环在 worker 内执行，不走 bwrap；每个候选：深拷贝基础 IR → 写入候选 `params` → `validate_ir`（候选级类型/min/max/规则遮蔽）→ `IrRuntime` + `IrBacktestEngine.run(cancel_check=...)` → `compute_instance_metrics`。
- 行情、合约映射、换月 book、成本模型只加载一次，候选只读复用；单候选异常不污染后续候选。
- 超时/关闭：runner 接收 `exec_timeout_seconds` 与 `cancel_event`，候选开始前检查总 deadline，引擎内每约 1% 事件检查 `cancel_check`；超时抛 `ScanExecutionTimeout`，关闭抛 `ScanExecutionCancelled`，与 CODE 消费语义一致。

## 4. 失败路径

| 步骤/情形 | 行为 | 状态码/错误码 | 副作用 |
|---|---|---|---|
| IR 版本无可扫 int 参数 | API 在成本模型/投递前拒绝 | 422 `SCAN_NO_SCANNABLE_PARAMS` | 无队列、无执行 |
| 网格字段非 int、值为 float/bool/string/enum、未知字段 | 预检拒绝 | 422 `SCAN_GRID_INVALID`（带 param） | 无执行 |
| 单参数 >20 值 / 参数 >2 / 候选 >100 | 预检拒绝 | 422 `SCAN_TOO_MANY_CANDIDATES` / `SCAN_GRID_INVALID` | 无执行 |
| 网格字段被规则级 `rule.params` 覆盖 | 预检拒绝 | 422 `SCAN_PARAM_SHADOWED`（带 param） | 无执行，避免假扫描 |
| 请求品种/周期与 PLAN 不同 | API 预检拒绝 | 422 `SCAN_PLAN_MISMATCH` | 无投递 |
| LEGACY/NULL/不可运行版本 | kind 门禁拒绝 | 422 `LEGACY_BACKTEST_READONLY` | 无投递 |
| worker 未启动/心跳缺失 | 客户端探测失败 | 503 `SCAN_UNAVAILABLE` | 无执行 |
| API 等待超时 | 删除请求 key，停止等待 | 504 `SCAN_TIMEOUT` | worker 可能仍在执行 |
| worker 执行超时 | 中止剩余候选，不返回半批 | 504 `SCAN_EXEC_TIMEOUT` | 无结果写入 |
| worker 关闭/取消 | 尽力返回结构化错误 | 503 `SCAN_UNAVAILABLE` | 无结果写入 |
| 单候选异常 | 进 `failures[]`，继续 | 200，`partial=true`，`CANDIDATE_FAILED` | 其余结果保留 |
| 全部候选失败 | 抛结构化错误，携带 failures | 422 `SCAN_ALL_CANDIDATES_FAILED` | 无成功结果 |
| IR 快照/hash/数据覆盖/日期区间异常 | worker 映射为结构化预检错误（不透传 503） | 422 `PLAN_HASH_MISMATCH`/`IR_SNAPSHOT_MISMATCH`/`IR_DATA_COVERAGE_MISSING`/`SCAN_DATA_MISSING` | 无候选执行或该候选失败 |
| 候选指标不可解析 | 按候选失败处理 | `SCAN_RESULT_INVALID` | 不参与排序 |
| 结果协议损坏/版本不符 | API fail-closed | 503 `SCAN_PROTOCOL_INVALID` | 无空结果 |
| 响应过大 | 失败项截断至 20 条入错误上下文；仍超限由 API 超时兜底 | 504/503 | 记录日志，不静默成功 |

## 5. 批次划分

### 批次表

| 批次 | 范围 | 依赖 | 必须守住的不变量 | 交付物 | 测试矩阵 |
|---|---|---|---|---|---|
| **S10-A 后端契约+执行** | 步骤 1–6 | 无 | INV-S10-01～12 | `scan.py` 复用函数、`scan_ir.py`、`backtest_service` 共享加载、router IR 分支、consumer 分流、后端测试 | T0 定向 + T1 `pytest -k "scan or ir"` + code scan 回归 |
| **S10-B 前端** | 步骤 7–10 | S10-A 契约冻结（可 mock） | INV-S10-02/03/06/08/10 | 入口、只读 PLAN、int-only 表单、无复权、无 int 参数禁用、Vitest | `vue-tsc -b` + 定向 Vitest |
| **S10-C E2E+docs** | 步骤 11 | S10-A/B | 全部 | E2E spec、证据、产品 §7 回写 | 隔离 lane E2E + `r0f` 一次 + 质量门禁 |

### 每批硬约束流程

1. 实现前写 1 页批次说明（只列本批范围/不变量/测试命令）；
2. 只改本批范围，跨批改动回主 agent；
3. 受影响测试 + R1 受影响子集 + R0 一次；E2E 只在 C 批跑；
4. reviewer 只审本批 diff；最多 2 轮修复；
5. 每批独立验收、独立开会话执行；批次表即跨会话交接物。

## 6. 验收标准

> 证据落 `backend/data/acceptance/YYYYMMDD/s10/`（gitignored）；命令均从仓库根执行，pytest 路径按 `scripts/agent/test.sh` 约定。

| 编号 | 验收项 | 命令/操作路径 | 判定 |
|---|---|---|---|
| S10-AC-01 | IR 扫描成功 | `bash scripts/agent/test.sh pytest tests/application/test_scan_ir.py -k "scan_ir_success"`；E2E `bash scripts/test/run_e2e.sh tests/e2e/backtest_ir_scan.spec.ts` | `0 failed`；`evaluated_count==candidate_count`、`partial=false` |
| S10-AC-02 | 参数覆盖与候选数 | `... pytest tests/application/test_scan_ir.py -k "override"` | 每候选 `params` = 基础+网格组合；候选数 = 笛卡尔积 |
| S10-AC-03 | 单候选失败隔离 | 同文件 `-k "partial_failure"` | 失败进 `failures[]`、`partial=true`、其余结果保留 |
| S10-AC-04 | 全部失败 | 同文件 `-k "all_failed"` | 422 `SCAN_ALL_CANDIDATES_FAILED` 且携带 failures |
| S10-AC-05 | 无 int 参数 | 同文件 `-k "no_scannable"`；前端 Vitest `tests/backtest_ir_scan.spec.ts -t "不可扫描"` | 后端 422 `SCAN_NO_SCANNABLE_PARAMS`；前端禁用 + 中文提示 |
| S10-AC-06 | LEGACY 拒绝 | `... pytest tests/processes/test_backtest_router.py -k "legacy_scan"` | 422 `LEGACY_BACKTEST_READONLY`，不再出现 `SCAN_IR_UNSUPPORTED` |
| S10-AC-07 | PLAN 不被改写 | `... pytest tests/processes/test_backtest_router.py -k "plan_mismatch"` | 422 `SCAN_PLAN_MISMATCH`（symbols/timeframes 各一例） |
| S10-AC-08 | CODE 扫描回归 | `bash scripts/agent/test.sh pytest -k "scan"`；`bash scripts/test/run_e2e.sh tests/e2e/backtest.spec.ts` | 后端 `0 failed`；E2E PASS |
| S10-AC-09 | API 无 SYS_ADMIN/无沙箱 | `grep -nE "run_sandboxed_scan\|build_sandbox_command\|subprocess" backend/src/futures_trading/trading/router/backtest.py`（期望退出码 1）；`docker compose -f .devcontainer/docker-compose.devcontainer.yml config > /tmp/s10-compose.yml`，再在 `api_dashboard_e2e` 段内检查 `cap_add` 计数为 0 | 无命中；`cap_add` 计数 0 |
| S10-AC-10 | worker 执行/缺失 | 停 `backtest_worker_e2e` 后调用 `/api/backtest/scan`（用 test 登录 helper），再恢复 | 503 `SCAN_UNAVAILABLE`；恢复后成功 |
| S10-AC-11 | 超时/取消 | `... pytest tests/application/test_scan_ir.py -k "timeout or cancel"`；前端取消等待 | 504 `SCAN_TIMEOUT`/`SCAN_EXEC_TIMEOUT`；取消后 loading 退出 |
| S10-AC-12 | 响应/排序一致 | `... pytest tests/application/test_scan_ir.py -k "response_parity"` | IR/CODE 响应字段集合、failures 结构一致；排序语义一致 |
| S10-AC-13 | 与单次 IR 回测对拍 | `... pytest tests/application/test_scan_ir.py -k "backtest_parity"` | 同参数/区间/品种指标一致（记录容差内） |
| S10-AC-14 | 不复权 | `... pytest tests/application/test_scan_ir.py -k "roll_adjust"`；前端 Vitest/E2E `-t "复权"` | IR 扫描响应无复权字段；配对 IR 报告 `roll_adjust_applicable=false`；页面无控件 |
| S10-AC-15 | 前端入口与表单 | `cd frontend && npx vitest run tests/backtest_ir_scan.spec.ts`；E2E 同上 | IR runnable 出现入口；LEGACY/非 admin 不出现；PLAN 只读；字段来自 schema；无 JSON 文本域 |
| S10-AC-16 | 日期范围 | `... pytest tests/application/test_scan_ir.py -k "date_range"` | 正序生效；逆序 422；区间无数据/不足 422 `SCAN_DATA_MISSING` |
| S10-AC-17 | 质量门禁 | `python3 scripts/quality/domain_registry.py check`、`python3 scripts/quality/module_boundaries.py check`、`cd backend && PYTHONPATH=src lint-imports`、`bash scripts/quality/ratchet.sh backend`、`cd frontend && npx vue-tsc -b`、`bash scripts/quality/ratchet.sh frontend` | 全部退出码 0 |
| S10-AC-18 | 测试分层 | 受影响 T1 子集；C 批 `bash scripts/agent/test.sh r0f` 一次；E2E 隔离 lane | `0 failed/0 error`（E2E 允许既有 skip） |
| S10-AC-19 | int-only 拒绝 | `... pytest tests/application/test_scan_ir.py -k "int_only"` | float/bool/string/enum 网格值均 422，错误含参数名 |
| S10-AC-20 | 规则级遮蔽拒绝 | `... pytest tests/application/test_scan_ir.py -k "shadow"` | 422 `SCAN_PARAM_SHADOWED` |
| S10-AC-21 | 无 DB/配额/ownership | `... pytest tests/processes/test_backtest_worker_scan.py -k "does_not_touch_backtest_state"`；`... test_backtest_router.py -k "ir_scan_no_db"` | `create_run/record_audit` 未被调用；任务表/归属不变 |
| S10-AC-22 | 协议与分流 | `... pytest tests/platform/test_backtest_scan_protocol.py`；`... test_backtest_worker_scan.py -k "strategy_kind"` | `SCHEMA_VERSION=1`；IR/CODE 正确分流；未知 kind 503 `SCAN_PROTOCOL_INVALID` |

## 7. 非目标

- 不扫 float/bool/string/enum；不做 >2 参数、>20 值、>100 候选。
- 不扫规则结构/条件树/状态机/动作定义；不做信号周期×执行周期组合；不做自动调参/遗传/滚动优化。
- 不新增 DB 表/迁移/审计/配额/任务 ID/进度条；不新增进程、队列、worker、配置项。
- 不引入 bwrap/沙箱执行 IR；不修改 IR 回测/实盘语义；不新增复权能力。
- 不提供历史版本选择；不在策略详情页新增无报告入口；不展示规则级扫描摘要。
- 不改 CODE 扫描行为、请求模型、`SCHEMA_VERSION`、Redis key/TTL。

## 8. 待确认问题与产品草案冲突

| # | 问题 | 本设计默认 | 与产品草案关系/需确认 |
|---|---|---|---|
| Q1 | 请求品种/周期与 PLAN 不同：422 还是静默以 PLAN 为准？ | **422 `SCAN_PLAN_MISMATCH`**（fail-closed） | **与 `ir-scan.md §6 Q3` 默认“静默覆盖”冲突**；需用户裁决。选 422 时前端必须提交 PLAN 值，AC-07 为 422 分支。 |
| Q2 | SCAN 响应是否携带复权字段？ | **不新增字段**，保持 CODE/IR 同结构；复权证据用配对报告 | **与 S10-AC-14 字面“扫描字段 `roll_adjust_applicable=false`”有差异**；需确认按本设计调整 AC。 |
| Q3 | 入口是否只保留任务详情页？ | **是**，仍需一次已完成报告；不加策略详情页入口 | 与产品 Q4 默认一致；若需无报告入口，单开批次。 |
| Q4 | 规则级 `rule.params` 覆盖网格字段如何处理？ | **422 `SCAN_PARAM_SHADOWED`** | 产品未定义；本设计新增，避免假扫描。 |
| Q5 | 多评估周期 IR 的行 `signal_interval` 如何表示？ | 取 **PLAN 最短评估周期**（展示用），顶层 `signal_intervals` 为完整列表 | 产品 AC-05 只写“取 PLAN 值”，未覆盖多值；需确认展示口径。 |
| Q6 | IR 扫描是否沿用 300s 总执行预算？ | **沿用**，候选线性执行；不做 per-candidate 预算 | 产品 D6/N7 明确复用；长历史 100 候选可能 504，风险见 §9。 |
| Q7 | `strategy_id/strategy_version` 响应是否由 null 改为实际值？ | **IR/CODE 均返回实际值**（CODE sandbox worker 已如此） | 产品 §8 记录“当前为 null”；本设计为 AC-12 对齐改为实际值，需确认。 |
| Q8 | G-16 范围 | **不在本设计内** | 产品 Q6 仍待主 agent 补录/确认；不影响 S10 IR 扫描实现。 |

## 9. 风险

1. **耗时风险**：IR 单候选需重放完整事件轴，100 候选 × 长历史可能超过现有 300s 执行/330s 等待预算，表现为 504。设计不新增配置；S10-C 用真实数据记录耗时，若不可接受需用户裁决缩减候选上限或增加预算（不在本批擅自改）。
2. **部署窗口**：`strategy_kind` 缺失的旧在途扫描请求会被 worker 503；API/worker 同镜像需一并重启，请求 TTL 兜底。
3. **线程不可强杀**：IR 为 worker 线程内执行，超时/关闭只能协作检查；若单候选在检查点外长时间阻塞，停止等待可能超过 grace。属可观测的残余风险，日志需记录 request_id/deadline。
4. **成本快照往返**：IR 单次回测在 worker 用 DB 构建 CostModel，扫描在 API 构建快照再由 worker 反序列化；AC-13 对拍必须覆盖成本/滑点/换月，防止精度或口径漂移。
5. **多评估周期展示**：行 `signal_interval` 只显示最短周期，用户可能误以为只跑了该周期；前端需在 IR 结果区明确“实际评估周期以顶层列表/PLAN 为准”。
6. **规则级遮蔽**：若产品选择“允许但提示”而非 422，需同步调整 INV-S10-12 与前端提示，否则会出现“扫描无效果”投诉。

## 10. 实现后回写

按 `docs/features/ir-scan.md §7`：`docs/features/backtest.md`（扫描段）、`docs/features/strategy-ir-and-runtime.md`（扫描口径）、`docs/agents/frontend.md §8.3`（入口 IR/CODE）、`docs/agents/backend.md`（扫描段）、`docs/agents/test.md`（测试矩阵）、`docs/agents/product.md`（S10 状态与证据）。闭环后删除本页。
