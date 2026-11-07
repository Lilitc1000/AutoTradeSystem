# 保护单（/protective-orders）功能基线
状态：技术处置 22/22 已归类，剩余 5 待场景确认/待复验

## 功能描述

`/protective-orders` 管理当前激活交易账号的止损/止盈/移动止损保护单：顶部是保护中/执行中/已平仓/失败统计，中部是状态/类型筛选和列表，支持新建、编辑、撤销。保护单只减仓；页面不提供暂停/恢复操作，也不自动轮询状态。

**数据来源**

- 列表：`GET /api/protective-orders?account_id=<activeId>`，读取 `protective_orders` 表；每行包含 `status`、`contract`、`account_id`、`position_direction`、`kind`、`trigger_price`、`trigger_when`、`quantity`、`trailing_mode`、`trail_distance`、`trail_reference`、`oco_group`、`instance_id`、`error`、`created_at` 等字段。
- 创建：`POST /api/protective-orders`，写 `protective_orders` 与 `audit_log`（action=`protective.create`）；初始状态 `ARMED`，`trigger_when` 由持仓方向+类型决定（多止损 `LTE`、多止盈 `GTE`，空反之）。
- 编辑：`PATCH /api/protective-orders/{id}`，仅 `ARMED` 可改触发价/数量/移动止损；写 `audit_log`（action=`protective.update`）。
- 撤销：`POST /api/protective-orders/{id}/cancel`，仅 `ARMED` 可撤；状态改 `CANCELLED` 并写 `audit_log`（action=`protective.cancel`）。
- 触发执行：trade_gateway 的 `_protective_loop` 每 1s 扫描 `ARMED` 单；行情取 Redis `md:last:{symbol}`（品种级快照，不是合约级），要求 tick 不超过 120s、账号会话 ready、持仓数据可信；满足触发条件后原子抢占 `ARMED→TRIGGERED`，OCO 同组兄弟单置 `CANCELLED`，再经 ExecutionService 平仓，状态进入 `EXECUTING`，最终 `FILLED`/`REJECTED`，部分成交/撤单未确认时剩余量可重新 `ARMED`。
- 移动止损：trade_gateway 按最新价推进 `trigger_price`/`trail_reference`，只朝有利方向移动；`TICKS` 按最小变动价位、`PERCENT` 按参考价百分比。
- 来源与隔离：列表按 owner 过滤（admin 例外）；页面只请求当前 `activeId` 的保护单；开仓单同时带止损+止盈时，后端 `_upsert_bracket` 自动生成 OCO 保护单，来源列显示“手动”或“策略 <instance_id>”。

**页面联动**

- 顶栏 `AccountSwitcher` 切换账号；切换时页面清空旧行、关闭弹窗，再按新 `activeId` 刷新。
- `/market/:symbol` 下单面板的开仓单可附带止损/止盈/移动止损，成交后在本页出现。
- 无激活账号时引导到 `/accounts`；本页不直接联动总览。

## 操作走查清单

| # | 操作 | 预期 | 用户判定 |
|---|---|---|---|
| 1 | 打开 `/protective-orders`（有激活账号）。 | 标题“保护单”、副标题“止损 / 止盈 / 移动止损 · 只减仓 · OCO · 账户与策略实例隔离”；统计条 4 项；状态/类型筛选；刷新/新建按钮可用。 | ⬜ 待场景确认（页面标题/统计未实测） |
| 2 | 在无激活账号状态打开本页。 | 空态“未激活交易账号，无法查看或创建保护单”+“前往交易账号页”；“新建保护单”按钮禁用；统计显示“--”；不发列表请求。 | ⬜ 待场景确认（未激活空态未实测） |
| 3 | 模拟账号列表接口失败。 | error alert“交易账号加载失败：…”+“重试”；列表清空；重试后恢复。 | ✅（D-05，待确认） |
| 4 | 模拟保护单列表接口失败。 | error alert 显示 API 错误+“重试”；旧行清空，不静默保留；重试后恢复。 | ✅（D-05，待确认） |
| 5 | 当前账号没有保护单。 | 显示“暂无保护单”；“共 0 条”。 | ⬜ 待场景确认（空列表态未实测） |
| 6 | 查看列表字段。 | 状态 tag（保护中/已触发/执行中/已平仓/已撤销/失败）；合约+账号名；方向多/空；类型止损/止盈；触发条件“最新 ≤/≥ 价格”及移动参考；数量；移动止损（—/N tick/N%）；来源“策略 xxx”或“手动”+OCO；创建时间 MM-DD HH:mm；有 `error` 时显示“失败信息”悬浮提示。 | ✅（D-03，待确认） |
| 7 | 使用状态/类型筛选。 | 表格按筛选过滤；“共 N 条”为筛选后数量；统计条仍为全部行的统计（当前行为）。 | ⬜ 待场景确认（筛选口径未实测） |
| 8 | 点击“新建保护单”。 | 弹窗打开；交易账号固定为当前激活账号（不可切换）；合约输入、持仓方向、类型、触发价、数量、移动止损（仅止损可用；止盈时禁用）、移动距离（非 NONE 时显示）；提示“止损/止盈只能减少持仓；移动止损只支持止损，且只朝有利方向移动。” | ❌ FAIL（R-12：显示交易账号名、字段同排、合约手输） |
| 9 | 新建时留空合约，或填写触发价/数量 ≤0、止盈+移动止损、移动距离缺失。 | 分别提示“请填写合约”“触发价和数量必须为正”“移动止损只能用于止损”“请填写移动止损距离”；错误显示在页面 alert，弹窗不关闭（当前错误可能被弹窗遮挡，见已知限制）。 | ⏸（D-05；期望：错误提示 5–8s 自动消失/可关闭，文案友好；待确认） |
| 10 | 填写合法参数并点“创建”。 | 保存按钮 loading；成功后弹窗关闭、toast“保护单已创建”、列表刷新出现“保护中”行；后端写 `protective_orders` 与 `audit_log`（action=`protective.create`）。 | ✅ PASS（crud-20261106-0138/A*：创建成功并审计） |
| 11 | 模拟创建接口返回 422/404。 | 后端错误显示在页面 alert；弹窗保留；列表不变（当前错误显示在弹窗后方，见已知限制）。 | ⏸（D-05；期望：错误提示 5–8s 自动消失/可关闭，文案友好；待确认） |
| 12 | 对“保护中”行点“编辑”，修改触发价/数量/移动止损后保存。 | 弹窗预填当前值；保存 loading；成功 toast“保护单已更新”并刷新；失败显示错误（如已触发/已撤销不能修改、移动止损只能朝有利方向移动）。 | ✅ PASS（crud A*：PATCH 编辑正常） |
| 13 | 对“保护中”行点“撤销”。 | 弹出浏览器确认框“撤销 <合约> 的止损/止盈保护单？”；取消不发请求；确认成功 toast“已撤销”、状态变“已撤销”；失败显示后端错误（非 ARMED 返回 422）；撤销按钮无 loading（当前行为）。 | ✅ PASS（crud A*：撤销正常） |
| 14 | 观察触发后的状态流转（需真实持仓、会话可用、行情满足条件）。 | trade_gateway 将 ARMED→TRIGGERED→EXECUTING→FILLED/REJECTED；部分成交/撤单未确认时剩余量重新 ARMED；页面不自动刷新，需点“刷新”才能看到状态变化。 | ⏸ BLOCKED（需真实持仓/行情时段，B-002/E-03） |
| 15 | 观察 OCO。 | 同一 `oco_group` 的兄弟保护单在一单触发后自动变“已撤销”；列表“来源”列显示“OCO”；页面没有手动设置 OCO 的输入（OCO 由开仓同时设置止损+止盈自动生成）。 | ❌ FAIL（F-67/R-12：OCO 只能开仓自动生成，无手动 OCO） |
| 16 | 观察移动止损。 | ARMED 止损单按 TICKS/PERCENT 推进 `trigger_price`，只朝有利方向；列表“触发条件”显示“最新 ≤/≥ 价格 / 参考 参考价”；页面不自动刷新，需手动刷新。 | ❌ FAIL（R-08/F-68：应移除移动止损，改更新止损价） |
| 17 | 顶栏切换交易账号。 | 旧账号行立即清空、弹窗关闭、按新 `activeId` 重新加载；旧行不残留；切换失败时恢复原账号。 | ❌ FAIL（F-99：切账号列表无 epoch，旧账号响应可覆盖） |
| 18 | 点击“刷新”。 | 重新拉取当前账号列表；loading spinner；失败清空+error+重试。 | ⬜ 待场景确认（手动刷新未实测） |
| 19 | 在本页寻找“暂停/恢复”。 | 当前页面没有暂停/恢复操作，只有新建/编辑/撤销；状态机没有 `PAUSED` 状态（见已知限制）。 | ✅ PASS（记录现状：无暂停/恢复，状态机无 PAUSED） |
| 20 | 创建任意合约或超过当前持仓数量的保护单。 | 后端只校验账号归属和正数，不校验合约是否存在、是否有对应持仓、数量是否超过持仓；触发时无持仓会 `REJECTED`，数量超过持仓会按柜台持仓截断（当前行为，见已知限制）。 | ❌ FAIL（F-06：不校验合约/持仓/数量） |
| 21 | 普通用户/管理员分别查看。 | 普通用户仅见本人 owner 的保护单；按不属于本人的 `account_id` 过滤返回 404；管理员可见全部，但页面按当前 `activeId` 过滤（见已知限制）。 | ✅ PASS（多用户读隔离 PASS，保护单互不可见） |
| 22 | 观察列表时间与失败信息。 | 只显示创建时间（MM-DD HH:mm），不显示 `triggered_at`/`executed_order_id`/完整 `error`；失败信息仅悬浮提示（当前行为）。 | ✅ PASS（记录现状：仅创建时间/错误悬浮，见已知限制） |

## 已知限制/例外

- **无暂停/恢复**：页面只有新建/编辑/撤销，状态机只有 `ARMED`/`TRIGGERED`/`EXECUTING`/`FILLED`/`CANCELLED`/`REJECTED`，没有 `PAUSED`；派发要求中的“暂停/恢复”当前无实现，不能生成对应基线条目（`protective_order_service.py:30-32`、`ProtectiveOrdersView.vue:46-53`、`409-411`）。
- **无自动刷新/SSE**：页面只在挂载、手动刷新、账号切换时拉列表；保护单触发/移动止损推进后必须手动刷新才可见（`ProtectiveOrdersView.vue:145-171`、`300-303`）。
- **触发行情为品种级**：trade_gateway 从 Redis `md:last:{symbol}` 取最新价，不是合约级行情；跨月价差可能影响触发价（P2-09），本轮不重复判 ❌。
- **触发前置条件**：tick 超过 120s、账号会话未 ready、持仓数据不可信时，保护单保持 `ARMED` 并延后，页面不展示延后原因（`trade_gateway.py:2034-2096`、`106`）。
- **创建不校验合约/持仓/数量**：可创建无效合约、无对应持仓或数量超过持仓的保护单；触发时无持仓 `REJECTED`，超过持仓按柜台持仓截断（`protective_order_service.py:110-190`、`trade_gateway.py:2120-2126`）。
- **OCO 只能自动生成**：页面没有 `oco_group` 输入；只有开仓同时设置止损+止盈时由 `_upsert_bracket` 生成 OCO，列表只读展示。
- **仅 ARMED 可编辑/撤销**：`TRIGGERED`/`EXECUTING`/`FILLED`/`CANCELLED`/`REJECTED` 行不显示编辑/撤销按钮；后端对非 ARMED 返回 422。
- **创建/编辑失败提示被弹窗遮挡**：`error` 写在页面级 alert，但失败时弹窗保持打开，遮罩会挡住错误；用户可能看不到失败原因（`ProtectiveOrdersView.vue:240-244`、`332-337`、`420-458`）。
- **统计与筛选口径不同**：统计条按全部行计算，表格与“共 N 条”按筛选结果计算（`ProtectiveOrdersView.vue:76-81`、`350`）。
- **列表无分页**：后端返回当前账号全部保护单，页面一次性渲染；数量多时没有分页/虚拟滚动。
- **时间/错误字段展示有限**：只显示创建时间，不显示 `triggered_at`、`executed_order_id`、完整 `error`；失败信息仅 `title` 悬浮。
- **P2-01 admin 多 owner `activeId`**：admin 的 `activeId` 取账号列表第一个 `is_active`，可能不是当前 owner；本页会按该账号过滤，本轮不重复判 ❌。
- **P2-03 请求无客户端超时**：列表/创建/编辑/撤销请求挂起时可能长时间 loading；本轮不重复判 ❌。
- **真实触发链路**：B-002 真实探针建仓→系统平仓为 BLOCKED(SimNow 时段)；B-006 CFFEX/INE 正式时段复测为 BLOCKED(时段)，非交易时段失败不计代码错误；两项本轮不重复判 ❌。
- **撤销是本地状态变更**：保护单本身不是交易所挂单，撤销只把数据库状态改为 `CANCELLED`，不调用交易所撤单；与订单撤单不是同一链路。
