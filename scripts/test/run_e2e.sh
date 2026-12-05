#!/usr/bin/env bash
# 容器侧前端 E2E 一键运行（完全隔离，不碰生产服务/生产库）：
#   1) 启动 api_e2e 一次性容器，对 autotrade_test 执行 alembic upgrade head
#   2) 启动 api_dashboard_e2e / frontend_e2e（profile=e2e，不映射宿主机端口）
#   3) 在 api_e2e 内播种/清理 E2E 账号与 W3 数据（E2E_ALLOW_DB=autotrade_test）
#   4) 用独立 Playwright 容器打 http://frontend_e2e:8673
#
# 数据面隔离：
#   - DB：autotrade_test（强制，脚本自校验）
#   - Redis：同一 redis 实例，但 REDIS_KEY_PREFIX=autotrade_e2e（不写生产前缀）
#   - 不启动 trade_gateway / md_gateway；不连接生产 frontend/api_dashboard
#   - 结束时只 stop 本轮 e2e 服务；生产 app/api_dashboard/frontend/db/redis 不受影响
#
# 用例标签：默认只跑隔离可复现的 spec，排除依赖真实行情/CTP 的用例
#   （describe 标题带 @real-feed / @ctp）；真实链路用 scripts/test/run_e2e_real.sh。
#
# 全量两阶段（无参数时）：
#   - 阶段 1：主 seed 不播种 W-MA-E 容量夹具（E2E_WMAE_CAPACITY=0），跑除
#     “预检容量不足”外的全部隔离用例。CAP 账号带 ARMED 保护单，会占满 e2e 栈的
#     行情会话容量（md_max_accounts=7），常驻会让 accounts.spec 等真实 activate
#     测试被 MD_CAPACITY 阻断；
#   - 阶段 2：阶段 1 全绿后，以 E2E_WMAE_CAPACITY=1 重播 WMAE seed 补种 CAP，
#     单独跑“预检容量不足”容量用例。该用例 finally 删除 CAP 释放容量，退出
#     cleanup 仍会兜底清理。
#
# 用法：bash scripts/test/run_e2e.sh
# 可选：bash scripts/test/run_e2e.sh npx playwright test tests/e2e/app.spec.ts
# 定向跑 accounts_retained / accounts_switch_retained 时脚本自动以容量模式 seed，
# 保持这两个 spec 可直接单独运行。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE=(docker compose -f "$ROOT/.devcontainer/docker-compose.devcontainer.yml"
         --env-file "$ROOT/.devcontainer/.env" --profile e2e)

E2E_DB="autotrade_test"
E2E_REDIS_PREFIX="autotrade_e2e"
E2E_BASE_URL_EXPECTED="http://frontend_e2e:8673"
E2E_SERVICES=(api_e2e api_dashboard_e2e frontend_e2e backtest_worker_e2e strategy_validation_e2e)

# ---- 防误连生产（1）：显式传入的 BASE_URL / DB 授权必须与隔离目标一致 ----
if [ -n "${E2E_BASE_URL:-}" ] && [ "$E2E_BASE_URL" != "$E2E_BASE_URL_EXPECTED" ]; then
    echo "E2E_BASE_URL=$E2E_BASE_URL 与隔离目标 $E2E_BASE_URL_EXPECTED 不一致，拒绝运行" >&2
    exit 1
fi
if [ -n "${E2E_ALLOW_DB:-}" ] && [ "$E2E_ALLOW_DB" != "$E2E_DB" ]; then
    echo "E2E_ALLOW_DB=$E2E_ALLOW_DB 与隔离库 $E2E_DB 不一致，拒绝运行" >&2
    exit 1
fi
export E2E_BASE_URL="$E2E_BASE_URL_EXPECTED"
export E2E_ALLOW_DB="$E2E_DB"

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

# W-MA-E 使用独立 e2e_ owner，避免污染 E2E_USERNAME 的“初始无激活账号”等断言。
if [ -z "${E2E_WMAE_USERNAME:-}" ]; then
    E2E_WMAE_USERNAME="e2e_wmae_$(date +%s)_$$"
fi
case "$E2E_WMAE_USERNAME" in
    e2e_*) ;;
    *)
        echo "E2E_WMAE_USERNAME 必须以 e2e_ 开头（当前：$E2E_WMAE_USERNAME）" >&2
        exit 1
        ;;
esac
if [ -z "${E2E_WMAE_PASSWORD:-}" ]; then
    E2E_WMAE_PASSWORD="$(generate_e2e_password)"
fi
# 容量夹具默认不播种：CAP 账号带 ARMED 保护单，会占满 e2e 栈行情会话容量，
# 使 accounts.spec 等真实 activate 被 MD_CAPACITY 阻断。全量路径由第二段单独
# 重播 seed 打开（见文件末尾）；定向跑 W-MA-E 两个 spec 时自动打开。
E2E_WMAE_CAPACITY=0
if [ "$#" -gt 0 ]; then
    for arg in "$@"; do
        case "$arg" in
            *accounts_retained*|*accounts_switch_retained*) E2E_WMAE_CAPACITY=1 ;;
        esac
    done
fi
export E2E_WMAE_USERNAME E2E_WMAE_PASSWORD E2E_WMAE_CAPACITY

# IR 详情夹具使用独立 owner（e2e_ 前缀），不得复用 E2E_USERNAME：否则固定
# RUNNING 实例会让主 E2E owner 的账号 activate 被 409 活动实例阻断。
if [ -z "${E2E_IR_OWNER_USERNAME:-}" ]; then
    E2E_IR_OWNER_USERNAME="e2e_ir_owner"
fi
case "$E2E_IR_OWNER_USERNAME" in
    e2e_*) ;;
    *)
        echo "E2E_IR_OWNER_USERNAME 必须以 e2e_ 开头（当前：$E2E_IR_OWNER_USERNAME）" >&2
        exit 1
        ;;
esac
export E2E_IR_OWNER_USERNAME

STACK_STARTED=0

read_data_plane_db() {
    "${COMPOSE[@]}" exec -T api_e2e python3 -c '
import os, urllib.parse
print(urllib.parse.urlsplit(os.environ["DATABASE_URL"]).path.lstrip("/") or "")
'
}

# 清理 E2E-W3 假账号/保护单/结算（不删用户）；仅脚本自动生成的临时账号才删用户本身。
cleanup_e2e_data() {
    local db_name
    # 写操作前再断言一次：必须精确等于 autotrade_test。
    # 不能依赖 seed 脚本的 _test/e2e 子串默认放行（如 autotrade_test_backup 也会命中）。
    if ! db_name="$(read_data_plane_db 2>/dev/null)"; then
        echo "cleanup 跳过：无法读取 api_e2e 的 DATABASE_URL（容器可能已停止）" >&2
        return 0
    fi
    if [ "$db_name" != "$E2E_DB" ]; then
        echo "cleanup 拒绝执行：api_e2e 库名为 '$db_name'，不是 '$E2E_DB'" >&2
        return 0
    fi
    "${COMPOSE[@]}" exec -T -e E2E_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_trading_data.py' \
        >/dev/null 2>&1 || true
    # W-MA-E 真实后端夹具（三态/owner 只读/容量不足/DRAINING）：必须在删用户前清理。
    "${COMPOSE[@]}" exec -T -e E2E_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_account_runtime.py' \
        >/dev/null 2>&1 || true
    "${COMPOSE[@]}" exec -T -e E2E_WMAE_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_account_runtime.py' \
        >/dev/null 2>&1 || true
    # F-10-P1（W-P1-6）真实后端夹具：删 task/legs/orders/positions/protective/owner。
    "${COMPOSE[@]}" exec -T -e E2E_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_manual_close.py' \
        >/dev/null 2>&1 || true
    # IR 详情夹具：固定 strategy/version/instance + 专用账号 + 独立 owner
    # （不依赖 E2E_USERNAME；仍在删主 E2E 用户前清理）。
    "${COMPOSE[@]}" exec -T -e E2E_IR_OWNER_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_strategy_ir.py' \
        >/dev/null 2>&1 || true
    if [ "$GENERATED_USER" = "1" ]; then
        "${COMPOSE[@]}" exec -T -e E2E_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
            api_e2e \
            bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_user.py' \
            >/dev/null 2>&1 || true
    fi
}

on_exit() {
    local rc=$?
    if [ "$STACK_STARTED" = "1" ]; then
        cleanup_e2e_data
        # 只停本轮 e2e 服务（-e2e 专属）；不对生产服务执行 down/rm。
        "${COMPOSE[@]}" stop "${E2E_SERVICES[@]}" >/dev/null 2>&1 || true
    fi
    exit "$rc"
}
trap on_exit EXIT INT TERM

# ---- 启动数据面容器并校验连接串 ----
assert_data_plane() {
    local service="$1"
    local db_name prefix
    db_name="$("${COMPOSE[@]}" exec -T "$service" python3 -c '
import os, urllib.parse
print(urllib.parse.urlsplit(os.environ["DATABASE_URL"]).path.lstrip("/") or "")
')"
    if [ "$db_name" != "$E2E_DB" ]; then
        echo "$service 的 DATABASE_URL 库名为 $db_name，不是 $E2E_DB，拒绝运行" >&2
        exit 1
    fi
    prefix="$("${COMPOSE[@]}" exec -T "$service" printenv REDIS_KEY_PREFIX)"
    if [ "$prefix" != "$E2E_REDIS_PREFIX" ]; then
        echo "$service 的 REDIS_KEY_PREFIX 为 $prefix，不是 $E2E_REDIS_PREFIX，拒绝运行" >&2
        exit 1
    fi
}

# validation worker 不持有 DB：只校验隔离前缀，并断言没有注入 DATABASE_URL/CTP 凭证。
assert_validation_worker() {
    local service="$1"
    local prefix db_url
    prefix="$("${COMPOSE[@]}" exec -T "$service" printenv REDIS_KEY_PREFIX)"
    if [ "$prefix" != "$E2E_REDIS_PREFIX" ]; then
        echo "$service 的 REDIS_KEY_PREFIX 为 $prefix，不是 $E2E_REDIS_PREFIX，拒绝运行" >&2
        exit 1
    fi
    if db_url="$("${COMPOSE[@]}" exec -T "$service" printenv DATABASE_URL 2>/dev/null)"; then
        if [ -n "$db_url" ]; then
            echo "$service 注入了 DATABASE_URL，违反 validation 无 DB 凭证边界，拒绝运行" >&2
            exit 1
        fi
    fi
}

"${COMPOSE[@]}" up -d api_e2e
STACK_STARTED=1
assert_data_plane api_e2e
echo "E2E 数据面：DB=$E2E_DB Redis前缀=$E2E_REDIS_PREFIX（api_e2e 已校验）"

# ---- 测试库迁移（只动 autotrade_test）----
echo "对 $E2E_DB 执行 alembic upgrade head ..."
"${COMPOSE[@]}" exec -T api_e2e \
    bash -lc 'cd /workspace/backend && PYTHONPATH=src alembic upgrade head'

# 成本配置 seed：迁移 a9b8c7d6e5f4 的 bulk insert 只在首次 upgrade 生效；已 stamp 的
# autotrade_test 不会补行，回测会 fail-closed（缺 rb 成本配置）。幂等补种。
"${COMPOSE[@]}" exec -T api_e2e \
    bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/data/seed_cost_profiles.py'

# 历史成本版本补种：内置回测默认从 bars 起点（2015）开始，迁移 seed 仅 2020 起，
# 缺早期版本会 fail-closed。仅测试库、幂等；生产/真实 lane 不做此补种。
"${COMPOSE[@]}" exec -T -e E2E_ALLOW_DB \
    api_e2e \
    bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_cost_history.py'

# ---- 启动隔离 API/前端/回测执行器/validation worker（迁移后再起 worker，避免启动扫描打未建表的库）----
"${COMPOSE[@]}" up -d api_dashboard_e2e frontend_e2e backtest_worker_e2e strategy_validation_e2e
assert_data_plane api_dashboard_e2e
echo "api_dashboard_e2e 已校验：DB=$E2E_DB Redis前缀=$E2E_REDIS_PREFIX"
# backtest_worker_e2e 只消费 autotrade_e2e 前缀的队列；不起则回测任务永久 PENDING。
assert_data_plane backtest_worker_e2e
echo "backtest_worker_e2e 已校验：DB=$E2E_DB Redis前缀=$E2E_REDIS_PREFIX"
# strategy_validation_e2e 不持 DB/CTP；只消费 autotrade_e2e 前缀的 validation 队列。
# 不起则保存/启动 dry-run 门禁会 503。
assert_validation_worker strategy_validation_e2e
echo "strategy_validation_e2e 已校验：Redis前缀=$E2E_REDIS_PREFIX（无 DB）"

wait_until() {
    local label="$1" attempts="$2"
    shift 2
    local i
    for ((i = 1; i <= attempts; i++)); do
        if "$@" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    echo "等待 $label 超时（${attempts}s）" >&2
    return 1
}

api_ready() {
    "${COMPOSE[@]}" exec -T api_dashboard_e2e python3 -c '
import json, urllib.request
data = json.load(urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=3))
raise SystemExit(0 if data.get("db") and data.get("redis") else 1)
'
}

frontend_ready() {
    "${COMPOSE[@]}" exec -T frontend_e2e python3 -c '
import urllib.request
resp = urllib.request.urlopen("http://127.0.0.1:8673/", timeout=3)
raise SystemExit(0 if resp.status == 200 else 1)
'
}

validation_worker_ready() {
    "${COMPOSE[@]}" exec -T api_e2e python3 -c '
import os
import redis
url = os.environ["REDIS_URL"]
prefix = os.environ["REDIS_KEY_PREFIX"]
client = redis.Redis.from_url(url, decode_responses=True)
try:
    raise SystemExit(0 if client.exists(f"{prefix}:proc:strategy_validation:hb") else 1)
finally:
    client.close()
'
}

wait_until "api_dashboard_e2e /healthz（db+redis）" 90 api_ready
wait_until "frontend_e2e :8673" 90 frontend_ready
# dry-run 门禁在投递前检查 worker 心跳；心跳未就绪时保存/启动会 503。
wait_until "strategy_validation_e2e 心跳" 60 validation_worker_ready

# ---- 播种（api_e2e 容器，显式授权 autotrade_test）----
if [ "$GENERATED_USER" = "1" ]; then
    "${COMPOSE[@]}" exec -T -e E2E_USERNAME -e E2E_PASSWORD -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_user.py'
else
    echo "使用已有 E2E 账号：$E2E_USERNAME（跳过账号播种，不删除用户；结束时清理 E2E-W3 数据）"
fi

# Wave 3 E2E 专用交易数据（幂等）：两个假账号 + 保护单/结算记录。
"${COMPOSE[@]}" exec -T -e E2E_USERNAME -e E2E_ALLOW_DB \
    api_e2e \
    bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_trading_data.py'

# F-10-P1（W-P1-6）E2E 夹具：独立 owner+账号、1 手仓位、目标/对照 ARMED 保护单、
# 可完成平仓任务；随后用生产 ManualCloseRunner 推进（仅柜台持仓快照为空的外部边界）。
"${COMPOSE[@]}" exec -T -e E2E_USERNAME -e E2E_ALLOW_DB \
    api_e2e \
    bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_manual_close.py'

# IR 详情夹具（幂等）：固定 IR 策略 + RUNNING SIM 实例 + 专用账号，归独立
# e2e_ir_owner（不影响 E2E_USERNAME 的账号 activate）；供
# strategy_ir_detail.spec.ts 直接访问 /strategies/e2e-ir-detail（不依赖外部 env ID）。
"${COMPOSE[@]}" exec -T -e E2E_IR_OWNER_USERNAME -e E2E_ALLOW_DB \
    api_e2e \
    bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_strategy_ir.py'

# W-MA-E 真实后端夹具（幂等）：独立 WMAE owner 的三态/owner 只读/敞口/DRAINING；
# 容量夹具（E2E_WMAE_CAPACITY=1）只在定向跑 W-MA-E 或全量第二阶段播种。
# 必须最后播种：CAP 账号带 ARMED 保护单，会占行情会话容量，若在其他 seed 之前存在，
# 会让它们 create_account 自动 activate 时触发 MD_CAPACITY 阻断。
seed_wmae_runtime() {
    "${COMPOSE[@]}" exec -T -e E2E_WMAE_USERNAME -e E2E_WMAE_PASSWORD -e E2E_WMAE_CAPACITY -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_account_runtime.py'
}
seed_wmae_runtime

# ---- 运行 Playwright（E2E_BASE_URL 已在 compose 固定为 frontend_e2e）----
# 无参数时排除 @real-feed/@ctp：隔离栈不启动 trade_gateway/md_gateway/tq_stream，
# 真实行情/CTP 用例在这里只会随机 BLOCKED。显式传 spec 时按用户参数执行。
if [ "$#" -gt 0 ]; then
    "${COMPOSE[@]}" run --rm e2e "$@"
else
    # 阶段 1：容量夹具关闭，跑除“预检容量不足”外的全部隔离用例。
    # CAP 常驻会占满行情会话容量并阻断 accounts.spec 等真实 activate；
    # 因此容量用例必须与其余用例分阶段执行。
    echo "[E2E 阶段 1/2] 全量隔离用例（不含容量不足用例，CAP 未播种）..."
    "${COMPOSE[@]}" run --rm e2e \
        npx playwright test --grep-invert "@real-feed|@ctp|预检容量不足"

    # 阶段 2：阶段 1 全绿后，重播 WMAE seed 补种 CAP 容量夹具，单独跑容量用例。
    # 容量用例自身 finally releaseCapacityFixtures 删除 CAP；退出 cleanup 仍兜底清理。
    echo "[E2E 阶段 2/2] 重播容量夹具并运行“预检容量不足”用例..."
    E2E_WMAE_CAPACITY=1
    export E2E_WMAE_CAPACITY
    seed_wmae_runtime
    "${COMPOSE[@]}" run --rm e2e npx playwright test --grep "预检容量不足"
fi
