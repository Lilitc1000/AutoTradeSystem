# R-26 批次 1 尾项设计页（K 线周期联动 / F-116 / F-117）

> 状态：**IMPLEMENTED / PASS(SIM)（2026-12-02）**；验收结果与实现偏差见 §9。
> 归属：R-26 批次 1 尾项；**不进入批次 2**。实现完成后由 product 沉淀并删除本文件（git 历史保留）。

## 1. 背景与目标

一句话：收口 R-26 三项残余——详情页与工作台抽屉共用“最近选择周期”、保护单 `kind` 全量筛选、OCO 跨页组改价在只读组查询 + 前端完整腿校验下恢复。

## 2. 不变量（逐条可检验）

- **INV-1 单一周期真相源**：`/market/:symbol` 与工作台 K 线抽屉读写同一个共享模块状态与同一个 localStorage key（`ats.market.interval.v1`），不得各留一份默认值/白名单。
- **INV-2 默认与降级**：无存储、解析失败、存储值不在当前可用周期集合时，运行时一律用 `day`；**不得回退 60m**，不得因读取异常报错或阻断行情。
- **INV-3 合法集合**：可用周期 = 后端 `GET /api/market/intervals` 成功列表（含 `4h`）；接口失败用 `DEFAULT_INTERVALS` 兜底（同样含 `4h`）。抽屉不再维护独立周期白名单。
- **INV-4 不重置**：抽屉打开、切换目标成交只按当前共享周期加载，不改写周期；只有用户点击周期按钮才改变共享周期。
- **INV-5 无导航副作用**：周期联动与抽屉开关不写 URL/history；关闭抽屉仍保留 Tab/分页/筛选/行高亮，关闭语义不变。
- **INV-6 筛选一致性**：`kind` 在服务端 SQL 过滤；列表、`total`、统计、分页基于**同一筛选条件**的全量集合；前端不得再按当前页行过滤冒充筛选结果。
- **INV-7 参数校验**：`kind` 只接受 `STOP_LOSS|TAKE_PROFIT`，非法值 422；`status/account_id/owner_id/aggregate` 语义与现有一致，不因新增参数改变隔离。
- **INV-8 组查询只读隔离**：`oco_group` 查询只读，沿用 owner/account scope 与 `created_at DESC, id DESC` 稳定排序；查他人/不存在组返回空集，不泄露存在性。
- **INV-9 组改价前置条件**：仅当读取成功且组内全量恰好 2 条 ARMED 腿（`STOP_LOSS`+`TAKE_PROFIT` 各一）、双方均可编辑（非策略维护、非旧 trailing）、无额外腿时，才允许打开组改价表单；否则 fail-closed，明确提示，**零 PATCH**。
- **INV-10 写路径唯一**：仍只有 `PATCH /api/protective-orders/oco/{group}`；后端事务原子校验/回滚不变；不新增第二写接口、不做乐观半组提交。

## 3. 影响面与改动顺序

| 层 | 文件/接口 | 改动 |
|---|---|---|
| 前端 | 新增 `frontend/src/lib/chart_interval.ts`（或 shared 同级模块） | 共享周期 ref + localStorage 读写/校验/降级，唯一 key |
| 前端 | `frontend/src/views/SymbolView.vue` | 周期初值改为共享状态；沿用后端周期列表；用户切周期写回共享状态 |
| 前端 | `frontend/src/features/trading-desk/components/KLineDrawer.vue` | 周期选项改为共享可用集合（含 4h）；打开/切成交不重置；切周期写回 |
| 前端 | `frontend/src/features/trading-desk/composables/useKLineDrawer.ts` | 仅更新注释边界：抽屉开关仍不持久化，周期单独持久化 |
| 前端 | `frontend/src/api/protective_orders.ts` | 列表参数新增 `kind`、`oco_group` |
| 前端 | `frontend/src/features/protection/ProtectiveOrdersPanel.vue` | 删除当前页 `kind` 过滤与提示；列表/统计请求带 `kind`；组改价改为点击后异步读取组腿并校验 |
| 后端 | `trading/router/protective_orders.py` | `GET /api/protective-orders` 新增可选 `kind`、`oco_group`（带校验），透传到服务层 |
| 后端 | `trading/application/protective_order_service.py` | `list_protective_orders` 增加 `kind`/`oco_group` 的 SQL 条件；total 仍为筛选后全量 |
| 测试 | 后端路由/应用测试 | `kind`/`oco_group` 过滤、total、隔离、非法参数、空组 |
| 测试 | 前端 Vitest/E2E | 周期共享与降级、kind 请求、OCO 完整/不完整组路径 |
| 文档 | `docs/features/dashboard.md`、`protective-orders.md`、`backlog.md` F-116/F-117 | 由 product/test 按实现结果回写，不阻塞实现派发 |

**改动顺序**：① 共享周期模块 + 详情页 + 抽屉；② 后端 `kind` + 前端筛选/统计；③ 后端 `oco_group` + 前端组改价闸门；④ 测试与文档回写。后端 ②③ 可同一提交，前端按上述顺序独立验收。

## 4. 失败路径（fail-closed 优先）

| 场景 | 行为 |
|---|---|
| localStorage 读取/解析异常、写入失败 | 运行时用 `day`，不报错、不阻断；写入失败仅本次会话生效 |
| 存储值不在可用周期列表 | 用 `day`，不把脏值当有效值；用户下次选择时覆盖 |
| `/api/market/intervals` 失败 | 用内置 `DEFAULT_INTERVALS`（含 4h），保留现有“行情不阻断”语义 |
| 抽屉打开时共享周期已被外部改动 | 按最新共享值加载；不重置为默认 |
| `kind` 非法 | 后端 422；前端只发枚举值 |
| 列表/统计加载失败 | 沿用现有错误条/重试；不得显示空列表冒充“无匹配” |
| `oco_group` 查询失败/超时 | 明确错误提示，不打开组改价表单、不发 PATCH |
| 组腿不完整/非 ARMED/策略维护/旧 trailing/存在额外腿 | 明确提示原因，关闭或拒绝打开表单，零写请求 |
| 组查询结果条数 < `total`（超上限） | 视为组不完整，禁止组改价；不得用部分腿提交 |
| `PATCH /oco/{group}` 失败 | 沿用后端事务回滚与现有中文错误；前端保留旧值并刷新 |

## 5. 批次划分（批次 1 尾项矩阵）

| 子批 | 范围 | 依赖 | 必须守住 | 交付物 |
|---|---|---|---|---|
| 1-A | K 线周期联动（共享状态、localStorage、详情页+抽屉、4h） | 批次 1 基线 | INV-1～5 | 前端改动 + Vitest + 抽屉 E2E 新用例 |
| 1-B | F-116 `kind` 全量筛选（后端参数 + 前端列表/统计/分页） | 1-A 无依赖，可并行但同批串行验收 | INV-6～7 | 后端定向测试 + 前端 Vitest/E2E |
| 1-C | F-117 `oco_group` 读取 + 完整腿校验 + 恢复跨页组改价 | 1-B（参数链路同文件） | INV-8～10 | 后端定向测试 + 组改价 E2E/Vitest |

每子批硬约束：实现前确认本页对应不变量 → 只改本子批范围 → 受影响测试 + 本批回归一次 → reviewer 只审本批 diff → 最多 2 轮修复。子批可独立开会话执行；**不得把任一项带入批次 2**。

## 6. 验收矩阵（供 test 消费）

| 编号 | 验证点 | 命令/操作路径 |
|---|---|---|
| AC-1 | 周期模块单测：无存储→`day`；非法/不可用→`day`；合法值读写；写失败不抛 | `cd frontend && npx vitest run tests/chart_interval.spec.ts` |
| AC-2 | 详情页选 4h → 工作台打开抽屉即为 4h；抽屉切周期 → 返回详情页即为该周期；刷新后保持 | 定向 E2E `trading_desk_kline_drawer.spec.ts` + 手工路径 |
| AC-3 | 抽屉打开/切成交不重置周期；关闭抽屉后 Tab/分页/筛选/高亮不变；URL 不变 | 定向 E2E 同上 |
| AC-4 | 后端 `kind` 过滤：列表与 `total` 同集合；与 `status/account/owner` 组合正确；非法值 422 | `bash scripts/agent/test.sh pytest tests/processes/test_protective_orders_router.py tests/application/test_protective_orders.py -q` |
| AC-5 | 前端类型筛选回第 1 页；列表/统计请求均带 `kind`；不再出现“类型筛选作用于当前页”文案 | Vitest + `trading_desk_protective.spec.ts` |
| AC-6 | 后端 `oco_group` 查询：只读、owner/account 隔离、稳定排序、空/越权返回空、total 正确 | 同 AC-4 定向 pytest |
| AC-7 | 跨页 OCO 组可打开组改价并整组更新；半组/非 ARMED/策略/旧 trailing 明确拒绝且零 PATCH | E2E `trading_desk_protective.spec.ts` + 网络断言 |
| AC-8 | 类型检查 | `cd frontend && npx vue-tsc -b` |
| AC-9 | 前端单测（改动相关） | `cd frontend && npx vitest run tests/protective.spec.ts tests/protective_api.spec.ts tests/chart_interval.spec.ts` |
| AC-10 | T1 回归 | `bash scripts/agent/test.sh r1a` 与 `r1b`（按实际改动） |
| AC-11 | 批次门禁 | `bash scripts/agent/test.sh r0f`；定向 E2E `bash scripts/test/run_e2e.sh npx playwright test tests/e2e/trading_desk_kline_drawer.spec.ts tests/e2e/trading_desk_protective.spec.ts` |
| AC-12 | 文档回写 | `docs/features/dashboard.md`、`protective-orders.md` 与 `backlog.md` F-116/F-117 状态一致 |

## 7. 非目标

- 不改交易状态机、保护单写事务、owner/account 隔离模型、下单价/风控规则。
- 不为周期联动写 URL/路由参数，不新增“周期记忆”服务端存储。
- 不新增保护单第二写接口、不做 OCO 半组/乐观提交、不改 `PATCH /oco/{group}` 契约。
- 不在本批做批次 2（策略编辑器）或批次 4（R-08/R-12）范围。
- 不顺手重构列表/抽屉无关代码；发现问题记 NEXT-BATCH。

## 8. 待确认（默认口径，未反对即按此实现）

1. **统计 500 上限**：统计条请求带 `kind` 后仍在 `limit=500` 内计数，并在 `total>500` 时保留“统计基于最近 500 条”提示；`total` 本身来自后端筛选后全量。若要求统计绝对全量，需另加按状态聚合端点（本批不做）。**（已按此实现，验收无偏差，见 §9.3）**
2. **OCO 组附加腿**：组内存在任何非 ARMED 或第三条腿即判不完整，禁止组改价（比后端“更新全部 ARMED 腿”更严格，避免历史腿语义歧义）。

## 9. 实现结果与验收（IMPLEMENTED / PASS(SIM)，2026-12-02）

### 9.1 实际契约与落位

| 项 | 最终实现 |
|---|---|
| 共享周期模块 | 实际落位 `frontend/src/shared/composables/useKlineInterval.ts`（设计原写 `frontend/src/lib/chart_interval.ts`，仅路径差异、功能等价） |
| localStorage key | `ats.market.interval.v1`（与设计一致） |
| 默认周期 | 常量 `KLINE_INTERVAL_FALLBACK = "day"`；无存储/读取异常/非法值一律降级 `day`，不回退 60m、不阻断行情 |
| 可用集合 | `availableIntervals` 初始为 `DEFAULT_INTERVALS`（含 `4h`）；`SymbolView` 成功获取 `/api/market/intervals` 后更新；空列表不覆盖内置兜底 |
| 详情↔抽屉联动 | 两处 import 同一模块级单例 ref；打开抽屉/切成交按共享值加载，不重置；仅用户点周期按钮才改写并落盘 |
| F-116 `kind` | `GET /api/protective-orders` 新增 `kind`（`STOP_LOSS / TAKE_PROFIT`，非法 422）；`list_protective_orders` 将 `ProtectiveOrder.kind == kind` 下推 SQL；列表/`total`/统计/分页同一筛选集合，前端不再本地过滤当前页 |
| F-117 `oco_group` | `GET /api/protective-orders` 新增 `oco_group`（非空、≤64 字符，否则 422）；只读读取完整组、沿用 owner/account 隔离与 `created_at DESC, id DESC` 稳定排序；前端点击组改价后异步读组腿并校验，跨页可组改价；半组/非 ARMED/策略维护/旧 trailing/额外腿/超上限一律 fail-closed，**零 PATCH**；写路径仍唯一 `PATCH /oco/{group}` |

### 9.2 验收标准结果

| 编号 | 结论 | 证据摘要 |
|---|---|---|
| AC-1 周期模块单测 | PASS | 无存储/非法→`day`、合法读写、写失败不抛；Vitest |
| AC-2 详情↔抽屉联动/持久化 | PASS | 定向 E2E 周期共享 + 手工路径 |
| AC-3 不重置/无导航副作用 | PASS | 抽屉打开/切成交不重置；URL/状态不变；定向 E2E |
| AC-4 `kind` 过滤/total/422 | PASS | 后端保护单定向 50 passed |
| AC-5 前端类型筛选回第 1 页/请求带 `kind` | PASS | Vitest + E2E |
| AC-6 `oco_group` 只读/隔离/排序/空 | PASS | 后端保护单定向 50 passed |
| AC-7 跨页组改价/异常 fail-closed | PASS | 定向 E2E 25 passed + 网络断言 |
| AC-8 类型检查 | PASS | `npx vue-tsc -b`，0 error |
| AC-9 前端改动相关单测 | PASS | 全量 Vitest 100 files / 1032 tests |
| AC-10 T1 回归 | PASS | 由批次门禁 `r0f` 覆盖（3912 passed） |
| AC-11 批次门禁 | PASS | `r0f` 3912 passed；定向 E2E 25 passed |
| AC-12 文档回写 | 交接 | 由 product 回写 `dashboard.md`/`protective-orders.md`/`backlog.md` F-116/F-117；不阻塞本批实现结论 |

### 9.3 与设计的偏差 / 需注明项

- **默认周期**：本设计 §2 INV-2 已定义默认 `day`；批次 1 基线原写 60m，尾项按本设计落为 `day`，执行计划 §4.2 D/E12-1-07/§10 #11 保留 60m 历史并加尾项注记。
- **统计 500 上限**：最终实现保持“筛选后 `limit=500` 全量 + 超限提示”，`total` 来自服务端筛选后全量；与 §8 #1 一致，**无偏差**；绝对全量聚合端点不在本批。
- **模块落位路径**：`shared/composables/useKlineInterval.ts` 而非 `lib/chart_interval.ts`，功能与不变量不变。

### 9.4 验证证据与残余风险

- 证据：后端保护单定向 **50 passed**；`r0f` **3912 passed**；`vue-tsc` **0 error**；全量 Vitest **100 files / 1032 tests**；定向 E2E **25 passed**。
- UI 审：**真实截图复审通过（初次 4 条 P1 已修复，残余 P2）**。初次真实 Chromium 截图审出 4 条 P1——保护单统计色、OCO 当前值裁切、5 根 fixture 下 K 线主副图误读、760 抽屉无成交列表——均已修复并经真实截图复验通过，无 P0/P1；残余 P2 以 backlog R26-UI-06～10 为准（R26-UI-01～05 为上一轮离线审历史），按约定不在本批修，由后续批次/产品排期。截图入口 `bash scripts/test/ui_audit.sh r26-batch1-ui`，证据 `backend/data/acceptance/20261202/r26-batch1-ui/`（7 PNG，gitignored，清单见该目录 `README.md`）。
- 残余风险：P2 属体验细节，不影响不变量与 fail-closed 行为；文档状态回写由 product 负责，滞后不改变代码/测试结论。
