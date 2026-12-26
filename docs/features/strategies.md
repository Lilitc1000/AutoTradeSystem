# 策略库（/strategies）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

`/strategies` 是策略库工作台：列表显示策略与启停状态，点击进入详情；详情展示代码编辑器、不可变版本历史（可查看/切换/删除）与运行实例，支持保存新版本、创建实例、批量启停和查看实例日志。代码执行由 `strategy_core --from-db` supervisor 加载 IR/CODE 实例：IR 在父进程按冻结快照求值，CODE 每实例一个 bwrap `live_sandbox_worker`；旧 sandbox/`strategy_worker` 入口已在 B8-E 删除，LEGACY 只读。本页只做管理与状态展示。

### 策略/IR/CODE 运行时行为

- **创建/版本**：`POST /api/strategies` 支持 `mode=IR`（`STRATEGY_PLAN`+`ir`）与 `mode=CODE`（`STRATEGY_PLAN`+`source_code`+`entrypoints`），PLAN 必填；`POST /api/strategies/plan/validate`、`/ir/validate` 返回 `valid/normalized/hash`，并新增 `universe_policy/policy_hash/dynamic_required_data`（static 旧字段保持）；`universe` 可为 static `symbols` 或 auto `auto_turnover` policy（§16 of `strategy-ir-and-runtime.md`）；后端兼容的模板创建（`template_key`，**非前端新建入口**）可带顶层 `universe_policy` 生成 auto PLAN（§16.8），static 模板仍走 `universe`；`kind=LEGACY` 历史版本只读，启动/重跑回测 422 `LEGACY_BACKTEST_READONLY`。
- **运行**：`strategy_core` 只路由 `IR`/`CODE` 到 live runtime；`LEGACY`/NULL 一律 `LEGACY_STRATEGY_RETIRED`（实例 STOPPED + 审计 + RiskEvent）。IR 在父进程按冻结快照求值；CODE 每实例一个 bwrap `live_sandbox_worker`（SDK v2，只读/意图 API，私有属性防护）。SDK 提供只读 `ctx.membership()/instrument()/instruments()`（static 默认 active=订阅品种、exit-only/staged 空、blocked=false；auto 由父进程注入冻结名单）。
- **自动跟踪名单（Rolling Universe）**：auto_turnover 可用于 IR/CODE 的 `plan.universe`，也可通过后端兼容的模板创建（`template_key + universe_policy`，§16.8 of `strategy-ir-and-runtime.md`；**非前端新建入口**）生成；`GET /api/universe/catalog`、`POST /api/universe/preview`、`GET /api/universe/snapshots(+/id)` 提供参考名单与快照。auto 实例创建不接受客户端 subscriptions（非空 422 `UNIVERSE_SUBSCRIPTIONS_DERIVED`），初始 `strategy_instance_universes` 为空 active + `entry_blocked=true/UNIVERSE_SNAPSHOT_MISSING`、revision=0，`universe_mode=auto_turnover`、`universe_status=BLOCKED`，`runtime_config.universe={"mode":"auto_turnover","policy":{...}}` 无 symbols；自动名单受 owner 的「单实例最大订阅品种数」配额上限（默认 10，管理员同样适用；见下文与 §16.7）。`strategy_core` 的 universe 协调器按维护 marker 每日收盘后评估、20:30 前预置、下一交易时段首段（含夜盘）应用，维护 exit-only/订阅释放并向 live runtime/worker 注入名单；自动回测按交易日历逐日重建；自动策略禁用参数扫描；`GET /api/strategies/instances/{id}/universe(+/history)` 提供实例当前/预置/释放状态（static 422 `UNIVERSE_NOT_APPLICABLE`）。用户可见行为见下文「自动跟踪品种范围（Rolling Universe）」；非 PIT 与边界见 §16.7，不回落默认40。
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
- 常用策略模板（后端内部/兼容）：`GET /api/strategies/templates`；返回模板 key/名称/说明/参数 schema/默认参数/默认品种/支持周期，**不返回 code**（`default_strategies.py`）；模板支持手动（`universe`）与自动跟踪（`universe_policy`）两种品种来源。**前端新建向导不再加载/展示模板选项，也不调用模板创建；模板仅用于新用户默认 seed 副本与后端兼容 API。**
- 新建策略：`POST /api/strategies`；**前端新建向导仅提交三种预设生成的 PLAN+IR 或自定义 CODE，不提交 `template_key`**；后端兼容的模板分支提交 `template_key`（服务端注入模板 code/schema/default_params，前端不可伪造 code），并可选提交 `universe_policy` 生成 auto_turnover PLAN（自动模式 `universe` 必须省略或 `[]`；非空 422 `UNIVERSE_TEMPLATE_CONFLICT`；错误 path `/universe_policy/...`；static 模板 payload/输出不变，见 `strategy-ir-and-runtime.md §16.8`）；自定义策略提交 `code` + `params_schema`（`PARAM_SCHEMA` 结构化生成）或 IR 提交 `plan + ir` + `universe_policy` 仅在 `plan.universe` 内；服务端 `validate_strategy_code` 做语法/导入白名单校验，写入策略与版本 1（changelog「初始版本」），状态 `READY`；缺 label 的 schema 返回 422 `PARAM_SCHEMA_LABEL_REQUIRED`。
- 新版本：`POST /api/strategies/{strategy_id}/versions`；只增不改，同时更新策略当前 `code`/`params_schema`。
- 版本指针（`current_version`，永久口径）：它是策略的“默认版本指针”，只用于详情展示与新建实例/回测的默认版本；**实例版本在创建时由 `strategy_version_pk` 固定**，重启沿用，不自动跟随 `current_version`。切换 `PUT /api/strategies/{id}/current-version` 在有实例 `STARTING/RECOVERING/RUNNING` 时 409 `INSTANCE_RUNNING`，成功同步顶层 `code`/`params_schema` 并写审计 `strategy.version.switch`；不改运行中实例。删除版本受实例/回测引用保护（`VERSION_IN_USE`/`VERSION_IN_BACKTEST`/`VERSION_IS_CURRENT`/`LAST_VERSION`），删除策略禁止依赖 ORM 级联（`STRATEGY_HAS_INSTANCES`/`STRATEGY_IN_BACKTEST`）。
- 实例列表：`GET /api/strategies/instances`；返回 `instance_id`/`strategy_pk`/`param_version`/`status`/`subscriptions`/`capital_slice`/`last_bar_ts`/`last_heartbeat_at`/`last_error` 等，并新增 `universe_mode`（`auto_turnover|symbols|null`）与 `universe_status` 摘要（auto：`UNINITIALIZED/BLOCKED/STAGED/ACTIVE/EMPTY`；static/LEGACY 为 `null`）；实例启动时绑定当前激活交易账号，由账号环境决定仿真/实盘，不再由用户选择模式。
- 新建实例：`POST /api/strategies/{strategy_id}/instances`；实例初始状态 `STOPPED`，版本必须存在，static 订阅格式 `symbol@interval`，`capital_slice` 必须为正；auto 实例不收客户端订阅并返回 `universe_mode/universe_status`（见上）。
- 启动/停止：`POST /api/strategies/instances/{instance_id}/start|stop`（详情页支持批量）；启动只置 `STARTING`，实际执行由 supervisor 在 2s 巡检窗口内拉起；停止立即置 `STOPPED`，supervisor 下一轮取消沙箱任务。无激活账号时允许创建 STOPPED 实例，但启动被拒。
- 日志：`GET /api/strategies/instances/{instance_id}/logs?limit=200`；后端按 `ts desc` 返回最近记录（最多 500 条），前端原序展示（最新在上）。
- 权限与配额：普通用户创建策略/版本/实例受 `quota_service.py` 配额（策略数、单策略版本数、实例数、实盘实例数、订阅品种数）约束；绑定实盘账号的实例还需 `live_enabled`；管理员绕过这些创建配额（static 订阅品种数校验同样豁免）；**但自动跟踪的名单上限 `max_symbols_per_instance` 对管理员同样适用（见下）**。表单内错误用中文文案展示，不显示 API 原文。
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
- **入口**：创建方式仍为「常用策略 / 自定义策略」；**常用策略来源仅三种预设：预设·单周期 / 预设·方向+触发 / 预设·多阶段**（表单生成 PLAN+IR，只读展示），**不再提供模板来源/模板选择，也不调用 `createFromTemplate`**；自定义策略（CODE 只编辑 PLAN 元数据：规则 id/名称/摘要/执行周期 + 代码）；PLAN 不参与执行，规则 id 与 IR 规则/代码 entrypoint 一一对应。
- **规则编辑**：条件树支持 `AND/OR/NOT` 嵌套、三值逻辑（UNKNOWN 不触发）；前端只构造结构，**求值以后端为准**；阶段为纵向 phase 链，不提供状态机画布（不做拖拽/连线）。
- **执行语义**：`next_open` 单根窗口，**无 TTL**，不提供有效期/等待根数控件。
- **实例监控**：行粒度 = 账号 + 品种 + 规则；每品种独立状态/持仓/阶段/原因，单品种异常不阻断其他品种；未声明阶段显示“未声明”而非伪造。
- **窄屏**：760 宽单列，底部操作条可见、页面不横滚，表格只在容器内横滚。

## 自动跟踪品种范围（Rolling Universe）

> 用户可见术语见 `docs/agents/product.md`；字段/状态与完整失败矩阵见 `strategy-ir-and-runtime.md §16`，后台进程见 `system-data-strategy.md`，回测见 `backtest.md`。

- **品种来源二选一**：新建策略向导的「品种来源」为「手动选择 / 自动跟踪」，默认手动；切换不弹确认，手动草稿保留、切回可继续，自动条件也保留。自动模式隐藏手选品种树与默认勾选，不读取 `default40`、不发送 `symbols`、不把默认池当候选或失败回退；手动模式行为和原有默认勾选不变。已有手动策略保持手动；要自动跟踪需新建策略，或通过版本 API 写入新的 auto `plan.universe`；前端不提供详情原地编辑跟踪条件。
- **跟踪条件**：准入分组（`RETAIL` 默认，仅散户可做；`GATE_100K`/`GATE_500K` 可选；`UNKNOWN`/数据不足不可选）、统计窗口（默认 20 个交易日，1..250）、日均成交额门槛（默认 20 亿元，允许两位小数，后端以整数元接收，1..10^15）；评估/生效/移出策略固定为「每日收盘后 / 下一交易日首段 / 仅平仓」。所选分组内所有已注册、有行情源且窗口数据完整的品种都参与评估（无最低人数/排名门槛；快照保存全部合格成员）；`close × volume × multiplier` 精确合计 ≥ 门槛 × N 才入选，`avg_turnover_yuan` 仅展示。**实际运行名单受用户「单实例最大订阅品种数」配额 `max_symbols_per_instance`（默认 10，管理员同样适用；0 允许空名单）限制**：按窗口 `total_turnover_yuan` 降序、同额 symbol 升序取前 N；配额只裁剪读取/生效名单，不改快照的全量合格成员；条件提示同步说明「实际运行名单受单实例最大订阅品种数配额限制，按日均成交额从高到低保留前 N 个」。**准入分组只表示交易所适当性门槛，不校验账号验资/交易权限**；选门槛组时向导显示权限提示。跟踪条件随版本冻结，详情只读。
- **向导参考名单**：预览只读 `POST /api/universe/preview`，标「参考名单」而非生效名单；首次进入自动模式按默认条件加载，修改条件后旧结果标注「条件已修改…」；支持加载中/就绪/合法空名单/过期/未生成/加载失败；加载失败或未就绪不阻塞创建，但不得把旧数据标成最新；合法空名单仍可创建。预览不落库、不排期，默认取最新维护完成日（无 marker 时取最新快照），`as_of` 非法或未就绪返回可行动错误；同 `(policy_hash, as_of)` 已有快照返回 `source=stored`，保证预览与实际应用同源，否则 `computed`。预览按当前用户配额截取 `members`（快照仍全量）：响应含 `member_limit`（配额上限）、`qualified_member_count`（截取前全量合格数），`counts` 仍为全量评估计数；触发配额时摘要显示「共 X 个品种符合条件；受单实例订阅品种数配额上限 N 个限制，按最近 D 个交易日日均成交额从高到低保留前 M 个。」，未触发时维持原「共 X 个品种符合条件，按最近 D 个交易日日均成交额从高到低排列。」。
- **模板与 R-22（后端内部/兼容，非前端入口）**：前端新建向导不再暴露模板选择/模板 auto 入口；「常用策略来源」只有三种预设，不涉及模板或 R-22。模板仅用于新用户默认 seed 副本（R-22/R-24 内部）与后端兼容 API；通过兼容 `template_key`（可带 `universe_policy`）创建时，同一用户同一模板仍最多一份副本（含默认 seed 副本），已有副本返回 409 `TEMPLATE_INSTANCE_EXISTS`（自动/手动相同）；自动模式不得同时提交手选品种（非空 422 `UNIVERSE_TEMPLATE_CONFLICT`）。static 模板 payload/行为不变；前端普通预设不涉及 409。
- **策略详情与实例弹窗**：自动版本头部按模式摘要（如「自动跟踪 · 每日收盘后评估」/当前生效数），规则区只读展示「品种范围、准入分组、统计窗口、日均成交额门槛、评估与生效」以及选门槛组时的权限提示，不拼接当前订阅/品种列表；无原地编辑条件入口。新建实例弹窗选中自动版本时隐藏可编辑订阅行与增删按钮，改为只读展示品种（自动跟踪）、跟踪条件、周期、当前生效名单（取同条件已有实例；取不到给「启动后按生效名单订阅；尚无生效名单时不会开仓」）及「启动后按每日生效名单订阅…」提示；只提交版本与资金切片，不提交手选订阅。手动版本弹窗不变。
- **实例监控「跟踪名单」卡**：只读消费 `GET /api/strategies/instances/{id}/universe`，分块展示：
  - 当前生效名单（`active`，含准入分组、窗口日均成交额、生效日/数据截至日；`active` 为数组而非排行）；
  - 待生效名单（`pending`：下一交易日生效的新纳入/移出，仅在评估成功且未阻断时显示；生效前仍按当前名单执行）；
  - 仅平仓（退出中）：已移出但仍有本实例持仓/未终态单的 `exit_only` 品种；显示「不再新开仓…已有持仓按策略退出，平仓与保护单不受影响；清仓且无未完成订单后自动释放订阅」，不展示订单号/内部码；待生效名单重新纳入该品种时仍留在仅平仓且不释放订阅（`PENDING_REENTRY`），释放前保留运行态与订阅、不提前丢弃状态，待生效后回归当前生效名单；
  - 已移出 · 订阅已释放：仅以 `released[]` 为准（含 `released_at`，默认折叠）；不因列表为空或订阅减少自行推断，**在释放确认前始终留在仅平仓组**；
  - 评估未生效 / 暂停新开仓：`entry_blocked=true` 时显示错误提示，保留上一份生效名单与持仓退出能力、暂停全部新开仓；尚无生效名单时明确「尚无生效名单，已暂停新开仓」；不展示可能失效的待生效块；
  - 合法空名单：无当前成员且无被移出持仓时显示「当前没有符合条件的品种…不会新开仓」而非错误；加载失败显示错误与重试，轮询沿用旧数据时标注可能过期。
  - `subscriptions` 只是行情需求（含待生效新成员与保留的仅平仓），不是生效名单；UI 以 `active/exit_only/staged/released` 为准。
- **评估与生效时刻**：每个交易日收盘后对当日 final 数据评估（维护默认 16:30 完成后写 marker，协调器 5s 内触发，目标 16:35 前生成待生效）；20:30 硬截止（21:00 首段生效前 30 分钟）；下一交易日首段（含夜盘，周五 21:00 归周一）按 `trading_day_of(bar.ts)` 生效；不盘中重选、不追补错过边界。新建/首次启动的 auto 实例若已有 `E==当日` 的已存名单，可作为初始名单（初始化而非盘中切换）；否则空名单/`UNIVERSE_SNAPSHOT_MISSING` 阻断新开，之后须经正常预置与生效边界。E 边界由 `apply_due_universe` 幂等应用；只有 DB apply 成功才标记 runtime 已应用，apply 失败不标记、下一根 bar/协调器重试，期间 gate 按 `UNIVERSE_SYNC_REQUIRED` 阻断旧名单开仓。DB `staged_at` 转本地 naive 后与 20:30 cutoff 比较。
- **移出、退出与释放**：生效日起被移出品种不再新开（OPEN/加仓/反手开仓/限价开仓/resting 新开全部阻断），未成交开仓信号取消；CLOSE/部分平仓/保护单/手工平仓放行，已有持仓按策略退出。订阅释放以「本实例 + 当前绑定账号」为准：无本实例活动持仓归属、本实例该品种持仓为 0、无活动/未知 intent、无活动订单/outbox/保护单，且该品种**不在待生效 PENDING 名单的 target 中**（将重新纳入时 `PENDING_REENTRY` 阻止释放并保留运行态/订阅）；无法确认时保留订阅并重试。释放后订阅集为 `active ∪ 剩余 exit_only ∪ 待纳入`；`removed_effective_day` 记录该品种当前这段仅平仓**最初**进入的生效日（跨多次 application 不变，用于幂等键/审计）。**账号级柜台持仓不为零不阻塞释放**（其他策略/手工仓归属本实例之外），也不作为本实例已清仓证据；真实仓位仍由 CTP `POSITION` demand 持有行情。迟到成交只让持仓进入仅平仓，不放行新开。
- **失败语义**：单品种缺日/重复/坏值/低于阈值仅排除该品种；评估数据失败在 20:30 前持续重试，到点仍失败或错过预置边界则进入全局失败（`BLOCKED_GLOBAL`/`MISSED`，保留旧名单与旧订阅、取消/阻断全部新开仓、允许退出/保护），下一成功名单须在其未来生效日前完成预置才解除；日历不可用立即 fail-closed；不回落默认40/静态池。新纳入（staged）品种预热/历史加载/新鲜度脏标记/instrument 元数据失败只将该品种本次纳入 deferred（`ADD_DEFERRED`，从订阅/staged 移除），不拖垮实例；既有 active/exit-only 成员任一历史加载/新鲜度/元数据失败 → 全局数据失败：`entry_blocked=true`（`entry_blocked_reason=UNIVERSE_DATA_UNAVAILABLE`）、PENDING 预置转 `BLOCKED_GLOBAL`，保留既有订阅与退出/保护、取消/阻断全部新开，并写 `UNIVERSE_HISTORY_FAILED` 高风险事件；下一次成功名单在其未来 E 预置应用前不恢复。重启/恢复时按 gate 取消已移出或全局阻断的 OPEN（`UNIVERSE_REMOVED`/`UNIVERSE_ENTRY_BLOCKED`，PENDING 与活动订单撤单 outbox 同一原因），CLOSE/保护走既有恢复原因。合法零成员是空 active，不是失败；`evaluated_count==0` 是全局失败，不落零成员快照。
- **配额与 CODE 适配**：auto 实例创建不按当前订阅数校验「单实例订阅品种数」（实例数/其他配额照常），但**自动名单上限取 owner 的 `max_symbols_per_instance`**（默认 10；管理员同样适用；0 允许空名单）：首次种子/staged target 按排名取前 N，快照仍全量；已 APPLIED/已确认预置 PENDING 不改写，配额变更下一次评估生效；既有 active 超出新上限进入仅平仓，exit-only 可暂时使订阅数 >N。既有 CODE 中写死的品种清单（如 `INSTRUMENTS` 等常量）不会自动迁移；父进程门禁是最终权威，需在新版本中改用只读 `ctx.membership()/ctx.instrument()/ctx.instruments()` 才会交易新纳入品种。自动策略禁用参数扫描；自动回测/回测规则见 `backtest.md`；非 PIT 与其余限制见 §16.7。

## 已知限制/例外

- **删除规则（B7.2 更新）**：策略删除只被 `PENDING`/`RUNNING` 回测阻塞（409 `STRATEGY_IN_BACKTEST`）或被实例阻塞（409 `STRATEGY_HAS_INSTANCES`）；**历史 `SUCCEEDED/COMPLETED` 回测不再阻塞删除**，删除确认说明「历史回测记录会保留并继续显示该策略名称」，历史行保留名称快照。版本/实例删除与运行中限制不变；实例删除同事务清理 `strategy_logs`（表无外键，显式清理）；策略/版本删除不改动日志。
- **代码编辑器 + 新版本**：详情页用 CodeMirror 6 编辑源码并保存为新版本，历史版本只读；运行中实例禁止编辑/切换/删除版本；保存前触发运行检查（dry-run），失败在表单内显示中文文案并拒绝保存。**旧详情 textarea 已于批次 2删除；新建双入口（R-24）与详情（R-01）均为 CodeMirror**。
- **运行检查 dry-run**：保存/启动策略触发分层 dry-run（真实 bwrap + 多品种/多周期样例 bar + fake broker），零交易副作用、失败 fail-closed、不启动 LIVE；由独立 `strategy_validation` 进程执行，API 不持 bwrap 权限；`VALIDATION_REDIS_URL` 必填 fail-closed（不回退 `REDIS_URL`，设计页回退口径待 architect 统一）。**残余 UI P2 已于 2026-12-03 收口**（B2-UI-02/03/04/05 FIXED、B2-UI-01 按主题口径 ACCEPTED），策略 UI 验收 E2E 已从旧 `ui_acceptance_offline.spec.ts` 拆到 `strategies_ui_management.spec.ts`（旧文件删除；历史证据仍保留旧文件名注记），历史验收见 git/`backend/data/acceptance/20261202/batch2-strategy-editor/`。
- **默认策略副本（B7.2 / R-22）**：用户创建/bootstrap 时自动 seed 一份 `owner=本人`、`type=USER`、`source_template_key=DEFAULT_TREND_ATR` 的普通副本，列表显示「默认」tag；副本可编辑、删除、回测、运行（仍受配额/账号/R-10/风控约束）；`web_users.default_strategy_seeded_at` 记录已 seed，**删除后刷新/重新登录不重建**。回测新建策略下拉默认选中该副本，不再出现「内置趋势策略（TREND_ATR）」；用户没有任何策略时下拉提示并禁用提交。
- **常用策略模板（B7.2 / R-24，后端内部/兼容）**：`GET /api/strategies/templates` 保留模板注册表返回（key/名称/说明/参数 schema/默认参数/默认品种/支持周期），**不返回 code**；`template_key` 分支（`params` 可覆盖默认值）由服务端注入 code/schema 并生成 PLAN，可选 `universe_policy` 启用 auto_turnover（与手选 `universe` 互斥），未提供时 static 模板行为不变；供新用户默认 seed 副本与后端兼容调用，**前端新建向导不再加载模板/不再暴露模板来源/不内置模板副本**；新增模板仍可在 `default_strategies.py` 注册（内部/兼容）。
- **刷新/竞态**：右上「刷新」同时刷新列表、当前详情与实例；切换策略带请求序号，旧响应不覆盖新选择；实例启停按钮按实例独立 loading，不再静默 return（F-22/F-23/F-24，`021a050`）。
- **弹窗内错误**：新建/保存/删除/日志失败在弹窗或表单内显示中文错误，不再被页面顶部 alert 的遮罩挡住。
- **策略列表状态不是运行状态**：列表 tag 使用策略状态（`READY`/中文），实例运行状态在「运行实例」区展示。
- **实例信息展示有限**：实例行显示版本、订阅、资金、最近 bar、状态（中文）、`last_error`；`last_heartbeat_at`/`daily_pnl`/`slice_peak` 未展示。
- **自动跟踪边界**：非 PIT（当前资格映射/注册表/乘数，历史结论有偏差）；不改写既有 CODE 写死的品种清单（如 `INSTRUMENTS`）；自动策略禁用参数扫描；自动回测需显式起止日期、不接受客户端 `symbols`、受流式内存预算约束；所有回测统一读 canonical `roll_events_validated.json`，`roll_source=raw_5m` 仅兼容别名（不再拒绝、不切换事件表）；实盘换月执行比回测晚一交易日（Q-11）；模板 auto 仅后端兼容 API（`template_key + universe_policy`，前端不暴露模板入口）；仅该兼容路径且已有同模板副本时返回 409 `TEMPLATE_INSTANCE_EXISTS`，`universe_policy` 仅顶层（无 `auto_universe` 别名），`null` 按 static；自动名单按 `max_symbols_per_instance` 截取前 N（管理员同受自动上限；0 为空名单）；真实 UI + 真实后端全链路 E2E / seed 默认副本与模板兼容路径真实 E2E（前端向导不再暴露模板）与真实 CTP 端到端尚未验证（当前真实浏览器 E2E 仅 mock 业务接口）；2026 数据不用于验证/研究验收，验证性回测 `end_date` 必须 ≤ 2025-12-31（当前数据/预览可用当前日期）。详见 `strategy-ir-and-runtime.md §16.7/§16.8`、`backtest.md`。
- **管理员归属**：管理员默认按“我的/指定用户/全部”筛选；列表不显示 owner 名称时仍难以从行内区分归属。
- **R-10 默认开启**：单品种 30%/总持仓 90%，策略版本可覆盖；手工单不受 R-10 限制；超限拒绝并写审计。默认值变更需重新评估（product 决策）。
- **运行中切换账号会停实例**：这是设计行为（避免旧持仓订单发到新账号），不是缺陷；页面不主动提示，需刷新后从 `STOPPED`/`last_error` 与审计中确认（`backend/.../strategy_core.py:220-235`、`backend.md` 预警表）。
- **P2-01 admin 多 owner `activeId`**：实例启动时按当前激活账号解析（`resolve_runtime_account`）；admin 的 `activeId` 取列表第一个 `is_active`，可能绑定到非预期账号。
- **P2-02 下单 POST 无 `account_id`**：策略实例下单由运行时绑定账号，不经过手动下单 POST；本页不走该契约，P2-02 对本页不适用。
- **P2-03 请求超时**：策略/实例/日志请求统一 15s 超时/`AbortSignal`，挂起会超时并显示友好中文错误；页面级取消按钮仍属 U-07。
- **B-005 综合 soak 未执行**：综合 soak 当前 DEFERRED（触发=代码冻结），多实例长稳、崩溃恢复、内存/心跳无 soak 证据。
- **数据侧已知问题（回测输入不可信）**：12 个夜盘品种 2026-11-05 分钟数据存在未来时间戳（实测 `ad/ag/al/ao/au/cu/ni/pb/sc/sn/ss/zn`，18:29 时点已有 21:41–23:58 的行），疑似前一交易日夜盘被错写；策略实例预热与回测输入都可能受影响。
- **无配额展示**：页面不显示普通用户剩余配额与实盘授权状态，只有提交失败时由后端返回中文错误。
