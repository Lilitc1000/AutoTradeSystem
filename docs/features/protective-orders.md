# 保护单（/protective-orders）功能基线

> **需求状态以 `docs/features/requirements/current.md` 为准**（相关条目：R-08/R-12/F-06/F-99 等）。
> 本文只描述当前行为与证据，不标需求 DONE/PARTIAL；历史验收记录见 git。

> 当前代码事实（2026-11-14 更新）：保护单真实触发/OCO 已复验；移动止损已移除（R-08）；自动状态审计已接（F-07，`021a050`）；账号切换竞态已修（F-99）。

## 功能描述

`/protective-orders` 管理当前激活交易账号的止损/止盈保护单（移动止损已移除，改为“更新止损价”）：顶部是保护中/执行中/已平仓/失败统计，中部是状态/类型筛选和列表，支持新建、编辑、撤销。保护单只减仓；页面不提供暂停/恢复操作，也不自动轮询状态。

**数据来源**

- 列表：`GET /api/protective-orders?account_id=<activeId>`，读取 `protective_orders` 表；每行包含 `status`、`contract`、`account_id`、`position_direction`、`kind`、`trigger_price`、`trigger_when`、`quantity`、`trailing_mode`、`trail_distance`、`trail_reference`、`oco_group`、`instance_id`、`error`、`created_at` 等字段。
- 创建：`POST /api/protective-orders`，写 `protective_orders` 与 `audit_log`（action=`protective.create`）；初始状态 `ARMED`，`trigger_when` 由持仓方向+类型决定（多止损 `LTE`、多止盈 `GTE`，空反之）。
- 编辑：`PATCH /api/protective-orders/{id}`，仅 `ARMED` 可改触发价/数量/止损价；写 `audit_log`（action=`protective.update`）；策略维护的保护单后端锁死 409 `PROTECTIVE_STRATEGY_MANAGED`。
- 撤销：`POST /api/protective-orders/{id}/cancel`，仅 `ARMED` 可撤；状态改 `CANCELLED` 并写 `audit_log`（action=`protective.cancel`）。
- 触发执行：trade_gateway 的 `_protective_loop` 每 1s 扫描 `ARMED` 单；行情经 `QuoteSnapshotReader` 取执行源（SIM 读 TQ `md:last:{symbol}` 或整体切 CTP；LIVE 只读本账号 `md:ctp:last:{account_id}:{contract}`），要求快照不超过 120s、合约归一化后匹配、账号会话 ready、持仓数据可信；LIVE 无 CTP 行情只延后、不得用 TQ/品种价触发。满足触发条件后原子抢占 `ARMED→TRIGGERED`，OCO 同组兄弟单置 `CANCELLED`，再经 ExecutionService 平仓，状态进入 `EXECUTING`，最终 `FILLED`/`REJECTED`，部分成交/撤单未确认时剩余量可重新 `ARMED`。
- 移动止损已移除（`TRAILING_DEPRECATED`）；用户通过“更新止损价”PATCH 手动调整，只朝有利方向。
- 来源与隔离：列表按 owner 过滤（admin 例外）；页面只请求当前 `activeId` 的保护单；开仓单同时带止损+止盈时，后端 `_upsert_bracket` 自动生成 OCO 保护单，来源列显示“手动”或“策略 <instance_id>”。

**页面联动**

- 顶栏 `AccountSwitcher` 切换账号；切换时页面清空旧行、关闭弹窗，再按新 `activeId` 刷新。
- `/market/:symbol` 下单面板的开仓单可附带止损/止盈，成交后在本页出现。
- 无激活账号时引导到 `/accounts`；本页不直接联动总览。

## 操作走查清单

| # | 操作 | 预期 | 现状与证据 |
|---|---|---|---|
| 1 | 打开 `/protective-orders`（有激活账号）。 | 标题“保护单”、副标题“止损 / 止盈 · 只减仓 · OCO · 账户与策略实例隔离”；统计条 4 项；状态/类型筛选；刷新/新建按钮可用。 | 现状如左侧所述；页面标题/统计未实测。 |
| 2 | 在无激活账号状态打开本页。 | 空态“未激活交易账号，无法查看或创建保护单”+“前往交易账号页”；“新建保护单”按钮禁用；统计显示“--”；不发列表请求。 | 现状如左侧所述；未激活空态未实测。 |
| 3 | 模拟账号列表接口失败。 | error alert“交易账号加载失败：…”+“重试”；列表清空；重试后恢复。 | 现状如左侧所述；D-05 反馈待确认。 |
| 4 | 模拟保护单列表接口失败。 | error alert 显示 API 错误+“重试”；旧行清空，不静默保留；重试后恢复。 | 现状如左侧所述；D-05 反馈待确认。 |
| 5 | 当前账号没有保护单。 | 显示“暂无保护单”；“共 0 条”。 | 现状如左侧所述；空列表态未实测。 |
| 6 | 查看列表字段。 | 状态 tag（保护中/已触发/执行中/已平仓/已撤销/失败）；合约；方向多/空；类型止损/止盈；触发条件“最新 ≤/≥ 价格”；数量；来源“策略 xxx”或“手动”+OCO；创建时间；有 `error` 时显示失败信息。移动止损列已移除。 | 现状如左侧所述；W12-B 真实触发/OCO 已复验（`7210f1d`）。 |
| 7 | 使用状态/类型筛选。 | 表格按筛选过滤；“共 N 条”为筛选后数量；统计条仍为全部行的统计（当前行为）。 | 现状如左侧所述；筛选口径未实测。 |
| 8 | 点击“新建保护单”。 | 弹窗打开；不显示交易账号名；每行一个字段；合约下拉（按品种分组）、持仓方向只读、类型止损/止盈、触发价、数量；无移动止损控件；提示只减仓。 | 现状如左侧所述；R-12 已交付（`7210f1d`）。 |
| 9 | 新建时留空合约、触发价/数量非法、数量超过持仓。 | 弹窗内联校验提示（合约必填、触发价按 tick 对齐、数量为正且不超过持仓）；后端另校验品种元数据（未知品种 422 `INSTRUMENT_UNKNOWN`）、触发价 tick 对齐与相对持仓均价边界（422）；无对应方向持仓 409 `NO_POSITION`，柜台持仓快照不可用则 fail-closed（404 `POSITION_UNAVAILABLE`），错误显示在页面 alert。后端数量只校验为正，不校验是否超过持仓。移动止损控件已移除。 | 现状如左侧所述；C07 校验/409 已接，R-08 已移除移动止损。 |
| 10 | 填写合法参数并点“创建”。 | 保存按钮 loading；成功后弹窗关闭、toast“保护单已创建”、列表刷新出现“保护中”行；后端写 `protective_orders` 与 `audit_log`（action=`protective.create`）。 | 现状如左侧所述；创建成功并审计走查通过。 |
| 11 | 模拟创建接口返回 422/404/409。 | 后端错误显示在页面 alert；弹窗保留；列表不变（本页错误仍在页面级 alert，F-30 未覆盖保护单）。 | 现状如左侧所述；F-30 记录保护单弹窗内错误未覆盖。 |
| 12 | 对“保护中”行点“编辑”，修改触发价/数量后保存。 | 弹窗预填当前值；保存 loading；成功 toast“保护单已更新”并刷新；失败显示错误（如已触发/已撤销不能修改、策略维护单 409 `PROTECTIVE_STRATEGY_MANAGED`）。 | 现状如左侧所述；PATCH 编辑正常，策略单锁死 409。 |
| 13 | 对“保护中”行点“撤销”。 | 弹出浏览器确认框“撤销 <合约> 的止损/止盈保护单？”；取消不发请求；确认成功 toast“已撤销”、状态变“已撤销”；失败显示后端错误（非 ARMED 返回 422）；撤销按钮无 loading（当前行为）。 | 现状如左侧所述；撤销走查通过。 |
| 14 | 观察触发后的状态流转。 | trade_gateway 将 ARMED→TRIGGERED→EXECUTING→FILLED/REJECTED；部分成交/撤单未确认时剩余量重新 ARMED；331 rb STOP_LOSS 真实触发 FILLED、TP OCO 自动 CANCELLED（2026-11-11）。自动状态变更（trigger/OCO cancel/rearm/result）已写 `audit_log`（F-07，`021a050`）。 | 现状如左侧所述；真实触发/OCO 已复验。 |
| 15 | 观察/创建 OCO。 | 同一 `oco_group` 的兄弟保护单在一单触发后自动变“已撤销”；列表“来源”列显示“OCO”；新建弹窗可同时设置止损+止盈生成 OCO 组，并支持分别更新止损价/止盈价。 | 现状如左侧所述；F-67 真实 OCO 撤销/改价复验通过。 |
| 16 | 更新止损价（替代移动止损）。 | 操作列“更新止损价”，输入新价或拖线 → 二次确认 → `PATCH trigger_price`；成功即时更新，失败保留旧值；策略维护的保护单只读（409 `PROTECTIVE_STRATEGY_MANAGED`）。 | 现状如左侧所述；R-08/S-06 单腿与 OCO 组 PATCH 读回通过。 |
| 17 | 顶栏切换交易账号。 | 旧账号行立即清空、弹窗关闭、按新 `activeId` 重新加载；页面用请求序号 + `activeId` 双校验丢弃旧账号在途响应；旧行不残留。 | 现状如左侧所述；F-99 修复（D 批复验 E2E 14 passed）。 |
| 18 | 点击“刷新”。 | 重新拉取当前账号列表；loading spinner；失败清空+error+重试。 | 现状如左侧所述；刷新/错误/重试已实现。 |
| 19 | 在本页寻找“暂停/恢复”。 | 当前页面没有暂停/恢复操作，只有新建/编辑/撤销；状态机没有 `PAUSED` 状态。 | 现状如左侧所述；无暂停/恢复，状态机无 PAUSED。 |
| 20 | 创建任意合约或超过当前持仓数量的保护单。 | 新建前要求合约有品种元数据（未知品种 422）、存在对应方向持仓（否则 409 `NO_POSITION`；柜台快照优先，快照不可用 fail-closed），触发价按 tick 对齐并校验相对持仓均价边界；数量前端限制不超过持仓，后端只校验为正，超过持仓时触发按柜台持仓截断。 | 现状如左侧所述；F-06 无持仓 409 已接。 |
| 21 | 普通用户/管理员分别查看。 | 普通用户仅见本人 owner 的保护单；按不属于本人的 `account_id` 过滤返回 404；管理员可见全部，但页面按当前 `activeId` 过滤（见已知限制）。 | 现状如左侧所述；多用户读隔离走查通过。 |
| 22 | 观察列表时间与失败信息。 | 只显示创建时间（MM-DD HH:mm），不显示 `triggered_at`/`executed_order_id`/完整 `error`；失败信息仅悬浮提示（当前行为）。 | 现状如左侧所述；仅创建时间/错误悬浮。 |

## 已知限制/例外

- **无暂停/恢复**：页面只有新建/编辑/撤销，状态机只有 `ARMED`/`TRIGGERED`/`EXECUTING`/`FILLED`/`CANCELLED`/`REJECTED`，没有 `PAUSED`（`protective_order_service.py:30-32`、`ProtectiveOrdersView.vue:46-53`、`409-411`）。
- **无自动刷新/SSE**：页面只在挂载、手动刷新、账号切换时拉列表；保护单触发后需手动刷新才可见（`ProtectiveOrdersView.vue`）。
- **触发行情为合约级**：F-80 起经 `QuoteSnapshotReader` 取执行源并按合约归一化确认；LIVE 只读本账号 CTP、SIM 读 TQ/整体切 CTP，不再用品种级价格替代执行。
- **触发前置条件**：tick 超过 120s、账号会话未 ready、持仓数据不可信时，保护单保持 `ARMED` 并延后，页面不展示延后原因（`trade_gateway.py:2034-2096`、`106`）。
- **创建校验与数量边界**：创建/改价前校验品种元数据（未知品种 422 `INSTRUMENT_UNKNOWN`）、对应方向持仓（柜台快照优先，快照不可用 fail-closed）、触发价 tick 对齐与相对持仓均价边界；无持仓 409 `NO_POSITION`。数量后端只校验为正，不校验是否超过持仓：超过部分在触发时按柜台持仓截断；前端新建弹窗有“≤持仓”提示。
- **OCO 只能自动生成**：页面没有 `oco_group` 输入；只有开仓同时设置止损+止盈时由 `_upsert_bracket` 生成 OCO，列表只读展示。
- **仅 ARMED 可编辑/撤销**：`TRIGGERED`/`EXECUTING`/`FILLED`/`CANCELLED`/`REJECTED` 行不显示编辑/撤销按钮；后端对非 ARMED 返回 422。
- **创建/编辑失败提示被弹窗遮挡**：`error` 写在页面级 alert，但失败时弹窗保持打开，遮罩会挡住错误；用户可能看不到失败原因（`ProtectiveOrdersView.vue:240-244`、`332-337`、`420-458`）。
- **统计与筛选口径不同**：统计条按全部行计算，表格与“共 N 条”按筛选结果计算（`ProtectiveOrdersView.vue:76-81`、`350`）。
- **列表无分页**：后端返回当前账号全部保护单，页面一次性渲染；数量多时没有分页/虚拟滚动。
- **时间/错误字段展示有限**：只显示创建时间，不显示 `triggered_at`、`executed_order_id`、完整 `error`；失败信息仅 `title` 悬浮。
- **P2-01 admin 多 owner `activeId`**：admin 的 `activeId` 取账号列表第一个 `is_active`，可能不是当前 owner；本页会按该账号过滤。
- **请求超时**：列表/创建/编辑/撤销请求统一 15s 超时/`AbortSignal`，挂起会超时并显示友好中文错误（P2-03，`cb05621`）；页面级取消按钮仍属 U-07。
- **真实触发链路**：B-002/B-006 与 S-05/S-06 真实止损触发/OCO 已于 2026-11-11 复验（`7210f1d`）。
- **人工平仓到 0 自动撤销同 scope 保护单（F-10-P1，已实现）**：F-10 人工平仓任务 `COMPLETED` 且实时柜台持仓归零后，在同一事务内把同 `account_id + contract + position_direction`、`status='ARMED'` 且 `roll_plan_id IS NULL` 的保护单置 `CANCELLED`，逐行写 `protective.auto_cancel` 审计（`reason=MANUAL_CLOSE_FLAT`、`manual_close_task_id`）；命中范围含同 `oco_group` 兄弟单与策略维护单（单一策略一并撤）。只改 DB 状态、不写 `error`、**不撤交易所挂单**；scope 存在非终态 `RollPlan`（换月期）时整体跳过并留痕；0 行不写汇总审计。实现上复用柜台 flat sweep 同一个 helper（`cancel_flat_armed_protectives`，`target_scopes` 限定 task scope、`reason=MANUAL_CLOSE_FLAT`、`min_age_seconds=0`、`skip_all_roll_rows=True`、`write_audit=False` 由 `_finish` 同事务统一写审计），行为/审计契约不变。F-10 主结论仍 `DONE`；真实 CTP T3 待交易时段（`backlog.md` `F-10-P1`，证据 `backend/data/acceptance/20261126/f10p1/`）。
- **柜台持仓归零统一 sweep（F-10-P1-C，已实现）**：以**成功的柜台持仓快照**为权威，成交后即时快照（`_refresh_position_snapshot`，1s 节流）与 60s 周期对账（`_reconcile_session`）拿到快照后，调用 `protective_order_service.cancel_flat_armed_protectives` 按 scope=`account_id + contract + position_direction` 收敛：快照里该 scope 累计持仓 `> 0` 才算 active，不在 active 下的所有 `ARMED` 保护单置 `CANCELLED`（快照空列表 = 整账号 flat）。覆盖人工/策略（`instance_id` 非空）/保护单触发/外部终端等全部归零来源；实例停止但持仓仍在 → 不撤；其它账号/合约/反方向不受牵连；`TRIGGERED`/`EXECUTING`/`FILLED`/`CANCELLED`/`REJECTED` 不动；scope 命中非终态 `RollPlan`（old/new 合约）、或行 `roll_plan_id` 仍属于**非终态**计划 → 跳过并记 skipped（`ROLL_IN_PROGRESS`/`ROLL_ROW`）；计划已终态或不存在的残留 `roll_plan_id` 不再永久保护，按 flat scope 正常撤销（终态换月残留可被 sweep 清理）。只改 DB 状态、不写 `error`、**不调交易所撤单**，逐行写 `protective.auto_cancel` 审计（`reason=BROKER_FLAT_CONFIRMED`、`source=FILL_SNAPSHOT|RECONCILE_SNAPSHOT`、`snapshot_at`）；0 行不写审计、重复 sweep 幂等；查询失败/会话未 ready 绝不按 flat 处理，sweep 异常只告警下一轮重试。**新单宽限 30s**（`PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS`）：`created_at` 晚于 `now-30s` 的 ARMED 或 `created_at` 缺失时不撤，等下一轮成功快照再判断——成交后 CTP 持仓查询可能尚未反映新开仓，旧 flat 快照不得误撤 FillWriter 刚创建的保护单；宽限对所有来源一致（不按 `instance_id` 区分）。保护单触价但 `_protective_position` 确认 total<=0 时，`_check_protectives` 在 claim 前只取消当前行（`ARMED→CANCELLED`、`protective.result`、`reason=NO_POSITION_BEFORE_TRIGGER`，不写 `error`/不撤交易所单/不误撤其它行）。retained 账号的外部终端静默平仓不做周期轮询：重新激活/重连 resync 时 sweep，或触价时按上一句自动取消。不做历史孤儿单独清扫批次；不新增高频 CTP 查询。真实 CTP T3 同样待交易时段（`backlog.md` `F-10-P1`）。
- **撤销是本地状态变更**：保护单本身不是交易所挂单，撤销只把数据库状态改为 `CANCELLED`，不调用交易所撤单；与订单撤单不是同一链路。
