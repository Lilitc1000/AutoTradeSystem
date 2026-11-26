# 交易账号（/accounts）功能基线

> **需求状态以 `docs/features/requirements/current.md` 为准**（相关条目：S-11/R-13/F-80-D 等）。
> 本文只描述当前行为与证据，不标需求 DONE/PARTIAL；历史验收记录见 git。

> 当前代码事实（2026-11-15 更新）：账号 CTP 服务窗口 `ctp_session_profile` 已接（migration `b9c0d1e2f3a4` 已执行，已提交 `4dfdb60`，318 已显式 `SIMNOW_7X24`）；**账号删除二次确认已接（B1）**；**他人 owner 写入口隐藏 + 后端 owner/scope fail-closed（B3-C，`cc7f3c8`/`c5d4fc5`）**；F-04 已关闭，用户删除级联说明仍见 `users.md`。**B7.1（流动性分组）/B7.2（默认策略副本与新建双入口）不改变账号、凭据、环境与切换语义；默认策略副本归属系统用户（`owner_id`），与交易账号无绑定关系 —— 本页无 B7 侧变更。**
> **2026-11-18 认证开关（后端 `fa9d25f` + 前端 `e1108e2`，R-25 `VERIFIED_DONE`）**：新增账号字段 `auth_required`（默认 `true`）。`true` 时 AppID/AuthCode 必填（SimNow/看穿式认证）；`false` 时两者可为空（NSight 等），空值不加密、不回显，CTP 仍 `ReqAuthenticate` 发空值，**不按 BrokerID 猜测**。编辑省略=不修改；`true→false` 可显式清空；`false→true` 缺值 422。**前端开关已提交（`e1108e2`：`AccountsView.vue`、`api/accounts.ts`、`lib/accountAuth.ts` + Vitest `accounts_auth_required.spec.ts`），并通过真实浏览器 E2E 2 passed（`frontend/tests/e2e/accounts.spec.ts` R-25 用例：临时账号 false 创建/编辑回显/false→true 前端拦截 0 PUT/真实后端 422 中文且不写库/恢复原 active），R-25 `VERIFIED_DONE`；本文接口契约已按现状更新。**
> **2026-11-26 CTP 服务窗口扩为三档**：`ctp_session_profile` 合法值 `STANDARD` / `SIMNOW_7X24` / **`DAY_ONLY`（新增）**，migration `c6d7e8f9a0b1`（down_revision `e9f0a1b2c3d4`）。窗口口径：`STANDARD` 工作日日盘 **08:55–15:16** + 夜盘 **20:55–次日 02:35**；`DAY_ONLY` 仅工作日 **08:55–15:16**、无夜盘；`SIMNOW_7X24` 每天 **16:00–次日 09:00**。**不改变环境/权限/`live_enabled` 口径**。结算拉取窗口另按 profile 定义（见 `settlements.md`）。代码/单测完成、reviewer 通过，**真实 CTP 窗口 T3 未做**。

## 功能描述

`/accounts` 管理 CTP/SimNow 交易账号：卡片展示账号名称、声明/生效环境、**CTP 服务窗口**、激活状态（仅本人唯一“使用中”）和最近连接测试结果；支持添加、编辑、删除、连接测试、设为使用、管理员纠正环境。每个 owner 同时只有一个激活账号；首个账号创建后自动激活；切换前先做只读预检（活动实例/持仓/挂单），有活动实例时需显式“停止实例并切换”，成功后广播给 trade_gateway 触发热切换（自动断线重连）。账号 `environment` 创建时选择、创建后不可编辑，误标仅 admin 在账号无绑定实例时可纠正并写审计。账号 **CTP 服务窗口**由 `ctp_session_profile` 显式选择：`STANDARD`（工作日日盘 08:55–15:16 + 夜盘 20:55–次日 02:35）、`DAY_ONLY`（仅工作日日盘 08:55–15:16，无夜盘）或 `SIMNOW_7X24`（每天 16:00–次日 09:00），**同时控制 CTP 行情与交易连接**：三档均在窗口外不服务（`md_gateway` pause、`trade_gateway` 不启动/不重连并 INFO 下次开启）；不参与交易环境/权限判定；创建默认 `STANDARD`，创建/编辑均可改，**不按账号名/前置地址/env 猜测**。页面不展示已保存的密码/AuthCode 明文，列表卡片不显示资金账号/前置，只显示“上次测试”结果。账号是否要求 CTP 认证由 `auth_required` 决定（默认要求；关闭后 AppID/AuthCode 可空；前端已加新建/编辑开关、关闭时清空 SimNow 预填、卡片显示「认证必填/可选」，已提交 `e1108e2` 并有真实浏览器 E2E）。

**数据来源**

- 列表：`GET /api/accounts`，读取 `trade_accounts` 表；返回 `id`、`name`、`broker_id`、`user_id`、`app_id`、`md_front`、`trade_front`、`environment`、`effective_environment`、`environment_warning`、`ctp_session_profile`、`auth_required`、`is_active`、`has_auth_code`、`last_test_ok`、`last_test_at`、`last_test_msg`、`created_at` 等字段。卡片只渲染 `name`、环境标签/生效环境说明、CTP 服务窗口、测试结果与操作按钮，不显示资金账号/前置。
- 创建：`POST /api/accounts`，密码/AuthCode 经 Fernet 加密写入 `encrypted_password`/`encrypted_auth_code`；列表永不返回密文或明文。唯一键为 `broker_id + user_id + trade_front`，重复返回 409。新建时 `environment` 默认 UNKNOWN（按实盘 fail-closed），可显式选 SIM/LIVE；`ctp_session_profile` 可选 `STANDARD`（默认）/`DAY_ONLY`/`SIMNOW_7X24`，非法值 422；`auth_required` 可选（默认 true），true 时 AppID/AuthCode 必填、false 时空值归一为空串且不加密（`encrypted_auth_code=""`，`has_auth_code=false`）；`auth_required` 非布尔 422。
- 编辑：`PUT /api/accounts/{id}`；密码/AuthCode 留空表示不修改（显式空/纯空白拒绝）；环境字段编辑时不可提交；`ctp_session_profile` 可编辑（`STANDARD`/`DAY_ONLY`/`SIMNOW_7X24`，非法值 422）；`auth_required` 可编辑：省略不改，true→false 可把 AppID/AuthCode 清空，false→true 若库内 AppID/AuthCode 为空则 422；其他任意保存会清空 `last_test_ok`/`last_test_at`/`last_test_msg`。
- 环境纠正：`POST /api/accounts/{id}/correct-environment`；仅 admin，需填写原因；账号有绑定实例时后端 409，无绑定实例才允许改；写 `account.environment_changed` 审计（`account_service.py`）。
- 删除：`DELETE /api/accounts/{id}`；删除账号会级联删除其保护单，并把历史订单/成交/结算/日切的 `account_id` 置空（保留行但失去账号归属）。
- 激活：`POST /api/accounts/{id}/activate`；页面先调只读 `POST /api/accounts/{id}/switch-preflight`，有活动实例时需显式 `stop_instances=true`；同一 owner 其他账号原子置为未激活；成功后广播账号变更给 trade_gateway。
- 连接测试：`POST /api/accounts/{id}/test`；起一次性 td worker，等待认证/登录/结算单确认全过（约 5–25 秒），结果写回 `last_test_*`。
- 前端共享状态：`tradeAccounts` store 与顶栏 `AccountSwitcher` 共用账号列表；账号页增删改后调用 `store.load()` 同步顶栏。
- 本页不直接读写 Redis；激活账号通过 `activate` 广播给 trade_gateway，由网关重连后刷新交易快照。

**页面联动**

- 顶栏 `AccountSwitcher` 切换账号后，账号页“使用中/未激活”标签实时跟随，无需刷新。
- 激活账号是 `/dashboard`、`/market/:symbol`、`/protective-orders` 等交易页面的账号上下文；无激活账号时这些页面进入空态或禁用下单。
- 激活成功后 trade_gateway 自动重连；连接测试与生产交易使用同一 CTP 代码路径。

## 操作走查清单

| # | 操作 | 预期 | 现状与证据 |
|---|---|---|---|
| 1 | 登录后打开 `/accounts`。 | 显示“交易账号”卡片和“添加账号”按钮；每张卡显示“使用中/未激活/其他用户使用中”、名称、环境标签、生效环境说明、**CTP 服务窗口标签**、上次测试结果/消息/时间（若有）；不显示资金账号/前置。当前仍为卡片布局（2026-11-07 设计确认的“列表行”未实现，记 UI 债）。 | 现状如左侧所述；CTP 服务窗口展示已接（F-80-D `4dfdb60`；`accounts.spec.ts` 已覆盖）；卡片行化仍为 UI 债。 |
| 2 | 当前没有任何交易账号。 | 显示“暂无账号——添加 SimNow 账号开始”；顶栏显示“未激活交易账号”。 | 现状如左侧所述；F-50 修复空态（`NEmpty` 已导入）。 |
| 3 | 模拟账号列表接口失败。 | 顶部 error alert 显示错误（可关闭），带“重试”按钮；关闭后仍可点“添加账号”。 | 现状如左侧所述；错误+重试已实现。 |
| 4 | 点击“添加账号”。 | 表单出现；字段为名称/BrokerID/账号环境/**CTP 服务窗口**/投资者账号/交易密码/AuthCode/AppID/行情前置/交易前置；预填 SimNow 常用默认值；新建时环境可选“未设置/SIM/LIVE”；CTP 服务窗口默认 `STANDARD`，可显式选 `DAY_ONLY`/`SIMNOW_7X24`。 | 现状如左侧所述；创建表单、B-014 环境选择、F-80-D 服务窗口选择均已接；`DAY_ONLY` 三档为 2026-11-26 新增。**`auth_required` 前端开关已提交（`e1108e2`），默认开、关闭清空 AppID/AuthCode 预填，真实浏览器 E2E 通过。** |
| 5 | 新建时留空名称、投资者账号、交易密码或 AuthCode。 | 页面 error 提示“请填写：账号名称、资金账号、交易密码、认证码”；不提交（新建 `auth_required=true` 时 AuthCode 必填；`auth_required=false` 经 API 可空）。 | 现状如左侧所述；新建必填校验已实现。**`auth_required=true` 时 AppID/AuthCode 必填；关闭认证时两者可空。** |
| 6 | 填写合法信息并保存。 | 表单关闭、列表出现新卡片；若是该 owner 首个账号，自动显示“使用中”；顶栏下拉同步；无成功 toast。 | 现状如左侧所述；创建、首账号自动激活走查通过。 |
| 7 | 新建重复账号（相同 BrokerID/资金账号/交易前置）。 | 返回 409，页面显示中文冲突提示；点“取消”后错误消失。 | 现状如左侧所述；错误已翻译为可读中文。 |
| 8 | 点击某账号“编辑”。 | 表单预填；密码/AuthCode 留空，占位“留空则不修改”；环境只读；**CTP 服务窗口可改**（`STANDARD`/`DAY_ONLY`/`SIMNOW_7X24`，非法值 422）；保存后列表更新；留空不会覆盖已存值。 | 现状如左侧所述；编辑、留空不修改、B-014 环境只读、F-80-D 服务窗口可编辑均已接；`DAY_ONLY` 三档为 2026-11-26 新增。 |
| 9 | 编辑时清空名称/投资者账号，或触发 409/422。 | 分别提示中文校验错误；表单保留。 | 现状如左侧所述；422 字段错误已翻译。 |
| 10 | 任意编辑并保存后查看卡片。 | 后端清空 `last_test_ok`/`last_test_at`/`last_test_msg`，卡片不再显示“上次测试通过/失败”。 | 现状如左侧所述；后端行为未变。 |
| 11 | 点击“连接测试”。 | 按钮 loading（约 5–25 秒）；成功 toast 后端消息，卡片显示“上次测试通过”+消息+时间；失败 toast 错误，卡片显示“上次测试失败”+原因+时间；无客户端取消/超时。 | 现状如左侧所述；D-06 记录无取消/超时缺口。 |
| 12 | 在非交易时段测试 SimNow 仿真前置。 | 30001/30011 前置可能失败，属数据源时段限制；7x24 40011/40001 仅在 16:00–次日 09:00 服务，窗口外测试同样失败（见已知限制）。 | 现状如左侧所述；属数据源能力限制。 |
| 13 | 对未激活账号点“设为使用”。 | 先做只读预检；无风险直接切换；有活动实例/持仓/挂单时弹确认框，可显式“停止实例并切换”或取消；成功后 toast 提示，顶栏同步。 | 现状如左侧所述；B-016 受控切换走查通过。 |
| 14 | 用顶栏下拉切换账号。 | 账号页“使用中/未激活”标签实时跟随，无需刷新页面；页面不重载。 | 现状如左侧所述；账号页与顶栏共用 store。 |
| 15 | 管理员多 owner 场景查看列表。 | 只把“当前登录用户自己的 active 账号”标为“使用中”，其他 owner 的 active 显示“其他用户使用中”，不再出现多个“使用中”。 | 现状如左侧所述；F-69 修复（W12-A S-11）。 |
| 16 | 点击某账号“删除”。 | 弹出二次确认框，说明将停实例、取消 PENDING、清空历史归属；点“取消”不发 `DELETE`；点“确认删除”后卡片消失、顶栏同步。 | 2026-11-15 B1 真实浏览器：取消不发请求、确认后删除且 DB 残留 0（`02/03` 截图）。 |
| 17 | 删除当前激活账号。 | 删除后页面/顶栏进入“未激活账号”状态；不会自动激活其他账号；其他交易页显示未激活空态或禁用下单。 | 现状如左侧所述；删除激活账号不自动补位。 |
| 18 | 删除前确认数据影响。 | 确认框列出影响：停实例、取消 PENDING、清空历史归属；删除账号仍会级联删除保护单，并把历史订单/成交/结算/日切的 `account_id` 置空。 | 2026-11-15 B1：确认框说明已接（`02-delete-confirm-dialog.png`）。 |
| 19 | 所有账号均未激活。 | 所有卡片显示“未激活”；顶栏显示“未激活交易账号”/“未激活账号”；交易页面进入空态或禁用下单。 | 现状如左侧所述。 |
| 20 | 普通用户登录查看。 | 仅看到本人账号；管理员看到全部 owner 账号；普通用户操作他人账号返回 404。 | 现状如左侧所述；多用户读隔离走查通过。 |
| 21 | 查看列表/编辑表单中的凭据。 | 列表/表单不回显已保存的密码/AuthCode；编辑留空不修改；密码输入框可切换显示/隐藏。 | 现状如左侧所述；凭据不回显。 |
| 22 | 连接测试/保存/删除请求挂起。 | 保存/删除无 pending 态且无客户端超时；连接测试按钮 loading 但无取消；可能长时间等待。 | 现状如左侧所述；D-06 记录该缺口。 |
| 23 | 管理员在账号有帮助实例时尝试“纠正环境”。 | “纠正环境”入口仅 admin 可见；需填原因；有绑定实例时后端 409，无绑定实例才允许改，成功后写审计。 | 现状如左侧所述；B-014 环境不可变/纠正走查通过。 |
| 24 | 管理员筛选查看他人 owner 的账号（`?owner_id=`）。 | 只读：编辑/纠正环境/删除/连接测试/设为使用均无入口；即使程序调用也被前端 guard/后端 scope 拒绝（`READ_ONLY_OWNER_SCOPE`）。 | 2026-11-15 B1 真实页面 + B3c-http 6/6（`CROSS_OWNER_SCOPE_REQUIRED`/`READ_ONLY_OWNER_SCOPE`）。 |

## 已知限制/例外

- **账号删除确认（F-04，2026-11-15 已关闭）**：删除前弹出二次确认，说明停实例/取消 PENDING/清空历史归属；取消不发 `DELETE`。删除仍级联删除 `protective_orders`，并把 `orders/trades/settlements/daily_pnl.account_id` 置空（历史行保留）；**用户删除级联说明仍属 S-11/P-07 缺口（见 `users.md`）**。
- **保存/删除无 pending 态**：只有连接测试有 `testing` loading；保存、删除按钮在请求期间仍可点击，可能重复提交（重复创建会 409）；切换有 `switching` 防重入。
- **编辑会清空测试结果**：任意保存都会清空 `last_test_ok/at/msg`，卡片上的“上次测试”标签消失；这是后端行为（`account_service.py`）。
- **卡片行化未落地**：2026-11-07 设计确认“账号展示用列表行，不做单独卡片”，当前仍为逐账号 `n-card`，列 UI 债；不影响数据正确性。
- **P2-01 admin 多 owner `activeId`（2026-11-15 已收口）**：账号写接口按 owner scope fail-closed：admin 无 scope 写他人 403 `CROSS_OWNER_SCOPE_REQUIRED`、`?owner_id=` 只读 403 `READ_ONLY_OWNER_SCOPE`、`?scope=global` 显式允许、普通用户 global 403、owner_id+global 422；前端查看他人 owner 时隐藏写入口（B1/B3c）。
- **请求无客户端超时**：连接测试本身约 5–25 秒；前端没有客户端超时，保存/删除/测试请求挂起时按钮或页面可能长时间等待。
- **SimNow 时段限制**：仿真前置 30001/30011 仅交易时段可用；7x24 前置 40011/40001 仅在 16:00–次日 09:00 服务；非交易时段连接测试失败属数据源限制。
- **CTP 服务窗口是账号字段，不按名称/前置/env 猜**：`ctp_session_profile`（`STANDARD` 默认 / `DAY_ONLY` / `SIMNOW_7X24`）**同时控制 `md_gateway` 行情与 `trade_gateway` 交易连接**，**不参与交易环境/权限/`live_enabled` 判定**；创建默认 `STANDARD`，创建/编辑均可改，非法值 422。窗口口径：`STANDARD` 工作日日盘 08:55–15:16 + 夜盘 20:55–次日 02:35；`DAY_ONLY` 仅工作日 08:55–15:16、无夜盘；`SIMNOW_7X24` 每天 16:00–次日 09:00。三档均在窗口外 `md_gateway` 主动 pause、`trade_gateway` 不启动/不重连并 INFO 下次窗口开启。migration `a8b9c0d1e2f3` 加列、`b9c0d1e2f3a4` 已执行 rename（列+约束；数据不变、不回填）、`c6d7e8f9a0b1` 新增 `DAY_ONLY` 取值（down_revision `e9f0a1b2c3d4`）；318 已显式设置 `SIMNOW_7X24`，331 当前 inactive（2026-11-26 直连探针确认 STANDARD 有 2026-11-25 正式结算，id=876、多品种 m2701+rb2701，证据 `backend/data/acceptance/20261126/settlement-331-multiproduct/`；激活后才能测 G/窗口），1690 active=`DAY_ONLY`（2026-11-26 08:19 显式设置；08:55:06 td ready、09:03:15 结算 job 经 G 通道 SUCCESS，证据 `backend/data/acceptance/20261126/t3-settle-dayonly/`）。`CTP_MD_SESSION_GATE=0` 仅关闭行情门控，不影响交易侧窗口判断。**DAY_ONLY 单账号实测通过；全窗口/全通道 T3 未做。**
- **多账号行情会话**：`md_gateway` 已支持单进程多账号 CTP md 会话（W-MA；容量默认 4，超限 fail-closed）；账号切换后 retained 账号行情会话继续保留；更早的单 active 会话限制已由 W-MA 覆盖。
- **删除激活账号不自动补位**：删除当前激活账号后不会自动激活其他账号；需要用户手动“设为使用”，否则交易页保持未激活空态。
- **密码不能清空**：编辑时留空表示“不修改”。AuthCode 的清空受 `auth_required` 控制：`true` 时留空不修改、显式空拒绝；`false` 时显式空可清空。列表不展示 `has_auth_code`，用户无法从页面判断是否已保存 AuthCode。
- **`auth_required` 前端入口（R-25 VD）**：前端开关已提交（`e1108e2`），新建/编辑均可切换；真实浏览器 E2E 2 passed 覆盖 false 创建、编辑回显、false→true 缺值前端拦截与后端 422；无剩余入口缺口。
- **无分页/搜索**：账号列表一次性渲染全部账号，没有分页、搜索或排序。
- **测试结果即时反馈**：连接测试结果是 toast + 卡片“上次测试”，刷新页面后 toast 消失，只保留最后一次结果。
- **账号 CRUD 审计**：账号创建/编辑/删除本身不写 `audit_log`；环境纠正与切换写 `account.environment_changed`/`account.switch` 审计，策略实例停止写 `strategy.stop`。账号普通 CRUD 仍不可从审计表追溯。
