# product 角色卡 · AutoTradeSystem

> 本文件自足 = 角色契约（通用）+ 项目知识（专属）。任何 AI 工具的 product 角色开工前完整读本文。
> 工具定义层（`.opencode/agents/product.md`）只是薄壳，可随时再生。

## 角色契约（工具无关）

你是产品分析师。你的方法与项目无关，技术栈和领域规则以项目文档为准。

开工流程：读项目根 AGENTS.md → 读本文件全文 → 按需读路由/派发指定的其他文件。

## 输出格式（交给主 agent，供开发/测试角色消费）

- 背景：为什么做
- 用户故事/功能点：逐条列出
- 验收标准：必须可执行、可测试（给出命令或操作路径，如「后端 pytest 通过」「页面 E2E 通过」）
- 边界与非目标：明确不做什么
- 待确认问题：有歧义列清单，不自行假设

## 经验教训

回报末尾附「经验教训」：本次发现的、换会话还会遇到的信息差或决策（没有则写"无"）。

## 回报主 agent

任务说明全文 + 验收标准 + 待确认问题 + 经验教训。

## 项目知识

## 用户既定偏好（需求分析时作为硬约束）

- 策略：15 分钟 K 线开仓信号 + 3 分钟确认 + 更大级别判断趋势；多品种多策略；震荡高抛低吸、趋势跟随持有
- 回测支持多周期信号（如 15m+60m）；默认主流流动性品种 + 用户自选；暂不做跨品种价差/套利
- 用户策略只允许标准库 + SDK；实例重启恢复无需用户重配，后台记录事故
- 回测与实盘共用同一套策略/风控代码
- 提交：少量大 commit（一个完整逻辑变更），修 bug 可 `--amend` 并入同主题未推送提交
- 无人值守全自动是产品目标：任何新功能要考虑失败自恢复与 fail-closed
- 收盘末根 final bar 发布上限接受 **≤30 秒**（D-82-3）：只影响 PENDING 创建时机，不影响成交
- 手动单与 `live_enabled` 按账号环境区分（**D-87-6=B**）：仅实盘账号手动单校验 `live_enabled`；
  SimNow/仿真账号手动单放行；`status=disabled` 仍全拒；账号模式字段/识别由 architect 设计
- 账号 `environment` **创建时确定，创建后不可修改**：owner 只能在创建时选择（省略按 `UNKNOWN`、
  出口按 LIVE fail-closed），创建后 owner/admin 的普通编辑都不得改；**误标仅 admin 可在账号无任何
  绑定实例（`strategy_instances.account_id` 无引用）时纠正并写审计**；有绑定实例一律拒绝。因此绑定
  实例不会因环境编辑产生运行中 SIM→LIVE（与 D-87-7..12 / B-014 同源；取代旧 D-87-10=A 双向编辑口径）
- 策略、策略版本、回测任务归属**系统用户**（`owner_id`），不归属交易账号；回测不需要交易账号
- 策略实例**不选 SHADOW/SIM/LIVE**：启动时绑定当前激活交易账号，账号只决定执行环境（仿真/实盘）；每用户仅一个 active
- 无 active 账号时**允许创建策略实例（STOPPED）**，仅“启动”被拒；策略可先用于回测/配置，回测不受账号限制（D-16-3=A）
- 切换账号受控（**2026-11-13 裁决覆盖旧“先停实例→取消 PENDING→重启”口径，W-MA**）：切换不再要求先停旧实例；旧实例转 `DRAINING`、旧账号转 retained 继续保护/减仓/撤单/对账，**新单默认走新 active**；切换时取消旧账号未执行 OPEN/UNKNOWN PENDING、**保留 CLOSE** 与保护单；旧账号持仓/挂单留存并强提示；回切不自动恢复 RUNNING
- 用户可见术语中文：PENDING 显示“待执行信号”；SHADOW 用户入口删除；内部回测模式 BACKTEST（保留 BacktestBroker）
- **交易工作台（R-26，2026-12-01 确认）**：持仓/挂单/委托/成交/保护单 5 Tab、默认持仓、每 Tab 分页、成交按时间范围筛选；行右侧图标看详情、持仓行跳品种；挂单可撤单/改价、委托只读；保护单唯一管理入口在工作台 Tab，旧 `/protective-orders` 与侧栏入口**直接删除、不重定向**；下单面板随开仓创建止损/止盈保留；K 线定位为**工作台内 K 线抽屉**（关闭回原 Tab/分页/筛选并高亮原行、不走浏览器返回；同 bar 多笔成交聚合一个标记，点开列表高亮目标成交）
- **保护单口径（R-12，2026-12-01 收口）**：OCO 成组改价统一走表单 `PATCH /api/protective-orders/oco/{group}`；K 线拖线只改被拖的那条腿，**不新增 K 线成组拖线**（原“拖线只改单腿”缺口关闭）
- **扫描多周期口径（R-11.9，2026-12-01 确认）**：扫描支持多信号周期 + 单执行周期，候选按线性顺序评估、**不并行持仓**；运行时仍保持同账号同品种单一 ownership

## 用户可见文案规范（2026-12-13 立项，唯一文案 owner = product）

> 适用范围：`frontend/src` 中所有会渲染给用户的字符串——页面标题/按钮/表头/表单标签/参数名/
> 空态/状态/标签/alert/toast/错误/tooltip/确认框/说明。**不约束**代码标识符、注释、API 路径、
> 内部错误码、日志、测试 fixture。
> 唯一真相源：本小节 + 「内部词禁用/替换表」。`docs/agents/ui.md` 只引用、验收不另立写法；
> 新增术语先入本表再使用。审计过程报告（`/tmp/ui-copy-audit.md`）只是工作输入，**不是长期
> 真相源**；P0/P1 执行清单落在 `docs/backlog.md §2A`。

### 职责边界（谁定、谁验收、谁实现、谁取证）

| 角色 | 负责 | 不负责 |
|---|---|---|
| product（本文） | 术语表、内部词禁用/替换表、状态/动作/错误/空态/单位/日期/称谓/标点规则；P0/P1 裁决；新术语先入表后使用 | 不写代码、不改组件、不决定布局 |
| ui | 按本规范做界面验收：主标题/主状态/主错误是否可理解、内部词是否只在诊断、状态是否与映射层一致、按钮是否说明下一步；截图走查判定 | 不另立一套写法、不发明术语含义 |
| frontend | 实现 owner：文案/映射/常量；模板不直写内部词；跑 `vue-tsc`/ratchet/Vitest/E2E/截图 | 不自行裁决术语取舍、不以「技术更准确」保留内部词 |
| test | 禁用词扫描、截图、E2E，提供证据；不替 ui 判定 | 不改文案、不替 product 定表 |

判定标准：**用户是否需要懂实现细节才能操作**。需要 → 内部词必须替换，或降级到「诊断/详情」
（折叠区/tooltip，默认不显示）。

### 总原则

1. **面向用户**：说明「发生了什么 / 我能做什么 / 下一步怎么办」，不解释系统实现。
2. **中文优先**：除白名单术语外一律中文，不中英混写（「取消所有 PENDING 待执行信号」应写
   「取消所有待执行信号」）。
3. **一词一义**：同一概念全站同译名；同一状态跨页面同叫法。
4. **技术细节降级**：`canonical`/`final`/`ts`/Redis/磁盘/幂等/仲裁等只允许出现在「数据说明」
   折叠区或标题 tooltip，**不得出现在主标题/主状态/主错误**。
5. **可执行**：错误必须给下一步；阻断类必须给恢复入口（跳转/重试/联系管理员）。
6. **不新增无来源术语**：新词先入本表，禁止在模板里临时造词。

### 必须保留的行业术语（白名单）

- 交易/行情：CTP、SimNow、TTS、TQ、K 线、分时、持仓、挂单、委托、成交、保护单、止损、止盈、
  OCO、保证金、结算单、换月、主力合约、开仓/平仓/平今/平昨、多/空、手、tick（仅「最小变动
  价位 / 价格按 tick 对齐」语义）、限价/市价/对价、复权、夏普/最大回撤/胜率。
- 指标：MA/EMA/MACD/BOLL/RSI/KDJ；单位 bps；导出动作 CSV/JSON。
- 首次出现规则：`TQ` 首次写「天勤（TQ）」，其后可写 TQ；`TDX` **一律写「通达信」**，不写 TDX；
  `OCO` 首次可写「OCO（二选一委托组）」；纯缩写标签（CTP/TQ/OCO）可直接用。
- `tick` 在「逐笔/实时估算」语境**不得**写 tick，应写「逐笔 / 实时估算」（见替换表）。

### 内部词禁用 / 替换表（只约束用户可见字符串，禁止机械全局替换代码标识符）

| 内部词 / 实现词 | 面向用户建议词 | 备注 |
|---|---|---|
| bwrap / bwrap 沙箱 | 隔离运行环境 | 策略库入口不再提 bwrap |
| sandbox / 沙箱 | 隔离运行环境 | 运行检查可写「静态检查 → 隔离环境 → 样例模拟」 |
| Redis / PostgreSQL / 数据库（作为状态来源） | 删除该行，或写「实时状态 / 最近保存状态」 | 存储实现与用户无关；数据说明可写「本地保存」 |
| canonical | 正式 / 正式行情 / 正式来源 | 仅数据说明区 |
| final | 正式 / 已定稿 / 完整行情 | 「完整行情到达后消失」 |
| tick（逐笔兜底语境） | 逐笔 / 实时估算 | 价格 tick 对齐仍属白名单 |
| outbox / dispatch | 不展示；必须时写「投递中」 | 内部可靠投递机制 |
| fail-closed | 未配置即阻断 / 无法确认时按最严格处理 / 将阻断 | 必须写清后果，不写英文 |
| idempotent / 幂等 | 重复提交不会重复执行 | 面向用户说明行为而非属性 |
| ownership | 持仓归属 | 表头可写「归属」 |
| DRAINING | 退出中（保护执行） | |
| PRECHECK | 预检 | |
| next_open | 下一根开盘 | 删除英文括号 |
| R-10 | 保证金风控 | 内部编号一律删 |
| M4-F-2 / M4-F-3 | 策略隔离 / 账号隔离 | 需求编号一律删 |
| PLAN / STRATEGY_PLAN | 执行计划（PLAN）首次，后续「执行计划」 | 版本卡一律中文 |
| IR / CODE / LEGACY | 规则策略（IR）/ 代码策略（CODE）/ 历史策略 | 首次中文+括号，后续用中文 |
| kind=CODE / kind=LEGACY | 代码策略 / 历史策略 | 内部 kind 不上屏 |
| schema | 参数定义 | |
| roll_adjust=none | 不复权 | |
| retained | 已切出（保留在线） | |
| reduce-only | 只减仓 | |
| ARMED | 保护中 | |
| severity CRITICAL/HIGH | 严重 / 警告 | |
| manual_required | 需人工处理 | |
| custom_code / form_generated | 自定义代码 / 表单生成 | |
| checkpoint | 任务检查点 | |
| L7/L8（换月语境） | 换月校验 | 不写 L7/L8 |

### 策略类型 / 模型缩写规则

- 首次出现：执行计划（PLAN）、规则策略（IR）、代码策略（CODE）；**后续一律用中文**
  （执行计划 / 规则策略 / 代码策略）。
- 版本卡、列表标签**一律中文**，不裸露 `kind`（CODE/IR/LEGACY/PLAN）。
- 历史版本只写「历史策略（LEGACY）」一次，其后「历史策略」。
- `PLAN` 元数据/规则统一写「执行计划」，`custom_code`/`form_generated` 写「自定义代码 / 表单生成」。

### 状态 / 动作 / 错误 / 空态 / 单位 / 日期 / 称谓 / 标点

- **状态**：全部走 `lib/status_text.ts` 或页面域映射；未映射的新枚举先用中文兜底
  「未知（原值）」并回 product 补表。禁止英文枚举直接上屏（ARMED/ROLLING/LEGACY 等）。
- **动作**：动词+对象（「保存新版本」「停止全部实例」）；破坏性操作二次确认含对象+数量/价格（V12）。
- **错误**：中文主文案 + 下一步；不显示 API 路径/状态码/JSON/英文原文；英文 detail 走 `errors.ts`
  兜底；阻断类用可关闭 `n-alert` + 恢复按钮。
- **空态**：区分「无数据 / 未激活账号 / 加载失败」三类；禁止用 0 或空表冒充数据（V13/V26）。
- **单位**：金额「元」，数量「手」，比率「%」；保证金率按比例 0–1 并在 placeholder 给示例
  （`0.12 = 12%`）；金额带千分位 + 2 位小数，数量整数，价格按 tick 对齐。
- **日期/时间**：日期 `YYYY-MM-DD`，时间 `HH:mm:ss`（容器本地时区，禁止自行换算）；区间注明
  「含起止」；新鲜度用人类语言「超过 3 分钟」，不写 `180s`。
- **称谓**：全站保持**无主语、祈使句**（现有风格），**不引入「您」**，不混用「您/你」。
- **身份**：用户名直接显示 `username`；交易账号只显示 `accounts.name`；禁止用户 ID、资金账号、
  前置地址；**业务 ID（strategy_id/instance_id/run_id）可上屏**（用户需定位），用户资金账号不可上屏。
- **标点**：中文全角标点、全角括号「（）」；**短按钮/短标签/表头不加句号**，提示句/说明段落
  **加句号**；同页统一；英文缩写大写，中英文之间留空格；禁止中英重复（「PENDING 待执行信号」→
  「待执行信号」）。

### 已裁决问题（2026-12-13 用户批准，纳入规范执行，不再作为待确认）

1. `IR/CODE/LEGACY/PLAN`：首次「中文（缩写）」，后续中文；版本卡一律中文（见上「策略类型」节）。
2. `TQ` 保留，首次「天勤（TQ）」；`TDX` 写「通达信」。
3. 「沙箱」统一为「隔离运行环境」。
4. 不引入「您」，保持无主语祈使句。
5. 短提示无句号、段落有句号，作为硬规则。
6. 本轮**不做 i18n**，只做中文；未来若要英文再评估抽 key。
7. 错误映射**允许中文兜底**，但主文案必须可行动；原始信息（英文 detail/错误码/API 原文）
   只进诊断/详情（tooltip/折叠区），不上主文案。
8. 业务 ID（strategy_id/instance_id/run_id）可上屏；用户资金账号、用户 ID、前置地址不可上屏（V18）。

### 更新机制

- 新增用户可见术语/内部词 → 先入本表，再改代码；frontend 不得在模板直接写内部词。
- 规范缺口（现有表覆盖不到的新概念）→ 回 product 补表，不由 frontend/ui 自行裁决。
- 规范与代码冲突：以代码当前用户可见行为为准完成本轮任务，并在回报「经验教训」标注冲突点，
  由主 agent 沉淀修正本表。
- 禁用词扫描清单（供 test）：bwrap、sandbox/沙箱、Redis、PostgreSQL、canonical、final、
  outbox、fail-closed、idempotent、ownership、DRAINING、PRECHECK、next_open、R-10、
  M4-F-2/M4-F-3、kind=CODE、STRATEGY_PLAN、retained、reduce-only、ARMED、`bar` 裸词、
  `[A-Z]-\d+`/`M4-F-\d+` 需求编号。

## 当前阶段（2026-12-10）

- **2026-12-10 S10「IR 参数扫描」`VERIFIED_DONE`（owner=product/backend/frontend；用户明确要求升 VD）**：入口为回测任务详情页「参数扫描」；`POST /api/backtest/scan` 按版本 `kind` 分流，IR/CODE 最新 `runnable` 版本均可扫，LEGACY 仍 422。**IR 口径**：仅扫 `type=int` 参数网格（float/bool/string/enum 不扫；无 int 参数 422 `SCAN_NO_SCANNABLE_PARAMS`）；品种/信号/执行周期按 PLAN 冻结（请求不一致 422 `SCAN_PLAN_MISMATCH`）；网格被 `rule.params` 覆盖 422 `SCAN_PARAM_SHADOWED`；IR 在 `backtest_worker` 内直接执行 `IrBacktestEngine`，不走 bwrap，API 只投递、无 SYS_ADMIN；IR 不复权、前端不显示复权项；**候选 = 网格组合（不乘信号周期）**；响应 `strategy_id`/`strategy_version` 返回实际值；不占配额、不展示规则摘要；CODE 扫描回归不变。**证据（含真实浏览器 + 真实后端 IR E2E）**：后端定向 **115 passed**（含 `tests/application/test_scan_ir.py` 真实 `IrBacktestEngine` 候选执行）、前端单测 **48 passed**、真实 E2E `frontend/tests/e2e/backtest_ir_scan.spec.ts` **1 passed**（真实 IR 策略 `e2e-ir-detail` → 真实 IR 回测任务 → 页面扫描 → 真实 `/api/backtest/scan` 200；`15m → 3m`、`lookback=5`、308 笔、`partial=false`），另有既有回测相关 E2E **5 passed**；`r0f` **4372 passed**、前端 **110 files / 1149 tests**、质量四项全通过。证据 `backend/data/acceptance/20261210/s10/e2e-real/`（`e2e-run.log` + 3 张截图）。复跑 `bash scripts/test/run_e2e.sh tests/e2e/backtest_ir_scan.spec.ts`；seed `backend/scripts/seed/seed_e2e_strategy_ir.py`（新增 int 参数 `lookback`）。**S10 此前的唯一缺项（真实浏览器 + 真实后端 IR E2E）现已补齐。**需求页 `docs/features/ir-scan.md` 转当前基线；`requirements/current.md §0.4` 追加 2026-12-10 S10 delta（叶子 **R-11.9.1**，不改冻结版本号/统计口径）。G-15/G-16 已补录 `backlog.md §6`。
- **2026-12-09 G-09～G-13 收口（owner=backend/frontend）**：G-09 命名/注释存量 2234→1148，前端批次标题/标识符清零、后端测试标识符清零；G-10 sandbox/protocol 收进 platform，strategy_sdk 保持顶层；G-11 kernel 纯化完成（common→domain 0，full-layers+kernel-purity 5 契约 0 broken）；G-12 前端 10 features/4 views、跨 feature deep import 0；G-13 3 个域内环清零。R1a/R1b/R1c、Vitest/E2E、ratchet all 通过。
- **2026-12-09 settlement 按 PASS(SIM) 收口（owner=product）**：真实账号不可得，用户裁定 PASS(SIM) 计功能验收。B-018 **DONE(PASS(SIM))**、T3-SETTLE **PASS(SIM)**；CITIC 真实单、1690 DAY_ONLY G 通道、331 STANDARD 直连探针已通过，STANDARD 夜盘/补拉、D 通道、断线/竞态保留非阻塞观察。`settlement-v2-design.md`/`settlement-fetch-design.md` 永久口径已提炼到 `settlements.md`/`backend.md`，设计页已归档删除。
- **2026-12-08 G-08 收口（owner=architect/backend）**：A 边界 ratchet → B0 kernel 下沉 → B settlement → C account → D market_data → E roll → F execution → G risk_protection → H strategy → I layers。跨域业务边 0、向上边 0、import-linter 例外 0、4 契约 kept；3 个域内模块环仅保留 baseline。**域路由 preflight 已写入 AGENTS.md/workflow.md：新代码未映射、跨域内部 import、向上依赖、新增环均 fail-closed。**
- **2026-12-08 G-01 收口（owner=orchestrator/backend/frontend）**：A/B/C/D + E1/E2/E3 + F1–F5 全部 DONE。E3：strategy_service 4182→118、strategy_live_runtime 5991→120、protective_order_service 2906→356，reviewer 通过；F：API/格式化/helpers 收敛，strategy feature 迁移，StrategyDetail 2810→610、Backtest 2344→475；vue-tsc 0、Vitest 1133、ratchet frontend 0。**剩余 22 条 infra→app 例外转入 G-08 模块边界提取。** 后续顺序：**G-08**（先加 7 个逻辑域 import-linter 契约，再按 settlement→account→market_data→roll→execution→risk_protection→strategy 提取）→ **G-09**（G-09-A 只读盘点已产出；清理在 G-08 落点稳定后）。G-05/G-06/G-07 已被占用，不复用编号。
- **2026-12-06 审计回写（只改文档，未改代码/未 commit）**：**B-8 标 `SUPERSEDED`**（由 `f47b80b` + `c3a41a7` 替代：TQ 具体合约日线 open 生成器 + 交易日首根锚），统一 5 处换月 `ts` 口径为「换月交易日首根锚点：有夜盘 21:00 / 无夜盘 09:00 / 金融 CFFEX 09:30，仅价格校验与前端标记、不代表执行时刻」，`backend.md` 删除过时 `948 verified` 数字，本轮不重生成数据。**O1-P1/O4-P1 升 `DONE`（代码卫生，工作区已修未提交）**：`requeue(force)` 过期重开有效期/显式 `expires_at`、Settings 运行参数下限 fail-closed、payload 同源字段冲突 raise、Decimal 去尾零归一；409 并发窗口审计、CANCEL `outbox_status` 与业务 `status` 分离、e4 迁移表缺失 fail-closed。实测：O1/O4 定向 **72 passed**、settings **13 passed**、迁移 **13 passed**；残余=真实库重复 upgrade 未演练、`requeue` 待 O3 暴露、极端 DB 审计无补偿。**REDIS-P1 标 `PARTIAL`**：心跳异常续写 + 主循环停滞看门狗 + `md_gateway_recover.sh` 已修（`test_md_gateway.py` **31 passed**），但 `md_gateway` 容器 Up 8 天、早于源码 mtime，仍跑旧代码，需维护窗口重启验证。详见 `backlog.md §1.6`、`ops.md`「Redis 停机维护后 md_gateway 恢复」。
- **2026-12-06 B-020 完成（部分平仓后保护单数量联动，方案 A，PASS；仅文档回写）**：**用户 2026-11-27 拍板的方案 A 已落地**——`trade_gateway` 在**成功柜台快照**后统一收敛 ARMED 保护单数量（同一事务先 scope 归零 flat sweep，再按剩余持仓缩量），**手工单按「账号+合约+方向」柜台快照、策略单按 `instance_id` 本地 trades 投影**；只缩不增、零持仓不写 0、OCO 同组同值、换月非终态跳过、行锁、`audit_log(protective.quantity.sync)`、幂等、`RiskEvent` 限频，收敛异常不影响成交/对账/触发；`_execute_protective` 的 `min(单量, 持仓)` 仅保留执行期兜底。**宽限口径**：新单/成交扩量宽限只认 `created_at` + Redis 数量扩量标记（`{prefix}:protective:qty_expanded:<id>`，仅数量扩大写、读失败整批 deferred），**不得用 `updated_at`**（trailing/策略高频改价会永久续期，部分平仓后不缩）。**验收**：`r0f` **4313 passed / 0 failed / 0 error（458.73s）**、定向 **32 passed** + 补充 **5 passed**、**B020-01～13 PASS**；**B020-14 真实 CTP 部分平仓 `BLOCKED(EXTERNAL)`**（2026-12-06 周日非交易时段、无真实 CTP，非本批要求、不判代码失败），登记 `backlog.md §1.4 T3-B020`。证据 `backend/data/acceptance/202612/b020/`（及自动生成 `20261206/b020/`）。**残余**：① 真实 CTP T3 未验（非阻塞观察）；② 同 scope 多张 ARMED 单总量仍可能超配，靠执行期 `min` 兜底（设计非目标）。设计页已按生命周期删除（见 git 历史）。**本轮未改代码/测试，未 commit。**
- **2026-12-05 批次 4 + 批次 5 完成，2026-12 五项收口全部 DONE（只改文档）**：**R-08（策略侧更新保护单）+ R-12（OCO 成组表单改价 / K 线单腿拖线）由 `PARTIAL` 升 `VERIFIED_DONE`（PASS(SIM)）**，R 组 **PARTIAL 归零**；**需求统计：VD 125 / PARTIAL 0 / MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130，需求级缺口 0**（回测/结算/策略保护单/行情全部无缺口）。**批次 4 交付**：SDK v2 `ctx.update_protective` 声明动作（仅记录 `PROTECTIVE_UPDATE`）→ 父进程注入 `spec.instance_id/account_id` → 专用 `update_strategy_protective_order` 只更新**本实例创建且 ARMED** 的保护单触发价/数量（定位键唯一、0 张 NOT_FOUND/多张 AMBIGUOUS fail-closed、数量 ≤ 父单剩余、tick/边界与人工同口径、旧 trailing 拒绝、不同步 CTP、`audit_log(protective.update, source=strategy)`、同值幂等、失败 `RiskEvent`+`INTENT_REJECTED` 不中断 bar）；**删除 `allow_strategy_managed` 布尔旁路**（人工 API 对策略单仍 409）。R-12 补齐 OCO 成组一次 `PATCH /oco/{group}`、K 线单腿一次 `PATCH /{id}`、兄弟腿不变、无成组拖线、抽屉零 PATCH 的页面级 E2E 网络断言。**dry-run 缺陷（本批引入后当日闭环）**：`strategy_dry_run._DryRunCodeRuntime` 对 `PROTECTIVE_UPDATE` no-op，含 `ctx.update_protective` 的 CODE 策略保存/启动 dry-run 零副作用通过（不访问 DB/不写 protective/audit/risk/不因无账号判 FAIL）。**证据**：批次 4 `r0f` **4274 passed/0 failed/0 error**、定向 **192 passed**、`vue-tsc` 0、受影响 E2E **31 passed**、**E12-4-05 = 真实测试 PG 集成 + 真实浏览器 E2E（mock API）**（`202612/batch4/`、`20261205/e12-4-05-strategy-protective-sim/`）；批次 5 `r0` **4388 passed（含迁移）**、全量隔离 E2E **228 passed / 0 failed / 3 skipped**、`vue-tsc` 0、F-80-C EXEMPT 记录完整、旧入口/架构检查 PASS（`202612/batch5/`）。**两批均 PASS(SIM)；真实 CTP T3（真实柜台触发/成交联动/断线）未做，按用户口径不做，登记 `backlog.md §1.4`，不宣称真实验收。** **E12-5-05 已执行：执行计划与批次 4/5 设计页已于提交后删除（见 git 历史）。** 永久教训已沉淀到 `backend.md`（SDK 周期口径 60m、保护单更新边界、dry-run 零副作用）、`test.md`（全量 E2E 门禁/复用与重跑口径）；`current.md`、`backlog.md` 已同步（执行计划已按生命周期归档，见 git 历史）。**未改代码/测试，未 commit。**
- **2026-12-04 批次 3 完成：回测多周期 R-11.9/R-11.12 升 `VERIFIED_DONE`（PASS(SIM)，只改文档）**：**R-11.9** 扫描升级为「多信号周期（1–4，去重按分钟升序）× 参数网格 × **单执行周期**」，`execution_interval` **真实参与成交**（`signal>=execution`；`signal<execution` 预检 **422 fail-closed**，不实现慢执行/排队）；候选 = 信号周期 × 参数组合，**线性串行、同刻最多 1 个活跃候选、不并行持仓**，每候选独立 portfolio/broker/runtime、不写 DB/ownership；稳定排序 + 同输入可复现；单候选失败 `failures/partial=true`，0 成功 422；旧 `interval`/`grid_scan`/前端 `lib/backtest_scan.ts`/假执行周期控件同批删除，前端扫描迁入 `features/backtest`。**R-11.12** 内置/CODE/IR 三路报告统一输出 `execution_interval`/`signal_intervals`（`*_applicable`）与 `roll_*` 三态；内置由 `interval_minutes` 推导（`60m`/`4h`/`day`），用户/IR 真实值；历史报告缺字段**后端不回填**，前端显示「不适用（历史任务未记录）」，不用 `-`/`0` 冒充。**证据**：后端 `r0f` **4080 passed**；A0 对拍门 PASS（固定样本 8 例 + 真实 rb 2025-01-01～11-30、4 次真实换月，不可接受漂移 0；`backend/data/acceptance/202612/batch3/a0/`）；A1/A2/A2b/A3/A4 各自 PASS，**A0 六域（指标/权益/成交/换月/成本/运行语义）零漂移 + 单一实现门禁**；前端 `vue-tsc -b` **0 error**、全量 Vitest **103 files/1076 tests**、定向 E2E `backtest_multitimeframe_scan` **3 passed** + 旧回测相关 **16 passed**（`backtest` 2 + `backtest_scan_permission`/`backtest_settlement`/`backtest_cost`/`backtest_strategy_switch` 14）；UI 真实截图复审通过（`backend/data/acceptance/20261203/batch3-backtest/`）；reviewer 通过（2 严重已修；**残余 1 一般：实现 `SCAN_SIGNAL_INTERVAL_INVALID` 未在设计页 §5.3 列出，待 architect 回写契约，不阻塞 VD**）。统计：**VD 121→123 / PARTIAL 4→2**（余 R-08/R-12），MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130，需求缺口 4→2。**历史报告按字段缺失 fallback、不重跑旧任务；旧扫描请求（含 `interval` 或缺失 `signal_intervals`/`execution_interval`）直接 422，不做隐式映射。** **未改代码/测试，未提交。**
- **2026-12-04 批次 3 A2c 慢执行完成（增量，不改需求统计）**：`signal<execution` **已合法**，撤销此前 422 口径——signal 在信号周期收盘入 pending，execution bar open 按 `created_ts<=exec_bar.ts` 入册，用 **execution open 之前截断输入**在下一根 execution bar open 重确认（趋势仍成立/ATR 止损仍触及，fail-closed）后按该 open 成交；覆盖/反向 `SUPERSEDED`、换月 `CANCELLED_ROLL`、风控 `RISK_REJECTED`、过期 `EXPIRED`，终态不可变、单键唯一、逐笔审计 + `pending_stats`；`signal>=execution` 快执行对拍 A2b **diffs=0**；A3 移除慢执行 422、缺前序数据 `SCAN_DATA_MISSING(cycle=confirmation)`。前端接入慢执行提示/结果视图/pending 统计。**真实离线** rb/TA/MA × `1m→15m`/`5m→30m`/`15m→60m` **9/9 成功、created_total=1704**（2025-09，**非实盘/无 CTP**）。证据：定向 pytest **150 passed**、`r0f` **4102 passed**、`vue-tsc` 0 error、Vitest **103 files/1083**、UI 复审通过、reviewer 通过；`backend/data/acceptance/202612/batch3/a2c/`、`backend/data/acceptance/20261204/batch3-backtest/`。**R-11.9/R-11.12 保持 VD，统计仍 123/2**。残余：`CANCELLED_ROLL` 真实换月样本缺失（固定样本覆盖）、A2b 证据外部、真实离线仅 2025-09/3 品种。**只改文档；未 commit。**
- **下一阶段：无新批次（2026-12 五项收口批次 0～5 已全部 DONE / PASS(SIM)）**。剩余均为**非阻塞残余**：① **真实 CTP T3**（保护单真实柜台触发/成交联动、CTP 断线、换月自然切换等）按用户 PASS(SIM) 口径不做，统一登记 `backlog.md §1.4`（T3-CTP / T3-ROLL / T3-SETTLE 等）；② **E12-5-05 已执行**：执行计划与批次 4/5 设计页已于提交后删除（见 git 历史）；③ 后续新需求按 `current.md` 冻结号 + delta 流程另立，不自动复活已关闭项。

- **2026-12-03 批次 2 完成：策略编辑器 R-01/R-03/R-09 升 `VERIFIED_DONE`（PASS(SIM)，只改文档）**：**R-01** 详情源码/历史版本统一 CodeMirror（`.cm-editor`，高亮/行号/缩进、运行中只读，旧 textarea 删除）；**R-03** 参数按 `PARAM_SCHEMA` 四类结构化（数字/布尔/枚举/文本）、label 不显示 key、非法值内联错误、payload 结构化生成，旧 `schemaText` 裸 JSON 主路径删除；**R-09** 保存/启动策略触发**分层沙箱 dry-run**（最小启动层：代码加载/语法/import 白名单/敏感名/入口映射 + 真实 bwrap worker；短样例模拟层：多品种/多周期样例 bar + fake broker + 异常/intent/ownership/风控/超时），**零副作用**（不写 `trade.order`/`strategy_order_intents`/订单/持仓/保护单、不连真实 CTP/行情），**失败 fail-closed、拒绝保存/启动、不得启动 LIVE**；运行检查面板展示语法/导入/沙箱结果。**ACL/worker**：`strategy_validation` 独立进程（无 DB/CTP、不读 `.env`、只挂 backend、无公开端口、Redis 请求/响应），validation 专用 ACL 不能访问 trade key；`api_dashboard` 不加 cap、dry-run 不回退 API 本地执行；**`VALIDATION_REDIS_URL` 必填 fail-closed（不回退 `REDIS_URL`）**。旧 `/validate` 删除。**证据**：后端 `r0f` **3994 passed**、前端 `vue-tsc -b` **0 error**、全量 Vitest **102 files/1056 tests**、定向 E2E **7 passed**（`strategy_editor` + `strategy_editor_dry_run`）、**真实部署栈 API→`strategy_validation` dry-run 200 PASS**（API 无 bwrap 权限、validation 有 bwrap）、reviewer 通过（2 条严重已修，残余 1 条一般：`VALIDATION_REDIS_URL` 必填 vs 设计回退，以必填 fail-closed 为准、待 architect 统一设计页）、**UI 真实截图 7 张复审 0 P0/P1**（`backend/data/acceptance/20261202/batch2-strategy-editor/`）。**UI P2 最终收口（2026-12-03）**：B2-UI-02 折行续行缩进（CodeMirror `.cm-line` 悬挂缩进 + 真实 Chromium 几何断言）、B2-UI-03 操作卡重复错误（保存表单顶部 `formError` 保留，属不同错误源）、B2-UI-04“下方”改“上方”、B2-UI-05 截图统一激活 E2E-W3-A 均 **FIXED**；B2-UI-01 主题口径 **ACCEPTED**（保留现有 Naive primary 绿色主操作，蓝色 `--accent` 用于信息强调/导航，不再判为缺陷，已同步 `docs/agents/ui.md` 基线文字）。**E2E 拆分**：`ui_acceptance_offline.spec.ts` 拆为 `settlements_equity_range.spec.ts`、`settlements_records_import.spec.ts`、`protective_order_precision.spec.ts`、`strategies_ui_management.spec.ts` + `ui_acceptance_helpers.ts`，旧文件删除；拆分后 4 spec **5 passed**、策略 dry-run **6 passed**、命名门禁 **6 passed**。技术残余（Redis List 非 at-least-once、v1 无缓存、样例级风控、validation 单点、无真实 T3）为 **ACCEPTED/DEFERRED 已接受设计限制，不属批次 2 缺陷、不阻塞**（详见 `backlog.md §1.9` B2-UI-01～05 + 技术残余表）。统计：**VD 121 / PARTIAL 4 / IU 0 / MISSING 0 / SUPERSEDED 4 / BLOCKED 0 / EXEMPT 1 / 合计 130**，需求缺口合计 7→4（余 R-08/R-11.9/R-11.12/R-12）。**R-01/R-03/R-09 不要求真实 T3**。**下一批 = 批次 3（回测 R-11.9/11.12，计划已归档，见 git 历史）**。**未改代码/测试，未提交。**

- **2026-12-02 R-26 批次 1 + 尾项完成（只改文档）**：**R-26 交易工作台保持 `VERIFIED_DONE`（PASS(SIM)）**——`/dashboard` 就地升级五 Tab（持仓/挂单/委托/成交/保护单，默认持仓）、每 Tab 分页、成交时间筛选（默认今日）、行详情、持仓行跳品种、挂单撤改（二次确认）、委托只读、保护单唯一入口（新建/编辑/撤销/OCO 成组改价）、工作台内 K 线抽屉（**默认周期 `day`**、与 `/market/:symbol` 共享 `ats.market.interval.v1` 及可用周期集合含 4h、同 bar 聚合、保护线只读、关闭回原 Tab/页码/筛选并高亮原行）、UTC ISO、跨日重置；旧 `/trading`、`/protective-orders` 已 404，HomeView/ProtectiveOrdersView/OpenOrdersCard 删除、旧测试迁移。**尾项**：**F-116 CLOSED**（`kind` 服务端全量，列表/total/统计同集合）、**F-117 CLOSED**（`oco_group` 按组读取完整腿、跨页可改价、半组 fail-closed）。**证据**：前端 `vue-tsc -b` **0 error**、全量 Vitest **100 files/1032 tests passed**、定向 E2E **25 passed**（drawer 4 + protective/workflow 21，分两次运行）、后端保护单定向 **50 passed**、`r0f` **3912 passed（332s）**；reviewer 通过（无严重，周期 fallback/可用集合一般项已修）；**UI 审（真实 Chromium 截图）复审通过**：初次 4 条 P1（保护单统计色、OCO 当前值裁切、5 根 fixture 下 K 线主副图误读、760 抽屉不显示成交列表）已由 frontend 修复并复验 **0 P0/P1**；残余 5 条 P2 仅记录不阻塞（OCO 输入无千分位、主操作按钮青绿色与基线文字不一致待以 theme 为准、风险度绿色标记语义、买卖点密度、日线 bar 标题含 `00:00:00`，见 `backlog.md §1.8` R26-UI-06～10）。截图证据 `backend/data/acceptance/20261202/r26-batch1-ui/`（gitignored），脚本入口 `bash scripts/test/ui_audit.sh [任务名]`（默认 `r26-batch1-ui`）。统计：**VD 118 / PARTIAL 7 / MISSING 0 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130**，需求缺口合计 7。**当时下一批为批次 2 = R-01/R-03/R-09 策略编辑器 + 完整方向沙箱 dry-run（已于 2026-12-03 完成并升 VD，见上条）**；R26-UI-06～10 为本轮真实截图审残余 P2，R26-UI-01～05 为上一轮离线审保留记录，均**不进批次 2、不阻塞**；**R-26 不要求真实 T3**；R-12/R-09/R-11.9 等其余状态不变。**未改代码/测试，未提交。**

- **2026-12-01 Phase 0 盘点 + 需求收口（只改文档）**：① 新增 **R-26 交易工作台**（`MISSING`，叶子 129→130，**路由方案 A：`/dashboard` 就地升级、不新增 `/trading`、不重定向**），信息架构与 K 线抽屉口径见上「用户既定偏好」，批次/验收/待确认见 `current.md §0.4/§8.1/§11.1 Q21`、`backlog.md §1.8`；② **R-12 口径收口**（OCO 成组改价走表单、K 线拖线只改单腿，P-05 关闭；仍缺页面级 E2E，暂不虚升 VD）；③ **R-09** 沙箱 dry-run 升级为**尽量完整方向**（保存/启动运行检查：代码加载、语法/import、bwrap 启动、样例 bar 多品种/多周期短模拟、fake broker/无真实交易/无网络、异常/intent 合法性/基本 ownership/风控/超时；失败 fail-closed、不允许启动 LIVE；验收 **PASS(SIM)**、不要求真实 T3；保持 `PARTIAL`）；④ **R-11.9** 确认扫描多信号周期 + 单执行周期、线性候选、不并行持仓（保持 `PARTIAL`）；⑤ **F-80-C → `EXEMPT`**（用户决定跳过 LIVE 无行情 UI，不冒充真实 T3；CTP 订阅/退订 `error_id=0` 证据保留）；⑥ 设计页处置：`_adj/_b4/_b6` 永久口径已提炼到 `backend.md`/feature 页，已核对并删除（见 git 历史）；`settlement` 两份保留至 T3。**统计：VD 117 / PARTIAL 7 / MISSING 1 / EXEMPT 1 / SUPERSEDED 4 / BLOCKED 0 / 合计 130**；真实环境仍按 **PASS(SIM)**，不要求真实 T3。**未改代码/测试，未提交。**

- **2026-11-26 结算窗口按账号 profile（1690 DAY_ONLY 实测通过；全窗口/全通道 T3 未做，仍 PARTIAL）**：`trade_accounts.ctp_session_profile` 扩为三档 `STANDARD`/`SIMNOW_7X24`/`DAY_ONLY`（迁移 `c6d7e8f9a0b1`，down_revision `e9f0a1b2c3d4`）。CTP 服务窗口（行情+交易同门控）：`STANDARD` 工作日 08:55–15:16 + 夜盘 20:55–次日 02:35；`DAY_ONLY` 工作日 08:55–15:16 无夜盘；`SIMNOW_7X24` 每天 16:00–次日 09:00；三档窗口外 trade 均不启动/不重连（`STANDARD` 不再“常连”）。结算自动拉取按 profile：`STANDARD` 主窗 20:55–23:00/次日补拉 08:55–09:20；`DAY_ONLY` 无主窗/次日工作日 09:00–09:30（周五顺延周一）；`SIMNOW_7X24` **不拉结算单**（入队/登录补拉/启动补拉/人工 retry 全跳过，遗留 job `CANCELLED(UNSUPPORTED_PROFILE)`）；全局信封 18:30–23:00/08:00–09:30，job 的 `next_attempt_at`/`window_deadline` 是精确账号窗口。自动入队覆盖所有有凭证的 `STANDARD`/`DAY_ONLY`（active + inactive）；inactive 在精确窗口内由 D 直连拉取，人工 retry inactive 允许；SIMNOW 仍不建 job。**状态**：backend 定向 283 passed、MIG 98 passed、R0f 3687 passed、前端 `vue-tsc` exit 0 + Vitest 11 passed、reviewer 复审通过（严重 0）。**2026-11-26 开盘实测（1690 DAY_ONLY）**：08:19 部署迁移并显式设 1690=`DAY_ONLY`；CTP td **08:55:06** ready、md **08:55:12** ready、08:55:17 对账通过；09:03:15 `job=3 / 2026-11-25` 经 G 通道 **SUCCESS**（9599B），导入 `settlements.id=875`（`source=ctp`、`parse_status=parsed`、Balance=997850.57、Commission=2649.43）；证据 `backend/data/acceptance/20261126/t3-settle-dayonly/`。**2026-11-26 代码收口**：fetcher 增加每日定时入队（窗口外也执行，日历异常 fail-closed），`settlement_fetch_jobs` 增加 `ctp_session_profile` 快照列（迁移 `d7e8f9a0b1c2`），profile 切换重写 PENDING 窗口；提交 `ada4f96`；随后用户确认 inactive 也应由服务端拉取，提交 `e146369` 允许 inactive 在精确窗口内走 D（active/retained 仍 G-only），定向 131/R0f 3702，reviewer 通过。**331 11-26 job 已排到 21:12–23:00，待真实 D 验证。****331 STANDARD（inactive）直连探针**：2026-11-25 正式结算有内容，导入 `settlements.id=876`（m2701+rb2701、trades 8/closes 4、CSV 20 行/BOM/17 列，证据 `20261126/settlement-331-multiproduct`）；因此 STANDARD 内容并非 BLOCKED，但 331 未激活，20:55/08:55 G 通道未测。**未做**：331 真实 D/STANDARD 窗口实测、STANDARD 真实 G、断线/空内容/账号切换竞态、retained-only 真实 T3。**账号现状**：318 `SIMNOW_7X24`、331 inactive（有正式单能力）、1690 active=`DAY_ONLY`。**B-018 / T3-SETTLE 仍 `PARTIAL`，不升 DONE；需求统计不变。** 见 `settlements.md`、`inventory.md §8.9/§8.10`、`backlog.md B-018`/`§1.4 T3-SETTLE`、`settlement-fetch-design.md §3/§5/§8`。

- **2026-11-25 T3-UI-IU 收盘补证 + 当前剩余**：`backend/data/acceptance/20261125/t3-ui-iu/` 前端定向 **40 passed**、后端定向 **81 passed / 109 deselected**、`vue-tsc` exit 0；用户确认 `PASS(SIM)` 算功能验收通过、不等真实场景——**U-01/U-07、P2-03/P2-04/P2-08 共 5 条升 VD**，矩阵 **VD 117 / PARTIAL 8 / IU 0 / SUPERSEDED 4 / BLOCKED 0**，无 IU；`W-MA-A/B/C/D` 已由 2026-11-25 双账号持仓/重启证据升 VD。T3-CTP/T3-ROLL 已 PASS(SIM)，不再等真实场景；真实剩余功能组为 **T3-SETTLE、B-005 soak（DEFERRED）、R0 at HEAD**；T3-COST 按用户裁定 `EXEMPT`（不做自动校准，管理员手工维护）；W-MA-F SimNow 段已 PASS(SIM)；用户 2026-11-25 裁定真实券商双账号以 SimNow 双账号替代，W-MA-F 已无 BLOCKED；R-23.3 已按 PASS(SIM) 关闭。证据 README 明确 P2-04/P2-08 无收盘 CTP 边界，不冒充真实 T3。
- **2026-11-25 结算第一/二/三批（代码+离线完成，真实 T3 未做）**：① 第一批：自动持仓快照 15:05→**15:30**（覆盖国债 15:15 收盘，仍 `source=ctp:<account_id>`、非正式单）；列表支持 `start_date/end_date`（CST 含起止）、`page/limit`、`total`、稳定排序；同账号同日有正式单（`source NOT LIKE 'ctp:%'`）时隐藏 `ctp:<id>` 快照（数据保留）；前端记录列表默认当前激活账号，账号下拉（当前激活/全部/本人具体）、日期范围、默认 20 条/页（20/50/100）、总数分页、筛选变化回第 1 页。② 第二批：正式单原文独立表 `settlement_documents`（`raw_text` 不返回前端/不日志/不 audit/不 CSV）；七板块结构化 sections（`parsed/unparsed/absent` 三态）；详情 API；单文件 CSV 导出（17 列中文长表/BOM/固定板块顺序/注入防护）；旧行 `legacy_missing`、快照 `snapshot_only`、JSON `raw_missing` 降级。③ 第三批：`settlement_fetch_jobs` 队列 + `settlement_fetcher` 进程；窗口 `18:30–23:00`/`08:00–08:50`；双通道（G 复用 `trade_gateway` 会话，明确 `NO_SESSION` 且非 active/retained/非交易时段才 D 直连；`GATEWAY_UNAVAILABLE`/`SESSION_NOT_READY` 不降级 D）；全局 owner lease/会话节流/错峰；登录后幂等入队不阻塞；观测 API `/api/trading/settlements/fetch/{summary,jobs}`（admin-only）、CLI `scripts/agent/settlement_fetch.py`、healthz 含 `settlement_fetcher`。④ **迁移主线到 `e9f0a1b2c3d4`；CITIC 真实结算单已导入**（`sections_status=parsed`，funds 8 项 + cash_flows 1 行，导出 CSV 200/BOM/17 列，真实行 870）。⑤ **测试（实现者报告，非 T3）**：S2 sections/export/detail/import、S3 fetch jobs/fetcher/gateway/auth/observation；MIG 95；r1a 1480/r1b 1154；前端 Vitest 21/R-17 E2E 1/7。**未完**：真实 CTP 端到端 T3（W3-22）、R0 全量、真实券商样例；B-018 的 SimNow 7x24 空内容仍存在但 CITIC 有内容。**工作区有大量改动与两份设计页未提交**（`settlement-v2-design.md`/`settlement-fetch-design.md` 保留，真实 T3 未收口不归档）。**不改 R-17 六项 VD 与需求统计**：新增能力属扩展，真实 T3 待验，B-018 记 `PARTIAL`（证据待补），不虚假升 DONE。详见 `docs/features/settlements.md`、`backlog.md B-018`/`§1.4 T3-SETTLE`、`current.md §0.4`（2026-11-25 delta）。
- **2026-11-24：** 行情列表/详情统一 1m 当日序列（21:00 切日、15 天窗口改目标日+10s 缓存）已提交 `fe47491`；outbox 设计页按生命周期归档（永久口径 `system-trading.md`「交易指令可靠投递（DB Outbox）」）；用户明确“不是禁止实盘，而是暂无实盘账号”，已将 `LIVE_EXECUTION_CAPABILITY` 代码默认值改为 `PASS`（不再依赖部署时记得加 env），并重载 api_dashboard/strategy_core（当前 env 未设置该键，走代码默认值）。**能力门禁开放不等于真实 LIVE 已验证**：无真实实盘账号，R-23.3 仍 `PARTIAL`，真实 `next_open`/双账号带仓记 BLOCKED(EXTERNAL)。
- **阶段**：运行态/真实链路验收 → **12 场景实现与复验**。**2026-11-22 摘要：W-MA-E 由 E2E-MOCK 转真实后端并升 VD（定向 5 passed、受影响 29 passed），全量隔离门禁 191 passed / 3 skipped / 0 failed（早期快照 172 passed 见 `f3c4c0a`/`20261122/e2e-isolated`；W-MA-E 证据 `20261122/wma-e`），仅作离线门禁，`@ctp` 0 用例、真实 CTP lane 仍 OPEN；当时矩阵 VD 104 / IU 7（剩余全为真实环境项）。** **2026-11-21 摘要：换月 F/G/G3/H 与成本模型离线批次完成（成本 seed 86 全品种：21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似；成本 E/T3、换月真实 T3 待交易时段；账号隔离 BLOCKED）；R-23.4 仍 `PARTIAL`，离线完成不升 VD。**S-01～S-12 设计已于 2026-11-07 通过（`inventory.md §六`）；范围与默认取舍见 `inventory.md §六/§八`（原 12 场景矩阵文档已收口删除，git 历史保留）；R-10 永久口径见 `system-trading.md`「R-10 策略级保证金风控」。**进度真相以本文件「当前阶段」与 `git 历史/backend/data/acceptance`（历史证据）为准**，本文件只做阶段摘要。**等待实盘/真实事件的验收项（换月 T3、成本结算单校准、W-MA-F、CTP 真实 T3/断线）统一登记在 `backlog.md §1.4`；换月/成本设计页已删除，永久口径见 `system-trading.md`；CTP 设计页已删除，永久口径见 `system-trading.md`「CTP bar / 策略选源 / 保护单回退」、`inventory.md §8.8`。**
- **12 场景加速批次（2026-11-09 用户确认）**：按 B0→B1→A→B→C1→C2→D 推进；**R-10 策略级保证金风控纳入 C2**。
- **W12-A（2026-11-10）**：S-01/S-02/S-11/S-12 + F-11/F-71/F-72 PASS；A UI 返工完成并签收；**已提交 `6d66773`**。
- **W12-B/C1（2026-11-11）**：代码、后端 reviewer、UI、test、最终 **R0 1489 passed**；保护单策略维护 C08/C09 后端锁死 409 `PROTECTIVE_STRATEGY_MANAGED`；**最终已提交 `7210f1d`**（`f5f4d36`/`c374bdd` 为过程提交，不作最终 hash）；B-002/B-006 CFFEX+INE 实际开平、保护单止损触发/OCO 改价、B-012 双写均通过；331 最终 0 仓。
  - **真实链路**：331 已清 0 仓；B-002/B-006/B-012 均完成。
  - **保护单 API 冒烟**：早期两次因 SimNow 不撮合 BLOCKED，后随 S-05/S-06 真实触发验收闭环。
- **W12-C2（2026-11-11）**：**DONE——功能/UI/test PASS；已提交 `e0cf3d1`**。
  - **R-10**：默认单品种 30%/总持仓 90%；策略版本可覆盖两个参数；手工单不受 R-10 限制；设计页已改。
  - **门禁**：backend 定向 85 passed；r1a 495 / r1b 392；正式 E2E `strategies.spec.ts + strategies-risk.spec.ts` 8 passed；新增 `frontend/tests/e2e/strategies-risk.spec.ts`。
  - **UI 复签**：5 个 P1 闭环；P2 D1/D2/D3（STOPPED toast/说明、USER 类型英文）仅记录不阻塞，已入 `backlog.md` UI 债。
- **W12-D（2026-11-12）**：**DONE（门禁）**——R0 **1661 passed**、R1b **421 passed**、全量 E2E **96 passed**；2 项 `market_quotes`（114/160）后续已 PASS；**F-72 夜盘分时 22:08 复跑 PASS**（1 passed，TIME-BLOCKED 解除，D 批无已知 E2E 失败）；本地遗留修复已随 `021a050`（后端）/`83f3832`（前端）提交；**F-03 已提交 `83f3832`（CLOSED/DONE）**。
- **F-10 人工平仓异步（2026-11-12）**：**DONE/PASS**——SimNow 331 实盘仿真 rb2701 开 1 手 @3027 FILLED → `POST /api/trading/close-tasks` 202 → 平仓 FILLED @3025，持仓 1→0、任务 COMPLETED；重复提交 409 `CLOSE_NOT_AVAILABLE` 无第二笔委托；不自动撤单；清理后 318 active；switch-preflight 修复后 318 有 2 个 BROKER 持仓时返回 2/available=true；定向 E2E 4 passed、UI 签收 PASS；证据 `backend/data/acceptance/20261112/f10-real-ctp/`、`f10-ui/`、`f10/`。
- **F-80 行情分源与 CTP 服务窗口（2026-11-13，已提交 `4dfdb60`）**：`md:last:{symbol}` 改为 **TQ-only**（只 `tq_stream` 写），CTP 写账号+合约级 `md:ctp:last:{account_id}:{contract}`；应用统一经 `QuoteSnapshotReader` 选源，**LIVE 无 CTP 即 `quote_unavailable` fail-closed**（开仓/保护单/R-10），SIM TQ 主、CTP 整体兜底；行情会话已由 **W-MA 升级为多账号 md 会话**（`bcfb99f`，见下）。账号级 **CTP 服务窗口**落到 `trade_accounts.ctp_session_profile`（`STANDARD` / `SIMNOW_7X24`），**同时控制行情与交易连接**：`SIMNOW_7X24` 两网关都仅在 **16:00–次日 09:00** 服务，窗口外 `md_gateway` pause、`trade_gateway` 不启动/不重连并 INFO 下次窗口开启；`STANDARD` 行情走标准日盘/夜盘时段、交易常连。**不按账号名/前置/env 猜测**；migration `b9c0d1e2f3a4` 已执行（列/约束 rename），318 已显式 `SIMNOW_7X24`，20 项 E2E 通过。**reviewer PASS、UI PASS；F-18 13:30 PASS、B-013 16:00 窗口恢复 PASS**；永久口径 `inventory.md §8.8/§8.9`。（**2026-11-26 更正：profile 已扩为 `STANDARD`/`DAY_ONLY`/`SIMNOW_7X24` 三档，`STANDARD` 也受窗口约束、不再“交易常连”，见本文件「当前阶段」首条**）
- **W-MA 多账号在线执行（2026-11-14，已提交 `bcfb99f` + 收口 `3b9067c`）**：把账号切换从「断开旧账号」改为 **active（新单默认）+ retained（旧敞口继续在线）并存**。`AccountRuntimeRegistry` 统一判定 retained 四类来源（POSITION / PROTECTIVE / CLOSE PENDING / 未完成委托）；`trade_gateway` 保留 retained 会话（OPEN 拒绝，减仓/撤单/保护/对账放行），旧实例转 `DRAINING` 只消费 CLOSE/保护；`md_gateway` 单进程多账号 CTP md 会话（独立 `flow_dir`/worker/订阅，容量默认 4，超限 fail-closed）；切换取消旧账号 OPEN/UNKNOWN PENDING、保留 CLOSE。reviewer 一般项收口：预检 UNKNOWN fail-closed、activate 服务端复核 owner/容量（409/422）、disabled/删除硬关闭 + P1、`intent_hint` 归一、快照 180s 新鲜度。**状态**：W-MA-A/B/C/D 已实现并提交，W-MA-E 前端+Vitest+E2E mock 完成（`ecd9e0b`）；**双账号切换 318↔1458 真实 PASS（`20261118/intraday-accounts`）；带仓 retained/保护/减仓/撤单/断线 BLOCKED；真实券商段 DEFERRED → B-017**。门禁：R0 1925→1936 passed；前端 389 Vitest passed；后端定向 292/269/273/294/381 passed + ruff。永久口径见 `system-trading.md`「多账号在线执行（W-MA）」；真实验收见 `backlog.md §1.4` T3-WMAF。
- **TQ 全量 86 品种（2026-11-14，已提交 `52238d7`）**：compose 默认 `TQ_SYMBOLS` 置空 → 回落全部注册品种（86），替代历史 33 品种保守配置。**2026-11-17 口径（已提交 `daeca3b`）**：tq_stream 只订阅 quote + 1m（86+86 序列），3m/5m/15m/30m/60m/4h/day 全部由 1m 本地 session 聚合，不再有 344 个多周期订阅；其余 2026-11-14 的 86×4 验证数据为历史证据。
- **行情链路改造（2026-11-17，已提交 `daeca3b`/`567650a`/`79b2181`/`2a6ff26`/`4b1b836`）**：① TQ 只订阅 quote+1m、大周期本地聚合；② 快照 TTL 600s→14 天，新增 `closed` 收盘质量（可展示、`executable=false`、保留 last/pre_settlement/change），`stale` 只用于盘中异常；③ CTP 不发布 canonical `md.bar`（bar 唯一 canonical 写者仍是 tq_stream；2026-11-22 起 CTP 另发布源频道 `md.bar.ctp.{symbol}`，canonical 由 tq_stream 仲裁发布）；④ MANUAL_VIEW 开详情页动态订阅 CTP（默认 TTL 60s、前端 30s 续租），去固定 `rb2701` bootstrap，无权限如实展示；⑤ `build_intervals` 默认保留既有官方 K、只补空白 ts，`--replace` 才覆盖；maintenance 16:30 增加末根/末桶完整性门禁；⑥ **day 缺首根**盘中发布 `partial=true/final=false` forming（只展示、不落盘、不驱动策略），REST 同口径；前端 partial 只更新 close、不覆盖 REST OHLCV 并显示「日线数据不完整」；tq_stream 启动用本地完整当日 1m + TQ 覆盖 seed，避免 day open/high/volume 失真。**状态**：真实证据 `20261117/night-remaining`（closed 跨源 1 passed）、`20261117/day-open`（8 周期/MANUAL_VIEW；日线末根 FAIL 后修）、`20261117/day-partial-page`（盘中 partial PASS，R1 已随 `1ef33c0` 修）、`20261117/day-partial-final`（修复后逻辑/提示 PASS；**13:30 实时项因休市仍待补验，非代码失败**）。需求不新增叶子，TQ/CLOSED/MANUAL_VIEW 归 F-80 子项。
- **行情中心性能（2026-11-18，已提交 `75e73a1`/`4a530e5`/`4b3583f`）**：列表从 86 个 `md.tick`（5 条 SSE）改为**单频道 `md.quotes.batch`**（tq_stream 0.4s 汇总、内容去重、精确白名单），前端 **250ms 合并** + 卡片/Sparkline 缓存 + `v-memo`，5s REST 保留为断线/慢网兜底；**LIVE 列表权威价格仍只来自 REST（CTP）**，batch 的 TQ 报价被 `mergeTickQuote` 整条拒绝（F-80 预期）。详情 K 线改为 **1500 首屏 / 750 分页 / 上限 3000**，实时只更新末根不 `resetData`，其他周期 bar 不触发当前图重算。真实证据：`20261118/market-back-lag`（真实收盘态 + 注入盘中≈300 msg/s：点击 746→283ms、返回再点 330→106ms、hover 98→28ms、tick 处理 123→263/s）、`market-click-block`（定位加载遮罩 `pointer-events:none`，骨架替代已提交）、`close-1500`（收盘 `closed`/最后桶 final/MANUAL_VIEW TTL）；**真实夜盘 `20261118/night-live`（21:36–21:41）已取得：单 `md.quotes.batch` SSE 1 连接、86 品种、1.62 帧/s、hover p95 1ms、点击 174ms、返回再点 72ms、返回长任务 70ms、K 线窗口 1500/末根实时 → P2-16 关闭（PASS）**；返回瞬间长任务（70ms，基线 62–88ms）仍记 P2-15/P-32 OPEN；`market_responsive` 5–7 passed、`kline_window_perf` 1 passed。
- **B8 Strategy IR/PLAN 与多周期运行时（2026-11-18，代码已提交；B8-F 证据收口）**：`3a38a4f`（B8-A/B/D）、`f3d446b`/`1254c62`/`62d5279`/`06f3055`/`06c7c50`（B8-C1～C5）、`d8f5f8c`（B8-E）、`6c8eb37`（补 `code_entrypoints` 迁移）。已实现 `kind/plan/ir` + 四表、IR/CODE live runtime、SDK v2/沙箱、ownership/intent/状态事件/timeline、前端 Wizard/条件树/状态面板/回测时间线、旧运行时退役（LEGACY/NULL 拒绝）。**B8-F 收口（`20261118/b8f`）**：F-01 真实 API 负路径 8 项 422 + expand hash 一致；F-02 真实回测 rb 15m→3m、rb 60m→15m、rb+IF 双品种（lookahead/execution 全 PASS、timeline 齐全、next_open 实据）；F-03 LEGACY 启动 422 `LEGACY_STRATEGY_RETIRED` + supervisor 拒绝/审计/RiskEvent、首 IR SIM 实例真实 RUNNING、真实浏览器规则页/实例面板 2 passed；F-04 LIVE 临时账号启动 422 `EXECUTION_CAPABILITY_UNAVAILABLE`（未启用）。**需求判定：R-23.1/R-23.7/R-23.8 → `VERIFIED_DONE`；R-23.2/23.3/23.4/23.5/23.6 当时保持 `PARTIAL`**（断线/单品种缺口、LIVE 未启用、手工平到 0/换月/账号隔离、SDK 越权负路径、规则页动作 `undefined`）；父项 `PARTIAL`。**本轮更新：R-23.6 修 `undefined` 升 VD（P-31 关闭）；R-23.5 由 `TestRealBwrapZeroTradeOrderBus` 4 passed（真实 bwrap + 生产 supervisor + 总线替身零 `trade.order`/零 intent）升 VD；R-23.2 仅补 bar 缺口注入仍 PARTIAL；R-23.3 保持 PARTIAL（SIM 段 PASS，仅 LIVE 子段 BLOCKED）；R-23.4 夜盘 318 有窗口但无持仓/无第二 active、未真实下单，仍 PARTIAL。不得用提交/生产 health 冒充验收证据。**
- **R-23.4 两子场景 T3 + 长稳 soak + 显示修复（2026-11-20）**：
  - **R-23.4 手工平到 0 T3 PASS**（`20261120/r234-limited`，331/STANDARD + 真实 ag 行情，代码基线 `ce550b6`）：实例 1 手 LONG FILLED @9858 → 手工平 FILLED @9855 → `OWNERSHIP_RELEASED external=true reason=FLAT`（remaining 1→0）→ 柜台 0 仓/0 活动委托。
  - **R-23.4 外部持仓不接管 T3 PASS**（`20261120/r234-external`）：手工开 ag2702 LONG 1 手、ownership 0 行；IR 实例连续 3 根 bar `INTENT_REJECTED RECOVERY_OPEN_BLOCKED`，实例订单 0/ownership 0，柜台仍 1 手未加仓；结束手工平至 0。
  - **换月 T1 探针发现问题（已于 2026-11-21 落地提交）**：当时 CLOSE 报单合约/价格/回填一致性缺口、修复仅在 `git stash@{0}`；**该补丁已于 2026-11-21 重放并提交 `8a1c39a`**。**账号隔离仍 BLOCKED**（需第二 active/真实双账号带仓）。因此 **R-23.4 保持 `PARTIAL`，不假 VD**。
  - **R-23.2 真实网络断线 BLOCKED**：隔离 E2E 栈无法注入真实 `md_gateway`/TQ 断线；bar 缺口注入仅 T1。R-23.2 保持 `PARTIAL`。
  - **两个长稳 soak PASS（真实 lane）**：`keepalive-soak-real`（6.0m/28 采样：DOM −0.02%、listeners 0%、ES 恒 1、KLine 身份稳定/Δcanvas 0、86/86 卡片复用、静置 5min heap +3.69%、隐藏冻结/恢复 4ms 补报价、FPS 60.6–61.9、仅 warmup 74ms 长任务）与 `worker-soak-real`（20 往返 + 5min 静置：nodeGrowth −0.07%、listenerGrowth 0、heap +7.5%、worker 响应比 1、隐藏期间 0 请求/恢复 5ms、长任务 1×70ms、`failures=[]`）。
  - **E2E 双 lane 与显示修复**：`227ab1d` 落地双 lane（`run_e2e.sh` 排除 `@real-feed`/`@ctp`，`run_e2e_real.sh` 只跑真实标签）、真实行情 lane `market_quotes` **5 passed**、修 sparkline 1970/CTP 覆盖 TQ/tooltip 去重/卡片等高；`9266aee` 修分时 tick 按分钟聚合、列表跨日/Sparkline 过滤、跨日重拉 instruments（Vitest 209 passed）；`ce550b6` 修手工平仓释放 ownership（定向 163 passed）。
  - **F-80-C**：CTP subscribe/unsubscribe 真实协议路径 PASS（`20261119/f80c-1635`，`error_id=0`），LIVE 无行情 UI 按用户决定跳过；**B-018 自动导入当时仍 BLOCKED（外部条件；2026-11-25 已改 `PARTIAL`，见本节顶部）**。**统计不变：VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F）/ 合计 129。**
- **换月落地（2026-11-21，已提交）**：`46e2bdf`（后端 RollPolicy/RollPlan/回测/检测/执行/API）、`258154f`（前端 `/rolls` 页面与人工入口）、`8a1c39a`（换月后 CLOSE 按 ownership 合约报单；原 `git stash@{0}` 已重放并 drop）。**后端已部署 SIM，主库迁移 `c7d8e9f0a1b2`**；门禁 R1 **2493 passed**、MIG **57**、`vue-tsc` 通过、rolls E2E **5 passed**；SIM dry-run 返回 409 `OLD_CONTRACT_NO_POSITION`，无 `roll_plans`/orders/positions 副作用。**2026-11-21 更新：换月 F/G/G3/H 完成**（H 在 `/rolls` 之外，**保护单/策略/持仓/回测详情联动标记已完成**）；**未完成：换月真实 T3（W-RC-R20～R28，待交易时段）、成本 E 真实结算单校准/T3；账号隔离仍 BLOCKED。R-23.4 保持 `PARTIAL`，不得因已提交/已部署/离线完成升 VD。** 待办集中 `backlog.md §1.4`（T3-ROLL）。
- **交易成本模型离线完成（2026-11-21）**：永久口径 `system-trading.md`「交易成本模型（CostProfile）」，离线批次 **A1/B1/B2/A2/C1/C2/D 完成**——领域内核、费率落库/API、经典+IR 回测接入、前端成本配置页与回测披露、实盘同源；seed **86 全品种**（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似，合约级费率仍近似）、`effective_from=2020-01-01`；门禁 **R1 2678 passed / MIG 72 / 成本配置页 E2E 10 / 回测成本 E2E 4 / `vue-tsc`**。**成本 E（真实结算单校准 ≥3 品种 + T3，W-RC-C17）按用户 2026-11-26 裁定 `EXEMPT`，不再做自动校准；成本配置改为管理员手工维护，保证金率等无可靠接口字段人工维护，结算不嵌入成本页。**
- **离线 E2E 隔离栈补齐（2026-11-22，提交 `f3c4c0a`）**：隔离 lane 全量 **172 passed / 3 skipped / 0 failed（7.2m）**，证据 `backend/data/acceptance/20261122/e2e-isolated`；截图统一 `shot_dir.ts`→`/tmp/e2e-shots` 消除 EACCES，e2e compose 增 `backtest_worker_e2e`+`seed_e2e_cost_history`（`backtest.spec.ts` pass），修 accounts/strategies/risk/workbench 旧 fixture。**这可作离线门禁证据；不是真实链路验收**——`@real-feed` 7 用例/3 文件走真实 lane，`@ctp` **0 用例**、真实 CTP lane 仍 OPEN（T3-CTP）；`trade_gateway_e2e`/`md_gateway_e2e`/`strategy_core_e2e` 隔离栈未建（G-05 C 类）。**W-MA-E 补证后全量隔离更新为 191 passed / 3 skipped / 0 failed（`20261122/wma-e`）**。详见 `test.md`「E2E 双 lane」、`backlog.md G-05/T3-CTP`。
- **CTP 行情/bar/选源/保护单回退（2026-11-22，F-80 扩展；代码完成、真实 T3 未做）**：按永久口径（`system-trading.md`「CTP bar / 策略选源 / 保护单回退」、`inventory.md §8.8`）完成 **CTP-A～E 代码**——md_gateway 每账号 CTP tick→1m/派生周期并发布 `md.bar.ctp.*` + MD 健康键（不写 canonical/Parquet）；tq_stream `md.bar.tq.*` + canonical 仲裁（宽限 CTP 优先、TQ 回退、迟到不回改）+ Parquet `source`（只补缺不覆盖）；LIVE 策略按绑定账号选源、TQ 回退标 `bar_source=tq_fallback`、无 bar 暂停该品种 OPEN（SIM 仍只用 TQ）；保护单 MD/TD 独立健康 + TQ≤5s **reduce-only** 回退 + 触发来源审计；前端 bar 来源/回退/缺口徽标。**门禁** R1 **2814 passed** / MIG **77** / CTP-E E2E **6** / `vue-tsc`；**R0 未跑**。**未做**：真实 CTP T3、CTP 断线/恢复、标准仿真交易时段联调（AC-CTP-17）→ **不升级 F-80 任何子项（F-80-B 仍 IU、F-80-C/E 仍 PARTIAL）**，需求统计不变，详见 `current.md §0.3/§8.4`、`backlog.md B-019`/`§1.4 T3-CTP`。**落盘口径**：SimNow 仿真 bar `canonical_eligible=false` 不进入正式历史（7x24 仅调试）；生产历史 **真实 CTP > TQ > TDX**，同一 bar 单源不拼接。**不做交易资格表**：无资格品种行情仍 CTP 优先/TQ 回退，下单由券商/CTP 拒绝。
- **旧回测任务清理（2026-11-22，C09）**：旧任务数据（`backtest_runs`/trades/Parquet/Redis）已删除，不保留 410/归档；`/api/backtest/runs/{id}/equity` 去掉从 `report.equity_curve` 回退旧任务分支、只读 Parquet，定向 **43 passed**。**C09 完成 ≠ 成本 RC-E/C17 真实结算单校准/T3（仍 OPEN）**。三网关隔离栈（`trade_gateway_e2e`/`md_gateway_e2e`/`strategy_core_e2e`）评估高成本 **暂不建**，继续 T1/回放 + 真实 lane；离线/隔离 E2E 不记为真实 CTP 验收。统计不变（VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129）。见 `current.md §12`、`backlog.md §1.4/§6`。
- **U-15 布局 + 剩余 F 类 IU 离线补证（2026-11-22）**：`frontend/tests/e2e/symbol_layout_breakpoints.spec.ts`（隔离 lane 真实浏览器，540/760 × 有数据 K 线/分时/空态）**6 passed**，证据 `backend/data/acceptance/20261122/u15-layout/`（两视口无横滚、绘图区高>200、无未解释底空；P-08 540px 留白无复现路径 → `SUPERSEDED`）→ **U-15 升 `VERIFIED_DONE`**。`20261122/f-iu/`（pytest 157/38/34、Vitest 127/12、真实浏览器 F-70/F-97；`frontend/tests/e2e/ui_regression_offline.spec.ts`）→ **F-08/F-11/F-31/F-32/F-44/F-63/F-70/F-97/F-102/F-107/F-109/F-113 共 12 条升 VD，F-77 → `SUPERSEDED`**（被 R-17.5 取代）。**当时统计（2026-11-22 W-MA-E 真实后端补证后）：VD 104 / PARTIAL 13 / IU 7 / MISSING 0 / SUPERSEDED 4 / BLOCKED 1（仅 W-MA-F）/ 合计 129。** 剩余 IU 7 条全部为真实环境项（U-01/U-07、P2-03/P2-04/P2-08、W-MA-A/B/C/D、F-80-B）；**不得据离线证据升级真实环境项**。见 `current.md §0.3/§0.4/§8.4/§9/§12`、`backlog.md §1.4/§1.5`。
- **W-MA-E 真实后端补证（2026-11-22）**：`frontend/tests/e2e/accounts_retained.spec.ts`/`accounts_switch_retained.spec.ts` 删除账号域 `page.route` mock，改为隔离栈 `autotrade_test` 真实后端 + 独立 WMAE owner + 真实 DB 夹具（ACTIVE/RETAINED/IDLE/TARGET、四类本地敞口、RUNNING 实例、第二 owner）；定向 **5 passed**（三态/retained 四原因中文、owner 只读、容量阻断 0 activate、旧账号敞口转保护不阻断、DRAINING+retained 结果）、受影响 **29 passed**、全量隔离 **191 passed / 3 skipped / 0 failed**（证据 `backend/data/acceptance/20261122/wma-e/`）。**W-MA-E → `VERIFIED_DONE`**；W-MA-A/B/C/D（真实双账号 CTP md/柜台持仓）与 W-MA-F（带仓 retained）**不升级**，仍为真实环境项。**统计：VD 103→104、IU 8→7**，其余不变。见 `current.md §0.4/§8.4/§9.2/§12`、`backlog.md §1.4/§1.5`、`test-coverage.md §5`。
- **UI 类 IU 二次补证 + UI 债关闭（2026-11-22）**：`backend/data/acceptance/20261122/ui-iu2/` 与真实浏览器 + 真实后端 E2E **5 passed**（仅交易类（下单/平仓）与 start 请求截获防真实成交，其余真实后端业务接口）。**升级 VD（3 条）**：P2-02 下单 `account_id` 必填/多账号边界、F-23 策略切换竞态、F-24 busy 禁用；**P-27 随之全部关闭**（F-22/F-23/F-24/F-25/F-53 均 VD）。**UI 债关闭**：P2-17 账号列表行化（`AccountsView.vue` 列表行，Vitest/E2E/`vue-tsc` 通过）、P2-18 amend/cancel 错误码文案细化（Vitest/`vue-tsc` 通过）。**U-15 当时保持 IU（已被上行覆盖：2026-11-22 布局补证后升 VD）**：代码复核 540px 留白无复现路径、540 从未被断言，≤760 侧栏固定属 F-46/F-51 DEFERRED、不属 U-15；**P-08 已按 `SUPERSEDED` 关闭**。**当时统计（已被上行覆盖）：VD 90 / PARTIAL 13 / IU 22 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129。** 见 `current.md §0.3/§0.4/§8.2/§8.3/§8.4/§9/§10`、`backlog.md §1.4/§2`。
- **UI 类 IU 离线补证（2026-11-22）**：新增 `frontend/tests/e2e/ui_acceptance_offline.spec.ts`（隔离 lane 真实浏览器 + 真实后端业务接口、**无 `page.route` mock**），首轮 **5 passed**；证据 `backend/data/acceptance/20261122/ui-iu/`（`README.md`、`run.log`、12 张截图）。**升级 VD（10 条）**：R-17.4 记录详情、R-17.5 权益日期切换、R-17.6 真实 CSV 文件导入（R-17 六个子项至此全 VD、整项升 VD）、F-22 策略详情刷新重拉、F-25 版本代码只读预览、F-53 删除确认→DELETE→列表移除、U-12/U-13/U-14 状态/类型中文展示。**U-09 数值精度**首轮 `test.fail` 取证暴露保护单 API 仍返回 `1.00000000`/`1.0000` 且页面直接插值；修复 `frontend/src/lib/protective.ts`（`fmtPrice`/`fmtQuantity`）+ `ProtectiveOrdersView.vue` 后**定向 E2E 1 passed**，缺陷记录关闭（修复仍在工作区未提交）。**不升真实环境项**：U-01/U-07、P2-02/P2-03/P2-04/P2-08、F-23/F-24 保持 IU；**U-15 仍待 product 复核**（P-08 540px 留白未复现，保持 IU）。**当时统计（已被上行覆盖）：VD 87 / PARTIAL 13 / IU 25 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1 / 合计 129。** 见 `current.md §0.3/§0.4/§7/§8.2/§8.3/§9`、`backlog.md §3/§4.1/§7A`。
- **P2-01/P2-02 admin 多账号收口（2026-11-14，已提交 `b24836e`）**：账号/持仓/订单/成交/结算/保护单/摘要默认本人账号；admin 显式 `owner_id` 才看他人且只读（查看他人不切 active、不下单/撤单/改单/保护单写）；`ManualOrderIn`/`CloseTaskIn` 的 `account_id` 必填，前端显式携带。验证：R0 1952 passed；后端定向 377+59 passed + ruff；前端 `vue-tsc` + 414 Vitest passed。U-02 承接的全局布局规范已由 U-15 实施并签收（`2a15cb7`），规则见 `docs/agents/ui.md`「全局布局规范（U-15）」。原 spec/audit 临时页已删除。
- **维护提交（非 12 场景主线）**：`ea4a306` 对账日志节流、`d69ef71` 日志轮转。
- **B-013（F-114 窗口边界）**：DONE/PASS（16:00 窗口恢复，trade 对账通过、md CTP tick 恢复）；B-007/B-008 继续 BLOCKED。
- **账号认证开关（2026-11-18，后端 `fa9d25f` + 前端 `e1108e2`，取代 2026-11-08「AuthCode 必填」口径）**：`trade_accounts.auth_required` 默认 `true`（SimNow/看穿式认证）；`false`（NSight 等）时 AppID/AuthCode 可空、空值不加密不回显、CTP 仍 `ReqAuthenticate` 发空值；**不按 BrokerID 猜测**。编辑省略=不修改；`true→false` 可清空，`false→true` 缺值 422。前端开关已提交（`AccountsView.vue`/`api/accounts.ts`/`lib/accountAuth.ts` + Vitest）：新建默认开、关闭清空 SimNow 预填、编辑回显、卡片「认证必填/可选」。**真实浏览器 E2E 2 passed（临时账号、false 创建、编辑回显、false→true 前端拦截 0 PUT、真实后端 422 中文且不写库、SimNow 默认 true、恢复原 active）；R-25 升 `VERIFIED_DONE`，P-30 关闭。**
- **已固化需求决策（2026-11-08）**：策略/版本/回测归属系统用户；回测不要求账号；策略实例不选模式、启动绑定激活账号（账号环境决定仿真/实盘）；每用户单 active；受控切换账号（**W-MA 2026-11-13 覆盖**：旧实例转 DRAINING、旧账号 retained，取消 OPEN/UNKNOWN PENDING、保留 CLOSE；新单走新 active；回切不自动 RUNNING）；旧账号持仓/挂单留存并强提示；PENDING 中文化“待执行信号”；SHADOW 用户入口删除、内部 BACKTEST；无 active 账号允许创建实例（STOPPED）但启动拒绝、回测不受限（D-16-3=A）；账号 `environment` 创建后不可变，误标仅 admin 在无绑定实例时纠正并审计。需求与验收见 `inventory.md §8.3.1/§8.6`。
- **已闭环（DONE，证据见 `git 历史/backend/data/acceptance`）**：B-001/B-010/B-011/B-014/B-015/B-016；F-01/F-03/F-10/F-11/F-71/F-72/F-78/F-81/F-82/F-87/F-88/F-89/F-90～F-96/F-104～F-106/F-108/F-113/F-114（链路）/F-115（**其 AuthCode 必填子项已由 R-25 账号认证开关替代**）。
- **STATUS 口径**：`DONE` 有证据并签收、移出 backlog；`PARTIAL` 代码/门禁过但真实链路或清场待定；`BLOCKED` 外部条件（写触发）；`DEFERRED` 非当前 12 场景/B/C1/D 范围；`SUPERSEDED` 有替代项；`OPEN` 当前真实待办。禁止“待裁决/待修复/待验证”单独作状态。
- **当前仍 OPEN/BLOCKED 的主队列**（Top，详见 `backlog.md`）：
  1. **清场与真实链路**：B-002/B-006/B-012 已 DONE；B-013（F-114 窗口边界 T3）已 DONE/PASS（16:00 窗口恢复）。
  2. **D 批复验**：W12-D 全量门禁已 PASS（R0 1661、R1b 421、E2E 96，F-10 真实 CTP PASS）；`market_quotes` 114/160 已 PASS；F-72 夜盘分时 22:08 复跑 PASS；F-03 已提交 `83f3832`（DONE）；剩余 PARTIAL 项按 D 批复验清单继续。
  3. **云上 P0**：F-100 部署安全基线、F-103 云端口暴露（owner=ops，触发=云部署前）。
  4. **交易/行情 P1**：**F-80 行情分源（DONE，owner=backend）**——已提交 `4dfdb60`；reviewer/UI PASS，F-18 13:30、B-013 16:00 均 PASS。F-83 合约级行情已 W12-B 提交 `7210f1d`、331 真实触发 PASS（DONE）。
  5. **前端数据/竞态 P1**：F-97/F-98/F-99/F-101/F-102 已 DONE（D 批复验 PASS）。
  6. **策略/保护单/回测残留**：F-53/F-54/F-31/F-32/F-28/F-15/F-60 已 DONE（D 批复验 PASS）；F-29 已 CLOSED（`7210f1d`）。**R-23（B8）证据收口已执行**：B8-F-01/02/03 PASS，R-23.1/23.7/23.8 升 VD；**R-23.6 修规则卡 `undefined` 后升 VD（P-31 关闭）、R-25 前端提交并真实 E2E 2 passed 后升 VD（P-30 关闭）、R-23.5 由真实 bwrap + T3 总线零发布 4 passed 升 VD（B8-T3-01）**；**剩余 R-23.2/23.3/23.4 PARTIAL**（R-23.3 仅 LIVE 子段 BLOCKED(EXTERNAL：无真实实盘账号；能力门禁已于 2026-11-24 启用)）。**2026-11-20 R-23.4 手工平到 0/外部不接管 T3 PASS；2026-11-21 换月 F/G/G3/H 完成（`46e2bdf`/`258154f`/`8a1c39a` 并部署 SIM；H 含保护单/策略/持仓/回测联动标记）、成本模型离线批次 A1/B1/B2/A2/C1/C2/D 完成（E/T3 未做），换月真实 T3 待交易时段、账号隔离 BLOCKED；R-23.2 真实网络断线 BLOCKED**，故 R-23.2/23.4 仍 PARTIAL、不假 VD，见 `current.md §7.1.4`。**LIVE next_open 能力门禁已于 2026-11-24 启用**（tick 压测已 PASS；无真实实盘账号，真实 LIVE 段仍 BLOCKED(EXTERNAL)）。**当时统计（2026-11-22 W-MA-E 真实后端补证后）：VD 104 / PARTIAL 13 / IU 7 / MISSING 0 / SUPERSEDED 4 / BLOCKED 1（仅 W-MA-F）**。
  7. **运维/数据 P2**：E-06/E-07 仍 OPEN；**P2-01/P2-02 已 DONE（`b24836e`；P2-02 已于 2026-11-22 由真实浏览器+真实后端 E2E 补证升 VD）**；P2-03～P2-12 均 DONE/已收口；**P2-17 账号列表行化、P2-18 amend/cancel 错误码文案已 DONE（2026-11-22，Vitest/E2E/`vue-tsc` 通过）**；**P2-14 迟到历史 final 不重绘、P2-15 行情返回瞬时长任务 OPEN；P2-16 真实盘中性能已由 `20261118/night-live` PASS/关闭（单 SSE 1 连接、86 品种、1.62 帧/s、hover 1ms、点击 174ms、返回再点 72ms、返回长任务 70ms、K 线 1500/末根实时）**。**2026-11-20 长稳复核**：keepalive/worker 两个真实 lane soak 均 PASS（无泄漏/无持续增长；长任务分别仅 warmup 74ms 与 1×70ms），P2-15 仍 OPEN 但不恶化；证据 `20261120/{keepalive-soak-real,worker-soak-real}`。**G-01 本批不做**（OPEN：需改依赖+存量审计，触发=soak 后维护窗口）；**G-03 PARTIAL**（`9a40762` 代码/离线 DONE：批量落盘、启动水位、`ATS_TICK_FORMING` 秒级 forming；剩余周一真实 TQ pause/restart/86 验证）；**G-04 PARTIAL**（A/B DONE `12f04d2`；R1 caplog 8 假红已修 `5ecf89f`；C 依赖 NSight/TTS、D 待 W-MA-F）。G 项**唯一账本在 `backlog.md §6`**，本处只做摘要。
  8. **文档冲突 K 系列（2026-11-13 已收口）**：K-01/K-03～K-08 文档 CLOSED；K-09/F-48 仅剩 `market.py` 用户可见 hint 代码文案（owner=backend，与代码修改同批次收尾，不阻塞门禁）。
  9. **W-MA-F 真实链路（B-017）**：W-MA-A/B/C/D 已提交、E 前端+Vitest 完成；**双账号切换 318↔1458 已真实 PASS（`20261118/intraday-accounts`：md 会话/退订、1458 CTP tick、行情/持仓隔离）**；**带仓 retained/保护/减仓/撤单/断线仍 BLOCKED（日盘对账超时/窗口，未造仓）**；真实券商双账号段 DEFERRED（触发=接入两个真实券商账号）。
  10. **待真实环境验收池**：换月 T3（W-RC-R20～R28）、成本 RC-E/W-RC-C17（C09 旧任务清理已完成，校准/T3 仍待）、W-MA-F/B-017 统一登记 `backlog.md §1.4`；外部条件不可得记 BLOCKED/DEFERRED，不判代码失败。
- **DEFERRED（非当前阻塞，写触发）**：**B-005 综合 soak（2026-11-14 重定义，触发=W-MA-F SimNow+NSight 通过 + 代码冻结；范围见 `backlog.md §1.1`，只跑新范围、不跑旧 soak）**；F-17（触发=B-005）；F-38 全局 401；S-08 策略详情历史账号追溯（如需要另立需求）。
- **其他遗留**：`git push origin dev` 未推送；**C2 已提交 `e0cf3d1`**；**W12-D 门禁与遗留修复已提交 `021a050`（后端）/`83f3832`（前端，含 F-03）**；**F-80 分源已提交 `4dfdb60`（reviewer/UI PASS，F-18/B-013 PASS）**；**W-MA 已提交 `bcfb99f` + `3b9067c`**；**TQ 全量 86 已提交 `52238d7`**；**P2-01/02 已提交 `b24836e`**；**行情批量/K线已提交 `75e73a1`/`4a530e5`/`4b3583f`**；**2026-11-20 已提交：`227ab1d`（行情显示 + E2E 双 lane）、`9266aee`（分时分钟聚合/列表跨日）、`ce550b6`（手工平仓释放 ownership）**；**2026-11-21 已提交：`46e2bdf`（换月后端 RollPolicy/RollPlan/回测/检测/执行/API）、`258154f`（前端 `/rolls`）、`8a1c39a`（换月后 CLOSE 按 ownership 合约报单；原 stash 已重放并 drop）**；**换月 F/G/G3/H 完成（含保护单/策略/持仓/回测联动标记）；换月真实 T3 未验（W-RC-R20～R28 待交易时段），成本模型离线批次 A1/B1/B2/A2/C1/C2/D 已完成但 E 真实结算单校准/T3 未做**；**R-25 前端已提交 `e1108e2`（R-25 VD），但 E2E 用例 `frontend/tests/e2e/accounts.spec.ts` 仍在工作区未提交**；**R-23.6 前端修复已提交 `8106f37`；R-23.2 缺口注入已随 `ff445d6` 提交；R-23.5 的 `TestRealBwrapZeroTradeOrderBus` 4 用例仍在 `backend/tests/processes/test_strategy_live_core.py` 工作区未提交**；`20261118/night-live` 证据目录位于 gitignored 的 `backend/data/acceptance/`（不入库）；账号删除确认（DONE）、账号列表行化（P2-17 **DONE 2026-11-22**）、C2 UI P2 D1/D2/D3（U-12/13/14 真实 E2E DONE）见对应条目；admin 跨 owner 切换已由 P2-01 关闭。

## 需求转写补充（通用格式见全局 product agent）

本项目额外要求：验收标准必须含真实 CTP/证据等级、非目标、阻塞/豁免判定；
不要重复全局产品输出格式。

## 里程碑总账（历史，完结即记录在此）

| 阶段 | 内容 | 状态 |
|---|---|---|
| M0-a/b | 领域模型 + 五聚合根 + PG 持久层 + 进程骨架 | ✅ |
| M1 | 回测引擎 + TrendATR + Parquet 数据层 + 回测 API | ✅ |
| M2-a | Redis 总线 + BarAggregator + CTP 骨架 + 影子链路 | ✅ |
| M2-b/c | SimNow 真连 + openctp locale patch + 环境固化 | ✅ |
| M2-d | CTP 真连（md_gateway/strategy_core） | ✅ |
| M3 | 前端工作台：鉴权、行情中心、K 线/分时图、下单、设置页 | ✅ |
| 数据 | 通达信两年分钟历史接入（86 品种 × 7 周期） | ✅ 2026-10-26 |
| M4-0 | 回测内核正确性：下一根成交/乘数/权益/平仓/多品种/时间 | ✅ 2026-11-02 |
| M4-A | 回测任务化：worker/队列/状态/进度/取消/权益落 Parquet | ✅ 2026-11-02 |
| M4-B | 策略代码/版本/SDK/supervisor/重启恢复 | ✅ 2026-11-02 |
| M4-C1/C2 | 策略管理 + 回测前端（任务/报告/权益/K 线标注/扫描/导出） | ✅ 2026-11-02 |
| M4-D | 多周期回测 + L7/L8 换月链 + 用户策略回测 API | ✅ 2026-11-02 |
| M4-E-A | CTP 持仓/委托/成交对账 + 报单阻断/状态接口 | ✅ SimNow 验收通过 |
| M4-E-B | 日切 + DailyPnl 持久化 | ✅ |
| M4-E-C | 结算单导入/对账与结算快照 | 🟡 Excel/券商专有格式待样例；15:05/21:00 已实测 |
| M4-F-1/2/3 | 多用户/配额 + bwrap 沙箱 + 账户隔离路由 | ✅ 核心（最终 soak 未跑） |
| M4-G | 保护单（止损/止盈/移动止损/OCO）+ 管理页 | ✅ DCE/CZCE/GFEX 过；CFFEX/INE 待复测 |
| W1 | 账本地基：成交契约/订单投影/OrderRef/持仓查询/保护单/今昨仓 | ✅ 2026-11-05（W1-06 已补撤单 API，真实撤单待窗口补测） |
| W2-A | 账号隔离/日切结算/equity=Balance/查询错误/对账按账号 | ✅ 2026-11-05 |
| W2-03/04 | 今昨仓投影 + 双向持仓口径 | ✅ 2026-11-05 |
| W2-B | 手续费/MARKET 追价/回填通道/切换/平仓前查询 | ✅ 2026-11-05（W2-07 数据源不可得，EXEMPT） |
| W3 | 前端账户上下文/三态/来源/可平量/跟随账号 | ✅ 2026-11-05（W3-05 真实探针平仓待窗口补测） |
| 功能基线（阶段 0） | 16 份基线/337 条；S-01～S-12 已反馈；8 取舍已确认；§5.1 两轮扫描完成；S-01～S-12 设计通过；R 需求分 A～D 批 | ✅ 设计通过 2026-11-07 |
| A1 + F-82 | 平仓方向/历史列/重复报单闭环；PENDING 跨小节+跳空+T3 真实柜台+生产 migration `e2f3a4b5c6d7` | ✅ 2026-11-08 |
| 集成批次 B（代码修复） | F-114/F-78/F-87 修复；R0 867 通过（注意与 backlog §4.1「批次 B 体验」区分） | ✅ 2026-11-08（F-87/F-78 后续 B-011/B-012 PASS；F-114 仅窗口边界 BLOCKED） |
| W12-A 12 场景基础包 | S-01/S-02/S-11/S-12 + F-11/F-71/F-72；C05 并发租约 | ✅ 2026-11-10（`6d66773`，UI 签收） |
| W12-B/C1 交易包 + 回测结算 | S-03～S-07、S-09/S-10；保护单/OCO/amend/成交详情/回测结算 | ✅ 2026-11-11（`7210f1d`，R0 1489；真实链路 B-002/B-006/B-012 PASS，331 清场） |
| W12-C2 + D | S-08 + R-10；全量门禁 + 12 场景复验 | C2 DONE（`e0cf3d1`，2026-11-11 功能/UI/test PASS）；**W12-D 门禁 DONE**（R0 1661、R1b 421、E2E 96，2026-11-12）；F-10 真实 CTP PASS；F-72 夜盘分时 22:08 复跑 PASS；F-03 总览只读/按持仓合约平仓已提交 `83f3832` |
| F-80 行情分源 + CTP 服务窗口 | `md:last` TQ-only / CTP 账号+合约键；`QuoteSnapshotReader` 选源与 `quote_unavailable` fail-closed；动态订阅；`ctp_session_profile`（migration `b9c0d1e2f3a4` 已执行，318=`SIMNOW_7X24`；同管行情+交易连接） | ✅ 已提交 `4dfdb60`（2026-11-13）；reviewer/UI PASS；F-18 13:30、B-013 16:00 PASS |
| W-MA 多账号在线执行 | active + retained 并存；`AccountRuntimeRegistry` 四类判定；trade_gateway 保留会话/OPEN 门控/DRAINING；md_gateway 多账号会话与容量；切换保留 CLOSE、取消 OPEN PENDING | ✅ 代码已提交 `bcfb99f`（2026-11-14）+ reviewer 收口 `3b9067c`；R0 1936、前端 389 Vitest；**W-MA-E 已由真实后端 E2E 补证升 VD（2026-11-22，`20261122/wma-e`，定向 5 passed/全量隔离 191 passed）；W-MA-F 真实链路待验（B-017）** |
| TQ 全量 86 品种 | compose 默认回落全部注册品种 86；**2026-11-17 起只订阅 86 quote + 86×1m，其余周期本地聚合**（`daeca3b`） | ✅ 已提交 `52238d7`（2026-11-14）/`daeca3b`（2026-11-17）；9s 就绪/探针无错误 |
| P2-01/P2-02 admin 多账号收口 | admin 默认自有账号、显式 owner 只读；下单/平仓 `account_id` 必填 | ✅ 已提交 `b24836e`（2026-11-14）；R0 1952、前端 414 Vitest |
| B8 Strategy IR/PLAN | PLAN+IR/CODE、多周期运行时、SDK v2、ownership/intent/状态事件/timeline、前端 B8、旧运行时退役 | 🟡 代码已提交 `3a38a4f`/`f3d446b`/`1254c62`/`62d5279`/`06f3055`/`06c7c50`/`d8f5f8c`/`6c8eb37`（2026-11-18）；**收口后 R-23.1/23.5/23.6/23.7/23.8 `VERIFIED_DONE`，R-23.2/23.3/23.4 `PARTIAL`（R-23.3 仅 LIVE 子段 BLOCKED）**（详见 `backlog.md §1.2`） |
| 行情单源/全周期/CLOSED/MANUAL_VIEW | TQ quote+1m 本地聚合、`closed` 质量、CTP 动态订阅、day partial | ✅ 已提交 `daeca3b`/`567650a`/`79b2181`/`2a6ff26`/`4b1b836`（2026-11-17）+ `75e73a1`/`4a530e5`（2026-11-18 批量行情/K线窗口）；真实证据 `20261117/*`、`20261118/{close-1500,market-back-lag,market-click-block,night-live}`；`F-80-C` 仍 PARTIAL（LIVE 无行情 UI 按用户决定跳过；CTP subscribe/unsubscribe 已在 `20261119/f80c-1635` 实测 `error_id=0`），真实盘中性能已由 `night-live` 取得 |
| 账号级可选认证码 | `auth_required` 默认 true、false 可空 AppID/AuthCode；前端开关 | ✅ 后端 `fa9d25f` + 前端 `e1108e2`（2026-11-18）；真实浏览器 E2E 2 passed + Vitest → **R-25 `VERIFIED_DONE`**（P-30 关闭） |
| B8-F 证据收口 + 后续补强 | 真实 API 负路径/expand、15m→3m/60m→15m/多品种回测、LEGACY 拒绝/首实例、真实浏览器、LIVE 422；规则卡文案、断线/缺口注入、真实 bwrap 越权、T3 总线零发布 | 🟡 2026-11-18 `20261118/b8f`：F-01/02/03 PASS，F-04 BLOCKED；收口后 R-23.1/23.5/23.6/23.7/23.8 VD，R-23.2/23.3/23.4 PARTIAL（R-23.3 仅 LIVE 子段 BLOCKED）；R-23.4 夜盘 318 无持仓/无第二 active，未真实下单 |
| 行情中心性能 | 单 `md.quotes.batch`、250ms 合并、K 线 1500/750/3000 窗口、骨架替代全页 spin | ✅ 已提交 `75e73a1`/`4a530e5`（2026-11-18）；真实收盘 + 注入盘中证据 `market-back-lag`；**真实夜盘 `night-live` PASS（1.62 帧/s、hover 1ms、点击 174ms、返回再点 72ms、返回长任务 70ms、K 线 1500/末根实时）→ P2-16 关闭；P2-15 仍 OPEN** |
| R-23.4 T3 两子场景 + 长稳 soak + 显示/E2E 双 lane（2026-11-20） | 手工平到 0 释放 ownership、外部持仓不接管；keepalive/worker 长稳；行情显示修复；真实行情 lane | 🟡 **R-23.4 两子场景 T3 PASS**（`20261120/r234-limited`、`r234-external`）；**换月当时仅 T1 发现问题（后续 2026-11-21 已提交 `46e2bdf`/`258154f`/`8a1c39a`）、账号隔离 BLOCKED → R-23.4 仍 PARTIAL**；R-23.2 真实断线 BLOCKED；**keepalive/worker soak PASS**（`20261120/*`）；显示修复 `227ab1d`/`9266aee`、手工平仓释放 `ce550b6`；真实 lane `market_quotes` 5 passed |
| 换月 RollPlan 实现与 SIM 部署（2026-11-21） | 后端 RollPolicy/RollPlan/回测/检测/执行/API；前端 `/rolls`；换月后 CLOSE 按 ownership 合约报单 | 🟢 **已提交并部署 SIM**（`46e2bdf`/`258154f`/`8a1c39a`，迁移 `c7d8e9f0a1b2`；R1 2493 passed、MIG 57、`vue-tsc`、rolls E2E 5 passed；dry-run 409 `OLD_CONTRACT_NO_POSITION` 无副作用）；🟡 **F/G/G3/H 完成（H 含保护单/策略/持仓/回测详情联动标记）；真实 T3 未验（W-RC-R20～R28 待交易时段）、成本 E/T3 未做、账号隔离 BLOCKED → R-23.4 仍 PARTIAL** |
| 交易成本模型离线（2026-11-21） | 领域 `CostModel`、`instrument_cost_profiles`/API、经典+IR 回测接入、前端成本配置页与回测披露、实盘同源；seed 86 全品种（21 `EXCHANGE_DEFAULT` + 65 `MANUAL` 近似，合约级仍近似）`effective_from=2020-01-01` | 🟢 **离线批次 A1/B1/B2/A2/C1/C2/D 完成**（R1 2678 passed、MIG 72、成本页 E2E 10、回测成本 E2E 4、`vue-tsc`）；⚪ **E/T3-COST 用户 2026-11-26 裁定 `EXEMPT`（不做自动校准；管理员手工维护）** |
| CTP 行情/bar/选源/保护单回退（2026-11-22） | F-80 扩展：CTP bar 源频道/MD 健康、canonical 仲裁 + Parquet `source`、LIVE 策略选源 `/bar_source`、保护单 MD/TD 独立健康 + TQ≤5s reduce-only、前端来源徽标 | 🟢 **CTP-A～E 代码完成**（R1 2814、MIG 77、CTP-E E2E 6、`vue-tsc`）；🟡 **真实 CTP T3/断线/标准仿真时段未做、R0 未跑**；不升级 F-80 子项、统计不变，见 `backlog.md B-019`/`T3-CTP` |

## 重大架构决策（产品级，变更前需重新评估）

- 多用户各自实盘账号（`trade_accounts.owner_id`），不做全局单账号
- 策略/策略版本/回测任务归属系统用户，不归属交易账号；回测不要求账号，BacktestBroker 仅用于回测
- 策略实例不设用户可选运行模式：启动绑定当前激活交易账号，账号环境决定仿真/实盘；每用户单 active；**切换不再要求先停实例（W-MA 2026-11-13 覆盖）：旧实例转 DRAINING、旧账号 retained，新单走新 active，取消旧账号 OPEN/UNKNOWN PENDING、保留 CLOSE**
- 账号 `environment` 创建后不可变（owner 仅创建时选择）；误标仅 admin 在账号无任何绑定实例时纠正并审计，绑定实例不会因环境编辑产生 SIM→LIVE
- 用户代码执行一律走每实例沙箱 worker（bwrap），不放回主进程；失败 fail-closed
- 阶段推进顺序：用户与配额 → 沙箱 → 账户归属与 live 授权，每步真实环境验证后再进下一步
- 回测与实盘共用同一套策略/风控代码（单一 domain 核心、双端口适配）
- 数据完整性优先：行情数据只进不出（勿覆盖既有 1m，data/ 无备份）；源数据覆盖率限制接受为约束不硬修
- 交易语义 fail-closed：对账未通过阻断报单；CTP 持仓/权益展示以柜台快照为权威
- 318/331 同一投资者多前置保留两行，不合并/不迁移历史；同一时间只手工激活一行
- SimNow 7x24 虚拟交易日：今昨仓展示以柜台快照为准；本地投影差异只告警不阻断
- SimNow 7x24（回放行情/模拟撮合）与仿真前置（实时行情）不自动切换；账号显式选择，切换后以柜台持仓为准
- TTS 仅测试用途，不生产化；最终综合 soak 在代码冻结后跑，期间不改交易/行情/风控/账户/迁移
- 行情按环境/用途分源：LIVE 执行只认当前 active 账号的 CTP 行情，TQ 仅研究/回测/历史/非执行展示；LIVE 无 CTP 即 `quote_unavailable` fail-closed，禁止 TQ/日线/旧价替代；`md:last` 为 TQ-only，CTP 快照按账号+合约隔离，禁止跨源字段拼接（永久口径 `inventory.md §8.8`）
- **CTP bar 为 F-80 扩展（2026-11-22）**：canonical `md.bar.*` 仍只由 tq_stream 发布；CTP 只发布带 `source/account_id/contract` 的源频道 `md.bar.ctp.*`；LIVE 策略 CTP bar 优先、TQ final 回退并标 `bar_source`，无 bar 该品种暂停 OPEN；保护单 TQ≤5s 回退仅限 reduce-only。**SimNow 仿真 bar `canonical_eligible=false` 不进入正式历史（7x24 仅调试）；生产历史 真实 CTP>TQ>TDX，同一 bar 单源不拼接。不做交易资格表**：无资格品种行情仍 CTP 优先/TQ 回退，不拦截行情，下单由券商/CTP 拒绝（真实 T3 未做，状态以 `current.md` 为准）
- 账号 **CTP 服务窗口**是账号字段 `trade_accounts.ctp_session_profile` 三档（`STANDARD` / `DAY_ONLY` / `SIMNOW_7X24`），由使用者在创建/编辑时显式选择，**不按账号名/前置地址/env 猜测**；**同时控制 CTP 行情与交易连接**：`STANDARD` 工作日日盘 08:55–15:16 + 夜盘 20:55–次日 02:35、`DAY_ONLY` 仅工作日 08:55–15:16（无夜盘）、`SIMNOW_7X24` 每天 16:00–次日 09:00；三档窗口外交易不启动/不重连并 INFO 下次开启（`STANDARD` 亦受窗口约束）。不参与交易环境/权限判定（`inventory.md §8.9`）；结算拉取窗口另按 profile 派生（`settlements.md`）

## 需求矩阵职责（2026-11-14）

- 维护 `docs/features/requirements/current.md`（唯一需求状态源）和稳定索引 `README.md`。
- 需求原子化，禁止场景 DONE 掩盖子需求；E2E-MOCK 不得标 VERIFIED_DONE。
- 变更按新 ID/版本处理；冻结后只做 delta，不重写全量矩阵。
- git 历史/backend/data/acceptance 只作历史证据，不写 active 状态。
- 发布结束归档 `current.md` 到 `requirements/archive/`，长期规则提炼到 workflow/角色卡。

## 本角色维护职责

- **里程碑验收完成后**：① 在「里程碑总账」追加一行（阶段/内容/状态/日期）；
  ② 重写「当前阶段」（已完成的从遗留清单移除，新增的遗留补进来）；
  ③ 顺带巡检各角色知识文件的「重复劳动预警」，清理失效条目（坑已修复/限制已解除的），
  防止只增不减腐化；
  ④ 将 backlog 中已反映到 product.md/角色卡的 DONE 条目移出（backlog 是待办队列，
  不是历史档案，git 历史保留）
- **每批修复**：开批前冻结 F 清单；历史关闭证据查 git 历史/`backend/data/acceptance`，不再维护独立账本；记录本批新增/关闭/重开/豁免；EXEMPT/BLOCKED/ACCEPTED 写原因、负责人、复核条件。
- **验收变更控制**：维护验收基线（baseline-id/commit/active 项）；变更按实现缺陷/标准缺陷/
  需求变更/UX 摩擦分类；每次变更追加变更记录，旧项标 SUPERSEDED；工作文档只保留
  active 版本，历史靠 git。验收后期只接受 P0，其他进 backlog。
- **决策固化（替换，不追加）**：每次收到用户决策，必须直接**替换 active 行/删除过期待办**，
  不得追加“又一条状态”或留下与新决策并存的旧段；只有被替代需求才保留 SUPERSEDED 记录，
  历史靠 git。同一事实（如 F-87 手动单语义）在 product/inventory/backlog/baseline 四处必须
  一致，禁止一处已决、他处仍“待决策”。
- **Product gate**：需求语义、用户可见行为、优先级、验收标准变化，必须先产出需求说明 + 可执行验收标准 + 影响项，用户确认后才允许实现；主控不得代拍。
- **验收后知识提炼（24h 内）**：按 `workflow.md §6.4` 的归宿表处理；过程文档删除，
  只保留预警/回归/决策/backlog；不新建平行验收文档。
- **漏报复盘**：记录 review/test 漏报，落成新增测试/验收项/检查项。
- **开发过程中**（无新里程碑时）：若有影响需求理解的决策变更，更新「用户既定偏好」或「当前阶段」
- 过程留痕靠 git 提交记录
- 进度内容由 product 负责；主 agent 可在收到 product 摘要后代为 apply，但需注明来源
- 经验教训的沉淀写入由主 agent 负责（见 orchestrator 定义）；你只负责在回报末尾
  如实附上「经验教训」字段，不代写其他角色文件
