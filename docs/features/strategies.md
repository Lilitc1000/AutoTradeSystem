# 策略库（/strategies）功能基线
状态：W12-C2 DONE（已提交 `e0cf3d1`）；W12-D 全量门禁 PASS；策略列表/详情分离、版本删除、R-10、状态/类型中文化已实现；F-22/F-23/F-24/F-53/F-99 已随 W12-D/D 批落地

> 2026-11-12 按当前代码事实更新：列表与详情已分离（`StrategiesView` + `StrategyDetailView`），
> 实例不再选择 SHADOW/SIM/LIVE，启动时绑定当前激活交易账号；R-10 默认单品种 30% / 总持仓 90%。

## 功能描述

`/strategies` 是策略库工作台：列表显示策略与启停状态，点击进入详情；详情展示代码编辑器、不可变版本历史（可查看/切换/删除）与运行实例，支持保存新版本、创建实例、批量启停和查看实例日志。代码执行由 `strategy_core --from-db` supervisor 在每实例 bwrap 沙箱内完成，本页只做管理与状态展示。

**数据来源**

- 策略列表：`GET /api/strategies`（`StrategiesView.vue:59-75` → `api/strategies.ts`）；后端按 `created_at desc` 返回 `id`/`strategy_id`/`name`/`type`/`universe`/`status`/`created_at`；普通用户只看本人，管理员看全部（`strategy_service.py:173-181`）。
- 策略详情：`GET /api/strategies/{strategy_id}`；返回当前 `code`、`params_schema` 与全部 `versions`（每版含 `version`/`params`/`code`/`code_hash`/`params_schema`/`changelog`/`created_at`）。
- 新建策略：`POST /api/strategies`；服务端 `validate_strategy_code` 做语法/导入白名单校验，写入策略与版本 1（changelog「初始版本」），状态 `READY`。
- 新版本：`POST /api/strategies/{strategy_id}/versions`；只增不改，同时更新策略当前 `code`/`params_schema`。
- 实例列表：`GET /api/strategies/instances`；返回 `instance_id`/`strategy_pk`/`param_version`/`status`/`subscriptions`/`capital_slice`/`last_bar_ts`/`last_heartbeat_at`/`last_error` 等；实例启动时绑定当前激活交易账号，由账号环境决定仿真/实盘，不再由用户选择模式。
- 新建实例：`POST /api/strategies/{strategy_id}/instances`；实例初始状态 `STOPPED`，版本必须存在，订阅格式 `symbol@interval`，`capital_slice` 必须为正。
- 启动/停止：`POST /api/strategies/instances/{instance_id}/start|stop`（详情页支持批量）；启动只置 `STARTING`，实际执行由 supervisor 在 2s 巡检窗口内拉起；停止立即置 `STOPPED`，supervisor 下一轮取消沙箱任务。无激活账号时允许创建 STOPPED 实例，但启动被拒。
- 日志：`GET /api/strategies/instances/{instance_id}/logs?limit=200`；后端按 `ts desc` 返回最近记录（最多 500 条），前端原序展示（最新在上）。
- 权限与配额：普通用户创建策略/版本/实例受 `quota_service.py` 配额（策略数、单策略版本数、实例数、实盘实例数、订阅品种数）约束；绑定实盘账号的实例还需 `live_enabled`；管理员绕过配额。表单内错误用中文文案展示，不显示 API 原文。
- 删除：`DELETE /api/strategies/{id}`、`DELETE /api/strategies/{id}/versions/{n}` 与 `DELETE /api/strategies/instances/{id}`；运行中实例禁止切换/删除版本、禁止删除实例（409 `INSTANCE_RUNNING`）；被实例或回测引用的版本/策略由后端拒绝；删除二次确认。
- 日志归属与删除：`strategy_logs` 只按 `instance_id` 关联且无外键，删除实例时在同一事务内显式清理该实例日志；删除策略/版本不改动日志（删策略要求实例数为 0，历史孤儿日志无策略归属、保留不动）。历史订单/成交/信号/风险事件是账本与审计，不随实例删除。
- R-10：策略级单品种保证金占比默认 **30%**、总持仓占比默认 **90%**；策略版本可通过 `params.risk` 覆盖；手工单不受 R-10 限制；实例启动时冻结 `risk_limits`，超限报单拒绝并落审计。
- 恢复：supervisor 重启/巡检时加载 `STARTING`/`RECOVERING`/`RUNNING` 实例；恢复模式只允许保护性平仓，事故写 `strategy_logs` 与 `audit_log`（`strategy_core.py:220-260`、`404-475`）。

**页面联动**

- 顶栏 `AccountSwitcher` 切换账号会影响实例启动时绑定的交易账号；实例运行中切换账号会被 supervisor 置 `STOPPED` 并记 P0 RiskEvent（设计行为）。
- 实例启动/停止写 `audit_log`（`strategy.start`/`strategy.stop`）；崩溃恢复写 `strategy.crash`/`strategy.recover`。
- 状态与类型中文化：实例状态（如 `STOPPED`→“已停止”）、策略类型（`USER/SYSTEM`）在页面显示中文，不暴露内部枚举。
- 本页不提供回测；策略版本可在 `/backtest` 作为回测输入选择。

## 操作走查清单

| # | 操作 | 预期 | 用户判定 |
|---|---|---|---|
| 1 | 登录后打开 `/strategies`。 | 页面标题「策略库」、副标题、右上「刷新」「新建策略」；左侧「策略」卡片列出策略（名称、状态 tag、ID、绑定品种），右侧默认自动选中第一条并显示详情；页面顶部有沙箱/权限说明 alert（`StrategiesView.vue:332-390`）。 | ⬜ 待场景确认（页面结构未实测） |
| 2 | 当前用户没有任何策略。 | 左侧显示「还没有策略」；右侧显示「选择左侧策略查看详情」；「新建策略」仍可用（`GET /api/strategies` 返回空数组）。 | ⬜ 待场景确认（无策略空态未实测） |
| 3 | 模拟策略列表接口失败。 | 页面顶部出现 error alert（可关闭，无重试按钮）；左侧保留上一次列表或保持空态；详情区不自动清空（`StrategiesView.vue:59-75`、`349-351`）。 | ✅（D-05，待确认） |
| 4 | 查看选中策略的详情。 | 详情页显示策略名称、类型（中文）、当前版本；左侧历史版本按 v 倒序，可查看/切换/删除（运行中禁止）；中间代码编辑器展示当前版本代码；右侧展示检查/保存新版本/启停与 R-10 配置；列表 tag 为策略状态（通常 `READY`/中文），不是实例运行状态。 | ✅（W12-C2 已提交 `e0cf3d1`；D 批复验） |
| 5 | 点击左侧另一条策略。 | 进入对应策略详情并重新拉取详情；切换请求带序号/旧响应丢弃，快速连续切换不会被旧响应覆盖；失败在页面内提示。 | ✅（F-23 已随 W12-D 提交 `021a050`） |
| 6 | 点击右上「刷新」。 | 同时刷新策略列表、当前详情与实例列表；轮询/刷新静默，不出现周期性 spinner。 | ✅（F-22 已随 W12-D 提交 `021a050`） |
| 7 | 点击「新建策略」，填写名称、品种、schema/参数 JSON、代码后提交。 | 弹窗字段齐全，代码预填示例；「取消」不发请求；名称/代码为空时前端提示；成功后 toast「策略已创建，版本 1 已冻结」，弹窗关闭，列表与详情刷新，版本列表出现 v1「初始版本」（`submitCreate`）。 | ✅ PASS（strategy-20261106-0137：策略/版本创建正常） |
| 8 | 新建策略时留空名称/代码、JSON 不是对象，或后端校验失败（语法/导入白名单）。 | 错误写入页面级 error alert，弹窗保持打开；弹窗遮罩会挡住顶部错误，用户可能看不到失败原因（当前行为，见已知限制）。 | ⏸（D-05；期望：错误提示 5–8s 自动消失/可关闭，文案友好；待确认） |
| 9 | 对选中策略点击「保存新版本」。 | 弹窗预填当前代码、最新版本的参数 JSON 与 schema，changelog 可空；保存成功 toast「新版本已保存」，版本号 +1，当前代码与 `params_schema` 更新，版本列表倒序显示新版本（`openVersion`/`submitVersion`）。 | ✅ PASS（strategy-20261106-0137：保存新版本正常） |
| 10 | 查看版本语义与配额。 | 历史版本只读、可查看/切换，删除需二次确认；运行中或被实例/回测引用的版本禁止删除；旧实例保持创建时绑定的 `param_version`，不自动跟随新版本；普通用户超配额时后端拒绝并显示中文错误。 | ✅（W12-C2 已提交 `e0cf3d1`；D 批复验） |
| 11 | 点击「新建实例」，选择版本、填写订阅、资金切片后创建。 | 弹窗版本下拉为 vN + changelog；订阅按 `symbol@interval` 逗号分隔；**无 SHADOW/SIM/LIVE 模式选择**，启动时绑定当前激活交易账号；资金切片默认 1000000；成功后提示“实例已创建，点击启动后开始运行”，自动切到「运行实例」tab，新实例状态 `STOPPED`（中文“已停止”）。 | ✅（W12-C2 已提交 `e0cf3d1`；D 批复验） |
| 12 | 新建实例时填写非法订阅、资金 ≤0，或触发 LIVE 权限/实例数/订阅品种配额限制。 | 订阅缺少 `@`、为空、资金非正时前端直接提示；LIVE 未开通、超实例数/订阅品种数时后端 422 中文文案；错误显示在页面顶部，弹窗不关闭（可能被遮罩挡住）。 | ⏸（D-05；期望：错误提示 5–8s 自动消失/可关闭，文案友好；待确认） |
| 13 | 对 `STOPPED` 实例点击「启动」。 | 按钮进入 loading；接口立即置 `STARTING` 并刷新一次实例列表；supervisor 在 2s 内拉起沙箱后置 `RUNNING`；页面之后不再自动刷新，需再次操作或重新进入页面才能看到 `RUNNING`（`toggleInstance`、`strategy_core.py:180-210`）。 | ✅ PASS（strategy-20261106-0137：SHADOW 启动 STOPPED→STARTING→RUNNING） |
| 14 | 对 `RUNNING`/`STARTING`/`RECOVERING` 实例点击「停止」。 | 无二次确认，直接 `POST .../stop`；接口立即置 `STOPPED`，supervisor 下一轮巡检取消沙箱任务；按钮 loading，成功 toast「实例已停止」，实例列表刷新（`stop_instance`）。 | ✅ PASS（strategy-20261106-0137：停止正常） |
| 15 | 一个实例操作尚未返回时，点击另一个实例的启动/停止。 | 每个实例按钮独立 loading；其他实例按钮可用，不再静默 return；请求失败有明确中文提示。 | ✅（F-24 已随 W12-D 提交 `021a050`） |
| 16 | 观察运行异常与恢复中的实例。 | `last_error` 以红字显示实例行内；supervisor 捕获异常后置 `RECOVERING` 并按 4/8/16/30s 退避重试，写 `strategy.crash` 审计；页面需刷新才看到状态变化（`strategy_core.py:220-250`）。 | ⬜ 待场景确认（RECOVERING 恢复未实测） |
| 17 | 重启 `strategy_core`（或整机重启）后观察已有实例。 | supervisor 自动加载 `STARTING`/`RECOVERING`/`RUNNING` 实例并恢复持仓/状态/历史，恢复模式只允许保护性平仓；日志出现「检测到中断，已恢复持仓/状态/历史并进入保护模式」，审计写 `strategy.recover`；页面不自动刷新（`strategy_core.py:404-475`）。 | ⬜ 待复验（B-005 soak 未跑，重启恢复无证据） |
| 18 | 实例运行中在顶栏切换激活交易账号。 | 该实例被置 `STOPPED` 并记 P0 RiskEvent（设计行为），不会用新账号重启旧持仓；页面需刷新才看到 `STOPPED` 与 `last_error`（`AccountBindingChanged` 分支）。 | ✅ PASS（设计行为：运行中切账号停实例，代码 AccountBindingChanged） |
| 19 | 点击实例行「日志」。 | 弹窗打开并 loading，展示最近 200 条日志（时间、级别 tag、消息），最新在上；无日志显示「暂无日志」；请求失败在弹窗内显示中文错误，不再被页面顶部遮罩挡住；请求层 15s 超时已 DONE（P2-03）；仍无自动刷新、分页或级别过滤。 | ✅（弹窗内错误；P2-03 超时 DONE） |
| 20 | 删除策略/版本/实例。 | 详情页提供删除策略/版本/实例入口，二次确认；后端 `DELETE /api/strategies/{id}`、`DELETE .../versions/{n}`、`DELETE /api/strategies/instances/{id}` 可用；运行中实例禁止切换/删除版本、禁止删除实例；被实例/回测引用时后端拒绝并提示；删除实例同时清理其运行日志。 | ✅ PASS（F-53 DONE，D 批复验；OpenAPI 可见） |
| 21 | 编辑已有策略代码。 | 详情页代码编辑器可编辑，保存即生成新版本（不原地改历史版本）；保存前调用校验，失败在表单内显示中文文案；运行中实例禁止编辑/切换/删除版本。 | ✅（W12-C2 已提交 `e0cf3d1`；D 批复验） |
| 22 | 分别用普通用户与管理员登录，并尝试访问他人策略/实例。 | 普通用户只看到本人策略与实例；管理员看到全部策略与实例，但列表不显示 `owner`，无法区分归属；越权访问返回 404/422「无权访问该策略资源」；管理员在「运行实例」tab 也只能看到当前选中策略的实例。 | ✅ PASS（多用户隔离/权限 PASS；管理员不显示归属见已知限制） |
| 23 | 创建/保存/启动/停止/日志请求挂起。 | 请求层统一 15s 超时/`AbortSignal`，超时显示友好中文错误（P2-03 DONE，`cb05621`）；页面级取消按钮仍属 U-07，按钮在请求期间保持 loading。 | ✅ PASS（P2-03 超时） |
| 24 | 查看页面上的配额与实盘授权提示。 | 页面展示策略级 R-10 配置（单品种 30%/总持仓 90%，版本可覆盖）；剩余配额与 `live_enabled` 仍只在提交被拒时给出中文错误；手工单不受 R-10 限制。 | ✅（W12-C2 已提交 `e0cf3d1`；D 批复验） |

## 已知限制/例外

- **删除已接入**：策略/版本/实例删除 API 与详情页入口已随 W12-C2 提交 `e0cf3d1`（`DELETE /api/strategies/{id}`、`.../versions/{n}`），实例删除于 F-53 补齐（`DELETE /api/strategies/instances/{id}`），二次确认；运行中实例禁止切换/删除版本、禁止删除实例，被实例/回测引用时后端拒绝。实例删除同事务清理 `strategy_logs`（表无外键，显式清理）；策略/版本删除不改动日志。F-53 已 DONE（D 批复验）。
- **代码编辑器 + 新版本**：详情页可编辑代码并保存为新版本，历史版本只读；运行中实例禁止编辑/切换/删除版本；保存前接入校验，失败在表单内显示中文文案。
- **刷新/竞态已修**：右上「刷新」同时刷新列表、当前详情与实例；切换策略带请求序号，旧响应不覆盖新选择；实例启停按钮按实例独立 loading，不再静默 return（F-22/F-23/F-24 已随 W12-D 提交 `021a050`）。
- **弹窗内错误**：新建/保存/删除/日志失败在弹窗或表单内显示中文错误，不再被页面顶部 alert 的遮罩挡住。
- **策略列表状态不是运行状态**：列表 tag 使用策略状态（`READY`/中文），实例运行状态在「运行实例」区展示。
- **实例信息展示有限**：实例行显示版本、订阅、资金、最近 bar、状态（中文）、`last_error`；`last_heartbeat_at`/`daily_pnl`/`slice_peak` 未展示。
- **管理员归属**：管理员默认按“我的/指定用户/全部”筛选；列表不显示 owner 名称时仍难以从行内区分归属。
- **R-10 默认开启**：单品种 30%/总持仓 90%，策略版本可覆盖；手工单不受 R-10 限制；超限拒绝并写审计。默认值变更需重新评估（product 决策）。
- **运行中切换账号会停实例**：这是设计行为（避免旧持仓订单发到新账号），不是缺陷；页面不主动提示，需刷新后从 `STOPPED`/`last_error` 与审计中确认（`backend/.../strategy_core.py:220-235`、`backend.md` 预警表）。
- **P2-01 admin 多 owner `activeId`**：实例启动时按当前激活账号解析（`resolve_runtime_account`）；admin 的 `activeId` 取列表第一个 `is_active`，可能绑定到非预期账号；本轮不重复判 ❌。
- **P2-02 下单 POST 无 `account_id`**：策略实例下单由运行时绑定账号，不经过手动下单 POST；本页不走该契约，P2-02 对本页不适用。
- **P2-03 已 DONE（`cb05621`）**：策略/实例/日志请求统一 15s 超时/`AbortSignal`，挂起会超时并显示友好中文错误；页面级取消按钮仍属 U-07。
- **strategy_core 当前运行旧代码**：容器进程 `python3 -u -m futures_trading.processes.strategy_core --from-db` 启动于 2026-11-03 10:33:54，而 `processes/strategy_core.py`、`trading/application/strategy_service.py`、`strategy_runtime.py` 等文件最后修改于 2026-11-05 11:59；走查看到的启动/停止/恢复/日志行为可能不代表当前代码，本轮不据此判代码 ❌（API 层 `api_dashboard` 进程 2026-11-05 12:33 已晚于这些源码）。
- **B-004 / B-005 soak 未执行**：M4-F-2 24h SHADOW soak 与最终综合 soak 均为 TODO；多实例长稳、崩溃恢复、内存/心跳未验证，本轮不重复判 ❌。
- **数据侧已知问题（回测输入不可信）**：12 个夜盘品种 2026-11-05 分钟数据存在未来时间戳（实测 `ad/ag/al/ao/au/cu/ni/pb/sc/sn/ss/zn`，18:29 时点已有 21:41–23:58 的行），疑似前一交易日夜盘被错写；策略实例预热与回测输入都可能受影响，不判本页代码失败。
- **无配额展示**：页面不显示普通用户剩余配额与实盘授权状态，只有提交失败时由后端返回中文错误。
