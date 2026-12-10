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
CLEANUP_WARNINGS=()

read_data_plane_db() {
    "${COMPOSE[@]}" exec -T api_e2e python3 -c '
import os, urllib.parse
print(urllib.parse.urlsplit(os.environ["DATABASE_URL"]).path.lstrip("/") or "")
'
}

# 清理步骤包装：失败不再被 `|| true` 静默吞掉，而是写日志并汇总到 CLEANUP_WARNINGS。
# 清理是尽力而为的收尾，失败不改变测试退出码（避免掩盖真实用例结果）。
cleanup_step() {
    local label="$1"
    shift
    local out rc
    if out="$("$@" 2>&1)"; then
        return 0
    else
        rc=$?
    fi
    CLEANUP_WARNINGS+=("$label (rc=$rc)")
    echo "CLEANUP_WARN: $label 失败 rc=$rc" >&2
    if [ -n "$out" ]; then
        printf '%s\n' "$out" | tail -n 5 >&2
    fi
    return 0
}

# cleanup 前确保 api_e2e 可 exec：容器可能已被 stop / 已退出。缺失时重新拉起同一
# 隔离一次性容器（仍受 DATABASE_URL 库名断言约束），避免 `compose exec` 静默失败
# 导致 e2e_ 临时账号残留。
ensure_api_e2e_running() {
    local running
    running="$("${COMPOSE[@]}" ps --status running -q api_e2e 2>/dev/null | head -n1)"
    if [ -n "$running" ]; then
        return 0
    fi
    echo "cleanup: api_e2e 未运行，重新拉起后继续清理" >&2
    if ! "${COMPOSE[@]}" up -d api_e2e >/dev/null 2>&1; then
        CLEANUP_WARNINGS+=("无法启动 api_e2e 进行清理")
        echo "CLEANUP_WARN: 无法启动 api_e2e，跳过数据清理" >&2
        return 1
    fi
    local i
    for ((i = 1; i <= 30; i++)); do
        if "${COMPOSE[@]}" exec -T api_e2e true >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    CLEANUP_WARNINGS+=("api_e2e 启动超时")
    echo "CLEANUP_WARN: api_e2e 启动超时，跳过数据清理" >&2
    return 1
}

# 清理 E2E-W3 假账号/保护单/结算（不删用户）；仅脚本自动生成的临时账号才删用户本身。
cleanup_e2e_data() {
    if ! ensure_api_e2e_running; then
        return 0
    fi
    local db_name
    # 写操作前再断言一次：必须精确等于 autotrade_test。
    # 不能依赖 seed 脚本的 _test/e2e 子串默认放行（如 autotrade_test_backup 也会命中）。
    if ! db_name="$(read_data_plane_db 2>/dev/null)"; then
        CLEANUP_WARNINGS+=("无法读取 api_e2e 的 DATABASE_URL")
        echo "CLEANUP_WARN: 无法读取 api_e2e 的 DATABASE_URL，跳过数据清理" >&2
        return 0
    fi
    if [ "$db_name" != "$E2E_DB" ]; then
        echo "cleanup 拒绝执行：api_e2e 库名为 '$db_name'，不是 '$E2E_DB'" >&2
        return 0
    fi
    cleanup_step "seed_e2e_trading_data --delete" \
        "${COMPOSE[@]}" exec -T -e E2E_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_trading_data.py'
    # W-MA-E 真实后端夹具（三态/owner 只读/容量不足/DRAINING）：必须在删用户前清理。
    # 注意 seed_e2e_account_runtime 读的是 E2E_WMAE_USERNAME（WMAE 专属 owner），
    # 不是主 E2E_USERNAME；此前误传 E2E_USERNAME 一直静默失败。
    cleanup_step "seed_e2e_account_runtime --delete (wmae)" \
        "${COMPOSE[@]}" exec -T -e E2E_WMAE_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_account_runtime.py'
    # F-10-P1（W-P1-6）真实后端夹具：删 task/legs/orders/positions/protective/owner。
    cleanup_step "seed_e2e_manual_close --delete" \
        "${COMPOSE[@]}" exec -T -e E2E_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_manual_close.py'
    # IR 详情夹具：固定 strategy/version/instance + 专用账号 + 独立 owner
    # （不依赖 E2E_USERNAME；仍在删主 E2E 用户前清理）。
    cleanup_step "seed_e2e_strategy_ir --delete" \
        "${COMPOSE[@]}" exec -T -e E2E_IR_OWNER_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
        api_e2e \
        bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_strategy_ir.py'
    if [ "$GENERATED_USER" = "1" ]; then
        # 回测 equity/产物由 root 的 backtest_worker_e2e 写入，api_e2e（uid 1000）
        # 删不掉会让 seed_e2e_user --delete 中途 PermissionError、用户残留。
        # 删用户前先用 root worker 清掉该 owner 的 run 目录。
        cleanup_e2e_backtest_files
        cleanup_step "seed_e2e_user --delete" \
            "${COMPOSE[@]}" exec -T -e E2E_USERNAME -e E2E_DELETE=1 -e E2E_ALLOW_DB \
            api_e2e \
            bash -lc 'cd /workspace/backend && PYTHONPATH=src python3 scripts/seed/seed_e2e_user.py'
    fi
}

# run_id 安全校验：必须 bt- 前缀，且不得含路径分隔符 / 上溯 / 空白。
# 直接拼进 `rm -rf data/backtest/<run_id>`，任何越界字符都必须拒绝（fail-closed）。
is_safe_run_id() {
    local rid="$1"
    [ -n "$rid" ] || return 1
    case "$rid" in
        bt-*) ;;
        *) return 1 ;;
    esac
    case "$rid" in
        */*|*..*|*[[:space:]]*) return 1 ;;
    esac
    return 0
}

# 以 root 删除 data/backtest/<run_id>：回测 equity 等产物由 backtest_worker_e2e
# 以 0:0 写入，api_e2e（uid 1000）删不掉。
# 不依赖 backtest_worker_e2e 常驻：worker 可能已被 stop/崩溃/未启动，此时 `compose
# exec backtest_worker_e2e` 会静默失败。改用一次性 root 容器（复用 api_e2e 镜像与
# 同一 /workspace 挂载），保证 worker 不在时仍能完成清理。
remove_backtest_dir_as_root() {
    local rid="$1"
    "${COMPOSE[@]}" run --rm --no-deps -u root api_e2e \
        rm -rf "/workspace/backend/data/backtest/$rid" >/dev/null 2>&1
}

# 删除主 E2E owner 在 data/backtest/<run_id>/ 下的回测产物（root 属主）。
# run_id 从 DB 精确读取并逐个安全校验，只删该 e2e owner 的目录。
cleanup_e2e_backtest_files() {
    local raw rid
    local -a run_ids=()
    if ! raw="$("${COMPOSE[@]}" exec -T -e E2E_USERNAME api_e2e python3 - <<'PY' 2>/dev/null
import asyncio
import os
import urllib.parse

import asyncpg

raw = os.environ["DATABASE_URL"]
parsed = urllib.parse.urlsplit(raw.replace("postgresql+asyncpg://", "postgresql://", 1))
if parsed.path.lstrip("/") != "autotrade_test":
    raise SystemExit(2)
dsn = urllib.parse.urlunsplit(
    (parsed.scheme, parsed.netloc, parsed.path, parsed.query, parsed.fragment)
)


async def main() -> None:
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            "SELECT b.run_id FROM backtest_runs b JOIN web_users u ON u.id = b.owner_id "
            "WHERE u.username = $1",
            os.environ["E2E_USERNAME"],
        )
    finally:
        await conn.close()
    for row in rows:
        print(row["run_id"])


asyncio.run(main())
PY
)"; then
        CLEANUP_WARNINGS+=("查询 e2e 回测产物失败")
        echo "CLEANUP_WARN: 查询 e2e 回测产物失败，跳过回测产物清理" >&2
        return 0
    fi
    # run_id 逐行读取（不按空白分词），避免含空白的异常值被拆成多个片段绕过校验。
    while IFS= read -r rid; do
        [ -n "$rid" ] && run_ids+=("$rid")
    done <<< "$raw"
    for rid in "${run_ids[@]}"; do
        if ! is_safe_run_id "$rid"; then
            CLEANUP_WARNINGS+=("跳过不安全 run_id：$rid")
            echo "CLEANUP_WARN: run_id '$rid' 未通过安全校验（需 bt- 前缀且不含 /、..、空白），跳过删除" >&2
            continue
        fi
        if ! remove_backtest_dir_as_root "$rid"; then
            CLEANUP_WARNINGS+=("删除回测产物 $rid 失败")
            echo "CLEANUP_WARN: 删除回测产物 $rid 失败" >&2
        fi
    done
}

# 清理后核对 e2e_ 前缀残留（用户/账号/回测/策略/实例/保护单）。有残留只 warning，不改退出码。
# 归属口径：六张表均通过 owner_id → web_users.id 关联到 e2e owner；owner_id 为 NULL 的
# 历史/系统行无法安全归属到 e2e owner，不计入残留（也不应算作 e2e 创建的数据）。
report_cleanup_residue() {
    local out
    if ! out="$("${COMPOSE[@]}" exec -T api_e2e python3 - <<'PY' 2>&1
import asyncio
import json
import os
import urllib.parse

import asyncpg

raw = os.environ["DATABASE_URL"]
parsed = urllib.parse.urlsplit(raw.replace("postgresql+asyncpg://", "postgresql://", 1))
if parsed.path.lstrip("/") != "autotrade_test":
    raise SystemExit("refuse: not autotrade_test")
dsn = urllib.parse.urlunsplit(
    (parsed.scheme, parsed.netloc, parsed.path, parsed.query, parsed.fragment)
)
QUERY = """
SELECT
  (SELECT count(*) FROM web_users WHERE username LIKE 'e2e\\_%') AS users,
  (SELECT count(*) FROM trade_accounts a JOIN web_users u ON u.id = a.owner_id
     WHERE u.username LIKE 'e2e\\_%') AS accounts,
  (SELECT count(*) FROM backtest_runs b JOIN web_users u ON u.id = b.owner_id
     WHERE u.username LIKE 'e2e\\_%') AS backtests,
  (SELECT count(*) FROM strategies s JOIN web_users u ON u.id = s.owner_id
     WHERE u.username LIKE 'e2e\\_%') AS strategies,
  (SELECT count(*) FROM strategy_instances i JOIN web_users u ON u.id = i.owner_id
     WHERE u.username LIKE 'e2e\\_%') AS strategy_instances,
  (SELECT count(*) FROM protective_orders p JOIN web_users u ON u.id = p.owner_id
     WHERE u.username LIKE 'e2e\\_%') AS protective_orders
"""


async def main() -> None:
    conn = await asyncpg.connect(dsn)
    try:
        row = await conn.fetchrow(QUERY)
    finally:
        await conn.close()
    print(json.dumps({k: int(row[k]) for k in row.keys()}))


asyncio.run(main())
PY
)"; then
        CLEANUP_WARNINGS+=("残留检查失败")
        echo "CLEANUP_WARN: 无法核对 e2e_ 残留" >&2
        return 0
    fi
    echo "清理后 e2e_ 残留：$out"
    # 键含义：users=web_users，accounts=trade_accounts，backtests=backtest_runs，
    # strategies=strategies，strategy_instances=strategy_instances，
    # protective_orders=protective_orders（均按 e2e_ owner/username 过滤）。
    local total
    total="$(printf '%s' "$out" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(sum(int(v) for v in d.values()))' 2>/dev/null || echo 0)"
    if [ "${total:-0}" -gt 0 ]; then
        CLEANUP_WARNINGS+=("e2e_ 残留：$out")
        echo "CLEANUP_WARN: 仍有 e2e_ 残留（用户/账号/回测/策略/实例/保护单），需人工排查" >&2
    fi
}

on_exit() {
    local rc=$?
    if [ "$STACK_STARTED" = "1" ]; then
        cleanup_e2e_data
        report_cleanup_residue
        if [ "${#CLEANUP_WARNINGS[@]}" -gt 0 ]; then
            echo "清理完成，${#CLEANUP_WARNINGS[@]} 个警告：" >&2
            local w
            for w in "${CLEANUP_WARNINGS[@]}"; do
                echo "  - $w" >&2
            done
        fi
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

# ---- 测试库 schema 重置（G-15；只动隔离库 autotrade_test）----
# 背景：r0f 等后端测试通过 Base.metadata.create_all 建表但不写 alembic_version；
# 若随后从 base 重放迁移会撞 "relation already exists"。这里在迁移前把测试库
# public schema 清空再重建，使 alembic 从空库干净重放，消除 create_all 与
# alembic 版本不一致。仅重置隔离测试库，绝不触碰 autotrade 或其他库。
# 连接串取自容器内 DATABASE_URL，密码不经 argv/输出；库名做双重精确断言。
reset_test_schema() {
    "${COMPOSE[@]}" exec -T api_e2e python3 - <<'PY'
import asyncio
import os
import sys

import asyncpg
import urllib.parse

raw = os.environ["DATABASE_URL"]
# SQLAlchemy 形式 postgresql+asyncpg://... -> asyncpg DSN（密码留在 DSN 内，不打印）。
parsed = urllib.parse.urlsplit(raw.replace("postgresql+asyncpg://", "postgresql://", 1))
db_name = parsed.path.lstrip("/")
# 精确匹配，不能用 _test/e2e 子串：autotrade_test_backup 之类必须拒绝。
if db_name != "autotrade_test":
    print(f"拒绝重置：DATABASE_URL 库名为 {db_name!r}，不是 'autotrade_test'", file=sys.stderr)
    raise SystemExit(2)
dsn = urllib.parse.urlunsplit(
    (parsed.scheme, parsed.netloc, parsed.path, parsed.query, parsed.fragment)
)


async def main() -> None:
    conn = await asyncpg.connect(dsn)
    try:
        current = await conn.fetchval("SELECT current_database()")
        if current != "autotrade_test":
            print(f"拒绝重置：实际连接库为 {current!r}", file=sys.stderr)
            raise SystemExit(2)
        await conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        await conn.execute("CREATE SCHEMA public")
        print("已重置 autotrade_test.public（DROP SCHEMA public CASCADE + CREATE SCHEMA public）")
    finally:
        await conn.close()


asyncio.run(main())
PY
}

"${COMPOSE[@]}" up -d api_e2e
STACK_STARTED=1
assert_data_plane api_e2e
echo "E2E 数据面：DB=$E2E_DB Redis前缀=$E2E_REDIS_PREFIX（api_e2e 已校验）"

# reset 前停掉可能残留的其他 e2e 服务：上次异常退出/手工启动的 api_dashboard_e2e 等
# 会持有旧 schema 的连接（旧 pg_type OID），DROP SCHEMA 后它们再建同名表会撞
# pg_type_typname_nsp_index。只停 -e2e 专属服务，不碰生产。
"${COMPOSE[@]}" stop api_dashboard_e2e frontend_e2e backtest_worker_e2e strategy_validation_e2e \
    >/dev/null 2>&1 || true

# ---- 测试库迁移（只动 autotrade_test）----
reset_test_schema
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

# 回测 worker 心跳（{prefix}:proc:backtest_worker:hb，ProcessBase 写入）。
# 之前只校验 env，worker 尚未进入主循环时首个扫描/回测请求可能瞬时 503。
backtest_worker_ready() {
    "${COMPOSE[@]}" exec -T api_e2e python3 -c '
import os
import redis
url = os.environ["REDIS_URL"]
prefix = os.environ["REDIS_KEY_PREFIX"]
client = redis.Redis.from_url(url, decode_responses=True)
try:
    raise SystemExit(0 if client.exists(f"{prefix}:proc:backtest_worker:hb") else 1)
finally:
    client.close()
'
}

wait_until "api_dashboard_e2e /healthz（db+redis）" 90 api_ready
wait_until "frontend_e2e :8673" 90 frontend_ready
# dry-run 门禁在投递前检查 worker 心跳；心跳未就绪时保存/启动会 503。
wait_until "strategy_validation_e2e 心跳" 60 validation_worker_ready
# 回测/扫描投递前等待 worker 心跳，避免首个请求瞬时 503。
echo "等待 backtest_worker_e2e 心跳（${E2E_REDIS_PREFIX}:proc:backtest_worker:hb）..."
wait_until "backtest_worker_e2e 心跳" 60 backtest_worker_ready
echo "backtest_worker_e2e 心跳已就绪"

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
