#!/usr/bin/env bash
# 统一测试入口：R0 / R1 / MIG / R2 / E2E / 自定义 pytest。
# 输出自动截断，完整日志落 /tmp/ats-agent/；可用 --evidence 落验收证据。
#
# 用法：
#   bash scripts/agent/test.sh r0
#   bash scripts/agent/test.sh r0f       # 快速全量（排除 persistence 迁移；迁移用 mig）
#   bash scripts/agent/test.sh r1        # R1 全量 = r1a + r1b + r1c
#   bash scripts/agent/test.sh r1a       # 交易核心与账户
#   bash scripts/agent/test.sh r1b       # 进程与路由
#   bash scripts/agent/test.sh r1c       # 基础设施与适配器
#   bash scripts/agent/test.sh mig       # 迁移验证（persistence 迁移与降级测试）
#   bash scripts/agent/test.sh r2
#   bash scripts/agent/test.sh e2e tests/e2e/accounts.spec.ts
#   bash scripts/agent/test.sh pytest tests/application/test_foo.py -x
#   bash scripts/agent/test.sh r1a --evidence wave3-w3-01
#
# 注意：
#   - R1 分组列表在 scripts/agent/regression-r1a/b/c.txt；新增交易相关测试必须同步。
#   - MIG 列表在 scripts/agent/regression-mig.txt；迁移测试不重复留在 r1a。
#   - 实现者只跑受影响的 r1a/r1b/r1c；R1 全量由 test/门禁跑；MIG 单独跑。
#   - 禁止并行运行两个共享 ATS_TEST_DATABASE_URL 的 pytest 套件。
#   - E2E 需要主机 docker（scripts/test/run_e2e.sh），不能在 app 容器内运行。
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

MODE="$(detect_mode)"
PROJECT_DIR="$(project_dir_for_mode "$MODE")"

EVIDENCE=""
ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --evidence) EVIDENCE="${2:-}"; shift 2 ;;
    *) ARGS+=("$1"); shift ;;
  esac
done

LEVEL="${ARGS[0]:-}"
if [ -z "$LEVEL" ]; then
  echo "用法: bash scripts/agent/test.sh <r0|r0f|r1|r1a|r1b|r1c|mig|r2|e2e|pytest> [参数...] [--evidence <task>]" >&2
  exit 2
fi

R1_DIR="$ROOT/scripts/agent"

# pytest 额外参数按 shell 安全方式转义，保留 -k "a or b" 这类写法。
EXTRA=""
for a in "${ARGS[@]:1}"; do
  EXTRA+=" $(printf '%q' "$a")"
done

case "$LEVEL" in
  r0)
    CMD="cd '$PROJECT_DIR/backend' && PYTHONPATH=src python3 -m pytest tests -o addopts='' -q${EXTRA}"
    ;;
  r0f)
    CMD="cd '$PROJECT_DIR/backend' && PYTHONPATH=src python3 -m pytest tests --ignore=tests/persistence -o addopts='' -q${EXTRA}"
    ;;
  r1|r1a|r1b|r1c|mig)
    case "$LEVEL" in
      r1) LIST_FILES=("$R1_DIR/regression-r1a.txt" "$R1_DIR/regression-r1b.txt" "$R1_DIR/regression-r1c.txt") ;;
      mig) LIST_FILES=("$R1_DIR/regression-mig.txt") ;;
      *) LIST_FILES=("$R1_DIR/regression-${LEVEL}.txt") ;;
    esac
    R1_ARGS=""
    for list in "${LIST_FILES[@]}"; do
      if [ ! -f "$list" ]; then
        echo "缺少 R1 列表: $list" >&2
        exit 2
      fi
      while IFS= read -r f || [ -n "$f" ]; do
        case "$f" in
          ''|'#'*) continue ;;
        esac
        R1_ARGS+=" $(printf '%q' "$f")"
      done < "$list"
    done
    CMD="cd '$PROJECT_DIR/backend' && PYTHONPATH=src python3 -m pytest -o addopts='' -q${R1_ARGS}${EXTRA}"
    ;;
  r2)
    CMD="cd '$PROJECT_DIR/frontend' && npx vue-tsc -b"
    ;;
  pytest|t0|t1)
    CMD="cd '$PROJECT_DIR/backend' && PYTHONPATH=src python3 -m pytest -o addopts='' -q${EXTRA}"
    ;;
  e2e)
    if [ "$MODE" = "container" ]; then
      echo "E2E 需要主机 docker，请在 WSL/主机仓库根运行" >&2
      exit 2
    fi
    SPEC="${ARGS[1]:-tests/e2e}"
    LOG="$LOG_DIR/e2e-$(ts).log"
    rc=0
    set +e
    ( cd "$ROOT" && bash scripts/test/run_e2e.sh npx playwright test "$SPEC" ) >"$LOG" 2>&1
    rc=$?
    set -e
    print_tail "$LOG" "$rc"
    exit "$rc"
    ;;
  *)
    echo "未知层级: $LEVEL" >&2
    exit 2
    ;;
esac

LOG="$LOG_DIR/${LEVEL}-$(ts).log"
# 测试进程的默认 database 也必须指向测试库：只设置 ATS_TEST_DATABASE_URL 时，
# 未显式 patch 的模块仍会通过 DATABASE_URL 写生产库（2026-12-09 risk_events 污染）。
CMD="export DATABASE_URL=\"\${ATS_TEST_DATABASE_URL:-\$DATABASE_URL}\"; case \"\$DATABASE_URL\" in *_test*) ;; *) echo '[test] 拒绝：DATABASE_URL 不是 *_test 库' >&2; exit 2 ;; esac; $CMD"
rc=0
run_capture "$MODE" "$CMD" "$LOG" || rc=$?
if grep -q 'warnings summary' "$LOG"; then
  echo "[gate][error] 测试产生 warnings，见 $LOG" >&2
  echo "[gate] 能修则修；第三方不可修须在 backend/pyproject.toml 定向过滤并注明原因（docs/agents/test.md）" >&2
  if [ "$rc" -eq 0 ]; then rc=1; fi
fi
ROOT_OWNED_DATA="$(find "$ROOT/backend/data" -xdev -uid 0 -print -quit 2>/dev/null || true)"
if [ -n "$ROOT_OWNED_DATA" ]; then
  echo "[gate][error] backend/data 出现 root 属主文件（测试/验证不得以 root 写入）: $ROOT_OWNED_DATA" >&2
  echo "[gate] 清理：sudo chown -R autotoll:autotoll backend/data；通过 scripts/agent/test.sh（docker -u 1000）运行测试" >&2
  if [ "$rc" -eq 0 ]; then rc=1; fi
fi
print_tail "$LOG" "$rc"

if [ -n "$EVIDENCE" ]; then
  EVID_DIR="$ROOT/backend/data/acceptance/$(date +%Y%m%d)/$EVIDENCE"
  mkdir -p "$EVID_DIR"
  cp "$LOG" "$EVID_DIR/${LEVEL}.log"
  {
    echo "cmd: $CMD"
    echo "mode: $MODE"
    echo "exit: $rc"
    echo "time: $(date '+%F %T')"
  } > "$EVID_DIR/${LEVEL}.meta.txt"
  echo "[evidence] $EVID_DIR"
fi

exit "$rc"
