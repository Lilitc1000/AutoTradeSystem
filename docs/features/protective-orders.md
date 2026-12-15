# 保护单（交易工作台 · 保护单 Tab）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

交易工作台「保护单」Tab 管理当前激活交易账号（或 admin 查看的 owner 作用域）的止损/止盈保护单
（移动止损已移除，改为“更新止损价”）：顶部是保护中/执行中/已平仓/失败统计，中部是状态/类型
筛选、分页列表，支持新建、编辑、撤销、OCO 组改价；类型筛选由后端 `kind` 服务端过滤，统计与列表
同一集合；每行最右「详情」打开只读详情弹窗
（策略维护单/旧 trailing/只读作用域均可打开，详情内不提供写操作）。保护单只减仓；不提供暂停/恢复操作，也不自动
轮询状态（由 Tab 激活/手动刷新/SSE 刷新信号驱动）。

**数据来源**

- 列表：`GET /api/protective-orders?account_id=<activeId>`，读取 `protective_orders` 表；支持 `status`/`kind`/`oco_group`/`page`/`limit` 服务端过滤与分页（`kind`/`oco_group` 与其它条件同一 SQL 链路，列表/total/统计同集合）。每行包含 `status`、`contract`、`account_id`、`position_direction`、`kind`、`trigger_price`、`trigger_when`、`quantity`、`trailing_mode`、`trail_distance`、`trail_reference`、`oco_group`、`instance_id`、`error`、`created_at` 等字段。
- 创建：`POST /api/protective-orders`，写 `protective_orders` 与 `audit_log`（action=`protective.create`）；初始状态 `ARMED`，`trigger_when` 由持仓方向+类型决定（多止损 `LTE`、多止盈 `GTE`，空反之）。
- 编辑：`PATCH /api/protective-orders/{id}`，仅 `ARMED` 可改触发价/数量/止损价；写 `audit_log`（action=`protective.update`）；策略维护的保护单后端锁死 409 `PROTECTIVE_STRATEGY_MANAGED`。
- 撤销：`POST /api/protective-orders/{id}/cancel`，仅 `ARMED` 可撤；状态改 `CANCELLED` 并写 `audit_log`（action=`protective.cancel`）。
- 触发执行：trade_gateway 的 `_protective_loop` 每 1s 扫描 `ARMED` 单；行情经 `QuoteSnapshotReader` 取执行源（SIM 读 TQ `md:last:{symbol}` 或整体切 CTP；LIVE 只读本账号 `md:ctp:last:{account_id}:{contract}`），要求快照不超过 120s、合约归一化后匹配、账号会话 ready、持仓数据可信；LIVE 无 CTP 行情只延后、不得用 TQ/品种价触发。满足触发条件后原子抢占 `ARMED→TRIGGERED`，OCO 同组兄弟单置 `CANCELLED`，再经 ExecutionService 平仓，状态进入 `EXECUTING`，最终 `FILLED`/`REJECTED`，部分成交/撤单未确认时剩余量可重新 `ARMED`。
- 移动止损已移除（`TRAILING_DEPRECATED`）；用户通过“更新止损价”PATCH 手动调整，只朝有利方向。
- 来源与隔离：列表按 owner 过滤（admin 例外）；页面只请求当前 `activeId` 的保护单；开仓单同时带止损+止盈时，后端 `_upsert_bracket` 自动生成 OCO 保护单，来源列显示“手动”或“策略 <instance_id>”。

**页面联动**

- 顶栏 `AccountSwitcher` 切换账号；切换时 Tab 清空旧行、关闭弹窗，再按新 `activeId` 刷新。
- `/market/:symbol` 下单面板的开仓单可附带止损/止盈，成交后在本 Tab 出现。
- 无激活账号时引导到 `/accounts`；旧 `/protective-orders` 深链直接 404。
- 工作台其他 Tab 的成交/订单事件会触发保护单 Tab 静默刷新当前页（保护单本身无 SSE）。

## 已知限制/例外

- **无暂停/恢复**：工作台保护单 Tab 只有新建/编辑/撤销，状态机只有 `ARMED`/`TRIGGERED`/`EXECUTING`/`FILLED`/`CANCELLED`/`REJECTED`，没有 `PAUSED`（`protective_order_service.py:30-32`、`features/protection/ProtectiveOrdersPanel.vue`）。
- **无自动刷新/SSE**：Tab 只在激活、手动刷新、账号切换或工作台刷新信号到达时拉列表；保护单触发后需手动刷新才可见（`features/protection/ProtectiveOrdersPanel.vue`）。
- **触发行情为合约级**：F-80 起经 `QuoteSnapshotReader` 取执行源并按合约归一化确认；LIVE 只读本账号 CTP、SIM 读 TQ/整体切 CTP，不再用品种级价格替代执行。
- **触发前置条件**：tick 超过 120s、账号会话未 ready、持仓数据不可信时，保护单保持 `ARMED` 并延后，页面不展示延后原因（`trade_gateway.py:2034-2096`、`106`）。
- **创建校验与数量边界**：创建/改价前校验品种元数据（未知品种 422 `INSTRUMENT_UNKNOWN`）、对应方向持仓（柜台快照优先，快照不可用 fail-closed）、触发价 tick 对齐与相对持仓均价边界；无持仓 409 `NO_POSITION`。数量后端只校验为正，不校验是否超过持仓：超过部分在触发时按柜台持仓截断；前端新建弹窗有“≤持仓”提示。
- **OCO 只能自动生成**：页面没有 `oco_group` 输入；只有开仓同时设置止损+止盈时由 `_upsert_bracket` 生成 OCO。管理侧按 `oco_group` 读取完整组后支持组改价，但不新增手动输入组号的入口。
- **仅 ARMED 可编辑/撤销**：`TRIGGERED`/`EXECUTING`/`FILLED`/`CANCELLED`/`REJECTED` 行不显示编辑/撤销按钮；后端对非 ARMED 返回 422。
- **行详情只读且与写权限解耦**：每行最右「详情」在策略维护单、旧 trailing、owner 只读作用域都可用；详情弹窗只展示字段，不提供改价/撤销。
- **创建/编辑失败提示**：新建弹窗错误渲染在弹窗内；单腿/ OCO 改价失败在二次确认弹窗内显示“未生效”并保留旧值。
- **统计与筛选口径**：统计条与列表使用同一 `status`/`kind` 服务端筛选，按作用域全量（最多 500 条）计算；列表与“共 N 条”为同一筛选后的 total，不再有“类型筛选仅作用于当前页”。
- **OCO 组改价 fail-closed 条件**：按 `oco_group` 读取完整组后，仅恰好 2 条、均为 `ARMED`、止损/止盈各一、均可编辑、无策略维护/旧 trailing 时才允许整组改价；任一条件不满足即提示原因并拒绝提交，绝不只更新半组。
- **列表分页**：R-26 起接后端 `page/limit/total`，工作台提供 20/50/100 三档；统计条按作用域全量（最多 500 条）并在超出时提示，不使用当前页冒充全量。
- **时间/错误字段展示有限**：只显示创建时间，不显示 `triggered_at`、`executed_order_id`、完整 `error`；失败信息仅 `title` 悬浮。
- **P2-01 admin 多 owner `activeId`**：admin 的 `activeId` 取账号列表第一个 `is_active`，可能不是当前 owner；本页会按该账号过滤。
- **请求超时**：列表/创建/编辑/撤销请求统一 15s 超时/`AbortSignal`，挂起会超时并显示友好中文错误（P2-03，`cb05621`）；页面级取消按钮仍属 U-07。
- **人工平仓到 0 自动撤销同 scope 保护单（F-10-P1，已实现）**：F-10 人工平仓任务 `COMPLETED` 且实时柜台持仓归零后，在同一事务内把同 `account_id + contract + position_direction`、`status='ARMED'` 且 `roll_plan_id IS NULL` 的保护单置 `CANCELLED`，逐行写 `protective.auto_cancel` 审计（`reason=MANUAL_CLOSE_FLAT`、`manual_close_task_id`）；命中范围含同 `oco_group` 兄弟单与策略维护单（单一策略一并撤）。只改 DB 状态、不写 `error`、**不撤交易所挂单**；scope 存在非终态 `RollPlan`（换月期）时整体跳过并留痕；0 行不写汇总审计。实现上复用柜台 flat sweep 同一个 helper（`cancel_flat_armed_protectives`，`target_scopes` 限定 task scope、`reason=MANUAL_CLOSE_FLAT`、`min_age_seconds=0`、`skip_all_roll_rows=True`、`write_audit=False` 由 `_finish` 同事务统一写审计），行为/审计契约不变。F-10 主结论仍 `DONE`；真实 CTP T3 待交易时段（`backlog.md` `F-10-P1`，证据 `backend/data/acceptance/20261126/f10p1/`）。
- **柜台持仓归零统一 sweep（F-10-P1-C，已实现）**：以**成功的柜台持仓快照**为权威，成交后即时快照（`_refresh_position_snapshot`，1s 节流）与 60s 周期对账（`_reconcile_session`）拿到快照后，调用 `protective_order_service.cancel_flat_armed_protectives` 按 scope=`account_id + contract + position_direction` 收敛：快照里该 scope 累计持仓 `> 0` 才算 active，不在 active 下的所有 `ARMED` 保护单置 `CANCELLED`（快照空列表 = 整账号 flat）。覆盖人工/策略（`instance_id` 非空）/保护单触发/外部终端等全部归零来源；实例停止但持仓仍在 → 不撤；其它账号/合约/反方向不受牵连；`TRIGGERED`/`EXECUTING`/`FILLED`/`CANCELLED`/`REJECTED` 不动；scope 命中非终态 `RollPlan`（old/new 合约）、或行 `roll_plan_id` 仍属于**非终态**计划 → 跳过并记 skipped（`ROLL_IN_PROGRESS`/`ROLL_ROW`）；计划已终态或不存在的残留 `roll_plan_id` 不再永久保护，按 flat scope 正常撤销（终态换月残留可被 sweep 清理）。只改 DB 状态、不写 `error`、**不调交易所撤单**，逐行写 `protective.auto_cancel` 审计（`reason=BROKER_FLAT_CONFIRMED`、`source=FILL_SNAPSHOT|RECONCILE_SNAPSHOT`、`snapshot_at`）；0 行不写审计、重复 sweep 幂等；查询失败/会话未 ready 绝不按 flat 处理，sweep 异常只告警下一轮重试。**新单宽限 30s**（`PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS`）：`created_at` 晚于 `now-30s` 的 ARMED 或 `created_at` 缺失时不撤，等下一轮成功快照再判断——成交后 CTP 持仓查询可能尚未反映新开仓，旧 flat 快照不得误撤 FillWriter 刚创建的保护单；宽限对所有来源一致（不按 `instance_id` 区分）。保护单触价但 `_protective_position` 确认 total<=0 时，`_check_protectives` 在 claim 前只取消当前行（`ARMED→CANCELLED`、`protective.result`、`reason=NO_POSITION_BEFORE_TRIGGER`，不写 `error`/不撤交易所单/不误撤其它行）。retained 账号的外部终端静默平仓不做周期轮询：重新激活/重连 resync 时 sweep，或触价时按上一句自动取消。不做历史孤儿单独清扫批次；不新增高频 CTP 查询。真实 CTP T3 同样待交易时段（`backlog.md` `F-10-P1`）。
- **部分平仓后保护单按剩余持仓缩量（B-020，已实现）**：与 flat sweep 共用同一成功柜台快照收敛点（成交后即时快照、单账号对账、周期对账三处），**同一事务内先** `cancel_flat_armed_protectives`（scope 归零→`CANCELLED`）**再** `sync_armed_protective_quantities`（active scope→按剩余持仓缩量），避免先缩后撤。手工单（`instance_id IS NULL`）口径=`account_id + contract_key + position_direction` 柜台累计持仓；策略单（`instance_id` 非空）口径=实例本地 trades 投影，会话未 resync 该组 deferred，绝不用账号持仓替代实例持仓。只缩不增（`quantity=min(旧量, 持仓)`）、同值幂等不写库；0 持仓不写 0（交 flat sweep 撤销）；OCO 组存在非 ARMED 腿整组跳过，组内取候选最小值后同值缩量；非终态换月 scope / 行跳过；目标行 `SELECT ... FOR UPDATE`。实际缩量逐行写 `audit_log(action=protective.quantity.sync)`（before/after/scope_quantity/source/snapshot_at）；快照缺 scope、实例持仓不可得或非法量 → deferred 并写限频 `RiskEvent(PROTECTIVE_QUANTITY_SYNC, P2, 60s)`，不猜不缩；收敛异常不拖垮成交/对账/触发。**宽限只认 `created_at`**（30s，缺失 fail-closed），成交扩量另由 `_upsert_bracket`/`upsert_bracket_from_fill`（含 resync）在数量扩大时写 Redis `{prefix}:protective:qty_expanded:<protective_id>`（TTL=30+30s；读取失败整批 deferred），**不得用 `updated_at`**（trailing/策略高频改价会持续刷新）。`_execute_protective` 的 `min(单量, 持仓)` 仍保留为执行期兜底；同 scope 多张 ARMED 单的总量分配仍是显式非目标。真实 CTP 部分平仓 T3 待交易时段（`backlog.md` `T3-B020`）。
- **撤销是本地状态变更**：保护单本身不是交易所挂单，撤销只把数据库状态改为 `CANCELLED`，不调用交易所撤单；与订单撤单不是同一链路。
