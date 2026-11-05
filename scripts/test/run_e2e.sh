#!/usr/bin/env bash
# 容器侧前端 E2E 一键运行：
#   1) 在 app 容器播种/重置 E2E 登录账号
#   2) 启动独立 Playwright 容器跑 tests/e2e/accounts.spec.ts
#
# 用法：bash scripts/test/run_e2e.sh
# 可选：bash scripts/test/run_e2e.sh npx playwright test tests/e2e/app.spec.ts
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE=(docker compose -f "$ROOT/.devcontainer/docker-compose.devcontainer.yml"
         --env-file "$ROOT/.devcontainer/.env")

GENERATED_USER=0
if [ -z "${E2E_USERNAME:-}" ]; then
    E2E_USERNAME="e2e_$(date +%s)_$$"
    GENERATED_USER=1
elif [ -z "${E2E_PASSWORD:-}" ]; then
    echo "指定了 E2E_USERNAME 时必须同时提供 E2E_PASSWORD" >&2
    exit 1
fi
export E2E_USERNAME
export E2E_PASSWORD="${E2E_PASSWORD:-e2e_admin_123456}"

APP_ID="$("${COMPOSE[@]}" ps -q app)"
if [ -z "$APP_ID" ]; then
    echo "app 容器未运行：先 docker compose ... up -d" >&2
    exit 1
fi

# 只清理脚本自己创建的临时账号；用户显式传入的账号不删。
cleanup_user() {
    if [ "$GENERATED_USER" = "1" ]; then
        docker exec -e E2E_USERNAME="$E2E_USERNAME" -e E2E_DELETE=1 "$APP_ID" \
            bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_trading_data.py' \
            >/dev/null 2>&1 || true
        docker exec -e E2E_USERNAME="$E2E_USERNAME" -e E2E_DELETE=1 "$APP_ID" \
            bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_user.py' \
            >/dev/null 2>&1 || true
    fi
}
trap cleanup_user EXIT

if [ "$GENERATED_USER" = "1" ]; then
    docker exec -e E2E_USERNAME="$E2E_USERNAME" -e E2E_PASSWORD="$E2E_PASSWORD" "$APP_ID" \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_user.py'
else
    echo "使用已有 E2E 账号：$E2E_USERNAME（跳过账号播种，不删除）"
fi

# Wave 3 E2E 专用交易数据（幂等）：两个假账号 + 保护单/结算记录。
docker exec -e E2E_USERNAME="$E2E_USERNAME" "$APP_ID" \
    bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_trading_data.py'

if [ "$#" -gt 0 ]; then
    "${COMPOSE[@]}" --profile e2e run --rm e2e "$@"
else
    "${COMPOSE[@]}" --profile e2e run --rm e2e
fi
