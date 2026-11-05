#!/usr/bin/env bash
# 统一测试入口：R0 / R1 / R2 / E2E / 自定义 pytest。
# 输出自动截断，完整日志落 /tmp/ats-agent/；可用 --evidence 落验收证据。
#
# 用法：
#   bash scripts/agent/test.sh r0
#   bash scripts/agent/test.sh r1
#   bash scripts/agent/test.sh r2
#   bash scripts/agent/test.sh e2e tests/e2e/accounts.spec.ts
#   bash scripts/agent/test.sh pytest tests/application/test_foo.py -x
#   bash scripts/agent/test.sh r1 --evidence wave3-w3-01
#
# 注意：
#   - R1 文件列表在 scripts/agent/regression-r1.txt；新增交易相关测试必须同步。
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
  echo "用法: bash scripts/agent/test.sh <r0|r1|r2|e2e|pytest> [参数...] [--evidence <task>]" >&2
  exit 2
fi

R1_FILE_LIST="$ROOT/scripts/agent/regression-r1.txt"

# pytest 额外参数按 shell 安全方式转义，保留 -k "a or b" 这类写法。
EXTRA=""
for a in "${ARGS[@]:1}"; do
  EXTRA+=" $(printf '%q' "$a")"
done

case "$LEVEL" in
  r0)
    CMD="cd '$PROJECT_DIR/backend' && PYTHONPATH=src python3 -m pytest tests -o addopts='' -q"
    ;;
  r1)
    if [ ! -f "$R1_FILE_LIST" ]; then
      echo "缺少 R1 列表: $R1_FILE_LIST" >&2
      exit 2
    fi
    R1_ARGS=""
    while IFS= read -r f || [ -n "$f" ]; do
      case "$f" in
        ''|'#'*) continue ;;
      esac
      R1_ARGS+=" $(printf '%q' "$f")"
    done < "$R1_FILE_LIST"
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
rc=0
run_capture "$MODE" "$CMD" "$LOG" || rc=$?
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
