# G-09-A 命名与注释只读盘点（临时报告）

> 性质：只读审计，未修改任何业务代码，未 commit。
> 范围：`backend/src`、`backend/tests`、`frontend/src`、`frontend/tests`、`frontend/tests/e2e`。
> 方法：正则 + 逐行人工判读（未做 Python AST；重点在注释/标识符语义，正则足够）。
> 复现命令见文末附录。

---

## 0. 结论摘要

1. **前端文件名已合规**：E2E/seed 文件名中的批次前缀为 0，`backend/tests/processes/test_e2e_file_naming.py` 是强制门禁，属于永久规则证据（A 类），不要删。
2. **真正的“过期开发批次”主要沉淀在注释和测试标题里**，不在标识符/文件名里：
   - 批次 token 命中 2484 行 / 439 文件；其中裸批次/需求编号 1182 行、`Wave` 批次说明 80 行。
   - 前端测试标题含批次 40 行（D 类，可直接语义化重命名）。
   - 后端测试 docstring/`def test_` 含批次 533 行（D/B 类）。
3. **永久业务规则必须保留编号**：`INV-*`（含 `INV-R10-*`、`INV-O*`、`INV-B*`、`INV-S*`、`INV-F10-*` 等）共 221 行，是风控/订单/结算不变量，不应按“批次”清理。
4. **高频词多为误报或业务语义**：
   - `legacy` 839 行，绝大多数是策略版本枚举 `LEGACY`、`legacy_repair` 正式功能，不是“废弃代码”。
   - `临时` 58 行，多为临时文件/临时库/临时账号，不是开发临时方案。
   - `过渡` 26 行，多为 CTP 订单状态过渡，不是“过渡期代码”。
   - 日期 2157 行，绝大多数是行情/合约/测试数据日期与对拍证据，不是批次日期。
5. **TODO/FIXME/HACK/XXX 均为 0**，不存在大量待办腐化。
6. 最值得动手的 C 类是 **A0-E09 一次性门禁**和 **最老 `Wave 1-A` 注释**；最值得动手的 D 类是 **前端测试标题**与 **后端测试 docstring**。

---

## 1. 扫描口径

### 1.1 批次式标识符

匹配 `\b[BWPFRSOGE][0-9]{1,4}\b`，并单独扫描下划线式 `b7_`/`f80_`/`w12_` 等。

判定规则：

| 类别 | 规则 | 处理 |
|---|---|---|
| 永久业务规则 | 以 `INV-`、`R-22`、`Q-R` 前缀引用（如 `INV-R10-12`） | A 保留 |
| 开发批次/波次 | `Wave ...`、`批次`、`本批`、裸 `B7/W12/F80/S2/O4/E09` 等 | B/C/E |
| 优先级/设计阶段 | `P0`–`P5` | E 需人工判断 |
| 误报 | `noqa` 规则码（F401/B027/B009/B023/E402/S102）、合约代码（B2701/G500/G100）、测试数据（R24/R25/R44/R04/R05/R1） | 排除 |

注意：**同一个 token 可能兼有两类语义**。例如 `S2` 既出现在 `Wave S2-C`（批次）也出现在 `INV-S2-16`（永久不变量）；`B2` 既出现在 `Wave RC-B2` 也出现在 `INV-B2-22`。因此不能按 token 名称一刀切，必须看上下文前缀。

### 1.2 注释/标记词

扫描：`TODO`、`FIXME`、`HACK`、`XXX`、`兼容`、`临时`、`过渡`、`旧`、`deprecated`、`legacy`、日期（`YYYY-MM-DD`、`YYYYMMDD`）。

---

## 2. 总量统计

### 2.1 扫描规模

| 指标 | 数值 |
|---|---|
| 扫描源码文件（排除 `__pycache__`/`*.pyc`/`egg-info`） | **768** |
| `backend/src` | 202 |
| `backend/tests` | 257 |
| `frontend/src` | 142 |
| `frontend/tests` | 167（含 e2e 63） |

### 2.2 批次 token 命中

| 指标 | 数值 |
|---|---|
| 命中行 | **2484** |
| 命中文件 | **439** |
| `backend/src` | 1204 行（批次类 521） |
| `backend/tests` | 835 行（批次类 458） |
| `frontend/src` | 224 行（批次类 151） |
| `frontend/tests` | 221 行（批次类 132） |

行级主分类（一行只归一类，按 `noqa/误报 → INV → Wave/批次 → P0-P5 → 裸批次` 优先级判定）：

| 主分类 | 行数 |
|---|---:|
| 裸批次/需求编号（如 `B8-D`、`O4-D`、`W3-07`、`F80-C2`） | **1182** |
| 优先级/设计阶段（`P0`–`P5`） | **958** |
| 永久规则引用（`INV-*` / `R-22` / `Q-R`） | **221** |
| 显式 Wave/批次（`Wave S2-C`、`批次2`、`本批`） | **80** |
| 误报（lint 规则码/合约数据） | **43** |
| 合计 | 2484 |

### 2.3 token 频次 Top 25

| token | 次数 | 主要语义 |
|---|---:|---|
| `P1` / `P0` / `P2` | 415 / 401 / 197 | 优先级/阶段，不是批次 |
| `B8` | 251 | 策略 IR/向导批次 |
| `F80` | 177 | CTP 行情/手动查看批次 |
| `O4` | 92 | outbox 指令种类阶段 |
| `W12` | 90 | 策略版本/结算工作批次 |
| `S2` / `S3` | 81 / 72 | 结算波次；同时有 `INV-S2-*`/`INV-S3-*` |
| `B1` / `B7` / `B3` / `B2` / `B4` / `B5` / `B6` / `B9` | 81/71/52/46/16/5/27/15 | 业务批次；`B2/B3/B4` 也有 `INV-B*` |
| `F10` | 63 | 人工平仓；`INV-F10-*` 是永久不变量 |
| `R10` | 50 | **永久风控不变量 `INV-R10-*`** |
| `W3` / `W2` / `W1` | 73 / 66 / 47 | 工作包 |
| `O2` / `O1` | 40 / 27 | outbox 阶段 |
| `G1`/`G2`/`G3` | 11/14/8 | `Wave RC-G*` 换月 |
| `E1`/`E2`/`E0x` | 17/8/若干 | `G-01-E1-*`、`A0/A2c-E0x` 测试批次点 |

完整频次表可用附录命令复现。

### 2.4 注释标记词统计

| 关键词 | 命中行 | 命中文件 | 语义判读 |
|---|---:|---:|---|
| `TODO` | 0 | 0 | 无 |
| `FIXME` | 0 | 0 | 无 |
| `HACK` | 0 | 0 | 无 |
| `XXX` | 0（排除 `xxxx`） | 0 | 无 |
| `兼容` | 142 | 81 | 多为旧字段/旧协议兼容，E 类 |
| `临时` | 58 | 32 | 多为临时文件/临时库/临时账号，误报为主 |
| `过渡` | 26 | 约 20 | 多为 CTP 状态过渡，误报为主 |
| `旧` | 1610 | 378 | 大量业务语义（旧值/新值），需短语过滤 |
| `deprecated` | 12 | 约 8 | 少数真 `@deprecated` 兼容 |
| `legacy` | 839 | 119 | 多为业务枚举 `LEGACY`/`legacy_repair`，非废弃 |
| `YYYY-MM-DD` | 2157 | 220 | 多为行情数据/合约/对拍证据 |
| `YYYYMMDD` | 194 | 约 40 | 多为 `TradeDate`/结算单测试数据 |

---

## 3. 批次式标识符明细与分类

### 3.1 A 类：永久业务规则/不变量（保留，不要按批次清理）

证据：`INV-*` 共 477 处引用、221 行。典型：

| file:line | 原文（截断） | 说明 |
|---|---|---|
| `backend/src/futures_trading/trading/application/outbox_consumer_support.py:222` | `INV-R10-12：每次拒绝必须同时落 risk_events 与 audit_log` | 风控不变量，永久 |
| `backend/src/futures_trading/trading/application/order_outbox.py:671` | `保证过期指令绝不因 ack 超时而被重新投递（INV-O6）` | outbox 永久不变量 |
| `backend/src/futures_trading/trading/application/outbox_order_execution.py:134` | `INV-O7/O14：payload.account_id 必须等于行 account_id` | 账号一致性不变量 |
| `backend/src/futures_trading/trading/domain/roll_policy.py:1` / `trading/infrastructure/persistence/models.py:428` | `Wave RC-F1` / `RC-F1 / INV-ROLL-10/11` | 换月不变量，永久 |
| `backend/src/futures_trading/trading/application/protective_order_service.py:2316` | `INV-B020-03` | 保护单不变量 |
| `backend/tests/processes/test_trade_gateway.py`（多处） | `INV-...` 断言 | 测试固化不变量，保留 |
| `backend/tests/processes/test_e2e_file_naming.py:1-109` | 命名门禁：禁止 `b7_`/`f80_` 文件名 | **永久规则 + 事故证据，A 类** |
| `backend/tests/support/a0_workspace_snapshot.json:7` | `A0-E09 是采集时点的一次性门禁...` | 冻结基线证据，A 类 |
| `backend/tests/support/backtest_equivalence_baseline.py:1612` | `## A0-E09 工作区边界（采集时点）` | 冻结基线证据，A 类 |
| `backend/src/futures_trading/trading/application/strategy.py:131,159` | `2026-11-27 rb 对拍 trade41 归因` | 事故/实证证据，A 类 |
| `backend/src/futures_trading/trading/application/protective_order_service.py:538` | `W12-B1-C07：移动止损已下线（R-08/UI 入口已删）` | 下线决策证据，A 类 |

> 结论：`INV-*` 编号中的 `R10/O6/O7/O14/B020/F10/S2/S3` 等看起来像批次前缀，但语义是**不变量编号**，属于 A 类。审计脚本必须排除 `INV-` 上下文。

### 3.2 B 类：批次号出现在行为说明注释中（改写为行为描述）

典型（建议保留行为，删掉/弱化批次号）：

| file:line | 原文（截断） | 疑似过期原因 |
|---|---|---|
| `backend/src/futures_trading/common/settings.py:116` | `B8-C4/D-B8-01：LIVE next_open 能力门禁（tick 压测结论）` | 批次完成后 `B8-C4` 无追溯价值 |
| `backend/src/futures_trading/common/settings.py:92` | `F80-C1：CTP 行情动态订阅/退订（docs/features/inventory.md §8.8）` | 应改为“动态订阅/退订”行为说明 |
| `backend/src/futures_trading/trading/infrastructure/persistence/models.py:205` | `W12-C1-0：默认版本指针...` | 行为本身可独立表达 |
| `backend/src/futures_trading/trading/infrastructure/persistence/models.py:303` | `W12-C1-0 / R-10：启动时冻结的策略级保证金风控配置` | 保留 `R-10` 语义，批次号可去 |
| `backend/src/futures_trading/trading/infrastructure/ctp/adapters.py:1339` | `W2-05：旧实现返回 Available（可用资金），展示的 equity 偏小` | 用“曾用 Available 导致 equity 偏小”即可 |
| `backend/src/futures_trading/trading/infrastructure/ctp/adapters.py:1928` | `B3：ErrorID=26 ... 不是拒单` | 批次号无意义，保留业务判定 |
| `backend/src/futures_trading/trading/router/settlement_observability.py:89` | `结算单自动拉取摘要（admin-only；W3-17）` | 删 `W3-17` |
| `frontend/src/views/BacktestView.vue:1135` | `B8：LEGACY 版本只读，不进入回测版本下拉` | 改“LEGACY 只读” |
| `frontend/src/views/StrategyWizardView.vue:2` | `B8-D 新建策略向导 /strategies/new ...` | 改“新建策略向导” |
| `frontend/src/api/market.ts:8` | `B7/R-20：交易所适当性分组对外值` | `B7` 可去，`R-20` 视需求编号策略定 |
| `frontend/src/api/settlements.ts:39` | `W12-B1-C20：自动识别格式导入的响应` | 改“自动识别格式导入” |
| `backend/src/futures_trading/trading/infrastructure/persistence/models.py:82` | `品种成本配置版本（Wave RC-B1/B2，设计 §8）` | Wave 可去，保留设计章节 |

范围估计：显式 `Wave` 注释 74 文件 / 101 行；裸批次注释约 1000+ 行，其中相当部分是 B 类可改写。

### 3.3 C 类：过期，建议删除

证据集中在“一次性门禁/已冻结/最老 Wave”：

| file:line | 原文（截断） | 为什么可删 |
|---|---|---|
| `backend/tests/application/test_equivalence_baseline.py:6` | `A0-E09 是采集时点的一次性门禁，已冻结为` | 自述“一次性、已冻结”，批次号已无追踪价值 |
| `backend/tests/application/test_equivalence_baseline.py:179` | `# 证据仍随每次采集刷新，并明确标注 E09 为采集时点门禁。` | 同上 |
| `backend/tests/application/test_equivalence_baseline.py:181` | `assert "A0-E09 工作区边界（采集时点）" in report` | 断言文案若同步改，可去编号 |
| `backend/tests/support/a0_workspace_snapshot.json:7` | `"policy": "A0-E09 是采集时点的一次性门禁..."` | 证据本身保留，编号可去或加“历史” |
| `backend/tests/support/backtest_equivalence_baseline.py:1612` | `"## A0-E09 工作区边界（采集时点）"` | 同上 |
| `frontend/src/views/BacktestView.vue:288` | `` `report.cost`。旧任务（B2 之前）两者都没有，不能按 0 展示。`` | “B2 之前”对当前读者无意义，可改“缺字段的历史任务” |
| `frontend/src/api/market.ts:5` | `W12-B1-C18 旧流动性六档（B7 兼容期保留，语义不变；勿用于新分组）` | 若后端旧字段已删则整段删；否则改“兼容字段” |
| `frontend/src/api/market.ts:57` | `B7 兼容期：旧六档（语义不变），新字段缺失时前端回退它` | 同上 |
| `backend/src/futures_trading/trading/infrastructure/reconciliation_service.py:152`（同类） | `归属判断（Wave 1-A 之前的旧数据）` | 最老 Wave，若旧数据已迁移可删；否则改“历史数据” |
| `backend/src/futures_trading/trading/infrastructure/bar_aggregator.py:7` / `bar_aggregation.py:3,20,28` | `2026-11-16 review 修复` / `2026-11-17 review S1` | 评审日期是过程痕迹，可合并为行为说明 |

### 3.4 D 类：重命名（标识符/测试名）

**文件名：0 命中。** `test_e2e_file_naming.py` 已保证 E2E spec/seed 不使用 `b7_`/`f80_`/`s02_` 等前缀。

**变量名/函数名：0 命中。** 下划线批次变量仅出现在命名门禁测试的示例字符串中：

- `backend/tests/processes/test_e2e_file_naming.py:25,67-74`（`b7_foo.spec.ts` 等测试夹具，A 类保留）。

**前端测试标题：40 行**（D 类，建议改成页面/行为语义）：

| file:line | 现标题 | 建议 |
|---|---|---|
| `frontend/tests/strategy_wizard.spec.ts:203` | 新建策略向导（B8-D） | 新建策略向导 |
| `frontend/tests/time_display.spec.ts:11` | P2-05 时间展示 | 时间展示 |
| `frontend/tests/settlements_view.spec.ts:652` | SettlementsView 详情板块（S2-C） | 结算详情板块 |
| `frontend/tests/backtest_timeline.spec.ts:59` | 回测状态时间线（B8-D） | 回测状态时间线 |
| `frontend/tests/condition_tree_editor.spec.ts:43` | 条件树编辑器（B8-D） | 条件树编辑器 |
| `frontend/tests/trading_desk_open_orders.spec.ts:94` | 挂单 Tab 时间展示（P2-05） | 挂单时间展示 |
| `frontend/tests/store.spec.ts:226` | 清空旧数据（W3-01/W3-02） | 切换账号清空旧数据 |
| `frontend/tests/store.spec.ts:263` | tradeAccounts 交易上下文只认本人（W12-A/S-11） | 交易上下文只认本人 |
| `frontend/tests/store.spec.ts:305` | SSE 错误状态（W12-A/F-11） | SSE 错误状态 |
| `frontend/tests/protective.spec.ts:265` | P0 原因码映射... | 保护单原因码映射（`P0` 是严重级别，非批次，可保留） |
| `frontend/tests/strategy_ir.spec.ts:212` | B8 UI 修复的纯函数 | 策略 IR 纯函数 |
| `frontend/tests/accounts_view.spec.ts:238` | 账号列表行化（P2-17） | 账号列表行化 |
| `frontend/tests/strategy_detail.spec.ts:493` | 策略详情（B8-D） | 策略详情 |
| `frontend/tests/trade_detail_modal.spec.ts:66` | 时间展示（P2-05） | 成交详情时间展示 |
| `frontend/tests/backtest_scan.spec.ts:323` | 参数扫描表单（B6.5 / R-11.7/11.8/11.9） | 参数扫描表单 |
| `frontend/tests/strategy_create_form.spec.ts:103` | 新建策略入口（B8-D） | 新建策略入口 |
| `frontend/tests/errors.spec.ts:64` | 挂单 amend/撤单错误码（P2-18） | 挂单 amend/撤单错误码 |
| `frontend/tests/order_panel.spec.ts:853` | 实盘行情门（F80-C2） | 实盘行情门 |
| `frontend/tests/order_panel.spec.ts:937` | 显式交易账号（P2-02） | 显式交易账号 |
| `frontend/tests/accounts_api.spec.ts:82` | CTP 服务窗口 ctp_session_profile（F80-D） | CTP 服务窗口 |
| `frontend/tests/accounts_api.spec.ts:192` | 账号列表 owner 作用域（P2-01） | owner 作用域 |
| `frontend/tests/market_store.spec.ts:608` | 盘中异源仍按 F80 整块切换 | 异源整块切换 |
| `frontend/tests/order.spec.ts:212` | 平仓超量不再由前端拦截（W3-05 ...） | 平仓超量以后端快照为准 |
| `frontend/tests/e2e/account_trading_scope.spec.ts:109` | P2-02a 无激活账号... | 无激活账号：禁用下单/平仓 |
| `frontend/tests/e2e/account_trading_scope.spec.ts:129` | P2-02b 单账号开仓... | 单账号开仓携带 account_id |
| `frontend/tests/e2e/account_trading_scope.spec.ts:154` | P2-02c 多账号平仓... | 多账号平仓携带新 account_id |
| `frontend/tests/e2e/accounts.spec.ts:678` | 交易账号：CTP 服务窗口（F80-D） | 交易账号：CTP 服务窗口 |
| `frontend/tests/e2e/market_bar_source_screenshots.spec.ts:567` | ...P0 原因 1440/900/760 | 保留 `P0`（严重级别） |
| `frontend/tests/e2e/market_liquidity_groups.spec.ts:96` | B7 流动性分组 | 流动性分组 |
| `frontend/tests/e2e/account_context.spec.ts:22` | W3-01 账户上下文强制化 | 账户上下文强制化 |
| `frontend/tests/e2e/account_context.spec.ts:90` | W3-02 切换账号清空与竞态 | 切换账号清空与竞态 |
| `frontend/tests/e2e/account_context.spec.ts:145` | W3-03 失败三态 | 账户上下文失败三态 |
| `frontend/tests/e2e/account_context.spec.ts:189` | W3-04 来源与新鲜度 | 来源与新鲜度 |
| `frontend/tests/e2e/account_context.spec.ts:215` | W3-05 可平量以后端为准 | 可平量以后端为准 |
| `frontend/tests/e2e/follow_active_account.spec.ts:98` | W3-06 保护单跟随激活账号 | 保护单跟随激活账号 |
| `frontend/tests/e2e/follow_active_account.spec.ts:168` | W3-07 结算跟随激活账号 | 结算跟随激活账号 |
| `frontend/tests/e2e/market-source.spec.ts:171` | F80-C2 行情来源与质量展示 | 行情来源与质量展示 |
| `frontend/tests/e2e/manual_close_auto_cancel.spec.ts:79` | 人工平仓归零 → 保护单自动撤销（F-10-P1 真实后端） | 人工平仓归零 → 保护单自动撤销 |
| `frontend/tests/kline_chart_focus.spec.ts:129` | KLineChart 成交定位（B2） | K 线成交定位 |
| `frontend/tests/instance_monitor_events.spec.ts:157` | 实例监控时间线（B8-D events 分页） | 实例监控时间线 |

**后端测试 docstring/`def test_` 批次：533 行**，Top 文件：

| 文件 | 命中 |
|---|---:|
| `backend/tests/processes/test_trade_gateway.py` | 68 |
| `backend/tests/application/test_broker_sync.py` | 30 |
| `backend/tests/infrastructure/test_ctp_adapters.py` | 22 |
| `backend/tests/application/test_margin_risk.py` | 18 |
| `backend/tests/processes/test_trading_router.py` | 17 |
| `backend/tests/processes/test_strategy_live_core.py` | 12 |
| `backend/tests/processes/test_margin_guard.py` | 12 |
| `backend/tests/infrastructure/test_quote_snapshot_reader.py` | 12 |
| `backend/tests/application/test_strategy_live_runtime.py` | 10 |
| `backend/tests/application/test_protective_orders.py` | 10 |
| `backend/tests/application/test_fill_writer.py` | 10 |
| `backend/tests/processes/test_settlement_fetcher.py` | 9 |

代表：

- `backend/tests/persistence/test_order_outbox_migration.py:1`：`O1-A 迁移验证` → `order_outbox 迁移验证`
- `backend/tests/persistence/test_strategy_current_version_migration.py:1`：`W12-C1-0 migration` → `策略当前版本迁移`
- `backend/tests/application/test_pending_state_machine.py:1`：`A2c pending 状态机（A2c-E01/E05/E08）` → 保留“pending 状态机”
- `backend/tests/application/test_scan_slow_execution.py:1`：`A2c/A3 慢执行扫描契约（A2c-E09）` → `慢执行扫描契约`

### 3.5 E 类：需人工判断

| 子类 | 规模 | 判断要点 |
|---|---:|---|
| `P0`–`P5` 优先级/设计阶段 | 958 行 | `P0` 也用于“严重级别”（`protective.ts:342`、`RollsView.vue:1018`），不能盲删；设计文档章节 `P3/P4/P5` 属于永久设计编号 |
| `旧响应`/`旧后端` | 121 / 34 行 | 前端兼容旧 API 响应；若后端已统一契约则可删，否则改“兼容缺省字段” |
| `legacy` / `LEGACY` | 839 行 | 策略版本枚举与 `legacy_repair` 是正式业务，**不是废弃代码**；仅 `legacy_repair.py` 模块名本身是业务概念 |
| `临时` | 58 行 | 多为临时文件/临时库/临时账号；少数如 `ctp/worker.py:10` “临时绕行”、`maintenance.py:28` “临时覆盖”需人工判断是否仍成立 |
| `过渡` | 26 行 | 多为 CTP `OrderStatus=3/5` 过渡回报；`mapping.py:114` 的 “过渡回报” 是业务术语 |
| 合约/测试数据 | 43 行 | `B2701`（合约）、`G500/G100`（权限/品种）、`R24/R25/R44/R04/R05`（排名数据）是误报 |
| 注释日期 | 2157 行 | 多数是 `TradeDate "20261103"`、合约链、bar 时间；真正“评审/决策日期”约几十行，见 3.3 |

---

## 4. 注释标记词：重点证据

### 4.1 兼容（142 行 / 81 文件）

Top 文件：`backend/tests/processes/test_trading_router.py:7`、`frontend/src/lib/instrumentGroups.ts:5`、`backend/src/.../persistence/models.py:5`、`frontend/src/api/market.ts:4`、`backend/src/.../strategy_service.py:4`、`backend/src/.../reconciliation_service.py:4`。

代表与判断：

| file:line | 原文（截断） | 判断 |
|---|---|---|
| `backend/src/futures_trading/common/settings.py:20` | `兼容旧名：历史变量名 ATS_PERSIST_MIN1 ...` | 若旧变量仍支持，保留；否则删 |
| `backend/src/futures_trading/common/settings.py:244` | `兼容旧变量 ATS_PERSIST_MIN1 ... 旧变量仅作回退` | E，确认是否仍有部署使用 |
| `backend/src/futures_trading/trading/infrastructure/persistence/models.py:1604` | `ORDER（默认，兼容 O1 历史行）/ CANCEL` | B，改“兼容历史行” |
| `backend/src/futures_trading/trading/infrastructure/parquet_store.py:54` | `旧文件可能没有 series，读取按空值兼容` | A/B，数据格式兼容仍有效 |
| `frontend/src/lib/instrumentGroups.ts`（多处） | 旧六档/新分组兼容 | E，取决于后端字段是否已下线 |
| `frontend/src/api/accounts.ts:143` | `@deprecated W-MA-A 旧响应；仅用于兼容...` | 真 deprecated，E |

### 4.2 旧（1610 行 / 378 文件）

`旧` 单独出现太多，按“演进语义短语”过滤后更有意义：

| 短语 | 次数 | 处理 |
|---|---:|---|
| 旧响应 | 121 | E，前端兼容旧 API |
| 旧后端 | 34 | E，同上 |
| 旧实现 | 36 | B，改为“曾用实现...” |
| 旧任务 | 29 | B/C，测试/回测历史任务 |
| 旧数据 | 42 | B/C，确认是否仍需迁移兼容 |
| 旧行为 | 15 | B |
| 旧版本 / 旧逻辑 / 旧代码 / 旧字段 / 旧表 | 7/9/5/13/10 | B |
| 旧接口 / 旧路径 / 旧方案 / 旧契约 / 旧模型 / 旧算法 | 0/2/1/2/0/0 | 少 |

代表（B 类改写）：

| file:line | 原文（截断） | 原因 |
|---|---|---|
| `backend/src/futures_trading/trading/infrastructure/bar_aggregator.py:79` | `（旧实现直接累加，1 分钟 bar 会得到数十万手的错误量，已修）` | 改“曾直接累加导致量级错误，已修为...” |
| `backend/src/futures_trading/trading/infrastructure/ctp/adapters.py:726` | `旧实现要求 kind == SUBSCRIBE_RESULT...判成失败` | 同上 |
| `backend/src/futures_trading/trading/application/execution.py:171` | `旧实现对所有单都调用 _chase_price...` | 同上 |
| `backend/src/futures_trading/trading/application/order_projection.py:4` | `旧实现只有 FillWriter 在成交时才写 orders...` | 同上 |
| `backend/src/futures_trading/trading/application/roll.py:254` | `旧实现按...` | 同上 |

### 4.3 临时/过渡/deprecated（多为误报）

- `临时`：`conftest.py` 的临时库、`parquet_store.py` 的临时文件、E2E 临时账号——**正常技术用法，不清理**。
- 少数需判断：
  - `backend/src/futures_trading/trading/infrastructure/ctp/worker.py:10`：`...的临时绕行。`
  - `backend/src/futures_trading/processes/maintenance.py:28`：`...临时覆盖`
- `过渡`：`ctp/mapping.py:114-122`、`ctp/adapters.py:1972` 等均为订单状态过渡语义，**不是开发过渡期**。
- `deprecated`：
  - `frontend/src/api/accounts.ts:143` 真兼容标记，E。
  - `backend/tests/.../test_trailing_deprecated_is_422`、`test_create_rejects_trailing_as_deprecated` 是业务下线行为测试，A/B。

### 4.4 日期

- `YYYYMMDD` 194 行：`"TradeDate": "20261103"`、结算单 `TradingDay` 等测试数据，**不是批次日期**，保留。
- `YYYY-MM-DD` 2157 行：绝大多数是行情/合约/bar 时间（如 `2026-01-05` 起始、合约链 `2026-01-05: rb2605`）。
- 真正“开发/评审日期”样例（B/C）：

| file:line | 原文（截断） | 处理 |
|---|---|---|
| `backend/src/futures_trading/trading/infrastructure/bar_aggregator.py:7` | `覆盖判定（2026-11-16 review 修复）` | B，删日期 |
| `backend/src/futures_trading/trading/infrastructure/bar_aggregation.py:3` | `背景（2026-11-16 TQ 订阅改造）` | B |
| `backend/src/futures_trading/trading/infrastructure/bar_aggregation.py:28` | `（2026-11-17 review S1）` | B |
| `backend/src/futures_trading/trading/infrastructure/bar_canonical_arbiter.py:1` | `canonical bar 仲裁（CTP-B，2026-11-22）` | B |
| `backend/src/futures_trading/trading/infrastructure/ctp/ctp_bar_aggregation.py:1` | `CTP tick → 1m / 多周期 bar 聚合与源频道发布（CTP-A，2026-11-22）` | B |
| `backend/src/futures_trading/common/settings.py:117` | `2026-11-24 用户决定：...` | A，决策证据 |
| `backend/src/futures_trading/trading/application/margin_risk.py:57` | `用户 2026-11-11 确认 30%/90%` | A，决策证据 |
| `backend/src/futures_trading/trading/application/strategy.py:131` | `2026-11-27 rb 对拍 trade41 归因` | A，事故证据 |

---

## 5. 前端专项

| 维度 | 结果 |
|---|---|
| 文件名批次前缀 | **0**（门禁已生效） |
| 变量名/函数名批次前缀 | **0**（仅命名门禁测试夹具） |
| 测试标题批次 | **40 行 / 21 文件**（见 3.4） |
| 注释批次/日期/兼容 | 224 行命中，批次类 151 行 |

前端批次注释集中在：`frontend/src/api/strategies.ts`（21）、`api/market.ts`（12）、`api/settlements.ts`（12）、`api/backtest.ts`（12）、`views/SettlementsView.vue`、`views/AccountsView.vue`、`views/SymbolView.vue` 等。

典型过期/兼容引用：

- `frontend/src/api/market.ts:5,57`：`W12-B1-C18 旧流动性六档（B7 兼容期保留...）` —— C/E。
- `frontend/src/views/BacktestView.vue:288`：`旧任务（B2 之前）` —— C。
- `frontend/src/router.ts:34`：`/manual 已移除：下单统一在品种详情页` —— B，行为说明可保留，路径备注可留。
- `frontend/src/api/protective_orders.ts:6`：`移动止损已下线，新请求不再传 trailing 字段（旧行为 422 ...）` —— A/B，下线行为证据。

---

## 6. 分类汇总（建议动作）

| 类别 | 含义 | 规模（可识别） | 代表 |
|---|---|---:|---|
| **A 保留** | 永久业务规则/事故证据 | `INV-*` 221 行 + 命名门禁/冻结基线/对拍证据 | `INV-R10-12`、`test_e2e_file_naming.py`、`a0_workspace_snapshot.json` |
| **B 改写** | 批次号改为行为说明 | 显式 Wave 101 行 + 大量裸批次注释 + 旧实现 36 行 | `W12-C1-0：默认版本指针` |
| **C 过期删除** | 一次性门禁/最老批次/无意义日期 | 约 30–50 行 | `A0-E09 一次性门禁`、`旧任务（B2 之前）` |
| **D 重命名** | 测试名/标识符语义化 | 前端 40 + 后端 533 | `describe("新建策略向导（B8-D）")` |
| **E 人工判断** | 优先级/兼容/legacy/合约日期 | `P0-P5` 958 + `legacy` 839 + `兼容` 142 + 日期 | `LEGACY` 枚举、`TradeDate 20261103` |

> 注：A–E 不是互斥的行集合；“规模”是可识别的相关行数，存在重叠（例如一行既有 `INV-` 又有 `Wave`）。

---

## 7. Top 高风险文件（按批次类 token 行数）

| 排名 | 文件 | 批次类行 | 永久规则行 | 备注 |
|---:|---|---:|---:|---|
| 1 | `backend/tests/processes/test_trade_gateway.py` | 43 | 0 | 大量测试 docstring 带 `A1-B16-*`、`INV-*` |
| 2 | `backend/src/futures_trading/trading/application/strategy_service.py` | 34 | 9 | `B7/R-22/INV-S*` 混用 |
| 3 | `backend/src/futures_trading/trading/infrastructure/ctp/adapters.py` | 32 | 0 | `W2/B1/B3/P2-04` 注释密集 |
| 4 | `backend/src/futures_trading/trading/infrastructure/persistence/models.py` | 29 | 5 | `Wave RC-B1/B2`、`W12-C1-0`、`O1` |
| 5 | `backend/src/futures_trading/processes/trade_gateway.py` | 29 | 0 | `P0/P1` 与批次混用 |
| 6 | `backend/tests/infrastructure/test_quote_snapshot_reader.py` | 25 | 0 | docstring 批量 `B4/B5/F80` |
| 7 | `backend/tests/infrastructure/test_ctp_adapters.py` | 21 | 0 | `B1/B7/Wave 1-A` |
| 8 | `frontend/src/api/strategies.ts` | 21 | 1 | `INV-B7-S06` 等 |
| 9 | `backend/src/futures_trading/trading/application/strategy_live_runtime.py` | 18 | 0 | 批次说明密集 |
| 10 | `backend/tests/application/test_broker_sync.py` | 18 | 0 | docstring 批次 |
| 11 | `backend/src/futures_trading/trading/application/broker_sync.py` | 16 | 0 | 行为注释带批次 |
| 12 | `backend/src/futures_trading/trading/application/account_service.py` | 16 | 0 | `W3`/`P2` |
| 13 | `backend/src/futures_trading/trading/router/strategies.py` | 15 | 0 | `B7/B8` |
| 14 | `backend/src/futures_trading/processes/strategy_core.py` | 15 | 2 | 批次说明 |
| 15 | `backend/src/futures_trading/trading/infrastructure/ctp/worker.py` | 14 | 1 | `B6/W2/F-115` |

前端高风险：`frontend/src/api/strategies.ts`(21)、`api/market.ts`(12)、`api/settlements.ts`(12)、`api/backtest.ts`(12)、`views/SettlementsView.vue`、`views/AccountsView.vue`。

---

## 8. 建议的后续动作（本次未执行）

1. **先做 D 类（低风险、收益高）**：前端 40 个测试标题 + 后端 533 个测试 docstring 的批次号语义化；不改断言、不改行为。
2. **再做 C 类**：A0-E09 一次性门禁文案去编号；`BacktestView.vue` 的“B2 之前”；`market.ts` 旧六档若已下线则整段删。
3. **B 类分批改写**：优先 Top 15 文件中的源码注释，保留行为说明，去掉 `Wave/B8/W12/W3` 等批次号。
4. **A 类冻结**：建立白名单（`INV-*`、命名门禁、冻结基线、对拍证据、下线决策证据），避免后续脚本误删。
5. **E 类交产品/架构判断**：`P0-P5` 的“严重级别 vs 阶段编号”需区分；`LEGACY` 是业务枚举，禁止当废弃代码清理。
6. **门禁扩展建议**：现有 `test_e2e_file_naming.py` 只管文件名；可增加“测试标题/docstring 禁止裸批次号”的轻量 lint（白名单 `INV-*`/`P0-P5` 严重级别）。

---

## 附录：复现命令

```bash
cd /home/autotoll/repos/AutoTradeSystem
EXCL='--exclude-dir=__pycache__ --exclude-dir=node_modules --exclude-dir=.git --exclude=*.pyc --exclude-dir=*.egg-info'

# 批次 token
grep -rInE $EXCL '\b[BWPFRSOGE][0-9]{1,4}\b' backend/src backend/tests frontend/src frontend/tests

# 标记词
for k in TODO FIXME HACK XXX 兼容 临时 过渡 旧 deprecated legacy; do
  printf "%-12s " "$k"
  grep -rIicE $EXCL "$k" backend/src backend/tests frontend/src frontend/tests | awk -F: '{s+=$2} END{print s+0}'
done

# 日期
grep -rInE $EXCL '20[0-9]{2}-[0-9]{2}-[0-9]{2}' backend/src backend/tests frontend/src frontend/tests
grep -rInE $EXCL '(19|20)[0-9]{6}' backend/src backend/tests frontend/src frontend/tests

# 前端测试标题
grep -rInE $EXCL '(describe|it|test)\(.*\b[BWPFRSOGE][0-9]{1,4}\b' frontend/tests frontend/src --include='*.ts' --include='*.vue'
```

> 本报告为临时审计产物，按项目文档生命周期，闭环后提炼永久规则并删除。
