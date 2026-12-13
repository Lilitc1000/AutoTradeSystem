# 功能基线台账

> 用户只需要看「一、用户任务场景验收」；技术条目是开发/测试附录，不需要逐条裁决。
> 场景结论只需写：`像` / `不像（哪里）` / `缺什么` / `严重度`。
> 截图路径：`/tmp/opencode/ats-screens/`（Windows：`\\wsl.localhost\Ubuntu\tmp\opencode\ats-screens\`）。
> 简称：`GS`=`global-shell-20261105-2230`；`AL`=`pages-accounts-login-20261106-0029`；`PR`=`pages-rest-20261106-0112`。

## 一、用户任务场景验收（你只看这一层）

> 状态口径：`DONE`（有 E2E/命令证据并签收）/ `PARTIAL`（代码/门禁过，真实链路或清场待定）/
> `BLOCKED`（外部条件）/ `OPEN`（未实现）/ `DEFERRED`（非本轮）。**以证据判定，不以“代码已提交”代替。**

| ID | 场景 | 我要的体验 | 当前实际（2026-11-12） | 状态（DONE / PARTIAL / BLOCKED / OPEN） | 关联技术条目（开发用） |
|---|---|---|---|---|---|
| S-01 | 登录 / 切换交易账号 | 登录后显示我的名称，不显示 ID；切换账号后资金、持仓、行情跟着变 | 已交付：界面只显示 `username`/账号 `name`；当前挂单卡、撤单/改价/改量、成交动态（状态中文、可点详情）已实现；SSE tick ≤6s。W12-A 已提交 `6d66773`；A UI 返工并签收 | **DONE**（A 门禁 PASS + UI 签收）；真实成交事件剩余复核归 B-002/B-006 | accounts#1-4、global-shell#4/#7；R-13/R-15/R-19、F-11/F-69/F-78 |
| S-02 | 看行情 / 五档 / K 线 | 列表和详情能看到实时价格、五档、K 线，并知道数据是否新鲜 | 已交付：tick、五档对齐、最高/最低有值、价格涨幅留空格、亮色主题、夜盘分时左侧；F-71/F-72 PASS。W12-A 已提交。**2026-11-20 显示修复已提交**：`227ab1d`（sparkline 1970、SIM 拒绝 CTP tick 覆盖 TQ、tooltip 去重、卡片等高）与 `9266aee`（分时 tick 按分钟聚合、列表跨日/Sparkline 过滤）；真实行情 lane `market_quotes` 5 passed；长稳 `20261120/{keepalive,worker}-soak-real` PASS | **DONE**（A 门禁 PASS；2026-11-20 显示修复/长稳证据补充，不改场景判定） | market#7 等、market-symbol#1-6；F-18/F-43/F-70/F-71/F-72；`20261120/*` |
| S-03 | 开仓（多 / 空） | 选方向、价格、手数，确认后可靠提交；失败时告诉我原因和下一步 | 已实现：确认框 teleport+居中（F-65）、数量 −10/−5/+5/+10、失败提示友好；开仓仍按行情/当前合约。**W12-B 已提交 `7210f1d`**；真实下单 PASS | **DONE**；331 rb2701 实际开仓 FILLED 3043（B-002） | market-symbol#10-13；F-65/R-07、B-002 |
| S-04 | 平仓（多 / 空） | 多单能平多、空单能平空；误操作有确认；提交不阻塞 | **当前交互（2026-11-21 三键）**：平仓只在详情页 `OrderPanel`（三键：买开/卖开/平仓；平仓方向单边自动定向、双边由用户选择，确认框居中、确认后立即关闭）；按**实际持仓合约**报单（`heldContractsOf`/`closeContracts`），多合约可显式选择、打开确认框时固定合约，开仓仍按行情合约；**不显示可平量数字**（F-10 用户口径）；平仓走 `POST /api/trading/close-tasks`（202 + 后台任务），受理后 ≤3s toast「`{contract} 平仓已提交`」，失败只 toast 品种+剩余手数并提示重试/到总览处理挂单、不自动撤单。**总览无行内平仓**：持仓表只读 4 列，点击行进入详情。W12-B 已提交 `7210f1d`；真实平仓 PASS；F-10 DONE。**F-03 已提交 `83f3832`**（vue-tsc 通过、全量 Vitest 250 passed、定向 E2E 15 passed） | **DONE**（S-04 真实平仓 + F-10 真实 CTP）；F-03 CLOSED（`83f3832`）；331 rb2701 开 1 手 @3027 → 平仓 FILLED @3025、持仓 1→0、任务 COMPLETED；证据 `20261112/f10-real-ctp/`、`20261112/dashboard-no-inline-close/` | market-symbol#13/#23、dashboard#6/#8/#9；F-01/F-02/F-03/F-65/F-10 |
| S-05 | 挂止损 / 止盈 / 条件单 | 能挂止损/止盈，成交后能管理，触发可靠 | 已实现：不显示账号名、每行一字段、合约下拉、OCO 成组并更新止损/止盈价、K 线拖线二次确认、按 tick 精度、无持仓禁建（C07 409 `NO_POSITION`）；策略维护单 C08/C09 锁死 409 `PROTECTIVE_STRATEGY_MANAGED`。**W12-B 已提交 `7210f1d`**；保护单真实触发 PASS | **DONE**；331 rb STOP 3044 真实触发，TP OCO 撤销 | protective-orders#4-13；R-12/F-67/F-83 |
| S-06 | 更新止损价（替代移动止损） | 价格上涨后把止损移动到附近支撑位 | 已实现：删除移动止损入口/参数（`TRAILING_DEPRECATED`）、「更新止损价」二次确认、失败保留旧值。**W12-B 已提交 `7210f1d`**；真实 PATCH 读回 PASS | **DONE**；单腿 PATCH 3034、OCO 组 PATCH 3035/3051 读回通过 | protective-orders#6-7；R-08/F-68 |
| S-07 | 看持仓 / 成交详情 / K 线买卖点 | 每笔成交可点开详情；K 线显示买卖点，点标记看同一详情 | 已实现：成交详情弹窗、K 线买卖标记、hover/点击同详情、按当前周期定位。**W12-B 已提交 `7210f1d`**；真实成交事件已捕获 | **DONE**；B-002/B-006 真实成交、B-012 双写 3 status/2 fill 已捕获 | dashboard#10/#17、market-symbol#15；R-06/R-15 |
| S-08 | 策略编辑 / 版本 / 启停 + R-10 | 像写代码一样编辑策略；能看/切换/删除历史版本；启停实例并看日志；策略级保证金风控 | 已实现：列表/详情分离、代码编辑器、版本查看/切换/删除（运行中禁止）、实例批量启停与日志、状态/类型中文化、策略级保证金风控；R-10 默认单品种 30%/总持仓 90%，策略版本可覆盖两参数，手工单不受限。**W12-C2 功能/UI/test PASS，已提交 `e0cf3d1`**；W12-D 门禁 PASS | **DONE**（功能/UI/test PASS；W12-D 门禁 PASS；本地遗留修复已随 `021a050`/`83f3832` 提交；P2 D1/D2/D3 仅记录） | strategies#3-20；R-01/R-09/R-10、F-53/F-22～F-25 |
| S-09 | 新建回测 / 选品种 / 看报告 | 从下拉分组选品种；表单填参数；看进度、报告、权益、买卖点 | 已实现：列表/详情分离、620 弹窗、品种分组下拉、参数 schema 表单、明细两 Tab、黄线/单根 K 处理、取消二次确认、轮询静默。**W12-C1 已提交 `7210f1d`**；C1 不依赖开盘 | **DONE**（C1 门禁 PASS；已提交） | backtest#2-20；R-02/R-03/R-04/R-11/R-18 |
| S-10 | 导入结算单 | 上传结算单文件，导入后看对账结果和差异 | 已实现：文件上传（不做 multipart）、按日后端指标（12 项）、权益曲线+日期范围、hover 公式、差异颜色按业务语义；W12-C1 已提交 `7210f1d`。**2026-11-19 补事实（仅适用 SimNow 7x24）**：当时 SimNow 7x24 前置 `ReqQrySettlementInfo` 2026-11-11～11-19 连续 9 天 `ErrorID=0` 无 `Content`，曾据此判自动拉取不可行。**2026-11-25 更新**：CITIC 真实账户已拉取到结算单内容并导入（`sections_status=parsed`）；第三批 `settlement_fetch_jobs` 队列 + `settlement_fetcher` 进程完成，所有有凭证账号服务端窗口拉取、登录只补拉；自动快照由 15:05 改为 **15:30**（覆盖国债 15:15 收盘，仍是快照非正式单）；列表支持分页/日期/账号筛选，默认当前激活账号，同账号同日有正式单时隐藏 `ctp:<id>` 快照（正式单优先）；SimNow 7x24 空内容按 `EMPTY` 处理（非失败，不代表所有柜台不可用）。历史行 `id=396`（11-11）`source_missing` 保留不删。自动拉取仍是扩展，**不改变本场景 DONE 判据** | **DONE**；B-007 按文本/CSV 处理（EXEMPT，不要求 Excel/PDF/专有格式）；自动拉取扩展 B-018 `PARTIAL`（代码/单次真实导入完成，真实 T3/R0/券商样例未做） | settlements#4-17；R-03/R-17、F-31/F-32/F-33；口径见 §8.10 |
| S-11 | 用户 / 权限 / 配额 | 建用户、改配额、禁用；建/编辑/激活交易账号；只看自己的数据 | 已交付：用户列表无 `#ID`、账号只显示名称、每用户唯一「使用中」、`/me` 含 `id`、SSE 跨用户隔离（F-11 PASS）。W12-A 已提交；A UI 签收 | **DONE**（A 门禁 PASS） | users#1-18、accounts#1-22；R-13/F-11/F-69 |
| S-12 | 错误恢复 / 提示 / 404 | 页面不存在有提示；失败提示友好且会消失；长操作能取消；刷新不闪 | 已交付：404 页、错误无 API 原文且 5s 自动消失、阻断类可关闭、弹窗内错误、提交中禁关闭、轮询静默。W12-A 已提交；A UI 签收 | **DONE**（A 门禁 PASS） | global-shell#14、login#4；R-14/F-34/F-42 |

### 你已明确指出的不符合项（已记录，验收后统一处理）### 你已明确指出的不符合项（已记录，验收后统一处理）

| 场景 | 你指出的问题 | 记录 |
|---|---|---|
| S-01 | 界面不能显示用户 ID/交易账号资金账号/前置，只显示名称 | U-04 |
| S-04 | 平仓不能平空头，严重 BUG | F-01（P0） |
| S-06 | 移动止损要能移动到新的支撑位，不是固定百分比/ATR | R-05 |
| S-08 | 策略要代码编辑器、单文件、历史版本切换/回滚 | R-01 |
| S-09 | 回测品种要下拉分组、不要 JSON 参数、弹窗宽度收小 | R-02/R-03/R-04 |
| S-10 | 结算单不要粘贴 CSV/文本，改文件上传 | R-03 |
| S-12 | 错误提示要友好、不显示 API 原文、会自动消失 | U-06/F-34 |

### 本轮录制后的补充需求（对应 backlog R-07～R-18）

| 场景 | 你补充的点 | 记录 |
|---|---|---|
| S-04 | 数量旁 5/10 是什么？是否有 −5/−10；弹窗应居中 | R-07；确认框视口外 F-65 |
| S-05 | 不显示交易账号名；每行一个字段；合约下拉；止损/止盈线在 K 线可拖动、二次确认、精度限制 | R-12 |
| S-06 | 不要移动止损，改为用户按当前情况手动更新止损价；策略同理 | R-08（替代 R-05 的旧方向） |
| S-08 | 列表/详情分离；代码编辑器、编译/运行检查、历史版本在左；列表条目直接启动/停止；策略保证金占比风控 | R-09/R-10 |
| S-09 | 回测任务列表/详情分离；交易明细拆列表+K线买卖点；买卖点颜色买红卖绿平灰文字白；黄线/单根K线查因 | R-11/R-18 |
| S-10 | 右侧卡片改权益曲线+回撤/盈亏比+日期范围；结算记录详情/每日自动导入探索；文件导入替代粘贴 | R-17 |
| S-11 | 用户 #ID 删除、保留创建日期；配额弹窗去用户名；账号只显示名称；两个“使用中”异常 | R-13/F-69 |
| S-01 | 动态不只 FILLED，要有开仓/平仓；状态中文化；成交详情 | R-15 |
| S-02 | 五档当前价/涨幅对齐；最高/最低 `--`；价格涨幅加空格；夜盘分时左侧缺失 | R-16/F-70/F-71/F-72 |
| S-12 | 404 图标居中+“页面不存在”；密码错误提示友好且自动消失 | R-14 |
| S-07 | 按之前说的成交详情 + K 线买卖标记 | R-06/R-15 |

### 已确认取舍（2026-11-06）

| # | 取舍 | 确认结果 |
|---|---|---|
| 1 | 策略运行方式 | 一个策略条目对应一个配置，支持多品种多周期；列表条目直接启动/停止（R-09） |
| 2 | 交易账号激活 | 每个登录用户只有一个当前激活交易账号（用户选择的那一个）；admin 不混显其他 owner 的 active（R-13） |
| 3 | 移动止损 | 由“更新止损价”取代；保护单和策略都可更新止损价（R-08） |
| 4 | 权益曲线 | 按日计算；只显示核心指标卡片，每个卡片鼠标悬浮显示指标说明与计算公式；指标见 R-17 |
| 5 | 数量快捷按钮 | 成对 −10/−5/+5/+10，数量整数（R-07） |
| 6 | 买卖点 | 买红、卖绿、平灰、文字白；平多/平空区分（图标或标签）（R-11） |
| 7 | 404 | 图标居中 + “页面不存在” + 返回总览（R-14） |
| 8 | 挂单 | 持仓区显示当前挂单，支持撤单/改价/改量；成交动态不混入挂单/撤单（R-19） |

**使用方式**

- 你只需在“你的结论”写：`像` / `不像（哪里）` / `缺什么` / `严重度`。
- 不需要看“关联技术条目”；它们只给开发定位。
- 交易类 S-03/S-04/S-05 的实际功能受对账 fail-closed 阻塞：界面可以先看，真实下单/平仓等修复后补验。
- 演示视频已录制，按场景 ID 对应文件名：
  - A 组 `/tmp/opencode/ats-videos/scenarios-a-20261106-1832/`：S-01、S-02、S-04、S-07、S-10、S-12
  - B 组 `/tmp/opencode/ats-videos/scenarios-b-20261106-1859/`：S-03、S-05、S-06、S-08、S-09、S-11
  - Windows：`\\wsl.localhost\Ubuntu\tmp\opencode\ats-videos\...`
- 视频是界面操作演示：S-03/S-04 未提交订单；S-05 测试保护单已撤销；S-09 回测任务/临时策略/用户已清理。B 组首次录制曾误绑真实账号，已删除测试保护单并用隔离假账号重录；最终视频不含交易提交。
- 视频含环境账号名称/资金账号/前置地址（S-09/S-11 尤甚），对外分享前需脱敏。

## 二、技术基线索引（开发/测试用，用户不用逐条看）

> 本表是 2026-11-06 生成时的时点快照；最新 F 处置以 §七增量与 `git 历史/backend/data/acceptance` 为准。

| 序 | 页面/组 | 文件 | 条目 | 整体推导 | 待判定 | 备注 |
|---:|---|---|---:|---:|---:|---|
| 1 | 行情详情 `/market/:symbol` | `market-symbol.md` | 23 | 5 | 18 | 下单/平仓受对账阻塞 |
| 2 | 总览 `/dashboard` | `dashboard.md` | 20 | 7 | 13 | 持仓只读、行点击进详情（无行内平仓） |
| 3 | 保护单 `/protective-orders` | `protective-orders.md` | 22 | 5 | 17 | 触发受对账/时段阻塞 |
| 4 | 交易账号 `/accounts` | `accounts.md` | 22 | 6 | 16 | 删除级联风险 |
| 5 | 行情中心 `/market` | `market.md` | 18 | 3 | 15 | 盘中价格/刷新体验 |
| 6 | 策略 `/strategies` | `strategies.md` | 24 | 5 | 19 | 删除 API 缺失 |
| 7 | 回测 `/backtest` | `backtest.md` | 23 | 5 | 18 | 全链路已验；输入方式待改 |
| 8 | 结算 `/settlements` | `settlements.md` | 20 | 5 | 15 | CSV equity/日期缺陷 |
| 9 | 用户 `/users` | `users.md` | 20 | 6 | 14 | 删除级联；需 admin |
| 10 | 改密 `/password` | `password.md` | 12 | 3 | 9 | — |
| 11 | 登录 `/login` | `login.md` | 15 | 3 | 12 | 错误文案/生命周期 |
| 12 | 初始化 `/setup` | `setup.md` | 11 | 0 | 11 | 条件不可得 |
| 13 | 全局壳/导航 | `global-shell.md` | 18 | 8 | 10 | 404/紧凑模式/SSE |
| 14 | 交易链路 | `system-trading.md` | 30 | 0 | 30 | 写操作 BLOCKED |
| 15 | 数据与策略 | `system-data-strategy.md` | 29 | 0 | 29 | soak 未跑 |
| 16 | 账户·鉴权·运维 | `system-account-ops.md` | 30 | 0 | 30 | SSE 跨用户 P1 |
| — | **合计** | — | **337** | **61** | **276** | — |

## 三、当前环境限制（影响场景验证，2026-11-11）

- W12-A 已提交 `6d66773`；W12-B/C1 最终已提交 `7210f1d`（R0 1489）；真实链路已直测通过。
- W12-C2 功能/UI/test PASS 且已提交 `e0cf3d1`；R-10 默认 30%/90%、策略版本可覆盖、手工单不限制。
- **W12-D（2026-11-12）**：R0 **1661 passed**、R1b **421 passed**；全量 E2E **96 passed**，2 项 `market_quotes` 因非交易时段 BLOCKED（后续 114/160 已 PASS）；F-72 夜盘分时 22:08 复跑 **PASS**（1 passed，TIME-BLOCKED 解除）；本地遗留 UI P2、F-22/23/24/25/28/98/99/101/107、F-07/08/12/13/14/31/32/56/60/P2-07/08/15 等已修并随 `021a050`（后端）/`83f3832`（前端）提交。
- **F-10（2026-11-12，DONE）**：人工平仓异步任务实现（`manual_close_tasks/legs/attempts`、`POST /api/trading/close-tasks` 202、后台 5 次/30 分钟、任务完全隐藏、持仓表 4 列/后端浮盈、失败仅 toast、不自动撤单），定向 E2E 4 passed、UI 签收 PASS；**真实 CTP PASS**：331 rb2701 开 1 手 @3027 FILLED → 平仓任务 202 → FILLED @3025，持仓 1→0、任务 COMPLETED，重复提交 409 `CLOSE_NOT_AVAILABLE` 无第二笔委托，不自动撤单，清理后 318 active。switch-preflight 修复后 318 有 2 个 BROKER 持仓时返回 2/available=true。证据 `20261112/f10-real-ctp/`、`f10-ui/`、`f10/`。
- **F-03（2026-11-12，DONE）**：详情页平仓改为按实际持仓合约（`heldContractsOf`/`closeContracts`），多合约可显式选择、确认时固定；开仓仍按行情合约；不再显示可平量数字。总览移除行内平仓、持仓只读。前端 `vue-tsc` 通过、全量 Vitest 250 passed、定向 E2E 15 passed；证据 `20261112/dashboard-no-inline-close/`。**已提交 `83f3832`。**
- **E2E 环境隔离（2026-11-19 登记，当日 DONE）**：原 `bash scripts/test/run_e2e.sh` 直连生产库与生产服务栈（E2E 写生产库并触发 CTP 重连，产生 `4097`/`ready_timeout` 噪声）。**现已落地隔离栈**：`run_e2e.sh` 使用 `profile=e2e` 的 `api_e2e`（对 `autotrade_test` 执行 alembic/seed/cleanup）、`api_dashboard_e2e`（`DATABASE_URL=…/autotrade_test`、`REDIS_KEY_PREFIX=autotrade_e2e`）、`frontend_e2e`（`API_TARGET=http://api_dashboard_e2e:8000`），Playwright 容器默认打 `http://frontend_e2e:8673`；E2E 服务**不映射宿主端口**，不启动 `trade_gateway`/`md_gateway`，生产服务与其默认 Redis 前缀全程不参与。脚本强制精确库名 `autotrade_test`（拒绝 `_test/e2e` 子串）、精确前缀 `autotrade_e2e`，退出只停本轮 `api_e2e`/`api_dashboard_e2e`/`frontend_e2e` 并清理临时数据/账号。**验证（2026-11-19）**：`app.spec.ts + market_responsive.spec.ts` **14 passed**，测试库/临时数据已清理、生产容器未动。**边界**：E2E 不覆盖依赖真实 `trade_gateway`/CTP 的链路；独立 `trade_gateway` 测试实例未建。账本见 `backlog.md G-05 DONE`。
- 331 残留 rb/IF/sc 三仓且 trade_diff fail-closed；09:20 清 rb、09:35 清 IF、21:05 清 sc；清场前 B-002/B-006/B-012 不关闭。
- 保护单真实 API 冒烟两次因 SimNow 不撮合 BLOCKED；不能用假账号替代。
- B-001/B-010/B-011/B-014/B-015/B-016 已 DONE 并移出 backlog；B-003 EXEMPT；B-005 DEFERRED；B-007 EXEMPT（仅文本）；B-008 BLOCKED；B-013 DONE（16:00 窗口恢复 PASS）；B-004 SUPERSEDED。
- F-81（backfill 路径）、F-87/F-78/F-114（代码/链路）、F-88/F-89（真实行情）均已 PASS 或仅剩窗口边界；active 状态以 `git 历史/backend/data/acceptance` 为准。
- soak B-005 未执行（DEFERRED，触发=W-MA-F SimNow+NSight 通过 + 代码冻结；范围 `backlog.md §1.1`，不跑旧 soak）；`/setup` 当前环境条件不可得；E-06/E-07 为 P2 运维项（OPEN，非当前阻塞）。

## 四、本轮动态验收记录## 四、本轮动态验收记录（开发证据）

| 域 | 结论 | 证据 |
|---|---|---|
| 多用户/权限 | 读隔离 PASS；权限 403 PASS（scan 422 例外）；SSE 跨用户 FAIL（F-11 未修；F-78 只修前缀，不修越权）；P2-01 复现 | `ats-acceptance/multiuser-20261106-012248/` |
| 回测 | 全链路 PASS（0.4s，报告/权益/买卖点/取消/清理） | `ats-acceptance/backtest-20261106-0120/` |
| 策略实例 | CRUD/启动/日志/停止 PASS；删除 API 缺失；日志时区偏差 | `ats-acceptance/strategy-20261106-0137/` |
| 保护单/结算/用户账号 CRUD | 流程 PASS；结算 equity/日期缺陷复现；SET NULL 清理注意 | `ats-acceptance/crud-20261106-0138/` |
| 系统只读 | 健康/数据/审计/迁移/磁盘 PASS；交易写操作 BLOCKED | `ats-acceptance/system-readonly-20261106-0104/` |

## 五、场景判定记录

| 场景 | 日期 | 结论 | 备注 |
|---|---|---|---|
| S-01～S-12 | 2026-11-06/07 | 已反馈 | 12 场景全部反馈；已批准设计基线（§六），除 P0 外实现待排期 |
| S-04 | 2026-11-08 | 待复验（历史） | 当时 F-01 已 CLOSED、F-65 未修；**已被 2026-11-11 行取代**（W12-B 门禁过，未提交） |
| S-02 / S-11 实时链路 | 2026-11-08 | 待复验（历史） | 当时 F-78/F-11 未跑；**已被 2026-11-10 W12-A DONE 取代** |
| S-11 权限撤销 | 2026-11-08 | 待复验（历史） | 当时 A1-87 未跑；**已由 B-011 PASS 取代** |
| S-01～S-12 | 2026-11-09 | 范围冻结 | B0 冻结 12 场景验收范围与默认取舍（原 12 场景矩阵文档已收口删除，git 历史保留；范围/默认取舍见本文 §六/§八 与 `requirements/current.md`）；R-10 永久口径见 `system-trading.md`「R-10 策略级保证金风控」 |
| S-01/S-02/S-11/S-12 | 2026-11-10 | **DONE** | W12-A 代码门禁 PASS + A UI 签收；已提交 `6d66773`（证据 `w12-a-gate/`、`w12-a-ui-acceptance/`） |
| S-03～S-07 | 2026-11-12 | **DONE** | W12-B 已提交 `7210f1d`；331 真实开/平仓、止损触发/OCO、成交详情 PASS；B-012 双写 3 status/2 fill |
| S-09/S-10 | 2026-11-12 | **DONE** | W12-C1 已提交 `7210f1d`；C1 门禁 PASS、R0 1489；B-007 按文本/CSV 处理（EXEMPT，不要求 Excel/PDF/专有格式） |
| S-08 | 2026-11-12 | **DONE** | W12-C2 功能/UI/test PASS，已提交 `e0cf3d1`；R-10 30%/90%、策略版本可覆盖、手工单不限制；W12-D 门禁 PASS |
| S-01～S-12（W12-D 复验） | 2026-11-12 | **门禁 PASS** | R0 1661 / R1b 421；全量 E2E 96 passed，2 项 `market_quotes` 后续 114/160 已 PASS；F-10 定向 4 passed + 真实 CTP PASS（证据 `20261112/f10-real-ctp/`）；F-72 夜盘分时 22:08 复跑 PASS（1 passed）；F-03 已提交 `83f3832` |

## 六、设计草案（已通过，2026-11-07）

> 低保真文字稿；依据 12 场景 + 已确认 8 取舍 + R-06～R-19。**设计已于 2026-11-07 通过**，除 P0 外按批次实现；各节「待确认」是开工前需定稿的细节，不是设计未通过。
> 每节写布局/交互/状态/确认规则/依赖/待确认点；缺口只记录，不发明字段。
> **已批准设计基线（2026-11-07）**：视觉、布局与密度取首版高保真设计；内容、信息架构与交互需求取第二版需求清单。外部原型只作参考，项目文档不再以设计稿批次号作为实现依据。
> 两处实现修改：S-11 账号用列表行、不做单独卡片；侧栏底部“AutoTradeSystem · P1”去掉“P1”。实现后按 12 场景复验；设计通过不等于实现签收，批次门禁前仍需 ui 做实现级验收。

### S-04 平仓
- 详情页操作区：**三键**——买开 / 卖开 / 平仓，开仓组与平仓组之间加分隔；平仓方向由当前平仓合约持仓解析（单边自动定向，双边必须显式选择，无仓禁用）。**平仓按实际持仓合约**（`heldContractsOf`），不按行情主力合约；多合约持仓时显示“平仓合约”选择，打开确认框即固定目标合约；开仓仍按行情/当前合约。
- **不显示可平量数字**（F-10 用户口径）：数量行旁只保留持仓来源徽标；无仓/双边未选时平仓按钮禁用，除 title 外另给可见灰字「当前无可平持仓」/「请选择平仓方向」。平仓 title 不暴露内部字段，形如「平多（卖出 2 手）」/「平空（买入 1 手）」。
- 数量行：`−10 −5 [输入] +5 +10`，整数，最小 1；不再出现孤立 5/10。
- 确认弹窗居中、宽 480：合约、方向（平多/平空）、数量、价格类型；底部 `[取消] [确认提交]`；确认按钮首屏可见；提交中禁止关闭/重复；202 受理后弹窗立即关闭并给 ≤3s「`{contract} 平仓已提交`」toast。
- **总览无行内平仓**（2026-11-12）：总览持仓表只读 4 列，点击持仓行进入品种详情；平仓入口只在详情页 `OrderPanel`。
- 已定（见本节 S-04 与 `requirements/current.md`；原 12 场景矩阵文档已收口删除）：默认 1 手；价格类型沿用页面当前选择、首次市价；原“总览行内平仓保留”已被 2026-11-12 实现口径取代（移除）。

### S-05 保护单
- 弹窗宽 620、单列：合约下拉（按品种分组）→ 方向（自动带出、只读）→ 类型（止损/止盈）→ 触发价 → 数量；不显示交易账号名。
- 弹窗内嵌该合约 K 线预览：持仓线 + 可拖动止损/止盈线；松手二次确认；价格按 tick、数量整数。
- 多头止损 ≤ 均价−1tick，空头 ≥ 均价+1tick；越界禁止确认并说明。
- 移除移动止损控件；仅 ARMED 可编辑，已触发/撤销不可改。
- OCO 可成组：止损+止盈绑定，一个触发/成交另一个自动撤销；允许用户更新止损价和止盈价。
- 无持仓禁止建单；K 线拖线在品种详情页完成，不在弹窗内预览。
- 入口：品种详情页 K 线工具栏“保护单”；保护单页只做列表/管理；主副指标按详情页当前默认指标。

### S-06 更新止损价（替代移动止损）
- 删除“移动止损/移动距离”列与表单；操作列“更新止损价”，行内显示当前止损价。
- 输入新价或拖线 → 二次确认 → `PATCH trigger_price`；成功即时更新，失败保留旧值并提示“未生效”。
- 已定：策略维护的保护单后端锁死只读（C08/C09 → 409 `PROTECTIVE_STRATEGY_MANAGED`），由策略代码更新止损。

### S-07 成交详情 + K 线买卖点
- 总览“成交动态”只显示成交（开仓/平仓），不混挂单/撤单；行可点。
- 详情弹窗宽 560：合约/方向/开平/成交时间/成交价/手数/手续费/盈亏/订单号；缺失显示“未知”。
- K 线买卖点：买红、卖绿、平灰、文字白；平多/平空图标或标签区分；hover 摘要；点击打开同一详情；支持“在 K 线中定位”。
- 定位：跳到成交所属品种、使用详情页当前选中周期，自动定位对应 bar；详情默认当前周期。
- 开平关联：先提供“关联成交列表”（按订单/时间/FIFO），不做强行一对一配对；分批成交显示多笔关联。
- 已定：本期新增单笔详情（含订单号）；盈亏字段缺失显示“未知”。

### S-08 策略（列表/详情分离）
- 列表：策略名、品种/周期摘要（如“5 品种 · 3 周期”）、运行状态、更新时间、`[启动/停止] [详情]`；admin 默认只看自己的策略，提供“我的/指定用户/全部”筛选。
- 详情：左侧历史版本（可查看/切换/删除；运行中禁止），中间按策略 schema 渲染：默认参数表单；作者/管理员可切“高级/源码”页签编辑代码；右侧检查/保存新版本/启动此版本。
- 参数 schema 驱动：代码声明参数（label/type/default/min/max/step/options），普通用户只看表单；复杂/混合策略作者可写代码；不需要用户手选“表单/代码/混合模式”。
- 版本：切换版本=当前策略使用该版本，不新建实例；运行中禁止切换/删除/编辑；删除版本二次确认，被实例/回测引用时禁止。
- 风控：单品种保证金占比上限、总持仓保证金占比上限。
- 代码权限：普通使用者只填参数；策略作者可编辑自己代码；管理员可查看/编辑所有策略代码（带筛选）。
- 一个策略条目对应一个配置，支持多品种多周期；列表启动/停止。

### S-09 回测（列表/详情分离）
- 列表：策略名+时间、品种、状态、进度、`[查看] [取消]`；admin 默认只看自己的回测，提供“我的/指定用户/全部”筛选；取消二次确认。
- 新建弹窗宽 620、单列：策略/版本；品种下拉浮层（不是嵌在弹窗内），单列分组：高流动性（默认选）/中流动性（默认选）/10 万门槛（默认不选）/50 万门槛（默认不选）/低流动性（默认不选）；分组标题复选框=全选组内品种，每个品种单独可勾选；所有品种可选；不用逗号。
- 参数按策略版本 schema 自动渲染表单；复杂/混合策略作者可切“高级/源码”；不手写 JSON。
- 详情：指标卡 → 权益曲线 → 交易明细列表（分页，全部成交）+ K 线买卖点 Tab；运行中只提供“取消”，不做暂停/继续；轮询静默。
- 回测起止日期必填/可选；换月事件表折叠；移除未解释黄线或标注 MA5。

### S-10 结算（文件导入 + 权益曲线）
- 左侧 300 结算记录列表；右侧：日期/来源/对账状态 → 核心指标卡（累计收益、年化、最大回撤、回撤持续期、夏普、Sortino、Calmar、盈亏比、胜率、期望值、交易次数、最大连续亏损）→ 按日权益曲线 + 日期范围 → 折叠结算详情。
- 每个指标卡 hover 显示说明与计算公式；可选指标不进主卡片。
- 导入弹窗宽 620、单列：文件选择/拖拽、格式自动识别、来源下拉、日期（CSV 缺日期时）；禁止粘贴文本。
- 差异颜色按业务语义；equity 缺失显示 `--` 并标注。
- 指标由**后端按日计算**并返回，前端只展示 + hover 公式；后端可使用 `empyrical-reloaded` 依赖（Apache-2.0、维护中、纯指标库）；不把 `quantstats` 引入主服务（依赖重、偏报告）。
- 日期默认从第一笔成交开始；**手动文件导入必须做**；每日自动生成结算单并导入可做则做，做不了标探索（**2026-11-19 结论"当前不可行"仅限 SimNow 7x24；2026-11-25 已由 CITIC 真实账户拉取导入，B-018 `PARTIAL`，见 §8.10**）；Excel/券商专有格式按用户 2026-11-25 决定 EXEMPT，不阻塞文本导入。
- 已确认：后端可用 `empyrical-reloaded`；手动导入必做，自动导入尽力做。
- 日期范围：预设（近 1 月/3 月/1 年/全部）+ 自定义范围，默认第一笔成交。

### S-11 用户 / 交易账号
- 用户列表：显示名、角色、状态、实盘、配额、最近登录、创建日期；删除 `#ID`。
- 配额弹窗标题下不再显示用户名；账号卡片只显示 `name` + 状态 + 最近测试结果；删除资金账号/前置展示。
- 账号编辑表单保留 BrokerID/资金账号/前置（配置项，不在展示约束内）。
- 删除用户/账号二次确认 + 影响说明；每个登录用户只出现一个“使用中”；admin 不混显其他 owner 的 active。
- 用户表已有 `id`（主键）与 `username`（唯一）；界面直接显示 `username`，不显示 `#ID`，暂不新增 display_name。
- `/me` 返回 `id`，`TradeAccountView` 补 `owner_id`；前端只把当前用户自己的 active 标“使用中”，admin 其他 owner 标“其他用户使用中”。
- admin 默认只看自己的账号/持仓/成交/策略/回测/结算；提供“我的/指定用户/全部”筛选；不再混显所有 owner。
- 交易账号按列表展示，不做 2×2，也不做成单独的大卡片；用列表行呈现名称/状态/最近测试。

### S-12 404 / 错误提示
- 404：外壳内居中图标 + “页面不存在” + 当前路径（次要）+ “返回总览”。
- 提交类错误 inline/`message`，5–8s 自动消失；阻断类 `n-alert` 可关闭 + 恢复动作；弹窗错误在弹窗内。
- 禁止 API 原文；文案回答下一步；提交中禁止关闭。
- 已定（见本节 S-12；原 12 场景矩阵文档已收口删除）：提交类 5s 自动消失；阻断类持久、可手动关闭；全局 401 本期后置（DEFERRED，见 `backlog.md §6.1`）。

### S-01 当前挂单（补充）
- 总览持仓区新增“当前挂单”卡：合约、方向、开平、价格、数量、已成交、状态、时间、`[撤单] [改价] [改量]`。
- 撤单/改价/改量居中二次确认；改价/改量 = 撤单 + 重下；撤单失败不下新单；重下失败提示补偿。
- 成交动态不混挂单/撤单。
- 已定：`open` 由后端查询参数过滤；PARTIAL/策略单禁止 amend；失败补偿文案按错误码提示（细化非阻塞）。


## 七、技术条目处置汇总（2026-11-06 时点快照，test 只读；非当前 truth）

| 指标 | 数量 |
|---|---:|
| 总条目 | 337 |
| PASS | 127 |
| FAIL/待修 | 86 |
| BLOCKED/待条件 | 28 |
| EXEMPT | 3 |
| 待复验 | 23 |
| 待场景确认 | 70 |
| 待处置 | 0 |


- 13 份页面文档 248 条：PASS 89 / FAIL 62 / BLOCKED 24 / EXEMPT 1 / 待复验 2 / 待场景确认 70；3 条 ⚠️ 已拆分为 FAIL/待修。
- 系统三份 89 条：PASS 38 / FAIL 24 / BLOCKED 4 / EXEMPT 2 / 待复验 21 / 待处置 0（#1/#7 已补运行证据）。
- 剩余重点：70 条待场景确认（dashboard/market/backtest 各 8-9 条）、21 条交易写操作待稳定窗口复验；3 条 ⚠️ 已拆分，不再是 256 条未知。
- 处置表尚未闭环：系统三份判定列仍以 ⬜ 为主，需 test 在 findings 定稿后回写；页面判定列与 findings 有 2 处时点冲突（system-data-strategy#10、system-trading#30），以“当前复核时点”为准并标注。
- §5.1 续扫新增 P0/P1：F-87（权限撤销不落运行态）、F-88～F-94（数据管道）、F-95（最后管理员并发）、F-96（ensure_env 丢凭据）、F-97～F-99（前端数据权威/账号切换竞态）、F-100（SSH 弱口令/privileged）。
- **历史增量（已被 §0 取代）**：F-01/F-104/F-82 CLOSED；F-87/F-78/F-114、F-88/F-89 后续均 PASS（F-114 仅窗口边界 BLOCKED）。F 状态一律以 `git 历史/backend/data/acceptance` 为准。

## 八、已确认需求语义与验收指针（2026-11-08）

> 单一真相：F 状态看 `git 历史/backend/data/acceptance`；本节只把「产品要什么」固化为可执行验收，不重复实现细节。
> F-82/F-87/F-78 的原 A1 设计已实现并关闭；历史设计页已移除，规则以 §8.1/§8.2 与角色卡为准。
> 场景复验时按本节验收，不以「代码已提交」代替复验。

### 8.1 F-82：收盘信号跨小节/跨日保留 + 跳空保护（已确认，代码链路已闭）

- **需求**：收盘最后一根 final bar 产生的信号不丢弃。信号时刻不可交易（收盘后、午休、夜盘结束、跨周末/节假日）时持久化为 PENDING；在下一可交易小节（可跨日、跨周末、跨节假日）的首个 final bar 执行，至多一次。重启保留；用户主动停止/权限撤销/账号切换则取消。
- **跳空保护**：首价 = 下一可交易小节首根 final bar 的 `open`；首价相对信号 bar close 超过阈值则不下单并写风险事件。默认 **1×ATR14**；ATR14 不可得 fallback **0.5%**；阈值可按品种/策略配置（`instruments.gap_limits` / `params.pending_gap`）。
- **已确认分支**：平仓豁免跳空（D-82-9=A）；同合约同向合并保留最早（D-82-8=A）；gap 拒绝不重试（D-82-11=A）；无行情 10 自然日过期（D-82-10=A）。
- **已按推荐实现并确认**：D-82-1（forming 不驱动策略）、D-82-2（缺 `final` fail-closed）、D-82-4（REJECTED 后必须换 `round_id`）；**D-82-3 用户已接受收盘末根 final ≤30s 发布**——只影响 PENDING 创建时机，不影响成交。
- **验收指针**（历史 A1 设计已关闭；本节保留判据）：收盘转 PENDING、下一根执行且首价=open、gap 超限拒绝、ATR 不可得 fallback 0.5%、跨周末、停止/撤销取消；PENDING 真实行情抽查见 B-010。
- **状态**：代码已实现、F-82 CLOSED（T3 真实柜台 + 生产 migration）；PENDING 真实行情抽查与 F-88/F-89 同窗最后做（`backlog.md` B-010）。
- **非目标**：tick 级首价、交易日历自动识别（节假日靠无 bar 天然规避）、PENDING 前端管理页。

### 8.2 F-87：禁用用户全停 / live_enabled 只停实盘账号实例（已实现，待运行态）

- **禁用用户**（`status=disabled`）：该 owner 全部活动实例（绑定任意交易账号）在用户更新事务提交时置 STOPPED；交易出口同步拒绝其后续报单；重新启用不自动恢复，必须显式 start。
- **关闭 `live_enabled`**：只停该 owner **绑定实盘账号**的实例；绑定仿真账号的实例保持运行（D-87-2=A）。账号环境判定与 §8.6 同源。
- **其他已确认**：在途挂单不自动撤（D-87-3=A）；`owner_id` 为空的历史实例拒绝启动/报单（D-87-4=A）；每次撤销写审计（INV-87-5）。
- **验收指针**（历史 A1 设计已关闭；本节保留判据）：禁用即时收敛、关 live 只停实盘账号实例（仿真保持）、出口兜底拒绝、不自动恢复、审计完整；真实运行态见 B-011 PASS。
- **状态**：**DONE**。代码 `fea5c83`；B-011 真实运行态 PASS（禁用 149ms STOPPED、446ms worker 消失、出口拒绝/审计）；实例环境语义按 §8.6 由绑定账号决定，B-015/B-016 已验收。

### 8.3 F-87：手动单与 `live_enabled`（已定 B：按账号环境区分）

**决策（D-87-6=B）**：手动单是否校验 `live_enabled` 按**目标账号环境**区分，与 D-87-2「只停 LIVE」保持一致。

- **仅实盘账号**：手动单要求 `user.status=active` 且 `live_enabled=true`；`live_enabled=false` 时拒绝。
- **SimNow/仿真账号**：手动单放行，不受 `live_enabled` 影响（但仍要求 `status=active`）。
- **`status=disabled`**：无论账号环境，手动单全拒。
- **账号模式字段/识别规则**：由 architect 设计（当前 `trade_accounts` 无 `mode` 列，需 migration 或前置识别规则）；product 不指定实现字段。识别规则需同时服务 §8.6 的“账号环境决定仿真/实盘”，两处同源。

**验收标准**：
1. SimNow/仿真账号在 `live_enabled=false` 下提交手动单 → 放行（进入正常报单流程，不因 live 权限被拒）。
2. 实盘账号在 `live_enabled=false` 下提交手动单 → 拒绝，返回可读原因，不下发柜台。
3. `status=disabled` 的用户（任意账号环境）提交手动单 → 全拒。
4. 上述拒绝/放行均落审计；账号模式识别对未知/歧义前置 fail-closed（按实盘处理）。
5. 账号模式设计落地后，由 architect/backend 实现，test 按 B-011/B-014 复验。

#### 8.3.1 账号 `environment` 创建后不可变与误标纠正（2026-11-08 用户决策）

> 与 D-87-7..12 / B-014 同时生效；本条取代 D-87-10=A 中“owner 与 admin 均可编辑 `environment`”的旧口径：
> **owner 只在创建时选择环境，创建后任何用户都不得通过普通编辑修改 `environment`**；
> 误标仅允许 admin 在账号无任何绑定实例时纠正并审计。设计页 §2A 的编辑口径待 architect 按本条修订。

**规则**

1. **创建时确定**：`environment` 只在账号创建时由 owner/admin 选择（`LIVE`/`SIM`；省略按 `UNKNOWN`，出口按 `LIVE` fail-closed，沿用 D-87-8=A）。创建后该值即为账号的稳定属性。
2. **创建后不可变**：任何普通 PATCH/编辑（含 owner、admin 的常规编辑）都不接受 `environment` 字段变更；请求被拒（可读原因，建议 4xx），数据库值不变、不产生“变更成功”审计。
3. **owner 不可自行改环境**：owner 只能在创建时选择；对已建账号的编辑表单中 `environment` **只读**，无修改入口。
4. **误标纠正（唯一例外）**：仅 **admin** 可纠正，且必须同时满足：
   - 账号**没有任何绑定实例**——即 `strategy_instances.account_id` 中不存在引用该账号的记录（无论实例状态，含 STOPPED/历史实例）；
   - 纠正动作必须**写审计** `account.environment_changed`，至少含 actor、account_id、owner_id、old/new、纠正原因、时间；
   - 有绑定实例时一律拒绝，提示需先解除绑定（停止/删除相关实例）后由 admin 纠正，不得连带修改实例。
5. **与实例的隔离**：账号被任一实例绑定后即不可纠正环境，因此不存在“运行中实例因环境编辑发生 SIM→LIVE”的路径（呼应 §8.6 / B-016）。实例执行环境仍按绑定账号 `effective_environment` 实时计算，不信任客户端提交值。
6. **UI**：账号编辑页 `environment` 只读展示；admin 仅在账号无绑定实例时可见“纠正环境”入口，需二次确认并填写原因；owner 无此入口；有绑定时入口禁用并说明原因。

**验收标准**

1. **owner PATCH 拒绝**：owner 对自有账号 `PATCH /api/accounts/{account_id}` 提交 `environment` → 4xx、可读原因；DB `trade_accounts.environment` 与请求前一致；无 `account.environment_changed` 审计。验收：定向 pytest + API 断言 + DB 查询。
2. **admin 有绑定拒绝**：admin 对已被任一 `strategy_instances.account_id` 引用的账号提交 `environment` 变更 → 4xx、提示需先解除绑定；DB 不变；实例 `account_id`/`execution_environment` 不变。验收：pytest + DB 断言。
3. **无绑定 admin 成功 + 审计**：admin 对无任何绑定实例的账号提交 `environment` 变更 → 2xx；DB 更新；`audit_log.action='account.environment_changed'` 含 actor/account_id/owner_id/old/new/原因。验收：pytest + `SELECT action,detail FROM audit_log ...`。
4. **UI 只读 / 纠正入口**：owner 编辑表单 `environment` 只读且无纠正入口；admin 在无绑定实例账号上可见纠正入口（二次确认+原因必填），有绑定时禁用并提示。验收：`npx vue-tsc -b` + 页面 E2E + 截图。
5. **回归（实例保护）**：对绑定中实例的账号尝试任何环境变更均被拒；该实例运行期 `execution_environment` 不因环境编辑改变（无 SIM→LIVE）。验收：pytest + E2E；与 B-016 验收联合复验。

### 8.4 F-88/F-89：真实行情验证最后执行（用户已定优先级）

- **优先级**：已按用户要求最后执行并完成；active 状态 **DONE**（B-010 真实夜盘 PASS）。
- **验收条件（真实行情，非注入）**：
  - F-88：新写入 1m/5m/15m/60m Parquet `open_interest > 0`（**60m 必查**）；与发布 payload 的 `close_oi` 口径一致。
  - F-89：连续运行 ≥10min，Redis 发布 bar ts 集合与 Parquet 落盘 ts 集合一致、无缺口；forming→完成转换单测已 PASS。
- **外部阻塞**：需真实交易时段（60m 新行/下一根新 bar）；非时段记 BLOCKED，不判代码失败。
- **执行入口**：`backlog.md` B-010（已 DONE）；证据 `20261109/f88-f89-night/`。

### 8.5 其他已确认需求摘要（不复制全部，细节见 §六）

| 场景 | 已确认要点 | 落点 |
|---|---|---|
| S-04 | 三键下单（买开/卖开/平仓），平仓方向单边自动定向、双边显式选择；平仓按实际持仓合约（多合约可显式选择、确认时固定），开仓按行情合约；不显示可平量数字（无仓/未选方向给可见灰字）；受理后 ≤3s「平仓已提交」toast，失败 toast 附重试/总览处理挂单指引；数量 −10/−5/+5/+10 且整数；确认框居中（F-01 已闭，F-65 已闭）；总览无行内平仓 | §六 S-04、R-07、F-03 |
| S-05 / S-06 | 保护单不显示账号名、合约下拉、K 线拖线二次确认、精度校验；**移除移动止损，改「更新止损价」**；OCO 可成组并更新止损/止盈价 | §六 S-05/S-06、R-08/R-12 |
| S-11 | 只显示 `username` / 账号 `name`；不显示 #ID/资金账号/前置；每用户仅一个「使用中」；admin 不混显他人 active | §六 S-11、R-13/U-04 |
| S-12 | 404 图标居中 +「页面不存在」+ 返回总览；提交类错误 5–8s 自动消失，阻断类可关闭 | §六 S-12、R-14 |
| 通用 | 设计以实现 §六 已批准基线为准；S-11 账号用列表行；侧栏去掉「P1」 | §六 开头 |

### 8.6 策略/回测归属与实例绑定激活账号（2026-11-08 用户决策固化）

> 决策来源：用户 2026-11-08 明确；本条为需求语义唯一出处，实现任务见 `backlog.md` B-015/B-016。
> 与 §8.2 的关系：F-87 的“全停 / 只停实盘”语义不变，但“实例是否实盘”改由**绑定账号的环境**判定，不再由用户选择的实例模式判定。

**需求**

1. **归属**：策略、策略版本、回测任务归属**系统用户**（`owner_id`），不归属交易账号；普通用户只见自己的，admin 按“我的/指定用户/全部”筛选（S-11）。
2. **回测不变**：回测不需要交易账号，不要求用户有激活账号；BacktestBroker 继续只用于回测；回测任务的归属、创建、执行、报告链路不变。
3. **实例绑定激活账号**：用户创建/启动策略实例时**不再选择 SHADOW/SIM/LIVE**；实例启动时绑定该用户当前**激活交易账号**，由账号环境决定仿真/实盘执行。每用户仍只有一个激活交易账号，不做多 active 并行。管理员启动他人实例时绑定**实例 owner** 的激活账号（D-16-4=A，沿用 `resolve_runtime_account` 口径）；`max_live_instances` 按“绑定 LIVE 账号的活动实例数”计，创建不校验、启动校验（D-16-8=A）。
4. **受控切换**：策略运行中切换激活账号时，必须先提示“需停止策略实例”；用户确认后停止实例（含取消该实例 PENDING）→ 切换 active 账号 → 在新账号重新启动实例。禁止运行中直接切换导致实例跨账号继续执行。跨账号重启保留实例 `state` 并在 UI/`last_error` 提示，不自动重置（D-16-6=A）；删除仍被实例绑定的 active 账号同样要求先停止实例（D-16-9=A）。
5. **旧账号留存**：旧账号 A 的持仓/挂单仍留在 A；切到 B 后页面展示 B，切回 A 展示 A。允许切换，但若 A 仍有持仓/挂单，切换时必须强提示“旧账号仍有持仓/挂单，需自行处理”。切换预检统一由只读 `switch-preflight` 端点提供（D-16-5=A）。
6. **停止与 PENDING**：停止实例时一并取消该实例的 PENDING。PENDING 是“待执行信号”，不是挂单，不得与挂单列表/撤单语义混淆。
7. **术语**：用户可见的 PENDING 统一显示“待执行信号”；SHADOW 用户入口删除（新建策略/实例不再出现）；内部回测模式命名为 **BACKTEST**（保留 BacktestBroker）；旧 `ShadowEngine` / `run_shadow` CLI 删除。历史 SHADOW 实例迁移为 `SIM` legacy、可绑定账号启动（D-16-1=A）；回测任务状态的用户文案为“排队中”（D-16-2=A），与策略“待执行信号”区分。
8. **无账号**：无激活交易账号时**允许创建策略实例**（创建后为 `STOPPED`，可用于回测/配置），但**不能启动**——启动请求被拒并提示“请先创建并激活交易账号”；回测与配置不受账号限制（D-16-3=A）。
9. **账号环境不可变（与 §8.3.1 同源）**：账号 `environment` 在创建时确定，创建后不可修改；owner 只能在创建时选择，不能自行改环境。误标仅允许 admin 在账号**无任何绑定实例**（`strategy_instances.account_id` 无引用）时纠正并写审计。因此已绑定实例的账号不能被改环境，**绑定实例不会因环境编辑产生运行中 SIM→LIVE**；如确需纠正，须先解除全部实例绑定（停止/删除实例）后由 admin 操作。实例执行环境始终按绑定账号 `effective_environment` 实时计算，不信任快照/客户端值。

**验收标准**

1. **归属隔离**：策略/版本/回测的创建与列表按 `owner_id` 过滤；越权读写返回拒绝；pytest 覆盖普通用户与 admin 筛选。验收命令：后端定向 pytest 通过（`cd backend && PYTHONPATH=src pytest -q tests` 中归属相关用例）。
2. **回测不要求账号**：用户无激活交易账号时 `POST /api/backtest/jobs` 创建任务，`GET /api/backtest/runs/{run_id}` 轮询至 `SUCCEEDED`；回测走 BacktestBroker，结果与有账号时一致。验收：pytest + 页面 E2E。
3. **无账号：允许创建 STOPPED、启动拒绝（D-16-3=A）**：无激活账号时 `POST /api/strategies/instances` 创建实例 → 创建成功、`state=STOPPED`、不触发启动；对同一实例 `POST /api/strategies/instances/{instance_id}/start` → 请求被拒、错误文案可读（提示先创建/激活账号）、实例保持 STOPPED。验收：API 断言（创建 2xx + start 4xx + state 仍 STOPPED）+ E2E；回测创建/执行不受账号限制（见验收 2）。
4. **启动绑定账号**：有激活账号时启动 → 实例运行期报单归属该账号；仿真账号不触发实盘 `live_enabled` 限制，实盘账号按 `live_enabled` 校验。验收：`GET` 实例/订单账号字段断言 + 仿真链路证据。
5. **模式选择移除**：策略实例创建页无 SHADOW/SIM/LIVE 选择；`grep -rn "SHADOW" frontend/src` 结果不得出现在选项/表单/展示文案（仅允许内部映射或迁移注释）；E2E 断言无模式选择并截图。
6. **受控切换**：实例 RUNNING 时 `POST /api/accounts/{account_id}/activate` → 页面/API 明确提示需先停止，不完成切换或完成“停止+切换”流程（以 architect 定为原子或两步）；停止后 PENDING 状态为 CANCELLED；切换后在新账号启动成功。验收：E2E + DB 断言 `SELECT status FROM strategy_pending_signals WHERE instance_id=...` 无 PENDING/EXECUTING。
7. **旧账号数据留存与提示**：A 有持仓/挂单时切换到 B → 强提示 A 仍有持仓/挂单；B 页面不显示 A 的持仓/挂单；切回 A 能再次看到 A 的数据。验收：E2E + `/api/trading/positions`、`/api/trading/orders` 对比。
8. **停止取消 PENDING**：对含 PENDING 的实例执行 `POST /api/strategies/instances/{instance_id}/stop` → 该实例 PENDING 全部取消，不因重启恢复执行（回归 §8.1 A1-82-21）。验收：pytest + DB 断言同上。
9. **术语中文化**：策略/信号相关页面无用户可见的 PENDING 英文，统一“待执行信号”；不出现 SHADOW 入口。验收：页面 E2E + 截图。
10. **内部模式收敛**：代码中无 `run_shadow` CLI 与 `ShadowEngine` 生产引用（历史迁移说明除外）；回测内部模式为 BACKTEST 且 BacktestBroker 保留；后端 pytest 通过。
11. **跨账号 state 与删除账号（D-16-6=A / D-16-9=A）**：切换账号后重启实例保留 `state` 并在 UI/`last_error` 提示，不自动重置；删除仍被实例绑定的 active 账号 → 要求先停止实例，否则拒绝。验收：pytest + DB 断言。
12. **账号环境不可变保护实例（§8.3.1）**：已绑定实例（`strategy_instances.account_id` 引用）的账号禁止任何环境变更（含 admin 纠正），请求 4xx 且 DB 不变；运行中实例 `execution_environment` 不因环境编辑改变，无 SIM→LIVE 路径；无绑定账号的 admin 纠正成功且落 `account.environment_changed` 审计。验收：pytest + DB 断言 + E2E；与 §8.3.1 验收合并执行。

**非目标**

- 不做多 active 并行、不做账号间持仓/挂单迁移、不做跨账号资金划转。
- 不把回测绑定交易账号，不改回测归属/流程；不删除 BacktestBroker。
- 不改 PENDING 的创建/执行/跳空语义（§8.1）与手动单 `live_enabled` 语义（§8.3）。
- 不做策略实例自动切换账号后的自动重启（B-016 已定：缺省手动启动）。
- 不做“改环境后自动迁移/重启实例”的能力：环境纠正只在无绑定实例时发生，不触碰任何实例。

**依赖与状态**

- 需求已冻结；实现依赖 architect 决定：实例与账号绑定的持久化模型（`mode` 列去留/历史实例兼容）、账号环境识别规则、切换与停止的事务顺序、旧账号持仓/挂单提示的数据来源。
- 任务拆分：`backlog.md` B-014（提交账号环境字段/识别规则 + environment 不可变与无绑定纠正，见 §8.3.1）、B-015（移除 SHADOW / BACKTEST 改名 / 删除影子引擎）、B-016（绑定 active 账号 / 受控切换 / PENDING 中文化 / 无账号创建与启动语义 / 绑定实例的环境保护）。
- **实现状态（2026-11-11）**：**已实现并验收（DONE）**。B-015（SHADOW 移除 / 内部 BACKTEST，`ce1d9eb`）与 B-016（实例绑定 active 账号 / 受控切换 / PENDING 中文化 / 环境不可变）均 PASS，证据见 `git 历史/backend/data/acceptance`。

**待确认**

1. ~~切换账号后是否自动重启实例~~ → **已定（缺省手动）**：B-016 按“停止 → 切换 → 用户在新账号手动启动”实现并验收；自动重启列为非目标。
2. ~~绑定账号变更是否保留实例历史账号记录/审计~~ → **已随 B-016 按最小实现落地（不做历史账号追溯）**；如后续需要追溯，另立需求（DEFERRED，非当前阻塞）。


### 8.7 F-10 人工平仓异步任务（用户口径与永久规则，2026-11-12）

> 来源：F-10 设计页（已按用户最终决策收口并删除，永久规则沉淀于此、`system-trading.md` 第 31–36 条与 `backlog.md`）。
> 状态：**DONE**——任务表/202 API、后台重试 5 次/30 分钟、任务完全隐藏、失败 toast、不自动撤单、定向 E2E 4 passed；
> **真实 CTP 平仓任务 2026-11-12 PASS**：331 rb2701 开 1 手 @3027 FILLED → `close-tasks` 202 → 平仓 FILLED @3025，
> 持仓 1→0、任务 COMPLETED，重复提交 409 `CLOSE_NOT_AVAILABLE` 无第二笔委托，清理后 318 active；证据 `20261112/f10-real-ctp/`。

**用户口径（硬约束）**

1. **范围**：仅人工平仓 `CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY`；人工开仓 `OPEN` 保持同步，契约不变；策略单/保护单触发逻辑不改。
2. **提交非阻塞**：用户确认平仓后确认框立即关闭，页面不锁、不显示任务 loading；后台创建任务并向网关领取执行。
3. **任务完全隐藏**：持仓表/弹窗/toast/URL/DOM/存储不得出现 `task_id`、重试次数、attempt/leg/子单状态、“平仓中”或任务进度；`task_id` 仅在内存与网络请求中。
4. **持仓表只显示 4 个数据列**：合约 / 方向 / 持仓数量 / 浮盈浮亏（后端 `float_pnl`，`null` 显示 `--`）；不显示今昨、均价、最新价、保证金、可平量或任务标记。
5. **反馈最小化**：受理成功后 ≤3s toast `{contract} 平仓已提交`（只表示已受理，不暗示成交）；受理后失败只发一条 toast `{contract} 平仓失败，剩余 {remaining} 手；请重试或到总览处理挂单`；重复提交/处理中为 `{contract} 平仓处理中`；不展示后台任务详情，不提供“重试任务/取消任务”入口。
6. **不自动撤单**：任务在重试/转人工/完成/取消任何阶段都不调用撤单；遗留挂单由用户到总览“当前挂单”自行处理。任务自身 `ExecutionService` 追价撤单不属于“自动撤单”。
7. **成交后刷新**：成交/订单事件到达后静默刷新持仓；全部平完后该 `contract+direction` 行从持仓表消失；前端不得用本地成交自行扣减。
8. **重试预算**：同一任务真实失败最多 **5 次**；总时限 **30 分钟**（含 `WAIT` 等待时间）；任一上限即转人工并写风险/审计，不做跨交易时段自动延长。
9. **对账失败 B 口径**：人工平仓任务在“只减仓 + 实时柜台持仓查询成功 + 量已裁剪”时可放行；开仓/非减仓仍 fail-closed，不放宽（F-09 B 口径）。
10. **重复提交防护**：后台以活跃任务唯一索引、在途减仓委托检查、柜台实时可平量三道闸防超平；前端 <1s 去抖只是体验层。

**API 口径**

- 创建：`POST /api/trading/close-tasks` → `202 {accepted:true, task_id, status, contract, legs, note}`；快照/对账不可用仍 202（`PENDING/UNPLANNED`）；可平不足 400；活跃任务/在途委托/可平 0 分别 409 `CLOSE_TASK_ACTIVE` / `CLOSE_IN_FLIGHT` / `CLOSE_NOT_AVAILABLE`。
- 查询/取消：`GET /api/trading/close-tasks[/{task_id}]`、`POST .../{task_id}/cancel` 仅供网关恢复、运维排障与自动化测试，**不接入用户 UI**；跨用户 404。
- 旧端点：`POST /api/trading/orders` 的 `OPEN` 完全不变；`CLOSE*` 同步分支保留兼容（flag 默认关闭），用户 UI 已改走 close-tasks。

**数据与实现落点**

- 三表 `manual_close_tasks/legs/attempts`；任务状态 `PENDING/RUNNING/RETRY_WAIT/MANUAL_REQUIRED/COMPLETED/CANCELLED`。
- 网关 `_manual_close_loop` 领取任务，直接调用 `session.executor.execute` 只减仓路径；每次 attempt 显式 `claim_order_idempotency` 占位；leg/attempt 串行、未决不新报。
- 持仓契约：`GET /api/trading/positions` 每行 `float_pnl` + `float_pnl_source`（`BROKER`/`DERIVED`/`null`）。

**非目标**

- 不把开仓改异步；不做任务管理 UI/任务历史/持久通知；不做自动撤单、自动反向、批量平仓；不做无限重试/跨交易时段延长；不新增 CTP 会话；不改变 `ExecutionService` 追价算法。

### 8.8 F-80 行情分源与执行隔离（永久口径，2026-11-13 固化）

> 来源：F-80 临时设计页（已删除）与代码/定向测试事实；本文是唯一长期口径，`system-trading.md`
> 「执行行情源（F-80）」、`system-data-strategy.md`、`market.md`、`market-symbol.md` 只保留摘要。
> 状态：**已提交 `4dfdb60`；reviewer/UI PASS；F-18 13:30、B-013 16:00 PASS**。
> **2026-11-17 增补（代码未提交）**：tq_stream 只订阅 quote+1m、其余周期本地 session 聚合；快照 TTL 14 天 +
> `closed` 收盘质量（可展示不可执行，`stale` 仅盘中）；CTP 不发布 canonical `md.bar.{symbol}`（2026-11-22 起发布源频道
> `md.bar.ctp.{symbol}`，canonical 仍由 tq_stream 仲裁发布，bar 唯一 canonical 写者仍是 tq_stream）；MANUAL_VIEW 默认 60s 短租且前端
> 30s 续租、无固定 `rb2701` bootstrap；`build_intervals` 默认保留既有官方 K、只补空白 ts。

**需求（用户 2026-11-12 已定，不再重开）**

1. **按环境分源**：SIM/研究以 TQ 为主、CTP 仿真可用时整体兜底；LIVE 只以**当前 active 账号的
   CTP 行情**为执行源；TQ 在 LIVE 只用于研究/回测/历史/非执行展示。
2. **LIVE 无 CTP 行情 = `quote_unavailable`**：开仓、保护单触发、R-10 一律 fail-closed；
   不得用 TQ、日线、`pre_close`、旧 tick、品种级价或其他合约价替代执行。
3. **key 分离**：`{prefix}:md:last:{symbol}` **只由 `tq_stream` 写**，语义为 **TQ-only**
   （品种级，历史键名保留）；`{prefix}:md:ctp:last:{account_id}:{contract}` **只由 `md_gateway` 写**
   （账号+合约级）。两键互不覆盖、禁止双写；CTP 快照不得跨账号读取。**两键 TTL 均为 14 天**（只约束 Redis
   保留时长，实时性由 reader 按 age 判定：执行 120s / 展示 600s）。**CTP 源不发布 canonical `md.bar.{symbol}`**：
   bar 唯一 canonical 写者仍是 `tq_stream`（1m final + 本地聚合，canonical 由 tq_stream 仲裁发布）；2026-11-22 起
   CTP 另发布源频道 `md.bar.ctp.{symbol}`（带 `source=ctp/account_id/contract`，不写 canonical/Parquet），并继续发 tick 与账号级快照。
4. **单源完整性**：一份快照的价格、`ts`、`pre_settlement`、盘口、`contract` 必须同源；
   **禁止字段级跨源拼接**，也不存在 `base_source` 混合视图。
5. **涨跌幅基准**：只取当前快照同源 `pre_settlement`；缺失显示 `--`/`change_pct=null`，
   不用 `pre_close`/日线/另一源补。
6. **盘口**：柜台返回几档显示几档（`depth.levels` 与 `len(bids/asks)` 一致），不拿 TQ 补档。
7. **读端统一**：应用（API/交易网关/保护单/R-10）只能经 `QuoteSnapshotReader` 读取；
   交易链路不得直读 Redis key。响应/SSE 必须带 `source/quality/environment/available/executable`
   （CTP 另带 `account_id`）。
8. **动态订阅**：CTP 按持仓/策略/保护单/未完成委托/手动查看动态订阅，引用归零宽限 300s 后退订；
   **持仓与 ARMED 保护单为硬保留**，退订不得伤害执行；能力以首 tick 探测（`no_tick`/
   `market_closed`/`denied`/`session_down`），不假设账号有某交易所行情、无权限如实展示。
   **手动查看（MANUAL_VIEW）**默认 TTL 60s、前端每 30s 续租，离开即自然过期退订；不替代其他来源。
9. **收盘语义**：最近一段 session 已结束且无新 tick 时，最后一份同源快照质量 `closed`
   （`available=true`/`executable=false`，保留 `last`/`pre_settlement`/`change`）；
   **`stale` 只用于盘中异常停更**，不得用于收盘。`closed` 锁定，残留 executable tick 不得升级为实时。
10. **单账号会话限制（当前实现）**：`md_gateway` 启动时只解析**一个 active 账号**建立 CTP 行情会话
    （**不传固定 `--symbols` bootstrap**，期望集合完全由动态注册表决定，`MD_CTP_BOOTSTRAP_CONTRACTS` 仅可选冷启动/排障）；多账号并行行情会话已由 W-MA 实现（`bcfb99f` + `3b9067c`），容量默认 4，active∪retained。
11. **CTP bar 源频道与 canonical（2026-11-22 扩展）**：`md_gateway` 每账号 CTP tick 聚合 1m/派生周期，发布 `md.bar.ctp.{symbol}`（带 `source=ctp/account_id/contract`）与 MD 健康键，**不写 canonical、不写 Parquet**；`tq_stream` 发 `md.bar.tq.{symbol}` 并仲裁 canonical `md.bar.{symbol}`。同一 `(symbol,interval,ts)` 优先级 **真实 CTP final > TQ > TDX**，只补缺失 ts、不覆盖既有 1m final，同一根 bar 单源不拼接；`provisional/partial/非 final` 不落盘、不驱动策略。SimNow 仿真 bar `canonical_eligible=false` 不入正式历史（7x24 仅调试）。
12. **LIVE 策略选源**：只读绑定账号 CTP final；无 CTP final 时允许 TQ final 回退并持久化 `strategy_order_intents.bar_source=tq_fallback`；两者均无则该 `(symbol,timeframe)` 暂停新 OPEN（`DATA_GAP/BAR_SOURCE_UNAVAILABLE`），CLOSE/保护单不受影响；SIM 仍只消费 TQ。**不做交易资格表**：无资格品种行情 CTP 优先/TQ 回退，不拦截行情，下单由券商/CTP 拒绝。
13. **保护单回退（窄例外）**：MD 健康与 TD 健康独立。TD 不健康 → 保持 ARMED、P0 `PROTECTIVE_TD_UNAVAILABLE`、不报单；MD 不健康且 TQ 同合约、`available=true`、非 `closed`、tick 年龄 ≤5s → 允许 **reduce-only** 触发并记 P1；TQ 过期/缺失/合约不符 → 保持 ARMED、P0 `PROTECTIVE_QUOTE_UNAVAILABLE`，不得静默跳过。触发成功写 `protective_orders.trigger_quote_source/ts`；普通开仓/系统平仓仍只认 CTP。

**非目标**

- 不做 LIVE 用 TQ 兜底执行；不做跨源字段合并；不新增 TQ 按合约 key；
- 不改 R-10 阈值（120s/保证金比例）；保护单主状态机与常规触发条件不变，仅新增第 13 条的 TQ≤5s reduce-only 回退窄例外；canonical `md.bar` 写者与既有策略/回测语义不变（第 11–12 条为源频道与 LIVE 选源扩展）；
- 不做 CTP 全市场预订阅、不假设未探测的交易所行情；不做 `md:last` 改名。

**验收指针（test 消费）**

- 后端定向：`test_quote_snapshot_reader.py`（含 TTL/`closed` 分支）、`test_quote_reader_capability.py`、
  `test_ctp_quote_keys.py`、`test_ctp_md_worker.py`、`test_ctp_subscription_manager.py`、
  `test_ctp_subscription_registry.py`（含 MANUAL_VIEW 短租/续租）、`test_md_gateway.py`、
  `test_market_router.py`（manual-view 端点）、`test_build_intervals.py`（默认保留既有/`--replace`）、
  `test_maintenance.py`（末根/末桶门禁）（均已纳入 R1）。
- 前端：`frontend/tests/ctp_session_profile.spec.ts`；E2E `market-source.spec.ts`（6 项 mock）。
- 关键断言：LIVE 仅 TQ 可用 → `unavailable` 且不返回 TQ 价；CTP 1 档不补；基准缺失 `--`；
  LIVE 停 CTP 时开仓/保护单/R-10 fail-closed；两源写点各一处。
- 运行态：F-18 行情列表实时化 13:30 PASS；LIVE/CTP 窗口边界 B-013 16:00 PASS。

### 8.9 账号 CTP 服务窗口 `ctp_session_profile`（永久口径，2026-11-13 固化，2026-11-26 扩三档）

> 来源：migration `a8b9c0d1e2f3`（新增列）与 `b9c0d1e2f3a4`（rename）、
> `trading/infrastructure/ctp/ctp_session_profile.py`、`processes/md_gateway.py`、
> `processes/trade_gateway.py`；本文是唯一长期口径。

**需求**

1. **账号字段，不猜**：CTP 服务窗口是 `trade_accounts.ctp_session_profile` 的显式配置，合法值三档：
   `STANDARD`（默认；工作日日盘 **08:55–15:16** + 夜盘 **20:55–次日 02:35**）、
   `DAY_ONLY`（工作日 **08:55–15:16**，无夜盘）、
   `SIMNOW_7X24`（每天 **16:00–次日 09:00**，不区分周末/节假日）。
   **禁止按账号名、资金账号、前置地址或 env 映射猜测窗口**。
2. **同时门控行情与交易**：该字段是 CTP 前置服务窗口，`md_gateway` 与 `trade_gateway` 共用；
   不参与交易环境/权限/`live_enabled` 判定。
   - 行情：按上述三档窗口；`STANDARD`/`DAY_ONLY` 沿用标准日盘/夜盘时段（`in_trading_window`），`DAY_ONLY` 无夜盘。
   - 交易：三档均**窗口外不启动、不重连** trade worker，已有会话主动 stop，循环内打
     INFO「下次窗口开启 …」；窗口恢复自动建连（`STANDARD` 亦受窗口约束，不再是“常连”）。
3. **CRUD 口径**：创建默认 `STANDARD`，可显式选 `DAY_ONLY`/`SIMNOW_7X24`；创建/编辑均可改；非法值 422。
4. **门控行为**：窗口外 `md_gateway` 主动 `pause()`（不启动/停止连接，避免前置关闭后反复重连刷 4097），
   每 60s 复查，窗口恢复后 `resume()` 重建订阅；`CTP_MD_SESSION_GATE=1` 只是行情门控总开关
   （=0 可关闭行情门控，不改变交易侧窗口判断）。
5. **迁移事实**：`a8b9c0d1e2f3` 首次新增该账号窗口列（默认 `STANDARD`）+ 取值约束；
   `b9c0d1e2f3a4` 已执行，将列与约束正式 rename 为 `ctp_session_profile` /
   `ck_trade_accounts_ctp_session_profile`（数据不变，不回填、不按账号名/前置猜测）；
   **`c6d7e8f9a0b1`（down_revision `e9f0a1b2c3d4`）新增 `DAY_ONLY` 取值**（改约束，数据不变）。
6. **当前环境**：318 已显式设为 `SIMNOW_7X24`；331 当前 **inactive**；1690 **active=`DAY_ONLY`**
   （2026-11-26 08:19 显式设置；08:55:06 td ready、09:03:15 结算 job 经 G 通道 SUCCESS，
   证据 `backend/data/acceptance/20261126/t3-settle-dayonly/`）。`md_gateway` 已重启，窗口外 pause 行为已生效。
7. **与结算拉取的关系**：结算自动拉取窗口按同一 `ctp_session_profile` 派生——`STANDARD` 主窗
   `20:55–23:00`、次日补拉 `08:55–09:20`；`DAY_ONLY` 无主窗、次日工作日 `09:00–09:30`（周五顺延周一）；
   `SIMNOW_7X24` **不拉结算单**（各入口跳过，遗留 job `CANCELLED(UNSUPPORTED_PROFILE)`）。详见 `settlements.md`、§8.10。

**验收指针**

- 后端定向：`test_ctp_session_profile.py`、`test_ctp_session_profile_migration.py`、
  `test_md_gateway.py`（窗口外 pause/恢复 resume）、`test_trade_gateway.py`（窗口外不启动/不重连）；
  `c6d7e8f9a0b1` 三档约束迁移测试；均已纳入 R1。
- API/DB：`GET /api/accounts` 返回 `ctp_session_profile`；建/改非法值 422；`SELECT id,ctp_session_profile
  FROM trade_accounts WHERE is_active;` 核对（318=`SIMNOW_7X24`，1690 部署时显式 `DAY_ONLY`）。
- 运行态：窗口外（如日盘）`docker logs devcontainer-md_gateway-1` 无持续 4097、出现 pause；
  `docker logs devcontainer-trade_gateway-1` 出现「下次窗口开启」INFO 且无重连刷屏；
  窗口恢复后自动 resume/建连；**B-013 16:00 窗口恢复 PASS**。

**非目标**：不做多账号并行行情会话；不做按前置/账号自动识别；不在迁移中替用户猜测窗口。

### 8.10 结算自动导入与历史行保留（永久口径，2026-11-19 固化，2026-11-25 更新）

> 来源：用户 2026-11-19 指令与 SimNow 7x24 探针事实；**只补事实，不改任何需求状态**（S-10 场景 DONE、
> R-17 各子项状态均不变）。相关：`settlements.md`、`backlog.md B-018`、`requirements/current.md §0.4`。

**2026-11-25/26 更新（新结论；下节 2026-11-19 事实仅在标注范围内有效）**

1. **柜台可拉取，旧结论只适用于 SimNow 7x24**：CITIC 真实账户已有 `ReqQrySettlementInfo` 内容，并已拉取导入
   （`sections_status=parsed`，funds 8 项 + cash_flows 1 行，导出 CSV 200/BOM/17 列）。原"自动导入不可行"
   结论**只针对 SimNow 7x24 空内容**，**不适用于所有柜台**；SimNow 空内容按 `EMPTY` 处理（非失败，窗口内可重试）。
   **2026-11-26 进一步确认：SimNow STANDARD 331（inactive）直连探针拿到了 2026-11-25 正式结算**
   （id=876；funds/trades/closes parsed；trades 8、closes 4；品种 m2701+rb2701；CSV 20 行/BOM/17 列）。
   因此 STANDARD 内容测试不是 BLOCKED；但 331 未激活，20:55/08:55 G 通道尚未测。
2. **自动快照 15:05 → 15:30**：`trade_gateway` 改为交易日 **15:30 后**写入（覆盖国债期货 15:15 收盘），
   `source=ctp:<account_id>` 口径不变，**仍是持仓/权益快照，不是正式结算单**。
3. **第三批服务端拉取**：`settlement_fetch_jobs` 队列 + `settlement_fetcher` 进程，**所有有凭证的 STANDARD/DAY_ONLY 账号（active+inactive）**在服务端
   窗口拉取（active/retained 走 G；inactive/non-retained 在精确窗口内走 D 短会话），登录后只补拉/幂等入队；**2026-11-26 起 fetcher 每个本地交易日
   自动入队一次**，`settlement_fetch_jobs.ctp_session_profile` 记录窗口归属，profile 切换会重写 PENDING 窗口
   （迁移 `d7e8f9a0b1c2`）；**真实 CTP T3 未做**。
4. **列表能力更新**：已支持分页（`page`/`limit`/`total`）、日期与账号筛选，默认当前激活账号；同账号同日存在
   正式单时**隐藏** `ctp:<id>` 快照（正式单优先，数据保留）；**不再是固定 50 条/无分页**。
5. **原文与导出**：正式单原文存 `settlement_documents`，**不返回前端**；详情七板块（`parsed/unparsed/absent`
   三态）；单文件 CSV 导出（17 列、BOM）。
6. **B-018 状态**：由 `BLOCKED` 改 **`PARTIAL`**——代码与单次真实导入完成；真实 T3、R0 全量、真实券商样例未做。
   **不得把单次导入或离线测试当 T3，也不得因 CITIC 单次导入直接判 DONE。**

**历史事实（2026-11-19，仅 SimNow 7x24，作为范围限定保留）**

1. **自动导入在 SimNow 7x24 前置上不可行（2026-11-19 结论，仅该柜台）**：SimNow 7x24 前置
   `ReqQrySettlementInfo` 在 2026-11-11～2026-11-19 连续 **9 天** 均返回 `ErrorID=0` 但 `Content` 为空；
   柜台侧没有可拉取的结算单内容。
2. **`import-auto` 语义不变**：仅接收前端提交的文本并解析落库（CTP 标准文本/归一化 CSV），
   **不包含柜台拉取**；不得把“接口存在”误读为“每日自动导入可用”。
3. **替代能力保留**：手动文件导入（必做项）+ 交易日 **15:30** 自动持仓快照（`source=ctp:<account_id>`；
   2026-11-19 当时为 15:05，2026-11-25 改为 15:30）。
   快照是持仓/权益快照，**不是正式结算单**，不得冒充自动导入。
4. **历史行 `id=396` 保留**：`settlements.id=396`（2026-11-11）`settlement_positions=NULL`，按模型口径即
   `source_missing`（当时未留存原始持仓明细）。**保留不删除、不回填**；该日 CTP 探针无历史可查，
   不能用柜台重查结果补写或据此删行。

**恢复条件**

- **正式柜台结算单查询内容**：2026-11-25 已由 CITIC 真实账户满足，B-018 由 `BLOCKED` 改 `PARTIAL`；
  仍需真实 CTP 端到端 T3（交易时段 G/D 通道、窗口边界、断线/空内容、账号切换竞态）与真实券商样例补齐后
  才可评估 `DONE`。**SimNow 7x24 空内容不等于所有柜台不可用，不判代码失败，不新增假 DONE。**

**非目标**

- 不伪造/插值结算单，不以持仓快照替代正式结算，不删除或回填 `source_missing` 历史行；
- 不因**单次真实导入或离线测试**改判 B-018 `DONE`，也不因 SimNow 空内容改判 S-10 场景或 R-17 子项状态。
