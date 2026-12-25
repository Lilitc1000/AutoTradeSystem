# 策略库（/strategies）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

`/strategies` 是策略库工作台：列表显示策略与启停状态，点击进入详情；详情展示代码编辑器、不可变版本历史（可查看/切换/删除）与运行实例，支持保存新版本、创建实例、批量启停和查看实例日志。代码执行由 `strategy_core --from-db` supervisor 加载 IR/CODE 实例：IR 在父进程按冻结快照求值，CODE 每实例一个 bwrap `live_sandbox_worker`；旧 sandbox/`strategy_worker` 入口已在 B8-E 删除，LEGACY 只读。本页只做管理与状态展示。

### 策略/IR/CODE 运行时行为

- **创建/版本**：`POST /api/strategies` 支持 `mode=IR`（`STRATEGY_PLAN`+`ir`）与 `mode=CODE`（`STRATEGY_PLAN`+`source_code`+`entrypoints`），PLAN 必填；`POST /api/strategies/plan/validate`、`/ir/validate` 返回 `valid/normalized/hash`，并新增 `universe_policy/policy_hash/dynamic_required_data`（static 旧字段保持）；`universe` 可为 static `symbols` 或 auto `auto_turnover` policy（§16 of `strategy-ir-and-runtime.md`）；`kind=LEGACY` 历史版本只读，启动/重跑回测 422 `LEGACY_BACKTEST_READONLY`。
- **运行**：`strategy_core` 只路由 `IR`/`CODE` 到 live runtime；`LEGACY`/NULL 一律 `LEGACY_STRATEGY_RETIRED`（实例 STOPPED + 审计 + RiskEvent）。IR 在父进程按冻结快照求值；CODE 每实例一个 bwrap `live_sandbox_worker`（SDK v2，只读/意图 API，私有属性防护）。SDK 本轮新增只读 `ctx.membership()/instrument()/instruments()`（static 默认 active=订阅品种、exit-only/staged 空、blocked=false）。
- **自动跟踪名单（Rolling Universe，Batch A 当前状态）**：支持 auto_turnover PLAN/IR 校验与保存、`GET /api/universe/catalog`、`POST /api/universe/preview`、`GET /api/universe/snapshots(+/id)`；auto 实例创建不接受客户端 subscriptions（非空 422 `UNIVERSE_SUBSCRIPTIONS_DERIVED`），写最小 `strategy_instance_universes` 状态（空 active、`entry_blocked=true/UNIVERSE_SNAPSHOT_MISSING`、revision=0），`universe_mode=auto_turnover`、`universe_status=BLOCKED`；`runtime_config.universe={"mode":"auto_turnover","policy":{...}}` 无 symbols；auto 不计订阅品种配额。`GET /api/strategies/instances/{id}/universe(+/history)` 只读 DB 状态；static 实例 422 `UNIVERSE_NOT_APPLICABLE`。**A 批尚未实现每日调度/收盘后评估/21:00 门禁/exit-only/订阅释放/自动名单注入 live runtime**，因此 auto 实例目前不能视为已实盘生效，也不回落默认40。
- **执行/归属**：`next_open` 单根执行窗口、无 TTL；`strategy_order_intents` 取消/UNKNOWN、`strategy_position_ownership` 归属；同账号/品种并发开仓只允许一个 ownership，另一个在发单前 `OWNERSHIP_CONFLICT` 阻断；SIM 重启做 ownership↔柜台对账（差异注入已验证）。
- **可观测**：`GET /api/strategies/instances/{id}/state|events|ownership`；`/api/backtest/runs/{id}/timeline`；前端 `InstanceStatePanel`/`ConditionTreeEditor`/`StageChainEditor`/`BacktestTimeline`；未声明字段 `null`+`declared=false`。
- **回测**：`kind=IR` 走 `IrBacktestEngine`，报告含 `rules/timeframes/execution_mode/execution_check/lookahead_check/timeline`；`CODE` 仍走回测沙箱；内置策略报告映射（R-11.12）未变。

### 编辑器/参数/运行检查

- **详情编辑器（R-01）**：源码与历史版本预览统一 CodeMirror 6（`.cm-editor`），提供语法高亮/行号/缩进；运行中实例对应版本只读；旧源码 `textarea` 已删除。
- **参数结构化（R-03）**：详情参数按 `PARAM_SCHEMA` 渲染数字/布尔/枚举/文本四类字段，显示中文 label、不显示字段 key；非法值在字段内联提示；保存 payload 由结构化表单生成，不存在 `schemaText` 裸 JSON 主路径。
- **运行检查/dry-run（R-09）**：保存或启动策略时触发运行检查，分两层——① 最小启动层：代码加载、语法/import 白名单/敏感名/入口映射、真实 bwrap 启动 worker（无网络、无凭证、只读源码、超时）；② 短样例模拟层：多品种/多周期样例 bar + fake broker 短模拟，覆盖异常、intent 合法性、基本 ownership/风控拒绝、超时。结果在运行检查面板展示（语法/导入/沙箱/动作/错误/耗时）。
- **独立校验进程与 ACL**：dry-run 在 `strategy_validation` 进程执行（同镜像、无公开端口、Redis 请求/响应），不 import DB/CTP、不读取 `.env`、仅挂 backend；validation 专用 ACL user 不能访问 trade key；`api_dashboard` **不持 bwrap 权限**，dry-run 不回退 API 本地执行。`VALIDATION_REDIS_URL` **必填 fail-closed（不回退 `REDIS_URL`）**。
- **失败语义**：任一检查层失败、超时、不可用或并发过载一律 **fail-closed**，拒绝保存/启动；**不得启动 LIVE**，不把“检查不可用”当通过，也不静默回退旧校验。dry-run 零副作用（不写 `trade.order`/`strategy_order_intents`/订单/持仓/保护单、不连真实 CTP/行情）、不生成回测 run/report。
- **旧路径删除**：`/validate` 前后端切换与旧“仅语法检查”主路径、旧 `schemaText`/源码 textarea 断言已删除。

**数据来源**

- 策略列表：`GET /api/strategies`（`StrategiesView.vue` → `api/strategies.ts`）；后端按 `created_at desc` 返回 `id`/`strategy_id`/`name`/`type`/`universe`/`status`/`created_at`/`source_template_key`；`source_template_key=DEFAULT_TREND_ATR` 的副本在列表显示「默认」tag；普通用户只看本人，管理员看全部（`strategy_service.py`）。
- 策略详情：`GET /api/strategies/{strategy_id}`；返回当前 `code`、`params_schema` 与全部 `versions`（每版含 `version`/`params`/`code`/`code_hash`/`params_schema`/`changelog`/`created_at`）。
- 常用策略模板：`GET /api/strategies/templates`；返回模板 key/名称/说明/参数 schema/默认参数/默认品种/支持周期，**不返回 code**（`default_strategies.py`）。
- 新建策略：`POST /api/strategies`；常用策略只提交 `strategy_template_key`（服务端注入模板 code/schema/default_params，前端不可伪造 code）；自定义策略提交 `code` + `params_schema`（`PARAM_SCHEMA` 结构化生成）；服务端 `validate_strategy_code` 做语法/导入白名单校验，写入策略与版本 1（changelog「初始版本」），状态 `READY`；缺 label 的 schema 返回 422 `PARAM_SCHEMA_LABEL_REQUIRED`。
- 新版本：`POST /api/strategies/{strategy_id}/versions`；只增不改，同时更新策略当前 `code`/`params_schema`。
- 版本指针（`current_version`，永久口径）：它是策略的“默认版本指针”，只用于详情展示与新建实例/回测的默认版本；**实例版本在创建时由 `strategy_version_pk` 固定**，重启沿用，不自动跟随 `current_version`。切换 `PUT /api/strategies/{id}/current-version` 在有实例 `STARTING/RECOVERING/RUNNING` 时 409 `INSTANCE_RUNNING`，成功同步顶层 `code`/`params_schema` 并写审计 `strategy.version.switch`；不改运行中实例。删除版本受实例/回测引用保护（`VERSION_IN_USE`/`VERSION_IN_BACKTEST`/`VERSION_IS_CURRENT`/`LAST_VERSION`），删除策略禁止依赖 ORM 级联（`STRATEGY_HAS_INSTANCES`/`STRATEGY_IN_BACKTEST`）。
- 实例列表：`GET /api/strategies/instances`；返回 `instance_id`/`strategy_pk`/`param_version`/`status`/`subscriptions`/`capital_slice`/`last_bar_ts`/`last_heartbeat_at`/`last_error` 等，并新增 `universe_mode`（`auto_turnover|symbols|null`）与 `universe_status` 摘要（auto：`UNINITIALIZED/BLOCKED/STAGED/ACTIVE/EMPTY`；static/LEGACY 为 `null`）；实例启动时绑定当前激活交易账号，由账号环境决定仿真/实盘，不再由用户选择模式。
- 新建实例：`POST /api/strategies/{strategy_id}/instances`；实例初始状态 `STOPPED`，版本必须存在，static 订阅格式 `symbol@interval`，`capital_slice` 必须为正；auto 实例不收客户端订阅并返回 `universe_mode/universe_status`（见上）。
- 启动/停止：`POST /api/strategies/instances/{instance_id}/start|stop`（详情页支持批量）；启动只置 `STARTING`，实际执行由 supervisor 在 2s 巡检窗口内拉起；停止立即置 `STOPPED`，supervisor 下一轮取消沙箱任务。无激活账号时允许创建 STOPPED 实例，但启动被拒。
- 日志：`GET /api/strategies/instances/{instance_id}/logs?limit=200`；后端按 `ts desc` 返回最近记录（最多 500 条），前端原序展示（最新在上）。
- 权限与配额：普通用户创建策略/版本/实例受 `quota_service.py` 配额（策略数、单策略版本数、实例数、实盘实例数、订阅品种数）约束；绑定实盘账号的实例还需 `live_enabled`；管理员绕过配额。表单内错误用中文文案展示，不显示 API 原文。
- 删除：`DELETE /api/strategies/{id}`、`DELETE /api/strategies/{id}/versions/{n}` 与 `DELETE /api/strategies/instances/{id}`；运行中实例禁止切换/删除版本、禁止删除实例（409 `INSTANCE_RUNNING`）；**策略删除只被 `PENDING`/`RUNNING` 回测阻塞（409 `STRATEGY_IN_BACKTEST`），历史 `SUCCEEDED/COMPLETED` 不阻塞；有实例仍阻塞（409 `STRATEGY_HAS_INSTANCES`）**；删除二次确认，历史回测保留策略名称快照；删除后默认副本不重建。
- 日志归属与删除：`strategy_logs` 只按 `instance_id` 关联且无外键，删除实例时在同一事务内显式清理该实例日志；删除策略/版本不改动日志（删策略要求实例数为 0，历史孤儿日志无策略归属、保留不动）。历史订单/成交/信号/风险事件是账本与审计，不随实例删除。
- R-10：策略级单品种保证金占比默认 **30%**、总持仓占比默认 **90%**；策略版本可通过 `params.risk` 覆盖；手工单不受 R-10 限制；实例启动时冻结 `risk_limits`，超限报单拒绝并落审计。
- 恢复：supervisor 重启/巡检时加载 `STARTING`/`RECOVERING`/`RUNNING` 实例；恢复模式只允许保护性平仓，事故写 `strategy_logs` 与 `audit_log`（`strategy_core.py:220-260`、`404-475`）。

**页面联动**

- 顶栏 `AccountSwitcher` 切换账号会影响实例启动时绑定的交易账号；实例运行中切换账号会被 supervisor 置 `STOPPED` 并记 P0 RiskEvent（设计行为）。
- 实例启动/停止写 `audit_log`（`strategy.start`/`strategy.stop`）；崩溃恢复写 `strategy.crash`/`strategy.recover`。
- 状态与类型中文化：实例状态（如 `STOPPED`→“已停止”）、策略类型（`USER/SYSTEM`）在页面显示中文，不暴露内部枚举。
- 本页不提供回测；策略版本可在 `/backtest` 作为回测输入选择。

## 策略向导与详情 UI

> 已实现。本页描述当前行为；IR/CODE 与运行时契约见 `strategy-ir-and-runtime.md`。

- **新建向导**：`/strategies/new` 全页三步——① 类型与品种 → ② 规则与阶段 → ③ 参数确认；替代旧 820px 弹窗。
- **入口**：常用策略（表单生成 PLAN，只读展示）/ 自定义策略（CODE 只编辑 PLAN 元数据：规则 id/名称/摘要/执行周期 + 代码）；PLAN 不参与执行，规则 id 与 IR 规则/代码 entrypoint 一一对应。
- **规则编辑**：条件树支持 `AND/OR/NOT` 嵌套、三值逻辑（UNKNOWN 不触发）；前端只构造结构，**求值以后端为准**；阶段为纵向 phase 链，不提供状态机画布（不做拖拽/连线）。
- **执行语义**：`next_open` 单根窗口，**无 TTL**，不提供有效期/等待根数控件。
- **实例监控**：行粒度 = 账号 + 品种 + 规则；每品种独立状态/持仓/阶段/原因，单品种异常不阻断其他品种；未声明阶段显示“未声明”而非伪造。
- **窄屏**：760 宽单列，底部操作条可见、页面不横滚，表格只在容器内横滚。

## 已知限制/例外

- **删除规则（B7.2 更新）**：策略删除只被 `PENDING`/`RUNNING` 回测阻塞（409 `STRATEGY_IN_BACKTEST`）或被实例阻塞（409 `STRATEGY_HAS_INSTANCES`）；**历史 `SUCCEEDED/COMPLETED` 回测不再阻塞删除**，删除确认说明「历史回测记录会保留并继续显示该策略名称」，历史行保留名称快照。版本/实例删除与运行中限制不变；实例删除同事务清理 `strategy_logs`（表无外键，显式清理）；策略/版本删除不改动日志。
- **代码编辑器 + 新版本**：详情页用 CodeMirror 6 编辑源码并保存为新版本，历史版本只读；运行中实例禁止编辑/切换/删除版本；保存前触发运行检查（dry-run），失败在表单内显示中文文案并拒绝保存。**旧详情 textarea 已于批次 2删除；新建双入口（R-24）与详情（R-01）均为 CodeMirror**。
- **运行检查 dry-run**：保存/启动策略触发分层 dry-run（真实 bwrap + 多品种/多周期样例 bar + fake broker），零交易副作用、失败 fail-closed、不启动 LIVE；由独立 `strategy_validation` 进程执行，API 不持 bwrap 权限；`VALIDATION_REDIS_URL` 必填 fail-closed（不回退 `REDIS_URL`，设计页回退口径待 architect 统一）。**残余 UI P2 已于 2026-12-03 收口**（B2-UI-02/03/04/05 FIXED、B2-UI-01 按主题口径 ACCEPTED），策略 UI 验收 E2E 已从旧 `ui_acceptance_offline.spec.ts` 拆到 `strategies_ui_management.spec.ts`（旧文件删除；历史证据仍保留旧文件名注记），历史验收见 git/`backend/data/acceptance/20261202/batch2-strategy-editor/`。
- **默认策略副本（B7.2 / R-22）**：用户创建/bootstrap 时自动 seed 一份 `owner=本人`、`type=USER`、`source_template_key=DEFAULT_TREND_ATR` 的普通副本，列表显示「默认」tag；副本可编辑、删除、回测、运行（仍受配额/账号/R-10/风控约束）；`web_users.default_strategy_seeded_at` 记录已 seed，**删除后刷新/重新登录不重建**。回测新建策略下拉默认选中该副本，不再出现「内置趋势策略（TREND_ATR）」；用户没有任何策略时下拉提示并禁用提交。
- **常用策略模板（B7.2 / R-24）**：`GET /api/strategies/templates` 返回模板清单（key/名称/说明/参数 schema/默认参数/默认品种/支持周期），**不返回 code**；常用策略创建只提交模板 key，服务端注入 code/schema，前端不得内置模板副本。新增常用策略需在 `default_strategies.py` 注册新模板 key。
- **刷新/竞态**：右上「刷新」同时刷新列表、当前详情与实例；切换策略带请求序号，旧响应不覆盖新选择；实例启停按钮按实例独立 loading，不再静默 return（F-22/F-23/F-24，`021a050`）。
- **弹窗内错误**：新建/保存/删除/日志失败在弹窗或表单内显示中文错误，不再被页面顶部 alert 的遮罩挡住。
- **策略列表状态不是运行状态**：列表 tag 使用策略状态（`READY`/中文），实例运行状态在「运行实例」区展示。
- **实例信息展示有限**：实例行显示版本、订阅、资金、最近 bar、状态（中文）、`last_error`；`last_heartbeat_at`/`daily_pnl`/`slice_peak` 未展示。
- **自动跟踪名单 A 批限制**：`auto_turnover` 当前只到校验/预览/快照持久化/实例初始状态/SDK 只读视图与 dry-run 合成样本；每日收盘后评估、cutoff 预置、21:00 生效门禁、CLOSE-only/订阅释放、auto 回测/scan、live 名单注入与前端均未实现（B/C/D 批）。自动预览使用当前资格映射/注册表/乘数，非 PIT，历史结论有偏差；stored/computed 与 `snapshot_hash`/digests 见 `strategy-ir-and-runtime.md §16`。
- **管理员归属**：管理员默认按“我的/指定用户/全部”筛选；列表不显示 owner 名称时仍难以从行内区分归属。
- **R-10 默认开启**：单品种 30%/总持仓 90%，策略版本可覆盖；手工单不受 R-10 限制；超限拒绝并写审计。默认值变更需重新评估（product 决策）。
- **运行中切换账号会停实例**：这是设计行为（避免旧持仓订单发到新账号），不是缺陷；页面不主动提示，需刷新后从 `STOPPED`/`last_error` 与审计中确认（`backend/.../strategy_core.py:220-235`、`backend.md` 预警表）。
- **P2-01 admin 多 owner `activeId`**：实例启动时按当前激活账号解析（`resolve_runtime_account`）；admin 的 `activeId` 取列表第一个 `is_active`，可能绑定到非预期账号。
- **P2-02 下单 POST 无 `account_id`**：策略实例下单由运行时绑定账号，不经过手动下单 POST；本页不走该契约，P2-02 对本页不适用。
- **P2-03 请求超时**：策略/实例/日志请求统一 15s 超时/`AbortSignal`，挂起会超时并显示友好中文错误；页面级取消按钮仍属 U-07。
- **B-005 综合 soak 未执行**：综合 soak 当前 DEFERRED（触发=代码冻结），多实例长稳、崩溃恢复、内存/心跳无 soak 证据。
- **数据侧已知问题（回测输入不可信）**：12 个夜盘品种 2026-11-05 分钟数据存在未来时间戳（实测 `ad/ag/al/ao/au/cu/ni/pb/sc/sn/ss/zn`，18:29 时点已有 21:41–23:58 的行），疑似前一交易日夜盘被错写；策略实例预热与回测输入都可能受影响。
- **无配额展示**：页面不显示普通用户剩余配额与实盘授权状态，只有提交失败时由后端返回中文错误。
