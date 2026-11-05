# test 角色知识 · AutoTradeSystem

> 主 agent 派发测试/验收任务时必读本文。

## 测试命令

| 类型 | 命令 |
|---|---|
| 后端单测 | `ats.py exec "cd backend && PYTHONPATH=src python3 -m pytest tests -q"`（Windows 侧需先 `export MSYS_NO_PATHCONV=1`） |
| 前端类型检查 | `cd frontend && npx vue-tsc -b` |
| 前端构建 | `cd frontend && npx vite build` |
| 前端 E2E | `bash scripts/run_e2e.sh npx playwright test tests/e2e/<spec>.ts` |

## E2E 约束

- 独立 e2e Playwright 容器执行，app 容器自动播种临时账号
- **不要**在 frontend 容器临时安装浏览器/系统依赖（容器重建即丢）
- 现有 spec 在 `frontend/tests/e2e/`（含 backtest.spec.ts 等 12 用例）

## 验收惯例

- 图表/行情类改动用真实 Chromium + 真实数据验证，不要用 mock 数据糊弄
- 交易/资金类功能验收后，临时测试账号/策略/审计记录必须清理
  （历史上有外键残留教训；清理工具已覆盖回测任务/成交/权益目录）
- CTP 真连验收注意交易时段：SimNow 7x24 前置只在 16:00–次日 09:00 服务；
  CFFEX 日盘 9:30–15:15；INE 夜盘 21:00–02:30——**时段不对的失败不能判定为代码错误**
- 验收中创建的临时 HTTP 注入接口必须删除

## 回归集定义（永久知识，测试集变更时由 test 角色更新本节）

| 代号 | 内容 | 命令 |
|---|---|---|
| `R0` | 后端全量测试 | `ats.py exec "cd backend && PYTHONPATH=src python3 -m pytest tests -q"` |
| `R1` | 交易相关子集 | `pytest tests/application/{test_fill_writer,test_projections,test_reconciliation,test_protective_orders,test_day_roll,test_settlement,test_order_projection,test_lock_guard,test_broker_sync,test_execution,test_strategy_runtime,test_shadow}.py tests/processes/{test_trade_gateway,test_trading_router,test_manual_order,test_order_cancel,test_protective_engine,test_strategy_core_account_binding}.py tests/infrastructure/{test_ctp_adapters,test_ctp_mapping,test_bus_order_port}.py -q` |
| `R2` | 前端类型检查 + 指定 E2E | `cd frontend && npx vue-tsc -b`，再 `bash scripts/run_e2e.sh npx playwright test tests/e2e/<spec>.ts` |
| `MIG` | 迁移验证 | dev 库 `alembic upgrade head && alembic current`；测试库升级；有 downgrade 则测试库验证 `downgrade -1` 后重新升级 |

- 通过标准：R0/R1 = `0 failed, 0 error`（跳过用例必须列出并说明原因）；R2 = vue-tsc 退出码 0 且指定 E2E 全绿
- **R1 维护纪律**：新增交易相关测试文件必须同步加入 R1，否则回归是假绿（已踩过）
- 真实 CTP 回归（R3）：按当期验收文档的必测清单执行；SimNow 时段限制见上文，非时段失败不计代码错误
- 安全铁律：`orders`/`trades`/`audit_log` append-only，不得用 SQL 删真实数据"清理"；
  迁移前必须先备份（R-05 类证据）；外部终端与 trade_gateway 避免双会话同时下单

## 重复劳动预警

| 可能重复做的事 | 结论/别再试 |
|---|---|
| 手工搭 Windows Playwright | 已容器化 `run_e2e.sh`，勿再搭 |
| E2E 后残留数据 | 清理已覆盖回测任务/成交/权益；新功能记得扩展清理逻辑 |
| 非交易时段验收失败就报 bug | 先核对交易所时段（见上），改期复测 |
| 按本机时间判断 SimNow 对账/今昨仓 | 7x24 SimNow 的 TradeDate/TradeTime 是虚拟交易日/时间；以柜台字段和 `reconciliation.ok` 为准 | 2026-11-04 |
| 对账 fail-closed 时继续报单验收 | 先确认 `reconciliation.ok=true`；409“快照不可靠”属前置失败，不是被测功能缺陷 | 2026-11-04 |
| 用 nohup/后台跑 R0 长测试 | 容器 bash 超时会连带杀子进程；前台执行并放大 timeout | 2026-11-04 |
| 外部终端不可用时直接判代码失败 | 可用独立 CTP 探针做补拉/清理，但证据标注“探针替代 TickTrader”，不替代 W1-06 判据 | 2026-11-04 |
| 删除临时用户前不恢复 account owner | `trade_accounts.owner_id` FK 级联会删掉交易账号；先恢复 owner 再删用户 | 2026-11-04 |
| 用 `CThostFtdcTradeField.Commission` 做手续费验收 | 该结构无 Commission；W2-07 真实汇总只能 BLOCKED，用资金账户/结算单核对 | 2026-11-05 |
| 只看容器 Up 时间就开测 | 进程启动时间必须晚于源码 mtime；否则旧代码验收 | 2026-11-05 |
| E2E 清理先删用户 | 先清交易数据（账号/保护单/结算）再删用户，避免 FK 级联 | 2026-11-05 |
