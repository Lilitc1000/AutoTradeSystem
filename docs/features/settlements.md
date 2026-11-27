# 结算（/settlements）功能基线

> **需求状态以 `docs/features/requirements/current.md`（`v2 FROZEN 2026-11-14`）为准**（相关条目：R-17 等）。
> 2026-11-15 回写：**R-17.1（总盈亏）/R-17.2（两 Tab）已 VERIFIED_DONE**；**B6 后 R-17.3（本人多账号总视图）亦 VERIFIED_DONE**（普通用户总视图仅本人现存账号；已删除账号历史仅 admin 全量可见；真实 API 12/12 + 真实页面 + E2E）；
> R-17.4/17.5/17.6 仍 IMPLEMENTED_UNVERIFIED（明细/权益曲线已有真实后端证据，文件导入与日期预设切换未验）。
> 本文只描述当前行为与证据，不标需求 DONE/PARTIAL；历史验收记录见 git。

> 当前代码事实（2026-11-15 B6 后）：页面已改为「权益 / 结算记录」两 Tab（B2 真实浏览器）；
> 指标含 `total_pnl` 共 13 项；指标按交易日归日（B3.5，`c5d4fc5`）；
> 「结算记录」Tab 支持「当前账号 / 全部账号」切换，本人总视图 `aggregate=true`（B6，`cbe27c5`）；
> 文件导入仍只有 mock 证据。
> **2026-11-19 回写（只补事实，不改需求状态）**：SimNow 7x24 前置 `ReqQrySettlementInfo` 在
> 2026-11-11～2026-11-19 连续 9 天均返回 `ErrorID=0` 但 `Content` 为空（B-018 现状）；当时保留手动文件导入
> 与 15:05 自动持仓快照（`source=ctp:<account_id>`，现已改为 15:30）。历史行 `settlements.id=396`（2026-11-11）
> `settlement_positions=NULL`（`source_missing`）**保留不删除、不回填**；该日 CTP 探针无历史可查。
> **2026-11-25 回写（只补事实，不改需求状态）**：结算第一批（快照 15:30、列表筛选/分页/快照隐藏）、
> 第二批（`settlement_documents` 原文独立表、七板块、详情 API、单文件 CSV 导出）、第三批
> （`settlement_fetch_jobs` 队列 + `settlement_fetcher` 进程 + G/D 双通道）**代码与离线测试已完成，
> 真实 CTP 端到端 T3 未做**；CITIC 真实结算单已导入（`sections_status=parsed`）。三批设计页
> `docs/agents/settlement-v2-design.md`、`docs/agents/settlement-fetch-design.md` **保留不归档**（真实 T3 未收口）。
> 详见 `backlog.md B-018`、`requirements/current.md §0.4`（2026-11-25 delta）。

## 功能描述

`/settlements` 是结算工作台：以当前激活交易账号为上下文，顶部为「权益 / 结算记录」两个 Tab。「权益」Tab 展示日期范围 + **日权益曲线 + 13 项指标（含总盈亏，hover 显示公式）**；「结算记录」Tab 左侧为**可按账号/日期筛选、分页的记录列表**，右侧为选中记录的**结构化详情（七板块）**。支持上传 CTP 标准文本/中英文 CSV 结算单（前端读取文本后提交，后端**自动识别格式**），单条记录可**导出单文件 CSV**；正式单原文仅存后端独立表，不返回前端。同时存在日终自动持仓快照（来源 `ctp:<account_id>`，15:30 写入）。第三批增加**服务端自动拉取正式结算单**：`settlement_fetcher` 进程按交易日入队，优先复用 `trade_gateway` 现有会话（G 通道），必要时 inactive/non-retained 在精确窗口内直连（D 通道，含交易时段）。页面自身只做查询、导入与导出，不触发下单或持仓变更。

**数据来源**

- 账号上下文：`useTradeAccountsStore` 的 `activeId` / `active`；无激活账号时「当前激活账号」视图显示空态，但「全部账号」总视图仍可查询（不依赖 `activeId`）。切换账号会触发 `trade-account-changed` 事件，页面用请求序号（`_listSeq`/`_equitySeq`）作废旧响应后重新请求。
- 记录列表：`GET /api/trading/settlements`，参数 `account_id` / `aggregate` / `start_date` / `end_date` / `page` / `limit`。`start_date`/`end_date` 为 **Asia/Shanghai 自然日、含起止**；`page` 从 1 起，`limit` 上限 200（前端默认 20，可选 20/50/100）；响应含 `total`（过滤后总数）与固定稳定排序。普通用户只能查询本人账号，指定他人账号返回 404；管理员不过滤。返回 `id`、`account_id`、`account_name`、`date`、`source`、`diff_summary`、`imported_at`，**不含原文**。
- 快照隐藏：同账号同日存在**正式单**（`source NOT LIKE 'ctp:%'`）时，列表不返回该 `ctp:<id>` 快照行（**仅隐藏、数据保留**）；快照详情/导出同样按 404 处理，不能绕过列表直接按 id 访问。`source='ctp'`（无冒号）属正式单。
- 前端记录列表：账号筛选下拉为「当前激活账号 / 全部账号 / 本人具体账号」，**默认落在当前激活账号**；日期范围（含预设与自定义）；默认 20 条/页，可选 20/50/100；展示总数并分页；**筛选条件变化（账号/日期/每页大小）回到第 1 页**，切换顶栏激活账号回到「当前激活账号」视图并回第 1 页（日期/每页大小保留）。
- R-17.3 总视图：「全部账号」请求 `aggregate=true` 且不带 `account_id`，无需激活账号，响应 `scope=self`、`owner_id=本人`、`account_id=null`，每条带 `account_name`。**普通用户 aggregate 只按本人账号 id 过滤，返回本人现存账号（含停用）的记录；`account_id=NULL` 的历史行不返回**。管理员 `aggregate=true` 才是全量，可能返回 `account_id`/`account_name` 均为 `null` 的历史行，前端显示“已删除账号”。`aggregate=true` 与 `account_id`/`owner_id` 同时使用 → 422；普通用户带 `owner_id` → 403。B6/b6-retest 证据：`backend/data/acceptance/20261115/b6{,-retest}/`。
- 自动导入：`POST /api/trading/settlements/import-auto`，请求 `{text, account_id, source?, date?}`；后端识别 CTP 文本或 CSV 并统一落库。仅管理员，非管理员 403。该端点只接收前端提交的文本，不从柜台拉取（柜台自动拉取见下）。
- 原文留存：正式单（CTP 文本/CSV）导入时，结算行与 `settlement_documents`（`raw_text`、`raw_sha256`、`raw_bytes`、`sections` JSONB）**同事务写入**；`raw_text` 仅存 DB，**任何 API 响应、CSV、日志、audit、异常文案均不返回**。JSON 归一化通道无原文，标 `raw_missing`；旧行无 document 标 `legacy_missing`；快照标 `snapshot_only`。
- 七板块（`sections_version=1`）：`funds`（资金状况）、`cash_flows`（出入金明细）、`trades`（成交明细）、`closes`（平仓明细）、`positions`（持仓明细）、`position_summary`（持仓汇总）、`delivery`（交割明细）。每板块三态：`parsed`（成功，空数组表示原文明确 0 条）、`unparsed`（原文有但未解析，带 `reason`）、`absent`（原文无此板块）；禁止空数组冒充解析失败。
- 详情：`GET /api/trading/settlements/{id}`，返回结算摘要 + 结构化 `sections`（含各板块 `status`）与降级状态（`legacy_missing`/`snapshot_only`/`raw_missing`）；普通用户仅本人 owner 账号、admin 全部，不可见统一 404。
- CSV 导出：`GET /api/trading/settlements/{id}/export.csv`，**单文件、单长表、17 列中文表头、UTF-8 BOM、固定板块顺序**；不导 TXT/原文/Excel/PDF，不导 PII；文本单元格做注入防护（`= + - @` 等前缀前置 `'`）、数值与日期格式化；无可导出内容返回 422 `SETTLEMENT_EXPORT_EMPTY`，构建失败 5xx 不返回半截文件。
- 日权益曲线：`GET /api/trading/settlements/equity-curve?account_id=&start=&end=`，返回 `points`、**13 项 `metrics`（12 指标 + `total_pnl`）**、`missing`、`metrics_source`；前端用 echarts 渲染，颜色取主题变量；`total_pnl` = 期末权益 − 期初权益，缺失为 null；指标日期按交易日归日。
- CSV 解析：支持中英文表头（`contract/合约`、`direction/方向`、`quantity/持仓量/手数`、`avg_price/均价`、`date/日期`、`source/来源`、`equity/权益`）；方向别名含“多/空/买/卖”；每组携带行内/表头 `equity`（缺失为 null）。CSV 缺日期：先用行内 `date`，再用表单日期，仍为空时按 **Asia/Shanghai 当天**回退。
- 对账：`import_settlement` 用本地成交投影聚合出的持仓与导入持仓比较，结果写入 `settlements.diff_summary`（`ok`、`position_diffs`、`local_position_count`、`settlement_position_count`、`equity`、`cash`）；同一 `(account_id, date, source)` 覆盖更新。
- 自动持仓快照：`trade_gateway` 在交易日 **15:30 后**写入 `source=ctp:<account_id>` 的结算快照（覆盖国债期货 15:15 收盘）；**不是正式结算单**。页面 `sourceLabel` 把 `ctp:<id>` 映射为账号名，匹配不到时显示“CTP 柜台”。
- 自动拉取（第三批）：`settlement_fetcher` 进程消费 `settlement_fetch_jobs` 队列（`UNIQUE(account_id, trading_day, source)`）。**全局信封**：主 `18:30–23:00`、补拉 `08:00–09:30`（`settings.settlement_fetch_window` / `settlement_fetch_backfill_window`），但每个 job 的 `next_attempt_at`/`window_deadline` 是**按账号 `ctp_session_profile` 计算的精确窗口**：`STANDARD` 主窗当日 `20:55–23:00`、次日补拉 `08:55–09:20`；`DAY_ONLY` 无主窗、次日工作日 `09:00–09:30`（周五顺延周一）；`SIMNOW_7X24` **不拉结算单**（入队/登录补拉/启动补拉/人工 retry 全部跳过，历史遗留 job claim 后取消 `UNSUPPORTED_PROFILE`）。**自动入队覆盖所有有凭证的 `STANDARD`/`DAY_ONLY` 账号（active + inactive）**，SIMNOW_7X24 不建 job。**双通道**：active/retained 账号只经 `trade_gateway` 现有会话查询（G）；inactive/non-retained 在 job 精确结算窗口与 profile 服务窗口内允许 D 直连（交易时段也允许，日志 `inactive direct settlement during trading`）；`GATEWAY_UNAVAILABLE`/`SESSION_NOT_READY` **不降级 D**。风险：inactive 资金账号若同时被外部终端登录，D 短会话可能互踢。全局单实例 owner lease、账号间会话节流与错峰、失败隔离；登录后只做幂等入队（不阻塞登录响应）。空内容 `Content` 与“柜台返回上一交易日结算单（目标日无新单）”均属空类：窗口内继续重试；`STANDARD` 的旧单记 `NO_NEW_SETTLEMENT`，主窗结束后扩展至**下一交易日 08:55–09:20**（按交易日历跨周末/节假日）再补拉，补拉结束仍无新单才 `EMPTY`；`DAY_ONLY` 在自身下一交易日 09:00–09:30 窗口结束转 `EMPTY`；未来日期仍记 `DATE_MISMATCH`。空类不因 `attempts` 上限提前 `EXHAUSTED`，窗口内可继续 claim；`NO_NEW_SETTLEMENT` 的 `EMPTY` 允许人工 `--retry`，成功率分母不含这类正常无单。**retained-only**：自动入队已覆盖（不按 active 过滤），但仍只走 G；真实 retained-only 账号尚未单独 T3。
- 观测：`GET /api/trading/settlements/fetch/summary`、`GET /api/trading/settlements/fetch/jobs`（均 **admin-only**，字段白名单，不含租约/hash/trigger/原文/凭证/PII）；CLI `scripts/agent/settlement_fetch.py`；`healthz` 的 `WORKER_PROCESSES` 含 `settlement_fetcher`，缺失则 `degraded`。

**页面联动**

- 账号来源为 `/accounts`；无激活账号时「当前激活账号」视图提供“前往交易账号页”按钮（`SettlementsView.vue`）。
- 侧栏“结算”入口仅管理员可见（`App.vue:24-37`），但 `/settlements` 路由本身没有管理员守卫（`router.ts`）。
- 导入结果写入 `settlements`（有原文时同事务写 `settlement_documents`），不改变订单/成交/持仓投影；本页与 `/dashboard` 的权益展示无直接联动。CSV 导出只读不写。

## 操作走查清单

| # | 操作 | 预期 | 现状与证据 |
|---|---|---|---|
| 1 | 管理员登录后从侧栏进入 `/settlements`。 | 显示“结算”标题、副标题；顶部「权益 / 结算记录」两个 Tab；「权益」Tab 有日期范围、13 项指标与权益曲线；「结算记录」Tab 左侧记录列表、右侧详情，有记录时自动选中第一条。 | 2026-11-15 B2 真实浏览器：`tabs=["权益","结算记录"]`（`04/05` 截图）。 |
| 2 | 当前无激活交易账号时打开页面。 | 「当前激活账号」视图显示“未激活交易账号，无法查看结算记录”和“前往交易账号页”按钮；“导入结算单”按钮禁用；**切到「全部账号」或显式选中本人具体账号后仍可正常查询**（不依赖 `activeId`）。 | B6：无激活账号时切「全部账号」可用（Vitest 断言）；真实页面 `ui/08-settlements-aggregate.png`、`ui/09-settlements-back-to-account.png`。 |
| 3 | 当前账号没有任何结算记录。 | 列表区显示“当前账号还没有结算记录”；若已有激活账号，“导入结算单”按钮可点击（`SettlementsView.vue:202-204`）。 | 现状如左侧所述；无结算记录态未实测。 |
| 4 | 模拟结算列表接口失败（断网/后端 500）。 | 列表清空、右侧详情清空，顶部出现可关闭的 error alert，文案为接口错误，旁边有“重试”按钮；点“重试”重新请求（`SettlementsView.vue:95-102`、`185-190`）。 | 现状如左侧所述；D-05 反馈待确认。 |
| 5 | 交易账号列表加载失败。 | 顶部 error 显示“交易账号加载失败：…”，列表清空，不展示旧账号的结算记录；点“重试”重新加载账号与结算（`SettlementsView.vue:70-80`）。 | 现状如左侧所述；账号列表失败未实测。 |
| 6 | 点击左侧任一条结算记录。 | 右侧经详情 API 加载该记录：日期/来源/导入时间/对账标签、四个对账指标、资金字段与持仓差异；正式单另显示**七板块结构化内容**（资金/出入金/成交/平仓/持仓汇总/持仓明细等，按板块状态展示）；旧行/快照/无原文显示对应降级提示，不显示空表冒充成功。 | 现状如左侧所述；详情 API + 板块展示已实现（S2 离线测试通过）。 |
| 6a | 切换账号筛选 / 日期范围 / 每页大小。 | 列表按新条件重新请求，**回到第 1 页**；顶部显示过滤后总数，分页器可翻页；账号下拉含“当前激活账号 / 全部账号 / 本人具体账号”。 | 现状如左侧所述；前端 Vitest + S2 列表测试。 |
| 6b | 点击记录详情中的“导出 CSV”。 | 下载单文件 CSV：UTF-8 BOM、17 列中文表头、固定板块顺序；无原文/PII；无可导出内容时提示失败（后端 422）。 | 现状如左侧所述；S2 离线测试（200/BOM/17 列）。 |
| 7 | 查看一条对账通过的记录。 | 记录与详情均显示“通过 / 对账通过”标签；差异数为 0，显示灰色 `text-flat`；无差异行，显示“本地持仓与结算持仓一致”。 | 现状如左侧所述；F-33 差异 0 灰色已接。 |
| 8 | 查看一条存在差异的记录。 | 记录与详情均显示“差异 / 存在差异”（error 标签）；差异数大于 0 用红色 `text-up`；逐条显示“持仓不一致 合约 方向 本地=… 结算=…”。 | 现状如左侧所述；F-33 存在差异红色已接。 |
| 9 | 查看日终自动持仓快照记录（当日 15:30 后由 trade_gateway 写入）。 | 若同账号同日**无正式单**，列表出现 `source=ctp:<账号 id>` 的快照，来源列显示为对应账号名；账号已不存在时显示“CTP 柜台”。**同账号同日已有正式单时该快照行被隐藏（数据仍保留）**。 | 现状如左侧所述；列表隐藏逻辑已实现（S1/S2 测试）。 |
| 10 | 点击“导入结算单”。 | 弹出“导入结算单”弹窗：交易账号固定显示当前激活账号名；文件选择/拖拽区（支持 CTP 标准文本 / 归一化 CSV，格式由后端自动识别）；来源下拉；CSV 日期输入框；底部“取消 / 导入”。 | 现状如左侧所述；文件导入 + 自动识别已接（R-03/R-17）。 |
| 11 | 未选文件就点“导入”。 | “导入”按钮禁用；选择文件后按钮可用。日期框非法时提示“日期格式应为 YYYY-MM-DD”。 | 现状如左侧所述；前端校验已实现。 |
| 12 | 结算单文件内容为空时点“导入”。 | 弹窗内 error“文件内容为空，请选择结算单文件”/“请选择结算单文件”，不发请求、不关闭弹窗。 | 现状如左侧所述；错误已移入弹窗内。 |
| 13 | 选择合法 CTP 标准文本并导入。 | 成功 toast“已导入 N 组，识别格式：CTP 标准文本”；弹窗显示识别结果（日期/来源/对账通过或差异数/权益），列表刷新并选中最新一条。 | 现状如左侧所述；CTP 导入走查通过。 |
| 14 | 导入无法识别的 CTP 文本。 | 后端 422；弹窗内 error（`importError`）显示可读原因，弹窗保持打开。 | 现状如左侧所述；F-30 错误在弹窗内。 |
| 15 | 导入含中英文表头的 CSV（可含日期/来源/权益列）。 | 成功 toast“已导入 N 组，识别格式：CSV”；按 `date + source` 分组；行内日期/来源优先，缺日期时用表单日期，仍为空则按 Asia/Shanghai 当天；行内 `equity` 透传到详情。 | 现状如左侧所述；F-31/F-32 已复验。 |
| 16 | 导入没有有效持仓行或日期格式非法的 CSV。 | 后端 422（“结算 CSV 没有有效持仓行”或解析失败）；弹窗内 error 显示，保持打开。 | 现状如左侧所述；F-30 错误在弹窗内。 |
| 17 | 对同一账号、同一日期、同一来源重复导入。 | 覆盖原记录的 `diff_summary`、`imported_at` 与 `settlement_documents`（原文/板块），不新增记录行；toast 不提示“已覆盖”；不同来源同日可并存（正式单与 `ctp:<id>` 快照并存时快照在列表隐藏但数据保留）。 | 现状如左侧所述；S2 幂等测试通过。 |
| 18 | 普通用户直接输入 `/settlements`（侧栏无“结算”入口）。 | 页面能打开并展示本人激活账号的结算记录；点“导入结算单”并提交后后端返回 403“仅管理员可导入结算单”，错误显示在页面顶部（`trading.py:696`、`App.vue:24-37`）。 | 现状如左侧所述；F-37 记录路由可达、提交后 403。 |
| 19 | 导入或刷新请求挂起（慢网/后端无响应）。 | 导入按钮显示 loading；请求层统一 15s 超时/`AbortSignal`，超时显示友好中文错误（P2-03，`cb05621`）；页面级取消按钮仍属 U-07（`SettlementsView.vue:135-150`）。 | 现状如左侧所述；P2-03 超时已接。 |
| 20 | 对比 CTP 导入与 CSV 导入记录的详情。 | 两者都展示结构化板块；CTP 正式单有完整七板块与资金项（balance/available/margin/commission 等），CSV/JSON 归一化通道仅资金与持仓板块、其余标 `absent`，无原文时标 `raw_missing`；缺失时显示 `--` 并标注。 | 现状如左侧所述；S2 板块/降级测试通过。 |
| 21 | 管理员查看自动拉取观测。 | `GET /api/trading/settlements/fetch/summary` 返回计数/成功率 + fetcher 心跳；`/fetch/jobs` 分页返回作业状态；非管理员 403；响应不含原文/租约/凭证/PII。 | 现状如左侧所述；S3 观测/鉴权测试通过。 |

## 已知限制/例外

- **B-003 手续费 EXEMPT**：CTP 文本中的“手续费/Commission”只作为结算单汇总字段展示，逐笔手续费不可得，不能用本页核对真实手续费；B-003 已登记。
- **B-007 结算单 Excel/券商专有格式 BLOCKED(样例)**：页面只接受 CTP 标准文本与中英文 CSV，不支持 Excel/PDF/券商专有格式；拿到真实样例后再适配。B-007 已登记。
- **自动拉取（B-018）现状 2026-11-26**：自动拉取正式结算单的**代码与离线测试已完成**（队列/双通道/窗口/观测），**CITIC 真实结算单已能拉取并导入**（`sections_status=parsed`，funds 8 项 + cash_flows 1 行，导出 CSV 200/BOM/17 列）。**SimNow 7x24 前置 `ReqQrySettlementInfo` 仍返回 `ErrorID=0` 无 `Content`**（空内容按 `EMPTY` 处理，非失败）；但 **SimNow STANDARD 331 已用直连探针确认有正式结算内容**（2026-11-25：packets=18/raw=8680，funds/trades/closes parsed，trades 8、closes 4，品种 m2701+rb2701，已导入 `settlements.id=876`，CSV 20 行/BOM/17 列）。**仍未完成真实 CTP 端到端 T3**（STANDARD 激活后的 20:55/08:55 G 通道、D 通道、断线/空内容/账号切换竞态），因此 **B-018 不判 DONE**（状态 `PARTIAL`，证据待补），不判代码失败。详见 `backlog.md B-018`、`backlog.md §1.4`；331 证据 `backend/data/acceptance/20261126/settlement-331-multiproduct/`。
- **2026-11-26 profile 结算窗口 + 每日入队（1690 DAY_ONLY 实测通过；全窗口/全通道 T3 未完成）**：结算拉取改为**按账号 `ctp_session_profile` 精确窗口**（全局信封 `18:30–23:00`/`08:00–09:30`）：`STANDARD` 主窗 `20:55–23:00`、次日补拉 `08:55–09:20`；`DAY_ONLY` 无主窗、次日工作日 `09:00–09:30`（周五顺延周一）；`SIMNOW_7X24` **不拉结算单**（各入口跳过，遗留 job claim 后 `CANCELLED(UNSUPPORTED_PROFILE)`）。自动入队覆盖所有有凭证的 `STANDARD`/`DAY_ONLY` 账号（active + inactive）；inactive 在精确窗口内由 D 直连，人工 retry inactive 允许。**2026-11-26 补齐代码**：fetcher 新增每本地交易日一次的定时入队（窗口外也执行，日历异常 fail-closed）；`settlement_fetch_jobs` 增加 `ctp_session_profile` 快照列（迁移 `d7e8f9a0b1c2`），profile 切换时旧 PENDING job 重写窗口并重置 attempts。证据：backend 定向 **85 passed**、MIG **101 passed**、R0f **3697 passed**、前端 `vue-tsc` exit 0 + Vitest 11 passed、reviewer 通过（严重 0）。**2026-11-26 开盘实测（1690 DAY_ONLY）**：08:19 部署并显式设 1690=`DAY_ONLY`；CTP td **08:55:06** 登录就绪、md **08:55:12** 登录就绪、08:55:17 对账通过；09:03:15 人工 retry 的 `job=3 / 2026-11-25` 经 G 通道 **SUCCESS**（9599B），导入 `settlements.id=875`（`source=ctp`、`parse_status=parsed`、Balance=997850.57、Commission=2649.43）；证据 `backend/data/acceptance/20261126/t3-settle-dayonly/`。**331 STANDARD（inactive）直连探针**：2026-11-25 正式结算有内容，导入 `settlements.id=876`（多品种 m2701+rb2701；trades 8/closes 4；CSV 20 行/BOM/17 列；证据 `backend/data/acceptance/20261126/settlement-331-multiproduct/`）。**未做**：331 真实 D/STANDARD 窗口实测、STANDARD 真实 G、断线/空内容/账号切换竞态、retained-only 真实 T3；331 11-26 job 已排到 21:12–23:00，待真实 D 验证。**账号现状**：331 inactive（有正式单能力，需激活后测 G/窗口）、318 `SIMNOW_7X24`（不拉结算单）、1690 active=`DAY_ONLY`（已实测）。
- **真实 CTP T3 未做**：S2/S3 的验收仅到「离线/隔离测试通过」；真实交易时段下的 G 通道复用、D 通道直连、窗口边界、断线/空内容、账号切换竞态尚未在真实柜台验证。设计页保留（`settlements-v2-design.md`、`settlement-fetch-design.md`），待真实 T3 收口后再按文档生命周期处理。
- **历史行 `id=396` 保留（2026-11-11）**：`settlements.id=396` 的 `settlement_positions=NULL`，按现有口径即 `source_missing`（当时未留存原始持仓明细，禁止回填伪造）；**保留不删除**。该日 CTP 探针无历史可查，不能用柜台重查补齐或据此删行。
- **CSV 导入权益（F-31）**：`import-csv`/`import-auto` 已透传行内/表头 `equity`；缺失时显示 `--` 并标注。
- **CSV 无日期回退（F-32）**：未带日期且表单未填时按 Asia/Shanghai 当天回退（`_cst_day_start`），不再用 UTC `now` 落前一天。
- **CSV 方向别名（F-56）**：`_direction` 已识别 `LONG/多/买/BUY/B/0`；未知值仍兼容落到 `SHORT`（避免旧结算单整批失败）。
- **导入失败错误在弹窗内**：`importError` 渲染于导入弹窗内（`data-testid=settlements-import-error`），不再被遮罩挡住。
- **差异数颜色已按业务语义**：详情“差异”在对账通过（差异 0）时为灰色 `text-flat`，存在差异时为红色 `text-up`（F-33）。
- **成功 toast 文案**：导入成功 toast 为“已导入 N 组，识别格式：CTP 标准文本/CSV”，不再拼接 ISO 日期原文。
- **P2-01 admin 多 owner `activeId`（2026-11-15 已收口）**：账号写接口按 owner scope fail-closed（admin 无 scope 写他人 403、`?owner_id=` 只读、`scope=global` 显式允许）；前端查看他人 owner 时隐藏写入口。结算导入仍绑定 `activeId`；本人多账号汇总（R-17.3）已提供 aggregate 总视图，口径见“数据来源”。
- **请求超时**：导入/刷新请求统一 15s 超时/`AbortSignal`，挂起会超时并显示友好中文错误（P2-03，`cb05621`）；页面级取消按钮仍属 U-07。
- **P2-10 结算 NULL 唯一键**：历史 `account_id=NULL` 的结算行不参与按账号查询；普通用户 `aggregate=true` 也只按本人账号 id 过滤，不返回这些行。只有管理员显式 `aggregate=true` 的全量视图会返回 NULL 行（`account_name=null`，前端显示“已删除账号”）；不新增迁移。并发写 NULL 行的重复风险仅涉及历史/兼容数据。
- **列表分页**：服务端 `page`/`limit`（上限 200）+ `total` + 稳定排序；前端默认 20、可选 20/50/100，筛选变化回第 1 页。
- **对账是导入时快照**：`diff_summary` 在导入瞬间计算，之后本地成交变化不会自动重算历史记录，列表标签可能滞后。
- **覆盖无提示**：同 `(account_id,date,source)` 重复导入覆盖旧记录（含 document）且 toast 不说明；手工来源（如 `simnow`）与自动快照来源（`ctp:<id>`）不同，同日可能并存。
- **无激活账号不聚合查询（单账号视图）**：单账号视图不会回退到聚合查询，只显示空态（`W3-07`）；切到“全部账号”总视图后可正常查询，不依赖 `activeId`（`SettlementsView.vue`）。
- **总视图分页**：`aggregate=true` 同样支持 `page`/`limit`/`total` 与稳定排序（不再受固定 50 条限制）。
- **总视图口径易被误解为“应含已删账号历史”**：2026-11-15 早间 B6 首轮曾按“普通用户也应看到 `account_id=NULL` 行”判 FAIL，随后按 `current.md` R-17.3 现行契约（NULL 行不返回、仅 admin 全量可见）复验 PASS。产品口径若变更，必须先在 `current.md` 改需求，再改代码与验收标准，不得让验收脚本自行解释。
- **权限入口不一致**：侧栏对普通用户隐藏“结算”，但路由可达且页面展示导入按钮；最终由后端 403 拦截（`App.vue`、导入路由）。
