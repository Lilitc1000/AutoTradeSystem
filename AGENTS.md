# AutoTradeSystem · Agent 项目卡

> **本文件是多 agent 协作的项目卡：任何角色 agent 开工前必读。**
> 本文件 + `docs/agents/*.md` 是项目唯一活文档；历史决策/验收记录在 git 提交历史中

## 项目定位

期货自动交易系统：**多品种 · 多策略 · 回测实盘同构 · 无人值守全自动**。
架构基线：DDD + port-adapter。

## 技术栈一览

| 层 | 技术 |
|---|---|
| 后端 | Python 3.13 + FastAPI + SQLAlchemy + alembic（`backend/src/futures_trading`，DDD 分层） |
| 前端 | Vue 3 + Vite + TS + Naive UI；图表 klinecharts v10（端口 8673） |
| 存储 | PostgreSQL + Redis；行情落盘 Parquet（`backend/data/bars/`，gitignore） |
| 行情 | tqsdk（实时 + 日线）+ 通达信本地导出（历史分钟） |
| 交易 | CTP / SimNow（`--mode sim`）；openctp-ctp（镜像已降 Python 3.12） |
| 部署 | docker compose（`.devcontainer/`），三服务 + 8 进程容器，app 容器 SSH **2223** |

## 硬性约定（违反 = 返工）

1. 容器 `TZ=Asia/Shanghai`：代码一律 `datetime.now()` 本地时间，**禁止自行 +8 或 tz 转换**
2. 改 `backend/pyproject.toml` 后必须重建镜像（10 服务共用同一镜像），再验证 import
3. 勿用 `save_bars` 覆盖既有 1m 数据（`data/` 无备份）
4. Conventional Commits + husky：subject **不能以全大写开头**；少量大 commit（一个完整逻辑变更）；
   scope 白名单：`frontend|backend|ctp|trading|auth|infra|chat|skill|incident-report|knowledge-base`
5. K 线时间统一 tqsdk START 约定（细节见 docs/agents/backend.md）
6. 前端改完必须 `npx vue-tsc -b`；E2E 一律走 `bash scripts/run_e2e.sh`（容器化，勿在 frontend 容器装浏览器）

## 命令真相源（本文件不维护命令副本）

各角色的环境/命令真相源在其知识文件中，派发时由主 agent 指路：

- 测试与回归集（R0/R1/R2/MIG）→ `docs/agents/test.md`
- 部署/重建/巡检命令 → `docs/agents/ops.md`
- 后端开发命令 → `docs/agents/backend.md`
- 前端检查/E2E → `docs/agents/frontend.md`

唯一的全局环境注意：Windows 侧执行命令先 `export MSYS_NO_PATHCONV=1`（否则 /workspace
被转成 Windows 路径导致 SFTP ENOENT）。

## 设计原则（架构宪法）

① 单一 domain 核心、双端口适配——回测与实盘共用策略/风控；
② 风控前置 fail-closed——违反不变量即拒绝；③ 策略与组合分层——实例只产意图，
组合统一裁决净敞口；④ 显式状态优于隐式假设——订单状态机 + 重启对账；
⑤ 可观测即默认——信号与风控拒绝全量落库。
仓库目录细目见 `docs/agents/backend.md` / `docs/agents/frontend.md`。

## 多 agent 工作流（本项目）

主 agent（orchestrator）分析提示词并按角色派发。派发前建议先看
`docs/agents/product.md` 的「当前阶段」，避免重复派发已完成/进行中的工作。角色 → 项目知识文件映射：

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

项目期执行文档不在上表中，由主 agent 按任务在派发指令中指定编号小节，子 agent 只读指定小节，不全文读入；
对应项目期闭环后由 product 沉淀永久教训并删除。

子 agent 回报中的「经验教训」由主 agent 沉淀到对应 `docs/agents/<角色>.md` 的
「重复劳动预警」表。里程碑完成后的进度更新由 product 角色写入 `docs/agents/product.md`。

## 知识文件维护规则

- 新坑/新约定 → 追加到对应角色文件的「重复劳动预警」表
- 进度/里程碑 → 只更新 `docs/agents/product.md`；历史不入库，考古查 git 提交记录
