# 多账号在线执行（active + retained）设计页

> 状态：**W-MA-A/B/C/D 已实现 + 收口完成（2026-11-14，待 reviewer）；W-MA-E/F 待实施**
> 裁决记录（用户 2026-11-13）：切换不阻塞于旧账号敞口；旧实例转 DRAINING；
> **旧账号未执行的 OPEN/UNKNOWN PENDING 切换时取消/不执行**，CLOSE 减仓意图与
> 保护单继续；文档口径以本页 §16-Q1/Q2 为准。
>
> W-MA 收口（2026-11-14，reviewer 一般项）：
> - switch_preflight 运行态判定失败 → `blocked_reason=UNKNOWN`、`capacity_ok=false`、
>   `projected_md_sessions=null`，禁止用“只知道 target”的低估放行；
> - `activate()` 服务端复核 owner 与 md 会话容量：超限 409（`MD_CAPACITY`）、
>   判定失败 422（`UNKNOWN`），不只依赖前端预检；
> - disabled owner / 已删除账号的 retained 会话立即硬关闭（取消残余 PENDING +
>   P1 风险事件 + 审计），**不**与无敞口 300s drain 共用；
> - `intent_hint` 全链路大小写/空白归一（CLOSE/close/空值），历史小写行按 CLOSE；
> - 切换预检与 retained 判定要求柜台快照 `ok=true` 且 `checked_at` 新鲜（180s），
>   否则按“不可用/未知”保守处理，避免过期空 positions fail-open。
> 上游真相：`AGENTS.md`、`inventory.md §8.8/§8.9`、F-80 已提交代码（`4dfdb60`）、
> 用户 2026-11-13 目标（active 默认、旧账号有敞口不阻塞切换、TQ 仅展示/信号/研究、LIVE 执行只认 CTP、不需新建行情账号）
> 本设计页生命周期：闭环后由 product 沉淀永久口径到 `inventory.md`/角色卡并删除本文件，git 历史保留。

---

## 1. 背景与目标

一句话：把「账号切换」从**破坏性断开旧账号**改为**active（新单默认）+ retained（旧敞口继续在线执行/保护）并存**，并让 `md_gateway` 从单账号行情会话升级为受控多账号会话。

现状问题（已确认）：

1. `trade_gateway._active_configs()` 只取 `trade_accounts.is_active=true`；旧账号在 `INACTIVE_DRAIN_SECONDS=300` 后被 `gateway.stop()`，保护单/对账随之失去执行通道（`processes/trade_gateway.py`）。
2. `md_gateway` 仍是单账号 `CtpMarketData` 会话；切换后旧账号 CTP 行情只能靠 `_retire` 拒绝切换或断流，读端 `quote_unavailable`。
3. `account_service.activate()` 切换即把旧实例置 `STOPPED` 并取消 ACTIVE PENDING（`_stop_instances_for_switch`），与「旧账号 PENDING 继续执行」目标冲突。
4. `pending_signal_service._inactive_reason()` 以 `account.is_active=false` 直接取消 PENDING（INV-82-15），同样需要改为「账号仍在线」。

目标：

- 切换账号后，新订单/新策略实例默认走 active；
- 旧账号只要仍有 POSITION / PROTECTIVE / PENDING 类敞口，就保持交易会话与行情会话在线，继续减仓、保护、撤单、对账、结算；
- 切换不被旧账号敞口阻塞（除非触及显式容量/安全上限，此时 fail-closed 阻断并给出原因）；
- TQ 继续负责全量展示/信号/研究；LIVE 执行与保护**只认订单 account_id 对应的 CTP 行情**；不为 retained 新建行情账号，复用 `trade_accounts` 的 `md_front`。

---

## 2. 术语

| 术语 | 定义 | 可检验口径 |
|---|---|---|
| **active** | 每个 owner 唯一 `trade_accounts.is_active=true` 的账号；新订单/新实例默认绑定它 | `SELECT id FROM trade_accounts WHERE owner_id=? AND is_active` 至多 1 行 |
| **retained** | `is_active=false`，但仍有在线执行/保护必要的账号；**派生状态，不落库** | 由 §5 判定源计算，false→true→false 可复现 |
| **retained 敞口** | POSITION / PROTECTIVE / PENDING（策略待执行信号）/ 未完成委托 四类 | 每类有独立查询函数与单测 |
| **RETAINED 会话** | `trade_gateway` 中 `active=false && retained=true` 的 `GatewaySession` | 不因切换被 stop；OPEN 被拒、reduce-only 放行 |
| **DRAINING 实例** | 切换后旧账号绑定的策略实例新状态：不再产生新 OPEN 意图，继续消费已落库 CLOSE PENDING 与保护单 | `strategy_instances.status='DRAINING'` |
| **drain 窗口** | 仅对「无 retained 敞口」的旧账号保留 300s，用于接收切换前挂单的延迟成交回报 | 敞口为空才开始计时；有敞口不启动计时 |
| **md 会话** | 一个账号一份 `CtpMarketData` + 一个 CTP md worker 子进程 + 一个 `CtpSubscriptionManager` + 一个 `_SubscriptionCoordinator` | 账号×会话一一对应 |

明确：**retained ≠ active**，retained 账号禁止开新仓；**retained ≠ 离线**，其会话、对账、保护必须在线。

---

## 3. 不变量（INV-MA，逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-MA-1 | 每个 owner 任意时刻至多 1 个 active；retained 是 active 之外的派生集合，不新增 `trade_accounts` 布尔列 | DB 唯一性查询 + 判定服务单测 |
| INV-MA-2 | 新开仓（`offset=OPEN`）只允许 active 账号；非 active 的 OPEN 一律拒绝（fail-closed），不因「保证旧账号有行情」而放行 | `_AccountRouter` 单测：RETAINED + OPEN → RuntimeError/明确拒绝 |
| INV-MA-3 | retained 账号的平仓/平今/平昨/撤单/保护单触发/人工平仓任务/对账/日切/结算必须放行，不得因切换被拒 | 定向单测 + 真实 CTP 撤单/平仓 |
| INV-MA-4 | retained 会话的关闭条件**只有**：判定为 false、账号 disabled/删除、人工强制关闭、连续失败超上限的人工处置；切换动作本身与 300s 计时都不能关闭有敞口会话 | 会话状态机单测 + 日志断言 |
| INV-MA-5 | retained 判定查询失败时按 `retained=true` 保守保留，并写限频告警；禁止因查询失败当成「无敞口」关闭会话 | 注入 DB/Redis 异常的单测 |
| INV-MA-6 | 行情写键单写者不变：`md:last:{symbol}` 只由 `tq_stream` 写；`md:ctp:last:{account_id}:{contract}` 只由该账号 md 会话写；retained 账号写自己的账号键 | 两处写点 grep + `test_ctp_quote_keys.py` |
| INV-MA-7 | LIVE 执行/保护只读订单 `account_id` 的 CTP 快照；无会话/断线/无 tick 即 `quote_unavailable`；禁止回退 TQ、其他账号 CTP、旧 tick | `QuoteSnapshotReader` 定向测试 + 保护单延后断言 |
| INV-MA-8 | 每个 CTP 会话（td/md）独占 `flow_dir` 与 worker 子进程；账号间不共享 `CtpConfig`、不共用 flow 目录 | 配置构造断言 + `flow_md`/`flow_td` 路径含 account_id |
| INV-MA-9 | md 会话数有显式上限（默认 4，可配置）；超限不得静默丢弃 retained 会话，也不得挤占：拒绝新建 + 风险事件 + 切换预检 blocked | 容量单测 |
| INV-MA-10 | 切换只取消旧账号未执行的 OPEN/UNKNOWN PENDING；`intent_hint=CLOSE` 的减仓 PENDING 不得取消（取消只发生在实例停止/账号删除/用户禁用/retained=false） | PENDING 单测 + 切换后 SQL 校验 |
| INV-MA-11 | DRAINING 实例不得产生**新** OPEN 意图/PENDING；切换前已 ACTIVE 的 CLOSE PENDING 继续执行，OPEN/UNKNOWN 取消 | 沙箱单测 + `apply_pending_ops` 门控测试 |
| INV-MA-12 | retained 会话与 active 会话执行同一套对账/日切/结算/保护巡检，不得跳过或降频到失效 | 循环遍历 sessions 的代码审查 + 单测 |
| INV-MA-13 | 账号 `disabled`（用户禁用）/删除/凭证不可用不能构成 retained：必须关闭会话、取消 PENDING、写 P0/P1 风险事件 | 单测 + 审计表断言 |
| INV-MA-14 | 进程重启后 retained 集合从 DB + 柜台快照重建，不依赖内存；任何重建失败按 retained=true 保守处理 | 重启恢复单测 |
| INV-MA-15 | API/前端能区分「使用中（active）/保护中（retained）/空闲」并展示 retained 原因与敞口计数 | API JSON + E2E |
| INV-MA-16 | 时间口径不变：容器 `TZ=Asia/Shanghai`，一律 `datetime.now()`；不新增 +8/tz 转换 | 代码审查 |
| INV-MA-17 | 幂等：重复 `activate`/周期同步/重复建连不产生第二个会话、不重复取消 PENDING、不重复写审计 | 重复调用单测 |
| INV-MA-18 | 账号隔离不变：retained 会话的所有订单/成交/持仓/对账键仍带 `account_id`，A/B 不混算 | `account_id` 链路检查 + R1 |

---

## 4. 关键决策（需主 agent/用户确认的以 §16 列为准）

| 编号 | 决策 | 理由/边界 |
|---|---|---|
| D1 | retained 为**派生状态**，新增 application 层 `AccountRuntimeRegistry` 统一判定，`trade_gateway`/`md_gateway`/API 共用，禁止各自推断 | 避免多进程判定漂移；不改表 |
| D2 | 新增 `strategy_instances.status='DRAINING'`（应用层常量，无 DB 约束变更）；切换把旧实例从 RUNNING 转 DRAINING，**不再** STOPPED；同时仅取消旧账号未执行的 OPEN/UNKNOWN PENDING，CLOSE 减仓意图保留（2026-11-13 用户裁决） | 显式状态优于隐式假设（设计原则④）；重启可恢复 |
| D3 | `INACTIVE_DRAIN_SECONDS` 语义收窄为「无敞口账号的延迟回报窗口」；有 retained 敞口的会话不进入计时 | 保留既有延迟成交补收能力，不伤害保护 |
| D4 | `md_gateway` 单进程多会话（每账号一个 worker 子进程），不做多容器、不做跨进程会话池 | 复用现有 `CtpMarketData` 子进程崩溃隔离；compose 只改启动参数 |
| D5 | 旧账号 PENDING 仍由 `strategy_core` 的 DRAINING 实例消费，不新增 trade_gateway 下单通道 | 保持单一执行入口与 PENDING 状态机 |
| D6 | 保护单/平仓行情继续按 `row.account_id` 走 CTP，不因 retained 改变读源 | F-80 永久口径不变 |
| D7 | `activate(stop_instances=true)` 语义改为「旧实例转 DRAINING」，返回值增加 retained/draining 列表；`switch_preflight` 增加 capacity/blocked_reason | 前端可解释；切换原子性保持 |
| D8 | CTP 会话失败**不自动降级到 TQ**；retained 会话持续指数退避重试 + 限频风险事件；资源上限触发时阻断切换而非关旧会话 | fail-closed 优先 |

---

## 5. retained 判定（唯一来源）

### 5.1 判定源（四类，全部为「硬保留」或「延迟保留」）

| 来源 | 查询 | 说明 |
|---|---|---|
| POSITION | 柜台持仓快照 `trade:broker_positions:{account_id}`（trade_gateway 写）∪ 本地 `positions` join 实例绑定 | 柜台快照权威；本地投影宁多勿漏 |
| PROTECTIVE | `protective_orders` 且 `status IN ('ARMED','TRIGGERED','EXECUTING')` 且 `account_id=?` | 保护必须在线 |
| PENDING | `strategy_pending_signals` 且 `status IN ('PENDING','EXECUTING')`、`intent_hint='CLOSE'` 且 `account_id=?`，且实例未 STOPPED | 旧账号待执行**减仓**信号；OPEN/UNKNOWN 切换时取消（§16-Q2） |
| OPEN_ORDERS | `orders` 且 `status` 非终态且 `account_id=?` | 未完成委托（撤单/成交回报） |

### 5.2 判定规则

```
retained(account) = account.is_active == false
                    AND account 未被禁用/删除
                    AND (has_position OR has_protective OR has_pending OR has_open_orders)
```

- 任一来源查询异常 → 视为该类「可能有」→ `retained=true`（INV-MA-5）+ `logger.warning` 限频 300s。
- 判定结果不落库；`AccountRuntimeRegistry.snapshot()` 返回 `{active_ids, retained_ids, reasons: {account_id: [POSITION,...]}, unavailable_sources}`。
- 判定结果可被 `switch_preflight`/`/api/accounts`/两网关复用；单次快照周期：trade_gateway 5s（随 `_account_sync_loop`）、md_gateway 15s（随订阅同步）、API 请求时实时计算（带 2s 缓存）。

### 5.3 与 md 订阅注册表的关系

`ctp_subscription_registry.retire_account()` 的语义保留（硬来源不退订），但调用时机从「切换即 retire」改为「retained=false 才 retire」。retained 期间 STRATEGY / MANUAL_VIEW 来源**不**drop，保证 DRAINING 实例与查看行情不断流。

---

## 6. trade_gateway 会话模型

### 6.1 会话状态机

```
CONNECTING ──> ACTIVE ──切换──> RETAINED ──敞口清零──> DRAIN_WAIT(300s) ──> CLOSED
    │              │                  │
    │              └──窗口外(7x24)──> PAUSED ──窗口开启──> ACTIVE/RETAINED
    └──失败──> ERROR(退避重试；retained 不放弃)
RETAINED ──账号禁用/删除/凭证永久失败/人工强制──> CLOSED(写风险事件)
```

`GatewaySession` 字段调整（`processes/trade_gateway.py`）：

- 保留 `active`（是否可接收新单）、新增 `retained: bool`、`retained_reasons: tuple[str,...]`、`retained_since: float|None`；
- `deactivated_at` 只在 `retained=false` 后开始计时；
- `_sync_sessions()` 改为从 `AccountRuntimeRegistry.snapshot()` 取 active/retained 两个集合：
  - 新 active → 建连（现状逻辑）；
  - 旧 active 且 retained → `active=False, retained=True`，**不 stop**，写 `account.retained` 审计（含原因）；
  - retained 且判定 false → 进入 `DRAIN_WAIT`，300s 后 stop 并清理 `_account_environments`/`_resync_*`；
  - 切回 active → 作废旧对账结论并重新 resync（沿用既有 `reconciled=False` + `resync_complete=False` 逻辑）。
- 周期循环（reconcile/settlement/protective/manual-close/fill-snapshot）继续遍历全部 sessions，不按 active 过滤（INV-MA-12）。
- `_AccountRouter._session_for()` 增加 `open_only` 门控：
  - `session.active` 或（`session.retained` 且 `reduce_only=True`）→ 放行；
  - retained + OPEN → `RuntimeError("交易账号 X 已非激活账号，拒绝新开仓（retained）")`；
  - retained + 对账未通过 → 仅 reduce-only 放行（沿用现状）。

### 6.2 权限矩阵（执行出口）

| 动作 | ACTIVE | RETAINED | 其他/未知 |
|---|---|---|---|
| 策略/手动 OPEN | 允许（过行情/权限/R-10） | **拒绝** | 拒绝 |
| 平仓/平今/平昨 | 允许 | 允许 | 拒绝 |
| 撤单/改价（三件套） | 允许 | 允许 | 拒绝 |
| 保护单触发/rearm | 允许 | 允许 | — |
| 人工平仓任务 | 允许 | 允许 | — |
| 对账/日切/结算/成交回填 | 允许 | 允许 | — |
| 新开仓行情订阅 | 允许 | 允许（保护/平仓所需） | — |

### 6.3 切换后的时间窗

- 新 active 会话由 5s 同步周期建立；窗口内新账号 OPEN 被 Router 拒绝（`session is None`），返回明确错误码，前端提示「账号连接中，请稍候」；不静默排队。
- md 会话由 15s 同步周期建立；窗口内 LIVE OPEN 被 `quote_unavailable` 拒绝（既有 fail-closed）。

---

## 7. md_gateway 多会话模型

### 7.1 结构

```
MdGateway（单进程）
├─ _MdSessionSupervisor（15s 对齐）
│  ├─ AccountRuntimeRegistry.snapshot()  → active ∪ retained 账号集合
│  └─ sessions: dict[account_id, MdAccountSession]
│       ├─ CtpMarketData（每账号 1 个 worker 子进程；flow_dir=/tmp/futures_ctp_md/{account_id}）
│       ├─ CtpSubscriptionManager(served_account_id=account_id)
│       ├─ _SubscriptionCoordinator(account_id=...)
│       └─ 窗口门控 task（按该账号 ctp_session_profile）
└─ 控制通道分发：md.ctp.subscribe/unsubscribe → 按 payload.account_id 路由到对应 manager
```

要点：

1. 账号新增（active 或 retained）：DB 解密 `active_configs()` → 构造 `CtpConfig(account_id=..., flow_dir=唯一)` → `CtpMarketData.create` → `subscribe(bootstrap)` → `start`；失败指数退避重试，不阻塞其他账号。
2. 账号转 retained：**不退出、不退订**；记录 `RETAINED` 状态日志（含原因）一次。
3. 账号 retained=false：`registry.retire_account(account_id)` → 无剩余硬来源才 `unsubscribe` + `mark_session_down` + stop worker + 删除会话；有剩余（理论上不应发生，因为判定已 false）→ 保留并 P1 告警（fail-closed）。
4. 窗口门控：每个会话独立 `in_market_session_window(profile, contracts)`；`SIMNOW_7X24` 窗口外 `pause()`、窗口内 `resume()`；`STANDARD` 沿用标准时段。窗口外不算 retained=false，不关闭会话。
5. 控制消息：`_SubscriptionCoordinator.handle_message` 由 supervisor 分发，`manager.serves(account_id)` 精准匹配；不在会话集合的账号 → `reject_unserved`（现状语义保留）。
6. 容量：`MD_MAX_ACCOUNTS`（默认 4）。新增会话前检查；超限 → 不建会话、日志 ERROR + 风险事件 `MD_SESSION_CAPACITY`、该账号行情 `session_down`；`switch_preflight` 在切换前预估并 `blocked_reason=MD_CAPACITY`。
7. 删除 `_SubscriptionCoordinator` 内的 `_retired` 单会话收敛标志（当前它会让协调器在账号失活时整体退出并停止进程；多会话下该语义只允许作用于**单个账号会话**）。

### 7.2 兼容与部署

- compose 仍以 `--source ctp` 启动；`--symbols`/`MD_CTP_BOOTSTRAP_CONTRACTS` 仅作**每个**会话的冷启动 bootstrap，不作为保留依据。
- 不再需要「切换后重启 md_gateway」这一人工步骤（更新 `accounts.md` 的已知限制）。
- 单账号部署行为与现状等价：一个账号 → 一个会话，日志/键/退订语义不变。

---

## 8. TQ / CTP 边界（沿用 F-80，不扩张）

| 用途 | 源 | 说明 |
|---|---|---|
| 全量行情展示（行情中心/分时/K 线/自选） | TQ（`md:last:{symbol}`） | 与账号无关；retained 账号页面同样展示 TQ |
| 策略信号/研究/回测 | TQ / 历史 Parquet | retained 实例的信号输入仍可用 TQ；但不得据此执行 LIVE OPEN |
| LIVE 开仓/平仓定价 | 该账号 CTP（`md:ctp:last:{account_id}:{contract}`） | `QuoteSnapshotReader` EXECUTION，`account_id` 必填 |
| 保护单触发/R-10 | 该账号 CTP | 断线/无 tick → 延后/拒绝，禁止 TQ 替代 |
| SIM | TQ 主、CTP 整体兜底 | 现有 `select_quote` 逻辑不变 |

禁止：为 retained 新建「行情账号」；把 TQ 快照写入 CTP 账号键；把某账号 CTP 快照给另一账号读；字段级跨源拼接。行情账号凭证复用 `trade_accounts.md_front`，不新增账号表字段。

---

## 9. 账号切换流程（目标形态）

1. **预检** `GET /api/accounts/{id}/switch-preflight`
   - 返回：`current_account_id`、`target_account_id`、`active_instances`、`current_positions_count`、`current_orders_count`、`current_protective_count`、`current_pending_count`、`positions_available/orders_available`、`retained_after_switch`（当前账号是否会被保留及原因）、`projected_md_sessions`、`capacity_ok`、`blocked_reason`。
   - 查询失败只影响对应 available 字段；**容量/账号禁用**才阻断。
2. **切换** `POST /api/accounts/{id}/activate`（`stop_instances=true`）
   - 同一事务：行锁 owner+账号；旧实例 `RUNNING→DRAINING`（写 `strategy.draining` 审计，**不** cancel PENDING）；旧账号 `is_active=false`；目标账号 `is_active=true`；写 `account.switch` 审计（含 `draining_instance_ids`）。
   - 提交后：只取消旧账号未执行的 OPEN/UNKNOWN PENDING（`cancel_open_pending_for_account`），CLOSE 减仓意图与保护单保留；返回值附 `retained_previous_ids`。
   - 提交后广播 `account.switch`；30s 巡检兜底（沿用）。
   - 返回值包含 `draining_instance_ids`、`retained_previous_ids`、`md_session_expected`。
3. **网关同步**
   - trade_gateway ≤5s：旧账号 `ACTIVE→RETAINED` 不 stop；新账号建连/resync。
   - md_gateway ≤15s：旧账号会话保留；新账号会话建立（受容量约束）。
4. **新账号启动实例**：绑定新账号，正常 RUNNING；旧 DRAINING 实例与新实例并存（隔离由 `account_id` 保证）。
5. **retained 清零**：判定 false → 实例 `DRAINING→STOPPED`（写 `strategy.drain_complete`）→ 会话 `DRAIN_WAIT` 300s → CLOSED；md 会话 retire → 退订。
6. **回切**：目标账号重新 active 时，其 DRAINING 实例**不自动**恢复 RUNNING（避免自动开仓），需用户手动启动；详见 §16-Q5。

---

## 10. 失败路径（fail-closed 优先，禁止静默降级）

| 场景 | 行为 | 可观测 |
|---|---|---|
| retained 账号 td 断线/worker 崩溃 | 会话保留；`epoch`/`reconciled`/`resync_complete` 失效；OPEN 拒绝、reduce-only 待 resync 完成；指数退避重连（上限 30s） | 日志 + `trade:reconcile` 状态 + P1 风险事件（限频） |
| retained 账号 resync 持续失败 >300s | **不关闭会话**；保护单延后并保持 ARMED；P1 `RESYNC_STALL`；人工可见 | `RESYNC_STALL_ALERT_SECONDS` 既有机制 |
| 旧账号无行情权限/订阅 denied | capability=denied；保护单延后；P1 事件；不退回 TQ | `md:ctp:capability:{account}:{contract}` |
| 旧账号行情断线 | `mark_session_down` 立即失效 capability（即使快照未过 TTL）；保护单延后；恢复后重新探测 | 现有 `_apply_session_state` |
| retained 判定查询失败 | `retained=true` 保守保留；限频 WARN；不关闭会话、不取消 PENDING | 日志 + `unavailable_sources` |
| md 会话创建失败 | 该账号 `session_down`；其他账号不受影响；指数退避重试；写风险事件 | 日志 + capability |
| md 会话数超上限 | 不建新会话；不关旧会话；ERROR + `MD_SESSION_CAPACITY`；`switch_preflight` 阻断 | 日志 + 风险事件 + API |
| 切换并发/重复 | owner/账号行锁 + 幂等返回（已 active 直接返回，不重复停实例/不重复审计） | 单测 + 审计唯一性 |
| 账号被禁用（owner disabled）/删除 | retained 不成立：**立即**强制关会话、取消该账号 ACTIVE PENDING、P0/P1 事件；不进入 300s drain（2026-11-14 收口） | `user_service` 既有链路 + 审计 + `account.hard_closed` |
| 旧账号凭证失效（登录失败） | 会话保持重试 + P1；LIVE 保护单延后；**不**切换为 TQ/静默 | 日志 + 风险事件 |
| 网关进程重启 | 从 DB+柜台快照重建 active+retained；DRAINING 实例恢复并继续消费 PENDING；重建失败保守保留并告警 | 重启日志 + 会话计数 |
| TQ 断流 | 展示/信号降级（现有）；执行不受影响（LIVE 只 CTP）；DRAINING 实例如需行情则延后/过期，不伪造 | 现有指标 |
| 旧账号敞口长期存在 | 不自动关闭；按天限频告警「账号 X 保护中已 N 天」；容量不足时阻断新切换 | 日志 + 预检 blocked_reason |

回滚/降级：禁止「为切换成功而关旧会话」「为省资源而退订持仓合约」「行情缺失时用 TQ 执行」三类降级。

---

## 11. 影响面（文件/接口/表）

### 11.1 后端（按改动顺序）

| 顺序 | 文件 | 改动 |
|---|---|---|
| 1 | `trading/application/account_runtime.py`（新增） | `AccountRuntimeRegistry`：retained 判定、快照缓存、原因枚举、失败保守 |
| 2 | `trading/application/account_service.py` | `active_configs()` → `runtime_configs()`（active+retained）；`activate()` 改 DRAINING；`switch_preflight()` 扩展字段；`_stop_instances_for_switch` 改为 `_drain_instances_for_switch` |
| 3 | `trading/router/accounts.py` | 列表返回 `runtime_state/retained_reasons`；预检返回容量/保留信息 |
| 4 | `trading/application/pending_signal_service.py` | `_inactive_reason()` 改「账号在线（active 或 retained）」；新增 `cancel_open_pending_for_account`（只取消 OPEN/UNKNOWN），删除无调用方的 `cancel_pending_for_account` |
| 5 | `processes/trade_gateway.py` | `GatewaySession` 增加 retained；`_sync_sessions` 状态机；`_AccountRouter` OPEN 门控；删除「切换即 drain」语义收窄 |
| 6 | `trading/infrastructure/ctp/adapters.py` / `worker.py` | `CtpConfig.flow_dir` 按账号唯一（md/td 均）；`from_active_account` 保留兼容（单账号调用方） |
| 7 | `processes/md_gateway.py` | `_MdSessionSupervisor`、多 `MdAccountSession`、控制消息分发、容量上限、窗口按会话 |
| 8 | `trading/infrastructure/ctp/subscription_manager.py` | 多会话下 manager 生命周期/控制路由适配（键已按账号隔离，尽量少改） |
| 9 | `processes/strategy_core.py` | `AccountBindingChanged` 语义改为「绑定账号仍在线则继续」；DRAINING 恢复与意图门控 |
| 10 | `trading/application/strategy_service.py` | `ACTIVE_STATUSES` 增 DRAINING；配额/巡检/展示；`start_instance` 对 DRAINING 的处理 |
| 11 | `common/settings.py` | `md_max_accounts`（默认 4）、`retained_alert_seconds`（可选） |
| 12 | `trading/infrastructure/persistence/models.py` | 仅注释/常量（无列变更） |

### 11.2 数据表

- 无新增列/表；`strategy_instances.status` 为 `String(16)` 且无 status check 约束，`DRAINING` 可直接使用。
- 需要写审计：`account.retained`、`account.retained_released`、`strategy.draining`、`strategy.drain_complete`、`account.switch`（扩展 detail）。
- 无数据回填；历史 `STOPPED` 行保持原状。

### 11.3 前端（最小只读）

- `frontend/src/views/AccountsView.vue`、`frontend/src/api/accounts.ts`、`frontend/src/stores/tradeAccounts.ts`：账号卡片增加「保护中」标签与原因（持仓/保护单/待执行信号/挂单计数）；切换确认框文案改为「旧账号将继续保护其持仓与挂单」。
- `frontend/src/lib/accountUsage.ts`：状态枚举扩展（`ACTIVE/RETAINED/IDLE`）。
- 不改交易页/行情页交互；行情展示仍 TQ。

### 11.4 测试与脚本

- 新增/修改：`tests/application/test_account_runtime.py`、`test_pending_signal_retained.py`、`tests/processes/test_trade_gateway_retained.py`、`test_md_gateway_multi_account.py`、`test_strategy_draining.py`；同步 `scripts/agent/regression-r1a/b/c.txt`。
- E2E：`frontend/tests/e2e/accounts-retained.spec.ts`（mock）。

---

## 12. 迁移与兼容

- **无 alembic migration**（无列/约束变更）；若评审要求 DB check 约束，则单独 migration 并先验证所有状态写入点（不建议本期做）。
- 兼容窗口：DRAINING 是新状态值，旧代码的 `ACTIVE_STATUSES` 不含它 → 回滚旧版本后 DRAINING 实例不会被 supervisor 加载（敞口不执行）。**回滚前必须先人工把 DRAINING 置 STOPPED 或保留新版本**；写入 rollback 风险清单。
- 上线顺序：先部署后端（判定服务 + trade_gateway 保留语义）→ 再 md_gateway 多会话 → 最后 strategy_core DRAINING + 前端。每一步可独立回退。

---

## 13. 批次矩阵（每批可独立验收、独立开会话执行）

批次沿用项目 wave 形态；每批硬约束流程：**实现前 1 页设计 → 只改本批 → 受影响测试 + R1 + R0 一次 → reviewer 只审本批 diff → 最多 2 轮修复**。

| 批次 | 范围 | 依赖 | 退出条件 |
|---|---|---|---|
| **W-MA-A** 判定与契约 | `AccountRuntimeRegistry`、`runtime_configs`、preflight/API 字段、PENDING 判定改 retained、单测 | 无 | ✅ 已实现 2026-11-13：判定/切换 PENDING 单测全绿；`tests/application/test_account_runtime.py`、`test_pending_signal_retained.py`、`test_account_switch.py` |
| **W-MA-B** 交易会话保留 | `trade_gateway` 状态机、Router OPEN 门控、drain 语义收窄、审计/风险事件 | A | ✅ 已实现 2026-11-13：`tests/processes/test_trade_gateway_retained.py` + `test_trade_gateway.py` 通过；B 不关闭、OPEN 拒、平仓/撤单/保护放行 |
| **W-MA-C** 行情多会话 | `md_gateway` supervisor、每账号 worker/flow_dir、控制分发、容量、窗口按会话 | A | ✅ 已实现 2026-11-13：`_MdSessionSupervisor` + `_run_ctp_multi`；`tests/processes/test_md_gateway_multi_account.py`、`test_md_gateway.py` 通过；单账号兼容入口 `_run_ctp` 保留 |
| **W-MA-D** 策略 DRAINING | `strategy_core`/`strategy_service`/PENDING 执行门控、重启恢复、配额口径 | A、B | ✅ 已实现 2026-11-14：`StrategyRuntime(draining=True)` 忽略新 OPEN、执行 CLOSE；`ONLINE_STATUSES` 加载/巡检 DRAINING；ready 不覆盖 RUNNING；DRAINING 不占 live 配额；`tests/application/test_strategy_draining.py`、`tests/processes/test_strategy_core_draining.py` 通过 |
| **W-MA-E** 前端与 E2E | 账号卡片/切换文案/状态枚举、E2E mock | A | `npx vue-tsc -b` 通过；`accounts-retained.spec.ts` 通过；既有账号 E2E 回归 |
| **W-MA-F** 真实 CTP 验收 | A/B 账号真实切换、持仓/挂单/保护单/断线/窗口 | B、C、D、E | §14 真实链路项 PASS 或外部条件 BLOCKED 有证据；R0 一次 |

依赖说明：C 可与 B 并行（不同文件），D 必须等 B 的 Router 语义冻结；E 只依赖 A 的 API 字段。

---

## 14. 验收矩阵（编号 W-MA-xx，供 test 消费）

### 14.1 离线（单测/仿真，mock 或 Fake 网关）

| 编号 | 场景 | 命令/操作 | 判定与证据 |
|---|---|---|---|
| W-MA-01 | retained 判定四类来源 + 失败保守 | `bash scripts/agent/test.sh pytest tests/application/test_account_runtime.py -x` | 四类各自命中/不命中；DB/Redis 异常 → retained=true；输出 PASS 计数 |
| W-MA-02 | trade_gateway：A active、B retained | `... pytest tests/processes/test_trade_gateway_retained.py -x` | B 会话存在且未 stop；B OPEN 拒绝；B 平仓/撤单/保护允许；A OPEN 允许 |
| W-MA-03 | 无敞口旧账号 drain 后关闭 | 同上 | 敞口清零 → 300s 后 stop；延迟成交在窗口内入库；有敞口不进入计时 |
| W-MA-04 | md 多会话隔离 | `... pytest tests/processes/test_md_gateway_multi_account.py -x` | A/B 各有 worker 与 flow_dir；`md:ctp:last:A:*`/`B:*` 各自写入；B 退订不影响 A；能力键隔离 |
| W-MA-05 | md 容量上限 | 同上 | 第 N+1 账号不建会话 + `MD_SESSION_CAPACITY` 风险事件 + 预检 blocked |
| W-MA-06 | PENDING retained 保留与执行 | `... pytest tests/application/test_pending_signal_retained.py tests/processes/test_strategy_draining.py -x` | 切换后 ACTIVE PENDING 仍为 PENDING；DRAINING 实例执行；不产生新 OPEN PENDING |
| W-MA-07 | 失败路径 | 上述文件（注入异常） | resync>300s 不关闭 + `RESYNC_STALL`；判定失败保留；账号 disabled 强关 + PENDING 取消 |
| W-MA-08 | 幂等/并发 | 上述文件 | 重复 activate 幂等；并发 activate 串行；重复同步不重复建会话/审计 |
| W-MA-09 | 窗口门控多会话 | `... pytest tests/processes/test_md_gateway_multi_account.py tests/processes/test_trade_gateway.py -x` | 7x24 窗口外两账号各自 pause；窗口内恢复；STANDARD 常连 |
| W-MA-10 | API 契约 | `bash scripts/agent/test.sh pytest tests/application/test_accounts*.py -x` | `/api/accounts` 返回 runtime_state/retained_reasons；preflight 字段齐全；owner 隔离不变 |

### 14.2 真实 CTP（T3，窗口内执行；外部条件不可得记 BLOCKED）

| 编号 | 场景 | 操作路径 | 判定/证据 |
|---|---|---|---|
| W-MA-11 | A/B 真实切换，B 保留保护 | A active 开 1 手 → 切 B（B 为 active）→ B 新开 1 手 → 平 A 持仓 | A 持仓保护单仍在 A 会话；A 平仓成功；A 的 OPEN 被拒；`docker logs devcontainer-trade_gateway-1` 出现 `account.retained`；证据落 `backend/data/acceptance/<日期>/w-ma-11/` |
| W-MA-12 | retained 行情不丢 | 切换后观察 `md:ctp:last:A:*` 持续更新；`md_gateway` 日志出现双会话 | `redis-cli GET ...` 两次时间戳递增；B 行情正常；无 4097 刷屏 |
| W-MA-13 | 断线恢复 | `docker restart`/kill md worker；或窗口边界 | A 会话恢复、保护单在恢复后重新触发/继续 ARMED；P1 事件有记录 |
| W-MA-14 | 页面展示 | 浏览器操作账号页/切换框 | 「保护中」标签与原因正确；切换文案提示旧账号继续保护；无控制台错误 |

### 14.3 回归门禁（每批一次）

- 受影响模块定向 + `bash scripts/agent/test.sh r1` + 提交前 `bash scripts/agent/test.sh r0`；
- 前端：`npx vue-tsc -b`，E2E `bash scripts/test/run_e2e.sh`（受影响 spec）；
- reviewer 只审本批 diff，最多 2 轮。

---

## 15. 非目标

- 不做 TQ 兜底 LIVE 执行；不改 `md:last` 的 TQ-only 语义；不新增「行情账号」概念。
- 不做跨账号持仓合并、锁仓互认、组合级风控或自动移仓/自动平仓。
- 不做 retained 账号数量的自动 LRU/超时强制关闭（只告警 + 切换阻断）。
- 不做多 owner 账号共享；不改变每 owner 单 active、账号 `environment` 不可变等既有决策。
- 不做 UI 大改（只加最小只读状态与文案）。
- 不做账号删除时的持仓阻断（列为 §16-Q7，另立需求）。
- 不做 CTP 会话跨进程池/多容器拆分。
- 不改 R-10 阈值、保护单状态机、F-82 PENDING 过期语义（仅改「账号是否在线」判定）。

---

## 16. 待确认问题（不自行裁决）

| 编号 | 问题 | 建议 | 影响 |
|---|---|---|---|
| Q1 | 与 product.md「切换须先停实例（取消 PENDING）」冲突：本设计改为转 DRAINING 且不取消。是否作为新决策覆盖？ | **已裁决（2026-11-13）：覆盖**。旧账号敞口不阻塞切换；旧实例转 DRAINING，不再 STOPPED；product 需同步 `inventory §8.6`/`accounts.md` | 需求口径 |
| Q2 | retained 账号**切换前已落库**的 OPEN PENDING 是否允许执行（可能继续在旧账号开仓）？ | **已裁决（2026-11-13）：不执行**。切换时取消/不执行旧账号 OPEN/UNKNOWN PENDING（`intent_hint != CLOSE`）；CLOSE 减仓意图与保护单继续。实现：`cancel_open_pending_for_account` | 风险敞口 |
| Q3 | DRAINING 实例是否计入 `max_live_instances` 配额？ | 不计入（不能开新仓），但计入总资源与展示 | 配额/UI |
| Q4 | retained 最长存活策略：永久保留直到敞口清零，还是 N 天后强告警/阻断新切换？ | 不自动关闭；按天告警；容量不足时阻断新切换 | 运维 |
| Q5 | 回切旧账号时 DRAINING 实例是否自动恢复 RUNNING？ | 不自动（避免自动开仓），用户手动启动 | 交互 |
| Q6 | md 会话上限默认值（4）与超限时是「阻断切换」还是「允许切换但新账号行情不可用」？ | **已裁决/已实现（2026-11-14）**：阻断切换（fail-closed）。预检 `blocked_reason=MD_CAPACITY/UNKNOWN`；`activate` 服务端复核超限 409、判定失败 422 | 容量 |
| Q7 | 账号删除时仍有持仓/保护单：是否阻断删除？当前不阻断 | 建议阻断（fail-closed），另立需求 | 安全 |
| Q8 | `strategy_instances.status` 是否加 DB check 约束（含 DRAINING）？ | 本期不加（零迁移），仅应用层常量 | 迁移 |

---

## 17. 风险

1. **CTP 前置连接数/流控**：多账号并行 md/td 会话可能触及 SimNow/柜台限制；需在 W-MA-F 实测并保留容量上限。
2. **DRAINING 语义扩散**：所有使用 `ACTIVE_STATUSES` 的查询（配额、巡检、UI、PENDING 维护）都需逐处审查，漏一处即出现「实例仍活动但不再开仓」的误判（列入 reviewer 检查表）。
3. **最终一致窗口**：切换后 5s（trade）/15s（md）内新账号可能尚无会话，OPEN 被拒；前端必须提示，避免用户误判故障。
4. **回滚兼容**：旧版本不识别 DRAINING；回滚前需状态收敛，写入运维清单。
5. **retained 长期累积**：若用户长期不处理旧账号敞口，会话与行情订阅持续占用资源；以告警 + 容量阻断兜底，不做静默释放。
6. **判定成本**：API 实时计算四类来源可能增加查询；使用 2s 缓存 + 失败保守，避免打爆 DB。

---

## 18. 与既有永久口径的关系

- 本设计**不改变** `inventory §8.8` 的分源/键/`quote_unavailable` 口径，只把「单账号行情会话」限制升级为多会话（§8.8 第 9 条需在闭环后更新）。
- 本设计**不改变** `inventory §8.9` 的 `ctp_session_profile` 语义（窗口同时门控行情与交易），多会话下按各自 profile 独立门控。
- 本设计**修改** product.md「受控切换：停实例（取消 PENDING）」中的旧账号敞口处理，需在实现前由主 agent/用户确认（§16-Q1）。
