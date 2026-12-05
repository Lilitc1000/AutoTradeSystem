# 2026-12 批次 4 设计页：保护单 R-08 + R-12 收口

> 状态：**DESIGN（实现前 1 页，待主 agent/用户确认后派发）**；归属批次 4。
> 真相源：代码与运行行为 > 测试 > 角色卡/本页（AGENTS.md #8）。本页只写设计，不含实现代码。
> 已读依据：`AGENTS.md`、`docs/agents/architect.md`、`docs/plans/2026-12-execution.md §1/§7`、
> `docs/agents/backend.md` 的策略 SDK/保护单小节、`docs/features/protective-orders.md`、
> `docs/features/requirements/current.md` R-08/R-12，以及下列代码与测试。

## 1. 背景与目标

一句话：**让策略只能更新「本实例创建且仍 ARMED」的保护单触发价/数量（程序入口，不新增用户页），
并把 R-12 的 OCO 成组表单改价、K 线单腿拖线、工作台抽屉只读用页面级 E2E 收口。**

| 需求 | 本批交付 | 边界 |
|---|---|---|
| R-08 | SDK 声明动作 + 父进程内部服务更新自身保护单；审计、风控、并发、幂等 | 不新增保护单管理页；人工入口对策略单仍 409 |
| R-12 | OCO 组改价只走 `PATCH /oco/{group}`；K 线拖线只 `PATCH /{id}`；抽屉只读；无成组拖线 | 前端业务代码预期零改动，补 E2E/断言 |

## 2. 现状事实（代码为准，非推测）

| 事实 | 证据 | 对本批的含义 |
|---|---|---|
| SDK v2 `CodeContext` 只有 `open/close/cancel`，**没有**保护单更新能力 | `strategy_sdk.py:410-633` | R-08 需新增声明动作 |
| 保护单表已有 `instance_id/account_id/owner_id/parent_order_id/oco_group/status/trailing_mode` | `models.py:1085-1143` | **无需 migration**；身份/归属可直接用 |
| `update_protective_order` 只有 `allow_strategy_managed` 布尔旁路，**没有**实例/账号边界；人工路由不传该参数 | `protective_order_service.py:696-779`、`protective_orders.py:202-221` | 旁路不能直接给策略用（策略可改任意策略单）；需专用内部函数 |
| `update_oco_group` 同样保留 `allow_strategy_managed=True` 内部放行整组 | `protective_order_service.py:782-931`、`test_protective_orders_oco.py:235-285` | 与 R-12「成组只走表单」冲突；本批删除该旁路并迁移测试 |
| CODE worker 只回传 `actions`，无 DB/总线；父进程 `_handle_requests` 统一 ownership/风控/发单 | `live_sandbox_worker.py`、`strategy_live_runtime.py:4595-4607/5244-5251`、`backend.md:372-376` | 新动作必须由父进程落库；worker 不得直连 DB |
| `LiveRuntimeSpec` 已冻结 `instance_id/account_id`；ownership 有 `contract/rule_id/remaining_qty` | `strategy_live_runtime.py:215-236/517-580` | 实例身份来源明确；无需新增身份字段 |
| 保护单数量语义 = 父单累计成交量 − 本单已平量；已有 `protective_parent_remaining` 返回 `(remaining, reason)` | `protective_order_service.py:1423-1481`、`backend.md:499` | 数量更新必须复用它，不得用总持仓近似 |
| 前端 OCO 表单只调用一次 `updateOco`；K 线拖线只 PATCH 被拖单腿；工作台抽屉 `editable:false`；无成组拖线逻辑 | `ProtectiveOrdersPanel.vue:637-668`、`SymbolView.vue:372-407`、`KLineDrawer.vue:110-127`、`KLineChart.vue:629-714` | R-12 功能已实现，**仅缺 E2E/断言** |
| E2E mock 只记录 `lastProtectivePatch/lastProtectiveOcoPatch`，**没有**调用次数/目标 id 列表 | `e2e_helpers.ts:162-163/527-570` | 无法断言「只发一次」「只打目标腿」；需扩 mock |
| 文档冲突：`backend.md` 保护单小节仍写 `ctx.buy/sell`（SDK v1 旧口径） | `backend.md:489` | 实现后回报，由主 agent/product 回写；不在本批改文档正文 |

## 3. 设计决策

### 3.1 SDK API 形态（声明式动作，不在 worker 内写库）

新增 `CodeContext.update_protective`（仅 SDK v2，v1 不扩展）：

```
ctx.update_protective(
    symbol: str,
    kind: "STOP_LOSS" | "TAKE_PROFIT",
    *,
    trigger_price: Decimal | None = None,
    quantity: int | None = None,
    reason: str = "",
) -> None
```

- 只记录 `IntentAction(action="PROTECTIVE_UPDATE", ...)`，由父进程执行。
- **不接受** `instance_id/account_id/owner_id/protective_id/contract`：身份与定位全部由父进程注入，
  策略代码无法伪造归属。
- `trigger_price` 与 `quantity` 至少一个非空；二者都为 `None` → 运行时 `ValidationError`。
- `quantity` 只接受正整数（手）；bool/0/负数/非整数拒绝。
- 保存期 AST 静态门禁：新方法名不引入私有属性；`_PUBLIC_API` 增加 `update_protective`；
  `IntentAction` 新增可选字段并由 worker `_action_payload` 原样透传。

### 3.2 实例身份与保护单标识来源

- 身份：父进程用 `self.spec.instance_id` + `self.spec.account_id`（来自 `strategy_instances` 冻结快照）。
  `account_id` 为空（实例未绑定账号）→ **fail-closed 拒绝**，不猜默认账号。
- 定位键：`(instance_id, account_id, contract = ownership.contract, symbol, kind)`，要求**唯一**：
  - `ownership` 不存在或 `contract` 为空 → 拒绝（`NO_POSITION`）；
  - 0 张 → `PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND`（404 语义，不泄露存在性）；
  - >1 张 → `PROTECTIVE_STRATEGY_UPDATE_AMBIGUOUS`（409，不自动选最新/第一张）；
  - 查询条件强制 `instance_id = spec.instance_id AND account_id = spec.account_id`，
    不信任 worker 回传的任何归属字段。
- **本期不暴露 `ctx.protectives()` 只读视图**：按 symbol+kind 唯一匹配已覆盖正常策略（单实例单品种单活仓）；
  同品种同 kind 多张时 fail-closed，待未来确有需求再扩展只读视图（非目标）。

### 3.3 校验与数量语义

- 状态：仅 `ARMED`；`TRIGGERED/EXECUTING/FILLED/CANCELLED/REJECTED` → 409 `PROTECTIVE_NOT_ARMED`。
- `trailing_mode != "NONE"` → 409 `TRAILING_LEGACY_READONLY`（与人工同口径，不迁移、不级联）。
- 价格：复用 `_validate` + `_require_position_and_price`（柜台持仓快照不可用 → 404 fail-closed；
  tick 对齐 → 422；相对持仓均价的止损/止盈边界 → 422）。空值表示不修改。
- 数量：正整数；且必须 `≤ protective_parent_remaining(...)`；`remaining is None`（无父单/投影不完整）
  → 拒绝数量更新（价格更新可单独成功）。**不得超出父单剩余、不得用账户总持仓近似。**
- 不可修改 `kind/position_direction/contract/account_id/owner_id/oco_group/instance_id`；请求只含价/量。
- OCO：策略更新**单腿**只改目标腿，不改兄弟腿、不改 `oco_group`、不触发组级事务；
  人工 OCO 成组仍只走 `PATCH /oco/{group}`（两者边界不同，不互相替代）。

### 3.4 是否同步 CTP

**不同步**。保护单是本地条件单，触发时才发 CTP 平仓；更新只改 DB，无交易所撤改单、无 outbox。
下一轮 `list_armed_protective_orders` 读取新价后生效。设计不得把更新写成 CTP 报单。

### 3.5 审计、风控、actor、幂等

- 成功：复用 `AuditLog(action="protective.update")`，`actor = instance_id`（列上限 64，不能加前缀），
  `detail = {source:"strategy", strategy_instance_id, protective_id, account_id, contract, kind,
  before_trigger_price, after_trigger_price, before_quantity, after_quantity, changed}`。
  `source="strategy"` 是策略路径的唯一判别字段；人工路径无该字段。
- 拒绝：写 `RiskEvent(rule="PROTECTIVE_STRATEGY_UPDATE", severity="P1",
  instance_id=..., detail={reason_code, symbol, kind, account_id, contract, protective_id?})`；
  身份不一致（保护单 instance/account 与 spec 不符）→ `P0`。同一 `(instance_id, reason_code,
  symbol, kind)` 60s 内只写一条，防每根 bar 刷屏。
- 策略 bar 不中断：单个动作失败写 `IrEvent("INTENT_REJECTED", payload.error_code=PROTECTIVE_*)`
  + 上述 RiskEvent，继续处理其它动作；**不得抛异常拖垮整根 bar**。
- 幂等：绝对值更新；同值 → 成功返回、`changed=false`、不写 RiskEvent、不改变任何状态；
  重复执行结果一致。审计同事务写入；审计失败 → 整个更新回滚（fail-closed）。

### 3.6 并发与事务

- 单事务：`SELECT ... FOR UPDATE` 锁目标保护单行 → 锁内校验状态/归属/trailing → 校验价/量 →
  写 DB + 审计 → 提交。
- 与 `claim_triggered`、`cancel_armed_protective_without_position`、`update_oco_group`、
  换月 executor 串行：锁内发现状态已变 → 409，不写半更新。
- 锁顺序：策略更新只锁单行；OCO 组按 `id` 升序锁整组；避免与换月「先 plan 后 protective」
  产生环。发生死锁/锁等待超时 → 本次更新失败写事件，不重试死循环。

### 3.7 人工入口边界（不变）

- `PATCH /api/protective-orders/{id}`、`PATCH /oco/{group}` 对 `instance_id` 非空仍 409
  `PROTECTIVE_STRATEGY_MANAGED`；不新增 `allow_strategy_managed` 请求参数。
- 删除服务层 `allow_strategy_managed` 旁路（`update_protective_order` / `update_oco_group`），
  以新的专用内部函数替代；这是「旧实现删除」，不是兼容层。

### 3.8 R-12 结论：功能已具备，**仅缺 E2E/断言**

- OCO 表单改价、单腿拖线、抽屉只读、无成组拖线均已存在；本批不改这些业务组件。
- 需补：mock 的 PATCH 调用计数/目标列表；OCO 只发一次 `/oco/{group}`；单腿只发 `/{id}`；
  兄弟腿价格不变；OCO 两腿同图拖一条只 PATCH 该腿；抽屉保护线无可拖点且拖拽零 PATCH；
  旧 `/protective-orders` 404/唯一入口沿用 `trading_desk.spec.ts`。
- 若 E2E 暴露真实缺陷，回 frontend 小修并在回报标注；不得用放宽断言“通过”。

## 4. 不变量（逐条可检验）

- **INV-B4-01 身份不可伪造**：策略更新请求只能使用父进程注入的 `spec.instance_id/spec.account_id`；
  worker 回传参数不含归属字段；服务查询强制 `instance_id + account_id`。
- **INV-B4-02 只动本实例**：目标保护单 `instance_id == spec.instance_id` 且
  `account_id == spec.account_id`；否则拒绝且不泄露他人单存在性。
- **INV-B4-03 只动 ARMED**：非 ARMED / 旧 trailing 一律拒绝，DB 不变。
- **INV-B4-04 精确定位**：`(instance_id, account_id, ownership.contract, symbol, kind)` 必须唯一；
  0 张或多张都 fail-closed，不自动选择。
- **INV-B4-05 数量不超平**：更新后 `quantity ≤ parent_remaining`；无法可信计算时不允许数量更新。
- **INV-B4-06 价格同口径**：tick 对齐、持仓存在、相对均价边界与人工 C08 完全一致；
  快照不可用 fail-closed。
- **INV-B4-07 人工只读**：人工 API 对策略维护单仍 409；不存在内部放行开关。
- **INV-B4-08 成组只走表单**：任何代码路径都不得通过 `PATCH /oco/{group}` 之外的方式整组改策略腿；
  策略单腿更新不改兄弟腿。
- **INV-B4-09 审计可追溯**：每次成功更新一条 `protective.update`，`detail.source="strategy"`、
  actor=instance_id、含 before/after；审计与更新同事务。
- **INV-B4-10 失败可观测且不中断**：拒绝写 RiskEvent + INTENT_REJECTED；策略 bar 继续执行；
  失败保留旧值。
- **INV-B4-11 幂等**：同值重复更新成功且无副作用；重复请求不改变最终状态。
- **INV-B4-12 单腿网络事实**：K 线拖线只产生一次 `PATCH /api/protective-orders/{id}`，
  不产生 `/oco/{group}` 或第二腿 PATCH；抽屉拖拽零 PATCH。
- **INV-B4-13 唯一入口**：`/protective-orders` 仍 404；无第二管理页/隐藏入口。

## 5. 影响面与改动顺序

### 后端（B4-A，先做）

| 文件 | 改动 | 顺序 |
|---|---|---|
| `strategy_sdk.py` | `IntentAction` 新字段；`CodeContext.update_protective`；`_PUBLIC_API`；数量/价格校验；docstring | 1 |
| `processes/live_sandbox_worker.py` | `_action_payload` 透传新动作字段 | 2 |
| `protective_order_service.py` | 新增 `update_strategy_protective_order(...)`（内部专用）；删除 `allow_strategy_managed` 旁路；复用校验/父单剩余；行锁+审计 | 3 |
| `strategy_live_runtime.py` | `_SignalRequest`/`_signal_request` 解析；`_handle_requests` 的 `PROTECTIVE_UPDATE` 分支 await 服务；失败写事件/RiskEvent；调用点适配 async | 4 |
| `backend/tests/application/test_protective_orders.py` | 迁移 `allow_strategy_managed` 用例；新增成功/越权/他人/非 ARMED/歧义/数量超限/幂等/审计 | 5 |
| `backend/tests/application/test_protective_orders_oco.py` | 删除内部整组放行段；补「任何路径整组改策略腿 409」 | 5 |
| `backend/tests/processes/test_live_sandbox_worker.py` / `test_strategy_live_core.py` | 新动作协议透传 + 父进程零直写/正确调用 | 5 |

**无数据库迁移**；不改 `protective_orders` 表结构；不改人工路由契约。

### 前端（B4-B，可与 A 并行）

| 文件 | 改动 |
|---|---|
| `frontend/tests/e2e/e2e_helpers.ts` | 新增 `protectivePatchCalls: {id, body}[]`、`ocoPatchCalls: {group, body}[]`；保留旧字段兼容 |
| `frontend/tests/e2e/protective_order_workflow.spec.ts` | OCO 只一次 `/oco`、单腿只打目标 id、兄弟腿不变、OCO 拖线无成组、策略单只读 |
| `frontend/tests/e2e/trading_desk_kline_drawer.spec.ts` | 抽屉保护线无可拖点、拖拽零 PATCH、保持只读 |
| `frontend/tests/e2e/trading_desk.spec.ts` | 沿用 `/protective-orders` 404 + 侧栏无独立入口断言（E12-4-04） |

前端业务代码**预期零改动**；`vue-tsc -b` 仍必须跑。

## 6. 失败路径（fail-closed，禁止静默降级）

| 步骤/情形 | 行为 |
|---|---|
| SDK 参数非法（两价皆空、quantity≤0/非整数、kind 非法） | 运行时 `ValidationError` → worker 标记该动作错误 → 父进程 `INTENT_REJECTED`，不写 DB |
| 实例 `account_id` 为空 | 拒绝 `PROTECTIVE_STRATEGY_UPDATE_NO_ACCOUNT`，RiskEvent P1 |
| 无 ownership / contract 为空 | 拒绝 `NO_POSITION`，RiskEvent P1 |
| 定位 0 张 | 拒绝 `PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND`（不泄露他人单） |
| 定位多张 | 拒绝 `PROTECTIVE_STRATEGY_UPDATE_AMBIGUOUS`，不自动选 |
| 保护单非本实例/本账号 | 按 0 张处理（NOT_FOUND），身份不一致才 P0 |
| 非 ARMED | 409 `PROTECTIVE_NOT_ARMED`，DB 不变 |
| 旧 trailing | 409 `TRAILING_LEGACY_READONLY`，DB 不变 |
| 价格 tick 未对齐 / 越界 | 422 `PRICE_NOT_ALIGNED_TICK` / `TRIGGER_PRICE_OUT_OF_RANGE`，DB 不变 |
| 柜台持仓快照不可用/均价不可得 | 404 `POSITION_UNAVAILABLE` / `POSITION_AVG_UNAVAILABLE`，DB 不变 |
| 数量 > 父单剩余 / 无法计算 | 拒绝数量更新（价格更新若单独合法仍成功）；RiskEvent P1 |
| 并发状态已变（锁内） | 409，不写半更新 |
| 审计写失败 | 同事务回滚，返回失败；不得“更新成功但无审计” |
| 同值更新 | 成功、`changed=false`、无 RiskEvent；不重复写副作用 |
| 数据库异常 | 回滚，事件 `INTENT_REJECTED`；策略 bar 继续 |
| RiskEvent 写失败 | 记录日志/事件，不阻断其它动作；不影响已回滚的更新 |

## 7. 批次拆分与执行矩阵

| 批次 | 范围 | 依赖 | 可并行 | 交付物 | 独立验收 |
|---|---|---|---|---|---|
| **B4-A 后端/SDK** | §5 后端表；R-08 程序入口 | 无 | 与 B4-B 并行 | SDK/service/runtime/worker + 后端测试 | E12-4-01 后端部分、T1 |
| **B4-B 前端 E2E** | §5 前端表；R-12 断言 | 无（功能已在基线） | 与 B4-A 并行 | mock 计数 + E2E 断言；业务代码预期零改 | E12-4-02/03/04 |
| **B4-C 集成收口** | A+B 合流、PASS(SIM)、证据 | A、B | 串行 | r0f + 受影响 E2E + SIM 证据 + reviewer/ui 签收 | E12-4-05/06 |

每批硬约束流程（沿用项目 wave 矩阵）：
1. 实现前确认本页对应小节（1 页设计已在手）；
2. 只改本批范围，不跨批顺手修；
3. 受影响测试 + R1/R0 一次（A 跑 `r1a/r1b` 定向 + `r0f` 一次；B 跑 `vue-tsc -b` + 受影响 E2E）；
4. reviewer 只审本批 diff，最多 2 轮修复；
5. 每批可独立开新会话执行：矩阵即跨会话交接物。

**旧测试迁移清单**

| 旧测试/断言 | 处理 |
|---|---|
| `test_protective_orders.py::test_strategy_managed_internal_path_can_update` | 删除「布尔放行」语义，改为新内部函数成功用例 + 越权/他人/非自身/非 ARMED 拒绝用例 |
| `test_protective_orders_oco.py::test_strategy_managed_leg_rejects_whole_group` 后半「内部放行整组」 | 删除；保留前半 409，并新增「任何路径均不可整组改策略腿」 |
| `protective_order_workflow.spec.ts` 中只断言 `lastProtectivePatch` | 保留主断言，追加 `protectivePatchCalls/ocoPatchCalls` 次数与目标 id 断言 |
| S-05 拖线用例 | 保留取消/越界/回弹断言；追加「兄弟腿不变/无成组 PATCH」 |
| `trading_desk.spec.ts` 旧路由 404 | 保留，作为 E12-4-04 证据 |

## 8. 验收矩阵（供 test 消费）

| 编号 | 验收内容 | 命令/操作路径 | 判定/证据 |
|---|---|---|---|
| **E12-4-01** | 策略侧更新自身 ARMED 成功并审计；他人/非自身/非 ARMED 拒绝；人工入口仍 409 | `bash scripts/agent/test.sh pytest tests/application/test_protective_orders.py tests/application/test_protective_orders_oco.py -x`；E2E：`bash scripts/agent/test.sh e2e tests/e2e/protective_order_workflow.spec.ts`（策略行无更新入口） | 后端 0 failed；审计 `protective.update` + `detail.source=strategy`；失败码正确；E2E 策略行只读 |
| **E12-4-02** | OCO 组改价只发一次 `PATCH /oco/{group}`；失败回滚、旧值保留；表单读回 | `bash scripts/agent/test.sh e2e tests/e2e/protective_order_workflow.spec.ts tests/e2e/trading_desk_protective.spec.ts` | `ocoPatchCalls.length===1`、无单腿 PATCH、两腿读回新值；失败后两腿旧值 |
| **E12-4-03** | K 线拖线只发一次 `PATCH /{id}`；兄弟腿不变；无成组 PATCH；策略单只读；抽屉零 PATCH | `bash scripts/agent/test.sh e2e tests/e2e/protective_order_workflow.spec.ts tests/e2e/trading_desk_kline_drawer.spec.ts` | `protectivePatchCalls===1` 且 id 为目标；`ocoPatchCalls` 为空；兄弟腿价格不变；抽屉无可拖点/零 PATCH |
| **E12-4-04** | 唯一入口仍是工作台 Tab；`/protective-orders` 404；无第二页 | `bash scripts/agent/test.sh e2e tests/e2e/trading_desk.spec.ts`；`rg "protective-orders" frontend/src`（仅 API/文档/测试命中） | 404 断言通过；无路由/侧栏/TITLES 残留 |
| **E12-4-05** | SIM/PASS(SIM)：策略更新自身 ARMED、拖线单腿、OCO 表单改价真实链路 | 隔离栈启动 CODE 实例（SIM），策略 `on_bar` 调 `ctx.update_protective`；查 `protective_orders`/`audit_log`/`risk_events`；真实浏览器跑 OCO/拖线 | 价格/数量变更 + `protective.update` 审计 + 人工 API 409；真实 CTP 非必需（按用户 PASS(SIM) 口径） |
| **E12-4-06** | 批次门禁 | `bash scripts/agent/test.sh r0f`；受影响 E2E；`vue-tsc -b`；证据落盘 `backend/data/acceptance/202612/batch4/` | 0 failed；证据含命令/退出码/日志/截图；reviewer + ui 签收 |

## 9. 停止条件

1. 策略侧更新必须改变 ownership/执行链路核心（例如引入新身份表、改保护单表结构）→ 停，回 architect。
2. 无法保证「单腿拖线不产生成组副作用」或 E2E 出现第二腿 PATCH → 停，不带缺陷交付。
3. 唯一入口边界被破坏（新增管理页/恢复 `/protective-orders`）→ 停，回用户裁决。
4. 批次范围失控（第 3 轮未收敛/文件数翻倍）→ 停批回 architect。

## 10. 非目标

- 不新增保护单用户管理页；不恢复 `/protective-orders`；不改人工 API 契约。
- 不提供策略侧 OCO **整组**更新；策略只更新单腿（成组仍只走人工表单）。
- 不暴露 `ctx.protectives()` 只读视图；不做按 `protective_id` 精确指定（本期唯一匹配）。
- 不做移动止损恢复（R-05 已作废）；不做部分平仓自动缩量（B-020 另批）。
- 不同步 CTP 撤改单；不改保护单触发算法/OCO 撮合语义。
- 不新增/修改数据库迁移；不改前端保护单业务组件（除 E2E 暴露缺陷外）。
- 不扩展 SDK v1；不新增第二套交易执行通道。

## 11. 待确认问题（附推荐默认）

| # | 问题 | 推荐 |
|---|---|---|
| Q1 | 审计 action 复用 `protective.update` 还是新增 `protective.strategy.update`？ | **复用** + `detail.source="strategy"`，避免破坏现有审计查询；如 product 要求独立筛选再加 |
| Q2 | 是否删除 `allow_strategy_managed` 旁路？ | **删除**，由专用内部函数替代；现有测试迁移（更符合“无隐藏入口”） |
| Q3 | 数量更新是否强制 ≤ 父单剩余？ | **强制**；无法可信计算时只允许价格更新 |
| Q4 | 策略是否可更新 OCO 单腿？ | **允许单腿**，不改兄弟腿；整组仍只走表单 |
| Q5 | 同值更新是否写审计？ | **写一条 `changed=false`**，保证可观测；不写 RiskEvent |
| Q6 | 拒绝 RiskEvent 级别？ | **P1**（身份不一致 P0）；同原因 60s 节流 |
| Q7 | R-12 是否允许前端业务代码改动？ | **默认不允许**；仅 E2E/断言。若暴露缺陷，单独回报并最小修 |

## 12. 生命周期

批次 4 闭环后：先由 product 把永久教训沉淀进 `docs/agents/backend.md`/`test.md`（含 SDK 保护单更新边界、
审计 actor 口径、E2E 网络断言先例），再删除本页；git 历史保留。文档冲突（`backend.md:489` 旧 `ctx.buy/sell`）
由主 agent/product 在本批回写门禁内修正。
