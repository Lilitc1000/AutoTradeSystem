# B-02 P2：LIVE/SIM resting LIMIT 持久化与生命周期 ADR

- 日期：2026-12-19
- 状态：**P2a（持久化 + 恢复基础）与 P2b（LIVE/SIM 接线）已落地**；P2c 已补事件时间线展示，其余收尾（独立报告/API/UI/soak）待做。LIVE/SIM 现可创建/提交/追踪 resting LIMIT。
- 前置：`docs/research/archive/structural-completions-plan.md` §4 B-02、B-02 P1 CODE 回测描述。

## 决策

**扩展现有 `strategy_order_intents`，不新建 `strategy_resting_orders`。**

理由：

- `strategy_live_store.py` 的 ownership 占位只认活动 `StrategyOrderIntent`；新表会在 flush 时被错误释放占位。
- `LiveIntentBook.active_open`、`strategy_order_intents` 的部分活动唯一索引、`persist_intents`、`strategy_live_recovery.py`、outbox attach / cancel 都以该表为中心；新表需要双写并改所有拦截点，风险更高。
- 旧行默认 `order_kind='NEXT_OPEN'`，普通 next_open 行为不变；resting 行共用现有状态/ownership/成交/保护单/恢复机制。

## Schema（P2a 已落地）

`strategy_order_intents` 新增列（迁移 `b1c2d3e4f5a6`，`down_revision=a0b1c2d3e4f5`）：

| 列 | 类型 | 语义 |
|---|---|---|
| `order_kind` | VARCHAR(16) NOT NULL DEFAULT `'NEXT_OPEN'` | `NEXT_OPEN` / `RESTING_LIMIT` |
| `limit_price` | NUMERIC(20,8) NULL | 用户真实限价（不复权；>0） |
| `ttl_bars` | INTEGER NULL | 有效执行 bar 数（>0） |
| `ttl_remaining` | INTEGER NULL | 剩余执行 bar 数（>=0；重启后继续扣） |
| `client_order_id` | VARCHAR(32) NULL | 策略侧撤单 ID；`(instance_id, client_order_id)` 部分唯一 |
| `cancel_requested_at` | TIMESTAMPTZ NULL | 已写撤单 outbox 的时间；重复撤单幂等依据 |

约束：

- `ck_strategy_intents_order_kind`；
- `ck_strategy_intents_limit_price`、`ck_strategy_intents_ttl_bounds`；
- `ck_strategy_intents_resting_fields`：`RESTING_LIMIT` 必须 `action='OPEN'` 且 limit_price/ttl_bars/ttl_remaining/client_order_id 非空；
- `uq_strategy_intents_client_order_id`：同一实例 client id 不可复用；
- 活动唯一索引沿用 `(instance_id, symbol, action, COALESCE(account_id,-1)) WHERE status IN ('PENDING','EXECUTING','UNKNOWN')`，resting 与普通 OPEN 共用“同品种仅一个活动 OPEN”的限制。

状态沿用：`PENDING`（未提交）/ `EXECUTING`（已挂或部分成交）/ 终态 `EXECUTED`/`CANCELLED`/`REJECTED`；TTL 到期、主动撤单、换月/DRAINING 撤单最终均落 `CANCELLED` + `cancel_reason` 区分。**不对已挂单调用 `cancel_execution` 伪造终态**；必须写 CANCEL outbox 并等 `trade.order.status` 终态/迟到成交。

降级：存在 RESTING_LIMIT 或新增列非空数据时 fail-closed 拒绝 downgrade；数据清理后可降级并再次 upgrade。

## 生命周期（P2b 实施契约）

1. **创建**：`_handle_requests` 接受 `OPEN_LIMIT`；按 `limit_price` 与保护价做 sizing/保护价校验（保护价相对 limit price 优于方向）；创建 `LiveIntent(order_kind='RESTING_LIMIT', ...)`，`execution_open_ts` 仍是下一执行 bar，初始 `PENDING`；`ttl_remaining=ttl_bars`。同事务占 ownership/写 intent/outbox（与 next_open 相同的“先落库后发单”原则）。提交前不占真实持仓归属成交，也不得提前发单。
2. **提交**：在 `execution_window`/`executable` 提交首个执行 bar：`build_order_payload` 对 resting 使用 intent 的 `limit_price`（不是 bar.open / CTP 追价），`PriceType.LIMIT`、`signal_id=intent.intent_id`；状态转 `EXECUTING` 并 attach order。提交当 bar 不扣 TTL。
3. **TTL**：之后每根执行 bar 对活动 resting 扣 1；`ttl_bars=1` 至少保留一根完整执行 bar 可成交，收盘仍未成 → 写 CANCEL outbox；`ttl_remaining` 随 intent 持久化，重启继续。
4. **撤单**：`ctx.cancel_order(client_id)` 查本实例 resting：未提交→CANCELLED（无 outbox）；已提交→设置 `cancel_requested_at`、写 CANCEL outbox；重复调用幂等；找不到/终态→log+事件，不触碰别的订单。撤单后保持 `EXECUTING`/UNKNOWN 直到订单终态，迟到成交仍回填。
5. **成交**：沿用 `trade.fill`/`trade.order.status` → `LiveIntentBook.apply_order_fill/apply_order_terminal` → ownership → `FillWriter` 保护单（B-01 缩量规则继续适用）；部分成交后保护单数量按剩余/成交口径重建。
6. **换月/DRAINING**：在既有 `strategy_live_code_gate.py` / DRAINING 取消钩子中，对活动 resting 写 CANCEL outbox；新合约 bar 不撮合旧合约挂单；旧 ownership/挂单按既有 roll 规则收敛。
7. **重启恢复**：PENDING → `CANCELLED/RESTART_DROPPED`（不复活）；EXECUTING/UNKNOWN → `decide_intent_recovery` 按订单投影：全部终态且足额→EXECUTED，全部拒单→REJECTED，部分成交后终态→CANCELLED，仍有活动单/缺投影→UNKNOWN + CANCEL outbox；已成交按 `_recover_ownership_delta` 重建 ownership。LIVE 恢复期只减仓，不重启挂单。
8. **观测**：`ctx.orders` 纳入 resting（`order_kind`/`limit_price`/`ttl_remaining`）；报告/事件记录 `RESTING_SUBMITTED`、`RESTING_CANCELLED`、`RESTING_EXPIRED`、`RESTING_FILLED`、`RESTING_REJECTED`。P1 回测的 `config["resting"]` 继续保留，LIVE 报告另补。

## 切片与验收

### P2a（已落地）

- `LiveIntent` 增加 resting 字段；`persist_intents` 插入/活动态更新/终态冻住；迁移 + 模型 + CHECK/唯一索引。
- 恢复：现有 `decide_intent_recovery`/`recover_instance_intents` 路径对 resting 生效（PENDING 不复活、活动单 CANCEL outbox、ownership 重建）；新增测试锁定。
- 验收：迁移 upgrade/downgrade fail-closed、resting 字段持久化/更新/终态冻结、client id 唯一、PENDING/EXECUTING 恢复、既有 live/SIM 拒绝与回归不变。

### P2b（已落地）

- `_handle_requests`：接受 `OPEN_LIMIT`；`_resolve_open_quantity` 以 `limit_price` 作为保护价/风险 sizing 基准；`client_order_id` 实例内唯一校验；`CANCEL_ORDER` 按 client id 查 resting（PENDING 直接 CANCELLED，无 outbox；已挂/UNKNOWN 只写 `cancel_requested_at`）。
- `LiveIntentBook`：resting intent_key 含 client id（幂等/隔离）；`execution_window`/`executable` 仅首个执行 bar 提交；`INTENT_EXECUTING` 事件与报单 payload 使用用户 `limit_price`（`_publish_live_intents` 覆盖全局 bar.open/CTP 价）；`tick_resting` 在每根执行 bar 开始扣 TTL（首次提交当 bar 不扣），**EXECUTING 与 Ack 超时后的 UNKNOWN 都继续扣**，归零只写 `cancel_requested_at` + `RESTING_EXPIRED`，保持 EXECUTING/UNKNOWN 等订单回报。
- 父进程：`_process_bar` 在执行窗口前 tick，按需 flush（flush 判定含 ttl_remaining/cancel_requested_at/order_ids，避免换月只改 cancel 请求时漏落库）；`_apply_resting_cancels` 对 `cancel_requested_at` 的已挂单调用 `enqueue_cancel`（幂等）；`orders` 行未就绪/已终态时保持活动，**除下一根 bar 外，5s 监控循环也会周期性重试**，不伪造终态；DRAINING/换月进入时对活动 resting 写撤单请求。`ctx.orders`（CODE LIVE/SIM）返回 `action=OPEN_LIMIT`、status、limit/ttl/client/order_id。
- 验收重点：用户限价而非 bar.open；TTL=1 保留一个完整执行 bar 后在下一执行 bar 开始前撤；提交前/后/重复撤单；部分成交/迟到成交/保护单/ownership 沿用既有回报链路；换月/DRAINING；重启不复活；缺 orders 行/outbox 失败/拒单竞态；普通 next_open/CLOSE/roll 全回归。
- 已知边界：TQ 回退 bar 且本账号 CTP 报价不可用时，仍按既有 OPEN fail-closed 规则取消本轮 OPEN（含 resting）；新事件仅新增 `RESTING_CANCEL_REQUESTED`/`RESTING_EXPIRED`，其余沿用 `INTENT_*`；LIVE 报告/API/UI 的 resting 展示与 30s 对账复核在 P2c。

### P2c（收尾，部分落地）

- **已落地**：前端 `instance_monitor` 事件时间线支持 `INTENT_EXECUTING`、`RESTING_CANCEL_REQUESTED`、`RESTING_EXPIRED` 的中文标签/订单分类/筛选与摘要（挂单 client id、限价、TTL、剩余、order_ids）；后端新增只读 `GET /api/strategies/instances/{instance_id}/resting-orders`（可选 `symbol`），返回当前活动（PENDING/EXECUTING/UNKNOWN）resting 的 limit/ttl/remaining/client/order_ids/cancel_requested_at 等字段，按创建倒序、只读 DB 权威表、owner/admin 鉴权与实例归属校验；`InstanceStatePanel` 新增“活动限价挂单”区块（随状态刷新/5s 轮询自动拉取，展示合约/方向/限价/TTL 剩余/状态/挂单号/订单号/撤单请求中）。
- **待做**：LIVE 报告耗时/成交归因与 soak；对账复核沿用既有 5s 监控/恢复链，无独立 30s resting 作业。
