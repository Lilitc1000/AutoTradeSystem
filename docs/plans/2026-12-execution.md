# 2026-12 执行计划（临时）

> 状态：执行中活文档；**批次 0 DONE（文档落盘）、批次 1 FINAL / PASS(SIM)（2026-12-02，
> 含尾项：K 线周期共享 / F-116 / F-117 已闭环，证据 §4.10）、批次 2 DONE / PASS(SIM)
> （2026-12-03，2-A/2-B/2-C/2-D 全部完成，证据 §5.7；设计页
> `docs/plans/2026-12-batch2-strategy-editor-design.md` 已标 IMPLEMENTED/PASS(SIM)）、
> 批次 3 DONE / PASS(SIM)（2026-12-04：基础版 A0/A1/A2a/A2b/A3/A4/A5 ＋ 增量 A2c 慢执行全部 PASS；
> 基础版证据 §6.8，增量证据 §6.9）**。
> **2026-12-04 增量已完成：3-A2c 慢执行 pending/revalidation 已实现并验收；A3 契约已移除
> `signal<execution` 422、允许慢执行；A5 已增加慢执行提示与 `pending_stats` 展示。基础版历史与证据保留。**
> **下一批仍为批次 4（保护单 R-08 + R-12 收口），增量不阻塞；R-11.9 已可进入 VD 评估。**
> 批次 3 基础版历史（保留不删）：2026-12-03 用户裁决路径 A 真双周期；设计页
> `docs/plans/2026-12-batch3-multitimeframe-scan-design.md` 按 A0→A1→A2a→A2b→A3→A4→A5；
> A0 对拍门 2026-12-03 PASS（固定样本 8 例 + 真实 rb、4 次真实换月；证据
> `backend/data/acceptance/202612/batch3/a0/`）；A1 放行门为 A0 基线零漂移；A2 曾因
> `BuiltinSignalRuntime` 复制经典核心被 reviewer 判严重问题，A2b 六域零漂移 + 单一实现门禁
> 通过后 A2 才算完成——上述历史已闭环，完成记录见 §6.8。R-11.12（A4）独立但不能替代 R-11.9；
> 批次边界可更新，**执行中不扩范围**。
> 生命周期：全部批次闭环后，由 product 沉淀永久教训到角色卡/`docs/agents/architecture.md`，
> 删除本文件（git 历史保留）。
> 真相源：代码与运行行为 > 测试 > 角色卡/本文（AGENTS.md #8）。
> 读取纪律：主 agent/子 agent 只读指定编号小节，不全文读入。

## 0. 背景与目标

**一句话**：在既有模块化单体上完成 2026-12 五项收口——交易工作台（R-26）、策略编辑器（R-01/03/09）、
回测多周期（R-11.9/11.12）、保护单（R-08/R-12）、F-80-C 豁免与旧实现清理；每批独立验收、独立开会话执行。

已确认决策（用户 2026-12-01，不再重议）：

- **R-26 交易工作台**：Tab = 持仓 / 挂单 / 委托 / 成交 / 保护单；默认持仓；每 Tab 分页；
  成交时间范围筛选；行右侧详情图标；挂单可撤/改价；委托只读；成交详情；保护单独立 Tab。
- **R-26 路由（2026-12-01 定稿）**：**方案 A，`/dashboard` 就地升级**（原 `HomeView` 路径即工作台）；
  **不新增 `/trading`**；**不做旧路由重定向**；历史 `/trading` 兼容行同批删除；
  `/protective-orders` 直接 404（不重定向）。
- **保护单唯一入口** = 工作台保护单 Tab；旧 `/protective-orders` 直接删除（不重定向）；
  侧栏独立入口删除；下单面板开仓创建止损/止盈保留。
- **K 线定位** = 工作台内 K 线抽屉，不走跨页面返回链：点成交行 K 线图标 → 抽屉打开并定位；
  关闭抽屉保留原 Tab/分页/筛选/行高亮；同 bar 多成交聚合成一个标记，点开列表并高亮目标成交。
- **R-12 口径**：OCO 成组改价走表单 `PATCH /oco/{group}`；K 线拖线只改被拖单腿；不新增 K 线成组拖线。
- **R-11.9 口径（2026-12-03 用户裁决，不再重议）**：运行时同账号同品种单一 ownership 不变；
  扫描多信号周期 + 单执行周期，**执行周期真实参与成交**，线性候选、不并行持仓；
  **不接受只展示/降级**。实施按设计页 §8 的 A0 对拍门 → A1 共享执行/换月 → A2a 双周期语义 →
  A2b 内置语义去重（强制）→ A3 扫描契约/线性候选 → A4 报告 meta（R-11.12 独立可并行）→
  A5 前端/E2E/UI/门禁。
  **A0 已于 2026-12-03 PASS（固定样本 + 真实 rb、4 次真实换月）；A1 放行门=A0 基线零漂移；
  2026-12-04 用户裁决方案 A：`signal<execution` 允许——新增 A2c pending/revalidation（依赖 A2b），
  signal bar 登记 pending，下一根 execution bar open 用截断历史重确认，按 open 成交；失效记
  `SIGNAL_INVALIDATED`/`SIGNAL_EXPIRED`；每 `(instance,symbol,rule)` 最多一个 pending，不排队；
  A3 移除慢执行 422；R-11.9 未完成（含 A2c 增量）前不得标 VD。**（2026-12-04 已完成，A2c-E01～E10
  PASS，证据 §6.9。）**
- **R-09**：按**尽量完整方向**做 dry-run——保存/启动运行检查、代码加载、语法/import、bwrap 启动、
  样例 bar 多品种/多周期短模拟、fake broker、无真实交易/无网络、异常/intent 合法性/基本
  ownership/风控/超时；dry-run 失败 fail-closed，不允许启动 LIVE。**验收分层（最小启动 + 短样例
  模拟），口径 PASS(SIM)，不做真实 CTP/真实实盘 T3，不宣称真实实盘验收。**
- **F-80-C**：EXEMPT；真实环境 PASS(SIM)，不要求真实 T3。

## 1. 全局规则（每批都适用）

1. 实现前 1 页设计（本批不变量/影响面/失败路径/验收矩阵）；只改本批范围。
2. 旧实现删除、旧测试迁移、无隐藏旧入口是**每批完成条件**，不是收尾批次专属。
3. 批次门禁：高风险 reviewer（本计划 1/2/3/4 批强制，**只审本批 diff，不做全量复审**）+
   test 证据 + ui 签收（涉及 UI）+ 无 P0 回归 + 证据落盘 `backend/data/acceptance/202612/<batch>/`。
   每批从本批标题处即可独立开会话执行（输入=依赖批次产物 + 本批清单；输出=本批交付物）。
4. 测试预算：实现期只跑 T0/T1a 定向；批次门禁跑一次 T2（`test.sh r0f`；命中 migration/持久层才加 `mig`）；
   E2E 只跑受影响 spec；全量 E2E 留收尾/门禁。
5. 最多 2 轮修复；第 2 轮后只修 P0，其余记录并汇报。范围失控（第 3 轮未收敛/文件数翻倍）停批回 architect。
6. 文档回写门禁：发现文档与代码冲突，本批回报标注，由主 agent/product 修正；缺回写不能判 DONE。
7. 不新增第二实现、兼容层、隐藏入口；如确需兼容层，必须先经用户批准并写移除条件/期限。
8. commit/push 未获用户明确授权前不做。

### 1.0 旧测试迁移原则

- 只迁移/删除**确实被本批替代**的断言；不得为过门禁而删除仍有价值的主断言。
- 旧 spec 中与旧入口无关的主断言（账号隔离、生产语义、失败路径）必须迁入新 spec 或保留。
- 迁移后在回报中列出「旧用例 → 新用例/删除原因」；reviewer 只审迁移 diff。
- 新增 spec 命名用页面/功能语义，禁止批次号/需求号前缀（`test_e2e_file_naming.py` 门禁）。

### 1.1 每批完成条件（统一清单）

- [ ] 旧实现删除：本批“删除”清单全部完成，`rg`/构建无残留。
- [ ] 旧测试迁移：本批“测试迁移”清单逐项完成；新增 spec 命名符合
      `backend/tests/processes/test_e2e_file_naming.py`（禁止批次号/需求号前缀）。
- [ ] 无隐藏旧入口：路由、侧栏、TITLES、深链、文档、测试 mock、import 全部检查。
- [ ] 不变量守住：本批列出的 INV + 全局 fail-closed/时区/account_id。
- [ ] reviewer 结论（高风险）+ ui 签收（UI）+ test 证据。
- [ ] 计划/文档回写；发现的新问题标 `NEXT-BATCH`，不扩本批。

## 2. 批次总览

| 批次 | 范围 | 依赖 | 主要风险 | 独立验收 | 状态（2026-12-04） |
|---|---|---|---|---|---|
| 0 | 文档收口：R-26 需求登记与路由定稿、R-09 dry-run 口径、旧入口/测试迁移清单、架构地图确认 | 无 | 需求编号/验收标准未落，后续返工 | 文档一致性检查 | DONE（文档落盘） |
| 1 | 交易工作台 R-26（`/dashboard` 就地升级、五 Tab、保护单 Tab、删除 `/protective-orders`、后端分页契约） | 0 | 分页契约改动面、K 线抽屉生命周期、旧页测试迁移遗漏 | T1 + r0f + E2E | **FINAL / PASS(SIM)**（含尾项；证据 §4.8 + §4.10） |
| 2 | 策略编辑器 R-01/03/09（CodeMirror、参数表单、完整方向沙箱 dry-run 分层验收） | 1（已完成；原“1/2 并行”作废，串行执行） | dry-run 副作用/资源/样例覆盖、编辑器回归 | T1 + r0f + E2E + 真实 bwrap + PASS(SIM)（无真实 T3） | **DONE / PASS(SIM)**（2-A/2-B/2-C/2-D；证据 §5.7） |
| 3 | 回测 R-11.9/11.12（多信号周期扫描、执行周期真实参与成交、报告字段映射）；**2026-12-04 增量：A2c 慢执行 pending（已完成）、A3 移除慢执行 422（已完成）、A5 提示/`pending_stats`（已完成）** | 2（已完成，版本/参数契约稳定） | A0 对拍漂移、共享换月层、双周期时序/挂单、pending 未来函数、报告口径 | A0 + T1 + r0f + E2E + A2c 离线多品种 | **DONE / PASS(SIM)（2026-12-04，含 A2c 增量；基础版 §6.8 + 增量 §6.9）**；历史：2026-12-03 路径 A 真双周期、A0 PASS、A2 复制核心由 A2b 去重闭环 |
| 4 | 保护单 R-08 + R-12 收口（SDK 更新、OCO 表单、拖线单腿；F-116/F-117 已由批次 1 尾项闭环，不再承接） | 1（保护单 Tab 已上线） | 策略维护边界、成组副作用 | T1 + r0f + E2E + PASS(SIM) | **DONE / PASS(SIM)（2026-12-05；R-08/R-12 升 VD；证据 §7.7）** |
| 5 | F-80-C 豁免登记 + 收口清理（旧实现/旧测试/文档/架构检查） | 1–4 | 残留假绿、全量回归 | r0（含迁移；需要时单跑 mig，不重复）+ 全量 E2E | **DONE / PASS(SIM)（2026-12-05；r0 4388 / 全量 E2E 228 passed；证据 §8.7；E12-5-05 删除计划待提交后执行）** |

依赖说明：批次 1 已完成并 FINAL（含尾项）；批次 2 DONE / PASS(SIM)（2026-12-03，证据 §5.7）；
**批次 3 DONE / PASS(SIM)（2026-12-04，基础版证据 §6.8 + 增量 §6.9，A2c/A3/A5 已完成）**；
3 依赖 2 的版本/参数契约稳定（已稳定）；4 依赖 1 的保护单 Tab（已上线），**批次 4 可独立开始，
不需要借用批次 3 的 A2c/A3 文件/通道**；**F-116/F-117 已在批次 1 尾项闭环（§4.10），
批次 4 不再承接这两项**；5 必须在 1–4 全部完成条件满足后执行，R-11.9 已可进入 VD 评估。
> **2026-12-05 更新**：批次 4 **DONE / PASS(SIM)**（R-08/R-12 升 `VERIFIED_DONE`，`r0f` 4274 passed/0 failed、受影响 E2E 31 passed、`vue-tsc` 0、E12-4-05 真实测试 PG 集成 + 真实浏览器 E2E(mock)；证据 §7.7）；批次 5 **DONE / PASS(SIM)**（`r0` 4388 passed 含迁移、全量隔离 E2E 228 passed / 0 failed / 3 skipped、`vue-tsc` 0、F-80-C EXEMPT 完整、旧入口/架构检查通过；证据 §8.7）。**E12-5-05 剩余仅删除本执行计划与批次 4/5 设计页——按用户指示本批不删（未提交，删除会丢历史），待提交后由 product 执行。**

---

## 3. 批次 0：文档收口

**目标**：让后续批次有唯一需求编号、旧入口清单、测试迁移清单与架构边界，避免边做边改口径。

### 3.1 新增/修改/删除/重定向

| 类型 | 内容 | 负责 |
|---|---|---|
| 新增 | `docs/agents/architecture.md`（本轮已落盘） | architect |
| 新增 | `docs/plans/2026-12-execution.md`（本文件） | architect |
| 修改 | `docs/features/requirements/current.md`：**product 已于 2026-12-01 登记 R-26/F-80-C EXEMPT**；批次 0 核对编号/验收标准/统计一致，补齐缺口 | product |
| 修改 | `docs/backlog.md`：**product 已登记 R-26 §1.8**；核对旧保护单页删除/测试迁移与 F-80-C 豁免 | product |
| 修改 | `docs/agents/product.md`：**product 已更新 2026-12-01 当前阶段**；核对与本计划一致 | product |
| 修改 | `docs/features/dashboard.md`：从“总览”改为交易工作台基线；`docs/features/protective-orders.md` 标注入口迁移 | product/test |
| 修改 | `docs/agents/ui.md`：保护单管理入口改为工作台 Tab；工作台/抽屉交互规范 | ui |
| 删除 | 无代码；不删除旧文档（由 product 按生命周期处理） | — |
| 重定向 | 无 | — |

### 3.2 旧测试迁移

- 本批为文档批，无测试迁移；只登记批次 1–4 的迁移表（见各批 §4.4/§5.3/§6.3/§7.3）。

### 3.3 验收（T0：文档）

- **E12-0-01**：`current.md` 有 R-26 编号、五 Tab/默认/分页/筛选/抽屉/唯一入口验收标准，可执行。
- **E12-0-02**：`backlog.md` 与 `current.md` 对 R-26、F-80-C 的编号/状态一致，无重复编号。
- **E12-0-03**：旧入口清单完整：`/protective-orders`、侧栏“保护单”、TITLES、`ProtectiveOrdersView.vue`、
  相关 E2E/Vitest、文档提及；测试迁移表可逐项勾选。
- **E12-0-04**：`git diff --stat` 仅 docs，无业务代码/测试改动。
- **E12-0-05**：`architecture.md` 与本文不变量/批次一致（交叉检查 INV-ARCH-10/11/12/13、
  R-26 路由定稿 §5.1、R-09 dry-run 能力边界 §10）。

### 3.4 停止条件

- product 未确认 R-26 验收标准或编号冲突未解决 → 停，不进入批次 1。
- “`/dashboard` 就地升级”“委托 Tab 范围”“R-09 dry-run 口径”已于 2026-12-01 确认，不再阻塞；
  若 product 文档与定稿冲突（如残留路由 TBD/最小 dry-run 口径）→ 停，先由 product 修正。

### 3.5 交付物

- 文档 diff；旧入口/测试迁移清单；R-26 需求与验收标准；批次 0 验收记录。

---

## 4. 批次 1：交易工作台 R-26（FINAL / PASS(SIM)，含尾项，2026-12-02）

**目标**：用工作台替换现有总览交易区与独立保护单页；五 Tab、分页、筛选、行详情、K 线抽屉、
保护单唯一入口；后端只补查询分页，不改交易决策。

### 4.1 新增/修改/删除/重定向

| 类型 | 内容 |
|---|---|
| 新增 | `frontend/src/features/trading-desk/`：`TradingDeskView`、五 Tab 组件、`KLineDrawer`、行详情抽屉/弹窗、feature store；`shared/api` 复用/下沉订单/成交/持仓查询封装 |
| 新增 | 后端分页参数与响应：`GET /api/trading/positions`、`/orders`、`/trades`、`/api/protective-orders` 增加 `page`（1-based）、`limit`、`total`；稳定排序（时间倒序 + 主键倒序） |
| 修改 | `frontend/src/router.ts`：`/dashboard` 就地升级为工作台（历史 `HomeView` 已删除）；**不新增** `/trading`；**不保留/新增旧路由重定向**（历史 `/trading → /dashboard` 兼容行同批删除）；**删除** `/protective-orders` 路由 |
| 修改 | `frontend/src/App.vue`：侧栏“总览”→“交易工作台”；删除“保护单”；删除 TITLES `protective-orders` |
| 修改/删除 | `frontend/src/views/HomeView.vue`：交易区/资金摘要/账号上下文/轮询与 SSE 语义已迁入工作台并删除旧总览页（现由 `TradingDeskView` + `useDeskAccount` 承接） |
| 删除 | `frontend/src/views/ProtectiveOrdersView.vue`；`frontend/src/components/OpenOrdersCard.vue`（仅 HomeView 使用，迁入工作台后删除）；旧总览中重复的持仓/挂单/成交渲染与相关私有状态 |
| 删除 | 前端对旧页的导航/标题/测试 mock 入口；旧页专用测试（见 4.4） |
| 保留 | `frontend/src/api/protective_orders.ts`（能力 API）、`ProtectiveOrderModal.vue`（新建/编辑表单）、`KLineChart`（抽屉复用）、`TradeDetailModal`（成交详情复用）、`OrderPanel` 开仓附带止损/止盈逻辑（用户确认保留） |
| 重定向 | **无**：`/protective-orders` 直接 404（NotFound），禁止 redirect/别名/隐藏菜单；`/trading` 不做 redirect，兼容行同批删除 |

### 4.2 R-26 设计要点（本批必须实现的口径）

#### A. Tab 与默认

- Tab 顺序：持仓（默认）、挂单、委托、成交、保护单。
- 每 Tab 独立保存 `{page, size, filter}`；Tab 切换保留各自状态；账号切换/owner 切换重置全部状态。
- 数据加载：激活 Tab 首次加载；筛选/分页/账号变化刷新；SSE `trade.fill` / `trade.order.status`
  到达时静默刷新事件相关的已加载 Tab（持仓/挂单/委托/成交，不得重置分页/筛选）；
  保护单无 SSE，切 Tab/手动刷新拉取，不因成交流无谓重拉。

#### B. 分页契约

- 统一 `page`（默认 1，`ge=1`）+ `limit`（默认 20，后端允许 1–500 兼容旧调用）+ `total`；
  工作台 UI 只提供 20/50/100 三档页大小。
- 响应新增 `total`/`page`/`limit`；旧字段不删（订单/成交/持仓/保护单主体字段不变）。
- 稳定排序：成交 `ts DESC, id DESC`；订单 `created_at DESC, id DESC`；保护单 `created_at DESC, id DESC`；
  持仓按 `contract ASC`、方向 `LONG` 在 `SHORT` 前、再按来源/实例稳定键排序（由测试固定）。
- 当前页越界（total 变小）：回最后一页并提示；`total=0` 显示空态；参数非法 422（`page<1`/`limit` 越界）。
- 查询必须保留 `account_id/owner_id/aggregate/scope` 语义，不得因分页丢失账号隔离。
- `total` 是**当前筛选条件下**的全量条数；统计条（保护单/持仓汇总）也按筛选后全量计算，
  不得用当前页行数冒充。

#### C. 行右侧详情图标（行为矩阵）

| Tab | 行内可写操作 | 右侧详情 | 说明 |
|---|---|---|---|
| 持仓 | 无 | 行点击/右侧图标 → 跳 `/market/:symbol`（沿用现状） | 不新增持仓详情抽屉；不提供行内平仓；平仓仍在品种详情 `OrderPanel` |
| 挂单 | 撤单、改价（二次确认） | 订单只读详情 | 沿用 `cancel/amend` 语义；失败保留旧值、不重发 |
| 委托 | **无（只读）** | 订单只读详情 | 禁止撤/改按钮；后端无新写接口 |
| 成交 | 无 | 成交详情（复用 `TradeDetailModal`）+ **K 线定位图标** | 两个图标：详情 / K 线 |
| 保护单 | 新建、改价、撤销、OCO 组改价 | 保护单详情/编辑 | 策略维护单只读（409 `PROTECTIVE_STRATEGY_MANAGED`） |

- 委托 Tab 范围：**全部订单历史（含活动单）只读**；挂单 Tab 仅活动单可写。两者语义不同，允许同单在两 Tab 出现。
- 持仓行跳品种页与成交行 K 线抽屉是两条不同路径：持仓跳转是显式导航，不产生返回链要求；
  K 线定位必须留在工作台抽屉内（URL 不变）。
- 查看他人 owner：所有写操作禁用且不发请求；委托/成交只读；后端仍兜底。

#### D. K 线抽屉（核心）

- 打开来源：成交行右侧 K 线图标；**不通过路由跳转**，不产生 history 条目，URL 不变。
- 内容：`KLineChart` + 品种/合约上下文 + 周期选择（**默认 60m**；可切 1m/3m/5m/15m/30m/60m/day，
  集合复用行情详情；重新打开/切成交时回到 60m）；
  **〔尾项更新，2026-12-02：已改为详情页↔抽屉共享周期、默认 `day`、含 `4h`、打开/切成交不重置；
  见 §4.10。上文 60m 为批次 1 基线历史记录，保留不删。〕**
  bars 按目标成交的 `symbol` 拉取；标记只取目标成交所在 `contract` 的成交（避免换月混标；
  跨合约聚合口径已确认见 §10 #6：按 `(contract, bar_ts)` 分组，不跨合约）。
- 定位：目标成交时间 → 对齐到“不晚于成交时间的最后一根 bar”（沿用 `lib/trade_markers` 的
  `alignTradeTsToBar`/`locateTradeBar` 语义）→ `focusTs` 传 `KLineChart`；窗口不含目标时按 focus 重建窗口。
- 聚合：同 `(contract, bar_ts)` 的多笔成交聚合成一个标记；标记显示笔数/方向；点开该标记在抽屉右侧
  成交列表展示该 bar 成交（时间/方向/开平/价格/手数/盈亏），目标成交行高亮并滚动可见；点列表项打开成交详情。
- 抽屉成交数据：按目标成交 `symbol + contract` 调 `GET /trades`（`contract` + `limit=500`；
  **不传 `start/end`**，与 `SymbolView` 口径一致，避免无时区时间与 bars 本地 naive 时间错位）；
  bars 取最近 2000 根；聚合列表只展示已加载成交，达到上限时提示
  “仅显示该合约最近 500 笔成交；更早成交未加载，不代表不存在”，不得假装完整。
- 聚合只作用于工作台抽屉；`SymbolView` 与回测标记维持现状（避免 R-06 回归）。
- 关闭抽屉：**不改变** Tab/页码/页大小/筛选/行高亮；抽屉 K 线实例销毁；再次打开重新加载。
  切换 Tab、翻页、改筛选、切账号时清除行高亮（避免指向不存在行）。
- 抽屉关闭期间 SSE 刷新不改变当前页码；若目标行被新数据挤出当前页，保留高亮 id 但不自动跳页，
  用户再次点 K 线图标仍按该成交重新定位（不把“看不见”当成“已丢失”）。
- 抽屉状态不写入 URL/localStorage；浏览器返回不参与抽屉开关。

#### E. 保护单 Tab（唯一管理入口）

- 完整迁入旧页能力：统计条、状态/类型筛选、新建（复用 `ProtectiveOrderModal`）、编辑、撤销、
  OCO 组改价、来源（手动/策略/OCO）、换月迁移标记、触发来源、失败原因、策略单只读。
- OCO 组改价：表单 `PATCH /oco/{group}`；仅当同组“止损 + 止盈”两腿在当前页同时完整可见且可编辑时
  展示入口，跨页/半组明确提示暂不支持，不静默提交半组（F-117，后续补后端按 `oco_group` 原子读取）。
- 新增分页（后端见 4.1）；筛选变化回第 1 页。
- 实现落位：工作台 `ProtectiveOrdersTab` 只做 props 转发到 `features/protection` 的
  `ProtectiveOrdersPanel`，不复制保护单逻辑；旧 `ProtectiveOrdersView.vue` 已删除。
- 旧 `/protective-orders` 删除后，深链直接 404；无第二管理页/隐藏菜单。

#### F. 失败路径（fail-closed）

| 场景 | 行为 |
|---|---|
| 列表加载失败 | 有旧数据：保留 + 错误条 + 重试；无旧数据：显式“加载失败”，不得显示“暂无数据” |
| 分页越界 | 回最后一页并提示；不显示空页冒充无数据 |
| 时间范围非法（起>止） | 前端拦截；后端 422 `TRADE_TIME_RANGE_INVALID`；筛选不发请求 |
| 撤单/改价失败 | 保留旧值 + 中文原因 + 下一步；不自动重发（沿用 504/502 语义） |
| 保护单写失败/策略单 | 保留旧值；409 中文原因；不静默成功 |
| 抽屉 bars 加载失败 | 抽屉内错误 + 重试；不显示空图/假数据 |
| 目标成交不在 bars 范围 | 定位最近 bar，并提示“该成交早于当前数据范围”；不得把成交钉到图外 |
| 目标成交 404/无权限 | 抽屉内显式错误 + 重试；不渲染他人/不存在成交；账号/owner 切换时父级关闭抽屉并清除行高亮 |
| 账号切换/旧响应 | 关闭抽屉/弹窗，清空状态；请求序号 + `account_id` 双校验丢弃旧响应 |

### 4.3 后端影响与顺序

1. 先加分页参数/`total` 与稳定排序（保留旧字段），补定向测试；不改写交易状态机。
2. 前端工作台按 Tab 接入；先持仓/挂单/委托/成交，再保护单 Tab。
3. 保护单 Tab 能力对齐旧页后，同一批删除旧页/侧栏/路由/测试。
4. 最后补抽屉/聚合/定位与失败路径。

### 4.4 旧测试迁移（必须逐项完成）

| 旧测试/入口 | 处理 |
|---|---|
| `frontend/tests/e2e/protective_orders.spec.ts` | 删除旧页加载/导航用例；换月标记/account scope 断言迁入工作台保护单 Tab spec |
| `frontend/tests/e2e/protective_order_workflow.spec.ts` | 保留品种详情创建/拖线用例；所有 `/protective-orders` 导航改为工作台保护单 Tab；OCO 组改价迁 Tab |
| `frontend/tests/e2e/protective_trigger_source.spec.ts` | 改为工作台保护单 Tab 触发来源断言 |
| `frontend/tests/e2e/account_context.spec.ts`、`follow_active_account.spec.ts`、`manual_close_auto_cancel.spec.ts` | 旧页导航/URL 断言改为工作台 Tab；保留账号切换/只读/自动撤销主断言 |
| `frontend/tests/e2e/ui_acceptance_offline.spec.ts`、`ui_regression_offline.spec.ts` | `/protective-orders` 路径/导航改工作台 Tab；无障碍/截图基线重拍 |
| `frontend/tests/e2e/market_bar_source_screenshots.spec.ts` | `/protective-orders` 截图场景改工作台保护单 Tab |
| `frontend/tests/e2e/open_orders.spec.ts`、`frontend/tests/open_orders_card.spec.ts` | 挂单卡能力迁工作台挂单 Tab；旧组件删除后测试迁移/删除 |
| `frontend/tests/e2e/trade_detail.spec.ts` | 成交详情入口增加工作台成交 Tab；保留品种详情标记入口 |
| `frontend/tests/e2e/workbench.spec.ts` | 若断言总览标题/导航则更新；保留行情→详情→下单流程（该 spec 不是总览功能测试） |
| `frontend/tests/owner_scope_pages.spec.ts` | 移除 `ProtectiveOrdersView`/`OpenOrdersCard` 直挂测试，迁到工作台 Tab/组件；保留只读断言 |
| `frontend/tests/api_owner_params.spec.ts` | 保留保护单 API owner 参数断言（API 未删） |

新增 spec 用语义名（如 `trading_desk.spec.ts`、`trading_desk_protective.spec.ts`、
`trading_desk_kline_drawer.spec.ts`），禁止 `r26_`/`b1_` 前缀。

### 4.5 验收（T1/T2/E2E/T3）

- **E12-1-01 路由/导航**：`/dashboard` 显示工作台，默认持仓；**不新增 `/trading`**、无旧路由重定向
  （历史 `/trading` 兼容行删除后访问显示 404）；侧栏无“保护单”；
  访问 `/protective-orders` 显示 404（URL 不被改写）。E2E + `router.ts` 检查。
- **E12-1-02 分页**：五 Tab 均能翻页、显示 total、页大小 20/50/100；参数非法 422；
  当前页越界回最后一页。后端定向 + E2E。
- **E12-1-03 成交筛选**：默认时间范围符合确认口径；自定义起止（含起止）生效；起>止不请求；
  筛选变化回第 1 页。E2E + 接口测试。
- **E12-1-04 挂单写/委托只读**：挂单撤单/改价二次确认、成功刷新、失败保留旧值；委托 Tab 无撤/改按钮、
  无写请求。E2E。
- **E12-1-05 成交详情**：点击详情打开 `TradeDetailModal`，字段与 `GET /trades/{id}` 一致；缺失字段显示“未知”。E2E。
- **E12-1-06 保护单 Tab**：统计/筛选/新建/编辑/撤销/策略单只读/换月标记/触发来源全部可用；
  同页完整 OCO 组改价可用，跨页/半组不展示组改价入口并明确提示（F-117）；
  分页生效；旧页删除后无功能丢失。E2E + 对照 `protective-orders.md` 清单。
- **E12-1-07 K 线抽屉定位**：点成交行 K 线图标 → 抽屉打开、URL 不变、定位目标 bar；
  **默认周期 60m**，可切 1m/3m/5m/15m/30m/60m/day，重新打开/切成交回到 60m；
  关闭后 Tab/分页/筛选/行高亮保留；再次打开可重新定位。E2E。
  **〔尾项更新，2026-12-02：周期改为详情↔抽屉共享、默认 `day`、含 `4h`、打开/切成交不重置；
  本验收在尾项后以新口径复验通过，见 §4.10。原文 60m 保留为历史。〕**
- **E12-1-08 同 bar 聚合**：同 `(contract, bar_ts)` 多成交只显示一个标记；点开列表含全部成交且目标高亮；
  不同 bar/不同合约不合并；无成交 bar 无标记。Vitest + E2E。
- **E12-1-09 账号/只读**：无 active 账号空态且不发交易请求；查看他人 owner 只读、写操作禁用且无写请求；
  切换账号清空旧数据/关闭抽屉，旧响应不残留。E2E。
- **E12-1-10 旧入口删除**：`rg '"/protective-orders"|ProtectiveOrdersView|OpenOrdersCard'
  frontend/src` 无残留；`rg 'ProtectiveOrdersView|OpenOrdersCard' frontend/tests` 为 0；
  `/protective-orders` 仅允许出现在 404 验收用例（`trading_desk.spec.ts`）与 `/api/protective-orders`
  API/mock；`vue-tsc` 通过；reviewer 确认无隐藏入口。命令检查。
- **E12-1-11 后端不变量**：分页查询仍按 `account_id/owner_id/aggregate` 隔离；排序稳定；无 N+1/超时。
  定向测试。
- **E12-1-12 门禁**：`bash scripts/agent/test.sh r0f`；`cd frontend && npx vue-tsc -b && npx vitest run`；
  受影响 E2E 清单（迁移后实际文件名）：
  `bash scripts/test/run_e2e.sh npx playwright test tests/e2e/trading_desk.spec.ts tests/e2e/trading_desk_protective.spec.ts tests/e2e/trading_desk_kline_drawer.spec.ts`
  （再加本批实际改动的 open_orders/trade_detail/protective*/account_context/follow_active_account 等）；
  证据落盘。T3：本批不要求真实 CTP（查询/展示），PASS(SIM)/隔离栈 E2E 即可。

### 4.6 停止条件

- 路由已定稿：`/dashboard` 就地升级，不新增 `/trading`、不做旧路由重定向；实现中若发现必须
  新增 `/trading`/重定向/第二入口才能完成 → 停，回 architect 裁决，不自行扩展。
- “委托 vs 挂单”口径已确认（委托=全部订单只读，挂单=活动单可写）；若实现需要合并两 Tab
  或给委托新增写入口 → 停，回用户。
- 分页契约改动导致 >2 个既有调用点无法兼容，或需要改交易状态机/DB schema → 停，回 architect。
- K 线抽屉在 KeepAlive/切 Tab/账号切换下出现重复实例/内存泄漏/定位失效，2 轮未收敛 → 停。
- 旧保护单页能力无法在 Tab 内完整迁入（缺后端能力）→ 停，列出缺口交用户，不先删旧页。
- 旧测试迁移后出现“删测试换绿”的迹象 → 停，回 test/reviewer。

### 4.7 交付物

- 工作台组件/分页 API/测试迁移 diff；旧入口删除证据；R-26 验收记录；
  `trading_desk*.spec.ts` 与后端分页测试；ui 签收记录。

### 4.8 完成记录与证据（基线 DONE / PASS(SIM)）

**结论**：批次 1 交付物完成，验收标准 E12-1-01～12 全部 PASS；按 §0 已确认口径记
**PASS(SIM)**（查询/展示类，不要求真实 CTP T3），不宣称真实实盘验收。
**批次 1 随后追加三项尾项（周期共享 / F-116 / F-117）并复验通过，整体升为 FINAL，
尾项证据见 §4.10；本节为尾项前的基线记录，保留不删。**

**UI 审补记（2026-12-02）**：本节基线记录的 UI 审已补做真实 Chromium 截图复审并通过
（初次 4 条 P1 已修复、复验无 P0/P1、残余 P2）；批次 1 UI 审最终状态与证据见下方新增行、
§4.10 及 `docs/plans/2026-12-r26-closeout-design.md §9.4`。

| 证据项 | 结果 | 命令/来源 |
|---|---|---|
| 后端门禁 | **PASS，3901 passed** | `bash scripts/agent/test.sh r0f` |
| 前端类型检查 | **PASS，0 error** | `cd frontend && npx vue-tsc -b` |
| 前端全量单测 | **PASS，1012 passed** | `cd frontend && npx vitest run` |
| 工作台 E2E | **PASS，9 passed** | `bash scripts/test/run_e2e.sh npx playwright test tests/e2e/trading_desk*.spec.ts`（隔离栈真实后端） |
| reviewer | **PASS（第 2 轮后无严重项）** | 第 2 轮严重项「成交默认时间范围跨 CST 自然日边界」已修复并补测试覆盖；只审本批 diff，最多 2 轮修复 |
| 旧入口删除 | **PASS** | `HomeView.vue`/`ProtectiveOrdersView.vue`/`OpenOrdersCard.vue` 已删除；`/protective-orders`、`/trading` 兼容行、侧栏「保护单」、TITLES 已清理；旧测试按 §4.4 迁移/删除 |
| UI 审（真实截图复审） | **真实截图复审通过，0 P0/P1，残余 P2** | `bash scripts/test/ui_audit.sh r26-batch1-ui`；证据 `backend/data/acceptance/20261202/r26-batch1-ui/`（7 PNG，gitignored）；初次 4 条 P1 已修复并复验（详见 §4.10） |
| 新增测试 | 已落位 | `trading_desk.spec.ts`、`trading_desk_protective.spec.ts`、`trading_desk_kline_drawer.spec.ts`、`test_trading_workbench_queries.py` 等 |

**验收标准逐条结论**

| 编号 | 结论 | 证据摘要 |
|---|---|---|
| E12-1-01 路由/导航 | PASS | `/dashboard` 工作台、默认持仓；`/protective-orders`/`/trading` 404 且不改写 URL；侧栏无保护单；E2E |
| E12-1-02 分页 | PASS | 五 Tab 翻页/`total`/20-50-100；越界回末页并提示；参数非法 422；E2E + 后端定向 |
| E12-1-03 成交筛选 | PASS | 默认今日（CST 自然日）；起止含端点；起>止不请求；跨日边界严重项已修复并覆盖；E2E + 接口测试 |
| E12-1-04 挂单写/委托只读 | PASS | 撤单/改价二次确认、失败保留旧值；委托无撤/改入口、无写请求；E2E |
| E12-1-05 成交详情 | PASS | `TradeDetailModal` 字段与 `GET /trades/{id}` 一致，缺失显示「未知」；E2E |
| E12-1-06 保护单 Tab | PASS | 统计/筛选/新建/编辑/撤销/策略单只读/换月/触发来源可用；分页生效；同页完整 OCO 组改价可用，跨页限制见 §4.9；E2E |
| E12-1-07 K 线抽屉定位 | PASS | 成交行 K 线图标打开、URL 不变、默认 60m；关闭保留 Tab/分页/筛选/行高亮；E2E |
| E12-1-08 同 bar 聚合 | PASS | 同 `(contract, bar_ts)` 单标记、目标高亮、不跨合约；Vitest + E2E |
| E12-1-09 账号/只读 | PASS | 无 active 空态且不发交易请求；他人 owner 只读、无写请求；切换清空/关抽屉；E2E |
| E12-1-10 旧入口删除 | PASS | diff 确认组件/路由/侧栏/TITLES 删除；旧测试迁移；旧入口 E2E/命令检查通过 |
| E12-1-11 后端不变量 | PASS | `r0f` 3901 passed；分页保持 `account_id/owner_id/aggregate` 隔离、稳定排序；`test_trading_workbench_queries.py` |
| E12-1-12 门禁 | PASS | 本表全部命令；证据归档路径 `backend/data/acceptance/202612/batch1/`（原始日志由 test 落盘；缺失补登不改变代码结论） |

**门禁口径说明**

- 本批按 **PASS(SIM)** 记 DONE：查询/展示类改造，隔离栈真实后端 E2E + 后端 `r0f` 足以验收；
  不宣称真实 CTP/实盘 T3，符合 §0「R-26 不要求真实 T3」。
- `current.md` 与 `backlog.md §1.8` 的需求/批次状态**由 product 回写**（本计划不代改）；
  回写内容应为 R-26 DONE/PASS(SIM) 与本批证据，属文档交接项，不改变本批实现/测试结论。

### 4.9 残余项与交接（NEXT-BATCH，不扩批次 1）

| 项 | 级别 | 处理 | 当前安全行为 |
|---|---|---|---|
| F-116：保护单类型筛选仅当前页（后端列表无 `kind`） | P2 → **DONE / CLOSED** | **已完成（2026-12-02，批次 1 尾项，§4.10）**。原 NEXT-BATCH 计划：`GET /api/protective-orders` 增加 `kind`，列表/统计/分页全量一致；归入批次 4 保护单收口或另立小批，**不进入批次 2** | 尾项前：页面明示「类型筛选作用于当前页」；统计基于已加载最多 500 条并提示。尾项后：`kind` 服务端 SQL 过滤，列表/`total`/统计同一筛选集合，不再本地过滤当前页 |
| F-117：OCO 组腿跨页时当前页组不完整 | P2 → **DONE / CLOSED** | **已完成（2026-12-02，批次 1 尾项，§4.10）**。原 NEXT-BATCH 计划：保护单 API 增加按 `oco_group` 查询或后端原子组读取，再放开跨页组改价；归批次 4 或另立小批，**不进入批次 2** | 尾项前：当前页只看到一条腿时禁用组改价并提示「OCO 组不完整」。尾项后：按 `oco_group` 只读读取完整组、跨页可组改价；半组/非 ARMED/异常 fail-closed，零 PATCH |
| 文档状态回写 | 交接 | product 将 `current.md` R-26、`backlog.md §1.8` 从 MISSING/OPEN 回写为 DONE/PASS(SIM) | 代码与测试已就绪；未回写不改变实现结论 |
| 证据归档 / ui 签收 | 交接 | test/ops 将本批日志归档到 `backend/data/acceptance/202612/batch1/`；ui 签收按 §1.3 补登（如尚未单列） | E2E 已覆盖 UI 行为；缺归档记录不作为代码失败 |

**下一批**：批次 2（策略编辑器 R-01/03/09），可直接独立开会话执行；只读 §1 + §5 + 本节交接，
不得把 F-116/F-117 带入批次 2 扩大范围。批次 2 开始前，`current.md`/`backlog.md` 的状态回写
可作为并行文档动作，不阻塞实现派发。

**尾项闭环后的交接（2026-12-02）**：F-116/F-117 与 K 线周期共享已随批次 1 尾项完成并复验通过
（§4.10），不再结转批次 2/批次 4；下一批仍为**批次 2**。原交接表 F-116/F-117 行保留为历史，
状态已在上表标 DONE/CLOSED。剩余的文档状态回写、证据归档与 ui 签收仍由 product/test/ops 负责，
不改变尾项交付结论。

**批次 2 完成后的交接（2026-12-03）**：批次 2 已 **DONE / PASS(SIM)**（2-A/2-B/2-C/2-D，证据 §5.7），
下一批为**批次 3（回测 R-11.9/11.12）**。批次 3 只读 §1 + §6 + 本节交接；R-09 dry-run 的部署依赖
（独立 `strategy_validation` 进程 + 必填 `VALIDATION_REDIS_URL` + validation ACL）已就绪，
批次 3 不得复用/扩改 dry-run validation 通道。`current.md`/`backlog.md` 的 R-01/R-03/R-09 状态回写
由 product 负责，不阻塞批次 3 派发。

**批次 3 完成后的交接（2026-12-04）**：批次 3 已 **DONE / PASS(SIM)**（基础版 A0/A1/A2a/A2b/A3/A4/A5
＋ 增量 A2c；证据 §6.8 + §6.9），下一批为**批次 4（保护单 R-08 + R-12 收口）**。批次 4 只读 §1 + §7 +
本节交接；不得承接 F-116/F-117（已闭环），不得复用/扩改 R-09 dry-run validation 通道，也不需要
借用批次 3 的 A2c/A3 文件/通道。批次 3 的设计页与本计划的批次 3 小节待 product 沉淀永久教训后按
生命周期删除（git 历史保留）。

### 4.10 批次 1 尾项完成记录与证据（FINAL / PASS(SIM)，2026-12-02）

**范围**：三项尾项均已实现并验证，批次 1 整体标 **FINAL**；不改交易状态机/写事务/隔离模型。
尾项设计页：`docs/plans/2026-12-r26-closeout-design.md`（已标 IMPLEMENTED）。

| 尾项 | 实现结果 | 契约/落位 |
|---|---|---|
| K 线周期共享 | 详情页 `/market/:symbol` 与工作台 K 线抽屉共用同一模块单例与同一存储键；打开抽屉/切换成交按共享周期加载，**不再重置 60m** | 实际模块 `frontend/src/shared/composables/useKlineInterval.ts`；storage key `ats.market.interval.v1`；默认 `day`；合法集合含 `4h`；`availableIntervals` 由后端 `/api/market/intervals` 更新，空响应保留内置兜底 |
| F-116 类型筛选 | `kind` 服务端 SQL 过滤，列表、`total`、统计、分页基于同一筛选条件；前端删除“当前页过滤”提示 | `GET /api/protective-orders` 新增 `kind`（仅 `STOP_LOSS / TAKE_PROFIT`，非法 422）；`list_protective_orders` 下推 `ProtectiveOrder.kind == kind`；统计仍按 `limit=500` 筛选后全量并在超限提示 |
| F-117 OCO 跨页组改价 | 按 `oco_group` 只读读取完整组，跨页可打开组改价；半组/非 ARMED/策略维护/旧 trailing/额外腿/超上限一律 fail-closed，零 PATCH | `GET /api/protective-orders` 新增 `oco_group`（非空且 ≤64 字符，否则 422）；沿用 owner/account 隔离与 `created_at DESC, id DESC` 稳定排序；写路径仍唯一 `PATCH /oco/{group}` |

**与批前记录的偏差（以最终实现为准）**

- 默认周期由批次 1 基线 **60m** 调整为尾项设计 **`day`**（含 `4h`、共享、不重置），
  §4.2 D / §4.5 E12-1-07 / §10 #11 的原 60m 文本仅作历史保留，当前口径为 `day`。
- 统计口径**无偏差**：仍为 `limit=500` 筛选后全量并在 `total>500` 提示
  “统计基于最近 500 条”，`total` 来自服务端筛选后全量；绝对全量聚合端点不在本批。
- 共享周期模块实际落位 `frontend/src/shared/composables/`，非设计页原写的 `frontend/src/lib/`（功能等价）。

**验证证据**

| 证据项 | 结果 | 来源 |
|---|---|---|
| 后端保护单定向 | **PASS，50 passed** | 保护单路由/应用定向 pytest |
| 后端批次门禁 | **PASS，3912 passed** | `bash scripts/agent/test.sh r0f` |
| 前端类型检查 | **PASS，0 error** | `cd frontend && npx vue-tsc -b` |
| 前端全量单测 | **PASS，100 files / 1032 tests** | `cd frontend && npx vitest run` |
| 定向 E2E | **PASS，25 passed** | `bash scripts/test/run_e2e.sh`（周期共享 + 保护单 kind/OCO 相关 spec） |
| UI 审（真实截图复审） | **真实截图复审通过，0 P0/P1，残余 P2** | 原状态：有条件通过（0 P0/P1，5 条 P2）。2026-12-02 补做真实 Chromium 截图复审：初次审出 4 条 P1——保护单统计色、OCO 当前值裁切、5 根 fixture 下 K 线主副图误读、760 抽屉无成交列表——均已修复并复验通过；入口 `bash scripts/test/ui_audit.sh r26-batch1-ui`，证据 `backend/data/acceptance/20261202/r26-batch1-ui/`（7 PNG，gitignored，清单见该目录 `README.md`） |

**残余风险/交接**：UI 审已由“有条件通过”升为**真实截图复审通过**，初次 4 条 P1 全部修复并复验，
无 P0/P1；残余 P2（backlog R26-UI-06～10；R26-UI-01～05 为上一轮离线审历史）属体验细节，已入 backlog 由后续批次/产品排期，
本批不修、不扩范围。截图入口 `bash scripts/test/ui_audit.sh <任务>`，本轮证据
`backend/data/acceptance/20261202/r26-batch1-ui/`（7 PNG，gitignored）。
`current.md`/`backlog.md`/`product.md` 与 feature 文档的状态回写由 **product** 负责（本计划不代改）；
本批代码/测试结论不因文档回写滞后而改变。证据原始日志由 test/ops 落盘
`backend/data/acceptance/202612/batch1/`（缺失补登不改变代码结论）。

---

## 5. 批次 2：策略编辑器 R-01/03/09（DONE / PASS(SIM)，2026-12-03）

> §5.1–§5.6 为设计期基线，保留为历史；最终实现、证据与残余项见 §5.7。

**目标**：详情编辑器统一 CodeMirror 6；参数/schema 结构化表单；运行检查；完整方向沙箱 dry-run
（分层验收）且零交易副作用。

### 5.1 新增/修改/删除/重定向

| 类型 | 内容 |
|---|---|
| 新增 | 前端 `features/strategy`（或触碰即迁）：详情 `CodeEditor` 替换 textarea；参数/schema 结构化编辑；运行检查 UI（语法/导入/沙箱结果） |
| 新增 | 后端 dry-run API：保存/启动策略时运行检查；在 bwrap 沙箱加载代码并跑样例 bar（含多品种/多周期短模拟），fake broker 回放，返回动作/日志/错误/耗时；**零** `trade.order`/`strategy_order_intents`/订单/持仓/保护单写、无网络/无真实交易 |
| 修改 | `StrategyDetailView.vue`、`StrategyParamForm.vue`、策略 API 封装；后端 strategy validator/service |
| 删除 | 详情页旧 textarea 源码/schema 编辑分支；旧“仅语法检查”前端兜底（若被 dry-run 取代）；相关旧断言 |
| 重定向 | 无 |

### 5.2 设计口径

- 本批只收口 R-09 剩余缺口（编辑器/运行检查/沙箱 dry-run）；R-09 的多品种/多周期**实盘运行时**
  已由 R-23 承接并 VD，本批不重做执行链路；本批只做 dry-run 的**样例级**多品种/多周期短模拟，
  不改变运行时 ownership/发单语义，避免范围膨胀。
- R-01：详情源码/历史版本只读预览均用 CodeMirror；高亮/行号/缩进由组件提供；运行中版本只读。
- R-03：参数按 `PARAM_SCHEMA` 渲染结构化表单（数字/布尔/枚举/文本），显示 label 不显示 key；
  schema 高级编辑若保留，必须是结构化/校验入口，不得回到裸 JSON 文本框作为主路径。
- R-09（完整方向，按用户 2026-12-01 确认）：运行检查在**保存/启动策略时**触发，分两层交付：
  - **最小启动层**：代码加载、语法/import 白名单/敏感名/入口映射；真实 bwrap 启动 worker；
    复用 live sandbox 限制（无网络、无凭证、只读源码、rlimit、单事件超时）；空/单 bar 短跑。
  - **短样例模拟层**：样例 bar 多品种/多周期短模拟 + **fake broker**（模拟成交/回报）；
    覆盖异常、intent 合法性、基本 ownership/风控拒绝、超时；固定样例或显式输入，不依赖实时行情。
- dry-run 输入：策略版本 + 样例 bar 序列 + 参数；输出：动作序列/拒绝原因/日志/耗时；
  不写生产运行态 Redis（或写独立 dry-run 命名空间，事毕清理）。
- **零副作用**：不写 `trade.order`/`strategy_order_intents`/orders/positions/protective_orders；
  不连真实 CTP/行情/外部网络。
- **fail-closed**：dry-run 失败 → 拒绝保存/启动，**不得启动 LIVE**；沙箱不可用 → 明确错误，
  禁止父进程执行用户代码兜底、禁止跳过检查或把“不可用”当通过。
- **验收口径**：最小启动层 + 短样例模拟层均 `PASS(SIM)` 即满足 R-09；**不做真实 CTP/真实实盘 T3**，
  不宣称真实实盘验收；dry-run 不生成回测 run/report，不替代 R-11.9/11.12。

### 5.3 旧测试迁移

| 旧测试/断言 | 处理 |
|---|---|
| `frontend/tests/e2e/strategy_ir_detail.spec.ts`、`strategies.spec.ts` | textarea 选择器改 CodeMirror；版本只读/切换断言保留 |
| `frontend/tests/e2e/strategy_wizard_create.spec.ts`、`strategies-risk.spec.ts`、`strategies_submit_guard.spec.ts` | 新建/参数/风控断言回归；删除旧 JSON/textarea 断言 |
| `frontend/tests/params_schema.spec.ts` | 保留纯函数测试；新增表单渲染/错误定位测试 |
| 后端策略校验测试 | 保存门禁断言保留；新增分层 dry-run 测试：最小启动层 + 多品种/多周期短样例 fake broker 层 + fail-closed；零副作用（真实 bwrap + 总线替身零发布） |
| 新增 | `frontend/tests/e2e/strategy_editor_dry_run.spec.ts`（语义名）；后端 `tests/.../test_strategy_dry_run.py` |

### 5.4 验收（T1/T2/E2E/T3）

- **E12-2-01**：详情源码/历史版本均为 CodeMirror（`.cm-editor`），无源码 textarea；高亮/行号/缩进可用；
  运行中实例只读。E2E。
- **E12-2-02**：参数表单按 schema 渲染四类字段、显示 label、不显示 key；非法值内联错误；保存 payload 结构化生成。E2E/Vitest。
- **E12-2-03**：静态校验覆盖语法/导入白名单/敏感名；错误码与路径中文可读；保存前拒绝非法代码。后端测试。
- **E12-2-04 最小启动层**：保存/启动策略触发运行检查；代码加载、语法/import 白名单/敏感名/入口校验；
  真实 bwrap 启动 worker（无网络/无凭证/只读源码/超时）；空/单 bar 短跑返回动作/错误；
  真实 bwrap 下 **零** `trade.order`、零 intent、零订单/持仓/保护单写；沙箱缺失 fail-closed。
  后端测试 + 证据。
- **E12-2-05**：策略详情/新建/版本切换/回测入口回归；旧 textarea 断言删除；`vue-tsc` 通过。
- **E12-2-06 门禁**：`bash scripts/agent/test.sh r0f`；受影响 E2E；真实 bwrap 测试（真实沙箱资源，
  不依赖交易时段；**不属于真实 CTP/实盘 T3**）；证据落盘。**验收口径 PASS(SIM)。**
- **E12-2-07 短样例模拟层**：多品种/多周期样例 bar + fake broker 短模拟；返回动作序列/日志/耗时；
  覆盖策略异常、非法 intent、基本 ownership 冲突、基本风控拒绝、超时均返回明确错误；
  零真实交易/零网络、不写生产运行态。后端测试 + 证据。
- **E12-2-08 dry-run fail-closed**：dry-run 失败时拒绝保存/启动，**不得启动 LIVE**；
  检查不可用时明确报错，不降级父进程执行、不跳过检查。后端负路径测试 + 证据。

### 5.5 停止条件

- dry-run 需要修改 live 执行链路/ownership 才能实现 → 停，回 architect（可能超范围）。
- 真实 bwrap 在目标环境不可用 → 最小启动层记 BLOCKED，不降级父进程执行；编辑器/表单其余项可先验收，
  dry-run 不判 DONE，不得把“检查不可用”当 PASS(SIM)。
- 短样例多品种/多周期模拟需要真实行情/真实柜台才能跑 → 停，回 architect（应使用样例 bar + fake broker，
  不接真实网络/交易）。
- dry-run 失败仍允许启动（尤其 LIVE）→ P0，停，立即回 architect/reviewer，不带缺陷交付。
- 编辑器替换导致历史版本只读/保存回归 2 轮未收敛 → 停。

### 5.6 交付物

- 编辑器/表单/dry-run 实现与测试；**分层 dry-run 证据（最小启动层 + 短样例多品种/多周期模拟层）**；
  零副作用/零网络证据；fail-closed 拒绝启动 LIVE 的负路径证据；旧断言删除记录；ui 签收。

### 5.7 完成记录与证据（DONE / PASS(SIM)，2026-12-03）

**结论**：2-A/2-B/2-C/2-D 全部完成，E12-2-01～12 全部 PASS；按 §0 固定口径记 **PASS(SIM)**
（SIM/隔离栈，无真实 CTP/实盘 T3，不宣称真实实盘验收）。设计页
`docs/plans/2026-12-batch2-strategy-editor-design.md` 已标 IMPLEMENTED/PASS(SIM)。

**子批**：2-A 前端编辑器/参数表单 DONE；2-B dry-run 核心 DONE；2-C transport/integration DONE；
2-D E2E/UI/收口 DONE。

| 证据项 | 结果 | 命令/来源 |
|---|---|---|
| 后端门禁 | **PASS，3994 passed** | `bash scripts/agent/test.sh r0f` |
| 前端类型检查 | **PASS，0 error** | `cd frontend && npx vue-tsc -b` |
| 前端全量单测 | **PASS，102 files / 1056 tests** | `cd frontend && npx vitest run` |
| 受影响 E2E | **PASS，7 passed** | `bash scripts/test/run_e2e.sh`（策略编辑器/运行检查/回归 spec） |
| 真实 API + worker | **PASS** | 真实栈 `/api/strategies/dry-run` 经 `strategy_validation` 返回；`api_dashboard` 无 bwrap 权限仍 PASS |
| Redis ACL | **PASS** | validation 用户仅 `{prefix}:validation:*` + `{prefix}:proc:strategy_validation:*`，无 `+@all`/`FLUSHALL` |
| UI 审 | **7 图真实 Chromium 截图复审通过，0 P0/P1** | `backend/data/acceptance/20261202/batch2-strategy-editor/`（7 PNG + README，gitignored） |
| reviewer | **PASS** | 只审本批 diff，无严重项 |

**实现落位与关键边界**

- **B1 独立 validation 进程**：同镜像、无公开端口、Redis 请求/响应；`api_dashboard` **不**加
  `SYS_ADMIN`/`seccomp=unconfined`。
- **复用库的单一实现**：全仓 `run_dry_run` 唯一入口；CODE 复用 `CodeLiveRuntime`（bwrap +
  `live_sandbox_worker`），IR 复用 `IrLiveRuntime.replay`；bwrap 只经 `sandbox.py`/runtime 构造；
  `strategy_core.py` 零改动（无 dry-run 命令/分支）。
- **ACL 边界**：validation 容器只持 validation ACL 用户的 `REDIS_URL`；无 `DATABASE_URL`/`CTP_*`/`TTS_*`，
  不挂 `env_file`、不依赖 DB/CTP/trade_gateway。
- **volume 边界**：`strategy_validation`/`strategy_validation_e2e` 只挂
  `../backend:/workspace/backend`，**不挂仓库根**，容器内无 `/workspace/.devcontainer/.env`。
- **`VALIDATION_REDIS_URL` 必填 fail-closed**：API 侧为空直接 `STRATEGY_DRY_RUN_UNAVAILABLE`，
  **不回退 `REDIS_URL`**、不本地执行用户代码；已与代码/ops 统一，覆盖设计页 §6.2 旧“默认回退”表述。
- **旧入口删除**：`POST /api/strategies/validate` 已删除；前端运行检查只调 `/dry-run`，
  `rg` 仅剩 `/plan/validate`、`/ir/validate`。

**验收逐条结论**

| 编号 | 结论 | 证据摘要 |
|---|---|---|
| E12-2-01 | PASS | 详情/历史版本 `.cm-editor`，无源码 textarea；行号/高亮/只读可切换；UI 01/02/04 + E2E |
| E12-2-02 | PASS | 四类参数控件、label、字段内联错误、结构化 payload；UI 03 + Vitest |
| E12-2-03 | PASS | 静态层语法/import/敏感名/入口校验，失败 422 且不落库 |
| E12-2-04 | PASS | 真实 bwrap worker ready/空/单 bar；无网络/凭证/只读源码/rlimit；零交易表写 |
| E12-2-05 | PASS | `vue-tsc -b` 0 error；详情/新建/版本/回测回归；旧 textarea 断言删除 |
| E12-2-06 | PASS(SIM) | `r0f` 3994；受影响 E2E 7；UI 7 图复审；真实栈 API 无 cap、validation 有 cap |
| E12-2-07 | PASS | 多品种/多周期样例 + fake broker；异常/非法 intent/ownership/风控/超时明确错误；`simulated=true` |
| E12-2-08 | PASS | dry-run 失败拒绝保存/启动、不写 `STARTING`；sandbox/worker 不可用 503，不父进程兜底 |
| E12-2-09 | PASS | validation 无 `DATABASE_URL`/CTP 凭证；`run_dry_run` 唯一；`strategy_core.py` diff 为空 |
| E12-2-10 | PASS | 队列投递/等待/超时/并发/清理/协议版本；Redis 不可用/worker 停止显式 503/504 |
| E12-2-11 | PASS | 真实 compose 栈：API 容器 bwrap 无权限但 `/dry-run` PASS；validation 容器 bwrap 成功 |
| E12-2-12 | PASS | `/validate` 前后端/路由/测试删除，无残留调用 |

**残余一般项 / P2（2026-12-03 收口；不阻塞批次 3，不改变代码结论）**

| 项 | 级别 | 收口 | 说明 / 当前行为 |
|---|---|---|---|
| B2-UI-01 主操作按钮绿色与旧基线不一致 | P2 | **ACCEPTED（主题口径）** | 用户已定：主操作用主题 primary（当前绿色，成功/主按钮），`--accent` 蓝色用于导航/信息强调；旧「主操作统一蓝色」基线作废，口径见 `docs/agents/ui.md`「已批准设计基线」 |
| B2-UI-02 折行续行缩进不符合预期 | P2 | **FIXED** | `CodeEditor` 启用 `lineWrapping` + `.cm-line` 悬挂缩进（`padding-left`/`text-indent`）；长行完整可读、续行可辨，不改全局主题 |
| B2-UI-03 错误位置/重复提示 | P2 | **FIXED** | 运行检查错误按 layer/字段定位；保存/启动门禁错误只由运行检查卡展示，操作卡不再重复同一条 |
| B2-UI-04 文案“下方”指向不清 | P2 | **FIXED** | 运行检查提示改为明确指向结果面板/动作，去掉含糊的“下方” |
| B2-UI-05 账号上下文截图差异 | P2 | **FIXED** | UI 审计截图前统一激活 `E2E-W3-A` 账号；仅改测试编排，不改业务断言 |
| IR 与 CODE 执行路径不同 | 一般项（已知边界） | **ACCEPTED** | CODE 走真实 bwrap，IR 在 validation 父进程 `replay`；响应/文档已标注，不宣称等价 |
| 队列语义 = Redis List + BRPOP | 一般项 | **DEFERRED** | v1 非 at-least-once；worker 崩溃/请求丢失由 API 504 + TTL 兜底，dry-run 无副作用可安全重试；严格至少一次再评审 Stream |
| v1 不缓存 dry-run | 一般项 | **DEFERRED** | 每次保存/启动真实执行；靠静态层快速失败 + 20s 总预算 + 并发 2 控制，缓存优化延后 |
| 基本风控为样例级 | 一般项 | **ACCEPTED** | 样例价格/资金切片估算，`simulated=true`；不等价生产 R-10，生产 R-10 未改 |
| `strategy_validation` 为新单点 | 一般项（预期） | **ACCEPTED** | 未启动/心跳缺失时保存/启动 fail-closed 503；不为可用性回退 API 执行 |
| 文档状态回写 | 交接 | **保留** | `current.md`/`backlog.md` 的 R-01/R-03/R-09 由 product 回写；滞后不改变代码结论 |

**E2E 文件拆分（2026-12-03）**：原单体 `frontend/tests/e2e/ui_acceptance_offline.spec.ts` 已删除，
按业务域拆为 4 个语义 spec——`strategies_ui_management.spec.ts`、`settlements_records_import.spec.ts`、
`settlements_equity_range.spec.ts`、`protective_order_precision.spec.ts`；登录/激活/截图/清理等编排
抽到共享 `ui_acceptance_helpers.ts`。拆分不改业务断言；`ui_audit.sh [任务名] [spec ...]` 已支持
显式传入 spec 列表（默认仍为 `trading_desk_ui_audit.spec.ts`）。

**证据归档**：2-B 核心 `backend/data/acceptance/202612/batch2/`；2-D UI
`backend/data/acceptance/20261202/batch2-strategy-editor/`；均 gitignored。原始门禁日志由 test/ops
补登不改变代码结论。

---

## 6. 批次 3：回测 R-11.9/11.12（DONE / PASS(SIM)，2026-12-04，含 A2c 增量）

> 设计页：`docs/plans/2026-12-batch3-multitimeframe-scan-design.md`；本节只做执行计划摘要，
> 详细不变量/失败路径/A0 证据/去重边界/A2c 状态机以设计页 §4/§8/§9/§16/§17 为准。
> **状态（2026-12-04 收口 + 增量已完成）**：基础版 A0/A1/A2a/A2b/A3/A4/A5 全部 PASS（证据 §6.8）；
> **2026-12-04 用户裁决方案 A：`signal<execution` 允许；3-A2c 慢执行 pending/revalidation 已实现并验收，
> A3 已移除慢执行 422，A5 已增加慢执行提示与 `pending_stats` 展示（证据 §6.9）**。
> 批次 3 的慢执行范围已标 DONE/PASS(SIM)，R-11.9 已可进入 VD 评估。
> 批次 4 可独立开始，不需要复用 A2c/A3 通道或改写本批文件。
> **历史（2026-12-03 用户裁决 + reviewer 问题，保留不删）**：R-11.9 按原口径做——多信号周期 + 单执行周期，
> **执行周期真实参与成交**，不接受只展示/降级。原 3-A0 只读核对判 BLOCKED 的发现保留为历史
> （设计页 §4.0.1，历史说明不删除）；历史执行顺序为 **A0 对拍门（PASS）→ A1 共享执行/换月 →
> A2a 双周期语义 → A2b 内置语义去重（强制）→ A3 扫描契约/线性候选 → A4 报告 meta（R-11.12 独立）
> → A5 前端/E2E/UI/门禁** 执行。
> **A2 当时不完整（历史，2026-12-04 已由 A2b 闭环）**：`BuiltinSignalRuntime` 复制经典 `BacktestEngine` 约 500 行（换月编排/成交入账/
> 复权/ATR/裁决/风险/日切），违反 INV-B3-17；A2b 六域零漂移 + 单一实现静态门禁 + 变异探针全过，
> A2 才算完成。A2b 未完成不得派发 A3，也不得把复制实现当作 A3 基线。
> **A0 已于 2026-12-03 PASS**：固定样本 8 例 + 真实 rb（2025-01-01～2025-11-30，**4 次真实换月**），
> 证据 `backend/data/acceptance/202612/batch3/a0/`；**A1 放行门为 A0 基线零漂移**；
> R-11.9 未完成前不得标 VD。**（2026-12-04 已完成，R-11.9 可进入 VD 评估，见 §6.8。）**

**目标**：扫描支持多信号周期 + 单执行周期，候选线性执行、不并行持仓；执行周期真实参与成交；
报告正确映射执行/信号/换月字段。

### 6.1 新增/修改/删除/重定向

| 类型 | 内容 |
|---|---|
| 新增 | 扫描表单：多信号周期（多选）+ 单执行周期（单选，真实参与成交）；候选组合展示；结果按两周期标注 |
| 新增 | A1 共享执行/换月机制：`RollExecutionPlan`/`RollExecutor`/`RollPriceAnchor`/`RollScheduler`；经典与 CODE 共用机制、各自注入决策/锚/时点 |
| 新增 | A2a `BuiltinSignalRuntime` + `MultiPeriodBacktestEngine` runtime Protocol；双周期时序/adj-raw 双序列 |
| 新增 | A2b 内置经典语义共享层：换月编排（`RollPolicy`/B-6/腿/状态/风险）、成交入账/今昨仓、复权+ATR、裁决缓存、风险事件、日切/归属；经典与内置同时接入并删除复制实现 |
| 新增（已完成） | A2c 慢执行 pending：`PendingIntent` 状态机/唯一键/覆盖撤销/过期/审计；signal bar 只登记 intent，下一根 execution bar open 用截断历史重确认，按 open 成交；**`signal<execution` 合法** |
| 新增 | 报告 meta 映射：`execution_interval`/`signal_intervals`/`roll_*`；内置推导、用户/IR 真实值、无字段显式“不适用” |
| 修改（已完成） | A3 后端 scan 契约/执行：独立 `ScanRequest`、删 `interval`、候选线性/数据覆盖/部分失败/可复现；**已移除慢执行 422、慢执行前序数据覆盖、`pending_stats`**；前端 `BacktestView`（触碰即迁 `features/backtest`） |
| 修改（已完成） | A5 前端：慢执行提示「会等下一根执行 bar 并按 open 重确认」；结果展示 `pending_stats`；提示不阻断提交 |
| 删除 | 旧单值 `interval`/旧响应形状/`grid_scan` 双入口/旧扫描假控件/旧断言；**“慢执行必须 422/非法”的旧断言与提示**；若存在并行候选执行则删除 |
| 重定向 | 无 |

### 6.2 设计口径（路径 A，不再提供降级）

- **候选定义**：候选 = `(signal_interval, params)` 笛卡尔积；`execution_interval` 为全局单值，
  **真实参与成交**，不是候选维度；线性执行、同一时刻一个候选、不并行持仓。
- **双周期时序**：信号在 signal bar 收盘产生，成交在下一根 execution bar open；同一 ts 先撮合
  执行 bar、再触发信号；换月先于撮合；不得同 bar 成交、不得未来函数。
- **共享层边界**：A1 抽执行机制（订单/force_fill/成交回填/报告行/状态/成本）与可注入的
  锚/调度；A2b 继续抽「内置经典语义编排」（换月编排/成交入账/复权/ATR/裁决/风险/日切/归属），
  **源码只保留一处定义**。事件轴、信号时机、执行序列取价来源、未来函数水位、runtime 协议保留为
  差异注入；**不统一** CODE 逐仓全平全开决策/事件时钟/事件价、IR 引擎。经典/内置用
  「交易日首根执行 bar + 前一根 close/执行根 open」；CODE/IR 保持现有语义。
  **A0 基线零漂移是 A1 放行门**；**A2b 六域零漂移 + 单一实现静态门禁 + 变异探针是 A2 完成门**。
- **保真**：`signal_interval == execution_interval` 必须对拍 A0 基线零漂移；`signal_interval !=
  execution_interval` 结果必然不同，只验收双周期语义/可复现，不得宣称保持旧 PnL。
- **慢执行（2026-12-04 方案 A，允许）**：`signal<execution` 合法，A3 不再 422。signal bar 只登记
  pending intent；下一根 execution bar **open** 时用 `signal_close_ts <= exec_bar.ts` 的截断历史
  重确认；仍有效才按该 bar open 成交；失效记 `SIGNAL_INVALIDATED`/`SIGNAL_EXPIRED`。每
  `(instance,symbol,rule)` 最多一个 pending；同向覆盖、反向撤销；不排队、不跨多根重试；
  禁止用 execution bar 收盘数据决定该 bar open 成交。A2c 未过不得把慢执行接入 A3（**2026-12-04 A2c 已过，
  慢执行已接入 A3 并验收**）。
- **A2c 零漂移门**：`signal>=execution` 必须走基础版原路径，回放 A2b `before.json` 六域
  `diff == []`；A0 固定样本/真实 rb 不变。A2c 只改慢执行分支，不改事件轴/撮合/成本/风控。
- **A0 放行门（已 PASS）**：固定样本 8 例 + 真实 rb（2025-01-01～2025-11-30，**4 次真实换月**）
  逐项对拍 PnL/权益/成交/换月/成本/信号；证据 `backend/data/acceptance/202612/batch3/a0/`；
  不可接受漂移见设计页 §4.0.4；A1/A2a/A2b 回放须零漂移，不得先写适配器再补对拍。
- **R-11.12（A4）独立**：内置由 `interval_minutes` 推导执行/信号周期；CODE/IR 显示真实值；
  换月三态；无字段显式“不适用”。**A4 可先做/并行，但不能替代 R-11.9，A4 完成不关闭批次 3。**
- **权限/范围**：扫描仍 admin；日期范围、品种分组、成本模型、运行时单一 ownership 语义不变。

### 6.3 子批矩阵（输入=前置批次产物 + 本批清单；输出=交付物 + 证据）

| 子批 | 范围 | 依赖 | 不可越过/停止条件 | 独立验收 | 交付物 |
|---|---|---|---|---|---|
| **3-A0 对拍门** | 旧单周期内置回测/扫描基线（固定样本 + 真实 rb）；双周期时序/价格锚实验；共享计划探针；**不改业务代码** | 批次 2 + 用户裁决 | **已 PASS（2026-12-03）**；证据 `a0/`；任一不可接受漂移/无真实换月/锚不可实现/必须复制核心 → **停** | A0-E01～E10 PASS | 基线 golden/JSON、harness、A0 报告、hash/环境、评审记录（已落盘） |
| **3-A1 共享执行/换月** | 抽共享机制；经典 `BacktestEngine` 与 CODE `StrategyRuntime` 共用；IR 不动；只抽机制、不统一决策/锚/时点 | A0 PASS（2026-12-03）+ **A0 基线零漂移** | 经典/CODE 任一漂移、必须复制核心、循环依赖 → **停** | A0 回放零差异 + 六类换月 + CODE/IR 回归 | `roll_executor`、engine/runtime 最小改造、单测、diff 报告 |
| **3-A2a 双周期主循环（语义）** | `MultiPeriodBacktestEngine` runtime Protocol + `BuiltinSignalRuntime`；时序/同 bar/换月锚/adj-raw；**允许临时复制，A2b 必须删除** | A1 | 信号=执行不对拍、未来函数、需改经典主循环、试图在 A2a 支持慢执行 → **停**；`signal<execution` 不实现（A3 422，历史口径，A2c 后已允许）；**A2a 复制实现不得作为 A2 完成依据** | 等价对拍 + 双周期手写样本 + CODE 回归 | Protocol、适配器（语义版）、时序/adj/raw 测试、A2b 待删清单、证据 |
| **3-A2b 内置语义去重（A2 完成门）** | 500 行复制下沉共享层；经典/内置同时接入；删除重复定义；CODE/IR 不动 | A2a + **A2a 六域零漂移** | 六域任一差异、循环依赖、CODE 漂移、需统一决策、仍存在重复核心、变异探针单侧变化 → **停**；回滚本步，不标 A2 完成、不派发 A3 | A2-E01～E08：六域 diff 为空 + 静态门禁 + 变异探针 + 真实 rb 换月 + CODE/IR 回归 | 共享机制模块、去重 diff、六域 before/after 证据、静态门禁/变异测试、评审记录 |
| **3-A2c 慢执行 pending/revalidation（增量，已完成）** | `signal<execution` 合法；signal bar 登记 pending；下一根 execution bar open 用截断历史重确认；open 成交；失效/过期显式；单 pending 覆盖/反向；换月/风控/ownership 优先级 | **A2b + A2b-E01 六域基线** | 无未来函数不成立、多 pending 排队、换月/风控被覆盖、快执行漂移 → **停**；回滚本子批，不进入 A3 增量 | **A2c-E01～E10 全 PASS（2026-12-04）**：状态机/重确认/优先级/真实离线数据 9/9/零漂移 | pending 状态机、截断视图、审计表、真实多品种证据、A2b before 回放 |
| **3-A3 扫描契约/线性候选（含增量，已完成）** | `ScanRequest` 删 `interval`、`execution_interval` 真实参与、`scan_candidates`、线性/覆盖/部分失败/排序/复现；**已移除慢执行 422、慢执行前序数据覆盖、`pending_stats`** | **A2c（已完成）** | 候选并发/不可复现/旧契约残留/数据覆盖未 fail-closed/**慢执行重新 422/出现未来函数** → **停** | E12-3-02/04 后端 + A3 + 慢执行扫描（**已完成**） | router/service/scanner 增量、契约/等价测试、旧 `grid_scan` 删除、慢执行数据覆盖/pending_stats |
| **3-A4 报告 meta（独立）** | 三路报告 meta/三态换月 + 前端 `reportMeta` | 批次 2（独立，可先做/并行） | 需改引擎/扫描、三态无法区分、与 A3/A5 混写 → **停** | E12-3-03 报告部分；**不据此判 R-11.9 VD** | helper、runner/CODE/IR 字段、`reportMeta`、测试 |
| **3-A5 前端/E2E/UI/门禁（含增量，已完成）** | `features/backtest`、双周期表单/结果/失败列表、**慢执行提示/pending_stats 展示**、E2E、真实数据、UI、`r0f` | A3 + A4 | 假控件/旧断言假绿/UI P0/P1/真实数据缺失当 PASS/**慢执行提示写成阻断错误** → **停** | E12-3-01/03/05 + A5 增量（**已完成，0 P0/P1，残余 P2**） | feature、BacktestView、E2E（含慢执行提示）、截图、门禁证据 |

每批硬约束：实现前 1 页子设计 → 只改本批 → 受影响测试 + 本批回归一次 → reviewer 只审本批 diff →
最多 2 轮修复；A1/A2a/A2b/A2c 必须回放 A0/A2b 基线，A2b S1～S3 每步另附六域 before/after，
S4 另附静态门禁 + 变异探针；**A2c 另附无未来函数探针 + pending 状态机测试 + 真实离线多品种证据**；
旧实现/旧测试迁移/死代码删除是本批完成条件；
证据落盘 `backend/data/acceptance/202612/batch3/`；UI 走 `ui_audit.sh batch3-backtest`；
每批可独立开会话执行，矩阵即跨会话交接物。

### 6.4 旧测试迁移

> 兼容删除策略以设计页 §4.0.5 为准：**不保留 `interval` 后端双路径**；旧请求 422、旧响应形状删除、
> 旧 `grid_scan` 入口改造、前端同批迁移；**不得保留可编辑但无效的执行周期控件**。

| 旧测试/断言 | 处理 |
|---|---|
| `frontend/tests/e2e/backtest.spec.ts`（扫描段） | 删除「执行周期控件不存在」；改为执行周期单选存在、信号周期多选；请求断言 `signal_intervals`/`execution_interval`，无 `interval`；结果行含两周期 |
| `backtest_scan_permission.spec.ts` | 权限断言保留；新增多周期请求/403 回归 |
| `frontend/tests/backtest_scan.spec.ts` | payload/断言迁移；删除单周期/无执行周期断言；新增空选择、非法执行周期、候选数、稳定排序、多选；**新增慢执行提示与请求仍发送断言，删除慢执行 422 断言** |
| `backtest_settlement.spec.ts`/`backtest_strategy_switch.spec.ts`/`backtest_cost.spec.ts` | 报告 meta 断言更新；成本/切换主断言保留 |
| 新增 | `frontend/tests/report_meta.spec.ts`；`backtest_multitimeframe_scan.spec.ts`；后端 A0 基线/时序/共享执行/双周期/扫描契约/等价/报告 meta/真实数据测试（见设计页 §10） |
| 新增（A2b） | `backend/tests/application/test_shared_mechanism_boundary.py`：AST 断言 `BacktestEngine`/`BuiltinSignalRuntime` 不再定义换月/成交/复权/ATR/裁决/风险方法；`rg` 单一实现计数；变异探针（patch 共享实现 → 经典/内置同时变化，恢复 → 六域回基线） |
| 新增（A2c） | `test_pending_execution.py`（状态/截断视图/open 成交/换月/风控/幂等/无未来函数探针）、`test_pending_state_machine.py`（状态全集/单 pending/覆盖反向/审计）；`test_multiperiod_timing.py` 的 `signal<execution` 断言改为 pending 重确认用例 |
| 新增（A2c/A3） | `test_scan_slow_execution.py`（预检放行/前序数据覆盖/候选端到端/`pending_stats`）；`test_scan_slow_execution_real_data.py`（`backend/data/bars` 多品种多周期，缺失 BLOCKED） |
| 删除/迁移（A2c/A3） | 后端/前端所有“慢执行必须 422/非法”的断言与提示；`SCAN_EXECUTION_INTERVAL_INVALID` 仅保留缺失/非法周期用例 |
| A0 已落盘 | `backend/tests/support/backtest_equivalence_baseline.py`（原项目代号 `a0_baseline.py` 已按语义重命名）+ `backend/tests/application/test_equivalence_baseline.py` + `test_multiperiod_timing.py`；证据 `backend/data/acceptance/202612/batch3/a0/`（`env.txt` 内旧名是采集时快照，不回改） |

### 6.5 验收（A0 + E12-3-01～05，真双周期）

> **A0 已于 2026-12-03 PASS**，E12-3-01～05 可消费；A4 可按 E12-3-03 报告部分独立验收，
> 但不得据此判 R-11.9/批次 3 DONE。**（2026-12-04 全部消费完成，批次 3 DONE / PASS(SIM)，见 §6.8。）**

- **A0 对拍门（已 PASS）**：固定样本 8 例 + 真实 rb（2025-01-01～2025-11-30，**4 次真实换月**）；
  旧单周期内置回测/扫描的 PnL/权益/成交序列/换月/成本/信号逐项对拍；A0-E01～E10 全 PASS；
  证据 `backend/data/acceptance/202612/batch3/a0/`（`A0_REPORT.md` + `manifest.json` sha256）。
  `signal<execution` 在 A0 当时实测有成交回填/未来函数，是**基础版历史**；2026-12-04 方案 A 已裁决
  允许慢执行，由 A2c 以 pending/截断重确认实现，A3 不再 422。
- **A2b 去重门（A2 完成门，2026-12-03 新增）**：`test_shared_mechanism_boundary.py` 静态门禁 +
  变异探针；A2b 前后六域（metrics/equity/trades/roll/cost/signal+risk+bars）`diff == []`；
  真实 rb `1m/5m/15m/60m/day` 与 CODE/IR 回归不变；证据 `backend/data/acceptance/202612/batch3/a2b/`。
  未过不得把 A2 标 DONE，不得派发 A3。
- **A2c 慢执行门（增量，已 PASS）**：A2c-E01～E10 全 PASS + A2b `before.json` 六域零漂移（`diffs=0`）；
  无未来函数（`confirmation_input_ts <= decision_bar_ts`、成交价=execution open）、每键最多 1 pending、
  换月/风控优先级正确；真实离线 9/9（rb/TA/MA × 3 组合）；证据 `backend/data/acceptance/202612/batch3/a2c/`。
- **E12-3-01**：扫描多信号周期（多选）+ 单执行周期（单选）；请求含两字段、无 `interval`；
  结果行含两周期；非法/空选择不发请求；**慢执行提示可见且不阻断提交**。E2E。
- **E12-3-02**：候选线性执行、同一时刻一个候选、不并行持仓；候选/参数排序稳定；扫描无 DB/ownership 写；
  **`signal<execution` 合法且端到端成功，pending 唯一、成交价=execution open、无未来函数、失效/过期显式；
  `SCAN_EXECUTION_INTERVAL_INVALID` 仅用于缺失/非法周期**。
- **E12-3-03**：报告 meta 显示执行/信号/换月三态；内置推导、用户/IR 真实值；无未解释 `-`/`0`。
- **E12-3-04**：日期范围/品种分组/权限/成本回归；同输入重复执行结果一致（固定排序）。
- **E12-3-05**：`r0f` + 受影响 E2E + 真实历史数据（数据缺失 BLOCKED，不判代码失败）+ UI 0 P0/P1 +
  **A0-E01～E10、A2b-E01～E09、A2c-E01～E10 证据** + 证据落盘。**（2026-12-04 已完成：r0f 4102、
  真实离线 9/9、UI 两视图 0 P0/P1；见 §6.9。）**

### 6.6 停止条件

> **当前不是 BLOCKED；A0 已于 2026-12-03 PASS**；以下任一触发即停，回 architect/用户，
> **不得静默降级 B/C、不得先写适配器再补对拍**。

- A0 基线不可复现、真实数据无换月、任一不可接受漂移、价格锚不可实现、共享层必须复制核心 → 停，A1 不启动
  （历史分支；当前 A0 已 PASS，回放仍须零漂移）。
- A1 导致经典/CODE 任一结果漂移，或必须统一决策语义才能共用 → 停，保留 A0 基线重划。
- A2a 无法复现「信号=执行」等价、出现未来函数、需改经典主循环、试图在 A2a 支持慢执行 → 停；
  **慢执行由 A2c 增量承接，不在 A2a 回改**（基础版历史分支）。
- **A2b 六域任一差异、共享层循环依赖、CODE/IR 漂移、需统一 CODE 决策/锚/时点、仍存在重复核心
  定义、变异探针只影响一侧 → 停**；回滚本步，A2 不标完成、不派发 A3。A2a 的复制实现不得带病
  进入 A3。
- **A2c 无未来函数不成立、出现多 pending 排队、换月/风控被覆盖、pending 静默丢单、快执行漂移 → 停**；
  回滚本子批，不进入 A3 增量；不得把慢执行重新 422。
- A3 候选并发/顺序不稳定/结果不可复现/旧契约未删/数据覆盖未 fail-closed/**慢执行重新 422/慢执行出现
  未来函数** → 停。
- A4 需改引擎才能补报告字段，或三态无法区分 → 停，交 product/architect 定显示口径。
- A5 出现假控件、旧断言假绿、UI P0/P1、真实数据缺失当 PASS、**慢执行提示写成阻断错误** → 停，
  不带缺陷交付。
- R-11.9 未完成（A0-A3/A5 基础版 + A2c 慢执行增量未全过）时试图标 VD，或用 A4/R-11.12 替代 → 停，
  交 product 纠正。**（本批已全部通过，规则保留。）**

### 6.7 交付物

> **状态：批次 3 已交付（2026-12-04，基础版证据见 §6.8；增量 A2c/A3/A5 已完成，证据见 §6.9）。**

- A0（**已交付 2026-12-03**）：基线 golden/JSON、harness、A0 PASS 报告、commit/数据/成本/TZ hash、
  评审记录；证据 `backend/data/acceptance/202612/batch3/a0/`；支撑文件 `backtest_equivalence_baseline.py`。
- A1：共享执行/换月机制、经典/CODE 最小改造、A0 回放零漂移证据、六类换月测试；只抽机制，
  不统一决策/锚/时点。
- A2a：runtime Protocol、`BuiltinSignalRuntime`（语义版）、双周期时序/adj-raw/等价测试、CODE 回归；
  **A2a 不算 A2 完成**，复制实现须在 A2b 删除。
- A2b：共享内置语义模块、经典/内置去重、六域 before/after 零差异证据、单一实现静态门禁、
  变异探针测试、CODE/IR 回归；A2 在 A2b 通过后才算完成。
- **A2c（增量，已交付 2026-12-04）**：pending 状态机、截断历史视图、execution open 重确认、
  覆盖/反向/过期/换月/风控优先级、审计表、无未来函数探针、真实离线多品种 9/9 证据、A2b before 回放（diffs=0）。
- A3：新 `ScanRequest`/`scan_candidates`、旧契约删除、线性/覆盖/部分失败/复现测试；
  **增量：移除慢执行 422、前序数据覆盖、`pending_stats`、慢执行扫描测试**。
- A4：三路报告 meta/三态、前端 `reportMeta`、旧报告 fallback；R-11.12 可独立回写。
- A5：`features/backtest`、双周期表单/结果/失败列表、E2E、真实数据、UI 截图、`r0f`、证据落盘；
  **增量：慢执行提示、`pending_stats` 展示、E2E 慢执行断言**。
- 旧断言迁移清单、线性执行证据、A0/A2b/A2c 对拍证据、UI 签收；R-11.9 仅在 A0-A3/A5 基础版 +
  A2c 慢执行增量全过 + E12-3-01～05 全 PASS 后由 product 评估 VD。

### 6.8 完成记录与证据（DONE / PASS(SIM)，2026-12-04）

**结论**：A0/A1/A2a/A2b/A3/A4/A5 全部 PASS，E12-3-01～05 具备消费条件；批次 3 与 R-11.9
可进入 VD 评估，R-11.12 由 product 按自身证据独立回写。按 §0 固定口径记 **PASS(SIM)**
（隔离栈/SIM；无真实 CTP/实盘 T3，不宣称真实实盘验收）。未 commit。

| 证据项 | 结果 | 命令/来源 |
|---|---|---|
| 后端门禁 | **PASS，4080 passed** | `bash scripts/agent/test.sh r0f` |
| 前端类型检查 | **PASS，0 error** | `cd frontend && npx vue-tsc -b` |
| 前端全量单测 | **PASS，103 files / 1076 tests** | `cd frontend && npx vitest run` |
| 受影响 E2E | **PASS** | A5_REPORT 记录 18 passed（`backtest_multitimeframe_scan` 2 + `backtest` 2 + 权限/结算/成本/切换 14） |
| A2b 六域零漂移 | **PASS** | `backend/data/acceptance/202612/batch3/a2b/`：`before.json`、`after_s1..s4.json`、`after.json`、`after_pytest.json` |
| 静态门禁 / 变异探针 | **PASS** | `pytest tests/application/test_shared_mechanism_boundary.py -q`（AST + `rg`；双侧同变/恢复回基线） |
| 真实数据 | **PASS** | `a0/`（固定样本 8 例 + 真实 rb、4 次真实换月）、`a2/`、`a3/`、`a4/` |
| UI 复审 | **PASS，0 P0/P1** | `backend/data/acceptance/20261203/batch3-backtest/`（12 张截图 + `A5_REPORT.md`） |
| reviewer | **PASS（只审本批 diff）** | 已知证据边界见下 |

**A2b 去重边界与门禁**

- 共享层：A1 `trading/application/roll_execution.py`；A2b `trading/application/builtin_semantics.py`。
  经典 `BacktestEngine` 与 `BuiltinSignalRuntime` 改调共享层并删除复制定义，源码只保留一处。
- 门禁：AST 断言两类的复制方法集合为空 + `rg` 仅共享模块命中 + 六域 D1-D6 逐位零差异
  + 变异探针双侧同时生效；CODE/IR 不接入内置协调器（保留逐仓全平全开/事件价/事件时钟与 IR 自有语义）。
- **reviewer 存疑（已知证据边界，接受并记录）**：A2b 六域 `before → after` 由证据目录外部比对
  （`a2b/` 全量文件按 `diff_payload` 比较）；仓库内 `test_multiperiod_equivalence.py` 冻结的是
  `business_digest` 摘要（`six_domain_sha256`），**只能防回退，不能单独证明每次重构前后零漂移**。
  后续重跑须保留 before/after 全量文件，不得以摘要替代；若要求仓内自证零漂移，需另立可提交基线机制。

**契约口径（本批收口）**

- 新增并补入设计页 §5.3：`SCAN_SIGNAL_INTERVAL_INVALID` —— 信号周期不在允许集合/无法解析 → 422。
- `signal<execution`（历史 422 口径已被 A2c 覆盖）：基础版曾为 422 `SCAN_EXECUTION_INTERVAL_INVALID`
  fail-closed 且不实现 pending/排队/慢执行——仅作为基础版历史记录。**2026-12-04 方案 A 已实现**：
  A2c pending + execution open 截断重确认已上线，A3 已移除 422，`signal<execution` 现为合法组合。
- 旧 `interval`、旧响应形状、旧 `grid_scan`、旧前端控件/断言同批删除，无兼容层；候选线性、
  稳定排序、可复现，0 成功 422、部分失败 200 + `partial=true`。

**残余/非目标**

- **基础版残余（历史）**：慢执行 pending/排队、异步扫描/任务化、扫描结果持久化、用户策略/IR 规则扫描
  在基础版为非目标；**增量已实现受限慢执行 pending（A2c）**，异步/多 pending 排队/跨多根 TTL 仍非目标。
- 真实数据基础版以 rb 为主；增量扩展到 rb/TA/MA（2025-09 单月），更长区间/换月样本仍为残余边界（§6.9）。
- 信号周期按分钟升序规范化；如产品要求保留输入顺序，需同步修改设计页与 E12-3-02。
- `current.md`/`backlog.md`/`product.md` 状态回写由 product 负责，不阻塞批次 4。

**下一批交接（2026-12-04）**：下一批为**批次 4（保护单 R-08 + R-12 收口）**，可独立开会话执行；
输入=批次 1 产物 + 本计划 §7；输出=批次 4 交付物 + 证据。批次 4 不得承接 F-116/F-117
（已在批次 1 尾项闭环），也不得复用/扩改 R-09 dry-run validation 通道。

**证据路径（基础版）**：`backend/data/acceptance/202612/batch3/{a0,a1,a2,a2b,a3,a4}/`（gitignored）；
UI `backend/data/acceptance/20261203/batch3-backtest/`。

### 6.9 A2c 增量完成记录与证据（DONE / PASS(SIM)，2026-12-04）

**结论**：A2c 慢执行 pending/revalidation 已完成，A2c-E01～E10 全 PASS；A3 已移除
`signal<execution` 422 并接入慢执行；A5 已增加慢执行提示与 `pending_stats` 展示。批次 3 整体记
**DONE / PASS(SIM)**。**真实离线验收不是实盘、无 CTP**；无真实 CTP/实盘 T3，不宣称真实实盘验收。未 commit。

| 证据项 | 结果 | 来源 |
|---|---|---|
| A2c 定向 pytest | **PASS，150 passed** | `backend/data/acceptance/202612/batch3/a2c/pytest.log` |
| 快执行 A2b 零漂移 | **PASS，diffs=0** | `a2c/before_after_diff.txt` / `.json` |
| 真实离线多品种 | **PASS，9/9 组合，created_total=1704** | `a2c/summary.json`、`a2c/pending_audit.jsonl` |
| ruff / mypy | **PASS** | `a2c/ruff.log`、`a2c/mypy.log` |
| 后端门禁 | **PASS，r0f 4102 passed** | 增量完成后门禁 |
| 前端类型/全量单测 | **PASS，0 error + 103 files / 1083 tests** | `vue-tsc -b` / `vitest run` |
| UI 复审（两视图/pending） | **PASS，0 P0/P1，残余 P2** | `backend/data/acceptance/20261204/batch3-backtest/` |
| reviewer | **PASS（只审 A2c+A3 增量 diff，≤2 轮）** | 本批评审记录 |

**A5 前端两视图（2026-12-04 增量）**

- **扫描视图**：多信号周期 + 单执行周期；慢执行提示「会等下一根执行 bar 并按 open 重确认」
  可见且不阻断提交；预检缺数据提示；结果两周期 + `pending_stats` + 失败列表。
- **报告 meta 视图**：新报告执行/信号/换月三态；旧报告「不适用（历史任务未记录）」fallback；无未解释 `-`/`0`。
- **UI P2**：真实 Chromium 复审 0 P0/P1，**残余 P2 记 NEXT-BATCH，不阻断本批、不在本批顺手修**。

**真实离线数据**（rb/TA/MA，`a2c/summary.json`）

- 区间 `2025-09-01`～`2025-09-30`，数据根 `backend/data/bars`，**全程离线、不接 CTP/SimNow/网络、不是实盘**。
- `rb`/`TA`/`MA` × `1m→15m`/`5m→30m`/`15m→60m` = **9/9 成功**；`created_total=1704`；`blocked=[]`。
- 46 条抽样审计覆盖 7 类状态（FILLED/SUPERSEDED/INVALIDATED/RISK_REJECTED/CANCELLED_REVERSE/EXPIRED/REJECTED）；
  `confirmation_input_ts <= decision_bar_ts`、`fill_ts >= decision_bar_ts` 全通过。

**已知边界（不冒充、不判代码失败）**

1. **非实盘/无 CTP**：离线回测数据验收，按 PASS(SIM)。
2. **`CANCELLED_ROLL` 真实样本缺失**：`cancelled_roll=0`（区间内无可触发换月 pending），
   由固定样本 `test_roll_cancels_pending_before_confirmation` 覆盖，已在 `A2C_REPORT.md` 注明。
3. **A2b 零漂移外部证据**：`a2b/` 目录外部比对（`diff_payload`）；仓内 `test_multiperiod_equivalence.py`
   冻结 `business_digest` 摘要，只能防回退，不能单独证明每次重构前后零漂移（详见 §6.8）。
4. **真实数据范围**：仅 2025-09 单月；更长区间/更多品种换月 pending 取消待扩展。

**下一批**：仍为**批次 4（保护单 R-08 + R-12 收口）**，可独立开会话执行（只读 §1 + §7 + §4.9 交接）；
不需要借用 A2c/A3 文件/通道，不承接 F-116/F-117。`current.md`/`backlog.md`/`product.md` 的状态回写
由 product 负责，本计划不代改。

---

## 7. 批次 4：保护单 R-08 + R-12 收口

**目标**：策略侧可更新已有保护单；OCO 成组改价只走表单；K 线拖线只改单腿；保护单唯一入口保持工作台 Tab。

### 7.1 新增/修改/删除/重定向

| 类型 | 内容 |
|---|---|
| 新增 | SDK/策略侧更新保护单 API（声明式动作或服务接口）：仅更新**本实例创建**的 ARMED 腿；审计 + 风控；不新增用户管理页 |
| 修改 | 保护单服务/路由：策略维护单边界；OCO 组改价仍 `PATCH /oco/{group}`；单腿仍 `PATCH /{id}` |
| 修改 | 前端工作台保护单 Tab / `features/protection`：复核/完善 batch1 迁入的 OCO 组改价表单；K 线拖线单腿确认（保留品种详情拖线）；展示更新后读回值 |
| 删除 | 任何 K 线成组拖线/成组 PATCH 逻辑（若存在）；旧拖线成组断言；策略侧不可用的旧限制文案/死代码 |
| 重定向 | 无；不恢复 `/protective-orders` |

### 7.2 设计口径

- R-08 的手动更新止损/止盈已由保护单 Tab（批次 1）覆盖；本批补齐**策略侧同理**：
  策略代码可更新**自己实例**创建的已有保护单（触发价/数量）；只能 ARMED；越权/他人/非自身实例 →
  fail-closed 拒绝；写 `audit_log`；人工入口对策略维护单仍 409 `PROTECTIVE_STRATEGY_MANAGED`（权限边界不变）。
- 唯一入口口径：这里新增的是**程序入口**，不是用户管理页；用户管理仍只在工作台 Tab。
- R-12：OCO 成组改价**只**走表单 `PATCH /api/protective-orders/oco/{group}`（整组事务，任一失败整体回滚）；
  K 线拖线**只** `PATCH /api/protective-orders/{id}` 被拖单腿；**不新增 K 线成组拖线**；不因拖一条腿而改兄弟腿。
- 前端拖线位置：品种详情 K 线保留（单腿快捷编辑）；工作台抽屉只读展示保护线（不在抽屉新开拖线入口，见 §10）。
- 失败路径：更新失败保留旧值并提示“未生效”；OCO 组非 ARMED/策略维护 → 409 中文；
  拖线越界/取消回弹；账号切换关闭确认框并清空待确认价格。

### 7.3 旧测试迁移

| 旧测试/断言 | 处理 |
|---|---|
| `frontend/tests/e2e/protective_order_workflow.spec.ts` | OCO 组改价入口改为工作台 Tab；拖线单腿断言保留并强化“只 PATCH 单腿” |
| `frontend/tests/e2e/protective_trigger_source.spec.ts` | 工作台 Tab 触发来源断言（批次 1 已迁，本批补触发/更新联动） |
| 后端保护单服务测试 | 新增 SDK 更新自身单/越权/他人/非 ARMED/策略单边界；OCO 组事务回滚；单腿 PATCH 次数断言 |
| 新增 | 策略更新保护单后端测试 + 语义命名 E2E；无成组拖线断言 |

### 7.4 验收（T1/T2/E2E/T3）

- **E12-4-01**：策略侧更新自身 ARMED 保护单成功并审计；更新他人/非自身实例/非 ARMED → 拒绝；
  人工入口对策略单仍 409。后端测试 + E2E。
- **E12-4-02**：OCO 组改价只发一次 `PATCH /oco/{group}`；整组事务失败回滚、旧值保留；表单展示读回值。E2E。
- **E12-4-03**：K 线拖线只发 `PATCH /{id}` 单腿；兄弟腿不变；无成组拖线/成组 PATCH；策略单只读。E2E + 网络断言。
- **E12-4-04**：保护单唯一入口仍是工作台 Tab；`/protective-orders` 404；无第二管理页/隐藏入口。命令 + E2E。
- **E12-4-05 T3/PASS(SIM)**：策略更新保护单、拖线单腿、OCO 组改价在 SIM/隔离栈通过；
  真实 CTP 非必需（按用户 PASS(SIM) 口径；如可测真实触发则补证据）。
- **E12-4-06 门禁**：`bash scripts/agent/test.sh r0f`；受影响 E2E；证据落盘。

### 7.5 停止条件

- 策略侧更新保护单需要改变 ownership/执行链路核心 → 停，回 architect。
- 无法保证“只改单腿”或出现成组副作用 → 停，不带缺陷交付。
- 唯一入口边界被破坏（新增管理页/恢复旧路由）→ 停，回用户裁决。

### 7.6 交付物

- SDK/服务/前端改动与测试；单腿/组改价网络断言；PASS(SIM) 证据；ui 签收。
- 状态回写建议：R-08 以“策略侧更新自身 ARMED 保护单”后端/E2E 证据为升 VD 条件；
  R-12 以“OCO 成组表单改价 + K 线单腿拖线”页面级真实浏览器 E2E 为升 VD 条件；
  product 未拿到证据前保持 `PARTIAL`，不得用单测冒充。

### 7.7 完成记录与证据（DONE / PASS(SIM)，2026-12-05）

> 只改文档；本批实现/测试不在文档回写内。E12-4-01～06 全部 PASS；E12-4-05 为 **真实测试 PG 集成 + 真实浏览器 E2E（mock API）**，**非真实 T3/CTP**。

| 项 | 内容 |
|---|---|
| 交付 | **R-08**：SDK v2 `ctx.update_protective` 声明动作 → 父进程注入 `spec.instance_id/account_id` → 专用 `update_strategy_protective_order` 只更新本实例 ARMED 单（定位唯一、数量 ≤ 父单剩余、审计 `protective.update(source=strategy)`、同值幂等、失败 `RiskEvent`/`INTENT_REJECTED` 不中断 bar、不同步 CTP）；**删除 `allow_strategy_managed` 旁路**（人工 API 对策略单仍 409）。**R-12**：OCO 成组改价只走 `PATCH /oco/{group}`、K 线拖线只 `PATCH /{id}` 单腿（兄弟腿不变、无成组拖线、抽屉零 PATCH、`/protective-orders` 404）；补 mock `protectivePatchCalls/ocoPatchCalls` 计数/目标 id 网络断言。**dry-run 缺陷当日闭环**：`_DryRunCodeRuntime._handle_protective_updates` no-op，含 `ctx.update_protective` 的保存/启动 dry-run 零副作用通过。 |
| 证据 | `r0f` **4274 passed / 0 failed / 0 error（445s）**；B4 后端定向 **192 passed**；`vue-tsc` 0 error；受影响 E2E **31 passed**（`protective_order_workflow` 16 + `trading_desk_kline_drawer` 5 + `trading_desk_protective` 7 + `trading_desk` 3）；E12-4-05 真实测试 PG 集成用例 `test_worker_update_persists_real_pg_and_manual_patch_is_409` **1 passed**。证据目录 `backend/data/acceptance/202612/batch4/`、`20261205/e12-4-05-strategy-protective-sim/`。 |
| 判定 | E12-4-01/02/03/04/05/06 **PASS**；R-08/R-12 → **`VERIFIED_DONE`（PASS(SIM)）**。**不宣称真实 T3**：唯一外部替身为 CTP 持仓快照 + 前端 mock API；真实柜台触发/成交联动/断线未做（用户 PASS(SIM) 口径，登记 `backlog.md §1.4 T3-PROTECTIVE`）。 |
| 残余 | 真实 CTP T3 未做（非阻塞）；`roll.normalize_contracts` 语义与 `abs(gap)`/窗口事件测试口径改动建议 reviewer 二审（批次 5 已复核通过）。**未 commit。** |

---



## 8. 批次 5：F-80-C 豁免 + 收口清理

**目标**：登记 F-80-C EXEMPT；清理全部旧实现/旧测试/隐藏入口；完成最终门禁与文档沉淀。

### 8.1 新增/修改/删除/重定向

| 类型 | 内容 |
|---|---|
| 修改 | `current.md`/`backlog.md`/`product.md`：核对 F-80-C 已由 product 于 2026-12-01 标 EXEMPT（原因/证据/复核条件）；R-26/R-01/03/09/11.9/11.12/R-08/R-12 按本计划验收结果回写状态与证据 |
| 修改 | `docs/agents/architecture.md`：回写本计划中固化的最终边界/例外 |
| 删除 | 旧 `/protective-orders` 残留（若前批遗漏）、旧组件/旧 store 字段/旧 API 调用、旧测试、旧文档入口引用 |
| 删除 | 本执行计划（全部闭环后，由 product 沉淀后删除；git 历史保留）。**2026-12-05：待用户提交后由 product 执行；当前未删（未提交，删除会丢历史）** |
| 重定向 | 无 |

### 8.2 旧测试迁移（收口）

- 逐批核对 §4.4/§5.3/§6.3/§7.3 的迁移表是否全部完成；未迁移的旧 spec 必须删除，并在回报中写原因。
- 新增/迁移后的 spec 必须被 E2E 全量或对应批次门禁实际执行（不得只存在文件不跑）。
- 旧页导航/组件测试必须为 0；API mock 字符串可保留。

### 8.3 收口检查

- 前端：`rg "/protective-orders|ProtectiveOrdersView|OpenOrdersCard" frontend/src frontend/tests`（API BASE 除外）为 0；
  路由表无旧页；侧栏/TITLES 无旧入口；无隐藏菜单/别名/重定向。
- 后端：`ruff check` + `mypy`；旧 DTO/路由/服务无未引用（vulture 若可用）；无新增跨模块内部 import。
- 前端：`vue-tsc -b`；feature 跨目录 import 仅经 `index.ts`；shared 不 import feature。
- 文档：所有验收标准有证据；旧基线（dashboard/protective-orders/ui.md）已更新；无“待验证”悬空。
- F-80-C：EXEMPT 记录完整（用户决定 + 已有 PASS(SIM) 证据 + 不要求真实 T3），不再安排 UI 真实验收。

### 8.4 验收（T2/T3）

- **E12-5-01**：F-80-C 在 `current.md`/`backlog.md` 为 EXEMPT，原因/证据/复核条件完整；无待办真实 T3。
- **E12-5-02**：旧入口/旧实现 grep 为 0；路由/侧栏/TITLES/测试 mock/文档引用无残留。
- **E12-5-03**：架构检查：domain 无 infrastructure/application/processes import；模块间无内部 import；
  前端 feature 出口规则通过（命令 + reviewer）。
- **E12-5-04**：`bash scripts/agent/test.sh r0`（发布前一次，含迁移测试）；如需单独验证迁移再用
  `test.sh mig`，不重复跑；`bash scripts/test/run_e2e.sh` 全量隔离 E2E；`npx vue-tsc -b`；
  0 failed/0 error（skip 列明原因）。
- **E12-5-05**：product 沉淀永久教训并删除本文件；`git log` 保留历史；架构地图与角色卡已回写。

### 8.5 停止条件

- 任一旧入口/旧测试残留无法在 2 轮清理 → 停，列清单，不带残留宣告收口。
- 全量门禁出现 P0 回归 → 停，回对应批次修复；不得在收尾批“顺手改业务”。
- F-80-C 状态与用户决定冲突 → 停，交用户/product 裁决。

### 8.6 交付物

- 清理 diff；最终门禁证据；文档回写；计划删除记录（git 历史）。

### 8.7 完成记录与证据（DONE / PASS(SIM)，2026-12-05）

> 只读验收 + 文档回写；未改业务代码。E12-5-01～04 全部 PASS；E12-5-05 永久教训沉淀已做，**删除计划/设计页按用户指示待提交后执行**（本批不删，避免未提交丢历史）。

| 编号 | 判定 | 证据 |
|---|---|---|
| E12-5-01 | ✅ PASS | F-80-C 在 `current.md §8.4` + `backlog.md §1.4` 为 EXEMPT，原因/决定人/证据边界/复核条件完整；§0.3 EXEMPT=1 |
| E12-5-02 | ✅ PASS | 旧 `/protective-orders`/`ProtectiveOrdersView`/`OpenOrdersCard` 在 src/tests 为 0（API BASE/注释/mock 除外）；`router.ts` 无旧路由/隐藏入口；后端无旧引用（`static-collection-final.txt`） |
| E12-5-03 | ✅ PASS | domain 无 import application/infrastructure/processes；`ruff --select F401,F811,F841,F821` All passed；前端 feature 仅经出口、shared 不依赖 feature；`vue-tsc` 0 |
| E12-5-04 | ✅ PASS | `r0` **4388 passed / 0 failed / 0 error（1019s，含迁移）**；全量隔离 E2E **228 passed / 0 failed / 3 skipped（9.8m）**；`vue-tsc` 0 |
| E12-5-05 | ⏳ 待提交后执行 | 永久教训已沉淀 `backend.md`（SDK 周期口径/保护单更新边界/dry-run 零副作用）与 `test.md`（全量 E2E 门禁/复用口径），`current.md`/`backlog.md`/`product.md` 已回写；**删除本执行计划与批次 4/5 设计页：按用户指示本批不删（未提交，删除会丢历史），待提交后由 product 执行；`git log` 保留历史** |

- 证据：`backend/data/acceptance/202612/batch5/`（`SUMMARY.md`、`r0-final.log`、`e2e-full-final.log`、`vue-tsc-final.log`、`static-collection-final.txt`）。
- 残余：真实 CTP T3 未做（非本批要求，F-80-C 已 EXEMPT）；vulture 不可用、以 ruff F 类替代；E2E 为隔离栈（mock API/真实后端混合），非真实 T3。**未 commit。**

---



## 9. 非目标

- 不做后端一次性目录大重构/微服务拆分/新消息中间件。
- 不改变交易状态机、资金/持仓口径、ownership 语义、多账号 active/retained 规则（R-11.9 只守住，不改）。
- 不恢复 `/protective-orders`、不新增第二保护单管理页、不新增 K 线成组拖线。
- 不要求 F-80-C 真实 CTP 无行情 UI 验收（EXEMPT）。
- 不在本计划中实现跨品种套利、策略多文件/依赖管理、新的行情源。
- 不顺手修与各批无关的 P2/UI 债；发现问题记 `NEXT-BATCH`。
- 不 commit/push（除非用户另行明确授权）。

## 10. 待确认问题（附推荐默认）

| # | 问题 | 推荐默认 |
|---|---|---|
| 1 | 工作台路由：`/dashboard` 就地升级，还是新增 `/trading`？ | **已确认（2026-12-01，方案 A）**：`/dashboard` 就地升级；不新增 `/trading`；不做旧路由重定向；历史 `/trading` 兼容行同批删除 |
| 2 | “委托”Tab 范围：全部订单（含活动）只读，还是仅终态订单？ | **全部订单只读**；挂单 Tab 单独可写；允许同单两处出现 |
| 3 | 成交时间范围默认值：今日 / 近 7 天 / 全部？ | **今日（CST 自然日）**，快捷“今日/近7天/近30天/自定义” |
| 4 | 持仓行右侧详情图标：与行点击同义跳品种，还是打开 K 线抽屉/详情？ | **按 product 已落盘口径：持仓行点击/图标跳 `/market/:symbol`**；K 线抽屉只由成交行触发；若要持仓详情抽屉需另立需求 |
| 5 | 工作台 K 线抽屉是否展示/可拖保护线？ | **只读展示保护线**；拖线保留在品种详情，不在抽屉新增拖线入口 |
| 6 | 同 bar 聚合是否跨合约？ | **按 `(contract, bar_ts)` 分组，不跨合约**；换月日不同合约分开标记 |
| 7 | 保护单 Tab 是否允许新建？ | **允许**（唯一管理入口应含新建），复用 `ProtectiveOrderModal` |
| 8 | R-26 是否要求真实 CTP T3？ | **已确认：不要求**：查询/展示类，隔离栈 E2E + PASS(SIM) 即可；真实链路按需另记 |
| 9 | 分页默认页大小 | **20**；可选 20/50/100；后端上限沿用 500 兼容 |
| 10 | F-80-C 的 EXEMPT 由谁改文档？ | **product** 改 `current.md`/`backlog.md`/`product.md`；architect 只登记口径 |
| 11 | 工作台 K 线抽屉默认周期？ | **已确认（2026-12-02，用户）：默认 60m**；可切 1m/3m/5m/15m/30m/60m/day；重新打开/切成交回到 60m **〔尾项更新 2026-12-02：改为详情↔抽屉共享、默认 `day`、含 `4h`、不重置；见 §4.10。原文保留为历史〕** |
| 12 | R-11.9 是否接受只展示/降级？ | **已确认（2026-12-03，用户）：不接受**；路径 A 真双周期，执行周期真实参与成交；A0 对拍门已 PASS（2026-12-03），A1 放行门=A0 基线零漂移，不降级 |
| 13 | 扫描执行周期允许集合/与信号周期关系 | **与信号周期同集合**（默认 `{1m,3m,5m,15m,30m,60m,4h,day}`，以实际数据为准）。**历史口径**：A0 曾实测 `signal<execution` 有成交回填/未来函数，基础版 A3 曾一律 422 `SCAN_EXECUTION_INTERVAL_INVALID`——**该口径已被 2026-12-04 方案 A/A2c 覆盖**；现 `signal<execution` 合法，由 pending + execution open 截断重确认实现（§6.9）。 |

> 已确认项（含 #1/#8/#12 与 R-09 dry-run 口径）不再重议；仅剩真正未确认项才在批次 0 停下等裁决，
> 不得在实现中自行选择并事后补文档。R-09 已确认：完整方向 dry-run、分层验收、PASS(SIM)、无真实 T3。

## 11. 残余风险

1. **R-26 分页契约面广**：持仓/订单/成交/保护单四个查询同时加 `page/total`，旧调用点（HomeView/组件/测试）
   多，易遗漏；缓解：先加字段保持兼容，旧页同批删除，`rg` 门禁。
2. **K 线抽屉生命周期**：`KLineChart` 依赖真实布局/ResizeObserver/rAF；抽屉隐藏/重开/切 Tab 可能重复初始化或
   定位失败；缓解：抽屉关闭即销毁、打开按 focus 等待布局、E2E 覆盖关闭保留状态。
3. **同 bar 聚合与 R-06 标记语义冲突**：R-06 备注“配对聚合非目标”；本计划只改工作台抽屉，SymbolView 不变；
   若用户要求统一，需另立需求（避免回归）。
4. **保护单迁入 Tab 功能多**：统计/筛选/OCO/策略只读/换月/触发来源易漏；缓解：对照旧基线逐项验收 + UI 签收。
5. **旧测试迁移假绿**：大量 E2E 依赖 `/protective-orders` 导航，简单删除会掩盖失败；缓解：逐项迁移表 +
   `rg` 检查 + reviewer 只审迁移 diff。
6. **R-08 策略侧更新边界**：SDK 新能力可能被滥用更新他人/人工单；缓解：只允许自身实例 ARMED、审计、
   负路径测试；人工入口只读不变。
7. **R-11.9 真双周期对拍/共享层/时序**：A0 已于 2026-12-03 PASS（固定样本 + 真实 rb、4 次换月，
   零不可接受漂移），剩余最大风险是 A1 抽过头改变经典/CODE 结果、A2 时序/adj-raw 漂移；
   缓解：A1 只抽机制不统一决策/锚/时点、A2 用 Protocol + 等价/手写样本、A1/A2 每批回放
   A0 基线且**零漂移**；无法保证即停回 architect，不降级 B/C。
   **（2026-12-04 已闭环：A1/A2a/A2b 均零漂移，A2b 去重门通过；A2c 慢执行已完成，见 §6.9。）**
   历史：`signal<execution` 曾有成交回填/未来函数（A0 实测），基础版 A3 曾 422 fail-closed；
   **该口径已被方案 A/A2c 覆盖**，现由 pending + execution open 截断重确认实现。另有候选线性扫描变慢；
   缓解：固定排序/去重、上限、可复现测试；若需并行另立需求。
8. **R-09 dry-run 完整方向的环境/代表性风险**：真实 bwrap 在 CI/容器可能不可用；多品种/多周期样例
   + fake broker 只能证明“可加载/可运行/意图合法/基本风控”，**不等价真实实盘**；缓解：分层验收
   （最小启动层 + 短样例模拟层），bwrap 不可用记 BLOCKED 且不降级父进程执行；验收口径固定 PASS(SIM)，
   不宣称真实 CTP/实盘 T3，样例数据/周期组合在证据中列明。
9. **文档状态滞后**：`current.md`/`backlog.md`/`product.md` 已由 product 于 2026-12-01 登记 R-26/F-80-C，
   但批次实现后的状态/证据回写仍可能滞后；批次 0 只核对一致性，后续每批由 product 回写；缓解：每批完成条件含文档回写。
10. **架构目录渐进迁移**：旧大包与前端扁结构仍在；新代码若继续堆旧路径会加深债务；缓解：
    reviewer 检查新增 import，触碰即迁。
11. **R-09 dry-run 触发保存/启动门禁的体验/性能风险**：每次保存/启动跑 bwrap + 短模拟可能变慢或
    误伤合法代码；缓解：静态层快速失败、样例短模拟有明确 bar/品种/周期上限、错误可读；dry-run 失败
    fail-closed 但不得阻塞编辑器只读预览/历史版本浏览。

## 12. 生命周期

- 本文件是 2026-12 项目期执行文档；批次边界更新只允许“删/改未开始批次”，已开始批次不扩范围。
- 全部批次闭环后：product 把永久教训写回 `docs/agents/{architecture,frontend,backend,test,ui}.md`，
  更新 `current.md`/`product.md`，然后删除本文件；git 历史保留。
