# 12 场景复验加速批次矩阵

> 状态：active（2026-11-09 起）；**需求口径以 `requirements/current.md`（`v2 FROZEN 2026-11-14`）为准**，
> 本文 §8/§9/§10 的契约/进度属历史设计记录；品种分组与默认选择已被 R-20/R-21 冻结口径覆盖（见 current.md §7.1）。
> 目标：用最短路径达到「12 场景可一次性复验」，不降低验收门禁。
> 决策来源：用户 2026-11-09 确认 **R-10 策略级保证金风控纳入本轮**。
> 维护：主控维护批次与门禁；product 维护场景验收标准与进度；architect 维护契约/设计页。
> 上游真相：`baseline-findings.md §0`（active 状态）、`inventory.md §一/§六/§八`（场景与设计）、`backlog.md §1`（待补测/阻塞）。

## 0. 当前起点

- 交易主链路 P0/P1 大部分闭环：F-01/F-82/F-87/F-88/F-89/F-90～F-96/F-104～F-108/F-113/F-114(链路)/F-115 已 PASS 或 BLOCKED(外部)。
- B-011 方案 B 已 PASS；B-016 实际切换已 PASS；B-001/B-014 已 PASS。
- B-012 补测结果：
  - tick 6s 内到达 PASS（174ms）；
  - 无前缀频道 PASS；
  - **信号前端 FAIL**：`trading.startStream()` 无调用点，`signal.outcome` 未接线；
  - 成交/订单事件 BLOCKED（当前无交易事件）。
  - 结论：B-012 不关闭；信号缺口归入批次 A 接线，S-07 只做消费/详情 UI；不另开 F 编号。批次 A 后 B-012 记为 `tick/信号 PASS + 成交/订单 BLOCKED(无真实事件)`，不伪判 PASS。
- 12 场景设计已于 2026-11-07 通过，但**尚未完成一轮完整复验**；批次 B/C/D 的页面与交互实现是主要缺口。

## 1. 范围与非目标

**本轮范围**

- 12 场景的用户可见需求（S-01～S-12）。
- 阻塞场景复验的 P0/P1：F-11、F-65、F-02、F-83、F-102 等。
- **R-10 策略级保证金风控**（用户明确纳入）。
- B-012 的信号接线与场景实时链路。

**非目标 / 后置**

- 不影响 12 场景的 P2、工程治理 G-01/G-03、云端 F-100/F-103。
- B-007 券商专有结算单、B-008 云环境、B-005 综合 soak（冻结后并行）。
- 新功能/新页面；本轮只做已冻结设计与明确缺陷。
- R-10 不做组合级风险预算；只做策略级单品种/总持仓保证金占比上限。

## 2. 批次总表

| 批次 | 时间 | 目标 | 主责 | 退出条件 |
|---|---|---|---|---|
| B0 收口 | D0（0.5d） | 账本同步、范围冻结、契约/R-10 设计启动、12 场景 E2E 骨架 | product/architect/test | B-012/B-015 状态同步；范围清单冻结；设计与 E2E 骨架开工 |
| B1 契约 | D1 | 共享 API 契约 + R-10 风控设计 + UI 组件清单 | architect/ui/product | 契约评审通过；R-10 不变量/失败路径/验收矩阵冻结；无阻塞待确认 |
| A 基础包 | D2–D4 | S-01/S-02/S-11/S-12 + B-012 信号接线 | backend/frontend | vue-tsc + 4 场景 E2E + 信号 6s 断言；F-11 越权测试 PASS；reviewer 通过 |
| B 交易包 | D5–D7 | S-03/S-04/S-05/S-06/S-07 | backend/frontend | 5 场景 E2E；交易高风险 reviewer 通过；真实链路 BLOCKED 有记录 |
| C1 回测/结算 | D8–D9 | S-09/S-10 | backend/frontend | 2 场景 E2E；报告/指标/上传验收通过 |
| C2 策略/风控 | D10–D11 | S-08 + R-10 | architect/backend/frontend | 策略场景 E2E + R-10 阈值/失败路径/审计测试；高风险 reviewer 通过 |
| D 冻结复验 | D12 | 全量门禁 + 12 场景复验 | test/ops/reviewer | R0/R1b 各一次；12 场景 E2E 全绿或 BLOCKED 有批准；用户复验 |

> 预计 11–12 个工作日（不含外部交易窗口等待）。若并行两条前端 lane，最多压缩 1–2 天，但第一轮不建议。

## 3. 场景与批次映射

| 场景 | 批次 | 关键交付 | 外部依赖 |
|---|---|---|---|
| S-01 登录/切换账号 | A | 身份展示、SSE 实时、成交动态、账号切换一致性 | 无（真实成交可 BLOCKED） |
| S-02 行情/五档/K 线 | A | tick、五档、最高最低、亮色主题、F-72 夜盘分时 | 真实夜盘 tick 可复用 |
| S-03 开仓 | B | 确认框、数量快捷、失败提示 | B-002/B-006 真实下单 |
| S-04 平仓 | B | 平多/平空、按实际持仓合约、确认；平仓只在详情页（总览无行内）（后续三键收口，见 `market-symbol.md`） | B-002/B-006 真实平仓 |
| S-05 保护单 | B | OCO 成组、K 线拖线、合约级行情 | 真实触发 BLOCKED |
| S-06 更新止损 | B | 删除移动止损、更新止损价 | 真实触发 BLOCKED |
| S-07 成交详情/买卖点 | B | 成交详情、K 线标记、R-15 动态（消费 A 已接线的信号） | 真实成交可 BLOCKED |
| S-08 策略编辑/版本/启停 | C2 | 编辑器、版本切换/回滚/删除、启停、R-10 | 沙箱运行态 |
| S-09 回测 | C1 | 分组品种、表单参数、列表/详情、买卖点、弹窗宽度 | 无 |
| S-10 结算 | C1 | 文件上传、权益曲线、后端指标、日期范围 | B-007 专有格式 BLOCKED |
| S-11 用户/权限/配额 | A | 名称展示、owner_id、SSE 隔离、F-11 | 无 |
| S-12 404/错误/恢复 | A | 404、错误文案、自动消失、取消/刷新 | 无 |

## 4. R-10 策略级保证金风控

### 4.1 排期

- B1：architect 完成风控设计页；不写实现。
- C2：backend 风控守卫 + API/配置；frontend 策略详情字段与校验；与 S-08 同批复验。
- 预算：+1–2 个工作日；高风险，独立 reviewer。

### 4.2 设计必须回答

1. 配置归属：策略版本参数、实例配置还是独立风控配置；与版本切换/实例启动的绑定关系。
2. 两个上限的语义：单品种保证金占比、总持仓保证金占比；分母（权益/可用资金/组合权益）与四舍五入口径。
3. 保证金来源：柜台持仓快照、合约乘数/保证金率、最新价；快照缺失/过期时 fail-closed 还是显式拒绝。
4. 计算范围：现有持仓 + 本次委托 + 在途 PENDING；是否包含保护单/平仓单；多空净额还是双边占用。
5. 拒绝路径：手工单与策略单是否共用同一守卫；拒绝时写 `risk_events`/`audit_log` 的规则与错误码。
6. 无数据/无保证金率/无行情时不得静默放行；不得用前端估算替代后端。
7. UI：字段位置、范围/步长、默认值、超限提示；与策略启停/版本切换的交互。

### 4.3 验收关注点

- 单品种占比恰好等于上限可通过，超过 1 个最小单位被拒绝；
- 多品种合计超总上限被拒绝；
- 快照/行情/保证金率缺失或过期时 fail-closed，有明确错误与审计；
- 未超限订单不被误拒（阈值边界双向测试）；
- 策略单与手工单路径一致（若设计定义为共用）；
- S-08 E2E：配置保存、读取、超限提示、启停后配置仍生效。

## 5. 质量门禁（不降标准）

- 每批实现者只跑 T0 + 受影响 T1a；test 每批跑场景 E2E；全量 R0 只在 D12 跑一次。
- 高风险必须独立 reviewer：批次 A 的 F-11；批次 B 的交易/保护单；批次 C2 的 R-10/策略版本。
- 外部不可得（B-002/B-006/B-007/B-008、真实触发）记 BLOCKED，不判代码失败；BLOCKED 不得伪装成 PASS。
- 每批最多 2 轮修复；第 2 轮后只修 P0。范围失控则拆场景，不延长批次硬改。
- 12 场景复验以用户场景 E2E 为准，不以“代码已提交”代替。
- 复用已有证据（B-011/B-016、F-78 tick、数据管道），不重复跑已通过项。
- **E2E 环境隔离（2026-11-19 登记，当日 DONE）**：原 E2E 直连生产库/生产服务会写生产库并触发 CTP 重连、产生 `4097`/`ready_timeout` 噪声，现 `scripts/test/run_e2e.sh` 已改用 `profile=e2e` 隔离栈（`autotrade_test` 库 + `autotrade_e2e` Redis 前缀 + `api_dashboard_e2e`/`frontend_e2e`/`api_e2e`，**不映射宿主端口**，不启动交易网关，生产服务/前缀不参与）；脚本强制精确库名/前缀、退出清理临时数据与账号。**验证：`app.spec + market_responsive` 14 passed，生产容器未动**。E2E 不覆盖真实 `trade_gateway`/CTP 链路。账本 `backlog.md G-05 DONE`。

## 6. 立即执行（B0）

1. 同步 backlog：B-012 改 `DOING(PARTIAL)` 并记录信号 FAIL；B-015 按 baseline 改 DONE；R-10 标注本期纳入 C2。
2. product：冻结 12 场景范围、默认交互细节；更新 S-08 批次指向 C2。
3. architect：启动共享契约 + R-10 设计页。
4. test：建立 12 场景 E2E 骨架，先把 B-012 的 tick/信号断言落成可复用 spec。
5. 明日后台探针照常跑 B-002/B-006/B-013，结果直接回填批次 B/C2，不等待。

## 7. B0 范围冻结

> 冻结日期 2026-11-09。覆盖 S-01～S-12，本轮 = 批次 A/B/C1/C2 内的用户可见需求，不含新功能/新页面。
> 判定口径：场景 PASS 以 E2E/命令证据为准，不以「代码已提交」代替；外部条件不可得记 BLOCKED，不判代码失败，BLOCKED 不得写成 PASS。
> 表内「可改」= 无设计冲突时按此执行的默认取舍；architect/ui 有更强依据可改，但须回写本节。

### 7.1 默认取舍（已定，可改）

| 项 | 默认 | 说明 |
|---|---|---|
| S-04 默认平仓手数 | **1 手** | 可改；不影响可平量上限校验 |
| S-04 默认价格类型 | **沿用当前页面已选价格类型；首次进入默认市价** | 可改；本轮不新增价格类型 |
| S-01 当前挂单 `open` 过滤 | **后端查询参数过滤** | 可改；前端不自行拉全量再过滤 |
| S-12 提交类提示消失 | **5s 自动消失** | 可改（设计允许 5–8s） |
| S-12 阻断类提示 | **持久、可手动关闭** | 可改 |
| R-10 缺失/过期数据 | **fail-closed 拒绝并写审计** | architect B1 可细化错误码/触发条件，但不得改为静默放行 |

### 7.2 12 场景验收表

| 场景 | 本轮必须实现项 | 明确后置项 | 外部 BLOCKED 条件 | 通过判定 |
|---|---|---|---|---|
| **S-01** 登录/切换账号 | 身份展示（用户只显示 `username`，交易账号只显示 `name`，禁 `#ID`/资金账号/前置）；切换账号后资金/持仓/行情/挂单跟随；SSE 实时（tick ≤6s）；**成交动态**只含成交、状态中文、可点详情（R-15）；当前挂单卡（R-19）撤单/改价/改量，`open` 由后端查询过滤 | 开平配对聚合视图；动态历史分页；改价/改量失败补偿文案细化 | 真实成交/订单事件（无真实事件时用注入 fixture 验 UI，真实事件记 BLOCKED） | `vue-tsc` + E2E 断言身份字段不出现、切换后数据变更、SSE 6s 内、动态不含挂单/撤单；后端 pytest 覆盖 `GET /orders?open`。**B-012 信号前端缺口归 S-07/R-15，不新开 F** |
| **S-02** 行情/五档/K 线 | tick、五档价格/涨幅对齐、最高最低有值、价格与涨幅留空格、亮色主题刻度/网格、夜盘分时左侧（F-72） | 行情源架构改造（F-80）已提交 `4dfdb60`（见 `inventory.md §8.8/§8.9`），不改变 S-02 本轮验收判据 | 夜盘跨日真实 tick（时窗不可得时 BLOCKED） | E2E + 截图；夜盘项在真实时窗复测或记 BLOCKED |
| **S-03** 开仓 | 确认框 teleport+居中、首屏可见（F-65）；数量 `−10/−5/+5/+10` 且整数（R-07）；失败提示友好并给下一步（配合 S-12）；提交中禁重复 | 数量模板/记忆；算法单 | 真实下单 B-002（撮合不活跃）/B-006（时段） | E2E 断言 1280×720 视口内确认框完整可见、数量越界/非法被拦截；提交至报单前链路；真实成交 BLOCKED |
| **S-04** 平仓 | 平多/平空双入口（历史需求；后续三键收口，见 `market-symbol.md`）；平仓按**实际持仓合约**（`heldContractsOf`/`closeContracts`，多合约可显式选择、确认时固定），开仓仍按行情合约；**不显示可平量数字**（F-10 用户口径）；数量快捷且整数；确认框居中（F-65）；总览持仓只读、无行内平仓，平仓只在详情页；F-01 回归；**默认 1 手（可改）**、**价格类型沿用页面当前选择，首次市价（可改）** | 整行默认数量；对价/可挂价等新价格类型（现无则不新增）；总览行内平仓已定移除（2026-11-12） | 真实平仓 B-002/B-006 | 后端 pytest（F-01）+ E2E（平空可用、平仓合约正确/多合约选择、不显示可平量、确认框在视口内）；真实平仓 BLOCKED 有记录 |
| **S-05** 保护单 | 不显示账号名、每行一字段、合约下拉；OCO 成组且可更新止损/止盈价；K 线拖线+二次确认+按 tick 精度；无持仓禁建；入口在品种详情页工具栏；F-83 合约级行情用于触发/平仓 | 条件单/算法单 | 真实触发（时段/撮合） | 创建/OCO 组更新/撤销 E2E + 后端 pytest；真实触发 BLOCKED |
| **S-06** 更新止损价 | 删除移动止损入口/参数；「更新止损价」二次确认后 `PATCH trigger_price`；成功即时更新，失败保留旧值并提示；旧数据兼容不报错 | 策略生成保护单是否只读见 7.3 | 真实触发 | E2E 更新生效/失败保留旧值；`grep` 无移动止损入口；真实触发 BLOCKED |
| **S-07** 成交详情/K 线买卖点 | 成交详情弹窗字段齐全（品种/方向/开平/时间/价/手数/订单号/手续费/盈亏，缺失“未知”）；K 线买卖点买红卖绿平灰文字白、平多平空区分、hover 摘要、点击打开同一详情、按当前周期定位；**消费 A 批次已接线的信号（B-012 信号缺口归本场景/R-15）** | 开平一对一配对；按品种聚合视图；详情字段/订单号是否本期新增见 7.3 | 真实成交事件（注入 fixture 验 UI，真实事件 BLOCKED） | E2E 点击动态/K 线标记打开同一详情；后端详情接口 pytest；信号接线后信号到 UI ≤6s 断言（复用 B-012 spec）；真实成交 BLOCKED |
| **S-08** 策略编辑/版本/启停 + R-10 | 列表/详情分离；单文件代码编辑器+编译/运行检查；版本查看/切换/删除（运行中禁）；列表启停；schema 参数表单；**R-10 单品种/总持仓保证金占比上限**（阈值边界、超限拒绝、缺失数据 fail-closed、审计、策略/手工单路径按 B1 定义一致）；**R-10 设计由 architect B1 定，实现阶段不得自行发明模型/字段/分母** | 多文件/依赖管理；组合级风险预算；R-10 配置归属等全部语义以 B1 设计为准 | 无外部条件；内部门禁：B1 未冻结前 C2 不得进入实现（不改 C2 排期） | `vue-tsc` + S-08 E2E（配置保存/读取/超限提示/启停后仍生效）+ R-10 pytest（恰好等于上限通过、超 1 最小单位拒绝、多品种合计超总上限拒绝、快照/行情/保证金率缺失或过期 fail-closed 且审计存在、未超限不误拒） |
| **S-09** 回测 | 列表/详情分离；新建弹窗 620 单列；品种分组下拉、全部可选、默认高+中流动性；参数 schema 表单（无 JSON）；交易明细拆「列表 + K 线买卖点」两 Tab 且颜色/平多平空符合约定；黄线/单根 K 查明（R-18）；取消二次确认；轮询静默 | 指标编辑器；自选品种保存；扫描取消/进度（U-07 关联 P2） | 无 | E2E 全流程（新建→进度→报告→明细→取消）+ `vue-tsc` |
| **S-10** 结算导入 | **手动文件上传导入（必做）**；格式自动识别/来源/日期；对账结果与差异；后端按日指标（`empyrical-reloaded`，禁 `quantstats`）；权益曲线+日期范围；指标卡 hover 公式；`equity` 缺失显示 `--` | **每日自动生成并导入 = 后置（探索项，不计入本轮通过判定）**；结算记录详情待定；**2026-11-19：SimNow 7x24 前置 `ReqQrySettlementInfo` 11-11～11-19 连续 9 天 `ErrorID=0` 无 `Content`，当前不可行，保留手动导入 + 15:05 快照（`inventory.md §8.10`）** | **Excel/券商专有格式 B-007（样例不可得）**；自动导入视同外部条件 BLOCKED（`backlog.md B-018`）；历史行 `settlements.id=396`（11-11，`source_missing`）保留不删 | 上传 CTP 标准文本/CSV E2E 成功 + 后端指标 pytest（与已知值比对）+ 日期范围过滤；自动导入不做不判失败；B-007 记 BLOCKED |
| **S-11** 用户/权限/配额 | 用户列表无 `#ID`、显示 `username`+创建日期；配额弹窗无用户名；账号只显示 `name`；每用户仅一个「使用中」、admin 不混显他人 active；`/me` 返回 `id`、`TradeAccountView` 有 `owner_id`；**F-11 SSE 跨用户越权修复** | 新增 `display_name`；账号卡片化（已定列表行展示，非目标） | 无 | F-11 越权测试 PASS（E2E/后端）+ `/me` 断言 + `vue-tsc` + E2E + 截图 |
| **S-12** 404/错误/恢复 | 404 图标居中+「页面不存在」+当前路径+返回总览；错误无 API 原文、文案给下一步；**提交类 5s 自动消失（可改）**；**阻断类可关闭+恢复动作（可改）**；弹窗内错误；提交中禁关闭；轮询静默无 spinner | 全局错误中心；全局 401 处理（见 7.3） | 无 | E2E 访问未知路由、触发登录失败/平仓数量不符，断言自动消失且无 API 原文；`vue-tsc` |

### 7.3 B0 后仍待确认（不阻塞 B0 冻结，阻塞对应批次实现前）

> 本节只记录，不自行改需求；由用户/主控在对应批次开工前定稿。

1. ~~**S-04 总览行内平仓去留**~~ → **已定（2026-11-12）：移除总览行内平仓**。总览持仓表只读 4 列，点击行进入品种详情；平仓入口只在详情页 `OrderPanel`。F-10 异步 close-tasks 不变。
2. **S-01 部分成交能否改价/改量 + 失败补偿文案**（`inventory.md §六` S-01 待确认）。
3. **S-06 策略生成的保护单是否本期只读**（由策略代码更新止损）。
4. **S-07 是否本期新增单笔详情/盈亏字段、订单号是否展示**（`inventory.md §六` 待确认）。
5. **S-12 登录错误是否可手动关闭、全局 401 本期是否做**；默认按“阻断类可关闭、全局 401 后置”。
6. **S-05 设计文本自相矛盾**：同节既写“弹窗内嵌 K 线预览”，又写“K 线拖线在品种详情页完成、不在弹窗内预览”；建议以“详情页 K 线拖线、弹窗只做表单”为准，待确认。
7. **R-10 全部模型语义**（配置归属、占比分母、保证金来源、计算范围、拒绝路径、UI）由 architect B1 定；B0 只冻结“必须包含 R-10 且缺失数据 fail-closed”，不预设实现。

### 7.4 冻结结论

- 12 场景均已有可执行通过判定；其中 S-08 的 R-10 部分依赖 B1 设计冻结，S-01/S-07 的“真实成交”与 S-03/S-04/S-05/S-06 的“真实触发/成交”属外部 BLOCKED，按注入 fixture/仿真证据先验 UI 与接口，真实链路后补。
- 本轮不新增 F 编号：B-012 信号缺口并入 S-07/R-15 验收。

## 8. B1 契约与 R-10 设计

> 状态：B1 设计冻结（2026-11-09），供批次 A/B/C1/C2 实现与 test 验收消费。
> 范围：只覆盖 §7.2 已冻结的 12 场景所需新增/变更契约与 R-10；不新增 F 编号、不扩大场景范围。
> 代码事实以 2026-11-09 工作区为准；与文档冲突处见 §8.5，一律以代码为准。

### 8.1 共享契约总表

#### 8.1.1 通用约定

- **鉴权**：除 `/api/auth/status|bootstrap|login` 外均要求登录会话（httpOnly cookie）。资源归属统一按 `owner_id == current_user.id`；admin 可显式访问他人资源，但列表**默认只返回自己的**（`scope=mine`），不再默认全量。
- **越权与不存在**：账号、订单、成交、策略、版本、回测、结算记录、SSE 作用域频道，越权一律 **404**（不泄露存在性）；admin 指定他人资源且存在则 200。
- **数值传输**：金额/价格/比例一律 **字符串**（与现有 `_fmt` 一致）；比例最多 6 位小数；后端内部 `Decimal`，禁止 float。
- **错误体**：本批**新增端点**统一 `{"detail": {"code": "...", "message": "...", "context": {...}}}`；已有端点保持字符串 detail 不变（前端兼容）。`message` 为可直接展示的中文，不含 API 原文/堆栈/凭据。
- **分页**：`limit` 默认 100（成交/订单）/200（回测成交），上限 500；新增分页端点返回 `total`（数据量小）或 `has_more`（数据量大）。
- **失败优先**：任何后端查询/总线投递/撤单确认失败，默认**不产生新委托**，返回明确错误；禁止静默降级为“成功”或空结果。

#### 8.1.2 身份与账号归属

| 编号 | 端点 | 契约要点 | 错误 | 鉴权/归属 | DB/migration | 场景/批次 |
|---|---|---|---|---|---|---|
| W12-B1-C01 | `GET /api/auth/me`（变更） | 响应增加 `id:int`；保留 `username/role/live_enabled`。前端据此计算 `owner_id === me.id`。 | 401 | 登录用户 | 无 | S-11 / A |
| — | `TradeAccountView.owner_id` | **代码已满足**（`account_service._to_view` 已返回 `owner_id`，前端类型已声明）。本批不新增字段，只修前端判定：`is_active && owner_id === me.id` 才显示“使用中”；他人 active 显示“其他用户使用中”且不可切换。 | — | — | 无 | S-11 / A |
| — | 用户列表 `#ID` | 后端返回 `id` 不变；前端不再渲染 `#id`，只显示 `username + 创建日期`。不新增 display_name。 | — | admin | 无 | S-11 / A |

#### 8.1.3 F-11：SSE 隔离（不破坏 F-78）

| 编号 | 端点 | 契约要点 | 错误 | 鉴权/归属 | DB/migration | 场景/批次 |
|---|---|---|---|---|---|---|
| W12-B1-C02 | `GET /api/stream`（变更） | `channels` 白名单改为两类：①公共行情 `md.bar.<symbol>`、`md.tick.<symbol>`（与 F-78 逻辑频道完全不变）；②作用域频道 `trade.fill.acct.<account_id>`、`trade.order.status.acct.<account_id>`、`signal.outcome.owner.<owner_id>`。**SSE 不再允许订阅全局 `trade.fill`/`trade.order.status`/`signal.outcome`**（400 `CHANNEL_SCOPE_REQUIRED`）。订阅建立时校验归属：account_id 必须属于当前用户（admin 可指定任意存在账号）；owner_id 必须等于当前用户（admin 可指定任意存在 owner）。越权/不存在 404。响应仍是 `{channel, payload}`，`channel` 回显为请求的逻辑频道名。 | 400 非法/全局频道；404 越权；503 Redis 不可用（建立前） | 登录用户；作用域校验一次（不逐条查库） | 无 | S-01/S-07/S-11 / A |

**发布端配套（契约，不是新 API）**：

- `trade.fill`：内部消费者（FillWriter、strategy_core）继续订阅全局频道；`_ScopedBus` 已补 `account_id`，本批**双写** `trade.fill.acct.<account_id>`，不改全局频道。
- `trade.order.status`：trade_gateway 在发布全局频道的同时**双写** `trade.order.status.acct.<account_id>`；payload 已含 `account_id`。
- `signal.outcome`：strategy_core 发布时在 payload 增加 `owner_id`（来自实例归属），并**双写** `signal.outcome.owner.<owner_id>`；owner 为空（历史实例）只发全局、不发作域频道（SSE 不接收，前端显示“该实例缺少归属”）。
- **失败路径**：账号/owner 查库失败 → 拒绝建立订阅（404/503），不放行全局频道；Redis 订阅失败 → SSE 连接失败，前端按 S-12 显示可重试错误；账号切换 → 前端必须关闭旧 EventSource 并用新 account_id 重新订阅（禁止沿用旧作用域）。

#### 8.1.4 当前挂单、撤单、改价/改量

| 编号 | 端点 | 契约要点 | 错误 | 鉴权/归属 | DB/migration | 场景/批次 |
|---|---|---|---|---|---|---|
| W12-B1-C03 | `GET /api/trading/orders?open=true`（变更） | `open: bool=False`。为 true 时后端过滤 `status IN ('PENDING','SUBMITTED','PARTIAL') AND filled_quantity < quantity`；同时传 `status` → 422。响应结构不变（`orders/account_id/aggregate`）。 | 404 账号越权；422 `ORDER_FILTER_CONFLICT` | 按 `account_id` 归属 | 无 | S-01 / A |
| W12-B1-C04 | `POST /api/trading/orders/{order_id}/cancel`（已有，补失败语义） | 仅 `PENDING/SUBMITTED/PARTIAL` 可撤；成功 202，写 `order.cancel.request` 审计后发布 `trade.order.cancel`。重复撤单/终态 409；订单/账号不存在或越权 404；无激活账号 409；总线投递失败 500 且审计已留痕（审计先行）。前端轮询 `GET /orders` 至 `CANCELLED`；超时只提示刷新，不重发撤单。 | 404/409/500 | 订单账号归属；admin 可跨账号 | 无 | S-01 / A |
| W12-B1-C05 | `POST /api/trading/orders/{order_id}/amend`（新增） | 请求 `{limit_price?: str, quantity?: int, reason?: str}`，至少一项且必须产生变化。语义 = **撤单 + 重下剩余量**：①仅 `instance_id='manual'`；②仅 `PENDING/SUBMITTED`（**PARTIAL 不允许**）；③改价仅 `LIMIT` 单；④`quantity` 是目标总数量且必须 `> filled_quantity`，重下量 = `quantity - filled_quantity`。后端先记 `order.amend.request` 审计 → 发布撤单 → 在 `ORDER_AMEND_CANCEL_CONFIRM_SECONDS=10s` 内轮询 PG 至 `CANCELLED` → 以新 `signal_id` 发布 `trade.order` 重下（不复用旧幂等键）。响应 202 `{accepted, old_order_id, cancel_status:"CANCELLED", remaining_quantity, new_signal_id, price_type, limit_price}`。 | 404 越权/不存在；409 `ORDER_NOT_AMENDABLE`（终态/PARTIAL）、`ORDER_NOT_AMENDABLE_STRATEGY`（策略单只允许撤单）；422 `AMEND_NO_CHANGE`、`AMEND_PRICE_TYPE`、`AMEND_QUANTITY_BELOW_FILLED`；504 `CANCEL_NOT_CONFIRMED`（**不重下**，旧单可能仍活动）；502 `REPLACE_FAILED`（旧单已撤、重下失败，提示手动重下） | 账号归属同撤单；只允许 manual 单 | 无 | S-01 / A |

**失败语义（硬约束）**：撤单未确认 → 绝不重下；重下失败 → 旧单已撤，必须返回 502 并提示“原挂单已撤销，请手动重新下单”；amend 全程写审计，审计失败即不撤单。

#### 8.1.5 成交详情与 K 线标记

| 编号 | 端点 | 契约要点 | 错误 | 鉴权/归属 | DB/migration | 场景/批次 |
|---|---|---|---|---|---|---|
| W12-B1-C06 | `GET /api/trading/trades`（变更） | 列表项在现有字段上增加 `order_id, instance_id, symbol, contract, direction, offset, pnl`（`pnl` 不可算时 null）。新增 query `contract?`、`start?`、`end?`（ISO 时间）用于 K 线按范围取标记；`account_id/limit` 保留。 | 404 账号越权；422 时间格式非法 | `coalesce(trade.account_id, order.account_id)` | 无 | S-07 / A |
| W12-B1-C06b | `GET /api/trading/trades/{trade_pk}`（新增） | 路径用 **DB 主键**（非柜台 TradeID，跨账号会重复）。响应 `{id, account_id, order_id, instance_id, symbol, contract, direction, offset, quantity, price, commission, trade_id, trade_date, ts, pnl, pnl_source, unknown_fields}`。`pnl`：平仓单按该账号 FIFO（今昨）配对计算；不可靠配对返回 `null` + `pnl_source="unknown"`；开仓单 `pnl=null` + `pnl_source="not_applicable"`。`unknown_fields` 列出缺失字段名，前端渲染“未知”。 | 404 越权/不存在 | 同 C06 | 无 | S-07 / A |

**同一详情约束**：总览“成交动态”与 K 线买卖标记点击都必须调用 C06b，前端只维护一个详情组件；缺失字段（手续费/订单号/盈亏）显示“未知”，不得显示 0 或 `--`。

#### 8.1.6 保护单与 OCO 组

| 编号 | 端点 | 契约要点 | 错误 | 鉴权/归属 | DB/migration | 场景/批次 |
|---|---|---|---|---|---|---|
| W12-B1-C07 | `POST /api/protective-orders`（变更校验） | 创建前必须确认该账号该合约存在对应方向持仓（柜台快照优先）；无持仓 409 `NO_POSITION`。触发价按 `tick_size` 对齐（422 `PRICE_NOT_ALIGNED_TICK`）；多头止损 ≤ 持仓均价−1 tick、止盈 ≥ 均价+1 tick，空头反向（422 `TRIGGER_PRICE_OUT_OF_RANGE`）。`trailing_mode != "NONE"` 的新建请求 422 `TRAILING_DEPRECATED`（UI 入口已删；旧数据不报错、不迁移）。 | 404 账号/持仓不可用；409；422 | `owner_id` 或 admin | 无 | S-05/S-06 / B |
| W12-B1-C08 | `PATCH /api/protective-orders/{protective_id}`（变更） | 仅 `ARMED` 可改；策略维护（`instance_id` 非空）→ 409 `PROTECTIVE_STRATEGY_MANAGED`；`trigger_price` 按 tick 与持仓相对价校验；成功读回，失败保留旧值；旧 trailing 可读可撤不可编辑。 | 404/409/422 | 同 C07 | 无 | S-06 / B |
| W12-B1-C09 | `PATCH /api/protective-orders/oco/{oco_group}`（新增） | 同事务更新全部 ARMED 腿；组内任一腿策略维护 → 409 `PROTECTIVE_STRATEGY_MANAGED` 且整组不更新；任一非 ARMED → 409 `OCO_NOT_EDITABLE`；组不存在/越权 404；价格同 C07/C08；审计 `protective.oco.update`。 | 404/409/422 | 同 C07 | 无 | S-05/S-06 / B |

**合约级行情来源边界（契约级约束，不是新 API）**：保护单触发与触发后的市价平仓，行情只允许取 `md:last:{symbol}`，并按下述规则确认合约：

> **F-80 更新（2026-11-13）**：保护单已改为经 `QuoteSnapshotReader` 取执行源——SIM 读 TQ
> `md:last:{symbol}`（或整体切 CTP）；LIVE 只读本账号 `md:ctp:last:{account_id}:{contract}`，
> 不可用即延后、不得用 TQ/品种价替代。下述候选规则保留作批次 B 的验收历史，当前以
> `inventory.md §8.8` 与 `system-trading.md` 为准。

1. payload 含 `contract`（tq_stream）：归一化（去交易所前缀）后必须等于 `protective.contract`，不等 → 本轮不触发并写限频 `risk_events(rule=PROTECTIVE_CONTRACT_MISMATCH, severity=P1)`。
2. payload 无 `contract`（CTP md 旧发布端）：仅当 `protective.contract == get_instrument(symbol).contract`（当前注册主力）时允许触发；否则视为合约不可确认，延后并告警。
3. 行情缺失/超过 `PROTECTIVE_TICK_MAX_AGE_SECONDS=120s`：延后，保持 `ARMED`，不得用旧价/主力价误触发。
4. **非目标**：本轮不新增合约级行情源、不改 tq_stream/CTP 行情架构（F-80 后置）。

#### 8.1.7 策略、版本、启停与删除

| 编号 | 端点 | 契约要点 | 错误 | 鉴权/归属 | DB/migration | 场景/批次 |
|---|---|---|---|---|---|---|
| W12-B1-C10 | `GET /api/strategies`（变更） | 列表项增加 `current_version:int`、`instance_summary:{total,running,mixed,status}`、`updated_at`。新增 `scope=mine|all`、`owner_id?`：普通用户强制 mine；**admin 默认 mine**（与 S-08/S-11 一致），`scope=all` 才全量。 | 403 非 admin 传 all；404 owner 不存在 | owner/admin | 无 | S-08 / C2 |
| W12-B1-C11 | `GET /api/strategies/{strategy_id}`（变更） | 增加 `current_version`、`risk_limits`（生效值 = 版本 `params.risk` 合并默认，见 §8.2）、`risk_source:"version"|"default"`、`risk_editable:bool`（该策略任一实例 ACTIVE 即 false）。顶层 `code/params_schema` 必须与 `current_version` 对应（切换/删除/新增版本后同步）。 | 404 越权/不存在 | owner/admin | 无 | S-08 / C2 |
| W12-B1-C12 | `PUT /api/strategies/{strategy_id}/current-version`（新增） | `{version:int}`。版本必须存在；该策略任一实例处于 `STARTING/RECOVERING/RUNNING` → 409 `INSTANCE_RUNNING`；成功更新 `strategies.current_version` 并把顶层 `code/params_schema` 同步为该版本；审计 `strategy.version.switch`。**只影响新建实例/详情默认版本，不改变运行中实例已绑版本。** | 404/409/422 | owner/admin | migration（见 §8.3） | S-08 / C2 |
| W12-B1-C13 | `DELETE /api/strategies/{strategy_id}/versions/{version}`（新增） | 引用保护：被任一实例 `strategy_version_pk` 引用 → 409 `VERSION_IN_USE`；被任一 `backtest_runs(strategy_id,param_version)` 引用 → 409 `VERSION_IN_BACKTEST`；是 current_version → 409 `VERSION_IS_CURRENT`（先切换）；最后一个版本 → 409 `LAST_VERSION`。成功删版本并审计 `strategy.version.delete`；不级联实例。 | 404/409 | owner/admin | 无 | S-08 / C2 |
| W12-B1-C14 | `DELETE /api/strategies/{strategy_id}`（新增） | 有实例（任何状态）→ 409 `STRATEGY_HAS_INSTANCES`；有回测记录（`backtest_runs.strategy_id`）→ 409 `STRATEGY_IN_BACKTEST`；否则删策略+版本。**禁止依赖 ORM CASCADE 隐式删实例**：实现必须显式检查引用后才删除。审计 `strategy.delete`。 | 404/409 | owner/admin | 无 | S-08 / C2 |
| W12-B1-C15 | `POST /api/strategies/{strategy_id}/start|stop`（新增批量） | 对该策略全部实例复用实例级 `start_instance/stop_instance`；无实例 409 `NO_INSTANCE`。成功 200 `{results:[{instance_id,status}]}`；部分失败 207 `{ok:false, results, failed:[{instance_id,code,message}]}`；全部失败 409。审计 `strategy.start_all/stop_all`。列表状态聚合：任一 ACTIVE → running；全部 STOPPED → stopped；否则 mixed。 | 404/409/207 | owner/admin | 无 | S-08 / C2 |

**版本语义（定稿）**：`current_version` 是策略的“默认版本指针”，用于详情页展示与新建实例默认值；实例的版本在创建时由 `strategy_version_pk` 固定，重启沿用，不自动跟随 `current_version`。运行中改版本必须先停止实例。

#### 8.1.8 回测

| 编号 | 端点 | 契约要点 | 错误 | 鉴权/归属 | DB/migration | 场景/批次 |
|---|---|---|---|---|---|---|
| W12-B1-C16 | `GET /api/backtest/runs`（变更） | 列表项增加 `strategy_name`（可 null）。新增 `scope=mine|all`、`owner_id?`：普通用户强制 mine；admin 默认 mine。`limit` 保留。 | 403/404 | owner/admin | 无 | S-09 / C1 |
| W12-B1-C17 | `GET /api/backtest/runs/{run_id}/trades`（新增分页） | `offset=0&limit=200`，返回 `{run_id, total, trades:[...]}`；字段沿用 `BacktestTrade`，不新增未冻结指标。鉴权同 run（越权 404）。 | 404/422 | owner/admin | 无 | S-09 / C1 |
| W12-B1-C18 | `GET /api/market/instruments`（变更） | 每项增加 `liquidity_tier: HIGH|MEDIUM|TIER_100K|TIER_500K|LOW|UNKNOWN` 与 `liquidity_basis`（口径说明，如 `avg_turnover_20d`）。计算口径：近 20 个交易日日线 `close × volume × multiplier` 的日均成交额；阈值 50 亿/10 亿/5 亿/2 亿；数据不足 → UNKNOWN。默认选 HIGH+MEDIUM；UNKNOWN 归“其他”且默认不选，不阻塞手动勾选。 | 200（缺失降级 UNKNOWN，不 500） | 登录用户 | 无 | S-09 / C1 |
| W12-B1-C19 | `POST /api/backtest/jobs`（变更） | `strategy_id` 存在而 `strategy_version` 缺失时，默认取该策略 `current_version`（不再 422）；显式版本不存在仍 422。回测仍不要求交易账号。 | 422/503 | owner/admin | 依赖 C12 | S-09 / C1 |
| — | 参数 schema | 复用 `GET /api/strategies/{id}` 的 `versions[].params_schema` 渲染表单；**不新增回测 schema 端点**。 | — | — | 无 | S-09 / C1 |

#### 8.1.9 结算

| 编号 | 端点 | 契约要点 | 错误 | 鉴权/归属 | DB/migration | 场景/批次 |
|---|---|---|---|---|---|---|
| W12-B1-C20 | `POST /api/trading/settlements/import-auto`（新增） | 请求 `{text, account_id, source?, date?}`。后端自动识别 CTP 标准文本（`|` 表格/中文关键字）或归一化 CSV，内部调用现有解析器；返回 `{imported, format:"ctp"|"csv", results:[...]}`。**不做 multipart**：前端文件选择/拖拽读取文本后提交（避免新上传通道与临时文件面）。 | 403 非 admin；404 账号；422 `SETTLEMENT_FORMAT_UNRECOGNIZED`/`SETTLEMENT_EMPTY`/解析失败 | admin | 无 | S-10 / C1 |
| W12-B1-C21 | `GET /api/trading/settlements/equity-curve`（新增） | query `account_id`（必填）、`start?`、`end?`（ISO 日期，含端点）。响应 `{account_id, range:{start,end}, points:[{date,equity}], metrics:{...}, missing:{days_without_equity,insufficient_points}, metrics_source:"settlements"}`。指标固定 12 项：`total_return, annual_return, max_drawdown, max_drawdown_duration_days, sharpe, sortino, calmar, profit_factor, win_rate, expectancy, trade_count, max_consecutive_losses`。数据不足 → 200，`points` 可空、指标 null，`missing` 标注；**禁止插值/伪造**。`equity` 取 `settlements.diff_summary.equity`；缺失日记入 `days_without_equity`。指标由后端用 `empyrical-reloaded`（年度化 252、无风险利率 0）；胜率/盈亏比/期望值/交易次数/最大连续亏损用平仓成交 FIFO（今昨）口径。 | 404 账号越权；422 日期非法/start>end；500 仅库异常 | owner/admin | 依赖 `backend/pyproject.toml` 增 `empyrical-reloaded`（重建镜像） | S-10 / C1 |
| — | 自动导入 | **后置/探索**：每日自动生成并导入不计入本轮通过判定；本轮只做手动导入。**2026-11-19 事实：SimNow 7x24 前置 `ReqQrySettlementInfo` 连续 9 天（11-11～11-19）`ErrorID=0` 无 `Content`，当前不可行**；保留手动导入与 15:05 持仓快照，恢复需正式柜台/外部结算单（`backlog.md B-018`）。 | — | — | — | S-10 / C1 |

#### 8.1.10 跨模块失败路径总则

| 环节 | 失败行为 |
|---|---|
| 归属查询/DB 不可用 | 返回 5xx 或 404（越权），**不得**返回空列表冒充“无数据”；前端显示可重试错误。 |
| 总线发布失败（撤单/改单/下单） | 不返回成功；audit 已失败则连请求都不投递；撤单投递失败 500。 |
| 撤单确认超时 | amend 返回 504，不重下；前端刷新订单后由用户决定。 |
| SSE 订阅越权 | 404；连接不建立，不降级到全局频道。 |
| 结算指标数据不足 | 200 + null + `missing`；不返回 0 冒充有效指标。 |
| 保护单行情不可确认 | 延后保持 ARMED + 限频告警；不得跨合约/用旧价触发。 |
| 策略/版本/回测引用冲突 | 4xx + 明确 `code`；禁止级联删除被引用对象。 |

#### 8.1.11 契约验收（供 test）

| 编号 | 验收方式 |
|---|---|
| W12-B1-V01 | `curl /api/auth/me` 断言含 `id`；pytest 覆盖 `owner_id` 归属判定。 |
| W12-B1-V02 | 双用户 E2E/后端：用户 A 订阅 `trade.fill.acct.<B>` → 404；订阅全局 `trade.fill` → 400；订阅 `trade.fill.acct.<A>` 收到 A 的成交，收不到 B。 |
| W12-B1-V03 | pytest：`GET /orders?open=true` 只返回活动单；`open+status` → 422；E2E 挂单卡只显示活动单。 |
| W12-B1-V04 | pytest：amend 撤单未确认 → 504 且无新单；确认后重下剩余量；PARTIAL/策略单 → 409。 |
| W12-B1-V05 | pytest：单笔详情字段齐全、缺失字段进 `unknown_fields`；E2E 动态与 K 线标记打开同一详情。 |
| W12-B1-V06 | pytest：无持仓建保护单 409；tick 不对齐 422；OCO 组 PATCH 事务回滚（一腿非 ARMED 时两腿都不变）。 |
| W12-B1-V07 | pytest：版本切换同步顶层 code；删除被实例/回测引用版本 409；删除有实例策略 409；策略级 start 部分失败 207。 |
| W12-B1-V08 | pytest：回测 trades 分页 total 正确；`liquidity_tier` 缺失为 UNKNOWN；admin 默认 mine。 |
| W12-B1-V09 | pytest：import-auto 识别 CTP/CSV；equity-curve 日期过滤与已知值比对；无数据返回 null+missing。 |
| W12-B1-V10 | `cd frontend && npx vue-tsc -b` 退出码 0；`bash scripts/test/run_e2e.sh npx playwright test tests/e2e/<新增 spec>` 全绿。 |

### 8.2 R-10 策略级保证金风控（完整设计，无 TBD）

#### 8.2.1 目标与非目标

**目标**：策略实例每次开仓委托前，按“单品种保证金占比”和“实例总持仓保证金占比”两个上限做硬校验；超限或数据不可用即拒绝，并留下可追溯审计。

**非目标**：组合级风险预算、跨策略统一风险、账号级保证金上限、自动减仓/自动调仓、柜台真实保证金率接入、动态调整上限。

#### 8.2.2 配置归属、版本绑定与校验

**归属（定稿）**：配置属于**策略版本**，存放在 `strategy_versions.params.risk`（JSONB，保留命名空间），不新增独立风控表。

```json
{
  "risk": {
    "max_symbol_margin_pct": "0.30",
    "max_total_margin_pct": "0.90"
  }
}
```

- 键缺失 = 使用默认值；键值为 `null` = **显式关闭**该上限；键值为十进制字符串 = 启用。
- 默认值：`max_symbol_margin_pct="0.30"`、`max_total_margin_pct="0.90"`。依据：与现有 `PortfolioConstraints` 的单品种/总分配量级一致（0.20/0.80），但 R-10 是保证金占用而非名义敞口，故单品种放宽到 30%；总持仓按用户 2026-11-11 决策提高到 90%。策略版本可覆盖两个参数；手工单不适用 R-10。
- 校验：`Decimal`，范围 `(0, 1]`，最多 6 位小数；`"0"`、负数、`>1`、非数字、未知键 → 422 `RISK_CONFIG_INVALID`，版本不落库。
- `params_schema.risk` 由后端**保留并覆盖**为只读 schema（不由策略代码定义）；覆盖时写审计 `strategy.risk_schema_reserved`，不静默篡改用户代码。
- 保存入口：现有 `POST /api/strategies/{id}/versions` 的 `params` 内携带 `risk`；不新增顶层字段，避免两套配置。

**版本绑定与实例启动冻结**：

1. 实例创建时绑定 `strategy_version_pk`（现有语义）；启动 `start_instance` 在同一事务读取该版本 `params.risk`，校验后写入 `strategy_instances.risk_limits`（新增列，JSONB）：
   ```json
   {"max_symbol_margin_pct":"0.30","max_total_margin_pct":"0.90","source_version":3,"defaults_applied":false,"frozen_at":"2026-11-09T10:00:00+08:00"}
   ```
2. 配置非法/读取失败 → 启动失败（422 `RISK_CONFIG_INVALID`），实例保持 `STOPPED`，不进入 `STARTING`。
3. `STARTING/RECOVERING/RUNNING` 的重复 start 幂等，不重写 `risk_limits`。
4. 运行中不重读版本；停止后再启动，仍按实例绑定版本重新冻结（同版本同值）。
5. 切换 `current_version` 只影响新建实例；运行实例沿用已绑版本，必须先停止再变更（与 §8.1.7 一致）。
6. 出口守卫每次评估读 `strategy_instances.capital_slice + risk_limits`；为空 → 开仓单拒绝（`R10_DATA_UNAVAILABLE`），不做缓存，避免读到过期配置。

#### 8.2.3 计算模型

**分母（定稿）**：`instance.capital_slice`（启动前已存在、`>0`，有 DB 约束）。不读柜台权益、不用可用资金、不用组合权益。依据：R-10 是**策略级**限额；系统既有 `slice_drawdown/daily_pnl` 也以切片为预算，口径一致。

**分子**：该实例的保证金占用（`Decimal`），按 `symbol` 聚合：

```
保证金(contract) = price × multiplier × margin_rate × quantity
symbol_margin_after(symbol) = Σ 现有持仓保证金 + Σ 在途 OPEN 单剩余保证金 + 本次委托保证金
total_margin_after = Σ symbol_margin_after(全部 symbol)
symbol_ratio_after = symbol_margin_after(symbol) / capital_slice
total_ratio_after = total_margin_after / capital_slice
```

| 对象 | 计入规则 | 价格 |
|---|---|---|
| 现有持仓 | 计入；按该实例、该账号的本地 `trades` 投影（含今昨），同合约同方向净持仓 | `avg_price`；缺失 → `R10_DATA_UNAVAILABLE` |
| 在途订单 | 计入；`orders.status IN (PENDING,SUBMITTED,PARTIAL)` 且 `offset=OPEN` 的**未成交剩余量**（`quantity - filled_quantity`） | LIMIT 用 `limit_price`；MARKET 用最新价 |
| 本次委托 | 计入（`offset=OPEN`） | LIMIT 用 `limit_price`；MARKET 用最新价 |
| 策略 PENDING（待执行信号） | **不计入**：尚未形成委托，不是占用 | — |
| 平仓单（CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY） | 不计入，且**永不被 R-10 拒绝** | — |
| 保护单 | 不计入（只减仓），且永不被 R-10 拒绝 | — |

**多空与合约**：不做净额抵扣，按**双边累加**。依据：同合约反向锁仓已被 `ensure_no_locked_position` 在出口拦截（策略/手工同路径）；跨月份多空可并存，交易所锁仓保证金规则不一致，保守按双边占用。单品种上限按 `symbol` 跨合约聚合（换月时旧/新合约合并计算）。

**精度与比较**：全程 `Decimal`，中间值不量化；比较用未量化值，**严格大于**上限才拒绝（等于上限通过）；展示/审计量化到 6 位小数（`ROUND_HALF_UP`）。保证金率/乘数来自 `get_instrument(symbol)`（内置/目录近似值，见 §8.5），UI/审计标注“估算保证金率”。

#### 8.2.4 数据来源与新鲜度

| 输入 | 来源 | 新鲜度/校验 | 缺失/过期行为 |
|---|---|---|---|
| 分母 `capital_slice` | `strategy_instances` | 启动冻结，>0 | 缺失/≤0 → 拒绝 OPEN（`R10_DATA_UNAVAILABLE`） |
| 风控上限 | `strategy_instances.risk_limits`（启动冻结） | 启动写入；运行不重读 | 缺失/非法 → 拒绝 OPEN；启动时非法则拒启动 |
| 现有持仓 | 本地 `trades` 投影（按实例、账号） | 与柜台一致性由出口 `_session_for` 的 `reconciled/resync_complete` 前置保证；未通过时订单已在更早规则被拒 | 投影读取失败/均价缺失 → 拒绝 OPEN |
| 在途订单 | PG `orders` | 实时读；撤单未确认仍按活动单计入（保守） | 读取失败 → 拒绝 OPEN |
| 乘数/保证金率 | `get_instrument(symbol)` | 静态元数据；`multiplier>0`、`0<margin_rate<=1` | 缺失/非法 → 拒绝 OPEN |
| 最新价（仅市价单） | `QuoteSnapshotReader`（SIM TQ `md:last:{symbol}`，LIVE 本账号 `md:ctp:last:{account_id}:{contract}`） | `PROTECTIVE_TICK_MAX_AGE_SECONDS=120s`；合约校验同 §8.1.6 | 缺失/过期/合约不可确认 → 拒绝 OPEN（`R10_DATA_UNAVAILABLE`），LIVE 不用 TQ 替代 |

**不做前端估算**：上限、占用、ratio 全部由后端计算；前端只展示后端返回值与拒绝原因。

#### 8.2.5 守卫位置与手工/策略边界

- **唯一守卫点**：`trade_gateway` 的 `_consume_orders` 中，`permission_check` 之后、幂等占位 `reserve` 之前，新增 `margin_check` 注入点。不得放进 `ExecutionService` 或 API 层，避免多入口漂移。
- **策略单**：`instance_id != "manual"` 且 `offset=OPEN` → 适用 R-10。
- **手工单**：`instance_id == "manual"` → **不适用 R-10**，直接放行至出口既有规则（权限/锁仓/对账/平仓快照）。依据：现有 `manual_order.py` 明确“人工优先，不过策略风控”，且 R-10 为策略级配置，手工单没有策略版本/资金切片。手工单与策略单**共用同一出口代码与同一 fail-closed 数据校验框架**，但适用性不同。
- 平仓/保护单：即使来自策略实例也不评估 R-10（止损优先）。
- 出口更早的规则（账号未激活、对账失败、锁仓）仍先于 R-10 生效。

#### 8.2.6 拒绝路径、错误码、审计与文案

| 场景 | 错误码/规则 | 行为 |
|---|---|---|
| 单品种超限 | `R10_SYMBOL_MARGIN` | 不投递 CTP、不占幂等键；写 `risk_events`（P1）+ `audit_log`；发 `trade.order.status` ERROR |
| 总持仓超限 | `R10_TOTAL_MARGIN` | 同上 |
| 输入缺失/过期 | `R10_DATA_UNAVAILABLE` | 同上（fail-closed，不放行） |
| 配置非法/启动读取失败 | `R10_CONFIG_INVALID` | 启动/保存 422；不进入运行态 |
| 手工单 | 不评估 | 不写 R-10 审计 |

- `risk_events.rule` 使用上表错误码，`severity="P1"`，`instance_id` 必填。
- `audit_log.action="strategy.order.risk_rejected"`，`actor="trade_gateway"`，detail 至少含：`instance_id, account_id, symbol, contract, offset, quantity, price, price_source, multiplier, margin_rate, denominator, symbol_margin_before/after, total_margin_before/after, limits, source_version, risk_limits_frozen_at, result`。
- `trade.order.status` payload 增加 `error_code`、`risk_rule`、`risk_detail`；`status="ERROR"`，`msg` 为用户文案。
- 用户文案（前端直接展示，不出现堆栈/API 原文）：
  - 单品种：`本单使 {symbol} 保证金占比达到 {ratio}，超过上限 {limit}，已拒绝报单。`
  - 总持仓：`本单使策略总保证金占比达到 {ratio}，超过上限 {limit}，已拒绝报单。`
  - 数据不可用：`保证金风控数据不可用（{原因}），已拒绝报单；请等待行情/账户同步恢复后重试。`
- 拒绝后策略日志写一条 WARNING；前端信号/挂单区可见“已拒绝（保证金上限）”，点击可展开计算明细。

#### 8.2.7 数据模型、migration、API 与 UI

**Migration（新增，`down_revision="b016a2b3c4d5"`）**：

| 列 | 类型 | 说明 |
|---|---|---|
| `strategies.current_version` | `INTEGER NULL` | 默认版本指针；backfill 为每个策略当前最大 `version`；无版本策略保持 NULL |
| `strategy_instances.risk_limits` | `JSONB NULL` | 启动冻结的生效配置 + `source_version/frozen_at`；不回填（NULL = 从未启动） |

**API 字段**：

- `GET /api/strategies/{id}`：`current_version`、`risk_limits`、`risk_source`、`risk_editable`（见 C11）。
- `GET /api/strategies/instances`：每项增加 `risk_limits`（只读）。
- `POST /api/strategies/{id}/versions`：`params.risk` 校验；返回版本详情含 `risk`。
- 不新增“风控专用”端点；配置随版本保存/读取。

**UI 契约**（只给状态，不写实现步骤）：

- 策略详情右栏“风控”区：两个字段（单品种、总持仓），百分比展示、步长 1%、范围 0.01%–100%、最多 2 位小数输入；每项有“启用”开关，关闭时提交 `null`。
- 运行中（任一实例 ACTIVE）只读，并提示“停止实例后可修改”。
- 保存新版本时随 `params.risk` 提交；后端拒绝时在表单内展示 `message`，不弹 API 原文。
- 策略列表不显示风控值；列表状态只看实例聚合状态。
- 策略详情可显示最近一次 R-10 拒绝摘要（来源 `trade.order.status`/信号流）；本轮不新增独立风控历史页。

#### 8.2.8 不变量（INV-R10）

1. **INV-R10-1 服务端单点计算**：上限、占用、ratio 只由后端计算；前端/客户端传入的任何保证金值不得参与裁决。
2. **INV-R10-2 配置不可变绑定**：运行期只读实例启动冻结的 `risk_limits`；版本切换不改变运行实例。
3. **INV-R10-3 分母固定**：分母恒为实例 `capital_slice`，不随权益/行情变化。
4. **INV-R10-4 计入范围**：现有持仓 + 在途 OPEN 剩余 + 本次 OPEN 委托；平仓/保护单/策略 PENDING 信号不计入。
5. **INV-R10-5 双边占用**：多空不净额；单品种按 `symbol` 跨合约聚合。
6. **INV-R10-6 价格口径**：持仓 `avg_price`、限价 `limit_price`、市价取 `QuoteSnapshotReader` 执行源（SIM TQ/CTP；LIVE 仅本账号 CTP）；不得用前端价格或 TQ 替代 LIVE。
7. **INV-R10-7 精确比较**：`ratio > limit` 才拒绝；等于上限必须通过；比较用未量化 Decimal。
8. **INV-R10-8 fail-closed**：任一输入缺失/过期/非法 → 拒绝 OPEN，禁止按 0 或空值放行。
9. **INV-R10-9 平仓豁免**：任何平仓/保护单不因 R-10 被拒。
10. **INV-R10-10 手工单不适用**：`instance_id="manual"` 不评估 R-10，但仍受出口既有规则。
11. **INV-R10-11 拒绝不占幂等键**：R-10 在 `reserve` 之前；被拒指令可安全重试。
12. **INV-R10-12 拒绝必可追溯**：每次拒绝同时写 `risk_events` 与 `audit_log`，含完整计算输入。
13. **INV-R10-13 配置合法才可运行**：非法配置 422，版本不落库、实例不启动。
14. **INV-R10-14 默认与关闭可区分**：键缺失=默认（30%/90%），键为 null=关闭，0 非法。
15. **INV-R10-15 不跨实例串算**：按 `instance_id` + 账号归因；A 实例超限不影响 B 实例。
16. **INV-R10-16 行情合约一致**：市价估值必须确认快照合约与委托合约一致或委托合约为注册主力；否则拒绝。

#### 8.2.9 失败路径

| 步骤 | 失败 | 行为 |
|---|---|---|
| 读取实例配置/切片 | DB 异常/空 | 拒绝 OPEN，`R10_DATA_UNAVAILABLE`，审计；不放行 |
| 读取持仓/在途 | DB 异常 | 同上 |
| 读取乘数/保证金率 | KeyError/非法 | 同上 |
| 读取最新价（市价单） | 缺失/过期/合约不符 | 同上 |
| 计算溢出/精度异常 | 异常 | 拒绝，`R10_DATA_UNAVAILABLE`，不得回退 float |
| 写 `risk_events`/`audit_log` | DB 异常 | **仍拒绝**（拒绝优先）；记录进程日志告警；不得因审计失败放行 |
| 发布 status ERROR | 总线异常 | 仍拒绝（已不投递 CTP）；日志告警；前端可由轮询发现无订单 |
| 启动冻结配置 | 读取/校验失败 | 422，实例保持 STOPPED，写 `strategy.start_rejected` |

#### 8.2.10 验收矩阵（R10-A）

| 编号 | 场景 | 操作/断言 | 通过判定 |
|---|---|---|---|
| R10-A1 | 恰好等于单品种上限 | 构造 `capital_slice=1,000,000`、单品种占用恰好 300,000、上限 0.30，下开仓单 | 委托进入出口并生成订单（不被 R-10 拒） |
| R10-A2 | 超 1 个最小单位拒绝 | 同上，占用 300,000.01（ratio=0.30000001）；断言 `trade.order.status=ERROR` 且 `error_code=R10_SYMBOL_MARGIN` | 拒绝、无 CTP 报单、审计存在 |
| R10-A3 | 多品种合计超总上限 | 两品种各 30%，第三单使 total=90.000001% | `R10_TOTAL_MARGIN` 拒绝 |
| R10-A4 | 无行情 fail-closed | 市价开仓单、删除执行源快照（SIM `md:last:{symbol}` / LIVE `md:ctp:last:{account_id}:{contract}`） | `R10_DATA_UNAVAILABLE` 拒绝 + `risk_events` |
| R10-A5 | 行情过期 fail-closed | 执行源快照 `ts` 早于 120s | 同上 |
| R10-A6 | 保证金率/乘数缺失 | 构造无元数据 symbol（或 mock `get_instrument` 抛 KeyError） | `R10_DATA_UNAVAILABLE` 拒绝 |
| R10-A7 | 未超限不误拒 | total=89.999999% | 放行 |
| R10-A8 | 平仓豁免 | 占用 95% 时下 CLOSE/CLOSE_TODAY | 不被 R-10 拒（可进入既有平仓校验） |
| R10-A9 | 手工/策略边界 | 同一账号占用 90%：手工 OPEN 放行；策略实例 OPEN 被拒 | 手工不被 R-10 误拒；策略被拒；二者共用出口代码 |
| R10-A10 | 拒绝不占幂等键 | 被拒后用同一 `signal_id` 重试（先降低占用） | 第二次可正常执行，无 `DUPLICATE_ORDER` |
| R10-A11 | 配置校验/关闭 | 保存 `"0"`/`"1.5"`/`"abc"` → 422；保存 `null` 后开仓不再受该维度限制 | 合法/非法判定符合 INV-R10-13/14 |
| R10-A12 | 启动冻结与启停 | 启动实例后新增更高/更低版本；停止/重启；新建实例 | 运行实例与重启实例值不变；新实例用新版本值；DB `risk_limits` 可查 |
| R10-A13 | 审计完整性 | 触发 A2 后查库 | `risk_events(rule=R10_SYMBOL_MARGIN)` 与 `audit_log(action=strategy.order.risk_rejected)` 均存在，detail 含 ratio/limit/分子/分母 |
| R10-A14 | 多实例隔离 | A 实例超限、B 实例未超限，同账号 | B 正常下单；A 拒绝 |
| R10-A15 | status 字段 | 触发 A2/A3/A4 | `trade.order.status` 含 `status=ERROR,error_code,risk_rule,risk_detail,msg` |
| R10-A16 | 默认值生效 | 旧版本无 `params.risk` 启动实例 | `risk_limits` 为 0.30/0.90 且生效 |

**执行入口**：后端定向 pytest（新增 `tests/test_risk_margin_guard.py` 等，加入 `scripts/agent/regression-r1a.txt`）→ `bash scripts/agent/test.sh r1a`；批次门禁 `bash scripts/agent/test.sh r0`；S-08 E2E 用 `bash scripts/test/run_e2e.sh npx playwright test tests/e2e/strategies.spec.ts`（新增 spec 由 test 建）；DB 证据用 `SELECT rule,severity,detail FROM risk_events WHERE rule LIKE 'R10_%' ORDER BY id DESC LIMIT 5;` 与 `SELECT action,detail FROM audit_log WHERE action='strategy.order.risk_rejected' ORDER BY id DESC LIMIT 5;`。

#### 8.2.11 风险与缓解

- **保证金率为近似值**：`instrument_registry` 的 `margin_rate` 是估算（§8.5 #6），可能偏松/偏紧。缓解：审计与 UI 标注“估算”；上限可配置；后续接入柜台真实保证金率时只替换数据源，不改裁决逻辑。
- **默认启用可能拒绝旧策略**：旧版本无配置时按 30%/90% 生效。缓解：发布说明；需要兼容可显式设 `null`；不允许“无配置即放行”（违反 fail-closed）。
- **市价单依赖行情**：无行情即拒绝，可能影响开盘瞬时下单。缓解：与保护单同口径（120s）；错误文案提示等待行情恢复；这是设计接受的保守取舍。

### 8.3 批次落地

> 排期沿用 §2：B0/B1 → A →（B 与 C1 并行）→ C2 → D。批次编号 `W12-B0/B1/A/B/C1/C2/D`；契约/验收编号引用 §8.1（C/V）与 §8.2（INV-R10/R10-A）。

#### 8.3.1 批次表

| 批次 | 范围（契约编号） | 接口依赖 | 可并行点 | 硬门禁 | 交付物 |
|---|---|---|---|---|---|
| **W12-B0**（已执行） | 账本同步、§7 冻结、E2E 骨架 | 无 | test 骨架与 product 冻结并行 | 范围冻结通过 | §7；B-012/B-015 状态同步 |
| **W12-B1**（本页） | §8.1 C01–C21（含 C06b）、§8.2 R-10 全量 | 无（设计） | 契约与 R-10 可同页评审 | **主 agent/用户确认本页；C/INV/R10-A 编号冻结；无阻塞待确认** | 本设计页冻结；§8.4 结论 |
| **W12-A 基础包** | C01、C02、C03、C04、C05、C06、C06b；B-012 信号接线（前端调用 `trading.startStream()` 并接 `signal.outcome`） | 无（C02 的发布双写依赖现有 `_ScopedBus`/trade_gateway/strategy_core） | 后端 lane（C01/C02 双写与鉴权 → C03/C05 → C06/C06b）与前端 lane（身份展示、SSE 重订阅、挂单卡）在契约冻结后并行；联调需后端端点先合入 | F-11 双用户越权测试 PASS；SSE 6s 断言；`npx vue-tsc -b`；S-01/S-11/S-12 E2E；F-11 独立 reviewer | 后端端点+定向 pytest；前端 store/页面；E2E spec；越权与 6s 证据 |
| **W12-B 交易包** | C07、C08、C09；S-03/S-04/S-06 前端消费既有端点（无新契约） | C03（挂单列表）、C06b（成交详情）；R-10 不参与（平仓/保护单豁免） | 保护单后端（C07–C09）与前端表单/K 线拖线并行；S-03/S-04 与 A 的确认框修复可交叉，但只改本批文件 | 交易高风险独立 reviewer；OCO 组事务回滚测试；真实触发/成交 BLOCKED 有记录；`vue-tsc` + B 场景 E2E | 保护单校验/OCO 端点+测试；前端保护单页与详情页拖线；S-05/S-06 E2E |
| **W12-C1 回测/结算** | C16、C17、C18、C19、C20、C21；**C1-0**：`strategies.current_version` + `strategy_instances.risk_limits` migration（只加列/回填，不暴露切换 UI） | C19 依赖 `current_version` 列（C1-0）；C21 依赖 `empyrical-reloaded` 装包+重建镜像 | 回测 lane（C16/C17/C18）与结算 lane（C20/C21）完全并行；C1-0 先于 C19 | 指标与已知值比对 PASS；日期范围过滤 PASS；上传识别 PASS；C1 E2E；`vue-tsc` | migration；回测分页/分组；结算 import-auto/equity-curve；指标 pytest；C1 E2E |
| **W12-C2 策略/风控** | C10–C15；R-10（INV-R10-1..16、R10-A1..A16） | C05（拒绝事件的订单状态通道）、C02（信号 owner 频道，用于 S-08 展示，可选）；C1-0 列 | C2-1 策略契约（C10–C15）与 C2-2/3 R-10 后端可并行；前端策略详情（版本+风控）串行依赖后端；C2-4 UI/E2E 最后 | **B1 冻结节未通过前，C2 不实现 R-10，也不实现依赖 `current_version` 的 C11/C12/C13**；R-10 pytest 矩阵全绿；审计证据；高风险 reviewer；S-08 E2E | 策略契约端点+引用保护；R-10 配置/冻结/守卫/审计；前端策略详情；R-10 测试与 S-08 E2E |
| **W12-D 冻结复验** | 12 场景全量 | 全部批次 | 无（串行门禁） | R0/R1b 各一次；12 场景 E2E 全绿或 BLOCKED 有批准；用户复验 | 复验证据；遗留 BLOCKED 清单 |

#### 8.3.2 B-012 与 S-07 的归属

- **W12-A 负责信号接线**：在总览/详情挂载 `trading.startStream()`，订阅 `signal.outcome.owner.<me.id>`（经 C02），把 `signal.outcome` 渲染到前端；B-012 的 tick/信号断言在 A 批次内复验。
- **S-07 只消费**：成交详情（C06b）、K 线标记（C06 的 `contract/start/end`）与信号事件的前端消费在 B 批次完成；S-07 **不重复实现** SSE 接线、不改发布端。若 A 批次信号未接线完成，S-07 只验详情/标记，不把信号缺失判为 S-07 代码失败。
- **编号纪律**：B-012 信号缺口归 A/S-07/R-15，不新增 F 编号（沿用 §7.4）。

#### 8.3.3 每批硬约束流程（沿用 wave 矩阵）

1. 实现前 1 页设计（引用本页 C/INV 编号与本批范围）。
2. 只改本批范围；跨批改动必须先拆批或回主 agent。
3. 受影响测试（T0/T1a）+ 本批场景 E2E 一次；R0/R1 只在批次门禁或 D 跑一次。
4. reviewer 只审本批 diff；高风险批次（A 的 F-11、B 的交易/保护单、C2 的 R-10/策略版本）必须独立 reviewer。
5. 每批最多 2 轮修复；第 2 轮后只修 P0；范围失控则拆场景，不延长批次硬改。
6. 外部不可得记 BLOCKED（真实触发/成交/B-007），不得写成 PASS。

### 8.4 开放问题

> 原则：能在现有代码/§7 需求内决定的，直接给结论和依据；只有会改变范围/契约且无法自行裁决的才列为需用户决策。**本页无阻塞 B1 冻结的事项。**

#### 8.4.1 已定结论（附依据）

| 编号 | 问题 | 结论 | 依据 |
|---|---|---|---|
| D-B1-1 | 手工单是否受 R-10 | **不适用**：`instance_id="manual"` 不评估 R-10；仍受出口既有权限/锁仓/对账/平仓快照规则 | 见 §8.4.2 |
| D-B1-2 | S-05 弹窗是否内嵌 K 线 | **详情页 K 线拖线、弹窗只做表单**；弹窗不渲染 K 线画布 | `inventory.md §六 S-05` 末句“K 线拖线在品种详情页完成，不在弹窗内预览”；§7.3 #6 建议；本任务裁决。§六同节“弹窗内嵌预览”文字按本结论作废，不回改 §7 |
| D-B1-3 | 部分成交能否改价/改量 | **不允许**（`PARTIAL` → 409 `ORDER_NOT_AMENDABLE`）；已成交部分不可回滚，避免总量语义歧义 | §7.3 #2 未定；C05 以安全侧定稿；后续如需放开另立设计 |
| D-B1-4 | 策略实例订单能否改价/改量 | **不允许**；策略单只允许撤单 | 改单会绕过策略逻辑，策略无法感知；C05 |
| D-B1-5 | 结算“文件上传”是否 multipart | **不做 multipart**；前端读取文件文本后调用 `import-auto`/既有导入端点 | 文件量小；复用现有解析与审计；避免新上传通道/临时文件安全面；C20 |
| D-B1-6 | 回测品种分组来源 | 后端按近 20 日日均成交额计算 `liquidity_tier`；缺失 UNKNOWN、默认不选 | S-09 要求高+中默认；现无分组数据；C18 |
| D-B1-7 | admin 列表默认范围 | **默认 mine**；`scope=all` 或 `owner_id` 才扩展 | S-08/S-11/R-13 “admin 不混显他人”；C10/C16 |
| D-B1-8 | 自动导入结算 | **后置/探索**，不计入本轮通过判定（2026-11-19 实测当前不可行：SimNow 7x24 前置 `ReqQrySettlementInfo` 连续 9 天 `ErrorID=0` 无 `Content`；保留手动导入/快照，恢复需正式柜台或外部结算单，`backlog.md B-018`） | §7.2 S-10 已明确；C20 表末行；`inventory.md §8.10` |
| D-B1-9 | 成交详情主键 | 用 DB `Trade.id`，不用柜台 `trade_id` | `trade_id` 跨账号可重复（`models.py` 唯一约束为 `(account_id, trade_id)`）；C06b |
| D-B1-10 | 版本切换是否影响运行实例 | **不影响**：`current_version` 只是新建实例默认指针；实例版本创建时固定 | S-08 版本语义 + B-016 实例账号/版本绑定；C12 |
| D-B1-11 | 删除策略能否依赖 ORM 级联 | **禁止**；必须显式检查实例/回测引用后再删 | `models.py` 外键 `ondelete=CASCADE`，直接删会级联删实例；C14 |
| D-B1-12 | R-10 保证金率来源 | `common.instrument_registry.get_instrument(symbol)`（内置/目录近似值）；不读 PG `instruments` | 代码事实（见 §8.5 F-B1-6）；本轮不新增柜台保证金率接入 |

#### 8.4.2 手工单与 R-10 的边界（定稿，不留实现裁决）

- **结论**：R-10 只约束**策略实例**的开仓委托；手工单不受 R-10 约束，也不写 R-10 审计。
- **理由**：
  1. R-10 配置属于策略版本（`params.risk`），手工单没有版本、没有 `capital_slice` 分母；
  2. `manual_order.py` 现有口径明确“人工优先，不过策略风控”，紧急人工决策不应被策略配置绑住；
  3. 若要求手工单受账号级保证金上限，需要新增账号级配置、账号权益分母与独立的账号风控模型，属于**新需求**，不能在 C2 由实现角色发明。
- **共同边界**：手工单与策略单仍走同一 `_consume_orders` 出口与同一 `margin_check` 注入点；守卫对 manual 返回 `not_applicable`，对策略 OPEN 返回 `allow/deny`。手工单继续受当前出口规则：账号激活、`live_enabled`（§8.3）、对账/同步完成、锁仓拦截、平仓柜台快照（W2-13）。
- **验收断言**：
  - R10-A9：同一账号占用 90% 时，手工 OPEN 放行、策略实例 OPEN 被 `R10_SYMBOL_MARGIN`/`R10_TOTAL_MARGIN` 拒绝；
  - 手工单被 R-10 拒绝的路径**不存在**：断言手工单无 `risk_events(rule LIKE 'R10_%')` 与 `audit_log(action='strategy.order.risk_rejected')`；
  - 实现不得为手工单“顺手”加默认上限或借用 `settings.initial_capital` 当分母。

#### 8.4.3 需用户决策（不阻塞 B1 冻结，不阻塞 C2 策略单实现）

| 编号 | 待决事项 | 默认执行 | 若用户否决的最小变更 |
|---|---|---|---|
| Q-B1-1 | R-10 默认阈值 30%/90% 是否符合预期 | 用户 2026-11-11 确认 30%/90%；策略版本可覆盖两个参数；手工单不限制 | 只改默认常量/文档，不改裁决逻辑（≤0.5 天） |
| Q-B1-2 | 是否也要“账号级”保证金上限（覆盖手工单+多策略合计） | 本轮不做；R-10 仅策略实例 | **另立批次/设计**：新增账号风控配置、分母=账号权益、手工单守卫；预估 +1–2 天，需新 migration 与高风险 reviewer；不塞进 C2 |

### 8.5 事实校正表

> 判定：以代码与运行行为为准（AGENTS 硬性约定 #8）。本表只记录冲突与影响，不回改 §7，不按过期文档“修复”代码。

| 编号 | 文档事实 | 代码事实 | 影响 | 以何为准 |
|---|---|---|---|---|
| F-B1-1 | S-11/§8.1 要求 `/me` 返回 `id` | `router/auth.py:199-206` 只返回 `username/role/live_enabled` | C01 待实现；前端“我的账号”判定目前无 `me.id` | 以需求为准（待实现），现状描述以代码为准 |
| F-B1-2 | 文档写“`TradeAccountView` 补 `owner_id`” | `account_service._to_view:94-114` 已返回 `owner_id`；`frontend/src/api/accounts.ts` 已声明 | 后端无需新增；只修前端“使用中”判定（`AccountsView.vue:492-493` 仅用 `is_active`） | 以代码为准：已满足，改前端 |
| F-B1-3 | S-11 要求用户列表不显示 `#ID` | `UsersView.vue:243` 仍渲染 `#{{ user.id }}` | A 批次前端待修 | 以需求为准（改前端） |
| F-B1-4 | F-11 要求 SSE 按 owner/account 隔离 | `router/stream.py:11-13` 注释自认未修；handler 未注入 `user`；白名单含全局 `trade.fill` 等 | C02 待实现；当前任何登录用户可收全局频道 | 以代码为准：未修 |
| F-B1-5 | 文档未说明发布端维度 | `trade.fill` 已由 `_ScopedBus`（`trade_gateway.py:1158-1169`）补 `account_id`；`trade.order.status` payload 含 `account_id`；`signal.outcome` payload 无 `owner_id`（`strategy_worker._outcome_payload`） | C02 双写可复用 fill/status 的账号字段；`signal.outcome` 必须新增 `owner_id` | 以代码为准 |
| F-B1-6 | 易被理解为保证金率读 PG `instruments` | `common/instrument_registry.get_instrument` 只读内置 `_SPECS` + `instrument_catalog.json`，**不读 PG** | R-10 用近似保证金率，审计/UI 必须标注“估算”；精度风险见 §8.2.11 | 以代码为准（R-10 按 registry） |
| F-B1-7 | 文档假设“当前版本”可切换 | `strategies` 无 `current_version` 列；`add_version` 把 `strategy.code/params_schema` 更新为最新版本 | C11/C12/C13 与 C1-0 migration；切换需同步顶层字段 | 以代码为准 |
| F-B1-8 | 文档未提删除级联风险 | `models.py` 中 `Strategy.versions` 与 `StrategyInstance.strategy_pk` 均为 `ondelete=CASCADE`；直接 DELETE 策略会删实例/版本 | C14 必须显式引用检查，禁止依赖级联 | 以代码为准 |
| F-B1-9 | S-08/S-11 要求 admin 不混显他人 | `strategy_service.list_strategies` 对 admin 不过滤；`backtest._can_see` admin 全可见 | C10/C16 的“默认 mine”是行为变更，前端需同步筛选 | 以需求为准（实现 C10/C16） |
| F-B1-10 | 文档写 `GET /orders?open` | `trading.py:316-343` 只有 `status` 过滤，无 `open` | C03 待实现 | 以代码为准 |
| F-B1-11 | 文档要求改价/改量、单笔详情、OCO 组更新 | 代码无 amend、无单笔详情、无 OCO 组端点；保护单 create 未校验持仓/相对价（`protective_order_service.py:110-180`） | C05/C06b/C07–C09 待实现 | 以代码为准 |
| F-B1-12 | 文档要求合约级行情触发（F-83） | 当时 `trade_gateway._tick_from_snapshot` 用 `_symbol_of(contract)` 读 `md:last:{symbol}`；F-83 已改合约级确认，F-80 起经 `QuoteSnapshotReader` 选源（LIVE 本账号 CTP） | §8.1.6 的合约确认边界；永久口径见 `inventory.md §8.8` | 已闭环（B 批 F-83 PASS；F-80 分源已提交 `4dfdb60`） |
| F-B1-13 | 文档要求结算权益曲线/指标 | 代码只有 CTP/CSV 文本导入与列表；`equity` 存于 `settlements.diff_summary.equity`（`settlement.py:200-223`）；无 equity-curve/metrics/import-auto | C20/C21 待实现；指标需新依赖 | 以代码为准 |
| F-B1-14 | R-08/S-06 要求删除移动止损入口/参数 | `protective_orders.py` 仍接收 `trailing_mode/trail_distance`；`ProtectiveOrder` 列保留；`trade_gateway` 仍有 `advance_trailing_stop` | 本轮删 UI 入口与新请求传参（C07 对非 NONE 新请求 422）；旧数据不迁移、可读可撤；不做列删除 migration | 以设计 C07 为准（代码保留兼容，UI/新请求收敛） |
| F-B1-15 | 设计初稿曾考虑把 R-10 冻结写入 `strategy_instances.state` | `save_state`（`strategy_service.py:787-800`）整体覆盖 `state`，会冲掉风控快照 | 必须用新增列 `strategy_instances.risk_limits`（§8.2.7） | 以代码为准 |
| F-B1-16 | 文档可能把 R-10 混入现有 `RiskEngine` 规则 R01–R08 | `domain/service/risk_engine.py` 只有 R01–R08，无保证金占比；`manual_order.py` 明确不过策略风控 | R-10 用独立 `R10_*` 错误码与出口守卫，不复用/改写 R01–R08 | 以代码为准 |

### 8.6 B1 结论

#### 8.6.1 关键决策（冻结）

1. **契约冻结**：C01–C21（含 C06b）为批次 A/B/C1/C2 的唯一 API 契约来源；实现不得新增同义端点。
2. **F-11 作用域频道**：SSE 只允许 `*.acct.<account_id>` / `*.owner.<owner_id>` 与公共行情频道；全局交易频道对 SSE 关闭；发布端双写，内部消费者不变。
3. **挂单 amend 两段式**：撤单确认后才重下；未确认 504 不重下；PARTIAL/策略单禁止 amend。
4. **策略版本语义**：`current_version` 是默认版本指针；实例版本创建时固定；删除受实例/回测引用保护；删除策略禁止依赖 ORM 级联。
5. **R-10 边界**：策略实例专用；分母 `capital_slice`；配置随版本、启动冻结到 `strategy_instances.risk_limits`；手工单不适用；平仓/保护单豁免；缺失数据 fail-closed。
6. **S-05 定稿**：详情页 K 线拖线、弹窗只做表单。
7. **结算**：手动导入必做（文本上传，不做 multipart）；`equity-curve` 后端算 12 项指标；自动导入后置。

#### 8.6.2 仍需用户决策

- Q-B1-1 默认阈值 30%/90%（用户 2026-11-11 已确认；策略可改，手工不限制）。
- Q-B1-2 是否新增“账号级”保证金上限覆盖手工单（默认不做；若做另立批次）。
- 除上述两项外，**B1 无阻塞项**；可直接进入 A 批次。

#### 8.6.3 首批实现顺序（建议）

1. **A-0**：C01（`/me` 加 `id`）+ 前端“我的账号”判定 + UsersView 去 `#ID`（最小、无高风险）。
2. **A-1**：C02 后端（SSE 作用域鉴权 + 三个频道双写）+ 双用户越权测试；随后前端改作用域频道并按账号切换重建订阅（F-11 高风险 reviewer）。
3. **A-2**：C03（`open` 过滤）→ C05（amend）→ C06/C06b（成交列表字段/单笔详情）。
4. **A-3**：前端挂单卡/成交详情/K 线标记消费；跑 S-01/S-11/S-12 E2E 与 B-012 信号 6s 断言。
5. **B**：C07–C09 保护单校验与 OCO 组 → 前端表单/拖线 → S-05/S-06 E2E。
6. **C1-0**：migration 两列（`current_version`、`risk_limits`）先落地；再并行回测（C16–C19）与结算（C20/C21）。
7. **C2**（B1 冻结节通过后）：C10–C15 策略契约 → R-10 配置/启动冻结 → 出口守卫/审计 → 前端策略详情/R-10 提示 → R10-A1..A16 + S-08 E2E。

#### 8.6.4 主要风险

- **F-11 双写窗口**：发布端与前端切换期间可能短暂收不到事件；缓解：先部署双写（全局+作用域），再切前端；回滚只切前端。
- **amend 竞态**：撤单与成交竞态导致 `CANCEL_NOT_CONFIRMED`；已定义不重下与 504，前端刷新提示。
- **R-10 近似保证金率**：可能误拒/漏拒；审计标注估算，上限可配；柜台真实值接入后只换数据源。
- **默认启用 R-10**：旧策略可能被拒；发布说明 + `null` 关闭；不得改为静默放行。
- **OCO 组事务**：两腿必须同事务；实现若拆两次 PATCH 会破坏原子性（reviewer 重点）。
- **策略删除级联**：必须显式检查引用；禁止 `DELETE` 直删（P0 数据丢失风险）。
- **依赖重建镜像**：`empyrical-reloaded` 加入 `backend/pyproject.toml` 后按硬性约定 #2 重建镜像再验 import。

**B1 验收统计**：共享契约 22 条（C01–C21，含 C06b）、契约验收 10 条（V01–V10）、R-10 不变量 16 条（INV-R10-1..16）、R-10 验收 16 条（R10-A1..A16）、批次 6 个（B0/B1/A/B/C1/C2，另有 D 门禁）。

## 9. 执行记录

### W12-A 基础包（2026-11-10）

- **结论**：代码门禁 PASS；4 场景 + F-11 PASS；真实成交/订单/信号事件 BLOCKED。
- **场景**：S-01 当前挂单/撤单/改价改量、S-02 五档/高低/亮色/F-72、S-11 身份/唯一使用中、S-12 404/错误/SSE 重试均通过定向 E2E；证据 `backend/data/acceptance/20261110/w12-a-gate/`。
- **F-11**：SSE 作用域频道 + 双写；未登录 401、越权 404、全局交易频道 400；双用户隔离与真实 Redis 往返 PASS；独立 reviewer 通过。
- **F-71/F-72**：TQSDK `highest/lowest/average` 映射修正，真实 `md:last` high/low/avg 有值；夜盘分时 21:00 bars 填充 + tick 接续 PASS。
- **C05 并发**：新增 `order_amend_intents` 部分唯一索引租约，双击/并发 amend 只允许一次重下；迁移 head `c0a1b2c3d4e5`；R1a 411 / R1b 290 / 定向专项 PASS。
- **B-012**：tick 6s/无前缀 PASS；信号接线到 store（fixture）PASS；真实 `signal.outcome` 已由 probe 在 18:12 验证 PASS；真实成交/订单事件仍需 B-002/B-006 平仓复核。
- **遗留**：真实柜台撤单/改单/成交未验；`strategy_core`/`trade_gateway` 旧进程需在部署窗口重启；跨 owner admin 切换入口需 product 决策；R-10 待 C2。
- **下一步**：W12-B 交易包（S-03/S-04/S-05/S-06/S-07）与 C1 可并行启动。

### 探针与 UI 追溯（2026-11-10）

- **B-001 撤单**：PASS（331：SUBMITTED→CANCELLED）。
- **C05 改单**：PASS（202；旧单 CANCELLED；新单出现并撤销）。
- **双写**：PASS（独立探针 331：`trade.order.status.acct.331` 9 条、`trade.fill.acct.331` 2 条，全局同步）。
- **B-002/B-006**：实际已成交（rb2701 3036、IF2612 4036.6），但探针“下单后立即查列表”误记 `order_not_created`；已改为按 `signal_id` 等订单并成交后立即平仓，明早 09:20 331 复测/清理。
- **signal**：旧版假 SIM 账号会触发 CTP worker -11，已废弃；新版复用 admin 318、不建账号，18:12 PASS（owner/global 频道、owner_id 正确、无 trade.order）。
- **318 4097 根因**：318 为 7×24 前置 `40001`，仅服务 16:00–次日 09:00；09:10 后属窗口关闭，不是 F-114/代码失败。日盘探针已默认 331。
- **UI 追溯验收**：A UI 返工完成。UsersView 4 弹窗错误移入弹窗内且提交中禁遮罩/ESC/关闭；侧栏去掉 P1；分时平盘/缺失昨收灰色；改单确认补合约/方向/开平/数量/价格；挂单卡首次 loading。ui 签收 + test 独立复验 PASS（`w12-a-ui-acceptance/`）；F-72 外部 tick BLOCKED。账号删除确认、账号列表行化、admin 跨 owner 切换移出 A，列入后续 UI 债。
- **探针记录**：`ats-probes/logs/20261110/{signal,dual-write,day-trade}/`；项目仓库不保存探针脚本。

## 10. B/C1 执行与直接真实验收（2026-11-11）

- **代码状态**：B/C1 最终已提交 `7210f1d`（`f5f4d36`/`c374bdd` 为过程提交，不作最终 hash）；trade_diff 修复随批次提交。
- **门禁**：B/C1 后端 reviewer、UI、test、最终 **R0 1489 passed**。
- **B-002**：331 rb2701 LONG 1 手实际开仓 FILLED（均价 3043），系统平仓 FILLED（均价 3042），最终 0 仓/0 活动单。
- **B-006 CFFEX/INE**：331 IF2612 开仓 FILLED（4037.2）/平仓 FILLED（4038）；sc2612 INE 开仓 FILLED（606）/平仓 FILLED（605.5）；最终 0 仓。
- **S-05/S-06 保护单**：331 rb2701 LONG 1 手均价 3046；STOP_LOSS 3044 **真实触发 FILLED**，TAKE_PROFIT 3048 **OCO 自动 CANCELLED**；保护单自动平仓订单 FILLED；单腿 PATCH 与 OCO 整组 PATCH 均 200 并读回；最终 0 仓/0 保护单。
- **当前状态**：331 positions=[]、活动单 0、ARMED 保护单 0；318 active。
- **B-012/双写**：tick/信号 PASS；331 `trade.order.status.acct` 3 条 + `trade.fill.acct` 2 条，全局同数，正式双写捕获 PASS。
- **C1**：migration、C16–C21、前端 E2E 7/7、旧 backtest 1/1；不依赖开盘。
- **E2E 命名**：已去掉任务号前缀，改为场景名。
- **历史 A1 设计页**：引用迁移后删除，git 历史保留。
- **证据**：`backend/data/acceptance/20261111/protective-trigger-direct/`、`b-c1-gate/`、`b-c1-final-r0/`、`w12-b-backend/`、`w12-c1-backend/`、`w12-c1-frontend/`、`w12-b-frontend/`。

## 11. C2 执行记录（2026-11-11）

- **状态**：**DONE**——功能/UI/test PASS，代码已提交 `e0cf3d1`；该时点 D 批未开始（后续见 §12 W12-D 门禁 PASS）。
- **R-10**：默认单品种保证金占比 **30%**、总持仓占比 **90%**；策略版本可覆盖两个参数；手工单不受 R-10 限制；设计页已按此修改（§8.2 默认值已正确，保持不变）。
- **门禁**：backend 定向 **85 passed**；r1a **495** / r1b **392**；正式 E2E `strategies.spec.ts + strategies-risk.spec.ts` **8 passed**；新增 `frontend/tests/e2e/strategies-risk.spec.ts`（4 用例）。
- **UI 复签**：5 个 P1 闭环 PASS；P2 D1/D2/D3（STOPPED toast/说明、USER 类型英文）仅记录、不阻塞，已入 `backlog.md` UI 债。
- **S-08/R-01/R-09/R-10**：实现与验收 PASS，已提交 `e0cf3d1`，状态 DONE；D 批复验。
- **D 批**：C2 提交时未开始（后续见 §12：W12-D 全量门禁 PASS）；内容为全量门禁 + 12 场景复验。

## 12. W12-D 全量门禁 + F-10 人工平仓异步（2026-11-12）

- **W12-D 状态**：**DONE（门禁）**。R0 **1661 passed**、R1b **421 passed**；全量 E2E **96 passed**。
- **原 BLOCKED 项**：2 项 `market_quotes`（114/160）已在非交易时段外复跑 **PASS**；**F-72 夜盘分时 2026-11-12 22:08 复跑 PASS**（1 passed）——21:00 时历史 1m bars 不足 60 根的 TIME-BLOCKED 已解除；D 批无已知 E2E 失败。
- **F-10 人工平仓异步**：**DONE/PASS**（UI/任务/定向 E2E PASS + 真实 CTP PASS）。
  - 已实现：`manual_close_tasks/legs/attempts`；`POST /api/trading/close-tasks` 202；网关后台 5 次真实失败 / 30 分钟总时限；任务完全隐藏；失败仅 toast 品种+剩余手数；不自动撤单；持仓表 4 列 + 后端 `float_pnl`；定向 E2E 4 passed。
  - **真实 CTP（2026-11-12）**：SimNow 331 实盘仿真 rb2701 开 1 手 @3027 **FILLED** → `POST /api/trading/close-tasks` **202** → 平仓 **FILLED @3025** → 331 持仓 1→0，任务 **COMPLETED**；重复提交 409 `CLOSE_NOT_AVAILABLE`，无第二笔委托；不自动撤单；清理后 318 active。
  - **switch-preflight 修复后真实验证**：318 有 2 个 BROKER 持仓时返回 2/available=true。
  - **UI 签收 PASS**；证据 `backend/data/acceptance/20261112/f10-real-ctp/`、`f10-ui/`、`f10/`。
- **总览持仓只读 + F-03（2026-11-12，已提交 `83f3832`）**：
  - 总览持仓表移除行内平仓/操作列，只读 4 列；点击持仓行进入 `/market/:symbol`；平仓只在详情页 `OrderPanel`。
  - F-03：详情页平仓按实际持仓合约（`heldContractsOf`/`closeContracts`），多合约可显式选择、确认时固定；开仓仍按行情合约；不再显示可平量数字。
  - 门禁：前端 `vue-tsc` 通过、全量 Vitest **250 passed**、定向 E2E **15 passed**；截图/断言证据 `backend/data/acceptance/20261112/dashboard-no-inline-close/`。
  - **已提交 `83f3832`；F-03 CLOSED/DONE。**
- **本地遗留已修**：UI P2、F-22/23/24/25/28/98/99/101/107、F-07/08/12/13/14/31/32/56/60/P2-07/08/15 等已随 `021a050`（后端）/`83f3832`（前端）提交。
- **仍外部/设计**：B-013（F-114 窗口边界）DONE/PASS；B-007/B-008 BLOCKED；F-100/F-103 本地 DEFERRED、云部署前升 OPEN；**F-80 已提交 `4dfdb60`，reviewer/UI PASS；F-18 13:30、B-013 16:00 PASS**（`inventory.md §8.8/§8.9`）；F-97/F-102 已随 D 批 `021a050` PASS；**F-03 已提交 `83f3832`（CLOSED/DONE）**（平仓按实际持仓合约、不显示可平量；总览无行内平仓）；F-09 已按 B 口径实现（真实 CTP 只减仓路径已随 F-10 验证；**2026-11-13 K-07 文档口径已统一，F-09 CLOSED**）。
