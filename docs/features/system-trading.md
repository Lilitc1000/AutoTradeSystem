# 交易链路系统行为基线
状态：技术处置 14/30 已归类，剩余 16 待处置/待复验

> 本文件由 test 角色从代码与运行态 OpenAPI 反向生成（2026-11-05），**描述现状，不描述愿望**。
> 生成阶段未执行任何下单、撤单、改配置或重启；清单中的写操作需用户授权后在仿真账号执行。
> 页面级 UX/展示条目已在 `docs/features/*.md` 中建立，本文件只覆盖没有独立页面入口的后端链路，不复述页面条目。

## 功能描述

### 覆盖范围

本基线覆盖以下**没有独立页面入口、但有明确预期行为**的交易链路：

1. 人工下单 API `POST /api/trading/orders`：契约、服务端校验、锁仓、平仓前柜台快照校验、审计、Redis `trade.order` 投递、trade_gateway 执行、状态回流。
2. 撤单 API `POST /api/trading/orders/{order_id}/cancel`：契约、202 受理、`trade.order.cancel`、trade_gateway 三件套撤单、`202 → CANCEL_REQUESTED → CANCELLED` 异步流转、审计。
3. 成交与持仓投影：FillWriter 落库、订单生命周期投影、本地 trades 投影、柜台持仓快照、今昨仓、双向持仓、来源标签。
4. 对账：`trade:reconcile:<account_id>` 状态、fail-closed 阻断范围、重启同步、查询异常处理。
5. 日切与结算：`DailyPnl`（21:00 交易日边界）、日终结算快照（15:05 后）、结算单导入/对账（JSON / CTP 文本 / CSV）。
6. 保护单引擎：服务端校验、触发、移动止损、OCO、超量截断、无持仓 `REJECTED`、状态机（无 `PAUSED`）、崩溃恢复。
7. 风控：锁仓检查、平仓前柜台查询、MARKET 追价、幂等键、fail-closed 语义。
8. 重启恢复：trade_gateway 重启/断线后的订单/成交/持仓补拉、保护单恢复、重启 `CANCELLED` 审计缺口。
9. 手续费：`commission_source` 现状与 `B-003 EXEMPT` 的限制。

### 数据来源与关键键

- **PostgreSQL**：`orders`、`trades`、`daily_pnl`、`settlements`、`protective_orders`、`audit_log`、`risk_events`。`positions` 表只是可重建快照，API 持仓从 `trades` 投影，不读该表。
- **Redis Pub/Sub**：`trade.order`（下单指令）、`trade.order.cancel`（撤单请求）、`trade.order.status`（执行/撤单结果）、`trade.fill`（成交回报）、`trade.account`（账号变更）。
- **Redis 快照键**：`{prefix}:trade:broker_positions:<account_id>`（TTL 180s）、`{prefix}:trade:reconcile:<account_id>`（TTL 120s）、`{prefix}:trade:reconcile:block:<account_id>`（TTL 120s）、`{prefix}:md:last:<symbol>`（TTL 600s）。本项目 `prefix=autotrade`。
- **CTP 柜台**：订单/成交/持仓三家查询（`ReqQryOrder`、`ReqQryTrade`、`ReqQryInvestorPosition`）、资金查询（`ReqQryTradingAccount`）、实时 `OnRtnOrder`/`OnRtnTrade`。
- **Parquet**：日线收盘用于 `DailyPnl` 的浮动盈亏估算（`backend/data/bars/`）。

### 与其他进程 / 页面的关系

- `trade_gateway` 是**唯一交易出口**：手动单与策略单都经 Redis `trade.order` 进入，不由 API 直连 CTP；保护单触发也由该进程执行。
- `api_dashboard` 的 lifespan 启动 `FillWriter`（`trade.fill → orders/trades`）与 `BarAccumulator`；`FillWriter` 停机期间 pub/sub 成交会丢，由 trade_gateway 重启同步补拉。
- `strategy_core` 每 60 秒调用日切，北京时间 21:00 后才写 `DailyPnl`；`maintenance` 每日 16:30 只做行情补缺、周期聚合、生命周期清理与数据校验，**不写 `DailyPnl`、不做交易结算**。
- 页面关系：`/market/:symbol` 下单面板与 `/dashboard` 行内平仓调用人工下单 API；`/protective-orders` 展示/管理保护单；`/settlements` 展示/导入结算单；`/accounts` 决定当前激活账号。页面自身的操作/展示条目见对应 `docs/features/*.md`，本文件不重复。

### 证据约定

- **鉴权**：系统用 httpOnly cookie 会话。凭据只引用 `.env` 的 `$ATS_ADMIN_USER` / `$ATS_ADMIN_PASS`，**禁止把值写入命令或文档**；若变量未配置，改用 `scripts/test/run_e2e.sh` 播种的临时账号，或请用户现场登录。
- **AUTH**：`curl -s -c /tmp/ats_cookies.txt -X POST http://127.0.0.1:8000/api/auth/login -H 'Content-Type: application/json' -d "{\"username\":\"$ATS_ADMIN_USER\",\"password\":\"$ATS_ADMIN_PASS\"}"`；后续请求带 `-b /tmp/ats_cookies.txt`；会话文件验收后删除。
- **R1**：`docs/agents/test.md` 定义的交易子集命令；条目中写作 `R1:<文件>::<测试名>`，只跑该项或所在文件，不重复跑全量。
- **SQL**：`docker exec -i devcontainer-db-1 psql -U autotrade -d autotrade -c "<SQL>"`（只读；不改账本）。
- **REDIS**：在 api_dashboard 容器内用 settings 的连接串读取，不打印凭据（下面命令可整体复制）：

```bash
docker exec -i devcontainer-api_dashboard-1 python3 - <<'PY'
import asyncio
import redis.asyncio as redis
from futures_trading.common.settings import settings

async def main():
    c = redis.from_url(settings.redis_url, decode_responses=True)
    key = f"{settings.redis_key_prefix}:trade:reconcile:318"
    print(await c.get(key))
    await c.aclose()

asyncio.run(main())
PY
```
- **API**：`curl -s -b /tmp/ats_cookies.txt 'http://127.0.0.1:8000/<path>'`；OpenAPI 真相源 `http://127.0.0.1:8000/openapi.json`。
- **LOG**：`docker logs --tail 200 devcontainer-trade_gateway-1`。
- **账号变量**：`$ACCOUNT_ID` 从 `GET /api/accounts` 的当前激活账号获取；文中 `318` 只是当前环境示例，不写死在命令里。
- **写操作边界**：本清单中的下单/撤单/保护单触发等写操作，必须由用户明确授权后在仿真账号执行；当前环境对账阻塞见第 30 条与已知限制 P1-1。
- **统一入口**：测试/日志/证据采集优先用 `bash scripts/agent/test.sh`、`bash scripts/agent/logs.sh`、`bash scripts/agent/evidence.sh`（见 `scripts/agent/README.md`）；完整日志落 `/tmp/ats-agent/`，上下文只回显尾部（`docs/agents/workflow.md §8.1`）。

## 操作走查清单

| # | 验证项 | 操作/证据（API/命令/日志/SQL） | 预期 | 用户判定 |
|---|---|---|---|---|
| 1 | 人工下单审计先行与单一出口 | `R1:test_manual_order.py::test_manual_order_writes_audit_log`、`test_manual_order.py::test_place_order_publishes_command`；`SQL:SELECT action,actor,detail FROM audit_log WHERE action='manual_order' ORDER BY id DESC LIMIT 5;`；代码 `manual_order.py:265-452`、`bus.py:65-70` | `POST /api/trading/orders` 先写 `audit_log(action=manual_order, actor=当前用户)`，detail 含 contract/direction/offset/quantity/price_type/limit_price/signal_id/account_id/plans/position_source/broker_snapshot_checked_at，再逐笔发布 `trade.order`；审计失败不投递；API 不直连 CTP。 | ⬜ 待复验（R1 单测覆盖，交易写操作未复验） |
| 2 | 下单请求契约与基础校验 | `R1:test_manual_order.py::test_unknown_contract_rejected`、`test_limit_without_price_rejected`、`test_market_with_price_rejected`；代码 `manual_order.py:79-93, 268-298`；授权后 `API:POST /api/trading/orders` 分别提交非法样例 | `contract` 1–32、`direction` LONG/SHORT、`offset` OPEN/CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY、`quantity` 1–1000 整数、`price_type` LIMIT/MARKET；未知合约 400；LIMIT 缺 `limit_price` 400；MARKET 带 `limit_price` 400；字段越界/枚举非法 422；非 OPEN 带止损/止盈/移动止损 422；移动止损缺初始止损或 `trail_distance` 422。 | ⬜ 待复验（R1 单测覆盖，未运行） |
| 3 | 账号归属与激活账号 | `R1:test_manual_order.py`（文件级）；`API:GET /api/accounts`；`API:POST /api/trading/orders` 在无激活账号时预期 409；代码 `manual_order.py:279-286`；`backlog P2-01/P2-02` | 普通用户无激活交易账号时下单返回 409；服务端按 `user.id` 取该 owner 的激活账号；下单请求**没有** `account_id` 字段，admin 多 owner 时账号不可显式指定（P2-02）；账户切换依赖前端 `activeId`（P2-01）。 | ⬜ 待复验（P2-01 已复现；409 分支未跑） |
| 4 | 锁仓拦截（应用层禁止锁仓） | `R1:test_lock_guard.py`、`test_manual_order.py::test_opposite_open_rejected`、`test_close_allowed_with_opposite_position`、`test_same_direction_open_allowed`；代码 `lock_guard.py:118-162`、`manual_order.py:302-312`、`trade_gateway.py:606-613` | 已有反向持仓时反向 `OPEN` 返回 409“禁止锁仓”；平仓放行；柜台快照 `ok=false/损坏` 时反向开仓 fail-closed 409；快照完全缺失才回退本地投影并打 warning（来源不可靠）；策略单入口同样检查。 | ⬜ 待复验（R1 单测覆盖，未运行） |
| 5 | 平仓前柜台快照与对账可用性 | `R1:test_manual_order.py` 的 `test_fresh_ok_snapshot_is_usable`、`test_missing_snapshot_is_not_usable`、`test_stale_snapshot_is_not_usable`、`test_not_ok_snapshot_is_not_usable`、`test_reconcile_failure_makes_snapshot_unusable`、`test_missing_reconcile_state_makes_snapshot_unusable`；`REDIS` 读 `trade:broker_positions:<id>` 与 `trade:reconcile:<id>`；代码 `manual_order.py:120-234, 314-338` | 平仓（含 CLOSE_TODAY/CLOSE_YESTERDAY）必须先读柜台快照：缺失、`ok!=true`、`checked_at` 超过 180s、`checked_at` 超前 30s、账号级 reconcile 键缺失或 `ok!=true`，一律 409 fail-closed，**不回退本地 trades 估算可平量**；审计写 `position_source=broker` 与 `broker_snapshot_checked_at`。当前环境预期 409，见第 30 条。 | ⬜ 待复验（对账 ok=true 后平仓路径未复验，E-03） |
| 6 | 平仓拆单、可平量与投递原子性 | `R1:test_manual_order.py::test_shfe_close_splits_yesterday_first`、`test_non_shfe_close_single`、`test_over_close_rejected_with_closeable`、`test_explicit_close_today_uses_broker_today_bucket`、`test_explicit_close_yesterday_uses_broker_yesterday_bucket`；代码 `projections.py:346-373`、`manual_order.py:339-371, 417-441` | SHFE 类交易所 `offset=CLOSE` 按柜台今昨仓拆为“先平昨、再平今”；非 SHFE 单笔 `CLOSE`；可平不足 400，detail 给出柜台可平今/昨与请求量；显式 `CLOSE_TODAY/CLOSE_YESTERDAY` 只校验对应桶。当前实现逐笔 publish **非原子**：中途异常时已投递的拆单笔已生效、API 抛 500，无补偿——疑似缺陷，见已知限制。 | ❌ FAIL（F-10 拆单投递非原子） |
| 7 | 执行结果回流与受理语义 | `R1:test_trade_gateway.py::test_consume_orders_publishes_status`、`test_partial_fill_status`、`test_execution_error_publishes_error_status`；`LOG:docker logs --tail 200 devcontainer-trade_gateway-1` 观察“执行指令/指令完成”；`API:GET /api/trading/orders`；代码 `trade_gateway.py:162-241` | `POST /api/trading/orders` 返回 200 `accepted=true` **只代表已投递**，不代表成交；trade_gateway 消费后发布 `trade.order.status`（FILLED/PARTIAL/ERROR，含 requested/filled/remaining/avg_price/attempts）；账号未激活、对账未通过、重启同步未完成、执行异常均发布 `ERROR`；最终订单以 `orders` 表为准，页面无订单列表入口。 | ⬜ 待复验（R1 单测覆盖；受理语义未运行验证） |
| 8 | 订单投影、状态机与订单身份 | `R1:test_order_projection.py` 全部；`test_manual_order.py::test_manual_orders_get_unique_signal_ids`、`test_manual_signal_id_fits_orders_column`；代码 `order_projection.py:51-58, 164-345`、`order.py:72-89`、`adapters.py:549-603`；`SQL:SELECT order_id,status,quantity,filled_quantity,order_ref,front_id,session_id FROM orders ORDER BY id DESC LIMIT 10;` | 提交投影即插入 PENDING 行（三件套可为空，后续补齐）；状态按优先级只向更终态推进：PENDING→SUBMITTED→PARTIAL→CANCELLED/REJECTED→FILLED（迟到成交可把 CANCELLED/REJECTED 纠正为 FILLED）；`orders.quantity` 只来自提交/委托回报，成交累计不会撑大；`order_id=instance_id-idempotency_key`；人工单每次请求唯一 `signal_id`（`manual-` + 24 hex，31 字符，不超 varchar(32)）；执行器每轮 `round_id` 唯一；重复投影按 order_id 幂等。 | ⬜ 待复验（R1 单测覆盖；仅只读订单数据，system-readonly-0104） |
| 9 | 成交落库（FillWriter） | `R1:test_fill_writer.py::test_persist_creates_order_and_trade`、`test_per_fill_quantity_and_cumulative_order_total`、`test_duplicate_trade_id_is_idempotent`、`test_missing_submit_projection_marks_quantity_unknown`、`test_fill_account_mismatch_rejected`、`test_bracket_failure_rolls_back_fill`、`test_fill_with_stop_loss_creates_oco_bracket`；代码 `fill_writer.py:190-363`、`api_dashboard.py:52-68`；`SQL:SELECT trade_id,quantity,commission,trade_date FROM trades ORDER BY id DESC LIMIT 10;` | `trade.fill.quantity` 是本笔量、`filled_quantity` 是订单累计量；`trades.quantity` 只落本笔；`(account_id, trade_id)` 幂等，重复回报不重复插入/不重复累计；缺提交投影时成交仍落库，但订单以本笔量占位、状态 PARTIAL、`reject_reason` 标记“委托量未知”；成交账号与订单归属不一致拒绝落库并写 P0 `FILL_ACCOUNT_MISMATCH`；开仓成交与保护单创建同事务，保护单失败回滚成交；api_dashboard 停机期间 `trade.fill` 会丢，靠重启补拉。 | ⬜ 待复验（待复核历史 6 条 trades trade_date/trade_id 为空，system-readonly-0104/25-26） |
| 10 | 超量成交与委托量不变量 | `R1:test_order_projection.py::test_overfill_is_reported_and_quantity_unchanged`、`test_reconciliation.py::test_overfilled_local_order_is_reported_by_reconciliation`、`test_execution.py` 超量用例；代码 `order_projection.py:267-345`、`execution.py:270-293`；`SQL:SELECT rule,severity,detail FROM risk_events WHERE rule='ORDER_OVERFILL' ORDER BY id DESC LIMIT 5;` | 成交累计超过委托量时写 P0 `ORDER_OVERFILL`，`orders.filled_quantity` 被限制在 `orders.quantity` 内，订单保持/推进到 PARTIAL 而非 FILLED，对账可报出超量；执行层超量另有 `overfill_sink` P0。 | ⬜ 待复验（R1 单测覆盖，未运行） |
| 11 | 本地持仓投影（今昨 / 桶 / 双向） | `R1:test_projections.py` 全部；代码 `projections.py:30-36, 107-320`；`SQL:SELECT o.contract,o.direction,o.offset,t.quantity,t.price,t.ts FROM trades t JOIN orders o ON t.order_pk=o.id ORDER BY t.ts;` | 交易日 21:00 边界；历史成交按**每笔自身交易日**滚动今昨桶，重放不会用单一 now 误判；`CLOSE_TODAY` 只扣今仓、`CLOSE_YESTERDAY` 只扣昨仓、通用 `CLOSE` 先昨后今；`OPEN` 反向先抵消对向腿（净额法，与“应用层禁止锁仓”一致）；输出 LONG/SHORT 两腿，`avg_price` 按桶成本结转。 | ⬜ 待复验（R1 单测覆盖，未运行） |
| 12 | 柜台 / 本地持仓来源与聚合 | `API:GET /api/trading/positions?account_id=$ACCOUNT_ID`；`R1:test_trade_gateway.py::test_local_snapshot_returns_three_tuple`；代码 `trading.py:163-313`；`REDIS` 读 `trade:broker_positions:<id>` | 返回 `positions`、`local_positions`、`broker_positions`、`source=BROKER/LOCAL`、`broker_available`、`broker_ok`、`broker_checked_at`、`aggregate`；有柜台快照即用柜台作为展示权威（今昨以柜台 `TodayPosition/YdPosition` 为准），本地投影只保留诊断；`instance_id` 过滤时只返回本地；`account_id=None` 时 admin 聚合多账号并显式 `aggregate=true`。疑似缺陷：快照键存在但 JSON 损坏时 `broker_available=true`、`positions=[]`、`source=BROKER`，会掩盖本地持仓（`trading.py:184-228`）。 | ❌ FAIL（F-08 损坏快照返回 BROKER 空列表） |
| 13 | 对账状态键与查询 | `REDIS` 读 `trade:reconcile:<id>` 与 `trade:reconcile:block:<id>`；`API:GET /api/trading/reconciliation?account_id=$ACCOUNT_ID`（仅 admin）；`R1:test_trade_gateway.py::test_write_reconcile_status_uses_per_account_keys`；代码 `trade_gateway.py:93-101, 500-539`、`trading.py:787-893` | 账号级键 `trade:reconcile:<account_id>` 含 `ok/status/checked_at/position_diffs/order_diffs/trade_diffs/warnings`，TTL 120s；`trade:reconcile:block:<account_id>` 值 `0/1`，TTL 120s；A 账号失败不覆盖 B；查询接口仅 admin；无 `account_id` 时聚合全部账号，`ok` 要求所有已知账号都 true；账号键缺失时兼容旧全局键并标注 `source=legacy`，legacy 只展示、不参与 `ok` 聚合；未知键返回 `ok=false/status=unknown`。 | ✅ PASS（E-03 复核 2026-11-06 22:36 ok=true；perm_reconciliation 403） |
| 14 | 对账判定规则 | `R1:test_reconciliation.py` 全部；代码 `reconciliation.py:100-121, 166-307, 351-398` | 持仓按 `(contract, direction)` 比较净数量：**总持仓不一致才阻断**；今昨仓不一致只进 `warnings`，不阻断报单（7x24 虚拟交易日以柜台为准）；委托按 `(FrontID, SessionID, OrderRef)` 三件套匹配状态/委托量/成交量，缺三件套明确报 diff；成交按 `(contract, direction, offset)` 聚合，以柜台 `TradeDate` 为对账口径；柜台 `OrderStatus=5` 仅在本地已撤/快照 `5+3` 等条件下视为撤单，不用本地终态掩盖柜台活动单。 | ✅ PASS（E-03 复核 2026-11-06 22:36 position/order/trade_diffs 全空） |
| 15 | fail-closed 阻断范围与恢复 | `R1:test_trade_gateway.py::test_account_router_rejects_missing_or_unreconciled`、`test_router_rejects_old_reconciled_after_session_restart`、`test_failed_resync_blocks_periodic_reconcile_and_protective_stays_armed`、`test_failed_resync_retries_until_success_and_router_allows`；代码 `trade_gateway.py:632-669, 1303-1396, 1937-1977`；`SQL:SELECT rule,severity,detail,created_at FROM risk_events WHERE rule='RESYNC_STALLED' ORDER BY id DESC LIMIT 5;` | 新报单要求：`account_id` 存在、账号会话存在且 active、epoch 与网关一致、`reconciled=true`、`resync_complete=true`，任一不满足即拒绝并发布 ERROR；**普通平仓也走同一路由**，因此对账失败时同样被拒（与 backend.md “只阻断新开仓”的摘要措辞存在差异，以代码为准）；保护单执行绕过该路由，只减仓不受 `reconciled` 门控，但仍要求会话 ready 与持仓可信；resync 失败按 2/4/8/16/30s 退避重试，持续 >300s 写 P0 `RESYNC_STALLED`。 | ✅ PASS（代码与预期一致；K-07/F-09 已登记） |
| 16 | 保护单服务端校验与状态机 | `R1:test_protective_orders.py` 全部；代码 `protective_order_service.py:29-100, 110-275`、`protective_orders.py:26-115`；`SQL:SELECT protective_id,status,kind,trigger_price,trigger_when,quantity,trailing_mode FROM protective_orders ORDER BY id DESC LIMIT 10;` | 创建只校验账号/实例归属、`trigger_price>0`、`quantity>0`、类型/移动止损规则，**不校验合约是否存在、是否有对应持仓、数量是否超过持仓**；`trigger_when` 由持仓方向+类型决定（多止损 LTE、多止盈 GTE，空反之）；移动止损仅 STOP_LOSS，ATR 明确未实现（422）；只有 ARMED 可改/撤；状态机为 ARMED/TRIGGERED/EXECUTING/FILLED/CANCELLED/REJECTED，**没有 PAUSED**；创建/修改/撤销写 `audit_log`。 | ❌ FAIL（F-06 创建不校验合约/持仓/数量） |
| 17 | 保护单触发、OCO、超量截断、无持仓 REJECTED | `R1:test_protective_engine.py::test_stop_triggers_close_and_cancels_oco`、`test_trade_gateway.py::test_protective_triggers_when_reconciled_false_and_is_idempotent`、`test_protective_partial_fill_rearms_remaining_until_fully_closed`、`test_protective_stale_tick_defers_without_submitting`；代码 `trade_gateway.py:1929-2081, 2099-2508`、`protective_order_service.py:475-533`；`SQL:SELECT status,kind,quantity,error FROM protective_orders WHERE status IN ('TRIGGERED','EXECUTING','FILLED','REJECTED');` | 每 1s 扫描 ARMED；tick 超过 120s、会话未 ready、持仓数据不可信时保持 ARMED 延后；满足触发价后原子 `ARMED→TRIGGERED`，同 `oco_group` 的 ARMED 兄弟置 CANCELLED；执行计划取 `min(本单数量, 柜台/本地持仓)`，SHFE 类拆今/昨，非 SHFE 单笔 `CLOSE`；触发时持仓为 0 → REJECTED；成交超过计划量写 P0 `PROTECTIVE_ORDER_OVERFILL` 并按计划量截断；部分成交/撤单未确认时剩余量重新 ARMED；触发/OCO/重新武装**不写 audit_log**（仅有状态字段与日志/风险事件），疑似审计缺口。 | ❌ FAIL（F-07 触发/OCO/rearm 无审计；触发执行仍 BLOCKED） |
| 18 | 移动止损推进 | `R1:test_protective_orders.py::test_trailing_stop_only_moves_favorably`；代码 `protective_order_service.py:398-441`、`trade_gateway.py:2063-2069`；`SQL:SELECT protective_id,trailing_mode,trail_distance,trail_reference,trigger_price FROM protective_orders WHERE trailing_mode<>'NONE';` | 仅 ARMED 移动止损单推进；多头止损只上移、空头只下移；TICKS 距离 = `trail_distance × tick_size`，PERCENT 距离 = `next_reference × trail_distance / 100`；`trail_reference` 持久化；移动发生在触发判断之前，未触发也会更新参考价；移动止损单手改触发价时多头只能上移、空头只能下移。 | ➖ EXEMPT（R-08 已确认移除移动止损） |
| 19 | 保护单崩溃恢复 | `R1:test_trade_gateway.py` 的 `test_restart_restores_protective_params_and_fill_creates_brackets`、保护单 rearm/resync 用例；`test_broker_sync.py::test_broker_snapshot_rebuilds_protective_orders_idempotently`；代码 `trade_gateway.py:1472-1670, 2509-2640`；`SQL:SELECT rule,severity,detail FROM risk_events WHERE rule LIKE 'PROTECTIVE_%' ORDER BY id DESC LIMIT 10;` | 重启同步完成后扫描 TRIGGERED/EXECUTING 的卡单：对账后无持仓 → FILLED；本单剩余 = 父单累计成交量 − 本单已平量，再与当前持仓取小；无父单、成交投影不完整、查询不可信 → 保持原状态 + P0 `PROTECTIVE_RECOVERY_UNVERIFIED`；rearm 前必须撤掉本单残留活动订单，撤单确认不了 → 保持原状态 + P0 `PROTECTIVE_RECOVERY_BLOCKED`；连续 rearm 无进展按 5s 起、上限 60s 冷却，超过 3 次写 P0 `PROTECTIVE_REARM_EXHAUSTED`。 | ⬜ 待复验（R1 单测覆盖，未运行） |
| 20 | 撤单 API 契约与审计 | `R1:test_order_cancel.py::test_cancel_route_returns_202`、`test_cancel_publishes_event_and_writes_request_audit`、`test_cancel_terminal_order_is_409_and_idempotent`、`test_cancel_missing_order_is_404`、`test_cancel_without_active_account_is_409`、`test_cancel_audit_failure_blocks_publish`；代码 `trading.py:346-475`；`API:POST /api/trading/orders/<order_id>/cancel` | 非终态（PENDING/SUBMITTED/PARTIAL）返回 202 `accepted=true`；body 可省略，可带 `account_id/reason`；不存在 404；普通用户订单不属于自己 404（不泄露存在性）；终态重复撤单 409 并写 `order.cancel.request(result=already_terminal)`；无激活账号 409；审计先行，写入 `order.cancel.request` 后发布 `trade.order.cancel`，API 不直连 CTP。 | ⬜ 待复验（R1 单测覆盖；真实撤单 B-001 BLOCKED） |
| 21 | 撤单执行与终态（B-001） | `R1:test_order_cancel.py` 的 gateway 用例（`test_consume_cancel_routes_to_account_and_audits`、`test_consume_cancel_fail_closed_states`、`test_cancel_end_to_end_projects_cancelled_and_reconciles_clean`）；`LOG` 观察“执行撤单/撤单请求已处理”；代码 `trade_gateway.py:255-350, 671-716`；`backlog B-001` | trade_gateway 按订单账号路由，要求会话 active/reconciled/resync 完成；用提交时的 `FrontID+SessionID+OrderRef` 三件套撤单，缺 OrderRef/会话未就绪/对账未通过一律 fail-closed：写 `order.cancel.result(failed)` 并发布 `trade.order.status(ERROR)`；成功只返回 `CANCEL_REQUESTED`，终态 CANCELLED 由 `OnRtnOrder` 或周期对账 `apply_cancelled_orders_from_snapshot` 落库；前端无订单列表/撤单入口（B-001 真实 202→CANCELLED 仍 BLOCKED）。 | ⏸ BLOCKED（B-001 SimNow 时段） |
| 22 | trade_gateway 重启同步 | `R1:test_trade_gateway.py::test_restart_resync_applies_snapshot_then_reconciles`、`test_restart_resync_query_timeout_keeps_fail_closed`、`test_sync_sessions_runs_full_resync_on_first_connect`；`test_broker_sync.py` 相关；`LOG` 观察“会话重建/重启同步完成/重启同步失败”；代码 `trade_gateway.py:1398-1470`、`broker_sync.py:721-1021` | READY/断线后 session epoch 递增，立即 `reconciled=false/resync_complete=false`；查询 `ReqQryOrder`+`ReqQryTrade`+`ReqQryInvestorPosition`；`apply_broker_snapshot` 补订单/成交，成交按 `(account_id, trade_id)` 幂等，补拉成交**只落 PG、不发布 `trade.fill`**（避免策略重复加仓）；按订单表保护参数重建保护单；完成后 `resync_complete=true` 并恢复卡住的保护单；查询超时/ErrorID 保持阻断并按退避重试，不把“查询失败”当“柜台无数据”。 | ⬜ 待复验（R1 单测覆盖，未运行） |
| 23 | 重启 CANCELLED 审计缺口（P2-07） | `SQL:SELECT o.order_id,o.status,o.updated_at FROM orders o WHERE o.status='CANCELLED' ORDER BY o.updated_at DESC LIMIT 10;` 与 `SQL:SELECT detail,created_at FROM audit_log WHERE action='order.cancelled_from_broker_snapshot' ORDER BY id DESC LIMIT 10;` 对照；代码 `broker_sync.py:135-216`、`trade_gateway.py:1422, 1794`；`backlog P2-07` | 周期对账路径（`apply_cancelled_orders_from_snapshot`，柜台 `OrderStatus=5 & OrderSubmitStatus=3`）会写 `audit_log(order.cancelled_from_broker_snapshot)`；**重启同步路径**的 `apply_broker_snapshot → upsert_order` 同样可把活动单置 CANCELLED，但**不写 audit_log**。审计缺口仍在，P2-07 待修复。 | ❌ FAIL（P2-07 重启置 CANCELLED 无审计） |
| 24 | 日切 DailyPnl（21:00 边界） | `R1:test_day_roll.py` 全部；代码 `day_roll.py:36-196`、`strategy_core.py:158-173`、`maintenance.py:26-98`；`SQL:SELECT account_id,instance_id,date,realized,unrealized,equity FROM daily_pnl ORDER BY date DESC,id DESC LIMIT 10;` | `strategy_core` 每 60s 调用；北京时间 <21:00 直接跳过（reason `before 21:00 boundary`）；21:00 后按交易日起点写 `DailyPnl`，按 `(account_id, instance_id, date)` 幂等；realized 取实例 `daily_pnl`，unrealized 按持仓 × 最新日线收盘 × 乘数，equity = `capital_slice + realized + unrealized`；写后 `instance.daily_pnl=0`；同一实例成交跨多个账号 → 不写不清零，实例 STOPPED + P0 `DAY_ROLL_ACCOUNT_AMBIGUOUS` + audit。`maintenance` 16:30 只做行情数据维护，不是日切。 | ⬜ 待复验（daily_pnl 实测 0 行，F-77） |
| 25 | 日终结算快照（15:05 后） | `R1:test_trade_gateway.py::test_settlement_session_equity_uses_balance`；`LOG` 观察“日终结算快照”；`SQL:SELECT account_id,date,source,diff_summary FROM settlements WHERE source LIKE 'ctp:%' ORDER BY id DESC LIMIT 10;`；代码 `trade_gateway.py:1883-1926`、`settlement.py:346-349` | 每个 active 账号每 60s 检查，`should_snapshot` 为北京时间 15:05 后；进程存活期间每账号每天至多写一次，进程重启后可能再次写同一 `(account_id,date,source)` 并覆盖；`source=ctp:<account_id>`；持仓来自柜台快照，`equity` 取 `Balance`（P2-08 缺失时存在回落边界）；写入失败只告警，不阻断交易；同一 `(account_id,date,source)` 覆盖 `diff_summary`。 | ⬜ 待复验（依赖交易时段/会话，E-02） |
| 26 | 结算单导入与对账（B-007） | `R1:test_settlement.py` 全部；`API:POST /api/trading/settlements/import-ctp`、`/import-csv`、`/import`（仅 admin）；代码 `trading.py:656-759`、`settlement.py:181-247, 311-349`；`SQL:SELECT account_id,date,source,diff_summary FROM settlements ORDER BY id DESC LIMIT 10;` | 三个导入 API 均要求 `account_id`；非 admin 403；CTP 标准文本/中英文 CSV/归一化 JSON；对账仅比较该账号本地持仓；结果写 `diff_summary.ok/position_diffs/local_position_count/settlement_position_count/equity/cash`；同 `(account_id,date,source)` 覆盖；CSV 导入当前不传 `equity`（页面显示 `-`）；不支持 Excel/PDF/券商专有格式（B-007 BLOCKED）；手续费仅作为结算单汇总字段（B-003）。 | ❌ FAIL（F-31 CSV equity 丢失；B-007 扩展格式 BLOCKED） |
| 27 | MARKET 追价与 LIMIT 不追价 | `R1:test_execution.py` 全部；代码 `execution.py:40-60, 136-171, 320-430, 587-653`、`trade_gateway.py:2049-2060`；`LOG` 观察“追价提交/追价结束/撤单未确认”；`backlog P2-09` | 用户显式 `LIMIT+limit_price` 原价提交一次，**不追价、不撤单**，未成交部分留在柜台；`MARKET` 有行情时转为对手价 ± N tick 的 LIMIT 追单，最多 4 轮，累计滑点上限 12 tick；每轮未成交先撤单并等待终态/撤单确认，确认不了就停止重发（宁可少开）；无行情时原样提交一次（`LimitPrice=0` 的风险路径）；保护单必须使用触发时的 tick，tick 过期不发单；保护单行情是品种级（P2-09）。 | ⬜ 待复验（test_execution 未运行；P2-09 已登记） |
| 28 | 手续费来源与汇总（B-003） | `R1:test_fill_writer.py::test_ctp_commission_persisted_with_source`、`test_missing_commission_persists_zero_with_warning`、`test_zero_commission_persists_zero_with_warning`、`test_broker_sync.py::test_trade_snapshot_missing_commission_counts_and_warns`；代码 `mapping.py:163-211`、`worker.py:101-112`、`fill_writer.py:63-109`、`broker_sync.py` 手续费统计；`SQL:SELECT count(*) FILTER (WHERE commission=0) AS zero_rows,count(*) AS total FROM trades;` | `CThostFtdcTradeField` **没有 Commission 属性**；正常成交经 mapping 落 `commission=0` 且 `commission_source=missing`，补拉按 0 落库并统计缺失；FillWriter 按 0 落库并告警；broker_sync 统计 `commission_missing/commission_zero`；`SUM(trades.commission)` 不能当作真实手续费汇总，只能用结算单/资金流水核对。B-003 状态 EXEMPT（数据源不可得）。 | ➖ EXEMPT（B-003 数据源不可得） |
| 29 | 多账号隔离与越权防护 | `R1:test_trade_gateway.py::test_account_router_routes_by_account_id`、`test_account_router_isolates_reconciled_state`、`test_fill_writer.py::test_fill_account_mismatch_rejected`、`test_protective_orders.py::test_owner_isolated_and_admin_list`；代码 `trading.py:67-72, 267-343, 478-504, 762-784`、`fill_writer.py:228-260`、`protective_order_service.py:101-107, 140-149`；`SQL:SELECT account_id,count(*) FROM orders GROUP BY account_id ORDER BY account_id;` | 下单/成交/持仓/结算/对账全链路带 `account_id`；普通用户只能查本人账号，指定他人 `account_id` 返回 404；管理员可聚合，列表类响应显式 `aggregate=true`（对账接口用 `accounts` 汇总）；成交账号与订单归属不一致拒绝落库并写 P0；撤单必须匹配订单账号；保护单按 owner/account 隔离；admin 多 owner 的 `activeId` 与下单缺 `account_id` 是 P2-01/P2-02 现状。 | ✅ PASS（multiuser-20261106-012248 iso_*） |
| 30 | 当前环境：对账阻塞（P1-1 环境阻塞） | `REDIS` 读 `trade:reconcile:<active_id>`、`trade:reconcile:block:<active_id>`、`trade:broker_positions:<active_id>`；`API:GET /api/trading/reconciliation?account_id=$ACCOUNT_ID`（需 admin 鉴权后执行）；`LOG:docker logs --tail 60 devcontainer-trade_gateway-1`；`trade_gateway.py:1398-1432`；本次已用 Redis/日志只读核实（2026-11-05 18:38 CST），API 调用待鉴权后执行 | 当前运行态：`trade:reconcile:318` 为 `ok=false`、`status=error`、`error=重启同步失败: 交易会话未就绪`，`trade:reconcile:block:318=1`，无 `trade:broker_positions:318`；trade_gateway 日志每 30s 重试并持续报“交易会话未就绪”；因此平仓预期 409、新报单预期 ERROR/拒绝。按 **P1-1 环境阻塞**处理，不判代码失败；待 SimNow 时段或会话恢复后复验第 5/7/13 条及 B-001/B-002/B-006。 | ✅ PASS（E-03 复核 2026-11-06 22:36 ok=true/block=0，原 P1-1 解除；交易写操作待复验） |

## 已知限制/例外

### 外部阻塞与环境（BLOCKED / EXEMPT，不判代码失败）

- **B-001 真实撤单 `202→CANCELLED`（BLOCKED：SimNow 时段）**：撤单 API、事件、审计、三件套、fail-closed 均有单测与服务端行为可验证；真实柜台终态流转需 SimNow 7x24 前置 16:00–次日 09:00 或 331 日盘 13:30–15:00。触发条件满足后按第 20/21 条复验：挂单 → `POST /api/trading/orders/{id}/cancel` → 轮询至 `CANCELLED`，审计含 `order.cancel.request/result`，对账 `order_diffs=[]`。前端没有订单列表/撤单入口，只能直接调用 API。
- **B-002 真实探针建仓 → 系统平仓（BLOCKED：SimNow 时段）**：外部终端/探针开多 1 手后断开，期望 `broker_positions=1`、本地投影 0，再经系统平仓使柜台归零，审计 `position_source=broker`。当前环境对账阻塞（P1-1），平仓会 409，不能判为代码失败。
- **B-006 CFFEX / INE 正式时段复测（BLOCKED：时段）**：CFFEX 09:30–11:30 / 13:00–15:15，INE 21:00–02:30；非交易时段的下单/平仓失败不计代码错误。当前环境只读核实无法覆盖正式时段。
- **B-003 手续费真实汇总（EXEMPT：数据源不可得）**：`CThostFtdcTradeField` 没有 `Commission` 属性，逐笔手续费不可得；当前只能落 `commission=0` + `commission_source=missing` 并告警。汇总核对只能依赖结算单/资金流水；第 28 条只验证“缺失可见”，不验证真实金额。
- **B-007 结算单 Excel / 券商专有格式（BLOCKED：样例）**：当前只支持 CTP 标准文本、中英文 CSV 与归一化 JSON；Excel/PDF/券商专有格式需拿到真实样例后再适配。
- **P1-1 当前环境：CTP 会话未就绪导致对账阻塞（环境阻塞）**：2026-11-05 18:38 CST 只读核实：`autotrade:trade:reconcile:318` = `{"ok":false,"status":"error","checked_at":"2026-11-05T10:38:32Z","error":"重启同步失败: 交易会话未就绪"}`，`autotrade:trade:reconcile:block:318=1`，无 `autotrade:trade:broker_positions:318`；`docker logs devcontainer-trade_gateway-1` 每 30s 打印“账号 318 会话重建（epoch=1142）→ 重启同步失败，继续阻断报单”。影响：平仓 409、新报单被拒、结算快照失败；**这是环境/会话阻塞，不是代码失败**。恢复条件：SimNow 前置服务时段、账号会话 READY、`reconcile.ok=true` 且 `block=0`。注意：该状态会让第 5/7/21/25 条在当前环境不可通过；第 13 条可用来确认 `ok=false/block=1`，复验前先确认对账恢复。
- **P2-06 重启瞬态 `ok=false`**：网关重启窗口内柜台快照可能短暂 `ok=false`，页面/验收会看到“对账不一致”或 409；已自动恢复，属于重启瞬态，不单独判代码失败。

### 已登记代码限制（backlog，引用不重复判 ❌）

- **P2-04 拒单 `reject_reason` 为空**：柜台 `OnRtnOrder` 拒单时用 `StatusMsg` 填原因，`StatusMsg` 为空则落库为空；`OnRspOrderInsert/OnErrRtnOrderInsert` 路径会写“CTP 报单错误 …”。当前无法保证每条拒单都有可读原因（`adapters.py:1316-1341, 1380-1408`、`order_projection.py:140`）。
- **P2-05 `InsertTime` 与本地差约 6.5 分钟**：外部订单按业务键回填要求“活动单 + 时间可验证 + 无三件套”，时间窗为 600s（`broker_sync.py:52, 265-281`）。7x24 SimNow 的 `InsertTime` 与本地 `created_at` 存在约 6.5 分钟偏差，仍可能在窗口内；若偏差扩大或日期候选不匹配，会跳过业务键关联，需要人工/后续修复通道。
- **P2-07 重启 CANCELLED 无 audit_log**：重启同步路径 `apply_broker_snapshot → upsert_order` 可以把订单置 CANCELLED 而不写审计；周期对账路径 `apply_cancelled_orders_from_snapshot` 才有 `order.cancelled_from_broker_snapshot`。第 23 条验证该缺口，修复前不判为回归。
- **P2-08 `Balance` 缺失的权益口径**：柜台资金快照缺 `Balance` 时，`account_summary` 保持本地日切/估算权益，`adapters.balance_snapshot()` 内部回落 `_balance`（可能来自 `Available`），结算快照可能把可用资金当权益；展示值可能与柜台不一致（`trading.py:575-596`、`adapters.py:908-931`）。
- **P2-10 `DailyPnl`/`Settlement` NULL 唯一键**：唯一约束包含 `account_id`，PostgreSQL 对 NULL 不冲突；历史/兼容 NULL 行存在并发重复风险，低优先级；当前 API 新写入均要求 `account_id`，不再产生新的 NULL 归属行（`models.py:330-355`、`settlement.py:181-247`）。
- **P2-01 / P2-02 / P2-03**：admin 多 owner 的 `activeId` 取第一个 `is_active`（P2-01）；下单 POST 没有 `account_id` 字段，admin/多账号下单账号不可控（P2-02）；请求挂起无客户端超时（P2-03）。页面文档已登记，本文件只在第 3/29 条引用现状，不重复判 ❌。
- **P2-09 保护单用品种级行情**：触发价取 Redis `md:last:{symbol}`，不是合约级行情；跨月价差可能影响触发（`trade_gateway.py:897-918, 2049`）。本轮只记录，不判 ❌。

### 现状差异与疑似缺陷（只记录，不修复）

- **人工平仓拆单投递非原子**：`manual_order.py:417-441` 逐笔 `publish_order_command`，没有事务/补偿。SHFE 拆两笔时若第二笔发布异常，第一笔已进入 trade_gateway，API 抛错（客户端可能重试造成重复平仓）；审计 detail 已记录完整 `plans`，但没有“已投递/未投递”标记。影响：错误处理与重试安全。建议由 reviewer/backend 评估补偿或幂等重试策略。
- **保护单触发/OCO/重新武装无 audit_log**：`claim_triggered` 将 ARMED→TRIGGERED 并取消 OCO 兄弟、`mark_triggered_result` 落 FILLED/REJECTED、`rearm_protective` 重新 ARMED，均只改 `protective_orders` 状态与写日志/风险事件，不写 `audit_log`（`protective_order_service.py:475-533`、`trade_gateway.py:2079-2081`）。影响：保护单自动执行的事后审计只能靠订单 `signal_id=protective-<id>` 与日志反推。是否属于预期由用户裁决。
- **持仓接口在损坏快照下给出 `BROKER` 空列表**：`trading.py:184-228` 只要 Redis 键存在就 `available=true`；JSON 解析失败时 `continue`，最终 `positions=[]`、`source=BROKER`、`broker_available=true`。影响：只读展示可能把“快照损坏”显示成“无持仓”，掩盖本地持仓；平仓/锁仓走独立 fail-closed 校验，不受该展示路径影响。疑似缺陷。
- **知识文件与代码冲突（按 AGENTS.md #8，以代码为准）**：
  - `docs/agents/ops.md` 写 `trade:reconcile:<account_id>` 新鲜度/TTL 180s；代码 `_write_reconcile_status` 是 **120s**，`broker_positions` 才是 180s（`trade_gateway.py:526-537, 542-561`）。
  - `docs/agents/backend.md` 账本不变量写“对账失败只阻断新开仓，不阻断保护单/只减仓”；代码 `_AccountRouter` 对所有经 router 的新报单（含普通平仓）都要求 `reconciled=true/resync_complete=true`，只有保护单引擎绕过 router（`trade_gateway.py:632-669`）。以代码为准，见第 15 条。
  - 派发措辞把 `maintenance 16:30` 与“日切”关联；代码 `maintenance.py:71-85` 只做行情补缺/聚合/清理/校验，不写 `DailyPnl`；交易盈亏日切在 `strategy_core` 的 21:00 边界（`strategy_core.py:158-173`、`day_roll.py:42-46`）。本文件按代码描述。
- **对账写快照与展示权威的边界**：周期对账在 `report.ok=false` 时仍写 `trade:broker_positions`（payload `ok=false`），`GET /positions` 仍以柜台 `positions` 为展示项、本地留诊断（`trade_gateway.py:1844`、`trading.py:300-313`）。展示“柜台优先”与“对账不可信”同时存在，页面以 `broker_ok` 标识；平仓路径不会因此放行。
- **撤单 API 已受理不等于已撤销**：API 202 后 trade_gateway 仍可能因会话未对账/未 ready/缺三件套而失败并发布 `ERROR`；调用方必须轮询 `GET /api/trading/orders` 到终态，不能把 202 当 CANCELLED（`trading.py:392-475`、`trade_gateway.py:255-350`）。
- **自动快照的权益来源**：结算快照的 `equity` 来自 `balance_snapshot()`（Balance），资金字段缺失时存在 P2-08 回落；同时 `settlements.diff_summary` 的 `ok` 只表示持仓数量一致，不表示权益/手续费正确（`settlement.py:214-223`）。

### 设计行为（禁止误报清单）

- **人工下单不过策略风控**：只做合约注册/方向/开平/手数/限价/锁仓/平仓前柜台校验，不套用策略 ATR/仓位风控；这是“人工优先”的既定设计，不是缺陷。
- **无前端订单列表/撤单入口**：全站前端没有订单/成交列表页，撤单 API 未接入 UI；订单状态只能在总览“实时动态”或 API 查看。
- **保护单无 PAUSED**：状态机只有 ARMED/TRIGGERED/EXECUTING/FILLED/CANCELLED/REJECTED；页面也没有暂停/恢复操作（与 `/protective-orders` 基线一致）。
- **保护单触发不受 `reconciled` 门控**：只减仓的止损/止盈必须在对账失败时仍能生效；但要求会话 ready、tick 新鲜、持仓数据可信，否则延后而不是误判。
- **今昨仓差异只告警**：7x24 SimNow 的 `TradeDate` 是虚拟交易日，本地无法可靠推算今昨；总持仓不一致才阻断，今昨以柜台 `TodayPosition/YdPosition` 为准。
- **对账失败阻断报单是保护行为**：不是故障；恢复后自动放行（resync 退避重试），不要为了“能下单”绕过 `reconcile` 键。
- **重启瞬态与延迟回报**：账号停用有 5 分钟 drain 窗口接收延迟成交，期间新报单立即拒绝；网关重连期间 `ready/reconciled` 失效属于设计。
- **账本 append-only**：`orders`/`trades`/`audit_log` 不做 SQL 删除；验收产生的临时账号/策略/保护单/结算需按 `docs/agents/test.md` 清理：先清交易数据，再恢复/删除账号与用户，避免 `trade_accounts.owner_id` 级联误删；不得删除真实账本行。
- **行情/数据维护与交易结算分离**：`maintenance` 16:30 的补缺/聚合/清理不影响订单、持仓、日切和结算快照；不要把行情任务失败当成交易链路失败。
