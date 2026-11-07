# Wave A1 高风险契约设计（F-82 重复报单 / F-87 权限撤销运行态 / F-78 SSE 频道前缀）

> 状态：待主控/用户确认后派发实现。只做设计，不含实现代码。
> 归属批次：A1-D（architect 设计批）。
> 编号规则：不变量 `INV-<F>-<n>`；验收标准 `A1-<F>-<n>`；批次 `Wave A1-<n>`；开放问题 `D-<F>-<n>`。
> 读取纪律：每个 `Wave A1-*` 小节可独立作为一次会话的交接单，只读本批小节 + 影响面点名的文件。
> 事实来源：代码与运行行为优先于 findings 文本；本页 §0 列出与 findings 描述的差异点。

---

## 0. 事实校正（与 findings 描述不符处以代码为准）

| 编号 | findings 描述 | 当前代码事实（2026-11-07 工作区） | 对设计的影响 |
|---|---|---|---|
| C-1 | F-82「未收盘 forming bar 反复发布」 | `tq_stream._collect_persist_rows` 已拆 `last_closed_ts`/`last_forming_ts`（F-89 修复中），**同一 ts 的 forming 现在只发一次**；但**同一 ts 仍会发两次：先 forming（force 周期）、后 final（下一根出现时 `kl.iloc[-2]`）** | 重复决策的根因从「高频重发」变为「同 ts 两态双发」；修复必须有 final 语义。见 INV-82-1 |
| C-2 | F-82「柜台 submit 不查幂等键」 | `OrderCommand.idempotency_key` 已存在且稳定；`orders.idempotency_key` 已有 UNIQUE；`adapters.submit` 仍无条件下发柜台；`order_projection.upsert_order` 按 `order_id` 合并（同 order_id 覆盖 `order_ref`），不同 order_id 同 key 则触发 UNIQUE 冲突仅告警 | 危险点不是「没有键」，而是**本地投影把重复订单合并成一行，柜台却收到两笔**：DB 行数与证据会掩盖重复。复现与验收必须以柜台委托/OrderRef 为准（见 A1-82-01/02） |
| C-3 | F-87「只改 WebUser + token_version」 | `strategy_core._ensure_account_unchanged` 仅校验**激活账号**未变（5s 节流 / 有订单前必校验），不读 `web_users.status`/`live_enabled`；supervisor 每 2s 拉一次 `ACTIVE_STATUSES`，DB 置 STOPPED 会在 ≤2s 内 cancel 实例任务 | 修复可复用既有轮询机制，不需要新进程；但任务 cancel 前仍有报单窗口 → 必须加出口校验（INV-87-3） |
| C-4 | F-78「stream.py:63 订阅无前缀」 | 生产侧 `MessageBus.publish` 一律 `f"{settings.redis_key_prefix}:{name}"`（默认 `autotrade`）；SSE 直接 `pubsub.subscribe(*requested)` 订阅裸名 → 订阅到不存在的频道，零消息 | 修复点在 SSE 订阅侧；前端契约（逻辑名）保持不变即可零前端改动 |
| C-5 | 「交易时段判定」 | `trading_sessions.py` 只有宽窗口 `in_trading_window`（日盘 08:55-15:05、夜盘 20:55 起延到 23:05/01:05/02:35），**明确不处理节假日**，也没有「日盘三小节」概念。前端 `frontend/src/lib/trading_sessions.ts::tradingSpans` 已有精确时段（商品日盘 09:00-10:15/10:30-11:30/13:30-15:00；CFFEX 09:30-11:30/13:00-15:00；夜盘三档；无夜盘清单），但 CFFEX 未区分国债 15:15，且后端 Python `NO_NIGHT` 缺 `jd/fb/bb/lh/lg/UR/PK/CJ`；`CY/rr` 实际有 23:00 夜盘，`PL/bz/op` 也按 23:00 处理 | **需要精确 session 表**；`in_trading_window` 只保留给行情重连门控，**禁止**用于下单/PENDING 判定（15:00-15:05 会被误判可交易）。见 §1A.5、INV-82-14 |
| C-6 | 「ATR14」 | `StrategyRuntime._atr` 是最近 20 根 TR（`max(H-L, abs(H-C), abs(L-C))`）的简单平均，不是 Wilder ATR14；历史不足时返回 `Decimal("1")` 兜底 | PENDING 新增 `atr14_at_signal` 快照，不得用 `_atr` 的 `1` 兜底参与 gap 检查（会静默放行任意跳空）；普通信号 sizing 路径不动 |
| C-7 | 「成交价基准」 | `SignalPipeline.process` 固定 `price = Decimal(bar.close)`，`limit_price = _bar_close(bars, contract)` | PENDING 执行必须新增显式 `price` 参数；首价 = 下一根 final bar 的 `open`，不能用该 bar 的 `close`（否则等于再延迟一个周期） |
| C-8 | 「持久化顺序」 | `strategy_core._consume_worker` 当前先 `publish_order_command`，后处理 `save_state` | PENDING 必须改为「先持久化状态成功，后 publish 订单」；否则「订单已发、状态未落库」窗口会在重启后重发（INV-82-11） |
| C-9 | 「信号观测落库」 | `signal.outcome` 只 `publish` 到 Redis 供 SSE，未写 `signals` 表；`signals` 表当前无写入点 | PENDING 验收只用 `risk_events` + `audit_log` + `strategy_logs` + `strategy_pending_signals`，**不得**依赖 `signals` 表 |
| C-10 | 「state 归属」 | `strategy_instances.state` 是用户策略 `ctx.state`，`save_state` 每根 bar **整体覆盖** | PENDING 不得寄生在用户 state（可被用户 `clear`/覆盖、无唯一索引、不可审计）；必须独立表（§1A.4） |
| C-11 | 「沙箱边界」 | `sandbox.py`：`--unshare-net`、清空环境、无 DB/Redis 凭证；worker 仅通过 JSONL 收发 | PENDING 的唯一持久化写点只能是父进程 `strategy_core`；沙箱内 `runtime.pending` 只是镜像 |
| C-12 | 「时间口径」 | `tq_stream._to_beijing` 产出**北京 naive datetime**；`datetime.now()` 在容器 `TZ=Asia/Shanghai` 下也是 naive 本地时间 | PENDING 的时间比较统一用 naive 本地时间，**禁止**再 `astimezone`/`+8`；bar.ts 与 `datetime.now()` 可直接比较 |

**F-82 追加事实（影响复现与范围）**：
- 消费链路有两个入口：`strategy_core.StrategySupervisor`（`--from-db`，生产路径）与 `strategy_core.run_shadow`（单实例 legacy 路径）。两者都直接把 bar 交给 `ShadowEngine.on_bar`，无去重。
- `StrategyRuntime._append` 对同 ts 的 bar 是「替换最后一根」，**不阻止 `on_bar` 被再次调用**。
- `StrategyRuntime.recover()` 在 RECOVERING 启动时会用最后一根 bar 再调一次策略 → 进程/容器重启本身就是一条重复报单候选路径（不是只有行情侧）。
- `signal_pipeline.process` 只用组合净敞口做预检；**报单在途未成交时本地持仓仍为空**，同一方向的第二条信号会再次通过预检。

---

## 1. F-82 重复报单（P0 候选，先复现）

### 1.1 背景与目标（一句话）

让「一根 bar 的一次决策」在发布、策略、出口三层都只对应至多一个真实柜台委托。

### 1.2 复现方案（先复现，再定级；不得以静态候选直接判 P0）

复现分四级，前一级不成立就不进入下一级；每级证据落 `backend/data/acceptance/f82-<date>/`。

**R-0 契约核对（已完成，非运行证据）**：见 §0 事实校正。静态核对只能证明「代码没有防线」，不能证明「生产真的重复报单」。

**R-1 发布侧计数（10 分钟，零改动）**：旁听 Redis，统计同一 `(symbol, interval_minutes, ts)` 的发布次数与 `close` 是否变化。

```bash
set -a; source .devcontainer/.env; set +a
docker compose -f .devcontainer/docker-compose.devcontainer.yml exec -T redis \
  redis-cli -a "$REDIS_PASSWORD" --no-auth-warning psubscribe 'autotrade:md.bar.*' \
  | tee /tmp/f82-bars.log
# 判定：同一 ts 出现 ≥2 次，且第一次与第二次 close/volume 不同 → forming+final 双发成立
```

**R-2 消费侧确定性复现（单测级，证明「无去重」）**：用 `tests/processes/test_strategy_core_account_binding.py` 同款 `FakeSandbox/FakeBus`，向 `_consume_worker` 连续喂两条同 ts bar，断言 `bus.published` 中出现 2 条 `trade.order` 指令。此步只证明消费侧无防线，**不作为 P0 判据**。

**R-3 端到端柜台侧复现（P0 判据）**：SimNow 交易时段，起一个 SIM 实例，向总线人工注入「同 ts 两条 bar（forming 值 + final 值）」：

```bash
docker compose -f .devcontainer/docker-compose.devcontainer.yml exec -T redis \
  redis-cli -a "$REDIS_PASSWORD" --no-auth-warning \
  publish autotrade:md.bar.rb '{"symbol":"rb","contract":"rb2701","interval_minutes":1,"ts":"<T>","open":"...","high":"...","low":"...","close":"<c1>","volume":"...","open_interest":"..."}'
# 再发一次同 ts、close=<c2>（模拟 final）
```

判定（任一即 REPRODUCED）：
1. trade_gateway 日志同一 `(contract, direction, offset, quantity)` 在 ≤1s 内出现 2 条 `执行指令:`；或
2. 柜台委托查询/SimNow 客户端出现 2 个不同 `OrderRef` 且属性相同；或
3. `orders` 表同一 `idempotency_key` 对应的 `order_ref` 被覆盖（旧 OrderRef 消失）且柜台有 2 笔。

> **证据陷阱（必须写进报告）**：`orders` 表按 `order_id` upsert 合并重复订单，`SELECT count(*)` 恒为 1，**不能**用行数否定重复；必须引用柜台侧委托/OrderRef 或 gateway `执行指令` 日计数。

**R-4 生产观察（无需注入，可选）**：真实交易时段按 `执行指令` 日志做时间窗聚类（同 contract/方向/数量 ≤2s 内多条），与柜台当日委托笔数比对。若无法判定，以 R-3 结论为准。

**复现结论分流（写进复现报告，主控据此定级）**：
- R-1 双发 + R-3 两笔委托 → F-82 = P0，执行 Wave A1-2/3/4 全量。
- R-1 双发但 R-2 显示策略在该 bar 上不产信号 → 降为 P1「防御缺口」，仍需做出口幂等（便宜且覆盖重启路径），forming 过滤按 P1 做。
- R-1 无双发但 R-2 成立（例如 only-final 环境）→ 仍存在「重启 recover 重复」与「跨信号重复」风险，出口幂等列为 P1 必做，发布侧 final 语义按 P1 排期。

### 1.3 forming / finished 语义与合法重复边界

| 概念 | 定义（可检验） |
|---|---|
| forming bar | `ts` 为 bar 起始时间（tqsdk START 约定）；OHLCV 未定稿，值可变化；同一 ts 允许多次发布 |
| finished（final）bar | `ts` 相同但 OHLCV 已定稿；每根至多发布一次最终值，允许重发但内容必须等价 |
| 决策点 | 「一个 `(instance_id, symbol, interval_minutes, final bar ts)` 至多触发一次策略 `on_bar` 决策」 |

| 场景 | 合法？ | 期望行为 |
|---|---|---|
| 同 ts 多次 forming（值变化） | 合法 | 允许用于展示/最新价；**不得触发策略决策** |
| 同 ts 先 forming 后 final | 合法 | forming 更新缓存，final 触发且仅触发一次决策 |
| 同 ts final 重发（内容相同） | 合法 | 决策层去重吞掉 |
| 同 ts final 重发（内容不同） | 非法（数据错误） | 保留首个 final 决策，写 P1 风险事件/告警，不得二次决策 |
| 跨 ts 内容相同 | 合法 | 正常决策 |
| 同一 `signal_id` 产生第二笔真实委托 | 非法 | 出口按 `idempotency_key` 抑制（`round_id` 不同的追单不算） |
| 同一 bar ts、不同 `reason` 产生两个 signal | 非幂等重复（不同意图） | 仍被「每 final ts 一次决策」限制，一个 bar 只能产出一批意图 |

### 1.4 不变量

- **INV-82-1** 实时 bar payload 必须携带显式状态 `final: bool`；缺失即视为「非终态」，策略不得据此决策（fail-closed）。
- **INV-82-2** 策略引擎对同一 `(symbol, interval_minutes, final ts)` 至多调用一次用户策略；跨进程重启后仍成立（去重水位持久化）。
- **INV-82-3** 同一 `idempotency_key` 在 `orders` 表至多对应一个柜台委托；重复指令必须被出口拒绝且留下可检索记录。
- **INV-82-4** 出口拒绝重复时，不得抛异常拖垮订阅循环，也不得静默：必须发状态回执 + 风险事件/审计。
- **INV-82-5** 非法重复（同 ts final 内容不同、同 key 二次委托）必须可观测：日志含 `instance_id/signal_id/idempotency_key/order_id`，指标可统计。
- **INV-82-6** 组合净敞口预检不得被当作防重手段；防重必须在上述三层独立成立。

### 1.5 影响面（模块/表/接口/进程/前端）

| 层 | 位置 | 改动性质 |
|---|---|---|
| 行情发布 | `processes/tq_stream.py`（`_bar_payload`/`_collect_persist_rows`/`_persist_row`） | payload 增 `final`；保证每根 bar 的 final 至少发布一次（含收盘末根） |
| 总线协议文档 | `trading/infrastructure/messaging/bus.py` docstring | 写明 `md.bar` 的 `final` 语义与合法重复边界 |
| 策略宿主 | `processes/strategy_core.py`（`_consume_bars`、`run_shadow`） | 透传 `final`；missing → 非终态；订阅侧不做业务去重 |
| 沙箱协议 | `sandbox_protocol.py`（`bar_to_payload`/`bar_from_payload`） | 透传 `final`（缺省 False） |
| 策略引擎 | `trading/application/strategy_runtime.py`（`on_bar`/`_append`/`recover`/state） | forming 只更新缓存；final 按水位去重；水位持久化 |
| 领域对象 | `trading/application/dtos.py::Bar` | 新增 `final: bool = True`（默认 True 仅服务回测/历史构造；实时入口必须显式传） |
| 出口 | `processes/trade_gateway.py`（`_consume_orders`） | 提交前按 `idempotency_key` 占位/查重；重复 → 状态回执 + 事件，不下发柜台 |
| 投影 | `trading/application/order_projection.py` | 不再承担「合并重复订单」职责；新增占位插入路径（沿用唯一约束） |
| 总线 payload | `trading/infrastructure/messaging/bus_order_port.py::command_to_payload` | 增 `idempotency_key`（发送端生成，接收端校验一致） |
| DB | `orders`（已有 `unique(idempotency_key)`）、`risk_events`、`audit_log` | 无 migration（复用现有表/约束） |
| 前端 | 无必改；若出现新状态值需保证前端不崩 | 建议不新增订单状态枚举（见 §1.8） |

改动顺序：发布侧 → 宿主/沙箱透传 → 引擎去重 → 出口占位。前三者必须同批上线（见 §1.8）。

### 1.6 责任层与契约（谁生成/谁去重/谁校验）

| 责任 | 归属 | 契约 |
|---|---|---|
| 生成 `signal_id` | `domain/model/signal.py`（已有：`instance / symbol / direction / ts / reason`） | 保持确定性；不得引入随机量（否则出口幂等失效） |
| 生成 `idempotency_key` | `OrderCommand`（已有：instance+signal_id+方向+开平+合约+round_id） | 追单每轮 `round_id` 必须唯一；重试必须换 round_id，不得复用 |
| 标记 forming/final | 行情发布侧（`tq_stream`，当前唯一 bar 发布者） | payload 必带 `final`；收盘末根必须有 final；无法判定时不得冒充 final |
| 策略决策去重 | `StrategyRuntime` | 水位 `(symbol, interval) → last_final_ts`，写入 `state` 随实例持久化；`bar.ts <= 水位` 直接丢弃 |
| 出口校验（兜底） | `trade_gateway` | 以 `idempotency_key` 做 DB 占位（`INSERT ... ON CONFLICT (idempotency_key) DO NOTHING`）；未插入即重复 → 拒绝下发 |
| 观测 | gateway + risk_events | 重复：`status=ERROR`、`msg` 以 `DUPLICATE_ORDER:` 开头、`risk_event` 规则 `DUPLICATE_ORDER_SUPPRESSED` |

### 1.7 失败路径（fail-closed 优先）

| 步骤 | 失败 | 行为 |
|---|---|---|
| 发布侧判定终态 | 收盘边界/休市/异常导致无法确定 | 不发布 final，写 WARNING + 指标；宁可该根不决策，不得把 forming 标成 final |
| 策略引擎收到缺 `final` | 旧发布端/坏消息 | 视为非终态：只更新缓存不决策；首次出现时写 `BAR_SCHEMA_MISSING_FINAL` 风险事件（P1）并 ERROR 日志（避免静默停摆） |
| 去重水位读不到（DB/state 异常） | 启动恢复失败 | 拒绝启动该实例并置 STOPPED + 审计（不得「从零水位」继续跑，会重放历史） |
| 出口占位插入 | DB 不可用 | **拒绝报单**，发 `status=ERROR, msg=IDEMPOTENCY_STORE_UNAVAILABLE`，写告警；不得先下发柜台再补记 |
| 出口占位成功、柜台下发失败 | CTP 断连/拒绝 | 保留 PENDING/REJECTED 行，交由既有重启对账处理；不得删除占位行 |
| 检测到非法重复（同 ts final 内容不同） | — | 保留首个决策，写 P1 风险事件 + 日志 |
| 复制抑制 | — | 只抑制，不重放；不等待原订单终态（若需等待属实现细节，但不得阻塞订阅循环） |

### 1.8 兼容 / 迁移 / 回滚

- **payload 兼容**：新增 `final` 字段对旧消费者是未知字段（忽略），无破坏；但对新消费者，旧发布端缺字段 → 按 INV-82-1 fail-closed。因此**发布侧与消费侧必须同一镜像、同批重启**（10 服务共用镜像，作 compose 整体重建即可）。
- **发布约束**：Wave A1-2（发布侧）与 A1-3（消费侧）不得分批上线；如必须滚动，先上消费侧会让策略停摆，先上发布侧会继续重复——两种顺序都不可接受，**同批**。
- **DB**：不新增列/表，无 migration；`orders.idempotency_key` 唯一约束已有。若历史存在重复 key（不可能，约束在），启动时无需清理。
- **状态值兼容**：不使用新订单状态枚举，重复回执用 `status=ERROR` + `msg` 前缀，避免前端未识别状态导致展示异常。
- **回滚**：回滚代码即恢复旧行为（重复风险回归），无数据副作用；占位行在回滚后成为普通 PENDING 订单，由既有对账清理。
- **与 F-89 的关系**：F-89（本批实现中）保证落盘 key 拆分；F-82 只在其上增加 final 语义。若 F-89 实现改变了 `_persist_row` 的调用次数，Wave A1-2 必须以落地后的代码为准重排触发点（设计不预设行号）。

### 1.9 验收矩阵

| 编号 | 验收项 | 执行方式 | 判定 |
|---|---|---|---|
| A1-82-01 | 复现（发布侧） | §1.2 R-1 命令，≥60s 采样 | 报告给出同 ts 发布次数与两次 close 差异；证据 `backend/data/acceptance/f82-<date>/bars.*` |
| A1-82-02 | 复现（柜台侧） | §1.2 R-3，SimNow 时段；证据含柜台委托/OrderRef | 重复成立（2 笔）或明确 BLOCKED(时段)/NOT_REPRODUCED 并写静态防线结论 |
| A1-82-03 | forming 不决策 | `pytest backend/tests/application/test_strategy_runtime.py -k forming` | 同 ts forming×2 + final×1，只产生 1 批 outcomes/订单 |
| A1-82-04 | final 重发去重 | 同上 `-k duplicate_final` | 同 ts final×2 → 决策 1 次；水位持久化后重启再喂 → 0 次 |
| A1-82-05 | 出口幂等 | `pytest backend/tests/processes/test_trade_gateway.py -k idempot` | 同 key 第二次 → 不下发、回执 `DUPLICATE_ORDER:`、risk_event=1 |
| A1-82-06 | 端到端回归 | 注入同 ts 两条 bar（SIM）→ 柜台委托数 | 柜台委托数 == 1；gateway 日志 `执行指令` 1 条 |
| A1-82-07 | 重启路径 | 停/起 strategy_core（实例 RUNNING）→ 观察 recover 后报单 | 同 bar 不产生第二笔；若产生必须被 A1-82-05 抑制 |
| A1-82-08 | 回归 | `bash scripts/agent/test.sh r1` | `0 failed, 0 error` |
| A1-82-09 | 观测 | SQL：`SELECT count(*) FROM audit_log WHERE action LIKE 'order.duplicate%'` / `risk_events` | 与注入次数一致；无静默 |

### 1.10 本项非目标

- 不做组合级净敞口重构、不做「一策略一合约」约束。
- 不解决 F-83（品种级价格触发）与 F-80（md:last 双写）。
- 不改追价算法语义（`round_id` 多轮合法性保持不变）。

---

## 1A. F-82 补遗：final 后不可交易的 PENDING 执行（Wave A1-6）

> 本节是用户已确认边界（§8 的 D-82-5/6/7）的设计展开，不是新发现问题。
> 读取纪律：实现本批只读本节 + §0 的 C-5..C-12 + §1A.3/1A.4/1A.6 点名的代码位置。

### 1A.1 背景与目标（一句话）

让「最后一根 final bar 产生的信号」在不可交易时以可审计、可恢复、幂等的 PENDING 形态跨 session 存活，并在下一可交易小节首价通过跳空保护后至多执行一次。

### 1A.2 概念边界：`final` 不等于可成交

| 概念 | 定义 | 判定来源 | 用途 |
|---|---|---|---|
| final | 该 bar 的 OHLCV 已定稿 | A1-2 payload `final=true` | 允许触发策略决策（A1-2/3 已定） |
| tradable | 信号 bar 定稿时刻该品种处于可下单 session | `is_tradable(symbol, moment=bar.ts+interval)` 精确 session 表（§1A.5） | 决定「立即执行」还是「PENDING」 |
| first_price | 下一可交易小节首根 final bar 的 `open` | 行情数据驱动，不预测日历 | gap 检查与限价基准 |

判定矩阵：

| final | tradable | 行为 |
|---|---|---|
| false | 任意 | 不触发策略决策（INV-82-1）；PENDING 不推进 |
| true | true | 立即走 `SignalPipeline`（现行为） |
| true | false | 创建/更新 PENDING，不调用 `SignalPipeline`、不下单 |
| true | 未知（session 表缺品种/数据异常） | **fail-closed 视为不可交易** → PENDING，写 `PENDING_SESSION_UNKNOWN`（P2 WARNING）；最多延迟一根 bar，不得在休市发单 |

关键结论：**收盘最后一根 final 在收盘后到达时，`tradable` 必须为 false**。`trading_sessions.in_trading_window` 的宽窗口到 15:05，会把「15:00 收盘后到达的 final」误判为可交易并立即下废单；因此不能复用它（C-5、INV-82-14）。

### 1A.3 不变量

- **INV-82-7（不丢弃）** 任一 `final=true` 的信号，若产生时 `tradable=false`，必须在同一决策周期内落库为 PENDING；不得丢弃、不得立即下单、不得只写日志。
- **INV-82-8（快照冻结）** PENDING 创建时冻结：`signal_id`、`signal_ts`、`signal_bar_close`、`contract`、`interval_minutes`、方向、止损/止盈/移动止损参数、`atr14_at_signal`、gap 阈值配置、`account_id`、策略版本。执行时不得重算这些值（风控/组合状态用执行时点值，见 §1A.6）。
- **INV-82-9（至多一次）** 同一 PENDING 只在「更新的 final bar」到达时执行一次，至多产出一批订单；订单沿用原 `signal_id` 生成的 `idempotency_key`。跨进程重启、重复恢复、重复 bar 均不得产生第二笔真实委托（A1-3 水位 + A1-4 出口占位双重保证）。
- **INV-82-10（gap fail-closed）** 首价缺失/无效、gap 超阈值、gap 不可判定（ATR 与 pct 均不可用）→ **一律不下单**，且必须写 `risk_events`；禁止静默丢弃或降级为「按信号 bar close 下单」。
- **INV-82-11（先落库后发布）** PENDING 状态变更（创建、EXECUTING、终态）必须先 DB 提交成功，之后才允许 `publish trade.order`；DB 失败时不得发布订单，实例置 RECOVERING 并写风险事件。
- **INV-82-12（重启保留 vs 主动停止取消）** 进程崩溃/容器重启/实例 RECOVERING → ACTIVE PENDING 保留并从 DB 恢复；用户主动 stop、权限撤销、账号切换 → 该实例 ACTIVE PENDING 全部置 `CANCELLED`，重启后不得执行。
- **INV-82-13（DB 是唯一真相）** PENDING 的权威状态只在 `strategy_pending_signals` 表；沙箱 `runtime.pending` 与 `strategy_instances.state` 均只是镜像/缓存。DB 读取失败时拒绝启动实例（fail-closed），不得以空 PENDING 启动。
- **INV-82-14（final/tradable 正交）** `final` 只表示数据定稿，不表示可成交；任何下单门控必须使用精确 `is_tradable`，不得使用 `in_trading_window` 宽窗口，也不得用「bar 已 final」代替。
- **INV-82-15（账号隔离）** PENDING 必须记录 `account_id`（非 SHADOW）与 `instance_id`；执行前校验实例绑定账号未变。账号变化按 INV-82-12 取消，禁止用新账号执行旧账号的 PENDING。
- **INV-82-16（多 PENDING 确定性）** 同一实例同一品种**同一合约**至多一个 `PENDING/EXECUTING` 记录（部分唯一索引）；同向同合约新信号按 D-82-8 合并，反向新信号必须把旧记录置 `SUPERSEDED`；换月后的新合约视为独立意图（不得被同向合并吞掉），旧合约执行时校验失效后 `DISCARDED`。规则幂等、可单测。

### 1A.4 数据模型：状态存放位置选择与理由

| 方案 | 能否跨重启 | 可审计/可查询 | 幂等约束 | 与用户 state 隔离 | 结论 |
|---|---|---|---|---|---|
| `strategy_instances.state` JSONB | 是（`save_state` 已有） | 否（整体 JSONB，无法 SQL 检索） | 无法建唯一索引 | **否**（`ctx.state` 用户可清空/覆盖） | **不采用**（C-10） |
| Redis（key / stream） | 否（无 AOF 保证；pub/sub 不持久） | 弱 | 需自建 | 是 | **不采用**（最多做唤醒通知） |
| 新表 `strategy_pending_signals` | 是 | 是 | 是（唯一索引） | 是 | **采用**（唯一真相） |
| 沙箱 `runtime.pending` 内存 | 否 | 否 | — | 是 | 仅作运行镜像；启动时由父进程注入，事件时回传变更 |

**表结构（建议）**：

| 列 | 类型 | 说明/约束 |
|---|---|---|
| `id` | bigserial PK | — |
| `pending_id` | varchar(64) UNIQUE | `pnd-<uuid>`，日志/审计引用 |
| `instance_id` | varchar(64) NOT NULL, index | 实例隔离 |
| `owner_id` | int NULL | 用户维度（历史实例可能为空，按现有 fail-closed 口径） |
| `account_id` | int NULL | 非 SHADOW 必填（INV-82-15） |
| `strategy_version_pk` | int NULL | 创建时版本快照 |
| `signal_id` | varchar(32) NOT NULL, UNIQUE | 与原 `Signal.signal_id` 一致；出口幂等键复用 |
| `symbol` / `contract` | varchar(32) NOT NULL | 创建时 `_normalize_contract` 后的可下单合约 |
| `interval_minutes` | int NOT NULL | 触发周期 |
| `direction` | varchar(8) NOT NULL | LONG/SHORT |
| `intent_hint` | varchar(16) NOT NULL | 创建时组合净敞口预判：OPEN/CLOSE/UNKNOWN（仅观测，执行时重算） |
| `signal_ts` | timestamptz NOT NULL | 原信号 bar ts（**不是**执行时刻） |
| `signal_bar_close` | numeric NOT NULL | 信号 bar close |
| `atr14_at_signal` | numeric NULL | ATR14 快照；NULL 表示不可得 → fallback pct |
| `gap_atr_mult` | numeric NOT NULL | 生效配置快照 |
| `gap_pct` | numeric NOT NULL | 生效配置快照 |
| `stop_loss` / `take_profit` | numeric NULL | 原信号快照 |
| `trailing_mode` / `trail_distance` | varchar(16) / numeric NULL | 原信号快照 |
| `status` | varchar(16) NOT NULL, index | 见状态机 |
| `first_price` | numeric NULL | 执行时写入 |
| `gap_abs` / `gap_ratio` | numeric NULL | 执行时写入（证据） |
| `gap_mode` | varchar(8) NULL | `ATR` / `PCT` / `UNVERIFIABLE` |
| `order_ids` | text NULL | 逗号分隔的本地 `BUS-...`/柜台回执 |
| `reason` | text NULL | 终态原因 |
| `risk_rule` | varchar(32) NULL | 对应 risk_event rule |
| `expires_at` | timestamptz NOT NULL | 无行情兜底上限；默认 `created_at + 10 自然日`（D-82-10 待确认） |
| `created_at` / `updated_at` | timestamptz NOT NULL | — |

约束与索引：

```sql
-- 幂等：同一 signal 只能有一条
UNIQUE (signal_id);
-- 同一实例同一品种同一合约至多一个活动意图（INV-82-16；含 contract 以允许换月后新合约独立挂起）
CREATE UNIQUE INDEX uq_pending_active
  ON strategy_pending_signals (instance_id, symbol, contract, direction)
  WHERE status IN ('PENDING', 'EXECUTING');
CREATE INDEX ix_pending_instance_status ON strategy_pending_signals (instance_id, status);
CREATE INDEX ix_pending_expires ON strategy_pending_signals (expires_at) WHERE status = 'PENDING';
```

状态机（单向，除显式重试外无回边）：

```
PENDING ──下一根 final bar + gap 通过──> EXECUTING ──订单已交出口──> EXECUTED
   │                                        └──pipeline 拒绝──────> REJECTED
   ├──gap 超限/不可判定/合约失效────────────> DISCARDED
   ├──首价无效（未到 expires_at，等下一根）──> PENDING（自环）
   ├──无行情超过 expires_at──────────────────> EXPIRED
   ├──实例主动 stop/权限撤销/账号切换────────> CANCELLED
   └──同向合并或反向替代─────────────────────> SUPERSEDED
```

> 表名与列名是实现建议，最终以实现角色的 migration 为准；**不改** `signals` 表（C-9），**不改** `orders` 表（A1-4 已有 `unique(idempotency_key)`）。

### 1A.5 精确 session 判定（结论：需要精确表，不能复用宽窗口）

- 新增 `is_tradable(symbol: str, moment: datetime) -> bool`，放在 `trading/infrastructure/trading_sessions.py`，只读、无 IO、可单测。
- 时段数据来源两层：
  1. **静态表**：对齐前端 `tradingSpans`，并修正 C-5 的两处差异——CFFEX 国债（`T/TF/TS/TL`）日盘收盘 15:15；无夜盘清单补齐 `jd/fb/bb/lh/lg/UR/PK/CJ`、`AP/SF/SM/WH/PM/RI/LR/JR/RS`、`si/lc/ps/pd/pt`；`CY/rr/PL/bz/op` 按 23:00 夜盘。
  2. **DB 覆盖**：`instruments.sessions` JSONB 已存在（`models.py:57`）但当前无读写点；非空时优先。本批不强制回填，允许静态表兜底。
- 时段结构复用 domain `TradingSession(start: time, end: time)`（`instrument.py:41`），`start > end` 表示跨午夜夜盘。
- 判定口径：
  - `moment = bar.ts + timedelta(minutes=interval_minutes)`（bar 的**结束时刻**），不是 `datetime.now()`。理由：回测/注入/实盘同构（架构原则①），且 `bar.ts + interval` 正是 final bar 的定稿时刻；用真实时钟会让历史注入/回测结果依赖运行时刻，不可测。
  - `moment` 用 naive 北京本地时间（C-12），与 `bar.ts` 同口径；禁止 `astimezone`/`+8`。
  - **半开区间 + 跨午夜**：`t = moment.time()`；
    - `session.start <= session.end`：`tradable = start <= t < end`；
    - `session.start > session.end`（夜盘跨午夜）：`tradable = t >= start or t < end`。
    收盘时刻（15:00/23:00/01:00/02:30/11:30/10:15）本身**不可**下单；因此 `bar.ts+interval == session.end` 的最后一根必为 `false`，进入 PENDING。不要直接复用 domain `TradingSession.contains`（它是 `<=` 闭区间，用于展示/回测坐标），需新增开区间判定。
  - 集合竞价归入 session 起点（商品 08:55/20:55，CFFEX 09:25；实现时以交易所规则核对）。
  - 未知品种 / 时段为空 → `false`（fail-closed，PENDING + WARNING）。
- **不需要节假日日历**：节假日没有 final bar → 不会产生信号；PENDING 的「下一可交易小节」由下一根 final bar 数据驱动（§1A.6），跨周末/节假日天然正确。session 表只回答「信号时刻能否立即下单」。
- 该判定同时覆盖盘中休盘（10:15-10:30、11:30-13:30）：10:14 的 1m 信号 `moment=10:15` → `false` → PENDING 到 10:30 首根 bar；11:29 的 1m 信号 `moment=11:30` → `false` → PENDING 到 13:30。这正是「下一可交易小节」语义。
- `in_trading_window` 保留现状（`md_gateway`/`account_service` 用于重连退避），**不得**被 PENDING/下单调用。

### 1A.6 精确执行流程

**创建（final ∧ ¬tradable）**

1. `tq_stream` 发布 final bar（A1-2）；`strategy_core._consume_bars` 转发沙箱；`StrategyRuntime.on_bar` 按 A1-3 水位对 `(symbol, interval, final ts)` 去重。
2. 策略 `on_bar` 产出 `Signal`（用户代码或内置策略；`signal.ts` = 当前 bar ts）。
3. 对每条 signal：`is_tradable(signal.symbol, bar.ts + timedelta(minutes=bar.interval_minutes))`（§1A.5；不是 `datetime.now()`）。
4. 若 `tradable=true` → 现有 `SignalPipeline.process` 路径（不变）。
5. 若 `tradable=false/未知` → 计算并冻结快照（INV-82-8），加入 `runtime.pending`；**不调用** `pipeline.process`、不产生 order。
6. 沙箱 `_event` 回传 `pending_ops`（`{op:"create", ...}`）；父进程在 `_consume_worker` 中**先** `apply_pending_ops` + `save_state` 成功，**后** publish orders（本步无 orders）。DB 失败 → 不继续，实例 RECOVERING + `PENDING_STORE_UNAVAILABLE`。

**执行（下一根 final bar）**

7. 同一 `(symbol, interval)` 的下一根 final bar 到达，且 `bar.ts > pending.signal_ts`，且 `is_tradable(symbol, bar.ts + interval) = true` → 触发；若该 bar 的定稿时刻仍不可交易（异常 bar/休盘边界），保持 PENDING 等下一根。不要求跨 session：若 session 表保守导致同 session PENDING，最多延迟一根，不会永久挂起。
8. 从 `runtime.pending` 取该品种唯一 ACTIVE 记录；校验：
   - `contract` 仍是该品种可交易合约（`is_contract_of` + 未到期/未换月；换月映射用现有 `contract_chain`/主力服务）→ 否则 `DISCARDED` + `PENDING_CONTRACT_INVALID`。
   - `account_id` 与运行期绑定一致（现有 `_ensure_account_unchanged` 已有 5s/下单前校验）→ 否则实例停止 + `CANCELLED`。
9. 首价 `first_price = bar.open`；若为空/0/非有限 → 不下单，PENDING 保持 `PENDING` 等下一根；连续无效到 `expires_at` → `EXPIRED`。
10. gap 检查（§1A.7）。拒绝 → `DISCARDED` + `PENDING_GAP_EXCEEDED`/`PENDING_GAP_UNVERIFIABLE`。
11. 通过 → 用原快照重建 `Signal`（`ts=signal_ts`、`signal_id` 不变、止损/止盈原值），调用 `SignalPipeline.process(..., price=first_price, atr=(atr14_at_signal or execution_atr))`：
    - pipeline 依据**执行时点**组合状态裁决开/平、sizing、风控（策略意图不变，组合裁决可变）。
    - sizing 的 ATR：优先用 `atr14_at_signal`；若为 NULL（PCT 模式），用执行时 `_atr(symbol, interval)` 作为 `execution_atr`，并在 outcome 标记 `atr_source=EXECUTION`；**不得**用 `1` 当 ATR。
    - 结果 `EXECUTED` → PENDING `EXECUTING`；`REJECTED/SIZED_OUT/IGNORED` → PENDING `REJECTED`，写 outcome/audit。
12. 沙箱回传 `pending_ops`（`transition:PENDING→EXECUTING`）与 orders；父进程**先**落库 `EXECUTING` + `order_ids`，**后** `publish trade.order`（INV-82-11）。
13. 出口（A1-4）按 `idempotency_key` 占位/查重；重复 → 回执 `DUPLICATE_ORDER:` + 风险事件，PENDING 以出口结果为准置 `EXECUTED`（已有一笔同 key 订单），不得再发。
14. **本根 bar 的新信号**：仅当 PENDING 执行结果为 `EXECUTING/EXECUTED` 时，本根策略又产出同合约同向 signal → 标记 `IGNORED`（reason=`PENDING_ALREADY_EXECUTED`），避免「在途未成交 + 本地持仓为空」导致双开；反向 signal 正常走 pipeline（可能触发平仓）。若 PENDING 被 `DISCARDED/REJECTED`，本根新信号按正常路径独立裁决。

**同向/反向多 PENDING**

- 同向**同合约**新信号：按 D-82-8 合并（推荐保留最早，`SUPERSEDED` 新记录或直接不插入）；不产生第二个活动意图。
- 反向新信号：旧 ACTIVE 置 `SUPERSEDED`，新记录插入（同一事务），保证净敞口意图唯一。
- **换月（不同 contract）**：不复用同一条 PENDING；旧合约记录独立保留，执行时校验失效 → `DISCARDED` + `PENDING_CONTRACT_INVALID`；新合约信号可新建 PENDING 并正常执行（唯一约束含 `contract`）。

### 1A.7 跳空保护与 ATR 口径

**公式**

```
gap_abs   = abs(first_price - signal_bar_close)
gap_ratio = gap_abs / signal_bar_close          # signal_bar_close > 0
ATR 模式:  拒绝 ⇔ gap_abs > max_gap_atr_mult * atr14_at_signal
PCT 模式:  拒绝 ⇔ gap_ratio > max_gap_pct
```

- 严格大于才拒绝；等于阈值放行。
- 阈值优先级：策略 `params.pending_gap.*` > 品种 `instruments.gap_limits` JSONB（新增列，D-82-12） > 全局默认（`max_gap_atr_mult=1.0`、`max_gap_pct=0.005`）。
- ATR 快照：使用信号 bar 及之前历史计算 **ATR14**（推荐 Wilder；若实现选 SMA14 必须在代码/测试写死，不得两套口径混用）。历史不足 14 根、ATR≤0、非有限 → `atr14_at_signal=NULL` → PCT fallback。
- PCT fallback 也需 `signal_bar_close>0` 且 `first_price>0`；否则 `gap_mode=UNVERIFIABLE` → `DISCARDED` + `PENDING_GAP_UNVERIFIABLE`（INV-82-10）。
- 风险事件 detail 必须含：`pending_id/signal_id/symbol/contract/direction/signal_ts/signal_bar_close/first_price/atr14_at_signal/gap_abs/gap_ratio/gap_mode/threshold`。
- 平仓豁免：实际裁决为 `CLOSE*` 时是否仍做 gap 检查见 D-82-9；推荐**豁免**（风控优先，避免该平不平），并在 detail 记录 `intent=CLOSE`。
- 止损方向校验（仅 `stop_loss` 非空时）：多头要求 `stop_loss < first_price`，空头 `stop_loss > first_price`；不满足 → `DISCARDED` + `PENDING_STOP_INVALID`（避免跳空后止损价落在错误一侧）。

### 1A.8 与 A1-2 / A1-3 / A1-4 的关系与上线顺序

| 依赖 | 关系 | 若不满足 |
|---|---|---|
| A1-2 final 语义 | PENDING 只在 `final=true` 上创建/执行 | 无法区分 forming，PENDING 会重复/提前 |
| A1-3 决策去重水位 | 同一 final ts 只决策一次；重启不重放 | 同一收盘信号会创建多条 PENDING（唯一索引只挡活动态，历史仍膨胀） |
| A1-4 出口幂等 | PENDING 执行/恢复/重复 bar 的最终防线；`idempotency_key` 复用原 `signal_id` | 重启窗口可能二次真实委托 |
| A1-5 权限撤销 | 账号切换/禁用时取消 PENDING（INV-82-12/15） | 旧权限下挂起的意图可能被执行 |
| F-89 数据管道 | bar 落盘/发布口径；本批不依赖行号 | 以落地代码为准重排触发点 |

**上线顺序（硬约束）**：

1. `A1-2 + A1-3`（同批镜像整体重启，§1.8）
2. `A1-4`（出口幂等；与 A1-5 串行改 `trade_gateway.py`）
3. `A1-6a`（精确 session 判定；无行为变化，可独立先上）
4. `A1-6b`（PENDING 表 + 创建/执行 + gap；依赖 1-3 全部完成）
5. `A1-6c`（恢复/多 PENDING/过期/取消/审计；依赖 6b）

`A1-6` 不改 `trade_gateway.py`，与 A1-5 无文件冲突；若后续决定在出口加时段校验，则改为与 A1-5 串行（本批非目标）。

### 1A.9 失败路径（fail-closed 优先）

| 步骤 | 失败 | 行为 |
|---|---|---|
| 创建 PENDING | DB 不可用 | 不创建、不下单；实例置 RECOVERING + `PENDING_STORE_UNAVAILABLE`（P1）；不得只留内存 |
| 创建 PENDING | 用户策略异常 | 该 bar 无信号；不创建 PENDING；按现有 `StrategyRuntimeError` 恢复流程（不吞异常） |
| 执行 | 无下一根 final bar | PENDING 保持；`expires_at` 到期 → `EXPIRED` + `PENDING_NO_MARKET`（P2） |
| 执行 | 首价缺失/0/非有限 | 不下单；等下一根；到时 `EXPIRED`；每次写 WARNING + 计数 |
| 执行 | gap 超限 | 不下单；`DISCARDED` + `PENDING_GAP_EXCEEDED`（P1）；按 D-82-11 不重试 |
| 执行 | gap 不可判定 | 不下单；`DISCARDED` + `PENDING_GAP_UNVERIFIABLE`（P1） |
| 执行 | 合约已换月/到期 | 不下单；`DISCARDED` + `PENDING_CONTRACT_INVALID`（P1）；不自动换月追单 |
| 执行 | pipeline 拒绝（风控/仓位/无持仓） | 不下单；`REJECTED`；写 outcome + audit |
| 执行 | 实例账号已切换 | 不下单；实例 STOPPED（现有 P0 流程）+ PENDING `CANCELLED`；审计/风险事件 |
| 执行 | 实例被用户 stop/权限撤销 | ACTIVE 全部 `CANCELLED`；重启不执行；审计 `strategy.pending_cancelled` |
| 持久化 | `apply_pending_ops` 失败 | **不 publish**；实例 RECOVERING + 风险事件；重启后从 DB 旧状态恢复（可能重试，出口幂等兜底） |
| 出口 | 占位成功但柜台下发失败 | PENDING 保持 `EXECUTING`；交既有重启对账；不得删除占位/换 key 重发（A1-4 语义） |
| 重启 | DB 读取 PENDING 失败 | 拒绝启动实例（`set_instance_status(RECOVERING/STOPPED)` + 审计），不得以空 PENDING 运行（INV-82-13） |
| 重启 | RECOVERING 模式 | `recover()` 只用最后一根 bar 做保护性平仓；**不执行 PENDING**；第一根实时 final bar 到达才执行 |
| 重复恢复/重复 bar | 同一 PENDING 再次触发 | 状态机只允许 `PENDING→EXECUTING` 一次；已终态直接忽略；出口幂等兜底 |
| 过期清理 | supervisor 未运行 | `expires_at` 判断在读取/执行时也做一次；不依赖后台任务 |
| 跨节假日 | 长期无 bar | PENDING 保持；`expires_at` 上限兜底（D-82-10）；下一根 final bar 到达即执行 |

### 1A.10 兼容 / 迁移 / 回滚

- **DB migration**：新增 `strategy_pending_signals` 表 + 部分唯一索引；无数据回填、无既有列变更。`orders.idempotency_key` 唯一约束复用。
- **行为兼容**：`tradable=true` 路径完全不变；只有「final 且不可交易」从「立即下单/丢弃」变为 PENDING。
- **payload/协议**：沙箱 init/event 新增 `pending`/`pending_ops` 字段；旧 worker 忽略未知字段 → 但新父进程 + 旧 worker 会丢 PENDING，因此 `strategy_core` 与沙箱 worker **必须同镜像同批重启**（与 A1-2/3 同一约束）。
- **回滚**：回滚代码后 PENDING 表成为孤儿数据（不影响运行）；回滚前需导出/清理 ACTIVE 记录。已 EXECUTING 的记录交对账。
- **与 A1-4 回滚**：A1-4 回滚会移除出口占位，PENDING 的重复保护退化为 A1-3 水位 + 状态机；发布单必须注明「两者不可分开回滚」。

### 1A.11 验收矩阵

| 编号 | 验收项 | 执行方式 | 判定 |
|---|---|---|---|
| A1-82-10 | 精确时段判定 | `pytest backend/tests/infrastructure/test_trading_sessions.py -k tradable`（新增） | 商品日盘三节/夜盘 21:00-23:00、01:00、02:30；CFFEX 股指 15:00、国债 15:15；无夜盘品种；未知品种=false；**半开区间**：10:14 的 1m→10:15=false、11:29→11:30=false、14:59→15:00=false、22:59→23:00=false；10:30/13:30 首根=true |
| A1-82-11 | 收盘信号转 PENDING | 单测：`StrategyRuntime.on_bar` 喂收盘 final + FakeOrderPort | pipeline 调用 0 次；`pending` 1 条；`orders` 0；快照字段齐全（`signal_ts/signal_bar_close/atr14_at_signal`） |
| A1-82-12 | 下一根 final 执行 | 单测：PENDING + 下一根 final（gap 通过） | 1 条 order；`limit_price=first_price(open)`；sizing 用 `atr14_at_signal`；PENDING=`EXECUTED` |
| A1-82-13 | gap 超限 | 单测：`first_price = close + 1.01*ATR` | 0 order；`DISCARDED`；risk_event `PENDING_GAP_EXCEEDED` 1 条；detail 字段齐全 |
| A1-82-14 | ATR 不可得 fallback | 单测：历史 <14 根 / ATR=0 | 走 PCT；0.5% 内执行、超 0.5% 拒绝；`gap_mode=PCT`；不可判定时 `DISCARDED` |
| A1-82-15 | 重复恢复/重复 bar | 单测：同一 PENDING 连续触发 2 次 + 重启注入后再触发 | 至多 1 条 order；第二次被状态机/出口幂等抑制并留回执 |
| A1-82-16 | 多 PENDING | 单测：同合约同向 2 信号 + 反向 1 信号 + 换月后新合约 1 信号 | 同合约活动记录恒为 1；反向旧记录 `SUPERSEDED`；换月新合约可独立插入，旧合约执行时 `DISCARDED`；唯一索引冲突不发生 |
| A1-82-17 | 注入 bar E2E（通过） | 容器内 `redis-cli publish autotrade:md.bar.rb '<final bar JSON>'`：先注入收盘 final，再注入次日首根 final（gap 小） | SQL 先 `status='PENDING'` 后 `EXECUTED`；柜台委托 1 笔；`audit_log` 有 create/executed |
| A1-82-18 | 注入 bar E2E（拒绝） | 同上，首根 final 的 open 距 signal close > 1×ATR | 柜台 0 笔；PENDING=`DISCARDED`；`risk_events` 1 条 |
| A1-82-19 | 重启恢复 | 创建 PENDING → `docker compose restart strategy_core` → 注入首根 final | PENDING 从 DB 恢复并执行 1 次；不重复；`audit_log` 有 recover/pending |
| A1-82-20 | 跨周末/节假日 | 用历史 bar 注入：周五收盘 final → 下周一开盘 final（跳过周末） | PENDING 保持；周一开盘执行 1 次；不因自然日跨周末过期 |
| A1-82-21 | 停止/权限撤销 | 创建 PENDING → `POST /api/strategies/instances/{id}/stop` 或禁用用户 → 重启 | PENDING=`CANCELLED`；重启不执行；审计 1 条 |
| A1-82-22 | 回归 | `bash scripts/agent/test.sh r1`（新增测试登记后）+ R0 门禁一次 | `0 failed, 0 error` |

> 真实柜台验收（A1-82-17/18）依赖 SimNow 时段；非时段执行记 `BLOCKED(时段)`，不判代码失败。注入命令的 JSON 字段以 A1-2 落地后的 `final` 协议为准；凭据一律引用 `$REDIS_PASSWORD`，不写入文档。
> 注入 E2E 的可测性来自 §1A.5 的 `moment = bar.ts + interval`：注入历史/构造 bar 时判定不受真实执行时刻影响；只需保证 bar.ts 落在目标 session 内/外。A1-82-17/18 的 SQL 断言表名为 `strategy_pending_signals`，风险事件表为 `risk_events`，审计表为 `audit_log`。

### 1A.12 本项非目标

- 不做 tick 级首价：本批用「下一根 final bar 的 open」，比开盘晚一个 bar 周期；秒级首价需 tick 通道，属独立设计。
- 不引入交易日历/临时休市自动识别：节假日由「无 final bar」自然规避；session 表只做时刻判定。
- 不做出口时段校验（手动单/旧实例仍可能休市发单），不扩大 A1-5 范围；如需要另立批次。
- 不做 PENDING 的前端展示/管理 API（可选下一批）。
- 不做跨实例/组合层的 PENDING 协调（组合预检仍按实例执行时的净敞口）。
- 不做 PENDING 的自动重试/追单/换月追单（gap 拒绝即作废；换月即丢弃）。
- 不改 A1-2 的 final 语义、A1-3 的水位规则、A1-4 的出口幂等键生成规则。

### 1A.13 需用户/产品再确认（只列真正影响成交结果的）

| 编号 | 问题 | 选项 | 推荐 |
|---|---|---|---|
| D-82-8 | 同合约同向多个 PENDING（多周期/多根收盘信号叠加）如何处理？ | A. 合并保留最早（先到先得，新信号只审计）<br>B. 覆盖为最新（价格基准更新）<br>C. 排队逐条执行（可能连续加仓） | **A**（避免重复开仓；C 与「一 bar 一意图」冲突；换月不同合约不合并） |
| D-82-9 | 实际裁决为平仓时是否仍做跳空保护？ | A. 平仓豁免（风控优先）<br>B. 平仓同样按阈值拒绝<br>C. 平仓用更宽阈值（如 2×ATR） | **A**（跳空保护目标是「不追高开新仓」，不是「不止损/不止盈」） |
| D-82-10 | 无任何 final bar 时的过期上限 | A. 10 个自然日兜底（覆盖最长长假）<br>B. 引入交易日历按交易日计（如 2 个交易日）<br>C. 永不过期 | **A 本批**（零日历依赖）；B 作为后续增强 |
| D-82-11 | gap 被拒后是否允许下一根 bar 重试？ | A. 不重试，PENDING 作废<br>B. 保留到下一根 bar 再判（可能追到更差价格） | **A**（用户语义是「不下单」，不是「等更合适再下」） |
| D-82-12 | 品种级 gap 阈值落位 | A. 新增 `instruments.gap_limits` JSONB（migration）<br>B. 仅策略参数 + 全局默认（零 migration） | **A**（用户要求按品种可配置；B 需每个策略重复配置） |

---

## 2. F-87 权限撤销与运行态（P0 候选，先复现）

### 2.1 背景与目标（一句话）

管理员禁用用户或关闭 `live_enabled` 后，该用户的活动策略实例在有限时间内必然停止，且在收敛窗口内也不能产生任何新的柜台委托。

### 2.2 复现方案

1. **现状复现（API + SQL，不依赖行情）**：播种普通用户 U，创建并启动一个 SIM 实例（有激活账号），admin `PATCH /api/users/{id}` 置 `status=disabled`；等待 10s，`SELECT status FROM strategy_instances WHERE owner_id=U` 仍为 `RUNNING`，`strategy_logs` 继续增长 → REPRODUCED。
2. **报单复现（SimNow 时段）**：禁用后向 `autotrade:trade.order` 发一条带该 `account_id` 的指令 → gateway 仍执行 → 证明出口无校验。若时段不可用记 BLOCKED(时段)，但第 1 步足以证明「运行态未被停止」。
3. **关闭 live_enabled 复现**：对 LIVE 实例执行 `live_enabled=false`，观察实例仍 RUNNING（同第 1 步）。
4. 证据：`backend/data/acceptance/f87-<date>/{sql.txt,logs.txt}`；不得输出任何凭据。

### 2.3 目标状态与收敛（需用户确认的项标 D-）

| 触发动作 | 目标状态 | 最长收敛时间 | 说明 |
|---|---|---|---|
| 用户 `status=disabled` | 该 owner **全部** STARTING/RECOVERING/RUNNING 实例（含 SHADOW/SIM/LIVE，见 D-87-1）→ `STOPPED`，`last_error="用户已被管理员禁用"` | DB 状态：同步（同一事务）内；worker 进程退出 ≤10s；`strategy_core` 任务取消 ≤2s（既有轮询） | DB 先一致，进程后退出；退出前也不能报单（出口校验） |
| 关闭 `live_enabled` | 该 owner 的 **LIVE** 活动实例 → `STOPPED`，`last_error="实盘权限已关闭"`；SIM/SHADOW 保持（见 D-87-2） | 同上 | 与 `start_instance` 现有校验口径一致 |
| 重新启用用户 / 恢复 `live_enabled` | 实例**保持 STOPPED**，不自动恢复 | 永久 | 需用户手动 start；start 时重新校验 |
| 删除用户 | 实例行按 FK CASCADE 删除；要求删除前同事务停实例并写审计 | ≤2s 发现 | 并发保护依赖 F-95，不在本设计范围 |

### 2.4 不变量

- **INV-87-1** 用户禁用的 DB 事务提交后，该 owner 不存在 `STARTING/RECOVERING/RUNNING` 实例（原子，不依赖后台进程）。
- **INV-87-2** `live_enabled=false` 提交后，该 owner 不存在活动的 `mode=LIVE` 实例。
- **INV-87-3** 任何 `trade.order` 在出口执行前必须校验账号 owner 的用户 `status=active`，且 `mode=LIVE` 时 `live_enabled=true`；校验失败拒绝且不得下发柜台。
- **INV-87-4** 重新启用/恢复权限后，实例状态不被自动改写；只有显式 `start` 才能启动。
- **INV-87-5** 每次撤销必须留审计（谁、何时、哪个用户、哪些实例、原因、最终状态）；审计失败不得回滚「已停止」这一安全结果，但必须告警。
- **INV-87-6** 撤销动作不得删除/隐藏已有订单与成交；在途挂单处理见 D-87-3。
- **INV-87-7** `owner_id IS NULL` 的实例不得启动、不得报单（fail-closed），见 D-87-4。

### 2.5 影响面

| 模块 | 位置 | 改动性质 |
|---|---|---|
| 用户服务 | `trading/application/user_service.py`（`update_user`/`delete_user`） | 同一事务内批量置实例 STOPPED + 审计；返回受影响实例列表 |
| 策略服务 | `trading/application/strategy_service.py` | 新增「按 owner 批量停用」函数（supervisor 与用户服务共用，单一写点） |
| 策略宿主 | `processes/strategy_core.py`（supervisor 循环 / `_ensure_account_unchanged` 扩展为 `ensure_runtime_permission`） | 周期巡检（2s/5s）兜底：DB 状态未被改（外部直接改库）时也能停 |
| 交易出口 | `processes/trade_gateway.py`（`_consume_orders`） | 提交前权限校验（instance→owner→user；手动单走 account→owner） |
| API | `trading/router/users.py` | 响应体增加 `stopped_instances`（数量或 id 列表） |
| 表 | `web_users`、`strategy_instances`、`audit_log`、`risk_events` | 无 schema 变更 |
| 前端 | `UsersView`（可选提示） | 展示「已停止 N 个运行实例」；属 ui 依赖，本批非必须 |

### 2.6 责任层与契约（三选一结论）

| 方案 | 优点 | 缺点 | 结论 |
|---|---|---|---|
| A. 权限撤销事件（bus `user.permission.changed`） | 延迟低 | Redis pub/sub 不持久；`strategy_core` 未启动/重启/漏消息即失效；需要 outbox 才可靠 | **不采用**（可作未来加速项） |
| B. 网关校验 | 零窗口阻断报单 | 实例仍运行（继续产信号、占资源、日志膨胀）；每次下单多一次 DB 查询 | **采用为兜底** |
| C. 巡检（supervisor + 用户服务事务） | 状态最终一致、可测、重启后仍正确 | 收敛有 2s 级延迟 | **采用为主** |

最终责任划分：
- **停止动作的权威**：`user_service` 在用户更新事务内同步把实例置 STOPPED（不依赖任何后台进程）；`strategy_service.stop_instances_by_owner` 为唯一写点，负责状态、`last_error`、审计。
- **进程收敛**：`StrategySupervisor` 既有 2s 轮询发现 `active_ids` 变化 → cancel 任务；无需新增调度器。
- **报单阻断**：`trade_gateway` 出口校验（B），覆盖「DB 已停但进程未退」的窗口。
- **巡检补漏**：supervisor 每轮抽检活动实例 owner 的权限（单条 JOIN），用于有人直接改库/旧数据场景；不满足则调用同一 `stop_instances_by_owner`（幂等）。

### 2.7 失败路径

| 步骤 | 失败 | 行为 |
|---|---|---|
| 用户更新事务 | 任一写失败 | 整体回滚并返回 5xx；权限未撤销、实例继续 → 明确失败，不允许「用户已禁用但实例状态未改」的中间态 |
| 批量置 STOPPED | 实例行被并发启动 | `start_instance` 在同事务内 `SELECT ... FOR SHARE` 校验用户权限（与撤销事务互斥；D-87-5 决策锁粒度） |
| supervisor 未运行 | 容器故障/重启中 | DB 已正确；重启后 `get_active_instances` 不含这些实例，不会拉起；出口校验仍阻断 |
| worker 未按时退出 | 沙箱僵死 | supervisor cancel + `SandboxProcess.stop()`；超时强杀并写审计；期间出口校验阻断报单 |
| 出口校验查库失败 | DB 不可用 | **拒绝报单**（fail-closed）+ 告警；不得缓存「允许」结论超过 2s |
| `owner_id` 为空 | 历史数据 | 拒绝报单 + 拒绝启动 + 写风险事件（INV-87-7） |
| 审计写失败 | — | 不回滚停止结果，写 ERROR 日志并计入指标（INV-87-5） |
| 重复撤销 | 幂等 | 已 STOPPED 的实例不重复写审计；返回 `stopped_instances=[]` |

### 2.8 兼容 / 迁移 / 回滚

- 无 schema 变更、无数据迁移；历史 `RUNNING` 但权限不合规的实例在部署后由 supervisor 巡检首次发现并停止（需在发布单注明「一次性收敛」）。
- 语义变化：删除用户从「仅 CASCADE」变为「先停实例 + 审计」，属行为增强；前端无需改。
- 回滚：回滚代码后撤销不再停实例（功能回退）；已置 STOPPED 的实例不会自动恢复，需人工 start。
- 与 F-95（管理员最后一人并发）无交集但共用 `user_service` 事务，先后顺序由主控排；本设计不实现行锁策略。

### 2.9 验收矩阵

| 编号 | 验收项 | 执行方式 | 判定 |
|---|---|---|---|
| A1-87-01 | 现状复现 | §2.2 步骤 1/3 | 禁用后 ≥10s 实例仍 RUNNING（REPRODUCED）或证据不足记 BLOCKED |
| A1-87-02 | 禁用即时收敛 | 禁用 U → 立即 SQL + 5s/10s 两次采样；`docker compose logs --since 30s strategy_core` | 事务返回时全 STOPPED；≤10s worker 退出；日志有 `permission_revoked` 停止记录 |
| A1-87-03 | live_enabled 关闭 | 同 owner 各起 LIVE+SIM 实例 → `live_enabled=false` | LIVE→STOPPED，SIM 保持 RUNNING（若 D-87-2 决策不同则按决策调整） |
| A1-87-04 | 出口兜底 | 直接 `PUBLISH autotrade:trade.order`（带被禁用 owner 的 account/instance） | 无柜台委托；gateway 日志 `拒绝报单: 权限已撤销`；risk_event 1 条 |
| A1-87-05 | 不自动恢复 | 恢复 `status=active`/`live_enabled=true`，观察 30s | 实例仍 STOPPED；手动 start 成功后 RUNNING |
| A1-87-06 | 审计完整性 | SQL：`audit_log WHERE action IN ('user.update','strategy.permission_revoked')`；`risk_events WHERE rule='PERMISSION_REVOKED'` | 含 actor、target_user_id、instance_ids、reason、时间；条数与实例数一致 |
| A1-87-07 | supervisor 停机场景 | `docker compose stop strategy_core` → 禁用 → SQL → 重启 supervisor | DB 已 STOPPED；重启后未被拉起；出口仍拒绝 |
| A1-87-08 | 并发 | 撤销同时 `POST .../start`（脚本并发 10 次） | 无「禁用后仍启动」的实例；失败请求返回明确错误 |
| A1-87-09 | 回归 | `bash scripts/agent/test.sh r1`；`pytest backend/tests/application/test_user_management.py` | `0 failed, 0 error` |

### 2.10 本项非目标

- 不做「撤销时自动撤掉在途挂单」（见 D-87-3）。
- 不解决 F-95（最后管理员并发）、F-11（频道越权）。
- 不做用户级风险预算/配额联动。

---

## 3. F-78 SSE 频道前缀契约（P1）

### 3.1 背景与目标（一句话）

统一「逻辑频道名（无前缀）→ 物理 Redis 频道（`{redis_key_prefix}:逻辑名`）」契约，让 SSE 订阅与发布端走同一映射，前端实时链路恢复。

### 3.2 不变量

- **INV-78-1** 物理频道名唯一由 `settings.redis_key_prefix + ":"` 构造；任何进程不得硬编码 `autotrade:`。
- **INV-78-2** 对外（SSE 事件 `channel` 字段、前端订阅参数）唯一契约是**逻辑名**（如 `md.tick.rb`），与部署前缀无关。
- **INV-78-3** 白名单校验作用于逻辑名；未登记频道一律 400（fail-closed），不得转发内部频道（`trade.order`、`trade.order.cancel`、`maintenance:control` 等）。
- **INV-78-4** 前缀为空/非法时拒绝启动订阅（不得回退到裸频道）。

### 3.3 影响面

| 模块 | 位置 | 改动性质 |
|---|---|---|
| SSE 端点 | `trading/router/stream.py` | 逻辑名→物理名映射；订阅物理名；回包 `channel` 用逻辑名 |
| 总线 | `trading/infrastructure/messaging/bus.py` | 复用 `channel()`/前缀剥离（已有 `removeprefix`）；docstring 明确契约 |
| 配置 | `common/settings.py::redis_key_prefix` | 读取即用；新增空值/非法字符校验 |
| 前端 | `src/api/stream.ts` + stores | **零改动**（契约不变）；仅回归验证 |
| 测试 | 新增 `backend/tests/processes/test_stream.py` | 单测 + 可选真实 Redis 集成 |

### 3.4 责任层与契约

| 责任 | 归属 | 契约 |
|---|---|---|
| 定义频道名 | 发布侧（`bus.py` 文档 + 各 publish 调用） | 逻辑名列表见 bus.py docstring；新增频道必须同时登记 SSE 白名单 |
| 构造物理名 | `MessageBus.channel()`（唯一实现） | `f"{prefix}:{logical}"`；SSE 必须调用同一函数或同一规则 |
| 白名单 | `stream.py::_ALLOWED_PREFIXES` | 只做**前缀匹配**（`md.bar.`/`md.tick.`/`signal.outcome`/`trade.fill`/`trade.order.status`）；本设计不改粒度（D-78-2 已删除 `heartbeat:` 死条目） |
| 回包规范化 | `stream.py` | 物理名剥离 `{prefix}:` 后返回；剥离失败（不在前缀域）直接丢弃该消息并告警 |
| 越权过滤 | **不在本设计**（F-11） | 依赖：本设计只保证「能收到」，不保证「只收到自己账号」 |

### 3.5 失败路径

| 步骤 | 失败 | 行为 |
|---|---|---|
| 参数解析 | 空 channels / 非法频道 | 400（现状保持） |
| 前缀配置 | 空或含非法字符（含 `:` 结构错误） | 启动/订阅前拒绝，日志 ERROR；不得订阅裸频道 |
| Redis 不可用 | 连接失败 | SSE 流报错断开，由 EventSource 重连；不静默返回空流 |
| 回包剥离失败 | 收到非本前缀域消息（配置不一致） | 丢弃 + 限流告警（说明有人绕过 MessageBus 发布） |
| 多进程前缀不一致 | 发布端/订阅端 env 不同 | 表现为「零消息」；增加启动日志打印 prefix，供巡检快速定位 |

### 3.6 兼容 / 迁移 / 回滚

- **无迁移**：旧行为订阅的是不存在的裸频道，从未产生消息（F-78 实测 6s 内 0 条），不存在依赖旧行为的客户端 → 不需要双订阅兼容期。
- **前端零改动**：逻辑名契约不变。
- **回滚**：回滚代码即恢复「实时失效、轮询兜底」，无数据/配置副作用。
- **白名单死条目**：`heartbeat:` 当前无发布者（仅有白名单残留，`trading.py` 注释显示历史误用已修）；是否随本批删除见 D-78-2。

### 3.7 验收矩阵

| 编号 | 验收项 | 执行方式 | 判定 |
|---|---|---|---|
| A1-78-01 | 单测：前缀映射 | `pytest backend/tests/processes/test_stream.py -k prefix` | 逻辑名 → `autotrade:` 物理名；回包 `channel` 为逻辑名 |
| A1-78-02 | 单测：白名单 | 同上 `-k whitelist` | `trade.order` 等内部频道 → 400；未登记前缀 → 400 |
| A1-78-03 | 真实 Redis SSE | 终端 A：`curl -N --max-time 8 -b /tmp/ats_cookies.txt 'http://127.0.0.1:8000/api/stream?channels=md.tick.rb'`；终端 B：`redis-cli -a "$REDIS_PASSWORD" --no-auth-warning publish autotrade:md.tick.rb '{"symbol":"rb","last":"1"}'` | 终端 A 8s 内收到 `data: {"channel":"md.tick.rb",...}` |
| A1-78-04 | 前缀可配置 | 以 `REDIS_KEY_PREFIX=test` 起 api_dashboard（或单测注入），发布 `test:md.tick.rb` | 仍能收到；发布 `autotrade:...` 收不到 |
| A1-78-05 | 空前缀拒绝 | 单测：prefix="" | 订阅拒绝/启动失败，不订阅裸频道 |
| A1-78-06 | 前端回归 | `bash scripts/test/run_e2e.sh`（行情实时/成交/挂单相关 spec） | 页面 tick 在 6s 内更新；`git diff --stat frontend/` 本批为空 |
| A1-78-07 | 回归 | `bash scripts/agent/test.sh r1`（若新增测试已登记）+ `r0` 门禁一次 | `0 failed, 0 error` |

### 3.8 本项非目标

- 不解决 F-11（频道级 owner/account 越权过滤）：本设计完成后，任何登录用户仍可订阅任意**已登记**品种频道。F-11 需要频道名携带 `owner_id`/`account_id` 并在订阅时校验归属，属独立设计。
- 不改造 SSE 为 WebSocket、不引入消息持久化/断点续传。
- 不改白名单粒度（除 D-78-2 的死条目）。

---

## 4. 批次划分（小批次执行矩阵）

| 批次 | 范围 | 依赖 | 必须守住的不变量 | 独立验收 | 交付物 |
|---|---|---|---|---|---|
| **Wave A1-0** | F-82 复现与定级（不改业务代码；只允许新增证据脚本/报告，不改运行逻辑） | 无 | — | A1-82-01/02 + 复现报告 | `backend/data/acceptance/f82-<date>/` + 报告（结论/证据/定级建议） |
| **Wave A1-1** | F-78 SSE 前缀契约 | 无 | INV-78-1..4 | A1-78-01..07 | 代码 diff + 集成证据 |
| **Wave A1-2** | F-82 发布侧 final 语义（tq_stream + bus doc + Bar/payload 字段） | A1-0 结论 | INV-82-1 | A1-82-01/03(部分) | 代码 diff + 单测 |
| **Wave A1-3** | F-82 消费侧决策去重（宿主/沙箱透传 + 引擎水位持久化 + recover） | A1-2 **同批上线** | INV-82-1/2/6 | A1-82-03/04/07 | 代码 diff + 单测 |
| **Wave A1-4** | F-82 出口幂等（gateway 占位 + payload key + 回执/事件） | A1-0 结论（可与 A1-2 并行设计，实施在 A1-3 后） | INV-82-3/4/5 | A1-82-05/06/09 | 代码 diff + 单测 + 风险事件证据 |
| **Wave A1-5** | F-87 权限撤销运行态（用户事务 + supervisor 巡检 + 网关校验） | 无（但与 A1-4 同改 `trade_gateway.py`，必须串行） | INV-87-1..7 | A1-87-01..09 | 代码 diff + 单测 + 运行证据 |
| **Wave A1-6a** | F-82 补遗·精确 session 判定（`is_tradable` + 时段表对齐/修正 + 单测；**不启用 PENDING**，无行为变化） | 无 | INV-82-14 | A1-82-10 | 代码 diff + 单测 |
| **Wave A1-6b** | F-82 补遗·PENDING 持久化与跳空执行（新表/migration + `signal_pipeline` 显式 price + ATR14 快照 + gap 检查 + 父进程先落库后发布 + 启动加载 ACTIVE 记录注入沙箱） | A1-6a + A1-2 + A1-3 + A1-4 | INV-82-7/8/9/10/11/13/14/15 | A1-82-11..14/17/18 | migration + 代码 diff + 单测 + 注入证据 |
| **Wave A1-6c** | F-82 补遗·多 PENDING/过期/取消/审计（合并与反向替代、`expires_at`、停止/权限撤销联动、完整重启验收） | A1-6b | INV-82-9/11/12/13/16 | A1-82-15/16/19/20/21 | 代码 diff + 单测 + 重启证据 |

**同批/串行约束**
- A1-2 与 A1-3 **必须同批上线**（同一镜像整体重启），原因见 §1.8。可先各自开发，但不得先合并其一上线。
- A1-4 与 A1-5 都改 `trade_gateway.py`：串行合并，建议先 A1-4 后 A1-5（A1-5 依赖其后的文件形态）；若主控决定先做 P0 的 F-87，则顺序互换并同步调整 A1-4 的 rebase 工作量。
- A1-1 与其余批次文件无交集，可随时插入。
- **A1-6 依赖 A1-2/3/4 全部上线**：PENDING 若早于 A1-4，会把「出口无幂等」窗口放大到跨 session；若早于 A1-3，会对同一收盘信号重复创建 PENDING。A1-6a 可独立先上（无行为变化），6b/6c 必须按序。
- A1-6 不改 `trade_gateway.py`，与 A1-5 无文件冲突；若未来在出口增加时段校验，则改为与 A1-5 串行（本批非目标）。
- A1-6b 与 A1-3 都改 `strategy_runtime.py` / `strategy_core.py` / `strategy_worker.py`：**串行合并**，A1-6b 必须在 A1-3 落地后的代码上重排触发点，禁止按本页行号改。

**每批硬约束流程（固定模板，逐批执行）**
1. 实现前 1 页设计确认（本页对应小节 + 实现者补充的技术决策）。
2. 只改本批范围；新问题写 `NEXT-BATCH`，不带入本批。
3. 受影响测试（T0/T1）+ R1 回归一次；T2 全量只在合并门禁跑一次。
4. reviewer 只审本批 diff（含旧代码删除检查），最多 2 轮修复。
5. 证据落 `backend/data/acceptance/<F>-<date>/`，回报只写结论/证据路径/风险/下一步。
6. 每批交付物：代码 diff + 测试/证据 + 1 段「本批不变量如何被验证」说明 + 回滚方式。

---

## 5. 全局非目标

- 不实现任何业务代码（本页只是契约）。
- 不修 F-11（SSE 越权）、F-80、F-83、F-89（本批实现中）、F-95、F-97。
- 不改前端实时链路的展示逻辑（F-78 修复后的前端表现属回归验证）。
- 不做 SSE 鉴权模型重构（cookie 会话维持现状）。

---

## 6. 需要用户/产品决策的开放问题

| 编号 | 问题 | 选项 | 推荐 |
|---|---|---|---|
| D-82-1 | forming bar 是否允许驱动用户策略？ | A. 不允许（策略只在 final 决策）<br>B. 允许但需策略显式声明 `allow_forming` | **A**（资金安全优先；B 需新增策略配置与文档） |
| D-82-2 | 新消费端遇到缺 `final` 的 bar 怎么办？ | A. 视为非终态不决策（fail-closed，可能停摆直到发布端升级）<br>B. 视为终态（兼容旧发布端，可能继续重复） | **A + 启动/首帧自检告警**（要求 A1-2/3 同批，停摆风险由同批上线消除） |
| D-82-3 | 收盘末根 final 的发布时间上限 | 交易所收盘后 ≤30s / ≤60s / 由 K 线序列无更新判定 | **≤30s（与现有 force 周期一致）**；需产品确认可接受的「尾盘信号延迟」 |
| D-82-4 | 同一 `idempotency_key` 在订单 REJECTED 后是否允许复用重发？ | A. 禁止，必须换 `round_id`（fail-closed）<br>B. 允许 | **A**（B 会重新打开重复窗口） |
| D-87-1 | 禁用用户是否停止其 SHADOW 实例？ | A. 全部停止（含 SHADOW/SIM）<br>B. 只停非 SHADOW | **A**（账号被禁用后不应继续占用资源/产生信号） |
| D-87-2 | 关闭 `live_enabled` 是否影响 SIM 实例？ | A. 只停 LIVE（与 `start_instance` 现口径一致）<br>B. 连 SIM 一起停 | **A** |
| D-87-3 | 撤销权限时是否自动撤销在途挂单？ | A. 不自动撤（按正常对账/用户手动撤）<br>B. 自动撤单（需与保护单/OCO 交互设计） | **A**（B 属独立设计，风险高） |
| D-87-4 | `owner_id IS NULL` 的历史实例如何处理？ | A. 拒绝启动/报单（fail-closed）<br>B. 视为管理员实例放行<br>C. 数据清理归属 | **A**，并单列数据清理任务（不在本设计） |
| D-87-5 | 撤销与启动并发的锁粒度 | A. `web_users` 行锁（FOR SHARE/UPDATE）<br>B. 只靠出口校验兜底 | **A**（B 会留下「刚启动就被禁」的实例） |
| D-78-1 | 逻辑频道名是否作为永久对外契约（前端硬编码）？ | A. 是（前缀只影响部署）<br>B. 否（前端传物理名） | **A**（B 会让前端感知部署前缀） |
| D-78-2 | 白名单中的 `heartbeat:` 死条目是否本批删除？ | A. 删除（G-02 死代码纪律）<br>B. 保留 | **A**，若主控认为跨范围则记 NEXT-BATCH |
| D-82-8..12 | PENDING 同向合并 / 平仓是否豁免 gap / 无行情过期上限 / gap 拒绝后是否重试 / 品种级阈值落位 | 见 §1A.13 | 见 §1A.13（均给推荐；这些直接影响成交结果，需用户确认后 6b 才能开工） |

---

## 7. 风险 / 依赖 / BLOCKED

**风险**
1. **F-82 跨进程协议变更**（高）：payload 新增 `final` 若不同批上线，会造成「策略停摆」或「继续重复」；必须以整体镜像重启交付，并在发布单写明。
2. **出口幂等的 DB 依赖**（中）：把「DB 不可用」从「照常报单」改为「拒绝报单」，是行为变更，需要在发布说明中告知；否则可能被误判为故障。
3. **F-87 巡检查询频率**（低）：2s × 实例数的 JOIN 查询；需用单条批量查询，避免 N+1（性能门禁时观察）。
4. **F-78 修复后流量上升**（低）：真实 tick 推送到浏览器，SSE 连接/Redis 订阅数增加；前端 tick 序列已有 3000 上限，观察前端内存与网络。
5. **证据陷阱**（中）：F-82 若只用 `orders` 行数验证，会得到假阴性；验收必须引用柜台侧 OrderRef。
6. **F-89 并行改动**（中）：`tq_stream.py` 正在被 F-88/F-89 修改，A1-2 必须在落地后的代码上重排触发点，禁止按本页行号改。
7. **session 表维护**（中）：A1-6a 的时段表是静态规则，新品种/交易所调整/国债 15:15 需要维护；表缺失时 `is_tradable=false` 会让信号延迟一根 bar（不误发，但可能影响策略时效）。需在发布说明写明「新品种先补时段」。
8. **首价延迟**（中）：首价取「下一根 final bar 的 open」，比真实开盘晚一个 bar 周期（1m 周期约 1 分钟）。若产品要求开盘即时成交，需要 tick 通道（本批非目标）。
9. **PENDING 跨长节假日 + 换月**（中）：长假后旧合约可能已换月/临近到期，执行前必须校验，否则会向不可交易合约下单；本设计选择丢弃而非自动换月。
10. **多 PENDING 语义**（中）：同向合并/反向替代若与用户预期不符，会出现「明明有信号却没下单」的争议；D-82-8 必须先确认。
11. **A1-6 与 A1-3/A1-4 的耦合**（高）：三者共同决定「至多一次」；不可分开回滚，发布单必须注明 A1-3/A1-4/A1-6 的兼容窗口。

**依赖**
- F-89（本批实现中）：bar 落盘/发布去重键拆分，是 F-82 final 语义的前置。
- A1-2 + A1-3：PENDING 的 final 触发与决策去重前置，必须已上线。
- A1-4：出口幂等是 PENDING 跨重启「至多一次」的最后防线，必须已上线。
- F-11：SSE 频道级越权过滤，本设计只保证可达，显式声明依赖。
- F-95：用户服务并发行锁，A1-5 的并发测试需与其结论对齐（不实现）。
- ui：F-87 的「已停止 N 个实例」提示与 F-78 修复后的实时展示回归。
- test：A1-82-02 / A1-82-17/18 / A1-87-04 的真实链路验收需 SimNow 时段与柜台查询通道。

**BLOCKED 预判**
- A1-82-02、A1-82-06、A1-82-17/18 与 A1-87-04 的真实柜台证据依赖 SimNow 交易时段；非时段执行记 `BLOCKED(时段)`，不判代码失败（遵循 test.md 铁律）。
- F-82 若无任何时段内可复现证据，复现结论以 R-1/R-2 为准并标注「静态防线缺口，P0 定级待用户裁决」。

## 8. 决策记录（2026-11-07）

- D-87-1 **A 已确认**：禁用用户 = 停止该 owner 全部实例（含 SHADOW/SIM/LIVE）。
- D-78-1 **A 已确认**：逻辑频道名作为永久对外契约，SSE 侧统一加前缀。
- D-78-2 **A 已确认**：删除 `heartbeat:` 白名单死条目。
- D-82-1/2/3/4：待用户确认（forming 是否驱动策略、缺 final 兼容、末根延迟、REJECTED 后幂等键复用）。
- D-87-2/3/4/5：按设计推荐默认执行，用户无异议即落地。
- D-82-5 **已确认**：收盘 final 产生的信号不丢弃；若当前不可交易，持久化为 PENDING，留到下一可交易小节/下一交易日执行（跨周末/节假日保持）。**设计展开见 §1A（Wave A1-6）。**
- D-82-6 **已确认**：下一可交易小节开盘先做跳空保护；首价相对信号 bar close 超过「大幅跳空」阈值则不下单，记风险事件。默认 `max_gap_atr_mult=1.0`（ATR14；>1×ATR 视为显著跳空），ATR 不可得时 fallback `max_gap_pct=0.5%`；按品种/策略可配置。依据：常见 gap 研究以 1×ATR 为 moderate、2×ATR 为 significant；国内策略示例也有“超过 1 倍 ATR 暂停开仓”。**设计展开见 §1A.7。**
- D-82-7 **边界补充**：`final` 是数据定稿语义，不等于可立即成交；休市期间默认不发新单，只挂起待执行。**设计展开见 §1A.2/§1A.5。**
- D-82-8..12：**待用户确认**（同向 PENDING 合并、平仓 gap 豁免、无行情过期上限、gap 拒绝后重试、品种级阈值落位；见 §1A.13）。确认前 A1-6b 不派发实现。
- D-82-8 **按推荐 A 执行**：同合约同向多个 PENDING 合并保留最早，新信号只审计；换月不同合约不合并。
- D-82-9 **按推荐 A 执行**：平仓意图豁免跳空保护（风控优先）。
- D-82-10 **按推荐 A 执行**：无 final 行情兜底 10 个自然日；后续再引入交易日历。
- D-82-11 **按推荐 A 执行**：gap 拒绝后不重试，PENDING 作废。
- D-82-12 **按推荐 A 执行**：品种级 gap 阈值落 `instruments.gap_limits` JSONB（migration 随 A1-6b）。
