# CTP 本地账本同步验收标准（Wave 1–3）

> 文档性质：验收标准，不是实现方案。本文档只回答「验什么、怎么验、什么算通过、证据是什么」，
> 不规定代码结构、类名、函数名或具体改法。
>
> 维护者：product 角色。读者：test（主执行）、backend、frontend、reviewer、主 agent。
> 状态：草案。标注「待确认」的条目需主 agent/用户确认后冻结；未确认前按本文档给出的
> 最小可验证判据执行，不得自行扩大范围。
>
> 环境与命令的真相源是 `AGENTS.md`、`docs/agents/backend.md`、`docs/agents/frontend.md`、
> `docs/agents/test.md`。本文档若与上述文件冲突，以项目卡为准；验收判据以本文档为准。
>
> **读取纪律（省 token）**：本文档 1289 行，禁止全文读入。test/reviewer 只读
> 派发指令指定的编号小节（如仅 §W2-06）+ §0.3 证据规范 + §0.4 判定；
> 主 agent 需要全局视图时只读各节标题（`grep -n "^#"`）。
>
> **生命周期**：本文件是 Wave 1–3 的一次性执行文档，全部验收闭环后由 product 角色
> 永久性教训沉淀进各角色文件（重复劳动预警/子系统地图），然后删除本文件
> （git 历史保留）。删除是正常动作，不是丢失。

## 0. 执行总则

### 0.1 编号与覆盖

| 前缀 | 含义 | 数量 |
|---|---|---|
| `W1-xx` | Wave 1 账本地基验收标准 | 10 |
| `W2-xx` | Wave 2 账号与柜台同步验收标准 | 13 |
| `W3-xx` | Wave 3 前端验收标准 | 7 |
| `R-xx` | 运行态/运维确认项（与代码验收分开） | 7 |
| `NG-xx` | 非目标/本期不做 | 10 |
| `G-x` | 批次门禁 | 3 |
| `Q-xx` | 待确认问题 | 16 |

**条目总数**：验收标准 30 条（W1 10 + W2 13 + W3 7）；加上运行态确认 7 条、非目标 10 条、
批次门禁 3 条，合计 50 条。待确认问题 16 条单独计数。

问题编号到标准的映射：

| 问题 | 一句话 | 标准 |
|---|---|---|
| M1 | 本笔成交量被当成订单累计成交量 | W1-01 |
| M16 | 同一 `trade_id` 重复回报会重复落库 | W1-02 |
| M3 | `OrderRef/FrontID/SessionID` 未落库，对账键错误 | W1-03、W1-04 |
| M2 | 订单只在成交时落库，撤单/拒单/挂单缺失 | W1-05、W1-06 |
| M6 | 持仓查询与消息消费共用队列，快照会被吞 | W1-07 |
| M4 | 重启期间柜台成交/撤单未同步 | W1-08 |
| M5 | 保护单被对账状态门控，对账失败即失去止损 | W1-09 |
| 决策 B | 应用层禁止锁仓（无 M 编号） | W1-10 |
| M8 | 读链路/投影未按 `account_id` 隔离 | W2-01 |
| M12 | 日切/结算/策略恢复未按 `account_id` 隔离 | W2-02 |
| M10/M11 | 平今/平昨与今昨仓桶投影错误 | W2-03、W2-04 |
| M9 | `equity` 取了 `Available` 而非 `Balance` | W2-05 |
| M7 | MARKET 单未按 LIMIT 追价，可能挂死 | W2-06 |
| M17 | 手续费未正确落库/未与结算单核对 | W2-07 |
| M14 | CTP 查询回报错误被当成空结果 | W2-08 |
| M22 | 对账状态是全局单键，未按账号隔离 | W2-09 |
| M30 | 318/331 同一投资者多前置两行 | W2-10 |
| 修复通道 | 启动/重连/切换/平仓前未做柜台查询修复 | W2-11、W2-12、W2-13 |
| Wave 3 | 账户上下文、切换、失败态、来源、可平量、页面归属 | W3-01～W3-07 |

### 0.2 环境与通用命令

以下命令在仓库根目录执行。Windows 侧先执行 `export MSYS_NO_PATHCONV=1`。
容器内地址、端口、SSH 见 `AGENTS.md`；本文档默认在 WSL/容器侧执行。

```bash
ROOT=/home/autotoll/repos/AutoTradeSystem
COMPOSE=(docker compose -f "$ROOT/.devcontainer/docker-compose.devcontainer.yml" \
         --env-file "$ROOT/.devcontainer/.env")
```

**API 登录**（使用现有 Web 账号；不要写死密码到证据里）：

```bash
export ATS_USER=<管理员用户名>
export ATS_PASSWORD=<管理员密码>
curl -sS -c /tmp/ats.cookies -H 'Content-Type: application/json' \
  -d "{\"username\":\"$ATS_USER\",\"password\":\"$ATS_PASSWORD\"}" \
  http://localhost:8000/api/auth/login
```

**数据库查询**（若容器内提示密码，使用 `.devcontainer/.env` 中的 `POSTGRES_PASSWORD`）：

```bash
source "$ROOT/.devcontainer/.env"
"${COMPOSE[@]}" exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db \
  psql -U autotrade -d autotrade -c "SELECT 1;"
```

**Redis 查询**：

```bash
source "$ROOT/.devcontainer/.env"
"${COMPOSE[@]}" exec -T redis redis-cli -a "$REDIS_PASSWORD" --no-auth-warning GET '<key>'
```

**网关日志**：

```bash
"${COMPOSE[@]}" logs --since 10m trade_gateway | grep -E '对账|保护单|查询|OrderRef|ErrorID|账号'
```

**迁移**：

```bash
"${COMPOSE[@]}" exec -T app bash -lc 'cd /workspace/backend && alembic upgrade head && alembic current'
```

**测试库迁移**（`app` 容器内已有 `ATS_TEST_DATABASE_URL`；单引号防止本机展开）：

```bash
"${COMPOSE[@]}" exec -T app bash -lc \
  'cd /workspace/backend && DATABASE_URL="$ATS_TEST_DATABASE_URL" alembic upgrade head'
```

**后端测试**（Windows 侧）：

```bash
PY="C:/Users/autotoll/.workbuddy/binaries/python/envs/default/Scripts/python.exe"
ATS="C:/Users/autotoll/.workbuddy/bin/ats.py"
"$PY" "$ATS" exec "cd backend && PYTHONPATH=src python3 -m pytest tests -q"
```

**前端类型检查与 E2E**：

```bash
cd frontend && npx vue-tsc -b
bash scripts/run_e2e.sh npx playwright test tests/e2e/<spec>.ts
```

**交易出口启停**（`trade_gateway` 在 `trade` profile）：

```bash
"${COMPOSE[@]}" --profile trade up -d trade_gateway
"${COMPOSE[@]}" --profile trade stop trade_gateway
"${COMPOSE[@]}" --profile trade restart trade_gateway
```

**手动下单 API**（仅 SimNow；最小手数；示例合约与价格必须按当时行情替换）：

```bash
curl -sS -b /tmp/ats.cookies -H 'Content-Type: application/json' \
  -d '{"contract":"rb2701","direction":"LONG","offset":"OPEN","quantity":1,
       "price_type":"LIMIT","limit_price":3000}' \
  http://localhost:8000/api/trading/orders
```

### 0.3 证据规范

1. 证据目录：`backend/data/acceptance/ctp-sync/<YYYYMMDD>/<标准编号>/`。
   `backend/data/` 已在 gitignore 中，证据不入库；索引文件放同目录 `index.md`。
2. 每个标准至少包含：标准编号、执行人、执行时间（北京时间）、环境（容器/数据库）、
   账号（`user_id` 至少脱敏为后 4 位）、前置条件、实际命令、退出码、关键输出、结论
   （PASS/FAIL/SKIP/BLOCKED）、关联阻塞编号。
3. 测试类证据必须包含**实际用例名**（`pytest -q` 输出或 `-v` 结果），不能只写「测试通过」。
4. SQL 证据必须包含完整 SQL 与返回行数；空结果也要贴出 `(0 rows)`。
5. 接口证据保存原始 JSON；截图必须包含页面 URL、时间、账号名（可脱敏）。
6. 日志证据保存命令、时间窗口、关键字与原始片段；不得只截一行脱离上下文。
7. **禁止**在证据中保存 CTP 密码、AuthCode、完整 cookie、完整身份证/手机号。
8. 证据只写事实，不写推测；失败时保留失败现场，不要用重试成功覆盖第一次失败记录。

### 0.4 判定、跳过与安全

- **量化判据**：本文档所有「通过判据」均为可计数/可比较的条件；不接受「页面正常」
  「看起来一致」「应该没问题」。
- **两轮规则**：同一标准在同一前置条件下，开发修复并复测两轮仍失败，可跳过；第三次复测为
  可选确认。跳过必须进「阻塞项记录表」，并注明已复测次数、失败证据路径。
- **外部阻塞**：CTP 时段、前置不可用、外部终端不可用、第二账号缺失等，记录后跳过；
  不得把外部阻塞判定为代码失败。
- **跳过后继续**：单项 SKIP/BLOCKED 不得中止整批；继续执行其他标准，最后统一汇报。
  未执行的项标 BLOCKED，不得标 PASS。
- **P0 定义**：资金/持仓/订单账本错误、跨账号写入、保护单失效、对账 fail-open、
  重复成交导致超量。P0 未清不得进入下一批；P0 跳过必须用户书面同意。
- **仅 SimNow**：真实报单/撤单/平仓验收只允许在 SimNow 仿真账号执行，禁止实盘账号。
- **最小手数**：真实报单默认 1 手；使用活跃合约；限价单远离涨跌停；验收结束撤单/平仓。
- **时段**：SimNow 7x24 前置服务窗口 16:00–次日 09:00；仿真前置按交易所时段；
  CFFEX 日盘 9:30–15:15；INE 夜盘 21:00–02:30。非时段失败不计代码错误，改期复测。
- **不得删除账本**：`orders`/`trades`/`audit_log` 是 append-only；不得用 SQL 删除真实
  验收数据来「清理」。测试残留持仓只能通过柜台平仓清理（见 R-03）。
- **迁移前备份**：任何 schema 迁移前先完成 R-05；无备份不得执行迁移。
- **避免双会话**：用外部终端操作同一 SimNow 账号时，操作完成后必须退出/断开外部终端，
  再启动 `trade_gateway`；若必须同时在线，记录会话数并禁止两边同时下单。318/331 场景见
  R-02，不得把双会话误判为代码缺陷。

### 0.5 回归集定义

| 代号 | 内容 | 命令 |
|---|---|---|
| `R0` | 后端全量测试 | `ats.py exec "cd backend && PYTHONPATH=src python3 -m pytest tests -q"` |
| `R1` | 交易相关子集 | `pytest tests/application/test_fill_writer.py tests/application/test_projections.py tests/application/test_reconciliation.py tests/application/test_protective_orders.py tests/application/test_day_roll.py tests/application/test_settlement.py tests/application/test_order_projection.py tests/application/test_lock_guard.py tests/application/test_broker_sync.py tests/application/test_execution.py tests/application/test_strategy_runtime.py tests/application/test_shadow.py tests/processes/test_trade_gateway.py tests/processes/test_trading_router.py tests/processes/test_manual_order.py tests/processes/test_protective_engine.py tests/infrastructure/test_ctp_adapters.py tests/infrastructure/test_ctp_mapping.py tests/infrastructure/test_bus_order_port.py tests/processes/test_strategy_core_account_binding.py -q` |
| `R2` | 前端类型检查 + 指定 E2E | `cd frontend && npx vue-tsc -b`，再 `bash scripts/run_e2e.sh npx playwright test tests/e2e/<spec>.ts` |
| `R3` | 真实 CTP 回归清单 | 必测：W1-03、W1-04、W1-05、W1-06、W1-07、W1-08、W1-10、W2-03（真实部分）、W2-04、W2-05、W2-06、W2-07、W2-11、W2-12、W2-13、W3-05；可选：W1-01（真实分笔）、W1-02（真实重复对账）、W1-09（真实保护单触发）、W2-02（真实日切观察）、W2-09（真实双账号）；按批次执行 |
| `MIG` | 迁移验证 | dev 库 `alembic upgrade head && alembic current`；测试库升级；若交付提供 downgrade，则在测试库验证 `downgrade -1` 后重新升级 |

`R0`/`R1` 的通过标准：`0 failed, 0 error`；跳过用例必须列出并说明原因。
`R2` 的通过标准：`vue-tsc` 退出码 0；指定 E2E 全绿。
`R3` 的通过标准：必测项有本批次证据且 P0 不得 SKIP；可选项 SKIP 需记录原因。
文中 `R3-Wxx` 的写法指 R3 清单中的对应标准，不是独立编号。

### 0.6 批次与主 agent 回报

- 每个标准执行后立即在证据目录写 `result.md`（PASS/FAIL/SKIP/BLOCKED）。
- 每批结束由 test 角色汇总：标准总数、PASS/FAIL/SKIP/BLOCKED、P0/P1 数量、阻塞项编号。
- 失败回派按领域：后端账本/接口/对账 → `backend`；CTP 适配 → `ctp`；前端 → `frontend`；
  迁移/容器/Redis/部署 → `infra`；需求歧义 → 主 agent/product。
- 修复后必须重跑本项全部证据；涉及迁移加 `MIG`；涉及前端加 `R2`；涉及真实交易加对应
  `R3` 项。不得只跑一个单测就宣告本项通过。

## 1. 全局前置条件

以下条件不单独计为验收标准，但每次执行前必须确认：

| 编号 | 前置 | 确认方式 |
|---|---|---|
| P-01 | schema 迁移已完成，`alembic current` 为最新 head；用户已批准本期通过 alembic migration 修改 DB schema | 执行 0.2 迁移命令；保存输出；迁移文件由 backend 提供，test 只验证 |
| P-02 | 迁移前备份已完成 | 见 R-05；无备份不得继续 |
| P-03 | 仅一个交易账号处于 `is_active=true`（318/331 按操作约定） | SQL `SELECT id,user_id,is_active FROM trade_accounts WHERE user_id='278266'`；见 R-01/R-02 |
| P-04 | 激活账号连接测试通过，前置与 AuthCode 可用 | 账户页「测试连接」或 `POST /api/accounts/<id>/test`；保存结果 |
| P-05 | 处于可交易窗口 | 记录开始/结束时间与交易所时段；非窗口不判代码失败 |
| P-06 | 外部终端可用于撤单/外部成交（如本期依赖） | 见 R-06；不可用则相关标准按阻塞处理 |
| P-07 | 仅 SimNow 账号；真实报单 1 手；不使用实盘 | 账户页/配置核对；证据中记录账号脱敏 |
| P-08 | 测试残留清理前已记录/导出 | 见 R-03；未导出不得清理 |
| P-09 | 测试库名含 `_test` | 任何删除性 fixture 之前核对 URL；禁止连生产库 |

## 2. Wave 1：账本地基

> 本批所有标准默认 P0；标注 P1 的仅在前端展示类出现。真实 CTP 项只在 SimNow 执行。

### W1-01 本笔成交量（M1）

- **对应问题**：M1 —— `trade.fill` 的 `filled_quantity` 是订单累计成交量，当前被当作本笔成交量落库。
- **优先级**：P0。
- **前置条件**：P-01、P-09；测试库可用；本项必测部分不依赖真实 CTP。
- **操作步骤**：
  1. 运行 `pytest tests/application/test_fill_writer.py -q`，确认新增/扩展用例覆盖：同一
     `order_id` 先收到 `Volume=1` 的成交，再收到 `Volume=2` 的成交（柜台累计 3）。
  2. 断言两次落库后 `trades` 两行 `quantity` 分别为 `1`、`2`；`orders.filled_quantity=3`；
     `SUM(trades.quantity)=3`。
  3. 可选真实项：在 SimNow 用 1 手活跃合约成交，查 `GET /api/trading/trades?account_id=<id>`
     与柜台成交明细，逐笔比较 `trades.quantity` 与柜台该笔 `Volume`。
- **通过判据**：
  - 单测退出码 0、`0 failed`；两行 `quantity` 精确等于 `1`、`2`，不得出现 `3,3` 或 `1,3`；
  - `SUM(trades.quantity) = orders.filled_quantity`；
  - 真实成交时，每一行 `trades.quantity` 与对应柜台 `Volume` 相等；对同一订单多笔成交，
    `SUM(trades.quantity)` 与柜台累计成交量相等。
- **所需证据**：`pytest -q` 输出（含实际用例名）；单测构造的成交输入与落库断言；
  可选真实项的 API JSON、SQL、柜台成交截图。
- **所属批次**：Wave 1。
- **依赖真实 CTP**：否（单测必测）；真实项可选，不作为本批门禁。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R1` + `R0`；若改了成交映射，
  追加 `R3-W1-01`（真实成交 1 手）。

### W1-02 trade_id 幂等（M16）

- **对应问题**：M16 —— 同一柜台 `trade_id` 重复回报（重启补拉、重复对账、网络重发）会重复插入成交。
- **优先级**：P0。
- **前置条件**：P-01、P-09；`trades` 上有柜台成交唯一键（字段名以迁移后 schema 为准，
  验收契约为 `trade_id` 或等价唯一键）。
- **操作步骤**：
  1. 单测向 `FillWriter.persist` 连续投递同一 `trade_id` 的成交 3 次，中间可改变 `ts`。
  2. SQL 查重：`SELECT trade_id, count(*) FROM trades GROUP BY trade_id HAVING count(*) > 1;`
  3. 真实项：启动 `trade_gateway`，成交 1 笔后连续重启/触发对账 3 次，复查 SQL 与
     `GET /api/trading/reconciliation?account_id=<id>`。
- **通过判据**：
  - 重复投递 3 次后 `trades` 只增加 1 行；查重 SQL 返回 `(0 rows)`；
  - `orders.filled_quantity` 不因重复回报增加；
  - 对账 `trade_diffs` 为空；
  - 真实项下重复重启 3 次，`trades` 行数不变。
- **所需证据**：单测输出；查重 SQL 与 `(0 rows)`；对账 JSON；真实项的重启日志与行数对比。
- **所属批次**：Wave 1。
- **依赖真实 CTP**：是（真实重复对账项）；单测必测，真实项可在 W2-11 一并执行。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R1` + `R0` + `R3-W1-02`；
  涉及迁移加 `MIG`。

### W1-03 OrderRef/FrontID/SessionID 落库（M3）

- **对应问题**：M3 —— `order_id` 是实例号 + 24 位 hash，不能当 `OrderRef`；订单表未存真实
  `OrderRef/FrontID/SessionID`，撤单与对账无法定位报单。
- **优先级**：P0。
- **前置条件**：P-01、P-03、P-04、P-05、P-07；真实 SimNow 激活账号；迁移已加三字段
  （字段名以迁移后 schema 为准，验收契约为 `order_ref/front_id/session_id`）。
- **操作步骤**：
  1. 启动 `trade_gateway`，确认日志出现登录成功与首次对账完成。
  2. 用 1 手限价单（价格远离市价，避免成交）下单，记录 `order_id`。
  3. 查 `GET /api/trading/orders?account_id=<id>&limit=20`，定位该订单，记录三字段。
  4. 查 SQL：`SELECT order_id, order_ref, front_id, session_id, status FROM orders WHERE order_id='<id>';`
  5. 重启 `trade_gateway`，等待一次对账，复查同一订单三字段与状态。
  6. 撤单/平仓测试单，避免残留挂单。
- **通过判据**：
  - 三字段均非空；`order_ref` 为纯数字且长度 1–12（以柜台回报为准）；
  - 三字段在重启后不变；
  - 对账 `order_diffs` 为空；
  - 若 `order_ref` 等于 `order_id` 后 12 位、且 `order_id` 为 hash，判失败（说明仍用错误对账键）。
- **所需证据**：API 订单 JSON；SQL 输出；重启前后日志；对账 JSON；撤单/平仓记录。
- **所属批次**：Wave 1。
- **依赖真实 CTP**：是（窗口：SimNow 7x24 16:00–09:00 或仿真交易时段）。
- **失败回派与回归要求**：回派 `backend`（字段落库）或 `ctp`（回报映射）。修复后重跑本项 +
  `MIG` + `R1` + `R0` + `R3-W1-03`。

### W1-04 对账键匹配（M3）

- **对应问题**：M3 —— 用 `order_id[-12:]` 当 `OrderRef` 对账永不匹配；撤单定位缺
  `FrontID+SessionID+OrderRef` 三件套。
- **优先级**：P0。
- **前置条件**：W1-03 通过；真实账号；至少两笔可区分订单（不同合约或方向）；可重启网关。
- **操作步骤**：
  1. 依次下两笔 1 手限价单（例如不同合约，或同合约不同方向但不下成锁仓；见 W1-10），
     记录两个 `order_id` 与两笔柜台 `OrderRef`。
  2. 调用 `GET /api/trading/reconciliation?account_id=<id>`，保存 `order_diffs/trade_diffs/position_diffs`。
  3. 重启网关并再次对账，确认两笔订单仍各自匹配，不串单。
  4. 单测构造两个 `order_id` 后 12 位相同、但 `OrderRef/FrontID/SessionID` 不同，断言
     `_match_order` 按三件套匹配到正确订单。
  5. 撤单/平仓清理测试单。
- **通过判据**：
  - 对账三类 `diffs` 均为空数组；
  - 两笔订单各自 `status/filled_quantity/avg_fill_price` 与柜台一致，0 串单；
  - 单测碰撞场景两笔订单均匹配正确；
  - 撤单请求使用三件套（日志或接口证据中可见三字段），柜台不返回「找不到相应报单」。
- **所需证据**：对账 JSON；两笔订单 SQL；单测输出；撤单日志/柜台截图。
- **所属批次**：Wave 1。
- **依赖真实 CTP**：是（两笔真实订单）；碰撞单测必测。
- **失败回派与回归要求**：回派 `backend`/`ctp`。修复后重跑本项 + `R1` + `R0` + `R3-W1-04`。

### W1-05 订单全生命周期投影：提交/挂单/成交（M2）

- **对应问题**：M2 —— 本地 `orders` 只在成交时由 `FillWriter` 写入；挂单、部分成交没有行或状态，
  无法回答「订单现在在哪」。
- **优先级**：P0。
- **前置条件**：P-01、P-03、P-04、P-05、P-07；真实 CTP；测试库；活跃合约。
- **操作步骤**：
  1. 下限价单 1 手，价格远离市价（例如当前价 ±5%，以不成交为准），记录 `order_id`。
  2. 立即查 `GET /api/trading/orders?account_id=<id>&limit=20` 与 SQL，确认订单行存在，
     状态为 `PENDING` 或 `SUBMITTED`，`filled_quantity=0`。
  3. 用外部终端或撤单后重新下可成交价，使订单成交；查订单状态与成交表。
  4. 单测构造 `OnRtnOrder` 状态序列（含 0/1/2/3/5 过渡）与 `OnRtnTrade`，断言状态迁移：
     未成交 → `PARTIAL`（0 < filled < quantity）→ `FILLED`（filled = quantity）。
  5. 清理挂单/持仓。
- **通过判据**：
  - 挂单阶段订单行存在且状态不是 `FILLED/CANCELLED/REJECTED`；
  - 全部成交后 `status=FILLED`、`filled_quantity=quantity`、`avg_fill_price>0`；
  - 部分成交时 `status=PARTIAL`、`0 < filled_quantity < quantity`；
  - 状态 `updated_at` 随时间递增，回退或乱序为失败；
  - 不得出现「成交后才有订单行、挂单阶段查不到」。
- **所需证据**：下单响应；挂单/成交两次 API JSON；SQL；单测输出；柜台截图。
- **所属批次**：Wave 1。
- **依赖真实 CTP**：是（挂单与成交）；`PARTIAL` 由单测必测。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R1` + `R0` + `R3-W1-05`。

### W1-06 订单全生命周期投影：撤单/拒单（M2）

- **对应问题**：M2 —— 撤单/拒单只在 Redis 广播，不落 `orders`；`OnRtnOrder` 状态 3/5 是过渡
  回报，不能直接置 `CANCELLED`。
- **优先级**：P0。
- **前置条件**：W1-05 通过；真实账号；外部终端可用（Q-06）或本期已提供系统撤单接口（Q-02）；
  测试库。
- **操作步骤**：
  1. 下限价挂单 1 手（远离市价），确认订单行存在。
  2. 用外部终端撤单（若本期提供 `POST /api/trading/orders/{order_id}/cancel`，改用该接口，
     并在证据中登记实际路径）。等待至少一个对账周期（≤60s）。
  3. 查 `GET /api/trading/orders?account_id=<id>` 与 SQL，确认 `status=CANCELLED`。
  4. 构造柜台拒单（例如通过外部终端发一笔会被柜台拒绝的报单；或单测模拟 `OnRtnOrder`
     `REJECTED` 回报），查 `reject_reason`。
  5. 单测覆盖状态 3/5 过渡回报：不得把 `3/5` 直接置为 `CANCELLED`。
  6. 清理残留挂单。
- **通过判据**：
  - 撤单后 `status=CANCELLED`、`filled_quantity=0`、`updated_at` 更新；
  - 拒单后 `status=REJECTED`、`reject_reason` 非空；
  - 状态 3/5 过渡回报不产生 `CANCELLED`；
  - 对账 `order_diffs` 为空。
- **所需证据**：撤单前后 API/SQL；外部终端撤单截图或系统撤单响应；拒单响应/回报；
  单测输出；对账 JSON。
- **所属批次**：Wave 1。
- **依赖真实 CTP**：是（撤单）；拒单允许单测覆盖。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R1` + `R0` + `R3-W1-06`。
- **备注**：若 Q-02 确认本期无系统撤单入口，本项以外部终端撤单为准，不因「系统不能撤单」判失败。

### W1-07 持仓查询独立通道（M6）

- **对应问题**：M6 —— `position_snapshot` 与消息消费共用 `_mp_queue`，`POSITION` 消息会被
  消费协程取走并丢弃，不能作为稳定持仓来源。
- **优先级**：P0。
- **前置条件**：P-01、P-03、P-04、P-05；真实 CTP；激活账号；有持仓或无持仓均可。
- **操作步骤**：
  1. 启动 `trade_gateway`，等待首次对账完成。
  2. 连续调用 `GET /api/trading/positions?account_id=<id>` 20 次，间隔 2s，保存每次
     `source/broker_available/broker_ok/broker_checked_at/broker_positions`。
  3. 同时执行 `"${COMPOSE[@]}" logs --since 10m trade_gateway | grep -E 'POSITION|持仓|丢弃'`。
  4. 单测模拟消息消费协程与持仓查询并发：构造 `POSITION` 消息被消费路径取走，断言独立
     查询仍能返回柜台持仓（不依赖被取走的消息）。
  5. 有持仓时抽查 1 个合约，与柜台持仓截图对照。
- **通过判据**：
  - 20/20 次请求返回 `source=BROKER`；有快照时 `broker_available=true`、`broker_checked_at`
    非空且单调不减；
  - 有持仓时 `broker_positions` 与柜台同合约同方向数量一致；无持仓时返回空列表且
    `broker_ok=true`；
  - 日志中无「POSITION 消息被消费协程丢弃/吞掉」类告警；
  - 单测证明持仓查询不依赖共享消费队列。
- **所需证据**：20 次响应汇总表（时间/checked_at/source/数量）；Redis
  `GET autotrade:trade:broker_positions:<id>`；日志；单测输出；柜台截图。
- **所属批次**：Wave 1。
- **依赖真实 CTP**：是（窗口：SimNow 7x24 16:00–09:00 或仿真交易时段）。
- **失败回派与回归要求**：回派 `backend`/`ctp`。修复后重跑本项 + `R1` + `R0` + `R3-W1-07`。
- **备注**：不得用「最终持仓数正确」替代独立通道证据；本项要证明的是查询本身稳定。

### W1-08 重启同步（M4）

- **对应问题**：M4 —— 网关重启期间柜台发生的成交/撤单没有回填，本地订单与持仓停留在旧状态。
- **优先级**：P0。
- **前置条件**：W1-03/W1-04 通过；真实账号；外部终端可用（Q-06）；可停/启网关；安全仓位。
- **操作步骤**：
  1. 记录本地基准：`GET /api/trading/orders|trades|positions?account_id=<id>`，保存 JSON。
  2. 停 `trade_gateway`：`"${COMPOSE[@]}" --profile trade stop trade_gateway`。
  3. 在外部终端对同一账号下 1 手限价单并撤单（或成交 1 手，按风险最小选择），记录柜台
     `order_id/OrderRef/trade_id` 与时间。
  4. 启动网关，等待 ≤180s（3 个对账周期）。
  5. 查本地 orders/trades/positions 与对账结果；重复一次停/启，验证幂等。
- **通过判据**：
  - 停机期间的柜台订单/成交/撤单在本地出现，状态与柜台一致；
  - `positions` 与柜台一致（锁仓语义按决策 B，见 W1-10/W2-04）；
  - `trades` 无重复 `trade_id`；对账 `position/order/trade_diffs` 均为空；
  - 第二次重启后行数与状态不再变化（幂等）。
- **所需证据**：停/启时间与日志；外部终端操作截图；本地 API/SQL 前后对比；对账 JSON。
- **所属批次**：Wave 1。
- **依赖真实 CTP**：是（外部终端 + 真实柜台）。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R1` + `R0` + `R3-W1-08`；
  若复用修复通道代码，追加 W2-11 证据。

### W1-09 保护单与对账解耦（M5）

- **对应问题**：M5 —— 保护单被 `session.reconciled` 门控；对账未通过时止损/止盈一起停，
  保护单失效。
- **优先级**：P0。
- **前置条件**：P-01、P-09；单测必测；真实持仓可选。
- **操作步骤**：
  1. 单测构造 `session.reconciled=False`、保护单 `ARMED`、行情 tick 触发价格。
  2. 运行保护单检查，断言平仓执行器被调用 1 次、下单数量=保护单剩余量、保护单状态迁移
     （`TRIGGERED`/`EXECUTED`，以交付状态机为准）。
  3. 同一场景下发起普通开仓，断言仍被「对账未通过」拒绝（解耦只针对保护单/只减仓）。
  4. 再跑一次相同 tick，断言不重复触发（幂等）。
  5. 可选真实项：有持仓时制造对账失败并触发保护单；若不安全，只做单测并记录原因。
- **通过判据**：
  - 对账失败时保护单仍触发，平仓订单数量正确；
  - 普通开仓仍被拒；
  - 重复触发 0 次重复平仓；
  - 保护单状态、`executed_order_id`、`error` 字段符合状态机。
- **所需证据**：单测输出（含用例名）；保护单 SQL/API；日志；可选真实项证据。
- **所属批次**：Wave 1。
- **依赖真实 CTP**：否（单测必测）；真实项可选。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R1` + `R0`；真实项变更加
  `R3-W1-09`（可选）。

### W1-10 应用层禁止锁仓（决策 B，无 M 编号）

- **对应问题**：决策 B —— 应用层禁止锁仓：有反向持仓时不允许开反向仓，必须先平；本地继续
  净额投影；CTP 柜台仍可能双向持仓，本项不改造柜台双向。
- **优先级**：P0。
- **前置条件**：P-01、P-03、P-04、P-05；真实账号可选；单测必测；有 1 手多/空持仓。
- **操作步骤**：
  1. 单测：构造 LONG 持仓 1 手，提交 `SHORT OPEN` 1 手，断言拒绝；再提交 `SHORT CLOSE`
     1 手，断言允许。
  2. 单测：对策略入口（SDK/组合裁决）重复相同场景，断言同样拒绝反向开仓。
  3. 真实项：先开 LONG 1 手（或使用已有 1 手多仓），提交 `SHORT OPEN` 1 手，记录 API 响应；
     再提交 `SHORT CLOSE` 1 手，确认可平。
  4. 查 `GET /api/trading/positions?account_id=<id>`，确认本地没有新增空头腿。
  5. 清理持仓。
- **通过判据**：
  - 反向开仓返回 4xx（400 或 409），`detail` 含「锁仓」或明确说明「已有反向持仓，需先平」；
  - 本地 `local_positions` 不新增反向腿；柜台不新增反向持仓；
  - 反向平仓成功，数量与持仓匹配；
  - 不得出现「先开反向再自动抵消」的绕过路径。
- **所需证据**：API 响应；SQL/positions JSON；柜台截图；单测输出（手动与策略两个入口）。
- **所属批次**：Wave 1。
- **依赖真实 CTP**：是（真实反向开仓拒绝）；单测必测。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R1` + `R0` + `R3-W1-10`。
- **备注**：柜台双向持仓的合并/转换不在本期（见 NG-05）；发现柜台双向只记录，不判代码失败。

## 3. Wave 2：账号与柜台同步

> 本批所有标准默认 P0。M8/M12 的分工按调研结论拆分：M8 取读链路/投影隔离，
> M12 取日切/结算/策略恢复隔离；若编号含义不同，以主 agent 调研表为准调整，验收内容不变（Q-01）。

### W2-01 读链路 account_id 隔离（M8）

- **对应问题**：M8 —— `orders/trades/positions/settlements` 读接口与投影在多账号下可能返回
  其他账号数据，或聚合时混算。
- **优先级**：P0。
- **前置条件**：P-01、P-09；测试库；A/B 两个账号的测试数据（真实双账号可选，见 Q-04）。
- **操作步骤**：
  1. 在测试库为 A/B 各构造 1 笔订单、1 笔成交、1 条保护单、1 条结算记录（可用单测 fixture
     或测试库 SQL；不得写入 dev 生产库）。
  2. 分别调用：
     - `GET /api/trading/orders?account_id=A`
     - `GET /api/trading/trades?account_id=A`
     - `GET /api/trading/positions?account_id=A`
     - `GET /api/trading/account-summary?account_id=A`
     - `GET /api/trading/settlements?account_id=A`（若本期接口新增该参数，见 Q-09）
  3. B 账号重复一次；普通用户账号再调用一次，确认只能看到本人账号。
  4. SQL 跨账号检查：订单/成交/保护单/结算按 `account_id` 分组，确认无一条记录同时出现在
     A、B 的响应中。
- **通过判据**：
  - A 的响应中 B 的 `order_id/trade_id/protective_id/settlement source` 数量为 0；
  - A 的 `account-summary` 的 `equity/realized/unrealized` 只由 A 的成交推导；与手工按 A
    数据计算结果误差 ≤0.01 元；
  - 普通用户跨 owner 查询返回 404/403，不得返回他人数据；
  - SQL 跨账号 JOIN 计数为 0。
- **所需证据**：A/B 两组 API JSON；SQL 分组结果；单测输出；普通用户响应。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：否（测试库/单测）；真实双账号可选。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `MIG` + `R1` + `R0`；涉及接口
  参数变更追加 `R2` 对应前端用例（若已进入 Wave 3）。

### W2-02 日切/结算/策略恢复按账号隔离（M12）

- **对应问题**：M12 —— `settlement._local_positions`、`day_roll`、`load_runtime_payload`
  不带 `account_id`，多账号会混算日切、结算与策略恢复。
- **优先级**：P0。
- **前置条件**：P-01、P-09；A/B 测试数据；日切可手动触发（单测或测试库脚本），无需等到 21:00。
- **操作步骤**：
  1. 为 A/B 构造不同持仓与成交（数量、价格、盈亏可区分）。
  2. 触发一次日切（单测调用或测试库脚本），查 `daily_pnl`：
     `SELECT account_id, instance_id, date, realized, unrealized, equity FROM daily_pnl ORDER BY account_id;`
  3. 用 A 的结算数据调用结算导入/对账，检查 `diff_summary` 只包含 A 的持仓。
  4. 调用策略恢复载荷（单测 `load_runtime_payload(account_id=A)` 或等价入口），断言只返回
     A 的持仓/实例。
  5. 重复日切一次，验证同一交易日幂等。
- **通过判据**：
  - `daily_pnl` 按 `account_id` 分行；A 的 `equity/realized/unrealized` 与手工按 A 数据计算
    误差 ≤0.01 元，B 数据参与度为 0；
  - A 的结算 diff 不含 B 的合约/数量；
  - 策略恢复只加载 A 的持仓/实例，B 的持仓数量为 0；
  - 同一交易日重复日切不新增重复行（唯一键/幂等）。
- **所需证据**：`daily_pnl` SQL；结算 `diff_summary` JSON；单测输出；日切日志。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：否（单测/测试库）；真实日切可选。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `MIG` + `R1` + `R0`；真实日切
  观察追加 `R3-W2-02`（可选，按 21:00 窗口）。

### W2-03 今昨仓投影：平今/平昨（M10/M11）

- **对应问题**：M10/M11 —— `project_trades` 忽略成交 `offset`，平仓总是先扣昨仓；SHFE 平今
  投影会与柜台相反，今昨仓展示错误。
- **优先级**：P0。
- **前置条件**：P-01、P-09；单测必测；真实平今可选/门禁项。
- **操作步骤**：
  1. 单测构造 SHFE 合约：今日开仓 2 手 → `CLOSE_TODAY` 1 手，断言 `today=1, yesterday=0`。
  2. 单测构造昨日仓 1 手 + 今日仓 1 手 → `CLOSE_YESTERDAY` 1 手，断言 `yesterday=0, today=1`。
  3. 单测构造非 SHFE 合约平仓，按交易所规则（先昨后今或单笔 CLOSE）断言不误扣今仓。
  4. 真实项：SHFE 活跃合约开仓 1 手，立即平今 1 手；查本地 `positions` 与柜台
     `TodayPosition/YdPosition`。
  5. 清理持仓。
- **通过判据**：
  - 单测逐字段精确：平今不扣昨、平昨不扣今；`today+yesterday` 与成交净量一致；
  - 真实项本地 `today_quantity/yesterday_quantity` 与柜台同合约同方向字段一致；
  - 不得出现平今后昨仓减少、或平昨后今仓减少；
  - 平仓成交的 `offset` 在 `trades` 中可追溯（CLOSE_TODAY/CLOSE_YESTERDAY/CLOSE）。
- **所需证据**：单测输出；`trades.offset` SQL；`positions` API JSON；柜台持仓截图。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：是（真实平今项）；单测必测。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R1` + `R0` + `R3-W2-03`；
  涉及迁移加 `MIG`。

### W2-04 柜台今昨仓核对与双向持仓口径（M10/M11）

- **对应问题**：M10/M11 —— 本地净额投影与柜台双向持仓的今昨仓展示口径未定义，容易把
  「柜台双向」误判为本地错误。
- **优先级**：P0。
- **前置条件**：W2-03 通过；真实账号；有持仓；可选外部终端制造双向持仓。
- **操作步骤**：
  1. 查 `GET /api/trading/positions?account_id=<id>`，保存 `local_positions` 与
     `broker_positions`。
  2. 按 `(contract, direction)` 逐项比较 `quantity/today_quantity/yesterday_quantity`。
  3. 若柜台存在同合约双向持仓（外部终端制造，或已有），记录本地净额与柜台两行。
  4. 再查一次柜台持仓截图，确认比较基准一致。
- **通过判据**：
  - 非双向场景：本地与柜台三字段 0 差异；
  - 双向场景：本地只保留净方向，数量等于 `abs(多头总量 - 空头总量)`；柜台双向行保留；
    差异逐项标注「符合决策 B」，不得判代码失败；
  - 若本地出现双向行（同一合约同时 LONG/SHORT），判失败（违反本地净额投影）；
  - 今昨仓在净额方向上与柜台对应方向字段一致。
- **所需证据**：`local_positions/broker_positions` JSON；逐项对照表；柜台截图；双向说明。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：是（真实持仓）；双向场景可选。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R3-W2-04`；不涉及前端。

### W2-05 equity 取 Balance（M9）

- **对应问题**：M9 —— 结算快照/账户摘要把 `Available` 当客户权益，展示的 `equity` 偏小。
- **优先级**：P0。
- **前置条件**：P-01、P-03、P-04；真实 CTP；可以读取 Redis 柜台快照；单测。
- **操作步骤**：
  1. 单测构造柜台资金快照 `Balance=100000.00`、`Available=80000.00`，调用账户摘要/结算
     快照组装逻辑，断言 `equity=100000.00`、`available=80000.00`。
  2. 真实项：`GET autotrade:trade:broker_positions:<id>`，记录 `account.Balance/Available`；
     调用 `GET /api/trading/account-summary?account_id=<id>`。
  3. 对照柜台截图/资金查询界面。
- **通过判据**：
  - `equity` 等于 `Balance`（精确到 0.01 元，Q-16）；
  - `available` 等于 `Available`；
  - 当 `Balance != Available` 时，`equity` 不得等于 `Available`；
  - `source=BROKER`；`risk_ratio=margin_used/equity`（equity>0）；
  - 日终结算快照写入的 `equity` 同样取 `Balance`，不得取 `Available`。
- **所需证据**：单测输出；Redis JSON；API JSON；柜台截图；结算记录 `diff_summary.equity`。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：是（真实账户快照）；单测必测。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R1` + `R0` + `R3-W2-05`。

### W2-06 MARKET 单追价（M7）

- **对应问题**：M7 —— SHFE/SimNow 不支持市价单，MARKET 语义未落为 LIMIT 追价时可能挂死、
  超量成交或长期残留挂单。
- **优先级**：P0。
- **前置条件**：P-01、P-03、P-04、P-05、P-07；真实 CTP；活跃合约；1 手。
- **操作步骤**：
  1. 下 `price_type=MARKET`、1 手开仓单，记录 `order_id` 与时间。
  2. 观察 30s：查 orders/trades、日志、柜台活动单。
  3. 若 30s 未终结，记录实际状态、追价次数/间隔、柜台活动单，然后人工撤单。
  4. 检查是否产生超量成交（`filled_quantity > quantity`）或重复订单。
- **通过判据**：
  - 30s 内订单进入终态：`FILLED` 或 `CANCELLED/REJECTED`；
  - `filled_quantity ≤ quantity`，不得超量；
  - 无残留活动挂单（柜台与本地均为 0）；
  - 日志含追价/撤单/重发记录，次数与间隔可追溯；
  - 若产品选择「不支持市价单」，接口返回明确 4xx 且不下单，也判通过（需 Q-08 确认）。
- **所需证据**：下单响应；30s 内状态轮询；日志；柜台活动单截图；成交 SQL。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：是（窗口：SimNow 7x24 或仿真交易时段）。
- **失败回派与回归要求**：回派 `backend`/`ctp`。修复后重跑本项 + `R3-W2-06` + `R1`；追价参数
  变更需重跑本项。

### W2-07 手续费（M17）

- **对应问题**：M17 —— 手续费未正确落库或未与结算单核对，`trades.commission` 长期为 0。
- **优先级**：P0。
- **前置条件**：P-01、P-09；单测；真实结算单/资金流水；手续费数据源按 Q-03。
- **操作步骤**：
  1. 单测：给定成交手续费输入，断言 `trades.commission` 落库值与输入一致；缺失时不得
     默认为 0 而不记录。
  2. 真实项：完成 1 笔开仓 + 1 笔平仓（或使用已有成交），导出当日结算单/资金流水。
  3. SQL：`SELECT o.order_id, t.trade_id, t.quantity, t.commission FROM trades t JOIN orders o
     ON o.id=t.order_pk WHERE o.account_id=<id> ORDER BY t.id DESC LIMIT 20;`
  4. 比较 `SUM(trades.commission)` 与结算单手续费（或资金账户 `Commission` 差额）。
  5. 若柜台可提供逐笔手续费，再逐笔对照。
- **通过判据**：
  - 单测透传/计算正确；
  - 真实汇总口径：`SUM(trades.commission)` 与结算单手续费差额 ≤0.01 元（Q-03/Q-16）；
  - 逐笔口径（若数据可得）：逐笔 `commission` 与柜台逐笔值相等；
  - 不得全部为 0（除非书面确认柜台数据源不可得，并记录原因）；
  - 手续费不参与成交量/持仓数量计算。
- **所需证据**：单测输出；SQL；结算单截图/CSV；资金账户 `Commission` 前后值。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：是（汇总核对）；单测必测。
- **失败回派与回归要求**：回派 `backend`/`ctp`。修复后重跑本项 + `R1` + `R0` + `R3-W2-07`。
- **备注**：CTP 成交回报若不含逐笔手续费，按 Q-03 结论执行；未确认前允许汇总口径，逐笔为可选。

### W2-08 查询错误处理（M14）

- **对应问题**：M14 —— CTP 查询回报错误（`pRspInfo.ErrorID != 0`）被当成空结果，可能清空
  本地持仓/订单或让对账误判通过。
- **优先级**：P0。
- **前置条件**：P-01、P-09；单测；真实错误场景可选。
- **操作步骤**：
  1. 单测模拟 `OnRspQryOrder/OnRspQryTrade/OnRspQryInvestorPosition` 返回 `ErrorID != 0`
     和 `ErrorMsg`。
  2. 断言对账状态进入错误态（`ok=false`、`status=error` 或等价）、报单被拒绝、本地
     orders/trades/positions 行数不变。
  3. 单测恢复下一次查询成功，断言状态回到 ready。
  4. 可选真实项：错误前置/断线后观察日志与状态；不得在交易时段故意破坏生产连接。
- **通过判据**：
  - 查询错误时 `ok=false`，`diffs` 或错误字段含 `ErrorID/ErrorMsg`；
  - 报单被拒（fail-closed），不得 fail-open；
  - 本地行数不变，不得把空结果当「无持仓/无订单」覆盖；
  - 日志含 `ErrorID` 与 `ErrorMsg` 关键字；
  - 恢复后下一次查询成功，状态 ready。
- **所需证据**：单测输出；对账状态 JSON/Redis；日志；本地行数前后 SQL。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：否（单测必测）；真实错误场景可选。
- **失败回派与回归要求**：回派 `backend`/`ctp`。修复后重跑本项 + `R1` + `R0`。

### W2-09 对账状态按账号（M22）

- **对应问题**：M22 —— 对账状态写全局单键 `trade:reconcile`，A 账号失败会阻断 B 账号报单，
  或 A 的成功掩盖 B 的失败。
- **优先级**：P0。
- **前置条件**：P-01、P-09；Redis 可写；单测；真实双账号可选（Q-04）。
- **操作步骤**：
  1. 单测/集成：构造 A 对账失败、B 对账成功，断言 B 的 `session.reconciled=true` 且 B 可
     报单，A 仍被拒绝。
  2. Redis 手工写入两个账号状态（或由网关写入）：
     `autotrade:trade:reconcile:<A>`、`autotrade:trade:reconcile:<B>`。
  3. 调用 `GET /api/trading/reconciliation?account_id=<A>` 与 `<B>`，比较返回。
  4. 检查旧全局键是否仍存在；若存在，确认它不再作为唯一判定来源。
- **通过判据**：
  - A/B 返回各自 `status/ok/diffs/checked_at`，0 串；
  - A 失败时 B 可报单；B 失败时 A 不受影响；
  - 旧全局键不覆盖按账号键；
  - 权限符合 Q-09（管理员/普通用户）。
- **所需证据**：单测输出；Redis 两个 key 的 `GET`；API 两组 JSON；报单/拒绝日志。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：否（单测/Redis）；真实双账号可选。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R1` + `R0`；接口参数变更追加
  `R2`（Wave 3 相关）。
- **备注**：接口参数与 Redis 键名为验收契约；若交付使用其他命名，必须在证据索引登记映射，
  判据不变。

### W2-10 318/331 两行保留与单激活（M30）

- **对应问题**：M30 —— 同一 SimNow `user_id=278266` 的不同前置在 `trade_accounts` 有两行
  （调研编号 318/331）；决策为保留两行、不合并、不迁移历史、不做大改。
- **优先级**：P0（数据/运行态确认，不是代码改造）。
- **前置条件**：P-01；DB 可查；不执行合并/删除/历史 `account_id` 迁移。
- **操作步骤**：
  1. 执行：
     `SELECT id, owner_id, broker_id, user_id, trade_front, is_active, last_test_ok
      FROM trade_accounts WHERE user_id='278266' ORDER BY id;`
  2. 记录实际行号、owner、前置、激活状态；确认两行均存在。
  3. 若同一 owner 且两行同时 `is_active=true`，调用
     `POST /api/accounts/<保留行>/activate`，确认另一行变为 `false`。
  4. 若两行 owner 不同（Q-10），记录双激活现象与操作约定：同一时间只手工激活一行；
     不新增硬代码约束、不改历史数据。
  5. 在本文档「运行态确认记录」与 `docs/agents/product.md` 当前阶段中标注两行关系。
- **通过判据**：
  - 两行仍存在；`owner_id/broker_id/user_id/trade_front` 未被修改；无迁移合并；
  - 同一时间最多一行 `is_active=true`；若曾双激活，记录偏差与处理时间；
  - 文档标注完成；
  - 不因两行存在判代码失败。
- **所需证据**：SQL 输出（两行完整字段）；账户页截图；activate 响应；操作记录。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：否。
- **失败回派与回归要求**：不是代码回派项；若发现代码误合并/误删，回派 `backend` 并升级 P0。
  修复/处理后重跑 SQL，不改动历史 `account_id`。

### W2-11 CTP→本地修复通道：启动/重连（M4 配套）

- **对应问题**：CTP→本地修复通道（无独立 M 编号；关联 M4/M6/M8/M10/M12）—— 启动/重连时
  未执行 `ReqQryOrder + ReqQryTrade + ReqQryInvestorPosition` 的幂等 upsert，停机期间差异
  无法补齐。
- **优先级**：P0。
- **前置条件**：W1-03/W1-04 通过；真实账号；外部终端；可停/启网关；P-01。
- **操作步骤**：
  1. 停 `trade_gateway`；用外部终端在激活账号成交 1 笔或撤单 1 笔，记录柜台标识。
  2. 启动网关；抓取日志中三类查询的发起/完成记录（`ReqQryOrder`、`ReqQryTrade`、
     `ReqQryInvestorPosition` 或交付登记的中文等价关键字）。
  3. 等待 ≤180s；查 orders/trades/positions 与对账结果。
  4. 再重启 2 次，重复查行数与 `trade_id` 唯一性。
- **通过判据**：
  - 日志可证明三类查询均执行并完成（不是只查持仓）；
  - 停机期间数据补齐；状态与柜台一致；
  - `trades` 无重复 `trade_id`；对账 `diffs` 为空；
  - 连续 3 次重启结果一致（幂等）。
- **所需证据**：日志关键字与时间线；外部终端截图；API/SQL；对账 JSON；重复重启行数对比。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：是（外部终端 + 真实柜台）。
- **失败回派与回归要求**：回派 `backend`/`ctp`。修复后重跑本项 + W1-08 + `R3-W2-11` +
  `R1` + `R0`。

### W2-12 CTP→本地修复通道：切换账号（M8/M12 配套）

- **对应问题**：CTP→本地修复通道（无独立 M 编号；关联 M8/M12）—— 切换激活账号时，新账号的
  订单/成交/持仓未从柜台补齐，或旧账号数据写入新账号。
- **优先级**：P0。
- **前置条件**：W2-11 通过；A/B 两账号（真实或测试库，Q-04）；外部终端；P-03。
- **操作步骤**：
  1. 激活 A；外部终端在 A 成交 1 笔，记录柜台标识。
  2. 切换到 B（`POST /api/accounts/<B>/activate`）；再切回 A；每次等待 ≤180s。
  3. 查 A/B 的 orders/trades/positions 与 `account_id`；重复切换 2 次。
  4. 检查网关日志中切换后是否触发三类查询。
- **通过判据**：
  - 切回 A 后 A 的外部成交补齐；B 的响应中 A 的记录数为 0；
  - 所有 A 的 trades/orders `account_id=A`，0 条写入 B；
  - 每次切换 ≤180s 完成；重复 2 次结果一致；
  - 旧账号 5 分钟 drain 窗口行为符合项目约定（不新报单、延迟成交可收）。
- **所需证据**：切换请求/响应；A/B API JSON；SQL `account_id` 检查；日志；外部终端截图。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：是（真实双账号可选；不可用则测试库+单测替代并记录）。
- **失败回派与回归要求**：回派 `backend`。修复后重跑本项 + `R3-W2-12` + `R1` + `R0`。

### W2-13 CTP→本地修复通道：平仓前查询（M6/M10 配套）

- **对应问题**：CTP→本地修复通道（无独立 M 编号；关联 M6/M10/M11）—— 平仓前未查询柜台持仓，
  本地无记录时误判「可平量不足」，或按本地旧数据平错方向/数量。
- **优先级**：P0。
- **前置条件**：W2-11 通过；真实账号；外部终端；安全持仓（1 手）；P-05。
- **操作步骤**：
  1. 用外部终端在 A 开 1 手多仓（或使用已有持仓），使本地 `local_positions` 暂时为 0/旧值。
  2. 从本系统发起 `POST /api/trading/orders`，`offset=CLOSE`、`quantity=1`，
     记录时间与响应。
  3. 查日志：平仓前应出现 `ReqQryInvestorPosition`（或等价查询）及柜台持仓结果。
  4. 查成交/持仓：柜台持仓减少 1；本地订单/成交/持仓补齐。
  5. 构造查询失败场景（单测或断开前置），断言平仓被拒绝（fail-closed），不得按本地 0 误判。
- **通过判据**：
  - 平仓前发生柜台持仓查询，日志/时序可证明；
  - 可平量 ≥1；平仓成功 1/1；柜台持仓减少 1；
  - 查询失败时返回 4xx 且不报单，不得误平或静默成功；
  - 本地 `orders/trades/positions` 与柜台一致。
- **所需证据**：下单响应；日志时序；柜台截图；API/SQL；单测失败场景。
- **所属批次**：Wave 2。
- **依赖真实 CTP**：是（外部终端建仓 + 真实平仓）。
- **失败回派与回归要求**：回派 `backend`/`ctp`。修复后重跑本项 + `R3-W2-13` + `R1` + `R0`。

## 4. Wave 3：前端

> 前端验收以 E2E 为主、接口契约为辅。E2E 在独立 Playwright 容器执行，禁止在 frontend
> 容器安装浏览器。spec 文件名/testid 契约见 Q-05；若交付命名不同，必须在证据索引登记映射，
> 判据不变。测试账号/数据必须使用 E2E 专用用户，不得使用 SimNow 真实凭证造 UI 数据。
> E2E 所需的两账号/保护单/结算测试数据必须由 frontend/test 提供幂等播种脚本或测试库 SQL；
> 若截至本批执行时仍未提供，W3-01/W3-02/W3-06/W3-07 标 BLOCKED（Q-05），不得用真实账号
> 数据代替。

### W3-01 账户上下文强制化

- **对应问题**：Wave 3 —— 无 `activeId` 时前端仍可能发不带 `account_id` 的请求，后端缺省语义是
  「本人全部账号」，造成跨账号数据展示；保护单页还存在 `accounts[0]` 回退。
- **优先级**：P0（跨账号数据展示）。
- **前置条件**：Q-05 的 E2E 账号/账号数据；两个交易账号；至少一个场景无激活账号；
  页面 `/dashboard`、`/protective-orders`、`/settlements`、`/market/:symbol`。
- **操作步骤**：
  1. 用 E2E seed 创建两账号（不连接真实 CTP）；全部不激活。
  2. 依次打开上述页面，记录 Network 请求与页面空态；确认保护单创建/下单按钮状态。
  3. 激活 A，重复上述页面；记录请求 query 与页面数据。
  4. 断言不带 `account_id` 的交易类请求为 0；有激活账号时所有交易请求带 `account_id=A`。
- **通过判据**：
  - 无激活账号：页面显示明确的「未激活交易账号」空态（testid 登记），交易类请求 0 条
    不带 `account_id`；保护单创建/下单按钮禁用或引导到账号页；
  - 有激活账号：`positions/orders/trades/account-summary/protective-orders/settlements`
    请求均带 `account_id=A`；
  - 不存在 `accounts[0]` 式回退（通过行为断言：无激活账号时不自动选择第一个账号）；
  - 无未捕获控制台错误。
- **所需证据**：Playwright trace/截图；Network 请求列表；E2E spec；页面 testid 截图。
- **所属批次**：Wave 3。
- **依赖真实 CTP**：否（E2E 测试账号）。
- **失败回派与回归要求**：回派 `frontend`。修复后重跑本项 + `R2` + `R0`；若后端接口参数
  调整，追加 W2-01。

### W3-02 切换账号清空与竞态防护

- **对应问题**：Wave 3 —— 切换账号只广播事件、旧 store 不清空，旧响应可能覆盖新账号数据，
  出现「新账号名 + 旧数据」。
- **优先级**：P0。
- **前置条件**：两个账号 A/B；E2E 可拦截/延迟请求；A/B 数据可区分（持仓/摘要至少一个字段不同）。
- **操作步骤**：
  1. 打开 `/dashboard`，等 A 数据加载完成。
  2. 用 Playwright `route` 延迟 A 的 `/api/trading/positions` 或 `/account-summary` 响应 2s。
  3. 切换到 B，断言旧数据立即清空/进入 loading（不得保留 A 的持仓/摘要）。
  4. 放行 B 响应；再放行 A 的延迟响应，断言页面仍为 B 数据。
  5. 连续切换 A/B 5 次，检查无串数据、无请求风暴（每次切换一组请求）。
- **通过判据**：
  - 切换瞬间 A 的数据不可见（清空或 loading），不得继续展示旧账号数据；
  - A 的延迟响应返回后 B 数据不被覆盖；最终页面数据全部属于 B；
  - 连续 5 次切换 0 串数据；每切换请求组数 ≤1（无重复刷新风暴）；
  - 无未捕获控制台错误。
- **所需证据**：Playwright trace/视频；延迟请求与最终 DOM 断言；截图；E2E spec。
- **所属批次**：Wave 3。
- **依赖真实 CTP**：否。
- **失败回派与回归要求**：回派 `frontend`。修复后重跑本项 + `R2`。

### W3-03 失败三态（loading/empty/error）

- **对应问题**：Wave 3 —— `Promise.all` 任一失败会静默保留旧数据或空表，用户不知道数据失败。
- **优先级**：P1（不直接影响账本，但影响无人值守判断）。
- **前置条件**：E2E route 可注入 500/超时；页面 `/dashboard`、`/protective-orders`、`/settlements`。
- **操作步骤**：
  1. 拦截 `/api/trading/account-summary` 返回 500，打开 `/dashboard`。
  2. 断言页面在 3s 内显示错误提示与重试入口；旧数据若保留必须有「过期/错误」标识。
  3. 点击重试并放行请求，断言恢复成功数据。
  4. 拦截 `/api/trading/positions` 超时；返回空数组；分别断言错误态与空态可区分。
- **通过判据**：
  - loading、empty、error 三态视觉/文本可区分；
  - 错误 3s 内可见；重试 1 次后恢复；
  - 失败时不得静默保留旧数据且无任何标识；
  - 无未捕获控制台错误。
- **所需证据**：三态截图；trace；E2E 断言日志。
- **所属批次**：Wave 3。
- **依赖真实 CTP**：否。
- **失败回派与回归要求**：回派 `frontend`。修复后重跑本项 + `R2`。

### W3-04 来源与新鲜度展示

- **对应问题**：Wave 3 —— 持仓来源（BROKER/LOCAL）与快照时间未统一展示，用户无法判断
  数据是否陈旧；`LOCAL` 容易被误当柜台权威。
- **优先级**：P0（交易决策依据）。
- **前置条件**：可写 Redis 快照（测试账号）；页面 `/dashboard`、`/market/:symbol`；
  阈值按 Q-07（建议 180s，与后端快照 TTL 一致）。
- **操作步骤**：
  1. 写入 `autotrade:trade:broker_positions:<id>`，`checked_at=now`、`ok=true`；打开页面，
     记录来源标签与时间。
  2. 将 `checked_at` 改为 `now-181s`（或删除 key），刷新页面，记录来源/陈旧提示。
  3. 恢复新快照，刷新，确认回到 BROKER/新鲜。
  4. 断网/接口失败场景下确认不会把 LOCAL 标成 BROKER。
- **通过判据**：
  - `BROKER` 快照 <180s：显示 BROKER 与 `broker_checked_at`（时间误差 ≤60s）；
  - 快照 >180s 或缺失：显示 LOCAL/陈旧标识，不得显示为柜台权威；
  - 恢复快照后标签正确切换；
  - 失败场景不误标来源。
- **所需证据**：Redis 快照 JSON；页面截图（两种状态）；E2E 文本断言。
- **所属批次**：Wave 3。
- **依赖真实 CTP**：否（测试快照）；真实快照可选。
- **失败回派与回归要求**：回派 `frontend`。修复后重跑本项 + `R2`；阈值变更同步 Q-07。

### W3-05 可平量以后端为准

- **对应问题**：Wave 3 —— 前端自算持仓/可平量，本地无外部终端成交时显示 0，导致无法平仓。
- **优先级**：P0。
- **前置条件**：真实账号 + 外部终端（或 Redis 柜台快照模拟）；页面 `/market/:symbol`；
  1 手持仓；Q-06。
- **操作步骤**：
  1. 外部终端开 1 手多仓，使本地 `local_positions` 为 0 或旧值。
  2. 打开 `/market/:symbol` 平仓面板，读取可平量显示。
  3. 对照 `GET /api/trading/positions?account_id=<id>` 的 `broker_positions` 数量。
  4. 提交 1 手平仓，确认成交；清理。
- **通过判据**：
  - 页面可平量 = 后端 `broker_positions` 数量（0 差异）；
  - 本地投影为 0 时按钮仍可用（只要柜台有仓）；
  - 平仓 1/1 成功，柜台持仓减少 1；
  - 前端不得展示自算值或本地投影值作为可平量。
- **所需证据**：页面截图；API JSON；成交/持仓 SQL；柜台截图。
- **所属批次**：Wave 3。
- **依赖真实 CTP**：是（真实平仓）；仅展示验证可用 Redis 快照替代。
- **失败回派与回归要求**：回派 `frontend`/`backend`。修复后重跑本项 + `R2` + `R3-W3-05`。

### W3-06 保护单跟随激活账号

- **对应问题**：Wave 3 —— 保护单页默认 `activeId ?? accounts[0]`，切换账号后列表不跟随，
  可能在错误账号下创建保护单。
- **优先级**：P0。
- **前置条件**：两个账号；A/B 各 1 条 ARMED 保护单测试数据；E2E；页面 `/protective-orders`。
- **操作步骤**：
  1. 激活 A，打开保护单页，记录列表与创建请求的 `account_id`。
  2. 切换到 B，刷新/自动刷新，记录列表。
  3. 在 B 下点击创建，断言请求 `account_id=B`；取消。
  4. 取消全部激活，打开页面，确认创建禁用/空态。
- **通过判据**：
  - A 列表只含 A 的保护单，B 只含 B；跨账号行数 0；
  - 切换 2 次无旧账号行残留；
  - 创建请求 `account_id=activeId`；无激活账号时禁止创建；
  - 不出现 `accounts[0]` 回退。
- **所需证据**：页面截图；API 请求/响应；保护单 SQL；E2E spec。
- **所属批次**：Wave 3。
- **依赖真实 CTP**：否（保护单测试数据）。
- **失败回派与回归要求**：回派 `frontend`。修复后重跑本项 + `R2` + W2-01（接口过滤）。

### W3-07 结算跟随激活账号

- **对应问题**：Wave 3 —— 结算页 `list()` 不带 `account_id`，展示全部账号结算记录；导入也未
  绑定激活账号。
- **优先级**：P0（跨账号数据展示）。
- **前置条件**：两个账号；A/B 各 1 条 `source=ctp:A`/`ctp:B` 结算记录；E2E；页面 `/settlements`。
- **操作步骤**：
  1. 激活 A，打开结算页，记录列表。
  2. 切换到 B，记录列表；再切回 A。
  3. 执行一次导入（可用测试 CSV/JSON，仅测试环境）或打开导入弹窗，记录 `account_id`/source。
  4. 取消全部激活，打开页面，确认空态。
- **通过判据**：
  - A 只显示 `source=ctp:A`（或绑定 A 的记录），B 只显示 B；跨账号行数 0；
  - 切换 2 次无旧账号行残留；
  - 导入/查询绑定 activeId；无激活账号空态；
  - 页面不再展示全部账号结算。
- **所需证据**：页面截图；API JSON；结算 SQL；E2E spec。
- **所属批次**：Wave 3。
- **依赖真实 CTP**：否（测试数据）。
- **失败回派与回归要求**：回派 `frontend`。修复后重跑本项 + `R2` + W2-01。

## 5. 运行态/运维确认项

> 这些是环境/数据/操作确认，不是代码验收标准；结论写入证据目录 `R-xx/`，不因运行态偏差
> 直接判代码失败，但必须记录并闭环。

### R-01 318/331 实际行确认

- **内容**：确认 `user_id=278266` 的实际账号行、前置、owner、激活状态；不合并、不迁移。
- **操作**：执行 W2-10 的 SQL；账户页截图；记录 318/331 调研编号与 DB 实际 id 的对应关系。
- **判据**：两行仍存在；无合并/历史迁移；文档标注完成。
- **证据**：SQL 输出、账户页截图、`R-01.md`。
- **是否依赖真实 CTP**：否。

### R-02 双会话与单激活操作约定

- **内容**：若 318/331 两行同时 `is_active=true`，确认是否产生两个 CTP 会话；按用户决策改为
  「同一时间只激活一行」的操作约定，不新增硬代码约束。
- **操作**：同时激活两行（若 owner 相同，activate 会自动撤销，需用 DB/停用方式制造）→ 启动
  `trade_gateway` → 查日志中 `账号 <id>` 会话数量与登录记录 → 改为单激活 → 复测。
- **判据**：双会话现象有记录；单激活后仅一个会话；旧会话在 drain 窗口（5 分钟）内断开；
  操作约定写入本文档/产品文档；不判代码失败。
- **证据**：日志、账户页、操作记录、`R-02.md`。
- **是否依赖真实 CTP**：是（会话观察）。

### 运行态确认记录

#### 318/331 两行与单激活（W2-10 / R-01，2026-11-04 backend）

```sql
SELECT id, owner_id, broker_id, user_id, trade_front, is_active, last_test_ok
FROM trade_accounts WHERE user_id='278266' ORDER BY id;
```

| id | owner_id | broker_id | user_id | trade_front | is_active | last_test_ok |
|---|---|---|---|---|---|---|
| 318 | 195 | 9999 | 278266 | tcp://182.254.243.31:40001 | true | true |
| 331 | 195 | 9999 | 278266 | tcp://182.254.243.31:30001 | false | NULL |

- 两行均保留，`owner_id/broker_id/user_id/trade_front` 未修改；未合并、未迁移历史。
- 当前仅 318 激活，331 未激活；未调用 activate（无双激活现象需处理）。
- 操作约定：**同一时间只手工激活一行**。同 owner 下调用
  `POST /api/accounts/<id>/activate` 会自动撤销另一行；不同前置切换前先停用当前行，
  不新增硬代码约束、不删除行、不迁移历史成交/结算归属。
- 说明：`docs/agents/product.md` 的当前阶段标注由 product/主 agent 同步。

### R-03 测试残留持仓清理（IF2612、TTS）

- **内容**：清理明确标记的 IF2612 与 TTS 测试残留持仓；清理前必须记录/导出。
- **操作**：
  1. 导出本地 `trades/orders/positions` 中相关合约/账号记录；
  2. 柜台持仓截图（IF2612 与 TTS 分别）；
  3. 通过柜台终端平仓（IF2612 需 CFFEX 日盘时段；TTS 按其环境可用性）；
  4. 再次导出/截图，确认归零或记录未清理原因；
  5. 禁止用 DB `DELETE` 代替柜台平仓。
- **判据**：清理前后证据完整；IF2612/TTS 持仓为 0，或明确记录「待环境/未清理」；
  无新增测试残留；账本/审计未被删除。
- **证据**：导出文件、柜台截图、清理操作记录、`R-03.md`。
- **是否依赖真实 CTP**：是（柜台平仓）；TTS 不可用时记录不阻塞。

### R-04 账号、前置与时段可用性

- **内容**：确认激活账号、前置地址、AuthCode、7x24/仿真窗口、连接测试结果；记录验收时段。
- **操作**：账户页「测试连接」；记录 `md_front/trade_front`（可脱敏）、`last_test_ok/msg`、
  当前时间与交易所时段；不记录密码/AuthCode 明文。
- **判据**：连接测试通过或明确失败原因；时段记录完整；非时段失败不计代码错误。
- **证据**：测试连接截图/API、`R-04.md`。
- **是否依赖真实 CTP**：是。

### R-05 迁移前备份

- **内容**：schema 迁移/清理前备份数据库相关表；无备份不得执行迁移。
- **操作**：
  `"${COMPOSE[@]}" exec -T db pg_dump -U autotrade -d autotrade -Fc > /tmp/autotrade_before_ctp_sync.dump`
  （路径按环境调整）；记录文件大小与 `sha256sum`；列出包含 `orders/trades/positions/trade_accounts`。
- **判据**：备份文件可读、大小>0、校验和记录；未备份不得继续 P-01。
- **证据**：备份命令、文件信息、sha256、`R-05.md`。
- **是否依赖真实 CTP**：否。

### R-06 外部终端可用性

- **内容**：确认 SimNow 客户端/快期/TickTrader 可登录、可下单、可撤单、可查持仓；确认操作人。
- **操作**：登录截图；对激活账号做 1 手最小验证（若允许）；记录可用功能。
- **判据**：可用或明确不可用；不可用时 W1-06/W1-08/W2-11/W2-12/W2-13/W3-05 按阻塞处理。
- **证据**：截图、操作记录、`R-06.md`。
- **是否依赖真实 CTP**：是。

### R-07 测试痕迹与清理清单

- **内容**：验收期间产生的订单/成交/保护单/结算记录/临时账号清单；E2E 临时账号清理；
  审计保留。
- **操作**：按账号导出 `order_id/trade_id/protective_id/settlement source`；执行 E2E 清理；
  确认 `seed_e2e_user.py` 删除临时用户；真实账号测试单保留并记录。
- **判据**：清单完整；临时账号 0 残留；真实账号测试痕迹有记录；`audit_log` 不删除。
- **证据**：SQL、清理日志、`R-07.md`。
- **是否依赖真实 CTP**：否。

## 6. 非目标/本期不做

> 以下条目明确不做。测试不得把它们当失败项；若开发擅自扩大范围，reviewer 应拒绝。
> 「原因」是产品/风险判断；「替代/边界」说明本期如何覆盖。

### NG-01 318/331 合并、去重、历史 account_id 迁移

- **内容**：不合并两行、不删除任一行、不把历史 `orders/trades/positions` 的 `account_id`
  迁移到另一行。
- **原因**：同一投资者不同前置是合法配置；合并会改变历史归属，风险大于收益；用户已决策
  保留两行。
- **替代/边界**：两行保留；同一时间只激活一行（操作约定）；DB 标注（R-01/R-02）。

### NG-02 TTS 独立镜像/provider 接入

- **内容**：不制作 TTS 专用 .so/镜像，不接 OpenCTP/TTS provider，不做混合 SimNow+TTS 会话。
- **原因**：需要独立 .so/镜像，接入成本高；本期账本一致性用 SimNow 即可验证；用户明确
  TTS 不作为必测项。
- **替代/边界**：TTS 相关环境限制记录在 R-03/R-06；不阻塞代码验收。

### NG-03 7x24 时段行为改造

- **内容**：不调整 7x24 前置服务窗口，不改时段门控逻辑，不做非交易时段自动重连策略。
- **原因**：7x24 前置只在 16:00–次日 09:00 服务是环境限制，不是代码缺陷；现有门控已存在。
- **替代/边界**：验收按窗口执行；非窗口失败记录为外部阻塞，不判代码失败。

### NG-04 Redis pub/sub 改持久化/消息回放

- **内容**：不把 `trade.fill/trade.order` 等 pub/sub 改成持久化队列，不实现停机消息回放。
- **原因**：pub/sub 无回放语义，AOF 不补齐订阅者停机期间的消息；本期用 CTP 查询修复通道
  兜底，重构消息总线不在范围内。
- **替代/边界**：启动/重连/切换/平仓前查询（W2-11～W2-13）补齐；pub/sub 丢失不单独判失败。

### NG-05 锁仓支持、柜台双向持仓改造

- **内容**：不支持应用层锁仓；不把柜台双向持仓合并/转换为净额；不改柜台持仓结构。
- **原因**：决策 B 已定：应用层禁止锁仓，本地净额投影；柜台双向是柜台事实，改造风险和收益
  不匹配。
- **替代/边界**：W1-10 验证禁止锁仓；W2-04 记录柜台双向并按 B 语义判定，不判失败。

### NG-06 订单/成交独立列表页与系统撤单入口（默认不做，待 Q-02）

- **内容**：本期默认不新增 `/orders`、`/trades` 页面；默认不新增系统撤单 API/页面。
- **原因**：本期目标是账本一致性；现有只读 API/SQL 足以验收；前端页面扩张会拖慢批次。
- **替代/边界**：M2 订单状态用 `GET /api/trading/orders` + SQL 验收；撤单用外部终端
  （Q-02/Q-06）。若 Q-02 确认新增撤单入口，则从本非目标移出，并在 W1-06 登记实际接口。

### NG-07 历史数据回填/清洗

- **内容**：不对历史 `orders/trades/positions/settlements/daily_pnl` 做大规模回填、去重、
  重算或清洗；不承诺修复已存在的旧差异。
- **原因**：账本 append-only、无备份；大规模回填风险高，且本期只保证新数据与修复通道。
- **替代/边界**：旧差异在验收报告记录；`positions/daily_pnl/settlements` 的 `account_id`
  历史回填按 Q-11；未确认前不做。

### NG-08 OpenCTP/TTS 真实报单必测

- **内容**：不要求 OpenCTP/TTS 真实报单、撤单、平仓验收；不以 TTS 结果作为门禁。
- **原因**：接入麻烦，用户明确不作为必测；SimNow 已覆盖交易链路。
- **替代/边界**：SimNow 执行真实项；TTS 只做环境记录。

### NG-09 多前置自动故障转移/双活

- **内容**：不实现 318/331 自动切换、双活、自动选择可用前置。
- **原因**：两行保留是数据事实；双活会产生双会话和重复报单风险；本期用单激活操作约定。
- **替代/边界**：R-02 记录双会话；人工单激活；不做代码约束。

### NG-10 生产部署、云权限、最终综合 soak

- **内容**：不在本批次做生产部署、云权限验收、最终综合 soak、TTS/IF 以外的长跑观察。
- **原因**：本批次聚焦 CTP 本地账本一致性；生产/soak 是后续里程碑（见 `product.md` 当前阶段）。
- **替代/边界**：本批次只做 SimNow 账本/对账/前端上下文验收；soak 另立计划。

## 7. 批次门禁

> 门禁由 test 出具执行报告、reviewer 出具评审结论，product/主 agent 汇总；P0 未清不得进入
> 下一批。允许带条件进入的只有 P1，且必须有明确回派、回归计划与用户同意。

### G-1 Wave 1 → Wave 2

- **通过条件**：
  1. W1-01～W1-10 全部执行；P0 项无 FAIL；SKIP 必须有用户批准的阻塞编号；
  2. `R0`、`R1` 全绿（0 failed/0 error）；`MIG` 通过；
  3. 真实项：W1-03、W1-04、W1-05、W1-06、W1-08 有证据；W1-07 连续查询有证据；
  4. reviewer 评审通过：无 P0 未决；P1 有回派与回归计划；
  5. 证据归档完整（`backend/data/acceptance/ctp-sync/<日期>/`，索引可读）；
  6. 阻塞项表已登记，且没有未批准的 P0 跳过。
- **判定人**：test（执行）、reviewer（评审）、product/主 agent（汇总）。
- **不通过处理**：回派修复；受影响标准全部重跑；不得以「后续批次会覆盖」为由放行。

### G-2 Wave 2 → Wave 3

- **通过条件**：
  1. W2-01～W2-13 全部执行；P0 无 FAIL；SKIP 有用户批准；
  2. `R0`、`R1`、`R3` 指定项全绿；`MIG` 通过；
  3. 多账号隔离有证据（真实双账号或测试库+单测替代，按 Q-04 记录）；
  4. 318/331 的 R-01/R-02 已完成或明确挂起（不阻塞代码，但必须有结论）；
  5. 对账状态按账号、今昨仓、equity、修复通道证据齐全；
  6. reviewer 通过；无 P0 回归；证据归档完整。
- **判定人**：test、reviewer、product/主 agent。
- **不通过处理**：回派修复；重跑 W2 受影响项 + `R3`；不得进入前端批次掩盖后端差异。

### G-3 最终验收/交付

- **通过条件**：
  1. W3-01～W3-07 全部执行；P0 无 FAIL；P1 有清单与修复计划；
  2. `R2` 全绿（`vue-tsc` 退出码 0；指定 E2E 全绿）；`R0`、`R1`、`R3` 全绿；
  3. 运行态 R-01～R-07 闭环，或有明确挂起项与用户确认；
  4. 非目标 NG-01～NG-10 未被违反；新增范围有用户书面同意；
  5. 证据归档完整；测试残留清单完整；审计未删除；
  6. 用户最终确认（P0 跳过、外部阻塞、未清理项逐条确认）。
- **判定人**：test、reviewer、product/主 agent、用户。
- **不通过处理**：列出未通过项、阻塞项、回派角色与复测条件；不得用「整体可用」替代逐项判据。

## 8. 阻塞项记录表

> 任何 SKIP/BLOCKED 必须登记；不得静默跳过。P0 跳过必须有用户书面同意。
> 「连续两轮」定义见 0.4；外部阻塞类别包括时段/前置/外部终端/第二账号缺失。

| 阻塞编号 | 关联标准 | 阻塞原因（具体） | 类别 | 已跳过 | 待用户决策/待环境 | 下一步 | 负责人 | 记录时间 | 复测条件 |
|---|---|---|---|---|---|---|---|---|---|
| B-001 | W1-06 | 外部终端无法登录，无法撤单 | 外部终端 | 是 | 待环境 | 改用系统撤单接口（若 Q-02 批准）或等终端恢复 | test | 2026-11-04 | 终端可登录 + 交易时段 |
| B-002 | W2-12 | 无第二个 SimNow 账号 | 第二账号 | 是 | 待用户决策 | 用测试库+单测替代，记录偏差 | backend/test | 2026-11-04 | 第二账号可用 |

填写规则：
1. 阻塞编号 `B-xxx` 连续递增；一个阻塞可关联多个标准。
2. 「已跳过」为「是」时必须同时填写「待用户决策/待环境」与「复测条件」。
3. P0 跳过在「下一步」中注明「已获用户书面同意（日期/渠道）」；无同意的 P0 不得标 SKIP，
   只能标 FAIL/BLOCKED。
4. 最终报告按「PASS/FAIL/SKIP/BLOCKED」统计；SKIP 不等于 PASS。

## 9. 待确认问题

> 以下问题不自行假设。未确认前按每条「未确认时的执行边界」执行；影响门禁的按阻塞处理。
> 已由用户决策的事项（锁仓语义 B、318/331 保留两行、允许 schema 迁移、SimNow 真实报单、
> 清理前导出、两轮跳过）不再列为问题。

| 编号 | 问题 | 影响标准 | 选项/建议 | 需谁决策 | 未确认时的执行边界 |
|---|---|---|---|---|---|
| Q-01 | M8/M12 的编号分工是否为「M8 读链路/投影、M12 日切/结算/策略恢复」？ | W2-01/W2-02 | A. 按本文拆分；B. 以主 agent 调研表为准调整 | 主 agent | 按本文拆分执行，内容不变；不因此阻塞 |
| Q-02 | 本期是否新增系统撤单 API/页面？ | W1-06、NG-06 | A. 新增（登记接口）；B. 不新增，用外部终端 | 用户/主 agent | 用外部终端；不因系统不能撤单判失败 |
| Q-03 | M17 手续费数据源与口径：CTP 成交回报是否含逐笔手续费？若不含，是否接受结算单/资金账户汇总核对？ | W2-07 | A. 逐笔；B. 汇总差额 ≤0.01 元；C. 数据源不可得则记录豁免 | 用户/主 agent | 汇总口径 + 逐笔可选；不得全 0 且无记录 |
| Q-04 | 是否有第二个 SimNow 账号（非 318/331 两行）用于双账号隔离/切换真实验收？ | W2-01、W2-09、W2-12、W3-06/07 | A. 有；B. 无，接受测试库+单测替代 | 用户 | 单测/测试库替代，真实项标 SKIP 并记录 |
| Q-05 | E2E spec 文件名、testid 契约、测试账号/数据播种方式 | W3-01～W3-07 | A. 本文建议名；B. 开发交付时登记 | frontend/test | 以交付登记为准；无 testid 则用等价可访问选择器，但判据不变 |
| Q-06 | 外部终端（SimNow 客户端/快期/TickTrader）是否可用、谁操作？ | W1-06、W1-08、W2-11～13、W3-05 | A. 可用；B. 不可用，相关项 SKIP | 用户/运维 | 不可用即阻塞；不得改用真实资金替代 |
| Q-07 | 来源新鲜度阈值是否 180s，陈旧文案/置灰规则？ | W3-04 | A. 180s；B. 其他阈值 | 用户/主 agent | 按 180s 执行；文案以交付为准，判据为「可区分」 |
| Q-08 | M7 追价参数：最大次数、间隔、滑点上限、超时；是否允许「不支持市价单返回 4xx」？ | W2-06 | A. 给具体参数；B. 最低判据「30s 终态、不超量、无残留」 | 用户/主 agent | 按最低判据；参数不假设 |
| Q-09 | M22 对账接口权限：普通用户能否查自己账号？admin 能否查全部？接口是否新增 `account_id`？ | W2-09、W3 | A. 普通用户查自己；B. 仅 admin | 用户/主 agent | 保持现有 admin-only，接口加 `account_id`；普通用户不开放 |
| Q-10 | 318/331 两行 `owner_id` 是否相同？不同 owner 时如何保证单激活？ | W2-10、R-02 | A. 同 owner，activate 自动单激活；B. 不同 owner，人工操作约定 | 用户 | 按 DB 实际记录；只记录约定，不新增硬代码 |
| Q-11 | 历史 `positions/daily_pnl/settlements` 是否回填 `account_id`？旧数据按账号查询如何展示（排除/归 unknown）？ | W2-01/02、NG-07 | A. 不回填，旧数据排除；B. 回填；C. 归 unknown 展示 | 用户/主 agent | 不回填；旧数据不纳入本批验收，记录差异 |
| Q-12 | 测试残留清理责任人与审批；TTS 不可用时是否接受「未清理」不阻塞？ | R-03 | A. 用户手工清理；B. test 协助；C. TTS 记录不阻塞 | 用户 | 清理前导出；TTS 不可用记录，不阻塞代码 |
| Q-13 | 迁移是否允许在 dev 库直接 upgrade？是否要求 downgrade？ | 所有 MIG | A. 允许 upgrade，downgrade 可选；B. 必须可 downgrade | 用户/主 agent | 只在测试库验证 downgrade（若提供）；dev 只 upgrade |
| Q-14 | 「连续两轮修不好」的轮次定义与 P0 跳过审批人？ | 0.4、G | A. 两次修复复测失败；B. 其他 | 用户/主 agent | 按本文 0.4；P0 跳过必须用户书面同意 |
| Q-15 | 是否新增订单/成交列表页展示 M2 生命周期？ | NG-06、W1-05/06 | A. 新增；B. 不新增，API/SQL 验收 | 用户/主 agent | 不新增；用只读 API/SQL |
| Q-16 | equity/手续费精度是否允许 0.01 元误差？W1-09 真实保护单触发是否必测？ | W2-05、W2-07、W1-09 | A. 允许 0.01；B. 精确到分；C. 保护单真实必测 | 用户/主 agent | 允许 0.01；保护单单测必测、真实可选 |

## 10. 附录

### A. 常用 SQL 清单

> 表/字段名以迁移后 schema 为准；若实际列名不同，在证据索引登记映射，判据不变。

```sql
-- 订单与三件套
SELECT order_id, account_id, status, filled_quantity, avg_fill_price,
       order_ref, front_id, session_id, reject_reason, updated_at
FROM orders WHERE account_id = <id> ORDER BY id DESC LIMIT 20;

-- 成交与幂等
SELECT t.id, o.order_id, t.trade_id, t.quantity, t.price, t.commission, t.ts
FROM trades t JOIN orders o ON o.id = t.order_pk
WHERE o.account_id = <id> ORDER BY t.id DESC LIMIT 20;

SELECT trade_id, count(*) FROM trades
GROUP BY trade_id HAVING count(*) > 1;   -- 必须 0 行

-- 持仓（若 positions 已有 account_id）
SELECT account_id, instance_id, contract, direction, quantity, avg_price
FROM positions WHERE account_id = <id>;

-- 账户表（318/331）
SELECT id, owner_id, broker_id, user_id, trade_front, is_active, last_test_ok, last_test_msg
FROM trade_accounts WHERE user_id = '278266' ORDER BY id;

-- 结算
SELECT id, date, source, diff_summary, imported_at
FROM settlements WHERE source = 'ctp:<id>' ORDER BY date DESC LIMIT 5;

-- 日切
SELECT account_id, instance_id, date, realized, unrealized, equity
FROM daily_pnl WHERE account_id = <id> ORDER BY date DESC LIMIT 5;

-- 保护单
SELECT protective_id, account_id, contract, position_direction, status,
       trigger_price, quantity, trailing_mode, executed_order_id, error
FROM protective_orders WHERE account_id = <id> ORDER BY id DESC LIMIT 20;
```

### B. 证据 `result.md` 模板

```markdown
# <标准编号> 执行结果

- 执行人：
- 执行时间（北京时间）：
- 环境（容器/数据库）：
- 账号（脱敏）：
- 前置条件：
- 实际命令：
- 退出码：
- 关键输出：
- 结论：PASS / FAIL / SKIP / BLOCKED
- 关联阻塞：B-xxx（如有）
- 失败回派：
- 复测记录：
- 证据文件：<文件名列表>
```

### C. 建议执行顺序

1. **准备**：P-01～P-09、R-05 备份、R-01/R-02 账号确认、R-04 时段、R-06 终端。
2. **Wave 1**：单测先行（W1-01/02/05/06/09/10），再真实项（W1-03/04/05/06/07/08/10），
   最后 G-1。
3. **Wave 2**：单测/测试库隔离（W2-01/02/03/08/09），再真实项（W2-04/05/06/07/10/11/12/13），
   最后 G-2。
4. **Wave 3**：E2E（W3-01～04/06/07），再真实可平量/平仓（W3-05），最后 G-3。
5. **收尾**：R-03/R-07 清理与清单、非目标确认、证据索引、最终报告。

### D. 变更记录

| 日期 | 变更 | 作者 |
|---|---|---|
| 2026-11-04 | 创建 Wave 1–3 验收标准、运行态确认、非目标、门禁、阻塞表、待确认问题 | product |

---

> 文档结束。执行中若发现新歧义，先登记到「待确认问题」，不要自行扩大或缩小验收范围；
> 新增/删除标准必须由 product 更新本文档并同步主 agent。

