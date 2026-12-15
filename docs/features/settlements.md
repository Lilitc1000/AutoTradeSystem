# 结算（/settlements）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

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

## 已知限制/例外

- **B-003 手续费 EXEMPT**：CTP 文本中的“手续费/Commission”只作为结算单汇总字段展示，逐笔手续费不可得，不能用本页核对真实手续费；B-003 已登记。
- **B-007 结算单 Excel/券商专有格式 BLOCKED(样例)**：页面只接受 CTP 标准文本与中英文 CSV，不支持 Excel/PDF/券商专有格式；拿到真实样例后再适配。B-007 已登记。
- **CSV 导入权益（F-31）**：`import-csv`/`import-auto` 已透传行内/表头 `equity`；缺失时显示 `--` 并标注。
- **CSV 无日期回退（F-32）**：未带日期且表单未填时按 Asia/Shanghai 当天回退（`_cst_day_start`），不再用 UTC `now` 落前一天。
- **CSV 方向别名（F-56）**：`_direction` 已识别 `LONG/多/买/BUY/B/0`；未知值仍兼容落到 `SHORT`（避免旧结算单整批失败）。
- **导入失败错误在弹窗内**：`importError` 渲染于导入弹窗内（`data-testid=settlements-import-error`），不再被遮罩挡住。
- **差异数颜色已按业务语义**：详情“差异”在对账通过（差异 0）时为灰色 `text-flat`，存在差异时为红色 `text-up`（F-33）。
- **成功 toast 文案**：导入成功 toast 为“已导入 N 组，识别格式：CTP 标准文本/CSV”，不再拼接 ISO 日期原文。
- **P2-01 admin 多 owner `activeId`**：账号写接口按 owner scope fail-closed（admin 无 scope 写他人 403、`?owner_id=` 只读、`scope=global` 显式允许）；前端查看他人 owner 时隐藏写入口。结算导入仍绑定 `activeId`；本人多账号汇总（R-17.3）已提供 aggregate 总视图，口径见“数据来源”。
- **请求超时**：导入/刷新请求统一 15s 超时/`AbortSignal`，挂起会超时并显示友好中文错误（P2-03，`cb05621`）；页面级取消按钮仍属 U-07。
- **P2-10 结算 NULL 唯一键**：历史 `account_id=NULL` 的结算行不参与按账号查询；普通用户 `aggregate=true` 也只按本人账号 id 过滤，不返回这些行。只有管理员显式 `aggregate=true` 的全量视图会返回 NULL 行（`account_name=null`，前端显示“已删除账号”）；不新增迁移。并发写 NULL 行的重复风险仅涉及历史/兼容数据。
- **列表分页**：服务端 `page`/`limit`（上限 200）+ `total` + 稳定排序；前端默认 20、可选 20/50/100，筛选变化回第 1 页。
- **对账是导入时快照**：`diff_summary` 在导入瞬间计算，之后本地成交变化不会自动重算历史记录，列表标签可能滞后。
- **覆盖无提示**：同 `(account_id,date,source)` 重复导入覆盖旧记录（含 document）且 toast 不说明；手工来源（如 `simnow`）与自动快照来源（`ctp:<id>`）不同，同日可能并存。
- **无激活账号不聚合查询（单账号视图）**：单账号视图不会回退到聚合查询，只显示空态（`W3-07`）；切到“全部账号”总视图后可正常查询，不依赖 `activeId`（`SettlementsView.vue`）。
- **总视图分页**：`aggregate=true` 同样支持 `page`/`limit`/`total` 与稳定排序（不再受固定 50 条限制）。
- **总视图口径易被误解为“应含已删账号历史”**：2026-11-15 早间 B6 首轮曾按“普通用户也应看到 `account_id=NULL` 行”判 FAIL，随后按 `current.md` R-17.3 现行契约（NULL 行不返回、仅 admin 全量可见）复验 PASS。产品口径若变更，必须先在 `current.md` 改需求，再改代码与验收标准，不得让验收脚本自行解释。
- **权限入口不一致**：侧栏对普通用户隐藏“结算”，但路由可达且页面展示导入按钮；最终由后端 403 拦截（`App.vue`、导入路由）。
