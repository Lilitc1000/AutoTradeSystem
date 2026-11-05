# ops 角色知识 · AutoTradeSystem

> 主 agent 派发部署/巡检/故障响应任务时必读本文。

## 部署拓扑

- docker compose（`.devcontainer/`）：app（开发容器，SSH 2223，/workspace 挂载仓库）+ db + redis
- 进程容器 8 个：md_gateway / tq_stream / maintenance / strategy_core / backtest_worker /
  api_dashboard / frontend / trade_gateway（profile）
- 容器内地址：PG `db:5432`（宿主 127.0.0.1:5432）、Redis `redis:6379`（宿主 6379）、
  api_dashboard `app:8000`（宿主 8000）、前端 `frontend:8673`（宿主 8673）
- 所有容器 `TZ=Asia/Shanghai`；新增服务必须带 TZ，改完 `docker exec <容器> date` 确认 CST

## 部署/更新流程

- 一次性启动：`python3 scripts/ensure_env.py --env dev && docker compose -f .devcontainer/docker-compose.devcontainer.yml up -d --build`
- 依赖变更（pyproject.toml）：10 服务共用镜像，必须 rebuild（AGENTS.md 硬性约定#2）：
  `docker compose -f .devcontainer/docker-compose.devcontainer.yml --env-file .devcontainer/.env build && ... up -d`
  验证：`docker exec devcontainer-maintenance-1 python3 -c "import <新依赖>"`
- migration：alembic；生产库升级后重启 api_dashboard
- Windows 侧执行命令先 `export MSYS_NO_PATHCONV=1`，用 `ats.py exec`；`docker cp` 必须在 WSL 内执行
- 滚动重建时 tq_stream 短暂断连自动重订阅、行情短暂中断属**正常现象**，勿误报

## 监控巡检清单（逐项出结论）

1. **容器与进程新鲜度**：`docker compose ps`；**进程启动时间 vs 源码 mtime**——
   容器 Up 时间不是新代码的证据（高频坑）
2. **行情链路**：tq_stream 订阅与落盘（33 品种 1m/5m）；md_gateway 4097 刷屏已加时段门控，
   休市时段刷屏勿误报（OpenCTP 7x24 可设 `CTP_MD_SESSION_GATE=0`）
3. **交易链路**：CTP 会话在线（SimNow 7x24 前置只在 16:00–次日 09:00 服务，4097 多为此因）；
   对账状态 Redis `trade:reconcile:<account_id>` ok=true 且 `checked_at` 新鲜（TTL 180s）；
   对账 fail-closed 阻断报单/保护单属**正常防护**，不是故障
4. **定时任务**：maintenance 每日 16:30（pause → backfill 只拉 1m+day → resume →
   build_intervals → lifecycle → verify_data --cross）日志无超时
5. **存储**：磁盘占用（`backend/data/bars/`、`backend/data/backtest/`）；parquet 写入已用
   原子写根治 PermissionError
6. **策略实例**：strategy_core supervisor 状态；worker 崩溃退避 4/8/16/30s 属设计行为；
   单 worker 内存上限 512MB

## 容量规划

- 多实例容量估算：每 worker 20–512MB + 父进程约 100MB + tq_stream 波动（**tq_stream 通常是大头**）
- 避免重复行情进程；新增常驻进程/提高 worker 上限前先评估整机内存水位
- 磁盘水位关注 `backend/data/bars/`（行情）与 `backend/data/backtest/`（权益曲线），lifecycle 只清 tick/1m 旧数据

## 故障响应预案

- **P0**（资金/数据风险：对账失败、错误报单、行情数据覆盖）：立即升级主 agent 转报用户；
  先确认 fail-closed 阻断范围，不自行"修复"
- **P1**（功能不可用：行情断、前端不可达、CTP 会话掉线）：按预案处置（重启对应进程容器、
  验证恢复），处置留时间线（时间 + 命令 + 结果），处置后回报
- **P2**：只记录，汇总在回报里
- 云部署前置（未来）：需 `SYS_ADMIN + seccomp=unconfined`（勿 privileged）、locale 与
  SE 引擎、dmidecode——详见 docs/agents/backend.md CTP 章节

## 重复劳动预警

| 可能重复做的事 | 结论/别再试 | 日期 |
|---|---|---|
| 看容器 Up 时间判断新代码已加载 | 必须对比进程启动时间与源码 mtime | 2026-11-04 |
| 靠 Redis AOF 补 pub/sub 丢单 | pub/sub 无回放语义，停机期间消息不补 | 2026-11-04 |
| 对账 fail-open 窗口放行报单 | 检查 `checked_at` 新鲜度（180s）与账号级 reconcile 键 | 2026-11-04 |
| 手动合并/清理 318/331 账号历史行 | 架构决策：保留两行不合并不迁移，同一时间只手工激活一行 | 2026-11-05 |
| 休市时段 4097 当故障报 | 已加时段门控属正常；先看门控配置再判断 | 2026-11-03 |
