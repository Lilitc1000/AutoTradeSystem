# 交易指令可靠投递（DB Outbox）设计页

> 状态：设计草案，待主控/用户确认后派发实现。
> 范围：交易指令（下单）可靠投递；不替换行情总线，不重写订单状态机。
> 事实基线：2026-11-22 代码；本文所有“现状”均有代码路径支撑。
> **O2/O4 增补（2026-11-23）**：策略单 outbox、撤单 outbox、`client_request_id`、旧 CLOSE 处置、
> 例外边界与旧代码删除，见 §21–§33；§1–§20 为已落地的 O1 基线，增补章节不修改其结论，
> 仅对 §3 的 INV-O2 做显式收窄（见 §23.2.4）。

## 1. 背景与目标（一句话）

让“不能丢的交易指令”在产生时与业务审计/信号/意图在同一 DB 事务持久化，再由可重试投递器送达 `trade.order`，trade_gateway 以 DB 回执确认受理；Redis 不可用只影响时延，不影响指令最终送达与幂等。

**结论**：采用 PostgreSQL `order_outbox` + trade_gateway 内投递协程 + 现有 `orders.idempotency_key` 原子占位作为最终防重闸；ACK 写在“出口已占位并接管”时，不等待成交。

## 2. 现状事实（代码证据）

| 环节 | 现状 | 证据 |
|---|---|---|
| 手动下单 | 先独立事务写 `audit_log`，再逐腿 `PUBLISH trade.order`；无 outbox、无 ack/重试 | `trading/router/manual_order.py::place_manual_order` |
| 策略下单 | `_flush_live` 先把 intent/events/ownership 落库，调用方再 `publish_order_command`；publish 失败无补偿 | `processes/strategy_core.py::_flush_live`、`_run_live_instance` |
| 总线 | Redis Pub/Sub，仅在线订阅者可见 | `trading/infrastructure/messaging/bus.py` |
| 消费 | `trade_gateway` 订阅 `trade.order`，做权限/行情/R-10/幂等占位/执行 | `processes/trade_gateway.py::_consume_orders` |
| 幂等 | `orders.idempotency_key` 唯一；出口先 `claim_order_idempotency` 占位，重复返回 False 并抑制 | `trading/application/order_projection.py` |
| 持久化 | dev Redis 显式关闭持久化（`--appendonly no --save ""`） | `.devcontainer/docker-compose.devcontainer.yml` |
| 既有可靠先例 | F-10 人工平仓任务：DB 任务/legs/attempts + 租约 + 重试预算 + 幂等占位 | `manual_close_tasks/legs/attempts`、`manual_close_runner.py` |

**关键缺口**：
1. producer 的业务记录与“投递意图”不是同一事务（手动 audit 与 outbox 缺失；策略 intent 与 publish 分离）。
2. Redis 无收件箱/ack/离线补发；gateway 重启窗口内的消息永久丢失。
3. 现有重复抑制只回答“同一个 key 已存在”，不回答“上次是否已真正下发”；ack 缺失时无法区分“已受理”与“未送达”。

## 3. 不变量（INV-O）

逐条可检验；实现与 reviewer 按编号核对。

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-O1 | producer 的业务记录（`audit_log` 或 `strategy_order_intents`）与 `order_outbox` 行必须同一 DB 事务提交；任一失败全回滚。 | 注入 outbox 插入失败，断言 audit/intent 不存在、API 5xx、无 publish。 |
| INV-O2 | 每条 outbox 行 `idempotency_key` 唯一，且等于 `orders.idempotency_key`；重试/重放复用同一行同一 key，不生成新 key。 | 重复投递/重放后 `SELECT count(*) FROM orders WHERE idempotency_key=...` = 1。 |
| INV-O3 | `PENDING/CLAIMED/PUBLISHED` 行永不删除；只有终态且超过保留期才可清理。 | 清理 SQL 的 WHERE 只匹配终态；前后计数对比。 |
| INV-O4 | `ACKED` 只能在“出口已占位并接管”或“订单已存在且已下发”时写；不得在成交时写，不得在未占位时写。 | ack 路径单测：orders 行存在且状态符合；未占位不产生 ACKED。 |
| INV-O5 | 出口前业务拒绝 → `REJECTED` 终态，不再重发；基础设施/暂态失败 → 不得写终态，必须退避重试或最终 `DEAD`。 | 按 §8 错误码映射注入，断言状态与重发次数。 |
| INV-O6 | 过期指令绝不执行；dispatcher 与 gateway 双重检查 `expires_at`。 | 过期注入：publish 未被调用 / orders 无行 / 状态 EXPIRED。 |
| INV-O7 | `payload.account_id` 必须等于行 `account_id`；gateway 权限校验再次验证 owner/实例绑定账号；不一致 → 拒绝/DEAD。 | 篡改 payload account_id，断言不执行且告警。 |
| INV-O8 | 多腿每腿独立行、独立幂等键；批次不保证原子；已 ACKED 腿不因其他腿失败而重发。 | 两腿一成一败：ACKED 行不再 publish，失败腿独立重试/DEAD。 |
| INV-O9 | 不改变现有风控前置/fail-closed 顺序；outbox 不绕过权限、行情门、R-10、对账、幂等占位。 | 开关关闭时行为与现状一致；代码审查执行顺序。 |
| INV-O10 | 不启用 LIVE；不改变 `live_enabled`/环境判定/账号隔离口径。 | LIVE 用例保持拒绝；配置未新增 LIVE 开关。 |
| INV-O11 | Redis 不可用不影响 producer 入队；DB 不可用则 fail-closed，不下单。 | 停 Redis：outbox 行仍写入；停 DB：API 5xx 且无 outbox。 |
| INV-O12 | 状态迁移只能由定义写者执行：dispatcher 写 PENDING/CLAIMED/PUBLISHED/EXPIRED/DEAD；gateway 只写 ACKED/REJECTED；producer 只写 PENDING（及 PENDING→CANCELLED）。 | 条件 UPDATE 的 WHERE 子句 + 单测。 |
| INV-O13 | 同一 `outbox_id` 的重复投递最多产生一个 `orders` 行（或一个已下发订单）。 | 同一消息重复 N 次，orders count=1。 |
| INV-O14 | outbox 行保留 `account_id`；dispatcher 不跨账号合并/转发；账号删除后行保留为 DEAD，不静默删。 | 删除账号 → 行 DEAD + audit；payload 账号不匹配 → 拒绝。 |
| INV-O15 | 所有时间比较用 timestamptz/同一时区；禁止自行 +8；写入沿用项目 `_db_ts` 口径。 | 代码审查 + 时区测试（naive 本地/aware UTC）。 |

## 4. 数据模型（DDL 草案，不是 migration）

表名 `order_outbox`（与 `orders`/`audit_log` 同库；不建 FK 到 `orders`，因为 outbox 先于订单占位行存在）。

### 4.1 字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | BIGSERIAL PK | 内部排序 |
| `outbox_id` | VARCHAR(36) NOT NULL | 对外命令 ID（UUID），随 payload 发送 |
| `batch_id` | VARCHAR(36) NULL | 多腿批次；单腿为 NULL |
| `leg_no` | SMALLINT NOT NULL DEFAULT 0 | 腿序号（0 起） |
| `leg_count` | SMALLINT NOT NULL DEFAULT 1 | 批次腿数；单腿 1 |
| `source` | VARCHAR(16) NOT NULL | `MANUAL` / `STRATEGY`（预留 `ROLL`/`MANUAL_CLOSE`） |
| `account_id` | INTEGER NULL | FK `trade_accounts(id) ON DELETE SET NULL`；producer 必须写非空 |
| `instance_id` | VARCHAR(64) NOT NULL | `manual` 或策略实例 |
| `signal_id` | VARCHAR(32) NULL | 与 `orders.signal_id` 同口径，仅追溯 |
| `idempotency_key` | VARCHAR(64) NOT NULL UNIQUE | 与 `orders.idempotency_key` 同值 |
| `order_id` | VARCHAR(64) NOT NULL | `f"{instance_id}-{idempotency_key}"`，与占位公式一致 |
| `contract` / `symbol` | VARCHAR(32) NOT NULL | 冗余观测字段，payload 为权威 |
| `direction` / `offset` | VARCHAR(8)/VARCHAR(16) NOT NULL | 冗余观测 |
| `quantity` | NUMERIC(20,4) NOT NULL | 冗余观测；>0 |
| `payload` | JSONB NOT NULL | `command_to_payload` 结构 + outbox 元字段 |
| `payload_version` | SMALLINT NOT NULL DEFAULT 1 | 协议版本 |
| `status` | VARCHAR(16) NOT NULL DEFAULT 'PENDING' | 见 §5 |
| `attempt_count` | INTEGER NOT NULL DEFAULT 0 | 发布/接管尝试次数 |
| `next_attempt_at` | TIMESTAMPTZ NOT NULL DEFAULT now() | 退避调度 |
| `expires_at` | TIMESTAMPTZ NOT NULL | 指令有效期；过期绝不执行 |
| `lease_owner` | VARCHAR(64) NULL | dispatcher 实例标识 |
| `lease_expires_at` | TIMESTAMPTZ NULL | 抢占租约；崩溃后自动过期 |
| `last_published_at` | TIMESTAMPTZ NULL | 最近一次 publish 成功时间 |
| `last_ack_at` | TIMESTAMPTZ NULL | 回执时间 |
| `terminal_at` | TIMESTAMPTZ NULL | 任一终态时间（清理用） |
| `result_code` | VARCHAR(64) NULL | `EXECUTED`/`DUPLICATE_SUPPRESSED`/`R10_*`/`PERMISSION_*`/`ORDER_EXPIRED` 等 |
| `last_error` | TEXT NULL | 最近错误（脱敏，不含凭据） |
| `created_at` / `updated_at` | TIMESTAMPTZ NOT NULL | 沿用 `utc_now`/`_db_ts` 口径 |

### 4.2 约束与索引（草案）

```sql
CREATE TABLE order_outbox (
    id BIGSERIAL PRIMARY KEY,
    outbox_id VARCHAR(36) NOT NULL,
    batch_id VARCHAR(36),
    leg_no SMALLINT NOT NULL DEFAULT 0,
    leg_count SMALLINT NOT NULL DEFAULT 1,
    source VARCHAR(16) NOT NULL,
    account_id INTEGER REFERENCES trade_accounts(id) ON DELETE SET NULL,
    instance_id VARCHAR(64) NOT NULL,
    signal_id VARCHAR(32),
    idempotency_key VARCHAR(64) NOT NULL,
    order_id VARCHAR(64) NOT NULL,
    contract VARCHAR(32) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    direction VARCHAR(8) NOT NULL,
    offset VARCHAR(16) NOT NULL,
    quantity NUMERIC(20,4) NOT NULL,
    payload JSONB NOT NULL,
    payload_version SMALLINT NOT NULL DEFAULT 1,
    status VARCHAR(16) NOT NULL DEFAULT 'PENDING',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    lease_owner VARCHAR(64),
    lease_expires_at TIMESTAMPTZ,
    last_published_at TIMESTAMPTZ,
    last_ack_at TIMESTAMPTZ,
    terminal_at TIMESTAMPTZ,
    result_code VARCHAR(64),
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_order_outbox_id UNIQUE (outbox_id),
    CONSTRAINT uq_order_outbox_idem UNIQUE (idempotency_key),
    CONSTRAINT ck_order_outbox_status CHECK (
        status IN ('PENDING','CLAIMED','PUBLISHED','ACKED','REJECTED','EXPIRED','CANCELLED','DEAD')
    ),
    CONSTRAINT ck_order_outbox_source CHECK (
        source IN ('MANUAL','STRATEGY','ROLL','MANUAL_CLOSE')
    ),
    CONSTRAINT ck_order_outbox_qty CHECK (quantity > 0),
    CONSTRAINT ck_order_outbox_attempt CHECK (attempt_count >= 0),
    CONSTRAINT ck_order_outbox_leg CHECK (leg_no >= 0 AND leg_count >= 1 AND leg_no < leg_count),
    CONSTRAINT ck_order_outbox_account CHECK (account_id IS NULL OR account_id > 0)
);

CREATE INDEX ix_order_outbox_dispatch ON order_outbox (status, next_attempt_at)
    WHERE status IN ('PENDING','PUBLISHED','CLAIMED');
CREATE INDEX ix_order_outbox_ack_wait ON order_outbox (last_published_at)
    WHERE status = 'PUBLISHED';
CREATE INDEX ix_order_outbox_account_status ON order_outbox (account_id, status, created_at);
CREATE INDEX ix_order_outbox_batch ON order_outbox (batch_id, leg_no)
    WHERE batch_id IS NOT NULL;
CREATE INDEX ix_order_outbox_source_status ON order_outbox (source, status, created_at);
CREATE INDEX ix_order_outbox_expires ON order_outbox (expires_at)
    WHERE status IN ('PENDING','PUBLISHED','CLAIMED');
```

### 4.3 payload 结构（草案）

在现有 `command_to_payload` 基础上新增 outbox 元字段；旧 gateway 忽略未知字段，滚动升级安全。

```json
{
  "outbox_id": "uuid",
  "batch_id": "uuid-or-null",
  "leg_no": 0,
  "leg_count": 1,
  "source": "MANUAL",
  "expires_at": "2026-11-22T10:05:00+08:00",
  "instance_id": "manual",
  "contract": "rb2701",
  "symbol": "rb",
  "direction": "LONG",
  "offset": "OPEN",
  "quantity": "1",
  "price_type": "LIMIT",
  "limit_price": "3500",
  "signal_id": "manual-xxxxxxxx",
  "idempotency_key": "24-hex",
  "account_id": 318,
  "stop_loss_price": null,
  "take_profit_price": null,
  "trailing_mode": "NONE",
  "trail_distance": null,
  "round_id": null
}
```

### 4.4 与 `Order`/`signal_id` 的关系

- `order_outbox` 是“投递意图/信封”，`orders` 是“出口受理后的订单账本”；1:1 由 `idempotency_key` 关联，不设 FK。
- `order_id` 公式必须与 `orders` 占位/提交一致：`f"{instance_id}-{idempotency_key}"`（`order_projection.command_reservation_record`）。
- `signal_id` 只用于追溯，不唯一；同一 signal 多腿靠 `offset` 进入幂等键，天然多行。
- 不在 `orders` 上新增列；如后续需要“来源”观测，可加可空 `dispatch_source`，不属首批。

## 5. 状态机

### 5.1 状态与迁移

| 当前 | 事件 | 新状态 | 写者 | 条件 |
|---|---|---|---|---|
| — | producer 同事务插入 | `PENDING` | producer | 业务行提交成功 |
| PENDING | dispatcher 抢占 | `CLAIMED` | dispatcher | `FOR UPDATE SKIP LOCKED` + lease |
| CLAIMED | publish 成功 | `PUBLISHED` | dispatcher | Redis publish 返回 |
| CLAIMED | publish 异常 | `PENDING` | dispatcher | attempt+1；`next_attempt_at` 退避；释放 lease |
| CLAIMED | 进程崩溃 | `PENDING` | dispatcher | `lease_expires_at < now()` 后被重新抢占 |
| PUBLISHED | gateway 受理 | `ACKED` | gateway | 占位成功并接管，或订单已存在且已下发 |
| PUBLISHED | gateway 出口前拒绝 | `REJECTED` | gateway | 权限/账号/参数/锁仓/可平不足/R-10 等 |
| PUBLISHED | ack 超时 | `PENDING` | dispatcher | `last_published_at + ack_timeout < now()`；attempt+1 |
| PENDING/PUBLISHED/CLAIMED | 超过 `expires_at` | `EXPIRED` | dispatcher | 不投递/不再重发 |
| PENDING/PUBLISHED | 重试耗尽/毒 payload/孤儿占位 | `DEAD` | dispatcher | attempt 达上限或不可重试错误 |
| PENDING/PUBLISHED | 上层撤销 | `CANCELLED` | producer/dispatcher | 策略停止/DRAINING/用户撤销 |
| 任意终态 | 保留期到 | 删除 | maintenance | `terminal_at < now() - retention`；非终态永不删 |

### 5.2 ACK 时机（关键决策）

**`ACKED` = 出口已受理并接管，不等待成交。**

- 采纳：gateway 完成 `claim_order_idempotency`（占位/账本行已存在）且已进入 `executor.execute`；或判定该幂等键对应订单已下发（`order_ref` 非空 / `status IN SUBMITTED/PARTIAL/FILLED/CANCELLED/REJECTED`）。
- 不采纳“成交时 ACK”：部分成交、挂单、撤单、长期未成交永远不满足；会导致 outbox 反复重发并诱发重复报单。
- 柜台拒单（已下发，CTP `REJECTED`）：outbox 仍 `ACKED` + `result_code=BROKER_REJECTED`；订单状态机是拒单权威。`REJECTED` 只表示“出口前未受理/未下发”。
- 执行异常：
  - `has_submitted=True`（已交柜台）→ `ACKED` + `EXECUTION_ERROR_SUBMITTED`，由订单投影/对账接管。
  - 占位成功但未下发（`has_submitted=False`）→ 现有 `reject_order_reservation` 置订单 REJECTED，outbox 写 `REJECTED`，**不重发**（防止双报）。
  - 占位前基础设施异常（DB/Redis/CTP 未就绪/对账未过）→ 不写终态，保持 `PUBLISHED`/退回 `PENDING`，退避重发。
- ack 写失败：保持 `PUBLISHED`；重发后先查 outbox 与 orders，幂等回执，不重复执行。

## 6. 投递器（dispatcher）

### 6.1 位置与实例

**推荐：trade_gateway 内新增独立协程 `outbox_dispatch_loop`**，与 `_consume_orders` 并行，在 `TradeGateway._run()` 启动。

理由：
- trade_gateway 是唯一交易出口，投递与消费同生命周期，避免“消费者离线时投递器空转/制造无效 publish”。
- 不新增进程/部署拓扑（符合本批约束）；gateway 重启后立即补发，outbox 是源。
- 仍用 `FOR UPDATE SKIP LOCKED` + lease，为未来多实例/蓝绿保留正确性；当前 gateway 单实例。

不推荐 api_dashboard 承担发布：会让 API 成为交易指令生产者（职责膨胀），且需额外“gateway 心跳在线”门控；若未来必须，需单独设计。

### 6.2 抢占（草案）

```sql
WITH picked AS (
  SELECT id FROM order_outbox
  WHERE status = 'PENDING'
    AND next_attempt_at <= now()
    AND (lease_expires_at IS NULL OR lease_expires_at < now())
  ORDER BY next_attempt_at, id
  FOR UPDATE SKIP LOCKED
  LIMIT $1
)
UPDATE order_outbox o
SET status = 'CLAIMED',
    lease_owner = $2,
    lease_expires_at = now() + ($3 || ' seconds')::interval,
    attempt_count = o.attempt_count + 1,
    updated_at = now()
FROM picked p
WHERE o.id = p.id
RETURNING o.*;
```

流程：
1. 事务内抢占 → commit（不跨网络持锁）。
2. `bus.publish_order_command(payload)`。
3. 成功 → 条件 UPDATE `status='PUBLISHED', last_published_at=now(), lease=NULL`；失败 → 条件 UPDATE `status='PENDING', next_attempt_at=now()+backoff, last_error_code='REDIS_UNAVAILABLE'`。
4. 若第 3 步写失败：行停在 `CLAIMED`，lease 过期后重发；重复投递由 gateway 幂等处理（INV-O13）。

### 6.3 退避、超时、上限

- 轮询间隔：`OUTBOX_POLL_SECONDS` 默认 1s；每批 `OUTBOX_BATCH_SIZE` 默认 20。
- 退避：`min(30s, 1s * 2^(attempt-1))` + 小 jitter；SQL 内用 `now()` 计算。
- ack 超时：`OUTBOX_ACK_TIMEOUT_SECONDS` 默认 30s（必须大于执行器最坏耗时：MARKET 追单最多 4 轮 ×（3s 等待 + 2s 撤单确认）≈ 20s）；`PUBLISHED` 超时先查 `orders` 再决定收敛/重发（见 §7.2）。
- 最大尝试：`OUTBOX_MAX_ATTEMPTS` 默认 20；或 `OUTBOX_MAX_AGE_SECONDS` 默认 300s（交易日）→ `DEAD`。
- 过期优先：`expires_at <= now()` → `EXPIRED`，先于本轮投递。
- 毒 payload（JSON 解析失败/缺 `outbox_id`/版本不支持）→ `DEAD` + P0，不重试。

### 6.4 dead-letter 与手工重放

- `DEAD` 不自动重试；只读查询 + 告警（P0/P1 见 §10）。
- 手工重放（O3）：admin 端点/脚本，条件 `status='DEAD'` → `PENDING`，`attempt_count=0`，`next_attempt_at=now()`；若 `expires_at` 已过，必须 `force=true` 二次确认并写 audit；不允许重放 `ACKED/REJECTED/EXPIRED/CANCELLED`。
- 账号删除导致的 `account_id IS NULL`：不允许重放，转人工 `CANCELLED`。

## 7. 消费端（trade_gateway）

### 7.1 识别与幂等

- `_payload_to_command` 保持现状；新增薄信封解析 `outbox_id/batch_id/leg_no/expires_at/source`。
- 无 `outbox_id` 的旧消息：完全走现有逻辑（兼容滚动升级/回滚）。
- 有 `outbox_id`：
  1. 读取 outbox 行；不存在 → P0 日志，丢弃（不猜）。
  2. 行已是终态（`ACKED/REJECTED/EXPIRED/CANCELLED/DEAD`）→ 重新发 `trade.order.status` 回执（不执行），`result_code` 原样。
  3. 校验 `payload.account_id == row.account_id`；不一致 → `REJECTED(ACCOUNT_MISMATCH)` + P0。
  4. `now() > expires_at` → `REJECTED(ORDER_EXPIRED)`，不执行。
  5. 走现有权限、行情门、R-10、对账 `allowed`、`claim_order_idempotency`。
  6. 执行；按 §5.2 写 `ACKED/REJECTED/暂态不写`。

### 7.2 重复与 ack 丢失

- 占位成功：正常执行；执行结果按 §5.2 写 outbox。
- 占位失败（`claim_order_idempotency=False`）：
  - 查 `orders`：已下发/已终态 → `ACKED(DUPLICATE_SUPPRESSED)`，不重复报单。
  - 仍是占位行（`status=PENDING AND order_ref IS NULL AND reject_reason='idempotency_reservation'`）→ 首批 `DEAD(RESERVATION_ORPHAN)` + P0，人工处理；**不自动接管**，优先避免双报。后续批可评估自动接管。
- ack 写失败：保持 `PUBLISHED`；重发后重复上述判定，最终 ACKED；orders 不新增行。
- dispatcher 的 ack 超时回退（S2）：仅凭 `last_published_at` 不得重发——先按同一
  `idempotency_key` 查 `orders`：已下发（有 OrderRef）/已终态 → 收敛
  `ACKED(DUPLICATE_SUPPRESSED)`；仍是占位行且未超过 `OUTBOX_MAX_AGE_SECONDS` →
  跳过本轮（执行器可能仍在追单）；占位超过最大年龄或无订单行 → 才按 §6.3 退避/DEAD。
- 回执（`trade.order.status`）发布失败：不影响 outbox/orders；前端由查询接口补偿。

### 7.3 出口未就绪的分类

现有 `_consume_orders` 在 CTP 未连接/账号未激活/对账未过时直接发 ERROR 并丢弃。outbox 分支必须区分：

| 条件 | 分类 | 行为 |
|---|---|---|
| `REDIS_UNAVAILABLE` / DB 查询异常 / 幂等存储异常 | 基础设施暂态 | 不写 outbox 终态；保持 `PUBLISHED`，退避重发 |
| 账号未激活/CTP 未连接/对账未通过/`resync` 未完成 | 出口暂态 | 同上；不占位、不写 orders 终态 |
| 执行行情 `QUOTE_UNAVAILABLE` | 有时间窗的暂态 | 在 `expires_at` 内退避重试；到期转 `REJECTED(QUOTE_UNAVAILABLE)`；不无限重试 |
| 权限撤销/用户禁用/账号停用/绑定账号不一致 | 业务终态 | `REJECTED`；现有 risk/audit 保留 |
| R-10 超限/数据不可用 | 业务终态（按现有口径） | `REJECTED`；不占位；现有 risk/audit 保留 |
| 参数非法/合约不存在/锁仓/可平不足 | 业务终态 | `REJECTED` |
| CTP 柜台拒单 | 已受理 | `ACKED(BROKER_REJECTED)`；订单状态机权威 |

> 注：`QUOTE_UNAVAILABLE` 从“立即丢弃”改为“窗口内重试”是对现有行为的收敛，需用户确认（见 §15 Q3）；若不接受，首批按“业务终态”处理并在告警中提示。

## 8. 失败路径矩阵

| # | 场景 | 检测 | 行为 | outbox 状态 | 级别 |
|---|---|---|---|---|---|
| F1 | producer DB 不可用 | 事务异常 | API 5xx；不写 audit/outbox；不下单 | 无行 | P0 日志 |
| F2 | dispatcher DB 不可用 | 扫描/更新异常 | 退避，不发布；积压告警 | 保持不变 | P1 |
| F3 | Redis 不可用（publish） | publish 异常 | attempt+1，退避；不做业务判定 | `PENDING` | P1 |
| F4 | dispatcher 崩溃 | lease 过期 | 重新抢占；已 publish 未 ack 超时重发 | `CLAIMED→PENDING` | P1 |
| F5 | gateway 离线 | `PUBLISHED` 无 ack | 超时重发；到 `expires_at` 转 EXPIRED | `PUBLISHED→PENDING→EXPIRED` | P0（过期） |
| F6 | ack 丢失 | 重复消息 | 查 outbox/orders；已下发 → ACKED，不重复报单 | `ACKED` | P1 |
| F7 | 重复投递 | 同 `outbox_id` | 行终态直接回执；非终态走占位判重 | 不变 | P1 |
| F8 | 毒 payload | 解析/版本失败 | `DEAD`；不重试；保留原 payload | `DEAD` | P0 |
| F9 | 部分腿成功 | 逐行状态 | 已 ACKED 腿不重发；失败腿独立重试/DEAD；批次汇总 `PARTIAL` | 混合 | P1 |
| F10 | 账号停用/权限撤销 | 权限校验 | `REJECTED`；写 risk/audit；不重发 | `REJECTED` | P1 |
| F11 | 对账失败/CTP 未就绪 | `allowed`/Router | 暂态；不写终态；退避 | `PUBLISHED` | P1 |
| F12 | 指令过期 | dispatcher/gateway 检查 | 不投递/不执行；审计 | `EXPIRED`/`REJECTED` | P0 |
| F13 | 占位孤儿（占位成功未下发） | `claim=False` + 占位标记 | `DEAD` + P0；人工接管/重放 | `DEAD` | P0 |
| F14 | 账号删除 | `account_id` NULL | `DEAD`；不静默删；保留审计 | `DEAD` | P0 |
| F15 | 清理任务失败 | 任务异常 | 只告警，不影响投递 | 不变 | P1 |
| F16 | 迁移回滚 | 开关关闭 | 恢复旧直接 publish；未终态行人工处理，不删表 | 保留 | P0（操作） |

**fail-closed 口径**：DB 不可用/权限不明/账号不一致/时间过期一律不执行；禁止“先报单后补记”或“静默降级为空值”。

## 9. 生产端

### 9.1 手动单（首批：OPEN 单腿）

- 在 `place_manual_order` 的现有校验全部通过后，用**一个** `database.session()` 同时写：
  - `AuditLog(action="manual_order", ...)`；
  - 每条腿一行 `OrderOutbox`（首批单腿；多腿同一 `batch_id`，`leg_no` 递增）。
- 删除原有 `bus.publish_order_command` 调用；由 dispatcher 发布。
- 事务提交成功才返回；失败 → 503 `OUTBOX_UNAVAILABLE`（audit 不落、无 publish）。
- API 返回（兼容旧字段，新增语义）：
  - 保留 `accepted=true`；新增 `queued=true`、`outbox_ids`、`batch_id`、`state="QUEUED"`；
  - `note` 改为“已入队，等待交易出口受理；执行结果见 orders / trade.order.status”；
  - 建议 HTTP 200 保持现状（避免前端改动）；若改 202 需 ui 签收。**首批不改状态码**。
- 旧 `offset=CLOSE` 同步分支（`manual_close_async_enabled` 默认关闭）：不纳入首批；保留现状或引导用户走 `/close-tasks`（F-10）。禁止在 outbox 首批重造平仓任务。

### 9.2 手动平仓多腿（既有 F-10，不在首批重写）

- 用户路径 `POST /api/trading/close-tasks` 已是 DB 任务 + legs + attempts + 租约 + 重试预算 + 幂等占位，可靠性语义已满足本设计目标；首批**不接入** outbox，避免两套投递语义。
- 在设计中登记为“永久例外/后续统一项”（O4）：若未来统一，应让 F-10 的 attempt 发布写 outbox，而不是把任务表替换掉。
- 旧 `POST /trading/orders` CLOSE 同步分支若仍启用，属于历史路径；不得在未迁移 F-10 语义时直接接 outbox（多腿顺序/补偿差异）。

### 9.3 策略单（O2）

- `strategy_core._flush_live` 的同一 `database.session()` 内：
  - 现有 `persist_events/persist_intents/persist_symbol_states/persist_ownership/persist_runtime_progress`；
  - 新增：为本次实际落库成功的 intent 逐腿写 `OrderOutbox`（`source=STRATEGY`）。
- `persist_intents` 返回 `skipped_keys`（活动唯一索引冲突）；被跳过的 intent **不写 outbox**，调用方仍按现有逻辑取消。
- payload 生成与 intent 的映射在同一事务内完成；若现有 `_flush_live` 不持有 payload，需要把“payload 列表（含 intent_key）”作为参数传入，事务内写 outbox；不在事务外补写。
- **ownership 事务边界**：`_reserve_ownership_before_publish` 当前独立事务；若 outbox/ intent 事务失败，必须释放本次 ownership 预占（或把预占移入同一事务）。这是 O2 的 reviewer 重点，失败会导致 ownership 泄漏、后续开仓被误判冲突。
- 调用方在 `_flush_live` 成功后不再 `bus.publish_order_command`；由 dispatcher 发布。这样消除“intent 已 EXECUTING 但 publish 失败无补偿”的现状缺口。
- 多腿：每个 `build_order_payload` 一行；`batch_id` 由 `intent_key`（或 signal_id + round_id）派生；`leg_no` 按 plans 顺序；`leg_count` 记录总数。SHFE 平今/平昨两腿共享 batch_id。
- 顺序/并发：outbox 只保证“每腿可靠送达”，不保证腿间成交依赖。换月“平旧→开新”、F-10“先昨后今”继续由现有 `roll_executor`/`manual_close_runner` 串行控制；不预写未来腿。

### 9.4 幂等键

- 手动单每次生成新 `signal_id`（现状），同一 API 请求重试（传输层）复用同一 outbox 行；用户双击仍是两笔，需 `client_request_id`（O4/P1，不在首批）。
- 策略单复用 `OrderCommand.idempotency_key`（`make_idempotency_key`）；同 signal/腿重复写 outbox 时 `ON CONFLICT (idempotency_key) DO NOTHING`，返回既有行，不覆盖状态。
- 若既有行是 `REJECTED/EXPIRED/CANCELLED/DEAD`，producer 重试**不得复活**；只有 dispatcher 手工重放可改。

## 10. 迁移、灰度、回滚

### 10.1 迁移

- 只新增 `order_outbox` 表 + 索引/约束；**不修改** `orders/trades/audit_log/strategy_order_intents`。
- 无数据回填；历史在途 pub/sub 消息不可恢复，记录为已知缺口。建议在低峰、无在途手动单时切换；可选“切换前暂停下单并排空”。
- Alembic：新增 `migrations/versions/<rev>_order_outbox.py`；`down_revision` 必须由实现时 `alembic heads` 确认（当前为单 head 链，禁止猜）；downgrade 在空测试库验证，生产不自动 drop 有数据表。
- 迁移验证：`bash scripts/agent/test.sh mig`；`alembic upgrade head && alembic current`。

### 10.2 灰度开关

统一以 `ORDER_OUTBOX_ENABLED`（默认 false）控制 producer 写 outbox + dispatcher 投递，避免“写 outbox 但无人投递”的中间态。其余：
- `OUTBOX_POLL_SECONDS`、`OUTBOX_BATCH_SIZE`、`OUTBOX_LEASE_SECONDS`、`OUTBOX_ACK_TIMEOUT_SECONDS`、`OUTBOX_MAX_ATTEMPTS`、`OUTBOX_MAX_AGE_SECONDS`、`OUTBOX_RETENTION_DAYS`、`OUTBOX_MANUAL_TTL_SECONDS`（默认 60s）。

上线顺序：
1. 部署迁移 + 代码（开关关；gateway 已支持 `outbox_id`，旧路径不变）。
2. 打开 `ORDER_OUTBOX_ENABLED`（producer 写 outbox + dispatcher 投递；同一变更内移除直接 publish，禁止双发）。
3. 观察积压/ACK/DEAD；O1 只覆盖手动 OPEN。
4. O2 再打开策略单写 outbox（独立开关 `OUTBOX_STRATEGY_ENABLED`，默认 false）。

### 10.3 回滚

- 关闭 `ORDER_OUTBOX_ENABLED`：producer 恢复直接 publish；dispatcher 停止。
- **不删除表**；未终态 outbox 行保留，由人工脚本查询/重放/标记 CANCELLED（写 audit）。回滚窗口内已入队未投递的指令必须人工处理，P0。
- 禁止自动把 `PENDING/PUBLISHED` 当历史忽略（会丢单）；禁止 downgrade 删除非空表。
- gateway 对无 outbox_id 消息的旧路径始终保留，确保滚动升级/回滚可用。

## 11. 可观测与告警

### 11.1 日志

结构化字段：`outbox_id, batch_id, leg_no, idempotency_key, account_id, source, status_from, status_to, attempt, error_code, age_ms`。不打印凭据；payload 中不含凭据（现有协议不含）。

### 11.2 查询接口（O3，最小版可随 O1）

- `GET /api/trading/outbox/summary`（admin）：按状态计数、`oldest_pending_age_seconds`、`max_attempt`、按 source/account 汇总、`dead_count`。
- `GET /api/trading/outbox?status=DEAD&limit=50`（admin）：状态列表；payload 脱敏。
- `GET /api/trading/outbox/{outbox_id}`（owner/admin）：状态、result_code、attempt、时间；不返回完整 payload 给普通用户。
- `/healthz` 增加只读 outbox 摘要（不阻塞健康检查）。

### 11.3 告警分级

| 级别 | 条件 |
|---|---|
| P0 | 新增 `DEAD`；最老 `PENDING` > 300s（交易时段）；`PUBLISHED` 无 ack > 60s 且 gateway 心跳在线；`RESERVATION_ORPHAN`；`ACCOUNT_MISMATCH`；回滚窗口存在非终态行 |
| P1 | `PENDING` > 100；`max_attempt > 5`；`EXPIRED > 0`；Redis publish 失败 > 3/min；清理失败；`last_ack_at` 长期不更新 |
| P2 | 单账号积压、非交易时段轻微积压 |

非交易时段阈值放宽，避免夜间噪声。

### 11.4 保留与清理

- 终态行保留 `OUTBOX_RETENTION_DAYS` 默认 30 天（与审计追溯一致），由 maintenance 批删；`PENDING/CLAIMED/PUBLISHED` 永不清理。
- 清理前写计数日志；失败只 P1，不影响投递。

## 12. 验收矩阵

编号规则：`WO1-xx` / `WO2-xx`；每批可独立执行。命令真相源：`docs/agents/test.md`。

### 12.1 T0（单测，无外部）

| 编号 | 验收内容 | 判定/命令 |
|---|---|---|
| WO1-01 | producer 事务原子性：outbox 插入失败 → audit 不落、API 5xx、无 publish | T0 单测 mock session；断言三件事 |
| WO1-02 | dispatcher `SKIP LOCKED` + lease：两并发只发布一次；lease 过期可重抢 | T0 并发单测；publish 调用次数=1 |
| WO1-03 | 退避/最大重试/DEAD：连续 publish 失败 attempt 递增、`next_attempt_at` 退避、上限 DEAD | T0 单测；断言状态序列 |
| WO1-04 | 过期不投递：`expires_at` 过去 → EXPIRED，publish 未调用 | T0 单测 |
| WO1-05 | ack 幂等：同 outbox_id 重复消息第二次不执行、只回执 | T0 单测；executor 调用次数=1 |
| WO1-06 | 毒 payload → DEAD，不无限重试 | T0 单测 |
| WO1-07 | 账号隔离：payload account_id 与行不一致 → REJECTED/DEAD，不执行 | T0 单测 |
| WO1-08 | 旧消息无 outbox_id → 旧行为不变 | T0 回归现有 `test_trade_gateway.py` |

### 12.2 T1a（真实 PG + fake bus/Redis 替身）

| 编号 | 验收内容 | 判定/命令 |
|---|---|---|
| WO1-09 | 手动 OPEN → outbox PENDING + audit 同事务；重启 API 行仍在 | `bash scripts/agent/test.sh pytest tests/processes/test_manual_order.py tests/application/test_order_outbox.py -x`；SQL 断言行 |
| WO1-10 | Redis 断开：producer 仍写 outbox；publish 失败 → PENDING；恢复 → PUBLISHED → ACKED | 集成测试注入 bus 异常；SQL 状态序列 |
| WO1-11 | gateway 离线：publish 成功无消费 → PUBLISHED 超时 → 重发；上线后 ACKED；orders 仅一行 | 集成测试 + SQL `count(*)` |
| WO1-12 | ack 丢失：执行后强制 ack 失败 → 重发 → claim False → orders 已下发 → ACKED；orders 不重复 | 集成测试；executor 调用次数=1 |
| WO1-13 | 业务拒绝：权限/R-10/参数 → REJECTED + risk/audit；不再重发 | 集成测试；publish 次数不增 |
| WO1-14 | 出口未就绪：CTP 未连接/对账未过 → 不写终态；恢复后 ACKED | 集成测试；状态保持 PUBLISHED |
| WO1-15 | 过期：gateway 离线超 `expires_at` → EXPIRED；gateway 不执行 | 集成测试；orders 无行 |
| WO1-16 | 多腿批次（如首批覆盖）：两行同 batch_id，独立 ack；已 ACKED 腿不重发 | 集成测试；逐行断言 |

### 12.3 T1b/T2（批次门禁）

| 编号 | 验收内容 | 判定/命令 |
|---|---|---|
| WO1-17 | 受影响回归 + R1 全量一次 | `bash scripts/agent/test.sh r1a` / `r1`（批次门禁一次） |
| WO1-18 | R0 全量一次（提交前/门禁） | `bash scripts/agent/test.sh r0` |
| WO1-19 | 迁移与降级 | `bash scripts/agent/test.sh mig`；空测试库 `alembic upgrade head` + `downgrade -1` + 再 upgrade |

### 12.4 T3（真实链路，外部依赖不可得记 BLOCKED/EXEMPT）

| 编号 | 验收内容 | 判定/命令 |
|---|---|---|
| WO1-20 | SIM（SimNow，非 LIVE）手动 OPEN 端到端：API 入队 → gateway ACKED → 订单 SUBMITTED/FILLED；Redis 重启不丢 | `docker compose --profile trade up -d trade_gateway` + API + SQL；证据：outbox 状态、orders、日志 |
| WO1-21 | 真实 CTP 交易窗口（用户授权；不可得记 EXEMPT） | 同 WO1-20，真实柜台；证据落 `backend/data/acceptance/<date>/` |
| WO1-22 | 前端（若改文案/状态码）：`npx vue-tsc -b` + 受影响 E2E | `bash scripts/test/run_e2e.sh npx playwright test <spec>`；需 ui 签收 |

**证据要求**：每条给出命令/退出码、SQL 结果、API JSON、日志片段；不得只写“功能正常”。

## 13. 批次计划（小批次矩阵）

### 13.1 批次表

| 批次 | 范围 | 依赖 | 可独立验收 |
|---|---|---|---|
| Wave O1-A | `order_outbox` 表/迁移/模型 + `order_outbox` application 服务骨架（enqueue/claim/ack/retry） | 无 | 迁移 MIG、T0 事务/状态机单测 |
| Wave O1-B | 手动 OPEN producer 同事务写 outbox；API 返回 `queued/outbox_ids`；移除直接 publish | O1-A | WO1-01/09；手动单可入队 |
| Wave O1-C | trade_gateway dispatcher + outbox 消费/ack + 错误分类 | O1-A | WO1-02~08/10~15 |
| Wave O1-D | 最小观测（summary/detail 只读）+ 测试收口/证据 | O1-B/C | WO1-16~22 |
| Wave O2-A | 策略单 `_flush_live` 同事务写 outbox + 多腿 batch | O1 稳定 | WO2-01~05 |
| Wave O2-B | ownership 事务边界/重启恢复/重复信号 | O2-A | WO2-06~09 |
| Wave O3-A | 告警接入、dead-letter 重放、保留清理、healthz | O1/O2 | WO3-01~05 |
| Wave O4（可选 P1） | 撤单 outbox；F-10/roll 统一；旧 CLOSE 分支治理；client_request_id | 用户决策 | 另立设计/验收 |

### 13.2 每批硬约束流程

1. 实现前 1 页设计（本页对应章节 + 本批不变量/影响面/失败路径）。
2. 只改本批范围；P1/P2 记录，不带入。
3. 受影响测试 + R1 + R0 一次（按 test 分层；迭代期只跑 T0/T1a，冻结后 R1 一次，提交前 R0 一次）。
4. reviewer 只审本批 diff；高风险强制；最多 2 轮修复。
5. 交付物：代码 + 测试 + 证据（命令/退出码/SQL/日志/API）+ reviewer 结论 + 本批状态。

### 13.3 首批范围（建议）

**只上手动 OPEN 单腿**：
- 新表/迁移/服务；
- `POST /api/trading/orders` OPEN 同事务写 outbox；
- trade_gateway dispatcher + ack；
- 最小 summary/detail 查询；
- 不改策略单、不改 F-10/roll、不纳入撤单、不改 compose、不新增进程。

理由：手动 OPEN 是当前最直接的无补偿路径；单腿事务边界清晰；可独立验收，风险可控。策略单涉及 ownership/intent 事务边界，放 O2。

## 14. 方案对比

| 维度 | DB Outbox（本设计） | Redis Stream | Redis List | 现状 Pub/Sub |
|---|---|---|---|---|
| 与业务事务原子性 | **同 PG 事务，强** | 无法与 PG 原子；需先写 DB 再转发，仍回到 outbox | 无 | 无 |
| 持久化 | PG 持久化/备份 | 依赖 Redis 持久化；本项目已关闭 AOF/RDB | 同左 | 无 |
| ack/消费组 | 自建 DB 状态 + 回执，语义可控 | 原生 consumer group/ack，但 ack≠业务受理 | 无 ack | 无 |
| 重试/退避/DEAD | DB 字段直接表达 | pending/claim 可做，但需额外状态表 | 需自建 | 无 |
| 积压/审计查询 | SQL 直接查 | 需 XINFO/额外表 | 需额外表 | 不可查 |
| 多实例 | `SKIP LOCKED` + lease | consumer group 天然 | 竞争消费 | 广播 |
| 运维复杂度 | 低（同库） | 中（Redis 持久化需改造，与现网“关闭持久化”冲突） | 中 | 低但不可靠 |
| 结论 | **选它** | 不选：仍缺业务事务原子性；且项目 Redis 不持久化 | 不选 | 仅作 transport |

**为什么不在本任务改 Redis 持久化**：会改变现网部署/性能/恢复语义，超出范围；且即使开启 AOF，也无法让“业务 DB 事务 + 消息入队”原子。DB outbox 是唯一同时满足目标 1 与 3 的方案。

## 15. 影响面与改动顺序

### 15.1 涉及模块/文件（实现时）

| 顺序 | 文件/模块 | 改动 |
|---|---|---|
| 1 | `backend/migrations/versions/<rev>_order_outbox.py` | 新表/索引/约束 + downgrade |
| 2 | `trading/infrastructure/persistence/models.py` | `OrderOutbox` 模型 |
| 3 | `trading/application/order_outbox.py`（新） | enqueue/claim/mark_published/mark_ack/mark_reject/mark_dead/expire/requeue |
| 4 | `trading/router/manual_order.py` | OPEN 同事务写 outbox；移除直接 publish；返回字段 |
| 5 | `processes/trade_gateway.py` | dispatcher 协程；outbox 消费分支/ack；错误分类 |
| 6 | `common/settings.py` | 开关/超时/保留配置 |
| 7 | `trading/router/outbox.py`（O3） | summary/list/detail/replay |
| 8 | `processes/strategy_core.py`、`trading/application/strategy_live_store.py`（O2） | 同事务写 outbox；ownership 边界 |
| 9 | `backend/tests/**`、`scripts/agent/regression-*.txt` | 新增测试并纳入 R1/MIG |

### 15.2 不改

- `orders`/`trades`/`OrderProjection`/`bus.py` 协议（只加字段）；
- 行情 `md.tick/md.bar` 总线；
- `docker-compose`/部署拓扑；
- LIVE 开关/环境判定；
- F-10/roll 现有任务与执行器（O4 再议）。

### 15.3 改动顺序

O1-A → O1-B → O1-C → O1-D →（观察）→ O2-A → O2-B → O3-A。每批独立可开会话执行，本页 + 批次表即交接物。

## 16. 非目标

- 不替换行情 `md.tick`/`md.bar` 总线。
- 不重写订单状态机、成交投影、`orders.idempotency_key` 占位、对账。
- 不在本任务写代码、不建 migration、不改 compose。
- 不解决行情消息丢失。
- 不启用 LIVE，不改变现有风控前置/fail-closed。
- 不把 F-10 平仓任务、roll_executor 重写为 outbox（已有 DB 任务/租约/幂等；O4 再议）。
- 不保证“成交”可靠（由订单状态机/柜台对账负责）。
- 不做跨账号/跨实例批量事务；不做客户端双击幂等（`client_request_id` 为 O4/P1）。

## 17. 待确认问题（交主控/用户裁决）

1. **dispatcher 位置**：trade_gateway 内协程（推荐）vs api_dashboard vs 新进程。选前者意味着 gateway 离线时手动单只显示“已入队未确认”，是否接受？
2. **ACK 时点**：推荐“出口已占位并接管”即 ACKED，不等待成交；CTP 拒单记 ACKED + `BROKER_REJECTED`。是否确认？
3. **过期窗口**：手动单默认 60s；策略单按执行 bar/时间窗（需给出默认与配置项）。`QUOTE_UNAVAILABLE` 是否允许在 `expires_at` 内重试（而非立即终态）？
4. **策略单批次**：是否接受 O2 后置（首批只手动 OPEN）？
5. **撤单**：是否纳入 O4/P1（建议）；F-10 平仓任务与 roll 是否永久例外（建议是）？
6. **旧 `POST /orders` CLOSE 同步分支**：废弃/迁移到 close-tasks/保持例外？需产品决策。
7. **多腿部分执行**：接受“批次非原子、逐腿独立、已成功腿不回滚”吗？
8. **真实 CTP 验收**：是否作为 O1 门禁？建议 SIM 必测，真实 CTP 记 BLOCKED/EXEMPT（外部窗口）。
9. **客户端重复点击**：`client_request_id` 幂等是否提前到 O1？（当前不在首批，双击仍可能两笔。）

## 18. 风险（最重要的 3 个）

1. **重复报单**：ack 丢失/重发 + 占位行状态判定错误。缓解：`outbox_id + idempotency_key` 双唯一；gateway 以 `orders.idempotency_key` 原子占位为最终闸；占位孤儿不自动接管，转 DEAD/人工；集成测试断言 orders 仅一行。
2. **延迟投递执行陈旧价格**：gateway 离线/Redis 故障恢复后补发旧指令。缓解：`expires_at` 强制，dispatcher 与 gateway 双重检查；过期 EXPIRED/REJECTED；P0 告警；绝不“晚到照发”。
3. **事务边界错误**：业务已记账但指令未入队，或反之；策略 ownership 泄漏。缓解：producer 单事务写入 + 失败全回滚；O2 把 ownership 预占纳入同事务或显式释放；集成测试注入失败。

## 19. 附录：关键伪代码（设计草案，不是实现）

### 19.1 producer（手动 OPEN）

```python
async with database.session() as session:
    session.add(AuditLog(action="manual_order", actor=user.username, detail=...))
    for leg_no, (offset, lots) in enumerate(plans):
        session.add(OrderOutbox(
            outbox_id=uuid4_str(),
            batch_id=batch_id,
            leg_no=leg_no,
            leg_count=len(plans),
            source="MANUAL",
            account_id=account_id,
            instance_id="manual",
            signal_id=signal_id,
            idempotency_key=idempotency_key,
            order_id=f"{instance_id}-{idempotency_key}",
            contract=..., symbol=..., direction=..., offset=..., quantity=lots,
            payload=command_to_payload(command) | {"outbox_id": ..., "expires_at": ...},
            expires_at=now + timedelta(seconds=OUTBOX_MANUAL_TTL_SECONDS),
        ))
# 事务提交；不再直接 publish
```

### 19.2 gateway 处理（伪代码）

```python
env = parse_outbox_envelope(payload)
if env is None:
    await legacy_consume(payload)
    continue
row = await load_outbox(env.outbox_id)
if row is None: log_p0(); continue
if row.status in TERMINAL: await republish_status(row); continue
if row.account_id != env.account_id: await mark_rejected("ACCOUNT_MISMATCH"); continue
if now() > row.expires_at: await mark_rejected("ORDER_EXPIRED"); continue
denial = await permission_quote_margin_reconcile_checks(command)
if denial.business: await mark_rejected(denial.code); continue
if denial.retryable: continue  # 不写终态，等 dispatcher 重发
if not await claim_order_idempotency(record):
    if await order_is_submitted(command): await mark_acked("DUPLICATE_SUPPRESSED")
    else: await mark_dead("RESERVATION_ORPHAN")
    continue
try:
    result = await executor.execute(command)
    await mark_acked("EXECUTED")
except Exception as exc:
    if executor.has_submitted(command): await mark_acked("EXECUTION_ERROR_SUBMITTED")
    else:
        await reject_order_reservation(...)
        await mark_rejected("EXECUTION_FAILED_BEFORE_SUBMIT")
```

### 19.3 过期与超时（SQL 草案）

```sql
-- 过期（dispatcher 每轮先执行）
UPDATE order_outbox
SET status='EXPIRED', terminal_at=now(), result_code='ORDER_EXPIRED', updated_at=now()
WHERE status IN ('PENDING','PUBLISHED','CLAIMED') AND expires_at <= now();

-- ack 超时回退
UPDATE order_outbox
SET status='PENDING', next_attempt_at=now(), lease_owner=NULL, lease_expires_at=NULL,
    result_code=COALESCE(result_code,'ACK_TIMEOUT'), updated_at=now()
WHERE status='PUBLISHED'
  AND last_published_at < now() - ($1 || ' seconds')::interval
  AND expires_at > now();
```

## 20. 设计页生命周期

- 本页为项目期设计文档；O1 闭环后由 product 提炼永久口径到 `docs/agents/backend.md`/`system-trading.md`，再删除本页（git 历史保留）。
- 实现完成后，永久规则至少包括：outbox 版权威、ACK 时机、错误码分类、过期窗口、dispatcher 位置、保留策略。
- O2/O4 闭环后再补齐：策略单事务边界、撤单 outbox 模型、`client_request_id` 层级、永久例外清单
  （F-10/roll/保护单）、“禁止新增 Pub/Sub 交易指令”门禁。

---

## 21. O2/O4 增补：一句话结论

**O2**：在 `strategy_core._publish_live_intents` 落库 intent 的同一次 `_flush_live` 事务内写入
`order_outbox(source=STRATEGY)`，并把 ownership 预占从独立事务**移入同一事务**（冲突 intent 在
同事务取消并写证据）；被 `persist_intents` 跳过的 intent 不写 outbox；`_consume_live_bars` 之后不再
`bus.publish_order_command`。

**O4**：**扩展现有 `order_outbox`**（新增 `command_type` / `target_order_id` / `client_request_id`）
承载撤单与客户端幂等，不新建表、不新增进程；撤单行以 `target_order_id` 的在途部分唯一索引保证
“同一订单最多一个在途撤单指令”；`ACKED` = 撤单请求已交给 `_AccountRouter.cancel`，不等待
`orders.status=CANCELLED`；`POST /trading/orders` 的旧 CLOSE 同步分支用开关灰度退役，
F-10/roll/保护单登记为**永久例外**。

所有新增能力默认开关关闭，关闭时逐字节保持 O1 已落地行为与旧 direct publish 路径。

---

## 22. O2 策略单 outbox

### 22.1 现状事实（代码证据）

| 事实 | 证据 |
|---|---|
| `_flush_live` 已把 events/intents/state/ownership/progress 放在一个 `database.session()` | `processes/strategy_core.py::_flush_live` |
| intent 先被 `execution_window` 置 `EXECUTING` 并 flush，再由 `_publish_live_intents` 二次 flush（attach order_id）后 publish | `_process_live_bar`（`handed` 后的首次 `_flush_live`）、`_publish_live_intents` 末尾的 `_flush_live` |
| ownership 预占在**独立事务**提交，早于第二次 flush | `_reserve_ownership_before_publish` 内 `async with database.session()` |
| `persist_intents` 返回 `skipped_keys`（活动唯一索引冲突），调用方会取消这些 intent 且不发单 | `strategy_live_store.persist_intents`、`_publish_live_intents` 的 blocked 过滤段 |
| 策略停止/删除/账号切换已有“同事务取消 intent”的入口 | `strategy_intent_service.cancel_intents_for_instance_in_session` 等，调用点 `account_service.py`/`strategy_service.py` |
| 策略恢复在**事务未提交时**就 `publish_cancel` | `strategy_live_recovery.recover_instance_intents`（`publish_cancel` 在函数体内 await） |
| 实例重启时 `PENDING → CANCELLED/RESTART_DROPPED`，`EXECUTING/UNKNOWN` 按订单收敛 | 同上；`backend.md`「B8-C4 重启恢复」 |

**缺口**：intent 已 `EXECUTING` 落库但 publish 失败无补偿；ownership 预占与 intent/outbox 不在同一事务，
失败会泄漏占位或“DB 无行却已发单”。

### 22.2 新增不变量（INV-O2）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-O2-1 | `order_outbox(source=STRATEGY)` 行与本次 `persist_intents` 成功落库的 intent 必须同一 DB 事务提交；outbox 插入失败 → intent/ownership/events 全回滚，不 publish。 | 注入 enqueue 失败，断言 `strategy_order_intents` 无新行、`strategy_position_ownership` 无新占位、publish 调用 0 次。 |
| INV-O2-2 | 被 `persist_intents` 以 `uq_strategy_intent_active` 跳过的 intent（`skipped_keys`）**不得**写 outbox、不得 publish。 | 制造活动冲突，断言 `skipped_keys` 有值且对应 outbox 行 0。 |
| INV-O2-3 | ownership 预占与 intent/outbox 同事务；OW 冲突的 intent 在同事务写 `CANCELLED/OWNERSHIP_CONFLICT` 且无 outbox 行；事务失败时占位不残留。 | 两实例并发同 `(account,symbol)`，败者无 outbox、无占位；模拟提交前异常，占位行不存在。 |
| INV-O2-4 | 每条 outbox 行的 `leg_count` 等于该 intent 实际写入的行数、`leg_no` 覆盖 `0..leg_count-1`；同一 intent 的多腿共享 `batch_id`。 | SHFE 平仓拆两腿：2 行同 `batch_id`、`leg_no={0,1}`、`leg_count=2`、`idempotency_key` 不同。 |
| INV-O2-5 | `outbox.idempotency_key` 与 `command.idempotency_key`、`outbox.order_id` 与 `orders` 占位公式一致（INV-O2 不变）。 | 重放/重复 enqueue 后 `orders` 仅 1 行。 |
| INV-O2-6 | 实例停止/删除/账号切换/DRAINING 必须把该实例**非终态（PENDING/CLAIMED）** outbox 行置 `CANCELLED`；同一事务或紧随其后且有审计。 | 停实例后 `status IN ('PENDING','CLAIMED')` 计数 0。 |
| INV-O2-7 | gateway 对 `source=STRATEGY` 的 outbox 行，执行前必须校验关联 intent 仍处于活动态（`intent_id = outbox.signal_id` 且 `status IN ('EXECUTING','UNKNOWN')`）；非活动 → `REJECTED(INTENT_NOT_ACTIVE)`，不报单。 | 将 intent 置 CANCELLED 后投递，断言 executor 调用 0 次、outbox REJECTED。 |
| INV-O2-8 | outbox 进入 `EXPIRED/REJECTED/DEAD` 且关联 intent 仍是 `EXECUTING` 且无 order_id 时，策略侧必须收敛 intent（`CANCELLED/OUTBOX_NOT_DELIVERED`）并释放 ownership；不得永久卡 EXECUTING。 | 构造过期/拒绝行，monitor 一轮后 intent 终态、占位释放。 |
| INV-O2-9 | 总开关 `ORDER_OUTBOX_ENABLED=false` 时策略开关无效，策略单完全走旧 publish；两个开关不会同时生效（禁止双发）。 | 四种开关组合矩阵测试：publish 调用次数 ∈ {1 次旧路径, 0 次+写行}，不存在 2。 |

### 22.3 事务模型（关键决策）

**推荐 A1：ownership 预占移入 `_flush_live` 同一事务。**

改造后的 `_publish_live_intents` 顺序（伪代码，不是实现）：

```python
# 1) 构造 payloads（含 leg 元数据），过滤 skipped_keys
# 2) 取消 blocked（活动冲突）intent —— 仍在 runtime 内存
async with database.session() as session:
    blocked_ow = await reserve_open_ownership(session, reservations)   # 同事务，不是独立 session
    for key in blocked_ow: runtime.cancel_execution(key, OWNERSHIP_CONFLICT_REASON)
    payloads = [p for p in payloads if intent_key not in blocked_ow]
    for payload, intent_key in payloads: runtime.attach_order(...)
    await persist_events(...)                                       # 保持现有顺序
    result = await persist_intents(session, runtime.intents)        # 含取消终态
    if settings.outbox_strategy_enabled:
        for payload, intent_key, leg_no, leg_count, batch_id in payloads:
            await outbox.enqueue(..., session=session, source="STRATEGY", ...)
    await persist_symbol_states(...)
    await persist_ownership(...)     # 同事务；keep_reserved 依赖同事务活动 OPEN intent
    await persist_runtime_progress(...)
# 提交成功后：不再 bus.publish_order_command
```

**备选 A2**：保留独立预占事务 + 失败补偿释放。实现更小，但进程崩溃窗口仍会留下 `reserved_qty>0`
占位（依赖下一次 flush 的 `keep_reserved` 释放，属“自愈但非原子”）。**仅当 A1 需要改动
`persist_ownership` 的释放语义并引发回归风险时降级采用**，且必须在 O2-A 评审中书面说明。

**升级条件（停止条件）**：若 A1 无法在不改订单状态机、不引入停机迁移的前提下成立 → 停止实现并回报。
当前代码判断：`reserve_open_ownership` 接受外部 `session`；`persist_ownership` 的 `keep_reserved`
通过 `_reserved_symbols_with_active_open` 查活动 OPEN intent（同 session autoflush 可见），A1 可行。

**必须审查的两点**（reviewer 重点）：
1. `reserve_open_ownership` 插入的占位行（`reserved_qty>0`、`remaining_qty=0`）不得被同事务
   `persist_ownership` 误判 FLAT 释放——依赖 `keep_reserved` + intent 已插入。
2. 第二次 flush 由 `_publish_live_intents` 执行时，第一次 flush 已把 intent 写成 `EXECUTING`；
   若第二次事务失败，intent 会停在 `EXECUTING`（无 order_id）。O2-A 允许（重启/恢复会收敛），
   **O2-B 做“handed 时合并为一次 flush”**以缩小该窗口；合并需单独测试覆盖 `_process_live_bar` 的
   事件/状态落库不丢失。

### 22.4 多腿、SHFE 平今平昨与 batch

- payload 构造点（`_publish_live_intents`）把 `list[tuple[payload, intent_key]]` 升级为带
  `(payload, intent_key, batch_id, leg_no, leg_count)` 的结构；`batch_id = str(uuid5(NAMESPACE_URL, intent_key))`，
  同一 intent 的所有 plan 共享。
- `leg_no` 按 `plans`（`split_close_plans_for_intent`）顺序，`leg_count = len(plans)`；
  非 SHFE 单腿 `leg_no=0/leg_count=1/batch_id=None`（与手动单一致）。
- SHFE/INE 平仓两腿的 `offset` 分别为 `CLOSE_YESTERDAY`/`CLOSE_TODAY`，因此
  `command.idempotency_key` 天然不同（键含 `offset`），两行独立幂等、独立 ack。
- **不预写未来腿**：换月“平旧→开新”、F-10“先昨后今”的顺序由 `roll_executor`/`manual_close_runner`
  串行控制，outbox 只保证“每腿可靠送达”（与 §9.3 一致）。
- 快照不可用/可平不足导致 intent 被 `cancel_execution` 时，不产生 payload → 不写 outbox（正确）。

### 22.5 重复信号与幂等

- 同一 `intent_key` 重复 flush：`enqueue` 的 `ON CONFLICT (idempotency_key) DO NOTHING` 返回既有行；
  **若既有行已是终态（REJECTED/EXPIRED/CANCELLED/DEAD），不复活、不重置 `expires_at`**。
- 不同信号的同 `(instance,symbol,action,account)` 活动 intent：`persist_intents` 跳过 → 不写 outbox（INV-O2-2）。
- `round_id`（MARKET 追价）由执行器在 gateway 内部生成，不进入策略 outbox；一个策略 intent 的
  outbox 只对应“首轮委托意图”，后续追价轮次由 `ExecutionService` 内部管理（与现状一致）。
- 重放（O3 手工）只允许 `DEAD → PENDING`；策略行重放前必须复核 intent 仍活动，否则拒绝（INV-O2-7 同源）。

### 22.6 重启、停止、账号切换与 outbox 收敛

- **producer 侧（首选）**：在现有“同事务取消 intent”的入口追加
  `cancel_active_outbox(instance_id=..., source=STRATEGY, statuses=(PENDING, CLAIMED))`：
  `strategy_intent_service.cancel_intents_for_instance_in_session`、
  `cancel_intents_for_account_in_session`、`account_service` 账号切换/停用路径、`strategy_service`
  停止/删除路径。写 `CANCELLED` + `result_code='INSTANCE_STOPPED'`（或 `ACCOUNT_SWITCHED`）。
- **gateway 侧（兜底）**：`_consume_outbox_order` 对 `source=STRATEGY` 增加 intent 门控
  （INV-O2-7）：按 `outbox.signal_id = strategy_order_intents.intent_id` 与 `instance_id` 查状态；
  非活动 → `REJECTED(INTENT_NOT_ACTIVE)`。该门控必须 fail-closed：查询异常 → 不写终态、保持
  PUBLISHED 等重发（DB 不可用不得当成“intent 已取消”）。
- **PUBLISHED 行不强行 CANCELLED**：可能已在 gateway 队列；由 gateway 门控拒绝，避免“producer 写
  CANCELLED 但 gateway 已执行”的语义撕裂。
- **恢复期**：`recover_instance_intents` 把 `PENDING intent → CANCELLED/RESTART_DROPPED` 时，同事务把
  对应 `PENDING/CLAIMED` outbox 行 `CANCELLED`；`EXECUTING/UNKNOWN` 的 outbox 行保持非终态，
  由 gateway 门控与订单收敛决定。
- **outbox 终态回灌 intent（O2-B）**：`_monitor_live` 每 10s（与现有心跳同频）按
  `idempotency_key IN (...)` 查本实例非终态 outbox；仅当 `status IN (EXPIRED, REJECTED, DEAD)` 且
  intent 无 `order_ids` 时，把 intent 置 `CANCELLED` + `cancel_reason=OUTBOX_NOT_DELIVERED`，
  释放 ownership（`persist_ownership` 走正常 FLAT/占位释放），写 audit + RiskEvent(P1)。
  **`ACKED/REJECTED` 不改变 intent 的成交语义**——ACKED 只表示出口接管。

### 22.7 开关分层与旧 publish 的保留/移除

| 开关 | 默认 | 语义 |
|---|---|---|
| `ORDER_OUTBOX_ENABLED` | false | 总开关：producer 写 outbox + dispatcher 投递（既有） |
| `OUTBOX_STRATEGY_ENABLED`（新） | false | 仅当总开关为 true 时生效；true → 策略单写 outbox 且**不**直发；false → 旧 publish |
| `OUTBOX_STRATEGY_TTL_SECONDS`（新） | 60 | 策略指令有效期（从生成时刻起算；迟到 bar 立即过期） |
| `OUTBOX_CANCEL_ENABLED`（新） | false | 撤单写 outbox（O4-A）；false → 旧 `publish_order_cancel` |
| `OUTBOX_CANCEL_TTL_SECONDS`（新） | 3600 | 撤单指令有效期；过期 EXPIRED + P1，不重发 |
| `OUTBOX_CANCEL_MAX_AGE_SECONDS`（新） | 1800 | 撤单最大年龄（DEAD 判据），必须 ≤ 撤单 TTL |
| `MANUAL_CLOSE_SYNC_LEGACY_ENABLED`（新） | true | 旧 `POST /orders` CLOSE 同步分支（O4-C）；false → 409 指引 `/close-tasks` |

- 两者是**互斥分支**：`use_outbox = order_outbox_enabled and outbox_strategy_enabled`；
  同一 intent 只可能走一条路径（INV-O2-9）。
- 旧 `bus.publish_order_command` 在 O2-A 起保留在 `else` 分支；只有 §27 删除批（全量开关默认
  true 且 T3 稳定后）才删除。
- 回滚：先 `cancel_active_outbox(source=STRATEGY)`（脚本，写 audit）再关 `OUTBOX_STRATEGY_ENABLED`；
  若只关开关不排空，总开关仍开的 dispatcher 会继续投递已入队行——这些是合法意图，但可能与策略
  重启恢复重复，故回滚脚本必须两者一起执行（§29.3）。

### 22.8 影响面（O2）

| 顺序 | 文件/模块 | 改动 |
|---|---|---|
| 1 | `processes/strategy_core.py::_flush_live` | 接受可选 `outbox_rows`/`reservations`；同一 session 内 enqueue |
| 2 | `processes/strategy_core.py::_publish_live_intents` / `_reserve_ownership_before_publish` | ownership 移入同事务；构造 leg 元数据；删除/条件化 publish |
| 3 | `trading/application/strategy_live_store.py` | 新增 `cancel_active_outbox`；`reserve_open_ownership` 不变（已支持外部 session） |
| 4 | `trading/application/strategy_intent_service.py`、`account_service.py`、`strategy_service.py` | 取消 intent 的同事务入口追加 outbox 取消 |
| 5 | `trading/application/strategy_live_recovery.py` | 恢复时取消 PENDING/CLAIMED outbox（同事务） |
| 6 | `processes/trade_gateway.py::_consume_outbox_order` | 策略 intent 活动门控（INV-O2-7） |
| 7 | `processes/strategy_core.py::_monitor_live` | outbox 终态回灌 intent（O2-B） |
| 8 | `common/settings.py` | `outbox_strategy_enabled` / `outbox_strategy_ttl_seconds` |
| 9 | `backend/tests/**`、`scripts/agent/regression-r1a/b.txt` | 新增测试并登记回归 |

### 22.9 失败路径矩阵（O2）

| # | 场景 | 检测 | 行为 | outbox | 级别 |
|---|---|---|---|---|---|
| S1 | producer DB 不可用 | flush 异常 | 全回滚；异常上抛 → 实例重启/退避；不下单 | 无行 | P0 |
| S2 | outbox 插入失败 | 约束/异常 | 事务回滚（intent/ownership/events 全不落） | 无行 | P0 |
| S3 | ownership 预占失败（DB 异常） | 异常 | fail-closed：本批 OPEN 全部取消 + audit/risk，**同事务提交证据** | 无行 | P1 |
| S4 | ownership 冲突 | `reserve_open_ownership` 返回 blocked | 取消 intent（`OWNERSHIP_CONFLICT`）、不写 outbox | 无行 | P1 |
| S5 | Redis 不可用 | publish 异常 | dispatcher 退避；outbox 行仍在 | PENDING | P1 |
| S6 | 实例重启 | 启动恢复 | `PENDING intent → CANCELLED`；同时取消 PENDING/CLAIMED outbox | CANCELLED | P1 |
| S7 | 实例 DRAINING/账号切换 | 状态/绑定变化 | 取消 PENDING/CLAIMED；PUBLISHED 由 gateway 门控拒绝 | 混合 | P0 |
| S8 | intent 已取消但消息已投递 | gateway 门控 | `REJECTED(INTENT_NOT_ACTIVE)`，不报单 | REJECTED | P1 |
| S9 | 指令过期 | dispatcher/gateway | 不执行；outbox EXPIRED → monitor 收敛 intent | EXPIRED | P0 |
| S10 | 多腿一成一败 | 逐行状态 | 已 ACKED 腿不重发；失败腿独立重试/DEAD | 混合 | P1 |
| S11 | 重复 flush/重放 | 唯一键 | 返回既有行；终态不复活 | 不变 | P2 |
| S12 | 占位泄漏（A2 备选） | 下次 flush `keep_reserved` | 自动释放（reservation reason）；写 audit | 无 | P2 |

---

## 23. O4-A 撤单 outbox

### 23.1 现状与缺口（代码证据）

| 事实 | 证据 |
|---|---|
| `POST /api/trading/orders/{order_id}/cancel` 写 audit 后直接 `bus.publish_order_cancel`，202 即返回；无 ack/重试 | `trading/router/trading.py::cancel_order` |
| gateway 订阅 `trade.order.cancel` → `_AccountRouter.cancel` → `restore_orders` → `executor.cancel`（三件套）；失败仅发 ERROR 回执 | `processes/trade_gateway.py::_consume_cancels`、`_AccountRouter.cancel`、`adapters.cancel` |
| 策略恢复在事务**未提交**时就 `publish_cancel` | `strategy_live_recovery.recover_instance_intents` |
| amend = 撤单 + 重下，有 `order_amend_intents` 单飞租约与 10s 确认轮询 | `router/trading.py::amend_order`、`OrderAmendIntent` |

**缺口**：撤单与下单同源 Pub/Sub，gateway 重启窗口丢撤单；202 后用户以为已撤，实际未送达且无痕迹；
策略恢复撤单存在“事务回滚但撤单已发”的跨事务副作用。

### 23.2 数据模型决策

#### 23.2.1 方案对比

| 方案 | 优点 | 缺点 | 迁移影响 |
|---|---|---|---|
| **A. 扩 `order_outbox`（推荐）** | 复用状态机/租约/退避/DEAD/观测/清理/单 dispatcher；只有一份不变量 | 需加 `command_type` 判别列；CANCEL 行的业务列（`quantity/direction/offset`）必须从订单复制，不能放宽既有 NOT NULL | 加 2 列 + 2 个 CHECK + 2 个索引；无回填；不改既有行 |
| B. 新表 `cancel_outbox` | 与订单表物理隔离、字段不必妥协 | 复制 8 态状态机 + lease + 退避 + 观测 + 清理 + dispatcher 分支，约 600 行重复；两套状态机漂移风险；观测 API 需 union | 新表；代码重复 |
| C. 通用 `trade_command_outbox` | 概念最干净，未来指令类型无需再加列 | 需重命名/迁移已生产的 O1 表与全部引用（观测/测试/回归），属停机级迁移 | 高；不推荐本轮 |

**推荐 A**：撤单与下单共享“投递-ack-重试”语义，差异只在 payload 与出口动作；
`command_type` 是唯一必要的判别位。C 留作未来“更多指令类型”的重构项，不在本轮。

#### 23.2.2 DDL 草案（迁移随 O4-A 批次）

```sql
ALTER TABLE order_outbox
    ADD COLUMN command_type VARCHAR(16) NOT NULL DEFAULT 'ORDER',
    ADD COLUMN target_order_id VARCHAR(64);

ALTER TABLE order_outbox
    ADD CONSTRAINT ck_order_outbox_command_type
        CHECK (command_type IN ('ORDER', 'CANCEL')),
    ADD CONSTRAINT ck_order_outbox_cancel_target
        CHECK (
            (command_type = 'ORDER'  AND target_order_id IS NULL)
            OR (command_type = 'CANCEL' AND target_order_id IS NOT NULL)
        );

-- 同一订单最多一个在途撤单指令（终态后允许新行重试）
CREATE UNIQUE INDEX uq_order_outbox_cancel_active
    ON order_outbox (target_order_id)
    WHERE command_type = 'CANCEL' AND status IN ('PENDING','CLAIMED','PUBLISHED');

CREATE INDEX ix_order_outbox_target_order
    ON order_outbox (target_order_id, created_at)
    WHERE target_order_id IS NOT NULL;
```

字段口径（不新增 NOT NULL 约束变更）：

| 列 | CANCEL 行取值 |
|---|---|
| `idempotency_key` | `"cancel:" + sha256(f"{target_order_id}|{uuid4().hex}").hexdigest()[:32]`（总长 39，≤ `VARCHAR(64)`；每次重试新值，靠部分唯一索引去在途） |
| `order_id` | `"cancel-" + sha256(target_order_id).hexdigest()[:24]`（总长 31，≤ `VARCHAR(64)`；`target_order_id` 为权威，本列只为观测/约束非空） |
| `source` | 目标订单 `instance_id == 'manual'` → `MANUAL`，否则 `STRATEGY`（沿用现有 CHECK，不加值） |
| `instance_id` | 目标订单的 `instance_id` |
| `account_id` | 目标订单 `account_id`（必须非空；为空 → 拒绝建行） |
| `contract/symbol/direction/offset/quantity` | 从 `orders` 复制；`quantity = orders.quantity - orders.filled_quantity`（必须 > 0） |
| `batch_id/leg_no/leg_count` | `NULL / 0 / 1`（单个撤单目标） |
| `expires_at` | `now + OUTBOX_CANCEL_TTL_SECONDS`（默认 3600） |
| `payload` | `{outbox_id, command_type:"CANCEL", target_order_id, account_id, actor, reason, requested_at, expires_at, instance_id}` |

#### 23.2.3 迁移与回滚

- 单个 alembic revision，`down_revision` 由实现时 `alembic heads` 确认为 `d3e4f5a6b7c8`（当前单 head）。
- `downgrade`：存在 `command_type='CANCEL'` 行时 **fail-closed**（raise，不删数据）；空表才删索引/列。
- 现有行 `command_type` 默认 `ORDER`，`target_order_id=NULL`，满足新 CHECK；无数据回填。
- 不改 `orders`/`trades`/`strategy_order_intents`；不改 O1 的状态机、ACK 时机与观测接口语义
  （观测新增 `command_type` 过滤为 O4-A 的增量项，未知值 422 的既有口径不变）。

#### 23.2.4 对既有 INV-O 的显式修订

**INV-O2 收窄**：原“每条 outbox 行 `idempotency_key` 等于 `orders.idempotency_key`”仅适用于
`command_type='ORDER'`。CANCEL 行的 `idempotency_key` 是撤单指令键，**不写 `orders`**；CANCEL 行
以 `target_order_id` + 在途部分唯一索引作为幂等边界。评审时按新措辞核对。

其余 INV-O 保持：CANCEL 行同样受 INV-O3（非终态永不删）、O5（业务拒绝终态）、O6（过期不执行）、
O12（写者分工）、O14（账号隔离）、O15（时区）约束。

### 23.3 幂等键、过期与业务语义

- **同一订单在途唯一**：`uq_order_outbox_cancel_active`（PENDING/CLAIMED/PUBLISHED）。并发两次
  API：第二个 `INSERT` 冲突 → 捕获后查既有行，返回同一 `outbox_id`（`duplicate=true`），不 500。
- **终态后可重试**：既有撤单行已 `ACKED/REJECTED/EXPIRED/DEAD/CANCELLED` 且订单仍未终态 → 允许新行
  （新 `outbox_id`）；受 API 频控（可选，默认不频控，因撤单是降风险动作）。
- **订单已终态**：`FILLED/CANCELLED/REJECTED` → 不建行，保持现状 409（写 `already_terminal` 审计）。
- **过期**：`OUTBOX_CANCEL_TTL_SECONDS` 默认 3600。理由：撤单按 `order_id` 精确，迟到撤单不会误撤
  新单，属于安全动作；过期只为清理“陈旧意图”并告警。过期 → `EXPIRED` + P1 告警；**不静默重发**；
  前端/观测需能看到“撤单指令已过期，请重新发起”。撤单过期 ≠ 订单已撤，告警文案必须写清。
- **部分成交后撤单**：撤单成功只表示柜台已受理撤单请求；`filled_quantity>0` 由订单投影/对账负责。
  outbox `result_code=CANCEL_REQUESTED`，不回填成交。

### 23.4 与 `Order` / `OrderAmendIntent` / 三件套的关系

- **`Order`**：撤单的唯一业务目标是 `orders.order_id`（全局唯一）。API 先读订单、校验归属/账号/状态，
  再在同一事务写 `AuditLog(order.cancel.request)` + outbox 行；**审计与 outbox 同事务**（与 O1-B 同纪律）。
- **三件套**：`_AccountRouter.cancel` 内部 `_refresh` 从 DB 恢复 `front_id/session_id/order_ref`，
  `executor.cancel` 只用三件套；outbox 不参与 CTP 字段构造，也不改变“禁止 order_id 尾号兜底”。
- **`OrderAmendIntent`**：amend 的单飞租约（`ACTIVE` 部分唯一索引 + `expires_at`）保持不变。
  O4-A 只覆盖 `POST /orders/{id}/cancel` 与策略恢复撤单；**amend 的撤单腿/重下腿迁移放 O4-A2**
  （见 §30）。在 O4-A2 落地前，amend 登记为“已知例外”：其失败模式是 504 `CANCEL_NOT_CONFIRMED`
  且不重下（不静默丢单），风险低于 `POST /cancel` 的 202 后丢失。

### 23.5 gateway 消费与 ACK 时机（新增分支）

`_consume_cancels` 增加“带 `outbox_id` + `command_type=CANCEL`”分支：

1. 读 outbox 行；不存在 → P0 丢弃（不猜）。
2. 行终态 → 只重发回执（`trade.order.status`，带 `outbox_status/result_code`），不执行。
3. `payload.account_id != row.account_id` → `REJECTED(ACCOUNT_MISMATCH)` + P0。
4. `now() > row.expires_at` → `REJECTED(ORDER_EXPIRED)`，不执行。
5. **不做** `allowed`/`ready_check` 门控：撤单是 reduce-only，`_AccountRouter.cancel` 内部用
   `_session_for(reduce_only=True)`，并自行 fail-closed（未激活/epoch/resync 未完成一律拒绝）。
6. **预检（gateway 自己做，不依赖异常类型）**：读 `orders` 行判定
   - 行不存在 / `account_id` 为空或与 payload 不一致 → `REJECTED`（`CANCEL_TARGET_INVALID` /
     `ACCOUNT_MISMATCH`），不调 router；
   - 订单已是 `FILLED/CANCELLED/REJECTED` → `ACKED(ALREADY_TERMINAL)`，不调 router；
   - 缺 `order_ref/front_id/session_id` 三件套 → `REJECTED(CANCEL_TRIPLE_MISSING)`（人工/对账处理），
     不重试（`_refresh` 也恢复不了缺失的 OrderRef）；
   - 预检通过 → `router.cancel(order_id, account_id, actor, reason)`：
   - 返回 `already_terminal=True` → `ACKED(ALREADY_TERMINAL)`（订单终态权威）；
   - 返回 `CANCEL_REQUESTED` → `ACKED(CANCEL_REQUESTED)`；
   - 抛异常（会话未就绪/账号未激活/epoch/resync 未完成/网络）→ **暂态**，不写终态，保持 `PUBLISHED`
     等重发（resync 完成/窗口恢复后可撤）。

   > 关键：不能按异常类型区分业务/暂态——`RuntimeError` 既可能是“订单不存在”，也可能是“会话未就绪”。
   > 业务终态必须由**预检**判定，router 之后的异常一律按暂态处理（fail-closed 且可重试）。
7. ACK 写失败：保持 PUBLISHED；重发后先查 outbox/订单终态，幂等回执，不重复撤单（撤单本身幂等，
   重复 `executor.cancel` 在终态时返回 already_terminal）。

**ACK 时机结论**：`ACKED` = 撤单请求已交给 `_AccountRouter`（含 `already_terminal`），不等待
`orders.status=CANCELLED`。理由：撤单确认窗口 ≥3s 且可能被柜台拒绝/部分成交，等待会把 outbox 拖入
无限重发；订单状态机仍是终态权威（与 §5.2 同口径）。

### 23.6 dispatcher 扩展

- `dispatch_once` 增加 `publish_cancel` 回调；按 `row.command_type` 选择
  `bus.publish_order_command`（ORDER）或 `bus.publish_order_cancel`（CANCEL）。
- `_payload_problem` 增加 CANCEL 校验：`payload.command_type == 'CANCEL'`、
  `payload.target_order_id == row.target_order_id`、`outbox_id/idempotency_key/account_id` 同源；
  不满足 → DEAD（毒 payload）+ P0。
- 过期/lease/退避/DEAD/清理复用现有实现，但**CANCEL 行的“最大年龄”必须与 ORDER 行分离**：
  `OUTBOX_MAX_AGE_SECONDS`（默认 300s）对撤单过短（撤单 TTL 3600s，gateway 离线 5 分钟就会
  被 MAX_ATTEMPTS 判 DEAD）。新增 `OUTBOX_CANCEL_MAX_AGE_SECONDS`（默认 1800，且必须 ≤
  `OUTBOX_CANCEL_TTL_SECONDS`），`requeue_ack_timeouts` / `mark_publish_failed` 按
  `command_type` 取对应 age 上限；`OUTBOX_MAX_ATTEMPTS` 仍共用。
- `requeue_ack_timeouts` 的 orders 收敛逻辑仅对 ORDER 行生效：CANCEL 行 ack 超时后**直接按
  退避重发**（不查 `orders.idempotency_key`，无对应关系）；实现时必须按 `command_type` 隔离
  查询集合，避免 CANCEL 行进入“订单已下发 → ACKED”分支。

### 23.7 影响面（O4-A）

| 顺序 | 文件/模块 | 改动 |
|---|---|---|
| 1 | `migrations/versions/<rev>_order_outbox_cancel.py` | 加列/CHECK/索引 + fail-closed downgrade |
| 2 | `trading/infrastructure/persistence/models.py` | `OrderOutbox.command_type/target_order_id` + 约束/索引 |
| 3 | `trading/application/order_outbox.py` | `enqueue_cancel`（或在 `enqueue` 加 `command_type/target_order_id` 参数）、CANCEL 专属查询 |
| 4 | `trading/application/order_outbox_dispatch.py` | `publish_cancel` 分支、CANCEL payload 校验、超时分支隔离 |
| 5 | `trading/router/trading.py::cancel_order` | 审计 + outbox 同事务；在途去重返回既有行；移除直接 publish |
| 6 | `processes/trade_gateway.py::_consume_cancels` | outbox 分支 + ack/reject 分类 |
| 7 | `trading/application/strategy_live_recovery.py` | `publish_cancel` 改为写 outbox（同事务）或注入 outbox 回调 |
| 8 | `trading/router/outbox.py` / `order_outbox_observability.py` | 支持 `command_type` 过滤（默认全量） |
| 9 | `common/settings.py` | `outbox_cancel_enabled`（false）、`outbox_cancel_ttl_seconds`（3600）、`outbox_cancel_max_age_seconds`（1800，≤ TTL） |
| 10 | `backend/tests/**`、`scripts/agent/regression-r1a/b.txt`、`regression-mig.txt` | 新增测试与迁移测试 |

### 23.8 失败路径矩阵（O4-A）

| # | 场景 | 检测 | 行为 | outbox | 级别 |
|---|---|---|---|---|---|
| C1 | API 读订单后订单成交 | 建行后 gateway 判终态 | `ACKED(ALREADY_TERMINAL)`；订单 FILLED 权威 | ACKED | P2 |
| C2 | 并发双击撤单 | 部分唯一索引冲突 | 返回既有 `outbox_id`（duplicate），1 行 | PENDING | P2 |
| C3 | 撤单过期 | dispatcher/gateway | EXPIRED，不执行；P1 告警 | EXPIRED | P1 |
| C4 | Redis 不可用 | publish 异常 | 退避重试 | PENDING | P1 |
| C5 | gateway 离线 | PUBLISHED 超时 | 重发；撤单迟到无害 | PUBLISHED→PENDING | P1 |
| C6 | 订单不存在/账号不符 | gateway 预检（DB） | REJECTED(`CANCEL_TARGET_INVALID` / `ACCOUNT_MISMATCH`)，不调 router | REJECTED | P1 |
| C7 | 三件套缺失 | gateway 预检（DB） | REJECTED(`CANCEL_TRIPLE_MISSING`)，人工/对账 | REJECTED | P1 |
| C8 | 账号不一致 | payload/row/order 比对 | REJECTED(`ACCOUNT_MISMATCH`) + P0 | REJECTED | P0 |
| C9 | 会话未就绪/账号未激活/resync 未完成/网络 | gateway 调 router 后异常 | 暂态，保持 PUBLISHED；恢复后重发（业务终态已由预检拦掉） | PUBLISHED | P1 |
| C10 | 账号已删除 | `account_id IS NULL` | DEAD，不静默删 | DEAD | P0 |
| C11 | ack 写失败 | DB 异常 | 保持 PUBLISHED；重发幂等 | PUBLISHED | P1 |
| C12 | 部分成交后撤单 | 订单投影 | ACKED；成交由 orders/trades 权威 | ACKED | P2 |
| C13 | 策略恢复撤单事务回滚 | 提交异常 | outbox 行随之回滚（同事务），不再“已发撤单但状态没落库” | 无行 | P0 |

---

## 24. O4-B `client_request_id`

### 24.1 语义与键的关系

三层幂等，职责不重叠：

| 层 | 键 | 作用域 | 回答的问题 |
|---|---|---|---|
| HTTP 入口 | `client_request_id` | 客户端一次“用户操作” | 双击/传输重试是否同一请求？ |
| outbox 投递 | `idempotency_key` | 业务指令 | 同一意图是否已入队？ |
| 出口占位 | `orders.idempotency_key` | 柜台订单 | 同一订单是否已下发？ |

- `client_request_id` 由客户端在“打开确认框”时生成（与 F-10 `ManualCloseTask.client_request_id` 同一
  约定：`String(64)`、全局唯一）。前端复用现有 `newClientRequestId()`（`OrderPanel.vue` 平仓路径已在用）。
- `signal_id` 仍是每次“新建行”时生成（`manual-<uuid24>`）；重复请求直接复用既有 outbox 行，**不再生成
  signal_id**，因此不会产生第二笔订单。
- 与 `idempotency_key`：`client_request_id` 命中时返回既有行，既有行的 `idempotency_key` 即出口键；
  不会用同一个 `client_request_id` 生成不同 `idempotency_key`（除非参数不一致 → 409，见 24.3）。

### 24.2 数据模型与 API

```sql
ALTER TABLE order_outbox ADD COLUMN client_request_id VARCHAR(64);
CREATE UNIQUE INDEX uq_order_outbox_client_request
    ON order_outbox (client_request_id)
    WHERE client_request_id IS NOT NULL;
```

- `downgrade`：存在非空行 → fail-closed（幂等证据不丢）；空表才删列/索引。
- **API 兼容**：`ManualOrderIn.client_request_id: str | None = Field(default=None, min_length=1, max_length=64)`；
  旧客户端不传 → 行为不变（双击仍两笔）。
- **响应**：命中既有行返回 200（保持现状状态码，不改 202），字段：
  `accepted=true, queued=true, outbox_ids=[既有 outbox_id], state="QUEUED", duplicate=true`，
  `note="重复请求已合并，未重复下单"`。首次请求 `duplicate=false`（或不返回该字段，前端忽略未知字段）。
- **审计**：命中时写一条 `manual_order` 审计，`result="deduplicated"`，`client_request_id` 落 detail；
  不重复写“新建”语义的字段（避免审计看起来像第二次下单）。

### 24.3 参数冲突（fail-closed）

同一 `client_request_id` 但业务参数不同（客户端 bug / 用户改单后复用 id）：

- 计算规范化指纹：`(account_id, contract, direction, offset, quantity, price_type, limit_price,
  stop_loss_price, take_profit_price, trailing_mode, trail_distance)` 的
  `sha256(json(dumps(sort_keys=True)))`，与既有行的 payload 子集比较。
- 不一致 → **409** `CLIENT_REQUEST_ID_CONFLICT`（中文文案 + `context` 给出差异字段名，不回显金额细节）；
  **不得**返回旧单，也不得新建行；按当前派发口径**不写 audit/outbox**（避免把冲突请求误记为已受理），只返回 409 + 差异字段。
- 行 `command_type='CANCEL'` 不使用 `client_request_id`（撤单以 `target_order_id` 在途唯一为准）。

### 24.4 查询与去重顺序（避免竞态）

1. `SELECT ... FROM order_outbox WHERE client_request_id=$1`（同一事务）→ 命中则比较指纹后返回。
2. 未命中 → 生成 `signal_id`、`outbox_id`，`enqueue(..., client_request_id=...)`。
3. 并发两请求同时未命中 → 唯一索引冲突；捕获 `IntegrityError` → 回滚本次 savepoint → 重查既有行 →
   指纹一致则返回既有行（与 F-10 创建任务同款处理）；不一致 409。
4. 写 audit 与 outbox 同事务（INV-O1 不变）。

### 24.5 不变量（INV-O4B）

| 编号 | 不变量 | 检验 |
|---|---|---|
| INV-O4B-1 | 非空 `client_request_id` 全局唯一；重复请求不得产生第二条 outbox 行或第二笔订单 | 并发/串行重复请求后 `count(*)`=1、`orders`=1 |
| INV-O4B-2 | 同一 id 但参数指纹不一致 → 409 `CLIENT_REQUEST_ID_CONFLICT`，不返回旧单、不新建行 | 改 quantity 后请求 |
| INV-O4B-3 | 审计与 outbox 同事务；命中重复时审计 `result="deduplicated"`，不得伪装成新建下单 | 注入 enqueue 失败断言无审计；重复请求审计字段 |
| INV-O4B-4 | 不传该字段时行为与现状逐字节一致（旧客户端双击仍两笔） | 旧 payload 回归 |

---

## 25. O4-C 旧 CLOSE 同步分支

### 25.1 事实澄清

| 事实 | 证据 |
|---|---|
| 前端平仓已走 `/api/trading/close-tasks`（F-10），带 `client_request_id` 与轮询 | `frontend/src/components/OrderPanel.vue::_submitCloseAsync`、`api/manual_close.ts` |
| `POST /trading/orders` 仍支持 `CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY`、柜台今昨拆分、逐笔同步 publish | `trading/router/manual_order.py` L244-303、L457-475 |
| `manual_close_async_enabled` 仅出现在 `settings` 与 `trade_gateway._manual_close_loop` 的 docstring，**manual_order 未读取** | `common/settings.py` L108、`processes/trade_gateway.py` L4650；全库无其它引用 |

**结论**：该开关是历史死配置；旧 CLOSE 分支只服务外部/历史客户端。旧同步分支与 F-10 的关系是：
**F-10 是替代者，不是补充者**——F-10 有任务/legs/attempts/租约/重试预算/幂等占位/顺序（SHFE 先昨后今），
旧分支没有 ack/重试/事务性补偿。

### 25.2 推荐处置：开关灰度退役

| 步骤 | 行为 |
|---|---|
| 第 1 步（O4-C） | 新增 `MANUAL_CLOSE_SYNC_LEGACY_ENABLED`（默认 **true**，保持现状）；为 true 时旧分支行为逐字节不变；为 false 时 `offset != OPEN` 直接 409 `LEGACY_CLOSE_DISABLED`，`detail` 指引 `/api/trading/close-tasks`，**不写 outbox、不 publish**。删除死开关 `manual_close_async_enabled`（或标记 deprecated 并保留一版读取兼容）。 |
| 第 2 步（下一版本） | 默认值改 false；观察一个发布周期，确认无外部调用（审计 `manual_order` 中 `offset != OPEN` 计数为 0）。 |
| 第 3 步（删除批） | 删除旧 CLOSE 分支及其专用依赖（`split_close_plans` 在 router 的用法、仅该分支使用的持仓快照读取）；保留 `split_close_plans` 供 F-10/回测使用。 |

**明确不做**：不把旧 CLOSE 分支接入 outbox（多腿顺序、部分成交补偿、任务状态机差异；F-10 已覆盖），
也不把 F-10 任务表替换为 outbox（§26）。

### 25.3 迁移与回滚

- 迁移：无 DDL；只改默认值与 API 分支。旧客户端收到 409 是可恢复错误（返回指引），不是丢单。
- 回滚：`MANUAL_CLOSE_SYNC_LEGACY_ENABLED=true` 立即恢复旧行为；删除批之后回滚只能 revert commit
  （git 历史保留）。
- 前端：无需改动（已走 F-10）；如需提示旧客户端，由 ui 决定是否加文案（非必需）。

### 25.4 不变量（INV-O4C）

| 编号 | 不变量 | 检验 |
|---|---|---|
| INV-O4C-1 | 开关 true 时旧 CLOSE 分支行为与现状一致：拆腿计划、publish 次数、响应结构不变 | 现有 `test_manual_order*.py` 全绿 + publish 次数断言 |
| INV-O4C-2 | 开关 false 时 `offset != OPEN` 一律 409 `LEGACY_CLOSE_DISABLED`；不写 outbox、不 publish、不改订单 | 负路径测试 + SQL 计数 |

---

## 26. 例外边界（永久例外）

### 26.1 永久例外清单（不接 outbox）

| 路径 | 为何例外 | 现有可靠性机制 |
|---|---|---|
| F-10 `manual_close_runner` | 多腿顺序（SHFE 先昨后今）、部分成交补偿、任务级退避；执行器在 gateway 进程内**直接** `executor.execute`（只减仓），没有跨进程投递 | `manual_close_tasks/legs/attempts` + 租约 + 重试预算 + `idempotency_key` 唯一 + `client_request_id` |
| `roll_executor` | 状态机（撤旧保护→平旧→开新）+ 逐 leg 顺序；同样在 gateway 内直接执行 | `roll_plans/roll_legs` 状态机 + 每 leg 幂等键 + 延后/转人工 |
| 保护单触发 `protective_loop` | 行情触发是低延迟路径（1s 轮询），且只减仓；DB 行已是状态机 | `protective_orders` 状态机 + 触发引用/重试 + reduce-only 门控 |

**理由**：outbox 解决的是“producer 进程 → gateway 进程”的跨进程投递可靠性；上述执行器本身就在
gateway 进程内、且需要多步顺序/补偿，套 outbox 只会增加一跳并破坏顺序控制。

### 26.2 硬规则（写入 backend.md 的永久口径）

1. **禁止新增 Pub/Sub 交易指令通道**：不得新增 `trade.order.*`/`trade.order.cancel.*` 之外的交易指令
   频道，也不得新增发布点。
2. 新增交易动作必须二选一：
   - producer 不在 gateway 进程内 → **写 `order_outbox`**（本设计）；
   - producer 在 gateway 进程内且需要多步顺序/补偿 → **DB 任务表 + 直接执行**（F-10 模式）。
3. `publish_order_command` / `publish_order_cancel` 只允许出现在以下白名单：
   - `trading/application/order_outbox_dispatch.py`（回调类型定义）；
   - `processes/trade_gateway.py` 中 `outbox_dispatch_loop(publish=..., publish_cancel=...)` 的装配行；
   - 测试替身。
   门禁：`grep -rn "publish_order_command\|publish_order_cancel" backend/src` 的命中必须全部落在
   上述白名单（删除批验收项 WO4D-02）；任何业务代码新增发布点 = 违规。
4. 例外清单与理由写进 `docs/agents/backend.md`「交易账本不变量」小节（O4 闭环后由 product 沉淀）。

---

## 27. 旧代码删除：前置条件与顺序

### 27.1 前置条件（全部满足才可开删除批）

1. `ORDER_OUTBOX_ENABLED=true`、`OUTBOX_STRATEGY_ENABLED=true`、`OUTBOX_CANCEL_ENABLED=true`
   在目标环境连续 **5 个交易日**稳定；`DEAD` 除已处置外为 0；最老 `PENDING` < 60s。
2. T3 证据：SIM 手动 OPEN/CLOSE、策略单、撤单全链路走 outbox；撤单含“挂单后撤”和“已成交后撤单”。
   真实 CTP 窗口证据，或用户书面 `EXEMPT`。
3. 回滚演练通过：关开关 → 旧路径可用 → 再开；未终态行处理脚本执行一遍。
4. 外部客户端确认不再依赖 `POST /trading/orders` CLOSE 与旧响应字段（审计计数为 0）。
5. 所有实例镜像已升级到支持 outbox 的版本（滚动升级窗口结束）。

### 27.2 删除顺序（不可颠倒）

1. 删除 producer 的直接 publish 分支：`manual_order.py` 旧 OPEN publish、`strategy_core._publish_live_intents`
   的 publish、`trading.py::cancel_order` 的 publish。
2. 删除 `_consume_orders` / `_consume_cancels` 的 legacy 分支（无 `outbox_id` 的消息）——**最后做**，
   保证回滚与滚动升级可用。
3. 删除 `manual_close_async_enabled` 死开关与旧 CLOSE 同步分支（§25 第 3 步）。
4. 删除 `bus.publish_order_command` / `publish_order_cancel` 的公共发布入口（收进 dispatcher 专用）。
5. 删除过时测试/回归条目，更新 `backend.md`/`system-trading.md`；本设计页转入生命周期收尾（§20）。

**禁止**：先删 legacy consume 再删 producer（会让滚动升级/回滚窗口丢单）；删除表/列做“清理”
（终态行按 `OUTBOX_RETENTION_DAYS` 清理，非终态永不删）。

---

## 28. 迁移/灰度/回滚总表

| 能力 | 开关（默认） | 打开顺序 | 回滚动作 | 未终态行处理 |
|---|---|---|---|---|
| O2 策略单 | `OUTBOX_STRATEGY_ENABLED`（false） | O1 稳定 → O2-A 部署（关）→ 开（观察）→ O2-B | 先 `cancel_active_outbox(source=STRATEGY)` 再关开关 | PENDING/CLAIMED → CANCELLED；PUBLISHED 由 gateway 门控兜底 |
| O4-A 撤单 | `OUTBOX_CANCEL_ENABLED`（false） | O2 稳定 → 迁移 → 部署（关）→ 开 | 关开关恢复 publish | 允许 dispatcher 排空（撤单迟到无害）；不强制取消 |
| O4-B 幂等 | 无独立开关（列存在即启用） | 随 O4-A/独立迁移 | API 忽略字段（保留列） | 无 |
| O4-C 旧 CLOSE | `MANUAL_CLOSE_SYNC_LEGACY_ENABLED`（true） | 置 false → 观察 → 删除 | 置 true | 无 |

- 任何迁移都**不删除**已有表/列；`downgrade` 有数据时 fail-closed。
- 灰度期观察项：`GET /api/trading/outbox/summary` 的 `dead_count`、`oldest_pending_age_seconds`、
  按 `source/command_type` 计数（O4-A 扩展观测）。

---

## 29. 分批计划（每批可独立验收、可独立开会话）

### 29.1 批次矩阵

| 批次 | 范围 | 依赖 | 不变量 | 交付物 |
|---|---|---|---|---|
| Wave O2-A | 策略单同事务 outbox + ownership 同事务 + 多腿 batch + 开关 | O1 稳定 | INV-O2-1~5、9 | 代码/测试/证据；WO2-01~06 |
| Wave O2-B | 停止/切换/重启收敛 + gateway intent 门控 + outbox 终态回灌 intent + handed 合并 flush（可选） | O2-A | INV-O2-6~8 | 代码/测试/证据；WO2-07~12 |
| Wave O4-A | outbox 扩列迁移 + 撤单服务/dispatcher/gateway 分支 + cancel API + 策略恢复撤单 | O1/O2-A | INV-O4A-1~9（见 §30.2） | 迁移/代码/测试；WO4A-01~10 |
| Wave O4-A2（可选 P1） | amend 的撤单腿/重下腿迁移（`OrderAmendIntent` 单飞保留） | O4-A | amend 不丢撤单、不重复重下 | 代码/测试；WO4A-11~13 |
| Wave O4-B | `client_request_id` 列/API/前端/并发去重 | O4-A 迁移链或独立 | INV-O4B-1~4 | 迁移/API/前端；WO4B-01~06 |
| Wave O4-C | 旧 CLOSE 退役开关 + 409 + 删死开关 | O4-B（无关但排期） | INV-O4C-1~2 | 代码/测试；WO4C-01~04 |
| Wave O4-D | 旧 publish/legacy consume/死开关删除 + grep 门禁 | §27.1 全满足 | 删除纪律 | WO4D-01~05 |

### 29.2 每批硬约束流程（沿用 §13.2）

1. 实现前 1 页设计（本页对应章节 + 本批不变量/影响面/失败路径）。
2. 只改本批范围；P1/P2 记录，不带入。
3. 受影响测试 + R1 + R0 一次（迭代期只跑 T0/T1a；冻结后 R1 一次，提交前 R0 一次）。
4. reviewer 只审本批 diff；高风险（O2 事务/ownership、O4-A 迁移/撤单状态机）**强制独立 review**；
   最多 2 轮修复。
5. 交付物：代码 + 测试 + 证据（命令/退出码/SQL/日志/API）+ reviewer 结论 + 本批状态。

### 29.3 O2/O4-A 回滚脚本（交付物之一，不是本轮实现）

- `scripts/agent/...`（具体目录遵 `scripts/agent/README.md`）：`cancel_active_outbox(instance_id, source, reason)`
  条件 UPDATE `PENDING/CLAIMED → CANCELLED`，逐行写 audit，输出计数；不得触碰 PUBLISHED。
- 执行顺序（O2 回滚）：停策略实例 → 跑脚本 → 关 `OUTBOX_STRATEGY_ENABLED` → 确认 `summary` 无非终态策略行。
- 执行顺序（O4-A 回滚）：关 `OUTBOX_CANCEL_ENABLED` → 观察 dispatcher 排空 → 确认 `DEAD=0`。

---

## 30. 不变量与验收标准

### 30.1 O2 验收（WO2）

| 编号 | 层级 | 内容 | 判定/命令 |
|---|---|---|---|
| WO2-01 | T0 | flush 原子性：enqueue 失败 → intent/ownership/events 全回滚、无 publish | `test_strategy_outbox_flush.py`；注入失败断言 3 件事 |
| WO2-02 | T0 | `skipped_keys` 的 intent 不写 outbox、不 publish | 活动冲突用例；outbox 行 0 |
| WO2-03 | T0 | ownership 冲突 → 同事务取消 intent + audit/risk、无 outbox | 两实例并发；败者无行 |
| WO2-04 | T0 | SHFE 两腿 batch/leg/leg_count 与独立幂等键 | 断言 2 行字段 |
| WO2-05 | T0 | 重复 enqueue/重放不产生第二行、终态不复活 | SQL count=1 |
| WO2-06 | T1a | 策略 flush → outbox PENDING → dispatcher → gateway ACK（fake executor） | `test_order_outbox_strategy.py` + SQL 状态序列 |
| WO2-07 | T0 | 停实例/账号切换 → PENDING/CLAIMED outbox CANCELLED | 断言计数 0 |
| WO2-08 | T0 | 重启恢复：PENDING intent → CANCELLED + 对应 outbox CANCELLED | 恢复用例 |
| WO2-09 | T0 | gateway intent 门控：intent 非活动 → REJECTED、executor 0 次 | 注入取消 |
| WO2-10 | T0 | outbox EXPIRED/REJECTED/DEAD → intent 收敛 + 占位释放（O2-B） | monitor 一轮 |
| WO2-11 | T0 | 开关矩阵：4 种组合只有一条路径生效（无双发） | publish 次数断言 |
| WO2-12 | T1a/T2 | 受影响回归 + R1 一次；R0 提交前一次 | `bash scripts/agent/test.sh r1a` / `r0` |

### 30.2 O4-A 不变量与验收（WO4A）

| 编号 | 不变量 | 检验 |
|---|---|---|
| INV-O4A-1 | 撤单审计与 outbox 行同事务；失败 → 5xx/503 且无行、无 publish | 注入失败断言 |
| INV-O4A-2 | 同一 `target_order_id` 同时最多一个在途撤单行（PENDING/CLAIMED/PUBLISHED） | 并发 API 只 1 行 |
| INV-O4A-3 | CANCEL 行 `quantity = orders.quantity - filled_quantity > 0`，字段从订单复制，账号非空 | 行字段断言 |
| INV-O4A-4 | `ACKED` 只在 `router.cancel` 返回（含 already_terminal）时写，不等待 orders 终态 | 单测 ack 路径 |
| INV-O4A-5 | 订单已终态不建行（409）；outbox 过期不执行（EXPIRED） | 两条负路径 |
| INV-O4A-6 | CANCEL 行不参与 orders 幂等收敛（`requeue_ack_timeouts` 分支隔离） | ack 超时后仍按退避重发 |
| INV-O4A-7 | 策略恢复撤单写 outbox 与 intent 收敛同事务，不再事务内 publish | 回滚用例：提交失败无 outbox |
| INV-O4A-8 | 账号不一致/账号删除 → REJECTED/DEAD + P0，不跨账号撤单 | 篡改/删除用例 |
| INV-O4A-9 | 三件套缺失 → REJECTED（不重试）；会话未就绪 → 不写终态 | 两类注入 |

| 编号 | 层级 | 内容 | 判定/命令 |
|---|---|---|---|
| WO4A-01 | T0 | 迁移 upgrade/downgrade（有 CANCEL 行时 fail-closed） | `bash scripts/agent/test.sh mig` |
| WO4A-02 | T0 | `enqueue_cancel` 字段/唯一索引/并发去重 | `test_order_outbox_cancel.py` |
| WO4A-03 | T0 | dispatcher 按 `command_type` 选 publish；CANCEL 毒 payload → DEAD | `test_order_outbox_dispatch.py` |
| WO4A-04 | T0 | gateway CANCEL 分支：ACKED/REJECTED/暂态三类分类 | `test_trade_gateway_outbox.py` |
| WO4A-05 | T1a | API 撤单 → outbox → dispatcher → gateway（fake）→ 订单 CANCELLED | `test_cancel_outbox.py` + SQL |
| WO4A-06 | T1a | 重复撤单返回既有 outbox（duplicate），不新增行 | API 两次 |
| WO4A-07 | T1a | 已成交后撤单 → ACKED(ALREADY_TERMINAL)，订单 FILLED | 构造终态 |
| WO4A-08 | T1a | 策略恢复撤单写 outbox + 事务回滚无残留 | `test_strategy_live_recovery.py` 扩展 |
| WO4A-09 | T1a | 观测接口 `command_type` 过滤与未知值 422 | `test_outbox_api.py` |
| WO4A-10 | T1b/T2 | R1a/R1b + R0 一次 | `bash scripts/agent/test.sh r1a` / `r0` |
| WO4A-11~13 | T0/T1a | （O4-A2）amend 撤单腿 outbox + 重复重下抑制 + 504 语义不变 | 可选批 |

### 30.3 O4-B / O4-C / 删除批验收

| 编号 | 层级 | 内容 | 判定/命令 |
|---|---|---|---|
| WO4B-01 | T0 | 迁移 upgrade/downgrade（非空 fail-closed） | `test_order_outbox_client_request_migration.py` |
| WO4B-02 | T0 | 重复 `client_request_id` → 返回既有 outbox，不新增行/audit 语义正确 | API 两次 |
| WO4B-03 | T0 | 参数不一致 → 409 `CLIENT_REQUEST_ID_CONFLICT` | 改 quantity |
| WO4B-04 | T0 | 并发同 id → 唯一索引冲突后返回既有行（不 500） | 并发用例 |
| WO4B-05 | T0 | 旧客户端不传字段 → 行为与现状一致 | 回归 |
| WO4B-06 | T2/R2 | 前端 `npx vue-tsc -b` + 受影响 E2E（含双击防护） | `bash scripts/agent/test.sh r2` |
| WO4C-01 | T0 | 开关 true → 旧 CLOSE 分支行为不变（publish 次数/拆腿不变） | 现有测试回归 |
| WO4C-02 | T0 | 开关 false → 409 `LEGACY_CLOSE_DISABLED`、无 outbox、无 publish | 负路径 |
| WO4C-03 | T0 | `manual_close_async_enabled` 删除后无残留引用 | `grep -rn` |
| WO4C-04 | T1a | F-10 `/close-tasks` 回归不受影响 | 现有 F-10 测试 |
| WO4D-01 | 门禁 | 全开关开启 5 交易日的 `summary` 证据（DEAD=0/最老 PENDING<60s） | 证据落 `backend/data/acceptance/<date>/` |
| WO4D-02 | 门禁 | `grep -rn "publish_order_command\|publish_order_cancel" backend/src` 仅命中 dispatcher/装配 | 命令输出 |
| WO4D-03 | 门禁 | legacy consume 删除后滚动升级/回滚演练通过 | 演练记录 |
| WO4D-04 | 门禁 | `bash scripts/agent/test.sh r0` 全量 + `npx vue-tsc -b` | 一次性 |
| WO4D-05 | 文档 | 永久口径写入 `backend.md`/`system-trading.md`，本页收尾删除 | 文档 diff |

---

## 31. 测试矩阵：离线可做 vs 必须开盘/SIM

| 项 | 离线（T0/T1a） | 需要开盘/SIM（T3） |
|---|---|---|
| O2 事务/ownership/多腿/幂等/门控/收敛 | ✅ 全部可做（真实 PG + fake bus/executor） | — |
| O2 真实策略单与成交归属 | 部分（fake 执行器只能断言投递，不产生真实成交） | ✅ SIM 开仓→成交→ownership；SHFE 平今平昨两腿 |
| O2 重启/kill -9 无重复报单 | 可模拟进程重启（测试内重建 supervisor） | ✅ 真实重启后柜台订单唯一、无 EXECUTING 卡死 |
| O4-A 撤单状态机/幂等/迁移/分类 | ✅ 全部可做 | — |
| O4-A 真实撤单（挂单后撤、已成交后撤、外部终端挂单） | 只能 fake | ✅ SIM / 真实 CTP 窗口（用户授权；不可得记 EXEMPT） |
| O4-A 撤单过期后上线 | ✅ 单测（时间注入） | ✅ 可选：离线 5 分钟后上线，确认不执行 |
| O4-B 幂等/并发/前端 | ✅ 全部可做（E2E 隔离 lane） | — |
| O4-C 旧 CLOSE 退役 | ✅ 开关/409/回归 | 可选：旧客户端实调（外部） |
| F-10/roll 例外回归 | ✅ 现有测试 | 真实链路（已在 backlog §1.4） |

红线：离线证据不得记为真实 CTP 验收（与 `test.md` 口径一致）；T3 缺窗口记 `BLOCKED/EXEMPT`，
不判代码失败；P0 跳过需用户书面同意。

---

## 32. 待确认问题（附推荐默认，便于主控直接裁决）

| # | 问题 | 推荐默认 | 影响 |
|---|---|---|---|
| Q1 | 策略指令 TTL | **60s**（与手动一致；迟到 bar 立即过期） | 过期误伤 vs 晚到执行；可配 |
| Q2 | ownership 是否移入同事务 | **是（A1）**；仅当回归风险不可控时才用 A2 + 补偿释放 | O2-A 实现复杂度 |
| Q3 | 撤单单行模型 | **扩 `order_outbox` + `command_type`**（不建新表） | 迁移只加 2 列 |
| Q4 | 撤单 TTL / 最大年龄 | **TTL 3600s + max_age 1800s**（必须 ≤ TTL）+ 过期 P1 告警（迟到撤单无害） | 用户感知、DEAD 触发时机 |
| Q5 | 撤单 ack 时机 | **`router.cancel` 返回即 ACKED**，不等 CANCELLED | 与 §5.2 同源 |
| Q6 | amend 是否本轮迁移 | **否，O4-A2（可选 P1）**；本轮登记“已知例外”（504 不丢单） | 范围/风险 |
| Q7 | `client_request_id` 是否用于撤单 | **否**（`target_order_id` 在途唯一已足够） | 减少一列语义 |
| Q8 | `client_request_id` 唯一范围 | **全局唯一**（跨账号复用视为客户端 bug → 409） | 简单、可诊断 |
| Q9 | 旧 CLOSE 退役方式 | **开关一版后删除**（默认 true → false → 删除） | 兼容窗口 |
| Q10 | 策略 outbox 终态是否自动收敛 intent | **是**（仅 EXPIRED/REJECTED/DEAD 且无 order_id） | 防 EXECUTING 卡死 |
| Q11 | F-10/roll/保护单是否永久例外 | **是**（DB 任务 + gateway 内直接执行） | 与 §26 一致 |
| Q12 | CANCEL 行 `source` 取值 | **沿用目标订单域**（manual→MANUAL，否则 STRATEGY） | 观测聚合 |

**需用户/产品决策的只有 Q9（旧 CLOSE 退役节奏）与 Q5（撤单 ack 语义的用户可见含义）；
其余均有安全默认，主控可直接裁决派发。**

### 32.1 停止/升级条件（命中即回报，不自行扩权）

| # | 命中条件 | 处置 |
|---|---|---|
| STOP-1 | 撤单 outbox 必须重构订单状态机，或必须引入停机 migration（如重命名/迁移 `order_outbox` 主表） | 停止，回报主控；改用方案 C 需另立设计 |
| STOP-2 | O2 的 ownership 无法在不改现有事务模型的前提下与 intent/outbox 同事务（A1 不成立且 A2 补偿释放仍有实质泄漏） | 停止，回报主控 |
| STOP-3 | 旧 CLOSE/F-10/roll 处置需要产品决策且无安全默认（例如要求“同步 CLOSE 也接 outbox 并保持多腿原子”） | 停止，交主控/用户裁决 |
| STOP-4 | 需要新增进程或改部署拓扑（如独立 dispatcher 进程） | 停止，回报主控 |
| STOP-5 | 发现必须改变 `orders.idempotency_key` 占位语义或风控前置顺序才能实现 | 停止，回报主控（违反 INV-O9） |

---

## 33. 非目标（O2/O4）

- 不重写订单状态机、成交投影、`orders.idempotency_key` 占位、对账、风控前置。
- 不改 `_AccountRouter.cancel` / `executor.cancel` 的三件套撤单实现，不改 CTP 适配器。
- 不把 F-10 任务表、`roll_plans`、`protective_orders` 替换为 outbox（§26 永久例外）。
- 不新增进程/部署拓扑；dispatcher 仍在 `trade_gateway`。
- 不启用 LIVE；不改环境判定/账号隔离口径。
- 不做撤单批量接口（一次请求一个 `order_id`；批量未定义）。
- 不做 outbox 跨库/跨账号合并投递。
- 不解决行情消息可靠投递（仍由行情链路自身负责）。
- 本轮不实现，只设计：不写业务代码、不建 migration、不改 compose、不提交。
