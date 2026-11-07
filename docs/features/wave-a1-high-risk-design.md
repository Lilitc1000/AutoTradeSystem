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

## 2A. F-87 补遗：手动单账号环境（B-014）

> 对应 D-87-6=B（`inventory.md §8.3`）与 `backlog.md` B-014。
> 本节只解决「手动单是否要求 `live_enabled` 按目标账号环境区分」；**不改** `web_users.live_enabled`
> 语义、**不改**策略实例 `mode` 语义、**不改** F-82 幂等与订单状态机。
> 读取纪律：实现本批只读本节 + §2.4 的 INV-87-3/7 + §4 的 Wave A1-7a/7b + 本节点名的文件。

### 2A.0 代码事实（2026-11-08 工作区，以代码为准）

| 编号 | 事实 | 位置 | 对设计的影响 |
|---|---|---|---|
| E-1 | `trade_accounts` 当前无任何环境/模式列；字段为 `owner_id/name/broker_id/user_id/加密凭证/md_front/trade_front/is_active/last_test_*` | `trading/infrastructure/persistence/models.py:598-629` | 必须 migration；不能靠现有字段可靠区分实盘/仿真 |
| E-2 | 手动单出口分支**无条件**要求 `user.live_enabled=true`；策略单只在 `instance.mode=LIVE` 时要求 | `processes/trade_gateway.py:261-299` | B-014 的改动点只在手动单分支；策略分支保持 |
| E-3 | 手动下单 API 只解析当前用户激活账号并投递 `trade.order`，不判断账号环境；`manual_order` 审计在下单前写入 | `trading/router/manual_order.py:265-452` | 出口仍是唯一权威校验点；放行审计可复用 `manual_order` 并补充环境字段 |
| E-4 | 账号视图 `_to_view` 与 `AccountIn/AccountPatch` 无环境字段；更新允许改 `broker_id/md_front/trade_front`，且账号 CRUD 目前无审计 | `trading/application/account_service.py:39-139`、`trading/router/accounts.py:24-43` | 需扩展视图/入参；环境变更需补审计 |
| E-5 | 前端账号表单/卡片无环境字段，并用交易前置 `30001/30011` 显示「仿真（仅交易时段）」提示 | `frontend/src/views/AccountsView.vue`、`frontend/src/api/accounts.ts` | 前置提示不得作为分类依据；需改为显式环境标签，避免「前置=环境」误解 |
| E-6 | 现有测试播种 `TradeAccount` 不带环境字段 | `backend/tests/processes/test_trade_gateway.py:4013-4026` | 新列必须有安全默认值 `UNKNOWN`；默认 SIM 会让旧代码路径误放行，无默认值会让旧播种插入失败 |

### 2A.1 背景与目标（一句话）

让手动单按目标账号的**显式环境**决定是否要求 `live_enabled`：SIM 放行、LIVE 要求、未知/缺失按 LIVE fail-closed，`status=disabled` 任意环境全拒，且不改变策略单与 F-82 的既有语义。`broker_id` 只做风险提示，不参与判定（D-87-9=A）。

### 2A.2 概念与不变量

**环境定义**：

- `environment`：账号上**显式存储**的声明值，取值 `LIVE`/`SIM`/`UNKNOWN`。
- `effective_environment`：出口实际使用的判定值，**以账号显式声明为准**：`SIM` → `SIM`；其余（`LIVE`、`UNKNOWN`、空、非法、读取失败）一律为 `LIVE`。**`broker_id` 不参与判定**（D-87-9=A；用户 2026-11-08 明确“由用户自己选择环境”）。
- `SIM_BROKER_HINT_IDS` 默认 `{"9999"}`（SimNow/TTS 常见仿真运营商），**仅用于 UI/审计/日志提示**：声明 `SIM` 但 `broker_id` 不在提示集合时给出警告，不改变 `effective_environment`、不拒绝、不放宽。
- **禁止**用 `md_front`/`trade_front` 推断环境：仿真与实盘前置可能相同；前置只用于连接与展示。
- 本节按 **D-87-9=A（显式选择为准）** 展开；原 B（必须 `broker_id` 在白名单才 SIM）与 C（仅管理员可标 SIM）**不再采用**。用户误标 SIM 的治理依赖权限（D-87-10=A：owner+admin）、审计与 UI 警告，**不依赖 broker 强制判定**。

**不变量**：

- **INV-87-8（禁用全拒）** 任意账号环境，只要 `web_users.status != active`，手动单与策略单一律拒绝，且不得下发柜台。
- **INV-87-9（SIM 手动放行）** 手动单目标账号 `effective_environment=SIM` 时，不要求 `live_enabled`；仍要求账号存在、有 owner、用户 `status=active`。
- **INV-87-10（LIVE 手动要求）** 手动单目标账号 `effective_environment=LIVE` 时，必须 `live_enabled=true`；为 `false` 时拒绝且不得下发柜台。
- **INV-87-11（未知/缺失 fail-closed）** `environment` 缺失、`NULL`、空串、非法值、`UNKNOWN`、或读取环境失败，一律按 `LIVE` 处理；**任何路径不得默认 SIM 或默认放行**。声明 `SIM` 但 `broker_id` 不在提示集合**不属于此列**：仍按 `SIM`，只产生警告（INV-87-18）。
- **INV-87-12（显式数据、服务端重算）** 环境是服务端存储并经出口重新计算的数据；不信任客户端提交的 `effective_environment`，不从名称/前置/网络探测推断，也**不得**用 `broker_id` 反推环境。
- **INV-87-13（策略单口径不变）** 策略单仍按 `instance.mode`：`LIVE` 要求 `live_enabled=true`，`SIM/SHADOW` 不要求；账号 `environment` 不参与策略单分支。若要把账号环境也用于策略单，见 D-87-11，须另批裁决。
  **（本句已被 §2B/INV-16-5..7 取代：B-016 落地后策略单按绑定账号 `effective_environment` 判定；A1-7c 不再派发。）**
- **INV-87-14（拒绝可观测）** 任何权限拒绝必须：不下发柜台、不改变既有订单状态、回 `trade.order.status` 且 `status=ERROR`、写 `risk_events` 与 `audit_log`；禁止静默丢弃。
- **INV-87-15（放行可审计）** 手动单放行必须可从 `audit_log.action='manual_order'` 追溯目标账号的 `environment`/`effective_environment`/校验依据；环境字段的创建与变更必须写审计。
- **INV-87-16（不改变 F-82 与状态机）** 出口校验仍位于幂等占位之前；被权限拒绝的指令不占用 `idempotency_key`、不产生 `orders` 行；权限恢复后同一键首次执行仍至多一笔。环境变更不自动撤单、不自动停止实例、不修改 PENDING。
- **INV-87-17（owner 缺失 fail-closed）** 手动单账号 `owner_id IS NULL`、策略实例 `owner_id IS NULL` 一律拒绝（沿用 INV-87-7），不得视为管理员账号放行。
- **INV-87-18（显式环境优先、broker 仅警告）** `effective_environment` 只能由 `environment` 决定；`broker_id` 仅用于提示/审计（`SIM_BROKER_HINT_IDS`）。**禁止**因 broker 不匹配拒绝 SIM，也**禁止**因 broker 匹配把 `UNKNOWN` 提为 SIM。警告必须可观测（账号视图字段/审计/日志），但不改变任何权限结论。

### 2A.3 数据模型

采用 `environment` 三态字符串列，而不是 `is_live` 布尔列：布尔无法区分「明确实盘」与「未分类」，也无法在 UI/审计中表达「未知按实盘」，且三态更便于未来扩展（如 `PAPER`）。

| 列 | 类型 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|
| `environment` | `varchar(8)` | `'UNKNOWN'` | `NOT NULL`；`CHECK (environment IN ('LIVE','SIM','UNKNOWN'))`，约束名 `ck_trade_accounts_environment` | 存大写；应用层写入前归一化 |
| 索引 | — | — | 不新增 | 出口按主键 `account_id` 读取，无按环境扫描需求；后续若有运营筛选再加 |

**migration 建议**（文件名以实现角色为准，`down_revision` 应为当前 head `e2f3a4b5c6d7`）：

1. `add_column('trade_accounts', Column('environment', String(8), nullable=False, server_default='UNKNOWN'))`
2. `create_check_constraint('ck_trade_accounts_environment', ...)`
3. 数据回填（仅对 `environment='UNKNOWN'` 且满足明确条件的行）：

| 现有账号 | 当前事实 | 建议分类 | 依据 |
|---|---|---|---|
| `trade_accounts.id=318` | SimNow，`broker_id=9999` | `SIM` | 用户已确认（D-87-7=A）；回填附带 `broker_id='9999'` 仅作保守分类条件，**运行期不作判定** |
| `trade_accounts.id=331` | SimNow，`broker_id=9999` | `SIM` | 同上（同一投资者多前置，保留两行不合并不迁移） |
| TTS 测试账号 `user_id=20998` | 仿真，`broker_id` 默认 `9999` | 测试库 `SIM` | test-only，不进生产 migration；若生产库存在该行，按同一规则人工确认后回填 |
| 其他行 | 未知 | `UNKNOWN` | fail-closed，按 LIVE |

回填必须**显式列出**生产行 id/资金账号，并附加 `broker_id='9999'` 条件；**禁止**按 `trade_front`/`md_front` 自动归类，也禁止无确认地把所有 `broker_id='9999'` 批量归 SIM（见 D-87-7）。此处 `broker_id` 仅作为**一次性保守分类条件**，不构成运行期强制判定（D-87-9=A）。回填语句需幂等（`WHERE environment='UNKNOWN'`）。318/331 按 `trade_accounts.id` 处理（与 `system-trading.md` 的 `trade:reconcile:318` 口径一致）；若实际为资金账号，则按 `(broker_id,user_id,trade_front)` 唯一定位后再回填。

**downgrade**：先统计 `environment <> 'UNKNOWN'` 行数并导出分类结果，再 `drop_constraint` + `drop_column`；有分类数据时不得静默丢弃（写审计/发布说明）。回滚代码即恢复「手动单一律要求 live_enabled」的旧行为，属更严格方向，安全。

### 2A.4 识别规则（创建/编辑/API/UI/历史）

| 场景 | 规则 | 歧义处理 |
|---|---|---|
| 创建 API | `AccountIn.environment: Literal['LIVE','SIM'] \| None`；省略存 `UNKNOWN`；非法值 422；大小写归一化 | 省略/未知 → `UNKNOWN`，出口按 LIVE |
| 创建 UI | 表单增加「账号环境」选择（实盘 / 仿真）；默认「未分类（按实盘校验）」，等价于不提交 `environment`；选择仿真时提示「请确认该账号确为仿真柜台（常见 SimNow/TTS）」，`broker_id` 非 9999 时显示警告但不阻断 | 用户不选 → `UNKNOWN`，不默认 SIM |
| 编辑 | 允许改环境（D-87-10=A：owner+admin，变更审计）；保存后写 `account.environment_changed` 审计，包含 actor/account_id/owner_id/old/new/broker_id | 改为 SIM 但 `broker_id` 不在提示集合 → **仍存 SIM、effective=SIM**，UI/审计记录 `broker_hint_warning`（不阻断、不降级） |
| 读取 API | `GET /api/accounts` 返回 `environment` 与只读 `effective_environment`；建议同时返回 `environment_warning`（如 `BROKER_NOT_IN_SIM_HINTS`，可为 null）；不返回任何凭证 | 缺列/读失败 → 请求失败，不返回默认值 |
| 历史账号 | 由 migration/人工按 §2A.3 回填 | 未确认行保持 `UNKNOWN` |
| 自动识别 | **不允许**从 `trade_front`/`md_front`/名称猜测；`broker_id` 仅用于**提示**，不参与 SIM/LIVE 判定 | 不匹配 → 仍按显式环境，显示警告 |

**服务端判定契约**（唯一实现，供出口、账号视图与前端共用）：

```text
effective_environment(raw_environment):
    raw = upper(trim(raw_environment or "UNKNOWN"))
    if raw == "SIM":
        return "SIM"
    return "LIVE"        # LIVE / UNKNOWN / 非法 / 读取失败

environment_warning(raw_environment, broker_id) -> str | None:
    raw = upper(trim(raw_environment or "UNKNOWN"))
    if raw == "SIM" and broker_id not in SIM_BROKER_HINT_IDS:
        return "BROKER_NOT_IN_SIM_HINTS"   # 仅提示；不影响 effective_environment
    return None
```

### 2A.5 出口校验契约

| 单据类型 | 身份解析 | 校验顺序 | `live_enabled` 判定 |
|---|---|---|---|
| 手动单（`instance_id in ("", "manual")`） | `account_id` → `trade_accounts` → `owner_id` → `web_users` | 1) 账号存在；2) `owner_id` 非空；3) 用户存在且 `status=active`；4) 计算 `effective_environment`（`broker_id` 仅生成 `environment_warning`，不参与判定）；5) LIVE 时校验 `live_enabled` | `effective_environment=SIM` → 不要求；`=LIVE` → 必须为 true |
| 策略单 | `instance_id` → `strategy_instances` → `owner_id` → `web_users` | 1) 实例存在；2) `owner_id` 非空；3) 用户存在且 `status=active`；4) `mode=LIVE` 时校验 `live_enabled` | 仅 `instance.mode=LIVE` 要求；SIM/SHADOW 不要求（INV-87-13） |

- 手动单缺少 `account_id`、账号不存在、账号 `owner_id IS NULL`、用户不存在/禁用：拒绝。
- 策略实例不存在、`owner_id IS NULL`、用户不存在/禁用：拒绝（沿用现有口径）。
- 查库异常：向上抛，由 `_consume_orders` 按「权限校验数据库不可用」拒绝报单（fail-closed），**不得**使用缓存中的「允许」结论。
- 每次报单都重新读库，不缓存环境/权限结论；环境在 API 审计后被修改时，以出口读取到的当前值为准。

**拒绝原因与证据**：

| 原因码 | 触发 | 用户可读文案（`trade.order.status.msg` 前缀保持「拒绝报单: 权限已撤销」） |
|---|---|---|
| `PERMISSION_USER_DISABLED` | 用户不存在/`status != active` | 用户已被管理员禁用 |
| `PERMISSION_LIVE_DISABLED` | `effective_environment=LIVE` 且 `live_enabled=false` | 实盘权限已关闭 |
| `PERMISSION_ACCOUNT_ENV_UNKNOWN`（新增） | 环境缺失/`UNKNOWN`/非法，且 `live_enabled=false` | 账号环境未知，已按实盘处理且实盘权限已关闭 |
| `PERMISSION_OWNER_MISSING` | 账号/实例 owner 为空 | 实例缺少有效归属用户 |

> **删除 `PERMISSION_ACCOUNT_ENV_MISMATCH`**：`broker_id` 不匹配不再构成拒绝原因（D-87-9=A）。声明 `SIM` 且 `broker_id` 非 9999 时，仅记录 `environment_warning=BROKER_NOT_IN_SIM_HINTS`（放行/拒绝均写 detail 与 WARN 日志），**不改变权限结论**。

拒绝落库（沿用 `_deny_order_by_permission`）：

- `risk_events.rule='PERMISSION_REVOKED'`，`severity='P0'`；
- `detail` 必含：`order_kind`（`MANUAL`/`STRATEGY`）、`instance_id`、`account_id`、`account_environment`（原始值）、`effective_environment`、`broker_id`、`environment_warning`（可为 null）、`live_enabled`、`mode`、`reason_code`、`reason`；
- `audit_log.action='trade.order.permission_revoked'`；
- 审计/风险事件落库失败不回滚「拒绝」这一安全结果，但必须 ERROR 日志/告警（沿用 INV-87-5 口径）。

**放行审计**：

- 手动单 `audit_log.action='manual_order'` 的 `detail` 增加：`account_environment`、`effective_environment`、`live_check`（`SIM_NOT_REQUIRED`/`LIVE_PASSED`/`UNKNOWN_AS_LIVE`）、`environment_warning`；
- 策略单放行沿用现有 `strategy.start`/订单状态链路，不新增每单放行审计（避免刷屏）。

### 2A.6 失败路径（fail-closed 优先）

| 步骤 | 失败 | 行为 |
|---|---|---|
| 账号读取 | 账号不存在/已删除 | 拒绝；回 ERROR 回执 + 审计；可新增 `PERMISSION_ACCOUNT_MISSING`，但不得放行 |
| owner 解析 | `owner_id IS NULL` | 拒绝（INV-87-17） |
| 用户读取 | 用户不存在/`status=disabled` | 拒绝（INV-87-8），先于环境判断 |
| 环境读取 | 列为 `NULL`/空/非法/`UNKNOWN` | `effective_environment=LIVE`；`live_enabled=false` 时拒绝，`true` 时放行并记录 `UNKNOWN_AS_LIVE` |
| 环境读取 | 声明 `SIM` 但 `broker_id` 不在提示集合 | **仍按 SIM**；记录 `environment_warning=BROKER_NOT_IN_SIM_HINTS` 与 WARN 日志；不拒绝、不降级为 LIVE（INV-87-18） |
| 环境读取 | DB 不可用/列不存在（migration 未执行） | 异常上抛 → 拒绝报单 + 告警；不得回退到「按 SIM 放行」 |
| 环境变更并发 | API 审计后、出口校验前被改为 SIM/LIVE | 以出口读到的当前值为准；拒绝时 detail 记录当前值；不追溯已放行订单 |
| 审计写入 | 手动 API 的 `manual_order` 审计失败 | 拒绝下单（审计先行，沿用现状） |
| 拒绝落库 | risk/audit 写失败 | 仍回 ERROR 回执并告警；不得因落库失败改为放行 |
| migration | upgrade 失败 | 部署中止，不启动新代码；不得以缺列状态运行 |

### 2A.7 兼容 / 迁移 / 回滚 / 验收顺序

- **API 兼容**：新增字段为加性变更；旧客户端省略 `environment` → `UNKNOWN`（fail-closed）。旧前端忽略新字段，不会崩。
- **行为变化**：仅「手动单 + effective SIM + `live_enabled=false`」从拒绝变为放行；其余路径更严格或不变。原 D-87-9=B 下「声明 SIM 但 broker 不匹配 → 按 LIVE」的行为**取消**：现按显式 SIM 放行并提示警告（D-87-9=A）。
- **部署顺序**：migration 与新镜像同批；必须先完成 migration 再启动新 `trade_gateway`。若先上新代码后 migration，手动单会因列缺失全部拒绝（安全但不可用）。
- **前端顺序**：API/迁移 → 前端账号页环境选择与标签。E2E/旧客户端创建的账号为 `UNKNOWN`，在有 `live_enabled` 的用户下仍可手动下单；`live_enabled=false` 的 SimNow 用户需先完成 318/331 回填或 UI 选择 SIM。
- **回滚**：回滚代码即恢复旧「手动单一律要求 live_enabled」；`environment` 列可保留（旧代码忽略）。若必须 drop 列，先导出分类结果。已放行订单不回滚。
- **B-014 与 B-011 顺序**：B-014 设计确认 → Wave A1-7a（schema/API/UI，无权限行为变化）→ Wave A1-7b（出口手动单校验）→ B-011 手动单部分复验。B-011 的「禁用全停/live 只停 LIVE/出口拒绝/不自动恢复/审计」可并行复验，但 **B-011 整体关闭必须等 A1-7b**。
- **与 F-82 关系**：权限校验仍在幂等占位之前；拒绝不写 `orders` 占位；不改变 `idempotency_key` 生成与订单状态机。A1-82-05 回归必须保持通过。

### 2A.8 前端 / API 影响

| 层 | 位置 | 改动 |
|---|---|---|
| API | `trading/router/accounts.py`、`account_service.py` | `AccountIn/AccountPatch/_to_view` 增加 `environment`；视图增加只读 `effective_environment` 与 `environment_warning`；环境变更写审计 |
| 出口 | `processes/trade_gateway.py::_order_permission_denied` | 手动单分支改用 `effective_environment`；新增原因码与 detail；`broker_id` 只写 warning，不参与拒绝 |
| 前端 API | `frontend/src/api/accounts.ts` | `TradeAccountView`/`AccountPayload` 增加字段 |
| 前端页面 | `frontend/src/views/AccountsView.vue` | 表单增加环境选择；卡片显示「实盘/仿真/未分类（按实盘）」；声明 SIM 但 broker 非 9999 时显示黄色警告（不阻断保存）；把现有前置提示改为「仿真前置（仅交易时段）」，明确不是环境判定 |
| 用户管理文案 | `frontend/src/views/UsersView.vue` | 「实盘授权仅控制 LIVE 实例」改为「LIVE 实例与实盘账号手动单」；不改逻辑 |
| 手动下单页 | 无必改 | 拒绝仍以 `trade.order.status=ERROR` 异步回执展示；若需同步 HTTP 拒绝，另立决策（见 D-87-12） |
| 策略页 | 无改（默认） | 若 D-87-11 选择将账号环境用于策略单，则另批改 `StrategiesView` 与 `strategy_service` |

### 2A.9 验收矩阵

| 编号 | 验收项 | 执行方式 | 判定 |
|---|---|---|---|
| A1-87-10 | schema/migration | `alembic upgrade head` 后执行 `\d+ trade_accounts`（或 `pytest backend/tests/persistence/test_models.py -k environment`，新增） | `environment` 存在、`NOT NULL`、默认 `UNKNOWN`、CHECK 约束存在；`down_revision` 指向落地时 head（设计时为 `e2f3a4b5c6d7`） |
| A1-87-11 | 现有账号分类 | SQL：`SELECT id, user_id, broker_id, environment FROM trade_accounts WHERE id IN (318,331);` | 318/331 均为 `SIM`；TTS 20998 在测试库为 `SIM`；其他行为 `UNKNOWN`（不得靠前置猜测） |
| A1-87-12 | SIM 手动放行 | `bash scripts/agent/test.sh pytest backend/tests/processes/test_trade_gateway.py -k manual_sim` | `live_enabled=false` 的 SIM 账号手动单：executor 被调用 1 次；无 `PERMISSION_REVOKED`；`manual_order` 审计字段在 A1-87-21/22 验 |
| A1-87-13 | LIVE 手动拒绝 | 同上 `-k manual_live_denied` | executor 0 次；`trade.order.status.status=ERROR` 且含「实盘权限已关闭」；`risk_events` 1 条；`audit_log` 至少 1 条（直接调 gateway 为 `permission_revoked`；经 API 另有 `manual_order`）；无 `orders` 占位 |
| A1-87-14 | LIVE 手动放行 | 同上 `-k manual_live_allowed` | `live_enabled=true` 时 executor 1 次；无风险事件 |
| A1-87-15 | disabled 全拒 | 同上 `-k manual_disabled`（SIM+LIVE 参数化） | 两种环境均 executor 0 次、ERROR 回执、risk 事件 1 条/单 |
| A1-87-16 | 未知/缺失 fail-closed | 同上 `-k environment_fail_closed`（`NULL`/`UNKNOWN`/非法值/读取失败） | 一律按 LIVE：`live_enabled=false` 拒绝；`true` 放行；detail 记录原始/effective 值 |
| A1-87-25 | broker 仅警告 | 同上 `-k "sim_broker_warning or environment_warning"`（声明 SIM + `broker_id=8888`，分别 `live_enabled=false/true`） | `effective_environment=SIM`；`live_enabled=false` 仍放行；API/审计含 `environment_warning=BROKER_NOT_IN_SIM_HINTS`；无 `PERMISSION_REVOKED`；**不得**降级为 LIVE |
| A1-87-17 | owner/账号缺失 | 同上 `-k "owner_missing or account_missing"` | 手动单/策略单均拒绝，无柜台调用；沿用「缺少有效归属用户」或新增明确文案 |
| A1-87-18 | DB 不可用 | 同文件 `-k db_unavailable` | 拒绝报单，ERROR 含「数据库不可用」；executor 0 次 |
| A1-87-19 | 策略单回归 | `-k "active_sim_owner or live_owner"` | SIM + `live_enabled=false` 仍放行；LIVE + `false` 仍拒绝；环境字段不影响策略分支 |
| A1-87-20 | F-82 幂等回归 | `-k idempot` + 新增「权限拒绝不占位」用例 | 同 key 第二次仍被抑制；权限拒绝后无占位；权限恢复后同 key 首次执行仍至多 1 笔 |
| A1-87-21 | API/UI | `bash scripts/agent/test.sh pytest backend/tests/processes/test_trading_router.py`；`bash scripts/agent/test.sh r2`；`bash scripts/agent/test.sh e2e tests/e2e/accounts.spec.ts` | 账号视图含 `environment/effective_environment/environment_warning`；表单可选；broker 非提示集合时显示警告；`vue-tsc` 退出码 0；E2E 全绿 |
| A1-87-22 | 审计完整性 | SQL：`audit_log WHERE action IN ('manual_order','account.environment_changed','trade.order.permission_revoked')`；`risk_events WHERE rule='PERMISSION_REVOKED'` | 放行/拒绝均有记录；含 actor/account_id/owner_id/原始与 effective 环境/`environment_warning`/时间；条数与操作次数一致 |
| A1-87-23 | 回归 | `bash scripts/agent/test.sh r1`；合并门禁 `bash scripts/agent/test.sh r0` 一次 | `0 failed, 0 error`；新增测试已在 R1 覆盖（`test_trade_gateway.py` 已在 `regression-r1.txt`） |
| A1-87-24 | 真实链路（B-011） | 用持有 SIM 账号（318/331 或测试库新建 SimNow 账号）且 `live_enabled=false` 的用户提交手动单 → 观察 `trade.order.status` 与 gateway 日志；证据落 `backend/data/acceptance/b014-<date>/` | SIM 手动单不被权限拒绝并进入正常报单流程；若柜台/时段/会话不可用记 `BLOCKED(时段/会话)`，不判代码失败 |

### 2A.10 本项非目标

- 不自动探测账号是实盘还是仿真（不连柜台、不按前置/名称猜测）。
- 不做 `broker_id` 白名单强制判定（D-87-9=A）：broker 只提示，不阻断、不降级、不把 `UNKNOWN` 提升为 SIM。
- 不改策略实例 `mode` 语义、不让账号环境影响策略单（除非 D-87-11 另行裁决）。**该非目标仅适用于 B-014；B-016（§2B）已裁决按账号环境，A1-7c 取消。**
- 不改变 F-82 的幂等键、订单状态机、PENDING 执行与取消逻辑。
- 不在环境变更时自动撤单、停实例、取消 PENDING。
- 不做账号 CRUD 的全量审计（本批只补环境相关审计）。
- 不合并/迁移 318/331 历史行。
- 不做手动下单 API 的同步 HTTP 拒绝（默认仍由出口异步回执；见 D-87-12）。
- 不改前端交易页的下单交互与展示逻辑。

### 2A.11 风险

1. **显式误标**（中高，已接受）：D-87-9=A 后 `broker_id` 不再阻断，owner 可把实盘账号标为 `SIM`，从而在 `live_enabled=false` 时仍可手动下单。缓解：D-87-10=A 的 owner+admin 权限、`account.environment_changed` 审计、UI 黄色警告（broker 非 9999）、发布说明明确“环境由用户自行选择并承担责任”。**不再声称 broker 守卫可阻断自报。**
2. **`broker_id=9999` 提示噪声**（低）：若未来出现使用 9999 的真实资金账号，只会被提示、不会被误判为 SIM；反之真实账号若不用 9999 但被标 SIM，也只提示不阻断。提示集合仅影响 UX，不影响权限。
3. **旧客户端/旧 E2E 创建 UNKNOWN**（中）：SimNow 账号在 `live_enabled=false` 的手动单会被拒，直到回填或 UI 选择 SIM。缓解：migration 回填 318/331 + 发布说明。
4. **策略 `SIM` 实例绑定 LIVE 账号**（高，既有缺口）：本批不改变策略分支，`mode=SIM` 仍可在 LIVE 账号上绕过 `live_enabled`。见 D-87-11，引入 LIVE 账号前必须裁决。**B-016（§2B）已收敛：实例不再有用户可选 SIM/LIVE，执行环境由绑定账号决定；本风险在 A1-8b 落地后关闭。**
5. **部署顺序**（中）：新 `trade_gateway` 先于 migration 会导致所有手动单因列缺失被拒；必须以 migration→新镜像顺序发布，并在发布单注明。

### 2A.12 决策记录（2026-11-08 用户确认；本表已闭环）

| 编号 | 问题 | 选项 | 结论（2026-11-08） |
|---|---|---|---|
| D-87-7 | 现有 318/331（及测试库 TTS 20998）是否全部归 `SIM`？ | A. 全部 SIM（318/331 = SimNow 9999）<br>B. 其中某行是 LIVE<br>C. 暂不分类，全部留 UNKNOWN | **A 已确认**；TTS 仅测试库分类，不进生产 migration |
| D-87-8 | 新账号 `environment` 默认值？ | A. `UNKNOWN`（按实盘，fail-closed）<br>B. 默认 `LIVE`<br>C. 默认 `SIM` | **A 已确认**；UI 要求用户显式选择，绝不默认 SIM |
| D-87-9 | SIM 的信任规则？ | A. 显式声明 `SIM` 即按 SIM，`broker_id` 仅提示/警告<br>B. 声明 `SIM` 且 `broker_id` 在仿真白名单才按 SIM<br>C. 仅管理员可标 SIM | **A 已确认（用户 2026-11-08：环境由用户自己选择）**；B 的“必须 broker 白名单才 SIM”强制规则**删除**；C 不采用（与 D-87-10=A 冲突） |
| D-87-10 | 谁可以创建/修改 `environment`？ | A. owner + admin，变更审计<br>B. 仅 admin，owner 只读 | **A 已确认**（原推荐中的“+D-87-9=B broker 守卫”作废；治理改为审计+UI 警告） |
| D-87-11 | `mode=SIM` 实例绑定 effective LIVE 账号如何处理？ | A. 本批不变（仅 `instance.mode`，既有缺口保留）<br>B. 出口按 effective env 补 `live_enabled` 校验（SIM 实例在 LIVE 账号上也不再绕过）<br>C. 启动时拒绝 SIM 实例绑定 LIVE 账号 | **已由 B-016/§2B 收敛**：实例不设用户可选模式，执行环境由绑定账号决定，策略单按账号环境校验；原“本批 A”仅适用于 A1-8b 落地前。A1-7c 取消。 |
| D-87-12 | 手动单被权限拒绝是否要同步 HTTP 4xx？ | A. 维持异步 `trade.order.status=ERROR`（现有模式）<br>B. API 同步预检并返回 4xx（需复用同一判定） | **A 已确认**；B 会引入第二判定点，另立批次 |

---

## 2B. F-87 补遗：实例绑定激活账号与受控切换（B-016）

> 对应 `inventory.md §8.6` 1/3/4/5/6/7/8 与 `backlog.md` B-016。
> 本节**取代** §2A 的临时口径 INV-87-13 / D-87-11=A（“策略单仍按 `instance.mode`”）：
> 自本节起，策略实例是否实盘由**启动绑定的交易账号环境**判定，不再由用户选择的实例模式判定。
> 与 B-014 共用 `effective_environment`（§2A.4 唯一实现）；不改回测归属/流程、不改 PENDING
> 创建/执行/跳空语义（§8.1）、不改手动单 `live_enabled` 语义（§8.3）。
> 读取纪律：实现本批只读本节 + §2A.2/§2A.4 + §4 的 Wave A1-8a..8d + 本节点名的文件。

### 2B.0 代码事实（2026-11-08 工作区，以代码为准）

| 编号 | 事实 | 位置 | 对设计的影响 |
|---|---|---|---|
| E-16-1 | `InstanceMode` 取值 `SHADOW/SIM/LIVE/PAUSED`；`PAUSED` 无任何引用 | `trading/domain/model/strategy.py:31-37` | 枚举需收敛；删除 SHADOW/PAUSED，保留/新增 SIM、LIVE、BACKTEST |
| E-16-2 | `strategy_instances` 有 `mode`（NOT NULL，默认 `SHADOW`），**无 `account_id`**；PENDING 表已有 `account_id` | `infrastructure/persistence/models.py:122-157, 175-214` | 必须 migration；PENDING 无需加列 |
| E-16-3 | 运行期账号只在 supervisor 内存：`resolve_runtime_account` 对非 SHADOW 取 owner 的 active，无则 `NoActiveAccountError`；`ensure_runtime_account` 每 5s 或下单前校验 active 变化，变化即 STOPPED + P0 | `processes/strategy_core.py:98-132, 483-511, 534-536` | 现有兜底可复用；但“启动绑定点”应前移到 start API，避免 API 返回 STARTING 后账号被切换的竞态 |
| E-16-4 | 父进程发布订单前给 `payload["account_id"]=runtime_account_id`；PENDING 订单用快照账号；出口按 `account_id` 路由 | `processes/strategy_core.py:600-660`、`trade_gateway.py:900-940`、`bus_order_port.py:76-95` | 策略单天然带账号；出口可校验“订单账号=实例绑定账号” |
| E-16-5 | `StrategyRuntime.external_fills = mode is not SHADOW`；`strategy_backtest` 要求 SHADOW runtime；`backtest_service` 创建 runtime 用 `mode="SHADOW"`；旧引擎 `BacktestEngine` 用 `InstanceMode.SIM` | `application/strategy_runtime.py:366`、`application/strategy_backtest.py:61-62`、`application/backtest_service.py:476`、`infrastructure/backtest/engine.py:97` | BACKTEST 必须成为唯一内部回测模式；SIM/LIVE 仅由账号环境推导 |
| E-16-6 | `create_instance` 默认 `mode="SIM"`、`VALID_MODES=("SHADOW","SIM","LIVE")`；配额 `ensure_instance_create` 按 `mode` 校验 LIVE 实例数与 `live_enabled`；API `InstanceCreate.mode` 默认 SIM | `application/strategy_service.py:41, 217-260`、`application/quota_service.py:100-135`、`router/strategies.py:51-56` | 创建请求去 mode；实盘配额改到启动时按账号环境校验 |
| E-16-7 | `start_instance` 只在 `mode=="LIVE"` 时校验 `live_enabled`，**不查 active 账号**；无账号由 supervisor 置 STOPPED | `application/strategy_service.py:270-320` | start 必须同步查 active 并拒绝；实例保持 STOPPED |
| E-16-8 | `stop_instance` 提交 STOPPED 后取消该实例 PENDING；`set_instance_status(STOPPED)` 也取消；**批量 `stop_instances_by_owner` 只写状态、不取消 PENDING** | `application/strategy_service.py:330-360, 370-430, 700-730` | 受控切换不能直接复用批量停止；必须逐个/显式取消 PENDING |
| E-16-9 | `AccountService.activate` 原子撤销同 owner 其他 active 并激活；提交后对旧账号取消 PENDING；广播 `trade.account` 给 gateway；**不检查活动实例** | `application/account_service.py:161-200`、`router/accounts.py:109-135` | 需加“有活动实例默认拒绝”；受控切换需原子事务 |
| E-16-10 | 出口策略单按 `instance.mode=="LIVE"` 要求 `live_enabled`；手动单当前无条件要求（B-014 待改） | `processes/trade_gateway.py:261-299` | 策略分支改账号环境；手动分支留给 A1-7b，避免同文件双改 |
| E-16-11 | `list_permission_revoked_owners`、`stop_instances_by_owner(live_only)`、PENDING `_inactive_reason` 都按 `instance.mode=="LIVE"` | `application/strategy_service.py:466-540`、`application/pending_signal_service.py:1120-1140` | 全部改为账号环境；无绑定/账号缺失按 LIVE fail-closed |
| E-16-12 | 前端实例表单 `mode` 默认 SHADOW、选项 SHADOW/SIM/LIVE、`modeLabel`；策略页无 PENDING 展示、无账号提示 | `frontend/src/views/StrategiesView.vue:196-221, 323, 420, 508` | 删除模式选择；改为展示“绑定账号（环境）”；无账号提示 |
| E-16-13 | 前端切换账号先 reset store 再 `activate`，成功 dispatch `trade-account-changed`；无持仓/挂单/活动实例提示 | `frontend/src/components/AccountSwitcher.vue:26-43`、`views/AccountsView.vue:159-167` | 增加切换预检与强提示；失败恢复原账号 |
| E-16-14 | 前端已按 `activeId` 请求 positions/orders；无 activeId 空态 | `frontend/src/stores/account.ts:61-116` | “切 B 显示 B、切回 A 显示 A”已满足，无需新增跨账号聚合 |
| E-16-15 | `ShadowEngine`/`run_shadow` 只服务 `strategy_core` 无 `--from-db` 的调试 CLI；生产 supervisor 走 `StrategyRuntime` | `processes/strategy_core.py:39, 752-909`、`application/shadow.py` | 可删除调试链路；保留 class 内 `_consume_fills`（生产成交回报） |
| E-16-16 | `backtest_runs` 独立表、有 `owner_id`；回测不写 `strategy_instances` | `infrastructure/persistence/models.py:457-490` | 回测不受实例绑定影响 |
| E-16-17 | 当前 alembic 主 head 为 `e2f3a4b5c6d7`；B-014 的 `trade_accounts.environment` **尚未实现** | `backend/migrations/versions/`、§2A | B-016 的账号环境判定依赖 A1-7a；未落地前 8b 不得开工 |
| E-16-18 | `StrategyRuntime` 的 `state` 是整个实例一份，不按账号隔离；启动恢复只按 `account_id` 过滤 trades/positions | `application/strategy_service.py:545-610`、`application/strategy_runtime.py:420-427` | 跨账号重启时 state 会沿用；必须写审计并在 UI 提示（见 2B.12 风险） |

### 2B.1 背景与目标（一句话）

让策略实例不再由用户选择 SHADOW/SIM/LIVE，而是在启动时绑定该 owner 当前激活交易账号、由账号 `effective_environment` 决定仿真/实盘；运行中切换账号改为“先停实例（取消 PENDING）→ 切 active → 新账号手动重启”的受控流程。

### 2B.2 概念与不变量

**概念**：

- `bound_account`：实例最近一次启动绑定的交易账号，持久化在 `strategy_instances.account_id`；停止后保留，作为“最后绑定账号”供展示/审计，但**不参与运行期判定**。
- `execution_environment`：启动时由 `bound_account` 的 `effective_environment` 推导并写入实例的**快照**（`SIM`/`LIVE`），仅供展示/审计与巡检初筛；出口与配额每次重新计算 `effective_environment`，不信任快照。
- `BACKTEST`：仅回测内核模式，只存在于进程内/回测 runtime，不写入用户实例表、不要求账号。

**不变量**：

- **INV-16-1（归属不变）** 策略、策略版本、回测任务、策略实例归属 `owner_id`；交易账号不拥有策略。实例只能绑定 `owner_id` 相同的账号。
- **INV-16-2（单 active）** 每 owner 同一时刻至多一个 `trade_accounts.is_active=true`；实例同一时刻至多绑定一个账号；不做多 active 并行。
- **INV-16-3（启动绑定点唯一）** 只有 `start_instance` 在事务内解析 active 账号并写入 `account_id/execution_environment/bound_at`；supervisor 只读取该绑定，不再重新解析 active。重复 start 幂等：已 STARTING/RUNNING 的实例再次 start 返回当前状态，不改绑定。
- **INV-16-4（无账号 fail-closed）** owner 无 active 账号时 `POST /instances/{id}/start` 同步拒绝（4xx、可读文案），实例保持 STOPPED；supervisor 作为兜底，读不到绑定账号时置 STOPPED + 审计，不得以空账号启动。
- **INV-16-5（环境唯一来源）** 实例执行环境只由 `effective_environment(bound_account.environment)` 决定；禁止从 `mode`、前端提交值、账号名、前置地址推断，也禁止用 `broker_id` 反推。环境缺失/未知/非法/读取失败一律按 LIVE（§2A INV-87-11）；`broker_id` 不匹配仅提示警告，不改变判定（§2A INV-87-18）。
- **INV-16-6（LIVE 权限）** `execution_environment=LIVE` 的实例启动要求 owner `live_enabled=true`（管理员按现有 `_admin` 豁免保持）；SIM 不要求；`status=disabled` 任意环境拒绝启动/报单。
- **INV-16-7（跨账号禁止）** 策略订单的 `account_id` 必须非空、等于 `strategy_instances.account_id`、且账号 `owner_id` 等于实例 `owner_id`；任一不满足即拒绝，不下发柜台。
- **INV-16-8（受控切换）** 有 STARTING/RECOVERING/RUNNING 实例时，默认 `activate` 返回 409 且不改变 active；显式 `stop_instances=true` 才执行“停实例（含取消 PENDING）→ 切 active”。运行期 `ensure_runtime_account` 保留为最后防线。
- **INV-16-9（停止即取消 PENDING）** 主动停止、受控切换、无账号/账号失权导致的 STOPPED，必须将该实例 ACTIVE PENDING（PENDING/EXECUTING）置 CANCELLED；不得在重启后恢复执行。挂单不自动撤（D-87-3=A）。
- **INV-16-10（不迁移）** 切换账号不迁移旧账号的持仓、挂单、成交、资金、PENDING；旧账号数据仍归属旧账号；页面按 active 账号展示，切回可见。
- **INV-16-11（回测不变）** 回测不要求、不绑定交易账号，不写 `strategy_instances`；`BacktestBroker` 只用于回测；BACKTEST 不触发实盘权限校验。
- **INV-16-12（BACKTEST 内部）** 用户实例不得以 BACKTEST 运行；BACKTEST 只出现在回测 runtime/进程内。用户可见模式选择与 SHADOW 入口全部删除。
- **INV-16-13（可观测）** 绑定、重绑、受控切换、无账号拒绝、跨账号拒绝、PENDING 取消均写 `audit_log`；权限/跨账号拒绝另写 `risk_events`；禁止静默丢弃。
- **INV-16-14（并发安全）** `activate` 与 `start_instance` 对 `web_users` 行使用一致锁序（先 user 后 account），受控切换的“停实例+取消 PENDING+切 active”在同一 DB 事务内提交；失败整批回滚，不得出现“实例已停但 active 未切”或“active 已切但实例仍在跑”。

### 2B.3 数据模型

采用“实例持久绑定 + 环境快照 + legacy mode 占位”，不新增绑定历史表（历史靠 `audit_log`，避免过度设计）。

| 列 | 类型 | 默认 | 约束/索引 | 说明 |
|---|---|---|---|---|
| `account_id` | `integer` | `NULL` | `FK trade_accounts.id ON DELETE SET NULL`；索引 `ix_strategy_instances_account_id` | 启动时写入；停止后保留“最后绑定账号”；历史实例为 NULL |
| `execution_environment` | `varchar(8)` | `NULL` | `CHECK (execution_environment IN ('SIM','LIVE'))`，约束名 `ck_strategy_instances_exec_env` | 启动时快照；仅展示/审计/巡检初筛；判定必须实时重算 |
| `bound_at` | `timestamptz` | `NULL` | — | 最近一次绑定时间 |
| `mode` | `varchar(16)` | `'SIM'` | 保留 `NOT NULL`；**legacy** | 不再参与任何判定；新实例写 `SIM` 占位；历史 SHADOW 行迁移为 `SIM`（见 2C） |

**为什么保留 `mode` 而不删列**：

- 回滚兼容：旧代码 `InstanceMode(mode.upper())` 需要合法值；若新实例写 NULL，回滚后构造 runtime 会崩溃。
- 历史审计：保留原值可追溯；删除列会丢历史。
- 代价是“双语义”风险：必须在代码评审与巡检中禁止再读 `mode` 做权限/执行判定；`grep "instance.mode\|StrategyInstance.mode"` 只允许出现在 legacy 注释/回填脚本。

**备选（不推荐）**：

- A. `mode` 改 nullable 默认 NULL：更干净，但回滚旧代码崩溃；需回滚脚本先回填。
- B. drop `mode` 列：最干净，但丢历史且回滚成本最高。

**与 B-014 / PENDING 的关系**：

- `trade_accounts.environment`（B-014）是账号声明值；`effective_environment` 是唯一判定，**以显式 `environment` 为准**；`broker_id` 仅用于提示（§2A D-87-9=A / INV-87-18）。
- `strategy_pending_signals.account_id` 已存在，继续作为 PENDING 的账号隔离键；不新增列。
- `orders.account_id` / `trades.account_id` 已存在，作为成交/持仓归属的权威；不迁移。

**migration（B-016，文件名以实现为准，`down_revision` 指向落地时 head）**：

1. `add_column('strategy_instances', Column('account_id', Integer, ForeignKey('trade_accounts.id', ondelete='SET NULL'), nullable=True))` + 索引。
2. `add_column('strategy_instances', Column('execution_environment', String(8), nullable=True))` + CHECK。
3. `add_column('strategy_instances', Column('bound_at', DateTime(timezone=True), nullable=True))`。
4. **不回填** `account_id`：历史实例无法可靠推断当时账号；按“未绑定”处理，启动时重新绑定当前 active（避免把实例错绑到现在的 active）。
5. 部署前由 ops 停全部实例；migration 不改 `status`，不自动启动。
6. `downgrade`：统计 `account_id/execution_environment` 非 NULL 行数并导出/写发布说明；有数据时不得静默丢弃；随后 drop 索引/约束/列。

### 2B.4 执行语义

**领域枚举收敛**（与 2C 同批）：

```python
class InstanceMode(StrEnum):
    SIM = "SIM"          # 由账号 effective_environment 推导
    LIVE = "LIVE"        # 由账号 effective_environment 推导
    BACKTEST = "BACKTEST"  # 仅回测内核
```

- 删除 `SHADOW`、`PAUSED`。
- `StrategyRuntime.external_fills = mode in (SIM, LIVE)`；`BACKTEST` 走 `BacktestBroker`。
- `strategy_backtest` 的校验文案由“要求 SHADOW runtime”改为“要求 BACKTEST runtime（BacktestBroker）”。
- 用户实例运行时的 `mode` 入参由 supervisor 根据 `execution_environment` 传入（SIM/LIVE），不读 DB `mode`。

**创建实例**：

- API `InstanceCreate` 删除 `mode` 字段；前端不再提交；旧客户端多传 `mode` 由 Pydantic 默认忽略（不 422），避免旧前端硬失败。
- `create_instance` 删除 `mode/live_enabled` 参数与 `VALID_MODES` 校验；DB `mode` 写 `SIM` legacy 占位；`account_id/execution_environment/bound_at=NULL`。
- **允许无 active 账号创建 STOPPED 实例**（用户可先配置、后开账号）；启动时再强制。
- 配额：`ensure_instance_create` 只校验策略数/总实例数/单实例品种数；**实盘实例数配额移到启动**（见下）。

**启动实例（唯一绑定点）**：

1. `start_instance` 在事务内对 `web_users` 行取 `FOR SHARE`（沿用 F-87/D-87-5），校验 `status=active`。
2. `AccountService.get_active_account(owner_id)`；无 → `ValidationError("请先创建并激活交易账号")`，实例保持 STOPPED，不写 STARTING，写审计 `strategy.start_rejected`。
3. 计算 `env = effective_environment(account.environment)`（§2A.4；`broker_id` 不参与）。
4. `env=LIVE` 且非管理员且 `owner.live_enabled=false` → 拒绝（文案“实盘权限已关闭”）。
5. 配额：`count(StrategyInstance where owner_id=owner and status in ACTIVE_STATUSES and execution_environment='LIVE') < max_live_instances`；仅 `env=LIVE` 时校验；管理员绕过。**并发 start 必须用 per-user advisory lock（复用 `_lock_user_quota`）串行化“计数+写入”**；`web_users FOR SHARE` 允许多个 start 并发，不能单独承担配额互斥。
6. 同事务写 `account_id`、`execution_environment=env`、`bound_at=now()`、`status=STARTING`、`last_error=NULL`；写审计 `strategy.start`（含 account_id/environment/old_account_id）。
7. 返回实例视图（含 `account_id/execution_environment`）。重复 start：若已活动，直接返回当前状态，不改绑定。

**supervisor**：

- `load_runtime_payload` 返回 `account_id`（实例持久绑定）。
- `resolve_runtime_account` 改为读取实例 `account_id`；为 NULL → `NoActiveAccountError`（STOPPED + `strategy.no_active_account` 审计）。
- 运行期 `ensure_runtime_account` 保留：当前 active 与绑定不一致 → STOPPED + `STRATEGY_ACCOUNT_BINDING_CHANGED` P0 + 取消 PENDING。
- 沙箱入参 `account_id=bound_account_id`；`mode=execution_environment`（SIM/LIVE）。

**出口权限（`trade_gateway._order_permission_denied` 策略分支）**：

校验顺序：

1. 实例存在、`owner_id` 非空（沿用闭包端）。
2. owner 用户存在且 `status=active`。
3. `command.account_id` 非空（缺失 → 拒绝，避免旧客户端/异常路径把订单路由到未知账号）。
4. `instance.account_id` 非空且等于 `command.account_id`（不等 → `PERMISSION_ACCOUNT_BINDING_MISMATCH`）。
5. 账号存在且 `account.owner_id == instance.owner_id`（否则同级拒绝）。
6. `env=effective_environment(account.environment)`；`env=LIVE` 且 `user.live_enabled=false` → `PERMISSION_LIVE_DISABLED`。
7. 查库异常向上抛，由调用方按 DB 不可用拒绝（fail-closed）。
8. 放行不新增每单审计（沿用现状），拒绝写 `risk_events.rule='PERMISSION_REVOKED'` + `audit_log`，`detail` 增加 `account_environment/effective_environment/instance_bound_account_id`。

手动单分支**本批不改**（由 A1-7b 处理）；若 A1-7b 先落地，策略分支 rebase 到其后的文件形态，禁止按行号改。

**权限撤销/巡检联动**：

- `list_permission_revoked_owners`：活动实例 LEFT JOIN `trade_accounts`，按 `effective_environment` 判 LIVE；无绑定/账号缺失视为 LIVE（`live_only` 时停，fail-closed）；用户 disabled 全停不变。
- `stop_instances_by_owner(live_only=True)`：过滤条件由 `StrategyInstance.mode=='LIVE'` 改为“绑定账号 effective LIVE 或绑定缺失”；停止后取消该实例 PENDING（扩展为可取消，或逐个调用 `stop_instance`）。
- `pending_signal_service._inactive_reason`：`row.mode=='LIVE'` 改为按 `row.effective_environment`（SQL JOIN 账号环境）判定 `live_enabled`；`account_id IS NULL` 且实例已绑定（非 BACKTEST）→ `CANCEL_ACCOUNT_MISSING`；历史 NULL PENDING 不执行（现有 fail-closed 保持）。

**配额**：

- `ensure_instance_create` 删除 `mode/live_enabled` 参数与 LIVE 分支；保留总数/品种数。
- 新增 `ensure_instance_start(session, user_id, environment)`：锁 user 行，按 `execution_environment='LIVE'` 统计活动实例；管理员绕过。
- 语义变化：`max_live_instances` 从“LIVE 实例创建数”变为“绑定 LIVE 账号的活动实例数”；创建时不再拦截，启动时拦截（见 D-16-8）。

### 2B.5 受控切换流程（activate）

**API 契约**：

```http
POST /api/accounts/{account_id}/activate
Content-Type: application/json

{ "stop_instances": false }   # 可选；无 body 等价 false
```

**默认分支（`stop_instances=false`）**：

- **目标账号已是 active**：直接幂等返回（不要求停实例、不取消 PENDING、不广播），避免“无切换却停实例”。
- 查询该 owner 的活动实例（STARTING/RECOVERING/RUNNING）。
- 有活动实例 → `409`，`detail` 可读：“有 N 个策略实例正在运行，请先停止后再切换交易账号”，并返回 `active_instance_ids`；**不改变 active、不广播、不取消 PENDING**。
- 无活动实例 → 执行现有 activate（原子撤销旧 active + 激活新 + 取消旧账号 PENDING + 广播）。

**受控分支（`stop_instances=true`）**：

1. 开启单事务；对 `web_users` 行取 `FOR UPDATE`（与 `start_instance` 的 `FOR SHARE` 串行）。
2. 重查活动实例（防 TOCTOU）；若为空，直接执行 activate。
3. 对每个活动实例：写 `status='STOPPED'`、`last_error='交易账号切换，实例已停止，请在新账号手动重启'`；取消该实例所有 ACTIVE PENDING（`CANCELLED`，reason=`实例已停止`）；写审计 `strategy.stop`（source=account_switch）。
4. 执行 activate：撤销同 owner 其他 `is_active`、置目标 `is_active=true`；写审计 `account.switch`（old/new/stopped_instance_ids/actor）。
5. 提交。任一步失败 → 整批回滚（实例仍运行、active 不变）；返回 409/500 + 可读原因。
6. 提交后：取消旧账号 PENDING（现有 `cancel_pending_for_account`，兜底）；广播 `trade.account`（gateway 热切换）。广播失败不影响 DB 结果，记 ERROR/返回 warning。
7. 响应：账号视图 + `stopped_instance_ids`。前端据此刷新实例列表并提示“已停止 N 个实例，请在新账号手动启动”。

**失败补偿与顺序**：

| 步骤 | 失败 | 行为 |
|---|---|---|
| 活动实例检查 | 查询失败 | 500，不切 active（fail-closed） |
| 停实例/取消 PENDING | 任一步失败 | 整批回滚；实例继续运行、active 不变；返回可读错误 |
| 切 active | 失败 | 整批回滚；不出现“实例已停但 active 未切” |
| 旧账号 PENDING 取消 | 失败（提交后） | 不影响切换结果；30s `cancel_inactive_pending` 巡检兜底；ERROR 日志 |
| 广播 | 失败 | 账号已切换；gateway 5s 巡检/重连兜底；回执带 warning |
| 并发 start | 与 switch 竞争 | `web_users` 行锁串行；后到者读到新 active/实例状态，按各自规则处理 |
| 绕过 API 直接改库 | — | 运行期 `ensure_runtime_account` 5s/下单前兜底 STOPPED + P0；不保证零窗口，但不会跨账号发单 |

**为什么不是“两步非原子”**：两步会出现“实例已停、active 未切”的中间态，用户需二次操作且可能误以为切换成功；单事务回滚语义更清晰。`cancel_pending_for_instance` 当前是独立 session，实现需新增 in-session 版本（复用 `_cancel_pending_rows`）或把取消逻辑移入 `stop_instance_in_session`。**若实现评估确实不可行，必须在实现前提出设计变更并交主 agent/reviewer 裁决，不得默认退化为“先停后切”。**

### 2B.6 旧账号持仓/挂单提示

**数据来源（按权威顺序）**：

| 数据 | 来源 | 失败行为 |
|---|---|---|
| 当前 active 账号 A 的持仓 | `GET /api/trading/positions?account_id=A`（柜台快照优先，本地投影兜底） | 快照不可用 → `available=false`，提示“无法确认持仓，请自行核对”，不阻断 |
| A 的活动挂单 | `GET /api/trading/orders?account_id=A&status=...`（`orders` 表 PENDING/SUBMITTED/PARTIAL） | 查询失败 → `available=false`，提示同上，不阻断 |
| A 的活动实例 | `strategy_instances` 按 owner + 活动状态 | 查询失败 → 500，不切换（与 INV-16-8 一致） |

**预检端点（推荐新增，只读）**：

```http
GET /api/accounts/{target_account_id}/switch-preflight
```

返回：

```json
{
  "current_account_id": 318,
  "target_account_id": 331,
  "active_instances": [{"instance_id": "si-...", "status": "RUNNING"}],
  "current_positions_count": 2,
  "current_orders_count": 1,
  "positions_available": true,
  "orders_available": true
}
```

- 权限：owner 或 admin；目标账号必须属于该 owner（或 admin 可见）。
- `current_account_id=null`（当前无 active）→ 直接切换，无需旧账号提示。
- 该端点只读，不改变任何状态；前端在弹窗打开前调用。

**前端提示规则**（用户决策 5：允许 + 强提示，不阻断）：

1. `active_instances.length > 0`：阻断式确认——“有 N 个策略实例正在运行。切换将先停止实例并取消待执行信号，之后需在新账号手动启动。”按钮“停止并切换”/取消；确认后调用 `activate({stop_instances:true})`。
2. 无活动实例但 `current_positions_count>0 || current_orders_count>0`：强提示——“旧账号仍有 X 个持仓 / Y 个挂单，不会迁移到新账号；切换后系统不再实时管理旧账号挂单，需切回旧账号自行处理。”按钮“仍要切换”/取消。
3. 两者都有：合并为两段提示，一个确认框。
4. 数据不可用：显示“无法确认旧账号持仓/挂单，请自行核对”，仍允许切换。
5. 切换成功：`reset` → `load` → dispatch `trade-account-changed`；策略页刷新实例状态；toast 提示“已切换；已停止 N 个实例，请在新账号手动启动”。

**非目标/明确边界**：不自动撤旧账号挂单、不迁移持仓、不阻断切换（用户已定）、不新增跨账号聚合视图。

### 2B.7 UI / API 影响

| 层 | 位置 | 改动 |
|---|---|---|
| migration | `backend/migrations/versions/<rev>_strategy_instance_account_binding.py` | 新列/FK/CHECK/索引；不回填 account_id |
| 模型 | `infrastructure/persistence/models.py` | `StrategyInstance` 增加 `account_id/execution_environment/bound_at`；`mode` 标注 legacy |
| 领域 | `trading/domain/model/strategy.py` | `InstanceMode` 删除 SHADOW/PAUSED，新增 BACKTEST |
| 服务 | `application/strategy_service.py` | `create_instance` 去 mode；`start_instance` 绑定+无账号拒绝+配额；`list_permission_revoked_owners`/`stop_instances_by_owner` 改账号环境 |
| 配额 | `application/quota_service.py` | `ensure_instance_create` 去 mode；新增 `ensure_instance_start` |
| 出口 | `processes/trade_gateway.py` | 策略分支按账号环境 + 绑定一致性；手动分支不动 |
| 巡检 | `processes/strategy_core.py` | `resolve_runtime_account` 读实例绑定；`ensure_runtime_account` 保留；沙箱 mode=execution_environment |
| 切换 | `application/account_service.py`、`router/accounts.py` | `activate(stop_instances)` 事务、409、preflight、审计、广播 |
| PENDING | `application/pending_signal_service.py` | `_inactive_reason` 按账号环境；取消原因文案去掉 SHADOW |
| 回测 | `application/backtest_service.py`、`application/strategy_backtest.py`、`infrastructure/backtest/engine.py` | 统一 BACKTEST（见 2C） |
| 前端 API | `frontend/src/api/strategies.ts`、`accounts.ts` | 删除 `mode`；新增 `account_id/execution_environment`；新增 preflight/activate body |
| 前端页面 | `StrategiesView.vue`、`AccountSwitcher.vue`、`AccountsView.vue` | 删模式选择/标签；显示绑定账号与环境；无账号提示；切换预检/强提示 |
| 用户文案 | `UsersView.vue` | “LIVE 实例”改为“绑定实盘账号的实例” |

### 2B.8 失败路径（fail-closed 优先）

| 步骤 | 失败 | 行为 |
|---|---|---|
| 创建实例 | 无 active 账号 | 允许创建 STOPPED；不绑定、不占实盘配额 |
| 启动 | 无 active 账号 | 4xx；实例保持 STOPPED；审计 `strategy.start_rejected`；不写 STARTING |
| 启动 | 账号环境读取失败/未知 | 按 LIVE；`live_enabled=false` 拒绝；`true` 放行并记录 `UNKNOWN_AS_LIVE` |
| 启动 | 实盘配额超限 | 拒绝；实例保持 STOPPED；文案含配额项 |
| 启动 | 并发切换 active | `web_users` 行锁串行；绑定以 start 事务读到的 active 为准 |
| supervisor | 实例无绑定账号 | STOPPED + `NoActiveAccountError` 日志/审计；不启动沙箱 |
| supervisor | active 与绑定不一致 | STOPPED + P0 RiskEvent + 取消 PENDING（现有） |
| 出口 | 订单 account_id 为空/与实例绑定不一致/账号 owner 不一致 | 拒绝、不下柜台、ERROR 回执、risk/audit；不写订单占位 |
| 出口 | DB 不可用/列缺失 | 拒绝报单 + 告警；不得回退到放行 |
| activate 默认 | 有活动实例 | 409；不改 active；不取消 PENDING |
| activate 受控 | 停实例/PENDING 取消失败 | 整批回滚；实例继续运行；返回错误 |
| activate 受控 | 切 active 失败 | 整批回滚；不出现半切换 |
| activate 提交后 | 旧账号 PENDING 取消失败 | 切换结果保留；30s 巡检兜底；ERROR 日志 |
| activate 提交后 | 广播失败 | 切换结果保留；gateway 5s 巡检兜底；回执 warning |
| 删除账号 | 账号被删除（FK SET NULL） | 实例 `account_id` 变 NULL；运行实例由 5s 校验停止；审计 `strategy.instance.account_cleared`（应用层删除前写） |
| migration | upgrade 失败 | 部署中止；不得以缺列状态启动新代码 |
| 回测 | 无账号 | 不受影响；BACKTEST 不读账号 |

### 2B.9 兼容 / 迁移 / 回滚

- **API 兼容**：`activate` 新增可选 body；旧客户端无 body → `stop_instances=false`，有活动实例时从“直接切换”变为 409（安全方向）；无活动实例行为不变。
- **旧前端**：仍可能提交 `mode`；后端忽略，实例按新语义创建（mode 写 SIM legacy），启动时绑定账号。旧前端实例卡显示 `mode`（SIM/历史值）但不影响运行；8d 前端上线后删除展示。
- **历史实例**：`account_id=NULL`；首次启动绑定当前 active；历史成交/持仓按新绑定账号过滤，旧账号数据留在旧账号。历史 SHADOW 行由 2C 迁移为 `SIM` legacy，不再影子运行。
- **部署顺序**：先完成 A1-7a（environment 列）→ 8a + 8b **同一次镜像发布**（两次 migration 按序执行）→ 停全部实例 → 重启。**8a 不建议单独上生产**：8a 把新实例 `mode` 置为 SIM legacy 但尚未绑定账号，`start_instance` 仍按 `mode!=LIVE` 放行，会让实盘账号实例在 8b 前绕过 `live_enabled`（D-87-11 缺口放大）。若必须分两次发布，8a 窗口内必须停实例且不开放实盘账号启动。发布单要求先停实例，避免迁移/重启窗口内旧实例继续报单。
- **回滚**：8b 回滚保留 `account_id/execution_environment/bound_at` 列（旧代码忽略）；8a 回滚需把 `mode` 恢复为旧值（历史 SHADOW 已被迁移为 SIM，无法自动还原，发布说明记录）。回滚后旧代码按 `mode` 判定，新实例为 SIM legacy，可能导致实盘账号实例绕过 `live_enabled`（§2A D-87-11 缺口），必须在回滚窗口内关闭实盘账号或停止实例。
- **与 F-82 关系**：不改 PENDING 创建/执行/跳空/幂等键；停止/切换取消 PENDING 是既有语义（INV-82-12/15），本批只改触发面与账号环境判定。A1-82-21 回归必须保持。

### 2B.10 验收矩阵

> 命令统一走 `bash scripts/agent/test.sh ...`；实现后新增测试文件需同步 `scripts/agent/regression-r1.txt`。

| 编号 | 验收项 | 执行方式 | 判定 |
|---|---|---|---|
| A1-B16-01 | schema/migration | `bash scripts/agent/test.sh pytest backend/tests/persistence/test_models.py -k strategy_instance_account`（新增）；`alembic upgrade head` 后 `\d+ strategy_instances` | 三列存在；FK `ON DELETE SET NULL`；CHECK 仅 SIM/LIVE；`mode` 默认 SIM；索引存在 |
| A1-B16-02 | 归属隔离回归 | `bash scripts/agent/test.sh pytest backend/tests -k "owner or access"` | 普通用户越权读写返回拒绝；admin 筛选正常 |
| A1-B16-03 | 回测无账号 | 无 active 账号用户 `POST /api/backtest/jobs` → 轮询至 SUCCEEDED；`bash scripts/agent/test.sh pytest backend/tests/application/test_backtest_service.py` | 回测成功；不读账号；BacktestBroker 路径不变 |
| A1-B16-04 | 无账号启动拒绝 | 无 active 账号：`POST /api/strategies/instances/{id}/start` | 4xx；detail 含“请先创建并激活交易账号”；DB `status='STOPPED'`；无 STARTING。另验证 D-16-3=A：无账号时创建实例成功且为 STOPPED |
| A1-B16-05 | 启动绑定账号 | 有 active 账号 A 启动；查 DB 与订单 | `account_id=A`、`execution_environment` 正确；策略订单 `account_id=A`；A 为 SIM 时不要求 `live_enabled` |
| A1-B16-06 | LIVE 权限 | 绑定 LIVE 账号且 `live_enabled=false` 启动 | 4xx“实盘权限已关闭”；实例 STOPPED；无柜台调用 |
| A1-B16-07 | 受控切换默认拒绝 | 实例 RUNNING 时 `POST /api/accounts/B/activate`（无 body） | 409；active 仍 A；实例仍 RUNNING；PENDING 未取消 |
| A1-B16-08 | 受控切换成功 | `POST /api/accounts/B/activate` body `{"stop_instances":true}` | active=B；实例 STOPPED；`stopped_instance_ids` 含该实例；审计含 account.switch/strategy.stop |
| A1-B16-09 | 停止取消 PENDING | 制造 PENDING 后 stop（或受控切换）；SQL `SELECT status FROM strategy_pending_signals WHERE instance_id=...` | 无 PENDING/EXECUTING；全部 CANCELLED；重启不恢复（A1-82-21 回归） |
| A1-B16-10 | 跨账号出口拒绝 | 构造 `command.account_id` 与实例绑定不一致/为空，直接调 gateway | executor 0 次；`risk_events.rule='PERMISSION_REVOKED'`；ERROR 回执；无订单占位 |
| A1-B16-11 | 旧账号数据 | A 有持仓/挂单 → 切 B → 查 `/api/trading/positions?account_id=A/B`、`/orders?account_id=A/B` | B 页面不显示 A 数据；切回 A 可见；A 数据未被迁移/撤销 |
| A1-B16-12 | 切换提示 | E2E：有活动实例/旧账号持仓两种场景 | 弹窗文案含“先停止”“旧账号仍有持仓/挂单，不会迁移”；确认后走对应 API；取消不改 active |
| A1-B16-13 | 巡检/权限撤销按环境 | 关闭 `live_enabled`，活动实例分别绑定 SIM/LIVE 账号；`list_permission_revoked_owners` + supervisor | 只停 LIVE 绑定实例；SIM 保持；无绑定按 LIVE fail-closed |
| A1-B16-14 | 审计完整性 | SQL 查 `audit_log`/`risk_events` | 绑定/重绑/切换/拒绝/PENDING 取消均有记录；含 instance/account/old/new/environment/actor |
| A1-B16-15 | 术语中文化 | E2E + 截图；`grep -rn "PENDING" frontend/src`（代码状态值可保留）；策略/信号/回测页面逐屏检查 | 策略/信号页面无用户可见 `PENDING`，统一“待执行信号”；回测任务按 **D-16-2=A（已确认）** 显示“排队中”；不出现 SHADOW 入口 |
| A1-B16-16 | 回归 | `bash scripts/agent/test.sh r1`；合并门禁 `r0` 一次 | 0 failed/0 error；新增测试已在 R1 |
| A1-B16-17 | 真实链路（可延后） | 仿真账号（318/331 或测试库）启动实例 → 下单 → 切 B → 新账号启动 | 订单归属正确；旧账号持仓留存；非交易时段记 `BLOCKED(时段)`，不判失败 |

### 2B.11 本项非目标

- 不做多 active 并行、账号间持仓/挂单/资金迁移、跨账号资金划转。
- 不自动撤旧账号在途挂单；不自动重启切换后的实例（用户手动）。
- 不改回测归属/创建/执行/报告链路；不要求回测账号；不删除 BacktestBroker。
- 不改 PENDING 创建/执行/跳空/合并/过期语义（§8.1）。
- 不改手动单 `live_enabled` 语义（§8.3，由 A1-7b 负责）。
- 不把账号环境用于手动单出口（同批不同文件，避免双改）。
- 不新增绑定历史表；历史靠 `audit_log`。
- 不做跨账号策略 `state` 迁移/重置（见风险 R-16-6，另立决策）。

### 2B.12 风险

1. **B-014 未落地**（高）：`environment` 列不存在时 8b 无法判定环境；必须等 A1-7a。若强行先做，只能按 UNKNOWN→LIVE fail-closed，会误拒 SIM 账号。
2. **legacy `mode` 双语义**（中）：实现者可能顺手用 `mode` 判定；代码评审 + `grep` + 测试（历史 SHADOW→SIM）必须覆盖。
3. **受控切换事务跨服务**（中）：`cancel_pending_for_instance` 当前独立 session；并入事务需重构，否则退化为“先停后切”。退化方案仍有 5s 运行期兜底，但用户体验略差。
4. **切换后旧账号挂单失管**（中）：gateway 热切换只保留新 active 会话，A 的挂单仍在柜台但系统不再实时管理/撤单；必须在强提示中写明“切回 A 处理”。
5. **持仓提示数据延迟/不可用**（中）：柜台快照 60s 刷新、Redis 可能过期；提示可能滞后。设计明确“提示不阻断、以柜台为准”。
6. **跨账号 `state` 沿用**（中，已定）：实例 `state` 不按账号隔离，切换后新账号启动会沿用旧策略状态；可能影响策略内部判断。**D-16-6=A 已确认**：保留 `state` 并在实例 `last_error`/UI 提示，由策略 `on_start` 自检；**账号相关持仓/权益/PENDING 不沿用**——持仓与权益按新账号柜台快照重算，PENDING 在停止/切换时取消，不迁移旧账号数据（INV-16-10）。
7. **历史 SHADOW 实例语义变化**（中）：迁移为 SIM 后不再影子运行；用户可能误以为仍只记录。发布说明 + UI 标记“历史实例需绑定账号”。
8. **管理员代操作**（低）：admin 可为他人启动实例，绑定的是实例 owner 的 active，不是 admin 自己的；需在 UI/审计中明确。
9. **回滚窗口**（中）：8a 回滚后新实例 `mode=SIM` legacy，实盘账号实例可能绕过 `live_enabled`；回滚发布单必须要求停实例/关闭实盘。
10. **E2E 恢复 active**（低）：`accounts.spec.ts` 清理时用 `activate` 恢复原账号；若测试期间留下活动实例，新默认 409 会让清理失败。E2E 必须先停实例或显式 `stop_instances=true`。

### 2B.13 决策记录（2026-11-08 用户确认；本表已闭环，无开放项）

| 编号 | 问题 | 选项 | 结论（2026-11-08） |
|---|---|---|---|
| D-16-1 | 历史 SHADOW 实例如何处理？ | A. migration 改为 `SIM` legacy，可绑定账号启动（行为变为普通实例）<br>B. 保留 SHADOW 标记，禁止启动，要求重建<br>C. 删除历史 SHADOW 实例 | **A 已确认**；生产当前 0 个 SHADOW 实例；发布说明写明“不再影子运行”。**解锁 A1-8a 开工。** |
| D-16-2 | 回测任务状态 `PENDING` 的用户文案？ | A. 改为“排队中”（与策略“待执行信号”区分）<br>B. 保留 PENDING | **A 已确认**；**解锁 A1-8d 文案验收**（A1-B16-15） |
| D-16-3 | 无 active 账号时是否允许创建实例？ | A. 允许创建 STOPPED，启动时拒绝<br>B. 创建时直接拒绝 | **A 已确认**：创建接口不查账号，允许建 STOPPED；启动时同步拒绝（与 A1-B16-04 一致）；回测不受影响 |
| D-16-4 | 管理员启动他人实例绑定谁的账号？ | A. 实例 owner 的 active（现状 `resolve_runtime_account` 口径）<br>B. 管理员自己的 active | **A 已确认（技术默认）**；保持归属隔离，admin 不能代绑 |
| D-16-5 | 切换预检用新端点还是复用 positions/orders？ | A. 新增只读 `switch-preflight`（统一数据源/权限）<br>B. 前端拼现有接口 | **A 已确认（技术默认）**；避免权限/口径分叉 |
| D-16-6 | 跨账号重启是否重置策略 `state`？ | A. 保留并提示（默认）<br>B. 自动重置（需用户确认）<br>C. 按账号隔离 state（大改） | **A 已确认**：策略 `state` 保留并在 `last_error`/UI 提示；**账号相关的持仓/权益/PENDING 不沿用**——按新账号重算或取消，不迁移 |
| D-16-7 | 旧账号挂单在切换后不再实时管理，是否需要“强制先撤单”选项？ | A. 仅强提示（用户已定允许切换）<br>B. 提供“先撤单再切换”按钮（需撤单 API/柜台） | **A 已确认（用户决策 5）**；允许切换 + 强提示；B 属独立功能，不在本批 |
| D-16-8 | `max_live_instances` 语义调整为“绑定 LIVE 账号的活动实例数”？ | A. 是（创建不校验，启动校验）<br>B. 保持创建时校验 | **A 已确认**；创建时无账号，无法判定；启动时按 `execution_environment=LIVE` 计数 |
| D-16-9 | 删除 active 账号是否也要求先停实例（与切换一致）？ | A. 要求（避免 FK SET NULL 后实例无绑定）<br>B. 保持现状（运行期 5s 停） | **A 已确认**；与受控切换一致，降低半状态 |

> 批次解锁：D-16-1=A 解除 A1-8a 唯一决策阻塞；D-16-2=A 解除 A1-8d 文案阻塞；D-16-3=A 明确 A1-8b「创建允许、启动拒绝」口径；D-16-8/9 不改变既有批次范围。

---

## 2C. SHADOW 移除与内部回测模式 BACKTEST（B-015）

> 对应 `inventory.md §8.6` 7 与 `backlog.md` B-015。
> 本节只做“模式语义收敛与旧链路删除”，不改回测归属/流程、不要求回测账号、不删除 BacktestBroker。
> 与 2B 同批设计、分批实施：**2C 先行（Wave A1-8a）**，2B 绑定/权限（Wave A1-8b）依赖 2C 的枚举与回测模式。

### 2C.1 背景与目标（一句话）

删除用户可见的 SHADOW 入口、`ShadowEngine`/`run_shadow` 调试链路与 SHADOW 枚举，把回测内部模式统一为 `BACKTEST`，保留 `BacktestBroker`，使用户实例只剩“按账号环境决定的 SIM/LIVE”两种执行语义。

### 2C.2 不变量

- **INV-15-1（无 SHADOW 生产引用）** 后端生产代码不得再出现 `SHADOW` 字符串用于运行/权限/默认值；仅允许历史 migration 注释与回填 SQL。
- **INV-15-2（用户无模式选择）** 创建实例请求、前端表单、实例展示不再出现 SHADOW/SIM/LIVE 选择；SIM/LIVE 由账号环境推导。
- **INV-15-3（BACKTEST 内部）** BACKTEST 只用于回测 runtime/进程内；不写入 `strategy_instances.mode`，不接受用户实例启动参数。
- **INV-15-4（回测不变）** 回测归属、创建、执行、报告、`BacktestBroker` 均不变；回测不要求账号。
- **INV-15-5（历史可追溯）** 历史实例的 `mode` 原值在 migration 中显式处理/记录，不静默丢弃；SHADOW 迁移为 `SIM` legacy 并在发布说明写明行为变化。
- **INV-15-6（删除彻底）** 被替换的类、CLI、测试、import、前端选项同批删除；禁止新旧并行或注释保留（改造纪律）。

### 2C.3 删除清单（精确到文件/符号）

| 层 | 位置 | 删除/修改 |
|---|---|---|
| 引擎 | `backend/src/futures_trading/trading/application/shadow.py` | 删除整个文件（`ShadowConfig`、`ShadowEngine`） |
| 进程 | `processes/strategy_core.py` | 删除 `from ...shadow import ShadowConfig, ShadowEngine`；删除 `run_shadow`、模块级 `_consume_fills`、`_fill_payload_to_order`/`_FillOrder`（仅调试链路使用）；删除 CLI `--mode` 参数与 `args.mode` 调用；`shadow = mode.upper()=="SHADOW"` 及 `if not shadow` 分支统一改为 `external_fills = mode in ("SIM","LIVE")`；所有 `payload.get("mode","SHADOW")` 默认值改为必填/`execution_environment`（缺失即报错，不默认 SHADOW）；**保留** class 内 `_consume_fills(sandbox, instance_id, bus)`（生产成交回报） |
| 枚举 | `trading/domain/model/strategy.py` | `InstanceMode` 删除 `SHADOW`、`PAUSED`；新增 `BACKTEST` |
| 模型 | `infrastructure/persistence/models.py` | `mode` 默认 `SHADOW`→`SIM`；注释 `NULL 表示 SHADOW`→`NULL 表示历史/未绑定`；`mode` 标注 legacy |
| 服务 | `application/strategy_service.py` | 删除 `VALID_MODES`；`create_instance` 删除 `mode/live_enabled` 参数与校验；`_instance_brief` 保留 `mode` 字段（legacy）并新增绑定字段 |
| 配额 | `application/quota_service.py` | `ensure_instance_create` 删除 `mode/live_enabled` 分支（实盘配额移到启动，见 2B.4） |
| 运行时 | `application/strategy_runtime.py` | `external_fills = mode in (SIM, LIVE)`；删除 SHADOW 分支/注释；`roll_position` 注释改为“仅 BACKTEST” |
| 回测 | `application/backtest_service.py` | `mode="SHADOW"`→`"BACKTEST"` |
| 回测 | `application/strategy_backtest.py` | `mode="SHADOW"`→`"BACKTEST"`；错误文案“要求 SHADOW runtime”→“要求 BACKTEST runtime” |
| 回测 | `infrastructure/backtest/engine.py` | `mode=InstanceMode.SIM`→`InstanceMode.BACKTEST`（旧单实例回测引擎） |
| worker | `processes/strategy_worker.py` | `mode=str(init.get("mode","SHADOW"))`→显式读取 `execution_environment`，缺省即报错（不默认 SHADOW） |
| PENDING | `application/pending_signal_service.py` | `CANCEL_ACCOUNT_MISSING` 文案去掉“非 SHADOW”；注释/分支改“未绑定账号”；`_inactive_reason` 改账号环境（8b） |
| 脚本 | `backend/scripts/oneoff/soak_m4f2.py` | 不再创建 SHADOW；改为绑定仿真账号的实例（B-004 同步） |
| 测试 | `backend/tests/application/test_shadow.py` | 删除；删除前核对 `test_strategy_runtime.py`/`test_strategy_backtest.py` 覆盖，缺的用例迁移 |
| 测试 | 其余 `grep -rn "SHADOW" backend/tests` | 逐条改为 BACKTEST/账号环境；历史 migration 注释除外 |
| 前端 | `frontend/src/views/StrategiesView.vue` | 删除 `modeOptions`、`instanceForm.mode`、`modeLabel`、模式标签；改为展示绑定账号/环境；无账号提示（8d） |
| 前端 | `frontend/src/api/strategies.ts` | 删除 `StrategyInstancePayload.mode`；`StrategyInstance` 增加 `account_id/execution_environment`（8d） |
| 前端 | `frontend/src/views/UsersView.vue` | “LIVE 实例”文案改“绑定实盘账号的实例”（8d） |

**保留**：`BacktestBroker`、`MultiPeriodBacktestEngine`、`backtest_runs` 表、回测 API/worker、`strategy_core --from-db` supervisor 链路、class 内成交消费。

### 2C.4 BACKTEST 执行语义

- `StrategyRuntime(mode="BACKTEST")`：`external_fills=False`，使用 `BacktestBroker`；`MultiPeriodBacktestEngine` 校验 `runtime.external_fills is False`（或显式 `mode is BACKTEST`），不再提 SHADOW。
- `BacktestEngine`（旧单实例）：`StrategyInstance.mode=InstanceMode.BACKTEST`；只用于回测，不涉及权限/账号。
- 用户实例：`mode` 只可能是 `SIM`/`LIVE`（由 `execution_environment` 传入）；`start_instance` 不接受 BACKTEST；DB `strategy_instances.mode` 不写 BACKTEST（legacy 占位 `SIM`）。
- 回测服务不读 `trade_accounts`、不调用 `AccountService`；无账号用户可正常创建/轮询/取报告。
- 术语：回测任务状态 `PENDING` 的用户文案按 **D-16-2=A 已确认**显示“排队中”，与策略 PENDING“待执行信号”区分。

### 2C.5 数据迁移（SHADOW → legacy）

**migration（B-015，先于 B-016 migration）**：

1. `ALTER TABLE strategy_instances ALTER COLUMN mode SET DEFAULT 'SIM'`。
2. 回填：`UPDATE strategy_instances SET mode='SIM' WHERE upper(mode)='SHADOW'`；`PAUSED` 若存在同改 `SIM`。
3. 历史 `SIM/LIVE` 保持原值（legacy 审计）；不按 active 账号回填 `account_id`。
4. 回填行数与分布写入发布说明；必要时写 `audit_log(action='strategy.legacy_mode_migrated', detail={counts})`（migration 内可用 SQL insert）。
5. 部署顺序：**先 migration 后新镜像**；否则旧代码读到 `SIM` 仍可运行（`InstanceMode.SIM` 合法），新代码读到 `SHADOW` 会 ValueError。**8a 与 8b 必须同一次镜像发布到生产**；8a 单独上线会让“mode=SIM legacy 但未绑定账号”的实例绕过 `live_enabled`，只在停实例/关闭实盘的维护窗口内允许。
6. `downgrade`：无法区分“原 SHADOW”与“原 SIM”，不自动还原；保留 `SIM` 并写发布说明。若必须还原，按备份/审计人工处理。

**行为变化（必须写发布说明）**：

- 历史 SHADOW 实例不再“只记录不下单”；首次启动时绑定当前 active 账号，按账号环境执行（SIM/LIVE）。
- 历史 SHADOW 实例若无 active 账号 → 启动被拒绝，需先创建/激活账号。
- 旧前端提交 `mode` 被忽略；实例创建不绑定账号，启动时才绑定。

### 2C.6 失败路径

| 步骤 | 失败 | 行为 |
|---|---|---|
| migration 前旧代码 | 读到 `SHADOW` 行 | 旧代码可运行（SIM 合法值）；新代码不得在 migration 前上线 |
| migration 后新代码 | 仍有 `SHADOW` 行（回填遗漏） | `InstanceMode('SHADOW')` ValueError → 实例启动失败；migration 必须覆盖全表并验收计数 |
| 回测 runtime | 漏改仍传 SHADOW | ValueError；回测任务 FAILED；测试必须覆盖 `mode=BACKTEST` |
| 沙箱 worker | 未传 `mode` | 显式报错，不默认 SHADOW；实例 RECOVERING/FAILED，写日志 |
| 旧前端 | 提交 `mode` | 忽略；创建成功；不 422（兼容） |
| 旧 CLI | 使用 `--mode` | argparse 未知参数报错；帮助文本删除该选项；发布说明告知 |
| soak 脚本 | 仍创建 SHADOW | 8a 后 ValueError；同批改为绑定仿真账号 |
| 前端 | 仍展示 SHADOW 选项 | 8d 验收 grep/E2E 失败；不得上线 |

### 2C.7 验收矩阵

| 编号 | 验收项 | 执行方式 | 判定 |
|---|---|---|---|
| A1-B15-01 | 枚举收敛 | `grep -rn "SHADOW\|PAUSED" backend/src --include=*.py`（排除 migrations 注释）；单测 `InstanceMode` 值 | 生产代码无 SHADOW/PAUSED；枚举含 SIM/LIVE/BACKTEST |
| A1-B15-02 | 历史回填 | `SELECT mode, count(*) FROM strategy_instances GROUP BY mode;` | 无 SHADOW/PAUSED；迁移计数与发布说明一致 |
| A1-B15-03 | 删除调试链路 | `grep -rn "run_shadow\|ShadowEngine\|ShadowConfig" backend/src backend/scripts` | 无生产引用；`shadow.py` 不存在；CLI 无 `--mode` |
| A1-B15-04 | BACKTEST 回测 | `bash scripts/agent/test.sh pytest backend/tests/application/test_backtest_service.py backend/tests/application/test_strategy_backtest.py backend/tests/application/test_strategy_runtime.py` | 全通过；回测不读账号；BacktestBroker 路径不变 |
| A1-B15-05 | 用户实例不可 BACKTEST | `POST /api/strategies/.../instances` 带 `mode=BACKTEST` / start | 被忽略或拒绝；DB `mode` 为 SIM legacy；运行环境只 SIM/LIVE |
| A1-B15-06 | 前端无 SHADOW | `grep -rn "SHADOW" frontend/src`；`npx vue-tsc -b`；E2E 策略页 | 选项/表单/展示无 SHADOW；类型检查 0；E2E 无模式选择 |
| A1-B15-07 | 旧客户端兼容 | 直接 `POST` 带 `mode=SHADOW` 创建实例 | 请求成功（字段忽略）；实例可启动（有账号时） |
| A1-B15-08 | soak 脚本 | `grep -n "SHADOW" backend/scripts/oneoff/soak_m4f2.py`；B-004 时跑 | 无 SHADOW；绑定仿真账号；B-004 未跑记 TODO，不判本批失败 |
| A1-B15-09 | 回归 | `bash scripts/agent/test.sh r1`；合并门禁 `r0` 一次 | 0 failed/0 error；新增/修改测试入 R1 |
| A1-B15-10 | 文档/发布说明 | 发布单检查 | 写明历史 SHADOW 行为变化、回滚限制、旧 CLI 移除 |

### 2C.8 本项非目标

- 不删除 `BacktestBroker`、`MultiPeriodBacktestEngine`、`backtest_runs`、回测 API/worker。
- 不改回测归属/创建/执行/报告，不要求回测账号。
- 不删除旧单实例 `BacktestEngine`（只改 mode=BACKTEST）。
- 不删除 `strategy_core --from-db` supervisor 链路。
- 不改 PENDING 语义、不改手动单权限。
- 不追求“调试 CLI 替代品”（D-15-1=A 已确认）；需要调试另立设计。

### 2C.9 决策记录（2026-11-08 用户确认；本表已闭环）

| 编号 | 问题 | 选项 | 结论（2026-11-08） |
|---|---|---|---|
| D-15-1 | 删除 `run_shadow` 后是否保留只读调试 CLI？ | A. 不保留（避免影子语义复活）<br>B. 保留 BACKTEST+本地行情的调试入口 | **A 已确认**；不保留调试 CLI，调试用 supervisor/日志/回测 |
| D-15-2 | 旧单实例 `BacktestEngine` 是否本批删除？ | A. 保留并标 BACKTEST<br>B. 删除（需确认无调用） | **A 已确认**；保留并标注 BACKTEST，控制范围，删除另立 |
| D-16-1 | 历史 SHADOW 实例处理 | 见 2B.13 | **A 已确认（迁 SIM legacy）** |
| D-16-2 | 回测任务 PENDING 文案 | 见 2B.13 | **A 已确认（排队中）** |

### 2C.10 风险

1. **回填遗漏**（中）：任何残留 SHADOW 行都会让新代码启动失败；migration 必须全表回填 + 计数验收。
2. **历史语义变化**（中）：SHADOW→SIM 后不再只记录；用户可能误操作真实下单。发布说明 + UI 标记 + 首启确认（可选）必须到位。
3. **旧 CLI/脚本断裂**（低）：`--mode`、soak 脚本需同批修改；否则运维脚本失败。
4. **回测模式混用**（中）：BACKTEST 只允许内部；若误写 DB 或用户实例，枚举/服务校验必须拒绝。
5. **删除测试导致覆盖下降**（中）：删除 `test_shadow.py` 前核对 runtime/backtest 测试覆盖，缺口用例迁移，不得裸删。
6. **回滚不可逆**（中）：SHADOW→SIM 无法自动还原；回滚发布单必须说明并保留备份/审计。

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
| **Wave A1-7a** | F-87 补遗·账号环境数据模型与入口（`trade_accounts.environment` migration/回填 + model + `AccountIn/Patch/_to_view` + 账号页环境选择/标签/broker 警告 + 环境审计；**不改变报单权限行为**） | 无 | INV-87-12/15/18（仅视图/审计，broker 不参与判定） | A1-87-10/11/21 | migration + 代码 diff + 单测 + UI 证据 |
| **Wave A1-7b** | F-87 补遗·手动单出口按显式 environment（`trade_gateway._order_permission_denied` 手动分支 + 原因码/detail + `manual_order` 审计补环境字段 + broker 仅警告 + 测试） | A1-7a | INV-87-8..11/14/16/17/18 | A1-87-12..20/22/23/25；B-011 手动单部分 A1-87-24 | 代码 diff + 单测 + 运行证据 |
| **Wave A1-7c（已取消，不派发）** | 原条件批“把 effective environment 用于策略单/PENDING/停实例联动”；**已由 B-016（Wave A1-8b/8c）接管**，本行仅保留历史索引 | —（由 A1-8b/8c 替代） | 见 INV-16 | 见 A1-B16 | 见 A1-8b/8c |
| **Wave A1-8a（B-015）** | SHADOW 移除 + 内部 BACKTEST：`InstanceMode` 收敛、`mode` 默认/历史回填、删除 `ShadowEngine`/`run_shadow`/调试 CLI、回测 runtime 改 BACKTEST、soak 脚本同步。**决策已闭环：D-15-1/2=A、D-16-1=A** | 无（可与 A1-7a 并行；与 A1-6 改 `strategy_runtime` 串行） | INV-15-1..6 | A1-B15-01..10 | migration + 代码 diff（含删除清单）+ 单测 + 发布说明 |
| **Wave A1-8b（B-016 前半）** | 实例绑定与权限：`account_id/execution_environment/bound_at` migration/model；`start_instance` 唯一绑定点/无账号拒绝/实盘配额；supervisor 读绑定；`trade_gateway` 策略分支按账号环境 + 绑定一致性；巡检/PENDING 按账号环境 | A1-8a + **A1-7a（environment 列）**；与 A1-7b 串行改 `trade_gateway.py`（建议 7b 先落地） | INV-16-1..7,11,13,14 | A1-B16-01..06,10,13,14 | migration + 代码 diff + 单测 + 审计证据 |
| **Wave A1-8c（B-016 中段）** | 受控切换：`activate(stop_instances)` 单事务、默认 409、取消 PENDING、旧账号 PENDING 兜底、广播、`switch-preflight` API、前端切换弹窗/强提示 | A1-8b；与 A1-6b/6c 改 `pending_signal_service` 串行（6c 后） | INV-16-8..10,13,14 | A1-B16-07..09,11,12 | 代码 diff + 单测 + E2E + DB 断言 |
| **Wave A1-8d（B-016 后半）** | UI/术语收尾：删除前端模式选择/标签/SHADOW、展示绑定账号与环境、无账号提示、PENDING“待执行信号”、回测“排队中”（D-16-2=A 已确认）、grep/vue-tsc/E2E | A1-8c | INV-15-2、INV-16-12 | A1-B15-06,07；A1-B16-15,16；A1-B16-17 可延后 | 前端 diff + `vue-tsc` + E2E 截图 + grep 证据 |

**同批/串行约束**
- **决策解锁（2026-11-08）**：D-15-1/2=A、D-16-1/2/3=A 均已确认，A1-8a 无决策阻塞、A1-8d 文案确定；D-87-9=A（显式环境、broker 仅警告）不改变 A1-7a/7b 范围，仅删除强制白名单与 `PERMISSION_ACCOUNT_ENV_MISMATCH`。
- **A1-8a 先于 A1-8b**：8a 收敛枚举/回测模式，8b 才能用 `SIM/LIVE/BACKTEST` 与 `execution_environment`；8a 可独立上线（除删除调试链路外无用户可见行为变化）。
- **A1-8b 必须等 A1-7a**：账号环境列不存在时无法判定 SIM/LIVE；不得用 `broker_id`/前置临时推断替代 `effective_environment`。
- **A1-7b、A1-8b 都改 `trade_gateway.py`**：串行合并；建议 A1-7b（手动单分支）先落地，8b 在其后的文件形态上改策略分支，禁止按本页行号改。
- **A1-8b 与 A1-5 都改 `trade_gateway.py`/`strategy_core.py`**：串行；A1-5 的权限撤销/巡检先落地，8b 复用其锁序与审计模式。
- **A1-8c 与 A1-6b/6c 都改 `pending_signal_service.py`**：串行；6c 的取消/过期/巡检语义先落地，8c 只改“账号环境判定 + 受控切换取消”。
- **A1-8a 与 A1-6b 都改 `strategy_runtime.py`**：串行；6b 的 PENDING/external_fills 触发点先落地，8a 在其后改枚举。
- **A1-8d 依赖 8c 的 API 响应字段**；前端不得先上线读取不存在字段。
- **每批交付物**：代码 diff + 测试/证据 + 1 段“本批不变量如何被验证” + 回滚方式；删除清单批（8a）必须附 `grep` 证据。

**同批/串行约束（原有）**
- A1-7a 与 A1-7b **必须按序**：7a 只加列/入口，不改变权限行为；7b 才切换手动单判定。7a 可独立上线（无行为变化），7b 依赖 7a 的列与 `effective_environment` 唯一实现。
- A1-7b 与 A1-4/A1-5 都改 `trade_gateway.py`：**串行合并**；若 A1-4/A1-5 未落地，7b 必须基于其后的文件形态 rebase，禁止按本页行号改。
- **B-011 关闭前必须完成 A1-7b**；B-011 的其余 F-87 运行态项可先复验，但不得在 7b 前关闭整个 B-011。
- A1-7c 已取消：D-87-11 由 B-016/§2B 收敛（策略单按绑定账号环境），实施见 A1-8b/8c。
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

## 6. 需要用户/产品决策的开放问题（D-87/D-16/D-15 已闭环；剩余 D-82 系列）

| 编号 | 问题 | 选项 | 推荐 |
|---|---|---|---|
| D-82-1 | forming bar 是否允许驱动用户策略？ | A. 不允许（策略只在 final 决策）<br>B. 允许但需策略显式声明 `allow_forming` | **A**（资金安全优先；B 需新增策略配置与文档） |
| D-82-2 | 新消费端遇到缺 `final` 的 bar 怎么办？ | A. 视为非终态不决策（fail-closed，可能停摆直到发布端升级）<br>B. 视为终态（兼容旧发布端，可能继续重复） | **A + 启动/首帧自检告警**（要求 A1-2/3 同批，停摆风险由同批上线消除） |
| D-82-3 | 收盘末根 final 的发布时间上限 | 交易所收盘后 ≤30s / ≤60s / 由 K 线序列无更新判定 | **≤30s（已确认）**；只影响 PENDING 创建时机，不影响成交 |
| D-82-4 | 同一 `idempotency_key` 在订单 REJECTED 后是否允许复用重发？ | A. 禁止，必须换 `round_id`（fail-closed）<br>B. 允许 | **A**（B 会重新打开重复窗口） |
| D-87-1 | 禁用用户是否停止其 SHADOW 实例？ | A. 全部停止（含 SHADOW/SIM）<br>B. 只停非 SHADOW | **A**（账号被禁用后不应继续占用资源/产生信号） |
| D-87-2 | 关闭 `live_enabled` 是否影响 SIM 实例？ | A. 只停 LIVE（与 `start_instance` 现口径一致）<br>B. 连 SIM 一起停 | **A** |
| D-87-3 | 撤销权限时是否自动撤销在途挂单？ | A. 不自动撤（按正常对账/用户手动撤）<br>B. 自动撤单（需与保护单/OCO 交互设计） | **A**（B 属独立设计，风险高） |
| D-87-4 | `owner_id IS NULL` 的历史实例如何处理？ | A. 拒绝启动/报单（fail-closed）<br>B. 视为管理员实例放行<br>C. 数据清理归属 | **A**，并单列数据清理任务（不在本设计） |
| D-87-5 | 撤销与启动并发的锁粒度 | A. `web_users` 行锁（FOR SHARE/UPDATE）<br>B. 只靠出口校验兜底 | **A**（B 会留下「刚启动就被禁」的实例） |
| D-78-1 | 逻辑频道名是否作为永久对外契约（前端硬编码）？ | A. 是（前缀只影响部署）<br>B. 否（前端传物理名） | **A**（B 会让前端感知部署前缀） |
| D-78-2 | 白名单中的 `heartbeat:` 死条目是否本批删除？ | A. 删除（G-02 死代码纪律）<br>B. 保留 | **A**，若主控认为跨范围则记 NEXT-BATCH |
| D-82-8..12 | PENDING 同向合并 / 平仓是否豁免 gap / 无行情过期上限 / gap 拒绝后是否重试 / 品种级阈值落位 | 见 §1A.13 | 见 §1A.13（均给推荐；这些直接影响成交结果，需用户确认后 6b 才能开工） |
| D-87-6..12 | 手动单账号环境 / 318·331 分类 / 新账号默认 / SIM 信任规则 / 环境修改权限 / 策略单口径 / 同步拒绝 | 见 §2A.12 | **全部已确认（2026-11-08）**：D-87-6=B、D-87-7=A、D-87-8=A、**D-87-9=A（显式选择为准，broker 仅警告）**、D-87-10=A、D-87-11 已由 B-016 收敛、D-87-12=A |
| D-16-1..9 | 历史 SHADOW 实例处理 / 回测 PENDING 文案 / 无账号创建 / 管理员绑定 / 切换预检 / 跨账号 state / 旧账号挂单 / 实盘配额语义 / 删除 active 账号 | 见 §2B.13 | **全部已确认（2026-11-08）**：D-16-1/2/3/4/5/6/7/8/9 均 A；解除 A1-8a/8d 阻塞 |
| D-15-1..2 | 删除 `run_shadow` 后是否保留调试 CLI / 旧单实例回测引擎去留 | 见 §2C.9 | **A/A 已确认（2026-11-08）**：不保留调试 CLI；旧 `BacktestEngine` 保留并标 BACKTEST |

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
12. **B-016 依赖 B-014**（高）：`trade_accounts.environment` 未落地时无法判定 SIM/LIVE；A1-8b 不得以 `broker_id`/前置临时替代，必须等 A1-7a。若强行上线，只能全部按 LIVE fail-closed，会误拒仿真账号启动。
13. **legacy `mode` 双语义**（中）：`strategy_instances.mode` 保留但不再参与判定；实现者误读会重新引入“用户选择模式”。评审必须检查 `instance.mode` 读取点，8a 后只允许 legacy 展示/迁移脚本。
14. **受控切换事务边界**（中）：`cancel_pending_for_instance` 当前独立 session；并入 activate 事务需重构。若退化为“先停后切”，存在“实例已停、active 未切”的中间态；运行期 5s 校验只能兜底报单，不能兜底 UX。
15. **切换后旧账号挂单失管**（中）：gateway 热切换只保持新 active 会话，旧账号 A 的挂单仍在柜台但系统不再实时监控/撤单；强提示必须写明“切回 A 处理”，否则用户会误以为系统仍在管理。
16. **历史 SHADOW 语义变化**（中）：迁移为 SIM legacy 后不再只记录；若用户直接在实盘账号上启动历史影子实例，会产生真实报单。发布说明 + UI 标记 + 首启确认（可选）必须到位；回滚无法自动还原 SHADOW。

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

## 8. 决策记录（2026-11-07 起；2026-11-08 增补）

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
- D-87-6 **B 已确认**：手动单按账号环境区分（SIM 放行、LIVE 要求 `live_enabled`、disabled 全拒）；设计展开见 §2A（B-014）。
- **D-87-7..12 全部已确认（2026-11-08）**：D-87-7=A（318/331/TTS 20998 全 `SIM`）、D-87-8=A（新建账号默认 `UNKNOWN`，用户显式选择）、**D-87-9=A（显式选择为准；`broker_id=9999` 仅提示/警告，不作强制判定；原 B“必须 broker 白名单才 SIM”规则删除）**、D-87-10=A（owner+admin+审计）、D-87-11 已由 B-016 收敛（A1-7c 取消）、D-87-12=A（维持异步 ERROR）。设计展开见 §2A.12。**未知/缺失仍按 LIVE fail-closed；broker 不匹配不再降级/拒绝。**
- **D-16-0（用户 2026-11-08 已确认，`inventory.md §8.6`）**：策略/版本/回测归属系统用户；回测不要求账号、BacktestBroker 仅用于回测；实例不选 SHADOW/SIM/LIVE，启动绑定当前 active 账号、账号环境决定仿真/实盘；每用户单 active；受控切换（先停实例/取消 PENDING→切 active→新账号手动重启）；旧账号持仓/挂单留存并强提示；PENDING 用户文案“待执行信号”；SHADOW 用户入口删除、内部回测模式 BACKTEST。设计展开见 §2B（B-016）/§2C（B-015）。
- **D-16-1..9 全部已确认（2026-11-08）**：D-16-1=A（历史 SHADOW→SIM legacy；生产当前 0 实例）、D-16-2=A（回测 PENDING 文案“排队中”）、D-16-3=A（无 active 账号允许建 STOPPED、启动拒绝；回测不要求账号）、D-16-4=A（绑定实例 owner 的 active）、D-16-5=A（新增只读 `switch-preflight`）、D-16-6=A（策略 `state` 保留并提示；账号相关持仓/权益/PENDING 重置/不迁移）、D-16-7=A（允许切换+强提示）、D-16-8=A（配额移到启动）、D-16-9=A（删除 active 账号须先停实例）。设计展开见 §2B.13；**A1-8a/8d 决策阻塞解除**。
- **D-15-1..2 A/A 已确认（2026-11-08）**：删除 `run_shadow` 后不保留调试 CLI；旧单实例 `BacktestEngine` 保留并标 BACKTEST（见 §2C.9）。
