# scripts/agent/：子 agent 固定执行入口

目标：让子 agent 不再自己拼测试/日志命令，减少碎片化工具调用、长日志进上下文和
证据散落。脚本不改变推理强度，只固定执行路径。

## 脚本

| 脚本 | 用途 |
|---|---|
| `test.sh` | R0 / R1 / R1a / R1b / R1c / MIG / R2 / E2E / 自定义 pytest 统一入口，输出自动截断 |
| `logs.sh` | 拉容器日志，完整内容落盘，只回显尾部或匹配行 |
| `evidence.sh` | 创建验收证据目录和 `result.md` 模板，复制证据文件 |
| `md_gateway_recover.sh` | Redis 停机维护后 md_gateway 心跳巡检/自动恢复（默认 dry-run，`--apply` 重启）；见 `docs/agents/ops.md` |

## 环境自动检测

`test.sh` 按以下顺序选择执行环境：

1. app 容器内（`/workspace` 挂载仓库）→ 直接执行
2. 主机有 docker 且 `devcontainer-app-1` 在运行 → `docker exec`
3. Windows/WSL 主机 → `scripts/dev/ats.py exec`（SSH 通道）
4. 兜底 → 当前主机直接执行（要求依赖已安装）

E2E 例外：`scripts/test/run_e2e.sh` 需要主机 docker compose，不能在 app 容器内运行。

## 用法

```bash
# 后端全量（R0，含迁移）
bash scripts/agent/test.sh r0

# 快速全量（R0f：排除 persistence 迁移，迁移由 mig 覆盖）——日常 T2 主力
bash scripts/agent/test.sh r0f

# 交易相关回归（R1 全量 = r1a + r1b + r1c）
bash scripts/agent/test.sh r1

# 实现者按改动只跑相关组（10-30s 目标，不跑全量）
bash scripts/agent/test.sh r1a   # 交易核心与账户
bash scripts/agent/test.sh r1b   # 进程与路由
bash scripts/agent/test.sh r1c   # 基础设施与适配器

# 迁移验证（persistence 迁移与降级测试，列表见 regression-mig.txt）
bash scripts/agent/test.sh mig

# 前端类型检查（R2）
bash scripts/agent/test.sh r2

# 指定 E2E spec
bash scripts/agent/test.sh e2e tests/e2e/accounts.spec.ts

# 自定义 pytest（T0/T1）
bash scripts/agent/test.sh pytest tests/application/test_foo.py -x

# 测试 + 证据落盘（backend/data/acceptance/<日期>/<task>/）
bash scripts/agent/test.sh r1a --evidence wave3-w3-01

# 容器日志（默认 tail 200，回显最后 80 行）
bash scripts/agent/logs.sh --service trade_gateway --tail 200
bash scripts/agent/logs.sh --service api_dashboard --grep 'ERROR|Traceback' --since 10m

# 非测试证据（SQL / API JSON / 截图）
bash scripts/agent/evidence.sh init --task wave3-w3-01
bash scripts/agent/evidence.sh add --task wave3-w3-01 --file /tmp/accounts.json
```

## 输出约定

- 完整日志：`/tmp/ats-agent/<level>-<时间戳>.log`
- 回显：最后 80 行 + 退出码 + 日志路径（可用 `ATS_AGENT_TAIL` 调整）
- 退出码：原样返回被测命令的退出码
- 证据目录：`backend/data/acceptance/<YYYYMMDD>/<task>/`（gitignore，不入库）

## 维护规则

1. R1 分组列表的唯一真相源是 `regression-r1a/b/c.txt`；新增交易相关测试时同步对应分组，
   并更新 `docs/agents/test.md` 的维护纪律（无需在文档里重复列表）。
   `persistence/*_migration.py` 与降级测试（如 `test_account_scope_downgrade.py`）统一登记 `regression-mig.txt`，由 `mig` 单独跑，不进 r1a。
2. 实现者只跑受影响的 `r1a/r1b/r1c`；`r1` 全量由 test/门禁跑，避免每次改动 4+ 分钟。
3. 禁止并行运行两个共享 `ATS_TEST_DATABASE_URL` 的 pytest 套件；需要并行先做 DB 隔离。
4. 测试命令真相源仍是 `docs/agents/test.md`；本目录只固定执行方式，不新增测试语义。
5. 脚本统一 644，用 `bash <script>` 调用。
6. 新增 agent 脚本前先判断是否真的跨模块；后端领域脚本仍放 `backend/scripts/`。
