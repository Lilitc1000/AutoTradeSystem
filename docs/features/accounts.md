# 交易账号（/accounts）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

`/accounts` 管理 CTP/SimNow 交易账号：卡片展示账号名称、声明/生效环境、**CTP 服务窗口**、激活状态（仅本人唯一“使用中”）和最近连接测试结果；支持添加、编辑、删除、连接测试、设为使用、管理员纠正环境。每个 owner 同时只有一个激活账号；首个账号创建后自动激活；切换前先做只读预检（活动实例/持仓/挂单），有活动实例时需显式“停止实例并切换”，成功后广播给 trade_gateway 触发热切换（自动断线重连）。账号 `environment` 创建时选择、创建后不可编辑，误标仅 admin 在账号无绑定实例时可纠正并写审计。账号 **CTP 服务窗口**由 `ctp_session_profile` 显式选择：`STANDARD`（工作日日盘 08:55–15:16 + 夜盘 20:55–次日 02:35）、`DAY_ONLY`（仅工作日日盘 08:55–15:16，无夜盘）或 `SIMNOW_7X24`（每天 16:00–次日 09:00），**同时控制 CTP 行情与交易连接**：三档均在窗口外不服务（`md_gateway` pause、`trade_gateway` 不启动/不重连并 INFO 下次开启）；不参与交易环境/权限判定；创建默认 `STANDARD`，创建/编辑均可改，**不按账号名/前置地址/env 猜测**。页面不展示已保存的密码/AuthCode 明文，列表卡片不显示资金账号/前置，只显示“上次测试”结果。账号是否要求 CTP 认证由 `auth_required` 决定。

**数据来源**

- 列表：`GET /api/accounts`，读取 `trade_accounts` 表；返回 `id`、`name`、`broker_id`、`user_id`、`app_id`、`md_front`、`trade_front`、`environment`、`effective_environment`、`environment_warning`、`ctp_session_profile`、`auth_required`、`is_active`、`has_auth_code`、`last_test_ok`、`last_test_at`、`last_test_msg`、`created_at` 等字段。卡片只渲染 `name`、环境标签/生效环境说明、CTP 服务窗口、测试结果与操作按钮，不显示资金账号/前置。
- 创建：`POST /api/accounts`，密码/AuthCode 经 Fernet 加密写入 `encrypted_password`/`encrypted_auth_code`；列表永不返回密文或明文。唯一键为 `broker_id + user_id + trade_front`，重复返回 409。新建时 `environment` 默认 UNKNOWN（按实盘 fail-closed），可显式选 SIM/LIVE；`ctp_session_profile` 可选 `STANDARD`（默认）/`DAY_ONLY`/`SIMNOW_7X24`，非法值 422；`auth_required` 可选（默认 true），true 时 AppID/AuthCode 必填、false 时空值归一为空串且不加密（`encrypted_auth_code=""`，`has_auth_code=false`）；`auth_required` 非布尔 422。
- 编辑：`PUT /api/accounts/{id}`；密码/AuthCode 留空表示不修改（显式空/纯空白拒绝）；环境字段编辑时不可提交；`ctp_session_profile` 可编辑（`STANDARD`/`DAY_ONLY`/`SIMNOW_7X24`，非法值 422）；`auth_required` 可编辑：省略不改，true→false 可把 AppID/AuthCode 清空，false→true 若库内 AppID/AuthCode 为空则 422；其他任意保存会清空 `last_test_ok`/`last_test_at`/`last_test_msg`。
- 环境纠正：`POST /api/accounts/{id}/correct-environment`；仅 admin，需填写原因；账号有绑定实例时后端 409，无绑定实例才允许改；写 `account.environment_changed` 审计（`account_service.py`）。
- 删除：`DELETE /api/accounts/{id}`；删除账号会级联删除其保护单，并把历史订单/成交/结算/日切的 `account_id` 置空（保留行但失去账号归属）。
- 激活：`POST /api/accounts/{id}/activate`；页面先调只读 `POST /api/accounts/{id}/switch-preflight`，有活动实例时需显式 `stop_instances=true`；同一 owner 其他账号原子置为未激活；成功后广播账号变更给 trade_gateway。
- 连接测试：`POST /api/accounts/{id}/test`；起一次性 td worker，等待认证/登录/结算单确认全过（约 5–25 秒），结果写回 `last_test_*`。td worker 必须同时收到独立的查询响应队列 `query_q`（与实时回报队列分开）；缺少该通道会 fail-closed 报“worker 提前退出”，父进程不得把缺队列当作凭证/柜台失败或改走实时回报队列。连接测试仅证明认证/登录/结算单确认链路，不等于当前交易时段可报单。
- 前端共享状态：`tradeAccounts` store 与顶栏 `AccountSwitcher` 共用账号列表；账号页增删改后调用 `store.load()` 同步顶栏。
- 本页不直接读写 Redis；激活账号通过 `activate` 广播给 trade_gateway，由网关重连后刷新交易快照。

**页面联动**

- 顶栏 `AccountSwitcher` 切换账号后，账号页“使用中/未激活”标签实时跟随，无需刷新。
- 激活账号是 `/dashboard`、`/market/:symbol`、`/protective-orders` 等交易页面的账号上下文；无激活账号时这些页面进入空态或禁用下单。
- 顶栏“交易保护”按当前激活账号加载配置/模式/计数；切换账号时立即清空旧账号状态后重新拉取，两账号的阈值、控制模式、程序化实盘确认与未读风险互不复用（见 `global-shell.md` 与 `system-trading.md`）。
- 激活成功后 trade_gateway 自动重连；连接测试与生产交易使用同一 CTP 代码路径。

## 已知限制/例外

- **账号删除确认**：删除前弹出二次确认，说明停实例/取消 PENDING/清空历史归属；取消不发 `DELETE`。删除仍级联删除 `protective_orders`，并把 `orders/trades/settlements/daily_pnl.account_id` 置空（历史行保留）；**用户删除级联说明仍属 S-11/P-07 缺口（见 `users.md`）**。
- **保存/删除无 pending 态**：只有连接测试有 `testing` loading；保存、删除按钮在请求期间仍可点击，可能重复提交（重复创建会 409）；切换有 `switching` 防重入。
- **编辑会清空测试结果**：任意保存都会清空 `last_test_ok/at/msg`，卡片上的“上次测试”标签消失；这是后端行为（`account_service.py`）。
- **卡片行化未落地**：2026-11-07 设计确认“账号展示用列表行，不做单独卡片”，当前仍为逐账号 `n-card`，列 UI 债；不影响数据正确性。
- **P2-01 admin 多 owner `activeId`**：账号写接口按 owner scope fail-closed：admin 无 scope 写他人 403 `CROSS_OWNER_SCOPE_REQUIRED`、`?owner_id=` 只读 403 `READ_ONLY_OWNER_SCOPE`、`?scope=global` 显式允许、普通用户 global 403、owner_id+global 422；前端查看他人 owner 时隐藏写入口（B1/B3c）。
- **请求无客户端超时**：连接测试本身约 5–25 秒；前端没有客户端超时，保存/删除/测试请求挂起时按钮或页面可能长时间等待。
- **SimNow 时段限制**：仿真前置 30001/30011 仅交易时段可用；7x24 前置 40011/40001 仅在 16:00–次日 09:00 服务；非交易时段连接测试失败属数据源限制。
- **CTP 服务窗口是账号字段，不按名称/前置/env 猜**：`ctp_session_profile`（`STANDARD` 默认 / `DAY_ONLY` / `SIMNOW_7X24`）**同时控制 `md_gateway` 行情与 `trade_gateway` 交易连接**，**不参与交易环境/权限/`live_enabled` 判定**；创建默认 `STANDARD`，创建/编辑均可改，非法值 422。窗口口径：`STANDARD` 工作日日盘 08:55–15:16 + 夜盘 20:55–次日 02:35；`DAY_ONLY` 仅工作日 08:55–15:16、无夜盘；`SIMNOW_7X24` 每天 16:00–次日 09:00。三档均在窗口外 `md_gateway` 主动 pause、`trade_gateway` 不启动/不重连并 INFO 下次窗口开启。migration `a8b9c0d1e2f3` 加列、`b9c0d1e2f3a4` 已执行 rename（列+约束；数据不变、不回填）、`c6d7e8f9a0b1` 新增 `DAY_ONLY` 取值（down_revision `e9f0a1b2c3d4`）；318 已显式设置 `SIMNOW_7X24`，331 当前 inactive，1690 active=`DAY_ONLY`。`CTP_MD_SESSION_GATE=0` 仅关闭行情门控，不影响交易侧窗口判断。**DAY_ONLY 单账号实测通过；全窗口/全通道 T3 未做。**
- **多账号行情会话**：`md_gateway` 已支持单进程多账号 CTP md 会话（W-MA；容量默认 4，超限 fail-closed）；账号切换后 retained 账号行情会话继续保留；更早的单 active 会话限制已由 W-MA 覆盖。
- **删除激活账号不自动补位**：删除当前激活账号后不会自动激活其他账号；需要用户手动“设为使用”，否则交易页保持未激活空态。
- **密码不能清空**：编辑时留空表示“不修改”。AuthCode 的清空受 `auth_required` 控制：`true` 时留空不修改、显式空拒绝；`false` 时显式空可清空。列表不展示 `has_auth_code`，用户无法从页面判断是否已保存 AuthCode。
- **无分页/搜索**：账号列表一次性渲染全部账号，没有分页、搜索或排序。
- **测试结果即时反馈**：连接测试结果是 toast + 卡片“上次测试”，刷新页面后 toast 消失，只保留最后一次结果。
- **账号 CRUD 审计**：账号创建/编辑/删除本身不写 `audit_log`；环境纠正与切换写 `account.environment_changed`/`account.switch` 审计，策略实例停止写 `strategy.stop`。账号普通 CRUD 仍不可从审计表追溯。
