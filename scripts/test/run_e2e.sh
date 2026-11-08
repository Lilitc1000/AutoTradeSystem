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

generate_e2e_password() {
    # 强口令（≥12 字符），只导出到子进程，不打印；固定前缀保证非纯数字。
    if command -v openssl >/dev/null 2>&1; then
        printf 'E2e-%s' "$(openssl rand -hex 16)"
    else
        printf 'E2e-%s' "$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
    fi
}

GENERATED_USER=0
if [ -z "${E2E_USERNAME:-}" ]; then
    E2E_USERNAME="e2e_$(date +%s)_$$"
    GENERATED_USER=1
elif [ -z "${E2E_PASSWORD:-}" ]; then
    echo "指定了 E2E_USERNAME 时必须同时提供 E2E_PASSWORD（不再有默认口令）" >&2
    exit 1
fi
if [ -z "${E2E_PASSWORD:-}" ]; then
    E2E_PASSWORD="$(generate_e2e_password)"
fi
case "$E2E_USERNAME" in
    e2e_*) ;;
    *)
        echo "E2E_USERNAME 必须以 e2e_ 开头（当前：$E2E_USERNAME），拒绝操作真实账号" >&2
        exit 1
        ;;
esac
export E2E_USERNAME E2E_PASSWORD

APP_ID="$("${COMPOSE[@]}" ps -q app)"
if [ -z "$APP_ID" ]; then
    echo "app 容器未运行：先 docker compose ... up -d" >&2
    exit 1
fi

# 库守卫：不把 app 当前库名自动塞进 E2E_ALLOW_DB。
# seed 的默认规则只放行库名含 _test/e2e 的测试库；非测试库（如本机 autotrade）
# 必须由调用方显式传 E2E_ALLOW_DB=<库名>，缺失时直接拒绝并给出所需命令。
APP_DB_NAME="$(docker exec "$APP_ID" printenv DATABASE_URL | sed -E 's#^.*/##; s#\?.*##')"
if [ -z "$APP_DB_NAME" ]; then
    echo "无法读取 app 容器 DATABASE_URL 库名" >&2
    exit 1
fi
APP_DB_NAME_LOWER="$(printf '%s' "$APP_DB_NAME" | tr '[:upper:]' '[:lower:]')"
case "$APP_DB_NAME_LOWER" in
    *_test*|*e2e*) APP_DB_IS_TEST=1 ;;
    *) APP_DB_IS_TEST=0 ;;
esac
DB_ENV=()
if [ -n "${E2E_ALLOW_DB:-}" ]; then
    if [ "$E2E_ALLOW_DB" != "$APP_DB_NAME" ]; then
        echo "E2E_ALLOW_DB=$E2E_ALLOW_DB 与 app 容器数据库 $APP_DB_NAME 不一致" >&2
        exit 1
    fi
    export E2E_ALLOW_DB
    DB_ENV=(-e E2E_ALLOW_DB)
    echo "E2E 播种显式授权数据库：$E2E_ALLOW_DB"
elif [ "$APP_DB_IS_TEST" = "1" ]; then
    echo "E2E 播种使用测试库：$APP_DB_NAME（seed 默认放行）"
else
    cat >&2 <<EOF
app 容器当前数据库 $APP_DB_NAME 不是测试/E2E 库，E2E 播种默认拒绝。
如确需在该库运行 E2E，请显式授权后重试：
  E2E_ALLOW_DB=$APP_DB_NAME bash scripts/test/run_e2e.sh${*:+ $*}
EOF
    exit 1
fi

# 无论账号是否自建，结束时都清理 E2E-W3 假账号/保护单/结算（不删用户）；
# 只有脚本自动生成的临时账号才删除用户本身。
cleanup_e2e_data() {
    docker exec -e E2E_USERNAME -e E2E_DELETE=1 "${DB_ENV[@]}" "$APP_ID" \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_trading_data.py' \
        >/dev/null 2>&1 || true
    if [ "$GENERATED_USER" = "1" ]; then
        docker exec -e E2E_USERNAME -e E2E_DELETE=1 "${DB_ENV[@]}" "$APP_ID" \
            bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_user.py' \
            >/dev/null 2>&1 || true
    fi
}
trap cleanup_e2e_data EXIT

if [ "$GENERATED_USER" = "1" ]; then
    # -e E2E_PASSWORD 只传变量名，由 docker client 从当前脚本环境继承，避免明文进 argv。
    docker exec -e E2E_USERNAME -e E2E_PASSWORD "${DB_ENV[@]}" "$APP_ID" \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_user.py'
else
    echo "使用已有 E2E 账号：$E2E_USERNAME（跳过账号播种，不删除用户；结束时清理 E2E-W3 数据）"
fi

# Wave 3 E2E 专用交易数据（幂等）：两个假账号 + 保护单/结算记录。
docker exec -e E2E_USERNAME "${DB_ENV[@]}" "$APP_ID" \
    bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_trading_data.py'

if [ "$#" -gt 0 ]; then
    "${COMPOSE[@]}" --profile e2e run --rm e2e "$@"
else
    "${COMPOSE[@]}" --profile e2e run --rm e2e
fi
