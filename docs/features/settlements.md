# 结算（/settlements）功能基线
状态：2026-11-14 按当前代码事实更新；S-10/W12-C1 已 DONE（`7210f1d`）；F-33 已 CLOSED；F-31/F-32 已 DONE（D 批复验 17 passed）；F-56 已随 D 批提交（`021a050`）

## 功能描述

`/settlements` 是结算工作台：以当前激活交易账号为上下文，左侧展示结算记录列表，右侧展示选中记录的对账详情；上半区为按日期范围的**日权益曲线 + 12 项指标**（hover 显示公式），下半区为记录与差异。支持上传 CTP 标准文本/中英文 CSV 结算单（前端读取文本后提交，后端**自动识别格式**），并展示日终自动快照（来源 `ctp:<account_id>`）。页面自身只做查询与导入，不触发下单或持仓变更。

**数据来源**

- 账号上下文：`useTradeAccountsStore` 的 `activeId` / `active`；无激活账号时整页显示空态。切换账号会触发 `trade-account-changed` 事件，页面用请求序号（`_listSeq`/`_equitySeq`）作废旧响应后重新请求。
- 记录列表：`GET /api/trading/settlements?account_id=<activeId>&limit=50`。普通用户只能查询本人账号，指定他人账号返回 404；管理员不过滤。返回 `id`、`account_id`、`date`、`source`、`diff_summary`、`imported_at`。
- 自动导入：`POST /api/trading/settlements/import-auto`，请求 `{text, account_id, source?, date?}`；后端识别 CTP 文本或 CSV 并统一落库。仅管理员，非管理员 403。
- 日权益曲线：`GET /api/trading/settlements/equity-curve?account_id=&start=&end=`，返回 `points`、12 项 `metrics`（不足为 null）、`missing`、`metrics_source`；前端用 echarts 渲染，颜色取主题变量。
- CSV 解析：支持中英文表头（`contract/合约`、`direction/方向`、`quantity/持仓量/手数`、`avg_price/均价`、`date/日期`、`source/来源`、`equity/权益`）；方向别名含“多/空/买/卖”；每组携带行内/表头 `equity`（缺失为 null）。
- CSV 缺日期：先用行内 `date`，再用表单日期，仍为空时按 **Asia/Shanghai 当天**回退（不再用 UTC `now`）。
- 对账：`import_settlement` 用本地成交投影聚合出的持仓与导入持仓比较，结果写入 `settlements.diff_summary`（`ok`、`position_diffs`、`local_position_count`、`settlement_position_count`、`equity`、`cash`）；同一 `(account_id, date, source)` 覆盖更新。
- 自动快照：`trade_gateway` 在交易日 15:05 后写入 `source=ctp:<account_id>` 的结算快照；页面 `sourceLabel` 把 `ctp:<id>` 映射为账号名，匹配不到时显示“CTP 柜台”。

**页面联动**

- 账号来源为 `/accounts`；无激活账号时提供“前往交易账号页”按钮（`SettlementsView.vue:195-201`）。
- 侧栏“结算”入口仅管理员可见（`App.vue:24-37`），但 `/settlements` 路由本身没有管理员守卫（`router.ts`）。
- 导入结果只写入 `settlements` 表，不改变订单/成交/持仓投影；本页与 `/dashboard` 的权益展示无直接联动。

## 操作走查清单

| # | 操作 | 预期 | 用户判定 |
|---|---|---|---|
| 1 | 管理员登录后从侧栏进入 `/settlements`。 | 显示“结算”标题、副标题“CTP / 券商结算单导入 · 持仓与权益对账 · 日终快照”；左侧“结算记录”卡片，右侧详情卡片；有记录时自动选中第一条（`SettlementsView.vue:89-94`、`164-263`）。 | ⬜ 待场景确认（页面结构未实测） |
| 2 | 当前无激活交易账号时打开页面。 | 列表区显示“未激活交易账号，无法查看结算记录”和“前往交易账号页”按钮；“导入结算单”按钮禁用并提示“未激活交易账号”（`SettlementsView.vue:176-177`、`195-201`）。 | ⬜ 待场景确认（未激活空态未实测） |
| 3 | 当前账号没有任何结算记录。 | 列表区显示“当前账号还没有结算记录”；若已有激活账号，“导入结算单”按钮可点击（`SettlementsView.vue:202-204`）。 | ⬜ 待场景确认（无结算记录态未实测） |
| 4 | 模拟结算列表接口失败（断网/后端 500）。 | 列表清空、右侧详情清空，顶部出现可关闭的 error alert，文案为接口错误，旁边有“重试”按钮；点“重试”重新请求（`SettlementsView.vue:95-102`、`185-190`）。 | ✅（D-05，待确认） |
| 5 | 交易账号列表加载失败。 | 顶部 error 显示“交易账号加载失败：…”，列表清空，不展示旧账号的结算记录；点“重试”重新加载账号与结算（`SettlementsView.vue:70-80`）。 | ⬜ 待场景确认（账号列表失败未实测） |
| 6 | 点击左侧任一条结算记录。 | 右侧显示该记录的日期、来源、导入时间、对账标签，以及“结算权益 / 本地持仓 / 结算持仓 / 差异”四个指标、资金字段与持仓差异列表（`SettlementsView.vue:225-262`）。 | ✅ PASS（crud-20261106-0138/B*：记录详情/对账展示正常） |
| 7 | 查看一条对账通过的记录。 | 记录与详情均显示“通过 / 对账通过”标签；差异数为 0，显示灰色 `text-flat`；无差异行，显示“本地持仓与结算持仓一致”。 | ✅ PASS（F-33 已 CLOSED：差异 0 灰色） |
| 8 | 查看一条存在差异的记录。 | 记录与详情均显示“差异 / 存在差异”（error 标签）；差异数大于 0 用红色 `text-up`；逐条显示“持仓不一致 合约 方向 本地=… 结算=…”。 | ✅ PASS（F-33 已 CLOSED：存在差异红色） |
| 9 | 查看日终自动快照记录（当日 15:05 后由 trade_gateway 写入）。 | 列表中出现 `source=ctp:<账号 id>` 的记录，来源列显示为对应账号名；账号已不存在时显示“CTP 柜台”，不是原始 `ctp:<id>`（`SettlementsView.vue:63-68`）。 | ✅（D-03，待确认） |
| 10 | 点击“导入结算单”。 | 弹出“导入结算单”弹窗：交易账号固定显示当前激活账号名；文件选择/拖拽区（支持 CTP 标准文本 / 归一化 CSV，格式由后端自动识别）；来源下拉；CSV 日期输入框；底部“取消 / 导入”。 | ✅ PASS（C1：文件导入 + 自动识别；R-03/R-17） |
| 11 | 未选文件就点“导入”。 | “导入”按钮禁用；选择文件后按钮可用。日期框非法时提示“日期格式应为 YYYY-MM-DD”。 | ✅（前端校验已实现） |
| 12 | 结算单文件内容为空时点“导入”。 | 弹窗内 error“文件内容为空，请选择结算单文件”/“请选择结算单文件”，不发请求、不关闭弹窗。 | ✅（错误已移入弹窗内） |
| 13 | 选择合法 CTP 标准文本并导入。 | 成功 toast“已导入 N 组，识别格式：CTP 标准文本”；弹窗显示识别结果（日期/来源/对账通过或差异数/权益），列表刷新并选中最新一条。 | ✅ PASS（C1：CTP 导入成功） |
| 14 | 导入无法识别的 CTP 文本。 | 后端 422；弹窗内 error（`importError`）显示可读原因，弹窗保持打开。 | ✅（F-30：错误在弹窗内） |
| 15 | 导入含中英文表头的 CSV（可含日期/来源/权益列）。 | 成功 toast“已导入 N 组，识别格式：CSV”；按 `date + source` 分组；行内日期/来源优先，缺日期时用表单日期，仍为空则按 Asia/Shanghai 当天；行内 `equity` 透传到详情。 | ✅ PASS（F-31/F-32 DONE，D 批复验） |
| 16 | 导入没有有效持仓行或日期格式非法的 CSV。 | 后端 422（“结算 CSV 没有有效持仓行”或解析失败）；弹窗内 error 显示，保持打开。 | ✅（F-30：错误在弹窗内） |
| 17 | 对同一账号、同一日期、同一来源重复导入。 | 覆盖原记录的 `diff_summary` 与 `imported_at`，不新增记录行；toast 不提示“已覆盖”；不同来源同日可并存两条（`settlement.py:225-247`、`models.py:354`）。 | ⬜ 待场景确认（重复导入覆盖未实测） |
| 18 | 普通用户直接输入 `/settlements`（侧栏无“结算”入口）。 | 页面能打开并展示本人激活账号的结算记录；点“导入结算单”并提交后后端返回 403“仅管理员可导入结算单”，错误显示在页面顶部（`trading.py:696`、`App.vue:24-37`）。 | ❌ FAIL（F-37：普通用户路由可达、提交后 403） |
| 19 | 导入或刷新请求挂起（慢网/后端无响应）。 | 导入按钮显示 loading；请求层统一 15s 超时/`AbortSignal`，超时显示友好中文错误（P2-03 DONE，`cb05621`）；页面级取消按钮仍属 U-07（`SettlementsView.vue:135-150`）。 | ✅ PASS（P2-03 超时） |
| 20 | 对比 CTP 导入与 CSV 导入记录的详情。 | CTP 导入显示结算权益和资金字段（balance/available/margin/commission 等，取决于文本内容）；CSV 导入优先使用行内/表头 `equity`；缺失时显示 `--` 并标注，资金区显示“无资金字段”。F-31 已 DONE（CSV equity 传入，D 批复验）。 | ✅ PASS |

## 已知限制/例外

- **B-003 手续费 EXEMPT**：CTP 文本中的“手续费/Commission”只作为结算单汇总字段展示，逐笔手续费不可得，不能用本页核对真实手续费；B-003 已登记，本轮不重复判 ❌。
- **B-007 结算单 Excel/券商专有格式 BLOCKED(样例)**：页面只接受 CTP 标准文本与中英文 CSV，不支持 Excel/PDF/券商专有格式；拿到真实样例后再适配。B-007 已登记，本轮不重复判 ❌。
- **CSV 导入权益（F-31，DONE）**：`import-csv`/`import-auto` 已透传行内/表头 `equity`；缺失时显示 `--` 并标注。D 批复验 17 passed。
- **CSV 无日期回退（F-32，DONE）**：未带日期且表单未填时按 Asia/Shanghai 当天回退（`_cst_day_start`），不再用 UTC `now` 落前一天。D 批复验 17 passed。
- **CSV 方向别名（F-56，已提交）**：`_direction` 已识别 `LONG/多/买/BUY/B/0`；未知值仍兼容落到 `SHORT`（避免旧结算单整批失败）。已随 D 批提交 `021a050`。
- **导入失败错误在弹窗内**：`importError` 渲染于导入弹窗内（`data-testid=settlements-import-error`），不再被遮罩挡住。
- **差异数颜色已按业务语义**：详情“差异”在对账通过（差异 0）时为灰色 `text-flat`，存在差异时为红色 `text-up`（F-33 已 CLOSED，`7210f1d`）。
- **成功 toast 文案**：导入成功 toast 为“已导入 N 组，识别格式：CTP 标准文本/CSV”，不再拼接 ISO 日期原文。
- **P2-01 admin 多 owner `activeId`**：结算查询/导入绑定 `activeId`；管理员顶栏 `activeId` 取账号列表第一个 `is_active`，可能是其他 owner 的账号。本轮不重复判 ❌（P2-01 已登记）。
- **P2-03 已 DONE（`cb05621`）**：导入/刷新请求统一 15s 超时/`AbortSignal`，挂起会超时并显示友好中文错误；页面级取消按钮仍属 U-07。
- **P2-10 结算 NULL 唯一键**：历史 `account_id=NULL` 的结算行不参与按账号查询；本页总是显式传 `account_id`，不会展示这些行；并发写 NULL 行的重复风险仅涉及历史/兼容数据。本轮不重复判 ❌（P2-10 已登记）。
- **列表固定 50 条**：`limit=50`，无分页、搜索、排序；“刷新”按钮重新请求当前激活账号（`settlements.ts:55-61`）。
- **对账是导入时快照**：`diff_summary` 在导入瞬间计算，之后本地成交变化不会自动重算历史记录，列表标签可能滞后。
- **覆盖无提示**：同 `(account_id,date,source)` 重复导入覆盖旧记录且 toast 不说明；手工来源（如 `simnow`）与自动快照来源（`ctp:<id>`）不同，同日可能并存两条。
- **无激活账号不聚合查询**：页面不会回退到“本人全部账号/全部结算”，只显示空态；这是 `W3-07` 的现状行为（`SettlementsView.vue:81-88`）。
- **权限入口不一致**：侧栏对普通用户隐藏“结算”，但路由可达且页面展示导入按钮；最终由后端 403 拦截（`App.vue:24-37`、`trading.py:693-696`）。
