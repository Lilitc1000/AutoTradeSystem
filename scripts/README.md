# scripts/ 目录语义

本目录只放**跨模块、跨角色的入口脚本**；领域内脚本放对应子项目。
后端领域脚本的详细索引见 `backend/scripts/README.md`。

| 位置 | 语义 | 典型内容 |
|---|---|---|
| `scripts/` | 跨模块 / 开发环境 / agent 工作流入口 | 开发容器连接、环境生成、跨端 E2E |
| `scripts/agent/` | 多 agent 工作流的固定执行入口 | 测试、日志采集、证据落盘 |
| `scripts/dev/` | 开发环境工具 | 容器连接、环境生成 |
| `scripts/test/` | 跨端测试入口 | E2E、跨前后端验收 |
| `scripts/quality/` | 质量 Ratchet 入口（G-01） | 体量/指标/依赖方向/死代码检查与基线 |
| `scripts/bench/` | 性能/压测入口 | tick 订阅压测（`tick_load.py`） |
| `backend/scripts/` | 后端领域脚本，依赖 backend 环境 / PYTHONPATH | 数据管道、修复、播种、调试、CTP 探针 |
| `frontend/` | 无独立 scripts 目录 | 命令见 `frontend/package.json` |

## 入口脚本索引

| 脚本 | 用途 | 归属 |
|---|---|---|
| `dev/ats.py` | Windows/WSL → devcontainer 的 SSH 统一入口（exec/ls/cat/put/sync） | 开发环境 |
| `dev/ensure_env.py` | 合并补齐 `.devcontainer/.env`：保留未知键、既有值与换行（LF/CRLF），有变化时先备份为 `.env.bak.<UTC时间戳>`（0600，仅保留最近 5 个）；`--env` 当前仅 `dev` | 开发环境 |
| `dev/redis_acl_entrypoint.sh` | Redis 容器启动包装（compose 直接引用）：由 `REDIS_PASSWORD`/`REDIS_VALIDATION_PASSWORD` 生成容器内 ACL 文件（umask 077，不落仓库）后 exec `redis-server --aclfile`；default 全权限，validation 用户仅 `autotrade:validation:*`/`autotrade:proc:strategy_validation:*` 的最小命令集 | 开发环境 |
| `test/run_e2e.sh` | 跨端 E2E：播种临时账号 + 独立 Playwright 容器 | 跨模块测试 |
| `test/ui_audit.sh` | 真实 Chromium UI 审计截图（隔离栈；供 ui 角色读取 PNG） | 跨模块测试 |
| `bench/tick_load.py` | TQ tick 订阅压测：吞吐/间隔/队列/RSS/重连/聚合，支持 `--dry-run` | 压测 |
| `quality/ratchet.sh` | 质量 ratchet 统一入口：`backend/frontend/all/check/baseline/explain`，见 `quality/README.md` | 质量管理 |
| `agent/` | 子 agent 测试/日志/证据固定入口，见 `agent/README.md` | agent 工作流 |

## 新增脚本决策树

按顺序回答，第一个命中即停：

1. **被 Dockerfile / 进程 / compose 直接引用？**
   → 不移动、不改名，只在 README 登记。`ctp_probe` 的三个 shell 属于此类。
2. **跨模块 / 开发环境 / agent 工作流？**
   → `scripts/dev/`（容器与环境）、`scripts/agent/`（测试/日志/证据）、
   `scripts/test/`（跨端 E2E）。目录不存在时再建。
3. **只服务后端业务？**（`import futures_trading` / `PYTHONPATH=src` / 操作 DB 或行情）
   → `backend/scripts/{data,repair,seed,dev,oneoff}/`；`ctp_probe/` 保持原位（镜像引用）。
4. **只服务前端构建/测试？**
   → 优先写进 `frontend/package.json` 的 scripts；确需文件时放 `frontend/scripts/`。
5. **纯项目期一次性脚本？**
   → 标注 `@stability: oneoff`；闭环后删除或归档，不长期入库。

## 命名规范

- 数据管道：`fetch_*` / `build_*` / `import_*` / `merge_*` / `verify_*`
- 修复：`repair_*`（幂等；不删账本）
- 播种：`seed_*`
- 探针：`probe_*` 或目录 `ctp_probe/`
- agent：`test.sh` / `logs.sh` / `evidence.sh`（用途即名字）
- 一次性：`oneoff_*` 或 `repair_*` + `@stability: oneoff`
- **禁止** `utils.py` / `common.py` / `misc.py` / `temp.py`：无边界，最后会变成垃圾场。

## 新增脚本准入清单

1. 用决策树选对层级，不往根目录平铺。
2. 文件头写元信息（见下方模板）。
3. 有 `--help` 或 usage 注释。
4. 路径从脚本自身推导，不硬编码仓库/容器路径。
5. 凭证只从环境变量读取，不回显、不落盘。
6. 写操作默认 dry-run 或要求显式 `--apply` / `--yes`。
7. 长输出可截断/落盘（agent 相关脚本必须）。
8. 在对应 README 登记（根 / backend / frontend）。
9. 修改或移动脚本时 grep 引用并同步（Dockerfile、`maintenance.py`、`scripts/test/run_e2e.sh`、docs）。
10. 一次性脚本标注生命周期；语法检查通过（`bash -n` / `ruff`）。

## 头部元信息模板

shell：

```bash
#!/usr/bin/env bash
# @owner: dev|agent|backend|frontend
# @scope: data|repair|seed|probe|test|dev
# @stability: stable|oneoff|deprecated
# @since: YYYY-MM-DD
# @doc: scripts/README.md
# 一句话用途 + 用法。
```

python：

```python
"""@owner backend
@scope data
@stability stable
@since 2026-11-05
@doc backend/scripts/README.md

一句话用途 + 用法。
"""
```

旧脚本不强制一次性全补：**新增必须写；修改旧脚本时顺手补**。

## 生命周期

| 状态 | 含义 | 处置 |
|---|---|---|
| stable | 长期维护，有引用 | 保留，变更走正常评审 |
| oneoff | 一次性修复/迁移/项目期验证 | 文件头标注；闭环后删除或归档；git 历史保留 |
| deprecated | 已被替代 | 标注替代入口；下一里程碑删除 |

每个里程碑由 product 清理失效脚本（与文档生命周期规则一致）。

## 迁移状态与规则

本轮已完成物理迁移：

- 根 `scripts/` → `dev/`（开发环境）、`test/`（跨端 E2E）、`agent/`（已有）。
- `backend/scripts/` → `data/`、`repair/`、`seed/`、`dev/`、`oneoff/`；
  `ctp_probe/` 保持原位（Dockerfile COPY）。
- 一次性/项目期脚本归档到 `oneoff/`，不删除，git 历史保留。

后续迁移或重命名规则：

1. 先出引用清单（grep 四类引用源：Dockerfile、`maintenance.py`、
   `scripts/test/run_e2e.sh`、docs）。
2. 一次只迁一类，同步引用并跑相关测试。
3. 被 Dockerfile COPY 的脚本不移动。
4. 迁移完成后再更新 README，避免双份真相。

## 边界规则

1. **跨模块或跨角色** → 根 `scripts/`；**只服务后端业务** → `backend/scripts/`。
2. `ensure_env.py`（生成）与 `backend/scripts/dev/verify_env.sh`（验证）是互补，不是重复。
3. 新脚本按决策树放进对应子目录，不继续往根目录平铺。
4. 脚本统一 644，用 `bash <script>` 调用，不要 `chmod +x`（见 `docs/agents/backend.md`
   的 Windows/WSL 坑）。
