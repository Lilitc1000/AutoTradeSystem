# 策略库（/strategies）功能基线

> **需求状态以 `docs/features/requirements/current.md`（`v2 FROZEN 2026-11-14`）为准**
> （相关条目：R-01/R-09/R-22/R-23/R-24）。
> 冻结口径：新建策略双入口（常用策略只表单 / 自定义 CodeMirror6 + `PARAM_SCHEMA`，显示 label 不显示 key，禁止 JSON）；
> 默认策略在用户创建时 seed 普通副本，可编辑/删除/回测/运行，删后不重建（详见 current.md §7.1）。
> **多周期多规则（R-23）契约见 `docs/features/strategy-ir-and-runtime.md`**：`STRATEGY_PLAN` + `Strategy IR v1`（常用策略）
> 或 `STRATEGY_PLAN` + 代码（自定义代码，SDK v2），替代旧 `context→trigger` 二段式。
> **B8-A～E 已于 2026-11-18 实现并提交**（`3a38a4f`/`f3d446b`/`1254c62`/`62d5279`/`06f3055`/`06c7c50`/`d8f5f8c`）：新增 `kind/plan/ir`、四表、IR/CODE live runtime、SDK v2、state/events/ownership/timeline、旧运行时退役。
> **B8-F 证据收口（2026-11-18）**：**R-23.1/23.5/23.6/23.7/23.8 `VERIFIED_DONE`；R-23.2/23.3/23.4 `PARTIAL`**（R-23.3 仅 LIVE 子段 BLOCKED：LIVE 未启用；越权动作已由真实 bwrap + T3 总线零发布 4 passed 升 VD；规则页文案已修复即 P-31 关闭，见 `current.md §7.1.4`）。
> **2026-11-20 R-23.4 补证**：**手工平到 0 释放 ownership 与外部持仓不接管均 T3 PASS**（`20261120/r234-limited`、`r234-external`）；**换月 T1 发现 CLOSE 合约/价格/回填问题（修复仅 `git stash@{0}`）、账号隔离 BLOCKED**，R-23.4 仍 `PARTIAL`；**R-23.2 真实网络断线 BLOCKED**。本文描述**当前**行为，不标需求 DONE。
> **2026-12-03 批次 2（R-01/R-03/R-09 完成，PASS(SIM)）**：策略详情源码与历史版本预览统一 **CodeMirror 6**（`.cm-editor`，高亮/行号/缩进，运行中版本只读），旧源码 `textarea` 删除；详情参数按 `PARAM_SCHEMA` 渲染**四类结构化字段**（数字/布尔/枚举/文本），显示 label 不显示 key、非法值内联错误、payload 结构化生成，旧 `schemaText` 裸 JSON 主路径删除；保存/启动策略触发**分层沙箱 dry-run**（最小启动层 + 多品种/多周期短样例 + fake broker，**零副作用**、**失败 fail-closed**），由独立 `strategy_validation` 进程执行（无 DB/CTP、不读 `.env`、只挂 backend、API 不加 cap）；旧 `/validate` 删除。需求状态见 `current.md §8.1`（R-01/R-03/R-09 `VERIFIED_DONE`，不要求真实 T3）。**UI P2 已于 2026-12-03 收口**（02/03/04/05 FIXED、01 按主题口径 ACCEPTED）；策略 UI 验收 E2E 已拆分到 `strategies_ui_management.spec.ts`（旧 `ui_acceptance_offline.spec.ts` 删除，历史证据保留旧名注记）；`VALIDATION_REDIS_URL` 文档口径见 `backlog.md §1.9`。

> 当前代码事实（2026-11-15 更新）：列表与详情已分离（`StrategiesView` + `StrategyDetailView`），
> 实例不再选择 SHADOW/SIM/LIVE，启动时绑定当前激活交易账号；R-10 默认单品种 30% / 总持仓 90%。
> **B7.2（`02f9bf9`）已落地 R-22/R-24**：用户创建时 seed 默认策略普通副本（删后不重建）；新建分「常用策略（只表单）/ 自定义策略（CodeMirror 6 + `PARAM_SCHEMA`）」，新建路径无 JSON 输入；删除仅被 `PENDING`/`RUNNING` 回测或实例阻塞，历史回测不阻塞并保留策略名称快照。需求状态见 `current.md §7.1.3/§7.1.5`。

## 功能描述

`/strategies` 是策略库工作台：列表显示策略与启停状态，点击进入详情；详情展示代码编辑器、不可变版本历史（可查看/切换/删除）与运行实例，支持保存新版本、创建实例、批量启停和查看实例日志。代码执行由 `strategy_core --from-db` supervisor 加载 IR/CODE 实例：IR 在父进程按冻结快照求值，CODE 每实例一个 bwrap `live_sandbox_worker`；旧 sandbox/`strategy_worker` 入口已在 B8-E 删除，LEGACY 只读。本页只做管理与状态展示。

**B8 当前行为（2026-11-18，已提交）**

- **创建/版本**：`POST /api/strategies` 支持 `mode=IR`（`STRATEGY_PLAN`+`ir`）与 `mode=CODE`（`STRATEGY_PLAN`+`source_code`+`entrypoints`），PLAN 必填；`POST /api/strategies/plan/validate`、`/ir/validate` 返回 `valid/normalized/hash`；`kind=LEGACY` 历史版本只读，启动/重跑回测 422 `LEGACY_BACKTEST_READONLY`。
- **运行**：`strategy_core` 只路由 `IR`/`CODE` 到 live runtime；`LEGACY`/NULL 一律 `LEGACY_STRATEGY_RETIRED`（实例 STOPPED + 审计 + RiskEvent）。IR 在父进程按冻结快照求值；CODE 每实例一个 bwrap `live_sandbox_worker`（SDK v2，只读/意图 API，私有属性防护）。
- **执行/归属**：`next_open` 单根执行窗口、无 TTL；`strategy_order_intents` 取消/UNKNOWN、`strategy_position_ownership` 归属；同账号/品种并发开仓只允许一个 ownership，另一个在发单前 `OWNERSHIP_CONFLICT` 阻断；SIM 重启做 ownership↔柜台对账（差异注入已验证）。
- **可观测**：`GET /api/strategies/instances/{id}/state|events|ownership`；`/api/backtest/runs/{id}/timeline`；前端 `InstanceStatePanel`/`ConditionTreeEditor`/`StageChainEditor`/`BacktestTimeline`；未声明字段 `null`+`declared=false`。
- **回测**：`kind=IR` 走 `IrBacktestEngine`，报告含 `rules/timeframes/execution_mode/execution_check/lookahead_check/timeline`；`CODE` 仍走回测沙箱；内置策略报告映射（R-11.12）未变。

**批次 2 当前行为（2026-12-03，R-01/R-03/R-09，PASS(SIM)）**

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
- 实例列表：`GET /api/strategies/instances`；返回 `instance_id`/`strategy_pk`/`param_version`/`status`/`subscriptions`/`capital_slice`/`last_bar_ts`/`last_heartbeat_at`/`last_error` 等；实例启动时绑定当前激活交易账号，由账号环境决定仿真/实盘，不再由用户选择模式。
- 新建实例：`POST /api/strategies/{strategy_id}/instances`；实例初始状态 `STOPPED`，版本必须存在，订阅格式 `symbol@interval`，`capital_slice` 必须为正。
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

## 策略向导与详情 UI（B8-D）

> 已实现（`StrategyWizardView.vue`/`StrategyDetailView.vue`，R-23.6 `VERIFIED_DONE`）。本页描述当前行为；IR/CODE 与运行时契约见 `strategy-ir-and-runtime.md`。

- **新建向导**：`/strategies/new` 全页三步——① 类型与品种 → ② 规则与阶段 → ③ 参数确认；替代旧 820px 弹窗。
- **入口**：常用策略（表单生成 PLAN，只读展示）/ 自定义策略（CODE 只编辑 PLAN 元数据：规则 id/名称/摘要/执行周期 + 代码）；PLAN 不参与执行，规则 id 与 IR 规则/代码 entrypoint 一一对应。
- **规则编辑**：条件树支持 `AND/OR/NOT` 嵌套、三值逻辑（UNKNOWN 不触发）；前端只构造结构，**求值以后端为准**；阶段为纵向 phase 链，不提供状态机画布（不做拖拽/连线）。
- **执行语义**：`next_open` 单根窗口，**无 TTL**，不提供有效期/等待根数控件。
- **实例监控**：行粒度 = 账号 + 品种 + 规则；每品种独立状态/持仓/阶段/原因，单品种异常不阻断其他品种；未声明阶段显示“未声明”而非伪造。
- **窄屏**：760 宽单列，底部操作条可见、页面不横滚，表格只在容器内横滚。

## 操作走查清单

| # | 操作 | 预期 | 现状与证据 |
|---|---|---|---|
| 1 | 登录后打开 `/strategies`。 | 页面标题「策略库」、副标题、右上「刷新」「新建策略」；左侧「策略」卡片列出策略（名称、状态 tag、ID、绑定品种），右侧默认自动选中第一条并显示详情；页面顶部有沙箱/权限说明 alert（`StrategiesView.vue:332-390`）。 | 现状如左侧所述；页面结构未实测。 |
| 2 | 当前用户没有任何策略。 | 左侧显示「还没有策略」；右侧显示「选择左侧策略查看详情」；「新建策略」仍可用（`GET /api/strategies` 返回空数组）。 | 现状如左侧所述；无策略空态未实测。 |
| 3 | 模拟策略列表接口失败。 | 页面顶部出现 error alert（可关闭，无重试按钮）；左侧保留上一次列表或保持空态；详情区不自动清空（`StrategiesView.vue:59-75`、`349-351`）。 | 现状如左侧所述；D-05 反馈待确认。 |
| 4 | 查看选中策略的详情。 | 详情页显示策略名称、类型（中文）、当前版本；左侧历史版本按 v 倒序，可查看/切换/删除（运行中禁止）；中间代码编辑器展示当前版本代码；右侧展示检查/保存新版本/启停与 R-10 配置；列表 tag 为策略状态（通常 `READY`/中文），不是实例运行状态。 | 现状如左侧所述；W12-C2 实现，D 批复验。 |
| 5 | 点击左侧另一条策略。 | 进入对应策略详情并重新拉取详情；切换请求带序号/旧响应丢弃，快速连续切换不会被旧响应覆盖；失败在页面内提示。 | 现状如左侧所述；F-23 修复（`021a050`）。 |
| 6 | 点击右上「刷新」。 | 同时刷新策略列表、当前详情与实例列表；轮询/刷新静默，不出现周期性 spinner。 | 现状如左侧所述；F-22 修复（`021a050`）。 |
| 7 | 点击「新建策略」，选择「常用策略」或「自定义策略」。 | 顶部二选一：**常用策略只渲染表单**（模板下拉 + 参数中文 label，无代码框、无 JSON 框，服务端注入模板 code/schema）；**自定义策略**用 CodeMirror 6 代码框 + `PARAM_SCHEMA` 结构化参数行（名称/类型/默认值/label），显示 label 不显示 key；「取消」不发请求；成功后 toast「策略已创建，版本 1 已冻结」，弹窗关闭并进入详情，列表与版本刷新。 | B7.2 真实浏览器 + 真实 API：常用/自定义均创建成功；`textarea count 0`、`.cm-editor` 存在、无内部 key（`20261115/b72`）。 |
| 8 | 新建策略时留空名称/模板/代码、参数定义缺 label，或后端校验失败（语法/导入白名单）。 | 表单内中文提示、弹窗保持打开；自定义参数行缺显示名称提示「请填写变量名」；后端 422 `PARAM_SCHEMA_LABEL_REQUIRED` 显示中文「参数定义缺少显示名称（label/title）」；页面级错误仍可能被弹窗遮罩挡住（已知限制）。 | B7.2 真实浏览器（`ui-create-custom-invalid.png`）+ 真实 API（`api-invalid-schema.json`）。 |
| 9 | 对选中策略点击「保存新版本」。 | 弹窗预填当前代码（CodeMirror）与最新版本的**结构化参数表单**（按 `PARAM_SCHEMA`），changelog 可空；保存前触发运行检查（dry-run，失败 fail-closed 拒绝保存）；保存成功 toast「新版本已保存」，版本号 +1，当前代码与 `params_schema` 更新，版本列表倒序显示新版本（`openVersion`/`submitVersion`）。 | 批次 2：CodeMirror + 四类参数 + 运行检查门禁；`vue-tsc` 0、Vitest 1056、E2E 7 passed。 |
| 10 | 查看版本语义与配额。 | 历史版本只读、可查看/切换，删除需二次确认；运行中或被实例/回测引用的版本禁止删除；旧实例保持创建时绑定的 `param_version`，不自动跟随新版本；普通用户超配额时后端拒绝并显示中文错误。 | 现状如左侧所述；W12-C2 实现，D 批复验。 |
| 11 | 点击「新建实例」，选择版本、填写订阅、资金切片后创建。 | 弹窗版本下拉为 vN + changelog；订阅按 `symbol@interval` 逗号分隔；**无 SHADOW/SIM/LIVE 模式选择**，启动时绑定当前激活交易账号；资金切片默认 1000000；成功后提示“实例已创建，点击启动后开始运行”，自动切到「运行实例」tab，新实例状态 `STOPPED`（中文“已停止”）。 | 现状如左侧所述；W12-C2 实现，D 批复验。 |
| 12 | 新建实例时填写非法订阅、资金 ≤0，或触发 LIVE 权限/实例数/订阅品种配额限制。 | 订阅缺少 `@`、为空、资金非正时前端直接提示；LIVE 未开通、超实例数/订阅品种数时后端 422 中文文案；错误显示在页面顶部，弹窗不关闭（可能被遮罩挡住）。 | 现状如左侧所述；D-05 反馈待确认。 |
| 13 | 对 `STOPPED` 实例点击「启动」。 | 按钮进入 loading；接口立即置 `STARTING` 并刷新一次实例列表；supervisor 在 2s 内拉起沙箱后置 `RUNNING`；页面之后不再自动刷新，需再次操作或重新进入页面才能看到 `RUNNING`（`toggleInstance`、`strategy_core.py:180-210`）。 | 实测：strategy-20261106-0137 启动 `STOPPED→STARTING→RUNNING` 正常。 |
| 14 | 对 `RUNNING`/`STARTING`/`RECOVERING` 实例点击「停止」。 | 无二次确认，直接 `POST .../stop`；接口立即置 `STOPPED`，supervisor 下一轮巡检取消沙箱任务；按钮 loading，成功 toast「实例已停止」，实例列表刷新（`stop_instance`）。 | 实测：strategy-20261106-0137 停止正常。 |
| 15 | 一个实例操作尚未返回时，点击另一个实例的启动/停止。 | 每个实例按钮独立 loading；其他实例按钮可用，不再静默 return；请求失败有明确中文提示。 | 现状如左侧所述；F-24 修复（`021a050`）。 |
| 16 | 观察运行异常与恢复中的实例。 | `last_error` 以红字显示实例行内；supervisor 捕获异常后置 `RECOVERING` 并按 4/8/16/30s 退避重试，写 `strategy.crash` 审计；页面需刷新才看到状态变化（`strategy_core.py:220-250`）。 | 现状如左侧所述；`RECOVERING` 恢复未实测。 |
| 17 | 重启 `strategy_core`（或整机重启）后观察已有实例。 | supervisor 自动加载 `STARTING`/`RECOVERING`/`RUNNING` 实例并恢复持仓/状态/历史，恢复模式只允许保护性平仓；日志出现「检测到中断，已恢复持仓/状态/历史并进入保护模式」，审计写 `strategy.recover`；页面不自动刷新（`strategy_core.py:404-475`）。 | 现状如左侧所述；B-005 soak 未跑，重启恢复无证据。 |
| 18 | 实例运行中在顶栏切换激活交易账号。 | 该实例被置 `STOPPED` 并记 P0 RiskEvent（设计行为），不会用新账号重启旧持仓；页面需刷新才看到 `STOPPED` 与 `last_error`（`AccountBindingChanged` 分支）。 | 现状为设计行为（运行中切账号停实例）；页面不主动提示。 |
| 19 | 点击实例行「日志」。 | 弹窗打开并 loading，展示最近 200 条日志（时间、级别 tag、消息），最新在上；无日志显示「暂无日志」；请求失败在弹窗内显示中文错误，不再被页面顶部遮罩挡住；请求层 15s 超时（P2-03）；仍无自动刷新、分页或级别过滤。 | 现状如左侧所述；弹窗内错误已接，P2-03 超时已接。 |
| 20 | 删除策略/版本/实例。 | 详情页提供删除策略/版本/实例入口，二次确认并提示影响；后端 `DELETE /api/strategies/{id}`、`DELETE .../versions/{n}`、`DELETE /api/strategies/instances/{id}` 可用；运行中实例禁止切换/删除版本、禁止删除实例；**策略被 `PENDING`/`RUNNING` 回测或实例引用时 409 中文提示；历史回测不阻塞，删除后历史记录仍可读且显示策略名称快照**；删除实例同时清理其运行日志。 | B7.2 真实 API：`delete-blocked-pending/running.json`（409）、`delete-completed-ok.json`（200）、`ui-delete-confirm-text.txt`、`history-after-delete.txt`。 |
| 21 | 编辑已有策略代码。 | 详情页 CodeMirror 编辑器可编辑，保存即生成新版本（不原地改历史版本）；保存前触发运行检查（结构/沙箱/短样例，失败 fail-closed 拒绝），失败在表单内显示中文文案；运行中实例禁止编辑/切换/删除版本。 | **批次 2 已实现（R-01）：详情为 CodeMirror（`.cm-editor`），旧 textarea 删除；运行检查面板展示 dry-run 结果**。 |
| 22 | 分别用普通用户与管理员登录，并尝试访问他人策略/实例。 | 普通用户只看到本人策略与实例；管理员看到全部策略与实例，但列表不显示 `owner`，无法区分归属；越权访问返回 404/422「无权访问该策略资源」；管理员在「运行实例」tab 也只能看到当前选中策略的实例。 | 现状如左侧所述；多用户隔离/权限走查通过；管理员不显示归属见已知限制。 |
| 23 | 创建/保存/启动/停止/日志请求挂起。 | 请求层统一 15s 超时/`AbortSignal`，超时显示友好中文错误（P2-03，`cb05621`）；页面级取消按钮仍属 U-07，按钮在请求期间保持 loading。 | 现状如左侧所述；P2-03 超时已接。 |
| 24 | 查看页面上的配额与实盘授权提示。 | 页面展示策略级 R-10 配置（单品种 30%/总持仓 90%，版本可覆盖）；剩余配额与 `live_enabled` 仍只在提交被拒时给出中文错误；手工单不受 R-10 限制。 | 现状如左侧所述；W12-C2 实现，D 批复验。 |

## 已知限制/例外

- **删除规则（B7.2 更新）**：策略删除只被 `PENDING`/`RUNNING` 回测阻塞（409 `STRATEGY_IN_BACKTEST`）或被实例阻塞（409 `STRATEGY_HAS_INSTANCES`）；**历史 `SUCCEEDED/COMPLETED` 回测不再阻塞删除**，删除确认说明「历史回测记录会保留并继续显示该策略名称」，历史行保留名称快照。版本/实例删除与运行中限制不变；实例删除同事务清理 `strategy_logs`（表无外键，显式清理）；策略/版本删除不改动日志。
- **代码编辑器 + 新版本**：详情页用 CodeMirror 6 编辑源码并保存为新版本，历史版本只读；运行中实例禁止编辑/切换/删除版本；保存前触发运行检查（dry-run），失败在表单内显示中文文案并拒绝保存。**旧详情 textarea 已于批次 2（2026-12-03）删除；新建双入口（R-24）与详情（R-01）均为 CodeMirror**。
- **运行检查 dry-run（R-09，2026-12-03）**：保存/启动策略触发分层 dry-run（真实 bwrap + 多品种/多周期样例 bar + fake broker），零交易副作用、失败 fail-closed、不启动 LIVE；由独立 `strategy_validation` 进程执行，API 不持 bwrap 权限；`VALIDATION_REDIS_URL` 必填 fail-closed（不回退 `REDIS_URL`，设计页回退口径待 architect 统一）。**残余 UI P2 已于 2026-12-03 收口**（B2-UI-02/03/04/05 FIXED、B2-UI-01 按主题口径 ACCEPTED），策略 UI 验收 E2E 已从旧 `ui_acceptance_offline.spec.ts` 拆到 `strategies_ui_management.spec.ts`（旧文件删除；历史证据仍保留旧文件名注记），详见 `backlog.md §1.9`。
- **默认策略副本（B7.2 / R-22）**：用户创建/bootstrap 时自动 seed 一份 `owner=本人`、`type=USER`、`source_template_key=DEFAULT_TREND_ATR` 的普通副本，列表显示「默认」tag；副本可编辑、删除、回测、运行（仍受配额/账号/R-10/风控约束）；`web_users.default_strategy_seeded_at` 记录已 seed，**删除后刷新/重新登录不重建**。回测新建策略下拉默认选中该副本，不再出现「内置趋势策略（TREND_ATR）」；用户没有任何策略时下拉提示并禁用提交。
- **常用策略模板（B7.2 / R-24）**：`GET /api/strategies/templates` 返回模板清单（key/名称/说明/参数 schema/默认参数/默认品种/支持周期），**不返回 code**；常用策略创建只提交模板 key，服务端注入 code/schema，前端不得内置模板副本。新增常用策略需在 `default_strategies.py` 注册新模板 key。
- **刷新/竞态**：右上「刷新」同时刷新列表、当前详情与实例；切换策略带请求序号，旧响应不覆盖新选择；实例启停按钮按实例独立 loading，不再静默 return（F-22/F-23/F-24，`021a050`）。
- **弹窗内错误**：新建/保存/删除/日志失败在弹窗或表单内显示中文错误，不再被页面顶部 alert 的遮罩挡住。
- **策略列表状态不是运行状态**：列表 tag 使用策略状态（`READY`/中文），实例运行状态在「运行实例」区展示。
- **实例信息展示有限**：实例行显示版本、订阅、资金、最近 bar、状态（中文）、`last_error`；`last_heartbeat_at`/`daily_pnl`/`slice_peak` 未展示。
- **管理员归属**：管理员默认按“我的/指定用户/全部”筛选；列表不显示 owner 名称时仍难以从行内区分归属。
- **R-10 默认开启**：单品种 30%/总持仓 90%，策略版本可覆盖；手工单不受 R-10 限制；超限拒绝并写审计。默认值变更需重新评估（product 决策）。
- **运行中切换账号会停实例**：这是设计行为（避免旧持仓订单发到新账号），不是缺陷；页面不主动提示，需刷新后从 `STOPPED`/`last_error` 与审计中确认（`backend/.../strategy_core.py:220-235`、`backend.md` 预警表）。
- **P2-01 admin 多 owner `activeId`**：实例启动时按当前激活账号解析（`resolve_runtime_account`）；admin 的 `activeId` 取列表第一个 `is_active`，可能绑定到非预期账号。
- **P2-02 下单 POST 无 `account_id`**：策略实例下单由运行时绑定账号，不经过手动下单 POST；本页不走该契约，P2-02 对本页不适用。
- **P2-03 请求超时**：策略/实例/日志请求统一 15s 超时/`AbortSignal`，挂起会超时并显示友好中文错误；页面级取消按钮仍属 U-07。
- **strategy_core 运行版本可能落后**：容器进程 `python3 -u -m futures_trading.processes.strategy_core --from-db` 启动于 2026-11-03 10:33:54，而 `processes/strategy_core.py`、`trading/application/strategy_service.py`、`strategy_runtime.py` 等文件最后修改于 2026-11-05 11:59；走查看到的启动/停止/恢复/日志行为可能不代表当前代码（API 层 `api_dashboard` 进程 2026-11-05 12:33 已晚于这些源码）。
- **B-004 / B-005 soak 未执行**：M4-F-2 24h SHADOW soak 与最终综合 soak 均为 TODO；多实例长稳、崩溃恢复、内存/心跳无 soak 证据。
- **数据侧已知问题（回测输入不可信）**：12 个夜盘品种 2026-11-05 分钟数据存在未来时间戳（实测 `ad/ag/al/ao/au/cu/ni/pb/sc/sn/ss/zn`，18:29 时点已有 21:41–23:58 的行），疑似前一交易日夜盘被错写；策略实例预热与回测输入都可能受影响。
- **无配额展示**：页面不显示普通用户剩余配额与实盘授权状态，只有提交失败时由后端返回中文错误。
