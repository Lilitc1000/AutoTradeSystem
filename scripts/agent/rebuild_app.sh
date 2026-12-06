#!/usr/bin/env bash
# @owner: ops
# @scope: deploy
# @stability: stable
# @since: 2026-12-06
# @doc: docs/agents/ops.md
#
# 共享镜像标准重建入口。
# 为什么必须单独处理 trade_gateway：compose 中 trade_gateway 属于 trade profile，
# 普通 `docker compose up -d` 不会重建它；依赖变更后若漏掉，会出现
# “镜像已更新，但交易网关仍跑旧代码”。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE=(docker compose -f "$ROOT/.devcontainer/docker-compose.devcontainer.yml"
         --env-file "$ROOT/.devcontainer/.env")

"${COMPOSE[@]}" build app
"${COMPOSE[@]}" up -d
# trade_gateway 在 trade profile，必须显式纳入。
"${COMPOSE[@]}" --profile trade up -d trade_gateway

echo "[rebuild_app] 完成：app 镜像与所有生产 profile 服务已更新"
