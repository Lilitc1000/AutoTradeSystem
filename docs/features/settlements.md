# 结算（/settlements）功能基线
状态：技术处置 20/20 已归类，剩余 7 待场景确认/待复验

## 功能描述

`/settlements` 是结算工作台：以当前激活交易账号为上下文，左侧展示结算记录列表，右侧展示选中记录的对账详情；支持手工粘贴导入 CTP 标准文本结算单或中英文 CSV，并展示日终自动快照（来源 `ctp:<account_id>`）。页面自身只做查询与导入，不触发下单或持仓变更。

**数据来源**

- 账号上下文：`useTradeAccountsStore` 的 `activeId` / `active`；无激活账号时整页显示空态。切换账号会触发 `trade-account-changed` 事件，页面清空列表后重新请求（`SettlementsView.vue:37-39`、`105-110`、`154-160`）。
- 记录列表：`GET /api/trading/settlements?account_id=<activeId>&limit=50`（`frontend/src/api/settlements.ts:55-61`；后端 `trading/router/trading.py:762-784`）。普通用户只能查询本人账号，指定他人账号返回 404；管理员不过滤。返回 `id`、`account_id`、`date`、`source`、`diff_summary`、`imported_at`。
- CTP 导入：`POST /api/trading/settlements/import-ctp`，请求 `{text, source, account_id}`（`settlements.ts:70-76`；`trading.py:692-723`）；仅管理员，非管理员 403。解析器 `parse_ctp_settlement` 读取结算日期、客户权益、期末结存/可用资金/保证金/手续费与持仓明细（`application/settlement.py:311-343`）。
- CSV 导入：`POST /api/trading/settlements/import-csv`，请求 `{text, source, account_id, date?}`（`settlements.ts:63-69`；`trading.py:726-760`）；支持中英文表头（`contract/合约`、`direction/方向`、`quantity/持仓量/手数`、`avg_price/均价`、`date/日期`、`source/来源`、`equity/权益`），按 `date + source` 分组导入（`settlement.py:112-178`）。
- 对账：`import_settlement` 用本地成交投影聚合出的持仓（按合约 + 方向数量）与导入持仓比较，结果写入 `settlements.diff_summary`（`ok`、`position_diffs`、`local_position_count`、`settlement_position_count`、`equity`、`cash`）；同一 `(account_id, date, source)` 覆盖更新（`settlement.py:181-247`；唯一约束 `models.py:354`）。
- 自动快照：`trade_gateway` 在交易日 15:05 后写入 `source=ctp:<account_id>` 的结算快照（`processes/trade_gateway.py:834`、`851`；时间判定 `settlement.py:346-349`）。页面 `sourceLabel` 把 `ctp:<id>` 映射为账号名，匹配不到时显示“CTP 柜台”（`SettlementsView.vue:63-68`）。
- 时间格式：`fmtDate` / `fmtTime` 把后端 ISO 时间格式化为本地 `YYYY-MM-DD` / `YYYY-MM-DD HH:mm`（`SettlementsView.vue:46-58`）。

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
| 7 | 查看一条对账通过的记录。 | 记录与详情均显示“通过 / 对账通过”（绿色 success 标签）；差异数为 0，无差异行，显示“本地持仓与结算持仓一致”（`SettlementsView.vue:215-217`、`236-238`、`256-260`）。 | ❌ FAIL（F-33：差异 0 用红色 text-up） |
| 8 | 查看一条存在差异的记录。 | 记录与详情均显示“差异 / 存在差异”（红色 error 标签）；差异数大于 0；逐条显示“持仓不一致 合约 方向 本地=… 结算=…”（`SettlementsView.vue:215-217`、`256-260`）。 | ❌ FAIL（F-33：存在差异用绿色 text-down） |
| 9 | 查看日终自动快照记录（当日 15:05 后由 trade_gateway 写入）。 | 列表中出现 `source=ctp:<账号 id>` 的记录，来源列显示为对应账号名；账号已不存在时显示“CTP 柜台”，不是原始 `ctp:<id>`（`SettlementsView.vue:63-68`）。 | ✅（D-03，待确认） |
| 10 | 点击“导入结算单”。 | 弹出“导入结算单”弹窗：交易账号固定显示当前激活账号名；格式下拉“CTP 标准文本 / CSV（中英文表头）”；来源默认 `simnow`；结算单内容为多行文本框；底部“取消 / 导入”（`SettlementsView.vue:112-123`、`265-296`）。 | ✅ PASS（记录现状：粘贴文本弹窗；R-03/R-17 需求另列） |
| 11 | 在导入弹窗把格式切到 CSV。 | 额外出现“日期（CSV 未包含时使用）”输入框，占位 `2026-11-03`；切回 CTP 标准文本后该输入框隐藏（`SettlementsView.vue:278-280`）。 | ⬜ 待场景确认（CSV 日期框切换未实测） |
| 12 | 结算单内容为空时点“导入”。 | 只弹 warning toast“请粘贴结算单内容”，不发请求、不关闭弹窗（`SettlementsView.vue:131-134`）。 | ⬜ 待场景确认（空内容 warning 未实测） |
| 13 | 粘贴合法 CTP 标准文本并导入。 | 成功 toast“已导入 <后端返回的 ISO 日期时间>，对账通过/存在差异”；弹窗关闭；列表刷新；若此前没有选中记录会选中最新一条，否则保持原选中记录（不会自动跳到刚导入的记录）（`SettlementsView.vue:138-146`、`89-94`）。 | ✅ PASS（crud B*：CTP 导入成功；toast 日期 ISO 原文见已知限制） |
| 14 | 粘贴无法识别的 CTP 文本并导入。 | 后端返回 422（“CTP 结算单解析失败：…”或“CTP 结算单未识别到资金或持仓”）；弹窗保持打开，错误显示在页面顶部 alert（错误位置见已知限制）（`trading.py:698-702`、`SettlementsView.vue:147-148`）。 | ⏸（D-05；期望：错误提示 5–8s 自动消失/可关闭，文案友好；待确认） |
| 15 | 导入含中英文表头的 CSV（可含日期/来源列）。 | 成功 toast“已导入 N 组结算数据”；按 `date + source` 分组；行内日期/来源优先，缺日期时用表单日期，仍为空则用导入当天（`trading.py:727-760`、`settlement.py:142-178`）。 | ✅ PASS（crud B*：CSV 导入分组成功；F-31/F-32 见 #20） |
| 16 | 导入没有有效持仓行或日期格式非法的 CSV。 | 后端返回 422（“结算 CSV 没有有效持仓行”或“结算 CSV 解析失败：…”）；弹窗保持打开，错误显示在页面顶部（错误位置见已知限制）（`trading.py:734-738`）。 | ⏸（D-05；期望：错误提示 5–8s 自动消失/可关闭，文案友好；待确认） |
| 17 | 对同一账号、同一日期、同一来源重复导入。 | 覆盖原记录的 `diff_summary` 与 `imported_at`，不新增记录行；toast 不提示“已覆盖”；不同来源同日可并存两条（`settlement.py:225-247`、`models.py:354`）。 | ⬜ 待场景确认（重复导入覆盖未实测） |
| 18 | 普通用户直接输入 `/settlements`（侧栏无“结算”入口）。 | 页面能打开并展示本人激活账号的结算记录；点“导入结算单”并提交后后端返回 403“仅管理员可导入结算单”，错误显示在页面顶部（`trading.py:696`、`App.vue:24-37`）。 | ❌ FAIL（F-37：普通用户路由可达、提交后 403） |
| 19 | 导入或刷新请求挂起（慢网/后端无响应）。 | 导入按钮显示 loading；页面没有客户端超时或取消入口，只能等待或刷新页面（P2-03）（`SettlementsView.vue:135-150`）。 | ❌（D-06；期望：长操作可取消/超时，轮询静默无 loading；待确认） |
| 20 | 对比 CTP 导入与 CSV 导入记录的详情。 | CTP 导入显示结算权益和资金字段（balance/available/margin/commission 等，取决于文本内容）；CSV 导入的“结算权益”固定显示 `-`，资金区显示“无资金字段”（当前 CSV 导入不写 equity，见已知限制）（`SettlementsView.vue:241-254`、`settlement.py:142-178`）。 | ❌ FAIL（F-31：CSV 未传 equity，结算权益固定 -） |

## 已知限制/例外

- **B-003 手续费 EXEMPT**：CTP 文本中的“手续费/Commission”只作为结算单汇总字段展示，逐笔手续费不可得，不能用本页核对真实手续费；B-003 已登记，本轮不重复判 ❌。
- **B-007 结算单 Excel/券商专有格式 BLOCKED(样例)**：页面只接受 CTP 标准文本与中英文 CSV，不支持 Excel/PDF/券商专有格式；拿到真实样例后再适配。B-007 已登记，本轮不重复判 ❌。
- **CSV 导入不写权益**：`parse_settlement_csv` 的列别名包含“权益/equity”，但分组结果只保留持仓，`import-csv` 调 `import_settlement` 时未传 `equity`（`settlement.py:142-178`、`trading.py:742-760`），因此 CSV 导入记录详情中的结算权益为 `-`、资金区为空。疑似缺陷，待用户裁决是否属于预期。
- **CSV 无日期时按 UTC 当天**：`fallback = default_date or datetime.now(UTC)`（`settlement.py:153`）；北京时间 00:00–07:59 导入未带日期且未填表单日期时，记录日期会落到前一天，页面无时区提示。
- **导入失败错误被弹窗遮挡**：`submitImport` 失败只设置页面顶部 `error`，而导入弹窗仍打开且有遮罩（`SettlementsView.vue:147-148`、`185-190`、`265-296`），用户看不到失败原因，容易重复提交。疑似 UX 缺陷。
- **差异数颜色语义反用**：详情“差异”指标在对账通过（差异 0）时用 `text-up`（红涨色），存在差异时用 `text-down`（绿跌色）（`SettlementsView.vue:245`；色板 `styles/theme.css:4`、`135-140`）。与交易系统“红涨绿跌”的语义冲突，疑似视觉缺陷。
- **成功 toast 日期是 ISO 原文**：CTP 导入 toast 直接拼接后端 `result.date`（`day.isoformat()`），显示为 `2026-11-03T00:00:00+00:00` 而不是 `2026-11-03`；且“存在差异”时仍用 success（绿色）toast（`SettlementsView.vue:140`、`settlement.py:246`）。
- **P2-01 admin 多 owner `activeId`**：结算查询/导入绑定 `activeId`；管理员顶栏 `activeId` 取账号列表第一个 `is_active`，可能是其他 owner 的账号。本轮不重复判 ❌（P2-01 已登记）。
- **P2-03 无客户端超时**：导入/刷新请求没有超时与取消，可能长时间 loading。本轮不重复判 ❌（P2-03 已登记）。
- **P2-10 结算 NULL 唯一键**：历史 `account_id=NULL` 的结算行不参与按账号查询；本页总是显式传 `account_id`，不会展示这些行；并发写 NULL 行的重复风险仅涉及历史/兼容数据。本轮不重复判 ❌（P2-10 已登记）。
- **列表固定 50 条**：`limit=50`，无分页、搜索、排序；“刷新”按钮重新请求当前激活账号（`settlements.ts:55-61`）。
- **对账是导入时快照**：`diff_summary` 在导入瞬间计算，之后本地成交变化不会自动重算历史记录，列表标签可能滞后。
- **覆盖无提示**：同 `(account_id,date,source)` 重复导入覆盖旧记录且 toast 不说明；手工来源（如 `simnow`）与自动快照来源（`ctp:<id>`）不同，同日可能并存两条。
- **无激活账号不聚合查询**：页面不会回退到“本人全部账号/全部结算”，只显示空态；这是 `W3-07` 的现状行为（`SettlementsView.vue:81-88`）。
- **权限入口不一致**：侧栏对普通用户隐藏“结算”，但路由可达且页面展示导入按钮；最终由后端 403 拦截（`App.vue:24-37`、`trading.py:693-696`）。
