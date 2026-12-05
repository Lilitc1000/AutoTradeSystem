# B-020 部分平仓后保护单数量联动 · 实现前设计

> 状态：**IMPLEMENTED（2026-12-06，方案 A；B020-01～13 PASS，B020-14 BLOCKED(EXTERNAL)）** · 作者：architect · 日期：2026-12-05
> 关联：backlog B-020（P1，用户 2026-11-27 方案 A）；不新增用户管理页、不改保护单触发算法、无 migration。
> 生命周期：本页为项目期设计页，**提交后可按生命周期删除**；永久口径见 `docs/agents/backend.md`「保护单」。实现回写见 §13。

## 1. 背景与目标

部分平仓后，账号+合约+方向（含 OCO 双腿）上仍为 `ARMED` 的保护单数量必须按剩余持仓单调缩量，并让页面/API 读回缩量值；现有 `trade_gateway._execute_protective` 的 `min(单量, 持仓)` 仅执行时兜底，DB/页面仍显示原量。

### 现状与缺口（只读核对结论）

- `manual_close_runner._finish` 仅在 `TASK_COMPLETED` 且 `position.total <= 0` 时调用 `cancel_flat_armed_protectives` 撤销保护单；**部分平仓完成时 `remaining > 0`，保护单既不缩也不撤**。
- `fill_writer` 只在 `offset == OPEN` 时 `upsert_bracket_from_fill`；CLOSE 成交不改保护单数量。
- `strategy_live_runtime` 的 ownership 部分减少（`_apply_ownership_delta` / `apply_external_close_fill`）只减归属，不缩保护单。
- `protective_order_service.protective_parent_remaining` = 父单累计成交 − 本单已平量，是**本单批次**口径，天然不含人工/其它来源平仓，单独用不足以覆盖 B-020。
- `trade_gateway._refresh_position_snapshot`（成交后即时快照）、单账号对账、周期对账三处，在成功柜台持仓快照后都调用 `_sweep_flat_protectives` → `cancel_flat_armed_protectives`；**只处理 scope 归零，active scope 被 `continue` 跳过**。
- 保护单触发部分成交本身已在 `_execute_protective` rearm 时写缩量值；但同 scope 其它批次/手工单不会联动。

## 2. 关键决策：切入点选择

**采用「权威持仓快照后的统一收敛」（集中式），不采用「每个成交/每个来源各写一次」。**

- 主切入点：`trade_gateway` 的三个成功柜台快照收敛点（与现有 flat sweep 同处、同事务、同一行锁范围）。成交后即时快照由 `trade.fill` 触发调度，人工部分平仓、策略部分平仓、保护单触发部分成交都会经此到达；外部终端成交由周期对账快照覆盖。
- 扩展方式：保留 `cancel_flat_armed_protectives` 原语义（scope 归零→CANCELLED），新增 `sync_armed_protective_quantities`（active scope→按持仓缩量），同一事务内**先 flat 后缩量**，避免先缩后撤。
- 不选 `fill_writer` 逐成交写：重复/乱序风险高、每笔都要查持仓，违背「避免每个成交重复写」。
- 不改 `manual_close_runner._finish` / `strategy_live_runtime` 的归属释放语义；它们负责持仓归零释放，部分缩量由快照收敛兜底。
- 口径分离：手工单（`instance_id IS NULL`）用账号+合约+方向柜台持仓；策略单（`instance_id` 非空）用实例本地 trades 投影（`_instance_position`，与 `_protective_position` 同源），二者不可得则该组不缩。
- 不改 `_execute_protective` 触发算法；`min(单量, 持仓)` 保留为最后兜底。
- 无 migration：复用 `protective_orders.quantity`、`audit_log`、`risk_events`。

## 3. 不变量（可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-B020-01 | **单向缩量**：本功能任何路径只允许 `quantity` 减小或不变，绝不增大 | 审计 `before >= after`；测试断言无 `after > before` |
| INV-B020-02 | **scope 精确**：匹配键 = `account_id + contract`（`contract_key` 归一）+ `position_direction`；不跨账号、不跨合约（含月份）、不跨方向 | 跨账号/跨合约/反方向用例不命中 |
| INV-B020-03 | **权威口径**：手工单用成功柜台持仓快照；策略单用实例本地成交投影；任一不可得则不缩（fail-closed） | 快照缺失/损坏、实例查询异常时数量不变 |
| INV-B020-04 | **零持仓不写 0**：scope 持仓 `<= 0` 由 flat sweep 负责 CANCELLED；缩量 helper 不得写 `quantity <= 0`（表约束） | scope=0 时缩量 helper 0 行写入，flat sweep 撤销 |
| INV-B020-05 | **OCO 同组同值**：同一 `oco_group` 的全部 ARMED 腿缩量后 `quantity` 相同，取组内候选最小值；不得只缩一腿 | 两腿 3/3 + scope 2 → 2/2 |
| INV-B020-06 | **换月边界**：scope 命中非终态 `RollPlan`，或行 `roll_plan_id` 属于非终态计划（人工路径 `skip_all_roll_rows`）→ 跳过，不缩、不写数量审计 | 非终态计划/roll 行数量不变 |
| INV-B020-07 | **不动价格/状态**：只写 `quantity/updated_at`；不改 `trigger_price/status/error/oco_group/归属`，不调交易所撤单 | diff 仅两列 + 审计 |
| INV-B020-08 | **幂等**：重复调用或同一快照重放，`quantity` 不变时不写 DB、不写审计、不写风险事件 | 连续两次调用第二次 0 审计 |
| INV-B020-09 | **并发安全**：目标 ARMED 行 `SELECT ... FOR UPDATE`；与策略/人工数量更新串行化，不产生部分组更新 | 行锁 + 组内整体提交/回滚 |
| INV-B020-10 | **fail-closed**：快照不可解析、scope 量非正/非整数、实例持仓查询异常 → 该行/组跳过并落限频 `RiskEvent`，不猜、不缩、不清零 | 注入异常断言不变 + 有风险事件 |
| INV-B020-11 | **来源覆盖**：人工部分平仓、策略部分平仓、保护单触发部分成交均在成功快照后收敛；不依赖逐成交写 | 三来源集成用例 |
| INV-B020-12 | **审计可追溯**：每次实际缩量写 `AuditLog action=protective.quantity.sync`，含 `account_id/contract/position_direction/kind/protective_id/oco_group/before_quantity/after_quantity/scope_quantity/source/snapshot_at/deferred_reason` | 审计字段断言 |
| INV-B020-13 | **读回一致**：列表/详情 `quantity` 即缩量后值，无需前端改动 | router 断言响应 quantity |
| INV-B020-14 | **只读收敛**：收敛失败不影响成交落库、对账、保护单触发（异常只告警/风险事件，下一轮重试） | 注入 DB 异常后成交/对账仍成功 |

## 4. 影响面（改动顺序）

| 顺序 | 模块/文件 | 改动 | 备注 |
|---|---|---|---|
| 1 | `trading/application/protective_order_service.py` | 新增 `sync_armed_protective_quantities(session, *, account_id, scope_totals, instance_totals, source, now, snapshot_at, target_scopes=None, skip_all_roll_rows=False)`；复用 `contract_key`、换月跳过、`AuditLog`、限频 `RiskEvent` | 只写数量；不做外部 IO |
| 2 | `processes/trade_gateway.py` | 在 `_sweep_flat_protectives`（或紧邻的同一事务）计算 `scope_totals`（含 >0 与 0）；对有 `instance_id` 的行按需批量取 `_instance_position` 组成 `instance_totals`；调用新 helper；`source` 复用 `FILL_SNAPSHOT/RECONCILE_SNAPSHOT` | 三处调用点自动覆盖 |
| 3 | 单测 `tests/application/test_protective_orders.py` | helper 层：缩量/不增/OCO/换月/fail-closed/幂等/审计/零持仓 | 不新增测试文件，避免改 R1 列表 |
| 4 | 单测 `tests/processes/test_trade_gateway.py` | 快照收敛集成：手工单、策略单、保护单触发后其它 ARMED 单、快照失败不缩 | 复用现有 `_seed_protective/_ProtectiveGateway` |
| 5 | `tests/processes/test_manual_close_runner.py` | 人工部分平仓完成 `remaining>0` 后经快照回调保护单缩量 | 不改 `_finish` 语义 |
| 6 | `tests/processes/test_protective_orders_router.py` | 列表读回缩量值 | API 层 |

**不改**：`fill_writer.py`、`manual_close_runner.py` 业务逻辑、`strategy_live_runtime.py` ownership 逻辑、保护单触发算法、前端、DB schema。

## 5. 失败路径（fail-closed）

| 步骤失败 | 行为 |
|---|---|
| 柜台持仓查询失败/返回非 list | 不进入快照收敛；保留旧快照与旧数量，下一轮重试（沿用现有 `_note_snapshot_stale`） |
| 快照 `ok != true`/损坏/缺字段 | 不做缩量；数量不变，写限频告警 |
| 成功快照中某 scope 归零 | flat sweep 撤销；缩量 helper 跳过该 scope |
| 成功快照缺某 active scope（无法解析） | 该 scope 行 deferred，不改数量，写限频 `RiskEvent` |
| scope 持仓非正/非整数 | deferred + 风险事件；不写 0 |
| 实例持仓查询异常/实例已无该合约方向 | 该策略组 deferred，不改数量，写风险事件 |
| OCO 组存在非 ARMED 腿 | 整组不缩（避免只缩一腿），写 skipped |
| 命中非终态换月计划/roll 行 | 跳过，不缩、不审计数量 |
| 行锁等待超时/DB 异常 | 整个事务回滚，不产生半组缩量；日志告警，下一轮重试 |
| 与策略/人工数量更新并发 | `FOR UPDATE` 串行；若对方后写增大，下一轮 sweep 再缩（最终一致），并保留执行 `min` 兜底 |
| 缩量后策略再次 `update` 到更大值（父单剩余内） | 允许（本设计不改 update 上限）；下一轮 sweep 再缩；见待确认 3 |

## 6. 批次划分（Wave B020）

共同硬约束：实现前 1 页设计 → 只改本批范围 → 受影响测试 + R1（r1a/r1b）一次 → reviewer 只审本批 diff → 最多 2 轮修复。每批可独立验收、可独立开会话执行。

| 批次 | 范围 | 依赖 | 必须守住的不变量 | 交付物 |
|---|---|---|---|---|
| **B020-A** | 新增缩量 helper + 账号 scope 口径 + OCO 组同步 + 换月跳过 + 审计/幂等/并发；接入快照收敛；`instance_id` 非空行先显式跳过（安全 no-op） | — | 01/02/04/05/06/07/08/09/10/12/14 | helper、`trade_gateway` 调用、手工单与 OCO 单测、审计样例 |
| **B020-B** | 策略实例单口径（`instance_totals` 注入、批量查询）+ 三来源集成（人工/策略/保护单触发）+ API 读回 + R1/证据 | B020-A | 03/11/13 + A 全部不变量 | 实例单集成测试、三来源用例、R1 记录、验收证据目录 |

每批门禁命令：
- 受影响：`bash scripts/agent/test.sh pytest tests/application/test_protective_orders.py tests/processes/test_trade_gateway.py -k "protective_quantity or quantity_sync"`
- R1：`bash scripts/agent/test.sh r1a && bash scripts/agent/test.sh r1b`（只跑一次）
- 静态：`cd backend && ruff check src tests && mypy src`
- 收口（B020-B 完成后一次）：`bash scripts/agent/test.sh r0f`

## 7. 验收矩阵（B020-01～14）

| 编号 | 场景 | 操作/命令 | 判定 | 证据 |
|---|---|---|---|---|
| B020-01 | 手工单部分平仓缩量 | `test.sh pytest .../test_protective_orders.py -k manual_quantity_sync` | ARMED 单 2→1，trigger_price/status 不变 | 审计 `protective.quantity.sync` |
| B020-02 | 不增加数量 | 同上 `-k quantity_never_increases` | scope 持仓 5、单量 2 → 仍 2，0 审计 | DB 断言 |
| B020-03 | 快照不可用 fail-closed | `-k quantity_sync_snapshot_unavailable` | 数量不变 + 限频风险事件，不写 0 | risk_events detail |
| B020-04 | 零持仓不写 0 | `-k quantity_sync_flat_delegates_to_cancel` | 缩量 0 行；flat sweep 置 CANCELLED | 状态断言 |
| B020-05 | OCO 双腿同步 | `test.sh pytest .../test_protective_orders_oco.py -k quantity_sync` | 两腿 3/3→2/2，同值 | 两行 quantity |
| B020-06 | 换月非终态跳过 | `-k quantity_sync_skips_roll_in_progress` | 数量不变、无数量审计；skipped 有原因 | audit/日志 |
| B020-07 | 幂等/并发 | `-k quantity_sync_idempotent`（连续调用） | 第二次 0 写 0 审计；行锁用例串行无半组 | 审计计数 |
| B020-08 | 策略实例单按实例口径 | `test.sh pytest .../test_trade_gateway.py -k instance_quantity_sync` | 账号持仓 5、实例 1 → 策略单缩到 1（非 5） | DB 断言 |
| B020-09 | 保护单触发部分成交后其它 ARMED 收敛 | `-k protective_trigger_then_sync_other_armed` | 其它同 scope ARMED 单缩到剩余 | DB 断言 |
| B020-10 | 人工部分平仓端到端 | `test.sh pytest .../test_manual_close_runner.py -k partial_close_then_quantity_sync` | 任务 COMPLETED、remaining>0、保护单缩量、ownership 不释放 | 任务+保护单 SQL |
| B020-11 | 策略部分平仓端到端 | `test.sh pytest .../test_trade_gateway.py -k strategy_partial_close_quantity_sync` | ownership 减、策略单减 | DB 断言 |
| B020-12 | API 读回缩量值 | `test.sh pytest .../test_protective_orders_router.py -k quantity_after_sync` | 响应 `quantity` 为缩量值 | 响应 JSON |
| B020-13 | 审计字段完整 | `-k quantity_sync_audit_fields` | 含 before/after/scope_quantity/account/contract/direction/source/snapshot_at | audit_log detail |
| B020-14 | 真实 CTP T3 | 交易时段真实柜台部分平仓 | 首轮可 BLOCKED/EXEMPT（无交易时段）；不判代码失败 | 记录 `BLOCKED(EXTERNAL)` |

## 8. 测试迁移

- 不重命名、不拆分现有测试文件；新用例追加到已纳入 R1a/R1b 的现有文件（见 §4 顺序 3～6），避免改 `scripts/agent/regression-r1*.txt`。
- `test_completed_with_broker_position_still_open_does_not_release` 语义保持（ownership 不释放）；如加断言，只新增「保护单数量已缩」。
- 现有 `cancel_flat_armed_protectives` 用例全部保持通过（不改变其输入/输出契约）。
- `_sweep_flat_protectives` 现有调用签名若扩展参数，保持默认值向后兼容，避免改旧用例。

## 9. 非目标

- 不改保护单触发/执行算法、不新增交易所撤单。
- 不新增用户管理页/前端改动；不改 API 契约形状（quantity 已是现有字段）。
- 不新增 DB 表/列/migration。
- 不解决同 scope 多张 ARMED 单的「总和分配」问题（保留执行期 `min(单量,持仓)` 兜底）；见待确认 1。
- 不改 `upsert_bracket_from_fill` 在 resync 时按父单累计成交扩大保护量的既有语义（属开仓批次自身扩展，不是「因其它持仓增加而扩大」）。
- 不覆盖回测/历史数据；只作用于实盘运行态。

## 10. 停止条件

出现以下任一情况停止实现并回报：
1. 需要 DB migration 或改表约束；
2. 需要改保护单触发算法或 `_execute_protective` 主流程；
3. 需要新增用户管理页/前端契约；
4. 策略实例口径无法在不读全账号持仓的前提下可信取得；
5. 换月非终态边界无法与现有 `cancel_flat_armed_protectives` 对齐；
6. 真实 T3 无法在交易时段完成（记 BLOCKED，不阻塞代码批次）。

## 11. 待确认问题（交主 agent/用户裁决）

1. **同 scope 多张 ARMED 单的总量**：本设计只保证单张 `quantity <= scope 持仓`，不保证多张之和 <= 持仓（执行期 `min` 兜底）。是否要求总量分配？建议不要求（避免误缩/写 0）。
2. **策略单口径**：建议策略单只按实例持仓缩（账号持仓仅作上限的保守参考），是否同意？
3. **数量更新上限**：是否同步给 `update_strategy_protective_order`/`update_protective_order` 增加 scope 持仓上限？本设计不改（范围控制），只做单向收敛。
4. **审计命名**：新增 `protective.quantity.sync` 是否可接受，还是复用 `protective.update` + `detail.source=position_sync`？
5. **缩量延迟容忍**：成交后即时快照受 `manual_close_fill_snapshot_min_interval_seconds` 节流，是否可接受秒级延迟（周期对账再兜底）？

## 12. 风险

- 策略单实例口径与账号快照不一致 → 可能缩不足/延迟，但不会误增（保守方向）。
- 多批次总量仍可能超配 → 由执行 `min` 兜底，属已知边界。
- 账号级 `FOR UPDATE` 扫描全部 ARMED 行 → 行数有限，但高频快照下需观察锁竞争；实现时按 `account_id` 收窄。
- 与 R-08 策略数量更新竞争 → 后写者胜，下一轮再缩；需在证据中观察是否抖动。

## 13. 实现回写（2026-12-06，IMPLEMENTED）

- **落点**：`protective_order_service.sync_armed_protective_quantities` + `trade_gateway` 三个成功柜台快照收敛点；与 `cancel_flat_armed_protectives` 同一事务，先 flat 后缩量。手工单用账号快照，策略单用 `instance_id` 本地 trades 投影；`_execute_protective` 的 `min(单量, 持仓)` 保留为执行期兜底。
- **不变量落地**：只缩不增、零持仓不写 0、OCO 同组取最小后同值、换月非终态跳过、目标行 `SELECT ... FOR UPDATE`、`audit_log(action=protective.quantity.sync)`、同值幂等、异常限频 `RiskEvent`（`PROTECTIVE_QUANTITY_SYNC`，P2，60s）、收敛失败不拖垮成交/对账/触发。
- **宽限与扩量标记口径（永久）**：
  - 新单宽限**只认 `created_at`**（`PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS=30`，缺失 fail-closed）；**不得用 `updated_at`**——trailing/策略高频改价会持续刷新它，据其宽限会让部分平仓后的保护单永久不缩。
  - 成交扩量另用 Redis `{prefix}:protective:qty_expanded:<protective_id>` 表达：仅在 `upsert_bracket_from_fill` 使数量**扩大**时写，TTL = 30s 宽限 + 30s 余量；改价/trailing/策略改价不写。
  - 标记读取失败 → 本批相关行全部 deferred（`QUANTITY_MARKER_UNAVAILABLE`），**宁可晚缩也不误缩**；标记存在 → 本轮跳过缩量，等下一轮成功快照。
- **待确认结论**：① 不做同 scope 多张总量分配，保留执行期 `min` 兜底；② 策略单按实例投影，不按账号总持仓；③ 不给 `update_*_protective` 增加 scope 持仓上限（本轮只做单向收敛）；④ 审计名采用 `protective.quantity.sync`；⑤ 接受成交后即时快照节流带来的秒级延迟，周期对账兜底。
- **验收证据**：`r0f` 4313 passed / 0 failed / 0 error（458.73s）、定向 32 passed + 补充 5 passed、B020-01～13 PASS；证据 `backend/data/acceptance/202612/b020/`（及 `20261206/b020/`）。
- **残余**：① B020-14 真实 CTP 部分平仓 `BLOCKED(EXTERNAL)`（周日非交易时段/无 CTP），登记 `backlog.md §1.4 T3-B020`，非阻塞、不判代码失败；② 同 scope 多张 ARMED 单总量仍可能超配，靠执行期 `min` 兜底（§9 非目标）。
