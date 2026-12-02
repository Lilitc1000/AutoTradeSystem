#!/usr/bin/env bash
# @owner: agent
# @scope: test
# @stability: stable
# @since: 2026-12-02
# @doc: scripts/README.md
# 真实浏览器 UI 审计截图：用隔离 E2E 栈跑 Chromium，截图给 ui 角色逐张查看。
# 用法：bash scripts/test/ui_audit.sh [任务名]
# 输出：backend/data/acceptance/<YYYYMMDD>/<任务名>/（gitignore，不入库）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TASK="${1:-r26-batch1-ui}"
DAY="$(date +%Y%m%d)"
REL="backend/data/acceptance/$DAY/$TASK"
HOST_DIR="$ROOT/$REL"

mkdir -p "$HOST_DIR"
# e2e 容器内也挂载同一个仓库；路径必须用容器内 /workspace 前缀。
export UI_SHOT_DIR="/workspace/$REL"

echo "UI 截图任务：$TASK"
echo "输出目录：$HOST_DIR"
echo "运行：bash scripts/test/run_e2e.sh npx playwright test tests/e2e/trading_desk_ui_audit.spec.ts"

bash "$ROOT/scripts/test/run_e2e.sh" \
    npx playwright test tests/e2e/trading_desk_ui_audit.spec.ts

echo "UI 截图完成：$HOST_DIR"
echo "ui 角色读取该目录 PNG + README.md；没有截图不得判视觉通过。"
