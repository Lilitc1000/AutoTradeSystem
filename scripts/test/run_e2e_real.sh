#!/usr/bin/env bash
# 真实行情/CTP E2E（只跑 @real-feed/@ctp 用例）：
#   - 不启动 api_e2e，不执行 alembic / seed / cleanup，不读写 autotrade_test；
#   - 复用既有 e2e Playwright 容器，`--no-deps` 不拉起/停止任何服务；
#   - 不绕过 playwright.config.ts 的防误连 guard：必须显式 E2E_ALLOW_PRODUCTION=1；
#   - E2E_BASE_URL 默认 http://frontend:8673（生产前端容器，compose 网络内可解析）。
#
# 前提：生产栈已在 compose 网络内运行（frontend + api_dashboard + 行情/交易进程），
# E2E_USERNAME/E2E_PASSWORD 指向可登录的验收账号；缺失时相关用例由 spec 自行 skip。
#
# 用法：
#   E2E_ALLOW_PRODUCTION=1 bash scripts/test/run_e2e_real.sh
#   E2E_ALLOW_PRODUCTION=1 bash scripts/test/run_e2e_real.sh --list
#   E2E_ALLOW_PRODUCTION=1 E2E_BASE_URL=http://frontend:8673 \
#     bash scripts/test/run_e2e_real.sh npx playwright test tests/e2e/market_quotes.spec.ts
#
# 参数追加在 `--grep "@real-feed|@ctp"` 之后（原样透传给 Playwright）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE=(docker compose -f "$ROOT/.devcontainer/docker-compose.devcontainer.yml"
         --env-file "$ROOT/.devcontainer/.env" --profile e2e)

usage() {
    sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

case "${1:-}" in
    -h|--help)
        usage
        exit 0
        ;;
esac

if [ "${E2E_ALLOW_PRODUCTION:-}" != "1" ]; then
    echo "拒绝运行：真实行情/CTP E2E 必须显式设置 E2E_ALLOW_PRODUCTION=1（不绕过 Playwright guard）" >&2
    exit 1
fi

E2E_BASE_URL="${E2E_BASE_URL:-http://frontend:8673}"
export E2E_BASE_URL

if [ -z "${E2E_USERNAME:-}" ] || [ -z "${E2E_PASSWORD:-}" ]; then
    echo "提示：未设置 E2E_USERNAME/E2E_PASSWORD，依赖登录的真实链路用例会 skip" >&2
fi

echo "真实 E2E：BASE_URL=$E2E_BASE_URL（不 seed、不写测试库、不启动/停止服务）"

# 只跑带真实链路标签的用例；保留调用方追加的参数（如 --list、指定 spec）。
if [ "${1:-}" = "npx" ] && [ "${2:-}" = "playwright" ] && [ "${3:-}" = "test" ]; then
    # 兼容文档用法：调用方传入完整的 npx playwright test 前缀，剥离后只保留参数。
    shift 3
fi
if [ "$#" -gt 0 ]; then
    # spec/选项放在 grep 前，避免 Playwright 把 grep 当成唯一过滤条件。
    ARGS=(npx playwright test "$@" --grep "@real-feed|@ctp")
else
    ARGS=(npx playwright test --grep "@real-feed|@ctp")
fi

"${COMPOSE[@]}" run --rm --no-deps \
    -e E2E_ALLOW_PRODUCTION="$E2E_ALLOW_PRODUCTION" \
    -e E2E_BASE_URL="$E2E_BASE_URL" \
    -e E2E_USERNAME="${E2E_USERNAME:-}" \
    -e E2E_PASSWORD="${E2E_PASSWORD:-}" \
    -e MARKET_BAR_SOURCE_SYMBOL="${MARKET_BAR_SOURCE_SYMBOL:-}" \
    -e MARKET_BAR_SOURCE_REAL_SHOT_DIR="${MARKET_BAR_SOURCE_REAL_SHOT_DIR:-}" \
    e2e "${ARGS[@]}"
