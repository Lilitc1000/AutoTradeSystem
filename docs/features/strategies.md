# 策略库（/strategies）功能基线
状态：技术处置 24/24 已归类，剩余 6 待场景确认/待复验

## 功能描述

`/strategies` 是策略库工作台：左侧列出当前用户的策略，右侧展示选中策略的代码、不可变版本历史，以及该策略的运行实例；支持新建策略、保存新版本、新建实例、启动/停止实例和查看实例日志。代码执行由 `strategy_core --from-db` supervisor 在每实例 bwrap 沙箱内完成，本页只做管理与状态展示。

**数据来源**

- 策略列表：`GET /api/strategies`（`StrategiesView.vue:59-75` → `api/strategies.ts`）；后端按 `created_at desc` 返回 `id`/`strategy_id`/`name`/`type`/`universe`/`status`/`created_at`；普通用户只看本人，管理员看全部（`strategy_service.py:173-181`）。
- 策略详情：`GET /api/strategies/{strategy_id}`；返回当前 `code`、`params_schema` 与全部 `versions`（每版含 `version`/`params`/`code`/`code_hash`/`params_schema`/`changelog`/`created_at`）。
- 新建策略：`POST /api/strategies`；服务端 `validate_strategy_code` 做语法/导入白名单校验，写入策略与版本 1（changelog「初始版本」），状态 `READY`。
- 新版本：`POST /api/strategies/{strategy_id}/versions`；只增不改，同时更新策略当前 `code`/`params_schema`。
- 实例列表：`GET /api/strategies/instances`；返回 `instance_id`/`strategy_pk`/`param_version`/`mode`/`status`/`subscriptions`/`capital_slice`/`last_bar_ts`/`last_heartbeat_at`/`last_error` 等；前端按 `strategy_pk` 过滤当前策略（`StrategiesView.vue:38-40`）。
- 新建实例：`POST /api/strategies/{strategy_id}/instances`；实例初始状态 `STOPPED`，版本必须存在，订阅格式 `symbol@interval`，`capital_slice` 必须为正。
- 启动/停止：`POST /api/strategies/instances/{instance_id}/start|stop`；启动只置 `STARTING`，实际执行由 supervisor 在 2s 巡检窗口内拉起；停止立即置 `STOPPED`，supervisor 下一轮取消沙箱任务（`strategy_core.py:180-210`）。
- 日志：`GET /api/strategies/instances/{instance_id}/logs?limit=200`；后端按 `ts desc` 返回最近记录（最多 500 条），前端原序展示（最新在上）。
- 权限与配额：普通用户创建策略/版本/实例受 `quota_service.py` 配额（策略数、单策略版本数、实例数、实盘实例数、订阅品种数）约束；LIVE 实例还需 `live_enabled`；管理员绕过配额。后端错误统一 422，前端显示在页面顶部 alert。
- 恢复：supervisor 重启/巡检时加载 `STARTING`/`RECOVERING`/`RUNNING` 实例；恢复模式只允许保护性平仓，事故写 `strategy_logs` 与 `audit_log`（`strategy_core.py:220-260`、`404-475`）。

**页面联动**

- 顶栏 `AccountSwitcher` 切换账号会影响实例启动时绑定的交易账号；实例运行中切换账号会被 supervisor 置 `STOPPED` 并记 P0 RiskEvent（设计行为）。
- 实例启动/停止写 `audit_log`（`strategy.start`/`strategy.stop`）；崩溃恢复写 `strategy.crash`/`strategy.recover`。
- 本页不提供回测；策略版本可在 `/backtest` 作为回测输入选择。

## 操作走查清单

| # | 操作 | 预期 | 用户判定 |
|---|---|---|---|
| 1 | 登录后打开 `/strategies`。 | 页面标题「策略库」、副标题、右上「刷新」「新建策略」；左侧「策略」卡片列出策略（名称、状态 tag、ID、绑定品种），右侧默认自动选中第一条并显示详情；页面顶部有沙箱/权限说明 alert（`StrategiesView.vue:332-390`）。 | ⬜ 待场景确认（页面结构未实测） |
| 2 | 当前用户没有任何策略。 | 左侧显示「还没有策略」；右侧显示「选择左侧策略查看详情」；「新建策略」仍可用（`GET /api/strategies` 返回空数组）。 | ⬜ 待场景确认（无策略空态未实测） |
| 3 | 模拟策略列表接口失败。 | 页面顶部出现 error alert（可关闭，无重试按钮）；左侧保留上一次列表或保持空态；详情区不自动清空（`StrategiesView.vue:59-75`、`349-351`）。 | ✅（D-05，待确认） |
| 4 | 查看选中策略的详情。 | 显示策略名称、ID、类型；「代码 / 版本」tab 展示只读代码块、「N 个版本」、版本列表按 v 倒序（版本号、changelog 或「无说明」、code_hash 前 12 位、创建时间）；左侧策略 tag 显示的是策略状态（通常 `READY`），不是实例运行状态（`StrategiesView.vue:389-411`）。 | ⬜ 待场景确认（详情展示未实测） |
| 5 | 点击左侧另一条策略。 | 右侧详情切换为新策略；切换期间没有独立 loading，旧详情会保留到新响应返回；失败时顶部 error alert；快速连续点击时没有请求序号保护，先发后至的响应可能覆盖后选中的策略（当前行为）。 | ❌ FAIL（F-23：切策略无请求序号，旧响应可覆盖） |
| 6 | 点击右上「刷新」。 | 只重新请求策略列表并 `n-spin` loading；当前选中策略的详情不会重新拉取；「运行实例」tab 的实例列表也不会刷新；需切换策略或重新操作实例才能看到新状态（当前行为，见已知限制）。 | ❌ FAIL（F-22：刷新不重拉详情/实例） |
| 7 | 点击「新建策略」，填写名称、品种、schema/参数 JSON、代码后提交。 | 弹窗字段齐全，代码预填示例；「取消」不发请求；名称/代码为空时前端提示；成功后 toast「策略已创建，版本 1 已冻结」，弹窗关闭，列表与详情刷新，版本列表出现 v1「初始版本」（`submitCreate`）。 | ✅ PASS（strategy-20261106-0137：策略/版本创建正常） |
| 8 | 新建策略时留空名称/代码、JSON 不是对象，或后端校验失败（语法/导入白名单）。 | 错误写入页面级 error alert，弹窗保持打开；弹窗遮罩会挡住顶部错误，用户可能看不到失败原因（当前行为，见已知限制）。 | ⏸（D-05；期望：错误提示 5–8s 自动消失/可关闭，文案友好；待确认） |
| 9 | 对选中策略点击「保存新版本」。 | 弹窗预填当前代码、最新版本的参数 JSON 与 schema，changelog 可空；保存成功 toast「新版本已保存」，版本号 +1，当前代码与 `params_schema` 更新，版本列表倒序显示新版本（`openVersion`/`submitVersion`）。 | ✅ PASS（strategy-20261106-0137：保存新版本正常） |
| 10 | 查看版本语义与配额。 | 历史版本只读、不能编辑或删除；旧实例保持创建时绑定的 `param_version`，不会自动跟随新版本；普通用户超过单策略版本数配额时后端返回 422，错误显示在页顶。 | ⬜ 待场景确认（版本语义/配额未实测） |
| 11 | 点击「新建实例」，选择版本、填写订阅、模式、资金切片后创建。 | 弹窗版本下拉为 vN + changelog；订阅按 `symbol@interval` 逗号分隔；模式 SHADOW/SIM/LIVE；资金切片默认 1000000；成功后 toast「实例已创建，点击启动后开始运行」，自动切到「运行实例」tab，新实例状态 `STOPPED`（`submitInstance`）。 | ✅ PASS（strategy-20261106-0137：新建实例 STOPPED） |
| 12 | 新建实例时填写非法订阅、资金 ≤0，或触发 LIVE 权限/实例数/订阅品种配额限制。 | 订阅缺少 `@`、为空、资金非正时前端直接提示；LIVE 未开通、超实例数/订阅品种数时后端 422 中文文案；错误显示在页面顶部，弹窗不关闭（可能被遮罩挡住）。 | ⏸（D-05；期望：错误提示 5–8s 自动消失/可关闭，文案友好；待确认） |
| 13 | 对 `STOPPED` 实例点击「启动」。 | 按钮进入 loading；接口立即置 `STARTING` 并刷新一次实例列表；supervisor 在 2s 内拉起沙箱后置 `RUNNING`；页面之后不再自动刷新，需再次操作或重新进入页面才能看到 `RUNNING`（`toggleInstance`、`strategy_core.py:180-210`）。 | ✅ PASS（strategy-20261106-0137：SHADOW 启动 STOPPED→STARTING→RUNNING） |
| 14 | 对 `RUNNING`/`STARTING`/`RECOVERING` 实例点击「停止」。 | 无二次确认，直接 `POST .../stop`；接口立即置 `STOPPED`，supervisor 下一轮巡检取消沙箱任务；按钮 loading，成功 toast「实例已停止」，实例列表刷新（`stop_instance`）。 | ✅ PASS（strategy-20261106-0137：停止正常） |
| 15 | 一个实例操作尚未返回时，点击另一个实例的启动/停止。 | 全局 `busyInstance` 锁生效：另一实例的点击被静默忽略，按钮不禁用也没有提示，看起来像没反应（当前行为，见已知限制）。 | ❌ FAIL（F-24：busyInstance 时其他实例按钮静默 return） |
| 16 | 观察运行异常与恢复中的实例。 | `last_error` 以红字显示实例行内；supervisor 捕获异常后置 `RECOVERING` 并按 4/8/16/30s 退避重试，写 `strategy.crash` 审计；页面需刷新才看到状态变化（`strategy_core.py:220-250`）。 | ⬜ 待场景确认（RECOVERING 恢复未实测） |
| 17 | 重启 `strategy_core`（或整机重启）后观察已有实例。 | supervisor 自动加载 `STARTING`/`RECOVERING`/`RUNNING` 实例并恢复持仓/状态/历史，恢复模式只允许保护性平仓；日志出现「检测到中断，已恢复持仓/状态/历史并进入保护模式」，审计写 `strategy.recover`；页面不自动刷新（`strategy_core.py:404-475`）。 | ⬜ 待复验（B-005 soak 未跑，重启恢复无证据） |
| 18 | 实例运行中在顶栏切换激活交易账号。 | 该实例被置 `STOPPED` 并记 P0 RiskEvent（设计行为），不会用新账号重启旧持仓；页面需刷新才看到 `STOPPED` 与 `last_error`（`AccountBindingChanged` 分支）。 | ✅ PASS（设计行为：运行中切账号停实例，代码 AccountBindingChanged） |
| 19 | 点击实例行「日志」。 | 弹窗打开并 loading，展示最近 200 条日志（时间、级别 tag、消息），最新在上；无日志显示「暂无日志」；请求失败时错误写入页面顶部 alert，被弹窗遮罩挡住；没有自动刷新、分页或级别过滤（`openLogs`）。 | ❌（拆分：D-05 ⏸ 错误被遮罩待确认；D-06 ❌ 日志无取消/超时；待修） |
| 20 | 在本页寻找删除策略/实例/版本。 | 当前没有删除入口，后端也没有对应 DELETE API；只能通过保存新版本或新建实例改变状态（见已知限制）。 | ❌ FAIL（F-53：无删除 API，DELETE 404/405） |
| 21 | 尝试直接编辑已有策略代码。 | 详情代码块只读；编辑只能通过「保存新版本」提交，保存后成为新版本；`POST /api/strategies/validate` 已存在但前端未调用，创建/保存前不做预校验，提交后由后端返回 422（当前行为）。 | ✅ PASS（记录现状：代码只读、validate 未接入） |
| 22 | 分别用普通用户与管理员登录，并尝试访问他人策略/实例。 | 普通用户只看到本人策略与实例；管理员看到全部策略与实例，但列表不显示 `owner`，无法区分归属；越权访问返回 404/422「无权访问该策略资源」；管理员在「运行实例」tab 也只能看到当前选中策略的实例。 | ✅ PASS（多用户隔离/权限 PASS；管理员不显示归属见已知限制） |
| 23 | 创建/保存/启动/停止/日志请求挂起。 | 当前没有客户端超时，按钮可能长时间 loading；本轮不重复判 ❌（P2-03，见已知限制）。 | ❌（D-06；期望：长操作可取消/超时，轮询静默无 loading；待确认） |
| 24 | 查看页面上的配额与实盘授权提示。 | 页面不展示剩余配额或 `live_enabled` 状态；只有提交触发后端 422 时才能看到具体配额/权限错误。 | ✅ PASS（记录现状：不展示配额/实盘授权） |

## 已知限制/例外

- **没有删除功能**：策略、版本、实例均无删除按钮，后端也没有 DELETE 路由；实例只能停止，不能移除。不能生成「删除」基线条目。
- **代码只读，编辑靠新版本**：详情 `pre` 只读；「保存新版本」会更新策略当前 `code`，但历史版本不可修改/删除（`strategy_service.py:115-170`）。`POST /api/strategies/validate` 前端未接入，新建/保存前无预校验（`api/strategies.ts` 定义了 `validate`，页面未调用）。
- **刷新语义不完整**：右上「刷新」只调用 `refreshList()`，不重新拉当前详情，也不调用 `refreshInstances()`；实例状态没有轮询/SSE，必须通过启停/新建/重新进入页面触发刷新（`StrategiesView.vue:344`、`59-83`）。
- **切换策略无 loading 与竞态保护**：`selectStrategy` 没有 `detailLoading`，旧详情保留到新响应；快速切换时后返回的响应可能覆盖当前选择（`StrategiesView.vue:85-93`）。
- **实例操作静默互斥**：`busyInstance` 非空时其他实例的按钮仍可点击但直接 return，无禁用、无提示（`StrategiesView.vue:264-283`）。
- **错误提示被弹窗遮挡**：新建策略/版本/实例/日志的错误写入页面顶部 `error` alert，失败时弹窗保持打开，遮罩会挡住错误（`StrategiesView.vue:349-351`、`449-545`）。
- **策略列表状态不是运行状态**：左侧 tag 使用 `Strategy.status`（创建/加版本后为 `READY`），实例运行状态只在「运行实例」tab 的实例 tag 上展示（`StrategiesView.vue:371`、`424`）。
- **实例信息展示有限**：实例行只显示版本、订阅、资金、最近 bar、`last_error`；接口返回的 `last_heartbeat_at`/`daily_pnl`/`slice_peak`/`state` 未展示。
- **管理员看不到归属**：策略列表不含 `owner_id`，管理员无法从页面区分策略属于哪个用户（`_strategy_brief`）；实例虽返回 `owner_id`，前端类型与模板未使用。
- **运行中切换账号会停实例**：这是设计行为（避免旧持仓订单发到新账号），不是缺陷；页面不主动提示，需刷新后从 `STOPPED`/`last_error` 与审计中确认（`backend/.../strategy_core.py:220-235`、`backend.md` 预警表）。
- **P2-01 admin 多 owner `activeId`**：实例启动时按当前激活账号解析（`resolve_runtime_account`）；admin 的 `activeId` 取列表第一个 `is_active`，可能绑定到非预期账号；本轮不重复判 ❌。
- **P2-02 下单 POST 无 `account_id`**：策略实例下单由运行时绑定账号，不经过手动下单 POST；本页不走该契约，P2-02 对本页不适用。
- **P2-03 请求无客户端超时**：策略/实例/日志请求挂起时可能长时间 loading；本轮不重复判 ❌。
- **strategy_core 当前运行旧代码**：容器进程 `python3 -u -m futures_trading.processes.strategy_core --from-db` 启动于 2026-11-03 10:33:54，而 `processes/strategy_core.py`、`trading/application/strategy_service.py`、`strategy_runtime.py` 等文件最后修改于 2026-11-05 11:59；走查看到的启动/停止/恢复/日志行为可能不代表当前代码，本轮不据此判代码 ❌（API 层 `api_dashboard` 进程 2026-11-05 12:33 已晚于这些源码）。
- **B-004 / B-005 soak 未执行**：M4-F-2 24h SHADOW soak 与最终综合 soak 均为 TODO；多实例长稳、崩溃恢复、内存/心跳未验证，本轮不重复判 ❌。
- **数据侧已知问题（回测输入不可信）**：12 个夜盘品种 2026-11-05 分钟数据存在未来时间戳（实测 `ad/ag/al/ao/au/cu/ni/pb/sc/sn/ss/zn`，18:29 时点已有 21:41–23:58 的行），疑似前一交易日夜盘被错写；策略实例预热与回测输入都可能受影响，不判本页代码失败。
- **无配额展示**：页面不显示普通用户剩余配额与实盘授权状态，只有提交失败时由后端返回中文错误。
