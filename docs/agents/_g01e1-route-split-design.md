# G-01-E1 路由拆分设计（临时）

> 范围：`backend/src/futures_trading/trading/router/trading.py`（3,213 行，20 个端点，prefix `/api/trading`，tags `trading`）。
> 基线：`docs/agents/quality-baseline.md` §3.4/§7.1、`architecture.md` §2/§3/§4。
> 性质：**纯路由搬运**，行为/契约/DB/状态机全部不变；本文只做设计，不改业务代码。
> 生命周期：闭环后由 product 沉淀教训并删除，git 历史保留。

## 1. 背景与目标

一句话：把单文件 3,213 行的 `/api/trading` 路由按资源域拆成 ≤600 行的子路由，OpenAPI 与测试语义不变，使 `file_size` 冻结项下降且 import-linter 不新增违规。

## 2. 不变量（逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| E1-INV-01 | OpenAPI 的 path、method、operationId、tags、security、parameters、requestBody/responses schema 完全不变 | E1-AC-01 |
| E1-INV-02 | 端点函数名、签名、参数默认值、`status_code`、`response_model` 不变（测试直接调用路由函数依赖默认值） | 源码 diff + 受影响测试 |
| E1-INV-03 | 父 router 仍从 `...router.trading import router` 导出；`api_dashboard` 的 import 路径与 `dependencies=[Depends(get_current_user)]` 挂载方式不变 | E1-AC-01/02 |
| E1-INV-04 | 无循环 import：`trading_shared` 不 import 子 router；子 router 不 import 聚合器；聚合器只 include 子 router | import-linter + `rg` |
| E1-INV-05 | 每个新 Python 源文件 ≤600 行（warn）且 ≤800 行（fail）；`trading.py` 每批净减，最终 ≤300 行 | E1-AC-04 |
| E1-INV-06 | `import-linter` 不新增违规，`.importlinter` 的 `ignore_imports` 不新增 | E1-AC-05 |
| E1-INV-07 | 不保留兼容 re-export：测试不得继续以 `from ...router import trading as trading_module` 访问已迁出的符号；monkeypatch 目标随符号迁移 | E1-AC-06 |
| E1-INV-08 | 路由注册顺序保持：`GET /settlements/equity-curve` 必须在 `GET /settlements/{settlement_id}` 之前 | E1-AC-07 |
| E1-INV-09 | 只搬运，不改错误码、字段、查询条件、时区/account_id 口径、outbox/状态机行为 | reviewer 只审本批 diff + 相关测试 |
| E1-INV-10 | 每批只改本批范围；非本批文件（application/domain/infrastructure/migrations）零 diff | `git diff --stat` |
| E1-INV-11 | `python3 scripts/quality/file_size.py check --scope backend` 退出 0；冻结文件净增 ≤0 | E1-AC-04 |
| E1-INV-12 | 测试全绿：受影响定向 + `r1b` 一次，0 failed/0 error，无 warnings summary | E1-AC-02/03 |

## 3. 目标子模块与归属

### 3.1 物理布局（`trading/router/`）

| 新文件 | 职责 | 预估行数 |
|---|---|---|
| `trading.py` | **聚合器**：`router = APIRouter()` + 按序 `include_router`；不再放端点/业务 helper | ≤300 |
| `trading_shared.py` | 跨域 helper：`_fmt`、`_is_admin`、`_owned_account_ids`、`_row_to_dict`、`_api_error`、`_session`、`_load_trade_dicts`、`_trade_time_bound`、`database` 引用 | ~160 |
| `positions.py` | 持仓 | ~400 |
| `orders.py` | 订单列表 + 撤单 | ~350 |
| `order_amend.py` | 改单（撤单确认 + 重下 outbox） | ~520 |
| `trades.py` | 成交列表/详情 + 信号列表 | ~350 |
| `account_summary.py` | 账户摘要 | ~300 |
| `settlement_imports.py` | 结算导入 4 个 POST + 输入模型 | ~220 |
| `settlements.py` | 结算列表/权益曲线/详情/CSV 导出 + 日期/鉴权 helper | ~420 |
| `settlement_observability.py` | 结算拉取 summary/jobs + heartbeat 读取 | ~160 |
| `reconciliation.py` | 对账状态 | ~300 |
| `heartbeat.py` | 进程心跳 | ~35 |

> `signals` 不在题目 7 组内，但确为现有端点；本设计并入 `trades.py`（同为只读观测），避免碎片文件。
> 600 行为 reviewer 目标线；脚本 800 为 fail 线。`settlements` 与 `orders` 因超线按上表再分文件。

**E1 实际落地（2026-12-07）：** `trading.py` 42 行（仅聚合器）、`reconciliation.py` 300 行、
`heartbeat.py` 48 行、`trades.py` 349、`positions.py` 360、`account_summary.py` 277、
`orders.py` 376、`settlements.py` 458、`settlement_imports.py` 325、
`settlement_observability.py` 165。唯一超 600 warn 线的是 `order_amend.py` 656 行
（<800 fail，已知 WARN；未在本批继续拆，见 §11）。

### 3.2 endpoint 归属

| 域 | 文件 | method + path | 原函数 |
|---|---|---|---|
| positions | `positions.py` | GET `/positions` | `list_positions` |
| orders | `orders.py` | GET `/orders` | `list_orders` |
| orders | `orders.py` | POST `/orders/{order_id}/cancel` | `cancel_order` |
| orders | `order_amend.py` | POST `/orders/{order_id}/amend` | `amend_order` |
| trades | `trades.py` | GET `/trades` | `list_trades` |
| trades | `trades.py` | GET `/trades/{trade_pk}` | `get_trade_detail` |
| trades | `trades.py` | GET `/signals` | `list_signals` |
| account-summary | `account_summary.py` | GET `/account-summary` | `account_summary` |
| settlements | `settlement_imports.py` | POST `/settlements/import` | `import_settlement_file` |
| settlements | `settlement_imports.py` | POST `/settlements/import-ctp` | `import_settlement_ctp` |
| settlements | `settlement_imports.py` | POST `/settlements/import-csv` | `import_settlement_csv` |
| settlements | `settlement_imports.py` | POST `/settlements/import-auto` | `import_settlement_auto_api` |
| settlements | `settlements.py` | GET `/settlements` | `list_settlements` |
| settlements | `settlements.py` | GET `/settlements/equity-curve` | `settlement_equity_curve` |
| settlements | `settlements.py` | GET `/settlements/{settlement_id}` | `get_settlement_detail` |
| settlements | `settlements.py` | GET `/settlements/{settlement_id}/export.csv` | `export_settlement_csv` |
| settlements | `settlement_observability.py` | GET `/settlements/fetch/summary` | `settlement_fetch_summary` |
| settlements | `settlement_observability.py` | GET `/settlements/fetch/jobs` | `settlement_fetch_jobs_list` |
| reconciliation | `reconciliation.py` | GET `/reconciliation` | `reconciliation_status` |
| heartbeat | `heartbeat.py` | GET `/heartbeat` | `worker_heartbeat` |

### 3.3 helper / 常量归属

| 归属 | 符号 |
|---|---|
| `trading_shared.py` | `_fmt`、`_is_admin`、`_owned_account_ids`、`_row_to_dict`、`_api_error`、`_session`、`_load_trade_dicts`、`_trade_time_bound`、`database` |
| `positions.py` | `FLOAT_PNL_SOURCE_BROKER/DERIVED`、`_optional_decimal`、`_contract_key`、`_quote_last_for_position`、`_derived_float_pnl`、`_read_quote_snapshot`、`_broker_position_snapshot`、`_position_sort_key`、`_position_to_dict` |
| `orders.py` | `CANCELLABLE_ORDER_STATUSES`、`CancelOrderIn`、`_resolve_cancel_account`、`OUTBOX_CANCEL_UNAVAILABLE`、`_cancel_audit_detail`、`_cancel_via_outbox` |
| `order_amend.py` | `ORDER_AMEND_*`、`AMENDABLE_ORDER_STATUSES`、`AMEND_INTENT_*`、`CANCEL_CONFIRM_TERMINAL_STATUSES`、`_claim_amend_intent`、`_release_amend_intent`、`_amend_error`、`AmendOrderIn`、`_parse_amend_price`、`_resolve_amend_account`、`_wait_for_cancel_confirmation`、`_record_amend_result`、`_amend_via_outbox` |
| `trades.py` | `_trade_pnl_input`、`_trade_not_found`、`_trade_scope_key`、`_trade_pnl_map`、`list_signals` |
| `account_summary.py` | `_instrument_params`、`_last_prices`、`_broker_decimal`、`_broker_account_snapshot` |
| `settlement_imports.py` | `SettlementPositionIn`、`SettlementCtpIn`、`SettlementCsvIn`、`SettlementImportIn`、`SettlementAutoIn`、`_ensure_account_exists`、`_require_account_or_404` |
| `settlements.py` | `_account_name_map`、`_cst_date_start`、`_cst_day_expr`、`_business_date`、`_parse_iso_day`、`_SETTLEMENT_DETAIL_FIELDS`、`_settlement_not_found`、`_settlement_snapshot_superseded`、`_settlement_json_value`、`_settlement_stored_positions`、`_settlement_snapshot_is_superseded`、`_load_visible_settlement`、`_settlement_csv_day` |
| `settlement_observability.py` | `_SETTLEMENT_FETCH_JOB_FIELDS`、`_SETTLEMENT_FETCH_JOB_STATUSES`、`_SETTLEMENT_FETCH_ERROR_MSG_LIMIT`、`_require_admin`、`_settlement_fetcher_heartbeat` |
| `reconciliation.py` | `_RECONCILE_STATUS_DEFAULTS`、`_parse_reconcile_payload`、`_reconcile_status_from_payload`、`_degraded_overlay`、`_aggregate_reconcile_fields` |
| `heartbeat.py` | 仅 `worker_heartbeat` |

> `_api_error`、`_fmt`、`_row_to_dict` 等被多域复用，必须下沉 `trading_shared`；其余 helper 跟随唯一/主要使用域，禁止为“看起来整齐”再拆。
>
> **实际落地偏差：** `_account_environment` 由 D 批下沉到 `trading_shared`（positions 的柜台
> 快照与 account_summary 的最低价都按账号环境选源，确为跨域复用），不归任一子模块；
> 子模块统一经 `shared._account_environment` 调用。

## 4. OpenAPI 不变与父 router 聚合

### 4.1 聚合方式（B 批起实际策略）

- **父 router 保留 `prefix`/`tags`**：`router = APIRouter(prefix="/api/trading", tags=["trading"])`。
- **子 router 只写 `APIRouter()`**（无 prefix/tags/dependencies），装饰器写相对路径
  （如 `@router.get("/positions")`）。`path` 前缀与 `tags` 由父 router `include_router` 时继承。
  - 原因：若子 router 也带 `prefix="/api/trading"`，父 `include_router` 会再拼一次，实际路径变成
    `/api/trading/api/trading/...`；tags 也会重复。B 批落地时按“父 prefix + 子相对路径”执行，
    与 A 批共享层一并提交，后续 C–G 沿用。
- 父 `trading.py`：
  ```python
  router = APIRouter(prefix="/api/trading", tags=["trading"])
  router.include_router(settlement_imports.router)
  router.include_router(settlements.router)
  router.include_router(settlement_observability.router)
  router.include_router(positions.router)
  router.include_router(orders.router)
  router.include_router(order_amend.router)
  router.include_router(trades.router)
  router.include_router(account_summary.router)
  router.include_router(reconciliation.router)
  router.include_router(heartbeat.router)
  ```
- `api_dashboard` 保持 `from ..trading.router.trading import router as trading_router` 与
  `app.include_router(trading_router, dependencies=[Depends(get_current_user)])`；不新增第二次 include，不把 `dependencies` 下放到子 router。
- 子 router 自身不设 `dependencies`，避免双层鉴权/重复执行 `get_current_user`。`operationId`、
  `tags`、`security`、schema 均由父聚合结果决定，E1-A–G 每批 OpenAPI 0 diff 已验证该策略等价。

### 4.2 保持顺序的原因

- `GET /settlements/equity-curve`（两段静态路径）若晚于 `GET /settlements/{settlement_id}` 注册，会被后者按 `settlement_id="equity-curve"` 捕获并转 int 失败 → 422。**`equity-curve` 必须在前**。
- 其余两段/三段静态路径与参数路径段数不同或 method 不同，无冲突；仍建议聚合器 include 顺序接近原文件顺序，减少审查噪音。
- `operationId` 由函数名 + path 生成，函数名不变即不变；Pydantic 模型类名不变，schema ref 不变。模块路径不进入 OpenAPI。

## 5. 测试迁移矩阵

现状：9 个测试文件使用 `from futures_trading.trading.router import trading as trading_module`，并对模块属性 monkeypatch。禁止用 re-export 兼容；按下表改 import 与 patch 目标。

| 测试文件 | 现在访问 | 迁移后 import/patch 目标 |
|---|---|---|
| `test_trading_router.py` | 混合：`database`、`_broker_position_snapshot`、`_last_prices`、`_broker_account_snapshot`、`list_positions`、`list_orders`、`list_trades`、`account_summary`、`list_settlements`、`reconciliation_status`、`_business_date`、`_settlement_csv_day` | A 批：`database` → `trading_shared.database`；随后按域改 import：positions/account_summary/trades/orders/reconciliation/settlements；`router` 用聚合器或对应子模块 |
| `test_trading_workbench_queries.py` | `database`、`_broker_position_snapshot`、`list_orders`、`list_trades`、`list_positions` | A：`trading_shared.database`；C/D 批：`trades`/`positions`/`orders` |
| `test_trades_list.py` | `database`、`list_trades` | A：`trading_shared.database`；C：`from ...router import trades as trading_module` |
| `test_settlement_detail_router.py` | `database`、`get_settlement_detail`、`export_settlement_csv`、`list_settlements`、`SettlementImportIn`、`import_settlement_file`、`build_settlement_csv` | A：`trading_shared.database`；B：`settlements`（detail/export/list/`build_settlement_csv`）+ `settlement_imports`（模型/导入） |
| `test_settlement_equity_router.py` | `database`、`SettlementAutoIn`、`SettlementCsvIn`、`import_settlement_auto_api`、`import_settlement_csv`、`settlement_equity_curve`、`router.routes` | A：`trading_shared.database`；B：`settlement_imports` + `settlements`；路由断言 → 聚合器或 `settlements.router` |
| `test_settlement_fetch_router.py` | `database`、`redis`、`_settlement_fetcher_heartbeat`、`_SETTLEMENT_FETCH_ERROR_MSG_LIMIT`、`_SETTLEMENT_FETCH_JOB_FIELDS`、summary/jobs | A：`trading_shared.database`；B：`settlement_observability`（含 `redis` 与常量 patch） |
| `test_order_cancel.py` | `database`、`cancel_order`、`CancelOrderIn`、`enqueue_cancel`、`CancelTargetUnavailableError`、`router.routes` | A：`trading_shared.database`；G：`orders`（含 `enqueue_cancel`/错误类/路由） |
| `test_order_amend.py` | `database`、`amend_order`、`AmendOrderIn`、`ORDER_AMEND_*`、`_wait_for_cancel_confirmation`、`AMEND_INTENT_*`、`router.routes` | A：`trading_shared.database`；G：`order_amend` |
| `test_cancel_outbox.py` | `database`、`cancel_order`、`CancelOrderIn`、`enqueue_cancel` | A：`trading_shared.database`；G：`orders` |

补充规则：
- `trading_shared.database` 是唯一 DB patch 点；子模块通过 `shared.database` 引用，不再各自持有 `database` 全局。
- `enqueue_cancel`、`build_settlement_csv`、`redis`、`_settlement_fetcher_heartbeat` 等 patch 目标随符号所在模块迁移；测试不得 patch 聚合器来“穿透”子模块。
- 路由集合断言统一改为聚合器 `from ...router.trading import router`（聚合器是正式结构，不是兼容 re-export）。
- 迁移后 `rg "from futures_trading.trading.router import trading as trading_module" backend/tests` 必须为 0。

## 6. 批次划分（小批次执行矩阵）

> 每批硬约束：实现前 1 页本批设计（可引用本文章节）→ 只改本批范围 → 受影响测试 + `r1b` 一次 →
> reviewer 只审本批 diff → 最多 2 轮修复 → 证据落盘。每批可独立开会话执行。

| 批次 | 范围 | 依赖 | 必须守住 | 交付物 |
|---|---|---|---|---|
| E1-A 共享层 | 新建 `trading_shared.py`；移入 8 个 helper 与 `database`；`trading.py` 改引用；**测试 patch 目标统一改为 `trading_shared.database`**（仅 patch 目标，不改端点访问） | 无 | E1-INV-01/02/04/07/11/12 | 共享文件、patch 迁移 diff、OpenAPI before/after 空 diff、r1b 绿 |
| E1-B settlements | 新建 `settlement_imports.py`、`settlements.py`、`settlement_observability.py`；迁出 11 个端点及相关 helper/模型；聚合器 include | A | 全不变量；`equity-curve` 在 detail 前 | 3 文件、settlement 测试迁移、OpenAPI diff、r1b |
| E1-C trades/signals | 新建 `trades.py`；迁出 3 个端点及 5 个 helper | A | 全不变量；FIFO/unknown_fields 行为不变 | `trades.py`、`test_trades_list` 等迁移、OpenAPI diff |
| E1-D positions | 新建 `positions.py`；迁出 1 个端点及 9 个 helper/常量 | A | 全不变量；柜台优先/本地回退/稳定分页不变 | `positions.py`、持仓测试迁移、OpenAPI diff |
| E1-E account-summary | 新建 `account_summary.py`；迁出 1 个端点及 4 个 helper | A | 全不变量；field_sources/equity=Balance 口径不变 | `account_summary.py`、摘要测试迁移、OpenAPI diff |
| E1-F orders | 新建 `orders.py`、`order_amend.py`；迁出 3 个端点及 cancel/amend helper/常量 | A | 全不变量；outbox/撤单确认/409/504/502 语义不变 | 2 文件、orders/amend/cancel 测试迁移、OpenAPI diff、r1b |
| E1-G reconciliation/heartbeat | 新建 `reconciliation.py`、`heartbeat.py`；迁出 2 个端点及 helper | A | 全不变量；Redis 不可用降级行为不变 | 2 文件、对账测试迁移、OpenAPI diff（2026-12-07 已完成） |

批次顺序结论：**先 A 共享层，再 B settlements，最后 F orders**。settlements 先于 positions 的理由：settlements 测试独立、helper 自包含、行数收益最大；positions 与 account-summary 共享投影/柜台快照 helper，放后更稳。orders 含撤改单 outbox/状态机，风险最高，放最后。

## 7. 验收标准（供 test 消费）

| 编号 | 验收项 | 命令 / 操作 | 通过判定 |
|---|---|---|---|
| E1-AC-01 | OpenAPI 契约不变 | 批前：`cd backend && PYTHONPATH=src python3 -c 'import json; from futures_trading.processes.api_dashboard import app; json.dump(app.openapi(), open("/tmp/openapi.before.json","w"), ensure_ascii=False, sort_keys=True, indent=2)'`；每批后同命令生成 `/tmp/openapi.after.json`，再用脚本按 path/method 排序比较 | `paths` 的 method 集合、operationId、tags、security、parameters、requestBody/responses schema 无差异；仅允许 `paths` JSON 顺序差异 |
| E1-AC-02 | 进程与路由回归 | `bash scripts/agent/test.sh r1b` | `0 failed, 0 error`；无 `warnings summary` |
| E1-AC-03 | 受影响定向测试 | 按批次跑：B `test.sh pytest tests/processes/test_settlement_*`；C `test_trades_list.py`；D/E/G 对应文件；F `test_order_cancel.py test_order_amend.py test_cancel_outbox.py` | 全部 0 failed/0 error |
| E1-AC-04 | 体量下降 | `python3 scripts/quality/file_size.py check --scope backend --base HEAD`；`wc -l backend/src/futures_trading/trading/router/trading.py` | 退出 0；新文件 ≤600 行（warn）/≤800（fail）；`trading.py` 每批净减，最终 ≤300 |
| E1-AC-05 | 依赖方向 | `cd backend && PYTHONPATH=src .venv/bin/lint-imports --config .importlinter` | 退出 0；`.importlinter` 无新增 `ignore_imports` |
| E1-AC-06 | 无兼容 re-export | `rg "router import trading as trading_module" backend/tests`；`rg "trading_module\." backend/tests` | 第一条为 0；第二条仅允许聚合器 `router` 断言（若保留需 reviewer 注明） |
| E1-AC-07 | 路由顺序 | `bash scripts/agent/test.sh pytest tests/processes/test_settlement_equity_router.py -q`；另用 TestClient/现有测试请求 `GET /api/trading/settlements/equity-curve` | 返回预期 200/业务响应，不出现 `settlement_id` 解析 422 |
| E1-AC-08 | 范围与行为 | `git diff --stat`；`git diff -- backend/src/futures_trading/trading/router` | 仅 router 与测试/文档；非 router 业务文件零 diff；diff 中无逻辑/错误码/字段变化 |
| E1-AC-09 | 基线收紧 | 最后一批后：`python3 scripts/quality/file_size.py baseline --scope backend --update --reason "G-01-E1 route split"` | `trading.py` 退出 frozen 清单（3213 → 42 行，已 <3000）；新增文件不进入 frozen；见 §11 翻转说明 |

## 8. 失败路径（fail-closed）

| 场景 | 行为 |
|---|---|
| OpenAPI 出现任一 path/method/schema 差异 | 本批失败，回滚本批，不合并；禁止“先合再修” |
| 测试只能靠保留 `trading_module` re-export 才通过 | 停止，修正测试 import/patch 目标；禁止兼容别名 |
| 出现循环 import 或 import-linter 新违规 | 停止，调整 `trading_shared` 边界或 helper 归属 |
| 新文件 >600 warn / >800 fail | 停止，按 §3.1 继续拆文件；禁止放宽阈值 |
| 静态路径被参数路由捕获（如 `equity-curve` → `{settlement_id}`） | 停止，恢复注册顺序；禁止改 path 规避 |
| 需要改业务逻辑/错误码/DB/状态机才能拆 | 停止，回 architect/用户，不在 E1 顺手改 |
| `r1b` 出现既有用例红且无法判定归属 | 停止，按 `test.md` 先判归属；不得以定向绿替代 |
| reviewer 2 轮后仍有阻塞 | 停止，回主 agent 重新评估批次边界 |

## 9. 非目标

- 不做目录大搬迁（`trading/` → 顶层模块），不改 `api_dashboard` 之外的组合根。
- 不改业务契约、DB schema、订单/对账/结算状态机、账号隔离、时区口径。
- 不顺手修 helper 重复（`_fmt` 等跨文件复用只做归位，不做语义合并）。
- 不拆 `application/`/`processes/`（属 G-01-E2/E3）。
- 不新增前端、不新增端点、不改前端调用。
- 不把测试覆盖率、noqa/type-ignore 清零作为本任务目标。

## 10. 风险与待确认

1. **`signals` 归属**：题目 7 组未列，本设计并入 `trades.py`；若要求单独文件，需确认（会多一个 ~30 行文件）。
2. **测试 patch 大迁移**：E1-A 会把 9 个测试文件的 `trading_module.database` 改为 `trading_shared.database`；这是“避免 re-export”的必然成本，请确认接受一次性机械改动。
3. **600/800 体量线**：脚本 warn=600、fail=800；本设计按 ≤600 规划，`settlement` 拆 3 文件、`orders` 拆 2 文件；是否接受该粒度？
4. **OpenAPI 比较口径**：建议 operationId 也必须完全一致（函数名不变即可满足）；若只要求 path/method/schema，需明确放宽。
5. **`api_dashboard` 聚合器路径**：保持 `...router.trading import router`；不改为按子 router 逐个 include。请确认。
6. **`file_size` 基线收紧时机**：本设计放在 E1-A..G 最后一步；若 project 要求由 product 收口统一收紧，可移出 E1-AC-09。
7. **`CANCELLABLE_ORDER_STATUSES` 归属**：放 `orders.py`，`order_amend.py` 不依赖它；若后续 amend 需要，改为 `trading_shared`，本批不做。

## 11. E1 落地记录与基线翻转说明（2026-12-07）

**收口状态：** A–G 全部完成；`trading.py` 由 3,213 行降至 42 行（仅聚合器），
`trading/router/` 当前 29 个 `.py`（含 `__init__.py`）、8,883 行。E1 期间无业务/契约/DB 改动。

**G 批（reconciliation/heartbeat）证据：**

- 新增 `reconciliation.py`（300 行，含 `_RECONCILE_STATUS_DEFAULTS`/解析/降级/聚合 helper）与
  `heartbeat.py`（48 行，仅 `worker_heartbeat`）；父 router 保留 prefix/tags，子路由相对路径。
- OpenAPI before/after（HEAD `40e3d84` vs 工作区）`diff` 0 行、97 paths 完全一致。
- `test_trading_router.py` 的 `trading_module` 引用清零，改为
  `from ...router import reconciliation as reconciliation_module`；`rg "router import trading as" backend/tests` = 0。
- 定向 `test_trading_router.py -k reconciliation`：8 passed；`r1b`：1433 passed；
  `ratchet backend` exit 0；import-linter 3 kept / 0 broken。

**设计偏差（以实际代码为准）：**

1. **B 批父 router prefix 策略**：实际为“父 router 保留 `prefix="/api/trading", tags=["trading"]`，
   子 router `APIRouter()` + 相对路径”，而非初稿的“每个子 router 自带 prefix/tags”。
   初稿写法会被父 `include_router` 二次拼接成 `/api/trading/api/trading/...`，B 批落地时已纠正，
   详见 §4.1。
2. **`_account_environment` 归属**：D 批下沉 `trading_shared`（positions 与 account_summary 共用），
   不归 positions/account_summary 任一子模块，详见 §3.3。
3. **`order_amend.py` 656 行**：超过 600 warn 线（<800 fail），是本批唯一 WARN 文件。
   没有在本批继续拆分：拆分会触碰撤单确认/重下 outbox 状态机，超出“纯搬运”范围；
   已知风险留待后续批次，不通过放宽阈值或写入 frozen 绕过。

**`file_size` 基线翻转（AC-09）：**

- 运行 `python3 scripts/quality/file_size.py baseline --scope backend --update --reason "G-01-E1 route split"`。
- `trading.py` 从 `frozen` 清单移除（3,213 → 42，已 <3000）；新增 `reconciliation.py`/`heartbeat.py`
  不进入 `frozen`（均 <600）。
- 同步对齐两项存量：`trade_gateway.py` frozen 6,699 → 6,698（HEAD 实际值，收缩）；
  `test_trading_router.py` warn 2,447 → 2,454（E1 测试 patch 迁移 +7 行，仍在 allowance 100 内）。
  warn 不参与 fail 门禁；该调整只是对齐实际值，不代表放宽 fail 线。
- `baseline` 一致性检查（不带 `--update`）与 `check --scope backend` 均 exit 0。
