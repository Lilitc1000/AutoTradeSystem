# AutoTradeSystem

期货自动交易系统：**多品种 · 多策略 · 回测实盘同构 · 无人值守全自动**。
架构基线：DDD + port-adapter（后端 Python 3.13 + FastAPI，前端 Vue 3 + klinecharts v10）。

## 文档地图

| 想了解 | 看哪里 |
|---|---|
| AI 协作工作流 / 项目卡（任何 agent 必读） | [AGENTS.md](AGENTS.md) |
| 各角色注意事项（产品/后端/前端/测试） | [docs/agents/](docs/agents/) |
| 需求实现矩阵（唯一需求状态源，`v2 FROZEN 2026-11-14`） | [docs/features/requirements/current.md](docs/features/requirements/current.md) |
| 脚本入口（测试/日志/证据/开发环境） | [scripts/README.md](scripts/README.md) |
| 快速上手（环境/命令/提交规范） | [AGENTS.md](AGENTS.md) |
| 历史决策、验收记录、里程碑过程 | git 历史 |

## 多 agent 工作流

本项目按「主 agent 派发 + 角色 agent 执行」协作：orchestrator（默认主 agent）分析任务后
派发给 product / backend / frontend / test / reviewer。每个子 agent 开工先读 AGENTS.md
与自己角色的 `docs/agents/<角色>.md`，回报固定携带「经验教训」，由主 agent 沉淀到对应
知识文件的「重复劳动预警」表。

知识文件体系（AGENTS.md + docs/agents/）是项目的**唯一活文档**：
进度更新只写 `docs/agents/product.md`，新坑/新约定写入对应角色文件的「重复劳动预警」表；
历史档案不入库，需要考古时查 git 提交记录。
