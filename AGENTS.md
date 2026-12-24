# AutoTradeSystem · Agent 项目卡

> **本文件是多 agent 协作的项目卡：任何角色 agent 开工前必读。**
> 本文件 + `docs/agents/*.md` 是项目唯一活文档；历史决策/验收记录在 git 提交历史中

## 项目定位

期货自动交易系统：**多品种 · 多策略 · 回测实盘同构 · 无人值守全自动**。
架构基线：DDD + port-adapter。

## 技术栈一览

| 层 | 技术 |
|---|---|
| 后端 | Python 3.12 + FastAPI + SQLAlchemy + alembic（`backend/src/futures_trading`，DDD 分层） |
| 前端 | Vue 3 + Vite + TS + Naive UI；图表 klinecharts v10（端口 8673） |
| 存储 | PostgreSQL + Redis；行情落盘 Parquet（`backend/data/bars/`，gitignore） |
| 行情 | tqsdk（实时 + 日线）+ 通达信本地导出（历史分钟） |
| 交易 | CTP / SimNow（`--mode sim`）；openctp-ctp（镜像已降 Python 3.12） |
| 部署 | docker compose（`.devcontainer/`），三服务 + 8 进程容器，app 容器 SSH **2223** |

## 业务域路由（开发前必做，G-08 后生效）

后端已从 `trading/application` 平铺改为业务域包：

```text
common/                    # kernel：类型/无域实体端口/共享契约；不 import trading.*
processes/                 # 组合根/生命周期
trading/domain/            # 共享领域核心 + 域端口（OrderPort/AccountPort）
trading/application/
  account/                 # 账号/配额/用户/owner scope
  market_data/             # 行情订阅/主力合约
  risk_protection/         # 保护单/OCO/R-10
  execution/               # 订单/成交/持仓/outbox/对账/手动平仓
  settlement/              # 结算/日切/权益/成本
  roll/                    # 换月
  strategy/                # 策略/IR/CODE/回测/live
trading/infrastructure/    # 适配器；不得 import application
trading/router/            # API 适配层
```

开发前必须完成域路由：

1. **单域改动**：只进对应 `application/<domain>/`；先看包根 public API，再从包内实现改。
2. **跨域调用**：只允许 `application/<domain>` 包根公开接口，或 `common/` 端口/DTO；以域实体为契约的端口在 `trading/domain/ports.py`；禁止 import 对方子模块/私有函数/ORM。
3. **新域/新公开契约**：先由 architect 写 ADR/设计页，更新 `.module-boundaries.toml`、包根和测试；未登记不得写业务。
4. **无法判断归属**：停止实现，回 architect，不得“先放 application 根再说”。

机器门禁：

```bash
python3 scripts/quality/domain_registry.py check    # 域/层/包/public 四者一致
python3 scripts/quality/module_boundaries.py check   # 未映射/跨域/向上/新增环
cd backend && PYTHONPATH=src lint-imports            # 5 条包级/分层契约（含 kernel-purity/full-layers）
bash scripts/quality/ratchet.sh backend
```

未映射文件、跨域内部 import、向上依赖、新增模块环一律失败；不得用兼容 shim、旧路径 re-export 或排除目录绕过。新代码按目标域落位，旧路径视为存量例外并逐步清零。

## 硬性约定（违反 = 返工）

1. 容器 `TZ=Asia/Shanghai`：代码一律 `datetime.now()` 本地时间，**禁止自行 +8 或 tz 转换**
2. 改 `backend/pyproject.toml` 后必须重建镜像（10 服务共用同一镜像），再验证 import
3. 勿用 `save_bars` 覆盖既有 1m 数据（`data/` 无备份）
4. Conventional Commits + husky：subject **不能以全大写开头**；少量大 commit（一个完整逻辑变更）；
   scope 白名单：`frontend|backend|ctp|trading|auth|infra|chat|skill|incident-report`；
   标题/正文格式见 `docs/agents/workflow.md` §10（Why/What/Verification/Refs）
5. K 线时间统一 tqsdk START 约定（细节见 docs/agents/backend.md）
6. 前端改完必须 `npx vue-tsc -b`，并跑 `bash scripts/quality/ratchet.sh frontend`
   （含 feature 边界/未归类/新增跨 feature/环检查）；E2E 一律走 `bash scripts/test/run_e2e.sh`
   （容器化，勿在 frontend 容器装浏览器）
7. **凭据只走环境，不走上下文**：密码/密钥存 gitignored 的 `.env` 或服务端（如 `trade_accounts` 表），
   使用时引用环境变量 `$VAR`（agent 只知变量名，不知值）；**禁止**将凭据写入任何 md/代码/提交，
   禁止 `cat`/`echo` 凭据值进命令输出；需要用户现场输入的凭据由用户即时提供，不得索要存档
9. **需求状态唯一源**：当前发布期只认 `docs/features/requirements/current.md`；
   git 历史/backend/data/acceptance 是历史账本，feature 文档只描述现状，不写需求 DONE；
   场景 DONE ≠ 需求 DONE；DONE 必须有代码/测试/真实页面/截图证据。
8. **真相源优先级**：代码与运行行为 > 测试 > 角色卡/知识文件 > git 历史。agent 发现知识文件
   与代码/实际行为冲突时，**以代码为准**完成任务，并在回报的「经验教训」中标注冲突点
   （由主 agent 沉淀修正知识文件）；**不得按过期文档继续干活或按文档"修复"代码**
10. **兼容/临时标记治理**：开发阶段不新增无到期条件的兼容层/兼容字段；新增“兼容”前必须写明
    旧数据/旧调用/外部契约来源与移除条件。处理旧兼容按 `DELETE_CODE`（删代码+调用方+测试）、
    `MIGRATE_THEN_DELETE`（先迁移数据再删）、`REWORD`（当前契约误标为兼容，只改措辞）、
    `KEEP`（当前必要/外部协议）分类；**不得只改注释降数字**，数据来源不可推断时不得伪造。
    `临时目录/临时故障/临时休市/临时 E2E 账号/临时策略` 等正常技术语义由
    `naming_comments.py` 技术 allowlist 排除；真实临时债必须删除或转永久并改注释。
    细则见 `docs/agents/quality-baseline.md` §3.12。

## 命令真相源（本文件不维护命令副本）

各角色的环境/命令真相源在其知识文件中，派发时由主 agent 指路：

- 测试与回归集（R0/R1/R2/MIG）→ `docs/agents/test.md`
- agent 工作流脚本（测试/日志/证据）→ `scripts/agent/README.md`
- 部署/重建/巡检命令 → `docs/agents/ops.md`
- 后端开发命令 → `docs/agents/backend.md`
- 前端检查/E2E → `docs/agents/frontend.md`

## 工作流入口（通用协议在全局 agent md）

- 通用协议：全局 `orchestrator / reviewer / architect / test / product` agent md
- 本项目落地：`docs/agents/workflow.md`（任务分级、角色触发、派发模板、批次门禁、测试分层、token 纪律）
- 待办/阻塞：`docs/backlog.md`
- 角色文件只写项目级内容；通用协议不复制。项目期文档闭环后提炼永久规则并删除。

唯一的全局环境注意：Windows 侧执行命令先 `export MSYS_NO_PATHCONV=1`（否则 /workspace
被转成 Windows 路径导致 SFTP ENOENT）。

## 凭据通道速查（地图详情见 docs/agents/ops.md；铁律见硬性约定 #7）

- 系统 API 验收：`POST /api/auth/login`（httpOnly cookie 会话，非 JWT），凭据引用 `.env` 的
  `ATS_ADMIN_*`；E2E 用播种临时账号；具体流程见 `docs/agents/test.md` 验收鉴权
- CTP 直连探针：`.env` 的 `CTP_SIMNOW_*` / `CTP_TTS_*`；系统内交易操作经 API → trade_gateway，
  交易密码服务端 `trade_accounts` 持有，全程不碰

## 设计原则（架构宪法）

① 单一 domain 核心、双端口适配——回测与实盘共用策略/风控；
② 风控前置 fail-closed——违反不变量即拒绝；③ 策略与组合分层——实例只产意图，
组合统一裁决净敞口；④ 显式状态优于隐式假设——订单状态机 + 重启对账；
⑤ 可观测即默认——信号与风控拒绝全量落库。
仓库目录细目见 `docs/agents/backend.md` / `docs/agents/frontend.md`。

功能/领域行为契约入口：`docs/features/README.md`（按页面/领域索引；只写当前行为与契约，不写状态或历史）。涉及页面/业务域的任务，派发必须把对应 feature 契约列为必读；行为/边界/失败语义变化必须同批更新契约，回报写 `文档影响：updated/no-change`。涉及页面/业务域的任务，派发必须把对应 feature 契约列为必读；行为/边界/失败语义变化必须同批更新契约，回报写 `文档影响：updated/no-change`。

策略研究知识入口：`docs/research/README.md`（研究结论与证据）；当前方法论见 `docs/research/realistic-single-account-protocol.md`（1M 单账户、40 个默认 RETAIL、market-center 同板块最多 1 品种；目标窗口 2022-12-05～2025-12-31 含 2024Q4，当前决策级主窗口 2024-11-11～2025-12-31；2024-11-11 前旧 l8/换月未通过暂不作判据，只作数据修复待办）；当前研究待办/阻塞只查 `docs/backlog.md §5`；研究纪律与已排除路线见 `docs/agents/quant.md`；旧 4×2M/30 品种/分段文档已归档或删除，见 `docs/research/archive/README.md` 与 Git 历史。研究结论不能只留在外部工作区或脚本里，必须提炼回写 `docs/research/` 与 backlog；研究脚本与原始运行产物按项目体量规则不入库，知识、口径、全部尝试与限制必须入库；新研究先预注册后回测，2026 未获授权、不用于策略/绩效；审计脚本曾打印合约标签（未用于决策，后续须先截断）。

## 多 agent 工作流（本项目）

主 agent（orchestrator）分析提示词并按角色派发。派发前先看
`docs/agents/workflow.md` 的任务分级与触发条件，以及 `docs/agents/product.md` 的「当前阶段」，
避免重复派发已完成/进行中的工作。所有子 agent 均须遵守
`docs/agents/workflow.md §8.1` 的子 agent 执行纪律（工具并行、输出截断、证据落盘、
会话生命周期）。角色 → 项目知识文件映射：

| 角色 | 必读 |
|---|---|
| product | `docs/agents/product.md` |
| architect | `docs/agents/architect.md` |
| backend | `docs/agents/backend.md` |
| frontend | `docs/agents/frontend.md` |
| ui | `docs/agents/ui.md` |
| ops | `docs/agents/ops.md` |
| test | `docs/agents/test.md` |
| reviewer | `docs/agents/reviewer.md` |
| quant | `docs/agents/quant.md`（本项目专属：策略研究与过拟合检查；agent 定义在 `.opencode/agents/quant.md`） |

项目期执行文档不在上表中，由主 agent 按任务在派发指令中指定编号小节，子 agent 只读指定小节，不全文读入；
对应项目期闭环后由 product 沉淀永久教训并删除。

策略研究类任务（探索性）不经 product 转写，直接派 quant（研究循环：假设 → 回测 → 解读 →
过拟合检查）；结论经用户授权后，用户策略代码由 quant 经 SDK/API 实现，基础设施改动转
architect/backend。

子 agent 回报中的「经验教训」由主 agent 沉淀到对应 `docs/agents/<角色>.md` 的
「重复劳动预警」表。里程碑完成后的进度更新由 product 角色写入 `docs/agents/product.md`。

## 单 agent 降级协议（无子代理机制的工具适用）

本体系的资产与纪律不依赖特定工具。没有子代理/编排能力的 AI 工具（如 Codex、网页版模型）
按以下协议工作：

1. 读 AGENTS.md（本文件）与 `docs/agents/workflow.md`，获得任务分级与流水线
2. **自己分饰角色**：做哪类活，先完整读对应角色卡（映射见上表），以其纪律、知识清单
   和回报格式执行——例如写后端代码前先完整读 `docs/agents/backend.md`，评审前先完整读
   `docs/agents/reviewer.md`
3. 流水线顺序化：原本并行的子代理改为顺序执行（实现 → 自审 → 验收）；收敛规则不变
   （分级阻塞、复审最多 2 轮、范围失控熔断、测试分层 T0–T3）
4. 角色卡是唯一纪律来源：无论用什么工具，跳过角色卡直接干活 = 违规
5. 角色隔离的意图在降级模式下以"阶段切换"保留：实现阶段不回头改验收标准，
   验收阶段不顺手修代码——纪律边界比角色数量更重要

## 知识文件维护规则

- **文档治理**：文档分层、单一状态账本、关闭项同步与历史摘要清理以 `docs/agents/workflow.md §7` 为准；角色卡/领域文档只写永久规则与稳定契约，不写未标日期的当前状态或按日期历史流水。
- 新坑/新约定 → 追加到对应角色文件的「重复劳动预警」表
- 进度/里程碑 → 只更新 `docs/agents/product.md`；历史不入库，考古查 git 提交记录
- **分层与工具解耦**：`docs/agents/*.md` 是**自足角色卡**（角色契约 + 项目知识 + 回报格式，
  单文件即可让任何 AI 工具的角色开工）——这是唯一进版本库的 agent 资产。
  `.opencode/` 是 opencode 的**本地工具层**（已 gitignore，不随仓库走，其他机器也没有）：
  薄壳只有 frontmatter + 一句"开工先读角色卡"，可随时删除再生。换 AI 工具时角色卡原样带走，
  按新工具格式重写薄壳即可
- 新机器/新工具的兜底**不是** opencode 全局定义（那只存在于装了 opencode 的机器）——
  通用兜底是资产层本身：任何能读 AGENTS.md 的 AI 工具按下方「单 agent 降级协议」工作；
  opencode 用户**零配置**（全局定义自带角色卡检测：本项目有角色卡 → 自动以卡为准）；
  仅项目专属角色 quant 需要本地薄壳（已存在于 `.opencode/agents/quant.md`，gitignore）
